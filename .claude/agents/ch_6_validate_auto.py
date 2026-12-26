#!/usr/bin/env python3
"""
.claude/agents/ch_6_validate_auto.py

Deployed-validation orchestrator. Run manually via /ch-6-validate-auto after
the docs stage, or as the last stage of ch_plan_to_implement_auto.py when
enabled. Opt-in: does nothing unless .specify/pipeline.json sets
stages.validate.enabled=true and supplies a "validation" block.

Usage:
  python .claude/agents/ch_6_validate_auto.py
  python .claude/agents/ch_6_validate_auto.py --feature 014-rich-text-formatting

What this stage does, for the commit at HEAD:
  1. Pushes the feature branch (never forced) and finds or opens its draft PR
     against main, with `Closes #N` when the spec came from an issue. A Claude
     agent writes the PR description from spec.md, plan.md and the docs/ diff;
     it is regenerated on later commits until a human takes it over by
     removing its marker.
  2. Runs the project's validation.deploy_command, which makes sure this
     commit is deployed to a non-production environment and prints its URL.
     It may also write $VALIDATION_RUN_DIR/allowed-origins, one origin per
     line, for other origins this deploy's browser needs (e.g. its own upload
     bucket).
     A project with one shared environment also sets lock_command and
     unlock_command, which hold the environment from the deploy until the
     agent finishes; unlock_command runs however that ends.
  3. Runs the project's validation.auth_command, which writes a Playwright
     storage-state file so the agent starts logged in without seeing creds,
     then the optional seed_command, which creates data the agent can't
     create through a browser (e.g. an inbound email) and describes it.
  4. Has a Claude agent drive a recorded browser (Playwright MCP) through
     every acceptance scenario, success criterion, and quickstart section,
     writing one verdict per scenario to report.json: a fresh agent per user
     story, then one for the criteria and quickstart. Each first checks the
     preview is fit to validate on, and stops with a setup_problem if not.
  5. Has an operator agent, one per scenario group, settle what the browser
     left BLOCKED with a guarded shell (no repository changes, deploys or
     operator_forbidden commands), citing the transcripts the harness saves
     for each command. probe_commands are optional helpers.
  6. Checks that report deterministically, posts it as one PR comment, and
     escalates any FAIL/BLOCKED scenario for a human — after, when
     validation.fix_rounds is set and the PR is still a draft, letting a fix
     agent diagnose each FAIL, reproduce it in a failing test and fix it,
     then validating its commit the same way.

The stage never merges or marks the PR ready for review. Its output is
gitignored, and it never commits after choosing the commit to validate, since
that would move HEAD off the deploy it validated; a fix round's commits start
a new validation. The one other commit comes first: when
validation.fixtures_dir is set, it commits the feature's uncommitted fixtures
(drafting them when there are none and fixtures_guide is set) and then
validates that commit.

Resume behaviour:
  All output lives in specs/$FEATURE/validation/<sha12>/, so each commit is
  validated once. Re-running on an already-passed commit exits immediately;
  re-running on the same commit after an interruption reuses any report.json
  already written, and the cached deploy URL unless a lock_command is set (a
  shared environment may hold another deploy by then). A new commit carries
  forward the PASS verdicts of the branch's last validated commit unless
  spec.md or quickstart.md changed, and validates the rest; --full validates
  everything. auth_command and seed_command may run again on a resume, so
  they should reuse whatever they recorded in $VALIDATION_RUN_DIR.
  To re-validate the same commit from scratch, delete its validation dir.
"""

import asyncio
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from fnmatch import fnmatch
from pathlib import Path
from typing import NamedTuple, NoReturn
from urllib.parse import urlparse

from claude_agent_sdk import (
    AgentDefinition,
    ClaudeAgentOptions,
    HookMatcher,
    ResultError,
    create_sdk_mcp_server,
    query,
    tool,
)

from agent_common import docker_guard, github_pr, local_agent_loop, ollama, pipeline_status, usage
from agent_common import validation_report as vr
from agent_common.console import (
    SessionLimitError,
    make_logger,
    run_shell,
    setup_log_file,
    stream_query,
)
from agent_common.critic_loop import run_cli
from agent_common.driving_agent import (
    FIX_AGENT_GIT_AND_EXTERNAL_SYSTEM_GUARDRAILS,
    HUMAN_REVIEW_ATTESTATION_GUARDRAIL,
)
from agent_common.files import (
    decisions_to_confirm,
    fix_up_guidance,
    read_file,
    read_optional,
    require_spec_files,
    write_file,
)
from agent_common.followup import FOLLOWUP_FILENAME
from agent_common.git import branch_changes
from agent_common.github_deployment_url import SUPERSEDED_EXIT_CODE
from agent_common.resume_state import clear_stage_complete, stage_is_complete

AGENT_NAME = "ch-6-validate-auto"
STAGE = "ch-6-validate"
ESCALATION_FILENAME = "ch-6-validate-escalation.md"
PLAYWRIGHT_MCP_VERSION = "0.0.84"
BROWSER_TOOL_PREFIX = "mcp__playwright__browser_"
RUN_CODE_TOOL = "mcp__playwright__browser_run_code_unsafe"
SAVE_SESSION_TOOL = "mcp__playwright__browser_storage_state"
CLOSE_BROWSER_TOOL = "mcp__playwright__browser_close"
SIGN_IN_TOOL = "mcp__session__sign_in_again"
SWITCH_MEMBER_TOOL = "mcp__session__switch_member"
STORAGE_STATE_FILENAME = "storage-state.json"
# seed_command writes members/<name>.storage-state.json for each extra member it
# signs in; switch_member swaps those files, so no token passes through the agent.
MEMBERS_DIRNAME = "members"
MEMBER_STATE_SUFFIX = ".storage-state.json"
PRIMARY_MEMBER = "primary"
DEFAULT_TIMEOUT_MINUTES = 20
AUTH_TIMEOUT_S = 300
SEED_TIMEOUT_S = 15 * 60
DEFAULT_LOCK_TIMEOUT_MINUTES = 120
UNLOCK_TIMEOUT_S = 300
DEFAULT_MAX_TURNS = 300
# 098's 39 upload-heavy scenarios ran out of 300 turns at 14 and finished in 600.
TURNS_PER_SCENARIO = 16
DEFAULT_PROBE_MAX_TURNS = 150
DEFAULT_FIXTURES_MAX_TURNS = 60
FIXTURES_CHECK_TIMEOUT_S = 300
FIXTURES_COMMIT_SUBJECT = "chore(validation): draft deployed-validation fixtures (ch-6)"
DEFAULT_COMMIT_TRAILER = "Co-Authored-By: Claude <noreply@anthropic.com>"
# What the fixtures agent may read: enough to see the spec, the project's guide
# and other features' fixtures, not the checkout's secrets. What it writes is
# committed and pushed before a human sees it.
FIXTURES_READ_ROOTS = ("specs", "docs")
PROBE_TIMEOUT_S = 120
PROBE_OUTPUT_LIMIT = 20_000
# Project commands, as {name: {command, description}}: probes for the operator
# agent, actions for the browser agent to run mid-scenario.
COMMAND_KINDS = {
    "probe_commands": ("probes", "run_probe", "probe"),
    "action_commands": ("actions", "run_action", "action"),
}
PROBE_TOOL = "mcp__probes__run_probe"
DESCRIPTION_MAX_TURNS = 10
ALLOWED_ORIGINS_FILENAME = "allowed-origins"
FIX_DIAGNOSIS_FILENAME = "fix-diagnosis.md"
DOCS_DIFF_LIMIT = 60_000
FOLLOWUP_LIMIT = 20_000
log = make_logger(AGENT_NAME)


def _fail(msg: str) -> None:
    log(f"ERROR: {msg}")
    sys.exit(1)


def preflight(spec_dir: Path) -> dict:
    require_spec_files(log, spec_dir, "spec.md")
    config = ollama.load_validation_config()
    if config is None:
        _fail(
            '.specify/pipeline.json has no "validation" block — see README § Deployed Validation.'
        )
    if problem := _config_problem(config, spec_dir):
        _fail(problem)
    if not stage_is_complete(spec_dir, "ch-4-implement"):
        _fail("ch-4-implement has not completed for this feature. Run it first.")
    if ollama.is_stage_enabled("docs") and not stage_is_complete(spec_dir, "ch-5-docs"):
        _fail("ch-5-docs has not completed for this feature. Run it first.")
    if ollama.load_local_llm_generation_config("validate") is not None:
        _fail(
            'generation.validate must be "default" or provider "claude": the validation '
            "agent needs MCP tools and vision, which only the Claude path provides."
        )
    # The spec dir is pipeline bookkeeping, not app code — and ch-5-docs leaves
    # its own completion marker uncommitted, which must not block this stage.
    spec_prefix = spec_dir.as_posix().rstrip("/") + "/"
    if dirty := [
        p
        for p in uncommitted_paths(config.get("ignore_untracked", []))
        if not (p + "/").startswith(spec_prefix)
    ]:
        _fail(
            "working tree has uncommitted changes, which the deployed preview would not "
            f"contain — commit or stash them first: {', '.join(dirty)}"
        )
    if not github_pr.gh_authenticated():
        _fail("gh is not authenticated. Run `gh auth login` and re-run.")
    return config


def _config_problem(config: dict, spec_dir: Path) -> str | None:
    if missing := [k for k in ("deploy_command", "auth_command") if not config.get(k)]:
        return f"validation config is missing: {', '.join(missing)}."
    if bool(config.get("lock_command")) != bool(config.get("unlock_command")):
        return "validation config must set lock_command and unlock_command together."
    for key in COMMAND_KINDS:
        commands = config.get(key)
        if commands is not None and (
            not isinstance(commands, dict)
            or not all(
                isinstance(c, dict) and c.get("command") and c.get("description")
                for c in commands.values()
            )
        ):
            return f'validation.{key} must map each name to {{"command": ..., "description": ...}}.'
    return _config_type_problem(config) or _fixtures_config_problem(config, spec_dir)


def _config_type_problem(config: dict) -> str | None:
    ignored = config.get("ignore_untracked")
    if ignored is not None and not (
        isinstance(ignored, list) and all(isinstance(g, str) for g in ignored)
    ):
        return "validation.ignore_untracked must be a list of glob strings."
    if not isinstance(config.get("disposable_account", False), bool):
        return "validation.disposable_account must be true or false."
    for key in ("fixtures_agent_notes", "commit_trailer"):
        if config.get(key) is not None and not isinstance(config[key], str):
            return f"validation.{key} must be a string."
    turns = config.get("fixtures_max_turns")
    if turns is not None and not (isinstance(turns, int) and turns > 0):
        return "validation.fixtures_max_turns must be a positive integer."
    rounds = config.get("fix_rounds", 0)
    if not (isinstance(rounds, int) and not isinstance(rounds, bool) and rounds >= 0):
        return "validation.fix_rounds must be a whole number (0 turns the fix loop off)."
    return _operator_forbidden_problem(config.get("operator_forbidden"))


def _operator_forbidden_problem(patterns) -> str | None:
    if patterns is None:
        return None
    if not (isinstance(patterns, list) and all(isinstance(p, str) for p in patterns)):
        return "validation.operator_forbidden must be a list of regular expressions."
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as e:
            return f"validation.operator_forbidden: {pattern!r} is not a valid pattern ({e})."
    return None


def _fixtures_config_problem(config: dict, spec_dir: Path) -> str | None:
    fixtures = config.get("fixtures_dir")
    guide = config.get("fixtures_guide")
    if guide is not None:
        if not fixtures or not isinstance(guide, str):
            return "validation.fixtures_guide must be a path, and needs fixtures_dir set."
        if problem := fixtures_guide_text(guide)[1]:
            return problem
    check = config.get("fixtures_check_command")
    if check is not None and not (isinstance(check, str) and check.strip()):
        return "validation.fixtures_check_command must be a shell command."
    if fixtures and not guide and not _has_files(spec_dir / fixtures):
        # 051 and 072 deployed and ran with no fixtures; nearly every scenario came back BLOCKED.
        return (
            f"{spec_dir / fixtures} is missing or empty. Add this feature's validation fixtures "
            "there, or a NONE file saying why it needs none — or set "
            "validation.fixtures_guide so this stage drafts them."
        )
    return None


def _slug(heading: str) -> str:
    return re.sub(r"[^\w\s-]", "", heading).strip().lower().replace(" ", "-")


def fixtures_guide_text(ref: str) -> tuple[str, str | None]:
    """The guide `ref` names ("path" or "path#heading-slug"): the whole file, or
    the section under that heading up to the next heading of the same or higher
    level. Returns (text, problem)."""
    path, _, anchor = ref.partition("#")
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return "", f"validation.fixtures_guide: {path} can't be read."
    if not anchor:
        return text, None
    lines = text.splitlines()
    for i, line in enumerate(lines):
        heading = re.match(r"^(#+)\s+(.*)$", line)
        if heading and _slug(heading[2]) == anchor:
            level = len(heading[1])
            end = next(
                (
                    j
                    for j in range(i + 1, len(lines))
                    if (h := re.match(r"^(#+)\s", lines[j])) and len(h[1]) <= level
                ),
                len(lines),
            )
            return "\n".join(lines[i:end]), None
    return "", f"validation.fixtures_guide: {path} has no heading for #{anchor}."


def uncommitted_paths(ignore_untracked: list[str]) -> list[str]:
    """Paths the deployed commit wouldn't contain: every tracked change, and every
    untracked file not matching an ignore_untracked glob (`*` crosses `/`). A
    stray brief at the repo root stopped sprognoggin's runs until each one was
    excluded from git by hand."""
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    paths = []
    for line in status.splitlines():
        path = line[3:].split(" -> ", 1)[-1].strip('"')
        if line.startswith("??") and any(fnmatch(path, glob) for glob in ignore_untracked):
            continue
        paths.append(path)
    return paths


def _has_files(path: Path) -> bool:
    return path.is_dir() and any(path.iterdir())


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout.strip()


def already_validated(spec_dir: Path, sha: str) -> bool:
    marker = spec_dir / f"{STAGE}-auto-complete"
    return marker.exists() and f"sha: {sha}" in marker.read_text(encoding="utf-8")


def write_complete_marker(spec_dir: Path, sha: str) -> None:
    write_file(
        spec_dir / f"{STAGE}-auto-complete", f"completed: true\nstage: {STAGE}\nsha: {sha}\n"
    )


def pr_title(spec: str, feature: str) -> str:
    for line in spec.splitlines():
        if line.startswith("# "):
            return line[2:].removeprefix("Feature Specification:").strip() or feature
    return feature


def description_instructions(
    feature: str,
    spec: str,
    plan: str,
    test_tasks: str,
    docs_diff: str,
    followup: str | None,
    body_path: Path,
    followup_text: str = "",
) -> str:
    if len(docs_diff) > DOCS_DIFF_LIMIT:
        docs_diff = docs_diff[:DOCS_DIFF_LIMIT] + "\n[... docs diff truncated ...]"
    if len(followup_text) > FOLLOWUP_LIMIT:
        followup_text = followup_text[:FOLLOWUP_LIMIT] + "\n[... follow-ups truncated ...]"
    followup_rule = (
        f"Link `{followup}` and name its most important concerns in a sentence or two."
        if followup
        else 'Write "None".'
    )
    followups = (
        f"--- FOLLOW-UPS (`{followup}`: concerns reviews raised but didn't block on) ---\n"
        f"{followup_text}\n\n"
        if followup
        else ""
    )
    return f"""You write the pull request description for feature `{feature}` of a spec-kit
project. A reviewer reads it to learn what the feature does and why, before reading the code.

--- SPEC ---
{spec}

--- PLAN ---
{plan}

--- [TEST] TASKS ---
{test_tasks}

--- FILES CHANGED ON THIS BRANCH ---
{branch_changes("--stat")}

--- DOCS DIFF (the shipped behaviour, as merged into the project's docs/) ---
{docs_diff or "(none)"}

{followups}
Write the description as GitHub markdown to `{body_path.resolve()}`, with these sections:
- `## Summary`: two or three sentences on the problem and what this PR does about it.
- `## What users get`: the user-visible changes, from the user stories and the docs diff.
- `## How it works`: the approach from the plan — the main components and data flow, naming
  the important files. Not a file-by-file changelog.
- `## Decisions worth a look`: choices a reviewer may want to question — resolved
  clarifications, trade-offs and deviations recorded in the plan. Skip the section if
  there are none.
- `## Testing`: what the automated tests cover, from the [TEST] tasks. Say that deployed
  validation of this commit is reported in a PR comment; don't predict its result.
- `## Follow-ups`: {followup_rule}

Rules:
- Describe only what the spec, plan, tasks and diffs above support; don't invent behaviour.
- Be concise: a reviewer should read it in two minutes. No title heading — the PR has one.
- Write nothing but that one file.
"""


def _system_prompt_file(run_dir: Path, name: str, instructions: str) -> dict:
    """The SDK passes a string system prompt to the CLI as one argument, which Linux
    caps at 128 KiB (MAX_ARG_STRLEN); a large feature's spec, plan and diffs exceed it."""
    path = run_dir / name
    write_file(path, instructions)
    return {"type": "file", "path": str(path.resolve())}


async def _run_agent(
    prompt_file: Path,
    instructions: str,
    task: str,
    *,
    tools: list[str],
    max_turns: int,
    hooks: dict,
    servers: dict | None = None,
    **options,
) -> None:
    """Run one of this stage's agents: its prompt in prompt_file, only the
    given tools (plus every tool of its MCP servers), and no project settings."""
    servers = servers or {}
    agent_options = ClaudeAgentOptions(
        system_prompt=_system_prompt_file(prompt_file.parent, prompt_file.name, instructions),
        tools=tools,
        allowed_tools=[*tools, *(f"mcp__{name}" for name in servers)],
        mcp_servers=servers,
        setting_sources=[],
        model=ollama.load_claude_generation_model("validate"),
        max_turns=max_turns,
        hooks=hooks,
        **options,
    )
    await stream_query(query(prompt=task, options=agent_options))


async def run_description_agent(instructions: str, run_dir: Path) -> None:
    await _run_agent(
        run_dir / "pr-description-prompt.md",
        instructions,
        "Write the PR description.",
        tools=["Write"],
        max_turns=DESCRIPTION_MAX_TURNS,
        hooks={"PreToolUse": [HookMatcher(matcher="Write", hooks=[_run_dir_scope_hook(run_dir)])]},
    )


async def pr_body(feature: str, spec_dir: Path, spec: str, run_dir: Path) -> str:
    """The generated description, reused on resume of the same commit. Generation
    failing is logged, not fatal: the PR gets a stub that the next run replaces."""
    body_path = run_dir / "pr-body.md"
    if not body_path.exists():
        followup = spec_dir / FOLLOWUP_FILENAME
        instructions = description_instructions(
            feature,
            spec,
            read_optional(spec_dir / "plan.md", "(none)"),
            "\n".join(
                line.strip()
                for line in read_optional(spec_dir / "tasks.md", "").splitlines()
                if "[TEST]" in line
            )
            or "(none)",
            branch_changes("--", "docs/"),
            followup.as_posix() if followup.exists() else None,
            body_path,
            # 077's agent could link the file but not summarise it, having only its path.
            read_optional(followup, ""),
        )
        try:
            await run_description_agent(instructions, run_dir)
        except SessionLimitError:
            raise
        except Exception as e:
            log(f"WARNING: PR description agent failed ({e}); using a stub.")
    description = read_optional(body_path, "").strip() or (
        f"Feature `{feature}` — see `specs/{feature}/spec.md`. (The description could not "
        "be generated; the next ch-6-validate-auto run retries.)"
    )
    if decisions := decisions_to_confirm(spec_dir):
        description += f"\n\n{decisions}"
    return (
        f"{description}\n\n---\n"
        "_Draft opened by ch-6-validate-auto for a preview deploy; the validation report for "
        "each commit is in the comments. Delete the marker below to stop this description "
        f"being regenerated on later commits._\n{github_pr.GENERATED_MARKER}"
    )


def hook_env(
    feature: str, sha: str, branch: str, pr_number: int, spec_dir: Path, run_dir: Path
) -> dict:
    """The environment every project command (deploy, lock, auth, seed) runs with."""
    return {
        **os.environ,
        "VALIDATION_FEATURE": feature,
        "VALIDATION_SHA": sha,
        "VALIDATION_BRANCH": branch,
        "VALIDATION_PR_NUMBER": str(pr_number),
        "VALIDATION_SPEC_DIR": str(spec_dir.resolve()),
        "VALIDATION_RUN_DIR": str(run_dir.resolve()),
    }


def run_hook(
    config: dict, key: str, env: dict, timeout_s: float, capture: bool = False
) -> subprocess.CompletedProcess:
    log(f"Running {key}: {config[key]}")
    try:
        return run_shell(config[key], env=env, timeout=timeout_s, capture=capture)
    except subprocess.TimeoutExpired:
        _fail(f"{key} did not finish within {timeout_s / 60:g} minutes.")


@contextmanager
def environment_lock(config: dict, env: dict) -> Iterator[None]:
    """Hold the project's shared environment, via lock_command/unlock_command,
    for the duration of the block. A no-op when no lock_command is set."""
    if not config.get("lock_command"):
        yield
        return
    pipeline_status.step("waiting for environment lock")
    timeout_minutes = config.get("lock_timeout_minutes", DEFAULT_LOCK_TIMEOUT_MINUTES)
    if (code := run_hook(config, "lock_command", env, timeout_minutes * 60).returncode) != 0:
        _fail(f"lock_command exited {code}; the shared environment was not locked.")
    try:
        yield
    except BaseException:
        _release_environment(config, env)
        raise
    if not _release_environment(config, env):
        _fail("unlock_command failed, so the shared environment is still locked.")


def _release_environment(config: dict, env: dict) -> bool:
    try:
        code = run_shell(config["unlock_command"], env=env, timeout=UNLOCK_TIMEOUT_S).returncode
    except subprocess.TimeoutExpired:
        code = None
    if code != 0:
        log(
            f"ERROR: unlock_command did not succeed (exit {code}). Release the shared "
            "environment by hand, or no other branch can validate."
        )
    return code == 0


def deploy(config: dict, env: dict, run_dir: Path) -> str:
    """Base URL of this commit's deployment, via the project's deploy_command —
    cached in run_dir so a resumed run doesn't wait on it again, except for a
    locked shared environment, whose contents may have changed since."""
    cached = run_dir / "base-url"
    if cached.exists() and not config.get("lock_command"):
        return cached.read_text(encoding="utf-8").strip()
    timeout_minutes = config.get("timeout_minutes", DEFAULT_TIMEOUT_MINUTES)
    result = run_hook(config, "deploy_command", env, timeout_minutes * 60, capture=True)
    if result.returncode == SUPERSEDED_EXIT_CODE:
        _fail(
            f"the deployment of {env['VALIDATION_SHA'][:12]} was superseded by a newer commit "
            f"on {env['VALIDATION_BRANCH']}. Pull it and re-run to validate the new head."
        )
    if result.returncode != 0:
        _fail(f"deploy_command exited {result.returncode}; see its output above.")
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    url = lines[-1] if lines else ""
    if urlparse(url).scheme not in ("http", "https"):
        _fail(f"deploy_command's last stdout line must be the deployment URL, got {url!r}.")
    write_file(cached, url + "\n")
    return url


def login(config: dict, env: dict, base_url: str, run_dir: Path) -> Path:
    storage_state = (run_dir / STORAGE_STATE_FILENAME).resolve()
    if problem := _sign_in(config, env, base_url, storage_state):
        _fail(problem)
    return storage_state


def _sign_in(config: dict, env: dict, base_url: str, storage_state: Path) -> str | None:
    """Run auth_command to write a fresh session to storage_state; why not, if it fails."""
    storage_state.unlink(missing_ok=True)
    env = {**env, "VALIDATION_BASE_URL": base_url, "VALIDATION_STORAGE_STATE": str(storage_state)}
    try:
        result = run_hook(config, "auth_command", env, AUTH_TIMEOUT_S)
    except SystemExit:
        return f"auth_command did not finish within {AUTH_TIMEOUT_S / 60:g} minutes."
    if result.returncode != 0 or not storage_state.exists():
        return f"auth_command exited {result.returncode} without writing {storage_state}."
    return None


def members(run_dir: Path) -> list[str]:
    """The extra members seed_command signed in, besides PRIMARY_MEMBER."""
    return sorted(
        p.name.removesuffix(MEMBER_STATE_SUFFIX)
        for p in (run_dir / MEMBERS_DIRNAME).glob(f"*{MEMBER_STATE_SUFFIX}")
    )


def switch_session(run_dir: Path, current: str, member: str) -> None:
    """Make member's session the one the next browser launch starts from. The
    launch file holds current's latest session (saved before the switch), so
    it is kept for switching back."""
    members_dir = run_dir / MEMBERS_DIRNAME
    storage_state = run_dir / STORAGE_STATE_FILENAME
    shutil.copyfile(storage_state, members_dir / f"{current}{MEMBER_STATE_SUFFIX}")
    shutil.copyfile(members_dir / f"{member}{MEMBER_STATE_SUFFIX}", storage_state)


def _text_result(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "is_error": is_error}


def session_server(
    config: dict, env: dict, base_url: str, run_dir: Path, current: dict | None = None
) -> dict | None:
    """The session tools, or None when the run needs neither: sign_in_again for
    a disposable_account run, where a scenario that signs out leaves the rest
    with no session (077's sign-out scenarios were BLOCKED by the never-log-out
    rule), and switch_member when seed_command signed in other members. 081's
    agent switched by retyping a member's 2 KB refresh token from a script
    (40-58 s per switch) and lost the Owner's session doing it."""
    storage_state = (run_dir / STORAGE_STATE_FILENAME).resolve()
    names = members(run_dir)
    current = current if current is not None else {"member": PRIMARY_MEMBER}
    tools = []

    if config.get("disposable_account"):

        @tool(
            "sign_in_again",
            "Sign the test account in again after a scenario ended its session. The next "
            "browser launch starts with the new session.",
            {"type": "object", "properties": {}},
        )
        async def sign_in_again(_params: dict) -> dict:
            problem = await asyncio.to_thread(_sign_in, config, env, base_url, storage_state)
            current["member"] = PRIMARY_MEMBER
            return _text_result(
                problem
                or "Signed in again. Close the browser now without saving its session, so the "
                "next launch starts with the new one.",
                bool(problem),
            )

        tools.append(sign_in_again)

    if names:

        @tool(
            "switch_member",
            "Make the next browser launch sign in as another member. Save the session first; "
            "then close the browser without saving.",
            {
                "type": "object",
                "properties": {"name": {"type": "string", "enum": [PRIMARY_MEMBER, *names]}},
                "required": ["name"],
            },
        )
        async def switch_member(params: dict) -> dict:
            name = params.get("name")
            if name not in (PRIMARY_MEMBER, *names):
                return _text_result(f"No member named {name!r}.", True)
            switch_session(run_dir, current["member"], name)
            current["member"] = name
            return _text_result(
                f"The next browser launch is signed in as {name}. Close the browser now without "
                "saving its session."
            )

        tools.append(switch_member)

    return create_sdk_mcp_server("session", tools=tools) if tools else None


def _session_save_refusal(
    state: dict, tool_name: str, to_launch_file: bool, save_first: str
) -> str | None:
    # Signing in again needs no save: the session it replaces had ended.
    if tool_name in (SWITCH_MEMBER_TOOL, CLOSE_BROWSER_TOOL) and not state["saved"]:
        return save_first
    if tool_name != SAVE_SESSION_TOOL:
        return None
    if state["replaced"]:
        return (
            "The next launch's session was replaced since this browser started: close "
            "it without saving."
        )
    if not to_launch_file:
        return f"Save the session to `{STORAGE_STATE_FILENAME}`."
    return None


def _session_save_gate(run_dir: Path, state: dict | None = None):
    """Refuse browser_close and switch_member until the session is saved back to
    the file the next launch starts from. An app that rotates its session
    cookie or refresh token on use invalidates the starting copy on the first
    page load; 077's run lost its session after one launch and came back 21
    BLOCKED. The save must be the last browser action before the close or
    switch: 094's agent saved, kept browsing, closed, and the next launch
    presented a refresh token rotated out after the save. After sign_in_again
    or switch_member replaces that file, the browser must close without saving
    over it. `state["unsaved"]` says whether the browser has acted since the
    last save, close or replacement."""
    storage_state = (run_dir / STORAGE_STATE_FILENAME).resolve()
    state = state if state is not None else {}
    state.update(saved=False, replaced=False, unsaved=False)
    save_first = (
        f"Save the session first: `browser_storage_state` with filename "
        f"`{STORAGE_STATE_FILENAME}`, as the last browser action before this one. The app may "
        "renew its session cookie or tokens on any page load, and the next launch starts from "
        "that file."
    )

    async def hook(input_data: dict, tool_use_id, context) -> dict:
        tool_name = input_data.get("tool_name") or ""
        filename = (input_data.get("tool_input") or {}).get("filename") or ""
        to_launch_file = (run_dir.resolve() / filename).resolve() == storage_state
        reason = _session_save_refusal(state, tool_name, to_launch_file, save_first)
        if reason:
            return docker_guard.deny(reason)
        if tool_name in (SIGN_IN_TOOL, SWITCH_MEMBER_TOOL):
            state.update(saved=True, replaced=True, unsaved=False)
        elif tool_name == SAVE_SESSION_TOOL:
            state.update(saved=True, unsaved=False)
        elif tool_name == CLOSE_BROWSER_TOOL:
            state.update(saved=False, replaced=False, unsaved=False)
        # Once the launch file is replaced a save is refused, so clearing `saved`
        # would leave the browser unable to close.
        elif tool_name.startswith(BROWSER_TOOL_PREFIX) and not state["replaced"]:
            state.update(saved=False, unsaved=True)
        return {}

    return hook


def _unsaved_session_stop_hook(state: dict):
    """Refuse the agent's final answer once while the browser has acted since its
    last save: the save gate only sees browser_close, and 094's and 100's
    sessions ended without one, so the next session launched from a superseded
    refresh cookie and was refused."""

    async def hook(input_data: dict, tool_use_id, context) -> dict:
        if not state.get("unsaved") or input_data.get("stop_hook_active"):
            return {}
        return {
            "decision": "block",
            "reason": f"Before you finish: save the session with `browser_storage_state` "
            f"(filename `{STORAGE_STATE_FILENAME}`), then `browser_close`. The app may have "
            "renewed its session since your last save, and the next session starts from "
            "that file.",
        }

    return hook


def seed(config: dict, env: dict, base_url: str) -> str:
    """What the project's seed_command created for the logged-in test account,
    in its own words (its stdout), for the agent to validate against."""
    if not config.get("seed_command"):
        return ""
    env = {**env, "VALIDATION_BASE_URL": base_url}
    result = run_hook(config, "seed_command", env, SEED_TIMEOUT_S, capture=True)
    if result.returncode != 0:
        _fail(f"seed_command exited {result.returncode}; see its output above.")
    return result.stdout.strip()


def mcp_version(config: dict) -> str:
    return config.get("playwright_mcp_version", PLAYWRIGHT_MCP_VERSION)


def _browser_dir() -> Path:
    return Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or Path.home() / ".cache/ms-playwright")


def _missing_browser_libs() -> list[str]:
    shells = sorted(_browser_dir().glob("chromium_headless_shell-*/*/chrome-headless-shell"))
    if not shells:
        return []
    ldd = subprocess.run(["ldd", str(shells[-1])], capture_output=True, text=True)
    return [line.split()[0] for line in ldd.stdout.splitlines() if "not found" in line]


def ensure_browser(config: dict) -> None:
    """Download the Chromium build the pinned MCP server's own Playwright
    expects — a project's e2e browsers are built for its own Playwright
    version and rarely match. A no-op once present (cached in
    ~/.cache/ms-playwright). Chromium's OS libraries need root, so they come
    from the harness base image instead; check them here so a stale image
    fails with a clear message rather than an all-BLOCKED report."""
    version = mcp_version(config)
    log(f"Ensuring Chromium for @playwright/mcp@{version}...")
    result = subprocess.run(
        ["npx", "-y", "-p", f"@playwright/mcp@{version}", "playwright", "install", "chromium"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        _fail(f"Chromium download failed: {result.stderr.strip()[-500:]}")
    if missing := _missing_browser_libs():
        _fail(
            f"Chromium can't start — missing OS libraries: {', '.join(missing)}. Rebuild the "
            "dev container from the current coding-harness base image, which installs them."
        )


MCP_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "TMPDIR",
    "PLAYWRIGHT_BROWSERS_PATH",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)


def _mcp_env() -> list[str]:
    return [
        f"{key}={value}"
        for key, value in os.environ.items()
        if key in MCP_ENV_ALLOWLIST or key.lower().startswith("npm_config_")
    ]


def deploy_origins(run_dir: Path) -> list[str]:
    """Origins deploy_command wrote for this deploy alone (e.g. a per-branch upload
    bucket). Read on every call rather than when deploy_command runs, so a resumed
    run reusing the cached base-url still gets them. Each must be a bare origin, so
    a slip in a deploy script can't open the browser to everything."""
    path = run_dir / ALLOWED_ORIGINS_FILENAME
    if not path.exists():
        return []
    origins = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if not _is_bare_origin(line):
            _fail(
                f"{path} line {number} is not a bare origin (https://host[:port], or "
                f"http:// for localhost only): {line!r}"
            )
        origins.append(line)
    return origins


def _is_bare_origin(text: str) -> bool:
    parsed = urlparse(text)
    try:
        _ = parsed.port
    except ValueError:
        return False
    host = parsed.hostname or ""
    return (
        (parsed.scheme == "https" or (parsed.scheme == "http" and host == "localhost"))
        and bool(host)
        and "*" not in text
        and "@" not in parsed.netloc
        and text == f"{parsed.scheme}://{parsed.netloc}"
    )


def mcp_server(config: dict, base_url: str, storage_state: Path, run_dir: Path) -> dict:
    """The browser server starts in the run dir with --ignore-roots, which confines
    its file tools (e.g. browser_file_upload) to that dir instead of the checkout,
    and with only the environment npx and Chromium need, not the harness's AWS,
    GitHub or database credentials."""
    parsed = urlparse(base_url)
    extra = deploy_origins(run_dir)
    if extra:
        log(f"Allowing this deploy's origins from {ALLOWED_ORIGINS_FILENAME}: {', '.join(extra)}")
    origins = list(
        dict.fromkeys(
            [f"{parsed.scheme}://{parsed.netloc}", *config.get("allowed_origins", []), *extra]
        )
    )
    return {
        "type": "stdio",
        "command": "env",
        "args": [
            "-i",
            "-C",
            str(run_dir.resolve()),
            *_mcp_env(),
            "npx",
            "-y",
            f"@playwright/mcp@{mcp_version(config)}",
            "--browser=chromium",
            "--headless",
            "--isolated",
            "--ignore-roots",
            "--caps=devtools,storage",
            "--viewport-size=1280x720",
            f"--storage-state={storage_state}",
            f"--output-dir={run_dir.resolve()}",
            f"--allowed-origins={';'.join(origins)}",
        ],
    }


def _run_dir_scope_hook(run_dir: Path, hidden: Path | None = None):
    root = run_dir.resolve()
    hidden = hidden.resolve() if hidden else None

    async def hook(input_data: dict, tool_use_id, context) -> dict:
        path = Path((input_data.get("tool_input") or {}).get("file_path", "")).resolve()
        if path.is_relative_to(root) and not (hidden and path.is_relative_to(hidden)):
            return {}
        return docker_guard.deny(f"This agent may only read or write under {root}.")

    return hook


def _manual_tasks(tasks: str) -> str:
    lines = [line.strip() for line in tasks.splitlines() if "[MANUAL]" in line]
    return "\n".join(lines) or "(none)"


def agent_instructions(
    scenarios: list[vr.Scenario],
    spec: str,
    quickstart: str,
    manual_tasks: str,
    base_url: str,
    run_dir: Path,
    agent_notes: str = "",
    seeded: str = "",
    disposable_account: bool = False,
    member_names: list[str] = (),
    actions: dict | None = None,
) -> str:
    run_path = run_dir.resolve()
    account_rule = (
        "This account was made for this run alone: when a scenario needs it, you may sign out,\n"
        "  end its sessions or replay its credentials. Never delete it or change its credentials."
        if disposable_account
        else "Never log out, delete the account, or change its credentials."
    )
    ended_session = (
        "If more scenarios need a session after that, call `sign_in_again`, then\n"
        "   `browser_close` without saving, and carry on."
        if disposable_account
        else ""
    )
    scenario_list = "\n".join(f"- {s.id}: {s.text}" for s in scenarios)
    project_notes = (
        f"--- PROJECT NOTES ---\n{agent_notes.strip()}\n\n" if agent_notes.strip() else ""
    )
    seeded_data = (
        "--- DATA SEEDED FOR THIS RUN ---\n"
        "Before you started, the project created this for the test account, through means a "
        "browser doesn't have. Use it for the scenarios it fits instead of creating your own, "
        "and show it in a setup recording (step 1) before the scenarios that rely on it.\n"
        f"{seeded.strip()}\n\n"
        if seeded.strip()
        else ""
    )
    members_block = (
        f"--- MEMBERS ---\nThe browser starts signed in as `{PRIMARY_MEMBER}`, the test account. "
        f"The project also signed in: {', '.join(member_names)}. To act as another member: "
        f"save the session (step 4), call `switch_member` with their name, then `browser_close` "
        f"without saving; the next launch is that member. Switch back the same way. Never read "
        f"the {MEMBERS_DIRNAME}/ directory.\n\n"
        if member_names
        else ""
    )
    actions_block = (
        "--- ACTION COMMANDS ---\nFor a step a browser can't take mid-scenario (e.g. an email "
        "arriving after the user acted), call `run_action` with one of these, and cite the "
        f"transcript it returns as evidence:\n{_command_list(actions)}\n\n"
        if actions
        else ""
    )
    checks = [s for s in scenarios if not s.story]
    covered_rule = (
        "- A success criterion or quickstart section that acceptance scenarios already PASSED in\n"
        f'  report.json show needs no run of its own: report it PASS with "{vr.COVERED_BY}":\n'
        '  ["<those ids>"] and an "observed" saying how they show it.\n'
        "- A success criterion about measurement no browser can show (a rate, latency over many\n"
        "  runs, an evaluation score): report it BLOCKED with the reason, without trying it.\n"
        if checks
        else ""
    )
    return f"""You are the Validation Agent for a spec-kit project. You validate a feature on a
deployed, non-production preview of the app by driving a real browser, the way a careful human
tester would, and you record evidence a human will review.

The preview is at: {base_url}
The browser already holds a logged-in session for a test account.

{seeded_data}{members_block}{actions_block}--- SPEC ---
{spec}

--- QUICKSTART ---
{quickstart}

--- [MANUAL] TASKS (context only) ---
{manual_tasks}

--- SCENARIOS YOU MUST REPORT ON (exactly these ids, each exactly once) ---
{scenario_list}

The feature's other scenarios are validated in sessions of their own, so `{run_path}/report.json`
may already hold their entries and setup steps. Add yours to it and leave the rest as it is.

First, check the preview is fit to validate on: open {base_url} and confirm the app loads
for the logged-in account, `browser_console_messages` and `browser_network_requests` show no
requests failing because their origin is outside the allow-list, and any data seeded for this
run (above) shows where the app displays it. If it isn't fit, every scenario would be BLOCKED
for the same reason, so attempt none: add "setup_problem": "<what is wrong, quoting the errors
or blocked origins you saw>" to `{run_path}/report.json` and stop.

A human watches your recordings to decide whether to trust your verdicts, so every video
must show something they need to see, and nothing they have already seen:

1. Setup. If scenarios need data that doesn't exist yet, create all of it first, on camera:
   `browser_start_video` with filename `{run_path}/setup-<n>.webm`, then
   `browser_video_show_actions`. Create the data through the UI, or with `browser_evaluate`
   in the page (save the code under {run_path} and list it as evidence). Then browse to where the app shows that data (the
   lists and detail pages the checks will be computed from) so the video shows it.
   `browser_stop_video`, then `browser_close`. Add a step to the report's "setup" list.
2. Group the scenarios. Scenarios that check the same screen in the same data state share
   one recording; a scenario that changes data, or needs a different starting point, gets
   its own.
3. For each group: `browser_start_video` with filename `{run_path}/<first id in the
   group>.webm`, then `browser_video_show_actions`. Then, for each scenario in the group, in
   order:
   a. `browser_video_chapter` with the scenario id as title.
   b. Perform the scenario as a user would, starting from {base_url} — through the UI, not by
      guessing URLs, unless the scenario itself is about a URL.
   c. Check each expected outcome on its own: scroll the element into view and take a
      screenshot (filename `{run_path}/<id>-<n>.png`). Never check outcomes by reading the
      whole page in one script — the recording then shows nothing of what you checked.
   End the group with `browser_stop_video`, then `browser_close`, so the next group starts
   from a fresh browser. Only then write the group's verdicts to report.json, and do any
   long reasoning: a video that keeps recording while you write shows a still page.
4. Before every `browser_close`, save the session: `browser_storage_state` with filename
   `{STORAGE_STATE_FILENAME}`. The app may renew its session cookie or tokens as you use it, and
   each launch starts from that file. A scenario that signs out, revokes or replays a
   credential ends the session for everything after it, so run those last. {ended_session}

Verdicts:
- PASS: you observed every expected outcome yourself, in the browser.
- FAIL: you observed behaviour that contradicts the expected outcome.
- BLOCKED: you could not exercise it (missing data, an error page unrelated to the scenario,
  behaviour that isn't observable in a browser, a step that needs access you don't have).
  Give the reason. Add "manual": true only when no browser session could ever check it,
  however the preview were set up: it needs a native device or app, a real mailbox, a real
  Apple/Google/email first sign-in, or a physical action. It then goes on a list for a
  person to check instead of failing the run, so also give "check": the exact steps (which
  device, app or site, which account, what to tap) and what they should see. Never stop to
  ask the person anything: what only they can do goes in these checks. Missing data, a step
  that needs operator or staff access, and errors on the page are never manual.
- NOT_APPLICABLE: QS-* scenarios only, for quickstart sections that only make sense in a
  local checkout (installing dependencies, running migrations, starting a dev server). Give
  the reason. Never use it for a section a user could follow on the deployed app.
{covered_rule}
`{run_path}/report.json` has exactly this shape:
{{"setup": [{{"recording": "setup-<n>.webm", "created": "<the data you created, and how>",
  "evidence": ["<absolute path of each setup script>", ...]}}],
 "scenarios": [{{"id": "<id>", "verdict": "PASS|FAIL|BLOCKED|NOT_APPLICABLE",
  "recording": "<file name of the video this scenario is a chapter of>",
  "steps": ["<what you did>", ...], "observed": "<what you saw>",
  "reason": "<required for BLOCKED/NOT_APPLICABLE>", "manual": true (only as above),
  "check": {{"steps": ["<step>", ...], "expected": "<what they should see>"}} (manual only),
  "evidence": ["<absolute path of each screenshot or action transcript>", ...]}}]}}
Leave "setup" empty if you created no data.

{project_notes}Rules:
- This is a preview environment, but treat its data with care: create only what a scenario
  needs, name anything you create with a "[validation]" prefix, and never delete or modify
  data you did not create. {account_rule}
- Create data at the pace a single user would: one request at a time, never in parallel. A
  preview's database and functions are small and shared, and its errors may alert people. If
  a request fails, retry it after a pause rather than speeding up.
- Stay on the preview's origin; other origins are blocked.
- Never report PASS for something you did not observe. An honest FAIL or BLOCKED is useful;
  a wrong PASS hides a bug from the human reviewer.
- You do not fix anything. You only read and write files under {run_path}.
{HUMAN_REVIEW_ATTESTATION_GUARDRAIL}
"""


async def run_validation_agent(
    instructions: str,
    task: str,
    config: dict,
    servers: dict,
    run_dir: Path,
    session_state: dict | None = None,
) -> None:
    session_state = session_state if session_state is not None else {}
    await _run_agent(
        run_dir / "agent-prompt.md",
        instructions,
        task,
        tools=["Read", "Write"],
        servers=servers,
        # Runs Node code in the MCP server process, outside every other limit here.
        disallowed_tools=[RUN_CODE_TOOL],
        max_turns=config.get("max_turns", DEFAULT_MAX_TURNS),
        # The spec and quickstart are already in the prompt, so the agent never needs the repo;
        # keeping it out stops a hostile preview page steering it into reading local secrets.
        hooks={
            "PreToolUse": [
                HookMatcher(
                    matcher="Read|Write",
                    hooks=[_run_dir_scope_hook(run_dir, run_dir / MEMBERS_DIRNAME)],
                ),
                HookMatcher(
                    matcher="|".join(
                        (f"{BROWSER_TOOL_PREFIX}.*", SIGN_IN_TOOL, SWITCH_MEMBER_TOOL)
                    ),
                    hooks=[_session_save_gate(run_dir, session_state)],
                ),
            ],
            "Stop": [HookMatcher(hooks=[_unsaved_session_stop_hook(session_state)])],
        },
    )


def escalate(spec_dir: Path, feature: str, sha: str, title: str, body: str) -> NoReturn:
    pipeline_status.step(pipeline_status.ESCALATED)
    path = spec_dir / ESCALATION_FILENAME
    write_file(
        path,
        f"# {title}\n\nFeature: {feature}\nCommit: {sha}\n\n{body}\n\n"
        "## Required Action\n\n"
        "Fix the cause (code, data, or the validation config), commit, and re-run "
        "`python .claude/agents/ch_6_validate_auto.py`. A new commit re-validates only the "
        "scenarios this one didn't pass, unless spec.md or quickstart.md changed; add "
        "`--full` to validate them all. If the verdict itself is wrong, delete "
        f"`specs/{feature}/validation/{sha[:12]}/` and re-run to validate this commit again.\n\n"
        f"{fix_up_guidance(spec_dir)}\n",
    )
    log(f"Human review required → {path}")
    sys.exit(1)


async def open_pr(spec: str, feature: str, branch: str, spec_dir: Path, run_dir: Path) -> dict:
    try:
        pipeline_status.step("pushing branch")
        github_pr.push_branch()
        existing = github_pr.find_pr(branch)
        body = ""
        if existing is None or github_pr.harness_owns_body(existing["body"]):
            pipeline_status.step("describing PR")
            body = await pr_body(feature, spec_dir, spec, run_dir)
        pipeline_status.step("opening draft PR")
        pr = github_pr.ensure_draft_pr(branch, pr_title(spec, feature), body, vr.source_issue(spec))
    except github_pr.GitHubError as e:
        _fail(str(e))
    log(f"PR: {pr['url']}")
    if pr.get("baseRefName", github_pr.BASE_BRANCH) != github_pr.BASE_BRANCH:
        log(
            f"WARNING: PR targets {pr['baseRefName']}, not {github_pr.BASE_BRANCH}. "
            "Retarget it before merging."
        )
    return pr


def finished_report(run_dir: Path, scenarios: list[vr.Scenario]) -> dict | None:
    report, _ = vr.load_report(run_dir / "report.json")
    if report is None or vr.setup_problem(report) or vr.check_report(report, scenarios, run_dir):
        return None
    return report


def scenario_groups(scenarios: list[vr.Scenario]) -> list[list[vr.Scenario]]:
    """One group per user story, then the success criteria and quickstart
    sections, each validated in a fresh agent session: in one session every
    earlier page snapshot rode along through every later turn (078's 49
    scenarios ran at 163k context per call)."""
    groups: dict[str, list[vr.Scenario]] = {}
    for scenario in scenarios:
        groups.setdefault(scenario.story or "checks", []).append(scenario)
    return list(groups.values())


def merge_group(before: dict, after: dict | None, group: list[vr.Scenario]) -> tuple[dict, list]:
    """before with the group's entries, new setup steps and any setup_problem
    taken from after: what one group's agent wrote into report.json, without
    anything it changed in other groups' entries. Returns (report, new setup)."""
    ids = {s.id for s in group}
    after = after or {}
    setup = after.get("setup") if isinstance(after.get("setup"), list) else []
    new_setup = [step for step in setup if step not in before["setup"]]
    merged = {
        **before,
        "setup": before["setup"] + new_setup,
        "scenarios": [e for e in before["scenarios"] if e.get("id") not in ids]
        + [e for e in after.get("scenarios", []) if isinstance(e, dict) and e.get("id") in ids],
    }
    if problem := vr.setup_problem(after):
        merged["setup_problem"] = problem
    return merged, new_setup


def group_problems(
    report: dict, group: list[vr.Scenario], run_dir: Path, setup: list = ()
) -> list[str]:
    ids = {s.id for s in group}
    own = {
        "setup": list(setup),
        "scenarios": [e for e in report["scenarios"] if isinstance(e, dict) and e.get("id") in ids],
    }
    return vr.check_report(own, group, run_dir, vr.observed_passes(report))


def carried_entries(spec_dir: Path, sha: str, scenarios: list[vr.Scenario]) -> list[dict]:
    """The PASS and NOT_APPLICABLE verdicts and manual checks of the closest
    earlier commit of this branch that has a report, unless spec.md or
    quickstart.md changed since: a fix commit re-validates only what didn't
    pass, instead of all of 078's 49 scenarios. covered_by entries are left to
    be judged again."""
    ids = {s.id for s in scenarios}
    for previous in _git("rev-list", "--max-count=100", "--skip=1", sha).splitlines():
        report, _ = vr.load_report(spec_dir / "validation" / previous[:12] / "report.json")
        if report is None or vr.setup_problem(report):
            continue
        specs = [str(spec_dir / name) for name in ("spec.md", "quickstart.md")]
        if _git("diff", "--name-only", previous, sha, "--", *specs):
            log(f"spec.md or quickstart.md changed since {previous[:12]}: validating everything.")
            return []
        carried = [
            {**e, vr.CARRIED_FROM: e.get(vr.CARRIED_FROM) or previous[:12]}
            for e in report["scenarios"]
            if isinstance(e, dict)
            and e.get("id") in ids
            and (e.get("verdict") in (vr.PASS, vr.NOT_APPLICABLE) or vr.is_manual(e))
            and not e.get(vr.COVERED_BY)
        ]
        log(f"Carrying {len(carried)} verdict(s) forward from {previous[:12]}.")
        return carried
    return []


async def produce_report(
    config: dict,
    env: dict,
    spec_dir: Path,
    feature: str,
    sha: str,
    spec: str,
    quickstart: str,
    scenarios: list[vr.Scenario],
    base_url: str,
    run_dir: Path,
    carried: list[dict] = (),
) -> dict:
    """A report.json that passes check_report: each scenario group validated by
    a fresh agent, with one retry for an incomplete group. Verdicts already in
    report.json (a resumed run, or carried from an earlier commit) are kept."""
    report_path = run_dir / "report.json"
    loaded, _ = vr.load_report(report_path)
    report = {"setup": [], "scenarios": list(carried), **(loaded or {})}
    report.pop("setup_problem", None)
    write_file(report_path, json.dumps(report, indent=2) + "\n")
    pipeline_status.step("preparing browser")
    ensure_browser(config)
    pipeline_status.step("logging in")
    storage_state = login(config, env, base_url, run_dir)
    pipeline_status.step("seeding data")
    seeded = seed(config, env, base_url)
    command_env = {**env, "VALIDATION_BASE_URL": base_url}
    servers = {"playwright": mcp_server(config, base_url, storage_state, run_dir)}
    current = {"member": PRIMARY_MEMBER}
    if session := session_server(config, env, base_url, run_dir, current):
        servers["session"] = session
    if actions := config.get("action_commands"):
        servers["actions"] = command_server("action_commands", actions, command_env, run_dir)
    manual_tasks = _manual_tasks(read_optional(spec_dir / "tasks.md", ""))

    def instructions(group: list[vr.Scenario]) -> str:
        return agent_instructions(
            group,
            spec,
            quickstart or "(none)",
            manual_tasks,
            base_url,
            run_dir,
            config.get("agent_notes", ""),
            seeded,
            bool(config.get("disposable_account")),
            members(run_dir),
            actions,
        )

    async def restart_session() -> None:
        nonlocal seeded
        log(
            "The browser agent ended without saving its session, so the next launch could "
            "present a superseded credential: signing in and seeding again."
        )
        login(config, env, base_url, run_dir)
        seeded = seed(config, env, base_url)
        current["member"] = PRIMARY_MEMBER

    pending = [s for s in scenarios if group_problems(report, [s], run_dir)]
    for group in scenario_groups(pending):
        report = await validate_group(
            report, group, instructions(group), config, servers, spec_dir, feature, sha,
            base_url, run_dir, restart_session,
        )  # fmt: skip
    if operator_pending(report):
        report = await run_operator_phase(
            config, command_env, spec, seeded, scenarios, run_dir, report, spec_dir, feature, sha
        )
    return report


async def validate_group(
    report: dict,
    group: list[vr.Scenario],
    instructions: str,
    config: dict,
    servers: dict,
    spec_dir: Path,
    feature: str,
    sha: str,
    base_url: str,
    run_dir: Path,
    restart_session=None,
) -> dict:
    report_path = run_dir / "report.json"
    ids = ", ".join(s.id for s in group)
    config = {**config, "max_turns": agent_max_turns(config, group)}
    task = f"Validate {ids} on {base_url}."
    start = report
    for attempt in (1, 2):
        pipeline_status.step("validating" if attempt == 1 else "completing report")
        await _run_until_out_of_turns(instructions, task, config, servers, run_dir, restart_session)
        report, new_setup = merge_group(start, vr.load_report(report_path)[0], group)
        write_file(report_path, json.dumps(report, indent=2) + "\n")
        _escalate_setup_problem(spec_dir, feature, sha, base_url, report)
        problems = group_problems(report, group, run_dir, new_setup)
        if not problems:
            return report
        log(f"Report for {ids} incomplete ({len(problems)} problem(s)).")
        task = (
            "Your report.json is incomplete or invalid. Fix exactly these problems — "
            "re-running a scenario (with a fresh recording) where evidence is missing — "
            "and leave correct entries alone:\n- " + "\n- ".join(problems)
        )
    escalate(
        spec_dir,
        feature,
        sha,
        "Validation Report Invalid",
        "The validation agent's report is still incomplete after one retry, so it "
        "can't be used as evidence:\n\n" + "\n".join(f"- {p}" for p in problems),
    )


def agent_max_turns(config: dict, scenarios: list[vr.Scenario]) -> int:
    return config.get("max_turns") or max(DEFAULT_MAX_TURNS, TURNS_PER_SCENARIO * len(scenarios))


async def _run_until_out_of_turns(
    instructions: str,
    task: str,
    config: dict,
    servers: dict,
    run_dir: Path,
    restart_session=None,
) -> None:
    """Run the validation agent; running out of turns ends the run, not the
    stage, so the verdicts it saved are kept and the next pass finishes the rest.
    A session that still ended with unsaved browsing (out of turns, or past the
    stop check) is restarted, rather than leaving the next launch a session the
    app may have rotated out."""
    session_state: dict = {}
    try:
        await run_validation_agent(
            instructions, task, config, servers, run_dir, session_state=session_state
        )
    except ResultError as e:
        if "maximum number of turns" not in str(e):
            raise
        log(
            f"The validation agent used all {config['max_turns']} turns; keeping its report so far."
        )
    if session_state.get("unsaved") and restart_session:
        await restart_session()


def _escalate_setup_problem(
    spec_dir: Path, feature: str, sha: str, base_url: str, report: dict | None
) -> None:
    if report is None or not (problem := vr.setup_problem(report)):
        return
    escalate(
        spec_dir,
        feature,
        sha,
        "Validation Environment Not Ready",
        f"The validation agent checked {base_url} before any scenario and stopped:\n\n"
        f"> {problem}\n\nFix the environment or the validation config (e.g. "
        "`allowed_origins`, `seed_command`, fixtures), then re-run; this commit's run "
        "starts again from the browser check.",
    )


def operator_pending(report: dict) -> bool:
    return report.get("operator_phase") != "done" and bool(vr.blocked(report))


def _next_transcript(run_dir: Path, prefix: str) -> Path:
    taken = {p.name for p in run_dir.glob(f"{prefix}-*.txt")}
    n = len(taken) + 1
    while f"{prefix}-{n}.txt" in taken:
        n += 1
    return run_dir.resolve() / f"{prefix}-{n}.txt"


def run_probe(
    command: str, args: list[str], env: dict, run_dir: Path, prefix: str = "probe"
) -> tuple[Path, str]:
    """Run one project command with the agent's arguments, each shell-quoted,
    and save the transcript the agent must cite: its only evidence is what the
    harness itself recorded, not the agent's account of it."""
    line = " ".join([command, *(shlex.quote(a) for a in args)])
    try:
        result = subprocess.run(  # noqa: S602 — a project-authored command; args are quoted
            line,
            shell=True,
            env=env,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_S,
        )
        status, output = f"exit {result.returncode}", result.stdout + result.stderr
    except subprocess.TimeoutExpired:
        status, output = f"timed out after {PROBE_TIMEOUT_S}s", ""
    transcript = _next_transcript(run_dir, prefix)
    write_file(transcript, f"$ {line}\n{status}\n{output}")
    return transcript, f"{status}\n{output[:PROBE_OUTPUT_LIMIT]}"


def command_server(key: str, commands: dict, env: dict, run_dir: Path) -> dict:
    """The tool that runs the project's `key` commands (see COMMAND_KINDS)."""
    server, tool_name, prefix = COMMAND_KINDS[key]

    @tool(
        tool_name,
        f"Run one of the project's {prefix} commands with the given arguments. Returns its "
        "exit status and output, and the path of the transcript to cite as evidence.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "enum": list(commands)},
                "args": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["name"],
        },
    )
    async def run_command(params: dict) -> dict:
        name = params.get("name")
        if name not in commands:
            return _text_result(f"No {prefix} named {name!r}.", True)
        args = [str(a) for a in params.get("args") or []]
        transcript, output = await asyncio.to_thread(
            run_probe, commands[name]["command"], args, env, run_dir, prefix
        )
        log(f"{prefix.capitalize()} {name} {' '.join(args)[:120]} → {transcript.name}")
        return _text_result(f"Transcript: {transcript}\n{output}")

    return create_sdk_mcp_server(server, tools=[run_command])


def _command_list(commands: dict) -> str:
    return "\n".join(f"- {name}: {c['description']}" for name, c in commands.items())


def operator_instructions(
    commands: dict, blocked_entries: list[dict], spec: str, seeded: str, run_dir: Path, notes: str
) -> str:
    run_path = run_dir.resolve()
    probes = (
        f"--- PROJECT PROBE COMMANDS (the `run_probe` tool; use them where they fit) ---\n"
        f"{_command_list(commands)}\n\n"
        if commands
        else ""
    )
    entries = json.dumps(blocked_entries, indent=2)
    project_notes = f"--- PROJECT NOTES ---\n{notes.strip()}\n\n" if notes.strip() else ""
    seeded_data = (
        f"--- DATA SEEDED FOR THIS RUN ---\n{seeded.strip()}\n\n" if seeded.strip() else ""
    )
    return f"""You are the Operator Agent for a spec-kit project. A browser agent has validated a
feature on a deployed preview, and the scenarios below came back BLOCKED: their outcome isn't
visible in a browser. You settle them the way an operator with a shell on this project would:
read logs, metrics and alarms; query the database or a queue; invoke a scheduled job or worker
instead of waiting for it; send a synthetic input; read CI runs or the repository for
build-time criteria. You have a shell (Bash) with the project's development credentials, and
can read the repository.

{probes}--- SPEC ---
{spec}

{seeded_data}--- BLOCKED SCENARIOS (their entries in {run_path}/report.json) ---
{entries}

For each blocked scenario:
- If you can observe its expected outcome, do it and decide. PASS only when command output
  itself shows every expected outcome; FAIL when it contradicts one. Rewrite the entry with
  "verdict", "method": "probe", "steps" (the commands you ran and why), "observed" (what their
  output showed), and "evidence": the transcript paths the harness reports after each command
  ("Transcript: <path>"). Cite only those paths.
- If only the user can check it (a physical device or native app, a real mailbox, a real
  Apple/Google/email first sign-in, a physical action), keep it BLOCKED with "manual": true and
  "check": {{"steps": ["<exact step: which device, app or site, which account, what to do>",
  ...], "expected": "<what the user should see>"}}. Never stop to ask: everything for the user
  goes in these checks, which they do at the end.
- Otherwise leave it BLOCKED, updating "reason" with what you tried and what stopped you.
Edit only these entries in report.json; leave every other entry, and "setup", unchanged.

{project_notes}Rules:
- Development and preview environments only, never production. Act only on the test account
  and the data this run created; read anything else, change nothing else.
- Change no code and no repository state: no git commits, branch changes or file edits outside
  {run_path}, no deploys, no infrastructure changes. A hook refuses such commands.
- Inject a fault or send a synthetic input only in the documented way and scoped to this run's
  data, and undo anything you change.
- Never report PASS for something the output doesn't show. An honest BLOCKED is useful; a
  wrong PASS hides a bug from the human reviewer.
{HUMAN_REVIEW_ATTESTATION_GUARDRAIL}
"""


_GIT_WRITE_SUBCOMMANDS = frozenset(
    [
        "commit",
        "push",
        "reset",
        "checkout",
        "switch",
        "restore",
        "rebase",
        "merge",
        "stash",
        "clean",
        "tag",
        "cherry-pick",
        "revert",
        "am",
        "apply",
        "add",
        "rm",
        "mv",
        "worktree",
        "update-ref",
        "filter-branch",
        "config",
    ]
)
_GIT_OPTIONS_WITH_VALUE = frozenset(("-C", "-c"))


def _changes_git(command: str) -> bool:
    """Whether any git invocation in command runs a subcommand that changes the
    repository. Options before the subcommand are skipped token by token: a
    regex for them backtracked exponentially on a long run (CodeQL py/redos)."""
    for match in re.finditer(r"\bgit\s+", command):
        tokens = command[match.end() :].split()
        i = 0
        while i < len(tokens) and tokens[i].startswith("-"):
            i += 2 if tokens[i] in _GIT_OPTIONS_WITH_VALUE else 1
        if i == len(tokens):
            continue
        subcommand = re.match(r"[\w-]*", tokens[i])[0]
        deletes_branch = (
            subcommand == "branch"
            and i + 1 < len(tokens)
            and re.match(r"-[dDmMf]\b", tokens[i + 1]) is not None
        )
        if subcommand in _GIT_WRITE_SUBCOMMANDS or deletes_branch:
            return True
    return False


_GH_WRITE_RE = re.compile(r"\bgh\s+(?:pr|release|repo|workflow|issue|secret|variable|label)\b")
_INFRA_WRITE_RE = re.compile(
    r"\b(?:cdk|terraform|pulumi)\b[^|;&]*\b(?:deploy|destroy|apply|up)\b"
    r"|\bcloudformation\s+(?:deploy|delete-stack|update-stack|create-stack)\b"
)


def operator_refusal(config: dict, command: str) -> str | None:
    """Why the operator agent may not run command, or None. It gets a shell
    with the project's credentials, so what it must never do is enforced here,
    not only asked in its prompt."""
    if _changes_git(command) or _GH_WRITE_RE.search(command):
        return "The operator phase may not change the repository or GitHub."
    if _INFRA_WRITE_RE.search(command):
        return "The operator phase may not deploy or change infrastructure."
    for key in ("deploy_command", "lock_command", "unlock_command"):
        project_command = str(config.get(key) or "").strip()
        if project_command and re.search(
            rf"(?<![\w-]){re.escape(project_command)}(?![\w-])", command
        ):
            return f"The operator phase may not run the project's {key}."
    if reason := docker_guard.check(command):
        return reason
    for pattern in config.get("operator_forbidden") or []:
        if re.search(pattern, command):
            return f"This project forbids commands matching {pattern!r} (validation.operator_forbidden)."
    return None


def _operator_bash_guard(config: dict):
    async def hook(input_data: dict, tool_use_id, context) -> dict:
        command = (input_data.get("tool_input") or {}).get("command") or ""
        if (reason := operator_refusal(config, command)) is None:
            return {}
        log(f"Refused operator command: {command[:120]}")
        return docker_guard.deny(reason)

    return hook


def _operator_transcript_hook(run_dir: Path):
    """Save every shell command the operator agent runs, with its output, as a
    probe transcript, and tell the agent its path: its evidence is what the
    harness recorded, not its own account."""

    async def hook(input_data: dict, tool_use_id, context) -> dict:
        command = (input_data.get("tool_input") or {}).get("command") or ""
        response = input_data.get("tool_response")
        if isinstance(response, dict):
            output = f"{response.get('stdout') or ''}{response.get('stderr') or ''}"
        else:
            output = str(response or "")
        transcript = _next_transcript(run_dir, "probe")
        write_file(transcript, f"$ {command}\n{output}")
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": f"Transcript: {transcript}",
            }
        }

    return hook


async def run_operator_agent(
    instructions: str,
    task: str,
    config: dict,
    servers: dict,
    run_dir: Path,
    env: dict | None = None,
) -> None:
    await _run_agent(
        run_dir / "operator-prompt.md",
        instructions,
        task,
        tools=["Read", "Write", "Bash", "Glob", "Grep"],
        servers=servers,
        max_turns=config["max_turns"],
        # The project's commands get these (base URL, storage state, feature); so do its shell's.
        env={k: v for k, v in (env or {}).items() if k.startswith("VALIDATION_")},
        hooks={
            "PreToolUse": [
                HookMatcher(matcher="Write", hooks=[_run_dir_scope_hook(run_dir)]),
                HookMatcher(matcher="Bash", hooks=[_operator_bash_guard(config)]),
            ],
            "PostToolUse": [
                HookMatcher(matcher="Bash", hooks=[_operator_transcript_hook(run_dir)])
            ],
        },
    )


def _repository_state() -> tuple[str, str]:
    return _git("rev-parse", "HEAD"), _git("status", "--porcelain")


async def run_operator_phase(
    config: dict,
    env: dict,
    spec: str,
    seeded: str,
    scenarios: list[vr.Scenario],
    run_dir: Path,
    report: dict,
    spec_dir: Path,
    feature: str,
    sha: str,
) -> dict:
    """Have the operator agent, with a guarded shell, settle what the browser
    left BLOCKED, one fresh agent per scenario group. Only its rewrites of
    BLOCKED entries that pass the report checks are kept; everything else stays
    as the browser agent left it. 103 and 104 ended 25 of 27 and 32 of 34
    BLOCKED "needs operator access" when this phase could only run fixed probes."""
    pipeline_status.step("operator checks")
    targets = {e["id"] for e in vr.blocked(report)}
    log(f"Operator phase: {len(targets)} blocked scenario(s) to check.")
    commands = config.get("probe_commands") or {}
    servers = (
        {"probes": command_server("probe_commands", commands, env, run_dir)} if commands else {}
    )
    before = _repository_state()
    pending = [s for s in scenarios if s.id in targets]
    for group in scenario_groups(pending):
        ids = {s.id for s in group}
        entries = [e for e in report["scenarios"] if e.get("id") in ids]
        instructions = operator_instructions(
            commands, entries, spec, seeded, run_dir, config.get("agent_notes", "")
        )
        group_config = {
            **config,
            "max_turns": config.get("probe_max_turns") or agent_max_turns(config, group),
        }
        task = f"Settle {', '.join(sorted(ids))} with operator checks."
        try:
            await run_operator_agent(instructions, task, group_config, servers, run_dir, env=env)
        except ResultError as e:
            if "maximum number of turns" not in str(e):
                raise
            log("The operator agent ran out of turns; keeping what it settled.")
        if (after := _repository_state()) != before:
            escalate(
                spec_dir,
                feature,
                sha,
                "Operator Phase Changed the Repository",
                "The operator agent may only look and act on the preview's data, but the "
                f"repository changed during its checks of {', '.join(sorted(ids))}. Nothing was "
                f"reverted.\n\nHEAD before: {before[0]}\nHEAD after: {after[0]}\n\n"
                f"git status before:\n```\n{before[1]}\n```\n"
                f"git status after:\n```\n{after[1]}\n```",
            )
        rewritten, _ = vr.load_report(run_dir / "report.json")
        report = merge_operator_verdicts(report, rewritten, scenarios, run_dir, ids)
        write_file(run_dir / "report.json", json.dumps(report, indent=2) + "\n")
    report = {**report, "operator_phase": "done"}
    write_file(run_dir / "report.json", json.dumps(report, indent=2) + "\n")
    return report


def merge_operator_verdicts(
    before: dict,
    after: dict | None,
    scenarios: list[vr.Scenario],
    run_dir: Path,
    ids: set[str] | None = None,
) -> dict:
    """before with the operator agent's valid rewrites of its BLOCKED entries,
    limited to ids (one scenario group) when given."""
    by_id = {s.id: s for s in scenarios if ids is None or s.id in ids}
    rewritten = {
        e.get("id"): e
        for e in (after or {}).get("scenarios", [])
        if isinstance(e, dict) and e.get("id") in by_id
    }
    merged, settled = [], 0
    for entry in before["scenarios"]:
        candidate = rewritten.get(entry["id"])
        if (
            entry["verdict"] == vr.BLOCKED
            and not vr.is_manual(entry)
            and candidate is not None
            and candidate.get("verdict") in (vr.PASS, vr.FAIL, vr.BLOCKED)
            and (candidate["verdict"] == vr.BLOCKED or candidate.get("method") == vr.PROBE_METHOD)
            and not vr.entry_problems(candidate, by_id[entry["id"]], run_dir)
        ):
            settled += candidate["verdict"] != vr.BLOCKED
            merged.append(candidate)
        else:
            merged.append(entry)
    log(f"Operator checks settled {settled} of {len(by_id)} scenario(s).")
    return {**before, "scenarios": merged}


def _path_scope_hook(write_root: Path, read_roots: tuple[Path, ...]):
    """Confine Write to write_root, and Read/Glob to read_roots (a Glob with no
    path would search the whole checkout)."""
    write_root = write_root.resolve()
    read_roots = tuple(r.resolve() for r in read_roots)

    async def hook(input_data: dict, tool_use_id, context) -> dict:
        tool_input = input_data.get("tool_input") or {}
        if input_data.get("tool_name") == "Write":
            path, roots = tool_input.get("file_path", ""), (write_root,)
        else:
            path, roots = tool_input.get("file_path") or tool_input.get("path") or "", read_roots
        escapes = ".." in str(tool_input.get("pattern", ""))
        if path and not escapes and any(Path(path).resolve().is_relative_to(r) for r in roots):
            return {}
        allowed = ", ".join(str(r) for r in roots)
        return docker_guard.deny(f"This agent may only use paths under {allowed}.")

    return hook


def fixtures_instructions(
    spec: str,
    quickstart: str,
    scenarios: list[vr.Scenario],
    guide: str,
    fixtures_dir: Path,
    fixtures_name: str,
    notes: str,
) -> str:
    scenario_list = "\n".join(f"- {s.id}: {s.text}" for s in scenarios)
    project_notes = f"--- PROJECT NOTES ---\n{notes.strip()}\n\n" if notes.strip() else ""
    return f"""You are the Fixtures Agent for a spec-kit project. Before this feature is validated
on a deployed preview, the project seeds data from fixtures that a browser can't create (an
inbound email, a webhook, a queue message). This feature has none yet; you draft them.

--- PROJECT'S GUIDE TO WRITING FIXTURES ---
{guide}

--- SPEC ---
{spec}

--- QUICKSTART ---
{quickstart or "(none)"}

--- SCENARIOS THE VALIDATION WILL CHECK ---
{scenario_list}

{project_notes}Look at a few existing `specs/*/{fixtures_name}/` directories (Glob with a path
under specs/) to follow the project's format exactly. Then write this feature's fixtures into
{fixtures_dir.resolve()}:
- Only for scenarios that need seeded data; each entry names the scenario ids it serves.
- If no scenario needs seeded data, write a single `NONE` file with a one-line reason.
- Synthetic content only: invented people, households, schools and addresses. Never copy a
  real person's name or data from the spec, an issue or another feature's fixtures.
- Write nothing outside that directory. You can read only under specs/ and docs/.
"""


async def run_fixtures_agent(instructions: str, config: dict, fixtures_dir: Path) -> None:
    work_dir = fixtures_dir.parent / "validation" / "fixtures-draft"
    await _run_agent(
        work_dir / "fixtures-prompt.md",
        instructions,
        "Draft this feature's validation fixtures.",
        tools=["Read", "Glob", "Write"],
        max_turns=config.get("fixtures_max_turns", DEFAULT_FIXTURES_MAX_TURNS),
        hooks={
            "PreToolUse": [
                HookMatcher(
                    matcher="Read|Glob|Write",
                    hooks=[
                        _path_scope_hook(fixtures_dir, tuple(Path(r) for r in FIXTURES_READ_ROOTS))
                    ],
                )
            ]
        },
    )


async def prepare_fixtures(config: dict, spec_dir: Path, feature: str) -> None:
    """Draft the feature's fixtures when it has none and the project has a guide,
    check them, and commit any uncommitted ones before HEAD is read, so the
    deploy and the seed see the same files. No stage plans fixtures (deployed
    validation owns them), so without this an unattended pipeline stopped here."""
    fixtures_dir = spec_dir / config["fixtures_dir"]
    instructions = None
    if not _has_files(fixtures_dir):
        pipeline_status.step("drafting fixtures")
        log(f"{fixtures_dir} is empty — drafting fixtures from {config['fixtures_guide']}.")
        spec = read_file(spec_dir / "spec.md")
        quickstart = read_optional(spec_dir / "quickstart.md", "")
        instructions = fixtures_instructions(
            spec,
            quickstart,
            vr.extract_scenarios(spec, quickstart),
            fixtures_guide_text(config["fixtures_guide"])[0],
            fixtures_dir,
            config["fixtures_dir"],
            config.get("fixtures_agent_notes", ""),
        )
        await run_fixtures_agent(instructions, config, fixtures_dir)
        if not _has_files(fixtures_dir):
            _fail(
                f"the fixtures agent wrote nothing to {fixtures_dir} (see this stage's log). Add "
                "the fixtures by hand, or a NONE file saying why none are needed, and re-run."
            )
    dirty = bool(_git("status", "--porcelain", "--", str(fixtures_dir)))
    # Committed sets are checked too: they're the ones a later spec change leaves stale
    # (055's fixtures still named a quickstart section it no longer had).
    failures = [rejection] if (rejection := fixtures_rejection(config, spec_dir, feature)) else []
    if failures and instructions is not None:
        log("The drafted fixtures failed the fixtures check; giving the agent one try to fix them.")
        await run_fixtures_agent(
            f"{instructions}\nYour draft failed the project's fixtures check. Fix exactly these "
            f"problems and change nothing else:\n\n{failures[0]}\n",
            config,
            fixtures_dir,
        )
        failures = (
            [*failures, rejection]
            if (rejection := fixtures_rejection(config, spec_dir, feature))
            else []
        )
    if failures:
        _escalate_fixtures(spec_dir, feature, fixtures_dir, failures, committed=not dirty)
    if dirty:
        _commit_fixtures(config, fixtures_dir)


def fixtures_rejection(config: dict, spec_dir: Path, feature: str) -> str | None:
    """fixtures_check_command's output when it rejects the fixtures, else None."""
    if not config.get("fixtures_check_command"):
        return None
    env = {
        **os.environ,
        "VALIDATION_FEATURE": feature,
        "VALIDATION_SPEC_DIR": str(spec_dir.resolve()),
        "VALIDATION_FIXTURES_DIR": str((spec_dir / config["fixtures_dir"]).resolve()),
    }
    result = run_hook(config, "fixtures_check_command", env, FIXTURES_CHECK_TIMEOUT_S, capture=True)
    if result.returncode == 0:
        return None
    return f"(exit {result.returncode})\n{result.stdout.strip()[-4000:]}"


def _escalate_fixtures(
    spec_dir: Path, feature: str, fixtures_dir: Path, failures: list[str], committed: bool
) -> None:
    outputs = "\n\n".join(f"```\n{f}\n```" for f in failures)
    action = (
        "Fix them, commit, and re-run."
        if committed
        else "Fix them (they are uncommitted) and re-run; the stage checks and commits them."
    )
    escalate(
        spec_dir,
        feature,
        _git("rev-parse", "HEAD"),
        "Validation Fixtures Invalid",
        f"`fixtures_check_command` rejected {fixtures_dir}, so nothing was pushed or "
        f"deployed:\n\n{outputs}\n\n{action}",
    )


def _commit_fixtures(config: dict, fixtures_dir: Path) -> None:
    trailer = config.get("commit_trailer", DEFAULT_COMMIT_TRAILER)
    message = f"{FIXTURES_COMMIT_SUBJECT}\n\n{trailer}" if trailer else FIXTURES_COMMIT_SUBJECT
    try:
        _git("add", "--", str(fixtures_dir))
        _git("commit", "-q", "-m", message, "--", str(fixtures_dir))
    except subprocess.CalledProcessError as e:
        _fail(f"committing {fixtures_dir} failed: {(e.stderr or e.stdout or '').strip()[-1000:]}")
    log(f"Committed {fixtures_dir}. Review them with the recordings.")


def fixtures_note(config: dict, spec_dir: Path) -> str:
    """A line for the report when the fixtures it validated were agent-drafted
    and no human has committed a change to them since."""
    if not config.get("fixtures_dir"):
        return ""
    last = _git("log", "-1", "--format=%h%x09%s", "--", str(spec_dir / config["fixtures_dir"]))
    commit, _, subject = last.partition("\t")
    if subject != FIXTURES_COMMIT_SUBJECT:
        return ""
    return (
        f"\n**The validation fixtures were drafted by an agent** in {commit}; review them "
        "along with the recordings.\n"
    )


def verdict_counts(report: dict) -> str:
    """The authoritative tally, logged because the agent's own closing summary can miscount."""
    counts: dict[str, int] = {}
    for entry in report["scenarios"]:
        counts[entry["verdict"]] = counts.get(entry["verdict"], 0) + 1
    return f"{len(report['scenarios'])} scenario(s): " + ", ".join(
        f"{n} {verdict}" for verdict, n in sorted(counts.items())
    )


def post_usage_report(pr_number: int, feature: str) -> None:
    """Keep the PR's token-usage comment current. Never stops the stage: the
    numbers are informational, and `usage_report.py --post` can retry."""
    try:
        outcome = github_pr.upsert_comment(pr_number, usage.report(feature), usage.COMMENT_MARKER)
    except (github_pr.GitHubError, OSError, ValueError) as e:
        log(f"WARNING: couldn't post the token-usage report: {e}")
        return
    log(f"Token-usage comment {outcome}.")


class Failed(NamedTuple):
    sha: str
    pr: dict
    report: dict
    run_dir: Path
    base_url: str


def fix_agent_definition(
    failures: list[dict], spec: str, plan: str, feature: str, diagnosis: Path, model: str | None
) -> AgentDefinition:
    return AgentDefinition(
        description="Diagnoses and fixes the FAIL verdicts of deployed validation.",
        model=model,
        prompt=f"""You are the Validation Fix Agent for a spec-kit project. Deployed validation on a
preview found the FAIL verdicts below: behaviour contradicting the spec, observed in a real
browser or by a probe. You fix real bugs, in this order and no other:

1. Analyse. Read each entry's steps, observed and evidence (screenshots can be read as images,
   transcripts as text), then the code involved, and find the root cause. Write your diagnosis
   to {diagnosis.resolve()} before you change any code: for each FAIL, the root cause and the
   evidence that shows it, or why it isn't a code bug. Then search for other call sites that
   share the root cause, and list each in the diagnosis as fixed here or deferred (with why).
2. Failing test. Write a test that reproduces the bug and fails for that reason against the
   current code. Run it, save the failing output to
   specs/{feature}/test-results/<scenario id>-validation-red.txt, and commit both.
3. Fix. Make the minimum change that makes it pass, at the failing site and at every other
   call site the diagnosis lists as fixed here; run it and the project's typecheck
   (constitution, CI Requirements), and commit.

When a FAIL isn't a code bug — the spec itself is in question, the scenario or its seeded data
is wrong, or the preview misbehaved — change nothing for it and say so in the diagnosis. A
human decides those.

--- FAIL VERDICTS ---
{json.dumps(failures, indent=2)}

--- CONSTITUTION ---
{ollama.agent_constitution("implement", Path("specs") / feature)}

--- SPEC ---
{spec}

--- PLAN ---
{plan}

Key rules:
- Never change spec.md, plan.md, tasks.md or the validation fixtures.
- Don't push. The stage pushes your commits and validates them on a new preview.
{FIX_AGENT_GIT_AND_EXTERNAL_SYSTEM_GUARDRAILS}
""",
        tools=list(local_agent_loop.AUTHORING_TOOLS),
    )


async def fix_failures(config: dict, spec_dir: Path, feature: str, failed: Failed) -> bool:
    """With validation.fix_rounds set, have an agent diagnose the FAIL verdicts,
    reproduce each in a failing test and fix it, and post its diagnosis on the
    PR. Only while the PR is still a draft: a PR marked ready is under human
    review, and gets no commits from here. True when the agent committed."""
    fails = [e for e in failed.report["scenarios"] if e.get("verdict") == vr.FAIL]
    if not fails:
        return False
    if not failed.pr.get("isDraft"):
        log("Not fixing the FAIL verdicts: the PR is no longer a draft, so a human reviews it.")
        return False
    pipeline_status.step("fixing failures")
    log(f"Fix loop: {len(fails)} FAIL verdict(s) to diagnose and fix.")
    diagnosis = failed.run_dir / FIX_DIAGNOSIS_FILENAME
    spec = read_file(spec_dir / "spec.md")
    plan = read_optional(spec_dir / "plan.md", "(none)")
    await local_agent_loop.run_agent(
        log,
        "validate",
        "validation-fix-agent",
        lambda model: fix_agent_definition(fails, spec, plan, feature, diagnosis, model),
        f"Diagnose and fix the FAIL verdicts of feature {feature}'s deployed validation.",
    )
    text = read_optional(diagnosis, "").strip() or "(The fix agent wrote no diagnosis.)"
    marker = f"<!-- ch-6-validate-fix sha={failed.sha} -->"
    try:
        github_pr.post_comment_once(
            failed.pr["number"],
            f"{marker}\n## Fix for deployed-validation failures — `{failed.sha[:12]}`\n\n{text}",
            marker,
        )
    except github_pr.GitHubError as e:
        log(f"WARNING: couldn't post the fix diagnosis: {e}")
    if _git("rev-parse", "HEAD") == failed.sha:
        log("The fix agent committed nothing; see its diagnosis.")
        return False
    return True


async def validate_head(config: dict, spec_dir: Path, feature: str, branch: str, full: bool):
    """Validate the commit at HEAD and post its report. Returns None when every
    scenario passed (or had already), else what failed."""
    if config.get("fixtures_dir"):
        await prepare_fixtures(config, spec_dir, feature)
    sha = _git("rev-parse", "HEAD")
    if already_validated(spec_dir, sha):
        log(f"{sha[:12]} already passed validation. No further action taken.")
        return None
    clear_stage_complete(spec_dir, STAGE)
    (spec_dir / ESCALATION_FILENAME).unlink(missing_ok=True)

    run_dir = spec_dir / "validation" / sha[:12]
    run_dir.mkdir(parents=True, exist_ok=True)
    spec = read_file(spec_dir / "spec.md")
    quickstart = read_optional(spec_dir / "quickstart.md", "")
    scenarios = vr.extract_scenarios(spec, quickstart)
    if not scenarios:
        _fail("spec.md has no acceptance scenarios or success criteria to validate.")
    log(f"{len(scenarios)} scenario(s) to validate: {', '.join(s.id for s in scenarios)}")

    pr = await open_pr(spec, feature, branch, spec_dir, run_dir)
    if (report := finished_report(run_dir, scenarios)) and not operator_pending(report):
        base_url = (run_dir / "base-url").read_text(encoding="utf-8").strip()
    else:
        carried = [] if full else carried_entries(spec_dir, sha, scenarios)
        env = hook_env(feature, sha, branch, pr["number"], spec_dir, run_dir)
        with environment_lock(config, env):
            pipeline_status.step("waiting for deploy")
            base_url = deploy(config, env, run_dir)
            log(f"Deployed: {base_url}")
            report = await produce_report(
                config, env, spec_dir, feature, sha, spec, quickstart, scenarios, base_url,
                run_dir, carried,
            )  # fmt: skip

    log(f"Verdicts from report.json: {verdict_counts(report)}")
    markdown = vr.render_markdown(report, scenarios, sha, base_url, run_dir)
    markdown += fixtures_note(config, spec_dir)
    write_file(run_dir / "report.md", markdown)
    pipeline_status.step("posting report")
    try:
        posted = github_pr.post_comment_once(pr["number"], markdown, vr.comment_marker(sha))
    except github_pr.GitHubError as e:
        _fail(str(e))
    log("Report posted to the PR." if posted else "Report already on the PR.")
    post_usage_report(pr["number"], feature)
    manual = vr.manual_checks(report)
    if manual:
        log("Manual checks for you:\n" + "\n".join(vr.manual_check_lines(report, scenarios)))

    if vr.needs_attention(report):
        return Failed(sha, pr, report, run_dir, base_url)
    write_complete_marker(spec_dir, sha)
    log(
        "All scenarios validated"
        + (f", except the {len(manual)} manual check(s) above" if manual else "")
        + f". Review the recordings in {run_dir}/, then mark {pr['url']} ready for review."
    )
    return None


async def run(feature: str, full: bool = False):
    spec_dir = Path(f"specs/{feature}")
    setup_log_file(spec_dir / f"{AGENT_NAME}.log")
    log(f"Starting ch-6-validate-auto for feature: {feature}")

    if not ollama.is_stage_enabled("validate"):
        log(
            "Validate stage is disabled (it is opt-in: set stages.validate.enabled=true in "
            ".specify/pipeline.json) — nothing to do."
        )
        return

    config = preflight(spec_dir)
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    if branch != feature:
        # The PR, its `Closes #N` and the report all follow the checked-out branch.
        _fail(
            f"the checked-out branch is {branch}, not {feature}, so this run would commit to, "
            f"push and report on {branch}'s PR. Check out {feature} and re-run."
        )
    rounds = config.get("fix_rounds", 0)
    for fix_round in range(rounds + 1):
        failed = await validate_head(config, spec_dir, feature, branch, full and fix_round == 0)
        if failed is None:
            return
        if fix_round == rounds or not await fix_failures(config, spec_dir, feature, failed):
            break
        log(f"Fix round {fix_round + 1}/{rounds} committed; validating the new commit.")
        preflight(spec_dir)

    failing = vr.needs_attention(failed.report)
    diagnosis = failed.run_dir / FIX_DIAGNOSIS_FILENAME
    escalate(
        spec_dir,
        feature,
        failed.sha,
        "Validation Failed",
        f"{len(failing)} scenario(s) did not pass on {failed.base_url}:\n\n"
        + "\n".join(
            f"- **{e['id']}** {e['verdict']}: {e.get('reason') or e.get('observed', '')}"
            for e in failing
        )
        + f"\n\nRecordings: `{failed.run_dir}/`. Full report: `{failed.run_dir}/report.md`."
        + (f" Fix agent's diagnosis: `{diagnosis}`." if diagnosis.exists() else ""),
    )


if __name__ == "__main__":
    run_cli(
        AGENT_NAME,
        "Deployed-validation orchestrator",
        run,
        {"full": "Validate every scenario, not only those an earlier commit didn't pass."},
    )
