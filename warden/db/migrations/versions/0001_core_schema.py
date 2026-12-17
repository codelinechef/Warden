"""Core schema: tenants, documents, chunks.

Revision ID: 0001
Revises:
Create Date: 2026-12-13

Explicit SQL so every column, default and constraint is reviewable in one place.
Not here on purpose:
- the `vector` extension: created by config/postgres/init/01-extensions.sql before any
  migration runs (the `vector(1024)` type below needs it);
- search indexes (HNSW on embedding, GIN on tsv): Phase 2;
- Row-Level Security policies and the non-owner app role: Phase 3.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


TENANTS = """
CREATE TABLE tenants (
    id         uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    name       text        NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
)
"""

DOCUMENTS = """
CREATE TABLE documents (
    id           uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid        NOT NULL REFERENCES tenants (id),
    company      text        NOT NULL,
    cik          text        NOT NULL,
    year         int         NOT NULL,
    form         text        NOT NULL,
    accession_no text        NOT NULL,
    source_url   text        NOT NULL,
    sha256       char(64)    NOT NULL,
    ingested_at  timestamptz NOT NULL DEFAULT now(),
    -- SEC Central Index Key: always stored as 10 digits, zero-padded (e.g. 0000320193).
    CONSTRAINT documents_cik_10_digits CHECK (cik ~ '^[0-9]{10}$'),
    -- Phase 1 ingests annual reports only; widen this check when other forms arrive.
    CONSTRAINT documents_form_10k CHECK (form = '10-K'),
    -- Re-ingesting the same file or the same filing is a no-op, never a duplicate.
    CONSTRAINT documents_tenant_sha256_key UNIQUE (tenant_id, sha256),
    CONSTRAINT documents_tenant_accession_key UNIQUE (tenant_id, accession_no),
    -- Target of the composite foreign key on chunks (document id AND its tenant).
    CONSTRAINT documents_id_tenant_key UNIQUE (id, tenant_id)
)
"""

CHUNKS = """
CREATE TABLE chunks (
    id          uuid    PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id uuid    NOT NULL,
    tenant_id   uuid    NOT NULL,
    section     text    NOT NULL,
    ordinal     int     NOT NULL,
    text        text    NOT NULL,
    -- Computed by Postgres from `text` on every insert/update: can never go stale.
    tsv         tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
    -- 1024 numbers per chunk; NULL until Phase 2 embeds the chunk.
    embedding   vector(1024),
    token_count int     NOT NULL,
    CONSTRAINT chunks_token_count_positive CHECK (token_count > 0),
    -- A chunk's tenant must be its document's tenant: enforced by the database, not by code.
    CONSTRAINT chunks_document_tenant_fkey FOREIGN KEY (document_id, tenant_id)
        REFERENCES documents (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT chunks_document_ordinal_key UNIQUE (document_id, ordinal)
)
"""


def upgrade() -> None:
    op.execute(TENANTS)
    op.execute(DOCUMENTS)
    op.execute(CHUNKS)


def downgrade() -> None:
    # Reverse order: chunks depends on documents, documents on tenants.
    op.execute("DROP TABLE chunks")
    op.execute("DROP TABLE documents")
    op.execute("DROP TABLE tenants")
