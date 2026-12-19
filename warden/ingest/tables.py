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
- the first non-empty row is the header row (SEC tables rarely mark column headers);
- a row with no label, in a table whose rows mostly have one, gets an empty first cell so
  its values line up with the value columns (see table_rows).

Rows stay whole: a table too large for one chunk is split between rows by the chunker,
with the header row repeated.
"""

from __future__ import annotations

from typing import Any

TABLES_VERSION = "tables-v2"  # v1: P1.4 Part A; v2: label alignment (table_rows)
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


def has_label(row: list[Any], label_col: int) -> bool:
    return any(c.start_col_offset_idx == label_col and clean(c.text) for c in row)


def table_rows(grid: list[list[Any]]) -> list[list[str]]:
    """The table's non-empty rows, as lists of cell texts.

    Label alignment (TABLES_VERSION "tables-v2"): in a table where most rows have a label in
    the first column, a row without one (a column-header row such as "2025 | 2024", or an
    unlabelled total) gets an empty first cell, so its values sit over the value columns
    instead of shifting left into the label column.
    """
    kept = [(row, cells) for row, cells in ((r, row_cells(r)) for r in grid) if cells]
    if not kept:
        return []
    label_col = min(c.start_col_offset_idx for row, _ in kept for c in row if clean(c.text))
    labelled = [has_label(row, label_col) for row, _ in kept]
    if sum(labelled) * 2 <= len(kept):
        return [cells for _, cells in kept]
    return [cells if ok else ["", *cells] for (_, cells), ok in zip(kept, labelled, strict=True)]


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
