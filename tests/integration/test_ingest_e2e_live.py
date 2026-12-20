"""End-to-end proof of Phase 1 into a THROWAWAY database (warden_test_<random>), never the main one.

Migrates a fresh database, loads tenant firm-a from the real cached chunks in data/chunks, runs
the chunk-statistics generator against it, and requires the deterministic JSON and Markdown to
be byte-identical to the committed report. Opt-in (marker `corpus`): it needs the local corpus
under data/, which CI does not have. Run it with:

    uv run pytest tests/integration/test_ingest_e2e_live.py -m corpus -s
"""

import time
from pathlib import Path

import pytest
from alembic import command
from conftest import PG_HOST, PG_PORT, alembic_config, throwaway_database

from warden.db.settings import build_url
from warden.ingest import load, stats

# Not marked `integration`, so `pytest -m integration` leaves it out (like the `edgar` tests).
pytestmark = [pytest.mark.corpus, pytest.mark.services("postgres")]


def test_fresh_database_reproduces_the_committed_report(tmp_path: Path) -> None:
    if not (load.CHUNKS_DIR.exists() and stats.CHUNK_REPORT_FILE.exists()):
        pytest.skip("no cached corpus under data/ (run .\\scripts\\tasks.ps1 ingest first)")
    started = time.perf_counter()
    with throwaway_database() as (env, dbname):
        command.upgrade(alembic_config(env, dbname), "head")
        settings = {**env, "POSTGRES_HOST": PG_HOST, "POSTGRES_PORT": str(PG_PORT)}
        url = build_url(settings, database=dbname)
        load_report = tmp_path / "load_report.json"  # the real data/reports one is left alone
        assert load.main(["--tenant", "firm-a"], url=url, report_file=load_report) == 0
        out_json, out_md = tmp_path / "stats.json", tmp_path / "stats.md"
        code = stats.main(
            ["--tenant", "firm-a"],
            url=url,
            load_report_file=load_report,
            json_file=out_json,
            md_file=out_md,
            run_log_file=tmp_path / "stats_run.json",
        )
        assert code == 0
    wall = time.perf_counter() - started
    print(f"\nend-to-end (migrate + load + stats + drop) wall {wall:.1f} s in {dbname}")
    assert out_json.read_bytes() == stats.STATS_JSON.read_bytes()
    assert out_md.read_bytes() == stats.STATS_MD.read_bytes()
