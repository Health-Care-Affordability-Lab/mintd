"""Fake `DvcOps` for tests.

Records every `import_` call and writes a parseable stub `.dvc` file to disk
so downstream `scan_imports()` can pick it up. The stub mirrors the real
`dvc import` shape closely enough that `DataDependency.from_dvc_file` parses
it cleanly (see tests/test_dvc_ops.py for the round-trip).

**The rule is one-directional: this fake may be LAXER than real dvc, never
STRICTER.** Accepting what dvc refuses costs a test that passes where
production would fail -- bad, but it surfaces the first time the code runs
for real. Refusing what dvc ACCEPTS makes a legal call untestable and sends
whoever hits it off to "fix" working production code against a double that
was wrong. That is how `GraphAwareDvcOps` died; see `_reject_unknown_targets`
for the measured accept-side boundary. When a case is unmeasured, accept it.

`add()` models real dvc's pointer shape for both target kinds: a plain md5
for a file, and for a directory an `.dir`-suffixed md5 plus a recursive
`nfiles` count — the suffix is the only dir marker in a `.dvc` file, and
production dispatches on exactly it. Hash values themselves are fake.

`import_()` models real dvc's destination rules, measured on both contract
arms: the stage working dir (`dest.parent`) must already exist; a
dvc-TRACKED directory dest — its pointer beside it — is refused with
`DvcImportDestinationExists`, and `force` does not help; an UNTRACKED
directory dest is a *container* — the source basename is nested inside it
and the call succeeds, while the returned pointer path is still computed
from the original `dest` and so names a file that was never written. It lands
a stand-in payload at the out -- a file for a path with a suffix, else a
directory -- unless the producer path is in `import_lands_nothing`.

Strict target resolution reads EVERY `dvc.yaml` in the workspace -- root or
subdirectory -- plus each one's sibling `dvc.lock`, and every `*.dvc`
pointer, mirroring real dvc: outs and `<path>:<stage>` addresses resolve
wherever the pipeline file lives, while BARE stage and instance names
resolve against the root `dvc.yaml` only (measured; see
`_declared_targets`).

Licensed by tests/test_dvc_ops_contract.py -- one body, two arms.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, NamedTuple

from mintd._dvc_ops import (
    DvcImportDestinationExists,
    DvcOpError,
    DvcPullError,
    DvcPushResult,
)


class DvcInitCall(NamedTuple):
    cwd: Path


class DvcImportCall(NamedTuple):
    cwd: Path
    repo_url: str
    path: str
    dest: Path
    rev: str | None
    force: bool
    extra_args: list[str] | None = None


class DvcPushCall(NamedTuple):
    cwd: Path
    remote: str | None
    jobs: int | None
    targets: list[str] | None = None
    env: dict[str, str] | None = None


class DvcPullCall(NamedTuple):
    cwd: Path
    targets: list[str] | None
    remote: str | None
    jobs: int | None
    extra_args: list[str] | None = None


class DvcFetchCall(NamedTuple):
    cwd: Path
    targets: list[str]
    remote: str | None
    jobs: int | None


class DvcAddCall(NamedTuple):
    cwd: Path
    path: Path


class DvcStatusCall(NamedTuple):
    cwd: Path
    targets: list[str] | None


class DvcRemoveCall(NamedTuple):
    cwd: Path
    name: str


class DvcCheckoutCall(NamedTuple):
    cwd: Path
    targets: list[str] | None


class _FakeDvcOps:
    """Implements `mintd._dvc_ops.DvcOps` structurally."""

    def __init__(self) -> None:
        self.init_calls: list[DvcInitCall] = []
        self.calls: list[DvcImportCall] = []
        self.import_raises: BaseException | None = None
        self.push_calls: list[DvcPushCall] = []
        self.push_raises: Exception | None = None
        self.push_result: DvcPushResult = DvcPushResult(pushed=1, up_to_date=False)
        # Called as on_push(cwd, targets) before push returns: a test's stand-in
        # for what dvc does to the remote and the pointer files.
        self.on_push: Any = None
        self.pull_calls: list[DvcPullCall] = []
        self.pull_raises: Exception | None = None
        # Per-target pull failure: raised (before recording) when a pull's
        # ``targets`` argv contains a matching key. Models dvc's field
        # behavior where a specific import cannot be materialized while other
        # targets pull fine. ``pull_raises`` (global) semantics are untouched.
        self.pull_raises_for: dict[str, Exception] = {}
        # A successful real `dvc pull` writes the target's workspace path(s);
        # False models the zero-exit pull that materializes nothing.
        self.pull_materializes: bool = True
        # Called as on_pull(cwd, targets) before the pull checks anything out:
        # a test's stand-in for what dvc's pull brings into the cache.
        self.on_pull: Any = None
        self.fetch_calls: list[DvcFetchCall] = []
        self.fetch_raises: Exception | None = None
        # Called as on_fetch(cwd, targets) before fetch returns: a test's
        # stand-in for what dvc brings into the cache. The workspace is never
        # touched, as real dvc's fetch never touches it (the contract test).
        self.on_fetch: Any = None
        # A successful real `dvc import` lands the payload at the out. Producer
        # paths listed here model the zero-exit import that lands nothing (an
        # unpinned `.dir` out on a version-aware remote).
        self.import_lands_nothing: set[str] = set()
        self.add_calls: list[DvcAddCall] = []
        self.add_raises: Exception | None = None
        self.status_calls: list[DvcStatusCall] = []
        self.status_raises: Exception | None = None
        self.status_result: dict[str, str] = {}
        #: `stage_names`: per folder when set, else the dvc.yaml's stage keys
        #: as written (no foreach/matrix expansion: real dvc's names are
        #: tested with real dvc); with no dvc.yaml it raises, as dvc does.
        #: `recursive` lists every pipeline's, a nested one's spelled
        #: `sub/dvc.yaml:<name>`, and the `.dvc` files, as `-R .` does.
        self.stage_names_by_cwd: dict[Path, list[str]] = {}
        self.stage_names_raises: Exception | None = None
        self.remove_calls: list[DvcRemoveCall] = []
        self.remove_raises: Exception | None = None
        self.checkout_calls: list[DvcCheckoutCall] = []
        self.checkout_raises: Exception | None = None
        #: targets dvc rejects: any argv naming one is refused whole, as dvc does
        self.checkout_refuses: set[str] = set()
        # Post-checkout verification (data_pull) stats workspace paths, so a
        # fake checkout must be able to MATERIALIZE its targets. Set
        # ``workspace`` to any non-None value to enable it.
        #
        # It is a SWITCH, not a location. WHERE a checkout materializes is the
        # ``cwd`` of the call, exactly as it is for real dvc -- there is one
        # "which repo" concept now, and it is the protocol's. Before unit A
        # there were two, and they could silently disagree. Setting this to the
        # project root is still the conventional spelling, and every existing
        # site does, but only its not-None-ness is read.
        #
        # Knobs model the dvc 3.67.1 index_from_targets bug:
        # - checkout_materializes=False: checkout exits 0 having written
        #   nothing (the silent multi-target no-op);
        # - checkout_single_target_only=True: only single-target invocations
        #   materialize (the cluster shape — bulk no-ops, retries work).
        self.workspace: Path | None = None
        self.checkout_materializes: bool = True
        self.checkout_single_target_only: bool = False
        # Targets checkout NEVER materializes (even single-target retries)
        # — models a target whose cache blobs are unusable/corrupt.
        self.checkout_never_materializes: set[str] = set()
        # Opt-in target validation. OFF by default: 142 assert-lines across
        # seven modules read this fake's `*_calls`, and they assert "the
        # handler called the seam with X", not "X was legal". Flipping the
        # default would redden them for a reason unrelated to what they
        # test. ON, `pull()` rejects what real dvc rejects -- see
        # `_reject_unknown_targets` for the measured boundary and
        # `test_strict_fake_agrees_with_real_dvc_on_one_graph` for its
        # licence.
        self.strict_targets: bool = False

    def init(self, *, cwd: Path) -> None:
        self.init_calls.append(DvcInitCall(cwd=cwd))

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
        if self.import_raises:
            raise self.import_raises
        self.calls.append(
            DvcImportCall(
                cwd=cwd, repo_url=repo_url, path=path, dest=dest, rev=rev,
                force=force, extra_args=extra_args,
            )
        )
        # Mirror real `dvc import`: the destination's parent (the stage working
        # dir) must already exist. The caller is responsible for creating it;
        # do NOT mkdir here, or we mask the "stage working dir does not exist"
        # failure that bit enclave_pull (slice 47).
        if not dest.parent.exists():
            raise DvcOpError(
                f"dvc import failed (exit 1): stage working dir "
                f"'{dest.parent}' does not exist"
            )
        # Mirror real `dvc import -o <existing-dir>` (both cases measured,
        # licensed by tests/test_dvc_ops_contract.py):
        # - dest is a dvc-TRACKED directory (its pointer sits beside it):
        #   dvc nests the source basename inside, hits the overlap with the
        #   tracked dir, and refuses — SubprocessDvcOps maps that stderr to
        #   DvcImportDestinationExists. `--force` does not help; without this
        #   arm the force-clears-the-destination bug class is structurally
        #   untestable.
        # - dest is an UNTRACKED directory: a *container*, not a conflict.
        #   dvc nests the source basename inside it and exits 0. This fake
        #   used to raise on ANY existing dir dest — stricter than dvc, the
        #   failure class that killed GraphAwareDvcOps.
        if dest.is_dir():
            if (dest.parent / (dest.name + ".dvc")).exists():
                raise DvcImportDestinationExists(
                    f"destination '{dest}' already exists; remove the "
                    f"directory or pass force=True"
                )
            out = dest / Path(path.rstrip("/")).name
        else:
            out = dest
        dvc_file = out.parent / (out.name + ".dvc")
        # Stub shape: enough for DataDependency.from_dvc_file to parse.
        rev_lock = rev if (rev and len(rev) == 40) else "fake0pin" + "0" * 32
        dvc_file.write_text(
            "outs:\n"
            f"  - md5: {'f' * 32}\n"
            "    size: 0\n"
            f"    path: {out.name}\n"
            "deps:\n"
            f"  - path: {path}\n"
            "    repo:\n"
            f"      url: {repo_url}\n"
            f"      rev: {rev or 'main'}\n"
            f"      rev_lock: {rev_lock}\n"
        )
        if path.rstrip("/") not in self.import_lands_nothing and not out.exists():
            if Path(path.rstrip("/")).suffix:  # a file out lands as a file, as with dvc
                out.write_text("fake payload\n")
            else:
                out.mkdir()
                (out / "payload").write_text("fake payload\n")
        # Like SubprocessDvcOps, the return is computed from the ORIGINAL
        # dest — after nesting it names a `<dest>.dvc` that was never
        # written, on the real arm and this one alike (contract-pinned).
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
        if self.push_raises:
            raise self.push_raises
        self.push_calls.append(
            DvcPushCall(cwd=cwd, remote=remote, jobs=jobs, targets=targets, env=env)
        )
        if self.on_push is not None:
            self.on_push(cwd, targets)
        return self.push_result

    def pull(
        self,
        *,
        cwd: Path,
        targets: list[str] | None = None,
        remote: str | None = None,
        jobs: int | None = None,
        extra_args: list[str] | None = None,
    ) -> None:
        if self.pull_raises:
            raise self.pull_raises
        for t in targets or []:
            if t in self.pull_raises_for:
                raise self.pull_raises_for[t]
        if self.strict_targets:
            self._reject_unknown_targets(targets, root=cwd)
        self.pull_calls.append(
            DvcPullCall(
                cwd=cwd, targets=targets, remote=remote, jobs=jobs,
                extra_args=extra_args,
            )
        )
        if self.on_pull is not None:
            self.on_pull(cwd, targets)
        if self.pull_materializes:
            for t in targets or []:
                self._materialize_target(t, root=cwd, as_pull=True)

    def fetch(self, *, cwd: Path, targets: list[str], remote: str | None = None, jobs: int | None = None) -> None:
        self.fetch_calls.append(DvcFetchCall(cwd=cwd, targets=targets, remote=remote, jobs=jobs))
        if self.fetch_raises:
            raise self.fetch_raises
        if self.on_fetch is not None:
            self.on_fetch(cwd, targets)

    def add(self, path: Path, *, cwd: Path) -> Path:
        if self.add_raises:
            raise self.add_raises
        self.add_calls.append(DvcAddCall(cwd=cwd, path=path))
        dvc_file = path.parent / (path.name + ".dvc")
        dvc_file.parent.mkdir(parents=True, exist_ok=True)
        # A REAL `.dvc` body. This used to be `""`, which is valid YAML
        # (it parses to None) and so never failed loudly -- it just made
        # every downstream reader see an out-less pointer. Real `dvc add`
        # always writes an `outs` block, and
        # `test_dvc_ops_contract.py::test_add_writes_a_parseable_dvc_file`
        # is what caught the gap: it passed on the real arm and failed on
        # the fake with `no outs block: {}`.
        # Dispatch on target kind, like real dvc: a DIRECTORY gets an
        # `.dir`-suffixed md5 — the only dir marker a `.dvc` file has;
        # production branches on exactly it (`is_dir=md5.endswith(".dir")`
        # in `_dvc_state`) — plus `nfiles`, a RECURSIVE file count. A
        # plain md5 here made every downstream reader see a FILE where the
        # caller added a directory: not laxer, wrong-shaped. Licensed by
        # `test_add_on_a_directory_writes_a_dir_pointer` (both arms).
        if path.is_dir():
            nfiles = sum(1 for p in path.rglob("*") if p.is_file())
            out_head = (
                f"  - md5: {'a' * 32}.dir\n"
                "    size: 0\n"
                f"    nfiles: {nfiles}\n"
            )
        else:
            out_head = (
                f"  - md5: {'a' * 32}\n"
                "    size: 0\n"
            )
        dvc_file.write_text("outs:\n" + out_head + f"    path: {path.name}\n")
        return dvc_file

    def status(self, targets: list[str] | None = None, *, cwd: Path) -> dict[str, str]:
        if self.status_raises:
            raise self.status_raises
        self.status_calls.append(DvcStatusCall(cwd=cwd, targets=targets))
        return self.status_result.copy()

    def stage_names(self, *, cwd: Path, recursive: bool = False) -> list[str]:
        if self.stage_names_raises:
            raise self.stage_names_raises
        if recursive:
            from mintd._dvc_state import discover_all_outs, pipeline_files

            found = [str(Path(p)) for p in discover_all_outs(cwd)]  # dvc lists the `.dvc` files too
            for rel in pipeline_files(cwd):
                if rel != "dvc.yaml" and any((d / ".dvc").is_dir() for d in (cwd / rel).parents if d != cwd
                                             and cwd in d.parents):
                    continue  # a subrepo's pipeline is not this repo's
                prefix = "" if rel == "dvc.yaml" else f"{Path(rel)}:"
                found += [f"{prefix}{n}" for n in self.stage_names(cwd=(cwd / rel).parent)]
            return found
        for folder, names in self.stage_names_by_cwd.items():
            if Path(folder).resolve() == Path(cwd).resolve():
                return list(names)
        import yaml

        from mintd._dvc_ops import DvcStageListError

        if not (cwd / "dvc.yaml").is_file():  # as real dvc: exit 255, "dvc.yaml does not exist"
            raise DvcStageListError(f"dvc stage list failed (exit 255): ERROR: '{cwd / 'dvc.yaml'}' does not exist")
        doc = yaml.safe_load((cwd / "dvc.yaml").read_text(encoding="utf-8"))
        stages = doc.get("stages") if isinstance(doc, dict) else None
        return [str(s) for s in stages] if isinstance(stages, dict) else []

    def remove(self, name: str, *, cwd: Path) -> None:
        if self.remove_raises:
            raise self.remove_raises
        self.remove_calls.append(DvcRemoveCall(cwd=cwd, name=name))

    def checkout(self, *, cwd: Path, targets: list[str] | None = None) -> None:
        if self.checkout_raises:
            raise self.checkout_raises
        refused = [t for t in targets or [] if t in self.checkout_refuses]
        if refused:
            from mintd._dvc_ops import DvcCheckoutError

            self.checkout_calls.append(DvcCheckoutCall(cwd=cwd, targets=targets))
            raise DvcCheckoutError(f"dvc checkout failed (exit 255): '{refused[0]}' does not exist as an output")
        self.checkout_calls.append(DvcCheckoutCall(cwd=cwd, targets=targets))
        if (
            self.workspace is not None
            and self.checkout_materializes
            and (not self.checkout_single_target_only or len(targets or []) == 1)
        ):
            for t in targets or []:
                if t not in self.checkout_never_materializes:
                    self._materialize_target(t, root=cwd)

    def _materialize_target(
        self, target: str, *, root: Path, as_pull: bool = False
    ) -> None:
        """Write what a real `dvc checkout` would: the target's workspace
        path(s). Out shapes (file vs dir vs files-format dir) come from the
        on-disk .dvc / dvc.lock, same as production's verification pass; a
        target with neither is materialized as a plain file.

        `as_pull` is the `dvc pull` shape, measured against dvc 3.67.1 and
        licensed by `test_dvc_ops_contract.py::test_pull_materializes_the_target`:
        a target no pointer/lock resolves (a stage name, a sub-path of a dir
        out) writes NOTHING — real `dvc pull` exits 0 and lands nothing for a
        sub-path its manifest lacks — and an out already on disk is left as
        is (pull is a no-op there, and overwriting it would hand real dvc a
        modified workspace in the shared-workspace oracle tests).

        Path resolution and shape dispatch are imported from production
        (`workspace_path_for`, `DvcOut.materializes_as_dir`,
        `EMPTY_DIR_MD5`) — the fake WRITES the paths production STATS, so
        writer and reader must agree on the address by construction. Only
        the stand-in file CONTENT below is fake-specific, and it is as long as
        the size the pointer records, as dvc's real bytes are."""
        from mintd._dvc_state import (
            EMPTY_DIR_MD5,
            PointerCutShort,
            cache_path_for,
            dvc_cache_dir,
            outs_for_target,
            normalize_target,
            outs_materialized,
            partition_pipeline_outs,
            read_cached_dir_manifest,
            workspace_path_for,
        )

        outs = outs_for_target(root, target, "origin")
        if not outs:
            try:
                outs = [o for o in partition_pipeline_outs(root, "origin")[1] if o.target == normalize_target(target)]
            except PointerCutShort:  # dvc reads a stage's own lock, not every pipeline's
                outs = []
        if not outs:
            if as_pull:
                return
            dest = root / (target[:-4] if target.endswith(".dvc") else target)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text("materialized")
            return
        if as_pull and outs_materialized(root, outs):
            return
        for out in outs:
            dest = workspace_path_for(root, out)
            if out.materializes_as_dir:
                dest.mkdir(parents=True, exist_ok=True)
                if out.files is not None:
                    # files-format: exactly the pinned entries — an empty
                    # files: [] list yields an EMPTY directory, like real dvc.
                    rels = [(fe.relpath, fe.size) for fe in out.files]
                elif out.md5 == EMPTY_DIR_MD5:
                    rels = []  # empty-manifest md5 dir: real dvc makes it empty
                else:
                    # md5-keyed dir. When the cached .dir manifest IS present
                    # (e.g. the import-rescue lane seeded it plus the blobs),
                    # materialize the REAL entries by copying each cached blob
                    # to dest/relpath — byte-correct, like real dvc over a
                    # populated cache. Otherwise land nothing: in a clone that
                    # never fetched the list, dvc 3.67.1 can't check the folder
                    # out (exit 255, no files).
                    cache_dir = dvc_cache_dir(root)  # `cache.dir` when one is set, as dvc reads it
                    manifest = read_cached_dir_manifest(cache_dir, out.md5)
                    if manifest:
                        for fe in manifest:
                            blob = cache_path_for(cache_dir, fe.md5)
                            p = dest / fe.relpath
                            p.parent.mkdir(parents=True, exist_ok=True)
                            if blob.is_file():
                                p.write_bytes(blob.read_bytes())
                            else:
                                p.write_bytes(_stand_in(fe.size))
                        continue
                    rels = []
                for rel, size in rels:
                    p = dest / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(_stand_in(size))
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text("materialized")

    # -- strict target validation --------------------------------------------

    def _declared_targets(self, root: Path) -> tuple[set[str], list[str]]:
        """What this workspace declares, as (names, out-paths).

        Anchored on every ``dvc.yaml`` in the workspace (root or
        subdirectory) and on ``.dvc`` files, deliberately NOT on
        ``dvc.lock``. A lock can carry a stage no ``dvc.yaml`` declares, and
        real dvc rejects that stage's out -- measured at dvc 3.67.1:

            data/built.csv (dvc.yaml stage out)  rc=0
            data/ghost.csv (dvc.lock only)       rc=1  "does not exist as an
                                                        output or a stage name
                                                        in 'dvc.yaml'"

        Reading the lock for accepts is exactly how a fake starts accepting
        orphans, which is the failure this flag exists to catch.

        **Why not ``parse_dvc_lock_outs``**, which does this parse already:
        it sets ``target=rel``, i.e. it throws the
        stage name away and keeps only the path. The stage name is precisely
        what separates a declared out from an orphan, so that function cannot
        answer this question -- the first attempt here used it and the oracle
        caught the fake rejecting `data/built`, a stage out real dvc accepts.
        The wdir handling below mirrors it on purpose.
        """
        import posixpath

        import yaml

        names: set[str] = set()
        paths: list[str] = []

        for dvc_file in sorted(root.rglob("*.dvc")):
            # `is_file()` is load-bearing: `*.dvc` also matches the `.dvc`
            # DIRECTORY every dvc repo has. Without this the list gains a ``""``
            # entry (``".dvc"`` minus its suffix), and the subpath test below —
            # ``nt.startswith(f"{p}/")`` — degenerates to ``nt.startswith("/")``,
            # accepting every absolute path including ``/etc/passwd``. Pinned by
            # ``test_strict_fake_rejects_an_absolute_path_outside_the_graph``.
            if not dvc_file.is_file():
                continue
            rel = dvc_file.relative_to(root).as_posix()
            names.add(rel)
            # The out path comes from ``outs[].path``, NEVER from the filename.
            # `dvc add` happens to make the two agree; `dvc import` does not —
            # it writes ``<name>.dvc`` whose out is the LOCAL path, which is
            # exactly what ``tests/_harness/consumer.py::write_import`` emits
            # (``alpha.dvc`` carrying ``path: final``). Deriving the out from
            # the stem made this fake wrong in BOTH directions on that shape.
            # Measured, dvc 3.67.1, on `alpha.dvc` with `path: final`:
            #
            #     data/imports/final      rc=0   (stem-fake REJECTED it)
            #     data/imports/alpha      rc=1   (stem-fake ACCEPTED it)
            #     data/imports/alpha.dvc  rc=0
            #
            # Stricter than dvc on the real out and more lenient on a name dvc
            # refuses — the same double failure that killed `GraphAwareDvcOps`.
            # ``names.add(rel)`` stays: dvc accepts the pointer file by name
            # whatever its out path is (measured rc=0 above).
            try:
                body = yaml.safe_load(dvc_file.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError):
                continue
            if not isinstance(body, dict):
                # A malformed or empty pointer declares no outs. Skipping it
                # keeps the pointer's own NAME accepted (dvc reads the file
                # lazily) without inventing an out from the filename.
                continue
            wdir = dvc_file.parent.relative_to(root).as_posix()
            for out in body.get("outs") or []:
                raw = (out or {}).get("path") if isinstance(out, dict) else None
                # `isinstance` and not truthiness alone: YAML hands over an
                # unquoted `path: 7` as an int, and real dvc refuses the file
                # with a clean rc=1 validation error where `posixpath.join`
                # raises TypeError. Same rule at every `path:`/`wdir:` read in
                # this function -- a non-string scalar declares nothing.
                if isinstance(raw, str) and raw:
                    paths.append(posixpath.normpath(posixpath.join(wdir, raw)))

        # EVERY `dvc.yaml`, not just the root one: real dvc resolves stage
        # outs wherever the `dvc.yaml` lives, with the sibling `dvc.lock`
        # next to it. But BARE stage/instance names resolve against the ROOT
        # `dvc.yaml` only; a subdirectory's stage is addressable as
        # `sub/dvc.yaml:stage`. Measured, dvc 3.67.1, `sub/dvc.yaml` repro'd,
        # every pull from the workspace root (the full table is in
        # `test_strict_fake_agrees_with_real_dvc_on_a_subdir_pipeline`):
        #
        #     sub/data/built.csv    rc=0    build      rc=1
        #     sub/dvc.yaml:build    rc=0    fan@a      rc=1
        #     sub/dvc.yaml:fan@a    rc=0
        for yaml_path in sorted(root.rglob("dvc.yaml")):
            rel = yaml_path.relative_to(root).as_posix()
            names.add(rel)
            is_root = rel == "dvc.yaml"

            try:
                doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
                lock_doc = yaml.safe_load(
                    (yaml_path.parent / "dvc.lock").read_text(encoding="utf-8")
                )
            except (OSError, yaml.YAMLError):
                continue
            # Valid YAML is not always a mapping: a top-level LIST in either
            # file crashed this scan with AttributeError where real dvc exits
            # 1 cleanly (measured, 3.67.1: list dvc.yaml, list dvc.lock, and
            # bare-string lock outs below). Same guard the `*.dvc` loop above
            # already carries; a wrong-shape file declares nothing, so its
            # targets fall through to the reject at the end.
            stages = doc.get("stages") if isinstance(doc, dict) else {}
            if not isinstance(stages, dict):
                stages = {}
            lock = lock_doc.get("stages") if isinstance(lock_doc, dict) else {}
            if not isinstance(lock, dict):
                lock = {}
            if is_root:
                names.update(stages)
            # The qualified address works for every pipeline file, root
            # included — measured rc=0 for `dvc.yaml:build`, `dvc.yaml:fan`
            # and their `sub/dvc.yaml:` twins.
            names.update(f"{rel}:{stage}" for stage in stages)

            for stage, body in lock.items():
                # An unquoted all-digit stage key (`7:`) reaches here as an
                # int; real dvc exits 1 on the file, `.split` raises. Skip it
                # -- see the `isinstance(raw, str)` note above.
                if not isinstance(stage, str):
                    continue
                # `foreach` splits the name: `dvc.yaml` says `base`, `dvc.lock`
                # says `base@a`. Match on the base so foreach instances are
                # accepted while genuine orphans stay rejected.
                base = stage.split("@", 1)[0]
                if base not in stages:
                    continue
                # The INSTANCE name is itself a legal target: `dvc pull base@a`
                # is the only way real dvc lets you target one instance of a
                # `foreach` stage, and it exits 0 (measured, dvc 3.67.1, fresh
                # clone per target: base@a rc=0 fetching only a.parquet,
                # base@zzz rc=1) — but, like every bare name, only for the
                # ROOT pipeline (`fan@a` on a subdir stage: rc=1). Adding it
                # here rather than beside `names.update(stages)` is what
                # keeps orphan rejection intact — a lock-only stage is skipped
                # by the guard above before it can be added.
                if is_root:
                    names.add(stage)
                # Qualified instance: `sub/dvc.yaml:fan@a` rc=0,
                # `sub/dvc.yaml:fan@zzz` rc=1 — lock-derived, so the zzz row
                # stays rejected by construction.
                names.add(f"{rel}:{stage}")
                # `foreach` hides the stage body -- `wdir` included --
                # under `do:`; plain and `matrix` stages carry it at the top
                # level. Reading only the top level anchored a foreach
                # instance's lock out at the pipeline file instead of its
                # wdir -- wrong in BOTH directions at once (measured, dvc
                # 3.67.1, `wdir: work` under `do:`: `work/out_a.csv` rc=0
                # yet rejected, `out_a.csv` rc=1 yet accepted). Pinned by
                # `test_strict_fake_agrees_with_real_dvc_on_a_foreach_wdir_pipeline`.
                spec = stages[base] if isinstance(stages[base], dict) else {}
                if isinstance(spec.get("do"), dict):
                    spec = spec["do"]
                wdir = spec.get("wdir", ".")
                if not isinstance(wdir, str):
                    # `wdir: [a, b]` / `wdir: 7` -- real dvc fails the file's
                    # validation (rc=1); joining a list raises. Declares
                    # nothing.
                    continue
                outs = body.get("outs") if isinstance(body, dict) else None
                for out in outs or []:
                    # Lock outs are mappings; a bare-string entry is a
                    # malformed lock real dvc refuses (rc=1) -- declare
                    # nothing rather than crash.
                    raw = out.get("path") if isinstance(out, dict) else None
                    if not isinstance(raw, str) or not raw:
                        continue
                    try:
                        resolved = (yaml_path.parent / wdir / raw).resolve()
                        paths.append(resolved.relative_to(root.resolve()).as_posix())
                    except (ValueError, OSError):
                        continue
        return names, paths

    def _reject_unknown_targets(self, targets: list[str] | None, *, root: Path) -> None:
        """Raise on a target real dvc would refuse.

        The accept side is as load-bearing as the reject side and is where
        the previous attempt at this (`GraphAwareDvcOps`) died: it was
        STRICTER than dvc, rejecting bare stage names and directory-out
        subpaths, which would have false-failed issues 06 and 07. Measured
        against dvc 3.67.1 on one graph, all rc=0:

            data/final.csv.dvc   a .dvc pointer
            data/final.csv       the out path itself
            build                a bare stage name
            data/built           a pipeline stage's dir out
            data/built/out.csv   a path UNDER a dir out
            dvc.yaml             the pipeline file

        and rc=1 for `nope.dvc` / `data/nothing.csv`. A fake that rejects
        anything in the first list is a second source of truth, not a
        double.
        """
        import posixpath

        from mintd._dvc_state import normalize_target

        names, paths = self._declared_targets(root)

        for target in targets or []:
            # dvc accepts an empty target (measured: `dvc pull ""` → rc=0); it
            # simply contributes no filter. Rejecting it would be stricter than
            # dvc, which is the one direction this flag must never be.
            if not target.strip():
                continue
            # `normalize_target` strips only a LEADING `./`; dvc collapses
            # `.` and `..` anywhere in the argument, LEXICALLY -- measured at
            # 3.67.1 against one `dvc add`ed out, `data/sub/../final.csv` is
            # rc=0 even though `data/sub` does not exist. posixpath, not
            # os.path: these are posix strings on every platform, and
            # `os.path.normpath` would rewrite the separators on Windows.
            nt = posixpath.normpath(normalize_target(target))
            # An ABSOLUTE path inside the workspace is legal — measured rc=0
            # against a declared out. `normalize_target` passes absolute paths
            # through unchanged, so re-anchor here. Deliberately NOT
            # `resolve()`d on either side: dvc compares physical paths without
            # following symlinks, so resolving would accept a symlinked
            # absolute target dvc refuses — leniency, the one direction this
            # flag must never be. (An earlier comment here blamed macOS `/var`
            # vs `/private/var`. That was wrong: pytest hands out an already
            # resolved `tmp_path`, so the two never disagreed and neither
            # `resolve()` was pinned by any test.)
            if Path(nt).is_absolute():
                try:
                    nt = Path(nt).relative_to(root).as_posix()
                except ValueError:
                    # Genuinely outside the workspace (`/etc/passwd`). dvc
                    # rejects these — measured rc=1 — so fall through.
                    pass
            # A `../` target that lexically RE-ENTERS the workspace through
            # its own directory name (`../ws/data/final.csv`, run from inside
            # `ws`) is rc=0 in real dvc — measured at 3.67.1 with a local
            # remote. Anchor it against `root` the same way as the absolute
            # branch above, and with the same symlink stance: lexical, no
            # `resolve()`. One that lands elsewhere falls through unchanged;
            # what dvc does with those is unmeasured, and guessing an accept
            # would be leniency this guard cannot license (law 11).
            elif nt.startswith("../"):
                anchored = posixpath.normpath(posixpath.join(root.as_posix(), nt))
                root_prefix = f"{root.as_posix()}/"
                if anchored.startswith(root_prefix):
                    nt = anchored[len(root_prefix):]
            if target in names or nt in names or nt in paths:
                continue
            # Under a directory out: dvc resolves into the `.dir` manifest.
            if any(nt.startswith(f"{p}/") for p in paths):
                continue
            raise DvcPullError(
                f"dvc pull failed (exit 1): ERROR: failed to pull data from "
                f"the cloud - '{target}' does not exist as an output or a "
                f"stage name in 'dvc.yaml'"
            )


def _stand_in(size: int) -> bytes:
    """A checked-out file's stand-in bytes: as many as the pointer records, as
    dvc's real bytes are (none for ``0``, recorded or not)."""
    return b"m" * size
