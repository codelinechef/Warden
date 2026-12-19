"""Blocks, footer filter, sections and sizing (warden/ingest/blocks.py) on small synthetic
inputs. Token counts use a one-token-per-word stand-in (tests/conftest.py)."""

from warden.ingest.blocks import (
    Block,
    block_pieces,
    chunk_key,
    filter_footers,
    fit_text,
    join_continuations,
    page_chain,
    sections,
    split_sentences,
    table_pieces,
)
from warden.ingest.tables import to_markdown


def text(t: str) -> Block:
    return Block("text", t)


def table(rows: list[list[str]]) -> Block:
    return Block("table", to_markdown(rows), rows=rows)


# --- footer filter ---------------------------------------------------------------------------


def test_a_repeated_document_footer_is_removed_recorded_and_gives_pages() -> None:
    blocks = []
    for page in range(1, 26):
        blocks += [text(f"Body of page {page}."), text(f"Example Corp | 2025 Form 10-K | {page}")]
    kept, record = filter_footers(blocks)
    assert [b.text for b in kept] == [f"Body of page {p}." for p in range(1, 26)]
    assert record.removed == 25
    assert record.by_kind == {"document footer": 25}
    assert record.examples == [f"Example Corp | 2025 Form 10-K | {p}" for p in (1, 2, 3)]
    assert record.page_markers == 25 and record.pages == set(range(1, 26))
    assert [b.page for b in kept] == list(range(1, 26))  # the footer below a block is its page


def test_a_line_repeated_fewer_than_20_times_is_kept() -> None:
    blocks = []
    for page in range(1, 20):
        blocks += [text(f"Body {page}."), text(f"Example Corp | 2025 Form 10-K | {page}")]
    kept, record = filter_footers(blocks)
    assert record.removed == 0 and len(kept) == 38


def test_footer_laid_out_as_a_one_row_table_is_removed() -> None:
    blocks = []
    for page in range(40, 65):
        blocks += [text(f"Body {page}."), table([[str(page), "Example Corp/2025 Form 10-K"]])]
    kept, record = filter_footers(blocks)
    assert record.by_kind == {"document footer": 25}
    assert all(b.kind == "text" for b in kept)
    assert kept[0].page == 40 and kept[-1].page == 64


def test_contents_page_numbers_are_removed_but_never_used_as_pages() -> None:
    contents = [text("Item 1. Business"), text("3"), text("Item 7. MD&A"), text("41")]
    body = []
    for page in range(1, 31):
        body += [text(f"Body {page}."), text(str(page))]
    kept, record = filter_footers(contents + body)
    assert record.by_kind == {"page number": 30, "page reference": 2}
    assert kept[0].text == "Item 1. Business" and kept[0].page == 1  # first real page below
    assert {b.text: b.page for b in kept}["Body 30."] == 30


def test_long_or_contentful_lines_are_never_furniture() -> None:
    line = "Revenue grew 4% in fiscal 2025 compared with fiscal 2024 as described in Form 10-K 12"
    kept, record = filter_footers([text(line)] * 25)
    assert record.removed == 0 and len(kept) == 25  # over 80 characters


def test_page_chain_keeps_the_longest_counting_run() -> None:
    values = [(0, 3), (1, 41), (2, 1), (3, 2), (4, 3), (5, 4), (6, 17)]
    assert page_chain(values) == {2, 3, 4, 5}


def test_a_paragraph_split_by_a_page_break_is_rejoined() -> None:
    blocks = []
    for page in range(1, 26):
        blocks += [text(f"Para {page}."), text(str(page))]
    blocks[4:6] = [text("Taxes could rise if more countries enact"), text("3")]
    blocks.insert(6, text("a global minimum tax, as proposed."))
    kept, _ = filter_footers(blocks)
    joined, count = join_continuations(kept)
    assert count == 1
    merged = next(b for b in joined if b.text.startswith("Taxes"))
    assert (
        merged.text == "Taxes could rise if more countries enact a global minimum tax, as proposed."
    )
    assert merged.page == 3  # where the paragraph starts


def test_finished_sentences_headings_and_tables_are_never_joined() -> None:
    blocks = [
        text("Revenue grew."),
        text("iPhone sales rose."),  # previous block ends a sentence
        text("Total"),
        Block("heading", "Item 7. MD&A", item="7"),
        text("results follow"),  # a heading in between
        table([["a", "b"]]),
        text("continued text"),  # a table in between
    ]
    joined, count = join_continuations(blocks)
    assert count == 0 and joined == blocks


# --- sections and sizing ---------------------------------------------------------------------


def test_a_chunk_never_crosses_a_section_boundary(word_tok) -> None:
    blocks = [
        Block("heading", "Item 1. Business", item="1"),
        text("Alpha one."),
        Block("heading", "Item 1A. Risk Factors", item="1A"),
        text("Beta two."),
    ]
    secs = sections(blocks)
    assert [s.heading.item if s.heading else None for s in secs] == ["1", "1A"]
    pieces = [[p.text for p in block_pieces(s.blocks, word_tok, 512)] for s in secs]
    assert pieces == [["Alpha one."], ["Beta two."]]  # room to spare, still two chunks


def test_content_before_the_first_heading_is_its_own_section() -> None:
    secs = sections([text("Cover page."), Block("heading", "Item 1. Business", item="1")])
    assert secs[0].heading is None and [b.text for b in secs[0].blocks] == ["Cover page."]


def test_text_over_the_max_splits_at_sentence_ends(word_tok) -> None:
    body = "Apple Inc. sells phones in the U.S. market. Sales rose five percent. Costs fell."
    pieces = fit_text(body, 7, word_tok, max_tokens=8)
    assert [p.text for p in pieces] == [
        "Apple Inc. sells phones in the U.S. market.",
        "Sales rose five percent.",
        "Costs fell.",
    ]
    assert all(p.page == 7 and not p.split_sentence for p in pieces)


def test_paragraphs_are_packed_up_to_the_max(word_tok) -> None:
    blocks = [text("one two three."), text("four five."), text("six seven eight nine.")]
    pieces = block_pieces(blocks, word_tok, max_tokens=5)
    assert [p.text for p in pieces] == ["one two three.\n\nfour five.", "six seven eight nine."]
    assert all(0 < p.tokens <= 5 for p in pieces)


def test_one_sentence_over_the_max_is_cut_between_clauses_and_flagged(word_tok) -> None:
    sentence = "risks include a b c; d e f; g h i; and j k l."
    pieces = fit_text(sentence, None, word_tok, max_tokens=5)
    assert [p.text for p in pieces] == ["risks include a b c;", "d e f;", "g h i;", "and j k l."]
    assert all(p.split_sentence and p.tokens <= 5 for p in pieces)


def test_bullets_start_new_sentences() -> None:
    assert split_sentences("We face: • rates • credit") == ["We face:", "• rates", "• credit"]


def test_a_table_that_fits_stays_whole(word_tok) -> None:
    block = table([["", "2025"], ["Revenue", "10"], ["Cost", "4"]])
    pieces = table_pieces(block, word_tok, max_tokens=512)
    assert len(pieces) == 1 and pieces[0].text == block.text and pieces[0].is_table


def test_a_large_table_splits_between_rows_with_the_header_repeated(word_tok) -> None:
    header = ["Region", "2025", "2024"]
    rows = [[f"R{i}", str(i), str(i + 1)] for i in range(12)]
    pieces = table_pieces(table([header, *rows]), word_tok, max_tokens=30)
    assert len(pieces) > 1
    seen = []
    for piece in pieces:
        lines = piece.text.splitlines()
        assert lines[0] == "| Region | 2025 | 2024 |" and lines[1] == "|---|---|---|"
        assert piece.is_table and piece.tokens <= 30
        seen += lines[2:]
    assert seen == [f"| R{i} | {i} | {i + 1} |" for i in range(12)]  # every row once, whole


def test_a_single_row_over_the_max_becomes_flagged_text(word_tok) -> None:
    prose = " ".join(f"word{i}." for i in range(40))
    pieces = table_pieces(table([["Matter", "Detail"], ["Audit", prose]]), word_tok, 16)
    assert len(pieces) > 1
    assert all(p.row_as_text and p.is_table and 0 < p.tokens <= 16 for p in pieces)
    assert pieces[0].text.startswith("Matter: Audit")


def test_chunk_keys_are_deterministic() -> None:
    key = chunk_key("0000320193-25-000079", 3, "text")
    assert key == chunk_key("0000320193-25-000079", 3, "text") and len(key) == 64
    assert key != chunk_key("0000320193-25-000079", 4, "text")
    assert key != chunk_key("0000320193-25-000079", 3, "text!")
