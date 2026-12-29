"""Unit tests for agent_common/test_updates.py: running a command against the
implementation stage's start-commit source, the tasks it adds for test
updates, and the checks on the agent's updates. Real git repos in temp dirs;
no LLM calls."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / ".claude/agents"))
from agent_common import red_state, test_updates

AGENTS = Path(__file__).parent.parent.parent / ".claude/agents"


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


class _RepoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = Path.cwd()
        os.chdir(self.tmp.name)
        _git("init", "-q", "-b", "main")
        _git("config", "user.email", "t@example.com")
        _git("config", "user.name", "t")
        Path("src").mkdir()
        Path("src/app.py").write_text("VALUE = 1\n")
        Path("src/gone.py").write_text("OLD = True\n")
        Path("tests").mkdir()
        Path("tests/test_app.py").write_text("old test\n")
        _git("add", "-A")
        _git("commit", "-qm", "start")
        self.base = _git("rev-parse", "HEAD").strip()
        Path("src/app.py").write_text("VALUE = 2\n")
        Path("src/new.py").write_text("NEW = True\n")
        Path("src/gone.py").unlink()
        Path("specs/001-x").mkdir(parents=True)
        Path("specs/001-x/tasks.md").write_text("tasks\n")
        Path("tests/test_app.py").write_text("updated test\n")
        _git("add", "-A")
        _git("commit", "-qm", "feat: implement")

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def assert_head_source(self):
        self.assertEqual(Path("src/app.py").read_text(), "VALUE = 2\n")
        self.assertEqual(Path("src/new.py").read_text(), "NEW = True\n")
        self.assertFalse(Path("src/gone.py").exists())
        self.assertEqual(_git("status", "--porcelain"), "")


class TestStartCommitSource(_RepoCase):
    def test_source_is_the_start_commits_and_tests_and_specs_stay(self):
        with test_updates.start_commit_source(self.base):
            self.assertEqual(Path("src/app.py").read_text(), "VALUE = 1\n")
            self.assertFalse(Path("src/new.py").exists())
            self.assertEqual(Path("src/gone.py").read_text(), "OLD = True\n")
            self.assertEqual(Path("tests/test_app.py").read_text(), "updated test\n")
            self.assertTrue(Path("specs/001-x/tasks.md").exists())
        self.assert_head_source()

    def test_head_source_comes_back_after_an_error(self):
        with self.assertRaises(RuntimeError), test_updates.start_commit_source(self.base):
            raise RuntimeError("boom")
        self.assert_head_source()

    def test_uncommitted_source_changes_are_refused(self):
        Path("src/app.py").write_text("VALUE = 3\n")
        with (
            self.assertRaises(test_updates.DirtySourceError),
            test_updates.start_commit_source(self.base),
        ):
            pass
        self.assertEqual(Path("src/app.py").read_text(), "VALUE = 3\n")

    def test_an_uncommitted_test_edit_is_allowed_and_kept(self):
        Path("tests/test_app.py").write_text("work in progress\n")
        with test_updates.start_commit_source(self.base):
            self.assertEqual(Path("src/app.py").read_text(), "VALUE = 1\n")
        self.assertEqual(Path("tests/test_app.py").read_text(), "work in progress\n")
        self.assertEqual(Path("src/app.py").read_text(), "VALUE = 2\n")


class TestRunAgainstStartCli(_RepoCase):
    def _cli(self, *command: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(AGENTS / "run_against_start.py"), self.base, "--", *command],
            capture_output=True,
            text=True,
        )

    def test_the_command_sees_the_start_source_and_its_exit_code_is_kept(self):
        result = self._cli(
            sys.executable, "-c", "import sys; print(open('src/app.py').read()); sys.exit(3)"
        )
        self.assertEqual(result.returncode, 3)
        self.assertIn("VALUE = 1", result.stdout)
        self.assertIn(self.base[:12], result.stdout)
        self.assert_head_source()


# A stand-in test command: the updated test fails while the start commit's
# source (VALUE = 1) is in place, and passes on the implementation's.
_RED_ON_START = (
    "import sys\n"
    "if 'VALUE = 1' in open('src/app.py').read():\n"
    "    print('FAILED tests/test_app.py::test_value - assert 1 == 2'); sys.exit(1)\n"
    "print('tests/test_app.py .  [100%]')\n"
)
_ALWAYS_GREEN = "print('tests/test_app.py .  [100%]')"


class TestUpdateProblems(_RepoCase):
    def setUp(self):
        super().setUp()
        self.spec_dir = Path("specs/001-x")
        self.since = _git("rev-parse", "HEAD").strip()
        self.command = _RED_ON_START

    def _update(self, subject="test: T003 update app test", extra=None, body=""):
        Path("tests/test_app.py").write_text("newer test\n")
        (self.spec_dir / "tasks.md").write_text("- [x] T003 [TEST] Update `tests/test_app.py`\n")
        if extra:
            Path(extra).write_text("changed\n")
        _git("add", "-A")
        _git("commit", "-qm", subject, *(["-m", body] if body else []))

    def _problems(self):
        commands = [("Unit tests", [sys.executable, "-c", self.command])]
        with patch.object(red_state, "resolve_ci_commands", return_value=commands):
            return test_updates.update_problems(
                self.spec_dir, self.since, self.base, [("T003", "x")], lambda _: None
            )

    def test_an_update_that_fails_on_the_start_source_is_fine(self):
        self._update()
        self.assertEqual(self._problems(), [])
        self.assert_head_source()

    def test_each_shortfall_is_reported(self):
        cases = (
            ({"subject": "fix: T003 update"}, "not a test-phase commit"),
            ({"extra": "src/app.py"}, "changed a non-test file"),
        )
        for kwargs, problem in cases:
            with self.subTest(**kwargs):
                _git("reset", "-q", "--hard", self.since)
                self._update(**kwargs)
                self.assertTrue(any(problem in p for p in self._problems()), self._problems())

    def test_an_update_that_passes_on_the_start_source_is_reported(self):
        self.command = _ALWAYS_GREEN
        self._update()
        problems = self._problems()
        self.assertTrue(any("passed: tests/test_app.py" in p for p in problems), problems)

    def test_a_declared_setup_only_update_needs_no_failure(self):
        self.command = _ALWAYS_GREEN
        self._update(body=f"{test_updates.SETUP_ONLY_DECLARATION}: the helper was misspelt")
        self.assertEqual(self._problems(), [])

    def test_unchecked_task_and_uncommitted_work(self):
        (self.spec_dir / "tasks.md").write_text("- [ ] T003 [TEST] Update\n")
        Path("tests/test_app.py").write_text("half done\n")
        problems = self._problems()
        self.assertTrue(any("T003 is not checked" in p for p in problems), problems)
        self.assertTrue(any("uncommitted" in p for p in problems), problems)


class TestAddUpdateTasks(unittest.TestCase):
    TASKS = (
        "# Tasks\n## Phase 2: User Story 1\n- [x] T001 [TEST] [US1] write it\n"
        "- [x] T002 [IMPL] [US1] build it (depends on T001)\n"
    )

    def test_one_test_task_per_file_numbered_after_the_last(self):
        tasks, added = test_updates.add_update_tasks(
            self.TASKS,
            {
                "tests/a.test.ts": ["pins the old tab names"],
                "tests/b.test.ts": ["helper typo", "pins ISO dates"],
            },
        )
        self.assertEqual([t for t, _ in added], ["T003", "T004"])
        self.assertIn(f"## {test_updates.UPDATES_PHASE}", tasks)
        self.assertIn("- [ ] T003 [TEST] Update `tests/a.test.ts`: pins the old tab names", tasks)
        self.assertIn("- [ ] T004 [TEST] Update `tests/b.test.ts`: helper typo; pins ISO", tasks)

    def test_files_from_notes_and_edits(self):
        notes = (
            "# Test updates needed\n"
            "- packages/web/tests/Home.test.tsx: Home > tabs: 094 FR-021 drops them\n"
            "- packages/api/tests/a.test.ts (typecheck only): wrong role name\n"
            "not a bullet\n"
        )
        files = test_updates.files_to_update(notes, {"packages/web/tests/x.e2e.ts": ["-  old"]})
        self.assertEqual(
            sorted(files),
            [
                "packages/api/tests/a.test.ts",
                "packages/web/tests/Home.test.tsx",
                "packages/web/tests/x.e2e.ts",
            ],
        )
        self.assertEqual(
            files["packages/web/tests/Home.test.tsx"], ["Home > tabs: 094 FR-021 drops them"]
        )


if __name__ == "__main__":
    unittest.main()
