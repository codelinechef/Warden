# Warden: command reference

Every command used on Warden so far, grouped by stage. All commands are for **Windows PowerShell** unless marked otherwise. Secret values never appear here; placeholders look like `<OPENROUTER_API_KEY>`.

Tags: **[one-time]** = install or setup, run once (or rarely). **[reusable]** = start, stop, check or test; run whenever you need it.

Last updated: 2026-12-11 (setup, pre-flight, Phase 0 tasks P0.1 to P0.6, plus port-forward recovery).

---

## 1. Windows setup

```powershell
winget install -e --id Docker.DockerDesktop
```
**[one-time]** Installs Docker Desktop from the official winget package (`-e` = exact ID match). Success: the installer finishes; after a restart Docker Desktop opens and its whale icon shows "Engine running".

```powershell
$b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b); ($b | ForEach-Object { $_.ToString('x2') }) -join ''
```
**[reusable]** Prints a cryptographically random 64-character hex string. Use it for every password or secret in `.env` (Postgres password, LiteLLM master key after `sk-`, Langfuse `ENCRYPTION_KEY`). Works in Windows PowerShell 5.1 and PowerShell 7. Success: one line of 64 hex characters.

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```
**[one-time, only if needed]** Lets you run local `.ps1` scripts like `scripts/tasks.ps1`. Only needed if PowerShell says "running scripts is disabled". It affects your user only and still blocks unsigned scripts downloaded from the internet. Success: no output; `./scripts/tasks.ps1 help` runs.

---

## 2. WSL and Docker

```powershell
wsl --install
```
**[one-time]** Installs WSL2 (the Linux layer Docker Desktop runs on). Run as Administrator; reboot afterwards. Success: after reboot, `wsl --version` works.

```powershell
wsl --update
```
**[reusable, occasionally]** Updates WSL to the latest version. Run when Docker Desktop asks for it or after a Windows update causes Docker problems. Success: "The most recent version of Windows Subsystem for Linux is already installed" or an update completes.

```powershell
wsl --version
wsl -l -v
```
**[reusable]** Shows the WSL version, and lists distros with their WSL version. Success: WSL 2.x, and `docker-desktop` listed with VERSION 2.

```text
# File: C:\Users\asind\.wslconfig
[wsl2]
memory=10GB
swap=8GB

[experimental]
autoMemoryReclaim=gradual
```
**[one-time]** Gives WSL2 (and so Docker) up to 10 GB RAM and 8 GB swap, and hands unused memory back to Windows. 10 GB was chosen from measurement: the whole stack used about 3.1 GiB idle on 2026-12-11. Save it with no `.txt` extension. Apply it with the full restart in section 10 (quit Docker Desktop first, then `wsl --shutdown`). Success: `docker info --format "{{.MemTotal}}"` reports about 10 GB.

```powershell
wsl --shutdown
```
**[reusable]** Stops WSL2 completely, including Docker's engine. Use after editing `.wslconfig`, or when Docker is stuck. **Quit Docker Desktop first.** Running this while Docker Desktop is open leaves stale port forwards (section 10). Success: no output; then reopen Docker Desktop.

```powershell
docker version
docker compose version
```
**[reusable]** Shows the Docker client and engine versions, and the Compose plugin version. Success: both "Client" and "Server" sections print (no "cannot connect" error); Compose v2.x.

```powershell
docker run --rm hello-world
```
**[reusable, as a check]** Runs a tiny test container and removes it. Use to confirm Docker can pull and run images. Success: "Hello from Docker!".

```powershell
docker info --format "{{.MemTotal}}"
```
**[reusable]** Shows how much memory Docker can use, in bytes. Success: about 14 GB (roughly 15000000000) after the `.wslconfig` change.

```powershell
docker run --rm --gpus all nvidia/cuda:12.8.0-base-ubuntu24.04 nvidia-smi
```
**[reusable, as a check]** Runs `nvidia-smi` inside a CUDA container to prove containers can see the GPU (needed for the GPU exporter in P0.5). Success: the RTX 5060 is listed inside the container.

```powershell
docker run --rm curlimages/curl -s http://host.docker.internal:11434/api/tags
```
**[reusable, as a check]** Calls Ollama on your Windows host from inside a container, the same way LiteLLM does. Success: JSON listing your models (for example `qwen3:8b`). If it fails, Ollama isn't running or isn't reachable from Docker.

---

## 3. GPU and Ollama

```powershell
nvidia-smi
```
**[reusable]** Shows the GPU, driver, CUDA version, VRAM use and the processes using the GPU. Success: RTX 5060 listed with CUDA 12.8 or newer; while Qwen is loaded, about 5–6 GB VRAM used.

```powershell
[Environment]::SetEnvironmentVariable("OLLAMA_MAX_LOADED_MODELS","1","User")
```
**[one-time]** Tells Ollama to keep only one model in VRAM at a time, so 8 GB never overflows. Takes effect after Ollama restarts. Success: no output; `[Environment]::GetEnvironmentVariable("OLLAMA_MAX_LOADED_MODELS","User")` prints `1`.

```powershell
Get-Process *ollama* | Stop-Process -Force
```
**[reusable]** Force-stops every Ollama process (tray app and server). Use it to restart Ollama after changing its environment variables; then start Ollama again from the Start menu. Success: no output; `Get-Process *ollama*` shows nothing until you restart it.

```powershell
ollama --version
ollama list
```
**[reusable]** Shows Ollama's version, and the models you have downloaded with their exact tags and sizes. Success: `qwen3:8b` (about 5.2 GB) and `qwen3-8k` listed. Use the exact tag from here in `config/litellm.yaml`.

```powershell
ollama run qwen3:8b "hi" --verbose
```
**[reusable, as a check]** Loads the model, answers one prompt and prints timing stats (`--verbose`). Success: a reply plus stats such as eval rate in tokens per second.

```powershell
ollama ps
```
**[reusable]** Shows which models are loaded right now, their size in memory, where they run, context length and when they unload. Success: PROCESSOR shows `100% GPU`; a split like `20%/80% CPU/GPU` means the model doesn't fit in VRAM.

```text
# File: Modelfile (8k-context variant of Qwen 8B)
FROM qwen3:8b
PARAMETER num_ctx 8192
```
```powershell
ollama create qwen3-8k -f Modelfile
```
**[one-time]** Builds a model variant, `qwen3-8k`, with an 8,192-token context fixed in, so VRAM use stays predictable (the Build Plan's "fix the context length" rule). Run it from the folder that holds `Modelfile`. Success: "success"; `ollama list` shows `qwen3-8k`. Note: LiteLLM's `reader` must point at whichever model you choose to use, `qwen3:8b` or `qwen3-8k`, so the context is set in only one place.

```powershell
[Environment]::SetEnvironmentVariable("OLLAMA_CONTEXT_LENGTH","8192","User")
```
**[one-time, alternative]** Sets Ollama's default context for every model instead of using a Modelfile. Use this or the Modelfile, not both. Restart Ollama afterwards.

---

## 4. OpenRouter

```powershell
$k = Read-Host -AsSecureString
$h = @{ Authorization = "Bearer " + [Net.NetworkCredential]::new("", $k).Password }
Invoke-RestMethod https://openrouter.ai/api/v1/key -Headers $h
```
**[reusable, as a check]** Asks for your key without showing it on screen (paste `<OPENROUTER_API_KEY>` at the prompt), then asks OpenRouter about that key. Use it to confirm the key works and to see usage and limits. Success: an object with your key's label, usage and rate-limit info; an error means the key is wrong or revoked. Close the window afterwards so `$h` doesn't linger.

```powershell
(Invoke-RestMethod https://openrouter.ai/api/v1/models).data.id | Select-String ":free"
```
**[reusable]** Lists every model ID on OpenRouter that ends in `:free`. Use it to pick `PLANNER_MODEL` and `PLANNER_FALLBACK_MODEL` (choose two from different providers). Success: a list of IDs such as `<provider>/<model>:free`. Free models change often, so re-check before the Phase 4 bake-off.

Reminder: free models allow 20 requests per minute and 50 per day (1,000 per day after buying 10 credits in total). Failed calls count too.

---

## 5. Pre-flight checks (Phase 0)

These are the checks from the Phase 0 kickoff. Most are listed in full in the sections above; this is the order to run them in.

| # | Check | Command | Section |
| --- | --- | --- | --- |
| 1 | WSL2 | `wsl --version`; `wsl -l -v` | 2 |
| 2 | Docker on WSL2 | `docker version`; `docker compose version` | 2 |
| 3 | Containers run | `docker run --rm hello-world` | 2 |
| 4 | Docker memory | `docker info --format "{{.MemTotal}}"` | 2 |
| 5 | GPU driver | `nvidia-smi` | 3 |
| 6 | GPU in Docker | `docker run --rm --gpus all nvidia/cuda:12.8.0-base-ubuntu24.04 nvidia-smi` | 2 |
| 7 | Ollama model tag | `ollama --version`; `ollama list` | 3 |
| 8 | Model on GPU | `ollama run qwen3:8b "hi" --verbose`, then `ollama ps` | 3 |
| 9 | Docker reaches Ollama | `docker run --rm curlimages/curl -s http://host.docker.internal:11434/api/tags` | 2 |
| 10 | Ollama VRAM settings | `SetEnvironmentVariable` lines, then restart Ollama | 3 |
| 11 | OpenRouter key | `Read-Host` + `Invoke-RestMethod .../api/v1/key` | 4 |
| 12 | Free models | `(Invoke-RestMethod .../api/v1/models).data.id \| Select-String ":free"` | 4 |
| 13 | Ports free | see below | 5 |
| 14 | Disk space | see below | 5 |
| 15 | Tools | see below | 5 |

```powershell
Get-NetTCPConnection -State Listen | Where-Object LocalPort -in 3000,3001,3002,4000,5432,6379,8123,9000,9090,9835 | Select-Object LocalPort,OwningProcess
```
**[reusable]** Lists anything already listening on the ports Warden's stack needs. Use before the first `up`, and whenever a container fails with "port is already allocated". Success: no output before the stack starts (port 11434 is Ollama and isn't in this list). Once the stack runs, Warden's own ports appear here; that's expected.

```powershell
Get-Process -Id <OwningProcess>
```
**[reusable]** Shows which program owns a busy port; use the `OwningProcess` number from the command above. Success: a process name, so you can decide whether to stop it or move Warden's port.

```powershell
Get-PSDrive C
```
**[reusable]** Shows used and free space on drive C. Success: at least 30 GB free for Docker images, volumes and models.

```powershell
git --version
uv --version
uv python list
```
**[reusable]** Confirms git and uv are installed, and lists the Python versions uv can use. Success: version numbers print, and a 3.12 build appears in the list.

```powershell
uv python install 3.12
```
**[one-time, only if needed]** Installs a standalone Python 3.12 that uv manages, without touching your system Python. Success: "Installed Python 3.12.x".

---

## 6. Phase 0, Task P0.1: repo skeleton and tooling

Run these from the repo root, `C:\Users\asind\Desktop\Warden`.

```powershell
git init
```
**[one-time]** Turns the folder into a git repo (no commits). Success: "Initialized empty Git repository".

```powershell
git branch -m main
```
**[one-time]** Renames the default branch to `main` before the first commit, to match GitHub and later CI triggers. Success: `git branch --show-current` prints `main`.

```powershell
Copy-Item .env.example .env
```
**[one-time]** Creates your local `.env` from the template. Fill in values afterwards in an editor; never commit `.env` or paste its values in chat. Success: `.env` exists, and `git status` does NOT list it (it's git-ignored).

```powershell
uv sync
```
**[reusable]** Creates or updates `.venv` so it exactly matches `uv.lock`, and installs `warden` itself in editable mode. Run after pulling changes or editing `pyproject.toml`. Success: "Resolved N packages" and, on first run, `+ warden==0.1.0`.

```powershell
uv sync --locked
```
**[reusable, CI style]** Same as `uv sync`, but fails if `uv.lock` doesn't match `pyproject.toml` instead of silently updating the lock. Success: same as above; an error means someone changed dependencies without re-locking.

```powershell
uv add <package>
uv add --dev <package>
```
**[reusable]** Adds a runtime or dev dependency to `pyproject.toml` and locks it in `uv.lock`. Success: the package appears in both files and installs.

```powershell
./scripts/tasks.ps1 help
```
**[reusable]** Lists every task-runner command and what it does. Success: the list of commands.

```powershell
./scripts/tasks.ps1 lint
```
**[reusable]** Runs `ruff check` and `ruff format --check`. Run before you consider any task done. Success: "All checks passed!" and "N files already formatted".

```powershell
./scripts/tasks.ps1 format
```
**[reusable]** Auto-fixes lint issues and formats code with ruff. Run when `lint` fails on style. Success: files reformatted; `lint` then passes.

```powershell
./scripts/tasks.ps1 test
```
**[reusable]** Runs the unit tests with pytest (integration tests are excluded). Success: "N passed" with no failures.

```powershell
git status
```
**[reusable]** Shows new and changed files. Use it to check that `.env` and other secrets never appear before you commit. Success: `.env` is not listed.

---

## 7. Phase 0, Task P0.2: Postgres + pgvector

```powershell
./scripts/tasks.ps1 up
```
**[reusable]** Checks `.env` has the required keys (without printing them), then starts the stack with `docker compose up -d --wait`, waiting until every service is healthy. Success: "Container warden-postgres-1 Healthy" and exit code 0.

```powershell
./scripts/tasks.ps1 ps
```
**[reusable]** Shows the stack's containers, health and ports. Success: `postgres` is "Up ... (healthy)" on `127.0.0.1:5432->5432/tcp`.

```powershell
./scripts/tasks.ps1 logs
./scripts/tasks.ps1 logs -f
```
**[reusable]** Shows the last 100 log lines of the stack; `-f` keeps following new lines (stop with Ctrl+C). Use when a service is unhealthy. Success: readable logs; on a restart Postgres says "Skipping initialization".

```powershell
./scripts/tasks.ps1 test-integration
```
**[reusable]** Runs the integration tests against the running stack (needs `up` first). Success: "2 passed, 1 deselected". If Postgres is down it fails loudly instead of skipping.

```powershell
./scripts/tasks.ps1 down
```
**[reusable]** Stops and removes the containers and network. Data in the `pgdata` volume is kept. Run when you stop working, to free RAM. Success: "Container warden-postgres-1 Removed" and "Network warden_default Removed".

```powershell
docker volume ls
```
**[reusable]** Lists Docker volumes. Use to confirm your data survived `down`. Success: `warden_pgdata` is listed.

```powershell
docker image inspect pgvector/pgvector:0.8.7-pg16 --format "{{index .RepoDigests 0}}"
```
**[reusable]** Prints the image's content digest. Use it to record or verify exactly which image you run. Success: `pgvector/pgvector@sha256:484e8380...` matching the comment in `docker-compose.yml`.

```powershell
docker compose exec postgres psql -U <POSTGRES_USER> -d <POSTGRES_DB> -c "SELECT extversion FROM pg_extension WHERE extname = 'vector';"
```
**[reusable]** Opens `psql` inside the Postgres container and checks the pgvector version. Drop `-c "..."` to get an interactive SQL prompt (exit with `\q`). Success: `0.8.7`.

---

## 8. Phase 0, Task P0.3: LiteLLM gateway

```powershell
./scripts/tasks.ps1 up
```
**[reusable]** Now also checks that `LITELLM_MASTER_KEY`, `OPENROUTER_API_KEY`, `PLANNER_MODEL` and `PLANNER_FALLBACK_MODEL` are set (without printing them), then starts Postgres and LiteLLM. If you changed a value in `.env`, `up` recreates the affected container. Success: both `warden-postgres-1` and `warden-litellm-1` report Healthy.

```powershell
uv run pytest -m integration
```
**[reusable, free]** Runs only the local integration tests: pgvector, LiteLLM auth (401 without a key or with a wrong one), the reader on local Qwen with thinking off, and the reader failing closed. Uses no OpenRouter requests. Success: `6 passed`.

```powershell
uv run pytest -m openrouter
```
**[reusable, costs about 2 OpenRouter requests]** Tests the planner and the planner-to-fallback route against real free models. Run it on purpose, not on every change (50 free requests a day). Success: `2 passed`. A 429 from the fallback model means that free model is overloaded upstream; pick another one for `PLANNER_FALLBACK_MODEL`.

```powershell
uv run pytest -m openrouter -k falls_back
```
**[reusable, costs about 1 request]** Reruns only the fallback test. Success: `1 passed`.

```powershell
./scripts/tasks.ps1 test-integration
```
**[reusable, costs about 2 OpenRouter requests]** Runs every integration test, local and OpenRouter. Success: all pass.

```powershell
$k = Read-Host -AsSecureString
$h = @{ Authorization = "Bearer " + [Net.NetworkCredential]::new("", $k).Password }
$body = @{ model = "reader"; messages = @(@{ role = "user"; content = "Reply with one word: hello" }) } | ConvertTo-Json -Depth 5
Invoke-RestMethod http://127.0.0.1:4000/v1/chat/completions -Method Post -Headers $h -ContentType "application/json" -Body $body
```
**[reusable]** Calls the gateway by hand. Paste `<LITELLM_MASTER_KEY>` at the prompt; change `model` to `planner` to test OpenRouter (costs 1 request). Success: a response object whose `choices[0].message.content` holds the answer.

```powershell
Invoke-RestMethod http://127.0.0.1:4000/health/liveliness
```
**[reusable]** Checks that the LiteLLM proxy process is up. This does not check Ollama or OpenRouter. Success: `"I'm alive!"`.

```powershell
Get-Process *ollama* | Stop-Process -Force
# now call the reader with the Invoke-RestMethod block above
```
**[reusable, manual check]** Proves the reader fails closed for real, not just under the test's mock: with Ollama stopped, a `reader` call must fail with a 5xx error and must never be answered by a cloud model. Restart Ollama from the Start menu afterwards. Success: an error, not an answer.

```powershell
docker image inspect ghcr.io/berriai/litellm:v1.113.2 --format "{{index .RepoDigests 0}}"
```
**[reusable]** Prints the LiteLLM image digest. Success: `sha256:c4f105ce...993a`, matching the comment in `docker-compose.yml`. It must never be `sha256:1bbcb1443bc9...`, the image compromised in October 2026.

```powershell
ollama rm qwen3-8k
```
**[one-time, optional]** Deletes the `qwen3-8k` variant. The 8k context is now set in `config/litellm.yaml` (`num_ctx: 8192`), so the variant isn't needed. Success: "deleted 'qwen3-8k'". The `qwen3:8b` weights stay.

---

## 9. Phase 0, Task P0.4: Langfuse v4 + LiteLLM tracing

```powershell
Invoke-RestMethod https://raw.githubusercontent.com/langfuse/langfuse/v4.97.0/docker-compose.yml
```
**[one-time, reference]** Prints Langfuse's official compose file for the exact release we pin. Our `docker-compose.yml` is based on it (minus the AI gateway, host ports and placeholder secrets). Success: YAML starting with "Make sure to update the credential placeholders".

```powershell
Get-Content .env | Where-Object { $_ -match '^\s*LANGFUSE_[A-Z_]+=' } | ForEach-Object { $k,$v = $_ -split '=',2; "$k set=$([bool]$v.Trim())" }
```
**[reusable]** Shows which Langfuse keys in `.env` are filled, without printing values. Success: every line ends `set=True`. Keys must start `pk-lf-` / `sk-lf-`; `LANGFUSE_ENCRYPTION_KEY` is exactly 64 hex characters (use the generator in section 1).

```powershell
docker compose config --quiet
```
**[reusable]** Validates `docker-compose.yml` and the `.env` interpolation without printing anything (plain `docker compose config` would print your secrets). Success: no output, exit code 0.

```powershell
./scripts/tasks.ps1 up
./scripts/tasks.ps1 ps
```
**[reusable]** `up` now also checks the 11 Langfuse keys, then waits for all eight services. First start takes several minutes (migrations). Success: every container "(healthy)"; only `127.0.0.1:3001`, `:4000` and `:5432` have host ports.

```powershell
./scripts/tasks.ps1 stats
```
**[reusable]** One-shot CPU and RAM per container (`docker stats --no-stream`). Success: a table; at idle the stack used about 3.1 GiB in total, with ClickHouse under its 3 GiB limit.

```powershell
Invoke-RestMethod http://127.0.0.1:3001/api/public/health
```
**[reusable]** Checks the Langfuse web service. Success: `status OK`, `version 4.97.0`.

```powershell
uv run pytest -m integration
```
**[reusable, free]** Now includes the Langfuse tests: web health, and a `reader` call that must appear in Langfuse with model, tokens and latency (polls up to 120 s). Success: `8 passed`.

```powershell
"SELECT name, value FROM system.server_settings WHERE name = 'max_server_memory_usage' FORMAT TSV" | docker compose exec -T clickhouse sh -c 'clickhouse-client --user clickhouse --password "$CLICKHOUSE_PASSWORD"'
docker inspect warden-clickhouse-1 --format "{{.HostConfig.Memory}} OOMKilled={{.State.OOMKilled}}"
```
**[reusable, as a check]** Shows ClickHouse's own memory cap and its container limit (the password is read inside the container, never typed). Success: `max_server_memory_usage 2576980377`, and `3221225472 OOMKilled=false`.

```powershell
"SELECT 'org', id FROM organizations UNION ALL SELECT 'project', id FROM projects UNION ALL SELECT 'users', count(*)::text FROM users;" | docker compose exec -T langfuse-postgres psql -U langfuse -d langfuse -tA
```
**[reusable, as a check]** Confirms headless init created the org, project and admin user in Langfuse's own Postgres. Success: `org|warden`, `project|warden-dev`, `users|1`.

```powershell
docker compose stop langfuse-web
# call the reader (section 8, Invoke-RestMethod block); it must still answer
./scripts/tasks.ps1 logs
./scripts/tasks.ps1 up
```
**[reusable, manual check]** Proves LiteLLM keeps serving when Langfuse is down. Success: the reader answers normally; about a minute later LiteLLM logs `Failed to export spans batch due to timeout, max retries or shutdown` (that call's trace is lost); `up` brings Langfuse back.

```powershell
docker compose exec litellm env | Select-String LANGFUSE_OTEL_HOST
```
**[reusable, as a check]** Confirms LiteLLM sends traces to our own Langfuse. Success: `LANGFUSE_OTEL_HOST=http://langfuse-web:3000`. If it were missing, LiteLLM would default to Langfuse's cloud.

```powershell
docker info --format "{{.MemTotal}}"
```
**[reusable]** RAM available to Docker. On 2026-12-11 it reported about 11.38 GiB, not the 14 GB from `.wslconfig`: check that file and run `wsl --shutdown` (section 2) if you want the higher limit.

Open `http://localhost:3001` and sign in with `<LANGFUSE_INIT_USER_EMAIL>` / `<LANGFUSE_INIT_USER_PASSWORD>`. **[reusable]** Project `warden-dev`; each reader call appears as a trace with a `litellm_request` generation.

---

## 10. Port-forward recovery (known issue, Windows + Docker Desktop)

**Symptom:** containers show healthy in `./scripts/tasks.ps1 ps`, but calls from Windows to `127.0.0.1:4000`, `:3001` and other published ports fail with "The underlying connection was closed unexpectedly" or "Server disconnected without sending a response". **Trigger:** `wsl --shutdown` while Docker Desktop is running, a Docker Desktop restart, or the laptop sleeping. **Cause:** Windows' end of Docker's port forward (`com.docker.backend.exe`) is still listening, but the link into the WSL2 VM behind it is gone. So it accepts your connection and then drops it. See DECISIONS.md, known issue on stale port forwards.

```powershell
./scripts/tasks.ps1 doctor
```
**[reusable, after P0.5]** Checks every published port from inside the Docker network and from Windows, container health, and Windows excluded port ranges, then prints which recovery step to use. No secrets, no OpenRouter calls. Success: every line OK, exit code 0. "STALE PORT FORWARD" means the service is fine and only the Windows side is broken.

```powershell
docker compose exec -T litellm python3 -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:4000/health/liveliness', timeout=3).read())"
Invoke-RestMethod http://127.0.0.1:4000/health/liveliness
```
**[reusable, manual check]** The same health check, first from inside the container, then from Windows. Success: both answer. If only the second fails with "connection closed", the port forward is stale and LiteLLM itself is fine.

```powershell
netsh interface ipv4 show excludedportrange protocol=tcp
```
**[reusable]** Lists port ranges Windows has reserved (Hyper-V, WinNAT). Docker can't publish a port inside one: `up` fails with "access a socket in a way forbidden by its access permissions". Success: none of 3001, 3002, 4000, 5432, 9090 or 9835 falls inside a listed range. Ranges can change after a reboot or a Windows update.

**Recovery ladder: try in order, and stop as soon as `doctor` (or the manual check) passes.**

```powershell
./scripts/tasks.ps1 down
./scripts/tasks.ps1 up
```
**Step 1 [reusable]** Recreates the containers, which registers their port forwards again. Cheapest step, and data volumes are kept. It doesn't always work for this issue.

Step 2: Docker Desktop tray icon, then **Restart**. Wait for "Engine running", then `./scripts/tasks.ps1 up`.

```powershell
Get-Process "Docker Desktop" -ErrorAction SilentlyContinue | Stop-Process
wsl --shutdown
Start-Process "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe"
# wait for "Engine running" in the tray, then:
./scripts/tasks.ps1 up
```
**Step 3 [reusable, the fix that always worked]** Quit Docker Desktop fully, then shut down WSL, then reopen Docker Desktop, then start the stack. Allow about 60 seconds for Langfuse's migrations before you check port 3001. Quitting Docker *before* `wsl --shutdown` is the important part: shutting WSL down underneath a running Docker Desktop is what breaks the forwards.

**Prevention:** quit Docker Desktop before any `wsl --shutdown`; turn off Resource Saver (Docker Desktop Settings, Resources) so the VM isn't paused while idle; use `127.0.0.1`, not `localhost`, in scripts; run `./scripts/tasks.ps1 down` before closing the laptop lid.

---

## 11. Phase 0, Task P0.5: Prometheus, Grafana, GPU exporter, doctor

```powershell
netsh interface ipv4 show excludedportrange protocol=tcp
```
**[reusable]** Run before adding a published port. Success: 3001, 3002, 4000, 5432, 9090 and 9835 are outside every listed range. On 2026-12-11 the ranges were 13508, 50000–50059 and 51264–51878.

```powershell
docker pull utkuozdemir/nvidia_gpu_exporter:2.2.0
docker image inspect utkuozdemir/nvidia_gpu_exporter:2.2.0 --format "{{index .RepoDigests 0}}"
```
**[one-time per image bump]** Pulls a pinned image and prints its digest for the comment in `docker-compose.yml`. Same for `prom/prometheus:v3.16.0`, `grafana/grafana:13.4.0` and `curlimages/curl:8.17.0` (used by doctor).

```powershell
docker run --rm --gpus all --entrypoint nvidia-smi utkuozdemir/nvidia_gpu_exporter:2.2.0 --query-gpu=name,memory.used,memory.total,driver_version --format=csv
```
**[reusable, as a check]** Proves a container can see the GPU through Docker Desktop + WSL2. Success: a line with `NVIDIA GeForce RTX 5060 Laptop GPU`, VRAM used and `8151 MiB` total.

```powershell
./scripts/tasks.ps1 doctor
```
**[reusable]** Diagnoses the whole stack: container state and health, each published service probed inside the Docker network and from Windows, and Windows excluded port ranges. Prints a table, then the recovery steps for whatever it found (section 10 for stale port forwards). Reads no secrets, calls no models. Success: `All OK.` and exit code 0. `make doctor` on Linux.

```powershell
Invoke-RestMethod "http://127.0.0.1:9090/api/v1/targets" | ForEach-Object { $_.data.activeTargets } | Select-Object scrapeUrl, health
```
**[reusable]** Prometheus scrape targets. Success: `http://gpu-exporter:9835/metrics` and `http://localhost:9090/metrics`, both `up`.

```powershell
Invoke-RestMethod "http://127.0.0.1:9090/api/v1/query?query=nvidia_smi_memory_used_bytes" | ConvertTo-Json -Depth 6
```
**[reusable]** Current VRAM used in bytes. Success: one result with `job: gpu`; about 6.3e9 with Qwen loaded, 0 when it isn't.

```powershell
ollama stop qwen3:8b
```
**[reusable]** Unloads Qwen from VRAM (the next reader call reloads it). Useful to see VRAM change in Prometheus or Grafana. Success: `ollama ps` lists nothing.

```powershell
Invoke-RestMethod http://127.0.0.1:3002/api/health
```
**[reusable]** Grafana health, no login needed. Success: `database ok`, `version 13.4.0`.

Open `http://127.0.0.1:3002` and sign in as `admin` / `<GRAFANA_ADMIN_PASSWORD>`. **[reusable]** Dashboards, Warden, **GPU** shows VRAM used vs total; Explore with the Prometheus data source runs any PromQL.

```powershell
docker compose stop grafana
./scripts/tasks.ps1 doctor
./scripts/tasks.ps1 up
```
**[reusable, demo]** Shows doctor reporting `grafana ... NOT RUNNING  container state: exited` with exit code 1, then brings Grafana back.

```powershell
uv run pytest -m integration
```
**[reusable, free]** Now 12 tests, including Prometheus target up, VRAM for the RTX 5060, and Grafana health plus data source. Each new test probes inside the Docker network first; a Windows-only failure says "stale port forward: run ./scripts/tasks.ps1 doctor". Success: `12 passed`.

```powershell
./scripts/tasks.ps1 test
```
**[reusable]** Unit tests, now including `tests/test_doctor.py` (netsh parser and classifier with sample outputs; no Docker needed). Success: `32 passed`.

```powershell
docker info --format "{{.MemTotal}}"
```
**[reusable]** RAM available to Docker. On 2026-12-11 it read about 11.38 GiB at P0.4 and 9.713 GiB during P0.5; the stack used about 3.16 GiB.

---

## 12. Phase 0, Task P0.6: one-command start and smoke test

```powershell
./scripts/tasks.ps1 up
```
**[reusable, now the one command]** Checks `.env`, checks Ollama answers at `http://127.0.0.1:11434/api/version` (it runs on the host; Compose does not start it), starts all 11 containers and waits for health, then runs doctor. Success: `Ollama ... is answering`, then doctor's `All OK.`, exit code 0. Linux: `make up`.

```powershell
Invoke-RestMethod http://127.0.0.1:11434/api/version
```
**[reusable]** The same Ollama check by hand. Success: a `version` field (0.40.21 on 2026-12-11).

```powershell
./scripts/tasks.ps1 smoke --local-only
```
**[reusable, free]** Phase 0 smoke test without OpenRouter: doctor checks, one `reader` call, VRAM right after it (host `nvidia-smi` + Ollama `/api/ps`), VRAM attached to the call's Langfuse trace, everything read back from Langfuse. Writes `evals/results/phase0-smoke-<UTC>.json`. Success: every line `PASS`, `OpenRouter requests used: 0`, exit 0. Linux: `make smoke ARGS=--local-only`.

```powershell
./scripts/tasks.ps1 smoke
```
**[reusable, spends exactly 1 OpenRouter request]** Same as above plus one `planner` call, sent with `num_retries: 0` and `disable_fallbacks: true`; the run checks LiteLLM's response headers to prove no retry or fallback happened. Success: every line `PASS`, `OpenRouter requests used: 1`, exit 0. A free-model rate limit makes it FAIL on purpose (no retries); rerunning costs one more request.

```powershell
Get-Content (Get-ChildItem evals/results/phase0-smoke-*.json | Sort-Object Name | Select-Object -Last 1).FullName
```
**[reusable]** Shows the newest smoke results file: models (exact IDs, quantisation, context), prompt version, git commit (or `uncommitted` plus `dirty`), per-call tokens, latency, time to first token, VRAM, Langfuse trace IDs, and PASS/FAIL per check.

```powershell
Get-NetTCPConnection -State Listen -LocalPort 4000 | Select-Object LocalAddress, OwningProcess, @{n='Process';e={(Get-Process -Id $_.OwningProcess).ProcessName}}
```
**[reusable, as a check]** Who owns a published port on Windows. Healthy: `com.docker.backend`. Doctor does this automatically when the Windows side fails: a Docker owner or none means STALE PORT FORWARD; any other program means PORT TAKEN.

```powershell
uv run pytest -m integration
```
**[reusable, free]** Now 13 tests, including `test_smoke_local.py` (runs `smoke --local-only` into a temp folder). Every test checks its declared services inside the Docker network first; a Windows-only failure says "stale port forward: run ./scripts/tasks.ps1 doctor". Success: `13 passed`.

```powershell
./scripts/tasks.ps1 test
```
**[reusable]** Unit tests, now including `tests/test_smoke.py`. Success: `63 passed`.

---

## 13. Phase 0, Task P0.7: CI skeleton and pre-commit checks

```powershell
uv add --dev pre-commit
```
**[one-time]** Adds the pre-commit framework as a dev dependency (pyproject.toml + uv.lock). Success: `+ pre-commit==4.7.0`.

```powershell
uv run pre-commit autoupdate --freeze
```
**[reusable, when bumping hooks]** Updates each hook to its newest tag and freezes `rev` to that commit SHA (tag in the comment). Check what it chose: it only sees tags on the repo's default branch (it picked gitleaks v8.30.0, so v8.30.1 was pinned by hand).

```powershell
git ls-remote https://github.com/gitleaks/gitleaks "refs/tags/v8.30.*"
```
**[reusable, when pinning]** Shows the hash behind a tag. `refs/tags/vX^{}` is the commit of an annotated tag; pin actions to that commit.

```powershell
uv run pre-commit install
```
**[one-time per clone]** Writes `.git/hooks/pre-commit`, so the hooks run on every `git commit`. Success: `pre-commit installed at .git\hooks\pre-commit`.

```powershell
./scripts/tasks.ps1 precommit
```
**[reusable]** Runs every hook on every file (`uv run pre-commit run --all-files`). The first run builds the hook environments (minutes). Success: 10 lines `Passed`. A fixer hook that edits files shows `Failed`; review and `git add`, then rerun. Linux: `make precommit`.

```powershell
uv run pre-commit run gitleaks
```
**[reusable]** Runs only the secret scanner on the staged files. Success: `Passed`. A found secret shows `Failed` with the file, line and `RuleID`, and the value `REDACTED`.

```powershell
git rm --cached -q leak-test.txt
Remove-Item leak-test.txt
```
**[one-time, test cleanup]** Unstages and deletes the throwaway fake-key file used to prove gitleaks blocks it (see tutorial 07). Success: `git status --porcelain | Select-String leak-test` prints nothing.

```powershell
git check-ignore -v .env
```
**[reusable, as a check]** Proves `.env` is still ignored. Success: `.gitignore:2:.env	.env`.

```powershell
docker run --rm -v "${PWD}:/repo" -w /repo rhysd/actionlint:1.7.12@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667 -no-color -verbose
```
**[reusable]** Validates `.github/workflows/*.yml` (syntax, expressions, action inputs) with a pinned container. Success: `Found total 0 errors`.

```powershell
./scripts/tasks.ps1 ci-local
```
**[reusable]** Runs what CI runs, in order: `uv sync --locked`, ruff check, ruff format --check, unit tests, gitleaks over git history (same pinned container as CI). Success: exit 0 and `no leaks found`. Don't add `2>&1` in Windows PowerShell (NativeCommandError). Linux: `make ci-local`.

```powershell
git ls-files --eol scripts/tasks.ps1 Makefile
```
**[reusable, as a check]** Shows line endings in the index (`i/`) and working tree (`w/`) and the attribute that applies. Expected: `i/lf` everywhere; `w/crlf` only for `.ps1`.

---

## 14. Phase 0, Task P0.8: phase close

```powershell
./scripts/tasks.ps1 precommit
./scripts/tasks.ps1 test
```
**[reusable]** Final Phase 0 checks after the PROGRESS.md and DECISIONS.md updates. Success: 10 hooks `Passed`, `64 passed`.

```powershell
git diff --stat docs/
```
**[reusable]** Changes under docs/ that are NOT yet staged. Prints nothing when everything is staged (true here: the repo has no commits and all files are staged).

```powershell
git diff --cached --stat docs/
```
**[reusable]** Changes under docs/ that ARE staged, compared with the last commit. Before the first commit, that means every docs file appears as all-new lines.

---

## 15. Fix: clear error when docker is not on PATH

```powershell
Get-Command docker
```
**[reusable, as a check]** Shows which `docker.exe` this terminal finds. Success: a path under `C:\Program Files\Docker\Docker\resources\bin`. If it errors, `doctor`, `smoke` and the integration tests now stop with "docker not found on PATH — add C:\Program Files\Docker\Docker\resources\bin or restart the terminal".

```powershell
$env:PATH += ";C:\Program Files\Docker\Docker\resources\bin"
```
**[one-time, current terminal only]** Adds the Docker CLI folder to this terminal's PATH. Reopening the terminal is the permanent fix, once Docker Desktop is installed.

```powershell
$py = (Resolve-Path .venv\Scripts\python.exe).Path; $old = $env:PATH; $env:PATH = ($old -split ';' | Where-Object { $_ -and -not (Test-Path (Join-Path $_ 'docker.exe')) }) -join ';'; try { & $py scripts/doctor.py; & $py -m pytest -m integration tests/integration/test_pgvector.py -q -p no:cacheprovider } finally { $env:PATH = $old }
```
**[one-time, verification]** Temporarily hides docker from PATH and runs doctor plus one integration test, then restores PATH. Success: both print the single "docker not found on PATH ..." line (no traceback) and exit 1.

```powershell
uv run pytest tests/test_doctor.py -k docker
```
**[reusable]** Runs the doctor tests whose names mention docker, including `test_docker_missing_fails_with_one_clear_line`. Success: `4 passed`.

---

## 16. Diagnose: "docker not found on PATH" in one terminal only

```powershell
foreach ($p in "C:\Program Files\Docker\Docker\resources\bin\docker.exe", "C:\ProgramData\DockerDesktop\version-bin\docker.exe") { "{0} -> exists: {1}" -f $p, (Test-Path $p) }
where.exe docker
```
**[reusable, diagnosis]** Checks the two standard docker.exe locations, then asks Windows where `docker` resolves from this terminal's PATH. On this machine: both standard paths `False`; `where.exe` finds the per-user install `C:\Users\<you>\AppData\Local\Programs\DockerDesktop\resources\bin\docker.exe`.

```powershell
$sets = [ordered]@{ "Process" = $env:Path; "User" = [Environment]::GetEnvironmentVariable("Path","User"); "Machine" = [Environment]::GetEnvironmentVariable("Path","Machine") }; foreach ($k in $sets.Keys) { $hits = @($sets[$k] -split ';' | Where-Object { $_ -match 'ocker' }); "{0}: {1} docker entr(y/ies)" -f $k, $hits.Count; $hits | ForEach-Object { "    $_" } }
```
**[reusable, diagnosis]** Shows only the Docker entries of this terminal's PATH, the saved User PATH and the Machine PATH. If User has the folder but Process doesn't, the terminal started before the folder was added: open a new one.

```powershell
uv run python -c "import shutil, os; print(shutil.which('docker')); print([p for p in os.environ['PATH'].split(os.pathsep) if 'ocker' in p])"
```
**[reusable, diagnosis]** What Python sees inside `uv run`: the docker it would find and the Docker entries of its PATH. `None` means Python can't find docker on PATH (doctor still checks `DOCKER_EXE` and the install folders).

```powershell
uv run python -c "import sys; sys.path.insert(0, 'scripts'); import doctor; print(doctor.docker_exe())"
```
**[reusable]** The docker.exe doctor, smoke and the integration tests will actually use. Lookup order: `DOCKER_EXE` (environment, then `.env`), then PATH, then the all-users and per-user install folders. Success: a full path, not `None`.

```powershell
$old = $env:PATH; $env:PATH = ($old -split ';' | Where-Object { $_ -and $_ -notmatch 'ocker' }) -join ';'; try { uv run pytest -m openrouter -k planner_answers } finally { $env:PATH = $old }
```
**[one-time, verification; spends 1 OpenRouter request]** Hides Docker from this terminal's PATH (like a stale terminal) and runs the planner test, then restores PATH. Success: `1 passed`, because doctor falls back to the install folder.

```powershell
DOCKER_EXE=C:\Users\<you>\AppData\Local\Programs\DockerDesktop\resources\bin\docker.exe
```
**[optional, a line in .env, not a command]** Fallback if docker.exe is somewhere unusual. Not a secret; `.env.example` has it commented out.

---

## 17. Phase 0 follow-up: model alias, resolved model and fallback on every trace

```powershell
docker compose up -d --wait litellm
```
**[reusable, after changing config/litellm.yaml or config/warden_trace_fields.py]** Recreates LiteLLM so it mounts and loads the trace-fields plugin. Success: `Container warden-litellm-1 Healthy`.

```powershell
docker compose exec -T litellm python -c "import sys; sys.path.insert(0,'/app'); import warden_trace_fields as w; print(type(w.handler).__name__)"
```
**[reusable, as a check]** Proves the plugin file is mounted and imports inside the container. Success: `WardenTraceFields`.

```powershell
uv run pytest tests/test_trace_fields.py
```
**[reusable, free]** Unit tests for the plugin: primary vs fallback fields, tags, VRAM lookup. Success: `10 passed`.

```powershell
uv run pytest -m integration tests/integration/test_trace_fields_live.py
```
**[reusable, free]** Real reader call; checks the Langfuse trace has model_alias, model_resolved, provider, fallback_used=false and vram_used_bytes. Success: `1 passed`. Also the guard to run after any LiteLLM upgrade.

```powershell
uv run pytest -m openrouter tests/integration/test_trace_fields_live.py
```
**[reusable, spends exactly 2 OpenRouter requests]** One fallback call (`mock_testing_fallbacks`: the primary fails before any provider call; only planner-fallback is called) and one planner call (`disable_fallbacks`). Success: `2 passed`.

```powershell
docker compose exec -T litellm grep -n set_langfuse_otel_attributes /app/.venv/lib/python3.13/site-packages/litellm/integrations/opentelemetry.py
```
**[reusable, on LiteLLM upgrade]** Shows where LiteLLM calls the function our plugin wraps. In v1.113.2: `2581:                LangfuseOtelLogger.set_langfuse_otel_attributes(span, kwargs, response_obj)`. No output means it moved: update `install()` in config/warden_trace_fields.py. If the path is wrong after an upgrade, find it with `docker compose exec -T litellm python -c 'import litellm,os;print(os.path.dirname(litellm.__file__))'`.

Langfuse UI, no command: **Tracing → Filters → Trace Tags → `fallback:true` → Only** (or type `traceTags:"fallback:true"` in the search bar) shows only fallback calls; open a row → `litellm_request` → **Metadata** for the fields.

---

## 18. Verify trace fields, reader context and carousel screenshots

```powershell
uv run python scripts/check_trace_fields.py
```
**[reusable, free, read-only]** Finds the newest reader, normal planner and fallback `litellm_request` in Langfuse (project keys from .env, never printed) and prints model_alias, model_resolved, provider, fallback_used, call_failed, first_tried_alias, first_tried_model and vram_used_bytes. Success: `1a reader: PASS`, `1b planner: PASS`, `1c fallback: PASS`, exit 0. `NOT FOUND` means run `uv run pytest -m openrouter tests/integration/test_trace_fields_live.py` (2 requests).

```powershell
Select-String -Path config/litellm.yaml -Pattern "model_name: reader" -Context 0,5
```
**[reusable, as a check]** Shows what the config asks for: `model: ollama_chat/qwen3:8b` and `num_ctx: 8192`.

```powershell
ollama ps
```
**[reusable]** After a reader call: the context Ollama ACTUALLY loaded. Success: `qwen3:8b ... 100% GPU  8192`. `4096` means num_ctx isn't reaching Ollama: fix `num_ctx: 8192` in config/litellm.yaml, then `docker compose up -d --wait litellm`, call the reader again and recheck.

```powershell
(Invoke-RestMethod http://127.0.0.1:11434/api/ps).models | Select-Object name, context_length, size_vram
```
**[reusable]** The same as numbers: `context_length 8192`, `size_vram 6194766806` (the bytes the trace records as vram_used_bytes).

```powershell
uv run --with playwright==1.66.0 playwright install chromium
```
**[one-time]** Downloads Playwright's headless Chromium. `--with` uses a throwaway environment, so pyproject.toml and uv.lock don't change.

```powershell
uv run --with playwright==1.66.0 python scripts/carousel_screenshots.py --vram-jump
```
**[reusable, free]** Logs in to local Langfuse and Grafana with the .env credentials (never printed) and writes 4 cropped PNGs (dark, 1600x1000 at 2x) to `docs/assets/carousel/` (git-ignored): langfuse-fallback, langfuse-planner, langfuse-filtered-list, grafana-vram. `--vram-jump` unloads Qwen, waits 90 s, makes 1 local reader call and waits 60 s, so the graph shows the jump (about 2.5 minutes in all). Add `--only list grafana` (any of fallback, planner, list, grafana) to redo some shots.

Langfuse fallback-only list, both filters pre-applied (no command): `http://localhost:3001/project/warden-dev/traces?filter=name%3BstringOptions%3B%3Bany+of%3Blitellm_request%2CtraceTags%3BarrayOptions%3B%3Bany+of%3Bfallback%253Atrue`

---

## 19. Phase 1, Task P1.1: schema and migrations

```powershell
uv add "alembic>=1.20.1" "sqlalchemy>=2.1.10"
```
**[one-time]** Adds Alembic (migrations) and SQLAlchemy 2.1 (the connection layer under it; it uses the psycopg 3 driver we already have) to pyproject.toml and uv.lock. Success: `+ alembic==1.20.1`, `+ sqlalchemy==2.1.10`.

```powershell
uv sync --locked
```
**[reusable]** What CI runs first: installs exactly what uv.lock says and fails if pyproject.toml and uv.lock disagree. Success: `Checked 32 packages`, exit 0.

```powershell
uv run alembic upgrade head --sql
```
**[reusable, no database needed]** Prints the SQL every pending migration would run, without connecting. Use it to review a migration before applying it. Success: `CREATE TABLE tenants ...` through `COMMIT;`.

```powershell
.\scripts\tasks.ps1 up
```
**[reusable]** Starts the stack and runs doctor. Success: `All OK.` Don't pipe it through `2>&1` in Windows PowerShell 5.1: Docker's progress lines on stderr then become errors and the script stops.

```powershell
'\dt' | docker compose exec -T postgres sh -c 'psql -U $POSTGRES_USER -d $POSTGRES_DB'
```
**[reusable]** Lists tables in Warden's database. The command goes in on stdin and `$POSTGRES_USER` is expanded inside the container, so no secret appears on your command line and PowerShell can't mangle the quotes. Before the first migration: `Did not find any relations.`

```powershell
.\scripts\tasks.ps1 migrate
```
**[reusable]** `alembic upgrade head`: applies every migration the database hasn't run yet; already applied ones are skipped. Needs `up`. Success: `Running upgrade  -> 0001, Core schema: tenants, documents, chunks.` on the first run, nothing on later runs. Linux/CI: `make migrate`.

```powershell
uv run alembic current
```
**[reusable]** Which revision the database is at (read from its `alembic_version` table). Success: `0001 (head)`.

```powershell
'\d chunks' | docker compose exec -T postgres sh -c 'psql -U $POSTGRES_USER -d $POSTGRES_DB'
```
**[reusable]** Shows the chunks table: columns, the generated `tsv`, `embedding vector(1024)`, the unique and check constraints and the composite foreign key `chunks_document_tenant_fkey`. Swap in `\d documents` or `\d tenants`.

```powershell
uv run pytest -m integration tests/integration/test_migrations.py
```
**[reusable, free]** Creates a throwaway `warden_test_<random>` database, migrates it up, down and up, checks the constraints, then drops it (even if a test fails). Never touches the real database. Success: `6 passed`.

```powershell
"SELECT datname FROM pg_database WHERE datname LIKE 'warden_test_%';" | docker compose exec -T postgres sh -c 'psql -U $POSTGRES_USER -d $POSTGRES_DB'
```
**[reusable]** Confirms no throwaway test database was left behind. Success: `(0 rows)`.

```powershell
uv run alembic downgrade -1
```
**[reusable, careful: drops tables and their data; not run in this task, the integration test exercises downgrade on a throwaway database]** Undoes the latest migration (for 0001: drops chunks, documents, tenants). Only on a database whose data you can lose. `uv run alembic upgrade head` puts the tables back, empty.

```powershell
.\scripts\tasks.ps1 lint
.\scripts\tasks.ps1 test
uv run pytest -m integration
.\scripts\tasks.ps1 precommit
```
**[reusable]** The finish line for any task. Success here: lint clean, `88 passed`, `20 passed`, every hook `Passed`.

---

## 20. Phase 1, Task P1.2: EDGAR downloader

Needs `EDGAR_USER_AGENT` in `.env`: a name and contact email, e.g. `Your Name you@example.com` (placeholder; the SEC requires a declared User-Agent). The downloader never prints it.

```powershell
git fetch origin
git rev-list --left-right --count main...origin/main
```
**[reusable]** Before starting a task: `0	0` means local main and GitHub's main are the same commit. `0	3` means GitHub has 3 commits you don't (for example after a PR merge).

```powershell
git switch main
git merge --ff-only origin/main
git switch -c phase1/p1.2-edgar-downloader
```
**[reusable pattern]** Move local main forward to GitHub's main (fails safely instead of creating a merge if they diverged), then start the task branch from it.

```powershell
uv remove --dev httpx
uv add "httpx>=0.29.0"
uv add "pydantic>=2.14.4"
```
**[one-time]** httpx becomes a runtime dependency (the downloader ships in the package), and pydantic is added for the manifest models (D-017). Success: `+ pydantic==2.14.4`; `uv.lock` updated.

```powershell
uv run pytest -m edgar
```
**[reusable, 1 real request to SEC EDGAR]** Opt-in network test: fetches Apple's submissions JSON through the real client. Excluded from `test` by default. Success: `1 passed`.

```powershell
uv run python -m warden.ingest.edgar resolve
```
**[one-time]** Fills in names and 10-digit CIKs for tickers in `config/corpus.toml` from the SEC's `company_tickers.json` (1 request). Only rows without a CIK are filled, so a documented override (XOM, D-016) is kept. Success: one `TICKER CIK NAME` line per company, `Requests made: 1`.

```powershell
.\scripts\tasks.ps1 download
```
**[reusable]** `uv run python -m warden.ingest.edgar download`. First run (no manifest): selects each company's latest 5 10-Ks with year ≤ 2025, downloads them to `data\raw\edgar\<cik>\<accession_no>\<primary_document>` and writes `evals\datasets\corpus\edgar_manifest.json`. Success on 2026-12-17: `Filings: 50   Total bytes: 260,409,659 (248.3 MiB)`, `Requests made: 98   Downloaded: 50`, `Failures: 0`. Later runs verify every file by sha256 with no requests: `Requests made: 0   Downloaded: 0   Skipped (sha256 verified, no request): 50`. Linux/CI: `make download`.

```powershell
.\scripts\tasks.ps1 download --refresh
```
**[reusable, only when needed]** Reads submissions again for companies in `corpus.toml` that are missing from the manifest, and only those. Without it, such a company is reported as a failure: `not in the manifest; rerun with --refresh to select it`.

```powershell
git status --short --ignored data/
```
**[reusable]** Proves the raw filings stay out of git. Success: `!! data/` (ignored). `??` or `A` would mean they could be committed.

If a run reports `sha256 ... does not match the manifest; not overwritten`: the file named in the message changed on disk. Find out why; delete that one file and rerun `download` to fetch it again (the new bytes are checked against the manifest too).

```powershell
.\scripts\tasks.ps1 lint
.\scripts\tasks.ps1 test
uv run pytest -m integration
.\scripts\tasks.ps1 precommit
```
**[reusable]** The finish line. Success here: lint clean, `142 passed`, `24 passed`, every hook `Passed`.

```powershell
git push -u origin phase1/p1.2-edgar-downloader
gh pr create --base main --title "P1.2: EDGAR downloader" --body-file <path-to-pr-body.md>
gh pr checks <pr-number> --watch
```
**[reusable pattern]** Push the task branch, open its PR into main, and wait for the GitHub Actions checks. Success: both `lint and unit tests` and `secret scan (gitleaks)` show `pass`. Never push to main; you review and merge.

---

## 21. Phase 1, Task P1.3: Docling parsing

```powershell
git fetch origin
git rev-list --left-right --count main...origin/main
git switch main
git pull --ff-only
git switch -c phase1/p1.3-docling-parsing
```
**[reusable pattern]** Start the task from GitHub's main. Success: `0	6` before the pull (6 commits from the P1.2 merge), `0	0` after it, then `Switched to a new branch`.

```powershell
uv add "docling-slim[format-web]==2.159.1"
```
**[one-time]** Docling's HTML parsing without torch or playwright (D-018): 46 packages, about 141 MB. Success: `+ docling-slim==2.159.1` and `uv.lock` updated.

```powershell
.\scripts\tasks.ps1 parse
```
**[reusable]** `uv run python -m warden.ingest.parse` (Linux/CI: `make parse`). Parses every filing in the manifest into `data\parsed\edgar\<cik>\<accession_no>\<primary_document>.json` plus a `.meta.json` sidecar and writes `evals\datasets\corpus\parse_report.json`. Success on 2026-12-18 (first run, about 8.5 minutes): `Filings: 50   Parsed now: 50   Cached (skipped): 0   Failed: 0`, `All key Items 1, 1A, 7, 7A, 8 as headers: 48/50`. Second run: `Parsed now: 0   Cached (skipped): 50`. Exit code 1 if any filing failed, 2 if there's no manifest or another parse is running. For timings you'll quote, keep the computer awake and on AC power (a sleep shows up as a gap between `seconds` and `cpu_seconds` in the report).

```powershell
Remove-Item -Recurse -Force data\parsed\edgar
```
**[only when needed]** Throws away the parse cache (git-ignored task output) to force a full reparse. Not needed after a Docling or pre-clean change: the cache key already reparses exactly what changed.

If a run says `another parse run holds ...\.parse.lock`: wait for the other run, or, if none is running, a previous run crashed; delete that file and run again.

```powershell
uv run python scripts/spot_check_headings.py
```
**[reusable]** Prints each promoted Item heading of 5 filings (AAPL 2025, AMZN 2024, JPM 2025, WMT 2025, XOM 2022) with the first 80 characters that follow it. Pass `TICKER:YEAR` pairs for others. Success: each heading is followed by its own section's text.

```powershell
git status --short --ignored data/
```
**[reusable]** Success: `!! data/` (ignored), so parsed output can't be committed.

```powershell
Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Microsoft-Windows-Kernel-Power'; Id=42,107,506,507; StartTime=(Get-Date).AddHours(-2)}
```
**[reusable, diagnosis]** Lists sleep (42/107) and Modern Standby (506/507) events in the last 2 hours. Use it when parse timings look impossible. Success for a clean timing run: no events during the run (with none at all PowerShell prints `No events were found that match the specified selection criteria`).

```powershell
uv run pytest tests/test_parse.py tests/test_preclean.py -q
```
**[reusable]** The 44 parsing tests, including the real time-limit test. Success: `44 passed`.

```powershell
.\scripts\tasks.ps1 lint
.\scripts\tasks.ps1 test
uv run pytest -m integration
.\scripts\tasks.ps1 precommit
```
**[reusable]** The finish line. Success here: lint clean, `186 passed`, `24 passed`, every hook `Passed`. Integration needs the stack up (`.\scripts\tasks.ps1 up`).

```powershell
git push -u origin phase1/p1.3-docling-parsing
gh pr create --base main --title "P1.3: Docling parsing" --body-file <path-to-pr-body.md>
gh pr checks <pr-number> --watch
```
**[reusable pattern]** Push the task branch, open its PR into main and wait for CI. Success: every check `pass`. You review and merge.

---

## 22. Phase 1, Task P1.4: chunking

```powershell
git fetch origin
git rev-list --left-right --count main...origin/main
git switch main
git pull --ff-only
git switch -c phase1/p1.4-chunking
```
**[reusable pattern]** Start the task from GitHub's main. Success: `0	9` before the pull (the P1.3 merge), `0	0` after it, then `Switched to a new branch`.

```powershell
uv add "tokenizers==1.0.0"
```
**[one-time]** The Rust tokenizer library, no torch or transformers (D-026). Success: `+ tokenizers==1.0.0` and `uv.lock` updated.

```powershell
.\scripts\tasks.ps1 chunk
```
**[reusable]** `uv run python -m warden.ingest.chunk` (Linux/CI: `make chunk`). The first run downloads BGE-M3's `tokenizer.json` (17,098,108 bytes) at the commit pinned in `config\tokenizer.toml` into `data\models\` and checks its sha256; after that it never touches the network. Chunks every parsed filing into `data\chunks\edgar\<cik>\<accession_no>.jsonl` plus a `.meta.json` sidecar and writes `evals\datasets\corpus\chunk_report.json`. Success on 2026-12-20 (run from an empty cache 72.6 s): `Filings: 50   Chunked now: 50   Cached (skipped): 0   Failed: 0`, `over max: 0`, `Without page: 0`, ten threshold trips (JPM Item 15, XOM Item 16) and two text fallbacks (JNJ 2021, 2022 Item 8). Second run (5.2 s): `Chunked now: 0   Cached (skipped): 50`. Exit code 1 if any filing failed, 2 if there's no manifest, the tokenizer can't be loaded, or a parse or chunk run holds the lock.

If it says `... has sha256 <x>, expected <y>`: the tokenizer file on disk isn't the pinned one. Delete it (`Remove-Item data\models\BAAI--bge-m3 -Recurse`) and run `chunk` again online.

```powershell
Remove-Item -Recurse -Force data\chunks\edgar
```
**[only when needed]** Throws away the chunk cache (git-ignored task output) to force a full re-chunk, e.g. for timings. Not needed after a rule, tokenizer or config change: those are in the cache key.

```powershell
uv run python scripts/spot_check_chunks.py
```
**[reusable]** Prints, with a fixed seed: 10 JPM `page_xref` chunks with the stated page range and `inside=True/False`, 10 JNJ `text_fallback` chunks, 10 XOM `unmapped` chunks, 3 chunks from each of 5 filings, and every edge where a JPM `page_xref` label starts or stops. Success: every `inside=True`, and each edge falls on a section heading (e.g. `-> p133 [7A/page_xref] '| MARKET RISK MANAGEMENT |'`). Add `--seed 7` for another sample.

```powershell
Get-Content data\chunks\edgar\0000019617\<accession_no>.jsonl -TotalCount 1
```
**[reusable]** Look at one chunk record (JPM's CIK; accession numbers are in `evals\datasets\corpus\edgar_manifest.json`). Success: one JSON line with `section`, `section_source`, `section_evidence`, `page`, `token_count`, `chunk_key` and `text`.

```powershell
git status --short --ignored data/
```
**[reusable]** Success: `!! data/` (ignored), so chunks and the tokenizer file can't be committed.

```powershell
uv run pytest tests/test_tokenizer.py tests/test_tables.py tests/test_blocks.py tests/test_labels.py tests/test_chunk.py -q
```
**[reusable]** The 74 chunking tests: tokenizer pin and sha256, table alignment on a real AAPL table, footer filter, sizing, every labelling rule with its negative cases, cache and offline run. Success: `74 passed`.

```powershell
Start-Process "$env:LOCALAPPDATA\Programs\DockerDesktop\Docker Desktop.exe"
.\scripts\tasks.ps1 up
```
**[reusable]** Docker Desktop here is a per-user install; start it, wait for the engine, then bring the stack up for the integration tests. Success: `All OK.` from doctor. Don't add `2>$null` or `2>&1` to these in Windows PowerShell 5.1: docker writes progress to stderr, and redirecting it turns that into an error.

```powershell
.\scripts\tasks.ps1 lint
.\scripts\tasks.ps1 test
uv run pytest -m integration
.\scripts\tasks.ps1 precommit
```
**[reusable]** The finish line. Success here: lint clean, `260 passed`, `24 passed`, every hook `Passed`.

```powershell
git push -u origin phase1/p1.4-chunking
gh pr create --base main --title "P1.4: section-aware chunking" --body-file <path-to-pr-body.md>
gh pr checks <pr-number> --watch
```
**[reusable pattern]** Push the task branch, open its PR into main and wait for CI. Success: every check `pass`. You review and merge.

---

## 23. Phase 1, Task P1.5: store documents and chunks in Postgres

```powershell
git fetch origin
gh pr view 4 --json state,mergedAt
git rev-list --left-right --count main...origin/main
git switch -c phase1/p1.5-store-chunks
```
**[reusable pattern]** Start the task from GitHub's main once the previous PR is merged. Success: `"state":"MERGED"`, `0	0` (local main equals origin/main; otherwise `git pull --ff-only` first), then `Switched to a new branch`.

```powershell
.\scripts\tasks.ps1 doctor
```
**[reusable]** Postgres must be reachable before migrating. Success: `postgres (127.0.0.1:5432) running/healthy ok ok OK` and `All OK.`

```powershell
.\scripts\tasks.ps1 migrate
```
**[reusable]** Applies migration 0002 (chunk label columns and CHECKs, tenants.slug, documents.chunk_set_sha256/chunker_version, two indexes). Success: `Running upgrade 0001 -> 0002`. It refuses a database that already has tenant rows (`upgrade 0002 refused: table tenants already has rows`): empty it on purpose, then reload.

```powershell
.\scripts\tasks.ps1 load
```
**[reusable]** `uv run python -m warden.ingest.load --tenant firm-a` (Linux/CI: `make load`; another tenant: `.\scripts\tasks.ps1 load --tenant <slug>`, which must be in `config\tenants.toml`). Loads every filing in one transaction each and writes `data\reports\load_report.json`. Success on 2026-12-20, first run: `50 filings: 50 written, 0 skipped, 0 rejected`, `22,624 chunks, 6,654,077 tokens`, `wall 12.2 s, peak memory 85.3 MiB`. Second run (2.1 s): `0 written, 50 skipped, 0 rejected`. Exit code 1 if any filing was rejected (each listed as `REJECTED <ticker> <year> <accession>: <reason>`), 2 for an unknown tenant, no manifest, an unreachable database or a held parse lock.

```powershell
uv run python scripts/verify_load.py
```
**[reusable]** Read-only checks of the database against `evals\datasets\corpus\chunk_report.json`, Postgres' write counters, and a sanity full-text search ("goodwill impairment", Microsoft 2024; change with `--phrase`, `--cik`, `--year`). Success: `7/7 checks match chunk_report.json`; counters `chunks inserted 22,624 updated 0 deleted 0`, unchanged by a rerun of `load`.

```powershell
uv run pytest tests/test_load.py -q
uv run pytest tests/integration/test_migrations.py tests/integration/test_load_live.py -m integration -q
```
**[reusable]** Loader unit tests (strict line model, file checks, allowlist, report) and the database tests (migration up/down/up, every CHECK, cascade, rerun writes nothing, re-chunk, tampered lines, rollback), all in a throwaway database `warden_test_<random>` that is dropped afterwards. Success: `46 passed`, `49 passed`.

```powershell
.\scripts\tasks.ps1 lint
.\scripts\tasks.ps1 test
uv run pytest -m integration
.\scripts\tasks.ps1 precommit
```
**[reusable]** The finish line. Success here: lint clean, `306 passed`, `63 passed`, every hook `Passed`.

```powershell
git push -u origin phase1/p1.5-store-chunks
gh pr create --base main --title "P1.5: store documents and chunks in Postgres" --body-file <path-to-pr-body.md>
gh pr checks <pr-number> --watch
```
**[reusable pattern]** Push the task branch, open its PR into main and wait for CI. Success: every check `pass`. You review and merge.

---

## 24. Phase 1, Task P1.6: chunk statistics

```powershell
git fetch origin
gh pr view 5 --json state,mergedAt
git rev-list --left-right --count main...origin/main
git switch -c phase1/p1.6-chunk-stats
.\scripts\tasks.ps1 doctor
```
**[reusable pattern]** Start the task from GitHub's main once the previous PR is merged, with Postgres up. Success: `"state":"MERGED"`, `0	0`, `Switched to a new branch`, then `All OK.`

```powershell
uv add "pyyaml==6.0.4"
```
**[one-time]** Makes PyYAML a direct dependency (it was only pulled in by other packages); the generator reads the reader's `num_ctx` from `config\litellm.yaml`. Success: `pyproject.toml` and `uv.lock` change, same version.

```powershell
.\scripts\tasks.ps1 chunk-stats
```
**[reusable]** `uv run python -m warden.ingest.stats --tenant firm-a` (Linux/CI: `make chunk-stats`; another tenant: `.\scripts\tasks.ps1 chunk-stats --tenant <slug>`). Reads Postgres in one READ ONLY transaction, cross-checks it against the manifest, `chunk_report.json` and `parse_report.json`, and writes `evals\results\phase1-chunk-stats.json` and `docs\reports\phase1-chunk-statistics.md`. Called `chunk-stats` because `stats` is `docker stats`. Success on 2026-12-20: `50 filings, 22,624 chunks, 6,654,077 tokens; 10 cross-checks passed`. Exit code 1 (and nothing written) if any cross-check fails; 2 for an unknown tenant, a missing input file or an unreachable database. Commit your code first: the report records the last commit of `warden\`, `config\` and `evals\datasets\corpus\`, with `+dirty` if those have uncommitted changes.

```powershell
git add evals/results/phase1-chunk-stats.json docs/reports/phase1-chunk-statistics.md
.\scripts\tasks.ps1 chunk-stats
git diff --stat -- evals/results/phase1-chunk-stats.json docs/reports/phase1-chunk-statistics.md
```
**[reusable]** Proves the report is deterministic: stage the first run's files, run again, and compare. Success: `git diff --stat` prints nothing.

```powershell
uv run pytest tests/test_stats.py -q
uv run pytest tests/integration/test_stats_live.py -m integration -q
```
**[reusable]** Percentile, bucket (edges 1, 32, 33, 512), labelled-share, CIK-mapping and rendering tests; then the generator against a throwaway database (numbers, byte-identical rerun, a mismatch writes nothing, the READ ONLY transaction rejects an INSERT). Success: `35 passed`, `3 passed`.

```powershell
.\scripts\tasks.ps1 lint
.\scripts\tasks.ps1 test
uv run pytest -m integration
.\scripts\tasks.ps1 precommit
```
**[reusable]** The finish line. Success here: lint clean, `341 passed`, `66 passed`, every hook `Passed`.

```powershell
git push -u origin phase1/p1.6-chunk-stats
gh pr create --base main --title "P1.6: chunk-statistics report" --body-file <path-to-pr-body.md>
gh pr checks <pr-number> --watch
```
**[reusable pattern]** Push the task branch, open its PR into main and wait for CI. Success: every check `pass`. You review and merge.

---

## 25. Phase 1, Task P1.7: phase close

```powershell
git fetch origin
gh pr view 6 --json state,mergedAt
git rev-list --left-right --count main...origin/main
git switch -c phase1/p1.7-phase-close
.\scripts\tasks.ps1 doctor
```
**[reusable pattern]** Start from GitHub's main once the previous PR is merged, with Postgres up. Success: `"state":"MERGED"`, `0	0`, `Switched to a new branch`, `All OK.`

```powershell
uv run pytest tests/test_stats.py -q
uv run pytest tests/integration/test_stats_live.py -m integration -q
```
**[reusable]** The report-fix tests: the first full load is a dated, sourced row and is checked against the database; a rerun is labelled `rerun (nothing written)`; table sizes and reruns stay out of the report and go to the run log. Success: `48 passed`, `3 passed`.

```powershell
.\scripts\tasks.ps1 ingest
```
**[reusable]** The whole Phase 1 pipeline for firm-a: `download`, `parse`, `chunk`, `load`, `chunk-stats`, in order, stopping at the first non-zero exit (Linux/CI: `make ingest`). Each step keeps its own checks and the parse lock. Success on 2026-12-20 with everything cached: exit 0 in 36.8 s, ending with `50 filings, 22,624 chunks, 6,654,077 tokens; 11 cross-checks passed` and a `not in the report (run log, git-ignored)` line with the table sizes and `last load run rerun (nothing written)`.

```powershell
$env:POSTGRES_PORT = "1"; .\scripts\tasks.ps1 ingest; Remove-Item Env:POSTGRES_PORT
```
**[one-time]** Shows the stop-at-first-failure rule: with Postgres unreachable, `load` fails and `chunk-stats` never runs. Success: `ingest stopped at 'load' (exit code 2)`. Don't add `2>&1` in Windows PowerShell 5.1: it turns the error line into an exception.

```powershell
git add evals/results/phase1-chunk-stats.json docs/reports/phase1-chunk-statistics.md
.\scripts\tasks.ps1 chunk-stats
git diff --stat -- evals/results/phase1-chunk-stats.json docs/reports/phase1-chunk-statistics.md
```
**[reusable]** Determinism check: stage the first run, run again, compare. Success: `git diff --stat` prints nothing.

```powershell
uv run pytest tests/integration/test_ingest_e2e_live.py -m corpus -s
```
**[reusable, opt-in]** End-to-end proof in a THROWAWAY database (`warden_test_<random>`, never the main one): migrate to head, load firm-a from the cached chunks, run chunk-stats, require JSON and Markdown byte-identical to the committed files, drop the database. Needs the local corpus under `data\` (CI doesn't have it, so it isn't marked `integration`). Success on 2026-12-20: `end-to-end (migrate + load + stats + drop) wall 8.9 s`, `1 passed`.

```powershell
"SELECT count(*) FROM pg_database WHERE datname LIKE 'warden_test_%';" | docker compose exec -T postgres sh -c 'psql -U $POSTGRES_USER -d postgres -tA'
```
**[reusable]** Confirms no throwaway test database was left behind (same pattern as section 19; the user name comes from the container's environment). Success: `0`.

```powershell
.\scripts\tasks.ps1 lint
.\scripts\tasks.ps1 test
uv run pytest -m integration
.\scripts\tasks.ps1 precommit
```
**[reusable]** The finish line. Success here: lint clean, `354 passed`, `66 passed`, every hook `Passed`.

```powershell
git push -u origin phase1/p1.7-phase-close
gh pr create --base main --title "P1.7: Phase 1 close" --body-file <path-to-pr-body.md>
```
**[reusable pattern]** Push the branch and open its PR into main. You review, merge and tag.

---

## 26. Daily use

The seventeen commands you'll run most, in a typical session order.

| # | Command | When |
| --- | --- | --- |
| 1 | `./scripts/tasks.ps1 up` | Start of a session: start the stack and wait until healthy |
| 2 | `./scripts/tasks.ps1 migrate` | After `up`, and after pulling new migrations: brings the database schema to the latest revision (safe to rerun) |
| 3 | `./scripts/tasks.ps1 download` | After a fresh clone or when data/ was cleared: gets the corpus filings and verifies every file against the committed manifest (0 requests when nothing is missing) |
| 4 | `./scripts/tasks.ps1 parse` | After `download`: parses new or changed filings into data/parsed (0 parsed when nothing changed); writes parse_report.json |
| 5 | `./scripts/tasks.ps1 chunk` | After `parse`: chunks new or changed filings into data/chunks with section labels, offline (0 chunked when nothing changed); writes chunk_report.json |
| 6 | `./scripts/tasks.ps1 load` | After `chunk` (and `migrate`): loads new or changed filings into Postgres for tenant firm-a, one transaction each (0 written when nothing changed); check with `uv run python scripts/verify_load.py` |
| 7 | `./scripts/tasks.ps1 ingest` | Instead of rows 3-6 and 8 in one go: download, parse, chunk, load and chunk-stats for firm-a, stopping at the first failure; with nothing changed it writes nothing but an identical report |
| 8 | `./scripts/tasks.ps1 chunk-stats` | After `load`: regenerates the chunk-statistics report from Postgres (read-only, cross-checked); commit code first, then commit the two report files if they changed |
| 9 | `./scripts/tasks.ps1 doctor` | After sleep, a Docker restart or any "connection closed" error (`up` already runs it for you): tells a stale port forward from a real failure |
| 10 | `ollama ps` | Check Qwen is loaded 100% on GPU (VRAM over time: Grafana GPU panel at 127.0.0.1:3002) |
| 11 | `./scripts/tasks.ps1 smoke --local-only` | Prove the stack end to end for free: a reader call traced in Langfuse with tokens, latency and VRAM |
| 12 | `./scripts/tasks.ps1 logs -f` | doctor says SERVICE PROBLEM: read the logs |
| 13 | `uv sync` | After pulling or changing dependencies |
| 14 | `./scripts/tasks.ps1 lint` | Before calling a task done |
| 15 | `./scripts/tasks.ps1 test` | Before calling a task done |
| 16 | `uv run pytest -m integration` | After changing anything in the stack (free; add `-m openrouter` runs only on purpose) |
| 17 | `./scripts/tasks.ps1 down` | End of a session: stop the stack, keep the data |
