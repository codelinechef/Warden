# 10 · Phase 1 · A polite, reproducible EDGAR downloader

## 1. What we built

`warden/ingest/edgar.py` downloads the primary 10-K document of 50 filings from SEC EDGAR: 10 companies × fiscal years 2021–2025. It only talks to `https://data.sec.gov` and `https://www.sec.gov`. It sends a declared User-Agent from `.env`, never more than 5 requests per second, and backs off on `429`/`503`. Files land in the git-ignored `data/raw/edgar/<cik>/<accession_no>/<primary_document>`. The committed manifest `evals/datasets/corpus/edgar_manifest.json` records each filing's accession number, URL, sha256 and size, and it *defines* the corpus: reruns verify files against it and make zero requests.

The real first run made **98 requests** and downloaded **260,409,659 bytes (248.3 MiB)**. The second run made **0 requests** and verified all 50 files.

No parsing (P1.3) and no database writes (P1.5) yet.

## 2. Why this

Phase 1's done-when is "50 filings ingested". Everything after it (parsing, chunks, embeddings, the golden set, every eval number) depends on *which bytes* we ingested. So the download has to be:
- **Reproducible.** "The latest 10-Ks" changes every few months. Results from January must point at the same documents as results from March.
- **Polite.** The SEC publishes fair-access rules and blocks clients that ignore them.
- **Safe.** In Warden's threat model, documents are the attack surface. The Build Plan's corpus includes ~150 *poisoned* filings for the attack suites. The component that fetches documents must never let a document's content decide what gets fetched next, or where it's written.

## 3. How it works under the hood

### EDGAR in five terms

| Term | Example | What it is |
| --- | --- | --- |
| CIK | `0000320193` | The SEC's permanent company ID, 10 digits zero-padded |
| Submissions JSON | `data.sec.gov/submissions/CIK0000320193.json` | A company's filings as parallel arrays: `form[i]`, `accessionNumber[i]`, `reportDate[i]`, `primaryDocument[i]` describe filing *i* |
| Accession number | `0000320193-25-000079` | The ID of one filing |
| Primary document | `aapl-20250927.htm` | The main file inside a filing |
| Archives URL | `www.sec.gov/Archives/edgar/data/320193/000032019325000079/aapl-20250927.htm` | CIK **without** zeros / accession **without** dashes / document |

The submissions JSON's `recent` block holds about the last 1,000 filings. JPMorgan files thousands of prospectus supplements, so its 10-Ks from four and five years ago are on older *pages* (`filings.files`, e.g. `CIK0000019617-submissions-001.json`). The downloader reads pages only until it has enough 10-Ks.

```mermaid
flowchart LR
    T[corpus.toml<br/>10 CIKs + max_year] --> S["submissions JSON<br/>(data.sec.gov)"]
    S --> F["form == '10-K' exactly<br/>validate every field"]
    F --> Y["year rule, year <= 2025,<br/>latest 5"]
    Y --> U["Archives URL from<br/>CIK + accession + doc name"]
    U --> D["download (www.sec.gov)<br/>size cap, sha256"]
    D --> R[(data/raw/edgar/...)]
    D --> M[edgar_manifest.json<br/>committed]
    M -. rerun .-> V{"file on disk,<br/>sha256 matches?"}
    V -->|yes| K[skip, 0 requests]
    V -->|no| E[error naming the file]
```

### Which year is a filing?

Fiscal years end on different dates:
- Apple: the last Saturday of September (27 Sep 2025).
- Microsoft: 30 June.
- NVIDIA and Walmart: late January (25 Jan 2026, 31 Jan 2026).
- Amazon, JPMorgan, Exxon, Coca-Cola, Caterpillar: 31 December.
- Johnson & Johnson: a **52/53-week** year ending on the Sunday nearest 31 December.

We defined `year` = calendar year of the reportDate (the period of report), which is in the JSON for every filing. The real preview showed J&J's problem:

```
JNJ      0000200406 name='JOHNSON & JOHNSON' 10-Ks found=8 pages=2
           report 2023-12-31  filed 2024-02-16
           report 2023-01-01  filed 2023-02-16
           report 2022-01-02  filed 2022-02-17
```

Two "2023"s. So the rule gained one clause (D-014):

```python
# warden/ingest/edgar.py
def fiscal_year(report_date: date) -> int:
    """YEAR_DEFINITION: J&J's year ending Sunday 1 Jan 2023 is 2022, not 2023."""
    if report_date.month == 1 and report_date.day <= 7:
        return report_date.year - 1
    return report_date.year
```

Walmart's and NVIDIA's year ends (25–31 January) are untouched. A cap of `max_year = 2025` in `config/corpus.toml` gives every company the same five year labels. Without it, Apple, Microsoft, NVIDIA and Walmart, whose FY2026 10-Ks are already filed, would have covered 2022–2026.

### Fair access: who you are, how fast you go

**Declared User-Agent.** The SEC asks automated clients to identify themselves with a name and email, so it can contact you before blocking you. We read `EDGAR_USER_AGENT` from `.env` and fail closed. The value is never put in an error message:

```python
# warden/ingest/edgar.py (user_agent)
if "@" not in value:
    raise EdgarConfigError("EDGAR_USER_AGENT must contain a contact email (no '@' found).")
if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
    raise EdgarConfigError("EDGAR_USER_AGENT contains control characters.")
```

The control-character check stops a value like `a@b.c\r\nX-Other: 1` from smuggling an extra header into the request.

**Token bucket.** Imagine a bucket that refills at 5 tokens per second and holds at most 1. Every request must take a token; with none available, it waits for the next one. Capacity 1 means no bursts: requests are always ≥ 0.2 s apart, half the SEC's limit of 10/s. One limiter is shared by *every* request, retries included:

```python
# warden/ingest/edgar.py (RateLimiter)
def acquire(self) -> None:
    self._refill()
    if self._tokens < 1.0:
        self._sleep((1.0 - self._tokens) / self.rate)
        self._refill()
        self._tokens = max(self._tokens, 1.0)  # the token we waited for
    self._tokens -= 1.0
```

`clock` and `sleep` are constructor arguments. The tests pass a fake clock whose `sleep()` just adds to a number, so they check "never more than 5 in any second" exactly, in milliseconds.

**Backoff with jitter, honouring Retry-After.** On `429 Too Many Requests` or `503`, the client waits 1, 2, then 4 s (doubling: *exponential* backoff) plus a random 0–1 s (*jitter*, so many clients that failed together don't retry together). If the server sends `Retry-After: N`, it waits at least N. If N is over 60 s, the client gives up at once with a clear message rather than hammering or hanging. After 4 attempts: `gave up after 4 attempts (last: HTTP 503)`. A `404` isn't retried: it won't fix itself.

### Downloaded files are untrusted input

Warden's design principle 2 (system-design section 1) is *"Untrusted text is data, never instructions."* The downloader applies it before any model is involved:
- **Allowlist.** `check_url` accepts only `https` on `data.sec.gov` or `www.sec.gov`, with no credentials and no other port. Redirects are followed by hand (`follow_redirects=False`), and each target is checked: a redirect to another host is refused.
- **URLs and paths only from validated structured fields.** CIK `^\d{10}$`; accession `^\d{10}-\d{2}-\d{6}$`; the document name must be one plain file name with no `/` and no `..`. A crafted `primaryDocument` like `../../.ssh/x` fails validation before it can become a path. Nothing is ever read *from inside* a document to decide what to fetch.
- **Size cap.** Responses over 64 MiB (after decompression) are refused. The largest real file was JPMorgan's 2021 10-K at 16,005,881 bytes.
- **The manifest can't redirect us either.** A Pydantic validator checks that each entry's `source_url` is exactly the URL rebuilt from its own CIK, accession and file name. A hand-edited manifest pointing at `https://evil.example/` fails to load.

### The manifest is the corpus's lockfile

`uv.lock` pins exact package versions so every install gets the same bytes. The manifest does the same for documents:

```json
{
  "company": "JOHNSON & JOHNSON",
  "ticker": "JNJ",
  "cik": "0000200406",
  "year": 2022,
  "report_date": "2023-01-01",
  "filing_date": "2023-02-16",
  "form": "10-K",
  "accession_no": "0000200406-23-000016",
  "primary_document": "jnj-20230101.htm",
  ...
}
```

On every run:
- If the file exists and its sha256 matches, it's skipped with **no request**.
- If the file exists but differs, it's an **error naming the file**, never silently overwritten.
- If the file is missing, it's downloaded, and the bytes must match the manifest's sha256 before they're saved.

## 4. How we did it

1. **Step 0 and step 1 first:** brought PROGRESS and DECISIONS up to date (D-005, D-010, D-011 fixed; D-012, D-013 added) and added 4 constraint tests to the P1.1 migration suite (10/10 pass).
2. **Dependencies.** httpx 0.29.0 moved from dev to runtime (`uv remove --dev httpx`, `uv add "httpx>=0.29.0"`). pydantic 2.14.4 added for the manifest models (D-017).
3. **`warden/ingest/edgar.py`**, in small functions:
   - `user_agent`, `check_url`;
   - `submissions_url`, `document_url`;
   - `RateLimiter`, `EdgarClient`;
   - `ten_k_filings`, `select_latest`, `fetch_10k_filings`;
   - `ensure_file`, `run_download`;
   - the `download` and `resolve` commands.
4. **Unit tests first** (`tests/test_edgar.py`, 54 tests, no network): `httpx.MockTransport` answers requests in-process, and a fake clock replaces sleeping.
5. **First real contact:** the opt-in test (`uv run pytest -m edgar`, 1 request) and `resolve` (1 request). Real output:

   ```
   XOM   0002115436  ExxonMobil Holdings Corp
   ```

   That wasn't Exxon Mobil Corp's long-standing CIK, so we stopped and previewed each company's 10-Ks read-only (49 requests, submissions JSON only, nothing written):

   ```
   XOM      0002115436 name='ExxonMobil Holdings Corp' 10-Ks found=0 pages=0
   XOM-old  0000034088 name='EXXON MOBIL CORP' 10-Ks found=7 pages=2
   ```

   Decision (D-016): XOM → `0000034088`, with a `note` in `corpus.toml`. `resolve` was changed to fill only *missing* CIKs, so rerunning it can't undo the override. The preview also surfaced J&J's duplicate year (D-014).
6. **The real download**, then the same command again:

   ```
   Filings: 50   Total bytes: 260,409,659 (248.3 MiB)
   Requests made: 98   Downloaded: 50   Skipped (sha256 verified, no request): 0
   Failures: 0
   ...
   Requests made: 0   Downloaded: 0   Skipped (sha256 verified, no request): 50
   ```

   98 = 10 submissions JSONs + 38 older submissions pages (mostly JPMorgan's) + 50 documents. `git status --short --ignored data/` printed `!! data/`.
7. **Docs:**
   - `system-design.md`: the year note, two failure rows, one security row.
   - `DECISIONS.md`: D-014 to D-017.
   - PROGRESS, COMMANDS.md section 20, this tutorial.

## 5. Why we did it this way

| Choice | Alternative | Why not |
| --- | --- | --- |
| Hand-written client on httpx | An EDGAR library (sec-edgar-downloader, edgartools) | Libraries pick URLs, retries and redirects for you; the allowlist and "no URL from document text" rules are the point of the task, so they must be visible and tested |
| `follow_redirects=False` + manual check | Let httpx follow redirects | httpx would follow to any host before we could check it |
| Token bucket, capacity 1 | `sleep(0.2)` after each request; capacity 5 | A fixed sleep doesn't count retries or time already spent downloading; bursts of 5 are allowed by the SEC but buy nothing for 98 requests |
| Year = reportDate with a 1–7 January rule | XBRL `fiscalYearFocus`; filing year | One field, present for every filing, same meaning for every company; XBRL needs another API; filing year puts Apple's FY2025 and J&J's FY2025 in different years |
| Committed manifest, ignored raw files | Commit the files; select "latest" each run | 248 MiB of re-downloadable data would bloat git; "latest" silently changes the corpus |
| Sequential downloads | Parallel downloads | At 5 req/s the limiter is the bottleneck anyway; sequential keeps the request count and order easy to reason about |

## 6. Trade-offs

- **Gained:** an exact, verifiable corpus (sha256 per file), zero-request reruns, a downloader whose network reach is provably limited to two hosts, and tests that check timing behaviour without waiting.
- **Gave up:**
  - New filings (FY2026) only enter through a deliberate manifest change and `--refresh`.
  - A fresh clone needs one 98-request run to get the files.
  - "2025" means fiscal 2025, so the months differ per company: Walmart's 2025 ends 31 January 2025.
  - One hand-maintained CIK (Exxon).
  - Pydantic is one more dependency.
- **When we'd choose differently:** at ~300 filings (the PRD's growth target), parallel downloads under the same shared limiter would save wall time. With SEC bulk data (`submissions.zip`), we'd read submissions from the nightly archive instead of per-company requests.

## 7. Impact

- **Enables P1.3:** Docling parsing reads `data/raw/edgar/...` using the manifest's paths. Every parsed document traces back to exact bytes.
- **Enables P1.5:** `documents.accession_no`, `sha256` and `year` come straight from the manifest, and the P1.1 unique constraints make re-ingestion a no-op.
- **Numbers:**
  - 50 filings, 260,409,659 bytes;
  - first run 98 requests, second run 0;
  - unit tests 88 → 142;
  - integration tests 20 → 24.

## 8. Changes made

Created:
- `warden/ingest/edgar.py`, `config/corpus.toml`
- `evals/datasets/corpus/edgar_manifest.json`
- `tests/test_edgar.py`, `tests/test_edgar_network.py`
- `tutorial/10-phase1-edgar-downloader.md`

Changed:
- `pyproject.toml`, `uv.lock`: httpx moved to runtime; pydantic added; marker `edgar` registered and excluded by default
- `.env.example`: `EDGAR_USER_AGENT=`
- `scripts/tasks.ps1`, `Makefile`: `download`
- `tests/integration/test_migrations.py`: 4 constraint tests (step 1)
- `docs/PROGRESS.md`, `docs/DECISIONS.md` (step 0, then D-014 to D-017), `docs/system-design.md`
- `COMMANDS.md` (section 20, Daily use), `tutorial/README.md`

## 9. Try it yourself

```powershell
.\scripts\tasks.ps1 download
```
With the files already present, expect `Requests made: 0   Downloaded: 0   Skipped (sha256 verified, no request): 50` and `Failures: 0`.

Watch the integrity check work. Change one file, then put it back:

```powershell
$f = Get-ChildItem data\raw\edgar\0000320193 -Recurse -File | Select-Object -First 1
Copy-Item $f.FullName "$($f.FullName).bak"
Add-Content $f.FullName "tampered"
.\scripts\tasks.ps1 download
Move-Item -Force "$($f.FullName).bak" $f.FullName
```
The run ends with `Failures: 1` and a line naming that file: `... does not match the manifest ...; not overwritten`. Exit code 1. After restoring it, `download` is clean again.

```powershell
uv run pytest tests/test_edgar.py -q
```
Expect `54 passed` in a few seconds: no network, no real sleeping.

```powershell
uv run pytest -m edgar
```
One real request (Apple's submissions JSON). Expect `1 passed`.

## 10. Common mistakes and debugging

- **`ERROR: EDGAR_USER_AGENT is missing or empty`** (exit 2). Add `EDGAR_USER_AGENT=Your Name you@example.com` to `.env`. It needs an `@`.
- **`not in the manifest; rerun with --refresh to select it`.** You added a company to `corpus.toml`. `--refresh` selects it, and only it.
- **`only 4 10-K filings found with year <= 2025; need 5`.** That company doesn't have five annual reports in range, for example a recent IPO or a new registrant like Exxon's holding company. Decide by hand; don't lower the bar silently.
- **`two 10-K filings share a report year`.** Another fiscal-calendar edge case: look at the report dates before changing the rule.
- **We hit:** the ticker XOM moved to a new CIK with zero 10-Ks (`company_tickers.json` describes *today's* tickers). Tickers are labels; CIKs are identities.
- **We hit:** plain calendar year gave J&J two "2023"s (52/53-week year ending 1 January 2023).
- **We hit:** running a helper with system `python` instead of `uv run python` failed with `ModuleNotFoundError: No module named 'sqlalchemy'`. Always use `uv run`.
- **`HostNotAllowedError: redirect from ... refused`.** EDGAR redirected somewhere unexpected. That's working as designed: investigate, don't widen the allowlist.

## 11. Interview questions

1. **How do you stop a crawler from being steered by the documents it downloads?** "It never reads URLs from documents. Every URL is built from validated structured fields (CIK, accession number, file name from the submissions API), the client only talks to two allowlisted hosts, and redirects are checked by hand, so a cross-host redirect is refused. File names are validated too, so a crafted name can't escape the data folder."
2. **Explain token-bucket rate limiting.** "Tokens refill at a fixed rate up to a capacity; each request spends one, and waits when none are left. The rate caps the average and the capacity caps bursts. With capacity 1 at 5 per second, requests are always at least 200 ms apart."
3. **Why exponential backoff with jitter, and what's Retry-After for?** "Doubling the wait gives a struggling server room; random jitter stops many clients from retrying in lockstep. Retry-After is the server telling you exactly how long to wait, so you honour it, and if it's very long you give up cleanly instead of hammering."
4. **Why commit a manifest instead of downloading 'the latest' each time?** "Reproducibility. The manifest is a lockfile for data: exact filings with sha256. Evals point at the same bytes every run, reruns cost zero requests, and any silent change is caught as an integrity error."
5. **What does 'fiscal year 2025' mean across companies?** "Different months. Apple's ends in September, Walmart's in January, J&J's on the Sunday nearest 31 December. We pick one rule — the calendar year of the period end, with early January counting as the previous year — and document it, because comparisons across companies depend on it."

## 12. Further reading

- [SEC: Accessing EDGAR data (fair access, User-Agent, 10 requests/second)](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)
- [SEC: EDGAR application programming interfaces (submissions JSON)](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)
- [RFC 9110 §10.2.3: Retry-After](https://www.rfc-editor.org/rfc/rfc9110#name-retry-after)
- [AWS Architecture Blog: Exponential backoff and jitter](https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/)
