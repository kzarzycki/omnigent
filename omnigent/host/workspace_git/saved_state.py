"""Whether a workspace holds work that exists nowhere else: uncommitted or unpushed."""

from __future__ import annotations

from pathlib import Path

from omnigent.host.workspace_git.runner import Deadline, GitError, GitProblem, GitRepository

# Below the server's wait for a host read, so Git's own failure is what it hears.
_DEADLINE_S = 15.0


async def read_saved_state(root: Path) -> dict[str, object]:
    """
    Report the working tree's uncommitted changes and HEAD's unpushed commits.

    Both commands always print something, and that output is required: an empty
    answer is an error, never "clean".

    :param root: The workspace directory. The whole repository around it is read.
    :returns: ``{"dirty": bool, "unpushed": bool}``. ``unpushed`` compares with the
        remote-tracking refs on disk; nothing is fetched.
    :raises GitError: When either answer can't be determined, including outside a repository.
    """
    deadline = Deadline(_DEADLINE_S)
    repository = await GitRepository.discover(root, deadline)
    if repository is None:
        raise GitError(GitProblem.FAILED, "The workspace isn't a Git repository")
    # The capped output is enough: one entry past the headers already means dirty.
    status = await repository.run_unchecked(
        [
            "status",
            "--porcelain=v2",
            "--branch",
            "-z",
            "--untracked-files=normal",
            "--ignore-submodules=none",
        ],
        deadline=deadline,
        allow_partial=True,
    )
    if not status.success and not status.overflowed:
        raise GitError(GitProblem.FAILED, "git status failed")
    records = [record for record in status.stdout.split(b"\0") if record]
    if not any(record.startswith(b"# branch.oid ") for record in records):
        raise GitError(GitProblem.FAILED, "git status gave no answer")
    dirty = any(not record.startswith(b"# ") for record in records)
    count = await repository.run(
        ["rev-list", "--count", "HEAD", "--not", "--remotes"], deadline=deadline
    )
    if not count.strip().isdigit():
        raise GitError(GitProblem.FAILED, "git rev-list gave no answer")
    return {"dirty": dirty, "unpushed": int(count) > 0}
