# 13 · Phase 1 · Loading chunks into Postgres: replace the set, fail closed

## 1. What we built

`python -m warden.ingest.load --tenant firm-a` (also `.\scripts\tasks.ps1 load`) puts the 50 chunked filings from P1.4 into Postgres: one row in `documents` per filing, one row in `chunks` per chunk, all for one tenant. To make that possible, **migration 0002** adds the P1.4 label columns to `chunks` and turns every labelling rule into a database **CHECK constraint**. The loader treats its own input files as untrusted. Each filing is loaded in **one transaction** that replaces the filing's whole chunk set, and a filing whose files haven't changed is **skipped**, so a rerun writes nothing.

The real run on 2026-12-20 loaded **50 of 50** filings, **22,624 chunks** and **6,654,077 tokens** in **12.2 s** with a peak of **85.3 MiB**. The rerun wrote **0** filings in **2.1 s**. `scripts/verify_load.py` found the database equal to `chunk_report.json` on all **7 of 7** checks.

| File | Job |
| --- | --- |
| `warden/db/migrations/versions/0002_chunk_labels.py` | New columns, CHECKs, `tenants.slug`, two indexes, guarded upgrade/downgrade |
| `config/tenants.toml` | The allowlist of tenant slugs (one synthetic tenant: `firm-a`) |
| `warden/ingest/load.py` | Validation, skip rule, per-document transaction, report, CLI |
| `scripts/verify_load.py` | Read-only checks of the database against `chunk_report.json` |

## 2. Why this

Phase 2 (retrieval) searches the database, not JSONL files: full-text search on `chunks.tsv`, vector search on `chunks.embedding`, and metadata filters such as "JPMorgan, 2024, Item 7". So the chunks have to be in Postgres, with their labels as real columns that SQL can filter on.

Two problems had to be solved first:

1. **The schema couldn't hold the data.** Migration 0001 declared `chunks.section text NOT NULL`, but 3,061 chunks (773 front matter and 2,288 unmapped) have no Item on purpose (tutorial 12). We couldn't put a fake value like `"unknown"` in that column, because that would be an invented label by another name.
2. **Loading has to be repeatable.** We'll rerun `chunk` and `load` many times (new rules, new tokenizer, new filings). Every rerun has to leave the database holding exactly what the chunker last produced, with no leftover rows, no duplicates and no half-loaded filing.

## 3. How it works under the hood

```mermaid
flowchart TD
    T{--tenant in config/tenants.toml?} -->|no| X2[exit 2, no connection]
    T -->|yes| L[parse lock, connect, find or create tenant row]
    L --> V{files valid?}
    V -->|no| R[rejected, nothing written]
    V -->|yes| S{same as stored?}
    S -->|yes| K[skipped, nothing written]
    S -->|no| TX[BEGIN; upsert document; DELETE its chunks; COPY new chunks; COMMIT]
    TX -->|any error| RB[ROLLBACK: rejected]
```

Step by step, for each filing in the manifest:

1. **Validate the files, before any write.** The raw filing's sha256 must equal the manifest's (the chunks must come from the filing we think they do). The `.meta.json` sidecar must say `chunker-v1`, and its chunk and token counts must match the JSONL. Every JSONL line must pass `ChunkLine`, a strict Pydantic model. Line *n* must have ordinal *n−1*, and the filing fields (accession number, CIK, company, ticker, year) must equal the manifest entry. A JSONL file that matches no manifest filing is rejected too.
2. **Compare with what's stored.** One plain `SELECT` reads the stored document row and its chunk count. If the metadata, raw sha256, `chunk_set_sha256` (the sha256 of the JSONL bytes), `chunker_version` and chunk count all match, the filing is skipped.
3. **Replace the set in one transaction.** Upsert the document by `(tenant_id, accession_no)`, delete all its chunks, `COPY` the new ones in and store the new `chunk_set_sha256`. If anything fails (a CHECK, a unique key, a dropped connection), Postgres rolls back the whole transaction: the document row keeps its old values and the old chunks are still there.
4. **Report and exit.** `data/reports/load_report.json` lists every filing as written, skipped or rejected (with the reason), plus totals, wall time, peak memory and table sizes. Any rejection makes the exit code 1.

**What a transaction gives you.** Postgres applies every statement between `BEGIN` and `COMMIT` together or not at all, and other sessions never see the in-between state. In our case, a reader can never find a filing whose old chunks have been deleted but whose new ones aren't in yet.

## 4. How we did it

**Migration 0002**, explicit SQL like 0001. The label rules become named constraints (`warden/db/migrations/versions/0002_chunk_labels.py`):

```sql
ADD CONSTRAINT chunks_section_null_iff_unlabelled CHECK (
    (section IS NULL) = (section_source IN ('front_matter', 'unmapped'))
),
ADD CONSTRAINT chunks_part_null_iff_section_null CHECK ((part IS NULL) = (section IS NULL)),
ADD CONSTRAINT chunks_part_valid CHECK (part IN ('I', 'II', 'III', 'IV')),
ADD CONSTRAINT chunks_section_evidence_rule CHECK (
    CASE WHEN section_source IN ('front_matter', 'unmapped') THEN section_evidence IS NULL
         ELSE section_evidence IS NOT NULL
              AND char_length(section_evidence) BETWEEN 1 AND 200
    END
),
ADD CONSTRAINT chunks_page_positive CHECK (page > 0),
-- Per document, not global: the same filing may be loaded for two tenants (Phase 3).
ADD CONSTRAINT chunks_document_chunk_key_key UNIQUE (document_id, chunk_key)
```

The trick `(a IS NULL) = (condition)` is how you write "exactly when" in SQL: both sides are booleans, and the CHECK fails whenever they disagree.

The migration also adds `documents.chunk_set_sha256` and `chunker_version` (set together or not at all), `tenants.slug` (0001 only had a display name), and two indexes for Phase 2's filters: `documents (tenant_id, company, year)` and `chunks (tenant_id, document_id)`. It doesn't add the HNSW or GIN search indexes, which 0001 already deferred to Phase 2.

Both directions refuse to lose data. Upgrade refuses a database that already has tenants, because the new `NOT NULL` columns have no honest value for old rows. Downgrade refuses while any chunk has a NULL section, because 0001 can't hold such a row:

```python
def refuse_if_rows(table: str) -> None:
    """Upgrade adds NOT NULL columns with no honest default: only an empty table qualifies."""
    has_rows = op.get_bind().execute(text(f"SELECT EXISTS (SELECT 1 FROM {table})")).scalar()
    if has_rows:
        raise RuntimeError(...)
```

**The strict line model** (`warden/ingest/load.py`). `strict=True` means a JSON string `"9"` is *not* accepted as the integer 9, and `extra="forbid"` means an unknown field is an error:

```python
class ChunkLine(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    ...
    page: int = Field(gt=0)
    token_count: int = Field(ge=1, le=MAX_TOKENS)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        unlabelled = self.section_source in UNLABELLED
        if (self.section is None) != unlabelled:
            raise ValueError(f"section must be null exactly when section_source is {UNLABELLED}")
        ...
        if self.chunk_key != chunk_key(self.accession_no, self.ordinal, self.text):
            raise ValueError("chunk_key is not sha256(accession_no, ordinal, text)")
        return self
```

A rejection reason names the field, never the value: `first_error` calls `exc.errors(include_input=False)`, so a chunk's text (untrusted filing content) never ends up in our logs or report.

**The transaction** uses an autocommit connection plus an explicit `conn.transaction()` block. Rows go in with `COPY`, the fastest bulk path in Postgres, through psycopg's `write_row`. psycopg encodes every value itself, so there's no SQL text built from data:

```python
with conn.transaction():
    row = conn.execute(UPSERT_DOCUMENT, (...)).fetchone()
    document_id = row[0]
    conn.execute(
        "DELETE FROM chunks WHERE document_id = %s AND tenant_id = %s",
        (document_id, tenant_id),
    )
    with conn.cursor() as cur, cur.copy(COPY_CHUNKS) as copy:
        for line in doc.lines:
            copy.write_row((document_id, tenant_id, line.chunk_key, ...))
```

**The skip check** is a plain `SELECT`. We don't use `SELECT ... FOR UPDATE` here: a row lock in Postgres writes the locker's transaction id into the row's header, which would count as a write. The run already holds the parse lock (shared with `parse` and `chunk`), so no second loader can race us.

**The tenant** comes only from the flag, and is checked before any connection exists:

```python
tenant = allowed_tenant(args.tenant, tenants_file)  # raises TenantNotAllowedError
```

**Tests.** There are 46 unit tests in `tests/test_load.py` and 49 database tests in `tests/integration/test_migrations.py` and `tests/integration/test_load_live.py`, all in a throwaway database. `tests/load_fixture.py` builds a tiny fictional corpus (raw file, manifest, JSONL, sidecar) laid out exactly like `data/`. The test that proves the rollback deliberately slips a bad row past Pydantic with `model_construct`. The database's `chunks_page_positive` CHECK then fails *after* the upsert and the delete have already run, and the test asserts every row's `(id, xmin)` is unchanged.

## 5. Why we did it this way

- **Replace the set, not upsert per row.** A chunk's key includes its ordinal (D-033), so one paragraph added near the top of a filing changes every later key. A per-row upsert would insert the new keys and leave all the old ones behind; you'd need a second "delete what wasn't in this run" pass, and a crash between the two passes leaves a mix of both versions. Deleting and inserting the whole set inside one transaction is simpler, and it's correct by construction.
- **One transaction per document, not one for the whole corpus.** One bad filing shouldn't block 49 good ones, and a 12-second transaction over 22,624 rows would hold its locks the whole time. A filing is the natural unit: it's what the chunker produces and what the report counts.
- **CHECKs in the database as well as Pydantic.** Pydantic only protects the code path that uses it. A manual `INSERT` in psql, a future script or a bug in the loader all skip it, but they can't skip the database. The two layers also fail differently: Pydantic gives a readable reason before anything touches the database, and the CHECK is the guarantee that holds no matter who writes.
- **Fail closed.** A loader that skips bad files silently ends up with a corpus that's quietly missing filings, and then a retrieval eval would blame the retriever. Exit code 1 with a named reason forces a decision.
- **Why no RLS yet.** Row-Level Security policies don't apply to a table's owner, and today everything (Alembic, the loader) connects as the owner. Policies would exist but test nothing. They arrive in Phase 3 together with a non-owner app role and the isolation tests (D-038). Until then, tenant separation rests on the composite foreign key (a chunk's tenant must be its document's tenant) and the allowlist.
- **`UNIQUE (document_id, chunk_key)`, not global.** If the second firm in Phase 3 gets the same filings, the same chunk keys will appear under two documents. That layout is still an open decision (D-037), so the schema allows both options.

## 6. Trade-offs

- **Gained:** reruns are free (2.1 s, zero writes); a filing in the database is always exactly one chunker output; bad input is refused with a reason; label rules hold even for writers we haven't written yet.
- **Gave up:** a one-character change rewrites a whole filing (about 450 rows, well under a second). Every run re-hashes the 248.3 MiB of raw filings. The rules live in two places (Pydantic and SQL) and must change together; the tests pin both.
- **When we'd choose differently:** with millions of chunks per document, or a live index that's expensive to rewrite, we'd diff by `chunk_key` (insert new keys, delete missing ones) inside the same transaction instead of rewriting everything.

## 7. Impact

Before P1.5, the chunks existed only as JSONL files. Now, for tenant `firm-a`:

- 50 documents, 22,624 chunks, 6,654,077 tokens, matching `chunk_report.json` per filing and per `section_source`;
- 0 chunks with a NULL `tsv` (the generated full-text column is filled for every row), 0 orphan chunks;
- table sizes on disk (`pg_total_relation_size`, which includes TOAST and indexes): documents 139,264 bytes, chunks 58,736,640 bytes (56.0 MiB).

Phase 2 can now embed `chunks.text` into `chunks.embedding`, build the HNSW and GIN indexes, and filter by company, year and section in SQL. A first full-text query already works: for "goodwill impairment" in Microsoft's 2024 10-K, the top 3 chunks come from Item 8 (page 78, a goodwill table that mentions $51.0 billion related to Activision Blizzard), Item 1A (page 22, the goodwill impairment risk factor) and Item 7 (page 52, goodwill allocation to reporting units). That's a sanity check, not an eval.

## 8. Changes made

- New: `warden/db/migrations/versions/0002_chunk_labels.py`, `warden/ingest/load.py`, `config/tenants.toml`, `scripts/verify_load.py`, `tests/load_fixture.py`, `tests/test_load.py`, `tests/integration/test_load_live.py`.
- Changed:
  - `tests/integration/conftest.py`: shared `throwaway_database()`, `connect_db`, `alembic_config`.
  - `tests/integration/test_migrations.py`: revision 0002, new columns, every CHECK, cascade, guarded upgrade and downgrade.
  - `warden/ingest/parse.py`: the lock message now names load runs.
  - `tests/test_parse.py`: the lock-message test follows the new wording.
  - `scripts/tasks.ps1` and `Makefile`: the `load` task.
- Docs: DECISIONS D-035 to D-039, PROGRESS, system-design 3 and 3.2, architecture's trust-boundary table, COMMANDS.md section 23 (Daily use is now 24).
- New commands: `.\scripts\tasks.ps1 load` (or `make load TENANT=firm-a`), `uv run python scripts/verify_load.py`.

## 9. Try it yourself

```powershell
.\scripts\tasks.ps1 up
.\scripts\tasks.ps1 migrate
```
Expect `Running upgrade 0001 -> 0002` the first time (nothing to do afterwards).

```powershell
.\scripts\tasks.ps1 load
```
Expect `50 filings: 50 written, 0 skipped, 0 rejected` the first time and `0 written, 50 skipped, 0 rejected` after that.

```powershell
uv run python scripts/verify_load.py
```
Expect `7/7 checks match chunk_report.json`, write counters `chunks inserted 22,624 updated 0 deleted 0` that don't change when you run `load` again, and three goodwill chunks from Items 8, 1A and 7.

```powershell
.\scripts\tasks.ps1 load --tenant firm-z
```
Expect `ERROR: tenant 'firm-z' is not in tenants.toml; allowed: firm-a` and exit code 2, with no database connection made.

## 10. Common mistakes and debugging

- **`upgrade 0002 refused: table tenants already has rows`.** You're migrating a database that already has data loaded under 0001. Empty it on purpose (for example `DELETE FROM documents; DELETE FROM tenants;`), migrate, then run `load`.
- **`downgrade 0002 refused: N chunk(s) have a NULL section`.** Working as designed: 0001 can't store those rows. Delete the documents on purpose if you really want to go back.
- **`REJECTED ... line 3: token_count: Input should be less than or equal to 512`** (or any `line N:` reason). The JSONL doesn't match what the chunker writes. Rerun `.\scripts\tasks.ps1 chunk`; if it persists, the chunker has a bug.
- **`chunk file made by 'chunker-v0', this loader expects 'chunker-v1'`.** Stale chunks: run `chunk` first.
- **`raw filing sha256 does not match the manifest`.** The file in `data\raw` was edited or corrupted. Run `.\scripts\tasks.ps1 download` to re-verify it.
- **`another parse, chunk or load run holds ...\.parse.lock`.** Another run is going. If none is, a crash left the file behind: delete it and rerun.
- **A CheckViolation names the constraint, not the row.** The loader prints only the constraint name: Postgres puts the full row in its DETAIL, and that's filing text. Find the row with the constraint name and the filing's chunk file.
- **Test modules with the same basename.** The repo's tests have no `__init__.py`, so `tests/test_load.py` and `tests/integration/test_load.py` clashed ("import file mismatch"). The integration file is called `test_load_live.py`.

## 11. Interview questions

**Why do you delete and re-insert a document's chunks instead of upserting each chunk?**
Our chunk IDs include the chunk's position, so re-chunking a filing changes many IDs at once. A per-row upsert would leave the old rows behind and need a second cleanup pass, and a crash between the two leaves a mix of versions. Doing delete plus `COPY` in one transaction per document means the database only ever holds one complete chunker output per filing.

**You validate with Pydantic. Why put CHECK constraints in the database too?**
Pydantic protects one code path. The database protects every writer: a psql session, a future script, a bug in the loader. We also test the database layer directly, by smuggling a bad row past Pydantic and checking that the CHECK rejects it and the whole transaction rolls back.

**How do you know a rerun really writes nothing?**
Two ways. The integration test snapshots every row's `id` and `xmin` (the id of the transaction that last wrote the row) before and after the rerun, and they're equal. On the real corpus, Postgres' `pg_stat_user_tables` counters still show only the first run's 22,624 chunk inserts, with zero updates and deletes after two reruns. Using a plain `SELECT` for the comparison matters: `SELECT ... FOR UPDATE` would have written lock information into each row.

**Why isn't Row-Level Security on yet?**
RLS doesn't apply to a table's owner, and everything connects as the owner today. Turning it on now would give false confidence. Phase 3 adds a non-owner app role, the policies and the tests that one tenant can't read another's rows. Until then, the composite foreign key keeps each chunk in its document's tenant.

## 12. Further reading

- PostgreSQL documentation: [Constraints (CHECK, UNIQUE, foreign keys)](https://www.postgresql.org/docs/16/ddl-constraints.html)
- PostgreSQL documentation: [COPY](https://www.postgresql.org/docs/16/sql-copy.html) and psycopg 3: [Using COPY TO and COPY FROM](https://www.psycopg.org/psycopg3/docs/basic/copy.html)
- psycopg 3: [Transactions management](https://www.psycopg.org/psycopg3/docs/basic/transactions.html)
- Pydantic: [Strict mode](https://docs.pydantic.dev/latest/concepts/strict_mode/)
