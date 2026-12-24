"""Unit tests for agent_common/files.py pure functions. No LLM or network calls."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / ".claude/agents"))
from agent_common import files


class TestReadOptional(unittest.TestCase):
    def test_existing_file_returns_content(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "foo.md"
            p.write_text("hello", encoding="utf-8")
            self.assertEqual(files.read_optional(p, "(missing)"), "hello")

    def test_missing_file_returns_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "missing.md"
            self.assertEqual(files.read_optional(p, "(missing)"), "(missing)")


CONSTITUTION = """# Constitution
Preamble.
## 2. Stack Constraints
Node only.
### Test stack
vitest.
## 7. Spec Gate
Specs first.
## 12. CI Requirements
`pnpm test`
"""


class TestConstitutionExcerpt(unittest.TestCase):
    def test_keeps_the_preamble_and_named_sections_whatever_their_number(self):
        excerpt = files.constitution_excerpt(CONSTITUTION, ["stack constraints", "CI Requirements"])
        self.assertIn("Preamble.", excerpt)
        self.assertIn("vitest.", excerpt)
        self.assertIn("`pnpm test`", excerpt)
        self.assertNotIn("Specs first.", excerpt)
        self.assertIn("left out of this prompt: 7. Spec Gate.", excerpt)

    def test_no_headings_means_the_whole_constitution(self):
        self.assertEqual(files.constitution_excerpt(CONSTITUTION, []), CONSTITUTION)


class TestWithAcceptedAmendments(unittest.TestCase):
    PLAN = (
        "## Pending Human Approvals\n\nNone.\n\n## Amendments to Apply\n\n"
        "<!-- template note -->\n- Constitution §14.3: CloudFront also proxies /trpc/*\n\n"
        "## Project Structure\nsrc/\n"
    )

    def _with(self, plan=None, assumptions=None):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            if plan is not None:
                (spec_dir / "plan.md").write_text(plan)
            if assumptions is not None:
                (spec_dir / "assumptions.md").write_text(assumptions)
            return files.with_accepted_amendments("CONSTITUTION", spec_dir)

    def test_accepted_amendments_apply_over_the_constitution(self):
        """077's plan changed what §14.3 lets CloudFront serve; a later critic
        reading only the old text would flag the implementation."""
        text = self._with(self.PLAN)
        self.assertTrue(text.startswith("CONSTITUTION"))
        self.assertIn("CloudFront also proxies /trpc/*", text)
        self.assertNotIn("template note", text)
        self.assertNotIn("Project Structure", text)

    def test_recorded_assumptions_are_not_blocking(self):
        self.assertIn("non-blocking", self._with("## Plan\n", "- a timeout: assumed 30 s\n"))

    def test_unchanged_without_amendments_or_assumptions(self):
        self.assertEqual(
            self._with(self.PLAN.replace("- Constitution", "None.\n- Note")), "CONSTITUTION"
        )
        self.assertEqual(self._with(), "CONSTITUTION")

    def test_critics_read_the_constitution_with_the_amendments(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d) / "specs" / "012-foo"
            spec_dir.mkdir(parents=True)
            (spec_dir / "plan.md").write_text(self.PLAN)
            constitution = Path(d) / "constitution.md"
            constitution.write_text("CONSTITUTION")
            with patch.object(files, "CONSTITUTION_PATH", constitution):
                text, plan = files.read_feature_files("critic", spec_dir, "plan.md")
                with self.assertRaises(SystemExit):
                    files.read_feature_files("critic", spec_dir, "tasks.md")
        self.assertIn("CloudFront also proxies /trpc/*", text)
        self.assertEqual(plan, self.PLAN)


class TestDecisionsToConfirm(unittest.TestCase):
    def test_lists_assumptions_and_amendments_to_apply(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            (spec_dir / "plan.md").write_text(TestWithAcceptedAmendments.PLAN)
            (spec_dir / "assumptions.md").write_text(
                "# Assumptions\n- timeout (plan): assumed 30 s\n"
            )
            text = files.decisions_to_confirm(spec_dir)
        self.assertTrue(text.startswith("## Decisions to confirm"))
        self.assertIn("- timeout (plan): assumed 30 s", text)
        self.assertNotIn("# Assumptions", text)
        self.assertIn("CloudFront also proxies /trpc/*", text)

    def test_nothing_to_confirm(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(files.decisions_to_confirm(Path(d)), "")


class TestFixUpGuidance(unittest.TestCase):
    def test_assume_cheap_details_and_ask_only_about_redoing_work(self):
        text = files.fix_up_guidance(Path("specs/012-foo"))
        self.assertIn("specs/012-foo/assumptions.md", text)
        for costly in ("technology", "data model", "Pending Human Approvals"):
            self.assertIn(costly, text)

    def test_the_pipeline_agents_and_a_fix_up_session_get_the_same_lists(self):
        from agent_common.driving_agent import ASSUME_CHEAP_CHOICES

        for text in (files.fix_up_guidance(Path("specs/012-foo")), ASSUME_CHEAP_CHOICES):
            self.assertIn(files.CHEAP_TO_CHANGE, text)
            self.assertIn(files.REDO_IF_CHANGED, text)


class TestRequireFiles(unittest.TestCase):
    def test_all_present_does_not_exit(self):
        with tempfile.TemporaryDirectory() as d:
            p1 = Path(d) / "a.md"
            p2 = Path(d) / "b.md"
            p1.write_text("x")
            p2.write_text("y")
            files.require_files("test-critic", p1, p2)  # should not raise

    def test_missing_file_exits(self):
        with tempfile.TemporaryDirectory() as d:
            p1 = Path(d) / "a.md"
            p1.write_text("x")
            missing = Path(d) / "missing.md"
            with self.assertRaises(SystemExit) as ctx:
                files.require_files("test-critic", p1, missing)
            self.assertEqual(ctx.exception.code, 1)


class TestRequireSpecFiles(unittest.TestCase):
    def test_all_present_does_not_exit(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            (spec_dir / "spec.md").write_text("x")
            log = MagicMock()
            files.require_spec_files(log, spec_dir, "spec.md")  # should not raise
            log.assert_not_called()

    def test_missing_file_exits_and_logs(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            log = MagicMock()
            with self.assertRaises(SystemExit) as ctx:
                files.require_spec_files(log, spec_dir, "plan.md")
            self.assertEqual(ctx.exception.code, 1)
            log.assert_called_once()
            self.assertIn("plan.md", log.call_args[0][0])


class TestReadChangedSourceFiles(unittest.TestCase):
    def test_reads_existing_changed_file(self):
        with tempfile.TemporaryDirectory() as d:
            old_cwd = Path.cwd()
            os.chdir(d)
            try:
                Path("backend").mkdir()
                (Path("backend") / "health.ts").write_text("export default {}", encoding="utf-8")
                result = files.read_changed_source_files(["backend/health.ts"])
                self.assertIn("backend/health.ts", result)
                self.assertIn("export default {}", result)
            finally:
                os.chdir(old_cwd)

    def test_skips_specs_and_result_files(self):
        result = files.read_changed_source_files(
            [
                "specs/001-feature/plan.md",
                "specs/001-feature/ch-1-plan-critic-result-1.json",
            ]
        )
        self.assertEqual(result, "(no changed files found)")

    def test_no_changed_files_returns_placeholder(self):
        self.assertEqual(files.read_changed_source_files([]), "(no changed files found)")


if __name__ == "__main__":
    unittest.main()


class TestReadChangedFiles(unittest.TestCase):
    def test_diff_only_shows_existing_files_as_their_diff(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as d:
            orig = Path.cwd()
            os.chdir(d)
            try:
                Path("tests").mkdir()
                Path("tests/old.test.ts").write_text("BIG OLD FILE")
                Path("tests/new.test.ts").write_text("NEW FILE")
                diffs = {"tests/old.test.ts": "@@ -1 +1 @@\n-a\n+b", "tests/new.test.ts": None}
                with patch.object(files.git, "branch_diff", side_effect=diffs.get):
                    out = files.read_changed_files(list(diffs), ("tests/",), diff_only=True)
            finally:
                os.chdir(orig)
        self.assertIn("--- tests/old.test.ts (diff against main) ---\n@@", out)
        self.assertNotIn("BIG OLD FILE", out)
        self.assertIn("--- tests/new.test.ts ---\nNEW FILE", out)

    def test_no_match_raises_instead_of_returning_a_placeholder(self):
        with self.assertRaises(files.NoChangedFilesError):
            files.read_changed_files(["src/app.ts"], ("tests/",))


class TestUnderDir(unittest.TestCase):
    def test_placeholder_segment_matches_any_one_segment(self):
        """sprognoggin's constitution names `packages/<package>/tests/`."""
        self.assertTrue(
            files._under_dir("packages/pipeline/tests/a.ts", "packages/<package>/tests/")
        )
        self.assertFalse(files._under_dir("packages/a/b/tests/a.ts", "packages/<package>/tests/"))

    def test_star_segment_matches_any_one_segment(self):
        self.assertTrue(files._under_dir("apps/web/tests/a.ts", "apps/*/tests/"))

    def test_plain_dir_is_a_prefix_match(self):
        self.assertTrue(files._under_dir("backend/tests/a.ts", "backend/tests/"))
        self.assertFalse(files._under_dir("backend/src/a.ts", "backend/tests/"))


class TestReadPlanBundle(unittest.TestCase):
    def test_appends_existing_sibling_artifacts(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            (spec_dir / "plan.md").write_text("PLAN")
            (spec_dir / "data-model.md").write_text("CaseOutcome")
            bundle = files.read_plan_bundle(spec_dir)
            self.assertTrue(bundle.startswith("PLAN"))
            self.assertIn("--- data-model.md (sibling plan artifact) ---\nCaseOutcome", bundle)
            self.assertNotIn("research.md", bundle)


class TestReadMemoryAndRequired(unittest.TestCase):
    def test_missing_memory_doc_reads_as_placeholder(self):
        with tempfile.TemporaryDirectory() as d:
            orig = Path.cwd()
            os.chdir(d)
            try:
                self.assertEqual(files.read_memory("architecture"), "(architecture.md not found)")
            finally:
                os.chdir(orig)

    def test_read_required_returns_contents_in_order_and_exits_when_missing(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d) / "a.md", Path(d) / "b.md"
            a.write_text("A")
            b.write_text("B")
            self.assertEqual(files.read_required("x", a, b), ["A", "B"])
            with self.assertRaises(SystemExit):
                files.read_required("x", a, Path(d) / "missing.md")


_OUTLINE_TREE = {"a.md": "# A\nbody a\n## A1\nmore", "b.md": "# B\nbody b"}


class TestFormatDirectoryOutline(unittest.TestCase):
    def test_full_text_paths_keep_content_and_others_keep_headings(self):
        out = files.format_directory_outline(_OUTLINE_TREE, {"b.md"})
        self.assertIn("--- a.md (headings only) ---\n# A\n## A1", out)
        self.assertNotIn("body a", out)
        self.assertIn("--- b.md ---\n# B\nbody b", out)

    def test_empty_tree_returns_empty_message(self):
        self.assertEqual(files.format_directory_outline({}, set(), "(none)"), "(none)")
