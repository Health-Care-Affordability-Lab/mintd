import pytest
from pathlib import Path
from datetime import date, datetime
from mintd._dvc_ops import DvcPullError
from mintd.enclave import (
    enclave_package,
    enclave_pull,
    ApprovedProduct,
    DownloadedItem,
    EnclaveManifest,
    ImportNotFound,
    InvalidTransferManifest,
    missing_downloads,
)

class _Client:
    def fetch(self, name):
        class Entry:
            repo_url = "http://fake"
        return Entry()

class _FakeDvcOps:
    def __init__(self):
        self.calls = []
        self.init_calls = []
        # WHICH REPO each import was aimed at. Separate from `calls` so the
        # existing tuple-shape assertions keep working; unit A is what made
        # this observable at all.
        self.import_cwds = []
    def init(self, *, cwd=None):
        self.init_calls.append(cwd)
    def import_(self, repo_url, path, dest, cwd, rev, force, extra_args=None):
        self.calls.append((repo_url, path, dest, rev, force))
        self.import_cwds.append(cwd)
        # Mirror real `dvc import`: the stage working dir must already exist.
        # enclave_pull is responsible for creating it (slice 47); don't mkdir
        # here, or we'd mask a regression of that fix.
        assert dest.parent.exists(), f"stage working dir {dest.parent} does not exist"
        dest.write_text("dummy-data")
        dvc_path = dest.parent / (dest.name + ".dvc")
        dvc_path.write_text("outs:\n- md5: ffffffffffffffffffffffffffffffff\n")
        return dvc_path

def test_pull_single_repo_writes_downloaded(tmp_path):
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1")
    ]).save(m_path)
    dvc = _FakeDvcOps()
    def factory(url, pin):
        class View:
            def primary_or_raise(self): return "out"
        return View()
    enclave_pull(_Client(), dvc, manifest_path=m_path, producer_view_factory=factory)
    m = EnclaveManifest.load(m_path)
    assert len(m.downloaded) == 1
    d = m.downloaded[0]
    assert d.repo == "a"
    assert d.output == "out"
    assert d.contract_pin == "1"
    assert d.artifact_pin == "f" * 32
    assert d.fetch_strategy == "dvc-import"

def test_pull_all_repos_walks_each(tmp_path):
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1"),
        ApprovedProduct(repo="b", registry_entry="e", pin="1"),
        ApprovedProduct(repo="c", registry_entry="e", pin="1")
    ]).save(m_path)
    dvc = _FakeDvcOps()
    def factory(url, pin):
        class View:
            def primary_or_raise(self): return "out"
        return View()
    enclave_pull(_Client(), dvc, manifest_path=m_path, producer_view_factory=factory)
    assert len(dvc.calls) == 3

def test_pull_source_path_override(tmp_path):
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1", source_path="manual")
    ]).save(m_path)
    dvc = _FakeDvcOps()
    def factory(url, pin):
        raise AssertionError("should not be called")
    enclave_pull(_Client(), dvc, manifest_path=m_path, producer_view_factory=factory)
    m = EnclaveManifest.load(m_path)
    assert m.downloaded[0].output == "manual"

def test_pull_all_outputs_walks_view_outputs(tmp_path):
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1", all=True)
    ]).save(m_path)
    dvc = _FakeDvcOps()
    def factory(url, pin):
        class View:
            def output_paths(self): return ["o1", "o2", "o3"]
        return View()
    enclave_pull(_Client(), dvc, manifest_path=m_path, producer_view_factory=factory)
    m = EnclaveManifest.load(m_path)
    assert len(m.downloaded) == 3

def test_pull_idempotent_skips_existing(tmp_path):
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1", source_path="out")
    ], downloaded=[
        DownloadedItem(repo="a", output="out", contract_pin="1", artifact_pin="p", 
                       fetch_strategy="dvc-import", downloaded_at=datetime.now(), local_path="lp")
    ]).save(m_path)
    dvc = _FakeDvcOps()
    def factory(url, pin): raise AssertionError("factory should not be called")
    enclave_pull(_Client(), dvc, manifest_path=m_path, producer_view_factory=factory)
    assert len(dvc.calls) == 0

def test_pull_force_re_downloads(tmp_path):
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1")
    ], downloaded=[
        DownloadedItem(repo="a", output="out", contract_pin="1", artifact_pin="p", 
                       fetch_strategy="dvc-import", downloaded_at=datetime.now(), local_path="lp")
    ]).save(m_path)
    dvc = _FakeDvcOps()
    def factory(url, pin):
        class View:
            def primary_or_raise(self): return "out"
        return View()
    enclave_pull(_Client(), dvc, manifest_path=m_path, force=True, producer_view_factory=factory)
    assert len(dvc.calls) == 1

def test_pull_force_replaces_existing_entry(tmp_path):
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1")
    ], downloaded=[
        DownloadedItem(repo="a", output="out", contract_pin="1", artifact_pin="old", 
                       fetch_strategy="dvc-import", downloaded_at=datetime(2025,1,1), local_path="old")
    ]).save(m_path)
    dvc = _FakeDvcOps()
    def factory(url, pin):
        class View:
            def primary_or_raise(self): return "out"
        return View()
    enclave_pull(_Client(), dvc, manifest_path=m_path, force=True, producer_view_factory=factory)
    enclave_pull(_Client(), dvc, manifest_path=m_path, force=True, producer_view_factory=factory)
    m = EnclaveManifest.load(m_path)
    assert len(m.downloaded) == 1
    assert m.downloaded[0].artifact_pin == "f" * 32

def test_pull_filesystem_layout(tmp_path):
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1")
    ]).save(m_path)
    dvc = _FakeDvcOps()
    def factory(url, pin):
        class View:
            def primary_or_raise(self): return "out"
        return View()
    _, written = enclave_pull(_Client(), dvc, manifest_path=m_path, 
                              producer_view_factory=factory, today=date(2026, 5, 20))
    path = Path(written[0].local_path)
    assert path.name.startswith("fffffff-2026-05-20")
    assert path.parent.name == "a"

def test_pull_preserves_transferred(tmp_path):
    from mintd.enclave import TransferredItem
    m_path = tmp_path / "enclave_manifest.yaml"
    orig = EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1")
    ], transferred=[
        TransferredItem(repo="a", contract_pin="1", artifact_pin="p", transfer_date=date(2026,5,20), 
                       transfer_id="1", local_path="lp")
    ])
    orig.save(m_path)
    dvc = _FakeDvcOps()
    def factory(url, pin):
        class View:
            def primary_or_raise(self): return "out"
        return View()
    enclave_pull(_Client(), dvc, manifest_path=m_path, producer_view_factory=factory)
    m = EnclaveManifest.load(m_path)
    assert m.transferred[0].model_dump() == orig.transferred[0].model_dump()

def test_pull_unknown_repo_raises_import_not_found(tmp_path):
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="other", registry_entry="e", pin="1")
    ]).save(m_path)
    with pytest.raises(ImportNotFound):
        enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path, repo="ghost")


def test_pull_force_does_not_duplicate_downloaded_entries(tmp_path):
    """Regression: --force previously appended a new DownloadedItem without
    removing the matching existing entry, growing the manifest by one row
    per pull."""
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(
        enclave_name="test",
        approved_products=[
            ApprovedProduct(repo="a", registry_entry="e", pin="1", source_path="out"),
        ],
        downloaded=[
            DownloadedItem(
                repo="a", output="out", contract_pin="1", artifact_pin="old",
                fetch_strategy="dvc-import", downloaded_at=datetime(2025, 1, 1),
                local_path="downloads/a/old-2025-01-01",
            ),
        ],
    ).save(m_path)
    dvc = _FakeDvcOps()
    enclave_pull(
        _Client(), dvc, manifest_path=m_path,
        downloads_root=tmp_path / "downloads", force=True, today=date(2026, 5, 20),
    )
    reloaded = EnclaveManifest.load(m_path)
    assert len(reloaded.downloaded) == 1
    assert reloaded.downloaded[0].artifact_pin == "f" * 32


@pytest.mark.parametrize("force", [False, True])
def test_pull_handles_stale_destination_from_interrupted_run(tmp_path, force):
    """Regression: shutil.move into an existing directory nests it instead
    of overwriting. enclave_pull must clear the final destination before
    move to recover from a previous interrupted run. Under --force too, where
    this per-output clear is the only one: the version folder is never cleared
    whole.

    Mutation: drop the clear of the final destination -> red, in both cells."""
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(
        enclave_name="test",
        approved_products=[
            ApprovedProduct(repo="a", registry_entry="e", pin="1", source_path="out"),
        ],
    ).save(m_path)
    stale_dir = tmp_path / "downloads" / "a" / f"{'f' * 7}-2026-05-20" / "out"
    stale_dir.mkdir(parents=True)
    (stale_dir / "old_file").write_text("stale data")

    dvc = _FakeDvcOps()
    enclave_pull(
        _Client(), dvc, manifest_path=m_path,
        downloads_root=tmp_path / "downloads", today=date(2026, 5, 20), force=force,
    )
    final = tmp_path / "downloads" / "a" / f"{'f' * 7}-2026-05-20" / "out"
    assert final.exists()
    # Defensive removal prevented the nested out/out structure.
    assert not (final / "out").exists()


def test_pull_clears_stale_staging_dir_from_interrupted_run(tmp_path):
    """Regression: if a prior interrupted run left files in downloads/<repo>/_staging/,
    the next pull would fail because dvc_ops.import_ would refuse to overwrite.
    enclave_pull must clear _staging at the top of each output's loop iteration.

    Mutation: drop that clear, or the one after the move -> red."""
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(
        enclave_name="test",
        approved_products=[
            ApprovedProduct(repo="a", registry_entry="e", pin="1", source_path="out"),
        ],
    ).save(m_path)
    # Pre-stage a stale _staging dir with a folder at the dest location.
    staging = tmp_path / "downloads" / "a" / "_staging"
    (staging / "out").mkdir(parents=True)
    (staging / "out" / "part.csv").write_text("stale staging data")

    dvc = _FakeDvcOps()
    _, written = enclave_pull(
        _Client(), dvc, manifest_path=m_path,
        downloads_root=tmp_path / "downloads", today=date(2026, 5, 20),
    )
    # Pull succeeded; _staging was cleared before dvc_ops.import_ wrote into it.
    assert len(written) == 1
    # The cleanup at end of loop removes _staging again.
    assert not staging.exists()


def test_enclave_pull_updates_status_per_producer(tmp_path):
    """Slice 38a: enclave_pull fires one update_status per producer with an
    (i/N) suffix, in order, BEFORE the idempotence skip (so N == #producers)."""
    class _RecordingReporter:
        def __init__(self):
            self.labels = []
        def update_status(self, msg):
            self.labels.append(msg)

    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1"),
        ApprovedProduct(repo="b", registry_entry="e", pin="1"),
        ApprovedProduct(repo="c", registry_entry="e", pin="1"),
    ]).save(m_path)
    dvc = _FakeDvcOps()

    def factory(url, pin):
        class View:
            def primary_or_raise(self): return "out"
        return View()

    rep = _RecordingReporter()
    enclave_pull(_Client(), dvc, manifest_path=m_path, producer_view_factory=factory, reporter=rep)
    assert len(rep.labels) == 3
    assert "(1/3)" in rep.labels[0]
    assert "(2/3)" in rep.labels[1]
    assert "(3/3)" in rep.labels[2]


def test_enclave_pull_wraps_dvc_error_as_enclave_pull_error(tmp_path):
    """A failing dvc_ops.import_ surfaces as EnclavePullError carrying .repo."""
    from mintd._dvc_ops import DvcPullError
    from mintd.enclave import EnclavePullError

    class _FailingDvcOps:
        def init(self, *, cwd=None):
            pass
        def import_(self, repo_url, path, dest, cwd, rev, force, extra_args=None):
            raise DvcPullError("network down")

    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="repo-b", registry_entry="e", pin="1"),
    ]).save(m_path)

    def factory(url, pin):
        class View:
            def primary_or_raise(self): return "out"
        return View()

    with pytest.raises(EnclavePullError) as ei:
        enclave_pull(_Client(), _FailingDvcOps(), manifest_path=m_path, producer_view_factory=factory)
    assert ei.value.repo == "repo-b"



def test_an_unreachable_producer_keeps_its_own_hint(tmp_path, monkeypatch):
    """dvc import refused or unable to reach the producer: the enclave error
    keeps that error's hint (set up gh, or check the network) rather than a
    bare retry, which would be refused again.
    Mutation: drop the DvcImportRepoUnreachable branch -> "retry: …", red."""
    from mintd._dvc_ops import DvcImportRepoUnreachable
    from mintd.enclave import EnclavePullError
    from tests._harness.access import answer_access_check

    # gh answers from the harness, not the runner; nothing else runs
    monkeypatch.setattr("mintd._registry_git_ops.subprocess.run", lambda argv, **kw: answer_access_check(argv))

    cause = DvcImportRepoUnreachable("dvc import not run: …", "https://github.com/example-lab/demo")

    class _RefusedDvcOps:
        def init(self, *, cwd=None):
            pass

        def import_(self, repo_url, path, dest, cwd, rev, force, extra_args=None):
            raise cause

    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="repo-b", registry_entry="e", pin="1"),
    ]).save(m_path)

    def factory(url, pin):
        class View:
            def primary_or_raise(self): return "out"
        return View()

    with pytest.raises(EnclavePullError) as ei:
        enclave_pull(_Client(), _RefusedDvcOps(), manifest_path=m_path, producer_view_factory=factory)
    assert ei.value.hint == cause.hint and cause.hint
    assert "retry: mintd enclave pull" not in ei.value.hint

def test_a_missing_dvc_keeps_its_install_hint_and_exit_2(tmp_path):
    """dvc missing in an enclave that already has `.dvc/`: the import is the first dvc call. The error names the
    producer but keeps dvc's install hint and exit 2, as from any verb, not "retry", which fails the same way.
    Mutation: drop the DvcNotInstalled branch -> "retry: …" at exit 1, red."""
    from mintd._dvc_ops import DvcNotInstalled
    from mintd.enclave import EnclavePullError

    cause = DvcNotInstalled("mintd's bundled dvc is missing — reinstall mintd.")

    class _NoDvcOps:
        def init(self, *, cwd=None):
            raise AssertionError("the enclave has .dvc/ already")

        def import_(self, repo_url, path, dest, cwd, rev, force, extra_args=None):
            raise cause

    (tmp_path / ".dvc").mkdir()
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="repo-b", registry_entry="e", pin="1"),
    ]).save(m_path)

    def factory(url, pin):
        class View:
            def primary_or_raise(self): return "out"
        return View()

    with pytest.raises(EnclavePullError) as ei:
        enclave_pull(_Client(), _NoDvcOps(), manifest_path=m_path, producer_view_factory=factory)
    assert (ei.value.exit_code, ei.value.hint) == (2, cause.hint)
    assert "mintd's bundled dvc is missing" in str(ei.value)

# Slice 47 — lazy `dvc init` so a fresh enclave (no `.dvc/`) pulls without a
# manual `dvc init`.

def _single_out_factory(url, pin):
    class View:
        def primary_or_raise(self): return "out"
    return View()


def test_pull_lazy_inits_dvc_when_no_dvc_dir(tmp_path):
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1")
    ]).save(m_path)
    dvc = _FakeDvcOps()
    enclave_pull(_Client(), dvc, manifest_path=m_path, producer_view_factory=_single_out_factory)
    assert dvc.init_calls == [m_path.parent]


def test_pull_skips_init_when_dvc_dir_exists(tmp_path):
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1")
    ]).save(m_path)
    (tmp_path / ".dvc").mkdir()
    dvc = _FakeDvcOps()
    enclave_pull(_Client(), dvc, manifest_path=m_path, producer_view_factory=_single_out_factory)
    assert dvc.init_calls == []


class _PartialFailDvc:
    """dvc_ops double that fetches every repo except `fail_repo`, which raises.

    Derives the repo from the dest layout (downloads/<repo>/_staging/<name>) so
    no catalog wiring is needed. Mirrors _FakeDvcOps, including the
    stage-working-dir existence guard.
    """

    def __init__(self, fail_repo):
        self.fail_repo = fail_repo
        self.calls = []

    def init(self, *, cwd=None):
        pass

    def import_(self, repo_url, path, dest, cwd, rev, force, extra_args=None):
        self.calls.append((repo_url, path, dest, rev, force))
        repo = dest.parent.parent.name
        if repo == self.fail_repo:
            raise DvcPullError("boom")
        assert dest.parent.exists(), f"stage working dir {dest.parent} does not exist"
        dest.write_text("dummy-data")
        dvc_path = dest.parent / (dest.name + ".dvc")
        dvc_path.write_text("outs:\n- md5: ffffffffffffffffffffffffffffffff\n")
        return dvc_path


def test_pull_partial_run_persists_completed_products(tmp_path):
    """Defect 1: a later producer's failure must not discard the earlier
    products' downloaded[] rows. The completed product is persisted and a
    re-run skips it — while the bad producer still aborts loudly."""
    from mintd.enclave import EnclavePullError

    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="good", registry_entry="e", pin="1", source_path="ok"),
        ApprovedProduct(repo="bad", registry_entry="e", pin="1", source_path="boom"),
    ]).save(m_path)
    downloads = tmp_path / "downloads"

    # Run 1: aborts on `bad`, but `good` was already fetched+moved.
    dvc1 = _PartialFailDvc("bad")
    with pytest.raises(EnclavePullError) as ei:
        enclave_pull(_Client(), dvc1, manifest_path=m_path,
                     downloads_root=downloads, today=date(2026, 5, 20))
    assert ei.value.repo == "bad"
    m1 = EnclaveManifest.load(m_path)
    assert [d.repo for d in m1.downloaded] == ["good"]

    # Run 2: `good` is fast-skipped (not re-imported); `bad` still aborts.
    dvc2 = _PartialFailDvc("bad")
    with pytest.raises(EnclavePullError):
        enclave_pull(_Client(), dvc2, manifest_path=m_path,
                     downloads_root=downloads, today=date(2026, 5, 20))
    imported_repos = [Path(c[2]).parent.parent.name for c in dvc2.calls]
    assert imported_repos == ["bad"]  # `good` skipped, only `bad` attempted
    assert [d.repo for d in EnclaveManifest.load(m_path).downloaded] == ["good"]


def test_all_already_downloaded_fires_for_primary(tmp_path):
    """Defect 2: a recorded primary product (stored output is a RESOLVED path,
    not the dead 'primary' sentinel) fast-skips on re-run with no catalog fetch
    and no dvc import."""
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1"),
    ], downloaded=[
        DownloadedItem(repo="a", output="data/final/", contract_pin="1", artifact_pin="p",
                       fetch_strategy="dvc-import", downloaded_at=datetime.now(), local_path="lp"),
    ]).save(m_path)

    class _NoFetchClient:
        def fetch(self, name):
            raise AssertionError("catalog fetch must not happen on re-run")

    def factory(url, pin):
        raise AssertionError("producer resolve must not happen on re-run")

    dvc = _FakeDvcOps()
    _, written = enclave_pull(_NoFetchClient(), dvc, manifest_path=m_path,
                              producer_view_factory=factory)
    assert dvc.calls == []
    assert written == []


def test_pull_force_failure_preserves_failing_products_row(tmp_path):
    """Under --force a row is pruned+re-appended atomically on success; if a
    product's re-import FAILS, its pre-existing downloaded[] row must survive
    the failure flush (not be dropped, which would orphan its on-disk data)."""
    from mintd.enclave import EnclavePullError

    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="good", registry_entry="e", pin="1", source_path="ok"),
        ApprovedProduct(repo="bad", registry_entry="e", pin="1", source_path="boom"),
    ], downloaded=[
        DownloadedItem(repo="good", output="ok", contract_pin="1", artifact_pin="oldg",
                       fetch_strategy="dvc-import", downloaded_at=datetime.now(), local_path="lpg"),
        DownloadedItem(repo="bad", output="boom", contract_pin="1", artifact_pin="oldb",
                       fetch_strategy="dvc-import", downloaded_at=datetime.now(), local_path="lpb"),
    ]).save(m_path)
    downloads = tmp_path / "downloads"

    dvc = _PartialFailDvc("bad")
    with pytest.raises(EnclavePullError) as ei:
        enclave_pull(_Client(), dvc, manifest_path=m_path, force=True,
                     downloads_root=downloads, today=date(2026, 5, 20))
    assert ei.value.repo == "bad"

    m = EnclaveManifest.load(m_path)
    # `bad`'s pre-existing row survives (import failed, prune never ran); `good`
    # was re-imported so its row is replaced (not duplicated).
    assert sorted(d.repo for d in m.downloaded) == ["bad", "good"]
    bad_rows = [d for d in m.downloaded if d.repo == "bad"]
    assert len(bad_rows) == 1 and bad_rows[0].artifact_pin == "oldb"
    good_rows = [d for d in m.downloaded if d.repo == "good"]
    assert len(good_rows) == 1 and good_rows[0].artifact_pin == "f" * 32


class _FailOnOutputDvc:
    """dvc_ops double that fails on one specific output path."""

    def __init__(self, fail_output):
        self.fail_output = fail_output
        self.calls = []

    def init(self, *, cwd=None):
        pass

    def import_(self, repo_url, path, dest, cwd, rev, force, extra_args=None):
        self.calls.append(path)
        if path == self.fail_output:
            raise DvcPullError("boom")
        assert dest.parent.exists(), f"stage working dir {dest.parent} does not exist"
        dest.write_text("dummy-data")
        dvc_path = dest.parent / (dest.name + ".dvc")
        dvc_path.write_text("outs:\n- md5: ffffffffffffffffffffffffffffffff\n")
        return dvc_path


def test_pull_all_product_partial_outputs_persist_before_failure(tmp_path):
    """Defect 1 (intra-`all`): when a multi-output `all` product fails on a
    later output, the earlier outputs already fetched are persisted before the
    abort, and a re-run inner-skips them and retries only the missing output."""
    from mintd.enclave import EnclavePullError

    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1", all=True),
    ]).save(m_path)
    downloads = tmp_path / "downloads"

    def factory(url, pin):
        class View:
            def output_paths(self): return ["o1", "o2"]
        return View()

    # Run 1: o1 succeeds, o2 aborts. o1's row must persist despite the abort.
    dvc1 = _FailOnOutputDvc("o2")
    with pytest.raises(EnclavePullError):
        enclave_pull(_Client(), dvc1, manifest_path=m_path, downloads_root=downloads,
                     producer_view_factory=factory, today=date(2026, 5, 20))
    m = EnclaveManifest.load(m_path)
    assert [d.output for d in m.downloaded] == ["o1"]

    # Run 2: o1 inner-skipped (already downloaded), only o2 retried.
    dvc2 = _FailOnOutputDvc("o2")
    with pytest.raises(EnclavePullError):
        enclave_pull(_Client(), dvc2, manifest_path=m_path, downloads_root=downloads,
                     producer_view_factory=factory, today=date(2026, 5, 20))
    assert dvc2.calls == ["o2"]


def test_enclave_pull_imports_into_the_enclave_from_an_unrelated_cwd(
    tmp_path, monkeypatch
):
    """The custody bug, pinned: `dvc import` is aimed at the enclave, never at
    whatever repo the caller happens to be standing in.

    Before unit A, `enclave_pull` pinned the working directory for `init`
    (`cwd=manifest_path.parent`) and could not pass one to `import_` at all —
    the protocol had no `cwd` on that verb. Run from anywhere but the enclave,
    a pull cached the producer's restricted bytes into the *enclosing* repo's
    `.dvc/cache` and staged dvc's bookkeeping into that repo's git index, at
    exit 0. Measured against real dvc 3.67.1 with the enclave nested one level
    down: outer cache 1 blob, enclave cache 0.

    This is the fake-backed half; `tests/test_harness_contract.py::
    test_enclave_pull_caches_into_the_enclave_not_the_outer_repo` runs the
    same claim through real dvc and checks where the bytes actually land.

    The shared `_FakeDvcOps` records `cwd` on every call tuple and is pinned
    elsewhere; this module's local double writes `dest`, which `enclave_pull`
    then moves, so it is the one that can drive the whole lane.
    """
    enclave = tmp_path / "enclave"
    enclave.mkdir()
    m_path = enclave / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1")
    ]).save(m_path)

    dvc = _FakeDvcOps()

    def factory(url, pin):
        class View:
            def primary_or_raise(self): return "out"
        return View()

    # Stand somewhere else entirely -- the shape that used to corrupt.
    monkeypatch.chdir(tmp_path)
    enclave_pull(_Client(), dvc, manifest_path=m_path, producer_view_factory=factory)

    assert dvc.import_cwds == [enclave], "dvc import was not aimed at the enclave"
    assert dvc.init_calls == [enclave]
    # init and import must agree about where they run; disagreeing is the
    # failure mode that produced the misdirecting "re-run" hint.
    assert dvc.import_cwds[0] == dvc.init_calls[0]


# --- P5: one producer, many subscriptions (issue33) -------------------------
# THE REACHABILITY TRAP. `_all_already_downloaded`'s primary fast-path keys on
# (repo, contract_pin), and its own comment used to cite "enclave_add rejects
# duplicate repos" as the proof that key is exact. P5 deletes that guard, so a
# SIBLING row's downloaded[] entry now satisfies (repo, pin) without the primary
# having been fetched -- pull exits 0 having fetched nothing. Both sibling
# shapes get their own test: a frozenset of sibling source_paths would cover
# the first and silently miss the second, because an `all` row has no path.


def _primary_factory():
    def factory(url, pin):
        class View:
            def primary_or_raise(self):
                return "data/primary/"
            def output_paths(self):
                return ["data/final/x", "data/primary/"]
        return View()
    return factory


def test_pull_primary_not_fast_skipped_by_sibling_path_row(tmp_path):
    """PULL half of P5's binding invariant: a repo subscribed to a path AND its
    primary, path fetched first, must still fetch the primary."""
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1", source_path="data/final/x"),
        ApprovedProduct(repo="a", registry_entry="e", pin="1"),
    ], downloaded=[
        DownloadedItem(repo="a", output="data/final/x", contract_pin="1", artifact_pin="p",
                       fetch_strategy="dvc-import", downloaded_at=datetime.now(), local_path="lp"),
    ]).save(m_path)

    dvc = _FakeDvcOps()
    _, written = enclave_pull(_Client(), dvc, manifest_path=m_path,
                              producer_view_factory=_primary_factory())

    assert [c[1] for c in dvc.calls] == ["data/primary/"]
    assert [d.output for d in written] == ["data/primary/"]


def test_pull_primary_not_fast_skipped_by_sibling_all_row(tmp_path):
    """The shape a sibling-source_path design misses: an `all` row has
    source_path None, so it contributes no path to discriminate on.

    The `all` row must import NOTHING here, or it would fetch the primary
    itself and the assertion would hold with the guard deleted -- i.e. the test
    would be vacuous. So its outputs are already in downloaded[], and the only
    thing that can put `data/primary/` on the wire is the primary row escaping
    the (repo, pin) fast-skip.
    """
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1", all=True),
        ApprovedProduct(repo="a", registry_entry="e", pin="1"),
    ], downloaded=[
        DownloadedItem(repo="a", output="data/final/x", contract_pin="1", artifact_pin="p",
                       fetch_strategy="dvc-import", downloaded_at=datetime.now(), local_path="lp"),
    ]).save(m_path)

    def factory(url, pin):
        class View:
            def primary_or_raise(self):
                return "data/primary/"
            def output_paths(self):
                return ["data/final/x"]
        return View()

    dvc = _FakeDvcOps()
    _, written = enclave_pull(_Client(), dvc, manifest_path=m_path,
                              producer_view_factory=factory)

    assert [c[1] for c in dvc.calls] == ["data/primary/"]
    assert [d.output for d in written] == ["data/primary/"]


def test_pull_overlapping_rows_import_each_output_once(tmp_path):
    """N2: the inner dedup read the PRE-RUN downloaded[] snapshot, so two rows
    resolving to overlapping outputs imported the shared one twice and appended
    a duplicate provenance row to a custody manifest."""
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1", source_path="data/final/x"),
        ApprovedProduct(repo="a", registry_entry="e", pin="1", all=True),
    ]).save(m_path)

    dvc = _FakeDvcOps()
    _, written = enclave_pull(_Client(), dvc, manifest_path=m_path,
                              producer_view_factory=_primary_factory())

    assert [c[1] for c in dvc.calls] == ["data/final/x", "data/primary/"]
    outputs = [d.output for d in EnclaveManifest.load(m_path).downloaded]
    assert outputs == ["data/final/x", "data/primary/"]
    assert len(outputs) == len(set(outputs))


def test_pull_status_names_the_subscription(tmp_path):
    """Two rows of one repo used to render two identical status lines."""
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1", source_path="data/final/x"),
        ApprovedProduct(repo="a", registry_entry="e", pin="1"),
    ]).save(m_path)

    class _RecordingReporter:
        def __init__(self):
            self.statuses = []
        def update_status(self, msg):
            self.statuses.append(msg)

    reporter = _RecordingReporter()
    enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path,
                 producer_view_factory=_primary_factory(), reporter=reporter)

    assert len(reporter.statuses) == 2
    assert len(set(reporter.statuses)) == 2
    assert "data/final/x" in reporter.statuses[0]
    assert "<primary>" in reporter.statuses[1]


def test_pull_force_still_imports_a_shared_output_only_once(tmp_path):
    """N2 under --force. Two rows of one repo resolving to the same output must
    not import it twice in ONE run: --force means "re-fetch across runs", never
    "fetch the same thing twice in this run", and a duplicate append lands in a
    custody manifest."""
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1", source_path="data/final/x"),
        ApprovedProduct(repo="a", registry_entry="e", pin="1", all=True),
    ]).save(m_path)

    dvc = _FakeDvcOps()
    enclave_pull(_Client(), dvc, manifest_path=m_path, force=True,
                 producer_view_factory=_primary_factory())

    assert [c[1] for c in dvc.calls] == ["data/final/x", "data/primary/"]
    outputs = [d.output for d in EnclaveManifest.load(m_path).downloaded]
    assert len(outputs) == len(set(outputs)), f"duplicate provenance rows: {outputs}"


# Fresh-clone wedge. A fresh
# clone tracks the manifest but not downloads/, so every row fast-skips off
# downloaded[] without a stat and the pull ends in a bare "nothing to pull"
# while `enclave package` then dies on the first missing dir. The fix: stat
# each in-scope downloaded[] row and REPORT the missing ones by name; NEVER
# auto-pull — a deliberate prune-after-transfer must stay pruned, and the
# manifest records no prunes, so a missing path is indistinguishable from one.

class _WarnRecorder:
    def __init__(self):
        self.warnings = []
    def update_status(self, msg):
        pass
    def warn(self, msg):
        self.warnings.append(msg)


def test_fresh_clone_reports_missing_downloads_by_name(tmp_path):
    m_path = tmp_path / "enclave_manifest.yaml"
    gone = tmp_path / "downloads" / "acme" / "ppppppp-2026-01-01"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="acme", registry_entry="e", pin="pin1234abc",
                        source_path="data/final/x"),
    ], downloaded=[
        DownloadedItem(repo="acme", output="data/final/x", contract_pin="pin1234abc",
                       artifact_pin="p", fetch_strategy="dvc-import",
                       downloaded_at=datetime.now(), local_path=str(gone)),
    ]).save(m_path)
    dvc = _FakeDvcOps()
    def factory(url, pin):
        raise AssertionError("fast-skip must not resolve the producer")
    rep = _WarnRecorder()
    _, written = enclave_pull(_Client(), dvc, manifest_path=m_path,
                              producer_view_factory=factory, reporter=rep)
    assert dvc.calls == []  # never auto-pull: a pruned file stays pruned
    assert written == []
    row_warns = [w for w in rep.warnings if str(gone) in w]
    assert len(row_warns) == 1
    assert "acme" in row_warns[0]
    assert "data/final/x" in row_warns[0]
    assert "pin1234" in row_warns[0]
    assert any("mintd enclave pull --force" in w for w in rep.warnings)


def test_missing_report_scoped_to_repo_filter(tmp_path):
    m_path = tmp_path / "enclave_manifest.yaml"
    gone_a = tmp_path / "downloads" / "acme" / "x"
    gone_b = tmp_path / "downloads" / "beta" / "y"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="acme", registry_entry="e", pin="1", source_path="out-a"),
        ApprovedProduct(repo="beta", registry_entry="e", pin="1", source_path="out-b"),
    ], downloaded=[
        DownloadedItem(repo="acme", output="out-a", contract_pin="1", artifact_pin="p",
                       fetch_strategy="dvc-import", downloaded_at=datetime.now(),
                       local_path=str(gone_a)),
        DownloadedItem(repo="beta", output="out-b", contract_pin="1", artifact_pin="p",
                       fetch_strategy="dvc-import", downloaded_at=datetime.now(),
                       local_path=str(gone_b)),
    ]).save(m_path)
    rep = _WarnRecorder()
    def factory(url, pin):
        raise AssertionError("fast-skip must not resolve the producer")
    enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path, repo="beta",
                 producer_view_factory=factory, reporter=rep)
    assert any("out-b" in w for w in rep.warnings)
    assert not any("out-a" in w for w in rep.warnings)
    assert any("mintd enclave pull --force beta" in w for w in rep.warnings)


def test_missing_report_silent_when_downloads_present(tmp_path):
    m_path = tmp_path / "enclave_manifest.yaml"
    present = tmp_path / "downloads" / "acme" / "ppppppp-2026-01-01"
    (present / "out").mkdir(parents=True)  # the row's output, inside its version folder
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="acme", registry_entry="e", pin="1", source_path="out"),
    ], downloaded=[
        DownloadedItem(repo="acme", output="out", contract_pin="1", artifact_pin="p",
                       fetch_strategy="dvc-import", downloaded_at=datetime.now(),
                       local_path=str(present)),
    ]).save(m_path)
    rep = _WarnRecorder()
    def factory(url, pin):
        raise AssertionError("fast-skip must not resolve the producer")
    enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path,
                 producer_view_factory=factory, reporter=rep)
    assert rep.warnings == []


def test_force_pull_clears_superseded_pin_rows_after_bump(tmp_path):
    # Review round 1: `enclave bump` rewrites approved_products[].pin ONLY, so
    # downloaded[] keeps its row at the old contract_pin. On a fresh clone that
    # row stats missing and the D7 hint prescribes `--force` — which must
    # actually clear it (the per-repo stale-pin prune drops rows at
    # non-approved pins once the repo's imports succeed), or the warning
    # recurs on every future pull and its own remediation is a lie.
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="acme", registry_entry="e", pin="pin2new", source_path="out"),
    ], downloaded=[
        DownloadedItem(repo="acme", output="out", contract_pin="pin1old",
                       artifact_pin="p", fetch_strategy="dvc-import",
                       downloaded_at=datetime.now(),
                       local_path=str(tmp_path / "downloads" / "acme" / "aaaaaaa-2026-01-01")),
    ]).save(m_path)
    rep = _WarnRecorder()
    def factory(url, pin):
        raise AssertionError("source_path is set; factory must not be called")
    enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path, force=True,
                 producer_view_factory=factory, reporter=rep)
    rows = [(d.output, d.contract_pin) for d in EnclaveManifest.load(m_path).downloaded]
    assert rows == [("out", "pin2new")], f"superseded row survived --force: {rows}"
    assert rep.warnings == []  # the hint's promise: --force clears the report


def test_force_pull_sibling_failure_preserves_failing_siblings_row(tmp_path):
    # Review round 3: multi-subscription repos (a supported shape as of
    # ff40b00) broke the prune's own never-drop rule. The per-repo stale-pin
    # prune fired after EACH subscription, so subscription 1's success pruned
    # sibling 2's superseded row before sibling 2 re-imported -- and when
    # sibling 2 then failed, its custody row was flushed away while its old
    # data lingered on disk. The prune now runs AFTER the loop, which a
    # failure never reaches (the except re-raises), so it is exactly "every
    # in-scope subscription succeeded or skipped".
    #
    # Mutation: move the prune back inside the `for` body -> subscription 1's
    # success drops sibling 2's pinBold row, the failure flush persists the
    # loss, and this test fails on the vanished row.
    from mintd._dvc_ops import DvcPullError
    from mintd.enclave import EnclavePullError

    class _SecondImportFails(_FakeDvcOps):
        def import_(self, repo_url, path, dest, cwd, rev, force, extra_args=None):
            if len(self.calls) >= 1:
                self.calls.append((repo_url, path, dest, rev, force))
                raise DvcPullError("network down mid-run")
            return super().import_(repo_url, path, dest, cwd, rev, force, extra_args)

    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        # Both subscriptions of one repo, both already bumped to new pins.
        ApprovedProduct(repo="acme", registry_entry="e", pin="pinAnew", source_path="out-a"),
        ApprovedProduct(repo="acme", registry_entry="e", pin="pinBnew", source_path="out-b"),
    ], downloaded=[
        DownloadedItem(repo="acme", output="out-a", contract_pin="pinAold",
                       artifact_pin="p", fetch_strategy="dvc-import",
                       downloaded_at=datetime.now(),
                       local_path=str(Path("downloads") / "acme" / "aaaaaaa-2026-01-01")),
        DownloadedItem(repo="acme", output="out-b", contract_pin="pinBold",
                       artifact_pin="p", fetch_strategy="dvc-import",
                       downloaded_at=datetime.now(),
                       local_path=str(Path("downloads") / "acme" / "bbbbbbb-2026-01-01")),
    ]).save(m_path)

    def factory(url, pin):
        raise AssertionError("source_path is set; factory must not be called")

    with pytest.raises(EnclavePullError):
        enclave_pull(_Client(), _SecondImportFails(), manifest_path=m_path,
                     force=True, producer_view_factory=factory)

    rows = {(d.output, d.contract_pin)
            for d in EnclaveManifest.load(m_path).downloaded}
    # Subscription 1 replaced its own row; subscription 2 failed, so BOTH its
    # old row (custody record of the data still on disk) must survive.
    assert ("out-b", "pinBold") in rows, (
        f"failing sibling's custody row was pruned by its sibling's success: {rows}"
    )
    assert ("out-a", "pinAnew") in rows


def test_missing_stat_resolves_relative_local_path_against_enclave_root(tmp_path):
    # Review round 1: production rows carry enclave-relative local_paths
    # (downloads_root derives from manifest_path.parent). The D7 stat must
    # anchor there, not on the process cwd — this test deliberately does NOT
    # chdir into the enclave.
    m_path = tmp_path / "enclave_manifest.yaml"
    rel = Path("downloads") / "acme" / "ppppppp-2026-01-01"
    (tmp_path / rel / "out").mkdir(parents=True)  # the row's output, inside its version folder
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="acme", registry_entry="e", pin="1", source_path="out"),
    ], downloaded=[
        DownloadedItem(repo="acme", output="out", contract_pin="1", artifact_pin="p",
                       fetch_strategy="dvc-import", downloaded_at=datetime.now(),
                       local_path=str(rel)),
    ]).save(m_path)
    rep = _WarnRecorder()
    def factory(url, pin):
        raise AssertionError("fast-skip must not resolve the producer")
    enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path,
                 producer_view_factory=factory, reporter=rep)
    assert rep.warnings == [], f"false missing report from foreign cwd: {rep.warnings}"


def test_force_pull_clears_rows_of_outputs_dropped_across_bump(tmp_path):
    # Review round 2: the (repo, output) force-prune only reaches a stale row
    # whose output name is still in the current pin's resolved set. A producer
    # that DROPPED or RENAMED an output across the bump leaves a row at the
    # old pin matching no current output — it must go too, or the D7 report
    # recurs on every pull and its own --force hint can never clear it.
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="acme", registry_entry="e", pin="pin2new", all=True),
    ], downloaded=[
        DownloadedItem(repo="acme", output="y", contract_pin="pin1old",
                       artifact_pin="p", fetch_strategy="dvc-import",
                       downloaded_at=datetime.now(),
                       local_path=str(tmp_path / "downloads" / "acme" / "aaa-old-y")),
    ]).save(m_path)
    rep = _WarnRecorder()
    def factory(url, pin):
        class View:
            def output_paths(self): return ["x"]  # "y" is gone at pin2new
        return View()
    enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path, force=True,
                 producer_view_factory=factory, reporter=rep)
    rows = [(d.output, d.contract_pin) for d in EnclaveManifest.load(m_path).downloaded]
    assert rows == [("x", "pin2new")], f"dropped-output row survived --force: {rows}"
    assert rep.warnings == []  # the hint's promise: --force clears the report


def test_repo_scoped_force_prune_leaves_other_repos_rows_alone(tmp_path):
    # The round-2 stale-pin prune must stay scoped to the repo whose imports
    # completed: a `--force acme` pull may not judge beta's rows against
    # acme's approved pins.
    m_path = tmp_path / "enclave_manifest.yaml"
    beta_dir = tmp_path / "downloads" / "beta" / "bbb-2026-01-01"
    beta_dir.mkdir(parents=True)
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="acme", registry_entry="e", pin="pin2new", all=True),
        ApprovedProduct(repo="beta", registry_entry="e", pin="pinBeta", source_path="out-b"),
    ], downloaded=[
        DownloadedItem(repo="acme", output="y", contract_pin="pin1old",
                       artifact_pin="p", fetch_strategy="dvc-import",
                       downloaded_at=datetime.now(),
                       local_path=str(tmp_path / "downloads" / "acme" / "aaa-old-y")),
        DownloadedItem(repo="beta", output="out-b", contract_pin="pinBeta",
                       artifact_pin="q", fetch_strategy="dvc-import",
                       downloaded_at=datetime.now(), local_path=str(beta_dir)),
    ]).save(m_path)
    rep = _WarnRecorder()
    def factory(url, pin):
        class View:
            def output_paths(self): return ["x"]
        return View()
    enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path, repo="acme",
                 force=True, producer_view_factory=factory, reporter=rep)
    rows = [(d.repo, d.output, d.contract_pin)
            for d in EnclaveManifest.load(m_path).downloaded]
    assert ("beta", "out-b", "pinBeta") in rows, f"bystander row pruned: {rows}"
    assert ("acme", "y", "pin1old") not in rows, f"stale row survived: {rows}"
    assert ("acme", "x", "pin2new") in rows
    assert rep.warnings == []


def test_pull_with_relative_subdir_manifest_reports_no_false_missing(tmp_path, monkeypatch):
    # Review round 2 (blast): a relative MULTI-SEGMENT manifest_path used to
    # store local_path with the parent prefix ("sub/downloads/...") which
    # missing_downloads re-prepended ("sub/sub/downloads/...") — so the very
    # row this pull just wrote was reported missing, with a --force hint.
    # Round 4 fixed the cause instead of the prefix: the stat no longer
    # re-prepends anything, because it rebuilds the dir from THIS enclave's
    # downloads_root + the row's version folder — `_row_download_dir`, the
    # formula `enclave_package` already used.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "sub").mkdir()
    m_path = Path("sub") / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="acme", registry_entry="e", pin="1", source_path="out"),
    ]).save(m_path)
    rep = _WarnRecorder()
    def factory(url, pin):
        raise AssertionError("source_path is set; factory must not be called")
    enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path,
                 producer_view_factory=factory, reporter=rep)
    assert rep.warnings == [], f"false missing report for a row just written: {rep.warnings}"
    d = EnclaveManifest.load(m_path).downloaded[0]
    # POSIX separators regardless of host OS (BACKLOG T-F; this pair is what
    # the Windows CI job pins): the manifest crosses machines, and
    # `str(WindowsPath(...))` records `sub\downloads\acme\...`, whose `.name`
    # on a Linux reader is the WHOLE string — so both the stat and
    # `enclave_package` would rebuild a dir that cannot exist. Vacuous on a
    # POSIX runner, load-bearing on Windows, where dropping `.as_posix()`
    # from the writer reddens both lines.
    assert "\\" not in d.local_path, d.local_path
    assert d.local_path == (
        Path("sub") / "downloads" / d.repo / Path(d.local_path).name
    ).as_posix(), d.local_path
    # What the row now guarantees is its LAST segment: both readers rebuild
    # <enclave>/downloads/<repo>/<version folder> from it. The prefix is a
    # record of where this pull wrote, and nothing reads it.
    assert (
        Path("sub") / "downloads" / d.repo / Path(d.local_path).name
    ).exists(), d.local_path


def test_missing_report_and_package_agree_after_a_reclone(tmp_path):
    """A re-clone at a new path, with the old clone still on disk.

    Rows written by the old clone carry ITS absolute local_path — every pull
    run with an absolute `--manifest` writes one, and real manifests are full
    of them. The stat followed that path into the old clone, found the dir,
    and reported NOTHING missing; `enclave package`, which has always rebuilt
    the dir under the enclave it was handed, then died on "downloaded[] entry
    references missing dir". That pair IS the wedge this branch exists to
    close: "nothing to pull", then a hard failure on the very next command.
    One formula (`_row_download_dir`) now answers both questions, so the
    report and the packager cannot disagree about a row.

    Mutation: stat `manifest_path.parent / d.local_path` in
    missing_downloads again -> the missing list comes back empty while
    package still raises on the same manifest.
    """
    version_folder = "aaaaaaa-2026-01-01"
    (tmp_path / "old" / "downloads" / "acme" / version_folder).mkdir(parents=True)
    new = tmp_path / "new"
    new.mkdir()
    m_path = new / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", downloaded=[
        DownloadedItem(repo="acme", output="out", contract_pin="pin1",
                       artifact_pin="a" * 32, fetch_strategy="dvc-import",
                       downloaded_at=datetime.now(),
                       local_path=str(tmp_path / "old" / "downloads" / "acme"
                                      / version_folder)),
    ]).save(m_path)

    assert [d.output for d in missing_downloads(manifest_path=m_path)] == ["out"]
    with pytest.raises(InvalidTransferManifest):
        enclave_package(manifest_path=m_path, output_dir=new / "transfers")

    # The converse half of the same agreement: bytes that DID come across with
    # the clone are found by both, however the row spells its prefix.
    landed = new / "downloads" / "acme" / version_folder / "out"  # the row's output, inside its version folder
    landed.mkdir(parents=True)
    (landed / "data.csv").write_text("a,b\n1,2\n")
    assert missing_downloads(manifest_path=m_path) == []
    archive, _skipped = enclave_package(
        manifest_path=m_path, output_dir=new / "transfers"
    )
    assert archive.exists()


def test_missing_report_honours_a_downloads_root_override(tmp_path):
    """The stat must look where THIS pull wrote.

    `enclave_pull` takes a `downloads_root` override and now hands it to the
    report, because the report locates rows the way the pull placed them. Left
    to the default, a pull into a non-default root warned that every row it
    had written seconds earlier was missing — the same class of false report
    the relative-manifest case produced.

    Mutation: drop `downloads_root=downloads_root` from enclave_pull's
    missing_downloads call -> the fresh row is reported missing.
    """
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="acme", registry_entry="e", pin="1", source_path="out"),
    ]).save(m_path)
    rep = _WarnRecorder()
    def factory(url, pin):
        raise AssertionError("source_path is set; factory must not be called")
    enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path,
                 downloads_root=tmp_path / "elsewhere",
                 producer_view_factory=factory, reporter=rep)
    assert rep.warnings == [], f"false missing report under an override: {rep.warnings}"


def test_plain_pull_prunes_superseded_pin_rows_like_force(tmp_path):
    """`enclave bump` + a PLAIN pull used to leave the pre-bump row in
    downloaded[], so `enclave package` selected both it and the new row,
    keyed them apart by artifact_pin, and shipped the old AND the new bytes
    out of the enclave — while the same manifest pulled with `--force`
    shipped only the new. Both paths now ship only the approved pin.

    Mutation: gate the post-loop prune on `force` again -> the pin1old row
    survives a plain pull.
    """
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="acme", registry_entry="e", pin="pin2new", source_path="out"),
    ], downloaded=[
        DownloadedItem(repo="acme", output="out", contract_pin="pin1old",
                       artifact_pin="p", fetch_strategy="dvc-import",
                       downloaded_at=datetime.now(),
                       local_path=str(tmp_path / "downloads" / "acme" / "aaaaaaa-2026-01-01")),
    ]).save(m_path)
    def factory(url, pin):
        raise AssertionError("source_path is set; factory must not be called")
    enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path,
                 producer_view_factory=factory)
    rows = [(d.output, d.contract_pin) for d in EnclaveManifest.load(m_path).downloaded]
    assert rows == [("out", "pin2new")], f"superseded row survived a plain pull: {rows}"


def test_plain_pull_prunes_superseded_rows_with_nothing_to_fetch(tmp_path):
    """The manifests that actually carry a superseded row TODAY carry a
    current row beside it — a bump, then a pull that fetched the new pin
    without pruning the old one. Such a repo fast-skips end to end, so a
    prune living inside the fetch loop never ran on the plain path and those
    manifests kept both rows forever (and `package` kept shipping the old
    bytes), while `--force`, which never fast-skips, cleaned them. The prune
    sits after the loop, which is reached only when every in-scope
    subscription succeeded or skipped.

    Mutation: move the prune back inside the `for` body -> the pin1old row
    survives, with dvc.calls still [].
    """
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="acme", registry_entry="e", pin="pin2new", source_path="out"),
    ], downloaded=[
        DownloadedItem(repo="acme", output="out", contract_pin="pin1old",
                       artifact_pin="p", fetch_strategy="dvc-import",
                       downloaded_at=datetime.now(),
                       local_path="downloads/acme/aaaaaaa-2026-01-01"),
        DownloadedItem(repo="acme", output="out", contract_pin="pin2new",
                       artifact_pin="q", fetch_strategy="dvc-import",
                       downloaded_at=datetime.now(),
                       local_path="downloads/acme/bbbbbbb-2026-02-02"),
    ]).save(m_path)
    dvc = _FakeDvcOps()
    def factory(url, pin):
        raise AssertionError("nothing needs fetching; the producer must not be resolved")
    enclave_pull(_Client(), dvc, manifest_path=m_path, producer_view_factory=factory)
    assert dvc.calls == []  # the fast-skip still skips; only the row goes
    rows = [(d.output, d.contract_pin) for d in EnclaveManifest.load(m_path).downloaded]
    assert rows == [("out", "pin2new")], f"superseded row survived a skip-only pull: {rows}"


@pytest.mark.parametrize("pin", ["--config=evil.cfg", "--no-exec", "-h", ""])
def test_a_source_path_rows_pin_dvc_would_read_as_a_flag_never_reaches_dvc(tmp_path, monkeypatch, pin):
    """A row with `source_path` skips the producer seam, so its pin, as the
    manifest holds it, reaches `dvc import --rev`. That takes an optional
    value, so a pin starting with `-` was read as a flag of dvc's own, at
    producer HEAD, and recorded as the row's pin; an empty one imported HEAD.
    Mutation: drop the check in `SubprocessDvcOps.import_` -> dvc import runs, red."""
    from types import SimpleNamespace

    from mintd import _dvc_ops
    from mintd._config import Timeouts
    from mintd.enclave import EnclavePullError

    ran = []
    monkeypatch.setattr(_dvc_ops, "run_streaming", lambda argv, **_: ran.append(argv) or SimpleNamespace(
        returncode=0, stdout_lines=[], stderr_lines=[]))
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="repo-b", registry_entry="e", pin=pin, source_path="out"),
    ]).save(m_path)

    with pytest.raises(EnclavePullError) as raised:
        enclave_pull(_Client(), _dvc_ops.SubprocessDvcOps(timeouts=Timeouts()), manifest_path=m_path)

    assert isinstance(raised.value.cause, _dvc_ops.DvcImportRevRefused)
    assert raised.value.hint == ("set the pin for this row: mintd enclave add repo-b --pin=<commit>\n"
                                 "or edit approved_products[].pin in the manifest")
    assert [argv for argv in ran if "import" in argv] == []


def test_a_row_whose_clone_failed_on_this_computer_says_what_to_fix_not_retry(tmp_path, monkeypatch):
    """dvc's clone for a row ran out of disk. The row's hint was a bare
    "retry", which fails the same way: it is the clone failure's own (the
    folder, and TMPDIR). Mutation: drop `DvcImportCloneFailedHere` from
    `EnclavePullError`'s hint branch -> "retry: ...", red."""
    from types import SimpleNamespace

    from mintd import _dvc_ops
    from mintd._config import Timeouts
    from mintd.enclave import EnclavePullError
    from tests._harness.failed_here import DVC_DISK_FULL, dvc_clone_failed

    line = dvc_clone_failed("https://github.com/example-lab/repo-b", DVC_DISK_FULL)
    monkeypatch.setattr(_dvc_ops, "run_streaming", lambda argv, **_: SimpleNamespace(  # `dvc init` passes
        returncode=int("import" in argv), stdout_lines=[], stderr_lines=[line] if "import" in argv else []))
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="repo-b", registry_entry="e", pin="a" * 40, source_path="out"),
    ]).save(m_path)

    with pytest.raises(EnclavePullError) as raised:
        enclave_pull(_Client(), _dvc_ops.SubprocessDvcOps(timeouts=Timeouts()), manifest_path=m_path)

    assert isinstance(raised.value.cause, _dvc_ops.DvcImportCloneFailedHere)
    assert raised.value.hint == "the disk holding /tmp is full\nfree space there, or set TMPDIR to a folder on a disk with room"


def _real_enclave(local_producer, real_dvc, tmp_path, monkeypatch, outs):
    """An enclave subscribed to each of `outs` of a producer they're published
    by, through real dvc: (its manifest, a catalog client, dvc)."""
    from types import SimpleNamespace

    from mintd._config import Timeouts
    from mintd._dvc_ops import SubprocessDvcOps
    from tests._harness.git import _git

    for key, value in real_dvc.env.items():  # the dvc that mintd spawns reads no real config
        monkeypatch.setenv(key, value)
    pin = local_producer.publish(outs)
    enclave = tmp_path / "enclave"
    enclave.mkdir()
    _git(["init", "-b", "main", str(enclave)])
    m_path = enclave / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="acme", registry_entry="e", pin=pin, source_path=p) for p in outs
    ]).save(m_path)

    class Catalog:
        def fetch(self, name):
            return SimpleNamespace(repo_url=local_producer.url)

    return m_path, Catalog(), SubprocessDvcOps(timeouts=Timeouts())


class _SecondImportFails:
    """Real dvc, but the run's second import fails, as a dropped network would."""

    def __init__(self, real):
        self.real, self.imports = real, 0

    def init(self, *, cwd=None):
        self.real.init(cwd=cwd)

    def import_(self, **kwargs):
        self.imports += 1
        if self.imports == 2:
            raise DvcPullError("network down")
        return self.real.import_(**kwargs)


_SAME = {"data/o1": {"t.csv": b"same\n"}, "data/o2": {"t.csv": b"same\n"}}


@pytest.mark.parametrize("fails", [True, False], ids=["fails", "lands"])
def test_force_pull_of_outputs_with_the_same_bytes_keeps_every_old_copy_until_it_lands(
    fails, local_producer, real_dvc, tmp_path, monkeypatch
):
    """Two outputs with the same bytes share one version folder, named by their
    md5 and the day. A --force pull that re-lands the first and then fails on
    the second keeps the second's old copy, which its row still names, and a
    file put in the folder by hand. One that lands every output leaves the
    folder holding only what a row names, as clearing it up front did. Real
    dvc: `_FakeDvcOps` gives every import one md5, so one folder, while real
    dvc puts outputs whose bytes differ in folders of their own.

    Mutations: clear the whole folder under --force again -> `fails` red; skip
    the clean-up after a pull that lands -> `lands` red; clean up after a
    failure too -> `fails` red.
    """
    from mintd.enclave import EnclavePullError

    m_path, catalog, dvc = _real_enclave(local_producer, real_dvc, tmp_path, monkeypatch, _SAME)
    day = date(2026, 5, 20)
    enclave_pull(catalog, dvc, manifest_path=m_path, today=day)
    folders = {Path(d.local_path).name for d in EnclaveManifest.load(m_path).downloaded}
    assert len(folders) == 1, folders  # one folder for both, or this test proves nothing
    folder = m_path.parent / "downloads" / "acme" / folders.pop()
    (folder / "by-hand.txt").write_text("notes\n")

    if fails:
        with pytest.raises(EnclavePullError, match="network down"):
            enclave_pull(catalog, _SecondImportFails(dvc), manifest_path=m_path, today=day, force=True)
    else:
        enclave_pull(catalog, dvc, manifest_path=m_path, today=day, force=True)

    assert sorted(p.name for p in folder.iterdir()) == (["by-hand.txt", "o1", "o2"] if fails else ["o1", "o2"])
    for name in ("o1", "o2"):
        assert (folder / name / "t.csv").read_bytes() == b"same\n", f"{name}'s copy is gone"
    rows = EnclaveManifest.load(m_path).downloaded
    assert sorted((d.output, Path(d.local_path).name) for d in rows) == [("data/o1", folder.name), ("data/o2", folder.name)]


def test_force_pull_after_a_bump_leaves_no_old_copy_for_package_to_ship(
    local_producer, real_dvc, tmp_path, monkeypatch
):
    """o1 and o2 have the same bytes at the first pin, so one version folder;
    o2 changes at the second. After the bump, a --force pull lands o1 in that
    folder and o2 in a new one, and o2's old copy leaves the first folder: no
    row names it, and package would ship it beside the new one.

    Mutation: skip the clean-up after a pull that lands -> red.
    """
    import tarfile

    m_path, catalog, dvc = _real_enclave(local_producer, real_dvc, tmp_path, monkeypatch, _SAME)
    day = date(2026, 5, 20)
    enclave_pull(catalog, dvc, manifest_path=m_path, today=day)
    pin2 = local_producer.publish({"data/o2": {"t.csv": b"changed\n"}}, message="o2 changes")
    EnclaveManifest.load(m_path).apply_pin_bump(repo="acme", new_pin=pin2).save(m_path)

    enclave_pull(catalog, dvc, manifest_path=m_path, today=day, force=True)

    rows = {d.output: Path(d.local_path).name for d in EnclaveManifest.load(m_path).downloaded}
    assert rows["data/o1"] != rows["data/o2"]
    want = {f"{rows['data/o1']}/o1/t.csv": b"same\n", f"{rows['data/o2']}/o2/t.csv": b"changed\n"}
    downloads = m_path.parent / "downloads" / "acme"
    assert {p.relative_to(downloads).as_posix(): p.read_bytes() for p in downloads.rglob("*") if p.is_file()} == want
    archive, _ = enclave_package(manifest_path=m_path, output_dir=tmp_path / "out", today=day)
    with tarfile.open(archive) as tar:
        shipped = {n.removeprefix("./") for n in tar.getnames() if n.endswith("t.csv")}
    assert shipped == {f"acme/{k}" for k in want}


def test_force_pull_cleans_only_the_folders_it_wrote(local_producer, real_dvc, tmp_path, monkeypatch):
    """An earlier day's folder of the same repo, and another repo's folder,
    each hold a file no row of a later pull names. A --force pull of one repo
    that lands every output leaves both as they were: it cleans only the
    folders it wrote.

    Mutations: clean every folder of the repo, or every folder under
    downloads/ -> red.
    """
    m_path, catalog, dvc = _real_enclave(local_producer, real_dvc, tmp_path, monkeypatch, {"data/o1": {"t.csv": b"one\n"}})
    manifest = EnclaveManifest.load(m_path)
    pin = manifest.approved_products[0].pin
    manifest.model_copy(update={"approved_products": [
        *manifest.approved_products,
        ApprovedProduct(repo="other", registry_entry="e", pin=pin, source_path="data/o1"),
    ]}).save(m_path)
    downloads = m_path.parent / "downloads"
    enclave_pull(catalog, dvc, manifest_path=m_path, today=date(2026, 5, 19))
    left_alone = [next((downloads / repo).glob("*-2026-05-19")) for repo in ("acme", "other")]
    for folder in left_alone:
        (folder / "by-hand.txt").write_text("notes\n")

    def files(folder):
        return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}

    before = {folder: files(folder) for folder in left_alone}
    assert all("o1/t.csv" in got and "by-hand.txt" in got for got in before.values()), before

    enclave_pull(catalog, dvc, manifest_path=m_path, today=date(2026, 5, 20), force=True, repo="acme")

    assert {folder: files(folder) for folder in left_alone} == before
    landed = next((downloads / "acme").glob("*-2026-05-20"))
    assert files(landed) == {"o1/t.csv": b"one\n"}


@pytest.mark.parametrize("row_form, disk_form", [("NFC", "NFD"), ("NFD", "NFC")], ids=["row-nfc-disk-nfd", "row-nfd-disk-nfc"])
def test_force_pull_keeps_a_copy_the_disk_lists_in_another_unicode_form(
    row_form, disk_form, local_producer, real_dvc, tmp_path, monkeypatch
):
    """`café` has two spellings: é as one character (NFC), or e followed by a
    combining accent (NFD). The row may name the output in either, as the
    producer committed it, and the disk may list the folder in the other: the
    same name to anyone reading it. The clean-up after a --force pull that
    lands keeps the copy. The folder is renamed to `disk_form` just before the
    clean-up runs. dvc runs in UTF-8 mode: on Windows its logger can't encode
    the combining accent through a pipe, and this test is about the clean-up.

    Mutations: compare names exactly -> both red; leave the row's name
    unnormalised -> `row-nfd-disk-nfc` red; leave the disk's -> `row-nfc-disk-nfd` red.
    """
    import unicodedata

    import mintd.enclave as enclave

    monkeypatch.setenv("PYTHONUTF8", "1")  # dvc_env passes it to the dvc that mintd spawns
    row_name, disk_name = unicodedata.normalize(row_form, "café"), unicodedata.normalize(disk_form, "café")
    assert row_name != disk_name  # two spellings, or this test proves nothing
    m_path, catalog, dvc = _real_enclave(local_producer, real_dvc, tmp_path, monkeypatch, {f"data/{row_name}": {"t.csv": b"x\n"}})
    clean_up, renamed = enclave._keep_only_what_rows_name, []

    def listed_in_disk_form(downloads_root, folders, rows):
        (folder,) = folders
        (folder / row_name).rename(folder / disk_name)
        assert [Path(d.output).name for d in rows] == [row_name]  # the row really is in `row_form`
        assert [p.name for p in folder.iterdir()] == [disk_name]  # the disk really lists `disk_form`
        renamed.append(folder)
        clean_up(downloads_root, folders, rows)

    monkeypatch.setattr(enclave, "_keep_only_what_rows_name", listed_in_disk_form)
    enclave_pull(catalog, dvc, manifest_path=m_path, today=date(2026, 5, 20), force=True)

    (folder,) = renamed
    assert [p.name for p in folder.iterdir()] == [disk_name]
    assert (folder / disk_name / "t.csv").read_bytes() == b"x\n"


def test_plain_pull_leaves_what_no_row_names_in_the_folder_it_writes(tmp_path):
    """A plain pull lands `out` in a version folder that already holds a file
    put there by hand, and leaves that file: only --force cleans.

    Mutation: run the clean-up after a plain pull too -> red.
    """
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1", source_path="out"),
    ]).save(m_path)
    folder = tmp_path / "downloads" / "a" / f"{'f' * 7}-2026-05-20"
    folder.mkdir(parents=True)
    (folder / "by-hand.txt").write_text("notes\n")

    _, written = enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path, today=date(2026, 5, 20))

    assert [Path(d.local_path).name for d in written] == [folder.name]  # it wrote this folder
    assert sorted(p.name for p in folder.iterdir()) == ["by-hand.txt", "out"]


class _Killed(BaseException):
    """Stands in for a kill. enclave_pull's `except BaseException` saves
    downloaded[] and re-raises; a kill saves nothing, but the manifest on disk
    ends the same: a row is replaced only after its output moves in."""


_DAY = date(2026, 5, 20)


def _files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()} if root.exists() else {}


def _product_files(archive: Path) -> set[str]:
    import tarfile

    with tarfile.open(archive) as tar:
        names = {m.name.removeprefix("./") for m in tar.getmembers() if m.isfile()}
    return {n for n in names if "/" in n}  # what sits in the product folders, not the archive's own files


def _shipped(m_path: Path, tmp_path: Path) -> set[str]:
    archive, _ = enclave_package(manifest_path=m_path, output_dir=tmp_path / "out", today=_DAY)
    return _product_files(archive)


def _aside(folder: Path, name: str) -> Path:
    """Where pull keeps an output's old copy while the new one moves in."""
    return folder.parent / f"_replaced-{folder.name}-{name}"


def _killed_force_pull(when: str, local_producer, real_dvc, tmp_path, monkeypatch, outs=("o1",)):
    """A plain pull of each `data/<out>`, all with the same bytes, then a
    --force pull the same day, so into the same version folder, killed just
    `before` or just `after` the first new copy moves in: (manifest, catalog,
    dvc, the version folder)."""
    import shutil

    m_path, catalog, dvc = _real_enclave(
        local_producer, real_dvc, tmp_path, monkeypatch, {f"data/{o}": {"t.csv": b"one\n"} for o in outs}
    )
    enclave_pull(catalog, dvc, manifest_path=m_path, today=_DAY)
    (name,) = {Path(d.local_path).name for d in EnclaveManifest.load(m_path).downloaded}  # one folder: same bytes
    folder = m_path.parent / "downloads" / "acme" / name
    assert _files(folder) == {f"{o}/t.csv": b"one\n" for o in outs}
    real_move = shutil.move

    def killed(src, dst):
        if when == "after":
            real_move(src, dst)
        raise _Killed()

    monkeypatch.setattr(shutil, "move", killed)
    with pytest.raises(_Killed):
        enclave_pull(catalog, dvc, manifest_path=m_path, today=_DAY, force=True)
    monkeypatch.setattr(shutil, "move", real_move)
    return m_path, catalog, dvc, folder


def test_a_force_pull_killed_before_the_new_copy_moves_in_keeps_the_old_one_aside_and_says_so(
    local_producer, real_dvc, tmp_path, monkeypatch
):
    """The old copy leaves the version folder, kept aside beside it, and the
    new one is still in `_staging`, when the kill comes. The next
    pull names the output missing, and package refuses rather than ship the
    folder without it. A plain pull's warning names the output's own path and
    where its old copy waits. Red on main, which removed the old copy first:
    the folder was left empty, nothing said so, and package shipped it.

    Mutations: main's clear-then-move -> red; missing_downloads or package
    checking only the version folder -> red; the warning naming the version
    folder, or not the copy aside -> red; package saying "missing dir" -> red;
    the closing line leaving out a pull that didn't finish -> red.
    """
    from mintd.enclave import InvalidTransferManifest
    from tests._fakes.reporter import RecordingReporter

    m_path, catalog, dvc, folder = _killed_force_pull("before", local_producer, real_dvc, tmp_path, monkeypatch)
    rep = RecordingReporter()

    enclave_pull(catalog, dvc, manifest_path=m_path, today=_DAY, reporter=rep)

    assert _files(folder) == {}
    assert _files(_aside(folder, "o1")) == {"t.csv": b"one\n"}
    assert [d.output for d in missing_downloads(manifest_path=m_path)] == ["data/o1"]
    (said,) = [msg for _, msg in rep.events_of("warn") if "data/o1" in msg]
    assert f"({folder / 'o1'})" in said and str(_aside(folder, "o1")) in said, said  # native paths, as on Windows
    (closing,) = [msg for _, msg in rep.events_of("warn") if "missing on disk —" in msg]
    assert "a pull that didn't finish" in closing, closing
    with pytest.raises(InvalidTransferManifest, match="missing output: .*o1"):
        _shipped(m_path, tmp_path)


def test_a_force_pull_killed_after_the_new_copy_moves_in_leaves_it_in_place(
    local_producer, real_dvc, tmp_path, monkeypatch
):
    """The new copy is in, and the old one still aside, when the kill comes:
    nothing is missing, and package ships the output and nothing else; never
    the copy aside.

    Mutation: keep the copy aside inside the version folder -> red.
    """
    m_path, _, _, folder = _killed_force_pull("after", local_producer, real_dvc, tmp_path, monkeypatch)

    assert _files(folder) == {"o1/t.csv": b"one\n"}
    assert missing_downloads(manifest_path=m_path) == []
    assert _shipped(m_path, tmp_path) == {f"acme/{folder.name}/o1/t.csv"}


def test_a_folder_two_outputs_share_is_not_packaged_while_one_of_them_is_missing(
    local_producer, real_dvc, tmp_path, monkeypatch
):
    """Two outputs with the same bytes share one version folder. A --force
    pull killed before the first one's new copy moves in leaves the folder
    holding only the second: the first is named missing, and package refuses
    rather than ship the folder without it.

    Mutation: package checks only the one row per folder it copies (the last
    row with those bytes, whose output is there) -> red.
    """
    from mintd.enclave import InvalidTransferManifest

    m_path, _, _, folder = _killed_force_pull("before", local_producer, real_dvc, tmp_path, monkeypatch, outs=("o1", "o2"))

    assert _files(folder) == {"o2/t.csv": b"one\n"}
    assert [d.output for d in missing_downloads(manifest_path=m_path)] == ["data/o1"]
    with pytest.raises(InvalidTransferManifest, match="o1"):
        _shipped(m_path, tmp_path)


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_force_pull_after_a_kill_removes_the_copy_aside_only_once_the_new_one_is_in(
    when, local_producer, real_dvc, tmp_path, monkeypatch
):
    """A copy left aside by a kill `before` or `after` the move-in, then a
    --force pull that succeeds. Each copy aside is removed only while the
    output's own folder holds a copy, and the pull ends with the output in
    place and nothing aside, not even an empty folder.

    Mutations: remove a copy aside before checking the output's folder ->
    `before` red; leave a stale copy aside in place -> `after` red (the old
    copy can't go aside onto it); never remove the copy aside -> both red;
    keep the copy aside in a folder of its own, left empty -> both red.
    """
    import mintd.enclave as enclave

    m_path, catalog, dvc, folder = _killed_force_pull(when, local_producer, real_dvc, tmp_path, monkeypatch)
    aside = {k: v for k, v in _files(folder.parent).items() if k.split("/")[0] not in (folder.name, "_staging")}
    assert list(aside.values()) == [b"one\n"], aside  # a copy aside, from the kill, wherever pull keeps it
    removals = []
    real_remove = enclave._remove_payload

    def watched(path):
        if path.exists():
            removals.append((path.name, (folder / "o1").exists()))
        real_remove(path)

    monkeypatch.setattr(enclave, "_remove_payload", watched)

    enclave_pull(catalog, dvc, manifest_path=m_path, today=_DAY, force=True)

    assert removals and all(in_place for _, in_place in removals), removals
    assert _files(folder) == {"o1/t.csv": b"one\n"}
    assert sorted(p.name for p in folder.parent.iterdir()) == [folder.name]  # nothing aside, no empty folder
    assert missing_downloads(manifest_path=m_path) == []
    assert _shipped(m_path, tmp_path) == {f"acme/{folder.name}/o1/t.csv"}


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_force_pull_on_a_later_day_removes_a_copy_a_kill_left_aside(
    when, local_producer, real_dvc, tmp_path, monkeypatch
):
    """A copy left aside by a kill `before` or `after` the move-in, then a
    --force pull the next day, which lands in a new version folder and so
    never meets the old copy's name. Once every output is in, the copy aside
    goes too: no second copy of the product is left beside the version
    folders.

    Mutation: remove a copy aside only at its own output's move-in -> both red.
    """
    m_path, catalog, dvc, folder = _killed_force_pull(when, local_producer, real_dvc, tmp_path, monkeypatch)
    assert _files(_aside(folder, "o1")) == {"t.csv": b"one\n"}

    enclave_pull(catalog, dvc, manifest_path=m_path, today=date(2026, 5, 21), force=True)

    assert [p.name for p in folder.parent.iterdir() if p.name.startswith("_replaced-")] == []
    assert missing_downloads(manifest_path=m_path) == []


def test_outputs_whose_names_differ_only_in_case_are_not_missing(local_producer, real_dvc, tmp_path, monkeypatch):
    """`data/a/Out` and `data/b/out`, with the same bytes, share one version
    folder. On a disk that ignores case (macOS, Windows) they land under one
    name, which holds the bytes of both: neither is missing, and package
    ships the folder, as main did. Linux keeps the two apart.

    Mutation: look for an output only among the names its folder lists ->
    red on macOS and Windows.
    """
    outs = {"data/a/Out": {"t.csv": b"x\n"}, "data/b/out": {"t.csv": b"x\n"}}
    m_path, catalog, dvc = _real_enclave(local_producer, real_dvc, tmp_path, monkeypatch, outs)
    enclave_pull(catalog, dvc, manifest_path=m_path, today=_DAY)
    (name,) = {Path(d.local_path).name for d in EnclaveManifest.load(m_path).downloaded}

    assert missing_downloads(manifest_path=m_path) == []
    assert {n.lower() for n in _shipped(m_path, tmp_path)} == {f"acme/{name}/out/t.csv"}


@pytest.mark.parametrize("left", ["nothing", "a broken link"])
def test_an_output_removed_by_hand_from_its_version_folder_is_named_missing_and_force_puts_it_back(
    left, local_producer, real_dvc, tmp_path, monkeypatch
):
    """The version folder is still there, the output's own folder isn't, and
    in its place is `left`: the missing report names the output, and package
    refuses. The `--force` pull the warning points to puts the output back
    and leaves nothing aside. Red on main, which looked at the version folder
    only; a broken link also made that `--force` fail on main.

    Mutations: missing_downloads or package checking only the version folder
    -> `nothing` red; a name in the folder counting without what it points
    at -> `a broken link` red; a broken link not moved aside -> `a broken
    link` red (FileExistsError).
    """
    import shutil

    from mintd.enclave import InvalidTransferManifest

    m_path, catalog, dvc = _real_enclave(local_producer, real_dvc, tmp_path, monkeypatch, {"data/o1": {"t.csv": b"one\n"}})
    enclave_pull(catalog, dvc, manifest_path=m_path, today=_DAY)
    (row,) = EnclaveManifest.load(m_path).downloaded
    folder = m_path.parent / "downloads" / "acme" / Path(row.local_path).name
    shutil.rmtree(folder / "o1")
    if left == "a broken link":
        (folder / "o1").symlink_to(folder / "gone", target_is_directory=True)

    assert folder.is_dir()
    assert [d.output for d in missing_downloads(manifest_path=m_path)] == ["data/o1"]
    with pytest.raises(InvalidTransferManifest, match="o1"):
        _shipped(m_path, tmp_path)

    enclave_pull(catalog, dvc, manifest_path=m_path, today=_DAY, force=True)

    assert _files(folder) == {"o1/t.csv": b"one\n"}
    assert sorted(p.name for p in folder.parent.iterdir()) == [folder.name]  # nothing aside
    assert missing_downloads(manifest_path=m_path) == []


@pytest.mark.parametrize("row_form, disk_form", [("NFC", "NFD"), ("NFD", "NFC")], ids=["row-nfc-disk-nfd", "row-nfd-disk-nfc"])
def test_an_output_the_disk_lists_in_another_unicode_form_is_not_missing(
    row_form, disk_form, local_producer, real_dvc, tmp_path, monkeypatch
):
    """`café` with é as one character (NFC), or as e plus a combining accent
    (NFD): the row names the output in one, and the disk lists its folder in
    the other, as after a copy from a disk that stores names decomposed. The
    output is there: nothing is missing, and package ships it. Red where the
    disk keeps the two spellings apart (Linux, Windows), when each output's
    own folder is looked up by its exact name; macOS treats them as one name.
    dvc runs in UTF-8 mode: on Windows its logger can't encode the combining
    accent through a pipe.

    Mutation: compare the folder's names with the row's exactly -> both red,
    on every OS.
    """
    import unicodedata

    monkeypatch.setenv("PYTHONUTF8", "1")  # dvc_env passes it to the dvc that mintd spawns
    row_name, disk_name = unicodedata.normalize(row_form, "café"), unicodedata.normalize(disk_form, "café")
    m_path, catalog, dvc = _real_enclave(local_producer, real_dvc, tmp_path, monkeypatch, {f"data/{row_name}": {"t.csv": b"x\n"}})
    enclave_pull(catalog, dvc, manifest_path=m_path, today=_DAY)
    (row,) = EnclaveManifest.load(m_path).downloaded
    folder = m_path.parent / "downloads" / "acme" / Path(row.local_path).name
    (folder / row_name).rename(folder / disk_name)
    assert Path(row.output).name == row_name  # the row really is in `row_form`
    assert [p.name for p in folder.iterdir()] == [disk_name]  # the disk really lists `disk_form`

    assert missing_downloads(manifest_path=m_path) == []
    shipped = _shipped(m_path, tmp_path)
    assert {unicodedata.normalize("NFC", n) for n in shipped} == {f"acme/{folder.name}/{unicodedata.normalize('NFC', 'café')}/t.csv"}


def test_package_leaves_out_the_removed_one_of_two_outputs_that_share_a_folder(
    local_producer, real_dvc, tmp_path, monkeypatch
):
    """o1 and o2 have the same bytes, so pull lands both in one version folder.
    `mintd enclave remove --source-path data/o2` drops o2's row and leaves its
    copy there, beside a file put there by hand. `mintd enclave package` ships
    o1 alone, and deletes nothing.

    Mutation: copy the version folder whole -> red.
    """
    from mintd import cli

    m_path, catalog, dvc = _real_enclave(local_producer, real_dvc, tmp_path, monkeypatch, _SAME)
    enclave_pull(catalog, dvc, manifest_path=m_path, today=_DAY)
    folders = {Path(d.local_path).name for d in EnclaveManifest.load(m_path).downloaded}
    assert len(folders) == 1, folders  # one folder for both, or this test proves nothing
    folder = m_path.parent / "downloads" / "acme" / folders.pop()
    (folder / "by-hand.txt").write_text("notes\n")
    config_dir = tmp_path / "config"  # remove reads no catalog entry, but needs a registry named
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(f"registry_url: {local_producer.url}\ncache_dir: {tmp_path / 'cache'}\n")
    monkeypatch.setenv("MINTD_CONFIG_DIR", str(config_dir))
    monkeypatch.chdir(m_path.parent)

    assert cli.main(["enclave", "remove", "acme", "--source-path", "data/o2"]) == 0
    assert cli.main(["enclave", "package"]) == 0

    (archive,) = (m_path.parent / "transfers").iterdir()
    assert _product_files(archive) == {f"acme/{folder.name}/o1/t.csv"}
    assert sorted(p.name for p in folder.iterdir()) == ["by-hand.txt", "o1", "o2"]


def test_package_leaves_out_the_old_copy_of_an_output_a_bump_changed(local_producer, real_dvc, tmp_path, monkeypatch):
    """o1 and o2 have the same bytes at the first pin, so one version folder;
    o2 changes at the second. After the bump, a plain pull the same day lands o1
    in that folder again and o2 in a new one, and drops the rows at the old pin.
    o2's old copy is still in the first folder, and package leaves it there: the
    new copy alone crosses.

    Mutation: copy the version folder whole -> red.
    """
    m_path, catalog, dvc = _real_enclave(local_producer, real_dvc, tmp_path, monkeypatch, _SAME)
    enclave_pull(catalog, dvc, manifest_path=m_path, today=_DAY)
    pin2 = local_producer.publish({"data/o2": {"t.csv": b"changed\n"}}, message="o2 changes")
    EnclaveManifest.load(m_path).apply_pin_bump(repo="acme", new_pin=pin2).save(m_path)

    enclave_pull(catalog, dvc, manifest_path=m_path, today=_DAY)

    rows = {d.output: Path(d.local_path).name for d in EnclaveManifest.load(m_path).downloaded}
    downloads = m_path.parent / "downloads" / "acme"
    assert _files(downloads / rows["data/o1"]) == {"o1/t.csv": b"same\n", "o2/t.csv": b"same\n"}  # the old copy is there
    assert _shipped(m_path, tmp_path) == {f"acme/{rows['data/o1']}/o1/t.csv", f"acme/{rows['data/o2']}/o2/t.csv"}


def _cli_enclave(producers, real_dvc, tmp_path, monkeypatch, registry) -> Path:
    """An empty enclave, now the cwd, whose `mintd enclave ...` runs real dvc and
    finds each of `producers`, by its name here, in a real registry."""
    from tests._harness.git import _git

    for key, value in real_dvc.env.items():  # the dvc that mintd spawns reads no real config
        monkeypatch.setenv(key, value)
    for name, producer in producers.items():
        meta = producer.metadata()
        meta["project"]["name"], meta["repository"]["github_url"] = name, producer.url
        producer._write_metadata(meta)
        producer._commit_and_push("its own name and URL")
        producer.register_in(registry, tmp_path / "registry-work")
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(f"registry_url: {registry}\ncache_dir: {tmp_path / 'cache'}\n")
    monkeypatch.setenv("MINTD_CONFIG_DIR", str(config_dir))
    enclave = tmp_path / "enclave"
    enclave.mkdir()
    _git(["init", "-b", "main", str(enclave)])
    monkeypatch.chdir(enclave)
    return enclave


def _publish_undeliverable(producer, files) -> str:
    """Publish `data/final` with no S3 version ID in its pointer, on a remote that
    needs one: `dvc import` of it exits 0 and lands no file. The commit."""
    from tests.test_pre_units_journey import _set_version_aware

    producer.publish({"data/final": files}, message="no version IDs")
    return _set_version_aware(producer, True)


def test_pull_refuses_a_folder_its_producer_cannot_deliver_and_takes_one_that_is_empty(
    local_producer, real_dvc, tmp_path, monkeypatch, remote_registry_empty, capsys
):
    """acme's pointer at the pin has no S3 version ID, so `dvc import` exits 0 and
    lands an empty folder. `mintd enclave pull` exits 1, in the words of `mintd
    data import`, and leaves no row and no folder. It used to print a tick and
    record the empty folder. The hint's two commands then pull what acme
    publishes next: here a folder that really is empty, which is no error.

    Mutations: drop the check -> red; refuse any empty folder, without asking
    what the pin can deliver -> red; leave `_staging`, or acme's empty folder,
    in downloads/ -> red; data import's own "re-run this import" -> red.
    """
    from mintd import cli

    enclave = _cli_enclave({"acme": local_producer}, real_dvc, tmp_path, monkeypatch, remote_registry_empty)
    pin = _publish_undeliverable(local_producer, {"t.csv": b"one\n"})
    assert cli.main(["enclave", "add", "acme"]) == 0
    capsys.readouterr()

    assert cli.main(["enclave", "pull"]) == 1

    said = capsys.readouterr()
    assert "✓" not in said.out + said.err
    assert (f"error: 'data/final/' of 'acme' @ {pin[:7]} cannot be delivered by 'mintd import': "
            "0/1 files carry an S3 version ID") in said.err
    assert "then 'mintd enclave bump acme --force' and 'mintd enclave pull acme'" in said.err
    assert EnclaveManifest.load(enclave / "enclave_manifest.yaml").downloaded == []
    assert not (enclave / "downloads" / "acme").exists()

    (local_producer.work / "data" / "final" / "t.csv").unlink()
    empty = _publish_undeliverable(local_producer, {})
    assert cli.main(["enclave", "bump", "acme", "--force"]) == 0
    assert cli.main(["enclave", "pull", "acme"]) == 0

    (row,) = EnclaveManifest.load(enclave / "enclave_manifest.yaml").downloaded
    assert row.contract_pin == empty
    (folder,) = (enclave / "downloads" / "acme").iterdir()
    assert folder.name == Path(row.local_path).name
    assert [p.name for p in folder.rglob("*")] == ["final"]


def test_an_empty_folder_is_pulled_when_its_path_ends_in_a_dot(
    local_producer, real_dvc, tmp_path, monkeypatch, remote_registry_empty
):
    """`--source-path data/final/.` is the folder `data/final`, empty at the pin.
    Pull refused it and called it the producer's to fix.

    Mutation: judge the path as typed -> red."""
    from mintd import cli

    enclave = _cli_enclave({"acme": local_producer}, real_dvc, tmp_path, monkeypatch, remote_registry_empty)
    _publish_undeliverable(local_producer, {})
    assert cli.main(["enclave", "add", "acme", "--source-path", "data/final/."]) == 0

    assert cli.main(["enclave", "pull"]) == 0

    (folder,) = (enclave / "downloads" / "acme").iterdir()
    assert [p.name for p in folder.rglob("*")] == ["final"]


def test_the_hint_of_a_refused_pull_gets_a_repair_that_changed_no_byte(
    local_producer, real_dvc, tmp_path, monkeypatch, remote_registry_empty, capsys
):
    """acme can't deliver its folder at the pin, then repairs that without changing
    a byte. The two commands in the refusal's hint, run as printed, pull it. A
    bump without --force calls acme up to date and stays at the broken pin.

    Mutation: leave --force out of the hint -> red.
    """
    import re
    import shutil

    from mintd import cli
    from tests.test_pre_units_journey import _set_version_aware

    enclave = _cli_enclave({"acme": local_producer}, real_dvc, tmp_path, monkeypatch, remote_registry_empty)
    _publish_undeliverable(local_producer, {"t.csv": b"one\n"})
    assert cli.main(["enclave", "add", "acme"]) == 0
    assert cli.main(["enclave", "pull"]) == 1
    commands = re.findall(r"'mintd (enclave [^']+)'", _error(capsys))
    assert len(commands) == 2, commands
    repaired = _set_version_aware(local_producer, False)
    # dvc keeps what it last read of a producer at a local path; one at a URL it clones anew.
    shutil.rmtree(real_dvc.env["DVC_SITE_CACHE_DIR"])

    for command in commands:
        assert cli.main(command.split()) == 0, command

    (row,) = EnclaveManifest.load(enclave / "enclave_manifest.yaml").downloaded
    assert row.contract_pin == repaired
    assert _files(enclave / "downloads" / "acme") == {f"{Path(row.local_path).name}/final/t.csv": b"one\n"}


def test_a_force_pull_its_producer_cannot_deliver_keeps_the_old_copy_and_its_row(
    local_producer, real_dvc, tmp_path, monkeypatch, remote_registry_empty
):
    """acme's folder is in. Then acme publishes new bytes it can't deliver, and
    `mintd enclave bump acme` moves the pin there. `mintd enclave pull` exits 1
    with and without --force, and the old copy and its row stay. Both used to
    exit 0, with a row for an empty folder in place of the old one.

    Mutation: drop the check -> red.
    """
    from mintd import cli

    enclave = _cli_enclave({"acme": local_producer}, real_dvc, tmp_path, monkeypatch, remote_registry_empty)
    local_producer.publish({"data/final": {"t.csv": b"one\n"}})
    assert cli.main(["enclave", "add", "acme"]) == 0
    assert cli.main(["enclave", "pull"]) == 0
    rows = EnclaveManifest.load(enclave / "enclave_manifest.yaml").downloaded
    folder = enclave / "downloads" / "acme" / Path(rows[0].local_path).name
    assert _files(folder) == {"final/t.csv": b"one\n"}
    _publish_undeliverable(local_producer, {"t.csv": b"two\n"})
    assert cli.main(["enclave", "bump", "acme"]) == 0

    for argv in (["enclave", "pull", "--force"], ["enclave", "pull"]):
        assert cli.main(argv) == 1, argv

        assert EnclaveManifest.load(enclave / "enclave_manifest.yaml").downloaded == rows
        assert list(folder.parent.iterdir()) == [folder]  # no `_staging`, no copy aside, no second version folder
        assert _files(folder) == {"final/t.csv": b"one\n"}


@pytest.mark.parametrize("stopped_by", ["the check", "ctrl-c in the check", "dvc"])
def test_a_pull_that_stops_at_its_second_product_records_the_first_and_leaves_nothing_of_the_second(
    stopped_by, local_producer, real_dvc, tmp_path, monkeypatch, remote_registry_empty
):
    """`mintd enclave pull` of acme, then beta. acme lands. beta can't be
    delivered; or Ctrl-C comes while mintd asks why nothing landed; or beta's
    storage is gone, so dvc itself fails. acme's copy and row are there, and
    beta has no row and no folder in downloads/.

    Mutations: drop the check -> red in the first two; leave `_staging`, or
    beta's empty folder, in downloads/ -> red in all three.
    """
    from mintd import cli
    from mintd.producer import GitArchiveFetcher
    from tests._harness.producer import build_local_producer

    def ctrl_c(self, repo, pin, dest):
        raise KeyboardInterrupt

    beta = build_local_producer(tmp_path / "beta")
    enclave = _cli_enclave(
        {"acme": local_producer, "beta": beta}, real_dvc, tmp_path, monkeypatch, remote_registry_empty)
    local_producer.publish({"data/final": {"t.csv": b"one\n"}})
    if stopped_by == "dvc":
        beta.publish({"data/final": {"t.csv": b"two\n"}})
        beta.remote.rename(tmp_path / "gone")
    else:
        _publish_undeliverable(beta, {"t.csv": b"two\n"})
    if stopped_by == "ctrl-c in the check":
        monkeypatch.setattr(GitArchiveFetcher, "checkout_at", ctrl_c)
    for name in ("acme", "beta"):
        assert cli.main(["enclave", "add", name]) == 0

    assert cli.main(["enclave", "pull"]) == (130 if stopped_by == "ctrl-c in the check" else 1)

    (row,) = EnclaveManifest.load(enclave / "enclave_manifest.yaml").downloaded
    assert row.repo == "acme"
    assert _files(enclave / "downloads") == {f"acme/{Path(row.local_path).name}/final/t.csv": b"one\n"}
    assert [p.name for p in (enclave / "downloads").iterdir()] == ["acme"]


def test_a_pull_that_fails_keeps_a_product_folder_that_is_a_link(tmp_path, monkeypatch):
    """`downloads/b` is a link to a bigger disk, with nothing in it yet. b's first
    pull stops there and stages nothing in it, and the link stays.
    `rmdir` refuses a link, except on Windows, where it removes the link
    whatever the link leads to; the patch does as Windows does.

    Mutation: take a link for the product's own empty folder -> red.
    """
    from mintd.errors import MintdError

    rmdir = Path.rmdir
    monkeypatch.setattr(Path, "rmdir", lambda p: p.unlink() if p.is_symlink() else rmdir(p))
    bigger = tmp_path / "bigger-disk"
    bigger.mkdir()
    (tmp_path / "downloads").mkdir()
    (tmp_path / "downloads" / "b").symlink_to(bigger, target_is_directory=True)
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="b", registry_entry="e", pin="1", source_path="out")]).save(m_path)

    with pytest.raises(MintdError, match="is a link to"):
        enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path)

    assert (tmp_path / "downloads" / "b").is_symlink()
    assert list(bigger.iterdir()) == []


def _error(capsys) -> str:
    """The error and hint lines `cli.main` printed."""
    return "\n".join(ln for ln in capsys.readouterr().err.splitlines() if ln.startswith(("error:", "  hint:")))


def test_a_force_pull_stops_at_a_version_folder_that_links_out_of_downloads(
    local_producer, real_dvc, tmp_path, monkeypatch, remote_registry_empty, capsys
):
    """acme's version folder was moved, to where someone else keeps files too, and
    linked back. `mintd enclave pull --force` the same day would land in it
    again. It exits 1, names the link and where it leads, and leaves the files
    there, the link and the manifest as they were. It used to print a tick and
    delete everything there but acme's output. With the link removed, as the
    hint says, the same pull lands in a folder of its own.

    Mutation: drop the check of the version folder -> red.
    """
    from mintd import cli

    enclave = _cli_enclave({"acme": local_producer}, real_dvc, tmp_path, monkeypatch, remote_registry_empty)
    m_path, shared = enclave / "enclave_manifest.yaml", tmp_path / "shared"
    local_producer.publish({"data/final": {"t.csv": b"one\n"}})
    assert cli.main(["enclave", "add", "acme"]) == 0
    assert cli.main(["enclave", "pull"]) == 0
    (row,) = EnclaveManifest.load(m_path).downloaded
    folder = enclave / "downloads" / "acme" / Path(row.local_path).name
    folder.rename(shared)
    folder.symlink_to(shared, target_is_directory=True)
    (shared / "thesis").mkdir()
    for theirs in ("notes.txt", "thesis/draft.txt"):
        (shared / theirs).write_text("not mintd's\n")
    files, manifest = _files(shared), m_path.read_bytes()
    capsys.readouterr()

    code = cli.main(["enclave", "pull", "--force"])

    assert _files(shared) == files
    assert (code, m_path.read_bytes()) == (1, manifest)
    assert _error(capsys) == (
        f"error: {Path('downloads', 'acme', folder.name)} is a link to {shared}, "
        "where a pull could delete files it didn't write\n"
        "  hint: remove the link, not what it leads to, then run the pull again")
    assert list(folder.parent.iterdir()) == [folder]  # nothing left staged

    folder.unlink()
    assert cli.main(["enclave", "pull", "--force"]) == 0
    assert not folder.is_symlink()
    assert _files(folder) == {"final/t.csv": b"one\n"}
    assert _files(shared) == files


@pytest.mark.parametrize("downloads_is", ["a folder", "a link"])
def test_pull_cleans_up_in_downloads_wherever_that_is_and_not_through_a_link_out_of_it(downloads_is, tmp_path):
    """`downloads/` may itself be a link, to a bigger disk: a --force pull lands
    there and cleans up as it does in a folder. A version folder in it that is a
    link to the enclave's own `data/` stops the pull, --force or not: `data/`
    holds a file with the output's name, which even a plain pull used to
    replace. A fake dvc, as the real one imports nothing below a link.

    Mutations: drop the check of the version folder -> both red; ask whether it
    leaves the enclave, not downloads/ -> both red; ask that of the product's
    folder when a copy aside is removed -> `a link` red.
    """
    import shutil

    from mintd.errors import MintdError

    enclave, disk = tmp_path / "enclave", tmp_path / "bigger-disk"
    downloads, data = enclave / "downloads", enclave / "data"
    for made in (data, disk):
        made.mkdir(parents=True)
    if downloads_is == "a link":
        downloads.symlink_to(disk, target_is_directory=True)
    folder = downloads / "a" / f"{'f' * 7}-{_DAY}"
    for left in (folder / "by-hand", downloads / "a" / "_replaced-old"):
        left.mkdir(parents=True)
    m_path = enclave / "enclave_manifest.yaml"
    no_rows = EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1", source_path="out")])
    no_rows.save(m_path)

    enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path, today=_DAY, force=True)

    assert [p.name for p in (downloads / "a").iterdir()] == [folder.name]
    assert [p.name for p in folder.iterdir()] == ["out"]

    shutil.rmtree(folder)
    folder.symlink_to(data, target_is_directory=True)
    for theirs in ("notes.txt", "out"):
        (data / theirs).write_text("not pull's\n")
    files = _files(data)
    for force in (False, True):
        no_rows.save(m_path)  # so a plain pull fetches it too
        said = ""
        try:
            enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path, today=_DAY, force=force)
        except MintdError as stopped:
            said = str(stopped)
        assert _files(data) == files, f"force={force}"
        assert f"{folder} is a link to {data}, where a pull" in said, f"force={force}"


@pytest.mark.parametrize("force", [False, True], ids=["plain", "force"])
@pytest.mark.parametrize("linked", ["a's version folder", "a's folder"])
def test_a_pull_touches_nothing_through_a_link_to_another_product(linked, force, tmp_path):
    """The link leads to b's own folder, in downloads/ too, where a killed pull of
    b left its staging folder and a copy aside. A pull of a replaced b's output,
    deleted its other files with --force, and cleared what b's pull had left.

    Mutations: ask only whether the link leaves downloads/ -> all four red; ask
    only that in the clean-up after a failure -> `a's folder` red."""
    from mintd.errors import MintdError

    downloads, m_path = tmp_path / "downloads", tmp_path / "enclave_manifest.yaml"
    b_version = downloads / "b" / "1234567-2026-01-01"
    for left in (b_version / "out", b_version / "notes", downloads / "b" / "_staging", downloads / "b" / "_replaced-old"):
        left.mkdir(parents=True)
        (left / "b.csv").write_text("b's\n")
    folder, target = downloads / "a", downloads / "b"
    if linked == "a's version folder":
        folder.mkdir()
        folder, target = folder / f"{'f' * 7}-{_DAY}", b_version
    folder.symlink_to(target, target_is_directory=True)
    EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="1", source_path="out")]).save(m_path)
    files, said = _files(downloads / "b"), ""

    try:
        enclave_pull(_Client(), _FakeDvcOps(), manifest_path=m_path, today=_DAY, force=force)
    except MintdError as stopped:
        said = str(stopped)

    assert _files(downloads / "b") == files
    assert f"{folder} is a link to {target}, where a pull could delete files it didn't write" in said


@pytest.mark.parametrize("declares", ["an output", "no outputs"])
def test_pull_deletes_nothing_through_a_product_folder_that_links_out_of_downloads(
    declares, local_producer, real_dvc, tmp_path, monkeypatch, remote_registry_empty, capsys
):
    """`downloads/acme` is a link to a shared folder, where someone else keeps a
    `_staging` and a `_replaced-old`: the names pull gives what it stages and the
    copies it sets aside. `mintd enclave pull --force` deletes neither. It exits
    1 and names the link; it used to clear that `_staging`, and only then did dvc
    refuse to import below a link. With `--all` of a product that declares no
    outputs there is nothing to import, and the pull passes, as it did; it used
    to delete `_replaced-old`.

    Mutations: drop the check of the product's folder -> `an output` red; clear
    what a pull left without asking where the product's folder is -> both red.
    """
    from mintd import cli

    enclave = _cli_enclave({"acme": local_producer}, real_dvc, tmp_path, monkeypatch, remote_registry_empty)
    local_producer.publish({"data/final": {"t.csv": b"one\n"}})
    if declares == "no outputs":
        meta = local_producer.metadata()
        meta["data_products"]["outputs"] = []
        local_producer._write_metadata(meta)
        local_producer._commit_and_push("declare no outputs")
    assert cli.main(["enclave", "add", "acme", "--all"]) == 0
    shared = tmp_path / "shared"
    for theirs in ("_staging", "_replaced-old"):
        (shared / theirs).mkdir(parents=True)
        (shared / theirs / "theirs.csv").write_text("not mintd's\n")
    (enclave / "downloads").mkdir()
    (enclave / "downloads" / "acme").symlink_to(shared, target_is_directory=True)
    files = _files(shared)
    capsys.readouterr()

    code = cli.main(["enclave", "pull", "--force"])

    assert _files(shared) == files
    assert code == (1 if declares == "an output" else 0)
    said = f"error: {Path('downloads', 'acme')} is a link to {shared}, where a pull"
    assert (said in _error(capsys)) == (declares == "an output")


def test_add_refuses_a_whole_repo_and_says_to_use_all(
    local_producer, real_dvc, tmp_path, monkeypatch, remote_registry_empty, capsys
):
    """`mintd enclave add acme --source-path .` exits 1, says to use --all and
    writes nothing; it used to subscribe, and no pull of that ever landed. With
    --all, each output acme declares lands.

    Mutation: drop the check in add -> red.
    """
    from mintd import cli

    enclave = _cli_enclave({"acme": local_producer}, real_dvc, tmp_path, monkeypatch, remote_registry_empty)
    local_producer.add_output("data/o2")
    local_producer.publish({"data/final": {"t.csv": b"one\n"}, "data/o2": {"t.csv": b"two\n"}})

    assert cli.main(["enclave", "add", "acme", "--source-path", "."]) == 1

    assert "'.' is not one output of 'acme'; for every declared one: mintd enclave add acme --all" in _error(capsys)
    assert not (enclave / "enclave_manifest.yaml").exists()

    assert cli.main(["enclave", "add", "acme", "--all"]) == 0
    assert cli.main(["enclave", "pull"]) == 0
    landed = _files(enclave / "downloads" / "acme")
    assert {name.split("/", 1)[1]: data for name, data in landed.items()} == {"final/t.csv": b"one\n", "o2/t.csv": b"two\n"}


@pytest.mark.parametrize("path", [".", "data/.."])
def test_pull_refuses_a_whole_repo_row_before_it_changes_anything(
    path, local_producer, real_dvc, tmp_path, monkeypatch, remote_registry_empty, capsys
):
    """An older mintd took `--source-path .`, and a --force pull recorded it as
    downloaded. `mintd enclave pull`, with and without --force, exits 1 in the
    words of `enclave add`, and acme's good copy and the manifest stay as they
    are. The hint's command drops the row, and the next pull passes. Before, a
    plain pull skipped the row and exited 0. --force left an empty folder for
    `.`; for `data/..` it ended in a traceback, with a clone of acme's repo
    where the good copy had been.

    Mutations: drop the check in pull -> red; check a row only after the skip of
    what is recorded -> red.
    """
    from mintd import cli

    enclave = _cli_enclave({"acme": local_producer}, real_dvc, tmp_path, monkeypatch, remote_registry_empty)
    m_path = enclave / "enclave_manifest.yaml"
    local_producer.publish({"data/final": {"t.csv": b"one\n"}})
    assert cli.main(["enclave", "add", "acme"]) == 0
    assert cli.main(["enclave", "pull"]) == 0
    m = EnclaveManifest.load(m_path)
    m.model_copy(update={
        "approved_products": [*m.approved_products, m.approved_products[0].model_copy(update={"source_path": path})],
        "downloaded": [*m.downloaded, m.downloaded[0].model_copy(update={"output": path})],
    }).save(m_path)
    manifest, files = m_path.read_bytes(), _files(enclave / "downloads")
    capsys.readouterr()

    for argv in (["enclave", "pull"], ["enclave", "pull", "--force"], ["enclave", "add", "acme", "--source-path", path]):
        assert cli.main(argv) == 1, argv
        said = _error(capsys)
        assert f"{path!r} is not one output of 'acme'; for every declared one: mintd enclave add acme --all" in said, argv
        assert f"if the manifest has it, drop it first: mintd enclave remove acme --source-path {path!r}" in said, argv
        assert m_path.read_bytes() == manifest
        assert _files(enclave / "downloads") == files

    assert cli.main(["enclave", "remove", "acme", "--source-path", path]) == 0
    assert cli.main(["enclave", "pull"]) == 0
    assert _files(enclave / "downloads") == files


def test_a_refused_pull_in_a_fresh_enclave_leaves_nothing_there(
    local_producer, real_dvc, tmp_path, monkeypatch, remote_registry_empty, capsys
):
    """The manifest subscribes to `.`, as an older mintd let it, and nothing was
    ever pulled here. `mintd enclave pull` exits 1 and leaves the enclave as it
    was: no `.dvc/`, no `downloads/`.

    Mutation: check the rows after `dvc init` -> red.
    """
    from mintd import cli

    enclave = _cli_enclave({"acme": local_producer}, real_dvc, tmp_path, monkeypatch, remote_registry_empty)
    m_path = enclave / "enclave_manifest.yaml"
    assert cli.main(["enclave", "add", "acme"]) == 0
    m = EnclaveManifest.load(m_path)
    m.model_copy(update={
        "approved_products": [m.approved_products[0].model_copy(update={"source_path": "."})]}).save(m_path)
    before = sorted(p.name for p in enclave.iterdir())
    capsys.readouterr()

    assert cli.main(["enclave", "pull"]) == 1

    assert "'.' is not one output of 'acme'" in _error(capsys)
    assert sorted(p.name for p in enclave.iterdir()) == before


@pytest.mark.parametrize("flags, path", [([], "data/.."), (["--all"], ".")], ids=["primary", "--all"])
def test_pull_refuses_a_whole_repo_the_producer_declares_before_it_changes_anything(
    flags, path, local_producer, real_dvc, tmp_path, monkeypatch, remote_registry_empty, capsys
):
    """acme's copy is in. Then its metadata.json says its primary is `data/..`, or
    lists an output `.`, and the pin moves there. `mintd enclave pull`, with and
    without --force, exits 1 and names that metadata.json, and the copy, its row
    and downloads/ stay as they are. Before, --force ended in a traceback for
    `data/..`, with a clone of acme's repo where the good copy had been; for `.`
    it recorded an empty folder. Once acme corrects it, the hint's two commands
    pull it, where a bump without --force would stay at the bad pin.

    Mutations: drop the check of what the producer declares -> both red; check
    each output as its turn comes -> `--all` red, with acme's good output landed.
    """
    from mintd import cli

    enclave = _cli_enclave({"acme": local_producer}, real_dvc, tmp_path, monkeypatch, remote_registry_empty)
    m_path, downloads = enclave / "enclave_manifest.yaml", enclave / "downloads"
    local_producer.publish({"data/final": {"t.csv": b"one\n"}})
    good, bad = local_producer.metadata(), local_producer.metadata()
    assert cli.main(["enclave", "add", "acme", *flags]) == 0
    assert cli.main(["enclave", "pull"]) == 0
    if flags:
        bad["data_products"]["outputs"].append({"path": path, "description": "d", "primary": False})
    else:
        bad["data_products"]["primary"] = path
    local_producer._write_metadata(bad)
    pin = local_producer._commit_and_push("declare a whole repository")
    assert cli.main(["enclave", "bump", "acme", "--force"]) == 0
    manifest, files, tree = m_path.read_bytes(), _files(downloads), sorted(downloads.rglob("*"))
    assert list(files.values()) == [b"one\n"]
    capsys.readouterr()

    for argv in (["enclave", "pull", "--force"], ["enclave", "pull"]):
        assert cli.main(argv) == 1, argv
        assert _error(capsys) == (
            f"error: {path!r} is not one output, but the metadata.json of 'acme' @ {pin[:7]} declares it as one\n"
            "  hint: ask the producer to correct it ('mintd check' there names the repair), then "
            "'mintd enclave bump acme --force' and 'mintd enclave pull acme'"), argv
        assert m_path.read_bytes() == manifest, argv
        assert (_files(downloads), sorted(downloads.rglob("*"))) == (files, tree), argv

    local_producer._write_metadata(good)
    corrected = local_producer._commit_and_push("correct it")
    assert cli.main(["enclave", "bump", "acme", "--force"]) == 0
    assert cli.main(["enclave", "pull", "acme"]) == 0
    assert [(d.output, d.contract_pin) for d in EnclaveManifest.load(m_path).downloaded] == [("data/final/", corrected)]
    assert _files(downloads) == files


@pytest.mark.parametrize("lands", ["only empty folders", "nothing"])
def test_pull_refuses_an_output_that_lands_no_file_whatever_else_is_there(
    lands, local_producer, real_dvc, tmp_path, monkeypatch, remote_registry_empty, capsys
):
    """acme's pointer has no S3 version ID, so `dvc import` exits 0 and lands no
    file. It may leave folders: `final/sub/`, empty, for a file listed as
    `sub/t.csv`. Or no `final/` at all, which the patch makes of it. `mintd
    enclave pull` exits 1 in the same words for both, and leaves nothing.

    Mutations: count a folder in it as landed -> `only empty folders` red; ask
    only about a folder that is there -> `nothing` red, in a traceback.
    """
    import shutil

    from mintd import cli
    from mintd._dvc_ops import SubprocessDvcOps

    enclave = _cli_enclave({"acme": local_producer}, real_dvc, tmp_path, monkeypatch, remote_registry_empty)
    (local_producer.work / "data" / "final" / "sub").mkdir(parents=True)
    pin = _publish_undeliverable(local_producer, {"sub/t.csv": b"one\n"})
    (local_producer.remote / "data" / "final" / "sub").mkdir()  # as S3 lists what is below `sub/`
    left = []
    import_ = SubprocessDvcOps.import_

    def watched(self, **kwargs):
        pointer = import_(self, **kwargs)
        left.append(sorted(p.relative_to(kwargs["dest"]).as_posix() for p in kwargs["dest"].rglob("*")))
        if lands == "nothing":
            shutil.rmtree(kwargs["dest"])
        return pointer

    monkeypatch.setattr(SubprocessDvcOps, "import_", watched)
    assert cli.main(["enclave", "add", "acme"]) == 0
    capsys.readouterr()

    assert cli.main(["enclave", "pull"]) == 1

    assert left == [["sub"]]  # dvc left the empty folder, or this test proves nothing
    assert f"error: 'data/final/' of 'acme' @ {pin[:7]} cannot be delivered by 'mintd import'" in _error(capsys)
    assert EnclaveManifest.load(enclave / "enclave_manifest.yaml").downloaded == []
    assert not (enclave / "downloads" / "acme").exists()
