"""Compact Markdown for Docling tables (P1.4).

10-K tables are laid out for print: every value sits in a grid of narrow spacer columns,
"$" and "%" live in their own cells, and a heading cell spans several columns. Docling's
own Markdown export keeps all of that (and pads every cell with spaces), which can triple
the tokens a table costs and is slow on large filings. This serializer keeps the content
and the row structure and drops the layout:

- a cell spanning several columns is kept once (Docling repeats it in every column);
- empty cells are dropped;
- a cell that is only "$" (or another currency sign, or "(") is joined to the next cell,
  and a cell that is only "%" or ")" to the previous one, so "$ | 2,416" becomes "$2,416";
- rows are padded with empty cells to the widest row, so the result is a valid pipe table;
- the first non-empty row is the header row (SEC tables rarely mark column headers).

Rows stay whole: a table too large for one chunk is split between rows by the chunker,
with the header row repeated.
"""

from __future__ import annotations

from typing import Any

LEADING = frozenset({"$", "€", "£", "¥", "("})
TRAILING = frozenset({"%", ")", "%)", "pts", "bps"})


def clean(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def row_cells(row: list[Any]) -> list[str]:
    """Non-empty logical cells of one grid row, with currency and percent signs merged."""
    cells: list[str] = []
    seen_starts: set[int] = set()
    for cell in row:
        start = cell.start_col_offset_idx
        if start in seen_starts:  # a spanning cell repeated in a later column
            continue
        seen_starts.add(start)
        text = clean(cell.text)
        if text:
            cells.append(text)
    merged: list[str] = []
    carry = ""
    for text in cells:
        if text in LEADING:
            carry += text
            continue
        if text in TRAILING and merged and not carry:
            merged[-1] += text
            continue
        merged.append(carry + text)
        carry = ""
    if carry:
        merged.append(carry)
    return merged


def table_rows(grid: list[list[Any]]) -> list[list[str]]:
    """The table's non-empty rows, as lists of cell texts."""
    return [cells for cells in (row_cells(row) for row in grid) if cells]


def to_markdown(rows: list[list[str]]) -> str:
    """Pipe-table Markdown; the first row is the header."""
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    lines = []
    for i, row in enumerate(rows):
        padded = row + [""] * (width - len(row))
        lines.append("| " + " | ".join(padded) + " |")
        if i == 0:
            lines.append("|" + "---|" * width)
    return "\n".join(lines)
