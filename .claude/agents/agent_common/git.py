"""Git helpers: branch/feature resolution, changed-file listing, and auto-commit delegation."""

import shutil
import subprocess
import sys
from pathlib import Path


def bash_executable() -> str:
    """The bash to run harness shell scripts with. On Windows a bare "bash" is
    resolved by CreateProcess, which searches System32 before PATH and so starts
    WSL's bash.exe launcher — failing outright ("Bash/Service/E_UNEXPECTED")
    when WSL isn't set up. Use Git for Windows' bash, found beside git itself
    (Git\\cmd\\git.exe or Git\\mingw64\\bin\\git.exe → Git\\bin\\bash.exe)."""
    if sys.platform != "win32":
        return "bash"
    git_exe = shutil.which("git")
    if git_exe:
        for root in Path(git_exe).resolve().parents[:3]:
            candidate = root / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
    return "bash"


def get_feature_from_branch(agent_name: str) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, check=True
    )
    branch = result.stdout.strip()
    if branch == "main":
        print(f"[{agent_name}] ERROR: Must be on a feature branch. Currently on main.")
        sys.exit(1)
    return branch


def head_commit() -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def uncommitted_diff(path: str) -> str:
    """`git diff HEAD -- path`: tracked changes since the last commit. Untracked
    new files are left out — they have no committed version to diff against."""
    result = subprocess.run(["git", "diff", "HEAD", "--", path], capture_output=True, text=True)
    return result.stdout


def dirty_files() -> list[str]:
    """Return every currently dirty path — staged, unstaged, or untracked —
    via `git status --porcelain`. Used to snapshot a baseline before a stage
    does any work, so that stage's final auto-commit can tell its own new
    changes apart from pre-existing drift that was already sitting dirty in
    the working tree for unrelated reasons. See FOLLOWUP_HARNESS.md Bug 4."""
    result = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True)
    paths = []
    for line in result.stdout.splitlines():
        path = line[3:]
        if " -> " in path:  # rename: "old -> new"
            path = path.split(" -> ", 1)[1]
        paths.append(path.strip('"'))
    return paths


def run_auto_commit(event: str, agent_name: str, exclude: list[str] | None = None) -> bool:
    """Delegate commit to the speckit-git-commit script for the given event.
    Returns False if the script failed (e.g. a pre-commit hook rejected the
    commit) — a skipped or empty commit is still a success.

    exclude (optional): paths to leave out of this commit — typically a
    baseline of files that were already dirty before the current stage
    started touching anything, so unrelated pre-existing drift doesn't get
    silently swept into this feature's commit history alongside its actual
    changes. See FOLLOWUP_HARNESS.md Bug 4."""
    script = Path(".specify/extensions/git/scripts/bash/auto-commit.sh")
    if not script.exists():
        print(f"[{agent_name}] Warning: auto-commit.sh not found; skipping commit.", flush=True)
        return True
    # as_posix: on Windows str() gives backslashes, which bash strips as escapes
    # (".specifyextensionsgitscriptsbashauto-commit.sh: No such file").
    cmd = [bash_executable(), script.as_posix(), event]
    if exclude:
        for path in exclude:
            print(
                f"[{agent_name}] Note: leaving pre-existing dirty path out of this commit "
                f"(it was already dirty before this stage started): {path}",
                flush=True,
            )
        cmd.append("--exclude")
        cmd.extend(exclude)
    return subprocess.run(cmd, check=False).returncode == 0


def resolve_base_ref(base_branch: str = "main") -> str:
    """Best-effort fetch origin/<base_branch> and return the freshest ref
    to diff/merge-base against for "what changed on this branch" checks —
    'origin/<base_branch>' when fetchable/resolvable, else local
    <base_branch>. A stale local main (never fetched/fast-forwarded)
    otherwise silently widens a diff against it with commits merged
    upstream but not yet pulled locally. The fetch is best-effort — an
    offline environment or a repo without an 'origin' remote falls through
    to base_branch unchanged rather than raising."""
    subprocess.run(["git", "fetch", "origin", base_branch], capture_output=True, text=True)
    origin_ref = f"origin/{base_branch}"
    return origin_ref if _ref_exists(origin_ref) else base_branch


def _ref_exists(ref: str) -> bool:
    return (
        subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", ref], capture_output=True, text=True
        ).returncode
        == 0
    )


def branch_diff(path: str) -> str | None:
    """This branch's diff for one file against main, or None if the file is new
    on this branch (its full content is then the change)."""
    base_ref = resolve_base_ref()
    exists_at_base = (
        subprocess.run(
            ["git", "cat-file", "-e", f"{base_ref}:{path}"], capture_output=True
        ).returncode
        == 0
    )
    if not exists_at_base:
        return None
    result = subprocess.run(
        ["git", "diff", _merge_base(base_ref), "--", path], capture_output=True, text=True
    )
    return result.stdout


def branch_changes(*args: str) -> str:
    """`git diff <args>` of this branch's commits against its merge-base with main."""
    result = subprocess.run(
        ["git", "diff", _merge_base(resolve_base_ref()), "HEAD", *args],
        capture_output=True,
        text=True,
    )
    return result.stdout


def branch_base() -> str:
    """The commit this branch forked from main."""
    return _merge_base(resolve_base_ref())


def _merge_base(base_ref: str) -> str:
    result = subprocess.run(["git", "merge-base", base_ref, "HEAD"], capture_output=True, text=True)
    return result.stdout.strip() or base_ref


def get_changed_files() -> list[str]:
    """Every path this branch changed relative to its merge-base with main —
    committed, uncommitted, or untracked. Committed-only left both local test
    critics with "nothing to review" whenever the test agent hadn't committed
    yet (specs/014, 016, 021, 086, 087: 22 lost critic runs)."""
    base = _merge_base(resolve_base_ref())
    tracked = subprocess.run(
        ["git", "diff", base, "--name-only"], capture_output=True, text=True
    ).stdout
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"], capture_output=True, text=True
    ).stdout
    paths = (f.strip() for f in (tracked + untracked).splitlines())
    return list(dict.fromkeys(p for p in paths if p))
