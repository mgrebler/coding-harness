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
_TASK_ID_RE = re.compile(r"\bT\d{3,}\b")
_DEPENDS_ON_RE = re.compile(r"(?i)\bdepends on\s+(T\d+(?:\s*(?:,|and|&)\s*T\d+)*)")


def _task_id(line: str) -> str | None:
    match = _TASK_ID_RE.search(line)
    return match[0] if match else None


def _dependencies(line: str) -> set[str]:
    match = _DEPENDS_ON_RE.search(line)
    return set(_TASK_ID_RE.findall(match[1])) if match else set()


def next_group(tasks: str, pending: list[str]) -> list[str]:
    """The first ready pending task and the ready pending tasks after it in the
    same phase, at most GROUP_SIZE of them. A task is ready when none of the
    tasks its "depends on" clause names is still pending, unless that task is
    earlier in the same group: in file order alone, 088 sent T009 twice to an
    agent that rightly refused it, since its dependency T019 sat two phases
    later. With no ready task (a cycle, a mistyped id), file order is kept."""
    wanted = set(pending)
    waiting_on = {_task_id(line) for line in pending} - {None}
    lines = [(line, _PHASE_RE.match(line) is not None) for line in tasks.splitlines()]
    for respect_dependencies in (True, False):
        group: list[str] = []
        grouped: set[str] = set()
        phase = group_phase = None
        for line, is_phase in lines:
            if is_phase:
                phase = line
                continue
            if line not in wanted:
                continue
            if respect_dependencies and _dependencies(line) & (waiting_on - grouped):
                continue
            if not group:
                group_phase = phase
            elif phase != group_phase:
                break
            group.append(line)
            grouped.add(_task_id(line))
            if len(group) == GROUP_SIZE:
                break
        if group:
            return group
    return []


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


def stuck_reasons(spec_dir: Path, lines: list[str], limit: int = 400) -> list[str]:
    """The latest code-notes.md section about each of these task lines, for a
    stop that would otherwise list only the tasks left unchecked: 088's agent
    noted "Do T019 first, then T009" there, and the stop didn't say so."""
    sections = re.split(r"(?m)^(?=##\s)", read_optional(spec_dir / CODE_NOTES_FILENAME, ""))
    reasons = []
    for line in lines:
        task_id = _task_id(line)
        about = [
            sec
            for sec in sections
            if task_id
            and sec.startswith("##")
            and task_id in _TASK_ID_RE.findall(sec.splitlines()[0])
        ]
        if about:
            text = " ".join(about[-1].removeprefix("##").split())
            reasons.append(text[:limit] + ("…" if len(text) > limit else ""))
    return reasons


def _progress(
    tasks: str, group: list[str], pending: Callable[[str], list[str]], attempt: int
) -> str:
    """The group's task range and how much of the stage is done, e.g. "T021..T030
    (20/57 done)": "1/2" (the attempt) used to read like halfway for most of a stage."""
    ids = [task_id for line in group if (task_id := _task_id(line))]
    span = f"{ids[0]}..{ids[-1]}" if len(ids) > 1 else "".join(ids)
    total = len(pending(re.sub(r"(?m)^(\s*-\s*)\[[xX]\]", r"\1[ ]", tasks)))
    done = total - len(pending(tasks))
    retry = ", retry" if attempt > 1 else ""
    return f"{span} ({done}/{total} done{retry})"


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
        pipeline_status.step(step, detail=_progress(tasks, group, pending, attempt))
        await run_group(tasks, group_brief(feature, group, spec_dir))
