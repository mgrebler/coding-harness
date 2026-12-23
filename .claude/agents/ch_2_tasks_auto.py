#!/usr/bin/env python3
"""
.claude/agents/ch_2_tasks_auto.py

Agentic orchestrator for automated task generation and critic loop.
Run manually via /ch-2-tasks-auto after reviewing the plan.
Runs independently of any Claude Code interactive session.

Usage:
  python .claude/agents/ch_2_tasks_auto.py
  python .claude/agents/ch_2_tasks_auto.py --feature 014-rich-text-formatting

Requirements:
  pip install claude-agent-sdk

The script derives the feature from the current git branch if --feature
is not supplied, matching the behaviour of the speckit skills.

Resume behaviour:
  Re-running after an interruption continues from the last incomplete step:
  - If tasks.md exists and no critic results exist, runs the critic on it (no regeneration)
  - If the last critic result was FAIL, re-runs the revision agent before the next critic
  - If a critic result was already PASS, exits immediately (no work to do)
"""

import json
import sys
from pathlib import Path

from ch_2_tasks_critic import build_tasks_critic_prompt, tasks_rules
from claude_agent_sdk import AgentDefinition

from agent_common import local_agent_loop, ollama, pipeline_status
from agent_common.console import HUMAN_ACTION_EXIT_CODE, make_logger, setup_log_file
from agent_common.critic_loop import (
    claude_gate,
    confirm_regenerate,
    finish_if_already_passing,
    finish_stage,
    run_cli,
    run_single_gate_loop,
)
from agent_common.driving_agent import (
    ASSUME_CHEAP_CHOICES,
    HUMAN_REVIEW_ATTESTATION_GUARDRAIL,
)
from agent_common.files import (
    CONSTITUTION_PATH,
    read_file,
    require_spec_files,
    with_accepted_amendments,
)
from agent_common.preflight_checks import (
    discard_accepted_format_findings,
    pending_human_approvals,
    task_format_violations,
    task_tag_grammar,
)
from agent_common.resume_state import (
    apply_escalation_review,
    load_prior_violations,
    next_iteration,
    read_result,
)

AGENT_NAME = "ch-2-tasks-auto"
RESULT_PREFIX = "ch-2-tasks-critic-result"
log = make_logger(AGENT_NAME)


def preflight(spec_dir: Path, feature: str) -> bool:
    """
    Returns True if tasks.md should be regenerated from scratch.
    Exits on unrecoverable conditions.
    """
    require_spec_files(log, spec_dir, "plan.md")

    pending = pending_human_approvals((spec_dir / "plan.md").read_text(encoding="utf-8"))
    if pending:
        log("WAITING: plan.md lists amendments that need human approval before tasks:")
        for item in pending:
            log(f"  {item}")
        log(
            "Apply (or reject) each one in .specify/memory/, replace the plan.md section's "
            "list with `None.`, then re-run."
        )
        sys.exit(HUMAN_ACTION_EXIT_CODE)

    return confirm_regenerate(log, AGENT_NAME, spec_dir, "tasks.md", RESULT_PREFIX)


def tasks_agent_definition(
    constitution: str,
    spec: str,
    plan: str,
    data_model: str,
    model: str | None = None,
    test_stage_enabled: bool = True,
) -> AgentDefinition:
    data_model_block = f"\n--- DATA MODEL ---\n{data_model}" if data_model else ""
    pairing_rule = (
        "- Every implementation task must have a paired test task (unit/component or e2e, "
        "per the project's approved test stack in the constitution's Stack Constraints section)\n"
        "- One [TEST]/[IMPL] pair per deliverable, as the constitution's Task Atomicity section "
        "defines it (e.g. one schema change, one API procedure, one UI component); a deliverable "
        "spanning backend and frontend is two pairs. Never fold several procedures or components "
        "into one pair"
        if test_stage_enabled
        else "- The test stage is disabled for this project (.specify/pipeline.json "
        "stages.test.enabled=false) — write plain [IMPL] tasks only. Do NOT create [TEST] "
        "tasks, and do NOT pair implementation tasks with a test task."
    )
    return AgentDefinition(
        description="Generates tasks.md for the current feature from plan.md, spec.md, and supporting artifacts.",
        model=model,
        prompt=f"""You are the Tasks Agent for a spec-kit project.

Your sole function is to produce a complete and valid tasks.md for the current feature.

You must follow the structure defined in the tasks template at .specify/templates/tasks-template.md.
Read that template first, then produce tasks.md.

Inputs already loaded for you:

--- CONSTITUTION ---
{constitution}

--- SPEC ---
{spec}

--- PLAN ---
{plan}
{data_model_block}

Key rules:
- Use .specify/scripts/bash/setup-plan.sh --json to get FEATURE_SPEC, IMPL_PLAN, SPECS_DIR, BRANCH
- Also read contracts/ and research.md from the spec directory if they exist
- Find the existing tests this feature will break: for every behaviour the plan changes or
  removes (UI copy, navigation, routes, enum or status values, API fields, defaults), grep the
  test directories named in the constitution's "Test file location" bullets for assertions
  that pin the old behaviour. For each affected test file, add a [TEST] task in the phase
  that makes the change, before its [IMPL] task: "Update <file>: <which cases, and what they
  must now assert>". The implement stage may not change a test case, so a test missed here
  costs it an extra update pass or a stop. Grep the code behind the validation commands in
  .specify/pipeline.json (sign-in checks, seeds) too, and give any of it that pins the old
  behaviour an [IMPL] task: 093's removed account menu broke the sign-in check
- Organise tasks by phase: Setup → Foundational → one phase per user story (in spec priority order) → Polish
- Every task must follow the checklist format: - [ ] T### [tags] Description — file/path
- Tag tasks by this grammar:
{task_tag_grammar(test_stage_enabled)}
{pairing_rule}
- Include a Checkpoint at the end of each phase with a concrete runnable verification command
- Write tasks.md to the correct specs/$FEATURE/ path
- Do not stop until tasks.md is written to disk
{ASSUME_CHEAP_CHOICES}
{HUMAN_REVIEW_ATTESTATION_GUARDRAIL}
""",
        tools=["Read", "Write", "Edit", "Bash", "Glob", "Grep"],
    )


def _earlier_findings(spec_dir: Path, before: int) -> list[dict]:
    findings = []
    for iteration in range(1, before):
        try:
            result = read_result(spec_dir, RESULT_PREFIX, iteration)
        except (OSError, ValueError):
            continue
        findings += [
            {"iteration": iteration, **{k: v.get(k) for k in ("rule", "location", "finding")}}
            for v in result.get("violations", [])
            if isinstance(v, dict) and v.get("severity") == "BLOCKING"
        ]
    return findings


async def _run_format_gate(
    feature: str,
    spec_dir: Path,
    constitution: str,
    spec: str,
    plan: str,
    data_model: str,
    test_stage_enabled: bool = True,
) -> None:
    """Deterministic §T5 pre-check: numbered lists and Txxx lines with a
    missing/misplaced checkbox are unambiguous regex-level violations that
    don't need an LLM critic round-trip to catch. Kick back to the tasks
    agent directly (up to 2 attempts) before entering the critic loop —
    this is a mechanical reformat, not a judgment call, so no violation
    reasoning is needed beyond quoting the offending lines."""
    max_attempts = 2
    for attempt in range(1, max_attempts + 1):
        tasks = read_file(spec_dir / "tasks.md")
        violations = task_format_violations(tasks)
        if not violations:
            return

        log(
            f"Deterministic §T5 format check found {len(violations)} violation(s) "
            f"(attempt {attempt}/{max_attempts}) — kicking back to tasks agent before critic loop..."
        )
        pipeline_status.step("fixing task format", attempt, max_attempts)
        user_prompt = (
            f"Reformat specs/{feature}/tasks.md to comply with the task format and tag rules "
            f"(see .specify/templates/tasks-template.md). Fix ONLY the lines below — do not change task content, order, "
            f"or numbering beyond what's needed to fix the format:\n\n" + "\n".join(violations)
        )
        await local_agent_loop.run_agent(
            log,
            "tasks",
            "tasks-agent",
            lambda model: tasks_agent_definition(
                constitution,
                spec,
                plan,
                data_model,
                model=model,
                test_stage_enabled=test_stage_enabled,
            ),
            user_prompt,
        )

    remaining = task_format_violations(read_file(spec_dir / "tasks.md"))
    if remaining:
        log(
            f"§T5 format check still finds {len(remaining)} violation(s) after "
            f"{max_attempts} attempts — proceeding to critic loop, which will report them formally."
        )


async def run(feature: str):
    spec_dir = Path(f"specs/{feature}")
    setup_log_file(spec_dir / f"{AGENT_NAME}.log")
    log(f"Starting ch-2-tasks-auto for feature: {feature}")

    force_regen = preflight(spec_dir, feature)

    constitution = with_accepted_amendments(read_file(CONSTITUTION_PATH), spec_dir)
    agents_constitution = ollama.agent_constitution("tasks", spec_dir)
    spec = read_file(spec_dir / "spec.md")
    plan = read_file(spec_dir / "plan.md")

    data_model_path = spec_dir / "data-model.md"
    data_model = read_file(data_model_path) if data_model_path.exists() else ""

    test_stage_enabled = ollama.is_stage_enabled("test")

    budget = apply_escalation_review(
        spec_dir, "ch-2-tasks-critic-escalation-review.md", RESULT_PREFIX, 3, log
    )

    if not (spec_dir / "tasks.md").exists() or force_regen:
        log("Running tasks agent...")
        pipeline_status.step("generating tasks")
        user_prompt = (
            f"Generate tasks.md for feature {feature}. Write it to specs/{feature}/tasks.md."
        )
        await local_agent_loop.run_agent(
            log,
            "tasks",
            "tasks-agent",
            lambda model: tasks_agent_definition(
                agents_constitution,
                spec,
                plan,
                data_model,
                model=model,
                test_stage_enabled=test_stage_enabled,
            ),
            user_prompt,
        )

        if not (spec_dir / "tasks.md").exists():
            log("ERROR: tasks agent did not produce tasks.md. Aborting.")
            sys.exit(1)

    await _run_format_gate(
        feature, spec_dir, agents_constitution, spec, plan, data_model, test_stage_enabled
    )

    if finish_if_already_passing(
        log,
        spec_dir,
        AGENT_NAME,
        RESULT_PREFIX,
        "tasks critic",
        "Tasks are ready for human review. No further action taken.",
        "after_tasks",
        "ch-2-tasks",
    ):
        return

    iteration = next_iteration(spec_dir, RESULT_PREFIX)
    violations = load_prior_violations(spec_dir, RESULT_PREFIX, iteration)

    async def run_fix(pending_iter: int, pending_violations: list) -> None:
        log(
            f"Running revision agent to address {len(pending_violations)} violation(s) from iteration {pending_iter}..."
        )
        user_prompt = (
            f"Revise tasks.md for feature {feature} to fix critic violations. "
            f"Violations to address: {json.dumps(pending_violations)} "
            f"Write updated tasks.md to specs/{feature}/tasks.md."
        )
        earlier = _earlier_findings(spec_dir, pending_iter)
        if earlier:
            # The critic has reversed its own tag demands (049, 031); seeing them
            # lets the agent hold to the grammar instead of undoing an earlier fix.
            user_prompt += (
                " Earlier iterations asked for the changes below, which are already applied. "
                "Don't undo one unless a violation above explicitly requires it; where they "
                "conflict, follow the tag grammar in your instructions. "
                f"Earlier findings: {json.dumps(earlier)}"
            )
        await local_agent_loop.run_agent(
            log,
            "tasks",
            "tasks-agent",
            lambda model: tasks_agent_definition(
                agents_constitution,
                spec,
                plan,
                data_model,
                model=model,
                test_stage_enabled=test_stage_enabled,
            ),
            user_prompt,
        )
        await _run_format_gate(
            feature, spec_dir, agents_constitution, spec, plan, data_model, test_stage_enabled
        )

    async def on_pass(result: dict) -> None:
        finish_stage(
            log,
            spec_dir,
            AGENT_NAME,
            "after_tasks",
            "ch-2-tasks",
            "Tasks are ready for human review. No further action taken.",
        )

    await run_single_gate_loop(
        log,
        spec_dir,
        feature,
        budget,
        revised_artifact=spec_dir / "tasks.md",
        gate=claude_gate(
            feature=feature,
            result_prefix=RESULT_PREFIX,
            script_name="ch_2_tasks_critic.py",
            critic_type="tasks",
            label="tasks critic",
            summary_style="violations",
            agent_name="tasks-critic",
            description="Validates tasks.md against plan.md, spec.md, and constitution.md. "
            "Returns structured JSON.",
            task=f"Validate tasks.md for feature {feature}.",
            violations_context="violations (already addressed by the tasks agent)",
            discard_findings=lambda result: discard_accepted_format_findings(
                result, read_file(spec_dir / "tasks.md")
            ),
            prompt=lambda iteration, violations_block, output_instructions: (
                build_tasks_critic_prompt(
                    constitution,
                    spec,
                    plan,
                    read_file(spec_dir / "tasks.md"),
                    iteration,
                    violations_block=violations_block,
                    output_instructions=output_instructions,
                    test_stage_enabled=test_stage_enabled,
                )
            ),
            context=lambda: [
                ("CONSTITUTION", constitution),
                ("SPEC", spec),
                ("PLAN", plan),
                ("TASKS (current)", read_file(spec_dir / "tasks.md")),
                (
                    "§T3 TEST/IMPL PAIRING STATUS",
                    "(test stage enabled for this project)"
                    if test_stage_enabled
                    else "(test stage DISABLED for this project — §T3 findings should flag any "
                    "[TEST] task or test-pairing requirement as BLOCKING, not require one)",
                ),
                (
                    "HARNESS §T RULES (the only valid §T rule labels)",
                    tasks_rules(test_stage_enabled),
                ),
            ],
        ),
        resume_state=(iteration, violations),
        run_fix=run_fix,
        on_pass=on_pass,
        escalation_kwargs={
            "escalation_filename": "ch-2-tasks-critic-escalation.md",
            "log_description": "tasks.md failed critic review",
            "review_history_prefixes": [(RESULT_PREFIX, "Tasks Critic")],
            "title": "Tasks Critic Escalation",
            "summary": (
                "The automated tasks-critic loop exhausted its iteration limit without producing\n"
                "a passing tasks.md. Human review is required to resolve the outstanding violations\n"
                "before task execution can proceed."
            ),
            "required_action": (
                f"1. Review the violations above.\n"
                f"2. Edit specs/{feature}/tasks.md manually to address the BLOCKING violations.\n"
                f"3. Re-run `python .claude/agents/ch_2_tasks_auto.py` to restart the automated loop,\n"
                f"   or run `/ch-2-tasks-critic` manually to verify your fixes."
            ),
        },
    )


if __name__ == "__main__":
    run_cli(AGENT_NAME, "Tasks auto-orchestrator", run)
