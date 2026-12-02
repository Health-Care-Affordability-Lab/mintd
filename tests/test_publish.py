import json
import os
import subprocess
import pytest
from pathlib import Path
from mintd.publish import (
    publish_project, prepare_publish, CatalogUpdateFailed, DvcPushFailed, ProjectPushFailed,
    TagFailed, PublishBlocked, PublishError, VersionNotIncreasing,
    InvalidCurrentVersion, _resolve_version
)
from mintd._dvc_ops import DvcNotInstalled, DvcPushError
from mintd._subprocess import WallTimeoutExceeded
from mintd._registry_git_ops import (
    GhNotInstalled, GitOpError, GitTagAlreadyExists, PRConflictError,
    RegistryBranchExists,
)
from mintd._dvc_state import DvcFileEntry
from mintd._fast_sync_ops import ensure_dir_manifest
from tests._dvc_fixtures import (
    MD5,
    S3HoldsWhatThePointersSay,
    stage_dvc_project,
    stage_undeliverable_primary,
    write_pointer,
)
from tests._enclave_fixtures import client_with_demo_map, stage_enclave_manifest
from tests._fakes.dvc_ops import _FakeDvcOps
from tests._fakes.registry_git_ops import _FakeRegistryGitOps

class _FakeCatalogClient:
    """Minimal fake; slice-32 publish flow calls fetch() for the catalog
    diff. Default returns CatalogNotFound so dry-run / new-project tests
    treat it as first-publish (no catalog diff)."""

    def __init__(self, entries: dict | None = None) -> None:
        self._entries = entries or {}
        self.updated: list = []
        self.push_access_checks = 0

    def require_push_access(self):
        self.push_access_checks += 1

    def update(self, metadata, *, dry_run=False, reporter=None):
        self.updated.append(metadata)

    def fetch(self, name):
        from mintd.catalog import CatalogNotFound
        if name not in self._entries:
            raise CatalogNotFound(name)
        return self._entries[name]

def _seed_project(tmp_path: Path) -> Path:
    proj = tmp_path / "project"
    proj.mkdir()
    metadata = json.loads((Path(__file__).parent / "fixtures/metadata_v2_minimal.json").read_text(encoding="utf-8"))
    metadata["mint"]["version"] = "0.1.0"
    (proj / "metadata.json").write_text(json.dumps(metadata))
    subprocess.run(["git", "init", "-b", "main"], cwd=proj, check=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=proj, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=proj, check=True)
    subprocess.run(["git", "add", "metadata.json"], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=proj, check=True)
    # A bare origin, because publish now pushes to it. Without a reachable
    # origin a published tag never leaves the machine and every consumer
    # `dvc import --rev vX.Y.Z` fails — the defect these tests guard.
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=proj, check=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=proj, check=True)
    return proj


def _origin_of(proj: Path) -> Path:
    return proj.parent / "origin.git"


def _origin_tags(proj: Path) -> list[str]:
    out = subprocess.run(
        ["git", "tag", "--list"], cwd=_origin_of(proj),
        capture_output=True, text=True, check=True,
    )
    return out.stdout.split()

@pytest.fixture(autouse=True)
def mock_check_project(monkeypatch):
    # `monkeypatch`, not a `unittest.mock.patch` context: the tests below that
    # put the REAL check_project back do so through `monkeypatch`, and with
    # two mechanisms the undo ran in the wrong order -- the patch context
    # exited first (restoring the real function), then monkeypatch's undo
    # re-installed the mock it had seen, leaving `mintd.publish.check_project`
    # mocked for the rest of the session. One mechanism, one undo stack.
    monkeypatch.setattr("mintd.publish.check_project", lambda *a, **kw: [])

def test_publish_dry_run_returns_diff(tmp_path):
    proj = _seed_project(tmp_path)
    dvc = _FakeDvcOps()
    git = _FakeRegistryGitOps()
    
    result = publish_project(
        project_path=proj,
        version="0.1.2",
        dry_run=True,
        client=_FakeCatalogClient(),
        dvc_ops=dvc,
        git_ops=git,
    )
    
    assert result.dry_run
    assert result.version == "0.1.2"
    assert "0.1.0" in (proj / "metadata.json").read_text(encoding="utf-8")
    assert len(dvc.push_calls) == 0
    assert len(git.tag_calls) == 0
    assert len(git.reset_hard_calls) == 0
    assert any(c.field_path == "mint.version" for c in result.diff)

def test_publish_increments_patch_version(tmp_path):
    proj = _seed_project(tmp_path)
    
    result = publish_project(
        project_path=proj,
        client=_FakeCatalogClient(),
        dvc_ops=_FakeDvcOps(),
        git_ops=_FakeRegistryGitOps(),
    )
    
    assert result.version == "0.1.1"
    assert "0.1.1" in (proj / "metadata.json").read_text(encoding="utf-8")


def test_publish_calls_catalog_update_last(tmp_path):
    proj = _seed_project(tmp_path)
    dvc = _FakeDvcOps()
    git = _FakeRegistryGitOps()
    order = []
    
    class _OrderedClient:
        def require_push_access(self): order.append("access")
        def update(self, meta, *, dry_run=False, reporter=None): order.append("update")
    
    dvc.push = lambda *a, **k: order.append("push")
    git.tag = lambda *a, **k: order.append("tag")
    git.push_with_tag = lambda *a, **k: None  # the tag is stubbed, so there is none to push
    
    publish_project(
        project_path=proj,
        client=_OrderedClient(),
        dvc_ops=dvc,
        git_ops=git,
    )
    
    # The registry's push access is checked before anything is written.
    assert order == ["access", "push", "tag", "update"]

def test_publish_refuses_decreasing_version(tmp_path):
    proj = _seed_project(tmp_path)
    with pytest.raises(VersionNotIncreasing):
        publish_project(
            project_path=proj,
            version="0.0.9",
            client=_FakeCatalogClient(),
            dvc_ops=_FakeDvcOps(),
            git_ops=_FakeRegistryGitOps(),
        )

def test_publish_allows_equal_version_for_retry(tmp_path):
    proj = _seed_project(tmp_path)
    m = json.loads((proj / "metadata.json").read_text(encoding="utf-8"))
    m["mint"]["version"] = "0.2.1"
    (proj / "metadata.json").write_text(json.dumps(m))
    subprocess.run(["git", "add", "metadata.json"], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-m", "bump"], cwd=proj, check=True)
    head_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=proj, capture_output=True, text=True).stdout.strip()
    
    dvc = _FakeDvcOps()
    git = _FakeRegistryGitOps()
    result = publish_project(
        project_path=proj,
        version="0.2.1",
        client=_FakeCatalogClient(),
        dvc_ops=dvc,
        git_ops=git,
    )
    
    assert result.version == "0.2.1"
    assert len(dvc.push_calls) == 1
    assert git.tag_calls[0].name == "v0.2.1"
    # Slice 35: same-version retries restamp status.last_updated etc., so
    # local_diff is non-empty and a new metadata commit is expected. v1 parity.
    new_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=proj, capture_output=True, text=True).stdout.strip()
    assert new_head != head_sha
    parents = subprocess.run(
        ["git", "rev-list", "--count", f"{head_sha}..HEAD"],
        cwd=proj, capture_output=True, text=True,
    ).stdout.strip()
    assert parents == "1"

@pytest.mark.parametrize("current, suggested", [
    ("0.0.2.dev102+g30b92fb3f", '"0.0.2"'),  # pre-#27 scaffold
    ("banana", '"MAJOR.MINOR.PATCH"'),
])
def test_invalid_current_version_hint_names_the_fix(current, suggested):
    with pytest.raises(InvalidCurrentVersion) as exc:
        _resolve_version(current, None)
    assert f"set mint.version in metadata.json to {suggested}" in exc.value.recovery_hint

def test_publish_refuses_invalid_semver(tmp_path):
    proj = _seed_project(tmp_path)
    with pytest.raises(VersionNotIncreasing):
        publish_project(
            project_path=proj,
            version="not.a.version",
            client=_FakeCatalogClient(),
            dvc_ops=_FakeDvcOps(),
            git_ops=_FakeRegistryGitOps(),
        )

def test_publish_rolls_back_metadata_on_dvc_push_failure(tmp_path):
    proj = _seed_project(tmp_path)
    dvc = _FakeDvcOps()
    git = _FakeRegistryGitOps()
    dvc.push_raises = DvcPushError("dvc push exited 1")

    with pytest.raises(DvcPushFailed):
        publish_project(
            project_path=proj,
            version="0.1.1",
            client=_FakeCatalogClient(),
            dvc_ops=dvc,
            git_ops=git,
        )
    
    # Read the file and assert version is 0.1.0 (it should be rolled back)
    content = (proj / "metadata.json").read_text(encoding="utf-8")
    print(f"DEBUG: after rollback failure, version is {content}")
    assert '"version": "0.1.0"' in content
    assert len(git.reset_hard_calls) == 0 # no commit yet

def test_publish_idempotent_retry_does_not_reset_hard_head1(tmp_path):
    proj = _seed_project(tmp_path)
    m = json.loads((proj / "metadata.json").read_text(encoding="utf-8"))
    m["mint"]["version"] = "0.2.1"
    (proj / "metadata.json").write_text(json.dumps(m))
    subprocess.run(["git", "add", "metadata.json"], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-m", "bump"], cwd=proj, check=True)
    head_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=proj, capture_output=True, text=True).stdout.strip()
    
    dvc = _FakeDvcOps()
    git = _FakeRegistryGitOps()
    dvc.push_raises = DvcPushError("dvc push exited 1")

    with pytest.raises(DvcPushFailed):
        publish_project(
            project_path=proj,
            version="0.2.1",
            client=_FakeCatalogClient(),
            dvc_ops=dvc,
            git_ops=git,
        )
    
    assert subprocess.run(["git", "rev-parse", "HEAD"], cwd=proj, capture_output=True, text=True).stdout.strip() == head_sha
    assert len(git.reset_hard_calls) == 0

def test_publish_resets_to_head_on_commit_failure(tmp_path):
    proj = _seed_project(tmp_path)
    git = _FakeRegistryGitOps()
    git.commit_all_raises = GitOpError(["git", "commit"], "failed")
    
    with pytest.raises(PublishError):
        publish_project(
            project_path=proj,
            version="0.1.1",
            client=_FakeCatalogClient(),
            dvc_ops=_FakeDvcOps(),
            git_ops=git,
        )
    
    assert len(git.reset_hard_calls) == 1
    assert git.reset_hard_calls[0].ref == "HEAD"

def test_publish_skips_dvc_rollback_after_tag_failure(tmp_path):
    proj = _seed_project(tmp_path)
    git = _FakeRegistryGitOps()
    git.tag_raises = GitTagAlreadyExists("v0.1.1", str(proj))
    
    with pytest.raises(TagFailed) as excinfo:
        publish_project(
            project_path=proj,
            version="0.1.1",
            client=_FakeCatalogClient(),
            dvc_ops=_FakeDvcOps(),
            git_ops=git,
        )
    
    assert "0.1.1" in (proj / "metadata.json").read_text(encoding="utf-8")
    assert "git reset" not in excinfo.value.recovery_hint


def test_publish_rolls_back_when_dvc_not_installed(tmp_path):
    """Regression: DvcNotInstalled (DvcOpError subclass, not DvcPushError)
    must also trigger the metadata rollback. Slice-15 review v2 P1."""
    proj = _seed_project(tmp_path)
    dvc = _FakeDvcOps()
    git = _FakeRegistryGitOps()
    dvc.push_raises = DvcNotInstalled("`dvc` binary not found on PATH.")

    with pytest.raises(DvcPushFailed):
        publish_project(
            project_path=proj,
            version="0.1.1",
            client=_FakeCatalogClient(),
            dvc_ops=dvc,
            git_ops=git,
        )

    # File rolled back to the original 0.1.0.
    content = (proj / "metadata.json").read_text(encoding="utf-8")
    assert '"version": "0.1.0"' in content


# ---------------------------------------------------------------------------
# Slice 32 — preview gate + data_products validation
# ---------------------------------------------------------------------------

def test_publish_dry_run_returns_preview_no_side_effects(tmp_path):
    """Slice 32: dry-run returns a fully-populated PublishPreview and
    does NOT push, commit, or tag."""
    proj = _seed_project(tmp_path)
    git = _FakeRegistryGitOps()
    git.current_commit_value = "abc1234"
    dvc = _FakeDvcOps()
    result = publish_project(
        project_path=proj,
        version="0.1.1",
        client=_FakeCatalogClient(),
        dvc_ops=dvc,
        git_ops=git,
        dry_run=True,
    )
    assert result.preview is not None
    assert result.preview.new_version == "0.1.1"
    assert result.preview.current_version == "0.1.0"
    assert result.preview.working_tree_commit == "abc1234"
    assert result.preview.new_metadata.mint.version == "0.1.1"
    # No side effects under dry-run.
    assert len(dvc.push_calls) == 0
    assert len(git.tag_calls) == 0


def test_publish_blocked_when_primary_missing(tmp_path, monkeypatch):
    """Slice 32: data_products.primary unset -> PublishBlocked via
    check_project. Locally override the autouse mock_check_project."""
    from mintd.check import CheckFinding
    from mintd.publish import PublishBlocked
    proj = _seed_project(tmp_path)
    monkeypatch.setattr(
        "mintd.publish.check_project",
        lambda *a, **kw: [
            CheckFinding(
                severity="error",
                section="producer",
                message="data_products.primary is not set",
                kind="data_products_primary_missing",
            )
        ],
    )
    with pytest.raises(PublishBlocked):
        publish_project(
            project_path=proj,
            client=_FakeCatalogClient(),
            dvc_ops=_FakeDvcOps(),
            git_ops=_FakeRegistryGitOps(),
        )


def test_publish_not_blocked_for_non_data_type_missing_primary(tmp_path, monkeypatch):
    """Slice 45: a fresh non-data repo (no primary) must clear the publish
    preflight. Exercises the REAL check_project (overriding the autouse mock),
    so this asserts the type-gating in check.py reaches the publish gate."""
    from mintd.check import check_project as real_check_project
    proj = _seed_project(tmp_path)
    meta = json.loads((proj / "metadata.json").read_text(encoding="utf-8"))
    meta["project"]["type"] = "code"
    meta["data_products"] = {"primary": None, "outputs": []}
    (proj / "metadata.json").write_text(json.dumps(meta))
    monkeypatch.setattr("mintd.publish.check_project", real_check_project)

    result = publish_project(
        project_path=proj,
        version="0.1.1",
        dry_run=True,
        client=_FakeCatalogClient(),
        dvc_ops=_FakeDvcOps(),
        git_ops=_FakeRegistryGitOps(),
    )

    assert result.dry_run
    assert result.version == "0.1.1"


# ---------------------------------------------------------------------------
# Slice 35 — publish stamps last_updated / last_published_version / outputs[].last_published
# ---------------------------------------------------------------------------


def test_prepare_publish_stamps_timestamps_on_outputs_and_status(tmp_path):
    """`prepare_publish` writes status.last_updated, status.last_published_version,
    and every outputs[*].last_published from a single canonical `now` — the
    fix for the empty-catalog-diff bug that crashed publish on idempotent
    catalog updates (v1 parity restored)."""
    from datetime import datetime, timezone
    from mintd.publish import prepare_publish

    proj = _seed_project(tmp_path)
    pinned = datetime(2026, 5, 22, 12, 0, 0, tzinfo=timezone.utc)
    preview = prepare_publish(
        project_path=proj,
        version="0.1.1",
        dry_run=True,
        client=_FakeCatalogClient(),
        git_ops=_FakeRegistryGitOps(),
        now=pinned,
    )
    assert preview.new_metadata.status.last_updated == pinned
    assert preview.new_metadata.status.last_published_version == "0.1.1"
    assert preview.new_metadata.data_products.outputs
    for o in preview.new_metadata.data_products.outputs:
        assert o.last_published == pinned.isoformat()


def test_publish_refuses_an_origin_gh_cannot_reach_before_writing_anything(tmp_path, monkeypatch):
    """Step 5 pushes to origin. Where origin will be pushed to -- here an SSH
    pushurl beside a local fetch URL -- is refused before publish's first
    side effect: no metadata.json write, dvc push, commit, tag or catalog
    update. Publish asks through its own git_ops; this one asks for real."""
    from mintd._registry_git_ops import SSH_TO_HTTPS, GitHubAccessMissing, SubprocessRegistryGitOps

    class _RealCheck(_FakeRegistryGitOps):
        def require_github_access(self, work_dir, remote="origin", *, push=False):
            SubprocessRegistryGitOps().require_github_access(work_dir, remote, push=push)

    proj = _seed_project(tmp_path)
    subprocess.run(["git", "config", "remote.origin.pushurl", "git@github.com:example-lab/proj.git"], cwd=proj, check=True)
    before = (proj / "metadata.json").read_bytes()
    commits, tags = _commit_count(proj), _origin_tags(proj)
    client, dvc, git = _FakeCatalogClient(), _FakeDvcOps(), _RealCheck()
    with pytest.raises(GitHubAccessMissing) as raised:
        publish_project(project_path=proj, client=client, dvc_ops=dvc, git_ops=git, version="0.1.1")
    assert SSH_TO_HTTPS in (raised.value.hint or "")
    assert (proj / "metadata.json").read_bytes() == before
    assert (_commit_count(proj), _origin_tags(proj)) == (commits, tags)
    assert dvc.push_calls == []
    assert git.tag_calls == [] and git.push_with_tag_calls == []
    assert client.updated == []


def test_publish_asks_for_push_access_to_origin_and_the_registry_first(tmp_path):
    client, git = _FakeCatalogClient(), _FakeRegistryGitOps()
    proj = _seed_project(tmp_path)
    prepare_publish(project_path=proj, version="0.1.1", dry_run=True, client=client, git_ops=git)
    assert git.access_checks == [(proj, "origin", True)]
    assert client.push_access_checks == 1


def test_the_registry_is_checked_where_update_will_push_it(tmp_path):
    from mintd.catalog import GitCatalogClient

    git = _FakeRegistryGitOps()
    client = GitCatalogClient(registry_repo_url="https://github.com/example-lab/registry", work_dir=tmp_path / "reg", git_ops=git)
    client.require_push_access()
    assert git.access_checks == [(tmp_path / "reg", "origin", True)]


def test_prepare_publish_one_canonical_timestamp(tmp_path):
    """All outputs share the same byte-identical stamp string — one canonical
    `now()` per publish, not one per output."""
    from datetime import datetime, timezone
    from mintd.publish import prepare_publish

    proj = _seed_project(tmp_path)
    # Add a second output so the singleton assertion is meaningful.
    m = json.loads((proj / "metadata.json").read_text(encoding="utf-8"))
    existing_output = m["data_products"]["outputs"][0]
    second = dict(existing_output)
    second["path"] = "data/final/extra/"
    second["primary"] = False
    m["data_products"]["outputs"].append(second)
    (proj / "metadata.json").write_text(json.dumps(m))
    subprocess.run(["git", "add", "metadata.json"], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-m", "add second output"], cwd=proj, check=True)

    pinned = datetime(2026, 5, 22, 12, 0, 0, tzinfo=timezone.utc)
    preview = prepare_publish(
        project_path=proj,
        version="0.1.1",
        dry_run=True,
        client=_FakeCatalogClient(),
        git_ops=_FakeRegistryGitOps(),
        now=pinned,
    )
    stamps = {o.last_published for o in preview.new_metadata.data_products.outputs}
    assert len(stamps) == 1
    assert stamps == {pinned.isoformat()}


def test_prepare_publish_dry_run_also_stamps(tmp_path):
    """Dry-run preview must reflect the stamped fields so the catalog diff
    is honest about what would be written — no on-disk side effects."""
    from datetime import datetime, timezone
    from mintd.publish import prepare_publish

    proj = _seed_project(tmp_path)
    pinned = datetime(2026, 5, 22, 12, 0, 0, tzinfo=timezone.utc)
    preview = prepare_publish(
        project_path=proj,
        version="0.1.1",
        dry_run=True,
        client=_FakeCatalogClient(),
        git_ops=_FakeRegistryGitOps(),
        now=pinned,
    )
    assert preview.new_metadata.status.last_updated == pinned
    assert preview.new_metadata.data_products.outputs[0].last_published == pinned.isoformat()
    # No write on dry-run: file on disk still has the seeded values.
    on_disk = json.loads((proj / "metadata.json").read_text(encoding="utf-8"))
    assert on_disk["mint"]["version"] == "0.1.0"


def test_publish_full_flow_produces_nonempty_catalog_diff(tmp_path):
    """End-to-end: a same-version retry that produced 0 catalog diff (the
    original bug) now always produces ≥ 3 changes (status × 2 + per-output
    last_published × N), so client.update() never reaches an empty-commit."""
    from mintd.catalog import _diff_entries
    from mintd.model import Metadata
    from mintd.publish import prepare_publish

    proj = _seed_project(tmp_path)
    meta = Metadata.from_json_file(proj / "metadata.json")
    existing_entry = meta.to_catalog_entry()
    client = _FakeCatalogClient(entries={meta.project.name: existing_entry})

    preview = prepare_publish(
        project_path=proj,
        version="0.1.1",
        dry_run=True,
        client=client,
        git_ops=_FakeRegistryGitOps(),
    )

    diff = _diff_entries(existing_entry, preview.new_metadata.to_catalog_entry())
    paths = {c.field_path for c in diff}
    assert "status.last_updated" in paths
    assert "status.last_published_version" in paths
    # _diff_entries compares outputs as one list-level change rather than
    # per-element; the new last_published stamp shows up inside that entry.
    outputs_change = next(c for c in diff if c.field_path == "data_products.outputs")
    after_first_output = outputs_change.after[0]
    assert after_first_output["last_published"]  # non-empty
    assert after_first_output["last_published"] != ""
    assert len(diff) >= 3


def test_prepare_publish_uses_project_name_not_full_name_for_catalog_fetch(tmp_path):
    """Slice 32 reviewer P1: catalog fetch key is project.name (not
    project.full_name). Verify by registering under name only — a
    full_name lookup would miss and silently mislabel as first_publish."""
    from mintd.publish import prepare_publish
    from mintd.model import Metadata
    proj = _seed_project(tmp_path)
    meta = Metadata.from_json_file(proj / "metadata.json")
    fake_entries = {meta.project.name: meta.to_catalog_entry()}
    client = _FakeCatalogClient(entries=fake_entries)
    preview = prepare_publish(
        project_path=proj,
        version=None,
        dry_run=True,
        client=client,
        git_ops=_FakeRegistryGitOps(),
    )
    # name lookup hits the registered entry → NOT first_publish.
    assert preview.first_publish is False
    assert preview.project_name == meta.project.name


# ---------------------------------------------------------------------------
# Slice 36 — Pattern C: phase relabeling in _apply_publish
# ---------------------------------------------------------------------------


class _RecordingReporter:
    def __init__(self) -> None:
        self.labels: list[str] = []

    def update_status(self, msg: str) -> None:
        self.labels.append(msg)


def test_apply_publish_updates_status_between_phases(tmp_path):
    """All six phase labels appear in order when local_diff is non-empty."""
    from mintd.publish import _apply_publish, prepare_publish
    proj = _seed_project(tmp_path)
    dvc = _FakeDvcOps()
    git = _FakeRegistryGitOps()
    client = _FakeCatalogClient()
    preview = prepare_publish(
        project_path=proj, version="0.1.1", dry_run=False,
        client=client, git_ops=git,
    )
    rep = _RecordingReporter()
    _apply_publish(
        preview,
        project_path=proj, client=client, dvc_ops=dvc, git_ops=git,
        message=None,
        reporter=rep,  # type: ignore[arg-type]
    )
    assert rep.labels == [
        "Writing metadata.json...",
        "Pushing data to DVC...",
        "Committing version bump...",
        "Tagging release...",
        "Pushing to origin...",
        "Updating catalog entry...",
    ]

# --- Step 6 (catalog update) must never leak a traceback -------------------
# The failure lands after dvc push, the metadata commit, the tag and the push
# to origin have all succeeded, so the recovery hint has to say so.

class _FailingCatalogClient(_FakeCatalogClient):
    def __init__(self, exc: Exception) -> None:
        super().__init__()
        self._exc = exc

    def update(self, metadata, *, dry_run=False, reporter=None):
        raise self._exc


def _refused():
    from mintd._registry_git_ops import GitHubAccessMissing

    return GitHubAccessMissing("git@github.com:example-lab/registry", hint="THE GH FIX")


def _turned_away():
    # What `_git` raises when GitHub refuses the active account: the account hint attached.
    return GitOpError(["git", "push"], "fatal: unable to access 'https://github.com/example-lab/x/': 403", hint="THE GH FIX")


_GH_FAILURES = [pytest.param(_refused, id="refused-before-git"), pytest.param(_turned_away, id="github-turned-git-away")]


@pytest.mark.parametrize("failure", _GH_FAILURES)
def test_a_gh_failed_catalog_read_keeps_its_own_hint(tmp_path, failure):
    """Not the catalog read's "delete the registry cache" advice, which a
    refused clone repeats forever."""

    class _FailedRead(_FakeCatalogClient):
        def fetch(self, name):
            raise failure()

    with pytest.raises(PublishError) as raised:
        prepare_publish(
            project_path=_seed_project(tmp_path), version="0.1.1", dry_run=True,
            client=_FailedRead(), git_ops=_FakeRegistryGitOps(),
        )
    assert raised.value.recovery_hint == "THE GH FIX"


@pytest.mark.parametrize("failure", _GH_FAILURES)
def test_a_gh_failed_push_to_origin_keeps_its_own_hint(tmp_path, failure):
    class _FailedPush(_FakeRegistryGitOps):
        def push_with_tag(self, work_dir, tag):
            raise failure()

    with pytest.raises(ProjectPushFailed) as raised:
        publish_project(
            project_path=_seed_project(tmp_path), client=_FakeCatalogClient(),
            dvc_ops=_FakeDvcOps(), git_ops=_FailedPush(),
        )
    hint = raised.value.recovery_hint or ""
    assert hint.startswith("THE GH FIX") and "git tag -d v0.1.1" in hint


@pytest.mark.parametrize("failure", _GH_FAILURES)
def test_a_gh_failed_catalog_update_keeps_its_own_hint(tmp_path, failure):
    with pytest.raises(CatalogUpdateFailed) as raised:
        publish_project(
            project_path=_seed_project(tmp_path), client=_FailingCatalogClient(failure()),
            dvc_ops=_FakeDvcOps(), git_ops=_FakeRegistryGitOps(),
        )
    hint = raised.value.recovery_hint or ""
    assert "THE GH FIX" in hint and "mintd publish 0.1.1" in hint


@pytest.mark.parametrize("exc", [
    RegistryBranchExists(["git", "push"], "! [rejected] update/x (fetch first)", "update/x"),
    PRConflictError(branch="update/x", existing_pr=42),
])
def test_publish_catalog_branch_collision_reports_partial_state(tmp_path, exc):
    proj = _seed_project(tmp_path)

    with pytest.raises(CatalogUpdateFailed) as raised:
        publish_project(
            project_path=proj,
            client=_FailingCatalogClient(exc),
            dvc_ops=_FakeDvcOps(),
            git_ops=_FakeRegistryGitOps(),
        )

    err = raised.value
    assert err.pushed is True
    assert err.tagged is True
    hint = err.recovery_hint or ""
    assert "update/x" in hint
    assert "DVC push" in hint
    assert "tag v0.1.1" in hint
    assert "mintd publish 0.1.1" in hint
    # The failing run already created the tag and pushed it. A rerun adopts
    # that tag instead of colliding with it, so telling the user to delete it
    # would be advice to undo a ref consumers can already see.
    assert "git tag -d" not in hint
    assert "idempotent" in hint


def test_publish_catalog_gh_missing_reports_partial_state(tmp_path):
    """`update` now shells out to `gh pr list` before branching, so a missing
    or unauthenticated gh surfaces one call earlier than it used to."""
    proj = _seed_project(tmp_path)

    with pytest.raises(CatalogUpdateFailed) as raised:
        publish_project(
            project_path=proj,
            client=_FailingCatalogClient(GhNotInstalled("gh not found")),
            dvc_ops=_FakeDvcOps(),
            git_ops=_FakeRegistryGitOps(),
        )

    assert raised.value.pushed is True
    assert "mintd publish 0.1.1" in (raised.value.recovery_hint or "")


def test_publish_pr_conflict_hint_does_not_advise_deleting_a_live_branch(tmp_path):
    """`PRConflictError` means the push SUCCEEDED and only `gh pr create` was
    refused. The rejected-push advice ("ask an admin to delete the branch")
    would close a live PR and discard what was just pushed."""
    proj = _seed_project(tmp_path)

    with pytest.raises(CatalogUpdateFailed) as raised:
        publish_project(
            project_path=proj,
            client=_FailingCatalogClient(
                PRConflictError(branch="update/x", existing_pr=42)
            ),
            dvc_ops=_FakeDvcOps(),
            git_ops=_FakeRegistryGitOps(),
        )

    hint = raised.value.recovery_hint or ""
    assert "gh pr list --head update/x" in hint
    assert "delete" not in hint
    assert "already has commits mintd does not have" not in hint


def test_publish_registry_branch_exists_hint_does_advise_merge_or_delete(tmp_path):
    """The mirror case: the push was rejected, so nothing of ours is on the
    branch and clearing it is the right remedy."""
    proj = _seed_project(tmp_path)

    with pytest.raises(CatalogUpdateFailed) as raised:
        publish_project(
            project_path=proj,
            client=_FailingCatalogClient(
                RegistryBranchExists(["git", "push"], "! [rejected] (fetch first)", "update/x")
            ),
            dvc_ops=_FakeDvcOps(),
            git_ops=_FakeRegistryGitOps(),
        )

    hint = raised.value.recovery_hint or ""
    assert "merge or delete it" in hint


# ---------------------------------------------------------------------------
# P2a (issue13) — the publish gate must use the client it already holds
#
# Both tests below override the autouse `mock_check_project`; without that they
# pass vacuously in either direction. Precedent: :330.
# ---------------------------------------------------------------------------


def _seed_enclave_consumer(tmp_path):
    """A project that imports one approved enclave product, committed."""
    proj = _seed_project(tmp_path)
    stage_enclave_manifest(proj)
    subprocess.run(["git", "add", "enclave_manifest.yaml"], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-m", "add enclave manifest"], cwd=proj, check=True)
    return proj


def test_prepare_publish_passes_the_catalog_client_to_check(tmp_path, monkeypatch):
    """A project with one approved product is publishable: the gate runs the
    real check_project with the client prepare_publish already requires."""
    from mintd.check import check_project as real_check_project
    from mintd.publish import prepare_publish

    monkeypatch.setattr("mintd.publish.check_project", real_check_project)
    proj = _seed_enclave_consumer(tmp_path)

    preview = prepare_publish(
        project_path=proj,
        version="0.1.1",
        dry_run=True,
        client=client_with_demo_map(),
        git_ops=_FakeRegistryGitOps(),
    )

    assert preview.new_version == "0.1.1"


def test_publish_full_flow_with_enclave_manifest_reaches_the_tag(tmp_path, monkeypatch):
    """The whole transaction, not just the gate: a real `git tag -a` lands."""
    from mintd.check import check_project as real_check_project
    from mintd.model import Metadata

    monkeypatch.setattr("mintd.publish.check_project", real_check_project)
    proj = _seed_enclave_consumer(tmp_path)
    client = client_with_demo_map()
    # Step 5 updates this project's own catalog entry; register it first.
    client.register(Metadata.from_json_file(proj / "metadata.json"))

    result = publish_project(
        project_path=proj,
        version="0.1.1",
        dry_run=False,
        client=client,
        dvc_ops=_FakeDvcOps(),
        git_ops=_FakeRegistryGitOps(),
    )

    assert result.tagged
    tags = subprocess.run(
        ["git", "tag", "-l"], cwd=proj, capture_output=True, text=True, check=True
    ).stdout.split()
    assert "v0.1.1" in tags


# ---------------------------------------------------------------------------
# issue28 — publish must stop eating keys the researcher authored
# ---------------------------------------------------------------------------
# The sub-models are extra="ignore", so a hand-added `ownership.slack` is gone
# by the time publish dumps the parsed model. Writing that dump back over the
# file made the loss durable. Every assertion here re-reads the file from disk:
# asserting on the returned model passes while the file is destroyed.


def _seed_project_with_strays(tmp_path: Path) -> Path:
    """A seeded project whose metadata.json carries three user-authored keys
    the model does not declare — one per block the scaffold generates, plus one
    inside an `outputs[]` entry (the case a local_diff replay would miss,
    because `_dict_diff` does not recurse into lists)."""
    proj = _seed_project(tmp_path)
    meta = json.loads((proj / "metadata.json").read_text(encoding="utf-8"))
    meta["ownership"]["slack"] = "#my-channel"
    meta["metadata"]["doi"] = "10.5281/zenodo.1234"
    meta["data_products"]["outputs"][0]["units"] = "USD"
    (proj / "metadata.json").write_text(json.dumps(meta, indent=2))
    subprocess.run(["git", "commit", "-am", "add my own notes"], cwd=proj, check=True)
    return proj


def _publish(proj: Path, version: str = "0.1.1", **kwargs):
    return publish_project(
        project_path=proj, version=version, dry_run=False,
        client=_FakeCatalogClient(), dvc_ops=_FakeDvcOps(),
        git_ops=_FakeRegistryGitOps(), **kwargs,
    )


def test_publish_preserves_user_authored_nested_fields(tmp_path, monkeypatch):
    """Runs the REAL check_project (overriding the autouse mock), so this also
    pins that a project carrying hand-added keys still clears the publish
    preflight — the gate has to let the write happen for the fix to matter."""
    from mintd.check import check_project as real_check_project
    proj = _seed_project_with_strays(tmp_path)
    monkeypatch.setattr("mintd.publish.check_project", real_check_project)

    _publish(proj)

    on_disk = json.loads((proj / "metadata.json").read_text(encoding="utf-8"))
    assert on_disk["ownership"]["slack"] == "#my-channel"
    assert on_disk["metadata"]["doi"] == "10.5281/zenodo.1234"
    assert on_disk["mint"]["version"] == "0.1.1"


def test_publish_preserves_keys_inside_output_entries(tmp_path):
    proj = _seed_project_with_strays(tmp_path)

    _publish(proj)

    entry = json.loads((proj / "metadata.json").read_text(encoding="utf-8"))["data_products"]["outputs"][0]
    assert entry["units"] == "USD"
    assert entry["last_published"], "publish still owns and stamps last_published"


@pytest.mark.parametrize("arm", ["diff_nonempty", "diff_empty"])
def test_publish_write_is_lossless(tmp_path, arm):
    """A real bump gains the bumped fields and loses nothing; a no-op publish
    does not touch the file at all. The diff_empty arm is the durable guard for
    the issue21 interaction: when the `last_updated` stamp becomes conditional,
    this still holds."""
    from datetime import datetime, timezone
    from mintd.metadata_migrate import _find_dropped_keys
    from mintd.publish import _apply_publish, prepare_publish

    pinned = datetime(2026, 5, 11, tzinfo=timezone.utc)
    proj = _seed_project_with_strays(tmp_path)
    if arm == "diff_empty":
        # Pre-stamp the file into exactly the state a 0.1.0 publish produces,
        # so nothing changes and step 1 never fires.
        meta = json.loads((proj / "metadata.json").read_text(encoding="utf-8"))
        meta["status"]["last_updated"] = pinned.isoformat()
        meta["status"]["last_published_version"] = "0.1.0"
        meta["data_products"]["outputs"][0]["last_published"] = pinned.isoformat()
        (proj / "metadata.json").write_text(json.dumps(meta, indent=2))
        subprocess.run(["git", "commit", "-am", "already published"], cwd=proj, check=True)

    before = (proj / "metadata.json").read_text(encoding="utf-8")
    preview = prepare_publish(
        project_path=proj,
        version="0.1.0" if arm == "diff_empty" else "0.1.1",
        dry_run=False, client=_FakeCatalogClient(),
        git_ops=_FakeRegistryGitOps(), now=pinned,
    )
    assert (preview.local_diff == []) is (arm == "diff_empty")

    _apply_publish(
        preview, project_path=proj, client=_FakeCatalogClient(),
        dvc_ops=_FakeDvcOps(), git_ops=_FakeRegistryGitOps(), message=None,
    )
    after = (proj / "metadata.json").read_text(encoding="utf-8")

    if arm == "diff_empty":
        assert after == before
    else:
        assert _find_dropped_keys(json.loads(before), json.loads(after)) == []
        assert json.loads(after)["mint"]["version"] == "0.1.1"


def test_publish_rollback_restores_the_users_nested_keys(tmp_path):
    """The new merge-then-write path must not break step 2's rollback."""
    proj = _seed_project_with_strays(tmp_path)
    before = (proj / "metadata.json").read_text(encoding="utf-8")
    dvc = _FakeDvcOps()
    dvc.push_raises = DvcPushError("dvc push exited 1")

    with pytest.raises(DvcPushFailed):
        publish_project(
            project_path=proj, version="0.1.1", dry_run=False,
            client=_FakeCatalogClient(), dvc_ops=dvc,
            git_ops=_FakeRegistryGitOps(),
        )

    assert (proj / "metadata.json").read_text(encoding="utf-8") == before
    assert json.loads(before)["ownership"]["slack"] == "#my-channel"


def test_publish_preview_lists_the_bumped_fields_but_not_the_stamps(tmp_path):
    """The preview shows what the user decided; it hides what publish stamps.

    `status.last_updated` differs on every single run, so listing it tells
    the reader nothing — and an empty `local_diff` is how the apply phase
    recognises an idempotent rerun, which the stamp alone used to defeat.
    """
    proj = _seed_project_with_strays(tmp_path)

    result = publish_project(
        project_path=proj, version="0.1.1", dry_run=True,
        client=_FakeCatalogClient(), dvc_ops=_FakeDvcOps(),
        git_ops=_FakeRegistryGitOps(),
    )

    paths = {c.field_path for c in result.diff}
    assert "mint.version" in paths
    assert "status.last_published_version" in paths
    assert "status.last_updated" not in paths


def test_publish_write_does_not_reshuffle_a_file_with_no_strays(tmp_path):
    """The overlay must be a no-op for everyone who never hand-edited anything:
    the plain model dump's bytes, same key order. Without this,
    modeled-but-absent keys (`storage`) migrate to the end of the file and every
    user's first publish after the change carries a spurious reordering. The
    trailing newline is the one intended difference — every other
    metadata.json writer already emits it (`_render.py`, `init.py`,
    `metadata_migrate.py`), so publish had been silently stripping it."""
    from mintd.model import Metadata

    proj = _seed_project(tmp_path)

    _publish(proj)

    on_disk = (proj / "metadata.json").read_text(encoding="utf-8")
    canonical = Metadata.from_json_file(proj / "metadata.json").model_dump_json(indent=2)
    assert on_disk == canonical + "\n"


def test_publish_maps_corrupt_metadata_between_preview_and_apply(tmp_path):
    """The confirm prompt is an unbounded window in which the file can be
    edited into invalid JSON. The overlay parses it, so that has to surface as
    a PublishError with a hint, not a raw JSONDecodeError traceback."""
    from mintd.publish import _apply_publish, prepare_publish

    proj = _seed_project_with_strays(tmp_path)
    preview = prepare_publish(
        project_path=proj, version="0.1.1", dry_run=False,
        client=_FakeCatalogClient(), git_ops=_FakeRegistryGitOps(),
    )
    (proj / "metadata.json").write_text("{ not json", encoding="utf-8")

    with pytest.raises(PublishError) as exc:
        _apply_publish(
            preview, project_path=proj, client=_FakeCatalogClient(),
            dvc_ops=_FakeDvcOps(), git_ops=_FakeRegistryGitOps(), message=None,
        )

    assert "no longer valid JSON" in str(exc.value)
    assert exc.value.recovery_hint
    assert not exc.value.pushed


def test_apply_publish_pushes_the_project_path_not_the_process_cwd(
    tmp_path, monkeypatch
):
    """`mintd publish --path ../proj` pushes ../proj's data, not this repo's.

    `publish.py`'s step 2 called a bare `dvc_ops.push()`, so dvc uploaded from
    whatever repo the process was standing in while the surrounding steps —
    the metadata write, the commit, the tag — all operated on `project_path`.
    Publishing a project by path from inside another DVC repo therefore pushed
    the wrong bytes and then tagged the right repo to say it had done so.
    """
    proj = _seed_project(tmp_path)
    dvc = _FakeDvcOps()
    monkeypatch.chdir(tmp_path)

    publish_project(
        project_path=proj,
        version="0.1.2",
        client=_FakeCatalogClient(),
        dvc_ops=dvc,
        git_ops=_FakeRegistryGitOps(),
    )

    assert [c.cwd for c in dvc.push_calls] == [proj]
    assert dvc.push_calls[0].cwd != Path.cwd()


def test_publish_refuses_when_the_catalog_is_unreachable(tmp_path):
    """`prepare_publish` fetches the catalog entry to build the preview diff.
    An offline or VPN-gated registry makes `CatalogCache.ensure_fresh` raise
    `GitOpError`, which `except (CatalogNotFound, AttributeError)` does not
    cover — so it left `main()` as a raw traceback for every project without
    an enclave manifest, i.e. the common case.

    Refusing (rather than degrading to `first_publish`) is deliberate: step 5
    refreshes the very same cache, so this run cannot succeed either way, and
    degrading would only move the failure to after `dvc push`, the bump commit
    and `git tag` — the tagged-but-unpublished state.

    Mutation: drop the `except GitOpError` arm in `prepare_publish` -> this
    reddens with the raw GitOpError.
    """
    proj = _seed_project(tmp_path)
    dvc = _FakeDvcOps()
    git = _FakeRegistryGitOps()

    class _UnreachableClient(_FakeCatalogClient):
        def fetch(self, name):
            raise GitOpError(
                ["git", "fetch"], "fatal: Could not resolve host: github.com"
            )

    with pytest.raises(PublishError) as excinfo:
        publish_project(
            project_path=proj,
            client=_UnreachableClient(),
            dvc_ops=dvc,
            git_ops=git,
        )

    # git's own words, not an asserted cause: a corrupt local cache fails here
    # identically to an unreachable remote.
    assert "Could not resolve host" in str(excinfo.value)
    assert "registry_url" in excinfo.value.recovery_hint
    # Nothing happened yet, and the error must say so.
    assert not excinfo.value.pushed
    assert not excinfo.value.tagged
    assert not excinfo.value.catalog_updated
    assert dvc.push_calls == []
    assert git.tag_calls == []


# ---------------------------------------------------------------------------
# Publishing to origin
#
# `publish` used to stop at a local `git tag`: the bump commit and the tag
# stayed on the publisher's machine while the catalog PR advertised the
# product to everyone. A consumer then ran `mintd data import <repo>
# --rev v0.1.1`, which resolves the rev against the *remote*, and got
# nothing. These tests pin the push.
# ---------------------------------------------------------------------------


def test_publish_pushes_the_tag_to_origin(tmp_path):
    proj = _seed_project(tmp_path)

    _publish(proj)

    assert "v0.1.1" in _origin_tags(proj)


def test_publish_pushes_the_bump_commit_to_origin(tmp_path):
    proj = _seed_project(tmp_path)

    _publish(proj)

    local = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=proj,
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    remote = subprocess.run(
        ["git", "rev-parse", "main"], cwd=_origin_of(proj),
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert local == remote, "the bump commit never reached origin"


def test_publish_does_not_update_the_catalog_when_the_push_fails(tmp_path):
    """Ordering matters: the catalog is the advertisement. If the repo push
    fails the product is unreachable, so the entry must not go out."""
    proj = _seed_project(tmp_path)
    git = _FakeRegistryGitOps()
    git.push_with_tag_raises = GitOpError(["git", "push"], "remote rejected")
    client = _FakeCatalogClient()

    with pytest.raises(ProjectPushFailed) as excinfo:
        publish_project(
            project_path=proj, version="0.1.1",
            client=client, dvc_ops=_FakeDvcOps(), git_ops=git,
        )

    assert client.updated == []
    assert excinfo.value.pushed is True
    assert excinfo.value.tagged is True
    assert excinfo.value.catalog_updated is False
    # A rebase leaves the local tag on the old commit, and a rerun would stop
    # on it as a collision: the hint has to say to delete it first.
    hint = excinfo.value.recovery_hint
    for step in ("`git pull --rebase`", "`git tag -d v0.1.1`", "`mintd publish 0.1.1`"):
        assert step in hint


def test_republish_at_the_same_version_is_idempotent(tmp_path):
    """A rerun after a catalog failure must not die on its own tag. The
    first run's tag is already at HEAD; that is success, not a collision."""
    proj = _seed_project(tmp_path)
    _publish(proj)

    result = _publish(proj)

    assert result.version == "0.1.1"
    assert result.tagged is True
    assert "v0.1.1" in _origin_tags(proj)


def test_republish_still_fails_when_the_tag_is_on_another_commit(tmp_path):
    """The idempotency window is narrow: same tag, same commit. A tag left
    on an unrelated commit is a real collision and must still stop."""
    proj = _seed_project(tmp_path)
    subprocess.run(["git", "tag", "-a", "v0.1.1", "-m", "by hand"], cwd=proj, check=True)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "moves HEAD past the tag"],
        cwd=proj, check=True,
    )

    with pytest.raises(TagFailed):
        _publish(proj)


def _commit_count(proj: Path) -> int:
    out = subprocess.run(["git", "log", "--oneline"], cwd=proj, check=True, capture_output=True, text=True).stdout
    return len(out.strip().splitlines())


# Publish takes the next version from this repo's own mint.version, so a clone
# behind the catalog would write its older state over the entry.

def _catalog_at(proj: Path, listed, *, extra_output: str | None = None):
    """A catalog whose entry for this repo lists `listed` as its last published
    version. "<missing>" drops the field (the shape of entries written before it
    existed), "<no-status>" the whole status block; None stores a null.
    `extra_output` adds an output this repo's metadata.json does not have."""
    from mintd.catalog import CatalogEntry
    from mintd.model import Metadata
    meta = Metadata.from_json_file(proj / "metadata.json")
    entry = meta.to_catalog_entry().model_dump()
    if listed == "<no-status>":
        del entry["status"]
    elif listed == "<missing>":
        del entry["status"]["last_published_version"]
    else:
        entry["status"]["last_published_version"] = listed
    if extra_output:
        entry["data_products"]["outputs"].append(
            {**entry["data_products"]["outputs"][0], "path": extra_output, "primary": False}
        )
    return _FakeCatalogClient(entries={meta.project.name: CatalogEntry.model_validate(entry)})


def _refused_without_writes(proj: Path, client, *, git=None, **kwargs) -> VersionNotIncreasing:
    """Publish must raise VersionNotIncreasing having written nothing anywhere."""
    before = (proj / "metadata.json").read_bytes()
    commits, tags = _commit_count(proj), _origin_tags(proj)
    dvc, git = _FakeDvcOps(), git or _FakeRegistryGitOps()
    with pytest.raises(VersionNotIncreasing) as excinfo:
        publish_project(project_path=proj, client=client, dvc_ops=dvc, git_ops=git, **kwargs)
    assert (proj / "metadata.json").read_bytes() == before
    assert (_commit_count(proj), _origin_tags(proj)) == (commits, tags)
    assert dvc.push_calls == []
    assert git.tag_calls == [] and git.push_with_tag_calls == []
    assert client.updated == []
    exc = excinfo.value
    assert not (exc.pushed or exc.tagged or exc.catalog_updated)
    return exc


@pytest.mark.parametrize(
    "version, dry_run, would_be",
    [
        (None, False, "0.1.1"), ("0.1.2", False, "0.1.2"), ("0.2.0", False, "0.2.0"),
        (None, True, "0.1.1"),
    ],
    ids=["implicit-bump", "explicit-version", "explicit-version-above-the-catalogs", "dry-run"],
)
def test_publish_refuses_when_the_catalog_is_ahead_of_the_repo(tmp_path, version, dry_run, would_be):
    """A clone at 0.1.0 whose catalog entry lists 0.1.3 (a release made from
    another clone) must not publish over it, whatever version it asks for:
    v0.2.0 would still replace the entry with this clone's older outputs.
    Deleting the guard lets the non-dry params publish and the dry-run param
    return a preview; comparing only the requested version lets 0.2.0 through."""
    proj = _seed_project(tmp_path)
    # Ahead in outputs too, as a release from another clone usually is.
    client = _catalog_at(proj, "0.1.3", extra_output="data/final/added-elsewhere.parquet")

    exc = _refused_without_writes(proj, client, version=version, dry_run=dry_run)

    assert "v0.1.0" in str(exc) and "v0.1.3" in str(exc) and f"v{would_be}" in str(exc)
    assert "git pull --tags" in exc.recovery_hint
    assert 'mint.version to "0.1.3"' in exc.recovery_hint
    assert "v0.1.4" in exc.recovery_hint


def test_publish_refuses_to_reuse_the_version_the_catalog_lists(tmp_path):
    """Same number, different content: the repo at 0.1.0 bumps to 0.1.1, which
    the catalog already lists. Refused as behind, not as a same-version rerun."""
    proj = _seed_project(tmp_path)
    client = _catalog_at(proj, "0.1.1")

    exc = _refused_without_writes(proj, client)

    assert "this repo is at v0.1.0" in str(exc) and "v0.1.1" in str(exc)
    assert "git pull --tags" in exc.recovery_hint


def test_publish_refuses_the_catalogs_version_without_its_release_tag(tmp_path):
    """metadata.json already saying 0.1.1 (nothing to commit) is not proof of
    the rerun: without tag v0.1.1 on HEAD this is a hand edit, not a release."""
    proj = _seed_project(tmp_path)
    meta = json.loads((proj / "metadata.json").read_text(encoding="utf-8"))
    meta["mint"]["version"] = "0.1.1"
    meta["status"]["last_published_version"] = "0.1.1"
    (proj / "metadata.json").write_text(json.dumps(meta))
    subprocess.run(["git", "commit", "-am", "set 0.1.1 by hand"], cwd=proj, check=True)
    client = _catalog_at(proj, "0.1.1")

    exc = _refused_without_writes(proj, client, version="0.1.1")

    assert "with no version" in exc.recovery_hint and "v0.1.2" in exc.recovery_hint


def test_publish_refuses_the_catalogs_version_while_there_is_something_to_commit(tmp_path):
    """mint.version at the listed 0.1.1 with tag v0.1.1 on HEAD, but
    metadata.json never recorded that release (last_published_version ''):
    publishing would commit, move HEAD off the tag and stop at step 4's
    TagFailed after dvc push. Dropping `not local_diff` lets it run."""
    proj = _seed_project(tmp_path)
    meta = json.loads((proj / "metadata.json").read_text(encoding="utf-8"))
    meta["mint"]["version"] = "0.1.1"
    (proj / "metadata.json").write_text(json.dumps(meta))
    subprocess.run(["git", "commit", "-am", "set 0.1.1 by hand"], cwd=proj, check=True)
    subprocess.run(["git", "tag", "-a", "v0.1.1", "-m", "by hand"], cwd=proj, check=True)
    client = _catalog_at(proj, "0.1.1")

    _refused_without_writes(proj, client, version="0.1.1")


def test_publish_refuses_when_the_release_tag_probe_fails(tmp_path, monkeypatch):
    """A rerun that cannot prove its tag is on HEAD fails closed, as a
    VersionNotIncreasing naming git's error rather than a raw GitOpError
    traceback or a claim that the repo is behind."""
    proj = _seed_project(tmp_path)
    _publish(proj)
    client = _catalog_at(proj, "0.1.1")
    git = _FakeRegistryGitOps()

    def boom(work_dir, name):
        raise GitOpError(["git", "tag", "--points-at", "HEAD"], "fatal: broken")

    monkeypatch.setattr(git, "tag_points_at_head", boom)

    exc = _refused_without_writes(proj, client, git=git, version="0.1.1")

    assert "could not be checked" in str(exc) and "fatal: broken" in str(exc)
    assert "mintd publish 0.1.1" in exc.recovery_hint


def test_republish_after_its_catalog_pr_merged_is_still_idempotent(tmp_path):
    """The documented `mintd publish <same version>` rerun, after the first
    run's catalog PR merged: nothing to commit, tag on HEAD, so it proceeds."""
    proj = _seed_project(tmp_path)
    _publish(proj)
    commits = _commit_count(proj)
    client = _catalog_at(proj, "0.1.1")

    result = publish_project(
        project_path=proj, version="0.1.1", client=client,
        dvc_ops=_FakeDvcOps(), git_ops=_FakeRegistryGitOps(),
    )

    assert result.version == "0.1.1" and result.tagged
    assert len(client.updated) == 1
    assert _commit_count(proj) == commits


@pytest.mark.parametrize(
    "listed",
    ["0.1.0", "", None, "latest", "<missing>", "<no-status>", "<no-entry>"],
    ids=[
        "catalog-at-the-repos-version", "registered-never-published", "null-field",
        "not-semver", "entry-without-the-field", "entry-without-status", "no-entry",
    ],
)
def test_publish_proceeds_when_the_catalog_is_behind_or_never_published(tmp_path, listed):
    proj = _seed_project(tmp_path)
    client = _FakeCatalogClient() if listed == "<no-entry>" else _catalog_at(proj, listed)

    result = publish_project(
        project_path=proj, client=client, dvc_ops=_FakeDvcOps(), git_ops=_FakeRegistryGitOps(),
    )

    assert result.version == "0.1.1"
    assert len(client.updated) == 1
    assert "v0.1.1" in _origin_tags(proj)


class TestDeliveryGate:
    """The module's autouse `mock_check_project` stubs the gate out of every
    test above. Overriding that fixture BY NAME at class scope puts the real
    `check_project` back for this class without a second patch site -- the
    substrate census pins `mintd.publish.check_project` at exactly its
    current count."""

    @pytest.fixture(autouse=True)
    def mock_check_project(self):
        yield

    def test_prepare_publish_is_blocked_by_an_untracked_output(self, tmp_path):
        """The free consequence of an error finding: `prepare_publish` raises
        before it touches git or the catalog, so a product that declares a
        path DVC tracks nowhere cannot be advertised.

        Mutation: severity "warning" in `_check_data_products_delivery` -> no
        raise, reddens.
        """
        proj = _seed_project(tmp_path)
        stage_dvc_project(proj)  # declares data/final/, tracks nothing

        with pytest.raises(PublishBlocked) as excinfo:
            prepare_publish(
                project_path=proj,
                version=None,
                dry_run=True,
                client=_FakeCatalogClient(),
                git_ops=_FakeRegistryGitOps(),
            )

        assert [f.kind for f in excinfo.value.findings] == ["data_products_output_untracked"]

    def test_prepare_publish_lets_an_unpinned_output_through_to_its_own_push(self, tmp_path):
        """A tracked output with no S3 version ID is what publish's own
        `dvc push` records and `commit_all` commits -- the ordinary state
        after `dvc repro` + commit. Refusing it here would break every release
        that ships new data; the post-push re-check below is where it is held.

        Mutation: drop the `kind != "data_products_output_unpinned"` exemption
        in `prepare_publish` -> PublishBlocked, reddens.
        """
        proj = _seed_project(tmp_path)
        stage_undeliverable_primary(proj)

        preview = prepare_publish(
            project_path=proj,
            version=None,
            dry_run=True,
            client=_FakeCatalogClient(),
            git_ops=_FakeRegistryGitOps(),
        )

        assert preview.new_version == "0.1.1"

    @pytest.fixture(autouse=True)
    def _s3_holds_what_the_pointers_say(self, tmp_path, monkeypatch):
        """publish HEADs every pin it pushes (see test_data_push.py for the
        check against moto); here S3 holds what the pointers record."""
        monkeypatch.setattr(
            "mintd._push_verify._create_s3_client",
            lambda cfg, profile, **_: S3HoldsWhatThePointersSay(tmp_path),
        )

    def test_publish_releases_an_output_its_own_push_pins(self, tmp_path):
        """The path the exemption and the re-check exist for: tracked but
        unpinned before the push, pinned by it, then committed and tagged with
        the rewritten pointer.

        Mutation: run the re-check BEFORE `dvc_ops.push` -> it sees the
        pre-push state and refuses a push that worked, reddens.
        """
        proj = _seed_project(tmp_path)
        stage_undeliverable_primary(proj)
        _cache_the_tree(proj)
        subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "declare and track"], cwd=proj, check=True)

        class _PushPinsTheOutput(_FakeDvcOps):
            def push(self, *, cwd, **kw):
                result = super().push(cwd=cwd, **kw)
                write_pointer(cwd, "data/final", files={"a.parquet": "v-1"})
                return result

        git = _FakeRegistryGitOps()

        result = publish_project(
            project_path=proj,
            version="0.1.1",
            client=_FakeCatalogClient(),
            dvc_ops=_PushPinsTheOutput(),
            git_ops=git,
        )

        assert result.tagged
        assert [t.name for t in git.tag_calls] == ["v0.1.1"]
        committed = subprocess.run(
            ["git", "show", "HEAD:data/final.dvc"], cwd=proj, check=True, capture_output=True, text=True
        ).stdout
        assert "version_id: v-1" in committed

    def test_publish_still_not_deliverable_names_the_field(self, tmp_path):
        """The check after the push said only "Field required" for a finding
        with no file. This push pins the output but leaves metadata.json
        without an output's description, which only that check sees.

        Mutation: `publish.py` joining the messages alone again -> red.
        """
        proj = _seed_project(tmp_path)
        stage_undeliverable_primary(proj)
        _cache_the_tree(proj)
        subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "declare and track"], cwd=proj, check=True)

        class _PushDropsADescription(_FakeDvcOps):
            def push(self, *, cwd, **kw):
                result = super().push(cwd=cwd, **kw)
                write_pointer(cwd, "data/final", files={"a.parquet": "v-1"})
                meta = json.loads((cwd / "metadata.json").read_text(encoding="utf-8"))
                del meta["data_products"]["outputs"][0]["description"]
                (cwd / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
                return result

        with pytest.raises(DvcPushFailed) as excinfo:
            publish_project(
                project_path=proj,
                version="0.1.1",
                client=_FakeCatalogClient(),
                dvc_ops=_PushDropsADescription(),
                git_ops=_FakeRegistryGitOps(),
            )

        assert "still not deliverable" in str(excinfo.value)
        assert "data_products.outputs[0].description: Field required" in str(excinfo.value)

    def test_publish_releases_past_an_untracked_pointer_gitignore_excludes(self, tmp_path):
        """A stray `.dvc` file in a folder `.gitignore` excludes, never
        committed and with its data nowhere, is one DVC never reads: publish
        tags as if it weren't there.

        Mutation: drop the .gitignore filter in `discover_all_outs` -> the
        stray pointer is in push scope, gets re-pinned and joins the files the
        check judged, and publish refuses to tag a release commit that doesn't
        hold it, reddens.
        """
        proj = _seed_project(tmp_path)
        stage_undeliverable_primary(proj)
        _cache_the_tree(proj)
        (proj / "ext" / "partner").mkdir(parents=True)
        (proj / "ext" / ".gitignore").write_text("partner\n")
        (proj / "ext" / "partner" / "external.dvc").write_text(
            "outs:\n- md5: " + "f" * 32 + "\n  size: 1\n  hash: md5\n  path: external.csv\n"
        )
        subprocess.run(["git", "add", "-A"], cwd=proj, check=True)  # takes the .gitignore, not the ignored pointer
        subprocess.run(["git", "commit", "-q", "-m", "declare and track"], cwd=proj, check=True)

        class _PushPinsTheOutput(_FakeDvcOps):
            def push(self, *, cwd, **kw):
                result = super().push(cwd=cwd, **kw)
                write_pointer(cwd, "data/final", files={"a.parquet": "v-1"})
                return result

        result = publish_project(
            project_path=proj,
            version="0.1.1",
            client=_FakeCatalogClient(),
            dvc_ops=_PushPinsTheOutput(),
            git_ops=_FakeRegistryGitOps(),
        )

        assert result.tagged

    def test_publish_refuses_a_push_that_pinned_nothing(self, tmp_path, monkeypatch):
        """The push is what pins outputs on a version-aware remote. When it
        reports success and the lock still carries no version ID (the fake
        push writes nothing, like a push that silently moved nothing), publish
        must stop before commit, tag or catalog: metadata rolled back, no tag.

        The check after the push (the one `data push` runs) catches it: the
        files have no version ID.

        Mutation: drop the post-push check in `_apply_publish` -> the offline
        re-check still refuses, with its own message, reddens.
        """
        from botocore.exceptions import ClientError

        class _NothingOnS3Yet:  # so the repair has nothing to re-attach
            def head_object(self, **_kw):
                raise ClientError({"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")

        monkeypatch.setattr("mintd._push_verify._create_s3_client", lambda cfg, profile, **_: _NothingOnS3Yet())
        proj = _seed_project(tmp_path)
        stage_undeliverable_primary(proj)
        _cache_the_tree(proj)
        subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "declare and track"], cwd=proj, check=True)
        dvc, git = _FakeDvcOps(), _FakeRegistryGitOps()

        with pytest.raises(DvcPushFailed) as excinfo:
            publish_project(
                project_path=proj,
                version="0.1.1",
                client=_FakeCatalogClient(),
                dvc_ops=dvc,
                git_ops=git,
            )

        assert "the push isn't verified" in str(excinfo.value)
        assert "no S3 version ID recorded: data/final/a.parquet" in str(excinfo.value)
        assert "nothing was committed, tagged or advertised" in excinfo.value.recovery_hint
        assert len(dvc.push_calls) == 1
        assert git.tag_calls == []
        assert "0.1.0" in (proj / "metadata.json").read_text(encoding="utf-8")
        assert _commit_count(proj) == 2  # initial + "declare and track": nothing committed by publish

    def test_publish_refuses_when_the_push_reveals_a_subpath_the_manifest_lacks(self, tmp_path):
        """A verdict can CHANGE across the push: a declared subpath under a
        legacy unpinned `.dir` out reads as unpinned before the push (and is
        exempted), and a version-aware push writes the pointer back as a
        files-format manifest -- which may not hold that subpath. The
        post-push gate must block on whatever is wrong then, not only on the
        kind it exempted.

        Mutation: filter the post-push re-check to the unpinned kind -> the
        release is tagged with an undeliverable row, reddens.
        """
        proj = _seed_project(tmp_path)
        stage_dvc_project(proj, declared=("data/final/", "data/final/summary.csv"))
        write_pointer(proj, "data/final", is_dir=True, version_id=None)
        _cache_the_tree(proj)
        subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "declare and track"], cwd=proj, check=True)

        class _PushWritesTheManifestBack(_FakeDvcOps):
            def push(self, *, cwd, **kw):
                result = super().push(cwd=cwd, **kw)
                write_pointer(cwd, "data/final", files={"a.parquet": "v-1"})  # summary.csv is not in it
                return result

        dvc, git = _PushWritesTheManifestBack(), _FakeRegistryGitOps()

        with pytest.raises(DvcPushFailed) as excinfo:
            publish_project(
                project_path=proj,
                version="0.1.1",
                client=_FakeCatalogClient(),
                dvc_ops=dvc,
                git_ops=git,
            )

        assert "data/final/summary.csv" in str(excinfo.value)
        # The push rewrote data/final.dvc with fresh S3 version IDs; the hint
        # must say to keep it, not leave a stash or checkout to discard them.
        assert "keep them and commit them with your fix" in excinfo.value.recovery_hint
        assert git.tag_calls == []
        assert _commit_count(proj) == 2


def _cache_the_tree(proj: Path) -> None:
    """The directory tree `dvc add` saved in the cache, which a push uploads
    from; rewrites `data/final.dvc` to name it."""
    tree = ensure_dir_manifest(proj / ".dvc" / "cache", [DvcFileEntry(MD5, "a.parquet")])
    write_pointer(proj, "data/final", is_dir=True, md5=tree.removesuffix(".dir"), version_id=None)


# --- publish runs the same repair and check as data push (moto) --------------


def _publish_on_moto(tmp_path: Path, s3, *, cloud: dict | None, cache: bool) -> Path:
    """A project declaring data/final/, whose `data/final/x.csv` is tracked by
    a `.dvc` pointer with real hashes, committed."""
    import hashlib

    import yaml

    from mintd._dvc_state import cache_path_for

    proj = _seed_project(tmp_path)
    stage_dvc_project(proj)
    data = b"x\n"
    md5 = hashlib.md5(data).hexdigest()
    (proj / "data" / "final").mkdir(parents=True)
    (proj / "data" / "final" / "x.csv").write_bytes(data)
    (proj / ".gitignore").write_text("/data/final/x.csv\n/.dvc/cache/\n")
    if cache:
        obj = cache_path_for(proj / ".dvc" / "cache", md5)
        obj.parent.mkdir(parents=True)
        obj.write_bytes(data)
    rec: dict = {"md5": md5, "size": len(data), "hash": "md5", "path": "x.csv"}
    if cloud is not None:
        rec["cloud"] = cloud
    (proj / "data" / "final" / "x.csv.dvc").write_text(yaml.safe_dump({"outs": [rec]}, sort_keys=False))
    subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "track"], cwd=proj, check=True)
    return proj


def test_publish_after_dvc_commit_f_reattaches_the_ids_with_no_upload(tmp_path, s3_versioned, monkeypatch):
    s3, bucket = s3_versioned
    monkeypatch.setattr("mintd._push_verify._create_s3_client", lambda cfg, profile, **_: s3)
    v = s3.put_object(Bucket=bucket, Key="lab/p/data/final/x.csv", Body=b"x\n")["VersionId"]
    proj = _publish_on_moto(tmp_path, s3, cloud=None, cache=True)  # as `dvc commit -f` leaves it
    puts: list[str] = []
    s3.meta.events.register("before-send.s3.PutObject", lambda request, **_: puts.append(request.url))
    git = _FakeRegistryGitOps()

    result = publish_project(project_path=proj, version="0.1.1", client=_FakeCatalogClient(),
                             dvc_ops=_FakeDvcOps(), git_ops=git)

    assert result.tagged and puts == []
    committed = subprocess.run(["git", "show", "HEAD:data/final/x.csv.dvc"], cwd=proj, check=True,
                               capture_output=True, text=True).stdout
    assert f"version_id: {v}" in committed


def test_publish_rerun_at_the_same_version_commits_the_reattached_pointers(tmp_path, s3_versioned, monkeypatch):
    """`mintd publish 0.1.0` again after `dvc commit -f`: metadata.json has
    nothing to change, but the tag must carry the IDs the repair put back."""
    from datetime import datetime, timezone

    from mintd.publish import _apply_publish, prepare_publish

    s3, bucket = s3_versioned
    monkeypatch.setattr("mintd._push_verify._create_s3_client", lambda cfg, profile, **_: s3)
    v = s3.put_object(Bucket=bucket, Key="lab/p/data/final/x.csv", Body=b"x\n")["VersionId"]
    proj = _publish_on_moto(tmp_path, s3, cloud=None, cache=True)
    pinned = datetime(2026, 5, 11, tzinfo=timezone.utc)
    meta = json.loads((proj / "metadata.json").read_text(encoding="utf-8"))
    meta["status"]["last_updated"] = pinned.isoformat()
    meta["status"]["last_published_version"] = "0.1.0"
    meta["data_products"]["outputs"][0]["last_published"] = pinned.isoformat()
    (proj / "metadata.json").write_text(json.dumps(meta, indent=2))
    subprocess.run(["git", "commit", "-q", "-am", "already published"], cwd=proj, check=True)
    preview = prepare_publish(project_path=proj, version="0.1.0", dry_run=False, client=_FakeCatalogClient(),
                              git_ops=_FakeRegistryGitOps(), now=pinned)
    assert preview.local_diff == []

    result = _apply_publish(preview, project_path=proj, client=_FakeCatalogClient(), dvc_ops=_FakeDvcOps(),
                            git_ops=_FakeRegistryGitOps(), message=None)

    assert result.tagged
    committed = subprocess.run(["git", "show", "HEAD:data/final/x.csv.dvc"], cwd=proj, check=True,
                               capture_output=True, text=True).stdout
    assert f"version_id: {v}" in committed


@pytest.mark.parametrize("error, raised", [
    (DvcPushError("dvc push exited 1"), DvcPushFailed),
    (KeyboardInterrupt(), KeyboardInterrupt),
    (WallTimeoutExceeded(1.0), WallTimeoutExceeded),
], ids=["fails", "ctrl-c", "times-out"])
def test_publish_after_a_failed_push_leaves_a_clean_tree_to_rerun(tmp_path, s3_versioned, monkeypatch, error, raised):
    """The repair re-attached an ID and DVC cut the pointer short before the
    push failed, was interrupted or timed out. The pointer goes back as it was,
    and metadata.json is rolled back, so the tree is clean and `mintd publish`
    can simply run again.
    Mutations: drop `uploading` in `_apply_publish` -> the cut pointer stays,
    red; drop the push's `except BaseException` -> metadata.json keeps 0.1.1
    on Ctrl-C and timeout, red."""
    s3, bucket = s3_versioned
    monkeypatch.setattr("mintd._push_verify._create_s3_client", lambda cfg, profile, **_: s3)
    s3.put_object(Bucket=bucket, Key="lab/p/data/final/x.csv", Body=b"x\n")
    proj = _publish_on_moto(tmp_path, s3, cloud=None, cache=True)
    pointer = proj / "data" / "final" / "x.csv.dvc"
    before = pointer.read_bytes()
    dvc = _FakeDvcOps()

    def dvc_cuts_it_short(cwd, targets):
        assert pointer.read_bytes() != before  # the repair wrote
        pointer.write_bytes(pointer.read_bytes()[:20])
        raise error

    dvc.on_push = dvc_cuts_it_short
    with pytest.raises(raised) as excinfo:
        publish_project(project_path=proj, version="0.1.1", client=_FakeCatalogClient(), dvc_ops=dvc,
                        git_ops=_FakeRegistryGitOps())
    if raised is DvcPushFailed:
        assert excinfo.value.recovery_hint == (
            "metadata.json was rolled back; fix the DVC remote and rerun `mintd publish`.")
    assert pointer.read_bytes() == before
    status = subprocess.run(["git", "status", "--porcelain"], cwd=proj, check=True, capture_output=True, text=True)
    assert status.stdout == ""


def test_publish_rolls_metadata_back_even_when_a_pointer_cant_be_put_back(tmp_path, s3_versioned, monkeypatch):
    """The push fails, DVC has cut three pointer files short, and both .dvc
    files can't be written back. metadata.json is rolled back all the same, so
    no version bump is left for a release that never pushed; dvc.lock is still
    put back; and the error is the first write's own, noting both files.
    Mutations: the metadata rollback after the put-back -> metadata.json keeps
    0.1.1, red; the put-back stops at the first failure -> dvc.lock stays cut, red;
    no note -> red; `raise first from None` -> the push failure leaves the traceback, red."""
    s3, bucket = s3_versioned
    monkeypatch.setattr("mintd._push_verify._create_s3_client", lambda cfg, profile, **_: s3)
    s3.put_object(Bucket=bucket, Key="lab/p/data/final/x.csv", Body=b"x\n")
    proj = _publish_on_moto(tmp_path, s3, cloud=None, cache=True)
    lock = proj / "dvc.lock"
    lock.write_text("schema: '2.0'\nstages:\n  build:\n    cmd: python build.py\n    deps:\n    - path: build.py\n"
                    "      hash: md5\n      md5: 0123456789abcdef0123456789abcdef\n      size: 10\n")
    subprocess.run(["git", "add", "dvc.lock"], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "lock"], cwd=proj, check=True)
    metadata, locked = (proj / "metadata.json").read_bytes(), lock.read_bytes()
    pointer = proj / "data" / "final" / "x.csv.dvc"
    other = proj / "data" / "y.csv.dvc"
    s3.put_object(Bucket=bucket, Key="lab/p/data/y.csv", Body=b"y\n")  # re-attached, as x is
    other.write_text("outs:\n- md5: 009520053b00386d1173f3988c55d192\n  size: 2\n  hash: md5\n  path: y.csv\n")
    subprocess.run(["git", "add", "data/y.csv.dvc"], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "another pointer"], cwd=proj, check=True)
    real_replace = os.replace
    armed: list[bool] = []

    def locked_pointers(src, dst):
        if armed and str(dst).endswith(".dvc"):
            raise PermissionError(13, "locked", str(dst))
        real_replace(src, dst)

    def dvc_fails(cwd, targets):
        for f in (pointer, other, lock):
            f.write_bytes(f.read_bytes()[:20])
        armed.append(True)
        raise DvcPushError("dvc push exited 1")

    monkeypatch.setattr("mintd._atomic.os.replace", locked_pointers)
    dvc = _FakeDvcOps()
    dvc.on_push = dvc_fails
    with pytest.raises(PermissionError) as excinfo:
        publish_project(project_path=proj, version="0.1.1", client=_FakeCatalogClient(), dvc_ops=dvc,
                        git_ops=_FakeRegistryGitOps())
    assert excinfo.value.filename.endswith("x.csv.dvc")
    # The push failure stays in the traceback above the write's error.
    assert isinstance(excinfo.value.__context__, DvcPushFailed) and not excinfo.value.__suppress_context__
    assert excinfo.value.__notes__ == [
        "pointer files not put back as they were: data/final/x.csv.dvc, data/y.csv.dvc"
    ]
    assert (proj / "metadata.json").read_bytes() == metadata
    assert lock.read_bytes() == locked


@pytest.mark.parametrize(("local", "refusal"), [
    pytest.param('[\'remote "storage"\']\n    endpointurl = http://elsewhere\n', "config.local overrides storage's endpointurl",
                 id="a-location-override"),
    pytest.param("[core\n", "can't read .*config.local", id="a-config-local-dvc-cannot-read"),
])
def test_publish_refuses_a_location_config_local_redirects_before_any_push(
    tmp_path, s3_versioned, monkeypatch, local, refusal,
):
    """Mutation that must redden the second case: check config.local outside the rollback again."""
    s3, bucket = s3_versioned
    monkeypatch.setattr("mintd._push_verify._create_s3_client", lambda cfg, profile, **_: s3)
    s3.put_object(Bucket=bucket, Key="lab/p/data/final/x.csv", Body=b"x\n")
    proj = _publish_on_moto(tmp_path, s3, cloud=None, cache=True)
    (proj / ".dvc" / ".gitignore").write_text("/config.local\n")  # as `dvc init` writes it
    subprocess.run(["git", "add", ".dvc/.gitignore"], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "ignore config.local"], cwd=proj, check=True)
    (proj / ".dvc" / "config.local").write_text(local)
    dvc, git = _FakeDvcOps(), _FakeRegistryGitOps()
    with pytest.raises(DvcPushFailed, match=refusal) as excinfo:
        publish_project(project_path=proj, version="0.1.1", client=_FakeCatalogClient(), dvc_ops=dvc, git_ops=git)
    assert "rolled back" in excinfo.value.recovery_hint
    assert dvc.push_calls == [] and git.tag_calls == []
    assert "0.1.0" in (proj / "metadata.json").read_text(encoding="utf-8")


def test_publish_with_a_moved_remote_and_no_cache_is_refused_and_rolled_back(tmp_path, s3_versioned, monkeypatch):
    s3, bucket = s3_versioned
    monkeypatch.setattr("mintd._push_verify._create_s3_client", lambda cfg, profile, **_: s3)
    old = s3.put_object(Bucket=bucket, Key="old/data/final/x.csv", Body=b"x\n")["VersionId"]
    proj = _publish_on_moto(tmp_path, s3, cloud={"storage": {"etag": "e", "version_id": old}}, cache=False)
    dvc, git = _FakeDvcOps(), _FakeRegistryGitOps()

    with pytest.raises(DvcPushFailed) as excinfo:
        publish_project(project_path=proj, version="0.1.1", client=_FakeCatalogClient(), dvc_ops=dvc, git_ops=git)

    assert "not provably on S3" in str(excinfo.value) and "data/final/x.csv" in str(excinfo.value)
    assert "rolled back" in excinfo.value.recovery_hint
    assert dvc.push_calls == [] and git.tag_calls == []
    assert "0.1.0" in (proj / "metadata.json").read_text(encoding="utf-8")


def test_publish_refuses_a_pointer_rewritten_after_the_check(tmp_path, s3_versioned, monkeypatch):
    import yaml

    s3, bucket = s3_versioned
    monkeypatch.setattr("mintd._push_verify._create_s3_client", lambda cfg, profile, **_: s3)
    s3.put_object(Bucket=bucket, Key="lab/p/data/final/x.csv", Body=b"other bytes")
    proj = _publish_on_moto(tmp_path, s3, cloud=None, cache=True)
    pointer = proj / "data" / "final" / "x.csv.dvc"

    class _Uploads(_FakeDvcOps):
        def push(self, *, cwd, **kw):
            result = super().push(cwd=cwd, **kw)
            put = s3.put_object(Bucket=bucket, Key="lab/p/data/final/x.csv", Body=b"x\n")
            doc = yaml.safe_load(pointer.read_text())
            doc["outs"][0]["cloud"] = {"storage": {"etag": put["ETag"].strip('"'), "version_id": put["VersionId"]}}
            pointer.write_text(yaml.safe_dump(doc, sort_keys=False))
            armed["on"] = True
            return result

    armed = {"on": False}

    def rewrite_during_check(request, **_):
        if armed["on"] and "versionId=" in request.url:
            armed["on"] = False
            with open(pointer, "a") as f:
                f.write("# edited mid-check\n")

    s3.meta.events.register_first("before-send.s3.HeadObject", rewrite_during_check)
    git = _FakeRegistryGitOps()
    with pytest.raises(DvcPushFailed, match="changed after the push was checked"):
        publish_project(project_path=proj, version="0.1.1", client=_FakeCatalogClient(), dvc_ops=_Uploads(), git_ops=git)
    assert git.tag_calls == []
    assert "0.1.0" in (proj / "metadata.json").read_text(encoding="utf-8")


def test_publish_refuses_to_tag_a_commit_a_hook_added_dvc_config_to(tmp_path, s3_versioned, monkeypatch):
    """The pointers are as judged, but the commit also changes .dvc/config:
    importers would resolve the pins somewhere the check never looked."""
    from mintd.publish import PublishError

    s3, bucket = s3_versioned
    monkeypatch.setattr("mintd._push_verify._create_s3_client", lambda cfg, profile, **_: s3)
    s3.put_object(Bucket=bucket, Key="lab/p/data/final/x.csv", Body=b"x\n")
    proj = _publish_on_moto(tmp_path, s3, cloud=None, cache=True)
    hook = proj / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nprintf '    url = s3://elsewhere/unverified/\\n' >> .dvc/config && git add .dvc/config\n")
    hook.chmod(0o755)
    git = _FakeRegistryGitOps()
    with pytest.raises(PublishError, match=r"doesn't hold exactly the pointer files the check judged: \.dvc/config"):
        publish_project(project_path=proj, version="0.1.1", client=_FakeCatalogClient(), dvc_ops=_FakeDvcOps(), git_ops=git)
    assert git.tag_calls == []


def test_publish_refuses_to_tag_a_commit_a_hook_rewrote(tmp_path, s3_versioned, monkeypatch):
    from mintd.publish import PublishError

    s3, bucket = s3_versioned
    monkeypatch.setattr("mintd._push_verify._create_s3_client", lambda cfg, profile, **_: s3)
    s3.put_object(Bucket=bucket, Key="lab/p/data/final/x.csv", Body=b"x\n")
    proj = _publish_on_moto(tmp_path, s3, cloud=None, cache=True)
    hook = proj / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nprintf '# hook\\n' >> data/final/x.csv.dvc && git add data/final/x.csv.dvc\n")
    hook.chmod(0o755)
    git = _FakeRegistryGitOps()
    with pytest.raises(PublishError, match="doesn't hold exactly the pointer files the check judged"):
        publish_project(project_path=proj, version="0.1.1", client=_FakeCatalogClient(), dvc_ops=_FakeDvcOps(), git_ops=git)
    assert git.tag_calls == []
