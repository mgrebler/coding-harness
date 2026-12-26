"""Unit tests for agent_common/driving_agent.py — the shared prompt-suffix and
options helper appended to every internal driving-agent query() call. No LLM calls;
verifies the notice text and options wiring directly."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / ".claude/agents"))
from agent_common.driving_agent import (
    ASSUME_CHEAP_CHOICES,
    DOCKER_SCOPE_GUARDRAIL,
    FIX_AGENT_GIT_AND_EXTERNAL_SYSTEM_GUARDRAILS,
    HUMAN_REVIEW_ATTESTATION_GUARDRAIL,
    NO_RECURSION_NOTICE,
    driving_agent_options,
)

AGENTS_DIR = Path(__file__).parent.parent.parent / ".claude/agents"


class TestNoRecursionNotice(unittest.TestCase):
    def test_prohibits_recursive_self_invocation(self):
        self.assertIn("ch-*-auto", NO_RECURSION_NOTICE)
        self.assertIn("ch_*_auto.py", NO_RECURSION_NOTICE)

    def test_prohibits_backgrounding_the_delegated_subagent(self):
        self.assertIn("run_in_background=True", NO_RECURSION_NOTICE)
        self.assertIn("foreground", NO_RECURSION_NOTICE)


class TestDrivingAgentOptions(unittest.TestCase):
    def test_isolates_from_project_filesystem_settings(self):
        options = driving_agent_options(allowed_tools=["Read"], agents={})
        self.assertEqual(options.setting_sources, [])

    def test_passes_through_allowed_tools_and_agents(self):
        agents = {"some-agent": object()}
        options = driving_agent_options(allowed_tools=["Read", "Agent"], agents=agents)
        self.assertEqual(options.allowed_tools, ["Read", "Agent"])
        self.assertEqual(options.agents, agents)

    def test_model_omitted_defaults_to_none(self):
        options = driving_agent_options(allowed_tools=["Read"], agents={})
        self.assertIsNone(options.model)

    def test_model_passed_through_when_given(self):
        options = driving_agent_options(allowed_tools=["Read"], agents={}, model="opus")
        self.assertEqual(options.model, "opus")


class TestHumanReviewAttestationGuardrail(unittest.TestCase):
    def test_forbids_escalation_review_files_and_attestations(self):
        self.assertIn("*-escalation-review.md", HUMAN_REVIEW_ATTESTATION_GUARDRAIL)
        self.assertIn("Reviewed by:", HUMAN_REVIEW_ATTESTATION_GUARDRAIL)

    def test_included_in_fix_agent_guardrails(self):
        self.assertIn(
            HUMAN_REVIEW_ATTESTATION_GUARDRAIL, FIX_AGENT_GIT_AND_EXTERNAL_SYSTEM_GUARDRAILS
        )

    def test_every_stage_script_injects_it_into_an_agent_prompt(self):
        for script in sorted(AGENTS_DIR.glob("ch_*_auto.py")):
            if script.name == "ch_plan_to_implement_auto.py":
                continue
            with self.subTest(script=script.name):
                self.assertIn(
                    "{HUMAN_REVIEW_ATTESTATION_GUARDRAIL}", script.read_text(encoding="utf-8")
                )


class TestAssumeCheapChoices(unittest.TestCase):
    def test_records_assumptions_and_names_what_still_needs_a_human(self):
        self.assertIn("assumptions.md", ASSUME_CHEAP_CHOICES)
        for costly in ("technology", "data model", "security", "production"):
            self.assertIn(costly, ASSUME_CHEAP_CHOICES)

    def test_every_authoring_stage_gives_it_to_its_agents(self):
        for stage in ("ch_1_plan", "ch_2_tasks", "ch_3_test", "ch_4_implement", "ch_5_docs"):
            with self.subTest(stage=stage):
                source = (AGENTS_DIR / f"{stage}_auto.py").read_text(encoding="utf-8")
                self.assertIn("{ASSUME_CHEAP_CHOICES}", source)

    def test_every_pipeline_skill_tells_the_session_how_to_fix_up_a_stop(self):
        """A session fixing up after a stop asked the user values it could have
        assumed. The guidance is printed with every stop, so the skills point at it
        instead of keeping their own copies of its lists."""
        skills = sorted((AGENTS_DIR.parent / "skills").glob("ch-*auto/SKILL.md"))
        self.assertEqual(len(skills), 7)
        for skill in skills:
            with self.subTest(skill=skill.parent.name):
                text = skill.read_text(encoding="utf-8")
                self.assertIn("follow the guidance it prints", text)
                self.assertNotIn("threshold, limit or timeout", text)


if __name__ == "__main__":
    unittest.main()


class TestDockerGuard(unittest.TestCase):
    def _agent(self, prompt="Do the work."):
        from claude_agent_sdk import AgentDefinition

        return AgentDefinition(description="d", prompt=prompt, tools=["Bash"])

    def test_attaches_docker_guard_as_bash_pre_tool_use_hook(self):
        from agent_common.docker_guard import sdk_pre_tool_use_hook

        options = driving_agent_options(allowed_tools=["Agent"], agents={})
        [matcher] = options.hooks["PreToolUse"]
        self.assertEqual(matcher.matcher, "Bash")
        self.assertEqual(matcher.hooks, [sdk_pre_tool_use_hook])

    def test_appends_docker_guardrail_to_every_subagent_prompt(self):
        options = driving_agent_options(
            allowed_tools=["Agent"], agents={"implement-critic": self._agent()}
        )
        prompt = options.agents["implement-critic"].prompt
        self.assertTrue(prompt.startswith("Do the work."))
        self.assertTrue(prompt.endswith(DOCKER_SCOPE_GUARDRAIL))

    def test_guardrail_not_appended_twice(self):
        agent = self._agent("Do the work." + DOCKER_SCOPE_GUARDRAIL)
        options = driving_agent_options(allowed_tools=["Agent"], agents={"a": agent})
        self.assertEqual(options.agents["a"].prompt.count(DOCKER_SCOPE_GUARDRAIL), 1)

    def test_guardrail_names_the_incident_command(self):
        self.assertIn("docker ps -q | xargs docker stop", DOCKER_SCOPE_GUARDRAIL)
