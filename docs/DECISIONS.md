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
- Chose: `doctor` probes each service inside the Compose network first, then from Windows, and names the port owner (STALE PORT FORWARD vs PORT TAKEN); `up` runs it; every integration test checks inside-first.
- Alternatives: rely on container healthchecks; restart Docker whenever something fails.
- Why: after sleep, Docker Desktop's Windows listener (com.docker.backend) can accept then drop connections while containers are healthy. Doctor caught it on its first run, and recovery step 1 (down, then up) fixed it.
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
- Chose: Prometheus scrapes itself, the GPU exporter and Grafana only.
- Alternatives: give Prometheus the master key; disable /metrics auth.
- Why: both weaken a defence for a Phase 0 nice-to-have.
- Trade-off accepted: no gateway request/latency graphs until Phase 9 (with the Warden API's /metrics and a scoped key).

### D-011: Traces are best-effort observability, not an audit log (2026-12-12, phase 0)
- Chose: Langfuse via LiteLLM's async OTel batch exporter; LiteLLM does not depend on Langfuse being up.
- Alternatives: block model calls until a trace is persisted.
- Why: a tracing outage must not stop the agent; spans can be dropped if Langfuse is down.
- Trade-off accepted: Langfuse can't prove an action happened. The tamper-evident action log needed for security claims is a separate component (Phase 5/6), written synchronously and failing closed.
