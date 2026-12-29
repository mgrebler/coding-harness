"""Unit tests for agent_common/red_state.py: reading which test files a run
reports as failing, and checking each [TEST] task's files fail. Real git repo
in a temp dir, test commands faked; no LLM calls."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / ".claude/agents"))
from agent_common import red_state

# Trimmed from sprognoggin 105's T095 red output.
VITEST = """
 RUN  v5.1.2 /workspace/packages/pipeline

 \u276f |shared| tests/observability/read-logs.test.ts (28 tests | 9 failed) 27ms
       \u00d7 replaces the token with an alternation of the given IDs 7ms
 ✓ |shared| tests/observability/other.test.ts (4 tests) 3ms
 ✓ |shared| tests/observability/verbose.test.ts > reports failed uploads 1ms
"""
PYTEST = "tests/test_ok.py .\nFAILED tests/test_new.py::test_value - assert 1 == 2\n"
PLAYWRIGHT = """
  2 failed
    [chromium] \u203a tests/e2e/csp.spec.ts:10:5 \u203a blocks inline script
    [chromium] \u203a tests/e2e/csp.spec.ts:22:5 \u203a reports a violation
  5 passed (12.3s)
"""


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


class TestFailingLines(unittest.TestCase):
    def _failing(self, output: str, path: str) -> bool:
        return red_state._mentions(path, red_state.failing_lines(output))

    def test_a_monorepo_runner_printing_package_relative_paths(self):
        self.assertTrue(
            self._failing(VITEST, "packages/pipeline/tests/observability/read-logs.test.ts")
        )
        self.assertFalse(
            self._failing(VITEST, "packages/pipeline/tests/observability/other.test.ts")
        )

    def test_a_passing_line_naming_a_failure_is_not_a_failure(self):
        self.assertFalse(self._failing(VITEST, "tests/observability/verbose.test.ts"))

    def test_pytest_and_the_playwright_summary_block(self):
        self.assertTrue(self._failing(PYTEST, "tests/test_new.py"))
        self.assertFalse(self._failing(PYTEST, "tests/test_ok.py"))
        self.assertTrue(self._failing(PLAYWRIGHT, "apps/web/tests/e2e/csp.spec.ts"))

    def test_unittest_names_a_failing_test_by_its_dotted_module(self):
        output = "FAIL: test_value (tests.test_new.TestNew.test_value)\nOK tests.test_old\n"
        self.assertTrue(self._failing(output, "tests/test_new.py"))
        self.assertFalse(self._failing(output, "tests/test_old.py"))

    def test_a_basename_alone_does_not_match_inside_a_longer_path(self):
        self.assertFalse(self._failing("FAIL other/dir/new.test.ts", "tests/new.test.ts"))


class TestCheckedTestTasks(unittest.TestCase):
    def test_checked_test_tasks_only(self):
        tasks = (
            "- [x] T001 [TEST] [US1] write it\n- [ ] T002 [TEST] later\n"
            "- [x] T003 [IMPL] build it\n- [x] T004 [TEST] [MANUAL] on a device\n"
        )
        self.assertEqual(red_state.checked_test_tasks(tasks), ["T001"])


class TestCheck(unittest.TestCase):
    """T001 fails, T002 passes, T003 has no commit, T004 declares a
    regression-guard exception, T005 is an e2e test only the slow run reaches."""

    QUICK = (
        "FAILED packages/api/tests/one.test.ts > rejects it\n"
        "ok packages/api/tests/two.test.ts\nok packages/api/tests/guard.test.ts\n"
    )
    SLOW = "  1 failed\n    [chromium] \u203a tests/e2e/flow.spec.ts:3:1 \u203a signs in\n"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = Path.cwd()
        os.chdir(self.tmp.name)
        _git("init", "-q", "-b", "main")
        _git("config", "user.email", "t@example.com")
        _git("config", "user.name", "t")
        Path("README.md").write_text("x\n")
        _git("add", "-A")
        _git("commit", "-qm", "start")
        self.base = _git("rev-parse", "HEAD").strip()
        self._commit("packages/api/tests/one.test.ts", "test: T001 write failing tests")
        self._commit("packages/api/tests/two.test.ts", "test: T002 write failing tests")
        self._commit(
            "packages/api/tests/guard.test.ts",
            "test: T004 pin today's matching",
            "Regression-guard exception: FR-012 says matching is unchanged",
        )
        self._commit("apps/web/tests/e2e/flow.spec.ts", "test: T005 sign-in flow")
        self.runs: list[str] = []

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def _commit(self, path: str, subject: str, body: str = "") -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text("test\n")
        _git("add", "-A")
        _git("commit", "-qm", subject, *(["-m", body] if body else []))

    def _run(self, cmd: list[str]) -> subprocess.CompletedProcess:
        self.runs.append(cmd[0])
        output = {"unit": self.QUICK, "e2e": self.SLOW}[cmd[0]]
        return subprocess.CompletedProcess(cmd, 1, output, "")

    def _check(self, task_ids, commands=(("Unit tests", ["unit"]), ("E2E tests", ["e2e"]))):
        with patch.object(red_state, "resolve_ci_commands", return_value=list(commands)):
            return red_state.check(task_ids, self.base, lambda _: None, run=self._run)

    def test_each_task_is_judged_on_its_own_files(self):
        result = self._check(["T001", "T002", "T003", "T004", "T005"])
        self.assertEqual(len(result.problems), 2, result.problems)
        self.assertIn(
            "T002: no test file failed (passed: packages/api/tests/two.test.ts)", result.problems
        )
        self.assertIn("T003: no `test: T003 ...` commit changes a test file", result.problems)

    def test_the_slow_run_is_skipped_when_the_quick_one_reached_every_file(self):
        self.assertEqual(self._check(["T001"]).problems, [])
        self.assertEqual(self.runs, ["unit"])

    def test_a_file_no_command_runs_is_reported_as_never_run(self):
        result = self._check(["T005"], commands=[("Unit tests", ["unit"])])
        self.assertIn(
            "not run by any test command: apps/web/tests/e2e/flow.spec.ts", result.problems[0]
        )

    def test_typecheck_and_lint_are_not_run(self):
        commands = [("Typecheck", ["tsc"]), ("Lint", ["eslint"]), ("Unit tests", ["unit"])]
        self._check(["T001"], commands=commands)
        self.assertEqual(self.runs, ["unit"])

    def test_an_environment_failure_stops_the_check(self):
        self.QUICK = "Error: connect ECONNREFUSED 127.0.0.1:5432\n"
        result = self._check(["T001"])
        self.assertIn("ECONNREFUSED", result.environment_failure)

    def test_no_test_command_skips_the_check(self):
        result = self._check(["T001"], commands=[("Lint", ["eslint"])])
        self.assertTrue(result.skipped)
        self.assertEqual(self.runs, [])


if __name__ == "__main__":
    unittest.main()
