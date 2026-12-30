"""Unit tests for ch_6_validate_auto.py with git/gh/deploy/auth and the
validation agent mocked: opt-in gating, preflight, the deploy_command
contract, the generated PR description, per-commit resume, the one-retry
report check, and escalation.
No LLM calls, no browser."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / ".claude/agents"))
import ch_6_validate_auto as va

SHA = "c" * 40
FEATURE = "012-x"
SPEC = """# Feature Specification: Saved searches

### User Story 1 - Save (Priority: P1)

**Acceptance Scenarios**:

1. **Given** a search, **When** I save it, **Then** it is listed
"""
CONFIG = {"deploy_command": "deploy", "auth_command": "login"}


async def _describe(instructions, run_dir):
    (run_dir / "pr-body.md").write_text("## Summary\nSaves searches.\n")


class _ProjectCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.orig_cwd = Path.cwd()
        self.orig_streams = sys.stdout, sys.stderr
        os.chdir(self.root)
        self.spec_dir = Path("specs") / FEATURE
        self.spec_dir.mkdir(parents=True)
        (self.spec_dir / "spec.md").write_text(SPEC)
        for stage in ("ch-4-implement", "ch-5-docs"):
            (self.spec_dir / f"{stage}-auto-complete").write_text("completed: true\n")
        self._config({"stages": {"validate": {"enabled": True}}, "validation": CONFIG})

    def tearDown(self):
        os.chdir(self.orig_cwd)
        sys.stdout, sys.stderr = self.orig_streams
        self.tmp.cleanup()

    def _config(self, config):
        (self.root / ".specify").mkdir(exist_ok=True)
        (self.root / ".specify/pipeline.json").write_text(json.dumps(config))


class TestRunDisabled(_ProjectCase):
    def test_off_by_default(self):
        self._config({"validation": CONFIG})
        with patch.object(va, "preflight") as preflight:
            asyncio.run(va.run(FEATURE))
        preflight.assert_not_called()


class TestPreflight(_ProjectCase):
    def _preflight(self, dirty=(), authed=True):
        with (
            patch.object(va, "uncommitted_paths", return_value=list(dirty)),
            patch.object(va.github_pr, "gh_authenticated", return_value=authed),
            patch.object(va, "log"),
        ):
            return va.preflight(self.spec_dir)

    def test_passes(self):
        self.assertEqual(self._preflight(), CONFIG)

    def test_spec_dir_changes_do_not_block(self):
        self._preflight(dirty=[f"specs/{FEATURE}/ch-5-docs-auto-complete"])

    def test_blocks(self):
        cases = {
            "dirty app code": lambda: self._preflight(dirty=["src/app.ts"]),
            "gh unauthenticated": lambda: self._preflight(authed=False),
        }
        for name, call in cases.items():
            with self.subTest(name), self.assertRaises(SystemExit):
                call()

    def test_missing_config_keys(self):
        self._config({"validation": {"deploy_command": "d"}})
        with self.assertRaises(SystemExit):
            self._preflight()

    def test_lock_without_unlock_blocks(self):
        self._config({"validation": {**CONFIG, "lock_command": "lock"}})
        with self.assertRaises(SystemExit):
            self._preflight()

    def test_docs_incomplete_blocks_unless_disabled(self):
        (self.spec_dir / "ch-5-docs-auto-complete").unlink()
        with self.assertRaises(SystemExit):
            self._preflight()
        self._config({"stages": {"docs": {"enabled": False}}, "validation": CONFIG})
        self._preflight()

    def test_fixtures_dir_must_hold_this_features_fixtures(self):
        """051 and 072 deployed with no fixtures and came back almost all BLOCKED."""
        self._config({"validation": {**CONFIG, "fixtures_dir": "validation-fixtures"}})
        with self.assertRaises(SystemExit):
            self._preflight()
        (self.spec_dir / "validation-fixtures").mkdir()
        (self.spec_dir / "validation-fixtures" / "NONE").write_text("No email in this feature.\n")
        self._preflight()

    def test_operator_forbidden_must_be_valid_patterns(self):
        self._config({"validation": {**CONFIG, "operator_forbidden": ["prod(", "x"]}})
        with self.assertRaises(SystemExit):
            self._preflight()
        self._config({"validation": {**CONFIG, "operator_forbidden": ["--profile prod"]}})
        self._preflight()

    def test_probe_commands_need_a_command_and_description(self):
        self._config({"validation": {**CONFIG, "probe_commands": {"query": {"command": "q"}}}})
        with self.assertRaises(SystemExit):
            self._preflight()

    def test_non_claude_generation_blocks(self):
        self._config(
            {
                "validation": CONFIG,
                "generation": {"validate": {"provider": "ollama", "model": "m"}},
            }
        )
        with self.assertRaises(SystemExit):
            self._preflight()


LOCKED = {**CONFIG, "lock_command": "lock", "unlock_command": "unlock"}


def _done(returncode=0, stdout=""):
    return subprocess.CompletedProcess([], returncode, stdout, None)


class TestDeploy(_ProjectCase):
    def _deploy(self, returncode=0, stdout="building\nhttps://p.example\n", config=CONFIG):
        run_dir = self.spec_dir / "validation" / SHA[:12]
        run_dir.mkdir(parents=True, exist_ok=True)
        env = va.hook_env(FEATURE, SHA, FEATURE, 5, self.spec_dir, run_dir)
        with (
            patch.object(va, "run_shell", return_value=_done(returncode, stdout)) as run,
            patch.object(va, "log"),
        ):
            url = va.deploy(config, env, run_dir)
        return url, run

    def test_last_line_is_url_and_env_is_set(self):
        url, run = self._deploy()
        self.assertEqual(url, "https://p.example")
        env = run.call_args.kwargs["env"]
        self.assertEqual(
            (env["VALIDATION_SHA"], env["VALIDATION_BRANCH"], env["VALIDATION_PR_NUMBER"]),
            (SHA, FEATURE, "5"),
        )
        self.assertTrue(Path(env["VALIDATION_RUN_DIR"]).is_absolute())

    def test_url_is_cached_for_resume(self):
        self._deploy()
        url, run = self._deploy(stdout="")
        self.assertEqual(url, "https://p.example")
        run.assert_not_called()

    def test_shared_environment_is_redeployed_on_resume(self):
        self._deploy(config=LOCKED)
        _, run = self._deploy(stdout="https://dev.example\n", config=LOCKED)
        run.assert_called_once()

    def test_failures(self):
        for code, stdout in ((va.SUPERSEDED_EXIT_CODE, ""), (1, ""), (0, "not a url\n")):
            with self.subTest(code=code, stdout=stdout), self.assertRaises(SystemExit):
                self._deploy(code, stdout)


class TestEnvironmentLock(unittest.TestCase):
    def _hold(self, config=LOCKED, lock_rc=0, unlock_rc=0, body=lambda: None):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            return _done(lock_rc if cmd == "lock" else unlock_rc)

        with patch.object(va, "run_shell", side_effect=run), patch.object(va, "log"):
            try:
                with va.environment_lock(config, {}):
                    calls.append("body")
                    body()
                outcome = None
            except SystemExit as e:
                outcome = e.code
        return calls, outcome

    def test_unconfigured_is_a_no_op(self):
        self.assertEqual(self._hold(config=CONFIG), (["body"], None))

    def test_released_after_success(self):
        self.assertEqual(self._hold(), (["lock", "body", "unlock"], None))

    def test_released_when_the_body_fails(self):
        def fail():
            raise SystemExit(1)

        self.assertEqual(self._hold(body=fail), (["lock", "body", "unlock"], 1))

    def test_failed_lock_skips_body_and_unlock(self):
        self.assertEqual(self._hold(lock_rc=1), (["lock"], 1))

    def test_failed_unlock_after_success_fails_the_run(self):
        self.assertEqual(self._hold(unlock_rc=1), (["lock", "body", "unlock"], 1))


class TestSeed(_ProjectCase):
    def _seed(self, config, result=None):
        with (
            patch.object(va, "run_shell", return_value=result) as run,
            patch.object(va, "log"),
        ):
            return va.seed(config, {"VALIDATION_SHA": SHA}, "https://p.example"), run

    def test_unconfigured_runs_nothing(self):
        seeded, run = self._seed(CONFIG)
        self.assertEqual(seeded, "")
        run.assert_not_called()

    def test_output_describes_the_seeded_data(self):
        seeded, run = self._seed({**CONFIG, "seed_command": "seed"}, _done(0, "Sent 2 emails\n"))
        self.assertEqual(seeded, "Sent 2 emails")
        self.assertEqual(run.call_args.kwargs["env"]["VALIDATION_BASE_URL"], "https://p.example")

    def test_failure_fails(self):
        with self.assertRaises(SystemExit):
            self._seed({**CONFIG, "seed_command": "seed"}, _done(1))

    def test_seeded_data_reaches_the_agent_only_when_present(self):
        def instructions(seeded):
            return va.agent_instructions([], "spec", "qs", "", "https://p", Path("/r"), "", seeded)

        self.assertIn("--- DATA SEEDED FOR THIS RUN ---", instructions("Sent 2 emails"))
        self.assertIn("Sent 2 emails", instructions("Sent 2 emails"))
        self.assertNotIn("SEEDED", instructions(""))


class TestMcpServer(unittest.TestCase):
    def test_origin_allowlist_and_pinned_version(self):
        server = va.mcp_server(
            {"allowed_origins": ["https://auth.example"]},
            "https://p.example/app?x=1",
            Path("/s.json"),
            Path("/run"),
        )
        args = server["args"]
        self.assertIn(f"@playwright/mcp@{va.PLAYWRIGHT_MCP_VERSION}", args)
        self.assertIn("--allowed-origins=https://p.example;https://auth.example", args)
        self.assertIn(f"--storage-state={Path('/s.json')}", args)
        self.assertIn("--browser=chromium", args)

    def test_confined_to_run_dir_without_credentials(self):
        env = {"PATH": "/bin", "HOME": "/h", "npm_config_cache": "/c", "AWS_SECRET_ACCESS_KEY": "s"}
        env |= {"GH_TOKEN": "t", "VALIDATION_DATABASE_URL": "postgres://u:p@h/d"}
        with patch.dict(os.environ, env, clear=True):
            server = va.mcp_server({}, "https://p.example", Path("/s.json"), Path("/run"))
        self.assertEqual(server["command"], "env")
        args = server["args"]
        self.assertEqual(args[:3], ["-i", "-C", str(Path("/run").resolve())])
        self.assertEqual(
            args[3 : args.index("npx")], ["PATH=/bin", "HOME=/h", "npm_config_cache=/c"]
        )
        self.assertIn("--ignore-roots", args)


class TestDeployOrigins(unittest.TestCase):
    """Per-branch deploys (sprognoggin b086) upload to a bucket whose origin varies
    by deploy, so it can't sit in the static allowed_origins list."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)

    def _origins(self, config=None):
        with patch.object(va, "log"):
            server = va.mcp_server(
                config or {"allowed_origins": ["https://auth.example"]},
                "https://p.example/app",
                Path("/s.json"),
                self.run_dir,
            )
        [flag] = [a for a in server["args"] if a.startswith("--allowed-origins=")]
        return flag.removeprefix("--allowed-origins=").split(";")

    def test_no_file_keeps_the_configured_origins(self):
        self.assertEqual(self._origins(), ["https://p.example", "https://auth.example"])

    def test_file_origins_are_appended_in_order_without_duplicates(self):
        (self.run_dir / "allowed-origins").write_text(
            "# this branch's buckets\n"
            "https://b086-bucket.s3.example\n"
            "\n"
            "https://auth.example\n"
            "http://localhost:9000\n"
            "https://b086-bucket.s3.example\n"
        )
        self.assertEqual(
            self._origins(),
            [
                "https://p.example",
                "https://auth.example",
                "https://b086-bucket.s3.example",
                "http://localhost:9000",
            ],
        )

    def test_a_line_that_is_not_a_bare_origin_fails_the_run_naming_it(self):
        for bad in (
            "https://x.example.com/path",
            "https://x.example.com/",
            "*.example.com",
            "https://*.example.com",
            "ftp://x",
            "http://example.com",
            "https://user@x.example.com",
        ):
            with self.subTest(bad=bad):
                (self.run_dir / "allowed-origins").write_text(f"https://ok.example\n{bad}\n")
                with patch.object(va, "log") as log, self.assertRaises(SystemExit):
                    va.mcp_server({}, "https://p.example", Path("/s.json"), self.run_dir)
                message = log.call_args[0][0]
                self.assertIn(str(self.run_dir / "allowed-origins"), message)
                self.assertIn("line 2", message)
                self.assertIn(repr(bad), message)

    def test_resumed_run_with_cached_base_url_still_applies_the_file(self):
        (self.run_dir / "base-url").write_text("https://p.example\n")
        (self.run_dir / "allowed-origins").write_text("https://b086-bucket.s3.example\n")
        with patch.object(va, "run_hook") as hook:
            base_url = va.deploy({}, {}, self.run_dir)
        hook.assert_not_called()
        with patch.object(va, "log"):
            server = va.mcp_server({}, base_url, Path("/s.json"), self.run_dir)
        self.assertIn(
            "--allowed-origins=https://p.example;https://b086-bucket.s3.example", server["args"]
        )


class TestEnsureBrowser(_ProjectCase):
    def _ensure(self, install_rc=0, ldd_out=""):
        shell = (
            self.root
            / "browsers/chromium_headless_shell-1/chrome-headless-shell-linux64/chrome-headless-shell"
        )
        shell.parent.mkdir(parents=True)
        shell.write_text("")

        def run(cmd, **kwargs):
            out = ldd_out if cmd[0] == "ldd" else ""
            return subprocess.CompletedProcess(cmd, install_rc, out, "boom")

        with (
            patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(self.root / "browsers")}),
            patch.object(va.subprocess, "run", side_effect=run) as mock_run,
            patch.object(va, "log"),
        ):
            va.ensure_browser({})
        return mock_run

    def test_installs_the_mcp_servers_own_playwright_build(self):
        install = self._ensure().call_args_list[0][0][0]
        self.assertEqual(
            install,
            ["npx", "-y", "-p", f"@playwright/mcp@{va.PLAYWRIGHT_MCP_VERSION}", "playwright",
             "install", "chromium"],
        )  # fmt: skip

    def test_missing_os_libraries_fail_clearly(self):
        with self.assertRaises(SystemExit):
            self._ensure(ldd_out="\tlibnss3.so => not found\n\tlibc.so.6 => /lib/libc.so.6\n")

    def test_failed_download_fails(self):
        with self.assertRaises(SystemExit):
            self._ensure(install_rc=1)


class TestRunDirScope(unittest.TestCase):
    def test_only_run_dir_is_readable_or_writable(self):
        hook = va._run_dir_scope_hook(Path("/runs/run"))
        for path, decision in (
            ("/runs/run/report.json", None),
            ("/runs/run/../../workspace/prisma/.env.validation", "deny"),
            ("/workspace/src/a.ts", "deny"),
        ):
            with self.subTest(path):
                result = asyncio.run(hook({"tool_input": {"file_path": path}}, 1, None))
                self.assertEqual(
                    result.get("hookSpecificOutput", {}).get("permissionDecision"), decision
                )

    def test_agent_gets_no_repo_search_tools_and_scoped_reads(self):
        captured = {}

        def fake_query(prompt, options):
            captured["options"] = options

        async def fake_stream(_):
            return None

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(va, "query", side_effect=fake_query),
            patch.object(va, "stream_query", side_effect=fake_stream),
        ):
            asyncio.run(va.run_validation_agent("i" * 200_000, "t", {}, {}, Path(tmp)))
            options = captured["options"]
            self.assertEqual(sorted(options.tools), ["Read", "Write"])
            self.assertNotIn("Glob", options.allowed_tools)
            self.assertEqual(options.disallowed_tools, ["mcp__playwright__browser_run_code_unsafe"])
            scope, session = options.hooks["PreToolUse"]
            self.assertEqual(scope.matcher, "Read|Write")
            for tool in (va.CLOSE_BROWSER_TOOL, "mcp__playwright__browser_navigate"):
                self.assertRegex(tool, f"^(?:{session.matcher})$")
            self.assertEqual(options.system_prompt["type"], "file")
            self.assertEqual(Path(options.system_prompt["path"]).read_text(), "i" * 200_000)


class TestVerdictCounts(unittest.TestCase):
    def test_tallies_report_json(self):
        verdicts = ["PASS", "PASS", "FAIL", "BLOCKED"]
        report = {"scenarios": [{"id": f"S{i}", "verdict": v} for i, v in enumerate(verdicts)]}
        self.assertEqual(va.verdict_counts(report), "4 scenario(s): 1 BLOCKED, 1 FAIL, 2 PASS")


class TestAgentNotes(unittest.TestCase):
    def _instructions(self, notes):
        return va.agent_instructions([], "spec", "qs", "", "https://p", Path("/r"), notes)

    def test_notes_are_included_only_when_set(self):
        self.assertIn(
            "--- PROJECT NOTES ---\nUse at most 2 imports.",
            self._instructions("Use at most 2 imports.\n"),
        )
        self.assertNotIn("PROJECT NOTES", self._instructions(""))


async def _no_operator(*_args, **_kwargs):
    pass


class _RunCase(_ProjectCase):
    """End-to-end through run() with every external effect mocked."""

    def _agent_writing(self, *reports):
        """A fake run_validation_agent that writes reports[N] on its Nth call."""
        reports = iter(reports)
        calls = []

        async def agent(instructions, task, config, mcp, run_dir, **_):
            calls.append(task)
            report = next(reports)
            for entry in report.get("scenarios", []):
                if entry.get("record"):
                    (run_dir / f"{entry['id']}.webm").write_bytes(b"x")
            (run_dir / "report.json").write_text(json.dumps(report))

        return agent, calls

    def _run(self, agent, config=CONFIG, git=None, draft=False, operator=None, **run_args):
        pr = {"number": 5, "url": "https://gh/pr/5", "body": "", "baseRefName": "main"}
        pr["isDraft"] = draft
        with (
            patch.object(va, "preflight", return_value=config),
            patch.object(
                va,
                "_git",
                side_effect=git or (lambda *a: SHA if a == ("rev-parse", "HEAD") else FEATURE),
            ),
            patch.object(va.github_pr, "push_branch") as push,
            patch.object(va.github_pr, "find_pr", return_value=None),
            patch.object(va, "run_description_agent", side_effect=_describe),
            patch.object(va, "branch_changes", return_value=""),
            patch.object(va.github_pr, "ensure_draft_pr", return_value=pr) as ensure_pr,
            patch.object(va, "deploy", return_value="https://p.example") as deploy,
            patch.object(va, "ensure_browser"),
            patch.object(va, "login", return_value=Path("s.json")),
            patch.object(va, "run_validation_agent", side_effect=agent),
            patch.object(va, "run_operator_agent", side_effect=operator or _no_operator),
            patch.object(va.github_pr, "post_comment_once", return_value=True) as comment,
            patch.object(va, "post_usage_report") as self.usage_report,
            patch.object(va, "log") as self.log,
        ):
            try:
                asyncio.run(va.run(FEATURE, **run_args))
                exited = None
            except SystemExit as e:
                exited = e.code
        self.deploy = deploy
        return exited, push, ensure_pr, comment


class TestRun(_RunCase):
    def test_finished_report_is_posted_without_redeploying(self):
        run_dir = self.spec_dir / "validation" / SHA[:12]
        run_dir.mkdir(parents=True)
        (run_dir / "base-url").write_text("https://p.example\n")
        (run_dir / "US1-AS1.webm").write_bytes(b"x")
        report = {"scenarios": [{"id": "US1-AS1", "verdict": "PASS", "observed": "ok"}]}
        (run_dir / "report.json").write_text(json.dumps(report))
        agent, calls = self._agent_writing()
        with patch.object(va, "run_shell") as hooks:
            exited, _, _, comment = self._run(agent, config=LOCKED)
        self.assertIsNone(exited)
        self.deploy.assert_not_called()
        hooks.assert_not_called()
        self.assertEqual(calls, [])
        comment.assert_called_once()
        self.usage_report.assert_called_once_with(5, FEATURE)

    def test_shared_environment_is_locked_around_deploy_and_validation(self):
        passing = {
            "scenarios": [{"id": "US1-AS1", "verdict": "PASS", "observed": "ok", "record": 1}]
        }
        agent, _ = self._agent_writing(passing)
        with patch.object(va, "run_shell", return_value=_done()) as hooks:
            self.assertIsNone(self._run(agent, config=LOCKED)[0])
        self.assertEqual([c.args[0] for c in hooks.call_args_list], ["lock", "unlock"])

    def test_all_pass_marks_complete_without_committing(self):
        passing = {
            "scenarios": [{"id": "US1-AS1", "verdict": "PASS", "observed": "ok", "record": 1}]
        }
        agent, calls = self._agent_writing(passing)
        exited, push, ensure_pr, comment = self._run(agent)
        self.assertIsNone(exited)
        push.assert_called_once()
        self.assertEqual(ensure_pr.call_args[0][1], "Saved searches")
        body = ensure_pr.call_args[0][2]
        self.assertTrue(body.startswith("## Summary\nSaves searches."))
        self.assertTrue(body.endswith(va.github_pr.GENERATED_MARKER))
        self.assertIn(f"sha: {SHA}", (self.spec_dir / "ch-6-validate-auto-complete").read_text())
        self.assertEqual(len(calls), 1)
        comment.assert_called_once()

        again, calls2 = self._agent_writing()
        self.assertIsNone(self._run(again)[0])
        self.assertEqual(calls2, [])

    def test_failure_escalates_after_posting(self):
        failing = {
            "scenarios": [{"id": "US1-AS1", "verdict": "FAIL", "observed": "gone", "record": 1}]
        }
        agent, _ = self._agent_writing(failing)
        exited, _, _, comment = self._run(agent)
        self.assertEqual(exited, 1)
        comment.assert_called_once()
        escalation = (self.spec_dir / va.ESCALATION_FILENAME).read_text()
        self.assertIn("US1-AS1** FAIL: gone", escalation)
        self.assertIn("assumptions.md", escalation)
        self.assertFalse((self.spec_dir / "ch-6-validate-auto-complete").exists())

    def test_incomplete_report_gets_one_retry(self):
        unrecorded = {"scenarios": [{"id": "US1-AS1", "verdict": "PASS", "observed": "ok"}]}
        recorded = {
            "scenarios": [{"id": "US1-AS1", "verdict": "PASS", "observed": "ok", "record": 1}]
        }
        agent, calls = self._agent_writing(unrecorded, recorded)
        self.assertIsNone(self._run(agent)[0])
        self.assertEqual(len(calls), 2)
        self.assertIn("no recording", calls[1])

    def test_running_out_of_turns_keeps_the_report_and_finishes_it(self):
        """098: the agent hit 300 turns at 14 of 39 scenarios and the partial report was lost."""
        partial = {"scenarios": []}
        passing = {
            "scenarios": [{"id": "US1-AS1", "verdict": "PASS", "observed": "ok", "record": 1}]
        }
        write, calls = self._agent_writing(partial, passing)

        async def agent(instructions, task, config, mcp, run_dir, **_):
            await write(instructions, task, config, mcp, run_dir)
            if len(calls) == 1:
                raise va.ResultError("Reached maximum number of turns (300)")

        self.assertIsNone(self._run(agent)[0])
        self.assertEqual(len(calls), 2)
        self.assertIn("US1-AS1: missing from report", calls[1])

    def test_turn_budget_scales_with_the_scenarios(self):
        scenarios = [va.vr.Scenario(f"SC-{n:03}", "x") for n in range(39)]
        self.assertEqual(va.agent_max_turns(CONFIG, scenarios[:3]), va.DEFAULT_MAX_TURNS)
        self.assertEqual(va.agent_max_turns(CONFIG, scenarios), 39 * va.TURNS_PER_SCENARIO)
        self.assertEqual(va.agent_max_turns({**CONFIG, "max_turns": 50}, scenarios), 50)

    def test_still_invalid_after_retry_escalates_without_posting(self):
        unrecorded = {"scenarios": [{"id": "US1-AS1", "verdict": "PASS", "observed": "ok"}]}
        agent, calls = self._agent_writing(unrecorded, unrecorded)
        exited, _, _, comment = self._run(agent)
        self.assertEqual(exited, 1)
        self.assertEqual(len(calls), 2)
        comment.assert_not_called()
        self.assertIn("Report Invalid", (self.spec_dir / va.ESCALATION_FILENAME).read_text())


UNFIT = {"setup_problem": "requests to https://db.example are blocked"}


class TestSetupProblem(_RunCase):
    """098's first run: blocked origins turned 34 of 36 scenarios BLOCKED."""

    def test_escalates_without_attempting_scenarios_or_posting(self):
        agent, calls = self._agent_writing(UNFIT)
        exited, _, _, comment = self._run(agent)
        self.assertEqual(exited, 1)
        self.assertEqual(len(calls), 1)
        comment.assert_not_called()
        escalation = (self.spec_dir / va.ESCALATION_FILENAME).read_text()
        self.assertIn("Environment Not Ready", escalation)
        self.assertIn("db.example are blocked", escalation)

    def test_rerun_checks_the_environment_again(self):
        self._run(self._agent_writing(UNFIT)[0])
        passing = {
            "scenarios": [{"id": "US1-AS1", "verdict": "PASS", "observed": "ok", "record": 1}]
        }
        agent, calls = self._agent_writing(passing)
        self.assertIsNone(self._run(agent)[0])
        self.assertEqual(len(calls), 1)


PROBES = {
    **CONFIG,
    "probe_commands": {"query": {"command": "echo", "description": "Read-only SQL."}},
}
BLOCKED_REPORT = {
    "scenarios": [{"id": "US1-AS1", "verdict": "BLOCKED", "reason": "the row isn't visible"}]
}


class TestOperatorPhase(_RunCase):
    """103 and 104 ended 25 of 27 and 32 of 34 BLOCKED "needs operator access":
    the operator phase could only run fixed probes, and settled none."""

    def _operator(self, verdict, cite_transcript=True, ids=("US1-AS1",)):
        """A fake operator agent that runs a command through the transcript hook
        and rewrites the entries."""
        run_dir = self.spec_dir / "validation" / SHA[:12]
        self.operator_calls = []

        async def operator(instructions, task, config, servers, run_dir_arg, **_):
            self.operator_calls.append(task)
            hook = va._operator_transcript_hook(run_dir)
            result = await hook(
                {
                    "tool_name": "Bash",
                    "tool_input": {"command": "aws logs filter-log-events"},
                    "tool_response": {"stdout": "saved row 1", "stderr": ""},
                },
                None,
                None,
            )
            transcript = result["hookSpecificOutput"]["additionalContext"].split(": ", 1)[1]
            report = json.loads((run_dir / "report.json").read_text())
            for entry in report["scenarios"]:
                if entry["id"] in ids and entry["id"] in task:
                    entry.update(
                        verdict=verdict,
                        method="probe",
                        observed="the row is saved",
                        evidence=[transcript] if cite_transcript else [],
                    )
            (run_dir / "report.json").write_text(json.dumps(report))

        return operator

    def test_operator_verdict_settles_a_blocked_scenario_without_probes(self):
        exited, _, _, comment = self._run(
            self._agent_writing(BLOCKED_REPORT)[0], operator=self._operator("PASS")
        )
        self.assertIsNone(exited)
        run_dir = self.spec_dir / "validation" / SHA[:12]
        report = json.loads((run_dir / "report.json").read_text())
        self.assertEqual(report["scenarios"][0]["verdict"], "PASS")
        self.assertEqual(report["operator_phase"], "done")
        self.assertIn("saved row 1", (run_dir / "probe-1.txt").read_text())
        self.assertIn("probe: ", comment.call_args[0][1])

    def test_operator_verdict_without_a_transcript_is_discarded(self):
        exited, *_ = self._run(
            self._agent_writing(BLOCKED_REPORT)[0],
            operator=self._operator("PASS", cite_transcript=False),
        )
        self.assertEqual(exited, 1)
        self.assertIn("US1-AS1** BLOCKED", (self.spec_dir / va.ESCALATION_FILENAME).read_text())

    def test_each_scenario_group_gets_its_own_operator_agent(self):
        (self.spec_dir / "spec.md").write_text(
            SPEC + "\n### User Story 2 - Share (Priority: P2)\n\n**Acceptance Scenarios**:\n\n"
            "1. **Given** a saved search, **When** I share it, **Then** it is sent\n"
        )
        blocked = {
            "scenarios": [
                {"id": "US1-AS1", "verdict": "BLOCKED", "reason": "needs operator access"},
                {"id": "US2-AS1", "verdict": "BLOCKED", "reason": "needs operator access"},
            ]
        }
        operator = self._operator("PASS", ids=("US1-AS1", "US2-AS1"))
        self.assertIsNone(self._run(self._agent_writing(blocked, blocked)[0], operator=operator)[0])
        self.assertEqual(len(self.operator_calls), 2)

    def test_a_changed_repository_escalates(self):
        state = {"dirty": False}

        def git(*args):
            if args == ("rev-parse", "HEAD"):
                return SHA
            if args[:1] == ("status",):
                return " M src/app.ts" if state["dirty"] else ""
            return FEATURE

        async def editing_operator(*_args, **_kwargs):
            state["dirty"] = True

        exited, *_ = self._run(
            self._agent_writing(BLOCKED_REPORT)[0], git=git, operator=editing_operator
        )
        self.assertEqual(exited, 1)
        escalation = (self.spec_dir / va.ESCALATION_FILENAME).read_text()
        self.assertIn("src/app.ts", escalation)

    def test_manual_checks_are_printed_with_their_steps(self):
        manual = {
            "scenarios": [
                {
                    "id": "US1-AS1",
                    "verdict": "BLOCKED",
                    "reason": "needs an iPhone",
                    "manual": True,
                    "check": {"steps": ["Open the app on an iPhone"], "expected": "It opens"},
                }
            ]
        }
        self.assertIsNone(self._run(self._agent_writing(manual)[0])[0])
        logged = "\n".join(str(c.args[0]) for c in self.log.call_args_list)
        self.assertIn("   - Open the app on an iPhone\n   Expected: It opens", logged)

    def test_only_manual_checks_left_skips_the_phase(self):
        manual = {
            "scenarios": [
                {
                    "id": "US1-AS1",
                    "verdict": "BLOCKED",
                    "reason": "needs an iPhone",
                    "manual": True,
                    "check": {"steps": ["Open the app on an iPhone"], "expected": "It opens"},
                }
            ]
        }
        operator = self._operator("PASS")
        self.assertIsNone(self._run(self._agent_writing(manual)[0], operator=operator)[0])
        self.assertEqual(self.operator_calls, [])


GUARDED = {**LOCKED, "operator_forbidden": [r"--profile\s+prod"]}


class TestOperatorGuards(unittest.TestCase):
    def _decide(self, command):
        hook = va._operator_bash_guard(GUARDED)
        result = asyncio.run(
            hook({"tool_name": "Bash", "tool_input": {"command": command}}, 1, None)
        )
        return "deny" if result else "allow"

    def test_changes_to_the_repository_deploys_and_red_lines_are_refused(self):
        for command in (
            "git commit -am fix",
            "git push origin HEAD",
            "git -C . checkout main",
            "git log -1; git branch -D old",
            "cd infra && npx cdk deploy --all",
            "terraform destroy",
            "deploy",
            "pnpm lock && unlock",
            "aws logs tail x --profile  prod",
            "gh pr merge 5",
        ):
            with self.subTest(command):
                self.assertEqual(self._decide(command), "deny")

    def test_a_long_run_of_options_is_checked_quickly(self):
        start = time.monotonic()
        self.assertEqual(self._decide("git " + "-C -! " * 40 + "status"), "allow")
        self.assertEqual(self._decide("git -C . -c core.pager=cat commit -m x"), "deny")
        self.assertLess(time.monotonic() - start, 1)

    def test_looking_is_allowed(self):
        for command in (
            "aws logs filter-log-events --log-group-name /aws/lambda/dev-api",
            "git log --oneline -5",
            "git diff HEAD~1 -- src/",
            "git branch --list",
            "git -C . status",
            "gh run list --limit 3",
            "psql -c 'select 1'",
        ):
            with self.subTest(command):
                self.assertEqual(self._decide(command), "allow")


class TestMergeOperatorVerdicts(unittest.TestCase):
    def test_only_blocked_entries_can_change(self):
        scenarios = [va.vr.Scenario("US1-AS1", "a"), va.vr.Scenario("US1-AS2", "b")]
        before = {
            "scenarios": [
                {"id": "US1-AS1", "verdict": "PASS", "observed": "seen"},
                {"id": "US1-AS2", "verdict": "BLOCKED", "reason": "not visible"},
            ]
        }
        after = {
            "scenarios": [
                {"id": "US1-AS1", "verdict": "FAIL", "method": "probe", "observed": "x"},
                {"id": "US1-AS2", "verdict": "BLOCKED", "reason": "no probe shows it"},
            ]
        }
        with tempfile.TemporaryDirectory() as d, patch.object(va, "log"):
            merged = va.merge_operator_verdicts(before, after, scenarios, Path(d))
        self.assertEqual(merged["scenarios"][0], before["scenarios"][0])
        self.assertEqual(merged["scenarios"][1]["reason"], "no probe shows it")

    def test_a_manual_check_is_left_as_it_was(self):
        scenarios = [va.vr.Scenario("US1-AS1", "a")]
        manual = {"id": "US1-AS1", "verdict": "BLOCKED", "reason": "device", "manual": True}
        after = {"scenarios": [{"id": "US1-AS1", "verdict": "BLOCKED", "reason": "still"}]}
        with tempfile.TemporaryDirectory() as d, patch.object(va, "log"):
            merged = va.merge_operator_verdicts({"scenarios": [manual]}, after, scenarios, Path(d))
        self.assertEqual(merged["scenarios"], [manual])


class TestRunProbe(unittest.TestCase):
    def test_args_are_quoted_and_the_transcript_is_numbered(self):
        with tempfile.TemporaryDirectory() as d:
            run_dir = Path(d)
            first, _ = va.run_probe("echo", ["a; touch pwned"], dict(os.environ), run_dir)
            second, output = va.run_probe("echo", ["b"], dict(os.environ), run_dir)
            self.assertEqual((first.name, second.name), ("probe-1.txt", "probe-2.txt"))
            self.assertIn("a; touch pwned", first.read_text())
            self.assertFalse((run_dir / "pwned").exists())
            self.assertTrue(output.startswith("exit 0"))


class TestPrDescription(_ProjectCase):
    def setUp(self):
        super().setUp()
        self.run_dir = self.spec_dir / "validation" / SHA[:12]
        self.run_dir.mkdir(parents=True)

    def _body(self, agent, changes=lambda *a: ""):
        with (
            patch.object(va, "run_description_agent", side_effect=agent) as describe,
            patch.object(va, "branch_changes", side_effect=changes),
            patch.object(va, "log"),
        ):
            body = asyncio.run(va.pr_body(FEATURE, self.spec_dir, SPEC, self.run_dir))
        return body, describe

    def test_generated_once_per_commit(self):
        body, _ = self._body(_describe)
        self.assertIn("Saves searches.", body)
        self.assertIn("ch-6-validate-auto", body)
        again, describe = self._body(_describe)
        self.assertEqual(again, body)
        describe.assert_not_called()

    def test_lists_the_decisions_to_confirm(self):
        """Assumed values and amendments to apply are reviewed at the end, in the PR."""
        (self.spec_dir / "assumptions.md").write_text("- retry limit (implement): assumed 3\n")
        body, _ = self._body(_describe)
        self.assertIn("## Decisions to confirm", body)
        self.assertIn("- retry limit (implement): assumed 3", body)

    def test_agent_failure_falls_back_to_a_regenerable_stub(self):
        async def broken(instructions, run_dir):
            raise RuntimeError("boom")

        body, _ = self._body(broken)
        self.assertIn(f"specs/{FEATURE}/spec.md", body)
        self.assertTrue(va.github_pr.harness_owns_body(body))
        self.assertFalse((self.run_dir / "pr-body.md").exists())

    def test_session_limit_is_not_swallowed(self):
        async def limited(instructions, run_dir):
            raise va.SessionLimitError("limit")

        with self.assertRaises(va.SessionLimitError):
            self._body(limited)

    def test_instructions_carry_artifacts_and_followup_link(self):
        (self.spec_dir / "plan.md").write_text("PLAN TEXT")
        (self.spec_dir / "tasks.md").write_text("- [ ] T1 [TEST] covers save\n- [ ] T2 [IMPL] x\n")
        (self.spec_dir / va.FOLLOWUP_FILENAME).write_text("High: refresh grace period is 60s")
        captured = {}

        async def capture(instructions, run_dir):
            captured["i"] = instructions

        self._body(capture, changes=lambda *a: f"DIFF{a}")
        instructions = captured["i"]
        for expected in ("PLAN TEXT", "T1 [TEST] covers save", "DIFF('--', 'docs/')"):
            self.assertIn(expected, instructions)
        self.assertNotIn("T2 [IMPL]", instructions)
        self.assertIn(f"`specs/{FEATURE}/{va.FOLLOWUP_FILENAME}`", instructions)
        self.assertIn("High: refresh grace period is 60s", instructions)

    def test_human_owned_pr_is_not_redescribed(self):
        pr = {"number": 3, "url": "u", "body": "Written by a human", "baseRefName": "main"}
        with (
            patch.object(va.github_pr, "push_branch"),
            patch.object(va.github_pr, "find_pr", return_value=pr),
            patch.object(va.github_pr, "ensure_draft_pr", return_value=pr),
            patch.object(va, "run_description_agent") as describe,
            patch.object(va, "log"),
        ):
            asyncio.run(va.open_pr(SPEC, FEATURE, FEATURE, self.spec_dir, self.run_dir))
        describe.assert_not_called()

    def test_description_agent_can_only_write_in_the_run_dir(self):
        captured = {}

        def fake_query(prompt, options):
            captured["options"] = options

        async def fake_stream(_):
            return None

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(va, "query", side_effect=fake_query),
            patch.object(va, "stream_query", side_effect=fake_stream),
        ):
            asyncio.run(va.run_description_agent("i" * 200_000, Path(tmp)))
            options = captured["options"]
            self.assertEqual(options.tools, ["Write"])
            [matcher] = options.hooks["PreToolUse"]
            self.assertEqual(matcher.matcher, "Write")
            # Over Linux's 128 KiB single-argument limit, so it must not go on the command line.
            self.assertEqual(options.system_prompt["type"], "file")
            self.assertEqual(Path(options.system_prompt["path"]).read_text(), "i" * 200_000)


class TestPrTitle(unittest.TestCase):
    def test_strips_template_prefix(self):
        self.assertEqual(va.pr_title(SPEC, FEATURE), "Saved searches")
        self.assertEqual(va.pr_title("no heading", FEATURE), FEATURE)


if __name__ == "__main__":
    unittest.main()


GUIDE = "# Ops\n\n## Writing a feature's fixtures\n\nUse fixtures.json.\n\n## Other\n\nx\n"
DRAFTING = {
    **CONFIG,
    "fixtures_dir": "validation-fixtures",
    "fixtures_guide": "docs/ops.md#writing-a-features-fixtures",
}


class _FixturesCase(_ProjectCase):
    def setUp(self):
        super().setUp()
        (self.root / "docs").mkdir()
        (self.root / "docs/ops.md").write_text(GUIDE)
        for args in (
            ["init", "-q"],
            ["config", "user.email", "t@example.com"],
            ["config", "user.name", "t"],
            ["add", "-A"],
            ["commit", "-q", "-m", "init"],
        ):
            subprocess.run(["git", *args], check=True, capture_output=True)
        self.fixtures = self.spec_dir / "validation-fixtures"

    def _head(self):
        return va._git("rev-parse", "HEAD")

    def _prepare(self, config=DRAFTING, writes=("fixtures.json",)):
        calls = []

        async def agent(instructions, config, fixtures_dir):
            calls.append(instructions)
            for name in writes:
                fixtures_dir.mkdir(parents=True, exist_ok=True)
                (fixtures_dir / name).write_text('{"US1-AS1": "email.eml"}')

        with patch.object(va, "run_fixtures_agent", side_effect=agent), patch.object(va, "log"):
            asyncio.run(va.prepare_fixtures(config, self.spec_dir, FEATURE))
        return calls


class TestFixturesConfig(_FixturesCase):
    def test_guide_section_and_types(self):
        self.assertIsNone(va._config_problem(DRAFTING, self.spec_dir))
        bad = {
            "unknown heading": {**DRAFTING, "fixtures_guide": "docs/ops.md#nope"},
            "missing file": {**DRAFTING, "fixtures_guide": "docs/gone.md"},
            "no fixtures_dir": {**CONFIG, "fixtures_guide": "docs/ops.md"},
            "empty check command": {**DRAFTING, "fixtures_check_command": " "},
            "bad turn budget": {**DRAFTING, "fixtures_max_turns": "60"},
        }
        for name, config in bad.items():
            with self.subTest(name):
                self.assertIsNotNone(va._config_problem(config, self.spec_dir))

    def test_guide_text_is_the_named_section(self):
        text, problem = va.fixtures_guide_text("docs/ops.md#writing-a-features-fixtures")
        self.assertIsNone(problem)
        self.assertIn("Use fixtures.json", text)
        self.assertNotIn("## Other", text)


class TestPrepareFixtures(_FixturesCase):
    def test_drafts_and_commits_before_head_is_read(self):
        before = self._head()
        calls = self._prepare()
        self.assertEqual(len(calls), 1)
        self.assertIn("Use fixtures.json", calls[0])
        self.assertNotEqual(self._head(), before)
        self.assertEqual(va._git("log", "-1", "--format=%s"), va.FIXTURES_COMMIT_SUBJECT)
        self.assertEqual(va._git("status", "--porcelain"), "")
        self.assertIn("drafted by an agent", va.fixtures_note(DRAFTING, self.spec_dir))

    def test_rerun_does_not_draft_again(self):
        self._prepare()
        head = self._head()
        self.assertEqual(self._prepare(), [])
        self.assertEqual(self._head(), head)

    def test_agent_writing_nothing_fails_before_anything_else(self):
        head = self._head()
        with self.assertRaises(SystemExit):
            self._prepare(writes=())
        self.assertEqual(self._head(), head)

    def test_failed_check_escalates_without_committing(self):
        head = self._head()
        with self.assertRaises(SystemExit):
            self._prepare(config={**DRAFTING, "fixtures_check_command": "echo bad id; exit 1"})
        self.assertEqual(self._head(), head)
        escalation = (self.spec_dir / va.ESCALATION_FILENAME).read_text()
        self.assertIn("Fixtures Invalid", escalation)
        self.assertIn("bad id", escalation)

    def test_a_human_edit_is_not_reported_as_drafted(self):
        self._prepare()
        (self.fixtures / "fixtures.json").write_text("{}")
        subprocess.run(["git", "commit", "-qam", "test: fix fixtures"], check=True)
        self.assertEqual(va.fixtures_note(DRAFTING, self.spec_dir), "")

    def test_without_a_guide_missing_fixtures_still_fail_preflight(self):
        config = {**CONFIG, "fixtures_dir": "validation-fixtures"}
        self.assertIn("missing or empty", va._config_problem(config, self.spec_dir))


class TestFixturesAgentScope(unittest.TestCase):
    def _decide(self, tool, tool_input):
        with tempfile.TemporaryDirectory() as d:
            cwd = Path.cwd()
            os.chdir(d)
            try:
                hook = va._path_scope_hook(Path("specs/012-x/fx"), (Path("specs"), Path("docs")))
                result = asyncio.run(
                    hook({"tool_name": tool, "tool_input": tool_input}, None, None)
                )
            finally:
                os.chdir(cwd)
        return "deny" if result else "allow"

    def test_writes_only_in_the_fixtures_dir_and_reads_only_specs_and_docs(self):
        cases = {
            ("Write", "specs/012-x/fx/fixtures.json"): "allow",
            ("Write", "specs/012-x/plan.md"): "deny",
            ("Read", "docs/ops.md"): "allow",
            ("Read", ".env"): "deny",
        }
        for (tool, path), expected in cases.items():
            with self.subTest(tool=tool, path=path):
                self.assertEqual(self._decide(tool, {"file_path": path}), expected)
        self.assertEqual(self._decide("Glob", {"pattern": "**/*.json", "path": "specs"}), "allow")
        self.assertEqual(self._decide("Glob", {"pattern": "**/.env"}), "deny")
        self.assertEqual(self._decide("Glob", {"pattern": "../**", "path": "specs"}), "deny")


class TestRunDraftsBeforeReadingHead(_RunCase):
    def test_fixtures_are_prepared_before_the_commit_is_chosen(self):
        order = []

        async def prepare(config, spec_dir, feature):
            order.append("prepare")

        passing = {
            "scenarios": [{"id": "US1-AS1", "verdict": "PASS", "observed": "ok", "record": 1}]
        }
        agent, _ = self._agent_writing(passing)
        with (
            patch.object(va, "prepare_fixtures", side_effect=prepare),
            patch.object(va, "fixtures_note", return_value=""),
            patch.object(
                va, "already_validated", side_effect=lambda *a: order.append("sha") or False
            ),
        ):
            self.assertIsNone(self._run(agent, config={**CONFIG, "fixtures_dir": "fx"})[0])
        self.assertEqual(order[:2], ["prepare", "sha"])


CHECK_FIXED = 'grep -q fixed "$VALIDATION_FIXTURES_DIR/fixtures.json" || { echo "QS-10 not in spec"; exit 1; }'


class TestFixturesFollowUps(_FixturesCase):
    def _hand_written(self, content, commit=True):
        self.fixtures.mkdir(parents=True)
        (self.fixtures / "fixtures.json").write_text(content)
        if commit:
            subprocess.run(["git", "add", "-A"], check=True)
            subprocess.run(["git", "commit", "-qm", "test: fixtures"], check=True)

    def _draft(self, contents, config):
        """A fake fixtures agent writing contents[N] on its Nth call."""
        contents = list(contents)
        calls = []

        async def agent(instructions, config, fixtures_dir):
            calls.append(instructions)
            fixtures_dir.mkdir(parents=True, exist_ok=True)
            (fixtures_dir / "fixtures.json").write_text(contents.pop(0))

        with patch.object(va, "run_fixtures_agent", side_effect=agent), patch.object(va, "log"):
            try:
                asyncio.run(va.prepare_fixtures(config, self.spec_dir, FEATURE))
                code = None
            except SystemExit as e:
                code = e.code
        return code, calls

    def test_committed_fixtures_are_checked_too(self):
        """055's committed fixtures named a quickstart section the spec had dropped."""
        self._hand_written("stale")
        head = self._head()
        code, calls = self._draft([], {**DRAFTING, "fixtures_check_command": CHECK_FIXED})
        self.assertEqual((code, calls, self._head()), (1, [], head))
        escalation = (self.spec_dir / va.ESCALATION_FILENAME).read_text()
        self.assertIn("QS-10 not in spec", escalation)
        self.assertIn("Fix them, commit, and re-run.", escalation)

    def test_committed_fixtures_that_pass_make_no_commit(self):
        self._hand_written("fixed")
        head = self._head()
        code, _ = self._draft([], {**DRAFTING, "fixtures_check_command": CHECK_FIXED})
        self.assertEqual((code, self._head()), (None, head))

    def test_a_failed_draft_gets_one_fix_from_the_agent(self):
        config = {**DRAFTING, "fixtures_check_command": CHECK_FIXED}
        code, calls = self._draft(["broken", "fixed"], config)
        self.assertIsNone(code)
        self.assertEqual(len(calls), 2)
        self.assertIn("QS-10 not in spec", calls[1])
        self.assertEqual(va._git("log", "-1", "--format=%s"), va.FIXTURES_COMMIT_SUBJECT)

    def test_a_draft_failing_twice_escalates_with_both_outputs_uncommitted(self):
        head = self._head()
        config = {**DRAFTING, "fixtures_check_command": CHECK_FIXED}
        code, calls = self._draft(["broken", "still broken"], config)
        self.assertEqual((code, len(calls), self._head()), (1, 2, head))
        escalation = (self.spec_dir / va.ESCALATION_FILENAME).read_text()
        self.assertEqual(escalation.count("QS-10 not in spec"), 2)
        self.assertIn("they are uncommitted", escalation)

    def test_uncommitted_hand_written_fixtures_never_go_to_the_agent(self):
        self._hand_written("broken", commit=False)
        code, calls = self._draft([], {**DRAFTING, "fixtures_check_command": CHECK_FIXED})
        self.assertEqual((code, calls), (1, []))

    def test_fixtures_agent_gets_its_own_notes_not_the_browser_agents(self):
        config = {
            **DRAFTING,
            "agent_notes": "BROWSER ONLY",
            "fixtures_agent_notes": "FEWEST EMAILS",
        }
        _, calls = self._draft(["{}"], config)
        self.assertIn("FEWEST EMAILS", calls[0])
        self.assertNotIn("BROWSER ONLY", calls[0])

    def test_commit_carries_a_configurable_trailer(self):
        self._draft(["{}"], DRAFTING)
        self.assertIn(va.DEFAULT_COMMIT_TRAILER, va._git("log", "-1", "--format=%B"))
        subprocess.run(["git", "rm", "-rqf", str(self.fixtures)], check=True)
        subprocess.run(["git", "commit", "-qm", "test: drop fixtures"], check=True)
        self._draft(["{}"], {**DRAFTING, "commit_trailer": ""})
        self.assertEqual(va._git("log", "-1", "--format=%B"), va.FIXTURES_COMMIT_SUBJECT)


class TestUncommittedPaths(_FixturesCase):
    def test_ignored_untracked_files_pass_and_tracked_changes_never_do(self):
        (self.root / "brief.md").write_text("notes")
        (self.root / "src").mkdir()
        (self.root / "src/new.ts").write_text("x")
        (self.root / "docs/ops.md").write_text("changed")
        self.assertEqual(sorted(va.uncommitted_paths(["*.md"])), ["docs/ops.md", "src/new.ts"])
        self.assertIn("brief.md", va.uncommitted_paths([]))


class TestBranchMismatch(_RunCase):
    def test_refused_before_anything_is_committed_or_pushed(self):
        with patch.object(va, "prepare_fixtures") as prepare:
            pr = {"number": 5, "url": "u", "body": "", "baseRefName": "main"}
            with (
                patch.object(va, "preflight", return_value={**CONFIG, "fixtures_dir": "fx"}),
                patch.object(va, "_git", return_value="077-other"),
                patch.object(va.github_pr, "push_branch") as push,
                patch.object(va.github_pr, "ensure_draft_pr", return_value=pr),
                patch.object(va, "log"),
                self.assertRaises(SystemExit),
            ):
                asyncio.run(va.run(FEATURE))
        prepare.assert_not_called()
        push.assert_not_called()


class TestSessionSaveGate(unittest.TestCase):
    """077: the app rotated its session on use, and every browser launch after the
    first started from the stale snapshot, so 21 scenarios came back BLOCKED."""

    def _call(self, hook, tool, **tool_input):
        result = asyncio.run(hook({"tool_name": tool, "tool_input": tool_input}, None, None))
        return "deny" if result else "allow"

    def test_close_waits_for_the_session_to_be_saved_to_the_launch_file(self):
        with tempfile.TemporaryDirectory() as d:
            hook = va._session_save_gate(Path(d))
            self.assertEqual(self._call(hook, va.CLOSE_BROWSER_TOOL), "deny")
            self.assertEqual(self._call(hook, va.SAVE_SESSION_TOOL, filename="other.json"), "deny")
            self.assertEqual(
                self._call(hook, va.SAVE_SESSION_TOOL, filename=va.STORAGE_STATE_FILENAME), "allow"
            )
            self.assertEqual(self._call(hook, va.CLOSE_BROWSER_TOOL), "allow")
            self.assertEqual(self._call(hook, va.CLOSE_BROWSER_TOOL), "deny")

    def test_a_save_followed_by_more_browsing_is_stale(self):
        """094: the agent saved, kept browsing, then closed; the app had rotated the
        refresh token since the save and the next launch's session was refused."""
        with tempfile.TemporaryDirectory() as d:
            hook = va._session_save_gate(Path(d))
            self._call(hook, va.SAVE_SESSION_TOOL, filename=va.STORAGE_STATE_FILENAME)
            self.assertEqual(self._call(hook, f"{va.BROWSER_TOOL_PREFIX}navigate"), "allow")
            self.assertEqual(self._call(hook, va.CLOSE_BROWSER_TOOL), "deny")
            self.assertEqual(self._call(hook, va.SWITCH_MEMBER_TOOL), "deny")
            self._call(hook, va.SAVE_SESSION_TOOL, filename=va.STORAGE_STATE_FILENAME)
            self.assertEqual(self._call(hook, va.CLOSE_BROWSER_TOOL), "allow")

    def test_browsing_after_the_session_is_replaced_still_lets_the_browser_close(self):
        """Clearing the save after a switch left close needing a save that was refused."""
        with tempfile.TemporaryDirectory() as d:
            for replace in (va.SIGN_IN_TOOL, va.SWITCH_MEMBER_TOOL):
                hook = va._session_save_gate(Path(d))
                self._call(hook, va.SAVE_SESSION_TOOL, filename=va.STORAGE_STATE_FILENAME)
                self.assertEqual(self._call(hook, replace), "allow")
                self._call(hook, f"{va.BROWSER_TOOL_PREFIX}snapshot")
                self.assertEqual(self._call(hook, va.CLOSE_BROWSER_TOOL), "allow")

    def test_the_agent_may_not_finish_with_unsaved_browsing(self):
        """100: the US3 session browsed, then ended without saving or closing; the
        next session launched from a rotated-out cookie and the run escalated."""
        with tempfile.TemporaryDirectory() as d:
            state = {}
            hook = va._session_save_gate(Path(d), state)
            stop = va._unsaved_session_stop_hook(state)

            def finish(active=False):
                return asyncio.run(stop({"stop_hook_active": active}, None, None))

            self.assertEqual(finish(), {})
            self._call(hook, f"{va.BROWSER_TOOL_PREFIX}navigate")
            self.assertEqual(finish()["decision"], "block")
            self.assertEqual(finish(active=True), {})
            self._call(hook, va.SAVE_SESSION_TOOL, filename=va.STORAGE_STATE_FILENAME)
            self.assertEqual(finish(), {})
            self._call(hook, va.SIGN_IN_TOOL)
            self._call(hook, f"{va.BROWSER_TOOL_PREFIX}snapshot")
            self.assertEqual(finish(), {})

    def test_a_session_that_still_ended_unsaved_is_restarted(self):
        """Running out of turns mid-scenario ends the session past the stop check."""
        for unsaved in (True, False):
            restart = AsyncMock()

            async def agent(*_args, session_state, unsaved=unsaved, **_):
                session_state["unsaved"] = unsaved
                raise va.ResultError("Reached maximum number of turns (5)")

            with (
                patch.object(va, "run_validation_agent", side_effect=agent),
                patch.object(va, "log"),
            ):
                asyncio.run(
                    va._run_until_out_of_turns("i", "t", {"max_turns": 5}, {}, Path("/r"), restart)
                )
            self.assertEqual(restart.await_count, int(unsaved))

    def test_after_signing_in_again_the_browser_closes_without_saving(self):
        with tempfile.TemporaryDirectory() as d:
            hook = va._session_save_gate(Path(d))
            self.assertEqual(self._call(hook, va.SIGN_IN_TOOL), "allow")
            self.assertEqual(
                self._call(hook, va.SAVE_SESSION_TOOL, filename=va.STORAGE_STATE_FILENAME), "deny"
            )
            self.assertEqual(self._call(hook, va.CLOSE_BROWSER_TOOL), "allow")

    def test_storage_tools_are_enabled(self):
        server = va.mcp_server({}, "https://p.example", Path("/s.json"), Path("/run"))
        self.assertIn("--caps=devtools,storage", server["args"])


class TestDisposableAccount(_RunCase):
    """077: sign-out scenarios were BLOCKED by "never log out" although auth_command
    made a fresh throwaway account for every run."""

    def test_rules_and_tools_follow_the_setting(self):
        def instructions(disposable):
            return va.agent_instructions(
                [], "spec", "qs", "", "https://p", Path("/run"), disposable_account=disposable
            )

        self.assertIn("Never log out", instructions(False))
        self.assertNotIn("sign_in_again", instructions(False))
        self.assertIn("you may sign out", instructions(True))
        self.assertIn("sign_in_again", instructions(True))

        servers = []

        async def agent(instructions, task, config, mcp, run_dir, **_):
            servers.append(sorted(mcp))
            entries = [{"id": "US1-AS1", "verdict": "PASS", "observed": "ok"}]
            (run_dir / "US1-AS1.webm").write_bytes(b"x")
            (run_dir / "report.json").write_text(json.dumps({"scenarios": entries}))

        self._run(agent, config={**CONFIG, "disposable_account": True})
        self.assertEqual(servers, [["playwright", "session"]])

    def test_signing_in_again_reruns_auth_command(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / va.STORAGE_STATE_FILENAME
            ok = {"auth_command": 'echo "{}" > "$VALIDATION_STORAGE_STATE"'}
            with patch.object(va, "log"):
                self.assertIsNone(va._sign_in(ok, dict(os.environ), "https://p", state))
                self.assertTrue(state.exists())
                problem = va._sign_in(
                    {"auth_command": "exit 2"}, dict(os.environ), "https://p", state
                )
            self.assertIn("exited 2", problem)

    def test_must_be_a_boolean(self):
        self.assertIsNotNone(
            va._config_problem({**CONFIG, "disposable_account": "yes"}, self.spec_dir)
        )


SPEC_TWO_STORIES = (
    SPEC
    + """
### User Story 2 - Share (Priority: P2)

**Acceptance Scenarios**:

1. **Given** a saved search, **When** I share it, **Then** a link is copied

## Success Criteria

- **SC-001**: A saved search is one click away
"""
)


def _ids(task):
    return [word.rstrip(",") for word in task.split() if word[:2] in ("US", "SC")]


class TestScenarioGroups(_RunCase):
    """078: one session for 49 scenarios ran at 163k context per call."""

    def setUp(self):
        super().setUp()
        (self.spec_dir / "spec.md").write_text(SPEC_TWO_STORIES)

    def _agent(self, verdicts=None):
        """Writes only its own group's entries, as if it overwrote report.json."""
        calls = []

        async def agent(instructions, task, config, mcp, run_dir, **_):
            calls.append((task, instructions))
            entries = []
            for sid in _ids(task):
                verdict = (verdicts or {}).get(sid, "PASS")
                entry = {"id": sid, "verdict": verdict, "observed": "ok"}
                if verdict == "MANUAL":
                    entry = {"id": sid, "verdict": "BLOCKED", "reason": "device", "manual": True}
                    entry["check"] = {"steps": ["On an iPhone, open the app"], "expected": "ok"}
                if sid == "SC-001":
                    entry["covered_by"] = ["US1-AS1"]
                else:
                    (run_dir / f"{sid}.webm").write_bytes(b"x")
                entries.append(entry)
            (run_dir / "report.json").write_text(json.dumps({"scenarios": entries}))

        return agent, calls

    def test_each_story_and_the_criteria_get_a_fresh_agent(self):
        agent, calls = self._agent()
        self.assertIsNone(self._run(agent)[0])
        self.assertEqual([_ids(t) for t, _ in calls], [["US1-AS1"], ["US2-AS1"], ["SC-001"]])
        self.assertNotIn("US2-AS1:", calls[0][1])
        self.assertIn("covered_by", calls[2][1])
        self.assertNotIn("covered_by", calls[0][1])
        report = json.loads((self.spec_dir / "validation" / SHA[:12] / "report.json").read_text())
        self.assertEqual(
            sorted(e["id"] for e in report["scenarios"]), ["SC-001", "US1-AS1", "US2-AS1"]
        )

    def test_a_fix_commit_revalidates_only_what_did_not_pass(self):
        agent, _ = self._agent({"US2-AS1": "FAIL"})
        self.assertEqual(self._run(agent)[0], 1)
        fixed = "d" * 40

        def git(*args):
            if args == ("rev-parse", "HEAD"):
                return fixed
            if args[0] == "rev-list":
                return SHA
            return "" if args[0] == "diff" else FEATURE

        agent, calls = self._agent()
        self.assertIsNone(self._run(agent, git=git)[0])
        self.assertEqual([_ids(t) for t, _ in calls], [["US2-AS1"], ["SC-001"]])
        report = json.loads((self.spec_dir / "validation" / fixed[:12] / "report.json").read_text())
        carried = next(e for e in report["scenarios"] if e["id"] == "US1-AS1")
        self.assertEqual(carried["carried_from"], SHA[:12])

        agent, calls = self._agent()
        self.spec_dir.joinpath(va.STAGE + "-auto-complete").unlink()
        shutil.rmtree(self.spec_dir / "validation" / fixed[:12])
        self.assertIsNone(self._run(agent, git=git, full=True)[0])
        self.assertEqual(len(calls), 3)

    def test_manual_checks_alone_complete_the_stage_and_are_carried_forward(self):
        agent, _ = self._agent({"US2-AS1": "MANUAL", "US1-AS1": "FAIL"})
        self.assertEqual(self._run(agent)[0], 1)
        fixed = "d" * 40

        def git(*args):
            if args == ("rev-parse", "HEAD"):
                return fixed
            if args[0] == "rev-list":
                return SHA
            return "" if args[0] == "diff" else FEATURE

        agent, calls = self._agent()
        self.assertIsNone(self._run(agent, git=git)[0])
        self.assertEqual([_ids(t) for t, _ in calls], [["US1-AS1"], ["SC-001"]])
        report = json.loads((self.spec_dir / "validation" / fixed[:12] / "report.json").read_text())
        manual = next(e for e in report["scenarios"] if e["id"] == "US2-AS1")
        self.assertEqual((manual["manual"], manual["carried_from"]), (True, SHA[:12]))


class TestMemberSwitching(unittest.TestCase):
    """081: switching members meant retyping a 2 KB refresh token (40-58 s each),
    and the Owner's session was lost on the way back."""

    def test_switching_swaps_session_files_and_back(self):
        with tempfile.TemporaryDirectory() as d:
            run_dir = Path(d)
            members = run_dir / va.MEMBERS_DIRNAME
            members.mkdir()
            (members / f"early{va.MEMBER_STATE_SUFFIX}").write_text("early-session")
            state = run_dir / va.STORAGE_STATE_FILENAME
            state.write_text("owner-session")
            self.assertEqual(va.members(run_dir), ["early"])
            self.assertIsNotNone(va.session_server({}, {}, "https://p", run_dir))
            va.switch_session(run_dir, va.PRIMARY_MEMBER, "early")
            self.assertEqual(state.read_text(), "early-session")
            state.write_text("early-renewed")
            va.switch_session(run_dir, "early", va.PRIMARY_MEMBER)
            self.assertEqual(state.read_text(), "owner-session")
            self.assertEqual(
                (members / f"early{va.MEMBER_STATE_SUFFIX}").read_text(), "early-renewed"
            )

    def test_no_session_tools_without_members_or_a_disposable_account(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(va.session_server({}, {}, "https://p", Path(d)))

    def test_a_switch_waits_for_the_session_to_be_saved(self):
        with tempfile.TemporaryDirectory() as d:
            hook = va._session_save_gate(Path(d))
            call = TestSessionSaveGate._call
            self.assertEqual(call(self, hook, va.SWITCH_MEMBER_TOOL), "deny")
            call(self, hook, va.SAVE_SESSION_TOOL, filename=va.STORAGE_STATE_FILENAME)
            self.assertEqual(call(self, hook, va.SWITCH_MEMBER_TOOL), "allow")
            self.assertEqual(
                call(self, hook, va.SAVE_SESSION_TOOL, filename=va.STORAGE_STATE_FILENAME), "deny"
            )
            self.assertEqual(call(self, hook, va.CLOSE_BROWSER_TOOL), "allow")

    def test_member_sessions_are_hidden_from_the_agent(self):
        hook = va._run_dir_scope_hook(Path("/run"), Path("/run/members"))
        result = asyncio.run(hook({"tool_input": {"file_path": "/run/members/a.json"}}, 1, None))
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")


class TestActionCommands(_RunCase):
    """078 US3: 10 scenarios needed an email to arrive after the family acted."""

    def test_the_browser_agent_gets_the_actions(self):
        config = {
            **CONFIG,
            "action_commands": {"deliver": {"command": "echo", "description": "Send"}},
        }
        servers = []

        async def agent(instructions, task, config, mcp, run_dir, **_):
            servers.append((sorted(mcp), instructions))
            (run_dir / "US1-AS1.webm").write_bytes(b"x")
            entries = [{"id": "US1-AS1", "verdict": "PASS", "observed": "ok"}]
            (run_dir / "report.json").write_text(json.dumps({"scenarios": entries}))

        self.assertIsNone(self._run(agent, config=config)[0])
        self.assertEqual(servers[0][0], ["actions", "playwright"])
        self.assertIn("- deliver: Send", servers[0][1])
        bad = {**CONFIG, "action_commands": {"deliver": {"command": "echo"}}}
        self.assertIn("action_commands", va._config_problem(bad, self.spec_dir))

    def test_action_transcripts_are_not_probe_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            transcript, _ = va.run_probe("echo", ["x"], dict(os.environ), Path(d), "action")
        self.assertEqual(transcript.name, "action-1.txt")


FAILING = {"scenarios": [{"id": "US1-AS1", "verdict": "FAIL", "observed": "gone", "record": 1}]}
PASSING = {"scenarios": [{"id": "US1-AS1", "verdict": "PASS", "observed": "ok", "record": 1}]}


class TestFixLoop(_RunCase):
    def _fixing(self, commits):
        heads = iter([SHA, "e" * 40])
        head = {"sha": next(heads)}
        self.fix_prompts = []

        async def fake_run_agent(_log, stage, name, make_agent, prompt):
            self.fix_prompts.append(make_agent(None).prompt)
            run_dir = self.spec_dir / "validation" / head["sha"][:12]
            (run_dir / va.FIX_DIAGNOSIS_FILENAME).write_text("Root cause: the list query drops it.")
            if commits:
                head["sha"] = next(heads)

        def git(*args):
            if args == ("rev-parse", "HEAD"):
                return head["sha"]
            return "" if args[0] in ("rev-list", "diff") else FEATURE

        return git, patch.object(va.local_agent_loop, "run_agent", side_effect=fake_run_agent)

    def test_a_fix_commit_is_validated_again(self):
        git, fix = self._fixing(commits=True)
        agent, calls = self._agent_writing(FAILING, PASSING)
        with fix, patch.object(va.ollama, "agent_constitution", return_value="c"):
            exited, _, _, comment = self._run(
                agent, config={**CONFIG, "fix_rounds": 1}, git=git, draft=True
            )
        self.assertIsNone(exited)
        self.assertEqual(len(calls), 2)
        self.assertIn("Write your diagnosis", self.fix_prompts[0])
        self.assertIn("Root cause", comment.call_args_list[1][0][1])

    def test_no_commit_or_a_ready_pr_escalates(self):
        for commits, draft in ((False, True), (True, False)):
            with self.subTest(commits=commits, draft=draft):
                shutil.rmtree(self.spec_dir / "validation", ignore_errors=True)
                git, fix = self._fixing(commits)
                agent, _ = self._agent_writing(FAILING, PASSING)
                with (
                    fix as run_agent,
                    patch.object(va.ollama, "agent_constitution", return_value=""),
                ):
                    exited, *_ = self._run(
                        agent, config={**CONFIG, "fix_rounds": 1}, git=git, draft=draft
                    )
                self.assertEqual(exited, 1)
                self.assertEqual(run_agent.call_count, int(draft))

    def test_off_unless_configured(self):
        git, fix = self._fixing(commits=True)
        with fix as run_agent:
            exited, *_ = self._run(self._agent_writing(FAILING)[0], git=git, draft=True)
        self.assertEqual(exited, 1)
        run_agent.assert_not_called()
