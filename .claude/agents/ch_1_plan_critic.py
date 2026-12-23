#!/usr/bin/env python3
"""
.claude/agents/ch_1_plan_critic.py

Self-contained plan critic that runs against a local Ollama LLM.
Called by ch-1-plan-critic/SKILL.md (human-in-the-loop) and
ch_1_plan_auto.py (automated path) when local LLM is configured.

Usage:
  python3 .claude/agents/ch_1_plan_critic.py [--feature 012-my-feature] [--iteration 2]

Exit codes:
  0 - success: result file written
  1 - runtime error
  2 - local LLM not configured (caller should fall back to Claude)
"""

from pathlib import Path

from agent_common.files import (
    CONSTITUTION_PATH,
    format_directory_outline,
    format_directory_tree,
    read_directory_tree,
    read_memory,
    read_plan_bundle,
    read_required,
)
from agent_common.ollama import run_local_critic_cli
from agent_common.preflight_checks import AMENDMENT_SPLIT_RULE, unlisted_stack_amendments

CRITIC_RESULT_PREFIX = "ch-1-plan-critic-result"


def _unlisted_stack_note(plan: str) -> str:
    unlisted = unlisted_stack_amendments(plan)
    if not unlisted:
        return ""
    return (
        "Pre-computed: the Stack Constraint Check marks these as needing an amendment while "
        "Pending Human Approvals lists nothing, a BLOCKING Approval Classification violation: "
        + "; ".join(unlisted)
        + "\n"
    )


def build_plan_critic_prompt(
    constitution: str,
    architecture: str,
    docs: str,
    spec: str,
    plan: str,
    iteration: int,
    violations_block: str = "",
    output_instructions: str = "",
) -> str:
    tail = (
        "- status is FAIL if any violation is BLOCKING\n"
        "- status is PASS only if zero BLOCKING violations"
    )
    if output_instructions:
        tail += f"\n{output_instructions}"
    return f"""You are the Plan Critic Agent for a spec-kit project.

Your sole function is to validate plan.md against constitution.md, architecture.md, and spec.md.
You do not suggest improvements. You do not rewrite sections. You do not edit any files. You identify violations only.
{violations_block}
Inputs already loaded for you:

--- CONSTITUTION ---
{constitution}

--- ARCHITECTURE ---
{architecture}

--- DOCS (current shipped behaviour, per documentation-principles.md) ---
{docs}

--- SPEC ---
{spec}

--- PLAN (current) ---
{plan}

Validate against ALL rules in the embedded CONSTITUTION and ARCHITECTURE documents above.
Those documents are the authoritative source for all project-specific constraints — stack,
layer separation, scope boundaries, CI requirements, status pipeline, TDD policy, and
architecture alignment. Read and apply every section in those documents.

For violations derived from the memory documents, use the section as the rule label,
e.g. "Constitution §2 — Stack Constraints", "Architecture §2 — Backend Layer Separation".

Documentation Consistency [BLOCKING]: DOCS above reflects the product's currently-shipped
behaviour (it is never aspirational and never lags behind what has shipped — see
documentation-principles.md's "Currency Over History"). Flag the plan ONLY when its
technical approach would contradict behaviour documented there for functionality that SPEC
does NOT declare as being changed by this feature. Do not flag anything SPEC already frames
as an intentional change — that is an acknowledged delta, not a contradiction. If DOCS is
"(docs/ not yet created)" or has nothing relevant to this feature, this rule is not_applicable.

Harness process checks (apply in addition to the above):

Traceability [BLOCKING]: plan references spec.md; every acceptance criterion in spec.md is
addressed; plan references data-model.md and contracts/ where applicable

Constitution Check Completeness [BLOCKING]: the plan's "Constitution Check" table must have
an explicit ✅/⚠️/N/A verdict AND a non-empty one-line justification for every `##` section
of the embedded CONSTITUTION above — a blank cell, an omitted row for one of its sections,
or a verdict with no justification is a violation. The
"Stack Constraint Check" table must list every dependency/framework/tool/external service
named anywhere in the plan and mark whether it appears in constitution §2 — a dependency
that is used in the plan (Technical Context, research.md references, contracts/) but absent
from both the plan's own stack table AND constitution §2, with no proposed amendment, is a
BLOCKING violation of Constitution §2 — Stack Constraints.

Approval Classification [BLOCKING]: plan.md sorts proposed governance changes into two
sections by this rule:
{AMENDMENT_SPLIT_RULE}
An amendment under "Amendments to Apply" that meets the Pending definition is a violation.
{_unlisted_stack_note(plan)}
TDD Policy scope note: a Constitution §4-style TDD Policy is satisfied at the PLAN stage if
plan.md acknowledges that tests precede implementation (e.g. a Constitution Check statement,
or an explicit note that [TEST] tasks will precede [IMPL] tasks) — do NOT flag a violation
merely because plan.md itself lacks a literal [TEST]/[IMPL] task-by-task breakdown; that
granular breakdown belongs in tasks.md, a later pipeline stage the plan critic does not
validate. tasks.md does not exist yet at this stage — never cite it, or the absence of
detail "in tasks.md," as grounds for a plan-stage violation; that absence is expected and
belongs in not_applicable, not violations. Only flag a TDD Policy violation if the plan
actively contradicts RED→GREEN→REFACTOR (e.g. proposes writing implementation before tests)
or omits any acknowledgment of the process entirely.

Output ONLY valid JSON, no preamble, no markdown fences:
{{
  "iteration": {iteration},
  "status": "PASS or FAIL",
  "violations": [
    {{
      "rule": "<section and label>",
      "severity": "BLOCKING or WARNING",
      "location": "<section in plan.md>",
      "finding": "<specific citable description>"
    }}
  ],
  "not_applicable": [
    {{
      "rule": "<rule label>",
      "reason": "<why not applicable>"
    }}
  ],
  "summary": "<one paragraph>"
}}

Rules:
{tail}"""


# The whole docs/ tree is what pushed 12 of 19 live-run plan prompts to
# 104k-147k tokens (sprognoggin's docs/ alone was ~87k). Level 1 keeps full text
# only for docs files the spec or plan cites and reduces the rest to headings;
# level 2 is headings only.
_DOCS_REDUCTION_LEVELS = 2


def format_docs(tree: dict[str, str], cited_in: str, level: int) -> str:
    empty = "(docs/ not yet created)"
    if level == 0:
        return format_directory_tree(tree, empty)
    cited = {path for path in tree if level == 1 and f"docs/{path}" in cited_in}
    return format_directory_outline(tree, cited, empty)


def main():
    def _build(spec_dir: Path, iteration: int, level: int) -> str:
        constitution, spec, _ = read_required(
            "ch-1-plan-critic", CONSTITUTION_PATH, spec_dir / "spec.md", spec_dir / "plan.md"
        )
        architecture = read_memory("architecture")
        plan = read_plan_bundle(spec_dir)
        docs = format_docs(read_directory_tree(Path("docs")), spec + plan, level)

        return build_plan_critic_prompt(constitution, architecture, docs, spec, plan, iteration)

    run_local_critic_cli("plan", CRITIC_RESULT_PREFIX, _build, max_reduction=_DOCS_REDUCTION_LEVELS)


if __name__ == "__main__":
    main()
