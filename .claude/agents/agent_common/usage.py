"""Token usage per feature, by stage, source and model.

Claude usage comes from Claude Code's own session transcripts
(<config dir>/projects/<project path slug>/**/*.jsonl), which record every
response's model, token counts, git branch and timestamp — for the
harness's SDK sessions (entrypoint "sdk-py") and the interactive sessions
that drive it alike. A feature's sessions are the ones on its branch, plus,
in a session that later reaches the branch, everything from its last
/ch-specify or /ch-specify-from-issue command onward: that command runs
before the branch exists.

Hosted (Ollama / OpenAI-compatible) calls never reach a transcript, so the
transports append them to specs/<feature>/usage.jsonl via record().

Every row is assigned a stage from specs/<feature>/pipeline-status.log: the
stage of the latest step at or before it, or "specify" before the first.
Interactive work after an escalation therefore counts toward the stage that
escalated.

Claude Code deletes old transcripts (cleanupPeriodDays, 30 by default), so
every report also saves the Claude messages it has seen to
specs/<feature>/usage-claude.jsonl and merges them back in next time."""

import bisect
import contextlib
import json
import os
import re
import subprocess
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from agent_common import pipeline_status

LEDGER_NAME = "usage.jsonl"
CLAUDE_CACHE_NAME = "usage-claude.jsonl"
COMMENT_MARKER = "<!-- coding-harness:token-usage -->"
SPECIFY = "specify"
UNKNOWN = "unknown"
AFTER_PIPELINE = "after pipeline"
STAGES = (SPECIFY, *pipeline_status.STAGES, AFTER_PIPELINE, UNKNOWN)
_STOPPED_STEPS = (pipeline_status.ESCALATED, pipeline_status.PAUSED, pipeline_status.WAITING)
HARNESS = "harness"
INTERACTIVE = "interactive"
TOKEN_FIELDS = ("input", "cache_write", "cache_read", "output")

# Harness subagents are named after their stage, and a harness session that
# runs no subagent is ch-6's.
_AGENT_STAGES = {
    "spec": "spec",
    "plan": "plan",
    "architecture": "plan",
    "tasks": "tasks",
    "test": "test",
    "impl": "implement",
    "implement": "implement",
    "fix": "implement",
    "ci": "implement",
    "code": "implement",
    "docs": "docs",
    HARNESS: "validate",
}
_FINAL_STAGES = ("docs", "validate")

_SPECIFY_SKILLS = ("ch-specify", "ch-specify-from-issue")
_SPECIFY_COMMAND_RE = re.compile(r"<command-name>/?(ch-specify(?:-from-issue)?)</command-name>")

_bound: tuple[Path, str] | None = None


def bind(spec_dir: Path | None, role: str) -> None:
    """Direct this process's record() calls to spec_dir, labelled role."""
    global _bound
    _bound = (spec_dir, role) if spec_dir is not None else None


def record(config: dict, input_tokens: int | None, output_tokens: int | None) -> None:
    """Append one hosted call's token counts to the bound feature's ledger.
    A no-op when unbound or when the provider reported no counts, and never
    raises: a missed usage line must not fail a critic or generation call."""
    if _bound is None or (input_tokens is None and output_tokens is None):
        return
    spec_dir, role = _bound
    entry = {
        "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "role": role,
        "provider": config.get("provider", "ollama"),
        "model": config.get("model", ""),
        "input": input_tokens or 0,
        "output": output_tokens or 0,
    }
    with contextlib.suppress(OSError):
        spec_dir.mkdir(parents=True, exist_ok=True)
        with (spec_dir / LEDGER_NAME).open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")


def _parse_ts(ts) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _read_jsonl(path: Path, text: str | None = None):
    if text is None:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
    for line in text.splitlines():
        with contextlib.suppress(json.JSONDecodeError):
            entry = json.loads(line)
            if isinstance(entry, dict):
                yield entry


class Timeline:
    """Which pipeline stage, and which step of it, was current at a given time."""

    def __init__(self, spec_dir: Path, sessions: list[tuple[datetime, str]] = ()):
        # Sorted on the time alone: timestamps are whole seconds, so steps that
        # share one must keep their log order, not sort by stage or step name.
        steps = sorted(
            (
                (ts, entry["stage"], str(entry.get("step") or ""))
                for entry in _read_jsonl(spec_dir / pipeline_status.LOG_NAME)
                if entry.get("stage") in pipeline_status.STAGES
                and (ts := _parse_ts(entry.get("ts"))) is not None
            ),
            key=lambda s: s[0],
        )
        self._times = [ts for ts, _, _ in steps]
        self._steps = [(stage, step) for _, stage, step in steps]
        # The step log can start after the harness first ran (it was deleted,
        # or predates the log), so before it the stage comes from the harness
        # sessions instead: (start, stage) pairs, without steps.
        self._session_times = [ts for ts, _ in sessions]
        self._session_stages = [stage for _, stage in sessions]

    def ended_at(self) -> datetime | None:
        """When the pipeline's last step was logged, unless that step left it
        waiting for a human (an escalation or a usage limit). Without a step
        log, when the last harness session was a final stage's.

        A validate escalation is the exception: ch-6 hands every report that
        isn't all PASS to a human that way, so it is how the pipeline usually
        ends. Counting what followed as validation billed sprognoggin's later
        PR reviews and next-feature work to validate ($501 over 077-104)."""
        if not self._steps:
            if self._session_stages and self._session_stages[-1] in _FINAL_STAGES:
                return self._session_times[-1]
            return None
        stage, step = self._steps[-1]
        if step in _STOPPED_STEPS and not (
            stage == "validate" and step == pipeline_status.ESCALATED
        ):
            return None
        return self._times[-1]

    def at(self, ts: datetime) -> tuple[str, str]:
        """(stage, step) at ts. Before the first logged step, the stage of the
        latest harness session with no step, or ("specify", "") before any."""
        index = bisect.bisect_right(self._times, ts)
        if index:
            return self._steps[index - 1]
        index = bisect.bisect_right(self._session_times, ts)
        return (self._session_stages[index - 1], "") if index else (SPECIFY, "")


def transcripts_dir() -> Path:
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    return Path(config_dir) / "projects"


_MSYS_DRIVE = re.compile(r"^/([A-Za-z])(?=/|$)")
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")


def _on_drive(root: Path) -> bool:
    return bool(_WINDOWS_DRIVE.match(str(root)))


def _norm_drive_path(path: str) -> str:
    """One spelling per directory on a Windows checkout, so its paths compare
    equal however they were recorded. A Windows transcript's cwd can be c:\\x,
    C:\\x or, from Git Bash, /c/x, and git rev-parse gives C:/x. Only called for
    a drive-letter root: on POSIX, /c/x is a real directory, not drive c."""
    path = _MSYS_DRIVE.sub(lambda m: f"{m.group(1)}:", path.replace("\\", "/"))
    return path.lower().rstrip("/")


def _project_dirs(projects: Path, root: Path) -> list[Path]:
    # Claude Code names a project's directory after its cwd with every
    # non-alphanumeric character replaced by "-"; a session started in a
    # subdirectory gets "<slug>-<subdir>". Unrelated projects can share the
    # prefix, so lines are filtered by cwd as well. On Windows the drive
    # letter's case in that name varies, so drive paths match ignoring case.
    fold = _on_drive(root)
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(root).lower() if fold else str(root))
    with contextlib.suppress(OSError):
        return [
            d
            for d in projects.iterdir()
            if d.is_dir()
            and (
                (name := d.name.lower() if fold else d.name) == slug or name.startswith(slug + "-")
            )
        ]
    return []


def _under(cwd, root: Path) -> bool:
    if not isinstance(cwd, str):
        return False
    root_path = str(root)
    if _on_drive(root):
        cwd, root_path = _norm_drive_path(cwd), _norm_drive_path(root_path)
    return cwd == root_path or cwd.startswith(f"{root_path}/")


def _invokes_specify(entry: dict) -> bool:
    content = (entry.get("message") or {}).get("content")
    if entry.get("type") == "user":
        return bool(_SPECIFY_COMMAND_RE.search(json.dumps(content)))
    if entry.get("type") == "assistant" and isinstance(content, list):
        return any(
            isinstance(block, dict)
            and block.get("type") == "tool_use"
            and block.get("name") == "Skill"
            and (block.get("input") or {}).get("skill") in _SPECIFY_SKILLS
            for block in content
        )
    return False


def _message(entry: dict, agent: str | None) -> dict | None:
    message = entry.get("message") or {}
    usage = message.get("usage")
    ts = _parse_ts(entry.get("timestamp"))
    if (
        entry.get("type") != "assistant"
        or not isinstance(usage, dict)
        or not message.get("id")
        or message.get("model") in (None, "<synthetic>")
        or ts is None
    ):
        return None
    return {
        "id": message["id"],
        "ts": ts,
        "session": entry.get("sessionId"),
        "branch": entry.get("gitBranch"),
        "source": HARNESS if entry.get("entrypoint") == "sdk-py" else INTERACTIVE,
        "agent": agent,
        "model": message["model"],
        "input": usage.get("input_tokens") or 0,
        "cache_write": usage.get("cache_creation_input_tokens") or 0,
        "cache_read": usage.get("cache_read_input_tokens") or 0,
        "output": usage.get("output_tokens") or 0,
    }


def _merge(messages: dict[str, dict], message: dict) -> None:
    # A response is written as one line per content block, each repeating
    # its usage, and early lines can carry a partial output count.
    seen = messages.get(message["id"])
    if seen is None:
        messages[message["id"]] = message
        return
    for field in TOKEN_FIELDS:
        seen[field] = max(seen[field], message[field])
    seen["agent"] = seen.get("agent") or message.get("agent")


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _agent_type(transcript: Path) -> str | None:
    """The subagent type Claude Code records beside a subagent's transcript
    (agent-<id>.meta.json), e.g. "plan-critic-reconcile"."""
    meta = _read_text(transcript.with_suffix(".meta.json"))
    with contextlib.suppress(json.JSONDecodeError, TypeError, AttributeError):
        return json.loads(meta).get("agentType") or None
    return None


def _session_files(project_dir: Path, branch: str):
    """(path, text, subagent type or None) of every transcript in sessions
    that mention branch: a session's own <id>.jsonl, plus its subagents'
    under <id>/, which may have run before the branch existed. Testing the
    raw text first skips parsing the many sessions that never touched the
    feature."""
    needle = f'"{branch}"'
    sessions = {p.stem for p in project_dir.glob("*.jsonl")}
    sessions |= {p.name for p in project_dir.iterdir() if p.is_dir()}
    for session in sorted(sessions):
        main = project_dir / f"{session}.jsonl"
        paths = [main, *sorted((project_dir / session).rglob("*.jsonl"))]
        texts = {path: text for path in paths if (text := _read_text(path)) is not None}
        if any(needle in text for text in texts.values()):
            for path, text in texts.items():
                yield path, text, None if path == main else _agent_type(path)


def _scan(
    root: Path, branch: str, projects: Path
) -> tuple[dict[str, dict], dict[str, list[datetime]]]:
    """Every Claude response in sessions that reached branch, one per message
    id, and each session's /ch-specify invocation times."""
    messages: dict[str, dict] = {}
    specify_starts: dict[str, list[datetime]] = defaultdict(list)
    for project_dir in _project_dirs(projects, root):
        for path, text, agent in _session_files(project_dir, branch):
            for entry in _read_jsonl(path, text):
                if not _under(entry.get("cwd"), root):
                    continue
                if _invokes_specify(entry) and (ts := _parse_ts(entry.get("timestamp"))):
                    specify_starts[entry.get("sessionId")].append(ts)
                if (message := _message(entry, agent)) is not None:
                    _merge(messages, message)
    _label_driving_turns(messages)
    return messages, specify_starts


def _label_driving_turns(messages: dict[str, dict]) -> None:
    # Each harness query() is a driving agent that delegates to exactly one
    # subagent, so its own few turns belong to that subagent's role.
    types: dict[str, set[str]] = defaultdict(set)
    for m in messages.values():
        if m["source"] == HARNESS and m["agent"]:
            types[m["session"]].add(m["agent"])
    for m in messages.values():
        if m["source"] == HARNESS and not m["agent"] and len(types[m["session"]]) == 1:
            m["agent"] = next(iter(types[m["session"]]))


def claude_messages(root: Path, branch: str, projects: Path | None = None) -> list[dict]:
    """Every Claude response that belongs to branch's feature, one per message id."""
    messages, specify_starts = _scan(root, branch, projects or transcripts_dir())

    first_on_branch: dict[str, datetime] = {}
    for m in messages.values():
        if m["branch"] == branch:
            first_on_branch[m["session"]] = min(m["ts"], first_on_branch.get(m["session"], m["ts"]))

    def belongs(m: dict) -> bool:
        if m["branch"] == branch:
            return True
        first = first_on_branch.get(m["session"])
        if first is None or m["ts"] >= first:
            return False
        starts = [ts for ts in specify_starts.get(m["session"], ()) if ts <= first]
        return bool(starts) and m["ts"] >= max(starts)

    return [m for m in messages.values() if belongs(m)]


def _load_cache(spec_dir: Path) -> dict[str, dict]:
    cached = {}
    for entry in _read_jsonl(spec_dir / CLAUDE_CACHE_NAME):
        ts = _parse_ts(entry.get("ts"))
        if ts is not None and entry.get("id"):
            cached[entry["id"]] = {**entry, "ts": ts}
    return cached


def _save_cache(spec_dir: Path, messages: dict[str, dict]) -> None:
    lines = [
        json.dumps({**m, "ts": m["ts"].isoformat()})
        for m in sorted(messages.values(), key=lambda m: m["ts"])
    ]
    with contextlib.suppress(OSError):
        (spec_dir / CLAUDE_CACHE_NAME).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _claude_agent(m: dict) -> str:
    if m["source"] == HARNESS:
        return m.get("agent") or HARNESS
    return f"{INTERACTIVE}: {m['agent']}" if m.get("agent") else INTERACTIVE


def _session_stages(messages: dict[str, dict], session_start: dict[str, datetime]):
    agents: dict[str, set[str]] = defaultdict(set)
    for m in messages.values():
        if m["source"] == HARNESS:
            agents[m["session"]].add(_claude_agent(m))
    sessions = []
    for session, names in agents.items():
        stages = {_AGENT_STAGES.get(name.split("-")[0]) for name in names - {HARNESS} or names}
        stage = stages.pop() if len(stages) == 1 else None
        sessions.append((session_start[session], stage or UNKNOWN))
    return sorted(sessions)


def _move_post_pipeline_work(rows: list[dict], messages: dict[str, dict], timeline) -> None:
    # Without this, a PR review, CI fixes or a live check done after the last
    # stage passed would count toward that stage's final step.
    ended = timeline.ended_at()
    harness = [m["ts"] for m in messages.values() if m["source"] == HARNESS]
    if ended is None or not harness:
        return
    cutoff = max(ended, *harness)
    for row in rows:
        if row["agent"].startswith(INTERACTIVE) and row["ts"] > cutoff:
            row["stage"], row["step"] = AFTER_PIPELINE, ""


def collect(spec_dir: Path, root: Path, branch: str, projects: Path | None = None) -> list[dict]:
    """Usage rows for the feature: one per Claude message and per hosted call,
    each with its stage and step, the agent that made it, its model and token
    counts."""
    messages = _load_cache(spec_dir)
    for message in claude_messages(root, branch, projects):
        _merge(messages, message)
    _save_cache(spec_dir, messages)

    # A harness session runs within one step, but its last turns can land
    # after the orchestrator has logged the next one.
    session_start: dict[str, datetime] = {}
    for m in messages.values():
        if m["source"] == HARNESS:
            session_start[m["session"]] = min(m["ts"], session_start.get(m["session"], m["ts"]))
    timeline = Timeline(spec_dir, _session_stages(messages, session_start))
    rows = [
        {
            **{f: m[f] for f in ("ts", "model", *TOKEN_FIELDS)},
            "agent": _claude_agent(m),
            **dict(
                zip(
                    ("stage", "step"),
                    timeline.at(session_start.get(m["session"], m["ts"])),
                    strict=True,
                )
            ),
        }
        for m in messages.values()
    ]
    _move_post_pipeline_work(rows, messages, timeline)
    for entry in _read_jsonl(spec_dir / LEDGER_NAME):
        ts = _parse_ts(entry.get("ts"))
        if ts is None:
            continue
        stage, step = timeline.at(ts)
        rows.append(
            {
                "ts": ts,
                "stage": stage,
                "step": step,
                "agent": f"{entry.get('role', '?')} (hosted)",
                "model": entry.get("model", ""),
                "input": entry.get("input") or 0,
                "cache_write": 0,
                "cache_read": 0,
                "output": entry.get("output") or 0,
            }
        )
    return rows


def _fmt(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1000:.0f}k"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


_COUNT_COLUMNS = ["Calls", "Input", "Cache write", "Cache read", "Output"]


def _table(key_columns: list[str], rows: list[dict], key) -> list[str]:
    """One markdown table row per distinct key(row), in first-seen order of
    rows, with the calls and token totals summed over its rows."""
    groups: dict[tuple, dict] = {}
    for row in rows:
        totals = groups.setdefault(key(row), dict.fromkeys(("calls", *TOKEN_FIELDS), 0))
        totals["calls"] += 1
        for field in TOKEN_FIELDS:
            totals[field] += row[field]
    lines = [
        "| " + " | ".join([*key_columns, *_COUNT_COLUMNS]) + " |",
        "|" + "---|" * len(key_columns) + "--:|" * len(_COUNT_COLUMNS),
    ]
    for group, totals in groups.items():
        cells = [*group, str(totals["calls"]), *(_fmt(totals[f]) for f in TOKEN_FIELDS)]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def render_markdown(feature: str, rows: list[dict]) -> str:
    """The usage report as markdown, starting with COMMENT_MARKER so a PR
    comment carrying it can be found and updated in place."""
    lines = [COMMENT_MARKER, f"## Token usage: {feature}", ""]
    if not rows:
        lines.append("No usage recorded for this feature.")
        return "\n".join(lines) + "\n"

    rows = sorted(rows, key=lambda r: (STAGES.index(r["stage"]), r["ts"]))
    lines += _table(["Stage", "Model"], rows, lambda r: (r["stage"], r["model"]))
    lines += ["", "<details><summary>By step and agent</summary>", ""]
    lines += _table(
        ["Stage", "Step", "Agent", "Model"],
        rows,
        lambda r: (r["stage"], r["step"] or "—", r["agent"], r["model"]),
    )
    lines += ["", "</details>", "", "**By model**", ""]
    lines += _table(["Model"], sorted(rows, key=lambda r: r["model"]), lambda r: (r["model"],))
    lines += [
        "",
        "Calls are model responses: one per turn for Claude, one per request for hosted "
        "models. Cache reads cost about a tenth of fresh input, so they're counted separately. "
        "Claude counts come from Claude Code's session transcripts on this machine, from the "
        "feature's `/ch-specify` onward; hosted counts from the harness's own log. Steps come "
        "from the pipeline's step log, agents from the subagent each harness session ran: "
        "interactive work counts toward the step running or last stopped at the time, so "
        "work on an escalation shows under that stage's `escalated` step. Where the step log "
        "doesn't cover the harness's work, each stage comes from the agents the harness ran "
        "and has no step.",
    ]
    return "\n".join(lines) + "\n"


_EXPLORER_TEMPLATE = Path(__file__).with_name("usage_explorer.html")
_EXPLORER_PLACEHOLDER = "__USAGE_DATA__"


def _source(agent: str) -> str:
    if agent.startswith(INTERACTIVE):
        return INTERACTIVE
    return "hosted" if agent.endswith("(hosted)") else HARNESS


def render_html(project: str, features: dict[str, list[dict]], with_steps: set[str]) -> str:
    """A self-contained page for exploring usage across features, grouped and
    filtered in the browser. The rows are embedded summed by every column the
    page groups on, which keeps a large project's page small."""
    key_columns = ["project", "feature", "stage", "step", "agent", "model", "source"]
    groups: dict[tuple, list[int]] = {}
    for feature, rows in features.items():
        for r in rows:
            key = (
                project,
                feature,
                r["stage"],
                r["step"],
                r["agent"],
                r["model"],
                _source(r["agent"]),
            )
            totals = groups.setdefault(key, [0] * (1 + len(TOKEN_FIELDS)))
            totals[0] += 1
            for i, field in enumerate(TOKEN_FIELDS, 1):
                totals[i] += r[field]
    data = {
        "columns": [*key_columns, "calls", *TOKEN_FIELDS],
        "rows": [[*key, *totals] for key, totals in groups.items()],
        "features_with_steps": sorted(f"{project}/{feature}" for feature in with_steps),
        "generated": datetime.now(UTC).strftime("%Y-%m-%d"),
    }
    # "</" inside the data would close the script element that holds it.
    payload = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    return _EXPLORER_TEMPLATE.read_text(encoding="utf-8").replace(_EXPLORER_PLACEHOLDER, payload)


def project_root() -> Path:
    """The checkout's top level, as Claude Code records it in a transcript's cwd."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        return Path(
            subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        )
    return Path.cwd()


def report(feature: str) -> str:
    """The markdown usage report for feature, whose branch shares its name."""
    rows = collect(Path("specs") / feature, project_root(), feature)
    return render_markdown(feature, rows)
