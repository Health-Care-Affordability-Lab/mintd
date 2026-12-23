"""``mintd`` CLI entry point.

Subcommand tree wires the library API to argparse. Handlers delegate the
work to the library layer (``mintd.check``, ``mintd.data``, ``mintd.enclave``,
``mintd.release``, ...) and keep to:

- argument parsing
- ``Config`` loading and client construction (the ``_resolve_*`` factories)
- rendering results and errors (``CheckFinding``s, ``BumpBlocked``, ...) for
  humans and ``--json``
- exit-code dispatch
- a few guards no library function owns, such as ``register``
  refusing an uncommitted project and ``enclave pull`` refusing to run
  outside the enclave
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shlex
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NoReturn, Optional

from pydantic import ValidationError

from . import __version__, config_ops
from ._console import Reporter
from ._config import Config, ConfigError, Timeouts
from ._dvc_ops import (
    DvcOpError,
    DvcOps,
    SubprocessDvcOps,
)
from ._registry_git_ops import (
    GhAuthError,
    GhNotInstalled,
    GitOpError,
    PRConflictError,
    RegistryBranchExists,
    specific_hint,
)
from ._dvc_invoke import PULL_DVC_ARGS, dvc_root, refused_pull_arg
from ._fast_sync_ops import FastSyncOps
from . import _s3
from ._s3 import S3AccessDenied
from .errors import MintdError, strip_userinfo, unreachable_repo_hint
from ._push_verify import Gate, Prepared, PutBack, judge as judge_push, put_back_unverified
from ._registry_git_ops import RegistryGitOps, SubprocessRegistryGitOps
from .catalog import (
    CatalogAlreadyExists,
    CatalogClient,
    CatalogFilter,
    GitCatalogClient,
)
from ._dvc_state import abbreviate, gitignored_pointers
from .check import CheckFinding, check_project
from .data import (
    BumpBlocked,
    ImportDestinationExists,
    ImportNotFound,
    PrimaryRemovedAtHead,
    UnknownProductPath,
    _cloned_metadata_entry,
    bump_import,
    clone_and_pull_product,
    import_product,
)
from .data_ops import (
    COMMIT_MESSAGE,
    PointerCommit,
    commit_pushed_pointers,
    data_add,
    data_pull,
    data_push,
    data_remove,
    data_verify,
)
from ._s3_listing_ops import (
    BucketNotFound,
    EndpointUnreachable,
    S3ListingResult,
    list_product_objects,
)
from ._archive_ops import UnsafeArchiveMember
from ._share_ops import (
    neutralize_control_chars,
    resolve_share_user,
    share_get,
    share_put,
)
from ._cache_ops import (
    CachePullSummary,
    CachePushSummary,
    cache_pull,
    cache_push,
    resolve_repo_remote,
    select_cache_objects,
)
from .enclave import (
    EnclaveManifest,
    InvalidTransferManifest,
    NothingNewToPackage,
    enclave_add,
    enclave_bump,
    enclave_package,
    enclave_pull,
    enclave_remove,
    enclave_verify,
    missing_downloads,
    subscription_label,
)
from .imports import DataDependency, scan_imports
from .init import init_project
from .model import Metadata
from .pending_registrations import PendingRegistrations
from .producer import MissingPrimaryDataProduct, ProducerError
from .release import ReleaseBlocked, release_project

logger = logging.getLogger(__name__)

_RELEASES = "https://github.com/Health-Care-Affordability-Lab/mintd/releases/latest/download"


def _install_line(*, with_schema: bool = False, windows: bool = os.name == "nt") -> str:
    """The one line that installs, or updates to, the newest promoted release.

    README.md shows exactly these lines (tests/test_docs.py checks it).
    """
    if windows:
        if with_schema:
            return f"& ([scriptblock]::Create((irm {_RELEASES}/install.ps1))) -WithSchema"
        return f"irm {_RELEASES}/install.ps1 | iex"
    return f"curl -fsSL {_RELEASES}/install.sh | bash" + (" -s -- --with-schema" if with_schema else "")


def _reinstall_hint(*, windows: bool = os.name == "nt") -> str:
    """The [schema] hint. On Windows it says the line is for PowerShell, not cmd."""
    where = ", in PowerShell" if windows else ""
    return f"reinstall mintd with the [schema] extra{where}: {_install_line(with_schema=True, windows=windows)}"


def _release_notice(args: argparse.Namespace) -> None:
    """On stderr, when a newer release is out or this one was withdrawn.

    Never under --json or -q, and never an error: `mintd --version` must work
    with a broken config and offline. stdout stays exactly `mintd <version>`.
    """
    # No stderr (`2>&-`): rich would fall back to stdout, which must stay one line.
    if args.json_out or args.quiet or sys.stderr is None:
        return
    from ._release_check import newest_release, release_notice

    args._reporter.install_log_bridge()  # a config warning reads as it does for every command
    try:
        cache_dir = Config.load().resolved_cache_dir()
    except (ConfigError, OSError):
        return
    finally:
        args._reporter.uninstall_log_bridge()
    notice, update = release_notice(__version__, *newest_release(cache_dir, __version__))
    if notice and update:
        where = ", in PowerShell" if os.name == "nt" else ""
        notice += f"\n  update{where}: {_install_line()}"
    if notice:
        args._reporter.info(notice)  # every reporter line is soft-wrapped, so it copies whole


class MetadataSchemaTooOld(MintdError):
    def __init__(self, path: Path, found: str) -> None:
        hint = None
        if found.split(".")[0] == "1":  # 1.x, or a bare 1 or "1", which 0.18.0 migrates too
            hint = (f"this mintd no longer migrates schema 1.x; mintd {config_ops.LAST_V1_RELEASE}, the last release "
                    f"that does, migrates it, run in the project's folder:\n{config_ops.LAST_V1_MINTD} update metadata")
        super().__init__(f"metadata.json at {path} is schema {found!r}, expected '2.0'", hint=hint)
        self.path = path
        self.found = found


def _load_metadata_with_schema_hint(path: Path) -> Metadata:
    """Read metadata.json for `register` and `release`.
    Every failure is a ``MintdError``: a missing file, the v1 schema
    (``MetadataSchemaTooOld``, naming the last release that migrates 1.x), or a v2
    file pydantic rejects."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise MintdError(str(exc)) from exc
    try:
        peek = json.loads(raw)
    except json.JSONDecodeError:
        peek = {}
    sv = peek.get("schema_version") if isinstance(peek, dict) else None
    if sv is not None and sv != "2.0":
        raise MetadataSchemaTooOld(path=path, found=str(sv))
    try:
        return Metadata.model_validate_json(raw)
    except ValidationError as exc:
        raise MintdError(
            f"metadata.json failed v2 schema validation ({len(exc.errors())} field error(s))",
            hint="run 'mintd check' to see field-level details",
        ) from exc


_GLOBAL_FLAGS = frozenset({"--verbose", "--quiet", "--json", "--no-color"})  # with -v and -q: `_globals_first`


def _add_global_output_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-v", "--verbose", action="count", default=0,
                        help="Also show debug lines")
    parser.add_argument("-q", "--quiet", action="count", default=0,
                        help="Hide info lines and progress; warnings, errors and results still show")
    parser.add_argument("--json", dest="json_out", action="store_true",
                        help="print results as JSON on stdout (commands that print results); before or after the command")
    parser.add_argument("--no-color", action="store_true",
                        help="Disable color output (also respects NO_COLOR env)")


def _build_reporter(args: argparse.Namespace) -> Reporter:
    return Reporter(
        verbose=args.verbose,
        quiet=args.quiet,
        json_mode=args.json_out,
        no_color=args.no_color or bool(os.environ.get("NO_COLOR")),
    )



# Unicode prefixes assume UTF-8 stdout. Modern terminals and CI runners
# default to UTF-8; if a non-UTF-8 locale ever surfaces, swap to ASCII
# (`+`, `^`, `!`, `x`, `.`).
_KIND_PREFIX: dict[str | None, str] = {
    "up_to_date": "✓",
    "drift": "↑",
    "drift_unknown": "⚠",
    "unreachable": "⚠",
    "schema_too_old": "⚠",
    "pin_missing": "✗",
    "metadata_missing": "✗",
    "metadata_invalid": "✗",
    "invalid_manifest": "✗",
    "catalog_unresolved": "✗",
    None: "·",
}

_RECOVERABLE_KINDS: frozenset[str] = frozenset(
    {"unreachable", "schema_too_old", "drift_unknown"}
)


class _MintdArgumentParser(argparse.ArgumentParser):
    """argparse subclass that exits 64 on misuse (instead of argparse's 2)."""

    def error(self, message: str) -> NoReturn:  # type: ignore[override]
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        sys.exit(64)


class _Removed(argparse.Action):
    """A flag a release removed. Typing it says where its job went, with the
    value given, and exits 64 while parsing, before any handler, so no code can
    read the value. The next removal is one ``add_argument(..., action=_Removed)``."""

    def __init__(self, option_strings: list[str], dest: str, *, instead: str, **_kw: Any) -> None:
        super().__init__(option_strings, dest, nargs="?", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        self.instead = instead

    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace,
                 values: Any, option_string: str | None = None) -> NoReturn:
        shown = shlex.quote(neutralize_control_chars(values)) if values else "<path>"
        parser.exit(64, f"{option_string} was removed; {self.instead.format(value=shown)}\n")


#: Verbs a release removed, by their words, and where their job went: one line in `_Removed`'s shape, exit 64.
_RETIRED = {
    ("publish",): "the registry's catalog job updates each product's entry from its default branch: push the data, "
                  "then the commits (mintd data push, then git push), and set a version with mintd release",
    ("registry", "update"): "the registry's catalog job updates each product's entry from its default branch: push "
                            "the data, then the commits (mintd data push, then git push). The name, storage, "
                            "classification and schema stay as registered: a pull request to the registry changes them",
    ("registry", "register"): "it is now mintd register [path]",
    ("update", "metadata"): f"mintd {config_ops.LAST_V1_RELEASE}, the last release with it, migrates a schema 1.x "
                            f"metadata.json once without installing it, run in the project's folder: "
                            f"{config_ops.LAST_V1_MINTD} update metadata",
}


def _retired(argv: Sequence[str]) -> str | None:
    """The line for a removed verb, found by the first one or two words that aren't flags (no global flag takes a
    value), so every old spelling gets it whatever follows; None for anything else."""
    words = tuple(a for a in argv if not a.startswith("-"))
    for verb, instead in _RETIRED.items():
        if words[:len(verb)] == verb:
            return f"mintd {' '.join(verb)} was removed; {instead}"
    return None


def _globals_first(argv: Sequence[str], parser: argparse.ArgumentParser) -> list[str]:
    """``argv`` with the global output flags moved to the front, where the top parser reads them, so each works
    before or after the command: -v, -q and runs of them (-vv, -vq), --verbose, --quiet, --json, --no-color. Words
    after ``--`` stay put, and so does the word after an option that takes a value (``data pull --remote -v``):
    argparse refuses that as it always did, where moving the flag would hand the option the next word instead.
    A value spelled like a flag is written ``--opt=VALUE``, one word this leaves alone."""
    end = argv.index("--") if "--" in argv else len(argv)
    flags: list[str] = []
    rest: list[str] = []
    is_value = False  # of the option before it, in the command typed so far
    for word in argv[:end]:
        if not is_value and (word in _GLOBAL_FLAGS or re.fullmatch("-[vq]+", word)):
            flags.append(word)
            continue
        rest.append(word)
        if is_value:
            is_value = False
            continue
        # An option may be typed as any prefix that names only it, so every option the word could be is asked.
        options = [action for name, action in parser._option_string_actions.items()
                   if name == word or (word.startswith("--") and name.startswith(word))]
        is_value = any(o.nargs != 0 and not isinstance(o, _Removed) for o in options)
        commands = next((a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction)), {})
        parser = commands.get(word, parser)
    return [*flags, *rest, *argv[end:]]


def main(argv: Sequence[str] | None = None) -> int:
    # `mx` is mintd under a shorter name: its usage lines say the name that was typed.
    parser = _build_parser("mx" if Path(sys.argv[0]).stem.lower() == "mx" else "mintd")
    argv = _globals_first(sys.argv[1:] if argv is None else argv, parser)
    retired = _retired(argv)
    if retired is not None:
        parser.exit(64, f"{retired}\n")  # as `_Removed` does, before argparse reads a word
    args = parser.parse_args(argv)
    args._reporter = _build_reporter(args)
    if args.show_version:
        print(f"mintd {__version__}")
        _release_notice(args)
        return 0
    handler = getattr(args, "_handler", None)
    if handler is None:
        getattr(args, "_group", parser).print_help()  # a group with no subcommand prints its own
        if args.command is None:  # bare `mintd`, not `mintd data`
            _release_notice(args)
        return 0
    # Only where the finally below removes it: a bridge left installed keeps
    # writing to whatever stderr it captured.
    args._reporter.install_log_bridge()
    try:
        return handler(args)
    except KeyboardInterrupt:
        args._reporter.error("interrupted by user")
        return 130
    except MintdError as e:
        # The one place an error is rendered: what failed, what to do, the exit code.
        args._reporter.error(str(e), hint=e.hint)
        return e.exit_code
    finally:
        args._reporter.show_held()  # dvc's error, when no line mintd printed quoted it
        args._reporter.uninstall_log_bridge()


@contextmanager
def _hint(
    errors: type[BaseException] | tuple[type[BaseException], ...],
    hint: str | Callable[[Any], str | None] | None = None,
    *,
    exit_code: int | None = None,
    message: str | None = None,
) -> Iterator[None]:
    """Re-raise ``errors`` from the block as a ``MintdError`` carrying this
    verb's advice, for ``main`` to render.

    For an error whose raise site several verbs share, so the advice depends
    on the verb. ``hint`` (or ``hint(error)``, for advice built from the
    error) applies only where the error has none of its own;
    ``exit_code`` overrides the error's own (else 1); ``message`` replaces
    ``str(error)``. The result is a plain ``MintdError``, so an outer
    ``_hint`` on a base class (``ValueError``, say) no longer matches it.
    """
    try:
        yield
    except errors as e:
        raise MintdError(
            message or str(e),
            hint=getattr(e, "hint", None) or (hint(e) if callable(hint) else hint),
            exit_code=exit_code or getattr(e, "exit_code", None),
        ) from e


def _producer_unreachable(e: ProducerError) -> str | None:
    """The shared advice when a producer's repository can't be reached: for
    `data import --rev` with no `--path` (reading its metadata) and `data clone`.
    Other reasons get none. `--bump` meets an unreachable producer in its
    `check` preflight, whose finding carries the same hint."""
    return unreachable_repo_hint(e.repo) if e.reason == ProducerError.Reason.UNREACHABLE else None


# ---------------------------------------------------------------------------
# Parser construction
# ---------------------------------------------------------------------------


def _add_schema_parser(subs: Any) -> None:
    """Wire ``data schema generate``. Split out of ``_build_parser``, which is
    at the statement cap."""
    p_schema_sub = _group(subs, "schema", "Schema operations", dest="schema_command")
    p_schema_gen = p_schema_sub.add_parser(
        "generate",
        help="Generate Frictionless table schemas for data files (requires [schema] extra)",
    )
    p_schema_gen.add_argument("--project-dir", type=Path, default=None,
                              help="The project's folder (default: the nearest folder up that holds metadata.json)")
    p_schema_gen.add_argument("--data-dir", type=Path, default=None,
                              help="Folder of data files to read (default: data/final in the project)")
    p_schema_gen.add_argument("--output", type=Path, default=None,
                              help="File to write the schema to (default: schemas/v1/schema.json in the project)")
    p_schema_gen.add_argument(
        "--recursive", action=argparse.BooleanOptionalAction, default=True,
        help="Read data files in subfolders too (default: yes)",
    )
    p_schema_gen.add_argument(
        "--allow-numeric-column-names", action="store_true",
        help="accept column names with digits and no letters (2019, 09001); put it in dvc.yaml's cmd to commit it",
    )
    p_schema_gen.set_defaults(_handler=_handle_data_schema_generate)


def _add_registry_rebuild_parser(subs: Any) -> None:
    p = subs.add_parser(
        "rebuild", help="Rebuild each catalog entry from its product's default branch (run in a registry checkout)"
    )
    p.add_argument("--check", action="store_true", help="Show what would change; write nothing")
    p.add_argument("--registry", type=Path, default=Path("."), help="The registry checkout (default: .)")
    p.set_defaults(_handler=_handle_registry_rebuild)


def _add_cache_parser(subs: Any) -> None:
    """Wire the ``cache push/pull/ls`` subparsers. Split out of ``_build_parser``
    so the naming-discipline grep test can scope to exactly the cache surface's
    argparse help strings (SLICE-37: help text rots under prose-only norms)."""
    p_cache_sub = _group(subs, "cache", "Durable repo file cache (S3): mirror untracked repo files to the repo's prefix",
                         dest="cache_command")

    p_cache_push = p_cache_sub.add_parser(
        "push", help="Upload untracked working-tree files to the repo file cache (S3)", **_other_uploads("cache"),
    )
    p_cache_push.add_argument(
        "paths", nargs="+",
        help="Files or directories in the working tree (anything not DVC-tracked)",
    )
    p_cache_push.add_argument("--remote", help="DVC remote name (default: the project's)")
    p_cache_push.add_argument("--jobs", type=int, default=8, help="Upload parallelism (default: 8)")
    p_cache_push.add_argument(
        "--dry-run", action="store_true", dest="dry_run",
        help="Report the would-upload/unchanged split without moving bytes "
             "(still performs the LIST + HEAD precheck)",
    )
    p_cache_push.add_argument("--path", type=Path, default=Path("."),
                              help="Project root (default: current directory)")
    p_cache_push.set_defaults(_handler=_handle_cache_push)

    p_cache_pull = p_cache_sub.add_parser(
        "pull", help="Download objects from the repo file cache (S3) to their repo paths"
    )
    p_cache_pull.add_argument(
        "paths", nargs="*",
        help="Files or folders to pull, by their path in the project (default: all of the repo file cache (S3))",
    )
    p_cache_pull.add_argument("--prefix", action=_Removed, instead="pass the path: mintd cache pull {value}")
    p_cache_pull.add_argument("--remote", help="DVC remote name (default: the project's)")
    p_cache_pull.add_argument("--jobs", type=int, default=8, help="Download parallelism (default: 8)")
    p_cache_pull.add_argument(
        "--force", action="store_true",
        help="Overwrite existing working-tree files (default: skip-and-warn on a "
             "local file with different content)",
    )
    p_cache_pull.add_argument("--path", type=Path, default=Path("."),
                              help="Project root (default: current directory)")
    p_cache_pull.set_defaults(_handler=_handle_cache_pull)

    p_cache_ls = p_cache_sub.add_parser(
        "ls", help="List objects in the repo file cache (S3)"
    )
    p_cache_ls.add_argument(
        "paths", nargs="*",
        help="Files or folders to list, by their path in the project (default: all of the repo file cache (S3))",
    )
    p_cache_ls.add_argument("--prefix", action=_Removed, instead="pass the path: mintd cache ls {value}")
    p_cache_ls.add_argument("--remote", help="DVC remote name (default: the project's)")
    p_cache_ls.add_argument("--no-truncate", dest="no_truncate", action="store_true",
                            help="Render every row (default: truncate past 50 files)")
    p_cache_ls.add_argument("--path", type=Path, default=Path("."),
                            help="Project root (default: current directory)")
    p_cache_ls.set_defaults(_handler=_handle_cache_ls)


#: What each form of `import` and `clone` brings, shown in their --help and
#: checked word for word against README's "Command | Brings" tables.
_IMPORT_BRINGS = [
    ("<name>", ["the primary output"]),
    ("<name> --path <path>", ["only that dataset or folder, declared", "as an output or not (repeatable)"]),
    ("<name> --all", ["everything the product's DVC tracks,", "raw and intermediate data included"]),
]
_CLONE_BRINGS = [
    ("<name>", ["a full git clone of the producer's repo,", "with its primary output pulled"]),
    ("<name> --all", ["the same clone, with everything DVC tracks", "pulled, raw and intermediate data", "included"]),
]


def _brings_epilog(prefix: str, verb: str, rows: list[tuple[str, list[str]]], width: int, other: str) -> str:
    """The "what each form brings" table for `<prefix><verb> --help`, aligned at
    ``width`` whichever spelling it is shown under."""
    lines = ["what each form brings:"]
    for form, brings in rows:
        lines.append(f"  {prefix}{verb} {form}".ljust(width) + brings[0])
        lines.extend(" " * width + more for more in brings[1:])
    return "\n".join(lines) + "\n\n" + other.format(prefix=prefix)


#: The three commands that upload, and what each is for: each one's help names the other two.
_UPLOADS = {
    "data": "mintd data push    DVC-tracked data, each version pinned",
    "cache": "mintd cache push   untracked project files, kept on the project's S3 prefix, not pinned",
    "share": "mintd share put    one file, handed to someone",
}


def _other_uploads(this: str) -> dict[str, Any]:
    lines = [line for lane, line in _UPLOADS.items() if lane != this]
    return {"formatter_class": argparse.RawDescriptionHelpFormatter,
            "epilog": "\n  ".join(["other ways to upload:", *lines])}


def _front_door_help(prefix: str, line: str) -> dict[str, str]:
    """`import` and `clone` are listed once, at the top level: under `data` they get no help line, which is how
    argparse leaves a subcommand out of its group's help."""
    return {"help": line} if prefix == "mintd " else {}


def _add_import_parser(subs: Any, prefix: str) -> argparse.ArgumentParser:
    """`import` under `prefix` ("mintd data " or "mintd "): the same arguments,
    defaults and handler under both spellings, so the two can't drift apart."""
    p_import = subs.add_parser(
        "import", **_front_door_help(prefix, "Bring a product's primary output into this project, pinned (--path, --all for more)"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_brings_epilog(
            prefix, "import", _IMPORT_BRINGS, 42,
            "To get the producer's code with its primary output, use `{prefix}clone`.",
        ),
    )
    p_import.add_argument(
        "name",
        help="Registered data product name (the catalog key) — the same "
             "identifier for import and for --bump",
    )
    p_import.add_argument(
        "--bump", action="store_true",
        help="Re-pin an existing import to the producer's HEAD; selects the "
             "import with the same name/--path pair a plain import uses",
    )
    p_import.add_argument(
        "--rev", help="Producer commit/tag/branch to import at (default: HEAD)"
    )
    import_scope = p_import.add_mutually_exclusive_group()
    import_scope.add_argument(
        "--all", dest="all_outputs", action="store_true",
        help="Import everything the product's DVC tracks, raw and intermediate "
             "data included. It can be large; licensed data still needs access.",
    )
    import_scope.add_argument(
        "--path", dest="import_path", action="append", default=[], metavar="PATH",
        help="Import only this path — any file or directory the producer tracks, "
             "declared in data_products.outputs or not (repeatable). Default: the "
             "primary output.",
    )
    p_import.add_argument(
        "--force", action="store_true",
        help="Overwrite an existing import of the same output",
    )
    p_import.add_argument(
        "--dest-root", type=Path, default=Path("data/imports"), dest="dest_root",
        help="Directory imports land under (default: data/imports)",
    )
    p_import.add_argument("--jobs", type=int, help="DVC parallelism")
    p_import.add_argument(
        "--timeout", type=_timeout_seconds, default=None,
        help="Seconds each slow git or dvc call (dvc import) may run, not the whole import; other git and dvc calls keep timeouts.fast or a fixed limit, and mintd's own S3 downloads have none (default: timeouts.transfer; 0 lifts it)",
    )
    p_import.add_argument(
        "--dvc-arg", action="append", default=[], dest="dvc_args", metavar="ARG",
        help="Append an arg to the underlying `dvc` invocation. "
             "Use `--dvc-arg=VALUE` form for hyphen-prefixed values "
             "(repeatable; ignored on fast-sync code paths).",
    )
    p_import.set_defaults(_handler=_handle_data_import, _parser=p_import)
    return p_import


def _add_clone_parser(subs: Any, prefix: str) -> argparse.ArgumentParser:
    """`clone` under `prefix` ("mintd data " or "mintd "): the same arguments,
    defaults and handler under both spellings, so the two can't drift apart."""
    p_clone = subs.add_parser(
        "clone", **_front_door_help(prefix, "Get a product's whole project in its own folder, with its primary output pulled (--all for everything)"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_brings_epilog(
            prefix, "clone", _CLONE_BRINGS, 37,
            "To bring only a product's data into your project, use `{prefix}import`.",
        ),
    )
    p_clone.add_argument("name", help="Registered data product name")
    p_clone.add_argument(
        "--dest", type=Path,
        help="Destination path (default: ./<type>_<name>)",
    )
    p_clone.add_argument("--rev", help="Branch or tag to clone at (default: HEAD)")
    clone_scope = p_clone.add_mutually_exclusive_group()
    clone_scope.add_argument(
        "--all", dest="all_outputs", action="store_true",
        help="Pull everything the product's DVC tracks, raw and intermediate "
             "data included. It can be large; licensed data still needs access.",
    )
    clone_scope.add_argument(
        "--path", dest="paths", action="append", metavar="PATH",
        help="Pull only this tracked output — a file or directory from the "
             "product's data_products.outputs (repeatable). Default: the "
             "primary.",
    )
    p_clone.add_argument("--jobs", type=int, help="DVC parallelism")
    p_clone.add_argument("--timeout", type=_timeout_seconds, default=None,
                         help="Seconds each slow git or dvc call (git clone, dvc pull or checkout) may run, not the whole clone; other git and dvc calls keep timeouts.fast or a fixed limit, and mintd's own S3 downloads have none (default: timeouts.transfer; 0 lifts it)")
    p_clone.add_argument(
        "--dvc-arg", action="append", default=[], dest="dvc_args", metavar="ARG",
        help="Append an arg to the underlying `dvc` invocation. "
             "Use `--dvc-arg=VALUE` form for hyphen-prefixed values "
             "(repeatable; ignored on fast-sync code paths).",
    )
    p_clone.set_defaults(_handler=_handle_data_clone)
    return p_clone


def _group(subs: Any, name: str, help: str, **slot: Any) -> Any:
    """A command group, returned as the slot its subcommands are added to. Typed with no subcommand it prints its
    own help, since the group's parser is its own default."""
    p = subs.add_parser(name, help=help)
    p.set_defaults(_group=p)
    return p.add_subparsers(**slot)


def _build_parser(prog: str = "mintd") -> argparse.ArgumentParser:
    parser = _MintdArgumentParser(
        prog=prog,
        description="mintd: Lightweight data product framework for research labs",
    )
    _add_global_output_flags(parser)
    # Not dest="version": release's positional `version` shares the namespace.
    parser.add_argument("--version", dest="show_version", action="store_true",
                        help="show mintd's version, and say on stderr when a newer release is out")
    subs = parser.add_subparsers(dest="command")

    p_init = subs.add_parser("init", help="Create a new mintd project")
    p_init.add_argument(
        "project_type",
        metavar="type",
        choices=["data", "code", "project", "enclave"],
        help="The kind of project to scaffold",
    )
    p_init.add_argument("name", help="The project's name; its folder is data_<name>, prj_<name>, enclave_<name>, "
                                     "or <name> for a code repo")
    p_init.add_argument(
        "--path",
        type=Path,
        default=Path("."),
        help="Parent directory in which to create the project (default: cwd).",
    )
    p_init.add_argument(
        "--use-current-repo",
        action="store_true",
        help=(
            "Scaffold into --path directly instead of into a new subdir "
            "(named data_<name>, prj_<name>, enclave_<name>, or the bare "
            "name for code repos)."
        ),
    )
    p_init.add_argument(
        "--force",
        action="store_true",
        help=(
            "Overwrite existing files that collide with the scaffold. Without "
            "this, init refuses and names every colliding file."
        ),
    )
    p_init.add_argument(
        "--lang",
        choices=["python", "r", "stata"],
        default="python",
        help="Primary programming language for scaffold (ignored for enclave type).",
    )
    p_init.set_defaults(_handler=_handle_init)

    # The front door: the same entries as `data import` and `data clone`.
    _add_import_parser(subs, "mintd ")
    _add_clone_parser(subs, "mintd ")

    p_check = subs.add_parser("check", help="Validate a mintd project: local checks, plus S3 when it can be asked",
                              description="Validate a mintd project: local checks, plus S3 when it can be asked.")
    p_check.add_argument("path", nargs="?", type=Path, default=Path("."),
                         help="The project's folder (default: current directory)")
    p_check.add_argument("--upgrades", action="store_true",
                         help="also ask each producer's repo whether it has moved past your pins (needs GitHub)")
    s3_mode = p_check.add_mutually_exclusive_group()
    s3_mode.add_argument(
        "--remote", action="store_true",
        help="fail when S3 can't be asked (no credentials, a missing profile, S3 refusing them); by default "
             "check asks S3 whether every pinned file version is there, and only notes when it can't",
    )
    s3_mode.add_argument("--local", action="store_true", help="don't ask S3")
    s3_mode.add_argument(
        "--staged", action="store_true",
        help="only check the staged .dvc and dvc.lock files for version IDs dropped from unchanged files",
    )
    # v0.18's `--remote --all`: the S3 check covers every output dvc pushes now. Accepted until v0.20.
    p_check.add_argument("--all", action="store_true", help=argparse.SUPPRESS)
    p_check.set_defaults(_handler=_handle_check)

    # `data import` and `data clone` still run, but help offers one spelling of each: the metavar is the list of
    # the others, since argparse would name a subcommand with no help line there.
    p_data_sub = _group(subs, "data", "Data commands", dest="data_command",
                        metavar="{pull,push,add,verify,remove,schema,list,ls}")
    _add_import_parser(p_data_sub, "mintd data ")

    p_pull = p_data_sub.add_parser("pull", help="Download this project's DVC-tracked data from its remote")
    p_pull.add_argument(
        "targets", nargs="*",
        help="Limit pull to these tracked files/directories, .dvc files or "
             "stage names (default: pull everything tracked)",
    )
    p_pull.add_argument("--remote", help="DVC remote to pull from (default: the project's default remote)")
    p_pull.add_argument("--jobs", type=int, help="DVC parallelism")
    p_pull.add_argument("--path", type=Path, default=Path("."), help="Project root (default: current directory)")
    p_pull.add_argument(
        "--dvc-arg", action="append", default=[], dest="dvc_args", metavar="ARG",
        help="Append an arg to the underlying `dvc pull`: -v, -j N or -r NAME. "
             "Use `--dvc-arg=VALUE` form for hyphen-prefixed values "
             "(repeatable; ignored on fast-sync code paths).",
    )
    p_pull.set_defaults(_handler=_handle_data_pull, _parser=p_pull)

    _add_clone_parser(p_data_sub, "mintd data ")

    p_push = p_data_sub.add_parser(
        "push", help="Upload DVC data, check every pinned S3 version, then commit and push the .dvc / dvc.lock files it rewrote",
        **_other_uploads("data"),
    )
    p_push.add_argument(
        "targets", nargs="*",
        help="tracked files or folders (each pushes the whole output containing it), "
             ".dvc files or stage names (default: push everything tracked)",
    )
    p_push.add_argument("--remote", help="DVC remote to push to (default: the project's default remote)")
    p_push.add_argument("--jobs", type=int, help="DVC parallelism")
    p_push.add_argument(
        "--no-commit", action="store_true",
        help="upload only; leave the .dvc / dvc.lock files uncommitted",
    )
    p_push.set_defaults(_handler=_handle_data_push)

    p_add = p_data_sub.add_parser("add", help="Start tracking a file or folder with DVC; writes its .dvc file")
    p_add.add_argument("path", type=Path, help="The file or folder to track")
    p_add.set_defaults(_handler=_handle_data_add)

    p_verify = p_data_sub.add_parser(
        "verify", help="Compare the tracked data on disk with what the .dvc and dvc.lock files record (dvc status)")
    p_verify.add_argument("targets", nargs="*", help="Limit the comparison to these tracked files or folders, .dvc "
                                                     "files or stage names (default: everything tracked)")
    p_verify.add_argument("--path", type=Path, default=Path("."), help="Project root (default: current directory)")
    p_verify.set_defaults(_handler=_handle_data_verify)

    p_remove = p_data_sub.add_parser(
        "remove", help="Stop tracking a file or folder with DVC; the data stays on disk")
    p_remove.add_argument("name", help="the .dvc file (or stage) to stop tracking")
    p_remove.set_defaults(_handler=_handle_data_remove)

    _add_schema_parser(p_data_sub)

    p_data_list = p_data_sub.add_parser(
        "list", help="List the catalog's entries, or with --imported what this project imports")
    list_what = p_data_list.add_mutually_exclusive_group()
    list_what.add_argument("--imported", action="store_true",
                           help="List this project's imports (name, pin, where each landed), not the catalog")
    p_data_list.add_argument("--detailed", action="store_true", help="Show full descriptions (no truncation).")
    p_data_list.add_argument("--width", type=int, default=80, help="Description column width (default: 80).")
    list_what.add_argument("--type", dest="project_type", choices=["data", "code", "project", "enclave"],
                           help="Only the catalog's entries of this type")
    p_data_list.set_defaults(_handler=_handle_data_list, _parser=p_data_list)

    p_data_ls = p_data_sub.add_parser(
        "ls",
        help="List S3 objects inside a registered product's bucket",
    )
    p_data_ls.add_argument("name", help="Registered data product name")
    p_data_ls.add_argument("sub_path", nargs="?", default=None,
                           help="Subdirectory inside the product prefix (e.g. data/final/)")
    p_data_ls.add_argument("--shallow", dest="recursive", action="store_false",
                           help="List one level only (default: recursive tree, truncated when long)")
    p_data_ls.add_argument("--no-truncate", dest="no_truncate", action="store_true",
                           help="Render every row (default: truncate output past 50 files; --json never truncates)")
    p_data_ls.add_argument("--versions", dest="versions", action="store_true",
                           help="Show per-key version count (version_aware buckets only)")
    p_data_ls.set_defaults(_handler=_handle_data_ls, _parser=p_data_ls, recursive=True)

    p_share_sub = _group(subs, "share", "Ephemeral handoff lane (drop-zone)", dest="share_command")
    p_share_put = p_share_sub.add_parser(
        "put", help="Upload a file to the share drop-zone", **_other_uploads("share"),
    )
    p_share_put.add_argument("file", type=Path, help="Local file to share")
    p_share_put.add_argument(
        "--as", dest="as_value", metavar="SUBPATH",
        help="Sub-path or target name under share/<user>/ "
             "(trailing '/' drops the file into that folder)",
    )
    p_share_put.set_defaults(_handler=_handle_share_put)
    p_share_get = p_share_sub.add_parser(
        "get", help="Download a shared file by ref"
    )
    p_share_get.add_argument("ref", help="Share ref: <user>/<sub>/<file>")
    p_share_get.add_argument(
        # Plain str (not type=Path): pathlib strips a trailing separator at
        # construction, so type=Path would silently discard the "into this
        # folder" intent of e.g. --out inbox/. _resolve_get_dest tests the raw
        # string for a trailing separator before converting to Path.
        "--out", default=None, metavar="PATH",
        help="Destination file or directory (trailing '/' drops the file into "
             "that directory; default: current directory)",
    )
    p_share_get.set_defaults(_handler=_handle_share_get)

    _add_cache_parser(subs)

    p_enclave_sub = _group(subs, "enclave", "Enclave commands", dest="enclave_command")
    p_ebump = p_enclave_sub.add_parser("bump", help="Bump approved_products[].pin")
    p_ebump.add_argument("name", help="The subscribed product whose pin moves to the producer's HEAD")
    p_ebump.add_argument("--manifest", type=Path, default=Path("enclave_manifest.yaml"), help="The enclave's manifest (default: enclave_manifest.yaml)")
    p_ebump.add_argument("--force", action="store_true",
                         help="Move the pin to the producer's HEAD without the checks a plain bump runs first")
    p_ebump.set_defaults(_handler=_handle_enclave_bump)

    p_elist = p_enclave_sub.add_parser("list", help="List manifest entries")
    p_elist.add_argument("repo", nargs="?", help="Only this product's entries (default: every entry)")
    p_elist.add_argument("--manifest", type=Path, default=Path("enclave_manifest.yaml"), help="The enclave's manifest (default: enclave_manifest.yaml)")
    p_elist.set_defaults(_handler=_handle_enclave_list)

    p_eadd = p_enclave_sub.add_parser("add", help="Subscribe to a producer")
    p_eadd.add_argument("repo", help="Registered data product name")
    p_eadd.add_argument("--pin", help="Producer commit to subscribe at (default: the pin this product's other "
                                      "subscriptions have, or else the producer's HEAD)")
    _eadd_mutex = p_eadd.add_mutually_exclusive_group()
    _eadd_mutex.add_argument("--source-path", dest="source_path",
                             help="Subscribe to this output path of the product (default: its primary output)")
    _eadd_mutex.add_argument("--all", action="store_true", dest="all_outputs",
                             help="Subscribe to every output the product has at the pin")
    p_eadd.add_argument("--manifest", type=Path, default=Path("enclave_manifest.yaml"), help="The enclave's manifest (default: enclave_manifest.yaml)")
    p_eadd.set_defaults(_handler=_handle_enclave_add)

    p_erm = p_enclave_sub.add_parser("remove", help="Unsubscribe from a producer")
    p_erm.add_argument("repo", help="The subscribed product")
    _erm_mutex = p_erm.add_mutually_exclusive_group()
    _erm_mutex.add_argument(
        "--source-path", dest="source_path",
        help="remove the subscription to this path",
    )
    _erm_mutex.add_argument(
        "--primary", action="store_true", dest="primary",
        help="remove the subscription to the producer's primary product",
    )
    _erm_mutex.add_argument(
        "--all", action="store_true", dest="all_outputs",
        help="remove EVERY subscription to this repo (on 'enclave add', "
             "--all means an all-outputs subscription instead)",
    )
    p_erm.add_argument("--manifest", type=Path, default=Path("enclave_manifest.yaml"), help="The enclave's manifest (default: enclave_manifest.yaml)")
    p_erm.set_defaults(_handler=_handle_enclave_remove)

    p_epull = p_enclave_sub.add_parser("pull", help="Fetch subscribed data")
    p_epull.add_argument("repo", nargs="?", help="Only this product (default: every subscription)")
    p_epull.add_argument("--force", action="store_true",
                         help="Fetch again what the manifest already records as downloaded")
    p_epull.add_argument("--manifest", type=Path, default=Path(_DEFAULT_ENCLAVE_MANIFEST),
                         help="The enclave's manifest, in the current folder (default: enclave_manifest.yaml)")
    p_epull.set_defaults(_handler=_handle_enclave_pull)

    p_epkg = p_enclave_sub.add_parser(
        "package", help="Bundle downloads into a transfer archive"
    )
    p_epkg.add_argument("repo", nargs="?", help="Only this product (default: everything downloaded)")
    p_epkg.add_argument("--output", type=Path, dest="output_archive",
                        help="The .tar.gz archive to write (default: a new file in transfers/ beside the manifest)")
    p_epkg.add_argument(
        "--resend",
        action="store_true",
        help="Re-bundle products already recorded in transferred[] (default: "
             "skip them). Use when a bundle was built but never arrived.",
    )
    p_epkg.add_argument("--manifest", type=Path, default=Path("enclave_manifest.yaml"), help="The enclave's manifest (default: enclave_manifest.yaml)")
    p_epkg.set_defaults(_handler=_handle_enclave_package)

    p_ever = p_enclave_sub.add_parser(
        "verify", help="Reconcile an extracted transfer into the manifest"
    )
    p_ever.add_argument("extracted_dir", type=Path, help="The folder the transfer archive was extracted into")
    p_ever.add_argument("--manifest", type=Path, default=Path("enclave_manifest.yaml"), help="The enclave's manifest (default: enclave_manifest.yaml)")
    p_ever.add_argument("--data-root", type=Path, dest="data_root",
                        help="Folder the transferred data lands under (default: data/ beside the manifest)")
    p_ever.set_defaults(_handler=_handle_enclave_verify)

    p_registry_sub = _group(subs, "registry", "Catalog commands", dest="registry_command")

    p_reg_status = p_registry_sub.add_parser(
        "status", help="Show registration status (or list pending)"
    )
    p_reg_status.add_argument("name", nargs="?",
                              help="A product's name (default: list the registrations you have pending)")
    p_reg_status.set_defaults(_handler=_handle_registry_status)

    p_reg_sync = p_registry_sub.add_parser(
        "sync", help="Fetch the registry's catalog again into the local copy mintd reads")
    p_reg_sync.set_defaults(_handler=_handle_registry_sync)
    _add_registry_rebuild_parser(p_registry_sub)

    p_register = subs.add_parser("register", help="Add this project to the catalog (opens a pull request)")
    p_register.add_argument("path", nargs="?", type=Path, default=Path("."),
                            help="The project's folder (default: current directory)")
    p_register.set_defaults(_handler=_handle_register)

    p_release = subs.add_parser(
        "release", help="Set a version on a branch: commit mint.version, push the branch, print the pull request link",
    )
    p_release.add_argument("version", nargs="?",
                           help="patch (the default, or the branch's version once release set it), minor, major, "
                                "or a version MAJOR.MINOR.PATCH")
    p_release.add_argument("--dry-run", action="store_true", dest="dry_run",
                           help="Run every check and say what would happen; write nothing")
    p_release.add_argument("--path", type=Path, default=Path("."), help="Project root (default: current directory)")
    p_release.set_defaults(_handler=_handle_release)

    p_config_sub = _group(subs, "config", "Inspect, edit, and validate mintd config", dest="config_command")

    p_config_show = p_config_sub.add_parser("show", help="Pretty-print the current config")
    p_config_show.add_argument("--path", type=Path, default=None, help="The config file (default: config.yaml in $MINTD_CONFIG_DIR, or in ~/.config/mintd)")
    p_config_show.set_defaults(_handler=_handle_config_show)

    p_config_setup = p_config_sub.add_parser(
        "setup",
        help="Update config fields (interactive when no flags are given)",
    )
    p_config_setup.add_argument("--path", type=Path, default=None, help="The config file (default: config.yaml in $MINTD_CONFIG_DIR, or in ~/.config/mintd)")
    setup_group = p_config_setup.add_mutually_exclusive_group(required=False)
    setup_group.add_argument(
        "--set", action="append", dest="set_pairs", metavar="KEY=VALUE",
        help="Apply KEY=VALUE update; may be passed multiple times.",
    )
    setup_group.add_argument(
        "--from", dest="from_file", type=str, metavar="FILE",
        help="Replace the whole config with FILE's ('-' reads stdin): a setting FILE doesn't have is unset.",
    )
    p_config_setup.add_argument(
        "--migrate-v1", action=_Removed,
        instead=f"mintd {config_ops.LAST_V1_RELEASE}, the last release with it, converts a v1 config once without "
                f"installing it: {config_ops.LAST_V1_MINTD} config setup --migrate-v1 {{value}}",
    )
    p_config_setup.add_argument("--dry-run", action="store_true", dest="dry_run",
                                help="Print the config it would write; write nothing")
    p_config_setup.set_defaults(_handler=_handle_config_setup)

    p_config_validate = p_config_sub.add_parser(
        "validate", help="Schema + AWS profile + S3 connectivity check"
    )
    p_config_validate.add_argument("--path", type=Path, default=None, help="The config file (default: config.yaml in $MINTD_CONFIG_DIR, or in ~/.config/mintd)")
    p_config_validate.add_argument(
        "--bucket", default=None,
        help="the S3 bucket to check (default: the config's storage_bucket_prefix)",
    )
    p_config_validate.set_defaults(_handler=_handle_config_validate)

    return parser


# ---------------------------------------------------------------------------
# Client construction (single monkeypatch seam for tests)
# ---------------------------------------------------------------------------


def _resolve_catalog_client(config: Config) -> CatalogClient:
    """Build a ``GitCatalogClient`` from config. Tests monkeypatch this
    function to inject fakes."""
    if not config.registry_url:
        raise ConfigError(
            "registry_url required for this command; set it in "
            "~/.config/mintd/config.yaml or $MINTD_CONFIG_DIR/config.yaml"
        )
    return GitCatalogClient(
        registry_repo_url=config.registry_url,
        work_dir=config.resolved_cache_dir() / "registry",
    )


def _timeout_seconds(text: str) -> float:
    """`--timeout`'s value: 0 for no limit, or seconds as `timeouts.transfer` takes them, checked by that
    field itself. The flag overrides the setting, so it refuses, while it is read and naming itself, what
    the config refuses: below 0, `-0` or a value too small to be above 0, infinity, not a number."""
    if re.fullmatch(r"\+?0+(\.0+)?", text):  # the flag's own 0; `-0` and `1e-400` aren't it
        return 0.0
    try:
        seconds = Timeouts.model_validate({"transfer": text}).transfer
    except ValidationError:
        seconds = None
    if seconds is None:
        raise argparse.ArgumentTypeError(f"{text!r} isn't a number of seconds: give one above 0, or 0 for no limit")
    return seconds


def _timeouts_for(config: Config, timeout: float | None):
    """Effective timeouts for a `--timeout` flag: `None` keeps the config's,
    `0` lifts the transfer cap, anything else overrides it. One definition
    for `data clone` and `data import` so the flag cannot drift."""
    if timeout is None:
        return config.timeouts
    override = None if timeout == 0 else timeout
    return config.timeouts.model_copy(update={"transfer": override})


def _resolve_dvc_ops(config: Config, reporter: Optional[Reporter] = None) -> DvcOps:
    """Build a production ``SubprocessDvcOps`` from config. Handlers that only
    wrap dvc use this directly, so a machine with no ``registry_url`` is not
    refused work that never touches the catalog. Tests monkeypatch this
    function to inject fakes."""
    return SubprocessDvcOps(
        timeouts=config.timeouts,
        reporter=reporter,
        aws_profile_name=config.aws_profile_name,
    )


def _resolve_fast_sync_ops(config: Config) -> FastSyncOps | None:
    """Build production ``SubprocessFastSyncOps`` from config.
    Tests monkeypatch this function to inject fakes.

    Probes ``_s3.available()`` because ``mintd._s3`` imports cleanly even
    when boto3 is unavailable. Without this probe we'd hand back a fast-sync
    instance whose first network call would crash.
    """
    if not _s3.available():
        logger.warning("fast-sync unavailable: boto3 is not importable")
        return None
    from ._fast_sync_ops import SubprocessFastSyncOps
    return SubprocessFastSyncOps(aws_profile_name=config.aws_profile_name)


def _require_fast_sync_ops(config: Config) -> FastSyncOps:
    """Resolve fast-sync for `data pull` / `data clone`, or fail.

    Fails ONLY when boto3 is not importable -- the one degraded case
    `_resolve_fast_sync_ops` has. boto3 is a required dependency, so that
    state is a broken install and never a supported configuration; both
    callers exit 2, the posture a missing bundled `dvc` already takes.

    There used to be a third option. `data_ops.data_pull` carried a
    `fast_sync_ops is None` branch that issued one blanket `dvc pull` and
    then reported the number of targets REQUESTED as the number landed --
    `pulled 0` on a pull-all that fetched a file, `pulled 1` on a targeted
    pull that fetched nothing -- with no warning at all under `--json`. It
    was DELETED, not flag-gated: it also skipped pull-all discovery,
    per-target classification, checkout-before-pull and the entire error
    accounting, and its blanket `dvc pull` re-entered two DVC bugs
    `data_ops` carries explicit workarounds for. No lab environment runs
    mintd without boto3, so there is nothing for a
    flag to serve.

    An error, not a warning: `warn` is json-suppressed, which is how the
    deleted lane stayed completely invisible to a `--json` consumer.
    """
    fast_sync_ops = _resolve_fast_sync_ops(config)
    if fast_sync_ops is None:
        raise MintdError(
            "mintd's boto3 dependency is missing — reinstall mintd",
            hint="pip install 'dvc[s3]'",
            exit_code=2,
        )
    return fast_sync_ops


def _resolve_s3_listing_ops(config: Config):
    """Return the listing callable; tests monkeypatch this seam.

    Probes boto3 like _resolve_fast_sync_ops. Returns None when boto3
    isn't importable so the handler can emit a clean "boto3 unavailable"
    error instead of crashing on the first network call.
    """
    if not _s3.available():
        logger.warning("data ls unavailable: boto3 is not importable")
        return None
    return list_product_objects


def _resolve_cache_ops(config: Config):
    """Return the S3 client factory for the repo file cache (S3) verbs; tests
    monkeypatch this seam to inject a moto client. Probes boto3 like
    ``_resolve_fast_sync_ops`` so a missing dependency yields a clean
    ``reporter.error`` + exit 2 instead of a first-call crash."""
    if not _s3.available():
        logger.warning("cache unavailable: boto3 is not importable")
        return None
    return _s3.create_client


def _resolve_git_ops(config: Config, reporter: Optional[Reporter] = None) -> RegistryGitOps:
    """Build production ``SubprocessRegistryGitOps`` from config.
    Tests monkeypatch this function to inject fakes.
    """
    return SubprocessRegistryGitOps(timeouts=config.timeouts, reporter=reporter)


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def _handle_check(args: argparse.Namespace) -> int:
    if args.staged:  # offline and fast: no catalog, no S3, no dvc
        if args.upgrades:  # a flag that did nothing would read as checked
            raise SystemExit("mintd check: --upgrades doesn't go with --staged")
        from .check import check_staged

        return _render_findings(check_staged(args.path), json_out=args.json_out)
    config = Config.load()
    client: CatalogClient | None = None
    # Resolved for every check, not just --upgrades: an enclave consumer's
    # approved products need the catalog to validate, and release and register
    # already validate them. Leaving plain check weaker would mean "check is
    # green" and "release will not be blocked" stop meaning the same thing.
    try:
        client = _resolve_catalog_client(config)
    except ConfigError:
        # Let the manifest walker emit `catalog_unresolved` findings —
        # surface what's missing without pre-validating.
        client = None
    # S3 by default, on every output dvc pushes, as release checks; only a version-aware S3 remote is asked. Without
    # --remote, S3 that can't be asked (no credentials, a missing profile, every request refused, none answered, git
    # unreadable) is a note; any other pin S3 refused or didn't answer stays an error.
    def check(remote: bool) -> list[CheckFinding]:
        return check_project(args.path, upgrades=args.upgrades, client=client, remote=remote, all_outs=True,
                             aws_profile=config.aws_profile_name)

    if args.remote or args.local:
        return _render_findings(check(args.remote), json_out=args.json_out)
    from ._registry_git_ops import GitOpError

    try:
        findings = [_s3_note(f.message, f.hint) if f.kind == "remote_unreadable" else f
                    for f in check(True) if f.kind != "remote_not_checked"]
    except GitOpError as exc:  # the S3 check reads HEAD
        said = (exc.stderr or str(exc)).strip().splitlines()[-1:] or [""]
        findings = [*check(False), _s3_note(f"git can't read the project ({said[0]})")]
    return _render_findings(findings, json_out=args.json_out)


def _s3_note(why: str, hint: str | None = None) -> CheckFinding:
    """Plain check's note when it can't ask S3, with the fix the error it stands for would give: the local result
    stands."""
    return CheckFinding(severity="info", section="producer", kind="remote_not_checked",
                        message=f"{why}; S3 not checked (mintd check --remote requires it)", hint=hint)


def _handle_init(args: argparse.Namespace) -> int:
    from ._config import Config
    from ._console import Reporter
    from .init import (
        _prompt_classification,
    )

    reporter = getattr(args, "_reporter", None) or Reporter()
    # Slice 30 P1 (reviewer-flagged): enclave projects don't use DVC storage
    # wiring and must not require a TTY. Skip the classification prompt.
    classification: str | None = None
    slug: str | None = None
    if args.project_type != "enclave":
        classification, slug = _prompt_classification(reporter=reporter)

    try:
        config = Config.load()
    except Exception:
        config = Config()  # type: ignore[call-arg]
    bucket = config.storage_bucket_prefix
    endpoint = config.storage_endpoint
    # Slice 30: write the AWS profile into .dvc/config so consumers
    # running raw `dvc pull` (outside mintd) pick up the right
    # credentials. Config.aws_profile_name returns "mintd" iff the shared
    # credentials file ($AWS_SHARED_CREDENTIALS_FILE when set, else
    # ~/.aws/credentials) has a [mintd] section; otherwise None.
    profile = config.aws_profile_name

    project_path, written = init_project(
        project_type=args.project_type,
        name=args.name,
        target_dir=args.path,
        language=args.lang,
        use_current_repo=args.use_current_repo,
        force=args.force,
        classification=classification,
        slug=slug,
        bucket=bucket,
        endpoint=endpoint,
        profile=profile,
        reporter=reporter,
        timeout=config.timeouts.fast,
    )
    # Render paths relative to cwd when possible so the user sees the subdir.
    from ._paths import inside

    cwd = Path.cwd()
    rel = inside(cwd, project_path, read="follow", root_ok=True) or project_path
    for p in written:
        print(f"created: {inside(cwd, p, read='follow', root_ok=True) or p}")
    print("initialized: git")
    if args.project_type in {"data", "code", "project"}:
        print("initialized: dvc")
    if str(rel) != ".":
        print(f"Next: cd {rel}")
    return 0


def _handle_data_pull(args: argparse.Namespace) -> int:
    # Friendly redirect when run outside a DVC project. Without this probe,
    # users hit `mintd data pull <name>` from anywhere and get the raw
    # `dvc pull failed (exit 253): ERROR: you are not inside of a DVC
    # repository` — they're confusing `pull` (refresh own data) with
    # `import` (declare and fetch from registry).
    if (refused := refused_pull_arg(args.dvc_args)) is not None:
        args._parser.error(f"--dvc-arg={refused} isn't passed to dvc pull, which takes only {', '.join(PULL_DVC_ARGS)} "
                           "this way: its --force deletes changed files no cache holds, without asking")
    name_hint = args.targets[0] if args.targets else "<name>"
    project_path = _require_project(
        args.path,
        hint=f"mintd data pull refreshes this project's tracked data\n"
             f"to get a published product: mintd clone {name_hint}",
    )
    reporter = args._reporter
    config = Config.load()
    dvc_ops = _resolve_dvc_ops(config, reporter)
    fast_sync_ops = _require_fast_sync_ops(config)
    summary = data_pull(
        project_path=project_path,
        targets=args.targets or None,
        dvc_ops=dvc_ops,
        fast_sync_ops=fast_sync_ops,
        remote=args.remote,
        jobs=args.jobs,
        extra_dvc_args=args.dvc_args or None,
        reporter=reporter,
        aws_profile_name=config.aws_profile_name,
    )
    if summary.error_count:
        # Targets data_pull did not land in the workspace. Each was already
        # reported via reporter.error with its own hint inside data_pull;
        # summarize and exit non-zero so scripts/CI can't mistake a partial
        # pull for success.
        if reporter.json_mode:
            reporter.result({
                "pulled": summary.targets_pulled,
                "bytes": summary.total_bytes,
                "elapsed_s": round(summary.elapsed_s, 2),
                "errors": summary.error_count,
            })
        else:
            reporter.error(
                f"pull incomplete: {summary.error_count} target(s) failed, "
                f"{summary.targets_pulled} file(s) pulled",
                hint="each failed target's error above says what to do next",
            )
        return 1
    if summary.total_bytes:
        msg = (
            f"✓ pulled {summary.targets_pulled} file(s) "
            f"({_human_bytes(summary.total_bytes)}) in {_format_duration(summary.elapsed_s)}"
        )
    else:
        msg = f"✓ pulled {summary.targets_pulled} file(s) in {_format_duration(summary.elapsed_s)}"
    if reporter.json_mode:
        reporter.result({
            "pulled": summary.targets_pulled,
            "bytes": summary.total_bytes,
            "elapsed_s": round(summary.elapsed_s, 2),
        })
    else:
        reporter.success(msg)
    return 0


def _skipped_line(skipped: list[str]) -> str:
    """The warning naming every pointer DVC skips because of .gitignore."""
    it = "it" if len(skipped) == 1 else "them"
    return f"skipped {', '.join(skipped)}: DVC never pushes or pulls {it}, because .gitignore rules exclude {it}"


def _put_back_lines(done: PutBack) -> list[str]:
    """What a push that isn't verified did with the pointer files it rewrote (``put_back_unverified``)."""
    return [line for files, line in (
        (done.back, f"put back as before the push: {abbreviate(done.back)}; the rerun re-attaches what reached S3"),
        (done.left, f"left as is, since someone else changed or deleted it during the push: {abbreviate(done.left)}"),
        (done.failed, "couldn't be put back, so they still hold what the push wrote; rerun mintd data push before "
                      f"committing: {abbreviate(done.failed)}"),
    ) if files]


def _judged(reporter: Reporter, prepared: Prepared, pointers: list[str] | None, uploaded_nothing: bool,
            git_ops: RegistryGitOps, root: Path) -> Gate:
    """``judge``'s verdict on this push. A check that doesn't finish (S3 refuses its HEADs, Ctrl-C, any
    error) leaves the push unverified too, so the pointer files it rewrote go back first, and it says so."""
    try:
        head: dict[str, str | None] = {}
        for p in pointers or []:
            try:
                head[p] = git_ops.head_text(root, p)
            except GitOpError:
                head[p] = None  # unreadable: judge every out it records
        return judge_push(prepared, pointers, head=head, dvc_uploaded_nothing=uploaded_nothing)
    except BaseException as e:
        lines = _put_back_lines(put_back_unverified(prepared))
        if isinstance(e, S3AccessDenied):
            raise MintdError(f"S3 refused to show the pinned versions: {e}",
                             hint="\n".join([*lines, "check AWS credentials: mintd config validate"])) from e
        for line in lines:
            reporter.warn(line)
        raise


def _unverified(reporter: Reporter, gate: Gate, prepared: Prepared, remote: str, git_ops: RegistryGitOps,
                root: Path, skipped: list[str]) -> int:
    """The push isn't verified: put back the pointer files it rewrote, say so, exit 1."""
    done = put_back_unverified(prepared)
    if reporter.json_mode:
        try:
            pointers: list[str] | None = [p for p in git_ops.uncommitted_pointers(root) if p not in skipped]
        except GitOpError:
            pointers = None
        reporter.result({"remote": remote, "verify": gate.counts, "errors": gate.lines,
                         "uncommitted_pointers": pointers, "put_back": done.back, "left_as_is": done.left,
                         "not_put_back": done.failed})
        return 1
    reporter.error(
        f"the push isn't verified on {gate.location}: " + "; ".join(gate.lines),
        hint="\n".join([*_put_back_lines(done),
                        "nothing was committed. Re-run mintd data push; if a file is named as not in this push, push it too"]),
    )
    return 1


def _handle_data_push(args: argparse.Namespace) -> int:
    reporter = getattr(args, "_reporter", None) or Reporter()
    config = Config.load()
    dvc_ops = _resolve_dvc_ops(config, reporter)
    # dvc runs from the project it finds by walking up to `.dvc/`; targets are
    # read relative to where the user typed them.
    root = dvc_root(Path.cwd())
    try:
        with reporter.status("Pushing data to DVC..."):
            summary = data_push(
                project_path=root,
                cwd=Path.cwd(),
                targets=args.targets or None,
                dvc_ops=dvc_ops,
                remote=args.remote,
                jobs=args.jobs,
                aws_profile=config.aws_profile_name,
                memo_path=config.resolved_cache_dir() / "proven-versions.sqlite",
            )
    except S3AccessDenied as e:
        raise MintdError(
            f"S3 refused to show the pinned versions, so the push can't be checked: {e}",
            hint="check AWS credentials: mintd config validate",
        ) from e
    # Importers read the producer's pushed commit, never this working tree,
    # and a version-aware push writes S3 version IDs into exactly these files,
    # so a pointer that differs from HEAD is one no importer can see yet.
    # None, not []: a JSON reader must not mistake "git could not answer"
    # (outside a repo, say) for a clean tree, and `warn` is silent under --json.
    git_ops = _resolve_git_ops(config)
    # DVC never collects a .dvc file that .gitignore excludes, so it never
    # pushes or pulls one: say which ones were left out, and keep them out of
    # the check and the commit, which read git status rather than DVC's view.
    skipped = gitignored_pointers(root)
    if skipped:
        reporter.warn(_skipped_line(skipped))
    pointers: list[str] | None
    try:
        pointers = [p for p in git_ops.uncommitted_pointers(root) if p not in skipped]
    except GitOpError as exc:
        reporter.warn(f"could not check .dvc / dvc.lock files against HEAD: {exc.stderr.strip() or exc}")
        pointers = None
    found = pointers
    outcome: PointerCommit | None = None
    unpushed: tuple[int, str] | None = None
    gate = None
    prepared = summary.verification
    if prepared is not None:
        # The only verdict that may print a ✓ on a version-aware remote: every
        # pinned version this push answers for resolves and holds its bytes.
        for line in prepared.report:
            reporter.info(line)
        gate = _judged(reporter, prepared, pointers, summary.up_to_date, git_ops, root)
        if not gate.ok:
            return _unverified(reporter, gate, prepared, summary.remote, git_ops, root, skipped)
    if pointers and not args.no_commit:
        with reporter.status("Committing and pushing pointer files..."):
            outcome = commit_pushed_pointers(
                root, pointers, git_ops=git_ops, remote=args.remote,
                selection=summary.selection, cwd=Path.cwd(),
                frozen=gate.frozen if gate is not None else None,
            )
        if outcome.state not in ("left", "blocked"):
            try:
                pointers = [p for p in git_ops.uncommitted_pointers(root) if p not in skipped]
            except GitOpError:
                pointers = None
    elif pointers == []:
        # Nothing to commit, but a pointer commit a rejected push left local
        # still reaches no importer: no ✓ while the branch is ahead of its upstream.
        try:
            info = git_ops.branch_info(root)
        except GitOpError:
            info = None
        if info and info.ahead:
            same_name = info.merge_ref is not None and info.merge_ref.removeprefix("refs/heads/") == info.branch
            unpushed = (info.ahead, f"{info.remote}/{info.branch}" if same_name else "any remote")

    if found is None:
        state = "unchecked"
    elif not found:
        state = "unpushed" if unpushed else "clean"
    elif outcome is None:
        state = "skipped"
    else:
        state = outcome.state
    failed = state in ("blocked", "commit_failed", "push_failed")
    # Re-check the judged bytes before any ✓ or advice to commit by hand,
    # --no-commit and nothing-to-commit included: what was verified is what
    # is on disk. A commit made checks its own blobs instead.
    drifted = gate.drifted(root) if gate is not None and (outcome is None or outcome.state == "left") else []
    if drifted:
        reporter.error(
            f"{abbreviate(drifted)} changed while the push was being checked",
            hint="re-run mintd data push",
        )
        return 1

    if reporter.json_mode:
        reporter.result(
            {
                "remote": summary.remote,
                "pushed": summary.pushed,
                "bytes": summary.bytes,
                "elapsed_s": round(summary.elapsed_s, 2),
                "up_to_date": summary.up_to_date,
                "uncommitted_pointers": pointers,
                **({"verify": gate.counts} if gate is not None else {}),
                "git": {
                    "state": state,
                    "commit": outcome.commit if outcome else None,
                    "pushed_to": outcome.pushed_to if outcome else None,
                    "reason": (outcome.reason if outcome else None)
                    or (f"{unpushed[0]} commit(s) not on {unpushed[1]}" if unpushed else None),
                    "blocked": list(outcome.blocked) if outcome else [],
                    "note": outcome.note if outcome else None,
                },
            },
            pretty=_pretty_data_push,
        )
        return 1 if failed else 0

    remote_clause = f" → s3://{summary.remote}"
    duration = _format_duration(summary.elapsed_s)
    if gate is not None:
        line = f"{gate.success_line} in {duration}"
    elif summary.up_to_date:
        line = f"already up to date{remote_clause} in {duration}"
    else:
        count_clause = (
            f" {summary.pushed} object(s)" if summary.pushed is not None else ""
        )
        size_clause = (
            f" ({_human_bytes(summary.bytes)})" if summary.bytes else ""
        )
        line = f"pushed{count_clause}{size_clause}{remote_clause} in {duration}"
    if found is None:
        # The warning above says why: no ✓ over pointers nobody checked.
        reporter.success(line)
    elif not found:
        if unpushed:
            reporter.warn(
                f"{line}, but {unpushed[0]} commit(s) on this branch are not on {unpushed[1]} yet "
                "— git push; importers read your pushed commit"
            )
        else:
            reporter.success(f"✓ {line}")
    elif outcome is None or outcome.state == "left":
        reporter.warn(
            f"{line}, but these pointer files differ from the last commit: "
            f"{', '.join(found)} — commit and push them; importers read your pushed commit, not these files"
        )
        if outcome is not None:
            reporter.warn(f"not committed: {outcome.reason}")
    elif outcome.state == "blocked":
        reporter.error(
            f"{line}, but nothing was committed: importers could not pull what these "
            f"pointer files record: {abbreviate(list(outcome.blocked))}",
            hint="the data is on S3. Push the named outputs too (mintd data push <path>); "
                 "re-record a damaged folder with `dvc commit -f <its .dvc file or stage>` "
                 "and push again; or pass --no-commit to leave git alone",
        )
    elif outcome.state == "commit_failed":
        reporter.error(
            f"{line}; the data is on S3, but git commit failed: {outcome.reason}",
            hint=(
                f"git -C {shlex.quote(str(root))} commit -m {shlex.quote(COMMIT_MESSAGE)} -- "
                f"{' '.join(shlex.quote(p) for p in found)} && git -C {shlex.quote(str(root))} push"
            ),
        )
    elif outcome.state == "push_failed":
        reporter.error(
            f"{line}; the data is on S3 and committed locally as {outcome.commit}, "
            f"but git push failed: {outcome.reason}",
            hint=outcome.hint,
        )
    else:
        earlier = f" with {outcome.earlier} earlier unpushed commit(s)" if outcome.earlier else ""
        reporter.success(
            f"✓ {line}; committed {outcome.commit} ({abbreviate(list(outcome.pointers))}) "
            f"and pushed it to {outcome.pushed_to}{earlier}"
        )
        if outcome.note:
            reporter.info(outcome.note)
    return 1 if failed else 0


def _share_boto3_available() -> None:
    """Probe ``_s3.available()`` with the same posture as ``_resolve_fast_sync_ops``:
    a clean error + exit 2, never a traceback from a later
    ``_s3.create_client`` call whose ``boto3`` is ``None``."""
    if not _s3.available():
        logger.warning("share unavailable: boto3 is not importable")
        raise MintdError(
            "share requires boto3, which is not installed",
            hint="install it: pip install 'dvc[s3]'",
            exit_code=2,
        )


def _handle_share_put(args: argparse.Namespace) -> int:
    reporter = getattr(args, "_reporter", None) or Reporter()
    config = Config.load()
    _share_boto3_available()
    user, source = resolve_share_user(config)
    if source == "author":
        reporter.info(
            f"💡 sharing as '{user}' — set share_user in "
            "~/.config/mintd/config.yaml to pin this"
        )
    result = share_put(
        local_path=args.file,
        user=user,
        config=config,
        reporter=reporter,
        as_value=args.as_value,
    )
    if reporter.json_mode:
        reporter.result(
            {
                "shared": result.name,
                "key": result.key,
                "ref": result.ref,
                "bytes": result.bytes,
                "elapsed_s": round(result.elapsed_s, 2),
            }
        )
    else:
        reporter.success(
            f"✓ shared {result.name} ({_human_bytes(result.bytes)}) → "
            f"{result.key} in {_format_duration(result.elapsed_s)}"
        )
        # The line a teammate runs to grab it — the point of the share.
        # reporter.success (not info): visible at default verbosity, still
        # suppressed under --json (the ref rides the json payload above).
        reporter.success(f"  fetch it with: mintd share get {result.ref}")
    return 0


def _handle_share_get(args: argparse.Namespace) -> int:
    reporter = getattr(args, "_reporter", None) or Reporter()
    config = Config.load()
    _share_boto3_available()
    result = share_get(
        ref=args.ref,
        config=config,
        reporter=reporter,
        out=args.out,
    )
    if reporter.json_mode:
        reporter.result(
            {
                "got": result.name,
                "ref": result.ref,
                "dest": str(result.dest),
                "bytes": result.bytes,
                "elapsed_s": round(result.elapsed_s, 2),
            }
        )
    else:
        reporter.success(
            f"✓ got {result.name} ({_human_bytes(result.bytes)}) → "
            f"{result.dest} in {_format_duration(result.elapsed_s)}"
        )
    return 0


def _require_enclave(manifest: Path) -> None:
    """Stop a verb that reads an enclave's manifest before it reads the catalog or runs
    dvc, when there is none: an enclave project has ``enclave_manifest.yaml`` at its root,
    or the file ``--manifest`` names. ``enclave add`` writes one, so it alone runs anywhere."""
    if not manifest.is_file():
        raise MintdError(
            f"not inside an enclave project (no {manifest.name} at {manifest.resolve().parent})",
            hint="run this in the enclave's folder, or pass --manifest <path>\n"
                 "to start an enclave: mintd init enclave <name>",
        )


def _require_project(project_path: Path, *, hint: str, or_above: bool = False) -> Path:
    """Stop a verb that works on a project before it reads the catalog or runs
    dvc, when ``project_path`` isn't one: a mintd project has ``.dvc/`` at its
    root. Pull and the cache verbs take their ``--path`` as that root. With
    ``or_above`` (import, which runs anywhere in a project, as dvc does), the
    project may be any folder above, found by ``dvc_root`` as dvc finds it.
    Returns the project's root."""
    resolved = project_path.resolve()
    root = dvc_root(resolved) if or_above else resolved
    if not (root / ".dvc").is_dir():
        where = f"{resolved} or above" if or_above else str(resolved)
        raise MintdError(f"not inside a mintd project (no .dvc/ at {where})", hint=hint)
    return root


def _cache_project_preflight(args: argparse.Namespace) -> tuple[Reporter, Path, Config, Any]:
    """Shared preflight for the three cache verbs: project probe + config +
    boto3-backed factory. Returns ``(reporter, project_path, config, factory)``."""
    reporter = args._reporter
    project_path = _require_project(
        args.path,
        hint="the repo file cache (S3) lives in a project's own bucket prefix\ncd into the project\n"
             "for an ad-hoc handoff: mintd share put",
    )
    config = Config.load()
    factory = _resolve_cache_ops(config)
    if factory is None:
        raise MintdError(
            "the repo file cache (S3) requires boto3, which is not installed",
            hint="install it: pip install 'dvc[s3]'",
            exit_code=2,
        )
    return reporter, project_path, config, factory


def _handle_cache_push(args: argparse.Namespace) -> int:
    reporter, project_path, config, factory = _cache_project_preflight(args)
    summary = cache_push(
        project_path=project_path,
        paths=args.paths,
        config=config,
        reporter=reporter,
        remote=args.remote,
        jobs=args.jobs,
        dry_run=args.dry_run,
        s3_client_factory=factory,
    )
    return _render_cache_push(summary, reporter)


def _render_cache_push(summary: CachePushSummary, reporter: Reporter) -> int:
    failed = summary.failed
    for o in failed:
        reporter.error(
            f"upload failed for {o.rel}: {o.reason}",
            hint=o.hint,
        )
    if reporter.json_mode:
        reporter.result(
            {
                "cached": summary.total,
                "uploaded": summary.uploaded,
                "unchanged": summary.unchanged,
                "failed": len(failed),
                "bytes": summary.uploaded_bytes,
                "prefix": summary.key_prefix,
                "dry_run": summary.dry_run,
                "elapsed_s": round(summary.elapsed_s, 2),
            }
        )
        return 1 if failed else 0
    if failed:
        reporter.error(
            f"push incomplete: {len(failed)} file(s) failed, "
            f"{summary.uploaded} uploaded, {summary.unchanged} unchanged",
            hint="each failed file has a targeted retry command above",
        )
        return 1
    verb = "would upload" if summary.dry_run else "uploaded"
    dur = _format_duration(summary.elapsed_s)
    dest = f" → s3://{summary.bucket}/{summary.key_prefix}/"
    reporter.success(
        f"✓ pushed {summary.total} file(s) to the repo file cache (S3) "
        f"({_human_bytes(summary.uploaded_bytes)} · {summary.uploaded} {verb}, "
        f"{summary.unchanged} unchanged){'' if summary.dry_run else dest} in {dur}"
    )
    if not summary.dry_run and summary.uploaded:
        reporter.success(
            "💡 the repo file cache (S3) is durable but unpinned — for versioned, "
            "citable outputs use: mintd data push"
        )
    return 0


def _handle_cache_pull(args: argparse.Namespace) -> int:
    reporter, project_path, config, factory = _cache_project_preflight(args)
    summary = cache_pull(
        project_path=project_path,
        config=config,
        reporter=reporter,
        paths=args.paths,
        remote=args.remote,
        jobs=args.jobs,
        force=args.force,
        s3_client_factory=factory,
    )
    return _render_cache_pull(summary, reporter)


def _render_cache_pull(summary: CachePullSummary, reporter: Reporter) -> int:
    failed = summary.failed
    for o in failed:
        reporter.error(f"pull failed for {o.rel}: {o.reason}", hint=o.hint)
    skipped = summary.skipped_existing
    for o in skipped:
        reporter.warn(f"kept local (differs, not overwritten): {o.rel} — {o.hint}")
    if reporter.json_mode:
        reporter.result(
            {
                "pulled": summary.pulled,
                "unchanged": summary.unchanged,
                "skipped_existing": len(skipped),
                "failed": len(failed),
                "bytes": summary.pulled_bytes,
                "paths": summary.paths,
                "elapsed_s": round(summary.elapsed_s, 2),
            }
        )
        return 1 if failed else 0
    if failed:
        reporter.error(
            f"pull incomplete: {len(failed)} file(s) failed, "
            f"{summary.pulled} pulled, {summary.unchanged} unchanged, "
            f"{len(skipped)} kept-local",
            hint="a refused key is an admin conversation; retry after it is cleaned up",
        )
        return 1
    if summary.pulled == 0 and summary.unchanged == 0 and not skipped:
        # empty listing already warned + returned exit 0 in the ops layer
        return 0
    skip_note = f", {len(skipped)} kept-local (use --force to overwrite)" if skipped else ""
    reporter.success(
        f"✓ pulled {summary.pulled} file(s) from the repo file cache (S3) "
        f"({_human_bytes(summary.pulled_bytes)}) to their repo paths"
        f"{skip_note} in {_format_duration(summary.elapsed_s)}"
    )
    reporter.success(
        "💡 the repo file cache (S3) is not DVC-tracked — 'mintd data pull' "
        "handles the versioned outputs"
    )
    return 0


def _handle_cache_ls(args: argparse.Namespace) -> int:
    reporter, project_path, config, factory = _cache_project_preflight(args)
    repo = resolve_repo_remote(project_path, args.remote)
    with reporter.status("Listing the repo file cache (S3)..."):
        _keys, result = select_cache_objects(
            project_path, repo, args.paths, verb="ls",
            aws_profile_name=config.aws_profile_name, factory=factory,
        )

    payload = _data_ls_payload("cache", result, include_versions=False)
    # Overwrite the built-in `mintd data pull` hint with the cache-pull one. Keys
    # are full repo paths and cache pull takes a file's path, so name the file,
    # quoted so a path with a space pastes as one.
    first_file = next((o for o in result.objects if not o.is_dir), None)
    if first_file is not None:
        payload["hint"] = f"mintd cache pull {shlex.quote(first_file.key)}"
    no_truncate = getattr(args, "no_truncate", False)
    reporter.result(
        payload,
        pretty=lambda p: _pretty_data_ls(
            p, name="cache", versions=False, no_truncate=no_truncate,
        ),
    )
    return 0


def _data_add_hint(error: DvcOpError, path: Path) -> str:
    """`dvc add`'s failure as advice. dvc won't write a pointer git ignores: under results/ (read from the project's
    root, the folder holding .dvc/), which the scaffold commits with git, that is the rule; elsewhere data belongs
    under data/, whose pointers the scaffold lets git keep."""
    if "is git-ignored" not in str(error):
        return "check the path exists inside a DVC project; 'mintd init' scaffolds one"
    full = path.resolve()
    root = next((p for p in full.parents if (p / ".dvc").is_dir()), None)
    if root is not None and full.relative_to(root).parts[:1] == ("results",):
        return f"results/ is committed with git, not DVC\nto commit it: git add {shlex.quote(path.as_posix())}"
    return "git ignores this path's pointer, so DVC won't write it\nput data under data/, where git keeps the pointers"


def _handle_data_add(args: argparse.Namespace) -> int:
    reporter = getattr(args, "_reporter", None) or Reporter()
    config = Config.load()
    dvc_ops = _resolve_dvc_ops(config, reporter)
    with _hint(DvcOpError, lambda e: _data_add_hint(e, args.path)):
        produced = data_add(args.path, project_path=Path("."), dvc_ops=dvc_ops)
    print(str(produced))
    return 0


def _handle_data_schema_generate(args: argparse.Namespace) -> int:
    from .schema_ops import (
        ColumnNamesLookLikeData,
        SchemaExtraNotInstalled,
        find_project_root,
        generate_schema_file,
    )

    reporter = getattr(args, "_reporter", None) or Reporter()
    with _hint(FileNotFoundError, "cd into a mintd project (one with metadata.json), or pass --project-dir"):
        project_dir = args.project_dir or find_project_root()

    data_dir = args.data_dir or (project_dir / "data" / "final")
    output = args.output or (project_dir / "schemas" / "v1" / "schema.json")

    with (
        _hint((ValueError, RuntimeError), "check file format support (.dta, .csv, .json, .parquet) and integrity"),
        _hint(ColumnNamesLookLikeData),  # a ValueError, but it names its own fix
        _hint(FileNotFoundError, f"add supported data files under {data_dir} or pass --data-dir"),
        _hint(SchemaExtraNotInstalled, _reinstall_hint()),
        reporter.status("Generating schema..."),
    ):
        generate_schema_file(
            data_dir, output, recursive=args.recursive,
            allow_numeric_column_names=args.allow_numeric_column_names,
        )

    reporter.success(f"Schema saved to: {output}")
    return 0


def _handle_data_verify(args: argparse.Namespace) -> int:
    reporter = getattr(args, "_reporter", None) or Reporter()
    config = Config.load()
    dvc_ops = _resolve_dvc_ops(config, reporter)
    with _hint(DvcOpError, "for DVC's own output, run in the project:\ndvc status -v"), reporter.status("Verifying DVC data..."):
        status_map = data_verify(
            project_path=args.path,
            targets=args.targets or None,
            dvc_ops=dvc_ops,
        )
    if not status_map:
        print("clean")
        return 0
    dirty = False
    for path, status in sorted(status_map.items()):
        print(f"{path}: {status}")
        if status != "clean":
            dirty = True
    return 1 if dirty else 0


def _handle_data_remove(args: argparse.Namespace) -> int:
    reporter = getattr(args, "_reporter", None) or Reporter()
    config = Config.load()
    dvc_ops = _resolve_dvc_ops(config, reporter)
    with _hint(DvcOpError, "check the name; 'mintd data verify' lists tracked outputs"):
        left = data_remove(args.name, project_path=Path("."), dvc_ops=dvc_ops)
    print(f"removed: {args.name}")
    if not left:
        return 0
    def shown(paths: list[str]) -> str:
        return ", ".join(f"{p}/" if Path(p).is_dir() else p for p in paths)

    reporter.info(f"DVC no longer tracks it; the data stays on disk: {shown(left)}")
    # dvc remove also drops the pointer's .gitignore line, so git may now see
    # the data as untracked, ready for the next `git add` to commit it.
    # Untracked: what git lists, less what it ignores and what HEAD tracks.
    try:
        git = _resolve_git_ops(config, reporter)
        tracked = set(git.head_files(Path("."))) if git.has_commit(Path(".")) else set()
        untracked = set(git.listed_files(Path("."), left)) - set(git.ignored_files(Path("."), left)) - tracked
    except GitOpError:  # not a git repository, or git failed: nothing to warn about
        untracked = set()
    seen = [p for p in left if any(f == p or f.startswith(f"{p}/") for f in untracked)]
    if seen:
        reporter.warn(f"git now sees {len(untracked)} file(s) in {shown(seen)} as untracked: a `git add` would commit them")
        reporter.warn(f"to keep them out: delete them, or add {shown(seen)} to .gitignore")
    return 0


def _handle_data_ls(args: argparse.Namespace) -> int:
    reporter = args._reporter
    config = Config.load()
    client = _resolve_catalog_client(config)
    listing_fn = _resolve_s3_listing_ops(config)
    if listing_fn is None:
        raise MintdError("boto3 not installed", hint="pip install 'boto3'", exit_code=2)

    entry = client.fetch(args.name)

    dumped = entry.model_dump()
    storage = dumped.get("storage") or {}
    bucket = storage.get("bucket") or ""
    prefix = storage.get("prefix") or ""
    endpoint = storage.get("endpoint") or ""
    versioning = bool(storage.get("versioning"))

    if not bucket or not endpoint:
        reporter.error(
            f"catalog entry {args.name!r} has no usable storage block",
            hint="an entry's storage is set when the product registers: ask the registry's maintainers to add it "
                 "(a registry pull request)",
        )
        return 1

    if not versioning:
        msg = "Not supported for md5-keyed remotes; clone the repo and read .dvc files."
        if args.json_out:
            reporter.result({"unsupported": msg, "bucket": bucket, "prefix": prefix})
        else:
            reporter.result(None, pretty=lambda _p: msg)
        return 1

    with (
        _hint(ValueError, exit_code=2),
        _hint(BucketNotFound, "check storage.bucket / storage.endpoint in the producer's metadata.json"),
        _hint(EndpointUnreachable, "check storage.endpoint in the producer's metadata.json, and your network"),
        reporter.status(f"Listing {args.name} on S3..."),
    ):
        result = listing_fn(
            bucket=bucket, prefix=prefix, endpoint=endpoint,
            sub_path=args.sub_path,
            recursive=args.recursive,
            include_versions=args.versions,
            aws_profile_name=config.aws_profile_name,
        )

    payload = _data_ls_payload(args.name, result, include_versions=args.versions)
    no_truncate = getattr(args, "no_truncate", False)
    reporter.result(
        payload,
        pretty=lambda p: _pretty_data_ls(
            p, name=args.name, versions=args.versions, no_truncate=no_truncate,
        ),
    )
    return 0

def _data_ls_payload(name: str, result: S3ListingResult, *, include_versions: bool) -> dict:
    objects = [
        {
            "key": o.key,
            "size": o.size,
            "last_modified": o.last_modified.isoformat(timespec="seconds") if o.last_modified else None,
            "version_count": o.version_count,
            "is_dir": o.is_dir,
        }
        for o in result.objects
    ]
    files = [o for o in result.objects if not o.is_dir]
    dirs = [o for o in result.objects if o.is_dir]
    payload: dict = {
        "name": name,
        "bucket": result.bucket,
        "prefix": result.prefix,
        "endpoint": result.endpoint,
        "objects": objects,
        # Counts and totals reflect FILES only (slice-31 review P1).
        "total_bytes": sum(o.size for o in files),
        "file_count": len(files),
        "dir_count": len(dirs),
    }
    # Slice-31 review P1a: hint must point at a file, not a directory.
    # Slice-31 review P1b: keys are relative to sub_path; prepend it so the
    # hint command works from the project root (where `mintd data pull`
    # expects paths).
    first_file = next((o for o in result.objects if not o.is_dir), None)
    if first_file is not None:
        sub = result.truncated_to_prefix or ""
        sub = sub.strip("/") + "/" if sub.strip("/") else ""
        full_key = sub + first_file.key
        payload["hint"] = f"mintd data pull {name} {full_key}"
    return payload

def _human_bytes(n: int) -> str:
    if n == 0:
        return "0 B"
    size: float = float(n)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024:
            return f"{size:.1f} {unit}".replace(".0", "")
        size /= 1024
    return f"{size:.1f} PB"


def _format_duration(seconds: float) -> str:
    """Human-readable elapsed time: '142ms', '12s', '3m05s'."""
    if seconds < 1:
        return f"{int(seconds * 1000)}ms"
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}m{secs:02d}s"

_DATA_LS_ROW_CAP = 50


def _pretty_data_ls(
    payload: dict, *, name: str, versions: bool, no_truncate: bool = False,
) -> str:
    lines = [f"s3://{payload['bucket']}/{payload['prefix']}"]
    if not payload["objects"]:
        lines.append("(no objects)")
        return "\n".join(lines)

    rows = payload["objects"]
    total_rows = len(rows)
    truncated = False
    if not no_truncate and total_rows > _DATA_LS_ROW_CAP:
        rows = rows[:_DATA_LS_ROW_CAP]
        truncated = True

    table = []
    header = "  %-60s %10s   %-20s"
    if versions:
        header += "   %-8s"
    row_fmt = "  %-60s %10s   %-20s"
    if versions:
        row_fmt += "   %8d"

    header_cols = ["key", "size", "modified"]
    if versions:
        header_cols.append("versions")
    table.append(header % tuple(header_cols))

    for o in rows:
        # Slice-31 review P1: CommonPrefixes keys ALREADY end in `/`;
        # don't add another or we render `data//`.
        # Cache-redteam P2: object keys are remote-controlled (any teammate /
        # `aws s3 cp` can plant one); neutralize control chars before writing
        # to stdout so a key can't forge table rows or inject ANSI. JSON mode
        # is already safe (json.dumps escapes control chars).
        key = neutralize_control_chars(o["key"])
        size = _human_bytes(o["size"]) if not o["is_dir"] else "-"
        modified = o["last_modified"] or "-"
        args_row = [key, size, modified]
        if versions:
            args_row.append(o["version_count"])
        table.append(row_fmt % tuple(args_row))

    if truncated:
        remaining = total_rows - _DATA_LS_ROW_CAP
        table.append(
            f"  ... and {remaining} more (use --no-truncate or --json for full listing)"
        )

    lines.extend(table)

    if truncated:
        summary_parts = [
            f"{_DATA_LS_ROW_CAP} of {payload['file_count']} file(s) shown, "
            f"{_human_bytes(payload['total_bytes'])} total"
        ]
    else:
        summary_parts = [
            f"{payload['file_count']} file(s), {_human_bytes(payload['total_bytes'])} total"
        ]
    if payload.get("dir_count"):
        summary_parts.append(f"{payload['dir_count']} subdir(s)")
    lines.append("\n" + ", ".join(summary_parts) + ".")

    if "hint" in payload:
        # Use the payload's pre-computed hint (already targets the first
        # FILE, not a directory — slice-31 review P1).
        # Cache-redteam P2: the hint embeds a remote-controlled key; neutralize
        # so the suggested command can't carry a smuggled newline/ANSI.
        lines.append(
            f"\n💡 Download a single file:\n   {neutralize_control_chars(payload['hint'])}"
        )
    return "\n".join(lines)


def _handle_data_clone(args: argparse.Namespace) -> int:
    reporter = args._reporter
    t0 = time.monotonic()
    config = Config.load()
    effective_timeouts = _timeouts_for(config, args.timeout)

    client = _resolve_catalog_client(config)
    dvc_ops = SubprocessDvcOps(
        timeouts=effective_timeouts,
        reporter=reporter,
        aws_profile_name=config.aws_profile_name,
    )
    registry_git_ops = SubprocessRegistryGitOps(timeouts=effective_timeouts, reporter=reporter)
    fast_sync_ops = _require_fast_sync_ops(config)

    reporter.debug(f"resolved registry_url={config_ops.shown(config.registry_url)}")
    with (
        _hint(ValueError),
        _hint(
            UnknownProductPath,
            "pass --path with one of the tracked outputs listed above\n"
            "or pass --all to pull everything DVC tracks",
        ),
        _hint(ImportDestinationExists, "pass --dest <path> or remove the existing directory"),
        _hint(ProducerError, _producer_unreachable),
    ):
        clone_result = clone_and_pull_product(
            client, dvc_ops, registry_git_ops, fast_sync_ops,
            name=args.name,
            dest=args.dest,
            rev=args.rev,
            paths=args.paths or None,
            all_outputs=args.all_outputs,
            jobs=args.jobs,
            extra_dvc_args=args.dvc_args or None,
            reporter=reporter,
            aws_profile_name=config.aws_profile_name,
        )

    dest = clone_result.dest
    elapsed = time.monotonic() - t0
    primary = _read_primary_from_clone(dest)
    files, total_bytes = _measure_clone_result(dest)
    payload = {
        "dest": str(dest),
        "primary": primary,
        "elapsed_s": round(elapsed, 2),
        "files": files,
        "bytes": total_bytes,
        "rev": clone_result.rev,
        "remote_bucket": clone_result.remote_bucket,
    }
    rev_clause = f" @ {clone_result.rev[:7]}" if clone_result.rev else ""
    remote_clause = f" from s3://{clone_result.remote_bucket}" if clone_result.remote_bucket else ""
    size_clause = f" ({files} files, {_human_bytes(total_bytes)})" if files else ""
    if clone_result.pull_error_count:
        # The clone succeeded but the post-clone pull could not serve
        # every target — mirror
        # _handle_data_pull: no ✓ line, exit non-zero so scripts/CI can't
        # mistake a partial clone for success. Each failed target was
        # already reported via reporter.error with its own hint.
        if reporter.json_mode:
            payload["errors"] = clone_result.pull_error_count
            reporter.result(payload, pretty=_pretty_data_clone)
        else:
            reporter.error(
                f"cloned {args.name} → {dest.name}/ but pull incomplete: "
                f"{clone_result.pull_error_count} target(s) failed",
                hint="each failed target's error above says what to do next; "
                     f"run any retry command it gives inside {dest.name}/",
            )
        return 1
    if reporter.json_mode:
        reporter.result(payload, pretty=_pretty_data_clone)
    else:
        reporter.success(
            f"✓ cloned {args.name}{rev_clause}{remote_clause}{size_clause} "
            f"→ {dest.name}/ in {_format_duration(elapsed)}"
        )
    return 0


def _read_primary_from_clone(dest: Path) -> str | None:
    """Best-effort read of data_products.primary from the cloned metadata.json.
    Returns None if the file is missing or unreadable (e.g., in tests where
    `clone_and_pull_product` is stubbed and `dest` doesn't exist on disk).
    """
    primary = _cloned_metadata_entry(dest, fallback={}).get("data_products", {}).get("primary")
    return primary if isinstance(primary, str) else None


def _measure_clone_result(dest: Path) -> tuple[int, int]:
    """Sum file count and total bytes under dest, skipping the .git and
    .dvc trees. Returns (0, 0) if dest is unreadable (e.g., test stub).

    .dvc/ holds the local cache: every pulled byte exists there AND as its
    workspace materialization, so counting both doubled the ✓-line's
    files/bytes (e.g. 37 GB of product reported as 74.3 GB)."""
    from ._paths import rel as rel_to

    files = 0
    total = 0
    try:
        for p in dest.rglob("*"):
            if not p.is_file():
                continue
            # Skip clone metadata: .git internals and the .dvc dir
            # (cache/tmp/config) — neither is data product content.
            parts = rel_to(dest, p).split("/")
            if ".git" in parts or ".dvc" in parts:
                continue
            files += 1
            try:
                total += p.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return files, total


def _pretty_data_clone(payload: dict) -> str:
    """Render the clone-result summary footer."""
    lines = []
    if payload.get("primary"):
        lines.append(
            f"  primary: {payload['primary']}  "
            f"({payload['files']} files, {_human_bytes(payload['bytes'])})"
        )
    return "\n".join(lines) if lines else ""


def _pretty_data_push(payload: dict) -> str:
    """Render the push-result summary footer (non-json pretty mode)."""
    remote_clause = f" → s3://{payload['remote']}" if payload.get("remote") else ""
    if payload.get("up_to_date"):
        return f"✓ already up to date{remote_clause}"
    pushed = payload.get("pushed")
    count_clause = f" {pushed} object(s)" if pushed is not None else ""
    size_clause = f" ({_human_bytes(payload['bytes'])})" if payload.get("bytes") else ""
    return f"✓ pushed{count_clause}{size_clause}{remote_clause}"


def _import_summary(produced: list[Path]) -> dict:
    """Derive provenance + size facts from the produced `.dvc` files for the
    `data import` completion line (slice 38b). Best-effort: a non-import-shaped
    `.dvc` degrades to a count-only summary rather than raising. ``landed`` is
    where the import landed: the folder or file one pointer records, or the
    folder several share; ``dest`` is the first pointer's folder."""
    import yaml as _yaml

    pin: str | None = None
    repo: str | None = None
    total_bytes = 0
    file_count = 0
    for p in produced:
        try:
            dep = DataDependency.from_dvc_file(p)
            pin = pin or dep.contract_pin
            repo = repo or dep.producer_repo
        except Exception:
            pass
        try:
            raw = _yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            for out in raw.get("outs", []):
                total_bytes += int(out.get("size", 0) or 0)
                file_count += int(out.get("nfiles", 1) or 1)
        except Exception:
            file_count += 1
    dest = produced[0].parent if produced else None
    landed = [p.with_suffix("") for p in produced]
    where = (landed[0] if len(landed) == 1 else Path(os.path.commonpath(landed))) if landed else None
    return {
        "pin": pin,
        "producer_repo": repo,
        "file_count": file_count or len(produced),
        "total_bytes": total_bytes,
        "dest": str(dest) if dest else None,
        "landed": str(where) if where else None,
    }


def _handle_data_import(args: argparse.Namespace) -> int:
    # `--rev` contradicts "move to HEAD"; bumping every output at once is
    # not a thing. `--path` IS allowed with --bump (it selects the row),
    # but only one — silently bumping the first of several is the exact
    # last-writer-wins defect D-A killed.
    if args.bump and (args.rev or args.all_outputs):
        args._parser.error("--bump cannot be combined with --rev or --all")
    if args.bump and len(args.import_path) > 1:
        args._parser.error("--bump takes at most one --path")
    # Import adds a product to the project it runs in, from any folder inside
    # it (it has no --path), so outside one it stops here, before the catalog
    # lookup or any dvc call. It still runs from ".", as before.
    _require_project(
        Path("."),
        or_above=True,
        hint=f"mintd import adds a product to a project\nto get its code and primary: mintd clone {args.name}\n"
             f"to start a project: mintd init",
    )

    reporter = getattr(args, "_reporter", None) or Reporter()
    config = Config.load()
    config = config.model_copy(update={"timeouts": _timeouts_for(config, args.timeout)})
    client = _resolve_catalog_client(config)
    dvc_ops = _resolve_dvc_ops(config, reporter)
    dvc_args = list(args.dvc_args)
    if args.jobs:
        # `dvc import` takes `-j`; riding extra_args keeps the DvcOps
        # protocol (and its fakes) untouched.
        dvc_args.extend(["-j", str(args.jobs)])

    if args.bump:
        try:
            with (
                _hint(DvcOpError, "check connectivity then retry: mintd config validate"),
                reporter.status(f"Bumping {args.name}..."),
            ):
                result = bump_import(
                    client,
                    dvc_ops,
                    project_path=Path("."),
                    name=args.name,
                    path=args.import_path[0] if args.import_path else None,
                    extra_dvc_args=dvc_args or None,
                )
        except BumpBlocked as exc:
            return _render_bump_blocked(exc)
        if not result.changed:
            old = result.old_pin[:7] if result.old_pin else "?"
            if reporter.json_mode:
                reporter.result({"name": args.name, "changed": False, "pin": result.old_pin})
            else:
                reporter.success(f"✓ {args.name} up to date ({old})")
        else:
            old = result.old_pin[:7] if result.old_pin else "?"
            new = result.new_pin[:7] if result.new_pin else "?"
            if reporter.json_mode:
                reporter.result({
                    "name": args.name, "changed": True,
                    "old_pin": result.old_pin, "new_pin": result.new_pin,
                })
            else:
                reporter.success(f"✓ bumped {args.name}: {old} → {new}")
        return 0

    with (
        # `_require_repo_url`'s bare ValueError: `CatalogEntry` is
        # `extra="allow"` with no required fields, so an entry with no
        # `repository.github_url` reaches it.
        _hint(ValueError),
        # The containment guard's raise site: a leading slash in `--path`, or
        # a catalog entry carrying an absolute/`..` output path.
        _hint(UnknownProductPath, "pass --path relative to the producer's repo root"),
        # `--rev` with no `--path` reads the producer's metadata before dvc runs.
        _hint(ProducerError, _producer_unreachable),
        _hint(DvcOpError, "retry with --dvc-arg=-v for verbose DVC output"),
    ):
        produced = import_product(
            client,
            dvc_ops,
            args.name,
            cwd=Path("."),
            dest_root=args.dest_root,
            # `or None` is load-bearing: an empty list is not None, so
            # without it `_resolve_paths` returns [] and a plain import
            # exits 0 having written nothing (`data clone` carries the
            # same guard).
            path=args.import_path or None,
            rev=args.rev,
            all_outputs=args.all_outputs,
            force=args.force,
            extra_dvc_args=dvc_args or None,
            reporter=reporter,
            registry_git_ops=_resolve_git_ops(config),
        )
    summary = _import_summary(produced)
    if reporter.json_mode:
        reporter.result({**summary, "produced": [str(p) for p in produced]})
    else:
        pin = summary["pin"]
        prov = f" @ {pin[:7]}" if pin else ""
        size = f", {_human_bytes(summary['total_bytes'])}" if summary["total_bytes"] else ""
        dest = f" → {_landed(summary['landed'])}" if summary["landed"] else ""
        reporter.success(
            f"✓ imported {args.name}{prov} ({summary['file_count']} file(s){size}){dest}"
        )
    return 0


def _handle_data_list(args: argparse.Namespace) -> int:
    reporter = args._reporter
    if args.imported:
        deps = scan_imports(Path("."))
        payload = [
            {"name": _import_name(d), "landed": str(d.source.parent / d.local_path),
             "local_path": str(d.local_path),
             "producer_repo": d.producer_repo,
             "contract_pin": d.contract_pin,
             "output_path": d.output_path}
            for d in deps
        ]
        pretty = (lambda _p: "no imports") if not deps else _pretty_imports
        reporter.result(payload, pretty=pretty)
        return 0

    config = Config.load()
    client = _resolve_catalog_client(config)
    filter_ = CatalogFilter(project_type=args.project_type) if args.project_type else None
    entries = client.list(filter_)
    catalog_payload: list[dict[str, object]] = [
        {"name": e.name, "project_type": e.project_type,
         "description": (e.description or None)}
        for e in sorted(entries, key=lambda e: (e.project_type, e.name))
    ]
    # For pretty mode, use the grouped table (grouped by project_type with
    # the canonical data → code → project → enclave order, description
    # truncation, "(no description)" placeholder for empty descriptions).
    if not entries:
        pretty_text = "no entries"
    else:
        pretty_text = _render_catalog_table(entries, detailed=args.detailed, width=args.width)
    reporter.result(catalog_payload, pretty=lambda _p: pretty_text)
    return 0


_TYPE_PREFIXES = ("data_", "prj_")


def _import_name(dep: DataDependency) -> str:
    """The name an import is known by, less a `data_` or `prj_` prefix: the `data/imports/` folder import put it
    in, named for the product (`data_<name>`, `prj_<name>` for a project). Else, as when that folder has no
    prefix but one inside it has (`--dest-root data/imports/deep`), its producer repository's name."""
    parts = (dep.source.parent / dep.local_path).parts
    folders = parts[2:-1] if parts[:2] == ("data", "imports") else ()
    if folders and (folders[0].startswith(_TYPE_PREFIXES) or not any(f.startswith(_TYPE_PREFIXES) for f in folders)):
        name = folders[0]
    else:
        name = re.split("[/:]", dep.producer_repo.rstrip("/"))[-1].removesuffix(".git")
    return next((name[len(p):] for p in _TYPE_PREFIXES if name.startswith(p)), name)


def _landed(path: str) -> str:
    """A path an import landed at, a folder ending in `/`."""
    return f"{path}/" if Path(path).is_dir() else path


def _pretty_imports(payload: list[dict]) -> str:
    lines = []
    for d in payload:
        pin = f" @ {d['contract_pin'][:7]}" if d["contract_pin"] else ""
        lines.append(f"{d['name']}{pin} → {_landed(d['landed'])}")
    return "\n".join(lines)


_CATALOG_TYPE_ORDER = ("data", "code", "project", "enclave")


def _render_catalog_table(entries, *, detailed: bool, width: int) -> str:
    """Render catalog entries grouped by project_type, ASCII-only.

    Groups appear in the canonical order (data → code → project → enclave →
    anything else, alphabetical). Within a group, entries sort by name.
    Descriptions truncate to ``width`` chars (with ``...``) unless
    ``detailed`` is True. Multi-line descriptions collapse to the first line.
    """
    from collections import defaultdict

    groups: dict[str, list] = defaultdict(list)
    for entry in entries:
        groups[entry.project_type].append(entry)
    other = sorted(k for k in groups if k not in _CATALOG_TYPE_ORDER)
    ordered = [k for k in _CATALOG_TYPE_ORDER if k in groups] + other

    sections: list[str] = []
    for ptype in ordered:
        members = sorted(groups[ptype], key=lambda e: e.name)
        name_col = max(20, max(len(e.name) for e in members))
        header = f"{ptype} ({len(members)})"
        underline = ("-" * name_col) + "  " + ("-" * width)
        rows = [header, f"{'name'.ljust(name_col)}  description", underline]
        for entry in members:
            desc = (entry.description or "").splitlines()[0] if entry.description else ""
            if not desc:
                rendered = "(no description)"
            elif not detailed and len(desc) > width:
                rendered = desc[: max(0, width - 3)] + "..."
            else:
                rendered = desc
            rows.append(f"{entry.name.ljust(name_col)}  {rendered}")
        sections.append("\n".join(rows))
    return "\n\n".join(sections)


def _handle_enclave_list(args: argparse.Namespace) -> int:
    _require_enclave(args.manifest)
    manifest = EnclaveManifest.load(args.manifest)
    repo_filter: str | None = args.repo

    approved = [ap for ap in manifest.approved_products if repo_filter is None or ap.repo == repo_filter]
    downloaded = [d for d in manifest.downloaded if repo_filter is None or d.repo == repo_filter]
    transferred = [t for t in manifest.transferred if repo_filter is None or t.repo == repo_filter]

    if repo_filter is not None and not approved and not downloaded and not transferred:
        print(f"no entries for {repo_filter}")
        return 0

    print("approved_products:")
    if not approved:
        print("  (none)")
    for ap in approved:
        path = subscription_label(ap)
        print(f"  {ap.repo}@{ap.pin[:7]} (path: {path})")

    print("downloaded:")
    if not downloaded:
        print("  (none)")
    for d in downloaded:
        print(f"  {d.repo} @ {d.contract_pin[:7]} → {d.local_path} ({d.fetch_strategy})")

    print("transferred:")
    if not transferred:
        print("  (none)")
    for t in transferred:
        print(f"  {t.repo} @ {t.contract_pin[:7]} ({t.transfer_date}) → {t.local_path}")

    return 0


def _handle_enclave_bump(args: argparse.Namespace) -> int:
    _require_enclave(args.manifest)
    reporter = getattr(args, "_reporter", None) or Reporter()
    config = Config.load()
    client = _resolve_catalog_client(config)
    try:
        with (
            # `--force` skips the check_project reachability gate and resolves
            # the producer's HEAD directly, so an unreachable/broken producer or
            # a malformed catalog entry (no github_url) surfaces here rather
            # than as a BumpBlocked finding.
            _hint(
                (ProducerError, ValueError),
                lambda e: (_producer_unreachable(e) if isinstance(e, ProducerError) else None)
                or "check the producer's catalog entry (repo URL/pin) and that it's reachable at HEAD",
            ),
            # A pydantic ValidationError is a ValueError: inside the clause
            # above, so it keeps this hint. The manifest is human-editable.
            _hint(ValidationError, "enclave_manifest.yaml is malformed; fix the reported field"),
            _hint(ImportNotFound, "'mintd enclave list' to see subscribed repos"),
            _hint(PrimaryRemovedAtHead, "pin to an older SHA or unsubscribe with 'mintd enclave remove'"),
            reporter.status(f"Bumping {args.name}..."),
        ):
            result = enclave_bump(
                client,
                manifest_path=args.manifest,
                name=args.name,
                force=args.force,
            )
    except BumpBlocked as exc:
        return _render_bump_blocked(exc)
    if result is None:
        print("up to date")
    else:
        print(f"bumped: {result}")
    return 0


def _handle_enclave_add(args: argparse.Namespace) -> int:
    reporter = getattr(args, "_reporter", None) or Reporter()
    config = Config.load()
    client = _resolve_catalog_client(config)
    with (
        _hint(
            (ProducerError, ValueError),
            lambda e: (_producer_unreachable(e) if isinstance(e, ProducerError) else None)
            or "check the repo/pin arguments",
        ),
        # `--path` is not a flag on this parser; following the old hint exited
        # 64 with `unrecognized arguments`.
        _hint(MissingPrimaryDataProduct, "pass --source-path <output> or --all"),
    ):
        path = enclave_add(
            client,
            manifest_path=args.manifest,
            name=args.repo,
            pin=args.pin,
            source_path=args.source_path,
            all_=args.all_outputs,
        )
    # Re-load to print the just-added entry's resolved pin.
    manifest = EnclaveManifest.load(path)
    ap = manifest.approved_products[-1]
    print(f"subscribed: {ap.repo}@{ap.pin[:7]} (path: {subscription_label(ap)})")
    # "this add INHERITED a pin", not "the repo now has >1 row": those differ
    # whenever the sibling rows carry a different pin — a hand-edited manifest,
    # or the empty-pin case, where enclave_add deliberately resolves HEAD
    # instead of inheriting. Warning there names a pin that was never recorded.
    inherited = any(
        a is not ap and a.repo == ap.repo and a.pin == ap.pin
        for a in manifest.approved_products
    )
    if inherited:
        # D1: this add INHERITED the repo's recorded pin, it did not resolve
        # HEAD. If the path did not exist at that pin the add still succeeds and
        # `pull` is what fails, so name the remedy now rather than in the notes.
        # Bare `bump` suffices since the md5 drift rule: a path published at
        # HEAD but absent at the pin reports as drift, so the bump moves the
        # pin without `--force` (which skips every guard and was only ever a
        # workaround for the retired short-circuit).
        reporter.warn(
            f"inherited the pin recorded for {ap.repo} ({ap.pin[:7]}) - one pin per repo. "
            f"If {subscription_label(ap)} is newer than that pin, "
            f"'mintd enclave pull' will fail; run "
            f"'mintd enclave bump {ap.repo}' to move every subscription."
        )
    return 0


def _handle_enclave_remove(args: argparse.Namespace) -> int:
    _require_enclave(args.manifest)
    config = Config.load()
    client = _resolve_catalog_client(config)
    with _hint(ImportNotFound, "'mintd enclave list' to see subscribed repos"):
        enclave_remove(
            client,
            manifest_path=args.manifest,
            name=args.repo,
            source_path=args.source_path,
            all_=args.all_outputs,
            primary=args.primary,
        )
    msg = f"removed: {args.repo}"
    if args.source_path:
        msg += f" (source_path={args.source_path})"
    elif args.primary:
        msg += " (primary)"
    print(msg)
    return 0


_DEFAULT_ENCLAVE_MANIFEST = "enclave_manifest.yaml"


def _handle_enclave_pull(args: argparse.Namespace) -> int:
    reporter = getattr(args, "_reporter", None) or Reporter()
    # Resolved ONCE and used for the comparison, the message and the hint.
    # `Path.cwd()` is physical by definition (POSIX getcwd resolves symlinks),
    # so printing an unresolved `enclave_dir` beside it showed the user two
    # roots that look unrelated -- "(/tmp/x/enclave), not from /private/tmp/x"
    # on any macOS, where /tmp IS a symlink.
    enclave_dir = args.manifest.parent.resolve()
    if enclave_dir != Path.cwd():
        # Deliberately narrow. `dvc import` acts on the repo it runs in, and
        # this is the custody lane: `--manifest` names a file, it is not a
        # licence to reach into another directory. The library is correct from
        # anywhere now; the CLI still declines to widen the flag.
        #
        # The hint is BUILT AS ARGV and joined by shlex, never concatenated:
        # a list makes a dropped flag visible and `shlex.join` makes an
        # unquoted path (cloud drives hand out "My Drive") impossible.
        # `--manifest` carries only when it is not the default, and as a NAME,
        # because the hint has already `cd`'d there.
        retry = ["mintd", "enclave", "pull"]
        if args.repo:
            retry.append(args.repo)
        if args.manifest.name != _DEFAULT_ENCLAVE_MANIFEST:
            retry += ["--manifest", args.manifest.name]
        if args.force:
            retry.append("--force")
        reporter.error(
            f"`mintd enclave pull` must run from inside the enclave "
            f"({enclave_dir}), not from {Path.cwd()}",
            hint=f"cd {shlex.quote(str(enclave_dir))} && {shlex.join(retry)}",
        )
        return 1
    _require_enclave(args.manifest)  # after the cwd guard: a manifest elsewhere gets its cd hint first
    config = Config.load()
    client = _resolve_catalog_client(config)
    dvc_ops = _resolve_dvc_ops(config, reporter)
    with (
        _hint(ValueError),
        reporter.status("Pulling enclave data..."),
    ):
        _, written = enclave_pull(
            client,
            dvc_ops,
            manifest_path=args.manifest,
            repo=args.repo,
            force=args.force,
            reporter=reporter,
        )
    # Computed ONCE for both lanes. Text mode already got the D7 report as
    # warns from enclave_pull, but it used to print "nothing to pull" straight
    # after them — the line the whole branch exists to stop saying, since what
    # is recorded as downloaded is precisely NOT on disk.
    missing = missing_downloads(manifest_path=args.manifest, repo=args.repo)
    if reporter.json_mode:
        # BEFORE the not-written early return, and with a "missing" key:
        # Reporter.warn is a no-op in json_mode, so the D7 missing report
        # (enclave_pull's warns) never reaches a `--json` caller — a fresh
        # clone used to print ZERO bytes at exit 0, byte-identical to a
        # healthy up-to-date enclave. The result is emitted even when both
        # lists are empty so json output is never "bare nothing".
        reporter.result(
            {
                "pulled": [
                    {"repo": i.repo, "pin": i.contract_pin, "local_path": str(i.local_path)}
                    for i in written
                ],
                "missing": [
                    {
                        "repo": d.repo,
                        "output": d.output,
                        "pin": d.contract_pin,
                        "local_path": str(d.local_path),
                    }
                    for d in missing
                ],
            }
        )
        return 0
    if not written:
        # Exit 0 either way (D7: a missing path is indistinguishable from a
        # deliberate prune-after-transfer, so it is a report, not a failure) —
        # only the contradicting line goes.
        if not missing:
            reporter.info("nothing to pull")
        return 0
    by_repo: dict[str, list] = {}
    for item in written:
        by_repo.setdefault(item.repo, []).append(item)
    for repo, items in by_repo.items():
        pin = items[0].contract_pin[:7]
        reporter.success(f"✓ {repo} @ {pin} ({len(items)} output(s))")
    return 0


def _handle_enclave_package(args: argparse.Namespace) -> int:
    _require_enclave(args.manifest)
    reporter = getattr(args, "_reporter", None) or Reporter()
    # When --output is unset, hand `enclave_package` an output_dir; it
    # builds the filename from the computed `transfer_id` so same-day
    # re-runs produce distinct archives.
    output_dir = (
        args.manifest.parent / "transfers"
        if args.output_archive is None
        else None
    )
    try:
        with (
            _hint((UnsafeArchiveMember, InvalidTransferManifest), "re-run 'mintd enclave pull --force'"),
            reporter.status("Packaging enclave archive..."),
        ):
            archive, skipped = enclave_package(
                manifest_path=args.manifest,
                name=args.repo,
                output_archive=args.output_archive,
                output_dir=output_dir,
                resend=args.resend,
            )
    except NothingNewToPackage as exc:
        # Everything already crossed the gap — the routine steady state, not a
        # failure. Exit 0 so a scripted `pull && package` loop is not a red run.
        # Caught before NothingToPackage, whose hint ("run pull first") is only
        # right for a genuinely empty selection.
        reporter.info(f"nothing new to package: {exc}")
        reporter.info(
            "a bundle that was built is recorded as transferred even if it never "
            "arrived — to re-ship:\n"
            f"  mintd enclave package --resend{' ' + args.repo if args.repo else ''}"
        )
        return 0
    if skipped:
        # Count repos, not `downloaded[]` rows: one product with several
        # outputs is several rows, and "skipped 3 products: my-repo" reads as
        # three products that share a name.
        repos = sorted({d.repo for d in skipped})
        names = ", ".join(repos)
        reporter.info(
            f"skipped {len(repos)} already-transferred product"
            f"{'' if len(repos) == 1 else 's'}: {names} "
            f"(pass --resend to ship {'it' if len(repos) == 1 else 'them'} again)"
        )
    # `result` (not `print`) so the archive path lands on stdout AND is flushed
    # before the stderr hint below — otherwise a piped stdout is block-buffered
    # and the hint surfaces first. Also gives --json mode the skipped list.
    reporter.result(
        {"archive": str(archive), "skipped": sorted({d.repo for d in skipped})},
        pretty=lambda p: f"packaged: {p['archive']}",
    )
    reporter.info(
        "land it inside the enclave with:\n"
        f"  mkdir -p incoming && tar -xzf {archive.name} -C incoming\n"
        "  python3 incoming/land.py"
    )
    return 0


def _handle_enclave_verify(args: argparse.Namespace) -> int:
    _require_enclave(args.manifest)
    reporter = getattr(args, "_reporter", None) or Reporter()
    with (
        # The base class's hint; its subclasses carry their own.
        _hint(InvalidTransferManifest, "the archive is malformed; re-export from source"),
        reporter.status("Verifying enclave manifest..."),
    ):
        _, written = enclave_verify(
            extracted_dir=args.extracted_dir,
            manifest_path=args.manifest,
            data_root=args.data_root,
        )
    if not written:
        print("nothing to verify (all entries already in transferred[])")
        return 0
    for item in written:
        print(
            f"verified: {item.repo} @ {item.contract_pin[:7]} → {item.local_path}"
        )
    return 0


def _handle_register(args: argparse.Namespace) -> int:
    reporter = getattr(args, "_reporter", None) or Reporter()
    config = Config.load()
    client = _resolve_catalog_client(config)
    metadata = _load_metadata_with_schema_hint(args.path / "metadata.json")
    findings = check_project(args.path, upgrades=False, client=client)
    error_findings = [f for f in findings if f.severity == "error"]
    if error_findings:
        return _render_findings(error_findings, json_out=False)
    # After check, so a finding whose fix is another push is fixed before the
    # one commit. Here and not in `check_project`, which judges a project
    # whatever its git state.
    # No exception for a directory outside git: importers read a git history,
    # so a project without one cannot be imported by anyone.
    # The whole tree, as `release` requires: importers read the commit, and a
    # list of the files they need (pointers, dvc.yaml, the vars files it
    # loads, metadata.json, ...) is never complete. `mintd init` makes no
    # commit, so a first registration would otherwise pass uncommitted.
    try:
        unseen = _resolve_git_ops(config).uncommitted_files(args.path)
    except GitOpError as exc:
        raise MintdError(
            f"could not check the project against HEAD: {exc.stderr.strip() or exc}",
            hint=(
                "importers read this project's git history, so register needs a working git "
                "repository: fix git (or 'git init' and commit), then rerun 'mintd register'"
            ),
        ) from exc
    if unseen:
        shown = ", ".join(unseen[:8]) + (f" … ({len(unseen)} in all)" if len(unseen) > 8 else "")
        reporter.error(
            f"the project has uncommitted changes: {shown}",
            hint=(
                "importers read the commit on your git remote, not your disk: commit and push what "
                "belongs to the project, put data in DVC ('mintd data add') or .gitignore, then "
                "rerun 'mintd register'"
            ),
        )
        return 1
    name = metadata.project.name
    with reporter.status("Registering project with the catalog…"):
        try:
            result = client.register(metadata, reporter=reporter)
        except CatalogAlreadyExists as exc:
            raise MintdError(
                f"catalog entry {str(exc)!r} already exists",
                hint="the catalog job keeps an existing entry up to date from the product's default branch: "
                     "push your changes (mintd data push, then git push)",
            ) from exc
        # Specific clause first: RegistryBranchExists is a GitOpError.
        except (RegistryBranchExists, PRConflictError) as exc:
            raise MintdError(
                f"the registry refused branch {exc.branch} for {name!r}",
                hint=(
                    f"check the registry for an open PR: gh pr list --head {exc.branch}\n"
                    "if none is open, delete the branch from mintd's registry clone:\n"
                    f"git -C {shlex.quote(str(config.resolved_cache_dir() / 'registry'))} push origin --delete {exc.branch}\n"
                    "then rerun mintd register; nothing in this project changed"
                ),
            ) from exc
        except (GitOpError, GhAuthError, GhNotInstalled) as exc:
            raise MintdError(
                f"could not open the registration PR for {name!r}: {exc}",
                hint=specific_hint(exc) or (
                    "check `gh auth status` and network access to the registry, then rerun "
                    "`mintd register` (nothing in this project changed)"
                ),
            ) from exc
    if result.dry_run:
        reporter.info(f"Would register {result.name!r} (dry-run; no PR opened).")
        return 0
    if result.pr_url:
        reporter.success(f"Registration PR created: {result.pr_url}")
    elif result.pr_number is not None:
        reporter.success(f"Registration PR #{result.pr_number} created.")
    else:
        reporter.success(f"Registered {result.name!r}.")
    reporter.info("The PR will be reviewed and merged by registry administrators.")
    return 0


def _handle_registry_status(args: argparse.Namespace) -> int:
    config = Config.load()
    if args.name:
        # Per-name status needs the catalog client (looks at cache + PRs).
        client = _resolve_catalog_client(config)
        status = client.status(args.name)
        line = f"{args.name}: {status.state}"
        if status.pr_number is not None:
            line += f" (PR #{status.pr_number})"
        print(line)
        return 0
    # No name → just list the local pending file. No registry_url needed.
    pending_path = config.resolved_cache_dir() / "registry" / ".mintd_pending.json"
    pending = PendingRegistrations(path=pending_path)
    entries = pending.all_entries()
    if not entries:
        print("no pending registrations")
        return 0
    for entry in entries:
        print(f"{entry.name} ({entry.kind}): PR #{entry.pr_number}")
    return 0


def _handle_registry_sync(args: argparse.Namespace) -> int:
    reporter = getattr(args, "_reporter", None) or Reporter()
    config = Config.load()
    client = _resolve_catalog_client(config)
    with reporter.status("Refreshing registry cache..."):
        count = client.sync()
    print(f"synced ({count} entries)")
    return 0


def _handle_registry_rebuild(args: argparse.Namespace) -> int:
    """Rebuild the catalog in a registry checkout. Exits 1 when an entry
    couldn't be read (its repository unreachable, or the entry itself) or is
    held by mintd's own error, the other entries written; under --check, also
    when any entry would change or is held, so a dry run can gate."""
    from .catalog import rebuild_catalog

    reporter = getattr(args, "_reporter", None) or Reporter()
    if not (args.registry / "catalog").is_dir():
        reporter.error(f"{args.registry} has no catalog/ folder", hint="run it in a registry checkout, or pass --registry")
        return 1
    results = rebuild_catalog(args.registry, git_ops=_resolve_git_ops(Config.load()), write=not args.check)
    if reporter.json_mode:
        reporter.result([
            {"name": r.name, "entry": r.entry, "verdict": r.verdict, "commit": r.commit, "why": r.why,
             "changes": [c.field_path for c in r.changes], "reports": list(r.reports), "mintd_error": r.mintd_error}
            for r in results
        ])
    else:
        for r in results:
            changed = f" ({', '.join(c.field_path for c in r.changes)})" if r.changes else ""
            line = f"{r.entry}: {r.verdict}{changed}" + (f": {r.why}" if r.why else "")
            (reporter.warn if r.verdict in ("held", "unreachable", "skipped") else reporter.info)(line)
            for report in r.reports:
                reporter.warn(f"{r.entry}: {report}")
    unread = any(r.verdict in ("unreachable", "skipped") or r.mintd_error for r in results)
    return 1 if unread or (args.check and any(r.verdict in ("updated", "held") for r in results)) else 0


def _handle_release(args: argparse.Namespace) -> int:
    """Release the project on a branch: every check first, then the version commit and the push (`release.py`)."""
    reporter = getattr(args, "_reporter", None) or Reporter()
    config = Config.load()
    metadata = _load_metadata_with_schema_hint(args.path / "metadata.json")
    try:
        client = _resolve_catalog_client(config)  # an enclave's approved products resolve through it
    except ConfigError:
        client = None
    try:
        with reporter.status("Checking the release…"):
            done = release_project(args.path, args.version, metadata=metadata, git_ops=_resolve_git_ops(config),
                                   client=client, aws_profile=config.aws_profile_name, dry_run=args.dry_run)
    except ReleaseBlocked as exc:
        reporter.error(str(exc), hint=exc.hint)
        for f in exc.findings[:5]:
            reporter.info(f"  [{f.severity}] {f.location}: {f.message}")
            if f.hint:
                reporter.info(_finding_hint(f.hint))
        if len(exc.findings) > 5:
            reporter.info(f"  ... and {len(exc.findings) - 5} more")
        return 1
    if done.multipart:
        reporter.warn("multipart files' checksums couldn't be compared without them in the cache; "
                      "their S3 version IDs fix the exact objects")
    if reporter.json_mode:
        reporter.result({"project": done.name, "version": done.version, "state": done.state, "branch": done.branch,
                         "pr_url": done.pr_url, "commit": done.commit})
        return 0
    data = "the data at HEAD is on S3 (mintd check --remote --all)" if done.tracks_data else "it tracks no data"
    if done.state == "dry_run":
        reporter.info(f"release {done.name} {done.version} on {done.branch} ({done.default} holds "
                      f"{done.previous or 'no version'}): {data}")
        reporter.info("(dry run: nothing written)")
        return 0
    reporter.success(f"✓ {done.name} {done.version} {done.state} on {done.branch} and pushed to origin; {data}")
    if done.ahead > 1:
        reporter.warn(f"the pull request carries {done.ahead} commits, not only the version commit")
    reporter.info(f"open the pull request: {done.pr_url}" if done.pr_url
                  else f"open a PR from {done.branch} into {done.default}")
    reporter.info("commits added after now aren't checked on S3: rerun mintd release before you merge")
    reporter.info(f"the catalog shows {done.version} after the merge into {done.default}")
    if done.reset:
        reporter.info(f"{done.default} here is ahead of origin's, with its commits on {done.branch}: {done.reset}")
    return 0


def _handle_config_show(args: argparse.Namespace) -> int:
    config = Config.load(args.path) if args.path is not None else Config.load()
    # A registry_url can carry a token; the shown config never does.
    text = config_ops.render_config(config, json_out=args.json_out, for_display=True)
    # YAML emits a trailing newline already; JSON does not. Use print's
    # default newline only when the rendered text doesn't carry one.
    print(text, end="" if text.endswith("\n") else "\n")
    return 0


def _handle_config_setup(args: argparse.Namespace) -> int:
    write = not args.dry_run
    if args.from_file is not None:
        source = None if args.from_file == "-" else args.from_file
        config = config_ops.apply_from_file(args.path, source, write=write)
    elif args.set_pairs:
        pairs = [config_ops.parse_set_pair(s) for s in args.set_pairs]
        config = config_ops.apply_set_updates(args.path, pairs, write=write)
    else:
        # No flags → interactive walkthrough of the Config fields
        # (minus config_ops._SETUP_SKIP_FIELDS).
        config = config_ops.interactive_setup(args.path, write=write)
    if args.dry_run:
        print("# dry-run: would write the following:")
    print(config_ops.render_config(config, for_display=True), end="")  # the file keeps a URL's credentials; the echo doesn't
    return 0


def _handle_config_validate(args: argparse.Namespace) -> int:
    reporter = getattr(args, "_reporter", None) or Reporter()
    with reporter.status("Validating S3 connectivity..."):
        steps = config_ops.validate_config(args.path, bucket=args.bucket)
    text, exit_code = config_ops.render_validation(steps, json_out=args.json_out)
    print(strip_userinfo(text))  # an endpoint or an error's URL can carry credentials
    if not args.json_out:
        s3_step = next((s for s in steps if s.name == "s3"), None)
        if s3_step is not None and s3_step.status == "ok":
            try:
                config = Config.load(args.path)
                endpoint = config_ops.shown(config.storage_endpoint or "default AWS endpoint")
                profile = _s3.resolve_profile({}, config.aws_profile_name)[0] or "default"
            except Exception:
                endpoint, profile = "default AWS endpoint", "default"
            ms_clause = f" — 200 OK, {s3_step.latency_ms}ms" if s3_step.latency_ms is not None else " — 200 OK"
            # The bucket the step checked: --bucket, or the config's storage_bucket_prefix.
            reporter.success(f"✓ s3://{s3_step.bucket or args.bucket} via {endpoint} (profile: {profile}){ms_clause}")
    return exit_code


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _resolve_prefix(kind: str | None) -> str:
    return _KIND_PREFIX.get(kind, "·")


def _finding_hint(hint: str) -> str:
    """A finding's hint under it: the first line after the 💡, the rest aligned beneath."""
    return "    💡 " + hint.replace("\n", "\n       ")


def _render_findings(findings: list[CheckFinding], *, json_out: bool) -> int:
    if json_out:
        for f in findings:
            print(
                json.dumps(
                    {
                        "severity": f.severity,
                        "section": f.section,
                        "message": strip_userinfo(f.message),
                        "field_path": f.field_path,
                        "source": str(f.source) if f.source else None,
                        "kind": f.kind,
                        "hint": strip_userinfo(f.hint) if f.hint else None,
                    }
                )
            )
    else:
        for f in findings:
            prefix = _resolve_prefix(f.kind)
            print(strip_userinfo(f"{prefix} [{f.severity}] {f.location}: {f.message}"))
            if f.hint:
                print(strip_userinfo(_finding_hint(f.hint)))
        if not findings:
            print("no issues found")
        else:
            n_err = sum(1 for f in findings if f.severity == "error")
            n_warn = sum(1 for f in findings if f.severity == "warning")
            sections = sorted({f.section for f in findings if f.section})
            across = f" across {' + '.join(sections)}" if sections else ""
            print(f"{n_err} error(s), {n_warn} warning(s){across}")
    return 1 if any(f.severity == "error" for f in findings) else 0


def _render_bump_blocked(exc: BumpBlocked) -> int:
    """Dispatches on ``finding.kind`` only — never inspects ``finding.message``.

    Slice-9 contract: ``kind`` is the structural discriminator; ``message``
    is human-readable rendering. Hint dispatch + exit-code dispatch both
    read ``kind``. If a future error class wants different UX, add a
    ``kind`` value — don't parse messages.
    """
    print(strip_userinfo(f"error: {exc}"), file=sys.stderr)
    kind = exc.finding.kind
    if kind == "unreachable" and exc.finding.hint:
        # check's finding carries the shared unreachable-producer hint.
        print(strip_userinfo(f"hint: {exc.finding.hint}"), file=sys.stderr)
    elif kind == "pin_missing":
        # An empty pin in the user's own file carries its own fix.
        print(
            strip_userinfo("hint: " + (
                exc.finding.hint
                or "the producer's history no longer has your pinned commit; "
                "ask the producer, or re-import at a commit that exists"
            )),
            file=sys.stderr,
        )
    elif kind == "drift_unknown":
        # Five states reach this kind and only two are transport failures, so
        # a fixed "check the network" misdiagnosed three of them at a network
        # that was working. Prefer the finding's own hint, as
        # `catalog_unresolved` below already does. Still `kind` dispatch.
        print(
            strip_userinfo("hint: " + (
                exc.finding.hint
                or "'mintd check --upgrades' shows the row and the reason"
            )),
            file=sys.stderr,
        )
    elif kind == "schema_too_old":
        print(
            "hint: ask the producer to update their metadata schema to 2.0",
            file=sys.stderr,
        )
    elif kind == "catalog_unresolved":
        # Prefer the finding's own hint. This kind now covers both "no catalog
        # client was provided" and "the catalog read failed", and only the
        # finding knows which — a fixed string would misdirect the second case
        # at a setting that is already correct. Still `kind` dispatch, not
        # message parsing.
        print(
            strip_userinfo("hint: " + (
                exc.finding.hint
                or "check that registry_url is set in ~/.config/mintd/config.yaml"
            )),
            file=sys.stderr,
        )
    if kind in _RECOVERABLE_KINDS:
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
