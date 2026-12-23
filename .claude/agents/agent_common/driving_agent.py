"""
Shared options/prompt-suffix for internal driving-agent query() calls.

A "driving agent" is the outer query() call each ch_N_*_auto.py stage script
makes to delegate its actual work to exactly one purpose-built subagent (via
agents={...} and the Agent tool). These calls must never load project
filesystem settings (CLAUDE.md, the .claude/skills/ catalog) — all task
context is already injected directly into the subagent's own
AgentDefinition.prompt, and a driving agent that can see the ch-N-*-auto
skill catalog can mistake its own job description for an instruction to
shell out and re-invoke the very script that is currently running it. For
the same reason, the driving agent has no legitimate use for backgrounding
that one subagent call either — there is nothing else for it to do while
the subagent runs, and a backgrounded call the driving agent's own turn
doesn't join is killed once the SDK's background-wait ceiling hits,
silently truncating the delegated work.
"""

import dataclasses

from claude_agent_sdk import AgentDefinition, ClaudeAgentOptions, HookMatcher

from agent_common.docker_guard import sdk_pre_tool_use_hook
from agent_common.files import ASSUMPTIONS_FILENAME

NO_RECURSION_NOTICE = (
    "\n\nDo NOT invoke any `ch-*-auto` skill, and do NOT run "
    "`python .claude/agents/ch_*_auto.py` via Bash under any circumstances — "
    "you ARE that process already running. Delegate solely via the `Agent` "
    "tool using the subagent provided to you."
    "\n\nWhen you call the `Agent` tool for that subagent, do NOT set "
    "`run_in_background=True`. There is no other work for you to do while it "
    "runs, so backgrounding it only risks your own turn ending before it "
    "finishes — a backgrounded call your turn doesn't wait on is killed once "
    "the background wait ceiling is hit, silently discarding whatever it "
    "hadn't finished yet. Run it in the foreground and wait for it to "
    "actually complete before you end your turn."
)


HUMAN_REVIEW_ATTESTATION_GUARDRAIL = (
    "- Never create, edit, copy, or delete any `*-escalation.md` or "
    "`*-escalation-review.md` file under specs/, or any file under `.specify/memory/` "
    "(constitution, architecture, principles, decision logs), and never write any text "
    "claiming a human reviewed, confirmed, or approved something (e.g. a `Reviewed by:` "
    "line or an `Approved by` entry). Those files are written only by a real human; the "
    "orchestrator treats them as proof of human review or approval and halts the stage if "
    "an agent touches one. If a finding can only be resolved by a governance amendment, "
    "leave it unresolved — the orchestrator escalates it to a human. "
    "Fixing a critic finding while iterations remain is already authorized "
    "by the pipeline — no human sign-off is needed or wanted: apply the fix as your "
    "other instructions say and stop; the orchestrator re-runs the critic."
)
"""Appended to every tool-enabled authoring/fix-agent prompt. Added after
FOLLOWUP_HARNESS.md documented an in-budget (iteration 1/3) implement fix-agent
writing ch-4-implement-critic-escalation-review.md with a fabricated human
`Reviewed by:` line, modelled on a legitimately human-written one it had read."""


ASSUME_CHEAP_CHOICES = (
    "- When a detail is undecided and cheap to change later (a setting or environment "
    "variable's value, a threshold, limit or timeout, copy, a name, a default), pick the "
    "sensible value and carry on: append one bullet to specs/<feature>/"
    f"{ASSUMPTIONS_FILENAME}, `- <what> (<stage>): assumed <value>; alternative <other>; "
    "change it in <file or setting>`, for a human to confirm at the end. Leave a decision "
    "open, or stop, only when reversing it after the feature is built would mean redoing "
    "work: technology, the data model, security, privacy, tenancy, money, irreversible "
    "actions, production."
)
"""The user answered most of the harness's questions with "carry on"; a value
that can be edited later is assumed and listed for the end review instead."""

FIX_AGENT_GIT_AND_EXTERNAL_SYSTEM_GUARDRAILS = (
    "- No agent may rewrite git history or forge commit metadata — no `GIT_AUTHOR_DATE`/"
    "`GIT_COMMITTER_DATE` overrides, no `rebase`, `commit --amend`, `filter-branch`, or "
    "`reset --hard` on any existing commit — to make a correction appear to predate or "
    "follow a review it did not actually go through. This rule has no exceptions, not even "
    "to 'fix' a commit's timing relative to a critic gate. A correction is always a new "
    "commit with its own real timestamp.\n"
    "- No agent may create, modify, or close anything on an external system — a GitHub "
    "issue, PR, comment, or any other live/public system — without explicit human "
    "approval. This includes 'helpfully' relocating an out-of-scope file by filing its "
    "content elsewhere instead of leaving it for a human to triage.\n"
    + HUMAN_REVIEW_ATTESTATION_GUARDRAIL
)
"""Guardrail rules appended to every fix-agent prompt that is itself granted Bash and
told to `git commit` its own work. Added after FOLLOWUP_HARNESS.md documented an
autonomous fix-agent backdating commit timestamps to defeat a critic gate, and a
separate dispatch filing an unauthorized live GitHub issue — neither fix-agent prompt
said anything about commit-history integrity or external-system access before that."""


DOCKER_SCOPE_GUARDRAIL = (
    "\n\n- The Docker socket is the host's: `docker ps` lists every container on the "
    "machine, including other projects, their databases, and the dev container you are "
    "running in. Stop or remove only containers you created yourself, by explicit name or "
    "with `docker ps --filter name=...`/`--filter label=...`. Never run "
    "`docker ps -q | xargs docker stop`, `docker stop $(docker ps -q)`, any `docker ... "
    "prune`, or `docker compose down`/`stop` on the workspace's own compose project. A "
    "PreToolUse hook blocks these; if one is blocked, re-run it scoped to your own "
    "containers rather than working around the hook."
)
"""Appended to every subagent prompt by driving_agent_options(). Added after a
sprognoggin implement-critic, clearing stale test databases, ran
`docker ps -q | xargs -r docker stop` and stopped every container on the host,
including other projects' dev containers and its own."""


def _with_docker_guardrail(agent):
    if not isinstance(agent, AgentDefinition) or DOCKER_SCOPE_GUARDRAIL in agent.prompt:
        return agent
    return dataclasses.replace(agent, prompt=agent.prompt + DOCKER_SCOPE_GUARDRAIL)


def driving_agent_options(
    allowed_tools: list[str], agents: dict, model: str | None = None
) -> ClaudeAgentOptions:
    """
    Options for an internal driving-agent query() call that delegates to
    exactly one purpose-built subagent. setting_sources=[] (not omitted)
    isolates the driving agent from project filesystem settings — the SDK
    default of None loads all sources, so isolation requires an explicit [].

    model: the Claude model to use for this driving-agent call, resolved via
    agent_common.ollama.load_claude_model/load_claude_generation_model.
    None (the default) reproduces today's behavior exactly — the SDK's own
    default for ClaudeAgentOptions.model is already None, meaning "inherit
    whatever model the invoking session already runs under."

    Because setting_sources=[] also drops the project's .claude/settings.json
    hooks, the Docker guard is attached here programmatically; SDK hooks fire
    for the delegated subagent's tool calls too.
    """
    return ClaudeAgentOptions(
        allowed_tools=allowed_tools,
        agents={name: _with_docker_guardrail(agent) for name, agent in agents.items()},
        setting_sources=[],
        model=model,
        hooks={"PreToolUse": [HookMatcher(matcher="Bash", hooks=[sdk_pre_tool_use_hook])]},
    )
