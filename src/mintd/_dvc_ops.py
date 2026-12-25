"""DVC subprocess seam.

`SubprocessDvcOps` runs the `DvcOps` verbs through `_subprocess.run_streaming`.
`_init_ops.py` (`mintd init`'s `dvc init` / `config` / `remote`) and
`_fast_sync_ops._check_dvc` (`dvc --version`) spawn `dvc` directly. Mirrors
`_registry_git_ops.py` for git/gh.
"""

from __future__ import annotations

import ast
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Protocol

from ._config import Timeouts
from ._console import Reporter
from ._dvc_invoke import dvc_cmd, dvc_env
from ._paths import inside
from ._subprocess import StreamResult, run_streaming
from .errors import MintdError, failed_here_hint, unreachable_repo_hint


class DvcOpError(MintdError):
    """Generic non-zero exit from a `dvc` invocation.

    A ``MintdError``, so ``cli.main`` renders it. ``hint`` is an optional
    actionable recovery command; ``None`` on every subclass except the ones
    that populate it (currently ``DvcNotInstalled``, ``DvcPushError``,
    ``DvcRepoPathError``, ``DvcStorageKeyError``, ``DvcImportPathNotFound``,
    ``DvcImportRepoUnreachable``, ``DvcImportCloneFailedHere``, ``DvcImportRevRefused``,
    ``DvcImportStorageMissing`` and enclave's ``EnclavePullError``). Where it
    is ``None``, a verb's ``_hint(...)`` supplies one.

    ``wrote_nothing`` is True on the errors dvc raises before it writes
    anything at the destination, so a failed import knows that what it finds
    there is not its own.
    """

    wrote_nothing = False


def pull_retry_hint(target: str | None) -> str:
    """The canonical targeted-retry hint for a target mintd could not pull.

    One composition site so a wording change (or a future flag the retry
    must carry) doesn't need coordinated edits across the error surfaces.
    ``None`` means the owning ``.dvc`` target could not be resolved.
    """
    if target is None:
        return "retry the .dvc target that tracks this path: mintd data pull <target>.dvc"
    return f"retry just this target: mintd data pull {target}"


class DvcRepoPathError(DvcOpError):
    """The directory a verb was aimed at is missing or is not a directory.

    Its own type because the alternative is a lie. Every verb translates
    `FileNotFoundError` from the spawn into `DvcNotInstalled` ("reinstall
    mintd"), which was sound only while `cwd` was always the process's own
    directory and therefore always existed. Once `cwd` became a parameter,
    `subprocess` began raising the same exception for a bad *working
    directory* — so a user who typo'd `--path` was told their install was
    broken, at exit 2. A typo is not a broken install.
    """

    def __init__(self, cwd: Path) -> None:
        super().__init__(f"not a directory: {cwd}")
        self.hint = f"check the path exists and is a project directory: {cwd}"


class DvcNotInstalled(DvcOpError):
    """mintd's bundled dvc is missing: `sys.executable -m dvc` cannot run it."""

    hint = "install DVC: pip install 'dvc[s3]'"
    exit_code = 2


#: Causes dvc's error names for a failed transfer, each with its hint: the first to match.
_S3_CAUSES = (
    (("NoSuchBucket", "specified bucket does not exist"),
     "S3 has no such bucket: check storage.bucket in metadata.json and the remote's url in .dvc/config"),
    (("endpoint URL",),  # "Could not connect to the endpoint URL", "Connect timeout on endpoint URL"
     "S3 can't be reached at that endpoint: check storage.endpoint in metadata.json, the remote's endpointurl "
     "in .dvc/config, and the network"),
    (("Unable to locate credentials", "AccessDenied", "Access Denied", "(403)", "Forbidden", "InvalidAccessKeyId",
      "SignatureDoesNotMatch", "ExpiredToken"),
     "check AWS credentials: mintd config validate"),
)


class DvcPushError(DvcOpError):
    """`dvc push` exited non-zero. The hint follows the cause dvc names in the message, and there is
    none for a cause it doesn't name: a missing bucket isn't a credentials problem."""

    def __init__(self, message: str) -> None:
        hint = next((h for markers, h in _S3_CAUSES if any(m in message for m in markers)), None)
        super().__init__(message, hint=hint)


class DvcPullError(DvcOpError):
    """`dvc pull` exited non-zero."""


class DvcPullRefused(DvcPullError):
    """`dvc pull` wasn't run: an import it would clone is on GitHub, and gh
    isn't ready for it. A ``DvcPullError``, so a pull that isolates failures by
    target names this one and carries on with the rest."""


class DvcFetchError(DvcOpError):
    """`dvc fetch` exited non-zero."""


class DvcAddError(DvcOpError):
    """`dvc add` exited non-zero."""


class DvcStatusError(DvcOpError):
    """`dvc status` exited non-zero."""


class DvcStageListError(DvcOpError):
    """`dvc stage list` exited non-zero: dvc can't read the ``dvc.yaml``."""


class DvcRemoveError(DvcOpError):
    """`dvc remove` exited non-zero."""


class DvcCheckoutError(DvcOpError):
    """`dvc checkout` exited non-zero."""


class DvcStorageKeyError(DvcOpError):
    """dvc crashed with dvc_data's opaque StorageKeyError tuple.

    Raw stderr looks like ``ERROR: unexpected error - ('data', 'final',
    'region_lookup', 'lookup_table.dta')`` (exit 255): the tuple is the
    path components of a workspace file dvc's checkout phase could not map
    to a cache entry — the rehash-on-pull pathology plain `dvc pull` hits
    on version-aware remotes (see the fallback-scope comments in
    data_ops.py). Carries the owning ``.dvc`` target when it can be found
    on disk plus a targeted mintd retry ``hint`` so the CLI renders an
    actionable error instead of the bare tuple.
    """

    def __init__(self, message: str, *, target: str | None, hint: str) -> None:
        super().__init__(message)
        self.target = target
        self.hint = hint


class DvcNotInRepoError(DvcOpError):
    """A `dvc` command ran outside a DVC repository (no `.dvc/` scaffold).

    Distinct from a pin/repo problem: the consumer-side fix is `dvc init`
    (which `enclave_pull` now does lazily), not checking the producer's pin.
    """

    wrote_nothing = True


class DvcRepoLocked(DvcOpError):
    """Another dvc process holds the project's lock, so this one stopped
    before doing anything."""

    wrote_nothing = True


class DvcImportPathNotFound(DvcOpError):
    """`dvc import` reports the requested path doesn't exist at the given rev."""

    # The stderr match below is loose ("Unable to find", "Does not exist"), so
    # a failure after dvc wrote could be taken for this one. That fails safe:
    # the failed import says nothing about removing what it finds, and the
    # re-run's refusal still names it.
    wrote_nothing = True

    hint: str | None = (
        "if that path exists only on a branch or tag, name it: "
        "retry with --rev <branch-or-tag>"
    )


class DvcImportRepoUnreachable(DvcOpError):
    """`dvc import` could not clone the producer's repository. The hint names the
    URL mintd passed: the catalog entry's, or for `--bump` the import's own
    pointer."""

    wrote_nothing = True

    def __init__(self, message: str, repo_url: str) -> None:
        super().__init__(message, hint=unreachable_repo_hint(repo_url))


class DvcImportCloneFailedHere(DvcOpError):
    """`dvc import` reached the producer's repository, and its clone failed on
    this computer: the disk filled, or a name in the producer's tree can't be
    written here (``errors.failed_here_hint``). Not an unreachable repo."""

    wrote_nothing = True


#: The folder dvc cloned into, from its "Failed to clone repo <url> to <dir>: <why>"
#: (dvc 3.67 quotes both; the line in a report from Linux had no quotes).
_DVC_CLONE_DIR = re.compile(r"Failed to clone repo '?\S+?'? to '?(.+?)'?: ")


class DvcImportRevRefused(DvcOpError):
    """`dvc import` wasn't run: its rev isn't a plain rev. dvc's ``--rev``
    takes an optional value, so a rev starting with ``-`` would be read as a
    dvc flag of its own (``--config=<file>``, ``--no-exec``), and producer
    HEAD imported. The rev is the user's ``--rev`` or an enclave manifest's
    pin; ``EnclavePullError`` names the manifest."""

    wrote_nothing = True
    hint = "pass a commit SHA, a tag or a branch:\nmintd data import <name> --rev <rev>"


class DvcImportStorageMissing(DvcOpError):
    """The files the imported version points to aren't in storage: the
    producer's own, or, when the producer's output is itself an import, the
    upstream product's (dvc's stderr is the same). No repair command: nothing
    has shown the producer's `check` or `push` would restore a deleted version."""

    _WHOSE = (
        "the producer's data, or data it imports from another product, is missing from storage; "
        "that is the producer's to fix: send them this error"
    )
    hint = f"{_WHOSE}, then re-run the import"

    def clear_first(self, step: str) -> None:
        """The hint with ``step`` (clearing what the failed import left) in
        its place: after telling the producer, before re-running."""
        self.hint = f"{self._WHOSE}, then {step}, then re-run the import"


class DvcDestinationGitIgnored(DvcOpError):
    """dvc refused to write the pointer because its path is git-ignored.

    A `DvcOpError` like every sibling, so existing handlers already render it —
    but NOT a `DvcImportDestinationExists`, which is what it used to be
    reported as. That message ("already exists; remove the directory or pass
    force=True") named two remedies, both inert here, while dvc's own stderr —
    the one thing that says which ignore rule bit — was discarded.
    """


class DvcImportDestinationExists(DvcOpError):
    """`dvc import` refused because the destination `.dvc` already exists.

    The consumer-side fix is to remove it or pass `force=True` (which maps to
    `dvc import --force`).
    """


@dataclass
class DvcPushResult:
    """What `dvc push` reported, best-effort.

    `dvc push` has no `--json` mode (unlike `dvc status`), so the count is
    scraped from its human summary line (`N file(s) pushed` /
    `Everything is up to date.`). When that line can't be parsed across dvc
    versions, `pushed` stays `None` and the caller still succeeds. `bytes` is
    never reported by `dvc push`; it exists for summary symmetry and stays
    `None`.
    """

    pushed: int | None = None
    bytes: int | None = None
    up_to_date: bool = False


def _parse_push_output(stdout: str) -> DvcPushResult:
    """Best-effort scrape of `dvc push`'s human summary.

    dvc emits `Everything is up to date.` when there's nothing to upload, or
    `N file(s) pushed` after a real transfer. Never raises: unrecognized
    output yields `pushed=None`, and the caller still reports success.
    """
    import re

    if "Everything is up to date." in stdout:
        return DvcPushResult(pushed=0, up_to_date=True)
    m = re.search(r"(\d+)\s+files?\s+pushed", stdout)
    if m:
        n = int(m.group(1))
        return DvcPushResult(pushed=n, up_to_date=(n == 0))
    return DvcPushResult(pushed=None)


# dvc renders an uncaught dvc_data StorageKeyError as
# "ERROR: unexpected error - ('data', 'final', ..., 'file.dta')".
_STORAGE_KEY_TUPLE_RE = re.compile(r"unexpected error\s*-\s*(\([^()]*\))")

# dvc 3.x renders "path not in the producer's tree at this rev" as a bare
# list repr: "ERROR: unexpected error - ['data/final']". Matched on shape,
# not on the path mintd passed, because dvc echoes it normalized (no leading
# './', no trailing '/'). The '[' + quote is what keeps a missing-objects
# crash ("unexpected error - failed to load directory ...") out of this arm.
_IMPORT_MISSING_PATH_RE = re.compile(r"unexpected error\s*-\s*\['")


def _translate_storage_key_error(
    stderr: str, *, op: str, exit_code: int, cwd: Path,
) -> DvcStorageKeyError | None:
    """Translate dvc's StorageKeyError tuple crash into an actionable error.

    The tuple's elements are the path components of the workspace file dvc's
    checkout phase failed on. Join them back into a path, then walk prefixes
    (longest first, relative to ``cwd`` — the dir the dvc subprocess ran in)
    looking for the owning ``<prefix>.dvc`` target so the user gets a
    concrete `mintd data pull <target>` recovery command. Returns ``None``
    when stderr carries no such tuple (caller raises its generic error).
    """
    m = _STORAGE_KEY_TUPLE_RE.search(stderr)
    if not m:
        return None
    try:
        parts = ast.literal_eval(m.group(1))
    except (ValueError, SyntaxError):
        return None
    if not (
        isinstance(parts, tuple)
        and parts
        and all(isinstance(p, str) for p in parts)
    ):
        return None
    rel = "/".join(parts)
    base = cwd
    target: str | None = None
    for i in range(len(parts), 0, -1):
        candidate = "/".join(parts[:i])
        try:
            if (base / f"{candidate}.dvc").is_file():
                target = f"{candidate}.dvc"
                break
        except OSError:
            break
    if target is not None:
        return DvcStorageKeyError(
            f"dvc {op} failed (exit {exit_code}): storage key error on "
            f"'{rel}' (target {target}) — plain dvc cannot serve this "
            "version-aware output",
            target=target,
            hint=pull_retry_hint(target),
        )
    return DvcStorageKeyError(
        f"dvc {op} failed (exit {exit_code}): storage key error on '{rel}'",
        target=None,
        hint=pull_retry_hint(None),
    )


def _said(lines: list[str]) -> str:
    """What dvc printed, as one line. The reader keeps each line without its newline, so joined
    with nothing they ran together: "targets:data/x.csvIs your cache up to date?"."""
    return " ".join(line.strip() for line in lines if line.strip())


def _discard(_: str) -> None:
    pass


def _is_dvc_module_missing(stderr: str) -> bool:
    """`sys.executable -m dvc` exits 1 with this message when dvc isn't
    in mintd's env. We re-raise as DvcNotInstalled so users get the
    reinstall hint instead of a confusing operation-specific error."""
    return "No module named 'dvc'" in stderr or "No module named dvc" in stderr


class DvcOps(Protocol):
    """Surface used by the rest of mintd to talk to dvc.

    Tests pass a fake; production passes `SubprocessDvcOps`.

    **`cwd` is required on every verb, and that is the point.** dvc resolves
    "which repo am I acting on" from its working directory, so a verb without
    a `cwd` acts on wherever the process happens to be standing. Seven of these
    eight used to work that way: `mintd enclave pull --manifest <path>` cached a
    producer's restricted bytes into whatever repo the user was in, exit 0, and
    `data.py` carried a process-global `os.chdir` to paper over the same hole on
    the clone lane. An optional `cwd: Path | None = None` would rebuild that trap
    with better typing, since ambient cwd stays the default. Required means a
    missed call site is a mypy failure, not a silent wrong-repo write.

    **The argument rule, stated once.** `Path`-typed arguments (`import_`'s
    `dest`, `add`'s `path`) are anchored to the *process* cwd — they are
    absolutized at this seam, so they keep meaning exactly what they mean today
    no matter what `cwd` is passed. `str`-typed arguments (`targets`, `name`) are
    *repo*-relative and are interpreted against `cwd`, which is the fix. Without
    the absolutizing half, passing a `cwd` would silently re-anchor a relative
    `-o` against the new directory: measured against real dvc 3.67.1, that turns
    the enclave's silent wrong-repo write into `stage working dir
    '.../outer/enclave/enclave/downloads/_staging' does not exist`.
    """

    def init(self, *, cwd: Path) -> None:
        """Run `dvc init` (bare, no remote). Tolerant of an already-init repo."""
        ...

    def import_(
        self,
        *,
        repo_url: str,
        path: str,
        dest: Path,
        cwd: Path,
        rev: str | None = None,
        force: bool = False,
        extra_args: list[str] | None = None,
    ) -> Path:
        """Run `dvc import` and return the path of the produced `.dvc` file."""
        ...

    def push(
        self,
        *,
        cwd: Path,
        targets: list[str] | None = None,
        remote: str | None = None,
        jobs: int | None = None,
        env: dict[str, str] | None = None,
    ) -> DvcPushResult:
        """Run `dvc push`; report best-effort pushed count / up-to-date state.
        ``env`` is laid over the subprocess environment."""
        ...

    def pull(
        self,
        *,
        cwd: Path,
        targets: list[str] | None = None,
        remote: str | None = None,
        jobs: int | None = None,
        extra_args: list[str] | None = None,
    ) -> None:
        """Run `dvc pull`."""
        ...

    def fetch(self, *, cwd: Path, targets: list[str], remote: str | None = None, jobs: int | None = None) -> None:
        """Run `dvc fetch`: ``targets``' objects into the cache, the
        workspace untouched."""
        ...

    def add(self, path: Path, *, cwd: Path) -> Path:
        """Run `dvc add` and return the path of the produced `.dvc` file."""
        ...

    def status(self, targets: list[str] | None = None, *, cwd: Path) -> dict[str, str]:
        """Run `dvc status` and return a status map."""
        ...

    def stage_names(self, *, cwd: Path, recursive: bool = False) -> list[str]:
        """The stage names `dvc stage list --name-only` gives for the
        ``dvc.yaml`` in ``cwd``: foreach and matrix stages expanded, with
        dvc's own templating and YAML. ``recursive`` adds ``-R .``: every
        pipeline at or below ``cwd``, a nested stage as
        ``sub/dvc.yaml:<name>``, and the ``.dvc`` files there too."""
        ...

    def remove(self, name: str, *, cwd: Path) -> None:
        """Run `dvc remove`."""
        ...

    def checkout(self, *, cwd: Path, targets: list[str] | None = None) -> None:
        """Run `dvc checkout`."""
        ...


def _require_github_access(repo_urls: list[str], what: str, *, pull: bool = False) -> None:
    """dvc clones an import's producer itself, so GitHub access is checked
    here, for exactly the URL dvc will use, before dvc runs. Refused as this
    seam's own error, so its callers handle it: for a pull, a failed target."""
    from ._registry_git_ops import producer_refusal

    for url in dict.fromkeys(repo_urls):
        refused = producer_refusal(url)
        if refused is None:
            continue
        if pull:
            raise DvcPullRefused(f"{what} not run: {refused}", hint=refused.hint) from refused
        raise DvcImportRepoUnreachable(f"{what} not run: {refused}", url) from refused


def _canonical(path: Path) -> Path:
    """``path`` absolute and physical: "." and ".." resolved, symlinks too.
    dvc runs in a subprocess started in the working folder, which resolves its
    symlinks, so its ``find_root`` walks up from the physical folder; a symlink
    into a project's subfolder finds that project only this way."""
    return Path(os.path.realpath(path))


def _import_urls(cwd: Path, targets: list[str] | None) -> list[str]:
    """The producer URLs dvc may clone for ``targets``, as their .dvc files
    record them: each target's own pointer (the target itself, or beside it
    or beside a folder it sits in, as dvc resolves a path inside an output),
    every import under a folder target, and every import in the project when
    there are no targets. A target no pointer covers, such as a pipeline's
    output, adds none: `dvc status` of one clones no producer. (`dvc pull`
    clones every import's producer whatever its targets, so it asks for all.)"""
    import yaml

    from ._dvc_invoke import dvc_root
    from ._dvc_state import discover_all_outs
    from .imports import DataDependency, NotAnImportError

    from ._push_verify import in_subrepo

    # Every path here, the working folder, the project, each target and each
    # pointer, goes through `_canonical` once, so none is compared with
    # another in a different form ("..", a relative --path, ".", a symlink).
    cwd = _canonical(cwd)
    root = _canonical(dvc_root(cwd))
    if not targets:
        pointers = [_canonical(root / rel) for rel in discover_all_outs(root)]
    else:
        pointers = []
        for target in targets:
            # dvc reads a backslash as a separator in a target, and only there: the
            # working folder, the project and each pointer keep theirs in their names.
            path = _canonical(cwd / target.replace("\\", "/"))
            if target.endswith(".dvc"):
                pointers.append(path)
            if path.is_dir():
                pointers += [_canonical(path / rel) for rel in discover_all_outs(path)]
            pointers += [
                beside for p in (path, *path.parents)
                if inside(root, p, read="follow") is not None and (beside := p.with_name(p.name + ".dvc")).is_file()
            ]
    urls = []
    for pointer in dict.fromkeys(pointers):
        if (where := inside(root, pointer, read="follow")) is not None and in_subrepo(root, where):
            continue  # a nested project's own import: dvc, run from this project, never reads it
        try:
            urls.append(DataDependency.from_dvc_file(pointer).producer_repo)
        except (NotAnImportError, OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError):
            continue  # not an import, or unreadable: dvc says so itself
    return urls


class SubprocessDvcOps:
    """Production: shells out to `dvc` commands."""

    def __init__(
        self,
        *,
        timeouts: Timeouts,
        reporter: Optional[Reporter] = None,
        aws_profile_name: Optional[str] = None,
    ) -> None:
        self._timeouts = timeouts
        self._reporter = reporter
        self._aws_profile_name = aws_profile_name

    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        """Subprocess env for dvc: ``dvc_env()`` plus AWS_PROFILE, so dvc's
        boto3 picks up mintd's [mintd] credentials (no [default] profile
        required in the shared credentials file -- $AWS_SHARED_CREDENTIALS_FILE
        when set, else ~/.aws/credentials; boto3 honors the redirect natively).

        Always a dict now, never ``None``. It used to inherit the parent env
        unchanged when no profile was configured, which also inherited dvc's
        telemetry default -- see ``dvc_env``.

        Uses ``setdefault`` so an already-exported ``AWS_PROFILE``
        (per-invocation override, SSO session manager like aws-vault) wins
        over mintd's auto-detected default. Standard AWS precedence chain
        is preserved.
        """
        env = dvc_env()
        if self._aws_profile_name:
            env.setdefault("AWS_PROFILE", self._aws_profile_name)
        env.update(extra or {})
        return env

    def _spawn(
        self,
        cmd: list[str],
        *,
        cwd: Path,
        wall_timeout: float | None,
        json_mode: bool = False,
        extra_env: dict[str, str] | None = None,
        quiet: bool = False,
    ) -> "StreamResult":
        """Run one dvc command in `cwd`, and answer "is dvc even installed?"
        in one place rather than eight.

        The `FileNotFoundError` translation is only sound when `cwd` is known
        good: `subprocess` raises it for a missing working directory exactly
        as readily as for a missing executable. Before `cwd` was a parameter
        that could not happen; now a single mistyped `--path` does it. So the
        directory is checked first, and only then is the exception the binary's.

        The stderr half of the same question lives here too — dvc exits 1 with
        "No module named 'dvc'" when it is missing from mintd's env — because
        splitting one question across two layers is how the two answers drift.
        """
        if not cwd.is_dir():
            raise DvcRepoPathError(cwd)
        from contextlib import nullcontext

        # dvc's error shows once: the error a failed call raises quotes it (Reporter.dvc_error_held).
        held = self._reporter.dvc_error_held() if self._reporter is not None else nullcontext()
        try:
            with held:
                r = run_streaming(
                    cmd, wall_timeout=wall_timeout, reporter=self._reporter,
                    cwd=cwd, json_mode=json_mode, env=self._env(extra_env),
                    # quiet: captured for the caller to read or quote, never echoed
                    on_stdout=_discard if quiet else None, on_stderr=_discard if quiet else None,
                )
        except FileNotFoundError:
            # cwd was validated above, so this really is the binary.
            raise DvcNotInstalled("mintd's bundled dvc is missing — reinstall mintd.") from None
        if r.returncode != 0 and _is_dvc_module_missing(_said(r.stderr_lines)):
            raise DvcNotInstalled("mintd's bundled dvc is missing — reinstall mintd.")
        return r

    def init(self, *, cwd: Path) -> None:
        cmd = [*dvc_cmd(), "init"]
        r = self._spawn(cmd, wall_timeout=self._timeouts.fast, cwd=cwd)
        if r.returncode != 0:
            stderr = _said(r.stderr_lines)
            # Tolerate an already-initialized repo so callers can init
            # unconditionally and repeated pulls stay idempotent. `dvc init`
            # exits non-zero with "'.dvc' exists. Use `-f` to force." in that case.
            if ".dvc' exists" in stderr or "already initialized" in stderr:
                return
            raise DvcOpError(
                f"dvc init failed (exit {r.returncode}): {stderr.strip()}"
            )

    def import_(
        self,
        *,
        repo_url: str,
        path: str,
        dest: Path,
        cwd: Path,
        rev: str | None = None,
        force: bool = False,
        extra_args: list[str] | None = None,
    ) -> Path:
        from ._producer_git_ops import NOT_A_PLAIN_REV, is_plain_rev
        from ._registry_git_ops import without_credentials

        if rev is not None and not is_plain_rev(rev):
            raise DvcImportRevRefused(f"dvc import not run: {rev!r} isn't a plain rev: {NOT_A_PLAIN_REV}")
        # dvc gets the catalog's URL rebuilt from its parts: GitHub's as https,
        # none with credentials. dvc writes it into the pointer, which gets
        # committed, and dvc's own clone reads a different git config than git
        # does, so it gets a URL that needs no rewriting. gh's helper supplies
        # the credentials. The check is on exactly this URL.
        source = without_credentials(repo_url)
        _require_github_access([source], "dvc import")
        # `-o` is absolutized against the PROCESS cwd, not `cwd` -- see the
        # argument rule on `DvcOps`. The return value below stays computed from
        # the original `dest`, so this is invisible to callers.
        cmd: list[str] = [*dvc_cmd(), "import", source, path, "-o", str(dest.absolute())]
        if rev:
            cmd.append(f"--rev={rev}")  # one word: `--rev` takes an optional value
        if force:
            cmd.append("--force")
        if extra_args:
            cmd.extend(extra_args)

        r = self._spawn(cmd, wall_timeout=self._timeouts.transfer, cwd=cwd)

        if r.returncode != 0:
            stderr = _said(r.stderr_lines)
            if "not inside of a DVC repository" in stderr:
                raise DvcNotInRepoError(
                    f"not inside a DVC repository while importing into '{dest}'"
                )
            failed = f"dvc import failed (exit {r.returncode}): {stderr.strip()}"
            if "Unable to acquire lock" in stderr:
                raise DvcRepoLocked(failed)
            # Before the path checks: a git error such as "Unable to find
            # remote helper" would otherwise read as a missing path.
            if "Failed to clone repo" in stderr:
                into = _DVC_CLONE_DIR.search(stderr)  # dvc clones into a folder under TMPDIR first
                here = failed_here_hint(stderr, os.path.dirname(into[1]) if into else "TMPDIR", tmp=True)
                if here is not None:
                    raise DvcImportCloneFailedHere(failed, hint=here)
                raise DvcImportRepoUnreachable(failed, source)
            if "No storage files available" in stderr:
                raise DvcImportStorageMissing(failed)
            if (
                "Does not exist" in stderr
                or "Unable to find" in stderr
                or _IMPORT_MISSING_PATH_RE.search(stderr)
            ):
                raise DvcImportPathNotFound(
                    f"path '{path}' not found at rev '{rev or 'HEAD'}' in '{source}'"
                )
            # `is git-ignored` means two different things and the string
            # cannot tell them apart — but the filesystem can. With the dest
            # PRESENT it is the container-nesting refusal below wearing a
            # different first-failing check (dvc wrote a `.gitignore` for the
            # earlier import, and the nested stage file lands under it). With
            # the dest ABSENT nothing is in the way and the ignore rule is the
            # whole story, so "already exists; remove the directory or pass
            # force=True" named two inert remedies and threw away the one fact
            # that would have fixed it.
            if "is git-ignored" in stderr and not dest.exists():
                raise DvcDestinationGitIgnored(
                    f"dvc will not write the pointer for '{dest}': that path "
                    f"is git-ignored. Un-ignore it — a mintd scaffold's "
                    f".gitignore already does, via '!/data/**/*.dvc' — or "
                    f"choose another location with --dest-root. dvc said: "
                    f"{stderr.strip()}"
                )
            if (
                "already exists" in stderr
                or "use --force" in stderr
                # `-o <existing-dir>` makes dvc nest the source basename
                # inside the directory, then refuse the overlap.
                or "overlap and are thus in the same tracked directory" in stderr
                or "is git-ignored" in stderr
            ):
                raise DvcImportDestinationExists(
                    f"destination '{dest}' already exists; remove the "
                    f"directory or pass force=True"
                )
            raise DvcOpError(failed)

        return dest.parent / (dest.name + ".dvc")

    def push(
        self,
        *,
        cwd: Path,
        targets: list[str] | None = None,
        remote: str | None = None,
        jobs: int | None = None,
        env: dict[str, str] | None = None,
    ) -> DvcPushResult:
        cmd = [*dvc_cmd(), "push"]
        if remote:
            cmd.append(f"--remote={remote}")  # one word, so a name starting with `-` stays a name
        if jobs:
            cmd.extend(["--jobs", str(jobs)])
        if targets:
            cmd.extend(["--", *targets])  # a target named like a flag stays a target
        # json_mode suppresses dvc's stdout summary token ("1 file pushed" /
        # "Everything is up to date.") from leaking to the terminal/stdout —
        # we render our own summary instead, and JSON consumers must not see
        # it. Live transfer progress is on stderr and is unaffected, so the
        # spinner still ticks during the upload.
        r = self._spawn(cmd, wall_timeout=self._timeouts.transfer, cwd=cwd, json_mode=True,
                        extra_env=env)
        if r.returncode != 0:
            stderr = _said(r.stderr_lines)
            raise DvcPushError(
                f"dvc push failed (exit {r.returncode}): {stderr.strip()}"
            )
        return _parse_push_output("\n".join(r.stdout_lines))

    def pull(
        self,
        *,
        cwd: Path,
        targets: list[str] | None = None,
        remote: str | None = None,
        jobs: int | None = None,
        extra_args: list[str] | None = None,
    ) -> None:
        # Every import in the project, whatever the targets: dvc pull clones
        # every import's producer for any target (measured, dvc 3.67.1).
        _require_github_access(_import_urls(cwd, None), "dvc pull", pull=True)
        cmd = [*dvc_cmd(), "pull"]
        if remote:
            cmd.append(f"--remote={remote}")  # one word, so a name starting with `-` stays a name
        if jobs:
            cmd.extend(["--jobs", str(jobs)])
        if extra_args:
            cmd.extend(extra_args)
        if targets:
            cmd.extend(["--", *targets])  # a target named `-f` stays a target, not dvc's --force
        r = self._spawn(cmd, wall_timeout=self._timeouts.transfer, cwd=cwd)
        if r.returncode != 0:
            stderr = _said(r.stderr_lines)
            translated = _translate_storage_key_error(
                stderr, op="pull", exit_code=r.returncode, cwd=cwd,
            )
            if translated is not None:
                raise translated
            raise DvcPullError(
                f"dvc pull failed (exit {r.returncode}): {stderr.strip()}"
            )

    def fetch(self, *, cwd: Path, targets: list[str], remote: str | None = None, jobs: int | None = None) -> None:
        # dvc pull runs this fetch first, so it asks GitHub for what pull asks for.
        _require_github_access(_import_urls(cwd, None), "dvc fetch", pull=True)
        # `--remote=` one word and `--` before the targets: a name or a target like a flag stays itself.
        cmd = [*dvc_cmd(), "fetch", *([f"--remote={remote}"] if remote else []),
               *(["--jobs", str(jobs)] if jobs else []), "--", *targets]
        # json_mode drops dvc's stdout summary ("Everything is up to date."), which read as the
        # opposite of the refusal pull prints next; progress and warnings stay on stderr.
        r = self._spawn(cmd, wall_timeout=self._timeouts.transfer, cwd=cwd, json_mode=True)
        if r.returncode != 0:
            said = "\n".join(r.stderr_lines).strip()  # dvc wraps a long error; its lines come without newlines
            raise DvcFetchError(f"dvc fetch failed (exit {r.returncode}): {said}")

    def add(self, path: Path, *, cwd: Path) -> Path:
        # Absolutized against the PROCESS cwd; the return value below stays
        # computed from the original `path`. See the rule on `DvcOps`.
        cmd = [*dvc_cmd(), "add", str(path.absolute())]
        # transfer tier, NOT fast: dvc add hashes every byte, so its run time
        # grows with the data.
        r = self._spawn(cmd, wall_timeout=self._timeouts.transfer, cwd=cwd)
        if r.returncode != 0:
            stderr = _said(r.stderr_lines)
            raise DvcAddError(
                f"dvc add failed (exit {r.returncode}): {stderr.strip()}"
            )
        return path.parent / (path.name + ".dvc")

    def status(self, targets: list[str] | None = None, *, cwd: Path) -> dict[str, str]:
        import json

        _require_github_access(_import_urls(cwd, targets), "dvc status")
        cmd = [*dvc_cmd(), "status", "--json"]
        if targets:
            cmd.extend(["--", *targets])  # a target named like a flag stays a target
        # transfer tier, NOT fast: dvc status hashes every workspace file it
        # has not hashed yet (all of them on a fresh clone).
        r = self._spawn(cmd, wall_timeout=self._timeouts.transfer, cwd=cwd, json_mode=True)

        if r.returncode != 0:
            stderr = _said(r.stderr_lines)
            raise DvcStatusError(
                f"dvc status failed (exit {r.returncode}): {stderr.strip()}"
            )
        stdout = "".join(r.stdout_lines).strip()
        if not stdout:
            return {}
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise DvcStatusError(f"dvc status failed to parse json: {exc}") from exc

        status_map = {}
        for path, status in data.items():
            if isinstance(status, list):
                status_map[path] = status[0]
            elif isinstance(status, dict):
                status_map[path] = next(iter(status.values()))
            else:
                status_map[path] = status
        return status_map

    def stage_names(self, *, cwd: Path, recursive: bool = False) -> list[str]:
        cmd = [*dvc_cmd(), "stage", "list", "--name-only", *(["--fail", "-R", "."] if recursive else [])]
        r = self._spawn(cmd, wall_timeout=self._timeouts.fast, cwd=cwd, quiet=True)
        if r.returncode != 0:
            why = (_said(r.stderr_lines) or _said(r.stdout_lines))
            raise DvcStageListError(f"dvc stage list failed (exit {r.returncode}): {why}")
        return [line.strip() for line in r.stdout_lines if line.strip()]

    def remove(self, name: str, *, cwd: Path) -> None:
        cmd = [*dvc_cmd(), "remove", "--", name]  # a name like a flag stays a name
        # transfer tier, NOT fast: without --outs, dvc remove unprotects every
        # out, which copies hardlinked or symlinked files out of the cache.
        r = self._spawn(cmd, wall_timeout=self._timeouts.transfer, cwd=cwd)
        if r.returncode != 0:
            stderr = _said(r.stderr_lines)
            raise DvcRemoveError(
                f"dvc remove failed (exit {r.returncode}): {stderr.strip()}"
            )

    def checkout(self, *, cwd: Path, targets: list[str] | None = None) -> None:
        cmd = [*dvc_cmd(), "checkout"]
        if targets:
            cmd.extend(["--", *targets])  # a target named `-f` stays a target, not dvc's --force
        # transfer tier, NOT fast: checkout
        # materializes cache blobs into the workspace — tens of GB across
        # ~80 targets on a fresh clone. 0.6s on APFS reflink, but minutes
        # of real copying on non-reflink filesystems (the lab's Linux
        # boxes); the 30s fast tier SIGTERM'd dvc mid-materialization.
        r = self._spawn(cmd, wall_timeout=self._timeouts.transfer, cwd=cwd)
        if r.returncode != 0:
            stderr = _said(r.stderr_lines)
            translated = _translate_storage_key_error(
                stderr, op="checkout", exit_code=r.returncode, cwd=cwd,
            )
            if translated is not None:
                raise translated
            raise DvcCheckoutError(
                f"dvc checkout failed (exit {r.returncode}): {stderr.strip()}"
            )
