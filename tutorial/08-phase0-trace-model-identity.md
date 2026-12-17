# 08 · Phase 0 · Which model actually answered? Alias, resolved model and fallback on every trace

## 1. What we built

A small LiteLLM proxy plugin, `config/warden_trace_fields.py`, that runs inside the LiteLLM container. On **every** `litellm_request` generation in Langfuse it records:
- **metadata:** `model_alias`, `model_resolved`, `provider`, `fallback_used`, `first_tried_alias`, `first_tried_model` and `served_alias`. For Ollama calls it adds `vram_used_bytes`.
- **trace tags:** `alias:…`, `resolved:…`, `provider:…` and `fallback:true|false`, so you can filter in the UI.

It covers every caller of LiteLLM (smoke, tests, the future agents, promptfoo) without any change on their side.

## 2. Why this

Warden's code asks for **aliases**, never for models: `reader`, `planner`, `planner-fallback` (config/litellm.yaml). That's good design, because swapping a model is a one-line config change. But it breaks eval reproducibility if the alias is all the trace records:

- **The alias names a role, not a model.** `planner` meant `nvidia/nemotron-3-ultra-550b-a55b:free` this week. Next month `PLANNER_MODEL` may point elsewhere, and old traces still just say `planner`.
- **Fallbacks are silent.** If the primary fails, LiteLLM's router quietly calls `planner-fallback`, and the client still gets HTTP 200. Before this change, the column you'd naturally read was inconsistent: it showed `planner` on a normal call and the resolved ID only after a fallback (we saw both). Nothing said "this was a fallback" or "nemotron was tried first".
- **So an eval score could be credited to the wrong model.** For example: "the planner blocked 95% of attacks", when half the runs were answered by the fallback model. CLAUDE.md requires results with the exact model; this makes the trace say it too.

It's needed now, at the end of Phase 0, because Phase 1 onwards produces the first eval numbers, and every one of them should already be attributable.

## 3. How it works under the hood

### How a LiteLLM fallback works

```mermaid
sequenceDiagram
    participant C as Caller
    participant P as LiteLLM proxy
    participant R as Router
    participant A as planner deployment
    participant B as planner-fallback deployment
    participant L as Langfuse (OTel)
    C->>P: POST /v1/chat/completions model=planner
    P->>R: route model group "planner"
    R->>A: attempt (retries per num_retries)
    A-->>R: error (rate limit, 5xx, or mock_testing_fallbacks)
    R->>R: fallbacks: planner -> [planner-fallback]
    R->>B: same request, model group "planner-fallback"
    B-->>R: answer
    R-->>P: response (+ x-litellm-attempted-fallbacks: 1)
    P-->>C: HTTP 200
    P-)L: litellm_request span: our hook adds alias, resolved, fallback
```

1. The client sends `model: planner`. The proxy stores the original body as `litellm_params.proxy_server_request.body`.
2. The router picks a deployment of model group `planner`. On failure it retries (`num_retries`), then walks the `fallbacks` list and calls `planner-fallback` with the same messages. Each attempt carries its own `metadata.model_group`.
3. After the success, LiteLLM's logging runs. The OpenTelemetry logger opens the `litellm_request` span and calls `LangfuseOtelLogger.set_langfuse_otel_attributes(span, kwargs, response_obj)`.

Two facts in those `kwargs` are all we need. If the alias in the request body differs from the `model_group` that answered, a fallback happened. `kwargs["model"]` is the provider model that produced the answer.

### Our hook

`install()` wraps that one function:

```python
    def wrapped(span: Any, kwargs: Mapping[str, Any], response_obj: object) -> None:
        original(span, kwargs, response_obj)
        with contextlib.suppress(Exception):  # best-effort (D-011): keep LiteLLM's attributes
            record_on_span(span, kwargs)
```

LiteLLM's own attributes are written first, then ours. `trace_fields()` is a pure function:

```python
    served = _get(metadata, "model_group")
    requested = _get(body, "model") or served
    resolved = _get(kwargs, "model")
    ...
    fallback_used = bool(requested and served and requested != served)
```

`first_tried_model` comes from the running router's model list (`llm_router.get_model_list(model_name="planner")`). For Ollama calls, `vram_used_bytes` comes from Ollama's `/api/ps` (`size_vram` of the loaded model), with a 1-second timeout.

### How OTel attributes become Langfuse metadata and tags

Langfuse's OTLP endpoint maps span attributes by name:
- `langfuse.observation.metadata.<key>` becomes key `<key>` in that observation's **Metadata**. That's how `model_alias`, `fallback_used` and the rest appear on `litellm_request`.
- `langfuse.trace.tags` (a JSON list) becomes the **trace tags**. We read what LiteLLM already set (your `tags`, the User-Agent tags) and append ours, without duplicates.
- Any other attribute lands in metadata as `attributes.<name>`. That's why `attributes.llm.model_name` was already visible, buried among dozens of other keys.

**Tags vs metadata.**
- *Tags* are a flat list of short strings on the **trace**. Langfuse indexes them and lists every distinct value in the **Trace Tags** filter, so they're for *finding*: one click on `fallback:true` or `resolved:<id>`.
- *Metadata* is a key/value map on each **observation**. It keeps typed values: `fallback_used` is a real boolean and `vram_used_bytes` a number. It's for *reading the details* of one call, and can be filtered by key in the **Metadata** filter.

We write both: tags to find calls, metadata to read the exact values.

### Why the plugin is loaded this way

`config/litellm.yaml` lists `callbacks: ["warden_trace_fields.handler", "langfuse_otel"]`. LiteLLM imports `warden_trace_fields.py` from the folder next to its config file (`/app/`, where `docker-compose.yml` mounts it read-only). Creating `handler` installs the hook. The handler itself logs nothing.

## 4. How we did it

1. **Investigated first** (probe script, real output). A mocked-fallback call returned headers `x-litellm-model-group: planner-fallback`, `x-litellm-model-name: meta/muse-ember-1.1:free` and `x-litellm-attempted-fallbacks: 1`. But the trace had only `attributes.llm.model_name` and `llm.provider`: no alias and no fallback flag. The router's metadata JSON was cut off. *This probe spent 1 OpenRouter request:* `mock_response` did not carry over to the fallback call.
2. **Read the v1.113.2 source in the container.**
   - `opentelemetry.py` calls `LangfuseOtelLogger.set_langfuse_otel_attributes(span, kwargs, response_obj)` for the generation span, inside a `try`.
   - `langfuse_default_tags` can only copy existing metadata keys into tags.
   - `get_instance_fn` loads `module.instance` from the config folder.
3. **Wrote `config/warden_trace_fields.py`**, then mounted it in `docker-compose.yml` and listed it in `config/litellm.yaml`. Added `config` to pytest's `pythonpath`.
4. **Debugged VRAM with the real trace.** `vram_used_bytes` was empty. A temporary debug attribute showed LiteLLM had rewritten `api_base` to `http://host.docker.internal:11434/api/chat` by logging time, so `/api/ps` was requested at the wrong URL. `api_base_of()` now keeps only scheme, host and port, and a unit test covers it.
5. **Tests:**
   - `tests/test_trace_fields.py`: 12 unit tests (primary, fallback, reader, tag merge, VRAM, failed calls).
   - `tests/integration/test_trace_fields_live.py`: the reader test is free. The fallback test (`mock_testing_fallbacks`) and the real planner test (`disable_fallbacks`) spend 1 request each.
6. **Verified a day later and found a mislabel.**
   - `scripts/check_trace_fields.py` (read-only) found two `litellm_request` generations tagged `resolved:reader`. They were the *failed* calls from `test_reader_has_no_fallback_and_fails_closed` (level `ERROR`).
   - LiteLLM logs failures through the same span function, and on a failure `kwargs["model"]` is still the alias.
   - The plugin now records `model_resolved = None`, `call_failed: true` and tag `resolved:none` when the call failed or the "resolved" value is just an alias. Two unit tests cover it.
   - We didn't add a live test for it: since the restart, LiteLLM hasn't sent failed calls to Langfuse at all, so the failure trace itself is unreliable. That's another reason D-011 calls tracing best-effort.
7. **Hit a pytest gotcha.** The two test files were first both named `test_trace_fields.py`. Without `__init__.py` files, pytest can't import two modules with the same basename, so the whole unit run errored. We renamed the integration file to `..._live.py`.

## 5. Why we did it this way

| Option | What it would take | Why not (or why) |
| --- | --- | --- |
| **LiteLLM plugin wrapping the Langfuse attribute setter (chosen)** | ~150 lines in `config/` | One place, every caller, fields directly on `litellm_request`, filterable tags |
| Client wrapper in Warden code | A new `warden/llm/` package | Not in the build plan's layout (CLAUDE.md). Misses callers that hit LiteLLM directly (promptfoo). Could only add a *second* span after the call, since request metadata is fixed before routing |
| `langfuse_default_tags` in config | 1 line | Only copies existing metadata keys. Nothing in metadata says "fallback" or what was tried first |
| A second CustomLogger that edits metadata before `langfuse_otel` runs | Callback ordering | Depends on callback order and on LiteLLM passing the same dict to both; harder to prove |
| Response headers only (`x-litellm-model-name`, `attempted-fallbacks`) | Nothing | Right for the caller, but Langfuse never sees them |

## 6. Trade-offs

- **Gained:**
  - every trace names the exact model that answered, whether it was a fallback, and what was tried first;
  - one-click filters (`fallback:true`, `resolved:…`);
  - reader traces carry the model's VRAM on the same observation;
  - no caller has to remember anything.
- **Gave up:**
  - **We patch a LiteLLM internal.** A LiteLLM upgrade can rename it. The pin (D-006) means upgrades are deliberate, and `test_trace_fields_live.py` fails if the hook stops working. Run it on every LiteLLM upgrade.
  - **Best-effort.** If the hook raises, `contextlib.suppress` keeps the request and LiteLLM's own attributes; only our fields are missing. Evals must check that the field exists, not assume it.
  - **VRAM is the model's, not the GPU's.** `vram_used_bytes` is Ollama's `size_vram` (the model's footprint), read from inside the container, which can't run `nvidia-smi`. The smoke test's GPU-wide `vram_after_call` span stays.
  - **A small blocking call.** The Ollama `/api/ps` lookup is a synchronous HTTP call inside LiteLLM's logging, capped at 1 s.
  - **Failed calls.** When LiteLLM logs a failure, the hook marks it `call_failed: true` with no `model_resolved`, because no model answered. But failures aren't reliably exported to Langfuse at all, so don't count failures from traces; count them from HTTP status codes.
- **When to choose differently:** once Warden's own client exists and *every* caller goes through it, the client could record the same fields from response headers, and the patch could go. If LiteLLM ever adds native "attempted models" logging, use it.

## 7. Impact

- **Before:**
  - the generation's model column showed `planner` on a normal call and the resolved ID only after a fallback;
  - there was no fallback flag;
  - you couldn't filter fallback calls.
- **After:** all of the following were checked on real traces.
  - **Fallback test:** `fallback_used: true`, `model_alias: planner-fallback`, `model_resolved: meta/muse-ember-1.1:free`, `first_tried_alias: planner`, `first_tried_model: nvidia/nemotron-3-ultra-550b-a55b:free`.
  - **Reader:** `vram_used_bytes: 6194766806`.
  - **UI:** filter **Trace Tags → `fallback:true`** returns exactly that one call.
- **Tests:** unit tests went from 69 to 81, integration from 13 to 14 free tests, plus 2 OpenRouter tests.
- **OpenRouter requests used:** 3 (1 probe + 2 tests).
- **Next:** eval runners can group results by `model_resolved` and exclude or flag `fallback:true` runs.

## 8. Changes made

Created:
- `config/warden_trace_fields.py`
- `tests/test_trace_fields.py`
- `tests/integration/test_trace_fields_live.py`
- `tutorial/08-phase0-trace-model-identity.md`

Changed:
- `scripts/check_trace_fields.py`: read-only check of the latest reader, planner and fallback traces
- `scripts/carousel_screenshots.py`: headless screenshots for sharing, saved to `docs/assets/carousel/` (git-ignored)
- `config/litellm.yaml`: `callbacks: ["warden_trace_fields.handler", "langfuse_otel"]`
- `docker-compose.yml`: mounts `./config/warden_trace_fields.py:/app/warden_trace_fields.py:ro`
- `pyproject.toml`: `pythonpath = ["scripts", "config"]`
- `docs/system-design.md`: section 10
- `COMMANDS.md`, `tutorial/README.md`

## 9. Try it yourself

```powershell
docker compose up -d --wait litellm
uv run pytest -m integration tests/integration/test_trace_fields_live.py
```
The first command picks up the plugin; the second is the free reader test. Expect `1 passed`.

```powershell
uv run pytest -m openrouter tests/integration/test_trace_fields_live.py
```
Spends 2 OpenRouter requests. Expect `2 passed`.

In Langfuse (`http://localhost:3001`, project `warden-dev`):
1. **Tracing** (left sidebar) → **Filters** panel → expand **Trace Tags** → hover `fallback:true` → click **Only**. Equivalently, type `traceTags:"fallback:true"` in the search bar. Only fallback calls remain.
2. Click a row → the side panel opens on `litellm_request` → **Metadata** tab: `model_alias`, `model_resolved`, `provider`, `fallback_used`, `first_tried_alias`, `first_tried_model`, `served_alias` (and `vram_used_bytes` for reader calls).
3. The **Trace Tags** column shows `alias:…`, `resolved:…`, `provider:…`, `fallback:…`.
4. Direct link, both filters pre-applied (name = `litellm_request`, tag `fallback:true`): `http://localhost:3001/project/warden-dev/traces?filter=name%3BstringOptions%3B%3Bany+of%3Blitellm_request%2CtraceTags%3BarrayOptions%3B%3Bany+of%3Bfallback%253Atrue`

Check the newest trace of each kind without the UI (no model calls):

```powershell
uv run python scripts/check_trace_fields.py
```
Expect `1a reader: PASS`, `1b planner: PASS`, `1c fallback: PASS`, each with its fields.

Check the reader's **effective** context, not just the config:

```powershell
ollama ps
```
After a reader call, expect `CONTEXT 8192` and `100% GPU`. Why not trust `config/litellm.yaml`? `num_ctx: 8192` is only a request option LiteLLM forwards. What Ollama actually allocates depends on the request reaching it with that option. If a caller bypasses LiteLLM, the option is renamed in an upgrade, or the model was loaded earlier with another context, Ollama runs with something else (its default is 4096). `ollama ps` shows what's loaded right now, and that's what decides VRAM use and how much document text fits.

Screenshots for sharing (headless Chromium, dark, 1600×1000 at 2×, cropped so no sidebar, account name, top bar or path shows):

```powershell
uv run --with playwright==1.66.0 playwright install chromium
uv run --with playwright==1.66.0 python scripts/carousel_screenshots.py --vram-jump
```
`--vram-jump` unloads Qwen, waits 90 s, makes one local reader call and waits 60 s, so the Grafana graph shows the jump. `--only fallback planner list grafana` redoes some shots.

## 10. Common mistakes and debugging

- **The fields are missing on new traces.** Was LiteLLM restarted after the mount was added? `docker compose up -d --wait litellm` recreates it. Check the plugin loaded with `docker compose exec -T litellm python -c "import sys; sys.path.insert(0,'/app'); import warden_trace_fields as w; print(type(w.handler).__name__)"`, which should print `WardenTraceFields`.
- **`vram_used_bytes` is missing on reader traces.** We hit this: LiteLLM rewrites `api_base` to `.../api/chat` before logging. It's also missing if Ollama took longer than 1 s to answer `/api/ps`, or if the model was already unloaded.
- **A trace says `resolved:reader` (an alias).** That was a failed call logged before the `call_failed` fix. Recreate LiteLLM so it loads the current plugin. New failures show `resolved:none`.
- **`carousel_screenshots.py` times out on a locator.** Langfuse or Grafana changed its page structure. Run it with `--only <shot>` and adjust that one selector: the Grafana graph is `data-testid Panel header Graph` in Grafana 13.
- **`mock_response` doesn't make a fallback free.** We expected it to and it didn't: the fallback attempt reached OpenRouter. Budget 1 request per fallback test.
- **Pytest "import file mismatch" or a collection error.** Two test files have the same basename in different folders. Rename one.
- **After a LiteLLM upgrade, `test_trace_fields_live.py` fails.** The wrapped function probably moved. Re-read `integrations/opentelemetry.py` in the new image and update `install()`.

## 11. Interview questions

1. **Why isn't logging the model alias enough for evals?** An alias names a role. Its mapping changes over time, and a router fallback can silently serve another model. Results must be keyed to the exact model that answered, plus a flag for fallbacks, or scores get credited to the wrong model.
2. **How do LiteLLM fallbacks work?** The router tries the alias's deployments (with retries). On failure it walks the configured `fallbacks` list and re-sends the same request to the next model group. The client still sees HTTP 200; only headers like `x-litellm-attempted-fallbacks` reveal it.
3. **How did you get custom fields into Langfuse from LiteLLM?** We wrapped the function that sets the generation span's attributes. Langfuse maps `langfuse.observation.metadata.*` attributes to observation metadata and `langfuse.trace.tags` to trace tags.
4. **What's the risk of patching a library internal, and how do you contain it?** It can break on upgrade. We pin the version, keep the patch to one wrapped function, make it best-effort so requests never fail, and have an integration test that fails if the fields disappear.
5. **Why record VRAM on the reader trace?** It ties the call's cost to its memory footprint. On an 8 GB GPU with one model loaded at a time, that's what tells you whether a quantisation or context change fits.

## 12. Further reading

- LiteLLM reliability: retries and fallbacks: https://docs.litellm.ai/docs/proxy/reliability
- LiteLLM custom callbacks on the proxy: https://docs.litellm.ai/docs/proxy/logging#custom-callback-class-async
- Langfuse OpenTelemetry attribute mapping: https://langfuse.com/integrations/native/opentelemetry
- OpenTelemetry trace concepts (spans, attributes): https://opentelemetry.io/docs/concepts/signals/traces/
