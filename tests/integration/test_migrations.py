"""Alembic migrations run up, down and up again, and the schema enforces its rules.

Everything happens in a THROWAWAY database (warden_test_<random>), created and dropped by the
fixture. The real POSTGRES_DB is never migrated or written to by this test.
"""

import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from conftest import PG_HOST, PG_PORT, require_env
from psycopg import errors, sql

from warden.db.settings import build_url

pytestmark = [pytest.mark.integration, pytest.mark.services("postgres")]

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
EXPECTED_COLUMNS = {
    "tenants": {"id", "name", "created_at"},
    "documents": {
        "id",
        "tenant_id",
        "company",
        "cik",
        "year",
        "form",
        "accession_no",
        "source_url",
        "sha256",
        "ingested_at",
    },
    "chunks": {
        "id",
        "document_id",
        "tenant_id",
        "section",
        "ordinal",
        "text",
        "tsv",
        "embedding",
        "token_count",
    },
}
SHA_A = "a" * 64
SHA_B = "b" * 64


def connect(env: dict[str, str], dbname: str, autocommit: bool = False) -> psycopg.Connection:
    conninfo = psycopg.conninfo.make_conninfo(
        host=PG_HOST,
        port=PG_PORT,
        user=env["POSTGRES_USER"],
        password=env["POSTGRES_PASSWORD"],
        dbname=dbname,
        connect_timeout=5,
    )
    return psycopg.connect(conninfo, autocommit=autocommit)


def alembic_config(env: dict[str, str], dbname: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    settings = {**env, "POSTGRES_HOST": PG_HOST, "POSTGRES_PORT": str(PG_PORT)}
    cfg.attributes["url"] = build_url(settings, database=dbname)
    cfg.attributes["skip_logging_config"] = True  # leave pytest's logging alone
    return cfg


@pytest.fixture(scope="module")
def migrated_db() -> Iterator[tuple[dict[str, str], str]]:
    """A fresh database with `vector`, migrated head -> base -> head. Always dropped."""
    env = require_env("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB")
    dbname = f"warden_test_{uuid.uuid4().hex[:12]}"
    assert dbname != env["POSTGRES_DB"]  # never the real database
    with connect(env, env["POSTGRES_DB"], autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
    try:
        with connect(env, dbname, autocommit=True) as conn:
            # The init script only ran for POSTGRES_DB; a new database needs the extension too.
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        cfg = alembic_config(env, dbname)
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "base")
        with connect(env, dbname) as conn:
            left = conn.execute(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_name = ANY(%s)",
                (list(EXPECTED_COLUMNS),),
            ).fetchone()
            assert left == (0,), "downgrade to base left tables behind"
        command.upgrade(cfg, "head")
        yield env, dbname
    finally:
        with connect(env, env["POSTGRES_DB"], autocommit=True) as admin:
            # FORCE (Postgres 13+) ends any session still connected, so the drop never hangs.
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(dbname))
            )


@pytest.fixture
def db(migrated_db: tuple[dict[str, str], str]) -> Iterator[psycopg.Connection]:
    """A connection whose changes are rolled back after each test."""
    env, dbname = migrated_db
    with connect(env, dbname) as conn:
        yield conn
        conn.rollback()


def new_tenant(conn: psycopg.Connection, name: str) -> uuid.UUID:
    row = conn.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING id", (name,)).fetchone()
    assert row is not None
    return row[0]


def new_document(
    conn: psycopg.Connection, tenant_id: uuid.UUID, sha256: str, accession_no: str
) -> uuid.UUID:
    row = conn.execute(
        "INSERT INTO documents (tenant_id, company, cik, year, form, accession_no, source_url,"
        " sha256) VALUES (%s, 'Example Corp', '0000320193', 2025, '10-K', %s,"
        " 'https://www.sec.gov/example', %s) RETURNING id",
        (tenant_id, accession_no, sha256),
    ).fetchone()
    assert row is not None
    return row[0]


def new_chunk(
    conn: psycopg.Connection,
    document_id: uuid.UUID,
    tenant_id: uuid.UUID,
    text: str = "Revenue grew because of strong services demand.",
    embedding: str | None = None,
) -> uuid.UUID:
    row = conn.execute(
        "INSERT INTO chunks (document_id, tenant_id, section, ordinal, text, embedding,"
        " token_count) VALUES (%s, %s, 'Item 7', 0, %s, %s::vector, 9) RETURNING id",
        (document_id, tenant_id, text, embedding),
    ).fetchone()
    assert row is not None
    return row[0]


def test_head_revision_is_recorded(db: psycopg.Connection) -> None:
    assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [("0001",)]


def test_tables_and_columns_exist(db: psycopg.Connection) -> None:
    for table, expected in EXPECTED_COLUMNS.items():
        rows = db.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s",
            (table,),
        ).fetchall()
        assert {name for (name,) in rows} == expected, table


def test_same_file_twice_for_a_tenant_is_rejected(db: psycopg.Connection) -> None:
    tenant = new_tenant(db, "Firm A")
    new_document(db, tenant, SHA_A, "0000320193-25-000001")
    with pytest.raises(errors.UniqueViolation, match="documents_tenant_sha256_key"):
        new_document(db, tenant, SHA_A, "0000320193-25-000002")


def test_chunk_cannot_belong_to_another_tenant_than_its_document(
    db: psycopg.Connection,
) -> None:
    firm_a = new_tenant(db, "Firm A")
    firm_b = new_tenant(db, "Firm B")
    document = new_document(db, firm_a, SHA_A, "0000320193-25-000001")
    with pytest.raises(errors.ForeignKeyViolation, match="chunks_document_tenant_fkey"):
        new_chunk(db, document, firm_b)


def test_tsv_is_filled_automatically(db: psycopg.Connection) -> None:
    tenant = new_tenant(db, "Firm A")
    document = new_document(db, tenant, SHA_A, "0000320193-25-000001")
    chunk = new_chunk(db, document, tenant)
    row = db.execute(
        # Plural query words still match: both sides are stemmed (demands -> demand).
        # Irregular forms are not: 'grew' never matches 'grow' (a stemmer, not a dictionary).
        "SELECT tsv::text, tsv @@ to_tsquery('english', 'revenues & demands') FROM chunks"
        " WHERE id = %s",
        (chunk,),
    ).fetchone()
    assert row is not None
    tsv, matches = row
    assert "'revenu'" in tsv  # stemmed by the English dictionary: revenue -> revenu
    assert matches is True


def test_embedding_takes_1024_numbers_and_rejects_3(db: psycopg.Connection) -> None:
    tenant = new_tenant(db, "Firm A")
    document = new_document(db, tenant, SHA_A, "0000320193-25-000001")
    vector_1024 = "[" + ",".join(["0.1"] * 1024) + "]"
    chunk = new_chunk(db, document, tenant, embedding=vector_1024)
    row = db.execute("SELECT vector_dims(embedding) FROM chunks WHERE id = %s", (chunk,))
    assert row.fetchone() == (1024,)

    other = new_document(db, tenant, SHA_B, "0000320193-25-000002")
    with pytest.raises(errors.DataException, match="expected 1024 dimensions, not 3"):
        new_chunk(db, other, tenant, embedding="[1,2,3]")


def insert_document_with(
    conn: psycopg.Connection, tenant_id: uuid.UUID, cik: str = "0000320193", form: str = "10-K"
) -> None:
    conn.execute(
        "INSERT INTO documents (tenant_id, company, cik, year, form, accession_no, source_url,"
        " sha256) VALUES (%s, 'Example Corp', %s, 2025, %s, '0000320193-25-000009',"
        " 'https://www.sec.gov/example', %s)",
        (tenant_id, cik, form, SHA_A),
    )


def test_same_filing_twice_for_a_tenant_is_rejected(db: psycopg.Connection) -> None:
    tenant = new_tenant(db, "Firm A")
    new_document(db, tenant, SHA_A, "0000320193-25-000001")
    # Different bytes (sha256), same SEC accession number: still the same filing.
    with pytest.raises(errors.UniqueViolation, match="documents_tenant_accession_key"):
        new_document(db, tenant, SHA_B, "0000320193-25-000001")


def test_two_chunks_with_the_same_ordinal_are_rejected(db: psycopg.Connection) -> None:
    tenant = new_tenant(db, "Firm A")
    document = new_document(db, tenant, SHA_A, "0000320193-25-000001")
    new_chunk(db, document, tenant)  # ordinal 0
    with pytest.raises(errors.UniqueViolation, match="chunks_document_ordinal_key"):
        new_chunk(db, document, tenant, text="A second chunk claiming position 0.")


def test_nine_digit_cik_is_rejected(db: psycopg.Connection) -> None:
    tenant = new_tenant(db, "Firm A")
    with pytest.raises(errors.CheckViolation, match="documents_cik_10_digits"):
        insert_document_with(db, tenant, cik="320193000")


def test_amended_10k_form_is_rejected(db: psycopg.Connection) -> None:
    tenant = new_tenant(db, "Firm A")
    with pytest.raises(errors.CheckViolation, match="documents_form_10k"):
        insert_document_with(db, tenant, form="10-K/A")
