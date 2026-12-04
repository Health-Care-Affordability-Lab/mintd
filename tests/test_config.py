"""Tests for `mintd._config` — slice-1 ``Config.load()`` + slice-18 ``aws_profile_name``."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from mintd._config import Config, ConfigError, _default_config_path

FIXTURE = Path(__file__).parent / "fixtures" / "cli_config.yaml"


def test_load_missing_file_returns_defaults(tmp_path: Path) -> None:
    cfg = Config.load(tmp_path / "missing.yaml")
    assert cfg.registry_url is None
    assert cfg.cache_dir is None
    assert cfg.timeouts.fast == 30.0
    assert cfg.timeouts.transfer is None


def test_load_valid_yaml() -> None:
    cfg = Config.load(FIXTURE)
    assert cfg.registry_url == "https://example.com/registry.git"
    assert cfg.cache_dir == Path("~/mintd-test-cache")  # as typed: resolved_cache_dir expands it
    assert cfg.timeouts.fast == 60.0


def test_load_malformed_yaml_raises_config_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("key: : :::\n: not yaml :")
    with pytest.raises(ConfigError):
        Config.load(bad)


def test_load_invalid_schema_raises_config_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text('timeouts:\n  fast: "not a number"\n')
    with pytest.raises(ConfigError):
        Config.load(bad)


def test_a_key_this_mintd_doesnt_know_is_ignored_with_one_warning(tmp_path: Path, caplog) -> None:
    """A newer mintd may add a config key, to the lab's settings file or the
    user's config; an older one refused the whole file. It now reads the rest
    and warns once a run, naming the keys and never their values, however
    often a command loads the config. A removed key (dvc_timeout, gone before
    v0.1.0) is ignored the same way.

    Mutations: `extra="forbid"` back (raises); the warning dropped; no
    `functools.cache` (two warnings); a value in the warning -> red."""
    import logging

    from mintd import _config

    path = tmp_path / "config.yaml"
    path.write_text(
        "author: Ann\ndvc_timeout: 120.0\nendpoint_allowlist: [https://u:SECRET@s3.example.org]\n",
        encoding="utf-8",
    )
    _config._warn_once.cache_clear()
    with caplog.at_level(logging.WARNING, logger="mintd"):
        loaded = [Config.load(path), Config.load(path)]
    assert loaded == [Config(author="Ann")] * 2
    assert [(r.name, r.levelno, r.getMessage()) for r in caplog.records] == [(
        "mintd._config", logging.WARNING,
        "ignoring config keys this mintd doesn't know: dvc_timeout, endpoint_allowlist "
        "(from another mintd version, or typos)",
    )]


def test_a_timeouts_part_and_a_hostile_key_are_named_safely(tmp_path: Path, caplog) -> None:
    """A part inside `timeouts:` this mintd doesn't know is named as
    `timeouts.<part>`; it was ignored without a word. A key is printed with its
    control characters escaped, so a lab file can't forge a line on the
    terminal.

    Mutations: drop the `timeouts:` names; drop the escaping -> red."""
    import logging

    from mintd import _config

    path = tmp_path / "config.yaml"
    path.write_text('timeouts:\n  fast: 10\n  upload: 5\n"x\\e[31m\\nerror: forged": 1\n', encoding="utf-8")
    _config._warn_once.cache_clear()
    with caplog.at_level(logging.WARNING, logger="mintd"):
        assert Config.load(path).timeouts.fast == 10.0
    assert [r.getMessage() for r in caplog.records] == [
        "ignoring config keys this mintd doesn't know: timeouts.upload, x\\x1b[31m\\nerror: forged "
        "(from another mintd version, or typos)"
    ]


def test_resolved_cache_dir_defaults_when_none() -> None:
    cfg = Config()
    assert cfg.resolved_cache_dir() == Path.home() / ".cache" / "mintd"


def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home folder under tmp_path. expanduser reads $HOME (posix) / $USERPROFILE (windows), so redirect both."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


_WINDOWS_ONLY = pytest.mark.skipif(os.name != "nt", reason="%VAR% is Windows' form")


@pytest.mark.parametrize("typed", ["~/mc", "$HOME/mc", pytest.param("%USERPROFILE%/mc", marks=_WINDOWS_ONLY)],
                         ids=["tilde", "dollar", "percent"])
def test_cache_dir_expands_home_and_variables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typed: str) -> None:
    """Taken as typed, `cache_dir: ~/mc` put the registry clone in ./~/mc under whatever folder mintd ran in, and
    `$HOME/mc` in ./$HOME/mc. Mutations: drop expanduser -> "tilde" red; drop expandvars -> "dollar" red."""
    home = _home(tmp_path, monkeypatch)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"cache_dir: '{typed}'\n", encoding="utf-8")
    assert Config.load(cfg).resolved_cache_dir() == home / "mc"


@pytest.mark.parametrize("typed", ["mintd-cache", "", "C:mc", "\\mc"], ids=["relative", "empty", "drive-only", "root-only"])
def test_a_cache_dir_that_isnt_absolute_is_refused(tmp_path: Path, typed: str) -> None:
    """Relative, it would be read from whatever folder mintd runs in, so a typo like `mintd-cache` made a cache there
    unnoticed. An empty value is that folder itself. Windows reads `C:mc` from the current folder on C: and `\\mc`
    from the current drive (elsewhere both are relative). Each gets the same line. Mutations: drop the check -> each
    case loads, red; take an empty value as unset -> "empty" red."""
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"cache_dir: '{typed}'\n", encoding="utf-8")
    with pytest.raises(ConfigError) as raised:
        Config.load(cfg)
    assert str(raised.value).endswith(": cache_dir must be an absolute path or start with ~")


@pytest.mark.parametrize("typed", ["~/cfg", "$HOME/cfg"], ids=["tilde", "dollar"])
def test_mintd_config_dir_expands_home_and_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typed: str,
) -> None:
    """A `~` the shell didn't expand (it was quoted) named a folder `~` under the working folder, and the missing
    file there read as all defaults. Mutation: read MINTD_CONFIG_DIR as typed -> red."""
    home = _home(tmp_path, monkeypatch)
    monkeypatch.setenv("MINTD_CONFIG_DIR", typed)
    assert _default_config_path() == home / "cfg" / "config.yaml"


def test_env_var_overrides_default_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINTD_CONFIG_DIR", str(tmp_path))
    assert _default_config_path() == tmp_path / "config.yaml"


# --- slice 18: aws_profile_name --------------------------------------------

def test_aws_profile_name_mintd_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Patched at default_credentials_path -- the home-FALLBACK branch's own
    # seam (and the conftest ratchet's boom, which this override replaces
    # hermetically). Path.home is no longer consulted: resolution goes
    # through the one shared_credentials_path chokepoint.
    creds = tmp_path / "credentials"
    creds.write_text("[mintd]\naws_access_key_id = 123\n")
    monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE", raising=False)
    from mintd import _aws_credentials

    monkeypatch.setattr(_aws_credentials, "default_credentials_path", lambda: creds)
    assert Config().aws_profile_name == "mintd"


def test_aws_profile_name_only_default_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    creds = tmp_path / "credentials"
    creds.write_text("[default]\naws_access_key_id = 123\n")
    monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE", raising=False)
    from mintd import _aws_credentials

    monkeypatch.setattr(_aws_credentials, "default_credentials_path", lambda: creds)
    assert Config().aws_profile_name is None


def test_aws_profile_name_no_credentials_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE", raising=False)
    from mintd import _aws_credentials

    monkeypatch.setattr(
        _aws_credentials, "default_credentials_path", lambda: tmp_path / "absent"
    )
    assert Config().aws_profile_name is None


# --- aws_profile_name honours AWS_SHARED_CREDENTIALS_FILE -------------------
# The AWS SDK (and therefore the boto3 inside DVC) resolves the credentials
# file from $AWS_SHARED_CREDENTIALS_FILE before falling back to
# ~/.aws/credentials. Detection must read the same file, or mintd and DVC
# disagree under an OS sandbox that fences $HOME.


def test_aws_profile_name_honours_aws_shared_credentials_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[mintd] lives only in the redirected file; $HOME has none at all."""
    home = tmp_path / "home"
    home.mkdir()
    redirected = tmp_path / "scratch-credentials"
    redirected.write_text("[mintd]\naws_access_key_id = 123\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(redirected))
    with patch("pathlib.Path.home", return_value=home):
        assert Config().aws_profile_name == "mintd"


def test_aws_profile_name_redirected_file_wins_over_home_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When set, the env var replaces ~/.aws/credentials outright (SDK
    semantics) — the home file is not consulted even when it has [mintd]."""
    home = tmp_path / "home"
    (home / ".aws").mkdir(parents=True)
    (home / ".aws" / "credentials").write_text("[mintd]\naws_access_key_id = 123\n")
    redirected = tmp_path / "scratch-credentials"
    redirected.write_text("[default]\naws_access_key_id = 123\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(redirected))
    with patch("pathlib.Path.home", return_value=home):
        assert Config().aws_profile_name is None


def test_aws_profile_name_shared_credentials_file_expands_tilde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """boto3 expanduser()s the env var; an unexpanded ~ must not defeat
    detection. expanduser reads $HOME (posix) / $USERPROFILE (windows), not
    Path.home, so redirect both."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "scratch-credentials").write_text("[mintd]\naws_access_key_id = 123\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "~/scratch-credentials")
    assert Config().aws_profile_name == "mintd"


def test_aws_profile_name_empty_env_var_means_no_file_like_boto3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set-but-empty $AWS_SHARED_CREDENTIALS_FILE means 'no file', like boto3.

    boto3 1.43.0 (measured 2026-08-26) treats the empty value as path '' and
    raises ProfileNotFound for an explicit profile — so falling back to home
    here would detect [mintd] and hand DVC's boto3 an AWS_PROFILE it cannot
    resolve. Necessity is proven by mutation M4 in the stage's table."""
    home = tmp_path / "home"
    (home / ".aws").mkdir(parents=True)
    (home / ".aws" / "credentials").write_text("[mintd]\naws_access_key_id = 123\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "")
    with patch("pathlib.Path.home", return_value=home):
        assert Config().aws_profile_name is None


def test_aws_profile_name_non_utf8_credentials_file_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An undecodable credentials file (e.g. UTF-16 from PowerShell
    Set-Content) must mean 'no profile', not a UnicodeDecodeError traceback
    out of every command that touches config.aws_profile_name."""
    creds = tmp_path / "creds"
    creds.write_bytes(b"\xff\xfe\x00binary[garbage")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))
    assert Config().aws_profile_name is None


def test_aws_profile_name_malformed_credentials_file_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Syntactically broken INI means 'no profile' (configparser.Error is
    caught); pins the other half of the except clause (mutation M6)."""
    creds = tmp_path / "creds"
    creds.write_text("[mintd\naws_access_key_id = x\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))
    assert Config().aws_profile_name is None


def test_aws_profile_name_unresolvable_tilde_user_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``~nobody/...`` that expanduser cannot resolve means 'no profile'.

    boto3's SharedCredentialProvider.load() returns None for the identical
    value (measured 2026-08-29); Path.expanduser instead raised RuntimeError
    ('Could not determine home directory.') straight out of `mintd init`."""
    monkeypatch.setenv(
        "AWS_SHARED_CREDENTIALS_FILE", "~no_such_user_xyz/credentials"
    )
    assert Config().aws_profile_name is None


def test_aws_profile_name_expands_env_vars_like_botocore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """botocore expandvars()s the env var before expanduser (its
    configloader does both); detection must too, or DVC's boto3 reads the
    very file mintd declined to detect."""
    creds = tmp_path / "creds"
    creds.write_text("[mintd]\naws_access_key_id = 123\n")
    monkeypatch.setenv("CREDDIR", str(tmp_path))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "$CREDDIR/creds")
    assert Config().aws_profile_name == "mintd"
