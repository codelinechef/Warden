"""LiteLLM gateway: planner on OpenRouter and the planner -> planner-fallback route.

These spend real OpenRouter free-tier requests (50/day), so they carry their own marker
and run only on purpose. Budget: 2 requests per run (+1 per retry if OpenRouter errors).
Model IDs from .env are compared as booleans so they are never printed.
"""

from collections.abc import Callable

import httpx
import pytest

pytestmark = [pytest.mark.openrouter, pytest.mark.services("litellm")]

ONE_LINE_PROMPT = [{"role": "user", "content": "Reply with exactly one word: ok"}]


def test_planner_answers(litellm: httpx.Client, env_value: Callable[[str], str]) -> None:
    planner_id = env_value("PLANNER_MODEL")

    r = litellm.post("/v1/chat/completions", json={"model": "planner", "messages": ONE_LINE_PROMPT})

    assert r.status_code == 200, f"planner call failed with HTTP {r.status_code}"
    assert r.headers["x-litellm-model-group"] == "planner"
    served_by_planner = planner_id in r.headers["x-litellm-model-name"]
    assert served_by_planner, "response did not come from PLANNER_MODEL"
    assert r.json()["choices"][0]["message"]["content"], "planner returned empty content"


def test_planner_falls_back_to_planner_fallback(
    litellm: httpx.Client, env_value: Callable[[str], str]
) -> None:
    fallback_id = env_value("PLANNER_FALLBACK_MODEL")

    # The mock makes `planner` fail WITHOUT calling OpenRouter; only the fallback is a real call.
    r = litellm.post(
        "/v1/chat/completions",
        json={"model": "planner", "messages": ONE_LINE_PROMPT, "mock_testing_fallbacks": True},
    )

    assert r.status_code == 200, f"fallback call failed with HTTP {r.status_code}"
    assert r.headers["x-litellm-model-group"] == "planner-fallback"
    assert int(r.headers["x-litellm-attempted-fallbacks"]) >= 1
    served_by_fallback = fallback_id in r.headers["x-litellm-model-name"]
    assert served_by_fallback, "response did not come from PLANNER_FALLBACK_MODEL"
