#!/usr/bin/env python3
"""
.claude/agents/ch_plan_to_implement_auto.py

Full-pipeline orchestrator: chains ch-0-spec-auto → ch-1-plan-auto → ch-2-tasks-auto → ch-3-test-auto →
ch-4-implement-auto → ch-5-docs-auto → ch-6-validate-auto for a feature branch without
stopping for review between stages. ch-6-validate-auto is opt-in and, when enabled, is
the only stage that pushes (the feature branch, never forced) and opens a draft PR.

Usage:
  python .claude/agents/ch_plan_to_implement_auto.py
  python .claude/agents/ch_plan_to_implement_auto.py --feature 016-my-feature

Requirements:
  pip install claude-agent-sdk   (needed by the sub-scripts, not this wrapper)

The script derives the feature from the current git branch if --feature is
not supplied.

Resume behaviour:
  Stage completion is tracked via the natural result files each sub-script
  produces:

  Spec stage done:      ch-0-spec-auto-complete (the review passed with no open
                        questions; skipped for a feature whose plan.md already exists)
  Plan stage done:      ch-1-plan-architecture-review-result-*.json with status PASS
  Tasks stage done:     ch-2-tasks-critic-result-*.json with status PASS
  Test stage done:      ch-3-test-quality-review-result-*.json with status PASS
  Implement stage done: ch-4-implement-code-quality-review-result-*.json with status PASS
  Docs stage done:      ch-5-docs-critic-result-*.json with status PASS
  Validate stage:       always delegated to ch_6_validate_auto.py, which resumes per
                        commit itself — a completion marker from an earlier commit
                        doesn't prove the current HEAD was validated.

  Each sub-script also has its own internal resume guards for mid-stage
  interruptions (e.g. a crash during critic iteration 2).

Relationship to manual (human-in-the-loop) workflow:
  Both workflows gate purely on these artifacts — there are no approval
  marker files or git hooks involved in either. The only difference is that
  the manual workflow runs one stage at a time so a human can review the
  artifact between stages, while this orchestrator runs them all in sequence
  unattended.

Pre-flight:
  - Must be on a feature branch (not main)
  - specs/<feature>/spec.md must exist
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

from agent_common.console import (
    HUMAN_ACTION_EXIT_CODE,
    USAGE_LIMIT_EXIT_CODE,
    make_logger,
    setup_log_file,
    stream_subprocess,
)
from agent_common.files import decisions_to_confirm, fix_up_guidance
from agent_common.git import get_feature_from_branch
from agent_common.ollama import check_providers, is_stage_enabled
from agent_common.resume_state import (
    find_passing_iteration,
    stage_is_complete,
)

AGENT_NAME = "ch-plan-to-implement-auto"
log = make_logger(AGENT_NAME)


class Stage(NamedTuple):
    number: int
    name: str
    passing_prefix: str | None
    toggleable: bool = False
    self_resuming: bool = False
    escalation_file: str | None = None

    @property
    def marker(self) -> str:
        return f"ch-{self.number}-{self.name}"

    @property
    def script(self) -> str:
        return f".claude/agents/ch_{self.number}_{self.name}_auto.py"

    @property
    def escalation(self) -> str:
        return self.escalation_file or f"ch-{self.number}-{self.name}-critic-escalation.md"


# implement has no passing_prefix: its on-both-pass path runs CI checks (and a
# possible CI-fix agent + commit-hygiene check) *after* the quality review
# passes and before finish_stage() — so a passing quality-review result does
# not by itself prove the stage finished. Only its completion marker does.
STAGES = (
    Stage(0, "spec", None, toggleable=True),
    Stage(1, "plan", "ch-1-plan-architecture-review-result"),
    Stage(2, "tasks", "ch-2-tasks-critic-result"),
    Stage(3, "test", "ch-3-test-quality-review-result", toggleable=True),
    Stage(4, "implement", None),
    Stage(5, "docs", "ch-5-docs-critic-result", toggleable=True),
    Stage(
        6,
        "validate",
        None,
        toggleable=True,
        self_resuming=True,
        escalation_file="ch-6-validate-escalation.md",
    ),
)
TOTAL_STAGES = STAGES[-1].number


def _run_stage(spec_dir: Path, feature: str, stage: Stage) -> None:
    label = f"Stage {stage.number}/{TOTAL_STAGES} ({stage.name})"
    skip_reason = _stage_skip_reason(stage.number, stage.name) if stage.toggleable else None
    if skip_reason:
        log(skip_reason)
    elif not stage.self_resuming and (
        stage_is_complete(spec_dir, stage.marker)
        or (
            stage.passing_prefix
            and find_passing_iteration(spec_dir, stage.passing_prefix) is not None
        )
    ):
        log(f"{label}: already complete — skipping.")
    else:
        log(f"{label}: running {stage.marker}-auto...")
        rc = stream_subprocess(["python", stage.script, "--feature", feature])
        _check_stage_result(rc, stage.number, stage.name, spec_dir / stage.escalation)


def get_current_branch() -> str:
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


_STOP_LINE_RE = re.compile(r"^\[ch-[\w-]+\] (?:FAIL|ABORTED|WAITING)\b")
_ERROR_LINE_RE = re.compile(r"^\[ch-[\w-]+\] ERROR\b")
_EXCEPTION_LINE_RE = re.compile(r"^[\w.]*(?:Error|Exception)\b.*")
_MAX_CAUSE_LINES = 15


def stage_failure_cause(stage_log: Path) -> list[str]:
    """The lines explaining why a stage's latest run stopped: its last FAIL/
    ABORTED/WAITING line and the logged lines after it, else its last ERROR
    line, else the exception it crashed with. 21 runs ended "No escalation file
    was written", leaving the human to dig through the raw log for this."""
    try:
        text = stage_log.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    run = text.rsplit("[run started", 1)[-1].splitlines()
    for pattern in (_STOP_LINE_RE, _ERROR_LINE_RE):
        starts = [i for i, line in enumerate(run) if pattern.match(line)]
        if starts:
            logged = [line for line in run[starts[-1] :] if line.startswith("[ch-")]
            return logged[:_MAX_CAUSE_LINES]
    return [line for line in run if _EXCEPTION_LINE_RE.match(line)][-1:]


def _check_stage_result(rc: int, stage_num: int, stage_name: str, escalation: Path) -> None:
    """
    Log the outcome of a stage subprocess and exit if it didn't pass. A usage-limit
    pause (USAGE_LIMIT_EXIT_CODE) is distinguished from a real failure — no
    escalation file exists to review in that case, so re-running later is the
    correct next step rather than reviewing an escalation doc. Some failures
    (a crash, a rejected commit, an off-schema gate result) write no escalation
    file, so it is only named when it exists — specs/087's log pointed at one
    that was never created.
    """
    if rc == USAGE_LIMIT_EXIT_CODE:
        log(
            f"Stage {stage_num}/{TOTAL_STAGES} ({stage_name}): PAUSED — hit a Claude usage/session "
            f"limit. Re-run this command once the limit resets; progress so far is preserved."
        )
        sys.exit(rc)
    stage_log = escalation.parent / f"ch-{stage_num}-{stage_name}-auto.log"
    if rc == HUMAN_ACTION_EXIT_CODE:
        log(f"Stage {stage_num}/{TOTAL_STAGES} ({stage_name}): WAITING for human action:")
        for line in stage_failure_cause(stage_log) or ["(see the stage log above)"]:
            log(f"  {line}")
        log("Re-run once done.")
        log(fix_up_guidance(escalation.parent))
        sys.exit(rc)
    if rc != 0:
        if escalation.exists():
            log(
                f"Stage {stage_num}/{TOTAL_STAGES} ({stage_name}): FAILED. Review {escalation.name} and re-run."
            )
        else:
            log(
                f"Stage {stage_num}/{TOTAL_STAGES} ({stage_name}): FAILED, no escalation file. Cause:"
            )
            for line in stage_failure_cause(stage_log) or [f"(not found — see {stage_log})"]:
                log(f"  {line}")
        sys.exit(1)
    log(f"Stage {stage_num}/{TOTAL_STAGES} ({stage_name}): PASSED.")


def _stage_skip_reason(stage_num: int, stage_key: str) -> str | None:
    """
    Return the log message for skipping stage_num because it's disabled via
    .specify/pipeline.json's "stages" toggle, or None if it's enabled (the
    default — a missing config file or an unconfigured stage key is always
    enabled). Pulled out as a small pure function, separate from the actual
    subprocess-spawning stage blocks in run(), purely so it's unit-testable
    without mocking stream_subprocess.
    """
    if is_stage_enabled(stage_key):
        return None
    return (
        f"Stage {stage_num}/{TOTAL_STAGES} ({stage_key}): disabled via "
        f".specify/pipeline.json — skipping."
    )


def run(feature: str):
    spec_dir = Path(f"specs/{feature}")
    setup_log_file(spec_dir / f"{AGENT_NAME}.log")

    branch = get_current_branch()
    if branch == "main":
        log("ERROR: Must be on a feature branch. Currently on main.")
        sys.exit(1)

    if not (spec_dir / "spec.md").exists():
        log(f"ERROR: {spec_dir}/spec.md not found. Run /speckit-specify first.")
        sys.exit(1)

    check_providers(log)
    log(f"Pipeline start — feature: {feature}, branch: {branch}")
    log("Stages: " + " → ".join(f"{stage.marker}-auto" for stage in STAGES))

    for stage in STAGES:
        _run_stage(spec_dir, feature, stage)

    log("Pipeline complete. All stages passed.")
    for line in decisions_to_confirm(spec_dir).splitlines():
        log(line)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Full plan-to-implement pipeline orchestrator")
    parser.add_argument(
        "--feature", help="Feature folder name (derived from git branch if omitted)"
    )
    args = parser.parse_args()

    feature = args.feature or get_feature_from_branch(AGENT_NAME)
    run(feature)
