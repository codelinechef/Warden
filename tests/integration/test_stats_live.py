"""The chunk-statistics generator against a real, THROWAWAY Postgres (warden_test_<random>).

Loads the tiny fixture corpus with the real loader, then runs the generator: its numbers,
its fail-closed cross-check, and the READ ONLY transaction it reads in.
"""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from conftest import PG_HOST, PG_PORT, alembic_config, connect_db, throwaway_database
from load_fixture import Corpus, make_corpus, write_reports
from sqlalchemy import URL

from warden.db.settings import build_url
from warden.ingest import load, stats

pytestmark = [pytest.mark.integration, pytest.mark.services("postgres")]


@pytest.fixture(scope="module")
def url() -> Iterator[URL]:
    with throwaway_database() as (env, dbname):
        command.upgrade(alembic_config(env, dbname), "head")
        settings = {**env, "POSTGRES_HOST": PG_HOST, "POSTGRES_PORT": str(PG_PORT)}
        with connect_db(env, dbname, autocommit=True) as conn:
            conn.execute("TRUNCATE tenants CASCADE")
        yield build_url(settings, database=dbname)


@pytest.fixture
def loaded(tmp_path: Path, url: URL) -> tuple[Corpus, dict[str, Path]]:
    corpus = make_corpus(tmp_path, filings=2)
    assert load.main(["--tenant", "firm-a"], url=url, **corpus.paths()) == 0
    return corpus, write_reports(corpus)


def run_stats(corpus: Corpus, reports: dict[str, Path], url: URL) -> tuple[int, Path, Path]:
    out_json = corpus.root / "out" / "stats.json"
    out_md = corpus.root / "out" / "stats.md"
    code = stats.main(
        ["--tenant", "firm-a"],
        tenants_file=corpus.tenants_file,
        manifest_file=corpus.manifest_file,
        json_file=out_json,
        md_file=out_md,
        url=url,
        commit="test-commit",
        **reports,
    )
    return code, out_json, out_md


def test_stats_from_the_database(loaded: tuple[Corpus, dict[str, Path]], url: URL) -> None:
    corpus, reports = loaded
    code, out_json, out_md = run_stats(corpus, reports, url)
    assert code == 0
    report: dict[str, Any] = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["corpus"]["filings"] == 2
    assert report["corpus"]["chunks"] == 10  # 5 fixture chunks per filing
    assert [f["ticker"] for f in report["corpus"]["by_filing"]] == ["EXMP", "EXMP"]
    by_source = report["labels"]["overall"]["by_source"]
    assert by_source == {
        "heading": 4,
        "page_xref": 2,
        "text_fallback": 0,
        "front_matter": 2,
        "unmapped": 2,
    }
    assert report["labels"]["overall"]["labelled_share"] == 0.75  # 6 of 8 non-front-matter
    assert report["weak"]["embedded_chunks"] == 0
    assert report["weak"]["tables"]["chunks"]["rls"] is False
    assert len(report["cross_checks_passed"]) == 11  # 10 + the first-load record
    assert report["pipeline"]["load_first_full_run"]["chunks"] == 10
    log = json.loads(reports["run_log_file"].read_text(encoding="utf-8"))
    assert set(log["table_bytes"]) == {"chunks", "documents"}  # sizes live only in the run log
    assert log["last_load_run"]["kind"] == "full load"
    assert "Do not edit by hand" in out_md.read_text(encoding="utf-8")

    first = (out_json.read_bytes(), out_md.read_bytes())
    assert run_stats(corpus, reports, url)[0] == 0
    assert (out_json.read_bytes(), out_md.read_bytes()) == first  # byte-identical rerun


def test_mismatch_exits_non_zero_and_writes_nothing(
    loaded: tuple[Corpus, dict[str, Path]], url: URL
) -> None:
    corpus, reports = loaded
    chunk_report = json.loads(reports["chunk_report_file"].read_text(encoding="utf-8"))
    chunk_report["filings"][0]["chunks"] += 1
    reports["chunk_report_file"].write_text(json.dumps(chunk_report), encoding="utf-8")
    code, out_json, out_md = run_stats(corpus, reports, url)
    assert code == 1
    assert not out_json.exists()
    assert not out_md.exists()
    assert not reports["run_log_file"].exists()


def test_the_read_only_transaction_rejects_a_write(url: URL) -> None:
    with (
        stats.connect_read_only(url) as conn,
        pytest.raises(psycopg.errors.ReadOnlySqlTransaction),
        conn.transaction(),
    ):
        conn.execute("INSERT INTO tenants (slug, name) VALUES ('firm-x', 'Firm X')")
