# Warden: Progress

Current phase: 1. Ingestion (week 2)
Started: 2026-12-12 (target finish: 2027-03-21)
Last updated: 2026-12-12

| Stage | Phase | Weeks | Status | Key result |
| --- | --- | --- | --- | --- |
| A. Foundation | 0. Setup | 12–13 Dec | Done | Full smoke 23/23 PASS: reader 0.157 s, planner 1.156 s, VRAM 6218/8151 MiB, Qwen 100% on GPU |
| A. Foundation | 1. Ingestion | 2 | Not started | |
| A. Foundation | 2. Retrieval (Gate 1) | 3-4 | Not started | |
| B. Core system | 3. Answers and multi-tenant auth | 5-6 | Not started | |
| B. Core system | 4. Baseline agent and suites (Gate 2) | 7-8 | Not started | |
| C. Defence | 5. Security layers | 9-10 | Not started | |
| C. Defence | 6. Reliability harness | 11 | Not started | |
| C. Defence | 7. MCP tool server | 12 | Not started | |
| D. Prove and ship | 8. GPU study | 13 | Not started | |
| D. Prove and ship | 9. Full eval, CI/CD, monitoring (Gate 3) | 14 | Not started | |
| D. Prove and ship | 10. Showcase | 15 | Not started | |

## Current phase checklist (Phase 0: done 2026-12-12)
- [x] Repo created, folder structure from the plan
- [x] Docker Compose: Postgres + pgvector, Langfuse, LiteLLM, Prometheus, Grafana
- [x] LiteLLM routes to Ollama (Qwen 8B) and OpenRouter, with a fallback model
- [x] CI skeleton and pre-commit checks (CI not yet run on GitHub: first push pending)
- [x] Done when: one command starts everything; a call to each model shows in Langfuse with tokens, latency, VRAM
      (evals/results/phase0-smoke-20261211T183258Z.json)

## Latest numbers
Phase 0 smoke (2026-12-11, qwen3:8b Q4_K_M ctx 8192; nvidia/nemotron-3-ultra-550b-a55b:free; prompt phase0-smoke-v1; commit: uncommitted):
reader 23/2 tokens, 0.157 s, VRAM 6218/8151 MiB (model 5908 MiB, 100% GPU); planner 23/17 tokens (14 reasoning), 1.156 s; 1 OpenRouter request.

## Blockers and questions
- Docker Desktop stale port forwards after sleep (D-005): handled by doctor + recovery ladder.

## Posts published
-
