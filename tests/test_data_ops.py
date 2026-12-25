from __future__ import annotations

import hashlib
import pytest
from pathlib import Path
from mintd._dvc_ops import DvcFetchError, DvcPullError, pull_retry_hint
from mintd._dvc_state import EMPTY_DIR_MD5, DvcFileEntry, DvcOut, cache_path_for, dir_manifest_md5, dvc_cache_dir
from mintd._fast_sync_ops import ensure_dir_manifest
from mintd.model import FastPullResult
from mintd.data_ops import (
    _out_aggregate_bytes,
    _pull_isolating_failures,
    _pull_targets_with_import_rescue,
    data_add,
    data_pull,
    data_push,
    data_remove,
    data_verify,
)
from tests._fakes.dvc_ops import DvcPullCall, _FakeDvcOps
from tests._fakes.fast_sync_ops import _FakeFastSyncOps
from tests._fakes.reporter import RecordingReporter


@pytest.fixture(autouse=True)
def _the_project_names_its_default_remote(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    """dvc pulls and pushes a project's own data only through its default remote, and refuses
    without one; every lab repo names one. These tests drive data_pull and data_push with
    doubles, in that shape. A test that runs real dvc makes its own project (`dvc init`
    refuses a folder that already holds `.dvc`)."""
    if "real_dvc" in request.fixturenames:
        return
    (tmp_path / ".dvc").mkdir(exist_ok=True)
    (tmp_path / ".dvc" / "config").write_text('[core]\n    remote = origin\n[remote "origin"]\n    url = s3://b/p\n')


def test_data_pull_default_never_issues_a_blanket_dvc_pull(tmp_path: Path) -> None:
    """A pull-all reaches ``dvc pull`` SCOPED to what discovery found, never
    ``targets=None``.

    This test used to assert the opposite -- ``DvcPullCall(targets=None)`` --
    because it omitted ``fast_sync_ops`` and so landed in ``data_pull``'s
    degraded branch, which issue18 deleted. That blanket pull is the one the
    function's own docstring calls out as hitting DVC 3.66.1's cache-write bug
    on version_aware buckets, so pinning it was pinning the defect.

    Mutation: restore ``targets=targets`` (the request shape) in place of the
    discovered list at the fallback pull -> this test fails with
    ``targets=None != ['a.dvc']``. Observed while writing it: with
    ``fast_sync_ops`` omitted the call now raises ``TypeError: data_pull()
    missing 1 required keyword-only argument: 'fast_sync_ops'``.
    """
    (tmp_path / "a.dvc").write_text("outs:\n  - md5: " + "a" * 32 + "\n    path: a\n")
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.fallback_all = True
    data_pull(tmp_path, dvc_ops=fake, fast_sync_ops=fast_fake)
    assert len(fake.pull_calls) == 1
    assert fake.pull_calls[0] == DvcPullCall(
        cwd=tmp_path, targets=["a.dvc"], remote=None, jobs=None,
    )


def test_data_pull_with_targets_passes_them(tmp_path: Path) -> None:
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.fallback_all = True
    data_pull(
        tmp_path, targets=["data/a", "data/b"], dvc_ops=fake,
        fast_sync_ops=fast_fake,
    )
    assert fake.pull_calls[0].targets == ["data/a", "data/b"]


def test_data_pull_fast_sync_success_runs_dvc_checkout(tmp_path: Path) -> None:
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.result = FastPullResult(success=True, fallback_targets=[])
    data_pull(tmp_path, targets=["a"], dvc_ops=fake, fast_sync_ops=fast_fake)
    assert fake.pull_calls == []
    assert len(fake.checkout_calls) == 1
    assert fake.checkout_calls[0].targets == ["a"]


def test_data_pull_fast_sync_partial_runs_dvc_pull_on_fallback(tmp_path: Path) -> None:
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    # 2 files, 1 success (fast), 1 fallback
    fast_fake.result = FastPullResult(
        success=False,
        synced_count=1,
        fallback_targets=["data/raw.csv"],
    )
    targets = ["data/fast.csv", "data/raw.csv"]
    data_pull(tmp_path, targets=targets, dvc_ops=fake, fast_sync_ops=fast_fake)
    assert len(fake.pull_calls) == 1
    assert fake.pull_calls[0].targets == ["data/raw.csv"]
    assert len(fake.checkout_calls) == 1
    assert fake.checkout_calls[0].targets == ["data/fast.csv"]


def test_data_pull_fast_sync_raises_falls_back(tmp_path: Path) -> None:
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.raises = RuntimeError("boom")
    data_pull(tmp_path, targets=["a"], dvc_ops=fake, fast_sync_ops=fast_fake)
    assert len(fake.pull_calls) == 1
    assert fake.pull_calls[0].targets == ["a"]


def test_data_pull_no_targets_discovers_and_routes_through_fast_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slice 26: when targets=None, data_pull discovers .dvc files and
    routes through fast-sync (was: skipped fast-sync, hit DVC cache-write
    bug for version_aware buckets)."""
    monkeypatch.setattr(
        "mintd.data_ops.discover_all_outs",
        lambda _p: ["a.dvc", "b.dvc"],
    )
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    data_pull(tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)
    # Fast-sync invoked with the discovered targets.
    assert len(fast_fake.calls) == 1
    assert fast_fake.calls[0].targets == ["a.dvc", "b.dvc"]
    # Default fast-fake returns success=False, fallback_targets=[] —
    # meaning no fallback dvc pull and no checkout to do.
    assert fake.pull_calls == []


def test_data_pull_reads_a_remote_named_in_another_case_as_dvc_does(tmp_path: Path) -> None:
    """dvc looks remote names up lowercased, and mintd's reader keeps them so: `--remote Origin`
    is the remote `origin`. Mutation that must redden this: pass the name on as given."""
    (tmp_path / "a.dvc").write_text("outs:\n- md5: 0123456789abcdef0123456789abcdef\n  path: a\n")
    fast_fake = _FakeFastSyncOps()
    data_pull(tmp_path, targets=None, dvc_ops=_FakeDvcOps(), fast_sync_ops=fast_fake, remote="Origin")
    assert fast_fake.calls[0].remote_name == "origin"


def test_data_pull_no_targets_empty_repo_returns_early(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empty discovery → no fast-sync, no dvc pull, just log + return."""
    monkeypatch.setattr("mintd.data_ops.discover_all_outs", lambda _p: [])
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    data_pull(tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)
    assert fast_fake.calls == []
    assert fake.pull_calls == []


def test_data_pull_requires_fast_sync_ops() -> None:
    """``fast_sync_ops`` is required and its type carries no ``| None``.

    Replaces ``test_data_pull_no_targets_no_fast_sync_falls_through_to_dvc_pull``,
    which existed to FREEZE the degraded branch ("unchanged behavior for the
    no-fast-sync case"). issue18 deleted that branch, so the pin inverts:
    there is no longer a no-fast-sync case to have behaviour.

    A signature assertion and not a behavioural one on purpose. ``data_pull``
    does not type-check at runtime, and passing ``None`` today does NOT raise:
    ``hasattr(None, "set_progress")`` is False, ``None.try_fast_pull`` raises
    ``AttributeError``, and ``data_pull``'s ``except Exception`` around the
    fast-sync call swallows it into the crash-recovery lane. So a leftover
    ``None`` would pass a behavioural test quietly. Observed: with
    ``fast_sync_ops=None`` the call returns a ``PullSummary`` rather than
    raising.

    Mutation: restore the ``| None = None`` default -> both assertions fail.
    """
    import inspect

    param = inspect.signature(data_pull).parameters["fast_sync_ops"]
    assert param.default is inspect.Parameter.empty, (
        "fast_sync_ops must be required; a default reopens the degraded lane"
    )
    assert "None" not in str(param.annotation), (
        f"fast_sync_ops annotation still admits None: {param.annotation}"
    )


def test_data_push_calls_dvc_ops_push(tmp_path: Path) -> None:
    fake = _FakeDvcOps()
    data_push(tmp_path, dvc_ops=fake)
    assert len(fake.push_calls) == 1


def test_data_push_with_remote_passes_it(tmp_path: Path) -> None:
    fake = _FakeDvcOps()
    data_push(tmp_path, dvc_ops=fake, remote="origin")
    assert fake.push_calls[0].remote == "origin"


def test_data_push_with_targets_passes_them(tmp_path: Path) -> None:
    fake = _FakeDvcOps()
    data_push(tmp_path, targets=["data/a.dvc"], dvc_ops=fake)
    assert fake.push_calls[0].targets == ["data/a.dvc"]


def test_data_push_default_targets_none(tmp_path: Path) -> None:
    fake = _FakeDvcOps()
    data_push(tmp_path, dvc_ops=fake)
    assert fake.push_calls[0].targets is None


def test_data_add_returns_dvc_path(tmp_path: Path) -> None:
    fake = _FakeDvcOps()
    path = tmp_path / "raw.csv"
    path.write_text("data")
    produced = data_add(path, project_path=tmp_path, dvc_ops=fake)
    assert produced == tmp_path / "raw.csv.dvc"
    assert (tmp_path / "raw.csv.dvc").exists()


def test_data_verify_returns_status_map(tmp_path: Path) -> None:
    fake = _FakeDvcOps()
    fake.status_result = {"a.csv": "clean", "b.csv": "dirty"}
    status_map = data_verify(tmp_path, dvc_ops=fake)
    assert status_map == {"a.csv": "clean", "b.csv": "dirty"}


def test_data_verify_with_targets_filters(tmp_path: Path) -> None:
    fake = _FakeDvcOps()
    data_verify(tmp_path, targets=["a.csv"], dvc_ops=fake)
    assert fake.status_calls[0].targets == ["a.csv"]


def test_data_remove_calls_dvc_ops_remove(tmp_path: Path) -> None:
    fake = _FakeDvcOps()
    data_remove("raw.csv.dvc", project_path=tmp_path, dvc_ops=fake)
    assert fake.remove_calls[0].name == "raw.csv.dvc"


def test_data_pull_records_a_dvc_pull_error_instead_of_raising(tmp_path: Path) -> None:
    """S2: a failing `dvc pull` is a per-target failure in the summary, not
    an exception out of data_pull (the CLI's error_count branch renders it).
    Was `test_data_pull_propagates_dvc_pull_error`, which pinned the raise."""
    fake = _FakeDvcOps()
    fake.pull_raises = DvcPullError("nope")
    fast_fake = _FakeFastSyncOps()
    fast_fake.fallback_all = True
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=["data/a"], dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    assert summary.error_count == 1
    assert [e[1] for e in rep.events_of("error")] == ["cannot pull data/a: nope"]
    assert rep.events_of("error")[0][2] == pull_retry_hint("data/a")


def test_data_pull_all_fell_back_skips_checkout(tmp_path: Path) -> None:
    """When fast-sync handled nothing, data_pull must NOT call dvc_ops.checkout
    (otherwise it would try to materialize uncached targets and crash). Only
    dvc_ops.pull runs, for every target."""
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.result = FastPullResult(
        success=False, synced_count=0, fallback_targets=["A", "B"]
    )
    data_pull(tmp_path, targets=["A", "B"], dvc_ops=fake, fast_sync_ops=fast_fake)
    assert fake.checkout_calls == []
    assert len(fake.pull_calls) == 1
    assert fake.pull_calls[0].targets == ["A", "B"]


def test_data_pull_partial_pull_failure_still_keeps_synced_checkout(tmp_path: Path) -> None:
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.result = FastPullResult(
        success=False, synced_count=1, fallback_targets=["B"]
    )
    fake.pull_raises = DvcPullError("network")
    summary = data_pull(tmp_path, targets=["A", "B"], dvc_ops=fake, fast_sync_ops=fast_fake)
    # checkout MUST have been called for the synced target before the pull blew up.
    assert len(fake.checkout_calls) == 1
    assert fake.checkout_calls[0].targets == ["A"]
    assert summary.error_count == 1  # B, recorded rather than raised (S2)


def test_data_pull_pull_all_skips_catch_all_when_dvc_yaml_has_no_lock_outs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SLICE-42: the catch-all triggers on uncovered ``dvc.lock`` stage outs,
    NOT on ``dvc.yaml`` existence. A ``dvc.yaml`` with no ``dvc.lock`` (so no
    resolved stage outs) must NOT trigger a ``dvc pull(targets=None)`` that
    would re-pull everything fast-sync already handled."""
    monkeypatch.setattr(
        "mintd.data_ops.discover_all_outs",
        lambda _p: ["a.dvc"],
    )
    (tmp_path / "dvc.yaml").write_text("stages:\n  foo:\n    cmd: x\n", encoding="utf-8")
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.result = FastPullResult(success=True, synced_count=1, fallback_targets=[])
    data_pull(tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)
    # Fast-sync runs on the discovered .dvc list...
    assert fast_fake.calls[0].targets == ["a.dvc"]
    # ...and NO catch-all dvc pull runs (no uncovered stage outs).
    assert fake.pull_calls == []


def test_data_pull_pull_all_skips_dvc_yaml_catch_when_no_dvc_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No dvc.yaml present → no catch-all dvc pull. Avoids re-pulling
    everything that fast-sync already handled."""
    monkeypatch.setattr(
        "mintd.data_ops.discover_all_outs",
        lambda _p: ["a.dvc"],
    )
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    data_pull(tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)
    # No dvc.yaml → no extra catch-all dvc pull.
    pull_calls_without_targets = [c for c in fake.pull_calls if c.targets is None]
    assert pull_calls_without_targets == []


def test_data_pull_pull_all_with_only_empty_dvc_yaml_skips_catch_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repo with an empty/stages-less dvc.yaml and no dvc.lock: fast-sync has
    nothing to do AND there are no uncovered stage outs, so the catch-all dvc
    pull is skipped (no targets=None re-pull)."""
    monkeypatch.setattr("mintd.data_ops.discover_all_outs", lambda _p: [])
    (tmp_path / "dvc.yaml").write_text("stages: {}\n", encoding="utf-8")
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    data_pull(tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)
    # No fast-sync call (nothing to sync) and no uncovered outs → no dvc pull.
    assert fast_fake.calls == []
    assert fake.pull_calls == []


def test_data_pull_fast_sync_raises_pull_all_falls_back_to_scoped_dvc_pull(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When pull-all was requested and fast-sync raises, the fallback
    dvc pull is SCOPED to the discovered .dvc targets plus dvc.lock stage
    outs — never targets=None, which would re-validate version-aware outs
    through plain dvc pull's rehash-on-pull pathology (pull-all audit)."""
    monkeypatch.setattr(
        "mintd.data_ops.discover_all_outs",
        lambda _p: ["a.dvc", "b.dvc"],
    )
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.raises = RuntimeError("boom")
    data_pull(tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)
    assert len(fake.pull_calls) == 1
    assert fake.pull_calls[0].targets == ["a.dvc", "b.dvc"]


def test_data_pull_fast_sync_raises_pull_all_includes_stage_outs_in_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pull-all + fast-sync raises: dvc.lock stage outs (all_pipeline —
    including non-fast-syncable ones) join the scoped fallback pull, so
    dropping targets=None doesn't silently drop pipeline stages."""
    stage_out = DvcOut(
        target="data/final/b.parquet", path="data/final/b.parquet",
        md5="b" * 32, is_dir=False, version_id=None,
    )
    monkeypatch.setattr("mintd.data_ops.discover_all_outs", lambda _p: ["a.dvc"])
    monkeypatch.setattr(
        "mintd.data_ops.partition_pipeline_outs",
        lambda _p, _r, **_kw: ([], [stage_out]),
    )
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.raises = RuntimeError("boom")
    data_pull(tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)
    assert [c.targets for c in fake.pull_calls] == [["a.dvc"], ["data/final/b.parquet"]]


def test_data_pull_fast_sync_handles_pipeline_only_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pipeline-only project (no .dvc files): fast-sync receives the 6
    version-aware pipeline outs discovered from dvc.lock and dvc_ops.checkout
    materializes them. SLICE-42: because every stage out is fast-syncable
    there are NO uncovered outs, so the catch-all dvc pull is skipped — it must
    NOT re-pull (targets=None) what fast-sync already cached. This is the
    regression behind a large pipeline-only product's hang."""
    import shutil
    fixture = Path("tests/fixtures/pipeline_project")
    shutil.copytree(fixture, tmp_path / "project")
    project = tmp_path / "project"

    monkeypatch.setattr("mintd.data_ops.discover_all_outs", lambda _p: [])

    fake, fast_fake = _synced_fakes(project, synced_count=6)
    data_pull(project, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)

    assert len(fast_fake.calls) == 1
    assert fast_fake.calls[0].pipeline_outs is not None
    assert len(fast_fake.calls[0].pipeline_outs) == 6

    assert len(fake.checkout_calls) == 1
    checkout_targets = fake.checkout_calls[0].targets or []
    assert all(t.startswith("data/final/") for t in checkout_targets)
    assert len(checkout_targets) == 6

    # All 6 stage outs were fast-synced → no uncovered outs → no catch-all pull.
    assert fake.pull_calls == []


def test_data_pull_fast_sync_handles_mixed_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mixed project: one .dvc file AND the pipeline fixture's dvc.lock.
    Both groups reach fast-sync and both land in the checkout set. (The
    per-call argv grouping — all-.dvc vs all-bare, never mixed — is owned
    by test_data_pull_checkout_never_mixes_dvc_and_stage_out_targets.)"""
    import shutil
    fixture = Path("tests/fixtures/pipeline_project")
    shutil.copytree(fixture, tmp_path / "project")
    project = tmp_path / "project"

    monkeypatch.setattr("mintd.data_ops.discover_all_outs", lambda _p: ["a.dvc"])

    fake, fast_fake = _synced_fakes(project, synced_count=7)
    data_pull(project, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)

    assert len(fast_fake.calls) == 1
    assert fast_fake.calls[0].targets == ["a.dvc"]
    assert fast_fake.calls[0].pipeline_outs is not None
    assert len(fast_fake.calls[0].pipeline_outs) == 6

    checked_out = {t for c in fake.checkout_calls for t in (c.targets or [])}
    assert "a.dvc" in checked_out
    assert sum(1 for t in checked_out if t.startswith("data/final/")) == 6


# ---------- regression: total_bytes from files-format .dvc targets ----------


def test_out_aggregate_bytes_sums_files_for_files_format() -> None:
    """Files-format dir-outs: top-level out.size is the manifest size,
    not the aggregate. Aggregate must sum per-file sizes — otherwise the
    progress bar undershoots actual bytes-on-the-wire (seen on a large
    product: ~60 GB pulled but bar showed a small fraction)."""
    out = DvcOut(
        target="data/big",
        path="data/big",
        md5="",
        is_dir=True,
        is_files_format=True,
        size=128,  # manifest size, not aggregate
        files=[
            DvcFileEntry("aaa", "a.parquet", size=20_000_000),
            DvcFileEntry("bbb", "b.parquet", size=30_000_000),
            DvcFileEntry("ccc", "c.parquet", size=10_000_000),
        ],
    )
    assert _out_aggregate_bytes(out) == 60_000_000


def test_out_aggregate_bytes_uses_size_for_single_file_out() -> None:
    out = DvcOut(target="data/x", path="data/x", md5="m", is_dir=False, size=4096)
    assert _out_aggregate_bytes(out) == 4096


def test_out_aggregate_bytes_uses_size_for_md5_dir_out() -> None:
    """md5-keyed dirs (non-files-format) carry the aggregate in out.size
    directly — DvcOut.size is the sum from the manifest, not just the
    manifest's own bytes."""
    out = DvcOut(
        target="data/md5dir",
        path="data/md5dir",
        md5="aaa.dir",
        is_dir=True,
        is_files_format=False,
        size=12_345,
    )
    assert _out_aggregate_bytes(out) == 12_345


def test_data_pull_total_bytes_sums_files_format_for_dvc_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: ``data_pull`` summed ``out.size`` for .dvc targets
    even when the out was files-format — DVC's top-level ``size:`` for
    those is just the manifest bytes (slice 27). PullSummary.total_bytes
    must reflect the aggregate (sum of files[].size), matching how
    pipeline_outs are already summed."""
    project = tmp_path
    # Files-format .dvc with three per-file entries:
    (project / "data").mkdir()
    dvc_file = project / "data" / "big.dvc"
    dvc_file.write_text(
        "outs:\n"
        "  - path: big\n"
        "    size: 128\n"  # manifest size — should NOT be the total
        "    files:\n"
        "      - relpath: a.parquet\n        md5: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n        size: 20000000\n"
        "        cloud:\n          origin:\n            version_id: v1\n"
        "      - relpath: b.parquet\n        md5: bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n        size: 30000000\n"
        "        cloud:\n          origin:\n            version_id: v2\n"
        "      - relpath: c.parquet\n        md5: cccccccccccccccccccccccccccccccc\n        size: 10000000\n"
        "        cloud:\n          origin:\n            version_id: v3\n"
    )

    monkeypatch.setattr("mintd.data_ops.partition_pipeline_outs", lambda _p, _r, **_kw: ([], []))

    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.result = FastPullResult(success=True, synced_count=1, fallback_targets=[])

    summary = data_pull(
        project,
        targets=["data/big.dvc"],
        dvc_ops=fake,
        fast_sync_ops=fast_fake,
    )

    assert summary.total_bytes == 60_000_000, (
        f"expected sum of per-file sizes (60M), got {summary.total_bytes} "
        "— files-format dir-outs from .dvc targets must aggregate via files[].size"
    )


@pytest.mark.parametrize("raw_target", ["data/foo.csv/", ".\\data\\foo.csv"])
def test_data_pull_total_bytes_counts_denormalized_targets(
    raw_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: the total-bytes pre-pass used the raw target string
    while classify_targets normalizes, so a trailing-slash or backslash
    target fast-synced fine but the progress total (and
    PullSummary.total_bytes) reported 0."""
    project = tmp_path
    (project / "data").mkdir()
    (project / "data" / "foo.csv.dvc").write_text(
        "outs:\n  - path: foo.csv\n    md5: cafecafecafecafecafecafecafecafe\n    size: 1234\n"
    )

    monkeypatch.setattr("mintd.data_ops.partition_pipeline_outs", lambda _p, _r, **_kw: ([], []))

    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.result = FastPullResult(success=True, synced_count=1, fallback_targets=[])

    summary = data_pull(
        project,
        targets=[raw_target],
        dvc_ops=fake,
        fast_sync_ops=fast_fake,
    )

    assert summary.total_bytes == 1234


# ---------- SLICE-42: catch-all dvc pull scoped to uncovered stage outs ----------


def test_data_pull_skips_catch_all_when_no_dvc_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression from a large product with a stages-less dvc.yaml (vars/docs only),
    NO dvc.lock, and version-aware .dvc files handled by fast-sync. The
    catch-all must be skipped entirely — never dvc pull(targets=None) — so the
    248 already-fast-synced outs aren't re-pulled (the multi-GB hang)."""
    monkeypatch.setattr(
        "mintd.data_ops.discover_all_outs",
        lambda _p: ["temp/a.csv.dvc", "temp/b.dta.dvc"],
    )
    (tmp_path / "dvc.yaml").write_text("vars:\n  - dvc_vars.yaml\n", encoding="utf-8")
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.result = FastPullResult(success=True, synced_count=2, fallback_targets=[])
    data_pull(tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)

    # Fast-sync handled the .dvc files; checkout materialized them.
    assert fast_fake.calls[0].targets == ["temp/a.csv.dvc", "temp/b.dta.dvc"]
    assert fake.checkout_calls[0].targets == ["temp/a.csv.dvc", "temp/b.dta.dvc"]
    # No dvc.lock → no uncovered stage outs → NO catch-all pull at all.
    assert fake.pull_calls == []


def test_data_pull_catch_all_pulls_only_uncovered_pipeline_outs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pipeline product with one version-aware stage out (fast-synced) and
    one without a cloud version_id: the catch-all dvc pull fires for ONLY the
    uncovered target, never targets=None and never the covered one."""
    covered = DvcOut(
        target="data/final/a.parquet", path="data/final/a.parquet",
        md5="a", is_dir=False, version_id="v1",
    )
    uncovered = DvcOut(
        target="data/final/b.parquet", path="data/final/b.parquet",
        md5="b", is_dir=False, version_id=None,
    )
    monkeypatch.setattr("mintd.data_ops.discover_all_outs", lambda _p: [])
    monkeypatch.setattr(
        "mintd.data_ops.partition_pipeline_outs",
        lambda _p, _r, **_kw: ([covered], [covered, uncovered]),
    )
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.result = FastPullResult(success=True, synced_count=1, fallback_targets=[])
    data_pull(tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)

    assert len(fake.pull_calls) == 1
    assert fake.pull_calls[0].targets == ["data/final/b.parquet"]


def test_data_pull_catch_all_excludes_fallback_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version-aware stage out routed to result.fallback_targets is pulled
    once (the fallback pull at L185), and the catch-all must NOT pull it
    again — it's already in `covered`, so `uncovered` is empty."""
    out = DvcOut(
        target="data/final/a.parquet", path="data/final/a.parquet",
        md5="a" * 32, is_dir=False, version_id="v1",
    )
    monkeypatch.setattr("mintd.data_ops.discover_all_outs", lambda _p: [])
    monkeypatch.setattr(
        "mintd.data_ops.partition_pipeline_outs",
        lambda _p, _r, **_kw: ([out], [out]),
    )
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.result = FastPullResult(
        success=False, synced_count=0, fallback_targets=["data/final/a.parquet"],
    )
    data_pull(tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)

    # Pulled exactly once — the fallback pull — never a second catch-all pull.
    assert len(fake.pull_calls) == 1
    assert fake.pull_calls[0].targets == ["data/final/a.parquet"]


# ---------- degraded pulls: checkout what fast-sync already cached ----------


_MD5_CACHED = "aa" + "0" * 30
_MD5_MISSING = "bb" + "0" * 30
_FF_BLOB_A = "a1" * 16  # not all digits: YAML reads 32 bare digits as a number
_FF_BLOB_B = "b2" * 16


def _write_single_file_dvc(project: Path, rel: str, md5: str) -> str:
    """Write a minimal single-file .dvc for ``rel``; return its target string."""
    dvc = project / f"{rel}.dvc"
    dvc.parent.mkdir(parents=True, exist_ok=True)
    dvc.write_text(
        f"outs:\n  - path: {Path(rel).name}\n    md5: {md5}\n    size: 4\n"
    )
    return f"{rel}.dvc"


def _write_files_format_dvc(
    project: Path, rel: str, entries: list[tuple[str, str]]
) -> str:
    """Write a files-format dir-out .dvc (per-file cloud version_ids, no
    top-level md5 — the slice 27 shape); return its target string."""
    lines = [
        "outs:",
        f"  - path: {Path(rel).name}",
        "    size: 128",
        "    files:",
    ]
    for i, (relpath, md5) in enumerate(entries, start=1):
        lines += [
            f"      - relpath: {relpath}",
            f"        md5: {md5}",
            "        size: 4",
            "        cloud:",
            "          origin:",
            f"            version_id: v{i}",
        ]
    dvc = project / f"{rel}.dvc"
    dvc.parent.mkdir(parents=True, exist_ok=True)
    dvc.write_text("\n".join(lines) + "\n")
    return f"{rel}.dvc"


def _seed_cache(project: Path, md5: str, content: bytes = b"data") -> None:
    """Drop a blob into the project's DVC cache at DVC's files/md5 layout."""
    blob = cache_path_for(project / ".dvc" / "cache", md5)
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(content)


def _two_target_project(project: Path) -> tuple[str, str]:
    """One .dvc whose blob is in cache, one whose blob is not."""
    cached = _write_single_file_dvc(project, "data/cached.csv", _MD5_CACHED)
    missing = _write_single_file_dvc(project, "data/missing.csv", _MD5_MISSING)
    _seed_cache(project, _MD5_CACHED)
    return cached, missing


def _degraded_fakes(**result_kwargs) -> tuple[_FakeDvcOps, _FakeFastSyncOps]:
    """The standard degraded-pull fixture pair: a recording DvcOps fake plus
    a fast-sync fake returning a failed FastPullResult built from
    ``result_kwargs``."""
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.result = FastPullResult(success=False, **result_kwargs)
    return fake, fast_fake


def _synced_fakes(
    workspace: Path, synced_count: int
) -> tuple[_FakeDvcOps, _FakeFastSyncOps]:
    """The healthy fast-sync fixture pair: a DvcOps fake whose checkout
    materializes into ``workspace``, plus a fast-sync fake reporting
    ``synced_count`` synced targets and no fallback. Tests flip exactly one
    knob on top (e.g. ``fake.checkout_materializes = False``) so the axis
    under test stays visible."""
    fake = _FakeDvcOps()
    fake.workspace = workspace
    fast_fake = _FakeFastSyncOps()
    fast_fake.result = FastPullResult(
        success=True, synced_count=synced_count, fallback_targets=[],
    )
    return fake, fast_fake


def _crashing_fakes(workspace: Path) -> tuple[_FakeDvcOps, _FakeFastSyncOps]:
    """The crash-branch fixture pair: fast-sync raises mid-run; the DvcOps
    fake still materializes recovery checkouts into ``workspace``."""
    fake = _FakeDvcOps()
    fake.workspace = workspace
    fast_fake = _FakeFastSyncOps()
    fast_fake.raises = RuntimeError("boom mid-sync")
    return fake, fast_fake


def _degrade(fast_fake: _FakeFastSyncOps, mode: str, fallback: list[str]) -> None:
    """Configure HOW fast-sync degrades — the axis the parametrized tests
    below share. ``raises*`` crashes try_fast_pull mid-run; ``all_fallback``
    returns the guard-fired shape (every target in fallback_targets). The
    two branches must keep identical checkout/pull behavior."""
    if mode.startswith("raises"):
        fast_fake.raises = RuntimeError("boom mid-sync")
    else:
        fast_fake.result = FastPullResult(
            success=False, synced_count=0, fallback_targets=fallback,
        )


@pytest.mark.parametrize("degrade", ["raises", "all_fallback"])
def test_data_pull_degraded_checks_out_cached_before_fallback_pull(
    degrade: str, tmp_path: Path,
) -> None:
    """Both degraded branches: a target whose blobs fast-sync (or a prior
    run) already cached is checked out BEFORE the fallback pull runs —
    proven by making the pull raise and asserting the checkout already
    happened. A hanging/crashing dvc pull must not leave a fresh clone
    with zero workspace data."""
    cached, missing = _two_target_project(tmp_path)
    fake = _FakeDvcOps()
    fake.workspace = tmp_path
    fake.pull_raises = DvcPullError("network")
    fast_fake = _FakeFastSyncOps()
    _degrade(fast_fake, degrade, [cached, missing])
    summary = data_pull(
        tmp_path, targets=[cached, missing], dvc_ops=fake, fast_sync_ops=fast_fake,
    )
    assert len(fake.checkout_calls) == 1
    assert fake.checkout_calls[0].targets == [cached]
    assert summary.error_count == 1  # the fallback target, recorded (S2)


@pytest.mark.parametrize("degrade", ["raises", "raises_pull_all", "all_fallback"])
def test_data_pull_degraded_pull_excludes_cached_targets(
    degrade: str, tmp_path: Path,
) -> None:
    """Both degraded branches, targeted and pull-all: the fully-cached
    target is materialized via checkout and the fallback pull covers ONLY
    the uncached rest — never an already-cached out, and never targets=None
    (a blanket pull would re-validate the just-checked-out version-aware
    outs through plain dvc pull)."""
    cached, missing = _two_target_project(tmp_path)
    fake = _FakeDvcOps()
    fake.workspace = tmp_path
    fast_fake = _FakeFastSyncOps()
    _degrade(fast_fake, degrade, [cached, missing])
    targets = None if degrade == "raises_pull_all" else [cached, missing]
    data_pull(tmp_path, targets=targets, dvc_ops=fake, fast_sync_ops=fast_fake)
    assert len(fake.checkout_calls) == 1
    assert fake.checkout_calls[0].targets == [cached]
    assert len(fake.pull_calls) == 1
    assert fake.pull_calls[0].targets == [missing]


@pytest.mark.parametrize("degrade", ["raises", "all_fallback"])
def test_data_pull_degraded_nothing_cached_behaves_as_before(
    degrade: str, tmp_path: Path,
) -> None:
    """Empty cache: no checkout at all, one fallback pull with the full
    target list — identical to the pre-audit behavior on both branches."""
    a = _write_single_file_dvc(tmp_path, "data/a.csv", _MD5_CACHED)
    b = _write_single_file_dvc(tmp_path, "data/b.csv", _MD5_MISSING)
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    _degrade(fast_fake, degrade, [a, b])
    data_pull(tmp_path, targets=[a, b], dvc_ops=fake, fast_sync_ops=fast_fake)
    assert fake.checkout_calls == []
    assert len(fake.pull_calls) == 1
    assert fake.pull_calls[0].targets == [a, b]


@pytest.mark.parametrize(
    ("seeded_blobs", "fully_cached"),
    [
        pytest.param([_FF_BLOB_A, _FF_BLOB_B], True, id="fully-cached"),
        pytest.param([_FF_BLOB_A], False, id="partially-cached"),
    ],
)
def test_data_pull_all_fallback_files_format_cache_probe(
    seeded_blobs: list[str], fully_cached: bool, tmp_path: Path,
) -> None:
    """Files-format dir-out on the fallback route. With EVERY per-file blob
    in cache: checked out, excluded from the fallback pull, and the
    synthetic .dir manifest is written so dvc checkout can materialize the
    directory (slice 27 layout). With only SOME blobs cached: not
    verifiably cached, so no checkout and it stays on the fallback pull."""
    target = _write_files_format_dvc(
        tmp_path, "data/big", [("a.parquet", _FF_BLOB_A), ("b.parquet", _FF_BLOB_B)],
    )
    for md5 in seeded_blobs:
        _seed_cache(tmp_path, md5)
    fake, fast_fake = _degraded_fakes(synced_count=0, fallback_targets=[target])
    fake.workspace = tmp_path
    summary = data_pull(tmp_path, targets=[target], dvc_ops=fake, fast_sync_ops=fast_fake)
    if fully_cached:
        # Exactly ONE checkout: the verify probe must accept the
        # materialized files-format DIRECTORY (is_dir=False in the parsed
        # out — no top-level md5) without a single-target retry or error.
        assert [c.targets for c in fake.checkout_calls] == [[target]]
        assert fake.pull_calls == []
        assert summary.error_count == 0
        manifests = list((tmp_path / ".dvc" / "cache" / "files" / "md5").rglob("*.dir"))
        assert len(manifests) == 1
    else:
        assert fake.checkout_calls == []
        assert fake.pull_calls[0].targets == [target]


def test_data_pull_all_fallback_md5_dir_out_fully_cached_checked_out(
    tmp_path: Path,
) -> None:
    """md5-keyed dir-out: cached .dir manifest whose every entry blob is in
    cache counts as verifiably cached — checked out, not pulled."""
    entry_md5 = "3" * 32
    manifest = f'[{{"md5": "{entry_md5}", "relpath": "f.csv"}}]'
    dir_md5 = hashlib.md5(manifest.encode()).hexdigest() + ".dir"  # filed under its own md5, as dvc files it
    _seed_cache(tmp_path, dir_md5, manifest.encode())
    _seed_cache(tmp_path, entry_md5)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "dir.dvc").write_text(
        f"outs:\n  - path: dir\n    md5: {dir_md5}\n    size: 4\n"
    )
    fake, fast_fake = _degraded_fakes(synced_count=0, fallback_targets=["data/dir.dvc"])
    fake.workspace = tmp_path
    data_pull(tmp_path, targets=["data/dir.dvc"], dvc_ops=fake, fast_sync_ops=fast_fake)
    assert len(fake.checkout_calls) == 1
    assert fake.checkout_calls[0].targets == ["data/dir.dvc"]
    assert fake.pull_calls == []


def test_data_pull_all_fallback_import_stays_on_dvc_pull_even_when_cached(
    tmp_path: Path,
) -> None:
    """Slice 29 contract: a dvc-import target routes to plain dvc pull even
    if its pinned blob happens to be in the local cache — imports are never
    short-circuited by the cache probe."""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "imp.csv.dvc").write_text(
        "outs:\n"
        f"  - path: imp.csv\n    md5: {_MD5_CACHED}\n    size: 4\n"
        "deps:\n"
        "  - path: imp.csv\n"
        "    repo:\n"
        "      url: git@example.com:lab/source.git\n"
        "      rev_lock: " + "c" * 40 + "\n"
    )
    _seed_cache(tmp_path, _MD5_CACHED)
    fake, fast_fake = _degraded_fakes(synced_count=0, fallback_targets=["data/imp.csv.dvc"])
    data_pull(
        tmp_path, targets=["data/imp.csv.dvc"], dvc_ops=fake, fast_sync_ops=fast_fake,
    )
    assert fake.checkout_calls == []
    assert fake.pull_calls[0].targets == ["data/imp.csv.dvc"]


def test_data_pull_fast_sync_raises_pull_all_checks_out_cached_pipeline_outs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(a) pull-all with pipeline outs (dvc.lock stage outs): a fully-cached
    pipeline out is checked out by target id, and — everything being cached —
    the fallback pull is skipped entirely (pull-all audit: no blanket
    targets=None re-pull of what checkout just materialized)."""
    pipe_md5 = "5" * 32
    pipe_out = DvcOut(
        target="data/final/a.parquet", path="data/final/a.parquet",
        md5=pipe_md5, is_dir=False, version_id="v1",
    )
    _seed_cache(tmp_path, pipe_md5)
    monkeypatch.setattr("mintd.data_ops.discover_all_outs", lambda _p: [])
    monkeypatch.setattr(
        "mintd.data_ops.partition_pipeline_outs",
        lambda _p, _r, **_kw: ([pipe_out], [pipe_out]),
    )
    fake = _FakeDvcOps()
    fake.workspace = tmp_path
    fast_fake = _FakeFastSyncOps()
    fast_fake.raises = RuntimeError("boom mid-sync")
    data_pull(tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)
    assert len(fake.checkout_calls) == 1
    assert fake.checkout_calls[0].targets == ["data/final/a.parquet"]
    assert fake.pull_calls == []


def _write_stage_project(project: Path, outs: list[str]) -> None:
    """A dvc.yaml declaring one stage per out plus dvc's lock shape for it:
    md5-keyed, no version_id, so every out is UNCOVERED by fast-sync and
    routes to the catch-all `dvc pull` (the S2 lane). Both files are real so
    `partition_pipeline_outs` runs unpatched (`test_substrate_rules`)."""
    yaml_lines = ["stages:"]
    lock_lines = ["schema: '2.0'", "stages:"]
    for i, out in enumerate(outs):
        yaml_lines += [f"  s{i}:", f"    cmd: echo {i}", "    outs:", f"      - {out}"]
        lock_lines += [
            f"  s{i}:", f"    cmd: echo {i}", "    outs:",
            # letters: an all-digit md5 is a YAML int (`0` * 32 parses falsy)
            f"      - path: {out}", f"        md5: {chr(ord('a') + i) * 32}", "        size: 4",
        ]
    (project / "dvc.yaml").write_text("\n".join(yaml_lines) + "\n")
    (project / "dvc.lock").write_text("\n".join(lock_lines) + "\n")


def test_data_pull_a_cache_false_out_is_not_a_failed_pull(
    tmp_path: Path, real_dvc, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real dvc, because the fake cannot express the shape: a `cache: false`
    metrics out is recorded in dvc.lock but never pushed, and `dvc pull`
    exits 0 without landing it. A fresh clone never has it either (`/data/**`
    is gitignored). The pull must land the cached sibling and exit clean.

    Mutation: delete the `use_cache` filter in `data_pull` ->
    `cannot pull data/m.json: not materialized`, error_count 1, red.
    """
    from mintd._config import Timeouts
    from mintd._dvc_ops import SubprocessDvcOps
    from tests._harness.git import _git

    for key, value in real_dvc.env.items():
        monkeypatch.setenv(key, value)  # SubprocessDvcOps inherits the redirect
    ws = tmp_path / "ws"
    ws.mkdir()
    _git(["init", "-b", "main", str(ws)])
    real_dvc(["init", "-q"], cwd=ws, check=True)
    real_dvc(["remote", "add", "-d", "storage", str(tmp_path / "remote")], cwd=ws, check=True)
    (ws / "data").mkdir()
    (ws / "data" / "a.csv").write_text("a\n")
    (ws / "data" / "m.json").write_text("1\n")
    (ws / "dvc.yaml").write_text(
        "stages:\n  build:\n    cmd: run\n    outs:\n      - data/a.csv\n"
        "    metrics:\n      - data/m.json:\n          cache: false\n"
    )
    real_dvc(["commit", "-f"], cwd=ws, check=True)  # writes dvc.lock, never runs cmd
    real_dvc(["push"], cwd=ws, check=True)
    (ws / "data" / "a.csv").unlink()
    (ws / "data" / "m.json").unlink()

    reporter = RecordingReporter()
    summary = data_pull(
        ws, targets=None, dvc_ops=SubprocessDvcOps(timeouts=Timeouts()),
        fast_sync_ops=_FakeFastSyncOps(), reporter=reporter,
    )

    assert (ws / "data" / "a.csv").read_text() == "a\n"
    assert summary.error_count == 0, reporter.events_of("error")
    assert summary.targets_pulled == 1


def test_data_pull_catch_all_only_uncovered_no_fast_sync_counts_correctly(
    tmp_path: Path,
) -> None:
    """No .dvc files and no fast-syncable stage outs → fast-sync never runs
    (result is None). The catch-all pulls the uncovered out, and targets_pulled
    must equal exactly that count — not double-count. On-disk dvc.yaml/dvc.lock
    (S2 rewrote it off the banned `partition_pipeline_outs` patch)."""
    _write_stage_project(tmp_path, ["data/final/b.parquet"])
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    summary = data_pull(tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)

    # Fast-sync skipped (nothing fast-syncable); catch-all pulls the one out.
    assert fast_fake.calls == []
    assert len(fake.pull_calls) == 1
    assert fake.pull_calls[0].targets == ["data/final/b.parquet"]
    assert summary.targets_pulled == 1
    assert summary.error_count == 0


# ---------- S2: the DVC lane's failure model (PLAN-clone-resolver § S2) ----------

_STAGE_NOT_FOUND = (
    "dvc pull failed (exit 1): ERROR: failed to pull data from the cloud - "
    "'data/final/b.parquet' does not exist as an output or a stage name in 'dvc.yaml'"
)


class _AttemptRecordingDvcOps(_FakeDvcOps):
    """`pull_raises_for` raises BEFORE the fake records, so `pull_calls` holds
    only the argvs that succeeded; this records every argv attempted."""

    def __init__(self) -> None:
        super().__init__()
        self.attempts: list[list[str]] = []

    def pull(self, *, cwd: Path, targets: list[str] | None = None, **kw) -> None:  # type: ignore[override]
        self.attempts.append(list(targets or []))
        super().pull(cwd=cwd, targets=targets, **kw)


def test_data_pull_catch_all_records_a_failing_target_instead_of_raising(
    tmp_path: Path,
) -> None:
    """One uncovered stage out whose `dvc pull` raises: the summary counts
    it and the reporter got exactly one `cannot pull <t>: <why>` with the
    retry hint, `why` trimmed of the `dvc pull failed (exit 1): ERROR:`
    framing. Mutation: re-raise in `_pull_isolating_failures` -> red."""
    _write_stage_project(tmp_path, ["data/final/b.parquet"])
    fake = _FakeDvcOps()
    fake.pull_raises_for = {"data/final/b.parquet": DvcPullError(_STAGE_NOT_FOUND)}
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=_FakeFastSyncOps(), reporter=rep,
    )
    assert summary.error_count == 1
    assert summary.targets_pulled == 0
    errors = rep.events_of("error")
    assert len(errors) == 1
    assert errors[0][1] == (
        "cannot pull data/final/b.parquet: failed to pull data from the cloud - "
        "'data/final/b.parquet' does not exist as an output or a stage name in 'dvc.yaml'"
    )
    assert errors[0][2] == pull_retry_hint("data/final/b.parquet")


def test_data_pull_catch_all_isolates_a_failing_member_so_survivors_land(
    tmp_path: Path,
) -> None:
    """Batch-first, isolate-on-failure: the batched argv raises, then each
    member is retried alone; the two survivors land, the failure is reported
    ONCE (not once for the batch and once for the retry). Mutation: drop the
    per-member retry -> survivors absent, three lost / red."""
    outs = ["data/a.csv", "data/b.csv", "data/c.csv"]
    _write_stage_project(tmp_path, outs)
    fake = _AttemptRecordingDvcOps()
    fake.pull_raises_for = {"data/b.csv": DvcPullError(_STAGE_NOT_FOUND)}
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=_FakeFastSyncOps(), reporter=rep,
    )
    assert fake.attempts == [outs, ["data/a.csv"], ["data/b.csv"], ["data/c.csv"]]
    assert (tmp_path / "data/a.csv").is_file()
    assert (tmp_path / "data/c.csv").is_file()
    assert not (tmp_path / "data/b.csv").exists()
    assert summary.error_count == 1
    assert summary.targets_pulled == 2
    assert [e[1].split(":")[0] for e in rep.events_of("error")] == ["cannot pull data/b.csv"]


def test_data_pull_crash_recovery_never_mixes_dvc_files_and_stage_outs_in_one_pull(
    tmp_path: Path,
) -> None:
    """Fast-sync raises on a pull-all over a `.dvc` target AND a dvc.lock stage
    out: the recovery pull issues one argv per shape, never a mixed one (dvc
    3.67.1 lands only part of a mixed argv; the real-dvc twin below proves
    that). Mutation: `for group in [targets]` -> one mixed argv, red."""
    dvc_target = _write_single_file_dvc(tmp_path, "data/x.csv", _MD5_MISSING)
    _write_stage_project(tmp_path, ["data/final/b.parquet"])
    fake, fast_fake = _crashing_fakes(tmp_path)
    summary = data_pull(tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)
    assert [c.targets for c in fake.pull_calls] == [[dvc_target], ["data/final/b.parquet"]]
    assert summary.error_count == 0


def test_data_pull_one_failing_shape_group_does_not_sink_the_other(
    tmp_path: Path,
) -> None:
    """Splitting the argv must not re-introduce "one failure sinks the pull":
    the `.dvc` group's pull raises, and the stage-out group must still be
    pulled and land, with only the raiser reported. Mutation: `break` after a
    group's except-handling -> the stage out is never attempted, absent,
    error_count 2, red.

    `attempts`, not `pull_calls`: `pull_raises_for` raises BEFORE the fake
    records, so only `_AttemptRecordingDvcOps` can tell "the `.dvc` group was
    attempted and raised" from "it was skipped"."""
    dvc_target = _write_single_file_dvc(tmp_path, "data/x.csv", _MD5_MISSING)
    _write_stage_project(tmp_path, ["data/final/b.parquet"])
    fake = _AttemptRecordingDvcOps()
    fake.workspace = tmp_path  # recovery checkouts materialize (as _crashing_fakes)
    fake.pull_raises_for = {dvc_target: DvcPullError(_STAGE_NOT_FOUND)}
    fast_fake = _FakeFastSyncOps()
    fast_fake.raises = RuntimeError("boom mid-sync")
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    assert fake.attempts == [[dvc_target], ["data/final/b.parquet"]]
    assert (tmp_path / "data/final/b.parquet").is_file()
    assert summary.error_count == 1
    assert [e[1].split(":")[0] for e in rep.events_of("error")] == [f"cannot pull {dvc_target}"]


def test_data_pull_crash_recovery_lands_both_dvc_files_and_stage_outs(
    tmp_path: Path, real_dvc, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real dvc, because only real dvc has the bug: fast-sync raises on a
    pull-all over TWO `.dvc`-tracked files and a dvc.lock stage out, cache
    empty, all three on the remote. All three must land, exit clean.

    Two `.dvc` targets, not one, because a mixed argv drops `.dvc` targets
    too: measured, `dvc pull x.csv.dvc y.csv.dvc data/a.csv` lands only
    y.csv. Mutation: `for group in [targets]` -> `cannot pull` for x.csv and
    data/a.csv, error_count 2, red."""
    import shutil

    from mintd._config import Timeouts
    from mintd._dvc_ops import SubprocessDvcOps
    from tests._harness.git import _git

    for key, value in real_dvc.env.items():
        monkeypatch.setenv(key, value)  # SubprocessDvcOps inherits the redirect
    ws = tmp_path / "ws"
    ws.mkdir()
    _git(["init", "-b", "main", str(ws)])
    real_dvc(["init", "-q"], cwd=ws, check=True)
    real_dvc(["remote", "add", "-d", "storage", str(tmp_path / "remote")], cwd=ws, check=True)
    (ws / "data").mkdir()
    for name in ("x.csv", "y.csv", "a.csv"):
        (ws / "data" / name).write_text(f"{name}\n")
    real_dvc(["add", "data/x.csv", "data/y.csv"], cwd=ws, check=True)
    (ws / "dvc.yaml").write_text("stages:\n  build:\n    cmd: run\n    outs:\n      - data/a.csv\n")
    real_dvc(["commit", "-f"], cwd=ws, check=True)  # writes dvc.lock, never runs cmd
    real_dvc(["push"], cwd=ws, check=True)
    for name in ("x.csv", "y.csv", "a.csv"):
        (ws / "data" / name).unlink()
    cache = ws / ".dvc" / "cache"
    for blob in cache.rglob("*"):
        if blob.is_file():
            blob.chmod(0o644)  # dvc writes blobs read-only; Windows won't delete them
    shutil.rmtree(cache)

    fast_fake = _FakeFastSyncOps()
    fast_fake.raises = RuntimeError("boom mid-sync")
    reporter = RecordingReporter()
    summary = data_pull(
        ws, targets=None, dvc_ops=SubprocessDvcOps(timeouts=Timeouts()),
        fast_sync_ops=fast_fake, reporter=reporter,
    )

    assert summary.error_count == 0, reporter.events_of("error")
    for name in ("x.csv", "y.csv", "a.csv"):
        assert (ws / "data" / name).read_text() == f"{name}\n"


def test_data_pull_counts_a_zero_exit_pull_that_materialized_nothing(
    tmp_path: Path,
) -> None:
    """`dvc pull` exits 0 and the out stays absent (the field shape): the
    `outs_materialized` probe counts it as failed, `targets_pulled` excludes
    it, and the why says so. Mutation: drop the probe -> red."""
    _write_stage_project(tmp_path, ["data/final/b.parquet"])
    fake = _FakeDvcOps()
    fake.pull_materializes = False
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=_FakeFastSyncOps(), reporter=rep,
    )
    assert fake.pull_calls[0].targets == ["data/final/b.parquet"]  # exit 0
    assert summary.error_count == 1
    assert summary.targets_pulled == 0
    errors = rep.events_of("error")
    assert len(errors) == 1
    assert errors[0][1].startswith("cannot pull data/final/b.parquet: not materialized by dvc pull")
    assert errors[0][2] == pull_retry_hint("data/final/b.parquet")


_LISTED = [DvcFileEntry(md5="b" * 32, relpath="one.csv", size=2)]


def _write_unlisted_folders(project: Path) -> None:
    """``data/d`` (a ``.dvc`` pointer's) and ``data/s`` (stage ``build``'s),
    each on disk and recorded by a folder hash whose list the cache lacks:
    the state in which dvc 3.67.1's checkout empties the folder."""
    md5 = dir_manifest_md5(_LISTED)
    for folder in ("data/d", "data/s"):
        (project / folder).mkdir(parents=True)
        (project / folder / "one.csv").write_text("1\n")
    (project / "data" / "d.dvc").write_text(f"outs:\n- md5: {md5}\n  size: 2\n  nfiles: 1\n  hash: md5\n  path: d\n")
    (project / "dvc.yaml").write_text("stages:\n  build:\n    cmd: echo\n    outs:\n      - data/s\n")
    (project / "dvc.lock").write_text(
        "schema: '2.0'\nstages:\n  build:\n    cmd: echo\n    outs:\n"
        f"      - path: data/s\n        md5: {md5}\n        size: 2\n        nfiles: 1\n")


@pytest.mark.parametrize(("target", "folders", "fetched"), [
    ("data/d/one.csv", ["data/d"], [["data/d.dvc"]]),
    ("build", ["data/s"], [["dvc.yaml:build"]]),
    ("data", ["data/d", "data/s"], [["data/d.dvc"], ["dvc.yaml:build"]]),
])
@pytest.mark.parametrize("fetch_raises", [None, DvcFetchError("dvc fetch failed (exit 1): ERROR: no keys")],
                         ids=["fetch-brings-nothing", "fetch-fails"])
def test_a_pull_that_would_empty_a_folder_never_reaches_dvc(
    tmp_path: Path, target: str, folders: list[str], fetched: list[list[str]], fetch_raises: Exception | None,
) -> None:
    """A folder recorded by a folder hash (``….dir``) whose list neither the
    cache nor a fetch from the pull's remote has: dvc pull would delete the
    files in it, so the target never reaches dvc. One
    error per target typed, naming each folder once; the folders unchanged.
    The fetch has the pull's remote and ``--jobs``, as it does the download.
    Mutations: drop the guard -> pulled, red; resolve with
    ``resolve_target_outs`` -> all three pulled, red; fetch without the
    pull's remote, or its jobs -> red."""
    _write_unlisted_folders(tmp_path)
    fake = _FakeDvcOps()
    fake.fetch_raises = fetch_raises
    rep = RecordingReporter()

    failed = _pull_isolating_failures(
        tmp_path, [target], "origin", {}, dvc_ops=fake, remote="other", jobs=4,
        extra_dvc_args=["-v"], reporter=rep,
    )

    assert failed == [target]
    assert fake.pull_calls == []
    assert [(c.targets, c.remote, c.jobs) for c in fake.fetch_calls] == [(t, "other", 4) for t in fetched]
    [(_, msg, _)] = rep.events_of("error")
    why = msg.removeprefix(f"cannot pull {target}: ")
    assert why.startswith(f"dvc pull would delete what's in {' and '.join(folders)}: ")
    assert all(why.count(f) == 1 for f in folders)
    assert {f: (tmp_path / f / "one.csv").read_text() for f in ("data/d", "data/s")} == {
        "data/d": "1\n", "data/s": "1\n"}


_MEMBERS = {"fan@a": "data/fan_a", "fan@b": "data/fan_b", "grid@x": "data/g_x", "grid@y": "data/g_y"}


def _write_unlisted_groups(pipeline: Path) -> None:
    """A ``foreach`` group ``fan`` and a ``matrix`` stage ``grid`` in
    ``pipeline``, each member's folder on disk and recorded, under the lock
    key dvc gives it (``fan@a``), by a folder hash whose list the cache lacks."""
    md5 = dir_manifest_md5(_LISTED)
    pipeline.mkdir(parents=True, exist_ok=True)
    (pipeline / "dvc.yaml").write_text(
        "stages:\n"
        "  fan:\n    foreach: [a, b]\n    do:\n      cmd: echo\n      outs:\n        - data/fan_${item}\n"
        "  grid:\n    matrix:\n      axis: [x, y]\n    cmd: echo\n    outs:\n      - data/g_${item.axis}\n")
    lock = "schema: '2.0'\nstages:\n"
    for key, folder in _MEMBERS.items():
        (pipeline / folder).mkdir(parents=True)
        (pipeline / folder / "one.csv").write_text("1\n")
        lock += f"  {key}:\n    cmd: echo\n    outs:\n      - path: {folder}\n        md5: {md5}\n        size: 2\n        nfiles: 1\n"
    (pipeline / "dvc.lock").write_text(lock)


@pytest.mark.parametrize(("target", "base", "members"), [
    ("fan", "", ["fan@a", "fan@b"]),
    ("dvc.yaml:fan", "", ["fan@a", "fan@b"]),
    ("grid", "", ["grid@x", "grid@y"]),
    ("fan@a", "", ["fan@a"]),
    ("sub/dvc.yaml:fan", "sub/", ["fan@a", "fan@b"]),
    ("dvc.yaml", "", list(_MEMBERS)),
    ("sub/dvc.yaml", "sub/", list(_MEMBERS)),
    ("nope", "", list(_MEMBERS)),
])
def test_a_pipeline_or_stage_group_reaches_the_folder_of_each_member(
    tmp_path: Path, target: str, base: str, members: list[str],
) -> None:
    """dvc pull of a ``foreach`` or ``matrix`` group checks out every member's
    folder, which ``dvc.lock`` keys as ``fan@a``, and of a ``dvc.yaml`` every
    stage's: each is read to those members, fetched by their own keys, and
    refused, the folders unchanged. A spelling mintd reads to no out
    (``nope``) is read as every out, so one read wrong fails closed.
    Mutations: match a lock entry by the exact stage name only -> the groups
    reach dvc pull, red; read ``dvc.yaml`` as no stage -> red; read a target
    that reaches no out as safe -> ``nope`` reaches dvc pull, red."""
    _write_unlisted_groups(tmp_path / base)
    fake = _FakeDvcOps()
    rep = RecordingReporter()

    failed = _pull_isolating_failures(
        tmp_path, [target], "origin", {}, dvc_ops=fake, remote=None, jobs=None,
        extra_dvc_args=None, reporter=rep,
    )

    folders = [f"{base}{_MEMBERS[m]}" for m in members]
    assert (failed, fake.pull_calls) == ([target], [])
    assert [c.targets for c in fake.fetch_calls] == [[f"{base}dvc.yaml:{m}" for m in members]]
    [(_, msg, _)] = rep.events_of("error")
    assert msg.startswith(f"cannot pull {target}: dvc pull would delete what's in {' and '.join(folders)}: ")
    assert [(tmp_path / f / "one.csv").read_text() for f in folders] == ["1\n"] * len(folders)


def test_a_refused_folder_names_who_to_ask_and_how_to_keep_it_by_kind_of_out(tmp_path: Path) -> None:
    """A ``.dvc`` folder is recorded again with ``mintd data add``; a stage's
    with ``dvc commit`` or by running the stage again, named as
    ``_pin_proof.record_again`` names them. Mutation: give a stage's folder
    the ``.dvc`` wording -> red."""
    _write_unlisted_folders(tmp_path)
    rep = RecordingReporter()

    _pull_isolating_failures(
        tmp_path, ["data/d", "build"], "origin", {}, dvc_ops=_FakeDvcOps(), remote=None, jobs=None,
        extra_dvc_args=None, reporter=rep,
    )

    assert [e[2] for e in rep.events_of("error")] == [
        "ask whoever committed data/d.dvc to push the data: mintd data push\n"
        "or, to keep data/d as it is here: mintd data add data/d",
        "ask whoever committed dvc.lock (stage build) to push the data: mintd data push\n"
        "or, to keep data/s as it is here: dvc commit dvc.yaml:build\n"
        "or run the stage again: dvc repro dvc.yaml:build",
    ]


def test_an_imports_folder_goes_to_its_own_lane_unfetched(tmp_path: Path) -> None:
    """An import's list is normally not in the consumer's cache before its
    pull, and dvc's pull of the import (or the import rescue) brings it, so an
    import is not guarded: it goes to dvc pull, with no fetch first. Mutation:
    guard imports too -> refused, red."""
    md5 = dir_manifest_md5(_LISTED)
    (tmp_path / "data" / "imp").mkdir(parents=True)
    (tmp_path / "data" / "imp" / "one.csv").write_text("1\n")
    (tmp_path / "data" / "imp.dvc").write_text(
        f"deps:\n- path: data\n  repo:\n    url: https://github.com/example-lab/demo.git\n    rev_lock: {'a' * 40}\n"
        f"outs:\n- md5: {md5}\n  size: 2\n  nfiles: 1\n  hash: md5\n  path: imp\n")
    fake = _FakeDvcOps()
    fake.on_pull = lambda cwd, _targets: ensure_dir_manifest(dvc_cache_dir(cwd), _LISTED)
    rep = RecordingReporter()

    failed = _pull_isolating_failures(
        tmp_path, ["data/imp.dvc"], "origin", {}, dvc_ops=fake, remote=None, jobs=None,
        extra_dvc_args=None, reporter=rep,
    )

    assert (failed, rep.events_of("error"), fake.fetch_calls) == ([], [], [])
    assert [c.targets for c in fake.pull_calls] == [["data/imp.dvc"]]


def test_a_folder_whose_list_the_fetch_brings_is_pulled(tmp_path: Path) -> None:
    """A pull after a crash comes here before anything was fetched, so a list
    the cache lacks may only be not fetched yet: the fetch brings it, and the
    folder goes to dvc pull as before. Mutation: decide on the cache alone,
    without the fetch -> refused, red."""
    _write_unlisted_folders(tmp_path)
    fake = _FakeDvcOps()
    fake.on_fetch = lambda cwd, _targets: ensure_dir_manifest(dvc_cache_dir(cwd), _LISTED)
    rep = RecordingReporter()

    failed = _pull_isolating_failures(
        tmp_path, ["data/d"], "origin", {}, dvc_ops=fake, remote=None, jobs=None,
        extra_dvc_args=None, reporter=rep,
    )

    assert (failed, rep.events_of("error")) == ([], [])
    assert [c.targets for c in fake.pull_calls] == [["data/d"]]


def _write_listed_folder(project: Path) -> None:
    """``data/ok``, a ``.dvc`` pointer's folder whose list is in the cache: one dvc pull checks out safely."""
    ok = ensure_dir_manifest(dvc_cache_dir(project), [DvcFileEntry(md5="c" * 32, relpath="two.csv", size=2)])
    (project / "data" / "ok").mkdir(parents=True)
    (project / "data" / "ok" / "two.csv").write_text("2\n")
    (project / "data" / "ok.dvc").write_text(f"outs:\n- md5: {ok}\n  size: 2\n  nfiles: 1\n  hash: md5\n  path: ok\n")


@pytest.mark.parametrize(("dvc_args", "refused"), [
    (["--with-deps"], True), (["-d"], True), (["build"], True), (["--force"], True),
    (["-v"], False), (["-j", "4"], False), (["--remote", "other"], False), (None, False),
], ids=["with-deps", "-d", "a-target", "--force", "-v", "-j", "--remote", "none"])
def test_a_dvc_arg_that_can_widen_the_pull_reads_each_target_as_every_folder(
    tmp_path: Path, dvc_args: list[str] | None, refused: bool,
) -> None:
    """``--dvc-arg=--with-deps`` also checks out the stages a target depends
    on, and a target given as a dvc arg is one mintd never read: with any dvc
    arg ``mintd data pull`` itself refuses (``mintd clone`` passes its own
    here unread), each target is read as reaching every out of the project.
    Mutations: read the target alone whatever the args -> ``--with-deps``
    reaches dvc pull, and dvc empties data/s, red; widen on every arg ->
    ``-v`` refused, red."""
    _write_unlisted_folders(tmp_path)
    _write_listed_folder(tmp_path)
    fake = _FakeDvcOps()
    rep = RecordingReporter()

    failed = _pull_isolating_failures(
        tmp_path, ["data/ok.dvc"], "origin", {}, dvc_ops=fake, remote=None, jobs=None,
        extra_dvc_args=dvc_args, reporter=rep,
    )

    if refused:
        assert (failed, fake.pull_calls) == (["data/ok.dvc"], [])
        [(_, msg, _)] = rep.events_of("error")
        assert msg.startswith("cannot pull data/ok.dvc: dvc pull would delete what's in ")
        assert "data/d" in msg and "data/s" in msg and "data/ok" not in msg.removeprefix("cannot pull data/ok.dvc")
    else:
        assert (failed, [c.targets for c in fake.pull_calls]) == ([], [["data/ok.dvc"]])


def test_when_one_target_is_refused_dvc_pull_runs_for_none(tmp_path: Path) -> None:
    """A target the guard passes can still be one dvc removes (a folder listed
    file by file whose new version wasn't pushed), so a refused target beside
    it stops the pull: each other target is named as not pulled, and the
    count of what landed leaves it out. Mutation: pull the rest -> data/ok
    reaches dvc pull, red."""
    _write_unlisted_folders(tmp_path)
    _write_listed_folder(tmp_path)
    fake = _FakeDvcOps()
    rep = RecordingReporter()

    failed = _pull_isolating_failures(
        tmp_path, ["build", "data/ok.dvc"], "origin", {}, dvc_ops=fake, remote=None, jobs=None,
        extra_dvc_args=None, reporter=rep,
    )

    assert (failed, fake.pull_calls) == (["build", "data/ok.dvc"], [])
    assert [m for _, m, _ in rep.events_of("error")][1] == (
        "cannot pull data/ok.dvc: not pulled: dvc pull didn't run, since pulling build would delete files")


@pytest.mark.parametrize("target", ["data/a.csv.dvc", "data/a.csv", "st", "dvc.yaml:st", "dvc.yaml"])
def test_a_damaged_pointer_elsewhere_does_not_stop_a_target_dvc_reads_without_it(tmp_path: Path, target: str) -> None:
    """A target with its own ``.dvc`` is read from that pointer alone, and a
    stage from its pipeline's ``dvc.lock`` alone, so a pointer cut short
    elsewhere in the project doesn't stop the pull: dvc 3.67.1 pulls each in
    that state. Mutations: read every out of the project first, read a
    stage as push does, or ``dvc.yaml`` as no stage -> ``PointerCutShort``,
    red."""
    _write_single_file_dvc(tmp_path, "data/a.csv", _MD5_MISSING)
    (tmp_path / "dvc.yaml").write_text("stages:\n  st:\n    cmd: echo\n    outs:\n      - data/st.csv\n")
    (tmp_path / "dvc.lock").write_text(
        f"schema: '2.0'\nstages:\n  st:\n    cmd: echo\n    outs:\n      - path: data/st.csv\n        md5: {_MD5_MISSING}\n        size: 4\n")
    (tmp_path / "data" / "b.csv.dvc").write_text("outs:\n- md5: 3b5d5c3")
    fake = _FakeDvcOps()

    failed = _pull_isolating_failures(
        tmp_path, [target], "origin", {}, dvc_ops=fake, remote=None, jobs=None,
        extra_dvc_args=None, reporter=RecordingReporter(),
    )

    assert (failed, [c.targets for c in fake.pull_calls]) == ([], [[target]])


def test_pull_targets_with_import_rescue_records_a_non_import_batch_failure(
    tmp_path: Path,
) -> None:
    """The second unguarded pull: the non-import batch inside
    `_pull_targets_with_import_rescue` no longer raises; the failed target is
    reported and returned for the caller's accounting. Mutation: restore the
    bare `dvc_ops.pull(targets=non_import_targets, ...)` -> raises / red."""
    target = _write_single_file_dvc(tmp_path, "data/a.csv", _MD5_MISSING)
    fake = _FakeDvcOps()
    fake.pull_raises_for = {target: DvcPullError("nope")}
    rep = RecordingReporter()

    def _never_rescue(*_a, **_k):
        raise AssertionError("a non-import must never reach the import-rescue lane")

    failed = _pull_targets_with_import_rescue(
        tmp_path, [target], "origin", [],
        dvc_ops=fake, remote=None, jobs=None, extra_dvc_args=None, reporter=rep,
        aws_profile_name=None, import_rescue=_never_rescue,
    )
    assert failed == [target]
    assert [e[1] for e in rep.events_of("error")] == [f"cannot pull {target}: nope"]


def test_data_pull_clean_catch_all_keeps_error_count_zero(tmp_path: Path) -> None:
    """Green twin: a clean catch-all pull materializes its outs -> error_count
    0, and ONE batched argv (no per-target multiplication on the happy path).
    Must stay green under every mutation above."""
    outs = ["data/a.csv", "data/b.csv"]
    _write_stage_project(tmp_path, outs)
    fake = _AttemptRecordingDvcOps()
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=_FakeFastSyncOps(), reporter=rep,
    )
    assert fake.attempts == [outs]
    assert all((tmp_path / o).is_file() for o in outs)
    assert summary.error_count == 0
    assert summary.targets_pulled == 2
    assert rep.events_of("error") == []


# ---------- fail-loudly contract for version-aware outs ----------

def test_data_pull_blocked_targets_reported_loudly_not_pulled_not_checked_out(
    tmp_path: Path,
) -> None:
    """A version-aware target fast-sync could not serve is reported via
    reporter.error naming the target + reason, with the targeted-retry
    hint; it is NEITHER checked out (nothing verified in cache) NOR fed to
    plain dvc pull; PullSummary.error_count drives the CLI's non-zero exit."""
    fake, fast_fake = _degraded_fakes(
        synced_count=1,
        fallback_targets=["data/imported"],
        blocked_targets=["data/versioned"],
        blocked_reasons={"data/versioned": "bucket versioning probe failed: 503"},
        reason="partial fallback",
    )
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path,
        targets=["data/ok", "data/imported", "data/versioned"],
        dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    assert summary.error_count == 1
    errors = rep.events_of("error")
    assert len(errors) == 1
    _, msg, hint = errors[0]
    assert "data/versioned" in msg
    assert "bucket versioning probe failed: 503" in msg
    assert hint == "retry just this target: mintd data pull data/versioned"
    # Errored target excluded from checkout AND from the fallback pull.
    assert len(fake.checkout_calls) == 1
    assert fake.checkout_calls[0].targets == ["data/ok"]
    assert len(fake.pull_calls) == 1
    assert fake.pull_calls[0].targets == ["data/imported"]


def test_data_pull_guard_mixed_imports_fall_back_version_aware_errors(
    tmp_path: Path,
) -> None:
    """Guard-fired all-fallback result with mixed shapes — the
    import keeps the plain dvc pull route, the version-aware target errors
    loudly, and (nothing cached) no checkout runs."""
    fake, fast_fake = _degraded_fakes(
        synced_count=0,
        fallback_targets=["data/imports/a"],
        blocked_targets=["data/versioned"],
        blocked_reasons={"data/versioned": "dvc version mismatch"},
        reason="dvc version mismatch",
    )
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path,
        targets=["data/imports/a", "data/versioned"],
        dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    assert summary.error_count == 1
    assert fake.checkout_calls == []
    assert len(fake.pull_calls) == 1
    assert fake.pull_calls[0].targets == ["data/imports/a"]
    errors = rep.events_of("error")
    assert len(errors) == 1
    assert "data/versioned" in errors[0][1]
    assert "dvc version mismatch" in errors[0][1]


def test_data_pull_imports_only_guard_full_fallback_no_errors(tmp_path: Path) -> None:
    """An imports-only repo under a guard is UNCHANGED — full
    fallback to plain dvc pull (slice 29 contract), zero error_count (the
    CLI exits 0), no reporter.error calls."""
    fake, fast_fake = _degraded_fakes(
        synced_count=0,
        fallback_targets=["data/imports/a", "data/imports/b"],
        reason="dvc version mismatch",
    )
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path,
        targets=["data/imports/a", "data/imports/b"],
        dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    assert summary.error_count == 0
    assert rep.events_of("error") == []
    assert fake.checkout_calls == []
    assert len(fake.pull_calls) == 1
    assert fake.pull_calls[0].targets == ["data/imports/a", "data/imports/b"]


def test_data_pull_error_count_set_even_without_reporter(tmp_path: Path) -> None:
    """reporter=None must not silence the failure signal —
    error_count still reflects the errored targets."""
    fake, fast_fake = _degraded_fakes(
        blocked_targets=["data/versioned"],
        blocked_reasons={"data/versioned": "version_id spot-check drift"},
        fallback_targets=[],
    )
    summary = data_pull(
        tmp_path, targets=["data/versioned"], dvc_ops=fake, fast_sync_ops=fast_fake,
    )
    assert summary.error_count == 1
    assert fake.pull_calls == []
    assert fake.checkout_calls == []


# ---------- cache probe rescues fully-cached blocked targets ----------


def _write_version_aware_dvc(project: Path, rel: str, md5: str) -> str:
    """Minimal version-aware single-file .dvc (top-level version_id + md5)."""
    dvc = project / f"{rel}.dvc"
    dvc.parent.mkdir(parents=True, exist_ok=True)
    dvc.write_text(
        f"outs:\n  - path: {Path(rel).name}\n    md5: {md5}\n    size: 4\n"
        "    version_id: v1\n"
    )
    return f"{rel}.dvc"


def test_data_pull_guard_error_target_fully_cached_checked_out_no_error(
    tmp_path: Path,
) -> None:
    """A guard-shaped result (e.g. expired credentials) whose
    version-aware blocked target is FULLY cached locally is satisfied by
    `dvc checkout` — no reporter.error, error_count 0, no fallback pull.
    The pin is met from cache; the guard's reason is moot for it."""
    target = _write_version_aware_dvc(tmp_path, "data/final.csv", _MD5_CACHED)
    _seed_cache(tmp_path, _MD5_CACHED)
    fake, fast_fake = _degraded_fakes(
        fallback_targets=[],
        blocked_targets=[target],
        blocked_reasons={target: "AWS credentials unavailable (not retried)"},
        reason="AWS credentials unavailable (not retried)",
    )
    fake.workspace = tmp_path
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=[target], dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    assert summary.error_count == 0
    assert rep.events_of("error") == []
    assert len(fake.checkout_calls) == 1
    assert fake.checkout_calls[0].targets == [target]
    assert fake.pull_calls == []
    assert summary.targets_pulled == 1


def test_data_pull_blocked_targets_mixed_cached_and_uncached(
    tmp_path: Path,
) -> None:
    """Only the fully-cached blocked target is rescued via checkout;
    the uncached one still errors loudly and drives error_count."""
    cached = _write_version_aware_dvc(tmp_path, "data/cached.csv", _MD5_CACHED)
    missing = _write_version_aware_dvc(tmp_path, "data/missing.csv", _MD5_MISSING)
    _seed_cache(tmp_path, _MD5_CACHED)
    fake, fast_fake = _degraded_fakes(
        fallback_targets=[],
        blocked_targets=[cached, missing],
        blocked_reasons={
            cached: "bucket versioning probe failed: timeout",
            missing: "bucket versioning probe failed: timeout",
        },
        reason="bucket versioning probe failed: timeout",
    )
    fake.workspace = tmp_path
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=[cached, missing],
        dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    assert summary.error_count == 1
    errors = rep.events_of("error")
    assert len(errors) == 1
    assert missing in errors[0][1]
    assert cached not in errors[0][1]
    assert fake.checkout_calls[0].targets == [cached]
    assert fake.pull_calls == []


def test_data_pull_error_target_cached_no_reporter_still_checked_out(
    tmp_path: Path,
) -> None:
    """reporter=None: the cache rescue is not tied to reporting —
    checkout still runs and error_count is still 0."""
    target = _write_version_aware_dvc(tmp_path, "data/final.csv", _MD5_CACHED)
    _seed_cache(tmp_path, _MD5_CACHED)
    fake, fast_fake = _degraded_fakes(
        fallback_targets=[],
        blocked_targets=[target],
        blocked_reasons={target: "dvc version mismatch"},
        reason="dvc version mismatch",
    )
    fake.workspace = tmp_path
    summary = data_pull(
        tmp_path, targets=[target], dvc_ops=fake, fast_sync_ops=fast_fake,
    )
    assert summary.error_count == 0
    assert fake.checkout_calls[0].targets == [target]
    assert fake.pull_calls == []


# ---------- incomplete targets (per-file failures) fail the run ----------


def test_data_pull_incomplete_targets_counted_in_error_count_and_reported(
    tmp_path: Path,
) -> None:
    """Per-file failures that survived the retries leave the out absent from
    the workspace — they must drive the same loud failure as blocked_targets:
    reporter.error naming the target (with the file count) + targeted-retry
    hint, and a non-zero PullSummary.error_count (exit 1, no ✓ line)."""
    fake, fast_fake = _degraded_fakes(
        synced_count=1,
        fallback_targets=[],
        incomplete_targets=["data/final"],
        files_dir_failures=["data/final: b.csv: 404"],
        reason="per-file download failures (not demoted to dvc pull): data/final",
    )
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=["data/ok", "data/final"],
        dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    assert summary.error_count == 1
    errors = rep.events_of("error")
    assert len(errors) == 1
    _, msg, hint = errors[0]
    assert "data/final" in msg
    assert "1 file(s)" in msg
    assert hint == "retry just this target: mintd data pull data/final"
    # Still excluded from checkout (blobs incomplete) AND from dvc pull.
    assert fake.pull_calls == []
    assert fake.checkout_calls[0].targets == ["data/ok"]


def test_data_pull_incomplete_targets_error_count_without_reporter(
    tmp_path: Path,
) -> None:
    """reporter=None must not silence the failure signal for incomplete_targets."""
    fake, fast_fake = _degraded_fakes(
        fallback_targets=[],
        incomplete_targets=["data/final"],
        files_dir_failures=["data/final: b.csv: 404"],
    )
    summary = data_pull(
        tmp_path, targets=["data/final"], dvc_ops=fake, fast_sync_ops=fast_fake,
    )
    assert summary.error_count == 1
    assert fake.pull_calls == []
    assert fake.checkout_calls == []


# ---------- malformed .dvc must not crash the cache probe ----------


def test_data_pull_stops_on_a_wrong_typed_dvc_in_the_cache_probe(
    tmp_path: Path,
) -> None:
    """A YAML-valid but wrong-typed .dvc (e.g. mapping `size:`) used to make
    parse_dvc_outs raise a TypeError the degraded branch's cache probe
    swallowed, handing the pointer to dvc pull. It is a damaged pointer by
    the parsers' own rule: the pull stops naming it, no traceback, before
    any dvc pull or checkout.

    Mutation: drop the count's type check in `_scalars_ok` -> dvc pull runs,
    red."""
    dvc = tmp_path / "data" / "bad.csv.dvc"
    dvc.parent.mkdir(parents=True)
    dvc.write_text(
        "outs:\n  - path: bad.csv\n    md5: " + "a" * 32 + "\n    size: {oops: 1}\n"
    )
    fake = _FakeDvcOps()
    fast_fake = _FakeFastSyncOps()
    fast_fake.raises = RuntimeError("boom mid-sync")
    from mintd._dvc_state import PointerCutShort

    with pytest.raises(PointerCutShort, match="bad.csv.dvc is cut short or damaged: a value of bad.csv"):
        data_pull(
            tmp_path, targets=["data/bad.csv.dvc"], dvc_ops=fake, fast_sync_ops=fast_fake,
        )
    assert fake.checkout_calls == []
    assert fake.pull_calls == []


def test_data_pull_stops_on_a_wrong_typed_dvc_in_the_blocked_targets_probe(
    tmp_path: Path,
) -> None:
    """Same on the result-branch probe over blocked_targets: a malformed .dvc
    named as an error target stops the pull naming it, no traceback."""
    dvc = tmp_path / "data" / "bad.csv.dvc"
    dvc.parent.mkdir(parents=True)
    dvc.write_text(
        "outs:\n  - path: bad.csv\n    md5: " + "a" * 32 + "\n    size: {oops: 1}\n"
    )
    fake, fast_fake = _degraded_fakes(
        fallback_targets=[],
        blocked_targets=["data/bad.csv.dvc"],
        blocked_reasons={"data/bad.csv.dvc": "unparseable"},
        reason="unparseable",
    )
    from mintd._dvc_state import PointerCutShort

    with pytest.raises(PointerCutShort, match="bad.csv.dvc is cut short or damaged"):
        data_pull(
            tmp_path, targets=["data/bad.csv.dvc"], dvc_ops=fake, fast_sync_ops=fast_fake,
        )
    assert fake.checkout_calls == []
    assert fake.pull_calls == []


# ---------- dvc 3.67.1 mixed-argv checkout bug: never mix target shapes ----------


def test_data_pull_checkout_never_mixes_dvc_and_stage_out_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Root-cause regression for the 37 GB-cached / one-out-materialized
    clone: dvc 3.67.1's ``index_from_targets`` fast path leaks its loop
    variable when a ``dvc checkout`` argv mixes ``.dvc`` file paths with
    bare dvc.lock stage-out path strings — the checkout exits 0 having
    materialized only the last ``.dvc`` target's out. Minimized offline
    against dvc 3.67.1: homogeneous argvs are safe,
    mixed argvs are not. Contract: every ``dvc checkout`` invocation
    data_pull issues is all-``.dvc`` or all-bare, never mixed, and no
    target is dropped."""
    import shutil
    fixture = Path("tests/fixtures/pipeline_project")
    shutil.copytree(fixture, tmp_path / "project")
    project = tmp_path / "project"

    monkeypatch.setattr(
        "mintd.data_ops.discover_all_outs", lambda _p: ["a.dvc", "b.dvc"],
    )

    fake, fast_fake = _synced_fakes(project, synced_count=8)
    data_pull(project, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake)

    assert fake.checkout_calls, "expected checkout invocations"
    checked_out: list[str] = []
    for call in fake.checkout_calls:
        call_targets = call.targets or []
        is_dvc = [t.endswith(".dvc") for t in call_targets]
        assert all(is_dvc) or not any(is_dvc), (
            f"mixed dvc checkout argv (dvc 3.67.1 silently no-ops on it): "
            f"{call_targets}"
        )
        checked_out.extend(call_targets)
    assert set(checked_out) >= {"a.dvc", "b.dvc"}
    assert sum(1 for t in checked_out if t.startswith("data/final/")) == 6


# ---------- verify-after-checkout: dvc checkout exit 0 is not trusted ----------


def _two_synced_targets(project: Path) -> tuple[str, str]:
    """Two parseable single-file .dvc targets for the fast-synced path."""
    a = _write_single_file_dvc(project, "data/a.csv", _MD5_CACHED)
    b = _write_single_file_dvc(project, "data/b.csv", _MD5_MISSING)
    return a, b


def test_data_pull_checkout_silent_noop_retries_each_target_then_errors(
    tmp_path: Path,
) -> None:
    """A ``dvc checkout`` that exits 0 but materializes NOTHING (the dvc
    3.67.1 cluster failure) must not produce a quiet ✓: every checkout
    target is stat-verified, each missing one gets a single-target retry,
    and the still-missing drive reporter.error (with the retry hint) plus a
    non-zero error_count — same loud path as blocked/incomplete targets."""
    a, b = _two_synced_targets(tmp_path)
    fake, fast_fake = _synced_fakes(tmp_path, synced_count=2)
    fake.checkout_materializes = False
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=[a, b], dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    # Bulk checkout, then one single-target retry per missing target.
    assert [c.targets for c in fake.checkout_calls] == [[a, b], [a], [b]]
    assert fake.pull_calls == []
    errors = rep.events_of("error")
    assert len(errors) == 2
    for (_, msg, hint), target in zip(errors, [a, b], strict=True):
        assert target in msg
        assert "not materialized by dvc checkout" in msg
        assert hint == f"retry just this target: mintd data pull {target}"
    assert summary.error_count == 2
    assert summary.targets_pulled == 0


def test_data_pull_checkout_silent_noop_single_target_retry_rescues(
    tmp_path: Path,
) -> None:
    """Cluster shape: the multi-target checkout silently no-ops but a
    single-target ``dvc checkout <t>`` works. The per-target retries land
    everything, so the summary stays honest — zero errors, all targets
    counted, ✓ line allowed."""
    a, b = _two_synced_targets(tmp_path)
    fake, fast_fake = _synced_fakes(tmp_path, synced_count=2)
    fake.checkout_single_target_only = True
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=[a, b], dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    assert [c.targets for c in fake.checkout_calls] == [[a, b], [a], [b]]
    assert rep.events_of("error") == []
    assert summary.error_count == 0
    assert summary.targets_pulled == 2


def test_data_pull_healthy_checkout_verifies_with_zero_retries(
    tmp_path: Path,
) -> None:
    """Healthy path: checkout materializes everything on the first call, so
    verification is stat-only — exactly one checkout invocation, no
    retries, no errors."""
    a, b = _two_synced_targets(tmp_path)
    fake, fast_fake = _synced_fakes(tmp_path, synced_count=2)
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=[a, b], dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    assert [c.targets for c in fake.checkout_calls] == [[a, b]]
    assert rep.events_of("error") == []
    assert summary.error_count == 0
    assert summary.targets_pulled == 2


def test_data_pull_crash_recovery_checkout_noop_retried_and_counted(
    tmp_path: Path,
) -> None:
    """The fast-sync-crash recovery path verifies its checkout too: a
    silently no-op'd checkout of the cached target gets the single-target
    retry, and a still-missing target is reported and drives error_count
    (previously the crash branch always claimed success)."""
    cached, missing = _two_target_project(tmp_path)
    fake, fast_fake = _crashing_fakes(tmp_path)
    fake.checkout_materializes = False
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=[cached, missing],
        dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    # Bulk checkout of the cached target, fallback pull, then the retry.
    assert [c.targets for c in fake.checkout_calls] == [[cached], [cached]]
    assert fake.pull_calls[0].targets == [missing]
    errors = rep.events_of("error")
    assert len(errors) == 1
    assert cached in errors[0][1]
    assert "not materialized by dvc checkout" in errors[0][1]
    assert summary.error_count == 1
    assert summary.targets_pulled == 1


def test_data_pull_files_format_dir_out_verifies_as_directory(
    tmp_path: Path,
) -> None:
    """Regression: the verify probe must treat a files-format .dvc dir-out
    (no top-level md5, so parse_dvc_outs leaves is_dir=False) as a
    DIRECTORY — the version_aware default shape. Previously the probe took
    the file branch, required is_file() on the materialized directory, and
    every healthy pull got a wasted single-target retry, a false
    'not materialized' error, and a non-zero exit."""
    target = _write_files_format_dvc(
        tmp_path, "data/big", [("a.parquet", _FF_BLOB_A), ("b.parquet", _FF_BLOB_B)],
    )
    fake, fast_fake = _synced_fakes(tmp_path, synced_count=1)
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=[target], dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    # The fake now materializes like real dvc: a directory with the pinned
    # files — the shape the probe must accept with zero retries.
    assert (tmp_path / "data" / "big").is_dir()
    assert (tmp_path / "data" / "big" / "a.parquet").is_file()
    assert [c.targets for c in fake.checkout_calls] == [[target]]
    assert fake.pull_calls == []
    assert rep.events_of("error") == []
    assert summary.error_count == 0
    assert summary.targets_pulled == 1


def test_data_pull_crash_recovery_files_format_dir_out_no_false_error(
    tmp_path: Path,
) -> None:
    """Same probe, crash-recovery route: a fully-cached files-format dir
    target checked out after a fast-sync crash verifies clean — one
    checkout, no retry, no error."""
    target = _write_files_format_dvc(
        tmp_path, "data/big", [("a.parquet", _FF_BLOB_A), ("b.parquet", _FF_BLOB_B)],
    )
    for md5 in (_FF_BLOB_A, _FF_BLOB_B):
        _seed_cache(tmp_path, md5)
    fake, fast_fake = _crashing_fakes(tmp_path)
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=[target], dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    assert [c.targets for c in fake.checkout_calls] == [[target]]
    assert fake.pull_calls == []
    assert rep.events_of("error") == []
    assert summary.error_count == 0
    assert summary.targets_pulled == 1


def test_data_pull_empty_files_format_dir_out_accepted_as_materialized(
    tmp_path: Path,
) -> None:
    """A files-format out pinning ZERO files (files: []) is legal DVC — the
    correct workspace state is an empty directory. It passes the cache
    probe vacuously, joins the checkout set, and the verify probe must
    accept the empty dir instead of retrying and erroring."""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "empty.dvc").write_text(
        "outs:\n  - path: empty\n    size: 0\n    files: []\n"
    )
    target = "data/empty.dvc"
    fake, fast_fake = _degraded_fakes(synced_count=0, fallback_targets=[target])
    fake.workspace = tmp_path
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=[target], dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    ws = tmp_path / "data" / "empty"
    assert ws.is_dir() and list(ws.iterdir()) == []
    # Cache-rescued into checkout (vacuously fully cached), never pulled,
    # and verified clean with zero retries.
    assert [c.targets for c in fake.checkout_calls] == [[target]]
    assert fake.pull_calls == []
    assert rep.events_of("error") == []
    assert summary.error_count == 0


def test_data_pull_empty_md5_dir_out_accepted_as_materialized(
    tmp_path: Path,
) -> None:
    """An md5-keyed dir-out pinning the canonical empty-dir manifest
    (d751713988987e9331980363e24189ce.dir, md5 of b'[]') materializes as an
    empty directory; the verify probe must not flag it."""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "empty.dvc").write_text(
        f"outs:\n  - path: empty\n    md5: {EMPTY_DIR_MD5}\n    size: 0\n"
    )
    target = "data/empty.dvc"
    fake, fast_fake = _synced_fakes(tmp_path, synced_count=1)
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=[target], dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    ws = tmp_path / "data" / "empty"
    assert ws.is_dir() and list(ws.iterdir()) == []
    assert [c.targets for c in fake.checkout_calls] == [[target]]
    assert rep.events_of("error") == []
    assert summary.error_count == 0
    assert summary.targets_pulled == 1


def test_data_pull_crash_recovery_count_excludes_stage_out_failures(
    tmp_path: Path,
) -> None:
    """Crash-branch accounting: crash recovery's checkout candidates include
    dvc.lock stage outs, but targets_pulled counts only discovered .dvc
    targets — a stage out that fails verification must drive error_count
    without being subtracted from the .dvc-target tally (previously a
    failed stage out understated targets_pulled)."""
    stage_md5 = "5e" * 16
    cached = _write_single_file_dvc(tmp_path, "data/cached.csv", _MD5_CACHED)
    _seed_cache(tmp_path, _MD5_CACHED)
    _seed_cache(tmp_path, stage_md5)
    (tmp_path / "dvc.lock").write_text(
        "schema: '2.0'\n"
        "stages:\n"
        "  build:\n"
        "    cmd: python build.py\n"
        "    outs:\n"
        "      - path: data/out.csv\n"
        f"        md5: {stage_md5}\n"
        "        size: 4\n"
    )
    fake, fast_fake = _crashing_fakes(tmp_path)
    fake.checkout_never_materializes = {"data/out.csv"}
    rep = RecordingReporter()
    summary = data_pull(
        tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=fast_fake, reporter=rep,
    )
    # Both candidates were fully cached: grouped checkout (.dvc argv, bare
    # argv), no fallback pull, then the stage out's single-target retry.
    assert [c.targets for c in fake.checkout_calls] == [
        [cached], ["data/out.csv"], ["data/out.csv"],
    ]
    assert fake.pull_calls == []
    errors = rep.events_of("error")
    assert len(errors) == 1
    assert "data/out.csv" in errors[0][1]
    # The failure is a stage out, not a discovered .dvc target: it drives
    # error_count but must NOT be subtracted from the .dvc-target count.
    assert summary.error_count == 1
    assert summary.targets_pulled == 1


def test_data_verify_aims_dvc_at_the_requested_path(tmp_path: Path) -> None:
    """`--path X` makes dvc status run in X. This is the user-visible half of
    unit A and it previously did nothing at all.

    `data_verify` took `project_path` and then threw it away:

        del project_path  # currently unused; dvc status doesn't accept a cwd arg

    So `mintd data verify --path ../other` reported on the repo the user was
    STANDING in while naming a different one — a flag that had been wired to
    the signature and no further. Nothing caught it because the fake had no
    `cwd` to record.
    """
    fake = _FakeDvcOps()
    elsewhere = tmp_path / "other-project"
    elsewhere.mkdir()

    data_verify(elsewhere, dvc_ops=fake)

    assert [c.cwd for c in fake.status_calls] == [elsewhere]
    assert fake.status_calls[0].cwd != Path.cwd()


def test_data_add_and_remove_aim_dvc_at_their_project_path(tmp_path: Path) -> None:
    """The same for `add` and `remove`, which had no repo root at all.

    Both took only a path/name and a `dvc_ops`, so the repo was whatever the
    process was standing in. The CLI now resolves it once, explicitly, at the
    composition root and passes it down.
    """
    fake = _FakeDvcOps()
    proj = tmp_path / "proj"
    proj.mkdir()
    payload = proj / "raw.csv"
    payload.write_text("data")

    data_add(payload, project_path=proj, dvc_ops=fake)
    data_remove("raw.csv.dvc", project_path=proj, dvc_ops=fake)

    assert [c.cwd for c in fake.add_calls] == [proj]
    assert [c.cwd for c in fake.remove_calls] == [proj]


def _skipped_pointer_project(root: Path) -> Path:
    """A git repo whose `data/ext/.gitignore` excludes `vendor/`, holding the
    pointer `data/ext/vendor/z.csv.dvc` (DVC never reads it) and a `code/` folder."""
    from tests._harness.git import _git

    _git(["init", "-q", "-b", "main"], cwd=root)
    (root / "code").mkdir()
    (root / "data" / "ext" / "vendor").mkdir(parents=True)
    (root / "data" / "ext" / ".gitignore").write_text("vendor\n")
    (root / "data" / "ext" / "vendor" / "z.csv.dvc").write_text(
        "outs:\n- md5: " + "f" * 32 + "\n  size: 1\n  hash: md5\n  path: z.csv\n"
    )
    return root


@pytest.mark.parametrize("target", ["data/ext/vendor/z.csv", "data/ext/vendor/../vendor/z.csv", "absolute"],
                         ids=["plain", "alias", "absolute"])
def test_a_pull_target_naming_a_skipped_pointer_is_refused_before_any_transfer(tmp_path: Path, target: str) -> None:
    """DVC refuses a pointer `.gitignore` excludes; mintd refuses it first, so
    fast-sync never fetches what DVC would never pull. However it is spelled.
    Mutations: delete the check in data_pull -> every case red; compare the
    target as typed instead of resolving it -> alias and absolute red."""
    root = _skipped_pointer_project(tmp_path)
    if target == "absolute":
        target = str(root / "data" / "ext" / "vendor" / "z.csv.dvc")
    fast, dvc = _FakeFastSyncOps(), _FakeDvcOps()
    with pytest.raises(DvcPullError, match=r"DVC skips data/ext/vendor/z\.csv\.dvc because \.gitignore rules exclude it"):
        data_pull(root, targets=[target], dvc_ops=dvc, fast_sync_ops=fast)
    assert fast.calls == [] and dvc.pull_calls == []


@pytest.mark.parametrize("target,cwd", [("data/ext/vendor/z.csv.dvc", "."), ("../data/ext/vendor/z.csv.dvc", "code")],
                         ids=["root", "subdirectory"])
def test_a_push_target_naming_a_skipped_pointer_is_refused_before_any_transfer(
    tmp_path: Path, target: str, cwd: str,
) -> None:
    """Push resolves targets against the folder it runs in, so the check does
    too. Mutations: delete the check in data_push -> both red; resolve against
    the project root instead of cwd -> subdirectory red."""
    from mintd._push_verify import PushRefused

    root = _skipped_pointer_project(tmp_path)
    dvc = _FakeDvcOps()
    with pytest.raises(PushRefused, match=r"DVC skips data/ext/vendor/z\.csv\.dvc because \.gitignore rules exclude it"):
        data_push(root, targets=[target], dvc_ops=dvc, cwd=root / cwd)
    assert dvc.push_calls == []


@pytest.mark.parametrize("here,stage_key", [(".", "dvc.yaml:build"), ("code", "code/dvc.yaml:build")],
                         ids=["root", "subdirectory"])
def test_a_bare_stage_name_is_pushed_even_beside_a_skipped_pointer_of_that_name(
    tmp_path: Path, here: str, stage_key: str,
) -> None:
    """`build` names the stage the dvc.yaml where push runs declares; a stray
    `build.dvc` beside it that .gitignore excludes is not what push reads it
    as. Mutations: drop the stage-name check in data_push -> both red; read
    the project root's dvc.yaml instead of cwd's -> subdirectory red."""
    root = _skipped_pointer_project(tmp_path)
    (root / here / "dvc.yaml").write_text("stages:\n  build:\n    cmd: make\n    outs:\n      - out.csv\n")
    (root / here / "dvc.lock").write_text(  # the stage ran
        "schema: '2.0'\nstages:\n  build:\n    cmd: make\n    outs:\n    - path: out.csv\n      hash: md5\n"
        f"      md5: {'e' * 32}\n      size: 1\n")
    (root / ".gitignore").write_text("build.dvc\n")
    (root / here / "build.dvc").write_text("outs:\n- md5: " + "f" * 32 + "\n  size: 1\n  hash: md5\n  path: build.csv\n")
    dvc = _FakeDvcOps()
    data_push(root, targets=["build"], dvc_ops=dvc, cwd=root / here)
    assert [c.targets for c in dvc.push_calls] == [[stage_key]]


def _lock_with_fan(root: Path) -> None:
    (root / "dvc.yaml").write_text("stages:\n  fan:\n    foreach: [p]\n    do:\n      cmd: x\n      outs: ['data/fan_${item}.csv']\n")
    (root / "dvc.lock").write_text(
        "schema: '2.0'\nstages:\n"
        + "".join(f"  fan@{i}:\n    cmd: x\n    outs:\n    - path: data/fan_{i}.csv\n      md5: {h * 32}\n      size: 2\n"
                  for i, h in zip("pq", "ab", strict=True))
    )


def test_a_lock_stage_dvc_does_not_list_is_never_listed(tmp_path: Path) -> None:
    """A foreach that shrank leaves `fan@q` in dvc.lock under a base dvc.yaml
    still declares. Given dvc's own stage names, the lock reader skips it and
    says so, so it is never downloaded or checked out.
    Mutation that must redden this: keep a stage dvc doesn't list."""
    from mintd._dvc_state import parse_dvc_lock_outs

    _lock_with_fan(tmp_path)
    skipped: list[str] = []
    outs = parse_dvc_lock_outs(tmp_path, "storage", declared={"fan@p"}, skipped=skipped)
    assert [o.path for o in outs] == ["data/fan_p.csv"] and skipped == ["fan@q"]
    assert [o.path for o in parse_dvc_lock_outs(tmp_path, "storage")] == ["data/fan_p.csv", "data/fan_q.csv"]


def test_a_pull_keeps_every_lock_out_when_dvc_cannot_list_stages(tmp_path: Path) -> None:
    """If `dvc stage list` fails, the pull goes on as before stage names were
    read: every lock out is kept, and dvc's own checkout says what's wrong.
    With no dvc.lock, dvc isn't asked; a list with no stages keeps them all too.
    Mutations that must redden this: read a failed list as "no stages"; skip
    every lock out when dvc lists none."""
    from mintd._dvc_ops import DvcStageListError
    from mintd._subprocess import WallTimeoutExceeded
    from mintd.data_ops import _dvc_stage_names

    dvc = _FakeDvcOps()
    dvc.stage_names_by_cwd[tmp_path] = ["fan@p"]
    assert _dvc_stage_names(tmp_path, dvc) is None  # no dvc.lock
    _lock_with_fan(tmp_path)
    assert _dvc_stage_names(tmp_path, dvc) == {"fan@p"}
    dvc.stage_names_by_cwd[tmp_path] = []
    assert _dvc_stage_names(tmp_path, dvc) == set()  # dvc lists none: the root lock is kept whole all the same
    dvc.stage_names_by_cwd[tmp_path] = ["fan@p"]
    failing = _FakeDvcOps()
    failing.stage_names_raises = DvcStageListError("dvc stage list failed (exit 255): './dvc.yaml' is invalid")
    assert _dvc_stage_names(tmp_path, failing) is None  # dvc can't list them
    dvc.stage_names_raises = WallTimeoutExceeded("command exceeded wall timeout")
    assert _dvc_stage_names(tmp_path, dvc) is None  # nor in time


def test_a_failed_checkout_still_lets_the_pull_run_and_is_raised_after(tmp_path: Path) -> None:
    """One bad step must not sink the batch: a checkout dvc fails still lets the
    pull's other steps run (an import among them would land), and the failure
    is raised after them, so the exit is non-zero.
    Mutation that must redden this: let the checkout raise before the pull."""
    from mintd._dvc_ops import DvcCheckoutError
    from mintd.data_ops import _checkout_pull_verify

    target = _write_single_file_dvc(tmp_path, "data/a.csv", _MD5_MISSING)
    fake = _FakeDvcOps()
    fake.checkout_refuses = {"data/b.csv"}  # dvc refuses the argv, exit 255
    with pytest.raises(DvcCheckoutError, match="data/b.csv"):
        _checkout_pull_verify(tmp_path, ["data/b.csv"], [target], [], "origin", dvc_ops=fake, remote=None,
                              jobs=None, extra_dvc_args=None, reporter=None)
    assert [c.targets for c in fake.pull_calls] == [[target]]


def test_a_pull_all_never_lists_a_lock_step_dvc_does_not_list(tmp_path: Path) -> None:
    """The wiring: pull-all hands dvc's stage names to the lock reader, so a
    leftover step is never pulled, and one warning names it.
    Mutation that must redden this: don't pass the names (`declared=None`)."""
    _lock_with_fan(tmp_path)
    fake = _FakeDvcOps()
    fake.stage_names_by_cwd[tmp_path] = ["fan@p"]
    rep = RecordingReporter()
    data_pull(tmp_path, targets=None, dvc_ops=fake, fast_sync_ops=_FakeFastSyncOps(), reporter=rep)
    pulled = [t for c in fake.pull_calls for t in c.targets or []]
    assert "data/fan_p.csv" in pulled and "data/fan_q.csv" not in pulled
    assert [e[1] for e in rep.events_of("warn")] == [
        "skipped dvc.lock entries for 1 stage(s) dvc.yaml no longer declares, as dvc pull does: fan@q"
    ]


def test_stage_names_are_dvcs_own_with_foreach_expanded(real_dvc, tmp_path: Path) -> None:
    """`stage_names` reads `dvc stage list --name-only` as dvc prints it, one
    stage per line, a foreach expanded to its steps."""
    from mintd._config import Timeouts
    from mintd._dvc_ops import SubprocessDvcOps

    real_dvc(["init", "-q", "--no-scm"], cwd=tmp_path, check=True)
    (tmp_path / "dvc.yaml").write_text(
        "stages:\n  fan:\n    foreach: [p, q]\n    do:\n      cmd: x\n      outs: ['fan_${item}.csv']\n"
        "  make:\n    cmd: y\n    outs: [m.csv]\n"
    )
    assert SubprocessDvcOps(timeouts=Timeouts()).stage_names(cwd=tmp_path) == ["fan@p", "fan@q", "make"]


def test_a_step_whose_item_ends_in_a_space_is_kept(real_dvc, tmp_path: Path) -> None:
    """dvc writes a foreach item's trailing space into the lock key (`fan@t `)
    but lists the step as `fan@t`, so a live step must not read as a leftover.
    Mutation that must redden this: match lock keys to dvc's names exactly."""
    import json
    import sys

    from mintd._config import Timeouts
    from mintd._dvc_ops import SubprocessDvcOps
    from mintd._dvc_state import parse_dvc_lock_outs

    real_dvc(["init", "-q", "--no-scm"], cwd=tmp_path, check=True)
    # Python writes the file, in double quotes, so cmd.exe runs it as a POSIX shell does.
    write = "import pathlib; pathlib.Path('fan_${item}.csv').write_text('${item}')"
    cmd = json.dumps(f'"{sys.executable}" -c "{write}"')
    (tmp_path / "dvc.yaml").write_text(
        "stages:\n  fan:\n    foreach: [p, 't ']\n    do:\n"
        f"      cmd: {cmd}\n      outs: ['fan_${{item}}.csv']\n"
    )
    real_dvc(["repro", "-q"], cwd=tmp_path, check=True)
    assert "'fan@t ':" in (tmp_path / "dvc.lock").read_text()
    names = SubprocessDvcOps(timeouts=Timeouts()).stage_names(cwd=tmp_path)
    skipped: list[str] = []
    outs = parse_dvc_lock_outs(tmp_path, "storage", declared=set(names), skipped=skipped)
    assert sorted(o.path for o in outs) == ["fan_p.csv", "fan_t .csv"] and skipped == []
