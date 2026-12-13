"""LiteLLM gateway: auth and the local reader (Qwen on host Ollama). No OpenRouter calls."""

import httpx
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.services("litellm")]

READER_MODEL = "ollama_chat/qwen3:8b"  # must match config/litellm.yaml
ONE_LINE_PROMPT = [{"role": "user", "content": "Reply with exactly one word: hello"}]


@pytest.mark.parametrize("auth_header", [None, "Bearer sk-wrong-key"])
def test_missing_or_wrong_key_is_rejected(auth_header: str | None, litellm_url: str) -> None:
    headers = {"Authorization": auth_header} if auth_header else {}
    r = httpx.post(
        f"{litellm_url}/v1/chat/completions",
        json={"model": "reader", "messages": ONE_LINE_PROMPT},
        headers=headers,
        timeout=30,
    )
    assert r.status_code == 401


def test_reader_answers_on_local_qwen_without_thinking(litellm: httpx.Client) -> None:
    r = litellm.post("/v1/chat/completions", json={"model": "reader", "messages": ONE_LINE_PROMPT})

    assert r.status_code == 200, r.text
    # The body's `model` is the alias; the deployment that actually answered is in the headers.
    assert r.headers["x-litellm-model-group"] == "reader"
    assert r.headers["x-litellm-model-name"] == READER_MODEL
    assert r.headers["x-litellm-attempted-fallbacks"] == "0"

    message = r.json()["choices"][0]["message"]
    content = message["content"] or ""
    assert content.strip(), "reader returned empty content"
    assert "<think>" not in content
    assert not message.get("reasoning_content"), "thinking mode is on (reasoning_content present)"


def test_reader_has_no_fallback_and_fails_closed(litellm: httpx.Client) -> None:
    # Simulate the reader's provider failing. With no fallback configured the call must
    # error out; it must never be answered by a cloud model.
    r = litellm.post(
        "/v1/chat/completions",
        json={"model": "reader", "messages": ONE_LINE_PROMPT, "mock_testing_fallbacks": True},
    )

    assert r.status_code >= 500
    assert "no fallback model group was found" in r.text
    assert "openrouter" not in r.text.lower()
    assert r.headers.get("x-litellm-model-group") != "planner-fallback"
