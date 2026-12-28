"""Unit tests for ch_3_test_auto.py's _run_test_agent_if_needed — the bounded
retry-then-hard-fail behaviour added for FOLLOWUP_HARNESS.md Bug 3 (a backgrounded,
never-awaited subagent call silently truncated the delegated work and let the script
proceed into a doomed critic loop). No LLM calls (local_agent_loop.run_generation is
mocked)."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / ".claude/agents"))
import ch_3_test_auto as test_auto


def _write_tasks(spec_dir: Path, content: str) -> None:
    (spec_dir / "tasks.md").write_text(content, encoding="utf-8")


class TestRunDisabledStage(unittest.IsolatedAsyncioTestCase):
    """run() must bail out before preflight() when the test stage is
    disabled — no spec.md/plan.md/tasks.md should be required to exist."""

    async def test_returns_early_without_calling_preflight(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config_dir = root / ".specify"
            config_dir.mkdir(parents=True)
            (config_dir / "pipeline.json").write_text(
                json.dumps({"stages": {"test": {"enabled": False}}}), encoding="utf-8"
            )

            orig_cwd = Path.cwd()
            orig_stdout, orig_stderr = sys.stdout, sys.stderr
            try:
                os.chdir(root)
                with patch.object(test_auto, "preflight") as mock_preflight:
                    await test_auto.run("some-feature")
                mock_preflight.assert_not_called()
            finally:
                os.chdir(orig_cwd)
                sys.stdout, sys.stderr = orig_stdout, orig_stderr


class TestRunTestAgentIfNeeded(unittest.IsolatedAsyncioTestCase):
    async def test_skips_agent_when_all_test_tasks_already_checked(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            tasks = "- [x] T001 [TEST] done\n"
            with patch.object(
                test_auto.local_agent_loop, "run_generation", new=AsyncMock()
            ) as mock_run:
                result = await test_auto._run_test_agent_if_needed(
                    "some-feature", spec_dir, tasks, "constitution", "spec", "plan", "principles"
                )

            mock_run.assert_not_called()
            self.assertEqual(result, tasks)

    async def test_completes_on_first_attempt(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            _write_tasks(spec_dir, "- [ ] T001 [TEST] todo\n")

            async def fake_run_generation(*_args, **_kwargs):
                _write_tasks(spec_dir, "- [x] T001 [TEST] done\n")

            with patch.object(
                test_auto.local_agent_loop,
                "run_generation",
                new=AsyncMock(side_effect=fake_run_generation),
            ) as mock_run:
                result = await test_auto._run_test_agent_if_needed(
                    "some-feature",
                    spec_dir,
                    "- [ ] T001 [TEST] todo\n",
                    "constitution",
                    "spec",
                    "plan",
                    "principles",
                )

            self.assertEqual(mock_run.await_count, 1)
            self.assertEqual(result, "- [x] T001 [TEST] done\n")

    async def test_retries_once_when_first_attempt_leaves_tasks_unchecked(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            _write_tasks(spec_dir, "- [ ] T001 [TEST] todo\n")
            calls = []

            async def fake_run_generation(
                _log, _stage, *, claude_fallback, system_prompt, user_prompt
            ):
                calls.append(1)
                if len(calls) >= 2:
                    _write_tasks(spec_dir, "- [x] T001 [TEST] done\n")

            with patch.object(
                test_auto.local_agent_loop,
                "run_generation",
                new=AsyncMock(side_effect=fake_run_generation),
            ) as mock_run:
                result = await test_auto._run_test_agent_if_needed(
                    "some-feature",
                    spec_dir,
                    "- [ ] T001 [TEST] todo\n",
                    "constitution",
                    "spec",
                    "plan",
                    "principles",
                )

            self.assertEqual(mock_run.await_count, 2)
            self.assertEqual(result, "- [x] T001 [TEST] done\n")

    async def test_exits_with_status_1_when_tasks_still_unchecked_after_both_attempts(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            _write_tasks(spec_dir, "- [ ] T001 [TEST] todo\n")

            with (
                patch.object(test_auto.local_agent_loop, "run_generation", new=AsyncMock()),
                self.assertRaises(SystemExit) as cm,
            ):
                await test_auto._run_test_agent_if_needed(
                    "some-feature",
                    spec_dir,
                    "- [ ] T001 [TEST] todo\n",
                    "constitution",
                    "spec",
                    "plan",
                    "principles",
                )

            self.assertEqual(cm.exception.code, 1)


if __name__ == "__main__":
    unittest.main()


class TestUndeliverableTestTasks(unittest.IsolatedAsyncioTestCase):
    """072: post-implementation checks tagged [TEST] aborted the stage with no
    reason; the agent now names them and the stage waits for a human."""

    async def test_waits_for_a_human_without_retrying_when_every_task_is_declared(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            _write_tasks(spec_dir, "- [ ] T008 [TEST] Run the dev live check\n")

            async def fake_run_generation(
                _log, _stage, *, claude_fallback, system_prompt, user_prompt
            ):
                (spec_dir / test_auto.UNDELIVERABLE_FILENAME).write_text(
                    "- T008: needs the deployed implementation\n", encoding="utf-8"
                )

            with (
                patch.object(
                    test_auto.local_agent_loop,
                    "run_generation",
                    new=AsyncMock(side_effect=fake_run_generation),
                ) as mock_run,
                self.assertRaises(SystemExit) as exit_info,
            ):
                await test_auto._run_test_agent_if_needed(
                    "some-feature",
                    spec_dir,
                    "- [ ] T008 [TEST] Run the dev live check\n",
                    "constitution",
                    "spec",
                    "plan",
                    "principles",
                )

            self.assertEqual(mock_run.await_count, 1)
            self.assertEqual(exit_info.exception.code, test_auto.HUMAN_ACTION_EXIT_CODE)


class TestRedStateGate(unittest.IsolatedAsyncioTestCase):
    """The orchestrator runs the tests instead of trusting a committed
    test-results/<TASKID>-red.txt the agent wrote itself."""

    async def _gate(self, spec_dir: Path, checks: list[list[str]]):
        with (
            patch.object(test_auto, "_check_red_state", side_effect=checks) as check,
            patch.object(test_auto.local_agent_loop, "run_generation", new=AsyncMock()) as agent,
        ):
            await test_auto._run_red_state_gate(
                "f", spec_dir, "constitution", "spec", "plan", "principles"
            )
        return check, agent

    async def test_a_task_whose_tests_pass_is_kicked_back_until_it_fails(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            _write_tasks(spec_dir, "- [x] T001 [TEST] write it\n")
            check, agent = await self._gate(spec_dir, [["T001: no test file failed"], []])
            self.assertEqual(check.call_count, 2)
            self.assertIn("T001: no test file failed", agent.call_args.kwargs["user_prompt"])

    async def test_stops_after_two_kickbacks(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            _write_tasks(spec_dir, "- [x] T001 [TEST] write it\n")
            with self.assertRaises(SystemExit) as exit_info:
                await self._gate(spec_dir, [["T001: x"]] * 3)
            self.assertEqual(exit_info.exception.code, 1)

    async def test_skipped_when_already_confirmed_and_no_test_changed(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            with patch.object(test_auto, "_red_state_current", return_value=True):
                check, agent = await self._gate(spec_dir, [])
            check.assert_not_called()
            agent.assert_not_called()
