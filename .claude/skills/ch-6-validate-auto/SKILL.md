---
name: ch-6-validate-auto
description: Validates the current feature branch on a deployed preview by invoking ch_6_validate_auto.py. Pushes the branch, opens or reuses its draft PR, waits for the preview deploy, has an agent drive a recorded browser through the spec's acceptance scenarios, success criteria and quickstart, and posts the report to the PR. Opt-in; run manually after reviewing the docs.
user-invocable: true
---

# Validate Auto-Orchestrator

Validate the current feature branch's HEAD commit on its deployed preview.

All orchestration logic lives in `.claude/agents/ch_6_validate_auto.py`. This skill is a thin
invocation wrapper — do not re-implement the stage here.

---

## Execution

Run from the repo root:

```bash
python .claude/agents/ch_6_validate_auto.py
```

The script derives the feature from the current git branch automatically.
To target a specific feature, pass `--feature <name>`:

```bash
python .claude/agents/ch_6_validate_auto.py --feature 015-job-description-rich-text
```

Run it in the background (the Bash tool's `run_in_background`) and wait for its completion
notification, then relay its output to the user. Don't poll its log or output while it runs: it
can wait a long time for a deploy or a shared environment's lock, and each check re-reads this
whole session (one feature's checks cost a quarter of its validate stage). Its current step is in
the status line.

---

## What the script does

1. Does nothing unless `.specify/pipeline.json` sets `stages.validate.enabled: true` and has a
   `validation` block (see README § Deployed Validation)
2. Validates pre-flight conditions (the checked-out branch is the feature's, implement and docs
   stages complete, clean working tree apart from `ignore_untracked` files,
   `gh` authenticated, validation generation provider is Claude, and this feature's fixtures
   present when `fixtures_dir` is set, unless `fixtures_guide` lets the stage draft them, after
   which it checks and commits them before choosing the commit to validate)
3. Pushes the feature branch (never forced) and finds or opens its **draft** PR against `main`,
   adding `Closes #N` when the spec came from an issue
4. Runs the project's `deploy_command`, which prints this commit's preview URL (and may write
   `$VALIDATION_RUN_DIR/allowed-origins` for other origins this deploy's browser needs) — inside the
   project's `lock_command`/`unlock_command`, when set, for a shared environment
5. Runs the project's `auth_command`, which writes a logged-in Playwright session file, then
   the optional `seed_command`, which creates data a browser can't (e.g. an inbound email)
6. Has a validation agent drive a recorded browser (Playwright MCP) through every acceptance
   scenario, success criterion and quickstart section, writing one verdict per scenario: a fresh
   agent per user story, then one for the criteria and quickstart. Each first checks the preview
   is fit to validate on; if not, the stage escalates "Validation Environment Not Ready"
7. Checks each group's verdicts deterministically (every scenario covered, recordings on disk),
   retrying that group's agent once if they are incomplete
8. Has an operator agent, one per scenario group, settle what the browser left BLOCKED with a
   guarded shell (logs, the database, queues, invoking a job, CI), keeping only verdicts backed
   by a transcript of its commands. A hook refuses repository changes, deploys and
   `operator_forbidden` commands; a repository change escalates
9. Posts the report as a PR comment (once per commit)
10. With `fix_rounds` set and the PR still a draft, has a fix agent diagnose each FAIL, reproduce
   it in a failing test and fix it, posts the diagnosis, and validates the new commit
11. Prints the manual checks, what only the user can do, as one numbered list of steps and
   expected results. All PASS apart from those: writes `ch-6-validate-auto-complete` for this
   commit. Any FAIL/BLOCKED left: writes `specs/$FEATURE/ch-6-validate-escalation.md` and exits
   non-zero

Everything the stage writes is gitignored and local: recordings and the report live in
`specs/$FEATURE/validation/<sha12>/`. Re-running on an already-validated commit is a no-op; a new
commit carries forward the last validated commit's PASS verdicts and validates the rest, unless
`spec.md` or `quickstart.md` changed. Pass `--full` to validate every scenario.

---

## What this skill does not do

- Does not merge, and commits only fixtures and, with `fix_rounds` set, fix-loop commits
- Does not mark the PR ready for review — a human does that after watching the recordings
- Does not upload recordings anywhere — the PR comment lists their local paths

## When it stops

When the script exits non-zero (a WAITING stop or an escalation), it prints what to fix.
While fixing it up, decide anything cheap to change later yourself (a setting or environment
variable's value, a threshold, limit or timeout, copy, a name, a default) and record each
choice as a bullet in `specs/$FEATURE/assumptions.md`; it is listed for the user to confirm
at the end of the pipeline. Ask the user only about what would mean redoing work: technology,
the data model, security, privacy, tenancy, money, irreversible actions, production, and
amendments under Pending Human Approvals.

If the user asks you to validate what the stage left, do it the same way: check everything you
can yourself (dev and preview only, the test account's data, no code or repository changes),
and don't stop to ask on the way. Collect what only the user can do, each with exact steps and
the expected result, and give it to them as one list at the end.
