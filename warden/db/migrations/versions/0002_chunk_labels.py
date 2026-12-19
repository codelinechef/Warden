"""Chunk labels from P1.4, tenant slugs, and what the loader stored per document.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-20

Explicit SQL, like 0001. Every rule the loader's Pydantic model checks is ALSO a named CHECK
constraint here, so a row that skips the loader (a manual INSERT, a future bug) still cannot
break it (D-035).

- chunks: `section` becomes nullable (front matter and unmapped text have no Item); the
  P1.4 columns arrive with CHECKs; `chunk_key` is unique per document, not globally, because
  the same filing may be loaded for two tenants (Phase 3).
- documents: `chunk_set_sha256` + `chunker_version` record what was loaded, so a rerun can
  skip an unchanged document (D-036).
- tenants: `slug`, the stable identifier the loader's --tenant flag names (D-037).
- indexes for Phase 2's metadata filters. NOT here: the HNSW index on `embedding` and a GIN
  index on `tsv` (search indexes, Phase 2), and Row-Level Security (Phase 3).

Upgrade refuses to run on a database that already holds tenants or chunks: the new NOT NULL
columns (slug, chunk_key, section_source, page) have no honest value for old rows, and this
migration never invents one. Downgrade refuses while any chunk has a NULL section, because
0001's schema cannot hold it and dropping those rows would lose data silently.
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy import text

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SECTION_SOURCES = "('heading', 'page_xref', 'text_fallback', 'front_matter', 'unmapped')"
UNLABELLED = "('front_matter', 'unmapped')"

TENANTS_UP = """
ALTER TABLE tenants
    ADD COLUMN slug text NOT NULL,
    -- Lowercase letters, digits and inner hyphens, 1 to 64 characters (e.g. firm-a).
    ADD CONSTRAINT tenants_slug_format CHECK (slug ~ '^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$'),
    ADD CONSTRAINT tenants_slug_key UNIQUE (slug)
"""

DOCUMENTS_UP = """
ALTER TABLE documents
    ADD COLUMN chunk_set_sha256 text,
    ADD COLUMN chunker_version  text,
    ADD CONSTRAINT documents_chunk_set_sha256_hex CHECK (chunk_set_sha256 ~ '^[0-9a-f]{64}$'),
    -- Both are set together by the loader, or neither (a document row with no chunks yet).
    ADD CONSTRAINT documents_chunk_set_pair CHECK (
        (chunk_set_sha256 IS NULL) = (chunker_version IS NULL)
    )
"""

CHUNKS_UP = f"""
ALTER TABLE chunks
    ALTER COLUMN section DROP NOT NULL,
    ADD COLUMN chunk_key        text    NOT NULL,
    ADD COLUMN section_title    text,
    ADD COLUMN part             text,
    ADD COLUMN section_source   text    NOT NULL,
    ADD COLUMN section_evidence text,
    ADD COLUMN is_table         boolean NOT NULL DEFAULT false,
    ADD COLUMN is_pointer       boolean NOT NULL DEFAULT false,
    ADD COLUMN split_sentence   boolean NOT NULL DEFAULT false,
    ADD COLUMN row_as_text      boolean NOT NULL DEFAULT false,
    ADD COLUMN page             integer NOT NULL,
    -- sha256(accession_no, ordinal, text) as 64 lowercase hex characters (D-033).
    ADD CONSTRAINT chunks_chunk_key_hex CHECK (chunk_key ~ '^[0-9a-f]{{64}}$'),
    ADD CONSTRAINT chunks_section_source_valid CHECK (section_source IN {SECTION_SOURCES}),
    -- An Item number such as 1, 1A, 7A, 9C, 16.
    ADD CONSTRAINT chunks_section_item_format CHECK (section ~ '^[1-9][0-9]?[A-C]?$'),
    -- No Item exactly when the labeller said front matter or unmapped (D-030).
    ADD CONSTRAINT chunks_section_null_iff_unlabelled CHECK (
        (section IS NULL) = (section_source IN {UNLABELLED})
    ),
    ADD CONSTRAINT chunks_section_title_null_iff_section_null CHECK (
        (section_title IS NULL) = (section IS NULL)
    ),
    -- Part comes from the Item number (D-023): present exactly when the Item is.
    ADD CONSTRAINT chunks_part_null_iff_section_null CHECK ((part IS NULL) = (section IS NULL)),
    ADD CONSTRAINT chunks_part_valid CHECK (part IN ('I', 'II', 'III', 'IV')),
    -- Evidence: none for unlabelled text; otherwise the heading or pointer, at most 200 chars.
    ADD CONSTRAINT chunks_section_evidence_rule CHECK (
        CASE WHEN section_source IN {UNLABELLED} THEN section_evidence IS NULL
             ELSE section_evidence IS NOT NULL
                  AND char_length(section_evidence) BETWEEN 1 AND 200
        END
    ),
    ADD CONSTRAINT chunks_page_positive CHECK (page > 0),
    -- Per document, not global: the same filing may be loaded for two tenants (Phase 3).
    ADD CONSTRAINT chunks_document_chunk_key_key UNIQUE (document_id, chunk_key)
"""

INDEXES_UP = (
    # Phase 2 metadata filters: "this tenant's filings for company X in year Y".
    "CREATE INDEX documents_tenant_company_year_idx ON documents (tenant_id, company, year)",
    # A tenant's chunks of one document (also the loader's delete-then-insert).
    "CREATE INDEX chunks_tenant_document_idx ON chunks (tenant_id, document_id)",
)

DOWNGRADE_REFUSED = (
    "downgrade 0002 refused: % chunk(s) have a NULL section, which the 0001 schema cannot "
    "hold. Delete them on purpose first (for example DELETE FROM documents, which cascades "
    "to chunks); this migration never drops data for you."
)
GUARD_DOWN = f"""
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM chunks WHERE section IS NULL) THEN
        RAISE EXCEPTION '{DOWNGRADE_REFUSED}', (SELECT count(*) FROM chunks WHERE section IS NULL);
    END IF;
END $$
"""

CHUNKS_DOWN = """
ALTER TABLE chunks
    DROP CONSTRAINT chunks_document_chunk_key_key,
    DROP COLUMN chunk_key,
    DROP COLUMN section_title,
    DROP COLUMN part,
    DROP COLUMN section_source,
    DROP COLUMN section_evidence,
    DROP COLUMN is_table,
    DROP COLUMN is_pointer,
    DROP COLUMN split_sentence,
    DROP COLUMN row_as_text,
    DROP COLUMN page,
    DROP CONSTRAINT chunks_section_item_format,
    ALTER COLUMN section SET NOT NULL
"""


def refuse_if_rows(table: str) -> None:
    """Upgrade adds NOT NULL columns with no honest default: only an empty table qualifies."""
    has_rows = op.get_bind().execute(text(f"SELECT EXISTS (SELECT 1 FROM {table})")).scalar()
    if has_rows:
        raise RuntimeError(
            f"upgrade 0002 refused: table {table} already has rows, and the new NOT NULL "
            "columns have no value for them. Empty it on purpose and reload with "
            "`./scripts/tasks.ps1 load`."
        )


def upgrade() -> None:
    refuse_if_rows("tenants")  # documents and chunks reference tenants, so they are empty too
    op.execute(TENANTS_UP)
    op.execute(DOCUMENTS_UP)
    op.execute(CHUNKS_UP)
    for statement in INDEXES_UP:
        op.execute(statement)


def downgrade() -> None:
    op.execute(GUARD_DOWN)
    op.execute("DROP INDEX chunks_tenant_document_idx")
    op.execute("DROP INDEX documents_tenant_company_year_idx")
    # Dropping a column drops the CHECK constraints that use it.
    op.execute(CHUNKS_DOWN)
    op.execute("ALTER TABLE documents DROP COLUMN chunk_set_sha256, DROP COLUMN chunker_version")
    op.execute("ALTER TABLE tenants DROP COLUMN slug")
