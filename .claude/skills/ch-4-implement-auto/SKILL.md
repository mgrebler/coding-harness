---
name: ch-4-implement-auto
description: Runs the automated implementation and review loop for the current feature branch by invoking ch_4_implement_auto.py. Handles TDD implementation, iterative critic review, code quality review, fixes, and escalation. Run manually after reviewing the test files.
user-invocable: true
---

# Implement Auto-Orchestrator

Run the automated implementation and review loop for the current feature branch.

All orchestration logic lives in `.claude/agents/ch_4_implement_auto.py`. This skill is a thin
invocation wrapper — do not re-implement the loop here.

---

## Execution

Run from the repo root:

```bash
python .claude/agents/ch_4_implement_auto.py
```

The script derives the feature from the current git branch automatically.
To target a specific feature, pass `--feature <name>`:

```bash
python .claude/agents/ch_4_implement_auto.py --feature 015-job-description-rich-text
```

Wait for the script to complete and relay its output to the user.

---

## What the script does

1. Validates pre-flight conditions (spec.md, plan.md, tasks.md exist; a passing ch-3-test-quality-review-result exists)
2. Runs the implementation agent to complete all unchecked tasks (`- [ ]`) in tasks.md following TDD order, up to 10 tasks of one tasks.md phase per fresh session, each session leaving notes for the next in `code-notes.md` (skipped if all tasks already checked off)
3. Runs an iterative two-gate review loop (up to 3 iterations):
   - **Gate 1 — Implement critic**: validates task traceability, TDD compliance, layer separation, test coverage, contract compliance, spec adherence, and styling
   - **Gate 2 — Code quality review**: validates code quality, maintainability, readability, and operational safety
4. Runs the fix agent between iterations to address any blocking violations
5. On both gates PASS: triggers auto-commit via the git extension
6. On 3-iteration exhaustion: writes `specs/$FEATURE/ch-4-implement-critic-escalation.md` and exits non-zero

The script is resume-safe: re-running after an interruption continues from the last
incomplete step using result files as idempotency markers. The implementation agent
only processes remaining unchecked tasks.

---

## What this skill does not do

- Does not implement any feature logic directly — that is done by the implementation subagent
- Does not implement critic or quality review logic — that lives in ch_4_implement_auto.py and its subagents
- Does not push to remote or open a pull request

## When it stops

When the script exits non-zero (a WAITING stop or an escalation), it prints what to fix.
While fixing it up, decide anything cheap to change later yourself (a setting or environment
variable's value, a threshold, limit or timeout, copy, a name, a default) and record each
choice as a bullet in `specs/$FEATURE/assumptions.md`; it is listed for the user to confirm
at the end of the pipeline. Ask the user only about what would mean redoing work: technology,
the data model, security, privacy, tenancy, money, irreversible actions, production, and
amendments under Pending Human Approvals.
