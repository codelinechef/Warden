"""Opt-in: one real request to SEC EDGAR (run with `uv run pytest -m edgar`).

Fetches one company's submissions JSON only, through the same client (allowlist, User-Agent
from .env, rate limiter). Downloads no documents.
"""

import json

import pytest

from warden.ingest.edgar import EdgarClient, submissions_url, ten_k_filings, user_agent

pytestmark = pytest.mark.edgar


def test_apple_submissions_json_lists_10k_filings() -> None:
    with EdgarClient(user_agent()) as client:
        data = json.loads(client.get(submissions_url("0000320193")))
        assert client.requests == 1
    assert int(data["cik"]) == 320193
    filings = ten_k_filings(data["filings"]["recent"])
    assert filings, "no 10-K rows in Apple's recent filings"
    assert all(f.form == "10-K" for f in filings)
