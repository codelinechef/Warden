# 14 · Phase 1 · A chunk-statistics report you can rerun and diff

## 1. What we built

`python -m warden.ingest.stats --tenant firm-a` (also `.\scripts\tasks.ps1 chunk-stats`) computes the Phase 1 chunk statistics **from Postgres** and cross-checks them against the pipeline's own reports. It writes two committed files:

- `evals/results/phase1-chunk-stats.json`: the numbers, with sorted keys and no timestamps;
- `docs/reports/phase1-chunk-statistics.md`: the readable version, rendered from that JSON and marked "do not edit by hand".

The real run on 2026-12-20 passed **10 of 10** cross-checks: **50** filings, **22,624** chunks, **6,654,077** tokens. A second run produced byte-identical files (`git diff --stat` printed nothing). This report completes Phase 1's done-when: "50 filings ingested and a chunk-statistics report is in the repo".

## 2. Why this

Phase 2 builds retrieval and measures Recall@10. Before that, we need honest answers to three questions:

1. **Is everything really in the database?** Phase 2 searches Postgres, not our JSONL files.
2. **How big are the chunks, really?** Ten retrieved chunks have to fit in the reader's 8,192-token window together with the prompt, the question and the answer.
3. **Where is the data weak?** If Recall@10 is bad for Exxon's MD&A questions, we want to know up front that 75% of each Exxon filing has no Item label, rather than blame the retriever later.

A report that only says "22,624 chunks, median 318 tokens" answers none of these properly. One that's computed from the database, checked against the pipeline and lists its own weak spots does.

## 3. How it works under the hood

```mermaid
flowchart LR
    T{--tenant allowlisted?} -->|no| X2[exit 2]
    T -->|yes| R[(Postgres<br/>BEGIN READ ONLY)]
    R --> S[snapshot: one narrow row per chunk,<br/>documents, index methods, RLS, sizes]
    S --> C{cross-checks vs manifest,<br/>chunk_report.json, parse_report.json}
    C -->|any differ| X1[exit 1, write nothing]
    C -->|all pass| B[build report dict]
    B --> J[JSON text: sorted keys]
    J --> M[Markdown rendered from the JSON text]
    M --> W[write both files]
```

1. **Allowlist first.** The tenant slug must be in `config/tenants.toml`, checked before any connection (same rule as the loader, D-037).
2. **One READ ONLY transaction.** `conn.read_only = True` makes psycopg start every transaction with `BEGIN READ ONLY`. Postgres itself then refuses any write, and the integration test proves it with an `INSERT`. Because all the reads happen in one transaction, they all see the same snapshot of the data.
3. **Narrow rows, no text.** One row per chunk: CIK, year, accession, labels, flags, token count, page, plus three booleans computed in SQL (`text ~ '^[a-z]'`, `text ILIKE '%operational risk%'`, `embedding IS NOT NULL`). The chunk text never leaves the database.
4. **Cross-checks, fail closed.** Document count and accession set against the manifest; totals, per-section_source counts, min/median/p95/max and each filing's counts against `chunk_report.json`; parsed filings against `parse_report.json`. Any difference means exit 1 and no files written.
5. **Render, then write.** The JSON text is produced first. The Markdown is rendered *from that JSON text*, so it can only show what the JSON holds. Only once both renders succeed are the files written.

## 4. How we did it

**Percentiles with the chunker's rule** (`warden/ingest/stats.py`), so our p95 can be compared exactly with `chunk_report.json`'s:

```python
def percentile(ordered: Sequence[int], q: float) -> int:
    """The chunker's rule (chunk.token_stats): the value at index round(q * (n - 1))."""
    if not ordered:
        raise ValueError("percentile of an empty list")
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]
```

**Fixed buckets, kept in order.** The histogram is a *list* of rows, not a dict. With `sort_keys=True`, a dict would have put `"129-256"` before `"33-64"`; that happened in our first dry run.

```python
BUCKETS = ((1, 32), (33, 64), (65, 128), (129, 256), (257, 384), (385, 448), (449, 512))
```

**Labelled share** leaves front matter out. A cover page *should* have no Item, so counting it as a failure would be unfair:

```python
def labelled_share(by_source: Mapping[str, int]) -> float | None:
    """(heading + page_xref + text_fallback) / chunks that are not front matter."""
    labelled = sum(by_source.get(s, 0) for s in LABELLED)
    body = labelled + by_source.get("unmapped", 0)
    return round(labelled / body, 4) if body else None
```

**Companies by CIK.** `ticker_by_cik()` reads `config/corpus.toml` (trusted, committed). `documents.company` is free text copied from EDGAR ("AMAZON COM INC", "Apple Inc."), so we never group by it.

**Traceable and stable.** The JSON records the last commit that changed `warden/`, `config/` or `evals/datasets/corpus/`, with `+dirty` if those paths have uncommitted changes. It also records the tokenizer sha256 and the sha256 of `config/chunking.toml`. Committing the report itself doesn't touch those paths, so a rerun after that commit still prints the same commit. There are no `generated_at` timestamps anywhere.

**Context budget from config.** `reader_settings()` reads `num_ctx` (and `reasoning_effort`) for the `reader` alias straight from `config/litellm.yaml`. That's why PyYAML became a direct dependency; it was already installed through three other packages.

**Bugs the tests caught on the way:**
- an empty group (the fixture has no tables) produced a distribution with no keys, which crashed the renderer;
- filings were grouped by (ticker, year), so the fixture's two filings with the same year merged into one. Grouping is now by accession number;
- the JSON was written *before* the Markdown render failed. Both files are now rendered before either is written.

## 5. Why we did it this way

- **Statistics from the database, not from the pipeline's logs.** `chunk_report.json` describes what the chunker *wrote*. The database holds what Phase 2 will *search*. They should agree, and the cross-check proves they do. If a load had silently skipped a filing, a report built from the chunk report would still say 50.
- **Percentiles, not averages.** Our mean is 294.1 tokens and our median 318.0, while 6,698 chunks sit in the 449-512 bucket and 1,522 in 1-32. The distribution has two humps: full-size chunks and short leftovers (headings, small tables, section ends). The mean describes neither. The context budget depends on the upper tail (p95 505, max 512), and the "too small to be useful" question depends on the lower tail (p5 24). Only percentiles show both.
- **A deterministic report is evidence.** If the same inputs give the same bytes, the committed file is a claim anyone can check: rerun it, `git diff`. Timestamps or a random order would make every run look like a change and hide real ones.
- **"Where weak" is required, with numbers.** A results page that lists only strengths invites the wrong conclusions in Phase 2. Writing "XOM 2025: 404 chunks unmapped, 77.2% of the filing" lets the Recall@10 analysis separate a retrieval problem from a labelling one.

## 6. Trade-offs

- **Gained:** one command regenerates the evidence; mismatches stop the run instead of producing a wrong report; the weak spots are measured, not remembered.
- **Gave up:** the generator reads three report files and one git-ignored file (`data/reports/load_report.json`, used for the "last load run" row), so a machine without that file shows "no data/reports/load_report.json" there. Chunking timings aren't in any machine-readable report (D-033 keeps `chunk_report.json` timing-free), so the report points to PROGRESS instead. Table sizes can grow slightly after autovacuum creates the visibility map.

> **Update (2026-12-20, P1.7):** the "last load run" row and the table sizes described here were removed from the report. It now shows the recorded first full load (12.2 s, 85.3 MiB) as an 11th cross-checked fact, and reruns and sizes go to the git-ignored `data/reports/stats_run.json` (D-041, tutorial 15). Expect `11 cross-checks passed`.
- **When we'd choose differently:** for millions of chunks we'd aggregate in SQL (`percentile_disc`, `width_bucket`) rather than pull one row per chunk into Python; at 22,624 rows the Python version is simpler to test.

## 7. Impact

From the committed report:

- **Sizes:** min 1, p5 24, p25 131, median 318.0, p75 466, p95 505, p99 511, max 512 BGE-M3 tokens. Prose: 14,120 chunks (median 357.0). Tables: 8,504 chunks (median 242.0).
- **Labels:** 89.5% of non-front-matter chunks have an Item. XOM 23.2%, JPM 93.0%, the other eight tickers 100.0%.
- **Context budget** at num_ctx 8,192: top 5 × p95 = 2,525 tokens (5,667 left), top 8 = 4,040 (4,152 left), top 10 = 5,050 (3,142 left). These are BGE-M3 counts, so they only estimate Qwen3's token counts. Turning Qwen3's thinking on would spend the same window.
- **Where weak:**
  - XOM's whole Financial Section is unmapped (315-405 chunks per year, 73.4-77.2% of each filing);
  - JPM has 77-84 unmapped chunks per year, including the exhibit list;
  - JNJ 2021-2022 Item 8 comes from the text fallback (246 and 248 chunks);
  - JPM Item 1C by page cross-reference covers 9-11 chunks per year from 2023, 7-8 of which mention "operational risk";
  - not built yet: only btree indexes and 0 embeddings, no RLS, 1 tenant.

Phase 1's done-when is now met. Phase 2 starts with these numbers: Recall@10 for XOM MD&A questions with an Item filter will be poor by construction, and that's a labelling limit, not a retriever bug.

## 8. Changes made

- New:
  - `warden/ingest/stats.py`;
  - `tests/test_stats.py` (35 tests);
  - `tests/integration/test_stats_live.py` (3 tests);
  - `evals/results/phase1-chunk-stats.json`, `docs/reports/phase1-chunk-statistics.md`;
  - `README.md` (minimal; the full README is Phase 10).
- Changed:
  - `tests/load_fixture.py`: `write_reports()` writes a matching chunk report, parse report and corpus file;
  - `scripts/tasks.ps1` and `Makefile`: the `chunk-stats` task;
  - `pyproject.toml` / `uv.lock`: `pyyaml==6.0.4` as a direct dependency.
- Docs: DECISIONS D-040, PROGRESS (P1.6 ticked, done-when met, Phase 2 notes), the architecture decision index, COMMANDS.md section 24 (Daily use is now 25).
- New command: `.\scripts\tasks.ps1 chunk-stats` (`make chunk-stats`).

## 9. Try it yourself

```powershell
.\scripts\tasks.ps1 up
.\scripts\tasks.ps1 chunk-stats
```
Expect `50 filings, 22,624 chunks, 6,654,077 tokens; 10 cross-checks passed` and the two report files written. Since P1.7 it says `11 cross-checks passed` (the first-load record is checked too).

```powershell
git status --short
```
Expect nothing new for the two report files if the data hasn't changed since they were committed: the rerun is byte-identical.

```powershell
uv run pytest tests/test_stats.py -q
```
Expect `35 passed`.

## 10. Common mistakes and debugging

- **`ERROR: nothing written: StatsMismatchError: tokens = chunk_report: ...`.** The database and the chunk report disagree, usually because `chunk` ran after the last `load`. Run `.\scripts\tasks.ps1 load`, then `chunk-stats` again.
- **`+dirty` in the code commit.** You have uncommitted changes in `warden\`, `config\` or `evals\datasets\corpus\`. Commit them first, then regenerate, so the report names a real commit.
- **The report changes on every run.** Look for something time-dependent. The usual suspect is the "last load run" row after you ran `load` again; table sizes after autovacuum are the other. *(Since P1.7 neither is in the report; see D-041.)*
- **`.\scripts\tasks.ps1 stats` shows container CPU.** That's `docker stats`, the older task. The report is `chunk-stats`.
- **Editing the Markdown by hand.** The next run overwrites it. Change `render_markdown()` in `warden/ingest/stats.py` instead.

## 11. Interview questions

**Why compute ingestion statistics from the database rather than from the pipeline's own reports?**
The pipeline's reports say what it wrote; the database holds what the system will search. We compute from the database and cross-check against the pipeline, and any difference stops the run. That catches a load that silently skipped or duplicated something.

**Why report percentiles instead of the average chunk size?**
Chunk sizes are bimodal: lots of full chunks near 512 and a tail of short leftovers. Our mean is 294, but 6,698 of 22,624 chunks (29.6%) are over 448 tokens. The context budget depends on the top tail (p95, max), so k × p95 tells you whether ten chunks fit and the mean doesn't.

**What makes a report trustworthy as evidence?**
It's reproducible and traceable. Same inputs give the same bytes, so you can rerun it and diff. It records the code commit, the tokenizer hash and the config hash. And it says where the data is weak, with numbers, so later results are read in context.

## 12. Further reading

- PostgreSQL documentation: [SET TRANSACTION (READ ONLY)](https://www.postgresql.org/docs/16/sql-set-transaction.html)
- psycopg 3: [Connection.read_only and transaction characteristics](https://www.psycopg.org/psycopg3/docs/api/connections.html#psycopg.Connection.read_only)
- Python documentation: [statistics.median](https://docs.python.org/3/library/statistics.html#statistics.median)
- Hyndman and Fan (1996), "Sample Quantiles in Statistical Packages", *The American Statistician* 50(4): the different ways to define a percentile, and why you should say which one you use.
