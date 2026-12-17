"""EDGAR downloader: selection, URLs, allowlist, fair access, retries, integrity. No network:
every request goes to an httpx.MockTransport, and a fake clock replaces real sleeping."""

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from warden.ingest.edgar import (
    Company,
    EdgarClient,
    EdgarConfigError,
    EdgarError,
    Filing,
    HostNotAllowedError,
    Manifest,
    ManifestEntry,
    RateLimiter,
    Selection,
    check_url,
    document_url,
    fetch_10k_filings,
    fiscal_year,
    load_manifest,
    render_corpus,
    resolve_companies,
    run_download,
    save_manifest,
    select_latest,
    ten_k_filings,
    user_agent,
)

AGENT = "Test Agent test@example.com"
CIK = "0000320193"
APPLE = Company(name="Apple Inc.", ticker="AAPL", cik=CIK)
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


Handler = Callable[[httpx.Request], httpx.Response]


def make_client(handler: Handler, clock: FakeClock | None = None, **kwargs) -> EdgarClient:
    clock = clock or FakeClock()
    return EdgarClient(
        AGENT,
        transport=httpx.MockTransport(handler),
        limiter=RateLimiter(clock=clock.now, sleep=clock.sleep),
        sleep=clock.sleep,
        jitter=lambda low, high: 0.0,  # deterministic backoff in tests
        now=lambda: NOW,
        **kwargs,
    )


def columns(rows: list[tuple[str, str, str, str, str]]) -> dict[str, list[str]]:
    """rows: (form, accessionNumber, filingDate, reportDate, primaryDocument)."""
    keys = ["form", "accessionNumber", "filingDate", "reportDate", "primaryDocument"]
    return {key: [row[i] for row in rows] for i, key in enumerate(keys)}


def ten_k(year: int, n: int = 1, form: str = "10-K") -> tuple[str, str, str, str, str]:
    return (
        form,
        f"0000320193-{year % 100:02d}-{n:06d}",
        f"{year}-11-0{n}",
        f"{year}-09-2{n}",
        f"aapl-{year}092{n}.htm",
    )


# --- selection ------------------------------------------------------------------------------


def test_only_exact_10k_rows_are_kept() -> None:
    rows = [ten_k(2025), ten_k(2025, 2, "10-K/A"), ten_k(2024, 3, "10-Q"), ten_k(2024, 4, "10-KT")]
    filings = ten_k_filings(columns(rows))
    assert [f.accession_no for f in filings] == ["0000320193-25-000001"]


def test_latest_five_by_report_date_whatever_the_input_order() -> None:
    rows = [ten_k(y) for y in (2019, 2023, 2021, 2025, 2020, 2024, 2022)]
    latest = select_latest(ten_k_filings(columns(rows)))
    assert [f.year for f in latest] == [2025, 2024, 2023, 2022, 2021]


def test_year_is_the_calendar_year_of_report_date() -> None:
    walmart = Filing(
        accession_no="0000104169-26-000005",
        form="10-K",
        filing_date="2026-03-13",
        report_date="2026-01-31",
        primary_document="wmt-20260131.htm",
    )
    assert walmart.year == 2026  # filed in 2026, period ends 31 Jan 2026


@pytest.mark.parametrize(
    ("report_date", "year"),
    [
        ("2023-01-01", 2022),  # J&J: 52/53-week year ending Sunday 1 Jan 2023 is fiscal 2022
        ("2022-01-02", 2021),  # J&J: year ending Sunday 2 Jan 2022 is fiscal 2021
        ("2023-12-31", 2023),  # J&J: year ending Sunday 31 Dec 2023 is fiscal 2023
        ("2026-01-31", 2026),  # Walmart: late January stays the reportDate's calendar year
        ("2026-01-25", 2026),  # NVIDIA: likewise
        ("2025-09-27", 2025),  # Apple
        ("2024-01-08", 2024),  # the rule covers 1-7 January only
    ],
)
def test_year_definition(report_date: str, year: int) -> None:
    assert fiscal_year(date.fromisoformat(report_date)) == year


def test_jnj_latest_five_get_five_distinct_years() -> None:
    dates = ["2025-12-28", "2024-12-29", "2023-12-31", "2023-01-01", "2022-01-02", "2021-01-03"]
    rows = [
        ("10-K", f"0000200406-{i:02d}-000001", d, d, f"jnj-{d.replace('-', '')}.htm")
        for i, d in enumerate(dates, start=20)
    ]
    latest = select_latest(ten_k_filings(columns(rows)), max_year=2025)
    assert [f.year for f in latest] == [2025, 2024, 2023, 2022, 2021]


def test_max_year_gives_every_company_the_same_years() -> None:
    rows = [ten_k(y) for y in range(2019, 2027)]  # Apple: FY2026 is already filed
    latest = select_latest(ten_k_filings(columns(rows)), count=5, max_year=2025)
    assert [f.year for f in latest] == [2025, 2024, 2023, 2022, 2021]


def test_max_year_can_leave_too_few_and_that_is_an_error() -> None:
    rows = [ten_k(y) for y in (2022, 2023, 2024, 2025, 2026)]
    with pytest.raises(EdgarError, match="only 4 10-K filings found with year <= 2025; need 5"):
        select_latest(ten_k_filings(columns(rows)), count=5, max_year=2025)


def test_fewer_than_five_is_an_error_not_a_guess() -> None:
    with pytest.raises(EdgarError, match="only 4 10-K filings found; need 5"):
        select_latest(ten_k_filings(columns([ten_k(y) for y in (2022, 2023, 2024, 2025)])))


def test_two_10ks_in_one_report_year_is_an_error() -> None:
    rows = [ten_k(2025), ten_k(2025, 2), ten_k(2024), ten_k(2023), ten_k(2022)]
    with pytest.raises(EdgarError, match="share a report year"):
        select_latest(ten_k_filings(columns(rows)))


def test_older_submissions_pages_are_read_when_recent_has_too_few() -> None:
    first = {"cik": "320193", "filings": {"recent": columns([ten_k(2025), ten_k(2024)]),
             "files": [{"name": "CIK0000320193-submissions-001.json"}]}}  # fmt: skip
    page = columns([ten_k(y) for y in (2023, 2022, 2021, 2020)])
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        body = first if request.url.path.endswith(f"CIK{CIK}.json") else page
        return httpx.Response(200, json=body)

    with make_client(handler) as client:
        latest = fetch_10k_filings(client, CIK)
    assert [f.year for f in latest] == [2025, 2024, 2023, 2022, 2021]
    assert seen == [
        "/submissions/CIK0000320193.json",
        "/submissions/CIK0000320193-submissions-001.json",
    ]


# --- URLs -----------------------------------------------------------------------------------


def test_archives_url_drops_cik_zeros_and_accession_dashes() -> None:
    url = document_url(CIK, "0000320193-25-000079", "aapl-20250927.htm")
    assert url == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019325000079/aapl-20250927.htm"
    )


@pytest.mark.parametrize(
    "name", ["../../etc/passwd", "a/b.htm", "..htm", "a..htm", "x.htm?y=1", "x htm", ""]
)
def test_primary_document_names_that_could_escape_are_rejected(name: str) -> None:
    with pytest.raises(EdgarError, match="invalid primary document name"):
        document_url(CIK, "0000320193-25-000079", name)


# --- allowlist ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://www.sec.gov/Archives/x",
        "https://evil.example/x",
        "https://www.sec.gov.evil.example/x",
        "https://user:pw@www.sec.gov/x",
        "https://www.sec.gov:8443/x",
        "https://sec.gov/x",
    ],
)
def test_allowlist_rejects_everything_else(url: str) -> None:
    with pytest.raises(HostNotAllowedError):
        check_url(url)


def test_allowlist_accepts_the_two_sec_hosts() -> None:
    assert check_url("https://data.sec.gov/submissions/CIK0000320193.json")
    assert check_url("https://www.sec.gov/Archives/edgar/data/320193/x.htm")


def test_disallowed_host_is_refused_before_any_request() -> None:
    calls: list[httpx.Request] = []
    with make_client(lambda r: calls.append(r) or httpx.Response(200)) as client:
        with pytest.raises(HostNotAllowedError):
            client.get("https://evil.example/x")
        assert client.requests == 0
    assert calls == []


def test_cross_host_redirect_is_refused_and_not_followed() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(302, headers={"Location": "https://evil.example/steal"})

    with (
        make_client(handler) as client,
        pytest.raises(HostNotAllowedError, match="redirect from"),
    ):
        client.get("https://www.sec.gov/Archives/x.htm")
    assert hosts == ["www.sec.gov"]


def test_same_host_redirect_is_followed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old.htm":
            return httpx.Response(301, headers={"Location": "/new.htm"})
        return httpx.Response(200, content=b"filing")

    with make_client(handler) as client:
        assert client.get("https://www.sec.gov/old.htm") == b"filing"
        assert client.requests == 2


# --- User-Agent -----------------------------------------------------------------------------


def test_user_agent_is_sent_on_every_request() -> None:
    agents: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        agents.append(request.headers["user-agent"])
        return httpx.Response(200, content=b"ok")

    with make_client(handler) as client:
        client.get("https://www.sec.gov/a")
        client.get("https://data.sec.gov/b")
    assert agents == [AGENT, AGENT]


def test_missing_user_agent_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(EdgarConfigError, match="EDGAR_USER_AGENT is missing"):
        user_agent(environ={}, env_file=tmp_path / "none.env")


def test_user_agent_without_email_fails_closed_and_is_not_echoed(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("EDGAR_USER_AGENT=SecretName NoEmail\n")
    with pytest.raises(EdgarConfigError) as info:
        user_agent(environ={}, env_file=env)
    assert "no '@' found" in str(info.value)
    assert "SecretName" not in str(info.value)


def test_user_agent_with_control_characters_is_rejected() -> None:
    with pytest.raises(EdgarConfigError, match="control characters"):
        user_agent(environ={"EDGAR_USER_AGENT": "a@b.c\r\nX-Injected: 1"})


def test_user_agent_from_environment_wins_over_dotenv(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("EDGAR_USER_AGENT=File Agent file@example.com\n")
    assert user_agent(environ={"EDGAR_USER_AGENT": AGENT}, env_file=env) == AGENT


# --- rate limiting and retries ------------------------------------------------------------


def test_rate_limiter_never_exceeds_five_per_second() -> None:
    clock = FakeClock()
    limiter = RateLimiter(rate=5.0, clock=clock.now, sleep=clock.sleep)
    times = []
    for _ in range(25):
        limiter.acquire()
        times.append(clock.now())
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    assert min(gaps) >= 0.2 - 1e-9
    for i in range(len(times) - 5):  # any 6 requests span at least 1 second
        assert times[i + 5] - times[i] >= 1.0 - 1e-9


def test_rate_limiter_does_not_wait_after_an_idle_period() -> None:
    clock = FakeClock()
    limiter = RateLimiter(rate=5.0, clock=clock.now, sleep=clock.sleep)
    limiter.acquire()
    clock.t += 10.0  # idle: tokens refill, but capacity 1 means no burst afterwards
    limiter.acquire()
    limiter.acquire()
    assert clock.sleeps == [pytest.approx(0.2)]


def test_429_with_retry_after_is_retried_then_succeeds() -> None:
    clock = FakeClock()
    replies = iter(
        [httpx.Response(429, headers={"Retry-After": "2"}), httpx.Response(200, content=b"ok")]
    )
    with make_client(lambda r: next(replies), clock) as client:
        assert client.get("https://data.sec.gov/x") == b"ok"
        assert client.requests == 2
    assert 2.0 in clock.sleeps  # Retry-After (2 s) beats the 1 s backoff


def test_503_without_retry_after_backs_off_exponentially_then_gives_up() -> None:
    clock = FakeClock()
    with make_client(lambda r: httpx.Response(503), clock) as client:
        with pytest.raises(EdgarError, match="gave up after 4 attempts \\(last: HTTP 503\\)"):
            client.get("https://data.sec.gov/x")
        assert client.requests == 4
    assert [s for s in clock.sleeps if s >= 1.0] == [1.0, 2.0, 4.0]


def test_very_long_retry_after_gives_up_at_once() -> None:
    with make_client(lambda r: httpx.Response(429, headers={"Retry-After": "3600"})) as client:
        with pytest.raises(EdgarError, match="asked to wait 3600 s"):
            client.get("https://data.sec.gov/x")
        assert client.requests == 1


def test_http_404_is_not_retried() -> None:
    with make_client(lambda r: httpx.Response(404)) as client:
        with pytest.raises(EdgarError, match="HTTP 404"):
            client.get("https://www.sec.gov/x")
        assert client.requests == 1


def test_oversized_response_is_refused() -> None:
    oversized = make_client(lambda r: httpx.Response(200, content=b"x" * 11), max_bytes=10)
    with oversized as client, pytest.raises(EdgarError, match="exceeds the 10-byte cap"):
        client.get("https://www.sec.gov/x")


# --- manifest, idempotency and integrity -------------------------------------------------


def fake_edgar(docs: dict[str, bytes]) -> tuple[Handler, list[str]]:
    """Submissions JSON for APPLE with one 10-K per entry of `docs` (year -> bytes)."""
    rows = [ten_k(int(year)) for year in docs]
    by_name = {row[4]: docs[row[3][:4]] for row in rows}
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.host == "data.sec.gov":
            return httpx.Response(200, json={"cik": "320193", "filings": {"recent": columns(rows)}})
        return httpx.Response(200, content=by_name[request.url.path.rsplit("/", 1)[1]])

    return handler, seen


DOCS = {str(y): f"10-K for {y}".encode() for y in range(2020, 2026)}


def test_second_run_makes_zero_requests(tmp_path: Path) -> None:
    manifest, raw = tmp_path / "manifest.json", tmp_path / "raw"
    handler, _ = fake_edgar(DOCS)
    with make_client(handler) as client:
        first = run_download(client, [APPLE], manifest, raw, now=lambda: NOW)
        assert (client.requests, first.downloads, first.failures) == (6, 5, [])
    saved = load_manifest(manifest)
    assert saved is not None and [f.year for f in saved.filings] == [2025, 2024, 2023, 2022, 2021]
    entry = saved.filings[0]
    path = raw / CIK / entry.accession_no / entry.primary_document
    assert path.read_bytes() == b"10-K for 2025"
    assert entry.sha256 == hashlib.sha256(b"10-K for 2025").hexdigest()

    with make_client(handler) as client:
        second = run_download(client, [APPLE], manifest, raw, now=lambda: NOW)
        assert (client.requests, second.downloads, second.skipped) == (0, 0, 5)
    assert load_manifest(manifest) == saved  # verified, never re-selected


def test_tampered_file_is_an_error_that_names_it_and_is_not_overwritten(tmp_path: Path) -> None:
    manifest, raw = tmp_path / "manifest.json", tmp_path / "raw"
    handler, _ = fake_edgar(DOCS)
    with make_client(handler) as client:
        run_download(client, [APPLE], manifest, raw, now=lambda: NOW)
    entry = load_manifest(manifest).filings[0]  # type: ignore[union-attr]
    path = raw / CIK / entry.accession_no / entry.primary_document
    path.write_bytes(b"tampered")

    with make_client(handler) as client:
        stats = run_download(client, [APPLE], manifest, raw, now=lambda: NOW)
        assert client.requests == 0
    assert len(stats.failures) == 1
    assert str(path) in stats.failures[0] and "does not match the manifest" in stats.failures[0]
    assert path.read_bytes() == b"tampered"


def test_changed_bytes_on_edgar_are_not_saved_over_the_manifest(tmp_path: Path) -> None:
    manifest, raw = tmp_path / "manifest.json", tmp_path / "raw"
    handler, _ = fake_edgar(DOCS)
    with make_client(handler) as client:
        run_download(client, [APPLE], manifest, raw, now=lambda: NOW)
    entry = load_manifest(manifest).filings[0]  # type: ignore[union-attr]
    path = raw / CIK / entry.accession_no / entry.primary_document
    path.unlink()

    changed, _ = fake_edgar({**DOCS, "2025": b"silently edited upstream"})
    with make_client(changed) as client:
        stats = run_download(client, [APPLE], manifest, raw, now=lambda: NOW)
    assert "downloaded sha256" in stats.failures[0]
    assert not path.exists()


def test_company_missing_from_manifest_needs_refresh(tmp_path: Path) -> None:
    manifest, raw = tmp_path / "manifest.json", tmp_path / "raw"
    save_manifest(Manifest(filings=[]), manifest)
    handler, seen = fake_edgar(DOCS)
    with make_client(handler) as client:
        stats = run_download(client, [APPLE], manifest, raw, now=lambda: NOW)
    assert seen == [] and "rerun with --refresh" in stats.failures[0]

    with make_client(handler) as client:
        stats = run_download(client, [APPLE], manifest, raw, refresh=True, now=lambda: NOW)
    assert stats.failures == [] and stats.downloads == 5


def test_manifest_entry_cannot_point_at_another_url() -> None:
    good = {
        "company": "Apple Inc.",
        "ticker": "AAPL",
        "cik": CIK,
        "year": 2025,
        "report_date": "2025-09-27",
        "filing_date": "2025-10-31",
        "form": "10-K",
        "accession_no": "0000320193-25-000079",
        "primary_document": "aapl-20250927.htm",
        "source_url": document_url(CIK, "0000320193-25-000079", "aapl-20250927.htm"),
        "sha256": "0" * 64,
        "bytes": 1,
        "downloaded_at": "2026-12-17T12:00:00Z",
    }
    ManifestEntry(**good)
    with pytest.raises(ValidationError, match="source_url must be"):
        ManifestEntry(**{**good, "source_url": "https://evil.example/aapl.htm"})
    with pytest.raises(ValidationError, match="does not follow the year definition"):
        ManifestEntry(**{**good, "year": 2026})


def test_manifest_json_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "m.json"
    save_manifest(Manifest(filings=[]), path)
    data = json.loads(path.read_text())
    assert data["year_definition"].startswith("year = calendar year of reportDate")
    assert load_manifest(path) == Manifest(filings=[])


def test_resolve_keeps_a_documented_cik_override() -> None:
    tickers = {"0": {"cik_str": 2115436, "ticker": "XOM", "title": "ExxonMobil Holdings Corp"},
               "1": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}  # fmt: skip
    rows = [
        {"name": "EXXON MOBIL CORP", "ticker": "XOM", "cik": "0000034088", "note": "override"},
        {"ticker": "AAPL"},
    ]
    with make_client(lambda r: httpx.Response(200, json=tickers)) as client:
        companies = resolve_companies(client, rows)
    assert [(c.ticker, c.cik) for c in companies] == [("XOM", "0000034088"), ("AAPL", CIK)]
    text = render_corpus(companies, Selection(max_year=2025))
    assert 'note = "override"' in text and "max_year = 2025" in text


def test_resolve_makes_no_request_when_every_cik_is_set() -> None:
    calls: list[httpx.Request] = []
    with make_client(lambda r: calls.append(r) or httpx.Response(500)) as client:
        resolve_companies(client, [{"name": "Apple Inc.", "ticker": "AAPL", "cik": CIK}])
    assert calls == []
