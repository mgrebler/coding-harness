"""Unit tests for ch_plan_to_implement_auto.py's _check_stage_result stage-result
handling — the pass/fail/usage-limit-pause branching used after each stage subprocess."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / ".claude/agents"))
import ch_plan_to_implement_auto as ptia

from agent_common.console import HUMAN_ACTION_EXIT_CODE, USAGE_LIMIT_EXIT_CODE


class TestCheckStageResult(unittest.TestCase):
    def test_zero_exit_code_logs_passed_and_does_not_exit(self):
        with patch.object(ptia, "log") as mock_log:
            ptia._check_stage_result(0, 1, "plan", Path("ch-1-plan-critic-escalation.md"))

        mock_log.assert_called_once_with("Stage 1/6 (plan): PASSED.")

    def test_generic_failure_logs_escalation_hint_and_exits_1(self):
        with tempfile.TemporaryDirectory() as d:
            escalation = Path(d) / "ch-2-tasks-critic-escalation.md"
            escalation.write_text("# Escalation")
            with patch.object(ptia, "log") as mock_log, self.assertRaises(SystemExit) as cm:
                ptia._check_stage_result(1, 2, "tasks", escalation)

        self.assertEqual(cm.exception.code, 1)
        mock_log.assert_called_once_with(
            "Stage 2/6 (tasks): FAILED. Review ch-2-tasks-critic-escalation.md and re-run."
        )

    def test_failure_without_escalation_file_quotes_the_stage_logs_cause(self):
        """21 runs ended "No escalation file was written", sending the human to the raw log."""
        with tempfile.TemporaryDirectory() as d:
            escalation = Path(d) / "ch-4-implement-critic-escalation.md"
            (Path(d) / "ch-4-implement-auto.log").write_text(
                "[run started 2026-11-01T00:00:00Z]\n[ch-4-implement-auto] FAIL: old run\n"
                "[run started 2026-11-02T00:00:00Z]\n"
                "[ch-4-implement-auto] ERROR: implement critic result moved aside\n"
                "  agent noise\n"
                "[ch-4-implement-auto] FAIL: quick CI checks still failing after fix attempt.\n"
                "[ch-4-implement-auto] Remaining failures: unit\n"
            )
            with patch.object(ptia, "log") as mock_log, self.assertRaises(SystemExit) as cm:
                ptia._check_stage_result(1, 4, "implement", escalation)

        self.assertEqual(cm.exception.code, 1)
        logged = [c.args[0] for c in mock_log.call_args_list]
        self.assertIn("no escalation file", logged[0])
        self.assertEqual(
            logged[1:],
            [
                "  [ch-4-implement-auto] FAIL: quick CI checks still failing after fix attempt.",
                "  [ch-4-implement-auto] Remaining failures: unit",
            ],
        )

    def test_crash_cause_is_the_exception_line(self):
        with tempfile.TemporaryDirectory() as d:
            log_path = Path(d) / "ch-3-test-auto.log"
            log_path.write_text(
                "[run started x]\nTraceback (most recent call last):\n  File ...\n"
                "claude_agent_sdk._errors.ProcessError: Command failed with exit code 1\n"
            )
            self.assertEqual(
                ptia.stage_failure_cause(log_path),
                ["claude_agent_sdk._errors.ProcessError: Command failed with exit code 1"],
            )

    def test_usage_limit_exit_code_logs_paused_and_exits_with_that_code(self):
        with patch.object(ptia, "log") as mock_log, self.assertRaises(SystemExit) as cm:
            ptia._check_stage_result(
                USAGE_LIMIT_EXIT_CODE, 4, "implement", Path("ch-4-implement-critic-escalation.md")
            )

        self.assertEqual(cm.exception.code, USAGE_LIMIT_EXIT_CODE)
        mock_log.assert_called_once()
        self.assertIn("PAUSED", mock_log.call_args[0][0])
        self.assertIn("re-run", mock_log.call_args[0][0].lower())

    def test_human_action_exit_code_logs_waiting_and_exits_with_that_code(self):
        with patch.object(ptia, "log") as mock_log, self.assertRaises(SystemExit) as cm:
            ptia._check_stage_result(
                HUMAN_ACTION_EXIT_CODE, 2, "tasks", Path("ch-2-tasks-critic-escalation.md")
            )

        self.assertEqual(cm.exception.code, HUMAN_ACTION_EXIT_CODE)
        self.assertIn("WAITING for human action", mock_log.call_args_list[0][0][0])
        logged = "\n".join(str(c.args[0]) for c in mock_log.call_args_list)
        self.assertIn("assumptions.md", logged)

    def test_stage_5_docs_failure_logs_escalation_hint_and_exits_1(self):
        with tempfile.TemporaryDirectory() as d:
            escalation = Path(d) / "ch-5-docs-critic-escalation.md"
            escalation.write_text("# Escalation")
            with patch.object(ptia, "log") as mock_log, self.assertRaises(SystemExit) as cm:
                ptia._check_stage_result(1, 5, "docs", escalation)

        self.assertEqual(cm.exception.code, 1)
        mock_log.assert_called_once_with(
            "Stage 5/6 (docs): FAILED. Review ch-5-docs-critic-escalation.md and re-run."
        )


class TestStageSkipReason(unittest.TestCase):
    """_stage_skip_reason is the pure helper run() consults before each
    toggleable stage's existing resume-check block — None when the stage is
    enabled (the default), a log-ready message when disabled."""

    def test_enabled_stage_returns_none(self):
        with patch.object(ptia, "is_stage_enabled", return_value=True):
            self.assertIsNone(ptia._stage_skip_reason(3, "test"))

    def test_disabled_stage_returns_skip_message(self):
        with patch.object(ptia, "is_stage_enabled", return_value=False):
            reason = ptia._stage_skip_reason(3, "test")

        self.assertIsNotNone(reason)
        self.assertIn("Stage 3/6 (test)", reason)
        self.assertIn("disabled", reason)
        self.assertIn("pipeline.json", reason)

    def test_disabled_docs_stage_uses_its_own_number_and_key(self):
        with patch.object(ptia, "is_stage_enabled", return_value=False):
            reason = ptia._stage_skip_reason(5, "docs")

        self.assertIn("Stage 5/6 (docs)", reason)


class TestRunStage(unittest.TestCase):
    def _run(self, stage, files=()):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            for name in files:
                (spec_dir / name).write_text('{"status": "PASS"}')
            with (
                patch.object(ptia, "log"),
                patch.object(ptia, "stream_subprocess", return_value=0) as run,
            ):
                ptia._run_stage(spec_dir, "001-feat", stage)
            return run

    def test_stage_with_a_passing_gate_result_is_skipped(self):
        run = self._run(ptia.STAGES[2], ["ch-2-tasks-critic-result-1.json"])
        run.assert_not_called()

    def test_implement_reruns_until_its_completion_marker_exists(self):
        implement = ptia.STAGES[4]
        run = self._run(implement, ["ch-4-implement-code-quality-review-result-1.json"])
        run.assert_called_once_with(
            ["python", ".claude/agents/ch_4_implement_auto.py", "--feature", "001-feat"]
        )
        self._run(implement, ["ch-4-implement-auto-complete"]).assert_not_called()

    def test_disabled_toggleable_stage_is_skipped(self):
        with patch.object(ptia, "is_stage_enabled", return_value=False):
            self._run(ptia.STAGES[5]).assert_not_called()

    def test_validate_always_delegates_to_its_own_per_commit_resume(self):
        validate = ptia.STAGES[6]
        with patch.object(ptia, "is_stage_enabled", return_value=True):
            run = self._run(validate, ["ch-6-validate-auto-complete"])
        run.assert_called_once_with(
            ["python", ".claude/agents/ch_6_validate_auto.py", "--feature", "001-feat"]
        )

    def test_spec_review_runs_until_its_completion_marker_exists(self):
        spec = ptia.STAGES[0]
        with patch.object(ptia, "is_stage_enabled", return_value=True):
            run = self._run(spec, ["ch-0-spec-critic-result-1.json"])
            run.assert_called_once_with(
                ["python", ".claude/agents/ch_0_spec_auto.py", "--feature", "001-feat"]
            )
            self._run(spec, ["ch-0-spec-auto-complete"]).assert_not_called()

    def test_spec_review_names_its_own_escalation_file(self):
        self.assertEqual(ptia.STAGES[0].escalation, "ch-0-spec-critic-escalation.md")

    def test_validate_names_its_own_escalation_file(self):
        self.assertEqual(ptia.STAGES[6].escalation, "ch-6-validate-escalation.md")


class TestRun(unittest.TestCase):
    def test_lists_the_decisions_to_confirm_when_complete(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d) / "specs" / "012-foo"
            spec_dir.mkdir(parents=True)
            (spec_dir / "spec.md").write_text("spec")
            (spec_dir / "assumptions.md").write_text("- page size (tasks): assumed 20\n")
            cwd = Path.cwd()
            os.chdir(d)
            try:
                with (
                    patch.object(ptia, "get_current_branch", return_value="012-foo"),
                    patch.object(ptia, "check_providers"),
                    patch.object(ptia, "setup_log_file"),
                    patch.object(ptia, "_run_stage"),
                    patch.object(ptia, "log") as log,
                ):
                    ptia.run("012-foo")
            finally:
                os.chdir(cwd)
        logged = "\n".join(str(c.args[0]) for c in log.call_args_list)
        self.assertIn("Decisions to confirm", logged)
        self.assertIn("page size (tasks): assumed 20", logged)


if __name__ == "__main__":
    unittest.main()
