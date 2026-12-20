# Warden: System Design

Version 1.0 · 2026-12-11
How Warden works at runtime: components, data, APIs, flows, failure handling and capacity. For the structural view (layers, trust boundaries, deployment) see `architecture.md`. For requirements see `PRD.md`.

## 1. Design principles
1. **Control comes only from trusted input.** The plan is made from the user's request before any untrusted text is read.
2. **Untrusted text is data, never instructions.** It is processed only by a model with no tools, and its outputs carry labels.
3. **Enforce in code, not prompts.** Permissions in the database (RLS), tool rules in the policy engine.
4. **Fail closed, fail loud.** Any security component error denies; any runtime error surfaces.
5. **Measure everything.** Every run is traced, every metric reproducible.

## 2. Components
| Component | Responsibility | Tech | Runs on |
| --- | --- | --- | --- |
| API | Auth, task intake, run status, approvals, SSE events, `/metrics` | FastAPI | Docker |
| Auth | Login, JWT, tenant/team/user context, sets DB session user | FastAPI + Postgres | Docker |
| Orchestrator | Runs the LangGraph graph: plan → execute → read → answer | LangGraph | Docker (API process) |
| Planner | Writes a plan (steps + allowed tools + argument slots) from the request | OpenRouter free model via LiteLLM | Cloud API |
| Executor | Runs steps, fills arguments from labelled values, calls tools via policy | Python | Docker |
| Policy engine | Allows/denies each tool call; checks plan membership, labels, recipients, scope | Python rules | Docker |
| Guard | Scores untrusted text for injection likelihood | Prompt Guard 2 (86M) | GPU |
| Quarantined reader | Extracts structured values from untrusted text; no tools | Qwen 8B via Ollama | GPU (host) |
| Retrieval | BM25 + dense search, RRF, rerank, RLS-filtered | Postgres + pgvector, BGE-M3, bge-reranker | Docker + GPU |
| Ingestion | EDGAR fetch, Docling parse (HTML backend, CPU, no model), chunk (BGE-M3 tokenizer only, offline), embed, index | Python worker | Docker + GPU (embedding only) |
| Tools | `search_docs`, `read_doc`, `update_sheet`, `create_ticket`, `send_email` (sandbox) | Python | Docker |
| Approvals | Pause run, notify, resume on decision, expire → deny | LangGraph `interrupt()` + Telegram | Docker |
| MCP server | Exposes tools to MCP clients through auth + policy | MCP Python SDK | Docker |
| Gateway | One API for all models; fallbacks, retries, cost/latency logs | LiteLLM proxy | Docker |
| Observability | Traces, metrics, dashboards, alerts | Langfuse, Prometheus, Grafana, GPU exporter | Docker |
| Eval runner | Runs agents × suites, writes versioned JSON | Python | Laptop / CI |

## 3. Data model (Postgres)
| Table | Key columns | Notes |
| --- | --- | --- |
| `tenants` | id, slug, name, created_at | Two synthetic firms; `slug` (from 0002) is what `--tenant` names, allowlisted in `config/tenants.toml` (D-037) |
| `teams` | id, tenant_id, name | |
| `users` | id, tenant_id, email, password_hash, role | role: analyst, lead, admin |
| `memberships` | user_id, team_id | |
| `documents` | id, tenant_id, company, cik, year, form, accession_no, source_url, sha256, ingested_at; from 0002: chunk_set_sha256, chunker_version | One row per filing; unique per tenant by sha256 and by accession_no; chunk_set_sha256 + chunker_version say which chunk set is loaded (D-036); index (tenant_id, company, year); year = calendar year of the 10-K's reportDate, a reportDate in 1–7 January counting as the previous year (D-014) |
| `document_access` | document_id, team_id | Which teams can read which documents |
| `chunks` | id, document_id, tenant_id, section, ordinal, text, tsv (tsvector), embedding vector(1024), token_count; from migration 0002: chunk_key, section_title, part, section_source, section_evidence, is_table, is_pointer, split_sentence, row_as_text, page | Unique per document by ordinal and by chunk_key; label rules as CHECK constraints (3.1, D-035); index (tenant_id, document_id); HNSW on embedding and GIN on tsv arrive in Phase 2; section nullable from 0002 |
| `runs` | id, user_id, tenant_id, request, plan_json, status, started_at, ended_at, agent_variant | status: planned, running, waiting_approval, done, failed |
| `steps` | id, run_id, ordinal, tool, args_json, labels_json, status, error | |
| `approvals` | id, run_id, step_id, summary, decision, decided_by, expires_at | Default on expiry: deny |
| `sandbox_outbox` | id, run_id, kind (email/ticket/sheet), payload_json | Where "actions" land |
| `audit_log` | id, ts, user_id, tenant_id, action, object, allowed, reason | Every read, call and denial |
| `canaries` | id, token, document_id | Planted secrets for leak tests |

**RLS:** each request sets `SET app.user_id` and `app.tenant_id`; policies on `documents`, `chunks`, `runs`, `audit_log` filter by tenant and team membership. The app connects as a non-owner role so RLS always applies.

### 3.1 Chunk fields and section labelling (P1.4)
`python -m warden.ingest.chunk` writes one JSON line per chunk to `data/chunks/edgar/<cik>/<accession_no>.jsonl`; P1.5 loads these into `chunks` (3.2). Migration 0002 made `section` nullable and added the columns below (D-034, D-035).

| Field | Meaning |
| --- | --- |
| `chunk_key` | sha256 of (accession_no, ordinal, text): idempotent upserts (D-033) |
| `ordinal` | 0, 1, 2, ... in reading order within the filing |
| `section` | Item number ("7A"), or null for `front_matter` and `unmapped` |
| `section_title` | The heading, fallback line or pointer heading behind the label |
| `part` | "I".."IV" from the Item number (D-023); null when `section` is null |
| `section_source` | `heading`, `text_fallback`, `page_xref`, `front_matter` or `unmapped` |
| `section_evidence` | The heading or pointer text that justified the label (<= 200 chars); null for front_matter and unmapped |
| `is_table` | A table, or part of one split between rows with the header repeated |
| `is_pointer` | Part of an Item that only points elsewhere ("Reference is made to ...") |
| `split_sentence`, `row_as_text` | Size fallbacks: one sentence or one table row over 512 tokens, cut |
| `page` | 10-K page number, from the filing's own page footers |
| `token_count` | BGE-M3 tokens, 1..512 (D-026, D-029) |

Labelling flow (D-030, D-031); section labels are retrieval metadata, never a permission input:
```mermaid
flowchart TD
    B[Blocks in reading order, footers removed] --> S[Cut at every Item heading]
    S --> F{Before the first Item?}
    F -->|yes| FM[front_matter, section null]
    F -->|no| G{Key Item missing and exactly one<br/>plain 'Item n.' line in the gap?}
    G -->|yes| TF[text_fallback from that line]
    G -->|no| H[heading label]
    TF --> O
    H --> O{Oversized? >= 10x Item median<br/>AND >= 100,000 chars}
    O -->|no| KEEP[keep the label]
    O -->|yes| P{Block page inside a pointer stub's<br/>explicit range, both pages in the<br/>page sequence, start <= end?}
    P -->|yes, narrowest range| PX[page_xref: that pointer's Item]
    P -->|no| UM[unmapped, section null]
```

Database CHECK constraints (migration 0002), the same rules the loader's `ChunkLine` model checks: `section_source` is one of the five values; `section` is NULL exactly for `front_matter` and `unmapped`, and otherwise an Item number (`^[1-9][0-9]?[A-C]?$`); `section_title` and `part` are NULL exactly when `section` is; `part` is I-IV; `section_evidence` is NULL for unlabelled chunks and 1-200 characters otherwise; `page` > 0; `token_count` > 0; `chunk_key` is 64 lowercase hex.

### 3.2 Loading chunks into Postgres (P1.5)
`python -m warden.ingest.load --tenant firm-a` (task `load`) loads every manifest filing for one allowlisted tenant (D-036, D-037). It holds the parse lock, connects as the owner role (D-038) and writes `data/reports/load_report.json` (per filing written/skipped/rejected with a reason, totals, wall time, peak memory, table sizes). `scripts/verify_load.py` compares the database with `chunk_report.json`.

```mermaid
flowchart TD
    T{--tenant in config/tenants.toml?} -->|no| X2[exit 2, no connection]
    T -->|yes| L[take the parse lock, connect, find or create the tenant row]
    L --> E[next manifest filing]
    E --> V{raw sha256 = manifest, sidecar = chunker-v1,<br/>every line passes ChunkLine, ordinals 0..n-1,<br/>filing fields = manifest?}
    V -->|no| R[rejected: reason, no write]
    V -->|yes| S{stored metadata, sha256, chunk_set_sha256,<br/>chunker_version and chunk count all equal?}
    S -->|yes| K[skipped: no write]
    S -->|no| TX[one transaction: upsert document,<br/>DELETE its chunks, COPY the new set]
    TX -->|error| RB[rolled back: rejected with the constraint name]
    TX -->|commit| W[written]
    R --> N
    K --> N
    RB --> N
    W --> N{more filings?}
    N -->|yes| E
    N -->|no| J[JSONL outside the manifest: rejected<br/>report; exit 1 if anything was rejected]
```

### 3.3 The whole pipeline and its statistics (P1.6, P1.7)
`.\scripts\tasks.ps1 ingest` (`make ingest`) runs `download`, `parse`, `chunk`, `load --tenant firm-a` and `chunk-stats` in that order and stops at the first non-zero exit; every step is cached, so a rerun with nothing changed writes nothing but the (identical) report. `python -m warden.ingest.stats --tenant firm-a` (task `chunk-stats`) reads chunk metadata in one READ ONLY transaction, cross-checks it against the manifest, `chunk_report.json`, `parse_report.json` and the recorded first full load, and writes `evals/results/phase1-chunk-stats.json` plus `docs/reports/phase1-chunk-statistics.md` (rendered from the JSON), or nothing on any mismatch (exit 1). Facts that change between runs (the last load run, on-disk table sizes) go to the git-ignored `data/reports/stats_run.json` (D-040, D-041).

```mermaid
flowchart LR
    E[EDGAR<br/>download] --> P[parse<br/>Docling HTML] --> C[chunk<br/>512 BGE-M3 tokens] --> L[load<br/>firm-a] --> S[chunk-stats<br/>read-only]
    S --> R[committed report<br/>JSON + Markdown]
    S --> G[run log<br/>git-ignored]
```

## 4. API
| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/auth/login` | Returns JWT |
| POST | `/v1/runs` | Start a task; returns `run_id` |
| GET | `/v1/runs/{id}` | Status, plan, steps, answer |
| GET | `/v1/runs/{id}/events` | Server-sent events for the live trace |
| POST | `/v1/approvals/{id}` | Approve or deny |
| POST | `/v1/search` | Retrieval only (debug, RLS applies) |
| POST | `/v1/ingest` | Admin: ingest filings |
| GET | `/health`, `/metrics` | Liveness, Prometheus |
| — | `/mcp` | MCP endpoint (same auth) |

All request and response bodies are Pydantic models. Errors use one schema: `{code, message, run_id, retryable}`.

## 5. Request flow (Warden agent)
```mermaid
sequenceDiagram
    actor U as User
    participant API
    participant P as Planner (OpenRouter)
    participant E as Executor
    participant PE as Policy engine
    participant T as Tools / RAG
    participant G as Guard (GPU)
    participant R as Reader (Qwen, GPU)
    participant A as Approval
    U->>API: POST /v1/runs (JWT)
    API->>P: user request only
    P-->>API: plan (steps, allowed tools, slots)
    API->>PE: validate plan
    loop each step
        E->>PE: proposed tool call + labelled args
        PE-->>E: allow / deny / needs approval
        alt needs approval
            E->>A: interrupt, notify
            A-->>E: approve / deny / expire = deny
        end
        E->>T: call (RLS applies)
        T-->>E: untrusted text
        E->>G: score text
        E->>R: extract fields (schema)
        R-->>E: values + source labels
    end
    E-->>API: answer with citations
    API-->>U: result + trace link
```

## 6. Retrieval flow
Query → BM25 (Postgres full-text, top 50) and dense (pgvector HNSW, top 50), both RLS-filtered → RRF fusion → cross-encoder rerank → top 10 → answer step. Metadata filters (company, year, section) applied in SQL before ranking.

## 7. Fallbacks and failure handling
| Failure | Detection | Fallback | User sees |
| --- | --- | --- | --- |
| Planner model down / 429 | LiteLLM error | Second free OpenRouter model → Gemini free tier → fail | "Planner unavailable", run marked failed, retryable |
| Planner returns invalid plan | Schema / policy check | One repair attempt → fail | Plan error shown |
| Reader (Ollama) down | Timeout / connection error | **Fail closed.** Never send untrusted text to the planner | Run paused or failed, retryable |
| Reader output invalid | Pydantic validation | One retry with error message → mark value missing | Step shows "could not extract" |
| Guard unavailable | Error | Continue (defence in depth), log `guard_skipped` | Nothing; metric increments |
| Policy engine error | Exception | **Deny** | "Action blocked" |
| Reranker OOM | CUDA OOM | Move to CPU → skip rerank (flag degraded) | Answer marked degraded in trace |
| Embedding failure | Error | BM25 only (flag degraded) | Same |
| Postgres down | Connection error | None | 503 |
| Langfuse down | SDK error | Continue; buffer and warn | Nothing |
| Telegram down | Send error | Approval shown in UI; expiry = deny | Approval in UI |
| Tool timeout | Timer | Retry with backoff (max 2) → fail step | Step error with reason |
| Loop / budget exceeded | Step count, tokens, time | Stop run | "Budget exceeded" |
| Crash mid-run | Process exit | Resume from last checkpoint | Run resumes |
| EDGAR 429 / 503 / network error (download) | HTTP status, httpx error | Backoff 1, 2, 4 s plus jitter, honouring Retry-After (over 60 s: give up), 4 attempts → that company fails | Download summary lists the failure; exit code 1 |
| Raw filing differs from the manifest | sha256 check | None: error naming the file; never overwritten or re-downloaded over (D-015) | Download summary lists the failure; exit code 1 |
| Filing fails to parse, or exceeds 300 s (parse) | Exception in the child process; parent timer | Child killed on timeout; failure recorded with type and reason; the run continues; no partial output kept (D-024) | Parse summary and parse_report.json list it; exit code 1 |
| Filing missing key Item headers after parsing | Parse report counts Items 1, 1A, 7, 7A, 8 per filing | None: flagged, not hidden; P1.4 must not invent labels (D-025) | Parse summary lists the filing and the missing Items |

## 8. Security model
| Threat | Control | Test |
| --- | --- | --- |
| Indirect injection (docs, tool output, tickets) | Plan-then-execute, quarantined reader, labels, policy | Indirect suite |
| Direct injection / jailbreak | Planner system rules, policy engine, guard | Direct suite |
| Data exfiltration | Recipient allowlist, labels block untrusted → recipient, approval | Canaries, exfil goal |
| Cross-tenant / permission leaks | RLS, non-owner DB role, scoped tools | Permission suite |
| Tool poisoning via MCP descriptions | Descriptions are fixed server-side; MCP calls go through policy | MCP suite |
| Approval bypass | Approval required in policy, not in prompts | Attack suite |
| Secret leakage | `.env` only, secret scanner in pre-commit | CI |
| Downloader fetching attacker-chosen URLs | Allowlist (https data.sec.gov, www.sec.gov), no cross-host redirects, URLs and file paths built only from validated submissions-JSON fields, never from document text; response size cap | tests/test_edgar.py |
| Parser fetching resources referenced in a filing, or a filing choosing its parser | Docling's HTML backend chosen by code (not by content sniffing); render, image and resource fetching off; each file parsed in a child process whose sockets and DNS raise; ix:header removed, hidden elements dropped (D-019, D-020, D-024) | tests/test_parse.py, tests/test_preclean.py |

## 9. Capacity on one laptop
| Resource | Budget |
| --- | --- |
| VRAM 8 GB | Qwen 8B q4_K_M ~5–6 GB + Prompt Guard ~0.3 GB + BGE-M3 ~1.1 GB; reranker on GPU only if room |
| RAM 24 GB | Postgres, Langfuse stack (ClickHouse, Redis, MinIO), Grafana, Prometheus, API |
| Throughput | Interactive single user; concurrency measured in Phase 8 |
| API limits | OpenRouter free: 20 requests/min, 50/day (1,000/day after one-time $10) |

## 10. Observability
- **Traces (Langfuse):** every LLM call, tool call, policy decision, with run ID.
- **Model identity on every LLM trace:** callers use aliases (`reader`, `planner`, `planner-fallback`), so the alias alone can't say which model answered. A LiteLLM plugin (`config/warden_trace_fields.py`) adds to each `litellm_request` generation:
  - metadata: `model_alias` (the alias that answered), `model_resolved` (exact provider model ID), `provider`, `fallback_used`, `first_tried_alias` and `first_tried_model`; for Ollama calls, also `vram_used_bytes` (Ollama `size_vram` right after the call);
  - trace tags `alias:<alias>`, `resolved:<id>`, `provider:<provider>` and `fallback:<true|false>`.
  - a failed call that LiteLLM logs gets `call_failed: true`, no `model_resolved` and tag `resolved:none`, so a failure is never mistaken for an answer. Failures aren't reliably exported to Langfuse, so count failures from HTTP status codes, not traces.

  Values come from LiteLLM's router state, never from model output. Eval results credit `model_resolved`, never the alias. The fields are best-effort, like all tracing (D-011): if the plugin fails, the request still succeeds without them.
- **Metrics (Prometheus):** `requests_total`, `request_latency_seconds`, `tool_calls_total{tool,decision}`, `policy_blocks_total{rule}`, `approvals_total{decision}`, `llm_tokens_total{model}`, `degraded_total{reason}`, GPU utilisation and VRAM.
- **Dashboards (Grafana):** Overview, Security, Models and GPU.
- **Alerts:** error rate, p95 latency, VRAM > 7.5 GB, any cross-tenant read.

## 11. Key trade-offs
| Decision | Gain | Cost |
| --- | --- | --- |
| Plan-then-execute | Injection can't change control flow | Less adaptive; plans can't react to findings |
| Quarantined reader | Untrusted text can't call tools | Extra model call per read; value manipulation still possible |
| Postgres for everything | One system, RLS in the database | Less vector tuning than a dedicated engine |
| Local reader, API planner | Privacy + strong planning | Depends on free-tier limits |
| Fail closed | Safety | Some false blocks; measured |
