"""`outs_matching` — declared metadata paths resolved against DVC truth.

The pure tier. The real-dvc oracle that licenses these fixtures against dvc
itself lives in `tests/test_harness_contract.py`
(`test_outs_matching_agrees_with_real_dvc_on_one_graph`).
"""
from __future__ import annotations

import ast
import json
import logging
import os
import shutil
import sys
from pathlib import Path

import pytest

from mintd._dvc_state import PointerJudgement, delivery, judge_pointers, outs_matching, push_targets
from mintd._dvc_state import (
    EMPTY_DIR_MD5,
    DvcFileEntry,
    DvcOut,
    PointerCutShort,
    cache_path_for,
    dir_manifest_md5,
    outs_for_target,
    outs_materialized,
    read_cached_dir_manifest,
)
from mintd._fast_sync_ops import (
    ensure_dir_manifest,
)
from tests._dvc_fixtures import REMOTE, write_dvc_config, write_pipeline, write_pointer

# ---------------------------------------------------------------------------
# builders
#
# Module-local on purpose: one slice does not earn a shared helper, and a module
# under `tests/_fakes/` would owe a LICENSED/UNLICENSED verdict at
# `tests/test_substrate_rules.py:504-521`.
# ---------------------------------------------------------------------------


def _pointer(project: Path, out_rel: str, md5: str = "a" * 32, *, is_dir: bool = False) -> None:
    """Write `<out_rel>.dvc` the way `dvc add` does.

    The recorded `path` is the BASENAME, not the project-relative path: a
    `.dvc` file anchors its out to its own directory
    (`_dvc_state.workspace_path_for`). That is what makes the anchoring
    load-bearing rather than decorative, so the fixture must reproduce it.
    """
    p = project / f"{out_rel}.dvc"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "outs:\n"
        f"- path: {Path(out_rel).name}\n"
        f"  md5: {md5}{'.dir' if is_dir else ''}\n"
        "  size: 12\n"
        "  cloud:\n"
        "    storage:\n"
        "      version_id: v-1\n",
        encoding="utf-8",
    )


def _pipeline(project: Path, stages: dict[str, dict]) -> None:
    """Write `dvc.yaml` AND `dvc.lock` together.

    The dvc.yaml is NOT optional. S1's orphan guard
    (in `parse_dvc_lock_outs`) drops any lock stage whose name and
    `@`-base are both absent from dvc.yaml, so a lock-only fixture enumerates
    to `[]` and every direction-3 assertion would pass vacuously against a
    resolver that does nothing.

    `stages` maps a LOCK stage name (`fan@a` for a foreach instance) to
    `{"wdir": str | None, "outs": [lock-relative path, ...]}`. The declared
    `@`-base is derived and written into dvc.yaml.
    """
    yaml_stages: dict[str, str | None] = {}
    for lock_name, spec in stages.items():
        yaml_stages.setdefault(lock_name.split("@", 1)[0], spec.get("wdir"))

    y = ["stages:"]
    for name, wdir in yaml_stages.items():
        y.append(f"  {name}:")
        if wdir:
            y.append(f"    wdir: {wdir}")
        y.append("    cmd: run")
    (project / "dvc.yaml").write_text("\n".join(y) + "\n", encoding="utf-8")

    lk = ["schema: '2.0'", "stages:"]
    for lock_name, spec in stages.items():
        lk.append(f"  {lock_name}:")
        lk.append("    cmd: run")
        lk.append("    outs:")
        for i, o in enumerate(spec["outs"]):
            lk.append(f"    - path: {o}")
            lk.append(f"      md5: {chr(ord('a') + i) * 32}")
            lk.append("      size: 12")
    (project / "dvc.lock").write_text("\n".join(lk) + "\n", encoding="utf-8")


def _targets(project: Path, declared: str) -> list[str]:
    return sorted(o.target for o in outs_matching(project, declared, "storage"))


# ---------------------------------------------------------------------------
# the three resolution directions
# ---------------------------------------------------------------------------


def test_outs_matching_declared_equals_a_tracked_out(tmp_path: Path) -> None:
    """Direction 1, over both out kinds."""
    _pointer(tmp_path, "data/final/a.parquet")
    _pipeline(tmp_path, {"build": {"outs": ["data/staged/b.csv"]}})

    assert _targets(tmp_path, "data/final/a.parquet") == ["data/final/a.parquet"]
    assert _targets(tmp_path, "data/staged/b.csv") == ["data/staged/b.csv"]


def test_outs_matching_declared_under_a_tracked_directory_out(tmp_path: Path) -> None:
    """Direction 2: a declared subpath resolves to its ENCLOSING directory out.

    The expansion is therefore wider than the declared path — pulling it
    delivers the subpath's siblings too. Correct for this contract (it returns
    OUTS, and the out is the directory), but a caller must not report
    "delivered exactly what you asked for" off the back of it.
    """
    _pointer(tmp_path, "data/parts", is_dir=True)

    assert _targets(tmp_path, "data/parts/p1.csv") == ["data/parts"]


@pytest.mark.parametrize(
    "shape",
    ["per-file-pointers", "foreach-lock-outs", "mixed", "wdir-anchored"],
)
def test_outs_matching_directory_over_per_file_outs(tmp_path: Path, shape: str) -> None:
    """**Direction 3 — issue04's must-pass case**, over four live shapes.

    A directory declared over per-file outs is the ordinary lab shape, and a
    two-direction predicate rejects it: `_is_tracked('data/final', …)` is
    False while DVC tracks everything beneath it. The `mixed` row is the one
    that exposed the stamp defect — a prefix holding BOTH a lock out and a
    pointer, which an either/or "lock outs, else pointers" matcher fails.

    Mutation: drop the `path_covers(declared_rel, rel)` term in
    `outs_matching` -> all four rows return [] and this reddens.
    """
    if shape == "per-file-pointers":
        _pointer(tmp_path, "data/final/a.parquet")
        _pointer(tmp_path, "data/final/b.parquet")
        declared, expect = "data/final/", ["data/final/a.parquet", "data/final/b.parquet"]
    elif shape == "foreach-lock-outs":
        _pipeline(tmp_path, {
            "hhi@t1": {"outs": ["data/final/hhi/t1.csv"]},
            "hhi@t2": {"outs": ["data/final/hhi/t2.csv"]},
        })
        declared, expect = "data/final/hhi/", ["data/final/hhi/t1.csv", "data/final/hhi/t2.csv"]
    elif shape == "mixed":
        _pointer(tmp_path, "data/final/ptr.csv")
        _pipeline(tmp_path, {"lockstage": {"outs": ["data/final/lock.csv"]}})
        declared, expect = "data/final/", ["data/final/lock.csv", "data/final/ptr.csv"]
    else:  # wdir-anchored
        _pipeline(tmp_path, {"wd": {"wdir": "code", "outs": ["out/p.csv"]}})
        declared, expect = "code/out/", ["code/out/p.csv"]

    assert _targets(tmp_path, declared) == expect


def test_outs_matching_is_casefolded(tmp_path: Path) -> None:
    """On a case-insensitive filesystem `data/FINAL/A.parquet` IS the tracked
    `data/final/a.parquet`, so a case-sensitive compare would miss it — the
    same reason `_cache_ops._is_tracked` casefolds (its docstring states it).

    Mutation: drop `.casefold()` in `path_covers` -> this reddens, and so does
    `tests/test_cache_ops.py::test_is_tracked_is_case_insensitive`.
    """
    _pointer(tmp_path, "data/final/a.parquet")

    assert _targets(tmp_path, "data/FINAL/A.parquet") == ["data/final/a.parquet"]
    assert _targets(tmp_path, "data/FINAL/") == ["data/final/a.parquet"]


def test_outs_matching_normalizes_a_lock_out_through_wdir(tmp_path: Path) -> None:
    """A lock out is recorded relative to its stage's `wdir`, so it is
    addressable at `code/out/p.csv` and NOT at the lock's own `out/p.csv`.

    Covers the plain, foreach-under-`do:`, and climbing-above-the-wdir shapes
    in one graph.

    Mutation: swap `workspace_path_for(project_path, out)` for
    `project_path / out.path` -> the pointer row of
    `test_outs_matching_stamps_the_pull_target_on_every_out` reddens (a
    pointer out's `path` is a bare basename).
    """
    _pipeline(tmp_path, {
        "wd": {"wdir": "code", "outs": ["out/p.csv"]},
        "fan@a": {"wdir": "code", "outs": ["out/a.csv"]},
        "climb@x": {"wdir": "code", "outs": ["../data/final/x.csv"]},
    })

    assert _targets(tmp_path, "code/out/") == ["code/out/a.csv", "code/out/p.csv"]
    assert _targets(tmp_path, "out/") == []          # the lock's own spelling is NOT a target
    assert _targets(tmp_path, "data/final/") == ["data/final/x.csv"]


@pytest.mark.parametrize(
    "declared,expect_match",
    [
        ("data/final/", True),
        ("./data/final/", True),
        ("data\\final", True),
        (".\\data\\final\\", True),
        ("data/final", True),
        # Known-bad spellings. Both fail CLOSED, which is the only direction
        # that matters here -- over-matching would turn a selector into a
        # whole-repo download. `normalize_target` has three production callers
        # outside this slice, so it is not changed here; the rooted-path escape
        # remains a known, unfixed gap.
        (".//data/final", False),   # -> '/data/final', a ROOTED path
        ("data//final/", False),    # -> 'data//final', doubled separator
    ],
    ids=["trailing", "dot-slash", "backslash", "win-full", "bare", "double-dot-slash", "double-sep"],
)
def test_outs_matching_normalizes_declared_spellings(
    tmp_path: Path, declared: str, expect_match: bool,
) -> None:
    """One spelling normalizer (`normalize_target`), called on `declared`
    rather than re-derived here."""
    _pointer(tmp_path, "data/final/a.parquet")

    got = _targets(tmp_path, declared)
    assert got == (["data/final/a.parquet"] if expect_match else [])


@pytest.mark.parametrize("declared", ["data/nothing/", "data/final/a.parquet2", "", "/"])
def test_outs_matching_unmatched_prefix_returns_empty(tmp_path: Path, declared: str) -> None:
    """The negative. `data/final/a.parquet2` is a STRING prefix of nothing
    tracked but not a PATH prefix, and an empty declared must never expand to
    the whole repo — `dvc pull ''` means every out, at exit 0.
    """
    _pointer(tmp_path, "data/final/a.parquet")

    assert outs_matching(tmp_path, declared, "storage") == []


def test_outs_matching_stamps_the_pull_target_on_every_out(tmp_path: Path) -> None:
    """Every returned out carries a NON-EMPTY `target` equal to its
    project-relative workspace path — pointer outs included.

    `parse_dvc_outs` hard-codes `target=""`; only
    `classify_targets` stamps it. So a resolver that FILTERS `_all_dvc_outs`
    hands `dvc pull` an empty string, and `dvc pull ''` does not fail — it
    pulls the whole repo at exit 0, turning a selector into a silent
    full-product download reported as success.

    The spelling is project-relative for BOTH kinds, never `X.dvc` for
    pointers: a mixed argv trips dvc 3.67.1's `index_from_targets` defect,
    which is why
    `data_ops._checkout_grouped` already keeps every argv homogeneous.

    Mutation: return `out` instead of `dataclasses.replace(out, target=rel)`
    -> the pointer rows come back `target=''` and this reddens.
    """
    _pointer(tmp_path, "data/final/a.parquet")
    _pipeline(tmp_path, {"fan@t1": {"outs": ["data/final/hhi/t1.csv"]}})

    outs = outs_matching(tmp_path, "data/final/", "storage")

    assert len(outs) == 2
    assert all(o.target for o in outs), [o.target for o in outs]
    assert sorted(o.target for o in outs) == [
        "data/final/a.parquet", "data/final/hhi/t1.csv",
    ]
    # Not the .dvc spelling, and not the pointer-relative basename.
    assert not any(o.target.endswith(".dvc") for o in outs)


def _mintd_imports(path: Path) -> set[str]:
    """Every mintd module a source file imports, at the top or inside a function."""
    found = set()
    for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(n, ast.ImportFrom):
            name = f"mintd.{n.module or ''}".rstrip(".") if n.level else (n.module or "")
            if name.split(".")[0] == "mintd":
                found.add(name)
        elif isinstance(n, ast.Import):
            found |= {a.name for a in n.names if a.name.split(".")[0] == "mintd"}
    return found


def test_dvc_state_has_no_import_cycle() -> None:
    """`_dvc_state` imports no mintd module but the leaf `mintd.errors`, which imports none
    but `_registry_git_ops` inside `unreachable_repo_hint` (GitHub's hint), so any module may
    import `_dvc_state` without a cycle. It reads the source because an import inside a
    function never runs at import time.

    Mutations: add `from ._fast_sync_ops import FastSyncOps` anywhere in `_dvc_state`, at the
    top or inside a function -> red; add a mintd import to `mintd.errors` -> red.
    """
    import mintd._dvc_state as ds
    import mintd.errors as errors

    assert _mintd_imports(Path(ds.__file__)) <= {"mintd.errors"}
    assert _mintd_imports(Path(errors.__file__)) <= {"mintd._registry_git_ops"}


def test_dvc_state_names_are_imported_from_dvc_state() -> None:
    """No module imports a `_dvc_state` name through `_fast_sync_ops`, which only uses them.
    ruff, mypy (implicit re-export) and pytest all pass such an import, so this is the guard.

    Mutation: change `tests/test_pin_repair.py`'s import to `from mintd._fast_sync_ops import
    cache_path_for` -> red, naming file:line.
    """
    import mintd._dvc_state as ds

    root = Path(__file__).resolve().parents[1]
    body = ast.parse(Path(ds.__file__).read_text(encoding="utf-8")).body
    own = {n.name for n in body if isinstance(n, (ast.FunctionDef, ast.ClassDef))} | {
        t.id for n in body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
    bad = [
        f"{p.relative_to(root)}:{n.lineno} {a.name}"
        for p in [*(root / "src").rglob("*.py"), *(root / "tests").rglob("*.py")]
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8")))
        if isinstance(n, ast.ImportFrom) and (n.module or "").endswith("_fast_sync_ops")
        for a in n.names if a.name in own
    ]
    assert bad == []


# ---------------------------------------------------------------------------
# `delivery` — would `mintd data import <declared>` land bytes?
#
# Still the pure tier: real pointer files, no `.dvc/config` (the CALLER reads
# the version_aware flag and passes it), no doubles. The shared writers come
# from `tests/_dvc_fixtures.py` because the gate, CLI and publish tests author
# the same shapes.
# ---------------------------------------------------------------------------


def _dir_pointer(project: Path, *, version_id: str | None) -> None:
    write_pointer(project, "data/final", is_dir=True, version_id=version_id)


def _two_pointers(project: Path, *, b_version_id: str | None) -> None:
    write_pointer(project, "data/final/a.csv")
    write_pointer(project, "data/final/b.csv", version_id=b_version_id)


# (id, setup, declared, version_aware, expected state)
_DELIVERY_ROWS = [
    ("untracked-va", lambda p: write_pointer(p, "data/raw.csv"), "data/final/", True, "untracked"),
    ("untracked-md5", lambda p: write_pointer(p, "data/raw.csv"), "data/final/", False, "untracked"),
    ("not-pullable-cache-false-va", lambda p: write_pipeline(p, "data/final/x.csv", cache=False),
     "data/final/x.csv", True, "not_pullable"),
    ("not-pullable-cache-false-md5", lambda p: write_pipeline(p, "data/final/x.csv", cache=False),
     "data/final/x.csv", False, "not_pullable"),
    ("not-pullable-import", lambda p: write_pointer(p, "data/final", is_dir=True, imported=True),
     "data/final/", True, "not_pullable"),
    ("unpinned-dir-no-files-va", lambda p: _dir_pointer(p, version_id=None), "data/final/", True, "unpinned"),
    ("dir-no-files-on-md5-remote", lambda p: _dir_pointer(p, version_id=None), "data/final/", False, "pinned"),
    ("dir-pinned", lambda p: _dir_pointer(p, version_id="v-1"), "data/final/", True, "pinned"),
    ("partial-per-file-pointers", lambda p: _two_pointers(p, b_version_id=None), "data/final/", True, "partial"),
    ("per-file-pointers-on-md5-remote", lambda p: _two_pointers(p, b_version_id=None), "data/final/", False, "pinned"),
    ("pinned-per-file-pointers", lambda p: _two_pointers(p, b_version_id="v-2"), "data/final/", True, "pinned"),
    ("missing-from-manifest-va", lambda p: write_pointer(p, "data/final", files={"a.csv": "v-1"}),
     "data/final/b.csv", True, "missing_from_manifest"),
    ("missing-from-manifest-md5", lambda p: write_pointer(p, "data/final", files={"a.csv": "v-1"}),
     "data/final/b.csv", False, "missing_from_manifest"),
    ("files-subpath-pinned", lambda p: write_pointer(p, "data/final", files={"a.csv": "v-1"}),
     "data/final/a.csv", True, "pinned"),
    ("files-subpath-unpinned-va", lambda p: write_pointer(p, "data/final", files={"a.csv": None}),
     "data/final/a.csv", True, "unpinned"),
    ("files-subpath-unpinned-md5", lambda p: write_pointer(p, "data/final", files={"a.csv": None}),
     "data/final/a.csv", False, "pinned"),
    ("via-parent-pinned-dir", lambda p: _dir_pointer(p, version_id="v-1"), "data/final/x.csv", True, "via_parent"),
    ("via-parent-unpinned-dir-va", lambda p: _dir_pointer(p, version_id=None), "data/final/x.csv", True, "unpinned"),
    ("via-parent-unpinned-dir-md5", lambda p: _dir_pointer(p, version_id=None), "data/final/x.csv", False, "via_parent"),
    ("via-parent-cache-false-lock-dir", lambda p: write_pipeline(p, "data/final", cache=False),
     "data/final/x.csv", True, "not_pullable"),
    ("empty-dir-files-format", lambda p: write_pointer(p, "data/final", files={}), "data/final/", True, "pinned"),
    ("empty-dir-md5", lambda p: write_pointer(p, "data/final", is_dir=True, version_id=None, md5=EMPTY_DIR_MD5[:-4]),
     "data/final/", True, "pinned"),
    # a files-format parent dvc never pushes: its manifest says nothing about delivery
    ("via-parent-import-files-parent", lambda p: write_pointer(p, "data/final", files={"x.csv": "v-1"}, imported=True),
     "data/final/x.csv", True, "not_pullable"),
    ("via-parent-cache-false-files-lock", lambda p: write_pipeline(p, "data/final", cache=False, files={"x.csv": "v-1"}),
     "data/final/x.csv", True, "not_pullable"),
    # a never-pushed out BESIDE pullable siblings is not part of the promise:
    # a pipeline's uncached metric commonly lives under data/final/
    ("mixed-cache-false-sibling-va", lambda p: (write_pointer(p, "data/final/a.csv"),
                                                write_pipeline(p, "data/final/b.csv", cache=False)),
     "data/final/", True, "pinned"),
    ("mixed-cache-false-sibling-md5", lambda p: (write_pointer(p, "data/final/a.csv"),
                                                 write_pipeline(p, "data/final/b.csv", cache=False)),
     "data/final/", False, "pinned"),
    ("mixed-import-sibling", lambda p: (write_pointer(p, "data/final/a.csv"),
                                        write_pointer(p, "data/final/b.csv", imported=True)),
     "data/final/", True, "pinned"),
    # the matcher folds case; delivery must not, because the consumer's filesystem may not
    ("case-mismatch", lambda p: _dir_pointer(p, version_id="v-1"), "Data/Final/", True, "untracked"),
    ("case-mismatch-subpath", lambda p: _dir_pointer(p, version_id="v-1"), "Data/Final/x.csv", True, "untracked"),
    ("case-mismatch-files-subpath", lambda p: write_pointer(p, "data/final", files={"b.csv": "v-1"}),
     "data/final/B.csv", True, "missing_from_manifest"),
    # a parent known to hold nothing cannot be hiding the subpath
    ("via-parent-empty-dir-md5", lambda p: write_pointer(p, "data/final", is_dir=True, md5=EMPTY_DIR_MD5[:-4]),
     "data/final/x.csv", True, "missing_from_manifest"),
    ("via-parent-file-out", lambda p: write_pointer(p, "data/final"),
     "data/final/x.csv", True, "missing_from_manifest"),
]


@pytest.mark.parametrize("row", _DELIVERY_ROWS, ids=[r[0] for r in _DELIVERY_ROWS])
def test_delivery_case_table(tmp_path: Path, row) -> None:
    """One row per shape the fleet showed, times both remote layouts where
    the layout changes the answer.

    `version_aware` is load-bearing only for the pin arms: on an md5-layout
    remote plain `dvc pull` serves any pushed out, so a missing version ID is
    not a defect there (`*-md5` rows) — which is also why a local-directory
    remote never trips the gate. UNTRACKED, NOT-PULLABLE and
    MISSING-FROM-MANIFEST fire on either layout. A subpath under a `.dir` out
    inherits that out's coverage (`via-parent-*`): an unpinned parent cannot
    land anything beneath it, a pinned one is the offline ceiling. An out that
    pins ZERO files is a deliverable empty directory, not a defect.

    Mutations, one per arm: drop `version_aware and` -> every `*-md5` pin row
    reddens; drop the `use_cache` / `is_import` arms of `_never_pushed` -> the
    `not-pullable-*` rows; drop the `out_pins_no_files` arm -> `empty-dir-*`;
    drop the `if not inside` scan -> `missing-from-manifest-*`; return
    `via_parent` for every strict-ancestor match before the tally ->
    `via-parent-unpinned-dir-va` and `via-parent-cache-false-lock-dir`; drop
    the `_never_pushed` screen before the manifest scan ->
    `via-parent-*-files-*`; make `_never_pushed` return None -> the
    `not-pullable-*` rows; count never-pushed siblings as files -> the
    `mixed-*` rows; set `exact = matched` -> `case-*`.
    """
    _, setup, declared, version_aware, expected = row
    setup(tmp_path)

    verdict = delivery(tmp_path, declared, REMOTE, version_aware=version_aware)

    assert verdict.state == expected, verdict
    assert verdict.deliverable is (expected in ("pinned", "via_parent"))


def test_delivery_names_what_a_repair_needs(tmp_path: Path) -> None:
    """`tracked` (untracked) and `unpinned` (partial) are what a hint prints;
    a verdict that only carried the state would leave the producer guessing
    which file.

    Mutation: return `()` for `tracked` or stop collecting `unpinned` -> reddens.
    """
    write_pointer(tmp_path, "data/raw.csv")
    untracked = delivery(tmp_path, "data/final/", REMOTE, version_aware=True)
    assert untracked.state == "untracked"
    assert untracked.tracked == ("data/raw.csv",)

    _two_pointers(tmp_path, b_version_id=None)
    partial = delivery(tmp_path, "data/final/", REMOTE, version_aware=True)
    assert partial.state == "partial"
    assert partial.unpinned == ("data/final/b.csv",)
    assert "data/final/b.csv" in partial.detail

    write_pipeline(tmp_path, "data/final/c.csv", cache=False)
    alone = delivery(tmp_path, "data/final/c.csv", REMOTE, version_aware=True)
    assert alone.state == "not_pullable"
    assert alone.unpullable == ("data/final/c.csv",)


def test_outs_matching_uses_a_passed_out_list(tmp_path: Path) -> None:
    """A caller resolving many declared paths enumerates the workspace once
    and passes the list in; `outs=` must be what is searched, not a hint.

    Mutation: ignore the kwarg and call `_all_dvc_outs` anyway -> reddens.
    """
    write_pointer(tmp_path, "data/final/a.csv")

    assert outs_matching(tmp_path, "data/final/", REMOTE, outs=[]) == []
    assert [o.target for o in outs_matching(tmp_path, "data/final/", REMOTE)] == ["data/final/a.csv"]


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need a privilege on Windows")
@pytest.mark.parametrize("tracked_by", ["pointer", "lock"])
def test_delivery_keeps_a_symlinked_checkout_on_its_workspace_path(tmp_path: Path, tracked_by: str) -> None:
    """When reflinks and hardlinks are unavailable (a cache on another
    filesystem), dvc checks a file out as a symlink into `.dvc/cache/`.
    Resolving that link made the out look untracked -- or vanish, with an
    external cache -- so a delivered product failed `check`, `release` and
    `register`. Workspace paths are lexical now.

    Mutation: resolve the path in `_workspace_rel` (pointer) or in
    `parse_dvc_lock_outs` (lock) -> the matching row reddens.
    """
    if tracked_by == "pointer":
        write_pointer(tmp_path, "data/final/x.parquet")
    else:
        write_pipeline(tmp_path, "data/final/x.parquet", version_id="v-1")
    blob = tmp_path / ".dvc" / "cache" / "files" / "md5" / "aa" / ("a" * 30)
    blob.parent.mkdir(parents=True)
    blob.write_bytes(b"x")
    (tmp_path / "data" / "final").mkdir(parents=True, exist_ok=True)
    os.symlink(blob, tmp_path / "data" / "final" / "x.parquet")

    verdict = delivery(tmp_path, "data/final/x.parquet", REMOTE, version_aware=True)

    assert verdict.state == "pinned", verdict


# ---------------------------------------------------------------------------
# push_targets: what `data push` hands dvc
# ---------------------------------------------------------------------------


_FAN_YAML = (
    "stages:\n"
    "  build:\n    cmd: run\n    outs:\n    - data/out.csv\n"
    "  fan:\n    foreach: [a]\n    do:\n      cmd: run\n      outs:\n      - data/fan/${item}.csv\n"
)
_FAN_LOCK = (
    "schema: '2.0'\nstages:\n"
    "  build:\n    cmd: run\n    outs:\n    - path: data/out.csv\n      md5: " + "b" * 32 + "\n      size: 12\n"
    "  fan@a:\n    cmd: run\n    outs:\n    - path: data/fan/a.csv\n      md5: " + "b" * 32 + "\n      size: 12\n"
)


@pytest.fixture
def tracked(tmp_path: Path) -> Path:
    """A folder pointer, two per-file pointers, a stage out and a foreach out."""
    write_pointer(tmp_path, "data/final", is_dir=True)
    write_pointer(tmp_path, "data/per/a.csv")
    write_pointer(tmp_path, "data/per/b.csv")
    (tmp_path / "dvc.yaml").write_text(_FAN_YAML)
    (tmp_path / "dvc.lock").write_text(_FAN_LOCK)
    (tmp_path / "code").mkdir()
    return tmp_path


@pytest.mark.parametrize(
    "cwd, target, groups",
    [
        (".", "data/final/x.csv", [["data/final.dvc"]]),
        (".", "data/out.csv", [["dvc.yaml:build"]]),
        (".", "data/fan/a.csv", [["dvc.yaml:fan@a"]]),
        (".", "data/per", [["data/per/a.csv.dvc", "data/per/b.csv.dvc"]]),
        (".", "data", [
            ["data/final.dvc", "data/per/a.csv.dvc", "data/per/b.csv.dvc"],
            ["dvc.yaml:build", "dvc.yaml:fan@a"],
        ]),
        (".", "untracked.csv", [["untracked.csv"]]),
        (".", "data/typed.dvc", [["data/typed.dvc"]]),
        ("code", "../data/final/x.csv", [["data/final.dvc"]]),
        ("code", "nothing.csv", [["code/nothing.csv"]]),
    ],
    ids=[
        "file-in-a-folder-out", "lock-out", "foreach-out", "folder-of-pointers",
        "folder-of-everything", "untracked-passes-through", "typed-dvc-kept",
        "from-a-subdirectory", "unmatched-from-a-subdirectory",
    ],
)
def test_push_targets_push_whole_outputs_in_unmixed_groups(
    tracked: Path, cwd: str, target: str, groups: list[list[str]]
) -> None:
    """Every tracked target becomes the `.dvc` file or `dvc.yaml:<stage>` key
    of each out it reaches, spelled from the root; the rest pass through; an
    argv never mixes kinds. Mutation: push the target as typed -> the first
    five rows go red."""
    got, selection = push_targets(tracked, [target], REMOTE, cwd=tracked / cwd)
    assert sorted(map(sorted, got)) == sorted(map(sorted, groups))
    assert selection == frozenset(t for g in groups for t in g if t.endswith(".dvc") or t.startswith("dvc.yaml:"))


@pytest.mark.parametrize(
    "target, groups",
    [
        ("build", [["code/dvc.yaml:build"]]),
        ("dvc.yaml:build", [["code/dvc.yaml:build"]]),
        ("out.csv", [["code/out.csv"]]),
    ],
    ids=["bare-stage-name", "file-and-stage", "output-missing-from-disk"],
)
def test_push_targets_from_a_subdirectory_pipeline(tmp_path: Path, target: str, groups: list[list[str]]) -> None:
    """dvc runs from the root, so a stage name typed beside `code/dvc.yaml`
    needs the file named; anything else re-spelled from the root already
    resolves there. Mutation: pass the bare name through -> `code/build`,
    red; rewrite every unmatched name -> the other two rows red."""
    (tmp_path / "code").mkdir()
    (tmp_path / "code" / "dvc.yaml").write_text("stages:\n  build:\n    cmd: run\n    outs:\n    - out.csv\n")
    got, _ = push_targets(tmp_path, [target], REMOTE, cwd=tmp_path / "code")
    assert got == groups


def test_push_targets_passes_a_target_on_another_drive_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows' relpath raises for a path on another drive; that target is
    outside the project, so dvc gets it as typed rather than a traceback.
    Mutation: drop the ValueError arm -> raises, red."""
    def other_drive(path, start=None):
        raise ValueError("path is on mount 'D:', start on mount 'C:'")

    monkeypatch.setattr(os.path, "relpath", other_drive)
    groups, selection = push_targets(tmp_path, ["x.csv"], REMOTE, cwd=tmp_path)
    assert groups == [[os.path.normpath(tmp_path / "x.csv")]] and selection == frozenset()


def test_pull_check_and_push_all_skip_a_pointer_gitignore_excludes(tmp_path: Path) -> None:
    """A force-added pointer in a folder `.gitignore` excludes is one DVC never
    reads, so check doesn't read it, a folder push target doesn't reach it and
    pull-all doesn't fetch it. One is unparseable, so check reading it at all
    would show; the other parses, so a push target or pull-all reaching it
    would show.

    Mutation: drop the .gitignore filter in `discover_all_outs` -> check
    reports the unreadable pointer, push_targets parses or includes it and
    pull-all targets it, red."""
    from mintd.check import check_project
    from mintd.data_ops import data_pull
    from tests._dvc_fixtures import stage_dvc_project
    from tests._fakes.dvc_ops import _FakeDvcOps
    from tests._fakes.fast_sync_ops import _FakeFastSyncOps
    from tests._harness.git import _git

    _git(["init", "-q", "-b", "main"], cwd=tmp_path)
    stage_dvc_project(tmp_path)
    write_pointer(tmp_path, "data/final", files={"a.csv": "v-1"})
    (tmp_path / "data" / "ext" / "vendor").mkdir(parents=True)
    (tmp_path / "data" / "ext" / ".gitignore").write_text("vendor\n")
    (tmp_path / "data" / "ext" / "vendor" / "z.csv.dvc").write_text("<<<<<<< HEAD\nouts: []\n=======\n")
    write_pointer(tmp_path, "data/ext/vendor/ok.csv", files=None)  # parseable: push would target it
    _git(["add", "-A"], cwd=tmp_path)
    _git(["add", "-f", "data/ext/vendor/z.csv.dvc", "data/ext/vendor/ok.csv.dvc"], cwd=tmp_path)
    _git(["commit", "-q", "-m", "x"], cwd=tmp_path)

    findings = check_project(tmp_path)
    assert [f for f in findings if "ext/vendor" in f.message or "ext/vendor" in str(f.source or "")] == []
    assert push_targets(tmp_path, ["data"], REMOTE, cwd=tmp_path)[0] == [["data/final.dvc"]]
    fast = _FakeFastSyncOps()
    data_pull(tmp_path, dvc_ops=_FakeDvcOps(), fast_sync_ops=fast)
    assert fast.calls[0].targets == ["data/final.dvc"]


def test_a_project_reached_through_a_link_finds_its_pointers(tmp_path: Path) -> None:
    """On macOS the temp folder is under `/var`, a link to `/private/var`. git's
    library opens the repository at its resolved path, so a pointer asked about
    by its `/var/...` path reads as `../../var/...` from there, and the scaffold's
    `.gitignore`, which ignores `var/`, ignored every pointer: `check` called each
    declared output untracked. A link named `var` stands in for `/var` here, on
    any OS.

    Mutations: walk the project as spelled, not resolved -> the pointer reads as
    ignored and isn't found, red; resolve only the folder above the project and
    keep its own name -> a project that is itself a link named `var` loses its
    pointer, red."""
    from mintd._dvc_state import discover_all_outs
    from tests._harness.git import _git

    real = tmp_path / "private" / "proj"
    real.mkdir(parents=True)
    _git(["init", "-q", "-b", "main"], cwd=real)
    (real / ".gitignore").write_text("var/\n")  # as the scaffold's does
    write_pointer(real, "data/final", files={"a.csv": "v-1"})
    try:
        (tmp_path / "var").symlink_to(tmp_path / "private", target_is_directory=True)
        (tmp_path / "linked").mkdir()
        (tmp_path / "linked" / "var").symlink_to(real, target_is_directory=True)  # the project itself
    except OSError as exc:  # Windows without the privilege to make links
        pytest.skip(f"can't make a link here: {exc}")
    assert discover_all_outs(real) == ["data/final.dvc"]
    assert discover_all_outs(tmp_path / "var" / "proj") == ["data/final.dvc"]
    assert discover_all_outs(tmp_path / "linked" / "var") == ["data/final.dvc"]


def test_lock_outs_carry_their_stage(tracked: Path) -> None:
    from mintd._dvc_state import parse_dvc_lock_outs
    assert {o.target: o.stage for o in parse_dvc_lock_outs(tracked, REMOTE)} == {
        "data/out.csv": "build", "data/fan/a.csv": "fan@a",
    }


# ---------------------------------------------------------------------------
# judge_pointers: may `data push` commit these pointer files?
# ---------------------------------------------------------------------------

_XY = [DvcFileEntry("a" * 32, "x.csv"), DvcFileEntry("a" * 32, "y.csv")]


def _folder_project(tmp_path: Path, *, version_aware: bool = True, workspace: bool = True) -> tuple[Path, str]:
    """`.dvc/config`, the x/y tree saved in the cache, the folder on disk, and
    the HEAD text of `data/final.dvc` (a `.dir` pointer to that tree)."""
    write_dvc_config(tmp_path, version_aware=version_aware)
    tree = ensure_dir_manifest(tmp_path / ".dvc" / "cache", _XY)
    if workspace:
        (tmp_path / "data" / "final").mkdir(parents=True)
        for e in _XY:
            (tmp_path / "data" / "final" / e.relpath).write_text("x\n")
    head = write_pointer(tmp_path, "data/final", is_dir=True, md5=tree.removesuffix(".dir"), version_id=None).read_text()
    return tmp_path, head


def _judge(root: Path, pointers: list[str], head: dict, *, version_aware: bool = True, selection=None):
    return judge_pointers(
        root, pointers, head=head, remote_name=REMOTE, version_aware=version_aware, selection=selection,
    )


def test_another_remotes_refused_flag_leaves_the_default_version_aware(tmp_path: Path) -> None:
    """`other` has `version_aware = yes` in .dvc/config, fixed in config.local: dvc
    accepts it on this machine. The storage check reports a clone's refusal, but the
    default remote stays version-aware, so a pointer with no S3 version ID is still
    kept from being committed.

    Mutation: read the default as not version-aware when another remote is refused ->
    the pointer passes, red."""
    from mintd._storage_state import inspect_storage

    root, head = _folder_project(tmp_path)  # a version-aware default
    write_pointer(root, "data/final", files={"x.csv": "v-1", "y.csv": None})  # one file with no version ID
    cfg = root / ".dvc" / "config"
    cfg.write_text(cfg.read_text() + '[remote "other"]\n    url = s3://b/o\n    version_aware = yes\n')
    (root / ".dvc" / "config.local").write_text('[remote "other"]\n    version_aware = true\n')
    storage = inspect_storage(root)
    assert storage.dvc_refused is not None and storage.dvc_refused.remote == "other"
    assert storage.dvc_version_aware is True
    assert _judge(root, ["data/final.dvc"], {"data/final.dvc": head}, version_aware=storage.dvc_version_aware).blocked


def test_judge_passes_a_folder_pinned_whole(tmp_path: Path) -> None:
    root, head = _folder_project(tmp_path)
    write_pointer(root, "data/final", files={"x.csv": "v-1", "y.csv": "v-2"})
    assert _judge(root, ["data/final.dvc"], {"data/final.dvc": head}) == PointerJudgement()


def test_judge_blocks_a_pointer_without_version_ids(tmp_path: Path) -> None:
    """Mutation: drop the delivery check -> passes, red."""
    root, head = _folder_project(tmp_path)
    write_pointer(root, "data/final", files={"x.csv": "v-1", "y.csv": None})
    j = _judge(root, ["data/final.dvc"], {"data/final.dvc": head})
    assert len(j.blocked) == 1 and j.blocked[0].startswith("data/final.dvc: data/final (")


def test_judge_blocks_a_cut_down_folder_listing(tmp_path: Path) -> None:
    """The list a one-file push leaves names a tree the cache never held.
    Mutation: drop the tree check -> passes, red."""
    root, head = _folder_project(tmp_path)
    write_pointer(root, "data/final", files={"x.csv": "v-1"})
    (j,) = _judge(root, ["data/final.dvc"], {"data/final.dvc": head}).blocked
    assert "lists 1 file(s), a tree DVC never saved" in j


@pytest.mark.parametrize(
    "committed, where", [(True, "the last commit's pointer"), (False, "the folder on disk")],
    ids=["against-head", "against-the-folder"],
)
def test_judge_blocks_an_emptied_folder(tmp_path: Path, committed: bool, where: str) -> None:
    """Against HEAD with the folder gone from disk too (a `dvc checkout` of
    the emptied pointer), so each check is the only one that can block.
    Mutation: drop either half of the empty-listing check -> its row passes, red."""
    root, head = _folder_project(tmp_path, workspace=not committed)
    write_pointer(root, "data/final", files={})
    (j,) = _judge(root, ["data/final.dvc"], {"data/final.dvc": head if committed else None}).blocked
    assert f"lists no files, but {where}" in j


def test_judge_passes_a_folder_empty_at_head_and_on_disk(tmp_path: Path) -> None:
    root, _ = _folder_project(tmp_path, workspace=False)
    write_pointer(root, "data/final", files={})
    assert _judge(root, ["data/final.dvc"], {"data/final.dvc": None}) == PointerJudgement()


def test_judge_names_the_lock_stage(tmp_path: Path) -> None:
    write_dvc_config(tmp_path)
    write_pipeline(tmp_path, "data/out.csv")
    (j,) = _judge(tmp_path, ["dvc.lock"], {"dvc.lock": None}).blocked
    assert j.startswith("dvc.lock stage 'build': data/out.csv (")


def test_judge_skips_an_unchanged_out_of_a_changed_stage(tmp_path: Path) -> None:
    """A commit that does not change an out does not change what importers
    get from it. Mutation: judge every out of a changed stage -> blocked."""
    write_dvc_config(tmp_path)
    (tmp_path / "dvc.yaml").write_text("stages:\n  s:\n    cmd: run\n    outs:\n    - data/a.csv\n    - data/b.csv\n")
    lock = (
        "schema: '2.0'\nstages:\n  s:\n    cmd: {cmd}\n    outs:\n"
        "    - path: data/a.csv\n      md5: " + "b" * 32 + "\n      size: 12\n{a_cloud}"
        "    - path: data/b.csv\n      md5: " + "b" * 32 + "\n      size: 12\n"
    )
    head = lock.format(cmd="run", a_cloud="")
    (tmp_path / "dvc.lock").write_text(
        lock.format(cmd="run2", a_cloud=f"      cloud:\n        {REMOTE}:\n          version_id: v-1\n")
    )
    assert _judge(tmp_path, ["dvc.lock"], {"dvc.lock": head}) == PointerJudgement()


def test_judge_blocks_a_dvc_out_with_no_hash(tmp_path: Path) -> None:
    write_dvc_config(tmp_path)
    (tmp_path / "x.csv.dvc").write_text("outs:\n- path: x.csv\n")
    (j,) = _judge(tmp_path, ["x.csv.dvc"], {"x.csv.dvc": None}).blocked
    assert j == "x.csv.dvc is cut short or damaged: x.csv records no hash"


@pytest.mark.parametrize("pointer, text", [
    ("bad.dvc", "outs: [\n"),
    ("bad.dvc", "outs:\n- path: x\n  hash: md5\n  files:\n"),
    ("dvc.lock", "schema: '2.0'\nstages:\n  build:\n"),
], ids=["not-yaml", "files-null", "lock-stage-null"])
def test_judge_blocks_a_pointer_cut_short(tmp_path: Path, pointer: str, text: str) -> None:
    """A changed pointer that isn't whole is never committed: blocked, not
    left with a soft note, by the rule every reader applies.

    Mutation: catch `PointerCutShort` as a soft note again -> red.
    """
    write_dvc_config(tmp_path)
    (tmp_path / pointer).write_text(text)
    (j,) = _judge(tmp_path, [pointer], {pointer: None}).blocked
    assert j.startswith(f"{pointer} is cut short or damaged: ")


@pytest.mark.parametrize(
    "build, pointer, reason",
    [
        (lambda r: None, "gone.dvc", "gone.dvc was deleted"),
        (lambda r: write_pointer(r, "data/imp", imported=True), "data/imp.dvc", "is a dvc import"),
        (lambda r: (r / "url.csv.dvc").write_text(
            f"deps:\n- path: s3://elsewhere/url.csv\nouts:\n- path: url.csv\n  md5: {'a' * 32}\n"),
         "url.csv.dvc", "is a dvc import"),
        (lambda r: ((r / "sub").mkdir(), (r / "sub" / "out.dvc").write_text(
            f"outs:\n- path: ../../outside.csv\n  md5: {'a' * 32}\n")),
         "sub/out.dvc", "records an output outside the project"),
        (lambda r: ((r / "sub").mkdir(), (r / "sub" / "dvc.lock").write_text("stages: {}\n")),
         "sub/dvc.lock", "not the project's root dvc.lock"),
        (lambda r: ((r / "dvc.yaml").write_text("stages:\n  other:\n    cmd: run\n"),
                    (r / "dvc.lock").write_text("schema: '2.0'\nstages:\n  gone:\n    cmd: run\n    outs:\n"
                                                "    - path: data/g.csv\n      md5: " + "b" * 32 + "\n")),
         "dvc.lock", "dvc.lock stage 'gone' has outs mintd cannot resolve"),
    ],
    ids=["deleted", "dvc-import", "import-url", "escaped-out", "nested-lock", "orphan-stage"],
)
def test_judge_leaves_what_it_cannot_judge(tmp_path: Path, build, pointer: str, reason: str) -> None:
    write_dvc_config(tmp_path)
    build(tmp_path)
    j = _judge(tmp_path, [pointer], {pointer: None})
    assert not j.blocked and any(reason in r for r in j.not_committed), j


def test_judge_skips_a_lock_stage_the_commit_does_not_change(tmp_path: Path) -> None:
    """On an md5 remote, a targeted push of stage a commits dvc.lock with stage
    b unchanged in it. Mutation: judge unchanged stages too -> b is left as
    'not uploaded by this push', red."""
    write_dvc_config(tmp_path, version_aware=False)
    (tmp_path / "dvc.yaml").write_text(
        "stages:\n  a:\n    cmd: run\n    outs:\n    - data/a.csv\n  b:\n    cmd: run\n    outs:\n    - data/b.csv\n"
    )
    lock = (
        "schema: '2.0'\nstages:\n  a:\n    cmd: run\n    outs:\n    - path: data/a.csv\n      md5: {a}\n      size: 12\n"
        "  b:\n    cmd: run\n    outs:\n    - path: data/b.csv\n      md5: " + "b" * 32 + "\n      size: 12\n"
    )
    (tmp_path / "dvc.lock").write_text(lock.format(a="c" * 32))  # `dvc repro a`
    j = _judge(tmp_path, ["dvc.lock"], {"dvc.lock": lock.format(a="b" * 32)}, version_aware=False,
               selection=frozenset({"dvc.yaml:a"}))
    assert j == PointerJudgement()


def test_judge_on_an_md5_remote_leaves_a_pointer_this_push_did_not_upload(tmp_path: Path) -> None:
    """Mutation: drop the selection check -> passes, red."""
    root, head = _folder_project(tmp_path, version_aware=False)
    write_pointer(root, "data/other", md5="c" * 32, version_id=None)
    j = _judge(root, ["data/other.dvc"], {"data/other.dvc": None}, version_aware=False,
               selection=frozenset({"data/final.dvc"}))
    assert j.not_committed and "data/other.dvc reached S3" in j.not_committed[0]


def test_judge_without_a_cache_leaves_the_folder(tmp_path: Path) -> None:
    root, head = _folder_project(tmp_path)
    write_pointer(root, "data/final", files={"x.csv": "v-1", "y.csv": "v-2"})
    shutil.rmtree(root / ".dvc" / "cache")
    j = _judge(root, ["data/final.dvc"], {"data/final.dvc": head})
    assert not j.blocked and "no local DVC cache" in j.not_committed[0]


@pytest.mark.parametrize("where", ["config-local", "dvc2-layout"])
def test_judge_finds_the_tree_where_dvc_keeps_it(tmp_path: Path, where: str) -> None:
    root, head = _folder_project(tmp_path)
    write_pointer(root, "data/final", files={"x.csv": "v-1", "y.csv": "v-2"})
    tree = dir_manifest_md5(_XY)
    shutil.rmtree(root / ".dvc" / "cache")
    if where == "config-local":
        (root / ".dvc" / "config.local").write_text("[cache]\n    dir = ../elsewhere\n")
        ensure_dir_manifest(root / "elsewhere", _XY)
    else:
        (root / ".dvc" / "cache" / tree[:2]).mkdir(parents=True)
        (root / ".dvc" / "cache" / tree[:2] / tree[2:]).write_text("[]")
    assert _judge(root, ["data/final.dvc"], {"data/final.dvc": head}) == PointerJudgement()


@pytest.mark.parametrize("shape", ["lock-cache-false", "lock-cache-false-folder", "dvc-push-false"])
def test_judge_exempts_outs_dvc_never_pushes(tmp_path: Path, shape: str) -> None:
    """A folder dvc never caches has no tree in the cache to check.
    Mutation: drop the exemption -> the folder row is left or blocked, red."""
    write_dvc_config(tmp_path)
    if shape == "lock-cache-false":
        write_pipeline(tmp_path, "data/metrics.json", cache=False)
        pointer = "dvc.lock"
    elif shape == "lock-cache-false-folder":
        (tmp_path / "dvc.yaml").write_text("stages:\n  r:\n    cmd: run\n    outs:\n    - data/reports:\n        cache: false\n")
        (tmp_path / "dvc.lock").write_text(
            "schema: '2.0'\nstages:\n  r:\n    cmd: run\n    outs:\n    - path: data/reports\n"
            "      md5: " + "b" * 32 + ".dir\n      size: 12\n      nfiles: 2\n"
        )
        pointer = "dvc.lock"
    else:
        (tmp_path / "x.csv.dvc").write_text(f"outs:\n- path: x.csv\n  md5: {'a' * 32}\n  push: false\n")
        pointer = "x.csv.dvc"
    assert _judge(tmp_path, [pointer], {pointer: None}) == PointerJudgement()


_A_OUT = "    outs:\n    - path: data/a.csv\n      hash: md5\n      md5: 0cc175b9c0f1b6a831c399e269772661\n      size: 1\n"


@pytest.mark.parametrize("dvc_yaml", [
    "stages:\n  build:\n    foreach: [a, b]\n    do:\n      cmd: run ${item}\n      outs:\n      - data/${item}.csv\n",
    "stages:\n  build:\n    matrix:\n      x: [a, b]\n    cmd: run ${item.x}\n    outs:\n    - data/${item.x}.csv\n",
], ids=["foreach", "matrix"])
def test_a_lock_entry_of_a_foreach_or_matrix_stage_is_checked_against_its_stage(tmp_path: Path, dvc_yaml: str) -> None:
    """A foreach or matrix stage `build` records one lock entry per item,
    `build@a`, `build@b`; a foreach stage declares its outs under `do:`.
    An entry cut before its outs is behind its stage; whole entries are not.

    Mutations: drop the `name@key` split -> both cases pass the cut lock,
    red; drop the `do:` unwrapping -> foreach passes it, red.
    """
    from mintd._dvc_state import stages_behind

    (tmp_path / "dvc.yaml").write_text(dvc_yaml)
    lock = "schema: '2.0'\nstages:\n  build@a:\n    cmd: run a\n" + _A_OUT + "  build@b:\n    cmd: run b\n"
    (tmp_path / "dvc.lock").write_text(lock)
    assert stages_behind(tmp_path, "dvc.lock", ["build@a", "build@b"]) == ["build@b"]
    (tmp_path / "dvc.lock").write_text(lock + _A_OUT.replace("a.csv", "b.csv"))
    assert stages_behind(tmp_path, "dvc.lock", ["build@a", "build@b"]) == []


# A DVC file that is unreadable, or breaks the parser past the cut-short checks, reads as
# nothing, never as a traceback. One cut short stops instead (tests/test_pointer_cut_short.py).


@pytest.mark.parametrize("text", [
    pytest.param(None, id="OSError-a-folder"),
    pytest.param("deps: 3\nouts:\n- md5: abcabcabcabcabcabcabcabcabcabcab\n  path: x\n", id="TypeError"),
    pytest.param("outs: " + "[" * 5000 + "]" * 5000 + "\n", id="RecursionError"),
])
def test_a_pointer_that_cannot_be_parsed_has_no_outs(tmp_path: Path, text: str | None) -> None:
    """`outs_for_target` reads a broken `.dvc` as no outs, so the degraded pull keeps the
    target on its fallback route instead of crashing. Each case raises the type its id
    names inside `parse_dvc_outs` (a folder is PermissionError on Windows, still OSError).

    Mutation: drop that type from `outs_for_target`'s except tuple -> its case reddens.
    """
    p = tmp_path / "x.dvc"
    if text is None:
        p.mkdir()
    else:
        p.write_text(text, encoding="utf-8")
    assert outs_for_target(tmp_path, "x", "origin") == []


def test_a_pointer_with_a_date_no_calendar_has_is_refused(tmp_path: Path) -> None:
    """A value its type can't hold (`2001-13-01`, which ruamel reads as a date and rejects
    with ValueError) is damage, so `outs_for_target` refuses the pointer as cut short rather
    than read it as no outs, which would pull nothing for it at exit 0.

    Mutation: drop ValueError from `load12`'s except -> it reads as no outs, red.
    """
    (tmp_path / "x.dvc").write_text("outs:\n- md5: abc\n  path: x\n  size: 2001-13-01\n", encoding="utf-8")
    with pytest.raises(PointerCutShort, match="it isn't valid YAML"):
        outs_for_target(tmp_path, "x", "origin")


_DEEP_JSON = b"[" * 100_000 + b"]" * 100_000


def _deep_json_recurses() -> bool:
    """Python 3.14's json parser has no recursion limit, so this payload parses there."""
    try:
        json.loads(_DEEP_JSON)
    except RecursionError:
        return True
    return False


@pytest.mark.parametrize("raw", [
    pytest.param(b"not json", id="ValueError"),
    pytest.param(b"[1]", id="AttributeError"),
    pytest.param(b'[{"size": [1]}]', id="TypeError"),
    pytest.param(b'[{"size": Infinity}]', id="OverflowError"),
    pytest.param(_DEEP_JSON, id="RecursionError", marks=pytest.mark.skipif(
        not _deep_json_recurses(), reason="this Python parses deep JSON without RecursionError, so the case would pin nothing")),
    pytest.param(None, id="OSError-unreadable", marks=pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0, reason="chmod 0 stops neither Windows nor root")),
])
def test_a_cached_manifest_that_cannot_be_read_counts_as_absent(tmp_path: Path, raw: bytes | None) -> None:
    """`read_cached_dir_manifest` reads a broken `.dir` manifest as absent (None), so callers
    fetch or route it. Mutation: drop the case's type from its except tuple -> it reddens."""
    md5 = "a" * 32
    p = cache_path_for(tmp_path, f"{md5}.dir")
    p.parent.mkdir(parents=True)
    p.write_bytes(raw or b"[]")
    if raw is None:
        p.chmod(0)
    assert read_cached_dir_manifest(tmp_path, md5) is None


# ---------------------------------------------------------------------------
# outs_materialized: a folder output has landed when its listed files have
# ---------------------------------------------------------------------------

_LISTED = [DvcFileEntry(md5=f"{i:032x}", relpath=f"f{i}.parquet", size=1) for i in range(20)]


def _listed_out(entries: list[DvcFileEntry] = _LISTED) -> DvcOut:
    """A files-format folder out at `data/final`, listing `entries`."""
    return DvcOut(target="data/final.dvc", path="data/final", md5="", is_dir=False, is_files_format=True,
                  files=list(entries))


def _land(root: Path, rels: list[str], size: int = 1) -> None:
    for rel in rels:
        p = root / "data" / "final" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)


def test_a_folder_holding_only_last_versions_file_has_not_landed(tmp_path: Path) -> None:
    """The issue's probe: 20 files listed, only an unrelated old one on disk.
    Mutation: go back to "the folder isn't empty" -> True, red."""
    _land(tmp_path, ["old_2019.parquet"])

    assert outs_materialized(tmp_path, [_listed_out()]) is False


def test_a_checkout_that_wrote_1_of_20_files_has_not_landed(tmp_path: Path) -> None:
    """Mutation: go back to "the folder isn't empty" -> True, red."""
    _land(tmp_path, ["f0.parquet"])

    assert outs_materialized(tmp_path, [_listed_out()]) is False


@pytest.mark.parametrize("size, landed", [(1, True), (2, False)], ids=["recorded-size", "another-size"])
def test_every_listed_file_must_be_there_at_its_recorded_size(tmp_path: Path, size: int, landed: bool) -> None:
    """Mutation: drop the size compare -> the other-size case is True, red."""
    _land(tmp_path, [e.relpath for e in _LISTED], size=size)

    assert outs_materialized(tmp_path, [_listed_out()]) is landed


def test_an_md5_folder_out_is_checked_against_its_cached_list(tmp_path: Path) -> None:
    """An out recorded by its tree md5 is checked against the cached list
    of that tree. Mutation: drop the cache read -> 1 of 2 counts, red."""
    entries = [DvcFileEntry(md5=f"{i:032x}", relpath=f"f{i}.parquet", size=1) for i in range(2)]
    tree = ensure_dir_manifest(tmp_path / ".dvc" / "cache", entries)
    out = DvcOut(target="data/final.dvc", path="data/final", md5=tree, is_dir=True)

    _land(tmp_path, ["f0.parquet"])
    assert outs_materialized(tmp_path, [out]) is False
    _land(tmp_path, ["f1.parquet"])
    assert outs_materialized(tmp_path, [out]) is True


@pytest.mark.parametrize("cached", [
    "damaged", "a-folder-at-its-path",
    pytest.param("a-dangling-link", marks=pytest.mark.skipif(sys.platform == "win32", reason="a symlink needs rights")),
    "missing", "no-hash",
])
def test_a_hashed_folder_whose_cached_list_is_damaged_or_missing_has_not_landed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, cached: str,
) -> None:
    """The list names a.csv and b.csv; only a.csv is there. A cached list changed in place to name a.csv alone no
    longer hashes to its name, and dvc never leaves one after a good pull: the folder hasn't landed, and the warning
    names the file to delete. So does anything else at that path (a folder, a dangling link). Nor does dvc leave no
    list, and mintd reads the cache where dvc keeps it, so a missing one hasn't landed either. Only a folder with no
    hash at all is judged by being non-empty. Each is logged. Mutations: let a damaged list fall back -> damaged, red;
    test the path with is_file, not lexists -> the folder and link cases, red; let a missing list fall back ->
    missing, red; drop a log line -> its cases, red."""
    entries = [DvcFileEntry(md5=f"{i:032x}", relpath=f"{n}.csv", size=1) for i, n in enumerate("ab")]
    tree = ensure_dir_manifest(tmp_path / "elsewhere", entries)
    listing = cache_path_for(tmp_path / ".dvc" / "cache", tree)
    if cached == "damaged":
        ensure_dir_manifest(tmp_path / ".dvc" / "cache", entries)
        listing.chmod(0o644)
        listing.write_text(json.dumps([{"md5": entries[0].md5, "relpath": "a.csv"}]), encoding="utf-8")
    elif cached == "a-folder-at-its-path":
        listing.mkdir(parents=True)
    elif cached == "a-dangling-link":
        listing.parent.mkdir(parents=True)
        listing.symlink_to(tmp_path / "gone")
    out = DvcOut(target="data/final.dvc", path="data/final", md5="" if cached == "no-hash" else tree, is_dir=True)
    _land(tmp_path, ["a.csv"])

    with caplog.at_level(logging.INFO, logger="mintd._dvc_state"):
        landed = outs_materialized(tmp_path, [out])
    assert landed is (cached == "no-hash")
    said = {"missing": f"data/final hasn't landed: its file list {listing} isn't in the cache; pull again",
            "no-hash": "no file list for data/final; only checked it isn't empty"}
    assert said.get(cached, f"data/final hasn't landed: its cached file list {listing} can't be used; delete it and "
                            "pull again") in caplog.text


def test_unlisted_files_are_logged_by_name_up_to_five_and_do_not_fail(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Every listed file is there, beside 7 the list doesn't name: a
    git-tracked readme can sit in an output folder, so it lands, with one
    warning naming 5 of them. Mutations: fail on them -> red; drop the
    warning, or name all 7 -> red."""
    extra = ["old_2019.parquet"] + [f"z{i}.csv" for i in range(6)]
    _land(tmp_path, [e.relpath for e in _LISTED] + extra)

    with caplog.at_level(logging.WARNING, logger="mintd._dvc_state"):
        assert outs_materialized(tmp_path, [_listed_out()]) is True
    (record,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    named = sorted(extra)[:5]
    assert record.getMessage() == (
        f"data/final holds 7 file(s) its list doesn't name: {', '.join(named)} and 2 more")


def test_a_zero_file_folder_out_and_a_file_out_keep_their_rules(tmp_path: Path) -> None:
    """An out pinning no files only has to exist; a file out has to be a file."""
    (tmp_path / "data" / "final").mkdir(parents=True)
    assert outs_materialized(tmp_path, [_listed_out([])]) is True
    file_out = DvcOut(target="data/a.csv.dvc", path="data/a.csv", md5="b" * 32, is_dir=False)
    assert outs_materialized(tmp_path, [file_out]) is False
    (tmp_path / "data" / "a.csv").write_text("a")
    assert outs_materialized(tmp_path, [file_out]) is True


def _only_these_folders_ignored(monkeypatch, *folders: Path) -> None:
    """Make git's library answer as a dulwich does that reads each path by pattern alone: the named folders are
    ignored, and nothing under them inherits it (what a `!` line that re-includes their children gives)."""
    from scmrepo.git import Git

    ignored = {os.path.realpath(f) + os.sep for f in folders}
    monkeypatch.setattr(Git, "is_ignored", lambda self, path: os.fspath(path) in ignored)


@pytest.mark.parametrize("start", ["data/imports", "data/imports/data_foo", "data/imports/data_foo/data"])
def test_a_walk_from_below_the_root_reads_an_ignored_folder_above_it(tmp_path: Path, monkeypatch, start: str) -> None:
    """DVC walks down from its root and never reads below a folder it ignores, so a walk that starts in or under
    that folder finds what DVC never reads unless it asks about the folders above it too.

    Mutation: delete the climb in `_walk_pointers` -> the two starts at and under `data_foo` list the pointer."""
    from mintd._dvc_state import discover_all_outs, gitignored_pointers
    from tests._harness.git import _git

    _git(["init", "-q", "-b", "main"], cwd=tmp_path)
    (tmp_path / ".dvc").mkdir()
    write_pointer(tmp_path, "data/imports/data_foo/data/final", files={"a.csv": "v-1"})
    _only_these_folders_ignored(monkeypatch, tmp_path / "data" / "imports" / "data_foo")

    assert discover_all_outs(tmp_path) == []
    assert discover_all_outs(tmp_path / start) == []
    assert [Path(p).name for p in gitignored_pointers(tmp_path / start)] == ["final.dvc"]


def test_a_walk_from_below_the_root_agrees_with_the_walk_from_the_root(tmp_path: Path) -> None:
    """With git's real library: a pointer under a folder `.gitignore` excludes, whose children a `!` line
    re-includes, is hidden from every start; one no rule touches is listed from every start."""
    from mintd._dvc_state import discover_all_outs
    from tests._harness.git import _git

    _git(["init", "-q", "-b", "main"], cwd=tmp_path)
    (tmp_path / ".dvc").mkdir()
    imports = tmp_path / "data" / "imports"
    write_pointer(tmp_path, "data/imports/data_foo/data/final", files={"a.csv": "v-1"})
    write_pointer(tmp_path, "data/imports/data_bar/data/final", files={"a.csv": "v-1"})
    (imports / ".gitignore").write_text("data_foo\n!data_foo/data/\n!data_foo/data/*.dvc\n")

    assert discover_all_outs(tmp_path) == ["data/imports/data_bar/data/final.dvc"]
    assert discover_all_outs(imports) == ["data_bar/data/final.dvc"]
    assert discover_all_outs(imports / "data_foo") == discover_all_outs(imports / "data_foo" / "data") == []
    assert discover_all_outs(imports / "data_bar") == ["data/final.dvc"]


def test_a_walk_from_a_dvc_root_asks_about_no_folder_above_it(tmp_path: Path, monkeypatch) -> None:
    """A DVC project nested in a folder the outer git repository ignores: DVC, run there, starts at that project's
    root and never asks about it, so its pointers are read.

    Mutation: let the climb pass the folder holding `.dvc/` -> the pointer reads as ignored."""
    from mintd._dvc_state import discover_all_outs
    from tests._harness.git import _git

    _git(["init", "-q", "-b", "main"], cwd=tmp_path)
    inner = tmp_path / "inner"
    (inner / ".dvc").mkdir(parents=True)
    write_pointer(inner, "data/final", files={"a.csv": "v-1"})
    _only_these_folders_ignored(monkeypatch, inner)

    assert discover_all_outs(inner) == ["data/final.dvc"]
