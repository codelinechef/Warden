# 11 · Phase 1 · Parsing 10-K filings with Docling, safely

## 1. What we built

`warden/ingest/parse.py` turns each of the 50 raw 10-K files from P1.2 into a Docling document (a structured JSON tree of headings, paragraphs and tables). Each file goes through `warden/ingest/preclean.py` first, which removes hidden XBRL headers and marks the "Item 1. Business"-style headings as real headings. Outputs land in the git-ignored `data/parsed/edgar/<cik>/<accession_no>/<primary_document>.json`, each with a `.meta.json` sidecar recording the cache key, timings and what the pre-clean changed. The committed report `evals/datasets/corpus/parse_report.json` covers every filing: parsed or failed, with its reason.

The real run on 2026-12-18 parsed **50 of 50, 0 failed**, in **302.2 s of parse time** (CPU 290.1 s). The worst single file took **22.1 s** (JPMorgan 2025), the worst peak memory was **1,000.8 MiB**, and the output is **831,639,076 bytes** (793.4 MiB on disk). **48 of 50** filings have all key Items (1, 1A, 7, 7A, 8) as headings; J&J 2021 and 2022 miss Item 8 and are flagged. The second run parsed **0** files in 0.3 s.

No chunking (P1.4) and no database writes (P1.5) yet.

## 2. Why this

P1.4 will cut filings into chunks *by section* ("Item 1A. Risk Factors", "Item 7. MD&A"), and every chunk will carry its section as metadata for citations. Raw 10-K HTML is a poor input for that:

- **No real headings.** None of the 50 files uses `<h1>`–`<h6>`. Headings are bold `<span>`s or one-row layout tables, so a parser sees only paragraphs (Docling found **0** section headers before the pre-clean).
- **Hidden machine data.** Inline XBRL files carry an `ix:header` block of tagged facts that a browser never shows. If it leaked into the text, the agent would "read" things no human sees: the classic hidden-text injection channel.
- **Untrusted bytes.** In Warden's threat model, documents are the attack surface. The parser must not run scripts, fetch URLs, follow paths or even let the file pick which parser runs.

Parsing once into a cache also means P1.4 can be rerun and tuned without paying for parsing again.

## 3. How it works under the hood

```mermaid
flowchart LR
  M[edgar_manifest.json] --> P[parse.py parent]
  P -->|sha256 check| R[(data/raw)]
  P -->|cache key hit| S[skip]
  P -->|spawn| C[child process]
  C --> B[block sockets + DNS]
  B --> I[import Docling, send ready]
  I --> PC[preclean: drop ix:header, promote Items to h2]
  PC --> D[Docling HTMLDocumentBackend]
  D --> J[.json.part]
  C -->|result or error| P
  P --> O[(data/parsed: .json + .meta.json)]
  P --> REP[parse_report.json]
```

Step by step, for one filing:

1. **The manifest is the only input.** `run_parse` walks `edgar_manifest.json`, not the folder. The raw file's sha256 must match the manifest; a mismatch is an error naming the file. Paths come from `edgar.raw_path`, never from file content.
2. **Cache check.** The key is `(input sha256, docling-slim version, pre-clean version)`. If the sidecar has the same key and the output's size matches, the file is skipped. Change Docling or the pre-clean rules and exactly the affected files reparse.
3. **A fresh child process.** The parent spawns one child per filing. The child first makes every socket connect and DNS lookup raise, then imports Docling and sends `"ready"`. Only then does the parse clock start.
4. **Pre-clean, in memory.** The raw file is never modified. BeautifulSoup parses it (no regex on HTML), removes every `ix:header`, and promotes Item headings to `<h2>` by fixed rules (section 5).
5. **Docling, HTML backend only.** Our code picks the backend; fetching and rendering are switched off.
6. **Atomic output.** The child writes `<doc>.json.part`; the parent checks the input sha again, renames the part into place, then writes the sidecar last. A crash never leaves a sidecar pointing at a half-written file.
7. **Time limit.** The parent waits 120 s for "ready", then 300 s for the result. Past either, it kills the child and records `TimeoutError: ...`, and the run moves on. Any failure is recorded the same way; the exit code is 1 if any filing failed.

## 4. How we did it

**Forcing the HTML backend.** Docling's auto-detection classifies inline XBRL `.htm` as `XML_XBRL` and refuses it. Rather than let the file's bytes choose, `convert_html` in `warden/ingest/parse.py` builds the input document itself:

```python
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
```

All four fetch/render options already default to False; setting them explicitly protects us if a future version changes a default.

**Blocking the network in the child** (`block_network`):

```python
def refuse(*_args: object, **_kwargs: object) -> Any:
    raise NetworkBlockedError("network access is disabled while parsing filings")


socket.socket.connect = refuse
socket.socket.connect_ex = refuse
socket.create_connection = refuse
socket.getaddrinfo = refuse
```

The test `test_parsing_makes_no_network_requests` parses a fixture that links a remote stylesheet and a remote image, with a positive control proving the guard really fires.

**Promoting one-row heading tables** (`warden/ingest/preclean.py`). AMZN, WMT and XOM 2022–2025 lay out each heading as a one-row table:

```python
def table_candidate(table: Tag) -> Candidate | None:
    if table.find("table") is not None or table.find_parent("table") is not None:
        return None
    if is_hidden(table):
        return None
    rows = [row for row in table.find_all("tr") if normalise(row.get_text(" "))]
    if len(rows) != 1:
        return None
    text = normalise(table.get_text(" "))
    if item_number(text) is None or len(text) > STANDALONE_MAX_CHARS:
        return None
    return Candidate(table, text, "table")
```

A table of contents has many rows, so it never matches. And because an Item with more than one candidate promotes *none*, a stray duplicate can't create two "Item 7" sections:

```python
for number in ITEM_NUMBERS:  # fixed order, so the record is deterministic
    found = candidates.get(number, [])
    if len(found) > 1:
        duplicates.append(number)
    elif len(found) == 1:
        promote(soup, found[0])
        promoted.append(Promotion(item=number, text=found[0].text, shape=found[0].shape))
```

**The spot-check.** `scripts/spot_check_headings.py` prints each promoted heading with the first 80 characters after it, so you can see by eye that the heading opens its own section. Real output, trimmed (2026-12-18):

```text
== AAPL 2025 (aapl-20250927.htm): 23 Item headers
  Item 1. Business                                             | Company Background
  Item 1A. Risk Factors                                        | The following summarizes factors that could have a material adverse effect on th
  Item 6. [Reserved]                                           | Apple Inc. | 2025 Form 10-K | 20
  Item 7. Management's Discussion and Analysis of Financial Co | The following discussion should be read in conjunction with the consolidated fin
== AMZN 2024 (amzn-20241231.htm): 23 Item headers
  Item 7A. Quantitative and Qualitative Disclosures About Mark | We are exposed to market risk for the effect of interest rate changes, foreign c
  Item 8. Financial Statements and Supplementary Data          | INDEX TO CONSOLIDATED FINANCIAL STATEMENTS
== JPM 2025 (jpm-20251231.htm): 22 Item headers
  Item 7. Management's Discussion and Analysis of Financial Co | Management's discussion and analysis of financial condition and results of opera
  Item 7A. Quantitative and Qualitative Disclosures About Mark | Refer to the Market Risk Management section of Management's discussion and analy
== WMT 2025 (wmt-20250131.htm): 23 Item headers
  ITEM 1A. RISK FACTORS                                        | The risks described below could, in ways we may or may not be able to accurately
  ITEM 8. FINANCIAL STATEMENTS AND SUPPLEMENTARY DATA          | Consolidated Financial Statements of Walmart Inc.
== XOM 2022 (xom-20221231.htm): 21 Item headers
  ITEM 7. MANAGEMENT'S DISCUSSION AND ANALYSIS OF FINANCIAL CO | Reference is made to the section entitled "Management's Discussion and Analysis
  ITEM 8. FINANCIAL STATEMENTS AND SUPPLEMENTARY DATA          | Reference is made to the following in the Financial Section of this report:
```

Two things this shows. First, page footers stay in the body ("Apple Inc. | 2025 Form 10-K | 20" after Item 6), because we keep everything in the body (D-022); P1.4 must deal with them. Second, JPM's and XOM's Item 7 and 8 sections are short pointers to another part of the document. The report makes this measurable: JPM 2025's Item 7 holds **300 characters in 1 text item**, while WMT 2025's holds **52,298 characters in 196 items**.

**A sample of report rows** (from `parse_report.json`):

| Filing | Wall s | CPU s | Peak MiB | JSON bytes | Texts | Tables | Item headers | Missing |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| AAPL 2025 | 1.75 | 1.73 | 221.6 | 5,542,760 | 1,108 | 62 | 23 | – |
| WMT 2025 | 2.61 | 2.45 | 252.0 | 8,999,368 | 1,436 | 87 | 23 | – |
| JNJ 2022 | 5.51 | 5.34 | 352.6 | 14,854,980 | 1,871 | 214 | 21 | 8 |
| JPM 2025 | 22.15 | 21.39 | 789.8 | 47,772,984 | 4,315 | 679 | 22 | – |

## 5. Why we did it this way

- **HTML, not PDF.** The Build Plan said "PDF parsing: Docling", but EDGAR's 10-Ks *are* HTML. Printing them to PDF only to recover structure with layout and OCR models would add torch, model work and lossy steps. `docling-slim[format-web]` is 46 packages with no torch and no playwright (the `format-html` extra pulls in a headless browser, exactly what could fetch URLs from a hostile file). (D-018)
- **Pre-clean rules, not regexes in P1.4.** Finding sections later with regexes over flat text would mix up the table of contents, "see Item 7" mentions and real headings. Promoting them to `<h2>` once, by strict rules (whole text starts with "Item <valid n>.", block-level, bold or short, not in a table unless it's a one-row heading table of at most 150 characters), gives Docling real structure, and every promotion is recorded with its original text. (D-021)
- **`infer_furniture=False`.** Docling's default moves everything before the first heading into a hidden "furniture" layer. With promoted headings, that would silently drop the cover page. A test shows the difference. (D-022)
- **A child process per file.** A pure-Python parse can't be interrupted from inside; a process can be killed. It also gives an honest per-file peak memory and makes the network block a hard guarantee. (D-024)
- **No special cases.** JNJ 2021/2022 keep Item 8 unpromoted (their heading shares a long, non-bold block with an index) and are flagged. JPM stays in the corpus and is flagged (D-025).

## 6. Trade-offs

- **Gained:** structure for 48/50 filings, hidden XBRL data out of the text, no network and no GPU during parsing, a rerun that costs 0.3 s, and a report that shows every gap.
- **Gave up:** page images and bounding boxes (citations point at sections, not page coordinates). The rules are tuned on this corpus and could miss other layouts. Each file pays a process start and the Docling import (a few seconds, about 115 MiB). Parsing is sequential.
- **Would choose differently** if we ingested PDF-only documents (that needs its own Docling extras and decision), or if the corpus grew to thousands of filings (then parallel children, with a memory budget, would be worth it).

## 7. Impact

- P1.4 can chunk by section from `data/parsed/` without reparsing, and knows from the report which filings lack which Items.
- Before: 0 section headers in any filing. After: 48/50 with all key Items, 0 duplicates.
- The hidden-text channel through `ix:header` is closed before retrieval ever sees it. Phase 4's attack suites must remember that hidden-text injections are dropped here.
- Tests: 142 → **186 unit** (+44), **24 integration**.

## 8. Changes made

- `warden/ingest/parse.py` (new): manifest-driven parser, cache, child-process runner with start-up and parse limits, network block, wall and CPU time, run lock, report and CLI.
- `warden/ingest/preclean.py` (new): `preclean-v2`, `ix:header` removal and Item promotion.
- `tests/test_parse.py`, `tests/test_preclean.py`, `tests/fixtures/edgar/tiny-20251231.htm` (new).
- `scripts/spot_check_headings.py` (new).
- `evals/datasets/corpus/parse_report.json` (new, generated).
- `pyproject.toml`, `uv.lock`: `docling-slim[format-web]==2.159.1`.
- `scripts/tasks.ps1` and `Makefile`: `parse` task.
- `docs/DECISIONS.md` (D-011 wording, D-018 to D-025), `docs/system-design.md`, `docs/architecture.md`, `docs/PROGRESS.md`, `COMMANDS.md` section 21.
- New commands: `.\scripts\tasks.ps1 parse` (`make parse`), `uv run python scripts/spot_check_headings.py`.

## 9. Try it yourself

```powershell
.\scripts\tasks.ps1 parse
```
On a fresh clone (after `download`) this parses all 50 filings, which takes about 8–10 minutes on this laptop. Expect `Filings: 50   Parsed now: 50   ...   Failed: 0` and `All key Items 1, 1A, 7, 7A, 8 as headers: 48/50`. Run it again: `Parsed now: 0   Cached (skipped): 50`.

```powershell
uv run python scripts/spot_check_headings.py
uv run python scripts/spot_check_headings.py KO:2023 MSFT:2025
```
Prints each Item heading with the text that follows it; pass `TICKER:YEAR` pairs to check other filings.

```powershell
uv run pytest tests/test_parse.py tests/test_preclean.py -q
```
Runs the 44 parsing tests, including the real time-limit test (a generated 40,000-paragraph filing killed at 0.5 s). Expect `44 passed`; the full unit suite (`.\scripts\tasks.ps1 test`) is `186 passed`.

```powershell
git status --short --ignored data/
```
Expect `!! data/`: parsed output is never committed.

## 10. Common mistakes and debugging

- **`File format not allowed`.** You used `DocumentConverter` with auto-detection, which sees inline XBRL. Use `convert_html`, which forces the HTML backend.
- **0 section headers.** You parsed the raw HTML without the pre-clean; no filing uses `<h1>`–`<h6>`.
- **Timings that make no sense (thousands of seconds).** The laptop slept. Our first full run recorded 3,491 s for J&J 2023 without hitting the 300 s limit: on Windows the limit is a wait timeout that **pauses during sleep and Modern Standby**, while wall time (`perf_counter`) keeps counting. The System event log showed the standby periods (Kernel-Power events 506/507) matching the gaps exactly. The fix is to run with the computer kept awake **on AC power**, and to compare `seconds` (wall) with `cpu_seconds`: a gap means waiting, not parsing. Keep-awake doesn't stop a sleep forced by an empty battery, which happened in one rerun.
- **Sidecars and the summary disagree.** Two parse runs overlapped. The run lock now refuses the second: `ERROR: another parse run holds ...\.parse.lock (pid N)`. If no parse is running, a previous one crashed: delete that file.
- **A script that calls `run_parse` hangs, spawning processes.** On Windows, `spawn` re-imports the main script in each child; guard the call with `if __name__ == "__main__":`.
- **`sha256 ... does not match the manifest`.** The raw file changed on disk. Delete it and rerun `download`.
- **Peak memory 0.0 on Windows.** `K32GetProcessMemoryInfo` needs its `argtypes` and `restype` declared via ctypes.

## 11. Interview questions

1. **Why force the parser backend instead of auto-detecting the format?** "Because the file is untrusted. Auto-detection lets the document's own bytes choose which code parses it. Here it even picked the wrong one: inline XBRL went to an XBRL backend that needs a taxonomy. The code decides; the document is just data."
2. **How do you enforce a time limit on a parse that can't be interrupted?** "Run it in a child process, wait on a pipe with a timeout, and kill the child if nothing arrives. We start the clock after the child has imported the library, so the limit measures the parse, and we record wall and CPU time so a sleep or stall shows up as a gap."
3. **What's in your cache key, and why?** "Input sha256, parser version and pre-clean version. Content-addressed, so a rerun with nothing changed parses zero files, and changing the parser or the rules reparses exactly what they affect. Paths and timestamps would miss changes or cause pointless reparses."
4. **How did you deal with hidden content in inline XBRL?** "Docling already drops elements hidden by inline style. A fixture showed an `ix:header` that isn't wrapped in a hidden element would leak, so the pre-clean removes every `ix:header`. Both are tested."
5. **Two filings lack an Item 8 heading. Why not special-case them?** "Special cases tuned to two files hide the problem and don't generalise. The report flags them, and chunking must handle filings without usable headings and never invent a label."

## 12. Further reading

- Docling documentation: https://docling-project.github.io/docling/
- SEC, Inline XBRL: https://www.sec.gov/structureddata/osd-inline-xbrl.html
- SEC Form 10-K instructions (the Item list): https://www.sec.gov/files/form10-k.pdf
- Python `multiprocessing` (start methods and `Connection.poll`): https://docs.python.org/3/library/multiprocessing.html
