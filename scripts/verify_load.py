"""Check what P1.5 loaded into Postgres against evals/datasets/corpus/chunk_report.json.

    uv run python scripts/verify_load.py --tenant firm-a

Read-only: every statement is a SELECT. It prints each check with the SQL result and exits 1
if any count differs from the chunk report. Then Postgres' cumulative write counters (compare
them before and after a rerun) and a sanity full-text query (not an eval): the top 3 chunks
for a phrase, for one company and year.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import psycopg

from warden.db.settings import database_url
from warden.ingest.load import connect

REPO = Path(__file__).resolve().parents[1]
CHUNK_REPORT = REPO / "evals" / "datasets" / "corpus" / "chunk_report.json"


def check(name: str, got: object, want: object) -> bool:
    ok = got == want
    print(f"[{'OK ' if ok else 'BAD'}] {name}: database {got!r}, chunk_report {want!r}")
    return ok


def totals(conn: psycopg.Connection, tenant: str, report: dict) -> list[bool]:
    row = conn.execute(
        "SELECT (SELECT count(*) FROM documents d JOIN tenants t ON t.id = d.tenant_id"
        "        WHERE t.slug = %(t)s),"
        " count(c.id), coalesce(sum(c.token_count), 0),"
        " count(*) FILTER (WHERE c.tsv IS NULL)"
        " FROM chunks c JOIN tenants t ON t.id = c.tenant_id WHERE t.slug = %(t)s",
        {"t": tenant},
    ).fetchone()
    assert row is not None
    documents, chunks, tokens, null_tsv = row
    orphans = conn.execute(
        "SELECT count(*) FROM chunks c LEFT JOIN documents d"
        " ON d.id = c.document_id AND d.tenant_id = c.tenant_id WHERE d.id IS NULL"
    ).fetchone()
    t = report["totals"]
    return [
        check("documents", documents, t["filings"]),
        check("chunks", chunks, t["chunks"]),
        check("sum(token_count)", int(tokens), t["tokens"]),
        check("chunks with NULL tsv", null_tsv, 0),
        check("orphan chunks", orphans[0] if orphans else None, 0),
    ]


def per_source(conn: psycopg.Connection, tenant: str, report: dict) -> list[bool]:
    rows = conn.execute(
        "SELECT c.section_source, count(*) FROM chunks c JOIN tenants t ON t.id = c.tenant_id"
        " WHERE t.slug = %s GROUP BY 1 ORDER BY 1",
        (tenant,),
    ).fetchall()
    print("\nper section_source:")
    for source, count in rows:
        print(f"  {source:<13} {count:>6,}")
    return [check("per section_source", dict(rows), report["totals"]["by_source"])]


def per_filing(conn: psycopg.Connection, tenant: str, report: dict) -> list[bool]:
    rows = conn.execute(
        "SELECT d.accession_no, d.company, d.year, c.section_source, count(*),"
        " sum(c.token_count) FROM documents d JOIN tenants t ON t.id = d.tenant_id"
        " JOIN chunks c ON c.document_id = d.id WHERE t.slug = %s GROUP BY 1, 2, 3, 4",
        (tenant,),
    ).fetchall()
    chunks: Counter[str] = Counter()
    tokens: Counter[str] = Counter()
    sources: dict[str, Counter[str]] = {}
    names: dict[str, tuple[str, int]] = {}
    for accession, company, year, source, count, token_sum in rows:
        chunks[accession] += count
        tokens[accession] += int(token_sum)
        sources.setdefault(accession, Counter())[source] = count
        names[accession] = (company, year)
    want = {f["accession_no"]: f for f in report["filings"]}
    got_rows = {
        a: (chunks[a], tokens[a], {k: v for k, v in sources[a].items() if v}) for a in chunks
    }
    want_rows = {
        a: (f["chunks"], f["tokens"], {k: v for k, v in f["by_source"].items() if v})
        for a, f in want.items()
    }
    print("\nper company and year (chunks, tokens):")
    for accession in sorted(names, key=lambda a: (names[a][0], names[a][1])):
        company, year = names[accession]
        mark = "OK " if got_rows[accession] == want_rows.get(accession) else "BAD"
        print(
            f"  [{mark}] {want[accession]['ticker']:<5} {year} {company:<22}"
            f" {chunks[accession]:>5,} {tokens[accession]:>9,}"
        )
    differ = sorted(
        a for a in want_rows.keys() | got_rows.keys() if got_rows.get(a) != want_rows.get(a)
    )
    return [check("filings whose chunks/tokens/section_source differ", differ, [])]


def write_counters(conn: psycopg.Connection) -> None:
    """Rows inserted, updated and deleted per table since the statistics were last reset. Run
    it before and after a rerun: equal numbers mean the rerun wrote nothing."""
    rows = conn.execute(
        "SELECT relname, n_tup_ins, n_tup_upd, n_tup_del FROM pg_stat_user_tables"
        " WHERE relname IN ('tenants', 'documents', 'chunks') ORDER BY relname"
    ).fetchall()
    print("\nwrite counters (pg_stat_user_tables; cumulative):")
    for table, inserted, updated, deleted in rows:
        print(f"  {table:<9} inserted {inserted:>7,}  updated {updated:>5,}  deleted {deleted:>7,}")


def sanity_search(conn: psycopg.Connection, tenant: str, phrase: str, cik: str, year: int) -> None:
    rows = conn.execute(
        "SELECT c.section, c.section_source, c.page, left(replace(c.text, E'\\n', ' '), 120),"
        " ts_rank(c.tsv, q) AS rank"
        " FROM chunks c JOIN documents d ON d.id = c.document_id"
        " JOIN tenants t ON t.id = c.tenant_id, plainto_tsquery('english', %(phrase)s) q"
        " WHERE t.slug = %(t)s AND d.cik = %(cik)s AND d.year = %(year)s AND c.tsv @@ q"
        " ORDER BY rank DESC, c.ordinal LIMIT 3",
        {"phrase": phrase, "t": tenant, "cik": cik, "year": year},
    ).fetchall()
    print(f"\nsanity search (not an eval): {phrase!r}, cik {cik}, year {year}")
    for section, source, page, head, rank in rows:
        print(f"  Item {section} | {source} | page {page} | rank {rank:.3f} | {head}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tenant", default="firm-a")
    parser.add_argument("--phrase", default="goodwill impairment")
    parser.add_argument("--cik", default="0000789019")  # Microsoft
    parser.add_argument("--year", type=int, default=2024)
    args = parser.parse_args(argv)
    report = json.loads(CHUNK_REPORT.read_text(encoding="utf-8"))
    with connect(database_url()) as conn:
        results = totals(conn, args.tenant, report)
        results += per_source(conn, args.tenant, report)
        results += per_filing(conn, args.tenant, report)
        write_counters(conn)
        sanity_search(conn, args.tenant, args.phrase, args.cik, args.year)
    print(f"\n{sum(results)}/{len(results)} checks match chunk_report.json")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
