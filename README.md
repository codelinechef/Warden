# Warden

An enterprise research-and-action agent that can't be hijacked by what it reads. Built from scratch, phase by phase, as a learning and showcase project. The full README (architecture diagram, one-command setup, results) arrives in Phase 10; until then, start with the docs below.

- Plan and architecture: [docs/Warden Build Plan.md](docs/Warden%20Build%20Plan.md), [docs/architecture.md](docs/architecture.md), [docs/system-design.md](docs/system-design.md)
- Progress and decisions: [docs/PROGRESS.md](docs/PROGRESS.md), [docs/DECISIONS.md](docs/DECISIONS.md)
- Commands (Windows PowerShell): [COMMANDS.md](COMMANDS.md); tutorials: [tutorial/](tutorial/README.md)

## Results so far

- **Phase 1 (ingestion), done 2026-12-20:**
  - 50 SEC 10-K filings (10 companies, 2021-2025) downloaded against a committed sha256 manifest and parsed (50/50).
  - Chunked into 22,624 chunks (6,654,077 BGE-M3 tokens; median 318, p95 505, max 512).
  - Loaded into Postgres for tenant firm-a.
  - 89.5% of body chunks carry a 10-K Item label, with 0 invented labels; Exxon is the weak spot at 23.2%.
  - One command (`.\scripts\tasks.ps1 ingest`) runs the whole pipeline. A fresh database reproduces the committed report byte for byte.
  - Report, including where the corpus is weak: [docs/reports/phase1-chunk-statistics.md](docs/reports/phase1-chunk-statistics.md).
- **Phase 2 (retrieval):** not started.
