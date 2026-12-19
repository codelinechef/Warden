"""Load the chunked 10-K filings into Postgres for one tenant (P1.5).

    uv run python -m warden.ingest.load --tenant firm-a

For each filing in the manifest (D-036):
1. Validate its files. The raw filing's sha256 must match the manifest. The chunk sidecar must
   name this chunker version. Every JSONL line must pass ChunkLine: strict types, no extra
   fields, token_count 1..512, consistent labels, a recomputed chunk_key and the manifest's
   filing fields. Any mismatch rejects the whole document.
2. Skip the document when the stored raw sha256, chunk_set_sha256, chunker_version, metadata and
   chunk count all match. A rerun writes nothing.
3. Otherwise, in ONE transaction: upsert the document row, delete its chunks, COPY the new set
   and store chunk_set_sha256 + chunker_version. Any error rolls the whole document back, so a
   partial document never exists.

SECURITY: the chunk files and the manifest are our own, but they are treated as untrusted
input. They never choose the tenant (only --tenant, checked against config/tenants.toml before
any connection), and every value reaches Postgres as a COPY row or a bind parameter, never as
SQL text. Fail closed: a rejected document makes the run exit 1 and is listed with its reason.
Rejection reasons name fields, never echo chunk text.

The loader connects as the database owner. Row-Level Security and a non-owner app role arrive
in Phase 3 (D-038).
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import time
import tomllib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self

import psycopg
from psycopg import sql
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import URL

from warden.db.settings import DatabaseSettingsError, database_url
from warden.ingest.blocks import chunk_key
from warden.ingest.chunk import CHUNKER_VERSION, CHUNKS_DIR, output_path
from warden.ingest.edgar import (
    MANIFEST_FILE,
    RAW_DIR,
    Manifest,
    ManifestEntry,
    load_manifest,
    raw_path,
    sha256_file,
    write_atomic,
)
from warden.ingest.labels import SectionSource, part_of
from warden.ingest.parse import PARSED_DIR, ParseLockedError, parse_lock, peak_rss_mib

REPO = Path(__file__).resolve().parents[2]
TENANTS_FILE = REPO / "config" / "tenants.toml"
REPORT_FILE = REPO / "data" / "reports" / "load_report.json"  # git-ignored, like all of data/

MAX_TOKENS = 512  # the chunker's max_tokens (D-029)
EVIDENCE_MAX = 200  # labels.EVIDENCE_CHARS; also the chunks_section_evidence_rule CHECK
SLUG_RE = r"^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$"  # same pattern as tenants_slug_format
ITEM_RE = r"^[1-9][0-9]?[A-C]?$"  # same pattern as chunks_section_item_format
UNLABELLED = frozenset({"front_matter", "unmapped"})

Action = Literal["written", "skipped", "rejected"]


# --- tenants -----------------------------------------------------------------------------------


class Tenant(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    slug: str = Field(pattern=SLUG_RE)
    name: str = Field(min_length=1, max_length=200)


class TenantsFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant: list[Tenant] = Field(min_length=1)

    @field_validator("tenant")
    @classmethod
    def _unique(cls, tenants: list[Tenant]) -> list[Tenant]:
        if len({t.slug for t in tenants}) != len(tenants):
            raise ValueError("duplicate tenant slug")
        if len({t.name for t in tenants}) != len(tenants):
            raise ValueError("duplicate tenant name")
        return tenants


class TenantNotAllowedError(ValueError):
    """The --tenant value is not in the allowlist. Raised before any database connection."""


def load_tenants(path: Path = TENANTS_FILE) -> dict[str, Tenant]:
    with path.open("rb") as fh:
        parsed = TenantsFile.model_validate(tomllib.load(fh))
    return {t.slug: t for t in parsed.tenant}


def allowed_tenant(slug: str, path: Path = TENANTS_FILE) -> Tenant:
    tenants = load_tenants(path)
    if slug not in tenants:
        raise TenantNotAllowedError(
            f"tenant {slug!r} is not in {path.name}; allowed: {', '.join(sorted(tenants))}"
        )
    return tenants[slug]


# --- one chunk line, validated as untrusted input ---------------------------------------------


class ChunkLine(BaseModel):
    """One JSONL line from data/chunks/edgar. Strict: a string is never coerced to an int or a
    bool, and an unknown field is an error. The rules mirror migration 0002's CHECKs."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    chunk_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    accession_no: str
    ordinal: int = Field(ge=0)
    company: str
    ticker: str
    cik: str
    year: int
    section: str | None = Field(pattern=ITEM_RE)
    section_title: str | None = Field(min_length=1)
    part: Literal["I", "II", "III", "IV"] | None
    section_source: SectionSource
    section_evidence: str | None = Field(min_length=1, max_length=EVIDENCE_MAX)
    is_table: bool
    is_pointer: bool
    split_sentence: bool
    row_as_text: bool
    page: int = Field(gt=0)
    token_count: int = Field(ge=1, le=MAX_TOKENS)
    text: str = Field(min_length=1)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        unlabelled = self.section_source in UNLABELLED
        if (self.section is None) != unlabelled:
            raise ValueError(f"section must be null exactly when section_source is {UNLABELLED}")
        if (self.section_title is None) != (self.section is None):
            raise ValueError("section_title must be null exactly when section is null")
        if self.part != part_of(self.section):
            raise ValueError("part does not match the Item number (D-023)")
        if (self.section_evidence is None) != unlabelled:
            raise ValueError("section_evidence must be null exactly for front_matter/unmapped")
        if "\x00" in self.text:
            raise ValueError("text contains a NUL character, which Postgres text cannot hold")
        if self.chunk_key != chunk_key(self.accession_no, self.ordinal, self.text):
            raise ValueError("chunk_key is not sha256(accession_no, ordinal, text)")
        return self


class SidecarReport(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chunks: int
    tokens: int


class ChunkSidecar(BaseModel):
    """The fields the loader reads from <accession>.meta.json (the chunker writes more)."""

    model_config = ConfigDict(extra="ignore")

    cache_key: dict[str, str]
    report: SidecarReport


class DocumentRejectedError(Exception):
    """The document's files failed validation; nothing of it is written."""


@dataclass(frozen=True)
class ValidatedDocument:
    entry: ManifestEntry
    chunk_set_sha256: str
    chunker_version: str
    lines: list[ChunkLine]

    @property
    def tokens(self) -> int:
        return sum(line.token_count for line in self.lines)


def first_error(exc: ValidationError) -> str:
    """Field location and message only: never the input value (chunk text is untrusted)."""
    err = exc.errors(include_input=False, include_url=False)[0]
    where = ".".join(str(part) for part in err["loc"]) or "line"
    return f"{where}: {err['msg']}"


def parse_lines(body: bytes, entry: ManifestEntry) -> list[ChunkLine]:
    expected = (entry.accession_no, entry.cik, entry.company, entry.ticker, entry.year)
    lines: list[ChunkLine] = []
    for number, raw in enumerate(body.splitlines(), start=1):
        try:
            line = ChunkLine.model_validate_json(raw)
        except ValidationError as exc:
            raise DocumentRejectedError(f"line {number}: {first_error(exc)}") from None
        if (line.accession_no, line.cik, line.company, line.ticker, line.year) != expected:
            raise DocumentRejectedError(f"line {number}: filing fields differ from the manifest")
        if line.ordinal != number - 1:
            raise DocumentRejectedError(
                f"line {number}: ordinal {line.ordinal}, expected {number - 1}"
            )
        lines.append(line)
    if not lines:
        raise DocumentRejectedError("chunk file is empty")
    return lines


def read_sidecar(meta_path: Path) -> ChunkSidecar:
    if not meta_path.exists():
        raise DocumentRejectedError(f"no sidecar {meta_path.name}; run `chunk` first")
    try:
        return ChunkSidecar.model_validate_json(meta_path.read_bytes())
    except ValidationError as exc:
        raise DocumentRejectedError(f"sidecar: {first_error(exc)}") from None


def validate_document(entry: ManifestEntry, chunks_dir: Path, raw_dir: Path) -> ValidatedDocument:
    raw = raw_path(raw_dir, entry.cik, entry.accession_no, entry.primary_document)
    if not raw.exists():
        raise DocumentRejectedError("raw filing missing; run `download` first")
    if sha256_file(raw) != entry.sha256:
        raise DocumentRejectedError("raw filing sha256 does not match the manifest")
    jsonl, meta_path = output_path(chunks_dir, entry)
    if not jsonl.exists():
        raise DocumentRejectedError("no chunk file; run `chunk` first")
    sidecar = read_sidecar(meta_path)
    version = sidecar.cache_key.get("chunker_version")
    if version != CHUNKER_VERSION:
        raise DocumentRejectedError(
            f"chunk file made by {version!r}, this loader expects {CHUNKER_VERSION!r}; "
            "rerun `chunk`"
        )
    body = jsonl.read_bytes()
    lines = parse_lines(body, entry)
    doc = ValidatedDocument(entry, hashlib.sha256(body).hexdigest(), version, lines)
    if (sidecar.report.chunks, sidecar.report.tokens) != (len(lines), doc.tokens):
        raise DocumentRejectedError("chunk and token counts differ from the sidecar")
    return doc


def stray_chunk_files(chunks_dir: Path, manifest: Manifest) -> list[Path]:
    """JSONL files that belong to no manifest filing (their cik/accession path is unknown)."""
    expected = {output_path(chunks_dir, entry)[0] for entry in manifest.filings}
    return sorted(p for p in chunks_dir.glob("*/*.jsonl") if p not in expected)


# --- database ---------------------------------------------------------------------------------

DOCUMENT_COLUMNS = ("company", "cik", "year", "form", "source_url", "sha256")
CHUNK_COLUMNS = (
    "document_id",
    "tenant_id",
    "chunk_key",
    "ordinal",
    "section",
    "section_title",
    "part",
    "section_source",
    "section_evidence",
    "is_table",
    "is_pointer",
    "split_sentence",
    "row_as_text",
    "page",
    "token_count",
    "text",
)
COPY_CHUNKS = sql.SQL("COPY chunks ({}) FROM STDIN").format(
    sql.SQL(", ").join(sql.Identifier(c) for c in CHUNK_COLUMNS)
)
STORED_STATE = """
SELECT d.company, d.cik, d.year, d.form, d.source_url, d.sha256, d.chunk_set_sha256,
       d.chunker_version, (SELECT count(*) FROM chunks c WHERE c.document_id = d.id)
FROM documents d
WHERE d.tenant_id = %s AND d.accession_no = %s
"""
UPSERT_DOCUMENT = """
INSERT INTO documents (tenant_id, accession_no, company, cik, year, form, source_url, sha256,
                       chunk_set_sha256, chunker_version)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT ON CONSTRAINT documents_tenant_accession_key DO UPDATE SET
    company = EXCLUDED.company, cik = EXCLUDED.cik, year = EXCLUDED.year,
    form = EXCLUDED.form, source_url = EXCLUDED.source_url, sha256 = EXCLUDED.sha256,
    chunk_set_sha256 = EXCLUDED.chunk_set_sha256, chunker_version = EXCLUDED.chunker_version,
    ingested_at = now()
RETURNING id
"""


def connect(url: URL) -> psycopg.Connection:
    """Autocommit connection: every write happens inside an explicit conn.transaction()."""
    return psycopg.connect(
        host=url.host,
        port=url.port,
        user=url.username,
        password=url.password,
        dbname=url.database,
        connect_timeout=5,
        autocommit=True,
    )


def ensure_tenant(conn: psycopg.Connection, tenant: Tenant) -> uuid.UUID:
    """The tenant row for an allowlisted slug; created or renamed only when needed."""
    with conn.transaction():
        row = conn.execute(
            "SELECT id, name FROM tenants WHERE slug = %s", (tenant.slug,)
        ).fetchone()
        if row is None:
            row = conn.execute(
                "INSERT INTO tenants (slug, name) VALUES (%s, %s) RETURNING id, name",
                (tenant.slug, tenant.name),
            ).fetchone()
        elif row[1] != tenant.name:
            conn.execute("UPDATE tenants SET name = %s WHERE id = %s", (tenant.name, row[0]))
    assert row is not None
    return row[0]


def wanted_state(doc: ValidatedDocument) -> tuple[object, ...]:
    e = doc.entry
    return (
        e.company,
        e.cik,
        e.year,
        e.form,
        e.source_url,
        e.sha256,
        doc.chunk_set_sha256,
        doc.chunker_version,
        len(doc.lines),
    )


def is_unchanged(conn: psycopg.Connection, tenant_id: uuid.UUID, doc: ValidatedDocument) -> bool:
    """A plain SELECT (no FOR UPDATE: a row lock would itself write to the row)."""
    row = conn.execute(STORED_STATE, (tenant_id, doc.entry.accession_no)).fetchone()
    return row is not None and tuple(row) == wanted_state(doc)


def replace_document(
    conn: psycopg.Connection, tenant_id: uuid.UUID, doc: ValidatedDocument
) -> None:
    """Upsert the document and replace its whole chunk set, all in one transaction."""
    e = doc.entry
    with conn.transaction():
        row = conn.execute(
            UPSERT_DOCUMENT,
            (
                tenant_id,
                e.accession_no,
                e.company,
                e.cik,
                e.year,
                e.form,
                e.source_url,
                e.sha256,
                doc.chunk_set_sha256,
                doc.chunker_version,
            ),
        ).fetchone()
        assert row is not None
        document_id = row[0]
        conn.execute(
            "DELETE FROM chunks WHERE document_id = %s AND tenant_id = %s",
            (document_id, tenant_id),
        )
        with conn.cursor() as cur, cur.copy(COPY_CHUNKS) as copy:
            for line in doc.lines:
                copy.write_row(
                    (
                        document_id,
                        tenant_id,
                        line.chunk_key,
                        line.ordinal,
                        line.section,
                        line.section_title,
                        line.part,
                        line.section_source,
                        line.section_evidence,
                        line.is_table,
                        line.is_pointer,
                        line.split_sentence,
                        line.row_as_text,
                        line.page,
                        line.token_count,
                        line.text,
                    )
                )


def db_error(exc: psycopg.Error) -> str:
    """The primary message only: Postgres puts row VALUES in the detail, which we leave out."""
    primary = exc.diag.message_primary if exc.diag else None
    if not primary:  # connection errors: libpq's first line (it never contains the password)
        primary = (str(exc).strip().splitlines() or ["no message"])[0]
    return f"database: {type(exc).__name__}: {primary}"


# --- the run and its report -------------------------------------------------------------------


class FilingResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticker: str | None
    year: int | None
    accession_no: str
    action: Action
    chunks: int = 0
    tokens: int = 0
    reason: str | None = None


class LoadTotals(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filings: int
    written: int
    skipped: int
    rejected: int
    chunks_written: int
    tokens_written: int


class DatabaseTotals(BaseModel):
    """What the tenant has in Postgres after the run, plus whole-table sizes on disk."""

    model_config = ConfigDict(extra="forbid")

    documents: int
    chunks: int
    tokens: int
    documents_bytes: int
    chunks_bytes: int


class LoadReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant: str
    chunker_version: str
    wall_seconds: float
    peak_rss_mib: float
    totals: LoadTotals
    database: DatabaseTotals
    filings: list[FilingResult]


def load_one(
    conn: psycopg.Connection,
    tenant_id: uuid.UUID,
    entry: ManifestEntry,
    chunks_dir: Path,
    raw_dir: Path,
) -> FilingResult:
    base = {"ticker": entry.ticker, "year": entry.year, "accession_no": entry.accession_no}
    try:
        doc = validate_document(entry, chunks_dir, raw_dir)
    except DocumentRejectedError as exc:
        return FilingResult(**base, action="rejected", reason=str(exc))
    counts = {"chunks": len(doc.lines), "tokens": doc.tokens}
    try:
        if is_unchanged(conn, tenant_id, doc):
            return FilingResult(**base, action="skipped", **counts)
        replace_document(conn, tenant_id, doc)
    except psycopg.Error as exc:  # the transaction has rolled back: nothing of it is stored
        return FilingResult(**base, action="rejected", reason=db_error(exc), **counts)
    return FilingResult(**base, action="written", **counts)


def run_load(
    conn: psycopg.Connection,
    tenant_id: uuid.UUID,
    manifest: Manifest,
    chunks_dir: Path,
    raw_dir: Path,
) -> list[FilingResult]:
    results = [load_one(conn, tenant_id, e, chunks_dir, raw_dir) for e in manifest.filings]
    for stray in stray_chunk_files(chunks_dir, manifest):
        results.append(
            FilingResult(
                ticker=None,
                year=None,
                accession_no=stray.stem,
                action="rejected",
                reason=f"{stray.parent.name}/{stray.name} belongs to no manifest filing",
            )
        )
    return results


def database_totals(conn: psycopg.Connection, tenant_id: uuid.UUID) -> DatabaseTotals:
    row = conn.execute(
        "SELECT (SELECT count(*) FROM documents WHERE tenant_id = %(t)s),"
        " (SELECT count(*) FROM chunks WHERE tenant_id = %(t)s),"
        " (SELECT coalesce(sum(token_count), 0) FROM chunks WHERE tenant_id = %(t)s),"
        " pg_total_relation_size('documents'), pg_total_relation_size('chunks')",
        {"t": tenant_id},
    ).fetchone()
    assert row is not None
    keys = ("documents", "chunks", "tokens", "documents_bytes", "chunks_bytes")
    return DatabaseTotals(**dict(zip(keys, (int(v) for v in row), strict=True)))


def build_report(
    tenant: str,
    results: Sequence[FilingResult],
    database: DatabaseTotals,
    wall_seconds: float,
    peak_mib: float,
) -> LoadReport:
    written = [r for r in results if r.action == "written"]
    totals = LoadTotals(
        filings=len(results),
        written=len(written),
        skipped=sum(r.action == "skipped" for r in results),
        rejected=sum(r.action == "rejected" for r in results),
        chunks_written=sum(r.chunks for r in written),
        tokens_written=sum(r.tokens for r in written),
    )
    return LoadReport(
        tenant=tenant,
        chunker_version=CHUNKER_VERSION,
        wall_seconds=round(wall_seconds, 1),
        peak_rss_mib=round(peak_mib, 1),
        totals=totals,
        database=database,
        filings=list(results),
    )


def save_report(report: LoadReport, path: Path = REPORT_FILE) -> None:
    write_atomic(path, (report.model_dump_json(indent=1) + "\n").encode("utf-8"))


def summary(report: LoadReport) -> str:
    t, db = report.totals, report.database
    lines = [
        f"tenant {report.tenant}: {t.filings} filings: {t.written} written, {t.skipped} skipped,"
        f" {t.rejected} rejected",
        f"written: {t.chunks_written:,} chunks, {t.tokens_written:,} tokens",
        f"in Postgres for this tenant: {db.documents} documents, {db.chunks:,} chunks,"
        f" {db.tokens:,} tokens",
        f"table sizes: documents {db.documents_bytes / 2**20:.1f} MiB,"
        f" chunks {db.chunks_bytes / 2**20:.1f} MiB",
        f"wall {report.wall_seconds:.1f} s, peak memory {report.peak_rss_mib:.1f} MiB",
    ]
    lines += [
        f"REJECTED {r.ticker or '?'} {r.year or '?'} {r.accession_no}: {r.reason}"
        for r in report.filings
        if r.action == "rejected"
    ]
    return "\n".join(lines)


def main(
    argv: list[str] | None = None,
    *,
    tenants_file: Path = TENANTS_FILE,
    manifest_file: Path = MANIFEST_FILE,
    chunks_dir: Path = CHUNKS_DIR,
    raw_dir: Path = RAW_DIR,
    lock_dir: Path = PARSED_DIR,
    report_file: Path = REPORT_FILE,
    url: URL | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m warden.ingest.load",
        description="Load data/chunks/edgar into Postgres (documents + chunks) for one tenant.",
    )
    parser.add_argument("--tenant", required=True, help="a slug from config/tenants.toml")
    args = parser.parse_args(argv)
    try:
        # Checked before anything else: a refused slug never reaches the database.
        tenant = allowed_tenant(args.tenant, tenants_file)
        manifest = load_manifest(manifest_file)
        url = url or database_url()
    except (TenantNotAllowedError, DatabaseSettingsError, ValidationError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if manifest is None:
        print(f"ERROR: no manifest at {manifest_file}; run `download` first.", file=sys.stderr)
        return 2
    start = time.perf_counter()
    try:
        with parse_lock(lock_dir), connect(url) as conn:
            tenant_id = ensure_tenant(conn, tenant)
            results = run_load(conn, tenant_id, manifest, chunks_dir, raw_dir)
            database = database_totals(conn, tenant_id)
    except ParseLockedError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except psycopg.OperationalError as exc:
        print(f"ERROR: cannot use Postgres: {db_error(exc)}", file=sys.stderr)
        return 2
    report = build_report(
        tenant.slug, results, database, time.perf_counter() - start, peak_rss_mib()
    )
    save_report(report, report_file)
    print(summary(report))
    return 1 if report.totals.rejected else 0


if __name__ == "__main__":
    sys.exit(main())
