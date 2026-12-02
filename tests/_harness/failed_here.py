"""A clone that fails on this computer, not at the producer.

What git and dvc print for it was captured from real runs (git 2.48.1 and
dvc 3.67.1, macOS; a disk image too small for the clone stood in for a full
disk), with the paths made neutral. The producer whose tree holds a name that
can't be checked out is real, so a test that clones it runs git itself.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from tests._harness.git import _git

#: `git clone` onto a full disk.
GIT_DISK_FULL = (
    "Cloning into '/tmp/dst'...\n"
    "fatal: write error: No space left on device\n"
    "fatal: fetch-pack: invalid index-pack output\n"
)
#: `git clone` from a producer whose own disk is full: git passes the
#: producer's side's words on as `remote:` lines (a pack-objects hook that fails
#: as a full disk does stood in for the full disk).
GIT_REMOTE_DISK_FULL = (
    "Cloning into '/tmp/dst'...\n"
    "error: git upload-pack: git-pack-objects died with error.\n"
    "fatal: git upload-pack: aborting due to possible repository corruption on the remote side.\n"
    "remote: fatal: unable to write pack: No space left on device        \n"
    "remote: aborting due to possible repository corruption on the remote side.\n"
    "fatal: early EOF\n"
    "fatal: fetch-pack: invalid index-pack output\n"
)
#: GitHub turning `git archive --remote` away over https, so the fetcher clones instead.
GITHUB_NO_ARCHIVE = (
    "error: RPC failed; HTTP 422 curl 22 The requested URL returned error: 422\n"
    "fatal: git archive: expected ACK/NAK, got a flush packet\n"
)
#: Why dvc's clone failed: the disk filled, or the producer's tree holds a name git won't write.
DVC_DISK_FULL = "[Errno 28] No space left on device"
DVC_INVALID_PATH = "invalid path 'git~1/x'"


def dvc_clone_failed(repo: str, why: str, *, quoted: bool = True) -> str:
    """`dvc import`'s error when its clone into TMPDIR (here `/tmp`) fails.
    dvc 3.67.1 quotes the URL and the folder; a report from Linux had none."""
    q = "'" if quoted else ""
    return (f"ERROR: failed to import 'data/x.csv' - SCM error: Failed to clone repo "
            f"{q}{repo}{q} to {q}/tmp/tmpa0dvfdildvc-clone{q}: {why}\n")


def producer_holding(root: Path, name: str, leaf: str = "x") -> tuple[Path, str]:
    """A producer whose one commit holds `<name>/<leaf>`, and that commit's SHA.
    A clone downloads it, and the checkout fails on every OS for two names:
    `git~1`, which git refuses everywhere since it is `.git`'s short name on
    Windows ("invalid path", as for a name Windows can't hold, `a:b.docx`),
    and a name longer than any file system takes ("File name too long").
    A surrogate in a name stands for the byte it escapes:
    `caf\\udce9.csv` holds the byte 0xE9, which is not UTF-8."""
    repo = root / "producer"
    repo.mkdir()
    _git(["init", "-q"], cwd=repo)

    def git_in(args: list[str], stdin: str) -> str:
        # Bytes: in text mode Windows writes each "\n" as "\r\n", and mktree keeps the "\r" in the name.
        return subprocess.run(["git", *args], cwd=repo, input=stdin.encode("utf-8", "surrogateescape"), capture_output=True,
                              check=True).stdout.decode().strip()

    blob = git_in(["hash-object", "-w", "--stdin"], "x\n")
    inner = git_in(["mktree"], f"100644 blob {blob}\t{leaf}\n")
    tree = git_in(["mktree"], f"040000 tree {inner}\t{name}\n")
    sha = _git(["commit-tree", tree, "-m", "a name git won't check out"], cwd=repo).strip()
    _git(["update-ref", "HEAD", sha], cwd=repo)
    return repo, sha
