# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Repo Is

**coding-harness** is a spec-driven, AI-assisted feature development harness that gets installed into other projects. It is not a runnable application — there is no build for the harness itself. The primary operation is `install.sh`. The exceptions are the harness's own Python source (`.claude/agents/`, `tests/`): linting/formatting via `ruff check .` / `ruff format .` (config in `pyproject.toml`), and unit tests via `bash tests/run_tests.sh --skip-evals`. Both are enforced in CI (`.github/workflows/`).

**Install into a project:**
```bash
./install.sh /path/to/your-project
```

**Update an installed project** (after pulling the latest harness):
```bash
git pull
./install.sh /path/to/your-project
```

**Alternative: pin the harness inside the project repo via git subtree:**
```bash
git subtree add --prefix=.coding-harness <harness-repo-url> main
# To update:
git subtree pull --prefix=.coding-harness <harness-repo-url> main
.coding-harness/install.sh .
```

## Pipeline Overview

The harness enforces a strict spec-driven pipeline:

```
specify → spec review → plan → tasks → test → implement → docs → [validate] → human PR review + merge
```

Each stage produces a markdown artifact in `specs/NNN-feature/` within the target project. Humans review each stage's artifact, then manually run the next stage's command. No agent ever merges to `main`. The opt-in validate stage (`ch_6_validate_auto.py`) is the only one that touches GitHub: its orchestrator code — never the agent — pushes the feature branch without force, opens a draft PR with a description an agent writes from the spec, plan and docs diff, and posts a per-commit report comment after a browser agent records each spec scenario on the deployed preview. Its output is gitignored and never committed, since a commit would move HEAD off the deploy it validated. The one exception comes before it picks the commit: with `validation.fixtures_dir` set, the orchestrator commits the feature's fixtures (an agent drafts them when there are none and `fixtures_guide` is set), then validates that commit. With `validation.fix_rounds` set, a fix agent may also commit diagnosed, test-first fixes for FAIL verdicts while the PR is still a draft; the orchestrator then validates that new commit, re-running only what didn't pass.

See README.md for the full pipeline walkthrough, docker setup, and command reference.

## Code Style

No comments that merely restate what the code already says — rely on naming and structure to make intent obvious. A comment is justified only when it explains something the code can't: a non-obvious constraint, a workaround, or a tradeoff (the *why*, not the *what*). This applies to the harness's own Python source (`.claude/agents/`, `tests/`). `ruff`'s `ERA` rule catches commented-out code, but nothing here is enforced by lint — it's a review discipline for both human and Claude Code contributors working in this repo.

## Harness Architecture

### Ownership Model

`install.sh` distinguishes between two file classes:

**Always overwrites (harness-managed):**
- `.claude/agents/` — Python orchestrators for autonomous pipelines
- `.claude/skills/` — All `/speckit-*` slash commands
- `.claude/hooks/notify.py` — "Claude is waiting" bell/ntfy hook; its `HOOKS` block is merged into the project-owned `.claude/settings.json` on every run, replacing only its own entries
- `.claude/agents/agent_common/docker_guard.py` — blocks Bash commands that stop/remove containers selected by an unfiltered `docker ps`, `docker ... prune`, and unscoped `docker compose down` (the dev container holds the host's Docker socket). `install.sh` merges it into `.claude/settings.json` as a `PreToolUse` hook for interactive sessions; `driving_agent_options()` attaches it programmatically for pipeline subagents, which run with `setting_sources=[]` and so never see settings.json
- `.claude/agents/agent_common/pipeline_status.py` also provides the Claude Code status line; `install.sh` sets it as `statusLine` in `.claude/settings.json` only when the project has none of its own (writes to the gitignored `specs/*/pipeline-status.log`)
- `.specify/extensions/` — Git integration module
- `.specify/extensions.yml` — Hook registration read by every `speckit-*` skill; mirrors `.specify/extensions/git/extension.yml`'s `hooks:` block
- `.specify/scripts/` — Shared Bash utilities
- `.specify/templates/` — Markdown templates for specs/plans/tasks
- `.specify/workflows/` — Workflow registry

**Writes only if absent (project-customized by humans, never overwritten):**
- `.specify/memory/constitution.md` — Supreme governance law for that project
- `.specify/memory/architecture.md`, `architecture-principles.md`, `code-quality-principles.md`, `test-principles.md`, `product-context.md`
- `.specify/memory/constitution-decision-log.md`, `constitution_update_checklist.md`, `architecture-decision-log.md` — amendment/decision records, kept out of the constitution and `architecture.md` so they don't grow every pipeline prompt
- `docker-compose.yml`, `.devcontainer/Dockerfile`, `.devcontainer/devcontainer.json`
- `CLAUDE.md`

### Key Directories

**`.claude/agents/`** — Python orchestrators that run autonomous multi-stage pipelines. Each stage has a `ch-N-stage-auto.py` (end-to-end with critic loop) and a `ch_N_stage_critic.py` (builds critic prompts), numbered by pipeline order (`0`=spec review, run by `/ch-specify` and as the pipeline's first stage, `1`=plan, `2`=tasks, `3`=test, `4`=implement, `5`=docs). `ch_6_validate_auto.py` has no critic module: its report is checked deterministically by `agent_common/validation_report.py`. These are invoked manually via slash commands, or chained automatically by the fully-automatic pipeline. The `agent_common/` package provides shared utilities, split by concern (`console`, `git`, `files`, `resume_state`, `ollama`, `critic_loop`).

**`.claude/skills/`** — User-facing slash commands. Each is a directory with a `SKILL.md` prompt. Skills write artifacts to disk or invoke agent pipelines directly.

**`.specify/memory/`** — Project-specific knowledge that persists across all features in a target project. Constitution is supreme law; architecture/principles documents are long-term north stars. These files are written once by humans and never auto-regenerated.

**`.specify/templates/`** — Markdown templates copied to `specs/NNN-feature/` when a feature is created. Agents fill them in; humans review.

**`.specify/extensions/git/`** — Optional module for sequential/timestamp branch numbering and auto-commit hooks. Config: `.specify/extensions/git/git-config.yml` — every `after_<stage>` event a `ch-*-auto` script commits on (`after_plan`, `after_tasks`, `after_test`, `after_implement`, `after_docs`) needs an `enabled: true` entry there, or that stage's final commit is skipped. Hooks only fire because `.specify/extensions.yml` registers them.

**`.devcontainer/`** — Docker-based dev environment with Node 22, Python 3, Docker-in-Docker, and GitHub CLI. `Dockerfile` here is the source for the published `ghcr.io/mgrebler/coding-harness-base` image (built by `.github/workflows/publish-base-image.yml` on every change) and is also what the repo's own root `docker-compose.yml` builds, so `claude` can be run in a container while developing the harness itself. It intentionally omits project-specific runtime deps (e.g. a project's own Playwright test browsers) — those belong in each installed project's own `.devcontainer/Dockerfile`. The one exception is Chromium's OS libraries, installed for the harness's own validate stage (they need root, so they can't be added at runtime); the matching browser build is downloaded at runtime by `ch_6_validate_auto.py`'s `ensure_browser`, keyed to the pinned `@playwright/mcp` version, so keep the Dockerfile's `playwright@` version in step with that pin. The project Dockerfile is a thin `FROM ghcr.io/.../coding-harness-base:latest` template (see `examples/.devcontainer/Dockerfile`).

**`examples/`** — Templates for project-specific files that `install.sh` copies on first install (constitution annotated with `[PROJECT: ...]` placeholders, docker-compose with `<project-name>` placeholder, `.devcontainer/Dockerfile` that extends the published base image, etc.).

### Artifact Paths in Installed Projects

| Artifact | Path |
|---|---|
| Feature specs/plans/tasks | `specs/NNN-feature/{spec,plan,tasks}.md` |
| Critic results | `specs/NNN-feature/*-result-N.json` |
| Constitution | `.specify/memory/constitution.md` |
| Token usage (gitignored; reported by `.claude/agents/usage_report.py`) | `specs/NNN-feature/usage.jsonl`, `usage-claude.jsonl` |

### TDD Enforcement

Tasks are split into `[TEST]` and `[IMPL]` pairs. The test phase writes only failing tests; the implement phase makes them pass. These are kept strictly separate — no implementation code during `[TEST]` tasks. This applies only when the test stage is enabled for the project (`.specify/pipeline.json` → `stages.test`, default enabled); see README.md § Pipeline Configuration → stage toggles.

### Pipeline Configuration

Critic passes, and independently the plan/tasks/test/implement/docs generation stages themselves, can each run against Claude (the zero-config default), a local [Ollama](https://ollama.com) instance, or a hosted OpenAI-compatible API, configured via `.specify/pipeline.json` in the target project root. Every entry (the top-level `default` and each phase's override under `critics`/`generation`) is either the literal string `"default"` (inherit `default` wholesale) or a self-contained `{"provider": "ollama"|"openai-compatible"|"claude", "model": ..., ...}` object — entries never merge field-by-field with `default`, only `ollama_url`/`base_url`/`api_key_env` fall back to a shared top-level value. `provider: "claude"` is an explicit, first-class choice (not just "no local backend configured"), letting a project or a single phase pin a specific Claude model regardless of the invoking session's own default. Critics are pure prompt-in/JSON-out (`agent_common/ollama.py`/`agent_common/openai_compatible.py`); generation needs real Read/Write/Edit/Bash/Glob/Grep tool access to author files and run commands, so it's driven by a separate from-scratch tool-calling loop (`agent_common/local_agent_loop.py` + `agent_common/local_tools.py`) rather than the critic transport, configured via a sibling top-level `generation` object (not nested under `critics`). See README.md § Pipeline Configuration for the full config schema and critic/generation key naming. Tuning notes for the Ollama-specific fields (not covered in README):

`num_ctx` caps the Ollama KV-cache context window. Without it, Ollama uses the model's default (often 32k–128k), which can overflow VRAM and spill to system RAM, making inference very slow. `16384` is a good default for an 8 GB GPU: critic prompts fit comfortably and the KV cache stays in VRAM. Tune down if your GPU is smaller, or up if your prompts are very large.

`max_ctx` is the alternative to a fixed `num_ctx`: instead of a size you guess up front, it's a VRAM ceiling, and the harness computes `num_ctx` per call from the actual prompt (via `agent_common/ollama.py`'s `estimate_num_ctx`/`_estimate_prompt_tokens`) — exact, using Ollama's own tokenizer over its (currently experimental, not-yet-shipped) `/api/tokenize` endpoint when available, otherwise a character-based estimate. The estimate is deliberately biased to overestimate: Ollama silently truncates a prompt that exceeds the loaded context (no error), so a bit of wasted VRAM is far cheaper than a critic silently reviewing truncated input. Prefer `max_ctx` for critics whose prompt size varies across a feature's lifetime (this is what prompted the feature — the `tasks` critic needed `num_ctx` raised by hand as `tasks.md` grew); keep explicit `num_ctx` for cases that need a fixed, reproducible footprint, like the eval fixtures in `tests/evals/common.py`. An explicit `num_ctx` always overrides `max_ctx` if both are set.

`keep_alive: -1` pins the model in VRAM indefinitely, eliminating cold-load latency between critic iterations and pipeline stages. Omit it to use Ollama's default (5 min).

`num_gpu` defaults to forcing all model layers onto the GPU, overriding Ollama's own conservative auto-split (testing showed Ollama can leave usable VRAM headroom unused — e.g. choosing 34/37 layers when its own memory-fit calculation showed 35 would still fit). No config is needed to get this: it's the default. If the forced value doesn't fit on a smaller GPU, the harness automatically falls back to Ollama's normal auto-split. Set `num_gpu` explicitly in `pipeline.json` only to override this default (e.g. to force a specific layer count).

`temperature` controls generation randomness (default `0.1`). Set to `0.0` for fully deterministic (greedy) decoding — recommended for eval runs and CI to eliminate non-deterministic hallucinations in reasoning models like deepseek-r1.

`provider: "openai-compatible"` routes a critic through `agent_common/openai_compatible.py` instead of `agent_common/ollama.py`'s native `/api/chat` transport — the same stdlib-`urllib`-only, no-new-dependency constraint applies. It targets any `/v1/chat/completions`-compatible hosted endpoint (validated against NVIDIA's hosted inference API). `response_format: {"type": "json_object"}` is sent by default, mirroring Ollama's `format: "json"`, so the "raw JSON out, no fences" contract `run_local_critic_cli` depends on holds for either provider. An entry can set `"json_mode": false` to omit it (either provider) for models whose JSON mode is broken — `poolside/laguna-xs-2.1` on NVIDIA answers a bare `{}` under it but valid JSON from the prompt alone; `strip_fences` covers the fenced output a model may then produce. Provider errors sent as an `{"error": ...}` chunk inside an HTTP 200 SSE stream (NVIDIA's `ResourceExhausted` overload) raise `StreamError` and get the same backoff/retry as a 429/5xx status instead of parsing as an empty response. Each entry sets its own `provider` (and `base_url`/`api_key_env`, which can also fall back to a shared top-level value) independently, so different critics/generation stages can use different providers in the same file. `num_ctx`/`max_ctx`/`keep_alive`/`num_gpu` are Ollama/local-inference concepts with no equivalent for a hosted API or for `provider: "claude"`, and are simply unread by either.

### Critic Loop Pattern

Each `ch-N-stage-auto.py` agent runs an iteration loop: generate → critic review → fix → repeat until the critic passes or a max iteration count is reached. Critic prompts are built by companion `ch_N_stage_critic.py` modules. The constitution and quality principles documents from `.specify/memory/` are injected into every critic prompt.
