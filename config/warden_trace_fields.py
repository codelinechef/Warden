"""LiteLLM proxy plugin: record which model ACTUALLY answered on every Langfuse trace.

Loaded by config/litellm.yaml (`callbacks: ["warden_trace_fields.handler", "langfuse_otel"]`)
and mounted at /app/warden_trace_fields.py. Pinned to LiteLLM v1.113.2 (D-006): re-check on
upgrade; tests/integration/test_trace_fields_live.py fails if the hook stops working.

Why: callers ask for an ALIAS (planner, planner-fallback, reader). If the router falls back,
the alias alone hides which provider model produced the answer, so an eval result could be
credited to the wrong model. On the `litellm_request` generation this adds:

  metadata  model_alias, model_resolved, provider, fallback_used, first_tried_alias,
            first_tried_model, served_alias, and for Ollama calls vram_used_bytes
  tags      alias:<alias>, resolved:<model id>, provider:<provider>, fallback:<true|false>

How: LiteLLM's OpenTelemetry logger calls LangfuseOtelLogger.set_langfuse_otel_attributes(span,
kwargs, response_obj) on the generation span. We wrap that one function. The fields come from
the router's own kwargs, never from model output or document text. Tracing is best-effort
(D-011): any error here leaves the trace as it was, and the request is never affected.
"""

from __future__ import annotations

import contextlib
import json
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

PROVIDER_NAMES = {"ollama_chat": "ollama", "ollama": "ollama", "openrouter": "openrouter"}
OLLAMA_PS_TIMEOUT_S = 1.0
METADATA_PREFIX = "langfuse.observation.metadata."
TAGS_ATTRIBUTE = "langfuse.trace.tags"


# ---------------------------------------------------------------------------------------------
# Pure: what to record (unit-tested without LiteLLM installed)
# ---------------------------------------------------------------------------------------------


def _get(mapping: object, key: str) -> Any:
    return mapping.get(key) if isinstance(mapping, Mapping) else None


def trace_fields(
    kwargs: Mapping[str, Any],
    first_model_of: Callable[[str], str | None],
    failed: bool = False,
) -> dict[str, Any]:
    """Fields for one logged call. `first_model_of(alias)` gives an alias's deployment model.

    - requested alias: the `model` in the client's request body (what the caller asked for)
    - served alias: the router's `model_group` for the attempt that answered
    - a fallback happened exactly when the two differ
    - a failed call has no resolved model: LiteLLM logs failures through the same function,
      and then kwargs["model"] is still the alias (seen in v1.113.2), so it must not be
      reported as the model that answered
    """
    litellm_params = _get(kwargs, "litellm_params") or {}
    metadata = _get(litellm_params, "metadata") or {}
    body = _get(_get(litellm_params, "proxy_server_request"), "body")
    served = _get(metadata, "model_group")
    requested = _get(body, "model") or served
    resolved = _get(kwargs, "model")
    raw_provider = _get(kwargs, "custom_llm_provider") or _get(
        litellm_params, "custom_llm_provider"
    )
    provider = PROVIDER_NAMES.get(str(raw_provider), raw_provider)
    fallback_used = bool(requested and served and requested != served)
    if failed or resolved in (requested, served):
        resolved = None
    return {
        "model_alias": served or requested,
        "model_resolved": resolved,
        "call_failed": failed,
        "provider": provider,
        "fallback_used": fallback_used,
        "first_tried_alias": requested,
        "first_tried_model": first_model_of(requested) if fallback_used else resolved,
        "served_alias": served,
    }


def api_base_of(kwargs: Mapping[str, Any]) -> str | None:
    """scheme://host:port of the deployment (LiteLLM keeps api_base in different places)."""
    for source in (
        _get(kwargs, "litellm_params"),
        kwargs,
        _get(kwargs, "standard_logging_object"),
    ):
        if value := _get(source, "api_base"):
            # At logging time LiteLLM has rewritten it to the full endpoint (.../api/chat).
            parts = urlsplit(str(value))
            return f"{parts.scheme}://{parts.netloc}" if parts.netloc else None
    return None


def trace_tags(fields: Mapping[str, Any]) -> list[str]:
    return [
        f"alias:{fields['model_alias']}",
        f"resolved:{fields['model_resolved'] or 'none'}",
        f"provider:{fields['provider']}",
        f"fallback:{str(fields['fallback_used']).lower()}",
    ]


def parse_ollama_vram(ps: Mapping[str, Any], model: str) -> int | None:
    """size_vram (bytes) of `model` from Ollama's /api/ps reply, or None if not loaded."""
    for entry in ps.get("models") or []:
        if model in (entry.get("name"), entry.get("model")):
            return entry.get("size_vram")
    return None


def span_attributes(
    fields: Mapping[str, Any], existing_tags: str | None, vram_used_bytes: int | None
) -> dict[str, Any]:
    """OTel attributes to set: one metadata key each, plus the trace tags merged with any
    the caller or LiteLLM already set (order kept, no duplicates)."""
    attrs: dict[str, Any] = {f"{METADATA_PREFIX}{k}": v for k, v in fields.items() if v is not None}
    if vram_used_bytes is not None:
        attrs[f"{METADATA_PREFIX}vram_used_bytes"] = vram_used_bytes
    try:
        tags = json.loads(existing_tags) if existing_tags else []
    except ValueError:
        tags = []
    attrs[TAGS_ATTRIBUTE] = json.dumps(list(dict.fromkeys([*tags, *trace_tags(fields)])))
    return attrs


# ---------------------------------------------------------------------------------------------
# I/O and the hook (runs only inside the LiteLLM container)
# ---------------------------------------------------------------------------------------------


def ollama_vram_bytes(api_base: str | None, model: str | None) -> int | None:
    if not api_base or not model:
        return None
    try:
        with urllib.request.urlopen(f"{api_base}/api/ps", timeout=OLLAMA_PS_TIMEOUT_S) as r:
            return parse_ollama_vram(json.load(r), model)
    except (OSError, ValueError):
        return None


def _first_model_of(alias: str) -> str | None:
    """The deployment model behind an alias, from the running proxy's router."""
    try:
        from litellm.proxy.proxy_server import llm_router

        for deployment in llm_router.get_model_list(model_name=alias) or []:
            return deployment["litellm_params"]["model"]
    except Exception:  # best-effort: tracing must never break a request
        return None
    return None


def call_failed(kwargs: Mapping[str, Any], response_obj: object) -> bool:
    return response_obj is None or _get(kwargs, "exception") is not None


def record_on_span(span: Any, kwargs: Mapping[str, Any], response_obj: object = True) -> None:
    fields = trace_fields(kwargs, _first_model_of, call_failed(kwargs, response_obj))
    vram = None
    if fields["provider"] == "ollama" and fields["model_resolved"]:
        vram = ollama_vram_bytes(api_base_of(kwargs), fields["model_resolved"])
    existing = (getattr(span, "attributes", None) or {}).get(TAGS_ATTRIBUTE)
    for key, value in span_attributes(fields, existing, vram).items():
        span.set_attribute(key, value)


def install() -> bool:
    """Wrap LangfuseOtelLogger.set_langfuse_otel_attributes once. False outside LiteLLM."""
    try:
        from litellm.integrations.langfuse.langfuse_otel import LangfuseOtelLogger
    except ImportError:
        return False
    original = LangfuseOtelLogger.set_langfuse_otel_attributes
    if getattr(original, "_warden_wrapped", False):
        return True

    def wrapped(span: Any, kwargs: Mapping[str, Any], response_obj: object) -> None:
        original(span, kwargs, response_obj)
        with contextlib.suppress(Exception):  # best-effort (D-011): keep LiteLLM's attributes
            record_on_span(span, kwargs, response_obj)

    wrapped._warden_wrapped = True  # type: ignore[attr-defined]
    LangfuseOtelLogger.set_langfuse_otel_attributes = staticmethod(wrapped)
    return True


def _make_handler() -> object | None:
    """The object config/litellm.yaml names. Creating it installs the hook."""
    try:
        from litellm.integrations.custom_logger import CustomLogger
    except ImportError:
        return None

    class WardenTraceFields(CustomLogger):
        """No logging of its own: it only installs the hook above."""

    install()
    return WardenTraceFields()


handler = _make_handler()
