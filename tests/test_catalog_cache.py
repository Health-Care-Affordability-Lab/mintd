"""Tests for the local registry clone cache.

Uses real local git for the "remote" (a bare repo in tmp_path) and exercises
clone / fetch / read / write / list against it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from mintd._catalog_cache import CatalogCache
from mintd._catalog_serializer import deserialize, serialize
from mintd.catalog import CatalogFilter
from mintd.model import Metadata

from tests._fakes.registry_git_ops import _FakeRegistryGitOps

FIXTURES = Path(__file__).parent / "fixtures"
MINIMAL = FIXTURES / "metadata_v2_minimal.json"


def _make_cache(remote_registry: Path, work_dir: Path) -> CatalogCache:
    return CatalogCache(
        work_dir=work_dir,
        registry_url=str(remote_registry),
        git_ops=_FakeRegistryGitOps(),
    )


# ---------------------------------------------------------------------------
# ensure_fresh: clone / fetch
# ---------------------------------------------------------------------------


def test_ensure_fresh_clones_when_absent(tmp_path: Path, remote_registry: Path) -> None:
    work = tmp_path / "cache"
    cache = _make_cache(remote_registry, work)
    cache.ensure_fresh()
    assert (work / ".git").is_dir()
    assert (work / "catalog" / "data" / "seed_alpha.yaml").is_file()


def test_ensure_fresh_fetches_when_present(tmp_path: Path, remote_registry: Path) -> None:
    """A second ensure_fresh() does fetch + reset (no re-clone) and reverts
    local modifications to tracked files."""
    work = tmp_path / "cache"
    cache = _make_cache(remote_registry, work)
    cache.ensure_fresh()

    seed_path = work / "catalog" / "data" / "seed_alpha.yaml"
    original = seed_path.read_text(encoding="utf-8")
    seed_path.write_text("project:\n  name: hacked\n")

    cache.ensure_fresh()
    assert seed_path.read_text(encoding="utf-8") == original, "reset --hard should revert local edits"


def test_ensure_fresh_picks_up_remote_change(tmp_path: Path, remote_registry: Path) -> None:
    """A change pushed to the remote shows up in the cache after the next
    ensure_fresh()."""
    work = tmp_path / "cache"
    cache = _make_cache(remote_registry, work)
    cache.ensure_fresh()
    assert cache.read_entry("brand_new") is None

    # Push a new entry to the remote.
    other_clone = tmp_path / "other_clone"
    subprocess.run(["git", "clone", str(remote_registry), str(other_clone)], check=True)
    (other_clone / "catalog" / "data" / "brand_new.yaml").write_text(
        "project:\n  name: brand_new\n  type: data\n  full_name: data_brand_new\n"
        "metadata:\n  description: ''\n  tags: []\n"
    )
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A"],
                   cwd=str(other_clone), check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-m", "add brand_new"], cwd=str(other_clone), check=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=str(other_clone), check=True)

    cache.ensure_fresh()
    entry = cache.read_entry("brand_new")
    assert entry is not None


# ---------------------------------------------------------------------------
# read_entry / list_entries
# ---------------------------------------------------------------------------


def test_read_entry_returns_none_for_missing(tmp_path: Path, remote_registry: Path) -> None:
    work = tmp_path / "cache"
    cache = _make_cache(remote_registry, work)
    cache.ensure_fresh()
    assert cache.read_entry("does_not_exist") is None


def test_read_entry_returns_seed(tmp_path: Path, remote_registry: Path) -> None:
    work = tmp_path / "cache"
    cache = _make_cache(remote_registry, work)
    cache.ensure_fresh()
    entry = cache.read_entry("seed_alpha")
    assert entry is not None
    assert entry.model_dump()["project"]["name"] == "seed_alpha"


def test_list_entries_walks_all_type_dirs(tmp_path: Path, remote_registry: Path) -> None:
    work = tmp_path / "cache"
    cache = _make_cache(remote_registry, work)
    cache.ensure_fresh()
    entries = cache.list_entries()
    names = {e.model_dump()["project"]["name"] for e in entries}
    assert "seed_alpha" in names


def test_list_entries_filter_by_type(tmp_path: Path, remote_registry: Path) -> None:
    work = tmp_path / "cache"
    cache = _make_cache(remote_registry, work)
    cache.ensure_fresh()
    entries = cache.list_entries(filter=CatalogFilter(project_type="data"))
    for e in entries:
        assert e.model_dump()["project"]["type"] == "data"
    # The seed is type=data, so it should appear.
    assert any(e.model_dump()["project"]["name"] == "seed_alpha" for e in entries)


def test_list_entries_filter_excludes_other_types(tmp_path: Path, remote_registry: Path) -> None:
    work = tmp_path / "cache"
    cache = _make_cache(remote_registry, work)
    cache.ensure_fresh()
    # No code-type seed entries.
    entries = cache.list_entries(filter=CatalogFilter(project_type="code"))
    assert entries == []


# ---------------------------------------------------------------------------
# write_entry
# ---------------------------------------------------------------------------


def test_write_entry_stages_in_working_tree(tmp_path: Path, remote_registry: Path) -> None:
    """write_entry puts the file in the right subdirectory but doesn't push."""
    work = tmp_path / "cache"
    cache = _make_cache(remote_registry, work)
    cache.ensure_fresh()

    import json
    data = json.loads(MINIMAL.read_text(encoding="utf-8"))
    data["project"]["name"] = "fresh_entry"
    m = Metadata.model_validate(data)
    entry = deserialize(serialize(m))

    written = cache.write_entry(entry, serialize(m))
    assert written == work / "catalog" / "data" / "fresh_entry.yaml"
    assert written.is_file()


def test_write_entry_rejects_unknown_type(tmp_path: Path, remote_registry: Path) -> None:
    """A CatalogEntry whose project.type isn't one of the four literals can't
    be written."""
    from mintd.catalog import CatalogEntry
    work = tmp_path / "cache"
    cache = _make_cache(remote_registry, work)
    cache.ensure_fresh()
    bogus = CatalogEntry.model_validate({"project": {"name": "x", "type": "invalid"}})
    with pytest.raises(ValueError):
        cache.write_entry(bogus, "anything")


# ---------------------------------------------------------------------------
# A changed registry_url reaches the clone
# ---------------------------------------------------------------------------


def _served(monkeypatch: pytest.MonkeyPatch, urls: dict[str, Path]) -> None:
    """git reaches each URL in ``urls`` at its local bare repository (``insteadOf``), from the env alone."""
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(urls)))
    for i, (url, repo) in enumerate(urls.items()):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", f"url.{repo.as_uri()}.insteadOf")
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", url)


def test_a_changed_registry_url_reaches_the_clone_and_the_old_token_leaves_it(
    tmp_path: Path, remote_registry: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The clone is made once, from the first URL; the next refresh reads the URL the config now gives. Real git,
    as mintd runs it. The new URL carries a token of its own: one token changed for another. Mutations: drop the
    `set_origin` call in `ensure_fresh` -> red (the old URL, token included, stays origin, and the refresh reads the
    old repository); `set_origin` saving the URL without its token -> red."""
    from mintd._registry_git_ops import SubprocessRegistryGitOps

    moved = tmp_path / "moved.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(remote_registry), str(moved)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(moved), str(seed)], check=True)
    (seed / "catalog" / "data" / "only_moved.yaml").write_text(
        "project:\n  name: only_moved\n  type: data\n  full_name: data_only_moved\nmetadata:\n  description: ''\n  tags: []\n")
    for args in (["add", "-A"], ["commit", "-qm", "only in the moved repository"], ["push", "-q", "origin", "HEAD:main"]):
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=seed, check=True)
    old = "https://someone:made-up-token@example.invalid/lab/registry.git"
    new = "https://someone:rotated-token@example.invalid/lab/moved.git"
    _served(monkeypatch, {old: remote_registry, new: moved})
    work = tmp_path / "cache"
    CatalogCache(work_dir=work, registry_url=old, git_ops=SubprocessRegistryGitOps()).ensure_fresh()

    cache = CatalogCache(work_dir=work, registry_url=new, git_ops=SubprocessRegistryGitOps())
    cache.ensure_fresh()

    origin = subprocess.run(["git", "config", "remote.origin.url"], cwd=work, capture_output=True, text=True)
    assert origin.stdout.strip() == new
    assert "made-up-token" not in (work / ".git" / "config").read_text()
    assert cache.read_entry("only_moved") is not None


def test_registrations_waiting_for_a_merge_survive_a_changed_registry_url(
    tmp_path: Path, remote_registry: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Their list sits in the clone's folder, so a fix that re-clones must keep it. Mutation: remove the folder
    and clone again when the URL changes -> red."""
    from mintd._registry_git_ops import SubprocessRegistryGitOps

    old = "https://someone:made-up-token@example.invalid/lab/registry.git"
    new = "https://example.invalid/lab/registry.git"
    _served(monkeypatch, {old: remote_registry, new: remote_registry})
    work = tmp_path / "cache"
    CatalogCache(work_dir=work, registry_url=old, git_ops=SubprocessRegistryGitOps()).ensure_fresh()
    pending = work / ".mintd_pending.json"
    pending.write_text('{"made_up": {"pr_number": 7}}')

    CatalogCache(work_dir=work, registry_url=new, git_ops=SubprocessRegistryGitOps()).ensure_fresh()

    assert pending.read_text() == '{"made_up": {"pr_number": 7}}'


def test_a_registry_url_starting_with_a_dash_is_refused_before_it_reaches_an_existing_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    remote_registry_empty: Path,
) -> None:
    """A fresh clone refuses `-x` as an option; a clone already on disk says the same, not git's usage text for
    `remote set-url`. Through the CLI, as a user meets it. Mutation: drop the guard in `set_origin` -> red."""
    from mintd import cli

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config = config_dir / "config.yaml"
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("MINTD_CONFIG_DIR", str(config_dir))
    config.write_text(f"registry_url: '{remote_registry_empty}'\ncache_dir: '{cache_dir}'\n", encoding="utf-8")
    cli.main(["data", "clone", "no-such-product"])
    assert any(cache_dir.rglob(".git")), "the first run leaves a registry clone"
    capsys.readouterr()
    config.write_text(f"registry_url: '-x'\ncache_dir: '{cache_dir}'\n", encoding="utf-8")

    rc = cli.main(["data", "clone", "no-such-product"])

    err = capsys.readouterr().err
    assert rc != 0
    assert "can't be a repository: git would read it as an option" in err, err
    assert "fix registry_url in mintd's config" in err, err
    assert "unknown switch" not in err and "usage: git remote" not in err, err
