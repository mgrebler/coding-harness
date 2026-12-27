"""Unit tests for ch_0_spec_auto.py's resume and open-question handling. The
critic loop itself is mocked: run_single_gate_loop is covered by
test_critic_loop.py. No LLM calls."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / ".claude/agents"))
import ch_0_spec_auto as spec_auto

from agent_common.console import HUMAN_ACTION_EXIT_CODE

FEATURE = "012-foo"
MARKED_SPEC = "# Spec\n\nFR-001 [NEEDS CLARIFICATION: who may\n  edit rules?]\n"


class SpecAutoCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".specify/memory").mkdir(parents=True)
        (self.root / ".specify/memory/constitution.md").write_text("# Constitution\n")
        self.spec_dir = self.root / "specs" / FEATURE
        self.spec_dir.mkdir(parents=True)
        self.spec = self.spec_dir / "spec.md"
        self.spec.write_text("# Spec\n\nFR-001 Users can sort.\n")
        self._cwd = Path.cwd()
        os.chdir(self.root)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _result(self, iteration: int, status: str, violations=()):
        (self.spec_dir / f"{spec_auto.RESULT_PREFIX}-{iteration}.json").write_text(
            json.dumps(
                {
                    "iteration": iteration,
                    "status": status,
                    "violations": list(violations),
                    "not_applicable": [],
                    "summary": "",
                }
            )
        )

    async def _run(self, **kwargs) -> AsyncMock:
        with (
            patch.object(spec_auto, "setup_log_file"),
            patch.object(spec_auto, "log"),
            patch.object(spec_auto, "run_single_gate_loop", new=AsyncMock()) as loop,
        ):
            await spec_auto.run(FEATURE, **kwargs)
        return loop

    def _complete(self) -> bool:
        return (self.spec_dir / "ch-0-spec-auto-complete").exists()


class TestSkips(SpecAutoCase):
    async def test_disabled_stage_does_nothing(self):
        (self.root / ".specify/pipeline.json").write_text(
            json.dumps({"stages": {"spec": {"enabled": False}}})
        )
        self.spec.unlink()
        (await self._run()).assert_not_called()

    async def test_completed_review_is_not_repeated(self):
        (self.spec_dir / "ch-0-spec-auto-complete").write_text("completed: true\n")
        (await self._run()).assert_not_called()

    async def test_already_planned_feature_is_skipped(self):
        (self.spec_dir / "plan.md").write_text("plan")
        (await self._run()).assert_not_called()

    async def test_again_reviews_a_completed_spec_from_a_new_iteration(self):
        self._result(1, "PASS")
        (self.spec_dir / "ch-0-spec-auto-complete").write_text("completed: true\n")
        (self.spec_dir / "plan.md").write_text("plan")
        loop = await self._run(again=True)
        loop.assert_called_once()
        self.assertFalse(self._complete())
        self.assertEqual(loop.call_args.kwargs["resume_state"], (2, None))


class TestResume(SpecAutoCase):
    async def test_first_run_starts_at_iteration_one(self):
        loop = await self._run()
        self.assertEqual(loop.call_args.kwargs["resume_state"], (1, None))

    async def test_failed_review_hands_its_violations_to_the_fix_agent(self):
        violation = {"rule": "S1", "severity": "BLOCKING", "location": "FR-1", "finding": "x"}
        self._result(1, "FAIL", [violation])
        loop = await self._run()
        self.assertEqual(loop.call_args.kwargs["resume_state"], (2, [violation]))

    async def test_answered_questions_get_a_fresh_review_with_budget_left(self):
        for i in (1, 2):
            self._result(i, "FAIL")
        self._result(3, "PASS")
        loop = await self._run()
        self.assertEqual(loop.call_args.kwargs["resume_state"], (4, None))
        self.assertGreaterEqual(loop.call_args.args[3].max_iterations, 4)

    async def test_unanswered_questions_wait_without_another_review(self):
        self._result(1, "PASS")
        self.spec.write_text(MARKED_SPEC)
        with self.assertRaises(SystemExit) as cm:
            await self._run()
        self.assertEqual(cm.exception.code, HUMAN_ACTION_EXIT_CODE)
        self.assertTrue((self.spec_dir / spec_auto.QUESTIONS_FILENAME).exists())


class TestOnPass(SpecAutoCase):
    async def _pass(self):
        loop = await self._run()
        await loop.call_args.kwargs["on_pass"]({"status": "PASS"})

    async def test_pass_without_questions_completes_the_stage(self):
        await self._pass()
        self.assertTrue(self._complete())

    async def test_pass_with_questions_waits_for_the_human(self):
        self.spec.write_text(MARKED_SPEC)
        with self.assertRaises(SystemExit) as cm:
            await self._pass()
        self.assertEqual(cm.exception.code, HUMAN_ACTION_EXIT_CODE)
        self.assertFalse(self._complete())
        questions = (self.spec_dir / spec_auto.QUESTIONS_FILENAME).read_text()
        self.assertIn("1. who may edit rules?", questions)


class TestOpenQuestions(unittest.TestCase):
    def test_collapses_wrapped_markers(self):
        self.assertEqual(spec_auto.open_questions(MARKED_SPEC), ["who may edit rules?"])

    def test_none_without_markers(self):
        self.assertEqual(spec_auto.open_questions("FR-001 Users can sort."), [])


if __name__ == "__main__":
    unittest.main()
