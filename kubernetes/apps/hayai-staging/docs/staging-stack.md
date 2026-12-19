# Hayai staging full stack, seed, reset and smoke (hayai#511/#512/#513)

Automation rule (Thomas, 2026-12-18): the only manual staging steps
are creating staging-only secret values in 1Password and merging
reviewed PRs. Everything below converges from Git via Flux, the
staging Authentik blueprint (#510) and in-cluster Jobs. No kubectl
setup, no Authentik UI configuration, no MFA in staging ever, no
hand-copying client IDs or generated secrets.

## Topology (namespace `hayai-staging`, internal-only)

| Surface | Host (envoy-internal only) | Workload |
|---|---|---|
| Authentik | `auth-staging.devtom.ch` | `authentik/` (existing) |
| Hayai app/API/agent | `app-staging.devtom.ch` | `hayai/` (1 baseline replica; load cells scale explicitly) |
| Operator UI | `admin-staging.devtom.ch` | `metering/` (1 replica) |
| Customer portal | `portal-staging.devtom.ch` | `metering/` |
| Machine metering | `metering-staging.devtom.ch` | exact usage/heartbeat/licence POSTs only |
| Mailpit | cluster-internal only | `foundation/mailpit.yaml`, SMTP 1025, UI/API 8025, no route |
| Grafana | existing internal Grafana | dashboard UID `hayai-staging`, queries scoped `namespace="hayai-staging"` |

Flux order: `authentik-staging` -> `hayai-staging-metering` ->
`hayai-staging-hayai` -> `hayai-staging-dashboard` +
`hayai-staging-jobs`, with health checks on HelmReleases/deployments.
Production manifests and rendering are untouched; every file in this
stack lives under `kubernetes/apps/hayai-staging/**`.

Resource ceiling (Thomas): aggregate **6 CPU / 6GiB**, enforced by
ResourceQuota on requests and limits. Raised from 4 CPU / 4GiB on
2026-12-18: squeezing Authentik into the smaller ceiling (server/
worker cut to 250m/576Mi, then 375m/672Mi; PostgreSQL at
250m/320Mi producing no logs and no endpoints) stalled Helm
upgrades and rollbacks, so Authentik resources are restored
instead of trimmed further. Steady-state limits: Authentik
1500m/2048Mi (server + worker 500m/768Mi each, PostgreSQL
500m/512Mi) + Mailpit 100m/96Mi + Hayai 1x(700m/416Mi) + metering
250m/320Mi + metering PostgreSQL 500m/320Mi = **3050m / 3200Mi**
(50.8% CPU / 52.1% memory of quota). Seed + smoke Jobs running
together add 200m/192Mi, for **3250m / 3392Mi** (54.2% / 55.2%) —
well below the KubeQuotaAlmostFull threshold. Worst-case
rolling-update surge (one extra Hayai pod + one extra metering pod
+ both Jobs) peaks at 4200m / 4128Mi, inside the ceiling with
headroom for Authentik surge pods too, so no pod pends on quota.
Hayai pod sizing is unchanged — it is the load-test target
(hayai#507) — and staging runs one baseline replica; load cells
scale replicas explicitly inside the ceiling. Metering PostgreSQL
keeps its raised 500m CPU limit (50% throttling at 250m).
Load-test cells scale Hayai replicas explicitly inside the ceiling
rather than raising it silently. The k6 generator is accounted separately
and must not run in this namespace. Image pins are explicit
version+digest reviewed candidates (Hayai/metering native pins, same
as production at preparation time); promotion is staging pin PR ->
smoke -> separate production pin PR with the same digest, merged
manually by Thomas. No auto-promotion.

Isolation: foundation NetworkPolicy allows same-namespace traffic,
DNS, Prometheus scraping, envoy-internal ingress, and egress only to
the envoy-internal gateway pods on 10443 (Service port 443 after
translation). Seed calls the Authentik API directly over
`http://authentik-staging-server.hayai-staging.svc.cluster.local:80`;
smoke resolves the
`envoy-internal.network.svc.cluster.local` Service DNS name and send
the logical `*-staging.devtom.ch` hostname as Host/TLS SNI (those
names exist only in LAN DNS); metering reaches Authentik and Hayai
reaches metering by their in-cluster Service DNS names — no
production namespace, no
external SMTP, no internet. Seed/reset Jobs additionally reach the
Kubernetes API via a Cilium entity policy. Mailpit is the only SMTP
destination; captured mail is synthetic and disposable.

## Contracts the staging Authentik blueprint (#510) must provide

Deterministic public identifiers (no hand-copying):

- Providers (merged blueprint #1169): slugs `hayai`, `hayai-api`,
  `hayai-metering-operator`, `hayai-portal` on the staging host, with
  deterministic client IDs `hayai-staging`, `hayai-staging-api`,
  `hayai-staging-metering-operator`, `hayai-staging-portal`. Browser
  has no audience override; machine audience is
  `https://app-staging.devtom.ch/api`. Issuers are
  `https://auth-staging.devtom.ch/application/o/<slug>/`, RS256,
  include-claims-in-id_token ON, invalidation flow
  `default-invalidation-flow`, password-only authentication flow with
  **no authenticator/MFA stage ever**.
- Groups: `hayai-users`, `hayai-api-detect|validate|parse|convert`,
  `hayai-metering-admins`, `hayai-customer-admins`,
  `hayai-customer-viewers`; scope mappings derive `hayai_scopes` from
  group membership and emit scalar `hayai_tenant_id`,
  `hayai_company_id`, `hayai_environment` (portal also
  `hayai_tenant_ids`, `hayai_customer_groups`).
- Metering service account whose API token is the
  `METERING_AUTHENTIK_API_TOKEN` field of 1Password item
  `hayai-staging-metering`; `METERING_AUTHENTIK_OAUTH_CLIENT_ID` must
  equal `hayai-staging-api`.
- Recovery email stage `hayai-recovery-email`, SMTP to
  `mailpit.hayai-staging.svc.cluster.local:1025`, staging sender,
  links on `auth-staging.devtom.ch`. Metering needs the stage UUID:
  the seed Job discovers it via the Authentik API (blueprint grants
  the metering role `view_emailstage`) and patches it into the
  metering deployment env each run; pinning the pk in the blueprint
  would retire that patch.
- Synthetic human users (operator/customer admin/customer viewer)
  with passwords from 1Password item `hayai-staging-users`
  (`OPERATOR_PASSWORD`, `CUSTOMER_ADMIN_PASSWORD`,
  `CUSTOMER_VIEWER_PASSWORD`) via blueprint `!Env`.
- Client secrets from 1Password items `hayai-staging-oidc`,
  `hayai-staging-api-oidc`, `hayai-staging-metering-operator-oidc`,
  `hayai-staging-portal-oidc` (field `CLIENT_SECRET` each), shared
  with the gateway ExternalSecrets by construction.

Blueprint merged in casetta #1169; gateway OIDC and API-key
provisioning converge once it applies. Seed starts immediately on
deploy (Job `hayai-staging-seed-initial`) and retries every
15 minutes until then — no manual step.

## Seed (immediate Job + CronJob repair every 15m, idempotent)

Flux creates Job `hayai-staging-seed-initial` as soon as the jobs
Kustomization applies, so first seeding starts on deploy rather
than at the next quarter-hour tick. CronJob `hayai-staging-seed`
then re-runs the same idempotent seed every 15 minutes as the
repair loop (after the blueprint/metering dependencies land, after
a reset, or after a failed run). The CronJob's `jobTemplate.spec`
is copied from the Job by a kustomize replacement, so there is one
pod spec to edit (`jobs/app/seed-job.yaml`); `force: true` on the
jobs Kustomization recreates the Job when that template changes,
so a seed change also reseeds immediately on deploy. Script
changes count too: the scripts ConfigMap name carries a
kustomize content hash (`disableNameSuffixHash` must stay off
in `jobs/app/kustomization.yaml`), so editing any script
renames the ConfigMap, changes the Job's volume
reference/template, and Flux recreates and reruns the Job on
deploy instead of waiting for the 15-minute repair tick.

`jobs/app/scripts/seed.py`, stdlib-only Python:

1. **Licence chain**: if `hayai-staging-license-chain` is absent or
   the intermediate expires within 14 days, generate a staging
   Ed25519 root + intermediate in-job. The root private key signs the
   intermediate certificate and is **discarded, never persisted**;
   only intermediate key/certificate + root public key are stored.
   Metering consumes it via optional envFrom (Reloader restarts it);
   staging Hayai trusts the staging root via
   `APP_METERING_LICENSE_ROOT_PUBLIC_KEY` in the generated Secret.
   That root public key is only the trust anchor for validating a
   licence; it is not a licence itself.
   The chain cannot cross-validate with production in either
   direction. No production key material is copied or referenced.
2. Customers: operator tenant `hayai-staging-operator-prod`
   (company `hayai-staging`) + 10 synthetic prod-profile tenants
   `staging-tenant-01-prod` .. `staging-tenant-10-prod`
   (companies `staging-company-01` .. `-10`), via metering
   `X-Admin-Token` APIs.
3. Synthetic price plans (1 minor unit/call, labelled staging-only),
   one HMAC instance + licence per tenant (operator instance
   `hayai-staging-saas` is the Hayai deployment's reporter identity).
   The operator licence then automatically gets the SaaS wildcard
   tenant-limits entry (`POST /api/v1/admin/licenses/{id}/tenant-limits`
   with `{"tenantLimits":[{"tenantId":"*"}]}`, prod profile limits
   per tenant, verified against the effective entry metering
   returns; idempotent on rerun). Staging metering allowlists only
   `hayai-staging-operator-prod`
   (`METERING_LICENSE_WILDCARD_ALLOWED_TENANT_IDS`), and metering
   startup reconciliation ensures the same wildcard, so no manual
   licence step exists. Until the metering #170 release is pinned,
   seed records `operator-wildcard-pending-metering-170` and the
   repair loop retries; the wildcard is signed into the licence
   Hayai fetches, no token reinstall.
   **Licence delivery (Thomas, 2026-12-19): no licence token is a
   required secret any more.** Seed issues the licences in metering
   (operator wildcard included, as above) but writes no licence
   token into the Hayai generated Secret or seed state, and staging
   sets no offline licence env/file. Hayai fetches its licence from
   metering at startup using its instance credential
   (`APP_METERING_CREDENTIAL_ID` / `APP_METERING_INSTANCE_SECRET`
   from the generated Secret); an offline licence env/file remains
   an optional alternative for deployments that cannot reach
   metering, unused in staging. Until the startup fetch succeeds
   Hayai runs **degraded at 1 request/minute**, then lifts to the
   licence limits once the fetched licence validates against the
   staging root public key. A stale `APP_METERING_LICENSE_TOKEN`
   left by an older seed is stripped from the generated Secret on
   the next seed run.
   **Tenant attribution (Thomas, 2026-12-19): no fixed tenant
   either.** `APP_METERING_TENANT_ID` is optional in Hayai; when
   set it pins usage to that tenant, when omitted Hayai attributes
   usage per header tenant (the gateway-asserted tenant of each
   request). Staging is a SaaS deployment, so seed writes no
   `APP_METERING_TENANT_ID` and strips a stale one left by an
   older seed from the generated Secret and seed state. The
   licence is unaffected: it is fetched by instance
   (`hayai-staging-saas`) and its operator wildcard tenant-limits
   entry covers every header tenant. Instance, contract,
   credential and staging root public key in the generated Secret
   stay exactly as before.
4. One API key per tenant through real metering/Authentik
   provisioning (all four `hayai:*` scopes, 365d validity).
5. Portal admin+viewer users per tenant via the metering admin JSON
   API (**dependency: selbert/hayai-metering#151**; until that
   release is pinned in staging, seed records
   `portal-users-pending-metering-151` in the generated ConfigMap
   and smoke gates on it). One recovery email (tenant-01 admin)
   proves the Mailpit path without flooding the sink.
6. Generated state: Secret `hayai-staging-generated` (Hayai reporter
   env -- instance/contract IDs, instance credential and staging
   licence root public key, deliberately **no**
   `APP_METERING_LICENSE_TOKEN` and **no** fixed
   `APP_METERING_TENANT_ID`; Hayai fetches its licence by instance
   at startup, degraded 1/min until fetched, and attributes usage
   per header tenant -- plus per-tenant API-key username/secret
   for smoke/k6 and seed state)
   and ConfigMap `hayai-staging-generated` (non-secret tenant/
   instance/contract IDs + seed status). Secrets never leave the
   cluster, never appear in logs/Git/issues.

Usage attribution: the Hayai reporter keeps one configured instance
identity (`hayai-staging-saas`, operator contract/credential, licence
fetched by instance with the operator wildcard), but with no fixed
`APP_METERING_TENANT_ID` configured, each conversion's usage is
attributed to its header tenant -- a conversion made with
`staging-tenant-01-prod`'s API key meters under
`staging-tenant-01-prod`, not under the operator tenant. The 10
tenant instances/licences additionally prove provisioning and the
licence chain per tenant.

## Smoke (CronJob `hayai-staging-smoke`, hourly)

`jobs/app/scripts/smoke.py` gates on: login redirects to staging
Authentik, portal public root + old-route 404, machine host has no
UI, anonymous/forged-header API 401, admin-token negative, seeded
registry present, licence chain mode, real token exchange with exact
tenant/company/environment/audience/issuer claims, wrong app-password
rejection, formats + agent instructions, a billable conversion
outcome, usage visible in staging metering invoice-data **under
the header tenant of the API key used** (not the operator tenant),
and the portal recovery message captured in Mailpit. Any failure exits
non-zero and is visible as a failed Job; there is no manual checklist.
Licence expectation for smoke: it must not assume a licence token
in Hayai's env/Secret. The billable conversion is expected to pass
once Hayai has fetched its licence with the instance credential;
if smoke runs in the window right after a Hayai start where the
fetch has not completed yet, Hayai is degraded to 1 request/minute,
so a rate-limited (429) conversion in that window is the degraded
mode working as designed, not a licence failure -- smoke should
retry/wait for the fetch rather than gate on a token being present.
Tenant expectation for smoke: it must not assume a fixed
`APP_METERING_TENANT_ID` in Hayai's env/Secret either. The billable
conversion's usage is expected in invoice-data under the header
tenant asserted for that request (the synthetic tenant whose API
key smoke used), attributed per tenant by the SaaS reporter --
usage landing under `hayai-staging-operator-prod` for a synthetic
tenant's conversion is a failure, not the expected shape.

## Reset (suspended Job `hayai-staging-reset`)

Staging is disposable. To hard-reset: open a reviewed PR renaming
the reset Job (e.g. `hayai-staging-reset-20261219-1`) and setting
`suspend: false`. The Job suspends Flux + seed/smoke, deletes staging
workloads, both database PVCs and generated state, clears Mailpit,
resumes Flux (recreating PVCs/workloads from Git, Authentik bootstrap
admin + blueprint reapply), resumes seed/smoke and triggers an
immediate seed run. Re-suspend/rename back in the next PR. The reset
ServiceAccount is namespace-scoped; production is unreachable.

## Secrets inventory (Thomas creates values; nothing else manual)

Vault `Kubernetes`, fresh staging-only values, never production
copies: `authentik-staging` (`SECRET_KEY`, `POSTGRES_PASSWORD`,
`BOOTSTRAP_PASSWORD`, `BOOTSTRAP_PASSWORD_HASH`),
`hayai-staging-oidc` / `hayai-staging-api-oidc` /
`hayai-staging-metering-operator-oidc` / `hayai-staging-portal-oidc`
(`CLIENT_SECRET`), `hayai-staging-metering` (`METERING_ADMIN_TOKEN`,
`POSTGRES_PASSWORD`, `METERING_AUTHENTIK_API_TOKEN`,
`METERING_AUTHENTIK_OAUTH_CLIENT_ID`,
`METERING_OPERATOR_GATEWAY_ASSERTION_SECRET`,
`METERING_OPERATOR_CSRF_SECRET`,
`METERING_PORTAL_GATEWAY_ASSERTION_SECRET`,
`METERING_PORTAL_CSRF_SECRET`,
`METERING_INSTANCE_SECRET_ENCRYPTION_KEY`), `hayai-staging-users`
(`OPERATOR_PASSWORD`, `CUSTOMER_ADMIN_PASSWORD`,
`CUSTOMER_VIEWER_PASSWORD`).

## Verification after merge (automated evidence)

Flux Kustomizations Ready, seed Job log `seed complete`, smoke Job
log `SMOKE PASSED`, dashboard `Hayai staging` shows only
`hayai-staging` series, and production rendering is unchanged
(diff touches only `kubernetes/apps/hayai-staging/**`).
