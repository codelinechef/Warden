"""The loader against a real, THROWAWAY Postgres (warden_test_<random>, migrated to head).

Covers what only a database can show: a rerun writes nothing (row versions unchanged), a
re-chunked filing leaves no stale chunks, a rejected filing keeps its previous rows, and an
error inside the transaction rolls the whole document back.
"""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from conftest import PG_HOST, PG_PORT, alembic_config, connect_db, throwaway_database
from load_fixture import Corpus, make_corpus, make_lines, rekey, write_chunks
from psycopg import sql
from sqlalchemy import URL

from warden.db.settings import build_url
from warden.ingest import load

pytestmark = [pytest.mark.integration, pytest.mark.services("postgres")]


@pytest.fixture(scope="module")
def database() -> Iterator[tuple[dict[str, str], str]]:
    with throwaway_database() as (env, dbname):
        command.upgrade(alembic_config(env, dbname), "head")
        yield env, dbname


@pytest.fixture
def conn(database: tuple[dict[str, str], str]) -> Iterator[psycopg.Connection]:
    """Autocommit connection to the throwaway database, emptied before each test."""
    env, dbname = database
    with connect_db(env, dbname, autocommit=True) as c:
        c.execute("TRUNCATE tenants CASCADE")  # documents and chunks follow
        yield c


@pytest.fixture
def url(database: tuple[dict[str, str], str]) -> URL:
    env, dbname = database
    settings = {**env, "POSTGRES_HOST": PG_HOST, "POSTGRES_PORT": str(PG_PORT)}
    return build_url(settings, database=dbname)


@pytest.fixture
def corpus(tmp_path: Path) -> Corpus:
    return make_corpus(tmp_path, filings=2)


def run(corpus: Corpus, url: URL, tenant: str = "firm-a") -> tuple[int, dict[str, Any]]:
    code = load.main(["--tenant", tenant], url=url, **corpus.paths())
    report = (
        json.loads(corpus.report_file.read_text(encoding="utf-8"))
        if corpus.report_file.exists()
        else {}
    )
    return code, report


def snapshot(conn: psycopg.Connection) -> list[tuple[Any, ...]]:
    """Every row's id and xmin (the transaction that last wrote it): equal means untouched."""
    rows = []
    for table in ("tenants", "documents", "chunks"):
        query = sql.SQL("SELECT {}, id, xmin::text FROM {} ORDER BY id").format(
            sql.Literal(table), sql.Identifier(table)
        )
        rows += conn.execute(query).fetchall()
    return rows


def chunk_keys(conn: psycopg.Connection, accession_no: str) -> set[str]:
    rows = conn.execute(
        "SELECT c.chunk_key FROM chunks c JOIN documents d ON d.id = c.document_id"
        " WHERE d.accession_no = %s",
        (accession_no,),
    ).fetchall()
    return {key for (key,) in rows}


def actions(report: dict[str, Any]) -> list[str]:
    return [f["action"] for f in report["filings"]]


def test_load_then_rerun_writes_nothing(conn: psycopg.Connection, url: URL, corpus: Corpus) -> None:
    code, report = run(corpus, url)
    assert code == 0
    assert actions(report) == ["written", "written"]
    assert report["database"]["documents"] == 2
    assert report["database"]["chunks"] == 10
    row = conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE tsv IS NULL),"
        " count(*) FILTER (WHERE section IS NULL), sum(token_count) FROM chunks"
    ).fetchone()
    assert row == (10, 0, 4, report["database"]["tokens"])
    stored = conn.execute(
        "SELECT section, part, section_source, page FROM chunks WHERE ordinal = 3 LIMIT 1"
    ).fetchone()
    assert stored == ("8", "II", "page_xref", 4)
    before = snapshot(conn)

    code, report = run(corpus, url)
    assert code == 0
    assert actions(report) == ["skipped", "skipped"]
    assert report["totals"]["chunks_written"] == 0
    assert snapshot(conn) == before  # not one row rewritten, not even the tenant


def test_rechunked_filing_leaves_no_stale_chunks(
    conn: psycopg.Connection, url: URL, corpus: Corpus
) -> None:
    assert run(corpus, url)[0] == 0
    first = corpus.entries[0]
    old_keys = chunk_keys(conn, first.accession_no)
    # Re-chunk: the first chunk disappears, so every later ordinal shifts down by one.
    lines = make_lines(first, prefix="v2 ")[1:]
    for ordinal, line in enumerate(lines):
        line["ordinal"] = ordinal
        rekey(line)
    write_chunks(corpus.chunks_dir, first, lines)

    code, report = run(corpus, url)
    assert code == 0
    assert actions(report) == ["written", "skipped"]
    new_keys = chunk_keys(conn, first.accession_no)
    assert new_keys == {line["chunk_key"] for line in lines}
    assert not new_keys & old_keys
    ordinals = conn.execute(
        "SELECT array_agg(c.ordinal ORDER BY c.ordinal) FROM chunks c"
        " JOIN documents d ON d.id = c.document_id WHERE d.accession_no = %s",
        (first.accession_no,),
    ).fetchone()
    assert ordinals == ([0, 1, 2, 3],)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"chunk_key": "0" * 64}, "chunk_key is not sha256"),
        ({"surprise": "field"}, "Extra inputs are not permitted"),
        ({"token_count": 513}, "less than or equal to 512"),
        ({"section_source": "unmapped"}, "section must be null exactly"),
    ],
)
def test_tampered_line_rejects_the_document_and_keeps_its_rows(
    conn: psycopg.Connection, url: URL, corpus: Corpus, change: dict[str, Any], reason: str
) -> None:
    assert run(corpus, url)[0] == 0
    before = snapshot(conn)
    first = corpus.entries[0]
    lines = make_lines(first, prefix="v2 ")  # a real change, so it would otherwise load
    lines[2] = lines[2] | change
    write_chunks(corpus.chunks_dir, first, lines)

    code, report = run(corpus, url)
    assert code == 1  # fail closed
    assert actions(report) == ["rejected", "skipped"]
    assert reason in report["filings"][0]["reason"]
    assert report["filings"][0]["reason"].startswith("line 3:")
    assert snapshot(conn) == before  # the previous load of that filing is intact


def test_error_inside_the_transaction_rolls_the_document_back(
    conn: psycopg.Connection, url: URL, corpus: Corpus
) -> None:
    assert run(corpus, url)[0] == 0
    before = snapshot(conn)
    first = corpus.entries[0]
    write_chunks(corpus.chunks_dir, first, make_lines(first, prefix="v2 "))
    doc = load.validate_document(first, corpus.chunks_dir, corpus.raw_dir)
    # Smuggle a row past Pydantic (model_construct skips validation): the database's own
    # CHECK must stop it, AFTER the upsert and the delete already ran in this transaction.
    bad = load.ChunkLine.model_construct(**(doc.lines[-1].model_dump() | {"page": 0}))
    doc = load.ValidatedDocument(
        doc.entry, doc.chunk_set_sha256, doc.chunker_version, [*doc.lines[:-1], bad]
    )
    tenant_id = conn.execute("SELECT id FROM tenants WHERE slug = 'firm-a'").fetchone()
    assert tenant_id is not None

    with pytest.raises(psycopg.errors.CheckViolation, match="chunks_page_positive"):
        load.replace_document(conn, tenant_id[0], doc)
    assert snapshot(conn) == before  # no new document values, no deleted chunks


def test_unknown_tenant_is_refused_before_any_write(
    conn: psycopg.Connection, url: URL, corpus: Corpus
) -> None:
    code, report = run(corpus, url, tenant="firm-z")
    assert code == 2
    assert report == {}
    assert conn.execute("SELECT count(*) FROM tenants").fetchone() == (0,)


def test_chunk_file_outside_the_manifest_fails_the_run(
    conn: psycopg.Connection, url: URL, corpus: Corpus
) -> None:
    stray = corpus.chunks_dir / "0000111111" / "0000111111-25-000001.jsonl"
    stray.parent.mkdir(parents=True)
    stray.write_text("{}\n", encoding="utf-8")
    code, report = run(corpus, url)
    assert code == 1
    assert actions(report) == ["written", "written", "rejected"]
    assert "belongs to no manifest filing" in report["filings"][2]["reason"]


def test_two_tenants_can_hold_the_same_filing(
    conn: psycopg.Connection, url: URL, corpus: Corpus
) -> None:
    assert run(corpus, url)[0] == 0
    corpus.tenants_file.write_text(
        corpus.tenants_file.read_text(encoding="utf-8")
        + '\n[[tenant]]\nslug = "firm-b"\nname = "Firm B (synthetic tenant)"\n',
        encoding="utf-8",
    )
    code, report = run(corpus, url, tenant="firm-b")
    assert code == 0
    assert actions(report) == ["written", "written"]
    per_tenant = conn.execute(
        "SELECT t.slug, count(c.id) FROM tenants t JOIN chunks c ON c.tenant_id = t.id"
        " GROUP BY t.slug ORDER BY t.slug"
    ).fetchall()
    assert per_tenant == [("firm-a", 10), ("firm-b", 10)]
