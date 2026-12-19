"""Alembic migrations run up, down and up again, and the schema enforces its rules.

Everything happens in a THROWAWAY database (warden_test_<random>), created and dropped by the
fixture. The real POSTGRES_DB is never migrated or written to by this test.
"""

import uuid
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from alembic import command
from conftest import alembic_config, connect_db, throwaway_database
from psycopg import errors, sql

pytestmark = [pytest.mark.integration, pytest.mark.services("postgres")]

EXPECTED_COLUMNS = {
    "tenants": {"id", "name", "created_at", "slug"},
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
        "chunk_set_sha256",
        "chunker_version",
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
        "chunk_key",
        "section_title",
        "part",
        "section_source",
        "section_evidence",
        "is_table",
        "is_pointer",
        "split_sentence",
        "row_as_text",
        "page",
    },
}
SHA_A = "a" * 64
SHA_B = "b" * 64


@pytest.fixture(scope="module")
def migrated_db() -> Iterator[tuple[dict[str, str], str]]:
    """A fresh database migrated head -> base -> head. Always dropped."""
    with throwaway_database() as (env, dbname):
        cfg = alembic_config(env, dbname)
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "base")
        with connect_db(env, dbname) as conn:
            left = conn.execute(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_name = ANY(%s)",
                (list(EXPECTED_COLUMNS),),
            ).fetchone()
            assert left == (0,), "downgrade to base left tables behind"
        command.upgrade(cfg, "head")
        yield env, dbname


@pytest.fixture
def db(migrated_db: tuple[dict[str, str], str]) -> Iterator[psycopg.Connection]:
    """A connection whose changes are rolled back after each test."""
    env, dbname = migrated_db
    with connect_db(env, dbname) as conn:
        yield conn
        conn.rollback()


def new_tenant(conn: psycopg.Connection, name: str) -> uuid.UUID:
    slug = name.lower().replace(" ", "-")
    row = conn.execute(
        "INSERT INTO tenants (slug, name) VALUES (%s, %s) RETURNING id", (slug, name)
    ).fetchone()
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


# A valid labelled chunk (Item 7 found by its heading). Tests override single fields.
CHUNK_DEFAULTS: dict[str, Any] = {
    "section": "7",
    "section_title": "Management's Discussion and Analysis",
    "part": "II",
    "section_source": "heading",
    "section_evidence": "Item 7. Management's Discussion and Analysis",
    "page": 1,
    "ordinal": 0,
    "token_count": 9,
}
CHUNK_FIELDS = (
    "document_id",
    "tenant_id",
    "chunk_key",
    "text",
    "embedding",
    *CHUNK_DEFAULTS,
)


def new_chunk(
    conn: psycopg.Connection,
    document_id: uuid.UUID,
    tenant_id: uuid.UUID,
    text: str = "Revenue grew because of strong services demand.",
    embedding: str | None = None,
    **overrides: Any,
) -> uuid.UUID:
    values = {
        "document_id": document_id,
        "tenant_id": tenant_id,
        "chunk_key": uuid.uuid4().hex * 2,  # 64 lowercase hex characters
        "text": text,
        "embedding": embedding,
        **CHUNK_DEFAULTS,
        **overrides,
    }
    # Column names from the constant tuple, values as parameters: never formatted SQL text.
    query = sql.SQL("INSERT INTO chunks ({}) VALUES ({}) RETURNING id").format(
        sql.SQL(", ").join(sql.Identifier(c) for c in CHUNK_FIELDS),
        sql.SQL(", ").join(
            sql.SQL("{}::vector").format(sql.Placeholder(c))
            if c == "embedding"
            else sql.Placeholder(c)
            for c in CHUNK_FIELDS
        ),
    )
    row = conn.execute(query, values).fetchone()
    assert row is not None
    return row[0]


def test_head_revision_is_recorded(db: psycopg.Connection) -> None:
    assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [("0002",)]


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
        new_chunk(db, document, tenant, text="A second chunk claiming position 0.", page=2)


def test_nine_digit_cik_is_rejected(db: psycopg.Connection) -> None:
    tenant = new_tenant(db, "Firm A")
    with pytest.raises(errors.CheckViolation, match="documents_cik_10_digits"):
        insert_document_with(db, tenant, cik="320193000")


def test_amended_10k_form_is_rejected(db: psycopg.Connection) -> None:
    tenant = new_tenant(db, "Firm A")
    with pytest.raises(errors.CheckViolation, match="documents_form_10k"):
        insert_document_with(db, tenant, form="10-K/A")


# --- migration 0002: the database enforces the chunk rules itself ------------------------------

UNLABELLED = {"section": None, "section_title": None, "part": None, "section_evidence": None}


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"chunk_key": "A" * 64}, "chunks_chunk_key_hex"),
        ({"chunk_key": "abc"}, "chunks_chunk_key_hex"),
        ({"section_source": "guessed"}, "chunks_section_source_valid"),
        ({"section": "7Z"}, "chunks_section_item_format"),
        # Each bad row breaks exactly one rule, so Postgres names that constraint.
        (
            {"section_source": "unmapped", "section_evidence": None},
            "chunks_section_null_iff_unlabelled",
        ),
        (  # no Item, but the source still says 'heading'
            UNLABELLED | {"section_evidence": "Item 7."},
            "chunks_section_null_iff_unlabelled",
        ),
        ({"section_title": None}, "chunks_section_title_null_iff_section_null"),
        ({"part": None}, "chunks_part_null_iff_section_null"),
        ({"part": "V"}, "chunks_part_valid"),
        ({"section_evidence": None}, "chunks_section_evidence_rule"),
        ({"section_evidence": ""}, "chunks_section_evidence_rule"),
        ({"section_evidence": "x" * 201}, "chunks_section_evidence_rule"),
        (
            UNLABELLED | {"section_source": "front_matter", "section_evidence": "cover"},
            "chunks_section_evidence_rule",
        ),
        ({"page": 0}, "chunks_page_positive"),
        ({"token_count": 0}, "chunks_token_count_positive"),
    ],
)
def test_check_constraint_rejects_a_bad_row(
    db: psycopg.Connection, overrides: dict[str, Any], constraint: str
) -> None:
    tenant = new_tenant(db, "Firm A")
    document = new_document(db, tenant, SHA_A, "0000320193-25-000001")
    with pytest.raises(errors.CheckViolation, match=constraint):
        new_chunk(db, document, tenant, **overrides)


def test_valid_unlabelled_and_labelled_rows_are_accepted(db: psycopg.Connection) -> None:
    tenant = new_tenant(db, "Firm A")
    document = new_document(db, tenant, SHA_A, "0000320193-25-000001")
    new_chunk(db, document, tenant)  # Item 7, heading
    new_chunk(db, document, tenant, ordinal=1, **UNLABELLED, section_source="front_matter")
    evidence = "x" * 200  # the limit itself is allowed
    new_chunk(db, document, tenant, ordinal=2, section_evidence=evidence)
    assert db.execute("SELECT count(*) FROM chunks").fetchone() == (3,)


@pytest.mark.parametrize("column", ["chunk_key", "section_source", "page"])
def test_new_columns_are_not_null(db: psycopg.Connection, column: str) -> None:
    tenant = new_tenant(db, "Firm A")
    document = new_document(db, tenant, SHA_A, "0000320193-25-000001")
    with pytest.raises(errors.NotNullViolation, match=column):
        new_chunk(db, document, tenant, **{column: None})


def test_chunk_key_is_unique_per_document_not_globally(db: psycopg.Connection) -> None:
    firm_a = new_tenant(db, "Firm A")
    firm_b = new_tenant(db, "Firm B")
    doc_a = new_document(db, firm_a, SHA_A, "0000320193-25-000001")
    doc_b = new_document(db, firm_b, SHA_A, "0000320193-25-000001")  # same filing, 2nd tenant
    key = "c" * 64
    new_chunk(db, doc_a, firm_a, chunk_key=key)
    new_chunk(db, doc_b, firm_b, chunk_key=key)  # allowed: another document
    with pytest.raises(errors.UniqueViolation, match="chunks_document_chunk_key_key"):
        new_chunk(db, doc_a, firm_a, chunk_key=key, ordinal=1)


@pytest.mark.parametrize("slug", ["Firm-A", "firm a", "-firm", "firm-", "x" * 65])
def test_bad_tenant_slug_is_rejected(db: psycopg.Connection, slug: str) -> None:
    with pytest.raises(errors.CheckViolation, match="tenants_slug_format"):
        db.execute("INSERT INTO tenants (slug, name) VALUES (%s, 'Firm X')", (slug,))


def test_chunk_set_hash_and_version_come_together(db: psycopg.Connection) -> None:
    tenant = new_tenant(db, "Firm A")
    document = new_document(db, tenant, SHA_A, "0000320193-25-000001")
    with pytest.raises(errors.CheckViolation, match="documents_chunk_set_pair"):
        db.execute("UPDATE documents SET chunk_set_sha256 = %s WHERE id = %s", (SHA_B, document))


def test_deleting_a_document_deletes_its_chunks(db: psycopg.Connection) -> None:
    tenant = new_tenant(db, "Firm A")
    document = new_document(db, tenant, SHA_A, "0000320193-25-000001")
    new_chunk(db, document, tenant)
    new_chunk(db, document, tenant, ordinal=1)
    db.execute("DELETE FROM documents WHERE id = %s", (document,))
    assert db.execute("SELECT count(*) FROM chunks").fetchone() == (0,)


def test_metadata_filter_indexes_exist_and_hnsw_does_not(db: psycopg.Connection) -> None:
    names = {
        name
        for (name,) in db.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
        ).fetchall()
    }
    assert {"documents_tenant_company_year_idx", "chunks_tenant_document_idx"} <= names
    methods = db.execute(
        "SELECT DISTINCT am.amname FROM pg_class c JOIN pg_am am ON am.oid = c.relam"
        " JOIN pg_index i ON i.indexrelid = c.oid"
    ).fetchall()
    assert ("hnsw",) not in methods  # embeddings are NULL until Phase 2


def test_downgrade_refuses_while_a_chunk_has_no_section_and_upgrade_refuses_old_rows() -> None:
    with throwaway_database() as (env, dbname):
        cfg = alembic_config(env, dbname)
        command.upgrade(cfg, "head")
        with connect_db(env, dbname) as conn:
            tenant = new_tenant(conn, "Firm A")
            document = new_document(conn, tenant, SHA_A, "0000320193-25-000001")
            new_chunk(conn, document, tenant, **UNLABELLED, section_source="unmapped")
            conn.commit()
        with pytest.raises(Exception, match="downgrade 0002 refused: 1 chunk"):
            command.downgrade(cfg, "0001")
        with connect_db(env, dbname) as conn:  # nothing was dropped
            assert conn.execute("SELECT count(*) FROM chunks").fetchone() == (1,)
            version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
            assert version == ("0002",)
            conn.execute("DELETE FROM documents")
            conn.commit()
        command.downgrade(cfg, "0001")  # empty of NULL sections: allowed
        with connect_db(env, dbname) as conn:
            conn.execute("INSERT INTO tenants (name) VALUES ('Old Firm')")  # 0001 has no slug
            conn.commit()
        with pytest.raises(Exception, match="upgrade 0002 refused: table tenants"):
            command.upgrade(cfg, "head")
