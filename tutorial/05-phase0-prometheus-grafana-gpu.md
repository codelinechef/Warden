# 05 · Phase 0 · Prometheus, Grafana, the GPU exporter and `doctor`

## 1. What we built

Three monitoring services in `docker-compose.yml`:
- **`gpu-exporter`** (`nvidia_gpu_exporter` 2.2.0) turns `nvidia-smi` readings into Prometheus metrics. It reaches the laptop's RTX 5060 through Docker Desktop's WSL2 GPU support.
- **`prometheus`** (v3.16.0) scrapes itself and the exporter every 15 s and keeps 15 days of data. It is reachable only at `127.0.0.1:9090`.
- **`grafana`** (13.4.0) is reachable only at `127.0.0.1:3002`. It has sign-up, anonymous access and phone-home checks turned off, and the Prometheus data source plus one "VRAM used vs total" panel are provisioned from files.

We also built **`scripts/doctor.py`** (`./scripts/tasks.ps1 doctor`). It checks every service from inside the Docker network and from Windows, and tells a real service fault apart from Docker Desktop's **stale port forward** on Windows. It found a real stale forward while we were building it.

## 2. Why this

Langfuse (tutorial 04) answers "what happened in *this* run?". Phase 0 also has to show **VRAM**, and later phases need "how is the system doing *over time*?": requests, p95 latency, blocked actions, tokens, GPU. That is a metrics question, and Prometheus plus Grafana is the standard answer (system-design.md section 10).

VRAM matters on this laptop: the GPU has 8 GB, Qwen 8B takes about 6 GB of it, and system-design.md plans an alert at 7.5 GB. Without a time series of VRAM, "one model at a time, fixed context" is a guess.

`doctor` is needed now because the stack has grown to 11 containers and five published ports. The Windows + Docker Desktop port-forward bug (COMMANDS.md section 10) looks exactly like a crashed service but isn't one. Every later phase would otherwise lose time to it.

**Metrics vs traces.** A Langfuse trace is one record per event, with content: *this* call, this prompt, 23 tokens, 0.29 s. A Prometheus metric is a number sampled over time, with labels and no content: VRAM used every 15 s. Traces explain one run. Metrics show trends and drive dashboards and alerts, and they're cheap enough to keep for every second of every day.

## 3. How it works under the hood

### Prometheus's pull model

```mermaid
flowchart LR
    subgraph Docker network warden_default
        GE[gpu-exporter :9835<br/>runs nvidia-smi on each scrape] -->|GET /metrics every 15s| P[(prometheus :9090<br/>time-series DB, 15d)]
        P -->|GET /metrics itself| P
        G[grafana :3000] -->|PromQL over HTTP| P
    end
    GPU[(RTX 5060<br/>via WSL2 GPU driver)] --- GE
    U[You on Windows] -->|127.0.0.1:3002| G
    U -->|127.0.0.1:9090| P
```

- **Targets.** Prometheus *pulls*: every `scrape_interval` it sends `GET /metrics` to each target listed in `monitoring/prometheus/prometheus.yml`. A target only has to serve plain text. If a scrape fails, Prometheus records `up{job="gpu"} = 0`, so "the exporter is down" is itself a metric.
- **Time series and labels.** Each line of `/metrics` is a *sample*: a metric name, labels, and a number. Prometheus stores one *time series* per unique name+label set and appends a (timestamp, value) pair at each scrape. From our stack:
  ```
  {"__name__":"nvidia_smi_memory_used_bytes","instance":"gpu-exporter:9835","job":"gpu","uuid":"146963db-a298-3a90-6dea-5d381b2802c0"} => 0
  ```
  Prometheus added `job` and `instance` itself, from the scrape config. `uuid` comes from the exporter.
- **Info metrics.** The GPU's *name* is not on the memory series. It sits on a separate series with value 1 whose labels carry descriptive facts:
  ```
  nvidia_smi_gpu_info{name="NVIDIA GeForce RTX 5060 Laptop GPU", driver_version="621.47", driver_model_current="WDDM", cuda_version="13.5", ...}
  ```

### How the exporter turns `nvidia-smi` into metrics

On each scrape the exporter runs `nvidia-smi --query-gpu=<fields> --format=csv` and converts every column into a metric. It changes units so names follow Prometheus conventions (`memory.used [MiB]` becomes `nvidia_smi_memory_used_bytes`, and percentages become `_ratio`). The container gets the GPU through a Compose **device reservation**:
```yaml
deploy:
  resources:
    reservations:
      devices:
        - driver: nvidia
          count: all
          capabilities: [gpu]
```
Docker Desktop's WSL2 backend passes the Windows NVIDIA driver into the Linux VM, and the NVIDIA container runtime injects `nvidia-smi` and its libraries into the container. We verified that first:
```
name, memory.used [MiB], memory.total [MiB], driver_version
NVIDIA GeForce RTX 5060 Laptop GPU, 0 MiB, 8151 MiB, 621.47
```

### What the VRAM PromQL query does

```promql
nvidia_smi_memory_used_bytes * on(uuid) group_left(name) nvidia_smi_gpu_info{name=~".*RTX 5060.*"}
```
1. `nvidia_smi_gpu_info{name=~".*RTX 5060.*"}` keeps the info series whose `name` label matches the regex. Its value is 1.
2. `* on(uuid)` matches each memory series with the info series that has the same `uuid` label.
3. `group_left(name)` copies the `name` label from the right-hand side onto the result.
4. Multiplying by 1 leaves the value unchanged.

The result is VRAM used in bytes, labelled with the GPU's name and filtered to our card. Swapping `memory_used` for `memory_total` gives the capacity line. With one GPU the join looks like overkill; it keeps working if a second GPU (or an eGPU) appears.

### Grafana provisioning

At start-up Grafana reads YAML from `/etc/grafana/provisioning/`. We mount `monitoring/grafana/provisioning` there read-only:
- `datasources/prometheus.yml` creates the data source with a fixed `uid: prometheus`, `editable: false`.
- `dashboards/warden.yml` tells Grafana to load every JSON file in `/var/lib/grafana-dashboards` (our `monitoring/grafana/dashboards`) into a "Warden" folder.

The configuration lives in git, not in Grafana's database. Wipe the `grafana_data` volume and the same data source and dashboard come back on the next start.

### How Docker Desktop forwards a Windows port, and what "stale" means

```mermaid
flowchart LR
    C[Client on Windows<br/>127.0.0.1:4000] --> B[com.docker.backend.exe<br/>listening on Windows]
    B -->|vsock / internal link| V[WSL2 VM: Docker engine]
    V --> K[container litellm :4000]
```
`ports: "127.0.0.1:4000:4000"` doesn't open anything in Windows' own network stack directly. Docker Desktop's Windows process listens on 127.0.0.1:4000 and relays each connection across a link into the WSL2 VM, where the engine hands it to the container.

After `wsl --shutdown` under a running Docker Desktop, a Docker Desktop restart, or sleep, the VM side can be rebuilt while the Windows listener keeps its old, dead link. The listener still **accepts** your TCP connection, because it is alive. When it tries to relay, there's nothing behind it, so it **closes** the connection without a byte of reply. From Windows that reads as "The underlying connection was closed unexpectedly". From inside the Docker network the service is perfectly fine.

So the test is: probe from inside the network and from Windows. If the inside works and Windows gets an accept followed by a close, the problem is the forward.

### How `doctor` decides

1. `docker info` shows whether the engine is up at all.
2. `docker compose ps -a --format json` gives each container's state and health.
3. A throwaway, pinned `curlimages/curl` container on `warden_default` probes all services in parallel by their Compose names. It uses HTTP health URLs, and for Postgres a protocol-level check: the 8-byte **SSLRequest**, to which a live server replies with one byte, `N` or `S`.
4. From Windows it makes the same probes against `127.0.0.1:<host port>`, with a 3 s timeout. For Postgres a plain TCP connect would *pass* on a stale forward, so it also sends the SSLRequest and needs the reply byte.
5. It parses `netsh interface ipv4 show excludedportrange protocol=tcp`.
6. The pure function `classify()` checks causes in order, so an earlier cause explains later symptoms:

   | Order | If... | Verdict |
   | --- | --- | --- |
   | 1 | the host port is inside an excluded range | PORT RESERVED |
   | 2 | the container isn't running | NOT RUNNING |
   | 3 | it's unhealthy, or fails inside the network | SERVICE PROBLEM |
   | 4 | it works inside but Windows gets closed/refused/timeout | STALE PORT FORWARD |
   | 5 | otherwise | OK |

## 4. How we did it

1. **Carry-overs from P0.4.**
   - `LANGFUSE_TRACING_ENVIRONMENT: dev` on LiteLLM. Checking it showed only half the trace was labelled: the generation said `dev`, but its child span `raw_gen_ai_request` still said `production`. LiteLLM's source shows child spans fall back to the OTel resource attribute `deployment.environment`, read from `OTEL_ENVIRONMENT_NAME` with a default of `"production"`. With both variables set, a new trace showed `env= dev` on both observations.
   - CLAUDE.md now says `COMMANDS.md` is at the repo root and new sections go above "Daily use".
2. **Port check** (`netsh ... excludedportrange`). The excluded ranges are 13508, 50000–50059 and 51264–51878, so 3001, 3002, 4000, 5432, 9090 and 9835 are all free.
3. **Pulled and pinned** each image and recorded its digest in a comment next to the tag (`docker image inspect --format "{{index .RepoDigests 0}}"`).
4. **Checked LiteLLM's metrics.** In v1.113.2 `integrations/prometheus.py` has no license check ("Always initialize label_filters, even for non-premium users"), and `prometheus_client` imports. But `/metrics` requires auth by default (`require_auth_for_metrics_endpoint: Optional[bool] = True`), and without a database the only key it accepts is the master key. We didn't add the scrape (see section 5).
5. **Services.** Highlights from `docker-compose.yml`:
   ```yaml
   prometheus:
     command:
       - --config.file=/etc/prometheus/prometheus.yml
       - --storage.tsdb.path=/prometheus
       - --storage.tsdb.retention.time=15d
       # No --web.enable-lifecycle / --web.enable-admin-api: nobody can reload, shut down or
       # delete data over HTTP.
   grafana:
     environment:
       GF_USERS_ALLOW_SIGN_UP: "false"
       GF_AUTH_ANONYMOUS_ENABLED: "false"
       GF_SECURITY_DISABLE_GRAVATAR: "true" # no avatar lookups to gravatar.com
       GF_ANALYTICS_REPORTING_ENABLED: "false"
       GF_ANALYTICS_CHECK_FOR_UPDATES: "false"
   ```
   Healthchecks: Prometheus and Grafana use `wget` against `/-/healthy` and `/api/health`. The exporter image has **no shell and no HTTP client** (`exec: "sh": executable file not found`), so its healthcheck runs `nvidia-smi -L`, which proves GPU access. Prometheus's `up` metric proves the HTTP side, and the integration test checks it.
6. **Doctor** (`scripts/doctor.py`): pure functions `parse_excluded_ranges`, `reserved_range_for`, `parse_compose_ps`, `build_inside_script`, `parse_inside_output`, `classify`, `render`. Docker, `netsh` and socket I/O live in a separate block below them. `pyproject.toml` gets `pythonpath = ["scripts"]` so tests can `import doctor`.
7. **Integration test rule** (`tests/integration/conftest.py`, fixture `assert_reachable`):
   ```python
   inside = doctor.probe_inside([service])[name]
   if inside is not doctor.Probe.OK:
       pytest.fail(f"{name} fails inside the Docker network ({inside}): service problem; ...")
   windows = doctor.probe_windows(service)  # SKIPPED for internal-only services
   if windows not in (doctor.Probe.OK, doctor.Probe.SKIPPED):
       pytest.fail(
           f"{name} works inside the Docker network but not from Windows ({windows}): "
           "stale port forward: run ./scripts/tasks.ps1 doctor"
       )
   ```
   It's used by the four new tests in `tests/integration/test_monitoring.py`.

## 5. Why we did it this way

| Choice | Alternatives | Why this one |
| --- | --- | --- |
| `nvidia_gpu_exporter` | NVIDIA DCGM exporter | DCGM targets data-centre GPUs on Linux hosts; it isn't supported on GeForce laptop GPUs under WSL2. `nvidia-smi` works here, so an exporter built on it does too |
| An exporter | Reading `nvidia-smi` from our own code | We'd rebuild parsing, units and an HTTP endpoint, and VRAM would only be measured while our code runs |
| Local Grafana | Grafana Cloud | Keeps metrics on the laptop (D-001), works offline, no account. Cloud would ship data out and add a dependency to every demo |
| Exporter in Docker | Native Windows exporter scraped at `host.docker.internal:9835` | The brief's fallback. Not needed: GPU passthrough works, and in Docker the exporter is pinned, healthchecked and starts with `up` |
| No LiteLLM scrape yet | Give Prometheus the master key, or set `require_auth_for_metrics_endpoint: false` | The master key can call models and spend OpenRouter quota; an unauthenticated `/metrics` exposes spend and key hashes to anything on loopback. Both weaken a defence for metrics we don't need until there's traffic. Revisit in Phase 9 |
| `doctor` in Python | A bash script | Bash isn't native on Windows, and Python gives us unit-testable pure functions |
| `doctor` | Compose healthchecks alone | A healthcheck runs *inside* the container, so it stays green during a stale forward. That gap is exactly the bug |
| Probe with a throwaway curl container | `docker compose exec` into a service | It doesn't depend on any one service being up or having a client, and it's pinned by digest |
| Postgres SSLRequest probe | TCP connect only | A stale forward *accepts* the connection; only a protocol reply proves the server is behind it |

## 6. Trade-offs

- **Gained:** VRAM and GPU utilisation as time series, a dashboard as code, and one command that separates "service broken" from "Windows forward broken" and prints the fix.
- **Gave up / costs:**
  - **RAM:** about 346 MiB for the three new containers (section 7).
  - **Doctor speed:** about 3–5 s per run. The in-network curl container waits up to 2 s on the Postgres probe.
  - **Exporter healthcheck** proves GPU access, not its HTTP endpoint. That's covered by Prometheus `up` and the tests instead.
  - **Ambiguous Windows timeouts.** Doctor files REFUSED and TIMEOUT from Windows under STALE PORT FORWARD too. The recovery ladder is the same, but a firewall or another program on the port could cause them. A Windows reply with the wrong status is reported as SERVICE PROBLEM with "another program?".
  - **No LiteLLM metrics yet**, so tokens and latency per model are only in Langfuse for now.
  - **Grafana admin password** is applied only on first start; changing `.env` later doesn't change it (use `grafana cli admin reset-admin-password` inside the container).
- **Choose differently when:** on a Linux server with data-centre GPUs, use DCGM. With several machines, push to a shared Prometheus or use remote-write. In a team, put Grafana behind SSO.

## 7. Impact

- Phase 0 "done when" now has its last missing piece: VRAM. Each model call is in Langfuse (tutorial 04) and VRAM is in Prometheus.
- **VRAM change during a reader call** (Prometheus `query_range`, 15 s steps):
  ```
  before (Qwen unloaded): sample at 23:32:28 = 0 MiB
  reader call: HTTP 200 in 15.8s
  after (Qwen loaded):    sample at 23:33:04 = 6057 MiB
  range (15 s steps): 6057, 6057, 6057, 0, 4735, 6057 MiB
  ```
  Read it as: loaded, `ollama stop`, mid-load (4735 MiB), fully loaded again. `ollama ps` agrees: `qwen3:8b 6.2 GB 100% GPU 8192`.
- **Doctor's first real catch.** While we were building it, the three long-running containers had stale forwards and the freshly created ones didn't:
  ```
  postgres (127.0.0.1:5432)      running/healthy  ok      closed   STALE PORT FORWARD  works inside the network; Windows side closed
  litellm (127.0.0.1:4000)       running/healthy  ok      closed   STALE PORT FORWARD  works inside the network; Windows side closed
  langfuse-web (127.0.0.1:3001)  running/healthy  ok      closed   STALE PORT FORWARD  works inside the network; Windows side closed
  prometheus (127.0.0.1:9090)    running/healthy  ok      ok       OK
  grafana (127.0.0.1:3002)       running/healthy  ok      ok       OK
  ```
  A manual check agreed: `Windows -> 4000: The underlying connection was closed: The connection was closed unexpectedly.` while `inside -> 4000: b'"I\'m alive!"'`. Ladder step 1 (`down`, `up`) fixed it; doctor then printed `All OK.` and exited 0.
- **Tests:** integration 12 (was 8), unit 32 (was 1).
- **RAM** (`docker stats --no-stream`, idle, Qwen loaded on the GPU):

  | Container | RAM |
  | --- | --- |
  | grafana | 256.1 MiB |
  | gpu-exporter | 48.3 MiB |
  | prometheus | 41.9 MiB |
  | *new total* | *≈ 346 MiB* |
  | langfuse-web | 952.2 MiB |
  | litellm | 796.8 MiB |
  | clickhouse | 555.3 MiB (limit 3 GiB) |
  | langfuse-worker | 426.2 MiB |
  | minio | 81.21 MiB |
  | langfuse-postgres | 42.85 MiB |
  | postgres | 25.77 MiB |
  | redis | 8.191 MiB |
  | **Stack total** | **≈ 3.16 GiB** |

  The Docker VM limit read 9.713 GiB at the time. Qwen's ~6 GB is in VRAM, on Windows, outside the VM.

## 8. Changes made

Created:
- `monitoring/prometheus/prometheus.yml`
- `monitoring/grafana/provisioning/datasources/prometheus.yml`
- `monitoring/grafana/provisioning/dashboards/warden.yml`
- `monitoring/grafana/provisioning/plugins/.gitkeep`, `monitoring/grafana/provisioning/alerting/.gitkeep` (empty folders, so Grafana stops logging "no such file" errors)
- `monitoring/grafana/dashboards/gpu.json`
- `scripts/doctor.py`
- `tests/test_doctor.py`
- `tests/integration/test_monitoring.py`
- `tutorial/05-phase0-prometheus-grafana-gpu.md`

Changed:
- `docker-compose.yml`: three services and the `prometheus_data` and `grafana_data` volumes; LiteLLM gets `LANGFUSE_TRACING_ENVIRONMENT` and `OTEL_ENVIRONMENT_NAME` set to `dev`
- `scripts/tasks.ps1`, `Makefile`: `doctor`; `GRAFANA_ADMIN_PASSWORD` is now a required key
- `pyproject.toml`: `pythonpath = ["scripts"]`
- `tests/integration/conftest.py`: the `assert_reachable` fixture
- `CLAUDE.md`: COMMANDS rule only
- `COMMANDS.md`, `tutorial/README.md`

Removed: `monitoring/.gitkeep` (the folder now has real content).

New commands: `./scripts/tasks.ps1 doctor`, `make doctor`.

## 9. Try it yourself

```powershell
netsh interface ipv4 show excludedportrange protocol=tcp
./scripts/tasks.ps1 up
./scripts/tasks.ps1 doctor
```
Expect `All OK.` and exit code 0 (`$LASTEXITCODE`).

```powershell
Invoke-RestMethod "http://127.0.0.1:9090/api/v1/query?query=nvidia_smi_memory_used_bytes" | ConvertTo-Json -Depth 6
```
Expect one result with `job: gpu`; the value is bytes of VRAM in use (0 when no model is loaded).

Open `http://127.0.0.1:9090/targets`: both `gpu` and `prometheus` should be **UP**. Open `http://127.0.0.1:3002`, sign in as `admin` with `<GRAFANA_ADMIN_PASSWORD>`, then go to Dashboards, Warden, **GPU**. Or use Explore with the query from section 3 and watch the line jump by about 6 GB when you call the reader after `ollama stop qwen3:8b`.

See NOT RUNNING:
```powershell
docker compose stop grafana
./scripts/tasks.ps1 doctor     # grafana ... NOT RUNNING  container state: exited ; exit 1
./scripts/tasks.ps1 up
```

```powershell
uv run pytest -m integration    # 12 passed
./scripts/tasks.ps1 test        # 32 passed
```

## 10. Common mistakes and debugging

- **Healthy containers, but Windows calls fail with "The underlying connection was closed unexpectedly" (stale port forward).**
  - *Symptom:* `ps` shows `(healthy)`; `Invoke-RestMethod http://127.0.0.1:4000/...` fails; Python says "Server disconnected without sending a response".
  - *Cause:* after `wsl --shutdown` under a running Docker Desktop, a Docker Desktop restart, or sleep, Docker Desktop's Windows-side listener survives but its link into the WSL2 VM is gone. It accepts and then closes.
  - *How doctor tells:* `INSIDE ok`, `WINDOWS closed`, verdict `STALE PORT FORWARD`. A real fault fails *inside* too and becomes `SERVICE PROBLEM`. Integration tests say "stale port forward: run ./scripts/tasks.ps1 doctor" instead of blaming the service.
  - *Recovery ladder* (COMMANDS.md section 10; rerun doctor after each step):
    1. `./scripts/tasks.ps1 down`, then `./scripts/tasks.ps1 up`. This fixed it for us.
    2. Docker Desktop tray, **Restart**, then `up`.
    3. Quit Docker Desktop fully, `wsl --shutdown`, reopen Docker Desktop, `up`, then wait about 60 s for Langfuse.
  - *Prevention:* quit Docker Desktop before `wsl --shutdown`, turn off Resource Saver, run `down` before closing the lid.
- **`./scripts/tasks.ps1 down *> $null` aborts with `NativeCommandError`.** Windows PowerShell 5.1 turns Docker's stderr progress lines into errors when you redirect them, and `tasks.ps1` sets `$ErrorActionPreference = "Stop"`. Run task commands without redirecting. (The `down` had still finished; check with `docker compose ps -a`.)
- **Docker refuses to publish a port** with "access a socket in a way forbidden by its access permissions". The port is inside a Windows excluded range; doctor says `PORT RESERVED`. Pick another host port, or reboot (ranges are reassigned at boot).
- **Exporter healthcheck with `wget` fails.** The image has no shell or HTTP client; use `["CMD", "nvidia-smi", "-L"]`.
- **`nvidia-smi` in a container shows 0 MiB used.** That's real if no model is loaded: `ollama ps` empty means Qwen was unloaded after its keep-alive. The host's `nvidia-smi` agrees.
- **Grafana logs `level=error ... provisioning/plugins: no such file`.** Harmless; Grafana looks for every provisioning folder. We added empty `plugins/` and `alerting/` folders.
- **`ruff format --check` fails on a `.md` file.** Ruff also formats Python code blocks inside Markdown. Copy excerpts exactly as the formatted source has them.
- **Grafana says "Invalid username or password".** The username is `admin` (from `GF_SECURITY_ADMIN_USER`), not an email address.
- **Traces still tagged `production`.** Set both `LANGFUSE_TRACING_ENVIRONMENT` and `OTEL_ENVIRONMENT_NAME` (section 4).
- **Changed `GRAFANA_ADMIN_PASSWORD` but login still wants the old one.** It's applied on first start only. Reset it inside the container, or remove the `warden_grafana_data` volume (this loses Grafana state, but provisioning restores the data source and dashboard).

- **`docker not found on PATH — add C:\Program Files\Docker\Docker\resources\bin (per-user install: ...) or restart the terminal, or set DOCKER_EXE in .env`.**
  - *Symptom:* before this check, `doctor` and every integration test crashed with a raw `FileNotFoundError: [WinError 2] The system cannot find the file specified`, a traceback that doesn't say *which* file.
  - *Cause:* Windows gives a program a copy of PATH when it starts. A terminal (or the app that opened it) started before Docker Desktop added its folder never sees it, even though your User PATH is correct. On this machine Docker Desktop is a **per-user** install in `%LOCALAPPDATA%\Programs\DockerDesktop\resources\bin`; `C:\Program Files\Docker\...` doesn't exist, so adding that folder to PATH does nothing.
  - *How it's handled now:* `doctor.docker_exe()` looks for docker in order: `DOCKER_EXE` (environment, then `.env`), then PATH (`shutil.which`), then both install folders. `doctor.run()` uses the path it finds, so a stale PATH no longer matters. If none of these works, `doctor.main()`, the integration-test fixture and `smoke.py`'s preflight stop with that one line.
  - *Find it:* `where.exe docker` in a new terminal, then compare the folder with `[Environment]::GetEnvironmentVariable("Path","User")`.
  - *Fix:* open a new terminal. If it still isn't found, set `DOCKER_EXE` in `.env` to the full path of `docker.exe`.

## 11. Interview questions

1. **How do metrics differ from traces?** Traces are per-event records with content: one LLM call with its prompt, tokens and timing. Metrics are numeric time series with labels and no content: VRAM every 15 s, request counts. Traces explain one run; metrics show trends and drive alerts, and are cheap enough to keep continuously.
2. **What does "Prometheus pulls" mean, and why does it help?** Prometheus scrapes each target's `/metrics` on a schedule. Targets stay simple, and a failed scrape is itself recorded as `up = 0`, so a dead exporter is visible rather than silent.
3. **Explain `* on(uuid) group_left(name)`.** It joins two series sets on the `uuid` label and copies `name` from the info metric onto the result. The info metric's value is 1, so the number is unchanged; you just gain a readable label to filter and display.
4. **Why isn't a Docker healthcheck enough to say a service is reachable?** The healthcheck runs inside the container. A port can be broken between the host and the VM while the container is fine, so you need probes from both sides to tell the cases apart.
5. **Why didn't you scrape LiteLLM's metrics?** They're available in open source, but the endpoint needs the master key by default. Giving Prometheus that key, or turning auth off, would weaken a defence for data we don't need yet. It's noted for Phase 9.

## 12. Further reading

- Prometheus overview and data model: https://prometheus.io/docs/concepts/data_model/
- PromQL vector matching (`on`, `group_left`): https://prometheus.io/docs/prometheus/latest/querying/operators/#vector-matching
- Grafana provisioning: https://grafana.com/docs/grafana/latest/administration/provisioning/
- Docker Desktop GPU support on WSL2: https://docs.docker.com/desktop/features/gpu/
