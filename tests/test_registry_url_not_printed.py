"""A `registry_url` can carry a token. What mintd prints of it, under `-v` and in its hints and errors, never does.

The token here holds a `#`: a URL a user can save, and mintd then printed (a `,` reaches the host as typed, while curl
refuses a raw `#` or `?`; here `insteadOf` gives git a local registry). The print-time backstop (`strip_userinfo`)
stops at a `#` and would leave it. Each path takes the URL's credentials out by its structure: the userinfo up to the
last "@" before the path, as git reads it."""

from __future__ import annotations

import shlex
import shutil
from pathlib import Path

import pytest

from mintd import cli
from tests._harness.git import _git

URL = "https://someone:made#up-token@example.invalid/lab/registry.git"
MINIMAL = Path(__file__).parent / "fixtures" / "metadata_v2_minimal.json"


def _configure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry: Path | None, url: str = URL) -> Path:
    """The config names ``url``, and git fetches it from ``registry``, as a user's own `insteadOf` would (None: git
    uses ``url`` itself)."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    cache_dir = tmp_path / "cache"
    (config_dir / "config.yaml").write_text(f"registry_url: '{url}'\ncache_dir: '{cache_dir}'\n", encoding="utf-8")
    monkeypatch.setenv("MINTD_CONFIG_DIR", str(config_dir))
    if registry is not None:
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{registry.as_uri()}.insteadOf")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", url)
    return cache_dir


def _no_credentials(text: str) -> None:
    assert "up-token" not in text and "someone" not in text, text


@pytest.mark.parametrize("reachable", [True, False], ids=["clone-works", "clone-fails"])
def test_verbose_output_and_a_failed_clone_never_print_the_token(
    reachable: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    remote_registry_empty: Path,
) -> None:
    """`-v` prints the resolved `registry_url` and each command mintd runs, the registry's `git clone` included; a
    clone that fails prints the command in its error. Mutations: the `-v` line, the argv line or the git error's
    command printed as given."""
    _configure(tmp_path, monkeypatch, remote_registry_empty if reachable else tmp_path / "no-registry")

    rc = cli.main(["-v", "data", "clone", "no-such-product"])

    err = capsys.readouterr().err
    assert rc != 0
    assert "resolved registry_url=https://example.invalid/lab/registry.git" in err
    assert "subprocess argv: git" in err and "clone" in err
    if not reachable:
        assert "git command failed: git" in err
    _no_credentials(err)


@pytest.mark.parametrize("url", [
    URL,
    "https://example.invalid/lab/registry.git?access_token=up-token",
    "https://example.invalid/lab/registry.git#token=up-token",
    "https://example.invalid/up-token/lab/registry.git",
], ids=["in-the-password", "in-the-query", "in-the-fragment", "in-the-path"])
def test_the_branch_taken_hint_deletes_it_without_printing_the_token(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    remote_registry_empty: Path,
) -> None:
    """When the registry already has the registration branch, the hint says how to check it for an open PR and how
    to delete it. Both run in mintd's registry clone, whose `origin` is the registry and holds the login the push
    used: they work pasted and name no URL, so a token anywhere in `registry_url` stays out. From the project's
    folder, gh would list the project's own PRs. Mutations: the hint's `git push <registry_url> --delete` back; drop
    the `cd`; name the registry with `-R <registry_url as config show prints it>` -> red."""
    cache_dir = _configure(tmp_path, monkeypatch, remote_registry_empty, url)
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
    assert f"cd {clone} && gh pr list --head register/test_project" in " ".join(err.split()), err
    _no_credentials(err)


def test_verbose_output_never_prints_a_password_holding_a_raw_slash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    remote_registry_empty: Path,
) -> None:
    """A base64 token can hold a `/`. git reads the userinfo only to the first `/`, so it can't use this URL
    either, but `-v` printed it whole. Mutation: drop the raw-`/` rule -> red."""
    _configure(tmp_path, monkeypatch, remote_registry_empty, "https://someone:made/up-token@example.invalid/lab/r.git")

    cli.main(["-v", "data", "clone", "no-such-product"])

    err = capsys.readouterr().err
    assert "subprocess argv: git" in err, err
    _no_credentials(err)


def test_git_s_live_output_during_the_registry_clone_never_prints_the_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """A password with a raw `@`: git takes the userinfo to the first `@` and prints the rest as it fails
    (`fatal: unable to access 'https://up-token@example.invalid/...'`), as it runs. Mutation: build the catalog
    client without mintd's reporter -> git's line reaches stderr unfiltered, red."""
    _configure(tmp_path, monkeypatch, None, "https://someone:made@up-token@example.invalid/lab/registry.git")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")

    rc = cli.main(["data", "clone", "no-such-product"])

    err = capsys.readouterr().err
    assert rc != 0
    assert "unable to access" in err, err
    _no_credentials(err)


@pytest.mark.parametrize(("url", "shown"), [
    ("https://someone:made/up-token@example.invalid/lab/r.git", "https://example.invalid/lab/r.git"),
    ("https://example.invalid:8443/lab/r@v1", "https://example.invalid:8443/lab/r@v1"),
    ("https://example.invalid/lab/r@v1", "https://example.invalid/lab/r@v1"),
    ("https://example.invalid:/lab/r@v1", "https://example.invalid:/lab/r@v1"),
    ("https://[::1]/lab/r@v1", "https://[::1]/lab/r@v1"),
    ("https://someone:pw@example.invalid/lab/r@v1", "https://example.invalid/lab/r@v1"),
    ("https://someone:made/up@token@example.invalid/lab/r.git", "https://example.invalid/lab/r.git"),
    ("ssh://git:pw/x@example.invalid/r", "ssh://git:pw/x@example.invalid/r"),
    ("https://someone:made/up@example.invalid/lab/r@v1", "https://example.invalid/lab/r@v1"),
], ids=["raw-slash-password", "a-port-then-an-at-in-the-path", "an-at-in-the-path", "an-empty-port", "an-ipv6-host",
        "a-password-then-an-at-in-the-path", "a-raw-slash-and-at-password", "ssh-is-left-alone",
        "a-raw-slash-password-then-an-at-in-the-path"])
def test_the_raw_slash_rule_takes_a_password_out_and_leaves_a_path_alone(url: str, shown: str) -> None:
    """Only a `:` before the first `/` that isn't a port (nor empty, nor in an IPv6 literal) starts a password that
    runs past it, through the `@` before the host, for http(s) only. Mutations: read a port, an empty port, an IPv6
    host or a host with no `:` as a password; read to the last `@`; apply it to ssh -> a row each, red."""
    from mintd._registry_git_ops import _credentials_out

    assert _credentials_out(url) == shown


@pytest.mark.parametrize(("text", "shown"), [
    ("fatal: unable to access 'https://someone:made/up-token@example.invalid/lab/r.git/': URL rejected",
     "fatal: unable to access 'https://example.invalid/lab/r.git/': URL rejected"),
    ("see https://example.invalid:8443/lab/r@v1 then", "see https://example.invalid:8443/lab/r@v1 then"),
    ("see https://example.invalid:/lab/r@v1 then", "see https://example.invalid:/lab/r@v1 then"),
    ("see https://[::1]/lab/r@v1 then", "see https://[::1]/lab/r@v1 then"),
    ("see https://someone:made/up@token@example.invalid/lab/r@v1 then", "see https://example.invalid/lab/r@v1 then"),
    ("see https://example.invalid:8443?mail=a@b.org then", "see https://example.invalid:8443?mail=a@b.org then"),
    ("see https://example.invalid:8443#frag@x then", "see https://example.invalid:8443#frag@x then"),
    ("see https://example.invalid:8443,me@x.org then", "see https://example.invalid:8443,me@x.org then"),
    ("fatal: unable to access 'https://someone:12,made/up-token@example.invalid/lab/r.git/': URL rejected",
     "fatal: unable to access 'https://example.invalid/lab/r.git/': URL rejected"),
    ("see https://someone:1#made/up-token@example.invalid/lab/r.git then", "see https://example.invalid/lab/r.git then"),
    ("see https://someone:?made/up-token@example.invalid/lab/r.git then", "see https://example.invalid/lab/r.git then"),
    ("see https://someone:,made/up-token@example.invalid/lab/r.git then", "see https://example.invalid/lab/r.git then"),
], ids=["raw-slash-password", "a-port", "an-empty-port", "an-ipv6-host", "a-raw-slash-and-at-password-then-a-path-at",
        "a-port-then-a-query-at", "a-port-then-a-fragment-at", "a-port-then-a-comma-at",
        "digits-comma-then-a-raw-slash", "a-digit-hash-then-a-raw-slash", "a-question-mark-then-a-raw-slash",
        "a-comma-then-a-raw-slash"])
def test_the_last_step_filter_takes_out_a_password_with_a_raw_slash(text: str, shown: str) -> None:
    """git's own line holds the URL as given; the filter everything mintd prints goes through takes the password
    out by the same rule. Mutations: drop the rule; read a port, an empty port or an IPv6 host as a password, or a
    port ending at a `?`, `#` or `,`; read digits (or nothing) then a `?`, `#` or `,` as a port when a `/` comes
    before the `@`; read to the last `@` in the word, or only to the first -> a row each, red."""
    from mintd.errors import strip_userinfo

    assert strip_userinfo(text) == shown


@pytest.mark.parametrize("password", ["made/up-token", "12,made/up-token"], ids=["raw-slash", "starts-like-a-port"])
def test_git_s_own_lines_never_print_a_password_holding_a_raw_slash(
    password: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """No `insteadOf`: git gets the URL itself, rejects it, and prints it, live and in mintd's error. Mutations: drop
    the filter's raw-`/` rule; read digits then a `,` as a port whatever follows -> red."""
    _configure(tmp_path, monkeypatch, None, f"https://someone:{password}@example.invalid/lab/r.git")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")

    rc = cli.main(["-v", "data", "clone", "no-such-product"])

    err = capsys.readouterr().err
    assert rc != 0
    assert "unable to access" in err, err
    _no_credentials(err)

