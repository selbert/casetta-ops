"""Unit tests for shared operator bootstrap idempotency (prod+staging).

Run from this directory with:
    python3 -m unittest test_operator_bootstrap.py

Intentionally not listed in the bootstrap kustomization ConfigMap
generator, so it is not deployed to the cluster.
"""
import unittest

import operator_bootstrap as b


class FakeMetering:
    """In-memory admin API + secret store, metering-shaped."""

    def __init__(self):
        self.customer = None
        self.instance = None
        self.license = None
        self.licenses = []
        self.secrets = {}
        self.calls = []

    def admin(self, method, path, body=None):
        self.calls.append((method, path))
        if (method, path) == ("POST", "/api/v1/admin/customers"):
            if self.customer:
                return 409, {"code": "CUSTOMER_EXISTS"}
            self.customer = dict(body)
            return 201, {}
        if (method, path) == ("GET",
                              "/api/v1/admin/customers?includeArchived=true"):
            return 200, [{"customer": self.customer}]
        if method == "POST" and path.endswith("/restore"):
            self.customer.pop("archivedAt", None)
            return 200, {}
        if (method, path) == ("POST", "/api/v1/admin/instances"):
            if self.instance:
                return 409, {"code": "INSTANCE_EXISTS"}
            self.instance = dict(body)
            return 201, {"credentialId": "cred-1",
                         "instanceSecret": "secret-1"}
        if method == "POST" and path.endswith("/rotate"):
            return 200, {"credentialId": "cred-2",
                         "instanceSecret": "secret-2"}
        if (method, path) == ("POST", "/api/v1/admin/licenses"):
            license_id = f"lic-{len(self.licenses) + 1}"
            self.license = {
                "licenseId": license_id, "status": "ACTIVE",
                "tenantId": body["tenantId"],
                "instanceId": body["instanceId"],
                "contractId": body["contractId"],
                "validUntil": "2999-12-19T00:00:00Z",
                "tenantLimits": [], "tenantLimitEntries": []}
            self.licenses.append(self.license)
            return 201, {"licenseId": license_id, "token": "discarded"}
        if method == "GET" and path.startswith("/api/v1/admin/customers/"):
            return 200, {"customer": self.customer,
                         "licenses": list(self.licenses)}
        if method == "GET" and path.startswith("/api/v1/admin/licenses/"):
            license_id = path.rsplit("/", 1)[1]
            for record in self.licenses:
                if record["licenseId"] == license_id:
                    return 200, record
            return 404, {"code": "LICENSE_NOT_FOUND"}
        if method == "POST" and path.endswith("/tenant-limits"):
            entries = [{"tenantId": "*", "limits": b.WILDCARD_LIMITS},
                       {"tenantId": b.OPERATOR["tenantId"],
                        "limits": b.WILDCARD_LIMITS}]
            license_id = path.split("/")[-2]
            for record in self.licenses:
                if record["licenseId"] == license_id:
                    record["tenantLimitEntries"] = entries
                    record["tenantLimits"] = entries
                    self.license = record
            return 200, {"tenantLimits": entries}
        raise AssertionError(f"unexpected admin call {method} {path}")

    def get_secret(self, name):
        return self.secrets.get(name)

    def put_secret(self, name, data):
        self.secrets[name] = dict(data)


PROD_ENV = {
    "BOOTSTRAP_NAMESPACE": "work",
    "BOOTSTRAP_METERING_URL":
        "http://hayai-metering-app.work.svc.cluster.local:8080",
    "BOOTSTRAP_TENANT_ID": "hayai-operator-prod",
    "BOOTSTRAP_COMPANY_ID": "hayai-operator",
    "BOOTSTRAP_DISPLAY_NAME": "Hayai operator",
    "BOOTSTRAP_ENVIRONMENT": "prod",
    "BOOTSTRAP_CONTACT_EMAIL": "hello@hayai.ch",
    "BOOTSTRAP_INSTANCE_ID": "hayai-saas",
    "BOOTSTRAP_CONTRACT_ID": "hayai-operator-contract",
    "BOOTSTRAP_IDENTITY_SECRET": "hayai-metering-instance-secret",
    "BOOTSTRAP_STATE_SECRET": "hayai-operator-bootstrap-state"}

STAGING_ENV = dict(
    PROD_ENV,
    BOOTSTRAP_NAMESPACE="hayai-staging",
    BOOTSTRAP_METERING_URL=
    "http://hayai-metering-app.hayai-staging.svc.cluster.local:8080",
    BOOTSTRAP_TENANT_ID="hayai-staging-operator-prod",
    BOOTSTRAP_COMPANY_ID="hayai-staging",
    BOOTSTRAP_DISPLAY_NAME="Hayai staging operator",
    BOOTSTRAP_CONTACT_EMAIL="operator@staging.invalid",
    BOOTSTRAP_INSTANCE_ID="hayai-staging-saas",
    BOOTSTRAP_CONTRACT_ID="hayai-staging-operator-contract")


class BootstrapTest(unittest.TestCase):
    def setUp(self):
        b.configure(PROD_ENV)
        self.fake = FakeMetering()
        b.admin = self.fake.admin
        b.get_secret = self.fake.get_secret
        b.put_secret = self.fake.put_secret
        b.http = lambda *a, **k: (200, {})
        self._configure = b.configure
        b.configure = lambda env=None: None

    def tearDown(self):
        b.configure = self._configure

    def test_fresh_bootstrap_creates_everything(self):
        b.main()
        self.assertEqual(self.fake.customer["tenantId"],
                         "hayai-operator-prod")
        self.assertEqual(self.fake.customer["companyId"], "hayai-operator")
        identity = self.fake.secrets[b.IDENTITY_SECRET]
        self.assertEqual(identity["APP_METERING_INSTANCE_ID"], "hayai-saas")
        self.assertEqual(identity["APP_METERING_CONTRACT_ID"],
                         "hayai-operator-contract")
        self.assertEqual(identity["APP_METERING_CREDENTIAL_ID"], "cred-1")
        self.assertEqual(identity["APP_METERING_INSTANCE_SECRET"],
                         "secret-1")
        entries = self.fake.license["tenantLimitEntries"]
        self.assertEqual([e["tenantId"] for e in entries],
                         ["*", "hayai-operator-prod"])

    def test_rerun_is_idempotent_and_never_rotates(self):
        b.main()
        self.fake.calls.clear()
        b.main()
        paths = [p for _, p in self.fake.calls]
        self.assertNotIn("/api/v1/admin/instances", paths)
        self.assertNotIn("/api/v1/admin/licenses", paths)
        self.assertFalse(any(p.endswith("/rotate") for p in paths))
        self.assertFalse(any(p.endswith("/tenant-limits") for p in paths))
        self.assertEqual(
            self.fake.secrets[b.IDENTITY_SECRET]
            ["APP_METERING_INSTANCE_SECRET"], "secret-1")

    def test_lost_state_recovers_by_rotation(self):
        b.main()
        self.fake.secrets.clear()  # state + identity lost
        b.main()
        identity = self.fake.secrets[b.IDENTITY_SECRET]
        self.assertEqual(identity["APP_METERING_CREDENTIAL_ID"], "cred-2")
        self.assertEqual(identity["APP_METERING_INSTANCE_SECRET"],
                         "secret-2")
        # The licence is rediscovered in metering, not reissued.
        self.assertEqual(len(self.fake.licenses), 1)
        self.assertEqual(
            self.fake.secrets[b.STATE_SECRET]["licenseId"], "lic-1")

    def test_existing_licence_reused_without_state(self):
        # Metering reconciliation (or an earlier bootstrap whose
        # state Secret was lost) already issued the licence.
        self.fake.licenses.append({
            "licenseId": "operator-auto-hayai-saas", "status": "ACTIVE",
            "tenantId": "hayai-operator-prod",
            "instanceId": "hayai-saas",
            "contractId": "hayai-operator-contract",
            "validUntil": "2999-12-19T00:00:00Z",
            "tenantLimits": [{"tenantId": "*",
                              "limits": b.WILDCARD_LIMITS}],
            "tenantLimitEntries": [{"tenantId": "*",
                                    "limits": b.WILDCARD_LIMITS}]})
        b.main()
        paths = [p for _, p in self.fake.calls]
        self.assertNotIn("/api/v1/admin/licenses", paths)
        self.assertEqual(
            self.fake.secrets[b.STATE_SECRET]["licenseId"],
            "operator-auto-hayai-saas")

    def test_duplicates_converge_on_wildcard_licence(self):
        b.main()
        duplicate = dict(self.fake.license, licenseId="lic-duplicate",
                         tenantLimits=[], tenantLimitEntries=[])
        self.fake.licenses.append(duplicate)
        self.fake.secrets.clear()
        self.fake.calls.clear()
        b.main()
        paths = [p for _, p in self.fake.calls]
        self.assertNotIn("/api/v1/admin/licenses", paths)
        self.assertEqual(
            self.fake.secrets[b.STATE_SECRET]["licenseId"], "lic-1")

    def test_expired_or_disabled_licence_not_reused(self):
        b.main()
        self.fake.license["validUntil"] = "2020-01-01T00:00:00Z"
        b.main()
        self.assertEqual(len(self.fake.licenses), 2)
        self.fake.licenses[-1]["status"] = "DISABLED"
        b.main()
        self.assertEqual(len(self.fake.licenses), 3)

    def test_archived_customer_is_restored(self):
        b.main()
        self.fake.customer["archivedAt"] = "2026-12-19T00:00:00Z"
        b.main()
        self.assertNotIn("archivedAt", self.fake.customer)

    def test_identity_mismatch_fails_closed(self):
        b.main()
        self.fake.customer["companyId"] = "someone-else"
        with self.assertRaises(RuntimeError):
            b.main()





class ConfigureTest(unittest.TestCase):
    def test_staging_env(self):
        b.configure(STAGING_ENV)
        self.assertEqual(b.NS, "hayai-staging")
        self.assertEqual(b.OPERATOR["tenantId"],
                         "hayai-staging-operator-prod")
        self.assertEqual(b.OPERATOR["instanceId"], "hayai-staging-saas")
        self.assertIn("hayai-staging", b.METERING)

    def test_missing_env_fails_closed(self):
        with self.assertRaises(RuntimeError):
            b.configure({"BOOTSTRAP_NAMESPACE": "work"})

if __name__ == "__main__":
    unittest.main()
