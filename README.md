# coding-harness

coding-harness builds on [GitHub's SpecKit](https://github.com/github/spec-kit) spec-driven flow — specify → plan → tasks → implement — and adds autonomous agents that drive each stage, plus a strict test-first split between writing tests and writing implementation code, and a final stage that keeps a persistent user/maintainer documentation set current: `specify (+ spec review) → ch-1-plan-auto → ch-2-tasks-auto → ch-3-test-auto → ch-4-implement-auto → ch-5-docs-auto`, optionally followed by `ch-6-validate-auto`, which validates the feature on a deployed preview and records evidence for the PR reviewer.

**Why this matters:** agentic development is fast, but code that "looks right" can quietly drift from your architecture, skip tests, or break conventions. coding-harness keeps agents fast *and* maintainable by gating every stage behind critic agents grounded in documents your team owns — `constitution.md`, `architecture.md`, `test-principles.md`, and more. A plan must pass an architecture review before tasks are generated; tests and implementation must pass a quality review before they're considered done. Humans remain the only ones who can merge to `main`.

---

## Setup

Clone the harness once and keep it somewhere on your machine:

```bash
git clone <harness-repo-url> coding-harness
```

### Installing into a New Project

```bash
coding-harness/install.sh /path/to/your-project/
```

Then customise the project-initialised files:

```bash
cd /path/to/your-project

# Fill in the project-specific placeholders
#   .specify/memory/constitution.md   — fill in [PROJECT: ...] sections
#   .specify/memory/architecture.md   — describe your system architecture
#   .specify/memory/product-context.md — describe your product and users
#   docker-compose.yml                — replace <project-name>

# .devcontainer/Dockerfile extends the published coding-harness base image
# (ghcr.io/mgrebler/coding-harness-base:latest). Add Playwright or other
# project-specific dependencies in the PROJECT-SPECIFIC blocks in that file.
# Pin the FROM tag to a specific commit SHA instead of :latest if you want
# reproducible builds.
```

### Updating an Existing Project

Pull the harness, then re-run the install script against the project. Harness-managed files are overwritten; project-initialised files are never touched.

```bash
cd /path/to/coding-harness && git pull
./install.sh /path/to/your-project
```

### Migrating to Git Subtree (Optional)

If you want the harness pinned inside the project repo so updates are tracked in git:

```bash
git subtree add --prefix=.coding-harness <harness-repo-url> main
```

To update:

```bash
git subtree pull --prefix=.coding-harness <harness-repo-url> main
.coding-harness/install.sh .
```

`install.sh` needs no changes — it infers its source from its own location, so this works whether it's a standalone clone or a subtree.

---

## Workflow Overview

Every feature follows the same pipeline:

```
specify → spec review → plan → tasks → test → implement → docs → [validate] → PR
```

Two modes are supported:

| Mode | When to use |
|------|-------------|
| **Human-in-the-loop** | Review each stage's artifact, then manually run the next stage yourself |
| **Fully automatic** | Let Claude run the entire plan → tasks → test → implement pipeline after you've reviewed the spec |

Before running any SpecKit command, start a Claude Code session inside Docker:

```bash
docker compose run --rm dev
# Inside the container:
claude
```

This same command also works at the root of this repo (coding-harness itself has its own `docker-compose.yml`), for developing the harness's own agents and skills.

---

## Human-in-the-Loop Workflow

You are the gatekeeper at each stage: review the artifact, then run the next command yourself when you're ready.

### Step 1 — Specify

```
/ch-specify <feature description>     # or /speckit-specify for the same flow without docs/ grounding
```

- Creates a numbered feature branch (`NNN-feature-name`)
- Writes `specs/NNN-feature/spec.md` from your description
- Asks for clarification (max 3 questions) if needed
- Runs an independent spec review (`ch_0_spec_auto.py`): a critic checks the spec for contradictions, conflicts with `docs/`, requirements open to two readings (including unstated empty states), and scenarios or success criteria that can't be checked before merge; a revision agent fixes what it can. Where a fix needs a product decision, you get the question instead (max 3). A success criterion only measurable after launch ends with `(post-launch)`, which deployed validation skips. Re-run it with `/ch-0-spec-auto --again` after editing a spec by hand
- If `docs/` exists (see "Adopting the Docs Stage into an Existing Project" below), reads it first to tell new capability apart from a change to behaviour already documented there, so the spec frames it accordingly

Already tracked as a GitHub issue? Use `/ch-specify-from-issue <issue-number-or-url>` instead — it fetches the issue's title and body via the `gh` CLI, delegates through `/ch-specify` (so it gets the same `docs/` grounding), and produces an identical `spec.md` with a source line back to the issue.

**Review** `specs/NNN-feature/spec.md`. Edit it directly or give Claude feedback. Then:

```
/ch-1-plan-auto     # or /speckit-plan for a single generation without the critic loop
```

### Step 2 — Review the plan

Review `specs/NNN-feature/plan.md`. Then:

```
/ch-2-tasks-auto     # or /speckit-tasks
```

### Step 3 — Review the tasks

Review the dependency-ordered list of `[TEST]` / `[IMPL]` task pairs in `specs/NNN-feature/tasks.md`. Then:

```
/ch-3-test-auto     # or /ch-3-test
```

### Step 4 — Review the tests

Review the failing test files. `/ch-3-test-auto` has already run the project's test commands
(constitution CI Requirements) and confirmed each `[TEST]` task's committed test files fail;
nothing about that run is committed. Then:

```
/ch-4-implement-auto     # or /speckit-implement
```

`ch-4-implement-auto` stops and waits for you (exit 4), rather than spending fix attempts or
critic iterations, when:

- **An existing test needs changing and the automatic update fell short.** When the feature
  changes behaviour an existing test asserts and the test phase didn't update it, the
  implementation agent lists the test in `specs/NNN-feature/test-updates-needed.md` (any test
  case it edited anyway is detected from git). The stage then makes the updates itself: it adds
  a `[TEST]` task per affected file under "Test updates found during implementation", undoes
  the implementation's own edits to those files, and has the test agent redo each update as a
  test-phase commit (subject `test: ...`). Its red state is checked against the code from
  before the implementation, which `.claude/agents/run_against_start.py <start-commit> --
  <command>` puts in place while the command runs; a setup-only fix with no assertion changed
  says so in its commit message instead. A review then checks no assertion was weakened beyond what the
  spec requires. It stops for you only if a check fails, or after two such passes in a stage;
  then finish the update by hand the same way, delete that file, and re-run.
- **CI failed on its environment, not the code**, for example a database refusing connections
  or a full disk. Fix the environment and re-run.
- **CI passed but skipped whole test files**, which usually means a suite gated on a missing
  service or variable such as `DATABASE_URL` never ran. Provide it and re-run. If a skip is
  intended, list the files as globs in `.specify/pipeline.json`:
  `"ci": {"allow_skipped": ["packages/*/tests/evals/**"]}`. Detected from Vitest's output.

### Step 5 — Review the implementation

Review the code changes and verify CI passes locally. Then:

```
/ch-5-docs-auto
```

### Step 6 — Review the documentation

`docs/` has two readers. Everything outside `docs/maintainer/` is written for the product's end
user, as `.specify/memory/product-context.md` describes them, and the stage treats it as publishable
on the public internet: no infrastructure, vendor services, env vars, AI model names, costs, alarms
or staff workflows, and no links into or mentions of `maintainer/`. Anything the end user never sees
or acts on goes in `maintainer/`, which is never published. A docs site can therefore publish
`docs/` minus `maintainer/` as it stands.

Review the changes under `docs/`. Then open a PR — or, if the project has deployed validation
enabled (see § Deployed Validation), run:

```
/ch-6-validate-auto
```

which pushes the branch, opens a draft PR, and posts a validation report to it once the preview
is deployed. Review the recordings, then mark the PR ready for review. **The merge is always a
human action.**

---

## Adopting the Docs Stage into an Existing Project

`/ch-5-docs-auto` merges each *new* feature's shipped behaviour into `docs/` — it assumes `docs/`
already reflects everything built before that feature. A project installing the harness
mid-project (with existing code and no `docs/` yet) needs a one-time bootstrap first:

```
/ch-docs-bootstrap
```

This surveys the current codebase as a whole (not a feature delta — there's no `spec.md`/
`plan.md`/`tasks.md` to read yet) and writes the initial Diátaxis-structured `docs/` tree. Run it
once per project; review its output, then `/ch-5-docs-auto` takes over incrementally from the next
feature onward.

---

## Fully Automatic Mode

After specifying the feature, run the entire plan → tasks → test → implement → docs (→ validate, when enabled) pipeline unattended:

```
/ch-specify <feature description>
# or: /ch-specify-from-issue <issue-number-or-url>
```

Review and edit `specs/NNN-feature/spec.md` if needed, then:

```
/ch-plan-to-implement-auto
```

This chains the stages — spec review (only when the spec hasn't passed one and has no `plan.md` yet), plan, tasks, test, implement, docs, and validate when enabled — with built-in critic loops at each authoring stage.

The pipeline stops for you in three situations:

- **Pending governance amendments.** The plan sorts the governance changes it proposes into two sections. Agents may never edit `.specify/memory/`.
  - `## Pending Human Approvals`: constitution amendments that add or replace technology, change what a security, privacy, tenancy, residency or cost rule allows, or make a large architectural change. While this lists anything, the pipeline stops before tasks (exit code 4). Apply or reject each amendment yourself, replace the list with `None.`, and re-run. The plan critic fails a plan whose Stack Constraint Check needs an amendment that isn't listed here.
  - `## Amendments to Apply`: architecture.md and decision-log updates, and constitution wording that only records what the spec already requires. These don't stop the pipeline. Later stages and their critics read them as in force, and they're listed at the end for you to apply.
- **Escalation.** A stage that runs out of critic iterations writes `specs/NNN-feature/<stage>-escalation.md`. Reply by creating the `-review.md` file it names. Write guidance in it and the fix agent runs next with your review as an authoritative instruction. If you already made the fix yourself, include the line `Resolution: fixed-by-human` and the fix agent is skipped. Each review is used once: it is renamed to `*-consumed-to-<N>.md`.
- **`[MANUAL]` tasks.** These are left unchecked for you. They cover anything that needs a human or an out-of-repo action, such as approvals, live deploys or manual verification.

Everything else that's cheap to change later, the pipeline decides for itself rather than asking: a setting or environment variable's value, a threshold, limit or timeout, copy, a name, a default. `/ch-specify` and every authoring stage record each such choice as a bullet in `specs/NNN-feature/assumptions.md`, and critics treat a disagreement with one as a non-blocking concern, not a reason to fail. They still ask, or leave open, anything that would mean redoing work: technology, the data model, security, privacy, tenancy, money, irreversible actions, production. At the end, the assumptions and the plan's amendments to apply are listed under "Decisions to confirm", in the pipeline's final message and in the PR description ch-6 writes. Change any assumption in place, and apply the amendments to `.specify/memory/`. A Claude Code session fixing things up after a stop gets the same rule: the `ch-*-auto` skills, every WAITING stop's output, and every escalation file say it.

---

## Quick Reference

`/ch-specify` starts every feature (or `/ch-specify-from-issue <issue-number-or-url>` to source it from an existing GitHub issue instead of typing the description — it delegates through `/ch-specify` too). After that, the `/ch-*` commands below are what you actually run — each wraps a SpecKit generation step in an iterative critic loop:

| Command | Generation step | Critic gate(s) |
|---------|-----------------|-----------------|
| `/ch-specify` | `/speckit-specify` | spec critic (via `ch_0_spec_auto.py`; replaces speckit's self-checklist); adds `docs/` grounding |
| `/ch-0-spec-auto` | (none — reviews an existing spec.md) | spec critic |
| `/ch-1-plan-auto` | `/speckit-plan` | plan critic (now also checks `docs/` consistency) → plan-architecture-review |
| `/ch-2-tasks-auto` | `/speckit-tasks` | tasks critic |
| `/ch-3-test-auto` | `/ch-3-test` | red-state check (runs the tests; each task's must fail) → test critic → test-quality-review |
| `/ch-4-implement-auto` | `/speckit-implement` | implement critic → implement-quality-review |
| `/ch-5-docs-auto` | (none — docs has no plain-generation counterpart) | docs critic |
| `/ch-6-validate-auto` | (none — opt-in; drives a recorded browser on the deployed preview) | deterministic report check; FAIL/BLOCKED escalates, manual checks are listed |
| `/ch-plan-to-implement-auto` | all of the above | all of the above, chained |

The plain `/speckit-specify`, `/speckit-plan`, `/speckit-tasks`, `/speckit-implement`, and `/ch-3-test` commands generate a single artifact with **no critic loop** — use them only if you want to hand-edit before any automated critique runs, not as the default path. `/speckit-specify` also skips the `docs/`-grounding step `/ch-specify` adds.

---

## Pipeline Configuration (`.specify/pipeline.json`, Optional)

Every pipeline stage — each critic and each generation step — can independently run
against Claude (the default, zero-config), a local [Ollama](https://ollama.com) instance,
or a hosted OpenAI-compatible API (NVIDIA's hosted inference, OpenAI, Groq, Together.ai,
etc). Edit `.specify/pipeline.json` in your project root:

```json
{
  "ollama_url": "http://host.docker.internal:11434",
  "default": { "provider": "claude" },
  "critics": {
    "spec":                     "default",

    "plan":                     { "provider": "ollama", "model": "qwen3:30b-a3b" },
    "plan-architecture-review": { "provider": "ollama", "model": "qwen3:30b-a3b" },

    "tasks":                    "default",

    "test":                     "default",
    "test-quality-review":      "default",

    "implement":                "default",
    "implement-quality-review": { "provider": "ollama", "model": "qwen3-coder:30b-a3b" },

    "docs":                     "default"
  }
}
```

Each phase's value is either the literal string `"default"` (inherit the top-level
`default` entry wholesale) or a full `{"provider": ..., "model": ..., ...}` object used
as-is — entries never merge field-by-field with `default`, so a phase you do configure
gets exactly what you wrote, nothing implicitly inherited. `"provider"` is one of
`"ollama"`, `"openai-compatible"`, or `"claude"`; omitting it on an entry defaults to
`"claude"`, and omitting `"model"` on a `"claude"` entry means "inherit whatever model
the invoking Claude Code session already runs under" — so an absent config file, or a
`default` you never customize, is a zero-behavior-change no-op.

Each phase's secondary review key is named after the primary key it follows, so the
pairing is explicit from the name alone: `plan` → `plan-architecture-review`, `test` →
`test-quality-review`, `implement` → `implement-quality-review`. `spec`, `tasks` and `docs`
have no secondary gate.

### Picking a specific Claude model

`"provider": "claude"` is an explicit, first-class choice, not just "no local backend
configured" — set `"model"` to a model alias (`"sonnet"`, `"opus"`, `"haiku"`,
`"inherit"`) or a full model ID (e.g. `"claude-opus-5-5"`) to pin a phase to a specific
Claude model regardless of which model the invoking session itself runs under:

```json
{
  "default": { "provider": "claude", "model": "sonnet" },
  "critics": {
    "implement-quality-review": { "provider": "claude", "model": "opus" }
  }
}
```

Here every phase runs on Sonnet by default, except code quality review, which always
runs on Opus. `ollama`/`openai-compatible` entries ignore `"model"` as a Claude
selector — it names the local/hosted model instead, per the usual fields below.

### Pipeline stage toggles

The spec review, test and docs stages can each be turned off entirely for a project, via a
top-level `stages` object:

```json
{
  "stages": {
    "spec": { "enabled": true },
    "test": { "enabled": true },
    "docs": { "enabled": true }
  }
}
```

All three default to `true` when the config file is absent, has no `stages` key, or omits
a specific stage — so this is purely opt-out. `plan`, `tasks`, and `implement` are not
toggleable.

Disabling `test` has one real consequence beyond skipping `/ch-3-test-auto`: the tasks
agent stops pairing `[IMPL]` tasks with `[TEST]` tasks (plain `[IMPL]`-only tasks
instead), and `/ch-4-implement-auto`'s test-gate preflight check (constitution §19) is
skipped — implementation proceeds directly from tasks.md without a prior red-state
check. Set the toggle *before* generating `tasks.md` for a given feature; flipping it
mid-feature, after `[TEST]` tasks already exist, leaves them permanently unchecked.

Disabling `spec` makes `ch_0_spec_auto.py` a no-op, so `/ch-specify` and the pipeline skip
the spec review.

Disabling `docs` simply skips `/ch-5-docs-auto` (and the documentation gate, §20) —
no ripple into any other stage.

`validate` is the exception to opt-out: it defaults to **disabled**, because it needs the
project-supplied `validation` block described in § Deployed Validation. Set
`"validate": { "enabled": true }` once that block is in place.

Two ways to control the Ollama context window (`num_ctx`), settable at the
top level or per-critic like any other field above:

- **`num_ctx`** — an exact, fixed size. Use this when you want reproducible,
  deterministic behavior (e.g. the eval suite pins one so critic output is
  comparable run-to-run).
- **`max_ctx`** — a VRAM *ceiling* instead of a fixed size. When set (and `num_ctx`
  is *not* set), the harness measures each prompt's actual size — exactly, via
  Ollama's own tokenizer, when available; otherwise a conservative estimate — and
  computes a right-sized `num_ctx` per call, clamped to `max_ctx`. This is the
  better default for critics whose prompt size varies a lot over a feature's
  lifetime (e.g. `tasks`, where `tasks.md` grows across iterations) — it removes
  the need to manually notice a critic is running out of context and bump
  `num_ctx` by hand.

If both are set, `num_ctx` wins. If a prompt genuinely needs more context than
`max_ctx` allows, the harness logs a warning and clamps to `max_ctx` rather than
failing — watch for that warning, since it means results may be degraded
(truncated) rather than wrong outright.

### Constitution sections per stage

Every authoring agent (generation, revision, fix) gets the constitution in its prompt,
and a large one is re-read on every turn. A top-level `constitution_sections` object
narrows it per stage to the `##` sections whose heading contains one of the listed
strings, matched case-insensitively by text, not number:

```json
{
  "constitution_sections": {
    "implement": ["Stack Constraints", "API Contract", "Test-Driven Development",
                  "CI Requirements", "Agent Role Boundaries"],
    "test": ["Stack Constraints", "Test-Driven Development", "CI Requirements"]
  }
}
```

The preamble before the first `##` heading is always kept, and the prompt names the
sections left out so the agent can read one when its work touches it. A stage without
an entry gets the whole constitution. Critics always get the whole document, since they
judge compliance with all of it. The keys are `plan`, `tasks`, `test`, `implement` and
`docs`.

### Multiple critics per phase (multi-LLM review)

Any `critics[phase]` entry can be a **list** of critic configs instead of a
single object, so a phase can be reviewed by several independent models at
once:

```json
{
  "ollama_url": "http://host.docker.internal:11434",
  "critics": {
    "plan": [
      { "id": "qwen",     "provider": "ollama", "model": "qwen3:30b-a3b" },
      {
        "id": "nvidia-llama",
        "provider": "openai-compatible",
        "model": "meta/llama-3.1-70b-instruct",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "api_key_env": "NVIDIA_API_KEY"
      }
    ],
    "plan-architecture-review": { "provider": "ollama", "model": "qwen3:30b-a3b" }
  },
  "critic_execution": { "plan": "parallel" }
}
```

Each list entry supports every field a single-critic config does (`provider`,
`model`, `base_url`/`api_key_env`, `num_ctx`, `max_ctx`, `keep_alive`,
`num_gpu`, `num_predict`, `temperature`, `json_mode`), resolved exactly like a single
non-list entry (used as-is, no merge with `default`), and requires a unique
`id` string (a missing or duplicate `id` fails fast at config-load time
rather than mid-run). A list with only one entry behaves identically to the
single-object form — nothing special to configure. `"provider": "claude"` on
a list entry is never meaningful (there's nothing for a local-critic
subprocess fan-out to run) and is silently excluded from the fan-out rather
than erroring.

A single critic's verdict is used as-is. If every critic configured for a
gate fails (unreachable, timed out, or still returning unusable output after
one retry), the gate falls back to the Claude critic and logs that loudly; it
no longer aborts the stage.

When more than one critic resolves for a phase, each independently reviews
the same artifact against the same objective (an identical prompt — only the
model differs), writing its raw, unverified findings to
`specs/$FEATURE/{result-file-prefix}-raw/{id}-{iteration}.json`. Two outcomes:

- **Every critic reports a clean PASS** — the harness synthesizes the
  canonical PASS result directly. Nothing to adjudicate, no extra LLM call.
- **Any critic reports something** — the harness runs a **reconciliation
  pass**: a Claude subagent (never a local LLM — the harness's own judgment
  is always final) reads every critic's raw findings alongside the artifact
  and independently re-verifies each one. It rejects anything it can't
  personally confirm, merges duplicates, and resolves disagreements itself —
  a finding is never trusted just because one critic reported it, and never
  discarded just because critics disagree about it. The reconciled result is
  written to the normal canonical result file
  (`specs/$FEATURE/{result-file-prefix}-{iteration}.json`), so everything
  downstream (the fix/revision loop, resume behavior, escalation docs) works
  exactly as it does for a single critic.

`critic_execution` (top-level, keyed by phase name) controls whether a
phase's critics run one after another (`"sequential"`, the default when the
key is omitted) or concurrently (`"parallel"`). Sequential is the safer
default when critics share one local Ollama GPU host — different models
mid-fanout can thrash VRAM and `keep_alive` pinning against each other.
`"parallel"` is worth setting for a phase whose critics target independent
endpoints, e.g. one local Ollama model plus one hosted `openai-compatible`
API, where there's no shared GPU to contend over.

Multi-critic support applies to the automated `ch-N-*-auto` pipeline, where
`.specify/pipeline.json` is consulted. The human-triggered `/ch-N-*-review`
skills are a separate, single-shot Claude-only review path unrelated to this
config and are unaffected either way.

### Using a hosted OpenAI-compatible API instead of Ollama

Set `"provider": "openai-compatible"` and supply `base_url` and `api_key_env`
alongside `model`:

```json
{
  "base_url": "https://integrate.api.nvidia.com/v1",
  "api_key_env": "NVIDIA_API_KEY",
  "default": { "provider": "openai-compatible", "model": "moonshotai/kimi-k2.6" },
  "critics": {}
}
```

`api_key_env` names an environment variable holding the API key — **the key
itself must never be written into this file**, since `.specify/pipeline.json`
is typically committed alongside the rest of the project's specs. Set the
named variable in your shell/CI environment before running critics, or drop
it in a `.env` file (`KEY=value` per line) in your project root — it's loaded
automatically before each request and never overrides a variable already set
in the environment. `.env` is optional: if it doesn't exist, this is a no-op
and the shell/CI environment is used as-is. `.env` should never be committed
(it's gitignored by default) — only `.env.sample` with placeholder values.

`base_url`/`api_key_env` can be shared at the top level (as above) or set
per-entry to mix backends — e.g. Ollama for most critics, a hosted model for
one — but `provider` and `model` themselves are never inherited from a bare
top-level field; they always come from the entry itself (or `"default"`,
inheriting the `default` block wholesale). `num_ctx`/`max_ctx`/`keep_alive`/
`num_gpu` are Ollama-specific and are ignored when `provider` is
`openai-compatible`.

Every pipeline run first checks each configured hosted or local model. It
fails fast if a key's `api_key_env` variable isn't set, or if the provider no
longer lists the model (for example, an end-of-life model). This check runs
before any generation.

`max_prompt_tokens` (any provider; per entry or top level) caps a critic's
prompt. The default is `num_ctx`/`max_ctx` if set, otherwise 100000. When a
test-stage critic's prompt would exceed the cap, the harness drops
non-essential context first: the assertion summaries go, then
architecture.md. The test files under review
are never dropped. Give each multi-critic phase at least one large-context
model so a gate keeps a working critic on a very large feature. A
context-overflow response from a hosted API is reported as such and is not
retried.

`json_mode` (any provider; per entry or top level, default `true`) controls
whether critic calls switch on the provider's JSON mode (`response_format:
json_object` / Ollama `format: "json"`). Set it to `false` for a model whose
JSON mode is broken. For example, `poolside/laguna-xs-2.1` on NVIDIA answers
every critic prompt with a bare `{}` when JSON mode is on, but follows the
prompt's JSON instructions correctly when it's off.

For example, Ollama by default with the `test` critic overridden to run
against NVIDIA instead:

```json
{
  "ollama_url": "http://host.docker.internal:11434",
  "critics": {
    "plan": { "provider": "ollama", "model": "qwen3:30b-a3b" },

    "test": {
      "provider": "openai-compatible",
      "model": "meta/llama-3.3-70b-instruct",
      "base_url": "https://integrate.api.nvidia.com/v1",
      "api_key_env": "NVIDIA_API_KEY"
    }
  }
}
```

`plan`'s entry sets its own `provider`/`model` but falls through to the
top-level `ollama_url` since it doesn't override that; `test`'s entry
overrides `provider` and supplies its own `base_url`/`api_key_env`, so it
never touches `ollama_url` at all. Any critic can independently be Ollama,
an OpenAI-compatible host, or Claude.

#### Recommended models (NVIDIA hosted inference)

Validated by running the harness's own eval suite (`tests/evals/`) against
NVIDIA's hosted API (`https://integrate.api.nvidia.com/v1`) instead of the
default Ollama backend:

- **`nvidia/llama-3.3-nemotron-super-49b-v1.5`** (recommended) — 16/16 eval
  tests passed across all seven critics (plan, plan-architecture-review,
  tasks, test, test-quality-review, implement, implement-quality-review),
  correctly distinguishing PASS/FAIL cases and citing the right violations.
  NVIDIA's own agentic/instruction-tuned reasoning model; keeps its reasoning
  trace out of the JSON `content` field (see caveat below), so it complies
  cleanly with the harness's "raw JSON, no fences" contract. Latency is
  uneven — most critic calls took 25-120s, but one reasoning-heavy case took
  ~5 min, worth accounting for in iterative critic loops.
- **`openai/gpt-oss-120b`** — same clean reasoning/content separation; passed
  ad hoc JSON-mode smoke tests but hasn't been run through the full eval
  suite yet. Worth trying if nemotron proves too slow or rate-limited.
- Passed a basic JSON-mode connectivity check but not eval-tested:
  `deepseek-ai/deepseek-v4-pro`, `mistralai/mistral-medium-3.5-128b`,
  `minimaxai/minimax-m3`, `nvidia/nemotron-3-super-120b-a12b`.

**Caveat — check for reasoning leakage.** Some reasoning models put their
entire chain-of-thought directly in the `content` field instead of a
separate `reasoning_content` field (observed with
`nvidia/nemotron-3-ultra-550b-a55b`), which breaks the raw-JSON contract
`run_local_critic_cli` depends on. Before trusting a new model in a critic
loop, sanity-check it with a trivial prompt (e.g. `Reply with only this
JSON: {"result": "ok"}`, `response_format: json_object`) and confirm
`content` comes back as clean JSON.

**Access varies per account/API key.** A model appearing in NVIDIA's
`/v1/models` catalog listing does not guarantee your key can call it — some
return `404: Function ... Not found for account` until access is granted.
Confirm with a real chat-completions call, not just the models list.

### Generation (plan/tasks/test/implement/docs authoring)

Everything above configures **critics** — review passes that read a prompt
and return one JSON verdict, no filesystem access needed. The five
**generation** stages (`plan`, `tasks`, `test`, `implement`, `docs` — the
agents that actually author `plan.md`/`tasks.md`/tests/implementation/`docs/`)
can independently be pointed at a local or hosted model too, via a separate
top-level `generation` object in the same `.specify/pipeline.json`:

```json
{
  "ollama_url": "http://host.docker.internal:11434",
  "generation": {
    "spec":      "default",
    "plan":      { "provider": "ollama", "model": "qwen3-coder:30b-a3b", "max_turns": 40 },
    "tasks":     "default",
    "test":      "default",
    "implement": { "provider": "claude", "model": "opus", "command_timeout_s": 180 },
    "docs":      "default"
  }
}
```

`generation` is a sibling to `critics`, not a variant of it: a generation
stage needs real tool access (Read/Write/Edit/Bash/Glob/Grep — the model
authors files and runs commands itself, including `git commit`), whereas a
critic never touches the filesystem. One `generation.<stage>` entry covers
every agent role for that stage — initial generation, revision, and fix (or
CI-fix for `implement`) all resolve through the same config, mirroring how
a single `critics.<type>` entry already covers every iteration of that
critic regardless of round number.

Every field from the critic config surface — `provider`, `ollama_url` /
`base_url`+`api_key_env`, `num_ctx`, `max_ctx`, `keep_alive`, `num_gpu`,
`num_predict`, `temperature` — resolves for a generation stage exactly as
it does for a critic, including sharing the same top-level/`default` block
if a project wants one backend for everything. Three fields are
generation-only, since they configure the tool-calling loop itself rather
than the model call:

- **`max_turns`** — the round budget (one model turn + its tool calls) before
  the loop gives up. That counts as a local failure (see below). Defaults to 40.
- **`command_timeout_s`** — per-`Bash`-call timeout in seconds (default 120).
- **`output_max_bytes`** — caps how much of a single `Bash` call's output is
  fed back to the model, tail-biased since the actionable failure is
  usually at the end (default ~200KB).

If local generation fails, the stage doesn't stop. A failure is an
unreachable or erroring backend after the transport's retries, a context
overflow, or running out of `max_turns`. The harness logs a `WARNING` naming
the model and the error, then re-runs that same call on Claude (the stage's
`generation` Claude model if one is configured, otherwise the session
default). Claude picks up from whatever the local model already wrote to
disk. That stage stays on Claude for the rest of the run, so later revision
and fix calls don't wait out a dead backend again. Other stages keep their
own backends. A new run (including a resume) tries the local model again.

A local/hosted model generating a stage doesn't change anything about how
that stage is *reviewed* — the corresponding critic (local, hosted, or
Claude) still runs against whatever was produced, exactly as if Claude had
written it. Generation and critic backends are fully independent per stage:
mix and match freely (e.g. a local model drafts `plan.md`, Claude critiques
it; or both run locally with different models).

**Bash runs with guardrails, not a full sandbox.** Every filesystem tool is
confined to the project root. `Bash` additionally gets a timeout, an output
cap, and a denylist rejecting a small set of catastrophic one-liners
(`rm -rf /`, `git push --force`, `sudo`, `dd`, piping `curl`/`wget` into a
shell, etc) — configurable per stage via a `deny_patterns` list of regexes,
merged with the built-in list rather than replacing it. This is
defense-in-depth, not a jail: the real backstops are that generation
offload is opt-in per project, the devcontainer is the actual outer sandbox
boundary, and the unchanged critic gates plus mandatory human PR review are
still the last word before anything reaches `main`.

**Tool-calling support varies a lot by model.** Many smaller or
instruction-only models don't emit real tool calls — they narrate them as
text instead, which the loop can't act on. Sanity-check a candidate model's
tool-calling support before trusting it with a real feature; the same
reasoning-leakage caveat from the critic section above applies here too.

---

## Deployed Validation (`/ch-6-validate-auto`, Optional)

The last, opt-in stage checks the feature where users will see it: on a deployed, non-production
preview of this exact commit. An agent drives a real browser through the spec and records every
scenario so a human can watch what was actually tested before marking the PR ready for review.

For the commit at HEAD, `ch_6_validate_auto.py`:

1. Refuses to run unless the checked-out branch is the feature's: the PR, its `Closes #N` and the
   report all follow the branch. Then pushes the feature branch (never forced) and finds or opens its **draft** PR against `main`.
   If the spec came from an issue (`/ch-specify-from-issue` writes a `**Source Issue**: #N`
   header line), the PR body gets `Closes #N`.
   A Claude agent (no tools but writing one file in the run directory) writes the PR description
   from `spec.md`, `plan.md`, the `[TEST]` tasks and the branch's `docs/` diff: summary, what
   users get, how it works, decisions worth a look, testing, and follow-ups. Later commits
   regenerate it while it still carries its hidden
   `<!-- ch-6-validate-auto:generated-description -->` marker; delete the marker when you edit
   the description and it is left alone from then on. A PR a human opened is never re-described.
2. Runs the project's `deploy_command`, which must make sure *this commit* is deployed and print
   its base URL as the last line of stdout. It may also write `$VALIDATION_RUN_DIR/allowed-origins`
   for other origins this deploy's browser needs (see `allowed_origins` below). A project with one shared environment wraps this
   and steps 3–6 in its `lock_command`/`unlock_command` (see § Shared environments).
3. Runs the project's `auth_command`, which must write a Playwright
   [storage-state](https://playwright.dev/docs/auth) file so the browser starts logged in. The
   agent never sees credentials. Then runs the optional `seed_command`, for data the agent can't
   create through a browser (e.g. an inbound email); its stdout, describing what it created, is
   given to the agent.
4. Builds the scenario list deterministically: every user story's acceptance scenarios
   (`US<n>-AS<m>`), every success criterion (`SC-NNN`), and every `##` section of `quickstart.md`
   (`QS-<n>`).
5. Runs a Claude validation agent with the [Playwright MCP](https://github.com/microsoft/playwright-mcp)
   server (headless, isolated, navigation limited to the preview's origin): a fresh agent for each
   user story's scenarios, then one for the success criteria and quickstart sections, all writing
   into the same `report.json` (the harness keeps only each agent's own entries). Any test data it needs
   it creates first, in a recorded `setup-<n>.webm` that ends by browsing to where the app shows
   that data. Scenarios that check the same screen in the same data state share one video, with a
   chapter per scenario id; it screenshots each outcome it checks, and writes its verdicts only
   after stopping the video, so recordings don't sit on a still page while it writes. A
   success criterion or quickstart section that acceptance scenarios already passed can cite them
   (`covered_by`) instead of being run again. Before each `browser_close` it must save the browser's session back to the
   file every launch starts from (a hook refuses the close until it has, and refuses once to let
   the agent finish with browsing unsaved), so an app that renews or rotates its session cookie
   or refresh token keeps a working session across launches. If a session still ends unsaved,
   for example out of turns, the harness re-runs `auth_command` and `seed_command` before the
   next one. It
   writes one verdict per scenario: `PASS`, `FAIL`, `BLOCKED` (with a
   reason, and `"manual": true` when no browser session could ever check it: a native device or
   app, a real mailbox, a real Apple/Google/email first sign-in, a physical action, plus a `"check"`
   with the exact steps and what you should see), or — for quickstart sections that only make sense in a local checkout —
   `NOT_APPLICABLE` (with a reason). It has no Bash and can only read and write inside the run
   directory. The browser server is held to the same limits: its code-running tool
   (`browser_run_code_unsafe`) is denied, it starts in the run directory with `--ignore-roots`
   so its file tools (e.g. uploads) can't reach the checkout, and it gets only the environment
   npx and Chromium need, none of the harness's AWS, GitHub or database credentials.
   Before any scenario, the agent checks the preview is fit to validate on: the app loads for the
   test account, no request is blocked by the origin allow-list, and seeded data shows. If not, it
   writes only a `setup_problem` and stops, and the stage escalates "Validation Environment Not
   Ready" instead of reporting every scenario BLOCKED for the same reason. A re-run checks again.
6. Checks the report: every scenario covered once, a recording on disk for every PASS/FAIL (its
   own `<id>.webm`, or the shared video its `recording` field names), and a recording and
   description for every setup step. An incomplete report gets one retry; still incomplete escalates.
7. If scenarios are BLOCKED, runs the operator phase (see § Operator phase) to settle the ones
   a browser can't see, with a guarded shell. Manual checks are left out.
8. Posts the report as a PR comment (once per commit). With `fix_rounds` set, FAIL verdicts first
   go to the fix loop (see § Fix loop). Any FAIL/BLOCKED left writes
   `specs/NNN-feature/ch-6-validate-escalation.md` and exits non-zero. Manual checks don't count:
   a run with only those left completes, and later commits carry them forward like PASSes. Neither
   agent stops to ask you anything; what only you can do ends up in one numbered list, under
   "Manual checks" in the report and in ch-6's log at the end. Each gives the steps and the
   expected result, with checks on the same device or site next to each other.

The stage never merges and never marks the PR ready for review. It commits nothing after
choosing the commit to validate (see § Fixtures for the one commit it makes before, and § Fix
loop for commits that start a new validation). Everything it writes is gitignored and local to
the machine that ran it — recordings, the session files and the report live in
`specs/NNN-feature/validation/<sha12>/`. Each commit is validated once: re-running on an
already-passed commit is a no-op. A new commit carries forward the `PASS` and `NOT_APPLICABLE`
verdicts of the branch's last validated commit, marked with the commit they were seen on, and
validates only the rest; if `spec.md` or `quickstart.md` changed in between, or with `--full`, it
validates everything. To re-validate the same commit, delete its `validation/<sha12>/` directory. A resumed run reuses a finished
report and, unless a `lock_command` is set, the cached deploy URL; `auth_command` and
`seed_command` may run again, so they should reuse what they recorded in `$VALIDATION_RUN_DIR`.

### Configuration

```json
{
  "stages": { "validate": { "enabled": true } },
  "validation": {
    "deploy_command": "python .claude/agents/agent_common/github_deployment_url.py --environment Preview",
    "timeout_minutes": 20,
    "auth_command": "node scripts/validation-login.mjs",
    "allowed_origins": [],
    "playwright_mcp_version": "0.0.84",
    "max_turns": 300,
    "agent_notes": "Each job-URL import costs a paid scraping call: use at most 2."
  }
}
```

| Key | Required | Meaning |
|---|---|---|
| `deploy_command` | yes | Shell command. Exit 0 and print the deployment's base URL as the last stdout line (optionally writing `$VALIDATION_RUN_DIR/allowed-origins`, see `allowed_origins`); exit 3 if the deploy was superseded by a newer commit; any other non-zero exit is a deploy failure. |
| `timeout_minutes` | no (20) | Limit on `deploy_command`. |
| `auth_command` | yes | Shell command, also given `VALIDATION_BASE_URL` and `VALIDATION_STORAGE_STATE`; must write a Playwright storage-state JSON file to `$VALIDATION_STORAGE_STATE`. Typically logs a dedicated test account in. Have it check the saved session is live (e.g. one authenticated request with it) and exit non-zero if not: that fails the stage before any agent starts, instead of the browser agent finding an ended session. |
| `seed_command` | no | Shell command run after `auth_command`, also given `VALIDATION_BASE_URL`; creates data for the logged-in account that a browser can't (an inbound email, a webhook, a queue message) and prints what it created, which the agent is given. To sign in other members, it writes each one's storage state to `$VALIDATION_RUN_DIR/members/<name>.storage-state.json` (see § Members). Limit 15 minutes. |
| `lock_command` / `unlock_command` | no (set both or neither) | For a shared environment: `lock_command` must block until the environment is held for this run (non-zero exit fails the stage); `unlock_command` releases it, and runs however the run ends. See § Shared environments. |
| `lock_timeout_minutes` | no (120) | Limit on `lock_command`, including time spent waiting for another run. |
| `allowed_origins` | no | Extra origins the browser may load besides the preview's own (e.g. an auth provider). For origins that vary per deploy (e.g. a per-branch upload bucket), `deploy_command` may instead write `$VALIDATION_RUN_DIR/allowed-origins`: one bare origin per line (`https://host[:port]`, or `http://localhost[:port]`; no path or wildcard), blank lines and `#` comments ignored. Any other line fails the run. A resumed run that reuses the cached URL reads the file again. |
| `playwright_mcp_version` | no | Pins `@playwright/mcp`. |
| `max_turns` | no (16 per scenario, at least 300) | Turn budget for the validation agent. Running out ends that pass, not the stage: the agent's saved verdicts are kept and one more pass finishes the missing scenarios. |
| `agent_notes` | no | Project-specific guidance added to the agent's instructions, e.g. limits on actions that cost money, or scenarios that can't run in a plain browser and should be `BLOCKED`. |
| `fixtures_dir` | no | Directory, relative to the feature's spec dir, that `seed_command` reads fixtures from. See § Fixtures. |
| `fixtures_guide` | no | `path` or `path#heading-slug` of the project's guide to writing fixtures. Setting it makes the stage draft missing fixtures. See § Fixtures. |
| `fixtures_check_command` | no | Shell command that checks fixtures without touching any environment (e.g. parses the manifest, checks referenced files and scenario ids exist). Given `VALIDATION_FEATURE`, `VALIDATION_SPEC_DIR` and `VALIDATION_FIXTURES_DIR`; 5-minute limit. |
| `fixtures_max_turns` | no (60) | Turn budget for the fixtures agent. |
| `fixtures_agent_notes` | no | Project guidance for the fixtures agent only (`agent_notes` is for the browser agent and isn't sent to it). |
| `commit_trailer` | no (`Co-Authored-By: Claude <noreply@anthropic.com>`) | Trailer on the fixtures commit; `""` for none. |
| `disposable_account` | no (`false`) | Set when `auth_command` signs in an account made for this run alone. The agent may then sign out, end sessions or replay credentials for scenarios about them, and gets a `sign_in_again` tool that re-runs `auth_command` for the scenarios after. If `auth_command` makes a new account each time, data created before is in the old one, so the agent runs session-ending scenarios last. |
| `ignore_untracked` | no | Globs (`*` crosses `/`) for untracked files that don't stop the stage, e.g. `["*.md"]` for notes in the checkout. Changes to tracked files always stop it. |
| `probe_commands` | no | Optional helper commands for the operator agent, as `{"<name>": {"command": "...", "description": "..."}}`. See § Operator phase. |
| `probe_max_turns` | no (scaled to the group) | Turn budget for each operator agent. |
| `operator_forbidden` | no | Regular expressions for commands the operator agent must never run, such as your production profile or account id: `["--profile\\s+prod", "123456789012"]`. See § Operator phase. |
| `action_commands` | no | Named commands the browser agent may run mid-scenario, same shape as `probe_commands`. See § Action commands. |
| `fix_rounds` | no (0) | How many times FAIL verdicts go to the fix agent before escalating. See § Fix loop. |

Every command runs from the project root with `VALIDATION_FEATURE`, `VALIDATION_SHA`,
`VALIDATION_BRANCH`, `VALIDATION_PR_NUMBER`, `VALIDATION_SPEC_DIR` and `VALIDATION_RUN_DIR`
(absolute paths) set. The agent sees none of their output except `seed_command`'s stdout.

The validation agent always runs on Claude (it needs MCP tools and vision): `generation.validate`
must be `"default"` or a `provider: "claude"` entry.

### Writing a `deploy_command`

Push and PR creation happen *before* `deploy_command` runs, so deploys triggered by a push (e.g.
Vercel) or by a `pull_request` event have already started — for those the command only needs to
wait. The shipped `github_deployment_url.py` does exactly that for any deploy recorded as a GitHub
Deployment: Vercel's GitHub integration records one per preview, and a GitHub Actions job records
one when it declares `environment: { name: ..., url: ... }`. It matches deployments for
`$VALIDATION_SHA` whose environment contains `--environment` (never anything containing
"production"), and prints the newest success status's `environment_url` (or `target_url`).

A custom command (e.g. one that dispatches a workflow, or reads a URL from a CloudFormation
output) should handle the same cases the shipped helper does:

- **No deployment yet** — keep polling until the timeout; don't fail.
- **Never deployed** — a PR-triggered workflow that skips drafts (`if: ... draft == false`) never
  deploys the validation stage's draft PR. Deploy drafts too, or trigger on a label.
- **Superseded** — if the deploy for this commit was cancelled or failed because the branch moved
  on, exit 3, not 1.

### Shared environments

When every branch deploys to the same environment, two validations at once would overwrite each
other's deploy. `lock_command` and `unlock_command` hold the environment from the deploy until
the agent has finished (posting the report happens after release). Where the lock lives is the
project's choice — an S3 object, a DynamoDB item, a git ref — as long as:

- `lock_command` takes it atomically, waits while another run holds it, and records who holds it
  (`$VALIDATION_BRANCH`, `$VALIDATION_SHA`) so a human can tell.
- Anything else that deploys there (e.g. a deploy-on-merge workflow) waits for it too.
- It can be cleared by hand: `unlock_command` runs on failures and Ctrl-C, but not if the
  process is killed outright. Consider an expiry.

Under a lock the cached deploy URL is never reused, since the environment may hold another
branch's deploy by the time a run resumes.

### Fixtures

Some scenarios need data a browser can't create, which `seed_command` delivers from per-feature
fixtures. No earlier stage writes them: deployed validation owns them, so the tasks stage doesn't
plan them. With `fixtures_dir` set, before choosing the commit to validate, the stage:

1. **Drafts missing fixtures**, when the directory is missing or empty and `fixtures_guide` is set.
   A Claude agent gets the spec, quickstart, scenario ids, the guide (or the named section of it)
   and `agent_notes`, and writes the fixtures, or a `NONE` file saying why none are needed. It
   can only read under `specs/` and `docs/` (for the format, it reads other features' fixtures),
   and only write in the fixtures directory. It's told to use invented people and data, never
   real ones. If it writes nothing, the stage stops. Without `fixtures_guide`, a missing or
   empty directory stops the stage, as a human must add them.
2. **Checks the fixtures** with `fixtures_check_command`, if set, on every run, committed or not,
   since a set goes stale when its spec changes. When fixtures drafted in this run fail, the agent
   gets the check's output and one try to fix exactly those problems. A failure that remains, or
   any failure of fixtures it didn't draft in this run, escalates "Validation Fixtures Invalid"
   with the output, and nothing is pushed or deployed.
3. **Commits uncommitted fixtures** as `chore(validation): draft deployed-validation fixtures
   (ch-6)` (plus `commit_trailer`) and validates that commit, so the deploy and the seed see the
   same files.

Drafted fixtures are pushed with the branch before anyone has reviewed them. The PR's report
comment says when the validated fixtures are still the agent's draft, so review them along with
the recordings. Deleting the directory makes the next run draft them again.

### Operator phase

Many scenarios have outcomes no browser can see: a database row, a log line, a queue message, an
alarm, a scheduled job, a CI check. The browser agent marks them BLOCKED. Then, one fresh agent per
scenario group, the operator agent settles them the way you would from a terminal. It has a shell
(`Bash`) with the environment ch-6 runs in, so your development credentials, plus the
`VALIDATION_*` variables, and it can read the repository (runbooks, infrastructure code, CI
config). It writes only in the run directory. 103's and 104's reports had 25 of 27 and 32 of 34
scenarios BLOCKED "needs operator access" when this phase could only run fixed commands.

The harness saves every shell command and its output as `probe-<n>.txt` and tells the agent the
path. A PASS or FAIL from this phase must name `"method": "probe"` and cite at least one of those
transcripts. The harness keeps only rewrites of BLOCKED entries that pass that check, so the agent
can't change a browser verdict. What only you can do, it marks as a manual check with steps (see
below). Its FAILs go to the fix loop like a browser FAIL.

What it may not do is enforced, not just asked:

- A hook refuses git commands that change anything (commit, push, checkout, reset, stash, …),
  `gh pr|release|repo|workflow|issue|secret|variable` commands, `cdk`/`terraform`/`pulumi`
  deploys and destroys, CloudFormation stack changes, the project's `deploy_command`,
  `lock_command` and `unlock_command`, the Docker commands the harness's Docker guard blocks, and
  anything matching `operator_forbidden`.
- After each group, ch-6 compares HEAD and `git status` with their state before the phase. Any
  change escalates ("Operator Phase Changed the Repository"), and nothing is reverted.
- The prompt limits it to development and preview environments, and to the test account and the
  data this run created, and tells it to undo any fault it injects.

Set `operator_forbidden` for your production profile, account id or hostnames: the shell has
whatever credentials the environment ch-6 runs in has. A project whose governance says validation
"only drives a browser" needs to amend that.

`probe_commands` are optional helpers the agent also gets, as a `run_probe(name, args)` tool:

```json
"probe_commands": {
  "query": {
    "command": "pnpm --filter validation run query",
    "description": "Read-only SQL against the test account's data. Args: one SQL statement."
  }
}
```

Each runs the named `command` with the agent's arguments appended, each shell-quoted, with the
same environment as the other commands plus `VALIDATION_BASE_URL` and a 2-minute limit, and is
saved as a `probe-<n>.txt` transcript too. Keep them read-only unless the description says
otherwise, scoped to the test account, and without secrets in the output.

### Members

A scenario about several members (an invite, a second household, a permission) needs the browser
signed in as each of them in turn. `seed_command` signs the extra members in and writes each one's
Playwright storage state to `$VALIDATION_RUN_DIR/members/<name>.storage-state.json`. The agent then
gets a `switch_member(name)` tool: it saves the current session, calls it, and closes the browser,
and the next launch is that member. `primary` is the `auth_command` account. The harness swaps the
files and keeps each member's renewed session for switching back, so no token passes through the
agent, which can't read `members/`. Tell the agent which member is which in `seed_command`'s output.

### Action commands

Some scenarios need something a browser can't do part-way through: an email arriving after the
user acted on an earlier one, say. `action_commands` gives the browser agent a `run_action(name,
args)` tool for those, with the same shape, quoting, environment and limits as `probe_commands`.
Each run's transcript is saved as `action-<n>.txt` for the agent to cite. Write them with the same
care as probes: scoped to the test account, saying in their description what they change.

### Fix loop

With `fix_rounds` set to N, a FAIL verdict doesn't go straight to a human. While the PR is still
ch-6's draft, a fix agent gets the FAIL entries, their evidence, the spec and the plan, and works in
a fixed order: it writes its diagnosis of each FAIL to `validation/<sha12>/fix-diagnosis.md` before
changing code, along with every other call site that shares the root cause, each marked as fixed
here or deferred. Next comes a test that reproduces the bug and fails, then the fix,
committing each step. The diagnosis is
posted on the PR, and the stage validates the new commit, re-running only what didn't pass. It
escalates as usual when the agent commits nothing (a FAIL that isn't a code bug, such as a spec
in question, is left for a human), after N rounds, or once the PR is marked ready for review. It
never pushes from the agent and never merges.

If your constitution says a bug is fixed only after a human confirms the diagnosis, the fix loop
breaks that rule as written. Amend it before setting `fix_rounds`, for example so that the
diagnosis posted on the PR stands in for that confirmation; the PR review is then where a human
checks it.

### Project prerequisites

- The dev container must be built from a current `coding-harness-base` image, which carries
  Chromium's OS libraries. The browser build itself is downloaded by the stage on first use
  (about 120 MB, matched to the pinned `@playwright/mcp`), so nothing is needed in the project's
  own Dockerfile. To keep that download across container restarts, enable the
  `playwright_cache` volume in `docker-compose.yml`.
- `gh` must be authenticated (`gh auth login`).
- The preview must not share production data the agent could damage. The agent is told to create
  only what a scenario needs, prefix it with `[validation]`, and never modify data it didn't
  create — but use a dedicated test account regardless.

---

## Key Rules

- **No agent merges to `main`** — the merge is always a human action after PR review and CI pass.
- **Only the validate stage touches GitHub** — when enabled, `ch-6-validate-auto`'s orchestrator (never an agent) pushes the feature branch without force, opens a *draft* PR against `main` with an agent-written description, and posts one report comment per commit. A human marks the PR ready for review.
- **TDD is mandatory** — failing tests must be written before implementation code, when the test stage is enabled for the project (see § Pipeline Configuration → stage toggles; enabled by default).
- **One feature at a time** — each feature has its own branch and `specs/NNN-feature/` directory.

---

## Regression Tests

The harness has a two-layer test suite under `tests/`.

### Layer 1 — Unit tests (no LLM, fast)

Tests for pure functions in the `agent_common/` package and the prompt-building functions exported by each critic module. No external calls. Enforced in CI (`.github/workflows/tests.yml`).

```bash
bash tests/run_tests.sh --skip-evals
# or directly:
python3 -m unittest discover -s tests/unit -p 'test_*.py' -v
```

### Layer 2 — Critic evals (requires local Ollama)

Each critic script (`ch_1_plan_critic.py`, `ch_1_plan_architecture_critic.py`, `ch_2_tasks_critic.py`, `ch_3_test_critic.py`, `ch_3_test_quality_critic.py`, `ch_4_implement_critic.py`, `ch_4_implement_quality_critic.py`, `ch_5_docs_critic.py`) is run against known-good and known-bad fixture artifacts. The result JSON is asserted. This catches prompt degradation, rule drift, or regressions in critic logic. Not run in CI — no local Ollama instance available there; run locally before pushing changes that touch a critic's prompt or scoring logic.

Fixtures live in `tests/evals/fixtures/` — a minimal "health endpoint" feature with good and bad variants for each pipeline stage.

```bash
bash tests/run_tests.sh
# Override Ollama model (default: deepseek-r1:8b):
OLLAMA_MODEL=qwen3:30b-a3b bash tests/run_tests.sh
# Override Ollama URL (default: http://localhost:11434):
OLLAMA_URL=http://host.docker.internal:11434 bash tests/run_tests.sh
```

The eval tests configure Ollama via a `.specify/pipeline.json` written into each test's temp directory — no changes to your local config needed. If Ollama is unreachable or the model isn't pulled, tests skip with a clear message rather than erroring.

## Linting

The harness's own Python source (`.claude/agents/`, `tests/`) is linted and formatted with [Ruff](https://docs.astral.sh/ruff/), config in `pyproject.toml`. Enforced in CI (`.github/workflows/ruff.yml`).

```bash
ruff check .
ruff format .
```

---

## Notifications When Claude Is Waiting

The hooks in `.claude/settings.json` (via `.claude/hooks/notify.py`) tell you when Claude is waiting on you. They run in this repo and in every installed project. `install.sh` copies `notify.py` as a harness-managed file and merges the hooks into the project's own `.claude/settings.json`. Re-running it replaces only those hook entries, leaving every other setting and hook alone. If the file isn't valid JSON (for example, it has comments), `install.sh` leaves it untouched and says so.

`install.sh` also merges a `PreToolUse` hook (`.claude/agents/agent_common/docker_guard.py`) that blocks Bash commands that would stop or remove every container on the host — the dev container mounts the host's Docker socket, so an unfiltered `docker ps -q | xargs docker stop` takes down other projects' containers too. Pipeline subagents get the same check through `driving_agent_options()`, since they don't load `.claude/settings.json`.

| When | What you get |
|---|---|
| Claude finishes a turn | terminal bell |
| Claude needs a permission | terminal bell |
| Claude finishes a turn, or a permission prompt has waited about 6s while you weren't typing | push notification via [ntfy](https://ntfy.sh), if configured |

**Terminal bell.** It is on by default. Claude Code emits the BEL on its own terminal, so it reaches your host terminal through the container. Enable bells (sound, tab badge, or urgency hint) in your terminal profile to notice it.

To turn the bell off for yourself, set `CLAUDE_NOTIFY_BELL` to `0` without touching the committed settings. Add it either to `.claude/settings.local.json` (this repo only, gitignored) or to `~/.claude/settings.json` (every repo):

```json
{ "env": { "CLAUDE_NOTIFY_BELL": "0" } }
```

**Phone/desktop push** needs a topic, since ntfy has nowhere to send it otherwise. Once `NTFY_TOPIC` is set, every push above is on by default. To only be pushed for permission prompts, plus a finished turn left unanswered for 60s, set `CLAUDE_NOTIFY_PUSH_ON_STOP` to `0` the same way as the bell.

To set up push:

1. Pick an unguessable topic name, for example `claude-$(openssl rand -hex 8)`. Anyone who knows the name can read and post to it.
2. Subscribe to it in the ntfy app or at `https://ntfy.sh/<topic>`.
3. Add the topic to the `env` block of your personal `~/.claude/settings.json`. Add `NTFY_SERVER` there too if you self-host ntfy:

   ```json
   { "env": { "NTFY_TOPIC": "<topic>" } }
   ```

   The dev container mounts `~/.claude` from your host, so this one setting covers every project, with nothing to add per repo and nothing committed. Restart any open Claude Code sessions to pick it up.

   Alternatively, set the topic for a single project: put `NTFY_TOPIC=<topic>` in that project's gitignored `.env` or your host shell. The project's `docker-compose.yml` passes `NTFY_TOPIC`/`NTFY_SERVER` into the container. `examples/docker-compose.yml` already has those lines, but projects installed earlier need them added by hand.

The push contains only the project name and Claude's one-line notification text, such as "coding-harness: Claude needs your permission to use Bash". The project name comes from the repo's `origin` remote, because every dev container mounts its project at `/workspace` and the folder name can't tell sessions apart. It never includes code or conversation content. The unattended `ch-*-auto` pipelines run Claude without loading project settings (`setting_sources=[]`), so they never trigger these hooks.

## Pipeline Status Line

While a `ch-*-auto` stage or `/ch-plan-to-implement-auto` is running, the Claude Code status line shows where it is:

```
012-foo  plan ✓ │ tasks ✓ │ test ▶ test quality review 2/3 · 14m │ implement · │ docs ⊘ │ validate ⊘
```

| Symbol | Meaning |
|---|---|
| `✓` | stage complete (its `*-auto-complete` marker exists) |
| `▶ <step> i/max · 14m` | running: current step, critic iteration or attempt, time on this step |
| `▶ implementing T021..T030 (20/57 done) · 9m` | test or implement stage: the task group a fresh session is working on and how many of the stage's tasks are done; `retry` is added when a group that made no progress gets its second and last try |
| `⏸ waiting for you` | the stage stopped for something only you can do (exit 4); its log says what |
| `⚠ escalated` | stage wrote an escalation and is waiting for your `-review.md` |
| `⏸ paused` | hit a Claude usage/session limit; waits for the reset and resumes when it's under 6 hours away, otherwise stops for you to re-run |
| `✗ stopped at <step>` | the stage's process exited mid-step otherwise (CI failure, crash, Ctrl-C) |
| `⊘` | stage disabled via `.specify/pipeline.json` `stages` |
| `·` | not started |

Each stage appends one JSON line per step change to `specs/NNN-feature/pipeline-status.log`, which the installed `.gitignore` excludes. The status line (`.claude/agents/agent_common/pipeline_status.py`) renders it for the current branch's spec dir and prints nothing on branches with no pipeline state. The status line works however the pipeline was started: from Claude Code or from a terminal in the same container.

`install.sh` sets this as the project's `statusLine` in `.claude/settings.json`, but only if the project has no `statusLine` of its own. A project-level `statusLine` takes precedence over a personal one in `~/.claude/settings.json`. To keep your own status line, set `statusLine` in the project's settings (or `.claude/settings.local.json`) and `install.sh` leaves it alone.

## Token Usage Report

`.claude/agents/usage_report.py` reports a feature's token usage by stage, step, agent and model. It covers the harness's Claude sessions, your interactive Claude Code sessions on the feature, and hosted (Ollama or OpenAI-compatible) critic and generation calls. Run it from the repo root:

```bash
python .claude/agents/usage_report.py                          # current branch's feature, printed
python .claude/agents/usage_report.py --feature 016-my-feature # another feature (its branch has the same name)
python .claude/agents/usage_report.py --post                   # also add or update the comment on its PR
python .claude/agents/usage_report.py --html usage.html        # explorable page for every feature under specs/
```

It reads Claude Code's own session transcripts and the harness's logs, so it needs nothing set up in advance. Run it on the machine or container where the work happened, because transcripts are stored per machine (`~/.claude/projects/`, or `$CLAUDE_CONFIG_DIR/projects/`).

### Going forward

Nothing to set up. The harness logs hosted calls as they happen, and `/ch-6-validate-auto` adds or updates the usage comment on the PR after every report. Any work after that, such as settling BLOCKED scenarios by hand, isn't on the PR yet, so run `--post` once more before merging:

```bash
python .claude/agents/usage_report.py --post
```

The comment carries a hidden marker, so later runs update it in place rather than adding another. Projects without ch-6 run the same command once the PR is open.

### Past features

Claude usage can be reported for any feature whose transcripts are still on the machine. Claude Code deletes transcripts after `cleanupPeriodDays`, 30 days by default, so do this soon. Each run saves the responses it found to `specs/NNN-feature/usage-claude.jsonl`, so a feature's numbers survive later cleanups.

1. Reinstall the harness first, so the `usage*.jsonl` files it writes are gitignored.
2. Report every feature into a folder outside the repo:

   ```bash
   mkdir -p /tmp/usage
   for dir in specs/*/; do
     feature=$(basename "$dir")
     python .claude/agents/usage_report.py --feature "$feature" > "/tmp/usage/$feature.md"
   done
   ```

3. Optionally, run `--post` per feature to put the report on its PR.

Or skip the per-feature files and write one page covering them all (see [Exploring usage across features](#exploring-usage-across-features)).

What a past feature's report can and can't show:

- **Claude usage:** complete, while the transcripts are on this machine. A feature that started before the oldest remaining transcript is missing its early work.
- **Stage and step:** only if `specs/NNN-feature/pipeline-status.log` still exists. It's gitignored, so it survives only in the checkout that ran the pipeline. Without it, each harness session's stage comes from the agent it ran (`plan-agent` is plan, `impl-agent` implement, a session with no subagent is ch-6's validate), with no step. Interactive work takes the stage of the latest harness session before it.
- **Hosted calls:** not shown. They're logged only from this version of the harness on.

### Exploring usage across features

`--html FILE` writes a single page covering every feature under `specs/`, or only `--feature`'s. It reads each feature as the markdown report does, so a big project takes a few seconds per feature. Open the file in a browser; it needs no server, and only fonts load from the web. Keep it outside the repo, or delete it after use: it's a snapshot, not something to commit.

```bash
python .claude/agents/usage_report.py --html /tmp/usage.html
```

On the page:

- **Totals** for whatever is selected: input-equivalent tokens, the average per feature, output, cache reads, and the split between harness and interactive work.
- **Measure:** input-equivalent (the default), output, cache reads, cache writes, fresh input, or responses.
- **Group by, then by:** stage, step, agent, model, source, feature or project. Click a group row to fold it, and a column heading to sort.
- **Filters:** toggle sources, models and stages on or off. "Only features with a step log", on whenever any feature has one, keeps stage comparisons to features whose stages are exact.
- **By feature:** one bar per feature, coloured by source. Click a bar to filter everything to that feature.

### Reading the report

The report has three tables: by stage, by step and agent (folded on the PR), and by model. Every row names its model.

The step is the one logged in `pipeline-status.log`, e.g. `generating plan`, `plan critic`, `architecture review` or `revising (plan critic)`. The agent is one of:

| Agent | Meaning | Source |
|---|---|---|
| `plan-agent`, `plan-critic-reconcile`, `impl-agent`, ... | the harness subagent that did the work | transcripts (entrypoint `sdk-py`), with the subagent type Claude Code records beside each one |
| `harness` | a harness session without a subagent, i.e. ch-6's agents, which the step names (`validating`, `probing`, `describing PR`, `drafting fixtures`) | transcripts |
| `plan:glm (hosted)`, `tasks generation (hosted)`, ... | a hosted critic or generation call | `specs/NNN-feature/usage.jsonl` |
| `interactive`, `interactive: <type>` | your Claude Code sessions, and their subagents | transcripts (any other entrypoint) |

Fresh input, cache writes, cache reads and output are separate columns. Cache reads cost about a tenth of fresh input and would otherwise dominate the totals. There is no cost column, because on a Claude subscription the transcripts carry no cost.

### How work is assigned to a feature and a stage

- **Feature:** every response on the feature's branch counts. So does, in any session that reaches the branch, everything from that session's last `/ch-specify` or `/ch-specify-from-issue` onward, because that command runs before the branch exists.
- **Stage and step:** each response gets the stage and step of the latest `pipeline-status.log` entry at or before it, or, before the first (the log is missing or was cleared after an earlier run), the stage of the latest harness session going by its agent. Before any harness work it's `specify`; a session whose agent names no stage is `unknown`.
  - A harness session keeps the step it started in, even if its last turns land after the next step is logged.
  - Interactive work counts toward the step that was running, or the one it last stopped at. For example, fixing an escalation shows under that stage's `escalated` step.
  - Interactive work after the harness's last activity, such as PR review, CI fixes or live checks, goes under a final `after pipeline` stage. If the pipeline stopped on an escalation or a usage limit, that work stays with the step that stopped, except a validate escalation: ch-6 hands every report that isn't all PASS to a human that way, so it counts as the pipeline's end. Without a step log, it moves only when the last harness session was docs or validate.

### Limits

- Hosted calls are counted only when the provider returns token counts. OpenAI-compatible requests ask for them with `stream_options.include_usage`.
- `after pipeline` includes anything done on the branch afterwards, even work unrelated to the feature.
- The transcript format is internal to Claude Code. Fields the parser doesn't recognise are skipped, not fatal.
- Both `usage*.jsonl` files are gitignored: a committed copy would be out of date as soon as more work happened.

## What This Repo Contains

The `speckit-*` skills (including the `speckit-git-*` git extension) and the five templates in `.specify/templates/` come from upstream [SpecKit](https://github.com/github/spec-kit). Everything else — the `ch-*` skills and agents, the critic loop pattern, the principle docs beyond `constitution.md` (`architecture.md`, `architecture-principles.md`, `code-quality-principles.md`, `test-principles.md`, `documentation-principles.md`, `product-context.md`), and the `docs/` output of the documentation stage — is coding-harness's own addition.

```
speckit/
├── .claude/
│   ├── agents/             # Python orchestrators (ch_1_plan_auto, ch_2_tasks_auto, etc.)
│   └── skills/             # Upstream /speckit-* commands plus this harness's /ch-* commands
├── .specify/
│   ├── extensions/         # Git integration scripts
│   ├── extensions.yml      # Registers the git extension's hooks with the speckit-* skills
│   ├── memory/             # Generic critic quality bars (architecture, code, test, documentation principles)
│   ├── scripts/            # Bash helpers
│   ├── templates/          # Spec/plan/tasks/constitution templates
│   └── workflows/          # Workflow registry
├── .devcontainer/
│   ├── Dockerfile          # Source for the published ghcr.io/mgrebler/coding-harness-base image
│   └── entrypoint.sh       # Docker socket + user management
├── docker-compose.yml      # Builds this repo's own dev container from .devcontainer/Dockerfile
├── examples/               # Templates for project-specific files (written once, never updated)
│   ├── docker-compose.yml
│   ├── CLAUDE.md
│   ├── .devcontainer/Dockerfile      # FROM ghcr.io/mgrebler/coding-harness-base:latest
│   ├── .devcontainer/devcontainer.json
│   └── .specify/memory/
│       ├── constitution.md     # Annotated template — fill in project-specific sections
│       ├── architecture.md     # Structural template
│       ├── product-context.md  # Product vision template
│       ├── constitution-decision-log.md     # Amendment / breaking-API summary log
│       ├── constitution_update_checklist.md # Full per-amendment record + downstream actions
│       └── architecture-decision-log.md     # Architectural decision log
├── tests/
│   ├── run_tests.sh            # Top-level runner (--skip-evals for unit only)
│   ├── unit/                   # Pure-function tests, no LLM
│   │   ├── test_console.py
│   │   ├── test_git.py
│   │   ├── test_files.py
│   │   ├── test_resume_state.py
│   │   ├── test_ollama.py
│   │   ├── test_critic_loop.py
│   │   ├── test_critic_reconcile.py
│   │   └── test_prompt_builders.py
│   └── evals/                  # Critic evals against fixture artifacts (requires Ollama)
│       ├── fixtures/                       # Good and bad artifacts for the health-endpoint feature
│       ├── common.py, _ollama.py           # Shared eval helpers
│       ├── test_plan_critic_eval.py
│       ├── test_architecture_critic_eval.py
│       ├── test_tasks_critic_eval.py
│       ├── test_test_critic_eval.py
│       ├── test_test_quality_critic_eval.py
│       ├── test_implement_critic_eval.py
│       ├── test_quality_critic_eval.py
│       └── test_docs_critic_eval.py
└── install.sh              # Install/update script
```
