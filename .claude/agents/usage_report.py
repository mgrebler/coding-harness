#!/usr/bin/env python3
"""
.claude/agents/usage_report.py

Print a feature's token usage by stage, step, agent (harness subagent,
interactive session, or hosted critic or generation call) and model, from
Claude Code's session transcripts and the harness's hosted-call log (see
agent_common/usage.py). With --post, also put it on the feature branch's PR as
a single comment, updated in place on later runs; ch-6-validate-auto does this
itself after each report. With --html, write a page for exploring every
feature's usage (or just --feature's) instead. Works for past features too: see
README § Token Usage Report.

Usage:
  python .claude/agents/usage_report.py
  python .claude/agents/usage_report.py --feature 016-my-feature --post
  python .claude/agents/usage_report.py --html usage.html
"""

import argparse
import sys
from pathlib import Path

from agent_common import git, github_pr, pipeline_status, usage


def post(feature: str, markdown: str) -> str:
    pr = github_pr.find_pr(feature)
    if pr is None:
        raise github_pr.GitHubError(f"{feature} has no PR to post the usage report on")
    return github_pr.upsert_comment(pr["number"], markdown, usage.COMMENT_MARKER)


def write_html(path: Path, features: list[str]) -> None:
    specs = Path("specs")
    root = usage.project_root()
    rows = {}
    for feature in features:
        print(f"[usage-report] Reading {feature}...", file=sys.stderr, flush=True)
        rows[feature] = usage.collect(specs / feature, root, feature)
    with_steps = {f for f in features if (specs / f / pipeline_status.LOG_NAME).exists()}
    path.write_text(usage.render_html(root.name, rows, with_steps), encoding="utf-8")
    print(f"[usage-report] Wrote {path} ({len(features)} features).", file=sys.stderr)


def all_features() -> list[str]:
    specs = Path("specs")
    return sorted(p.name for p in specs.iterdir() if p.is_dir()) if specs.is_dir() else []


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    parser.add_argument(
        "--feature", help="Feature folder name (derived from git branch if omitted)"
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--post", action="store_true", help="Also add or update the report comment on its PR"
    )
    output.add_argument(
        "--html",
        type=Path,
        metavar="FILE",
        help="Write an explorable page to FILE instead: every feature under specs/, "
        "or just --feature",
    )
    args = parser.parse_args()

    if args.html:
        write_html(args.html, [args.feature] if args.feature else all_features())
        return
    feature = args.feature or git.get_feature_from_branch("usage-report")
    markdown = usage.report(feature)
    print(markdown)
    if args.post:
        try:
            outcome = post(feature, markdown)
        except github_pr.GitHubError as e:
            print(f"[usage-report] ERROR: {e}", file=sys.stderr)
            sys.exit(1)
        print(f"[usage-report] Usage comment {outcome}.", file=sys.stderr)


if __name__ == "__main__":
    main()
