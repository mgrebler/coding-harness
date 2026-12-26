"""Unit tests for agent_common/console.py — primarily stream_query()'s translation of
the claude_agent_sdk's generic session/usage-limit exception into SessionLimitError."""

import io
import sys
import unittest
import unittest.mock
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / ".claude/agents"))
from claude_agent_sdk.types import AssistantMessage, ResultMessage, TextBlock

from agent_common import console


def _result_message(**overrides) -> ResultMessage:
    defaults = {
        "subtype": "success",
        "duration_ms": 100,
        "duration_api_ms": 100,
        "is_error": False,
        "num_turns": 1,
        "session_id": "session-1",
        "result": None,
        "errors": None,
    }
    defaults.update(overrides)
    return ResultMessage(**defaults)


async def _fake_query(messages, exc=None):
    for message in messages:
        yield message
    if exc is not None:
        raise exc


class TestStreamQuery(unittest.IsolatedAsyncioTestCase):
    async def test_normal_stream_completes_without_error(self):
        messages = [
            AssistantMessage(content=[TextBlock("hello")], model="claude"),
            _result_message(result="done", is_error=False),
        ]
        await console.stream_query(_fake_query(messages))

    async def test_session_limit_result_raises_session_limit_error(self):
        limit_text = "You've hit your session limit · resets 3:20am (UTC)"
        messages = [_result_message(subtype="success", is_error=True, errors=[], result=limit_text)]
        exc = Exception("Claude Code returned an error result: success")

        with self.assertRaises(console.SessionLimitError) as cm:
            await console.stream_query(_fake_query(messages, exc=exc))

        self.assertEqual(str(cm.exception), limit_text)

    async def test_unrelated_exception_with_no_result_message_propagates(self):
        with self.assertRaises(ValueError):
            await console.stream_query(_fake_query([], exc=ValueError("boom")))

    async def test_error_result_with_populated_errors_does_not_match(self):
        messages = [
            _result_message(
                subtype="error_during_execution",
                is_error=True,
                errors=["a specific, already-descriptive failure"],
                result="Something broke",
            )
        ]
        exc = Exception("Claude Code returned an error result: error_during_execution")

        with self.assertRaises(Exception) as cm:
            await console.stream_query(_fake_query(messages, exc=exc))

        self.assertIs(cm.exception, exc)


class TestStreamSubprocess(unittest.TestCase):
    def test_streams_combined_stdout_and_stderr_and_returns_exit_code(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = console.stream_subprocess(
                [sys.executable, "-c", "import sys; print('a'); print('b', file=sys.stderr)"]
            )

        self.assertEqual(rc, 0)
        self.assertIn("a", buf.getvalue())
        self.assertIn("b", buf.getvalue())

    def test_propagates_nonzero_exit_code(self):
        rc = console.stream_subprocess([sys.executable, "-c", "import sys; sys.exit(3)"])
        self.assertEqual(rc, 3)

    def test_idle_timeout_does_not_affect_normal_completion(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = console.stream_subprocess(
                [sys.executable, "-c", "print('a'); print('b')"], idle_timeout=5
            )

        self.assertEqual(rc, 0)
        self.assertIn("a", buf.getvalue())
        self.assertIn("b", buf.getvalue())

    def test_idle_timeout_kills_hung_subprocess(self):
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(TimeoutError):
            console.stream_subprocess(
                [sys.executable, "-c", "import time; time.sleep(30)"], idle_timeout=0.2
            )


class TestRunShell(unittest.TestCase):
    PY = f'"{sys.executable}" -c'

    def test_logs_stdout_and_stderr_and_returns_stdout_only_when_captured(self):
        command = f"{self.PY} \"import sys; print('out'); print('err', file=sys.stderr)\""
        for capture, stdout in ((True, "out\n"), (False, None)):
            buf = io.StringIO()
            with self.subTest(capture=capture), redirect_stdout(buf):
                result = console.run_shell(command, env=None, timeout=10, capture=capture)
            self.assertEqual((result.returncode, result.stdout), (0, stdout))
            self.assertIn("out", buf.getvalue())
            self.assertIn("err", buf.getvalue())

    def test_propagates_exit_code_and_env(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            result = console.run_shell(
                f"{self.PY} \"import os, sys; print(os.environ['X']); sys.exit(4)\"",
                env={**__import__("os").environ, "X": "seen"},
                timeout=10,
            )
        self.assertEqual(result.returncode, 4)
        self.assertIn("seen", buf.getvalue())

    def test_timeout_kills_the_command_and_its_children(self):
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(console.subprocess.TimeoutExpired):
            console.run_shell(
                f'{self.PY} "import time; time.sleep(30)" & wait', env=None, timeout=0.3
            )


if __name__ == "__main__":
    unittest.main()


class TestTolerateUnencodable(unittest.TestCase):
    def test_a_cp1252_stream_writes_an_arrow_instead_of_raising(self):
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="cp1252")

        console._tolerate_unencodable(stream)
        stream.write("→ Read(file)")
        stream.flush()

        self.assertEqual(raw.getvalue(), b"? Read(file)")

    def test_a_stream_without_reconfigure_is_left_alone(self):
        stream = io.StringIO()
        self.assertIs(console._tolerate_unencodable(stream), stream)


class TestSafePrint(unittest.TestCase):
    def test_blocking_io_error_restores_blocking_stdio_and_retries(self):
        """specs/086/088: a multi-MB CI dump hit EAGAIN on a non-blocking stdout."""
        calls = []

        def flaky_print(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise BlockingIOError(11, "write could not complete without blocking")

        with (
            unittest.mock.patch("builtins.print", side_effect=flaky_print),
            unittest.mock.patch.object(console.os, "set_blocking") as mock_set_blocking,
        ):
            console._safe_print("big dump")

        self.assertEqual(len(calls), 2)
        mock_set_blocking.assert_called()
