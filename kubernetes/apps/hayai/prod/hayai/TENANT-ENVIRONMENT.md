# Tenant / company / environment claims: Authentik runbook

Manual-merge runbook (Authentik-facing; never auto-merge).
Gateway side: `app/securitypolicy.yaml` + `app/helmrelease.yaml`
in this directory and `../hayai-metering/` (`EXPOSURE.md` for the
portal). Nothing here is applied by Flux: Authentik scope
mappings are configured by hand in the Authentik UI, exactly like
the existing `hayai:*` mappings.

## Model

- A **company** (`hayai_company_id`) owns one or more **tenants**
  (`hayai_tenant_id`); each tenant is one company in one
  **environment** (`hayai_environment`, e.g. `prod`, `test`).
  Example: company `acme`, tenants `acme-prod` and `acme-test`.
- A Hayai credential — browser user **or** machine service
  account — is bound to **exactly one tenant**, therefore exactly
  one company and one environment. Converting against prod with a
  test credential must be impossible, not a UI choice. A person
  who converts in both environments uses two identities (or two
  service accounts), same rule as tenants today.
- The **customer portal** is the only multi-tenant surface: one
  portal identity may view/manage several tenants **of one
  company** (typically prod + test), so it carries a tenant
  _list_. Serving two companies still needs two identities.
- All claims are scalars: Envoy `claimToHeaders` cannot copy
  array claims, so lists are comma-joined strings (same pattern
  as `hayai_operator_groups` / `hayai_customer_groups`).

| Surface                     | Claims (scalar)                                                                                                                                                                           | Gateway headers                                                                                                                                           |
| --------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Hayai browser (`hayai`)     | `hayai_tenant_id`, `hayai_company_id`, `hayai_environment`, `hayai_scopes`, `name`, `email`, `preferred_username`                                                                         | `X-Hayai-Tenant-Id`, `X-Hayai-Company-Id`, `X-Hayai-Environment`, `X-Hayai-Scopes`, `X-Hayai-Actor-Name`, `X-Hayai-Actor-Email`, `X-Hayai-Actor-Username` |
| Hayai machine (`hayai-api`) | same + `aud=https://app.hayai.ch/api`                                                                                                                                                     | same                                                                                                                                                      |
| Portal (`hayai-portal`)     | `hayai_tenant_id` (legacy/default), `hayai_tenant_ids` (comma list), `hayai_company_id`, `hayai_environment` (comma list of the tenants' environments), `hayai_customer_groups`, `groups` | `X-Hayai-Customer-Tenant-Id`, `X-Hayai-Customer-Tenant-Ids`, `X-Hayai-Customer-Company-Id`, `X-Hayai-Customer-Environment`, `X-Hayai-Customer-Groups`     |

The `name`/`email`/`preferred_username` claims are the standard
OIDC actor identity: Hayai logs/UI show the resolved
name → email → username as `actor`, never the `sub` hash (which
stays the internal credential-binding id in
`X-Hayai-Credential-Id`). They are display-only and fail safe to
`actor=-` when absent/malformed, so they must never gate access —
but they must actually be emitted: the browser route already
requests the `profile`+`email` scopes; the machine provider must
also grant `profile`/`email` (or otherwise emit
`preferred_username` for service accounts, which may have no
display name/email). Verify in real browser + machine tokens
before merging the gateway change; a token without them still
converts, it just logs `actor=-`.

Header trust rules (implemented in the two `helmrelease.yaml`
route filters): a header is only ever _asserted_ by
`claimToHeaders` on its own surface, where client copies are
overwritten by the JWT filter (route-level removal there would
delete the gateway's own value, so it is deliberately not used).
Everywhere else — Hayai UI route, portal public root, both
`/oauth2` rules, operator UI (customer headers), portal console
(operator headers), metering machine route, and the cross-surface
variants on the Hayai API routes — the headers are stripped, so a
client-supplied copy can never reach an app. Apps must still fail
closed when an asserted header is missing, malformed, or
inconsistent (tenant not in list, company/environment not
matching the tenant registry): a token without the claims must
not become a wildcard.

## Authentik user attributes (provisioning invariants)

Set on the user/service-account object (Directory > Users >
_user_ > Attributes), never accepted from client input:

```yaml
# Hayai browser user or machine service account: exactly one of each
hayai_tenant_id: acme-prod
hayai_company_id: acme
hayai_environment: prod

# Portal user: one company, one-or-more tenants of that company.
# hayai_tenant_id stays as the default/legacy tenant and MUST be
# a member of hayai_tenant_ids; hayai_environment lists the
# environments those tenants cover.
hayai_tenant_id: acme-prod
hayai_tenant_ids: [acme-prod, acme-test] # list, or "acme-prod,acme-test"
hayai_company_id: acme
hayai_environment: [prod, test] # list, or "prod,test"
```

Provisioning must reject (do not "fix up" silently): a service
account with a tenant list or multiple environments; a portal
user whose tenants span two companies; a default tenant outside
the list; empty/duplicate entries. The expressions below only
normalize list-vs-string and sort/dedupe — they cannot know the
tenant registry, so registry consistency is checked by metering
(portal) and Hayai (tenant/company/environment agreement) and
fails closed there.

## Scope-mapping expressions

Customization > Property Mappings. Keep the existing provider
split: browser mappings must **not** override `aud` (logout
breaks), machine mappings **must** set
`aud=https://app.hayai.ch/api`; never assign both variants to one
provider. Add the three claims to **every** existing `hayai:*`
mapping (four browser, four machine) — a mapping that omits them
produces tokens the gateway forwards without tenant headers,
which Hayai must refuse.

Browser variant (repeat per operation, changing only the scope
name/group; `hayai_scopes` keeps its existing group-derived
value):

```python
attrs = request.user.attributes
return {
    "hayai_tenant_id": attrs.get("hayai_tenant_id", ""),
    "hayai_company_id": attrs.get("hayai_company_id", ""),
    "hayai_environment": attrs.get("hayai_environment", ""),
    "hayai_scopes": " ".join(sorted(
        op for op in ("detect", "validate", "parse", "convert")
        if request.user.ak_groups.filter(name=f"hayai-api-{op}").exists()
    )),
    # NO "aud" here: browser ID/access token aud stays the
    # browser client_id so end-session accepts id_token_hint.
}
```

Machine variant: identical, plus the audience override:

```python
attrs = request.user.attributes
return {
    "aud": "https://app.hayai.ch/api",
    "hayai_tenant_id": attrs.get("hayai_tenant_id", ""),
    "hayai_company_id": attrs.get("hayai_company_id", ""),
    "hayai_environment": attrs.get("hayai_environment", ""),
    "hayai_scopes": " ".join(sorted(
        op for op in ("detect", "validate", "parse", "convert")
        if request.user.ak_groups.filter(name=f"hayai-api-{op}").exists()
    )),
}
```

Portal mapping (`hayai-portal` scope; replaces the expression in
`../hayai-metering/EXPOSURE.md` manual step 1):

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

The `or hayai_tenant_id` fallback keeps pre-list portal users
working during migration; remove it once every portal user has
`hayai_tenant_ids` set, so a missing list fails closed instead of
silently narrowing to one tenant.

Verify the attribute accessor (`request.user.attributes`) against
the live Authentik version by inspecting real tokens before
merging (decode locally, never paste a token into chat/PR):
browser + machine tokens carry the three scalar claims (machine
also scalar `aud`), portal ID token carries the list claims as
comma-joined strings. Empty claims are the safe failure mode
(apps refuse), but the surfaces will not work until they are
right. Keep **Include claims in id_token: ON** on all three
providers, as today.

## Smoke tests (in addition to EXPOSURE.md)

- Browser login + conversion still work; a forged
  `X-Hayai-Company-Id` / `X-Hayai-Environment` /
  `X-Hayai-Customer-Tenant-Ids` header (with and without a
  session) never changes the tenant/company/environment the app
  acts on — gateway values win, stripped surfaces see nothing.
- Machine token for `acme-test` converts only as that tenant;
  the same account requesting a scope it is not entitled to is
  still refused (`invalid_grant`), and a service account missing
  `hayai_company_id`/`hayai_environment` is refused by Hayai,
  not defaulted to prod.
- Portal user with `acme-prod,acme-test` sees exactly those two
  tenants and can switch between them; a tenant id outside the
  list (path/query/form) is refused; a user whose default tenant
  is outside the list, or with no list/company, is refused.
- Operator and metering-machine surfaces: forged
  `X-Hayai-Customer-Tenant-Ids` / `-Company-Id` / `-Environment`
  and `X-Hayai-Tenant-Id` / `-Company-Id` / `-Environment`
  headers change nothing (stripped; machine auth stays the body
  signature).
- Logout still works on app/portal/admin (browser `aud`
  untouched by the new claims).
- Actor attribution: a browser conversion logs
  `actor="<name or email or username>"` and a machine conversion
  logs the service account's name/username — never a `sub` hash;
  a forged `X-Hayai-Actor-Name` header (browser, machine, and UI
  routes) never changes the logged actor (asserted routes:
  gateway value wins; UI route: stripped).
