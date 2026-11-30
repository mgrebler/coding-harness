"""Run an authoring agent over tasks.md a group of tasks at a time, each group
in a fresh session.

One session for every task let context grow with each task's reads: 078's
implement agent went 27k → 824k tokens over 57 tasks, and most of its cost was
re-reading that context on every turn. A group is the next pending tasks of one
tasks.md phase, capped at GROUP_SIZE (single phases hold up to 61 tasks). What
one session learns reaches the next, and the implement stage, through
code-notes.md in the spec dir."""

import re
from collections.abc import Awaitable, Callable
from pathlib import Path

from agent_common import pipeline_status
from agent_common.files import read_file, read_optional

GROUP_SIZE = 10
MAX_ATTEMPTS = 2
CODE_NOTES_FILENAME = "code-notes.md"
_PHASE_RE = re.compile(r"^##\s")


def next_group(tasks: str, pending: list[str]) -> list[str]:
    """The first pending task and the pending tasks after it in the same phase,
    at most GROUP_SIZE of them."""
    wanted = set(pending)
    group: list[str] = []
    phase = group_phase = None
    for line in tasks.splitlines():
        if _PHASE_RE.match(line):
            phase = line
        elif line in wanted:
            if not group:
                group_phase = phase
            elif phase != group_phase:
                break
            group.append(line)
            if len(group) == GROUP_SIZE:
                break
    return group


def group_brief(feature: str, group: list[str], spec_dir: Path) -> str:
    notes_path = f"specs/{feature}/{CODE_NOTES_FILENAME}"
    notes = read_optional(spec_dir / CODE_NOTES_FILENAME, "").strip()
    earlier = (
        f"Earlier sessions' notes ({notes_path}); go straight to the files and lines they "
        f"name instead of exploring again:\n{notes}\n\n"
        if notes
        else ""
    )
    tasks = "\n".join(line.strip() for line in group)
    return (
        f"Work only on these tasks, in order. Earlier tasks are done and committed; later "
        f"ones belong to a later session.\n{tasks}\n\n{earlier}"
        f"Before you finish, append what the next session needs to {notes_path} and commit "
        "it with your last task: the files and functions each task touched (with line "
        "numbers), test helpers and fixtures used, signatures others will call, and any "
        "decision or gotcha. Facts only, a few lines per task."
    )


async def run_in_groups(
    log,
    feature: str,
    spec_dir: Path,
    step: str,
    pending: Callable[[str], list[str]],
    run_group: Callable[[str, str], Awaitable[None]],
) -> str:
    """Call run_group(tasks_md, brief) for each next group of pending tasks
    until none are pending, and return tasks.md. A group left wholly pending
    gets MAX_ATTEMPTS runs; then the loop stops and the caller decides what
    the remaining tasks mean."""
    attempt, last = 0, None
    while True:
        tasks = read_file(spec_dir / "tasks.md")
        group = next_group(tasks, pending(tasks))
        if not group:
            return tasks
        attempt = attempt + 1 if group == last else 1
        if attempt > MAX_ATTEMPTS:
            return tasks
        last = group
        log(f"{step.capitalize()}: {len(group)} task(s), attempt {attempt}/{MAX_ATTEMPTS}...")
        pipeline_status.step(step, attempt, MAX_ATTEMPTS)
        await run_group(tasks, group_brief(feature, group, spec_dir))
