"""Unit tests for agent_common/task_groups.py: grouping tasks.md into fresh
agent sessions, and the notes one session leaves the next."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / ".claude/agents"))
from agent_common import task_groups
from agent_common.preflight_checks import unchecked_task_lines

TASKS = """# Tasks
## Phase 1: Setup
- [x] T001 [IMPL] scaffold
- [ ] T002 [IMPL] config
## Phase 2: User Story 1
- [ ] T003 [IMPL] model
- [ ] T004 [IMPL] route
"""


def _log(_msg):
    pass


class TestNextGroup(unittest.TestCase):
    def test_a_group_stops_at_the_phase_boundary(self):
        group = task_groups.next_group(TASKS, unchecked_task_lines(TASKS))
        self.assertEqual(group, ["- [ ] T002 [IMPL] config"])

    def test_a_long_phase_is_split_into_capped_groups(self):
        tasks = "## Phase 3\n" + "".join(f"- [ ] T{n:03} [IMPL] t\n" for n in range(1, 26))
        group = task_groups.next_group(tasks, unchecked_task_lines(tasks))
        self.assertEqual(len(group), task_groups.GROUP_SIZE)
        self.assertIn("T001", group[0])

    def test_a_task_waits_for_a_pending_dependency_in_a_later_phase(self):
        # 088: T009 depends on T019, which tasks.md placed two phases later.
        tasks = (
            "## Phase 3: User Story 1\n"
            "- [ ] T009 [IMPL] [US1] Update usePushRegistration.ts (depends on T019)\n"
            "- [ ] T010 [IMPL] [US1] Add the banner (depends on T008)\n"
            "## Phase 7: User Story 5\n"
            "- [ ] T019 [IMPL] [US5] Add @capacitor/local-notifications\n"
        )
        pending = unchecked_task_lines(tasks)
        self.assertEqual(
            [line.split()[3] for line in task_groups.next_group(tasks, pending)], ["T010"]
        )
        after_t010 = tasks.replace("- [ ] T010", "- [x] T010")
        self.assertEqual(
            [line.split()[3] for line in task_groups.next_group(after_t010, pending[::2])],
            ["T019"],
        )

    def test_a_dependency_earlier_in_the_same_group_is_ready(self):
        tasks = (
            "## Phase 2\n"
            "- [ ] T074 [IMPL] add the enum\n"
            "- [ ] T075 [IMPL] widen the router. Depends on T074, T003. — `router.ts`\n"
        )
        group = task_groups.next_group(tasks, unchecked_task_lines(tasks))
        self.assertEqual([line.split()[3] for line in group], ["T074", "T075"])

    def test_with_no_ready_task_file_order_is_kept(self):
        tasks = "## Phase 2\n- [ ] T001 [IMPL] a (depends on T002)\n- [ ] T002 [IMPL] b (depends on T001)\n"
        group = task_groups.next_group(tasks, unchecked_task_lines(tasks))
        self.assertEqual([line.split()[3] for line in group], ["T001", "T002"])


class TestRunInGroups(unittest.IsolatedAsyncioTestCase):
    async def _run(self, tasks, agent):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            (spec_dir / "tasks.md").write_text(tasks)
            briefs = []

            async def run_group(current, brief):
                briefs.append(brief)
                agent(spec_dir, current, brief)

            result = await task_groups.run_in_groups(
                _log, "feat", spec_dir, "implementing", unchecked_task_lines, run_group
            )
            return result, briefs

    async def test_each_group_gets_its_own_session_and_the_notes_before_it(self):
        def agent(spec_dir, current, brief):
            group = task_groups.next_group(current, unchecked_task_lines(current))
            done = current
            for line in group:
                done = done.replace(line, line.replace("- [ ]", "- [x]"))
            (spec_dir / "tasks.md").write_text(done)
            with (spec_dir / task_groups.CODE_NOTES_FILENAME).open("a") as notes:
                notes.write(f"notes from {group[0].split()[3]}\n")

        result, briefs = await self._run(TASKS, agent)
        self.assertEqual(len(briefs), 2)
        self.assertIn("T002", briefs[0])
        self.assertNotIn("T003", briefs[0])
        self.assertNotIn("notes from", briefs[0])
        self.assertIn("notes from T002", briefs[1])
        self.assertFalse(unchecked_task_lines(result))

    async def test_a_group_with_no_progress_gets_two_attempts_then_stops(self):
        result, briefs = await self._run(TASKS, lambda *_: None)
        self.assertEqual(len(briefs), task_groups.MAX_ATTEMPTS)
        self.assertEqual(result, TASKS)

    async def test_the_status_shows_the_group_and_progress_through_the_stage(self):
        """The status read "implementing 1/2" (the attempt) for nearly the whole stage."""

        def agent(spec_dir, current, _brief):
            if "- [ ] T002" in current:
                (spec_dir / "tasks.md").write_text(current.replace("- [ ] T002", "- [x] T002"))

        with patch.object(task_groups.pipeline_status, "step") as step:
            await self._run(TASKS, agent)
        self.assertEqual(
            [c.kwargs["detail"] for c in step.call_args_list],
            ["T002 (1/4 done)", "T003..T004 (2/4 done)", "T003..T004 (2/4 done, retry)"],
        )
        self.assertEqual({c.args for c in step.call_args_list}, {("implementing",)})

    async def test_partial_progress_starts_the_attempts_again(self):
        tasks = "## Phase 1\n- [ ] T001 [IMPL] a\n- [ ] T002 [IMPL] b\n"
        runs = []

        def agent(spec_dir, current, _brief):
            runs.append(1)
            if len(runs) == 2:
                (spec_dir / "tasks.md").write_text(current.replace("- [ ] T001", "- [x] T001"))

        _, briefs = await self._run(tasks, agent)
        self.assertEqual(len(briefs), 2 + task_groups.MAX_ATTEMPTS)


class TestStuckReasons(unittest.TestCase):
    def test_quotes_the_latest_notes_section_for_each_stuck_task(self):
        """088: the agent wrote why T009 was blocked to code-notes.md; the stop
        listed only the unchecked task."""
        notes = (
            "# Code notes\n\n## T009 [IMPL]\n- wired the copy\n\n## T019 [IMPL]\n- done\n\n"
            "## T009 [IMPL] (amended) - BLOCKED\n- Not implemented: it imports a module T019 "
            "creates. Do T019 first.\n- Remaining: the Android tap.\n"
        )
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / task_groups.CODE_NOTES_FILENAME).write_text(notes)
            reasons = task_groups.stuck_reasons(
                Path(d), ["- [ ] T009 [IMPL] wire", "- [ ] T030 [IMPL] other"]
            )
        self.assertEqual(len(reasons), 1)
        self.assertIn("T009 [IMPL] (amended) - BLOCKED", reasons[0])
        self.assertIn("Do T019 first", reasons[0])
        self.assertNotIn("wired the copy", reasons[0])

    def test_nothing_without_notes(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(task_groups.stuck_reasons(Path(d), ["- [ ] T009 [IMPL] x"]), [])


if __name__ == "__main__":
    unittest.main()
