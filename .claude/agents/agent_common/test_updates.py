"""Settling the test updates the implementation stage finds.

When ch-4 finds that existing tests pin behaviour the feature changes, the
test phase owns the change, so ch-4 used to stop for a human every time: 19
stops in 17 of sprognoggin's 23 features over 077-104. ch-4 now adds a
[TEST] task per affected file and has the test agent make the updates as
test-phase commits. The implementation already exists by then, so each
update's red state is checked against the stage's start-commit source,
which start_commit_source puts back in place for the length of a command
(run_against_start.py is the agent's way in)."""

import contextlib
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

from agent_common import red_state
from agent_common.preflight_checks import TEST_PHASE_SUBJECT_RE
from agent_common.project_conventions import looks_like_test_file

UPDATES_PHASE = "Test updates found during implementation"
SETUP_ONLY_DECLARATION = "No red state (setup-only)"
_TASK_ID_RE = re.compile(r"\bT(\d{3,})\b")
_NOTE_RE = re.compile(r"^-\s+`?([^\s`:()]+\.[A-Za-z0-9]+)`?(?:\s*\([^)]*\))?\s*:\s*(.*)$")
_REASON_CHARS = 200


class DirtySourceError(RuntimeError):
    """Uncommitted changes to the source start_commit_source would replace."""


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def _is_source(path: str) -> bool:
    return not path.startswith("specs/") and not looks_like_test_file(path)


def _source_changes(base: str) -> dict[str, list[str]]:
    """The source files changed between base and HEAD, by how: "A"dded,
    "D"eleted or "M"odified."""
    changes: dict[str, list[str]] = {"A": [], "D": [], "M": []}
    for line in _git("diff", "--name-status", "--no-renames", base, "HEAD").splitlines():
        status, _, path = line.partition("\t")
        if _is_source(path):
            changes["A" if status == "A" else "D" if status == "D" else "M"].append(path)
    return changes


@contextlib.contextmanager
def start_commit_source(base: str) -> Iterator[None]:
    """Put back base's version of every source file (not a test, not under
    specs/) that changed since base, and HEAD's again on the way out, however
    the block ends. Test files are left as they are, committed or not, so an
    updated test runs against the code from before the implementation."""
    changes = _source_changes(base)
    paths = [p for group in changes.values() for p in group]
    if paths and (dirty := _git("status", "--porcelain", "--", *paths)):
        raise DirtySourceError(f"commit or discard these source changes first:\n{dirty}")
    aside = Path(tempfile.mkdtemp(prefix="start-source-"))
    try:
        for path in changes["A"]:
            (aside / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.move(path, aside / path)
        for path in changes["M"] + changes["D"]:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            blob = subprocess.run(
                ["git", "show", f"{base}:{path}"], check=True, capture_output=True
            )
            Path(path).write_bytes(blob.stdout)
        yield
    finally:
        if changes["M"]:
            _git("checkout", "HEAD", "--", *changes["M"])
        for path in changes["D"]:
            Path(path).unlink(missing_ok=True)
        for path in changes["A"]:
            if (aside / path).exists():
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                shutil.move(aside / path, path)
        shutil.rmtree(aside, ignore_errors=True)


def files_to_update(notes: str, edits: dict[str, list[str]]) -> dict[str, list[str]]:
    """The test files to update, each with the reasons given: from the
    `- <file>: <reason>` lines of test-updates-needed.md, and from the test
    cases the implementation edited itself."""
    files: dict[str, list[str]] = {}
    for line in notes.splitlines():
        if match := _NOTE_RE.match(line.strip()):
            files.setdefault(match[1], []).append(match[2].strip())
    for path in edits:
        files.setdefault(path, []).append("edited during implementation; redo it as a test update")
    return files


def add_update_tasks(tasks: str, files: dict[str, list[str]]) -> tuple[str, list[tuple[str, str]]]:
    """tasks.md with an unchecked [TEST] task per file appended under the
    UPDATES_PHASE heading, numbered after the highest task id, and the
    (task id, file) pairs added."""
    ids = [int(n) for n in _TASK_ID_RE.findall(tasks)]
    width = max((len(n) for n in _TASK_ID_RE.findall(tasks)), default=3)
    next_id = max(ids, default=0) + 1
    added, lines = [], []
    for offset, (path, reasons) in enumerate(sorted(files.items())):
        task_id = f"T{next_id + offset:0{width}d}"
        reason = "; ".join(r[:_REASON_CHARS] for r in reasons if r)
        lines.append(f"- [ ] {task_id} [TEST] Update `{path}`: {reason}")
        added.append((task_id, path))
    heading = f"## {UPDATES_PHASE}"
    text = tasks.rstrip("\n") + "\n"
    if heading not in tasks:
        text += f"\n{heading}\n\n"
    return text + "\n".join(lines) + "\n", added


def update_problems(
    spec_dir: Path,
    since: str,
    base: str,
    added: list[tuple[str, str]],
    log: Callable[[str], None],
) -> list[str]:
    """What keeps the test agent's update from settling the stop: work left
    uncommitted, a commit since `since` that isn't a test-phase commit or
    touches more than tests and specs/, an added task left unchecked, or an
    updated test that passes against the code from before the implementation
    (base) without declaring itself setup-only."""
    problems = [
        f"left uncommitted: {line[3:]}"
        for line in _git("status", "--porcelain").splitlines()
        if not line[3:].startswith("specs/")
    ]
    for entry in _git("log", "--format=%H %s", f"{since}..HEAD").splitlines():
        sha, _, subject = entry.partition(" ")
        if not TEST_PHASE_SUBJECT_RE.match(subject):
            problems.append(f"{sha[:12]} is not a test-phase commit (`test: ...`): {subject}")
        changed = _git("show", "--name-only", "--format=", sha).splitlines()
        if others := [p for p in changed if p and _is_source(p)]:
            problems.append(f"{sha[:12]} changed a non-test file: {', '.join(others)}")
    tasks = (spec_dir / "tasks.md").read_text(encoding="utf-8")
    for task_id, _ in added:
        if not re.search(rf"(?m)^\s*- \[[xX]\] {task_id}\b", tasks):
            problems.append(f"{task_id} is not checked in tasks.md")
    if problems:
        return problems
    with start_commit_source(base):
        result = red_state.check([task_id for task_id, _ in added], since, log)
    if result.environment_failure:
        return [f"the test run failed on its environment: {result.environment_failure}"]
    return result.problems
