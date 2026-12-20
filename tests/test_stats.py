"""Unit tests for the chunk-statistics maths and rendering. No database: the integration test
(tests/integration/test_stats_live.py) runs the generator against Postgres."""

from pathlib import Path

import pytest
from load_fixture import TENANTS_TOML, make_entry
from pydantic import ValidationError

from warden.ingest import stats
from warden.ingest.chunk import token_stats
from warden.ingest.edgar import Manifest
from warden.ingest.stats import (
    ChunkRow,
    DatabaseSnapshot,
    StatsMismatchError,
    bucket_of,
    context_budget,
    distribution,
    histogram,
    labelled_share,
    page_coverage,
    percentile,
    reader_settings,
    render_markdown,
    ticker_by_cik,
)

# --- percentiles and buckets -------------------------------------------------------------------


def test_percentile_uses_the_chunkers_index_rule() -> None:
    ordered = list(range(1, 101))  # 1..100
    assert percentile(ordered, 0.0) == 1
    assert percentile(ordered, 0.95) == 95  # index round(0.95 * 99) = round(94.05) = 94
    assert percentile(ordered, 0.99) == 99  # index round(98.01) = 98
    assert percentile(ordered, 1.0) == 100
    assert percentile([7], 0.5) == 7


def test_percentile_of_nothing_is_an_error() -> None:
    with pytest.raises(ValueError, match="empty"):
        percentile([], 0.5)


def test_empty_distribution_has_every_key() -> None:
    d = distribution([])
    assert d["count"] == 0
    assert {k for k, v in d.items() if v is not None} == {"count"}
    assert {"min", "p5", "median", "p95", "p99", "max", "mean"} <= set(d)


def test_distribution_on_edge_values() -> None:
    d = distribution([512, 1, 33, 32])
    assert (d["count"], d["min"], d["max"]) == (4, 1, 512)
    assert d["median"] == 32.5  # statistics.median: mean of the middle two
    assert d["mean"] == 144.5
    # sorted [1, 32, 33, 512]; n - 1 = 3: p5 -> round(0.15) = 0, p25 -> round(0.75) = 1,
    # p75 -> round(2.25) = 2, p95 -> round(2.85) = 3, p99 -> round(2.97) = 3
    assert (d["p5"], d["p25"], d["p75"], d["p95"], d["p99"]) == (1, 32, 33, 512, 512)


def test_distribution_matches_the_chunker_for_the_same_counts() -> None:
    counts = [3, 512, 400, 17, 256, 257, 90, 448, 449, 1, 33]
    mine, theirs = distribution(counts), token_stats(counts)
    assert (mine["min"], mine["median"], mine["p95"], mine["max"]) == (
        theirs.min,
        theirs.median,
        theirs.p95,
        theirs.max,
    )


@pytest.mark.parametrize(
    ("tokens", "bucket"),
    [
        (1, "1-32"),
        (32, "1-32"),
        (33, "33-64"),
        (64, "33-64"),
        (65, "65-128"),
        (256, "129-256"),
        (257, "257-384"),
        (448, "385-448"),
        (449, "449-512"),
        (512, "449-512"),
    ],
)
def test_bucket_edges(tokens: int, bucket: str) -> None:
    assert bucket_of(tokens) == bucket


@pytest.mark.parametrize("tokens", [0, 513, -1])
def test_out_of_range_token_count_is_an_error(tokens: int) -> None:
    with pytest.raises(ValueError, match="outside 1-512"):
        bucket_of(tokens)


def test_histogram_keeps_bucket_order_and_empty_buckets() -> None:
    assert histogram([1, 32, 33, 512, 512]) == [2, 1, 0, 0, 0, 0, 2]
    assert histogram([]) == [0] * 7


# --- labels, pages, budget, config -------------------------------------------------------------


def test_labelled_share_leaves_front_matter_out() -> None:
    by_source = {"heading": 60, "page_xref": 20, "text_fallback": 10, "front_matter": 50}
    by_source["unmapped"] = 10
    assert labelled_share(by_source) == 0.9  # 90 / (100 non-front-matter)


def test_labelled_share_is_none_when_there_is_only_front_matter() -> None:
    assert labelled_share({"front_matter": 5}) is None


def test_page_coverage_counts_pages_no_chunk_starts_on() -> None:
    assert page_coverage([3, 3, 4, 7, 9]) == {"min_page": 3, "max_page": 9, "gaps": 3}


def test_context_budget_rows() -> None:
    rows = context_budget(num_ctx=8192, p95=505, max_tokens=512)
    assert [r["k"] for r in rows] == [5, 8, 10]
    assert rows[2] == {
        "k": 10,
        "p95_total": 5050,
        "left_after_p95": 3142,
        "max_total": 5120,
        "left_after_max": 3072,
    }


def test_reader_num_ctx_comes_from_litellm_yaml() -> None:
    assert reader_settings()["num_ctx"] == 8192  # the repo's config/litellm.yaml


def test_reader_without_num_ctx_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "litellm.yaml"
    path.write_text("model_list:\n  - model_name: reader\n    litellm_params: {}\n", "utf-8")
    with pytest.raises(ValueError, match="no integer num_ctx"):
        reader_settings(path)


def test_ticker_comes_from_the_cik_in_config() -> None:
    tickers = ticker_by_cik()  # the repo's config/corpus.toml
    assert tickers["0000034088"] == "XOM"  # Exxon Mobil Corp, the hand-set CIK
    assert tickers["0000320193"] == "AAPL"
    assert len(tickers) == 10


def test_duplicate_cik_in_config_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "corpus.toml"
    company = '[[company]]\nname = "{0}"\nticker = "{0}"\ncik = "0000000001"\n'
    path.write_text(company.format("AAA") + company.format("BBB"), encoding="utf-8")
    with pytest.raises(ValueError, match="unique CIK"):
        ticker_by_cik(path)


# --- a whole report from a hand-made snapshot --------------------------------------------------


ACC = "0000999999-25-000001"  # the fixture's CIK, EXAMPLE CORP (tests/load_fixture.py)
TICKERS = {"0000999999": "EXMP"}
READER = {"model": "m", "num_ctx": 8192, "reasoning_effort": "none"}


def row(ordinal: int, tokens: int, source: str = "heading") -> ChunkRow:
    labelled = source not in ("front_matter", "unmapped")
    return ChunkRow(
        cik="0000999999",
        year=2025,
        accession_no=ACC,
        ordinal=ordinal,
        section="7" if labelled else None,
        part="II" if labelled else None,
        section_source=source,
        is_table=ordinal % 2 == 1,
        is_pointer=False,
        split_sentence=False,
        row_as_text=False,
        token_count=tokens,
        page=ordinal + 1,
        starts_lower=False,
        mentions_operational_risk=False,
        embedded=False,
    )


@pytest.fixture
def parts(tmp_path: Path) -> tuple[DatabaseSnapshot, dict, dict, Manifest]:
    """A three-chunk snapshot plus a manifest and reports that agree with it."""
    rows = [row(0, 10, "front_matter"), row(1, 300), row(2, 512, "unmapped")]
    snap = DatabaseSnapshot(
        chunks=rows,
        documents=[(ACC, "0000999999", 2025, "chunker-v1")],
        index_methods=[("chunks", "btree", 4)],
        tables=[("chunks", False, True, 1000), ("documents", False, True, 100)],
        tenants=1,
    )
    by_source = {"heading": 1, "page_xref": 0, "text_fallback": 0}
    by_source |= {"front_matter": 1, "unmapped": 1}
    chunk_report = {
        "chunker_version": "chunker-v1",
        "totals": {
            "chunks": 3,
            "tokens": 822,
            "by_source": by_source,
            "token_stats": token_stats([10, 300, 512]).model_dump(),
            "footers_removed": 0,
            "continuations_joined": 0,
        },
        "filings": [{"accession_no": ACC, "chunks": 3, "tokens": 822, "by_source": by_source}],
    }
    parse_report = {
        "docling_version": "x",
        "totals": {
            "filings": 1,
            "ok": 1,
            "failed": 0,
            "complete_key_items": 1,
            "total_parse_seconds": 1.0,
            "max_parse_seconds": 1.0,
            "max_peak_mib": 1.0,
            "missing_key_items": [],
        },
        "filings": [{"accession_no": ACC, "status": "ok"}],
    }
    manifest = Manifest(filings=[make_entry(tmp_path, ACC)])
    return snap, chunk_report, parse_report, manifest


def build(
    snap: DatabaseSnapshot,
    chunk_report: dict,
    parse_report: dict,
    manifest: Manifest,
    tickers: dict[str, str] = TICKERS,
    first_load: stats.FirstLoad | None = None,
) -> dict:
    return stats.build_report(
        snap,
        tenant="firm-a",
        commit="abc123",
        manifest=manifest,
        tickers=tickers,
        chunk_report=chunk_report,
        parse_report=parse_report,
        first_load=first_load,
        reader=READER,
    )


def first_load(**changes: object) -> stats.FirstLoad:
    record = {
        "date": "2026-12-20",
        "tenant": "firm-a",
        "filings": 1,
        "written": 1,
        "skipped": 0,
        "rejected": 0,
        "chunks": 3,
        "tokens": 822,
        "wall_seconds": 12.2,
        "peak_rss_mib": 85.3,
        "source": "docs/PROGRESS.md, P1.5 entry",
        "note": "n",
    }
    return stats.FirstLoad(**(record | changes))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("totals", "kind"),
    [
        ({"filings": 50, "written": 0}, "rerun (nothing written)"),
        ({"filings": 50, "written": 50}, "full load"),
        ({"filings": 50, "written": 3}, "partial load (3 of 50 written)"),
    ],
)
def test_load_run_kind_never_calls_a_rerun_a_load(totals: dict, kind: str) -> None:
    assert stats.load_run_kind(totals) == kind


def test_first_full_load_is_reported_dated_and_sourced(parts: tuple) -> None:
    report = build(*parts, first_load=first_load())
    assert report["pipeline"]["load_first_full_run"]["wall_seconds"] == 12.2
    assert "first full load record = database" in report["cross_checks_passed"][-1]
    md = stats.render_markdown(report)
    assert "First full load (2026-12-20; source: docs/PROGRESS.md, P1.5 entry)" in md
    assert "wall 12.2 s, peak 85.3 MiB" in md


def test_without_a_record_the_load_cost_is_omitted_and_says_so(parts: tuple) -> None:
    md = stats.render_markdown(build(*parts))
    assert "not recorded (no evals/results/phase1-load-first-run.json)" in md
    assert "Last load run" not in md


@pytest.mark.parametrize(
    "change", [{"chunks": 4}, {"tokens": 1}, {"tenant": "firm-b"}, {"written": 0}]
)
def test_a_first_load_record_for_other_data_is_refused(parts: tuple, change: dict) -> None:
    with pytest.raises(StatsMismatchError, match="first full load record"):
        build(*parts, first_load=first_load(**change))


def test_first_load_record_is_strict(tmp_path: Path) -> None:
    path = tmp_path / "first.json"
    path.write_text('{"date": "2026-12-20"}', encoding="utf-8")
    with pytest.raises(ValidationError):
        stats.read_first_load(path)
    assert stats.read_first_load(tmp_path / "missing.json") is None


def test_repo_first_load_record_matches_progress() -> None:
    record = stats.read_first_load(stats.FIRST_LOAD_FILE)
    assert record is not None
    assert (record.date, record.wall_seconds, record.peak_rss_mib) == ("2026-12-20", 12.2, 85.3)
    assert (record.chunks, record.tokens, record.written) == (22624, 6654077, 50)


def test_table_sizes_and_reruns_stay_out_of_the_report(parts: tuple) -> None:
    text = stats.dumps(build(*parts, first_load=first_load()))
    assert "bytes" not in text  # snapshot sizes are 1000 and 100: neither may appear
    assert '"1000"' not in text and ": 1000" not in text
    assert "last_load_run" not in text


def test_run_log_holds_sizes_and_labels_a_rerun(parts: tuple) -> None:
    snap = parts[0]
    load_report = {
        "totals": {"filings": 50, "written": 0, "skipped": 50, "rejected": 0},
        "wall_seconds": 2.2,
        "peak_rss_mib": 85.7,
    }
    log = stats.run_log(snap, "firm-a", load_report, "2026-12-20T00:00:00+00:00")
    assert log["table_bytes"] == {"chunks": 1000, "documents": 100}
    assert log["last_load_run"]["kind"] == "rerun (nothing written)"
    assert "rerun (nothing written): 0 written, 50 skipped" in stats.run_log_line(log)
    assert stats.run_log(snap, "firm-a", None, "t")["last_load_run"] is None


def test_report_numbers_from_a_hand_made_snapshot(parts: tuple) -> None:
    report = build(*parts)
    assert report["corpus"]["chunks"] == 3
    assert report["corpus"]["tables"] == {"chunks": 1, "tokens": 300}
    assert report["labels"]["overall"]["labelled_share"] == 0.5  # 1 heading / 2 non-front
    assert report["tokens"]["histogram"][0] == {"bucket": "1-32", "all": 1, "prose": 1, "tables": 0}
    assert report["weak"]["unmapped"][0]["ticker"] == "EXMP"


def test_markdown_is_deterministic_and_says_it_is_generated(parts: tuple) -> None:
    report = build(*parts)
    json_a, md_a = stats.render_outputs(report)
    json_b, md_b = stats.render_outputs(build(*parts))
    assert (json_a, md_a) == (json_b, md_b)
    text = md_a.decode("utf-8")
    assert "Do not edit by hand" in text
    assert "uv run python -m warden.ingest.stats --tenant firm-a" in text
    assert render_markdown(stats.json.loads(json_a)) == text


def test_provenance_names_the_pinned_tokenizer(parts: tuple) -> None:
    tok = build(*parts)["provenance"]["tokenizer"]
    assert tok["id"].startswith("BAAI/bge-m3@")
    assert len(tok["sha256"]) == 64


def test_json_has_sorted_keys_and_no_timestamps(parts: tuple) -> None:
    body = stats.render_outputs(build(*parts))[0].decode("utf-8")
    loaded = stats.json.loads(body)
    assert list(loaded) == sorted(loaded)
    assert "generated_at" not in body and "T00:" not in body


def test_mismatch_with_the_chunk_report_is_refused(parts: tuple) -> None:
    snap, chunk_report, parse_report, manifest = parts
    chunk_report["totals"]["tokens"] += 1
    with pytest.raises(StatsMismatchError, match="tokens = chunk_report"):
        build(snap, chunk_report, parse_report, manifest)


def test_document_missing_from_the_database_is_refused(parts: tuple) -> None:
    snap, chunk_report, parse_report, manifest = parts
    empty = DatabaseSnapshot([], [], [], [], 1)
    with pytest.raises(StatsMismatchError, match="manifest accessions all in documents"):
        build(empty, chunk_report, parse_report, manifest)
    assert snap.chunks  # the original snapshot is untouched


def test_unknown_cik_is_refused(parts: tuple) -> None:
    snap, chunk_report, parse_report, manifest = parts
    with pytest.raises(StatsMismatchError, match="not in config/corpus.toml"):
        build(snap, chunk_report, parse_report, manifest, tickers={})


def test_unknown_tenant_is_refused_before_connecting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenants = tmp_path / "tenants.toml"
    tenants.write_text(TENANTS_TOML, encoding="utf-8")

    def no_connect(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("connected for a refused tenant")

    monkeypatch.setattr(stats, "connect_read_only", no_connect)
    out = tmp_path / "out.json"
    assert stats.main(["--tenant", "firm-z"], tenants_file=tenants, json_file=out) == 2
    assert not out.exists()
