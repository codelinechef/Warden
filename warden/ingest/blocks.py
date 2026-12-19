"""From a parsed 10-K to sized pieces (P1.4): blocks, page furniture, sections, sizing.

Input: the Docling JSON that P1.3 wrote for one filing. warden/ingest/chunk.py runs these
steps, labels the sections (warden/ingest/labels.py) and writes the chunks.

  1. read_blocks: walk the document's BODY in reading order and turn it into blocks:
     headings (the Item headings P1.3 promoted), text items and tables. Anything nested
     under a table (Docling keeps rich table cells as child items) or a picture (alt text,
     image file names) is skipped, because the table's own rows already hold that text.
  2. filter_footers (FOOTER_VERSION): remove page furniture by a fixed, measured rule, and
     record what was removed. Page numbers found this way become each block's `page`.
  3. join_continuations: rejoin a paragraph the filing split at a page break.
  4. sections: cut the block list at every heading. A chunk never crosses a heading.
  5. Inside a labelled run of blocks, text is split into units no larger than the max (whole
     paragraphs, else sentences, else clauses) and packed greedily up to the max; a table is
     its own chunk(s), split between rows with the header row repeated.

SECURITY: filing text is data. It shapes chunk boundaries only through these fixed rules;
it never chooses files, code paths or anything outside the chunk. No network, no model.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Literal

from warden.ingest.preclean import item_number
from warden.ingest.tables import table_rows, to_markdown
from warden.ingest.tokenizer import Bge3Tokenizer

FOOTER_VERSION = "footer-v1"
MAX_TOKENS = 512  # the default; the run uses config/chunking.toml
TEXT_JOINER = "\n\n"

# --- 1. blocks -------------------------------------------------------------------------------


@dataclass
class Block:
    kind: Literal["heading", "text", "table"]
    text: str  # a table's text is its compact Markdown
    item: str | None = None  # for a heading: its Item number ("1A")
    rows: list[list[str]] = field(default_factory=list)  # for a table
    page: int | None = None


def normalise_ws(text: str) -> str:
    return " ".join(text.split())


def read_blocks(doc: Any) -> tuple[list[Block], int]:
    """Body blocks in reading order, and the number of pictures skipped."""
    from docling_core.types.doc import (
        DocItemLabel,
        PictureItem,
        SectionHeaderItem,
        TableItem,
        TextItem,
    )

    skip_under: set[str] = set()  # refs of tables and pictures: their descendants are skipped
    blocks: list[Block] = []
    pictures = 0
    for item, _level in doc.iterate_items():
        parent = item.parent.cref if item.parent is not None else None
        if parent in skip_under:
            skip_under.add(item.self_ref)
            continue
        if isinstance(item, PictureItem):
            pictures += 1
            skip_under.add(item.self_ref)
            continue
        if isinstance(item, TableItem):
            skip_under.add(item.self_ref)
            rows = table_rows(item.data.grid)
            if rows:
                blocks.append(Block("table", to_markdown(rows), rows=rows))
            continue
        if isinstance(item, SectionHeaderItem):
            text = normalise_ws(item.text)
            blocks.append(Block("heading", text, item=item_number(text)))
            continue
        if isinstance(item, TextItem) and item.label != DocItemLabel.TITLE:
            text = normalise_ws(item.text)
            if text:
                blocks.append(Block("text", text))
    return blocks, pictures


# --- 2. footers ------------------------------------------------------------------------------

FOOTER_MAX_CHARS = 80
FOOTER_MIN_REPEATS = 20  # measured: footer shapes repeat 58-151 times per filing, the same
# shapes as real content at most 2 times (see DECISIONS)
PAGE_NUMBER = re.compile(r"^\d{1,3}$")
# "Apple Inc. | 2025 Form 10-K | 12", "JPMorgan Chase & Co./2025 Form 10-K 43",
# "43 JPMorgan Chase & Co./2025 Form 10-K", "12 2025 Annual Report": the page number is the
# first or last token of a line naming the document.
FORM_FOOTER = re.compile(
    r"^(?:(?P<first>\d{1,3})\s)?.*?(?:form\s*10-k|annual report)(?:.*\s(?P<last>\d{1,3}))?$",
    re.IGNORECASE,
)
TOC_LINK = re.compile(r"^(?:(?:financial\s+)?table of contents\s*)+$", re.IGNORECASE)


def shape(text: str) -> str:
    return re.sub(r"\d+", "#", text)


def form_footer_page(text: str) -> int | None:
    match = FORM_FOOTER.match(text)
    if not match:
        return None
    number = match.group("first") or match.group("last")
    return int(number) if number else None


def footer_kind(text: str) -> str | None:
    if len(text) > FOOTER_MAX_CHARS:
        return None
    if PAGE_NUMBER.match(text):
        return "page number"
    if form_footer_page(text) is not None:
        return "document footer"
    if TOC_LINK.match(text):
        return "table of contents link"
    return None


def page_of(text: str) -> int | None:
    if PAGE_NUMBER.match(text):
        return int(text)
    return form_footer_page(text)


def line_text(block: Block) -> str | None:
    """The text the footer rule looks at: a text block's text, or a one-row table's cells
    joined by spaces (some filings lay out their page footers as one-row tables)."""
    if block.kind == "text":
        return block.text
    if block.kind == "table" and len(block.rows) == 1:
        return " ".join(block.rows[0])
    return None


@dataclass
class FooterRecord:
    removed: int = 0
    by_kind: dict[str, int] = field(default_factory=dict)
    examples: list[str] = field(default_factory=list)
    page_markers: int = 0  # removed lines whose number was used as a page number
    pages: set[int] = field(default_factory=set)  # the recovered page sequence


def page_chain(values: list[tuple[int, int]]) -> set[int]:
    """Positions of the longest run of page numbers that count up by one.

    `values` is (position, page number) in reading order. Table-of-contents page references
    have the same shape as page footers ("17" after "Item 1B."), but they don't count up
    1, 2, 3, ... through the document, so they are never used as page numbers.
    """
    best_end: dict[int, tuple[int, int]] = {}  # page value -> (chain length, position)
    previous: dict[int, int | None] = {}
    for position, value in values:
        before = best_end.get(value - 1)
        length = before[0] + 1 if before else 1
        if length > best_end.get(value, (0, -1))[0]:
            best_end[value] = (length, position)
            previous[position] = before[1] if before else None
    if not best_end:
        return set()
    _, position = max(best_end.values())
    chain: set[int] = set()
    current: int | None = position
    while current is not None:
        chain.add(current)
        current = previous[current]
    return chain


def filter_footers(blocks: list[Block]) -> tuple[list[Block], FooterRecord]:
    """Remove page furniture; give each kept block the page number that follows it.

    A line (a text block, or a one-row table's joined cells) is furniture when it is short,
    has a footer shape (a bare number; a line naming the document, "Form 10-K" or "Annual
    Report", with a page number first or last; or a "Table of Contents" link) AND its shape
    (digits replaced by #) repeats at least FOOTER_MIN_REPEATS times in the filing. Page numbers sit
    at the bottom of each page, so a block's page is the next page number after it; only the
    longest run of numbers counting up by one is used for that (page_chain).
    """
    lines = [line_text(b) for b in blocks]
    counts = Counter(shape(t) for t in lines if t is not None)
    furniture: dict[int, str] = {}
    numbered: list[tuple[int, int]] = []
    for position, line in enumerate(lines):
        kind = footer_kind(line) if line is not None else None
        if kind is not None and line is not None and counts[shape(line)] >= FOOTER_MIN_REPEATS:
            furniture[position] = kind
            page = page_of(line)
            if page is not None:
                numbered.append((position, page))
    chain = page_chain(numbered)
    record = FooterRecord(page_markers=len(chain))
    record.pages = {page for position, page in numbered if position in chain}
    kept: list[Block] = []
    pending: list[Block] = []  # kept blocks still waiting for the page number below them
    for position, block in enumerate(blocks):
        if position not in furniture:
            kept.append(block)
            pending.append(block)
            continue
        kind = furniture[position]
        if kind == "page number" and position not in chain:
            kind = "page reference"  # e.g. a table-of-contents page number
        record.removed += 1
        record.by_kind[kind] = record.by_kind.get(kind, 0) + 1
        line = lines[position] or ""
        if len(record.examples) < 3 and line not in record.examples:
            record.examples.append(line)
        if position in chain:
            page = page_of(line)
            for waiting in pending:
                waiting.page = page
            pending = []
    return kept, record


CONTINUES = re.compile(r"^[a-z]")  # a paragraph's next part starts mid-sentence
ENDS_SENTENCE = re.compile(r"[.!?:;][\"')\]\u201d]*$")


def join_continuations(blocks: list[Block]) -> tuple[list[Block], int]:
    """Rejoin paragraphs that the filing split at a page break.

    In the source HTML a paragraph running onto the next page is two paragraphs with the
    page footer between them. Once the footer is removed, a text block that starts with a
    lower-case letter right after a text block with no sentence-ending punctuation is the
    rest of that paragraph: it is joined to it (with a space), so no chunk starts or ends
    mid-sentence. Never across a heading or a table. Returns the blocks and the join count.
    """
    out: list[Block] = []
    joined = 0
    for block in blocks:
        last = out[-1] if out else None
        if (
            last is not None
            and last.kind == "text"
            and block.kind == "text"
            and CONTINUES.match(block.text)
            and not ENDS_SENTENCE.search(last.text)
        ):
            out[-1] = Block("text", f"{last.text} {block.text}", page=last.page)
            joined += 1
            continue
        out.append(block)
    return out, joined


# --- 3. sections -----------------------------------------------------------------------------


@dataclass
class Section:
    heading: Block | None  # None for the content before the first heading
    blocks: list[Block]


def sections(blocks: list[Block]) -> list[Section]:
    out = [Section(None, [])]
    for block in blocks:
        if block.kind == "heading":
            out.append(Section(block, []))
        else:
            out[-1].blocks.append(block)
    return [s for s in out if s.heading is not None or s.blocks]


# --- 4. sizing -------------------------------------------------------------------------------

ABBREVIATIONS = frozenset(
    {
        "inc", "co", "corp", "ltd", "no", "nos", "u.s", "u.k", "e.g", "i.e", "etc", "vs",
        "approx", "mr", "mrs", "ms", "dr", "st", "jr", "sr", "fig", "dept", "est", "jan",
        "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec", "n.a",
    }
)  # fmt: skip
BULLET_START = re.compile(r"\s+(?=•)")
SENTENCE_END = re.compile(r"(?<=[.!?])[\"')\]]*\s+(?=[\"'(\[]?[A-Z0-9$•])")


def split_sentences(text: str) -> list[str]:
    """Split before every bullet, then at sentence ends (never after a known abbreviation or
    a single capital letter)."""
    out: list[str] = []
    for part in BULLET_START.split(text):
        out.extend(split_one(part))
    return out


def split_one(text: str) -> list[str]:
    out: list[str] = []
    start = 0
    for match in SENTENCE_END.finditer(text):
        before = text[start : match.start()].rstrip("\"')]")
        last_word = before.rsplit(" ", 1)[-1].rstrip(".").lower()
        if last_word in ABBREVIATIONS or (len(last_word) == 1 and last_word.isalpha()):
            continue
        out.append(text[start : match.start()].strip())
        start = match.end()
    tail = text[start:].strip()
    if tail:
        out.append(tail)
    return [s for s in out if s]


@dataclass
class Piece:
    text: str
    tokens: int
    is_table: bool = False
    page: int | None = None
    split_sentence: bool = False  # one sentence over the max, cut at "; " or between words
    row_as_text: bool = False  # one table row over the max, written as text and split


CLAUSE_END = re.compile(r"(?<=;)\s+")


def split_on(parts: list[str], tok: Bge3Tokenizer, max_tokens: int, sep: str) -> list[str]:
    """Greedily regroup `parts` (joined by `sep`) into texts of at most max_tokens; a part
    that is too long on its own is returned alone, for the caller to cut further."""
    out: list[str] = []
    current: list[str] = []
    for part in parts:
        if current and tok.count(sep.join([*current, part])) > max_tokens:
            out.append(sep.join(current))
            current = []
        current.append(part)
    if current:
        out.append(sep.join(current))
    return out


def split_long_sentence(sentence: str, tok: Bge3Tokenizer, max_tokens: int) -> list[str]:
    """Last resorts for ONE sentence over the max: first between clauses ("; "), as in the
    long semicolon-separated lists of 10-K risk factors; then between words."""
    out: list[str] = []
    for clause_group in split_on(CLAUSE_END.split(sentence), tok, max_tokens, " "):
        if tok.count(clause_group) <= max_tokens:
            out.append(clause_group)
        else:
            out.extend(split_on(clause_group.split(" "), tok, max_tokens, " "))
    return out


def fit_text(text: str, page: int | None, tok: Bge3Tokenizer, max_tokens: int) -> list[Piece]:
    """The text whole if it fits; else its sentences; a sentence over the max is cut."""
    tokens = tok.count(text)
    if tokens <= max_tokens:
        return [Piece(text, tokens, page=page)]
    pieces: list[Piece] = []
    for sentence in split_sentences(text):
        count = tok.count(sentence)
        if count <= max_tokens:
            pieces.append(Piece(sentence, count, page=page))
            continue
        for part in split_long_sentence(sentence, tok, max_tokens):
            pieces.append(Piece(part, tok.count(part), page=page, split_sentence=True))
    return pieces


def text_pieces(block: Block, tok: Bge3Tokenizer, max_tokens: int) -> list[Piece]:
    return fit_text(block.text, block.page, tok, max_tokens)


def row_text(header: list[str], row: list[str]) -> str:
    """A table row as text: "header: value" per cell when the row lines up with the header."""
    if len(header) == len(row):
        return "\n".join(f"{h}: {c}" if h else c for h, c in zip(header, row, strict=True))
    return "\n".join(row)


def table_pieces(block: Block, tok: Bge3Tokenizer, max_tokens: int) -> list[Piece]:
    """The whole table if it fits; else groups of whole rows, each with the header row.

    A single row too large for one chunk even with the header (a paragraph of prose laid
    out in a table cell) is written as text and split like a paragraph, flagged row_as_text.
    """
    tokens = tok.count(block.text)
    if tokens <= max_tokens:
        return [Piece(block.text, tokens, is_table=True, page=block.page)]
    header, body = block.rows[0], block.rows[1:]
    pieces: list[Piece] = []
    current: list[list[str]] = []

    def flush() -> None:
        if current:
            text = to_markdown([header, *current])
            pieces.append(Piece(text, tok.count(text), is_table=True, page=block.page))
            current.clear()

    for row in body:
        if tok.count(to_markdown([header, row])) > max_tokens:
            flush()
            row_pieces = pack(
                fit_text(row_text(header, row), block.page, tok, max_tokens), tok, max_tokens
            )
            for piece in row_pieces:
                piece.is_table = True
                piece.row_as_text = True
                pieces.append(piece)
            continue
        if current and tok.count(to_markdown([header, *current, row])) > max_tokens:
            flush()
        current.append(row)
    flush()
    return pieces


def pack(pieces: list[Piece], tok: Bge3Tokenizer, max_tokens: int) -> list[Piece]:
    """Greedily join consecutive text pieces up to the max; tables stay on their own."""
    out: list[Piece] = []
    current: list[Piece] = []

    def flush() -> None:
        if current:
            text = TEXT_JOINER.join(p.text for p in current)
            out.append(
                Piece(
                    text,
                    tok.count(text),
                    page=current[0].page,
                    split_sentence=any(p.split_sentence for p in current),
                )
            )
            current.clear()

    for piece in pieces:
        if piece.is_table:
            flush()
            out.append(piece)
            continue
        if current:
            joined = TEXT_JOINER.join([*(p.text for p in current), piece.text])
            if tok.count(joined) > max_tokens:
                flush()
        current.append(piece)
    flush()
    return out


def block_pieces(
    blocks: list[Block], tok: Bge3Tokenizer, max_tokens: int = MAX_TOKENS
) -> list[Piece]:
    pieces: list[Piece] = []
    for block in blocks:
        if block.kind == "table":
            pieces.extend(table_pieces(block, tok, max_tokens))
        else:
            pieces.extend(text_pieces(block, tok, max_tokens))
    return pack(pieces, tok, max_tokens)


# --- 5. identity -----------------------------------------------------------------------------


def chunk_key(accession_no: str, ordinal: int, text: str) -> str:
    """Deterministic id for idempotent inserts (P1.5): same filing, place and text, same key."""
    payload = "\x1f".join([accession_no, str(ordinal), text]).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
