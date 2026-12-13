"""Runs the Phase 0 smoke test in --local-only mode (reader only, 0 OpenRouter requests)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.services("litellm", "langfuse-web", "postgres", "prometheus", "grafana"),
]

SMOKE = Path(__file__).resolve().parents[2] / "scripts" / "smoke.py"


def test_smoke_local_only_passes_and_writes_measured_results(tmp_path: Path) -> None:
    # tmp_path keeps test runs out of evals/results (that folder holds real, committed runs).
    run = subprocess.run(
        [sys.executable, str(SMOKE), "--local-only", "--results-dir", str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-2000:]

    files = list(tmp_path.glob("phase0-smoke-*.json"))
    assert len(files) == 1
    res = json.loads(files[0].read_text(encoding="utf-8"))

    assert res["passed"] is True
    assert res["mode"] == "local-only"
    assert res["openrouter_requests"] == 0
    assert [c["alias"] for c in res["calls"]] == ["reader"]
    assert res["models"]["reader"]["quantization"]  # from Ollama /api/show, e.g. Q4_K_M
    reader = res["calls"][0]
    assert reader["prompt_tokens"] > 0 and reader["completion_tokens"] > 0
    assert reader["vram"]["vram_total_mib"] > 0
    assert len(reader["langfuse"]["trace_id"]) == 32
    assert all(c["passed"] for c in res["checks"])
