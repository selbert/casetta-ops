"""Automated staging hard reset (hayai#512/#513).

Triggered only by a reviewed Git change that renames this Job (see
docs/staging-stack.md); the Job in Git is suspended. Sequence mirrors
the proven manual Authentik reset, extended to the whole stack:
suspend Flux + seed/smoke, delete workloads/PVCs/generated state,
clear Mailpit, resume Flux (recreates PVCs/workloads from Git),
resume seed/smoke and trigger an immediate seed run. Synthetic data
only; production is in another namespace and unreachable from here.
"""
import datetime, sys, time
sys.path.insert(0, "/scripts")
from common import *

KS = ["authentik-staging", "hayai-staging-metering", "hayai-staging-hayai",
      "hayai-staging-dashboard"]
HR = ["authentik-staging", "hayai-metering", "hayai"]
CRON = ["hayai-staging-seed", "hayai-staging-smoke",
        "hayai-operator-bootstrap"]

def patch(path, body):
    status, _ = k8s("PATCH", path, body)
    log(f"PATCH {path}: HTTP {status}")
    return status

def delete(path):
    status, _ = k8s("DELETE", path)
    log(f"DELETE {path}: HTTP {status}")
    return status

def suspend_all(suspend):
    for name in KS:
        patch(f"/apis/kustomize.toolkit.fluxcd.io/v1/namespaces/{NS}/kustomizations/{name}",
              {"spec": {"suspend": suspend}})
    for name in HR:
        patch(f"/apis/helm.toolkit.fluxcd.io/v2/namespaces/{NS}/helmreleases/{name}",
              {"spec": {"suspend": suspend}})
    for name in CRON:
        patch(f"/apis/batch/v1/namespaces/{NS}/cronjobs/{name}",
              {"spec": {"suspend": suspend}})

def main():
    log("staging hard reset starting (synthetic data only)")
    suspend_all(True)
    for kind, name in [("deployments", "hayai"), ("deployments", "hayai-metering"),
                       ("deployments", "hayai-metering-postgres"),
                       ("deployments", "authentik-staging-server"),
                       ("deployments", "authentik-staging-worker"),
                       ("statefulsets", "authentik-staging-postgresql")]:
        delete(f"/apis/apps/v1/namespaces/{NS}/{kind}/{name}")
    # Wait for pods to release PVCs.
    def pods_gone():
        status, body = k8s("GET", f"/api/v1/namespaces/{NS}/pods")
        names = [p["metadata"]["name"] for p in body.get("items", [])]
        blocking = [n for n in names if not n.startswith(("hayai-staging-reset", "mailpit-"))]
        return not blocking, ",".join(blocking)
    wait_for("workload pods gone", pods_gone, timeout_s=300, interval_s=10)
    for pvc in ("authentik-staging", "hayai-metering-pg19"):
        delete(f"/api/v1/namespaces/{NS}/persistentvolumeclaims/{pvc}")
    # Bootstrap identity/state too: metering DB is wiped, so a
    # stale credential/licence id must not survive into the fresh
    # stack (shared operator-bootstrap Job recreates them).
    for secret in ("hayai-staging-generated", "hayai-staging-license-chain",
                   "hayai-metering-instance-secret",
                   "hayai-operator-bootstrap-state"):
        delete(f"/api/v1/namespaces/{NS}/secrets/{secret}")
    delete(f"/api/v1/namespaces/{NS}/configmaps/hayai-staging-generated")
    status, _, _ = http("DELETE", MAILPIT + "/api/v1/messages")
    log(f"mailpit cleared: HTTP {status}")
    suspend_all(False)
    # Immediate bootstrap + reseed instead of waiting for the
    # CronJob schedules (seed waits for the operator tenant).
    for cron_name in ("hayai-operator-bootstrap", "hayai-staging-seed"):
        status, cron = k8s(
            "GET", f"/apis/batch/v1/namespaces/{NS}/cronjobs/{cron_name}")
        if status == 200:
            job = {"apiVersion": "batch/v1", "kind": "Job",
                   "metadata": {"name": cron_name + "-reset-" +
                                datetime.datetime.now().strftime("%Y%m%d%H%M%S"),
                                "namespace": NS},
                   "spec": cron["spec"]["jobTemplate"]["spec"]}
            status, _ = k8s("POST", f"/apis/batch/v1/namespaces/{NS}/jobs", job)
            log(f"immediate {cron_name} job created: HTTP {status}")
    log("staging hard reset complete; Flux + seed recreate known state")

if __name__ == "__main__":
    main()
