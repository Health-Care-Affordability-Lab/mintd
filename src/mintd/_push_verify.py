"""A push to a version-aware remote: repair the pins before it, check them after.

``prepare`` runs before any upload. It refuses what it can't check, plans the
repair of every pin in repair scope, writes it, and hands back the throwaway
``DVC_SITE_CACHE_DIR`` every ``dvc push`` of this command runs with, so DVC's
md5-keyed record of what is on the remote can't be stale. ``uploading`` wraps
the uploads: after them ``restore`` puts back any pointer record DVC wasn't
asked to change; if they fail or are interrupted, every pointer file goes back
byte for byte as it was before ``prepare`` wrote anything.
``judge`` then HEADs every pinned version in gate scope and proves its bytes,
and only its verdict may print a ✓. When it can't, ``put_back_unverified``
puts the pointer files back as they were before the push too.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shlex
import sqlite3
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple


from ._dvc_state import abbreviate, dvc_cache_dir
from ._paths import rel as _rel
from .errors import MintdError
from ._dvc_state import (
    default_remote_name, discover_all_outs, merged_remote, parse_s3_url, pipeline_files, read_dvc_config,
    remote_key, require_default_remote,
)
from ._s3 import create_client as _create_s3_client
from ._pin_proof import (
    CacheHashes,
    Entry,
    Out,
    PointerWriteError,
    ProofMemo,
    RepairPlan,
    _dump,
    _records,
    cause_lines,
    load_rt,
    plan_repair,
    prove_pins,
    publishable_scope,
    read12,
    write_repair,
)

_CREDENTIAL_KEYS = ("access_key_id", "secret_access_key", "session_token")


class PushRefused(MintdError):
    """Push stops before uploading or writing anything."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


def _version_aware(root: Path, cfg: dict[str, str], name: str) -> bool:
    """dvc's version-aware rule for the remote ``name``, whose merged settings are
    ``cfg``, read by the one reader (``_storage_state.remote_is_version_aware``). A
    value dvc refuses stops push and ``check`` as ``PushRefused``, naming the file it
    is in: reading it as "not version-aware" would skip every check on the remote's
    pins."""
    from ._storage_state import VersionAwareRefused, remote_is_version_aware

    try:
        return remote_is_version_aware(cfg.get, name)
    except VersionAwareRefused as exc:
        local = read_dvc_config(root, "local")["remote"].get(remote_key(name), {})
        if exc.key in local or (exc.worktree and "worktree" in local):  # a clone has neither
            exc = exc.at(".dvc/config.local")
        raise PushRefused(str(exc), hint=exc.hint) from exc


def default_for_pins(root: Path) -> str | None:
    """The remote ``check`` reads pins on: ``root``'s default remote, as dvc
    reads it. None when there is no remote at all, so nothing is pinned by
    version. Raises ``PushRefused`` when there is a remote but no default:
    ``data push --remote`` can still have pinned files there, so passing would
    skip a check that has something to check."""
    name = default_remote_name(root)
    if name is not None or not (read_dvc_config(root, "repo")["remote"] or read_dvc_config(root, "local")["remote"]):
        return name
    try:
        return require_default_remote(root)
    except MintdError as exc:
        raise PushRefused(str(exc), hint=exc.hint) from exc


def _own_remotes(root: Path, dvc_files: list[str], default: str) -> list[str]:
    """Outs that name a remote other than ``default`` (``remote:`` in a
    ``.dvc`` out or a ``dvc.yaml`` out)."""
    named: list[str] = []
    for rel in dvc_files:
        try:
            doc = read12((root / rel).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        outs = doc.get("outs") if isinstance(doc, dict) else None
        for out in outs if isinstance(outs, list) else []:  # not a list: the unreadable screen names it
            if isinstance(out, dict) and out.get("remote") not in (None, default):
                named.append(f"{rel}: {out.get('path')}")
    try:
        dvc_yaml = read12((root / "dvc.yaml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        dvc_yaml = None
    stages = dvc_yaml.get("stages") if isinstance(dvc_yaml, dict) else None
    for stage, body in (stages or {}).items() if isinstance(stages, dict) else ():
        outs = body.get("outs") if isinstance(body, dict) else None
        for entry in outs if isinstance(outs, list) else []:
            for path, opts in entry.items() if isinstance(entry, dict) else ():
                if isinstance(opts, dict) and opts.get("remote") not in (None, default):
                    named.append(f"dvc.yaml:{stage}: {path}")
    return named


@dataclass(frozen=True)
class PinnedRemote:
    """A version-aware S3 remote, as push pins versions on it."""

    name: str
    cfg: dict[str, str]
    bucket: str
    prefix: str


def pinned_remote(root: Path, name: str, tree: Path, dvc_files: list[str]) -> PinnedRemote | None:
    """The remote ``name`` in ``root``'s DVC config, as push pins versions on
    it and ``check`` reads them: None when it isn't a version-aware S3
    remote, where nothing is pinned by version. Raises ``PushRefused`` when
    mintd can't read it as the identity DVC uploads with: the remote
    carries its own access keys, or an out in ``dvc_files`` or the
    ``dvc.yaml`` (both read under ``tree``) names a remote of its own."""
    cfg = merged_remote(root, name)
    if not _version_aware(root, cfg, name):
        return None
    if any(cfg.get(k) for k in _CREDENTIAL_KEYS):
        raise PushRefused(
            f"the DVC remote {name} carries its own access keys, so mintd can't check it as the identity "
            "DVC uploads with",
            hint="use an AWS profile instead (dvc remote modify --unset)",
        )
    if not str(cfg.get("url", "")).startswith("s3://"):
        return None
    own = _own_remotes(tree, dvc_files, name)
    if own:
        raise PushRefused(
            f"outputs with their own remote aren't supported on a version-aware remote: {abbreviate(own)}",
        )
    bucket, prefix = parse_s3_url(str(cfg["url"]))
    return PinnedRemote(name, cfg, bucket, prefix)


def _in_selection(entry: Entry | Out, selection: frozenset[str] | None) -> bool:
    if selection is None:
        return True
    if entry.pointer == "dvc.lock":
        # `dvc push dvc.yaml:fan` pushes every `fan@*` of a foreach/matrix group.
        return bool({f"dvc.yaml:{entry.stage}", f"dvc.yaml:{(entry.stage or '').split('@', 1)[0]}"} & selection)
    return entry.pointer in selection


def _identity(e: Entry) -> tuple:
    """A file by pointer, stage, out index and relpath: a folder's files keep
    it when DVC or the repair rewrites a ``.dir`` record as a files list."""
    return (e.pointer, e.stage, e.record[0], e.relpath)


def _proof_id(e: Entry) -> tuple:
    return (e.key, e.version_id, e.md5, e.size)


def _sha256(path: Path) -> str | None:
    """sha256 of the file with CRLF read as LF, the form git stores, so the
    judged bytes compare with a committed blob on any platform."""
    try:
        return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    except OSError:
        return None


@dataclass
class Gate:
    """``judge``'s verdict. ``ok`` is the only thing that may print a ✓."""

    ok: bool
    location: str
    counts: dict[str, int]
    lines: list[str]
    frozen: dict[str, str | None] = field(default_factory=dict)
    reattached: int = 0
    uploaded: int = 0
    memo: int = 0

    @property
    def success_line(self) -> str:
        parts = [f"{self.uploaded} uploaded and verified"] if self.uploaded else []
        if self.reattached:
            parts.append(f"{self.reattached} re-attached")
        if self.memo:
            parts.append(f"{self.memo} from memo")
        extra = f" ({', '.join(parts)})" if parts else ""
        return f"{self.counts['checked']} file(s) verified on {self.location}{extra}"

    def drifted(self, root: Path) -> list[str]:
        """Frozen pointer files whose bytes changed since they were judged."""
        return sorted(p for p, digest in self.frozen.items() if _sha256(root / p) != digest)


@dataclass
class Prepared:
    root: Path
    remote: str
    bucket: str
    prefix: str
    s3: Any
    cache: CacheHashes
    dvc_files: list[str]
    repair: tuple[Entry, ...]
    plan: RepairPlan
    #: each pointer file's bytes before this command wrote anything, for
    #: ``uploading`` to put back if the upload fails
    pointer_bytes: dict[str, bytes]
    snapshot: dict[str, Any]
    before: dict[tuple, tuple[str | None, str | None]]
    env: dict[str, str]
    _tmp: tempfile.TemporaryDirectory
    memo: ProofMemo | None = None
    selection: frozenset[str] | None = None
    #: each pointer file's bytes as the uploads left them, for
    #: ``put_back_unverified`` to tell the push's writes from a later edit
    pushed_bytes: dict[str, bytes] = field(default_factory=dict)

    @property
    def proven(self) -> set[tuple]:
        """``(key, version_id, md5, size)`` of every pin proven before the
        push, not those kept on size alone. A version's bytes don't change, so
        the gate needn't HEAD one again; the tuple binds the proof to the file
        it proved, not to a position in a pointer that DVC may rewrite or
        reorder."""
        kept = {_proof_id(e) for e in self.plan.keep} - {_proof_id(e) for e in self.plan.on_size}
        return kept | {_proof_id(new) for _, new, _ in self.plan.reattach}

    @property
    def location(self) -> str:
        return f"s3://{self.bucket}/{self.prefix}" if self.prefix else f"s3://{self.bucket}"

    @property
    def report(self) -> list[str]:
        """What the repair did, for the user: each file and why, then causes."""
        lines: list[str] = []
        # A file with no ID and nothing provable at its key is new data, not a repair.
        strips = [(e, r) for e, r in self.plan.strip if e.version_id or e.etag]
        if self.plan.reattach or strips:
            lines.append(
                f"re-pinned {len(self.plan.reattach) + len(strips)} file(s): "
                f"{len(self.plan.reattach)} re-attached from S3, {len(strips)} re-uploading"
            )
            lines += [f"  re-attached {e.path} ({reason})" for e, _, reason in self.plan.reattach]
            lines += [f"  re-uploading {e.path} ({reason})" for e, reason in strips]
            lines += cause_lines(self.plan, self.location)
        return lines

    def close(self) -> None:
        """Remove the throwaway DVC site cache once the uploads are done. The
        memo stays open for the check after them; it closes with the process."""
        self._tmp.cleanup()


def prepare(
    root: Path, *, remote_arg: str | None, selection: frozenset[str] | None,
    aws_profile: str | None, memo_path: Path | None = None,
) -> Prepared | None:
    """Refuse, plan and write the repair; None when the remote isn't
    version-aware (nothing there is pinned by version)."""
    default = default_remote_name(root)
    name = remote_key(remote_arg) if remote_arg else default
    if name is None:
        return None
    versioned = [r for r in {name, default} if r and _version_aware(root, merged_remote(root, r), r)]
    if not versioned:
        return None
    if name != default:
        if default is None:
            default_for_pins(root)  # raises dvc's "no default DVC remote" and its hint: pins are read through it
        raise PushRefused(
            f"--remote {remote_arg} isn't the default remote {default}. On a version-aware remote "
            "DVC records the versions it reads from the default remote, so the pins would point nowhere",
            hint="push to the default remote (drop --remote)",
        )
    dvc_files = pushed_dvc_files(root)
    remote = pinned_remote(root, name, root, dvc_files)
    if remote is None:
        return None
    cfg, bucket, prefix = remote.cfg, remote.bucket, remote.prefix
    s3 = _create_s3_client(
        cfg, aws_profile, pool=16,  # the remote's profile, then AWS_PROFILE, then aws_profile: _s3.resolve_profile
    )
    cache = CacheHashes(dvc_cache_dir(root))
    scope = publishable_scope(root, remote=name, prefix=prefix, cache_dir=cache.cache_dir,
                              dvc_files=dvc_files)
    repair = tuple(e for e in scope.entries if _in_selection(e, selection))
    folders = [o for o in scope.unrecoverable if _in_selection(o, selection)]
    stuck = [f"{o.path} (its folder tree isn't in the local cache)" for o in folders]
    memo = None
    if memo_path:
        try:
            memo = ProofMemo(memo_path, cfg.get("endpointurl") or cfg.get("endpoint") or "aws")
        except (OSError, sqlite3.Error):
            memo = None  # an unwritable cache dir costs HEADs, never the push
    plan = plan_repair(s3, bucket, repair, cache, memo)
    stuck += [f"{e.path} ({why})" for e, why in plan.unrecoverable]
    if stuck:
        raise PushRefused(
            f"nothing was written or pushed: {len(stuck)} file(s) are not provably on S3 at their "
            f"current path and can't be re-uploaded: {abbreviate(stuck)}",
            hint=_stuck_hint([*(e for e, _ in plan.unrecoverable), *folders]),
        )
    pointer_bytes = _bytes_of(root, [*dvc_files, *_lockfiles(root)])
    try:
        write_repair(root, plan, name)
        snapshot: dict[str, Any] = {}
        for rel in [*dvc_files, "dvc.lock"]:
            try:
                snapshot[rel] = load_rt((root / rel).read_text(encoding="utf-8"))
            except Exception:  # missing or unparseable: nothing to restore from
                continue
        tmp = tempfile.TemporaryDirectory(prefix="mintd-dvc-site-", ignore_cleanup_errors=True)
    except PointerWriteError as exc:  # write_repair has put its own writes back
        raise PushRefused(str(exc)) from exc
    except BaseException:  # Ctrl-C, which write_repair's own rollback doesn't catch
        _put_back(root, pointer_bytes)
        raise
    return Prepared(
        root=root, remote=name, bucket=bucket, prefix=prefix, s3=s3, cache=cache,
        dvc_files=dvc_files, repair=repair, plan=plan, pointer_bytes=pointer_bytes, snapshot=snapshot,
        selection=selection,
        before={_identity(e): (e.version_id, e.etag) for e in scope.entries},
        env={"DVC_SITE_CACHE_DIR": tmp.name}, _tmp=tmp, memo=memo,
    )


def _stuck_hint(outs: list[Entry | Out]) -> str:
    """Push's hint for outs it can't prove or re-upload: what puts their bytes back in the cache, each command
    quoted to paste as printed. A pull can't: no cache holds the bytes and S3 doesn't at their key, and a
    version-aware remote never stores a folder's tree, so a folder whose tree isn't cached can't be pulled."""
    again = sorted({f"dvc repro {shlex.quote(Path(o.pointer).with_name('dvc.yaml').as_posix() + ':' + o.stage)}"
                    if o.stage else f"mintd data add {shlex.quote(o.out if isinstance(o, Entry) else o.path)}"
                    for o in outs})
    return "run the stage again, or add the file again with its bytes in place, then push:\n" + "\n".join(again)


def in_subrepo(root: Path, rel: str) -> bool:
    """Whether ``rel`` is inside a subrepo (a folder with its own ``.dvc/``), which DVC skips."""
    return any((root / d / ".dvc").is_dir() for d in Path(rel).parents if d != Path("."))


def pushed_dvc_files(root: Path) -> list[str]:
    """The ``.dvc`` files a push from ``root`` reads."""
    return [f for f in discover_all_outs(root) if not in_subrepo(root, f)]


def pushed_pipelines(root: Path) -> list[str]:
    """The ``dvc.yaml`` files a push from ``root`` reads (not in a folder
    ``.gitignore`` excludes, nor in a subrepo), with or without a
    ``dvc.lock`` beside them."""
    return [y for y in pipeline_files(root) if not in_subrepo(root, y)]


def pushed_lockfiles(root: Path) -> list[str]:
    """The ``dvc.lock`` files a push from ``root`` reads: each beside a
    ``dvc.yaml`` it reads. DVC never opens one with no ``dvc.yaml`` beside
    it."""
    locks = [Path(y).with_name("dvc.lock").as_posix() for y in pushed_pipelines(root)]
    return [lock for lock in locks if (root / lock).is_file()]


def _lockfiles(root: Path) -> list[str]:
    """Every ``dvc.lock`` under ``root``, nested pipelines' included: DVC
    re-dumps each pushed stage into its own lockfile. Not inside a subrepo
    (a folder with its own ``.dvc/``), which DVC doesn't push from here."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in (".dvc", ".git")
                       and not os.path.isdir(os.path.join(dirpath, d, ".dvc"))]
        if "dvc.lock" in filenames:
            found.append(_rel(root, Path(dirpath) / "dvc.lock"))
    return found


def _bytes_of(root: Path, rels: list[str]) -> dict[str, bytes]:
    """Each file's bytes; a missing one is left out: nothing to put back."""
    found: dict[str, bytes] = {}
    for rel in rels:
        try:
            found[rel] = (root / rel).read_bytes()
        except OSError:
            continue
    return found


def _put_back(root: Path, pointer_bytes: dict[str, bytes]) -> None:
    """Write each pointer file whose bytes changed back as they were, CRLF
    included, as ``write_repair``'s own rollback does. One that can't be
    written doesn't stop the rest; the first such error is raised after,
    with a note naming every file not put back."""
    from ._atomic import _atomic_write_text

    first: OSError | None = None
    failed: list[str] = []
    for rel, raw in pointer_bytes.items():
        path = root / rel
        try:
            if not path.is_file() or path.read_bytes() != raw:
                _atomic_write_text(path, raw.decode("utf-8"), newline="")
        except OSError as exc:
            first = first or exc
            failed.append(rel)
    if first is not None:
        first.add_note(f"pointer files not put back as they were: {', '.join(failed)}")
        raise first


@contextlib.contextmanager
def uploading(prepared: Prepared | None) -> Iterator[None]:
    """Wrap a command's ``dvc push`` calls: ``restore`` after them or, if they
    fail or are interrupted, every pointer file back byte for byte as it was
    before ``prepare`` wrote anything. Either way the throwaway site cache goes.

    On a version-aware remote DVC re-dumps each pushed out's pointer in a
    ``finally``, so a push that fails or is interrupted still rewrites it to
    list only the files that reached S3, or leaves it cut short if dvc is
    killed mid-write. ``run_streaming`` has waited for dvc to exit before any
    exception gets here. The rerun re-attaches what reached S3 and uploads
    the rest.
    """
    if prepared is None:
        yield
        return
    try:
        yield
    except BaseException:
        _put_back(prepared.root, prepared.pointer_bytes)
        raise
    else:
        restore(prepared)
        prepared.pushed_bytes = _bytes_of(prepared.root, list(prepared.pointer_bytes))
    finally:
        prepared.close()


class PutBack(NamedTuple):
    """What ``put_back_unverified`` did with each pointer file the push rewrote."""

    back: list[str]  #: as it was before the push again
    left: list[str]  #: changed or deleted by someone else since the uploads, so left as it is
    failed: list[str]  #: couldn't be written, so it still holds what the push wrote


def put_back_unverified(prepared: Prepared) -> PutBack:
    """After a push ``judge`` refused, or whose check didn't finish: every
    pointer file the push rewrote, back byte for byte as it was before
    ``prepare`` wrote anything, as ``uploading`` does when the upload fails,
    so nothing the push wrote is committed by mistake. Records that verified
    go back too; the rerun re-attaches what reached S3. A file whose bytes
    changed again after the uploads, or that is gone (dvc never deletes one),
    is someone else's doing and stays as it is. A file that can't be written
    is named, never raised: the verdict must still print."""
    now = _bytes_of(prepared.root, list(prepared.pointer_bytes))
    done = PutBack([], [], [])
    for rel, raw in prepared.pointer_bytes.items():
        if now.get(rel) == raw:
            continue
        if rel not in now or now[rel] != prepared.pushed_bytes.get(rel):
            done.left.append(rel)
            continue
        try:
            _put_back(prepared.root, {rel: raw})
        except OSError:
            done.failed.append(rel)
        else:
            done.back.append(rel)
    return done


def restore(prepared: Prepared) -> list[str]:
    """Put back every pointer record DVC changed outside repair scope.

    DVC re-dumps whole stages after a push, so a dep, a ``push: false`` or
    ``cache: false`` sibling, or an out of another stage can come back
    degraded. A push doesn't change the workspace, so the record from before
    it is still true. Returns the pointers rewritten.
    """
    from ._atomic import _atomic_write_text

    in_scope = {_identity(e)[:3] for e in prepared.repair}
    rewritten: list[str] = []
    for rel, before in prepared.snapshot.items():
        path = prepared.root / rel
        try:
            after = load_rt(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if after == before or not isinstance(after, dict) or not isinstance(before, dict):
            continue
        stages: list[str | None] = [None] if rel != "dvc.lock" else list((before.get("stages") or {}))
        changed = False
        for stage in stages:
            old_body = before if stage is None else (before.get("stages") or {}).get(stage)
            new_body = after if stage is None else (after.get("stages") or {}).get(stage)
            if not isinstance(old_body, dict) or not isinstance(new_body, dict):
                continue
            if old_body.get("deps") != new_body.get("deps"):
                new_body["deps"] = old_body.get("deps")
                changed = True
            old_outs, new_outs = _records(before, stage), _records(after, stage)
            if len(old_outs) != len(new_outs):
                continue
            old_at = {o.get("path"): (i, o) for i, o in enumerate(old_outs) if isinstance(o, dict)}
            for j, new in enumerate(new_outs):
                i, old = old_at.get(new.get("path") if isinstance(new, dict) else None, (None, None))
                if old is not None and (rel, stage, i) not in in_scope and old != new:
                    new_outs[j] = old
                    changed = True
        if changed:
            _atomic_write_text(path, _dump(after))
            rewritten.append(rel)
    return rewritten


def _changed_records(root: Path, pointer: str, head_text: str | None) -> set[tuple[str | None, int]]:
    """``(stage, out index)`` of every out in ``pointer`` whose record differs
    from HEAD's record of the same path (all of them when HEAD has no file)."""
    try:
        now = read12((root / pointer).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        now = None
    old = read12(head_text)
    stages: list[str | None] = (
        list((now.get("stages") or {})) if pointer == "dvc.lock" and isinstance(now, dict) else [None]
    )
    found: set[tuple[str | None, int]] = set()
    for stage in stages:
        before = {o.get("path"): o for o in _records(old, stage) if isinstance(o, dict)}
        for i, o in enumerate(_records(now, stage)):
            if not isinstance(o, dict) or before.get(o.get("path")) != o:
                found.add((stage, i))
    return found


def _holds_files(folder: Path) -> bool:
    try:
        return folder.is_dir() and any(p.is_file() for p in folder.rglob("*"))
    except OSError:
        return False


def _head_lists_files(head_text: str | None, out: Out) -> bool:
    """HEAD's record of ``out`` lists files (or names a folder tree)."""
    doc = read12(head_text)
    records = _records(doc, out.stage)
    rec = records[out.index] if out.index < len(records) else None
    return isinstance(rec, dict) and bool(rec.get("files") or str(rec.get("md5") or "").endswith(".dir"))


def judge(
    prepared: Prepared, changed: list[str] | None, *, head: dict[str, str | None],
    dvc_uploaded_nothing: bool,
) -> Gate:
    """HEAD every pinned version in gate scope and prove its bytes.

    Gate scope is the repair scope plus every out whose record differs from
    HEAD's (what the commit would change; ``head`` maps each changed pointer
    to its HEAD text). An unchanged record can't be made worse by the commit.
    An entry this command set or
    re-attached, or whose record the commit would change, must prove its file;
    any other may also pass a multipart allowance on size. Every file
    re-uploaded must now hold a new version that proves it.
    """
    root = prepared.root
    loc = prepared.location
    if changed is None:
        return Gate(False, loc, {"checked": 0}, [
            "git couldn't list the pointer files that differ from the last commit, so the push "
            "can't be checked"
        ])
    # Freeze before parsing: hash every pointer that can be in gate scope,
    # parse, then hash again. Every later step judges what was hashed.
    candidates = sorted({e.pointer for e in prepared.repair} | set(changed))
    frozen = {p: _sha256(root / p) for p in candidates}
    scope = publishable_scope(root, remote=prepared.remote, prefix=prepared.prefix,
                              cache_dir=prepared.cache.cache_dir, dvc_files=prepared.dvc_files)
    moved = [p for p in candidates if _sha256(root / p) != frozen[p]]
    if moved:
        return Gate(False, loc, {"checked": 0}, [f"{abbreviate(moved)} changed while the push was being checked"])
    repair_ids = {_identity(e) for e in prepared.repair}
    differs = {
        (p, stage, i) for p in changed for stage, i in _changed_records(root, p, head.get(p))
    }
    entries = [
        e for e in scope.entries
        if _identity(e) in repair_ids or (e.pointer, e.stage, e.record[0]) in differs
    ]
    # Structural: a folder out this push left listing no files, while the
    # folder on disk or HEAD's pointer holds some, has no entry to prove; and
    # every file the push was to re-upload must still be in its pointer. An
    # out already empty before the push, its folder holding files, never gets
    # here: unlisted_on_disk refuses it before the push.
    hollow = [
        o.path for o in scope.empty
        if (o.pointer, o.stage, o.index) in differs
        and (_holds_files(root / o.path) or _head_lists_files(head.get(o.pointer), o))
    ]
    after = {(e.pointer, e.out, e.relpath) for e in scope.entries}
    dropped = [e.path for e, _ in prepared.plan.strip if (e.pointer, e.out, e.relpath) not in after]
    proven = prepared.proven
    need = [e for e in entries if e.version_id and _proof_id(e) not in proven]
    verdicts = prove_pins(prepared.s3, prepared.bucket, need, prepared.cache, prepared.memo)
    # A re-uploaded file still holding the version seen before the push fails
    # the proof (re-attach takes every version that proves its file), so the
    # proof alone settles whether each upload arrived.
    uploads = {_identity(e) for e, _ in prepared.plan.strip}
    failed: dict[str, list[str]] = {}
    gate_only: list[str] = []
    not_arrived = 0
    counts = dict.fromkeys(
        ("ok", "missing", "unpinned", "unproven", "wrong_bytes", "no_id", "inconclusive"), 0,
    )
    for e in entries:
        ident = _identity(e)
        touched = prepared.before.get(ident) != (e.version_id, e.etag)
        if not e.version_id:
            verdict = "no_id"
        elif _proof_id(e) in proven:
            verdict = "ok"
        else:
            verdict = verdicts[(e.key, e.version_id)]
            if verdict == "size_only":  # only a pin the commit leaves as HEAD has it
                verdict = "unproven" if touched or (e.pointer, e.stage, e.record[0]) in differs else "ok"
        counts[verdict] += 1
        if verdict != "ok":
            failed.setdefault(verdict, []).append(e.path)
            not_arrived += ident in uploads
            if ident not in repair_ids:
                gate_only.append(e.path)
    counts["checked"] = len(entries)
    counts["memo"] = prepared.memo.hits if prepared.memo is not None else 0
    reasons = {
        "missing": "S3 has no such version at the file's path",
        "unpinned": "S3 holds no pinnable version (versioning suspended?)",
        "unproven": "the version's bytes can't be proven (multipart, no matching cache file)",
        "wrong_bytes": "the pinned version holds other bytes",
        "no_id": "no S3 version ID recorded",
        "inconclusive": "S3 didn't answer",
    }
    lines = [f"{reasons[v]}: {abbreviate(paths)}" for v, paths in failed.items()]
    if hollow:
        lines.append(f"lists no files, but the folder or the last commit holds some: {abbreviate(hollow)}")
    if dropped:
        lines.append(f"needed uploading but the push dropped them from their pointer: {abbreviate(dropped)}")
    counts["structural"] = len(hollow) + len(dropped)
    if not_arrived and dvc_uploaded_nothing:
        lines.append(f"DVC reported nothing to upload, but {not_arrived} file(s) needed uploading")
    if gate_only:
        lines.append(
            f"not in this push: {abbreviate(gate_only)}; push them too (mintd data push <path>)"
        )
    return Gate(
        ok=not failed and not hollow and not dropped, location=loc, counts=counts, lines=lines, frozen=frozen,
        reattached=len(prepared.plan.reattach), uploaded=len(prepared.plan.strip),
        memo=prepared.memo.hits if prepared.memo is not None else 0,
    )
