"""Tests for `GitArchiveFetcher` — error mapping via mocked `subprocess.run`."""

from __future__ import annotations

import io
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any, Callable, TypeVar

import pytest

from tests._harness.access import REAL_RUN, answer_access_check, is_access_check
from tests._harness.failed_here import GIT_DISK_FULL, GITHUB_NO_ARCHIVE, producer_holding

from mintd._producer_git_ops import FetchError, GitArchiveFetcher

REPO = "https://github.com/example-org/demo_map"
PIN = "a" * 40


def _make_tar_with_metadata(content: bytes = b'{"schema_version":"2.0"}') -> bytes:
    return _make_tar_with_path("metadata.json", content)


def _make_tar_with_path(path: str, content: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name=path)
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _make_empty_tar() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w"):
        pass
    return buf.getvalue()


def _make_symlink_tar() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name="metadata.json")
        info.type = tarfile.SYMTYPE
        info.linkname = "elsewhere.json"
        tar.addfile(info)
    return buf.getvalue()


class _Dispatcher:
    """Mock for `subprocess.run`. Routes by the first of `archive`, `clone`,
    `fetch` and `show` in the call, and respects the `text=` kwarg per the
    real subprocess contract. The access check's commands get the hermetic
    gh's and git's answers. Nothing runs for real: a call the plan doesn't
    name raises at once, naming it.
    """

    def __init__(self, plan: dict[str, dict[str, Any]]) -> None:
        self.plan = plan
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> Any:
        if is_access_check(argv):
            return answer_access_check(argv)
        self.calls.append(argv)
        subcmd = self._subcmd_for(argv)
        spec = self.plan.get(subcmd)
        if spec is None:
            raise AssertionError(f"unexpected subcommand: {subcmd} (argv={argv})")
        if "raise" in spec:
            raise spec["raise"]
        text = kwargs.get("text", True)
        stdout = spec.get("stdout", b"" if not text else "")
        stderr = spec.get("stderr", b"" if not text else "")
        if text:
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
        else:
            if isinstance(stdout, str):
                stdout = stdout.encode("utf-8")
            if isinstance(stderr, str):
                stderr = stderr.encode("utf-8")
        return subprocess.CompletedProcess(
            args=argv,
            returncode=spec.get("returncode", 0),
            stdout=stdout,
            stderr=stderr,
        )

    @staticmethod
    def _subcmd_for(argv: list[str]) -> str:
        for token in argv[1:]:
            if token in {"archive", "clone", "fetch", "show"}:
                return token
        return argv[0]

    def count(self, subcmd: str) -> int:
        return sum(1 for argv in self.calls if self._subcmd_for(argv) == subcmd)


_Run = TypeVar("_Run", bound=Callable[..., Any])


def _install(monkeypatch: pytest.MonkeyPatch, run: _Run) -> _Run:
    monkeypatch.setattr("mintd._producer_git_ops.subprocess.run", run)
    return run


def test_the_canned_access_answers_are_what_the_hermetic_gh_and_git_print(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """`_Dispatcher` answers the access check's commands in place of the gh
    and git conftest sets up. Each command the check runs on REPO, run for
    real, prints the same, so the answers can't drift from conftest's token,
    hosts or helper. Mutation: change the canned token or drop a host -> red."""
    from mintd._git_invoke import git_env
    from mintd._registry_git_ops import require_github_access

    asked: list[list[str]] = []

    def record(argv: list[str], **kwargs: Any) -> Any:
        asked.append(argv)
        return answer_access_check(argv)

    _install(monkeypatch, record)
    require_github_access(REPO)
    assert len(asked) == 3, asked  # the URL git uses, gh's token, git's credential helpers
    for argv in asked:
        real = REAL_RUN(argv, capture_output=True, text=True, env=git_env(), cwd=tmp_path, check=False)
        assert (real.returncode, real.stdout) == (0, answer_access_check(argv).stdout), argv


def test_git_archive_argv_includes_format_tar(monkeypatch: pytest.MonkeyPatch) -> None:
    d = _install(
        monkeypatch,
        _Dispatcher({"archive": {"returncode": 0, "stdout": _make_tar_with_metadata()}}),
    )

    GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert d.calls[0] == [
        "git",
        "archive",
        "--format=tar",
        "--remote",
        REPO,
        PIN,
        "--",
        "metadata.json",
    ]


def test_git_archive_happy_path_returns_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    content = b'{"schema_version":"2.0","project":{}}'
    _install(
        monkeypatch,
        _Dispatcher({"archive": {"returncode": 0, "stdout": _make_tar_with_metadata(content)}}),
    )

    result = GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert result == content


def test_git_archive_empty_tar_maps_to_metadata_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(
        monkeypatch,
        _Dispatcher({"archive": {"returncode": 0, "stdout": _make_empty_tar()}}),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.METADATA_MISSING


def test_git_archive_symlink_member_maps_to_metadata_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(
        monkeypatch,
        _Dispatcher({"archive": {"returncode": 0, "stdout": _make_symlink_tar()}}),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.METADATA_MISSING
    assert "symlink" in ei.value.detail or "hardlink" in ei.value.detail


def test_git_archive_did_not_match_any_maps_to_metadata_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {
                    "returncode": 128,
                    "stderr": b"fatal: pathspec 'metadata.json' did not match any files",
                },
            }
        ),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.METADATA_MISSING
    assert d.count("clone") == 0
    assert d.count("fetch") == 0
    assert d.count("show") == 0


def test_git_archive_recognizable_network_error_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {
                    "returncode": 128,
                    "stderr": b"fatal: unable to access 'x': Could not resolve host: github.com",
                },
            }
        ),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.UNREACHABLE
    assert d.count("clone") == 0
    assert d.count("fetch") == 0
    assert d.count("show") == 0


def test_git_archive_recognizable_pin_error_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {
                    "returncode": 128,
                    "stderr": b"fatal: bad revision unknown revision abc",
                },
            }
        ),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.PIN_MISSING
    assert d.count("clone") == 0


def test_git_archive_unsupported_falls_back_to_clone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    show_bytes = b'{"schema_version":"2.0","project":{}}'
    d = _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {
                    "returncode": 128,
                    "stderr": b"fatal: Operation not supported by server",
                },
                "clone": {"returncode": 0, "stdout": "", "stderr": ""},
                "fetch": {"returncode": 0, "stdout": "", "stderr": ""},
                "show": {"returncode": 0, "stdout": show_bytes},
            }
        ),
    )

    result = GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert result == show_bytes
    subcmds = [d._subcmd_for(c) for c in d.calls]
    assert subcmds == ["archive", "clone", "fetch", "show"]


def test_git_archive_ambiguous_falls_back_to_clone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    show_bytes = b'{"schema_version":"2.0","project":{}}'
    d = _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {"returncode": 128, "stderr": b"weird non-matching error"},
                "clone": {"returncode": 0},
                "fetch": {"returncode": 0},
                "show": {"returncode": 0, "stdout": show_bytes},
            }
        ),
    )

    assert GitArchiveFetcher().fetch_metadata_at(REPO, PIN) == show_bytes
    assert d.count("clone") == 1


def test_clone_fails_auth_maps_to_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {"returncode": 128, "stderr": b"Operation not supported"},
                "clone": {"returncode": 128, "stderr": "fatal: Authentication failed"},
            }
        ),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.UNREACHABLE


def test_fetch_fails_pin_missing_maps_to_pin_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {"returncode": 128, "stderr": b"Operation not supported"},
                "clone": {"returncode": 0},
                "fetch": {
                    "returncode": 128,
                    "stderr": "fatal: Couldn't find remote ref abc",
                },
            }
        ),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.PIN_MISSING


@pytest.mark.parametrize("stderr", [
    "fatal: couldn't find remote ref v9",  # git 2.48 prints it lowercase
    "fatal: remote error: upload-pack: not our ref 0000000000000000000000000000000000000000",
])
def test_a_rev_the_reachable_producer_lacks_is_pin_missing(
    monkeypatch: pytest.MonkeyPatch, stderr: str,
) -> None:
    """Not `unreachable`, which would send the user to check the network.
    Mutation: match case-sensitively, or drop "not our ref" -> red."""
    _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {"returncode": 128, "stderr": b"Operation not supported"},
                "clone": {"returncode": 0},
                "fetch": {"returncode": 128, "stderr": stderr},
            }
        ),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.PIN_MISSING


def test_show_path_missing_maps_to_metadata_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {"returncode": 128, "stderr": b"Operation not supported"},
                "clone": {"returncode": 0},
                "fetch": {"returncode": 0},
                "show": {
                    "returncode": 128,
                    "stderr": b"fatal: path 'metadata.json' does not exist in 'abc'",
                },
            }
        ),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.METADATA_MISSING


def test_show_empty_stdout_maps_to_metadata_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {"returncode": 128, "stderr": b"Operation not supported"},
                "clone": {"returncode": 0},
                "fetch": {"returncode": 0},
                "show": {"returncode": 0, "stdout": b""},
            }
        ),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.METADATA_MISSING


def test_git_not_installed_maps_to_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """The GitHub-access check runs git first, so it is what finds git missing,
    and its hint says so."""
    from mintd.errors import unreachable_repo_hint

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError("git")

    monkeypatch.setattr("mintd._producer_git_ops.subprocess.run", boom)

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.UNREACHABLE
    assert unreachable_repo_hint(REPO) == "git isn't installed, and mintd runs git: install it"


def _timeout_raiser_for(target_subcmd: str, dispatcher: _Dispatcher) -> Callable[..., Any]:
    """Wrap a dispatcher so the first call matching `target_subcmd` raises TimeoutExpired."""

    def wrapper(argv: list[str], **kwargs: Any) -> Any:
        subcmd = dispatcher._subcmd_for(argv)
        if subcmd == target_subcmd:
            dispatcher.calls.append(argv)
            raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout", 60))
        return dispatcher(argv, **kwargs)

    return wrapper


def test_timeout_in_archive_maps_to_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    d = _Dispatcher({})
    monkeypatch.setattr(
        "mintd._producer_git_ops.subprocess.run", _timeout_raiser_for("archive", d)
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.UNREACHABLE
    assert "timeout" in ei.value.detail
    assert "archive" in ei.value.detail
    assert d.count("clone") == 0


def test_timeout_in_fallback_clone_maps_to_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = _Dispatcher(
        {
            "archive": {"returncode": 128, "stderr": b"Operation not supported"},
        }
    )
    monkeypatch.setattr(
        "mintd._producer_git_ops.subprocess.run", _timeout_raiser_for("clone", d)
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.UNREACHABLE
    assert "clone" in ei.value.detail
    assert d.count("fetch") == 0
    assert d.count("show") == 0


def test_a_path_missing_at_the_pin_names_the_pin(tmp_path: Path) -> None:
    """The clone reads FETCH_HEAD, but the message names the pin the user gave, as before. Mutation: keep git's
    stderr as it is -> "does not exist in 'FETCH_HEAD'", red."""
    from tests._harness.git import _git

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q"], cwd=repo)
    (repo / "a.txt").write_text("old")
    _git(["add", "a.txt"], cwd=repo)
    _git(["commit", "-q", "-m", "old"], cwd=repo)
    _git(["tag", "v1.0.0"], cwd=repo)
    (repo / "b.txt").write_text("new")
    _git(["add", "b.txt"], cwd=repo)
    _git(["commit", "-q", "-m", "new"], cwd=repo)

    with pytest.raises(FetchError) as raised:
        GitArchiveFetcher()._fallback_clone(repo.as_uri(), "v1.0.0", "b.txt")

    assert raised.value.reason == FetchError.Reason.PATH_MISSING
    assert "does not exist in 'v1.0.0'" in raised.value.detail and "FETCH_HEAD" not in raised.value.detail


@pytest.mark.parametrize("tag", [[], ["-a", "-m", "v1.0.0"]], ids=["lightweight", "annotated"])
def test_the_fallback_clone_reads_a_tag_behind_head(tmp_path: Path, tag: list[str]) -> None:
    """GitHub refuses `git archive --remote`, so an import reads through this clone. Its one commit is HEAD, and the
    tag fetched after it gets no ref, so an older release read as unreachable ("invalid object name 'v1.0.0'").
    Over file://, so --depth=1 holds as it does for GitHub. Mutation: show `<pin>:<path>` -> unreachable, red."""
    from tests._harness.git import _git

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q"], cwd=repo)
    (repo / "a.txt").write_text("old")
    _git(["add", "a.txt"], cwd=repo)
    _git(["commit", "-q", "-m", "old"], cwd=repo)
    _git(["tag", *tag, "v1.0.0"], cwd=repo)
    (repo / "a.txt").write_text("new")
    _git(["commit", "-q", "-am", "new"], cwd=repo)

    assert GitArchiveFetcher()._fallback_clone(repo.as_uri(), "v1.0.0", "a.txt") == b"old"


def test_timeout_in_fallback_fetch_maps_to_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = _Dispatcher(
        {
            "archive": {"returncode": 128, "stderr": b"Operation not supported"},
            "clone": {"returncode": 0},
        }
    )
    monkeypatch.setattr(
        "mintd._producer_git_ops.subprocess.run", _timeout_raiser_for("fetch", d)
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.UNREACHABLE
    assert "fetch" in ei.value.detail
    assert d.count("show") == 0


def test_timeout_in_fallback_show_maps_to_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = _Dispatcher(
        {
            "archive": {"returncode": 128, "stderr": b"Operation not supported"},
            "clone": {"returncode": 0},
            "fetch": {"returncode": 0},
        }
    )
    monkeypatch.setattr(
        "mintd._producer_git_ops.subprocess.run", _timeout_raiser_for("show", d)
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.UNREACHABLE
    assert "show" in ei.value.detail


def test_stderr_bytes_decoded_safely(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {
                    "returncode": 128,
                    "stderr": b"\xff\xfe noise unknown revision \xff",
                },
            }
        ),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.PIN_MISSING


def test_single_subprocess_call_site() -> None:
    text = Path("src/mintd/_producer_git_ops.py").read_text(encoding="utf-8")
    assert text.count("subprocess.run(") == 1


# --------------------------------------------------------------------------- #
# fetch_path_at — the generalized fetch behind fetch_metadata_at
# --------------------------------------------------------------------------- #

SCHEMA_PATH = "schemas/v1/schema.json"


def test_fetch_path_at_argv_uses_given_path(monkeypatch: pytest.MonkeyPatch) -> None:
    content = b'{"files":[]}'
    d = _install(
        monkeypatch,
        _Dispatcher(
            {"archive": {"returncode": 0, "stdout": _make_tar_with_path(SCHEMA_PATH, content)}}
        ),
    )

    result = GitArchiveFetcher().fetch_path_at(REPO, PIN, SCHEMA_PATH)

    assert result == content
    assert d.calls[0] == [
        "git",
        "archive",
        "--format=tar",
        "--remote",
        REPO,
        PIN,
        "--",
        SCHEMA_PATH,
    ]


def test_fetch_path_at_never_reads_the_path_as_an_option(tmp_path: Path) -> None:
    """A path that looks like an option reaches git after `--`, so git treats it
    as a path. Without that, `--output=<file>` makes `git archive` overwrite a
    file on the machine that fetches (a catalog builder reads paths from
    metadata it does not own).

    It fails as a missing path, so the archive ran: an access check that refuses
    fails the fetch too, before git runs.

    Mutations: drop the `--` from the archive argv, or have the access check refuse -> red.
    """
    from tests._harness.git import _git

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q"], cwd=repo)
    (repo / "a.txt").write_text("a")
    _git(["add", "a.txt"], cwd=repo)
    _git(["commit", "-q", "-m", "a"], cwd=repo)
    victim = tmp_path / "victim"

    with pytest.raises(FetchError) as exc:
        GitArchiveFetcher().fetch_path_at(str(repo), "HEAD", f"--output={victim}")

    assert exc.value.reason == FetchError.Reason.PATH_MISSING, exc.value
    assert not victim.exists()


def test_fetch_path_at_missing_path_maps_to_path_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {
                    "returncode": 128,
                    "stderr": f"fatal: pathspec '{SCHEMA_PATH}' did not match any files".encode(),
                },
            }
        ),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_path_at(REPO, PIN, SCHEMA_PATH)

    assert ei.value.reason == FetchError.Reason.PATH_MISSING
    assert d.count("clone") == 0


def test_fetch_path_at_missing_ref_maps_to_pin_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {
                    "returncode": 128,
                    "stderr": b"fatal: bad revision unknown revision abc",
                },
            }
        ),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_path_at(REPO, PIN, SCHEMA_PATH)

    assert ei.value.reason == FetchError.Reason.PIN_MISSING


def test_fetch_path_at_falls_back_to_clone_for_subpath(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    show_bytes = b'{"files":[{"filename":"a.csv"}]}'
    d = _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {"returncode": 128, "stderr": b"Operation not supported by server"},
                "clone": {"returncode": 0},
                "fetch": {"returncode": 0},
                "show": {"returncode": 0, "stdout": show_bytes},
            }
        ),
    )

    result = GitArchiveFetcher().fetch_path_at(REPO, PIN, SCHEMA_PATH)

    assert result == show_bytes
    fetch_call = next(c for c in d.calls if d._subcmd_for(c) == "fetch")
    show_call = next(c for c in d.calls if d._subcmd_for(c) == "show")
    assert fetch_call[-1] == PIN and show_call[-1] == f"FETCH_HEAD:{SCHEMA_PATH}"  # the pin's commit, by the fetch


def test_fetch_path_at_clone_show_missing_path_maps_to_path_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {"returncode": 128, "stderr": b"Operation not supported"},
                "clone": {"returncode": 0},
                "fetch": {"returncode": 0},
                "show": {
                    "returncode": 128,
                    "stderr": f"fatal: path '{SCHEMA_PATH}' does not exist in '{PIN}'".encode(),
                },
            }
        ),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_path_at(REPO, PIN, SCHEMA_PATH)

    assert ei.value.reason == FetchError.Reason.PATH_MISSING


def test_fetch_metadata_at_translates_path_missing_to_metadata_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(
        monkeypatch,
        _Dispatcher(
            {
                "archive": {
                    "returncode": 128,
                    "stderr": b"fatal: pathspec 'metadata.json' did not match any files",
                },
            }
        ),
    )

    with pytest.raises(FetchError) as ei:
        GitArchiveFetcher().fetch_metadata_at(REPO, PIN)

    assert ei.value.reason == FetchError.Reason.METADATA_MISSING


# --- a value git would read as an option -----------------------------------


def record_git_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A git first on PATH that appends each call's words to the file it
    returns, then runs the real git: a test reads it to see what git was handed."""
    real, shim, calls = shutil.which("git") or "git", tmp_path / "git-shim", tmp_path / "git-calls"
    shim.mkdir()
    (shim / "git").write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {shlex.quote(str(calls))}\nexec {shlex.quote(real)} "$@"\n')
    (shim / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    calls.touch()
    return calls


def _committed_repo(tmp_path: Path) -> Path:
    """A local producer: one commit holding `a.txt`, tagged `v1.0.0`, with a branch `feature/x`."""
    from tests._harness.git import _git

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q"], cwd=repo)
    (repo / "a.txt").write_text("a")
    _git(["add", "a.txt"], cwd=repo)
    _git(["commit", "-q", "-m", "a"], cwd=repo)
    _git(["tag", "v1.0.0"], cwd=repo)
    _git(["branch", "feature/x"], cwd=repo)
    return repo


# No space, `:` or control character in them, so the leading `-` is all that
# makes them anything but a plain rev; the shell git runs them with reads `${IFS}`.
_OPTION_PINS = {
    "exec": "--exec=touch${{IFS}}{marker};git-upload-archive",
    "upload-pack": "--upload-pack=touch${{IFS}}{marker};git-upload-pack",
    "u": "-utouch${{IFS}}{marker};git-upload-pack",
}


@pytest.mark.skipif(os.name == "nt", reason="the recording git is a POSIX script")
@pytest.mark.parametrize("route", ["archive", "fallback-clone", "checkout"])
@pytest.mark.parametrize("form", sorted(_OPTION_PINS))
def test_a_pin_git_would_read_as_an_option_never_reaches_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, form: str
) -> None:
    """A pin is an import's `rev_lock`, from a `.dvc` file that arrives with
    any clone of someone else's project. git takes it as a word of its own
    (`archive <pin>`, `fetch origin <pin>`), so one starting with `-` is an
    option, short (`-u…`) or long, and `--exec=<cmd>` or `--upload-pack=<cmd>`
    runs a command. Every producer git call refuses it before git runs."""
    repo, marker = _committed_repo(tmp_path), tmp_path / "pwned"
    pin = _OPTION_PINS[form].format(marker=marker)
    calls = record_git_calls(tmp_path, monkeypatch)
    fetcher = GitArchiveFetcher()

    with pytest.raises(FetchError) as raised:
        if route == "archive":
            fetcher.fetch_path_at(str(repo), pin, "a.txt")
        elif route == "fallback-clone":
            fetcher._fallback_clone(str(repo), pin, "a.txt")
        else:
            fetcher.checkout_at(str(repo), pin, tmp_path / "tree")

    assert "isn't a plain rev" in raised.value.detail
    assert [c for c in calls.read_text().splitlines() if "pwned" in c] == []
    assert not marker.exists()


@pytest.mark.parametrize("pin", ["HEAD:a.txt", "main x", "main\x1b[2J"], ids=["colon", "space", "control"])
def test_a_pin_that_isnt_a_plain_rev_is_refused(tmp_path: Path, pin: str) -> None:
    """`git show <pin>:<path>` would read a `:` in the pin as the start of a
    path, and no SHA, tag or branch holds a space or a control character."""
    with pytest.raises(FetchError) as raised:
        GitArchiveFetcher().fetch_path_at(str(_committed_repo(tmp_path)), pin, "a.txt")

    assert raised.value.reason is FetchError.Reason.PIN_MISSING
    assert "isn't a plain rev" in raised.value.detail


def test_an_empty_pin_is_refused_not_read_as_head(tmp_path: Path) -> None:
    """`git fetch origin ""` fetches HEAD, so `checkout_at` with an empty pin
    checked HEAD out in place of a pin. Mutation: let an empty pin past the
    check in `_run` -> HEAD is checked out, red."""
    with pytest.raises(FetchError) as raised:
        GitArchiveFetcher().checkout_at(str(_committed_repo(tmp_path)), "", tmp_path / "tree")

    assert raised.value.reason is FetchError.Reason.PIN_MISSING
    assert "isn't a plain rev: it's empty" in raised.value.detail


@pytest.mark.parametrize("pin", ["HEAD", "sha", "v1.0.0", "feature/x"])
def test_a_plain_rev_still_reads(tmp_path: Path, pin: str) -> None:
    """A SHA, a tag and a branch holding `/` or `.` all pass the check."""
    from tests._harness.git import _git

    repo = _committed_repo(tmp_path)
    rev = _git(["rev-parse", "HEAD"], cwd=repo).strip() if pin == "sha" else pin

    assert GitArchiveFetcher().fetch_path_at(str(repo), rev, "a.txt") == b"a"



@pytest.mark.parametrize(("name", "leaf", "refused", "why"), [
    pytest.param("git~1", "x", "git~1/x", "isn't valid on", id="invalid-path"),
    pytest.param("n" * 300, "x", "n" * 300, "is too long for", id="name-too-long",
                 marks=pytest.mark.skipif(sys.platform == "win32", reason="Windows' answer turns on core.longpaths")),
    pytest.param("git~1", "caf\udce9.csv", "git~1/caf\ufffd.csv", "isn't valid on", id="not-utf-8"),
])
def test_a_checkout_git_refuses_here_is_this_computers_failure_not_an_unreachable_producer(
    tmp_path: Path, name: str, leaf: str, refused: str, why: str
) -> None:
    """Real git: the tree at the pin holds a name git won't check out here
    (`git~1`; on Windows, a colon in a file name too), or one too long for
    the file system, which `git checkout` reports with no "checkout failed"
    line. `checkout_at`, which an import that landed nothing runs to read the
    producer's DVC state, called that an unreachable producer, whose hint
    sends the user to the network and another gh account; a byte in the name
    that isn't UTF-8 was a traceback. Mutations: drop the `failed_here_hint`
    check in `_run_clone`, or the "too long" pattern -> FetchError
    (unreachable), red; decode git's output strictly -> UnicodeDecodeError, red."""
    from mintd.errors import CloneFailedHere

    repo, sha = producer_holding(tmp_path, name, leaf)
    with pytest.raises(CloneFailedHere) as raised:
        GitArchiveFetcher().checkout_at(str(repo), sha, tmp_path / "tree")
    assert f"'{refused}'" in str(raised.value)  # git's own words
    assert raised.value.hint == (f"git won't write '{refused}' from the producer's repo:\n"
                                 f"its name {why} this computer\nask the producer to rename it")


def test_a_full_disk_in_the_fallback_clone_is_this_computers_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub turns `git archive` away, so the metadata read clones into a
    temporary folder, and the disk is full: that was an unreachable producer.
    `ProducerView.at` is how `check` and `data clone`/`import --rev` read a
    producer, so neither says "unreachable" now. Mutation: drop the
    `failed_here_hint` check in `_run_clone` -> ProducerError, red."""
    import tempfile

    from mintd.errors import CloneFailedHere
    from mintd.producer import ProducerView

    _install(monkeypatch, _Dispatcher({
        "archive": {"returncode": 128, "stderr": GITHUB_NO_ARCHIVE},
        "clone": {"returncode": 128, "stderr": GIT_DISK_FULL},
    }))
    with pytest.raises(CloneFailedHere) as raised:
        ProducerView.at(REPO, PIN, fetcher=GitArchiveFetcher(), cache_dir=tmp_path / "cache")
    assert raised.value.hint == (f"the disk holding {tempfile.gettempdir()} is full\n"
                                 "free space there, or set TMPDIR to a folder on a disk with room")


@pytest.mark.parametrize("allows", ["protocol.ext.allow", "GIT_ALLOW_PROTOCOL"])
def test_a_producer_url_on_ext_runs_nothing_where_git_allows_ext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allows: str,
) -> None:
    """git's ext:: transport runs the command its URL names. A machine's git may
    allow it, in its config or with an exported GIT_ALLOW_PROTOCOL; the git
    mintd runs still refuses the transport, and the command never runs.

    Mutations: no GIT_ALLOW_PROTOCOL in git_env -> the config case runs it,
    red; an exported list used as it is -> the exported case runs it, red."""
    marker = tmp_path / "ran"
    if allows == "GIT_ALLOW_PROTOCOL":
        monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "ext:file:https")
    else:  # the tests' own global config, plus the allow
        config = tmp_path / "gitconfig"
        shutil.copy(os.environ["GIT_CONFIG_GLOBAL"], config)
        subprocess.run(["git", "config", "--file", str(config), "protocol.ext.allow", "always"], check=True)
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))

    def word(arg: str) -> str:  # ext:: splits its command at spaces; "% " is a space within a word
        return arg.replace("%", "%%").replace(" ", "% ")

    url = f"ext::{word(sys.executable)} -c {word(f'open({marker.as_posix()!r},chr(119))')}"
    with pytest.raises(FetchError) as refused:
        GitArchiveFetcher(timeout=30).fetch_metadata_at_head(url)
    assert not marker.exists(), "git ran the command an ext:: URL names"
    assert "transport 'ext' not allowed" in str(refused.value)


def test_a_fetch_error_names_the_repo_without_its_credentials() -> None:
    """Mutation: the repo as given -> red."""
    from mintd.errors import strip_userinfo

    err = FetchError(FetchError.Reason.UNREACHABLE, "https://someone:pw#9x@example.invalid/lab/p", PIN)
    assert strip_userinfo(str(err)) == f"unreachable: repo=https://example.invalid/lab/p pin={PIN} detail="


def test_a_clone_that_fails_here_names_the_repo_without_its_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The full-disk case above, from a URL with a password. Mutation: the repo as given -> red."""
    from mintd.errors import CloneFailedHere, strip_userinfo
    from mintd.producer import ProducerView

    _install(monkeypatch, _Dispatcher({
        "archive": {"returncode": 128, "stderr": GITHUB_NO_ARCHIVE},
        "clone": {"returncode": 128, "stderr": GIT_DISK_FULL},
    }))
    with pytest.raises(CloneFailedHere) as raised:
        ProducerView.at("https://someone:pw#9x@example.invalid/lab/p", PIN, fetcher=GitArchiveFetcher(), cache_dir=tmp_path / "cache")
    printed = strip_userinfo(str(raised.value))
    assert printed.startswith(f"git couldn't write https://example.invalid/lab/p @ {PIN} into "), printed


def test_the_registry_helper_is_the_one_in_errors() -> None:
    """One rule for taking credentials out of a URL: `_registry_git_ops` re-exports `errors`' helper rather
    than keeping a copy, so a fix to one can't leave the other printing the old way."""
    from mintd import _registry_git_ops, errors

    assert _registry_git_ops._credentials_out is errors._credentials_out


@pytest.mark.parametrize(
    ("rev", "expected"),
    [
        ("fix-ages", True),
        ("refs/heads/fix-ages", True),
        ("refs/heads/both", True),  # spelled in full, it names the branch whatever tag shares the short name
        ("main", False),  # the default branch: a bump goes there anyway
        ("refs/heads/main", False),
        ("v1.0.0", False),  # an annotated tag
        ("both", False),  # a tag and a branch: git reads the tag
        ("0" * 40, False),
        ("no-such-name", False),
        ("odd", False),  # only `x/refs/heads/odd` exists, which the pattern `refs/heads/odd` matches by its end
        ("fix\x00ages", False),  # from a hand-edited pointer: no git call, no traceback
    ],
)
def test_is_side_branch_reads_the_producers_refs(local_producer, rev: str, expected: bool) -> None:
    """Against a real repository, since the answer is git's.

    Mutations: skip the `refs/heads/` strip -> the two `refs/heads/...` branches read False; apply the tag
    condition to a `refs/heads/` spelling -> `refs/heads/both`; drop the default-branch condition -> `main`;
    drop the tag condition -> `both`; compare with `endswith` -> `odd`; drop the plain-rev guard -> the NUL
    byte is a ValueError from subprocess."""
    from mintd._producer_git_ops import is_side_branch
    from tests._harness.git import _git

    work = local_producer.work
    for branch in ("fix-ages", "both", "x/refs/heads/odd"):
        _git(["push", "origin", f"HEAD:refs/heads/{branch}"], cwd=work)
    local_producer.tag("v1.0.0")
    local_producer.tag("both")

    assert is_side_branch(local_producer.url, rev) is expected
