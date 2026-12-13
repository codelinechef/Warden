# 03 · Phase 0 · LiteLLM gateway: routing, fallbacks and a fail-closed reader

## 1. What we built

A `litellm` service in Docker Compose (LiteLLM proxy `v1.113.2`, pinned by digest) that gives Warden **one** OpenAI-compatible endpoint at `http://127.0.0.1:4000` with three model aliases:
- **`reader`**: Qwen 3 8B on the host's Ollama (local GPU), 8192-token context, thinking off. **No fallback.**
- **`planner`**: a free OpenRouter model.
- **`planner-fallback`**: a second free OpenRouter model, used only when `planner` fails.

The proxy is locked with a master key and listens only on localhost. It caps each OpenRouter deployment at 8 requests/min and retries once. We also fixed P0.2's least-privilege gap: no service uses `env_file` any more, and each gets only the variables it needs. Seven integration tests cover auth, the reader, the planner, the fallback route and the reader's fail-closed behaviour. The two that call OpenRouter sit behind their own pytest marker.

## 2. Why this

DECISIONS.md **D-001** splits the models: the planner runs on OpenRouter because planning needs a strong model and only ever sees the user's request; the reader runs on local Qwen because it reads untrusted document text, which must stay on your machine. AGENTS.md adds: *"Only the LiteLLM client talks to models."* Both rules need a single gateway that:
1. Knows which alias goes to which provider, so code says `model="reader"`, never a provider URL.
2. Applies fallbacks **only where they're safe**: planner → planner-fallback, never reader → cloud.
3. Protects the OpenRouter free tier (20/min, 50/day) with rate limits and few retries.

Every later component, from Langfuse traces in P0.4 to the planner, reader and judge in Phases 4–9, calls this endpoint. So it has to exist before any of them.

## 3. How it works under the hood

### One request, end to end

```mermaid
sequenceDiagram
    participant C as Client (tests, later api)
    participant P as LiteLLM proxy :4000
    participant R as Router
    participant O as Ollama (host :11434)
    participant OR as OpenRouter
    C->>P: POST /v1/chat/completions {model:"reader"} + Bearer master key
    P->>P: auth: key == master_key? else 401
    P->>R: model group "reader"
    R->>R: pick deployment, check rpm, start timeout
    R->>O: POST host.docker.internal:11434/api/chat {model:"qwen3:8b", think:false, options.num_ctx:8192}
    O-->>R: reply
    R-->>P: OpenAI-format response
    P-->>C: 200 + headers x-litellm-model-name, x-litellm-attempted-fallbacks...
    Note over R,OR: For "planner": R->>OR (openrouter); on error, retry once, then try group "planner-fallback"
```

1. **Auth.** The proxy compares the `Authorization: Bearer ...` key with `master_key`. There's no database in Phase 0, so there are no per-user virtual keys. The log says so for a wrong key: *"The key does not match the master key, and no database is configured to look up virtual keys."*
2. **Alias → model group.** `model: "reader"` names a *model group* from `model_list`. A group can hold several deployments (we have one each).
3. **Routing strategy.** `usage-based-routing-v2` picks a deployment and **enforces its `rpm`**. It counts requests per deployment per minute, and when a count reaches the limit it raises `RateLimitError` itself, without calling the provider. (The default `simple-shuffle` only uses `rpm` as a load-balancing weight. We read this in the v1.113.2 source.)
4. **Provider call with a timeout.** The deployment's `litellm_params` become the provider request. For `ollama_chat/qwen3:8b`, LiteLLM converts OpenAI messages to Ollama's `/api/chat` format. `num_ctx` goes into Ollama's `options`, and `reasoning_effort: "none"` becomes Ollama's `think: false`. `timeout` cancels the call if the provider hangs.
5. **Retries.** On a retryable error (429, 5xx, timeout) the router retries the *same group* up to `num_retries` (1) times.
6. **Fallbacks.** If the group still fails, the router looks in `router_settings.fallbacks` for that group's name. `planner` has `["planner-fallback"]`, so the request is replayed on that group, which goes through steps 3–5 again. `reader` has no entry, so the error goes straight back to the client.
7. **Response.** The body's `model` is the alias you asked for. The deployment that actually answered is reported in headers: `x-litellm-model-group`, `x-litellm-model-name`, `x-litellm-attempted-retries`, `x-litellm-attempted-fallbacks`. Our tests assert on these.

### How aliases, retries, rpm, timeouts and fallbacks interact

| Event on `planner` | What happens |
| --- | --- |
| Provider is slow | `timeout: 60` cancels it → counts as a failure → retry (1×) → fallback group |
| OpenRouter 429 / 5xx | retry once (each retry is a *real* request, and counts against 50/day) → then fallback |
| Our own `rpm: 8` reached | router raises `RateLimitError` **without** calling OpenRouter → fallback group (also capped at 8) |
| Fallback also fails | client gets the error (we saw this: HTTP 500, see section 10) |

Worst case, one client request to `planner` costs **4** OpenRouter requests: 2 tries on planner plus 2 on planner-fallback. That's why `num_retries` is 1, not LiteLLM's usual higher defaults.

OpenRouter's free limit of 20 requests/min is per **account**, not per model. So the two caps add up: 8 + 8 = 16/min, under 20.

### How a container reaches `host.docker.internal`

Inside a container, `localhost` is the container itself. Docker Desktop on Windows adds a DNS name, `host.docker.internal`, that resolves to the host and forwards to services on it, including Ollama listening on `127.0.0.1:11434`. So Ollama stays on the host with direct GPU access (CLAUDE.md rule), and only the LiteLLM container talks to it.

### Why the reader must fail closed

The reader is the only component that sees untrusted document text (system-design.md section 7: *Reader (Ollama) down → Fail closed. Never send untrusted text to the planner*). A fallback from `reader` to a cloud model would send private, possibly poisoned document text off your machine. That breaks D-001's privacy promise and the trust boundary in architecture.md section 4. So the config has **no** fallback for `reader` and no `default_fallbacks` (which would apply to every group). The test `test_reader_has_no_fallback_and_fails_closed` simulates a reader failure and checks we get an error, never an OpenRouter answer.

### Thinking mode

Qwen 3 has a "thinking" mode that writes a hidden chain of thought before answering (`ollama show qwen3:8b` lists `thinking ... default true`). For a field extractor that's wasted tokens and VRAM time, and it's also extra text an injection could steer. In LiteLLM v1.113.2 the supported switch for Ollama is `reasoning_effort`: `low/medium/high` map to `think: true`, and `"none"` maps to `think: false`. The proof is in the response: content `'hello'`, `reasoning_content: None`, no `<think>`.

## 4. How we did it

1. **Checked the image before trusting it.** No `litellm-non_root:v1.113.2` tag exists (`manifest unknown`), so we used the standard image. It already runs as a non-root user:
   ```
   ghcr.io/berriai/litellm@sha256:c4f105ce8091b5db83d35af2a6774002e446ee72b5969761be475cb9f096993a
   compromised-prefix-match=False
   user=65532:65532 entrypoint=["/app/docker-entrypoint.sh"] cmd=null
   ```
   The image has `no curl`, `no wget`, but has `python3`, so the healthcheck uses Python.
2. **Checked settings in the v1.113.2 source** (inside the image), not in the web docs, which describe the latest release:
   - Liveness: both `/health/liveliness` and `/health/liveness` exist.
   - Telemetry opt-out: `LITELLM_TELEMETRY_*` settings with `disabled: bool`, so `LITELLM_TELEMETRY_DISABLED=true`.
   - Thinking off: `ollama_think()` maps `reasoning_effort` to `think`.
   - Fallbacks: the proxy warns `litellm_settings.model_fallbacks has no effect on the proxy, set router_settings.fallbacks instead`.
   - **Mock params are gated.** `mock_testing_fallbacks` is rejected unless `general_settings.dangerously_allow_mock_testing_request_params` is `true`.
3. **Compose**: `environment:` per service, no `env_file`:
   ```yaml
   litellm:
     image: ghcr.io/berriai/litellm:v1.113.2
     command: ["--config", "/app/config.yaml", "--port", "4000"]
     environment:
       LITELLM_MASTER_KEY: ${LITELLM_MASTER_KEY}
       OPENROUTER_API_KEY: ${OPENROUTER_API_KEY}
       PLANNER_MODEL: ${PLANNER_MODEL}
       PLANNER_FALLBACK_MODEL: ${PLANNER_FALLBACK_MODEL}
       LITELLM_TELEMETRY_DISABLED: "true"
     ports:
       - "127.0.0.1:4000:4000"
     volumes:
       - ./config/litellm.yaml:/app/config.yaml:ro
     healthcheck:
       test:
         - CMD
         - python3
         - -c
         - "import urllib.request; urllib.request.urlopen('http://127.0.0.1:4000/health/liveliness', timeout=3)"
   ```
   Verified inside the containers (names only): Postgres sees `POSTGRES_DB`, `POSTGRES_PASSWORD`, `POSTGRES_USER` plus image defaults. LiteLLM sees `LITELLM_MASTER_KEY`, `LITELLM_TELEMETRY_DISABLED`, `OPENROUTER_API_KEY`, `PLANNER_FALLBACK_MODEL`, `PLANNER_MODEL`.
4. **`config/litellm.yaml`** (excerpt):
   ```yaml
   - model_name: reader
     litellm_params:
       model: ollama_chat/qwen3:8b # exact tag from `ollama list` (Q4_K_M)
       api_base: http://host.docker.internal:11434
       num_ctx: 8192
       reasoning_effort: "none"
       timeout: 120

   - model_name: planner
     litellm_params:
       model: os.environ/PLANNER_MODEL # OpenRouter ID WITHOUT the "openrouter/" prefix
       custom_llm_provider: openrouter
       api_key: os.environ/OPENROUTER_API_KEY
       rpm: 8
       timeout: 60
   ...
   router_settings:
     routing_strategy: usage-based-routing-v2
     num_retries: 1
     fallbacks:
       - planner: ["planner-fallback"]
   ```
   `PLANNER_MODEL` holds the plain OpenRouter ID, e.g. `vendor/model:free`, the same string OpenRouter's website shows. `custom_llm_provider: openrouter` supplies the provider, because YAML can't join `"openrouter/"` with an env value.
5. **`up` checks** `LITELLM_MASTER_KEY`, `OPENROUTER_API_KEY`, `PLANNER_MODEL`, `PLANNER_FALLBACK_MODEL` as well as the Postgres keys, in both `scripts/tasks.ps1` and the `Makefile`.
6. **Tests.** `uv add --dev httpx`. `conftest.py` gained fixtures `litellm` (an authenticated `httpx.Client`), `litellm_url` and `env_value`. Model IDs are compared as booleans, so a failing assert never prints them:
   ```python
   served_by_fallback = fallback_id in r.headers["x-litellm-model-name"]
   assert served_by_fallback, "response did not come from PLANNER_FALLBACK_MODEL"
   ```
7. **Markers** in `pyproject.toml`:
   ```toml
   addopts = "-ra --strict-markers -m 'not integration and not openrouter'"
   markers = [
       "integration: needs the running Docker stack (./scripts/tasks.ps1 up)",
       "openrouter: calls OpenRouter through LiteLLM; spends free-tier requests (50/day)",
   ]
   ```
   `test-integration` runs `-m "integration or openrouter"`. `uv run pytest -m integration` runs only the free local ones.

## 5. Why we did it this way

| Choice | Alternatives | Why this one |
| --- | --- | --- |
| LiteLLM proxy | Call Ollama and OpenRouter SDKs directly | One API and one place for keys, timeouts, retries, rate limits and fallbacks; later Langfuse hooks in once; AGENTS.md requires a single model client |
| LiteLLM fallbacks | OpenRouter's own `models: [...]` fallback routing | OpenRouter can only fall back between OpenRouter models, and the choice is hidden from us; LiteLLM's rules are in our repo, reviewable, and the answering model shows in headers |
| LiteLLM | A custom router | Retries, rate limits and provider format conversion are easy to get subtly wrong; we'd own that code forever |
| `qwen3:8b` + `num_ctx: 8192` in our YAML | Your local `qwen3-8k` Modelfile (same weights, `num_ctx 8192`) | The setting lives in the repo, not only on this laptop; Phase 8 can swap the tag (q5/q6/q8) without re-creating Modelfiles |
| `usage-based-routing-v2` | Default `simple-shuffle` | Only v2 actually enforces `rpm` |
| Mock flag for fallback tests | Point a test alias at a broken URL | Uses LiteLLM's built-in failure injection on the real `planner` alias; zero extra config aliases |
| Model IDs without `openrouter/` prefix | With the prefix in `.env` | Matches how OpenRouter displays IDs, and results can record exactly the ID OpenRouter knows |

## 6. Trade-offs

- **Gained:** one endpoint for all models, enforced free-tier limits, an automatic planner fallback, and a reader that can't leak to the cloud even by misconfiguration of a client. We also gained per-service least privilege.
- **Gave up / risks:**
  - **`dangerously_allow_mock_testing_request_params: true`** lets anyone with the master key fake provider failures. It can't reach new models, but it is a test switch running in the dev stack. LiteLLM logs a startup warning about it. Turn it off before any shared deployment.
  - **Free models are flaky.** The fallback model was "temporarily rate-limited upstream" in 2 of 3 runs. The `openrouter` tests depend on a shared public resource, so they're excluded from the default run and can't be a hard CI gate.
  - **The rpm counter is in memory, per proxy process.** It resets on restart and doesn't count requests made outside LiteLLM. That's fine with one process; with several workers you'd need Redis.
  - **The liveness healthcheck** proves the proxy is up, not that Ollama or OpenRouter are. `up` can be green while Ollama is stopped; the reader then fails at call time, which is correct.
  - **No database**, so there are no per-user virtual keys or spend tracking yet. Everyone shares the master key.
- **Choose differently when:** with paid OpenRouter credit, raise rpm and retries. With many clients, add Redis for shared rate-limit counters and a DB for virtual keys. In production, the mock flag is off.

## 7. Impact

- Warden now has the model plane from D-001: local reader, cloud planner, and a planner fallback.
- Integration tests went from 2 to 8 (6 local, 2 OpenRouter); the unit smoke test is unchanged.
- **OpenRouter requests used by this task: 7.** That's the planner twice and the fallback model 5 times (2 failed runs × 2 tries with retry, plus 1 passing rerun). Development probes used the reader only (0 OpenRouter). The passing rerun may have retried silently, which would make it 8; the logs only show failed retries.
- Next (P0.4): Langfuse attaches to this proxy as a callback, so every call shows tokens and latency.

## 8. Changes made

Created:
- `config/litellm.yaml`
- `tests/integration/test_litellm_local.py`, `tests/integration/test_litellm_openrouter.py`
- `tutorial/03-phase0-litellm-routing.md`

Changed:
- `docker-compose.yml`: postgres `env_file` → `environment:`; new `litellm` service
- `tests/integration/conftest.py`: `require_env`, fixtures `env_value`, `litellm_url`, `litellm`
- `pyproject.toml`: `httpx` dev dependency; `openrouter` marker; default excludes it
- `uv.lock`
- `scripts/tasks.ps1`, `Makefile`: `up` checks four more keys; `test-integration` runs both markers
- `.env.example`: `PLANNER_MODEL` / `PLANNER_FALLBACK_MODEL` comments say "without the openrouter/ prefix"
- `tutorial/README.md`: line 03

## 9. Try it yourself

```powershell
./scripts/tasks.ps1 up
./scripts/tasks.ps1 ps
```
Real output:
```
 Container warden-postgres-1 Healthy
 Container warden-litellm-1 Healthy
NAME                IMAGE                              ...   STATUS                    PORTS
warden-litellm-1    ghcr.io/berriai/litellm:v1.113.2   ...   Up 30 seconds (healthy)   127.0.0.1:4000->4000/tcp
warden-postgres-1   pgvector/pgvector:0.8.7-pg16       ...   Up 31 seconds (healthy)   127.0.0.1:5432->5432/tcp
```

Free local tests only (no OpenRouter):
```powershell
uv run pytest -m integration
```
```
tests\integration\test_litellm_local.py ....                             [ 66%]
tests\integration\test_pgvector.py ..                                    [100%]

======================= 6 passed, 3 deselected in 2.45s =======================
```

Everything, including OpenRouter (spends ~2 requests):
```powershell
./scripts/tasks.ps1 test-integration
```
Our last real run (the fallback model was rate-limited upstream, see section 10):
```
tests\integration\test_litellm_local.py ....                             [ 50%]
tests\integration\test_litellm_openrouter.py .F                          [ 75%]
tests\integration\test_pgvector.py ..                                    [100%]
FAILED tests/integration/test_litellm_openrouter.py::test_planner_falls_back_to_planner_fallback
================== 1 failed, 7 passed, 1 deselected in 6.37s ==================
```
and the fallback test alone, when the model was available:
```
tests\integration\test_litellm_openrouter.py .                           [100%]
======================= 1 passed, 8 deselected in 3.26s =======================
```

See the GPU after a reader call:
```powershell
ollama ps
```
```
NAME        ID              SIZE      PROCESSOR    CONTEXT    RUNNER      UNTIL
qwen3:8b    500a1f067a9f    6.2 GB    100% GPU     8192       llamacpp    4 minutes from now
```
100% on the GPU, context fixed at 8192, 6.2 GB of the 8 GB (weights plus the KV cache for 8192 tokens).

Look at which deployment answered (the headers from our probe of `reader`):
```
'x-litellm-model-name': 'ollama_chat/qwen3:8b', 'x-litellm-model-api-base': 'http://host.docker.internal:11434',
'x-litellm-model-group': 'reader', 'x-litellm-attempted-retries': '0', 'x-litellm-attempted-fallbacks': '0'
```

## 10. Common mistakes and debugging

- **Fallback test fails with HTTP 500, log says "temporarily rate-limited upstream".** This happened to us twice. Our routing worked: the log shows `model group 'planner' failed ... Fallback to planner-fallback also failed: litellm.RateLimitError ... is temporarily rate-limited upstream`. Free OpenRouter models are shared, and when they're busy OpenRouter returns 429. Wait and rerun only that test (`uv run pytest -m openrouter -k falls_back`), or pick a less busy free model for `PLANNER_FALLBACK_MODEL`. Don't "fix" it with more retries: each one burns daily quota.
- **`mock_testing_fallbacks` returns an error about mock params being disabled.** LiteLLM ≥ this version gates them; `general_settings.dangerously_allow_mock_testing_request_params: true` must be set.
- **Fallbacks silently never happen.** They were put under `litellm_settings`. On the proxy they belong in `router_settings.fallbacks`.
- **`rpm` seems ignored.** The routing strategy is still `simple-shuffle`; use `usage-based-routing-v2`.
- **Reader returns `<think>...</think>` or `reasoning_content`.** Thinking is on. Check `reasoning_effort: "none"` is in the reader's `litellm_params`. Note that any value other than `low/medium/high` turns it off.
- **Reader call fails with a connection error.** Ollama isn't running on the host (`ollama ps`). That's the fail-closed path working: start Ollama, don't add a fallback.
- **`ollama ps` shows `CPU/GPU` split or a different context.** Another client loaded the model with other settings. Only one model fits in 8 GB, so stop other Ollama clients.
- **401 with the right key.** `.env` was edited after `up`. Compose interpolates values only when it creates containers, so run `./scripts/tasks.ps1 up` again to recreate the container.
- **Quoting `docker run ... sh -c` from PowerShell 5.1 broke** (`syntax error: unexpected "do"`). PowerShell's native-argument quoting mangles nested quotes. We ran those inspection commands from Git Bash instead.

## 11. Interview questions

1. **Why put a gateway between your app and the models?** One API, one place for keys, timeouts, retries, rate limits, fallbacks and tracing. Code names a role (`reader`), not a provider, so swapping models is a config change.
2. **Why does the planner have a fallback but the reader doesn't?** The planner only sees the user's request, so failing over to another cloud model is safe. The reader sees untrusted document text, and a cloud fallback would leak it, so on failure it errors out. That's failing closed.
3. **How do retries, rpm limits and fallbacks interact?** Timeouts and provider errors trigger a retry on the same group, then the fallback group. Our own rpm cap fails fast without calling the provider, and that also triggers the fallback. Each real retry counts against the free quota, so retries are kept to 1.
4. **How did you prove thinking mode was off?** The reply had no `<think>` text and no `reasoning_content`, and the setting maps to Ollama's `think: false` in this LiteLLM version's source.
5. **How do you test a fallback without breaking a provider?** LiteLLM's `mock_testing_fallbacks` makes the primary fail without a network call, so only the fallback is a real request. The response headers show which group answered and how many fallbacks were attempted.

## 12. Further reading

- LiteLLM proxy config, fallbacks and routing: https://docs.litellm.ai/docs/proxy/configs and https://docs.litellm.ai/docs/routing
- LiteLLM Ollama provider: https://docs.litellm.ai/docs/providers/ollama
- OpenRouter rate limits: https://openrouter.ai/docs/api-reference/limits
- Simon Willison, "The lethal trifecta for AI agents": https://simonwillison.net/2025/Jun/16/the-lethal-trifecta/
