# 06 · Phase 0 · One-command start and the Phase 0 smoke test

## 1. What we built

`./scripts/tasks.ps1 up` is now the one command that starts everything. It first checks that Ollama answers on the Windows host, then starts the 11 containers and waits for them to be healthy, then runs `doctor` and fails unless every service is reachable from both inside Docker and Windows.

`./scripts/tasks.ps1 smoke` (`scripts/smoke.py`) proves Phase 0's goal in one run:
- it calls `reader` (local Qwen) and `planner` (OpenRouter) once each, spending exactly **1** OpenRouter request (`--local-only` spends 0);
- it measures VRAM right after each call and attaches it to that call's Langfuse trace;
- it reads tokens, latency, model and VRAM back from Langfuse, checks them;
- it writes `evals/results/phase0-smoke-<UTC>.json`.

`doctor` can now tell "stale forward" from "another program took the port". Every integration test checks its services inside the Docker network first.

## 2. Why this

Phase 0's "done when" (Build Plan): *one command starts everything, and a call to each model shows up in Langfuse with tokens, latency and VRAM.* Until now each part was proven separately: tracing for the reader in tutorial 04, VRAM in Prometheus in tutorial 05. Nothing proved them **together, for both models, in one repeatable run**. That's what makes Phase 0 done, and what every later phase can rerun in about 10 seconds to know the foundation still works.

The results file matters from now on. CLAUDE.md says numbers only come from runs and are stored with model, quantisation, prompt version and commit. This is the first runner that does it, so the format is set before the real evals (Phase 2 onwards) need it.

## 3. How it works under the hood

### One smoke run, end to end

```mermaid
sequenceDiagram
    participant S as smoke.py (Windows)
    participant D as doctor
    participant L as LiteLLM :4000
    participant O as Ollama (host)
    participant OR as OpenRouter
    participant G as nvidia-smi (host)
    participant LF as Langfuse :3001
    S->>D: diagnose() (inside network + Windows), Ollama /api/version
    S->>L: reader, metadata.trace_id=T1, num_retries=0, disable_fallbacks=true
    L->>O: qwen3:8b
    L-->>S: answer + headers (model, retries=0, fallbacks=0)
    S->>G: VRAM used/total now
    S->>O: /api/ps (size_vram, context)
    S->>L: planner, trace_id=T2, same flags
    L->>OR: exactly one request
    L-->>S: answer
    S->>G: VRAM now
    L-)LF: OTel spans (async, batched)
    S->>LF: poll /api/public/v2/observations?traceId=T1 until litellm_request appears
    S->>LF: POST /api/public/otel/v1/traces: span vram_after_call (parent = that generation)
    S->>LF: poll until vram_after_call appears, read metadata back
    S->>S: evaluate checks, write results JSON, print table
```

1. **Preflight.** It reuses `doctor.diagnose()` and checks Ollama. If anything isn't OK it prints doctor's table and recovery steps (for example the stale-port ladder) and stops before calling any model.
2. **Calls.** It picks a random 32-hex `trace_id` for each call and sends it in the request's `metadata`. LiteLLM's `langfuse_otel` callback uses it as the real OpenTelemetry trace ID (`resolve_trace_id` in `integrations/langfuse/trace_id.py` keeps a valid 32-hex value as is). So the script knows each call's trace **before** the call.
3. **VRAM, right after each call.**
   - `nvidia-smi --query-gpu=name,memory.used,memory.total` on the host gives GPU-wide numbers.
   - For the reader, Ollama's `/api/ps` adds `size_vram` (bytes of the model in VRAM) and `context_length`.
4. **Read-back.** It polls Langfuse until the `litellm_request` generation exists, then attaches VRAM (next section) and polls again until that is visible.
5. **Checks** (pure function `evaluate_call`):
   - HTTP 200 and routed to the right alias;
   - exactly one upstream request;
   - a non-empty answer;
   - Langfuse has the trace, the right model, the same token counts LiteLLM returned, and latency > 0;
   - VRAM was measured and the metadata read back from Langfuse equals what was measured;
   - for the reader, the model is fully on the GPU.
6. **Results** (pure function `build_results`). The JSON is written only after everything is measured.

### How the VRAM metadata reaches the trace through OpenTelemetry

Request metadata is read when the call *starts*, but VRAM can only be measured after it *ends*. Langfuse v4 also refuses the old trace-update API: `GET /api/public/traces/{id}` answered *"This endpoint is not available on deployments running in Langfuse v4 events_only mode"*. So the script speaks OpenTelemetry itself. It posts one extra span, as OTLP/HTTP **JSON**, to the same endpoint LiteLLM uses:

```python
span = {
    "traceId": trace_id,  # the call's trace
    "spanId": secrets.token_hex(8),
    "parentSpanId": parent_span_id,  # the litellm_request generation
    "name": "vram_after_call",
    ...
    "attributes": attrs,  # langfuse.observation.metadata.vram_used_mib = 6218, ...
}
```

Langfuse maps every `langfuse.observation.metadata.<key>` attribute to `<key>` in that observation's metadata. Because the span carries the call's `traceId` and the generation as `parentSpanId`, the UI shows it nested under the model call. We proved the mechanism with a probe first: HTTP 200, then the observation came back with `{'source': 'probe', 'vram_used_mib': 6057}`.

### Why the results file records model, quantisation, prompt version and commit

A number is only useful if you can say what produced it. The same 23-token prompt gives different latency and VRAM with a different quantisation (Q4_K_M vs Q8), context length (8192 vs 40960 native), planner model (free models on OpenRouter change), prompt wording, or code. Each field answers "is this comparable to that earlier run?":
- **`models`**: exact routed IDs (`ollama_chat/qwen3:8b`, `nvidia/nemotron-3-ultra-550b-a55b:free`) and the GGUF details from Ollama's `/api/show`;
- **`prompt_version`**: bumped whenever `PROMPT` changes;
- **`git.commit`**: the code that ran. Here it's `"uncommitted"` with `dirty: true`, because the repo has no commits yet. We record that honestly instead of a made-up hash.

### Why the smoke test makes no retries

1. **Cost.** OpenRouter's free tier allows 50 requests a day, and failed calls count too. LiteLLM's router would retry once by default (`num_retries: 1`) and then fall back to `planner-fallback`, so one "call" could quietly be three requests. The request sends `num_retries: 0` and `disable_fallbacks: true`. We proved those flags work with a mocked failure: by default the response header showed `x-litellm-attempted-retries: 1`; with the flags, the mocked 429 came straight back.
2. **Honesty.** A smoke test that retries hides the flakiness it exists to show. If the free model is rate-limited, the run should say FAIL.

The script doesn't trust its own flags either. It reads `x-litellm-attempted-retries` and `x-litellm-attempted-fallbacks` from each response and fails `single_upstream_request` unless both are 0. `openrouter_requests` in the results file is computed from those headers, not assumed.

## 4. How we did it

1. **`up`** (`scripts/tasks.ps1`):
   ```powershell
   "up" {
       Assert-EnvFile
       Assert-Ollama
       Invoke-Step "docker" @("compose", "up", "-d", "--wait")
       Invoke-Step "uv" @("run", "python", "scripts/doctor.py")
   }
   ```
   `Assert-Ollama` calls `http://127.0.0.1:11434/api/version` with a 5 s timeout and stops with a clear message if Ollama isn't running. The Makefile gets the same via a `check-ollama` target.
2. **Doctor refinement.** When the Windows probe fails, `port_owners()` asks Windows who listens on the port (`Get-NetTCPConnection -State Listen -LocalPort N`, then the owning process). The pure function `classify()` then decides:
   - a Docker process (`com.docker.backend`, the real owner of all our ports) or no listener at all: **STALE PORT FORWARD**, naming the listener;
   - any other program: the new verdict **PORT TAKEN**, naming the program and its PID.
3. **`scripts/smoke.py`.** The pure part (data classes, `parse_nvidia_smi`, `find_ollama_model`, `strip_provider`, `upstream_requests`, `evaluate_call`, `build_results`, `otlp_vram_span`, `render_table`) sits above the I/O part (`call_model`, `measure_vram`, `trace_readback`, `preflight`, `main`). `--results-dir` lets tests write elsewhere.
4. **Tests.**
   - **Shared inside-first check.** `tests/integration/conftest.py` now has one helper, `check_reachable(name)`, and an autouse fixture. Every integration or OpenRouter test must declare `@pytest.mark.services(...)`, and an undeclared one fails. Declared services are checked inside the network first, then from Windows. A Windows-only failure reads *"... stale port forward: run ./scripts/tasks.ps1 doctor"*.
   - **Unit tests:**
     - `tests/test_smoke.py`, 23 tests: parsers, check evaluation, results builder, OTLP body;
     - `tests/test_doctor.py`, 8 new: port owners and PORT TAKEN.
   - **Integration:** `tests/integration/test_smoke_local.py` runs `smoke.py --local-only` into a temporary folder.
5. **A real bug the smoke test found in itself.** The first full run failed one check:
   ```
   planner  langfuse_tokens           FAIL    input=23, output=3 (LiteLLM said 23/39)
   ```
   Langfuse had `{"input": 23, "output": 3, "total": 62, "output_reasoning_tokens": 36}`. The planner is a reasoning model: LiteLLM's `completion_tokens` (39) counts reasoning plus answer, while Langfuse splits them (3 + 36). The fix compares LiteLLM's count with `output + output_reasoning_tokens` and records both in the results file. A unit test reproduces those exact numbers. That FAIL results file is kept as a real record.

## 5. Why we did it this way

| Choice | Alternatives | Why this one |
| --- | --- | --- |
| A smoke script with a results file | Only checking healthchecks | Healthy containers don't prove a model call is routed, traced and measured. "Done when" is about calls showing up in Langfuse |
| `smoke.py` + a pytest wrapper | A pytest-only smoke test | The smoke run is a *measurement*: it must write a results JSON, print a table and spend its one OpenRouter request only when you choose. Pytest is the wrong home for that, but `test_smoke_local.py` still runs it |
| VRAM on the trace | VRAM in Prometheus only | Prometheus has VRAM over time but doesn't know which call it belongs to. "Shows up in Langfuse with ... VRAM" needs it next to the call's tokens and latency |
| Host `nvidia-smi` for VRAM | A Prometheus query | Prometheus samples every 15 s, so its latest value can be from *before* the call; `nvidia-smi` reads the GPU at the moment we ask. Prometheus is still the source for graphs |
| Follow-up OTel child span | LiteLLM request metadata | Metadata is fixed when the request starts; VRAM is measured after it ends |
| Follow-up OTel child span | Langfuse's older trace-update API | Not available in v4 "events_only mode" (we got that 404) |
| Choosing `trace_id` up front | Searching Langfuse by session or time | Exact and race-free: the script knows where its call landed |
| `num_retries: 0`, `disable_fallbacks: true`, checked via headers | Trusting the config | Router config retries and falls back; only the response headers prove what happened |
| PORT TAKEN as a sixth verdict | Folding it into STALE PORT FORWARD | The fixes differ: restarting Docker doesn't help when another program holds the port |

## 6. Trade-offs

- **Gained:**
  - one command to start, one to prove;
  - a results format with provenance;
  - VRAM attached to each call;
  - a guaranteed OpenRouter cost per run;
  - every integration test now separates service faults from port-forward faults.
- **Gave up / costs:**
  - **`up` is slower.** Doctor adds a few seconds, and `up` now fails on a stale forward, where before it "succeeded" while being unusable from Windows.
  - **VRAM is GPU-wide.** `vram_used_mib` includes anything else on the GPU (the Windows desktop, a browser). Only `ollama_size_vram_mib` is per-model, and only for the reader.
  - **The VRAM span is our own observation, not a field of the generation.** It's nested under the call in the UI, but a Langfuse filter on the generation's own metadata won't find VRAM.
  - **No retries means a flaky free model fails the full smoke.** That's intended, but it may need a rerun, which costs one more request.
  - **Traces contain reasoning text.** The planner's raw span stores OpenRouter's `choices`, including the model's hidden reasoning. Fine for the planner (it sees only the user's request, D-001), but worth knowing before Phase 5.
  - **Commit hash is `"uncommitted"`** until the first commit.
- **Choose differently when:** with streaming calls, measure TTFT from the stream. With several GPUs, record every GPU. For long agent runs, sample VRAM *during* the call (Prometheus range queries), not just after.

## 7. Impact

- **Phase 0 "done when" is met** (checked against the real runs below):
  - *one command starts everything:* `./scripts/tasks.ps1 up` after a full `down` went Ollama check, then 11 containers healthy, then doctor `All OK.`, exit 0;
  - *a call to each model shows up in Langfuse with tokens, latency and VRAM:* the full smoke run passed 23/23 checks, and the Langfuse UI shows both traces with VRAM metadata.
- Real numbers from `evals/results/phase0-smoke-20261211T183258Z.json`:

  | Call | Model | Tokens in / out | Latency (Langfuse) | VRAM used / total | Ollama model in VRAM |
  | --- | --- | --- | --- | --- | --- |
  | reader | `ollama_chat/qwen3:8b` (Q4_K_M, 8.2B, context 8192 of native 40960) | 23 / 2 | 0.157 s | 6218 / 8151 MiB | 5908 of 5908 MiB (100% on GPU) |
  | planner | `nvidia/nemotron-3-ultra-550b-a55b:free` | 23 / 17 (3 answer + 14 reasoning) | 1.156 s | 6218 / 8151 MiB | n/a |

  `openrouter_requests: 1`, `attempted_retries: 0`, `attempted_fallbacks: 0` for both calls.
- **Tests:**
  - unit: 63, up from 32 (31 new for smoke.py and the doctor refinement);
  - integration: 13, up from 12;
  - every integration test now runs the inside-first check.

## 8. Changes made

Created:
- `scripts/smoke.py`
- `tests/test_smoke.py`
- `tests/integration/test_smoke_local.py`
- `tutorial/06-phase0-one-command-smoke-test.md`
- Results: `evals/results/phase0-smoke-20261211T183149Z.json` (local-only, PASS), `...183207Z.json` (full, FAIL: the reasoning-token check bug), `...183258Z.json` (full, PASS)

Changed:
- `scripts/tasks.ps1`: `Assert-Ollama`, doctor after `up`, `smoke` (passes extra arguments through)
- `Makefile`: `check-ollama`, doctor after `up`, `smoke` (`make smoke ARGS=--local-only`)
- `scripts/doctor.py`: `port_owners`, `parse_port_owners`, `describe_owners`, `PORT_TAKEN` verdict and recovery text
- `tests/test_doctor.py`: owner tests
- `tests/integration/conftest.py`: `check_reachable` plus the autouse `services` check, replacing the `assert_reachable` fixture
- All integration test modules: `pytest.mark.services(...)`
- `pyproject.toml`: `services` marker
- `COMMANDS.md`, `tutorial/README.md`

## 9. Try it yourself

```powershell
./scripts/tasks.ps1 down
./scripts/tasks.ps1 up
```
Expect `Ollama 0.40.21 is answering ...`, then the Compose output, then doctor's table ending `All OK.`. With Ollama closed, `up` stops before Compose with "Ollama is not answering ...".

```powershell
./scripts/tasks.ps1 smoke --local-only
```
Expect 13 `PASS` lines and `Smoke PASS (local-only): OpenRouter requests used: 0`.

```powershell
./scripts/tasks.ps1 smoke
```
Spends one OpenRouter request. Expect 23 `PASS` lines and `OpenRouter requests used: 1`. Then open the printed results file, and in Langfuse (`http://localhost:3001`, project `warden-dev`, Tracing) find traces `phase0-smoke-reader` and `phase0-smoke-planner`. Each has a `vram_after_call` observation whose metadata holds `vram_used_mib`, `vram_total_mib`, `source` and `measured_at` (plus `ollama_size_vram_mib` for the reader).

```powershell
uv run pytest -m integration
./scripts/tasks.ps1 test
```
Expect `13 passed` and `63 passed`.

## 10. Common mistakes and debugging

- **Smoke says a token mismatch for a reasoning model.** Langfuse splits completion tokens into `output` and `output_reasoning_tokens`; LiteLLM's `completion_tokens` counts both. Compare the sum. (We hit this; see section 4.)
- **`up` fails with "Ollama is not answering".** Ollama runs on Windows, not in Compose. Start the Ollama app or `ollama serve`, then run `up` again.
- **`up` ends with doctor not OK although every container is healthy.** Doctor's table says which case it is:
  - STALE PORT FORWARD: follow the ladder in COMMANDS.md section 10;
  - PORT TAKEN: the note names the program and PID holding the port;
  - SERVICE PROBLEM "still starting": wait a minute and run `doctor`.
- **The smoke planner call fails with 429 or "rate-limited upstream".** Free OpenRouter models get rate-limited. The smoke run doesn't retry on purpose; wait and rerun (one more request), or switch `PLANNER_MODEL`.
- **VRAM metadata never appears.** Check the OTLP post isn't rejected: Langfuse needs the project key pair as basic auth, a 32-hex `traceId` and a 16-hex `spanId`. Its reply to a good post starts with `{"name":"otel-ingestion-job"...}`.
- **An integration test fails with "must declare @pytest.mark.services(...)".** Add the marker with the Compose services the test needs.
- **The results show `"commit": "uncommitted"`.** Correct until the first commit. After that it shows the hash, with `dirty: true` if there are uncommitted changes.
- **`./scripts/tasks.ps1 smoke --local-only` treats the flag oddly.** Extra arguments are passed through by `ValueFromRemainingArguments`; no `--` separator is needed in PowerShell.

## 11. Interview questions

1. **What does your smoke test prove that a healthcheck doesn't?** That a real call to each model is routed to the right deployment, makes exactly one upstream request, and appears in the tracing system with matching token counts, latency and VRAM. That's the whole path, not just "the process is up".
2. **How did you attach a measurement taken after a call to that call's trace?** We chose the OpenTelemetry trace ID before the call and passed it through LiteLLM. Afterwards we posted our own OTLP span into the same trace, parented to the model-call span, with the numbers as Langfuse metadata attributes, then read them back to verify.
3. **Why no retries in a smoke test?** Retries cost money (free quota counts failures) and hide flakiness. We disabled them per request and verified with LiteLLM's response headers that none happened.
4. **What makes a result reproducible?** Recording what produced it: exact model IDs, quantisation, context length, prompt version, code commit and a dirty flag, alongside numbers that were all measured in that run.
5. **Your test failed on the first real run. What happened?** The planner is a reasoning model: LiteLLM counted 39 completion tokens, while Langfuse split them into 3 answer and 36 reasoning. The check was wrong, not the stack. We fixed it and added a unit test with those exact numbers.

## 12. Further reading

- OTLP specification, JSON encoding over HTTP: https://opentelemetry.io/docs/specs/otlp/#json-protobuf-encoding
- Langfuse OpenTelemetry attribute mapping: https://langfuse.com/integrations/native/opentelemetry
- LiteLLM reliability (retries and fallbacks): https://docs.litellm.ai/docs/proxy/reliability
- Ollama API (`/api/ps`, `/api/show`): https://github.com/ollama/ollama/blob/main/docs/api.md
