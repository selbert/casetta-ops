# Hayai staging full stack, seed, reset and smoke (hayai#511/#512/#513)

Automation rule (Thomas, 2026-12-18): the only manual staging steps
are creating staging-only secret values in 1Password and merging
reviewed PRs. Everything below converges from Git via Flux, the
staging Authentik blueprint (#510) and in-cluster Jobs. No kubectl
setup, no Authentik UI configuration, no MFA in staging ever, no
hand-copying client IDs or generated secrets.

## Topology (namespace `hayai-staging`, internal-only)

| Surface             | Host (envoy-internal only)   | Workload                                                                  |
| ------------------- | ---------------------------- | ------------------------------------------------------------------------- |
| Authentik           | `auth-staging.devtom.ch`     | `authentik/` (existing)                                                   |
| Hayai one app       | `app-staging.devtom.ch`      | `metering/` codebase app (UI, magic link, workbench, Bearer API)          |
| Admin (redirect)    | `admin-staging.devtom.ch`    | 302 -> `app-staging.devtom.ch/admin` (operator flag in the one app)       |
| Portal (redirect)   | `portal-staging.devtom.ch`   | 302 -> `app-staging.devtom.ch/` (no portal surface)                       |
| Machine metering    | `metering-staging.devtom.ch` | exact usage/heartbeat/licence POSTs only                                  |
| Converter (engine)  | no hostname, no HTTPRoute    | `hayai/` internal-only; called by the app over the cluster network        |
| Mailpit             | cluster-internal only        | `foundation/mailpit.yaml`, SMTP 1025, UI/API 8025, no route               |
| Grafana             | existing internal Grafana    | dashboard UID `hayai-staging`, queries scoped `namespace="hayai-staging"` |

Flux order: `authentik-staging` -> `hayai-staging-metering` ->
`hayai-staging-hayai` + `hayai-staging-jobs` ->
`hayai-staging-dashboard`, with health checks on
HelmReleases/deployments. Jobs deliberately do not depend on
Hayai being ready: the seed writes the generated Secret Hayai
reads, so a seed fix may be what a new Hayai image needs to
start; depending on Hayai deadlocked exactly that on
2026-12-19 (seed stripping `APP_METERING_ENABLED` for Hayai
3.14.1 never applied because the new pod refused the stale
env and Hayai never became ready).
Production manifests and rendering are untouched; every file in this
stack lives under `kubernetes/apps/hayai/staging/**`.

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

- both Jobs) peaks at 4200m / 4128Mi, inside the ceiling with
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

1. **Licence chain (1Password, root-signed staging intermediate)**:
   staging metering loads `METERING_LICENSE_INTERMEDIATE_KEY` /
   `METERING_LICENSE_INTERMEDIATE_CERTIFICATE` /
   `METERING_LICENSE_ROOT_PUBLIC_KEY` from the 1Password item
   `hayai-staging-metering` via ExternalSecret. The intermediate
   is generated offline and signed by the production root
   (1-year validity, Thomas 2026-12-19), so staging licences
   validate against the root hardcoded in Hayai; the production
   intermediate key never enters staging, and no chain Secret is
   hand-patched or seed-generated. Rotate before expiry by
   replacing the two intermediate fields in 1Password.
2. Customers: 10 synthetic prod-profile tenants
   `staging-tenant-01-prod` .. `staging-tenant-10-prod`
   (companies `staging-company-01` .. `-10`), via metering
   `X-Admin-Token` APIs. The operator tenant
   `hayai-staging-operator-prod` (company `hayai-staging`) is
   **not** seeded here: the shared operator-bootstrap Job
   (`jobs/app/bootstrap-job.yaml` + CronJob repair, script in
   `kubernetes/apps/hayai/shared/hayai-operator-bootstrap`, the same Job
   production runs in `work` with prod `BOOTSTRAP_*` values) owns
   the operator customer/instance (`hayai-staging-saas`)/
   licence/SaaS wildcard tenant-limits entry/identity Secret
   (`hayai-metering-instance-secret`, Hayai envFrom) in both
   environments. Seed waits for that tenant, then adds only the
   labelled synthetic operator price plan + API key. Staging
   metering allowlists only `hayai-staging-operator-prod`
   (`METERING_LICENSE_WILDCARD_ALLOWED_TENANT_IDS`), and metering
   startup reconciliation ensures the same wildcard, so no manual
   licence step exists; the wildcard is signed into the licence
   Hayai fetches, no token reinstall.
3. Synthetic price plans (1 minor unit/call, labelled staging-only),
   one HMAC instance + licence per synthetic tenant.
   **Licence delivery (Thomas, 2026-12-19): no licence token is a
   required secret any more.** Seed issues the licences in metering
   (operator wildcard included, as above) but writes no licence
   token into the Hayai generated Secret or seed state, and staging
   sets no offline licence env/file. Hayai fetches its licence from
   metering at startup using its instance credential
   (`APP_METERING_CREDENTIAL_ID` / `APP_METERING_INSTANCE_SECRET`
   from `hayai-metering-instance-secret`); an offline licence
   env/file remains
   an optional alternative for deployments that cannot reach
   metering, unused in staging. Until a fetched licence validates
   Hayai runs **degraded at 1 request/minute**. Right now the
   licence it fetches is minted by staging metering under the
   interim staging chain, so it does **not** validate against the
   production root hardcoded in Hayai and staging Hayai stays
   degraded until the production-issued staging licence below is
   delivered; that is the accepted interim state, not a seed
   failure. A stale `APP_METERING_LICENSE_TOKEN` or
   `APP_METERING_LICENSE_ROOT_PUBLIC_KEY` left by an older seed is
   stripped from the generated Secret (and seed state) on the next
   seed run.
   **Tenant attribution (Thomas, 2026-12-19): no fixed tenant
   either.** `APP_METERING_TENANT_ID` is optional in Hayai; when
   set it pins usage to that tenant, when omitted Hayai attributes
   usage per header tenant (the gateway-asserted tenant of each
   request). Staging is a SaaS deployment, so seed writes no
   `APP_METERING_TENANT_ID` and strips a stale one left by an
   older seed from the generated Secret and seed state. The
   licence is unaffected: it is fetched by instance
   (`hayai-staging-saas`) and its operator wildcard tenant-limits
   entry covers every header tenant. Instance, contract and
   credential in the generated Secret stay exactly as before; no
   root public key is written there any more.
4. One API key per tenant through real metering/Authentik
   provisioning (all four `hayai:*` scopes, 365d validity).
5. Portal admin+viewer users per tenant via the metering admin JSON
   API (**dependency: selbert/hayai-metering#151**; until that
   release is pinned in staging, seed records
   `portal-users-pending-metering-151` in the generated ConfigMap
   and smoke gates on it). One recovery email (tenant-01 admin)
   proves the Mailpit path without flooding the sink.
6. Generated state: Secret `hayai-staging-generated` (deliberately
   **no** operator identity -- that is
   `hayai-metering-instance-secret` from the operator-bootstrap
   Job, and seed strips a stale identity an older seed wrote --
   **no** `APP_METERING_LICENSE_TOKEN`, **no**
   `APP_METERING_LICENSE_ROOT_PUBLIC_KEY`, **no**
   `APP_METERING_ENABLED` (metering is always on in Hayai 3.14.1
   and a leftover switch refuses startup; seed strips a stale
   one) and **no** fixed
   `APP_METERING_TENANT_ID`; Hayai fetches its licence by instance
   at startup, degraded 1/min until a production-issued licence
   validates, and attributes usage per header tenant -- plus
   per-tenant API-key username/secret for smoke/k6 and seed state)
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

## Staging licence: root-signed staging intermediate

Implemented shape (Thomas, 2026-12-19): a dedicated staging
intermediate, generated offline and signed by the production
root with 1-year validity, stored in the 1Password item
`hayai-staging-metering` and delivered by ExternalSecret.
Staging metering mints licences Hayai validates against its
hardcoded production root; the production intermediate key
never enters staging, and no chain Secret is hand-patched or
seed-generated. Rotate before expiry by replacing the two
intermediate fields in 1Password (ExternalSecret sync +
Reloader restart metering; Hayai refetches). The
`METERING_LICENSE_ROOT_PUBLIC_KEY` field becomes redundant
once metering hardcodes the root (hayai-metering#182).

## Simple-target routing cutover (casetta-ops#1351)

Staging mirrors the simple target: one app at
`app-staging.devtom.ch` (metering codebase, Qute UI + magic-link
login + workbench + Bearer-key API on the same host; no separate
api-staging host until DNS/listener coverage and the API base path
are confirmed), gateway TLS/routing/header-strip/rate-limit only
(no OIDC/JWT SecurityPolicy), converter internal-only (no
HTTPRoute), `portal-staging`/`admin-staging` redirect-only,
`metering-staging` machine route unchanged. Authentik staging
stays deployed but no Hayai route uses it after cutover; its
removal is a separate later decision.

Merge order (Thomas merges casetta manually): new app release
deployed to staging with magic-link/Bearer/workbench enabled and
Mailpit SMTP -> smoke job rewritten (magic-link via Mailpit,
Bearer test-key conversion, revoked-key refusal, portal/admin
redirect, converter unreachable via gateway, forged identity
headers ignored, licence machine path) -> this routing PR ->
smoke green. Merging routing before the app release breaks the
hourly Authentik smoke and the converter workbench/API.
Rollback = revert the routing PR (old routes/policies return;
sessions/old keys are the migration lane's concern, not routing).

Secrets: all app secrets live in the one 1Password item
`hayai-staging-app` (see metering/app/externalsecret.yaml for the
exact field list: existing values copied from
`hayai-staging-metering`, plus new `METERING_API_KEY_PEPPER` and
`INTERNAL_TOKEN`; Authentik fields not copied). The converter
receives only `INTERNAL_TOKEN` via its own ExternalSecret.
Bootstrap-generated machine identity
(`hayai-metering-instance-secret`) and seed state
(`hayai-staging-generated`) stay separate.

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
or a licence root override in Hayai's env/Secret. Until the
production-issued staging licence below lands, Hayai is degraded
to 1 request/minute by design (the staging-chain licence it
fetches does not validate against the hardcoded production root),
so smoke must not gate on licensed limits and a rate-limited (429)
conversion under load is the degraded mode working as designed,
not a licence failure. Once the production licence flow lands,
the billable conversion is expected to pass at licence limits
after Hayai has fetched/revalidated that licence; smoke should
retry/wait for the fetch rather than gate on a token being present.
The smoke "licence chain mode" check proves staging metering's
root-signed intermediate is loaded.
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
(diff touches only `kubernetes/apps/hayai/staging/**`).
