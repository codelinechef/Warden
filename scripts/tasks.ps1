<#
.SYNOPSIS
    Warden task runner for Windows PowerShell (mirrors the Makefile).
.EXAMPLE
    ./scripts/tasks.ps1 lint
.EXAMPLE
    ./scripts/tasks.ps1 logs -f    # extra arguments are passed to `docker compose logs`
#>
param(
    [Parameter(Position = 0)]
    [string]$Command = "help",
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Rest = @()
)

$ErrorActionPreference = "Stop"
# Run from the repo root no matter where the script is called from.
Set-Location (Split-Path -Parent $PSScriptRoot)

$Tasks = [ordered]@{
    sync               = "Install/refresh dependencies from uv.lock (uv sync)"
    lint               = "Lint and check formatting (ruff check + ruff format --check)"
    format             = "Auto-fix lint issues and format code (ruff)"
    test               = "Run unit tests (pytest, excludes integration tests)"
    "test-integration" = "Run integration + openrouter tests (needs 'up'; spends ~2 OpenRouter requests)"
    up                 = "Check Ollama, start the stack, wait until healthy, then run doctor"
    migrate            = "Apply database migrations up to the latest (alembic upgrade head; needs 'up')"
    download           = "Download/verify the 10-K corpus from SEC EDGAR (needs EDGAR_USER_AGENT; add --refresh)"
    parse              = "Parse the downloaded filings with Docling into data/parsed (cached; writes parse_report.json)"
    chunk              = "Chunk the parsed filings into data/chunks with section labels (cached, offline; writes chunk_report.json)"
    load               = "Load data/chunks into Postgres for tenant firm-a (add --tenant <slug>; reruns write nothing)"
    "chunk-stats"      = "Write the Phase 1 chunk-statistics report from Postgres (read-only; add --tenant <slug>)"
    ingest             = "Whole Phase 1 pipeline for firm-a: download, parse, chunk, load, chunk-stats; stops at the first failure"
    down               = "Stop the stack; data volumes are KEPT (docker compose down)"
    ps                 = "Show stack containers and health (docker compose ps)"
    logs               = "Show recent stack logs; extra args pass through, e.g. 'logs -f'"
    stats              = "One-shot CPU/RAM use per container (docker stats --no-stream)"
    doctor             = "Diagnose the stack: health, in-network vs Windows probes, stale port forwards"
    precommit          = "Run every pre-commit hook on all files (ruff, gitleaks, whitespace, yaml/toml)"
    "ci-local"         = "Run what CI runs: uv sync --locked, lint, unit tests, gitleaks over git history"
    smoke              = "Phase 0 smoke test: reader + planner traced with VRAM (1 OpenRouter request; add --local-only for 0)"
}

# Same image, version and digest as .github/workflows/ci.yml (keep the two in step).
$GitleaksImage = "ghcr.io/gitleaks/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f"

function Invoke-Step {
    param([string]$Exe, [string[]]$Arguments)
    Write-Host "> $Exe $($Arguments -join ' ')" -ForegroundColor Cyan
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

function Stop-WithError {
    param([string]$Message)
    Write-Host "ERROR: $Message" -ForegroundColor Red
    exit 1
}

function Assert-EnvFile {
    # Checks that required keys are present and non-empty. Never prints values.
    if (-not (Test-Path ".env")) {
        Stop-WithError ".env not found. Create it with: Copy-Item .env.example .env  (then fill in the values)"
    }
    $required = @(
        "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB",
        "LITELLM_MASTER_KEY", "OPENROUTER_API_KEY", "PLANNER_MODEL", "PLANNER_FALLBACK_MODEL",
        "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_NEXTAUTH_SECRET", "LANGFUSE_SALT",
        "LANGFUSE_ENCRYPTION_KEY", "LANGFUSE_POSTGRES_PASSWORD", "LANGFUSE_CLICKHOUSE_PASSWORD",
        "LANGFUSE_REDIS_PASSWORD", "LANGFUSE_MINIO_PASSWORD", "LANGFUSE_INIT_USER_EMAIL",
        "LANGFUSE_INIT_USER_PASSWORD", "GRAFANA_ADMIN_PASSWORD"
    )
    foreach ($key in $required) {
        $line = Get-Content ".env" | Where-Object { $_ -match "^\s*$key\s*=" } | Select-Object -Last 1
        $value = if ($line) { ($line -split "=", 2)[1].Trim().Trim('"').Trim("'") } else { "" }
        if (-not $value) { Stop-WithError "$key is missing or empty in .env" }
    }
}

function Assert-Ollama {
    # Ollama runs on the Windows host (CLAUDE.md); Compose does not start it, and the reader
    # fails closed without it. Containers reach it at host.docker.internal:11434.
    try {
        $version = (Invoke-RestMethod "http://127.0.0.1:11434/api/version" -TimeoutSec 5).version
        Write-Host "Ollama $version is answering on http://127.0.0.1:11434" -ForegroundColor Green
    }
    catch {
        Stop-WithError ("Ollama is not answering at http://127.0.0.1:11434/api/version. " +
            "It runs on the host and is not started by Compose: open the Ollama app " +
            "(or run 'ollama serve' in another terminal), then run up again.")
    }
}

function Show-Help {
    Write-Host "Usage: ./scripts/tasks.ps1 <command>`n"
    Write-Host "Available commands:"
    foreach ($name in $Tasks.Keys) {
        Write-Host ("  {0,-17} {1}" -f $name, $Tasks[$name])
    }
}

switch ($Command) {
    "sync" { Invoke-Step "uv" @("sync") }
    "lint" {
        Invoke-Step "uv" @("run", "ruff", "check", ".")
        Invoke-Step "uv" @("run", "ruff", "format", "--check", ".")
    }
    "format" {
        Invoke-Step "uv" @("run", "ruff", "check", "--fix", ".")
        Invoke-Step "uv" @("run", "ruff", "format", ".")
    }
    # Integration/openrouter tests are excluded by addopts in pyproject.toml; -m overrides it.
    "test" { Invoke-Step "uv" @("run", "pytest") }
    "test-integration" { Invoke-Step "uv" @("run", "pytest", "-m", "integration or openrouter") }
    "up" {
        Assert-EnvFile
        Assert-Ollama
        Invoke-Step "docker" @("compose", "up", "-d", "--wait")
        # Healthy containers are not enough on Windows: doctor also checks each published port
        # from Windows (stale port forwards). Fails the command unless everything is OK.
        Invoke-Step "uv" @("run", "python", "scripts/doctor.py")
    }
    # Alembic reads POSTGRES_* from the environment or .env (warden/db/settings.py).
    "migrate" { Invoke-Step "uv" @("run", "alembic", "upgrade", "head") }
    # Reruns verify files against evals/datasets/corpus/edgar_manifest.json and download nothing.
    "download" { Invoke-Step "uv" (@("run", "python", "-m", "warden.ingest.edgar", "download") + $Rest) }
    # One filing at a time in a child process with the network blocked; reruns parse nothing.
    "parse" { Invoke-Step "uv" @("run", "python", "-m", "warden.ingest.parse") }
    # Downloads the pinned tokenizer once, then runs offline under the parse lock; reruns chunk nothing.
    "chunk" { Invoke-Step "uv" @("run", "python", "-m", "warden.ingest.chunk") }
    # One transaction per filing under the parse lock; unchanged filings are skipped (needs 'migrate').
    "load" {
        $LoadArgs = if ($Rest) { $Rest } else { @("--tenant", "firm-a") }
        Invoke-Step "uv" (@("run", "python", "-m", "warden.ingest.load") + $LoadArgs)
    }
    # Read-only; cross-checks against chunk_report.json and writes nothing on a mismatch.
    "chunk-stats" {
        $StatsArgs = if ($Rest) { $Rest } else { @("--tenant", "firm-a") }
        Invoke-Step "uv" (@("run", "python", "-m", "warden.ingest.stats") + $StatsArgs)
    }
    # No logic of its own: runs the five tasks above in order (each keeps its own checks and the
    # parse lock) and stops at the first non-zero exit code.
    "ingest" {
        foreach ($Step in @("download", "parse", "chunk", "load", "chunk-stats")) {
            Write-Host "== ingest: $Step ==" -ForegroundColor Cyan
            & $PSCommandPath $Step
            if ($LASTEXITCODE -ne 0) {
                Write-Host "ingest stopped at '$Step' (exit code $LASTEXITCODE)" -ForegroundColor Red
                exit $LASTEXITCODE
            }
        }
    }
    "down" { Invoke-Step "docker" @("compose", "down") }
    "ps" { Invoke-Step "docker" @("compose", "ps") }
    "logs" { Invoke-Step "docker" (@("compose", "logs", "--tail", "100") + $Rest) }
    "stats" { Invoke-Step "docker" @("stats", "--no-stream") }
    "doctor" { Invoke-Step "uv" @("run", "python", "scripts/doctor.py") }
    "smoke" { Invoke-Step "uv" (@("run", "python", "scripts/smoke.py") + $Rest) }
    "precommit" { Invoke-Step "uv" @("run", "pre-commit", "run", "--all-files") }
    "ci-local" {
        # The same steps as .github/workflows/ci.yml, in the same order.
        Invoke-Step "uv" @("sync", "--locked")
        Invoke-Step "uv" @("run", "ruff", "check", ".")
        Invoke-Step "uv" @("run", "ruff", "format", "--check", ".")
        Invoke-Step "uv" @("run", "pytest")
        Invoke-Step "docker" @("run", "--rm", "-v", "${PWD}:/repo", $GitleaksImage,
            "git", "/repo", "--redact", "--verbose", "--exit-code", "1")
    }
    "help" { Show-Help }
    default {
        Write-Host "Unknown command: '$Command'`n" -ForegroundColor Red
        Show-Help
        exit 1
    }
}
