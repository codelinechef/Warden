# Warden: Decisions

One entry per important choice. These become interview answers and LinkedIn posts.

## Template
### D-000: Title (date, phase)
- Chose:
- Alternatives:
- Why:
- Trade-off accepted:

---

### D-001: Planner on OpenRouter, reader on local Qwen 8B (2026-12-11, planning)
- Chose: a free OpenRouter model plans; Qwen 8B on Ollama reads untrusted text and judges evals.
- Alternatives: fully local; fully API.
- Why: planning needs the strongest model and never sees document text; private and untrusted text stays on my GPU.
- Trade-off accepted: depends on free-tier limits; mitigated with LiteLLM fallbacks and recording exact model IDs.

### D-002: Production scope (2026-12-11, planning)
- Chose: Docker Compose locally, GitHub Actions CI with a self-hosted GPU runner, Prometheus + Grafana.
- Alternatives: AWS demo; Kubernetes + Terraform.
- Why: shows production discipline without cloud cost; keeps scope finishable in 15 weekends.
- Trade-off accepted: no public live demo in v1; a demo video instead.

### D-003: Extra scope (2026-12-11, planning)
- Chose: MCP server, real multi-tenant auth, quantisation study. Timeline extended to 15 weekends.
- Alternatives: keep 12 weekends and move extras to v2.
- Why: each adds a measurable security or GPU result and a post.
- Trade-off accepted: three more weekends.

### D-004: Postgres for vectors, text search and permissions (2026-12-11, planning)
- Chose: PostgreSQL 16 + pgvector + Row-Level Security.
- Alternatives: Qdrant or another vector DB plus a separate permission layer.
- Why: permissions enforced in the database itself, one system to run and learn.
- Trade-off accepted: less vector-search tuning than a dedicated engine at large scale.

### D-005: Diagnose stale Docker Desktop port forwards instead of trusting healthchecks (2026-12-12, phase 0)
- Chose: `doctor` probes each service inside the Compose network first, then from Windows, and gives one of six verdicts: OK, NOT RUNNING, SERVICE PROBLEM, STALE PORT FORWARD, PORT RESERVED (inside a Windows excluded port range) or PORT TAKEN (another Windows program owns the port). `up` runs it, and every integration test checks inside-first.
- Alternatives: rely on container healthchecks; restart Docker whenever something fails.
- Why: after `wsl --shutdown` with Docker Desktop open, a Docker Desktop restart, or the laptop sleeping, Docker Desktop's Windows listener (com.docker.backend) can accept then drop connections while containers are healthy. Doctor caught it on its first run, and the recovery ladder (COMMANDS.md section 10) fixes it. Prevention habits from the same section: quit Docker Desktop before any `wsl --shutdown`; turn off Resource Saver; use `127.0.0.1`, not `localhost`, in scripts; run `./scripts/tasks.ps1 down` before closing the laptop lid.
- Trade-off accepted: `up` takes a few seconds longer and fails until Windows can actually reach every port.

### D-006: Pin LiteLLM to v1.113.2 by tag and digest (2026-12-11, phase 0)
- Chose: ghcr.io/berriai/litellm:v1.113.2, digest recorded, checked against the known-compromised Oct 2026 image; settings verified in that version's source, not the latest docs.
- Alternatives: main-stable / latest tags.
- Why: the gateway holds every API key and sees every prompt; a moving tag can change behaviour or ship malicious code. Same principle later applied to Actions (SHA) and hooks (frozen revs).
- Trade-off accepted: manual upgrades, re-checked each time.

### D-007: Langfuse v4 self-hosted, trimmed: ports remapped, AI gateway dropped (2026-12-11, phase 0)
- Chose: the official v4.97.0 compose, minus langfuse-ai-gateway; web on 127.0.0.1:3001 (Grafana on 3002); ClickHouse, Redis, MinIO, Postgres and worker not published on the host.
- Alternatives: the official file as is.
- Why: the official file publishes web on 3000 for all interfaces, MinIO on 9090 (Prometheus) and Postgres on 5432 (Warden's Postgres). The AI gateway duplicates LiteLLM, which AGENTS.md makes the only path to models.
- Trade-off accepted: diverges from upstream; upgrades need a manual diff.

### D-008: VRAM recorded as a child span on each call's trace (2026-12-12, phase 0)
- Chose: choose the trace ID up front, measure VRAM with host nvidia-smi (+ Ollama /api/ps) right after the call, post an OTLP span `vram_after_call` parented to the generation, then read it back.
- Alternatives: request metadata (fixed before the call ends); Langfuse trace-update API (not available in v4 events_only mode); Prometheus (15 s scrape, can predate the call).
- Why: VRAM sits next to the call's tokens and latency, measured at the right moment, and is verified.
- Trade-off accepted: not a field on the generation itself, so you can't filter calls by VRAM; the figure is GPU-wide.

### D-009: LiteLLM mock-testing switch left on until Phase 9 (2026-12-11, phase 0)
- Chose: `dangerously_allow_mock_testing_request_params: true` in config/litellm.yaml.
- Alternatives: off, with no way to test retry/fallback/fail-closed paths without spending real requests.
- Why: integration tests and the no-retry proof fake provider failures for free; it can only fake failures, not reach new models.
- Trade-off accepted: any master-key holder can trigger fake errors. Must be turned off before any shared deployment (Phase 9 checklist).

### D-010: LiteLLM /metrics not scraped yet (2026-12-11, phase 0)
- Chose: Prometheus scrapes only itself and the GPU exporter (monitoring/prometheus/prometheus.yml).
- Alternatives: give Prometheus the master key; disable /metrics auth.
- Why: both weaken a defence for a Phase 0 nice-to-have.
- Trade-off accepted: no gateway request/latency graphs until Phase 9 (with the Warden API's /metrics and a scoped key).

### D-011: Traces are best-effort observability, not an audit log (2026-12-12, phase 0)
- Chose: Langfuse via LiteLLM's async OTel batch exporter; LiteLLM does not depend on Langfuse being up.
- Alternatives: block model calls until a trace is persisted.
- Why: a tracing outage must not stop the agent; spans can be dropped if Langfuse is down.
- Trade-off accepted: Langfuse can't prove an action happened. The audit log that security claims rely on is the Phase 3 audit log (the `audit_log` table), which Warden writes in the same database transaction as the action it records.

### D-012: The reader fails closed, with no cloud fallback (2026-12-11, phase 0)
- Chose: the `reader` alias (Qwen 8B on the host's Ollama) has no fallback in config/litellm.yaml; the only fallback is planner -> planner-fallback, and `default_fallbacks` is not set. If Ollama is down, reader calls fail.
- Alternatives: fall back to an OpenRouter model when Ollama is unavailable.
- Why: the reader is the only model that sees untrusted document text (D-001). A cloud fallback would send that text, and any injection in it, off the machine; failing is safer than silently changing who reads it.
- Trade-off accepted: any Ollama outage stops every step that needs the reader until Ollama is back.

### D-013: Schema changes only through Alembic migrations (2026-12-13, phase 1)
- Chose: every table, column, constraint and index is created or changed by an Alembic revision in warden/db/migrations/, written as explicit SQL. The init script (config/postgres/init/01-extensions.sql) keeps only `CREATE EXTENSION IF NOT EXISTS vector`.
- Alternatives: more init scripts; SQLAlchemy `create_all()`; autogenerated migrations from Python models.
- Why: init scripts run once on an empty volume and `create_all()` can't alter anything; migrations are versioned, reviewable, reversible and recorded in the database (`alembic_version`). The extension stays in the init script because the migrations' `vector` type needs it first and creating extensions needs superuser rights.
- Trade-off accepted: every schema change, however small, is a new revision file, and an applied revision is never edited.

### D-014: A filing's year is the calendar year of its reportDate, with a 52/53-week rule (2026-12-17, phase 1)
- Chose: `year` = calendar year of the 10-K's reportDate (the period of report); a reportDate in 1–7 January counts as the previous year (warden/ingest/edgar.py `fiscal_year`). The corpus takes each company's latest 5 10-Ks with year ≤ 2025 (`[selection]` in config/corpus.toml), so all ten companies cover 2021–2025.
- Alternatives: filing year; each company's own fiscal-year label (XBRL fiscalYearFocus, a second API); plain calendar year of reportDate; "latest 5" with no year cap.
- Why: reportDate is in the submissions JSON for every filing and means the same thing for every company. Plain calendar year gave Johnson & Johnson two "2023" filings (years ending Sunday 1 Jan 2023 and 31 Dec 2023); the 1–7 January rule fixes 52/53-week years without touching Walmart's and NVIDIA's late-January year ends. Without a cap, companies whose FY2026 10-K is already filed (Apple, Microsoft, NVIDIA, Walmart) would cover 2022–2026 and the rest 2021–2025.
- Trade-off accepted: "2025" covers different months per company (Walmart's 2025 ends 31 Jan 2025, mostly calendar 2024); questions comparing companies "in 2025" compare fiscal years, not calendar periods.

### D-015: The manifest defines the corpus (2026-12-17, phase 1)
- Chose: evals/datasets/corpus/edgar_manifest.json, committed, lists every filing with accession number, source URL, sha256 and size. Reruns verify files against it and never re-select from EDGAR; a sha256 mismatch is an error naming the file; `--refresh` only selects companies missing from it. Raw files stay in the git-ignored data/.
- Alternatives: "latest on EDGAR" at every run; committing the raw files.
- Why: like a lockfile, it makes the corpus reproducible: evals, chunk statistics and results point at exact bytes, not at whatever EDGAR serves that day. A second run makes zero requests. Committing 248 MiB of filings would bloat git for data anyone can re-download and verify.
- Trade-off accepted: new filings (e.g. FY2026 10-Ks) enter only by a deliberate manifest change; a fresh clone needs one download run (98 requests) to get the files.

### D-016: Exxon Mobil's CIK set by hand to 0000034088 (2026-12-17, phase 1)
- Chose: XOM → CIK 0000034088 (EXXON MOBIL CORP), with the reason in a `note` in config/corpus.toml. `resolve` only fills missing CIKs, so it can't undo this.
- Alternatives: the ticker's current mapping in company_tickers.json, 0002115436 (ExxonMobil Holdings Corp); drop Exxon from the corpus.
- Why: the current mapping points to a new registrant with no 10-K filings; Exxon's annual reports for 2021–2025 are filed under 0000034088.
- Trade-off accepted: one hand-maintained exception to "CIKs come from the SEC's ticker file"; a future Exxon 10-K filed by the holding company would need another deliberate change.

### D-017: Pydantic for data that crosses a boundary (2026-12-17, phase 1)
- Chose: pydantic 2.14.4 as a runtime dependency; the manifest entries and submissions rows are Pydantic models that validate formats (CIK, accession number, file name, sha256) and that a manifest `source_url` is exactly the URL built from its own fields.
- Alternatives: dataclasses with hand-written checks; no new dependency (the P1.2 brief said "no other new dependencies" next to "Pydantic where a structure crosses a boundary").
- Why: CLAUDE.md and the brief ask for Pydantic models at boundaries; the manifest is read from disk and git, so a hand-edited entry must not be able to point the downloader at another URL or path.
- Trade-off accepted: one more dependency (with pydantic-core, a compiled package).

### D-018: Parse the HTML filings with docling-slim[format-web], not PDFs and not full docling (2026-12-17, phase 1)
- Chose: Docling's HTML backend on the primary 10-K documents as EDGAR serves them (inline XBRL .htm), with `docling-slim[format-web]==2.159.1`: 46 packages, about 141 MB, no torch, no playwright.
- Alternatives: PDF parsing (the Build Plan's "PDF parsing: Docling"); the full `docling` package; `docling-slim[convert-core,format-html]`.
- Why: EDGAR's primary 10-K documents are HTML, not PDF. Printing them to PDF only to recover the structure with layout and OCR models would add GPU or CPU model work, torch and lossy steps for no gain; the HTML already carries headings (once promoted, D-021), tables and reading order. `format-html` pulls in playwright, a headless browser driver used only to render pages: a browser is exactly what could fetch URLs from an untrusted filing. `convert-core` (numpy, scipy, rtree) isn't needed when our code calls the HTML backend directly. Parsing uses no model and no GPU, so VRAM stays free for Qwen.
- Trade-off accepted: no page images or bounding boxes (citations point at sections and text, not page coordinates). If a later phase ingests PDF-only documents, that path needs its own extras and decision.

### D-019: Our code chooses Docling's HTML backend; the file's content never does (2026-12-17, phase 1)
- Chose: `warden/ingest/parse.py` builds the `InputDocument` with `InputFormat.HTML` and calls `HTMLDocumentBackend` directly, with `render_page`, `fetch_images`, `enable_remote_fetch` and `enable_local_fetch` set to False explicitly.
- Alternatives: `DocumentConverter` with format auto-detection.
- Why: auto-detection reads the head of each file and classifies inline XBRL as `XML_XBRL` ("File format not allowed" without the XBRL extra). That backend needs the XBRL taxonomy (a local package or its web cache) and converts tagged facts, not the narrative. More generally, an untrusted document's bytes must not choose which parser runs. The four fetch/render options already default to False; setting them explicitly protects against a future default change.
- Trade-off accepted: we depend on the backend's constructor API (`InputDocument`, `HTMLDocumentBackend(...).convert()`) rather than the high-level converter; a Docling upgrade must re-run the tests, and the version is in the cache key (D-024).

### D-020: Inline-XBRL hidden content: Docling's hidden-element removal plus removing every ix:header (2026-12-17, phase 1)
- Chose: rely on Docling's HTML backend, which drops elements hidden by inline style (`display:none`, `visibility:hidden`, `opacity:0`), the `hidden` attribute or `aria-hidden`; and have the pre-clean remove every `ix:header` element wherever it appears.
- Alternatives: no pre-clean (Docling alone); a broader pre-clean that strips every hidden element.
- Why: in all 50 filings every `ix:header` sits inside a `display:none` element and no file has a `<style>` block, so Docling alone already kept the hidden XBRL facts out (0 of 104, 184 and 472 distinct hidden strings appeared in three sampled outputs). A fixture showed the gap: an `ix:header` that is not wrapped in a hidden element leaks its facts into the text. Removing `ix:header` closes that with one deterministic rule; Docling's own removal handles the rest.
- Trade-off accepted: elements hidden only by a CSS class in a `<style>` block would not be removed (none in this corpus). Hidden text is dropped for the agent's reading; the attack suites (Phase 4) must keep this in mind, since a hidden-text injection is removed before retrieval.

### D-021: The pre-clean promotes 10-K Item headings to <h2>, by fixed rules, and records every change (2026-12-17, phase 1)
- Chose: `warden/ingest/preclean.py`, version `preclean-v2`, run in memory (raw file untouched; sha256 of the cleaned HTML in each sidecar). A heading is promoted only if its whole text (whitespace and &nbsp; collapsed) starts with "Item <n>." for a valid 10-K Item number, and it is either
  - an innermost block outside tables and hidden elements that is bold throughout or at most 150 characters, renamed to `<h2>`; or
  - a table with exactly one row with text, no nested table, not inside another table or a hidden element, whose text (cells joined by a space) is at most 150 characters (always required; bold not needed), replaced by an `<h2>` with that text.
  An Item with more than one candidate promotes none and is reported as a duplicate. Each promotion (Item, shape, original text) is in the parse report.
- Alternatives: leave headings as text and let P1.4 find Item boundaries with regexes; Docling's XBRL backend; "not inside a table" without the one-row exception.
- Why: no filing uses `<h1>`-`<h6>`; headings are bold spans (35 filings) or one-row layout tables (AMZN, WMT, XOM 2022-2025). Without promotion Docling emitted 0 section headers. With the block rule alone, 14 filings had no Item structure; with the table rule, 48 of 50 filings have all of Items 1, 1A, 7, 7A and 8 as headers, with 0 duplicates. Tables of contents have many rows, so they never match; a mention in a sentence never starts a block's text.
- Trade-off accepted: rules tuned on this corpus may miss other layouts. JNJ 2021 and 2022 keep Item 8 unpromoted (their heading shares a long, non-bold block with the financial-statement index) and are flagged, with no special case. A rule change means a new pre-clean version, which reparses everything (D-024).

### D-022: Docling's infer_furniture is off (2026-12-17, phase 1)
- Chose: `infer_furniture=False` in the HTML backend options.
- Alternatives: Docling's default (True).
- Why: with the default, everything before the first header (cover page, table of contents) goes to Docling's furniture layer instead of the body. Once Item headings are promoted, that would silently drop the cover page from what P1.4 chunks. A test shows the cover page moving to furniture under the default.
- Trade-off accepted: the cover page and table of contents stay in the body; P1.4 decides what to chunk and must not mistake table-of-contents rows for sections.

### D-023: A section's Part comes from its Item number, not from PART headings (2026-12-17, phase 1)
- Chose: PART I-IV headings are not promoted. P1.4 derives the Part from the Item: Items 1-4 are Part I, 5-9C Part II, 10-14 Part III, 15-16 Part IV.
- Alternatives: promote "PART I-IV" to `<h1>`.
- Why: Docling turns `<h1>` into the document title, so PARTs as `<h1>` would give each filing several titles; the Item number already fixes the Part on Form 10-K.
- Trade-off accepted: PART text stays as ordinary text items in the output.

### D-024: Parse cache key, isolation and time limit (2026-12-17, phase 1)
- Chose: cache key = (input sha256, docling-slim version, pre-clean version), stored in a sidecar next to each output; output and sidecar written atomically, sidecar last. Files are parsed one at a time, each in a spawned child process that blocks every socket connection and DNS lookup, imports Docling and reports "ready" (allowed 120 s); from then the parse gets 300 s (about 7x the slowest file measured before building, 42.3 s), after which the child is killed and the filing recorded as failed. Each filing records wall time (`perf_counter`) and CPU time (`process_time`) of its parse. A run holds an exclusive lock file (`data/parsed/edgar/.parse.lock`, created with O_CREAT|O_EXCL, holding the owner PID), so a second concurrent run exits 2 instead of writing the same cache. Output JSON is written without indentation.
- Alternatives: cache by file path or modification time; parse in the main process; parallel parsing.
- Why: a content-addressed key means a rerun with nothing changed parses nothing, and changing the parser or the pre-clean reparses exactly what it affects. A child process is the only reliable way to enforce a time limit on a pure-Python parse, gives a per-file peak memory, and lets the network block be a hard guarantee rather than a test-only check. One at a time keeps peak memory to one filing (about 1 GiB for the largest) and keeps timings comparable.
- Trade-off accepted: each file pays a process start and the Docling import (about 115 MiB and a few seconds); parsing all 50 is sequential. The limit is the OS wait timeout (`WaitForMultipleObjects` on Windows), which does not advance while the computer sleeps or is in Modern Standby, whereas wall time does: the first full run showed this (JNJ 2023 recorded 3,491 s of wall time across a standby period without hitting the limit). So timings are taken in one run with the computer kept awake on AC power, and the wall/CPU gap in the report exposes any sleep or stall. The committed report comes from such a run on 2026-12-18 (no sleep or standby events in the System log; worst wall/CPU gap 1.2 s). Keep-awake prevents idle sleep only: a sleep forced by a nearly empty battery still happened in an earlier rerun. Two overlapping runs also made sidecars and summary disagree (385.0 s vs 391.4 s), which is why the lock exists. A crash can leave the lock file behind; the error message says to delete it.

### D-025: JPMorgan Chase stays in the corpus and is flagged; P1.4 must not invent section labels (2026-12-17, phase 1)
- Chose: keep JPM. Its Form 10-K Item headings are promoted like any other filing's, but Items 7 and 8 there are short pointers into the annual-report part (MD&A and the financial statements), whose own body has no Item headings and repeats "Management's discussion and analysis" as a running page header. The parse report records, for every filing, the characters and text items under each Item heading, so such stub sections are visible; filings missing key Item headers (JNJ 2021, 2022: Item 8) are listed.
- Alternatives: swap JPM for another bank (a corpus change under D-015); a per-filing special case.
- Why: real corpora contain documents that don't follow the expected layout, and the retrieval and eval phases should face them. Flagging keeps the evidence visible instead of hiding it.
- Trade-off accepted: P1.4 must handle filings without usable Item headers (JPM's cross-reference layout and repeated page headers, JNJ's Item 8): it may leave such text without an Item label, but must never invent one.

### D-026: Chunk tokens are counted with BGE-M3's own tokenizer, pinned and verified (2026-12-20, phase 1)
- Chose: the `tokenizers` package 1.0.0 (Rust, abi3 wheels for Python >= 3.11 on Windows and Linux) loading only `tokenizer.json` of BAAI/bge-m3 at commit 5617a9f61b028005a4858fdac845db406aefb181 (main on 2026-12-18, last changed 2024-07-03), 17,098,108 bytes, sha256 21106b6d7dab2952c1d496fb21d5dc9db75c28ed361a05f5020bbba27810dd08, all in `config/tokenizer.toml`. Downloaded once by `chunk` over https from huggingface.co (one redirect, only to *.hf.co), verified before it is written and on every load (a mismatch is an error), stored in `data/models/` (git-ignored). Counts never truncate or pad and exclude <s> and </s>.
- Alternatives: `transformers` (pulls in a large stack and torch for a tokenizer); counting characters or words; tiktoken (a different model's tokens); downloading at an unpinned revision.
- Why: chunk sizes must be in the units the embedding model reads (Phase 2), and characters are a poor proxy ("Net sales were $394,328 million in 2022." is 40 characters and 12 tokens). A pinned commit plus sha256 makes the ruler reproducible and tamper-evident.
- Trade-off accepted: one network download on first use (the only network access in P1.4); `tokenizers` 1.0 is two weeks old and pulls in `huggingface-hub`, which Warden never calls. The tokenizer's sha256 is in the chunk cache key, so a new revision re-chunks everything.

### D-027: Tables become compact Markdown, kept whole or split between rows (2026-12-20, phase 1)
- Chose: our own serializer (`warden/ingest/tables.py`, tables-v2) from Docling's cell grid: a spanning cell kept once, empty spacer cells dropped, "$"/"(" joined to the next cell and "%"/")" to the previous, the first row as the header, and (v2) an empty first cell for a row without a label in a table whose rows mostly have one, so a "2025 | 2024" header sits over its values. A table that fits is one chunk; a larger one is split between rows with the header row repeated; a single row too large even then (prose in a cell, 20 chunks in the corpus, all KO) is written as "header: value" text, split like a paragraph and flagged `row_as_text`.
- Alternatives: Docling's `export_to_markdown` (about 4x the tokens, e.g. 2,573 vs 671 on one measured table, and about 130 s for JPM's tables); flattening tables into text; splitting tables at the token limit.
- Why: a table's meaning lives in its rows and header; a row cut in half, or values without their column headings, can't answer "what was 2024 revenue". Fewer tokens per table means more context per retrieved chunk.
- Trade-off accepted: the header is a guess (the first non-empty row); multi-row headers repeat only their first row when split. Tables-v2 measured on AAPL 2025: 39 of 62 tables had a header row with no label cell.

### D-028: Page furniture is removed by a measured, versioned rule (footer-v1), and pages come from the longest +1 run (2026-12-20, phase 1)
- Chose: a line (a text item, or a one-row table's cells joined) of at most 80 characters is furniture when it has a footer shape AND its shape (digits replaced by #) repeats at least 20 times in the filing. Footer shapes: a bare page number; a line naming the document ("Form 10-K" or "Annual Report") with a page number first or last; a "Table of Contents" link. Each removed line is counted by kind with 3 examples in the chunk report. A block's page is the next page number below it, using only the longest run of numbers counting up by one; other bare numbers are recorded as "page reference" (table-of-contents numbers) and never used as pages. A text block starting lower-case right after one with no sentence-ending punctuation is the rest of a paragraph split at a page break and is rejoined.
- Alternatives: Docling's `infer_furniture` (moves the cover page out, D-022); dropping all short repeated lines; keeping footers.
- Why: measured on all 50 before fixing the thresholds: footer shapes repeat 58-151 times per filing (bare numbers 73-151 in 35 filings, AAPL's "Apple Inc. | 2025 Form 10-K | 12" 58-60, "Table of Contents" up to 137), while the same shapes in real content appear at most twice. JPM and JNJ lay their footers out as one-row tables (about 286 per JPM filing), which a text-only rule missed. Result: 9,766 lines removed, every one of the 22,624 chunks has a page, 1,414 page-split paragraphs rejoined (text chunks starting mid-sentence fell from 199 to 9, all legitimate lower-case starts).
- Trade-off accepted: a footer repeated fewer than 20 times stays in the text; a joined paragraph could in principle merge two short lines that only look like a continuation (both stay in the same section).

### D-029: Chunks are at most 512 BGE-M3 tokens, with no overlap (2026-12-20, phase 1)
- Chose: `max_tokens = 512` and `overlap_tokens = 0` in `config/chunking.toml`. Inside a labelled run of blocks, whole paragraphs are packed greedily up to the max; a paragraph over it is split at sentence ends (never after a known abbreviation or a single letter, and before bullets); a single sentence over it is split between clauses ("; ") and only then between words, flagged `split_sentence` (23 chunks). Tables per D-027. Every chunk has 1 <= token_count <= 512, checked when it is built.
- Alternatives: 256 (more precise but splits 2.5% of paragraphs and many tables); 1,024 (fewer, blurrier chunks); fixed-size windows with 10-20% overlap.
- Why: measured first: paragraphs median 8 tokens, p99 410, max 1,458 (512 keeps 99.3% whole); tables median 130, p95 1,030. Ten retrieved chunks use at most 5,120 of the reader's 8,192-token budget, leaving room for the question and answer, and BGE-M3 (8,192 tokens) never truncates. Overlap exists to rescue text cut mid-thought; our cuts fall at paragraph or sentence ends, and overlap would show the reader the same sentence twice and blur citations.
- Trade-off accepted: a fact split across two paragraphs in different chunks needs both retrieved; small sections give small chunks (133 chunks of 3 tokens or fewer, mostly "None.").

### D-030: Section labels: heading, then text fallback, then explicit page cross-references, else unmapped (2026-12-20, phase 1)
- Chose: `warden/ingest/labels.py` (labels-v1) labels every run of blocks, in order: (1) `heading`, the Item heading above it; (2) `text_fallback`, when a key Item (1, 1A, 7, 7A, 8) is missing from the heading sequence and exactly one plain paragraph of at most 150 characters starting "Item <n>." sits in the gap where the sequence expects it, the Item starts there; (3) `page_xref`, inside an oversized section (D-031) only: a block whose page lies in a range stated by a pointer stub of the same filing gets that pointer's Item. A pointer stub is a section of at most 1,500 characters that opens (within 300 characters) with a reference phrase ("Reference is made to", "appears on pages", "incorporated herein by reference", ...). Only its first explicit "pages A-B" range is used, only when A and B are both in the filing's recovered page sequence and A <= B; the narrowest range containing a page wins. (4) Anything else in an oversized section is `unmapped`; content before the first Item is `front_matter`. Both have section, title and Part null; `section_evidence` holds the heading, fallback line or pointer text behind every label. The rules never look at the company, and by-title mapping ("the section entitled 'Market Risks'") is rejected.
- Alternatives (measured in P1.4 Part B): (a) everything oversized unmapped (7,600 chunks lose a label, including JPM's real MD&A and statements); (b) mapping by section titles (XOM's titles give no end point, so Critical Accounting Estimates and the internal-control report would become Item 7A, and XOM 2025's first "Market Risks" line is in the Financial Section's own contents list); nearest heading above (labels JPM's MD&A as Item 15).
- Why: a wrong label is worse than none: a question filtered to Item 7 would retrieve and cite text that is not Item 7. A page range with both ends stated by the filing itself is bounded and checkable; a title is unbounded. On the 50 filings: heading 14,235, page_xref 4,834 (JPM: Items 7, 7A, 8 and, from 2023, 1C), text_fallback 494 (JNJ 2021-2022 Item 8), front_matter 773, unmapped 2,288 (JPM about 80 per filing: exhibit list, selected data, supplementary information, glossary; XOM 315-405 per filing: its whole Financial Section). 18 ranges used, 0 rejected. Every JPM range starts exactly at its section heading and ends before the next one (checked for all five years).
- Trade-off accepted: XOM's MD&A and statements stay unlabelled (retrievable, but not by an Item filter); JPM's exhibit list (really Item 15) is unmapped. Narrowest-wins gives JPM's whole Operational Risk Management section (pages 146-149 in 2025) the label 1C, because Item 1C points there for its cybersecurity disclosure; those pages also discuss operational risk generally.

### D-031: The "oversized section" threshold lives in config: >= 10x the Item's median AND >= 100,000 characters (2026-12-20, phase 1)
- Chose: `config/chunking.toml` holds `min_ratio = 10`, `min_chars = 100_000` and each Item's corpus median section length (characters of kept body text, measured on the 50 filings on 2026-12-19, fixed so one filing's labels never depend on the others). Only an oversized section's content is relabelled (D-030). The chunk report lists every trip (filing, Item, characters, ratio) and an anomaly table (sections >= 4x their median and >= 20,000 characters, key Items <= 0.1x).
- Alternatives: the ratio alone (trips on tiny Items: Item 4's median is 22 characters); size alone (trips on long legitimate Item 8s); a per-company list.
- Why: trips are exactly JPM Item 15 (50.4-54.1x, 1.09-1.17 M characters) and XOM Item 16 (119-145x, 314-382 K). Legitimately large sections stay labelled: NVDA Item 15 (5.5-5.9x, where NVDA files its statements), XOM Item 2 (45-64 K, reserves), KO 2025 Item 3 (22 K, 91x but under 100,000).
- Trade-off accepted: the medians must be re-measured if the corpus changes much; the config's sha256 is in the cache key, so editing them re-chunks everything.

### D-032: Running page headers stay in the text (2026-12-20, phase 1)
- Chose: keep repeated running headers ("Notes to consolidated financial statements", "PART II", "Item 8", "NVIDIA CORPORATION AND SUBSIDIARIES"); footer-v1 removes only footer shapes.
- Alternatives: strip any short line repeated >= 20 times at a page boundary.
- Why: measured on the final chunks of all 50 filings: lines of at most 80 characters repeated >= 20 times in a filing (after footer removal and paragraph joining) appear in 1,802 of 22,624 chunks (8.0%) but use 15,044 of 6,654,077 tokens (0.23%), under the 2% bar set for this decision; the worst filing is NVDA 2022 at 1.34%. Stripping risks removing real content that repeats (dates and column labels are in that count).
- Trade-off accepted: a little noise in some chunks; MSFT's repeated "Item 8" lines are plain text, not headings, so they never start a section.

### D-033: Chunk identity and the chunk cache (2026-12-20, phase 1)
- Chose: chunks are numbered by `ordinal` from 0 within each filing; `chunk_key` = sha256 of accession_no, ordinal and text joined by \x1f, for idempotent inserts in P1.5. Output: `data/chunks/edgar/<cik>/<accession_no>.jsonl` (git-ignored), one Pydantic `ChunkRecord` per line, written atomically, with a sidecar holding the cache key: sha256 of the parsed JSON, chunker-v1, footer-v1, labels-v1, tables-v2, the tokenizer's sha256 and the sha256 of `config/chunking.toml`. The run holds the parse lock (`data/parsed/edgar/.parse.lock`), loads the tokenizer, then blocks every socket for the rest of the run. The committed report is `evals/datasets/corpus/chunk_report.json`, built only from sidecars and free of timings, so a rerun writes the same file.
- Alternatives: random UUIDs (a rerun would insert duplicates); a key from text alone (identical boilerplate in two places would collide); a separate chunk lock.
- Why: the same filing, place and text always gives the same key, so P1.5 can upsert; any change to input, rules, ruler or settings re-chunks exactly what it affects. Full run from an empty cache 72.6 s, peak 915.0 MiB; rerun 0 chunked, 50 cached, 5.2 s.
- Trade-off accepted: any change to a filing's text renumbers its later chunks and changes their keys (P1.5 replaces a document's chunks as a set). Hashing about 800 MB of parsed JSON costs a few seconds per rerun.

### D-034: P1.5 adds migration 0002 for the new chunk columns; P1.4 changes no schema (2026-12-20, phase 1)
- Chose: no migration in P1.4. The chunk cache and report already carry section_source, section_evidence, section_title, part, is_table, is_pointer, split_sentence, row_as_text, page and chunk_key. P1.5 adds migration 0002: `chunks.section` becomes nullable (front_matter and unmapped chunks have no section), and the new columns are added (chunk_key unique per tenant).
- Alternatives: a placeholder section such as "unknown" to satisfy NOT NULL (an invented label by another name); migrating now (P1.5's job).
- Why: migration 0001 has `section text NOT NULL`, which cannot hold "no label"; the decision belongs with the code that writes the table.
- Trade-off accepted: until P1.5 lands, the chunk cache is the only place these fields exist.
- Note (2026-12-20, Phase 1 close): superseded in part by D-035. The chunk_key constraint is `UNIQUE (document_id, chunk_key)`, not "unique per tenant", because the same filing may be loaded for two tenants. P1.5 has landed, so the fields now live in Postgres too.

### D-035: Migration 0002: chunk labels as columns, and the database enforces the label rules (2026-12-20, phase 1)
- Chose: hand-written SQL revision 0002. `chunks.section` becomes nullable; new columns chunk_key, section_title, part, section_source, section_evidence, is_table, is_pointer, split_sentence, row_as_text (booleans NOT NULL DEFAULT false) and page (NOT NULL). Named CHECK constraints: section_source in the five values; section NULL exactly for front_matter/unmapped; section_title and part NULL exactly when section is; part in I-IV; section an Item number (`^[1-9][0-9]?[A-C]?$`); section_evidence NULL for front_matter/unmapped and 1-200 characters otherwise; page > 0; chunk_key 64 lowercase hex. `UNIQUE (document_id, chunk_key)` next to the existing `UNIQUE (document_id, ordinal)`; this replaces D-034's "unique per tenant" because the same filing may be loaded for two tenants. documents gains chunk_set_sha256 (64 hex) and chunker_version, set together or not at all. tenants gains `slug` (NOT NULL, unique, `^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$`): 0001 had only a display name, and the loader needs a stable identifier. Indexes: documents (tenant_id, company, year) and chunks (tenant_id, document_id) for Phase 2's metadata filters. Upgrade refuses a database that already has tenants (the new NOT NULL columns have no honest value for old rows); downgrade refuses while any chunk has a NULL section, naming the count, and never deletes data itself.
- Alternatives: Pydantic checks only (any other writer, or a future bug, could store a bad row); a CHECK on a JSON blob of labels; adding the GIN index on `tsv` now.
- Why: the database is the last line every writer passes through. The tests insert one bad row per constraint and get the named CheckViolation back. Migration 0001 has no GIN on `tsv` (its docstring defers search indexes to Phase 2), so there was none to keep; it and HNSW arrive with Phase 2's retrieval work. Full-text queries work without it (a sequential scan of 22,624 rows).
- Trade-off accepted: the rules exist twice (Pydantic in `warden/ingest/load.py`, SQL in 0002) and must change together; the tests pin both. Upgrading a non-empty database needs a manual empty-and-reload.
- Note (2026-12-20, Phase 1 close): the index on documents (tenant_id, company, year) was meant for Phase 2's metadata filters, but D-040 rules out grouping or filtering by the free-text `company`. Phase 2 filters by `cik` (resolved from `config/corpus.toml`), so it needs an index on (tenant_id, cik, year), added by a new migration; the company index can then be dropped. Carried into Phase 2 in PROGRESS.

### D-036: The loader replaces a document's whole chunk set in one transaction, and skips unchanged documents (2026-12-20, phase 1)
- Chose: `warden/ingest/load.py`. Per manifest filing: validate everything first (raw file sha256 equals the manifest's; the sidecar's chunker version is chunker-v1 and its chunk and token counts match; every line passes the strict `ChunkLine` model: extra='forbid', strict types, token_count 1-512, label consistency, chunk_key recomputed from accession_no, ordinal and text, filing fields equal to the manifest, ordinals 0..n-1). Then skip if the stored metadata, raw sha256, chunk_set_sha256 (sha256 of the JSONL bytes), chunker_version and chunk count all match, using a plain SELECT (a `FOR UPDATE` row lock would itself write the row). Otherwise, in ONE transaction: upsert the document by (tenant_id, accession_no), delete its chunks, COPY the new set, store chunk_set_sha256 + chunker_version. Fail closed: a rejected document (bad file, unknown JSONL outside the manifest, or a database error that rolled its transaction back) is listed with its reason and the run exits 1. Reasons name fields and constraints, never chunk text or Postgres' row DETAIL. Report: `data/reports/load_report.json` (git-ignored, with timings and sizes); `scripts/verify_load.py` checks the database against `chunk_report.json`. The run holds the parse lock, so it never reads files a parse or chunk run is writing.
- Alternatives: per-row upsert by chunk_key (a re-chunked filing leaves old rows behind unless a second pass deletes them, and partial runs mix two chunk sets); one transaction for the whole corpus (one bad filing blocks 49 good ones, and the run holds locks for its whole length); skip by file mtime (not content).
- Why: chunk keys change whenever ordinals shift (D-033), so the set is the unit that is right or wrong. One transaction per document means every document in Postgres is exactly one chunker output. Measured: first load 12.2 s, rerun 2.1 s with 0 inserts, updates or deletes in pg_stat_user_tables.
- Trade-off accepted: a one-line change rewrites the whole filing (about 450 rows, well under a second); validation re-hashes every raw filing (248.3 MiB) on each run; the whole rerun takes 2.1 s.

### D-037: Tenants come from an allowlist and the CLI flag only; the two-tenant layout is open until Phase 3 (2026-12-20, phase 1)
- Chose: `config/tenants.toml` lists allowed slugs and display names, with one synthetic tenant: `firm-a`, "Firm A (synthetic tenant)". `--tenant <slug>` must be in it; otherwise the loader exits 2 before it opens a database connection. The slug never comes from a filing, a chunk file or the manifest. The loader creates the tenant row on first use and renames it if the display name changes.
- Alternatives: a tenant column in the chunk files or manifest (untrusted input would choose the tenant); creating any tenant the flag names (a typo makes a new tenant).
- Why: AGENTS.md says untrusted text must never choose tenant IDs; an allowlist also catches typos.
- Open (Phase 3): whether the second firm gets all 50 filings (the same documents in two tenants, which 0002's per-document uniqueness allows) or a split. Decide with the RLS isolation tests.

### D-038: The loader runs as the database owner until Phase 3 (2026-12-20, phase 1)
- Chose: the loader connects as POSTGRES_USER (the owner), like Alembic. No Row-Level Security policies and no non-owner role yet.
- Alternatives: add RLS now.
- Why: RLS does not apply to a table's owner, so policies would test nothing until the app has its own non-owner role; both belong to Phase 3 (multi-tenant auth). Tenant separation today rests on the composite foreign key (a chunk's tenant must be its document's) and the allowlist.
- Trade-off accepted: until Phase 3, any code with the owner's credentials can read every tenant's rows.

### D-039: JPM's Operational Risk Management pages keep the narrowest-range label (Item 1C) (2026-12-20, phase 1)
- Chose: keep D-030's narrowest-wins rule for JPM Item 1C, with no Item-specific exceptions.
- Alternatives: let Item 7 win for those pages; special-case JPM.
- Why: one general rule, no per-company code. Revisit only if Phase 2 evals show a retrieval miss; then add a secondary label and keep the winner unchanged.
- Trade-off accepted: an Item 7 filter misses JPM's general operational-risk pages until a secondary label exists.

### D-040: The Phase 1 chunk-statistics report is computed from Postgres, deterministic and committed; companies are named by CIK (2026-12-20, phase 1)
- Chose: `warden/ingest/stats.py` (`uv run python -m warden.ingest.stats --tenant firm-a`, task `chunk-stats`) reads chunk metadata from Postgres in one READ ONLY transaction (parameterised SELECTs only; the tenant from the `config/tenants.toml` allowlist). It cross-checks the result against the manifest, `chunk_report.json` and `parse_report.json`, and writes nothing on any mismatch (exit 1). Outputs, both committed: `evals/results/phase1-chunk-stats.json` (sorted keys, no wall-clock timestamps; records the code commit of `warden/`, `config/` and `evals/datasets/corpus/`, the chunker version, the tokenizer sha256 and the `config/chunking.toml` sha256) and `docs/reports/phase1-chunk-statistics.md`, rendered from that JSON and marked as generated. Companies are labelled by ticker, resolved from the CIK through `config/corpus.toml`; the free-text `documents.company` is never used to group or filter. Percentiles use the chunker's rule, `ordered[round(q * (n - 1))]`, so min, median, p95 and max can be compared exactly with `chunk_report.json`. The task is called `chunk-stats` because `stats` already runs `docker stats`. The tokenizer hash sits under `provenance.tokenizer.sha256`: under a key named `tokenizer_sha256`, gitleaks' generic-api-key rule flagged it, and restructuring avoids adding any gitleaks allowlist entry.
- Alternatives: summarise the pipeline's own reports (they describe what the pipeline wrote, not what is in the database); timestamps in the report (every run would differ, and the file would stop being evidence); group by `documents.company` (free text: "Apple Inc." vs "AMAZON COM INC", and it can change between filings); rename the existing `stats` task (breaks a documented daily command).
- Why: Postgres is what Phase 2 will search, so "ingested" means "in Postgres"; a cross-check against the pipeline's reports catches a load that silently differs. A byte-identical rerun makes the committed file a checkable claim: anyone can rerun it and diff. A CIK never changes and is already in trusted config.
- Trade-off accepted: the "last load run" row comes from `data/reports/load_report.json`, which is git-ignored, so it shows the latest local load (usually a skip-only rerun); the first-load timings live in PROGRESS. Table sizes can grow slightly after autovacuum creates the visibility map, which would change those two numbers on a later run.
- Note (2026-12-20, P1.7): this trade-off no longer holds; see D-041. The report now shows the first full load from a committed record, and neither rerun timings nor table sizes are in it. With the first-load record there are 11 cross-checks, not 10.

### D-041: The report's load cost is the recorded first full load; volatile facts go to a git-ignored run log (2026-12-20, phase 1)
- Chose: `evals/results/phase1-load-first-run.json` records the first full load of firm-a (2026-12-20: 50 written, 22,624 chunks, 6,654,077 tokens, wall 12.2 s, peak 85.3 MiB), transcribed from that run's printed summary as recorded in PROGRESS P1.5, with its source and a note that the run's own `load_report.json` was overwritten and its code commit was not recorded. The stats generator validates it with a strict Pydantic model, checks it against the database (tenant, filings, chunks, tokens; written = filings) as an 11th cross-check, and shows it as a dated, sourced row. If the file is missing, the row says "not recorded". The last load run (labelled `full load`, `rerun (nothing written)` or `partial load`) and on-disk table sizes go only to `data/reports/stats_run.json` (git-ignored, with the time) and the console. `.\scripts\tasks.ps1 ingest` (`make ingest`) runs download, parse, chunk, load and chunk-stats for firm-a in order and stops at the first non-zero exit; it adds no logic of its own.
- Alternatives: keep the last run in the report (a 2-3 s skip-only rerun read as the load cost, and the file changes after every load); parse the number out of PROGRESS.md (fragile); hard-code it in the generator (hides the source); re-measure with a new load (a reload of the dev database to produce a number we already have).
- Why: a committed report must say what loading costs and stay byte-identical while the data is unchanged. Measured on 2026-12-20: the chunks table was 58,736,640 bytes in the dev database and 58,834,944 bytes after a fresh load into a throwaway database, with identical data, so table sizes can't be in a deterministic report.
- Trade-off accepted: the first-load row is a transcription, not a file the loader wrote; its code commit is unknown. A future full reload should write the record itself.

### D-042: Phase 1 close: what was decided and what stays open (2026-12-20, phase 1)
- Decided in Phase 1:
  - schema changes go through Alembic only (D-013), with the label rules enforced in the database (D-035);
  - the corpus is the committed manifest of 50 10-Ks with years from reportDate (D-014 to D-016);
  - parsing goes through Docling's HTML backend, chosen by our code, network-blocked, with a pre-clean and a content-addressed cache (D-017 to D-025);
  - chunks are at most 512 BGE-M3 tokens with no overlap; labels come from headings, a text fallback or the filing's own page ranges, else unmapped; never invented (D-026 to D-034, D-039);
  - loading replaces a filing's chunk set in one transaction for an allowlisted tenant (D-036, D-037);
  - the statistics are computed from Postgres, cross-checked, deterministic and committed, with companies named by CIK (D-040, D-041).
- Done-when met: 50 filings ingested and the chunk-statistics report in the repo (`docs/reports/phase1-chunk-statistics.md`, `evals/results/phase1-chunk-stats.json`). A fresh throwaway database loaded from the cached chunks reproduced the committed report byte for byte.
- Open, carried forward:
  - Phase 2: the GIN index on `chunks.tsv` and the HNSW index on `chunks.embedding` (none yet); a (tenant_id, cik, year) index for CIK filters (D-035 note); `VACUUM ANALYZE` after embedding.
  - Phase 2, decided by evals: whether XOM's Financial Section (labelled share 23.2%) or JPM's 1C pages need more labelling (D-030, D-039); a secondary label is the only allowed change.
  - Phase 3: RLS and a non-owner app role (D-038); the two-tenant layout (D-037); the context budget measured with Qwen's own tokenizer.
- Why record it: the phase's choices are spread over 30 entries; this is the index a reviewer reads first.
