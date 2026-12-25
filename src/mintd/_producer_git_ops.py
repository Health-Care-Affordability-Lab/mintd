"""Producer-fetch subprocess seam.

Only this module shells out to `git` for producer-side operations (fetching
`metadata.json` at a pinned commit). Mirrors the single-seam pattern of
`_dvc_ops.py` and `_registry_git_ops.py`.
"""

from __future__ import annotations

import os
import re
import subprocess

from ._git_invoke import git_env
from .errors import CloneFailedHere, _credentials_out, failed_here_hint
import tarfile
import tempfile
from enum import StrEnum
from io import BytesIO
from pathlib import Path
from typing import Literal, Protocol, overload


class FetchError(Exception):
    """Transport-level failure reaching the producer. Raised by Fetcher."""

    class Reason(StrEnum):
        UNREACHABLE = "unreachable"
        PIN_MISSING = "pin_missing"
        METADATA_MISSING = "metadata_missing"
        PATH_MISSING = "path_missing"

    def __init__(
        self,
        reason: "FetchError.Reason",
        repo: str,
        pin: str,
        detail: str = "",
    ) -> None:
        super().__init__(f"{reason}: repo={_credentials_out(repo)} pin={pin} detail={detail}")
        self.reason = reason
        self.repo = repo
        self.pin = pin
        self.detail = detail

    @classmethod
    def unreachable(cls, repo: str, pin: str, detail: str = "") -> "FetchError":
        return cls(cls.Reason.UNREACHABLE, repo, pin, detail)

    @classmethod
    def pin_missing(cls, repo: str, pin: str, detail: str = "") -> "FetchError":
        return cls(cls.Reason.PIN_MISSING, repo, pin, detail)

    @classmethod
    def metadata_missing(cls, repo: str, pin: str, detail: str = "") -> "FetchError":
        return cls(cls.Reason.METADATA_MISSING, repo, pin, detail)

    @classmethod
    def path_missing(cls, repo: str, pin: str, detail: str = "") -> "FetchError":
        return cls(cls.Reason.PATH_MISSING, repo, pin, detail)


class Fetcher(Protocol):
    """Returns the raw bytes of a file at `pin` for `repo`.

    Implementations raise `FetchError` for transport failures.
    """

    def fetch_path_at(self, repo: str, pin: str, path: str) -> bytes:
        """Return the bytes of `path` in `repo` at `pin`.

        Raises `FetchError` — `PATH_MISSING` for a missing file, `PIN_MISSING`
        for a missing ref, `UNREACHABLE` for transport failures.
        """
        ...

    def fetch_metadata_at(self, repo: str, pin: str) -> bytes: ...

    def fetch_metadata_at_head(self, repo: str) -> tuple[bytes, str]:
        """Resolve HEAD on the remote, fetch metadata at that SHA, return
        `(metadata_bytes, resolved_head_sha)`. The SHA is recorded by the
        consumer (`dvc import --rev <sha>`), so hiding it would force every
        caller to re-resolve.
        """
        ...


# ---------------------------------------------------------------------------
# Stderr classifiers — substring-based mapping from git error text to typed
# FetchError reasons. _classify_path_missing runs *before* _classify_stderr
# so a path-missing error isn't misclassified as a pin-missing one.
# ---------------------------------------------------------------------------


def _classify_path_missing(stderr: str, path: str) -> bool:
    return any(
        token in stderr
        for token in (
            "did not match any",
            f"pathspec '{path}'",
            "exists on disk, but not in",
            "does not exist in",
        )
    )


_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _classify_stderr(stderr: str) -> FetchError.Reason | None:
    # Lowercased: git 2.48 says "couldn't find remote ref", older git
    # "Couldn't"; "not our ref" is an unknown SHA; "not found in upstream" is
    # `git clone --branch` on a branch, tag or SHA the remote lacks. A
    # reachable repo, wrong rev.
    if any(
        token in stderr.lower()
        for token in (
            "could not resolve revision",
            "couldn't find remote ref",
            "unknown revision",
            "not our ref",
            "not found in upstream",
        )
    ):
        return FetchError.Reason.PIN_MISSING
    if any(
        token in stderr
        for token in (
            "Authentication failed",
            "Permission denied",
            "Could not resolve host",
            "unable to access",
            "timed out",
            "Connection refused",
            "Repository not found",  # GitHub, when the account can't see the repo
            "could not read Username",  # no credential came
        )
    ):
        return FetchError.Reason.UNREACHABLE
    return None


class GitArchiveFetcher:
    """Production Fetcher. Tries `git archive --remote`, falls back to a
    shallow clone if the remote rejects `upload-archive` (GitHub disables
    it by default).
    """

    def __init__(self, *, timeout: float = 60.0) -> None:
        self.timeout = timeout

    def fetch_path_at(self, repo: str, pin: str, path: str) -> bytes:
        archive_argv = [
            "git",
            "archive",
            "--format=tar",
            "--remote",
            repo,
            pin,
            "--",  # `path` is a path, never an option such as --output
            path,
        ]
        result = _run(
            archive_argv,
            timeout=self.timeout,
            repo=repo,
            pin=pin,
            binary_stdout=True,
        )

        if result.returncode == 0:
            return _extract_path_bytes(result.stdout, path, repo=repo, pin=pin)

        stderr_text = result.stderr.decode("utf-8", errors="replace")

        if _classify_path_missing(stderr_text, path):
            raise FetchError.path_missing(repo, pin, detail=stderr_text.strip())

        classified = _classify_stderr(stderr_text)
        if classified is not None:
            raise FetchError(classified, repo, pin, detail=stderr_text.strip())

        return self._fallback_clone(repo, pin, path)

    def fetch_metadata_at(self, repo: str, pin: str) -> bytes:
        """Fetch `metadata.json` at `pin`. Thin wrapper over `fetch_path_at`.

        Translates `PATH_MISSING` back to `METADATA_MISSING` so the producer
        contract (and its callers in `producer.py`) is unchanged.
        """
        try:
            return self.fetch_path_at(repo, pin, "metadata.json")
        except FetchError as e:
            if e.reason is FetchError.Reason.PATH_MISSING:
                raise FetchError.metadata_missing(repo, pin, detail=e.detail) from e
            raise

    def fetch_metadata_at_head(self, repo: str) -> tuple[bytes, str]:
        head_sha = _git_ls_remote_head(repo, timeout=self.timeout)
        raw = self.fetch_metadata_at(repo, head_sha)
        return raw, head_sha

    def checkout_at(self, repo: str, pin: str, dest: Path) -> None:
        """Check ``repo``'s tree at ``pin`` out into the empty directory
        ``dest``, one commit deep: the fetch ``_fallback_clone`` makes, checked
        out instead of shown. Raises FetchError."""
        # The whole tree at the pin, not a sparse checkout of the DVC files:
        # the import postcondition calls this only for an import that landed
        # nothing, and `dvc import` has just cloned the full repo anyway.
        for argv in (
            ["git", "clone", "--depth=1", "--filter=blob:none", "--no-checkout", repo, str(dest)],
            ["git", "-C", str(dest), "fetch", "--depth=1", "origin", pin],
            ["git", "-C", str(dest), "checkout", "--quiet", "FETCH_HEAD"],
        ):
            self._run_clone(argv, repo=repo, pin=pin, path="", into=dest)

    def _fallback_clone(self, repo: str, pin: str, path: str) -> bytes:
        with tempfile.TemporaryDirectory() as tmp:
            self._run_clone(["git", "clone", "--depth=1", "--filter=blob:none", "--no-checkout", repo, tmp], repo=repo, pin=pin, path=path, into=tmp)
            self._run_clone(["git", "-C", tmp, "fetch", "--depth=1", "origin", pin], repo=repo, pin=pin, path=path, into=tmp)
            show = _run(
                # The fetched commit, not the pin: a tag behind the clone's one commit gets no ref here, so git
                # couldn't read `<tag>:<path>` ("invalid object name"), and an older release looked unreachable.
                ["git", "-C", tmp, "show", f"FETCH_HEAD:{path}"],
                timeout=self.timeout,
                repo=repo,
                pin=pin,
                binary_stdout=True,
            )
            if show.returncode != 0:
                # git names the commit it read; the user named the pin.
                stderr_text = show.stderr.decode("utf-8", errors="replace").replace("'FETCH_HEAD'", f"'{pin}'")
                if _classify_path_missing(stderr_text, path):
                    raise FetchError.path_missing(repo, pin, detail=stderr_text.strip())
                classified = _classify_stderr(stderr_text)
                if classified is not None:
                    raise FetchError(classified, repo, pin, detail=stderr_text.strip())
                raise FetchError.unreachable(repo, pin, detail=stderr_text.strip())
            if not show.stdout:
                raise FetchError.path_missing(repo, pin, detail="show returned empty")
            return show.stdout

    def _run_clone(self, argv: list[str], *, repo: str, pin: str, path: str, into: str | Path) -> None:
        """Run one step of a clone into the temporary folder ``into``. A step
        that failed on this computer (a full disk, a name git won't check out
        here) raises ``CloneFailedHere``: the producer is not unreachable."""
        result = _run(
            argv,
            timeout=self.timeout,
            repo=repo,
            pin=pin,
            binary_stdout=False,
        )
        if result.returncode != 0:
            stderr_text = result.stderr
            if (here := failed_here_hint(stderr_text, os.path.dirname(into), tmp=True)) is not None:
                raise CloneFailedHere(f"git couldn't write {_credentials_out(repo)} @ {pin} into {into}: {stderr_text.strip()}",
                                      hint=here)
            if _classify_path_missing(stderr_text, path):
                raise FetchError.path_missing(repo, pin, detail=stderr_text.strip())
            classified = _classify_stderr(stderr_text)
            if classified is not None:
                raise FetchError(classified, repo, pin, detail=stderr_text.strip())
            raise FetchError.unreachable(repo, pin, detail=stderr_text.strip())


def _extract_path_bytes(archive_bytes: bytes, path: str, *, repo: str, pin: str) -> bytes:
    try:
        with tarfile.open(fileobj=BytesIO(archive_bytes), mode="r|") as tar:
            for member in tar:
                if member.name != path:
                    continue
                if member.issym() or member.islnk():
                    raise FetchError.path_missing(
                        repo, pin, detail=f"{path} is a symlink/hardlink in archive"
                    )
                handle = tar.extractfile(member)
                if handle is None:
                    raise FetchError.path_missing(repo, pin, detail=f"{path} empty in archive")
                data = handle.read()
                if not data:
                    raise FetchError.path_missing(repo, pin, detail=f"{path} empty in archive")
                return data
    except tarfile.TarError as e:
        raise FetchError.path_missing(repo, pin, detail=f"tar read failed: {e}") from e
    raise FetchError.path_missing(repo, pin, detail=f"{path} missing from archive")


#: A rev git reads as nothing but a rev: not empty, no leading ``-`` (an option
#: to git, and to dvc after ``import --rev``), no ``:`` (``git show
#: <pin>:<path>`` reads what follows it as a path) and no space or control
#: character, which no SHA, tag or branch holds.
_PLAIN_REV = re.compile(r"[^-:\x00-\x20\x7f][^:\x00-\x20\x7f]*")
NOT_A_PLAIN_REV = "it's empty, starts with '-', or holds ':', a space or a control character"


def is_plain_rev(pin: str) -> bool:
    """Whether ``pin`` is a rev git can only read as one (``_PLAIN_REV``)."""
    return _PLAIN_REV.fullmatch(pin) is not None


@overload
def _run(
    argv: list[str],
    *,
    timeout: float,
    repo: str,
    pin: str,
    binary_stdout: Literal[True],
) -> subprocess.CompletedProcess[bytes]: ...


@overload
def _run(
    argv: list[str],
    *,
    timeout: float,
    repo: str,
    pin: str,
    binary_stdout: Literal[False],
) -> subprocess.CompletedProcess[str]: ...


def _run(
    argv: list[str],
    *,
    timeout: float,
    repo: str,
    pin: str,
    binary_stdout: bool,
) -> subprocess.CompletedProcess[bytes] | subprocess.CompletedProcess[str]:
    """The single subprocess chokepoint for this module.

    Translates FileNotFoundError and TimeoutExpired into typed FetchError so
    callers never see raw subprocess exceptions. Every producer git call
    reaches ``repo``, so GitHub access through gh is checked here first.
    Before that, a ``pin`` that isn't a plain rev is refused: it is the
    ``rev_lock`` of a ``.dvc`` file from someone else's project, and git
    takes it as a word of its own (``archive <pin>``, ``fetch origin
    <pin>``), where ``--exec=<cmd>`` or ``--upload-pack=<cmd>`` runs a command.
    An empty one too: ``fetch origin ""`` fetches HEAD, so ``checkout_at``
    would check out HEAD in place of a pin. ``ProducerView.try_at`` asks for
    HEAD with ``""`` without reaching here (``_git_ls_remote_head``).
    """
    from ._registry_git_ops import GitHubAccessMissing, require_github_access  # imports this module lazily too

    if not is_plain_rev(pin):
        raise FetchError.pin_missing(repo, pin, detail=f"{pin!r} isn't a plain rev: {NOT_A_PLAIN_REV}")
    try:
        require_github_access(repo)
    except GitHubAccessMissing as e:  # this seam's own error, so its callers handle it
        raise FetchError.unreachable(repo, pin, detail=str(e)) from e
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=not binary_stdout,
            # git prints a name from the producer's tree as its raw bytes: UTF-8 whatever the
            # locale (cp1252 on Windows), and a byte that isn't UTF-8 as U+FFFD, not a traceback.
            encoding=None if binary_stdout else "utf-8", errors=None if binary_stdout else "replace",
            timeout=timeout,
            env=git_env(),
            check=False,
        )
    except FileNotFoundError as e:
        raise FetchError.unreachable(repo, pin, detail=f"git not installed: {e}") from e
    except subprocess.TimeoutExpired as e:
        subcmd = _git_subcmd(argv)
        raise FetchError.unreachable(
            repo, pin, detail=f"timeout after {timeout}s ({subcmd})"
        ) from e


def _ls_remote(repo: str, *refs: str, timeout: float) -> list[str]:
    """The lines of `git ls-remote --symref <repo> HEAD <refs>`: optionally
    `ref: refs/heads/<name>\\tHEAD`, then `<sha>\\t<ref>` for HEAD and for each
    of ``refs`` the remote has."""
    result = _run(
        ["git", "ls-remote", "--symref", repo, "HEAD", *refs],
        timeout=timeout,
        repo=repo,
        pin="HEAD",
        binary_stdout=False,
    )
    if result.returncode != 0:
        stderr_text = result.stderr
        classified = _classify_stderr(stderr_text)
        if classified is not None:
            raise FetchError(classified, repo, "HEAD", detail=stderr_text.strip())
        raise FetchError.unreachable(repo, "HEAD", detail=stderr_text.strip())
    return result.stdout.splitlines()


def is_side_branch(repo: str, rev: str, *, timeout: float = 60.0) -> bool:
    """Whether ``rev``, as a `.dvc` file records what `dvc import --rev` was
    given, names a branch of ``repo`` other than its default one. Read from
    the producer's refs: `v2`, `2024` or `deadbeef` can each be a tag, a
    branch or a short SHA, and only the refs say which. A name that is also
    a tag is the tag, as git reads it, unless it is spelled `refs/heads/...`.
    A rev that isn't a plain one is no branch. Raises `FetchError`."""
    if not is_plain_rev(rev):
        return False
    name = rev.removeprefix("refs/heads/")
    branch, tag = f"refs/heads/{name}", f"refs/tags/{name}"
    lines = _ls_remote(repo, branch, tag, timeout=timeout)
    # Whole names: an ls-remote pattern also matches the end of a longer ref.
    refs = {line.partition("\t")[2] for line in lines}
    return branch in refs and f"ref: {branch}\tHEAD" not in lines and (name != rev or tag not in refs)


def _git_ls_remote_head(repo: str, *, timeout: float) -> str:
    """Resolve the remote's HEAD to a 40-char SHA.

    Uses `git ls-remote --symref <repo> HEAD`. Output is one or two lines:
    optionally `ref: refs/heads/<name>\\tHEAD` then `<sha>\\tHEAD`. Parse
    defensively — pick the line whose first whitespace-separated token is a
    40-char hex SHA. Empty / malformed stdout (empty repo, no HEAD ref)
    raises `FetchError.pin_missing`.
    """
    for line in _ls_remote(repo, timeout=timeout):
        parts = line.split()
        if not parts:
            continue
        if _SHA_RE.match(parts[0]):
            return parts[0]

    raise FetchError.pin_missing(
        repo, "HEAD", detail="no HEAD ref on remote (empty repo?)"
    )


def _git_subcmd(argv: list[str]) -> str:
    """Return the git subcommand from an argv like ['git', '-C', dir, 'fetch', ...]."""
    skip_next = False
    for token in argv[1:]:
        if skip_next:
            skip_next = False
            continue
        if token == "-C":
            skip_next = True
            continue
        if token.startswith("-"):
            continue
        return token
    return argv[0]
