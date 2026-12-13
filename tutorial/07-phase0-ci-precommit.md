# 07 · Phase 0 · CI skeleton and pre-commit checks

## 1. What we built

Three layers of automatic checks, from fastest to latest:
- **`.gitattributes`** makes the repository store LF line endings for everything except PowerShell (CRLF), so Windows and Linux CI see the same bytes.
- **pre-commit** runs before every `git commit`:
  - ruff lint and format;
  - **gitleaks** (secret scanner);
  - seven file-hygiene hooks (YAML/TOML syntax, end of file, trailing whitespace, large files, merge-conflict markers, private keys).
- **`.github/workflows/ci.yml`** runs on GitHub for every push and pull request to `main`. Job `lint-test` runs `uv sync --locked`, ruff and the unit tests. Job `secrets` runs gitleaks over the full git history.

Every hook and action is pinned to a commit SHA, and every container image to a digest. Two new tasks, `precommit` and `ci-local`, run the same checks on your laptop.

CI deliberately does **not** yet:
- start the Docker stack;
- run integration tests;
- touch Ollama or the GPU;
- call OpenRouter;
- run evals;
- use a self-hosted runner.

That is Phase 9 (D-002).

## 2. Why this

Phase 0's checklist ends with "CI skeleton". It's needed now, before Phase 1 writes real code, for three reasons:
1. **Secret leakage is in the threat model.** `system-design.md` section 8 lists *"Secret leakage | `.env` only, secret scanner in pre-commit | CI"*. `.env` holds the LiteLLM master key, the OpenRouter key and the Langfuse keys. `.gitignore` stops `.env` itself, but not a key pasted into a test or a notebook. The first commit is the cheapest moment to install the guard: once a secret is in git history, deleting the file doesn't remove it.
2. **Rules that only live in a doc drift.** CLAUDE.md says "ruff + pytest"; until now that relied on remembering to run `./scripts/tasks.ps1 lint`. A hook makes it automatic.
3. **Line endings.** Git for Windows defaults to `core.autocrlf=true` (we checked: it's set in `C:/Program Files/Git/etc/gitconfig`). Before this task, 16 working-tree files were CRLF and 31 were LF. Hooks like `trailing-whitespace` and CI on Linux would disagree with Windows about those files forever.

## 3. How it works under the hood

### Git hooks and pre-commit's isolated environments

A **git hook** is just an executable file in `.git/hooks/`. Git runs `.git/hooks/pre-commit` before creating a commit, and a non-zero exit aborts the commit. `uv run pre-commit install` wrote that file (*"pre-commit installed at .git\hooks\pre-commit"*). It is a small script that calls the pre-commit framework.

pre-commit then reads `.pre-commit-config.yaml` and, **for each hook repo, builds its own isolated environment** in a cache (`%USERPROFILE%\.cache\pre-commit`):
- a Python virtualenv for `ruff-pre-commit` and `pre-commit-hooks`;
- a **Go** environment for gitleaks (`language: golang`).

You saw this on first run: *"Installing environment for https://github.com/gitleaks/gitleaks ... This may take a few minutes"*. The hooks never touch our `.venv` and don't depend on what you have installed. We don't even have Go (`go: command not found`), and the golang hook still built: pre-commit downloads a Go toolchain into its cache. That's why the official `gitleaks` hook works on Windows without Docker or a separate install.

By default a hook only sees **staged** files (what will be committed). `--all-files` runs it on every tracked file. Fixer hooks (`end-of-file-fixer`, `ruff-check --fix`) edit files and then report "Failed": you review the change, `git add` it, and commit again.

```mermaid
flowchart LR
    A[git commit] --> B[.git/hooks/pre-commit]
    B --> C[pre-commit reads .pre-commit-config.yaml]
    C --> D1[ruff venv: check + format]
    C --> D2[Go env: gitleaks git --staged]
    C --> D3[hooks venv: yaml, toml, whitespace, keys...]
    D1 & D2 & D3 -->|all pass| E[commit created]
    D1 & D2 & D3 -->|any fail| F[commit aborted, files maybe fixed]
```

### What gitleaks matches and what it can't

Gitleaks has about 200 built-in **rules**. Each rule is a regular expression for one secret format, often with **keywords** that must appear first (a cheap pre-filter) and a minimum **entropy** (Shannon entropy: how random the string looks, so `password = "changeme"` isn't flagged).

Our planted fake token matched rule `github-pat` (the `ghp_` + 36 characters format) with `Entropy: 4.853056`. **Allowlists** (global or per rule, by path, regex or "stopword") silence known false positives. We needed none, so there is no `.gitleaks.toml`.

**What gitleaks can't catch:**
- secrets with no recognisable format and low entropy (a short plain password);
- secrets split across lines or encoded (base64 of a key);
- secrets in files that never get committed (it only scans what git sees);
- anything after `--no-verify` skips the hook. That is why CI scans again: the local hook is a convenience, the CI job is the backstop.

It also doesn't make a leaked key safe. If one ever lands in history, **rotate it**: rewriting history doesn't un-leak it.

### How GitHub Actions jobs, runners and permissions work

- A **workflow** (`.github/workflows/ci.yml`) is triggered by events (`push`, `pull_request`).
- Each **job** runs on a fresh **runner**, a throwaway VM (`ubuntu-latest`), and jobs run in parallel unless one `needs:` another. Ours are independent: `lint-test` and `secrets`.
- Each **step** is a shell command (`run:`) or an **action** (`uses:`), which is code downloaded from another GitHub repo and executed with the job's privileges.
- Every job gets an automatic `GITHUB_TOKEN`. `permissions: contents: read` at the top makes it read-only, so even a compromised step can't push code, edit releases or comment.
- `pull_request` (unlike `pull_request_target`) runs a fork's PR **without secrets and with a read-only token**. `pull_request_target` runs in the base repo's context with secrets and a write token; combined with checking out the PR's code, it is a well-known way to get pwned. We never use it.
- `concurrency` with `cancel-in-progress` stops the old run when you push again.
- `timeout-minutes` caps a hung job (the default is 6 hours).
- `persist-credentials: false` stops checkout from leaving the token in `.git/config` for later steps.

### Why SHA pinning beats tags

`uses: actions/checkout@v7` points at a **tag**, and tags are mutable: whoever controls that repo (or steals its token) can move `v7` to new code, and every workflow using it runs that code on its next run. That is exactly the **tj-actions/changed-files** incident (March 2025, CVE-2025-30066): the attacker retagged existing versions to a commit that dumped CI secrets into public build logs. Thousands of repos were affected without changing a line. A full 40-character **commit SHA** can't be moved, so pinning one means we run the code we reviewed:

```yaml
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
```

Container images are the same: a tag can be re-pushed, a `@sha256:` digest can't. Pre-commit hook `rev`s too, hence `pre-commit autoupdate --freeze`.

Our own **LiteLLM lesson** is the same idea for dependencies. We pin LiteLLM to `v1.113.2` instead of a floating tag because a moving "latest" can change behaviour, or worse, under us.

### Why `uv sync --locked` in CI

`uv sync` would quietly **re-resolve** if `pyproject.toml` and `uv.lock` disagree, so CI could test versions nobody reviewed. `--locked` fails instead: *"the lockfile needs to be updated"*. CI therefore tests exactly the committed lockfile, the same versions as your laptop.

## 4. How we did it

1. **Carry-over from P0.6.** `scripts/smoke.py` now records TTFT only for streamed calls:
   ```python
   def time_to_first_token(call: CallResult, trace: TraceReadback) -> float | None:
       """TTFT only means something for a streamed call. For a non-streamed one Langfuse reports
       TTFT equal to the total latency, which would be misleading, so record None."""
       return trace.time_to_first_token_s if call.streamed else None
   ```
   The results gain `"streamed": false` and `"time_to_first_token_s": null`. A new unit test covers both cases. The existing results files were not touched.
2. **`.gitattributes`.** `* text=auto eol=lf`, then `*.ps1 text eol=crlf` (plus `.psm1`, `.bat`, `.cmd`), and `binary` for images, PDFs, GGUF and Parquet. We then converted the 14 CRLF working files to LF. The three results files were left byte-for-byte as they were: git stores them as LF anyway.
3. **pre-commit.**
   - `uv add --dev pre-commit` installed pre-commit 4.7.0.
   - We wrote `.pre-commit-config.yaml` with tags first, then ran `uv run pre-commit autoupdate --freeze`, which turned each tag into a SHA with a comment.
   - `ruff-pre-commit` is at v0.17.7, the same as `uv run ruff --version`, so the hook and the task agree.
   - `exclude: ^evals/results/` stops fixer hooks from ever rewriting a measured record.
4. **A pinning gotcha.** `autoupdate` moved gitleaks *back* from v8.30.1 to v8.30.0 (`updating v8.30.1 -> v8.30.0 (frozen)`). `git ls-remote` showed why:
   ```
   2ca41cc1372d1e939a6a879f18cdc19fc1cac1ce	refs/tags/v8.30.0
   6eaad039603a4de39fddd1cf5f727391efe9974e	refs/tags/v8.30.0^{}
   83d9cd684c87d95d656c1458ef04895a7f1cbd8e	refs/tags/v8.30.1
   ```
   - v8.30.1 isn't reachable from the default branch, and `autoupdate` only considers tags it can see there (`git describe`).
   - We pinned v8.30.1's commit by hand. The comment says so.
   - The frozen `rev` for an *annotated* tag (`2ca41cc...`) is the tag object, not the commit. Both are immutable hashes.
5. **First full run.** `end-of-file-fixer` fixed two files, which shows what auto-fixes look like:
   ```
   fix end of files.........................................................Failed
   - files were modified by this hook

   Fixing CLAUDE.md
   Fixing .gitignore
   ```
   It removed an extra blank line at the end of each. We staged the fix and reran: all 10 hooks passed.
6. **CI workflow.**
   - `actions/checkout` v7.0.1 and `astral-sh/setup-uv` v10.4.2 are pinned by SHA, and setup-uv installs uv `0.13.5`, the same as local.
   - The gitleaks job runs the **official container** `ghcr.io/gitleaks/gitleaks:v8.30.1@sha256:c00b6bd0...`, not `gitleaks/gitleaks-action`, because that action requires a paid license key for organisation-owned repos. The container needs no key, no secrets and no action code.
   - It uses `fetch-depth: 0` so every commit is scanned.
7. **actionlint**, a pinned container (`rhysd/actionlint:1.7.12@sha256:b1934ee5...`), validated the workflow.
8. **Tasks.** `precommit` and `ci-local` were added to `scripts/tasks.ps1` and the `Makefile`. `ci-local` runs CI's steps in CI's order with the same gitleaks image pin.

## 5. Why we did it this way

| Choice | Alternatives | Why this one |
| --- | --- | --- |
| Local hooks + CI | Only CI in the cloud | CI finds a leaked key *after* the push: by then it's public. The hook stops it before the commit exists. CI stays as the backstop for `--no-verify` and other machines |
| pre-commit framework | husky (Node) | husky needs Node and npm in a Python project |
| pre-commit framework | A hand-written `.git/hooks` script | Not versioned (`.git/` isn't committed), no isolated tool versions, and every tool has to be installed by hand on Windows |
| SHA pins (comment shows the tag) | Pinning actions by tag (`@v7`) | Tags are mutable (tj-actions). The comment keeps it readable, and Dependabot or Renovate can bump both together later |
| gitleaks `golang` hook locally | `gitleaks-docker` hook | Works without Docker running and builds its own Go toolchain. The Docker variant would fail whenever Docker Desktop is stopped |
| gitleaks container in CI | gitleaks-action | No license key; pinned by digest. The binary + checksum route would also work, but needs more lines |
| `pull_request` trigger | `pull_request_target` | Forks get no secrets and a read-only token |
| actionlint in a container | Installing it | No new tool on the laptop, pinned by digest |
| CI on GitHub-hosted runners only | Self-hosted runner now | The stack, GPU and evals arrive in Phase 9. A self-hosted runner on a laptop that runs untrusted PR code is a risk to design carefully, not a Phase 0 skeleton |

## 6. Trade-offs

- **Gained:**
  - secrets are blocked before the commit and scanned again in CI;
  - lint and format are enforced automatically;
  - one line-ending convention;
  - a CI skeleton with least privilege and pinned supply chain, validated before its first run;
  - `ci-local` reproduces CI on the laptop.
- **Gave up / costs:**
  - **Commits are slower.** The first hook run builds environments (minutes); after that it's a few seconds.
  - **Pins go stale.** SHAs never get security fixes by themselves; someone must bump them (`pre-commit autoupdate --freeze`, and Dependabot for actions in Phase 9).
  - **Pinned versions are recorded in two places:**
    - the gitleaks image in `ci.yml`, `tasks.ps1` and the `Makefile`;
    - the ruff version in `uv.lock` and `.pre-commit-config.yaml`.

    They must be updated together. The comments say so.
  - **No real CI run yet.** actionlint proves the file is valid, but the workflow has never run on GitHub; the first push will tell.
  - **History scan has nothing to scan.** The repo has no commits, so CI-style gitleaks scanned `0 commits`. Today only the pre-commit hook (staged files) actually checks content.
- **Choose differently when:**
  - with many contributors, add a required-status-check branch rule so CI can't be bypassed;
  - if the gitleaks rules are too noisy, add a narrow `.gitleaks.toml` allowlist.

## 7. Impact

- **Phase 0's checklist is complete:** the stack, routing, tracing, monitoring, one-command start and smoke test (P0.1–P0.6), plus the CI skeleton and hooks (this task).
- **Secret scanning:** none → hook on every commit (proven to block a planted key) plus a CI history scan.
- **Checks on push:** none → 2 jobs (lint and unit tests, secrets), actionlint clean.
- **Line endings:** before, the working tree had 31 LF and 16 CRLF files. After: everything LF except `scripts/tasks.ps1` (CRLF) and the 3 untouched results files.
- **Unit tests:** 63 → 64 (the new TTFT test).
- **Next:** Phase 1 code is linted, formatted and secret-scanned from its first commit. Phase 9 extends this workflow with the self-hosted GPU runner and the eval gate.

## 8. Changes made

Created:
- `.pre-commit-config.yaml`
- `.github/workflows/ci.yml`
- `tutorial/07-phase0-ci-precommit.md`
- `evals/results/phase0-smoke-20261211T190742Z.json` (verification run)

Changed:
- `.gitattributes`: line-ending and binary rules
- `pyproject.toml` / `uv.lock`: `pre-commit>=4.7.0` dev dependency
- `scripts/smoke.py`: `streamed`, `time_to_first_token()`
- `tests/test_smoke.py`: TTFT assertions plus a new test
- `scripts/tasks.ps1`, `Makefile`: `precommit`, `ci-local`, `$GitleaksImage` / `GITLEAKS_IMAGE`
- `CLAUDE.md`, `.gitignore`: trailing blank line removed by `end-of-file-fixer`
- 13 working-tree files converted from CRLF to LF (content unchanged)
- `COMMANDS.md`, `tutorial/README.md`

Not committed (no file): `.git/hooks/pre-commit`, written by `pre-commit install`.

## 9. Try it yourself

```powershell
uv run pre-commit install
./scripts/tasks.ps1 precommit
```
Expect 10 lines ending in `Passed`. The first run takes a few minutes while the hook environments build.

```powershell
./scripts/tasks.ps1 ci-local
```
Expect `uv sync --locked` to check 28 packages, `All checks passed!`, `64 passed`, and then gitleaks `no leaks found`.

Prove the scanner blocks a fake key, without committing:

```powershell
$chars = [char[]]'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'
$fake = 'ghp_' + -join (1..36 | ForEach-Object { $chars | Get-Random })
Set-Content -Path leak-test.txt -Value "github_token = `"$fake`"" -Encoding ascii
git add leak-test.txt
uv run pre-commit run gitleaks
```
Expect `Failed`, `RuleID: github-pat`, `File: leak-test.txt`, and the secret shown only as `REDACTED`. Then clean up:

```powershell
git rm --cached -q leak-test.txt
Remove-Item leak-test.txt
git status --porcelain | Select-String leak-test
git check-ignore -v .env
```
Expect no `leak-test` line, and `.gitignore:2:.env	.env`.

Validate the workflow:

```powershell
docker run --rm -v "${PWD}:/repo" -w /repo rhysd/actionlint:1.7.12@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667 -no-color -verbose
```
Expect `Found total 0 errors`.

## 10. Common mistakes and debugging

- **A hook says "Failed" but `files were modified by this hook`.** It already fixed them. `git add` the changes and commit again.
- **`autoupdate --freeze` picks an older version than you asked for.** It only sees tags reachable from the default branch (gitleaks v8.30.1 isn't). Check with `git ls-remote <repo> "refs/tags/v8.30.*"` and pin the SHA by hand.
- **The SHA from `ls-remote` doesn't match the commit.** For an annotated tag, `refs/tags/vX` is the tag object and `refs/tags/vX^{}` is the commit. Actions should be pinned to the **commit**.
- **`ci-local` fails with `NativeCommandError` on `uv sync`.** You ran it with `2>&1`. In Windows PowerShell 5.1 that wraps stderr lines as errors, and `tasks.ps1` stops on errors. We hit this; run it without the redirect.
- **actionlint: `invalid boolean value "never" for -color`.** The flag is `-no-color`; `-color` takes no value. (We hit this too.)
- **gitleaks flags a test fixture.** Prefer an obviously fake, low-entropy value, or add a `.gitleaks.toml` allowlist for that one path and rule. Never allowlist `.env` or a whole folder.
- **"warning: LF will be replaced by CRLF" for `tasks.ps1`.** Expected: `.ps1` files are CRLF on checkout by design.
- **`uv sync --locked` fails in CI.** You changed `pyproject.toml` without `uv lock`. Run `uv lock`, then commit `uv.lock`.

## 11. Interview questions

1. **Why scan for secrets both in a pre-commit hook and in CI?** The hook stops the secret before it ever enters history, which is the only point where it's still private. CI catches what bypassed the hook (`--no-verify`, a machine without hooks). And if anything gets through, you rotate the key, because rewriting history doesn't un-leak it.
2. **Why pin GitHub Actions to commit SHAs?** Tags are mutable. In the tj-actions/changed-files compromise, attackers moved existing tags to malicious code, and every workflow using `@vN` ran it. A SHA is content-addressed, so you run exactly what you reviewed.
3. **What's the difference between `pull_request` and `pull_request_target`?** `pull_request` runs a fork's code with a read-only token and no secrets. `pull_request_target` runs with the base repo's secrets and a write token, so checking out PR code there hands secrets to an attacker.
4. **Why `uv sync --locked` in CI?** It fails if the lockfile is stale instead of silently resolving new versions, so CI tests exactly the dependencies that were committed.
5. **What can't gitleaks catch?** Low-entropy secrets with no known format, encoded or split secrets, and anything never committed or committed with the hook skipped. It's one layer: `.env`-only secrets and least-privilege keys are the others.

## 12. Further reading

- pre-commit documentation: https://pre-commit.com/
- Gitleaks (rules, allowlists, configuration): https://github.com/gitleaks/gitleaks
- GitHub: security hardening for GitHub Actions (SHA pinning, `GITHUB_TOKEN` permissions): https://docs.github.com/en/actions/security-for-github-actions/security-guides/security-hardening-for-github-actions
- CISA alert on the tj-actions/changed-files compromise (CVE-2025-30066): https://www.cisa.gov/news-events/alerts/2025/03/18/supply-chain-compromise-third-party-tj-actionschanged-files-cve-2025-30066-and-reviewdogaction
