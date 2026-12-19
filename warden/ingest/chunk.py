"""Section-aware chunking of parsed 10-K filings (P1.4).

    uv run python -m warden.ingest.chunk

For every filing in the manifest: read the Docling JSON P1.3 wrote, cut it into blocks and
sections (warden/ingest/blocks.py), label every section by fixed rules (labels.py), size the
pieces to at most `max_tokens` BGE-M3 tokens, and write one JSON line per chunk to
data/chunks/edgar/<cik>/<accession_no>.jsonl (git-ignored), ready for the `chunks` table in
P1.5. No database writes and no embeddings here.

Cache: a sidecar next to each output records the cache key (sha256 of the parsed JSON, the
chunker/footer/table versions, the tokenizer's sha256 and the sha256 of
config/chunking.toml). A rerun with nothing changed reads only the sidecars and chunks
nothing. The run holds the same lock as `parse`, so the two never overlap.

SECURITY: the network is blocked (block_network) once the pinned tokenizer is on disk, so
chunking is provably offline. Filing text shapes chunk boundaries and labels only through
the fixed, versioned rules; it never chooses files, code paths or URLs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from warden.ingest.blocks import (
    FOOTER_VERSION,
    block_pieces,
    chunk_key,
    filter_footers,
    join_continuations,
    read_blocks,
    sections,
)
from warden.ingest.edgar import MANIFEST_FILE, Manifest, ManifestEntry, load_manifest, write_atomic
from warden.ingest.labels import (
    CONFIG_FILE,
    KEY_ITEMS,
    LABELS_VERSION,
    SECTION_SOURCES,
    ChunkingConfig,
    PageXref,
    SectionSource,
    TextFallback,
    ThresholdTrip,
    label_sections,
    load_config,
    part_of,
)
from warden.ingest.parse import (
    PARSED_DIR,
    ParseLockedError,
    block_network,
    dir_bytes,
    output_paths,
    parse_lock,
    peak_rss_mib,
)
from warden.ingest.tables import TABLES_VERSION
from warden.ingest.tokenizer import Bge3Tokenizer, TokenizerError, get_tokenizer

REPO = Path(__file__).resolve().parents[2]
CHUNKER_VERSION = "chunker-v1"
CHUNKS_DIR = REPO / "data" / "chunks" / "edgar"  # git-ignored (data/ in .gitignore)
REPORT_FILE = REPO / "evals" / "datasets" / "corpus" / "chunk_report.json"
# The anomaly table in the report: sections far from their Item's corpus median.
ANOMALY_HIGH_RATIO = 4.0
ANOMALY_HIGH_MIN_CHARS = 20_000
ANOMALY_LOW_RATIO = 0.1  # key Items only


class ChunkError(Exception):
    """A filing could not be chunked; the reason is recorded and the run continues."""


# --- records --------------------------------------------------------------------------------


class ChunkRecord(BaseModel):
    """One chunk, as written to the cache and later inserted into `chunks` (P1.5)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    chunk_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    accession_no: str
    ordinal: int = Field(ge=0)
    company: str
    ticker: str
    cik: str
    year: int
    section: str | None  # Item number ("7A"), or null for front matter and unmapped text
    section_title: str | None
    part: str | None  # "I".."IV", from the Item number (D-023)
    section_source: SectionSource
    section_evidence: str | None  # the heading or pointer text behind the label
    is_table: bool
    is_pointer: bool  # the chunk is (part of) an Item that only points elsewhere
    split_sentence: bool  # holds a piece of one sentence over the max (cut at "; " or spaces)
    row_as_text: bool  # holds a table row too large for a chunk, written as text
    page: int | None
    token_count: int = Field(gt=0)
    text: str


class TokenStats(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min: int
    median: float
    p95: int
    max: int


def token_stats(counts: list[int]) -> TokenStats:
    if not counts:
        return TokenStats(min=0, median=0, p95=0, max=0)
    ordered = sorted(counts)
    return TokenStats(
        min=ordered[0],
        median=statistics.median(ordered),
        p95=ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))],
        max=ordered[-1],
    )


class FilingReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticker: str
    year: int
    accession_no: str
    chunks: int
    tokens: int
    token_stats: TokenStats
    by_source: dict[str, int]
    tables: int
    pointer_chunks: int
    split_sentence: int
    row_as_text: int
    without_page: int
    footers_removed: int
    continuations_joined: int  # paragraphs rejoined across a page break
    footers_by_kind: dict[str, int]
    footer_examples: list[str]
    page_markers: int
    pointer_stubs: list[str]
    text_fallbacks: list[TextFallback]
    threshold_trips: list[ThresholdTrip]
    page_xrefs: list[PageXref]


class ChunkMeta(BaseModel):
    """The sidecar next to each chunk file."""

    model_config = ConfigDict(extra="forbid")

    cache_key: dict[str, str]
    output_bytes: int
    report: FilingReport
    token_counts: list[int]  # for corpus statistics without rereading the chunks
    section_chars: dict[str, int]  # Item -> chars of its section (for the anomaly table)


# --- one filing -----------------------------------------------------------------------------


def chunk_document(
    entry: ManifestEntry, doc: Any, tok: Bge3Tokenizer, config: ChunkingConfig
) -> tuple[list[ChunkRecord], FilingReport, dict[str, int]]:
    """Chunks, report entry and per-Item section sizes for one parsed filing."""
    blocks, _pictures = read_blocks(doc)
    kept, footers = filter_footers(blocks)
    kept, continuations = join_continuations(kept)
    runs, decided = label_sections(sections(kept), footers.pages, config)
    section_chars: dict[str, int] = {}
    records: list[ChunkRecord] = []
    for run in runs:
        if run.item is not None and run.source in ("heading", "text_fallback"):
            chars = sum(len(b.text) for b in run.blocks)
            section_chars[run.item] = section_chars.get(run.item, 0) + chars
        for piece in block_pieces(run.blocks, tok, config.max_tokens):
            if not 0 < piece.tokens <= config.max_tokens:
                raise ChunkError(f"a chunk of {piece.tokens} tokens is outside 1..max")
            ordinal = len(records)
            records.append(
                ChunkRecord(
                    chunk_key=chunk_key(entry.accession_no, ordinal, piece.text),
                    accession_no=entry.accession_no,
                    ordinal=ordinal,
                    company=entry.company,
                    ticker=entry.ticker,
                    cik=entry.cik,
                    year=entry.year,
                    section=run.item,
                    section_title=run.title,
                    part=part_of(run.item),
                    section_source=run.source,
                    section_evidence=run.evidence,
                    is_table=piece.is_table,
                    is_pointer=run.is_pointer,
                    split_sentence=piece.split_sentence,
                    row_as_text=piece.row_as_text,
                    page=piece.page,
                    token_count=piece.tokens,
                    text=piece.text,
                )
            )
    sources = Counter(r.section_source for r in records)
    report = FilingReport(
        ticker=entry.ticker,
        year=entry.year,
        accession_no=entry.accession_no,
        chunks=len(records),
        tokens=sum(r.token_count for r in records),
        token_stats=token_stats([r.token_count for r in records]),
        by_source={s: sources.get(s, 0) for s in SECTION_SOURCES},
        tables=sum(r.is_table for r in records),
        pointer_chunks=sum(r.is_pointer for r in records),
        split_sentence=sum(r.split_sentence for r in records),
        row_as_text=sum(r.row_as_text for r in records),
        without_page=sum(r.page is None for r in records),
        footers_removed=footers.removed,
        continuations_joined=continuations,
        footers_by_kind=dict(sorted(footers.by_kind.items())),
        footer_examples=footers.examples,
        page_markers=footers.page_markers,
        pointer_stubs=decided.pointers,
        text_fallbacks=decided.text_fallbacks,
        threshold_trips=decided.trips,
        page_xrefs=decided.xrefs,
    )
    return records, report, section_chars


def sha256_bytes(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def output_path(chunks_dir: Path, entry: ManifestEntry) -> tuple[Path, Path]:
    base = chunks_dir / entry.cik / entry.accession_no
    return base.with_name(base.name + ".jsonl"), base.with_name(base.name + ".meta.json")


def load_cached(out: Path, meta_path: Path, key: dict[str, str]) -> ChunkMeta | None:
    if not (out.exists() and meta_path.exists()):
        return None
    try:
        meta = ChunkMeta.model_validate_json(meta_path.read_text(encoding="utf-8"))
    except ValueError:
        return None  # unreadable sidecar: chunk again
    if meta.cache_key != key or out.stat().st_size != meta.output_bytes:
        return None
    return meta


def chunk_one(
    entry: ManifestEntry,
    parsed_dir: Path,
    chunks_dir: Path,
    tok: Bge3Tokenizer,
    config: ChunkingConfig,
    versions: dict[str, str],
) -> tuple[ChunkMeta, bool]:
    """Return (sidecar, chunked_now). Raises ChunkError with a recordable reason."""
    from docling_core.types.doc import DoclingDocument

    parsed, _parse_meta = output_paths(parsed_dir, entry)
    if not parsed.exists():
        raise ChunkError(f"FileNotFoundError: {parsed} is missing; run `parse` first")
    body = parsed.read_bytes()
    key = {"parsed_sha256": sha256_bytes(body), **versions}
    out, meta_path = output_path(chunks_dir, entry)
    cached = load_cached(out, meta_path, key)
    if cached is not None:
        return cached, False
    doc = DoclingDocument.model_validate_json(body)
    records, report, section_chars = chunk_document(entry, doc, tok, config)
    lines = "".join(r.model_dump_json() + "\n" for r in records).encode("utf-8")
    write_atomic(out, lines)
    meta = ChunkMeta(
        cache_key=key,
        output_bytes=len(lines),
        report=report,
        token_counts=[r.token_count for r in records],
        section_chars=section_chars,
    )
    write_atomic(meta_path, (meta.model_dump_json(indent=1) + "\n").encode("utf-8"))
    return meta, True


@dataclass
class RunResult:
    metas: dict[str, ChunkMeta] = field(default_factory=dict)  # accession_no -> sidecar
    failures: dict[str, str] = field(default_factory=dict)  # accession_no -> reason
    chunked: int = 0
    cached: int = 0
    seconds: float = 0.0


def cache_versions(tok: Bge3Tokenizer, config_file: Path) -> dict[str, str]:
    return {
        "chunker_version": CHUNKER_VERSION,
        "footer_version": FOOTER_VERSION,
        "labels_version": LABELS_VERSION,
        "tables_version": TABLES_VERSION,
        "tokenizer_sha256": tok.pin.sha256,
        "config_sha256": sha256_bytes(config_file.read_bytes()),
    }


def run_chunk(
    manifest: Manifest,
    tok: Bge3Tokenizer,
    config: ChunkingConfig,
    versions: dict[str, str],
    parsed_dir: Path = PARSED_DIR,
    chunks_dir: Path = CHUNKS_DIR,
) -> RunResult:
    """Chunk every manifest filing, one at a time. Failures are recorded, never raised."""
    result = RunResult()
    start = time.perf_counter()
    for entry in manifest.filings:
        try:
            meta, chunked_now = chunk_one(entry, parsed_dir, chunks_dir, tok, config, versions)
        except (ChunkError, ValueError, OSError) as exc:
            result.failures[entry.accession_no] = f"{type(exc).__name__}: {exc}"
            continue
        result.metas[entry.accession_no] = meta
        result.chunked += chunked_now
        result.cached += not chunked_now
    result.seconds = time.perf_counter() - start
    return result


# --- report ---------------------------------------------------------------------------------


class Anomaly(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filing: str
    item: str
    chars: int
    median_chars: int
    ratio: float
    kind: str  # "oversized" or "undersized key Item"


class ReportTotals(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filings: int
    ok: int
    failed: int
    chunks: int
    tokens: int
    token_stats: TokenStats
    over_max: int
    by_source: dict[str, int]
    tables: int
    pointer_chunks: int
    split_sentence: int
    row_as_text: int
    without_page: int
    footers_removed: int
    continuations_joined: int
    text_fallbacks: list[str]
    threshold_trips: list[str]
    page_xrefs_used: int
    page_xrefs_rejected: list[str]
    failures: list[str]


class ChunkReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = (
        "Warden P1.4 chunk report, generated by `python -m warden.ingest.chunk` from the chunk "
        "sidecars. Sections are labelled by warden/ingest/labels.py (heading, text_fallback, "
        "page_xref); front_matter and unmapped chunks have no section."
    )
    chunker_version: str = CHUNKER_VERSION
    footer_version: str = FOOTER_VERSION
    labels_version: str = LABELS_VERSION
    tables_version: str = TABLES_VERSION
    tokenizer: str
    max_tokens: int
    overlap_tokens: int
    unmapped_threshold: str
    totals: ReportTotals
    anomalies: list[Anomaly]
    filings: list[FilingReport]


def anomalies(
    manifest: Manifest, metas: dict[str, ChunkMeta], config: ChunkingConfig
) -> list[Anomaly]:
    medians = config.unmapped.median_chars
    out: list[Anomaly] = []
    for entry in manifest.filings:
        meta = metas.get(entry.accession_no)
        if meta is None:
            continue
        for item, chars in meta.section_chars.items():
            median = medians.get(item, 0)
            ratio = chars / median if median else 0.0
            high = chars >= ANOMALY_HIGH_MIN_CHARS and (not median or ratio >= ANOMALY_HIGH_RATIO)
            low = item in KEY_ITEMS and median and ratio <= ANOMALY_LOW_RATIO
            if high or low:
                out.append(
                    Anomaly(
                        filing=f"{entry.ticker} {entry.year}",
                        item=item,
                        chars=chars,
                        median_chars=median,
                        ratio=round(ratio, 2),
                        kind="oversized" if high else "undersized key Item",
                    )
                )
    return sorted(out, key=lambda a: (a.kind, -a.ratio, a.filing))


def build_report(
    manifest: Manifest, run: RunResult, tok: Bge3Tokenizer, config: ChunkingConfig
) -> ChunkReport:
    names = {e.accession_no: f"{e.ticker} {e.year}" for e in manifest.filings}
    ok = [run.metas[e.accession_no] for e in manifest.filings if e.accession_no in run.metas]
    reports = [m.report for m in ok]
    counts = [c for m in ok for c in m.token_counts]
    by_source = Counter[str]()
    for r in reports:
        by_source.update(r.by_source)
    totals = ReportTotals(
        filings=len(manifest.filings),
        ok=len(ok),
        failed=len(run.failures),
        chunks=sum(r.chunks for r in reports),
        tokens=sum(r.tokens for r in reports),
        token_stats=token_stats(counts),
        over_max=sum(c > config.max_tokens for c in counts),
        by_source={s: by_source.get(s, 0) for s in SECTION_SOURCES},
        tables=sum(r.tables for r in reports),
        pointer_chunks=sum(r.pointer_chunks for r in reports),
        split_sentence=sum(r.split_sentence for r in reports),
        row_as_text=sum(r.row_as_text for r in reports),
        without_page=sum(r.without_page for r in reports),
        footers_removed=sum(r.footers_removed for r in reports),
        continuations_joined=sum(r.continuations_joined for r in reports),
        text_fallbacks=[
            f"{r.ticker} {r.year}: Item {f.item} at {f.line!r}"
            for r in reports
            for f in r.text_fallbacks
        ],
        threshold_trips=[
            f"{r.ticker} {r.year}: Item {t.item}, {t.chars:,} chars, {t.ratio}x the median"
            for r in reports
            for t in r.threshold_trips
        ],
        page_xrefs_used=sum(x.used for r in reports for x in r.page_xrefs),
        page_xrefs_rejected=[
            f"{r.ticker} {r.year}: Item {x.item} pages {x.start}-{x.end}: {x.reason}"
            for r in reports
            for x in r.page_xrefs
            if not x.used
        ],
        failures=[f"{names[a]}: {reason}" for a, reason in run.failures.items()],
    )
    threshold = config.unmapped
    return ChunkReport(
        tokenizer=f"{tok.pin.repo}@{tok.pin.revision} tokenizer.json sha256 {tok.pin.sha256}",
        max_tokens=config.max_tokens,
        overlap_tokens=config.overlap_tokens,
        unmapped_threshold=(
            f">= {threshold.min_ratio:g}x the Item's corpus median AND >= "
            f"{threshold.min_chars:,} chars (config/chunking.toml)"
        ),
        totals=totals,
        anomalies=anomalies(manifest, run.metas, config),
        filings=reports,
    )


def save_report(report: ChunkReport, path: Path = REPORT_FILE) -> None:
    body = json.dumps(report.model_dump(mode="json"), indent=1, ensure_ascii=False) + "\n"
    write_atomic(path, body.encode("utf-8"))


def summary(run: RunResult, report: ChunkReport, disk_bytes: int, peak_mib: float) -> str:
    t = report.totals
    s = t.token_stats
    lines = [
        "Chunk summary",
        "",
        f"Filings: {t.filings}   Chunked now: {run.chunked}   Cached (skipped): {run.cached}   "
        f"Failed: {t.failed}",
        f"This run: {run.seconds:.1f} s   Peak memory: {peak_mib:,.1f} MiB",
        f"Chunks: {t.chunks:,}   Tokens: {t.tokens:,}   per chunk min {s.min} / median "
        f"{s.median:g} / p95 {s.p95} / max {s.max}   over max: {t.over_max}",
        "By section_source: " + ", ".join(f"{k} {v:,}" for k, v in t.by_source.items()),
        f"Tables: {t.tables:,}   Pointer chunks: {t.pointer_chunks}   Split sentences: "
        f"{t.split_sentence}   Rows as text: {t.row_as_text}   Without page: {t.without_page}",
        f"Footer lines removed: {t.footers_removed:,}   Paragraphs rejoined across pages: "
        f"{t.continuations_joined:,}   Page cross-references used: "
        f"{t.page_xrefs_used}, rejected: {len(t.page_xrefs_rejected)}",
        "Threshold trips: " + ("none" if not t.threshold_trips else ""),
        *[f"  {line}" for line in t.threshold_trips],
        "Text fallbacks: " + ("none" if not t.text_fallbacks else ""),
        *[f"  {line}" for line in t.text_fallbacks],
        f"data/chunks on disk: {disk_bytes:,} bytes ({disk_bytes / 2**20:,.1f} MiB)",
        "Failures: " + ("none" if not t.failures else ""),
        *[f"  {line}" for line in t.failures],
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m warden.ingest.chunk",
        description="Chunk the parsed 10-K filings into data/chunks/edgar and write "
        "evals/datasets/corpus/chunk_report.json.",
    )
    parser.parse_args(argv)
    manifest = load_manifest(MANIFEST_FILE)
    if manifest is None:
        print(f"ERROR: no manifest at {MANIFEST_FILE}; run `download` first.", file=sys.stderr)
        return 2
    try:
        config = load_config(CONFIG_FILE)
        tok = get_tokenizer(allow_download=True)  # the only network access of this task
    except (TokenizerError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    block_network()  # from here on, chunking is offline
    versions = cache_versions(tok, CONFIG_FILE)
    try:
        with parse_lock(PARSED_DIR):
            run = run_chunk(manifest, tok, config, versions)
            report = build_report(manifest, run, tok, config)
            save_report(report)
    except ParseLockedError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(summary(run, report, dir_bytes(CHUNKS_DIR), peak_rss_mib()))
    return 1 if run.failures else 0


if __name__ == "__main__":
    sys.exit(main())
