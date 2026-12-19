"""Idempotent SaaS operator bootstrap, shared by prod and staging.

Thomas, 2026-12-19: the operator customer/tenant/instance/licence
must always exist in every SaaS environment; creating them in the
metering operator UI and copying the instance credential into
1Password was a manual step, and production simply did not have
the operator customer at all, so Hayai 3.14.1 (metering always on,
complete instance identity required) CrashLoopBackOff'd with no
identity to start with. Staging had the same logic buried in its
seed Job. One parameterized Job now runs in both namespaces
(kubernetes/apps/hayai/prod/hayai-bootstrap and the staging jobs app);
only the BOOTSTRAP_* env values differ. The staging seed keeps
only its synthetic extras (10 tenants, portal users, API keys,
price plans) and no longer owns the operator identity.

Ensures, through metering's in-cluster admin JSON API
(X-Admin-Token, never routed publicly):

  customer  BOOTSTRAP_COMPANY_ID / BOOTSTRAP_TENANT_ID
            (BOOTSTRAP_ENVIRONMENT), restored if archived
  instance  BOOTSTRAP_INSTANCE_ID on BOOTSTRAP_CONTRACT_ID,
            HMAC_SECRET credential (rotated only if the one-time
            secret was never stored)
  licence   active licence for the instance, carrying the SaaS
            wildcard tenant-limits entry (metering startup
            reconciliation also ensures the wildcard; this job
            sets and verifies it so a fresh licence is complete
            before Hayai first fetches it). An existing active
            licence for the instance/contract is always reused
            (looked up in metering, not only in the state
            Secret), so reruns never issue duplicates

and writes the instance identity Hayai reads via envFrom into
BOOTSTRAP_IDENTITY_SECRET. Licence id / credential id state lives
in BOOTSTRAP_STATE_SECRET. No licence token is stored: Hayai
fetches its licence from metering with the instance credential.
No price plan: operator usage is our own SaaS traffic, not a
priced customer contract, and no price is invented here (staging
seed adds its labelled synthetic operator price plan itself).

Runs immediately on deploy (Job hayai-operator-bootstrap-initial)
and every 15 minutes as a CronJob repair loop in each namespace.
Every step is resumable and idempotent; secrets are never printed.
Configuration is fail-closed: every BOOTSTRAP_* value must be set
by the Job env, there are no environment defaults to fall back to.
"""
import base64, datetime, json, os, ssl, time, urllib.error, urllib.request

# Populated by configure() from BOOTSTRAP_* env in main(); tests
# call configure() directly. No defaults: a Job missing its env
# must fail, never bootstrap the wrong environment's operator.
NS = ""
METERING = ""
OPERATOR = {}
IDENTITY_SECRET = ""
STATE_SECRET = ""
# Prod-profile limits metering signs for the wildcard entry
# (120/min, 4 concurrent, 64 MiB/min, 32 MiB payload, per tenant).
# The operator tenant is prod-profile in both environments.
WILDCARD_LIMITS = {"requestsPerMinute": 120, "maxConcurrent": 4,
                   "bytesPerMinute": 67108864,
                   "maxPayloadBytes": 33554432}

_REQUIRED = ("METERING_URL", "TENANT_ID", "COMPANY_ID", "DISPLAY_NAME",
             "ENVIRONMENT", "CONTACT_EMAIL", "INSTANCE_ID",
             "CONTRACT_ID", "IDENTITY_SECRET", "STATE_SECRET")


def configure(env=None):
    global NS, METERING, OPERATOR, IDENTITY_SECRET, STATE_SECRET
    env = os.environ if env is None else env
    values = {k: env.get("BOOTSTRAP_" + k, "") for k in _REQUIRED}
    missing = [k for k, v in values.items() if not v]
    if missing:
        raise RuntimeError(
            "missing BOOTSTRAP_* env: " + ", ".join(
                "BOOTSTRAP_" + k for k in missing))
    # Namespace is the Job's own: read it from the service-account
    # mount so the same manifest works in work and hayai-staging.
    ns_file = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
    NS = env.get("BOOTSTRAP_NAMESPACE") or (
        open(ns_file).read().strip() if os.path.exists(ns_file) else "")
    if not NS:
        raise RuntimeError("bootstrap namespace unknown")
    METERING = values["METERING_URL"].rstrip("/")
    OPERATOR = {"tenantId": values["TENANT_ID"],
                "companyId": values["COMPANY_ID"],
                "displayName": values["DISPLAY_NAME"],
                "environment": values["ENVIRONMENT"],
                "contactEmail": values["CONTACT_EMAIL"],
                "instanceId": values["INSTANCE_ID"],
                "contractId": values["CONTRACT_ID"]}
    IDENTITY_SECRET = values["IDENTITY_SECRET"]
    STATE_SECRET = values["STATE_SECRET"]


def log(msg):
    print(msg, flush=True)


def _json(raw):
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {"_text": raw[:500].decode("utf-8", "replace")}


def http(method, url, body=None, headers=None, timeout=30):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, _json(r.read())
    except urllib.error.HTTPError as e:
        return e.code, _json(e.read())


def admin(method, path, body=None):
    return http(method, METERING + path, body=body, headers={
        "X-Admin-Token": os.environ.get("METERING_ADMIN_TOKEN", ""),
        "X-Admin-Actor": "hayai-operator-bootstrap"})


# --- Kubernetes API (in-cluster service account) ---
_K8S = "https://kubernetes.default.svc"


def k8s(method, path, body=None):
    token = open("/var/run/secrets/kubernetes.io/serviceaccount/token").read().strip()
    ctx = ssl.create_default_context(
        cafile="/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(_K8S + path, data=data, method=method, headers={
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
            return r.status, _json(r.read())
    except urllib.error.HTTPError as e:
        return e.code, _json(e.read())


def get_secret(name):
    status, body = k8s("GET", f"/api/v1/namespaces/{NS}/secrets/{name}")
    if status == 404:
        return None
    if status != 200:
        raise RuntimeError(f"get secret {name}: HTTP {status}")
    return {k: base64.b64decode(v).decode()
            for k, v in (body.get("data") or {}).items()}


def put_secret(name, data):
    payload = {"apiVersion": "v1", "kind": "Secret",
               "metadata": {"name": name, "namespace": NS,
                            "labels": {"app.kubernetes.io/part-of": "hayai"}},
               "type": "Opaque",
               "data": {k: base64.b64encode(v.encode()).decode()
                        for k, v in data.items()}}
    status, _ = k8s("PUT", f"/api/v1/namespaces/{NS}/secrets/{name}", payload)
    if status == 404:
        status, _ = k8s("POST", f"/api/v1/namespaces/{NS}/secrets", payload)
    if status not in (200, 201):
        raise RuntimeError(f"put secret {name}: HTTP {status}")


def wait_for(desc, fn, timeout_s=600, interval_s=15):
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        try:
            ok, last = fn()
            if ok:
                log(f"ready: {desc}")
                return last
        except Exception as e:  # dependency not up yet
            last = str(e)
        log(f"waiting: {desc} ({last})")
        time.sleep(interval_s)
    raise RuntimeError(f"timeout waiting for {desc}: {last}")


def _code(body):
    return body.get("code") if isinstance(body, dict) else None


def ensure_customer():
    t = OPERATOR
    status, body = admin("POST", "/api/v1/admin/customers", {
        "tenantId": t["tenantId"], "companyId": t["companyId"],
        "displayName": t["displayName"], "environment": t["environment"],
        "contactEmail": t["contactEmail"]})
    if status == 201:
        log(f"customer created: {t['tenantId']}")
        return
    if status == 409 and _code(body) == "CUSTOMER_EXISTS":
        # Idempotent rerun; the list endpoint with includeArchived
        # is the authoritative registry view (archived customers
        # 404 on the detail read). Verify identity, restore if
        # archived so the repair loop converges.
        s2, summaries = admin(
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
                    s3, restored = admin(
                        "POST",
                        f"/api/v1/admin/customers/{t['tenantId']}/restore",
                        {})
                    if s3 != 200:
                        raise RuntimeError(
                            f"customer {t['tenantId']}: restore HTTP "
                            f"{s3} {_code(restored)}")
                    log(f"customer restored: {t['tenantId']}")
                else:
                    log(f"customer exists: {t['tenantId']}")
                return
        raise RuntimeError(
            f"customer {t['tenantId']}: HTTP 409 CUSTOMER_EXISTS but "
            f"registry list HTTP {s2} has no matching customer")
    raise RuntimeError(f"customer {t['tenantId']}: HTTP {status} {_code(body)}")


def ensure_instance(state):
    """Returns the identity Secret data, creating/rotating the
    credential only when no stored secret exists."""
    t = OPERATOR
    if state.get("credentialId") and state.get("instanceSecret"):
        log(f"instance exists: {t['instanceId']}")
    else:
        status, body = admin("POST", "/api/v1/admin/instances", {
            "instanceId": t["instanceId"], "tenantId": t["tenantId"],
            "contractId": t["contractId"], "authMode": "HMAC_SECRET",
            "offlineGrace": "PT72H"})
        if status == 409:
            # Instance exists but its one-time secret was not stored
            # (crashed bootstrap): overlapping rotation recovers a
            # credential; the old one stays valid during overlap.
            status, body = admin(
                "POST", f"/api/v1/admin/instances/{t['instanceId']}/rotate",
                {})
        if status not in (200, 201) or not body.get("instanceSecret") \
                or not body.get("credentialId"):
            raise RuntimeError(
                f"instance {t['instanceId']}: HTTP {status} {_code(body)}")
        state["credentialId"] = body["credentialId"]
        state["instanceSecret"] = body["instanceSecret"]
        # Persist before anything else can fail: the secret is
        # shown exactly once.
        put_secret(STATE_SECRET, state)
        log(f"instance ready: {t['instanceId']}")
    return {
        "APP_METERING_INSTANCE_ID": t["instanceId"],
        "APP_METERING_CONTRACT_ID": t["contractId"],
        "APP_METERING_AUTH_MODE": "HMAC_SECRET",
        "APP_METERING_CREDENTIAL_ID": state["credentialId"],
        "APP_METERING_INSTANCE_SECRET": state["instanceSecret"],
    }


def _valid_until(license_record):
    """Parsed validUntil, or None when absent/unparseable (such a
    licence is never reused: fail closed, issue a fresh one)."""
    raw = license_record.get("validUntil")
    if not raw:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(
            str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed


def _reusable_licenses(records, now):
    """Active, unexpired licences bound to this operator instance,
    best first: the one recorded in state, then one already
    carrying the wildcard entry, then latest validUntil."""
    t = OPERATOR
    candidates = []
    for record in records or []:
        if not isinstance(record, dict) or not record.get("licenseId"):
            continue
        if record.get("tenantId") != t["tenantId"] \
                or record.get("instanceId") != t["instanceId"] \
                or record.get("contractId") != t["contractId"]:
            continue
        if str(record.get("status", "")).upper() != "ACTIVE":
            continue
        valid_until = _valid_until(record)
        if valid_until is None or valid_until <= now:
            continue
        wildcard = any(
            isinstance(e, dict) and e.get("tenantId") == "*"
            for e in record.get("tenantLimits") or [])
        candidates.append((wildcard, valid_until, record))
    candidates.sort(key=lambda c: (c[0], c[1], c[2]["licenseId"]),
                    reverse=True)
    return [record for _, _, record in candidates]


def ensure_license(state):
    t = OPERATOR
    # Metering is the licence registry, not the state Secret: a
    # lost/rotated state Secret, or a licence metering's own
    # startup reconciliation issued for this instance, must not
    # make every bootstrap run issue another licence. Reuse the
    # existing active licence for this instance/contract and
    # record its id in state; issue only when none exists.
    status, detail = admin(
        "GET", f"/api/v1/admin/customers/{t['tenantId']}")
    if status == 200 and isinstance(detail, dict):
        reusable = _reusable_licenses(
            detail.get("licenses"),
            datetime.datetime.now(datetime.timezone.utc))
        if reusable:
            recorded = [r for r in reusable
                        if r["licenseId"] == state.get("licenseId")]
            chosen = recorded[0] if recorded else reusable[0]
            if state.get("licenseId") != chosen["licenseId"]:
                state["licenseId"] = chosen["licenseId"]
                put_secret(STATE_SECRET, state)
            log(f"licence exists: {chosen['licenseId']}")
            return chosen["licenseId"]
    elif state.get("licenseId"):
        # Registry read unavailable: fall back to the recorded
        # licence rather than issuing a duplicate blindly.
        status, body = admin(
            "GET", f"/api/v1/admin/licenses/{state['licenseId']}")
        if status == 200 and str(body.get("status", "")).upper() \
                == "ACTIVE" and (_valid_until(body) or
                                  datetime.datetime.min.replace(
                                      tzinfo=datetime.timezone.utc)) \
                > datetime.datetime.now(datetime.timezone.utc):
            log(f"licence exists: {state['licenseId']}")
            return state["licenseId"]
        log(f"licence {state['licenseId']} not reusable "
            f"(HTTP {status}), reissuing")

    def issue():
        status, body = admin("POST", "/api/v1/admin/licenses", {
            "tenantId": t["tenantId"], "instanceId": t["instanceId"],
            "contractId": t["contractId"], "validity": "P365D",
            "tokenValidity": "P7D"})
        return status == 201 and bool(body.get("token")), (status, body)

    # Licence issue 503s until metering has loaded its chain.
    status, body = wait_for("licence issue", issue, timeout_s=600)
    state["licenseId"] = body.get("licenseId") or body.get("id")
    if not state["licenseId"]:
        raise RuntimeError("licence issue: response has no licence id")
    put_secret(STATE_SECRET, state)
    # body["token"] is intentionally discarded: the licence lives
    # in metering and Hayai fetches it with its instance credential.
    log(f"licence issued: {state['licenseId']}")
    return state["licenseId"]


def ensure_wildcard(license_id):
    status, body = admin("GET", f"/api/v1/admin/licenses/{license_id}")
    if status == 200 and isinstance(body, dict):
        entries = body.get("tenantLimitEntries") or []
        if any(isinstance(e, dict) and e.get("tenantId") == "*"
               for e in entries):
            log(f"operator licence wildcard already set: {license_id}")
            return
    status, body = admin(
        "POST", f"/api/v1/admin/licenses/{license_id}/tenant-limits",
        {"tenantLimits": [{"tenantId": "*"}]})
    if status != 200 or not isinstance(body, dict):
        raise RuntimeError(
            f"operator licence wildcard {license_id}: "
            f"HTTP {status} {_code(body)}")
    entries = body.get("tenantLimits") or []
    wildcard = [e for e in entries
                if isinstance(e, dict) and e.get("tenantId") == "*"]
    primary = [e for e in entries
               if isinstance(e, dict)
               and e.get("tenantId") == OPERATOR["tenantId"]]
    if len(wildcard) != 1 or not primary \
            or wildcard[0].get("limits") != WILDCARD_LIMITS:
        raise RuntimeError(
            f"operator licence wildcard {license_id}: effective "
            f"tenantLimits {entries} do not carry the prod-profile "
            f"wildcard {WILDCARD_LIMITS} plus the operator entry")
    log(f"operator licence wildcard set: {license_id}")


def main():
    configure()
    wait_for("metering health",
             lambda: (http("GET", METERING + "/q/health/ready")[0] == 200,
                      "health"),
             timeout_s=600)
    state = get_secret(STATE_SECRET) or {}
    ensure_customer()
    identity = ensure_instance(state)
    license_id = ensure_license(state)
    ensure_wildcard(license_id)
    # Identity last: Hayai (Reloader) restarts on this Secret, and
    # by now customer/instance/licence/wildcard all exist, so its
    # first licence fetch succeeds instead of running degraded.
    put_secret(IDENTITY_SECRET, identity)
    log("operator bootstrap complete")


if __name__ == "__main__":
    main()
