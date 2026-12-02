"""Tests for `CatalogClient` — parameterized across both implementations.

Every test runs against `InMemoryCatalogClient` and `GitCatalogClient`. The
git-backed client uses a `_FakeRegistryGitOps` that does real local git but
stubs `gh` (auto-merging PRs to main so read-after-write semantics hold in
tests). This is the slice-3 retro's binding question: does the
`CatalogClient` Protocol seam hold up across the two implementations?
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

import pytest

from mintd.catalog import (
    CatalogAlreadyExists,
    CatalogClient,
    CatalogFilter,
    CatalogNotFound,
    GitCatalogClient,
    InMemoryCatalogClient,
    RegisterResult,
)
from mintd._registry_git_ops import GhAuthError, GhNotInstalled, GitOpError, PRConflictError
from mintd.model import Metadata

from tests._fakes.registry_git_ops import _FakeRegistryGitOps
from tests._harness.git import _git


FIXTURES = Path(__file__).parent / "fixtures"
MINIMAL = FIXTURES / "metadata_v2_minimal.json"


def _load_metadata(
    name: str = "test_project",
    mutate: Callable[[dict[str, Any]], None] | None = None,
) -> Metadata:
    """Load the minimal fixture as a Metadata instance, optionally renaming
    project.name and mutating the dict before validation.
    """
    data = json.loads(MINIMAL.read_text(encoding="utf-8"))
    data["project"]["name"] = name
    if mutate is not None:
        mutate(data)
    return Metadata.model_validate(data)


# ---------------------------------------------------------------------------
# Parameterized client fixture
# ---------------------------------------------------------------------------


@pytest.fixture(params=["in_memory", "git"])
def client(request, tmp_path: Path, remote_registry_empty: Path) -> CatalogClient:
    if request.param == "in_memory":
        return InMemoryCatalogClient()
    return GitCatalogClient(
        registry_repo_url=str(remote_registry_empty),
        work_dir=tmp_path / "cache",
        git_ops=_FakeRegistryGitOps(),
    )


# ---------------------------------------------------------------------------
# register
# ---------------------------------------------------------------------------


def test_register_stores_entry(client: CatalogClient) -> None:
    """register(metadata) on a fresh client stores the entry and makes it
    fetchable. Both implementations return the same projected entry."""
    m = _load_metadata(name="data_alpha")
    result = client.register(m)
    assert isinstance(result, RegisterResult)
    assert result.name == "data_alpha"
    assert result.dry_run is False

    fetched = client.fetch("data_alpha")
    expected = m.to_catalog_entry().model_dump()
    # Normalize through json so datetime vs iso-string differences (yaml
    # round-trip vs in-memory) don't matter.
    assert _round(fetched.model_dump()) == _round(expected)


def test_register_duplicate_raises(client: CatalogClient) -> None:
    """A second register() with the same project.name raises."""
    client.register(_load_metadata(name="dup"))
    with pytest.raises(CatalogAlreadyExists):
        client.register(_load_metadata(name="dup"))


def test_register_dry_run_does_not_mutate(client: CatalogClient) -> None:
    """register(dry_run=True) returns RegisterResult(dry_run=True) without
    persisting the entry. Subsequent fetch raises CatalogNotFound."""
    result = client.register(_load_metadata(name="ghost"), dry_run=True)
    assert result.dry_run is True
    assert result.name == "ghost"
    with pytest.raises(CatalogNotFound):
        client.fetch("ghost")


# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------


def test_fetch_missing_raises_not_found(client: CatalogClient) -> None:
    with pytest.raises(CatalogNotFound):
        client.fetch("nonexistent")


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def test_list_empty_returns_empty(client: CatalogClient) -> None:
    assert client.list() == []


def test_list_returns_all_registered(client: CatalogClient) -> None:
    client.register(_load_metadata(name="a"))
    client.register(_load_metadata(name="b"))
    client.register(_load_metadata(name="c"))
    assert len(client.list()) == 3


def test_list_filter_by_project_type(client: CatalogClient) -> None:
    def set_type(t: str) -> Callable[[dict[str, Any]], None]:
        def _m(data: dict[str, Any]) -> None:
            data["project"]["type"] = t
        return _m

    client.register(_load_metadata(name="d1", mutate=set_type("data")))
    client.register(_load_metadata(name="d2", mutate=set_type("data")))
    client.register(_load_metadata(name="c1", mutate=set_type("code")))

    entries = client.list(filter=CatalogFilter(project_type="data"))
    assert len(entries) == 2
    for e in entries:
        assert e.model_dump()["project"]["type"] == "data"


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def test_status_not_found_on_unknown(client: CatalogClient) -> None:
    status = client.status("unknown")
    assert status.state == "not_found"
    assert status.pr_number is None


def test_status_registered_after_register(client: CatalogClient) -> None:
    """After register() succeeds, status() returns 'registered'.

    For InMemoryCatalogClient this is trivially true.
    For GitCatalogClient this works because the fake auto-merges the PR,
    so the entry lands on main and the cache picks it up on the next
    ensure_fresh.
    """
    client.register(_load_metadata(name="now_registered"))
    status = client.status("now_registered")
    assert status.state == "registered"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _round(obj: Any) -> Any:
    """Normalize through json so datetime vs iso-string round-trips match."""
    return json.loads(json.dumps(obj, default=str))


# ---------------------------------------------------------------------------
# Slice 12 — CatalogEntry display shortcuts
# ---------------------------------------------------------------------------


def test_catalog_entry_name_property(client: CatalogClient) -> None:
    client.register(_load_metadata(name="demo-map"))
    entry = client.fetch("demo-map")
    assert entry.name == "demo-map"


def test_catalog_entry_project_type_property(client: CatalogClient) -> None:
    client.register(_load_metadata(name="demo-map"))
    entry = client.fetch("demo-map")
    # Fixture default project.type is "data".
    assert entry.project_type == "data"


def test_catalog_entry_description_property(client: CatalogClient) -> None:
    def set_desc(d: dict[str, Any]) -> None:
        d["metadata"]["description"] = "a useful project"

    client.register(_load_metadata(name="demo-map", mutate=set_desc))
    entry = client.fetch("demo-map")
    assert entry.description == "a useful project"


def test_catalog_entry_repo_url_property(client: CatalogClient) -> None:
    def set_url(d: dict[str, Any]) -> None:
        d["repository"]["github_url"] = "https://github.com/example-org/demo-map"

    client.register(_load_metadata(name="demo-map", mutate=set_url))
    entry = client.fetch("demo-map")
    assert entry.repo_url == "https://github.com/example-org/demo-map"


# ---------------------------------------------------------------------------
# Slice 36 — Pattern C: phase relabeling via reporter.update_status
# ---------------------------------------------------------------------------


class _RecordingReporter:
    """Minimal stub recording every update_status call. Doesn't render
    anything; just appends labels to .labels in order."""

    def __init__(self) -> None:
        self.labels: list[str] = []

    def update_status(self, msg: str) -> None:
        self.labels.append(msg)


def test_catalog_register_updates_status_between_phases(
    tmp_path: Path, remote_registry_empty: Path,
) -> None:
    git_client = GitCatalogClient(
        registry_repo_url=str(remote_registry_empty),
        work_dir=tmp_path / "cache",
        git_ops=_FakeRegistryGitOps(),
    )
    rep = _RecordingReporter()
    git_client.register(_load_metadata(name="proj"), reporter=rep)  # type: ignore[arg-type]
    assert rep.labels == [
        "Writing catalog entry...",
        "Committing to registry...",
        "Pushing to registry...",
        "Opening PR...",
    ]


# ---------------------------------------------------------------------------
# A registration whose PR gh couldn't open
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("gh_fails, kept", [
    (GhNotInstalled("No such file or directory: 'gh'"), False),
    (GhAuthError("gh: not logged in"), False),
    (PRConflictError("register/proj", 7), True),
    (GitOpError(["gh", "pr", "create"], "could not parse PR number from: https://example.invalid/pull/x"), True),
], ids=["no-gh", "signed-out", "pr-exists", "pr-number-unreadable"])
def test_register_takes_its_branch_back_only_when_gh_opened_no_pr(
    tmp_path: Path, remote_registry_empty: Path, gh_fails: Exception, kept: bool,
) -> None:
    """The branch is pushed before gh runs. Missing or signed out, gh opened no PR, and the branch left on the
    registry refuses the rerun the error's hint asks for. Any other gh failure may follow a PR that names it, so it
    stays. Mutations: keep the branch -> "no-gh" and "signed-out" red; take it back on any gh error -> "pr-exists"
    and "pr-number-unreadable" red."""

    class _NoGh(_FakeRegistryGitOps):
        def open_pr(self, repo_dir: Path, **kw: Any) -> int:
            raise gh_fails

    def register(git_ops: _FakeRegistryGitOps) -> RegisterResult:
        client = GitCatalogClient(registry_repo_url=str(remote_registry_empty), work_dir=tmp_path / "cache",
                                  git_ops=git_ops)
        return client.register(_load_metadata(name="proj"))

    with pytest.raises(type(gh_fails)):
        register(_NoGh())
    assert (_git(["ls-remote", str(remote_registry_empty), "refs/heads/register/proj"]) != "") is kept
    if not kept:
        assert register(_FakeRegistryGitOps()).pr_number is not None
