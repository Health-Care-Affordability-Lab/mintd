"""Helpers to invoke mintd's bundled dvc."""

import os
import sys
from pathlib import Path

from ._git_invoke import allowed_protocols


def dvc_cmd() -> list[str]:
    """Return the subprocess argv prefix for invoking mintd's bundled dvc.
    Uses ``sys.executable -m dvc`` so the dvc that runs is the one
    installed in mintd's own Python env (per pyproject), not whatever
    happens to be first on PATH. See SLICE-40."""
    return [sys.executable, "-m", "dvc"]


# What `mintd data pull --dvc-arg` passes to dvc pull, each with whether it takes the next arg as its
# value. An allow-list, so dvc's --force, which deletes changed files no cache holds, can't get through
# as --fo, as a cluster like -vf, or by a flag a later dvc adds.
PULL_DVC_ARGS = {"-v": False, "--verbose": False, "-j": True, "--jobs": True, "-r": True, "--remote": True}


def refused_pull_arg(args: list[str]) -> str | None:
    """The first of ``args`` that is neither in ``PULL_DVC_ARGS`` nor the value after one that takes it."""
    value_next = False
    for a in args:
        if value_next and not a.startswith("-"):
            value_next = False
        elif a in PULL_DVC_ARGS:
            value_next = PULL_DVC_ARGS[a]
        elif a.partition("=")[0] not in ("--jobs", "--remote"):
            return a
    return None


def dvc_env() -> dict[str, str]:
    """Return the subprocess env for invoking dvc: the parent env plus
    ``DVC_NO_ANALYTICS`` and ``PYTHONIOENCODING``.

    dvc ships telemetry on by default. Left alone it writes a persistent
    machine id under ``$HOME`` and POSTs a report from a detached daemon on
    every invocation -- so `mintd init`, which spawns dvc five times, phones
    a third party five times. Under CI the report carries the org name
    (``$GITHUB_SERVER_URL/$(dirname $GITHUB_REPOSITORY)``) and the acting
    account rather than an anonymous id.

    No dataset content is involved, but mintd scaffolds enclave and lab-only
    projects and runs where an unannounced outbound request on project
    creation is a governance question, so opting out is the defensible default.

    It is an unconditional opt-out, and deliberately so. dvc's
    ``analytics.is_enabled`` reads ``enabled = not os.getenv(DVC_NO_ANALYTICS)``
    and only consults ``core.analytics`` when that is still true, so the
    variable wins over any user config and mintd offers no way to switch
    telemetry back on for a mintd-spawned dvc. A ``setdefault`` here would not
    change that — dvc treats *any* non-empty value, including ``"0"``, as
    "disabled" — so the honest statement is that this is not user-overridable
    rather than a knob that looks like one. Contrast ``_dvc_ops._env()``, which
    does use ``setdefault`` for ``AWS_PROFILE``: that one genuinely defers to an
    exported value.

    Every dvc spawn in mintd routes through here -- ``_dvc_ops``,
    ``_init_ops`` and ``_fast_sync_ops``'s version probe -- so the opt-out
    cannot be missed by adding a call site.
    """
    env = dict(os.environ)
    # dvc's pipes in UTF-8, the encoding mintd reads them in. Left alone, a
    # child Python on Windows encodes a pipe in the code page (cp1252 on an
    # English Windows), and dvc's logger crashes, exit 255, on a name the code
    # page lacks: a combining accent, CJK. Not PYTHONUTF8: this sets only the
    # pipes, and outranks a PYTHONIOENCODING the user exported, which it doesn't.
    # surrogateescape, as Python uses in the plain C locale: a name holding a
    # byte that isn't UTF-8 goes out as that byte, where an encoding alone
    # would make stdout strict and the print crash dvc.
    env["PYTHONIOENCODING"] = "utf-8:surrogateescape"
    env["DVC_NO_ANALYTICS"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = allowed_protocols()  # for a dvc that hands a clone to git
    return env


def dvc_root(start: Path, *, within: Path | None = None) -> Path:
    """The nearest directory at or above ``start`` holding ``.dvc/``: the
    project dvc acts on from anywhere beneath it, found as dvc's own
    ``Repo.find_root`` finds it. Git's own walk stops at the nearest ``.git``
    instead, which inside a submodule or nested clone is a different
    repository; dvc's doesn't. With ``within``, the walk never goes above it:
    ``check --staged`` stops at the git top level, since a commit can't stage
    files above it. ``start`` when there is none."""
    from ._paths import inside

    return next(
        (p for p in (start, *start.parents)
         if (within is None or inside(within, p, read="lexical", root_ok=True) is not None) and (p / ".dvc").is_dir()),
        start,
    )
