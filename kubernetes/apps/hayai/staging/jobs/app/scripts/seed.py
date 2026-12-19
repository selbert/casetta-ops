"""Idempotent staging seed Job (hayai#512).

Runs immediately on deploy as Job hayai-staging-seed-initial, then
every 15 minutes as CronJob hayai-staging-seed so it self-heals
after dependencies land (staging Authentik blueprint #510,
metering portal-user API #151) and after a reset. Every step is
resumable: state that metering returns exactly once (instance
secrets, API-key secrets) is stored incrementally in the generated
Secret, never printed. Licence tokens are deliberately NOT stored
or handed to Hayai (Thomas, 2026-12-19): Hayai fetches its licence
from metering at startup with its instance credential; an offline
licence env/file is optional and staging does not use one. Until
the fetch succeeds Hayai runs degraded at 1 request/minute.
No licence root override is handed to Hayai either (2026-12-19):
Hayai validates licences against the production root hardcoded
in the application, and seed strips any stale
APP_METERING_LICENSE_ROOT_PUBLIC_KEY an older seed wrote into
the generated Secret or seed state. The staging metering chain
below is interim only, so staging metering's own licence APIs
keep working for provisioning tests; licences it mints are NOT
trusted by Hayai. A staging licence Hayai trusts must be issued
by production metering (production intermediate, signed by the
production root) -- see "Staging licence via the production
intermediate" in ../../docs/staging-stack.md. Until that flow
lands, the licence Hayai fetches from staging metering fails
production-root validation and Hayai stays degraded.
Likewise no fixed tenant is configured (Thomas, 2026-12-19):
APP_METERING_TENANT_ID is optional in Hayai, and staging omits it
so this SaaS deployment attributes usage per header tenant (the
gateway-asserted tenant of each request). The licence is still
fetched by instance, and its operator wildcard tenant-limits
entry covers every header tenant.

The operator customer/instance/licence/wildcard/identity Secret
are NOT seeded here any more (Thomas, 2026-12-19): the shared
operator-bootstrap Job (apps/hayai/shared/hayai-operator-bootstrap, the
same Job production runs) owns them in both environments. This
seed keeps only staging synthetic extras: licence chain, 10
synthetic tenants, labelled synthetic price plans (operator
included), API keys, portal users, generated Secret/ConfigMap.
Seed waits for the operator tenant the bootstrap creates before
adding the operator price plan/API key.
"""
import base64, datetime, json, os, sys, time
sys.path.insert(0, "/scripts")
from common import *

SCOPES = ["hayai:detect", "hayai:validate", "hayai:parse", "hayai:convert"]

def ensure_license_chain():
    existing = get_secret("hayai-staging-license-chain")
    if existing and existing.get("METERING_LICENSE_INTERMEDIATE_CERTIFICATE"):
        try:
            canon = base64.urlsafe_b64decode(
                existing["METERING_LICENSE_INTERMEDIATE_CERTIFICATE"].split(".")[0] + "==").decode()
            not_after = datetime.datetime.fromisoformat(canon.split("|")[-1].replace("Z", "+00:00"))
            if not_after > datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=14):
                log(f"license chain: reusing intermediate expiring {not_after.isoformat()}")
                return existing
            log("license chain: intermediate near expiry, regenerating")
        except Exception as e:
            log(f"license chain: existing secret unreadable ({e}), regenerating")
    # Ephemeral staging root: generated here, signs the intermediate,
    # never persisted. Only the intermediate private key, its
    # certificate and the root PUBLIC key are stored, and only
    # staging metering consumes them (optional envFrom). Interim
    # only: this chain cannot validate against the production
    # root hardcoded in Hayai, and Hayai is deliberately NOT
    # given this root as an override any more, so licences
    # staging metering mints are not trusted by Hayai. Staging
    # metering must never hold the production intermediate --
    # that would let it mint licences Hayai trusts. The trusted
    # staging licence comes from production metering instead
    # (see module docstring / staging-stack.md).
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    not_before, not_after = now - datetime.timedelta(hours=1), now + datetime.timedelta(days=90)
    fmt = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
    key_id = "staging-intermediate-" + now.strftime("%Y%m%d")
    root_seed, inter_seed = os.urandom(32), os.urandom(32)
    root_pub, inter_pub = ed25519_public(root_seed), ed25519_public(inter_seed)
    canon = (f"intermediate|1|{key_id}|Ed25519|{b64url(bytes.fromhex('302a300506032b6570032100') + inter_pub)}"
             f"|{fmt(not_before)}|{fmt(not_after)}")
    cert = b64url(canon.encode()) + "." + b64url(ed25519_sign(root_seed, canon.encode()))
    data = {"METERING_LICENSE_INTERMEDIATE_KEY": pkcs8_b64(inter_seed),
            "METERING_LICENSE_INTERMEDIATE_CERTIFICATE": cert,
            "METERING_LICENSE_ROOT_PUBLIC_KEY": spki_b64(root_pub),
            "STAGING_LICENSE_ROOT_PUBLIC_KEY": spki_b64(root_pub),
            "STAGING_LICENSE_INTERMEDIATE_KEY_ID": key_id,
            "STAGING_LICENSE_INTERMEDIATE_NOT_AFTER": fmt(not_after)}
    put_secret("hayai-staging-license-chain", data)
    log(f"license chain: generated staging intermediate {key_id} until {fmt(not_after)} "
        "(ephemeral root discarded)")
    return data

def load_state():
    gen = get_secret("hayai-staging-generated") or {}
    try:
        return gen, json.loads(gen.get("STAGING_SEED_STATE") or "{}")
    except Exception:
        return gen, {}

def save_state(gen, state):
    # Licence tokens are never persisted (see module docstring):
    # strip any token an older seed stored in state, and drop a
    # stale APP_METERING_LICENSE_TOKEN key from the generated
    # Secret so Hayai cannot pick up a licence from its env.
    # Same for a fixed tenant: strip any APP_METERING_TENANT_ID an
    # older seed stored in state or the generated Secret, so Hayai
    # cannot pin usage to the operator tenant instead of
    # attributing it per header tenant.
    # Same for the licence root override: strip any
    # APP_METERING_LICENSE_ROOT_PUBLIC_KEY an older seed stored
    # in state or the generated Secret, so Hayai validates
    # licences against the production root hardcoded in the
    # application, never against the staging chain.
    # Same for the metering switch: metering is always on in
    # Hayai 3.14.1 and a leftover APP_METERING_ENABLED refuses
    # startup, so strip any an older seed stored.
    for entry in state.values():
        if isinstance(entry, dict):
            entry.pop("licenseToken", None)
            entry.pop("APP_METERING_TENANT_ID", None)
            entry.pop("APP_METERING_LICENSE_ROOT_PUBLIC_KEY", None)
            entry.pop("APP_METERING_ENABLED", None)
    gen = dict(gen)
    gen.pop("APP_METERING_LICENSE_TOKEN", None)
    gen.pop("APP_METERING_TENANT_ID", None)
    gen.pop("APP_METERING_LICENSE_ROOT_PUBLIC_KEY", None)
    gen.pop("APP_METERING_ENABLED", None)
    # Operator identity is owned by the shared operator-bootstrap
    # Job now (hayai-metering-instance-secret, Hayai envFrom):
    # strip any identity an older seed wrote into the generated
    # Secret so a stale credential cannot shadow the bootstrap
    # Secret after a rotation.
    for key in ("APP_METERING_INSTANCE_ID", "APP_METERING_CONTRACT_ID",
                "APP_METERING_AUTH_MODE", "APP_METERING_CREDENTIAL_ID",
                "APP_METERING_INSTANCE_SECRET"):
        gen.pop(key, None)
    gen["STAGING_SEED_STATE"] = json.dumps(state)
    for i, t in enumerate(TENANTS[1:], 1):
        s = state.get(t["tenantId"], {})
        if s.get("apiKeyUsername"):
            gen[f"STAGING_API_KEY_{i:02d}_USERNAME"] = s["apiKeyUsername"]
            gen[f"STAGING_API_KEY_{i:02d}_SECRET"] = s["apiKeySecret"]
    put_secret("hayai-staging-generated", gen)

def ensure_customer(t):
    status, _, body = admin("POST", "/api/v1/admin/customers", {
        "tenantId": t["tenantId"], "companyId": t["companyId"],
        "displayName": t["displayName"], "environment": t["environment"],
        "contactEmail": t["contactEmail"]})
    if status == 201:
        log(f"customer created: {t['tenantId']}")
        return
    if status == 409 and isinstance(body, dict) \
            and body.get("code") == "CUSTOMER_EXISTS":
        # Idempotent rerun. Do not use GET /customers/{tenantId} as
        # the existence proof: archived customers are not returned
        # by the detail read model, so a previously seeded (then
        # archived) staging customer 409s on create and 404s on
        # detail. The list endpoint with includeArchived is the
        # authoritative registry view; verify identity fields match
        # the synthetic fixture before accepting it, and restore an
        # archived fixture so the repair loop converges.
        s2, _, summaries = admin(
            "GET", "/api/v1/admin/customers?includeArchived=true")
        if s2 == 200 and isinstance(summaries, list):
            for summary in summaries:
                customer = summary.get("customer", {}) \
                    if isinstance(summary, dict) else {}
                if customer.get("tenantId") != t["tenantId"]:
                    continue
                if customer.get("companyId") != t["companyId"] \
                        or customer.get("environment") != t["environment"]:
                    raise RuntimeError(
                        f"customer {t['tenantId']}: exists with company "
                        f"{customer.get('companyId')} environment "
                        f"{customer.get('environment')}, expected "
                        f"{t['companyId']} {t['environment']}")
                if customer.get("archivedAt"):
                    s3, _, restored = admin(
                        "POST",
                        f"/api/v1/admin/customers/{t['tenantId']}/restore",
                        {})
                    if s3 != 200:
                        code = restored.get("code") \
                            if isinstance(restored, dict) else None
                        raise RuntimeError(
                            f"customer {t['tenantId']}: restore HTTP "
                            f"{s3} {code}")
                    log(f"customer restored: {t['tenantId']}")
                else:
                    log(f"customer exists: {t['tenantId']}")
                return
        raise RuntimeError(
            f"customer {t['tenantId']}: HTTP 409 CUSTOMER_EXISTS but "
            f"registry list HTTP {s2} has no matching customer")
    code = body.get("code") if isinstance(body, dict) else None
    raise RuntimeError(f"customer {t['tenantId']}: HTTP {status} {code}")

def ensure_price_plan(t):
    plan_id = "staging-plan-" + t["tenantId"].removeprefix("staging-tenant-").removesuffix("-prod") \
        if t is not OPERATOR else "staging-plan-operator"
    status, _, body = admin("POST", "/api/v1/admin/price-plans", {
        "planId": plan_id, "tenantId": t["tenantId"], "contractId": t["contractId"],
        "currency": "CHF",
        # Synthetic staging prices (1 minor unit/call), labelled as
        # such; never a commercial price.
        "priceMinorPerCall": {"DETECT": 1, "PARSE": 1, "VALIDATE": 1, "CONVERT": 1},
        "effectiveFrom": "2026-01-01T00:00:00Z"})
    if status not in (200, 201, 409):
        raise RuntimeError(f"price plan {plan_id}: HTTP {status} {body.get('code')}")
    log(f"price plan ready: {plan_id} (HTTP {status})")
    return plan_id

def ensure_instance(t, state):
    s = state.setdefault(t["tenantId"], {})
    if s.get("credentialId") and s.get("instanceSecret"):
        return
    status, _, body = admin("POST", "/api/v1/admin/instances", {
        "instanceId": t["instanceId"], "tenantId": t["tenantId"],
        "contractId": t["contractId"], "authMode": "HMAC_SECRET",
        "offlineGrace": "PT72H"})
    if status == 409:
        # Instance exists but its one-time secret was not stored
        # (crashed seed): overlapping rotation recovers a credential.
        status, _, body = admin("POST", f"/api/v1/admin/instances/{t['instanceId']}/rotate", {})
    if status not in (200, 201) or not body.get("instanceSecret"):
        raise RuntimeError(f"instance {t['instanceId']}: HTTP {status} {body.get('code')}")
    s["credentialId"], s["instanceSecret"] = body["credentialId"], body["instanceSecret"]
    log(f"instance ready: {t['instanceId']}")

def ensure_license(t, state):
    s = state.setdefault(t["tenantId"], {})
    if s.get("licenseId"):
        status, _, body = admin("GET", f"/api/v1/admin/licenses/{s['licenseId']}")
        if status == 200 and str(body.get("status", "ACTIVE")).upper() in ("ACTIVE", "ISSUED"):
            return
        log(f"license {s['licenseId']} not active (HTTP {status}), reissuing")
    def issue():
        status, _, body = admin("POST", "/api/v1/admin/licenses", {
            "tenantId": t["tenantId"], "instanceId": t["instanceId"],
            "contractId": t["contractId"], "validity": "P365D",
            "tokenValidity": "P7D"})
        return status == 201 and bool(body.get("token")), (status, body)
    # Metering restarts (Reloader) when the chain Secret first
    # appears; licence issue 503s until the chain is loaded.
    # wait_for returns only the payload (status, body), not (ok, payload).
    status, body = wait_for(f"license issue {t['instanceId']}", issue, timeout_s=600)
    s["licenseId"] = body.get("licenseId") or body.get("id")
    # body["token"] is intentionally discarded: the licence lives
    # in metering and Hayai fetches it with its instance credential.
    log(f"license issued: {t['instanceId']} {s['licenseId']}")

def ensure_api_key(t, state):
    s = state.setdefault(t["tenantId"], {})
    if s.get("apiKeyUsername") and s.get("apiKeySecret"):
        return
    status, _, body = admin("POST", "/api/v1/admin/api-keys", {
        "tenantId": t["tenantId"], "instanceId": t["instanceId"],
        "contractId": t["contractId"], "label": "staging-seed",
        "scopes": SCOPES, "validity": "P365D"})
    if status not in (200, 201):
        # Blueprint groups/provider (#510) may not be applied yet:
        # fail this run; the CronJob repair loop retries. State so far is saved.
        raise RuntimeError(f"api key {t['tenantId']}: HTTP {status} {body.get('code')}")
    s["apiKeyId"] = body.get("keyId") or body.get("id")
    s["apiKeyUsername"] = body.get("username")
    s["apiKeySecret"] = body.get("secret") or body.get("appPassword")
    if not s["apiKeyUsername"] or not s["apiKeySecret"]:
        raise RuntimeError(f"api key {t['tenantId']}: response missing username/secret fields {sorted(body)}")
    log(f"api key provisioned: {t['tenantId']} {s['apiKeyId']}")

def ensure_portal_users(t, state):
    """Metering #151 admin JSON API. Until that release is pinned in
    staging this records pending and the smoke Job gates on it."""
    s = state.setdefault(t["tenantId"], {})
    if s.get("portalUsers"):
        return True
    users = []
    for role in ("admin", "viewer"):
        username = f"{t['companyId']}-{role}"
        status, _, body = admin("POST", f"/api/v1/admin/customers/{t['tenantId']}/portal-users", {
            "username": username, "name": f"{t['displayName']} {role}",
            "email": f"{username}@staging.invalid", "role": role})
        # A metering pod from before the recovery-stage env patch
        # may still answer briefly during rollout; it fails closed
        # with PORTAL_USER_RECOVERY_UNAVAILABLE. Retry that code
        # only, bounded, instead of failing the whole seed run.
        for _ in range(12):
            if not (status == 503 and isinstance(body, dict)
                    and body.get("code") == "PORTAL_USER_RECOVERY_UNAVAILABLE"):
                break
            log(f"portal user {username}: recovery unavailable, retrying")
            time.sleep(10)
            status, _, body = admin("POST", f"/api/v1/admin/customers/{t['tenantId']}/portal-users", {
                "username": username, "name": f"{t['displayName']} {role}",
                "email": f"{username}@staging.invalid", "role": role})
        if status == 404:
            log("portal users: metering #151 API not in pinned image yet (pending)")
            return False
        if status not in (200, 201, 409):
            raise RuntimeError(f"portal user {username}: HTTP {status} {body.get('code')}")
        users.append({"username": username, "role": role,
                      "userPk": body.get("userPk") or body.get("pk") or body.get("id")})
    s["portalUsers"] = users
    # One recovery mail proves the Mailpit path in smoke; bulk seeding
    # must not flood the sink.
    admin_user = users[0]
    if t["tenantId"] == "staging-tenant-01-prod" and admin_user.get("userPk"):
        status, _, body = admin(
            "POST", f"/api/v1/admin/customers/{t['tenantId']}/portal-users/{admin_user['userPk']}/recovery-email", {})
        log(f"portal recovery email for tenant-01 admin: HTTP {status}")
    log(f"portal users ready: {t['tenantId']}")
    return True

def ensure_operator_extras(state):
    """Synthetic extras on the operator tenant the shared
    operator-bootstrap Job owns: labelled synthetic price plan +
    API key. Waits for the bootstrap to create the tenant (both
    Jobs start together on deploy; the repair loops converge)."""
    def tenant_ready():
        status, _, summaries = admin(
            "GET", "/api/v1/admin/customers?includeArchived=true")
        if status != 200 or not isinstance(summaries, list):
            return False, f"registry HTTP {status}"
        found = any(isinstance(x, dict)
                    and x.get("customer", {}).get("tenantId")
                    == OPERATOR["tenantId"]
                    and not x.get("customer", {}).get("archivedAt")
                    for x in summaries)
        return found, "operator tenant present" if found else "absent"
    wait_for("operator tenant (operator-bootstrap Job)", tenant_ready,
             timeout_s=600)
    state[OPERATOR["tenantId"]] = state.get(OPERATOR["tenantId"], {})
    state[OPERATOR["tenantId"]]["pricePlanId"] = ensure_price_plan(OPERATOR)
    def api_key_ready():
        try:
            ensure_api_key(OPERATOR, state)
            return True, "operator api key"
        except RuntimeError as e:
            # Instance may lag the customer by seconds on first
            # bootstrap; retry bounded instead of failing the seed.
            return False, str(e)
    wait_for("operator api key", api_key_ready, timeout_s=600)

EXTRA_CUSTOMERS = [
    # Blueprint synthetic human users (#510) belong to these tenants.
    {"tenantId": "staging-operator-test", "companyId": "staging-operator",
     "displayName": "Hayai staging operator (test)", "environment": "test",
     "contactEmail": "staging-operator@staging.devtom.ch"},
    {"tenantId": "staging-customer-test", "companyId": "staging-customer",
     "displayName": "Hayai staging customer (test)", "environment": "test",
     "contactEmail": "staging-customer-admin@staging.devtom.ch"}]

def ensure_recovery_stage():
    """Metering needs the recovery email-stage UUID, which Authentik
    generates. Discover it with the metering service-account token
    (blueprint grants global view_emailstage; object permission
    alone 403s on the list endpoint) and patch it into the metering
    deployment env; the seed repair loop re-applies it if Helm reconciles it
    away. Pinning the pk in the blueprint would retire this."""
    token = os.environ.get("METERING_AUTHENTIK_API_TOKEN", "")
    if not token:
        log("recovery stage: no metering Authentik token in env")
        return
    status, _, body = http("GET", AUTH_SERVICE + "/api/v3/stages/email/?name=hayai-recovery-email",
                           headers={"Authorization": "Bearer " + token})
    results = body.get("results", []) if isinstance(body, dict) else []
    if status != 200 or not results:
        log(f"recovery stage: discovery HTTP {status}, results={len(results)}")
        return
    pk = str(results[0].get("pk"))
    deploy = f"/apis/apps/v1/namespaces/{NS}/deployments/hayai-metering"
    status, current = k8s("GET", deploy)
    if status == 200:
        containers = (current.get("spec", {}).get("template", {})
                      .get("spec", {}).get("containers", []))
        for container in containers:
            if container.get("name") != "app":
                continue
            for env in container.get("env", []):
                if (env.get("name") ==
                        "METERING_AUTHENTIK_PORTAL_RECOVERY_EMAIL_STAGE"
                        and env.get("value") == pk):
                    log("recovery stage: metering env already set")
                    return
    # Strategic merge patch, NOT JSON merge patch: merge patch
    # replaces arrays wholesale, so the containers list would become
    # a bare {name, env} container with no image and the apiserver
    # rejects it HTTP 422 (observed 2026-12-18; metering then never
    # got the stage UUID and portal-user creation failed closed
    # PORTAL_USER_RECOVERY_UNAVAILABLE). Strategic merge merges
    # containers/env by name, keeping image and existing env.
    status, body = k8s("PATCH", deploy, {
        "spec": {"template": {"spec": {"containers": [{
            "name": "app",
            "env": [{"name": "METERING_AUTHENTIK_PORTAL_RECOVERY_EMAIL_STAGE",
                     "value": pk}]}]}}}},
        content_type="application/strategic-merge-patch+json")
    if status not in (200, 201):
        message = body.get("message") if isinstance(body, dict) else None
        raise RuntimeError(
            f"recovery stage: metering env patch HTTP {status} {message}")
    log(f"recovery stage: metering env patched (HTTP {status})")
    # The env change rolls the metering pod; portal-user creation
    # against the old pod fails closed until the new pod (with the
    # stage UUID) is the ready one. Wait for the rollout, then for
    # metering health, before seeding portal users.
    def rolled_out():
        status, dep = k8s("GET", deploy)
        if status != 200:
            return False, f"deployment GET HTTP {status}"
        spec, st = dep.get("spec", {}), dep.get("status", {})
        replicas = spec.get("replicas", 1)
        ok = (st.get("observedGeneration", 0) >= dep.get("metadata", {}).get("generation", 0)
              and st.get("updatedReplicas", 0) >= replicas
              and st.get("readyReplicas", 0) >= replicas
              and st.get("availableReplicas", 0) >= replicas
              and not st.get("unavailableReplicas"))
        return ok, st
    wait_for("metering rollout with recovery stage", rolled_out,
             timeout_s=600)
    wait_for("metering health after recovery-stage patch",
             lambda: (http("GET", METERING + "/q/health/ready")[0] == 200,
                      "health"),
             timeout_s=600)

def main():
    ensure_license_chain()
    wait_for("metering health", lambda: (http("GET", METERING + "/q/health/ready")[0] == 200, "health"),
             timeout_s=600)
    ensure_recovery_stage()
    for t in EXTRA_CUSTOMERS:
        ensure_customer(t)
    gen, state = load_state()
    portal_pending = False
    try:
        for t in TENANTS[1:]:
            ensure_customer(t)
            state[t["tenantId"]] = state.get(t["tenantId"], {})
            state[t["tenantId"]]["pricePlanId"] = ensure_price_plan(t)
            ensure_instance(t, state); save_state(gen, state)
            ensure_license(t, state); save_state(gen, state)
            ensure_api_key(t, state); save_state(gen, state)
            portal_pending |= not ensure_portal_users(t, state)
            save_state(gen, state)
        # Operator tenant/instance/licence/wildcard/identity are
        # the shared operator-bootstrap Job's; seed adds only the
        # synthetic price plan + API key on top of it.
        ensure_operator_extras(state); save_state(gen, state)
    finally:
        save_state(gen, state)
    put_configmap("hayai-staging-generated", {
        "tenants.json": json.dumps([{k: t[k] for k in
            ("tenantId", "companyId", "environment", "instanceId", "contractId")} for t in TENANTS], indent=2),
        "seed-status": ("portal-users-pending-metering-151"
                        if portal_pending else "complete")})
    log("seed complete"
        + (" (portal users pending metering #151)" if portal_pending else ""))

if __name__ == "__main__":
    main()
