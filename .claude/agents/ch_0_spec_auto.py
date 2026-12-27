#!/usr/bin/env python3
"""
.claude/agents/ch_0_spec_auto.py

Agentic orchestrator for the spec review loop: an independent critic reviews
spec.md, and a fix agent revises it, until the critic passes. Run as the last
step of /ch-specify, by hand via /ch-0-spec-auto, or as stage 0 of
ch_plan_to_implement_auto.py.

Usage:
  python .claude/agents/ch_0_spec_auto.py
  python .claude/agents/ch_0_spec_auto.py --feature 013-job-list-sort-filter
  python .claude/agents/ch_0_spec_auto.py --again    # review an already-reviewed spec again

Decisions stay with a human: when fixing a finding needs a product decision,
the fix agent writes a [NEEDS CLARIFICATION: ...] marker instead of choosing.
A passing review that leaves markers writes them to ch-0-spec-questions.md and
exits with HUMAN_ACTION_EXIT_CODE; re-running once they are answered reviews
the spec again. The stage is complete (ch-0-spec-auto-complete) only when the
critic passes a spec with no markers. Nothing is committed: the spec is still
uncommitted at this point, and ch-1-plan-auto's commit takes it.
"""

import json
import re
import sys
from pathlib import Path

from ch_0_spec_critic import build_spec_critic_prompt
from claude_agent_sdk import AgentDefinition

from agent_common import local_agent_loop, ollama
from agent_common.console import HUMAN_ACTION_EXIT_CODE, make_logger, setup_log_file
from agent_common.critic_loop import claude_gate, run_cli, run_single_gate_loop
from agent_common.driving_agent import HUMAN_REVIEW_ATTESTATION_GUARDRAIL
from agent_common.files import (
    CONSTITUTION_PATH,
    format_directory_tree,
    read_directory_tree,
    read_file,
    read_memory,
    require_spec_files,
    write_file,
)
from agent_common.resume_state import (
    apply_escalation_review,
    clear_stage_complete,
    load_prior_violations,
    next_iteration,
    read_result,
    stage_is_complete,
    write_stage_complete,
)
from agent_common.validation_report import POST_LAUNCH_TAG

AGENT_NAME = "ch-0-spec-auto"
STAGE = "ch-0-spec"
RESULT_PREFIX = "ch-0-spec-critic-result"
QUESTIONS_FILENAME = "ch-0-spec-questions.md"
MAX_ITERATIONS = 3
MAX_MARKERS = 3
log = make_logger(AGENT_NAME)

_MARKER_RE = re.compile(r"\[NEEDS CLARIFICATION:\s*(.*?)\]", re.DOTALL)


def open_questions(spec: str) -> list[str]:
    return [" ".join(m.split()) for m in _MARKER_RE.findall(spec)]


def write_questions(spec_dir: Path, questions: list[str]) -> Path:
    path = spec_dir / QUESTIONS_FILENAME
    lines = [
        "# Open spec questions",
        "",
        f"The spec review passed, but spec.md still asks {len(questions)} question(s) only a",
        "human can answer. Replace each `[NEEDS CLARIFICATION: ...]` marker in spec.md with",
        "the answer, then re-run the spec review.",
        "",
        *(f"{i}. {q}" for i, q in enumerate(questions, 1)),
        "",
    ]
    write_file(path, "\n".join(lines))
    return path


def latest_result_passed(spec_dir: Path, iteration: int) -> bool:
    if iteration <= 1:
        return False
    try:
        return read_result(spec_dir, RESULT_PREFIX, iteration - 1).get("status") == "PASS"
    except (json.JSONDecodeError, OSError):
        return False


def spec_agent_definition(
    constitution: str, product_context: str, spec_path: Path, model: str | None = None
) -> AgentDefinition:
    return AgentDefinition(
        description="Revises spec.md to resolve spec critic violations.",
        model=model,
        prompt=f"""You are the Spec Revision Agent for a spec-kit project.

Your sole function is to revise {spec_path} so it resolves the spec critic's violations. You
edit that one file and nothing else. docs/ describes the product's currently shipped behaviour;
read the parts relevant to a violation before fixing it.

Inputs already loaded for you:

--- CONSTITUTION ---
{constitution}

--- PRODUCT CONTEXT ---
{product_context}

How to fix:
- Keep the spec about WHAT users need and WHY: no languages, frameworks, tables or code.
- Keep every section heading and every story/scenario/FR/SC id; renumber nothing.
- A success criterion that can only be measured after launch gets the tag `{POST_LAUNCH_TAG}`
  at the end of its line rather than being deleted.
- A scenario relying on data sets it up in its Given step instead of assuming seed values.
- When a detail is cheap to change later (a threshold, a timeout, copy, a name, a default),
  pick the sensible value and record it in the spec's Assumptions section.
- When fixing a violation needs a product decision (which of two readings is meant, whether
  something is in scope, who may do what, what data is kept), do NOT choose. Write
  `[NEEDS CLARIFICATION: <the question, with the options you see>]` at that spot. At most
  {MAX_MARKERS} markers may exist in the spec in total; keep the most consequential (scope, then
  security/privacy, then user experience) and decide the rest with a sensible default recorded
  under Assumptions.
- Never answer or remove an existing `[NEEDS CLARIFICATION: ...]` marker: a human answers those.

{HUMAN_REVIEW_ATTESTATION_GUARDRAIL}
""",
        tools=["Read", "Edit", "Glob", "Grep"],
    )


async def run(feature: str, again: bool = False):
    spec_dir = Path(f"specs/{feature}")
    setup_log_file(spec_dir / f"{AGENT_NAME}.log")
    log(f"Starting ch-0-spec-auto for feature: {feature}")

    if not ollama.is_stage_enabled("spec"):
        log(
            "Spec review is disabled via .specify/pipeline.json (stages.spec.enabled=false) "
            "— nothing to do."
        )
        return

    require_spec_files(log, spec_dir, "spec.md")
    spec_path = spec_dir / "spec.md"

    if again:
        clear_stage_complete(spec_dir, STAGE)
    if stage_is_complete(spec_dir, STAGE):
        log("Spec review already passed. Use --again to review the spec again.")
        return
    # A feature planned before this stage existed: reviewing (and so revising)
    # its spec now would leave the plan built from a different spec.
    if (spec_dir / "plan.md").exists() and not again:
        log("plan.md already exists — skipping spec review. Use --again to review anyway.")
        return

    iteration = next_iteration(spec_dir, RESULT_PREFIX)
    fresh_review = again or latest_result_passed(spec_dir, iteration)
    questions = open_questions(read_file(spec_path))
    if fresh_review and not again and questions:
        _wait_for_answers(spec_dir, questions)

    budget = apply_escalation_review(
        spec_dir, "ch-0-spec-critic-escalation-review.md", RESULT_PREFIX, MAX_ITERATIONS, log
    )
    if fresh_review:
        log(f"Reviewing spec.md again (iteration {iteration}).")
        budget = budget._replace(
            max_iterations=max(budget.max_iterations, iteration + MAX_ITERATIONS - 1)
        )
        violations = None
    else:
        violations = load_prior_violations(spec_dir, RESULT_PREFIX, iteration)

    constitution = read_file(CONSTITUTION_PATH)
    product_context = read_memory("product-context")
    agent_constitution = ollama.agent_constitution("spec")

    async def run_fix(pending_iter: int, pending_violations: list) -> None:
        log(
            f"Running revision agent to address {len(pending_violations)} violation(s) "
            f"from iteration {pending_iter}..."
        )
        user_prompt = (
            f"Revise {spec_path} for feature {feature} to fix spec critic violations. "
            f"Violations to address: {json.dumps(pending_violations)}"
        )
        await local_agent_loop.run_agent(
            log,
            "spec",
            "spec-agent",
            lambda model: spec_agent_definition(
                agent_constitution, product_context, spec_path, model=model
            ),
            user_prompt,
        )

    async def on_pass(result: dict) -> None:
        remaining = open_questions(read_file(spec_path))
        if remaining:
            _wait_for_answers(spec_dir, remaining)
        write_stage_complete(spec_dir, STAGE)
        log("Spec review passed. The spec is ready for planning.")

    await run_single_gate_loop(
        log,
        spec_dir,
        feature,
        budget,
        gate=claude_gate(
            feature=feature,
            result_prefix=RESULT_PREFIX,
            script_name="ch_0_spec_critic.py",
            critic_type="spec",
            label="spec critic",
            summary_style="violations",
            agent_name="spec-critic",
            description="Reviews spec.md for contradictions, ambiguity, unverifiable "
            "criteria and conflicts with docs/. Returns structured JSON.",
            task=f"Review spec.md for feature {feature}.",
            violations_context="violations (already addressed by the revision agent)",
            prompt=lambda iteration, violations_block, output_instructions: (
                build_spec_critic_prompt(
                    constitution,
                    product_context,
                    format_directory_tree(
                        read_directory_tree(Path("docs")), "(docs/ not yet created)"
                    ),
                    read_file(spec_path),
                    iteration,
                    violations_block=violations_block,
                    output_instructions=output_instructions,
                )
            ),
            context=lambda: [
                ("CONSTITUTION", constitution),
                ("PRODUCT CONTEXT", product_context),
                ("SPEC", read_file(spec_path)),
            ],
        ),
        resume_state=(iteration, violations),
        run_fix=run_fix,
        on_pass=on_pass,
        revised_artifact=spec_path,
        escalation_kwargs={
            "escalation_filename": "ch-0-spec-critic-escalation.md",
            "log_description": "spec.md failed critic review",
            "review_history_prefixes": [(RESULT_PREFIX, "Spec Critic")],
            "title": "Spec Critic Escalation",
            "summary": (
                "The automated spec review loop exhausted its iteration limit without a\n"
                "passing spec. Human review is required to resolve the outstanding violations\n"
                "before the feature is planned."
            ),
            "required_action": (
                "1. Review the violations above.\n"
                "2. Edit spec.md to address the BLOCKING violations, or waive them in the review file.\n"
                "3. Re-run `python .claude/agents/ch_0_spec_auto.py` to restart the review loop."
            ),
        },
    )


def _wait_for_answers(spec_dir: Path, questions: list[str]) -> None:
    path = write_questions(spec_dir, questions)
    log(f"WAITING: spec.md has {len(questions)} open question(s) for you — see {path}:")
    for i, q in enumerate(questions, 1):
        log(f"  {i}. {q}")
    log("Answer each in spec.md (replace its [NEEDS CLARIFICATION] marker), then re-run.")
    sys.exit(HUMAN_ACTION_EXIT_CODE)


if __name__ == "__main__":
    run_cli(
        AGENT_NAME,
        "Spec review auto-orchestrator",
        run,
        flags={"again": "Review spec.md again even if it already passed"},
    )
