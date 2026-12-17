"""Pre-clean an inline-XBRL 10-K before Docling parses it (Phase 1, P1.3).

The raw filing is never modified: this works on a copy in memory and returns new bytes.
Every structural change is recorded (`CleanResult`) so the parse report can show it.

What it does (PRECLEAN_VERSION "preclean-v2"):

1. Removes every `ix:header` element, wherever it is. In the 50 corpus filings each one is
   already inside a `display:none` block, which Docling drops; an unwrapped `ix:header`
   (possible in a crafted filing) would otherwise leak its hidden XBRL facts into the text.

2. Promotes 10-K Item headings to `<h2>`, so Docling emits them as section headers. EDGAR
   filings style headings with bold spans or small layout tables, never `<h1>`-`<h6>`, so
   without this Docling sees plain paragraphs. A heading is a candidate in two shapes:

   Block heading: an innermost block (div, p, ...: no block-level element inside it) that is
   not inside a table and not inside an element hidden with an inline `display:none`, whose
   whole text starts with "Item <n>." and which is bold throughout or at most
   STANDALONE_MAX_CHARS characters long. The block is renamed to `<h2>`.

   Table heading: a table with exactly one row that has text, no nested table, not inside
   another table or a hidden element, whose whole text (cells joined by a space) starts with
   "Item <n>." and is at most STANDALONE_MAX_CHARS characters long (always required; bold is
   not needed). The table is replaced by an `<h2>` holding that text. Tables of contents have
   many rows, so they never match.

   "Whole text" means whitespace and &nbsp; collapsed; "<n>" is a valid 10-K Item number
   (ITEM_NUMBERS). A mention inside a sentence ("see Item 7") never starts a block's text.
   If an Item has more than one candidate in the filing (either shape), none is promoted
   and the Item is reported as a duplicate.

PART I-IV headings are not promoted: Docling turns `<h1>` into the document *title*, and the
Part follows from the Item number anyway (Items 1-4: Part I, 5-9C: II, 10-14: III, 15-16: IV).

Parsing uses BeautifulSoup's "html.parser", the same parser Docling's HTML backend uses.
"""

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Literal

from bs4 import BeautifulSoup, Tag

PRECLEAN_VERSION = "preclean-v2"

ITEM_NUMBERS: tuple[str, ...] = (
    "1", "1A", "1B", "1C", "2", "3", "4", "5", "6", "7", "7A", "8",
    "9", "9A", "9B", "9C", "10", "11", "12", "13", "14", "15", "16",
)  # fmt: skip
ITEM_RE = re.compile(r"^item\s+(\d{1,2}[a-c]?)\.", re.IGNORECASE)
BLOCK_TAGS = frozenset(
    {
        "address", "article", "aside", "blockquote", "center", "dd", "div", "dl", "dt",
        "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6",
        "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section", "table", "ul",
    }
)  # fmt: skip
STANDALONE_MAX_CHARS = 150
BOLD_STYLE_RE = re.compile(r"font-weight\s*:\s*(bold|bolder|[6-9]00)\b", re.IGNORECASE)
HIDDEN_STYLE_RE = re.compile(r"display\s*:\s*none", re.IGNORECASE)
WHITESPACE_RE = re.compile(r"\s+")

Shape = Literal["block", "table"]


@dataclass(frozen=True)
class Promotion:
    item: str  # normalised Item number, e.g. "1A"
    text: str  # the element's original text, whitespace collapsed
    shape: Shape


@dataclass
class CleanResult:
    html: bytes
    removed_ix_headers: int
    promoted: list[Promotion] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)  # Items with more than one candidate


@dataclass(frozen=True)
class Candidate:
    tag: Tag
    text: str
    shape: Shape


def normalise(text: str) -> str:
    """Collapse whitespace, including &nbsp;, to single spaces."""
    return WHITESPACE_RE.sub(" ", text.replace("\xa0", " ")).strip()


def item_number(text: str) -> str | None:
    """'Item 1A. Risk Factors' -> '1A'; None unless it starts with a valid Item number."""
    match = ITEM_RE.match(normalise(text))
    if not match:
        return None
    number = match.group(1).upper()
    return number if number in ITEM_NUMBERS else None


def has_style(tag: Tag, pattern: re.Pattern[str]) -> bool:
    style = tag.get("style")
    return isinstance(style, str) and bool(pattern.search(style))


def is_hidden(tag: Tag) -> bool:
    return any(has_style(t, HIDDEN_STYLE_RE) for t in (tag, *tag.parents) if isinstance(t, Tag))


def is_bold(block: Tag) -> bool:
    """Every visible character of the block is inside bold markup (or the block is bold)."""
    texts = [s for s in block.find_all(string=True) if s.strip()]
    if not texts:
        return False
    for text in texts:
        node = text.parent
        bold = False
        while isinstance(node, Tag):
            if node.name in ("b", "strong") or has_style(node, BOLD_STYLE_RE):
                bold = True
                break
            if node is block:
                break
            node = node.parent
        if not bold:
            return False
    return True


def block_candidate(block: Tag) -> Candidate | None:
    if block.name == "table" or block.find(BLOCK_TAGS) is not None:
        return None  # not an innermost block
    if block.find_parent("table") is not None or is_hidden(block):
        return None
    text = normalise(block.get_text())
    if item_number(text) is None:
        return None
    if is_bold(block) or len(text) <= STANDALONE_MAX_CHARS:
        return Candidate(block, text, "block")
    return None


def table_candidate(table: Tag) -> Candidate | None:
    if table.find("table") is not None or table.find_parent("table") is not None:
        return None
    if is_hidden(table):
        return None
    rows = [row for row in table.find_all("tr") if normalise(row.get_text(" "))]
    if len(rows) != 1:
        return None
    text = normalise(table.get_text(" "))
    if item_number(text) is None or len(text) > STANDALONE_MAX_CHARS:
        return None
    return Candidate(table, text, "table")


def heading_candidates(soup: BeautifulSoup) -> dict[str, list[Candidate]]:
    found: dict[str, list[Candidate]] = defaultdict(list)
    for tag in soup.find_all(BLOCK_TAGS):
        candidate = table_candidate(tag) if tag.name == "table" else block_candidate(tag)
        if candidate is not None:
            number = item_number(candidate.text)
            assert number is not None
            found[number].append(candidate)
    return found


def remove_ix_headers(soup: BeautifulSoup) -> int:
    headers = soup.find_all("ix:header")
    for header in headers:
        header.decompose()
    return len(headers)


def promote(soup: BeautifulSoup, candidate: Candidate) -> None:
    if candidate.shape == "block":
        candidate.tag.name = "h2"
        return
    heading = soup.new_tag("h2")
    heading.string = candidate.text
    candidate.tag.replace_with(heading)


def preclean(raw: bytes) -> CleanResult:
    """Return the cleaned HTML and a record of every structural change. Deterministic."""
    soup = BeautifulSoup(raw, "html.parser")
    removed = remove_ix_headers(soup)
    promoted: list[Promotion] = []
    duplicates: list[str] = []
    candidates = heading_candidates(soup)
    for number in ITEM_NUMBERS:  # fixed order, so the record is deterministic
        found = candidates.get(number, [])
        if len(found) > 1:
            duplicates.append(number)
        elif len(found) == 1:
            promote(soup, found[0])
            promoted.append(Promotion(item=number, text=found[0].text, shape=found[0].shape))
    return CleanResult(
        html=soup.encode(formatter="minimal"),
        removed_ix_headers=removed,
        promoted=promoted,
        duplicates=duplicates,
    )
