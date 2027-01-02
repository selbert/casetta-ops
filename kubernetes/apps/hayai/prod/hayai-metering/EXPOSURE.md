# Simplify prod cutover (#1351)

app.hayai.ch routes to the one Hayai app (metering codebase 2.9.0):
magic-link login, workbench, Bearer-key API, /admin by session admin
flag. portal.hayai.ch redirects to app.hayai.ch/, admin.hayai.ch to
app.hayai.ch/admin, metering.hayai.ch machine route unchanged.
Converter 3.21.0 is internal-only (no HTTPRoute, APP_INTERNAL_ENABLED,
internal token). Gateway does TLS/routing/rate-limiting only for the
app; no OIDC/JWT SecurityPolicy. Authentik deployment is retained
until post-cutover smoke, then retired separately. Rollback: revert
cutover PR (DB migrations additive; verify backup before merge).

# Metering exposure: operator UI, customer portal, machine API

Manual-merge runbook. Do not merge until every step below is done
and verified; metering stays internal-only until then.

## Hostnames (decided by Thomas, 2026-12-14)

Three hostnames, one surface each, no overlap:

| Hostname            | Surface                                                                                                                                                                                                                            | Auth                                                                                                                                                                                                       |
| ------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `admin.hayai.ch`    | Operator UI only (`/`, `/customers*`, `/instances*`, `/licenses*`, `/api-keys*`, `/billing*` incl. price-plans/reconciliation/usage/thresholds, `/expiry*`, `/audit*`, `/settings*`, `/agent*` read-only MCP, enabled, `/oauth2*`) | Authentik OIDC, group `hayai-metering-admins`                                                                                                                                                              |
| `portal.hayai.ch`   | Public login/contact root (`GET /` only, no customer data) + customer console (`/console*` incl. `/console/agent*` read-only MCP and `/console/instructions/mcp`, enabled, `/oauth2*`)                                             | Root public; console Authentik OIDC, groups `hayai-customer-admins` / `hayai-customer-viewers`, tenants/company/environment from verified `hayai_tenant_ids`/`hayai_company_id`/`hayai_environment` claims |
| `metering.hayai.ch` | Machine API only (three exact POST paths below)                                                                                                                                                                                    | Per-instance Ed25519 signature in the request body, verified by metering. No OIDC, no admin token, no UI, **no MCP**                                                                                       |

The machine paths, exactly as metering implements them
(`UsageEventsResource`, `LicensesResource` in hayai-metering):

- `POST /api/v1/usage-events:batch` — signed usage events
  (UUID idempotency keys, deduped; rejected batches return 422
  and stay queued on the reporter).
- `POST /api/v1/heartbeats` — signed liveness + queue depth.
- `POST /api/v1/licenses/revalidate` — signed revalidation;
  returns a freshly signed rolling license token, definitive
  refusal is 403 with a stable `LICENSE_*` code, and status is
  only revealed after the instance signature and binding check
  out (a stolen token alone cannot be renewed).

Everything else gets a gateway 404 on every hostname:
`/api/v1/admin/*` (the admin JSON API stays internal-only,
work namespace + `X-Admin-Token`, never a browser or machine
credential), `/q/*`, and each surface's paths on the other
hostnames (`/console` on admin, `/customers`, `/instances`, `/api-keys`,
`/billing`, `/settings` and `/portal` on portal, any UI path or GET on
metering). The operator
group grants no portal access (no impersonation); customers are
archived, never hard-deleted.

Gateway hardening on the machine route
(`app/backendtrafficpolicy.yaml`, `hayai-metering-machine`):
local rate limit 600/min per Envoy replica (legitimate load is
~2.2 req/min per Hayai instance: 200-event batches every 30s,
heartbeat every 5min, revalidation hourly — a 429 makes
reporters queue and retry, it does not lose events), 1Mi
request-body cap via `requestBuffer` (a full batch is tens of
KiB; larger gets 413), 30s request timeout instead of the
gateway-level disabled timeout. All spoofable headers are
stripped on the machine route (`X-Hayai-Operator-*`,
`X-Hayai-Customer-*`, `X-Hayai-Gateway-Assertion`,
`X-Admin-Token`, `Authorization`, `Cookie`): none of them mean
anything there, auth is the body signature. TLS is the
existing pattern: Cloudflare edge terminates public TLS for
the zone, the locally managed tunnel carries the three
hostnames to envoy-external, `originServerName` validates the
existing Envoy certificate. No hayai.ch origin certificate
and no Cloudflare dashboard tunnel change are needed.

Gatus: admin and portal are external endpoints (portal probes
the public `/` root, 200 login/contact); metering probes `/`
expecting the gateway 404,
which proves DNS + tunnel + Envoy host routing. There is no
safe unauthenticated GET on the machine hostname by design,
so backend/machine health remains metering's silent-instance
alerting plus the pod probes — do not add a health path
(`/q/*` must never be routed).

## Read-only MCP agent surfaces (hayai-metering #121, PR #140)

Two stateless MCP Streamable HTTP endpoints, split by audience,
read-only tools only (no API-key/licence/price-plan/settings
writes; metadata only, never secrets). Full contract:
`docs/AGENT-MCP.md` in hayai-metering.

| Surface  | Routed path                                                                                                                                        | Identity                                                                                                                                                  |
| -------- | -------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Customer | `POST https://portal.hayai.ch/console/agent/mcp`, `GET https://portal.hayai.ch/console/agent/instructions`, guide page `/console/instructions/mcp` | Existing portal OIDC (`hayai-portal` route): customer admin or viewer, tenant/company/environment only from the sign-in claims, never from tool arguments |
| Operator | `POST https://admin.hayai.ch/agent/mcp`, `GET https://admin.hayai.ch/agent/instructions`                                                           | Existing operator OIDC (`hayai-metering-operator` route): `hayai-metering-admins` only                                                                    |
| Machine  | **none** — `metering.hayai.ch` never routes `/agent*` or `/console*`                                                                               | n/a                                                                                                                                                       |

Routing needs no new SecurityPolicy, provider, scope mapping or
secret: the customer paths already ride the `/console` PathPrefix
on the `hayai-portal` HTTPRoute, and `/agent` is one more match on
the existing operator rule in `app/helmrelease.yaml`. Both inherit
their route-level OIDC SecurityPolicy, gateway assertion header
injection, identity-header stripping (`X-Hayai-Operator-*` on
portal, `X-Hayai-Customer-*` on admin, `X-Admin-Token` and
`Authorization` on both) and the 120s route timeout. Do not create
separate agent HTTPRoutes: a second route would need its own
policy and could drift from the console/operator contract.

**Both surfaces are enabled** by Thomas's decision on
2026-12-17. `app/helmrelease.yaml` sets
`METERING_AGENT_CUSTOMER_ENABLED: "true"` and
`METERING_AGENT_OPERATOR_ENABLED: "true"` explicitly (the app
default in `metering.agent.customer-enabled` /
`metering.agent.operator-enabled` remains off for
customer-hosted deployments; the explicit env wins over any
same-named field arriving via the `hayai-metering-secret`
envFrom, so a stray 1Password field cannot change a surface).
Metering `native-v2.0.0`, containing PR #140, is the pinned
image. Unauthenticated requests still redirect to the
Authentik login at the gateway (browser OIDC; headless agent
authentication is an open decision on #121, not solved by
these routes).

### Enablement state and rollback

The gateway routes merged in casetta #1145 while both flags
were `"false"`; this enablement change flips only the two
plain booleans in git, never 1Password/ExternalSecret values.
Flux rolls the pods; no Authentik, DNS or tunnel change is
needed. Run the MCP smoke checklist below immediately after
rollout. Rollback is flipping either flag back to `"false"`
(app 404 for that surface, routes inert); reverting the route
PR is only needed to remove `/agent` routing entirely.

Still open on #121, not decided by this change: write tools
(permanently UI-only vs per-tool opt-in), headless (non-browser)
agent authentication, and whether customer-hosted metering ever
defaults MCP on (recommendation: opt-in, off by default).

## Preconditions

1. A metering image containing the operator UI, public portal
   root and `/console` customer console is released **and
   pinned in this PR** (`native-v1.2.0` in
   `app/helmrelease.yaml`; main still pins 1.0.0 with the old
   `/portal` path). `native-v1.2.0` verified publicly
   pullable from GHCR (digest recorded in the helmrelease
   comment); smoke the deployed pod after merge (health,
   Flyway, signing-key chain mode, anonymous `/console` 401,
   `/portal` 404). Note the machine endpoints
   already exist in 0.3.1: if `metering.hayai.ch` is needed
   before the UI/portal image, split the machine route +
   tunnel ingress into its own PR instead of merging this one
   early.
2. Authentik groups exist: `hayai-metering-admins`,
   `hayai-customer-admins`, `hayai-customer-viewers`. Every
   account that can reach the browser hostnames has
   MFA/passkey (internet-facing login, same rule as
   `auth.hayai.ch`). The machine hostname needs **no**
   Authentik group, provider, application or scope mapping —
   do not create one; reporters authenticate by signature.
3. Portal users carry Authentik user attributes naming one
   company and its environment tenants: `hayai_company_id`,
   `hayai_tenant_ids` (list, e.g. dev+test+prod),
   `hayai_environment` (environments covered) and
   `hayai_tenant_id` (default tenant, must be in the list).
   A person serving two companies needs two identities.
   Full model: `../hayai/TENANT-ENVIRONMENT.md`.
4. Customer-hosted Hayai instances that will report here are
   registered in metering (instance + tenant + public key via
   the internal admin API) and configured with
   `app.metering.central-url=https://metering.hayai.ch`. The
   SaaS instance in the work namespace may keep using the
   internal Service URL (no tunnel dependency); either way the
   signature contract is identical.

## Manual step 1: Authentik scope mappings (browser surfaces only)

Envoy `claimToHeaders` only copies **scalar** claims, so group
membership must also be emitted as a comma-joined string.
Customization > Property Mappings > New > OAuth2/OIDC scope
mapping, twice:

- Name `Hayai metering operator`, scope name
  `hayai-metering-operator`, expression:

    ```python
    return {
        "groups": [g.name for g in request.user.ak_groups.all()],
        "hayai_operator_groups": ",".join(sorted(g.name for g in request.user.ak_groups.all())),
    }
    ```

- Name `Hayai portal`, scope name `hayai-portal`, expression:

    ```python
    def _csv(value):
        if isinstance(value, (list, tuple)):
            items = [str(v).strip() for v in value]
        else:
            items = [v.strip() for v in str(value or "").split(",")]
        return ",".join(sorted({v for v in items if v}))

    attrs = request.user.attributes
    tenant_ids = _csv(attrs.get("hayai_tenant_ids", "")) or attrs.get("hayai_tenant_id", "")
    return {
        "groups": [g.name for g in request.user.ak_groups.all()],
        "hayai_customer_groups": ",".join(sorted(g.name for g in request.user.ak_groups.all())),
        "hayai_tenant_id": attrs.get("hayai_tenant_id", ""),
        "hayai_tenant_ids": tenant_ids,
        "hayai_company_id": attrs.get("hayai_company_id", ""),
        "hayai_environment": _csv(attrs.get("hayai_environment", "")),
    }
    ```

Verify the attribute accessor against the live Authentik
version by inspecting a real ID token before merging (decode
it locally, never paste it into chat/PR). Empty tenant claim
fails closed in metering, which is the safe failure mode, but
the portal will not work until the claim is right.

## Manual step 2: Authentik providers + applications

Two confidential OAuth2/OIDC providers, each with its own
application. Common settings: grant types **authorization
code + refresh token only** (no client credentials), RS256
signing key, **Include claims in id_token: on**, scopes
`openid`, `profile`, `email` plus the custom scope above,
strict redirect URI matching.

|                            | Operator                                                       | Portal                                                   |
| -------------------------- | -------------------------------------------------------------- | -------------------------------------------------------- |
| Provider/application slug  | `hayai-metering-operator`                                      | `hayai-portal`                                           |
| Issuer                     | `https://auth.hayai.ch/application/o/hayai-metering-operator/` | `https://auth.hayai.ch/application/o/hayai-portal/`      |
| Redirect URI               | `https://admin.hayai.ch/oauth2/callback`                       | `https://portal.hayai.ch/oauth2/callback`                |
| Logout URI                 | `https://admin.hayai.ch/oauth2/logout`                         | `https://portal.hayai.ch/oauth2/logout`                  |
| Application policy binding | group `hayai-metering-admins` only                             | groups `hayai-customer-admins`, `hayai-customer-viewers` |
| Invalidation flow          | `default-invalidation-flow`                                    | `default-invalidation-flow`                              |

**Invalidation flow is load-bearing for logout.** A new
provider defaults to `default-provider-invalidation-flow`,
which ends only that application's session and deliberately
keeps the Authentik SSO session alive (no User Logout stage).
With it, `/oauth2/logout` clears the Envoy cookies, shows the
Authentik logout screen, redirects back — and Authentik
silently re-authenticates, so the UI reopens without a login
prompt (observed on admin.hayai.ch 2026-12-15). Select
`default-invalidation-flow` under **Advanced flow settings →
Invalidation Flow** on both providers so logout also ends the
Authentik session. Side effect, intended: the next login on
any Hayai surface asks for credentials again; existing Envoy
sessions on other hostnames keep working until they expire.

The providers' client IDs are filled into
`app/securitypolicy.yaml` (twice per policy: `oidc.clientID`
and JWT `audiences`), done 2026-12-15. Client IDs are not
secrets and belong in git, like the existing Hayai one. There
is no third provider for `metering.hayai.ch`.

## Manual step 3: 1Password (vault Kubernetes, no values in git)

Add four **distinct** fields to the existing item
`hayai-metering` (each `openssl rand -base64 48`, none reusing
the admin token or each other):

- `METERING_OPERATOR_GATEWAY_ASSERTION_SECRET`
- `METERING_OPERATOR_CSRF_SECRET`
- `METERING_PORTAL_GATEWAY_ASSERTION_SECRET`
- `METERING_PORTAL_CSRF_SECRET` (retired since the Quarkus
  framework CSRF migration, hayai-metering PR #78: unused,
  remove after deployment smoke; `METERING_OPERATOR_CSRF_SECRET`
  is mapped in `app/helmrelease.yaml` to
  `QUARKUS_REST_CSRF_TOKEN_SIGNATURE_KEY`, the framework CSRF
  token-signing key)

Create two gateway-only items, field `CLIENT_SECRET` = the
Authentik provider client secret:

- `hayai-metering-operator-oidc`
- `hayai-portal-oidc`

Client secrets must not go into the `hayai-metering` item: it
is extracted wholesale into the metering pod environment. The
machine surface needs no new 1Password field: instance public
keys live in metering's registry, instance private keys stay
on the Hayai instances, and the admin token is not a machine
credential.

## Manual step 4: Cloudflare DNS

In the `hayai.ch` zone, create proxied CNAME records `admin`,
`portal` and `metering` pointing at `external.devtom.ch`,
exactly like the existing `app`/`auth` records. external-dns
does not manage `hayai.ch`; do not add it to its domain
filters. The tunnel ingress for all three hostnames is in
this PR (locally managed cloudflared, nothing to change in
the Cloudflare tunnel dashboard). Creating DNS before merge
only yields tunnel 404s; merging before DNS leaves the
hostnames unresolvable. Either order is safe, both must exist
before smoke tests.

## Merge order

1. Metering 1.2.0 pinned in this PR, image verified
   pullable from GHCR; pod health verified in the
   post-merge smoke below.
2. Authentik steps 1-2, client IDs filled into this PR.
3. 1Password step 3 (ExternalSecrets sync green after merge;
   before merge they do not exist yet, so check the fields are
   present by eye in 1Password).
4. DNS step 4 (all three CNAMEs).
5. Merge this PR manually (never auto-merge; Authentik-facing).

Rollback: revert this PR. Routes, policies and tunnel ingress
disappear, metering returns to internal-only; no data
migration is involved. DNS records can stay (tunnel 404) or be
removed. Coordinate before rolling back once customer-hosted
instances report via `metering.hayai.ch`: their reporters
queue events and the license grace clock runs while the
centre is unreachable, so a long rollback eventually blocks
billable operations on those instances by design.

## Smoke tests after merge (all must pass)

Browser surfaces:

- `https://admin.hayai.ch/` unauthenticated redirects to the
  Authentik login (not a bare 401, not the dashboard).
- Operator login (admin group) shows the dashboard; create /
  archive / restore a throwaway customer works, CSRF token
  present in forms, no delete anywhere. `/instances`, `/licenses`,
  `/api-keys`, `/billing/price-plans` and `/settings`
  (rate-limit/audit-retention) load for the operator under the same
  OIDC/assertion contract; the global instance/API-key queues
  (metering #137) deep-link to the canonical nested customer pages.
- A logged-in non-admin gets 403 at the gateway and never
  sees metering data; an operator account on
  `portal.hayai.ch` gets 403 (no impersonation).
- `https://portal.hayai.ch/` unauthenticated shows only the
  public login/contact page (no customer data, forged identity
  headers change nothing); `/console` unauthenticated redirects
  to Authentik login; customer admin sees only their tenant,
  viewer is read-only (writes 403), a user without
  `hayai_tenant_id` is refused; `/portal` returns gateway 404.
- Header spoofing: `curl` with forged `X-Hayai-Operator-*`,
  `X-Hayai-Customer-*` and `X-Hayai-Gateway-Assertion` headers
  (no session, and with a non-privileged session) never yields
  operator/portal access; gateway-set values win.
- Logout via `/oauth2/logout` on each hostname shows the
  Authentik logout screen and afterwards the surface asks for
  credentials again (no silent re-login); this requires the
  provider invalidation flow above.

MCP agent surfaces (#121; both enabled 2026-12-17 — run the
enabled checks immediately after rollout):

- Unauthenticated requests to both MCP paths redirect to the
  Authentik login like the rest of the surface. If a surface is
  rolled back to `"false"`, its signed-in instructions path
  returns metering's 404 (not a gateway 404, not data).
- Enabled customer: viewer and admin sessions both get
  `GET /console/agent/instructions` 200 and a JSON-RPC
  `initialize` + `tools/list` on `POST /console/agent/mcp`
  listing only the read-only `hayai_my_*` /
  `hayai_explain_refusal` tools; `hayai_my_usage` returns only
  the signed-in tenant's usage, a crafted `tenantId` argument is
  refused, and no result contains an API-key secret, licence
  token, app password or subject/credential hash.
- Enabled operator: admin session gets
  `GET /agent/instructions` 200 and `tools/list` with only the
  read-only operator tools; a non-admin session gets gateway 403;
  a customer session on `admin.hayai.ch/agent/mcp` never reaches
  metering data, and an operator session on
  `portal.hayai.ch/console/agent/mcp` gets 403 (no impersonation).
- Forged `X-Hayai-Customer-*` / `X-Hayai-Operator-*` /
  `X-Hayai-Gateway-Assertion` headers on either MCP path (no
  session, and with a non-privileged session) change nothing;
  `GET .../mcp` answers 405, an unknown tool/method is refused
  with a stable code, and `/console/instructions/mcp` renders the
  guide page for a signed-in customer only.

Machine surface (`metering.hayai.ch`):

- `GET /`, `GET /customers`, `GET /instances`, `GET /api-keys`,
  `GET /billing`, `GET /settings`, `GET /console`, `GET /portal`,
  `GET /oauth2/...` and `GET` on each machine path return gateway
  404 (no UI, POST-only).
- `POST /api/v1/usage-events:batch` with `{}` or
  `{"events":[]}` returns metering's 400 `EMPTY_BATCH` (proves
  the request reached metering, not a gateway 404); an
  unsigned/forged event returns 422 `INGESTION_REJECTED`.
- `POST /api/v1/heartbeats` with an unsigned/garbage body
  returns 422; `POST /api/v1/licenses/revalidate` with a
  garbage body returns 403 with a stable `LICENSE_*` code and
  no token.
- A real signed batch from a registered test instance returns
  200 with accepted/duplicates counts, a signed heartbeat 200
  `{"status":"ok"}`, and a signed revalidation 200 with a
  fresh rolling token. Re-sending the same batch counts as
  duplicates, not double-billing.
- Forged `X-Admin-Token`, `Authorization: Bearer ...`,
  `X-Hayai-*` identity headers and cookies on machine POSTs
  change nothing: still 400/422/403 as above, never accepted.
- A body larger than 1Mi returns 413; a flood beyond the rate
  limit returns 429 (test briefly, then stop — reporters
  queue meanwhile). A normal signed batch still succeeds
  afterwards.

Path isolation, all hostnames:

- `/api/v1/admin/customers` (and any `/api/v1/admin/*`) and
  `/q/health` return gateway 404 on admin, portal **and**
  metering, with and without a session and with a valid
  `X-Admin-Token` header.
- The machine POST paths return gateway 404 on `admin.` and
  `portal.`; the browser paths return gateway 404 on
  `metering.`.
- MCP path isolation: `/agent/mcp` and `/agent/instructions`
  return gateway 404 on `portal.` and `metering.`;
  `/console/agent/mcp`, `/console/agent/instructions` and
  `/console/instructions/mcp` return gateway 404 on `admin.` and
  `metering.` — with and without a session. There is no MCP
  endpoint on the machine hostname in any state.
- Direct in-cluster call to the metering Service with forged
  identity headers but no assertion secret is refused by
  metering (401/403), and from a non-work namespace cannot
  connect at all (NetworkPolicy).
- Internal paths still work: SaaS Hayai usage/license calls
  and admin API automation from the work namespace unchanged;
  metering pod Ready, Postgres reachable from the app pod
  only.
- Gatus shows all three hostnames as external endpoints and
  green (metering green = expected 404); SecurityPolicies
  report Accepted, ExternalSecrets synced.
