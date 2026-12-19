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
| Hayai app/API/agent | `app-staging.devtom.ch`      | `hayai/` (1 baseline replica; load cells scale explicitly)                |
| Operator UI         | `admin-staging.devtom.ch`    | `metering/` (1 replica)                                                   |
| Customer portal     | `portal-staging.devtom.ch`   | `metering/`                                                               |
| Machine metering    | `metering-staging.devtom.ch` | exact usage/heartbeat/licence POSTs only                                  |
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

1. **Licence chain (staging metering only, interim)**: if
   `hayai-staging-license-chain` is absent or the intermediate
   expires within 14 days, generate a staging Ed25519 root +
   intermediate in-job. The root private key signs the intermediate
   certificate and is **discarded, never persisted**; only
   intermediate key/certificate + root public key are stored, and
   only staging metering consumes them via optional envFrom
   (Reloader restarts it). This chain exists solely so staging
   metering's own licence APIs keep working for provisioning tests.
   **Hayai does not trust it**: seed writes no
   `APP_METERING_LICENSE_ROOT_PUBLIC_KEY` into the generated Secret
   (and strips a stale one left by an older seed), staging Hayai
   runs the default prod profile with no root override, and Hayai
   validates licences against the production root hardcoded in the
   application. Licences staging metering mints therefore do not
   validate in Hayai. Staging metering must never be given the
   production intermediate: holding it is exactly what would let
   it mint licences Hayai trusts. The trusted staging licence is
   issued by production metering instead -- see "Staging licence
   via the production intermediate (plan)" below. No production
   key material is copied or referenced by the current stack.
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

## Staging licence via the production intermediate (plan)

Not yet implemented. This is the agreed shape for giving staging
Hayai a licence it actually trusts, without weakening the trust
model. The one hard rule: **the production intermediate private
key stays in production metering only.** Whoever holds it can mint
licences every Hayai validates against the hardcoded production
root, so it is never copied to staging metering, the seed Job, or
any staging Secret -- and neither is the production root private
key (which production metering itself does not hold online; it
only signed the intermediate). Staging metering therefore can
never mint a Hayai-trusted licence, by construction.

Concrete flow, preferred (online fetch/revalidate):

1. In **production metering / operator admin**, the operator
   creates a dedicated, clearly labelled staging subject: customer/
   tenant for company `hayai-staging`, environment `prod` (matching
   staging Hayai's `APP_METERING_EXPECTED_COMPANY_ID` /
   `APP_METERING_EXPECTED_ENVIRONMENT`), a contract and an instance
   for the staging Hayai deployment, with the operator wildcard
   tenant-limits entry (production metering's wildcard allowlist
   gains exactly this tenant) and limits sized for staging/k6.
   It is synthetic and non-billable: no price plan that can invoice
   a real customer, and it is named so nobody mistakes it for one.
2. Production metering issues the licence for that instance,
   signed by the production intermediate. Hayai validates the
   chain intermediate -> hardcoded production root, exactly as in
   production. No root override, no test profile, no staging root
   anywhere in Hayai.
3. Only a **scoped licence credential** crosses into staging: the
   instance credential Hayai uses to fetch/revalidate its licence
   from production metering, delivered as a Secret via
   ExternalSecret/1Password (never Git, never printed), separate
   from the staging reporter credential. This needs Hayai to
   support a licence endpoint/credential distinct from the usage
   reporter endpoint/credential (e.g.
   `APP_METERING_LICENSE_CENTRAL_URL` pointing at production
   metering's machine licence routes while
   `APP_METERING_CENTRAL_URL` stays staging metering), or, if the
   licence is bound to the reporter instance identity, a decision
   that the same instance id is registered in both meterings with
   separate credentials per side. That Hayai/metering prerequisite
   is the main open implementation item; casetta only wires the
   resulting env/Secret once it exists.
4. Staging Hayai fetches at startup and revalidates on the existing
   interval/grace settings against production metering, so expiry,
   limit changes and revocation in the production admin take
   effect in staging without a redeploy. The gateway route from
   staging Hayai to production metering exposes only the exact
   licence fetch/revalidate POSTs, like the existing machine
   routes.
5. **Staging metering becomes usage-only** for the Hayai
   deployment: usage/heartbeat reporting, invoice-data, portal and
   admin provisioning tests, synthetic tenants and API keys. Its
   interim ephemeral chain (seed step 1) can then be removed --
   `ensure_license_chain`, the `hayai-staging-license-chain`
   Secret/envFrom, and seed licence issuance -- or kept only as an
   explicitly untrusted metering-API test fixture. Either way it
   must never again be wired into Hayai's trust.

Interim alternative if the split licence endpoint takes long
(offline token): the operator issues the same production licence
in the production admin, exports the token once, stores it in
1Password, and an ExternalSecret injects it into staging Hayai as
the offline licence env/file. No production connectivity and no
shared credential, but the token is a bearer secret sitting in
staging, revocation only bites at expiry/rotation, and rotation
before expiry becomes a manual operator task (seed/smoke should
warn on approaching expiry). Prefer the online flow; use offline
only as a bridge, with a short licence validity.

Verification when implemented: generated Secret and Hayai pod env
contain no `APP_METERING_LICENSE_ROOT_PUBLIC_KEY` and no
`QUARKUS_PROFILE` override; Hayai reports a validated licence
whose intermediate is the production one; a licence minted by
staging metering is rejected (negative test); revoking the
staging licence in production admin drops staging Hayai to
degraded after the revalidation grace; usage still lands in
staging metering invoice-data under the header tenant.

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
The smoke "licence chain mode" check only proves staging
metering's interim chain is loaded; it says nothing about Hayai
trusting staging-minted licences (it must not).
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
