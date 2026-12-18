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
