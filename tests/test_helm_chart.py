"""
Helm chart (Phase 12): render deploy/helm/logforge and check what it
deploys. Needs `helm` on PATH (or HELM=/path/to/helm); CI installs it.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).resolve().parents[1] / "deploy" / "helm" / "logforge"
HELM = os.getenv("HELM") or shutil.which("helm")

pytestmark = pytest.mark.skipif(not HELM and not os.getenv("LOGFORGE_REQUIRE_HELM"), reason="helm not installed")


def render(*sets, ok=True, values=None):
    args = [HELM, "template", "t", str(CHART)] + (["-f", str(CHART / values)] if values else [])
    for s in sets:
        args += ["--set", s]
    out = subprocess.run(args, capture_output=True, text=True)
    if not ok:
        assert out.returncode != 0
        return out.stderr
    assert out.returncode == 0, out.stderr
    docs = [d for d in yaml.safe_load_all(out.stdout) if d]
    return {(d["kind"], d["metadata"]["name"]): d for d in docs}


def test_lint():
    out = subprocess.run([HELM, "lint", str(CHART), "--set", "secrets.jwtSecret=x"], capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr


def test_default_install():
    objs = render("secrets.jwtSecret=x")
    kinds = sorted({k for k, _ in objs})
    assert kinds == ["ConfigMap", "CronJob", "Deployment", "Job", "PodDisruptionBudget", "Secret", "Service"]
    api = objs[("Deployment", "t-logforge-api")]
    assert api["spec"]["replicas"] == 2
    assert api["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
    container = api["spec"]["template"]["spec"]["containers"][0]
    assert "--reload" not in container["command"]  # the image's dev default
    assert container["readinessProbe"]["httpGet"]["path"] == "/health"
    secret_refs = {e["name"] for e in container["env"] if "valueFrom" in e}
    assert {"JWT_SECRET", "CLICKHOUSE_PASSWORD", "LOGFORGE_S3_SECRET_KEY"} <= secret_refs
    config = objs[("ConfigMap", "t-logforge-config")]["data"]
    assert config["LOGFORGE_RETENTION_JOB"] == "off"  # the CronJob runs it, once per cluster
    assert objs[("PodDisruptionBudget", "t-logforge-api")]["spec"]["minAvailable"] == 1
    retention = objs[("CronJob", "t-logforge-retention")]["spec"]
    assert retention["concurrencyPolicy"] == "Forbid"
    pod = retention["jobTemplate"]["spec"]["template"]["spec"]
    assert pod["containers"][0]["command"] == ["python", "-m", "tier_manager", "run"]
    backup = objs[("CronJob", "t-logforge-backup")]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    assert backup["containers"][0]["command"] == ["python", "-m", "backup", "create"]
    job = objs[("Job", "t-logforge-migrations")]
    assert job["metadata"]["annotations"]["helm.sh/hook"] == "pre-install,pre-upgrade"
    env = {e["name"]: e.get("value") for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["REPLICATED_ENGINES"] == "true" and env["CLICKHOUSE_CLUSTER"] == "logforge"


def test_the_jwt_secret_is_required_and_an_existing_secret_can_replace_the_charts():
    assert "secrets.jwtSecret is required" in render(ok=False)
    objs = render("secrets.existingSecret=mine")
    assert not any(k == "Secret" for k, _ in objs)
    api = objs[("Deployment", "t-logforge-api")]["spec"]["template"]["spec"]["containers"][0]
    refs = {e["valueFrom"]["secretKeyRef"]["name"] for e in api["env"] if "valueFrom" in e}
    assert refs == {"mine"}


def test_autoscaling_and_ingress():
    objs = render("secrets.jwtSecret=x", "api.autoscaling.enabled=true", "ingress.enabled=true", "backup.enabled=false")
    assert "replicas" not in objs[("Deployment", "t-logforge-api")]["spec"]
    assert objs[("HorizontalPodAutoscaler", "t-logforge-api")]["spec"]["minReplicas"] == 2
    paths = [p["path"] for p in objs[("Ingress", "t-logforge")]["spec"]["rules"][0]["http"]["paths"]]
    assert paths == ["/v1", "/health", "/"]
    assert ("CronJob", "t-logforge-backup") not in objs


def test_workers_can_scale_on_consumer_lag_with_keda():
    """A ScaledObject on the ingest group's lag replaces the CPU autoscaler (docs/deployment.md)."""
    objs = render("secrets.jwtSecret=x", "worker.autoscaling.enabled=true", "worker.autoscaling.kafkaLag.enabled=true",
                  "worker.autoscaling.kafkaLag.lagThreshold=8000")
    scaled = objs[("ScaledObject", "t-logforge-worker")]
    assert ("HorizontalPodAutoscaler", "t-logforge-worker") not in objs
    assert "replicas" not in objs[("Deployment", "t-logforge-worker")]["spec"]
    assert scaled["spec"]["scaleTargetRef"]["name"] == "t-logforge-worker"
    assert (scaled["spec"]["minReplicaCount"], scaled["spec"]["maxReplicaCount"]) == (2, 10)
    trigger = scaled["spec"]["triggers"][0]
    assert trigger["type"] == "kafka" and trigger["metadata"]["topic"] == "log-events"
    assert trigger["metadata"]["consumerGroup"] == "logforge-events-logs" and trigger["metadata"]["lagThreshold"] == "8000"
    assert "authenticationRef" not in trigger
    # CPU autoscaling stays the default
    objs = render("secrets.jwtSecret=x", "worker.autoscaling.enabled=true")
    assert ("HorizontalPodAutoscaler", "t-logforge-worker") in objs and ("ScaledObject", "t-logforge-worker") not in objs


def test_the_multi_az_reference_spreads_replicas_over_zones():
    objs = render("secrets.jwtSecret=x", values="values-multi-az.yaml")
    for name in ("t-logforge-api", "t-logforge-worker"):
        spread = objs[("Deployment", name)]["spec"]["template"]["spec"]["topologySpreadConstraints"]
        keys = {c["topologyKey"]: c["whenUnsatisfiable"] for c in spread}
        assert keys == {"kubernetes.io/hostname": "ScheduleAnyway", "topology.kubernetes.io/zone": "DoNotSchedule"}
    assert objs[("PodDisruptionBudget", "t-logforge-api")]["spec"]["minAvailable"] == 2
    assert ("ScaledObject", "t-logforge-worker") in objs
    # zones aren't used by default
    spread = render("secrets.jwtSecret=x")[("Deployment", "t-logforge-api")]["spec"]["template"]["spec"][
        "topologySpreadConstraints"]
    assert [c["topologyKey"] for c in spread] == ["kubernetes.io/hostname"]


def _api_image_pods(objs):
    for (kind, name), d in objs.items():
        if kind not in ("CronJob", "Deployment", "StatefulSet"):
            continue
        spec = d["spec"]
        if kind == "CronJob":
            spec = spec["jobTemplate"]["spec"]["template"]["spec"]
        elif kind in ("Deployment", "StatefulSet"):
            spec = spec["template"]["spec"]
        else:
            continue
        for c in spec["containers"]:
            if "logforge-api" in c["image"]:
                yield name, spec, c


def test_api_image_pods_are_hardened():
    """Non-root, read-only root filesystem, no privilege escalation or capabilities; /tmp and the
    dead-letter directory writable (docs/deployment.md#hardened-images)."""
    objs = render("secrets.jwtSecret=x", "syslog.enabled=true", "syslog.tls=6514", "syslog.tlsSecret=t",
                  "license.existingSecret=lic")
    pods = list(_api_image_pods(objs))
    assert {n for n, _, _ in pods} >= {"t-logforge-api", "t-logforge-worker", "t-logforge-syslog", "t-logforge-retention"}
    for name, spec, c in pods:
        assert spec["securityContext"]["runAsNonRoot"] and spec["securityContext"]["runAsUser"] == 10001, name
        assert spec["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}, name
        sc = c["securityContext"]
        assert sc["readOnlyRootFilesystem"] and not sc["allowPrivilegeEscalation"] and sc["capabilities"]["drop"] == ["ALL"]
        mounts = {m["mountPath"] for m in c["volumeMounts"]}
        assert {"/tmp", "/var/lib/logforge"} <= mounts, name
        assert {v["name"] for v in spec["volumes"]} >= {"lf-tmp", "lf-state"}, name
    api = objs[("Deployment", "t-logforge-api")]["spec"]["template"]["spec"]
    assert "/etc/logforge/license" in {m["mountPath"] for m in api["containers"][0]["volumeMounts"]}
    syslog = objs[("Deployment", "t-logforge-syslog")]["spec"]["template"]["spec"]
    assert "/tls" in {m["mountPath"] for m in syslog["containers"][0]["volumeMounts"]}
    off = render("secrets.jwtSecret=x", "security.hardened=false")
    api = off[("Deployment", "t-logforge-api")]["spec"]["template"]["spec"]
    assert "securityContext" not in api and "securityContext" not in api["containers"][0]


def test_a_commercial_license_is_mounted_from_a_secret():
    objs = render("secrets.jwtSecret=x", "license.existingSecret=logforge-license")
    pod = objs[("Deployment", "t-logforge-api")]["spec"]["template"]["spec"]
    container = pod["containers"][0]
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env["LOGFORGE_LICENSE_FILE"] == "/etc/logforge/license/license.json"
    assert {"name": "license", "mountPath": "/etc/logforge/license", "readOnly": True} in container["volumeMounts"]
    assert {"name": "license", "secret": {"secretName": "logforge-license"}} in pod["volumes"]
    free = render("secrets.jwtSecret=x")[("Deployment", "t-logforge-api")]["spec"]["template"]["spec"]
    assert "license" not in {v["name"] for v in free["volumes"]}  # only the writable emptyDirs
    assert "LOGFORGE_LICENSE_FILE" not in {e["name"] for e in free["containers"][0]["env"]}


def test_ingest_workers_run_beside_the_api():
    objs = render("secrets.jwtSecret=x")
    api = objs[("Deployment", "t-logforge-api")]["spec"]["template"]["spec"]["containers"][0]
    worker_dep = objs[("Deployment", "t-logforge-worker")]
    worker = worker_dep["spec"]["template"]["spec"]["containers"][0]
    role = lambda c: {e["name"]: e.get("value") for e in c["env"]}["LOGFORGE_ROLE"]  # noqa: E731
    assert (role(api), role(worker)) == ("api", "worker")
    assert worker_dep["spec"]["replicas"] == 2 and worker["image"] == api["image"]
    assert ("PodDisruptionBudget", "t-logforge-worker") in objs
    single = render("secrets.jwtSecret=x", "worker.enabled=false")
    assert ("Deployment", "t-logforge-worker") not in single
    assert role(single[("Deployment", "t-logforge-api")]["spec"]["template"]["spec"]["containers"][0]) == "all"
    scaled = render("secrets.jwtSecret=x", "worker.autoscaling.enabled=true")
    assert scaled[("HorizontalPodAutoscaler", "t-logforge-worker")]["spec"]["maxReplicas"] == 10


def test_a_stalled_worker_fails_its_liveness_probe():
    worker = render("secrets.jwtSecret=x")[("Deployment", "t-logforge-worker")]["spec"]["template"]["spec"]["containers"][0]
    assert worker["livenessProbe"]["httpGet"]["path"] == "/health/consumers"
    assert worker["readinessProbe"]["httpGet"]["path"] == "/health"


def test_the_kind_ci_values_render():
    """deploy/helm/ci/values-kind.yaml (.github/workflows/helm-kind.yml)."""
    out = subprocess.run([HELM, "template", "lf", str(CHART), "-f", str(CHART.parent / "ci" / "values-kind.yaml")],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "image: logforge/api:local" in out.stdout and "lf-logforge-api" in out.stdout


def test_the_secret_exists_before_the_migrations_hook_runs():
    """Found by the kind install: the pre-install migrations Job reads the
    chart's Secret, which Helm creates only after pre-install hooks."""
    objs = render("secrets.jwtSecret=x")
    secret = objs[("Secret", "t-logforge-secrets")]["metadata"]["annotations"]
    job = objs[("Job", "t-logforge-migrations")]["metadata"]["annotations"]
    assert "pre-install" in secret["helm.sh/hook"] and "pre-upgrade" in secret["helm.sh/hook"]
    assert int(secret["helm.sh/hook-weight"]) < int(job.get("helm.sh/hook-weight", "0"))


def test_the_syslog_receiver_is_optional_and_takes_its_key_from_a_secret():
    assert ("Deployment", "t-logforge-syslog") not in render("secrets.jwtSecret=x")
    objs = render("secrets.jwtSecret=x", "syslog.enabled=true", "syslog.tls=6514", "syslog.tlsSecret=syslog-tls")
    dep = objs[("Deployment", "t-logforge-syslog")]["spec"]["template"]["spec"]
    env = {e["name"]: e for e in dep["containers"][0]["env"]}
    assert env["LOGFORGE_INGEST_KEY"]["valueFrom"]["secretKeyRef"] == {"name": "logforge-syslog", "key": "ingest-key"}
    assert env["LOGFORGE_API_URL"]["value"] == "http://t-logforge-api:8080"
    ports = {(p["port"], p["protocol"]) for p in objs[("Service", "t-logforge-syslog")]["spec"]["ports"]}
    assert ports == {(5514, "UDP"), (5514, "TCP"), (6514, "TCP")}
    assert {v["name"]: v for v in dep["volumes"]}["tls"]["secret"]["secretName"] == "syslog-tls"


def test_the_wef_collector_is_optional_and_keeps_its_bookmarks():
    assert ("Deployment", "t-logforge-wef") not in render("secrets.jwtSecret=x")
    err = render("secrets.jwtSecret=x", "wef.enabled=true", ok=False)
    assert "wef.publicUrl is required" in err
    objs = render("secrets.jwtSecret=x", "wef.enabled=true", "wef.publicUrl=https://wec.acme.local:5986",
                  "wef.tlsSecret=wef-tls", "wef.caSecret=wef-ca")
    dep = objs[("Deployment", "t-logforge-wef")]["spec"]
    assert dep["replicas"] == 1 and dep["strategy"]["type"] == "Recreate"
    pod = dep["template"]["spec"]
    env = {e["name"]: e for e in pod["containers"][0]["env"]}
    assert env["LOGFORGE_WEF_PUBLIC_URL"]["value"] == "https://wec.acme.local:5986"
    assert env["LOGFORGE_INGEST_KEY"]["valueFrom"]["secretKeyRef"] == {"name": "logforge-wef", "key": "ingest-key"}
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["state"]["persistentVolumeClaim"]["claimName"] == "t-logforge-wef"
    assert volumes["ca"]["secret"]["secretName"] == "wef-ca"
    assert ("PersistentVolumeClaim", "t-logforge-wef") in objs
    assert objs[("Service", "t-logforge-wef")]["spec"]["ports"][0]["port"] == 5986
