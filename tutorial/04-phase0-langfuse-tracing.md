# 04 · Phase 0 · Self-hosted Langfuse v4 and LiteLLM tracing

## 1. What we built

A self-hosted **Langfuse v4.97.0** stack inside our Docker Compose file: six services (`langfuse-web`, `langfuse-worker`, `clickhouse`, `redis`, `minio` and a separate `langfuse-postgres`), adapted from Langfuse's official `docker-compose.yml` at tag `v4.97.0`. Only the web UI is reachable from the host, at `http://localhost:3001`. Headless init creates the organisation, project, API keys and admin user on first start, sign-up is disabled, and telemetry is off. LiteLLM now exports every model call to Langfuse with its `langfuse_otel` OpenTelemetry callback, over the internal Compose network. If Langfuse is down, model calls still succeed. Two new integration tests check that Langfuse is healthy and that a `reader` call shows up with model, token usage and latency.

## 2. Why this

Phase 0's "done when" is: *a call to each model shows up in Langfuse with tokens, latency and VRAM*. More importantly, Warden's whole pitch is a set of **measured claims**: cost per task, p95 latency, "the planner never saw document text", "this attack was blocked at step 3". A claim is only as good as the record behind it. Traces are that record. Every LLM call is stored with its input, output, model, tokens, timing and the session it belonged to, and you can replay a run step by step. FR-12 in the PRD ("every run is traced") depends on this, and so will every results page from Phase 4 onwards.

It goes in now, before any agent code, because the gateway (P0.3) is the single choke point for model calls. Hooking tracing into the gateway once means everything built later is traced without extra code.

## 3. How it works under the hood

### The six services

| Service | Job | Why it's separate |
| --- | --- | --- |
| `langfuse-web` | UI and public API, including the OTLP endpoint `/api/public/otel/v1/traces` that receives spans | The only thing users and LiteLLM talk to |
| `langfuse-worker` | Background jobs: takes queued ingestion events, turns them into rows, writes them to ClickHouse; runs migrations and backfills | Keeps slow work off the request path |
| `clickhouse` | Column store for traces, observations, scores (the big, append-only data) | Fast aggregations over millions of rows ("p95 latency per model") |
| `langfuse-postgres` | Relational data: users, orgs, projects, API keys, prompts, settings | Transactions and foreign keys; small data. **Not** Warden's Postgres (architecture.md) |
| `redis` | BullMQ job queue between web and worker, plus caches | `noeviction` so queued jobs are never silently dropped |
| `minio` | S3-compatible blob store: every raw ingestion event is saved here first | Durable copy of the raw event; the queue only carries a pointer |

### From a LiteLLM call to a trace in the UI

```mermaid
sequenceDiagram
    participant C as Client
    participant L as LiteLLM
    participant B as BatchSpanProcessor (thread in LiteLLM)
    participant W as langfuse-web
    participant M as MinIO
    participant R as Redis queue
    participant K as langfuse-worker
    participant CH as ClickHouse
    C->>L: POST /v1/chat/completions (reader)
    L->>L: call Ollama, build OTel span (model, tokens, timing)
    L-->>C: 200 answer (does NOT wait for tracing)
    L->>B: span queued in memory
    B->>W: OTLP/HTTP POST /api/public/otel/v1/traces (batched, basic auth pk/sk)
    W->>M: store raw event
    W->>R: enqueue job (pointer to event)
    W-->>B: 200
    K->>R: take job
    K->>M: read event
    K->>CH: insert into events_full / events_core
    Note over CH: UI and /api/public/v2/observations read from here
```

1. LiteLLM answers the client first. Tracing happens **after** and **beside** the request, never in its path.
2. LiteLLM's OpenTelemetry integration builds a **span** for the call and hands it to a `BatchSpanProcessor`.
3. The batch processor's background thread sends spans in batches over OTLP/HTTP to `http://langfuse-web:3000/api/public/otel/v1/traces`. It authenticates with the project key pair.
4. `langfuse-web` validates the request, saves the raw payload to MinIO, puts a job on the Redis queue and returns quickly.
5. `langfuse-worker` takes the job, reads the payload, converts each span into a Langfuse *observation* (a GENERATION for an LLM call) and writes it to ClickHouse.
6. The UI and the public v2 API read from ClickHouse.

### What an OpenTelemetry span is

A **span** is one timed unit of work: a name, a start and end time, a trace ID that links it with other spans of the same request, a parent span ID, and key-value **attributes**. OpenTelemetry (OTel) is the vendor-neutral standard for producing and shipping spans; OTLP is its wire protocol. LiteLLM puts LLM facts into attributes, and Langfuse maps them to its own fields. Our real reader call arrived as two spans in one trace:

```
name:                raw_gen_ai_request    type: SPAN
name:                litellm_request       type: GENERATION
provided_model_name: reader
session_id:          warden-probe-c423c124-9413-4108-9ad4-4041dd635692
usage_details:       {'input':23,'output':2,'total':25}
```
and its attributes included `attributes.llm.model_name = qwen3:8b` and `attributes.llm.response.model = reader`.

### Why ingestion is asynchronous

Two reasons: protect the caller and protect the database. If LiteLLM had to wait for a ClickHouse write, every model call would get slower and would fail whenever Langfuse hiccupped. ClickHouse also prefers large batched inserts over many tiny ones. So both hops are queues: LiteLLM's in-memory batch, then Langfuse's MinIO + Redis + worker. The price is a short delay before a trace is visible. Our test found the trace about 3 s after the call; the first probe, before ClickHouse was warm, took longer. That's why the test **polls** with a 120 s timeout.

### Why ClickHouse *and* Postgres

They're good at opposite things. Postgres is a row store with transactions, which suits "create a user, give them a project, rotate a key". ClickHouse is a column store that reads only the columns a query needs and compresses them well, which suits "average latency of 2 million generations grouped by model". Langfuse v2 kept everything in Postgres and hit a scaling wall. v3 and v4 split the data this way.

### Why `langfuse_otel` and the host pin

In LiteLLM v1.113.2 the callback registry maps `"langfuse_otel"` to its OpenTelemetry logger. The plain `"langfuse"` callback is the older SDK path. We found one sharp edge in the source: if neither `LANGFUSE_OTEL_HOST` nor `LANGFUSE_HOST` is set, the endpoint defaults to `https://us.cloud.langfuse.com/api/public/otel`. A missing variable would silently ship prompts, and later document text, to a third party. So the host is a fixed value in `docker-compose.yml`, not something `.env` can leave blank.

### Failing soft (on purpose) when Langfuse is down

system-design.md section 7 says: *Langfuse down → Continue; buffer and warn*. We tested it by stopping `langfuse-web` and calling the reader:
```
reader -> HTTP 200 in 1.44s, content='up'
```
LiteLLM's log afterwards:
```
Transient error HTTPConnectionPool(host='langfuse-web', port=3000): Max retries exceeded with url: /api/public/otel/v1/traces (Caused by NameResolutionError(... Failed to resolve 'langfuse-web' ...
Failed to export spans batch due to timeout, max retries or shutdown.
```
So the request is served, the exporter retries, then warns and drops that batch. Compare the reader, which fails **closed**: losing a trace is an observability gap, while sending untrusted text to the cloud is a security breach.

## 4. How we did it

1. **Fetched the official compose** at the exact release tag (`raw.githubusercontent.com/langfuse/langfuse/v4.97.0/docker-compose.yml`) and changed it:
   - Removed `langfuse-ai-gateway` (LiteLLM is our only gateway, AGENTS.md).
   - Removed every host port except web (the official file publishes 3030, 8123, 9000, 6379, 5432, and MinIO on `0.0.0.0:9090`).
   - Replaced every `${X:-placeholder}` secret default (`mysecret`, `miniosecret`...) with a `.env` value that has **no** default.
   - Renamed `postgres` to `langfuse-postgres`.
   - Pinned floating tags: `redis:7` → `redis:7.4.12`, `postgres:17` → `postgres:17.12`. Both resolve to the same digest as the floating tag on the day we pulled. Chainguard MinIO publishes only `latest` for free, so it's pinned **by digest**.
2. **Shared settings** live in a YAML anchor, so web and worker can't drift apart:
   ```yaml
   x-langfuse-env: &langfuse-env
     NEXTAUTH_URL: http://localhost:3001
     DATABASE_URL: postgresql://langfuse:${LANGFUSE_POSTGRES_PASSWORD}@langfuse-postgres:5432/langfuse
     SALT: ${LANGFUSE_SALT}
     ENCRYPTION_KEY: ${LANGFUSE_ENCRYPTION_KEY}
     TELEMETRY_ENABLED: "false" # no usage telemetry to Langfuse
   ```
3. **Headless init and sign-up off** on `langfuse-web` only (the worker doesn't get these secrets):
   ```yaml
   AUTH_DISABLE_SIGNUP: "true" # only the init admin can log in; no self sign-up
   NEXT_TELEMETRY_DISABLED: "1" # Next.js framework telemetry off too
   LANGFUSE_INIT_ORG_ID: warden
   LANGFUSE_INIT_PROJECT_ID: warden-dev
   LANGFUSE_INIT_PROJECT_PUBLIC_KEY: ${LANGFUSE_PUBLIC_KEY}
   LANGFUSE_INIT_PROJECT_SECRET_KEY: ${LANGFUSE_SECRET_KEY}
   ```
   We confirmed in the 4.97.0 image that the init keys are validated with `startsWith("pk-lf-")` / `startsWith("sk-lf-")`. After the first start, Langfuse's Postgres held `org|warden`, `project|warden-dev`, `api_key_pub_prefix|pk-lf-`, `users|1`.
4. **ClickHouse memory**: a container cap (`mem_limit: 3g`) **and** the server's own cap in `config/clickhouse/memory.xml`:
   ```xml
   <max_server_memory_usage>2576980377</max_server_memory_usage>
   <mark_cache_size>268435456</mark_cache_size>
   <uncompressed_cache_size>134217728</uncompressed_cache_size>
   ```
   Verified live: `max_server_memory_usage 2576980377`, container limit `3221225472` bytes.
5. **Redis password not baked into the command**:
   ```yaml
   command: ["sh", "-c", "exec redis-server --requirepass \"$$REDIS_PASSWORD\" --maxmemory-policy noeviction"]
   ```
   `REDISCLI_AUTH` lets the healthcheck's `redis-cli ping` authenticate.
6. **Healthchecks on all six**, so `up --wait` waits for real readiness.
7. **LiteLLM** (`config/litellm.yaml`):
   ```yaml
   litellm_settings:
     callbacks: ["langfuse_otel"]
   ```
   plus three variables in Compose: `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and the fixed `LANGFUSE_OTEL_HOST: http://langfuse-web:3000`. LiteLLM has **no** `depends_on` on Langfuse.
8. **Task runner**: `up` checks the 11 Langfuse keys (never printing them); new `stats` command.
9. **Tests** (`tests/integration/test_langfuse.py`), free and local:
   ```python
   r = langfuse.get(
       "/api/public/v2/observations",
       params={"sessionId": session_id, "fields": OBSERVATION_FIELDS},
   )
   ...
   assert generation["metadata"]["attributes.llm.model_name"] == READER_OLLAMA_MODEL
   assert generation["usageDetails"]["input"] == usage["prompt_tokens"]
   assert generation["usageDetails"]["output"] == usage["completion_tokens"]
   assert generation["latency"] > 0
   ```
   Each test call gets a unique `metadata.session_id`, which `langfuse_otel` maps to the Langfuse session, so the test finds exactly its own call.

## 5. Why we did it this way

| Choice | Alternatives | Why this one |
| --- | --- | --- |
| Self-hosted Langfuse | Langfuse Cloud | Traces will contain document text and prompts; D-001 keeps those on this machine. Cloud would also add a data-processing dependency to every eval run |
| Langfuse | LiteLLM's built-in logging / spend logs | Built-in logging needs its own DB and gives no trace tree, sessions, scoring or prompt views |
| Langfuse (OTel ingest) | Plain OpenTelemetry + Jaeger | Jaeger shows timing but knows nothing about tokens, models, prompts or costs. Langfuse accepts OTel natively, so we keep the open standard *and* get LLM-aware views; switching back to any OTel backend later is a config change |
| `langfuse_otel` callback | `langfuse` (SDK) callback | OTel is the path for Langfuse v3+/v4; the SDK callback is the older integration |
| Official compose as the base | Writing our own from scratch | Langfuse's env-var surface is large; starting from the vendor file at the exact tag avoids missing required settings |
| v2 observations API in tests | v1 `/api/public/traces` | In v4, OTel data lands in the new `events_*` tables. Our probe of v1 `/api/public/traces?sessionId=...` returned nothing after 90 s while v2 returned the observation |
| Healthcheck probes `$HOSTNAME` | `localhost` | The Node servers bind to the container's own IP, not loopback. A `localhost` probe failed with wget exit code 4 although the services worked |

## 6. Trade-offs

- **Gained:** a replayable record of every model call (input, output, model, tokens, latency, session), local and private, with an LLM-aware UI and API. Tracing that can't break the request path.
- **Gave up:**
  - **RAM.** Six more services (measured below). ClickHouse alone is capped at 3 GiB.
  - **Lost traces while Langfuse is down.** Batches are retried, then dropped. Fine for dev; for audit-grade completeness you'd want an outbox (write the trace locally first, ship later). Warden's real audit log is a separate Postgres table in Phase 3 anyway.
  - **Media uploads don't work** from the browser because MinIO isn't published. We don't trace images or files; if we ever do, publish MinIO on `127.0.0.1` and a free port (not 9090, which Prometheus will use), and point `LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT` on web at it.
  - **MinIO pinned by digest, not tag.** It's exact, but a reader can't tell the version from the tag; the version is in the comment.
  - **The mock-testing flag from P0.3 is still on** in LiteLLM.
  - **Traces hold full prompts and replies.** Today that's test text; from Phase 1 it includes document text. That's the reason Langfuse is self-hosted, the host is pinned, and the UI is loopback-only with sign-up off.
  - **Environment is labelled `production`** (LiteLLM's default), which will be misleading once there are several environments.
  - **Async delay.** Tests must poll; a trace isn't visible the instant the call returns.
- **Choose differently when:** in a team setting, use Langfuse Cloud or a managed ClickHouse; at higher volume, run several workers and give ClickHouse more memory; for strict audit, add a durable local buffer.

## 7. Impact

- The Phase 0 "done when" is now partly met: a `reader` call shows up in Langfuse with model, input/output tokens and latency. A planner call will show the same way (not run in this task, to save OpenRouter quota). VRAM per call isn't in the trace; that comes from the GPU exporter in P0.5.
- Integration tests: 8 local (was 6) + 2 OpenRouter.
- **Measured RAM** (`docker stats --no-stream`, stack idle after tests):

  | Container | RAM |
  | --- | --- |
  | langfuse-web | 1.094 GiB |
  | litellm | 792.7 MiB |
  | clickhouse | 583.1 MiB (limit 3 GiB) |
  | langfuse-worker | 435.3 MiB |
  | langfuse-postgres | 122.5 MiB |
  | minio | 63.65 MiB |
  | postgres (Warden) | 38.84 MiB |
  | redis | 7.191 MiB |
  | **Total** | **≈ 3.1 GiB** |

  Docker reported `11.38` GiB available. Qwen sits on the GPU (`qwen3:8b 6.2 GB 100% GPU 8192`), and Ollama runs on Windows, not in WSL, so Qwen doesn't count against the WSL limit. The stack fits with large headroom.

## 8. Changes made

Created:
- `config/clickhouse/memory.xml`
- `tests/integration/test_langfuse.py`
- `tutorial/04-phase0-langfuse-tracing.md`

Changed:
- `docker-compose.yml`: six Langfuse services, `x-langfuse-env` and `x-langfuse-depends-on` anchors, five named volumes, Langfuse keys and fixed OTel host for LiteLLM
- `config/litellm.yaml`: `litellm_settings.callbacks: ["langfuse_otel"]`
- `.env.example`: six new keys; format notes on existing Langfuse keys
- `scripts/tasks.ps1`, `Makefile`: `up` checks the Langfuse keys; new `stats`
- `tests/integration/conftest.py`: `langfuse` and `langfuse_url` fixtures
- `tutorial/README.md`, `COMMANDS.md`

New commands: `./scripts/tasks.ps1 stats`.

## 9. Try it yourself

```powershell
./scripts/tasks.ps1 up
./scripts/tasks.ps1 ps
```
All eight services should be `(healthy)`; only three have host ports:
```
warden-langfuse-web-1   ...   Up 28 seconds (healthy)   127.0.0.1:3001->3000/tcp
warden-litellm-1        ...   Up 13 minutes (healthy)   127.0.0.1:4000->4000/tcp
warden-postgres-1       ...   Up 53 minutes (healthy)   127.0.0.1:5432->5432/tcp
warden-clickhouse-1     ...   Up 13 minutes (healthy)   8123/tcp, 9000/tcp, 9009/tcp
warden-redis-1          ...   Up 13 minutes (healthy)   6379/tcp
```
(`8123/tcp` without an address means "open inside the Compose network only".)

```powershell
uv run pytest -m integration
```
```
tests\integration\test_langfuse.py ..                                    [ 25%]
tests\integration\test_litellm_local.py ....                             [ 75%]
tests\integration\test_pgvector.py ..                                    [100%]

======================= 8 passed, 3 deselected in 9.04s =======================
```

```powershell
./scripts/tasks.ps1 stats
```

Open `http://localhost:3001`, sign in with `LANGFUSE_INIT_USER_EMAIL` / `LANGFUSE_INIT_USER_PASSWORD`, choose the `warden-dev` project, then open **Tracing** (`http://localhost:3001/project/warden-dev/traces`). Each reader call is a trace named `litellm-acompletion` holding a `litellm_request` GENERATION and a `raw_gen_ai_request` SPAN. What our real test call showed in the UI:

| Column / field | Value |
| --- | --- |
| Input | `[{"role": "user", "content": "Reply with exactly one word: hello"}]` |
| Output | `{"role": "assistant", "content": "hello"}` |
| Latency / time to first token | `0.29s` / `0.29s` (model already warm in VRAM) |
| Provided Model Name | `reader` (the alias) |
| `attributes.llm.model_name` / `llm.provider` | `qwen3:8b` / `ollama_chat` |
| Tokens (`llm.token_count.*`) | prompt `23`, completion `2`, total `25` |
| Cost | `$0.00` (local model has no price) |
| Raw span (Ollama's own numbers) | `prompt_eval_count 23`, `eval_count 2`, `total_duration 268674600` ns |

Two things worth knowing from the same page:
- **Rejected requests are traced too.** The auth test's 401 call appears with `error.code 401` and a SHA-256 hash of the *wrong* key it sent. Calls with the master key show the label `litellm_proxy_master_key`, never the key itself.
- **Environment reads `production`.** That's LiteLLM's default OTel resource attribute, not a setting of ours.

## 10. Common mistakes and debugging

- **`container warden-langfuse-worker-1 is unhealthy` although its logs look fine.** We hit this. The worker and web servers listen on the container IP (`$HOSTNAME`), not `127.0.0.1`, so `wget http://localhost:3030/...` exits with code 4. Probe `http://$HOSTNAME:<port>` instead (use `$$HOSTNAME` in Compose).
- **No traces from `/api/public/traces`.** In v4, OTel data goes to the new `events_*` tables. Use `/api/public/v2/observations` and ask for field groups: `fields=core,basic,model,usage,metrics,metadata`. Without `fields`, usage, latency and model come back `null`.
- **`provided model name` is `reader`, not `qwen3:8b`.** LiteLLM reports the alias as the response model. The real model is in the span attribute `attributes.llm.model_name`.
- **Traces going to the cloud.** That happens if `LANGFUSE_OTEL_HOST`/`LANGFUSE_HOST` is missing in the LiteLLM container. Check with `docker compose exec litellm env | Select-String LANGFUSE_OTEL_HOST`.
- **Init didn't create keys.** The keys must start with `pk-lf-` / `sk-lf-`, and init runs only if the org/project don't exist yet.
- **Changed `LANGFUSE_ENCRYPTION_KEY` after first start.** Encrypted data in Langfuse's Postgres becomes unreadable. Keep it fixed.
- **`./scripts/tasks.ps1 up 2>&1 | Select-String ...` aborts with `NativeCommandError`.** In Windows PowerShell 5.1, redirecting a native program's stderr with `2>&1` turns progress lines into errors. Run `up` without `2>&1`.
- **ClickHouse OOM-killed.** Check `docker inspect warden-clickhouse-1 --format '{{.State.OOMKilled}}'`. Keep `max_server_memory_usage` below `mem_limit`.

## 11. Interview questions

1. **Why does Langfuse need both ClickHouse and Postgres?** Postgres is a transactional row store for small relational data: users, projects, keys. ClickHouse is a column store built for scanning and aggregating huge append-only event data, like latency per model over millions of calls. Each does what the other is bad at.
2. **What is an OpenTelemetry span?** One timed unit of work with a name, start and end, a trace ID linking it to the rest of the request, a parent, and key-value attributes. OTLP is the protocol to ship spans to any backend.
3. **Why is ingestion asynchronous, and how do you test it?** So tracing never slows or breaks the model call, and so the database gets batched writes. Tests tag the call with a unique session ID and poll the API with a timeout, failing (not skipping) if it never appears.
4. **What happens if Langfuse is down?** The model call still succeeds. The exporter retries in the background, then logs `Failed to export spans batch` and drops that batch. That's the opposite of the reader, which fails closed, because a lost trace is a gap and a leaked document is a breach.
5. **What security mistakes are easy with self-hosted Langfuse?** Leaving vendor placeholder secrets, publishing internal ports (ClickHouse, Redis, MinIO) to the network, leaving sign-up open, and, with LiteLLM, forgetting the host so traces go to a cloud default.

## 12. Further reading

- Langfuse self-hosting (Docker Compose, configuration, headless init): https://langfuse.com/self-hosting
- Langfuse OpenTelemetry integration: https://langfuse.com/integrations/native/opentelemetry
- LiteLLM Langfuse OTel integration: https://docs.litellm.ai/docs/observability/langfuse_otel_integration
- OpenTelemetry concepts (traces and spans): https://opentelemetry.io/docs/concepts/signals/traces/
