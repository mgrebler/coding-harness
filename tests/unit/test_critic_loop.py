"""Unit tests for agent_common/critic_loop.py — the two-gate/single-gate critic-loop
orchestration engine. No LLM or network calls (run_gate is mocked out)."""

import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / ".claude/agents"))
from claude_agent_sdk import CLIConnectionError, ProcessError

from agent_common import console, critic_loop, git, ollama, pipeline_status, resume_state
from agent_common.critic_loop import GateSpec
from agent_common.resume_state import IterationBudget


class TestFinishStage(unittest.TestCase):
    def test_logs_commits_and_marks_stage_complete(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            log = MagicMock()
            with patch.object(git, "run_auto_commit") as mock_commit:
                critic_loop.finish_stage(
                    log, spec_dir, "plan-auto", "after_plan", "plan", "Ready for review."
                )

            log.assert_called_once_with("Ready for review.")
            mock_commit.assert_called_once_with("after_plan", "plan-auto")
            self.assertTrue(resume_state.stage_is_complete(spec_dir, "plan"))

    def test_marker_is_written_before_the_commit_so_it_is_committed(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            seen = []
            with patch.object(
                git,
                "run_auto_commit",
                side_effect=lambda *a, **k: (
                    seen.append(resume_state.stage_is_complete(spec_dir, "docs")) or True
                ),
            ):
                critic_loop.finish_stage(
                    MagicMock(), spec_dir, "docs-auto", "after_docs", "docs", ""
                )
            self.assertEqual(seen, [True])

    def test_rejected_commit_exits_and_leaves_the_stage_incomplete(self):
        """specs/021: a husky-rejected commit still reported PASSED, and later
        stages excluded the uncommitted work from their commits for good."""
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            log = MagicMock()
            with (
                patch.object(git, "run_auto_commit", return_value=False),
                self.assertRaises(SystemExit) as cm,
            ):
                critic_loop.finish_stage(log, spec_dir, "plan-auto", "after_plan", "plan", "Ready.")
            self.assertEqual(cm.exception.code, 1)
            self.assertFalse(resume_state.stage_is_complete(spec_dir, "plan"))
            self.assertNotIn("Ready.", [c.args[0] for c in log.call_args_list])


class TestFinishIfAlreadyPassing(unittest.TestCase):
    def test_no_passing_result_returns_false(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            log = MagicMock()
            with patch.object(git, "run_auto_commit") as mock_commit:
                result = critic_loop.finish_if_already_passing(
                    log,
                    spec_dir,
                    "plan-auto",
                    "ch-1-plan-critic-result",
                    "plan critic",
                    "Ready for review.",
                    "after_plan",
                    "plan",
                )
            self.assertFalse(result)
            log.assert_not_called()
            mock_commit.assert_not_called()
            self.assertFalse(resume_state.stage_is_complete(spec_dir, "plan"))

    def test_passing_result_returns_true_and_finishes(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            (spec_dir / "ch-1-plan-critic-result-1.json").write_text(json.dumps({"status": "PASS"}))
            log = MagicMock()
            with patch.object(git, "run_auto_commit") as mock_commit:
                result = critic_loop.finish_if_already_passing(
                    log,
                    spec_dir,
                    "plan-auto",
                    "ch-1-plan-critic-result",
                    "plan critic",
                    "Ready for review.",
                    "after_plan",
                    "plan",
                )
            self.assertTrue(result)
            log.assert_any_call("Already PASS from plan critic iteration 1.")
            log.assert_any_call("Ready for review.")
            mock_commit.assert_called_once_with("after_plan", "plan-auto")
            self.assertTrue(resume_state.stage_is_complete(spec_dir, "plan"))

    def test_passing_result_forwards_commit_exclusions(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            (spec_dir / "ch-5-docs-critic-result-1.json").write_text(json.dumps({"status": "PASS"}))
            with patch.object(git, "run_auto_commit") as mock_commit:
                critic_loop.finish_if_already_passing(
                    MagicMock(),
                    spec_dir,
                    "docs-auto",
                    "ch-5-docs-critic-result",
                    "docs critic",
                    "Ready.",
                    "after_docs",
                    "docs",
                    exclude_from_commit=["unrelated.txt"],
                )
            mock_commit.assert_called_once_with(
                "after_docs", "docs-auto", exclude=["unrelated.txt"]
            )


class TestRunCli(unittest.TestCase):
    def test_explicit_feature_bypasses_branch_lookup(self):
        run_coro = MagicMock()
        with (
            patch.object(sys, "argv", ["ch_1_plan_auto.py", "--feature", "foo"]),
            patch.object(git, "get_feature_from_branch") as mock_branch,
            patch.object(critic_loop.asyncio, "run") as mock_run,
        ):
            critic_loop.run_cli("plan-auto", "Plan auto-orchestrator", run_coro)

        mock_branch.assert_not_called()
        run_coro.assert_called_once_with("foo")
        mock_run.assert_called_once_with(run_coro.return_value)

    def test_omitted_feature_falls_back_to_branch(self):
        run_coro = MagicMock()
        with (
            patch.object(sys, "argv", ["ch_1_plan_auto.py"]),
            patch.object(
                git, "get_feature_from_branch", return_value="017-my-feature"
            ) as mock_branch,
            patch.object(critic_loop.asyncio, "run") as mock_run,
        ):
            critic_loop.run_cli("plan-auto", "Plan auto-orchestrator", run_coro)

        mock_branch.assert_called_once_with("plan-auto")
        run_coro.assert_called_once_with("017-my-feature")
        mock_run.assert_called_once_with(run_coro.return_value)

    def test_session_limit_error_exits_with_usage_limit_code(self):
        run_coro = MagicMock()
        with (
            patch.object(sys, "argv", ["ch_1_plan_auto.py", "--feature", "foo"]),
            patch.object(
                critic_loop.asyncio,
                "run",
                side_effect=console.SessionLimitError("hit your session limit"),
            ) as mock_run,
            self.assertRaises(SystemExit) as cm,
        ):
            critic_loop.run_cli("plan-auto", "Plan auto-orchestrator", run_coro)

        self.assertEqual(cm.exception.code, console.USAGE_LIMIT_EXIT_CODE)
        mock_run.assert_called_once_with(run_coro.return_value)

    def test_a_stop_for_human_action_is_recorded_as_waiting(self):
        """A WAITING stop showed as "stopped at implementing", the same as a crash."""
        for code, waiting in ((console.HUMAN_ACTION_EXIT_CODE, True), (1, False)):
            with (
                patch.object(sys, "argv", ["ch_4_implement_auto.py", "--feature", "foo"]),
                patch.object(critic_loop.asyncio, "run", side_effect=SystemExit(code)),
                patch.object(critic_loop.pipeline_status, "bind"),
                patch.object(critic_loop.pipeline_status, "step") as step,
                patch.object(critic_loop.console, "make_logger") as make_logger,
                self.assertRaises(SystemExit) as cm,
            ):
                critic_loop.run_cli("ch-4-implement-auto", "Implement", MagicMock())
            self.assertEqual(cm.exception.code, code)
            logged = "\n".join(str(c.args[0]) for c in make_logger.return_value.call_args_list)
            self.assertEqual("specs/foo/assumptions.md" in logged, waiting)
            steps = [c.args[0] for c in step.call_args_list]
            self.assertEqual(pipeline_status.WAITING in steps, waiting)


class TestWriteEscalation(unittest.TestCase):
    def test_tells_a_fix_up_session_what_to_assume(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            with (
                patch.object(critic_loop.pipeline_status, "step"),
                patch.object(critic_loop.rstate, "build_review_history", return_value="h"),
                self.assertRaises(SystemExit),
            ):
                critic_loop.write_escalation(
                    spec_dir, "foo", "x-escalation.md", "x", [], 3, "T", "S", "A",
                    log_fn=lambda _m: None,
                )  # fmt: skip
            self.assertIn(
                f"{spec_dir}/assumptions.md",
                (spec_dir / "x-escalation.md").read_text(encoding="utf-8"),
            )


def _write_result(spec_dir, prefix, iteration, status, **extra):
    data = {"status": status, **extra}
    (spec_dir / f"{prefix}-{iteration}.json").write_text(json.dumps(data))


class TestRunSingleGateLoop(unittest.IsolatedAsyncioTestCase):
    def _make_gate(self, spec_dir, results):
        """results: dict mapping iteration -> (status, violations). run_gate's fake
        writes the corresponding result file as its side effect, simulating what
        the real critic subprocess/agent does."""
        build_query_calls = []

        def build_query(iteration, prev_violations, model):
            build_query_calls.append((iteration, prev_violations, model))
            return "query-object"

        async def fake_run_gate(
            log, critic_type, script_name, feature, iteration, label, claude_fallback, **kwargs
        ):
            status, violations = results[iteration]
            _write_result(
                spec_dir, "ch-2-tasks-critic-result", iteration, status, violations=violations or []
            )

        gate = GateSpec(
            "ch-2-tasks-critic-result", "ch_2_tasks_critic.py", "tasks", "tasks critic", build_query
        )
        return gate, fake_run_gate, build_query_calls

    async def test_pass_on_first_try(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            gate, fake_run_gate, _ = self._make_gate(spec_dir, {1: ("PASS", [])})
            run_fix = AsyncMock()
            on_pass = AsyncMock()

            with (
                patch.object(ollama, "run_gate", side_effect=fake_run_gate),
                patch.object(critic_loop, "write_escalation") as mock_escalate,
            ):
                await critic_loop.run_single_gate_loop(
                    MagicMock(),
                    spec_dir,
                    "feat",
                    IterationBudget(3, 3),
                    gate,
                    resume_state=(1, None),
                    run_fix=run_fix,
                    on_pass=on_pass,
                    escalation_kwargs={},
                )

            run_fix.assert_not_called()
            on_pass.assert_awaited_once()
            mock_escalate.assert_not_called()

    async def test_records_each_step_for_the_status_line(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            viols = [{"rule": "§T1", "severity": "BLOCKING"}]
            gate, fake_run_gate, _ = self._make_gate(
                spec_dir, {1: ("FAIL", viols), 2: ("PASS", [])}
            )

            with (
                patch.object(pipeline_status, "_bound", (spec_dir, "tasks")),
                patch.object(ollama, "run_gate", side_effect=fake_run_gate),
            ):
                await critic_loop.run_single_gate_loop(
                    MagicMock(),
                    spec_dir,
                    "feat",
                    IterationBudget(3, 3),
                    gate,
                    resume_state=(1, None),
                    run_fix=AsyncMock(),
                    on_pass=AsyncMock(),
                    escalation_kwargs={},
                )

            lines = (spec_dir / pipeline_status.LOG_NAME).read_text(encoding="utf-8").splitlines()
            steps = [
                (e["step"], e["iteration"], e["max_iterations"]) for e in map(json.loads, lines)
            ]
            self.assertEqual(
                steps,
                [
                    ("tasks critic", 1, 3),
                    ("revising (tasks critic)", 1, None),
                    ("tasks critic", 2, 3),
                ],
            )

    async def test_fail_then_retry_carries_violations_into_fix(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            viols = [{"rule": "§T1", "severity": "BLOCKING"}]
            gate, fake_run_gate, _ = self._make_gate(
                spec_dir,
                {
                    1: ("FAIL", viols),
                    2: ("PASS", []),
                },
            )
            run_fix = AsyncMock()
            on_pass = AsyncMock()

            with (
                patch.object(ollama, "run_gate", side_effect=fake_run_gate),
                patch.object(critic_loop, "write_escalation") as mock_escalate,
            ):
                await critic_loop.run_single_gate_loop(
                    MagicMock(),
                    spec_dir,
                    "feat",
                    IterationBudget(3, 3),
                    gate,
                    resume_state=(1, None),
                    run_fix=run_fix,
                    on_pass=on_pass,
                    escalation_kwargs={},
                )

            run_fix.assert_awaited_once_with(1, viols)
            on_pass.assert_awaited_once()
            mock_escalate.assert_not_called()

    async def test_escalates_on_exhaustion(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            # Distinct locations per iteration so the loop runs to true iteration
            # exhaustion rather than tripping the no-forward-progress early escalation
            # (which requires the same BLOCKING signature across consecutive iterations).
            gate, fake_run_gate, _ = self._make_gate(
                spec_dir,
                {
                    1: ("FAIL", [{"rule": "§T1", "severity": "BLOCKING", "location": "L1"}]),
                    2: ("FAIL", [{"rule": "§T1", "severity": "BLOCKING", "location": "L2"}]),
                    3: ("FAIL", [{"rule": "§T1", "severity": "BLOCKING", "location": "L3"}]),
                },
            )
            run_fix = AsyncMock()
            on_pass = AsyncMock()
            escalation_kwargs = {
                "escalation_filename": "x.md",
                "log_description": "d",
                "review_history_prefixes": [],
                "title": "T",
                "summary": "S",
                "required_action": "R",
            }

            with (
                patch.object(ollama, "run_gate", side_effect=fake_run_gate),
                patch.object(critic_loop, "write_escalation") as mock_escalate,
            ):
                await critic_loop.run_single_gate_loop(
                    MagicMock(),
                    spec_dir,
                    "feat",
                    IterationBudget(3, 3),
                    gate,
                    resume_state=(1, None),
                    run_fix=run_fix,
                    on_pass=on_pass,
                    escalation_kwargs=escalation_kwargs,
                )

            on_pass.assert_not_called()
            mock_escalate.assert_called_once()
            _, kwargs = mock_escalate.call_args
            self.assertEqual(kwargs["spec_dir"], spec_dir)
            self.assertEqual(kwargs["feature"], "feat")
            self.assertEqual(kwargs["max_iterations"], 3)
            for k, v in escalation_kwargs.items():
                self.assertEqual(kwargs[k], v)

    async def test_off_schema_result_is_moved_aside_and_gate_rerun(self):
        """specs/006: a schema-invalid result was re-read and aborted on every resume."""
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            (spec_dir / "ch-2-tasks-critic-result-1.json").write_text('{"findings": []}')
            gate, fake_run_gate, _ = self._make_gate(spec_dir, {1: ("PASS", [])})
            on_pass = AsyncMock()

            with patch.object(ollama, "run_gate", side_effect=fake_run_gate):
                await critic_loop.run_single_gate_loop(
                    MagicMock(),
                    spec_dir,
                    "feat",
                    IterationBudget(3, 3),
                    gate,
                    resume_state=(1, None),
                    run_fix=AsyncMock(),
                    on_pass=on_pass,
                    escalation_kwargs={},
                )

            on_pass.assert_awaited_once()
            self.assertTrue((spec_dir / "ch-2-tasks-critic-result-1.invalid").exists())

    async def test_schema_rerun_tells_the_critic_what_was_wrong(self):
        """specs/087: an unchanged re-run repeated the same off-schema shape."""
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            schema_errors = []

            def build_query(iteration, prev_violations, model, schema_error=None):
                schema_errors.append(schema_error)
                return "query-object"

            async def fake_run_gate(
                log, critic_type, script_name, feature, iteration, label, claude_fallback, **kw
            ):
                claude_fallback(None)
                body = {"verdict": "pass"} if len(schema_errors) == 1 else {"status": "PASS"}
                (spec_dir / f"ch-2-tasks-critic-result-{iteration}.json").write_text(
                    json.dumps({**body, "violations": []})
                )

            gate = GateSpec(
                "ch-2-tasks-critic-result",
                "ch_2_tasks_critic.py",
                "tasks",
                "tasks critic",
                build_query,
            )
            with patch.object(ollama, "run_gate", side_effect=fake_run_gate):
                await critic_loop.run_single_gate_loop(
                    MagicMock(),
                    spec_dir,
                    "feat",
                    IterationBudget(3, 3),
                    gate,
                    resume_state=(1, None),
                    run_fix=AsyncMock(),
                    on_pass=AsyncMock(),
                    escalation_kwargs={},
                )

            self.assertIsNone(schema_errors[0])
            self.assertIn("missing required key(s)", schema_errors[1])

    async def test_pass_records_its_leftover_findings_as_followups(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d) / "001-feat"
            spec_dir.mkdir()
            gate, _, _ = self._make_gate(spec_dir, {})

            async def fake_run_gate(*args, **kwargs):
                _write_result(
                    spec_dir,
                    "ch-2-tasks-critic-result",
                    1,
                    "PASS",
                    violations=[],
                    required_remediations=["Update research.md §12 before tasks"],
                )

            with patch.object(ollama, "run_gate", side_effect=fake_run_gate):
                await critic_loop.run_single_gate_loop(
                    MagicMock(),
                    spec_dir,
                    "feat",
                    IterationBudget(3, 3),
                    gate,
                    resume_state=(1, None),
                    run_fix=AsyncMock(),
                    on_pass=AsyncMock(),
                    escalation_kwargs={},
                )

            followup = (spec_dir / "FOLLOWUP-non-blocking-concerns.md").read_text(encoding="utf-8")
            self.assertIn("Update research.md §12", followup)

    async def test_revision_that_changes_nothing_is_retried_with_a_guard_violation(self):
        """specs/005: the reviser printed tasks instead of writing them and the
        critic burned an iteration confirming tasks.md was unchanged."""
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            tasks = spec_dir / "tasks.md"
            tasks.write_text("## Phase 1\n- [ ] T001 [IMPL] x\n")
            viols = [{"rule": "§T1", "severity": "BLOCKING"}]
            _write_result(spec_dir, "ch-2-tasks-critic-result", 1, "FAIL", violations=viols)
            gate, fake_run_gate, _ = self._make_gate(spec_dir, {2: ("PASS", [])})
            calls = []

            async def run_fix(pending_iter, pending):
                calls.append(pending)
                if len(calls) == 2:
                    tasks.write_text("## Phase 1\n- [ ] T001 [IMPL] x — plan §2\n")

            with patch.object(ollama, "run_gate", side_effect=fake_run_gate):
                await critic_loop.run_single_gate_loop(
                    MagicMock(),
                    spec_dir,
                    "feat",
                    IterationBudget(3, 3),
                    gate,
                    resume_state=(2, viols),
                    run_fix=run_fix,
                    on_pass=AsyncMock(),
                    escalation_kwargs={},
                    revised_artifact=tasks,
                )

            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][0]["rule"], "Revision guard")
            self.assertEqual(calls[1][1:], viols)

    async def _resume_after_review(self, budget):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            viols = [{"rule": "§T1", "severity": "BLOCKING"}]
            _write_result(spec_dir, "ch-2-tasks-critic-result", 1, "FAIL", violations=viols)
            gate, fake_run_gate, _ = self._make_gate(spec_dir, {2: ("PASS", [])})
            run_fix = AsyncMock()

            with patch.object(ollama, "run_gate", side_effect=fake_run_gate):
                await critic_loop.run_single_gate_loop(
                    MagicMock(),
                    spec_dir,
                    "feat",
                    budget,
                    gate,
                    resume_state=(2, viols),
                    run_fix=run_fix,
                    on_pass=AsyncMock(),
                    escalation_kwargs={},
                )
            return run_fix, viols

    async def test_review_marked_fixed_by_human_skips_fix_agent(self):
        run_fix, _ = await self._resume_after_review(
            IterationBudget(6, 3, resolved_externally=True)
        )
        run_fix.assert_not_called()

    async def test_review_guidance_is_passed_to_fix_agent(self):
        run_fix, viols = await self._resume_after_review(
            IterationBudget(6, 3, human_guidance="Use window.location, not document.referrer.")
        )
        run_fix.assert_awaited_once()
        pending_iter, pending = run_fix.await_args.args
        self.assertEqual(pending_iter, 1)
        self.assertEqual(pending[0]["rule"], "Human escalation review")
        self.assertIn("window.location", pending[0]["finding"])
        self.assertEqual(pending[1:], viols)


class TestRunTwoGateLoop(unittest.IsolatedAsyncioTestCase):
    def _make_gates(self, spec_dir, gate1_results, gate2_results):
        def build_query1(iteration, prev_violations, model):
            return "gate1-query"

        def build_query2(iteration, prev_violations, model):
            return "gate2-query"

        async def fake_run_gate(
            log, critic_type, script_name, feature, iteration, label, claude_fallback, **kwargs
        ):
            if critic_type == "plan":
                status, violations = gate1_results[iteration]
                _write_result(
                    spec_dir,
                    "ch-1-plan-critic-result",
                    iteration,
                    status,
                    violations=violations or [],
                )
            else:
                status, blocking_issues = gate2_results[iteration]
                _write_result(
                    spec_dir,
                    "ch-1-plan-architecture-review-result",
                    iteration,
                    status,
                    confidence=8,
                    blocking_issues=blocking_issues or [],
                )

        gate1 = GateSpec(
            "ch-1-plan-critic-result", "ch_1_plan_critic.py", "plan", "plan critic", build_query1
        )
        gate2 = GateSpec(
            "ch-1-plan-architecture-review-result",
            "ch_1_plan_architecture_critic.py",
            "plan-architecture-review",
            "architecture review",
            build_query2,
        )
        return gate1, gate2, fake_run_gate

    async def test_both_gates_pass_on_first_try(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            gate1, gate2, fake_run_gate = self._make_gates(
                spec_dir,
                {1: ("PASS", [])},
                {1: ("PASS", [])},
            )
            run_revision = AsyncMock()
            on_both_pass = AsyncMock()

            with (
                patch.object(ollama, "run_gate", side_effect=fake_run_gate),
                patch.object(critic_loop, "write_escalation") as mock_escalate,
            ):
                await critic_loop.run_two_gate_loop(
                    MagicMock(),
                    spec_dir,
                    "feat",
                    IterationBudget(3, 3),
                    gate1,
                    gate2,
                    resume_state=(1, None, None),
                    run_revision=run_revision,
                    on_both_pass=on_both_pass,
                    escalation_kwargs={},
                )

            run_revision.assert_not_called()
            on_both_pass.assert_awaited_once()
            args, _ = on_both_pass.call_args
            self.assertEqual(args[0]["status"], "PASS")
            mock_escalate.assert_not_called()

    async def test_gate1_fail_retried_with_violations_gate2_never_runs(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            viols = [{"rule": "§2", "severity": "BLOCKING"}]
            gate1, gate2, fake_run_gate = self._make_gates(
                spec_dir,
                {1: ("FAIL", viols), 2: ("PASS", [])},
                {2: ("PASS", [])},
            )
            run_revision = AsyncMock()
            on_both_pass = AsyncMock()

            with (
                patch.object(ollama, "run_gate", side_effect=fake_run_gate),
                patch.object(critic_loop, "write_escalation") as mock_escalate,
            ):
                await critic_loop.run_two_gate_loop(
                    MagicMock(),
                    spec_dir,
                    "feat",
                    IterationBudget(3, 3),
                    gate1,
                    gate2,
                    resume_state=(1, None, None),
                    run_revision=run_revision,
                    on_both_pass=on_both_pass,
                    escalation_kwargs={},
                )

            run_revision.assert_awaited_once_with(1, viols, "plan critic")
            self.assertFalse((spec_dir / "ch-1-plan-architecture-review-result-1.json").exists())
            on_both_pass.assert_awaited_once()
            mock_escalate.assert_not_called()

    async def test_gate1_pass_gate2_fail_retried_with_gate2_label(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            issues = [{"title": "coupling", "severity": "High"}]
            gate1, gate2, fake_run_gate = self._make_gates(
                spec_dir,
                {1: ("PASS", []), 2: ("PASS", [])},
                {1: ("FAIL", issues), 2: ("PASS", [])},
            )
            run_revision = AsyncMock()
            on_both_pass = AsyncMock()

            with (
                patch.object(ollama, "run_gate", side_effect=fake_run_gate),
                patch.object(critic_loop, "write_escalation") as mock_escalate,
            ):
                await critic_loop.run_two_gate_loop(
                    MagicMock(),
                    spec_dir,
                    "feat",
                    IterationBudget(3, 3),
                    gate1,
                    gate2,
                    resume_state=(1, None, None),
                    run_revision=run_revision,
                    on_both_pass=on_both_pass,
                    escalation_kwargs={},
                )

            run_revision.assert_awaited_once_with(1, issues, "architecture review")
            on_both_pass.assert_awaited_once()
            mock_escalate.assert_not_called()

    async def test_escalates_on_exhaustion(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            # Distinct locations per iteration so the loop runs to true iteration
            # exhaustion rather than tripping the no-forward-progress early escalation
            # (which requires the same BLOCKING signature across consecutive iterations).
            gate1, gate2, fake_run_gate = self._make_gates(
                spec_dir,
                {
                    1: ("FAIL", [{"rule": "§2", "severity": "BLOCKING", "location": "L1"}]),
                    2: ("FAIL", [{"rule": "§2", "severity": "BLOCKING", "location": "L2"}]),
                    3: ("FAIL", [{"rule": "§2", "severity": "BLOCKING", "location": "L3"}]),
                },
                {},
            )
            run_revision = AsyncMock()
            on_both_pass = AsyncMock()
            escalation_kwargs = {
                "escalation_filename": "x.md",
                "log_description": "d",
                "review_history_prefixes": [],
                "title": "T",
                "summary": "S",
                "required_action": "R",
            }

            with (
                patch.object(ollama, "run_gate", side_effect=fake_run_gate),
                patch.object(critic_loop, "write_escalation") as mock_escalate,
            ):
                await critic_loop.run_two_gate_loop(
                    MagicMock(),
                    spec_dir,
                    "feat",
                    IterationBudget(3, 3),
                    gate1,
                    gate2,
                    resume_state=(1, None, None),
                    run_revision=run_revision,
                    on_both_pass=on_both_pass,
                    escalation_kwargs=escalation_kwargs,
                )

            on_both_pass.assert_not_called()
            mock_escalate.assert_called_once()
            _, kwargs = mock_escalate.call_args
            self.assertEqual(kwargs["spec_dir"], spec_dir)
            self.assertEqual(kwargs["feature"], "feat")
            self.assertEqual(kwargs["max_iterations"], 3)
            for k, v in escalation_kwargs.items():
                self.assertEqual(kwargs[k], v)

    async def test_gate2_off_schema_result_aborts_instead_of_silent_fail(self):
        """Reproduces the exact FOLLOWUP_HARNESS.md bug: gate2's subagent writes a
        ReportFindings-shaped {"findings": []} blob instead of the confidence-style
        schema its prompt asked for. This must abort loudly (SystemExit) rather than
        being read as a worst-case FAIL with 0 confidence/0 blocking issues — a gate
        that can never return PASS is a harness bug, not a review verdict."""

        def build_query1(iteration, prev_violations, model):
            return "gate1-query"

        def build_query2(iteration, prev_violations, model):
            return "gate2-query"

        async def fake_run_gate(
            log, critic_type, script_name, feature, iteration, label, claude_fallback, **kwargs
        ):
            if critic_type == "plan":
                _write_result(spec_dir, "ch-1-plan-critic-result", iteration, "PASS")
            else:
                # Off-schema: no status/confidence/blocking_issues at all.
                (spec_dir / f"ch-1-plan-architecture-review-result-{iteration}.json").write_text(
                    json.dumps({"findings": []})
                )

        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            gate1 = GateSpec(
                "ch-1-plan-critic-result",
                "ch_1_plan_critic.py",
                "plan",
                "plan critic",
                build_query1,
            )
            gate2 = GateSpec(
                "ch-1-plan-architecture-review-result",
                "ch_1_plan_architecture_critic.py",
                "plan-architecture-review",
                "architecture review",
                build_query2,
            )
            run_revision = AsyncMock()
            on_both_pass = AsyncMock()

            with (
                patch.object(ollama, "run_gate", side_effect=fake_run_gate),
                patch.object(critic_loop, "write_escalation") as mock_escalate,
                self.assertRaises(SystemExit),
            ):
                await critic_loop.run_two_gate_loop(
                    MagicMock(),
                    spec_dir,
                    "feat",
                    IterationBudget(3, 3),
                    gate1,
                    gate2,
                    resume_state=(1, None, None),
                    run_revision=run_revision,
                    on_both_pass=on_both_pass,
                    escalation_kwargs={},
                )

            on_both_pass.assert_not_called()
            mock_escalate.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class TestClaudeGate(unittest.TestCase):
    def _gate(self):
        return critic_loop.claude_gate(
            feature="001-feat",
            result_prefix="ch-1-plan-critic-result",
            script_name="ch_1_plan_critic.py",
            critic_type="plan",
            label="plan critic",
            summary_style="violations",
            agent_name="plan-critic",
            description="Validates plan.md.",
            task="Validate plan.md for feature 001-feat.",
            prompt=lambda iteration, block, instructions: (
                f"PROMPT {iteration}{block}\n{instructions}"
            ),
            context=lambda: [("PLAN (current)", "the plan")],
        )

    def _render(self, build, *args):
        with (
            patch.object(critic_loop, "query", side_effect=lambda **kw: kw),
            patch.object(critic_loop, "driving_agent_options", side_effect=lambda **kw: kw),
        ):
            return build(*args)

    def test_critic_query_wires_prompt_result_path_and_previous_violations(self):
        q = self._render(self._gate().build_query, 2, [{"rule": "R-PREV"}], "opus")
        self.assertTrue(
            q["prompt"].startswith(
                "Validate plan.md for feature 001-feat. "
                "Write result to specs/001-feat/ch-1-plan-critic-result-2.json."
            )
        )
        agent = q["options"]["agents"]["plan-critic"]
        self.assertEqual(agent.model, "opus")
        self.assertIn("R-PREV", agent.prompt)
        self.assertIn("[ch-1-plan-critic] iteration 2", agent.prompt)
        self.assertEqual(agent.tools, critic_loop.CRITIC_TOOLS)

    def test_schema_error_rerun_names_the_required_keys(self):
        q = self._render(
            lambda *a: self._gate().build_query(
                *a, schema_error="missing required key(s) ['status']"
            ),
            1,
            None,
            None,
        )
        prompt = q["options"]["agents"]["plan-critic"].prompt
        self.assertIn("REJECTED", prompt)
        self.assertIn('"status", "violations"', prompt)

    def test_reconcile_query_gets_context_sections_and_own_tag(self):
        raw = [{"id": "a", "model": "m", "result": {"status": "FAIL", "violations": []}}]
        q = self._render(self._gate().build_reconcile_query, 2, raw, None)
        agent = q["options"]["agents"]["plan-critic-reconcile"]
        self.assertIn("--- PLAN (current) ---\nthe plan", agent.prompt)
        self.assertIn("[ch-1-plan-critic-reconcile] iteration 2", agent.prompt)
        self.assertIn("independent plan critics", agent.description)


class TestConfirmReviewExisting(unittest.TestCase):
    def test_declining_on_a_terminal_aborts_and_unattended_runs_proceed(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            with (
                patch.object(sys, "stdin", MagicMock(isatty=lambda: True)),
                patch("builtins.input", return_value="no"),
                self.assertRaises(SystemExit),
            ):
                critic_loop.confirm_review_existing(
                    MagicMock(), "a", spec_dir, "ch-3-test-critic-result", "All [TEST] tasks"
                )
            with patch.object(sys, "stdin", MagicMock(isatty=lambda: False)):
                critic_loop.confirm_review_existing(
                    MagicMock(), "a", spec_dir, "ch-3-test-critic-result", "All [TEST] tasks"
                )


class TestRunCliResumes(unittest.TestCase):
    """10 usage-limit pauses sat ~17h past their reset; 4 runs died on a one-off SDK crash."""

    def _run_cli(self, *outcomes):
        outcomes = list(outcomes)
        calls = []

        async def run_coro(feature):
            calls.append(feature)
            outcome = outcomes.pop(0)
            if outcome is not None:
                raise outcome

        reset = datetime.now(UTC) + timedelta(hours=1)
        with (
            patch.object(sys, "argv", ["x", "--feature", "001-x"]),
            patch.object(critic_loop.ollama, "check_providers"),
            patch.object(critic_loop.console, "make_logger", return_value=MagicMock()),
            patch.object(critic_loop.console, "limit_reset_time", return_value=reset),
            patch.object(critic_loop.pipeline_status, "step"),
            patch.object(critic_loop.time, "sleep") as sleep,
        ):
            try:
                critic_loop.run_cli("test-agent", "d", run_coro)
                code = None
            except SystemExit as e:
                code = e.code
        return code, calls, sleep

    def test_waits_for_the_limit_reset_and_resumes(self):
        limit = console.SessionLimitError("You've hit your session limit · resets 9:20am (UTC)")
        code, calls, sleep = self._run_cli(limit, None)
        self.assertIsNone(code)
        self.assertEqual(len(calls), 2)
        self.assertGreater(sleep.call_args[0][0], 3600)

    def test_gives_up_after_three_waits(self):
        limit = console.SessionLimitError("resets 9:20am (UTC)")
        code, calls, _ = self._run_cli(limit, limit, limit, limit)
        self.assertEqual(code, console.USAGE_LIMIT_EXIT_CODE)
        self.assertEqual(len(calls), 4)

    def test_a_crashed_session_is_rerun_once(self):
        crash = ProcessError("Command failed with exit code 1", exit_code=1)
        code, calls, _ = self._run_cli(crash, None)
        self.assertIsNone(code)
        self.assertEqual(len(calls), 2)
        with self.assertRaises(CLIConnectionError):
            self._run_cli(crash, CLIConnectionError("Failed to write to process stdin"))


class TestLimitResetTime(unittest.TestCase):
    NOW = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)

    def test_next_occurrence_of_the_reset_time(self):
        self.assertEqual(
            console.limit_reset_time("session limit · resets 9:20am (UTC)", self.NOW),
            datetime(2026, 11, 20, 9, 20, tzinfo=UTC),
        )
        self.assertEqual(
            console.limit_reset_time("5-hour limit · resets 1:20am (UTC)", self.NOW),
            datetime(2026, 11, 21, 1, 20, tzinfo=UTC),
        )
        self.assertEqual(
            console.limit_reset_time("resets 12pm (UTC)", self.NOW),
            datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
        )

    def test_no_reset_time_is_none(self):
        self.assertIsNone(console.limit_reset_time("weekly limit reached", self.NOW))
