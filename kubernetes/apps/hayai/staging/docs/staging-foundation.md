# Hayai staging foundation and full-stack preparation (hayai#511)

Status: foundation + full stack + seed/reset/smoke prepared in the
same PR; see staging-stack.md for topology, contracts and runbook. Parent epic hayai#509; load testing hayai#507;
Authentik-as-code hayai#357.

## Decisions in force (Thomas, 2026-12-18)

- Internal-only hostnames: `auth-staging.devtom.ch`,
  `app-staging.devtom.ch`, `admin-staging.devtom.ch`,
  `portal-staging.devtom.ch`, `metering-staging.devtom.ch`. No public
  staging DNS, Cloudflare tunnel or certificate surface.
- Mailpit is the only staging SMTP destination. No real SMTP/delivery.
- Staging data is synthetic, disposable and resettable.
- Aggregate staging ceiling: **6 CPU / 6GiB** (raised from
  4 CPU / 4GiB by Thomas on 2026-12-18), enforced by namespace
  ResourceQuota on requests and limits. The k6 generator is accounted
  separately and does not run in `hayai-staging`.
- **Reviewed staging pin PRs only**: explicit version+digest candidate
  pin to staging, staging smoke, then a separate reviewed production
  pin PR with the same digest, merged manually by Thomas. No automatic
  pin update, auto-merge or auto-promotion.

## What the foundation change applies

- `foundation/resourcequota.yaml`: 6 CPU / 6GiB aggregate ceiling plus
  pod/PVC/service guardrails.
- `foundation/limitrange.yaml`: explicit-resource backstop for chart
  sidecars/init containers; load-test cells still set their own
  requests/limits inside the quota.
- `foundation/networkpolicy.yaml`: staging pods may reach each other
  and cluster DNS; ingress only from staging itself, the internal
  Envoy namespace (ports 80/8080) and Prometheus metrics scraping
  (8080). Staging cannot reach production or external SMTP.
- `foundation/mailpit.yaml`: one internal-only Mailpit sink, pinned by
  version+digest, capped at 1000 messages, disposable `emptyDir`
  storage, no HTTPRoute. Captured mail is verified by the smoke Job
  through the cluster-internal Mailpit API; no route is exposed. Captured links/tokens are staging
  credentials: never paste them into chat or issues.
- Every staging container carries explicit CPU and memory limits;
  the LimitRange default (250m/256Mi) is only a backstop for chart
  sidecars/init containers. Limit budget: Authentik 1500m/2048Mi
  (server + worker restored to 500m/768Mi each, PostgreSQL
  500m/512Mi) + Mailpit 100m/96Mi + Hayai 1x(700m/416Mi) +
  metering 250m/320Mi + metering PostgreSQL 500m/320Mi =
  3050m / 3200Mi steady state; seed + smoke Jobs together reach
  3250m / 3392Mi (55.2% of `limits.memory`); worst-case surge
  (extra Hayai + metering pods plus both Jobs) peaks at
  4200m / 4128Mi, inside 6 CPU / 6GiB with headroom for Authentik
  rolling-update surge as well.
  One baseline Hayai replica preserves the load-test pod size;
  load cells scale replicas explicitly.
  Final load-test cell sizing is measured by hayai#507, not
  assumed here.

Merge order: this foundation may merge before or after the Authentik
unsuspend PR, manually by Thomas on green checks on the exact head.
If it merges first, Mailpit and the quota/isolation policies apply
while Authentik remains suspended. Never auto-merge casetta/Authentik.

## Secrets inventory

Staging-only 1Password items (vault `Kubernetes`, fresh generated
values, never production copies). Deterministic public client IDs
are declared in Git (see staging-stack.md contracts); only secret
values come from 1Password:

| Item                                   | Fields                                                                                                                                                                                                                                                                                                                 | Purpose                                                                                    |
| -------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| `authentik-staging`                    | `SECRET_KEY`, `POSTGRES_PASSWORD`                                                                                                                                                                                                                                                                                      | staging Authentik + its PostgreSQL                                                         |
| `hayai-staging-oidc`                   | `CLIENT_SECRET`                                                                                                                                                                                                                                                                                                        | gateway browser provider client secret                                                     |
| `hayai-staging-metering-operator-oidc` | `CLIENT_SECRET`                                                                                                                                                                                                                                                                                                        | gateway operator provider client secret                                                    |
| `hayai-staging-portal-oidc`            | `CLIENT_SECRET`                                                                                                                                                                                                                                                                                                        | gateway portal provider client secret                                                      |
| `hayai-staging-metering`               | `METERING_ADMIN_TOKEN`, `METERING_AUTHENTIK_API_TOKEN`, `METERING_AUTHENTIK_OAUTH_CLIENT_ID`, `POSTGRES_PASSWORD`, `METERING_OPERATOR_GATEWAY_ASSERTION_SECRET`, `METERING_OPERATOR_CSRF_SECRET`, `METERING_PORTAL_GATEWAY_ASSERTION_SECRET`, `METERING_PORTAL_CSRF_SECRET`, `METERING_INSTANCE_SECRET_ENCRYPTION_KEY` | staging metering env, its PostgreSQL, gateway assertion copies, instance-secret encryption |

Notes: the staging licence chain is generated in-cluster by the seed
Job (ephemeral staging root, discarded after signing the
intermediate) and must not cross-validate with production trust
roots; no licence key field is needed in 1Password. `METERING_INSTANCE_SECRET_ENCRYPTION_KEY` is
the env form of `metering.instance-secret-encryption-key` (Base64
32 bytes) and fails closed when unset. OIDC client secrets stay in
gateway-only items, never in the metering env item. GHCR packages are pulled the same way as production (same images);
do not widen package visibility to make staging work.

## Verification after merge

Automated evidence only: Flux Kustomizations Ready, seed Job log
`seed complete`, smoke Job log `SMOKE PASSED`, staging dashboard
shows only `hayai-staging` series. Production rendering is
unchanged: this change touches only
`kubernetes/apps/hayai/staging/**`.

## Automation rule (Thomas, 2026-12-18)

No manual staging setup steps. Thomas only creates staging-only secret
values in 1Password and merges reviewed PRs. Everything else is GitOps:
one auto-instantiated staging Authentik blueprint (`instantiate: "true"`,
deterministic public client IDs, secrets via `!Env`/ExternalSecrets, no MFA
flow in staging ever), full Hayai/metering/PostgreSQL/gateway/dashboard
stack, and idempotent seed/reset/smoke Jobs. No kubectl setup commands, no
Authentik UI configuration, no blueprint-by-blueprint approval, and no
hand-copying client IDs or generated secrets. Generated tenant credential
IDs/secrets stay in in-cluster generated ConfigMap/Secrets consumed by
Hayai, smoke and k6. A non-automatable step is a blocker to fix in
code/manifests, not a runbook task.

Additional secret inventory for the automated stack: machine provider item
`hayai-staging-api-oidc` (`CLIENT_SECRET`, blueprint-only) and synthetic
human passwords item `hayai-staging-users` (`OPERATOR_PASSWORD`,
`CUSTOMER_ADMIN_PASSWORD`, `CUSTOMER_VIEWER_PASSWORD`). The machine OAuth
client ID is the deterministic public value `hayai-staging-api`, not a
1Password field.
