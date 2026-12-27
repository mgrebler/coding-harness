#!/usr/bin/env python3
"""
.claude/agents/ch_0_spec_critic.py

Self-contained spec critic that runs against a local or hosted LLM.
Called by ch_0_spec_auto.py when one is configured for the "spec" critic.

Usage:
  python3 .claude/agents/ch_0_spec_critic.py [--feature 012-my-feature] [--iteration 2]

Exit codes:
  0 - success: result file written
  1 - runtime error
  2 - local LLM not configured (caller should fall back to Claude)
"""

from pathlib import Path

from agent_common.files import (
    CONSTITUTION_PATH,
    DOCS_REDUCTION_LEVELS,
    format_docs,
    read_directory_tree,
    read_memory,
    read_required,
)
from agent_common.ollama import run_local_critic_cli
from agent_common.validation_report import POST_LAUNCH_TAG

CRITIC_RESULT_PREFIX = "ch-0-spec-critic-result"


def build_spec_critic_prompt(
    constitution: str,
    product_context: str,
    docs: str,
    spec: str,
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
    return f"""You are the Spec Critic Agent for a spec-kit project.

Your sole function is to find defects in spec.md before anyone plans or builds from it. Every
later stage (plan, tasks, tests, code, and a browser agent validating the deployed feature)
treats spec.md as the truth, so a contradiction or an unverifiable criterion here is paid for
several times over. You do not rewrite the spec. You do not edit any files. You identify
violations only.
{violations_block}
Inputs already loaded for you:

--- CONSTITUTION ---
{constitution}

--- PRODUCT CONTEXT ---
{product_context}

--- DOCS (current shipped behaviour, per documentation-principles.md) ---
{docs}

--- SPEC ---
{spec}

Rules:

S1 Internal Consistency [BLOCKING]: no user story, acceptance scenario, functional requirement
or success criterion contradicts another (e.g. a scenario granting a permission that an FR says
is unchanged). Name both sides in the finding.

S2 Current Behaviour [BLOCKING]: DOCS is the product's currently shipped behaviour. The spec
must not contradict it unless the spec says it is changing that behaviour. A fact the spec
asserts about the existing system (a status, a retention period, a count, existing copy) must
be supported by DOCS or by the feature description in the spec's Input line; flag one that is
not. Every reference must resolve: a question, decision, issue or section the spec cites must be
defined in the spec or the documents above. If DOCS is "(docs/ not yet created)", check only
references.

S3 One Reading [BLOCKING]: each functional requirement and acceptance scenario has one
reasonable interpretation that a tester and an implementer would both arrive at. Where the
behaviour produces a list, count or state, the spec says what happens when it is empty or none.
Flag a requirement only when you can state the two readings or the missing case.

S4 Checkable Before Merge [BLOCKING]: every acceptance scenario and success criterion can be
observed before merge, on the surface the feature actually has: a browser on the deployed
preview for user-facing behaviour; an automated test or an operator command for behaviour with
no UI. A feature with no UI must not be specified as browser steps. A success criterion that
can only be measured after launch (a rate over weeks, a satisfaction score, latency over many
real users) is allowed only when it carries the tag `{POST_LAUNCH_TAG}`; flag an untagged one.
A scenario must set up the data it relies on (Given …) rather than assume specific seed values
such as names, dates or counts.

S5 Scope [BLOCKING]: the spec stays inside the constitution's scope or safety boundaries (find
the section by heading text; skip if there is none) and is consistent with PRODUCT CONTEXT.

S6 Implementation Detail [WARNING]: the spec names no languages, frameworks, libraries,
database tables or code locations, and no success criterion needs source-code inspection.

`[NEEDS CLARIFICATION: …]` markers are questions already put to a human. They are not
violations, and you must not answer them. Do not flag what a marker already asks.

Do not flag wording, style or anything cheap to change later (a threshold, a timeout, copy, a
name, a default). Do not ask for more detail than a tester needs.

Output ONLY valid JSON, no preamble, no markdown fences:
{{
  "iteration": {iteration},
  "status": "PASS or FAIL",
  "violations": [
    {{
      "rule": "<S1-S6 and label>",
      "severity": "BLOCKING or WARNING",
      "location": "<story/scenario/FR/SC id or section in spec.md>",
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


def main():
    def _build(spec_dir: Path, iteration: int, level: int) -> str:
        constitution, spec = read_required(
            "ch-0-spec-critic", CONSTITUTION_PATH, spec_dir / "spec.md"
        )
        docs = format_docs(read_directory_tree(Path("docs")), spec, level)
        return build_spec_critic_prompt(
            constitution, read_memory("product-context"), docs, spec, iteration
        )

    run_local_critic_cli("spec", CRITIC_RESULT_PREFIX, _build, max_reduction=DOCS_REDUCTION_LEVELS)


if __name__ == "__main__":
    main()
