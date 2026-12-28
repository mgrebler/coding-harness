"""Checking that each [TEST] task's tests fail before the code they test exists.

The test agent used to save each task's failing output to
specs/<feature>/test-results/<TASKID>-red.txt and commit it, and a pattern check
and the test critic then judged that file: the agent wrote the evidence it was
judged on, and sprognoggin alone committed 3,303 of them (31 MB). The
orchestrator now runs the project's own test commands and reads the result."""

import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from agent_common.preflight_checks import TEST_PHASE_SUBJECT_RE, ci_environment_failure
from agent_common.project_conventions import (
    is_slow_check,
    is_test_check,
    looks_like_test_file,
    resolve_ci_commands,
    run_ci_command,
)

# A test commit whose message says one of these holds tests meant to pass from
# the start: a constitution regression-guard exception, or an update to an
# existing test that changes setup only (agent_common/test_updates.py).
EXEMPT_RE = re.compile(r"(?i)regression[- ]guard exception|no red state \(setup-only\)")
_TASK_ID_RE = re.compile(r"\bT\d{3,}\b")
_FAIL_MARKER_RE = re.compile(r"\bFAIL(?:ED)?\b|\bERROR\b|\bfailed\b|" "[\u00d7\u2717\u2718]")
# A verbose reporter's passing line can name a test "reports failed uploads".
_PASS_LINE_RE = re.compile(r"^\s*(?:" "[\u2713\u2714\u221a]" r"|PASS\b|ok\b)")
# Playwright's summary lists failing tests under "  2 failed", one per line,
# with no marker of their own.
_FAILED_BLOCK_RE = re.compile(r"^\s*\d+ failed\s*$")


class RedCheck(NamedTuple):
    problems: list[str]
    environment_failure: str | None = None
    skipped: bool = False


def checked_test_tasks(tasks: str) -> list[str]:
    """The ids of the checked [TEST] tasks in tasks.md, [MANUAL] ones aside."""
    return [
        m[1]
        for line in tasks.splitlines()
        if (m := re.match(r"\s*- \[[xX]\] (T\d+)\b", line))
        and "[TEST]" in line
        and "[MANUAL]" not in line
    ]


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def task_test_files(since: str) -> tuple[dict[str, list[str]], set[str]]:
    """The test files that each task's `test: <TASKID> ...` commits since
    `since` changed and that still exist, and the tasks whose commit message
    declares an exemption."""
    files: dict[str, set[str]] = {}
    exempt: set[str] = set()
    for entry in _git("log", "--format=%H%x00%B%x01", f"{since}..HEAD").split("\x01"):
        sha, _, message = entry.strip().partition("\x00")
        subject = message.splitlines()[0] if message else ""
        if not sha or not TEST_PHASE_SUBJECT_RE.match(subject):
            continue
        changed = [
            p
            for p in _git("show", "--name-only", "--format=", sha).splitlines()
            if p and looks_like_test_file(p) and Path(p).exists()
        ]
        for task_id in _TASK_ID_RE.findall(subject):
            files.setdefault(task_id, set()).update(changed)
            if EXEMPT_RE.search(message):
                exempt.add(task_id)
    return {task_id: sorted(paths) for task_id, paths in files.items()}, exempt


def _path_patterns(path: str) -> list[re.Pattern]:
    """The path and each shorter tail of it, as whole path tokens: a runner
    in a monorepo package prints `tests/x.test.ts` for `packages/api/tests/x.test.ts`.
    A Python file also by its dotted module name, which is how unittest names
    a failing test: `FAIL: test_x (tests.test_app.TestApp.test_x)`."""
    parts = path.split("/")
    tails = ["/".join(parts[i:]) for i in range(len(parts))]
    if path.endswith(".py"):
        modules = path[: -len(".py")].split("/")
        tails += [".".join(modules[i:]) for i in range(len(modules))]
    return [re.compile(rf"(?<![\w./-]){re.escape(tail)}(?![\w-])") for tail in tails]


def failing_lines(output: str) -> str:
    """The lines of a test run's output that report a failure."""
    failing, in_block = [], False
    for line in output.splitlines():
        if _FAILED_BLOCK_RE.match(line):
            in_block = True
        elif in_block and not line.strip():
            in_block = False
        elif in_block or (_FAIL_MARKER_RE.search(line) and not _PASS_LINE_RE.match(line)):
            failing.append(line)
    return "\n".join(failing)


def _mentions(path: str, text: str) -> bool:
    return any(p.search(text) for p in _path_patterns(path))


def _run_until_seen(
    files: set[str],
    commands: list[tuple[str, list[str]]],
    log: Callable[[str], None],
    run: Callable[[list[str]], subprocess.CompletedProcess],
) -> tuple[set[str], set[str], str | None]:
    """Run the quick commands, then the slow ones only if some file is still
    unseen. Returns the failing files, the files no run mentioned, and the
    first environment failure, if any (which ends the runs)."""
    unseen, failing = set(files), set()
    quick = [c for c in commands if not is_slow_check(c[0])]
    slow = [c for c in commands if is_slow_check(c[0])]
    for label, cmd in quick + slow:
        if not unseen:
            break
        log(f"Red-state check: running {label}...")
        result = run(cmd)
        output = f"{result.stdout}\n{result.stderr}"
        if environment := ci_environment_failure(output):
            return failing, unseen, environment
        failed = failing_lines(output)
        seen = {path for path in unseen if _mentions(path, output)}
        failing |= {path for path in seen if _mentions(path, failed)}
        unseen -= seen
    return failing, unseen, None


def _not_red(task_id: str, paths: list[str], unseen: set[str]) -> str:
    passed = [p for p in paths if p not in unseen]
    never_run = [p for p in paths if p in unseen]
    why = []
    if passed:
        why.append(f"passed: {', '.join(passed)}")
    if never_run:
        why.append(f"not run by any test command: {', '.join(never_run)}")
    return f"{task_id}: no test file failed ({'; '.join(why)})"


def check(
    task_ids: list[str],
    since: str,
    log: Callable[[str], None],
    run: Callable[[list[str]], subprocess.CompletedProcess] = run_ci_command,
) -> RedCheck:
    """Run the project's test commands and report each task whose test files
    don't fail: the quick commands first, then the slow ones (e2e and the like)
    only for files the quick ones never ran."""
    files, exempt = task_test_files(since)
    pending = {t: files[t] for t in task_ids if t not in exempt and files.get(t)}
    problems = [
        f"{t}: no `test: {t} ...` commit changes a test file"
        for t in task_ids
        if t not in exempt and not files.get(t)
    ]
    if not pending:
        return RedCheck(problems)
    commands = [(label, cmd) for label, cmd in resolve_ci_commands() if is_test_check(label)]
    if not commands:
        log("Red-state check SKIPPED: no test commands declared in the constitution's CI section.")
        return RedCheck(problems, skipped=True)
    all_files = {path for paths in pending.values() for path in paths}
    failing, unseen, environment = _run_until_seen(all_files, commands, log, run)
    if environment:
        return RedCheck(problems, environment)
    problems += [
        _not_red(task_id, paths, unseen)
        for task_id, paths in pending.items()
        if not any(path in failing for path in paths)
    ]
    return RedCheck(problems)
