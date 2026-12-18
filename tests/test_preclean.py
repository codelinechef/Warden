"""Pre-clean rules (warden/ingest/preclean.py): which Item headings are promoted, which are
not, and ix:header removal. Pure HTML in, HTML out: no Docling, no network."""

from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from warden.ingest.preclean import PRECLEAN_VERSION, item_number, normalise, preclean

FIXTURE = Path(__file__).parent / "fixtures" / "edgar" / "tiny-20251231.htm"
BOLD = 'style="font-weight:700"'


def page(body: str) -> bytes:
    return (
        '<?xml version="1.0"?><html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL">'
        f"<body>{body}</body></html>"
    ).encode()


def promoted(body: str) -> list[str]:
    return [p.item for p in preclean(page(body)).promoted]


def h2_texts(html: bytes) -> list[str]:
    return [normalise(h.get_text()) for h in BeautifulSoup(html, "html.parser").find_all("h2")]


def test_version_is_v2() -> None:
    assert PRECLEAN_VERSION == "preclean-v2"


@pytest.mark.parametrize(
    ("text", "number"),
    [
        ("Item 1A. Risk Factors", "1A"),
        ("ITEM\xa07.\xa0\xa0MANAGEMENT'S DISCUSSION", "7"),
        ("item 16. Form 10-K Summary", "16"),
        ("Item 9C.", "9C"),
        ("Item 17. Not an item", None),  # not a valid 10-K Item number
        ("Item 1A Risk Factors", None),  # no period after the number
        ("See Item 7. for details", None),  # does not start with "Item"
    ],
)
def test_item_number(text: str, number: str | None) -> None:
    assert item_number(text) == number


# --- block headings --------------------------------------------------------------------------


def test_bold_standalone_item_heading_is_promoted() -> None:
    result = preclean(page(f"<div><span {BOLD}>Item 1A.&#160;&#160;Risk Factors</span></div>"))
    assert [(p.item, p.shape, p.text) for p in result.promoted] == [
        ("1A", "block", "Item 1A. Risk Factors")
    ]
    assert h2_texts(result.html) == ["Item 1A. Risk Factors"]


def test_table_of_contents_rows_are_not_promoted() -> None:
    toc = (
        "<table><tr><td><div>Item 1.</div></td><td><div>Business</div></td></tr>"
        "<tr><td><div>Item 7.</div></td><td><div>MD&amp;A</div></td></tr></table>"
    )
    assert promoted(toc) == []


def test_mention_inside_a_sentence_is_not_promoted() -> None:
    assert promoted("<div><span>As discussed, see Item 7. for results.</span></div>") == []
    assert promoted(f"<div><span {BOLD}>See Item 7. Management's Discussion</span></div>") == []


def test_long_paragraph_starting_with_item_is_not_promoted_unless_bold() -> None:
    long_text = "Item 8. FINANCIAL STATEMENTS " + "Index to statements 40 " * 10  # like JNJ 2022
    assert promoted(f"<div><span>{long_text}</span></div>") == []


def test_duplicate_item_promotes_none_and_is_flagged() -> None:
    body = (
        f"<div><span {BOLD}>Item 7. MD&amp;A</span></div><div>text</div>"
        f"<div><span {BOLD}>Item 7. MD&amp;A (continued)</span></div>"
        f"<div><span {BOLD}>Item 8. Financial Statements</span></div>"
    )
    result = preclean(page(body))
    assert [p.item for p in result.promoted] == ["8"]
    assert result.duplicates == ["7"]
    assert h2_texts(result.html) == ["Item 8. Financial Statements"]


def test_heading_inside_a_hidden_element_is_not_promoted() -> None:
    body = f'<div style="display: none"><div><span {BOLD}>Item 1. Business</span></div></div>'
    assert promoted(body) == []


# --- table headings --------------------------------------------------------------------------


def test_one_row_heading_table_is_replaced_by_h2() -> None:
    body = "<table><tr><td>ITEM 1A.</td><td>RISK FACTORS</td></tr></table><div>Risks.</div>"
    result = preclean(page(body))
    assert [(p.item, p.shape, p.text) for p in result.promoted] == [
        ("1A", "table", "ITEM 1A. RISK FACTORS")
    ]
    soup = BeautifulSoup(result.html, "html.parser")
    assert soup.find("table") is None
    assert h2_texts(result.html) == ["ITEM 1A. RISK FACTORS"]


def test_multi_row_table_of_contents_is_not_promoted() -> None:
    body = (
        "<table><tr><td>Item 1.</td><td>Business</td><td>3</td></tr>"
        "<tr><td>Item 1A.</td><td>Risk Factors</td><td>5</td></tr></table>"
    )
    assert promoted(body) == []


def test_one_row_table_nested_in_another_table_is_not_promoted() -> None:
    body = (
        "<table><tr><td><table><tr><td>Item 7.</td><td>MD&amp;A</td></tr></table></td></tr></table>"
    )
    assert promoted(body) == []


def test_one_row_table_inside_a_hidden_element_is_not_promoted() -> None:
    body = (
        '<div style="display:none"><table><tr><td>Item 7.</td><td>MD&amp;A</td></tr></table></div>'
    )
    assert promoted(body) == []


def test_one_row_table_over_150_characters_is_not_promoted_even_if_bold() -> None:
    title = "Management's Discussion and Analysis " * 5  # > 150 characters
    body = f"<table><tr><td><b>Item 7.</b></td><td><b>{title}</b></td></tr></table>"
    assert len(f"Item 7. {title}") > 150
    assert promoted(body) == []


def test_block_and_table_matching_the_same_item_count_as_duplicates() -> None:
    body = (
        f"<div><span {BOLD}>Item 7. MD&amp;A</span></div>"
        "<table><tr><td>Item 7.</td><td>MD&amp;A</td></tr></table>"
    )
    result = preclean(page(body))
    assert result.promoted == [] and result.duplicates == ["7"]


# --- ix:header and the full fixture ----------------------------------------------------------


def test_every_ix_header_is_removed_wrapped_or_not() -> None:
    result = preclean(FIXTURE.read_bytes())
    assert result.removed_ix_headers == 2
    assert b"ix:header" not in result.html
    assert b"BARE_HEADER_FACT" not in result.html
    assert b"HIDDEN_WRAPPED_FACT" not in result.html


def test_fixture_promotes_the_five_body_items_and_nothing_else() -> None:
    result = preclean(FIXTURE.read_bytes())
    assert [(p.item, p.shape) for p in result.promoted] == [
        ("1", "block"),
        ("1A", "block"),
        ("7", "table"),
        ("7A", "block"),
        ("8", "block"),
    ]
    assert result.duplicates == []


def test_preclean_is_deterministic_and_leaves_the_input_alone() -> None:
    raw = FIXTURE.read_bytes()
    first, second = preclean(raw), preclean(raw)
    assert first.html == second.html
    assert raw == FIXTURE.read_bytes()
