# 01 · Phase 0 · Repo skeleton and Python tooling

## 1. What we built

We turned an empty folder of planning docs into a Python 3.12 project managed by **uv**. That covers a git repo (no commits yet), the folder layout from the Build Plan with empty Python packages under `./warden`, one `pyproject.toml` that configures dependencies, **ruff** (lint + format) and **pytest**, a lockfile (`uv.lock`), a `.gitignore`, an `.env.example` listing every secret Phase 0 needs (empty values), a PowerShell task runner (`scripts/tasks.ps1`) with a matching `Makefile`, and one smoke test that proves the package installs and imports.

## 2. Why this

Every later piece of Warden, including the LiteLLM client, the ingestion worker, the CI pipeline and the eval runners, needs answers to boring questions first. Which Python? Where do dependencies come from? What does "lint clean" mean? How do I run the tests? If each task answered those on its own, we'd get drift: one file formatted one way, another file another way, and "works on my machine" bugs. Fixing this on day one costs about 10 files. Fixing it after 5,000 lines of code means a huge reformat diff and broken imports.

It's also the base for AGENTS.md's "definition of done": *tests pass, lint clean*. That rule is only checkable once `lint` and `test` are real commands.

## 3. How it works under the hood

```mermaid
flowchart LR
    PV[.python-version<br/>3.12] --> UV[uv sync]
    PP[pyproject.toml<br/>deps + dev group] --> UV
    UV -->|resolve| LOCK[uv.lock<br/>exact versions + hashes]
    UV -->|create/update| VENV[.venv<br/>Python 3.12.15]
    UV -->|build backend: hatchling| PKG[warden installed<br/>editable in .venv]
    TASKS[tasks.ps1 / Makefile] -->|uv run ruff| RUFF[ruff reads tool.ruff]
    TASKS -->|uv run pytest| PYT[pytest reads tool.pytest.ini_options]
    PYT --> TEST[tests/test_smoke.py imports warden]
    PKG --> TEST
```

**`.python-version`** is one line: `3.12`. uv reads it to pick the interpreter. If 3.12 isn't installed, uv downloads a standalone CPython build into its own cache. On this laptop uv already had `cpython-3.12.15`, even though the system Python is 3.13. So the project never depends on whatever `python.exe` is first on your PATH.

**`uv sync`** does three things in order:
1. **Resolve.** It reads `[project].dependencies` (none yet) and the `dev` group in `[dependency-groups]`, finds versions that satisfy every constraint and `requires-python`, and writes the result to `uv.lock`.
2. **Create the venv.** It creates `.venv/` with the chosen interpreter if it doesn't exist.
3. **Make `.venv` match the lock exactly.** It installs what's missing and *removes* what isn't in the lock. That is what "sync" means, and it's stricter than `pip install`, which only ever adds.

**`uv.lock`** is the exact recipe: every package (including transitive ones like `pluggy`), its version, its source and its file hashes. It's cross-platform: one lock serves Windows, Linux CI and Docker. The top of ours:

```toml
version = 1
revision = 5
requires-python = "==3.12.*"
```

We commit it so CI and every machine get byte-for-byte the same versions. That matters later for the "results record the commit hash" rule: a commit hash only pins behaviour if dependencies are pinned too.

**Why `warden` itself shows up as installed.** `pyproject.toml` has a `[build-system]` (hatchling). That tells uv "this is a real package", so `uv sync` builds and installs `./warden` into `.venv` in **editable** mode. Python then imports straight from your folder, and edits show up without reinstalling. Without a build system, uv treats the project as a bag of scripts and doesn't install it. `import warden` would then only work by accident, depending on the current directory.

**How ruff and pytest find their config.** Both tools start from the current directory, walk up until they find a `pyproject.toml` with their section, and use it:
- ruff looks for `[tool.ruff]` (and `[tool.ruff.lint]`, `[tool.ruff.lint.isort]`).
- pytest looks for `[tool.pytest.ini_options]`. You can see it in the real output: `configfile: pyproject.toml` and `testpaths: tests`.

**`uv run <cmd>`** runs `<cmd>` inside `.venv` after checking that the env still matches the lock (it syncs first if not). You never need to "activate" the venv.

## 4. How we did it

1. `git init` (no commit).
2. Created the Build Plan layout. Every folder under `warden/` that will hold Python got an empty `__init__.py`, including `warden/agents/` itself so `warden.agents.baseline` is a normal package. Non-Python folders that would otherwise be empty got a `.gitkeep`, because git doesn't track empty folders.
3. Wrote `pyproject.toml`:

```toml
# pyproject.toml
[project]
name = "warden"
version = "0.1.0"
requires-python = ">=3.12,<3.13"
dependencies = []

[dependency-groups]
dev = [
    "pytest>=8",
    "ruff>=0.8",
]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"
```

```toml
[tool.ruff]
line-length = 100
target-version = "py312"

[tool.ruff.lint]
select = [
    "E",   # pycodestyle errors
    "W",   # pycodestyle warnings
    "F",   # pyflakes
    "I",   # isort (import order)
    "B",   # flake8-bugbear (likely bugs)
    "UP",  # pyupgrade (modern 3.12 syntax)
    "SIM", # flake8-simplify
]

[tool.pytest.ini_options]
testpaths = ["tests"]
addopts = "-ra --strict-markers"
```

4. `.gitignore` ignores `.env` (and `.env.*`) but re-includes `.env.example` with `!.env.example`. It ignores `.venv/` but **not** `uv.lock` and **not** `evals/results/`, because results are committed.
5. `.env.example` has one comment line per key and no values: Postgres, LiteLLM master key, OpenRouter key, planner and fallback model IDs, Langfuse keys and secrets, and the Grafana admin password.
6. `scripts/tasks.ps1`: a `switch` over the command name. The key helper stops on the first failing tool and passes its exit code through:

```powershell
# scripts/tasks.ps1
function Invoke-Step {
    param([string]$Exe, [string[]]$Arguments)
    Write-Host "> $Exe $($Arguments -join ' ')" -ForegroundColor Cyan
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
```

The `Makefile` has the same four targets (`sync`, `lint`, `format`, `test`) for Linux/CI.

7. `tests/test_smoke.py`:

```python
from importlib.metadata import version

import warden


def test_warden_package_is_installed_and_importable() -> None:
    assert warden.__name__ == "warden"
    assert version("warden") == "0.1.0"
```

The second assertion matters. `importlib.metadata.version` only works if `warden` was really *installed*, not just found on `sys.path`. So the test proves the build-system setup works.

## 5. Why we did it this way

| Choice | Alternatives | Why this one |
| --- | --- | --- |
| **uv** | pip + venv + pip-tools; Poetry | One tool for Python install + venv + lock + run, and much faster. Poetry also locks but doesn't manage Python versions and is slower. pip has no lockfile without extra tools. |
| **Flat layout** (`./warden`) | `src/warden` | The Build Plan specifies `./warden`, and the plan is the source of truth. `src/` layout prevents "tests pass only because the cwd is on sys.path". We get the same protection by installing the package and asserting `version("warden")`. |
| **hatchling** build backend | setuptools; no build system | Minimal config, and it finds a flat package by name. Skipping a build system would leave `warden` uninstalled. |
| **`dependency-groups` (PEP 735)** for dev tools | `[project.optional-dependencies]` extras | Dev tools aren't a feature users install. Groups aren't published with the package, and `uv sync` includes `dev` by default. |
| **ruff** for lint + format | flake8 + isort + black | One fast tool, one config section, same rules. |
| **`tasks.ps1` + `Makefile`** | Makefile only; `just`/`invoke` | The Build Plan says `Makefile`, while AGENTS.md says `scripts/tasks.ps1`. `make` isn't installed on Windows by default, but CI runners (Linux) have it. So we keep both, with identical targets. The docs weren't edited. |

## 6. Trade-offs

- **Gained:** reproducible installs (lock + pinned Python), one-command lint/test, a CI-ready base, and secrets that can't be committed by accident.
- **Gave up:** two task runners must be kept in sync by hand. A flat layout is slightly less strict than `src/`. `requires-python = "<3.13"` blocks 3.13 on purpose. Widen it only when the stack (Docling, torch, etc.) is confirmed on 3.13.
- **Choose differently when:** if a Windows-only team never runs Linux CI, drop the Makefile. If the package were published to PyPI, `src/` layout would be worth the deviation.

## 7. Impact

- Next tasks (Docker Compose, LiteLLM routing, CI) can add dependencies with `uv add <pkg>` and get them locked automatically.
- AGENTS.md's "tests pass, lint clean" is now a real check: `./scripts/tasks.ps1 lint` and `./scripts/tasks.ps1 test`.
- No eval metrics change yet. Test count went from 0 to 1 passing.

## 8. Changes made

Created:
- `.git/` (via `git init`, no commits)
- `pyproject.toml`, `.python-version`, `uv.lock`, `.gitignore`, `.env.example`
- `scripts/tasks.ps1`, `Makefile`
- `tests/test_smoke.py`
- `warden/__init__.py` plus empty `__init__.py` in `ingest/`, `retrieval/`, `rag/`, `auth/`, `tools/`, `agents/`, `agents/baseline/`, `agents/warden/`, `security/`, `harness/`, `mcp_server/`, `api/`
- `.gitkeep` in `evals/datasets/`, `evals/redteam/`, `evals/runners/`, `evals/results/`, `bench/`, `monitoring/`, `web/`, `config/`
- `tutorial/01-phase0-repo-skeleton.md`, `tutorial/README.md`

New commands: `uv sync`, `./scripts/tasks.ps1 sync|lint|format|test` (or `make sync|lint|format|test`).

## 9. Try it yourself

```powershell
uv sync
```
Expect `Resolved 8 packages` and `warden==0.1.0 (from file:///...)` on a first run. Our real first run:

```
Using CPython 3.12.15
Creating virtual environment at: .venv
Resolved 8 packages in 467ms
...
 + pytest==9.2.0
 + ruff==0.17.7
 + warden==0.1.0 (from file:///C:/Users/asind/Desktop/Warden)
```

```powershell
./scripts/tasks.ps1 lint
```
Real output:
```
> uv run ruff check .
All checks passed!
> uv run ruff format --check .
24 files already formatted
```

```powershell
./scripts/tasks.ps1 test
```
Real output (trimmed):
```
platform win32 -- Python 3.12.15, pytest-9.2.0, pluggy-1.7.0
rootdir: C:\Users\asind\Desktop\Warden
configfile: pyproject.toml
testpaths: tests
collected 1 item

tests\test_smoke.py .                                                    [100%]

============================== 1 passed in 0.03s ==============================
```

```powershell
./scripts/tasks.ps1 frobnicate; $LASTEXITCODE
```
Prints `Unknown command: 'frobnicate'`, the list of commands, then `1`.

Experiment: add `import os` to `warden/__init__.py`, then run `lint`. Ruff reports `F401` (unused import). Run `./scripts/tasks.ps1 format` to auto-fix it.

## 10. Common mistakes and debugging

- **"running scripts is disabled on this system".** Your PowerShell execution policy blocks `.ps1` files. This machine already had `RemoteSigned` for CurrentUser, which allows local scripts. If you see the error elsewhere, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`. It only affects your user, and it still blocks unsigned scripts *downloaded* from the internet.
- **`ModuleNotFoundError: No module named 'warden'` in tests.** The package isn't installed. Check that `[build-system]` exists in `pyproject.toml`, then rerun `uv sync`.
- **uv picks Python 3.13.** `.python-version` is missing or `requires-python` was widened. Run `uv python pin 3.12`.
- **`uv.lock` out of date** after editing `pyproject.toml` by hand. Run `uv lock` (or `uv sync`). In CI, use `uv sync --locked` so a stale lock fails loudly instead of silently re-resolving.
- **`.env` committed by accident.** Check with `git status`. It must never appear. If it was ever committed, rotate every key in it: removing the file doesn't remove it from history.
- **Makefile "missing separator".** Recipe lines must start with a real tab, not spaces.

## 11. Interview questions

1. **Why commit `uv.lock` but not `.venv`?** The lock is a small, cross-platform recipe of exact versions and hashes, so anyone can rebuild the same env. The venv is a big, machine-specific build of that recipe.
2. **What's the difference between `uv sync` and `pip install -r requirements.txt`?** `sync` makes the env *exactly* match the lock, including removing extras, and creates the venv and picks Python. pip only adds packages and has no lock by default.
3. **Why does the smoke test call `importlib.metadata.version`?** Importing can succeed by accident if the folder is on `sys.path`. Reading package metadata proves the package was really installed, which is what Docker and CI will rely on.
4. **Flat vs `src/` layout?** `src/` forces you to install before testing, which catches packaging bugs. Flat is simpler and matches our plan. We recover most of the safety by installing editable and testing the metadata.
5. **Why keep both a Makefile and a PowerShell script?** Windows developers don't have `make` by default, and Linux CI does. Same targets in both, so the docs and CI stay consistent.

## 12. Further reading

- uv docs, projects and lockfiles: https://docs.astral.sh/uv/concepts/projects/
- Ruff configuration: https://docs.astral.sh/ruff/configuration/
- pytest configuration (`pyproject.toml`): https://docs.pytest.org/en/stable/reference/customize.html
- PEP 735, dependency groups: https://peps.python.org/pep-0735/
