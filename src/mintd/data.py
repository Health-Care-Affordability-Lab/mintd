"""The commands that bring in a data product the catalog lists: `import` (`import_product`) pins its outputs
into the project with `dvc import`; `import --bump` (`bump_import`) moves an import's pin to the producer's
HEAD; and `clone` (`clone_and_pull_product`) clones the producer's repo into a new folder and pulls its data
with `data_ops.data_pull`. Each also runs as `mintd data <command>`. `enclave bump` (`enclave.py`) reuses the bump's
finding filter, `_find_consumer_findings_for_target`, and its `BumpBlocked`, `ImportNotFound` and
`PrimaryRemovedAtHead` errors.

The project's own data (`data pull`, `data push`, `data add`, `data verify`, `data remove`) is in `data_ops.py`.
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
import shlex
import shutil
import tempfile
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import yaml

from ._atomic import _atomic_write_text
from ._cache_ops import dvc_tracked_paths
from ._paths import inside, physical
from ._dvc_ops import DvcImportStorageMissing, DvcOpError, DvcOps
from ._dvc_state import (
    _all_dvc_outs, abbreviate, default_remote_name, delivery, discover_all_outs, gitignored_pointers, normalize_target,
    outs_matching, path_covers, require_default_remote, workspace_path_for,
)
from ._fast_sync_ops import FastSyncOps
from ._registry_git_ops import GitHubAccessMissing, GitOpError, RegistryGitOps, _credentials_out
from ._storage_state import inspect_storage
from ._templates import project_full_name
from .catalog import CatalogClient, CatalogNotFound
from .check import CheckFinding, _head_unreadable_finding, check_project, consumer_walk_failure
from .data_ops import _dvc_stage_names, data_pull
from .errors import CloneFailedHere, MintdError, failed_here_hint, unreachable_repo_hint
from .imports import DataDependency, NotAnImportError
from ._producer_git_ops import _classify_stderr, is_side_branch
from .producer import (
    FetchError,
    GitArchiveFetcher,
    MissingPrimaryDataProduct,
    ProducerError,
    ProducerView,
)

#: A `.dvc` that isn't an import: `dvc add` wrote it, or it can't be read at all (YAML that doesn't parse, bytes
#: that aren't UTF-8, a folder or a link to nothing at its path). A file that is there but can't be read, permission
#: denied say, is refused when the index reads it (`_imports_index`).
_NOT_AN_IMPORT = (NotAnImportError, OSError, UnicodeDecodeError, yaml.YAMLError)

if TYPE_CHECKING:
    from ._console import Reporter

__all__ = [
    "AmbiguousImport",
    "BumpBlocked",
    "BumpResult",
    "CloneResult",
    "ImportDestinationExists",
    "ImportNotFound",
    "MissingPrimaryDataProduct",
    "NoTrackedOutputs",
    "PrimaryRemovedAtHead",
    "ProducerError",
    "UndeliverableImport",
    "UnknownProductPath",
    "bump_import",
    "clone_and_pull_product",
    "import_product",
]


@dataclass(frozen=True)
class BumpResult:
    """Outcome of `bump_import` — for the CLI's pin-transition line (slice 38b)."""
    changed: bool
    old_pin: str
    new_pin: str | None
    dvc_path: Path | None


@dataclass(frozen=True)
class CloneResult:
    """Outcome of `clone_and_pull_product` — dest + provenance for the CLI's
    completion line (slice 38b).

    ``pull_error_count``: targets the post-clone ``data_pull`` could not
    serve (blocked + incomplete version-aware targets — see
    ``PullSummary.error_count``), plus every selected sub-path of a
    directory out that was not on disk after the pull. Each was already
    reported via ``reporter.error`` with its own hint; a non-zero count makes
    `mintd data clone` skip the ✓ line and exit non-zero.
    """
    dest: Path
    rev: str | None
    remote_bucket: str | None
    file_count: int = 0
    total_bytes: int = 0
    elapsed_s: float = 0.0
    pull_error_count: int = 0


class ImportDestinationExists(MintdError):
    """A `.dvc` file already exists at the destination (resolved by passing
    `force=True` or removing it), or a folder no pointer records does (resolved
    only by moving or removing it: dvc would import into it, a level down)."""


class UnreadablePointer(MintdError):
    """A `.dvc` in the product's import folder that is there but can't be read (permission denied, say). It may be
    this output's own import, so it is named with why, never taken for "not a pointer" (whose hint, moving it away,
    loses its pin) or skipped."""


class StaleBackupExists(ImportDestinationExists):
    """A `<dest>.mintd-bump-backup` is already there, so the last transfer never
    finished and what is in it may be the last complete copy in the working
    tree. Not the only copy: the DVC cache normally holds the same bytes, which
    is why the message offers `dvc checkout --force` as one way back.

    A subclass so every existing `except ImportDestinationExists` still catches
    it — but its own type, because the two need OPPOSITE advice. The plain
    refusal means "the destination is in your way, clear it"; this one means
    "mintd will not touch your last complete working copy", and rendering it with
    the other's hint tells the researcher to delete exactly what D14 exists to
    protect.
    """

    hint = "nothing was deleted or overwritten"


class ImportNotFound(MintdError):
    """The named import or subscription is not there: `bump_import` finds no
    matching `.dvc` under `data/imports/`, an enclave verb finds no matching
    `approved_products[]` row, or `check` has no consumer finding for it."""


class AmbiguousImport(MintdError):
    """The `(product, --path)` selector matches more than one `.dvc` file or
    namespace folder.

    Three flavors, all refusing to pick silently: the product has several
    imported outputs and no `--path` was given, two `.dvc` files in one
    namespace record the *same* producer path (a real duplicate — e.g. an
    import made before and after the layout change), or the product has no
    namespace folder of its own and several `*_<name>` folders could be it.
    Not the superseded two-key-space class of the same name: there is one key
    space here (the producer's output path), and this fires when it cannot
    name a single row.
    """


class UnknownProductPath(MintdError, ValueError):
    """A requested ``--path`` is not a tracked output of the product. The
    message lists the product's `data_products.outputs[].path` values (and
    primary) so the user can pick a real target instead of decoding a raw
    DVC "no such target" stderr. Post-clone, the message instead lists the
    DVC outs the cloned repo tracks (`_resolve_targets_in_clone`) — which
    ``--path`` does NOT accept while the catalog is stale, so that raise
    carries its own ``hint`` and the CLI prefers it over the generic one."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


class NoTrackedOutputs(MintdError):
    """`--all` found nothing DVC tracks in the producer's tree at the pin.
    Importing nothing is a refusal, not a success."""


class UndeliverableImport(MintdError):
    """`dvc import` exited 0 and landed no file for an output that the
    producer's DVC state at the recorded pin cannot deliver, judged by
    `_dvc_state.delivery`, the predicate the producer's own `mintd check`
    errors on. ``hint`` says whose fix it is. Positional, so the CLI's
    raise-site tripwire can build it."""

    def __init__(self, message: str, hint: str) -> None:
        super().__init__(message)
        self.hint = hint


class BumpBlocked(Exception):
    """The consumer-section finding for this dep is an error or non-actionable
    warning. Bumping is unsafe until the user resolves the underlying producer
    issue. Carries the original `CheckFinding` so a CLI layer can render the
    producer-side reason."""

    def __init__(self, name: str, finding: CheckFinding) -> None:
        super().__init__(f"bump blocked for {name!r}: {finding.message}")
        self.name = name
        self.finding = finding


class PrimaryRemovedAtHead(MintdError):
    """Producer's HEAD has `data_products.primary = None`. The consumer must
    either pin to an older SHA explicitly or stop importing this producer."""

    def __init__(self, name: str, repo: str) -> None:
        super().__init__(
            f"producer {_credentials_out(repo)!r} HEAD has no data_products.primary; cannot bump {name!r}"
        )
        self.name = name
        self.repo = repo


def import_product(
    client: CatalogClient,
    dvc_ops: DvcOps,
    name: str,
    *,
    cwd: Path,
    dest_root: Path,
    path: str | list[str] | None = None,
    rev: str | None = None,
    all_outputs: bool = False,
    force: bool = False,
    extra_dvc_args: list[str] | None = None,
    producer_view_factory: Callable[[str, str], ProducerView] | None = None,
    reporter: "Reporter | None" = None,
    registry_git_ops: RegistryGitOps | None = None,
    list_tracked: Callable[[str, str], list[str]] | None = None,
) -> list[Path]:
    """Catalog-driven `dvc import`. Returns the list of `.dvc` files written.

    Raises `UndeliverableImport` when an output lands no file and the
    producer's DVC state at the pin cannot deliver it; a fresh import that
    fails that way leaves the project as it was, git's index included when
    ``registry_git_ops`` is given."""

    entry = client.fetch(name)
    dumped = entry.model_dump()
    repo_url = _require_repo_url(dumped, name=name)
    asked = path  # `--rev` with no `--path` sets `path` to the rev's primary below
    # The command that imports more of this product as this run does, for the hints below.
    again = ["mintd", "import", name, *(["--rev", rev] if rev else []),
             *([] if dest_root == Path("data/imports") else ["--dest-root", str(dest_root)])]

    if all_outputs:
        # Everything DVC tracks at the pin, raw and intermediate included, as
        # `clone --all` pulls it: the producer's tree decides, not the catalog.
        pin = rev or "HEAD"
        selected = list_tracked(repo_url, pin) if list_tracked else _tracked_at(repo_url, pin, dvc_ops, reporter)
        if not selected:
            raise NoTrackedOutputs(f"{name!r} tracks nothing with DVC at {pin}; --all has nothing to import")
    else:
        if rev is not None and path is None:
            factory = producer_view_factory or ProducerView.at
            path = factory(repo_url, rev).primary_or_raise()
        selected = _resolve_paths(dumped, path=path, name=name)
    # One spelling per output: `./data/x`, `data//x` and `data/y/../x` are `data/x`, so the index finds this
    # import's own pointer and the pointer records what the plain spelling would. A trailing `/` stays.
    selected = [posixpath.normpath(p) + ("/" if p.endswith("/") else "") for p in selected]
    paths = _drop_nested_paths(selected, reporter=reporter)
    if all_outputs and reporter is not None:
        declared = [d.rstrip("/") for d in _tracked_output_targets(dumped)]
        extra = [p for p in paths if not any(path_covers(d, p) or path_covers(p, d) for d in declared)]
        reporter.info(f"--all: {len(paths)} outputs, {len(extra)} not declared"
                      + (f" ({abbreviate(extra)})" if extra else ""))

    # Namespace the destination by the producer's full_name (e.g.
    # `data_cms-synpuf`) so importing multiple products into the same
    # `dest_root` doesn't collide on shared output names (e.g. both
    # provider-a and provider-b publishing `data/final/` would land at
    # the same `dest_root/final/` without the namespace). Falls back to
    # the catalog name if full_name is missing on the entry.
    namespace = _import_namespace(dumped, name)
    # Where the OS reaches it, once, here: a `..` after a folder that is
    # missing or a link (`--dest-root foo/..`) otherwise reaches the index,
    # the refusals and the note unresolved, where `foo/..` reads as nothing.
    # Every path the import returns or prints is this one too, named by
    # `_where`: relative to `cwd` inside it (`data/imports/...` for the
    # default), absolute outside it.
    nested_root = physical(dest_root) / namespace

    # Status feedback (slice 38a). Multi-output imports relabel the spinner
    # per output. We use the spinner (not the determinate progress bar)
    # because each `dvc import` streams a subprocess; the bar's render would
    # be corrupted by the child's stderr (see data_ops.py's
    # "MUST happen OUTSIDE the progress widget" invariant). The handler
    # threads the reporter into dvc_ops so child stderr flows through
    # passthrough_stderr and refreshes the spinner.
    multi = len(paths) > 1
    status_cm = (
        reporter.status(f"Importing {name}...")
        if reporter is not None
        else nullcontext()
    )

    # Every output's destination is checked before the first dvc call, so a
    # refusal at one output of `--all` (or of several `--path`s) leaves no
    # half-done import behind.
    index = _imports_index(nested_root, name=name)
    destinations = [
        _import_destination(p, nested_root=nested_root, index=index, name=name, repo_url=repo_url, force=force, cwd=cwd)
        for p in paths
    ]
    produced: list[Path] = []
    # What the output being imported made, for the `except` below: its
    # destination if that did not exist yet, and the folders above it that did
    # not. Cleared once the output lands, so no later failure touches it.
    new_dest: Path | None = None
    created_dirs: list[Path] = []
    try:
        with status_cm:
            for i, p in enumerate(paths, 1):
                if multi and reporter is not None:
                    reporter.update_status(
                        f"Importing {Path(p.rstrip('/')).name} ({i}/{len(paths)})..."
                    )
                dest, target_dvc = destinations[i - 1]
                # `dvc import` requires the destination's parent directory to
                # already exist; it doesn't auto-create it. Create here so a
                # fresh consumer project (no `data/imports/<namespace>/` yet)
                # doesn't fail with the cryptic "stage working dir ... does not
                # exist". A failed import removes again what is missing now:
                # see the `except` at the end of this function.
                # Resolved, as in `_missing_dirs`: `foo/../x` does not exist while
                # `foo` is missing, even when `x` does, and `x` must not go.
                new_dest = None if dest.is_symlink() or dest.resolve().exists() else dest.resolve()
                created_dirs = _missing_dirs(dest.parent)
                dest.parent.mkdir(parents=True, exist_ok=True)
                # What a failure below puts back: a forced re-import gets its
                # previous pointer (`_pointer_put_back`) and payload
                # (`_payload_backup`), a fresh one that landed nothing loses
                # what dvc wrote.
                previous = target_dvc.read_bytes() if target_dvc.is_file() else None
                gitignore = dest.parent / ".gitignore"
                gitignore_before = gitignore.read_bytes() if gitignore.is_file() else None
                # Before dvc runs: its `core.autostage` `git add`s both files.
                staged = _index_entries(registry_git_ops, target_dvc)
                # D16: `--force` used to `rmtree` the destination outright — no
                # rename-aside, no restore — so an import that died mid-transfer
                # left no working copy and said nothing: the bytes were still in
                # the DVC cache, but only a researcher who knew to run `dvc
                # checkout` got them back. `--force` means "overwrite the
                # destination", not "delete it and leave nothing in its place if
                # the network drops". Same helper, same guarantees, as `bump`. The
                # `target_dvc.exists()` half of `engage` is the load-bearing
                # guard the old branch carried: without it a forced import
                # destroys a stray unrelated directory that shares the name.
                with (
                    _pointer_put_back(target_dvc, previous, staged, registry_git_ops, reporter) as landed,
                    _payload_backup(dest, engage=force and target_dvc.exists(), name=name),
                ):
                    written = dvc_ops.import_(
                        repo_url=repo_url,
                        path=p,
                        dest=dest,
                        cwd=cwd,
                        rev=rev,
                        force=force,
                        extra_args=extra_dvc_args,
                    )
                    # The pointer where it belongs, or dvc imported into a folder
                    # that appeared since the check above, a level down: never a
                    # success, whatever landed.
                    if not target_dvc.is_file():
                        new_dest = None  # someone else's folder: no "this import left" note below
                        nested = dest / (Path(p.rstrip("/")).name + ".dvc")
                        raise ImportDestinationExists(
                            f"dvc wrote no pointer at {_shown(target_dvc, cwd)}: a folder appeared at "
                            f"{_shown(dest, cwd)} while it ran, and the import went into it, a level down",
                            hint=f"move {_shown(dest, cwd)} aside, with what dvc wrote into it "
                                 f"({_shown(nested, cwd)} and its data), then import again",
                        )
                    # Inside `_payload_backup`, so a forced re-import that
                    # lands nothing gets its previous payload back.
                    if not _landed_a_file(dest):
                        try:
                            _require_deliverable(
                                repo_url, p, written, name=name,
                                # `--force` again only if a previous import is put back.
                                force=previous is not None, rev_requested=rev is not None,
                            )
                        except BaseException:
                            if previous is None:
                                _remove_payload(dest)
                                target_dvc.unlink(missing_ok=True)
                                if gitignore_before is None:
                                    gitignore.unlink(missing_ok=True)
                                else:
                                    gitignore.write_bytes(gitignore_before)
                                _restore_index(registry_git_ops, target_dvc, staged, reporter)
                            raise
                    produced.append(Path(_where(written, cwd)))
                    new_dest, created_dirs = None, []
                    landed.append(True)
    except BaseException as exc:
        # The failing output's empty folders, after its own rollback above.
        # Folders only: a file is never deleted here, whoever wrote it (a
        # complete payload whose autostage `git add` failed, a partial
        # transfer, another run). Here, not around the dvc step, so a failure
        # anywhere after the mkdir (Ctrl-C during the index snapshot included)
        # is covered. dvc builds a new destination's folder tree before it
        # fetches, so that tree is walked first, deepest folders first.
        # What is at the destination is not this import's when dvc stopped
        # before writing anything (another dvc held its lock, no repo, no such
        # path), or when a pointer is there by now (another run's finished import).
        wrote_nothing = isinstance(exc, DvcOpError) and exc.wrote_nothing
        # Not when dvc wrote nothing, for that reason, and not through a link at
        # the destination: the folder it points to is not this import's, and on
        # Windows `rmdir` removes the link itself.
        if new_dest is not None and not wrote_nothing and not new_dest.is_symlink():
            created_dirs = [Path(d) for d, _, _ in os.walk(new_dest, topdown=False)] + created_dirs
        _remove_empty_dirs(created_dirs)
        if new_dest is not None and not wrote_nothing and not _pointer_at(target_dvc) and (new_dest.is_file() or new_dest.is_dir()):
            # Not there before this import, and a re-run refuses it: say what is
            # there and how to clear it, as an "if": a file another run put
            # there with no pointer can't be told apart. In the message, so the
            # error's own hint (or the CLI's) stays.
            where = _shown(new_dest, cwd)  # where dvc wrote, which `foo/..` names only resolved
            kind = "link" if new_dest.is_symlink() else "folder" if new_dest.is_dir() else "file"
            if kind == "folder":
                left = _first_files(new_dest)
                there = f"the folder {where} now holds {_named(left, cwd) if left else 'folders but no files'}"
            else:  # a link's folder is not listed: `rm` removes the link, not what it holds
                there = f"the {kind} {where} is now there"
            step = _if_left("this import", new_dest, cwd, kind)
            if isinstance(exc, DvcImportStorageMissing):
                exc.args = (f"{exc}; {there}", *exc.args[1:])
                exc.clear_first(f"clear the {kind} ({step})")  # in order: tell the producer, clear, re-run
            elif isinstance(exc, MintdError):
                exc.args = (f"{exc}; {there}; before re-running, {step}", *exc.args[1:])
            elif reporter is not None:
                reporter.warn(f"{there}; before re-running, {step}")
        if produced and reporter is not None:
            # EARLIER outputs are not rolled back — the failing one is, by
            # `_payload_backup`. Say what landed, so the user is not left
            # guessing at a half-written import.
            #
            # BaseException for the same reason as `bump_import`'s restore:
            # `run_streaming` re-raises KeyboardInterrupt unchanged, and Ctrl-C
            # partway through a multi-output import is the case where this
            # message matters most -- some of the payload is already on disk
            # and only this line names it. The block is a single reporter call,
            # so it cannot stall the interrupt, and the bare `raise` leaves the
            # exit code and the CLI's rendering unchanged.
            reporter.warn(
                f"{len(produced)} of {len(paths)} outputs were imported before "
                f"this failure and remain on disk: "
                + ", ".join(str(q) for q in produced)
            )
        if all_outputs and isinstance(exc, DvcOpError) and exc.hint is None:
            # A re-run of --all stops at the first output already imported, so
            # without access to this one (licensed raw data) only --path finishes.
            rest = paths[len(produced) + 1:]
            argv = [*again, *(a for r in rest for a in ("--path", r))]
            exc.hint = (f"if {paths[len(produced)]} is licensed data you have no access to,\n"
                        + (f"import the rest by name:\n{shlex.join(argv)}\n" if rest else "the other outputs are imported\n")
                        + "or retry with --dvc-arg=-v for verbose DVC output")
        raise
    _say_what_import_left(reporter, dumped, name=name, again=again, rev=rev, asked=asked, all_outputs=all_outputs,
                          got=paths)
    return produced


def _index_entries(git_ops: RegistryGitOps | None, pointer: Path) -> dict[str, str] | None:
    """What git's index holds for ``pointer`` and the `.gitignore` beside it, for `_restore_index`: dvc's
    `core.autostage` `git add`s both. None without git, or outside a work tree: no index to restore."""
    try:
        return git_ops.index_entries(pointer.parent, [pointer.name, ".gitignore"]) if git_ops is not None else None
    except GitOpError:
        return None


def _restore_index(
    git_ops: RegistryGitOps | None, pointer: Path, staged: dict[str, str] | None, reporter: Reporter | None,
) -> None:
    """Put back what `_index_entries` read, so the next commit doesn't record the pointer of an import that failed."""
    if git_ops is None or staged is None or _index_entries(git_ops, pointer) == staged:
        return
    try:
        git_ops.restore_index(pointer.parent, [pointer.name, ".gitignore"], staged)
    except GitOpError as exc:
        if reporter is not None:
            reporter.warn(f"could not restore git's index for {pointer.name} and .gitignore in {pointer.parent}: "
                          f"{exc.stderr.strip()}")


@contextmanager
def _pointer_put_back(
    pointer: Path, previous: bytes | None, staged: dict[str, str] | None, git_ops: RegistryGitOps | None,
    reporter: Reporter | None,
) -> Iterator[list[bool]]:
    """Put ``pointer`` back to ``previous``, and git's index to ``staged``, if the body raises: one dance for `bump`
    and for `import --force`. Nothing for a fresh import, which has no ``previous``, nor once the body has put
    something in the list it is given, its last step: a Ctrl-C while the old copy is deleted keeps the new import.

    Goes OUTSIDE `_payload_backup`: the old files go back first, which clears the partial download that may have
    filled the disk. Written only when dvc changed it, and through a temporary file and a rename, so a write that
    fails leaves the pointer whole. Such a failure is a warning: the error the user sees is the import's own.

    Where no data was before (an import nobody pulled) no old files go back, and what dvc wrote stays: named in a
    warning, never deleted."""
    had_data = os.path.lexists(dest := pointer.with_suffix(""))  # a dangling link too, as `_payload_backup`
    pin = DataDependency.from_dvc_file(pointer).contract_pin if previous is not None else ""
    landed: list[bool] = []
    try:
        yield landed
    except BaseException:
        if previous is None or landed:
            raise
        try:
            if not pointer.is_file() or pointer.read_bytes() != previous:
                # Text and back, byte for byte; at what a link points to, or the link would go.
                _atomic_write_text(Path(os.path.realpath(pointer)), previous.decode("utf-8"), newline="")
        except (OSError, KeyboardInterrupt) as exc:
            if reporter is not None:
                # HEAD's copy, not the staged one: that is dvc's new pointer if the index can't be put back either.
                reporter.warn(f"could not put {pointer} back as it was ({str(exc) or 'interrupted'})."
                              f"{' The files beside it are the old ones.' if had_data else ''} To get it back, take the "
                              f"committed one: git checkout HEAD -- {shlex.quote(str(pointer))} (or, if the last import "
                              f"or bump was never committed, import again with {f'--rev {pin} ' if pin else ''}--force)")
            if isinstance(exc, KeyboardInterrupt):
                raise
        finally:
            _restore_index(git_ops, pointer, staged, reporter)
            if reporter is not None and not had_data and _landed_a_file(dest):
                reporter.warn(f"what is at {dest} is from the import that failed; there was no data there before. "
                              f"Delete it before the next 'mintd data pull'")
        raise


def _landed_a_file(dest: Path) -> bool:
    """Whether an import put a file at ``dest``: the import twin of `clone_and_pull_product`'s `missing` check. A
    file, not `outs_materialized`: on an unpinned `.dir` out dvc writes the empty-directory hash beside an empty
    directory, which that probe counts as landed."""
    return dest.is_file() or (dest.is_dir() and any(f.is_file() for f in dest.rglob("*")))


def _require_deliverable(
    repo_url: str, path: str, pointer: Path, *, name: str, force: bool, rev_requested: bool, retry: str | None = None,
) -> None:
    """dvc exited 0 and landed no file for ``path``. Raise unless the
    producer's tree at the pin dvc recorded can deliver it empty (an empty
    directory out, say), judged by `_dvc_state.delivery` with the inputs
    `mintd check` uses, so the two cannot disagree. Offline: reads the
    producer's git, never its bucket."""
    pin = DataDependency.from_dvc_file(pointer).contract_pin
    if not pin:
        # `--dvc-arg=--no-exec` records no `rev_lock`: nothing was meant to
        # land, and an empty pin would fetch the producer's HEAD, not the rev
        # the user asked for.
        return
    retry = retry or ("re-run this import with --force" if force else "re-run this import")
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp)
        try:
            GitArchiveFetcher().checkout_at(repo_url, pin, tree)
        except FetchError as exc:
            access = (
                unreachable_repo_hint(repo_url) if exc.reason is FetchError.Reason.UNREACHABLE
                else f"check git access to {_credentials_out(repo_url)}"
            )
            raise UndeliverableImport(
                f"nothing was imported for {path!r} of {name!r} @ {pin[:7]}, and the "
                f"producer's DVC state there could not be read to say why: {exc.detail or exc.reason}",
                f"{access}, then {retry}",
            ) from exc
        storage = inspect_storage(tree)
        # `storage.dvc_refused` can't be set here: dvc import refuses such a producer's config first.
        verdict = delivery(
            tree, path, storage.dvc_remote_name or "", version_aware=storage.dvc_version_aware
        )
    if verdict.deliverable:
        return
    if rev_requested:
        # The producer may have fixed it since: their `check` judges HEAD.
        hint = (
            f"commit {pin[:7]} cannot deliver it: import a later --rev"
            f"{' with --force' if force else ''}, or ask the producer to "
            f"run 'mintd check' in {_credentials_out(repo_url)}, which names the repair"
        )
    else:
        hint = (
            f"this is the producer's to fix: ask them to run 'mintd check' in {_credentials_out(repo_url)}, "
            f"which names the repair, then {retry}"
        )
    raise UndeliverableImport(
        f"{path!r} of {name!r} @ {pin[:7]} cannot be delivered by 'mintd import': "
        f"{verdict.detail}; nothing was imported for it",
        hint,
    )


def _drop_nested_paths(paths: list[str], *, reporter: "Reporter | None") -> list[str]:
    """Drop any requested output that lives INSIDE another requested one.

    DVC cannot track `data/final/` and `data/final/b.csv` separately — the
    second is already in the first, and `dvc import` refuses the overlap. A
    producer listing both in `outputs[]` is publishing redundant metadata, not
    two products, but mirroring the producer's paths (D-A) put them on nested
    destinations: pointer one written, then `DvcImportDestinationExists`, exit
    1, half done. Shallowest first, so the surviving entry is always the one
    that covers the others.
    """
    unique = list(dict.fromkeys(paths))
    kept: list[str] = []
    for p in sorted(unique, key=lambda s: s.rstrip("/").count("/")):
        covering = next(
            (k for k in kept if p.rstrip("/").startswith(k.rstrip("/") + "/")), None
        )
        if covering is None:
            kept.append(p)
        elif reporter is not None:
            reporter.info(f"skipping {p}: already inside {covering}")
    return [p for p in unique if p in kept]


def _section(entry: dict[str, Any], key: str) -> dict[str, Any]:
    """One block of a catalog entry — `{}` unless the value really is a map.

    `CatalogEntry` is `extra="allow"` with no declared fields and
    `deserialize()` is `yaml.safe_load` + `model_validate`, so every value in
    a registry entry is arbitrary — and v1 metadata files can hold blocks
    that are scalars. Without this, `entry.get(k) or {}`
    followed by `.get(...)` raises `AttributeError: 'str' object has no
    attribute 'get'`, which exits `data import`, `--bump` and `data clone`
    alike as a raw traceback. One reader for every block so the guard cannot
    be forgotten at the next call site.
    """
    value = entry.get(key)
    return value if isinstance(value, dict) else {}


def _rows(section: dict[str, Any], key: str) -> list[Any]:
    """One list-valued field of a block — `[]` unless the value really is a
    list. `_section`'s twin, for the same reason: every value in a registry
    entry is arbitrary, so `section.get(k) or []` hands a scalar straight to a
    `for` loop and `data import --all` / `data clone --path` exit on
    `TypeError: 'bool' object is not iterable` rather than on a message. One
    reader for every list so a second caller cannot drift from the first.
    """
    value = section.get(key)
    return value if isinstance(value, list) else []


def _tracked_at(repo_url: str, pin: str, dvc_ops: DvcOps, reporter: "Reporter | None") -> list[str]:
    """Every out DVC tracks in the producer's tree at ``pin``, `.dvc`
    pointers and `dvc.lock` outs alike, raw and intermediate included: what
    `import --all` imports. Reads the producer's git, never its bucket. A lock
    entry for a stage dvc.yaml no longer declares is skipped and named, as
    `data_pull` does: dvc refuses to import it."""
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp)
        try:
            GitArchiveFetcher().checkout_at(repo_url, pin, tree)
        except FetchError as exc:
            raise ProducerError.from_fetch_error(exc) from exc
        stale: list[str] = []
        tracked = dvc_tracked_paths(tree, inspect_storage(tree).dvc_remote_name or "",
                                    declared=_dvc_stage_names(tree, dvc_ops), skipped=stale)
    if stale and reporter is not None:
        reporter.warn(f"skipped dvc.lock entries for {len(stale)} stage(s) dvc.yaml no longer declares, "
                      f"as dvc pull does: {abbreviate(sorted(stale))}")
    return sorted(tracked)


def _resolve_paths(
    entry: dict[str, Any],
    *,
    path: str | list[str] | None,
    name: str,
) -> list[str]:
    """Shared path resolver for `import_product` and `clone_and_pull_product`.

    ``path`` (a single string or a list of them) → exactly those; otherwise
    fall back to `data_products.primary`, raising when none is set or it isn't a string. Clone's default calls it
    on the cloned metadata.json, once it knows there is a primary. One resolver for both verbs so their selection
    semantics cannot drift. `--all` is not resolved here: it reads
    the producer's tree (`_tracked_at`), not the catalog.
    """
    data_products = _section(entry, "data_products")

    if path is not None:
        return [path] if isinstance(path, str) else list(path)

    primary = data_products.get("primary")
    if primary is not None and not isinstance(primary, str):
        # A v1 metadata.json can hold `primary` as a LIST.
        # Unmigrated, it reaches `p.rstrip("/")` in `import_product` (and the
        # pull targets in `clone_and_pull_product`) as an AttributeError. An
        # empty list, 0 or false is refused too: it is not a missing primary.
        raise UnknownProductPath(
            f"{name!r} has a non-string data_products.primary "
            f"({primary!r}); the producer's metadata.json needs migrating",
            hint="ask the producer to set data_products.primary to one path; until then, pass --path or --all",
        )
    if not primary:
        raise MissingPrimaryDataProduct(
            f"catalog entry {name!r} has no data_products.primary; pass --path or --all"
        )
    return [primary]


def _tracked_output_targets(entry: dict[str, Any]) -> list[str]:
    """The product's tracked outputs (`data_products.outputs[].path`), plus
    the primary if it isn't already listed among them."""
    data_products = _section(entry, "data_products")
    outputs = _rows(data_products, "outputs")
    # `isinstance(..., str)`, not `"path" in o`: the same row test
    # `_resolve_paths` uses. With the weaker one, `outputs: [{path: 7}]` put a
    # non-string into `tracked`, and `data clone --path x` died in
    # `normalize_target`'s `.replace` with `AttributeError: 'int' object has
    # no attribute 'replace'` instead of listing the real outputs.
    tracked = [
        o["path"]
        for o in outputs
        if isinstance(o, dict) and isinstance(o.get("path"), str)
    ]
    primary = data_products.get("primary")
    if primary and normalize_target(primary) not in {
        normalize_target(t) for t in tracked
    }:
        tracked.append(primary)
    return tracked


def _validate_requested_targets(
    entry: dict[str, Any], *, requested: list[str], name: str
) -> None:
    """Reject requested pull targets that aren't tracked outputs of the
    product — with a message listing the real outputs — instead of letting
    `dvc pull` fail later with a raw "no such target" stderr. Both sides are
    compared through `normalize_target` so `./x`, `x/`, and backslash
    spellings all match."""
    tracked = _tracked_output_targets(entry)
    known = {normalize_target(t) for t in tracked}
    unknown = [p for p in requested if normalize_target(p) not in known]
    if not unknown:
        return
    primary = _section(entry, "data_products").get("primary")
    primary_norm = normalize_target(primary) if primary else None
    listed = ", ".join(
        f"{normalize_target(t)} (primary)"
        if normalize_target(t) == primary_norm
        else normalize_target(t)
        for t in tracked
    ) or "<none>"
    unknown_desc = ", ".join(repr(p) for p in unknown)
    raise UnknownProductPath(
        f"catalog entry {name!r} has no tracked output {unknown_desc}; "
        f"tracked outputs: {listed}"
    )


def _cloned_metadata_entry(
    dest: Path, *, fallback: dict[str, Any]
) -> dict[str, Any]:
    """The cloned repo's `metadata.json` as a dict — the tracked-outputs
    source of truth at the *cloned rev*. Used to validate ``--path`` when
    ``--rev`` is pinned (the registry catalog serves HEAD, which can drift
    from an older tag). Falls back to the catalog entry when the file is
    missing, malformed, or has no usable `data_products` block."""
    try:
        data = json.loads((dest / "metadata.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback
    if not isinstance(data, dict) or not isinstance(
        data.get("data_products"), dict
    ):
        return fallback
    return data


def _require_repo_url(entry: dict[str, Any], *, name: str) -> str:
    url = _section(entry, "repository").get("github_url")
    if not url:
        raise ValueError(f"catalog entry {name!r} has no repository.github_url")
    return url


_NAME_FORBIDDEN = ("/", "\\", "..")


def _validate_clone_name(name: str) -> None:
    if not name or name in {".", ".."} or any(s in name for s in _NAME_FORBIDDEN):
        raise ValueError(f"invalid product name: {name!r}")


def _resolve_targets_in_clone(
    dest: Path, *, targets: list[str], name: str
) -> tuple[list[str], list[str]]:
    """Expand each selected catalog path to what the CLONED repo can serve
    for it (`_dvc_state.outs_matching`, three directions) and return
    ``(pull targets, unverified)``: the project-relative targets, sorted and
    de-duplicated, plus every selection that resolved ONLY as a sub-path of
    a directory out — the caller must check those landed (below).

    The catalog pre-filter proves a path is DECLARED; this proves DVC can
    serve it. The ordinary lab shape is a primary declared as `data/final/`
    while DVC tracks per-file outs beneath it and nothing at the directory
    itself; forwarded verbatim, `dvc pull data/final` exits 1 "does not
    exist as an output or a stage name" — so outs BENEATH the path are
    pulled by their own stamped targets. A path AT or UNDER a tracked out
    keeps its own spelling: dvc pulls a sub-path of a directory out
    granularly, and substituting the enclosing out would turn a one-file
    `--path` into a whole-directory download. The flip side: a declared
    sub-path the directory out's manifest does NOT contain is accepted by
    dvc too — `dvc pull data/final/stale` fetches the `.dir` manifest, lands
    nothing and exits 0 (the clone-resolver plan's U1). The manifest of an
    md5 `.dir` out is a cache object, not in git, so membership cannot be
    tested before the pull; such selections are returned as ``unverified``
    and `clone_and_pull_product` requires them on disk afterwards.

    Every selection was read from the rev's own metadata.json (the default's
    primary) or checked against it (`--rev --path`), so a miss is a stale
    declaration at that rev.

    Raises `UnknownProductPath` for a path that reaches no out, naming what
    the clone really tracks; the caller removes the clone.
    """
    remote_name = default_remote_name(dest) or ""  # outs match by path; data_pull refuses where a remote is needed
    resolved: set[str] = set()
    unverified: list[str] = []
    # Re-enumerates the clone once per selector (documented on
    # outs_matching); pass the out list through if --path lists ever get long.
    for declared in targets:
        matched = outs_matching(dest, declared, remote_name)
        if not matched:
            listed = ", ".join(sorted(dvc_tracked_paths(dest, remote_name))) or "<none>"
            cause = "the declaration is stale: the producer's metadata.json does not match what DVC tracks"
            raise UnknownProductPath(
                f"{name!r} declares {declared!r}, but the cloned "
                f"repo tracks nothing at, above, or beneath it ({cause}); "
                f"outs tracked in the clone: {listed}",
                hint=(
                    "the outs listed are what DVC tracks, not catalog outputs\n"
                    "pass --all to clone everything DVC tracks\n"
                    "or ask the producer to run 'mintd check'\n"
                    "then push the fix: the catalog job updates the entry"
                ),
            )
        declared_rel = normalize_target(declared)
        for out in matched:
            resolved.add(declared_rel if path_covers(out.target, declared_rel) else out.target)
        if declared_rel not in unverified and all(
            path_covers(out.target, declared_rel) and not path_covers(declared_rel, out.target)
            for out in matched
        ):
            unverified.append(declared_rel)
    return sorted(resolved), unverified


def _resolve_clone_dest(
    entry: dict[str, Any], *, name: str, dest: Path | None
) -> Path:
    if dest is not None:
        return dest
    project_type = _section(entry, "project").get("type") or "data"
    base = name
    for prefix in ("data_", "prj_"):
        if base.startswith(prefix):
            base = base[len(prefix):]
            break
    return Path.cwd() / project_full_name(project_type, base)


def _clone_failure(exc: GitOpError, *, repo_url: str, rev: str | None, dest: Path) -> MintdError:
    """A failed `git clone`, sorted the way every other producer read is: a
    branch, tag or SHA the reachable repo lacks is a missing pin; anything
    else is an unreachable producer. First, a clone that failed on this
    computer (a full disk, a name git won't check out here) says so, and one
    whose checkout failed for another reason says only that: a smudge filter
    (git-lfs's download) fails there too, and that is not this computer's."""
    if isinstance(exc, GitHubAccessMissing):  # refused before git ran: nothing was cloned
        return ProducerError.unreachable(repo_url, rev or "HEAD", str(exc))
    detail = f"clone to {dest} failed; partial clone left in place: {exc}"
    if (here := failed_here_hint(exc.stderr, str(dest.parent), tmp=False)) is not None:
        return CloneFailedHere(f"clone to {dest} failed on this computer; partial clone left in place: {exc}", hint=here)
    if "Clone succeeded, but checkout failed" in exc.stderr:
        return MintdError(detail, hint="git downloaded the repo, and its checkout failed\ngit's message above says why")
    if _classify_stderr(exc.stderr) is FetchError.Reason.PIN_MISSING:
        return ProducerError.pin_missing(repo_url, rev or "HEAD", detail)
    return ProducerError.unreachable(repo_url, rev or "HEAD", detail)


#: Files that hold a folder in git, or are DVC's own there: none of them is a kept primary's data.
_NOT_KEPT_DATA = frozenset({".gitkeep", ".keep", ".gitignore"})


def _kept_in_git(dest: Path, primary: str) -> bool:
    """Whether the clone holds the primary itself: a file at or inside it, within the clone, that is not a
    placeholder or a `.gitignore` (a DVC pointer there makes `outs_matching` match, so it is pulled instead).
    Right after the clone every file there is git's, since the destination was absent or empty. A path outside
    the clone (`../x`, an absolute path) never counts; one that can't be resolved (a NUL byte, a symlink loop)
    is refused, so the caller removes the clone."""
    try:  # resolve() raises on a NUL byte or (before 3.13) a symlink loop; Windows' scandir, on a NUL byte
        root, where = dest.resolve(), (dest / primary).resolve()
        if where == root or not where.is_relative_to(root):
            return False
        files = [where] if where.is_file() else [p for p in where.rglob("*") if p.is_file()]
    except (ValueError, OSError, RuntimeError) as exc:
        raise UnknownProductPath(f"the primary {primary!r} is not a usable path ({exc})") from exc
    return any(p.name not in _NOT_KEPT_DATA for p in files)


def _primary_target(dest: Path, fallback: dict[str, Any], *, name: str, reporter: "Reporter | None") -> list[str]:
    """Clone's default selection: the primary of the cloned metadata.json at the clone's rev (the catalog when it
    can't be read), through import's own `_resolve_paths`, so a primary that isn't a string is refused as import
    refuses it. Nothing to pull when there is no primary (said once: the code only) or when git keeps it
    (`_kept_in_git`, said once) and DVC tracks nothing at, above or beneath it."""
    entry = _cloned_metadata_entry(dest, fallback=fallback)
    if _section(entry, "data_products").get("primary") in (None, ""):
        if reporter is not None:
            reporter.info(f"{name} has no primary, so the clone holds its code only (--all pulls everything)")
        return []
    primary = normalize_target(_resolve_paths(entry, path=None, name=name)[0])
    if _kept_in_git(dest, primary) and not outs_matching(dest, primary, default_remote_name(dest) or ""):
        if reporter is not None:
            reporter.info(f"{name}'s primary {primary} is kept in git, so the clone already holds it")
        return []
    return [primary]


def _left_out(paths: list[str], got: list[str]) -> list[str]:
    """Each of ``paths`` nothing of which is in ``got``: neither at, above nor beneath one of them."""
    return sorted({p for p in paths if not any(path_covers(g, p) or path_covers(p, g) for g in got)})


def _say_what_clone_left(reporter: "Reporter | None", dest: Path, dvc_ops: DvcOps, *,
                         paths: list[str] | None, all_outputs: bool, pulled: list[str] | None) -> None:
    """After a plain clone (no --all, no --path): every out it didn't pull, as `data pull` lists them
    (stale lock entries and `cache: false` outs left out), by the path its pointer records, and how to
    pull them. Offline: the clone holds every pointer. Not listed, as `data pull` doesn't bring them
    either: the outs of a `dvc.yaml` below the clone's root. A pointer that can't be read is said, not
    raised: the clone stands."""
    if reporter is None or paths or all_outputs:
        return
    # Quietly: the clone's pull has read these files and said what in them it skips.
    log = logging.getLogger("mintd._dvc_state")
    level = log.level
    log.setLevel(logging.WARNING)
    try:
        outs = _all_dvc_outs(dest, default_remote_name(dest) or "", declared=_dvc_stage_names(dest, dvc_ops))
    except MintdError as exc:
        reporter.warn(f"can't say what the clone left on S3: {exc}")
        return
    finally:
        log.setLevel(level)
    # Lexical: a pulled out dvc linked into its cache is still the path its pointer names.
    tracked = [w for o in outs if o.use_cache and (w := inside(dest, workspace_path_for(dest, o), read="lexical"))]
    left = _left_out(tracked, pulled or [])
    if left:
        reporter.info(f"not downloaded: {len(left)} output{'s' if len(left) > 1 else ''} ({abbreviate(left, 3)})")
        reporter.info(f"to pull: mintd data pull [PATH…] inside {dest.name}/")


def _say_what_import_left(reporter: "Reporter | None", entry: dict[str, Any], *, name: str, again: list[str],
                          rev: str | None, asked: str | list[str] | None, all_outputs: bool, got: list[str]) -> None:
    """After a plain import (no --path, no --all): the catalog's other declared outputs, then commands that get
    them and everything the producer tracks, each of which runs as printed in this project (`again`, with the
    user's `--rev` and `--dest-root`). `--all` here needs `--force`: it stops on the primary just imported, and
    `--force` replaces the user's copy of it, an edit included.
    The catalog only: listing the rest would take a checkout of the producer, which a plain import doesn't make."""
    if reporter is None or asked is not None or all_outputs:
        return
    have = [g.rstrip("/") for g in got]
    others = _left_out([p.rstrip("/") for p in _tracked_output_targets(entry)], have)
    if others:
        reporter.info(f"not downloaded: {len(others)} other declared output{'s' if len(others) > 1 else ''} "
                      f"({abbreviate(others, 3)})")
        reporter.info(f"to get {'them' if len(others) > 1 else 'it'}: "
                      + shlex.join([*again, *(a for o in others for a in ("--path", o))]))
    reporter.info(f"everything the producer tracks, replacing your copy of {abbreviate(have)}: "
                  + shlex.join([*again, "--all", "--force"]))
    if rev is None:  # clone's --rev is a branch or tag, where import's is any commit
        reporter.info(f"or with its code, in a new folder: {shlex.join(['mintd', 'clone', name, '--all'])}")


def clone_and_pull_product(
    client: CatalogClient,
    dvc_ops: DvcOps,
    registry_git_ops: RegistryGitOps,
    fast_sync_ops: FastSyncOps,
    *,
    name: str,
    dest: Path | None = None,
    rev: str | None = None,
    paths: list[str] | None = None,
    all_outputs: bool = False,
    jobs: int | None = None,
    extra_dvc_args: list[str] | None = None,
    reporter: "Reporter | None" = None,
    aws_profile_name: str | None = None,
) -> "CloneResult":
    """Clone a published data product into a working directory + dvc pull it.

    Looks up `name` in the registry, full-clones the producer repo to
    `./<type>_<name>/` (or `dest` if provided), then pulls the product's
    primary, read from the cloned `metadata.json` at that rev (none: the
    clone holds the code only). ``all_outputs=True`` pulls
    everything DVC tracks instead, raw and intermediate data included;
    ``paths=[...]`` exactly those tracked outputs (files or directories), the
    same selection model as `import_product`'s ``--path``. The two are
    mutually exclusive.

    Returns a ``CloneResult`` (dest + best-effort cloned rev + remote
    bucket) so the CLI can render an informative completion line (slice
    38b). rev/bucket are best-effort (None on failure) and never block.
    ``pull_error_count`` carries the post-clone pull's failure count
    so the CLI can exit non-zero instead of
    printing a false ✓ line when targets could not be served.

    Raises:
        ValueError: invalid `name` (path-traversal characters), or
            `paths` combined with `all_outputs`.
        CatalogNotFound: `name` not in registry.
        ImportDestinationExists: dest exists and is non-empty.
        ProducerError: clone failed (UNREACHABLE).
        UnknownProductPath: a `paths` entry is not a tracked output of the
            catalog entry (checked *before* the clone at the default rev, or
            against the cloned repo's metadata.json when `rev` is pinned), or
            a selected path (`--path`, or the primary unless git keeps it in
            the clone) reaches no DVC out in the cloned repo, or the primary
            isn't a string. In the post-clone cases the clone is removed
            again so a corrected retry isn't blocked by
            ImportDestinationExists.
        DvcOpError: dvc pull failed after clone.
    """
    _validate_clone_name(name)
    if all_outputs and paths:
        raise ValueError("--all pulls everything, so it can't be combined with --path")
    entry = client.fetch(name)
    dumped = entry.model_dump()
    repo_url = _require_repo_url(dumped, name=name)

    # Resolve + validate --path targets BEFORE the (non-shallow, potentially
    # multi-GB) clone: a typo'd --path must fail without leaving a clone on
    # disk that would make the corrected retry trip over
    # ImportDestinationExists.
    targets: list[str] | None
    if paths:
        # One resolver with import_product. The no-flag default (the primary)
        # is resolved after the clone, from the cloned metadata.json; `--all`
        # stays targets=None, DVC's own discovery of every out.
        selected = _resolve_paths(dumped, path=list(paths), name=name)
        targets = [normalize_target(p) for p in selected]
        if rev is None:
            # The catalog entry mirrors the producer's HEAD, so at the
            # default rev the check can run here, pre-clone. With --rev
            # pinned the tracked outputs may differ from the catalog
            # snapshot; validation is deferred until after the clone and
            # runs against the cloned metadata.json at exactly that rev.
            _validate_requested_targets(dumped, requested=targets, name=name)
    else:
        targets = None

    resolved_dest = _resolve_clone_dest(dumped, name=name, dest=dest).resolve()
    if resolved_dest.exists() and any(resolved_dest.iterdir()):
        raise ImportDestinationExists(
            f"destination {resolved_dest} exists and is non-empty"
        )
    # A pre-existing EMPTY dest is the user's (`--dest .` is their cwd): on a
    # post-clone rejection only its contents go, never the directory itself.
    dest_created_here = not resolved_dest.exists()

    try:
        if reporter is not None:
            with reporter.status(f"Cloning {name} repository..."):
                registry_git_ops.clone(
                    repo_url, resolved_dest, shallow=False, branch=rev,
                )
        else:
            registry_git_ops.clone(
                repo_url, resolved_dest, shallow=False, branch=rev,
            )
    except GitOpError as exc:
        raise _clone_failure(exc, repo_url=repo_url, rev=rev, dest=resolved_dest) from exc

    unverified: list[str] = []
    if not all_outputs:
        # Post-clone, the repo is the source of truth for what a selector
        # can pull. Any rejection removes what this call just created so
        # the corrected retry doesn't fail with ImportDestinationExists.
        # Safe: the pre-clone guard guarantees resolved_dest was absent or
        # empty before the clone. data_pull stays OUTSIDE this try: a
        # DvcPullError must leave the (possibly partial) clone in place.
        try:
            # `--path`'s targets, resolved before the clone; else the default:
            # the git repo and the primary (`_primary_target`).
            selection = targets or _primary_target(resolved_dest, dumped, name=name, reporter=reporter)
            if paths and rev is not None:
                # Deferred half of the --path validation (see above): the
                # registry catalog serves HEAD's outputs, which can drift
                # from a pinned --rev. Validate against the cloned repo's
                # metadata.json at exactly that rev, falling back to the
                # catalog entry when it can't be read. Runs BEFORE the
                # expansion: it checks the DECLARED spelling.
                _validate_requested_targets(
                    _cloned_metadata_entry(resolved_dest, fallback=dumped),
                    requested=selection,
                    name=name,
                )
            # The catalog declares paths; DVC tracks outs. A declared
            # directory over per-file outs is not itself a dvc target, so
            # resolve every selection against what the clone tracks
            # before dvc sees it.
            targets, unverified = _resolve_targets_in_clone(
                resolved_dest, targets=selection, name=name,
            )
        except UnknownProductPath:
            if dest_created_here:
                shutil.rmtree(resolved_dest, ignore_errors=True)
            else:
                for child in resolved_dest.iterdir():
                    _remove_payload(child)
            raise

    pull_summary = data_pull(
        project_path=resolved_dest,
        targets=targets,
        dvc_ops=dvc_ops,
        fast_sync_ops=fast_sync_ops,
        jobs=jobs,
        extra_dvc_args=extra_dvc_args,
        reporter=reporter,
        aws_profile_name=aws_profile_name,
    )

    # A selection that resolved only as a sub-path of a directory out was
    # forwarded on the catalog's word; dvc accepts a sub-path its manifest
    # lacks, fetches the manifest, lands nothing and exits 0. That is a
    # failed target, not a clean pull: count it so the CLI drops the ✓ line.
    # A selection whose own pull failed was already reported and counted.
    missing = [
        p for p in unverified
        if p not in pull_summary.failed_targets and not (resolved_dest / p).exists()
    ]
    for p in missing:
        if reporter is not None:
            reporter.error(
                f"{p} is declared by the catalog but the producer's directory "
                f"out does not contain it at this rev; nothing was pulled for it",
                hint=(
                    "the declaration is stale: have the producer re-run "
                    "'mintd check' and push the fix (the catalog job updates the entry); "
                    f"the clone is kept — run 'mintd data pull' inside "
                    f"{resolved_dest.name}/ to land the whole directory out instead"
                ),
            )

    _say_what_clone_left(reporter, resolved_dest, dvc_ops, paths=paths, all_outputs=all_outputs, pulled=targets)

    # Best-effort provenance for the completion line (slice 38b). Neither
    # the resolved rev nor the bucket blocks the clone — both degrade to
    # None on failure.
    resolved_rev: str | None
    try:
        resolved_rev = registry_git_ops.current_commit(resolved_dest)
    except Exception:
        resolved_rev = None
    remote_bucket: str | None = None
    try:
        from ._dvc_state import get_remote_config, parse_s3_url
        url = get_remote_config(resolved_dest, require_default_remote(resolved_dest, local_ok=True)).get("url", "")
        remote_bucket, _ = parse_s3_url(url)
    except Exception:
        remote_bucket = None

    return CloneResult(
        dest=resolved_dest,
        rev=resolved_rev,
        remote_bucket=remote_bucket,
        pull_error_count=pull_summary.error_count + len(missing),
    )


def _remove_payload(path: Path) -> None:
    """Delete whatever is at `path` — directory, file, symlink or nothing.

    Neither primitive covers a payload path on its own: `shutil.rmtree` is a
    silent no-op on a file or a symlink (`ignore_errors` swallows its refusal)
    and `Path.unlink` refuses a directory. A payload is any of the three — a
    directory, a single file, or dvc's `cache.type = symlink` — so every place
    that clears one has to dispatch on the shape it finds.
    """
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def _import_destination(
    p: str, *, nested_root: Path, index: dict[str, Path], name: str, repo_url: str, force: bool, cwd: Path,
) -> tuple[Path, Path]:
    """Where output ``p`` lands, ``(dest, its pointer)``, or the refusal that
    stops the import. ``index`` is ``_imports_index`` of ``nested_root``."""
    # Mirror the producer's own path under the namespace (D-A). The
    # basename-only form collided two outputs sharing a leaf name
    # (`data/final/` + `archive/final/`) on one dest under `--all`.
    # Where the OS reaches it, as `nested_root` is: `p` can hold a `..` too.
    dest = physical(nested_root / Path(p.rstrip("/")))
    # `p` is producer-controlled and unnormalized (catalog
    # `outputs[].path` / `primary`, or an unchecked `--path`): `..`
    # escapes the project, and pathlib drops the left operand
    # entirely for an absolute path — where `import_product`'s forced
    # clear would then delete. Anchor on `nested_root`, the TIGHTER base:
    # `dest_root` alone lets `../<other-product>/data/final/` through,
    # landing on ANOTHER product's `.dvc`.
    if inside(nested_root, dest, read="follow", root_ok=True) is None:
        raise UnknownProductPath(
            f"{name!r} resolves output {p!r} to {_shown(dest, cwd)}, outside the "
            f"import root {_shown(nested_root, cwd)}; refusing to import or delete "
            f"outside it"
        )
    target_dvc = dest.parent / (dest.name + ".dvc")

    # Idempotence is keyed on the producer path this import RECORDS,
    # not where the pointer sits: checking `target_dvc` alone missed
    # pre-layout-change imports, so a re-import wrote a SECOND pointer
    # and a second copy of the payload, after which every `--bump`
    # died on `AmbiguousImport`. Same lookup `--bump` uses.
    existing = index.get(p.rstrip("/"))
    if existing is not None:
        _require_owner(existing, repo_url, name=name, cwd=cwd)
        if not force:
            raise ImportDestinationExists(
                f"{_shown(existing, cwd)} already imports {p!r} of {name!r}; "
                f"pass --force to re-import it, or remove that pointer and what it imported"
            )
        # Rewrite the pointer that exists rather than adding a sibling
        # beside it: the layout change deliberately moves nothing on
        # disk (the plan keeps `full_name` as the folder), so a forced
        # re-import of a legacy import stays where it is.
        target_dvc = existing
        dest = existing.with_suffix("")
    elif _pointer_at(target_dvc):
        _refuse_unlisted_pointer(target_dvc, dest, p, name=name, repo_url=repo_url, cwd=cwd,
                                 bumpable=nested_root.parent == physical(cwd / "data" / "imports"))
    elif dest.is_symlink() or dest.resolve().exists():
        # Something no pointer records is in the way: dvc imports INTO a
        # folder, a level down, and the landed check counts what it held
        # (exit 0, data nested); `--force` replaces a file. With or without
        # `force`, which never clears what no pointer records. Resolved:
        # `foo/..` reads as absent while `foo` is missing.
        holds = [q for q in index.values() if inside(dest, q, read="follow", root_ok=True) is not None]
        within = [q for q in index.values()
                  if inside(q.resolve().with_suffix(""), dest, read="follow", root_ok=True) is not None]
        why, hint = _occupied(dest, cwd, holds=holds, within=within)
        raise ImportDestinationExists(why, hint=hint)
    return dest, target_dvc


def _refuse_unlisted_pointer(
    target_dvc: Path, dest: Path, p: str, *, name: str, repo_url: str, cwd: Path, bumpable: bool,
) -> None:
    """Always raise for the pointer at ``target_dvc``, which the index doesn't list under ``p``, with or without
    `--force`: that re-imports this output and never replaces another, whether another product's import, this
    product's import of another output, or a pointer that isn't an import (`dvc add`, `dvc import-url`). Each
    hint works as printed: removing the pointer alone leaves its folder, which the next import refuses as a stray;
    `--bump` reads only `data/imports`, so its line comes only for an import there (``bumpable``); and dvc reads
    every `.dvc` in the project, so one with no `outs` fails an import anywhere until it is moved."""
    from ._registry_git_ops import https_remote
    from .imports import _read_yaml

    where, out = _shown(target_dvc, cwd), p.rstrip("/")
    held = [_where(dest, cwd)] if dest.is_symlink() or dest.exists() else []
    remove = _command(["rm", "-r", "--", *held], target_dvc, cwd)
    elsewhere = "import somewhere else with --dest-root"
    try:
        dep = DataDependency.from_dvc_file(target_dvc)
    except _NOT_AN_IMPORT as e:
        move = "move it, and what it tracks, out of the way"
        raise ImportDestinationExists(
            f"{where} is not a `dvc import` pointer (`dvc add` or `dvc import-url` wrote it, or it isn't a "
            f"pointer); nothing was imported there",
            hint=f"{move}\nor {elsewhere}" if isinstance(e, NotAnImportError) and _read_yaml(target_dvc).get("outs")
            else move,
        ) from None
    if https_remote(dep.producer_repo) != https_remote(repo_url):
        raise ImportDestinationExists(
            f"{where} imports {_credentials_out(dep.producer_repo)}, not {_credentials_out(repo_url)}: another product's import; "
            f"nothing was imported there",
            hint=f"{elsewhere}\nor remove that import first:\n{remove}",
        )
    theirs = dep.output_path.rstrip("/")
    if theirs == out:  # the index reads only the pointers dvc reads, so `.gitignore` hides this one
        raise ImportDestinationExists(
            f"{where} already imports {out!r} of {name!r}, but .gitignore hides it, so dvc skips it; nothing was imported",
            hint=f"stop ignoring {where} in .gitignore, then import again with --force\nor {elsewhere}",
        )
    bump = shlex.join(["mintd", "import", name, "--bump", "--path", theirs])
    raise ImportDestinationExists(
        f"{where} imports {theirs!r} of {name!r}, not {out!r}; nothing was imported there",
        hint="\nor ".join([*([f"to update that import:\n{bump}"] if bumpable else []), elsewhere,
                           f"remove it first, to import {out} here:\n{remove}"]),
    )


def _pointer_at(target_dvc: Path) -> bool:
    """Whether a pointer is at ``target_dvc``, for the refusals and for the
    failed import's note alike. Resolved: ``foo/../x.dvc`` does not exist while
    ``foo`` is missing (before an import makes it, and after a failed one
    removes it again), even when ``x.dvc`` does. ``realpath``, which unlike
    ``Path.resolve`` never raises on a link loop (Python 3.11 and 3.12). A
    link to nothing is there too: dvc would write the pointer through it."""
    return os.path.lexists(os.path.join(os.path.realpath(target_dvc.parent), target_dvc.name))


def _where(p: Path, cwd: Path) -> str:
    """``p`` where the OS reaches it (``_paths.physical``): relative to the project
    inside it, and absolute outside it, where a ``..`` would climb out from
    where the project really is. Spelled as the file system spells it; a
    message prints ``_shown``."""
    return inside(cwd, p, read="folder", root_ok=True) or physical(p).as_posix()


def _unprintable(c: str) -> bool:
    """A character a terminal acts on or can't print: a control (an escape, a
    newline), a format character (a right-to-left override), a lone surrogate
    (a name's undecodable byte) or a line or paragraph separator."""
    return unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp")


def _shown(p: Path, cwd: Path) -> str:
    """``p`` as a message names it (``_where``), each unprintable character
    escaped where it stands (``\\x1b``), so a name can neither repaint the
    terminal nor split a line."""
    return "".join(c.encode("unicode_escape").decode("ascii") if _unprintable(c) else c for c in _where(p, cwd))


def _command(words: list[str], p: Path, cwd: Path) -> str:
    """``words`` and then ``p``, as a command to paste; none for a name with an
    unprintable character, whose escaped form would name another path."""
    where = _where(p, cwd)
    if any(_unprintable(c) for c in where):
        return "remove it by hand (its name has a character mintd won't print)"
    return shlex.join([*words, where])


_NAMED = 8  # files a message names; walking stops once there is one more


def _first_files(folder: Path) -> list[Path]:
    """The first ``_NAMED + 1`` files under ``folder``, in name order, folder
    by folder: enough to name and to say there are more, without walking or
    sorting the whole tree."""
    found: list[Path] = []
    for root, dirs, files in os.walk(folder):
        dirs.sort()
        for f in sorted(files):
            found.append(Path(root) / f)
            if len(found) > _NAMED:
                return found
    return found


def _named(paths: list[Path], cwd: Path) -> str:
    return ", ".join(_shown(p, cwd) for p in paths[:_NAMED]) + (" and more" if len(paths) > _NAMED else "")


def _if_left(who: str, path: Path, cwd: Path, kind: str) -> str:
    """How to clear the folder, file or link (``kind``) at ``path`` if ``who``
    left it, and otherwise: what another run or the user put there can't be
    told apart. One wording for a failed import's note and the refusal of its
    re-run."""
    rm = ["rm", "-r", "--"] if kind == "folder" else ["rm", "--"]
    return f"if this is a {kind} {who} left, not yours: {_command(rm, path, cwd)}; otherwise move that {kind}"


def _occupied(dest: Path, cwd: Path, *, holds: list[Path], within: list[Path]) -> tuple[str, str]:
    """The refusal, message and hint, for something at ``dest`` that no pointer
    at its own place records: what is there and what to do about it. ``holds``
    are this product's import pointers inside it, ``within`` those whose
    folder it is in."""
    where = _shown(dest, cwd)
    nothing = "nothing was imported there"
    pointers = "import somewhere else with --dest-root, or remove those imports first"
    if holds:
        return f"{where} already holds imports ({_named(sorted(holds), cwd)}); {nothing}", pointers
    if within:
        return f"{where} is inside an earlier import ({_named(sorted(within), cwd)}); {nothing}", pointers
    folder = physical(dest)
    if folder.is_symlink() or not folder.is_dir():
        # A link is not listed, even to a folder: `rm` removes the link only.
        effect = "write where it points" if folder.is_symlink() else "replace it"
        return (
            f"{where} is already a {'link' if folder.is_symlink() else 'file'} and no pointer records it, "
            f"so the import would {effect}; {nothing}",
            "move or remove it, or import somewhere else with --dest-root",
        )
    down = f"so dvc would import into it, a level down; {nothing}"
    if next(folder.iterdir(), None) is None:
        return (f"{where} is already a folder, an empty one, {down}",
                f"it is empty and safe to remove: {_command(['rmdir', '--'], dest, cwd)}")
    # Not empty, so not known safe to remove, whatever it holds: `_first_files`
    # lists no file for a link to a folder.
    files = _first_files(folder)
    held = _named(files, cwd) if files else "folders but no files"
    return (
        f"{where} is already a folder and no pointer records it (it holds {held}), {down}",
        f"{_if_left('an earlier mintd import', dest, cwd, 'folder')}, or import somewhere else with --dest-root",
    )


def _missing_dirs(path: Path) -> list[Path]:
    """`path` and its ancestors that do not exist yet, resolved, deepest first.
    Resolved because `exists()` is False for `missing/..` even when the folder
    it names exists, which would mark that folder as new. Sorted because after
    a `..` the resolved folders are no longer in path order."""
    missing = {r for d in (path, *path.parents) if not (r := d.resolve()).exists()}
    return sorted(missing, key=lambda d: len(d.parts), reverse=True)


def _remove_empty_dirs(dirs: list[Path]) -> None:
    """Remove `dirs` in order while they are empty. `rmdir` never removes a
    folder with anything in it, and the first one that stays ends the walk."""
    for d in dirs:
        try:
            d.rmdir()
        except OSError:
            break


@contextmanager
def _payload_backup(dest: Path, *, engage: bool, name: str) -> Iterator[None]:
    """Rename `dest` aside for the duration of the body, and put it back if the
    body raises. D16: one dance for `bump` and for `import --force`.

    dvc treats an existing directory dest as a CONTAINER, nests the source
    basename inside it and then refuses the overlap, so the destination has to
    go — but not before its replacement exists. Deleting it outright meant a
    transfer that died mid-flight left the payload gone from the working tree
    (recoverable from the DVC cache with `dvc checkout`, but nothing said so)
    and the pointer still at the old rev, from a command the user ran with no
    `--force` anywhere. A
    rename inside the same directory is atomic and costs no extra disk.

    `engage` is the caller's own answer to "is this destination mine to move":
    `bump` derives `dest` from the `.dvc` it is rewriting, and `import` will
    only touch a destination that already has a pointer beside it. That second
    guard is load-bearing — without it a forced import destroys a stray
    unrelated directory that merely shares the name.
    """
    backup = dest.with_name(dest.name + ".mintd-bump-backup")
    # D14: a backup that is ALREADY there means the last run never finished.
    # `except BaseException` covers a soft failure, not a hard kill — power
    # loss, SIGKILL, an OOM reaper — and one of those mid-transfer leaves a
    # COMPLETE payload here and a half-written `dest`. Clearing it used to run
    # unconditionally one line before the rename, so the retry deleted the last
    # complete working copy and moved the partial corpse into its place (the
    # DVC cache normally still held the bytes; nothing told anyone). Refuse and
    # name the path: nothing on this path may delete anything. Above the
    # `moved` test deliberately — a kill between the rename and dvc's first
    # write leaves no `dest` at all, `moved` is then False, and a check below
    # would let the success path's clear eat the payload silently.
    # `is_symlink()` in its own right because `exists()` is False for a
    # dangling link (a pruned `cache.type = symlink`), and that link is the
    # only record of where the payload was.
    # Gated on `engage` for the same reason the clear below is gated on
    # `moved`: on a path where this helper will move nothing and delete
    # nothing, a `.mintd-bump-backup` beside the destination is none of its
    # business, and refusing there aborts imports that worked before while
    # asserting something false about a destination nothing ever imported.
    # The two gates are load-bearing FOR EACH OTHER — gate one without the
    # other and a plain import silently deletes the stray instead of refusing.
    # `bump` cannot tell the difference (its `engage` is true by construction);
    # `import` is the first caller that can pass False.
    if engage and (backup.exists() or backup.is_symlink()):
        pointer = dest.with_name(dest.name + ".dvc")
        raise StaleBackupExists(
            f"{backup} already exists: an earlier mintd transfer of {name!r} "
            f"was interrupted and left the previous payload there. Either "
            f"rebuild {dest} from the DVC cache with `dvc checkout --force "
            f"{pointer}` and delete the backup, or replace {dest} with the "
            f"backup; then retry"
        )
    # D15: every payload shape gets the rename-aside, not just a directory. A
    # `dest.is_dir() and not dest.is_symlink()` test left this False for the
    # two other ordinary shapes — an output that is a single file at HEAD, and
    # dvc's `cache.type = symlink` layout — which meant NO BACKUP AT ALL and
    # `--force` overwriting the payload with nothing to roll back to. That
    # `is_symlink()` conjunct was never a decision to exclude links: `is_dir()`
    # follows them, so it only separated a real directory from a link to one.
    # `rename` moves all three identically.
    moved = engage and (dest.exists() or dest.is_symlink())
    if moved:
        dest.rename(backup)
    try:
        yield
    except BaseException:
        # BaseException, not Exception: `run_streaming` re-raises
        # KeyboardInterrupt unchanged, so Ctrl-C during the transfer walked
        # past this restore and left the payload in the backup directory with
        # nothing naming it. Same call, and for the same reason, as
        # `enclave_pull`'s manifest flush. The block is local filesystem work
        # only, so it cannot stall the interrupt; the bare `raise` keeps the
        # exit code and the CLI's rendering unchanged.
        if moved:
            # Whatever the failed import left at `dest` has to go first, and it
            # is not always a directory: `rmtree` is a silent no-op on a file or
            # a symlink (`ignore_errors` swallows its refusal), so the rename
            # back then met the leftover and raised `NotADirectoryError` —
            # replacing the `DvcOpError` the CLI knows how to render with a
            # traceback, payload still sitting in `.mintd-bump-backup`.
            _remove_payload(dest)
            backup.rename(dest)
        raise
    # Gated on `moved` — see the refusal above, which this is paired with. An
    # ungated clear deletes a `.mintd-bump-backup` this helper never created.
    # KNOWN EDGE, not fixed: if the body
    # reports success WITHOUT materialising `dest` — `--no-exec` and
    # `--no-download` are forwarded to dvc verbatim and never post-checked —
    # this clears a payload the command only meant to re-point. Not fixed here
    # because `dest.exists()` cannot tell that case from an ordinary success,
    # and the flag-sniffing alternative puts dvc's CLI surface inside this
    # helper.
    if moved:
        _remove_payload(backup)


def bump_import(
    client: CatalogClient,
    dvc_ops: DvcOps,
    *,
    project_path: Path,
    name: str,
    path: str | None = None,
    extra_dvc_args: list[str] | None = None,
    producer_view_factory: Callable[[str], tuple[ProducerView, str]] | None = None,
    check_findings: list[CheckFinding] | None = None,
    registry_git_ops: RegistryGitOps | None = None,
    reporter: Reporter | None = None,
) -> "BumpResult":
    """Re-resolve one import at the producer's HEAD and rewrite its `.dvc`.

    `name` is the **data product name** (the catalog key — the same
    positional `import` takes) and `path` is the producer-side output path
    (the same selector as `--path`). D-A: `--bump` has no key space of its
    own; it reads the `(product, --path)` pair `import` does.

    Slice 7 consumes slice-6 `_consumer_findings` directly — `check_project`
    is the canonical "find drift" surface; this function is the canonical
    "act on drift" surface. Walking dependencies here would duplicate
    detection in two places (the resolver-sin slice 6 retired).

    `ProducerView.at_head` returns the resolved SHA alongside the view so
    `dvc import --rev <sha>` records the concrete commit, not the symbolic
    `HEAD` — preserving the pin semantics slice 5 introduced.

    Returns a ``BumpResult`` (old pin, new pin, changed flag, rewritten
    `.dvc` path) so the CLI can render the pin transition. Raises:

    - `ImportNotFound` — the `(name, path)` pair names no import on disk, or
      `check_project` has no consumer finding for it.
    - `AmbiguousImport` — several imported outputs and no `path`, two `.dvc`
      files recording the same producer path, or several `*_<name>` folders
      that could be the product's namespace.
    - `BumpBlocked(name, finding)` — the producer is broken at the pin
      (`pin_missing` / `metadata_missing` / `metadata_invalid`) or the
      warning is non-actionable (`unreachable` / `drift_unknown`). Carries
      the original finding so the call site can render the producer-side
      reason. A `schema_too_old` pin moves to HEAD when HEAD reads; when
      HEAD is too old as well this raises with the pin's finding, and when
      HEAD cannot be read, with a `drift_unknown` one.
    - `PrimaryRemovedAtHead` — HEAD's `data_products.primary` is `None`
      and the import records no output path of its own.
    - `MintdError` — the import was made at a branch other than the
      producer's default one (`_refuse_to_leave_a_branch`); a tag, a commit
      or the default branch bumps. `ProducerError` when that lookup fails.
    - `UndeliverableImport` — dvc exited 0 and landed no file, and the
      producer's HEAD cannot deliver the output. The previous files and
      pointer are put back, and git's index when ``registry_git_ops`` is given.
    """
    dvc_source = _resolve_import_source(client, project_path, name, path=path)
    dep = DataDependency.from_dvc_file(dvc_source)

    findings = (
        check_findings
        if check_findings is not None
        else check_project(project_path, upgrades=True)
    )
    finding = _find_consumer_finding_for_target(findings, source=dvc_source)
    if finding is None:
        raise ImportNotFound(
            consumer_walk_failure(findings)
            or f"no consumer finding for {name!r} (source={dvc_source})"
        )

    # Any other kind blocks below, with its own hint, and may come from a dead host: no second call to it.
    if finding.kind in ("drift", "up_to_date", "schema_too_old"):
        _refuse_to_leave_a_branch(dep, name)
    factory = producer_view_factory or ProducerView.at_head
    head = head_to_bump_to(
        name, [finding], read_head=lambda: factory(dep.producer_repo), source=dvc_source, pin=dep.contract_pin,
        retry=["mintd", "data", "import", name, "--bump", *(["--path", path] if path else [])],
    )
    if head is None:
        return BumpResult(changed=False, old_pin=dep.contract_pin, new_pin=None, dvc_path=None)
    head_view, head_sha = head
    # D-C2: bump the path this import RECORDS, not the producer's primary.
    # Re-importing the primary over a non-primary row put `final/` on disk
    # with the old `.dvc` orphaned beside a new one. The primary fallback
    # (and its PrimaryRemovedAtHead) still covers shapes that record no
    # output path of their own.
    if dep.output_path:
        target = dep.output_path
    else:
        try:
            target = head_view.primary_or_raise()
        except MissingPrimaryDataProduct as e:
            raise PrimaryRemovedAtHead(name, dep.producer_repo) from e

    # Rewrite the SAME `.dvc` file — deriving dest from the file being bumped
    # is layout-independent and guarantees nothing is orphaned.
    dest = dvc_source.with_suffix("")
    # D16: one backup dance, shared with `import --force`. `dvc_source` comes
    # from a fresh walk of the disk, so `engage` here is true by construction —
    # kept as the caller's own guard so both call sites read the same way.
    previous = dvc_source.read_bytes()
    staged = _index_entries(registry_git_ops, dvc_source)
    with (
        _pointer_put_back(dvc_source, previous, staged, registry_git_ops, reporter) as landed,
        _payload_backup(dest, engage=dvc_source.exists(), name=name),
    ):
        dvc_path = dvc_ops.import_(
            repo_url=dep.producer_repo,
            path=target,
            dest=dest,
            cwd=project_path,
            rev=head_sha,
            force=True,
            extra_args=extra_dvc_args,
        )
        # dvc exits 0 on a HEAD that can deliver nothing, and has by then rewritten the pointer.
        if not _landed_a_file(dest):
            _require_deliverable(dep.producer_repo, target, dvc_path, name=name, force=True,
                                 rev_requested=False, retry="re-run this import with --bump")
        landed.append(True)
    return BumpResult(
        changed=True, old_pin=dep.contract_pin, new_pin=head_sha, dvc_path=dvc_path,
    )


def _refuse_to_leave_a_branch(dep: DataDependency, name: str) -> None:
    """Raise when the import was made at a branch other than the producer's default one (`--rev fix-ages`):
    `--bump` moves an import to the default branch's newest commit, and would leave that branch without a word.
    Asked of the producer's git, before anything else is read or written, so an import that already matches the
    default branch is refused too and a lookup that fails moves nothing."""
    if dep.rev in ("", dep.contract_pin):  # a plain import records no rev; a bump records the commit as both
        return
    try:
        if not is_side_branch(dep.producer_repo, dep.rev):
            return
    except FetchError as exc:
        raise ProducerError.from_fetch_error(exc) from exc
    path = ["--path", dep.output_path] if dep.output_path else []
    stay = shlex.join(["mintd", "import", name, "--rev", dep.rev, "--force", *path])
    move = shlex.join(["mintd", "import", name, "--force", *path])
    raise MintdError(
        f"{name!r} was imported from the producer's branch {dep.rev!r}, and --bump moves an import to the default "
        f"branch; nothing was changed",
        hint=f"to stay on that branch, at its newest commit:\n{stay}\nor to move to the default branch's newest "
             f"version:\n{move}",
    )


_Head = TypeVar("_Head")


def head_to_bump_to(
    name: str,
    findings: list[CheckFinding],
    *,
    read_head: Callable[[], _Head],
    source: Path,
    pin: str,
    retry: list[str],
    field_path: str | None = None,
) -> _Head | None:
    """The one bump step `import --bump` and `enclave bump` take, from check's
    findings for one pinned target: None when it is up to date, else what
    ``read_head`` returns for the producer's HEAD, to move the pin to.

    One pin per target, so a finding that blocks blocks the bump, whatever the
    others say: every kind but `drift`, `up_to_date` and `schema_too_old`, a
    None kind included. Else drift moves the pin, and so does
    `schema_too_old`: `check` judges the schema at the pin and never reads
    HEAD, so HEAD is first read here, and moving off the old pin is the fix
    when it reads. When HEAD is too old as well this raises with the pin's
    finding; when it can't be read, with a `drift_unknown` one whose hint says
    the pin is intact and gives ``retry`` (argv, joined by shlex so a word with
    a space stays one), since only re-running the bump can tell.
    """
    blocked = next((f for f in findings if f.kind not in ("drift", "up_to_date", "schema_too_old")), None)
    if blocked is not None:
        raise BumpBlocked(name, blocked)
    too_old = next((f for f in findings if f.kind == "schema_too_old"), None)
    if too_old is None:
        return read_head() if any(f.kind == "drift" for f in findings) else None
    try:
        return read_head()
    except ProducerError as err:
        if err.reason == ProducerError.Reason.SCHEMA_TOO_OLD:
            raise BumpBlocked(name, too_old) from err
        unreadable = _head_unreadable_finding(source=source, pin=pin, err=err, field_path=field_path)
        raise BumpBlocked(name, replace(unreadable, hint=f"your pin {pin[:7]} is intact; once the producer's HEAD "
                                                         f"is readable, re-run: {shlex.join(retry)}")) from err


def _import_namespace(entry: dict[str, Any], name: str) -> str:
    """The `data/imports/` folder one product's imports live under:
    `project.full_name`, falling back to the catalog name. One definition
    for the import writer and the bump reader so the two cannot drift.

    The namespace must be ONE plain path component (`_validate_clone_name`'s
    rule, reused). It is producer-controlled and `import_product`'s
    containment check cannot cover it: `full_name = "."` makes
    `nested_root == dest_root`, which IS inside the import root, and
    `_imports_index` then walks the whole tree and hands back ANOTHER
    product's `.dvc`.

    SHAPE ONLY — two legal namespaces can still name one directory.
    `_require_owner` is what refuses those.
    """
    project = _section(entry, "project")
    ns = project.get("full_name") or name
    try:
        _validate_clone_name(ns)
    except (TypeError, ValueError):
        fix = (
            "fix project.full_name in the producer's metadata.json"
            if project.get("full_name")
            else "check the product name"
        )
        raise UnknownProductPath(
            f"{name!r} resolves its import namespace to {ns!r}; it must be "
            f"a single folder name — {fix}"
        ) from None
    return ns


def _imports_index(namespace_dir: Path, *, name: str) -> dict[str, Path]:
    """Map each import's recorded producer path (`deps[0].path`) to its
    `.dvc` file, within ONE product's namespace folder.

    Keyed on what `--path` names, read from the `.dvc` itself — so legacy
    (basename-flattened) and new (producer-path-mirrored) layouts resolve
    identically, with no compatibility branch. Only `dvc import` shapes are
    indexed; `dvc add` files and ones that can't be read are skipped.

    Raises `AmbiguousImport` when two `.dvc` files record the same producer
    path — the last-writer-wins shadowing D-A exists to kill; never resolved
    silently.
    """
    index: dict[str, Path] = {}
    if not namespace_dir.is_dir():
        return index
    for dvc_path in sorted(namespace_dir / rel for rel in discover_all_outs(namespace_dir)):
        try:
            dep = DataDependency.from_dvc_file(dvc_path)
        except _NOT_AN_IMPORT as e:
            # `UnreadablePointer`; a folder or a link to nothing isn't a file. This is the one read that meets it: the
            # index reads every pointer under the namespace, this output's at its real path (one outside is refused
            # before).
            if isinstance(e, OSError) and dvc_path.is_file():
                raise UnreadablePointer(f"can't read {dvc_path}: {str(e.strerror).lower()}; nothing was imported") from None
            continue
        key = dep.output_path.rstrip("/")
        if key in index:
            raise AmbiguousImport(
                f"two imports of {name!r} record the same producer path "
                f"{key!r}: {index[key]} and {dvc_path}; remove one"
            )
        index[key] = dvc_path
    return index


def _namespace_by_scan(imports_root: Path, name: str) -> str:
    """The import folder for `name` when the derived namespace names nothing.

    Folders are written as `project.full_name` — `<type>_<name>` for anything
    `mintd init` scaffolds — so those names are the only ones to look for, NOT any
    folder that happens to hold imports or ends in `_<name>` (`data_my_demo`
    is not `demo`'s). A bare output leaf must keep failing
    (D-A: one identifier), and picking the wrong folder re-pins another
    product, which `_require_owner` cannot catch on this arm. Returns `name`
    unchanged when nothing matches, so the caller raises `ImportNotFound`.
    """
    if not imports_root.is_dir():
        return name
    matches = sorted(
        n for n in {project_full_name(t, name) for t in ("data", "project", "enclave")}
        if (imports_root / n).is_dir()
    )
    if len(matches) > 1:
        raise AmbiguousImport(
            f"{name!r} has no import namespace of its own, and {len(matches)} "
            f"could be it: {', '.join(matches)}; remove or rename one"
        )
    return matches[0] if matches else name


def _require_owner(dvc_path: Path, repo_url: str | None, *, name: str, cwd: Path) -> None:
    """Refuse a pointer found under this product's namespace that records a
    DIFFERENT producer.

    `_import_namespace` checks the namespace's shape, never its identity, and
    two single-component namespaces can name ONE directory: `full_name`
    recased (APFS and NTFS are case-insensitive), copy-pasted verbatim from a
    sibling repo (bites on Linux too), or symlinked. The index then returns
    another product's `.dvc`, whose payload the force path `shutil.rmtree`s
    and whose pointer the import rewrites — exit 0, "✓ imported".

    Compares the URLs' https forms (``https_remote``): an import through a
    ``git@github.com:`` catalog entry records the https URL git used, and is
    the same producer. No case or unicode normalization is needed.
    `repo_url is None` skips the check: the bump reader has no catalog entry
    to compare against for a de-listed product.
    """
    from ._registry_git_ops import https_remote

    if repo_url is None:
        return
    owner = DataDependency.from_dvc_file(dvc_path).producer_repo
    if https_remote(owner) != https_remote(repo_url):
        raise UnknownProductPath(
            f"{_shown(dvc_path, cwd)} imports {_credentials_out(owner)}, not {_credentials_out(repo_url)}; refusing to "
            f"overwrite another product's import as {name!r} — if that "
            f"producer's repo moved, delete the file and re-import"
        )


def _resolve_import_source(
    client: CatalogClient, project_path: Path, name: str, *, path: str | None
) -> Path:
    """Resolve the `(product, --path)` pair to the one `.dvc` file it names."""
    owner: str | None = None
    try:
        dumped = client.fetch(name).model_dump()
        namespace = _import_namespace(dumped, name)
        # Optional, unlike `_require_repo_url`: an entry with no
        # `repository.github_url` must stay bumpable, so a missing or blank URL
        # means "no ownership evidence", not an error on this arm.
        owner = _section(dumped, "repository").get("github_url") or None
    except CatalogNotFound:
        # No entry means no `full_name` — and imports live under `full_name`,
        # which `mintd init` sets to `<type>_<name>`. It therefore never
        # equals the catalog name for a data product, so falling back to the
        # name resolved NOTHING for the case this arm exists to serve: an
        # import already on disk must stay bumpable when its entry is gone.
        # Still through `_import_namespace` so a user-supplied `..` cannot aim
        # the scan at the whole `data/` tree.
        namespace = _import_namespace({}, name)
    imports_root = project_path / "data" / "imports"
    if not (imports_root / namespace).is_dir():
        # The namespace comes from `project.full_name`, and the folder on disk
        # froze it at import time. Two ways they part company, and BOTH left
        # the import unbumpable: the entry is gone (so the fallback above is
        # the catalog name, which is never `<type>_<name>`), or the producer
        # renamed `full_name` since. Find the folder rather than insist on the
        # derived name.
        namespace = _namespace_by_scan(imports_root, name)
    index = _imports_index(imports_root / namespace, name=name)
    if not index and (hidden := [imports_root / namespace / p for p in gitignored_pointers(imports_root / namespace)]):
        raise ImportNotFound(f"{name!r} is imported, but .gitignore hides {_named(hidden, project_path)}, so dvc skips it",
                             hint="remove or narrow the ignore rule, then re-run; this command names its file and line: "
                                  f"git check-ignore -v --no-index -- {shlex.quote(_shown(hidden[0], project_path))}")

    if path is not None:
        key = path.rstrip("/")
        if key not in index:
            raise ImportNotFound(
                f"{name!r} has no import for path {path!r} in {project_path}; "
                f"imported paths: {sorted(index) if index else 'none'}"
            )
        resolved = index[key]
    elif len(index) == 1:
        resolved = next(iter(index.values()))
    elif not index:
        raise ImportNotFound(f"{name!r} not imported in {project_path}")
    else:
        # No "resolve the primary" arm on purpose: a `.dvc` does not record
        # that it *was* the primary, and a producer rename would make "the
        # primary" name two different things at pin and at HEAD.
        raise AmbiguousImport(
            f"{name!r} has {len(index)} imported outputs; pass --path to pick "
            f"one of: {sorted(index)}"
        )
    # The bump arm has no containment check, so this is its only guard
    # against acting on another product's pointer.
    _require_owner(resolved, owner, name=name, cwd=project_path)
    return resolved


def _find_consumer_findings_for_target(
    findings: list[CheckFinding], *, source: Path, field_path: str | None = None
) -> list[CheckFinding]:
    return [
        f for f in findings
        if f.section == "consumer" and f.source == source and f.field_path == field_path
    ]


def _find_consumer_finding_for_target(
    findings: list[CheckFinding], *, source: Path, field_path: str | None = None
) -> CheckFinding | None:
    matches = _find_consumer_findings_for_target(
        findings, source=source, field_path=field_path
    )
    return matches[0] if matches else None
