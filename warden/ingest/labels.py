"""Section labels for chunks (P1.4): which 10-K Item a piece of text belongs to.

THE RULE: never invent a label. A wrong label is worse than none: a question about "Item 7"
would retrieve text that is not Item 7 and cite it as such. So every label has a recorded
source and the text that justified it, and content no fixed rule can place is `unmapped`.

Rules, in order (approved in P1.4 Part B; see DECISIONS D-030):

1. heading: the Item heading P1.3 promoted (the normal case, about 63% of chunks).
2. text_fallback: a key Item (1, 1A, 7, 7A, 8) is missing from the heading sequence, and
   exactly one short plain paragraph starting "Item <n>." sits inside the gap where the
   sequence expects it (between the headings before and after the missing Item). The
   section starts there. Fires for JNJ 2021-2022 Item 8.
3. page_xref: a section far larger than its Item usually is (config/chunking.toml: at least
   `min_ratio` times the Item's corpus median AND at least `min_chars`) is not trusted to be
   that Item: integrated annual reports put MD&A and the statements after Item 15 or 16.
   Its blocks are mapped by the filing's OWN pointer stubs ("Item 7 ... appears on pages
   46-160"): the first explicit page range in a pointer, used only when both pages are in the
   filing's recovered page sequence and start <= end. The narrowest containing range wins
   (Item 7A's pages lie inside Item 7's). Never by company, never by section title.
4. unmapped: everything left in an oversized section. section = null, part = null.

Content before the first Item heading (cover page, contents) is `front_matter`, also with a
null section: front matter and "refused to guess" stay distinguishable.

SECURITY: filing text only feeds these fixed patterns; labels are retrieval metadata and
never a permission input (Phase 3 uses tenant_id).
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from warden.ingest.blocks import Block, Section
from warden.ingest.preclean import ITEM_NUMBERS, item_number

REPO = Path(__file__).resolve().parents[2]
LABELS_VERSION = "labels-v1"  # bump on any change to these rules: it is in the cache key
CONFIG_FILE = REPO / "config" / "chunking.toml"

SectionSource = Literal["heading", "page_xref", "text_fallback", "front_matter", "unmapped"]
SECTION_SOURCES: tuple[SectionSource, ...] = (
    "heading",
    "page_xref",
    "text_fallback",
    "front_matter",
    "unmapped",
)
KEY_ITEMS: tuple[str, ...] = ("1", "1A", "7", "7A", "8")
FALLBACK_MAX_CHARS = 150  # the same "short standalone line" bound P1.3's pre-clean uses
POINTER_MAX_CHARS = 1_500
POINTER_PHRASE_WITHIN = 300  # the reference must open the section, not sit in its body
POINTER_PHRASE = re.compile(
    r"reference is made|refer to|appears? on pages?|(?:is|are) set forth in|"
    r"incorporated (?:herein )?by reference|information (?:required|called for) by this item",
    re.IGNORECASE,
)
PAGE_RANGE = re.compile(r"\bpages?\s+(\d{1,3})\s*[-\u2013\u2014]\s*(\d{1,3})\b", re.IGNORECASE)
EVIDENCE_CHARS = 200

ITEM_ORDER = {number: i for i, number in enumerate(ITEM_NUMBERS)}


def part_of(item: str | None) -> str | None:
    """Form 10-K Part from the Item number (D-023)."""
    if item is None:
        return None
    number = int(re.match(r"\d+", item).group())  # type: ignore[union-attr]
    if number <= 4:
        return "I"
    if number <= 9:
        return "II"
    if number <= 14:
        return "III"
    return "IV"


def evidence(text: str) -> str:
    return text if len(text) <= EVIDENCE_CHARS else text[: EVIDENCE_CHARS - 1] + "…"


# --- config ---------------------------------------------------------------------------------


class UnmappedThreshold(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    min_ratio: float
    min_chars: int
    median_chars: dict[str, int]  # Item -> corpus median of its section length, in chars


class ChunkingConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    max_tokens: int = Field(gt=0)
    overlap_tokens: Literal[0]  # overlap is not implemented, by decision (D-029)
    unmapped: UnmappedThreshold


def load_config(path: Path = CONFIG_FILE) -> ChunkingConfig:
    with path.open("rb") as fh:
        raw = tomllib.load(fh)
    return ChunkingConfig.model_validate(raw["chunking"])


# --- labelled sections ----------------------------------------------------------------------


@dataclass
class Labelled:
    """A run of blocks that share one label; chunks are cut inside it, never across it."""

    blocks: list[Block]
    item: str | None
    title: str | None
    source: SectionSource
    evidence: str | None
    is_pointer: bool = False


class PageXref(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item: str
    start: int
    end: int
    used: bool
    reason: str  # why it was used or rejected
    evidence: str


class ThresholdTrip(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item: str
    chars: int
    median_chars: int
    ratio: float


class TextFallback(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item: str
    after_item: str
    line: str


@dataclass
class LabelRecord:
    text_fallbacks: list[TextFallback] = field(default_factory=list)
    trips: list[ThresholdTrip] = field(default_factory=list)
    xrefs: list[PageXref] = field(default_factory=list)
    pointers: list[str] = field(default_factory=list)  # Items whose section is a pointer stub


def section_chars(blocks: list[Block]) -> int:
    return sum(len(b.text) for b in blocks)


def is_pointer(blocks: list[Block]) -> bool:
    """A short section that opens by referring the reader elsewhere ("Reference is made to",
    "appears on pages", "incorporated herein by reference") instead of holding the content.
    A reference phrase deeper in a section with real content does not make it a pointer."""
    text = " ".join(b.text for b in blocks)
    if not 0 < len(text) <= POINTER_MAX_CHARS:
        return False
    match = POINTER_PHRASE.search(text)
    return match is not None and match.start() < POINTER_PHRASE_WITHIN


def from_heading(section: Section) -> Labelled:
    if section.heading is None:
        return Labelled(section.blocks, None, None, "front_matter", None)
    heading = section.heading
    if heading.item is None:  # a heading that is not an Item; P1.3 promotes only Items
        return Labelled(section.blocks, None, None, "unmapped", None)
    return Labelled(section.blocks, heading.item, heading.text, "heading", evidence(heading.text))


def apply_text_fallback(labelled: list[Labelled], record: LabelRecord) -> list[Labelled]:
    """Rule 2: start a missing key Item at its plain "Item <n>." line inside the gap."""
    present = {s.item for s in labelled if s.source == "heading"}
    out: list[Labelled] = []
    for index, current in enumerate(labelled):
        following = next(
            (s for s in labelled[index + 1 :] if s.source == "heading" and s.item), None
        )
        if current.source != "heading" or current.item is None or following is None:
            out.append(current)
            continue
        low, high = ITEM_ORDER[current.item], ITEM_ORDER[following.item or ""]
        missing = [n for n in KEY_ITEMS if low < ITEM_ORDER[n] < high and n not in present]
        for number in missing:
            candidates = [
                i
                for i, b in enumerate(current.blocks)
                if b.kind == "text"
                and len(b.text) <= FALLBACK_MAX_CHARS
                and item_number(b.text) == number
            ]
            if len(candidates) != 1:
                continue  # none, or ambiguous: never guess
            cut = candidates[0]
            line = current.blocks[cut].text
            record.text_fallbacks.append(
                TextFallback(item=number, after_item=current.item, line=line)
            )
            out.append(
                Labelled(
                    current.blocks[:cut],
                    current.item,
                    current.title,
                    current.source,
                    current.evidence,
                )
            )
            current = Labelled(
                current.blocks[cut + 1 :], number, line, "text_fallback", evidence(line)
            )
        out.append(current)
    return [s for s in out if s.blocks or s.source == "heading"]


def page_ranges(
    labelled: list[Labelled], pages: set[int], record: LabelRecord
) -> list[tuple[str, int, int, str, str]]:
    """Usable (item, start, end, title, evidence) from pointer stubs; every candidate,
    used or rejected, is recorded."""
    usable: list[tuple[str, int, int, str, str]] = []
    for section in labelled:
        if not (section.is_pointer and section.item and section.source == "heading"):
            continue
        text = " ".join(b.text for b in section.blocks)
        match = PAGE_RANGE.search(text)
        if match is None:
            continue  # a pointer by title only: not used (by-title mapping is rejected)
        start, end = int(match.group(1)), int(match.group(2))
        if start > end:
            reason = "start page after end page"
        elif start not in pages or end not in pages:
            reason = "page not in the filing's recovered page sequence"
        else:
            reason = "explicit range, both pages in the page sequence"
        used = reason.startswith("explicit")
        record.xrefs.append(
            PageXref(
                item=section.item,
                start=start,
                end=end,
                used=used,
                reason=reason,
                evidence=evidence(text),
            )
        )
        if used:
            usable.append((section.item, start, end, section.title or "", evidence(text)))
    return usable


def map_by_pages(
    blocks: list[Block], ranges: list[tuple[str, int, int, str, str]]
) -> list[Labelled]:
    """Rule 3/4: each block goes to the narrowest stated range holding its page, else it is
    unmapped. Consecutive blocks with the same label stay together."""
    out: list[Labelled] = []
    for block in blocks:
        holding = [r for r in ranges if block.page is not None and r[1] <= block.page <= r[2]]
        if holding:
            item, _start, _end, title, why = min(holding, key=lambda r: (r[2] - r[1], r[1]))
            label = (item, title, "page_xref", why)
        else:
            label = (None, None, "unmapped", None)
        last = out[-1] if out else None
        if last is not None and (last.item, last.title, last.source, last.evidence) == label:
            last.blocks.append(block)
        else:
            out.append(Labelled([block], label[0], label[1], label[2], label[3]))  # type: ignore[arg-type]
    return out


def label_sections(
    secs: list[Section], pages: set[int], config: ChunkingConfig
) -> tuple[list[Labelled], LabelRecord]:
    """Apply the rules in order; return label runs in reading order and what was decided."""
    record = LabelRecord()
    labelled = apply_text_fallback([from_heading(s) for s in secs], record)
    for section in labelled:
        section.is_pointer = section.item is not None and is_pointer(section.blocks)
        if section.is_pointer and section.item:
            record.pointers.append(section.item)
    ranges = page_ranges(labelled, pages, record)
    threshold = config.unmapped
    out: list[Labelled] = []
    for section in labelled:
        chars = section_chars(section.blocks)
        median = threshold.median_chars.get(section.item or "", 0)
        if (
            section.source in ("heading", "text_fallback")
            and section.item is not None
            and chars >= threshold.min_chars
            and chars >= threshold.min_ratio * median
        ):
            record.trips.append(
                ThresholdTrip(
                    item=section.item,
                    chars=chars,
                    median_chars=median,
                    ratio=round(chars / median, 1) if median else 0.0,
                )
            )
            out.extend(map_by_pages(section.blocks, ranges))
            continue
        out.append(section)
    return out, record
