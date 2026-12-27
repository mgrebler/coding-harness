---
name: ch-plan-to-implement-auto
description: Runs the full spec review → plan → tasks → test → implement → docs → validate pipeline for the current feature branch unattended, without stopping for review between stages. Chains ch_0_spec_auto.py, ch_1_plan_auto.py, ch_2_tasks_auto.py, ch_3_test_auto.py, ch_4_implement_auto.py, ch_5_docs_auto.py, and (when enabled) ch_6_validate_auto.py sequentially. Resume-safe — re-running after any interruption continues from the first incomplete stage.
user-invocable: true
---

# Plan-to-Implement Auto-Orchestrator

Run the full automated pipeline for the current feature branch: spec review, plan generation,
task generation, test writing, implementation, and documentation — chained
end-to-end without stopping for human review between stages.

All orchestration logic lives in `.claude/agents/ch_plan_to_implement_auto.py`. This
skill is a thin invocation wrapper — do not re-implement the logic here.

---

## Pre-flight Requirements

Before running, ensure:
- You are on a feature branch (not `main`)
- `specs/<feature>/spec.md` exists

---

## Execution

Run from the repo root:

```bash
python .claude/agents/ch_plan_to_implement_auto.py
```

The script derives the feature from the current git branch automatically.
To target a specific feature, pass `--feature <name>`:

```bash
python .claude/agents/ch_plan_to_implement_auto.py --feature 016-my-feature
```

Run it in the background (the Bash tool's `run_in_background`) and wait for its completion
notification, then relay its output to the user. Don't poll its log or output while it runs: it
can wait a long time for a deploy or a shared environment's lock, and each check re-reads this
whole session (one feature's checks cost a quarter of its validate stage). Its current step is in
the status line.

---

## What the script does

Runs the stages below in sequence. Each stage must pass before the next begins.

**Stage 0 — Spec review** (`ch_0_spec_auto.py`, on by default, `stages.spec.enabled`):
- Runs only when the spec hasn't passed review yet and no `plan.md` exists (`/ch-specify` normally ran it already)
- Runs iterative spec critic review (up to 3 iterations); the revision agent edits only `spec.md`
- Stops WAITING with `ch-0-spec-questions.md` when a fix needs a product decision — answer the questions in `spec.md`, then re-run
- Commits nothing; the plan stage's commit includes the spec

**Stage 1 — Plan** (`ch_1_plan_auto.py`):
- Generates `plan.md` via the plan agent
- Runs iterative two-gate review (plan critic + architecture review, up to 3 iterations)
- On PASS: triggers auto-commit via the git extension

**Stage 2 — Tasks** (`ch_2_tasks_auto.py`):
- Generates `tasks.md` via the tasks agent
- Runs iterative tasks critic review (up to 3 iterations)
- On PASS: triggers auto-commit via the git extension

**Stage 3 — Test** (`ch_3_test_auto.py`):
- Writes failing tests for all `[TEST]` tasks in `tasks.md`
- Runs iterative two-gate review (test critic + test quality review, up to 3 iterations)
- On PASS: triggers auto-commit via the git extension

**Stage 4 — Implement** (`ch_4_implement_auto.py`):
- Implements all unchecked tasks in `tasks.md`
- Runs iterative two-gate review (implement critic + code quality review, up to 3 iterations)
- Runs CI checks (typecheck, unit tests, e2e) after both gates pass
- On PASS: triggers auto-commit via the git extension

**Stage 5 — Docs** (`ch_5_docs_auto.py`):
- Merges this feature's shipped behaviour into `docs/`, the project's persistent, cumulative documentation set (bootstrapping it if it doesn't exist yet)
- Runs iterative docs critic review (up to 3 iterations)
- On PASS: triggers auto-commit via the git extension

**Stage 6 — Validate** (`ch_6_validate_auto.py`, opt-in via `stages.validate.enabled`):
- Pushes the feature branch (never forced) and opens or reuses its draft PR against `main`
- Waits for the project's `deploy_command` to report this commit's preview URL
- Has an agent drive a recorded browser through every acceptance scenario, success criterion, and quickstart section
- Posts the report as a PR comment; recordings stay local under `specs/<feature>/validation/<sha>/`
- Report-only: never fixes, commits, merges, or marks the PR ready for review

---

## Resume behaviour

Re-running after any interruption (token limit, crash, CI failure) resumes from
the first incomplete stage. Stage completion is tracked purely via the result
files each sub-script produces:

| Stage done when... | File present with status PASS |
|---|---|
| Spec review | `specs/<feature>/ch-0-spec-auto-complete` (a completion marker, not a result file) |
| Plan | `specs/<feature>/ch-1-plan-architecture-review-result-*.json` |
| Tasks | `specs/<feature>/ch-2-tasks-critic-result-*.json` |
| Test | `specs/<feature>/ch-3-test-quality-review-result-*.json` |
| Implement | `specs/<feature>/ch-4-implement-code-quality-review-result-*.json` |
| Docs | `specs/<feature>/ch-5-docs-critic-result-*.json` |
| Validate | always re-run; `ch_6_validate_auto.py` skips a commit whose `ch-6-validate-auto-complete` names the current HEAD |

---

## Stage failure

If any stage fails after exhausting its retry limit, the script exits non-zero
and logs which escalation file to review:

| Stage | Escalation file |
|---|---|
| Spec review | `specs/<feature>/ch-0-spec-critic-escalation.md` |
| Plan | `specs/<feature>/ch-1-plan-critic-escalation.md` |
| Tasks | `specs/<feature>/ch-2-tasks-critic-escalation.md` |
| Test | `specs/<feature>/ch-3-test-critic-escalation.md` |
| Implement | `specs/<feature>/ch-4-implement-critic-escalation.md` |
| Docs | `specs/<feature>/ch-5-docs-critic-escalation.md` |
| Validate | `specs/<feature>/ch-6-validate-escalation.md` |

Fix the issues described in the escalation file, then re-run this skill to
resume from the failed stage.

---

## When it stops

When the script exits non-zero (a WAITING stop or an escalation), it prints what to fix.
While fixing it up, follow the guidance it prints with that (also at the end of any
escalation file): decide what is cheap to change yourself and record it, and ask only about
what would mean redoing work.

---

## Relationship to the human-in-the-loop workflow

Both workflows gate purely on the artifacts above — there are no approval
marker files or git hooks in either. The only difference is that the
human-in-the-loop workflow runs one stage at a time, via the individual
`/ch-N-*-auto` skills, so you can review the artifact between stages,
while this skill runs all the stages in sequence unattended.

---

## What this skill does not do

- Does not replace human review — use the individual skills if you want to
  review plan.md or tasks.md before proceeding
- Does not push to remote or open a pull request, except stage 6 when it is
  enabled (feature branch only, draft PR only — never a merge)
