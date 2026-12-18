"""Shared helpers for Hayai staging seed/smoke/reset Jobs (hayai#512/#513).

Stdlib only: the job image is plain python:3.13-alpine, no pip installs
at runtime (staging egress is closed by NetworkPolicy anyway).
Secrets are never printed: log lines carry identifiers and status
codes only.
"""
import base64, hashlib, http.client, json, os, socket, ssl, time, urllib.error, urllib.parse, urllib.request

NS = "hayai-staging"
METERING = "http://hayai-metering-app.hayai-staging.svc.cluster.local:8080"
MAILPIT = "http://mailpit.hayai-staging.svc.cluster.local:8025"
# Seed calls the Authentik API directly over plain HTTP on the
# in-cluster Service (explicit port 80): bearer-token API traffic
# needs no gateway, TLS or LAN DNS name. AUTH below stays the
# logical https identity smoke asserts on through the gateway.
AUTH_SERVICE = "http://authentik-staging-server.hayai-staging.svc.cluster.local:80"
AUTH = "https://auth-staging.devtom.ch"
APP = "https://app-staging.devtom.ch"
ADMIN_HOST = "https://admin-staging.devtom.ch"
PORTAL = "https://portal-staging.devtom.ch"
METERING_HOST = "https://metering-staging.devtom.ch"
# Logical staging hostnames above are routing/TLS identities, not DNS
# names the jobs resolve: *-staging.devtom.ch exists only in LAN DNS.
# Seed/smoke connect to the envoy-internal Service DNS name and send
# the logical hostname as Host + TLS SNI, so gateway routing, OIDC
# issuers and certificate verification behave exactly as through the
# LoadBalancer, without depending on LAN/CoreDNS stub resolution.
GATEWAY_SERVICE = "envoy-internal.network.svc.cluster.local"
STAGING_HOSTS = {"auth-staging.devtom.ch", "app-staging.devtom.ch",
                 "admin-staging.devtom.ch", "portal-staging.devtom.ch",
                 "metering-staging.devtom.ch"}

# Synthetic staging registry: operator tenant + 10 prod-profile
# tenants (hayai#507 first load-test target). Deterministic IDs are
# also declared in the Hayai tenant registry (hayai/app/helmrelease).
OPERATOR = {"tenantId": "hayai-staging-operator-prod", "companyId": "hayai-staging",
            "displayName": "Hayai staging operator", "environment": "prod",
            "contactEmail": "operator@staging.invalid",
            "instanceId": "hayai-staging-saas", "contractId": "hayai-staging-operator-contract"}
TENANTS = [OPERATOR] + [
    {"tenantId": f"staging-tenant-{i:02d}-prod", "companyId": f"staging-company-{i:02d}",
     "displayName": f"Staging Company {i:02d}", "environment": "prod",
     "contactEmail": f"ops@staging-company-{i:02d}.invalid",
     "instanceId": f"staging-instance-{i:02d}", "contractId": f"staging-contract-{i:02d}"}
    for i in range(1, 11)]

def log(msg):
    print(msg, flush=True)

class _GatewayHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to the envoy-internal Service, SNI = logical staging host."""
    def __init__(self, host, timeout=None, context=None):
        logical = urllib.parse.urlsplit("//" + host).hostname
        super().__init__(GATEWAY_SERVICE, 443, timeout=timeout, context=context)
        self._logical_host = logical
    def connect(self):
        raw = socket.create_connection((self.host, self.port), self.timeout,
                                       self.source_address)
        try:
            self.sock = self._context.wrap_socket(
                raw, server_hostname=self._logical_host)
        except Exception:
            raw.close()
            raise

class _GatewayHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_GatewayHTTPSConnection, req, context=self._context)

def http(method, url, body=None, headers=None, form=None, timeout=30):
    data = None
    hdrs = dict(headers or {})
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    parsed = urllib.parse.urlsplit(url)
    via_gateway = parsed.hostname in STAGING_HOSTS
    if via_gateway:
        hdrs.setdefault("Host", parsed.hostname)
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    # Do not follow redirects: smoke asserts on them.
    opener = (urllib.request.build_opener(NoRedirect, _GatewayHTTPSHandler())
              if via_gateway else urllib.request.build_opener(NoRedirect))
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, dict(r.headers), _json(raw)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), _json(e.read())

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def _json(raw):
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {"_text": raw[:500].decode("utf-8", "replace")}

def admin(method, path, body=None, token=None):
    return http(method, METERING + path, body=body, headers={
        "X-Admin-Token": token if token is not None else os.environ.get("METERING_ADMIN_TOKEN", ""),
        "X-Admin-Actor": "hayai-staging-seed"})

# --- Kubernetes API (in-cluster service account) ---
_K8S = "https://kubernetes.default.svc"
def k8s(method, path, body=None, content_type=None):
    token = open("/var/run/secrets/kubernetes.io/serviceaccount/token").read().strip()
    ctx = ssl.create_default_context(
        cafile="/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(_K8S + path, data=data, method=method, headers={
        "Authorization": "Bearer " + token,
        "Content-Type": content_type or (
            "application/merge-patch+json" if method == "PATCH"
            else "application/json")})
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
    return {k: base64.b64decode(v).decode() for k, v in (body.get("data") or {}).items()}

def put_secret(name, data, labels=None):
    payload = {"apiVersion": "v1", "kind": "Secret",
               "metadata": {"name": name, "namespace": NS,
                            "labels": labels or {"app.kubernetes.io/part-of": "hayai-staging"}},
               "type": "Opaque",
               "data": {k: base64.b64encode(v.encode()).decode() for k, v in data.items()}}
    status, _ = k8s("PUT", f"/api/v1/namespaces/{NS}/secrets/{name}", payload)
    if status == 404:
        status, _ = k8s("POST", f"/api/v1/namespaces/{NS}/secrets", payload)
    if status not in (200, 201):
        raise RuntimeError(f"put secret {name}: HTTP {status}")

def put_configmap(name, data):
    payload = {"apiVersion": "v1", "kind": "ConfigMap",
               "metadata": {"name": name, "namespace": NS,
                            "labels": {"app.kubernetes.io/part-of": "hayai-staging"}},
               "data": data}
    status, _ = k8s("PUT", f"/api/v1/namespaces/{NS}/configmaps/{name}", payload)
    if status == 404:
        status, _ = k8s("POST", f"/api/v1/namespaces/{NS}/configmaps", payload)
    if status not in (200, 201):
        raise RuntimeError(f"put configmap {name}: HTTP {status}")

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

# --- Ed25519 (RFC 8032 reference maths, stdlib only) ---
# Used once per staging licence-chain generation: an ephemeral staging
# root signs the intermediate certificate and is then discarded (never
# persisted), mirroring the production ceremony shape without ever
# touching production key material.
_B, _Q = 256, 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
def _H(m): return hashlib.sha512(m).digest()
def _expmod(b, e, m):
    return pow(b, e, m)
_D = -121665 * _expmod(121666, _Q - 2, _Q) % _Q
_I = _expmod(2, (_Q - 1) // 4, _Q)
def _xrecover(y):
    xx = (y * y - 1) * _expmod(_D * y * y + 1, _Q - 2, _Q)
    x = _expmod(xx, (_Q + 3) // 8, _Q)
    if (x * x - xx) % _Q != 0:
        x = (x * _I) % _Q
    if x % 2 != 0:
        x = _Q - x
    return x
_By = 4 * _expmod(5, _Q - 2, _Q) % _Q
_Bx = _xrecover(_By)
_Bp = [_Bx % _Q, _By % _Q]
def _edwards(P, Qp):
    x1, y1 = P; x2, y2 = Qp
    denom = _expmod(1 + _D * x1 * x2 * y1 * y2, _Q - 2, _Q)
    x3 = (x1 * y2 + x2 * y1) * denom % _Q
    denom = _expmod(1 - _D * x1 * x2 * y1 * y2, _Q - 2, _Q)
    y3 = (y1 * y2 + x1 * x2) * denom % _Q
    return [x3, y3]
def _scalarmult(P, e):
    if e == 0:
        return [0, 1]
    Qp = _scalarmult(P, e // 2)
    Qp = _edwards(Qp, Qp)
    if e & 1:
        Qp = _edwards(Qp, P)
    return Qp
def _encodeint(y):
    return y.to_bytes(32, "little")
def _encodepoint(P):
    bits = [(P[1] >> i) & 1 for i in range(255)] + [P[0] & 1]
    return bytes(sum(bits[i * 8 + j] << j for j in range(8)) for i in range(32))
def _bit(h, i):
    return (h[i // 8] >> (i % 8)) & 1
def ed25519_public(seed32):
    h = _H(seed32)
    a = 2**254 + sum(2**i * _bit(h, i) for i in range(3, 254))
    return _encodepoint(_scalarmult(_Bp, a))
def ed25519_sign(seed32, msg):
    h = _H(seed32)
    a = 2**254 + sum(2**i * _bit(h, i) for i in range(3, 254))
    pub = _encodepoint(_scalarmult(_Bp, a))
    r = int.from_bytes(_H(h[32:64] + msg), "little") % _L
    R = _scalarmult(_Bp, r)
    S = (r + int.from_bytes(_H(_encodepoint(R) + pub + msg), "little") * a) % _L
    return _encodepoint(R) + _encodeint(S)
def b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
def spki_b64(pub32):
    return base64.b64encode(bytes.fromhex("302a300506032b6570032100") + pub32).decode()
def pkcs8_b64(seed32):
    return base64.b64encode(bytes.fromhex("302e020100300506032b657004220420") + seed32).decode()
