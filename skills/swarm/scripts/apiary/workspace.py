"""Worker workspaces: inherit (shared cwd), share (git worktree), branch (local clone).

share and branch start from the coordinator's working copy as it stands:
staged, unstaged and untracked changes are carried over.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


class WorkspaceError(Exception):
    pass


def _git(args: list[str], cwd: str, input: bytes | None = None, check: bool = True) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, input=input, capture_output=True)
    if check and p.returncode != 0:
        raise WorkspaceError(f"git {' '.join(args)}: {p.stderr.decode(errors='replace').strip()}")
    return p.stdout.decode(errors="replace")


def repo_root(cwd: str) -> str | None:
    try:
        return _git(["rev-parse", "--show-toplevel"], cwd).strip() or None
    except (WorkspaceError, FileNotFoundError, NotADirectoryError):
        return None


def git_common_dir(cwd: str) -> str | None:
    try:
        d = _git(["rev-parse", "--git-common-dir"], cwd).strip()
    except (WorkspaceError, FileNotFoundError):
        return None
    return str((Path(cwd) / d).resolve())


def _carry_changes(src_root: str, dst: str) -> None:
    has_head = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=src_root,
                              capture_output=True).returncode == 0
    if has_head:
        diff = subprocess.run(["git", "diff", "HEAD", "--binary"], cwd=src_root,
                              capture_output=True).stdout
        if diff.strip():
            p = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=dst,
                               input=diff, capture_output=True)
            if p.returncode != 0:
                raise WorkspaceError("could not carry uncommitted changes: "
                                     + p.stderr.decode(errors="replace")[:300])
    untracked = subprocess.run(["git", "ls-files", "--others", "--exclude-standard", "-z"],
                               cwd=src_root, capture_output=True).stdout.split(b"\0")
    for rel in untracked:
        if not rel:
            continue
        rel_s = rel.decode(errors="surrogateescape")
        s, d = Path(src_root) / rel_s, Path(dst) / rel_s
        if s.is_file() or s.is_symlink():
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, d, follow_symlinks=False)


def create(kind: str, cwd: str, dest: Path, branch: str) -> str:
    """Create a share/branch workspace; returns the worker's working directory."""
    root = repo_root(cwd)
    if not root:
        raise WorkspaceError(f"workspace:{kind} needs a git repository; {cwd} is not one. "
                             "Fall back to workspace:inherit with disjoint files.")
    has_head = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=root,
                              capture_output=True).returncode == 0
    if not has_head:
        raise WorkspaceError("the repository has no commits yet; commit once or use inherit")
    rel = os.path.relpath(cwd, root)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if kind == "share":
        _git(["worktree", "add", "-b", branch, str(dest), "HEAD"], root)
    elif kind == "branch":
        _git(["clone", "--quiet", "--local", root, str(dest)], root)
        head = _git(["rev-parse", "HEAD"], root).strip()
        _git(["checkout", "--quiet", "-b", branch, head], str(dest))
    else:
        raise WorkspaceError(f"unknown workspace kind {kind}")
    _carry_changes(root, str(dest))
    return str(dest / rel) if rel != "." else str(dest)


def remove(kind: str, cwd: str, dest: Path, branch: str = "", keep_branch: bool = True) -> str:
    """Delete a share/branch workspace, keeping its branch in the source repository.

    share: `git worktree remove --force`; the branch lives in the main repository.
    branch: the clone's branch is fetched into the source repository first
    (`git fetch <clone> +<branch>:<branch>`), so its commits survive the clone.
    Returns what happened, for the kill result."""
    if not dest.exists():
        return ""
    root = repo_root(cwd) if cwd and Path(cwd).exists() else None
    if kind == "branch" and branch and keep_branch:
        kept = False
        src = _clone_origin(dest) or root
        if src:
            p = subprocess.run(["git", "fetch", "--quiet", str(dest), f"+{branch}:{branch}"], cwd=src,
                               capture_output=True)
            kept = p.returncode == 0
        shutil.rmtree(dest, ignore_errors=True)
        if kept:
            return f"workspace deleted; branch {branch} kept in {src}"
        return f"workspace deleted; branch {branch} could not be kept"
    if kind == "share":
        common = git_common_dir(str(dest))
        if common and Path(common).name == ".git":
            root = str(Path(common).parent)
    if kind == "share" and root:
        p = subprocess.run(["git", "worktree", "remove", "--force", str(dest)], cwd=root,
                           capture_output=True)
        if p.returncode != 0:
            shutil.rmtree(dest, ignore_errors=True)
            subprocess.run(["git", "worktree", "prune"], cwd=root, capture_output=True)
        return f"workspace deleted; branch {branch} kept" if branch else "workspace deleted"
    shutil.rmtree(dest, ignore_errors=True)
    return "workspace deleted"


def _clone_origin(dest: Path) -> str | None:
    """The repository a branch clone was made from (its origin)."""
    try:
        url = _git(["remote", "get-url", "origin"], str(dest)).strip()
    except (WorkspaceError, FileNotFoundError):
        return None
    return url if url and Path(url).is_dir() else None
