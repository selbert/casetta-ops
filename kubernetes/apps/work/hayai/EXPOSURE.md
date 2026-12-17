# Hayai app exposure: browser, machine API, agent MCP

Manual-merge runbook. Gateway contract: `app/securitypolicy.yaml`
(authorization) + `app/helmrelease.yaml` (routes, header stripping,
enablement env). Tenant/company/environment claims:
`TENANT-ENVIRONMENT.md`. Metering surfaces: `../hayai-metering/EXPOSURE.md`.

## Surfaces (app.hayai.ch only)

| Surface | Paths | Auth |
|---|---|---|
| Browser UI | `/`, workbench, `/oauth2/*`, exact `/q/openapi` + `/q/health` | Authentik OIDC (browser provider `hayai`), session cookie |
| Browser API | `/api/v1/documents/*` with OIDC session cookie | OIDC + forwarded-token JWT (`hayai-browser`), per-operation `hayai:*` scope |
| Machine API | `/api/v1/documents/*` with `Authorization: Bearer …` | Machine JWT (provider `hayai-api`, aud `https://app.hayai.ch/api`), per-operation scope; tenant/company/environment/scopes asserted as `X-Hayai-*` headers from claims |
| Agent (hayai #361) | `GET /api/v1/agent/instructions`, `POST /api/v1/agent/mcp` | Machine JWT only (`hayai-api`); any registered tenant scope (`detect`/`validate`/`parse`/`convert`, one gateway rule per scope); app enforces per-tool scope/tenancy |
| Anonymous `/api/*` | everything else under `/api` without cookie/header | 401 JSON direct response, never a login redirect |

Agent routing needs no new HTTPRoute: both paths ride the existing
`hayai-api` route (`/api` PathPrefix + Authorization-header match),
so its header stripping (client copies of `X-Hayai-Issuer`,
`X-Hayai-Audience`, `X-Hayai-Gateway-Assertion` and the customer
headers never reach the app; tenant headers are asserted by the
JWT `claimToHeaders` mapping) and its timeout behaviour (none set,
consistent with `/api/v1/documents/*`) apply unchanged. There is
no browser/OIDC agent route and no agent path on any other
hostname.

**The agent surface ships OFF.** `app/helmrelease.yaml` sets
`APP_AGENT_ENABLED: "false"` explicitly (`app.agent.enabled`
defaults off too). While off, an authenticated machine request to
either agent path gets the app's 404 — expected, fail-closed.
Unauthenticated requests are refused at the gateway (401 JSON on
the anonymous `/api` route; a token with no tenant scope is denied
by the default-deny SecurityPolicy).

Manifest-auth decision to confirm (Thomas, hayai #361): any
registered tenant scope may reach instructions/MCP, with per-tool
enforcement in the app — rather than a dedicated agent scope/group.
If Thomas prefers a dedicated scope, that is an Authentik
group + scope-mapping change plus narrowing these eight rules
before enablement.

## Enablement (Thomas's decision)

1. Pin/deploy a Hayai image containing the agent surface
   (PR #378/#412 line) and confirm the manifest-auth decision above.
2. Flip `APP_AGENT_ENABLED` to `"true"` in `app/helmrelease.yaml`
   in a small manual-merge PR (plain boolean in git, never a
   secret). No Authentik, DNS or tunnel change.
3. Run the smoke checklist below. Rollback: back to `"false"`
   (app 404, routes inert).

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
