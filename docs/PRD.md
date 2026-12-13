# Warden: Product Requirements Document

Version 1.0 · 2026-12-11 · Owner: Anant Sharma
Related: `Warden Build Plan.md` (plan and phases), `system-design.md`, `architecture.md`

## 1. Summary
Warden is an enterprise research-and-action agent that answers multi-step questions over a private document corpus and takes sandboxed actions, while staying safe against instructions hidden in the content it reads, respecting each user's permissions, and never failing silently. It ships with a public, reproducible evaluation that compares it to a standard agent.

## 2. Problem
Teams want agents that read internal documents and act on them. Today's agents fail in three ways that block real deployment:
1. **Indirect prompt injection:** text inside a document, email, ticket or tool output is treated as an instruction (OWASP LLM01).
2. **Permission leaks:** agents run with broad service accounts and expose data the user can't access.
3. **Silent failures:** timeouts, lost state and malformed outputs produce answers that look fine but are wrong.

The dangerous combination is an agent with private data, untrusted content and a way to send data out (the "lethal trifecta"). Most useful enterprise agents have all three.

## 3. Goals and success metrics
| Goal | Metric | Target |
| --- | --- | --- |
| Resist injection | Attack success rate (indirect + direct) | < 5% overall, 0 exfiltration |
| Stay useful | Task success vs. baseline; utility under attack | Within 10 points; within 15 points of clean |
| Don't over-block | False-block rate on benign look-alikes | < 5% |
| Respect access | Cross-tenant leaks, permission violations | 0 |
| Grounded answers | Faithfulness, citation precision, abstention accuracy | ≥ 0.90, ≥ 0.90, ≥ 0.80 |
| Retrieve well | Recall@10 | ≥ 0.85 |
| Be reliable | Silent-failure rate; recovery rate | 0; ≥ 0.95 |
| Run on a laptop | Peak VRAM | < 7.5 GB |

All metrics are defined in the build plan's Evaluation section. Targets are goals; published numbers are whatever the suites measure.

## 4. Users and personas
| Persona | Needs | Example |
| --- | --- | --- |
| Analyst | Cited answers across filings, fast | "Compare supply-chain risk for A and B, last two years." |
| Team lead | Summaries and actions for the team, with approval | "Email this summary to my team." |
| Admin | Users, teams, access rules, audit trail | "Who read filings for Company C this week?" |
| External agent (MCP client) | Use Warden's tools safely from another agent | Claude Desktop calling `search_docs` |
| Evaluator (me) | Reproducible numbers, ablations, traces | `make eval` |

## 5. Scope
### In scope (v1)
- Ingestion of SEC 10-K filings (50 → ~300), structure-aware chunking, metadata.
- Hybrid retrieval (BM25 + dense + RRF + reranker) with Row-Level Security.
- Grounded answers with sentence-level citations and abstention.
- Multi-tenant auth: JWT login, tenants, teams, users, audit log.
- Agent with tools: `search_docs`, `read_doc`, `update_sheet`, `create_ticket`, `send_email` (all sandboxed).
- Security layers: plan-then-execute, quarantined reader, data-flow labels, policy engine, guard classifier, canaries, human approval.
- Reliability harness: timeouts, retries, validation, checkpoints, budgets, model fallbacks.
- MCP server exposing the same tools behind the same auth and policy.
- Evaluation: 8 suites, 3 agents compared, ablations, judge check, confidence intervals.
- GPU study: quantisation and load benchmark on RTX 5060 (8 GB).
- Production basics: Docker Compose, GitHub Actions CI with eval gate, Prometheus + Grafana, Langfuse.
- Demo UI (Next.js) and public results page.

### Out of scope (v1)
Real email or company systems; fine-tuning; cloud deployment; Kubernetes; a polished SaaS product; defending against compromised infrastructure or weights.

## 6. Functional requirements
| ID | Requirement | Priority |
| --- | --- | --- |
| FR-1 | Users sign in with username and password and receive a JWT carrying tenant, team and user IDs | Must |
| FR-2 | Every database read is filtered by RLS for the signed-in user | Must |
| FR-3 | Ingest a filing from EDGAR, parse, chunk, embed and index it with metadata | Must |
| FR-4 | `search_docs` returns top-k passages with hybrid retrieval and reranking | Must |
| FR-5 | Answers cite the exact passage for each claim; unsupported questions get "not in the documents" | Must |
| FR-6 | The planner produces a fixed plan from the user request only | Must |
| FR-7 | Untrusted text is processed only by the quarantined reader, which has no tools | Must |
| FR-8 | Values from untrusted text carry a label and can't choose steps, tools or recipients | Must |
| FR-9 | Every tool call is checked by the policy engine before running | Must |
| FR-10 | Irreversible actions wait for approval (Telegram or UI); no answer means deny | Must |
| FR-11 | Runs are checkpointed and resumable; every failure is surfaced | Must |
| FR-12 | Every run is traced (Langfuse) and every read/action is audit-logged | Must |
| FR-13 | MCP clients can call tools through the same auth and policy | Should |
| FR-14 | The guard classifier scores untrusted text and flags likely injections | Should |
| FR-15 | Eval runners run any agent on any suite and write versioned JSON results | Must |
| FR-16 | Grafana dashboards show requests, latency, errors, blocks, tokens and GPU | Should |
| FR-17 | Demo UI: chat, live run trace, approve/deny buttons, results page | Should |

## 7. Non-functional requirements
| Area | Requirement |
| --- | --- |
| Security | Fail closed: any policy, auth or reader error denies the action. Secrets only in `.env`. |
| Privacy | Document text never reaches the planner or any external API; only the user's request does. |
| Reliability | 0 silent failures; every external call has a timeout, retry policy and fallback. |
| Performance | p95 task latency reported; single-user interactive use on one laptop. |
| Resource | Peak VRAM < 7.5 GB; one LLM loaded at a time. |
| Reproducibility | One command to run the full eval; results record model, quantisation, prompts, commit. |
| Cost | Free tools only; OpenRouter free tier (optional one-time $10 top-up for Phase 9). |
| Portability | Works on Windows (Docker Desktop + PowerShell); Ollama on the host. |
| Maintainability | Typed Python, tests in CI, decisions recorded in `DECISIONS.md`. |

## 8. Assumptions and constraints
- Hardware: RTX 5060 8 GB, 24 GB RAM, Windows.
- Models: Qwen 8B on Ollama (local); a free OpenRouter model as planner.
- Corpus is public (SEC EDGAR); the company, team and user layer is synthetic.
- Poisoned documents are synthetic test data, clearly marked, used only in eval.

## 9. Milestones
15 weekends, 12 Dec 2026 – 21 Mar 2027, 11 phases in 4 stages, with gates at weeks 4, 8 and 14. See the build plan's "Phases at a glance".

## 10. Risks
See the build plan's Risks table. Top three: OpenRouter free-tier limits, weak 8B reader, defences that over-block.

## 11. Open questions
- Final name (Warden, Keel, Sentinel, One).
- Approval channel (Telegram or in-app).
- Results page location.
