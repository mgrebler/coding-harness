#!/usr/bin/env python3
"""
.claude/agents/ch_3_test_auto.py

Agentic orchestrator for the automated test phase loop.
Writes failing tests for all [TEST] tasks in tasks.md, then runs the test critic and
test quality review in a two-gate feedback loop until both PASS or escalation.

Usage:
  python .claude/agents/ch_3_test_auto.py
  python .claude/agents/ch_3_test_auto.py --feature 015-job-description-rich-text

Requirements:
  pip install claude-agent-sdk

The script derives the feature from the current git branch if --feature
is not supplied, matching the behaviour of the speckit skills.

Loop structure:
  1. Test agent — writes failing tests for all unchecked [TEST] tasks in tasks.md, one
     `test: <TASKID> ...` commit each; the orchestrator then runs the project's test
     commands and kicks back any task whose tests don't fail (agent_common/red_state.py)
  2. Test critic — validates test files against test-principles.md, spec.md, and constitution.md
  3. Test quality review — validates assertion quality, test naming, and CI readiness
  Gates 2 and 3 must both PASS in the same iteration before the test phase is committed.
  If either gate FAILs: fix agent addresses violations in test files only, both gates re-run.
  Maximum 3 iterations before escalation.

Resume behaviour:
  Re-running after an interruption continues from the last incomplete step:
  - Result files act as idempotency markers: a gate is skipped if its result already exists
  - If the last critic result was FAIL, fix agent runs before the next critic
  - If critic PASS but quality review not yet run, resumes at the same iteration number
  - If the last quality review result was FAIL, fix agent runs before the next critic
  - Test agent is re-run only if unchecked [TEST] tasks remain in tasks.md
"""

import json
import re
import subprocess
import sys
from pathlib import Path

from ch_3_test_critic import build_test_critic_prompt
from ch_3_test_quality_critic import build_test_quality_review_prompt
from claude_agent_sdk import AgentDefinition

from agent_common import git, local_agent_loop, ollama, pipeline_status, red_state, task_groups
from agent_common.console import HUMAN_ACTION_EXIT_CODE, make_logger, setup_log_file
from agent_common.critic_loop import (
    claude_gate,
    confirm_review_existing,
    finish_if_already_passing,
    finish_stage,
    run_cli,
    run_two_gate_loop,
)
from agent_common.driving_agent import (
    ASSUME_CHEAP_CHOICES,
    FIX_AGENT_GIT_AND_EXTERNAL_SYSTEM_GUARDRAILS,
    HUMAN_REVIEW_ATTESTATION_GUARDRAIL,
)
from agent_common.files import (
    feature_constitution,
    read_file,
    read_memory,
    require_spec_files,
)
from agent_common.followup import record_non_blocking_concerns
from agent_common.preflight_checks import oversized_committed_files, unchecked_task_lines
from agent_common.project_conventions import looks_like_test_file
from agent_common.resume_state import (
    apply_escalation_review,
    find_two_gate_resume_state,
    next_iteration,
)

AGENT_NAME = "ch-3-test-auto"
UNDELIVERABLE_FILENAME = "test-undeliverable.md"
_TASK_ID_RE = re.compile(r"\bT\d+\b")
CRITIC_RESULT_PREFIX = "ch-3-test-critic-result"
TEST_QUALITY_RESULT_PREFIX = "ch-3-test-quality-review-result"
RED_STATE_MARKER = "ch-3-red-state-verified"
log = make_logger(AGENT_NAME)


def preflight(spec_dir: Path, feature: str):
    require_spec_files(log, spec_dir, "spec.md", "plan.md", "tasks.md")

    tasks_content = (spec_dir / "tasks.md").read_text(encoding="utf-8")
    test_tasks_done = not unchecked_task_lines(tasks_content, tag="[TEST]", exclude_tag="[MANUAL]")
    has_test_tasks = any("[TEST]" in line for line in tasks_content.splitlines())

    if not has_test_tasks:
        log("WARNING: No [TEST] tasks found in tasks.md. Is the task format correct?")

    if test_tasks_done:
        confirm_review_existing(log, AGENT_NAME, spec_dir, CRITIC_RESULT_PREFIX, "All [TEST] tasks")


def test_agent_definition(
    constitution: str,
    spec: str,
    plan: str,
    tasks: str,
    test_principles: str,
    feature: str,
    model: str | None = None,
) -> AgentDefinition:
    return AgentDefinition(
        description="Writes failing tests for the unchecked [TEST] tasks it is given.",
        model=model,
        prompt=f"""You are the Test Agent for a spec-kit project.

Your sole function is to write failing tests for the unchecked [TEST] tasks your instructions name.

For each of those [TEST] tasks:
1. Read test-principles.md carefully — every test must conform to these principles
1a. Enumerate every bullet under spec.md's Edge Cases section and every spec.md Acceptance
    Scenario relevant to this task's behaviour. Note in the task's write-up (commit message
    or a comment near the test) which of those this task's tests close — this gives the
    critic a structural list to check coverage against instead of inferring gaps.
2. Write the failing test file(s) for this behaviour only — NO implementation code
3. Run the test suite targeting the new file to confirm it FAILS for the expected reason:
   - Acceptable failures: assertion failure, "not found" / "not implemented" error
   - Unacceptable failures: syntax errors in the test file itself (fix these first)
   - If a test passes immediately without any implementation, flag it — do NOT record it as red
4. Mark the [TEST] task as [x] in tasks.md
5. Commit: git add <test file> specs/{feature}/tasks.md
           git commit -m "test: <TASKID> write failing tests for <description>"
   One commit per task, its id in the subject: the orchestrator runs the project's tests
   afterwards and checks that each task's test files fail. A test your constitution lets
   pass from the start (a regression-guard exception) says
   "Regression-guard exception: <why>" in its commit message body.

If a [TEST] task cannot be written as a failing test before implementation — it needs the
finished implementation, a deploy, a live service or an evaluation run — leave it unchecked
and add a line `- <TASKID>: <why>` to specs/{feature}/{UNDELIVERABLE_FILENAME}. Do not
retag it; a human decides.

Do NOT touch [IMPL] tasks. Do NOT write any implementation code. Do NOT modify
any of the source (non-test) directories declared under the constitution's
"Test file location" bullets (§5, Test-Driven Development).

Inputs already loaded for you (this project's constitution.md is human-customized, so any
section number referenced above/below may not match — locate the section by heading text instead):

--- CONSTITUTION ---
{constitution}

--- SPEC ---
{spec}

--- PLAN ---
{plan}

--- TASKS ---
{tasks}

--- TEST PRINCIPLES ---
{test_principles}

Key rules:
- Read test-principles.md fully before writing any test
- Cover every spec.md Edge Case bullet and Acceptance Scenario relevant to the task at
  hand, not just the happy path plus one error case
- Run tests using the commands declared in the constitution's CI Requirements section (§12), targeting the new file
- Use only the test libraries in the constitution's Stack Constraints section (§2) — no other test libraries
- Test names must describe behaviour, not implementation details
- No shared mutable state between test cases
- A [TEST] task that updates an existing test: change only the cases it names so they assert
  the new behaviour, and confirm they now fail against the current code, like any new test
- Do not stop until every [TEST] task your instructions name is marked [x] in tasks.md
{ASSUME_CHEAP_CHOICES}
{HUMAN_REVIEW_ATTESTATION_GUARDRAIL}
""",
        tools=["Read", "Write", "Edit", "Bash", "Glob", "Grep"],
    )


def test_fix_agent_definition(
    constitution: str,
    spec: str,
    plan: str,
    tasks: str,
    test_principles: str,
    violations: list,
    model: str | None = None,
) -> AgentDefinition:
    return AgentDefinition(
        description="Fixes specific test violations found by the test critic.",
        model=model,
        prompt=f"""You are the Test Fix Agent for a spec-kit project.

Your sole function is to fix the specific violations listed below in the test files.
Fix ONLY test files. Do NOT touch implementation (non-test) files, per the source
directories declared under the constitution's "Test file location" bullets (§5, Test-Driven Development).
Do not add features. Do not change test assertions that are not part of a listed violation.

--- VIOLATIONS TO FIX ---
{json.dumps(violations, indent=2)}

--- CONSTITUTION --- (this project's constitution.md is human-customized, so any section
number referenced above/below may not match — locate the section by heading text instead)
{constitution}

--- SPEC ---
{spec}

--- PLAN ---
{plan}

--- TASKS ---
{tasks}

--- TEST PRINCIPLES ---
{test_principles}

Key rules:
- Read the file at each violation's location before modifying it
- Apply the minimum change that addresses the violation
- After all fixes, re-run the affected test files to confirm they still fail for the expected reason
- Commit fixed files: git add <test files> && git commit -m "fix: address test critic violations"
- Do not stop until every violation in the list is addressed and committed

{FIX_AGENT_GIT_AND_EXTERNAL_SYSTEM_GUARDRAILS}
""",
        tools=["Read", "Write", "Edit", "Bash", "Glob", "Grep"],
    )


def _red_state_current(spec_dir: Path) -> bool:
    """True if the red-state check passed and no test file has changed since."""
    marker = spec_dir / RED_STATE_MARKER
    if not marker.exists():
        return False
    changed = subprocess.run(
        ["git", "diff", "--name-only", marker.read_text(encoding="utf-8").strip()],
        capture_output=True,
        text=True,
    )
    return changed.returncode == 0 and not any(
        looks_like_test_file(p) for p in changed.stdout.splitlines()
    )


def _check_red_state(feature: str, spec_dir: Path) -> list[str]:
    """Run the project's tests and return each [TEST] task whose tests don't
    fail. Stops for a human when the run failed on its environment."""
    tasks = read_file(spec_dir / "tasks.md")
    task_ids = red_state.checked_test_tasks(tasks)
    pipeline_status.step("checking red state")
    result = red_state.check(task_ids, git.branch_base(), log)
    if result.environment_failure:
        log("WAITING: the test run failed on its environment, not the tests:")
        log(f"  {result.environment_failure}")
        log("Start the missing service or free the disk, then re-run this script.")
        sys.exit(HUMAN_ACTION_EXIT_CODE)
    if result.skipped:
        record_non_blocking_concerns(
            spec_dir,
            feature,
            "red state",
            0,
            [
                {
                    "title": "Red state was not checked",
                    "severity": "High",
                    "location": "constitution.md CI Requirements",
                    "finding": "No test command was found in constitution.md or README.md, so "
                    "nothing confirmed the [TEST] tasks' tests fail before implementation.",
                }
            ],
        )
    if not result.problems:
        (spec_dir / RED_STATE_MARKER).write_text(git.head_commit() + "\n", encoding="utf-8")
    return result.problems


async def _run_red_state_gate(
    feature: str,
    spec_dir: Path,
    constitution: str,
    spec: str,
    plan: str,
    test_principles: str,
) -> None:
    """Confirm each [TEST] task's tests fail, by running them, before the
    critic loop; kick a task whose tests don't fail back to the test agent (up
    to 2 attempts), then stop for a human."""
    if _red_state_current(spec_dir):
        log("Red state already confirmed and no test file has changed since — skipping.")
        return
    max_attempts = 2
    for attempt in range(1, max_attempts + 1):
        problems = _check_red_state(feature, spec_dir)
        if not problems:
            return
        problem_lines = "\n".join(f"- {p}" for p in problems)
        log(
            f"Red-state check: {len(problems)} task(s) whose tests don't fail "
            f"(attempt {attempt}/{max_attempts}) — kicking back to the test agent:\n{problem_lines}"
        )
        pipeline_status.step("fixing red state", attempt, max_attempts)
        tasks = read_file(spec_dir / "tasks.md")
        await local_agent_loop.run_agent(
            log,
            "test",
            "test-agent",
            lambda model, tasks=tasks: test_agent_definition(
                constitution, spec, plan, tasks, test_principles, feature, model=model
            ),
            f"Running the project's test commands showed these [TEST] tasks for feature "
            f"{feature} don't have a failing test:\n\n{problem_lines}\n\n"
            "For each one, make its tests fail for the expected reason against the current "
            "code (an assertion, or the not-yet-written module missing), or commit them as "
            "`test: <TASKID> ...` if they aren't committed yet. A test that passes already "
            "doesn't test the new behaviour. Do not write implementation code.",
        )
    _stop_on_red_state(_check_red_state(feature, spec_dir))


def _stop_on_red_state(problems: list[str]) -> None:
    if not problems:
        return
    log("FAIL: these [TEST] tasks' tests don't fail before implementation:")
    for problem in problems:
        log(f"  {problem}")
    log("Make each one fail for the expected reason, commit it, and re-run this script.")
    sys.exit(1)


async def _run_test_agent_if_needed(
    feature: str,
    spec_dir: Path,
    tasks: str,
    constitution: str,
    spec: str,
    plan: str,
    test_principles: str,
) -> str:
    """Run the test-writing agent over the unchecked [TEST] tasks a group at a
    time (task_groups), each group with a second attempt if it makes no
    progress; tasks the agent declares undeliverable drop out. Returns the
    current tasks.md content. Exits the process if [TEST] tasks remain
    unchecked after that, rather than proceeding into a critic loop that's
    guaranteed to fail on missing work."""
    if not unchecked_task_lines(tasks, tag="[TEST]", exclude_tag="[MANUAL]"):
        log("All [TEST] tasks already checked off — skipping test agent.")
        return tasks
    # A human has acted on any earlier declaration (retagged or reworded the task).
    (spec_dir / UNDELIVERABLE_FILENAME).unlink(missing_ok=True)

    def pending(tasks: str) -> list[str]:
        # 072's second attempt re-read the same tasks and declined them again.
        declared = _declared_undeliverable(spec_dir)
        return [
            line
            for line in unchecked_task_lines(tasks, tag="[TEST]", exclude_tag="[MANUAL]")
            if _TASK_ID_RE.search(line).group() not in declared
        ]

    async def run_group(tasks: str, brief: str) -> None:
        await local_agent_loop.run_agent(
            log,
            "test",
            "test-agent",
            lambda model: test_agent_definition(
                constitution, spec, plan, tasks, test_principles, feature, model=model
            ),
            f"Write failing tests for [TEST] tasks in specs/{feature}/tasks.md. No "
            f"implementation code. Confirm each test fails for the expected reason. Mark each "
            f"[TEST] task [x] in tasks.md and commit it as `test: <TASKID> ...`.\n\n{brief}",
        )

    tasks = await task_groups.run_in_groups(
        log, feature, spec_dir, "writing tests", pending, run_group
    )
    unchecked = unchecked_task_lines(tasks, tag="[TEST]", exclude_tag="[MANUAL]")
    if not unchecked:
        return tasks
    for line in unchecked:
        log(f"  {line.strip()[:120]}")
    for reason in task_groups.stuck_reasons(spec_dir, unchecked):
        log(f"  noted: {reason}")
    if _declared_undeliverable(spec_dir):
        log(
            f"WAITING: the test agent says the task(s) below can't be written as failing tests "
            f"before implementation (specs/{feature}/{UNDELIVERABLE_FILENAME}). Retag each one "
            "in tasks.md: [MANUAL] for out-of-repo work, [IMPL] for work the implement stage "
            "does, or reword it as a test the test stage can write. Then re-run."
        )
        for reason in _read_undeliverable(spec_dir):
            log(f"  {reason}")
        sys.exit(HUMAN_ACTION_EXIT_CODE)
    log(
        "FAIL: test agent did not complete the [TEST] tasks above. Proceeding to the critic "
        "loop would only fail on the missing work — aborting instead. Re-run this script to "
        "resume from the remaining unchecked [TEST] tasks."
    )
    sys.exit(1)


def _read_undeliverable(spec_dir: Path) -> list[str]:
    path = spec_dir / UNDELIVERABLE_FILENAME
    if not path.exists():
        return []
    return [line.strip() for line in read_file(path).splitlines() if line.strip()]


def _declared_undeliverable(spec_dir: Path) -> set[str]:
    """The ids of the tasks the test agent declared undeliverable."""
    return set(_TASK_ID_RE.findall("\n".join(_read_undeliverable(spec_dir))))


async def run(feature: str):
    spec_dir = Path(f"specs/{feature}")
    setup_log_file(spec_dir / f"{AGENT_NAME}.log")
    log(f"Starting ch-3-test-auto for feature: {feature}")

    if not ollama.is_stage_enabled("test"):
        log(
            "Test stage is disabled via .specify/pipeline.json (stages.test.enabled=false) "
            "— nothing to do."
        )
        return

    preflight(spec_dir, feature)

    constitution = feature_constitution(spec_dir)
    agents_constitution = ollama.agent_constitution("test", spec_dir)
    spec = read_file(spec_dir / "spec.md")
    plan = read_file(spec_dir / "plan.md")
    tasks = read_file(spec_dir / "tasks.md")

    test_principles = read_memory("test-principles")

    budget = apply_escalation_review(
        spec_dir, "ch-3-test-critic-escalation-review.md", CRITIC_RESULT_PREFIX, 3, log
    )

    tasks = await _run_test_agent_if_needed(
        feature, spec_dir, tasks, agents_constitution, spec, plan, test_principles
    )

    await _run_red_state_gate(feature, spec_dir, agents_constitution, spec, plan, test_principles)

    if finish_if_already_passing(
        log,
        spec_dir,
        AGENT_NAME,
        TEST_QUALITY_RESULT_PREFIX,
        "test quality review",
        "Test phase is ready for human review. No further action taken.",
        "after_test",
        "ch-3-test",
    ):
        return

    iteration = next_iteration(spec_dir, CRITIC_RESULT_PREFIX)
    resume_state = find_two_gate_resume_state(
        spec_dir, CRITIC_RESULT_PREFIX, TEST_QUALITY_RESULT_PREFIX, iteration
    )

    async def run_revision(pending_iter: int, pending_violations: list, pending_label: str) -> None:
        tasks_content = read_file(spec_dir / "tasks.md")
        log(
            f"Running fix agent for {pending_label} violations from iteration {pending_iter} "
            f"({len(pending_violations)} issue(s))..."
        )
        user_prompt = (
            f"Fix {pending_label} violations for feature {feature}. "
            f"Violations: {json.dumps(pending_violations)}"
        )
        await local_agent_loop.run_agent(
            log,
            "test",
            "test-fix-agent",
            lambda model: test_fix_agent_definition(
                agents_constitution,
                spec,
                plan,
                tasks_content,
                test_principles,
                pending_violations,
                model=model,
            ),
            user_prompt,
        )

    async def on_both_pass(quality_result: dict) -> None:
        if not _red_state_current(spec_dir):
            log("Test files changed since the red-state check — checking again...")
            _stop_on_red_state(_check_red_state(feature, spec_dir))
        oversized = oversized_committed_files()
        if oversized:
            log("FAIL: oversized file(s) committed on this branch — human review required.")
            for name, size in oversized:
                log(f"  {name} ({size / (1024 * 1024):.1f} MB)")
            log(
                "Remove or replace these files (e.g. `git rm` + amend, or a follow-up commit) "
                "before this stage can be marked complete."
            )
            sys.exit(1)
        finish_stage(
            log,
            spec_dir,
            AGENT_NAME,
            "after_test",
            "ch-3-test",
            "Test phase complete. Implementation may now begin.",
        )

    await run_two_gate_loop(
        log,
        spec_dir,
        feature,
        budget,
        gate1=claude_gate(
            feature=feature,
            result_prefix=CRITIC_RESULT_PREFIX,
            script_name="ch_3_test_critic.py",
            critic_type="test",
            label="test critic",
            summary_style="violations",
            agent_name="test-critic",
            description="Validates test files against test-principles.md, spec.md, and "
            "constitution.md.",
            task=f"Validate the test files for feature {feature}.",
            prompt=lambda iteration, violations_block, output_instructions: (
                build_test_critic_prompt(
                    constitution,
                    spec,
                    plan,
                    read_file(spec_dir / "tasks.md"),
                    test_principles,
                    iteration,
                    violations_block=violations_block,
                    output_instructions=output_instructions,
                )
            ),
            context=lambda: [
                ("CONSTITUTION", constitution),
                ("SPEC", spec),
                ("PLAN", plan),
                ("TASKS", read_file(spec_dir / "tasks.md")),
                ("TEST PRINCIPLES", test_principles),
            ],
        ),
        gate2=claude_gate(
            feature=feature,
            result_prefix=TEST_QUALITY_RESULT_PREFIX,
            script_name="ch_3_test_quality_critic.py",
            critic_type="test-quality-review",
            label="test quality review",
            summary_style="confidence",
            agent_name="test-quality-review",
            description="Reviews test files for assertion quality, test naming, and CI readiness.",
            task=f"Review the test files for feature {feature} for test quality "
            "(assertion quality, naming, CI readiness).",
            violations_context="test quality issues (already addressed by the test agent)",
            prompt=lambda iteration, violations_block, output_instructions: (
                build_test_quality_review_prompt(
                    constitution,
                    spec,
                    plan,
                    read_file(spec_dir / "tasks.md"),
                    test_principles,
                    iteration,
                    violations_block=violations_block,
                    output_instructions=output_instructions,
                )
            ),
            context=lambda: [
                ("CONSTITUTION", constitution),
                ("SPEC", spec),
                ("PLAN", plan),
                ("TASKS", read_file(spec_dir / "tasks.md")),
                ("TEST PRINCIPLES", test_principles),
            ],
        ),
        resume_state=resume_state,
        run_revision=run_revision,
        on_both_pass=on_both_pass,
        escalation_kwargs={
            "escalation_filename": "ch-3-test-critic-escalation.md",
            "log_description": "test phase failed review",
            "review_history_prefixes": [
                (CRITIC_RESULT_PREFIX, "Test Critic"),
                (TEST_QUALITY_RESULT_PREFIX, "Test Quality Review"),
            ],
            "title": "Test Review Escalation",
            "summary": (
                "The automated test review loop exhausted its iteration limit without producing\n"
                "test files that passed both the test critic and the test quality review. Human\n"
                "review is required to resolve the outstanding violations before implementation\n"
                "can begin."
            ),
            "required_action": (
                "1. Review the violations above.\n"
                "2. Fix the BLOCKING violations manually in the test files.\n"
                "3. Re-run `python .claude/agents/ch_3_test_auto.py` to restart the automated loop,\n"
                "   or run `/ch-3-test-critic` and `/ch-3-test-quality-review` manually to verify your fixes.\n"
                "4. Once both gates pass, run `/ch-4-implement-auto` to start implementation."
            ),
        },
    )


if __name__ == "__main__":
    run_cli(AGENT_NAME, "Test phase auto-orchestrator", run)
