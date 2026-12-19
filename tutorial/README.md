# Warden tutorials

One tutorial per completed task, numbered in build order.

1. [01 · Phase 0 · Repo skeleton and Python tooling](01-phase0-repo-skeleton.md): uv project, folder layout, ruff + pytest, task runner, smoke test.
2. [02 · Phase 0 · Postgres 16 + pgvector in Docker Compose](02-phase0-postgres-pgvector.md): pinned pgvector image, named volume, healthcheck, init script, integration test.
3. [03 · Phase 0 · LiteLLM gateway: routing, fallbacks and a fail-closed reader](03-phase0-litellm-routing.md): reader on local Qwen, planner on OpenRouter with fallback, rpm limits, least-privilege env.
4. [04 · Phase 0 · Self-hosted Langfuse v4 and LiteLLM tracing](04-phase0-langfuse-tracing.md): six-service Langfuse stack, headless init, ClickHouse memory caps, langfuse_otel callback, async ingestion test.
5. [05 · Phase 0 · Prometheus, Grafana, the GPU exporter and `doctor`](05-phase0-prometheus-grafana-gpu.md): GPU metrics via nvidia_gpu_exporter, Prometheus pull model, provisioned Grafana, stale port-forward diagnosis.
6. [06 · Phase 0 · One-command start and the Phase 0 smoke test](06-phase0-one-command-smoke-test.md): Ollama check + doctor in `up`, smoke run with VRAM on Langfuse traces via OTLP, results file with provenance, no-retry OpenRouter call.
7. [07 · Phase 0 · CI skeleton and pre-commit checks](07-phase0-ci-precommit.md): .gitattributes line endings, pre-commit with ruff + gitleaks frozen to SHAs, least-privilege GitHub Actions workflow pinned by SHA, ci-local.
8. [08 · Phase 0 · Which model actually answered?](08-phase0-trace-model-identity.md): LiteLLM plugin records alias, resolved model, provider, fallback flag (and reader VRAM) on every Langfuse trace, with filterable tags.
9. [09 · Phase 1 · Core schema and Alembic migrations](09-phase1-schema-migrations.md): tenants, documents and chunks in explicit-SQL migrations, composite tenant foreign key, generated tsvector, nullable vector(1024), throwaway-database migration test.
10. [10 · Phase 1 · A polite, reproducible EDGAR downloader](10-phase1-edgar-downloader.md): 50 10-K filings (10 companies × 2021–2025) over an https allowlist, declared User-Agent, 5 req/s token bucket, backoff with jitter and Retry-After, sha256 manifest as the corpus lockfile.
11. [11 · Phase 1 · Parsing 10-K filings with Docling, safely](11-phase1-docling-parsing.md): HTML backend forced by code, network blocked in a child process per file, pre-clean that drops ix:header and promotes Item headings, content-addressed cache, real time limit with wall and CPU time.
12. [12 · Phase 1 · Section-aware chunking that never invents a label](12-phase1-chunking.md): BGE-M3 tokenizer pinned by commit and sha256, measured footer removal, 512-token chunks with tables kept whole, labels from headings, a text fallback or the filing's own page ranges (else unmapped), deterministic chunk keys and an offline cached run.
13. [13 · Phase 1 · Loading chunks into Postgres: replace the set, fail closed](13-phase1-store-chunks.md): migration 0002 with the label rules as CHECK constraints, a strict Pydantic line model for our own (untrusted) files, a tenant allowlist, one transaction per filing that replaces its chunk set, a skip rule that makes reruns write nothing.
