# Warden

An enterprise research-and-action agent that can't be hijacked by what it reads. Built from scratch, phase by phase, as a learning and showcase project. The full README (architecture diagram, one-command setup, results) arrives in Phase 10; until then, start with the docs below.

- Plan and architecture: [docs/Warden Build Plan.md](docs/Warden%20Build%20Plan.md), [docs/architecture.md](docs/architecture.md), [docs/system-design.md](docs/system-design.md)
- Progress and decisions: [docs/PROGRESS.md](docs/PROGRESS.md), [docs/DECISIONS.md](docs/DECISIONS.md)
- Commands (Windows PowerShell): [COMMANDS.md](COMMANDS.md); tutorials: [tutorial/](tutorial/README.md)

## Results so far

- **Phase 1 (ingestion):** 50 SEC 10-K filings parsed, chunked and loaded into Postgres; [chunk-statistics report](docs/reports/phase1-chunk-statistics.md) (generated from the database, with where the corpus is weak).
