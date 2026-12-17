"""Download the primary 10-K document of each corpus filing from SEC EDGAR (Phase 1, P1.2).

    uv run python -m warden.ingest.edgar download [--refresh]
    uv run python -m warden.ingest.edgar resolve     # one-time: tickers -> CIKs in corpus.toml

How EDGAR is organised:
- CIK: the SEC's company ID, 10 digits zero-padded (Apple: 0000320193).
- Submissions JSON (data.sec.gov/submissions/CIK##########.json): a company's filings as
  parallel arrays (form, accessionNumber, filingDate, reportDate, primaryDocument).
- Accession number (0000320193-25-000079): the ID of one filing.
- Primary document: the main file of a filing (aapl-20250927.htm).
- Archives URL: www.sec.gov/Archives/edgar/data/<CIK, no zeros>/<accession, no dashes>/<doc>.

YEAR: a filing's `year` is the calendar year of its reportDate (the period of report), not
the filing date and not the company's own fiscal-year label. Fiscal years end on different
dates: Apple's ends in late September (year to 27 Sep 2025 -> 2025), Microsoft's on 30 June,
NVIDIA's and Walmart's in late January (year to 31 Jan 2026 -> 2026). Calendar-year companies
(Amazon, JPMorgan, ...) report on 31 December, so their latest 10-K is usually a year older.

SECURITY (Warden's threat model treats every downloaded document as untrusted input):
- Only https://data.sec.gov and https://www.sec.gov are contacted. Every URL is built from
  validated structured fields (CIK, accession number, primary document name); a redirect to
  any other host is refused. Downloaded files are never executed or parsed for links.
- Fair access: a declared User-Agent from EDGAR_USER_AGENT (never printed), one shared
  token-bucket limiter at 5 requests/s (SEC limit: 10), backoff with jitter on 429/503 that
  honours Retry-After, timeouts and a maximum response size on every request.

The manifest (evals/datasets/corpus/edgar_manifest.json) is the corpus's lockfile: once a
filing is in it, reruns only verify the file's sha256 and never re-select from EDGAR.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import sys
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from warden.db.settings import ENV_FILE, read_env_file

REPO = Path(__file__).resolve().parents[2]
CORPUS_FILE = REPO / "config" / "corpus.toml"
MANIFEST_FILE = REPO / "evals" / "datasets" / "corpus" / "edgar_manifest.json"
RAW_DIR = REPO / "data" / "raw" / "edgar"  # git-ignored (data/ in .gitignore)

ALLOWED_HOSTS = frozenset({"data.sec.gov", "www.sec.gov"})
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
MAX_REQUESTS_PER_SECOND = 5.0  # SEC fair-access limit is 10/s; stay well under it
MAX_ATTEMPTS = 4  # per request, for 429/503 and network errors
MAX_RETRY_WAIT_S = 60.0  # a longer Retry-After means "not now": give up with a clear error
MAX_REDIRECTS = 3
MAX_RESPONSE_BYTES = 64 * 1024 * 1024  # largest 10-K primary documents are tens of MB
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
FORM: Literal["10-K"] = "10-K"
FILINGS_PER_COMPANY = 5
YEAR_DEFINITION = (
    "year = calendar year of reportDate (the period of report), except that a reportDate "
    "in 1-7 January counts as the previous year (52/53-week fiscal years ending on the "
    "Sunday nearest 31 December); not the filing date"
)

CIK_RE = re.compile(r"^\d{10}$")
ACCESSION_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
# A single file name: no slashes, no "..", so it can never escape data/raw/edgar/.
DOCUMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*$")
EXTRA_FILE_RE = re.compile(r"^CIK\d{10}-submissions-\d{3}\.json$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class EdgarError(RuntimeError):
    """A download or selection step failed. Messages never contain the User-Agent."""


class EdgarConfigError(EdgarError):
    """Configuration is missing or unsafe; nothing was requested."""


class HostNotAllowedError(EdgarError):
    """A URL or redirect pointed outside the allowlist."""


class IntegrityError(EdgarError):
    """A file's sha256 doesn't match the manifest; it was not overwritten."""


# --- configuration -------------------------------------------------------------------------


def user_agent(environ: Mapping[str, str] = os.environ, env_file: Path = ENV_FILE) -> str:
    """The declared User-Agent. Fails closed; the value is never put in an error message."""
    value = (
        environ.get("EDGAR_USER_AGENT") or read_env_file(env_file).get("EDGAR_USER_AGENT") or ""
    ).strip()
    if not value:
        raise EdgarConfigError(
            "EDGAR_USER_AGENT is missing or empty (environment or .env). The SEC requires a "
            "declared User-Agent with a contact email, e.g. 'Your Name you@example.com'."
        )
    if "@" not in value:
        raise EdgarConfigError("EDGAR_USER_AGENT must contain a contact email (no '@' found).")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise EdgarConfigError("EDGAR_USER_AGENT contains control characters.")
    return value


def check_url(url: str) -> str:
    """Return the URL if it is https on an allowlisted host (no credentials, no odd port)."""
    parts = urlsplit(url)
    allowed = (
        parts.scheme == "https"
        and parts.hostname in ALLOWED_HOSTS
        and parts.username is None
        and parts.password is None
        and parts.port in (None, 443)
    )
    if not allowed:
        raise HostNotAllowedError(
            f"refused {parts.scheme}://{parts.hostname}: only https://data.sec.gov and "
            "https://www.sec.gov may be contacted"
        )
    return url


# --- URLs from structured fields only ------------------------------------------------------


def submissions_url(cik: str) -> str:
    if not CIK_RE.match(cik):
        raise EdgarError(f"invalid CIK {cik!r}: expected 10 digits")
    return f"https://data.sec.gov/submissions/CIK{cik}.json"


def extra_submissions_url(name: str) -> str:
    """Older filings live in extra pages named in the submissions JSON (filings.files)."""
    if not EXTRA_FILE_RE.match(name):
        raise EdgarError(f"unexpected submissions page name {name!r}")
    return f"https://data.sec.gov/submissions/{name}"


def document_url(cik: str, accession_no: str, primary_document: str) -> str:
    """Archives URL: CIK without leading zeros, accession number without dashes."""
    if not CIK_RE.match(cik):
        raise EdgarError(f"invalid CIK {cik!r}: expected 10 digits")
    if not ACCESSION_RE.match(accession_no):
        raise EdgarError(f"invalid accession number {accession_no!r}")
    if not DOCUMENT_RE.match(primary_document):
        raise EdgarError(f"invalid primary document name {primary_document!r}")
    folder = accession_no.replace("-", "")
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{folder}/{primary_document}"


# --- rate limiting and HTTP ----------------------------------------------------------------


class RateLimiter:
    """Token bucket: refills `rate` tokens per second up to `capacity`; a request takes one.

    capacity=1 means no bursts: consecutive requests are at least 1/rate seconds apart.
    `clock` and `sleep` are injectable so tests use a fake clock and never really sleep.
    """

    def __init__(
        self,
        rate: float = MAX_REQUESTS_PER_SECOND,
        capacity: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.rate = rate
        self.capacity = capacity
        self._clock = clock
        self._sleep = sleep
        self._tokens = capacity
        self._updated = clock()

    def _refill(self) -> None:
        now = self._clock()
        self._tokens = min(self.capacity, self._tokens + (now - self._updated) * self.rate)
        self._updated = now

    def acquire(self) -> None:
        self._refill()
        if self._tokens < 1.0:
            self._sleep((1.0 - self._tokens) / self.rate)
            self._refill()
            self._tokens = max(self._tokens, 1.0)  # the token we waited for
        self._tokens -= 1.0


def backoff_seconds(attempt: int, jitter: Callable[[float, float], float]) -> float:
    """Exponential backoff (1, 2, 4 s ...) plus up to 1 s of random jitter."""
    return 2.0 ** (attempt - 1) + jitter(0.0, 1.0)


def retry_after_seconds(value: str | None, now: datetime) -> float | None:
    """Parse Retry-After: delta-seconds or an HTTP date. None if absent or unreadable."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, (when - now).total_seconds())


def read_capped(response: httpx.Response, limit: int, url: str) -> bytes:
    """Read the (decompressed) body, refusing anything larger than `limit` bytes."""
    declared = response.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise EdgarError(f"GET {url}: response of {declared} bytes exceeds the {limit}-byte cap")
    body = bytearray()
    for chunk in response.iter_bytes():
        body += chunk
        if len(body) > limit:
            raise EdgarError(f"GET {url}: response exceeds the {limit}-byte cap; refused")
    return bytes(body)


class EdgarClient:
    """The ONLY way this module talks to the network: allowlist, limiter, retries, caps."""

    def __init__(
        self,
        agent: str,
        transport: httpx.BaseTransport | None = None,
        limiter: RateLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[float, float], float] = random.uniform,
        max_bytes: int = MAX_RESPONSE_BYTES,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._http = httpx.Client(
            transport=transport,
            headers={"User-Agent": agent, "Accept-Encoding": "gzip, deflate"},
            timeout=TIMEOUT,
            follow_redirects=False,  # redirects are checked against the allowlist by hand
        )
        self._limiter = limiter or RateLimiter(sleep=sleep)
        self._sleep = sleep
        self._jitter = jitter
        self._max_bytes = max_bytes
        self._now = now
        self.requests = 0

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self._http.close()

    def get(self, url: str) -> bytes:
        current = check_url(url)
        for _ in range(MAX_REDIRECTS + 1):
            body, location = self._get_once(current)
            if location is None:
                return body
            target = urljoin(current, location)
            try:
                current = check_url(target)
            except HostNotAllowedError as exc:
                raise HostNotAllowedError(f"redirect from {current} {exc}") from None
        raise EdgarError(f"GET {url}: more than {MAX_REDIRECTS} redirects")

    def _get_once(self, url: str) -> tuple[bytes, str | None]:
        """One logical request with retries. Returns (body, None) or (b"", redirect target)."""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self._limiter.acquire()  # every attempt, retries included, waits its turn
            self.requests += 1
            try:
                with self._http.stream("GET", url) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise EdgarError(f"GET {url}: redirect without a Location header")
                        return b"", location
                    if response.status_code in (429, 503):
                        reason = f"HTTP {response.status_code}"
                        hinted = retry_after_seconds(
                            response.headers.get("retry-after"), self._now()
                        )
                    elif response.status_code == 200:
                        return read_capped(response, self._max_bytes, url), None
                    else:
                        raise EdgarError(f"GET {url}: HTTP {response.status_code}")
            except httpx.TransportError as exc:  # timeouts, resets, DNS: retry
                reason, hinted = type(exc).__name__, None
            if attempt == MAX_ATTEMPTS:
                break
            wait = backoff_seconds(attempt, self._jitter)
            if hinted is not None:
                if hinted > MAX_RETRY_WAIT_S:
                    raise EdgarError(
                        f"GET {url}: {reason}, server asked to wait {hinted:.0f} s "
                        f"(Retry-After); giving up, try again later"
                    )
                wait = max(wait, hinted)
            self._sleep(wait)
        raise EdgarError(f"GET {url}: gave up after {MAX_ATTEMPTS} attempts (last: {reason})")


# --- corpus, filings and the manifest ------------------------------------------------------


class Company(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    ticker: str = Field(pattern=r"^[A-Z][A-Z.\-]{0,9}$")
    cik: str = Field(pattern=CIK_RE.pattern)
    note: str | None = None  # why a CIK was set by hand instead of from the ticker


class Selection(BaseModel):
    """Which filings make up the corpus: the latest `filings_per_company` 10-Ks per company
    whose year is at most `max_year`, so every company covers the same years."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    filings_per_company: int = Field(default=FILINGS_PER_COMPANY, gt=0)
    max_year: int | None = None


DEFAULT_SELECTION = Selection()  # 5 per company, no year cap (tests); the CLI reads corpus.toml


def fiscal_year(report_date: date) -> int:
    """YEAR_DEFINITION: J&J's year ending Sunday 1 Jan 2023 is 2022, not 2023."""
    if report_date.month == 1 and report_date.day <= 7:
        return report_date.year - 1
    return report_date.year


class Filing(BaseModel):
    """One 10-K row from the submissions JSON, validated before it can shape a URL or path."""

    model_config = ConfigDict(frozen=True)

    accession_no: str = Field(pattern=ACCESSION_RE.pattern)
    form: Literal["10-K"]
    filing_date: date
    report_date: date
    primary_document: str = Field(pattern=DOCUMENT_RE.pattern, max_length=200)

    @property
    def year(self) -> int:
        return fiscal_year(self.report_date)


class ManifestEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    company: str
    ticker: str
    cik: str = Field(pattern=CIK_RE.pattern)
    year: int
    report_date: date
    filing_date: date
    form: Literal["10-K"]
    accession_no: str = Field(pattern=ACCESSION_RE.pattern)
    primary_document: str = Field(pattern=DOCUMENT_RE.pattern, max_length=200)
    source_url: str
    sha256: str = Field(pattern=SHA256_RE.pattern)
    bytes: int = Field(gt=0)
    downloaded_at: datetime

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.year != fiscal_year(self.report_date):
            raise ValueError(f"year {self.year} does not follow the year definition")
        # An edited manifest can't point the downloader anywhere else.
        expected = document_url(self.cik, self.accession_no, self.primary_document)
        if self.source_url != expected:
            raise ValueError(f"source_url must be {expected}")
        return self


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = (
        "Warden corpus lockfile: the primary 10-K document of each filing. Reruns verify "
        "these files by sha256; they never re-select filings from EDGAR."
    )
    year_definition: str = YEAR_DEFINITION
    selection: Selection = Field(default_factory=Selection)  # rule the filings were chosen by
    filings: list[ManifestEntry]

    @field_validator("filings")
    @classmethod
    def _unique(cls, filings: list[ManifestEntry]) -> list[ManifestEntry]:
        accessions = [f.accession_no for f in filings]
        if len(accessions) != len(set(accessions)):
            raise ValueError("duplicate accession_no in manifest")
        return filings


def load_corpus(path: Path = CORPUS_FILE) -> list[Company]:
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    return [Company(**row) for row in data.get("company", [])]


def load_selection(path: Path = CORPUS_FILE) -> Selection:
    with path.open("rb") as fh:
        return Selection(**tomllib.load(fh).get("selection", {}))


def load_manifest(path: Path = MANIFEST_FILE) -> Manifest | None:
    if not path.exists():
        return None
    return Manifest.model_validate_json(path.read_text(encoding="utf-8"))


def save_manifest(manifest: Manifest, path: Path = MANIFEST_FILE) -> None:
    ordered = sorted(manifest.filings, key=lambda f: (f.ticker, -f.year))
    data = manifest.model_copy(update={"filings": ordered}).model_dump(mode="json")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(path)


def ten_k_filings(columns: Mapping[str, Sequence[Any]]) -> list[Filing]:
    """Rows whose form is exactly "10-K" (10-K/A, 10-KT and 10-K405 are excluded)."""
    rows = zip(
        columns["form"],
        columns["accessionNumber"],
        columns["filingDate"],
        columns["reportDate"],
        columns["primaryDocument"],
        strict=True,
    )
    filings: list[Filing] = []
    for form, accession, filed, reported, document in rows:
        if form != FORM:
            continue
        if not reported:
            raise EdgarError(f"10-K {accession} has no reportDate, so it has no year")
        filings.append(
            Filing(
                accession_no=accession,
                form=FORM,
                filing_date=filed,
                report_date=reported,
                primary_document=document,
            )
        )
    return filings


def select_latest(
    filings: Sequence[Filing], count: int = FILINGS_PER_COMPANY, max_year: int | None = None
) -> list[Filing]:
    """The `count` most recent by reportDate with year <= max_year. Fewer, or two in one
    year, is an error: never a guess."""
    eligible = [f for f in filings if max_year is None or f.year <= max_year]
    if len(eligible) < count:
        limit = f" with year <= {max_year}" if max_year is not None else ""
        raise EdgarError(f"only {len(eligible)} 10-K filings found{limit}; need {count}")
    latest = sorted(eligible, key=lambda f: (f.report_date, f.filing_date), reverse=True)[:count]
    years = [f.year for f in latest]
    if len(set(years)) != len(years):
        raise EdgarError(f"two 10-K filings share a report year {sorted(years)}; resolve by hand")
    return latest


def fetch_10k_filings(
    client: EdgarClient, cik: str, selection: Selection = DEFAULT_SELECTION
) -> list[Filing]:
    """Read the submissions JSON (and older pages if needed) and select the latest 10-Ks."""
    data = json.loads(client.get(submissions_url(cik)))
    if int(data.get("cik", -1)) != int(cik):
        raise EdgarError(f"submissions JSON for CIK {cik} names CIK {data.get('cik')!r}")
    filings = ten_k_filings(data["filings"]["recent"])

    def enough() -> bool:
        cap = selection.max_year
        eligible = [f for f in filings if cap is None or f.year <= cap]
        return len(eligible) >= selection.filings_per_company

    for page in data["filings"].get("files", []):
        if enough():
            break  # pages hold older filings; we already have enough newer ones
        filings += ten_k_filings(json.loads(client.get(extra_submissions_url(page["name"]))))
    return select_latest(filings, selection.filings_per_company, selection.max_year)


# --- downloading ---------------------------------------------------------------------------


@dataclass
class Stats:
    downloads: int = 0
    skipped: int = 0
    per_company: dict[str, list[ManifestEntry]] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)


def raw_path(raw_dir: Path, cik: str, accession_no: str, primary_document: str) -> Path:
    return raw_dir / cik / accession_no / primary_document


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def write_atomic(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(body)
    tmp.replace(path)


def ensure_file(
    client: EdgarClient, url: str, path: Path, expected_sha: str | None, stats: Stats
) -> tuple[str, int]:
    """Make sure `path` holds the right bytes. Matching file: skipped, no request made.

    A file on disk that differs from the manifest is an error, never silently replaced.
    """
    if expected_sha is not None and path.exists():
        actual = sha256_file(path)
        if actual != expected_sha:
            raise IntegrityError(
                f"{path}: sha256 {actual[:12]}... does not match the manifest "
                f"({expected_sha[:12]}...); not overwritten. Investigate, or delete the file "
                "to download it again."
            )
        stats.skipped += 1
        return actual, path.stat().st_size
    body = client.get(url)
    actual = hashlib.sha256(body).hexdigest()
    if expected_sha is not None and actual != expected_sha:
        raise IntegrityError(
            f"{url}: downloaded sha256 {actual[:12]}... does not match the manifest "
            f"({expected_sha[:12]}...); not saved to {path}"
        )
    write_atomic(path, body)
    stats.downloads += 1
    return actual, len(body)


def verify_company(
    client: EdgarClient, entries: list[ManifestEntry], raw_dir: Path, stats: Stats
) -> list[ManifestEntry]:
    ok: list[ManifestEntry] = []
    for entry in entries:
        path = raw_path(raw_dir, entry.cik, entry.accession_no, entry.primary_document)
        try:
            ensure_file(client, entry.source_url, path, entry.sha256, stats)
            ok.append(entry)
        except EdgarError as exc:
            stats.failures.append(f"{entry.ticker} {entry.year}: {exc}")
    return ok


def select_company(
    client: EdgarClient,
    company: Company,
    raw_dir: Path,
    stats: Stats,
    now: Callable[[], datetime],
    selection: Selection = DEFAULT_SELECTION,
) -> list[ManifestEntry]:
    new: list[ManifestEntry] = []
    for filing in fetch_10k_filings(client, company.cik, selection):
        url = document_url(company.cik, filing.accession_no, filing.primary_document)
        path = raw_path(raw_dir, company.cik, filing.accession_no, filing.primary_document)
        sha, size = ensure_file(client, url, path, None, stats)
        new.append(
            ManifestEntry(
                company=company.name,
                ticker=company.ticker,
                cik=company.cik,
                year=filing.year,
                report_date=filing.report_date,
                filing_date=filing.filing_date,
                form=FORM,
                accession_no=filing.accession_no,
                primary_document=filing.primary_document,
                source_url=url,
                sha256=sha,
                bytes=size,
                downloaded_at=now().replace(microsecond=0),
            )
        )
    return new


def run_download(
    client: EdgarClient,
    companies: Sequence[Company],
    manifest_path: Path = MANIFEST_FILE,
    raw_dir: Path = RAW_DIR,
    refresh: bool = False,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    selection: Selection = DEFAULT_SELECTION,
) -> Stats:
    """Verify every manifest filing; select new ones only on the first run or with --refresh.

    First run (no manifest): select each company's latest 10-Ks under `selection`. Later
    runs: companies already in the manifest are verified only. A company missing from it is
    selected only with refresh=True. The manifest is saved after each newly selected company.
    """
    manifest = load_manifest(manifest_path)
    bootstrap = manifest is None
    entries = list(manifest.filings) if manifest else []
    stats = Stats()
    for company in companies:
        have = [e for e in entries if e.cik == company.cik]
        if have:
            stats.per_company[company.ticker] = verify_company(client, have, raw_dir, stats)
            continue
        if not (bootstrap or refresh):
            stats.failures.append(
                f"{company.ticker}: not in the manifest; rerun with --refresh to select it"
            )
            continue
        try:
            new = select_company(client, company, raw_dir, stats, now, selection)
        except EdgarError as exc:
            stats.failures.append(f"{company.ticker}: {exc}")
            continue
        entries += new
        stats.per_company[company.ticker] = new
        save_manifest(Manifest(selection=selection, filings=entries), manifest_path)
    return stats


def summary(companies: Sequence[Company], stats: Stats, requests: int) -> str:
    lines = ["EDGAR download summary", ""]
    total_files = total_bytes = 0
    for company in companies:
        got = stats.per_company.get(company.ticker, [])
        years = sorted(e.year for e in got)
        span = f"{years[0]}-{years[-1]}" if years else "-"
        size = sum(e.bytes for e in got)
        total_files += len(got)
        total_bytes += size
        lines.append(
            f"  {company.ticker:<5} {company.name:<28} {len(got)} filings  {span:<9}  "
            f"{size:>12,} bytes"
        )
    lines += [
        "",
        f"Filings: {total_files}   Total bytes: {total_bytes:,} ({total_bytes / 2**20:.1f} MiB)",
        f"Requests made: {requests}   Downloaded: {stats.downloads}   "
        f"Skipped (sha256 verified, no request): {stats.skipped}",
        f"Failures: {len(stats.failures)}",
    ]
    lines += [f"  - {reason}" for reason in stats.failures]
    return "\n".join(lines)


# --- one-time ticker -> CIK resolution ----------------------------------------------------

CORPUS_HEADER = """\
# Warden corpus: companies whose 10-K filings make up the document set (Phase 1).
# CIKs were resolved once from https://www.sec.gov/files/company_tickers.json with
#   uv run python -m warden.ingest.edgar resolve
# and are committed: a ticker can move to another company, a CIK never changes.
# `resolve` only fills in missing CIKs; a CIK set by hand keeps its `note` explaining why.
#
# [selection]: each company contributes its latest `filings_per_company` 10-Ks whose year is
# at most `max_year` (year as defined in warden/ingest/edgar.py: YEAR_DEFINITION), so every
# company covers the same fiscal years.
"""


def resolve_companies(client: EdgarClient, rows: Sequence[Mapping[str, str]]) -> list[Company]:
    """Fill in name and CIK for rows that have none. Rows with a CIK (e.g. a documented
    override) are kept exactly as they are, so rerunning this never undoes a decision."""
    missing = [row for row in rows if not row.get("cik")]
    by_ticker: dict[str, Mapping[str, Any]] = {}
    if missing:
        data = json.loads(client.get(TICKERS_URL))
        by_ticker = {row["ticker"].upper(): row for row in data.values()}
        unknown = [r["ticker"] for r in missing if r["ticker"].upper() not in by_ticker]
        if unknown:
            raise EdgarError(f"tickers not in company_tickers.json: {', '.join(unknown)}")
    companies = []
    for row in rows:
        if row.get("cik"):
            companies.append(Company(**row))
            continue
        found = by_ticker[row["ticker"].upper()]
        companies.append(
            Company(
                name=found["title"],
                ticker=row["ticker"].upper(),
                cik=f"{int(found['cik_str']):010d}",
            )
        )
    return companies


def toml_string(value: str) -> str:
    return json.dumps(value)  # a JSON string literal is a valid TOML basic string


def render_corpus(companies: Sequence[Company], selection: Selection) -> str:
    head = CORPUS_HEADER + "\n[selection]\n"
    head += f"filings_per_company = {selection.filings_per_company}\n"
    if selection.max_year is not None:
        head += f"max_year = {selection.max_year}\n"
    blocks = []
    for c in companies:
        block = f'[[company]]\nname = {toml_string(c.name)}\nticker = "{c.ticker}"\n'
        block += f'cik = "{c.cik}"\n'
        if c.note:
            block += f"note = {toml_string(c.note)}\n"
        blocks.append(block)
    return head + "\n" + "\n".join(blocks)


# --- CLI -----------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m warden.ingest.edgar")
    commands = parser.add_subparsers(dest="command", required=True)
    download = commands.add_parser("download", help="download/verify the corpus filings")
    download.add_argument(
        "--refresh",
        action="store_true",
        help="read submissions again for companies missing from the manifest (only those)",
    )
    commands.add_parser("resolve", help="one-time: resolve corpus.toml tickers to CIKs")
    args = parser.parse_args(argv)

    try:
        agent = user_agent()
    except EdgarConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    with EdgarClient(agent) as client:
        if args.command == "resolve":
            with CORPUS_FILE.open("rb") as fh:
                rows = tomllib.load(fh)["company"]
            companies = resolve_companies(client, rows)
            text = render_corpus(companies, load_selection())
            CORPUS_FILE.write_text(text, encoding="utf-8", newline="\n")
            for c in companies:
                print(f"{c.ticker:<5} {c.cik}  {c.name}")
            print(f"Requests made: {client.requests}")
            return 0
        companies = load_corpus()
        stats = run_download(client, companies, refresh=args.refresh, selection=load_selection())
        print(summary(companies, stats, client.requests))
    return 1 if stats.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
