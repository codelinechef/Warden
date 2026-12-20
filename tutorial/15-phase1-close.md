# 15 · Phase 1 · Closing the ingestion phase: one command, one proof, honest weak spots

## 1. What we built

Phase 1 turns 50 SEC 10-K filings into labelled, size-checked chunks in Postgres, plus a report that proves it. P1.7 closes the phase in three parts:

- **Report fixes.** The committed chunk-statistics report now gives the *first full load* (12.2 s, 85.3 MiB, 2026-12-20) as its load cost: a dated, sourced value that is checked against the database. Rerun timings and on-disk table sizes change from run to run, so they moved to a git-ignored run log.
- **One command.** `.\scripts\tasks.ps1 ingest` (`make ingest`) runs download, parse, chunk, load and chunk-stats in order and stops at the first failure.
- **End-to-end proof.** A throwaway database, loaded from the cached chunks, reproduces the committed report byte for byte, and is dropped afterwards.

## 2. Why this

A phase is done when someone else can check it, not when the last task is merged. Three things stood in the way:

1. The report's "last load run" row showed a 2.2 s skip-only rerun, which reads like the cost of loading 22,624 chunks. It isn't.
2. Table sizes differ between two databases holding the same rows. We measured 58,736,640 bytes for `chunks` in the dev database and 58,834,944 bytes in a fresh one. A report containing them can't stay byte-identical.
3. Nobody had shown that the pipeline's output, loaded somewhere new, gives the same numbers. Without that, "reproducible" was a claim, not a result.

Phase 2 builds retrieval on top of these chunks, so this is the last cheap moment to make the base trustworthy.

## 3. How it works under the hood

Phase 1, end to end:

```mermaid
flowchart LR
    E[EDGAR<br/>download + sha256 manifest] --> P[parse<br/>Docling HTML, network blocked]
    P --> C[chunk<br/>512 BGE-M3 tokens, labels]
    C --> L[load<br/>one transaction per filing]
    L --> S[chunk-stats<br/>READ ONLY, cross-checked]
    S --> R[committed report<br/>JSON + Markdown]
    S --> G[run log<br/>git-ignored: reruns, sizes]
```

- **`ingest`** is a loop in `scripts/tasks.ps1` that calls the script itself once per step: `& $PSCommandPath $Step`. Each step exits with its own code, and the loop stops at the first one that isn't 0. It adds no logic of its own. The parse lock, the allowlist and the cross-checks all live in the steps, so `ingest` can't skip any of them.
- **First-load record.** `evals/results/phase1-load-first-run.json` holds the numbers printed by the first full load, copied from PROGRESS P1.5 with the source named. The generator validates it with a strict Pydantic model (`FirstLoad`). It then checks that the record describes the data now in Postgres (tenant, filings, chunks, tokens). That is the 11th cross-check: a record for a different load makes the run fail.
- **Run log.** `run_log()` collects what drifts: the last load run, labelled by `load_run_kind()` as `full load`, `rerun (nothing written)` or `partial load (n of m written)`, and the table sizes. It writes them to `data/reports/stats_run.json` with a timestamp. Timestamps are fine there because that file isn't evidence.
- **The proof** is an opt-in pytest test, `tests/integration/test_ingest_e2e_live.py`. It uses the same `throwaway_database()` helper as every integration test. It migrates to head, runs `load.main` with the report redirected to a temp file, runs `stats.main` into temp files, and compares bytes with the committed ones. The database is dropped on exit, even if an assertion fails.

## 4. How we did it

**Name the run by what it did** (`warden/ingest/stats.py`):

```python
def load_run_kind(totals: Mapping[str, int]) -> str:
    """Names a load run by what it did, so a skip-only rerun is never read as the load cost."""
    if totals["written"] == 0:
        return "rerun (nothing written)"
    if totals["written"] == totals["filings"]:
        return "full load"
    return f"partial load ({totals['written']} of {totals['filings']} written)"
```

**Check the record against the data:**

```python
def check_first_load(first: FirstLoad, snap: DatabaseSnapshot, tenant: str) -> str:
    """The recorded first load must describe the data that is in the database now."""
    name = "first full load record = database (tenant, filings, chunks, tokens)"
    want = (tenant, len(snap.documents), len(snap.chunks), sum_tokens(snap.chunks))
    got = (first.tenant, first.filings, first.chunks, first.tokens)
    if got != want or first.written != first.filings:
        raise StatsMismatchError(f"{name}: record {got}, database {want}")
    return name
```

**Chain the steps, stop at the first failure** (`scripts/tasks.ps1`):

```powershell
"ingest" {
    foreach ($Step in @("download", "parse", "chunk", "load", "chunk-stats")) {
        Write-Host "== ingest: $Step ==" -ForegroundColor Cyan
        & $PSCommandPath $Step
        if ($LASTEXITCODE -ne 0) {
            Write-Host "ingest stopped at '$Step' (exit code $LASTEXITCODE)" -ForegroundColor Red
            exit $LASTEXITCODE
        }
    }
}
```

**Results on 2026-12-20:**
- **`ingest`:** exit 0 in 36.8 s with everything cached (0 EDGAR requests, 0 parsed, 0 chunked, 0 written), ending with `11 cross-checks passed`.
- **Failure case:** with `POSTGRES_PORT=1` it printed `ingest stopped at 'load' (exit code 2)`, and chunk-stats never ran.
- **End-to-end proof:** `1 passed`, wall 8.9 s for migrate + load + stats + drop, and 0 `warden_test_%` databases left.

**What each Phase 1 tutorial taught:**

| Tutorial | Topic | The idea to keep |
| --- | --- | --- |
| 09 | Schema and Alembic migrations | Every schema change is a reviewed, reversible revision; tenant isolation starts in foreign keys |
| 10 | EDGAR downloader | A committed sha256 manifest is the corpus's lockfile; reruns make 0 requests |
| 11 | Docling parsing | Our code picks the parser, never the file; untrusted bytes are parsed with the network blocked |
| 12 | Chunking and labels | Measure before choosing sizes; a wrong label is worse than none, so unclear text stays unmapped |
| 13 | Loading into Postgres | Replace a filing's chunk set in one transaction; the database enforces the label rules too |
| 14 | Chunk statistics | Compute from the database, cross-check, keep it deterministic, write down where it's weak |

## 5. Why we did it this way

- **A record file rather than re-measuring.** Reloading the dev database just to regenerate a number we already have would cost a reload and prove nothing new. Parsing PROGRESS.md would be fragile. Hard-coding 12.2 in Python would hide where it came from. A small JSON file with a `source` and a `note` keeps the number honest and checkable.
- **The proof as an opt-in test, not a script.** The `throwaway_database()` helper already creates a random database and always drops it. Reusing it means the proof can't touch the main database. Marking it `corpus` (not `integration`) keeps it out of CI and out of `pytest -m integration`, because it needs the 793 MiB of local parse output.
- **`ingest` calls the tasks instead of the Python modules.** One definition of each step means `ingest` can't drift from `load` or `chunk-stats` as they evolve.

## 6. Trade-offs

- **Gained:**
  - the committed report is now stable while the data is unchanged, on any machine;
  - the load cost shown is the real one, with its date and source;
  - the pipeline runs in one command;
  - reproducibility is a measured result.
- **Gave up:**
  - the first-load row is a transcription, and its code commit wasn't recorded;
  - the proof needs the local corpus, so CI can't run it;
  - `ingest` always runs `download`, which needs `EDGAR_USER_AGENT` in `.env` even when nothing is downloaded.
- **When we'd choose differently:** if loads became frequent or slow, the loader itself should write the first-load record, and a nightly self-hosted runner could run the proof.

## 7. Impact

Phase 1 is done. Final numbers:
- **Corpus:** 50 filings, 22,624 chunks, 6,654,077 tokens. Tokens per chunk: min 1, p5 24, median 318.0, p95 505, max 512.
- **Labels:** labelled share 89.5%, with 0 invented labels.
- **Load:** first full load 12.2 s.
- **Checks:** 11 of 11 cross-checks, and a byte-identical report from a fresh database.

**Where Warden is weak** (from the report, and why it matters for Phase 2):
- **XOM:** labelled share is 23.2%. Its whole Financial Section (315-405 chunks per year) has no Item label, so an "Item 7" or "Item 8" filter can't find Exxon's MD&A or statements. The golden set must include such questions, so the gap shows up in Recall@10.
- **JPM:** 403 chunks unmapped over five years (exhibit list, selected data, glossary). Also, its Operational Risk Management pages carry Item 1C, because that's the narrowest stated range (D-039).
- **JNJ 2021-2022:** Item 8 is found by the text fallback, not a heading.
- **Tiny chunks:** 1,522 chunks are 1-32 tokens (p5 = 24). They can rank high in BM25 on exact words and crowd the top 10.
- **Not built yet:** only btree indexes exist (Phase 2 adds GIN and HNSW), and 0 chunks are embedded. Everything runs as the table owner, without RLS (Phase 3).

**What Phase 2 builds on:** chunks with stable keys and Item labels, a CIK-to-ticker map in config, a context budget (top 10 × p95 = 5,050 of 8,192 tokens), and a one-command pipeline that rebuilds it all.

## 8. Changes made

- **Code:**
  - `warden/ingest/stats.py`: `FirstLoad`, `read_first_load`, `load_run_kind`, `check_first_load`, `run_log`, `run_log_line`; the report drops `load_last_run` and `database_bytes`;
  - `scripts/tasks.ps1` and `Makefile`: the `ingest` task;
  - `pyproject.toml`: the `corpus` marker, excluded by default.
- **Data:** `evals/results/phase1-load-first-run.json` (new); `evals/results/phase1-chunk-stats.json` and `docs/reports/phase1-chunk-statistics.md` (regenerated).
- **Tests:**
  - `tests/test_stats.py`: run kinds, the first-load row, the record refused for other data, the strict model, no sizes in the report, the run log;
  - `tests/integration/test_stats_live.py`: 11 checks, sizes only in the run log, nothing written on a mismatch;
  - `tests/integration/test_ingest_e2e_live.py` (new, opt-in);
  - `tests/load_fixture.py`: writes a matching first-load record.
- **Docs:**
  - DECISIONS: dated notes on D-034, D-035 and D-040, plus new D-041 and D-042;
  - PROGRESS: Phase 1 done, Phase 2 current, carried-forward lists;
  - system-design 3.3 and the architecture trust row for the stats generator;
  - Build Plan: parsing row, repo layout, where decisions live;
  - AGENTS.md: Phase 1 commands;
  - tutorial 14: dated update notes;
  - COMMANDS.md section 25 (Daily use is now 26);
  - README.

## 9. Try it yourself

```powershell
.\scripts\tasks.ps1 ingest
```
Expect each `== ingest: <step> ==` header, then `11 cross-checks passed` and a `not in the report (run log, git-ignored)` line. Exit code 0.

```powershell
git status --short
```
Expect nothing: the regenerated report is identical to the committed one.

```powershell
uv run pytest tests/integration/test_ingest_e2e_live.py -m corpus -s
```
Expect `end-to-end (migrate + load + stats + drop) wall ... s` and `1 passed`.

## 10. Common mistakes and debugging

- **`first full load record = database ...: record (...), database (...)`.** The data in Postgres isn't the data the record describes, for example after re-chunking. Do a real full load, then update the record from that run's printed summary, with its date and source.
- **The e2e test fails on bytes with `+dirty` in the diff.** The generator records the last commit of `warden\`, `config\` and `evals\datasets\corpus\`. With uncommitted changes there, the code commit differs from the committed report's. Commit first.
- **`ingest` stops at `download`.** `EDGAR_USER_AGENT` is missing from `.env`. It's needed even when every file is already verified.
- **A red `NativeCommandError` instead of `ingest stopped at ...`.** You added `2>&1` in Windows PowerShell 5.1, which wraps stderr lines in errors. Drop the redirect.
- **Leftover `warden_test_*` databases after a crash.** Check with the command in COMMANDS.md section 25. Drop one with `DROP DATABASE ... WITH (FORCE)`, never touching the main database.

## 11. Interview questions

**How do you prove a data pipeline is reproducible?**
Rebuild it somewhere fresh and diff the output. We migrate a throwaway database, load it from the cached chunks, and run the statistics generator. The JSON and Markdown must be byte-identical to the committed files. Then the database is dropped. It passed in 8.9 s.

**Why did you take table sizes out of a statistics report?**
They aren't facts about the data. Two databases with the same 22,624 rows had chunks tables of 58,736,640 and 58,834,944 bytes, because page layout and vacuum state differ. A committed report must stay identical while the data is unchanged, so sizes go to a git-ignored, timestamped log.

**What would you tell a reviewer about where your ingestion is weak?**
Exxon is the weak spot. Its MD&A and statements sit in a Financial Section that its Item pointers name only by title, and we refuse to guess the boundaries. So 77% of a recent Exxon filing has no Item label. Retrieval can still find that text, but not through an Item filter, and the golden set will measure that directly.

## 12. Further reading

- PostgreSQL documentation: [Database File Layout and the visibility map](https://www.postgresql.org/docs/16/storage-vm.html)
- PostgreSQL documentation: [Routine Vacuuming](https://www.postgresql.org/docs/16/routine-vacuuming.html)
- pytest documentation: [Working with custom markers](https://docs.pytest.org/en/stable/example/markers.html)
- Reproducible Builds: [Definitions](https://reproducible-builds.org/docs/definition/)
