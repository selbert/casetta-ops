"""Unit tests for staging seed idempotency.

Run from this directory with:
    python3 -m unittest test_seed.py

Intentionally not listed in the jobs kustomization ConfigMap
generator, so it is not deployed to the cluster.
"""
import unittest
from unittest import mock

import seed

TENANT = {"tenantId": "staging-operator-test",
          "companyId": "staging-operator",
          "displayName": "Hayai staging operator (test)",
          "environment": "test",
          "contactEmail": "staging-operator@staging.devtom.ch"}


def summary(archived_at=None, company="staging-operator", env="test"):
    return {"customer": {"tenantId": TENANT["tenantId"],
                         "companyId": company, "environment": env,
                         "archivedAt": archived_at}}


class EnsureCustomerTest(unittest.TestCase):
    def run_seed(self, responses):
        calls = []

        def fake_admin(method, path, body=None):
            calls.append((method, path))
            return responses.pop(0)

        with mock.patch.object(seed, "admin", fake_admin):
            seed.ensure_customer(TENANT)
        return calls

    def test_created(self):
        calls = self.run_seed([(201, {}, {})])
        self.assertEqual(calls, [("POST", "/api/v1/admin/customers")])

    def test_exists_is_idempotent_via_registry_list(self):
        # Regression: detail GET 404s for archived/absent read
        # models, so existence must be proven via the list.
        calls = self.run_seed([
            (409, {}, {"code": "CUSTOMER_EXISTS"}),
            (200, {}, [summary()])])
        self.assertEqual(calls[1], (
            "GET", "/api/v1/admin/customers?includeArchived=true"))

    def test_archived_fixture_is_restored(self):
        calls = self.run_seed([
            (409, {}, {"code": "CUSTOMER_EXISTS"}),
            (200, {}, [summary(archived_at="2026-12-18T00:00:00Z")]),
            (200, {}, {})])
        self.assertEqual(calls[2], (
            "POST",
            "/api/v1/admin/customers/staging-operator-test/restore"))

    def test_mismatched_existing_customer_fails_closed(self):
        with self.assertRaises(RuntimeError):
            self.run_seed([
                (409, {}, {"code": "CUSTOMER_EXISTS"}),
                (200, {}, [summary(company="someone-else")])])

    def test_other_conflict_still_fails(self):
        with self.assertRaises(RuntimeError):
            self.run_seed([(409, {}, {"code": "CUSTOMER_ARCHIVED"})])


if __name__ == "__main__":
    unittest.main()
