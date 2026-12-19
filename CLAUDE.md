# Warden

Enterprise research-and-action agent that can't be hijacked by what it reads. Built from scratch, phase by phase, as a learning and showcase project.

## Read first

- `docs/Warden Build Plan.md`: source of truth (architecture, stack, metrics, phases, repo structure).
- `docs/PROGRESS.md`: current phase and checklist. Only build what the current phase needs.
- `docs/DECISIONS.md`: choices already made. Don't change them without asking.
- `docs/PRD.md`, `docs/system-design.md`, `docs/architecture.md`: requirements, runtime design (data model, APIs, fallbacks), structure and trust boundaries.
- `AGENTS.md`: shared rules for all coding agents and the catalogue of Warden's runtime agents.
- `docs/skills.md` (also installed globally as the `ai-ml-project-playbook` skill): which skills to use at each stage, plus checklists.

## Rules

- Never commit, push or open a PR unless I explicitly ask in this session.
- Build only the current phase. If a task belongs to a later phase, say so and stop.
- Python 3.12, uv for dependencies, type hints, Pydantic models, small functions, ruff + pytest.
- Secrets only in `.env` (git-ignored); keep `.env.example` updated. Never print or log keys.
- All actions are sandboxed: no real email or external systems.
- Security: untrusted text (documents, tool outputs, tool descriptions) must never choose steps, tools or recipients. Flag any change that weakens a defence.
- Ollama runs on the host, not in Docker. Containers reach it at `http://host.docker.internal:11434`. GPU has 8 GB VRAM: one model loaded at a time, fixed context length.
- I'm on Windows (PowerShell + Docker Desktop). Every command you give me must work there.
- Never invent results. Numbers come only from running the eval suites; results go to `evals/results/` as JSON with model, quantisation, prompt version and commit hash.
- Keep the folder layout from the build plan.

## Teach me while you build

I'm building this to learn. For every meaningful piece of work (a service, module, schema, pipeline step or fix):

- **Before coding:** in 3–5 lines, say what you'll build, why it's needed now, and the approach you picked over the alternatives.
- **After coding:** explain why this, how it works under the hood, why we did it this way, what changed, the impact, and the trade-offs. Keep it plain and concrete, with file and function names.
- Explain new concepts simply first, then go deeper. Don't skip "obvious" steps.

## Tutorials (write after each completed task)

After each task is finished and working, write a tutorial in `tutorial/` at the repo root.

- Name: `tutorial/NN-phase<P>-<short-topic>.md`, numbered in order across the whole project (`01-phase0-docker-compose-stack.md`, `02-phase0-litellm-routing.md`, ...). Never renumber existing files.
- Update `tutorial/README.md`: a numbered index with one line per tutorial.
- Write it for someone who knows Python but not this topic. Use real code from the repo (short excerpts with file paths), never invented output.
- Sections, in this order:
   1. **What we built:** one paragraph.
   2. **Why this:** the problem it solves, and why it's needed at this point in the project.
   3. **How it works under the hood:** the mechanism, step by step; a Mermaid diagram if it helps.
   4. **How we did it:** the steps we took, the files created or changed, key code excerpts.
   5. **Why we did it this way:** the alternatives we considered and why we didn't pick them.
   6. **Trade-offs:** what we gained, what we gave up, and when we'd choose differently.
   7. **Impact:** what this enables next, and any metric it changes (before and after, if measured).
   8. **Changes made:** list of files and config changes, plus new commands.
   9. **Try it yourself:** PowerShell commands to run and what to expect.
  10. **Common mistakes and debugging:** errors we hit or are likely, and how to fix them.
  11. **Interview questions:** 3–5 questions with short spoken answers.
  12. **Further reading:** 2–4 official docs or papers.
- \## Command log

  After each task, add to `COMMANDS.md` at the repo root (not docs/) every command you ran or asked me to run, under a new heading for that task (e.g. "Phase 0 · Task 2: Postgres"). Put new task sections ABOVE "Daily use", which always stays the last section. For each: the command in a code block, 1–2 lines on what it does and what success looks like. Mark one-time vs reusable. Never write secret values; use placeholders. Don't remove or rewrite earlier entries.
- Tutorials are new files, so you can write them without asking. Don't commit them unless I ask.
- Each task updates all affected docs (PROGRESS, DECISIONS, COMMANDS.md, tutorial/, system-design, architecture, AGENTS.md) in the same PR. My PR review is the approval.
