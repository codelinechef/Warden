"""Show the model-identity fields on the latest reader, planner and fallback traces in Langfuse.

Reads the Langfuse project keys and PLANNER_MODEL / PLANNER_FALLBACK_MODEL from .env and
never prints the keys. Read-only: makes no model calls. Exit 0 only if all three cases pass.

    uv run python scripts/check_trace_fields.py
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any

import httpx
from smoke import LANGFUSE_URL, read_env

FIELDS = (
    "model_alias",
    "model_resolved",
    "provider",
    "fallback_used",
    "call_failed",
    "first_tried_alias",
    "first_tried_model",
    "vram_used_bytes",
)


def recent_generations(client: httpx.Client, pages: int = 5) -> list[dict[str, Any]]:
    """litellm_request observations, newest first, that carry the plugin's fields."""
    out: list[dict[str, Any]] = []
    cursor = None
    for _ in range(pages):
        params = {"name": "litellm_request", "limit": 100, "fields": "core,basic,metadata"}
        if cursor:
            params["cursor"] = cursor
        r = client.get("/api/public/v2/observations", params=params)
        r.raise_for_status()
        body = r.json()
        out += [o for o in body["data"] if "model_alias" in (o.get("metadata") or {})]
        cursor = (body.get("meta") or {}).get("cursor")
        if not cursor:
            break
    return sorted(out, key=lambda o: o.get("startTime") or "", reverse=True)


def cases(env: dict[str, str]) -> list[tuple[str, Callable[[dict], bool], Callable[[dict], str]]]:
    planner, fallback = env["PLANNER_MODEL"], env["PLANNER_FALLBACK_MODEL"]
    return [
        (
            "1a reader",
            lambda m: m.get("model_alias") == "reader" and not m.get("call_failed"),
            lambda m: (
                "PASS"
                if m.get("provider") == "ollama"
                and m.get("fallback_used") is False
                and (m.get("vram_used_bytes") or 0) > 0
                else "FAIL: expected provider ollama, no fallback, vram_used_bytes > 0"
            ),
        ),
        (
            "1b planner",
            lambda m: m.get("model_alias") == "planner" and m.get("fallback_used") is False,
            lambda m: (
                "PASS"
                if m.get("model_resolved") == planner and m.get("provider") == "openrouter"
                else "FAIL: model_resolved != PLANNER_MODEL or provider != openrouter"
            ),
        ),
        (
            "1c fallback",
            lambda m: m.get("fallback_used") is True,
            lambda m: (
                "PASS"
                if m.get("first_tried_alias") == "planner"
                and m.get("model_resolved") == fallback
                and m.get("first_tried_model") == planner
                else "FAIL: want first_tried_alias planner, model_resolved PLANNER_FALLBACK_MODEL"
            ),
        ),
    ]


def main() -> int:
    env = read_env(
        ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "PLANNER_MODEL", "PLANNER_FALLBACK_MODEL")
    )
    auth = (env["LANGFUSE_PUBLIC_KEY"], env["LANGFUSE_SECRET_KEY"])
    with httpx.Client(base_url=LANGFUSE_URL, auth=auth, timeout=30) as client:
        gens = recent_generations(client)
    ok = True
    for label, matches, verdict in cases(env):
        gen = next((g for g in gens if matches(g["metadata"])), None)
        if gen is None:
            print(f"{label}: NOT FOUND (run the test that creates it)")
            ok = False
            continue
        md = gen["metadata"]
        result = verdict(md)
        ok &= result == "PASS"
        print(f"{label}: {result}")
        print(
            f"    trace {gen.get('traceId')}  observation {gen.get('id')}  {gen.get('startTime')}"
        )
        for key in FIELDS:
            print(f"    {key:18} {md.get(key)!r}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
