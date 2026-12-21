"""Unit tests for the staging hard-reset sequence (hayai#512/#513).

Run from this directory with:
    python3 -m unittest test_reset.py

Intentionally not listed in the jobs kustomization ConfigMap
generator, so it is not deployed to the cluster. The Kubernetes
and Mailpit calls are mocked: these tests prove the deterministic
reset sequence (suspend -> delete -> clear -> resume -> immediate
bootstrap/seed) and that every call stays inside hayai-staging,
without touching a cluster.
"""
import unittest
from unittest import mock

import reset


class ResetSequenceTest(unittest.TestCase):
    def run_reset(self):
        calls = []

        def fake_k8s(method, path, body=None):
            calls.append((method, path, body))
            if method == "GET" and "/cronjobs/" in path:
                return 200, {"spec": {"jobTemplate": {"spec": {"backoffLimit": 1}}}}
            return 200, {}

        with mock.patch.object(reset, "k8s", fake_k8s), \
                mock.patch.object(reset, "http",
                                  return_value=(200, {}, {})) as http, \
                mock.patch.object(reset, "wait_for") as wait:
            reset.main()
        return calls, http, wait

    def test_every_call_stays_in_staging_namespace(self):
        calls, http, _ = self.run_reset()
        for method, path, _body in calls:
            self.assertIn("/namespaces/hayai-staging/", path,
                          f"{method} {path} leaves hayai-staging")
        http.assert_called_once_with(
            "DELETE", reset.MAILPIT + "/api/v1/messages")

    def test_suspends_before_deleting_and_resumes_after(self):
        calls, _http, wait = self.run_reset()
        patches = [(p, b["spec"]["suspend"]) for m, p, b in calls
                   if m == "PATCH"]
        deletes = [p for m, p, _b in calls if m == "DELETE"]
        # 4 Kustomizations + 3 HelmReleases + 3 CronJobs, twice.
        self.assertEqual(len(patches), 20)
        self.assertTrue(all(s for _p, s in patches[:10]))
        self.assertTrue(all(not s for _p, s in patches[10:]))
        first_delete = next(i for i, (m, _p, _b) in enumerate(calls)
                            if m == "DELETE")
        last_suspend = max(i for i, (m, _p, b) in enumerate(calls)
                           if m == "PATCH" and b["spec"]["suspend"])
        first_resume = min(i for i, (m, _p, b) in enumerate(calls)
                           if m == "PATCH" and not b["spec"]["suspend"])
        last_delete = max(i for i, (m, _p, _b) in enumerate(calls)
                          if m == "DELETE")
        self.assertLess(last_suspend, first_delete)
        self.assertLess(last_delete, first_resume)
        wait.assert_called_once()
        self.assertEqual(len(deletes), 13)

    def test_deletes_exactly_the_disposable_state(self):
        calls, _http, _wait = self.run_reset()
        deleted = {p.rsplit("/", 1)[-1] for m, p, _b in calls
                   if m == "DELETE"}
        self.assertEqual(deleted, {
            # workloads
            "hayai", "hayai-metering", "hayai-metering-postgres",
            "authentik-staging-server", "authentik-staging-worker",
            "authentik-staging-postgresql",
            # database PVCs
            "authentik-staging",
            # generated/bootstrap state (hayai-metering PVC above)
            "hayai-staging-generated", "hayai-staging-license-chain",
            "hayai-metering-instance-secret",
            "hayai-operator-bootstrap-state",
        })

    def test_triggers_immediate_bootstrap_and_seed(self):
        calls, _http, _wait = self.run_reset()
        created = [b["metadata"]["name"] for m, p, b in calls
                   if m == "POST" and p.endswith("/jobs")]
        self.assertEqual(len(created), 2)
        self.assertTrue(created[0].startswith(
            "hayai-operator-bootstrap-reset-"))
        self.assertTrue(created[1].startswith("hayai-staging-seed-reset-"))
        for _m, _p, body in calls:
            if body and body.get("kind") == "Job":
                self.assertEqual(body["metadata"]["namespace"],
                                 "hayai-staging")


if __name__ == "__main__":
    unittest.main()
