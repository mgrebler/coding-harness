"""Unit tests for ch_4_implement_auto.py's _run_implementation_agent — the bounded
retry-then-hard-fail behaviour added for FOLLOWUP_HARNESS.md Bug 3 (a backgrounded,
never-awaited impl-agent call silently truncated the implementation and let the
script proceed straight into a doomed CI run). No LLM calls (local_agent_loop.
run_generation is mocked)."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / ".claude/agents"))
import ch_4_implement_auto as impl_auto


def _write_tasks(spec_dir: Path, content: str) -> None:
    (spec_dir / "tasks.md").write_text(content, encoding="utf-8")


def _write_feature_files(spec_dir: Path) -> None:
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "spec.md").write_text("spec", encoding="utf-8")
    (spec_dir / "plan.md").write_text("plan", encoding="utf-8")
    (spec_dir / "tasks.md").write_text("- [ ] T001 [IMPL] todo\n", encoding="utf-8")


class TestPreflight(unittest.TestCase):
    """preflight()'s test-gate branch: skipped entirely when the test stage
    is disabled via .specify/pipeline.json, enforced as before otherwise."""

    def test_skips_test_gate_check_when_test_stage_disabled(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            spec_dir = root / "specs" / "some-feature"
            _write_feature_files(spec_dir)
            config_dir = root / ".specify"
            config_dir.mkdir()
            (config_dir / "pipeline.json").write_text(
                json.dumps({"stages": {"test": {"enabled": False}}}), encoding="utf-8"
            )

            orig_cwd = Path.cwd()
            try:
                os.chdir(root)
                impl_auto.preflight(spec_dir, "some-feature")  # must not raise/exit
            finally:
                os.chdir(orig_cwd)

    def test_exits_when_test_stage_enabled_and_no_passing_result(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            spec_dir = root / "specs" / "some-feature"
            _write_feature_files(spec_dir)
            # No .specify/pipeline.json at all — test stage defaults to enabled.

            orig_cwd = Path.cwd()
            try:
                os.chdir(root)
                with self.assertRaises(SystemExit) as cm:
                    impl_auto.preflight(spec_dir, "some-feature")
            finally:
                os.chdir(orig_cwd)

            self.assertEqual(cm.exception.code, 1)


class TestRunImplementationAgent(unittest.IsolatedAsyncioTestCase):
    async def test_skips_agent_when_all_tasks_already_checked(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            tasks = "- [x] T001 [IMPL] done\n"
            with patch.object(
                impl_auto.local_agent_loop, "run_generation", new=AsyncMock()
            ) as mock_run:
                result = await impl_auto._run_implementation_agent(
                    "some-feature", spec_dir, "constitution", "spec", "plan", tasks, "quality"
                )

            mock_run.assert_not_called()
            self.assertEqual(result, tasks)

    async def test_completes_on_first_attempt(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            _write_tasks(spec_dir, "- [ ] T001 [IMPL] todo\n")

            async def fake_run_generation(*_args, **_kwargs):
                _write_tasks(spec_dir, "- [x] T001 [IMPL] done\n")

            with patch.object(
                impl_auto.local_agent_loop,
                "run_generation",
                new=AsyncMock(side_effect=fake_run_generation),
            ) as mock_run:
                result = await impl_auto._run_implementation_agent(
                    "some-feature",
                    spec_dir,
                    "constitution",
                    "spec",
                    "plan",
                    "- [ ] T001 [IMPL] todo\n",
                    "quality",
                )

            self.assertEqual(mock_run.await_count, 1)
            self.assertEqual(result, "- [x] T001 [IMPL] done\n")

    async def test_retries_once_when_first_attempt_leaves_tasks_unchecked(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            _write_tasks(spec_dir, "- [ ] T001 [IMPL] todo\n")

            calls = []

            async def fake_run_generation(
                _log, _stage, *, claude_fallback, system_prompt, user_prompt
            ):
                calls.append(1)
                if len(calls) >= 2:
                    _write_tasks(spec_dir, "- [x] T001 [IMPL] done\n")

            with patch.object(
                impl_auto.local_agent_loop,
                "run_generation",
                new=AsyncMock(side_effect=fake_run_generation),
            ) as mock_run:
                result = await impl_auto._run_implementation_agent(
                    "some-feature",
                    spec_dir,
                    "constitution",
                    "spec",
                    "plan",
                    "- [ ] T001 [IMPL] todo\n",
                    "quality",
                )

            self.assertEqual(mock_run.await_count, 2)
            self.assertEqual(result, "- [x] T001 [IMPL] done\n")

    async def test_waits_for_a_human_when_tasks_still_unchecked_after_both_attempts(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            _write_tasks(spec_dir, "- [ ] T001 [IMPL] todo\n")
            (spec_dir / "code-notes.md").write_text("## T001 [IMPL] BLOCKED\n- Do T019 first.\n")

            with (
                patch.object(impl_auto.local_agent_loop, "run_generation", new=AsyncMock()),
                patch.object(impl_auto, "log") as log,
                self.assertRaises(SystemExit) as cm,
            ):
                await impl_auto._run_implementation_agent(
                    "some-feature",
                    spec_dir,
                    "constitution",
                    "spec",
                    "plan",
                    "- [ ] T001 [IMPL] todo\n",
                    "quality",
                )

            self.assertEqual(cm.exception.code, impl_auto.HUMAN_ACTION_EXIT_CODE)
            logged = "\n".join(str(c.args[0]) for c in log.call_args_list)
            self.assertIn("Do T019 first.", logged)


if __name__ == "__main__":
    unittest.main()


class TestCiGate(unittest.IsolatedAsyncioTestCase):
    async def test_no_ci_commands_reports_skipped_not_passed(self):
        """specs/004, 005: "All CI checks passed" was logged with nothing run."""
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            with (
                patch.object(impl_auto, "_build_ci_commands", return_value=[]),
                patch.object(impl_auto, "_run_commands") as run_commands,
            ):
                outcome = await impl_auto._ci_gate(
                    "feat", spec_dir, "c", "s", "p", "base", include_slow=True
                )
            run_commands.assert_not_called()
            self.assertIn("SKIPPED", outcome)
            followup = (spec_dir / "FOLLOWUP-non-blocking-concerns.md").read_text()
            self.assertIn("CI was not run", followup)

    async def test_failure_gets_one_fix_attempt_then_passes(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            _write_tasks(spec_dir, "- [x] T001 [IMPL] done\n")
            with (
                patch.object(impl_auto, "_build_ci_commands", return_value=[("unit", ["x"])]),
                patch.object(
                    impl_auto,
                    "_run_commands",
                    side_effect=[impl_auto.CiRun(False, "boom"), impl_auto.CiRun(True, "")],
                ),
                patch.object(impl_auto, "_run_ci_fix_agent", new=AsyncMock()) as fix,
                patch.object(impl_auto, "_settle_test_updates", new=AsyncMock(return_value=False)),
            ):
                outcome = await impl_auto._ci_gate(
                    "feat", spec_dir, "c", "s", "p", "base", include_slow=False
                )
            fix.assert_awaited_once()
            self.assertEqual(outcome, "All CI checks passed")

    async def test_test_updates_are_settled_before_the_rerun(self):
        """094: the fix agent edited 12 specs pinning old UI; the stop came only after CI."""
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            _write_tasks(spec_dir, "- [x] T001 [IMPL] done\n")
            order = []

            def ci(_commands):
                order.append("ci")
                return impl_auto.CiRun(len(order) > 1, "boom")

            async def settle(*_):
                order.append("settle")
                return True

            with (
                patch.object(impl_auto, "_build_ci_commands", return_value=[("unit", ["x"])]),
                patch.object(impl_auto, "_run_commands", side_effect=ci),
                patch.object(impl_auto, "_run_ci_fix_agent", new=AsyncMock()),
                patch.object(impl_auto, "_settle_test_updates", new=AsyncMock(side_effect=settle)),
                patch.object(impl_auto, "log"),
            ):
                await impl_auto._ci_gate("feat", spec_dir, "c", "s", "p", "base", include_slow=True)
            self.assertEqual(order, ["ci", "settle", "ci"])


class TestCiOutputTail(unittest.TestCase):
    def test_short_output_is_unchanged(self):
        self.assertEqual(impl_auto._tail("one\ntwo"), "one\ntwo")

    def test_long_output_keeps_the_end_and_says_what_was_cut(self):
        output = "\n".join(f"line {i}" for i in range(5000))
        tail = impl_auto._tail(output)
        self.assertTrue(tail.endswith("line 4999"))
        self.assertIn("earlier characters omitted", tail)
        self.assertLessEqual(len(tail.splitlines()), impl_auto._CI_OUTPUT_TAIL_LINES + 1)


class TestCiEnvironmentStops(unittest.IsolatedAsyncioTestCase):
    async def _gate(self, *runs, allowed=None):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            _write_tasks(spec_dir, "- [x] T001 [IMPL] done\n")
            with (
                patch.object(impl_auto, "_build_ci_commands", return_value=[("unit", ["x"])]),
                patch.object(impl_auto, "_run_commands", side_effect=list(runs)),
                patch.object(impl_auto, "_run_ci_fix_agent", new=AsyncMock()) as fix,
                patch.object(impl_auto, "_settle_test_updates", new=AsyncMock(return_value=False)),
                patch.object(
                    impl_auto.ollama, "load_allowed_skipped_tests", return_value=allowed or []
                ),
            ):
                try:
                    await impl_auto._ci_gate(
                        "feat", spec_dir, "c", "s", "p", "base", include_slow=False
                    )
                    code = None
                except SystemExit as e:
                    code = e.code
            return code, fix

    async def test_environment_failure_waits_without_a_fix_attempt(self):
        """024, 045: Postgres ECONNREFUSED went to the code-fix agent."""
        run = impl_auto.CiRun(False, "boom", "connect ECONNREFUSED 127.0.0.1:5432")
        code, fix = await self._gate(run)
        self.assertEqual(code, impl_auto.HUMAN_ACTION_EXIT_CODE)
        fix.assert_not_awaited()

    async def test_wholly_skipped_suites_wait_unless_allowed(self):
        """045: 310 Postgres-backed tests skipped for want of DATABASE_URL, reported PASS."""
        run = impl_auto.CiRun(True, "", skipped_files=("tests/db/create-list-clubs.test.ts",))
        code, _ = await self._gate(run)
        self.assertEqual(code, impl_auto.HUMAN_ACTION_EXIT_CODE)
        code, _ = await self._gate(run, allowed=["tests/db/*"])
        self.assertIsNone(code)


class TestSettleTestUpdates(unittest.TestCase):
    def test_the_ci_fix_agent_notes_test_updates_only_with_a_test_stage(self):
        """094: the CI-fix agent edited existing specs instead of noting them."""

        def prompt(enabled):
            return impl_auto.ci_fix_agent_definition(
                "c", "s", "p", "t", "boom", test_stage_enabled=enabled
            ).prompt

        self.assertIn(impl_auto.TEST_UPDATES_FILENAME, prompt(True))
        self.assertNotIn(impl_auto.TEST_UPDATES_FILENAME, prompt(False))

    def _settle(self, spec_dir, notes="", edits=None, problems=(), review=()):
        if notes:
            (spec_dir / impl_auto.TEST_UPDATES_FILENAME).write_text(notes)
        _write_tasks(spec_dir, "## Phase 2\n- [x] T001 [TEST] a\n- [x] T002 [IMPL] b\n")
        with (
            patch.object(impl_auto, "test_case_edits", return_value=edits or {}) as find_edits,
            patch.object(impl_auto.ollama, "is_stage_enabled", return_value=True),
            patch.object(impl_auto.git, "head_commit", side_effect=["since", "settled"]),
            patch.object(impl_auto, "_restore_test_files") as restore,
            patch.object(impl_auto.local_agent_loop, "run_agent", new=AsyncMock()) as agent,
            patch.object(impl_auto.test_updates, "update_problems", return_value=list(problems)),
            patch.object(
                impl_auto, "_review_test_updates", new=AsyncMock(return_value=list(review))
            ),
            patch.object(impl_auto, "log"),
        ):
            settled = asyncio.run(impl_auto._settle_test_updates("feat", spec_dir, "base"))
        return settled, agent, restore, find_edits

    def test_noted_updates_become_test_tasks_for_the_test_agent(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            settled, agent, restore, _ = self._settle(
                spec_dir,
                notes="- tests/nav.test.ts: shows four sections: Settings replaces Family\n",
                edits={"tests/old.spec.ts": ["-  expect(tabs).toHaveCount(3)"]},
            )
            self.assertTrue(settled)
            tasks = (spec_dir / "tasks.md").read_text()
            self.assertIn("- [ ] T003 [TEST] Update `tests/nav.test.ts`", tasks)
            self.assertIn("- [ ] T004 [TEST] Update `tests/old.spec.ts`", tasks)
            restore.assert_called_once_with("base", ["tests/old.spec.ts"])
            brief = agent.await_args.args[4]
            self.assertIn("run_against_start.py base --", brief)
            self.assertIn("T003", brief)
            self.assertFalse((spec_dir / impl_auto.TEST_UPDATES_FILENAME).exists())
            self.assertEqual(
                (spec_dir / impl_auto.TEST_UPDATES_SETTLED_FILENAME).read_text().strip(), "settled"
            )

    def test_a_settled_pass_moves_the_base_for_later_edit_checks(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            (spec_dir / impl_auto.TEST_UPDATES_SETTLED_FILENAME).write_text("settled\n")
            settled, agent, _, find_edits = self._settle(spec_dir)
            self.assertFalse(settled)
            agent.assert_not_awaited()
            find_edits.assert_called_once_with("settled")

    def test_a_human_decides_when_the_update_falls_short_or_passes_run_out(self):
        notes = "- tests/nav.test.ts: shows four sections: Settings replaces Family\n"
        for kwargs in (
            {"problems": ["T003 is not checked in tasks.md"]},
            {"review": ["tests/nav.test.ts: an assertion was dropped"]},
            {"passes": impl_auto.MAX_TEST_UPDATE_PASSES},
        ):
            with self.subTest(**kwargs), tempfile.TemporaryDirectory() as d:
                spec_dir = Path(d)
                if passes := kwargs.pop("passes", 0):
                    (spec_dir / impl_auto.TEST_UPDATE_PASSES_FILENAME).write_text(f"{passes}\n")
                with self.assertRaises(SystemExit) as exit_info:
                    self._settle(spec_dir, notes=notes, **kwargs)
                self.assertEqual(exit_info.exception.code, impl_auto.HUMAN_ACTION_EXIT_CODE)
