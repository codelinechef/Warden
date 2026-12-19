"""Docling parsing pipeline (warden/ingest/parse.py) on a synthetic fixture: structure,
hidden content, offline parsing, sha256 check, cache, failures, time limit and report.
No real filings and no network."""

import hashlib
import json
import socket
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from warden.ingest.edgar import Manifest, ManifestEntry, document_url, fiscal_year, raw_path
from warden.ingest.parse import (
    KEY_ITEMS,
    NetworkBlockedError,
    ParseFailure,
    ParseLockedError,
    WorkerResult,
    block_network,
    build_report,
    convert_html,
    output_paths,
    parse_file,
    parse_lock,
    run_in_process,
    run_in_subprocess,
    run_parse,
    save_report,
)
from warden.ingest.preclean import preclean

FIXTURE = Path(__file__).parent / "fixtures" / "edgar" / "tiny-20251231.htm"
CIK = "0000000001"
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def entry(accession: str, body: bytes, doc: str = "tiny-20251231.htm") -> ManifestEntry:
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
        primary_document=doc,
        source_url=document_url(CIK, accession, doc),
        sha256=hashlib.sha256(body).hexdigest(),
        bytes=len(body),
        downloaded_at=NOW,
    )


@pytest.fixture
def corpus(tmp_path: Path) -> tuple[Manifest, Path, Path]:
    """Two filings (the same fixture under two accession numbers) on disk."""
    body = FIXTURE.read_bytes()
    raw_dir, parsed_dir = tmp_path / "raw", tmp_path / "parsed"
    entries = [entry("0000000001-26-000001", body), entry("0000000001-26-000002", body)]
    for e in entries:
        path = raw_path(raw_dir, e.cik, e.accession_no, e.primary_document)
        path.parent.mkdir(parents=True)
        path.write_bytes(body)
    return Manifest(filings=entries), raw_dir, parsed_dir


class CountingRunner:
    def __init__(self) -> None:
        self.calls: list[Path] = []

    def __call__(self, raw: Path, out: Path, time_limit: float) -> WorkerResult:
        self.calls.append(raw)
        return run_in_process(raw, out, time_limit)


@pytest.fixture(scope="module")
def parsed_fixture(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """The fixture parsed once, as Docling JSON."""
    out = tmp_path_factory.mktemp("doc") / "tiny.json"
    parse_file(FIXTURE, out)
    return json.loads(out.read_text(encoding="utf-8"))


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple]]:
    """Record and refuse every connection or DNS lookup made during the test."""
    attempts: list[tuple] = []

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
    yield attempts


# --- structure and hidden content ------------------------------------------------------------


def labelled(doc: dict, label: str) -> list[str]:
    return [t["text"] for t in doc["texts"] if t["label"] == label]


def test_item_headings_become_section_headers(parsed_fixture: dict) -> None:
    assert labelled(parsed_fixture, "section_header") == [
        "Item 1. Business",
        "Item 1A. Risk Factors",
        "Item 7. Management's Discussion and Analysis",  # Docling normalises U+2019 to '
        "Item 7A. Quantitative and Qualitative Disclosures About Market Risk",
        "Item 8. Financial Statements and Supplementary Data",
    ]


def test_a_data_table_stays_a_table(parsed_fixture: dict) -> None:
    cells = [
        {c["text"] for c in table["data"]["table_cells"]} for table in parsed_fixture["tables"]
    ]
    assert {"Revenue", "200", "Cost", "60"} <= set().union(*cells)
    assert len(parsed_fixture["tables"]) == 2  # contents table + data table; heading table gone


def test_hidden_content_is_not_in_the_text(parsed_fixture: dict) -> None:
    text = json.dumps(parsed_fixture)
    for marker in ("HIDDEN_STYLE_MARKER", "HIDDEN_WRAPPED_FACT", "BARE_HEADER_FACT"):
        assert marker not in text
    assert "Revenue grew in 2025." in labelled(parsed_fixture, "text")


def test_docling_still_drops_display_none_without_preclean() -> None:
    # Docling's own hidden-element removal, independent of our pre-clean.
    doc = convert_html(FIXTURE.read_bytes(), FIXTURE.name)
    texts = " ".join(t.text for t in doc.texts)
    assert "HIDDEN_STYLE_MARKER" not in texts and "HIDDEN_WRAPPED_FACT" not in texts
    assert "BARE_HEADER_FACT" in texts  # why the pre-clean removes every ix:header


def test_cover_page_before_the_first_header_stays_in_the_body(parsed_fixture: dict) -> None:
    layers = {t["text"][:17]: t["content_layer"] for t in parsed_fixture["texts"]}
    assert layers["COVER_PAGE_MARKER"] == "body"
    # Everything except the HTML <head><title> (page metadata: furniture) is in the body.
    rest = [t for t in parsed_fixture["texts"] if t["label"] != "title"]
    assert all(t["content_layer"] == "body" for t in rest)


def test_docling_default_would_move_the_cover_page_to_furniture() -> None:
    cleaned = preclean(FIXTURE.read_bytes()).html
    doc = convert_html(cleaned, FIXTURE.name, infer_furniture=True)
    cover = next(t for t in doc.texts if t.text.startswith("COVER_PAGE_MARKER"))
    assert cover.content_layer.value == "furniture"  # why we set infer_furniture=False


def test_section_lengths_count_text_under_each_item(tmp_path: Path) -> None:
    result = parse_file(FIXTURE, tmp_path / "out.json")
    sections = {s.item: (s.chars, s.text_items) for s in result.sections}
    assert sections["1A"] == (len("Risk text one.") + len("Risk text two."), 2)
    # The <img alt="logo"> under Item 8 becomes a caption text item, so it counts too.
    assert sections["8"] == (len("Statements text.") + len("logo"), 2)
    assert result.items_found == ["1", "1A", "7", "7A", "8"]
    assert result.removed_ix_headers == 2


# --- network ---------------------------------------------------------------------------------


def test_parsing_makes_no_network_requests(no_network: list[tuple], tmp_path: Path) -> None:
    # The fixture references a remote stylesheet and a remote image.
    result = parse_file(FIXTURE, tmp_path / "out.json")
    assert result.section_headers == 5
    assert no_network == []


def test_block_network_makes_connections_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    for owner, name in [
        (socket.socket, "connect"),
        (socket.socket, "connect_ex"),
        (socket, "create_connection"),
        (socket, "getaddrinfo"),
    ]:
        monkeypatch.setattr(owner, name, getattr(owner, name))  # restored after the test
    block_network()
    with pytest.raises(NetworkBlockedError):
        socket.create_connection(("example.invalid", 443))
    with pytest.raises(NetworkBlockedError):
        socket.getaddrinfo("example.invalid", 443)


# --- run: sha256, cache, failures, time limit ------------------------------------------------


def test_modified_input_is_refused_and_named(corpus: tuple[Manifest, Path, Path]) -> None:
    manifest, raw_dir, parsed_dir = corpus
    first = manifest.filings[0]
    path = raw_path(raw_dir, first.cik, first.accession_no, first.primary_document)
    path.write_bytes(path.read_bytes() + b"<!-- tampered -->")
    runner = CountingRunner()
    run = run_parse(manifest, raw_dir, parsed_dir, runner=runner, version="v", now=lambda: NOW)
    assert run.failures == {
        first.accession_no: f"IntegrityError: sha256 of {path} does not match the manifest"
    }
    assert len(runner.calls) == 1 and run.parsed == 1  # the other filing still parsed


def test_unchanged_files_are_not_parsed_again(corpus: tuple[Manifest, Path, Path]) -> None:
    manifest, raw_dir, parsed_dir = corpus
    runner = CountingRunner()
    first = run_parse(manifest, raw_dir, parsed_dir, runner=runner, version="v1", now=lambda: NOW)
    second = run_parse(manifest, raw_dir, parsed_dir, runner=runner, version="v1", now=lambda: NOW)
    assert (first.parsed, first.cached) == (2, 0)
    assert (second.parsed, second.cached) == (0, 2)
    assert len(runner.calls) == 2


@pytest.mark.parametrize("change", ["docling", "preclean"])
def test_changing_the_cache_key_reparses(corpus: tuple[Manifest, Path, Path], change: str) -> None:
    manifest, raw_dir, parsed_dir = corpus
    runner = CountingRunner()
    run_parse(manifest, raw_dir, parsed_dir, runner=runner, version="v1", now=lambda: NOW)
    kwargs = (
        {"version": "v2"} if change == "docling" else {"version": "v1", "preclean_version": "x"}
    )
    again = run_parse(manifest, raw_dir, parsed_dir, runner=runner, now=lambda: NOW, **kwargs)
    assert (again.parsed, again.cached) == (2, 0)
    meta_path = output_paths(parsed_dir, manifest.filings[0])[1]
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["docling_version"] == kwargs["version"]


def test_a_failing_file_is_recorded_and_the_run_continues(
    corpus: tuple[Manifest, Path, Path],
) -> None:
    manifest, raw_dir, parsed_dir = corpus
    bad = manifest.filings[0].accession_no

    def runner(raw: Path, out: Path, time_limit: float) -> WorkerResult:
        if bad in str(raw):
            raise ParseFailure("ValueError: parser exploded")
        return run_in_process(raw, out, time_limit)

    run = run_parse(manifest, raw_dir, parsed_dir, runner=runner, version="v", now=lambda: NOW)
    assert run.failures == {bad: "ValueError: parser exploded"}
    assert run.parsed == 1
    out, meta = output_paths(parsed_dir, manifest.filings[0])
    assert not out.exists() and not meta.exists()
    assert not out.with_name(out.name + ".part").exists()


@pytest.fixture
def slow_filing(tmp_path: Path) -> Path:
    """A synthetic filing big enough that parsing it takes seconds, not milliseconds."""
    paragraphs = "".join(
        f"<div><span>Paragraph {n} of a deliberately long synthetic filing.</span></div>"
        for n in range(40_000)
    )
    path = tmp_path / "slow-20251231.htm"
    path.write_text(
        "<html><body><div><b>Item 1. Business</b></div>" + paragraphs + "</body></html>",
        encoding="utf-8",
    )
    return path


def test_a_parse_over_the_time_limit_is_killed_and_recorded(
    slow_filing: Path, tmp_path: Path
) -> None:
    # Normal start-up allowance; the parse itself gets 0.5 s and needs several seconds.
    out = tmp_path / "out.json.part"
    with pytest.raises(ParseFailure, match="TimeoutError: parse exceeded the 0.5 s limit"):
        run_in_subprocess(slow_filing, out, time_limit=0.5)
    assert not out.exists()  # the killed child wrote nothing


def test_a_slow_child_start_up_is_killed_and_recorded(tmp_path: Path) -> None:
    with pytest.raises(ParseFailure, match="TimeoutError: child start-up exceeded the 0.01 s"):
        run_in_subprocess(FIXTURE, tmp_path / "out.json.part", time_limit=120, startup_limit=0.01)


def test_time_limit_failure_is_in_the_report(
    corpus: tuple[Manifest, Path, Path], slow_filing: Path
) -> None:
    manifest, raw_dir, parsed_dir = corpus
    first = manifest.filings[0]

    def runner(raw: Path, out: Path, time_limit: float) -> WorkerResult:
        target = slow_filing if first.accession_no in str(raw) else raw
        return run_in_subprocess(target, out, time_limit=time_limit)

    run = run_parse(
        manifest, raw_dir, parsed_dir, runner=runner, version="v", time_limit=0.5, now=lambda: NOW
    )
    report = build_report(manifest, run, "v", time_limit=0.5)
    assert report.filings[0].status == "failed"
    assert report.filings[0].error == "TimeoutError: parse exceeded the 0.5 s limit"
    assert report.filings[1].status == "ok"  # the run carried on


def test_subprocess_worker_parses_with_network_blocked(tmp_path: Path) -> None:
    result = run_in_subprocess(FIXTURE, tmp_path / "out.json.part", time_limit=120)
    assert result.items_found == ["1", "1A", "7", "7A", "8"]
    assert result.peak_mib > 0
    assert result.cpu_seconds > 0 and result.seconds > 0
    assert (tmp_path / "out.json.part").stat().st_size > 0


# --- report ----------------------------------------------------------------------------------


def test_report_flags_missing_items_and_is_stable(
    corpus: tuple[Manifest, Path, Path], tmp_path: Path
) -> None:
    manifest, raw_dir, parsed_dir = corpus
    runner = CountingRunner()
    run = run_parse(manifest, raw_dir, parsed_dir, runner=runner, version="v", now=lambda: NOW)
    report = build_report(manifest, run, "v")
    assert report.totals.ok == 2 and report.totals.complete_key_items == 2
    assert "keep-awake" in report.timing_note
    assert report.filings[0].cpu_seconds is not None
    assert report.filings[0].key_items_found == list(KEY_ITEMS)
    assert report.filings[0].promoted[2].shape == "table"

    path = tmp_path / "report.json"
    save_report(report, path)
    first = path.read_bytes()
    rerun = run_parse(manifest, raw_dir, parsed_dir, runner=runner, version="v", now=lambda: NOW)
    save_report(build_report(manifest, rerun, "v"), path)
    assert path.read_bytes() == first  # a cached rerun leaves the committed report unchanged

    missing = report.filings[0].model_copy(update={"missing_key_items": ["8"]})
    assert missing.missing_key_items == ["8"]


def test_failed_filing_appears_in_the_report(corpus: tuple[Manifest, Path, Path]) -> None:
    manifest, raw_dir, parsed_dir = corpus
    first = manifest.filings[0]
    raw_path(raw_dir, first.cik, first.accession_no, first.primary_document).unlink()
    run = run_parse(
        manifest, raw_dir, parsed_dir, runner=CountingRunner(), version="v", now=lambda: NOW
    )
    report = build_report(manifest, run, "v")
    assert report.filings[0].status == "failed"
    assert report.filings[0].error is not None and "FileNotFoundError" in report.filings[0].error
    assert report.totals.failed == 1


def test_a_second_concurrent_run_is_refused(tmp_path: Path) -> None:
    with parse_lock(tmp_path) as lock:
        assert lock.read_text(encoding="utf-8").isdigit()  # owner PID
        with (
            pytest.raises(ParseLockedError, match="another parse, chunk or load run holds"),
            parse_lock(tmp_path),
        ):
            pass
    assert not lock.exists()  # released at the end of the run
    with parse_lock(tmp_path):  # and can be taken again
        pass
