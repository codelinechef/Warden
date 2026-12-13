# 02 · Phase 0 · Postgres 16 + pgvector in Docker Compose

## 1. What we built

A `docker-compose.yml` with one service, `postgres`, running the official pgvector image at a pinned tag (`pgvector/pgvector:0.8.7-pg16`). It reads its credentials from `.env`, listens only on `127.0.0.1:5432`, stores data in a named volume `pgdata`, reports health with `pg_isready`, and enables the `vector` extension through an init script on first start. The task runner gained `up`, `down`, `ps`, `logs` and `test-integration`. We added `psycopg` (v3) and an integration test that does a real nearest-neighbour query with pgvector's `<->` operator.

## 2. Why this

DECISIONS.md D-004 says Postgres holds vectors, full-text search *and* permissions. Everything from Phase 1 onwards stands on it:
- **Phase 1** writes rows to a `chunks` table whose `embedding` column is `vector(1024)` (BGE-M3 outputs 1024 numbers per chunk). That column type only exists once the `vector` extension is installed.
- **Phase 2** adds an HNSW index on that column and a GIN index for full-text search.
- **Phase 3** adds Row-Level Security policies to `documents` and `chunks`. Permissions are enforced by the same database that does the search, so a query can never rank chunks the user isn't allowed to see.

It's also the first piece of Phase 0's "one command starts everything".

## 3. How it works under the hood

```mermaid
flowchart LR
    T[tasks.ps1 up] -->|checks .env keys| DC[docker compose up -d --wait]
    DC --> NET[network warden_default]
    DC --> VOL[(volume warden_pgdata)]
    DC --> C[container warden-postgres-1]
    INIT[config/postgres/init/*.sql] -->|mounted read-only, runs only if volume empty| C
    VOL --- C
    C -->|healthcheck: pg_isready over TCP| H{healthy?}
    H -->|yes| DC
    TEST[pytest -m integration] -->|psycopg to 127.0.0.1:5432| C
```

**Compose project and networking.** `name: warden` makes every resource carry a `warden_` prefix: the network `warden_default`, the volume `warden_pgdata`, the container `warden-postgres-1`. Compose creates one private bridge network per project. Containers on it reach each other by **service name**, so later the `api` and `litellm` containers will connect to `postgres:5432`, not `localhost`. `ports: "127.0.0.1:5432:5432"` publishes the port on your host's loopback only. Leaving out `127.0.0.1` means `0.0.0.0`: anyone on the same Wi-Fi could try your database password.

**Named volume vs. the container.** A container's own filesystem is thrown away when the container is removed. `pgdata:/var/lib/postgresql/data` puts the database files in a Docker-managed volume that lives inside Docker Desktop's Linux VM and outlives containers. `docker compose down` removes containers and the network, but **not** volumes, unless you add `-v`. That's why our `down` never uses `-v`.

**Init scripts and the "empty volume" rule.** The image's entrypoint (`docker-entrypoint.sh`) checks whether the data directory already holds a database:
- **Empty (first start):** run `initdb`, create `POSTGRES_USER` and `POSTGRES_DB`, start a *temporary* server, run every `*.sql`/`*.sh` in `/docker-entrypoint-initdb.d` in alphabetical order (hence the `01-` prefix), stop the temporary server, then start the real one.
- **Not empty:** skip all of that. You can see it in our real log after the second start:
  ```
  postgres-1  | PostgreSQL Database directory appears to contain a database; Skipping initialization
  ```
So **editing `01-extensions.sql` later does nothing to an existing database.** To apply a change you either run it by hand or with a migration tool, or you wipe the volume (`docker compose down -v`) and lose all data. Init scripts are for bootstrapping. From Phase 1 on, schema changes belong in migrations.

**Healthcheck and `--wait`.** Docker runs the healthcheck command inside the container every 5 s. Our command:
```yaml
test: ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U $${POSTGRES_USER} -d $${POSTGRES_DB}"]
```
`$$` escapes the `$` from Compose, so the variables are expanded by the shell *inside* the container from the env it got via `env_file`. Compose never reads the values. `-h 127.0.0.1` forces TCP. During first-run init the temporary server listens only on the Unix socket, so without `-h` the container could be marked healthy *before* the init scripts finish. `docker compose up -d --wait` starts the containers in the background, then blocks until each one is `healthy` and fails if one becomes unhealthy. So "up returned 0" now means "the database accepts connections", not just "the process started".

**What `CREATE EXTENSION vector` does.** The image ships pgvector's compiled library (`vector.so`) and its SQL script, but the extension is *installed per database*. `CREATE EXTENSION` runs that script inside `POSTGRES_DB`: it registers the `vector` type, its distance operators, functions and index access methods (`hnsw`, `ivfflat`), and records a row in `pg_extension` with the version. A different database on the same server wouldn't have it until you run `CREATE EXTENSION` there too.

**The three distance operators.**
| Operator | Distance | Smaller means | Use when |
| --- | --- | --- | --- |
| `<->` | Euclidean (L2) | closer in space | vector length carries meaning, or for generic geometry like our test |
| `<=>` | cosine distance (1 − cosine similarity) | pointing in the same direction | text embeddings where only direction matters; the safe default for BGE-M3 |
| `<#>` | **negative** inner product | larger dot product | vectors are already normalised to length 1 (then it ranks the same as cosine but is cheaper). Negated so `ORDER BY ... ASC` still works |

For unit-length vectors all three give the same ranking. BGE-M3 outputs normalised embeddings, so Phase 2 can choose based on speed and index support, not correctness. Whatever operator we pick, the HNSW index must be built with the matching operator class (`vector_l2_ops`, `vector_cosine_ops`, `vector_ip_ops`), or Postgres won't use the index.

**Why no HNSW index yet.** Without an index, `ORDER BY embedding <-> q LIMIT k` is an exact scan: it compares against every row. That's perfect for 3 rows, and it's the ground truth we'll measure against. HNSW is an *approximate* graph index whose settings (`m`, `ef_construction`, `ef_search`) trade recall for speed. Tuning it needs real data (Phase 1 chunks) and a golden set to measure Recall@10 (Phase 2). Building it now would mean guessing.

## 4. How we did it

1. Pulled the image and recorded its digest:
   ```
   docker image inspect pgvector/pgvector:0.8.7-pg16 --format '{{index .RepoDigests 0}}'
   pgvector/pgvector@sha256:484e838076e04939d27d3e176e91c86eea96236126023be8d3059761122e579f
   ```
2. `docker-compose.yml`:
   ```yaml
   name: warden

   services:
     postgres:
       image: pgvector/pgvector:0.8.7-pg16
       restart: unless-stopped
       env_file: .env
       ports:
         - "127.0.0.1:5432:5432" # host loopback only, not reachable from your LAN
       volumes:
         - pgdata:/var/lib/postgresql/data
         - ./config/postgres/init:/docker-entrypoint-initdb.d:ro
   ```
3. `config/postgres/init/01-extensions.sql`: `CREATE EXTENSION IF NOT EXISTS vector;`
4. `scripts/tasks.ps1`: new commands. `up` runs `Assert-EnvFile` first, which checks that the keys are present and non-empty without printing values:
   ```powershell
   foreach ($key in @("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB")) {
       $line = Get-Content ".env" | Where-Object { $_ -match "^\s*$key\s*=" } | Select-Object -Last 1
       $value = if ($line) { ($line -split "=", 2)[1].Trim().Trim('"').Trim("'") } else { "" }
       if (-not $value) { Stop-WithError "$key is missing or empty in .env" }
   }
   ```
   The `Makefile` got the same targets, with a `check-env` prerequisite for `up`.
5. `uv add "psycopg[binary]"` added `psycopg[binary]>=3.3.10` to `[project].dependencies`. It's a runtime dependency because Phase 1 ingestion will use it too.
6. pytest marker and the default exclusion in `pyproject.toml`:
   ```toml
   addopts = "-ra --strict-markers -m 'not integration'"
   markers = [
       "integration: needs the running Docker stack (./scripts/tasks.ps1 up)",
   ]
   ```
   `test-integration` runs `pytest -m integration`. A `-m` given on the command line comes after `addopts`, and the last `-m` wins.
7. `tests/integration/conftest.py` reads `.env`, builds a connection string, and opens a real connection. A missing key calls `pytest.fail` (never `skip`), and an unreachable server makes psycopg raise.
8. `tests/integration/test_pgvector.py`:
   ```python
   pg_conn.execute("CREATE TEMP TABLE items (id int PRIMARY KEY, name text, embedding vector(3))")
   pg_conn.execute(
       "INSERT INTO items VALUES "
       "(1, 'origin', '[0,0,0]'), (2, 'x-axis', '[1,0,0]'), (3, 'far', '[5,5,5]')"
   )
   nearest = pg_conn.execute(
       "SELECT name FROM items ORDER BY embedding <-> '[0.9,0.1,0]' LIMIT 1"
   ).fetchone()
   assert nearest == ("x-axis",)
   ```
   The L2 distance from `[0.9,0.1,0]` to `[1,0,0]` is about 0.14, to `[0,0,0]` about 0.91, and to `[5,5,5]` about 8.2. So `x-axis` must win. `TEMP` tables disappear when the session ends, so the test leaves nothing in the database.

## 5. Why we did it this way

| Choice | Alternatives | Why this one |
| --- | --- | --- |
| Postgres in Docker | Postgres installed on Windows | Same image in dev, CI and later the `api` container; pgvector on Windows means compiling with MSVC; easy reset; no Windows service to manage |
| `pgvector/pgvector` image | `postgres:16` + building pgvector in our own Dockerfile | Same official base with the extension pre-built; no compiler toolchain, no Dockerfile to maintain |
| Exact tag `0.8.7-pg16` + digest recorded | `latest` / `pg16` | `latest` changes under you, which breaks reproducibility, and the Build Plan wants results tied to exact versions. The digest is the content hash, so we can tell if a tag is ever re-pushed |
| Named volume | Bind mount like `./data/pg` | Bind mounts from Windows into Linux containers are slow (file sharing across the VM boundary) and run into permission/ownership issues with Postgres's `0700` data dir |
| Init script for the extension | Running `CREATE EXTENSION` from app code | Zero-step setup on a fresh volume. Later migrations will also say `IF NOT EXISTS`, so both are safe |
| `pg_isready -h 127.0.0.1` | Plain `pg_isready` | Avoids a false "healthy" during first-run init (see section 3) |
| Integration tests fail, not skip | `pytest.skip` if DB is down | A skipped test looks green in CI. "Never fails silently" applies to tests too |

## 6. Trade-offs

- **Gained:** a reproducible database with one command, data that survives restarts, no exposure on the LAN, a test that proves vector search works end to end.
- **Gave up:**
  - `env_file: .env` hands the **whole** `.env` to the container, so later keys like `OPENROUTER_API_KEY` will also be visible inside Postgres's environment. That's fine on a laptop, but it isn't least privilege. When more secrets arrive (P0.3+), switch to `environment:` with only the three `POSTGRES_*` keys, or a per-service env file.
  - Init scripts run once, so schema changes need migrations later.
  - Port 5432 on the host must be free. If you ever install Postgres on Windows too, they'll clash.
  - The test reads `.env` with a tiny hand-written parser (no `python-dotenv`). It handles `KEY=VALUE` lines only, not multi-line values or `export` prefixes.
- **Choose differently when:** in production you'd use a managed Postgres (RDS, Cloud SQL) with pgvector, secrets from a secret store, and no host port at all.

## 7. Impact

- Phase 1 can create the `chunks` table with `embedding vector(1024)` straight away.
- `./scripts/tasks.ps1 up` is the seed of "one command starts everything". Later services join the same Compose file.
- Tests: 1 unit test (unchanged) plus 2 integration tests, both passing against the live container.

## 8. Changes made

Created:
- `docker-compose.yml`
- `config/postgres/init/01-extensions.sql` (removed `config/.gitkeep`)
- `tests/integration/conftest.py`, `tests/integration/test_pgvector.py`
- `tutorial/02-phase0-postgres-pgvector.md`

Changed:
- `scripts/tasks.ps1`: `up`, `down`, `ps`, `logs`, `test-integration`; `.env` check; extra args pass through to `logs`
- `Makefile`: same targets plus `check-env`
- `pyproject.toml`: `psycopg[binary]` dependency; `integration` marker; default `-m 'not integration'`
- `uv.lock`: psycopg 3.3.10, psycopg-binary, typing-extensions, tzdata
- `tutorial/README.md`: line 02

Docker resources: network `warden_default`, volume `warden_pgdata`, container `warden-postgres-1`.

## 9. Try it yourself

```powershell
./scripts/tasks.ps1 up
```
Real output:
```
> docker compose up -d --wait
 Network warden_default Creating
 Volume warden_pgdata Creating
 Volume warden_pgdata Created
 Network warden_default Created
 Container warden-postgres-1 Creating
 Container warden-postgres-1 Created
 Container warden-postgres-1 Starting
 Container warden-postgres-1 Started
 Container warden-postgres-1 Waiting
 Container warden-postgres-1 Healthy
```

```powershell
./scripts/tasks.ps1 ps
```
```
NAME                IMAGE                          COMMAND                  SERVICE    CREATED         STATUS                   PORTS
warden-postgres-1   pgvector/pgvector:0.8.7-pg16   "docker-entrypoint.s…"   postgres   7 seconds ago   Up 6 seconds (healthy)   127.0.0.1:5432->5432/tcp
```

```powershell
./scripts/tasks.ps1 test-integration
```
```
collected 3 items / 1 deselected / 2 selected

tests\integration\test_pgvector.py ..                                    [100%]

======================= 2 passed, 1 deselected in 2.08s =======================
```

Prove the volume survives `down`:
```powershell
./scripts/tasks.ps1 down
docker volume ls --filter name=warden_pgdata
./scripts/tasks.ps1 up
"SELECT extname, extversion FROM pg_extension WHERE extname = 'vector';" | docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tA'
```
Real output (trimmed):
```
 Container warden-postgres-1 Removed
 Network warden_default Removed
DRIVER    VOLUME NAME
local     warden_pgdata
...
 Container warden-postgres-1 Healthy
vector|0.8.7
```

Try the other operators yourself (open `psql` with `docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'`):
```sql
SELECT '[1,0]'::vector <-> '[0,1]', '[1,0]'::vector <=> '[0,1]', '[1,0]'::vector <#> '[0,1]';
```

## 10. Common mistakes and debugging

- **`ERROR: .env not found` / `POSTGRES_PASSWORD is missing or empty in .env`.** These come from `up`'s guard (real messages from our test run). Copy `.env.example` to `.env` and fill it in.
- **Changed `POSTGRES_PASSWORD` in `.env` but login now fails.** The password was baked into the volume at first init. Changing `.env` doesn't change it. Either change it inside Postgres (`ALTER USER ... PASSWORD ...`) or reset the volume (`docker compose down -v`, which **destroys data**).
- **Edited an init script and nothing happened.** Expected: the log says `Skipping initialization`. See section 3.
- **`bind: address already in use` on 5432.** Another Postgres (often a Windows install) owns the port. Check with `Get-NetTCPConnection -LocalPort 5432 -State Listen`.
- **Integration tests error with `psycopg.OperationalError`.** The stack isn't up. With Postgres stopped we saw `ERROR at setup of test_vector_extension_is_installed` and exit code 1. That's on purpose. Run `./scripts/tasks.ps1 up`.
- **`$POSTGRES_USER` came out empty in a `psql` command from PowerShell.** PowerShell expands `"$VAR"` itself. Wrap the `sh -c` command in single quotes, as in section 9.
- **`up` hangs at `Waiting` then fails.** The healthcheck never passes. Run `./scripts/tasks.ps1 logs`. Usually it's a bad `.env` value or a corrupted volume.

## 11. Interview questions

1. **Why does editing an init SQL file not change your database?** The entrypoint runs `/docker-entrypoint-initdb.d` only when the data directory is empty. After the first start the volume holds a database, so it skips initialisation. Later changes go through migrations.
2. **What's the difference between `<->`, `<=>` and `<#>`?** L2 distance, cosine distance, and negative inner product. For normalised embeddings they rank the same. Pick by what your model was trained for, and match the index operator class to the operator.
3. **Why bind the port to `127.0.0.1`?** A bare `5432:5432` listens on every interface, so anyone on your network can reach the database. Loopback-only limits it to this machine. Containers still reach it over the Compose network by service name.
4. **What does `docker compose up --wait` give you over `up -d`?** It blocks until healthchecks pass and fails otherwise, so scripts and CI don't race a database that's still starting.
5. **Why no vector index yet?** An exact scan is correct and fast at small scale and is the ground truth. HNSW is approximate and needs tuning against real data and a recall metric, which arrive in Phase 2.

## 12. Further reading

- pgvector README (operators, HNSW, IVFFlat): https://github.com/pgvector/pgvector
- Postgres Docker image docs (env vars, initialisation scripts): https://hub.docker.com/_/postgres
- Compose file reference (healthcheck, volumes, ports): https://docs.docker.com/reference/compose-file/services/
- psycopg 3 documentation: https://www.psycopg.org/psycopg3/docs/
