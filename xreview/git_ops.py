"""Git worktree preparation, verification, and controlled commit operations."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess

from .validation import validate_full_sha, validate_relative_repo_path


class GitOperationError(RuntimeError):
    """Base error for Git verification and worktree preparation failures."""


class DirtyWorktreeError(GitOperationError):
    """Raised when unexpected uncommitted or untracked files exist in a worktree."""

    def __init__(self, worktree: Path, status_lines: list[str]) -> None:
        joined = "; ".join(status_lines[:10])
        super().__init__(f"worktree {worktree} is not clean: {joined}")
        self.worktree = worktree
        self.status_lines = status_lines


class HistoryDivergedError(GitOperationError):
    """Raised when commits do not descend from the agreed base/start history."""


class FileListMismatchError(GitOperationError):
    """Raised when actual modified paths differ from developer's declared files."""

    def __init__(self, declared: list[str], actual: list[str]) -> None:
        super().__init__(
            f"modified files {actual} do not match declared files {declared}"
        )
        self.declared = declared
        self.actual = actual


@dataclass(frozen=True)
class PreparedReviewerWorktree:
    worktree: Path
    base_sha: str
    head_sha: str
    previous_sha: str | None
    git_dir: str
    git_common_dir: str


def _run_git(
    worktree: Path,
    args: list[str],
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    cmd = ["git", "-C", str(worktree), *args]
    proc = subprocess.run(cmd, capture_output=True, check=False)
    if check and proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise GitOperationError(
            f"git {' '.join(args)} failed in {worktree} (rc={proc.returncode}): {stderr}"
        )
    return proc


def verify_git_dirs(worktree: Path) -> tuple[str, str]:
    proc = _run_git(
        worktree,
        ["rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],
    )
    lines = [
        line.strip()
        for line in proc.stdout.decode("utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    if len(lines) < 2:
        raise GitOperationError(f"could not resolve git dirs for {worktree}")
    return lines[0], lines[1]


def git_rev_parse(worktree: Path, rev: str = "HEAD") -> str:
    proc = _run_git(worktree, ["rev-parse", "--verify", f"{rev}^{{commit}}"])
    sha = proc.stdout.decode("utf-8", errors="replace").strip()
    return validate_full_sha(sha, f"rev-parse({rev})")


def verify_commit_exists(worktree: Path, sha: str) -> None:
    validate_full_sha(sha, "sha")
    proc = _run_git(worktree, ["cat-file", "-e", f"{sha}^{{commit}}"], check=False)
    if proc.returncode != 0:
        raise GitOperationError(f"commit {sha} does not exist in {worktree}")


def fetch_commit_if_missing(worktree: Path, remote: str, sha: str) -> None:
    validate_full_sha(sha, "sha")
    proc = _run_git(worktree, ["cat-file", "-e", f"{sha}^{{commit}}"], check=False)
    if proc.returncode == 0:
        return
    direct = _run_git(worktree, ["fetch", "--no-tags", remote, sha], check=False)
    if direct.returncode != 0:
        _run_git(worktree, ["fetch", "--prune", remote])
    verify_commit_exists(worktree, sha)


def push_branch_commit(worktree: Path, remote: str, head_sha: str) -> None:
    validate_full_sha(head_sha, "head_sha")
    branch = current_branch_name(worktree)
    if branch is None or branch in ("main", "master"):
        raise GitOperationError(
            f"auto-push requires a dedicated feature branch (current branch: {branch!r})"
        )
    _run_git(worktree, ["push", remote, f"{head_sha}:refs/heads/{branch}"])


def verify_is_ancestor(worktree: Path, ancestor_sha: str, descendant_sha: str) -> None:
    verify_commit_exists(worktree, ancestor_sha)
    verify_commit_exists(worktree, descendant_sha)
    proc = _run_git(
        worktree,
        ["merge-base", "--is-ancestor", ancestor_sha, descendant_sha],
        check=False,
    )
    if proc.returncode != 0:
        raise HistoryDivergedError(
            f"commit {descendant_sha} does not descend from {ancestor_sha}"
        )


def worktree_status_lines(worktree: Path) -> list[str]:
    proc = _run_git(
        worktree,
        ["status", "--porcelain=v1", "--untracked-files=all"],
    )
    text = proc.stdout.decode("utf-8", errors="replace")
    return [line for line in text.splitlines() if line]


def require_clean_worktree(worktree: Path) -> None:
    lines = worktree_status_lines(worktree)
    if lines:
        raise DirtyWorktreeError(worktree, lines)


def current_branch_name(worktree: Path) -> str | None:
    proc = _run_git(
        worktree, ["symbolic-ref", "--quiet", "--short", "HEAD"], check=False
    )
    if proc.returncode != 0:
        return None
    name = proc.stdout.decode("utf-8", errors="replace").strip()
    return name or None


def changed_paths_in_worktree(worktree: Path) -> list[str]:
    proc = _run_git(
        worktree,
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
    )
    entries = proc.stdout.split(b"\x00")
    paths: set[str] = set()
    idx = 0
    while idx < len(entries):
        entry = entries[idx]
        idx += 1
        if not entry:
            continue
        status_xy = entry[:2].decode("utf-8", errors="replace")
        raw_path = entry[3:].decode("utf-8", errors="replace")
        paths.add(validate_relative_repo_path(raw_path))
        if "R" in status_xy or "C" in status_xy:
            if idx < len(entries) and entries[idx]:
                orig_path = entries[idx].decode("utf-8", errors="replace")
                paths.add(validate_relative_repo_path(orig_path))
            idx += 1
    return sorted(paths)


def changed_paths_between_commits(
    worktree: Path, base_sha: str, head_sha: str
) -> list[str]:
    proc = _run_git(
        worktree,
        ["diff", "--name-only", "-z", base_sha, head_sha, "--"],
    )
    paths = {
        validate_relative_repo_path(chunk.decode("utf-8", errors="replace"))
        for chunk in proc.stdout.split(b"\x00")
        if chunk
    }
    return sorted(paths)


def prepare_reviewer_worktree(
    worktree: Path,
    base_sha: str,
    head_sha: str,
    previous_sha: str | None = None,
    git_remote: str | None = None,
) -> PreparedReviewerWorktree:
    git_dir, git_common_dir = verify_git_dirs(worktree)
    require_clean_worktree(worktree)
    if git_remote:
        fetch_commit_if_missing(worktree, git_remote, base_sha)
        fetch_commit_if_missing(worktree, git_remote, head_sha)
        if previous_sha is not None:
            fetch_commit_if_missing(worktree, git_remote, previous_sha)
    verify_is_ancestor(worktree, base_sha, head_sha)
    if previous_sha is not None:
        verify_commit_exists(worktree, previous_sha)
        verify_is_ancestor(worktree, base_sha, previous_sha)

    _run_git(worktree, ["switch", "--detach", head_sha])
    actual_head = git_rev_parse(worktree, "HEAD")
    if actual_head != head_sha:
        raise GitOperationError(
            f"HEAD mismatch after switch: expected {head_sha}, got {actual_head}"
        )
    require_clean_worktree(worktree)

    _run_git(worktree, ["diff", "--quiet", base_sha, head_sha, "--"], check=False)
    if previous_sha is not None:
        _run_git(worktree, ["diff", "--quiet", previous_sha, head_sha, "--"], check=False)

    return PreparedReviewerWorktree(
        worktree=worktree,
        base_sha=base_sha,
        head_sha=head_sha,
        previous_sha=previous_sha,
        git_dir=git_dir,
        git_common_dir=git_common_dir,
    )


def finalize_developer_worktree(
    worktree: Path,
    base_sha: str,
    start_sha: str,
    previous_sha: str | None,
    declared_files: tuple[str, ...],
    auto_commit: bool,
    commit_message: str,
) -> str:
    """Verify developer worktree state and optionally create one commit on a dedicated branch."""
    verify_git_dirs(worktree)
    verify_is_ancestor(worktree, base_sha, start_sha)
    actual_head = git_rev_parse(worktree, "HEAD")
    dirty_paths = changed_paths_in_worktree(worktree)
    declared_sorted = sorted(set(declared_files))

    if not dirty_paths:
        if actual_head != start_sha:
            verify_is_ancestor(worktree, start_sha, actual_head)
            if declared_sorted:
                actual_committed = changed_paths_between_commits(
                    worktree, start_sha, actual_head
                )
                if actual_committed != declared_sorted:
                    raise FileListMismatchError(declared_sorted, actual_committed)
            return actual_head

        # First round on a pre-committed feature branch (initial_head_sha != base_sha).
        if previous_sha is None and actual_head != base_sha:
            if declared_sorted:
                actual_committed = changed_paths_between_commits(
                    worktree, base_sha, actual_head
                )
                if actual_committed != declared_sorted:
                    raise FileListMismatchError(declared_sorted, actual_committed)
            return actual_head

        raise GitOperationError(
            "developer reported ready without new commit or modified files"
        )

    # Worktree has uncommitted modifications.
    if actual_head != start_sha:
        raise DirtyWorktreeError(worktree, worktree_status_lines(worktree))
    if not auto_commit:
        raise DirtyWorktreeError(worktree, worktree_status_lines(worktree))

    branch = current_branch_name(worktree)
    if branch is None or branch in ("main", "master"):
        raise GitOperationError(
            f"auto-commit requires a dedicated feature branch (current branch: {branch!r})"
        )

    if dirty_paths != declared_sorted:
        raise FileListMismatchError(declared_sorted, dirty_paths)

    _run_git(worktree, ["add", "-A", "--", *declared_sorted])
    _run_git(worktree, ["commit", "-m", commit_message])
    require_clean_worktree(worktree)
    new_head = git_rev_parse(worktree, "HEAD")
    verify_is_ancestor(worktree, start_sha, new_head)
    return new_head
