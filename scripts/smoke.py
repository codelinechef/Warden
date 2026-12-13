"""Phase 0 smoke test.

Run: `uv run python scripts/smoke.py [--local-only]` or `./scripts/tasks.ps1 smoke`.

Proves Phase 0's "done when": a call to each model shows up in Langfuse with tokens, latency
and VRAM. One run:
  1. runs doctor's checks (stops with recovery advice if the stack or a port forward is broken);
  2. calls `reader` (local Qwen) and, unless --local-only, `planner` (OpenRouter) once each
     through LiteLLM, with num_retries=0 and disable_fallbacks=true: exactly 1 OpenRouter request;
  3. right after each call, measures VRAM (host nvidia-smi + Ollama /api/ps);
  4. waits for each call's trace in Langfuse and attaches the VRAM numbers to it as a child
     span with metadata (OTLP/HTTP JSON to Langfuse's OTel endpoint, same trace id);
  5. reads everything back from Langfuse, evaluates the checks, writes
     evals/results/phase0-smoke-<UTC timestamp>.json, prints a table.
Exit 0 only if every check passes. Values in the results file are only what this run measured.
The master key and Langfuse keys are read from .env and never printed.
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import doctor  # scripts/doctor.py (same folder, so it is on sys.path)
import httpx

REPO = Path(__file__).resolve().parents[1]
ENV_FILE = REPO / ".env"
RESULTS_DIR = REPO / "evals" / "results"
LITELLM_URL = "http://127.0.0.1:4000"
LANGFUSE_URL = "http://127.0.0.1:3001"
OLLAMA_URL = "http://127.0.0.1:11434"
READER_OLLAMA_MODEL = "qwen3:8b"  # must match config/litellm.yaml
PROMPT_VERSION = "phase0-smoke-v1"  # bump when PROMPT changes, so results stay comparable
PROMPT = "Reply with exactly one word: ready"
LANGFUSE_TIMEOUT_S = 120
POLL_S = 2
OBS_FIELDS = "core,basic,model,usage,metrics,metadata"
MIB = 2**20


# ---------------------------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------------------------


@dataclass
class CallResult:
    alias: str
    trace_id: str
    http_status: int
    routed_model: str  # x-litellm-model-name: the deployment LiteLLM actually called
    model_group: str  # x-litellm-model-group
    attempted_retries: int | None
    attempted_fallbacks: int | None
    prompt_tokens: int | None
    completion_tokens: int | None
    client_latency_s: float
    answer_nonempty: bool
    error: str = ""
    streamed: bool = False  # smoke calls are not streamed (see time_to_first_token)


@dataclass
class VramSnapshot:
    measured_at: str  # ISO 8601 UTC
    source: str
    gpu_name: str
    vram_used_mib: int
    vram_total_mib: int
    ollama_model: str | None = None
    ollama_size_mib: int | None = None
    ollama_size_vram_mib: int | None = None
    ollama_context_length: int | None = None

    def metadata(self, include_ollama: bool) -> dict[str, str | int]:
        """What goes onto the Langfuse trace (ollama_* only for the reader)."""
        md: dict[str, str | int] = {
            "vram_used_mib": self.vram_used_mib,
            "vram_total_mib": self.vram_total_mib,
            "gpu_name": self.gpu_name,
            "source": self.source,
            "measured_at": self.measured_at,
        }
        if include_ollama and self.ollama_size_vram_mib is not None:
            md["ollama_size_vram_mib"] = self.ollama_size_vram_mib
            md["ollama_context_length"] = self.ollama_context_length or 0
        return md


@dataclass
class TraceReadback:
    generation_id: str | None = None
    model_name: str | None = None  # span attribute llm.model_name
    input_tokens: int | None = None
    output_tokens: int | None = None  # visible answer tokens ("output" in Langfuse)
    output_reasoning_tokens: int | None = None  # hidden thinking tokens, if the model reasons
    latency_s: float | None = None
    time_to_first_token_s: float | None = None
    environment: str | None = None
    vram_observation_id: str | None = None
    vram_metadata: dict = field(default_factory=dict)


@dataclass
class Check:
    call: str
    name: str
    passed: bool
    detail: str


# ---------------------------------------------------------------------------------------------
# Pure functions (unit tested in tests/test_smoke.py)
# ---------------------------------------------------------------------------------------------


def parse_nvidia_smi(output: str) -> tuple[str, int, int]:
    """Parse `nvidia-smi --query-gpu=name,memory.used,memory.total --format=csv,noheader,nounits`
    (first GPU) into (name, used MiB, total MiB)."""
    first = output.strip().splitlines()[0]
    name, used, total = (part.strip() for part in first.rsplit(",", 2))
    return name, int(used), int(total)


def find_ollama_model(ps: dict, model: str) -> dict | None:
    """The entry for `model` in Ollama's /api/ps response, or None if it is not loaded."""
    return next((m for m in ps.get("models", []) if m.get("name") == model), None)


def strip_provider(model: str) -> str:
    """'ollama_chat/qwen3:8b' -> 'qwen3:8b'; 'openrouter/x/y' -> 'x/y'; else unchanged."""
    for prefix in ("ollama_chat/", "ollama/", "openrouter/"):
        if model.startswith(prefix):
            return model[len(prefix) :]
    return model


def time_to_first_token(call: CallResult, trace: TraceReadback) -> float | None:
    """TTFT only means something for a streamed call. For a non-streamed one Langfuse reports
    TTFT equal to the total latency, which would be misleading, so record None."""
    return trace.time_to_first_token_s if call.streamed else None


def upstream_requests(call: CallResult) -> int | None:
    """Provider requests one proxied call made: 1 + retries + fallbacks (None if unknown)."""
    if call.attempted_retries is None or call.attempted_fallbacks is None:
        return None
    return 1 + call.attempted_retries + call.attempted_fallbacks


def langfuse_completion_tokens(trace: TraceReadback) -> int | None:
    """Langfuse splits completion tokens into `output` and `output_reasoning_tokens`;
    LiteLLM's completion_tokens counts both."""
    if trace.output_tokens is None:
        return None
    return trace.output_tokens + (trace.output_reasoning_tokens or 0)


def evaluate_call(
    call: CallResult,
    expected_group: str,
    vram: VramSnapshot | None,
    trace: TraceReadback,
    expect_ollama: bool,
) -> list[Check]:
    """All PASS/FAIL checks for one call, from what was measured and read back."""
    a = call.alias

    def check(name: str, passed: bool, detail: str) -> Check:
        return Check(a, name, bool(passed), detail)

    expected_vram = vram.metadata(include_ollama=expect_ollama) if vram else {}
    vram_keys = set(expected_vram) - {"gpu_name"}
    checks = [
        check("http_200", call.http_status == 200, f"HTTP {call.http_status} {call.error}".strip()),
        check(
            "routed_to_alias",
            call.model_group == expected_group,
            f"model group {call.model_group or '-'}, deployment {call.routed_model or '-'}",
        ),
        check(
            "single_upstream_request",
            upstream_requests(call) == 1,
            f"retries={call.attempted_retries}, fallbacks={call.attempted_fallbacks}",
        ),
        check("answer_nonempty", call.answer_nonempty, "assistant content present"),
        check(
            "langfuse_trace_found",
            trace.generation_id is not None,
            f"trace {call.trace_id}, generation {trace.generation_id or '-'}",
        ),
        check(
            "langfuse_model",
            bool(call.routed_model) and trace.model_name == strip_provider(call.routed_model),
            f"llm.model_name={trace.model_name}",
        ),
        check(
            "langfuse_tokens",
            bool(trace.input_tokens and trace.output_tokens)
            and (trace.input_tokens, langfuse_completion_tokens(trace))
            == (call.prompt_tokens, call.completion_tokens),
            f"input={trace.input_tokens}, output={trace.output_tokens}, "
            f"reasoning={trace.output_reasoning_tokens} "
            f"(LiteLLM said prompt={call.prompt_tokens}, completion={call.completion_tokens})",
        ),
        check(
            "langfuse_latency",
            trace.latency_s is not None and trace.latency_s > 0,
            f"latency={trace.latency_s}s",
        ),
        check(
            "vram_measured",
            vram is not None and vram.vram_total_mib > 0 and vram.vram_used_mib >= 0,
            f"{vram.vram_used_mib}/{vram.vram_total_mib} MiB" if vram else "no measurement",
        ),
        check(
            "langfuse_vram_metadata",
            bool(vram_keys)
            and all(trace.vram_metadata.get(k) == expected_vram[k] for k in vram_keys),
            "read back "
            + (", ".join(f"{k}={trace.vram_metadata.get(k)}" for k in sorted(vram_keys)) or "-"),
        ),
    ]
    if expect_ollama:
        on_gpu = (
            vram is not None
            and vram.ollama_size_vram_mib is not None
            and vram.ollama_size_vram_mib == vram.ollama_size_mib
        )
        checks.append(
            check(
                "reader_fully_on_gpu",
                on_gpu,
                f"ollama size_vram={vram.ollama_size_vram_mib if vram else None} MiB "
                f"of {vram.ollama_size_mib if vram else None} MiB",
            )
        )
    return checks


def build_results(
    *,
    run_id: str,
    started_at: str,
    finished_at: str,
    local_only: bool,
    git: dict,
    models: dict,
    calls: list[CallResult],
    vram: dict[str, VramSnapshot | None],
    traces: dict[str, TraceReadback],
    checks: list[Check],
    preflight: list[Check],
) -> dict:
    """The results-file document. Only measured values go in; unknowns stay None."""
    planner_calls = [c for c in calls if c.alias == "planner"]
    counts = [upstream_requests(c) for c in planner_calls]
    all_checks = preflight + checks
    return {
        "suite": "phase0-smoke",
        "run_id": run_id,
        "started_at": started_at,
        "finished_at": finished_at,
        "mode": "local-only" if local_only else "full",
        "prompt_version": PROMPT_VERSION,
        "git": git,
        "models": models,
        "openrouter_requests": None if None in counts else sum(counts),  # type: ignore[arg-type]
        "calls": [
            {
                "alias": c.alias,
                "http_status": c.http_status,
                "routed_model": c.routed_model,
                "prompt_tokens": c.prompt_tokens,
                "completion_tokens": c.completion_tokens,
                "langfuse_output_tokens": traces[c.alias].output_tokens,
                "langfuse_output_reasoning_tokens": traces[c.alias].output_reasoning_tokens,
                "client_latency_s": c.client_latency_s,
                "langfuse_latency_s": traces[c.alias].latency_s,
                "streamed": c.streamed,
                "time_to_first_token_s": time_to_first_token(c, traces[c.alias]),
                "attempted_retries": c.attempted_retries,
                "attempted_fallbacks": c.attempted_fallbacks,
                "vram": asdict(v) if (v := vram.get(c.alias)) else None,
                "langfuse": {
                    "trace_id": c.trace_id,
                    "generation_id": traces[c.alias].generation_id,
                    "vram_observation_id": traces[c.alias].vram_observation_id,
                    "environment": traces[c.alias].environment,
                },
            }
            for c in calls
        ],
        "checks": [asdict(c) for c in all_checks],
        "passed": bool(all_checks) and all(c.passed for c in all_checks),
    }


def otlp_vram_span(
    trace_id: str, parent_span_id: str, vram_md: dict[str, str | int], at_ns: int
) -> dict:
    """OTLP/HTTP JSON body: one child span whose langfuse.observation.metadata.* attributes
    Langfuse stores as the observation's metadata."""

    def attr(key: str, value: str | int) -> dict:
        kind = "intValue" if isinstance(value, int) else "stringValue"
        return {"key": key, "value": {kind: str(value)}}

    attrs = [attr("langfuse.observation.type", "span"), attr("langfuse.environment", "dev")]
    attrs += [attr(f"langfuse.observation.metadata.{k}", v) for k, v in vram_md.items()]
    span = {
        "traceId": trace_id,
        "spanId": secrets.token_hex(8),
        "parentSpanId": parent_span_id,
        "name": "vram_after_call",
        "kind": 1,  # INTERNAL
        "startTimeUnixNano": str(at_ns),
        "endTimeUnixNano": str(at_ns + 1_000_000),
        "attributes": attrs,
    }
    resource = {"attributes": [attr("service.name", "warden-smoke")]}
    return {
        "resourceSpans": [
            {
                "resource": resource,
                "scopeSpans": [{"scope": {"name": "warden.smoke"}, "spans": [span]}],
            }
        ]
    }


def render_table(results: dict) -> str:
    lines = [f"{'CALL':<9}{'CHECK':<26}{'RESULT':<8}DETAIL"]
    lines += [
        f"{c['call']:<9}{c['name']:<26}{'PASS' if c['passed'] else 'FAIL':<8}{c['detail']}"
        for c in results["checks"]
    ]
    verdict = "PASS" if results["passed"] else "FAIL"
    lines.append(
        f"\nSmoke {verdict} ({results['mode']}): OpenRouter requests used: "
        f"{results['openrouter_requests']}"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------
# I/O
# ---------------------------------------------------------------------------------------------


def read_env(keys: tuple[str, ...]) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip("'\"")
    missing = [k for k in keys if not values.get(k)]
    if missing:
        raise SystemExit(f"missing or empty in .env: {', '.join(missing)}")
    return {k: values[k] for k in keys}


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def git_state() -> dict:
    head = doctor.run(["git", "rev-parse", "HEAD"], timeout=10)
    dirty = doctor.run(["git", "status", "--porcelain"], timeout=10).stdout.strip() != ""
    commit = head.stdout.strip() if head.returncode == 0 else "uncommitted"
    return {"commit": commit, "dirty": dirty}


def ollama_facts(model: str) -> dict:
    show = httpx.post(f"{OLLAMA_URL}/api/show", json={"model": model}, timeout=10).json()
    info = show.get("model_info", {})
    native = next((v for k, v in info.items() if k.endswith("context_length")), None)
    details = show.get("details", {})
    return {
        "ollama_model": model,
        "quantization": details.get("quantization_level"),
        "parameter_size": details.get("parameter_size"),
        "format": details.get("format"),
        "native_context_length": native,
    }


def measure_vram(with_ollama: bool) -> VramSnapshot:
    measured_at = utc_now()
    smi = doctor.run(
        [
            "nvidia-smi",
            "--query-gpu=name,memory.used,memory.total",
            "--format=csv,noheader,nounits",
        ],
        timeout=15,
    )
    name, used, total = parse_nvidia_smi(smi.stdout)
    snap = VramSnapshot(measured_at, "nvidia-smi (host)", name, used, total)
    if with_ollama:
        entry = find_ollama_model(
            httpx.get(f"{OLLAMA_URL}/api/ps", timeout=10).json(), READER_OLLAMA_MODEL
        )
        if entry:
            snap.source = "nvidia-smi (host) + ollama /api/ps"
            snap.ollama_model = entry["name"]
            snap.ollama_size_mib = round(entry["size"] / MIB)
            snap.ollama_size_vram_mib = round(entry["size_vram"] / MIB)
            snap.ollama_context_length = entry.get("context_length")
    return snap


def call_model(litellm: httpx.Client, alias: str, run_id: str) -> CallResult:
    trace_id = secrets.token_hex(16)  # becomes the OTel trace id (LiteLLM langfuse_otel)
    body = {
        "model": alias,
        "messages": [{"role": "user", "content": PROMPT}],
        "num_retries": 0,  # the router's retry would be a 2nd OpenRouter request
        "disable_fallbacks": True,  # and so would planner -> planner-fallback
        "metadata": {
            "trace_id": trace_id,
            "session_id": f"phase0-smoke-{run_id}",
            "trace_name": f"phase0-smoke-{alias}",
            "tags": ["phase0-smoke", PROMPT_VERSION],
        },
    }
    t0 = time.monotonic()
    try:
        r = litellm.post("/v1/chat/completions", json=body)
    except httpx.HTTPError as e:
        return CallResult(
            alias,
            trace_id,
            0,
            "",
            "",
            None,
            None,
            None,
            None,
            round(time.monotonic() - t0, 3),
            False,
            type(e).__name__,
        )
    latency = round(time.monotonic() - t0, 3)

    def header_int(name: str) -> int | None:
        value = r.headers.get(name)
        return int(value) if value is not None and value.isdigit() else None

    ok = r.status_code == 200
    data = r.json() if ok else {}
    usage = data.get("usage") or {}
    content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    return CallResult(
        alias=alias,
        trace_id=trace_id,
        http_status=r.status_code,
        routed_model=r.headers.get("x-litellm-model-name", ""),
        model_group=r.headers.get("x-litellm-model-group", ""),
        attempted_retries=header_int("x-litellm-attempted-retries"),
        attempted_fallbacks=header_int("x-litellm-attempted-fallbacks"),
        prompt_tokens=usage.get("prompt_tokens"),
        completion_tokens=usage.get("completion_tokens"),
        client_latency_s=latency,
        answer_nonempty=bool(content.strip()),
        error="" if ok else r.text[:200],
    )


def poll(fetch: Callable[[], dict | None]) -> dict | None:
    deadline = time.monotonic() + LANGFUSE_TIMEOUT_S
    while time.monotonic() < deadline:
        found = fetch()
        if found is not None:
            return found
        time.sleep(POLL_S)
    return None


def find_observation(langfuse: httpx.Client, trace_id: str, name: str) -> dict | None:
    r = langfuse.get(
        "/api/public/v2/observations", params={"traceId": trace_id, "fields": OBS_FIELDS}
    )
    r.raise_for_status()
    return next((o for o in r.json()["data"] if o.get("name") == name), None)


def trace_readback(
    langfuse: httpx.Client, call: CallResult, vram: VramSnapshot | None, include_ollama: bool
) -> TraceReadback:
    out = TraceReadback()
    gen = poll(lambda: find_observation(langfuse, call.trace_id, "litellm_request"))
    if gen is None:
        return out
    md = gen.get("metadata") or {}
    usage = gen.get("usageDetails") or {}
    out.generation_id = gen.get("id")
    out.model_name = md.get("attributes.llm.model_name")
    out.input_tokens = usage.get("input")
    out.output_tokens = usage.get("output")
    out.output_reasoning_tokens = usage.get("output_reasoning_tokens")
    out.latency_s = gen.get("latency")
    out.time_to_first_token_s = gen.get("timeToFirstToken")
    out.environment = gen.get("environment")
    if vram is None or out.generation_id is None:
        return out
    at_ns = int(datetime.fromisoformat(vram.measured_at.replace("Z", "+00:00")).timestamp() * 1e9)
    body = otlp_vram_span(call.trace_id, out.generation_id, vram.metadata(include_ollama), at_ns)
    langfuse.post("/api/public/otel/v1/traces", json=body).raise_for_status()
    span = poll(lambda: find_observation(langfuse, call.trace_id, "vram_after_call"))
    if span is not None:
        out.vram_observation_id = span.get("id")
        out.vram_metadata = span.get("metadata") or {}
    return out


def preflight() -> list[Check]:
    """doctor's checks plus Ollama. Any failure stops the run before a model call."""
    checks: list[Check] = []
    if missing := doctor.docker_missing():
        return [Check("stack", "docker_cli", False, missing)]
    if not doctor.docker_engine_ok():
        return [Check("stack", "docker_engine", False, "docker info failed: start Docker Desktop")]
    rows, notes = doctor.diagnose()
    bad = [r for r in rows if r.verdict is not doctor.Verdict.OK]
    detail = "; ".join(f"{r.service.name}: {r.verdict}" for r in bad)
    checks.append(Check("stack", "doctor_all_ok", not bad, detail or f"{len(rows)} services OK"))
    if bad:
        print(doctor.render(rows, notes))
    try:
        version = httpx.get(f"{OLLAMA_URL}/api/version", timeout=5).json().get("version")
        checks.append(Check("stack", "ollama_answers", True, f"Ollama {version}"))
    except httpx.HTTPError as e:
        checks.append(Check("stack", "ollama_answers", False, f"{type(e).__name__}: start Ollama"))
    return checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--local-only", action="store_true", help="skip the planner: 0 OpenRouter requests"
    )
    parser.add_argument(
        "--results-dir",
        type=Path,
        default=RESULTS_DIR,
        help="where to write the results JSON (default: evals/results)",
    )
    args = parser.parse_args(argv)

    started_at = utc_now()
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    pre = preflight()
    if not all(c.passed for c in pre):
        for c in pre:
            print(f"{c.name}: {'PASS' if c.passed else 'FAIL'}  {c.detail}")
        print("\nSmoke FAIL: fix the stack first (no model was called, nothing written).")
        return 1

    env = read_env(("LITELLM_MASTER_KEY", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"))
    aliases = ["reader"] if args.local_only else ["reader", "planner"]
    calls: list[CallResult] = []
    vram: dict[str, VramSnapshot | None] = {}
    auth_header = {"Authorization": f"Bearer {env['LITELLM_MASTER_KEY']}"}
    with httpx.Client(base_url=LITELLM_URL, timeout=180, headers=auth_header) as llm:
        for alias in aliases:
            call = call_model(llm, alias, run_id)
            calls.append(call)
            vram[alias] = measure_vram(with_ollama=alias == "reader") if call.http_status else None

    traces: dict[str, TraceReadback] = {}
    checks: list[Check] = []
    lf_auth = (env["LANGFUSE_PUBLIC_KEY"], env["LANGFUSE_SECRET_KEY"])
    with httpx.Client(base_url=LANGFUSE_URL, timeout=15, auth=lf_auth) as lf:
        for call in calls:
            is_reader = call.alias == "reader"
            traces[call.alias] = trace_readback(lf, call, vram[call.alias], is_reader)
            checks += evaluate_call(
                call, call.alias, vram[call.alias], traces[call.alias], expect_ollama=is_reader
            )

    reader_route = next((c.routed_model for c in calls if c.alias == "reader"), "")
    models: dict = {
        "reader": {
            "alias": "reader",
            "litellm_model": reader_route,
            **ollama_facts(READER_OLLAMA_MODEL),
        }
    }
    for c in calls:
        if c.alias == "planner":
            models["planner"] = {"alias": "planner", "litellm_model": c.routed_model}
    results = build_results(
        run_id=run_id,
        started_at=started_at,
        finished_at=utc_now(),
        local_only=args.local_only,
        git=git_state(),
        models=models,
        calls=calls,
        vram=vram,
        traces=traces,
        checks=checks,
        preflight=pre,
    )
    args.results_dir.mkdir(parents=True, exist_ok=True)
    path = args.results_dir / f"phase0-smoke-{run_id}.json"
    path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(render_table(results))
    print(f"Results: {path}")
    return 0 if results["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
