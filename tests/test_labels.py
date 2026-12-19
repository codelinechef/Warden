"""Section labelling rules (warden/ingest/labels.py) on a synthetic integrated annual report
from a made-up company: page cross-references (with every negative case), text fallback,
front matter vs unmapped, the oversized threshold, pointers, and "no label is invented"."""

import pytest

from warden.ingest.blocks import Block, Section
from warden.ingest.labels import (
    ChunkingConfig,
    Labelled,
    UnmappedThreshold,
    is_pointer,
    label_sections,
    load_config,
    part_of,
)

PAGES = set(range(1, 71))
CONFIG = ChunkingConfig(
    max_tokens=512,
    overlap_tokens=0,
    unmapped=UnmappedThreshold(
        min_ratio=10, min_chars=2_000, median_chars={"1": 100, "7": 100, "8": 100, "15": 50}
    ),
)
MDNA = "Management's discussion and analysis appears on pages 20-40."
MARKET = "Refer to the Market Risk section of MD&A on pages 30-35 for market risk."
STATEMENTS = "The statements appear on pages 41-60. The glossary is on pages 61-62."


def heading(item: str, title: str = "Title") -> Block:
    return Block("heading", f"Item {item}. {title}", item=item)


def text(t: str, page: int | None = None) -> Block:
    return Block("text", t, page=page)


def annual_report(pages: range = range(10, 71)) -> list[Block]:
    """The integrated annual report after Item 15: one ~60-char block per page."""
    return [text(f"Annual report content of page {p}, long enough to count.", p) for p in pages]


def filing(seven: str = MDNA, seven_a: str = MARKET, eight: str = STATEMENTS) -> list[Section]:
    return [
        Section(None, [text("EXAMPLE CORP Form 10-K cover page", 1)]),
        Section(heading("1", "Business"), [text("We make examples.", 2)]),
        Section(heading("7", "MD&A"), [text(seven, 5)]),
        Section(heading("7A", "Market Risk"), [text(seven_a, 5)]),
        Section(heading("8", "Financial Statements"), [text(eight, 6)]),
        Section(heading("15", "Exhibits"), annual_report()),
    ]


def labels_by_page(runs: list[Labelled]) -> dict[int, tuple[str | None, str]]:
    return {b.page: (r.item, r.source) for r in runs for b in r.blocks if b.page is not None}


def run(secs: list[Section]) -> tuple[list[Labelled], dict[int, tuple[str | None, str]]]:
    runs, _record = label_sections(secs, PAGES, CONFIG)
    return runs, labels_by_page(runs)


# --- page cross-references -------------------------------------------------------------------


def test_explicit_page_ranges_map_an_oversized_section() -> None:
    runs, by_page = run(filing())
    assert by_page[25] == ("7", "page_xref")
    assert by_page[32] == ("7A", "page_xref")  # inside 7's range too: the narrower range wins
    assert by_page[50] == ("8", "page_xref")
    assert by_page[15] == (None, "unmapped")  # before any stated range
    mapped = next(r for r in runs if r.source == "page_xref" and r.item == "7")
    assert mapped.evidence == MDNA and mapped.title == "Item 7. MD&A"


def test_only_the_first_range_of_a_pointer_is_used() -> None:
    _, by_page = run(filing())
    assert by_page[61] == (None, "unmapped")  # "glossary is on pages 61-62" is not Item 8


def test_a_single_page_is_not_a_range() -> None:
    _, by_page = run(filing(seven="Management's discussion and analysis appears on page 20."))
    assert by_page[25] == (None, "unmapped")


def test_a_page_missing_from_the_page_sequence_rejects_the_range() -> None:
    runs, record = label_sections(
        filing(seven="Management's discussion and analysis appears on pages 20-90."),
        PAGES,
        CONFIG,
    )
    assert labels_by_page(runs)[25] == (None, "unmapped")
    rejected = [x for x in record.xrefs if not x.used]
    assert [(x.item, x.reason) for x in rejected] == [
        ("7", "page not in the filing's recovered page sequence")
    ]


def test_a_range_running_backwards_is_rejected() -> None:
    runs, record = label_sections(
        filing(seven="Management's discussion and analysis appears on pages 40-20."),
        PAGES,
        CONFIG,
    )
    assert labels_by_page(runs)[25] == (None, "unmapped")
    assert [x.reason for x in record.xrefs if x.item == "7"] == ["start page after end page"]


def test_a_pointer_by_title_only_maps_nothing() -> None:
    title_only = 'Reference is made to the section entitled "Management\'s Discussion" below.'
    _, by_page = run(filing(seven=title_only, seven_a=title_only, eight=title_only))
    assert {label for p, label in by_page.items() if p >= 10} == {(None, "unmapped")}


def test_page_ranges_never_relabel_a_normal_section() -> None:
    secs = filing()
    secs[-1] = Section(heading("15", "Exhibits"), annual_report(range(25, 27)))  # small
    _, by_page = run(secs)
    assert by_page[25] == ("15", "heading")


# --- the oversized threshold -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("min_ratio", "min_chars", "trips"),
    [(10, 2_000, True), (100, 2_000, False), (10, 10_000, False)],
)
def test_both_threshold_conditions_must_hold(min_ratio: int, min_chars: int, trips: bool) -> None:
    config = CONFIG.model_copy(
        update={
            "unmapped": UnmappedThreshold(
                min_ratio=min_ratio, min_chars=min_chars, median_chars={"15": 50}
            )
        }
    )
    runs, record = label_sections(filing(), PAGES, config)
    assert bool(record.trips) is trips
    assert (labels_by_page(runs)[25] == ("15", "heading")) is not trips
    if trips:
        assert record.trips[0].item == "15" and record.trips[0].ratio > 10


def test_the_threshold_lives_in_config() -> None:
    config = load_config()
    assert config.unmapped.min_ratio == 10 and config.unmapped.min_chars == 100_000
    assert config.max_tokens == 512 and config.overlap_tokens == 0
    assert set(config.unmapped.median_chars) >= {"1", "1A", "7", "7A", "8", "15", "16"}


# --- text fallback ---------------------------------------------------------------------------


def jnj_like(*seven_a_blocks: Block) -> list[Section]:
    return [
        Section(heading("7", "MD&A"), [text("Results were strong.", 30)]),
        Section(heading("7A", "Market Risk"), list(seven_a_blocks)),
        Section(heading("9", "Changes in Accountants"), [text("None.", 90)]),
    ]


POINTER_7A = (
    "The information called for by this item is incorporated herein by reference to Item 7."
)


def test_a_missing_key_item_starts_at_its_plain_line_in_the_gap() -> None:
    runs, record = label_sections(
        jnj_like(
            text(POINTER_7A, 40),
            text("Item 8. FINANCIAL STATEMENTS AND SUPPLEMENTARY DATA", 41),
            text("Consolidated Balance Sheets", 42),
        ),
        PAGES,
        CONFIG,
    )
    by_item = {(r.item, r.source): [b.text for b in r.blocks] for r in runs}
    assert by_item[("7A", "heading")] == [POINTER_7A]
    assert by_item[("8", "text_fallback")] == ["Consolidated Balance Sheets"]
    fallback = next(r for r in runs if r.source == "text_fallback")
    assert fallback.evidence == "Item 8. FINANCIAL STATEMENTS AND SUPPLEMENTARY DATA"
    assert [(f.item, f.after_item) for f in record.text_fallbacks] == [("8", "7A")]
    assert next(r for r in runs if r.item == "7A").is_pointer


def test_two_candidate_lines_are_ambiguous_and_nothing_moves() -> None:
    runs, record = label_sections(
        jnj_like(text("Item 8. Financial Statements", 41), text("Item 8. Continued", 50)),
        PAGES,
        CONFIG,
    )
    assert record.text_fallbacks == [] and {r.source for r in runs} == {"heading"}


def test_no_fallback_when_the_item_has_a_heading() -> None:
    secs = jnj_like(text("Item 8. Financial Statements", 41))
    secs.append(Section(heading("8", "Financial Statements"), [text("Balance sheet", 60)]))
    _, record = label_sections(secs, PAGES, CONFIG)
    assert record.text_fallbacks == []


def test_a_mention_inside_a_sentence_is_not_a_fallback_line() -> None:
    long_line = "Item 8. " + "Financial statements are discussed at length here. " * 4
    _, record = label_sections(
        jnj_like(text("See Item 8. for the statements.", 41), text(long_line, 42)),
        PAGES,
        CONFIG,
    )
    assert record.text_fallbacks == []  # not at the start, or longer than 150 characters


# --- sources, pointers and parts -------------------------------------------------------------


def test_front_matter_and_unmapped_are_different_sources() -> None:
    runs, _ = run(filing())
    front, unmapped = runs[0], next(r for r in runs if r.source == "unmapped")
    assert (front.source, front.item, front.evidence) == ("front_matter", None, None)
    assert (unmapped.item, unmapped.title, unmapped.evidence) == (None, None, None)
    assert part_of(unmapped.item) is None


def test_no_label_is_invented() -> None:
    for secs in (filing(), jnj_like(text(POINTER_7A), text("Item 8. Statements"), text("x"))):
        runs, _ = label_sections(secs, PAGES, CONFIG)
        for r in runs:
            if r.item is None:
                assert r.source in ("front_matter", "unmapped") and r.evidence is None
            else:
                assert r.source in ("heading", "page_xref", "text_fallback") and r.evidence


def test_pointers_open_with_a_reference() -> None:
    assert is_pointer([text(MDNA)])
    assert is_pointer([text("Information required by this Item is incorporated by reference.")])
    body = "Our headquarters are in Ohio. " * 12 + "Refer to Note 4 for leases."
    assert not is_pointer([text(body)])  # the reference is deep inside real content
    assert not is_pointer([text("Refer to Note 4. " + "x" * 1_600)])  # too long to be a stub


@pytest.mark.parametrize(
    ("item", "part"),
    [("1", "I"), ("1C", "I"), ("4", "I"), ("5", "II"), ("9C", "II"), ("10", "III"),
     ("14", "III"), ("15", "IV"), ("16", "IV"), (None, None)],
)  # fmt: skip
def test_part_comes_from_the_item_number(item: str | None, part: str | None) -> None:
    assert part_of(item) == part
