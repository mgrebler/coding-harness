"""Unit tests for agent_common/usage.py and the code that feeds it: a feature's
Claude usage is read from Claude Code transcripts (its branch, plus the
pre-branch /ch-specify run), hosted calls are logged by the transports, every
row gets the pipeline stage current at its time, and the report is kept on
the PR as one comment updated in place."""

import contextlib
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / ".claude/agents"))
import ch_6_validate_auto as va
import usage_report

from agent_common import github_pr, ollama, openai_compatible, pipeline_status, usage

ROOT = Path("/workspace")
FEATURE = "012-foo"


def _assistant(msg_id, ts, branch=FEATURE, session="s1", entrypoint="cli", cwd="/workspace", **u):
    return {
        "type": "assistant",
        "timestamp": ts,
        "sessionId": session,
        "gitBranch": branch,
        "entrypoint": entrypoint,
        "cwd": cwd,
        "message": {
            "id": msg_id,
            "model": u.pop("model", "claude-opus-5-5"),
            "usage": {
                "input_tokens": u.get("input", 10),
                "cache_creation_input_tokens": u.get("cache_write", 0),
                "cache_read_input_tokens": u.get("cache_read", 0),
                "output_tokens": u.get("output", 5),
            },
        },
    }


def _specify_command(ts, session="s1", branch="main"):
    return {
        "type": "user",
        "timestamp": ts,
        "sessionId": session,
        "gitBranch": branch,
        "cwd": "/workspace",
        "message": {
            "role": "user",
            "content": "<command-message>ch-specify-from-issue</command-message>\n"
            "<command-name>/ch-specify-from-issue</command-name>\n<command-args>136</command-args>",
        },
    }


class _Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.projects = self.tmp / "projects"
        self.project_dir = self.projects / "-workspace"
        self.project_dir.mkdir(parents=True)
        self.spec_dir = self.tmp / "specs" / FEATURE
        self.spec_dir.mkdir(parents=True)

    def write_transcript(self, name, entries, project_dir=None):
        path = (project_dir or self.project_dir) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(e) + "\n" for e in entries) + "not json\n")
        return path

    def messages(self):
        return {m["id"]: m for m in usage.claude_messages(ROOT, FEATURE, self.projects)}

    def write_steps(self, *steps):
        lines = [json.dumps({"ts": ts, "stage": stage, "step": step}) for ts, stage, step in steps]
        (self.spec_dir / pipeline_status.LOG_NAME).write_text("\n".join(lines) + "\n")

    def write_subagent(self, session, agent_id, agent_type, entries):
        path = self.write_transcript(f"{session}/subagents/agent-{agent_id}.jsonl", entries)
        path.with_suffix(".meta.json").write_text(json.dumps({"agentType": agent_type}))


class TestClaudeMessages(_Case):
    def test_only_the_features_branch_counts(self):
        self.write_transcript(
            "s1.jsonl",
            [
                _assistant("m1", "2026-11-20T10:00:00Z"),
                _assistant("m2", "2026-11-20T10:01:00Z", branch="main"),
                _assistant("m3", "2026-11-20T10:02:00Z", branch="013-bar"),
            ],
        )
        self.assertEqual(set(self.messages()), {"m1"})

    def test_session_includes_its_specify_run_before_the_branch_existed(self):
        self.write_transcript(
            "s1.jsonl",
            [
                _assistant("before", "2026-11-20T09:00:00Z", branch="main"),
                _specify_command("2026-11-20T10:00:00Z"),
                _assistant("specify", "2026-11-20T10:00:05Z", branch="main"),
                _assistant("branch", "2026-11-20T10:00:20Z"),
                _assistant("after", "2026-11-20T11:00:00Z", branch="main"),
            ],
        )
        self.assertEqual(set(self.messages()), {"specify", "branch"})

    def test_specify_via_the_skill_tool_also_starts_the_feature(self):
        skill_call = _assistant("call", "2026-11-20T10:00:00Z", branch="main")
        skill_call["message"]["content"] = [
            {"type": "tool_use", "name": "Skill", "input": {"skill": "ch-specify"}}
        ]
        self.write_transcript("s1.jsonl", [skill_call, _assistant("b", "2026-11-20T10:01:00Z")])
        self.assertEqual(set(self.messages()), {"call", "b"})

    def test_pre_branch_work_without_specify_is_not_counted(self):
        self.write_transcript(
            "s1.jsonl",
            [
                _assistant("main", "2026-11-20T09:00:00Z", branch="main"),
                _assistant("b", "2026-11-20T10:00:00Z"),
            ],
        )
        self.assertEqual(set(self.messages()), {"b"})

    def test_a_response_split_over_lines_counts_once_with_its_final_output(self):
        self.write_transcript(
            "s1.jsonl",
            [
                _assistant("m1", "2026-11-20T10:00:00Z", output=1),
                _assistant("m1", "2026-11-20T10:00:01Z", output=40),
            ],
        )
        self.assertEqual(self.messages()["m1"]["output"], 40)

    def test_harness_sessions_and_their_subagents_are_labelled_harness(self):
        self.write_transcript(
            "s2/subagents/agent-a.jsonl",
            [_assistant("sub", "2026-11-20T10:00:00Z", session="s2", entrypoint="sdk-py")],
        )
        self.write_transcript("s1.jsonl", [_assistant("me", "2026-11-20T10:00:00Z")])
        found = self.messages()
        self.assertEqual(found["sub"]["source"], usage.HARNESS)
        self.assertEqual(found["me"]["source"], usage.INTERACTIVE)

    def test_subdirectory_sessions_count_but_other_projects_dont(self):
        self.write_transcript(
            "s1.jsonl",
            [_assistant("sub", "2026-11-20T10:00:00Z", cwd="/workspace/packages/db")],
            project_dir=self.projects / "-workspace-packages-db",
        )
        self.write_transcript(
            "s2.jsonl",
            [_assistant("other", "2026-11-20T10:00:00Z", cwd="/workspace-other")],
            project_dir=self.projects / "-workspace-other",
        )
        self.assertEqual(set(self.messages()), {"sub"})

    def test_windows_paths_match_however_the_drive_and_separators_were_recorded(self):
        """A Windows checkout: git gives C:/x, Claude Code names the directory
        c--x, and transcript cwds mix c:\\x, C:\\x and Git Bash's /c/x."""
        root = Path("C:/Users/me/proj")
        project_dir = self.projects / "c--Users-me-proj"
        cwds = {
            "lower": "c:\\Users\\me\\proj",
            "upper": "C:\\Users\\me\\proj",
            "msys": "/c/Users/me/proj",
            "subdir": "c:\\Users\\me\\proj\\specs\\012-foo",
            "other": "c:\\Users\\me\\proj-other",
        }
        self.write_transcript(
            "s1.jsonl",
            [_assistant(k, "2026-11-20T10:00:00Z", cwd=v) for k, v in cwds.items()],
            project_dir=project_dir,
        )
        found = usage.claude_messages(root, FEATURE, self.projects)
        self.assertEqual({m["id"] for m in found}, {"lower", "upper", "msys", "subdir"})

    def test_posix_paths_stay_case_sensitive(self):
        self.write_transcript(
            "s1.jsonl", [_assistant("m", "2026-11-20T10:00:00Z", cwd="/Workspace")]
        )
        self.assertEqual(self.messages(), {})

    def test_a_posix_root_under_a_one_letter_directory_is_not_a_drive(self):
        """/w/proj is a directory, not Git Bash's drive w:; reading it as one
        looked for c--proj-style project directories and found nothing."""
        root = Path("/w/proj")
        self.write_transcript(
            "s1.jsonl",
            [
                _assistant("m", "2026-11-20T10:00:00Z", cwd="/w/proj"),
                _assistant("other", "2026-11-20T10:00:00Z", cwd="/w/Proj"),
            ],
            project_dir=self.projects / "-w-proj",
        )
        found = usage.claude_messages(root, FEATURE, self.projects)
        self.assertEqual({m["id"] for m in found}, {"m"})

    def test_subagents_and_their_driving_session_carry_the_subagent_type(self):
        self.write_transcript(
            "s2.jsonl",
            [_assistant("drive", "2026-11-20T10:00:00Z", session="s2", entrypoint="sdk-py")],
        )
        self.write_subagent(
            "s2",
            "a",
            "plan-critic-reconcile",
            [_assistant("sub", "2026-11-20T10:00:05Z", session="s2", entrypoint="sdk-py")],
        )
        found = self.messages()
        self.assertEqual(found["sub"]["agent"], "plan-critic-reconcile")
        self.assertEqual(found["drive"]["agent"], "plan-critic-reconcile")

    def test_synthetic_error_messages_are_skipped(self):
        self.write_transcript(
            "s1.jsonl", [_assistant("err", "2026-11-20T10:00:00Z", model="<synthetic>")]
        )
        self.assertEqual(self.messages(), {})


class TestTimeline(_Case):
    def test_stage_and_step_are_the_latest_at_or_before_the_time(self):
        self.write_steps(
            ("2026-11-20T10:00:00Z", "plan", "generating plan"),
            ("2026-11-20T11:00:00Z", "plan", "plan critic"),
            ("2026-11-20T12:00:00Z", "tasks", "starting"),
        )
        timeline = usage.Timeline(self.spec_dir)

        def at(ts):
            return timeline.at(datetime.fromisoformat(ts))

        self.assertEqual(at("2026-11-20T09:59:59Z"), (usage.SPECIFY, ""))
        self.assertEqual(at("2026-11-20T10:00:00Z"), ("plan", "generating plan"))
        self.assertEqual(at("2026-11-20T11:30:00.250Z"), ("plan", "plan critic"))
        self.assertEqual(at("2026-11-21T08:00:00Z"), ("tasks", "starting"))

    def test_steps_logged_in_the_same_second_keep_their_log_order(self):
        # The log has whole-second timestamps, so a stage handover and bind()'s
        # "starting" often share a second with the step that follows them.
        self.write_steps(
            ("2026-11-20T10:00:00Z", "test", "test critic"),
            ("2026-11-20T10:00:05Z", "implement", "starting"),
            ("2026-11-20T10:00:05Z", "implement", "implementing"),
            ("2026-11-20T11:00:00Z", "implement", "implement critic"),
            ("2026-11-20T11:00:00Z", "docs", "starting"),
        )
        timeline = usage.Timeline(self.spec_dir)

        self.assertEqual(
            timeline.at(datetime.fromisoformat("2026-11-20T10:30:00Z")),
            ("implement", "implementing"),
        )
        self.assertEqual(
            timeline.at(datetime.fromisoformat("2026-11-20T11:30:00Z")), ("docs", "starting")
        )


class TestCollect(_Case):
    def collect(self):
        return usage.collect(self.spec_dir, ROOT, FEATURE, self.projects)

    def test_rows_carry_stage_step_and_agent_and_hosted_calls_are_included(self):
        self.write_steps(("2026-11-20T10:00:00Z", "plan", "plan critic"))
        self.write_transcript(
            "s1.jsonl",
            [_assistant("spec", "2026-11-20T09:00:00Z"), _assistant("p", "2026-11-20T10:30:00Z")],
        )
        (self.spec_dir / usage.LEDGER_NAME).write_text(
            json.dumps(
                {
                    "ts": "2026-11-20T10:40:00Z",
                    "role": "plan:glm",
                    "model": "z-ai/glm-5.3-flash",
                    "input": 900,
                    "output": 80,
                }
            )
            + "\n"
        )
        rows = sorted(self.collect(), key=lambda r: (r["stage"], r["agent"]))
        self.assertEqual(
            [(r["stage"], r["step"], r["agent"], r["model"], r["input"]) for r in rows],
            [
                ("plan", "plan critic", "interactive", "claude-opus-5-5", 10),
                ("plan", "plan critic", "plan:glm (hosted)", "z-ai/glm-5.3-flash", 900),
                ("specify", "", "interactive", "claude-opus-5-5", 10),
            ],
        )

    def test_a_harness_session_stays_in_the_step_it_started_in(self):
        self.write_steps(
            ("2026-11-20T10:00:00Z", "plan", "plan critic"),
            ("2026-11-20T10:10:00Z", "plan", "architecture review"),
        )
        self.write_subagent(
            "s2",
            "a",
            "plan-critic-reconcile",
            [
                _assistant("m1", "2026-11-20T10:05:00Z", session="s2", entrypoint="sdk-py"),
                _assistant("m2", "2026-11-20T10:10:30Z", session="s2", entrypoint="sdk-py"),
            ],
        )
        self.assertEqual(
            {(r["step"], r["agent"]) for r in self.collect()},
            {("plan critic", "plan-critic-reconcile")},
        )

    def test_without_a_step_log_stages_come_from_the_harness_agents(self):
        self.write_subagent(
            "s2",
            "a",
            "plan-agent",
            [_assistant("plan", "2026-11-20T10:00:00Z", session="s2", entrypoint="sdk-py")],
        )
        self.write_subagent(
            "s3",
            "a",
            "general-purpose",
            [_assistant("odd", "2026-11-20T10:30:00Z", session="s3", entrypoint="sdk-py")],
        )
        self.write_transcript(
            "s4.jsonl",
            [_assistant("validate", "2026-11-20T12:00:00Z", session="s4", entrypoint="sdk-py")],
        )
        self.write_transcript(
            "s1.jsonl",
            [
                _assistant("spec", "2026-11-20T09:00:00Z"),
                _assistant("plan review", "2026-11-20T10:10:00Z"),
                _assistant("pr review", "2026-11-20T13:00:00Z"),
            ],
        )
        self.assertEqual(
            {(r["agent"], r["stage"], r["step"]) for r in self.collect()},
            {
                ("plan-agent", "plan", ""),
                ("general-purpose", usage.UNKNOWN, ""),
                ("harness", "validate", ""),
                ("interactive", usage.SPECIFY, ""),
                ("interactive", "plan", ""),
                ("interactive", usage.AFTER_PIPELINE, ""),
            },
        )

    def test_harness_work_before_the_step_log_began_is_not_specify(self):
        self.write_steps(("2026-11-20T12:00:00Z", "plan", "starting"))
        self.write_subagent(
            "s2",
            "a",
            "impl-agent",
            [_assistant("earlier run", "2026-11-20T10:00:00Z", session="s2", entrypoint="sdk-py")],
        )
        self.write_transcript(
            "s1.jsonl",
            [
                _assistant("spec", "2026-11-20T09:00:00Z"),
                _assistant("review", "2026-11-20T11:00:00Z"),
            ],
        )
        self.assertEqual(
            sorted((r["agent"], r["stage"]) for r in self.collect()),
            [
                ("impl-agent", "implement"),
                ("interactive", "implement"),
                ("interactive", usage.SPECIFY),
            ],
        )

    def test_work_after_the_pipeline_finished_is_its_own_stage(self):
        self.write_steps(("2026-11-20T10:00:00Z", "docs", "docs critic"))
        self.write_subagent(
            "s2",
            "a",
            "docs-critic",
            [_assistant("critic", "2026-11-20T10:05:00Z", session="s2", entrypoint="sdk-py")],
        )
        self.write_transcript(
            "s1.jsonl",
            [
                _assistant("during", "2026-11-20T10:02:00Z"),
                _assistant("after", "2026-11-20T12:00:00Z"),
            ],
        )
        self.assertEqual(
            sorted((r["agent"], r["stage"]) for r in self.collect()),
            [
                ("docs-critic", "docs"),
                ("interactive", "after pipeline"),
                ("interactive", "docs"),
            ],
        )

    def test_work_on_an_escalation_stays_with_its_stage(self):
        self.write_steps(
            ("2026-11-20T10:00:00Z", "tasks", "tasks critic"),
            ("2026-11-20T10:30:00Z", "tasks", "escalated"),
        )
        self.write_transcript("s1.jsonl", [_assistant("fix", "2026-11-20T12:00:00Z")])
        [row] = self.collect()
        self.assertEqual((row["stage"], row["step"]), ("tasks", "escalated"))

    def test_work_after_a_validate_escalation_is_after_the_pipeline(self):
        # ch-6 finishes by escalating its report for review, so what follows on
        # the branch (PR review, live checks, the next spec) isn't validation.
        self.write_steps(
            ("2026-11-20T10:00:00Z", "validate", "validating"),
            ("2026-11-20T10:30:00Z", "validate", "escalated"),
        )
        self.write_subagent(
            "s2",
            "a",
            None,
            [_assistant("browser", "2026-11-20T10:10:00Z", session="s2", entrypoint="sdk-py")],
        )
        self.write_transcript("s1.jsonl", [_assistant("later", "2026-11-20T12:00:00Z")])
        self.assertEqual(
            sorted(r["stage"] for r in self.collect() if r["agent"] == "interactive"),
            [usage.AFTER_PIPELINE],
        )

    def test_messages_survive_transcript_cleanup(self):
        transcript = self.write_transcript("s1.jsonl", [_assistant("m1", "2026-11-20T10:00:00Z")])
        self.assertEqual(len(self.collect()), 1)
        transcript.unlink()
        self.write_transcript("s2.jsonl", [_assistant("m2", "2026-11-21T10:00:00Z")])
        self.assertEqual(len(self.collect()), 2)


class TestRecord(_Case):
    def tearDown(self):
        usage.bind(None, "")

    def ledger(self):
        path = self.spec_dir / usage.LEDGER_NAME
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_unbound_or_countless_calls_write_nothing(self):
        usage.record({"model": "m"}, 10, 5)
        usage.bind(self.spec_dir, "tasks")
        usage.record({"model": "m"}, None, None)
        self.assertEqual(self.ledger(), [])

    def test_openai_compatible_stream_records_reported_usage(self):
        usage.bind(self.spec_dir, "plan:glm")
        resp = MagicMock()
        resp.__enter__.return_value = iter(
            line.encode()
            for line in [
                'data: {"choices": [{"delta": {"content": "{}"}}]}',
                'data: {"choices": [], "usage": {"prompt_tokens": 1200, "completion_tokens": 300}}',
                "data: [DONE]",
            ]
        )
        config = {"provider": "openai-compatible", "model": "z-ai/glm-5.3-flash"}
        with patch.object(openai_compatible.urllib.request, "urlopen", return_value=resp):
            openai_compatible._stream_chat_response(MagicMock(), config=config)
        [entry] = self.ledger()
        self.assertEqual(
            (entry["role"], entry["model"], entry["input"], entry["output"]),
            ("plan:glm", "z-ai/glm-5.3-flash", 1200, 300),
        )

    def test_openai_compatible_requests_ask_for_usage(self):
        config = {"model": "m", "base_url": "https://x/v1", "api_key_env": "K"}
        with patch.object(openai_compatible, "api_key", return_value="k"):
            body = json.loads(openai_compatible._build_request("hi", config).data)
        self.assertEqual(body["stream_options"], {"include_usage": True})

    def test_ollama_stream_records_its_final_counts(self):
        usage.bind(self.spec_dir, "tasks")
        resp = MagicMock()
        resp.__enter__.return_value = iter(
            json.dumps(chunk).encode()
            for chunk in [
                {"message": {"content": "{}"}},
                {"done": True, "prompt_eval_count": 700, "eval_count": 90},
            ]
        )
        with patch.object(ollama.urllib.request, "urlopen", return_value=resp):
            ollama._stream_chat_response(MagicMock(), config={"model": "qwen3:30b"})
        [entry] = self.ledger()
        self.assertEqual((entry["provider"], entry["input"], entry["output"]), ("ollama", 700, 90))


class TestRenderMarkdown(unittest.TestCase):
    def test_tables_by_stage_by_step_and_agent_and_by_model(self):
        def row(ts, stage, step, agent, model, **tokens):
            return {
                **dict.fromkeys(usage.TOKEN_FIELDS, 0),
                "ts": datetime.fromisoformat(ts),
                "stage": stage,
                "step": step,
                "agent": agent,
                "model": model,
                **tokens,
            }

        rows = [
            row(
                "2026-11-20T11:00:00Z", "plan", "plan critic", "plan:glm (hosted)", "glm", input=900
            ),
            row(
                "2026-11-20T10:00:00Z", "plan", "generating plan", "plan-agent", "opus", input=1500
            ),
            row("2026-11-20T09:00:00Z", "specify", "", "interactive", "opus", output=7),
            row("2026-11-20T10:30:00Z", "plan", "generating plan", "plan-agent", "opus", input=500),
        ]
        markdown = usage.render_markdown(FEATURE, rows)
        self.assertTrue(markdown.startswith(usage.COMMENT_MARKER))
        self.assertIn("| plan | opus | 2 | 2.0k | 0 | 0 | 0 |", markdown)
        self.assertIn("| specify | — | interactive | opus | 1 | 0 | 0 | 0 | 7 |", markdown)
        steps = [
            "| plan | generating plan | plan-agent | opus | 2 | 2.0k | 0 | 0 | 0 |",
            "| plan | plan critic | plan:glm (hosted) | glm | 1 | 900 | 0 | 0 | 0 |",
        ]
        self.assertLess(markdown.index(steps[0]), markdown.index(steps[1]))
        self.assertLess(markdown.index("| specify |"), markdown.index("| plan |"))
        self.assertIn("| opus | 3 | 2.0k | 0 | 0 | 7 |", markdown)

    def test_no_rows(self):
        self.assertIn("No usage recorded", usage.render_markdown(FEATURE, []))


class TestRenderHtml(unittest.TestCase):
    @staticmethod
    def row(stage, agent, model="opus", **tokens):
        return {
            **dict.fromkeys(usage.TOKEN_FIELDS, 0),
            "ts": datetime.fromisoformat("2026-11-20T10:00:00Z"),
            "stage": stage,
            "step": "",
            "agent": agent,
            "model": model,
            **tokens,
        }

    @staticmethod
    def embedded(page):
        start = page.index('id="usage-data">') + len('id="usage-data">')
        return json.loads(page[start : page.index("</script>", start)])

    def test_rows_are_summed_per_group_with_their_source(self):
        page = usage.render_html(
            "proj",
            {
                "001-a": [
                    self.row("plan", "plan-agent", output=3),
                    self.row("plan", "plan-agent", output=4),
                    self.row("plan", "plan:glm (hosted)", "glm", input=9),
                ],
                "002-b": [self.row("specify", "interactive: Explore", cache_read=100)],
            },
            {"001-a"},
        )
        data = self.embedded(page)
        rows = [dict(zip(data["columns"], r, strict=True)) for r in data["rows"]]

        self.assertEqual(
            {(r["feature"], r["agent"], r["source"], r["calls"], r["output"]) for r in rows},
            {
                ("001-a", "plan-agent", "harness", 2, 7),
                ("001-a", "plan:glm (hosted)", "hosted", 1, 0),
                ("002-b", "interactive: Explore", "interactive", 1, 0),
            },
        )
        self.assertEqual(data["features_with_steps"], ["proj/001-a"])
        self.assertTrue(page.startswith("<!doctype html>"))

    def test_data_cannot_close_its_script_element(self):
        page = usage.render_html("proj", {"001-a": [self.row("plan", "</script><b>")]}, set())
        self.assertNotIn("</script><b>", page)
        self.assertEqual(self.embedded(page)["rows"][0][4], "</script><b>")


class TestHtmlCli(_Case):
    def test_writes_a_page_covering_every_feature_under_specs(self):
        (self.tmp / "specs" / "013-bar").mkdir()
        self.write_steps(("2026-11-20T10:00:00Z", "plan", "starting"))
        self.write_transcript("s1.jsonl", [_assistant("p", "2026-11-20T10:30:00Z")])
        out = self.tmp / "usage.html"
        with (
            contextlib.chdir(self.tmp),
            patch.object(usage, "project_root", return_value=ROOT),
            patch.object(usage, "transcripts_dir", return_value=self.projects),
        ):
            usage_report.write_html(out, usage_report.all_features())

        data = TestRenderHtml.embedded(out.read_text(encoding="utf-8"))
        self.assertEqual({(r[1], r[2]) for r in data["rows"]}, {(FEATURE, "plan")})
        self.assertEqual(data["features_with_steps"], [f"workspace/{FEATURE}"])


class TestUpsertComment(unittest.TestCase):
    def run_upsert(self, comments, body="<!-- m -->\nnew"):
        calls = []

        def fake_run(cmd, input=None):
            calls.append((cmd, input))
            stdout = json.dumps({"comments": comments}) if cmd[:3] == ["gh", "pr", "view"] else ""
            return MagicMock(returncode=0, stdout=stdout, stderr="")

        with patch.object(github_pr, "_run", side_effect=fake_run):
            outcome = github_pr.upsert_comment(7, body, "<!-- m -->")
        return outcome, calls[1:]

    def test_posts_when_there_is_no_comment_yet(self):
        outcome, [(cmd, body)] = self.run_upsert([{"body": "report", "url": "u#issuecomment-1"}])
        self.assertEqual(
            (outcome, cmd[:3], body), ("posted", ["gh", "pr", "comment"], "<!-- m -->\nnew")
        )

    def test_edits_the_existing_comment_in_place(self):
        outcome, [(cmd, body)] = self.run_upsert(
            [{"body": "<!-- m -->\nold", "url": "https://github.com/o/r/pull/7#issuecomment-42"}]
        )
        self.assertEqual(outcome, "updated")
        self.assertIn("repos/{owner}/{repo}/issues/comments/42", cmd)
        self.assertEqual(json.loads(body), {"body": "<!-- m -->\nnew"})

    def test_leaves_an_identical_comment_alone(self):
        outcome, calls = self.run_upsert([{"body": "<!-- m -->\nnew\n", "url": "u#issuecomment-1"}])
        self.assertEqual((outcome, calls), ("unchanged", []))


class TestValidatePostsUsage(unittest.TestCase):
    def test_a_github_failure_only_warns(self):
        with (
            patch.object(va.usage, "report", return_value="report"),
            patch.object(va.github_pr, "upsert_comment", side_effect=github_pr.GitHubError("403")),
            patch.object(va, "log") as log,
        ):
            va.post_usage_report(7, FEATURE)
        self.assertIn("WARNING", log.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
