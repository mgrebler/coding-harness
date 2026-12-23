#!/usr/bin/env python3
"""
.claude/agents/run_against_start.py

Run a command with the implementation stage's start-commit source in place
of HEAD's, for capturing a test update's red state after the implementation
exists (see agent_common/test_updates.py). Test files and specs/ stay as
they are; HEAD's source is restored however the command ends.

Usage:
  python .claude/agents/run_against_start.py <start-commit> -- <command> [args...]
"""

import subprocess
import sys

from agent_common.test_updates import DirtySourceError, start_commit_source


def main() -> int:
    args = sys.argv[1:]
    if len(args) < 3 or args[1] != "--":
        print(__doc__.strip().splitlines()[-1].strip(), file=sys.stderr)
        return 2
    base, command = args[0], args[2:]
    print(f"Run against the start commit's source ({base[:12]}): {' '.join(command)}", flush=True)
    try:
        with start_commit_source(base):
            return subprocess.run(command, check=False).returncode
    except DirtySourceError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
