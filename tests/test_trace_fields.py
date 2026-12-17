"""Unit tests for config/warden_trace_fields.py (the LiteLLM trace-fields plugin).

The kwargs below mirror what LiteLLM v1.113.2 passes to the Langfuse OTel logger: the alias
the client asked for (proxy_server_request.body.model), the router group that answered
(metadata.model_group), the provider model (model) and its provider.
"""

import json
from typing import Any

import pytest
import warden_trace_fields as wtf

PLANNER_MODEL = "nvidia/nemotron-3-ultra-550b-a55b:free"
FALLBACK_MODEL = "meta/muse-ember-1.1:free"
DEPLOYMENTS = {"planner": PLANNER_MODEL, "planner-fallback": FALLBACK_MODEL, "reader": "qwen3:8b"}


def kwargs_for(requested: str, served: str, model: str, provider: str, **params: Any) -> dict:
    return {
        "model": model,
        "custom_llm_provider": provider,
        "litellm_params": {
            "metadata": {"model_group": served},
            "proxy_server_request": {"body": {"model": requested}},
            **params,
        },
    }


PRIMARY = kwargs_for("planner", "planner", PLANNER_MODEL, "openrouter")
FALLBACK = kwargs_for("planner", "planner-fallback", FALLBACK_MODEL, "openrouter")
READER = kwargs_for(
    "reader",
    "reader",
    "qwen3:8b",
    "ollama_chat",
    api_base="http://host.docker.internal:11434/api/chat",
)


class FakeSpan:
    def __init__(self, attributes: dict[str, Any] | None = None) -> None:
        self.attributes = dict(attributes or {})

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value


def test_primary_call_fields() -> None:
    assert wtf.trace_fields(PRIMARY, DEPLOYMENTS.get) == {
        "model_alias": "planner",
        "model_resolved": PLANNER_MODEL,
        "call_failed": False,
        "provider": "openrouter",
        "fallback_used": False,
        "first_tried_alias": "planner",
        "first_tried_model": PLANNER_MODEL,
        "served_alias": "planner",
    }


def test_fallback_call_fields_name_the_model_that_answered_and_the_one_tried_first() -> None:
    assert wtf.trace_fields(FALLBACK, DEPLOYMENTS.get) == {
        "model_alias": "planner-fallback",
        "model_resolved": FALLBACK_MODEL,
        "call_failed": False,
        "provider": "openrouter",
        "fallback_used": True,
        "first_tried_alias": "planner",
        "first_tried_model": PLANNER_MODEL,
        "served_alias": "planner-fallback",
    }


def test_reader_provider_is_normalised_to_ollama() -> None:
    fields = wtf.trace_fields(READER, DEPLOYMENTS.get)
    assert fields["provider"] == "ollama"
    assert fields["fallback_used"] is False


def test_missing_request_body_is_not_a_fallback() -> None:
    kwargs = {"model": PLANNER_MODEL, "litellm_params": {"metadata": {"model_group": "planner"}}}
    fields = wtf.trace_fields(kwargs, DEPLOYMENTS.get)
    assert fields["fallback_used"] is False
    assert fields["first_tried_alias"] == "planner"


def test_tags_for_filtering() -> None:
    fields = wtf.trace_fields(FALLBACK, DEPLOYMENTS.get)
    assert wtf.trace_tags(fields) == [
        "alias:planner-fallback",
        f"resolved:{FALLBACK_MODEL}",
        "provider:openrouter",
        "fallback:true",
    ]


def test_span_attributes_merge_existing_tags_without_duplicates() -> None:
    fields = wtf.trace_fields(PRIMARY, DEPLOYMENTS.get)
    existing = json.dumps(["phase0-smoke", "alias:planner"])
    attrs = wtf.span_attributes(fields, existing, vram_used_bytes=None)
    assert json.loads(attrs["langfuse.trace.tags"]) == [
        "phase0-smoke",
        "alias:planner",
        f"resolved:{PLANNER_MODEL}",
        "provider:openrouter",
        "fallback:false",
    ]
    assert attrs["langfuse.observation.metadata.fallback_used"] is False
    assert "langfuse.observation.metadata.vram_used_bytes" not in attrs


def test_api_base_is_reduced_to_scheme_host_port() -> None:
    # LiteLLM rewrites api_base to the full endpoint before logging (seen in v1.113.2).
    assert wtf.api_base_of(READER) == "http://host.docker.internal:11434"
    assert (
        wtf.api_base_of({"standard_logging_object": {"api_base": "http://h:1/x"}}) == "http://h:1"
    )
    assert wtf.api_base_of({}) is None


def test_parse_ollama_vram() -> None:
    ps = {"models": [{"name": "qwen3:8b", "model": "qwen3:8b", "size_vram": 6194766806}]}
    assert wtf.parse_ollama_vram(ps, "qwen3:8b") == 6194766806
    assert wtf.parse_ollama_vram(ps, "other:1b") is None
    assert wtf.parse_ollama_vram({}, "qwen3:8b") is None


def test_record_on_span_adds_vram_for_ollama_only(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str | None, str | None]] = []

    def fake_vram(api_base: str | None, model: str | None) -> int:
        asked.append((api_base, model))
        return 6194766806

    monkeypatch.setattr(wtf, "ollama_vram_bytes", fake_vram)
    monkeypatch.setattr(wtf, "_first_model_of", DEPLOYMENTS.get)

    reader_span = FakeSpan()
    wtf.record_on_span(reader_span, READER)
    assert reader_span.attributes["langfuse.observation.metadata.vram_used_bytes"] == 6194766806
    assert asked == [("http://host.docker.internal:11434", "qwen3:8b")]

    planner_span = FakeSpan({"langfuse.trace.tags": json.dumps(["probe"])})
    wtf.record_on_span(planner_span, FALLBACK)
    attrs = planner_span.attributes
    assert "langfuse.observation.metadata.vram_used_bytes" not in attrs
    assert attrs["langfuse.observation.metadata.model_resolved"] == FALLBACK_MODEL
    assert attrs["langfuse.observation.metadata.first_tried_model"] == PLANNER_MODEL
    assert "fallback:true" in json.loads(attrs["langfuse.trace.tags"])
    assert len(asked) == 1  # no Ollama lookup for an OpenRouter call


def test_install_is_a_no_op_without_litellm() -> None:
    # The unit-test venv has no LiteLLM; inside the container install() wraps the logger.
    assert wtf.install() is False
    assert wtf.handler is None


def test_failed_call_has_no_resolved_model() -> None:
    # Seen in v1.113.2: a reader call that fails closed is logged with kwargs["model"] == "reader".
    failed = kwargs_for("reader", "reader", "reader", "ollama_chat")
    fields = wtf.trace_fields(failed, DEPLOYMENTS.get, failed=True)
    assert fields["model_resolved"] is None
    assert fields["call_failed"] is True
    assert "resolved:none" in wtf.trace_tags(fields)
    # Even without the failure signal, an alias is never reported as the resolved model.
    assert wtf.trace_fields(failed, DEPLOYMENTS.get)["model_resolved"] is None


def test_record_on_span_marks_failures_and_skips_vram(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_vram(api_base: str | None, model: str | None) -> int:
        raise AssertionError("no Ollama lookup for a failed call")

    monkeypatch.setattr(wtf, "ollama_vram_bytes", no_vram)
    span = FakeSpan()
    failed = kwargs_for("reader", "reader", "reader", "ollama_chat")
    wtf.record_on_span(span, {**failed, "exception": RuntimeError("down")}, response_obj=None)
    attrs = span.attributes
    assert attrs["langfuse.observation.metadata.call_failed"] is True
    assert "langfuse.observation.metadata.model_resolved" not in attrs
    assert "resolved:none" in json.loads(attrs["langfuse.trace.tags"])
