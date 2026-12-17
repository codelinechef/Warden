# 09 · Phase 1 · Core schema and Alembic migrations

## 1. What we built

Warden's database now has a versioned, reversible schema. Alembic 1.20.1 (on SQLAlchemy 2.1.10 and the psycopg 3 driver we already had) runs migrations stored in `warden/db/migrations/`. The first one, `0001_core_schema.py`, creates three tables in plain SQL:
- `tenants`: one row per customer firm.
- `documents`: one row per 10-K filing, unique per tenant by file hash and by SEC accession number.
- `chunks`: pieces of a filing, each with an automatic full-text vector (`tsv`) and an empty slot for a 1024-number embedding.

`./scripts/tasks.ps1 migrate` (or `make migrate`) applies it. The connection URL is built from `.env` by `warden/db/settings.py`, never stored in a committed file. An integration test migrates a throwaway database up, down and up again, then proves the constraints really reject bad data.

Not in this task, on purpose: ingestion code (P1.2 onwards), search indexes (HNSW and GIN, Phase 2), and Row-Level Security (Phase 3).

## 2. Why this

Phase 1 ingests 50 EDGAR 10-K filings. Before any code downloads or chunks a filing, the data needs somewhere to land, and that place has to be right from day one:
- **Ingestion must be idempotent.** Re-running a download after a crash must not create duplicate filings. Only the database can guarantee that under concurrency, with a `UNIQUE` constraint.
- **Tenant isolation starts in the schema.** Warden is multi-tenant (two synthetic firms). If a chunk could ever carry the wrong `tenant_id`, Phase 3's RLS would filter on a wrong value and leak data. That has to be impossible, not merely unlikely.
- **Schema will keep changing.** Phases 2–5 add indexes, teams, users, runs, approvals and the audit log. Tutorial 02 already warned that init scripts run only once, on an empty volume: *"From Phase 1 on, schema changes belong in migrations."*

## 3. How it works under the hood

### Migrations vs init scripts vs `create_all`

| | Init script (`config/postgres/init/`) | `metadata.create_all()` | Migrations (Alembic) |
| --- | --- | --- | --- |
| When it runs | Once, only when the data volume is empty | Every time you call it | When you run `upgrade` |
| Changes an existing table? | Never (it doesn't run again) | No: only creates missing tables | Yes: `ALTER`, `DROP`, data fixes |
| Knows what's already applied? | No | No | Yes: `alembic_version` table |
| Undo | Wipe the volume | None | `downgrade()` |

So the init script keeps one job, creating the `vector` extension before anything else, and everything after that is a migration.

### What Alembic does when you run `migrate`

```mermaid
flowchart LR
    A["tasks.ps1 migrate"] --> B["alembic upgrade head"]
    B --> C["alembic.ini: where the scripts are"]
    B --> D["env.py: build URL from env/.env"]
    D --> E[("Postgres")]
    E --> F{"alembic_version row?"}
    F -->|none| G["run 0001 upgrade()"]
    F -->|"0001 = head"| H["nothing to do"]
    G --> I["write 0001 into alembic_version, COMMIT"]
```

1. `alembic.ini` says where the scripts are: `script_location = %(here)s/warden/db/migrations`.
2. Alembic loads `env.py`, which builds the URL and opens one connection.
3. Each file in `versions/` declares `revision` and `down_revision`. That chain (here just `None → 0001`) gives the order.
4. Alembic reads `alembic_version` (it creates the table on first run), works out which revisions are missing, and runs their `upgrade()` in order.
5. Postgres has **transactional DDL**: `CREATE TABLE` can be rolled back. With `transaction_per_migration=True`, each revision commits on its own, so a failure halfway leaves the database exactly at the previous revision.

### The schema, column by column

**UUID primary keys** (`id uuid PRIMARY KEY DEFAULT gen_random_uuid()`). `gen_random_uuid()` is built into Postgres 13+. UUIDs instead of `serial` integers because:
- any process can create an ID without asking the database first (useful when ingestion builds a document and its chunks in memory);
- IDs don't reveal row counts or invite guessing "document 41, 42, 43…" across tenants;
- rows from two databases or environments never collide.

The price is 16 bytes instead of 4–8, and random inserts into the primary-key index. That's irrelevant at our scale (thousands of chunks).

**The composite foreign key** is the most important line in this migration:

```sql
-- warden/db/migrations/versions/0001_core_schema.py (documents)
CONSTRAINT documents_id_tenant_key UNIQUE (id, tenant_id)
-- (chunks)
CONSTRAINT chunks_document_tenant_fkey FOREIGN KEY (document_id, tenant_id)
    REFERENCES documents (id, tenant_id) ON DELETE CASCADE,
```

A plain `document_id REFERENCES documents(id)` would only check that the document exists. With the pair, Postgres checks that a document exists *with this id AND this tenant*. A chunk claiming Firm B for a Firm A document is rejected. Why that matters for Phase 3: RLS policies on `chunks` will say "only rows where `tenant_id` = the session's tenant". That's a fast check on the row itself, with no join to `documents`. It's only safe because the database guarantees `chunks.tenant_id` is never wrong. A foreign key needs a unique target, which is why `documents` gets `UNIQUE (id, tenant_id)` even though `id` alone is already unique. `ON DELETE CASCADE`: deleting a document deletes its chunks.

**Idempotent ingestion:** `UNIQUE (tenant_id, sha256)` (same file bytes) and `UNIQUE (tenant_id, accession_no)` (same SEC filing, even if re-downloaded with different bytes). Ingestion in P1.2+ can use `INSERT … ON CONFLICT DO NOTHING` and simply skip duplicates. Both are per tenant: two firms may hold the same public filing.

**A generated `tsvector` column:**

```sql
tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
```

A `tsvector` is text turned into a sorted list of normalised words ("lexemes") with positions. Postgres computes it from `text` on every insert and update and stores it. Application code can't forget it or let it go stale, and can't write it at all. Real output from this task:

```
to_tsvector | 'demand':7 'grew':2 'revenu':1 'servic':6 'strong':5
```

Note what happened: stop words (`because`, `of`) are gone, and words are *stemmed* (`revenue` → `revenu`). Phase 2 adds a GIN index on `tsv` for the BM25-style keyword search.

**`embedding vector(1024)`, nullable.** pgvector's type with a fixed dimension: inserting 3 numbers fails. It's NULL for now because Phase 1 only stores chunks; Phase 2 chooses and runs the embedding model, then fills the column. A `NOT NULL` would force us to invent fake vectors today.

**Checks** keep bad data out at the door: `cik ~ '^[0-9]{10}$'` (SEC company IDs, always 10 digits zero-padded), `form = '10-K'` (widened if other forms ever arrive), `token_count > 0`.

### Who connects, and why it will change

Today Alembic and the tests connect as `POSTGRES_USER`, the superuser that owns the tables. A table owner (and a superuser) **bypasses RLS** unless the table is forced. So in Phase 3 the app will connect as a separate role that owns nothing and only has `SELECT/INSERT/…` grants, and RLS will always apply to it. Migrations will keep running as the owner. That split is already in `docs/architecture.md`: *"RLS with session user and tenant; app role is not table owner"*. Until Phase 3 there's no RLS at all, so this is fine, but don't build anything that assumes the app is the owner.

## 4. How we did it

1. **Read the docs** (system-design section 3 "Data model", architecture trust boundaries, D-004 "Postgres for vectors, text search and permissions", tutorial 02 on init scripts).
2. **Dependencies.** Checked PyPI on 2026-12-13: alembic **1.20.1** (2026-10-22) and SQLAlchemy **2.1.10** (2026-12-04) are the current stable releases and support Python 3.12. `uv add "alembic>=1.20.1" "sqlalchemy>=2.1.10"`. SQLAlchemy 2.1 needed no extra driver: the URL scheme `postgresql+psycopg` uses psycopg 3, already a dependency since tutorial 02.
3. **Connection settings** in `warden/db/settings.py`. Environment wins over `.env`, empty counts as unset, and missing keys are named but values never printed:

   ```python
   # warden/db/settings.py
   return URL.create(
       DRIVER,
       username=settings["POSTGRES_USER"],
       password=settings["POSTGRES_PASSWORD"],
       host=settings.get("POSTGRES_HOST") or DEFAULT_HOST,
       port=int(port),
       database=database or settings["POSTGRES_DB"],
   )
   ```

   `URL.create` escapes characters like `@` or `/` in a password. Formatting `f"postgresql://{user}:{pw}@…"` by hand breaks on them. `str(url)` shows the password as `***`. The new optional names `POSTGRES_HOST` and `POSTGRES_PORT` went into `.env.example`, empty (defaults 127.0.0.1 and 5432).
4. **Alembic layout.** `alembic.ini` at the root has no `sqlalchemy.url` line. `warden/db/migrations/env.py` takes the URL from `config.attributes["url"]` (tests) or `database_url()`:

   ```python
   # warden/db/migrations/env.py
   def target_url() -> URL:
       url = config.attributes.get("url")
       return url if url is not None else database_url()
   ```

   There's no `target_metadata`: we write SQL by hand, so Alembic's autogenerate is off. `script.py.mako` (the template for new revisions) uses modern type hints so new files pass ruff. `file_template = %%(rev)s_%%(slug)s` keeps names like `0001_core_schema.py`.
5. **Migration 0001** with `op.execute()` and three SQL strings; `downgrade()` drops `chunks`, `documents`, `tenants` in that order. Reviewed it without a database first: `uv run alembic upgrade head --sql` printed the full SQL.
6. **Task runner:** `migrate` in `scripts/tasks.ps1` and the `Makefile`.
7. **Tests.**
   - `tests/test_db_settings.py`: 7 unit tests (defaults, escaping, masking, missing keys, env-over-.env).
   - `tests/integration/test_migrations.py`: 6 tests on a throwaway database:

   ```python
   # tests/integration/test_migrations.py (fixture, shortened)
   dbname = f"warden_test_{uuid.uuid4().hex[:12]}"
   assert dbname != env["POSTGRES_DB"]  # never the real database
   ...CREATE DATABASE...
   try:
       conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
       command.upgrade(cfg, "head")
       command.downgrade(cfg, "base")   # ...and assert no tables are left
       command.upgrade(cfg, "head")
       yield env, dbname
   finally:
       admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)")...)
   ```

   Each test runs in a transaction that's rolled back, so tests don't see each other's rows.
8. **Ran it for real:** `up`, `migrate`, `alembic current`, `\d chunks`, lint, unit tests, integration tests, pre-commit.
9. **Updated `docs/system-design.md` section 3**: `accession_no` wasn't in the `documents` row; it is now, with a note on the two unique keys. Nothing else in `docs/` changed.

## 5. Why we did it this way

| Choice | Alternative | Why not |
| --- | --- | --- |
| Alembic | Raw numbered `.sql` files run by a script; yoyo; Flyway (JVM) | We'd rebuild version tracking and ordering ourselves; Flyway adds Java; Alembic is the Python standard and pairs with SQLAlchemy |
| Explicit SQL in migrations | SQLAlchemy models + autogenerate | Autogenerate hides the real DDL, misses things like generated columns and pgvector types without extra plugins, and needs a review anyway. Plain SQL is exactly what runs |
| URL built in `env.py` | `sqlalchemy.url` in `alembic.ini` | The file is committed: a password there would leak |
| Migrations in `warden/db/` | Top-level `migrations/` | Ships with the package the API will import; `db/` is a new folder, nothing in the build plan's layout moves |
| Composite FK for tenant | App-level check in ingestion code | Code can have bugs or be bypassed; the constraint holds for every writer, including a manual `psql` session |
| Throwaway test database | Test against `POSTGRES_DB`, or TEMP tables | Migrations create real tables and `alembic_version`; the real DB must stay untouched. TEMP tables can't test migrations |
| `vector` extension in the init script | `CREATE EXTENSION` inside migration 0001 | Creating extensions needs superuser rights. Later the migration role may not have them, and the init script already guarantees it on every fresh volume |

## 6. Trade-offs

- **Gained:** reproducible schema (`upgrade head` on any empty database gives the same result), a tested way back (`downgrade`), duplicate-proof ingestion, and tenant consistency enforced by Postgres.
- **Gave up:**
  - Hand-written SQL means no Python model classes yet. Code will write SQL with psycopg; we can add SQLAlchemy Core tables later if it gets repetitive.
  - Every schema change now needs a new revision file, even a small one. Never edit `0001` once it has run anywhere: write `0002`.
  - Downgrades lose data: dropping a table drops its rows. They're for development, not for undoing a bad day in production.
  - The extension lives outside the migration chain, so a brand-new database needs `CREATE EXTENSION vector` first (the test does this).
- **When we'd choose differently:** a team with many model classes might prefer autogenerate plus review; a polyglot shop might use Flyway or Atlas.

## 7. Impact

- **Enables P1.2+:** the downloader and chunker can insert straight into `documents` and `chunks`, and re-runs are safe.
- **Enables Phase 2:** `tsv` is filled already and `embedding` has the right shape, so Phase 2 only adds the embedder and two indexes (one migration).
- **Enables Phase 3:** every row that needs tenant filtering carries a `tenant_id` the database guarantees.
- **Tests:** unit tests 81 → 88; free integration tests 14 → 20, all passing.

## 8. Changes made

Created:
- `alembic.ini`
- `warden/db/__init__.py`, `warden/db/settings.py`
- `warden/db/migrations/env.py`, `warden/db/migrations/script.py.mako`
- `warden/db/migrations/versions/0001_core_schema.py`
- `tests/test_db_settings.py`, `tests/integration/test_migrations.py`
- `tutorial/09-phase1-schema-migrations.md`

Changed:
- `pyproject.toml`, `uv.lock`: `alembic>=1.20.1`, `sqlalchemy>=2.1.10` (plus mako and markupsafe, Alembic's template engine)
- `.env.example`: `POSTGRES_HOST=`, `POSTGRES_PORT=` (optional, empty)
- `scripts/tasks.ps1`, `Makefile`: `migrate`
- `docs/system-design.md`: `accession_no` in section 3
- `COMMANDS.md` (section 19, Daily use), `tutorial/README.md`

New commands: `.\scripts\tasks.ps1 migrate`, `make migrate`, `uv run alembic current`, `uv run alembic upgrade head --sql`.

## 9. Try it yourself

```powershell
.\scripts\tasks.ps1 up
.\scripts\tasks.ps1 migrate
```
First time: `INFO  [alembic.runtime.migration] Running upgrade  -> 0001, Core schema: tenants, documents, chunks.` Run `migrate` again: no "Running upgrade" line, because there's nothing to do.

```powershell
uv run alembic current
```
Expect `0001 (head)`.

```powershell
'\d chunks' | docker compose exec -T postgres sh -c 'psql -U $POSTGRES_USER -d $POSTGRES_DB'
```
Expect (real output, trimmed):
```
 tsv         | tsvector     |           |          | generated always as (to_tsvector('english'::regconfig, text)) stored
 embedding   | vector(1024) |           |          |
Foreign-key constraints:
    "chunks_document_tenant_fkey" FOREIGN KEY (document_id, tenant_id) REFERENCES documents(id, tenant_id) ON DELETE CASCADE
```

```powershell
uv run pytest -m integration tests/integration/test_migrations.py
```
Expect `6 passed`. Try breaking it: in `0001_core_schema.py` change the chunks foreign key to `FOREIGN KEY (document_id) REFERENCES documents (id)` and rerun. `test_chunk_cannot_belong_to_another_tenant_than_its_document` fails, because nothing stops the cross-tenant chunk any more. Undo the change afterwards.

```powershell
uv run alembic upgrade head --sql
```
Prints every statement without touching any database.

## 10. Common mistakes and debugging

- **`DatabaseSettingsError: missing or empty (environment or .env): POSTGRES_PASSWORD`.** Run from the repo root with a filled `.env`, or set the variable in the shell.
- **`type "vector" does not exist` during upgrade.** The database never got the extension. This happens on a database created by hand, or on a volume created before the init script existed. Run `CREATE EXTENSION IF NOT EXISTS vector;` as the superuser, then migrate again.
- **`relation "tenants" already exists`.** Tables were created outside Alembic, so `alembic_version` doesn't know about them. On a dev database, drop them and migrate. Never "fix" it with `alembic stamp head` unless you've checked the tables match the migration exactly.
- **Editing `0001` after it has run.** Alembic sees `0001` as already applied and won't rerun it, so your edit silently does nothing on existing databases. Write `0002`.
- **We hit:** a test searched `revenues & grow` and didn't match the text "Revenue grew". The English stemmer cuts suffixes; it doesn't know irregular verbs, so `grew` stays `grew` (see the real tsvector above). The schema was right; the query was wrong. Searching `demands` matches `demand`.
- **We hit:** `from .conftest import …` failed with *"attempted relative import with no known parent package"*. `tests/integration/` has no `__init__.py`, so pytest puts that folder on `sys.path`: write `from conftest import …`.
- **We hit (PowerShell 5.1):**
  - Piping `.\scripts\tasks.ps1 up 2>&1` turned Docker's progress output on stderr into a `NativeCommandError` and stopped the script. Run it without `2>&1`.
  - `docker compose exec … sh -c 'psql … -c "\dt"'` arrived as `dt`, because nested quotes in native arguments get mangled. Send the SQL on stdin instead: `'\dt' | docker compose exec -T postgres sh -c '…'`.
  - `Set-Content -Encoding utf8` writes a byte-order mark at the start of the file. Use an editor or Python to write source files.

## 11. Interview questions

1. **Why migrations instead of `create_all()`?** "`create_all` only creates what's missing; it can't alter a column or tell you what state a database is in. Migrations are an ordered, versioned history: the database records which revision it's at, every change has a reviewable script and a way back, and the same command brings any environment to the same schema."
2. **How do you stop a chunk from belonging to a different tenant than its document?** "A composite foreign key: chunks reference `documents(id, tenant_id)` with their own `(document_id, tenant_id)`. Postgres rejects any mismatch, whatever code wrote it. That lets row-level security filter chunks on `tenant_id` directly, without a join, and still be safe."
3. **What's a generated column, and why use one for the tsvector?** "Postgres computes it from other columns on every write and stores it. For full-text search that means the vector can never be stale or forgotten by application code, and the GIN index can be built on it directly."
4. **How does your ingestion stay idempotent?** "Unique constraints per tenant on the file hash and the SEC accession number. A rerun hits the constraint, and the insert uses `ON CONFLICT DO NOTHING`. The database guarantees it even with two workers running at once."
5. **Why does the app need a non-owner role?** "Table owners and superusers bypass row-level security. Migrations run as the owner; the app connects as a role with only the grants it needs, so RLS always applies to every query it makes."

## 12. Further reading

- [Alembic tutorial](https://alembic.sqlalchemy.org/en/latest/tutorial.html)
- [PostgreSQL: Generated columns](https://www.postgresql.org/docs/16/ddl-generated-columns.html)
- [PostgreSQL: Full text search, tables and indexes](https://www.postgresql.org/docs/16/textsearch-tables.html)
- [PostgreSQL: Row security policies](https://www.postgresql.org/docs/16/ddl-rowsecurity.html)
