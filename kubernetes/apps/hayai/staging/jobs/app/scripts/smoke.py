"""Automated staging smoke Job (hayai#513).

Proves, with synthetic credentials only: internal host behaviour,
gateway auth negatives, machine token claims, a billable conversion,
metering usage visibility, licence chain mode, Mailpit capture and
the agent surface. Fails (non-zero) on the first broken gate; the
CronJob schedule is the retry. No secret/token values are printed.
"""
import base64, datetime, json, os, sys, urllib.parse
sys.path.insert(0, "/scripts")
from common import *

FAILURES = []

RECOVERY_RECIPIENT = "staging-company-01-admin@staging.invalid"

def portal_admin_pk(users):
    """Authentik pk of the seeded tenant-01 portal admin, or None.

    The admin API lists existing portal users with
    ``authentikUserPk``; seed state is not available to smoke, and
    existing users get no new recovery mail from the idempotent
    seed, so smoke must look the user up and trigger one itself.
    """
    if not isinstance(users, list):
        return None
    for user in users:
        if isinstance(user, dict) and user.get("username") == "staging-company-01-admin":
            return user.get("authentikUserPk") or user.get("userPk") or user.get("pk")
    return None

def mailpit_recipient_count(messages, recipient=RECOVERY_RECIPIENT):
    count = 0
    for message in messages if isinstance(messages, list) else []:
        if recipient in json.dumps(message):
            count += 1
    return count

def mailpit_cleared(delete_status, list_status, messages):
    """True only when the purge succeeded and the inbox is empty.

    The capture check counts recipient messages in the newest 50;
    once 50 recovery mails accumulate the count is capped and a new
    mail pushes an old one out, so the count never rises and the
    check times out even though mail arrives. Emptying the staging
    Mailpit before triggering (Thomas, 2026-12-21) makes the count
    start at 0; a failed purge must fail the smoke, not fall back
    to the capped count.
    """
    return (delete_status == 200 and list_status == 200
            and isinstance(messages, list) and len(messages) == 0)

def check(name, cond, detail=""):
    log(f"{'PASS' if cond else 'FAIL'} {name} {detail}")
    if not cond:
        FAILURES.append(name)

def main():
    # Host behaviour through envoy-internal. Envoy's OAuth2 filter
    # only redirects browser-like requests (Accept: text/html);
    # urllib sends no Accept header, so it answers 401/403 instead
    # of the login redirect a browser gets.
    browser = {"Accept": "text/html"}
    def login_redirect(name, url):
        s, h, _ = http("GET", url, headers=browser)
        # Envoy sends lowercase header names; dict(headers) keeps the
        # wire case, so look Location up case-insensitively.
        loc = next((v for k, v in h.items() if k.lower() == "location"), "")
        parts = urllib.parse.urlsplit(loc)
        check(name, s in (301, 302, 303)
              and parts.hostname == "auth-staging.devtom.ch",
              f"HTTP {s} -> {parts.hostname or '-'}{parts.path}")
    login_redirect("app login redirect", APP + "/")
    login_redirect("admin login redirect", ADMIN_HOST + "/")
    s, _, _ = http("GET", PORTAL + "/")
    check("portal public root", s == 200, f"HTTP {s}")
    s, _, _ = http("GET", PORTAL + "/portal")
    check("portal old route 404", s == 404, f"HTTP {s}")
    s, _, _ = http("GET", METERING_HOST + "/")
    check("metering machine host no UI", s == 404, f"HTTP {s}")
    s, _, _ = http("GET", APP + "/api/v1/documents/formats")
    check("anonymous api 401", s == 401, f"HTTP {s}")
    s, _, _ = http("GET", APP + "/api/v1/documents/formats",
                   headers={"X-Hayai-Tenant-Id": "staging-tenant-01-prod",
                            "X-Hayai-Scopes": "hayai:convert"})
    check("forged identity headers rejected", s == 401, f"HTTP {s}")

    # Metering admin API auth negatives + seeded registry.
    s, _, _ = admin("GET", "/api/v1/admin/customers", token="wrong-token")
    check("admin wrong token 401", s == 401, f"HTTP {s}")
    s, _, customers = admin("GET", "/api/v1/admin/customers")
    text = json.dumps(customers)
    check("seeded tenants present",
          s == 200 and all(t["tenantId"] in text for t in TENANTS), f"HTTP {s}")
    s, _, signing = admin("GET", "/api/v1/admin/license-signing-key")
    check("licence chain mode", s == 200 and signing.get("mode") == "chain",
          f"HTTP {s} mode={signing.get('mode')}")

    # Machine token exchange for tenant-01 (real Authentik flow).
    username, secret = os.environ.get("STAGING_API_KEY_01_USERNAME"), os.environ.get("STAGING_API_KEY_01_SECRET")
    check("generated api key present", bool(username and secret))
    if not (username and secret):
        raise SystemExit(1)
    s, _, tok = http("POST", AUTH + "/application/o/token/", form={
        "grant_type": "client_credentials", "client_id": "hayai-staging-api",
        "username": username, "password": secret, "scope": "hayai:convert hayai:detect"})
    check("token exchange", s == 200 and bool(tok.get("access_token")), f"HTTP {s}")
    if s != 200:
        raise SystemExit(1)
    claims = json.loads(base64.urlsafe_b64decode(tok["access_token"].split(".")[1] + "=="))
    check("token tenant claim", claims.get("hayai_tenant_id") == "staging-tenant-01-prod")
    check("token company claim", claims.get("hayai_company_id") == "staging-company-01")
    check("token environment claim", claims.get("hayai_environment") == "prod")
    check("token audience", claims.get("aud") == "https://app-staging.devtom.ch/api")
    check("token issuer", claims.get("iss") == "https://auth-staging.devtom.ch/application/o/hayai-api/")
    s, _, _ = http("POST", AUTH + "/application/o/token/", form={
        "grant_type": "client_credentials", "client_id": "hayai-staging-api",
        "username": username, "password": "wrong", "scope": "hayai:convert"})
    check("wrong app password rejected", s in (400, 401), f"HTTP {s}")

    auth = {"Authorization": "Bearer " + tok["access_token"]}
    s, _, _ = http("GET", APP + "/api/v1/documents/formats", headers=auth)
    check("formats with token", s == 200, f"HTTP {s}")
    s, _, _ = http("GET", APP + "/api/v1/agent/instructions", headers=auth)
    check("agent instructions", s == 200, f"HTTP {s}")

    # Billable conversion (canonical JSON identity conversion).
    doc = {"schemaVersion": "1", "documentNumber": "STAGING-SMOKE-1",
           "typeCode": "COMMERCIAL_INVOICE", "issueDate": "2026-12-01",
           "dueDate": "2026-12-31", "currencyCode": "CHF",
           "seller": {"name": "Staging Seller GmbH"}, "buyer": {"name": "Staging Buyer AG"},
           "lineItems": [], "totals": {"payableAmount": 1081.00}}
    s, _, conv = http("POST", APP + "/api/v1/documents/convert/detailed", headers=auth, body={
        "content": json.dumps(doc), "sourceFormat": "CANONICAL_JSON_V1",
        "targetFormat": "CANONICAL_JSON_V1"})
    # 200 = converted; 422 = strict validation refused the synthetic
    # document. Both are billable and prove auth+conversion+metering;
    # anything else is a broken gate.
    check("conversion billable outcome", s in (200, 422),
          f"HTTP {s} code={conv.get('errorCode')}")

    # Usage must appear in staging metering (operator instance/plan).
    # invoice-data from/to are ISO-8601 instants, not dates:
    # plain dates are refused 422 BILLING_TIME_INVALID.
    now = datetime.datetime.now(datetime.timezone.utc)
    frm = (now - datetime.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    to = (now + datetime.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    def usage_visible():
        s, _, data = admin("GET", f"/api/v1/admin/price-plans/staging-plan-operator/invoice-data?from={frm}&to={to}")
        text = json.dumps(data)
        return s == 200 and ("CONVERT" in text or "PARSE" in text), f"HTTP {s} code={data.get('code') if isinstance(data, dict) else None}"
    try:
        wait_for("metering usage visible", usage_visible, timeout_s=300, interval_s=20)
        check("metering usage visible", True)
    except RuntimeError as e:
        check("metering usage visible", False, str(e))

    # Mailpit recovery capture; no real SMTP path. Seed only mails
    # on first portal-user creation and is idempotent afterwards,
    # so once Mailpit is cleared/restarted no recovery mail exists
    # for existing users and a passive check fails forever. Smoke
    # therefore triggers a fresh recovery mail for the existing
    # tenant-01 admin through the metering admin API and waits for
    # a new message to that recipient (one mail per hourly run).
    def mailpit_messages():
        s, _, mail = http("GET", MAILPIT + "/api/v1/messages?limit=50")
        messages = mail.get("messages", []) if isinstance(mail, dict) else []
        return s, messages
    # Empty Mailpit first (staging sink only; DELETE with no IDs
    # deletes all messages). Fail closed if the purge or the
    # empty-inbox verification fails.
    delete_s, _, _ = http("DELETE", MAILPIT + "/api/v1/messages")
    s, before = mailpit_messages()
    cleared = mailpit_cleared(delete_s, s, before)
    check("mailpit cleared before recovery capture", cleared,
          f"DELETE HTTP {delete_s} list HTTP {s} messages={len(before)}")
    before_count = mailpit_recipient_count(before)
    s, _, users = admin("GET", "/api/v1/admin/customers/staging-tenant-01-prod/portal-users")
    pk = portal_admin_pk(users)
    check("portal admin present", s == 200 and bool(pk), f"HTTP {s}")
    if pk and cleared:
        s, _, body = admin(
            "POST",
            f"/api/v1/admin/customers/staging-tenant-01-prod/portal-users/{pk}/recovery-email",
            {})
        check("portal recovery email triggered", s == 200,
              f"HTTP {s} code={body.get('code') if isinstance(body, dict) else None}")
        def captured():
            s, messages = mailpit_messages()
            count = mailpit_recipient_count(messages)
            return (s == 200 and count > before_count,
                    f"HTTP {s} messages={len(messages)} recipient={count} before={before_count}")
        try:
            wait_for("mailpit recovery capture", captured,
                     timeout_s=120, interval_s=5)
            check("mailpit recovery capture", True)
        except RuntimeError as e:
            check("mailpit recovery capture", False, str(e))
    elif pk:
        check("mailpit recovery capture", False,
              "mailpit not cleared; refusing capped-count capture check")
    else:
        check("mailpit recovery capture", False,
              "tenant-01 portal admin not found; seed has not created portal users")

    if FAILURES:
        log("SMOKE FAILED: " + ", ".join(FAILURES))
        raise SystemExit(1)
    log("SMOKE PASSED")

if __name__ == "__main__":
    main()
