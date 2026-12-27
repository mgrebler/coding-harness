"""File I/O helpers: reading/writing spec files and changed-file content."""

import re
import sys
from collections.abc import Callable
from pathlib import Path

from agent_common import git


def read_file(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def write_file(path: Path, content: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def read_optional(path: Path, fallback: str) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else fallback


MEMORY_DIR = Path(".specify/memory")
CONSTITUTION_PATH = MEMORY_DIR / "constitution.md"
_SECTION_HEADING_RE = re.compile(r"(?m)^## +(.+?) *$")


def constitution_excerpt(constitution: str, headings: list[str]) -> str:
    """The preamble and the `##` sections whose heading contains one of
    headings (case-insensitive), with a note naming the sections left out.
    Headings are matched by text because numbering is project-specific. Empty
    headings means the whole constitution."""
    sections = list(_SECTION_HEADING_RE.finditer(constitution))
    if not headings or not sections:
        return constitution
    wanted = [h.lower() for h in headings]
    kept, left_out = [constitution[: sections[0].start()]], []
    for i, section in enumerate(sections):
        end = sections[i + 1].start() if i + 1 < len(sections) else len(constitution)
        if any(w in section[1].lower() for w in wanted):
            kept.append(constitution[section.start() : end])
        else:
            left_out.append(section[1])
    if left_out:
        kept.append(
            f"\n(Sections left out of this prompt: {'; '.join(left_out)}. Read them in "
            f"{CONSTITUTION_PATH} if your work touches one.)\n"
        )
    return "".join(kept)


ASSUMPTIONS_FILENAME = "assumptions.md"
_AMENDMENTS_TO_APPLY_RE = re.compile(r"(?ms)^## Amendments to Apply\s*$(.*?)(?=^## |\Z)")
_NOTHING_RE = re.compile(r"(?i)^[*_]*(none|no open items|nothing pending)\b")


CHEAP_TO_CHANGE = (
    "a setting or environment variable's value, a threshold, limit or timeout, copy, a name, "
    "a default"
)
REDO_IF_CHANGED = (
    "technology, the data model, security, privacy, tenancy, money, irreversible actions, "
    "production"
)
"""What the harness decides itself and records for the end review, and what
it leaves to the user: the user answered most of its questions with "carry
on". The pipeline's agents (driving_agent.ASSUME_CHEAP_CHOICES) and a session
fixing up a stop (fix_up_guidance) get the same lists."""


def fix_up_guidance(spec_dir: Path) -> str:
    """For a Claude Code session fixing things up after a stage stops, printed
    with every stop and escalation."""
    return (
        "If you fix this up in a Claude Code session: decide anything cheap to change later "
        f"yourself ({CHEAP_TO_CHANGE}) and record each choice as a bullet in "
        f"{spec_dir / ASSUMPTIONS_FILENAME}, which is listed for the user to confirm at the "
        f"end of the pipeline. Ask the user only about what would mean redoing work: "
        f"{REDO_IF_CHANGED}, and amendments under Pending Human Approvals."
    )


def amendments_to_apply(plan: str) -> str:
    """The body of plan.md's "## Amendments to Apply" section, or "" when it
    has nothing in it."""
    m = _AMENDMENTS_TO_APPLY_RE.search(plan)
    body = re.sub(r"<!--.*?-->", "", m[1], flags=re.DOTALL).strip() if m else ""
    return "" if _NOTHING_RE.match(body) else body


def with_accepted_amendments(constitution: str, spec_dir: Path) -> str:
    """The constitution as stages after the plan judge by: the plan's
    amendments to apply are in force though a human applies them to
    .specify/memory/ only at the end, and the feature's recorded assumptions are
    for that human to confirm, not for a critic to block on."""
    amendments = amendments_to_apply(read_optional(spec_dir / "plan.md", ""))
    notes = []
    if amendments:
        notes.append(
            f"These amendments from {spec_dir / 'plan.md'} are accepted for this feature; a "
            "human applies them to .specify/memory/ at the end. Where they differ from the "
            f"text above, they apply.\n{amendments}"
        )
    if (spec_dir / ASSUMPTIONS_FILENAME).exists():
        notes.append(
            f"Choices recorded in {spec_dir / ASSUMPTIONS_FILENAME} are for a human to "
            "confirm at the end: disagreeing with one is a non-blocking concern, not a "
            "BLOCKING violation, unless it breaks a rule above."
        )
    if not notes:
        return constitution
    return constitution + "\n\n## Accepted for this feature\n\n" + "\n\n".join(notes) + "\n"


def decisions_to_confirm(spec_dir: Path) -> str:
    """A "## Decisions to confirm" section for the end of the pipeline: what
    the stages assumed (assumptions.md) and the plan's amendments a human still
    has to apply, or "" when there is neither."""
    assumed = [
        line.rstrip()
        for line in read_optional(spec_dir / ASSUMPTIONS_FILENAME, "").splitlines()
        if line.lstrip().startswith(("- ", "* "))
    ]
    amendments = amendments_to_apply(read_optional(spec_dir / "plan.md", ""))
    parts = []
    if assumed:
        parts.append(
            f"Assumed by the pipeline (change any in place; {spec_dir / ASSUMPTIONS_FILENAME}):\n"
            + "\n".join(assumed)
        )
    if amendments:
        parts.append(f"To apply to .specify/memory/ after review (plan.md):\n{amendments}")
    return "## Decisions to confirm\n\n" + "\n\n".join(parts) + "\n" if parts else ""


def read_memory(name: str) -> str:
    """An optional .specify/memory/<name>.md document, or a placeholder saying
    it wasn't found."""
    return read_optional(MEMORY_DIR / f"{name}.md", f"({name}.md not found)")


def read_required(owner: str, *paths: Path) -> list[str]:
    """The contents of paths, exiting via require_files if any is missing."""
    require_files(owner, *paths)
    return [read_file(p) for p in paths]


def feature_constitution(spec_dir: Path) -> str:
    """constitution.md as the stages after the plan see it for this feature."""
    return with_accepted_amendments(read_file(CONSTITUTION_PATH), spec_dir)


def read_feature_files(owner: str, spec_dir: Path, *names: str) -> list[str]:
    """feature_constitution, then spec_dir's named files, exiting via
    require_files if any is missing."""
    require_files(owner, CONSTITUTION_PATH, *(spec_dir / n for n in names))
    return [feature_constitution(spec_dir), *(read_file(spec_dir / n) for n in names)]


def require_files(name: str, *paths: Path) -> None:
    """Exit(1) with a standard error message if any of paths is missing. Used by standalone critic scripts."""
    for p in paths:
        if not p.exists():
            print(f"[{name}] ERROR: required file not found: {p}", flush=True)
            sys.exit(1)


def require_spec_files(log_fn, spec_dir: Path, *filenames: str) -> None:
    """Exit(1) via log_fn if any of filenames is missing from spec_dir. Used by *-auto.py preflight checks."""
    for f in filenames:
        if not (spec_dir / f).exists():
            log_fn(f"ERROR: {spec_dir}/{f} not found. Cannot proceed.")
            sys.exit(1)


_PLAN_SIBLINGS = ("research.md", "data-model.md", "quickstart.md")


def read_plan_bundle(spec_dir: Path) -> str:
    """plan.md followed by its sibling plan artifacts. plan.md routinely defers
    detail to them ("see research.md §4"), so a critic shown plan.md alone
    reports gaps those files already answer (specs/006's local critics did)."""
    parts = [read_file(spec_dir / "plan.md")]
    for name in _PLAN_SIBLINGS:
        path = spec_dir / name
        if path.exists():
            parts.append(f"--- {name} (sibling plan artifact) ---\n{read_file(path)}")
    return "\n\n".join(parts)


def read_changed_source_files(changed_files: list[str]) -> str:
    """Read the contents of changed_files, skipping specs/ paths and critic result files."""
    content_parts = []
    for path_str in changed_files:
        if path_str.startswith("specs/") or "-result-" in path_str:
            continue
        p = Path(path_str)
        if not p.exists():
            continue
        try:
            content_parts.append(f"--- {path_str} ---\n{p.read_text(encoding='utf-8')}")
        except Exception:
            content_parts.append(f"--- {path_str} --- (could not read)")
    return "\n\n".join(content_parts) if content_parts else "(no changed files found)"


class NoChangedFilesError(Exception):
    """read_changed_files matched nothing — a critic given this input would
    review an empty diff and PASS it (specs/082: all four test-stage critics
    passed on "no test files were changed")."""


def _under_dir(path: str, directory: str) -> bool:
    """Prefix match, where a `<placeholder>` or `*` segment (sprognoggin's
    constitution names `packages/<package>/tests/`) matches any one segment."""
    if "<" not in directory and "*" not in directory:
        return path.startswith(directory)
    segment = re.sub(r"<[^>/]*>|\\\*", "[^/]+", re.escape(directory))
    return re.match(segment, path) is not None


def read_changed_files(
    changed_files: list[str],
    dirs: tuple[str, ...],
    extra_match: Callable[[str], bool] | None = None,
    diff_only: bool = False,
) -> str:
    """Read files in changed_files that start with any prefix in dirs, or
    (when extra_match is given) satisfy extra_match — a safety net for a
    changed file outside every resolved dir that still looks like a match by
    some other signal (e.g. project_conventions.looks_like_test_file), so a
    directory resolution gap doesn't silently drop it from the result. See
    FOLLOWUP_HARNESS.md Bug 2. diff_only shows a file that already existed on
    main as its branch diff rather than in full — a prompt-size reduction for
    features that touch many large existing files (specs/084, a rename).
    Raises NoChangedFilesError if nothing matches."""
    sections = []
    for path_str in changed_files:
        if not any(_under_dir(path_str, d) for d in dirs) and not (
            extra_match and extra_match(path_str)
        ):
            continue
        p = Path(path_str)
        if not p.exists():
            continue
        diff = git.branch_diff(path_str) if diff_only else None
        if diff is not None:
            sections.append(f"--- {path_str} (diff against main) ---\n{diff}")
            continue
        try:
            content = p.read_text(encoding="utf-8")
            sections.append(f"--- {path_str} ---\n{content}")
        except Exception:
            sections.append(f"--- {path_str} --- (could not read)")
    if not sections:
        raise NoChangedFilesError(
            f"no changed files under {', '.join(dirs) or '(no resolved dirs)'} — check the "
            "'Test file location' bullets in constitution.md"
        )
    return "\n\n".join(sections)


def read_directory_tree(root: Path) -> dict[str, str]:
    """Read all files under root recursively, keyed by path relative to root (posix-style,
    sorted). Returns {} if root doesn't exist (e.g. docs/ not yet created)."""
    if not root.exists():
        return {}
    tree: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            try:
                tree[rel] = p.read_text(encoding="utf-8")
            except Exception:
                tree[rel] = "(could not read)"
    return tree


def format_directory_outline(
    tree: dict[str, str], full_text: set[str], empty_message: str = "(no files)"
) -> str:
    """Like format_directory_tree, but only paths in full_text keep their content;
    every other file is reduced to its markdown headings — enough for a critic to
    see what is documented where without inlining the whole tree."""
    if not tree:
        return empty_message
    sections = []
    for path, content in tree.items():
        if path in full_text:
            sections.append(f"--- {path} ---\n{content}")
        else:
            headings = [line for line in content.splitlines() if line.startswith("#")]
            sections.append(f"--- {path} (headings only) ---\n" + "\n".join(headings))
    return "\n\n".join(sections)


# The whole docs/ tree is what pushed 12 of 19 live-run plan prompts to
# 104k-147k tokens (sprognoggin's docs/ alone was ~87k). Level 1 keeps full text
# only for docs files the critic's artifacts cite and reduces the rest to
# headings; level 2 is headings only.
DOCS_REDUCTION_LEVELS = 2


def format_docs(tree: dict[str, str], cited_in: str, level: int) -> str:
    empty = "(docs/ not yet created)"
    if level == 0:
        return format_directory_tree(tree, empty)
    cited = {path for path in tree if level == 1 and f"docs/{path}" in cited_in}
    return format_directory_outline(tree, cited, empty)


def format_directory_tree(tree: dict[str, str], empty_message: str = "(no files)") -> str:
    """Format a {relative_path: content} mapping (from read_directory_tree) into a
    prompt-ready block of --- path --- sections."""
    if not tree:
        return empty_message
    return "\n\n".join(f"--- {path} ---\n{content}" for path, content in tree.items())
