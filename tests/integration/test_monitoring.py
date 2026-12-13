"""Prometheus, the GPU exporter and Grafana work. Local only, free.

Each test first checks its service inside the Docker network, then from Windows
(the `services` marker, checked in conftest.py), so a stale port forward is never
reported as a service bug.
"""

from collections.abc import Callable

import httpx
import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.services("prometheus", "gpu-exporter", "grafana"),
]

PROMETHEUS_URL = "http://127.0.0.1:9090"
GRAFANA_URL = "http://127.0.0.1:3002"
GPU_NAME_REGEX = ".*RTX 5060.*"
# Joins the GPU name (an info metric) onto VRAM used, then keeps only our GPU.
VRAM_USED_QUERY = (
    "nvidia_smi_memory_used_bytes * on(uuid) group_left(name) "
    f'nvidia_smi_gpu_info{{name=~"{GPU_NAME_REGEX}"}}'
)
VRAM_TOTAL_QUERY = VRAM_USED_QUERY.replace("memory_used", "memory_total")


def prom_query(query: str) -> list[dict]:
    r = httpx.get(f"{PROMETHEUS_URL}/api/v1/query", params={"query": query}, timeout=10)
    r.raise_for_status()
    body = r.json()
    assert body["status"] == "success", body
    return body["data"]["result"]


def test_prometheus_reports_gpu_exporter_target_up() -> None:

    r = httpx.get(f"{PROMETHEUS_URL}/api/v1/targets", params={"state": "active"}, timeout=10)
    r.raise_for_status()
    targets = {t["labels"]["job"]: t for t in r.json()["data"]["activeTargets"]}

    assert "gpu" in targets, f"no gpu job; jobs: {sorted(targets)}"
    assert targets["gpu"]["scrapeUrl"] == "http://gpu-exporter:9835/metrics"
    assert targets["gpu"]["health"] == "up", targets["gpu"]["lastError"]


def test_vram_used_is_reported_for_the_rtx_5060() -> None:

    used = prom_query(VRAM_USED_QUERY)
    total = prom_query(VRAM_TOTAL_QUERY)

    assert len(used) == 1, f"expected one RTX 5060 series, got {len(used)}"
    assert "RTX 5060" in used[0]["metric"]["name"]
    used_bytes = float(used[0]["value"][1])
    total_bytes = float(total[0]["value"][1])
    # 8 GB card (nvidia-smi reports 8151 MiB). Used can be 0 when no model is loaded.
    assert 7.5e9 < total_bytes < 9e9
    assert 0 <= used_bytes <= total_bytes


def test_grafana_is_healthy_and_has_the_provisioned_datasource(
    env_value: Callable[[str], str],
) -> None:

    health = httpx.get(f"{GRAFANA_URL}/api/health", timeout=10)
    assert health.status_code == 200
    assert health.json()["database"] == "ok"

    auth = ("admin", env_value("GRAFANA_ADMIN_PASSWORD"))  # never printed
    ds = httpx.get(f"{GRAFANA_URL}/api/datasources/uid/prometheus", auth=auth, timeout=10)
    assert ds.status_code == 200, f"datasource lookup returned HTTP {ds.status_code}"
    assert ds.json()["type"] == "prometheus"
    assert ds.json()["url"] == "http://prometheus:9090"

    check = httpx.get(f"{GRAFANA_URL}/api/datasources/uid/prometheus/health", auth=auth, timeout=15)
    assert check.json()["status"] == "OK", check.json().get("message")


def test_grafana_refuses_anonymous_access() -> None:
    r = httpx.get(f"{GRAFANA_URL}/api/search", timeout=10)
    assert r.status_code == 401
