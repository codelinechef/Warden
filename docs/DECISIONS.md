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
- Trade-off accepted: Langfuse can't prove an action happened. The audit log that security claims rely on is the Phase 3 `audit_log` table (P3.6), which Warden writes in the same database transaction as the action it records.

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
