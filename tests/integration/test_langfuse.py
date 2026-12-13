"""Langfuse v4 is up and LiteLLM calls are traced into it. Local only, no OpenRouter calls."""

import time
import uuid

import httpx
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.services("langfuse-web", "litellm")]

LANGFUSE_VERSION = "4.97.0"  # must match the image tag in docker-compose.yml
READER_OLLAMA_MODEL = "qwen3:8b"  # must match config/litellm.yaml
INGESTION_TIMEOUT_S = 120  # ingestion is asynchronous (queue -> worker -> ClickHouse)
POLL_INTERVAL_S = 2
# Langfuse v4 public API: OTel data lives in the observations-first v2 API; field groups
# beyond core/basic must be requested explicitly.
OBSERVATION_FIELDS = "core,basic,model,usage,metrics,metadata"


def test_langfuse_web_is_healthy(langfuse_url: str) -> None:
    r = httpx.get(f"{langfuse_url}/api/public/health", timeout=10)

    assert r.status_code == 200
    assert r.json() == {"status": "OK", "version": LANGFUSE_VERSION}


def find_generation(langfuse: httpx.Client, session_id: str) -> dict | None:
    """Return the GENERATION observation for this session, or None if not ingested yet."""
    r = langfuse.get(
        "/api/public/v2/observations",
        params={"sessionId": session_id, "fields": OBSERVATION_FIELDS},
    )
    r.raise_for_status()  # a 401/500 is a real failure, not "not yet"
    generations = [o for o in r.json()["data"] if o["type"] == "GENERATION"]
    return generations[0] if generations else None


def wait_for_generation(langfuse: httpx.Client, session_id: str) -> dict:
    deadline = time.monotonic() + INGESTION_TIMEOUT_S
    while time.monotonic() < deadline:
        generation = find_generation(langfuse, session_id)
        if generation is not None:
            return generation
        time.sleep(POLL_INTERVAL_S)
    pytest.fail(f"no trace in Langfuse after {INGESTION_TIMEOUT_S}s for session {session_id}")


def test_reader_call_is_traced_with_model_usage_and_latency(
    litellm: httpx.Client, langfuse: httpx.Client
) -> None:
    # A unique session id lets us find exactly this call among all traces.
    session_id = f"warden-test-{uuid.uuid4()}"
    r = litellm.post(
        "/v1/chat/completions",
        json={
            "model": "reader",
            "messages": [{"role": "user", "content": "Reply with exactly one word: hello"}],
            "metadata": {"session_id": session_id},
        },
    )
    assert r.status_code == 200, r.text
    usage = r.json()["usage"]

    generation = wait_for_generation(langfuse, session_id)

    # Model: the real Ollama model (the alias "reader" is in llm.response.model).
    assert generation["metadata"]["attributes.llm.model_name"] == READER_OLLAMA_MODEL
    # Token usage matches what LiteLLM returned to the caller.
    assert generation["usageDetails"]["input"] == usage["prompt_tokens"]
    assert generation["usageDetails"]["output"] == usage["completion_tokens"]
    assert generation["usageDetails"]["input"] > 0
    assert generation["usageDetails"]["output"] > 0
    # Latency in seconds, measured from the span's start and end.
    assert generation["latency"] > 0
