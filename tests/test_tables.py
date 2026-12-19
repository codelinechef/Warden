"""Compact table Markdown (warden/ingest/tables.py), including the label alignment of rows
without a label cell, on a real table from Apple's 2025 10-K."""

import json
from pathlib import Path
from types import SimpleNamespace

from warden.ingest.tables import table_rows, to_markdown

FIXTURE = Path(__file__).parent / "fixtures" / "chunk" / "aapl-2025-segment-table.json"


def cells(spec: list[list[tuple[int, int, str]]]) -> list[list[SimpleNamespace]]:
    return [
        [SimpleNamespace(start_col_offset_idx=s, end_col_offset_idx=e, text=t) for s, e, t in row]
        for row in spec
    ]


def real_grid() -> list[list[SimpleNamespace]]:
    return cells(json.loads(FIXTURE.read_text(encoding="utf-8"))["grid"])


def test_header_without_a_label_cell_lines_up_with_the_value_columns() -> None:
    rows = table_rows(real_grid())
    assert rows[0] == ["", "2025", "Change", "2024", "Change", "2023"]
    assert rows[1] == ["Americas", "$178,353", "7%", "$167,045", "3%", "$162,560"]
    assert all(len(r) == len(rows[0]) for r in rows)  # "2025" sits over "$178,353"
    assert to_markdown(rows).splitlines()[:3] == [
        "|  | 2025 | Change | 2024 | Change | 2023 |",
        "|---|---|---|---|---|---|",
        "| Americas | $178,353 | 7% | $167,045 | 3% | $162,560 |",
    ]


def test_spanning_cells_are_kept_once_and_signs_merged() -> None:
    row = [(0, 1, "Revenue"), (1, 2, "$"), (2, 3, "1,234"), (3, 4, "")]
    row += [(4, 6, "12"), (4, 6, "12"), (6, 7, "%")]  # "12" spans two columns
    grid = cells([row])
    assert table_rows(grid) == [["Revenue", "$1,234", "12%"]]


def test_tables_without_a_label_column_are_left_alone() -> None:
    grid = cells(
        [
            [(1, 2, "2025"), (2, 3, "2024")],
            [(1, 2, "10"), (2, 3, "9")],
            [(0, 1, "Total"), (1, 2, "10"), (2, 3, "9")],
        ]
    )
    assert table_rows(grid) == [["2025", "2024"], ["10", "9"], ["Total", "10", "9"]]


def test_pipes_in_cells_are_escaped() -> None:
    rows = table_rows(cells([[(0, 1, "a|b"), (1, 2, "c")]]))
    assert rows == [["a\\|b", "c"]]
    assert to_markdown(rows) == "| a\\|b | c |\n|---|---|"
