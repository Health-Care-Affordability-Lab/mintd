"""The GitHub-access check's own git and gh commands, for tests that replace
``subprocess.run``: they are local and read the hermetic gh and git config
conftest sets up, so such a test lets them run for real and still stands in
for the command it is about, or answers them as those would
(``answer_access_check``), so nothing runs."""

from __future__ import annotations

import subprocess

#: The real `subprocess.run`, bound before any test replaces it.
REAL_RUN = subprocess.run


def is_access_check(argv: list[str]) -> bool:
    """Whether ``argv`` is one of the access check's own commands."""
    if argv[:3] == ["gh", "auth", "token"]:
        return True
    if argv[:1] != ["git"]:
        return False
    rest = argv[1:]
    while rest[:1] == ["-c"]:  # the check's own `-c` settings come first
        rest = rest[2:]
    return (rest[:2] == ["ls-remote", "--get-url"] or rest[:1] == ["config"]
            or rest[:2] == ["remote", "get-url"] or rest == ["remote"])


def answer_access_check(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """What the hermetic gh and git print for the access check's commands on
    a producer's URL, without running them: for a fake that must run nothing.
    A real gh once ran past the check's 15 s timeout on a busy runner, and
    the check refused. A command of the check's not covered here raises."""
    rest = argv[1:]
    while rest[:1] == ["-c"]:
        rest = rest[2:]
    if argv[:3] == ["gh", "auth", "token"]:
        out = "test-token\n"
    elif rest[:2] == ["ls-remote", "--get-url"] and len(rest) == 3:
        out = f"{rest[2]}\n"  # no insteadOf rule: the URL as given
    elif rest[:3] == ["config", "-z", "--get-regexp"]:
        out = "credential.https://github.com.helper\n!gh auth git-credential\0"
    else:
        raise AssertionError(f"no canned answer for the access check's {argv}")
    return subprocess.CompletedProcess(argv, 0, out, "")


def clear_access_caches() -> None:
    """What mintd reads once per process: gh's login, and each producer's check.
    conftest clears both before every test; a test that changes gh's state
    partway through clears them again."""
    from mintd import _registry_git_ops

    _registry_git_ops._gh_state.cache_clear()
    _registry_git_ops.producer_refusal.cache_clear()

