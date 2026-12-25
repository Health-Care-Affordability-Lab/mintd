"""A pipeline below the project root (`sub/dvc.yaml`, `sub/dvc.lock`) is read
wherever the root one is, and a pull of an output only a `dvc.lock` records
checks that it landed.

DVC reads every `dvc.yaml` in the repository that `.gitignore` doesn't exclude
and no subrepo holds, and pulls, pushes and imports their outs from the root.
One reader, `_dvc_state.partition_pipeline_outs`, gives mintd the same list.
"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

import pytest

from mintd import _cache_ops, data_ops
from mintd._cache_ops import CacheCollisionError, guard_no_dvc_outs_under_cache
from mintd._dvc_ops import DvcStageListError
from mintd._dvc_state import (
    DvcOut,
    PointerCutShort,
    outs_a_pull_reaches,
    outs_matching,
    parse_dvc_lock_outs,
    partition_pipeline_outs,
    push_targets,
    s3_key_for_out,
)
from mintd._subprocess import WallTimeoutExceeded
from mintd.check import check_project
from mintd.data_ops import _dvc_stage_names, data_pull
from tests._dvc_fixtures import stage_dvc_project
from tests._fakes.dvc_ops import _FakeDvcOps
from tests._fakes.fast_sync_ops import _FakeFastSyncOps
from tests._fakes.reporter import RecordingReporter
from tests._harness.git import _git

REMOTE = "origin"
SUB = str(Path("sub/dvc.yaml"))  # as `dvc stage list -R .` spells a nested pipeline: `sub\dvc.yaml` on Windows
DEEP = str(Path("deep/er/dvc.yaml"))

SUB_YAML = """stages:
  build:
    cmd: run
    outs:
    - out.txt
  up:
    wdir: ..
    cmd: run
    outs:
    - from_sub.txt
  away:
    wdir: ../..
    cmd: run
    outs:
    - outside.txt
  fan:
    foreach: [p, q]
    do:
      cmd: run
      outs:
      - fan_${item}.csv
"""


def _stage(yaml_name: str, out: str) -> str:
    return f"stages:\n  {yaml_name}:\n    cmd: run\n    outs:\n    - {out}\n"


def _lock(*entries: tuple[str, str]) -> str:
    """A `dvc.lock` with one hashed out a stage, each pinned on `REMOTE` as a
    push to a version-aware remote pins it."""
    lines = ["schema: '2.0'", "stages:"]
    for n, (stage, out) in enumerate(entries):
        lines += [f"  {stage}:", "    cmd: run", "    outs:", f"    - path: {out}", f"      md5: {chr(ord('a') + n) * 32}",
                  "      size: 4", "      cloud:", f"        {REMOTE}:", f"          version_id: v-{n}"]
    return "\n".join(lines) + "\n"


def _put(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())  # as written: a test's sizes must not change with the OS's line ending


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A root pipeline (`top`), `sub/` (a plain stage, one whose `wdir: ..`
    writes at the root, one whose `wdir: ../..` leaves the project, and a
    `foreach`), a pipeline two folders down, one in a folder `.gitignore`
    excludes and one in a subrepo."""
    root = tmp_path / "proj"
    _put(root, ".dvc/config", f'[core]\n    remote = {REMOTE}\n[remote "{REMOTE}"]\n    url = s3://b/p\n')
    _put(root, "dvc.yaml", _stage("top", "top.txt"))
    _put(root, "dvc.lock", _lock(("top", "top.txt")))
    _put(root, "sub/dvc.yaml", SUB_YAML)
    _put(root, "sub/dvc.lock", _lock(("build", "out.txt"), ("up", "from_sub.txt"), ("away", "outside.txt"),
                                     ("fan@p", "fan_p.csv"), ("fan@q", "fan_q.csv")))
    _put(root, "deep/er/dvc.yaml", _stage("d", "d.txt"))
    _put(root, "deep/er/dvc.lock", _lock(("d", "d.txt")))
    _put(root, "a/sub/dvc.yaml", _stage("build", "o.txt"))  # its name ends as `sub/dvc.yaml`'s does
    _put(root, "a/sub/dvc.lock", _lock(("build", "o.txt")))
    _put(root, ".gitignore", "/ignored/\n")
    for other in ("ignored", "inner"):
        _put(root, f"{other}/dvc.yaml", _stage("o", "o.txt"))
        _put(root, f"{other}/dvc.lock", _lock(("o", "o.txt")))
    (root / "inner" / ".dvc").mkdir()
    _git(["init", "-q", "-b", "main", str(root)])  # dvc reads .gitignore only in a git repository
    return root


EVERY = ["top.txt", "sub/out.txt", "from_sub.txt", "sub/fan_p.csv", "sub/fan_q.csv", "deep/er/d.txt", "a/sub/o.txt"]


def _paths(outs: list[DvcOut]) -> list[str]:
    return sorted(o.path for o in outs)


def _real_project(tmp_path: Path, real_dvc, root_yaml: str) -> Path:
    ws = tmp_path / "ws"
    _put(ws, "dvc.yaml", root_yaml)
    _put(ws, "sub/dvc.yaml", "stages:\n  build:\n    cmd: run\n    outs:\n    - out.txt\n"
                             "  fan:\n    foreach: [p, q]\n    do:\n      cmd: run\n      outs:\n      - fan_${item}.csv\n")
    _put(ws, "data/a.csv", "a\n")
    real_dvc(["init", "-q", "--no-scm"], cwd=ws, check=True)
    real_dvc(["add", "-q", "data/a.csv"], cwd=ws, check=True)
    return ws


def _real_ops(real_dvc, monkeypatch: pytest.MonkeyPatch):
    from mintd._config import Timeouts
    from mintd._dvc_ops import SubprocessDvcOps

    for key, value in real_dvc.env.items():
        monkeypatch.setenv(key, value)  # SubprocessDvcOps inherits the redirect
    return SubprocessDvcOps(timeouts=Timeouts())


# -- the reader ---------------------------------------------------------------


def test_the_reader_returns_every_lock_s_outs_once_by_project_path(project: Path) -> None:
    """The root's, `sub/`'s and `deep/er/`'s, each once; `wdir: ..` resolves to
    the root; a `wdir` that leaves the project, a gitignored pipeline and a
    subrepo's are left out, as dvc leaves them. Each out keeps its own lock.
    Mutations: read the root lock only -> `["top.txt"]`; resolve a nested
    stage's wdir from its own folder -> `from_sub.txt` is dropped. Both red."""
    fast, outs = partition_pipeline_outs(project, REMOTE)

    assert _paths(outs) == sorted(EVERY)
    assert [o.target for o in outs] == [o.path for o in outs]
    assert _paths(fast) == sorted(EVERY), "each is pinned, so fast sync serves it"
    lock = {o.path: o.dvc_file for o in outs}
    assert lock["top.txt"] == project / "dvc.lock"
    assert lock["sub/out.txt"] == lock["from_sub.txt"] == project / "sub" / "dvc.lock"
    assert lock["deep/er/d.txt"] == project / "deep" / "er" / "dvc.lock"


def test_a_stale_entry_of_a_nested_lock_is_skipped_and_named_by_its_pipeline(project: Path) -> None:
    """dvc's list names `fan@p` of `sub/dvc.yaml` and not `fan@q`: the lock's
    `fan@q` is skipped, and named as dvc would spell it.
    Mutation: read a nested lock without the names -> `sub/fan_q.csv` stays, red."""
    skipped: list[str] = []
    declared = {"top", f"{SUB}:build", f"{SUB}:up", f"{SUB}:away", f"{SUB}:fan@p", f"{DEEP}:d",
                str(Path("a/sub/dvc.yaml")) + ":build"}

    _, outs = partition_pipeline_outs(project, REMOTE, declared=declared, skipped=skipped)

    assert _paths(outs) == sorted(set(EVERY) - {"sub/fan_q.csv"})
    assert skipped == ["sub/dvc.yaml:fan@q"]


@pytest.mark.parametrize(("declared", "kept", "skipped"), [
    pytest.param({"top"}, ["top.txt", "bare/o.txt"], [], id="only-root-names"),
    pytest.param({f"{SUB}:build"}, ["top.txt", "sub/out.txt", "bare/o.txt"],
                 [f"sub/dvc.yaml:{s}" for s in ("up", "away", "fan@p", "fan@q")], id="only-one-nested-pipeline-s-names"),
    pytest.param({str(Path("a/sub/dvc.yaml")) + ":build"}, ["top.txt", "a/sub/o.txt", "bare/o.txt"], [],
                 id="a-name-that-only-ends-as-another-pipeline-s-does"),
])
def test_a_pipeline_dvc_names_no_stage_of(project: Path, declared, kept, skipped) -> None:
    """dvc was asked, and names no stage of a pipeline. If that pipeline's
    `dvc.yaml` declares stages, dvc doesn't read it (a `.dvcignore` rule), so
    its lock isn't read: `sub/` and `deep/er/` with only root names. If it
    declares none (`bare/`, vars-only), dvc's list teaches nothing about its
    lock, and every entry is kept; so is the root lock's with no root name.
    `a/sub/dvc.yaml:build` is no name of `sub/dvc.yaml`'s.
    Mutations: sort a lock by an empty list -> `bare/o.txt` and `top.txt` are
    lost at exit 0; read a pipeline dvc names nothing of -> `deep/er/d.txt`
    is listed, and a pull of everything fails on it; match a pipeline's
    prefix anywhere in a name -> `sub/` counts as named and each of its
    entries is reported skipped. All red."""
    _put(project, "bare/dvc.yaml", "vars:\n- x: 1\n")
    _put(project, "bare/dvc.lock", _lock(("o", "o.txt")))
    said: list[str] = []

    _, outs = partition_pipeline_outs(project, REMOTE, declared=declared, skipped=said)

    assert _paths(outs) == sorted(kept)
    assert said == skipped


def test_a_stage_named_by_its_pipeline_reads_from_the_project_root(project: Path) -> None:
    """`sub/dvc.yaml:up` is the out its `wdir: ..` writes at the root, as a
    pull of that stage checks it out; a nested out named by its path is reached
    once. Mutations: resolve from the pipeline's folder -> `up` reaches every
    out of the project (read as no out); read nested locks a second time
    beside the one reader -> the out is reached twice. Both red."""
    reached = outs_a_pull_reaches(project, ["sub/dvc.yaml:up", "sub/out.txt", "sub"], REMOTE)

    assert _paths(reached["sub/dvc.yaml:up"]) == ["from_sub.txt"]
    assert _paths(reached["sub/out.txt"]) == ["sub/out.txt"]
    assert _paths(reached["sub"]) == ["sub/fan_p.csv", "sub/fan_q.csv", "sub/out.txt"]


@pytest.mark.parametrize(("target", "stage"), [("sub/out.txt", "build"), ("from_sub.txt", "up")])
def test_a_push_of_a_nested_out_names_its_stage(project: Path, target: str, stage: str) -> None:
    """Mutation: resolve a nested `wdir: ..` out from its pipeline's folder ->
    `from_sub.txt` matches no out and reaches dvc bare, red."""
    groups, selection = push_targets(project, [target], REMOTE, cwd=project)

    assert groups == [[f"sub/dvc.yaml:{stage}"]]
    assert selection == {f"sub/dvc.yaml:{stage}"}


def test_a_selector_reaches_a_nested_out(project: Path) -> None:
    """What clone's `--path` and the delivery verdict match against."""
    assert [o.target for o in outs_matching(project, "sub/out.txt", REMOTE)] == ["sub/out.txt"]
    assert _paths(outs_matching(project, "deep", REMOTE)) == ["deep/er/d.txt"]


@pytest.mark.parametrize(("rules", "read"), [
    ("/deep/\n", False), ("/deep/\n!/deep/er/\n", False), ("er\n", False), ("/deep/er/dvc.yaml\n", False),
    ("/deep/er/*/\n", True), ("/other/\n", True),
])
def test_a_pipeline_dvcignore_excludes_is_read_only_where_dvc_reads_it(
    tmp_path: Path, real_dvc, monkeypatch, rules: str, read: bool,
) -> None:
    """Real dvc. A pipeline in a folder `.dvcignore` excludes (an archived
    one, say) is none of dvc's: `dvc stage list -R .` names no stage of it and
    `dvc pull` refuses its out by path. The readers that ask dvc (pull,
    clone, import --all) take dvc's answer rather than read `.dvcignore`
    themselves, so a `!` rule under an excluded folder or a folder-only rule
    is decided as dvc decides it. A reader that doesn't ask dvc reads every
    pipeline; the folder guard is one, and screens a pull naming the out as
    it did before.
    Mutation: read a pipeline dvc names no stage of -> the excluded
    pipeline's out is listed, and a pull of everything fails on it, red."""
    ws = tmp_path / "ws"
    _put(ws, "dvc.yaml", _stage("top", "top.txt"))
    _put(ws, "dvc.lock", _lock(("top", "top.txt")))
    _put(ws, "deep/er/dvc.yaml", _stage("d", "d.txt"))
    _put(ws, "deep/er/dvc.lock", _lock(("d", "d.txt")))
    real_dvc(["init", "-q", "--no-scm"], cwd=ws, check=True)
    _put(ws, ".dvcignore", rules)

    names = _dvc_stage_names(ws, _real_ops(real_dvc, monkeypatch))

    assert names == ({"top", f"{DEEP}:d"} if read else {"top"})
    assert _paths(partition_pipeline_outs(ws, REMOTE, declared=names)[1]) == (
        ["deep/er/d.txt", "top.txt"] if read else ["top.txt"])
    assert _paths(partition_pipeline_outs(ws, REMOTE)[1]) == ["deep/er/d.txt", "top.txt"]
    assert _paths(outs_a_pull_reaches(ws, ["deep/er/d.txt"], REMOTE)["deep/er/d.txt"]) == ["deep/er/d.txt"]


def test_an_ignored_pipeline_is_not_read_when_dvc_names_no_stage_at_all(tmp_path: Path, real_dvc, monkeypatch) -> None:
    """Real dvc. A product of `.dvc` files with one archived, `.dvcignore`d
    pipeline: dvc's list holds no stage. That is still dvc's answer, not a
    missing one, so the archived pipeline's out is not listed.
    Mutations: read an empty answer as no answer -> `old/d.txt` is listed and
    a pull of everything fails on it, red (either place)."""
    ws = tmp_path / "ws"
    _put(ws, "a.csv.dvc", "outs:\n- md5: " + "a" * 32 + "\n  size: 1\n  path: a.csv\n")
    _put(ws, "old/dvc.yaml", _stage("d", "d.txt"))
    _put(ws, "old/dvc.lock", _lock(("d", "d.txt")))
    real_dvc(["init", "-q", "--no-scm"], cwd=ws, check=True)
    _put(ws, ".dvcignore", "/old/\n")

    names = _dvc_stage_names(ws, _real_ops(real_dvc, monkeypatch))

    assert names == set()
    assert _paths(partition_pipeline_outs(ws, REMOTE, declared=names)[1]) == []


def test_a_pipeline_dvc_cannot_load_is_not_taken_for_one_it_ignores(tmp_path: Path, real_dvc, monkeypatch) -> None:
    """Real dvc. `sub/dvc.yaml` needs a vars file a fresh clone lacks. Asked
    plainly, dvc leaves its stages out and exits 0, which looks just like a
    pipeline `.dvcignore` excludes; its outs would be dropped with a ✓. Asked
    with `--fail` dvc says so, there is no answer, and every lock is read:
    the out is listed and dvc's own pull names what is wrong.
    Mutation: ask without `--fail` -> names is `{"top"}` and `sub/d.txt` is
    lost at exit 0, red."""
    ws = tmp_path / "ws"
    _put(ws, "dvc.yaml", _stage("top", "top.txt"))
    _put(ws, "dvc.lock", _lock(("top", "top.txt")))
    _put(ws, "sub/dvc.yaml", "vars:\n- cfg.yaml\n" + _stage("d", "d.txt"))
    _put(ws, "sub/dvc.lock", _lock(("d", "d.txt")))
    real_dvc(["init", "-q", "--no-scm"], cwd=ws, check=True)

    names = _dvc_stage_names(ws, _real_ops(real_dvc, monkeypatch))

    assert names is None
    assert _paths(partition_pipeline_outs(ws, REMOTE, declared=names)[1]) == ["sub/d.txt", "top.txt"]


# -- the S3 key ---------------------------------------------------------------


@pytest.mark.parametrize("path", EVERY)
def test_a_lock_out_s_key_is_its_path_from_the_project_root(project: Path, path: str) -> None:
    """dvc pushes a pipeline's out to `<prefix>/<its path from the root>`,
    whichever `dvc.lock` records it, so that is the key mintd reads: the root
    lock's `top.txt` stays where it was, and `sub/dvc.lock`'s `out.txt` is
    `sub/out.txt`, not `sub/sub/out.txt`.
    Mutations: join the lock's folder to the path again -> the nested keys
    double their folder; anchor a lock out at its lock's folder in
    `workspace_path_for` -> the same. Both red."""
    out = next(o for o in partition_pipeline_outs(project, REMOTE)[1] if o.path == path)

    assert out.is_path_based
    assert s3_key_for_out("lab/p", out, project) == f"lab/p/{path}"
    assert s3_key_for_out("", out, project) == path


def test_a_pointer_s_key_stays_its_folder_and_name(tmp_path: Path) -> None:
    """A `.dvc` file records its out's name alone, so its key joins the
    pointer's folder to it, at the root and below, as before."""
    for pointer in ("x.csv.dvc", "data/raw/x.csv.dvc"):
        out = DvcOut(target="x", path="x.csv", md5="abc", is_dir=False, version_id="v", is_path_based=True,
                     dvc_file=tmp_path / pointer)
        assert s3_key_for_out("lab/p", out, tmp_path) == f"lab/p/{pointer.removesuffix('.dvc')}"


def test_a_nested_folder_out_s_files_are_fetched_from_where_dvc_pushed_them(tmp_path: Path, monkeypatch) -> None:
    """A files-format folder a nested lock records: each file's key is
    `<prefix>/<the folder's path from the root>/<relpath>`.
    Mutation: join the lock's folder to the folder's path again -> `lab/p/sub/sub/tree/x.csv`, red."""
    from mintd._dvc_state import DvcFileEntry
    from mintd import _fast_sync_ops
    from mintd._fast_sync_ops import fetch_files_dir_contents

    asked: list[str] = []
    monkeypatch.setattr(_fast_sync_ops, "fetch_to_cache", lambda _s3, _bucket, key, *_a, **_kw: asked.append(key))

    for lock, path in (("dvc.lock", "tree"), ("sub/dvc.lock", "sub/tree")):
        entry = DvcFileEntry(md5="b" * 32, relpath="x.csv", size=2, version_id="v1", is_path_based=True)
        out = DvcOut(target=path, path=path, md5="", is_dir=True, is_files_format=True, files=[entry],
                     dvc_file=tmp_path / lock, stage="folder")
        fetch_files_dir_contents(object(), "bucket", "lab/p", out, tmp_path / "cache", 1, REMOTE, project_path=tmp_path)

    assert asked == ["lab/p/tree/x.csv", "lab/p/sub/tree/x.csv"]


# -- dvc's stage names ----------------------------------------------------------


def test_dvc_is_asked_once_for_every_pipeline_s_stages(tmp_path: Path, real_dvc, monkeypatch) -> None:
    """Real dvc: with a lock below the root, one `dvc stage list -R .` names
    the root's stages bare and a nested one's by its pipeline, `foreach`
    expanded; the `.dvc` file it also prints is no stage and is dropped. The
    fake lists the same.
    Mutation: keep the `.dvc` names -> `data/a.csv.dvc` is in the set, red."""
    ws = _real_project(tmp_path, real_dvc, _stage("top", "top.txt"))
    _put(ws, "dvc.lock", _lock(("top", "top.txt")))
    _put(ws, "sub/dvc.lock", _lock(("build", "out.txt")))
    want = {"top", f"{SUB}:build", f"{SUB}:fan@p", f"{SUB}:fan@q"}
    ops = _real_ops(real_dvc, monkeypatch)

    assert str(Path("data/a.csv.dvc")) in ops.stage_names(cwd=ws, recursive=True), "dvc lists the pointer too"
    assert _dvc_stage_names(ws, ops) == want
    fake = _FakeDvcOps()
    fake.stage_names_by_cwd[ws / "sub"] = ["build", "fan@p", "fan@q"]  # the fake doesn't expand a foreach
    assert _dvc_stage_names(ws, fake) == want


def test_a_stage_listing_that_times_out_is_said_and_one_dvc_refuses_is_not(project: Path, caplog) -> None:
    """Both keep every lock entry, so a stale one can fail the pull. dvc's own
    checkout reports a pipeline it can't load; nothing else names the time
    limit. Mutations: no warning; the warning for a dvc error too -> red."""
    dvc = _FakeDvcOps()
    dvc.stage_names_raises = DvcStageListError("dvc stage list failed (exit 255): './dvc.yaml' is invalid")
    with caplog.at_level("WARNING", logger="mintd"):
        assert _dvc_stage_names(project, dvc) is None and caplog.messages == []
        dvc.stage_names_raises = WallTimeoutExceeded(30.0)
        assert _dvc_stage_names(project, dvc) is None
    assert caplog.messages == ["no dvc.lock entry is skipped as stale: dvc stage list (limit: timeouts.fast) "
                               "gave no answer: command exceeded wall timeout of 30.0s"]


def test_a_root_pipeline_with_no_stage_keeps_its_lock_beside_a_nested_one(tmp_path: Path, real_dvc, monkeypatch) -> None:
    """Real dvc: a vars-only root `dvc.yaml` with a lock left beside it, a
    `.dvc` file and `sub/dvc.yaml`. dvc lists only `sub/`'s stages, so the
    root lock is not sorted and keeps its out, while `sub/`'s stale `gone` is
    skipped.
    Mutations: keep the `.dvc` name, or sort the root lock by any non-empty
    list -> the root's live out is skipped at exit 0, red."""
    ws = _real_project(tmp_path, real_dvc, "vars:\n- x: 1\n")
    _put(ws, "dvc.lock", _lock(("old", "top.txt")))
    _put(ws, "sub/dvc.lock", _lock(("build", "out.txt"), ("gone", "gone.txt")))
    skipped: list[str] = []

    names = _dvc_stage_names(ws, _real_ops(real_dvc, monkeypatch))
    _, outs = partition_pipeline_outs(ws, "", declared=names, skipped=skipped)

    assert names == {f"{SUB}:build", f"{SUB}:fan@p", f"{SUB}:fan@q"}
    assert _paths(outs) == ["sub/out.txt", "top.txt"]
    assert skipped == ["sub/dvc.yaml:gone"]


def test_dvc_lists_every_pipeline_only_when_a_lock_sits_below_the_root(tmp_path: Path) -> None:
    """A project whose only lock is the root's is asked about as before, for
    the root `dvc.yaml` alone (`-R .` also reads every `.dvc` file); one whose
    only lock is nested is asked about too; one with no lock isn't asked."""
    asked: list[bool] = []

    class _Ops(_FakeDvcOps):
        def stage_names(self, *, cwd: Path, recursive: bool = False) -> list[str]:
            asked.append(recursive)
            return ["top"]

    _put(tmp_path, "dvc.yaml", _stage("top", "top.txt"))
    _put(tmp_path, "sub/dvc.yaml", _stage("build", "out.txt"))
    assert _dvc_stage_names(tmp_path, _Ops()) is None and asked == []
    _put(tmp_path, "dvc.lock", _lock(("top", "top.txt")))
    assert _dvc_stage_names(tmp_path, _Ops()) == {"top"} and asked == [False]
    (tmp_path / "dvc.lock").unlink()
    _put(tmp_path, "sub/dvc.lock", _lock(("build", "out.txt")))
    assert _dvc_stage_names(tmp_path, _Ops()) == {"top"} and asked == [False, True]


# -- pull ------------------------------------------------------------------------


def _pull(project: Path, targets: list[str] | None, *, lands: bool) -> tuple[object, RecordingReporter, _FakeDvcOps]:
    """`data_pull` with every target left to `dvc pull`, which exits 0 and
    lands the outs, or lands nothing."""
    dvc = _FakeDvcOps()
    dvc.workspace = project
    dvc.pull_materializes = lands
    fast = _FakeFastSyncOps()
    fast.fallback_all = True
    reporter = RecordingReporter()
    return data_pull(project, targets=targets, dvc_ops=dvc, fast_sync_ops=fast, reporter=reporter), reporter, dvc


@pytest.mark.parametrize("target", ["top.txt", "top.txt/", "./top.txt", "sub/out.txt", "from_sub.txt", "deep/er/d.txt"])
def test_a_pull_of_a_lock_only_output_that_did_not_land_fails_naming_it(project: Path, target: str) -> None:
    """`dvc pull <target>` exits 0 and the output, which only a `dvc.lock`
    records, is still absent: one error naming the target as typed, never a
    count of one pulled. A trailing slash or `./` is the same output.
    Mutations: look only for `<target>.dvc` -> no error and one counted;
    compare the target as typed -> the slash and `./` spellings pass. Both red."""
    summary, reporter, dvc = _pull(project, [target], lands=False)

    assert [call.targets for call in dvc.pull_calls] == [[target]], "dvc was asked, and exited 0"
    assert summary.error_count == 1 and summary.targets_pulled == 0
    errors = reporter.events_of("error")
    assert len(errors) == 1 and errors[0][1].startswith(f"cannot pull {target}: not materialized by dvc pull")


@pytest.mark.parametrize("target", ["top.txt", "sub/out.txt", "from_sub.txt"])
def test_a_pull_of_a_lock_only_output_that_landed_is_counted(project: Path, target: str) -> None:
    summary, reporter, _ = _pull(project, [target], lands=True)

    assert (project / target).is_file()
    assert summary.error_count == 0 and summary.targets_pulled == 1, reporter.events_of("error")


def test_a_pull_of_everything_asks_for_every_lock_s_outs(project: Path) -> None:
    """A bare pull hands fast sync the nested pipelines' outs with the root's.
    Mutation: read the root lock only -> only `top.txt` is asked for, red."""
    fast = _FakeFastSyncOps()
    dvc = _FakeDvcOps()
    dvc.stage_names_by_cwd[project / "sub"] = ["build", "up", "away", "fan@p", "fan@q"]  # the fake doesn't expand a foreach

    data_pull(project, targets=None, dvc_ops=dvc, fast_sync_ops=fast)

    assert _paths(fast.calls[0].pipeline_outs) == sorted(EVERY)


@pytest.mark.parametrize("target", ["tree/x.csv", "build", "data"])
def test_a_target_that_is_no_output_s_own_path_stays_unverified(tmp_path: Path, target: str) -> None:
    """dvc may rightly land less than a whole out for a file inside a folder
    out, a stage name or a folder above several outs, so none is called failed
    for being absent. Mutation: check every out the target reaches -> red."""
    _put(tmp_path, ".dvc/config", f'[core]\n    remote = {REMOTE}\n[remote "{REMOTE}"]\n    url = s3://b/p\n')
    _put(tmp_path, "dvc.yaml", "stages:\n  build:\n    cmd: run\n    outs:\n    - tree\n    - data/a.csv\n    - data/b.csv\n")
    _put(tmp_path, "dvc.lock", "schema: '2.0'\nstages:\n  build:\n    cmd: run\n    outs:\n"
         + "".join(f"    - path: {p}\n      md5: {m * 32}\n      size: 4\n"
                   for p, m in (("tree", "a"), ("data/a.csv", "b"), ("data/b.csv", "c"))))

    summary, reporter, _ = _pull(tmp_path, [target], lands=False)

    assert summary.error_count == 0, reporter.events_of("error")


DAMAGED = "schema: '2.0'\nstages:\n  d:\n    cmd: run\n    outs:\n    - path: d.txt\n"  # the out records no hash


@pytest.mark.parametrize("target", ["top", "dvc.yaml:top", "sub/dvc.yaml:build"])
def test_a_damaged_lock_elsewhere_does_not_fail_a_pull_that_landed(project: Path, target: str) -> None:
    """dvc pulls a stage without reading another pipeline's lock, so a damaged
    `deep/er/dvc.lock` doesn't stop it; the check that the target landed
    reads every lock, and must not turn the pull into an error after the data
    is on disk. The target is then left unverified, as a stage name is.
    Mutation: let `PointerCutShort` out of the check -> the pull raises, red."""
    _put(project, "deep/er/dvc.lock", DAMAGED)
    with pytest.raises(PointerCutShort):
        partition_pipeline_outs(project, REMOTE)

    summary, reporter, dvc = _pull(project, [target], lands=True)

    assert [call.targets for call in dvc.pull_calls] == [[target]]
    assert summary.error_count == 0, reporter.events_of("error")


def test_a_damaged_lock_is_read_once_however_many_targets_are_checked(project: Path, monkeypatch) -> None:
    """The landing check reads the locks once a call. A read that failed is
    remembered too: each one asks dvc for every stage's name.
    Mutation: forget a failed read -> one read per target, red."""
    _put(project, "deep/er/dvc.lock", DAMAGED)
    reads = []
    real = data_ops.partition_pipeline_outs
    monkeypatch.setattr(data_ops, "partition_pipeline_outs", lambda *a, **kw: reads.append(a) or real(*a, **kw))

    missing = data_ops._not_landed(project, ["top", "dvc.yaml:top", "sub/dvc.yaml:build"], REMOTE, {}, _FakeDvcOps())

    assert (missing, len(reads)) == ([], 1)


def test_a_stale_entry_at_the_target_s_path_is_not_looked_for(tmp_path: Path) -> None:
    """A `foreach` moved from `[y2023]` to `[y2024]`; both instances write
    `latest`, and the lock keeps the old entry beside the new one. A pull of
    `latest` that lands the new file is not failed for the old entry's bytes,
    which dvc no longer pulls.
    Mutation: look the target up without dvc's stage names -> `fan@y2023`'s
    out is expected on disk too, error_count 1, red."""
    _put(tmp_path, ".dvc/config", f'[core]\n    remote = {REMOTE}\n[remote "{REMOTE}"]\n    url = s3://b/p\n')
    _put(tmp_path, "dvc.yaml", "stages:\n  fan:\n    foreach: [y2024]\n    do:\n      cmd: run\n      outs:\n      - latest\n")
    entry = ("  fan@{0}:\n    cmd: run\n    outs:\n    - path: latest\n      files:\n      - relpath: {0}.csv\n"
             "        md5: {1}\n        size: 4\n")
    _put(tmp_path, "dvc.lock", "schema: '2.0'\nstages:\n" + entry.format("y2023", "a" * 32) + entry.format("y2024", "b" * 32))
    _put(tmp_path, "latest/y2024.csv", "new\n")
    dvc = _FakeDvcOps()
    dvc.stage_names_by_cwd[tmp_path] = ["fan@y2024"]  # the fake doesn't expand a foreach
    dvc.pull_materializes = False  # the new file is on disk; the fake would write the old entry's too
    fast = _FakeFastSyncOps()
    fast.fallback_all = True
    reporter = RecordingReporter()

    summary = data_pull(tmp_path, targets=["latest"], dvc_ops=dvc, fast_sync_ops=fast, reporter=reporter)

    assert summary.error_count == 0, reporter.events_of("error")


def _uncached_project(root: Path, flag: str) -> None:
    _put(root, ".dvc/config", f'[core]\n    remote = {REMOTE}\n[remote "{REMOTE}"]\n    url = s3://b/p\n')
    _put(root, "dvc.yaml", f"stages:\n  build:\n    cmd: run\n    outs:\n    - m.json:\n        {flag}: false\n")
    _put(root, "dvc.lock", "schema: '2.0'\nstages:\n  build:\n    cmd: run\n    outs:\n    - path: m.json\n"
                           f"      md5: {'a' * 32}\n      size: 4\n")


def test_a_pull_of_a_cache_false_output_is_not_a_failure(tmp_path: Path) -> None:
    """dvc never stores a `cache: false` out, so no pull lands one, named or
    not. Mutation: drop the `use_cache` filter from the lookup -> red."""
    _uncached_project(tmp_path, "cache")

    assert _pull(tmp_path, ["m.json"], lands=False)[0].error_count == 0
    assert _pull(tmp_path, None, lands=False)[0].error_count == 0


def test_a_pull_of_a_push_false_output_fails_named_or_not(tmp_path: Path) -> None:
    """A `push: false` out that didn't land is a failure for a pull naming it
    as for a pull of everything, so the two never disagree. dvc 3.67.1 agrees:
    with its bytes in no cache, `dvc pull m.json` and `dvc pull` both exit 1."""
    _uncached_project(tmp_path, "push")

    assert _pull(tmp_path, ["m.json"], lands=False)[0].error_count == 1
    assert _pull(tmp_path, None, lands=False)[0].error_count == 1


def test_real_dvc_lands_a_nested_pipeline_s_outs_named_or_not(tmp_path: Path, real_dvc, monkeypatch) -> None:
    """Real dvc and a local remote: a bare pull lands the root's out and the
    nested pipeline's two, one at the root through `wdir: ..`, and counts
    them; each pulled by name lands too.
    Mutation: read the root lock only -> the bare pull lands `top.txt` alone, red."""
    ws = tmp_path / "ws"
    _put(ws, "dvc.yaml", _stage("top", "top.txt"))
    _put(ws, "sub/dvc.yaml", "stages:\n  build:\n    cmd: run\n    outs:\n    - out.txt\n"
                             "  up:\n    wdir: ..\n    cmd: run\n    outs:\n    - from_sub.txt\n")
    files = {"top.txt": "top\n", "sub/out.txt": "out\n", "from_sub.txt": "up\n"}
    for rel, text in files.items():
        _put(ws, rel, text)
    _git(["init", "-b", "main", str(ws)])
    real_dvc(["init", "-q"], cwd=ws, check=True)
    real_dvc(["remote", "add", "-d", "storage", str(tmp_path / "remote")], cwd=ws, check=True)
    real_dvc(["commit", "-f"], cwd=ws, check=True)  # writes both locks, never runs a cmd
    assert (ws / "sub" / "dvc.lock").is_file()
    real_dvc(["push"], cwd=ws, check=True)
    ops = _real_ops(real_dvc, monkeypatch)

    for rel in files:
        (ws / rel).unlink()
    reporter = RecordingReporter()
    summary = data_pull(ws, targets=None, dvc_ops=ops, fast_sync_ops=_FakeFastSyncOps(), reporter=reporter)
    assert summary.error_count == 0, reporter.events_of("error")
    assert summary.targets_pulled == 3
    assert {rel: (ws / rel).read_text() for rel in files} == files

    for cached in (ws / ".dvc" / "cache").rglob("*"):
        if cached.is_file():
            os.chmod(cached, stat.S_IWRITE)  # dvc leaves its cache read-only, and Windows won't delete a read-only file
    shutil.rmtree(ws / ".dvc" / "cache")  # so each comes from the remote, by a `dvc pull` of its own path
    for rel in files:
        (ws / rel).unlink()
    fast = _FakeFastSyncOps()
    fast.fallback_all = True
    summary = data_pull(ws, targets=list(files), dvc_ops=ops, fast_sync_ops=fast, reporter=reporter)
    assert summary.error_count == 0, reporter.events_of("error")
    assert {rel: (ws / rel).read_text() for rel in files} == files


def test_a_pull_of_a_nested_out_with_no_default_remote_is_refused(project: Path) -> None:
    """A nested out's bytes come from the project's own remote, as a root
    out's do, so with none set and an empty cache the pull says how to set
    one before dvc runs. Mutation: count only the root lock's outs -> dvc is
    asked and the pull reports a tick, red."""
    from mintd.errors import MintdError

    _put(project, ".dvc/config", f'[remote "{REMOTE}"]\n    url = s3://b/p\n')

    for targets in (["sub/out.txt"], ["from_sub.txt"]):
        with pytest.raises(MintdError, match="no default DVC remote"):
            _pull(project, targets, lands=True)


# -- check ------------------------------------------------------------------------


def test_check_accepts_a_declared_output_a_nested_pipeline_produces(tmp_path: Path) -> None:
    """Mutation: judge delivery from the root lock alone -> `sub/out.txt` is
    "not a DVC-tracked output", an error that blocks a release, red."""
    stage_dvc_project(tmp_path, declared=("sub/out.txt", "from_sub.txt"))
    _put(tmp_path, "sub/dvc.yaml", "stages:\n  build:\n    cmd: run\n    outs:\n    - out.txt\n"
                                   "  up:\n    wdir: ..\n    cmd: run\n    outs:\n    - from_sub.txt\n")
    _put(tmp_path, "sub/dvc.lock", _lock(("build", "out.txt"), ("up", "from_sub.txt")).replace(REMOTE, "storage"))

    assert check_project(tmp_path) == []


def test_check_names_the_nested_lock_it_could_not_read(tmp_path: Path) -> None:
    """No stage has a dep, so only the delivery step reads the locks: a
    `sub/dvc.lock` whose out records no hash is named as the file to fix.
    Mutation: always name the root dvc.lock -> the user is sent to a file
    that is whole, red."""
    stage_dvc_project(tmp_path)
    _put(tmp_path, "sub/dvc.yaml", _stage("build", "out.txt"))
    _put(tmp_path, "sub/dvc.lock", "schema: '2.0'\nstages:\n  build:\n    cmd: run\n    outs:\n    - path: out.txt\n")
    with pytest.raises(PointerCutShort):
        parse_dvc_lock_outs(tmp_path, "storage", base="sub")

    unreadable = [f for f in check_project(tmp_path) if f.kind == "dvc_state_unreadable" and f.section == "producer"]

    assert [f.source for f in unreadable] == [tmp_path / "sub" / "dvc.lock"]
    assert "could not read sub/dvc.lock: " in unreadable[0].message


# -- the repo file cache ------------------------------------------------------------


def test_cache_push_counts_a_nested_lock_s_outs_as_dvc_tracked(project: Path) -> None:
    """`cache push` refuses a file DVC tracks; a nested pipeline's outs are in
    that set. Mutation: read the root lock only -> `{"top.txt"}`, red."""
    assert _cache_ops.dvc_tracked_paths(project, REMOTE) == set(EVERY)


def test_a_nested_out_under_cache_is_refused(tmp_path: Path) -> None:
    """`sub/dvc.yaml`'s `wdir: ..` stage writes `cache/x`, whose key would sit
    in the repo file cache's own namespace. The `cloud:` block is needed: an
    out with no version ID has no path key to collide.
    Mutation: read the root lock only -> no refusal, red."""
    (tmp_path / ".dvc").mkdir()
    _put(tmp_path, "sub/dvc.yaml", "stages:\n  up:\n    wdir: ..\n    cmd: run\n    outs:\n    - cache/x\n")
    _put(tmp_path, "sub/dvc.lock", _lock(("up", "cache/x")))

    with pytest.raises(CacheCollisionError, match="cache/x"):
        guard_no_dvc_outs_under_cache(tmp_path, REMOTE)


# -- a nested pipeline `.dvcignore` excludes, for the readers that don't ask dvc -----------
#
# `check` and the repo file cache hold no dvc to ask, so they read every nested
# lock, one dvc ignores included. Each test below pins what that means today.


def _ignored(project: Path) -> None:
    _put(project, ".dvcignore", "/deep/\n")


def test_known_cache_push_counts_an_ignored_pipeline_s_out_as_dvc_tracked(project: Path) -> None:
    """Known: `cache push` and `cache pull` refuse a file an ignored nested
    pipeline's lock tracks, though dvc no longer does. Loud, and on the safe
    side: the file is not uploaded or overwritten."""
    _ignored(project)

    assert "deep/er/d.txt" in _cache_ops.dvc_tracked_paths(project, REMOTE)


def test_known_an_ignored_pipeline_s_out_under_cache_trips_the_guard(tmp_path: Path) -> None:
    """Known: the cache lane's namespace guard counts an ignored nested
    pipeline's out at `cache/x`."""
    (tmp_path / ".dvc").mkdir()
    _put(tmp_path, ".dvcignore", "/old/\n")
    _put(tmp_path, "old/dvc.yaml", "stages:\n  up:\n    wdir: ..\n    cmd: run\n    outs:\n    - cache/x\n")
    _put(tmp_path, "old/dvc.lock", _lock(("up", "cache/x")))

    with pytest.raises(CacheCollisionError, match="cache/x"):
        guard_no_dvc_outs_under_cache(tmp_path, REMOTE)


def test_known_a_damaged_lock_in_an_ignored_pipeline_stops_the_cache_lane_and_is_a_check_error(tmp_path: Path) -> None:
    """Known: a damaged `dvc.lock` in an ignored nested pipeline stops `cache
    push`, and `check` reports it (in a project that declares outputs), each
    naming the file."""
    stage_dvc_project(tmp_path)
    _put(tmp_path, ".dvcignore", "/old/\n")
    _put(tmp_path, "old/dvc.yaml", _stage("d", "d.txt"))
    _put(tmp_path, "old/dvc.lock", DAMAGED)

    with pytest.raises(PointerCutShort, match="dvc.lock"):
        _cache_ops.dvc_tracked_paths(tmp_path, "storage")
    unreadable = [f for f in check_project(tmp_path) if f.kind == "dvc_state_unreadable" and f.section == "producer"]
    assert [f.source for f in unreadable] == [tmp_path / "old" / "dvc.lock"]


@pytest.mark.xfail(strict=True, reason="check accepts a declared output only an ignored nested pipeline produces")
def test_check_refuses_a_declared_output_only_an_ignored_nested_pipeline_produces(tmp_path: Path) -> None:
    """dvc reads no pipeline `.dvcignore` excludes, so it never pushes that
    pipeline's out, and an importer can't get it: `check` should say so. It
    has no dvc to ask, reads the lock, and passes the output."""
    stage_dvc_project(tmp_path, declared=("old/d.txt",))
    _put(tmp_path, ".dvcignore", "/old/\n")
    _put(tmp_path, "old/dvc.yaml", _stage("d", "d.txt"))
    _put(tmp_path, "old/dvc.lock", _lock(("d", "d.txt")).replace(REMOTE, "storage"))

    assert [f for f in check_project(tmp_path) if f.severity == "error"]


@pytest.mark.xfail(strict=True, reason="a stale root lock entry is not skipped while a nested pipeline can't be loaded")
def test_a_stale_root_entry_is_skipped_while_a_nested_pipeline_cannot_be_loaded(tmp_path: Path, real_dvc, monkeypatch) -> None:
    """Real dvc. The root `foreach` shrank to `[p]` and its lock still holds
    `fan@q`; `sub/dvc.yaml` needs a vars file that is itself DVC-tracked, so a
    fresh clone lacks it until the first pull. dvc then can't list every
    pipeline's stages, no lock is sorted by its names, and the first pull
    fails on `f_q.csv` (the second, with the vars file landed, succeeds). The
    root's own names would still sort the root lock."""
    ws = tmp_path / "ws"
    _put(ws, "dvc.yaml", "stages:\n  fan:\n    foreach: [p]\n    do:\n      cmd: run\n      outs:\n      - f_${item}.csv\n")
    _put(ws, "dvc.lock", _lock(("fan@p", "f_p.csv"), ("fan@q", "f_q.csv")))
    _put(ws, "sub/dvc.yaml", "vars:\n- cfg.yaml\n" + _stage("d", "d.txt"))
    _put(ws, "sub/dvc.lock", _lock(("d", "d.txt")))
    real_dvc(["init", "-q", "--no-scm"], cwd=ws, check=True)

    names = _dvc_stage_names(ws, _real_ops(real_dvc, monkeypatch))

    assert _paths(partition_pipeline_outs(ws, REMOTE, declared=names)[1]) == ["f_p.csv", "sub/d.txt"]
