# Hayai staging namespace and staging Authentik (hayai#357)

Decision (Thomas, 2026-12-17): **staging first** for Authentik
configuration as code. Yes, that needs a staging namespace in casetta:
blueprints must be proven against an Authentik whose database, secrets,
users, providers and flows can be broken and rebuilt without touching
production login.

## What this change does

- New namespace `hayai-staging`, labelled synthetic-only.
- One isolated Authentik 2026.11.0 (same pinned version as production)
  with its own PostgreSQL PVC, Redis, ExternalSecret and internal-only
  route `auth-staging.devtom.ch` (envoy-internal only; no public
  hostname, no Cloudflare tunnel).
- The Flux Kustomization `authentik-staging` was created
  **`suspend: true`** and is unsuspended by the follow-up change of
  2026-12-18 (hayai#510), after Thomas created the staging-only
  1Password item `authentik-staging`. Merging that change deploys
  staging Authentik into `hayai-staging`.
- No production Authentik, gateway, DNS, secret or blueprint file is
  edited. No production data, users or secrets are copied to staging.

This is deliberately Authentik-only staging, not a full Hayai/metering
staging stack. Hayai and metering staging workloads, tenants and
licence material are a separate later decision; blueprint proof does
not need them.

## Manual steps for Thomas (in order)

1. ✅ Done 2026-12-18: in 1Password (vault `Kubernetes`) item
   `authentik-staging` created with independently generated fields
   `SECRET_KEY` and `POSTGRES_PASSWORD`. Production values were not
   copied.
2. ✅ Done: staging namespace PR merged manually (Authentik change:
   never auto-merge).
3. Verify only the namespace, HelmRepository and suspended
   Kustomization exist before merging the unsuspend change:
   `kubectl get ns hayai-staging` and
   `kubectl -n hayai-staging get kustomization authentik-staging`
   (expected: `SUSPENDED=True`, no Authentik pods yet).
4. Merge the unsuspend PR (removes `suspend: true` from
   `kubernetes/apps/hayai-staging/authentik/ks.yaml`) manually, and
   wait for Flux. Expected: ExternalSecret syncs
   `authentik-staging-secret`, PostgreSQL/Redis/server/worker pods in
   `hayai-staging` become ready.
5. Open `https://auth-staging.devtom.ch` on the LAN, complete the
   initial Authentik setup with a synthetic staging admin, and enrol
   MFA/passkey. Create only synthetic test users/groups.
6. Smoke-check isolation: staging login works; production
   `auth.hayai.ch` is unchanged; staging hostname does not resolve
   publicly.

## Proving the hayai#357 blueprints in staging

Only after the steps above and after casetta PR #1148 (blueprints,
every blueprint `instantiate: "false"`) is reconciled against a live
production export:

1. Mount the blueprint ConfigMap in staging only, with staging
   provider redirect URIs/client secrets from staging-only 1Password
   fields. Keep `instantiate: "false"` for the first mount.
2. Take a staging database snapshot/PVC backup (synthetic data, but
   the restore procedure itself is part of the proof).
3. Instantiate one blueprint at a time manually in staging, starting
   with groups, then scope mappings, then providers/applications,
   then flows/recovery/brand.
4. Verify claim output with synthetic users: browser provider has no
   audience override, machine provider audience is explicit,
   group-derived `hayai:*` claims and tenant/company/environment
   attributes match production semantics, and Include claims in
   id_token is ON.
5. Export staging objects and diff against the blueprint files; record
   drift/gaps in hayai#357.
6. Only then prepare the production wiring PR: fresh production
   Authentik database backup first, manual merge/apply by Thomas,
   same claim verification, documented rollback.

## Rollback / teardown

- Stop staging: set `suspend: true` again (or
  `flux suspend kustomization authentik-staging`) — production is
  unaffected.
- Full teardown: delete the `hayai-staging` namespace and its PVC;
  all data is synthetic by policy. Remove the `authentik-staging`
  1Password item afterwards.
- A bad blueprint in staging is fixed by restoring the staging
  snapshot or rebuilding the namespace; never by copying production
  state into staging.

## Rules that stay in force

- Authentik changes are manual-merge/manual-apply only; no auto-merge,
  no unattended blueprint instantiation.
- Secrets live in 1Password and reach the cluster via ExternalSecrets;
  git contains references only.
- Upgrade Authentik one major at a time, staging first, fresh backup
  before production.
- Synthetic data only in staging: no customer documents, tenants,
  API keys, licence keys or production credentials.
