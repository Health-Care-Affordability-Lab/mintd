"""A registry's URL can carry a token: mintd refuses one in the config, and what it prints of any URL it is handed,
under `-v` and in its hints and errors, never shows one.

The token here holds a `#`: a URL a user can save, and mintd then printed (a `,` reaches the host as typed, while curl
refuses a raw `#` or `?`; here `insteadOf` gives git a local registry). The print-time backstop (`strip_userinfo`)
stops at a `#` and would leave it. Each path takes the URL's credentials out by its structure: the userinfo up to the
last "@" before the path, as git reads it."""

from __future__ import annotations

import logging
import shlex
import shutil
from pathlib import Path

import pytest

from mintd import cli
from tests._harness.git import _git

URL = "https://someone:made#up-token@example.invalid/lab/registry.git"
MINIMAL = Path(__file__).parent / "fixtures" / "metadata_v2_minimal.json"


PLAIN = "https://example.invalid/lab/registry.git"


def _configure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry: Path) -> Path:
    """The config names `PLAIN`, and git fetches it and `URL` from ``registry``, as a user's own `insteadOf` would."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    cache_dir = tmp_path / "cache"
    (config_dir / "config.yaml").write_text(f"registry_url: '{PLAIN}'\ncache_dir: '{cache_dir}'\n", encoding="utf-8")
    monkeypatch.setenv("MINTD_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    for n, url in enumerate((URL, PLAIN)):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{n}", f"url.{registry.as_uri()}.insteadOf")
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{n}", url)
    return cache_dir


def _no_credentials(text: str) -> None:
    assert "up-token" not in text and "someone" not in text, text


@pytest.mark.parametrize("reachable", [True, False], ids=["clone-works", "clone-fails"])
def test_a_clone_of_a_url_with_a_token_never_logs_or_reports_it(
    reachable: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    remote_registry_empty: Path,
) -> None:
    """The config refuses such a URL, so the registry client is handed it directly, as a backstop: `-v` logs each
    command mintd runs, and a clone that fails names the command in its error. Mutations: the argv line or the git
    error's command printed as given."""
    from mintd._registry_git_ops import GitOpError, SubprocessRegistryGitOps

    _configure(tmp_path, monkeypatch, remote_registry_empty if reachable else tmp_path / "no-registry")
    caplog.set_level(logging.DEBUG)
    failed = ""
    try:
        SubprocessRegistryGitOps().clone(URL, tmp_path / "clone")
    except GitOpError as exc:
        failed = str(exc)

    assert bool(failed) is not reachable
    assert "subprocess argv: git" in caplog.text and "clone" in caplog.text
    if not reachable:
        assert "git command failed: git" in failed
    _no_credentials(caplog.text + failed)


def test_the_branch_taken_hint_deletes_it_without_printing_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    remote_registry_empty: Path,
) -> None:
    """When the registry already has the registration branch, the hint says how to delete it. It runs in mintd's
    registry clone, whose `origin` holds the login the push used, so it works pasted and names no URL. Mutation:
    the hint's `git push <registry_url> --delete` back."""
    cache_dir = _configure(tmp_path, monkeypatch, remote_registry_empty)
    taken = tmp_path / "taken"
    _git(["clone", "-q", str(remote_registry_empty), str(taken)])
    _git(["checkout", "-q", "-b", "register/test_project"], cwd=taken)
    _git(["-c", "user.email=test@mintd", "-c", "user.name=test", "commit", "-q", "--allow-empty", "-m", "an earlier one"],
         cwd=taken)
    _git(["push", "-q", "origin", "register/test_project"], cwd=taken)
    project = tmp_path / "project"
    project.mkdir()
    shutil.copy(MINIMAL, project / "metadata.json")
    _git(["init", "-q", "-b", "main"], cwd=project)
    _git(["add", "-A"], cwd=project)
    _git(["-c", "user.email=test@mintd", "-c", "user.name=test", "commit", "-q", "-m", "project"], cwd=project)

    rc = cli.main(["register", str(project)])

    err = capsys.readouterr().err
    assert rc == 1, err
    clone = shlex.quote(str(cache_dir / "registry"))
    assert f"git -C {clone} push origin --delete register/test_project" in " ".join(err.split()), err
    _no_credentials(err)
