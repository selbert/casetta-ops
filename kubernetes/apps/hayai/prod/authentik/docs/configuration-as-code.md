# Authentik configuration as code (hayai #357)

Status: **preparation only — nothing applied to live Authentik.**
Authentik changes merge and apply manually by Thomas only; no
auto-merge, no unattended apply. Targets Authentik **2026.11.0**;
re-validate on every major upgrade (one major at a time, fresh
backup first).

## Decision: native blueprints, not Terraform/OpenTofu

| Criterion                   | Blueprints (chosen)                                                                                                      | Terraform/OpenTofu provider                                                                                                               |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------- |
| Already in use here         | Yes — brand + `hayai-authentication-flow` in `../app/branding-blueprint.yaml`, mounted via chart `blueprints.configMaps` | No state/backend exists in casetta-ops                                                                                                    |
| Extra state to protect      | None; Authentik DB is the state                                                                                          | State file stores client secrets in plaintext-equivalent form; casetta-ops is **public**, so state would need a private encrypted backend |
| Credentials needed to apply | None beyond the worker itself; `!Env` reads ExternalSecret-injected env                                                  | Admin API token in CI/operator hands, another secret to rotate                                                                            |
| GitOps fit                  | Flux delivers ConfigMap; Authentik discovers/applies                                                                     | External runner + plan/apply outside Flux                                                                                                 |
| Failure mode                | Whole blueprint is one atomic DB transaction; any error rolls back everything                                            | Partial apply possible; state drift if apply is interrupted                                                                               |
| Plan/diff before apply      | **Weak point:** no `terraform plan` equivalent                                                                           | Strong point: reviewed plan diff                                                                                                          |
| Drift detection             | Manual export-and-diff procedure below                                                                                   | `terraform plan` shows drift                                                                                                              |
| Version coupling            | Schema ships with the server version                                                                                     | Provider version must match server minor line; mismatch breaks reads                                                                      |

The plan/drift advantage of Terraform is real, and is mitigated
here by (1) `instantiate: "false"` on every blueprint, so merging
or mounting never applies anything by itself — Thomas instantiates
explicitly; (2) staging-first apply; (3) the export-and-diff drift
procedure below before every apply. A hybrid (Terraform only to
read/diff) is rejected for now: it still needs an admin token and
adds a second source of truth. Revisit only if blueprint drift
proves unmanageable in practice.

Repository home: **casetta-ops** (where Authentik is deployed).
Safe for a public repo because the blueprints contain no secret
values and no topology beyond what casetta-ops already exposes;
client IDs/secrets arrive via `!Env` from 1Password through
ExternalSecrets.

## What is covered

In `../app/blueprints-hayai.yaml` (one ConfigMap, four blueprints,
all `instantiate: "false"`):

- `hayai-groups.yaml` — `hayai-users`, `hayai-api-detect`,
  `hayai-api-validate`, `hayai-api-parse`, `hayai-api-convert`,
  `hayai-metering-admins`, `hayai-customer-admins`,
  `hayai-customer-viewers`. Membership is **not** managed.
- `hayai-scope-mappings.yaml` — group-derived `hayai:*` claims +
  tenant/company/environment attributes; machine audience
  `aud=https://app.hayai.ch/api`.
- `hayai-providers.yaml` — providers + applications `hayai`
  (browser slug `hayai`, `hayai-authentication-flow`, no
  client_credentials, no aud override), `hayai-api` (machine,
  app-password exchange, 15-min tokens), `hayai-metering-operator`
  (admin.hayai.ch), `hayai-portal` (portal.hayai.ch). All four:
  **Include claims in id_token ON**; metering providers'
  **Invalidation Flow = `default-invalidation-flow`**; strict
  redirect + post-logout URIs for operator/portal; group policy
  bindings.
- `hayai-recovery-flow.yaml` — `hayai-recovery-flow` + stages
  (identification → email → prompt → user write,
  `activate_user_on_success: false`) and the brand
  `flow_recovery` pin for auth.hayai.ch.

Already code, not duplicated: brand fields and
`hayai-authentication-flow` (`../app/branding-blueprint.yaml`).
Out of scope: users, service accounts, app passwords/tokens,
sessions, signing keys, tenant/API-key provisioning (metering),
gateway routes, enrollment.

## Inventory and gaps (verify against live export before apply)

Known-good from runbooks/memory; the following are **not** verified
against live Authentik and must be reconciled from an export
(Admin UI → Customization → Blueprints export, or flow export)
before first instantiation. Do not apply over a mismatch — fix the
blueprint to match live, unless the live value is itself the bug
(e.g. invalidation flow):

1. Exact provider **names** (identifiers assume name = slug).
2. Browser provider redirect URI(s) and authorization flow
   (implicit-consent assumed); remove `client_credentials` from
   the browser provider if still present live.
3. `hayai-api` grant types (`client_credentials` and/or
   `password` for app-password exchange) and access-token validity.
4. Scope-mapping names/expressions live, incl. how
   `aud=https://app.hayai.ch/api` is produced and the exact
   `hayai:*` claim shape; browser/operator/portal must keep
   `aud` = client ID.
5. Recovery stage names/attrs beyond the confirmed
   `hayai-recovery-email` (template, subject, MFA stage?).
6. Portal group bindings: admins **or** viewers must pass; if two
   bindings AND together live, use one expression policy instead.
7. 1Password item/field names in the ExternalSecret example, and
   the live ClusterSecretStore name/kind.
8. Signing key selection per provider (left untouched here).

## Wiring (manual, Thomas; coordinate Helm lane #374)

This change intentionally edits **no existing file**. To activate:

1. Add `./blueprints-hayai.yaml` to `../app/kustomization.yaml`
   resources.
2. Add `authentik-hayai-blueprints` to `blueprints.configMaps`
   in `../app/helmrelease.yaml` (next to
   `authentik-branding-blueprint`).
3. Instantiate the ExternalSecret from the `.example.yaml`
   (verified item/field names), add it to the kustomization, and
   inject it as env into server **and** worker via Helm values.
4. Merge manually (never auto-merge). Flux delivers the
   ConfigMap; because every blueprint is `instantiate: "false"`,
   nothing applies yet. Confirm discovery in Admin UI →
   Customization → Blueprints.

## Staging-first apply runbook (manual approval)

1. **Staging first.** Repeat wiring on a staging Authentik
   (recommended before first external pilot; if staging does not
   exist yet, that decision is Thomas's — do not skip straight to
   production without recording it in #357).
2. Fresh Authentik PostgreSQL backup; verify it completed
   (first completed backup still to verify — do this first).
3. Export current objects; diff against the blueprints; resolve
   every gap above. No destructive diff may pass silently.
4. Capture "before" claim evidence: browser, operator, portal
   ID tokens (aud = client ID, claims present) and a machine
   app-password exchange (aud = `https://app.hayai.ch/api`,
   exactly the entitled `hayai:*` claims; detect-only key gets
   403 on convert, success on detect; exchange without any client
   secret succeeds).
5. Instantiate blueprints one at a time in order: groups →
   scope mappings → recovery flow → providers. Check each
   instance status; a failed blueprint rolls back atomically —
   fix and re-apply, never hand-patch halfway.
6. Repeat step 4 as "after" evidence; claim output must be
   unchanged. Test operator/portal logout (must not silently
   re-authenticate) and password recovery end to end.
7. Only then repeat on production, same order, same evidence.
   Record backup, diff, and claim evidence in hayai #357.

## Drift check

Before every apply and after every Authentik upgrade: export the
managed objects from the Admin UI, diff against
`blueprints-hayai.yaml` + `branding-blueprint.yaml`, and either
fold intentional UI changes back into the blueprints (reviewed
PR) or re-apply the blueprint to overwrite drift. Manual UI edits
to managed fields are overwritten on the next apply — edit the
blueprint instead. Blueprint discovery rescans mounted files
(default every 60 min) and re-applies modified **instantiated**
blueprints, so a merged blueprint change is an apply: review it
like one, Thomas merges manually.

## Rollback

- Before instantiation: revert the commit; nothing was applied.
- After instantiation, config-only mistake: revert the blueprint
  commit and re-apply the previous version (atomic transaction).
- Bad state or failed verification: restore the pre-apply
  PostgreSQL backup, then re-apply blueprints from the last known
  good commit. Removing a blueprint file does **not** delete the
  objects it created.
- Client-secret rotation is unaffected: rotate in 1Password,
  ExternalSecret refreshes env, restart worker/server, re-apply
  the providers blueprint. Never paste secret values in chat/PRs;
  a pasted secret is treated as exposed and revoked.

## CI note

No workflow files are included (Muse cannot push workflows).
If Thomas wants YAML validation in CI, add a workflow via the
GitHub UI running e.g. `python3 -c` with PyYAML custom-tag
tolerant loading over `blueprints-hayai.yaml`, plus a grep gate
for `client_secret:` values not starting with `!Env`.
