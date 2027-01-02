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

# Hayai app exposure: browser, machine API, agent MCP

Manual-merge runbook. Gateway contract: `app/securitypolicy.yaml`
(authorization) + `app/helmrelease.yaml` (routes, header stripping,
enablement env). Tenant/company/environment claims:
`TENANT-ENVIRONMENT.md`. Metering surfaces: `../hayai-metering/EXPOSURE.md`.

## Surfaces (app.hayai.ch only)

| Surface            | Paths                                                         | Auth                                                                                                                                                                   |
| ------------------ | ------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Browser UI         | `/`, workbench, `/oauth2/*`, exact `/q/openapi` + `/q/health` | Authentik OIDC (browser provider `hayai`), session cookie                                                                                                              |
| Browser API        | `/api/v1/documents/*` with OIDC session cookie                | OIDC + forwarded-token JWT (`hayai-browser`), per-operation `hayai:*` scope                                                                                            |
| Machine API        | `/api/v1/documents/*` with `Authorization: Bearer …`          | Machine JWT (provider `hayai-api`, aud `https://app.hayai.ch/api`), per-operation scope; tenant/company/environment/scopes asserted as `X-Hayai-*` headers from claims |
| Agent (hayai #361) | `GET /api/v1/agent/instructions`, `POST /api/v1/agent/mcp`    | Machine JWT only (`hayai-api`); any registered tenant scope (`detect`/`validate`/`parse`/`convert`, one gateway rule per scope); app enforces per-tool scope/tenancy   |
| Anonymous `/api/*` | everything else under `/api` without cookie/header            | 401 JSON direct response, never a login redirect                                                                                                                       |

Agent routing needs no new HTTPRoute: both paths ride the existing
`hayai-api` route (`/api` PathPrefix + Authorization-header match),
so its header stripping (client copies of `X-Hayai-Issuer`,
`X-Hayai-Audience`, `X-Hayai-Gateway-Assertion` and the customer
headers never reach the app; tenant headers are asserted by the
JWT `claimToHeaders` mapping) and its timeout behaviour (none set,
consistent with `/api/v1/documents/*`) apply unchanged. There is
no browser/OIDC agent route and no agent path on any other
hostname.

**The agent surface is enabled for the SaaS test (Thomas,
2026-12-17, hayai #361).** `app/helmrelease.yaml` sets
`APP_AGENT_ENABLED: "true"` explicitly. Rollback is flipping it back
to `"false"`: an authenticated machine request to either agent path
then gets the app's 404 — fail-closed, routes inert.
Unauthenticated requests are refused at the gateway (401 JSON on
the anonymous `/api` route; a token with no tenant scope is denied
by the default-deny SecurityPolicy).

Manifest-auth decision (Thomas, hayai #361): the manifest describes
the current SaaS machine login so an agent can exchange its
per-tenant API key itself; any registered tenant scope may reach
instructions/MCP, with per-tool enforcement in the app — no
dedicated agent scope/group and no OAuth protected-resource
metadata for this step.

## Enablement

Hayai 3.8.0 (agent surface included) is pinned/deployed and the
gateway routes are merged. This change flips `APP_AGENT_ENABLED` to
`"true"` (plain boolean in git, never a secret; no Authentik, DNS or
tunnel change) for the Muse SaaS test in hayai
`docs/agent-api-mcp.md`. Manual merge only. Rollback: back to
`"false"` (app 404, routes inert).

## Smoke / path isolation

- While disabled: machine token (any tenant scope)
  `GET /api/v1/agent/instructions` and `POST /api/v1/agent/mcp`
  return the app 404; no token returns gateway 401 JSON; a token
  with no `hayai:*` scope is gateway-denied.
- Enabled: instructions 200 and MCP `initialize` + `tools/list`
  succeed with a machine token; tools only act within the token's
  tenant/scopes; forged `X-Hayai-Tenant-Id` / `-Scopes` /
  `-Gateway-Assertion` headers change nothing.
- Path isolation: `/api/v1/agent/*` returns gateway 404 on every
  other hostname (admin/portal/metering/auth); browser session
  alone (no machine token) does not reach the agent surface;
  `/q/*` other than exact `/q/openapi` + `/q/health` still does
  not expose app endpoints (redirect/404 as today, `/q/metrics`
  never routed).
- Regression: browser login + conversion and machine
  detect/validate/parse/convert/batch/preflight still work;
  logout still works (browser `aud` untouched).
