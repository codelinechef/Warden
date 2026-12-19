"""The chunking run (warden/ingest/chunk.py) on the tiny synthetic filing parsed by Docling:
records, cache, reruns, failures, offline operation and the report. No real filings."""

import hashlib
import json
import socket
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from warden.ingest.chunk import (
    ChunkRecord,
    build_report,
    cache_versions,
    output_path,
    run_chunk,
    save_report,
)
from warden.ingest.edgar import Manifest, ManifestEntry, document_url, fiscal_year
from warden.ingest.labels import CONFIG_FILE, load_config
from warden.ingest.parse import output_paths, parse_file

FIXTURE = Path(__file__).parent / "fixtures" / "edgar" / "tiny-20251231.htm"
CIK = "0000000001"


def entry(accession: str) -> ManifestEntry:
    body = FIXTURE.read_bytes()
    report_date = date(2025, 12, 31)
    return ManifestEntry(
        company="EXAMPLE CORP",
        ticker="EXMP",
        cik=CIK,
        year=fiscal_year(report_date),
        report_date=report_date,
        filing_date=date(2026, 2, 1),
        form="10-K",
        accession_no=accession,
        primary_document=FIXTURE.name,
        source_url=document_url(CIK, accession, FIXTURE.name),
        sha256=hashlib.sha256(body).hexdigest(),
        bytes=len(body),
        downloaded_at=datetime(2026, 12, 17, tzinfo=UTC),
    )


@pytest.fixture(scope="module")
def parsed_json(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    out = tmp_path_factory.mktemp("doc") / "tiny.json"
    parse_file(FIXTURE, out)
    return out.read_bytes()


@pytest.fixture
def corpus(tmp_path: Path, parsed_json: bytes) -> tuple[Manifest, Path, Path]:
    parsed_dir, chunks_dir = tmp_path / "parsed", tmp_path / "chunks"
    entries = [entry("0000000001-26-000001"), entry("0000000001-26-000002")]
    for e in entries:
        path = output_paths(parsed_dir, e)[0]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(parsed_json)
    return Manifest(filings=entries), parsed_dir, chunks_dir


def chunk(corpus, word_tok, versions=None, config=None):
    manifest, parsed_dir, chunks_dir = corpus
    return run_chunk(
        manifest,
        word_tok,
        config or load_config(),
        versions or cache_versions(word_tok, CONFIG_FILE),
        parsed_dir,
        chunks_dir,
    )


def records(corpus, accession: str = "0000000001-26-000001") -> list[ChunkRecord]:
    manifest, _, chunks_dir = corpus
    e = next(f for f in manifest.filings if f.accession_no == accession)
    lines = output_path(chunks_dir, e)[0].read_text(encoding="utf-8").splitlines()
    return [ChunkRecord.model_validate_json(line) for line in lines]


def test_chunks_carry_labels_metadata_and_keys(corpus, word_tok) -> None:
    result = chunk(corpus, word_tok)
    assert result.chunked == 2 and result.failures == {}
    rows = records(corpus)
    assert [r.ordinal for r in rows] == list(range(len(rows)))
    assert len({r.chunk_key for r in rows}) == len(rows)
    assert {r.section for r in rows} >= {"1", "1A", "7", "8"}
    for r in rows:
        assert 0 < r.token_count <= 512 and r.token_count == word_tok.count(r.text)
        assert (r.company, r.ticker, r.cik, r.year) == ("EXAMPLE CORP", "EXMP", CIK, 2025)
        if r.section is None:
            assert r.section_source in ("front_matter", "unmapped") and r.part is None
        else:
            assert r.section_source == "heading" and r.section_evidence
    assert {r.part for r in rows if r.section == "7"} == {"II"}
    assert {r.part for r in rows if r.section == "1"} == {"I"}
    assert "Revenue grew in 2025." in "\n".join(r.text for r in rows if r.section == "7")
    assert any(r.is_table for r in rows if r.section == "7")


def test_a_rerun_with_nothing_changed_does_no_work(corpus, word_tok) -> None:
    chunk(corpus, word_tok)
    before = {p: p.stat().st_mtime_ns for p in corpus[2].rglob("*")}
    again = chunk(corpus, word_tok)
    assert (again.chunked, again.cached) == (0, 2)
    assert {p: p.stat().st_mtime_ns for p in corpus[2].rglob("*")} == before


@pytest.mark.parametrize(
    "key", ["chunker_version", "labels_version", "tokenizer_sha256", "config_sha256"]
)
def test_changing_a_cache_key_part_rechunks(corpus, word_tok, key: str) -> None:
    chunk(corpus, word_tok)
    versions = cache_versions(word_tok, CONFIG_FILE) | {key: "changed"}
    assert chunk(corpus, word_tok, versions=versions).chunked == 2


def test_a_changed_parse_output_rechunks(corpus, word_tok) -> None:
    chunk(corpus, word_tok)
    manifest, parsed_dir, _ = corpus
    path = output_paths(parsed_dir, manifest.filings[0])[0]
    path.write_bytes(path.read_bytes() + b"\n")
    assert chunk(corpus, word_tok).chunked == 1


def test_a_missing_parse_is_recorded_and_the_run_continues(corpus, word_tok) -> None:
    manifest, parsed_dir, _ = corpus
    output_paths(parsed_dir, manifest.filings[0])[0].unlink()
    result = chunk(corpus, word_tok)
    assert result.chunked == 1
    assert "run `parse` first" in result.failures[manifest.filings[0].accession_no]
    report = build_report(manifest, result, word_tok, load_config())
    assert report.totals.failed == 1 and report.totals.failures[0].startswith("EXMP 2025")


def test_chunking_makes_no_network_requests(corpus, word_tok, monkeypatch) -> None:
    attempts: list[object] = []

    def refuse(*args: object, **_kwargs: object) -> None:
        attempts.append(args[:2])
        raise OSError("network blocked by test")

    for owner, name in [
        (socket.socket, "connect"),
        (socket.socket, "connect_ex"),
        (socket, "create_connection"),
        (socket, "getaddrinfo"),
    ]:
        monkeypatch.setattr(owner, name, refuse)
    with pytest.raises(OSError):  # positive control: the guard really fires
        socket.create_connection(("example.invalid", 443), timeout=1)
    attempts.clear()
    result = chunk(corpus, word_tok)
    assert result.chunked == 2 and result.failures == {} and attempts == []


def test_the_report_counts_sources_and_is_compact_json(corpus, word_tok, tmp_path) -> None:
    manifest = corpus[0]
    result = chunk(corpus, word_tok)
    report = build_report(manifest, result, word_tok, load_config())
    t = report.totals
    assert t.ok == 2 and t.over_max == 0
    assert sum(t.by_source.values()) == t.chunks == sum(f.chunks for f in report.filings)
    assert set(t.by_source) == {"heading", "page_xref", "text_fallback", "front_matter", "unmapped"}
    path = tmp_path / "chunk_report.json"
    save_report(report, path)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["max_tokens"] == 512 and saved["labels_version"] == "labels-v1"
    assert "Revenue grew" not in path.read_text(encoding="utf-8")  # counts, never chunk text
