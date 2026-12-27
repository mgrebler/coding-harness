---
name: ch-0-spec-auto
description: Runs the automated spec review loop for the current feature branch by invoking ch_0_spec_auto.py. An independent critic reviews spec.md for contradictions, ambiguity, criteria that can't be checked before merge, and conflicts with docs/; a revision agent fixes what it can and turns product decisions into questions for you. /ch-specify runs it automatically; run it by hand after editing a spec.
user-invocable: true
---

# Spec Review Auto-Orchestrator

Run the automated spec review loop for the current feature branch.

All orchestration logic lives in `.claude/agents/ch_0_spec_auto.py`. This skill is a thin
invocation wrapper — do not re-implement the loop here.

---

## Execution

Run from the repo root:

```bash
python .claude/agents/ch_0_spec_auto.py
```

The script derives the feature from the current git branch. To target a specific feature,
pass `--feature <name>`. If `$ARGUMENTS` contains `--again`, pass it through: it reviews a
spec that already passed (e.g. after you edited it).

Wait for the script to complete and relay its output to the user.

---

## What the script does

1. Skips when `stages.spec.enabled` is false in `.specify/pipeline.json`, when the review
   already passed (unless `--again`), or when `plan.md` already exists (unless `--again`) —
   revising the spec under an existing plan would leave the plan built from a different spec.
2. Runs an iterative single-gate review loop (up to 3 iterations). The **spec critic** checks:
   internal consistency, consistency with `docs/` and resolvable references, one reading per
   requirement (including empty/none states), every scenario and success criterion checkable
   before merge (post-launch measures tagged `(post-launch)`), and scope.
3. Runs the revision agent between iterations. It edits only `spec.md`. Where a fix needs a
   product decision it writes a `[NEEDS CLARIFICATION: …]` marker instead of choosing.
4. On PASS with no markers: writes `specs/$FEATURE/ch-0-spec-auto-complete`. Nothing is
   committed — `ch-1-plan-auto` commits the spec with the plan.
5. On PASS with markers: writes `specs/$FEATURE/ch-0-spec-questions.md` and exits with a
   WAITING stop. Put each question to the user (one at a time is fine, or all together as a
   table of options like `/speckit-specify`'s clarification questions), replace each marker
   in `spec.md` with the answer, then re-run — the answered spec gets a fresh review.
6. On iteration exhaustion: writes `specs/$FEATURE/ch-0-spec-critic-escalation.md` and exits
   non-zero.

## When it stops

When the script exits non-zero (a WAITING stop or an escalation), it prints what to fix.
While fixing it up, follow the guidance it prints with that (also at the end of any
escalation file): decide what is cheap to change yourself and record it, and ask only about
what would mean redoing work.
