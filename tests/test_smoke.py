"""Unit tests for scripts/smoke.py's pure parts: parsers, check evaluation, results builder."""

from dataclasses import replace

import pytest
from smoke import (
    PROMPT_VERSION,
    CallResult,
    Check,
    TraceReadback,
    VramSnapshot,
    build_results,
    evaluate_call,
    find_ollama_model,
    otlp_vram_span,
    parse_nvidia_smi,
    strip_provider,
    time_to_first_token,
    upstream_requests,
)

# Shaped like real values from this laptop (smoke run on 2026-12-11).
READER_CALL = CallResult(
    alias="reader",
    trace_id="56542f66a37f452cf0b0c373f9f0a90b",
    http_status=200,
    routed_model="ollama_chat/qwen3:8b",
    model_group="reader",
    attempted_retries=0,
    attempted_fallbacks=0,
    prompt_tokens=23,
    completion_tokens=2,
    client_latency_s=0.31,
    answer_nonempty=True,
)
READER_VRAM = VramSnapshot(
    measured_at="2026-12-11T18:28:05.123Z",
    source="nvidia-smi (host) + ollama /api/ps",
    gpu_name="NVIDIA GeForce RTX 5060 Laptop GPU",
    vram_used_mib=6198,
    vram_total_mib=8151,
    ollama_model="qwen3:8b",
    ollama_size_mib=5908,
    ollama_size_vram_mib=5908,
    ollama_context_length=8192,
)
READER_TRACE = TraceReadback(
    generation_id="32435e4308ab220a",
    model_name="qwen3:8b",
    input_tokens=23,
    output_tokens=2,
    latency_s=0.258,
    time_to_first_token_s=0.258,
    environment="dev",
    vram_observation_id="aa11bb22cc33dd44",
    vram_metadata=READER_VRAM.metadata(include_ollama=True),
)
PLANNER_CALL = replace(
    READER_CALL,
    alias="planner",
    routed_model="some-lab/some-model:free",
    model_group="planner",
)


def names_failed(checks: list[Check]) -> set[str]:
    return {c.name for c in checks if not c.passed}


# --- parsers -------------------------------------------------------------------------------


def test_parse_nvidia_smi() -> None:
    out = "NVIDIA GeForce RTX 5060 Laptop GPU, 6222, 8151\n"
    assert parse_nvidia_smi(out) == ("NVIDIA GeForce RTX 5060 Laptop GPU", 6222, 8151)


def test_parse_nvidia_smi_uses_first_gpu_and_names_with_commas() -> None:
    out = "Odd, Name GPU, 10, 20\nSecond GPU, 1, 2\n"
    assert parse_nvidia_smi(out) == ("Odd, Name GPU", 10, 20)


def test_find_ollama_model() -> None:
    ps = {"models": [{"name": "qwen3:8b", "size": 6194766806, "size_vram": 6194766806}]}
    assert find_ollama_model(ps, "qwen3:8b")["size_vram"] == 6194766806
    assert find_ollama_model(ps, "llama3:8b") is None
    assert find_ollama_model({"models": []}, "qwen3:8b") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ollama_chat/qwen3:8b", "qwen3:8b"),
        ("openrouter/some-lab/m:free", "some-lab/m:free"),
        ("some-lab/m:free", "some-lab/m:free"),
    ],
)
def test_strip_provider(raw: str, expected: str) -> None:
    assert strip_provider(raw) == expected


def test_upstream_requests_counts_retries_and_fallbacks() -> None:
    assert upstream_requests(READER_CALL) == 1
    assert upstream_requests(replace(READER_CALL, attempted_retries=1)) == 2
    assert upstream_requests(replace(READER_CALL, attempted_fallbacks=1)) == 2
    assert upstream_requests(replace(READER_CALL, attempted_retries=None)) is None


# --- check evaluation ----------------------------------------------------------------------


def test_reader_all_checks_pass() -> None:
    checks = evaluate_call(READER_CALL, "reader", READER_VRAM, READER_TRACE, expect_ollama=True)
    assert names_failed(checks) == set()
    assert "reader_fully_on_gpu" in {c.name for c in checks}


def test_planner_has_no_ollama_check_and_passes_without_ollama_metadata() -> None:
    vram = replace(READER_VRAM, ollama_size_vram_mib=None, ollama_size_mib=None)
    trace = replace(
        READER_TRACE, model_name="some-lab/some-model:free", vram_metadata=vram.metadata(False)
    )
    checks = evaluate_call(PLANNER_CALL, "planner", vram, trace, expect_ollama=False)
    assert names_failed(checks) == set()
    assert "reader_fully_on_gpu" not in {c.name for c in checks}


def test_trace_not_found_fails_every_langfuse_check() -> None:
    checks = evaluate_call(READER_CALL, "reader", READER_VRAM, TraceReadback(), True)
    assert names_failed(checks) == {
        "langfuse_trace_found",
        "langfuse_model",
        "langfuse_tokens",
        "langfuse_latency",
        "langfuse_vram_metadata",
    }


def test_retry_or_fallback_fails_single_upstream_request() -> None:
    call = replace(READER_CALL, attempted_retries=1)
    checks = evaluate_call(call, "reader", READER_VRAM, READER_TRACE, True)
    assert names_failed(checks) == {"single_upstream_request"}


def test_token_mismatch_between_litellm_and_langfuse_fails() -> None:
    trace = replace(READER_TRACE, output_tokens=3)
    assert names_failed(evaluate_call(READER_CALL, "reader", READER_VRAM, trace, True)) == {
        "langfuse_tokens"
    }


def test_reasoning_tokens_count_towards_completion_tokens() -> None:
    # Real planner run: LiteLLM completion_tokens=39; Langfuse output=3 + reasoning=36.
    call = replace(PLANNER_CALL, prompt_tokens=23, completion_tokens=39)
    trace = replace(
        READER_TRACE,
        model_name="some-lab/some-model:free",
        output_tokens=3,
        output_reasoning_tokens=36,
        vram_metadata=READER_VRAM.metadata(False),
    )
    checks = evaluate_call(call, "planner", READER_VRAM, trace, expect_ollama=False)
    assert names_failed(checks) == set()
    assert names_failed(
        evaluate_call(
            call,
            "planner",
            READER_VRAM,
            replace(trace, output_reasoning_tokens=None),
            expect_ollama=False,
        )
    ) == {"langfuse_tokens"}


def test_vram_metadata_must_match_what_was_measured() -> None:
    trace = replace(READER_TRACE, vram_metadata={**READER_TRACE.vram_metadata, "vram_used_mib": 1})
    assert names_failed(evaluate_call(READER_CALL, "reader", READER_VRAM, trace, True)) == {
        "langfuse_vram_metadata"
    }


def test_model_partly_on_cpu_fails_fully_on_gpu() -> None:
    vram = replace(READER_VRAM, ollama_size_vram_mib=4000)
    trace = replace(READER_TRACE, vram_metadata=vram.metadata(True))
    assert names_failed(evaluate_call(READER_CALL, "reader", vram, trace, True)) == {
        "reader_fully_on_gpu"
    }


def test_failed_http_call_fails_and_reports_status() -> None:
    call = replace(READER_CALL, http_status=500, error="boom", answer_nonempty=False)
    checks = evaluate_call(call, "reader", READER_VRAM, READER_TRACE, True)
    assert {"http_200", "answer_nonempty"} <= names_failed(checks)
    assert next(c for c in checks if c.name == "http_200").detail == "HTTP 500 boom"


def test_missing_vram_fails_vram_checks() -> None:
    trace = replace(READER_TRACE, vram_metadata={})
    failed = names_failed(evaluate_call(READER_CALL, "reader", None, trace, True))
    assert {"vram_measured", "langfuse_vram_metadata", "reader_fully_on_gpu"} <= failed


# --- results file --------------------------------------------------------------------------


def results_for(calls: list[CallResult], checks: list[Check], local_only: bool) -> dict:
    return build_results(
        run_id="20261211T182804Z",
        started_at="2026-12-11T18:28:04.000Z",
        finished_at="2026-12-11T18:28:09.000Z",
        local_only=local_only,
        git={"commit": "uncommitted", "dirty": True},
        models={"reader": {"alias": "reader", "quantization": "Q4_K_M"}},
        calls=calls,
        vram={c.alias: READER_VRAM for c in calls},
        traces={c.alias: READER_TRACE for c in calls},
        checks=checks,
        preflight=[Check("stack", "doctor_all_ok", True, "11 services OK")],
    )


def test_results_local_only_records_everything_and_zero_openrouter_requests() -> None:
    res = results_for([READER_CALL], [Check("reader", "http_200", True, "")], local_only=True)
    assert res["mode"] == "local-only"
    assert res["prompt_version"] == PROMPT_VERSION
    assert res["git"] == {"commit": "uncommitted", "dirty": True}
    assert res["openrouter_requests"] == 0
    assert res["passed"] is True
    call = res["calls"][0]
    assert call["prompt_tokens"] == 23 and call["completion_tokens"] == 2
    assert call["langfuse"]["trace_id"] == READER_CALL.trace_id
    assert call["vram"]["ollama_size_vram_mib"] == 5908
    # Not streamed: Langfuse's TTFT (0.258) equals total latency, so it is recorded as null.
    assert call["streamed"] is False
    assert call["time_to_first_token_s"] is None


def test_results_full_run_counts_one_openrouter_request() -> None:
    res = results_for([READER_CALL, PLANNER_CALL], [], local_only=False)
    assert res["mode"] == "full"
    assert res["openrouter_requests"] == 1


def test_results_unknown_planner_request_count_is_none_not_guessed() -> None:
    planner = replace(PLANNER_CALL, attempted_retries=None)
    assert results_for([READER_CALL, planner], [], False)["openrouter_requests"] is None


def test_results_fail_if_any_check_fails() -> None:
    checks = [Check("reader", "http_200", True, ""), Check("reader", "langfuse_tokens", False, "")]
    assert results_for([READER_CALL], checks, True)["passed"] is False


# --- OTLP span for VRAM --------------------------------------------------------------------


def test_otlp_vram_span_is_a_child_of_the_generation_with_metadata_attributes() -> None:
    md = READER_VRAM.metadata(include_ollama=True)
    body = otlp_vram_span(READER_CALL.trace_id, "32435e4308ab220a", md, at_ns=1_000)
    span = body["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    assert span["traceId"] == READER_CALL.trace_id
    assert span["parentSpanId"] == "32435e4308ab220a"
    assert len(span["spanId"]) == 16
    attrs = {a["key"]: a["value"] for a in span["attributes"]}
    assert attrs["langfuse.observation.metadata.vram_used_mib"] == {"intValue": "6198"}
    assert attrs["langfuse.observation.metadata.source"] == {
        "stringValue": "nvidia-smi (host) + ollama /api/ps"
    }
    assert "langfuse.observation.metadata.ollama_size_vram_mib" in attrs


def test_vram_metadata_omits_ollama_fields_for_the_planner() -> None:
    md = READER_VRAM.metadata(include_ollama=False)
    assert set(md) == {"vram_used_mib", "vram_total_mib", "gpu_name", "source", "measured_at"}


def test_time_to_first_token_only_for_streamed_calls() -> None:
    assert time_to_first_token(READER_CALL, READER_TRACE) is None
    streamed = replace(READER_CALL, streamed=True)
    assert time_to_first_token(streamed, READER_TRACE) == 0.258
