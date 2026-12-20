"""Phase 1 chunk-statistics report, computed from Postgres (P1.6).

    uv run python -m warden.ingest.stats --tenant firm-a

Postgres is the source of truth for "ingested", so every number comes from one READ ONLY
transaction there. Nothing is copied from the pipeline's own logs. The numbers are then
cross-checked against the manifest, chunk_report.json and parse_report.json. If any check
fails, the run exits 1 and writes nothing (fail closed). Outputs, both committed:

- evals/results/phase1-chunk-stats.json: sorted keys and no wall-clock timestamps, so two runs
  on the same data are byte-identical. It records the code commit, chunker version, tokenizer
  sha256 and config/chunking.toml sha256.
- docs/reports/phase1-chunk-statistics.md: rendered from that JSON, never edited by hand.

Companies are named by ticker, resolved from the CIK through config/corpus.toml (trusted
config), never from the free-text documents.company column. The tenant slug comes only from
--tenant and must be in config/tenants.toml (D-037).

Percentiles use the chunker's rule, ordered[round(q * (n - 1))], and the median is
statistics.median, so min/median/p95/max can be compared exactly with chunk_report.json.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import subprocess
import sys
import tomllib
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import yaml
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import URL

from warden.db.settings import DatabaseSettingsError, database_url
from warden.ingest.edgar import (
    CORPUS_FILE,
    MANIFEST_FILE,
    Manifest,
    load_corpus,
    load_manifest,
    write_atomic,
)
from warden.ingest.load import (
    REPORT_FILE as LOAD_REPORT_FILE,
)
from warden.ingest.load import (
    TENANTS_FILE,
    TenantNotAllowedError,
    allowed_tenant,
    db_error,
)

REPO = Path(__file__).resolve().parents[2]
CORPUS_REPORTS = REPO / "evals" / "datasets" / "corpus"
CHUNK_REPORT_FILE = CORPUS_REPORTS / "chunk_report.json"
PARSE_REPORT_FILE = CORPUS_REPORTS / "parse_report.json"
LITELLM_FILE = REPO / "config" / "litellm.yaml"
TOKENIZER_FILE = REPO / "config" / "tokenizer.toml"
CHUNKING_FILE = REPO / "config" / "chunking.toml"
STATS_JSON = REPO / "evals" / "results" / "phase1-chunk-stats.json"
STATS_MD = REPO / "docs" / "reports" / "phase1-chunk-statistics.md"
COMMAND = "uv run python -m warden.ingest.stats --tenant {tenant}"
# A committed record of the first full load, transcribed from its printed summary (PROGRESS P1.5).
FIRST_LOAD_FILE = REPO / "evals" / "results" / "phase1-load-first-run.json"
# Facts that change between runs (load reruns, autovacuum): git-ignored, never in the report.
RUN_LOG_FILE = REPO / "data" / "reports" / "stats_run.json"
CODE_PATHS = ("warden", "config", "evals/datasets/corpus")  # what the numbers depend on

BUCKETS: tuple[tuple[int, int], ...] = (
    (1, 32),
    (33, 64),
    (65, 128),
    (129, 256),
    (257, 384),
    (385, 448),
    (449, 512),
)
QUANTILES: tuple[tuple[str, float], ...] = (
    ("p5", 0.05),
    ("p25", 0.25),
    ("p75", 0.75),
    ("p95", 0.95),
    ("p99", 0.99),
)
TOP_K = (5, 8, 10)
LABELLED = ("heading", "page_xref", "text_fallback")
SOURCES = ("heading", "page_xref", "text_fallback", "front_matter", "unmapped")
ITEMS = (
    "1", "1A", "1B", "1C", "2", "3", "4", "5", "6", "7", "7A", "8",
    "9", "9A", "9B", "9C", "10", "11", "12", "13", "14", "15", "16",
)  # fmt: skip
PARTS = ("I", "II", "III", "IV")


class FirstLoad(BaseModel):
    """The first full load of a tenant, as recorded when it ran (a dated, sourced value)."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    date: str
    tenant: str
    filings: int
    written: int
    skipped: int
    rejected: int
    chunks: int
    tokens: int
    wall_seconds: float
    peak_rss_mib: float
    source: str
    note: str


def read_first_load(path: Path) -> FirstLoad | None:
    if not path.exists():
        return None
    return FirstLoad.model_validate_json(path.read_text(encoding="utf-8"))


def load_run_kind(totals: Mapping[str, int]) -> str:
    """Names a load run by what it did, so a skip-only rerun is never read as the load cost."""
    if totals["written"] == 0:
        return "rerun (nothing written)"
    if totals["written"] == totals["filings"]:
        return "full load"
    return f"partial load ({totals['written']} of {totals['filings']} written)"


class StatsMismatchError(RuntimeError):
    """The database disagrees with the manifest or a pipeline report: nothing is written."""


# --- pure maths (unit-tested) ------------------------------------------------------------------


def percentile(ordered: Sequence[int], q: float) -> int:
    """The chunker's rule (chunk.token_stats): the value at index round(q * (n - 1))."""
    if not ordered:
        raise ValueError("percentile of an empty list")
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def distribution(counts: Iterable[int]) -> dict[str, Any]:
    ordered = sorted(counts)
    if not ordered:  # every key present, so renderers never special-case an empty group
        keys = ("min", "max", "median", "mean", *(name for name, _ in QUANTILES))
        return {"count": 0, **dict.fromkeys(keys)}
    stats: dict[str, Any] = {
        "count": len(ordered),
        "min": ordered[0],
        "max": ordered[-1],
        "median": float(statistics.median(ordered)),
        "mean": round(sum(ordered) / len(ordered), 1),  # shown only to compare with the median
    }
    stats.update({name: percentile(ordered, q) for name, q in QUANTILES})
    return stats


def bucket_of(tokens: int) -> str:
    for low, high in BUCKETS:
        if low <= tokens <= high:
            return f"{low}-{high}"
    raise ValueError(f"token_count {tokens} is outside 1-512")


def histogram(counts: Iterable[int]) -> list[int]:
    """Chunks per fixed bucket, in BUCKETS order; every bucket present, even when empty. A list,
    not a dict: sorted JSON keys would put "129-256" before "33-64"."""
    tally = Counter(bucket_of(n) for n in counts)
    return [tally.get(f"{low}-{high}", 0) for low, high in BUCKETS]


def labelled_share(by_source: Mapping[str, int]) -> float | None:
    """(heading + page_xref + text_fallback) / chunks that are not front matter."""
    labelled = sum(by_source.get(s, 0) for s in LABELLED)
    body = labelled + by_source.get("unmapped", 0)
    return round(labelled / body, 4) if body else None


def page_coverage(pages: Iterable[int]) -> dict[str, int]:
    """First and last page, and how many pages in between no chunk starts on."""
    seen = set(pages)
    first, last = min(seen), max(seen)
    return {"min_page": first, "max_page": last, "gaps": (last - first + 1) - len(seen)}


def context_budget(num_ctx: int, p95: int, max_tokens: int) -> list[dict[str, int]]:
    rows = []
    for k in TOP_K:
        rows.append(
            {
                "k": k,
                "p95_total": k * p95,
                "left_after_p95": num_ctx - k * p95,
                "max_total": k * max_tokens,
                "left_after_max": num_ctx - k * max_tokens,
            }
        )
    return rows


def ticker_by_cik(corpus_file: Path = CORPUS_FILE) -> dict[str, str]:
    companies = load_corpus(corpus_file)
    mapping = {c.cik: c.ticker for c in companies if c.cik}
    if len(mapping) != len(companies):
        raise ValueError(f"{corpus_file.name}: every company needs a unique CIK")
    return mapping


def sha256_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- configuration and provenance --------------------------------------------------------------


def reader_settings(litellm_file: Path = LITELLM_FILE) -> dict[str, Any]:
    """num_ctx (and the thinking setting) of the `reader` alias, read from the proxy config."""
    config = yaml.safe_load(litellm_file.read_text(encoding="utf-8"))
    for entry in config.get("model_list", []):
        if entry.get("model_name") == "reader":
            params = entry.get("litellm_params", {})
            num_ctx = params.get("num_ctx")
            if not isinstance(num_ctx, int):
                raise ValueError(f"{litellm_file.name}: reader has no integer num_ctx")
            return {
                "model": params.get("model"),
                "num_ctx": num_ctx,
                "reasoning_effort": params.get("reasoning_effort"),
            }
    raise ValueError(f"{litellm_file.name}: no model_name 'reader'")


def code_commit(paths: Sequence[str] = CODE_PATHS) -> str:
    """The last commit that changed what these numbers depend on, '+dirty' if uncommitted
    changes exist there. Report commits don't touch these paths, so a rerun is stable."""
    git = ["git", "-C", str(REPO)]
    commit = subprocess.run(  # fixed argument list, no shell
        [*git, "log", "-1", "--format=%H", "--", *paths],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    dirty = subprocess.run(
        [*git, "status", "--porcelain", "--", *paths],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return f"{commit}+dirty" if dirty else commit


def provenance(tenant: str, commit: str) -> dict[str, Any]:
    with TOKENIZER_FILE.open("rb") as fh:
        tok = tomllib.load(fh)["tokenizer"]
    return {
        "tenant": tenant,
        "code_commit": commit,
        # Nested, with a plain "sha256" key: a public file hash next to a key named
        # "tokenizer_sha256" trips gitleaks' generic-api-key rule (a false positive).
        "tokenizer": {"id": f"{tok['repo']}@{tok['revision']}", "sha256": tok["sha256"]},
        "chunking_config_sha256": sha256_bytes(CHUNKING_FILE),
        "chunk_report_sha256": sha256_bytes(CHUNK_REPORT_FILE),
        "parse_report_sha256": sha256_bytes(PARSE_REPORT_FILE),
        "model_call": "none (statistics only; no model, quantisation or prompt involved)",
    }


# --- reading the database (one READ ONLY transaction) ------------------------------------------

CHUNK_ROWS = """
SELECT d.cik, d.year, d.accession_no, c.ordinal, c.section, c.part, c.section_source,
       c.is_table, c.is_pointer, c.split_sentence, c.row_as_text, c.token_count, c.page,
       c.text ~ '^[a-z]' AS starts_lower,
       c.text ILIKE '%%operational risk%%' AS mentions_operational_risk,
       c.embedding IS NOT NULL AS embedded
FROM chunks c
JOIN documents d ON d.id = c.document_id AND d.tenant_id = c.tenant_id
JOIN tenants t ON t.id = d.tenant_id
WHERE t.slug = %s
ORDER BY d.accession_no, c.ordinal
"""
DOCUMENT_ROWS = """
SELECT d.accession_no, d.cik, d.year, d.chunker_version
FROM documents d JOIN tenants t ON t.id = d.tenant_id
WHERE t.slug = %s ORDER BY d.accession_no
"""
INDEX_METHODS = """
SELECT tbl.relname, am.amname, count(*)
FROM pg_index i
JOIN pg_class ix ON ix.oid = i.indexrelid
JOIN pg_class tbl ON tbl.oid = i.indrelid
JOIN pg_am am ON am.oid = ix.relam
WHERE tbl.relname IN ('documents', 'chunks') AND tbl.relnamespace = 'public'::regnamespace
GROUP BY 1, 2 ORDER BY 1, 2
"""
TABLE_FACTS = """
SELECT relname, relrowsecurity, pg_get_userbyid(relowner) = current_user,
       pg_total_relation_size(oid)
FROM pg_class
WHERE relname IN ('documents', 'chunks') AND relnamespace = 'public'::regnamespace
ORDER BY relname
"""


@dataclass(frozen=True)
class ChunkRow:
    cik: str
    year: int
    accession_no: str
    ordinal: int
    section: str | None
    part: str | None
    section_source: str
    is_table: bool
    is_pointer: bool
    split_sentence: bool
    row_as_text: bool
    token_count: int
    page: int
    starts_lower: bool
    mentions_operational_risk: bool
    embedded: bool


@dataclass(frozen=True)
class DatabaseSnapshot:
    chunks: list[ChunkRow]
    documents: list[tuple[str, str, int, str | None]]
    index_methods: list[tuple[str, str, int]]
    tables: list[tuple[str, bool, bool, int]]
    tenants: int


def connect_read_only(url: URL) -> psycopg.Connection:
    """Every transaction on this connection is READ ONLY: a write fails in Postgres itself."""
    conn = psycopg.connect(
        host=url.host,
        port=url.port,
        user=url.username,
        password=url.password,
        dbname=url.database,
        connect_timeout=5,
    )
    conn.read_only = True
    return conn


def read_snapshot(conn: psycopg.Connection, tenant: str) -> DatabaseSnapshot:
    """All reads in one transaction, so every number describes the same moment."""
    with conn.transaction():
        chunks = [ChunkRow(*row) for row in conn.execute(CHUNK_ROWS, (tenant,)).fetchall()]
        documents = [tuple(r) for r in conn.execute(DOCUMENT_ROWS, (tenant,)).fetchall()]
        methods = [tuple(r) for r in conn.execute(INDEX_METHODS).fetchall()]
        tables = [tuple(r) for r in conn.execute(TABLE_FACTS).fetchall()]
        tenants_row = conn.execute("SELECT count(*) FROM tenants").fetchone()
    return DatabaseSnapshot(
        chunks=chunks,
        documents=documents,  # type: ignore[arg-type]
        index_methods=methods,  # type: ignore[arg-type]
        tables=tables,  # type: ignore[arg-type]
        tenants=int(tenants_row[0]) if tenants_row else 0,
    )


# --- building the report -----------------------------------------------------------------------


def sum_tokens(rows: Iterable[ChunkRow]) -> int:
    return sum(r.token_count for r in rows)


def source_counts(rows: Iterable[ChunkRow]) -> dict[str, int]:
    tally = Counter(r.section_source for r in rows)
    return {s: tally.get(s, 0) for s in SOURCES}


def filing_label(tickers: Mapping[str, str], cik: str, year: int) -> str:
    return f"{tickers[cik]} {year}"


FilingKey = tuple[str, int, str]  # (ticker, year, accession_no): sorts by ticker, then year


def filing_key(r: ChunkRow, tickers: Mapping[str, str]) -> FilingKey:
    """A filing is its accession number; ticker and year lead only so tables sort nicely."""
    return (tickers[r.cik], r.year, r.accession_no)


def corpus_section(rows: list[ChunkRow], tickers: Mapping[str, str]) -> dict[str, Any]:
    by_filing: dict[FilingKey, list[ChunkRow]] = defaultdict(list)
    for r in rows:
        by_filing[filing_key(r, tickers)].append(r)
    tables = [r for r in rows if r.is_table]
    prose = [r for r in rows if not r.is_table]
    return {
        "filings": len(by_filing),
        "chunks": len(rows),
        "tokens": sum_tokens(rows),
        "tables": {"chunks": len(tables), "tokens": sum_tokens(tables)},
        "prose": {"chunks": len(prose), "tokens": sum_tokens(prose)},
        "by_filing": [
            {
                "ticker": ticker,
                "year": year,
                "accession_no": accession,
                "chunks": len(group),
                "tokens": sum_tokens(group),
                "median_tokens": float(statistics.median(r.token_count for r in group)),
            }
            for (ticker, year, accession), group in sorted(by_filing.items())
        ],
    }


def tokens_section(rows: list[ChunkRow]) -> dict[str, Any]:
    groups = {
        "all": [r.token_count for r in rows],
        "prose": [r.token_count for r in rows if not r.is_table],
        "tables": [r.token_count for r in rows if r.is_table],
    }
    bars = {name: histogram(counts) for name, counts in groups.items()}
    return {
        "distribution": {name: distribution(counts) for name, counts in groups.items()},
        "histogram": [
            {"bucket": f"{low}-{high}", **{name: bars[name][i] for name in groups}}
            for i, (low, high) in enumerate(BUCKETS)
        ],
    }


def sections_section(rows: list[ChunkRow]) -> dict[str, Any]:
    by_item: dict[str, list[ChunkRow]] = defaultdict(list)
    by_part: dict[str, list[ChunkRow]] = defaultdict(list)
    for r in rows:
        by_item[r.section or "none"].append(r)
        by_part[r.part or "none"].append(r)
    unknown = sorted(set(by_item) - {*ITEMS, "none"})
    if unknown:
        raise StatsMismatchError(f"unexpected Item labels in the database: {unknown}")
    return {
        "by_item": [
            {"item": item, "chunks": len(by_item[item]), "tokens": sum_tokens(by_item[item])}
            for item in (*ITEMS, "none")
        ],
        "by_part": [
            {"part": part, "chunks": len(by_part[part]), "tokens": sum_tokens(by_part[part])}
            for part in (*PARTS, "none")
        ],
    }


def labels_section(rows: list[ChunkRow], tickers: Mapping[str, str]) -> dict[str, Any]:
    per_ticker: dict[str, list[ChunkRow]] = defaultdict(list)
    for r in rows:
        per_ticker[tickers[r.cik]].append(r)
    overall = source_counts(rows)
    return {
        "overall": {"by_source": overall, "labelled_share": labelled_share(overall)},
        "by_ticker": [
            {
                "ticker": ticker,
                "by_source": (counts := source_counts(group)),
                "labelled_share": labelled_share(counts),
            }
            for ticker, group in sorted(per_ticker.items())
        ],
    }


def flags_section(rows: list[ChunkRow], tickers: Mapping[str, str]) -> dict[str, Any]:
    pages: dict[FilingKey, list[int]] = defaultdict(list)
    for r in rows:
        pages[filing_key(r, tickers)].append(r.page)
    return {
        "pointer_chunks": sum(r.is_pointer for r in rows),
        "split_sentence": sum(r.split_sentence for r in rows),
        "row_as_text": sum(r.row_as_text for r in rows),
        "starts_lowercase": sum(r.starts_lower for r in rows),
        "embedded": sum(r.embedded for r in rows),
        "pages": [
            {"ticker": ticker, "year": year, "accession_no": acc, **page_coverage(found)}
            for (ticker, year, acc), found in sorted(pages.items())
        ],
    }


def budget_section(reader: Mapping[str, Any], p95: int, max_tokens: int) -> dict[str, Any]:
    return {
        "source": "config/litellm.yaml, model_name reader",
        "reader_model": reader["model"],
        "num_ctx": reader["num_ctx"],
        "reasoning_effort": reader["reasoning_effort"],
        "p95_tokens": p95,
        "max_tokens": max_tokens,
        "rows": context_budget(reader["num_ctx"], p95, max_tokens),
        "notes": [
            "Chunk sizes are BGE-M3 tokens; Qwen3 counts the same text with its own tokenizer,"
            " so these totals are an estimate of the reader's share, not an exact count.",
            "num_ctx holds everything in one call: system prompt, question, retrieved chunks,"
            " the answer and, when thinking is on, Qwen3's thinking tokens. The reader runs with"
            " reasoning_effort 'none' (thinking off); turning thinking on spends the same"
            " budget.",
        ],
    }


def per_year(
    rows: Iterable[ChunkRow], tickers: Mapping[str, str], keep: Any
) -> list[dict[str, Any]]:
    """Chunks, tokens and page range per filing, for the rows `keep` selects."""
    groups: dict[FilingKey, list[ChunkRow]] = defaultdict(list)
    totals: Counter[FilingKey] = Counter()
    for r in rows:
        totals[filing_key(r, tickers)] += 1
        if keep(r):
            groups[filing_key(r, tickers)].append(r)
    return [
        {
            "ticker": ticker,
            "year": year,
            "accession_no": accession,
            "chunks": len(group),
            "tokens": sum_tokens(group),
            "share_of_filing": round(len(group) / totals[(ticker, year, accession)], 4),
            "pages": f"{min(r.page for r in group)}-{max(r.page for r in group)}",
            "mentions_operational_risk": sum(r.mentions_operational_risk for r in group),
        }
        for (ticker, year, accession), group in sorted(groups.items())
    ]


def weak_section(
    snap: DatabaseSnapshot, tickers: Mapping[str, str], parse_report: Mapping[str, Any]
) -> dict[str, Any]:
    rows = snap.chunks
    methods = {f"{table}:{method}": count for table, method, count in snap.index_methods}
    tables = {name: {"rls": rls, "owner_connected": owner} for name, rls, owner, _ in snap.tables}
    return {
        "unmapped": per_year(rows, tickers, lambda r: r.section_source == "unmapped"),
        "text_fallback": per_year(rows, tickers, lambda r: r.section_source == "text_fallback"),
        "item_1c_by_page_xref": per_year(
            rows, tickers, lambda r: r.section == "1C" and r.section_source == "page_xref"
        ),
        "parse_missing_key_items": parse_report["totals"]["missing_key_items"],
        "index_methods": methods,
        "embedded_chunks": sum(r.embedded for r in rows),
        "tables": tables,
        "tenants": snap.tenants,
    }


def pipeline_section(
    parse_report: Mapping[str, Any],
    chunk_report: Mapping[str, Any],
    first_load: FirstLoad | None,
) -> dict[str, Any]:
    p, c = parse_report["totals"], chunk_report["totals"]
    return {
        "parse": {
            "filings": p["filings"],
            "ok": p["ok"],
            "failed": p["failed"],
            "complete_key_items": p["complete_key_items"],
            "total_parse_seconds": p["total_parse_seconds"],
            "max_parse_seconds": p["max_parse_seconds"],
            "max_peak_mib": p["max_peak_mib"],
            "docling_version": parse_report["docling_version"],
        },
        "chunk": {
            "footers_removed": c["footers_removed"],
            "continuations_joined": c["continuations_joined"],
            "chunker_version": chunk_report["chunker_version"],
            "timings": None,
            "timings_note": "chunk_report.json holds no timings by design (D-033): a rerun"
            " rewrites the same file. Measured runs are recorded in docs/PROGRESS.md.",
        },
        "load_first_full_run": first_load.model_dump() if first_load else None,
        "load_note": "The load cost is the first full load, recorded when it ran"
        " (evals/results/phase1-load-first-run.json; source given in the row). Later load"
        " runs and on-disk table sizes change from run to run (skip-only reruns, autovacuum),"
        " so they are not in this report: each stats run writes them, with the time, to"
        " data/reports/stats_run.json (git-ignored).",
    }


# --- cross-checks (fail closed) ----------------------------------------------------------------


def cross_check(
    snap: DatabaseSnapshot,
    manifest: Manifest,
    chunk_report: Mapping[str, Any],
    parse_report: Mapping[str, Any],
) -> list[str]:
    """Every check that passed; raises StatsMismatchError listing every one that failed."""
    failures: list[str] = []
    passed: list[str] = []

    def check(name: str, got: object, want: object) -> None:
        if got == want:
            passed.append(name)
        else:
            failures.append(f"{name}: database {got!r}, expected {want!r}")

    rows = snap.chunks
    db_accessions = {d[0] for d in snap.documents}
    manifest_accessions = {e.accession_no for e in manifest.filings}
    check("documents = manifest filings", len(snap.documents), len(manifest.filings))
    check("manifest accessions all in documents", sorted(manifest_accessions - db_accessions), [])
    check("no documents outside the manifest", sorted(db_accessions - manifest_accessions), [])
    check(
        "chunker_version of every document",
        sorted({d[3] for d in snap.documents}),
        [chunk_report["chunker_version"]],
    )
    totals = chunk_report["totals"]
    check("chunks = chunk_report", len(rows), totals["chunks"])
    check("tokens = chunk_report", sum_tokens(rows), totals["tokens"])
    check("section_source counts = chunk_report", source_counts(rows), totals["by_source"])
    dist = distribution(r.token_count for r in rows)
    check(
        "token min/median/p95/max = chunk_report",
        {k: dist.get(k) for k in ("min", "median", "p95", "max")},
        {k: totals["token_stats"][k] for k in ("min", "median", "p95", "max")},
    )
    by_accession: dict[str, list[ChunkRow]] = defaultdict(list)
    for r in rows:
        by_accession[r.accession_no].append(r)
    differ = []
    for filing in chunk_report["filings"]:
        group = by_accession.get(filing["accession_no"], [])
        got = (len(group), sum_tokens(group), source_counts(group))
        if got != (filing["chunks"], filing["tokens"], filing["by_source"]):
            differ.append(filing["accession_no"])
    check("per-filing chunks/tokens/section_source = chunk_report", differ, [])
    parsed = {f["accession_no"] for f in parse_report["filings"] if f["status"] == "ok"}
    check("parse_report ok filings = manifest", sorted(parsed ^ manifest_accessions), [])
    if failures:
        raise StatsMismatchError("; ".join(failures))
    return passed


def check_first_load(first: FirstLoad, snap: DatabaseSnapshot, tenant: str) -> str:
    """The recorded first load must describe the data that is in the database now."""
    name = "first full load record = database (tenant, filings, chunks, tokens)"
    want = (tenant, len(snap.documents), len(snap.chunks), sum_tokens(snap.chunks))
    got = (first.tenant, first.filings, first.chunks, first.tokens)
    if got != want or first.written != first.filings:
        raise StatsMismatchError(f"{name}: record {got}, database {want}")
    return name


def run_log(
    snap: DatabaseSnapshot, tenant: str, load_report: Mapping[str, Any] | None, measured_at: str
) -> dict[str, Any]:
    """What changes between runs: kept out of the committed report, written git-ignored."""
    last = None
    if load_report is not None:
        t = load_report["totals"]
        last = {
            "kind": load_run_kind(t),
            "written": t["written"],
            "skipped": t["skipped"],
            "rejected": t["rejected"],
            "wall_seconds": load_report["wall_seconds"],
            "peak_rss_mib": load_report["peak_rss_mib"],
        }
    return {
        "measured_at": measured_at,
        "tenant": tenant,
        "table_bytes": {name: size for name, _, _, size in snap.tables},
        "table_bytes_note": "pg_total_relation_size (with TOAST and indexes)",
        "last_load_run": last,
        "last_load_run_source": "data/reports/load_report.json",
    }


# --- the report and its Markdown ---------------------------------------------------------------


def build_report(
    snap: DatabaseSnapshot,
    *,
    tenant: str,
    commit: str,
    manifest: Manifest,
    tickers: Mapping[str, str],
    chunk_report: Mapping[str, Any],
    parse_report: Mapping[str, Any],
    first_load: FirstLoad | None,
    reader: Mapping[str, Any],
) -> dict[str, Any]:
    unknown = sorted({r.cik for r in snap.chunks} - set(tickers))
    if unknown:
        raise StatsMismatchError(f"CIKs not in config/corpus.toml: {unknown}")
    passed = cross_check(snap, manifest, chunk_report, parse_report)
    if first_load is not None:
        passed.append(check_first_load(first_load, snap, tenant))
    tokens = tokens_section(snap.chunks)
    all_tokens = tokens["distribution"]["all"]
    return {
        "about": {
            "description": "Warden Phase 1 chunk statistics, computed from Postgres and"
            " cross-checked against the manifest, chunk_report.json and parse_report.json.",
            "command": COMMAND.format(tenant=tenant),
            "percentile_method": "value at index round(q * (n - 1)) of the sorted token"
            " counts (the chunker's rule); median is statistics.median",
            "token_ruler": "BGE-M3 tokenizer (the embedding model's own)",
        },
        "provenance": provenance(tenant, commit),
        "cross_checks_passed": passed,
        "corpus": corpus_section(snap.chunks, tickers),
        "tokens": tokens,
        "sections": sections_section(snap.chunks),
        "labels": labels_section(snap.chunks, tickers),
        "flags": flags_section(snap.chunks, tickers),
        "context_budget": budget_section(reader, all_tokens["p95"], all_tokens["max"]),
        "pipeline": pipeline_section(parse_report, chunk_report, first_load),
        "weak": weak_section(snap, tickers, parse_report),
    }


def dumps(report: Mapping[str, Any]) -> str:
    return json.dumps(report, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def fmt(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.1f}"
    return "n/a" if value is None else str(value)


def pct(share: float | None) -> str:
    return "n/a" if share is None else f"{share * 100:.1f}%"


def table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |", "|" + " --- |" * len(headers)]
    out += ["| " + " | ".join(fmt(v) if not isinstance(v, str) else v for v in row) + " |"
            for row in rows]  # fmt: skip
    return out


def render_markdown(report: Mapping[str, Any]) -> str:
    """The human-readable report, from the JSON alone: same JSON in, same bytes out."""
    prov, corpus, tok = report["provenance"], report["corpus"], report["tokens"]
    sec, lab, flags = report["sections"], report["labels"], report["flags"]
    budget, pipe, weak = report["context_budget"], report["pipeline"], report["weak"]
    dist = tok["distribution"]
    md: list[str] = [
        "# Phase 1 chunk statistics",
        "",
        "<!-- GENERATED FILE: do not edit by hand. -->",
        f"> Generated by `{report['about']['command']}` from"
        " `evals/results/phase1-chunk-stats.json`. Do not edit by hand: change the generator"
        " (`warden/ingest/stats.py`) and run it again.",
        "",
        f"Tenant `{prov['tenant']}`; code commit `{prov['code_commit']}`; tokenizer"
        f" `{prov['tokenizer']['id']}` (sha256 `{prov['tokenizer']['sha256']}`);"
        f" `config/chunking.toml` sha256 `{prov['chunking_config_sha256']}`;"
        f" chunker `{pipe['chunk']['chunker_version']}`. Numbers come from Postgres in one"
        " read-only transaction. All cross-checks passed:",
        "",
        *[f"- {name}" for name in report["cross_checks_passed"]],
        "",
        "## 1. Corpus",
        "",
        *table(
            ("", "Chunks", "Tokens"),
            [
                ("All", corpus["chunks"], corpus["tokens"]),
                ("Prose", corpus["prose"]["chunks"], corpus["prose"]["tokens"]),
                ("Tables", corpus["tables"]["chunks"], corpus["tables"]["tokens"]),
            ],
        ),
        "",
        f"{corpus['filings']} filings. Per filing:",
        "",
        *table(
            ("Ticker", "Year", "Chunks", "Tokens", "Median tokens"),
            [
                (f["ticker"], str(f["year"]), f["chunks"], f["tokens"], f["median_tokens"])
                for f in corpus["by_filing"]
            ],
        ),
        "",
        "## 2. Token distribution (BGE-M3 tokens per chunk)",
        "",
        *table(
            ("", "Min", "p5", "p25", "Median", "p75", "p95", "p99", "Max", "Mean"),
            [
                (
                    name,
                    *(d[k] for k in ("min", "p5", "p25", "median", "p75", "p95", "p99")),
                    d["max"],
                    d["mean"],
                )
                for name, d in dist.items()
            ],
        ),  # fmt: skip
        "",
        f"Percentiles: {report['about']['percentile_method']}.",
        "",
        *table(
            ("Tokens", "All", "Prose", "Tables"),
            [(row["bucket"], row["all"], row["prose"], row["tables"]) for row in tok["histogram"]],
        ),  # fmt: skip
        "",
        "## 3. Sections",
        "",
        *table(
            ("Item", "Chunks", "Tokens"),
            [(s["item"], s["chunks"], s["tokens"]) for s in sec["by_item"]],
        ),
        "",
        *table(
            ("Part", "Chunks", "Tokens"),
            [(s["part"], s["chunks"], s["tokens"]) for s in sec["by_part"]],
        ),
        "",
        "`none`: front matter and unmapped chunks, which have no Item by design.",
        "",
        "## 4. Label provenance",
        "",
        "Labelled share = (heading + page_xref + text_fallback) / chunks that are not front"
        " matter.",
        "",
        *table(
            ("Ticker", *SOURCES, "Labelled share"),
            [
                *[
                    (t["ticker"], *(t["by_source"][s] for s in SOURCES), pct(t["labelled_share"]))
                    for t in lab["by_ticker"]
                ],
                (
                    "**All**",
                    *(lab["overall"]["by_source"][s] for s in SOURCES),
                    pct(lab["overall"]["labelled_share"]),
                ),
            ],
        ),
        "",
        "## 5. Flags and page coverage",
        "",
        *table(
            ("Flag", "Chunks"),
            [
                ("Pointer chunks", flags["pointer_chunks"]),
                ("Split sentence (one sentence over 512 tokens)", flags["split_sentence"]),
                ("Table row written as text", flags["row_as_text"]),
                ("Starts with a lower-case letter", flags["starts_lowercase"]),
                ("Embedded (Phase 2)", flags["embedded"]),
            ],
        ),
        "",
        "Pages: first and last page a chunk starts on, and how many pages in between no chunk"
        " starts on (a long table or paragraph can cover a page without starting on it).",
        "",
        *table(
            ("Ticker", "Year", "First page", "Last page", "Pages with no chunk start"),
            [
                (p["ticker"], str(p["year"]), p["min_page"], p["max_page"], p["gaps"])
                for p in flags["pages"]
            ],
        ),
        "",
        "## 6. Context budget",
        "",
        f"Reader `{budget['reader_model']}`, num_ctx {fmt(budget['num_ctx'])} (from"
        f" {budget['source']}); reasoning_effort `{budget['reasoning_effort']}`. Chunk p95"
        f" {budget['p95_tokens']} tokens, max {budget['max_tokens']}.",
        "",
        *table(
            ("Top k", "k x p95", "Left for prompt, question, answer", "k x max", "Left (worst)"),
            [
                (
                    str(r["k"]),
                    r["p95_total"],
                    r["left_after_p95"],
                    r["max_total"],
                    r["left_after_max"],
                )
                for r in budget["rows"]
            ],
        ),  # fmt: skip
        "",
        *[f"- {note}" for note in budget["notes"]],
        "",
        "## 7. Pipeline facts (from the pipeline's reports)",
        "",
        *table(
            ("Fact", "Value"),
            [
                (
                    "Parsed (parse_report.json)",
                    f"{pipe['parse']['ok']}/{pipe['parse']['filings']}"
                    f" ok, {pipe['parse']['failed']} failed",
                ),
                ("Filings with every key Item as a heading", pipe["parse"]["complete_key_items"]),
                ("Total parse time (s)", pipe["parse"]["total_parse_seconds"]),
                ("Slowest parse (s)", pipe["parse"]["max_parse_seconds"]),
                ("Worst parse peak memory (MiB)", pipe["parse"]["max_peak_mib"]),
                ("Footer lines removed (chunk_report.json)", pipe["chunk"]["footers_removed"]),
                ("Page-split paragraphs rejoined", pipe["chunk"]["continuations_joined"]),
                ("Chunking timings", pipe["chunk"]["timings_note"]),
                load_row(pipe["load_first_full_run"]),
            ],
        ),  # fmt: skip
        "",
        pipe["load_note"],
        "",
        *weak_markdown(weak),
    ]
    return "\n".join(md) + "\n"


def load_row(first: Mapping[str, Any] | None) -> tuple[str, str]:
    if first is None:
        return ("First full load", "not recorded (no evals/results/phase1-load-first-run.json)")
    return (
        f"First full load ({first['date']}; source: {first['source']})",
        f"{first['written']} written, {first['skipped']} skipped, {first['rejected']} rejected;"
        f" {first['chunks']:,} chunks, {first['tokens']:,} tokens;"
        f" wall {fmt(first['wall_seconds'])} s, peak {fmt(first['peak_rss_mib'])} MiB",
    )


def weak_rows(rows: list[Mapping[str, Any]], with_op_risk: bool = False) -> list[str]:
    headers = ["Ticker", "Year", "Chunks", "Tokens", "Share of filing", "Pages"]
    if with_op_risk:
        headers.append("Mention 'operational risk'")
    return table(
        headers,
        [
            (r["ticker"], str(r["year"]), r["chunks"], r["tokens"], pct(r["share_of_filing"]),
             r["pages"], *([r["mentions_operational_risk"]] if with_op_risk else []))
            for r in rows
        ],
    )  # fmt: skip


def weak_markdown(weak: Mapping[str, Any]) -> list[str]:
    methods = ", ".join(f"{k} x{v}" for k, v in sorted(weak["index_methods"].items()))
    tables = weak["tables"]
    rls = ", ".join(f"{name}: {fmt(t['rls'])}" for name, t in sorted(tables.items()))
    owner = all(t["owner_connected"] for t in tables.values())
    return [
        "## 8. Where the corpus is weak",
        "",
        "### Unmapped text (no Item label; retrievable, but not by an Item filter)",
        "",
        "Integrated annual reports put MD&A and the statements after the last Item heading."
        " JPM's pointers state page ranges, which recover most of it (`page_xref`); what is"
        " left (exhibit list, which is really Item 15, selected data, supplementary"
        " information, glossary) stays unmapped. XOM's pointers name a section by title"
        ' ("the section entitled ..."), which gives a start but no end, so its whole'
        " Financial Section stays unmapped (D-030, D-031).",
        "",
        *weak_rows(weak["unmapped"]),
        "",
        "### Text fallback (Item found from a plain line, not a heading)",
        "",
        "Docling did not mark these Items as headings (parse_report.json missing key Items:"
        f" {', '.join(weak['parse_missing_key_items']) or 'none'}); a single plain"
        " 'Item 8.' line placed them (D-030).",
        "",
        *weak_rows(weak["text_fallback"]),
        "",
        "### Item 1C labelled by page cross-reference (narrowest range wins)",
        "",
        "These pages are labelled 1C because Item 1C's pointer gives the narrowest range, but"
        " they are JPM's whole Operational Risk Management section; the last column counts"
        " the chunks that mention 'operational risk'. An Item 7 filter misses them until a"
        " secondary label exists (D-039).",
        "",
        *weak_rows(weak["item_1c_by_page_xref"], with_op_risk=True),
        "",
        "### Not built yet",
        "",
        f"- Search indexes: index methods on documents/chunks are {methods}. No GIN on"
        f" `chunks.tsv`, no HNSW on `embedding`; {fmt(weak['embedded_chunks'])} chunks are"
        " embedded. Phase 2 adds both indexes and the embeddings.",
        f"- Row-Level Security enabled: {rls}. The generator connected as the table owner:"
        f" {fmt(owner)}. RLS and a non-owner app role arrive in Phase 3 (D-038).",
        f"- Tenants in the database: {fmt(weak['tenants'])}. Whether the second firm gets all"
        " 50 filings or a split is open until Phase 3 (D-037).",
    ]


def render_outputs(report: Mapping[str, Any]) -> tuple[bytes, bytes]:
    """Both files' bytes. The Markdown is rendered from the JSON text, not from the in-memory
    objects, so it can only show what the JSON holds."""
    body = dumps(report)
    return body.encode("utf-8"), render_markdown(json.loads(body)).encode("utf-8")


def write_outputs(report: Mapping[str, Any], json_file: Path, md_file: Path) -> None:
    json_bytes, md_bytes = render_outputs(report)  # any rendering error: nothing written
    write_atomic(json_file, json_bytes)
    write_atomic(md_file, md_bytes)


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def main(
    argv: list[str] | None = None,
    *,
    tenants_file: Path = TENANTS_FILE,
    manifest_file: Path = MANIFEST_FILE,
    corpus_file: Path = CORPUS_FILE,
    chunk_report_file: Path = CHUNK_REPORT_FILE,
    parse_report_file: Path = PARSE_REPORT_FILE,
    load_report_file: Path = LOAD_REPORT_FILE,
    first_load_file: Path = FIRST_LOAD_FILE,
    run_log_file: Path = RUN_LOG_FILE,
    litellm_file: Path = LITELLM_FILE,
    json_file: Path = STATS_JSON,
    md_file: Path = STATS_MD,
    url: URL | None = None,
    commit: str | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m warden.ingest.stats",
        description="Write the Phase 1 chunk-statistics report from Postgres (read-only).",
    )
    parser.add_argument("--tenant", required=True, help="a slug from config/tenants.toml")
    args = parser.parse_args(argv)
    try:
        tenant = allowed_tenant(args.tenant, tenants_file)  # before any connection
        manifest = load_manifest(manifest_file)
        if manifest is None:
            raise FileNotFoundError(f"no manifest at {manifest_file}")
        tickers = ticker_by_cik(corpus_file)
        chunk_report = read_json(chunk_report_file)
        parse_report = read_json(parse_report_file)
        load_report = read_json(load_report_file) if load_report_file.exists() else None
        first_load = read_first_load(first_load_file)
        reader = reader_settings(litellm_file)
        commit = commit or code_commit()
        url = url or database_url()
    except (
        TenantNotAllowedError,
        DatabaseSettingsError,
        ValidationError,
        ValueError,
        OSError,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    try:
        with connect_read_only(url) as conn:
            snap = read_snapshot(conn, tenant.slug)
    except psycopg.Error as exc:
        print(f"ERROR: cannot read Postgres: {db_error(exc)}", file=sys.stderr)
        return 2
    try:
        report = build_report(
            snap,
            tenant=tenant.slug,
            commit=commit,
            manifest=manifest,
            tickers=tickers,
            chunk_report=chunk_report,
            parse_report=parse_report,
            first_load=first_load,
            reader=reader,
        )
        json_bytes, md_bytes = render_outputs(report)
        log = run_log(
            snap, tenant.slug, load_report, datetime.now(UTC).isoformat(timespec="seconds")
        )
    except (StatsMismatchError, KeyError, ValueError, TypeError) as exc:
        print(f"ERROR: nothing written: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    write_atomic(json_file, json_bytes)
    write_atomic(md_file, md_bytes)
    write_atomic(run_log_file, dumps(log).encode("utf-8"))
    c = report["corpus"]
    print(
        f"{c['filings']} filings, {c['chunks']:,} chunks, {c['tokens']:,} tokens;"
        f" {len(report['cross_checks_passed'])} cross-checks passed\n"
        f"wrote {json_file.relative_to(REPO) if json_file.is_relative_to(REPO) else json_file}"
        f" and {md_file.relative_to(REPO) if md_file.is_relative_to(REPO) else md_file}"
    )
    print(run_log_line(log))
    return 0


def run_log_line(log: Mapping[str, Any]) -> str:
    sizes = ", ".join(f"{name} {size:,} B" for name, size in sorted(log["table_bytes"].items()))
    last = log["last_load_run"]
    load = (
        "none recorded"
        if last is None
        else (
            f"{last['kind']}: {last['written']} written, {last['skipped']} skipped,"
            f" {fmt(last['wall_seconds'])} s, peak {fmt(last['peak_rss_mib'])} MiB"
        )
    )
    return f"not in the report (run log, git-ignored): tables {sizes}; last load run {load}"


if __name__ == "__main__":
    sys.exit(main())
