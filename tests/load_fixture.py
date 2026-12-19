"""A tiny synthetic corpus for the loader's tests: raw files, a manifest, chunk JSONL and sidecars.

Everything is fictional (EXAMPLE CORP, CIK 0000999999) and written under a pytest tmp_path,
laid out exactly like data/: raw/<cik>/<accession>/<doc>, chunks/<cik>/<accession>.jsonl.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from warden.ingest.blocks import chunk_key
from warden.ingest.chunk import CHUNKER_VERSION, output_path
from warden.ingest.edgar import Manifest, ManifestEntry, document_url, fiscal_year, raw_path

CIK = "0000999999"
TENANTS_TOML = '[[tenant]]\nslug = "firm-a"\nname = "Firm A (synthetic tenant)"\n'

# (section, section_title, part, section_source, section_evidence, text)
LABELS: list[tuple[str | None, str | None, str | None, str, str | None, str]] = [
    (None, None, None, "front_matter", None, "FORM 10-K annual report of Example Corp."),
    ("1A", "Risk Factors", "I", "heading", "Item 1A. Risk Factors", "Supply may be disrupted."),
    ("7", "Management's Discussion", "II", "heading", "Item 7. MD&A", "Revenue grew this year."),
    (
        "8",
        "Financial Statements",
        "II",
        "page_xref",
        "Financial Statements ... pages 40-80",
        "Goodwill impairment testing found no impairment of goodwill.",
    ),
    (None, None, None, "unmapped", None, "Exhibit index and signatures."),
]


@dataclass(frozen=True)
class Corpus:
    root: Path
    manifest_file: Path
    chunks_dir: Path
    raw_dir: Path
    tenants_file: Path
    lock_dir: Path
    report_file: Path
    entries: list[ManifestEntry]

    def paths(self) -> dict[str, Path]:
        """Keyword arguments for warden.ingest.load.main."""
        return {
            "tenants_file": self.tenants_file,
            "manifest_file": self.manifest_file,
            "chunks_dir": self.chunks_dir,
            "raw_dir": self.raw_dir,
            "lock_dir": self.lock_dir,
            "report_file": self.report_file,
        }


def make_entry(raw_dir: Path, accession: str, ticker: str = "EXMP") -> ManifestEntry:
    name = "exmp-10k.htm"
    body = f"<html><body>Example 10-K {accession}</body></html>".encode()
    path = raw_path(raw_dir, CIK, accession, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    report_date = date(2025, 12, 31)
    return ManifestEntry(
        company="EXAMPLE CORP",
        ticker=ticker,
        cik=CIK,
        year=fiscal_year(report_date),
        report_date=report_date,
        filing_date=date(2026, 2, 1),
        form="10-K",
        accession_no=accession,
        primary_document=name,
        source_url=document_url(CIK, accession, name),
        sha256=hashlib.sha256(body).hexdigest(),
        bytes=len(body),
        downloaded_at=datetime(2026, 12, 20, tzinfo=UTC),
    )


def rekey(line: dict[str, Any]) -> dict[str, Any]:
    """Recompute chunk_key after changing ordinal or text (as the chunker would)."""
    line["chunk_key"] = chunk_key(line["accession_no"], line["ordinal"], line["text"])
    return line


def make_lines(entry: ManifestEntry, prefix: str = "") -> list[dict[str, Any]]:
    lines = []
    for ordinal, (section, title, part, source, evidence, text) in enumerate(LABELS):
        body = prefix + text
        lines.append(
            rekey(
                {
                    "chunk_key": "",
                    "accession_no": entry.accession_no,
                    "ordinal": ordinal,
                    "company": entry.company,
                    "ticker": entry.ticker,
                    "cik": entry.cik,
                    "year": entry.year,
                    "section": section,
                    "section_title": title,
                    "part": part,
                    "section_source": source,
                    "section_evidence": evidence,
                    "is_table": False,
                    "is_pointer": False,
                    "split_sentence": False,
                    "row_as_text": False,
                    "page": ordinal + 1,
                    "token_count": len(body.split()),
                    "text": body,
                }
            )
        )
    return lines


def write_chunks(
    chunks_dir: Path,
    entry: ManifestEntry,
    lines: list[dict[str, Any]],
    chunker_version: str = CHUNKER_VERSION,
) -> None:
    jsonl, meta = output_path(chunks_dir, entry)
    jsonl.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines)
    jsonl.write_bytes(body.encode("utf-8"))
    sidecar = {
        "cache_key": {"chunker_version": chunker_version},
        "report": {
            "chunks": len(lines),
            "tokens": sum(int(line.get("token_count", 0)) for line in lines),
        },
    }
    meta.write_text(json.dumps(sidecar), encoding="utf-8")


def make_corpus(root: Path, filings: int = 2) -> Corpus:
    raw_dir, chunks_dir = root / "raw", root / "chunks"
    entries = [make_entry(raw_dir, f"{CIK}-25-{n:06d}") for n in range(1, filings + 1)]
    for entry in entries:
        write_chunks(chunks_dir, entry, make_lines(entry))
    manifest_file = root / "edgar_manifest.json"
    manifest_file.write_text(Manifest(filings=entries).model_dump_json(), encoding="utf-8")
    tenants_file = root / "tenants.toml"
    tenants_file.write_text(TENANTS_TOML, encoding="utf-8")
    return Corpus(
        root=root,
        manifest_file=manifest_file,
        chunks_dir=chunks_dir,
        raw_dir=raw_dir,
        tenants_file=tenants_file,
        lock_dir=root / "lock",
        report_file=root / "reports" / "load_report.json",
        entries=entries,
    )
