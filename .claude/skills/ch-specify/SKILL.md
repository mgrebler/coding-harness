---
name: "ch-specify"
description: "Create or update the feature specification from a natural language feature description, grounded in the existing docs/ tree when present."
argument-hint: "Describe the feature you want to specify"
compatibility: "Requires spec-kit project structure with .specify/ directory"
metadata:
  author: "coding-harness"
  source: "coding-harness (local extension of speckit-specify; not sourced from upstream spec-kit)"
user-invocable: true
disable-model-invocation: false
---


## User Input

```text
$ARGUMENTS
```

You **MUST** consider the user input before proceeding (if not empty).

## Outline

1. **Read `docs/` for current-state grounding, if it exists.** Check whether a `docs/` directory exists at the project root.
   - If it exists: read `docs/index.md` and any `docs/reference/`/`docs/explanation/` pages that look relevant to the feature description below. Per `.specify/memory/documentation-principles.md`, `docs/` is kept current with what has actually shipped — unlike `spec.md`/`plan.md` history, it is never a changelog, so it's safe to treat as ground truth for "what does the product currently do."
   - Form a working judgment: is the feature described below **genuinely new capability**, or **a change to behaviour already documented in `docs/`**? Note which documented behaviour, if any, it changes.
   - If `docs/` doesn't exist (not yet bootstrapped via `/ch-docs-bootstrap`, or this project has `stages.docs.enabled: false` in `.specify/pipeline.json`), skip this step and proceed exactly as `/speckit-specify` would on its own.

2. **Delegate to `/speckit-specify`.** Read `.claude/skills/speckit-specify/SKILL.md` now and follow its Pre-Execution Checks and Outline sections exactly as currently written, inline in this conversation — do NOT invoke the Skill tool (doing so would transfer control away and the spec would never be written). The feature description is the text the user typed after `/ch-specify` (i.e. `$ARGUMENTS` above) — use it exactly as that file's own Outline expects "the feature description" to be used.

   Add one augmentation on top of that file's own steps: wherever its Outline extracts key concepts from the description (its step 5.2: "Identify: actors, actions, data, constraints") or generates Functional Requirements (its step 5.5), also incorporate the judgment formed in Step 1 above — a requirement that changes behaviour already documented in `docs/` should say so explicitly (e.g. "Changes the existing behaviour where X..." rather than reading as if X never existed before this feature).

   One step of that file is replaced: in its step 7 ("Specification Quality Validation"), skip 7a, 7b and 7d — do not create `checklists/requirements.md` or self-validate against it. The independent review in Step 3 below replaces that self-check (a spec's own author marked every one of 25 such checklists all-pass, including specs that later contradicted themselves). Still do 7c's `[NEEDS CLARIFICATION]` handling: present those questions and write the answers into the spec before Step 3.

   Also skip that file's step 8 report for now; Step 4 below reports once the review has run. Run its step 9 (`after_specify` hooks) after Step 4.

   Always re-read `.claude/skills/speckit-specify/SKILL.md` fresh rather than relying on a cached memory of its structure, so this delegation stays correct even if that file's steps are renumbered or changed later.

3. **Review the spec.** Run the independent spec review on the feature just written, passing the directory name of `SPECIFY_FEATURE_DIRECTORY` (e.g. `003-user-auth` for `specs/003-user-auth`):

   ```bash
   python .claude/agents/ch_0_spec_auto.py --feature <feature-directory-name>
   ```

   A critic with no stake in the spec checks it for contradictions, conflicts with `docs/`, requirements open to two readings, and scenarios or success criteria that can't be checked before merge; a revision agent fixes what it can. Wait for it to finish (it can take a few minutes), then act on its exit:
   - **0**: the review passed (or is disabled via `stages.spec.enabled: false`). Continue to Step 4.
   - **4 (WAITING)**: a fix needs a product decision, so the spec now has `[NEEDS CLARIFICATION: …]` markers, listed in `SPECIFY_FEATURE_DIRECTORY/ch-0-spec-questions.md`. Put them to the user in speckit-specify's step 7c format (a table of suggested answers per question, all questions together), replace each marker in `spec.md` with the answer, and run the command again. Repeat until it exits 0.
   - **anything else**: show the user the escalation file it names (or the error it printed), and stop without the Step 4 report.

4. **Report completion** with:
   - `SPECIFY_FEATURE_DIRECTORY` and `SPEC_FILE`
   - The spec review result: how many iterations it took, and which findings the revision agent fixed (from the `ch-0-spec-critic-result-*.json` files)
   - Readiness for the next phase. This command is a docs-aware variant of the manual `/speckit-specify` entry point, so point to `/speckit-clarify` or `/ch-1-plan-auto` as that file's step 8 would.
