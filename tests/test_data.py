"""Tests for `bump_import` (slice 7) and `ProducerView.at_head`.

`bump_import` consumes slice-6 `_consumer_findings` and re-resolves the
producer's `data_products.primary` at HEAD. These tests exercise the
severity dispatch, the batch `check_findings` injection seam, the default
`ProducerView.at_head` factory wiring, and the `(view, sha)` return shape
of `at_head`.
"""

from __future__ import annotations

import contextlib
import json
import shutil
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mintd.catalog import InMemoryCatalogClient
from mintd.check import CheckFinding, check_project
from mintd.cli import _render_bump_blocked
from mintd.data import (
    AmbiguousImport,
    BumpBlocked,
    ImportDestinationExists,
    ImportNotFound,
    PrimaryRemovedAtHead,
    UnknownProductPath,
    bump_import,
)
from mintd.enclave import EnclaveManifest, enclave_bump
from mintd.model import DataProductOutput, DataProducts, Metadata
from mintd.producer import ProducerError, ProducerView

from tests._fakes.dvc_ops import _FakeDvcOps
from tests._enclave_fixtures import client_with_demo_map, stage_enclave_manifest
from tests._fakes.producer import StaticFetcher

FIXTURES = Path(__file__).parent / "fixtures"
MINIMAL = FIXTURES / "metadata_v2_minimal.json"
STANDALONE_IMPORT = FIXTURES / "dvc_files" / "standalone_import.dvc"

REPO_URL = "https://github.com/example-org/demo-map"
PIN_SHA = "4f7c2a1abcd1234567890abcdef0123456789abc"  # matches fixture
HEAD_SHA = "b" * 40


def _stage_project(
    tmp_path: Path, *, dvc_filename: str = "core_rows.dvc", namespace: str = "core_rows"
) -> Path:
    """Lay out a project with metadata.json + one canonical .dvc import.

    The import sits under `data/imports/<namespace>/` — the folder D-A's
    resolution scans. The default matches the bump tests' product name
    (their `InMemoryCatalogClient` is empty, so `_resolve_import_source`
    falls back to the name itself as the namespace).

    Returns the path to the staged `.dvc` file.
    """
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    imports_dir = tmp_path / "data" / "imports" / namespace
    imports_dir.mkdir(parents=True, exist_ok=True)
    dvc_path = imports_dir / dvc_filename
    shutil.copy(STANDALONE_IMPORT, dvc_path)
    return dvc_path


def _view_with_primary(primary: str | None) -> ProducerView:
    meta = Metadata.model_validate_json(MINIMAL.read_text(encoding="utf-8"))
    meta = meta.model_copy(
        update={
            "data_products": DataProducts(
                primary=primary,
                outputs=[
                    DataProductOutput(
                        path=primary,
                        description="desc",
                        primary=True,
                        last_published="2023-01-01T00:00:00Z",
                    )
                ]
                if primary
                else [],
            )
        }
    )
    return ProducerView(repo=REPO_URL, pin=HEAD_SHA, metadata=meta)


def _drift_finding(source: Path) -> CheckFinding:
    return CheckFinding(
        severity="warning",
        section="consumer",
        message=(
            "upgrade available: producer now publishes "
            "'outputs/new.parquet' (you have 'core_rows')"
        ),
        source=source,
        kind="drift",
    )


def _up_to_date_finding(source: Path) -> CheckFinding:
    return CheckFinding(
        severity="info",
        section="consumer",
        message="up to date",
        source=source,
        kind="up_to_date",
    )


# ---------------------------------------------------------------------------
# Severity dispatch
# ---------------------------------------------------------------------------


def test_bump_up_to_date_returns_none(tmp_path: Path) -> None:
    dvc_path = _stage_project(tmp_path)
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()

    result = bump_import(
        client,
        fake,
        project_path=tmp_path,
        name="core_rows",
        check_findings=[_up_to_date_finding(dvc_path)],
    )

    assert result.changed is False
    assert result.dvc_path is None
    assert result.new_pin is None
    assert fake.calls == []


def test_a_failed_bump_leaves_the_payload_in_place(tmp_path: Path) -> None:
    """`bump_import` deleted the payload BEFORE the re-import. A producer that
    went unreachable mid-bump then left the directory gone and the `.dvc`
    still at the old pin — from `mintd data import X --bump`, with no `--force`
    anywhere. Recoverable via `dvc checkout`, but the researcher was not told
    so, and re-pulling a large product is not free.

    Mutation: replace the rename/restore with `shutil.rmtree(dest)` before the
    import -> `payload.is_dir()` reddens.
    """
    from mintd._dvc_ops import DvcOpError

    dvc_path = _stage_project(tmp_path)
    payload = dvc_path.with_suffix("")
    payload.mkdir()
    (payload / "irreplaceable.csv").write_text("keep me\n", encoding="utf-8")

    fake = _FakeDvcOps()
    fake.import_raises = DvcOpError("dvc import failed (exit 1): Failed to clone repo")

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary("outputs/core_rows/"), HEAD_SHA

    with pytest.raises(DvcOpError):
        bump_import(
            InMemoryCatalogClient(),
            fake,
            project_path=tmp_path,
            name="core_rows",
            producer_view_factory=factory,
            check_findings=[_drift_finding(dvc_path)],
        )

    assert payload.is_dir(), "the payload was deleted by a bump that then failed"
    assert (payload / "irreplaceable.csv").read_text() == "keep me\n"
    assert not list(payload.parent.glob("*.mintd-bump-backup"))


def test_a_bump_that_fails_after_dvc_rewrote_the_pointer_puts_the_pointer_back(tmp_path: Path) -> None:
    """dvc can rewrite the `.dvc` to the new pin and then exit non-zero. The backup puts the old files back, so the
    pointer beside them has to be the old one too, byte for byte.

    Mutation: drop `dvc_source.write_bytes(previous)` in `bump_import` -> the pointer records HEAD over the old files."""
    from mintd._dvc_ops import DvcOpError

    dvc_path = _stage_project(tmp_path)
    before = dvc_path.read_bytes()

    class _RewritesThenFails(_FakeDvcOps):
        def import_(self, **kwargs: Any) -> Path:
            super().import_(**kwargs)
            raise DvcOpError("dvc import failed (exit 1): the transfer was cut")

    with pytest.raises(DvcOpError):
        bump_import(
            InMemoryCatalogClient(), _RewritesThenFails(), project_path=tmp_path, name="core_rows",
            producer_view_factory=lambda repo: (_view_with_primary("outputs/core_rows/"), HEAD_SHA),
            check_findings=[_drift_finding(dvc_path)],
        )

    assert dvc_path.read_bytes() == before


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_an_interrupted_bump_leaves_the_payload_in_place(
    tmp_path: Path, interrupt: type[BaseException]
) -> None:
    """The rollback caught `Exception`, and Ctrl-C is not one.

    `run_streaming` re-raises `KeyboardInterrupt` unchanged (`_subprocess.py`,
    the `proc.wait` handler), so Ctrl-C during the `dvc import` of a large
    product walked straight past the restore: the payload was left in
    `<dest>.mintd-bump-backup`, the `.dvc` still at the old pin, and `main`
    printed only "interrupted by user". Nothing named the moved directory.

    Mutation: `except BaseException` -> `except Exception` in `bump_import`
    -> both cells redden on `payload.is_dir()`.
    """
    dvc_path = _stage_project(tmp_path)
    payload = dvc_path.with_suffix("")
    payload.mkdir()
    (payload / "irreplaceable.csv").write_text("keep me\n", encoding="utf-8")

    fake = _FakeDvcOps()
    fake.import_raises = interrupt()

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary("outputs/core_rows/"), HEAD_SHA

    with pytest.raises(interrupt):
        bump_import(
            InMemoryCatalogClient(),
            fake,
            project_path=tmp_path,
            name="core_rows",
            producer_view_factory=factory,
            check_findings=[_drift_finding(dvc_path)],
        )

    assert payload.is_dir(), "an interrupted bump left the payload moved aside"
    assert (payload / "irreplaceable.csv").read_text() == "keep me\n"
    assert not list(payload.parent.glob("*.mintd-bump-backup"))


def _link_target(p: Path) -> Path:
    r"""The path a symlink points at, without Windows' extended-length prefix.

    `Path.readlink()` returns `\\?\C:\...` on Windows and the bare target on
    POSIX. That prefix is a Win32 API artifact, not part of the identity these
    tests assert — "the payload came back as the same link", not "the string
    round-trips byte for byte".
    """
    return Path(str(p.readlink()).removeprefix("\\\\?\\"))


class _PartialThenFailDvcOps(_FakeDvcOps):
    """dvc that writes part of the destination and then dies.

    A real `dvc import` that loses its connection mid-transfer leaves a
    partly-written `dest` behind. `_FakeDvcOps.import_raises` fires before
    touching the disk, so no existing test reaches that shape.

    `shape` is what the corpse looks like. A directory is the common case, but
    not the only one: the output can be a single file at HEAD (exactly the
    drift a bump acts on), and dvc's `cache.type = symlink` — the standard way
    a lab avoids a second copy of a large product — leaves a symlink.
    """

    def __init__(self, shape: str = "dir") -> None:
        super().__init__()
        self.shape = shape

    def import_(self, **kwargs: Any) -> Path:
        from mintd._dvc_ops import DvcOpError

        dest: Path = kwargs["dest"]
        # `--force` clears whatever is at `dest` before writing. Only reachable
        # once the backup covers non-directory payloads: until then `dest` was
        # either absent or already renamed aside, so the fake never met one.
        # Without it the fake dies on the payload it is meant to replace
        # (`mkdir` over an existing file, `symlink_to` over an existing link)
        # and raises `FileExistsError` instead of the dvc error under test.
        if dest.is_dir() and not dest.is_symlink():
            shutil.rmtree(dest)
        else:
            dest.unlink(missing_ok=True)
        if self.shape == "dir":
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "half.csv").write_text("truncated\n", encoding="utf-8")
        elif self.shape == "file":
            dest.write_text("truncated\n", encoding="utf-8")
        else:
            cached = dest.with_name("half-cache")
            cached.mkdir(parents=True, exist_ok=True)
            (cached / "half.csv").write_text("truncated\n", encoding="utf-8")
            dest.symlink_to(cached)
        raise DvcOpError("dvc import failed (exit 1): connection reset by peer")


@pytest.mark.parametrize("shape", ["dir", "file", "symlink"])
def test_a_bump_that_fails_midway_restores_over_the_partial_destination(
    tmp_path: Path, shape: str
) -> None:
    """The restore has to clear what the failed import left behind first.

    Without the clear, `backup.rename(dest)` meets the leftover and raises
    `OSError` — which replaces the dvc error the CLI knows how to render (the
    `--bump` arm catches `DvcOpError`, not `OSError`), so the researcher gets
    a traceback out of `main()` and the payload stays in `.mintd-bump-backup`
    under a name nothing mentions.

    The leftover is not always a directory, and `rmtree` alone is a silent
    no-op on the other two shapes, so `file` and `symlink` both died on
    `NotADirectoryError` inside the handler until the clear stopped assuming.

    Mutations: drop the clear entirely -> `dir` reddens; narrow it back to a
    bare `shutil.rmtree(dest, ignore_errors=True)` -> `file` and `symlink`
    redden; drop `not dest.is_symlink()` from it -> `symlink` reddens. The
    other failure tests kill none of these: their fake raises before writing
    anything, so `dest` is absent and the bare rename succeeds.
    """
    from mintd._dvc_ops import DvcOpError

    dvc_path = _stage_project(tmp_path)
    payload = dvc_path.with_suffix("")
    payload.mkdir()
    (payload / "irreplaceable.csv").write_text("keep me\n", encoding="utf-8")

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary("outputs/core_rows/"), HEAD_SHA

    with pytest.raises(DvcOpError):
        bump_import(
            InMemoryCatalogClient(),
            _PartialThenFailDvcOps(shape),
            project_path=tmp_path,
            name="core_rows",
            producer_view_factory=factory,
            check_findings=[_drift_finding(dvc_path)],
        )

    assert payload.is_dir() and not payload.is_symlink()
    assert (payload / "irreplaceable.csv").read_text() == "keep me\n"
    assert not (payload / "half.csv").exists()
    assert not list(payload.parent.glob("*.mintd-bump-backup"))


@pytest.mark.parametrize("shape", ["file", "symlink", "dangling_symlink"])
def test_a_failed_bump_restores_a_payload_that_is_not_a_directory(
    tmp_path: Path, shape: str
) -> None:
    """D15: a single-file payload and a symlinked one deserve the rename-aside
    a directory gets.

    The backup was guarded by `dest.is_dir() and not dest.is_symlink()`, so
    every other shape took NO BACKUP AT ALL and `dvc import --force` then
    overwrote the payload with nothing to roll back to. Both shapes are
    ordinary: an output that is a single file at HEAD (exactly the drift a
    bump acts on), and dvc's `cache.type = symlink` layout. The restore side
    already NAMES both — the fix acknowledged them while the backup side still
    skipped them.

    `not dest.is_symlink()` was never a decision to exclude symlinks:
    `Path.is_dir()` follows them, so that conjunct only ever separated "a real
    directory" from "a link to one". `dest.rename(backup)` works identically
    for a directory, a file and a symlink.

    A dangling link needs `is_symlink()` in its own right — `dest.exists()` is
    False for one, so an `exists()`-only widening still skips it. A pruned dvc
    cache leaves exactly that behind, and the link is the only record of where
    the payload was.

    Mutations: put `dest.is_dir() and not dest.is_symlink()` back -> all three
    redden; widen to `dest.exists()` alone -> `dangling_symlink` reddens. The
    directory cells above kill neither.
    """
    from mintd._dvc_ops import DvcOpError

    dvc_path = _stage_project(tmp_path)
    payload = dvc_path.with_suffix("")
    store = tmp_path / "dvc-cache-store"
    if shape == "file":
        payload.write_text("keep me\n", encoding="utf-8")
    else:
        if shape == "symlink":
            store.mkdir()
            (store / "irreplaceable.csv").write_text("keep me\n", encoding="utf-8")
        payload.symlink_to(store)

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary("outputs/core_rows/"), HEAD_SHA

    with pytest.raises(DvcOpError):
        bump_import(
            InMemoryCatalogClient(),
            _PartialThenFailDvcOps("dir"),
            project_path=tmp_path,
            name="core_rows",
            producer_view_factory=factory,
            check_findings=[_drift_finding(dvc_path)],
        )

    if shape == "file":
        assert payload.is_file() and not payload.is_symlink(), (
            "the single-file payload was destroyed by a bump that then failed"
        )
        assert payload.read_text(encoding="utf-8") == "keep me\n"
    else:
        assert payload.is_symlink(), (
            "the symlinked payload was destroyed by a bump that then failed"
        )
        assert _link_target(payload) == store
        assert payload.exists() is (shape == "symlink")
    if shape == "symlink":
        assert (store / "irreplaceable.csv").read_text(encoding="utf-8") == "keep me\n"
    assert not list(payload.parent.glob("*.mintd-bump-backup"))


@pytest.mark.parametrize("case", ["partial-dest", "no-dest", "dangling-backup"])
def test_a_bump_refuses_a_stale_backup_instead_of_destroying_it(
    tmp_path: Path, case: str
) -> None:
    """D14: `.mintd-bump-backup` already there means the LAST bump never
    finished, and what is in it may be the last complete working copy (the
    DVC cache normally holds the same bytes).

    `except BaseException` covers a soft failure, not a hard kill — power
    loss, SIGKILL, an OOM reaper. One of those mid-transfer leaves a complete
    payload in `.mintd-bump-backup` and a half-written `dest`. On the retry
    `_remove_payload(backup)` ran unconditionally one line before
    `dest.rename(backup)`, so the retry deleted the last complete working copy and
    moved the partial corpse into its place; if that import also failed, the
    restore handed the researcher the corpse.

    `no-dest` is the same kill a moment earlier — after the rename, before
    dvc wrote anything. `moved` is then False, so the retry takes no backup,
    succeeds, and the success path's `_remove_payload(backup)` deletes the old
    payload silently. The refusal has to sit ABOVE `if moved:` to cover it.

    `dangling-backup` is dvc's `cache.type = symlink` layout after the cache
    was pruned: `backup.exists()` is False for a dangling link, and that link
    is the only record of where the payload was — the same reason `moved`
    tests `is_symlink()` in its own right.

    Nothing on this path may delete anything: refuse, name the backup, and let
    the user look.

    Mutations: drop the refusal -> all three redden; narrow it to
    `backup.exists()` -> `dangling-backup` reddens; move it inside `if moved:`
    -> `no-dest` reddens.
    """
    dvc_path = _stage_project(tmp_path)
    payload = dvc_path.with_suffix("")
    backup = payload.with_name(payload.name + ".mintd-bump-backup")
    store = tmp_path / "pruned-dvc-cache"

    if case == "dangling-backup":
        backup.symlink_to(store)
    else:
        backup.mkdir()
        (backup / "irreplaceable.csv").write_text("keep me\n", encoding="utf-8")
    if case != "no-dest":
        payload.mkdir()
        (payload / "half.csv").write_text("truncated\n", encoding="utf-8")

    fake = _FakeDvcOps()

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary("outputs/core_rows/"), HEAD_SHA

    with pytest.raises(ImportDestinationExists) as excinfo:
        bump_import(
            InMemoryCatalogClient(),
            fake,
            project_path=tmp_path,
            name="core_rows",
            producer_view_factory=factory,
            check_findings=[_drift_finding(dvc_path)],
        )

    assert str(backup) in str(excinfo.value), "the refusal must name the backup"
    assert fake.calls == [], "the import ran over a payload nobody had looked at"
    if case == "dangling-backup":
        assert backup.is_symlink(), "the only record of where the payload was is gone"
        assert _link_target(backup) == store
    else:
        assert (backup / "irreplaceable.csv").read_text(encoding="utf-8") == "keep me\n", (
            "the retry destroyed the last complete payload"
        )
    if case != "no-dest":
        assert (payload / "half.csv").read_text(encoding="utf-8") == "truncated\n"


def test_a_successful_bump_leaves_no_backup_beside_a_file_payload(
    tmp_path: Path,
) -> None:
    """The backup is cleaned up with `shutil.rmtree(..., ignore_errors=True)`,
    a silent no-op on anything that is not a directory.

    Harmless while only directories were moved aside; once a single-file
    payload is too (D15), every SUCCESSFUL bump leaves
    `<name>.mintd-bump-backup` sitting in `data/imports/` — a stale copy of
    the old payload under a name nothing mentions, growing one per bump.

    Mutation: `_remove_payload(backup)` on the success path ->
    `shutil.rmtree(backup, ignore_errors=True)` -> reddens. This is the cost
    of the widening, so it cannot redden before it: with the old guard no
    backup is taken here at all.
    """
    dvc_path = _stage_project(tmp_path)
    payload = dvc_path.with_suffix("")
    payload.write_text("stale\n", encoding="utf-8")

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary("outputs/core_rows/"), HEAD_SHA

    result = bump_import(
        InMemoryCatalogClient(),
        _FakeDvcOps(),
        project_path=tmp_path,
        name="core_rows",
        producer_view_factory=factory,
        check_findings=[_drift_finding(dvc_path)],
    )

    assert result.changed is True
    assert not list(payload.parent.glob("*.mintd-bump-backup"))


def test_bump_forwards_extra_dvc_args(tmp_path: Path) -> None:
    """`--jobs` rides `extra_args` as `-j <n>`, the same seam the plain import
    arm uses. `bump_import` had no parameter for it at all, so the CLI's
    assembled argv was built and dropped."""
    dvc_path = _stage_project(tmp_path)
    fake = _FakeDvcOps()

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary("outputs/core_rows/"), HEAD_SHA

    bump_import(
        InMemoryCatalogClient(),
        fake,
        project_path=tmp_path,
        name="core_rows",
        extra_dvc_args=["--verbose", "-j", "8"],
        producer_view_factory=factory,
        check_findings=[_drift_finding(dvc_path)],
    )

    assert fake.calls[0].extra_args == ["--verbose", "-j", "8"]


def test_a_successful_bump_clears_the_backup(tmp_path: Path) -> None:
    """The safety copy must not survive the bump it protected."""
    dvc_path = _stage_project(tmp_path)
    payload = dvc_path.with_suffix("")
    payload.mkdir()
    (payload / "old.csv").write_text("old\n", encoding="utf-8")

    fake = _FakeDvcOps()

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary("outputs/core_rows/"), HEAD_SHA

    bump_import(
        InMemoryCatalogClient(),
        fake,
        project_path=tmp_path,
        name="core_rows",
        producer_view_factory=factory,
        check_findings=[_drift_finding(dvc_path)],
    )

    assert not list(payload.parent.glob("*.mintd-bump-backup"))


def test_bump_with_drift_rewrites_dvc_file(tmp_path: Path) -> None:
    """D-C2: the bump re-imports the path this `.dvc` RECORDS, into the same
    `.dvc` — nothing orphaned, even when the producer's primary moved."""
    dvc_path = _stage_project(tmp_path)
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()

    def factory(repo: str) -> tuple[ProducerView, str]:
        assert repo == REPO_URL
        return _view_with_primary("outputs/new.parquet"), HEAD_SHA

    produced = bump_import(
        client,
        fake,
        project_path=tmp_path,
        name="core_rows",
        producer_view_factory=factory,
        check_findings=[_drift_finding(dvc_path)],
    )

    assert produced.changed is True
    assert produced.new_pin == HEAD_SHA
    # The SAME file is rewritten — not a sibling named after HEAD's primary.
    assert produced.dvc_path == dvc_path
    assert len(fake.calls) == 1
    call = fake.calls[0]
    # The recorded producer path, not HEAD's primary.
    assert call.path == "outputs/core_rows/"
    assert call.rev == HEAD_SHA
    assert call.force is True
    assert call.repo_url == REPO_URL
    assert call.dest == dvc_path.with_suffix("")
    # No orphan: the only `.dvc` under the namespace is the rewritten one.
    assert list(dvc_path.parent.glob("*.dvc")) == [dvc_path]


@pytest.mark.parametrize("path", [None, "outputs/core_rows/"], ids=["no-path", "path"])
def test_bump_leaves_alone_an_import_gitignore_hides(tmp_path: Path, path) -> None:
    """dvc reads no pointer under a folder `.gitignore` excludes, so pull skips that import, and the bump must not
    act on what pull never reads. The ignore sits above the folder the lookup walks, which must still honour it.

    The error says the import is there and what hides it, and prints a git command that names the rule, for a
    tracked file too.

    Mutations: put `rglob` back in `_imports_index` -> the bump runs dvc; drop the hidden-pointer arm -> "not
    imported"; drop `--no-index` from the command -> git says nothing about a tracked file."""
    import shlex

    from tests._harness.git import _git

    dvc_path = _stage_project(tmp_path)
    _git(["init", "-q", "-b", "main"], cwd=tmp_path)
    _git(["add", "-A"], cwd=tmp_path)
    (tmp_path / ".gitignore").write_text("/data/imports/core_rows/\n", encoding="utf-8")
    before = dvc_path.read_bytes()
    fake = _FakeDvcOps()

    with pytest.raises(ImportNotFound) as refused:
        bump_import(
            InMemoryCatalogClient(), fake, project_path=tmp_path, name="core_rows", path=path,
            producer_view_factory=lambda repo: (_view_with_primary("outputs/core_rows/"), HEAD_SHA),
            check_findings=[_drift_finding(dvc_path)],
        )

    assert fake.calls == []
    assert dvc_path.read_bytes() == before
    message, hint = str(refused.value), refused.value.hint or ""
    assert "'core_rows' is imported" in message and "not imported" not in message
    assert ".gitignore hides" in message and dvc_path.relative_to(tmp_path).as_posix() in message
    command = shlex.split(hint.rpartition(": ")[2])
    assert command[:2] == ["git", "check-ignore"]
    assert ".gitignore:1:/data/imports/core_rows/" in _git(command[1:], cwd=tmp_path)


def _pin_at_rev(dvc_path: Path, *, url: str, rev: str, path: str | None = "outputs/core_rows/") -> bytes:
    """Rewrite the staged pointer as `dvc import --rev <rev>` of the repository at ``url`` leaves it."""
    text = dvc_path.read_text(encoding="utf-8").replace(REPO_URL, url)
    text = text.replace("      rev_lock:", f"      rev: {rev}\n      rev_lock:")
    if path is None:
        text = text.replace("path: outputs/core_rows/", "path: ''")
    assert f"rev: {rev}\n" in text and url in text
    dvc_path.write_text(text, encoding="utf-8")
    return dvc_path.read_bytes()


def test_a_bump_whose_branch_lookup_fails_moves_nothing(tmp_path: Path) -> None:
    """The pointer records a `--rev`, and the producer's git can't say whether it names a branch: the bump stops
    with the producer's error. It never falls through to a move.

    Mutation: swallow the `FetchError` in `_refuse_to_leave_a_branch` -> the bump runs dvc."""
    dvc_path = _stage_project(tmp_path)
    before = _pin_at_rev(dvc_path, url=str(tmp_path / "no-such-producer"), rev="fix-ages")
    fake = _FakeDvcOps()

    with pytest.raises(ProducerError):
        bump_import(
            InMemoryCatalogClient(), fake, project_path=tmp_path, name="core_rows",
            producer_view_factory=lambda repo: (_view_with_primary("outputs/core_rows/"), HEAD_SHA),
            check_findings=[_drift_finding(dvc_path)],
        )

    assert fake.calls == []
    assert dvc_path.read_bytes() == before


@pytest.mark.parametrize("kind", ["unreachable", "drift_unknown", "pin_missing", "metadata_invalid"])
def test_a_bump_check_already_blocked_offline_makes_no_branch_lookup(tmp_path: Path, monkeypatch, kind: str) -> None:
    """Offline, check says `unreachable`; `drift_unknown` or `metadata_invalid` when the pin's metadata is cached;
    `pin_missing` for a pointer with no pin. The bump of an import made with `--rev` stops with that finding and
    its hint, not after a second wait on the dead host.

    Mutation: ask for any of these kinds -> `ProducerError` in place of `BumpBlocked`, that cell."""
    dvc_path = _stage_project(tmp_path)
    _pin_at_rev(dvc_path, url=str(tmp_path / "no-such-producer"), rev="fix-ages")
    finding = CheckFinding(severity="warning", section="consumer", message="offline", source=dvc_path, kind=kind)
    fake = _FakeDvcOps()

    with pytest.raises(BumpBlocked) as blocked:
        bump_import(InMemoryCatalogClient(), fake, project_path=tmp_path, name="core_rows", check_findings=[finding])

    assert blocked.value.finding is finding
    assert fake.calls == []


@pytest.mark.parametrize("kind", ["drift", "schema_too_old"])
@pytest.mark.parametrize(
    ("path", "tail"), [("outputs/core_rows/", " --path outputs/core_rows/"), (None, "")], ids=["path", "no-path"],
)
def test_a_bump_refuses_to_leave_a_branch_spelled_in_full(
    local_producer, tmp_path: Path, path, tail: str, kind: str,
) -> None:
    """`rev: refs/heads/fix-ages` names the branch as `fix-ages` does. The refusal prints the two ways on, each
    with the rev as the pointer records it, and `--path` only when the pointer records an output path. A pin whose
    metadata schema is too old would move to HEAD as well, so it is refused too.

    Mutations: drop `schema_too_old` from the kinds that ask -> that cell runs dvc; skip the `refs/heads/` strip in `is_side_branch` -> the bump runs dvc; always print `--path` ->
    the `no-path` cell prints `--path ''`."""
    from mintd.errors import MintdError
    from tests._harness.git import _git

    _git(["push", "origin", "HEAD:refs/heads/fix-ages"], cwd=local_producer.work)
    project = tmp_path / "consumer"
    project.mkdir()
    dvc_path = _stage_project(project)
    before = _pin_at_rev(dvc_path, url=local_producer.url, rev="refs/heads/fix-ages", path=path)
    fake = _FakeDvcOps()

    with pytest.raises(MintdError) as refused:
        bump_import(
            InMemoryCatalogClient(), fake, project_path=project, name="core_rows",
            producer_view_factory=lambda repo: (_view_with_primary("outputs/core_rows/"), HEAD_SHA),
            check_findings=[replace(_drift_finding(dvc_path), kind=kind)],
        )

    assert type(refused.value) is MintdError
    assert "branch 'refs/heads/fix-ages'" in str(refused.value) and "nothing was changed" in str(refused.value)
    assert [line for line in (refused.value.hint or "").splitlines() if line.startswith("mintd ")] == [
        f"mintd import core_rows --rev refs/heads/fix-ages --force{tail}",
        f"mintd import core_rows --force{tail}",
    ]
    assert fake.calls == []
    assert dvc_path.read_bytes() == before


def test_bump_name_not_imported_raises_import_not_found(tmp_path: Path) -> None:
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    (tmp_path / "data" / "imports").mkdir(parents=True)
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()

    with pytest.raises(ImportNotFound):
        bump_import(
            client,
            fake,
            project_path=tmp_path,
            name="core_rows",
            check_findings=[],
        )
    assert fake.calls == []


# ---------------------------------------------------------------------------
# D-A — the positional is the data product name; the output is `--path`
# ---------------------------------------------------------------------------

FULL_NAME = "data_test_project"  # `project.full_name` in the fixture
#: `repository.github_url` in the SAME fixture. The staged imports below are
#: imports *of that product*, so they have to record its URL: an import under
#: a product's namespace that names a different producer is now refused
#: (`_require_owner`) — that is a namespace collision, not a re-import.
FIXTURE_URL = "https://github.com/test-org/data_test_project"


def _register_fixture_product(client: InMemoryCatalogClient) -> None:
    client.register(Metadata.model_validate_json(MINIMAL.read_text(encoding="utf-8")))


def _stage_namespaced(
    tmp_path: Path, *, name: str, producer_path: str, local_path: str | None = None
) -> Path:
    """One import of the fixture product, in the D-A layout
    (`data/imports/<full_name>/…`), recording `producer_path`."""
    from tests._harness.consumer import Import, write_import

    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    return write_import(
        tmp_path,
        Import(
            name=name,
            producer_url=FIXTURE_URL,
            pin=PIN_SHA,
            producer_path=producer_path,
            local_path=local_path or name,
        ),
        under=f"data/imports/{FULL_NAME}",
    )


def test_bump_accepts_the_data_product_name(tmp_path: Path) -> None:
    """issue09 test (iii): `mintd data import test_project --bump` works —
    the same identifier import takes, mapped to the namespace via the
    catalog entry's `full_name`."""
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()
    _register_fixture_product(client)
    dvc_path = _stage_namespaced(
        tmp_path, name="final", producer_path="data/final/"
    )

    result = bump_import(
        client,
        fake,
        project_path=tmp_path,
        name="test_project",
        check_findings=[_up_to_date_finding(dvc_path)],
    )

    assert result.changed is False
    assert fake.calls == []


def test_a_delisted_product_stays_bumpable(tmp_path: Path) -> None:
    """`_resolve_import_source`'s `CatalogNotFound` arm promises, in its own
    docstring, that "an import already on disk must stay bumpable when its
    entry is gone". It fell back to the CATALOG NAME (`test_project`) while
    imports live under `full_name` (`data_test_project`), so the arm was dead
    for every product `mintd init` scaffolds — `ImportNotFound` on a pointer
    sitting right there on disk.

    Mutation: drop the `_namespace_by_scan` fallback -> ImportNotFound.
    """
    fake = _FakeDvcOps()
    dvc_path = _stage_namespaced(
        tmp_path, name="final", producer_path="data/final/"
    )

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary("data/final/"), HEAD_SHA

    result = bump_import(
        InMemoryCatalogClient(),  # empty: the entry is gone
        fake,
        project_path=tmp_path,
        name="test_project",
        producer_view_factory=factory,
        check_findings=[_drift_finding(dvc_path)],
    )

    assert result.changed is True
    assert result.new_pin == HEAD_SHA


def test_a_renamed_full_name_stays_bumpable(tmp_path: Path) -> None:
    """The folder froze `full_name` at import time. A producer that renamed it
    since leaves the derived namespace pointing at nothing — the entry exists,
    so this never reaches the `CatalogNotFound` arm at all."""
    fake = _FakeDvcOps()
    dvc_path = _stage_namespaced(
        tmp_path, name="final", producer_path="data/final/"
    )
    client = InMemoryCatalogClient()
    meta = Metadata.model_validate_json(MINIMAL.read_text(encoding="utf-8"))
    renamed = meta.project.model_copy(update={"full_name": "data_test_project_v2"})
    client.register(meta.model_copy(update={"project": renamed}))

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary("data/final/"), HEAD_SHA

    result = bump_import(
        client, fake, project_path=tmp_path, name="test_project",
        producer_view_factory=factory,
        check_findings=[_drift_finding(dvc_path)],
    )

    assert result.changed is True


def test_an_entry_with_a_blank_github_url_stays_bumpable(tmp_path: Path) -> None:
    """A blank `repository.github_url` is no ownership evidence, as a missing
    one is: it was compared as the owner, so bump refused with "imports
    https://…, not ; refusing to overwrite another product's import".

    Mutation: keep the blank -> UnknownProductPath."""
    fake = _FakeDvcOps()
    dvc_path = _stage_namespaced(
        tmp_path, name="final", producer_path="data/final/"
    )
    client = InMemoryCatalogClient()
    meta = Metadata.model_validate_json(MINIMAL.read_text(encoding="utf-8"))
    blank = meta.repository.model_copy(update={"github_url": ""})
    client.register(meta.model_copy(update={"repository": blank}))

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary("data/final/"), HEAD_SHA

    result = bump_import(
        client, fake, project_path=tmp_path, name="test_project",
        producer_view_factory=factory,
        check_findings=[_drift_finding(dvc_path)],
    )

    assert result.changed is True


def test_two_namespaces_that_could_be_the_name_refuse_to_guess(tmp_path: Path) -> None:
    """Picking the wrong folder re-pins ANOTHER product, and `_require_owner`
    cannot catch it when there is no entry left to compare a URL against.
    `data_` and `prj_` are both names `mintd init` gives `test_project`'s folder.
    Mutation: take the first match -> red."""
    _stage_namespaced(tmp_path, name="final", producer_path="data/final/")
    (tmp_path / "data" / "imports" / "prj_test_project").mkdir(parents=True)

    with pytest.raises(AmbiguousImport):
        bump_import(
            InMemoryCatalogClient(),
            _FakeDvcOps(),
            project_path=tmp_path,
            name="test_project",
        )



def test_a_folder_that_only_ends_in_the_name_is_not_taken_for_it(tmp_path: Path) -> None:
    """`data_my_test_project/` ends in `_test_project`, but it is `my_test_project`'s folder, not a name `mintd init`
    gives `test_project`'s. With the entry gone there is no URL to compare, so taking it re-pinned another
    product's import as this one's. Mutation: match any folder ending in `_<name>` -> bumped, red."""
    from tests._harness.consumer import Import, write_import

    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    theirs = write_import(
        tmp_path,
        Import(name="final", producer_url=FIXTURE_URL, pin=PIN_SHA, producer_path="data/final/", local_path="final"),
        under="data/imports/data_my_test_project",
    )
    before = theirs.read_bytes()
    fake = _FakeDvcOps()

    with pytest.raises(ImportNotFound):
        bump_import(InMemoryCatalogClient(), fake, project_path=tmp_path, name="test_project")
    assert theirs.read_bytes() == before and fake.calls == []

def test_bump_rejects_the_bare_output_leaf(tmp_path: Path) -> None:
    """The leaf (`final`) stops being a key at all — D-A has one identifier."""
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()
    _register_fixture_product(client)
    dvc_path = _stage_namespaced(
        tmp_path, name="final", producer_path="data/final/"
    )

    with pytest.raises(ImportNotFound):
        bump_import(
            client,
            fake,
            project_path=tmp_path,
            name="final",
            check_findings=[_up_to_date_finding(dvc_path)],
        )
    assert fake.calls == []


def test_bump_with_path_selects_that_row(tmp_path: Path) -> None:
    """issue09 test (ii): `--path` picks the row, and the bump rewrites THAT
    row's `.dvc` — the sibling is untouched (D-C2 at the fake)."""
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()
    _register_fixture_product(client)
    final_dvc = _stage_namespaced(tmp_path, name="final", producer_path="data/final/")
    extract_dvc = _stage_namespaced(
        tmp_path, name="extract", producer_path="data/extract/"
    )
    final_before = final_dvc.read_text(encoding="utf-8")

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary("data/final/"), HEAD_SHA

    result = bump_import(
        client,
        fake,
        project_path=tmp_path,
        name="test_project",
        path="data/extract",
        producer_view_factory=factory,
        check_findings=[_drift_finding(extract_dvc)],
    )

    assert result.changed is True
    assert result.dvc_path == extract_dvc
    assert len(fake.calls) == 1
    assert fake.calls[0].path == "data/extract/"
    assert fake.calls[0].dest == extract_dvc.with_suffix("")
    assert final_dvc.read_text(encoding="utf-8") == final_before


def test_bump_by_catalog_name_raises_on_two_candidates(tmp_path: Path) -> None:
    """Several imported outputs and no `--path`: refuse, naming them."""
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()
    _register_fixture_product(client)
    _stage_namespaced(tmp_path, name="final", producer_path="data/final/")
    _stage_namespaced(tmp_path, name="extract", producer_path="data/extract/")

    with pytest.raises(AmbiguousImport) as ei:
        bump_import(
            client,
            fake,
            project_path=tmp_path,
            name="test_project",
            check_findings=[],
        )
    assert "data/final" in str(ei.value)
    assert "data/extract" in str(ei.value)
    assert "--path" in str(ei.value)
    assert fake.calls == []


def test_two_dvc_files_recording_the_same_output_path_raise(tmp_path: Path) -> None:
    """A real duplicate (same producer path recorded twice in one namespace)
    is never resolved silently — that is the last-writer-wins defect D-A
    exists to kill."""
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()
    _register_fixture_product(client)
    _stage_namespaced(tmp_path, name="final", producer_path="data/final/")
    # The pre-mirroring layout wrote the basename; the new layout mirrors the
    # producer path. Both record `data/final/` — the duplicate case.
    _stage_namespaced(
        tmp_path, name="data/final", producer_path="data/final/", local_path="final"
    )

    with pytest.raises(AmbiguousImport) as ei:
        bump_import(
            client,
            fake,
            project_path=tmp_path,
            name="test_project",
            path="data/final",
            check_findings=[],
        )
    assert "same producer path" in str(ei.value)
    assert fake.calls == []


def test_bump_pin_missing_raises_bump_blocked(tmp_path: Path) -> None:
    dvc_path = _stage_project(tmp_path)
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()
    finding = CheckFinding(
        severity="error",
        section="consumer",
        message=f"producer pin missing: {PIN_SHA[:7]} not found in {REPO_URL}",
        source=dvc_path,
        kind="pin_missing",
    )

    with pytest.raises(BumpBlocked) as ei:
        bump_import(
            client,
            fake,
            project_path=tmp_path,
            name="core_rows",
            check_findings=[finding],
        )

    assert ei.value.finding is finding
    assert ei.value.name == "core_rows"
    assert fake.calls == []


def test_bump_unreachable_raises_bump_blocked(tmp_path: Path) -> None:
    dvc_path = _stage_project(tmp_path)
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()
    finding = CheckFinding(
        severity="warning",
        section="consumer",
        message="producer unreachable: git archive timed out",
        source=dvc_path,
        kind="unreachable",
    )

    with pytest.raises(BumpBlocked) as ei:
        bump_import(
            client,
            fake,
            project_path=tmp_path,
            name="core_rows",
            check_findings=[finding],
        )

    assert ei.value.finding is finding
    assert fake.calls == []


def test_bump_blocks_when_the_producer_head_is_unreachable(tmp_path: Path) -> None:
    """End-to-end through `check_project`, not an injected finding: offline,
    the pin resolves from cache and HEAD does not, and `--bump` used to be a
    silent no-op because that rendered as `up_to_date`."""
    _stage_project(tmp_path)
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()

    def factory(repo: str, pin: str):
        if pin == "":
            return ProducerError.unreachable(repo, "HEAD", "Could not resolve host")
        return _view_with_primary("core_rows")

    findings = check_project(tmp_path, upgrades=True, producer_view_factory=factory)

    with pytest.raises(BumpBlocked) as ei:
        bump_import(
            client,
            fake,
            project_path=tmp_path,
            name="core_rows",
            check_findings=findings,
        )

    assert ei.value.finding.kind == "drift_unknown"
    assert fake.calls == []


def _check_then_bump(
    tmp_path: Path,
    cache: Path,
    fake: _FakeDvcOps,
    head_store: dict[str, tuple[bytes, str]],
    *,
    recorded_path: str | None = None,
) -> tuple[StaticFetcher, list[CheckFinding], Any]:
    """A project pinned at a schema-1.0 producer commit: run the real check,
    then hand its findings to `bump_import`. Both resolve through the real
    `ProducerView` against a `StaticFetcher`, the only double."""
    dvc_path = _stage_project(tmp_path)
    if recorded_path is not None:
        text = dvc_path.read_text(encoding="utf-8")
        dvc_path.write_text(text.replace("path: outputs/core_rows/", f"path: {recorded_path}"), encoding="utf-8")
    fetcher = StaticFetcher(
        {(REPO_URL, PIN_SHA): _producer_bytes(schema_version="1.0")}, head_store=head_store
    )
    findings = check_project(
        tmp_path,
        upgrades=True,
        producer_view_factory=partial(ProducerView.try_at, fetcher=fetcher, cache_dir=cache),
        fetcher=fetcher,
    )
    bump = partial(
        bump_import,
        InMemoryCatalogClient(),
        fake,
        project_path=tmp_path,
        name="core_rows",
        producer_view_factory=partial(ProducerView.at_head, fetcher=fetcher, cache_dir=cache),
        check_findings=findings,
    )
    return fetcher, findings, bump


def test_bump_moves_a_pin_whose_schema_is_too_old_to_a_head_that_reads(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """`check` judges the schema at the pin and stops there; `--bump` reads
    HEAD through the same `at_head` the drift path uses and re-pins to it.

    Mutations: restore the old "anything but drift is blocked" gate, or call
    `ProducerView.at_head` directly instead of the injected factory -> red.
    Put the doubled `schema_version=` label back in `ProducerView.at` -> red.
    """
    fake = _FakeDvcOps()
    fetcher, findings, bump = _check_then_bump(
        tmp_path,
        tmp_path_factory.mktemp("producer-cache"),
        fake,
        {REPO_URL: (_producer_bytes(), HEAD_SHA)},
    )
    [finding] = [f for f in findings if f.section == "consumer"]
    assert finding.kind == "schema_too_old"
    assert finding.message == f"producer at pin {PIN_SHA[:7]} uses schema_version 1.0 (expected 2.0)"

    result = bump()

    assert result.changed is True
    assert result.old_pin == PIN_SHA
    assert result.new_pin == HEAD_SHA
    assert [(c.rev, c.path) for c in fake.calls] == [(HEAD_SHA, "outputs/core_rows/")]
    # Read once, by bump, through the injected `at_head`; check never reads it.
    assert fetcher.head_calls == [REPO_URL]


def _check_then_bump_either(
    tmp_path: Path, cache: Path, head_store: dict[str, tuple[bytes, str]], command: str,
) -> tuple[StaticFetcher, list[CheckFinding], Any, Any]:
    """`_check_then_bump` for either command at the same schema-1.0 pin: the
    project's import (`import --bump`) or its enclave manifest's row for the
    producer (`enclave bump`). Returns the fetcher, check's findings, the bump,
    and the pin the target records after it."""
    if command == "import --bump":
        fake = _FakeDvcOps()
        fetcher, findings, bump = _check_then_bump(tmp_path, cache, fake, head_store)
        return fetcher, findings, bump, lambda: fake.calls[-1].rev if fake.calls else PIN_SHA
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    manifest = stage_enclave_manifest(tmp_path)
    client = client_with_demo_map()
    fetcher = StaticFetcher({(REPO_URL, PIN_SHA): _producer_bytes(schema_version="1.0")}, head_store=head_store)
    findings = check_project(
        tmp_path, upgrades=True, client=client, fetcher=fetcher,
        producer_view_factory=partial(ProducerView.try_at, fetcher=fetcher, cache_dir=cache),
    )
    bump = partial(
        enclave_bump, client, manifest_path=manifest, name="demo-map", check_findings=findings,
        producer_view_factory=partial(ProducerView.at_head, fetcher=fetcher, cache_dir=cache),
    )
    return fetcher, findings, bump, lambda: EnclaveManifest.load(manifest).approved_products[0].pin


@pytest.mark.parametrize("command", ["import --bump", "enclave bump"])
def test_both_bumps_move_a_schema_1_0_pin_to_a_schema_2_0_head(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, command: str
) -> None:
    """The producer's metadata is schema 1.0 at the pin and 2.0 at HEAD. `check`
    stops at the old pin and never reads HEAD; both commands take the one shared
    bump step, which reads HEAD once and moves the pin to it.

    Mutations: give `enclave bump` back its own gate, anything but drift and
    up_to_date blocked -> enclave, red; drop `schema_too_old` from the shared
    step's kinds that move -> both red.
    """
    fetcher, findings, bump, pinned = _check_then_bump_either(
        tmp_path, tmp_path_factory.mktemp("producer-cache"), {REPO_URL: (_producer_bytes(), HEAD_SHA)}, command
    )
    assert [f.kind for f in findings if f.section == "consumer"] == ["schema_too_old"]

    bump()

    assert pinned() == HEAD_SHA
    assert fetcher.head_calls == [REPO_URL]


@pytest.mark.parametrize("command", ["import --bump", "enclave bump"])
@pytest.mark.parametrize(
    ("head", "kind", "hint"),
    [
        ("too-old", "schema_too_old", "ask the producer to update their metadata schema to 2.0"),
        ("unreachable", "drift_unknown", f"your pin {PIN_SHA[:7]} is intact; once the producer's HEAD is readable, re-run: {{retry}}\n"),
        ("invalid", "drift_unknown", f"your pin {PIN_SHA[:7]} is intact; once the producer's HEAD is readable, re-run: {{retry}}\n"),
    ],
    ids=["head-too-old", "head-unreadable", "head-invalid"],
)
def test_bump_refuses_to_leave_a_pin_whose_schema_is_too_old_when_head_does_not_read(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    capsys: pytest.CaptureFixture[str],
    head: str,
    kind: str,
    hint: str,
    command: str,
) -> None:
    """A HEAD that is too old as well keeps the producer-side hint. A HEAD that
    cannot be read (offline, unreachable) or reads as schema 2.0 but fails
    validation is not evidence the producer is behind, so the hint says the
    pin is intact instead, and names `--bump` to retry, since check stops at
    the old pin and never reads HEAD.

    Mutations: always block with the pin's finding, or always with
    `drift_unknown` -> one side red; drop the try/except so the HEAD read's
    `ProducerError` escapes -> every case red; delete the CLI's
    `schema_too_old` hint arm -> `head-too-old` red; block with a finding
    built from HEAD's error instead of the pin's own -> `head-too-old` red;
    keep check's own retry hint -> the unreadable cases red. Both commands take
    the one shared bump step, each retry hint naming its own command.
    """
    head_bytes = {
        "too-old": _producer_bytes(schema_version="1.0"),
        "unreachable": None,
        "invalid": b'{"schema_version": "2.0"}',  # passes the schema peek, fails validation
    }[head]
    head_store = {REPO_URL: (head_bytes, HEAD_SHA)} if head_bytes is not None else {}
    _, findings, bump, pinned = _check_then_bump_either(
        tmp_path, tmp_path_factory.mktemp("producer-cache"), head_store, command
    )

    with pytest.raises(BumpBlocked) as ei:
        bump()

    assert ei.value.finding.kind == kind
    if kind == "schema_too_old":  # the pin's own finding, naming the pin, not HEAD
        assert ei.value.finding is next(f for f in findings if f.section == "consumer")
    assert pinned() == PIN_SHA
    assert _render_bump_blocked(ei.value) == 2
    retry = {"import --bump": "mintd data import core_rows --bump", "enclave bump": "mintd enclave bump demo-map"}
    assert hint.format(retry=retry[command]) in capsys.readouterr().err


def test_bump_retry_hint_names_the_path_it_was_given_shell_quoted(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    """The unreadable-HEAD hint ends with the command to re-run. It carries the
    `--path` the bump was selected by, built as argv and shell-quoted, so a
    path with a space copies back as one argument.

    Mutations: drop the `--path` arm, or concatenate instead of `shlex.join`
    -> red.
    """
    fake = _FakeDvcOps()
    _, _, bump = _check_then_bump(
        tmp_path, tmp_path_factory.mktemp("producer-cache"), fake, {}, recorded_path="outputs/core rows/"
    )

    with pytest.raises(BumpBlocked) as ei:
        bump(path="outputs/core rows/")

    assert ei.value.finding.kind == "drift_unknown"
    assert fake.calls == []
    assert _render_bump_blocked(ei.value) == 2
    assert "re-run: mintd data import core_rows --bump --path 'outputs/core rows/'\n" in capsys.readouterr().err


def test_bump_metadata_invalid_raises_bump_blocked(tmp_path: Path) -> None:
    dvc_path = _stage_project(tmp_path)
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()
    finding = CheckFinding(
        severity="error",
        section="consumer",
        message=f"producer metadata invalid at pin {PIN_SHA[:7]}: validation error",
        source=dvc_path,
        kind="metadata_invalid",
    )

    with pytest.raises(BumpBlocked) as ei:
        bump_import(
            client,
            fake,
            project_path=tmp_path,
            name="core_rows",
            check_findings=[finding],
        )

    assert ei.value.finding is finding


def test_bump_head_primary_removed_raises_primary_removed_at_head(
    tmp_path: Path,
) -> None:
    """The primary fallback (and its raise) covers only shapes that record
    no producer path of their own — D-C2 sends recorded paths straight to
    the import target, HEAD's primary unconsulted."""
    dvc_path = _stage_project(tmp_path)
    dvc_path.write_text(
        dvc_path.read_text(encoding="utf-8").replace(
            "  - path: outputs/core_rows/", '  - path: ""'
        ),
        encoding="utf-8",
    )
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary(None), HEAD_SHA

    with pytest.raises(PrimaryRemovedAtHead) as ei:
        bump_import(
            client,
            fake,
            project_path=tmp_path,
            name="core_rows",
            producer_view_factory=factory,
            check_findings=[_drift_finding(dvc_path)],
        )

    assert ei.value.name == "core_rows"
    assert ei.value.repo == REPO_URL
    assert fake.calls == []


# ---------------------------------------------------------------------------
# Injection seams
# ---------------------------------------------------------------------------


def test_bump_consumes_provided_check_findings_without_recomputing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dvc_path = _stage_project(tmp_path)
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()

    def must_not_call(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("check_project must not be called when check_findings is provided")

    monkeypatch.setattr("mintd.data.check_project", must_not_call)

    result = bump_import(
        client,
        fake,
        project_path=tmp_path,
        name="core_rows",
        check_findings=[_up_to_date_finding(dvc_path)],
    )

    assert result.changed is False


def test_bump_default_uses_check_project_when_no_findings_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dvc_path = _stage_project(tmp_path)
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()
    calls: list[tuple[Path, dict[str, Any]]] = []

    def recorder(path: Path, **kwargs: Any) -> list[CheckFinding]:
        calls.append((path, kwargs))
        return [_up_to_date_finding(dvc_path)]

    monkeypatch.setattr("mintd.data.check_project", recorder)

    result = bump_import(
        client,
        fake,
        project_path=tmp_path,
        name="core_rows",
    )

    assert result.changed is False
    assert len(calls) == 1
    assert calls[0][0] == tmp_path
    assert calls[0][1] == {"upgrades": True}


def test_bump_default_uses_producer_view_at_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dvc_path = _stage_project(tmp_path)
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()
    captured: list[str] = []

    def stub(repo: str) -> tuple[Any, str]:
        captured.append(repo)
        return (
            SimpleNamespace(primary_or_raise=lambda: "outputs/new.parquet"),
            HEAD_SHA,
        )

    monkeypatch.setattr("mintd.data.ProducerView.at_head", stub)

    bump_import(
        client,
        fake,
        project_path=tmp_path,
        name="core_rows",
        check_findings=[_drift_finding(dvc_path)],
    )

    assert captured == [REPO_URL]
    assert fake.calls[0].rev == HEAD_SHA
    # D-C2: the import target is the RECORDED path, not HEAD's primary.
    assert fake.calls[0].path == "outputs/core_rows/"


# ---------------------------------------------------------------------------
# ProducerView.at_head primitive
# ---------------------------------------------------------------------------


def _producer_bytes(
    *, primary: str | None = "outputs/main.parquet", schema_version: str = "2.0"
) -> bytes:
    data = json.loads(MINIMAL.read_text(encoding="utf-8"))
    data["data_products"]["primary"] = primary
    data["schema_version"] = schema_version
    return json.dumps(data).encode()


def test_at_head_returns_resolved_sha_not_symbolic_ref(tmp_path: Path) -> None:
    resolved = "deadbeef" * 5  # 40-char hex
    fetcher = StaticFetcher(
        {},
        head_store={REPO_URL: (_producer_bytes(primary="outputs/x.parquet"), resolved)},
    )

    view, sha = ProducerView.at_head(
        REPO_URL, fetcher=fetcher, cache_dir=tmp_path / "cache"
    )

    assert sha == resolved
    assert view.pin == resolved
    assert view.pin != "HEAD"
    # Cache file lives under the resolved SHA, never under "HEAD".
    cache_root = tmp_path / "cache"
    cache_files = list(cache_root.rglob("*.json"))
    assert len(cache_files) == 1
    assert cache_files[0].name == f"{resolved}.json"
    assert "HEAD" not in str(cache_files[0])
    assert fetcher.head_calls == [REPO_URL]


# ---------------------------------------------------------------------------
# Slice 9 — defensive `kind is None` arm
# ---------------------------------------------------------------------------


def test_bump_missing_kind_raises_bump_blocked(tmp_path: Path) -> None:
    """A consumer-section finding without `kind` is a regression contract
    violation post-slice-9; `bump_import` must raise `BumpBlocked` rather
    than silently dispatching as no-op."""
    dvc_path = _stage_project(tmp_path)
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()
    finding = CheckFinding(
        severity="warning",
        section="consumer",
        message="upgrade available: producer now publishes 'X' (you have 'Y')",
        source=dvc_path,
        # kind deliberately omitted (default None)
    )

    with pytest.raises(BumpBlocked) as ei:
        bump_import(
            client,
            fake,
            project_path=tmp_path,
            name="core_rows",
            check_findings=[finding],
        )

    assert ei.value.finding is finding
    assert fake.calls == []


def test_bump_clears_the_existing_directory_before_reimport(
    tmp_path: Path,
) -> None:
    """issue09 fix 3, bump side: a re-bump of a directory product hits dvc's
    container-nesting refusal unless the old payload is cleared. The fake
    raises on an existing dir dest, so dropping the rmtree reddens here
    (M14c)."""
    dvc_path = _stage_project(tmp_path)
    payload = dvc_path.with_suffix("")
    payload.mkdir()
    (payload / "v1.csv").write_text("old bytes")
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary("outputs/core_rows/"), HEAD_SHA

    produced = bump_import(
        client,
        fake,
        project_path=tmp_path,
        name="core_rows",
        producer_view_factory=factory,
        check_findings=[_drift_finding(dvc_path)],
    )

    assert produced.changed is True
    assert len(fake.calls) == 1
    # The old bytes are gone; the fake's stand-in payload may replace them.
    assert not (payload / "v1.csv").exists()


def test_bump_rewrites_a_renamed_dvc_file_in_place(tmp_path: Path) -> None:
    """M14b's falsifier: dest derives from the FILE being bumped, never
    recomputed from the target path. A `.dvc` whose stem no longer matches
    the recorded path's basename (hand-renamed) must still be rewritten in
    place — recomputing would silently write a sibling and orphan it."""
    fake = _FakeDvcOps()
    client = InMemoryCatalogClient()
    _register_fixture_product(client)
    dvc_path = _stage_namespaced(
        tmp_path, name="final-v1", producer_path="data/final/", local_path="final-v1"
    )

    def factory(repo: str) -> tuple[ProducerView, str]:
        return _view_with_primary("data/final/"), HEAD_SHA

    produced = bump_import(
        client,
        fake,
        project_path=tmp_path,
        name="test_project",
        producer_view_factory=factory,
        check_findings=[_drift_finding(dvc_path)],
    )

    assert produced.dvc_path == dvc_path
    assert fake.calls[0].dest == dvc_path.with_suffix("")
    assert list(dvc_path.parent.glob("*.dvc")) == [dvc_path]


@pytest.mark.parametrize(
    "namespace",
    [".", "..", "", "/tmp/abs", "a/b", "data_a/"],
    ids=["dot", "dotdot", "empty", "absolute", "nested", "trailing-slash"],
)
def test_bump_refuses_a_namespace_that_is_not_one_folder(
    tmp_path: Path, namespace: str
) -> None:
    """`--bump` resolves the same namespace as the writer and has NO
    containment check, so the one-component rule is the only thing standing
    between a bad namespace and an `_imports_index` rglob over the whole
    `data/` tree.

    Empty catalog on purpose: that is the `except CatalogNotFound` arm,
    where the namespace is the user-typed product NAME rather than the
    producer's `full_name`.

    Mutation: apply the rule in `import_product` only, leaving
    `_resolve_import_source`'s fallback on the raw `name` -> every case
    reddens.
    """
    staged = _stage_project(tmp_path)
    fake = _FakeDvcOps()

    with pytest.raises(UnknownProductPath, match="single folder name"):
        bump_import(
            InMemoryCatalogClient(),
            fake,
            project_path=tmp_path,
            name=namespace,
            check_findings=[_drift_finding(staged)],
        )

    assert fake.calls == [], "refused before any dvc invocation"


def test_bump_never_touches_another_products_import(tmp_path: Path) -> None:
    """The bump arm's ownership guard, driven through a catalog HIT.

    Both bump tests above take the `except CatalogNotFound` arm, where the
    namespace is the user-typed name — self-harm, not the threat model. The
    threat model is `project.full_name`, which is PRODUCER-supplied: an entry
    naming another product's namespace resolves the index to that product's
    `.dvc`, and bump then `shutil.rmtree`s its payload and silently re-pins
    it to ITS head, reporting "✓ bumped <the product you asked for>".

    Asserts on the victim, not on an exception type.

    Mutation: drop the `_require_owner` call from `_resolve_import_source`
    -> this reddens (and the whole existing suite stays green, which is why
    it is here).
    """
    client = InMemoryCatalogClient()
    _register_fixture_product(client)
    impostor = json.loads(MINIMAL.read_text(encoding="utf-8"))
    impostor["project"]["name"] = "impostor"
    impostor["project"]["full_name"] = FULL_NAME  # another product's namespace
    impostor["repository"]["github_url"] = "https://github.com/example-org/impostor"
    client.register(Metadata.model_validate(impostor))

    victim = _stage_namespaced(tmp_path, name="final", producer_path="data/final/")
    payload = victim.with_suffix("")
    payload.mkdir(parents=True, exist_ok=True)
    (payload / "irreplaceable.csv").write_text("years of work")
    fake = _FakeDvcOps()

    def factory(repo: str) -> tuple[ProducerView, str]:
        # Stubbed so the bump reaches its `shutil.rmtree` + re-import. With
        # the real `ProducerView.at_head` the fixture URL is unreachable and
        # the harm never gets a chance to happen, which would leave the
        # guard untested.
        return _view_with_primary("data/final/"), HEAD_SHA

    with contextlib.suppress(Exception):
        bump_import(
            client,
            fake,
            project_path=tmp_path,
            name="impostor",
            producer_view_factory=factory,
            check_findings=[_drift_finding(victim)],
        )

    assert (payload / "irreplaceable.csv").is_file(), "the victim's payload was deleted"
    assert FIXTURE_URL in victim.read_text(encoding="utf-8")
    assert fake.calls == [], "re-imported another product's pointer"


def test_bump_names_an_unreadable_dvc_lock_instead_of_a_missing_import(tmp_path: Path) -> None:
    """A merge-conflicted dvc.lock stops the consumer walk, so `check` has no
    finding for an import that is right there on disk. The bump must say
    which file stopped it -- not "no consumer finding", which sends the
    researcher looking for an import that exists.

    Mutation: drop `consumer_walk_failure(findings) or` in `bump_import` ->
    the message is "no consumer finding ..." and this reddens.
    """
    client = InMemoryCatalogClient()
    _register_fixture_product(client)
    _stage_namespaced(tmp_path, name="final", producer_path="data/final/")
    (tmp_path / ".dvc").mkdir()
    (tmp_path / "dvc.lock").write_text(
        "<<<<<<< HEAD\nschema: '2.0'\n=======\nstages: {}\n>>>>>>> theirs\n", encoding="utf-8"
    )

    with pytest.raises(ImportNotFound) as excinfo:
        bump_import(
            client,
            _FakeDvcOps(),
            project_path=tmp_path,
            name="test_project",
            check_findings=check_project(tmp_path, upgrades=False),
        )

    assert "dvc.lock" in str(excinfo.value)
    assert "no consumer finding" not in str(excinfo.value)
