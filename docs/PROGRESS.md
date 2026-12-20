# Warden: Progress

Current phase: 2. Retrieval (Gate 1): not started, checklist comes at kickoff
Started: 2026-12-12 (target finish: 2027-03-21)
Last updated: 2026-12-20

| Stage | Phase | Weekend(s) | Status | Key result |
| --- | --- | --- | --- | --- |
| A. Foundation | 0. Setup | 12–13 Dec 2026 | Done | Full smoke 23/23 PASS: reader 0.157 s, planner 1.156 s, VRAM 6218/8151 MiB, Qwen 100% on GPU |
| A. Foundation | 1. Ingestion | 19–20 Dec | Done (2026-12-20) | 50 filings downloaded and verified (248.3 MiB); 50/50 parsed with Docling, 48/50 with all key Item headings; 22,624 chunks (1-512 BGE-M3 tokens), 0 invented section labels; all 50 documents and 22,624 chunks in Postgres for tenant firm-a, counts equal to chunk_report.json, rerun writes 0; chunk-statistics report committed (89.5% of non-front-matter chunks labelled; done-when met); a fresh database reproduces the report byte for byte |
| A. Foundation | 2. Retrieval (Gate 1) | 26 Dec – 4 Jan 2027 | Not started (current; checklist comes at kickoff) | |
| B. Core system | 3. Answers and multi-tenant auth | 9–18 Jan | Not started | |
| B. Core system | 4. Baseline agent and suites (Gate 2) | 23 Jan – 1 Feb | Not started | |
| C. Defence | 5. Security layers | 6–15 Feb | Not started | |
| C. Defence | 6. Reliability harness | 20–21 Feb | Not started | |
| C. Defence | 7. MCP tool server | 27–28 Feb | Not started | |
| D. Prove and ship | 8. GPU study | 6–7 Mar | Not started | |
| D. Prove and ship | 9. Full eval, CI/CD, monitoring (Gate 3) | 13–14 Mar | Not started | |
| D. Prove and ship | 10. Showcase | 20–21 Mar 2027 | Not started | |

Dates are the Build Plan's; if a weekend slips, every later date moves back one week.

## Current phase checklist (Phase 2: Retrieval, Gate 1)
Status: not started; the checklist comes at kickoff.
Done when: a table shows Recall@10 for dense-only, BM25-only, hybrid and hybrid + rerank. Gate 1: hybrid + rerank reaches Recall@10 >= 0.85, or we know exactly why not (Build Plan, Phase 2).

### Carried into Phase 2
- Create the GIN index on `chunks.tsv` and the HNSW index on `chunks.embedding` (neither exists yet; only btree indexes today).
- After embedding or re-embedding the chunks, run `VACUUM ANALYZE chunks` so the planner's statistics and the visibility map match the new rows.
- Filter companies by CIK resolved from `config/corpus.toml`, never by the free-text `documents.company` (D-040); add a (tenant_id, cik, year) index for it (D-035 note).
- Include XOM financial-statement questions in the golden set: XOM's labelled share is 23.2% (its whole Financial Section is unmapped, 315-405 chunks per year), so an Item filter can't find them; the golden set must show that honestly.
- Watch tiny chunks in BM25 top-10: p5 is 24 tokens and 1,522 chunks are 1-32 tokens (headings, "None.", small tables), which can rank high on exact terms and crowd out real answers.
- Other weak spots to read the Recall@k tables against: JPM's 403 unmapped chunks (exhibit list, selected data, glossary), JNJ 2021-2022 Item 8 via text fallback, JPM Item 1C pages that also hold operational-risk text (D-039).

### Carried into Phase 3
- Row-Level Security policies and a non-owner app role before any API read (today everything runs as the owner, so RLS would test nothing; D-038).
- The two-tenant layout: does the second firm get all 50 filings or a split (D-037)? Decide with the RLS isolation tests.
- The context budget measured with Qwen's own tokenizer: top-8 vs top-10 chunks, and what Qwen3's thinking tokens cost when thinking is on (today's numbers are BGE-M3 tokens: top 10 x p95 = 5,050 of 8,192).

## Completed phases

### Phase 1: Ingestion (done 2026-12-20)
Done when: 50 filings ingested and a chunk-statistics report is in the repo. Met: [report](reports/phase1-chunk-statistics.md), [data](../evals/results/phase1-chunk-stats.json).
- [x] P1.1 Core schema and Alembic migrations: tenants, documents, chunks (tutorial 09)
- [x] P1.2 EDGAR downloader: 10 companies x 5 fiscal years, committed manifest (tutorial 10)
- [x] P1.3 Parse filings with Docling: pre-clean, cached JSON, parse report (tutorial 11)
- [x] P1.4 Structure-aware chunking by section, with metadata (tutorial 12)
- [x] P1.5 Store documents and chunks in Postgres (tutorial 13)
- [x] P1.6 Chunk-statistics report (tutorial 14)
- [x] P1.7 Phase close: report fixes, one-command `ingest`, end-to-end proof in a throwaway database, docs audit (tutorial 15)

Headline numbers:
- 50 filings (10 companies x 2021-2025, 248.3 MiB) downloaded and verified against the committed manifest; 50/50 parsed, 48/50 with every key Item as a heading.
- 22,624 chunks, 6,654,077 BGE-M3 tokens; prose 14,120 chunks, tables 8,504.
- Tokens per chunk: min 1, p5 24, median 318.0, p95 505, max 512.
- Labelled share 89.5% (XOM 23.2%, JPM 93.0%, the other eight 100.0%); 0 invented labels.
- All in Postgres for tenant firm-a, cross-checked 11 of 11. First full load 12.2 s, peak 85.3 MiB; a rerun writes nothing.


### Phase 0: Setup (done 2026-12-12)
- [x] P0.1 Repo skeleton and Python tooling (tutorial 01)
- [x] P0.2 Postgres 16 + pgvector in Docker Compose (tutorial 02)
- [x] P0.3 LiteLLM gateway: routing, fallbacks, fail-closed reader (tutorial 03)
- [x] P0.4 Self-hosted Langfuse v4 and LiteLLM tracing (tutorial 04)
- [x] P0.5 Prometheus, Grafana, GPU exporter and `doctor` (tutorial 05)
- [x] P0.6 One-command start and the Phase 0 smoke test (tutorial 06)
- [x] P0.7 CI skeleton and pre-commit checks (tutorial 07)
- [x] P0.8 Phase close (COMMANDS.md section 14)
- [x] Follow-ups: clear error when docker isn't on PATH, with a DOCKER_EXE fallback (COMMANDS.md sections 15–16); model alias, resolved model, provider and fallback on every trace, failed calls marked `call_failed` (tutorial 08)
- [x] Done when: one command starts everything; a call to each model shows in Langfuse with tokens, latency, VRAM
      (evals/results/phase0-smoke-20261211T183258Z.json)

## Latest numbers
Phase 0 smoke (2026-12-11, qwen3:8b Q4_K_M ctx 8192; nvidia/nemotron-3-ultra-550b-a55b:free; prompt phase0-smoke-v1; commit: uncommitted):
reader 23/2 tokens, 0.157 s, VRAM 6218/8151 MiB (model 5908 MiB, 100% GPU); planner 23/17 tokens (14 reasoning), 1.156 s; 1 OpenRouter request.

P1.1 (2026-12-17, branch phase1/p1.1-schema-migrations): 88 unit tests and 20 integration tests pass; migration 0001 at head on the dev database.

P1.2 EDGAR download (2026-12-17, branch phase1/p1.2-edgar-downloader; manifest evals/datasets/corpus/edgar_manifest.json):
50 filings (10 companies × years 2021–2025), 260,409,659 bytes (248.3 MiB); first run 98 requests, 50 downloads, 0 failures; second run 0 requests, 50 skipped (sha256 verified). Largest file: JPMorgan 2021, 16,005,881 bytes. Tests: 142 unit, 24 integration, 1 opt-in `edgar`.

P1.3 Docling parse (2026-12-18, branch phase1/p1.3-docling-parsing; report evals/datasets/corpus/parse_report.json; docling-slim 2.159.1, preclean-v2):
50 parsed, 0 failed; parse time 302.2 s total (CPU 290.1 s), worst 22.1 s (JPMorgan 2025); worst peak memory 1,000.8 MiB; 831,639,076 bytes of JSON (data/parsed 793.4 MiB on disk); whole run 509.1 s, one run kept awake on AC power. Second run: 0 parsed, 50 cached, 0.3 s. All key Items (1, 1A, 7, 7A, 8) as headings in 48/50; JNJ 2021 and 2022 miss Item 8. Tests: 186 unit, 24 integration, 1 opt-in `edgar`.

P1.4 Chunking (2026-12-20, branch phase1/p1.4-chunking; report evals/datasets/corpus/chunk_report.json; chunker-v1, footer-v1, labels-v1, tables-v2; BGE-M3 tokenizer.json @ 5617a9f6, max 512 tokens, no overlap):
50 chunked, 0 failed; 22,624 chunks, 6,654,077 tokens (per chunk min 1, median 318, p95 505, max 512; 0 over the max); every chunk has a page and a section_source. Labels: heading 14,235, page_xref 4,834 (JPM, 18 page ranges used, 0 rejected), text_fallback 494 (JNJ 2021-2022 Item 8), front_matter 773, unmapped 2,288 (JPM and XOM trailing sections, 10 threshold trips). 8,504 table chunks, 270 pointer chunks, 23 split sentences, 20 table rows as text; 9,766 footer lines removed, 1,414 page-split paragraphs rejoined. Full run from an empty cache 72.6 s, peak memory 915.0 MiB; rerun 0 chunked, 50 cached, 5.2 s. data/chunks 36.5 MiB. Tests: 260 unit, 24 integration, 1 opt-in `edgar`.

P1.5 Load into Postgres (2026-12-20, branch phase1/p1.5-store-chunks; migration 0002 at head on the dev database; tenant firm-a; chunker-v1):
first run 50 written, 0 skipped, 0 rejected: 22,624 chunks, 6,654,077 tokens; wall 12.2 s, peak memory 85.3 MiB. Rerun: 0 written, 50 skipped, 2.1 s, 83.8 MiB; Postgres counters after two reruns still show only the first run's inserts (chunks 22,624, documents 50, tenants 1) and 0 updates, 0 deletes. `scripts/verify_load.py`: 7/7 checks equal chunk_report.json (50 documents, 22,624 chunks, 6,654,077 tokens; per section_source heading 14,235, page_xref 4,834, text_fallback 494, front_matter 773, unmapped 2,288; 0 of 50 filings differ in chunks, tokens or section_source counts; 0 NULL tsv; 0 orphan chunks). Table sizes (pg_total_relation_size, with TOAST and indexes): documents 139,264 bytes, chunks 58,736,640 bytes (56.0 MiB). Tests: 306 unit, 63 integration, 1 opt-in `edgar`.

P1.6 Chunk statistics (2026-12-20, branch phase1/p1.6-chunk-stats; `uv run python -m warden.ingest.stats --tenant firm-a`; code commit 31149b4; report [docs/reports/phase1-chunk-statistics.md](reports/phase1-chunk-statistics.md)):
computed from Postgres in one READ ONLY transaction, 10 of 10 cross-checks passed (manifest, chunk_report.json, parse_report.json); a second run was byte-identical (`git diff --stat` empty). 50 filings, 22,624 chunks, 6,654,077 tokens; prose 14,120 chunks / 4,336,742 tokens, tables 8,504 / 2,317,335. Tokens per chunk: min 1, p5 24, p25 131, median 318.0, p75 466, p95 505, p99 511, max 512 (mean 294.1); 6,698 chunks in the 449-512 bucket. Labelled share (heading + page_xref + text_fallback over non-front-matter chunks) 89.5% overall; XOM 23.2%, JPM 93.0%, every other ticker 100.0%. Context budget at the reader's num_ctx 8,192: top 10 x p95 = 5,050 tokens, 3,142 left for prompt, question and answer (BGE-M3 tokens, an estimate for Qwen3). 270 pointer chunks, 23 split sentences, 20 rows as text, 14 chunks start with a lower-case letter, 0 embedded. Tests: 341 unit, 66 integration, 1 opt-in `edgar`.

P1.7 Phase close (2026-12-20, branch phase1/p1.7-phase-close; code commit 54c802d):
`.\scripts\tasks.ps1 ingest` ran download (0 requests, 50 verified), parse (0 parsed, 50 cached), chunk (0 chunked, 50 cached), load (0 written, 50 skipped) and chunk-stats (11 of 11 cross-checks) in 36.8 s, exit 0; with Postgres unreachable it stopped at `load` (exit 2) and chunk-stats never ran. The report is byte-identical across two runs. End-to-end proof (`uv run pytest tests/integration/test_ingest_e2e_live.py -m corpus -s`): a throwaway database migrated to head, loaded from the cached chunks (50 written) and run through chunk-stats gave JSON and Markdown byte-identical to the committed files; wall 8.9 s for migrate + load + stats + drop; the database was dropped (0 `warden_test_%` databases left).
Table sizes, measured on 2026-12-20 (`pg_total_relation_size`, with TOAST and indexes; no longer in the committed report because they drift): dev database documents 139,264 bytes, chunks 58,736,640 bytes; fresh throwaway database chunks 58,834,944 bytes for the same rows. Tests: 354 unit, 66 integration, 1 opt-in `edgar`, 1 opt-in `corpus`.

## Blockers and questions
- CI on GitHub: resolved. First run passed on 2026-12-13 (push to main); PR #1's run and the post-merge run on main passed on 2026-12-17.
- OpenRouter free tier is 50 requests/day: check before Phase 4, whose planner bake-off spends requests. The Build Plan's decision point on the one-time $10 top-up is "before Phase 9".
- Trace content policy: decide before Phase 5 what document and tool text Langfuse may store, since traces aren't the audit log (D-011).
- LiteLLM mock-testing switch (D-009): turn it off before Phase 9.
- Docker Desktop stale port forwards (D-005): handled by doctor and the recovery ladder.
- P1.5 migration 0002: resolved (D-035).
- Two-tenant layout (both firms get all 50 filings, or a split): open, decide in Phase 3 (D-037).
- Search indexes: no GIN on `chunks.tsv` and no HNSW on `embedding` exist yet; Phase 2 adds both (see "Carried into Phase 2").

## Posts published
-
