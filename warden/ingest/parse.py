"""Parse the downloaded 10-K filings with Docling into a JSON cache (Phase 1, P1.3).

INPUT is the manifest only (evals/datasets/corpus/edgar_manifest.json, D-015). Each raw
file's path is built from manifest fields with edgar.raw_path, and its sha256 must match the
manifest before it is parsed: a mismatch is a failure that names the file.

OUTPUT, per filing, under the git-ignored data/parsed/edgar/<cik>/<accession_no>/:
  <primary_document>.json       the DoclingDocument, compact JSON (no indentation)
  <primary_document>.meta.json  sidecar: cache key, sha256 of the cleaned HTML, parse time,
                                peak memory, counts, the pre-clean record, section lengths
Both are written atomically (.part, then rename); the sidecar is written last, so a crash
leaves no sidecar and the filing is parsed again on the next run.

CACHE KEY = (input sha256, docling-slim version, pre-clean version). A rerun with nothing
changed parses nothing; changing any part of the key reparses only the filings it affects.

HOW A FILE IS PARSED (one at a time, never in parallel):
  1. preclean.preclean(): remove ix:header, promote Item headings to <h2> (see preclean.py).
  2. Docling's HTML backend, chosen explicitly: Docling's own format detection would route
     inline XBRL to its XBRL backend, and a document's bytes must not choose the parser.
     render_page, fetch_images, enable_remote_fetch and enable_local_fetch are False, so
     nothing the HTML references is ever fetched; infer_furniture is False, so content
     before the first heading (cover page, table of contents) stays in the body.
  3. Each file runs in its own child process (multiprocessing "spawn"). The child blocks
     all network access (socket connect/resolve raise NetworkBlockedError) before importing
     Docling, so a parser that tried to fetch something fails closed. The child imports
     Docling and reports "ready" (allowed STARTUP_LIMIT_S); from then the parent allows the
     parse TIME_LIMIT_S and kills the child after that: a hang becomes a recorded failure.
     Peak memory is the child's own peak resident set size.

TIMING: each filing records wall time (time.perf_counter) and CPU time (time.process_time)
of its parse. Parsing is single-threaded and CPU-bound, so the two should be close; a large
gap means the process was waiting, for example while the computer slept. On Windows the
limit is a WaitForMultipleObjects timeout, which does not advance during sleep or Modern
Standby, while perf_counter does: run the parse with the computer kept awake.

SECURITY: filing content is untrusted data. It is parsed, never executed; no URL in it is
followed; no path is taken from it. No model and no GPU are used.

The report (evals/datasets/corpus/parse_report.json) is committed and generated from the
sidecars, with no run-specific values, so a rerun that parses nothing leaves it unchanged.
"""

import argparse
import ctypes
import importlib.metadata
import json
import multiprocessing
import multiprocessing.connection
import os
import socket
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from warden.ingest.edgar import (
    MANIFEST_FILE,
    RAW_DIR,
    REPO,
    Manifest,
    ManifestEntry,
    load_manifest,
    raw_path,
    sha256_file,
    write_atomic,
)
from warden.ingest.preclean import PRECLEAN_VERSION, item_number, preclean

PARSED_DIR = REPO / "data" / "parsed" / "edgar"  # git-ignored (data/ in .gitignore)
REPORT_FILE = REPO / "evals" / "datasets" / "corpus" / "parse_report.json"
TIME_LIMIT_S = 300.0  # per parse; about 7x the slowest file measured before building (42.3 s)
STARTUP_LIMIT_S = 120.0  # child start and Docling import, before the parse clock starts
KEY_ITEMS: tuple[str, ...] = ("1", "1A", "7", "7A", "8")
DOCLING_DISTRIBUTION = "docling-slim"


def docling_version() -> str:
    return importlib.metadata.version(DOCLING_DISTRIBUTION)


# --- models (cross the process boundary and the disk) ---------------------------------------


class PromotionRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    item: str
    shape: Literal["block", "table"]
    text: str  # the original text of the promoted element


class SectionLength(BaseModel):
    """Body text between an Item heading and the next heading, in reading order."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    item: str
    chars: int
    text_items: int


class WorkerResult(BaseModel):
    """What the child process reports back. The DoclingDocument itself goes to disk."""

    model_config = ConfigDict(extra="forbid")

    input_sha256: str
    cleaned_sha256: str
    seconds: float  # wall time of the parse
    cpu_seconds: float  # CPU time of the parse; a large gap to `seconds` means waiting
    peak_mib: float
    removed_ix_headers: int
    texts: int
    tables: int
    section_headers: int
    items_found: list[str]
    promoted: list[PromotionRecord]
    duplicates: list[str]
    sections: list[SectionLength]


class ParseMeta(WorkerResult):
    """The sidecar written next to each parsed document."""

    cik: str
    accession_no: str
    primary_document: str
    docling_version: str
    preclean_version: str
    output_bytes: int
    parsed_at: datetime

    @property
    def cache_key(self) -> tuple[str, str, str]:
        return (self.input_sha256, self.docling_version, self.preclean_version)


class ReportEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticker: str
    year: int
    accession_no: str
    primary_document: str
    status: Literal["ok", "failed"]
    error: str | None = None
    seconds: float | None = None
    cpu_seconds: float | None = None
    peak_mib: float | None = None
    output_bytes: int | None = None
    texts: int | None = None
    tables: int | None = None
    section_headers: int | None = None
    key_items_found: list[str] = Field(default_factory=list)
    missing_key_items: list[str] = Field(default_factory=list)
    duplicates: list[str] = Field(default_factory=list)
    promoted: list[PromotionRecord] = Field(default_factory=list)
    sections: list[SectionLength] = Field(default_factory=list)


class ReportTotals(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filings: int
    ok: int
    failed: int
    total_parse_seconds: float
    max_parse_seconds: float
    total_cpu_seconds: float
    max_cpu_seconds: float
    max_peak_mib: float
    total_output_bytes: int
    complete_key_items: int
    missing_key_items: list[str]  # "TICKER YEAR: items"


class ParseReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = (
        "Warden P1.3 parse report, generated by `python -m warden.ingest.parse` from the "
        "parse sidecars. Seconds and peak memory are from the run that parsed each file."
    )
    docling_distribution: str = DOCLING_DISTRIBUTION
    docling_version: str
    preclean_version: str
    key_items: list[str] = Field(default_factory=lambda: list(KEY_ITEMS))
    time_limit_s: float
    timing_note: str = (
        "Timings come from one run with the computer kept awake (keep-awake on). seconds is "
        "wall time and cpu_seconds CPU time of each parse; a large gap between them means the "
        "process was waiting (sleep, stall) and the wall time is not parse time."
    )
    totals: ReportTotals
    filings: list[ReportEntry]


# --- the child process: network guard, memory, parsing --------------------------------------


class NetworkBlockedError(OSError):
    """Raised by every socket connect/resolve once block_network() has run."""


def block_network() -> None:
    """Make every outbound connection and DNS lookup in this process fail. Used only in the
    parse child process, which exists to parse one untrusted file and then exit."""

    def refuse(*_args: object, **_kwargs: object) -> Any:
        raise NetworkBlockedError("network access is disabled while parsing filings")

    socket.socket.connect = refuse  # type: ignore[method-assign]
    socket.socket.connect_ex = refuse  # type: ignore[method-assign]
    socket.create_connection = refuse  # type: ignore[assignment]
    socket.getaddrinfo = refuse  # type: ignore[assignment]


def peak_rss_mib() -> float:
    """Peak resident set size of this process, in MiB."""
    if sys.platform == "win32":
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        get_info = kernel32.K32GetProcessMemoryInfo
        get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        get_info.restype = wintypes.BOOL
        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        if not get_info(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            raise OSError("K32GetProcessMemoryInfo failed")
        return counters.PeakWorkingSetSize / 2**20
    import resource  # POSIX only

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 2**20 if sys.platform == "darwin" else peak / 1024  # bytes vs KiB


def convert_html(html: bytes, name: str, *, infer_furniture: bool = False) -> Any:
    """Cleaned HTML -> DoclingDocument, with Docling's HTML backend chosen explicitly.
    `infer_furniture` stays False in Warden; the flag exists so a test can show why."""
    from docling.backend.html_backend import HTMLDocumentBackend
    from docling.datamodel.backend_options import HTMLBackendOptions
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.document import InputDocument

    options = HTMLBackendOptions(
        render_page=False,
        fetch_images=False,
        enable_remote_fetch=False,
        enable_local_fetch=False,
        infer_furniture=infer_furniture,
    )
    in_doc = InputDocument(
        path_or_stream=BytesIO(html),
        format=InputFormat.HTML,
        backend=HTMLDocumentBackend,
        backend_options=options,
        filename=name,
    )
    return HTMLDocumentBackend(in_doc, BytesIO(html), options).convert()


def section_lengths(doc: Any) -> list[SectionLength]:
    """Characters and text items under each Item heading, until the next heading."""
    from docling_core.types.doc import DocItemLabel, TextItem

    sections: list[SectionLength] = []
    current: str | None = None
    chars = items = 0
    for item, _level in doc.iterate_items():
        if not isinstance(item, TextItem):
            continue
        if item.label in (DocItemLabel.SECTION_HEADER, DocItemLabel.TITLE):
            if current is not None:
                sections.append(SectionLength(item=current, chars=chars, text_items=items))
            current = item_number(item.text) if item.label == DocItemLabel.SECTION_HEADER else None
            chars = items = 0
        elif current is not None:
            chars += len(item.text)
            items += 1
    if current is not None:
        sections.append(SectionLength(item=current, chars=chars, text_items=items))
    return sections


def parse_file(raw: Path, out: Path) -> WorkerResult:
    """Pre-clean and parse one raw filing; write the DoclingDocument JSON to `out`."""
    from docling_core.types.doc import DocItemLabel

    start, cpu_start = time.perf_counter(), time.process_time()
    body = raw.read_bytes()
    cleaned = preclean(body)
    doc = convert_html(cleaned.html, raw.name)
    out.parent.mkdir(parents=True, exist_ok=True)
    doc.save_as_json(out, indent=None)
    seconds = time.perf_counter() - start
    cpu_seconds = time.process_time() - cpu_start
    headers = [t for t in doc.texts if t.label == DocItemLabel.SECTION_HEADER]
    found = [n for n in (item_number(h.text) for h in headers) if n is not None]
    return WorkerResult(
        input_sha256=sha256_bytes(body),
        cleaned_sha256=sha256_bytes(cleaned.html),
        seconds=round(seconds, 2),
        cpu_seconds=round(cpu_seconds, 2),
        peak_mib=round(peak_rss_mib(), 1),
        removed_ix_headers=cleaned.removed_ix_headers,
        texts=len(doc.texts),
        tables=len(doc.tables),
        section_headers=len(headers),
        items_found=found,
        promoted=[
            PromotionRecord(item=p.item, shape=p.shape, text=p.text) for p in cleaned.promoted
        ],
        duplicates=cleaned.duplicates,
        sections=section_lengths(doc),
    )


def sha256_bytes(body: bytes) -> str:
    import hashlib

    return hashlib.sha256(body).hexdigest()


def preload_docling() -> None:
    """Import what convert_html and parse_file use, so the parse clock excludes it."""
    import docling.backend.html_backend  # noqa: F401
    import docling.datamodel.backend_options  # noqa: F401
    import docling.datamodel.document  # noqa: F401
    import docling_core.types.doc  # noqa: F401


def worker_main(raw: str, out: str, conn: multiprocessing.connection.Connection) -> None:
    """Entry point of the child process."""
    block_network()
    os.environ["HF_HUB_OFFLINE"] = "1"  # belt and braces: no model hub access either
    try:
        preload_docling()
        conn.send(("ready", None))
        conn.send(("ok", parse_file(Path(raw), Path(out)).model_dump(mode="json")))
    except Exception as exc:  # reported to the parent, which records it as a failure
        conn.send(("error", f"{type(exc).__name__}: {str(exc)[:300]}"))
    finally:
        conn.close()


# --- the parent: runners, cache, run --------------------------------------------------------


class ParseFailure(Exception):
    """One filing could not be parsed; the message is recorded in the report."""


Runner = Callable[[Path, Path, float], WorkerResult]


def receive(
    receiver: multiprocessing.connection.Connection,
    proc: multiprocessing.process.BaseProcess,
    limit: float,
    what: str,
) -> tuple[str, Any]:
    """Wait at most `limit` seconds for the child's next message; kill it otherwise."""
    if not receiver.poll(limit):
        proc.kill()
        raise ParseFailure(f"TimeoutError: {what} exceeded the {limit:g} s limit")
    try:
        status, payload = receiver.recv()
    except EOFError:
        proc.join(5)
        raise ParseFailure(f"WorkerCrashed: child exited with code {proc.exitcode}") from None
    return status, payload


def run_in_subprocess(
    raw: Path, out: Path, time_limit: float, startup_limit: float = STARTUP_LIMIT_S
) -> WorkerResult:
    """Parse in a fresh child process. The child gets `startup_limit` seconds to import
    Docling and report ready, then `time_limit` seconds for the parse; past either it is
    killed and the filing is recorded as failed."""
    ctx = multiprocessing.get_context("spawn")
    receiver, sender = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=worker_main, args=(str(raw), str(out), sender), daemon=True)
    proc.start()
    sender.close()
    try:
        status, payload = receive(receiver, proc, startup_limit, "child start-up")
        if status == "ready":
            status, payload = receive(receiver, proc, time_limit, "parse")
    finally:
        proc.join(5)
        if proc.is_alive():
            proc.kill()
        receiver.close()
    if status != "ok":
        raise ParseFailure(str(payload))
    return WorkerResult.model_validate(payload)


def run_in_process(raw: Path, out: Path, time_limit: float) -> WorkerResult:
    """Parse in this process (tests only: no time limit, no isolation)."""
    try:
        return parse_file(raw, out)
    except Exception as exc:
        raise ParseFailure(f"{type(exc).__name__}: {str(exc)[:300]}") from exc


def output_paths(parsed_dir: Path, entry: ManifestEntry) -> tuple[Path, Path]:
    base = raw_path(parsed_dir, entry.cik, entry.accession_no, entry.primary_document)
    return base.with_name(base.name + ".json"), base.with_name(base.name + ".meta.json")


def load_cached(out: Path, meta_path: Path, key: tuple[str, str, str]) -> ParseMeta | None:
    if not (out.exists() and meta_path.exists()):
        return None
    try:
        meta = ParseMeta.model_validate_json(meta_path.read_text(encoding="utf-8"))
    except ValueError:
        return None  # unreadable sidecar: parse again
    if meta.cache_key != key or out.stat().st_size != meta.output_bytes:
        return None
    return meta


@dataclass
class RunResult:
    metas: dict[str, ParseMeta] = field(default_factory=dict)  # accession_no -> sidecar
    failures: dict[str, str] = field(default_factory=dict)  # accession_no -> reason
    parsed: int = 0
    cached: int = 0
    seconds: float = 0.0


def parse_one(
    entry: ManifestEntry,
    raw_dir: Path,
    parsed_dir: Path,
    runner: Runner,
    version: str,
    preclean_version: str,
    time_limit: float,
    now: Callable[[], datetime],
) -> tuple[ParseMeta, bool]:
    """Return (sidecar, parsed_now). Raises ParseFailure with a recordable reason."""
    raw = raw_path(raw_dir, entry.cik, entry.accession_no, entry.primary_document)
    if not raw.exists():
        raise ParseFailure(f"FileNotFoundError: {raw} is missing; run `download` first")
    if sha256_file(raw) != entry.sha256:
        raise ParseFailure(f"IntegrityError: sha256 of {raw} does not match the manifest")
    out, meta_path = output_paths(parsed_dir, entry)
    cached = load_cached(out, meta_path, (entry.sha256, version, preclean_version))
    if cached is not None:
        return cached, False
    part = out.with_name(out.name + ".part")
    try:
        result = runner(raw, part, time_limit)
        if result.input_sha256 != entry.sha256:
            raise ParseFailure(f"IntegrityError: {raw} changed while it was being parsed")
        part.replace(out)
    finally:
        part.unlink(missing_ok=True)
    meta = ParseMeta(
        **result.model_dump(),
        cik=entry.cik,
        accession_no=entry.accession_no,
        primary_document=entry.primary_document,
        docling_version=version,
        preclean_version=preclean_version,
        output_bytes=out.stat().st_size,
        parsed_at=now().replace(microsecond=0),
    )
    write_atomic(meta_path, (meta.model_dump_json(indent=2) + "\n").encode("utf-8"))
    return meta, True


def run_parse(
    manifest: Manifest,
    raw_dir: Path = RAW_DIR,
    parsed_dir: Path = PARSED_DIR,
    runner: Runner = run_in_subprocess,
    version: str | None = None,
    preclean_version: str = PRECLEAN_VERSION,
    time_limit: float = TIME_LIMIT_S,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> RunResult:
    """Parse every manifest filing, one at a time. Failures are recorded, never raised."""
    version = version or docling_version()
    result = RunResult()
    start = time.perf_counter()
    for entry in manifest.filings:
        try:
            meta, parsed_now = parse_one(
                entry, raw_dir, parsed_dir, runner, version, preclean_version, time_limit, now
            )
        except ParseFailure as exc:
            result.failures[entry.accession_no] = str(exc)
            continue
        result.metas[entry.accession_no] = meta
        result.parsed += parsed_now
        result.cached += not parsed_now
    result.seconds = time.perf_counter() - start
    return result


# --- report and summary ---------------------------------------------------------------------


def report_entry(entry: ManifestEntry, meta: ParseMeta | None, error: str | None) -> ReportEntry:
    base = {
        "ticker": entry.ticker,
        "year": entry.year,
        "accession_no": entry.accession_no,
        "primary_document": entry.primary_document,
    }
    if meta is None:
        return ReportEntry(**base, status="failed", error=error)
    found = [k for k in KEY_ITEMS if k in meta.items_found]
    return ReportEntry(
        **base,
        status="ok",
        seconds=meta.seconds,
        cpu_seconds=meta.cpu_seconds,
        peak_mib=meta.peak_mib,
        output_bytes=meta.output_bytes,
        texts=meta.texts,
        tables=meta.tables,
        section_headers=meta.section_headers,
        key_items_found=found,
        missing_key_items=[k for k in KEY_ITEMS if k not in found],
        duplicates=meta.duplicates,
        promoted=meta.promoted,
        sections=meta.sections,
    )


def build_report(
    manifest: Manifest,
    run: RunResult,
    version: str,
    preclean_version: str = PRECLEAN_VERSION,
    time_limit: float = TIME_LIMIT_S,
) -> ParseReport:
    entries = [
        report_entry(e, run.metas.get(e.accession_no), run.failures.get(e.accession_no))
        for e in manifest.filings
    ]
    ok = [e for e in entries if e.status == "ok"]
    totals = ReportTotals(
        filings=len(entries),
        ok=len(ok),
        failed=len(entries) - len(ok),
        total_parse_seconds=round(sum(e.seconds or 0 for e in ok), 2),
        max_parse_seconds=max((e.seconds or 0 for e in ok), default=0.0),
        total_cpu_seconds=round(sum(e.cpu_seconds or 0 for e in ok), 2),
        max_cpu_seconds=max((e.cpu_seconds or 0 for e in ok), default=0.0),
        max_peak_mib=max((e.peak_mib or 0 for e in ok), default=0.0),
        total_output_bytes=sum(e.output_bytes or 0 for e in ok),
        complete_key_items=sum(1 for e in ok if not e.missing_key_items),
        missing_key_items=[
            f"{e.ticker} {e.year}: {', '.join(e.missing_key_items)}"
            for e in ok
            if e.missing_key_items
        ],
    )
    return ParseReport(
        docling_version=version,
        preclean_version=preclean_version,
        time_limit_s=time_limit,
        totals=totals,
        filings=entries,
    )


def save_report(report: ParseReport, path: Path = REPORT_FILE) -> None:
    body = json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
    write_atomic(path, body.encode("utf-8"))


class ParseLockedError(RuntimeError):
    """Another parse run holds the lock on the parsed cache."""


@contextmanager
def parse_lock(parsed_dir: Path = PARSED_DIR) -> Iterator[Path]:
    """Exclusive lock so two parse runs never write the same cache or report at once, and a
    chunk run (P1.4) or load run (P1.5), which hold the same lock, never reads files a parse
    or chunk run is writing.

    The lock is a file created with O_CREAT | O_EXCL (atomic on Windows and POSIX) holding
    the owner's PID; it is removed when the run ends, even on error. A crash can leave it
    behind: the error message says how to clear it.
    """
    parsed_dir.mkdir(parents=True, exist_ok=True)
    lock = parsed_dir / ".parse.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        owner = lock.read_text(encoding="utf-8").strip() or "unknown"
        raise ParseLockedError(
            f"another parse, chunk or load run holds {lock} (pid {owner}). If none is running, a "
            "previous run crashed: delete that file and run again."
        ) from None
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))
    try:
        yield lock
    finally:
        lock.unlink(missing_ok=True)


def dir_bytes(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file()) if path.exists() else 0


def summary(manifest: Manifest, run: RunResult, report: ParseReport, disk_bytes: int) -> str:
    t = report.totals
    worst = max(report.filings, key=lambda e: e.seconds or 0, default=None)
    lines = [
        "Docling parse summary",
        "",
        f"Filings: {t.filings}   Parsed now: {run.parsed}   Cached (skipped): {run.cached}   "
        f"Failed: {t.failed}",
        f"This run: {run.seconds:.1f} s",
        f"Parse time (all filings, from sidecars): total {t.total_parse_seconds:.1f} s, "
        f"worst {t.max_parse_seconds:.1f} s"
        + (f" ({worst.ticker} {worst.year})" if worst and worst.seconds else ""),
        f"CPU time (all filings): total {t.total_cpu_seconds:.1f} s, "
        f"worst {t.max_cpu_seconds:.1f} s",
        f"Worst peak memory: {t.max_peak_mib:,.1f} MiB",
        f"Parsed JSON: {t.total_output_bytes:,} bytes; data/parsed on disk: {disk_bytes:,} bytes "
        f"({disk_bytes / 2**20:,.1f} MiB)",
        f"All key Items {', '.join(KEY_ITEMS)} as headers: {t.complete_key_items}/{t.ok}",
    ]
    lines.append("Missing key Item headers: " + ("none" if not t.missing_key_items else ""))
    lines += [f"  {line}" for line in t.missing_key_items]
    by_accession = {e.accession_no: e for e in manifest.filings}
    lines.append("Failures: " + ("none" if not run.failures else ""))
    for accession, reason in run.failures.items():
        e = by_accession[accession]
        lines.append(f"  {e.ticker} {e.year} {e.primary_document}: {reason}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m warden.ingest.parse",
        description="Parse the manifest's 10-K filings with Docling into data/parsed/edgar "
        "and write evals/datasets/corpus/parse_report.json.",
    )
    parser.parse_args(argv)
    manifest = load_manifest(MANIFEST_FILE)
    if manifest is None:
        print(f"ERROR: no manifest at {MANIFEST_FILE}; run `download` first.", file=sys.stderr)
        return 2
    version = docling_version()
    try:
        with parse_lock(PARSED_DIR):
            run = run_parse(manifest, version=version)
            report = build_report(manifest, run, version)
            save_report(report)
    except ParseLockedError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(summary(manifest, run, report, dir_bytes(PARSED_DIR)))
    return 1 if run.failures else 0


if __name__ == "__main__":
    sys.exit(main())
