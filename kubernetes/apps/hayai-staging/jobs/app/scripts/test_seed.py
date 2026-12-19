"""Unit tests for staging seed idempotency.

Run from this directory with:
    python3 -m unittest test_seed.py

Intentionally not listed in the jobs kustomization ConfigMap
generator, so it is not deployed to the cluster.
"""
import json
import os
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


class EnsureLicenseTest(unittest.TestCase):
    def test_wait_for_payload_is_status_body_pair(self):
        # Regression: wait_for returns only the payload, so
        # ensure_license must unpack (status, body) directly.
        # Unpacking "_, (status, body)" raised
        # "too many values to unpack (expected 2)" in staging
        # after the licence had already been issued.
        tenant = dict(TENANT, instanceId="hayai-staging-saas",
                      contractId="staging-contract")
        state = {}
        calls = []

        def fake_admin(method, path, body=None):
            calls.append((method, path))
            return 201, {}, {"licenseId": "lic-1", "token": "tok-1"}

        with mock.patch.object(seed, "admin", fake_admin):
            seed.ensure_license(tenant, state)
        self.assertEqual(calls, [("POST", "/api/v1/admin/licenses")])
        self.assertEqual(state[tenant["tenantId"]]["licenseId"], "lic-1")
        # Licence token is discarded, never persisted: Hayai
        # fetches its licence with its instance credential.
        self.assertNotIn("licenseToken", state[tenant["tenantId"]])


class SaveStateTest(unittest.TestCase):
    def test_no_licence_token_in_generated_secret(self):
        # New licence model (2026-12-19): the generated Secret
        # carries only the instance credential. A stale
        # APP_METERING_LICENSE_TOKEN from an older seed, and
        # licence tokens in old seed state, are stripped on
        # save; no licence is needed to write the reporter env
        # at all.
        # Same for the fixed tenant (2026-12-19):
        # APP_METERING_TENANT_ID is optional and staging omits it
        # so usage is attributed per header tenant; a stale key
        # from an older seed is stripped from the generated
        # Secret and from seed state.
        # Same for the licence root override (2026-12-19): no
        # APP_METERING_LICENSE_ROOT_PUBLIC_KEY is written, so
        # Hayai validates against the production root hardcoded
        # in the application; a stale staging root key from an
        # older seed is stripped from the generated Secret and
        # from seed state. Same for the metering switch:
        # metering is always on in Hayai 3.14.1 and a leftover
        # APP_METERING_ENABLED refuses startup. Instance,
        # contract and credential stay.
        written = {}
        state = {seed.OPERATOR["tenantId"]: {
            "credentialId": "cred-1", "instanceSecret": "sec-1",
            "licenseId": "lic-op", "licenseToken": "stale-tok",
            "APP_METERING_TENANT_ID": seed.OPERATOR["tenantId"],
            "APP_METERING_LICENSE_ROOT_PUBLIC_KEY": "stale-root",
            "APP_METERING_ENABLED": "true"}}
        gen = {"APP_METERING_LICENSE_TOKEN": "stale-tok",
               "APP_METERING_TENANT_ID": seed.OPERATOR["tenantId"],
               "APP_METERING_LICENSE_ROOT_PUBLIC_KEY": "stale-root",
               "APP_METERING_ENABLED": "true"}
        with mock.patch.object(
                seed, "put_secret",
                lambda name, data: written.update({name: data})):
            seed.save_state(gen, state)
        data = written["hayai-staging-generated"]
        self.assertNotIn("APP_METERING_LICENSE_TOKEN", data)
        self.assertNotIn("APP_METERING_TENANT_ID", data)
        self.assertNotIn("APP_METERING_LICENSE_ROOT_PUBLIC_KEY", data)
        self.assertNotIn("APP_METERING_ENABLED", data)
        self.assertEqual(data["APP_METERING_INSTANCE_ID"],
                         seed.OPERATOR["instanceId"])
        self.assertEqual(data["APP_METERING_CONTRACT_ID"],
                         seed.OPERATOR["contractId"])
        self.assertEqual(data["APP_METERING_CREDENTIAL_ID"], "cred-1")
        self.assertEqual(data["APP_METERING_INSTANCE_SECRET"], "sec-1")
        saved = json.loads(data["STAGING_SEED_STATE"])
        self.assertNotIn(
            "licenseToken", saved[seed.OPERATOR["tenantId"]])
        self.assertNotIn(
            "APP_METERING_TENANT_ID", saved[seed.OPERATOR["tenantId"]])
        self.assertNotIn(
            "APP_METERING_LICENSE_ROOT_PUBLIC_KEY",
            saved[seed.OPERATOR["tenantId"]])
        self.assertNotIn(
            "APP_METERING_ENABLED",
            saved[seed.OPERATOR["tenantId"]])


class EnsureRecoveryStageTest(unittest.TestCase):
    def run_recovery(self, deployment):
        calls = []

        def fake_http(method, url, headers=None):
            return 200, {}, {"results": [{"pk": "stage-uuid"}]}

        def fake_k8s(method, path, body=None, content_type=None):
            calls.append((method, body, content_type))
            if method == "GET":
                return 200, deployment
            return 200, {}

        def fake_wait(desc, fn, timeout_s=600):
            ok, payload = fn()
            self.assertTrue(ok, desc)
            return payload

        with mock.patch.dict(os.environ,
                             {"METERING_AUTHENTIK_API_TOKEN": "test"}), \
                mock.patch.object(seed, "http", fake_http), \
                mock.patch.object(seed, "k8s", fake_k8s), \
                mock.patch.object(seed, "wait_for", fake_wait):
            seed.ensure_recovery_stage()
        return calls

    def test_patch_is_strategic_merge_not_json_merge(self):
        # Regression: JSON merge patch replaces the containers array
        # wholesale (bare {name, env}, no image) and the apiserver
        # rejects it HTTP 422, so metering never got the stage UUID
        # and portal users failed PORTAL_USER_RECOVERY_UNAVAILABLE.
        deployment = {"metadata": {"generation": 2},
                      "spec": {"replicas": 1, "template": {"spec": {
                          "containers": [{"name": "app",
                                          "image": "img", "env": []}]}}},
                      "status": {"observedGeneration": 2,
                                 "updatedReplicas": 1, "readyReplicas": 1,
                                 "availableReplicas": 1}}
        calls = self.run_recovery(deployment)
        patch = [c for c in calls if c[0] == "PATCH"]
        self.assertEqual(len(patch), 1)
        self.assertEqual(patch[0][2],
                         "application/strategic-merge-patch+json")
        env = patch[0][1]["spec"]["template"]["spec"]["containers"][0]["env"]
        self.assertEqual(env, [{
            "name": "METERING_AUTHENTIK_PORTAL_RECOVERY_EMAIL_STAGE",
            "value": "stage-uuid"}])

    def test_already_set_is_noop(self):
        deployment = {"spec": {"template": {"spec": {"containers": [{
            "name": "app", "env": [{
                "name": "METERING_AUTHENTIK_PORTAL_RECOVERY_EMAIL_STAGE",
                "value": "stage-uuid"}]}]}}}}
        calls = self.run_recovery(deployment)
        self.assertEqual([c[0] for c in calls], ["GET"])



class EnsureOperatorWildcardTest(unittest.TestCase):
    def run_wildcard(self, responses):
        calls = []

        def fake_admin(method, path, body=None):
            calls.append((method, path, body))
            return responses.pop(0)

        state = {seed.OPERATOR["tenantId"]: {"licenseId": "lic-op"}}
        with mock.patch.object(seed, "admin", fake_admin):
            result = seed.ensure_operator_wildcard(state)
        return result, calls

    def test_already_set_is_idempotent_no_post(self):
        result, calls = self.run_wildcard([
            (200, {}, {"tenantLimitEntries": [
                {"tenantId": "*", "limits": None},
                {"tenantId": seed.OPERATOR["tenantId"], "limits": None}]})])
        self.assertTrue(result)
        self.assertEqual([c[0] for c in calls], ["GET"])

    def test_sets_wildcard_and_verifies_prod_profile_limits(self):
        result, calls = self.run_wildcard([
            (200, {}, {"tenantLimitEntries": []}),
            (200, {}, {"tenantLimits": [
                {"tenantId": "*", "limits": seed.OPERATOR_WILDCARD_LIMITS},
                {"tenantId": seed.OPERATOR["tenantId"],
                 "limits": seed.OPERATOR_WILDCARD_LIMITS}]})])
        self.assertTrue(result)
        self.assertEqual(calls[1], (
            "POST", "/api/v1/admin/licenses/lic-op/tenant-limits",
            {"tenantLimits": [{"tenantId": "*"}]}))

    def test_old_metering_image_is_pending_not_failure(self):
        # Pinned metering predates #170: tenant-limits API 404s and
        # the repair loop retries after the release pin lands.
        result, _ = self.run_wildcard([
            (200, {}, {}),
            (404, {}, {"code": "NOT_FOUND"})])
        self.assertFalse(result)

    def test_allowlist_not_rolled_out_is_pending(self):
        result, _ = self.run_wildcard([
            (200, {}, {"tenantLimitEntries": []}),
            (422, {}, {"code": "LICENSE_WILDCARD_NOT_ALLOWED"})])
        self.assertFalse(result)

    def test_wrong_effective_limits_fail_closed(self):
        with self.assertRaises(RuntimeError):
            self.run_wildcard([
                (200, {}, {"tenantLimitEntries": []}),
                (200, {}, {"tenantLimits": [
                    {"tenantId": "*",
                     "limits": {"requestsPerMinute": 999999}}]})])

if __name__ == "__main__":
    unittest.main()
