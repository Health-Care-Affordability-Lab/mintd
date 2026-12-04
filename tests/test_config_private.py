"""The config file can hold a token, so only its owner may read it, or the registry clone that keeps it."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any, Callable

import pytest

from mintd.config_ops import apply_from_file, apply_migrate_v1, apply_set_updates, interactive_setup
from tests.test_config_ops import _scripted_prompt

URL = "https://example.com/r.git"

WRITERS: dict[str, Callable[[Path, Path], Any]] = {
    "--set": lambda target, tmp: apply_set_updates(target, [("registry_url", URL)]),
    "--from": lambda target, tmp: apply_from_file(target, str(_source(tmp, f"registry_url: {URL}\n"))),
    "--migrate-v1": lambda target, tmp: apply_migrate_v1(target, str(_source(tmp, f"registry:\n  url: {URL}\n"))),
    "setup": lambda target, tmp: interactive_setup(
        target, prompt_fn=_scripted_prompt(URL), aws_credentials_path=tmp / "aws-credentials",
    ),
}


def _source(tmp: Path, text: str) -> Path:
    source = tmp / "source.yaml"
    source.write_text(text, encoding="utf-8")
    return source


def _mode(path: Path) -> str:
    return f"{stat.S_IMODE(path.stat().st_mode):o}"


@pytest.fixture
def umask_022():
    """The usual umask, under which a file written with the default mode is 644 and readable by every account."""
    old = os.umask(0o022)
    yield
    os.umask(old)


@pytest.mark.skipif(os.name == "nt", reason="no POSIX modes: the file takes its folder's access rules")
@pytest.mark.parametrize("existing", [False, True], ids=["new", "was-644"])
@pytest.mark.parametrize("writer", sorted(WRITERS))
def test_every_config_write_leaves_the_file_readable_by_its_owner_only(
    writer: str, existing: bool, tmp_path: Path, umask_022: None,
) -> None:
    """A `registry_url` can carry a token, and on a shared machine another account could read a 644 config. Each
    writer leaves the file 0600, narrows one an older mintd left 644, and makes the folder 0700 when it makes it.
    A folder that was there keeps its mode: `MINTD_CONFIG_DIR` may name one the user shares. Mutations: write the
    file with the default mode; make the folder with it; chmod a folder that was there."""
    folder = tmp_path / "mintd"
    target = folder / "config.yaml"
    if existing:
        folder.mkdir(mode=0o755)
        target.write_text("author: someone\n", encoding="utf-8")
        target.chmod(0o644)

    WRITERS[writer](target, tmp_path)

    assert (_mode(target), _mode(folder)) == ("600", "755" if existing else "700")


@pytest.mark.skipif(os.name == "nt", reason="no POSIX modes: the folder takes its parent's access rules")
@pytest.mark.parametrize("cloned_before", [False, True], ids=["new", "cloned-before"])
def test_the_registry_clone_keeps_a_urls_token_from_other_accounts(
    cloned_before: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, umask_022: None,
) -> None:
    """`git clone` keeps a `registry_url` as given, a token included, in the clone's `.git/config`, which git writes
    644. So the clone's folder is 0700, and one an older mintd made 755 is narrowed on its next refresh: nothing in
    it, `.git/config` included, can be reached by group or others. `cache_dir` keeps its mode, as a user may point it
    at a shared folder. Mutations: clone into a folder with the default mode; leave a clone that was there as it is;
    narrow `cache_dir` too."""
    from mintd._catalog_cache import CatalogCache
    from mintd._registry_git_ops import SubprocessRegistryGitOps
    from tests._harness.git import _git

    source = tmp_path / "registry"
    _git(["init", "-q", "-b", "main", str(source)])
    _git(["commit", "-q", "--allow-empty", "-m", "seed"], cwd=source)
    url = "https://someone:made-up-token@example.invalid/lab/registry.git"
    # As a user's own git config would: the made-up URL is fetched from the local repo.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{source.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", url)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(mode=0o755)
    work_dir = cache_dir / "registry"
    if cloned_before:
        _git(["clone", "-q", url, str(work_dir)])

    CatalogCache(work_dir=work_dir, registry_url=url, git_ops=SubprocessRegistryGitOps()).ensure_fresh()

    assert "made-up-token" in (work_dir / ".git" / "config").read_text(encoding="utf-8")
    assert (_mode(work_dir), _mode(cache_dir)) == ("700", "755")


def test_init_enclave_writes_the_registry_url_without_its_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`init enclave` copies `registry_url` into the new project's `enclave_manifest.yaml`, which the project's first
    push takes to GitHub. Nothing reads it back to fetch, so the manifest names the host and path only, and no file
    in the new project holds the token. Mutation: the manifest's `registry_url` taken from the config as it is."""
    import yaml

    from mintd.init import init_project
    from tests._fakes.init_ops import _FakeInitOps

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        "registry_url: https://someone:made-up-token@example.invalid/lab/registry.git\n", encoding="utf-8")
    monkeypatch.setenv("MINTD_CONFIG_DIR", str(config_dir))

    project, _ = init_project(project_type="enclave", name="demo", target_dir=tmp_path / "work", ops=_FakeInitOps())

    manifest = yaml.safe_load((project / "enclave_manifest.yaml").read_text(encoding="utf-8"))
    assert manifest["registry_url"] == "https://example.invalid/lab/registry.git"
    holding = [p.relative_to(project).as_posix() for p in project.rglob("*")
               if p.is_file() and (b"made-up-token" in p.read_bytes() or b"someone" in p.read_bytes())]
    assert holding == []


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="no POSIX modes, or root writes anywhere")
@pytest.mark.parametrize("where", ["cache_dir-read-only", "registry-a-file"])
def test_a_registry_clone_mintd_cant_make_ends_in_gits_error_not_a_traceback(
    where: str, tmp_path: Path,
) -> None:
    """A `cache_dir` the user can't write to, or a file where the clone goes: making or narrowing the clone's folder
    fails, and git's clone then says what's wrong in the one-line error mintd prints, as it did before the folder
    was made here. Mutation: the mkdir outside the catch, or only `PermissionError` caught (a file there raises
    `FileExistsError`)."""
    from mintd._catalog_cache import CatalogCache
    from mintd._registry_git_ops import GitOpError, SubprocessRegistryGitOps
    from tests._harness.git import _git

    source = tmp_path / "registry"
    _git(["init", "-q", "-b", "main", str(source)])
    _git(["commit", "-q", "--allow-empty", "-m", "seed"], cwd=source)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    work_dir = cache_dir / "registry"
    if where == "registry-a-file":
        work_dir.write_text("", encoding="utf-8")
    else:
        cache_dir.chmod(0o555)
    try:
        with pytest.raises(GitOpError) as excinfo:
            cache = CatalogCache(work_dir=work_dir, registry_url=source.as_uri(), git_ops=SubprocessRegistryGitOps())
            cache.ensure_fresh()
    finally:
        cache_dir.chmod(0o755)
    said = "could not create work tree dir" if where == "cache_dir-read-only" else "already exists"
    assert said in str(excinfo.value)
