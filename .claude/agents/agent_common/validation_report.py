"""Scenario extraction, report checking, and report rendering for ch_6_validate_auto.py.

Everything here is deterministic: the orchestrator decides which scenarios
must be covered and whether the validation agent's report.json actually
covers them with evidence on disk, rather than trusting the agent's own
claim that it validated everything."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

PASS = "PASS"  # noqa: S105 — a verdict, not a password
FAIL = "FAIL"
BLOCKED = "BLOCKED"
NOT_APPLICABLE = "NOT_APPLICABLE"
VERDICTS = (PASS, FAIL, BLOCKED, NOT_APPLICABLE)
NEEDS_ATTENTION = (FAIL, BLOCKED)
# A verdict reached through the project's probe commands instead of the
# browser; its evidence is the transcripts the harness wrote for each probe.
PROBE_METHOD = "probe"
PROBE_TRANSCRIPT_GLOB = "probe-*.txt"
# The earlier run of this branch whose PASS an entry carries forward; its
# recordings and transcripts are in that run's directory.
CARRIED_FROM = "carried_from"
# Acceptance scenarios whose PASS shows a success criterion or quickstart
# section, so it needs no run of its own.
COVERED_BY = "covered_by"
# A BLOCKED scenario no browser session could ever check (a native device, a
# real mailbox, a real third-party first sign-in). It goes on the report's
# manual-check list instead of escalating: 22 of sprognoggin's 23 ch-6 runs
# over 077-104 escalated, most on entries like these.
MANUAL = "manual"
# A success criterion only measurable after launch (a rate over weeks, a score
# over many real users). Validation skips it: ~20 such criteria across 8
# sprognoggin features each came back BLOCKED and escalated.
POST_LAUNCH_TAG = "(post-launch)"

COMMENT_MARKER_PREFIX = "<!-- ch-6-validate sha="

_USER_STORY_RE = re.compile(r"(?m)^#{2,4}\s*User Story\s+(\d+)\b.*$")
_ACCEPTANCE_HEADING_RE = re.compile(r"(?im)^\*\*Acceptance Scenarios\*\*:?\s*$")
_NUMBERED_RE = re.compile(r"^\s*(\d+)\.\s+(.+)$")
_SUCCESS_CRITERION_RE = re.compile(r"(?m)^\s*[-*]\s+\*\*(SC-\d+)\*\*:?\s*(.+)$")
_SECTION_RE = re.compile(r"(?m)^##\s+(.+?)\s*$")
_SOURCE_ISSUE_RE = re.compile(
    r"(?im)^\s*(?:\*\*Source Issue\*\*:\s*#(\d+)|Source:\s*GitHub issue\s+#(\d+))"
)
_SOURCED_FROM_RE = re.compile(r"(?i)\bSourced from GitHub issue\s+#(\d+)")


@dataclass(frozen=True)
class Scenario:
    id: str
    text: str

    @property
    def from_quickstart(self) -> bool:
        return self.id.startswith("QS-")

    @property
    def story(self) -> str | None:
        """The user story an acceptance scenario belongs to (US<n>), else None."""
        return self.id.split("-")[0] if self.id.startswith("US") else None


def _acceptance_scenarios(spec: str) -> list[Scenario]:
    scenarios = []
    stories = list(_USER_STORY_RE.finditer(spec))
    for i, story in enumerate(stories):
        end = stories[i + 1].start() if i + 1 < len(stories) else len(spec)
        body = spec[story.end() : end]
        heading = _ACCEPTANCE_HEADING_RE.search(body)
        if not heading:
            continue
        numbered: list[tuple[str, str]] = []
        for line in body[heading.end() :].splitlines():
            if not line.strip():
                continue
            match = _NUMBERED_RE.match(line)
            if match:
                numbered.append((match[1], match[2].strip()))
            elif numbered and line[0].isspace():
                number, text = numbered[-1]
                numbered[-1] = (number, f"{text} {line.strip()}")
            else:
                break
        scenarios += [Scenario(f"US{story[1]}-AS{n}", text) for n, text in numbered]
    return scenarios


def extract_scenarios(spec: str, quickstart: str | None) -> list[Scenario]:
    """Every scenario the validation agent must report on: each user story's
    numbered acceptance scenarios (US<n>-AS<m>), each success criterion
    (SC-NNN) not tagged POST_LAUNCH_TAG, and each top-level section of
    quickstart.md (QS-<n>)."""
    scenarios = _acceptance_scenarios(spec)
    scenarios += [
        Scenario(m[1], m[2].strip())
        for m in _SUCCESS_CRITERION_RE.finditer(spec)
        if POST_LAUNCH_TAG not in m[2].lower()
    ]
    if quickstart:
        scenarios += [
            Scenario(f"QS-{n}", m[1]) for n, m in enumerate(_SECTION_RE.finditer(quickstart), 1)
        ]
    return list({s.id: s for s in scenarios}.values())


def source_issue(spec: str) -> int | None:
    """The GitHub issue a spec was created from, per the `**Source Issue**: #N`
    header line ch-specify-from-issue writes, or the older `Source: GitHub
    issue #N` trailer or mid-line `(Sourced from GitHub issue #N)` that specs
    written before that line existed still carry."""
    if match := _SOURCE_ISSUE_RE.search(spec):
        return int(match[1] or match[2])
    match = _SOURCED_FROM_RE.search(spec)
    return int(match[1]) if match else None


def recording_name(entry: dict) -> str:
    """The video an entry's evidence is in: its own `recording`, which several
    scenarios checking the same screen in the same data state may share, or
    `<id>.webm` by default."""
    return entry.get("recording") or f"{entry.get('id')}.webm"


def entry_dir(entry: dict, run_dir: Path) -> Path:
    """The run directory holding an entry's recording and transcripts."""
    carried = entry.get(CARRIED_FROM)
    return run_dir.parent / carried if isinstance(carried, str) and carried else run_dir


def _recording_problem(label: str, entry: dict, run_dir: Path) -> str | None:
    name = recording_name(entry)
    if not isinstance(name, str) or Path(name).name != name or not name.endswith(".webm"):
        return f"{label}: recording {name!r} must be a .webm file name in the run directory"
    if not (entry_dir(entry, run_dir) / name).exists():
        return f"{label}: no recording at {entry_dir(entry, run_dir) / name}"
    return None


def _evidence_problems(label: str, entry: dict) -> list[str]:
    evidence = entry.get("evidence", [])
    if not isinstance(evidence, list):
        return [f"{label}: 'evidence' must be a list of file paths"]
    return [f"{label}: evidence file {e} does not exist" for e in evidence if not Path(e).exists()]


def load_report(path: Path) -> tuple[dict | None, str | None]:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"{path} was not written"
    except (OSError, json.JSONDecodeError) as e:
        return None, f"{path} is not valid JSON: {e}"
    if isinstance(report, dict) and setup_problem(report):
        return report, None
    if not isinstance(report, dict) or not isinstance(report.get("scenarios"), list):
        return None, f'{path} must be an object with a "scenarios" list'
    return report, None


def setup_problem(report: dict) -> str:
    """Why the agent stopped before any scenario: the environment wasn't fit to
    validate on (blocked origins, a broken login, seeded data missing)."""
    return str(report.get("setup_problem") or "").strip()


def check_report(
    report: dict, scenarios: list[Scenario], run_dir: Path, passed: set[str] | None = None
) -> list[str]:
    """Problems that make report unusable as evidence — empty when every
    scenario has exactly one well-formed entry, every setup step is recorded,
    and all of their evidence exists. passed is the acceptance scenarios a
    covered_by entry may cite: by default, those that PASS in report."""
    expected = {s.id: s for s in scenarios}
    if passed is None:
        passed = observed_passes(report)
    problems = _setup_problems(report.get("setup", []), run_dir)
    seen = set()
    for entry in report["scenarios"]:
        if not isinstance(entry, dict):
            problems.append(f"non-object scenario entry: {entry!r}")
            continue
        sid = entry.get("id")
        if sid not in expected:
            problems.append(f"unknown scenario id {sid!r}")
            continue
        if sid in seen:
            problems.append(f"{sid}: reported more than once")
            continue
        seen.add(sid)
        problems += entry_problems(entry, expected[sid], run_dir, passed)
    problems += [f"{sid}: missing from report" for sid in expected if sid not in seen]
    return problems


def observed_passes(report: dict) -> set[str]:
    """Acceptance scenarios that PASS on evidence of their own."""
    return {
        e["id"]
        for e in report.get("scenarios", [])
        if isinstance(e, dict)
        and str(e.get("id", "")).startswith("US")
        and e.get("verdict") == PASS
        and not e.get(COVERED_BY)
    }


def _setup_problems(setup, run_dir: Path) -> list[str]:
    if not isinstance(setup, list):
        return ["'setup' must be a list of setup steps"]
    problems = []
    for n, step in enumerate(setup, 1):
        label = f"setup step {n}"
        if not isinstance(step, dict) or not step.get("recording"):
            problems.append(f"{label}: needs a 'recording'")
            continue
        if not str(step.get("created", "")).strip():
            problems.append(f"{label}: needs a 'created' description of the data")
        if problem := _recording_problem(label, step, run_dir):
            problems.append(problem)
        problems += _evidence_problems(label, step)
    return problems


def entry_problems(
    entry: dict, scenario: Scenario, run_dir: Path, passed: set[str] = frozenset()
) -> list[str]:
    sid = scenario.id
    verdict = entry.get("verdict")
    if verdict not in VERDICTS:
        return [f"{sid}: verdict {verdict!r} is not one of {', '.join(VERDICTS)}"]
    if verdict == NOT_APPLICABLE and not scenario.from_quickstart:
        return [f"{sid}: only quickstart (QS-*) scenarios may be {NOT_APPLICABLE}"]
    if verdict in (NOT_APPLICABLE, BLOCKED) and not str(entry.get("reason", "")).strip():
        return [f"{sid}: a {verdict} verdict needs a non-empty reason"]
    if problem := _manual_problem(entry, sid):
        return [problem]
    if not str(entry.get("observed", "")).strip() and verdict in (PASS, FAIL):
        return [f"{sid}: a {verdict} verdict needs a non-empty 'observed' description"]
    if COVERED_BY in entry:
        return _covered_problems(entry, scenario, passed)
    problems = []
    if verdict in (PASS, FAIL) and entry.get("method") == PROBE_METHOD:
        if not probe_transcripts(entry, run_dir):
            problems.append(f"{sid}: a probe verdict needs a probe transcript as evidence")
    elif verdict in (PASS, FAIL) and (problem := _recording_problem(sid, entry, run_dir)):
        problems.append(problem)
    return problems + _evidence_problems(sid, entry)


def _manual_problem(entry: dict, sid: str) -> str | None:
    if MANUAL not in entry:
        return None
    if entry[MANUAL] is not True:
        return f"{sid}: '{MANUAL}' must be true when present"
    if entry.get("verdict") != BLOCKED:
        return f"{sid}: only a BLOCKED verdict can be '{MANUAL}'"
    # Reports from before steps were required carry their manual checks forward without them.
    if CARRIED_FROM in entry or _check_steps(entry):
        return None
    return (
        f"{sid}: a manual check needs a 'check' with 'steps' (a non-empty list of the exact "
        "steps for the user) and 'expected' (what they should see)"
    )


def _check_steps(entry: dict) -> tuple[list[str], str] | None:
    """A manual entry's steps and expected result, or None if it has no valid 'check'."""
    check = entry.get("check")
    if not isinstance(check, dict):
        return None
    steps, expected = check.get("steps"), check.get("expected")
    if not (
        isinstance(steps, list) and steps and all(isinstance(x, str) and x.strip() for x in steps)
    ):
        return None
    if not (isinstance(expected, str) and expected.strip()):
        return None
    return steps, expected


def _covered_problems(entry: dict, scenario: Scenario, passed: set[str]) -> list[str]:
    sid, covered = scenario.id, entry[COVERED_BY]
    if scenario.story:
        return [f"{sid}: only success criteria and quickstart sections can be {COVERED_BY}"]
    if entry["verdict"] != PASS:
        return [f"{sid}: only a PASS can be {COVERED_BY} acceptance scenarios"]
    if not (isinstance(covered, list) and covered):
        return [f"{sid}: {COVERED_BY} must list acceptance scenario ids"]
    if unpassed := [c for c in covered if c not in passed]:
        return [f"{sid}: {COVERED_BY} cites {', '.join(map(str, unpassed))}, which did not PASS"]
    return []


def probe_transcripts(entry: dict, run_dir: Path) -> list[Path]:
    """The harness-written probe transcripts an entry cites as evidence."""
    evidence = entry.get("evidence")
    if not isinstance(evidence, list):
        return []
    root = entry_dir(entry, run_dir).resolve()
    paths = [Path(e).resolve() for e in evidence if isinstance(e, str)]
    return [p for p in paths if p.parent == root and p.match(PROBE_TRANSCRIPT_GLOB) and p.exists()]


def needs_attention(report: dict) -> list[dict]:
    return [
        e for e in report["scenarios"] if e.get("verdict") in NEEDS_ATTENTION and not is_manual(e)
    ]


def blocked(report: dict) -> list[dict]:
    """BLOCKED entries that might still be settled, so not manual checks."""
    return [e for e in report["scenarios"] if e.get("verdict") == BLOCKED and not is_manual(e)]


def is_manual(entry: dict) -> bool:
    return entry.get("verdict") == BLOCKED and entry.get(MANUAL) is True


def manual_checks(report: dict) -> list[dict]:
    return [e for e in report["scenarios"] if is_manual(e)]


def manual_check_lines(report: dict, scenarios: list[Scenario]) -> list[str]:
    """The manual checks as a numbered list of what the user does and should
    see, with checks that start the same way (the same device or site) together
    so they can be done in one sitting."""
    text = {s.id: s.text for s in scenarios}
    checks = sorted(
        manual_checks(report),
        key=lambda e: c[0][0].strip().lower() if (c := _check_steps(e)) else "~",
    )
    lines = []
    for n, entry in enumerate(checks, 1):
        title = f"{n}. **{entry['id']}** {_cell(text.get(entry['id'], ''))}"
        if steps := _check_steps(entry):
            lines += [title, *(f"   - {_cell(step)}" for step in steps[0])]
            lines.append(f"   Expected: {_cell(steps[1])}")
        else:
            lines.append(f"{title}: {_cell(entry.get('reason', ''))}")
    return lines


def comment_marker(sha: str) -> str:
    return f"{COMMENT_MARKER_PREFIX}{sha} -->"


def render_markdown(
    report: dict, scenarios: list[Scenario], sha: str, base_url: str, run_dir: Path
) -> str:
    entries = {e["id"]: e for e in report["scenarios"]}
    counts = {v: sum(1 for e in entries.values() if e["verdict"] == v) for v in VERDICTS}
    manual = sum(1 for e in entries.values() if is_manual(e))
    summary = ", ".join(
        f"{n} {v}" + (f" ({manual} manual)" if v == BLOCKED and manual else "")
        for v, n in counts.items()
        if n
    )
    rows = []
    for scenario in scenarios:
        entry = entries[scenario.id]
        detail = entry.get("reason") or entry.get("observed", "")
        verdict = entry["verdict"] + (" (manual)" if is_manual(entry) else "")
        rows.append(
            f"| {scenario.id} | {verdict} | {_cell(scenario.text)} | {_cell(detail)} "
            f"| {_evidence_cell(entry, run_dir)} |"
        )
    manual_list = manual_check_lines(report, scenarios)
    manual_section = (
        "### Manual checks\n\nThe harness couldn't check these, so they need you (on a device, "
        "in a real mailbox). Each says what to do and what you should see:\n\n"
        + "\n".join(manual_list)
        + "\n\n"
        if manual_list
        else ""
    )
    setup = "".join(
        f"- `{run_dir / step['recording']}`: {_cell(step['created'])}\n"
        for step in report.get("setup", [])
    )
    if setup:
        setup = f"Test data the agent created, recorded before the checks:\n\n{setup}\n"
    return (
        f"{comment_marker(sha)}\n"
        f"## Deployed validation — `{sha[:12]}`\n\n"
        f"Validated against {base_url} by ch-6-validate-auto: **{summary}**.\n\n"
        f"{setup}"
        "| Scenario | Verdict | Expected | Observed / reason | Recording or probe |\n"
        "|---|---|---|---|---|\n" + "\n".join(rows) + "\n\n"
        f"{manual_section}"
        f"Recordings and traces are local to the machine that ran the stage, under "
        f"`{run_dir}/`. Review them before marking this PR ready for review.\n"
    )


def _evidence_cell(entry: dict, run_dir: Path) -> str:
    if entry.get(COVERED_BY):
        return "covered by " + ", ".join(map(str, entry[COVERED_BY]))
    if entry.get("method") == PROBE_METHOD:
        transcripts = probe_transcripts(entry, run_dir)
        cell = "probe: " + ", ".join(f"`{p}`" for p in transcripts) if transcripts else "—"
    else:
        recording = entry_dir(entry, run_dir) / recording_name(entry)
        cell = f"`{recording}`" if recording.exists() else "—"
    if carried := entry.get(CARRIED_FROM):
        cell += f" (passed on `{carried}`)"
    return cell


def _cell(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")
