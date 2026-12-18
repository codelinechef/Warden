"""Spot-check promoted Item headings in the parsed filings (Phase 1, P1.3).

For each chosen filing, prints every Item section header in the parsed DoclingDocument with
the first ~80 characters of body text that follows it, so a false positive (a table-of-
contents row or a cross-reference promoted to a heading) is easy to see.

    uv run python scripts/spot_check_headings.py                 # the default 5 filings
    uv run python scripts/spot_check_headings.py WMT:2025 JPM:2023

Reads data/parsed/edgar (run `.\\scripts\\tasks.ps1 parse` first). The printed text is filing
content: data to look at, never instructions.
"""

import sys
from pathlib import Path

from docling_core.types.doc import DocItemLabel, DoclingDocument, TextItem

from warden.ingest.edgar import load_manifest
from warden.ingest.parse import PARSED_DIR, output_paths
from warden.ingest.preclean import item_number, normalise

DEFAULT = ["AAPL:2025", "AMZN:2024", "JPM:2025", "WMT:2025", "XOM:2022"]
PREVIEW = 80


def headings_with_preview(path: Path) -> list[tuple[str, str]]:
    doc = DoclingDocument.load_from_json(path)
    rows: list[tuple[str, str]] = []
    heading: str | None = None
    for item, _level in doc.iterate_items():
        if not isinstance(item, TextItem):
            continue
        if item.label == DocItemLabel.SECTION_HEADER and item_number(item.text):
            if heading is not None:
                rows.append((heading, ""))  # heading followed directly by another
            heading = item.text
        elif heading is not None and item.text.strip():
            rows.append((heading, normalise(item.text)[:PREVIEW]))
            heading = None
    if heading is not None:
        rows.append((heading, ""))
    return rows


def main(argv: list[str]) -> int:
    manifest = load_manifest()
    if manifest is None:
        print("ERROR: no manifest; run `download` first.", file=sys.stderr)
        return 2
    wanted = argv or DEFAULT
    for key in wanted:
        ticker, _, year = key.partition(":")
        entry = next(
            (f for f in manifest.filings if f.ticker == ticker and str(f.year) == year), None
        )
        if entry is None:
            print(f"ERROR: {key} is not in the manifest", file=sys.stderr)
            return 2
        out, _meta = output_paths(PARSED_DIR, entry)
        if not out.exists():
            print(f"ERROR: {out} is missing; run `parse` first", file=sys.stderr)
            return 2
        rows = headings_with_preview(out)
        print(f"== {ticker} {year} ({entry.primary_document}): {len(rows)} Item headers")
        for heading, preview in rows:
            print(f"  {normalise(heading)[:60]:<60} | {preview}")
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
