"""Unit tests for ch_5_docs_auto.py's pure-Python helpers: preflight() (which
gates the docs stage on ch-4-implement having actually completed) and the
docs critic prompt's regression baseline. No LLM calls."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / ".claude/agents"))
import ch_5_docs_auto as docs_auto

from agent_common.preflight_checks import public_docs_violations


def _write_spec_files(spec_dir: Path) -> None:
    (spec_dir / "spec.md").write_text("spec", encoding="utf-8")
    (spec_dir / "plan.md").write_text("plan", encoding="utf-8")
    (spec_dir / "tasks.md").write_text("tasks", encoding="utf-8")


class TestRunDisabledStage(unittest.IsolatedAsyncioTestCase):
    """run() must bail out before preflight() when the docs stage is
    disabled — no spec.md/plan.md/tasks.md or ch-4-implement completion
    marker should be required."""

    async def test_returns_early_without_calling_preflight(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config_dir = root / ".specify"
            config_dir.mkdir(parents=True)
            (config_dir / "pipeline.json").write_text(
                json.dumps({"stages": {"docs": {"enabled": False}}}), encoding="utf-8"
            )

            orig_cwd = Path.cwd()
            orig_stdout, orig_stderr = sys.stdout, sys.stderr
            try:
                os.chdir(root)
                with patch.object(docs_auto, "preflight") as mock_preflight:
                    await docs_auto.run("some-feature")
                mock_preflight.assert_not_called()
            finally:
                os.chdir(orig_cwd)
                sys.stdout, sys.stderr = orig_stdout, orig_stderr


class TestPreflight(unittest.TestCase):
    def test_exits_when_implement_stage_not_complete(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            _write_spec_files(spec_dir)

            with self.assertRaises(SystemExit) as cm:
                docs_auto.preflight(spec_dir, "some-feature")

            self.assertEqual(cm.exception.code, 1)

    def test_passes_when_implement_stage_complete(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            _write_spec_files(spec_dir)
            (spec_dir / "ch-4-implement-auto-complete").write_text(
                "completed: true\n", encoding="utf-8"
            )

            docs_auto.preflight(spec_dir, "some-feature")  # must not raise

    def test_exits_when_required_spec_file_missing(self):
        with tempfile.TemporaryDirectory() as d:
            spec_dir = Path(d)
            (spec_dir / "ch-4-implement-auto-complete").write_text(
                "completed: true\n", encoding="utf-8"
            )
            # spec.md/plan.md/tasks.md deliberately not written

            with self.assertRaises(SystemExit):
                docs_auto.preflight(spec_dir, "some-feature")


class TestDocsCriticBaseline(unittest.TestCase):
    """The critic's regression baseline is docs/ at HEAD, not a copied snapshot."""

    def _prompt(self, **kwargs):
        return docs_auto.build_docs_critic_prompt("c", "p", "pc", "s", "pl", "t", 1, **kwargs)

    def test_claude_path_tells_the_critic_to_diff_against_head(self):
        prompt = self._prompt()
        self.assertIn("git diff HEAD -- docs/", prompt)
        self.assertNotIn("ch-5-docs-baseline", prompt)

    def test_local_path_embeds_the_diff(self):
        prompt = self._prompt(docs_diff="-# Removed section")
        self.assertIn("-# Removed section", prompt)
        self.assertIn("BASELINE DIFF", prompt)


class TestPublicDocsContract(unittest.TestCase):
    """The agent and the critic get the same contract and the same reader."""

    def test_agent_and_critic_prompts_embed_contract_and_product_context(self):
        agent = docs_auto.docs_agent_definition("c", "p", "Families with kids", "s", "pl", "t")
        critic = docs_auto.build_docs_critic_prompt(
            "c", "p", "Families with kids", "s", "pl", "t", 1
        )
        for prompt in (agent.prompt, critic):
            self.assertIn(docs_auto.PUBLIC_DOCS_CONTRACT, prompt)
            self.assertIn("Families with kids", prompt)


class TestPublicDocsViolations(unittest.TestCase):
    """What a docs site publishing everything outside maintainer/ rejects."""

    def _violations(self, files: dict[str, str]) -> list[str]:
        with tempfile.TemporaryDirectory() as d:
            for name, text in files.items():
                path = Path(d) / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            return public_docs_violations(Path(d))

    def test_public_page_linking_into_maintainer_is_flagged(self):
        violations = self._violations(
            {"how-to/sign-in.md": "# Sign in\n\nSee [the runbook](../maintainer/auth-ops.md).\n"}
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("docs/how-to/sign-in.md:3", violations[0])
        self.assertIn("links into maintainer/", violations[0])

    def test_maintainer_text_on_public_page_is_flagged_even_in_code(self):
        violations = self._violations(
            {"reference/x.md": "# X\n\n```\ncat docs/maintainer/notes.md\n```\n"}
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("docs/reference/x.md:4", violations[0])

    def test_index_link_lines_pass_but_plain_mentions_do_not(self):
        violations = self._violations(
            {
                "index.md": "# Product\n\n- [Ops](maintainer/ops.md)\n\nInternals live in maintainer/.\n",
                "maintainer/ops.md": "# Ops\n\nUsers see [sign-in](../how-to/sign-in.md).\n",
            }
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("docs/index.md:5", violations[0])

    def test_clean_tree_and_missing_docs_have_no_violations(self):
        self.assertEqual(
            self._violations(
                {"reference/x.md": "# X\n\n[Y](y.md) and [site](https://e.com/maintainers)\n"}
            ),
            [],
        )
        self.assertEqual(public_docs_violations(Path("/nonexistent-docs")), [])


class TestRunResumeCommitsOwnOutput(unittest.IsolatedAsyncioTestCase):
    """The reported failure: a PASS was already on disk, the stage logged
    'Documentation is up to date', and the docs/ merge stayed uncommitted.
    Resuming must commit the docs/ merge and only exclude unrelated drift."""

    async def test_already_passing_resume_commits_docs_and_excludes_only_drift(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            spec_dir = root / "specs/004-feature"
            spec_dir.mkdir(parents=True)
            _write_spec_files(spec_dir)
            (spec_dir / "ch-4-implement-auto-complete").write_text("", encoding="utf-8")
            (spec_dir / "ch-5-docs-critic-result-1.json").write_text(
                json.dumps({"status": "PASS"}), encoding="utf-8"
            )
            memory = root / ".specify/memory"
            memory.mkdir(parents=True)
            for name in ("constitution.md", "documentation-principles.md"):
                (memory / name).write_text(name, encoding="utf-8")
            (root / "docs").mkdir()

            dirty = [
                "docs/index.md",
                "docs/reference/",
                "specs/004-feature/ch-5-docs-auto.log",
                "src/unrelated.py",
            ]
            orig_cwd = Path.cwd()
            orig_stdout, orig_stderr = sys.stdout, sys.stderr
            try:
                os.chdir(root)
                with (
                    patch.object(docs_auto.ollama, "is_stage_enabled", return_value=True),
                    patch.object(docs_auto.git, "dirty_files", return_value=dirty),
                    patch.object(docs_auto.git, "run_auto_commit") as mock_commit,
                    patch.object(docs_auto.local_agent_loop, "run_generation") as mock_gen,
                ):
                    await docs_auto.run("004-feature")
            finally:
                os.chdir(orig_cwd)
                sys.stdout, sys.stderr = orig_stdout, orig_stderr

            mock_gen.assert_not_called()
            mock_commit.assert_called_once_with(
                "after_docs", "ch-5-docs-auto", exclude=["src/unrelated.py"]
            )


class TestIsOwnOutput(unittest.TestCase):
    """Paths the docs stage itself produces must never be excluded from its
    commit as pre-existing drift — the docs agent doesn't commit its own work,
    so a resumed run finds its earlier merge still dirty."""

    def test_docs_and_spec_dir_paths_are_own_output(self):
        spec_dir = Path("specs/004-feature")
        for path in ("docs/index.md", "docs/reference/", "specs/004-feature/ch-5-docs-auto.log"):
            with self.subTest(path=path):
                self.assertTrue(docs_auto._is_own_output(path, spec_dir))

    def test_unrelated_paths_are_not_own_output(self):
        spec_dir = Path("specs/004-feature")
        for path in ("src/app.py", "docsite/index.md", "specs/003-other/spec.md"):
            with self.subTest(path=path):
                self.assertFalse(docs_auto._is_own_output(path, spec_dir))


if __name__ == "__main__":
    unittest.main()
