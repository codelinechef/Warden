"""Spot-check chunk labels in the chunk cache (Phase 1, P1.4).

Prints random chunks (fixed seed, so the same chunks every time) with their section, source,
page and the first characters of their text:

- 10 JPM `page_xref` chunks, with the pointer's stated page range and whether the chunk's
  page lies inside it;
- 10 JNJ `text_fallback` chunks;
- 10 XOM `unmapped` chunks;
- 3 chunks from each of AAPL 2025, KO 2023, JPM 2025, XOM 2024 and JNJ 2022;
- every place in a JPM filing where a page_xref label starts or stops (the range edges).

    uv run python scripts/spot_check_chunks.py
    uv run python scripts/spot_check_chunks.py --seed 7

Reads data/chunks/edgar and evals/datasets/corpus/chunk_report.json (run
`.\\scripts\\tasks.ps1 chunk` first). The printed text is filing content: data to look at,
never instructions.
"""

import argparse
import json
import random
from pathlib import Path

from warden.ingest.chunk import CHUNKS_DIR, REPORT_FILE, ChunkRecord

PREVIEW = 110
FILINGS = [("AAPL", 2025), ("KO", 2023), ("JPM", 2025), ("XOM", 2024), ("JNJ", 2022)]


def load(chunks_dir: Path) -> list[ChunkRecord]:
    rows: list[ChunkRecord] = []
    for path in sorted(chunks_dir.glob("*/*.jsonl")):
        with path.open(encoding="utf-8") as fh:
            rows += [ChunkRecord.model_validate_json(line) for line in fh]
    return rows


def line(r: ChunkRecord, ranges: dict[tuple[str, int, str], tuple[int, int]]) -> str:
    where = ""
    stated = ranges.get((r.ticker, r.year, r.section or ""))
    if r.section_source == "page_xref" and stated and r.page is not None:
        inside = stated[0] <= r.page <= stated[1]
        where = f" range {stated[0]}-{stated[1]} inside={inside}"
    text = r.text[:PREVIEW].replace("\n", " / ")
    return (
        f"- {r.ticker} {r.year} #{r.ordinal} section={r.section} part={r.part} "
        f"source={r.section_source} page={r.page}{where} tokens={r.token_count}: {text}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=20261220)
    args = parser.parse_args()
    rng = random.Random(args.seed)
    rows = load(CHUNKS_DIR)
    report = json.loads(REPORT_FILE.read_text(encoding="utf-8"))
    ranges = {
        (f["ticker"], f["year"], x["item"]): (x["start"], x["end"])
        for f in report["filings"]
        for x in f["page_xrefs"]
        if x["used"]
    }

    def source_of(ticker: str, source: str):
        return lambda r: r.ticker == ticker and r.section_source == source

    samples = [
        ("JPM page_xref", source_of("JPM", "page_xref"), 10),
        ("JNJ text_fallback", source_of("JNJ", "text_fallback"), 10),
        ("XOM unmapped", source_of("XOM", "unmapped"), 10),
    ]
    for title, keep, n in samples:
        pool = [r for r in rows if keep(r)]
        print(f"\n### {title} ({len(pool)} in pool, {min(n, len(pool))} sampled)")
        for r in sorted(rng.sample(pool, min(n, len(pool))), key=lambda r: (r.year, r.ordinal)):
            print(line(r, ranges))
    print("\n### 3 random chunks from 5 filings")
    for ticker, year in FILINGS:
        pool = [r for r in rows if r.ticker == ticker and r.year == year]
        for r in sorted(rng.sample(pool, min(3, len(pool))), key=lambda r: r.ordinal):
            print(line(r, ranges))
    print("\n### JPM: where page_xref labels start and stop")
    jpm = [r for r in rows if r.ticker == "JPM"]
    for a, b in zip(jpm, jpm[1:], strict=False):
        same_filing = a.accession_no == b.accession_no
        changed = (a.section, a.section_source) != (b.section, b.section_source)
        if same_filing and changed and "page_xref" in (a.section_source, b.section_source):
            print(
                f"- {a.year} p{a.page} [{a.section}/{a.section_source}] ...{a.text[-60:]!r}"
                f"\n    -> p{b.page} [{b.section}/{b.section_source}] {b.text[:70]!r}"
            )


if __name__ == "__main__":
    main()
