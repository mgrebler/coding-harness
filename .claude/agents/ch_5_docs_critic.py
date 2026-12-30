#!/usr/bin/env python3
"""
.claude/agents/ch_5_docs_critic.py

Self-contained docs critic that runs against a local Ollama LLM.
Called by ch_5_docs_auto.py when local LLM is configured for the "docs" critic.

Usage:
  python3 .claude/agents/ch_5_docs_critic.py [--feature 012-my-feature] [--iteration 2]

Exit codes:
  0 - success: result file written
  1 - runtime error
  2 - local LLM not configured (caller should fall back to Claude)
"""

from pathlib import Path

from agent_common.files import (
    MEMORY_DIR,
    format_directory_tree,
    read_changed_source_files,
    read_directory_tree,
    read_feature_files,
    read_memory,
    read_required,
)
from agent_common.git import get_changed_files, uncommitted_diff
from agent_common.ollama import run_local_critic_cli

CRITIC_RESULT_PREFIX = "ch-5-docs-critic-result"

# The one statement of who each part of docs/ is for. The docs agent writes to
# it and the critic checks against it. It lives here, not in the project-owned
# documentation-principles.md, because install.sh never updates that file:
# sprognoggin's docs site publishes everything outside maintainer/, and the
# agent kept writing data models, infrastructure, AI model names, costs and
# staff workflows into reference/ until two cleanup commits moved them out.
PUBLIC_DOCS_CONTRACT = """\
Everything under docs/ outside maintainer/ may be published on the public internet, for anyone
to read. maintainer/ is private, for the people who build and run the product.

Decide the reader BEFORE the Diátaxis category. For each piece of shipped behaviour ask: would the
product's end user, as PRODUCT CONTEXT describes them, see it or act on it?
- No → maintainer/. A feature with no change the end user can see (infrastructure, CI,
  observability, evaluation, data model, admin or staff tools) is documented entirely in
  maintainer/, however capability-like it is.
- Yes → the public tree, in its Diátaxis category, saying what the user sees, does and the limits
  they hit, in plain language. How it works inside goes in maintainer/<capability-slug>-internals.md.
  maintainer/ is a flat folder.

A public page never contains: names of infrastructure, cloud or vendor services, queues, tables,
buckets or functions; environment variables or config keys; AI model names; internal costs;
alarms, logs or dashboards; staff/admin tools and workflows; detection or security-mechanism
internals beyond what the user experiences; source file paths; spec/plan/task IDs.

Links: a public page never links into maintainer/ and never contains the text "maintainer/",
not even in a code block. Maintainer pages may link to public pages. index.md lists maintainer
pages last, as plain link lines under no heading: a docs site drops those lines."""


def build_docs_critic_prompt(
    constitution: str,
    documentation_principles: str,
    product_context: str,
    spec: str,
    plan: str,
    tasks: str,
    iteration: int,
    violations_block: str = "",
    docs_diff: str | None = None,
    new_tree: str | None = None,
    changed_files_section: str | None = None,
    output_instructions: str = "",
) -> str:
    """
    Build the docs critic prompt.

    docs_diff:
      None  → include instructions to run `git diff HEAD -- docs/` with tools (Claude path)
      str   → embed pre-fetched content (local LLM path)

    new_tree:
      None  → include instructions to read docs/ with tools (Claude path)
      str   → embed pre-fetched content (local LLM path)

    changed_files_section:
      None  → include git diff instructions (Claude path; agent reads files with tools)
      str   → embed pre-fetched content (local LLM path)
    """
    baseline_note = (
        "docs/ as committed at HEAD is the baseline: the tree as it stood BEFORE this run's "
        "merge. Files that exist only in the CANDIDATE tree (untracked) are new this run; if "
        "HEAD has no docs/ at all, this is the first-ever docs run and there is no baseline "
        "to regress against."
    )
    if docs_diff is None:
        baseline_input = (
            f"Baseline diff: run `git diff HEAD -- docs/` to see every change this run made to "
            f"committed docs/ files, and `git status --porcelain docs/` to list new files. "
            f"{baseline_note}"
        )
    else:
        baseline_input = (
            f"--- BASELINE DIFF (`git diff HEAD -- docs/`: changes to committed docs/ files) ---\n"
            f"{docs_diff}\n{baseline_note}"
        )

    if new_tree is None:
        new_tree_input = "Candidate: read every file under docs/ (the tree AFTER this run's merge) using Glob/Read."
    else:
        new_tree_input = f"--- CANDIDATE docs/ TREE (after this run's merge) ---\n{new_tree}"

    if changed_files_section is None:
        file_input = (
            "Shipped diff: run `git fetch origin main --quiet` (ignore failure — offline/no remote), "
            "then `git diff origin/main...HEAD --name-only` if `origin/main` resolves, else "
            "`git diff main...HEAD --name-only`, and read each changed source file to confirm what "
            "this feature actually shipped."
        )
    else:
        file_input = f"--- SHIPPED SOURCE FILES (changed relative to base branch) ---\n{changed_files_section}"

    tail = (
        "- status is FAIL if any violation is BLOCKING\n"
        "- status is PASS only if zero BLOCKING violations\n"
        "- A rule you checked and found NOT broken is a clean pass: give it NO entry at all, or at "
        "most a not_applicable entry with a reason. Never add a 'violation' whose own finding says "
        "the rule was not broken, and never mark a non-violation as severity BLOCKING — that "
        "contradicts status and makes the result unusable."
    )
    if output_instructions:
        tail += f"\n{output_instructions}"

    return f"""You are the Docs Critic Agent for a spec-kit project.

Your sole function is to validate this run's merge into docs/ against the rules below.
You do not fix documentation. You do not write documentation. You identify violations only.
{violations_block}
Inputs already loaded for you:

--- CONSTITUTION ---
{constitution}

--- DOCUMENTATION PRINCIPLES ---
{documentation_principles}

--- PRODUCT CONTEXT (who the end user is) ---
{product_context}

--- SPEC ---
{spec}

--- PLAN ---
{plan}

--- TASKS ---
{tasks}

{baseline_input}

{new_tree_input}

{file_input}

--- PUBLIC DOCS CONTRACT (applies whatever DOCUMENTATION PRINCIPLES says) ---
{PUBLIC_DOCS_CONTRACT}

Validate against ALL rules in the embedded DOCUMENTATION PRINCIPLES document above — it is the
authoritative source for docs/ structure (the Diátaxis category taxonomy: tutorials/, how-to/,
reference/, explanation/, maintainer/), placement rules, and automatic FAIL conditions. This
project's constitution.md is human-customized, so its section numbers may not match any numbers
used below — when a rule references a constitution section, locate it by heading text rather
than assuming the number lines up.

Harness process checks (apply in addition to DOCUMENTATION PRINCIPLES):

§D1 Correct Placement [BLOCKING]: new/changed content is in the right tree for its reader per the
PUBLIC DOCS CONTRACT (content the end user never sees or acts on is in maintainer/), and public
content is in its Diátaxis category — e.g. a task-oriented "how do I..." guide is not buried
inside reference/.

§D2 Merge Accuracy [BLOCKING]: every capability this feature added or changed (per spec.md and the
shipped diff) has a corresponding new-or-updated file in the CANDIDATE tree; nothing in the
CANDIDATE tree describes behaviour absent from the shipped diff/spec (hallucination guard).

§D3 No Regression vs. Baseline [BLOCKING]: every deletion or rewrite in the BASELINE DIFF is
traceable to this feature's diff — no committed docs/ file this feature did not need to touch was
changed, and none was silently dropped. Removing a link into maintainer/ or the text "maintainer/"
from a public page is a required fix, not a regression.

§D4 Internal Consistency [BLOCKING]: no two files in the CANDIDATE tree describe the same
capability with contradictory details.

§D5 Staleness [BLOCKING]: no file in the CANDIDATE tree references functionality this feature
removed or renamed, per the shipped diff.

§D6 Public Safety [BLOCKING]: no public file this run added or changed (everything outside
maintainer/) contains anything the PUBLIC DOCS CONTRACT keeps off public pages, or links into or
mentions maintainer/. Read every sentence of every such file, not just headings and the first
paragraph — a leak is often a single throwaway sentence (an env var, a queue name, "see the
maintainer runbook", "Implemented per task T004") in an otherwise-clean page.

§D7 Structural Completeness [BLOCKING]: index.md links to every top-level file that should be
discoverable (maintainer pages through its trailing, heading-less link lines); no orphaned files; no dated/changelog-style entries anywhere in the tree.

Evidence standard — before adding any item to the violations array you MUST:
- Quote the exact file path and line(s) (or lack thereof) that constitute the violation, and name
  the specific rule broken (e.g. "reference/auth.md § Login describes a /session endpoint removed
  in this diff" for §D5)
- "finding" is a SHORT quoted excerpt (one or two lines) from a SINGLE file — never the full
  contents of a file, and never multiple files' content joined together. If a violation spans two
  files, pick the one file/line that best demonstrates it for "finding", and name the other file
  in "location" instead of quoting it too.
- "finding" must be valid inside a JSON string: plain text with internal newlines written as the
  `\n` escape sequence. Never use `+` or any other concatenation syntax inside the JSON value.
- If the excerpt you are quoting itself contains a double-quote character (e.g. it shows an
  example JSON body like {{"status": "ok"}}), every one of those double-quotes MUST be escaped as
  `\"` in your output. If you are not fully certain you can escape it correctly, paraphrase that
  part instead of quoting it verbatim (e.g. "a response body of status/ok" rather than copying the
  literal braces and quotes) — a correct paraphrase is far better than a quote that breaks the JSON.
- If the quoted content does not show a specific rule broken, it belongs in not_applicable, not violations
- If your analysis concludes "does not violate" or "no violation found", add it to not_applicable instead — do NOT put it in violations
- Never report a violation based on hypothetical future scenarios, content that might be added later, or conditions that "could" arise

Output ONLY valid JSON, no preamble, no markdown fences:
{{
  "iteration": {iteration},
  "status": "PASS or FAIL",
  "violations": [
    {{
      "rule": "<rule label, e.g. §D3 — No Regression vs. Baseline>",
      "severity": "BLOCKING or WARNING",
      "location": "<docs/ file path and section, e.g. docs/reference/auth.md § Login>",
      "finding": "<exact quoted content, or precise description of what's missing>"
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
    def _build(spec_dir: Path, iteration: int) -> str:
        constitution, spec, plan, tasks = read_feature_files(
            "ch-5-docs-critic", spec_dir, "spec.md", "plan.md", "tasks.md"
        )
        (documentation_principles,) = read_required(
            "ch-5-docs-critic", MEMORY_DIR / "documentation-principles.md"
        )

        docs_diff = uncommitted_diff("docs/") or "(no changes to committed docs/ files)"
        new_tree = format_directory_tree(
            read_directory_tree(Path("docs")),
            empty_message="(docs/ is empty — nothing was written)",
        )
        changed_sources = read_changed_source_files(get_changed_files())

        return build_docs_critic_prompt(
            constitution,
            documentation_principles,
            read_memory("product-context"),
            spec,
            plan,
            tasks,
            iteration,
            docs_diff=docs_diff,
            new_tree=new_tree,
            changed_files_section=changed_sources,
        )

    run_local_critic_cli("docs", CRITIC_RESULT_PREFIX, _build)


if __name__ == "__main__":
    main()
