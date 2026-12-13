"""Each litellm_request trace records the model that answered (config/warden_trace_fields.py).

Also the upgrade guard for that plugin: it wraps a LiteLLM internal, so if a LiteLLM upgrade
changes it, these tests fail.

Cost: the reader test is free. The two openrouter tests spend exactly 1 request each:
- fallback: mock_testing_fallbacks makes the primary `planner` deployment raise BEFORE any
  provider call, so only `planner-fallback` reaches OpenRouter;
- planner: num_retries 0 and disable_fallbacks, so a provider error costs 1 request, not 3.
Model IDs from .env are compared as booleans so they are never printed (same as
test_litellm_openrouter.py).
"""

import secrets
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest

pytestmark = pytest.mark.services("litellm", "langfuse-web")

PROMPT = [{"role": "user", "content": "Reply with exactly one word: ok"}]
FIELDS = "core,basic,metadata"


def call(litellm: httpx.Client, alias: str, **extra: Any) -> tuple[httpx.Response, str]:
    trace_id = secrets.token_hex(16)
    body = {
        "model": alias,
        "messages": PROMPT,
        "num_retries": 0,
        "metadata": {"trace_id": trace_id, "trace_name": f"test-trace-fields-{alias}"},
        **extra,
    }
    return litellm.post("/v1/chat/completions", json=body), trace_id


def generation_metadata(langfuse: httpx.Client, trace_id: str) -> dict[str, Any]:
    """Metadata of the call's litellm_request once Langfuse has ingested it (async, batched)."""
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        r = langfuse.get(
            "/api/public/v2/observations", params={"traceId": trace_id, "fields": FIELDS}
        )
        r.raise_for_status()
        gen = next((o for o in r.json()["data"] if o.get("name") == "litellm_request"), None)
        if gen and "model_alias" in (gen.get("metadata") or {}):
            return gen["metadata"]
        time.sleep(2)
    pytest.fail(f"litellm_request with trace fields not found in Langfuse for trace {trace_id}")


@pytest.mark.integration
def test_reader_trace_records_alias_model_provider_and_vram(
    litellm: httpx.Client, langfuse: httpx.Client
) -> None:
    r, trace_id = call(litellm, "reader")
    assert r.status_code == 200, f"reader call failed with HTTP {r.status_code}"

    md = generation_metadata(langfuse, trace_id)
    assert md["model_alias"] == "reader"
    assert md["model_resolved"] == "qwen3:8b"
    assert md["provider"] == "ollama"
    assert md["fallback_used"] is False
    assert md["first_tried_alias"] == "reader"
    assert md["vram_used_bytes"] > 0, "reader trace has no VRAM figure"
    tags = md["attributes.langfuse.trace.tags"]
    assert {"alias:reader", "resolved:qwen3:8b", "provider:ollama", "fallback:false"} <= set(tags)


@pytest.mark.openrouter
def test_fallback_trace_names_the_fallback_model(
    litellm: httpx.Client, langfuse: httpx.Client, env_value: Callable[[str], str]
) -> None:
    planner_id, fallback_id = env_value("PLANNER_MODEL"), env_value("PLANNER_FALLBACK_MODEL")

    r, trace_id = call(litellm, "planner", mock_testing_fallbacks=True)
    assert r.status_code == 200, f"fallback call failed with HTTP {r.status_code}"
    assert r.headers["x-litellm-attempted-fallbacks"] == "1"

    md = generation_metadata(langfuse, trace_id)
    assert md["fallback_used"] is True
    assert md["model_alias"] == "planner-fallback"
    assert md["first_tried_alias"] == "planner"
    assert md["provider"] == "openrouter"
    resolved_is_fallback = md["model_resolved"] == fallback_id
    assert resolved_is_fallback, "model_resolved is not PLANNER_FALLBACK_MODEL"
    first_is_planner = md["first_tried_model"] == planner_id
    assert first_is_planner, "first_tried_model is not PLANNER_MODEL"
    tags = set(md["attributes.langfuse.trace.tags"])
    assert {"alias:planner-fallback", "fallback:true", f"resolved:{fallback_id}"} <= tags


@pytest.mark.openrouter
def test_planner_trace_names_the_planner_model(
    litellm: httpx.Client, langfuse: httpx.Client, env_value: Callable[[str], str]
) -> None:
    planner_id = env_value("PLANNER_MODEL")

    r, trace_id = call(litellm, "planner", disable_fallbacks=True)
    assert r.status_code == 200, f"planner call failed with HTTP {r.status_code}"

    md = generation_metadata(langfuse, trace_id)
    assert md["model_alias"] == "planner"
    assert md["fallback_used"] is False
    resolved_is_planner = md["model_resolved"] == planner_id
    assert resolved_is_planner, "model_resolved is not PLANNER_MODEL"
    assert {"alias:planner", "fallback:false", "provider:openrouter"} <= set(
        md["attributes.langfuse.trace.tags"]
    )
