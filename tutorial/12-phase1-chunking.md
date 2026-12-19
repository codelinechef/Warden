# 12 · Phase 1 · Section-aware chunking that never invents a label

## 1. What we built

`python -m warden.ingest.chunk` (also `.\scripts\tasks.ps1 chunk`) turns each of the 50 parsed filings from P1.3 into **chunks**: pieces of at most 512 BGE-M3 tokens, each carrying the 10-K Item it belongs to, *how we know that* (`section_source`, `section_evidence`), its page number, flags for tables and pointers, and a deterministic `chunk_key`. Chunks are written to the git-ignored `data/chunks/edgar/<cik>/<accession_no>.jsonl`; the committed `evals/datasets/corpus/chunk_report.json` summarises every filing.

The real run on 2026-12-20 produced **22,624 chunks** (6,654,077 tokens) from **50 of 50** filings in **72.6 s**, peak memory **915.0 MiB**. Every chunk is between 1 and 512 tokens and has a page. Labels: **14,235** from an Item heading, **4,834** from JPMorgan's own page cross-references, **494** from a text fallback (J&J's missing Item 8), **773** front matter, and **2,288** deliberately left **unmapped**. A rerun chunked **0** filings in 5.2 s.

The code is in four modules:

| File | Job |
| --- | --- |
| `warden/ingest/tokenizer.py` | BGE-M3's tokenizer, pinned by commit and sha256 |
| `warden/ingest/tables.py` | Compact Markdown for tables |
| `warden/ingest/blocks.py` | Blocks, page-footer removal, sections, sizing, chunk keys |
| `warden/ingest/labels.py` | Which Item each piece of text belongs to |
| `warden/ingest/chunk.py` | The run: cache, records, report, CLI |

No embeddings (Phase 2) and no database writes (P1.5) yet.

## 2. Why this

Retrieval (Phase 2) does not search whole filings; it searches chunks. Two things decide whether an answer can be right:

- **Chunk size.** Too big, and one chunk mixes topics, so its embedding is a blur and the reader gets padding. Too small, and a fact is cut away from the sentence that explains it.
- **Metadata.** Analysts ask "what did Apple say about supply chain risk in 2024?" That's a filter on company, year and *section* (Item 1A) before any similarity search. A section label is only useful if it's right.

The second point is where 10-K filings bite. Two companies in our corpus, JPMorgan Chase and Exxon Mobil, file **integrated annual reports**: the Form 10-K Items 7 (MD&A) and 8 (financial statements) are one-line *pointers* ("appears on pages 46-160"), and the real content sits after the last Item heading. If we labelled text with "the nearest Item heading above it", JPMorgan's entire MD&A and statements (about 1.1 million characters) would be labelled **Item 15. Exhibits**. A question filtered to Item 7 would then miss JPM's MD&A, and a question about exhibits would retrieve its loan tables and cite them as Item 15. **A wrong label is worse than no label**: no label only loses a filter; a wrong one makes a confident, cited, false answer.

So this task is chunking plus a labelling discipline: every label has a recorded reason, and text no fixed rule can place stays unlabelled.

## 3. How it works under the hood

```mermaid
flowchart LR
  P[(data/parsed JSON)] --> R[read_blocks]
  R --> F[filter_footers: remove page furniture, recover page numbers]
  F --> J[join_continuations: rejoin paragraphs split by a page break]
  J --> S[sections: cut at Item headings]
  S --> L[label_sections: heading / text_fallback / page_xref / unmapped]
  L --> Z[block_pieces: size to 512 tokens]
  Z --> C[(data/chunks .jsonl + .meta.json)]
  C --> REP[chunk_report.json]
```

**Tokens vs characters.** A tokenizer splits text into the units a model reads. BGE-M3 (our Phase 2 embedding model) uses a SentencePiece (Unigram) vocabulary of 250,002 pieces: common words are one token, rare words, numbers and tickers break into several. Measured with the pinned tokenizer:

| Text | Characters | BGE-M3 tokens |
| --- | --- | --- |
| `Item 1A. Risk Factors` | 21 | 7 |
| `Net sales were $394,328 million in 2022.` | 40 | 12 |
| `JPMorgan Chase & Co./2025 Form 10-K` | 35 | 13 |
| `1,234,567` | 9 | 4 |

Financial text is number-heavy, so "4 characters per token" rules of thumb are off. The model truncates at its own token limit, so we count with *its* tokenizer.

Step by step, for one filing:

1. **Blocks.** `read_blocks` walks the Docling document in reading order and keeps headings, paragraphs and tables. Docling also stores each rich table cell as a child item; those are skipped, or every number would appear twice.
2. **Page furniture.** Printed pages carry footers ("Apple Inc. | 2025 Form 10-K | 12") and "Table of Contents" links. They are not content, and in a chunk they waste tokens and confuse similarity. `filter_footers` removes them by a measured rule and turns the page numbers into each block's `page`.
3. **Paragraph repair.** A paragraph running onto the next page is two paragraphs in the HTML, with the footer between them. After the footer is gone, a block starting lower-case after one with no closing punctuation is joined back.
4. **Sections.** The block list is cut at every Item heading (P1.3 promoted those). A chunk never crosses a cut.
5. **Labels.** `label_sections` decides the Item for every run of blocks (section 4).
6. **Sizing.** Inside a run, whole paragraphs are packed up to 512 tokens; a longer paragraph is split at sentence ends; a table is its own chunk, split between rows with its header repeated.
7. **Identity and cache.** Each chunk gets `ordinal` and `chunk_key`; the run writes JSONL atomically, plus a sidecar with the cache key.

## 4. How we did it

### The pinned tokenizer

`config/tokenizer.toml` pins one file of the model repository:

```toml
[tokenizer]
repo = "BAAI/bge-m3"
revision = "5617a9f61b028005a4858fdac845db406aefb181"  # main on 2026-12-18 (last change 2024-07-03)
file = "tokenizer.json"
sha256 = "21106b6d7dab2952c1d496fb21d5dc9db75c28ed361a05f5020bbba27810dd08"
size = 17098108
```

`warden/ingest/tokenizer.py` downloads it once (https only, one redirect, only to `huggingface.co` or `*.hf.co`), and checks the sha256 on **every** load. Counting disables truncation explicitly, because a `tokenizer.json` can carry its own cap:

```python
encoding = self._tok.encode(text, add_special_tokens=False, padding=None, truncation=None)
return len(encoding.ids)
```

`tests/test_tokenizer.py` proves it: a tiny tokenizer whose file says "truncate at 3" still counts 7 tokens for a 7-word text.

### Footer removal (footer-v1), measured before fixing thresholds

The rule in `warden/ingest/blocks.py`: a line is furniture when it is short, has a footer *shape*, and that shape repeats at least 20 times:

```python
for position, line in enumerate(lines):
    kind = footer_kind(line) if line is not None else None
    if kind is not None and line is not None and counts[shape(line)] >= FOOTER_MIN_REPEATS:
        furniture[position] = kind
```

`shape` replaces digits with `#`, so "Apple Inc. | 2025 Form 10-K | 12" and "... | 13" count as the same line. Before choosing 20 we measured all 50 filings: real footers repeat 58 to 151 times per filing; the same shapes in real content appear at most twice. JPMorgan and J&J lay out their footers as one-row *tables*, so a "line" is a text item or a one-row table's cells joined; without that, JPM kept about 286 footer tables per filing.

Page numbers come from the **longest run of numbers counting up by one** (`page_chain`), because a table of contents also contains bare numbers ("Risk Factors 5") that are page *references*, not page footers. Those are removed but never used as pages.

### Tables stay whole

A table's meaning is in its rows and header: "2024 | 9.0%" means nothing without "Operating margin" and the year header. `table_pieces` keeps a table that fits as one chunk; otherwise it packs whole rows and repeats the header row in every piece. Tables are serialised by our own compact Markdown (`tables.py`): Docling's export was about 4x the tokens (2,573 vs 671 on one table we measured). P1.4 also fixed a column shift: a header row like "2025 | Change | 2024" has no label cell, so it now gets an empty first cell. On a real table from Apple's 2025 10-K (`tests/fixtures/chunk/aapl-2025-segment-table.json`):

```
|  | 2025 | Change | 2024 | Change | 2023 |
|---|---|---|---|---|---|
| Americas | $178,353 | 7% | $167,045 | 3% | $162,560 |
```

### The labelling rules (labels.py)

Measured first (P1.4 Part B): each Item's section length against the corpus median. Two kinds of anomaly appeared: **oversized** trailing sections (JPM Item 15 at 50-54x its median, XOM Item 16 at 119-145x) and **pointer stubs** (JPM Items 7, 7A, 8; XOM Items 7, 7A, 8; NVDA Item 8: 154 to 676 characters). Then the rules, applied in order:

1. **heading**: the Item heading above the text.
2. **text_fallback**: J&J 2021 and 2022 have no Item 8 *heading*, but the plain paragraph "Item 8. FINANCIAL STATEMENTS AND SUPPLEMENTARY DATA" sits exactly in the gap between the Item 7A and Item 9 headings. If exactly one such short line exists in the gap, Item 8 starts there.
3. **page_xref**: only inside an **oversized** section (at least 10x its Item's median *and* at least 100,000 characters; thresholds in `config/chunking.toml`). Each block is labelled by a page range the filing itself states in a pointer stub:

```python
match = PAGE_RANGE.search(text)
if match is None:
    continue  # a pointer by title only: not used (by-title mapping is rejected)
start, end = int(match.group(1)), int(match.group(2))
if start > end:
    reason = "start page after end page"
elif start not in pages or end not in pages:
    reason = "page not in the filing's recovered page sequence"
```

   When ranges overlap (JPM's Item 7A, "pages 133-142", lies inside Item 7's "pages 46-160"), the narrowest wins.
4. **unmapped**: everything else in an oversized section. `section`, `section_title` and `part` are null, and so is `section_evidence`. Content before the first Item is `front_matter`, also null but distinguishable.

**Bounded vs unbounded spans.** JPM says "appears on pages 46-160": a *bounded* span, both ends stated, checkable against the page numbers we recovered. Exxon says "Reference is made to the section entitled 'Market Risks'": an *unbounded* span. We can find where "Market Risks" starts, but nothing says where it ends. In XOM's Financial Section, after Market Risks come "Critical Accounting Estimates" and management's internal-control report, which a title rule would also label Item 7A. And in XOM 2025 the first "Market Risks" line is in the Financial Section's own contents list. So bounded spans are used and unbounded ones are not.

**Precision over coverage.** Rule (a), "everything oversized is unmapped", would leave 7,600 chunks unlabelled. With page cross-references, 4,834 of those get a label we can justify, and 2,288 stay unmapped (XOM's whole Financial Section and about 80 chunks per JPM filing: exhibit list, selected data, supplementary tables, glossary). We accept less coverage to keep every label right.

### Chunk identity and the cache (chunk.py)

```python
def chunk_key(accession_no: str, ordinal: int, text: str) -> str:
    payload = "\x1f".join([accession_no, str(ordinal), text]).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
```

The same filing, position and text always give the same key, so P1.5 can insert idempotently. The cache key covers everything that can change a chunk:

```python
return {
    "chunker_version": CHUNKER_VERSION,
    "footer_version": FOOTER_VERSION,
    "labels_version": LABELS_VERSION,
    "tables_version": TABLES_VERSION,
    "tokenizer_sha256": tok.pin.sha256,
    "config_sha256": sha256_bytes(config_file.read_bytes()),
}
```

plus the sha256 of the parsed JSON. (`labels_version` was added mid-task, after a rule change was silently served from cache; the cache was keyed on everything *except* the rules being changed.)

### Real output

The full run with the final code, from an empty chunk cache:

```
Filings: 50   Chunked now: 50   Cached (skipped): 0   Failed: 0
This run: 72.6 s   Peak memory: 915.0 MiB
Chunks: 22,624   Tokens: 6,654,077   per chunk min 1 / median 318 / p95 505 / max 512   over max: 0
By section_source: heading 14,235, page_xref 4,834, text_fallback 494, front_matter 773, unmapped 2,288
Tables: 8,504   Pointer chunks: 270   Split sentences: 23   Rows as text: 20   Without page: 0
Footer lines removed: 9,766   Paragraphs rejoined across pages: 1,414   Page cross-references used: 18, rejected: 0
```

Where JPMorgan's page-range labels start and stop, from `scripts/spot_check_chunks.py`:

```
- 2025 p132 [7/page_xref] ...' based on significant market moves and/or other risk events.'
    -> p133 [7A/page_xref] '| MARKET RISK MANAGEMENT |\n|---|'
- 2025 p161 [None/unmapped] ...'ice President and Chief Financial Officer\n\nFebruary 13, 2026'
    -> p162 [8/page_xref] 'Report of Independent Registered Public Accounting Firm\n\nTo the Board '
```

Every range in all five JPM years starts at its section heading and stops before the next one.

## 5. Why we did it this way

- **BGE-M3's own tokenizer through `tokenizers`, not `transformers`.** One 17 MB file and a Rust library, versus a deep-learning stack for a counting job. Pinned by commit and sha256 so the ruler can't drift.
- **512 tokens, no overlap.** 512 keeps 99.3% of paragraphs whole (paragraph p99 is 410 tokens). Ten retrieved chunks use at most 5,120 of the reader's 8,192-token context. Overlap protects against cuts in the middle of a thought; our cuts are at paragraph or sentence ends, and overlap would show the reader the same sentence twice and make citations ambiguous.
- **Measured thresholds.** The footer repeat count (20), the oversized threshold (10x and 100,000 characters) and the running-header decision (keep: 0.23% of tokens) all came from measuring the 50 filings first.
- **Rules that look at structure, never at the company.** No `if ticker == "JPM"`. The page-range rule would work for any filing that states ranges, and it is tested on a synthetic company.
- **Filing text is untrusted.** It shapes boundaries and labels only through fixed, versioned rules; the network is blocked for the whole run after the tokenizer loads.

## 6. Trade-offs

- **Coverage.** 2,288 chunks (10%) have no section. XOM's MD&A is retrievable but not with an Item filter. That's the price of zero invented labels.
- **One label per chunk.** JPM's Item 1C (cybersecurity) points to pages 146-149, the Operational Risk Management section, so those pages are labelled 1C rather than 7, although they also cover operational risk in general.
- **Page granularity.** A range works because JPM's sections start on new pages. A filing whose stated range starts mid-page would pull the previous section's tail in; we checked JPM's edges, and the rule would need re-checking for a new filer.
- **Running headers stay.** About 8% of chunks contain one; they cost 0.23% of tokens.
- **Small chunks.** 133 chunks have 3 tokens or fewer, mostly an Item whose whole text is "None.".
- When would we choose differently? With a corpus of 300+ filings, we'd add a cross-reference rule for bounded *title* spans (title start to the next same-level title) and test it on many filers; with a reader context larger than 8K we might go to 1,024-token chunks.

## 7. Impact

- P1.5 can load chunks with stable keys and real metadata. It must first add migration 0002: `chunks.section` becomes nullable, and the new columns are added (D-034).
- Phase 2 retrieval can filter by company, year, Item and Part, and know when a label came from a pointer (`page_xref`) rather than a heading.
- Before: parsed JSON with Item headings, 48/50 filings with all key Items as headings. After: 22,624 chunks, 0 over 512 tokens, every chunk with a page and a `section_source`, and the key-Item gaps handled: J&J's Item 8 via `text_fallback`, JPM's Items 7, 7A and 8 via `page_xref`; XOM's stay pointers, with their content unmapped.

## 8. Changes made

- New: `config/tokenizer.toml`, `config/chunking.toml`, `warden/ingest/tokenizer.py`, `warden/ingest/tables.py`, `warden/ingest/blocks.py`, `warden/ingest/labels.py`, `warden/ingest/chunk.py`, `scripts/spot_check_chunks.py`, `evals/datasets/corpus/chunk_report.json`.
- New tests: `tests/conftest.py`, `tests/test_tokenizer.py`, `tests/test_tables.py`, `tests/test_blocks.py`, `tests/test_labels.py`, `tests/test_chunk.py`, fixture `tests/fixtures/chunk/aapl-2025-segment-table.json` (74 tests).
- Changed: `warden/ingest/parse.py` (lock message: "parse or chunk run"), `tests/test_parse.py`, `scripts/tasks.ps1` and `Makefile` (`chunk`), `pyproject.toml`/`uv.lock` (`tokenizers==1.0.0`).
- Docs: DECISIONS D-026 to D-034, PROGRESS, system-design (chunk fields and labelling flow), architecture (Hugging Face trust boundary), AGENTS.md and CLAUDE.md (docs updated in every task's PR), COMMANDS.md section 22.
- New commands: `.\scripts\tasks.ps1 chunk`, `make chunk`, `uv run python scripts/spot_check_chunks.py`.

## 9. Try it yourself

```powershell
.\scripts\tasks.ps1 chunk
```
Expect `Chunked now: 50` the first time (about 75 s), then `Chunked now: 0   Cached (skipped): 50`.

```powershell
uv run python scripts/spot_check_chunks.py
```
Expect every JPM sample to say `inside=True` and every label edge to fall on a section heading.

```powershell
Get-Content evals\datasets\corpus\chunk_report.json -TotalCount 40
```
Expect the versions, the tokenizer pin, `max_tokens: 512`, `overlap_tokens: 0` and the corpus totals.

```powershell
uv run pytest tests/test_labels.py -q
```
Expect `28 passed`: every labelling rule, including the negative cases (one page only, a page outside the sequence, a range running backwards, a title-only pointer).

## 10. Common mistakes and debugging

- **A rule change "did nothing".** The cache served old chunks. Every rule module has a version in the cache key (`chunker-v1`, `footer-v1`, `labels-v1`, `tables-v2`); bump it when you change rules. We hit exactly this.
- **`AttributeError: 'tokenizers.Tokenizer' object has no attribute 'encode'`.** tokenizers 1.0 splits configuration from encoding: call `.compile()` first, then `encode(...)`.
- **`... has sha256 X, expected Y`.** The tokenizer file isn't the pinned one. Delete `data\models\BAAI--bge-m3` and run `chunk` online once.
- **Every table number appears twice.** Docling keeps rich table cells as child items; skip descendants of tables and pictures.
- **A chunk starts mid-sentence.** The filing split a paragraph at a page break (199 chunks before `join_continuations`, 9 after, all legitimate lower-case starts such as "iPhone").
- **`another parse or chunk run holds ...\.parse.lock`.** A parse or chunk run is running, or one crashed; delete the file if none is running.
- **`UnicodeEncodeError` printing chunk text in PowerShell.** Set `$env:PYTHONIOENCODING = "utf-8"`.

## 11. Interview questions

**Why not label a chunk with the nearest heading above it?** Because in integrated annual reports the nearest heading is wrong: JPMorgan's MD&A and financial statements sit after its Item 15 heading. A wrong label poisons filtered retrieval and citations, so we only label from a heading, a uniquely placed fallback line, or a page range the filing itself states, and leave the rest unmapped.

**Why 512 tokens and no overlap?** We measured first: 512 keeps 99.3% of paragraphs whole, and ten chunks fit the reader's 8K context with room for the answer. Overlap fixes cuts in the middle of a thought, but we only cut at paragraph or sentence ends, so overlap would just duplicate text in the top 10 and blur citations.

**How do you make re-ingestion idempotent?** The chunk key is a hash of the accession number, the chunk's position and its text, so the same input always gives the same key and an upsert can't create duplicates. The cache key covers the input hash, every rule version, the tokenizer hash and the config hash, so a rerun does no work, and a change redoes exactly what it affects.

## 12. Further reading

- Hugging Face Tokenizers documentation: https://huggingface.co/docs/tokenizers
- BGE-M3 paper, "M3-Embedding: Multi-Linguality, Multi-Functionality, Multi-Granularity Text Embeddings Through Self-Knowledge Distillation" (Chen et al., 2024): https://arxiv.org/abs/2402.03216
- SEC Form 10-K General Instructions (Item structure and incorporation by reference, General Instruction G): https://www.sec.gov/files/form10-k.pdf
- Docling documentation, DoclingDocument: https://docling-project.github.io/docling/concepts/docling_document/
