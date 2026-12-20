# Warden: Architecture

Version 1.0 · 2026-12-11
The structural view: system context, containers, components, trust boundaries, module rules and deployment. Runtime behaviour is in `system-design.md`. Diagrams use Mermaid (renders on GitHub).

## 1. System context
```mermaid
flowchart LR
    U[Analyst / Lead / Admin] -->|browser| W[Warden]
    M[MCP client<br/>Claude Desktop, agents] -->|MCP| W
    W -->|plan request only| OR[OpenRouter<br/>free planner]
    W -->|filings download| SEC[SEC EDGAR]
    W -->|one pinned tokenizer file| HF[Hugging Face Hub]
    W -->|approval prompts| TG[Telegram]
    W -->|traces, metrics| OBS[Langfuse / Grafana]
```
Only the user's request leaves the machine (to OpenRouter). Document text stays local.

## 2. Containers (Docker Compose + host)
```mermaid
flowchart TB
    subgraph Host[Laptop host]
        OL[Ollama<br/>Qwen 8B]
        GPU[(RTX 5060 8 GB)]
    end
    subgraph DC[Docker Compose]
        WEB[web<br/>Next.js]
        API[api<br/>FastAPI + LangGraph + MCP]
        WRK[worker<br/>ingestion]
        LLM[litellm<br/>gateway]
        PG[(postgres<br/>pgvector + RLS)]
        LF[langfuse<br/>+ clickhouse, redis, minio]
        PR[prometheus]
        GR[grafana]
        GX[gpu-exporter]
    end
    WEB --> API
    API --> PG
    WRK --> PG
    API --> LLM
    LLM -->|reader| OL
    LLM -->|planner| OR[(OpenRouter)]
    OL --- GPU
    API --> LF
    PR --> API
    PR --> GX
    GR --> PR
```

## 3. Components inside the API
```mermaid
flowchart LR
    subgraph Trusted[Trusted control plane]
        AUTH[auth]
        PLAN[planner client]
        EXE[executor]
        POL[policy engine]
        APR[approvals]
    end
    subgraph Untrusted[Untrusted data plane]
        TOOLS[tools]
        RAG[retrieval + rag]
        GRD[guard]
        RDR[quarantined reader]
    end
    AUTH --> PLAN --> EXE
    EXE --> POL --> TOOLS
    POL --> APR
    TOOLS --> RAG
    TOOLS -->|raw text| GRD --> RDR
    RDR -->|labelled values| EXE
    HAR[harness: timeouts, retries, checkpoints, budgets] -.wraps.- EXE
```

## 4. Trust boundaries
| Boundary | What crosses it | Rule |
| --- | --- | --- |
| User → API | Request, JWT | Authenticated; request is trusted for intent, not for permissions |
| API → Planner | User request only | No document text, no tool output, ever |
| Tools → Reader | Untrusted text | Reader has no tools; output must match a schema |
| Reader → Executor | Labelled values | Labels say `untrusted:<source>`; can fill argument slots only |
| Executor → Tools | Tool calls | Every call passes the policy engine |
| API → Postgres | Queries | RLS with session user and tenant; app role is not table owner (Phase 3; until then ingestion runs as the owner, D-038) |
| MCP client → API | Tool calls | Same auth and policy as the UI; tool descriptions fixed server-side |
| SEC EDGAR → ingest worker | Filing bytes (untrusted) | Downloaded only from allowlisted hosts by URLs built from structured fields; verified by sha256 against the committed manifest; parsed as data in a network-blocked child process, by a parser our code chooses; chunked offline (network blocked for the whole run) by fixed, versioned rules; filing text shapes chunk boundaries and section labels only through those rules and never picks a URL, path, parser, rule or step (D-015, D-019, D-024, D-028, D-030) |
| Hugging Face Hub → ingest worker | `tokenizer.json` of BAAI/bge-m3 (untrusted bytes) | Fetched once, only by `chunk`, from a URL built from `config/tokenizer.toml` (repo, pinned commit, file name); https only, one redirect, only to huggingface.co or *.hf.co; size and sha256 checked before writing and sha256 again on every load; a mismatch stops the run (D-026) |
| Chunk files → Postgres (loader) | JSONL chunks, sidecars, the manifest (our own files, treated as untrusted) | The tenant comes only from `--tenant`, checked against `config/tenants.toml` before any connection; never from file content. Each filing is validated before any write: raw sha256 equals the manifest, every line passes a strict Pydantic model (no extra fields, no type coercion, token_count 1-512, labels consistent, chunk_key recomputed), filing fields equal the manifest; a JSONL outside the manifest is rejected. Values reach Postgres only as COPY rows or bind parameters. One transaction per filing; any error rolls it back and the run exits non-zero. Migration 0002's CHECK constraints repeat the label rules in the database. Runs as the owner role until Phase 3 (D-035 to D-038) |
| Postgres → stats generator | Chunk metadata (labels, flags, token counts, pages; never chunk text) | Read-only: one READ ONLY transaction, parameterised SELECTs only; tenant from the `config/tenants.toml` allowlist, checked before connecting; companies named by CIK from `config/corpus.toml`, never by the free-text `documents.company`; any disagreement with the manifest or the pipeline's reports writes nothing (D-040, D-041) |

## 5. Data-flow labels
Every value carries `{source, trust, tenant}`.
- `trust = trusted` only for values from the user's request or the system.
- `trust = untrusted` for anything from documents, tools or MCP inputs.
- Policy rules: an untrusted value can never be a tool name, a step, an email recipient, a URL to call, or a tenant/team ID. It can be content (a summary, a cell value) after the plan allows that slot.

## 6. Module dependency rules
```
api → agents → security → tools → retrieval → (db)
                 ↑
harness (wraps agents and tools)
auth → db         mcp_server → api services (never direct to tools)
```
- `security/` never imports `agents/` (no cycles).
- `tools/` never call an LLM.
- Only `agents/warden/reader.py` sends untrusted text to a model.
- Only the LiteLLM client talks to models; no direct provider SDKs.
- Baseline agents live in `agents/baseline/` and share `tools/` and `retrieval/` so comparisons are fair.

## 7. Deployment view
| Service | Image / source | Port | Notes |
| --- | --- | --- | --- |
| postgres | pgvector/pgvector:pg16 | 5432 | Named volume, init SQL enables `vector` |
| litellm | LiteLLM proxy | 4000 | `config/litellm.yaml` with reader, planner, fallbacks |
| api | local build | 8000 | FastAPI, LangGraph, MCP, `/metrics` |
| worker | local build | — | Ingestion jobs |
| web | local build | 3000 | Next.js |
| langfuse (+deps) | official compose | 3001 | Separate Postgres/ClickHouse/Redis/MinIO |
| prometheus | official | 9090 | Scrapes api, gpu-exporter |
| grafana | official | 3002 | Provisioned dashboards |
| ollama | host install | 11434 | Reached at `host.docker.internal` |

## 8. Architecture decisions (index)
Recorded in `docs/DECISIONS.md` (D-001 to D-042 so far). Foundational: D-001 planner/reader split, D-002 production scope, D-003 extra scope, D-004 Postgres for everything. Ingestion: D-014 to D-025 (download, parse), D-026 to D-034 (chunking), D-035 to D-039 (loading into Postgres), D-040 and D-041 (chunk statistics), D-042 (Phase 1 close). Add one per significant choice (ADR style: context, decision, alternatives, consequences).

## 9. Quality attributes → tactics
| Attribute | Tactics |
| --- | --- |
| Security | Separation of control and data, labels, policy in code, RLS, fail closed, approvals |
| Reliability | Timeouts, retries, validation, checkpoints, fallbacks, budgets |
| Observability | Traces per run, metrics per rule, dashboards, alerts |
| Testability | Same tools for all agents, fixed suites, seeded runs, versioned results |
| Performance | Hybrid retrieval with prefilters, GPU batching, one model loaded |
| Portability | Docker Compose, host Ollama, Windows-safe scripts |
