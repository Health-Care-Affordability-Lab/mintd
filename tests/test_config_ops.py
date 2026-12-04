"""Tests for ``mintd.config_ops`` — slice 21 config CLI plumbing."""

from __future__ import annotations

import io
import json as _json
from pathlib import Path

import boto3
import pytest
import yaml
from moto import mock_aws

from mintd._config import Config, ConfigError
from mintd.config_ops import (
    ValidationStep,
    _config_mapping,
    apply_from_file,
    apply_migrate_v1,
    apply_set_updates,
    interactive_setup,
    migrate_v1_to_v2,
    parse_set_pair,
    render_config,
    render_validation,
    validate_config,
)


# --- render (2) -----------------------------------------------------------


def test_render_config_yaml_omits_none() -> None:
    cfg = Config(registry_url="x")
    out = render_config(cfg)
    assert "cache_dir" not in out
    assert out.startswith("registry_url: x")
    # Non-None nested defaults still rendered.
    assert "timeouts:" in out
    assert "fast: 30.0" in out


def test_render_config_json() -> None:
    cfg = Config(registry_url="x")
    out = render_config(cfg, json_out=True)
    data = _json.loads(out)
    assert data["registry_url"] == "x"
    # render_config uses exclude_none; transfer=None is omitted.
    assert data["timeouts"] == {"fast": 30.0}


# --- setup --set (4) ------------------------------------------------------


def test_apply_set_writes_atomic(tmp_path: Path) -> None:
    p = tmp_path / "cfg.yaml"
    p.write_text("author: someone\n")
    cfg = apply_set_updates(p, [("registry_url", "https://foo")])
    written = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert written["registry_url"] == "https://foo"
    assert written["author"] == "someone"
    assert cfg.registry_url == "https://foo"
    assert cfg.author == "someone"
    # Tmp file removed after atomic rename. Globbed, not named: the temp
    # carries a uuid4 token, so a fixed `cfg.yaml.tmp` can never fail.
    assert not list(tmp_path.glob("*.tmp"))


def test_apply_set_validates_types(tmp_path: Path) -> None:
    p = tmp_path / "cfg.yaml"
    with pytest.raises(ConfigError):
        # author is str|None; non-string types like a list would fail —
        # but parse_set_pair returns strings, so use unknown_key for type-class failure.
        apply_set_updates(p, [("totally_bogus_field", "x")])


def test_apply_set_rejects_unknown_key(tmp_path: Path) -> None:
    p = tmp_path / "cfg.yaml"
    with pytest.raises(ConfigError, match="unknown config keys"):
        apply_set_updates(p, [("bogus", "1")])


def test_a_v1_config_points_at_migrate_v1_and_names_only_real_keys() -> None:
    """The hint promised v1 migration in a later release, and listed keys v2
    doesn't have (dvc_timeout, git_timeout, aws_profile_name). It now names
    config setup --migrate-v1, and any config key it names is a Config field.

    Mutations: the old sentence back, or a key Config lacks in the hint -> red."""
    import re

    from mintd._config import Config
    from mintd.config_ops import _check_unknown_keys

    with pytest.raises(ConfigError) as ei:
        _check_unknown_keys({"storage": {}})
    hint = ei.value.hint or ""
    assert "to translate it: mintd config setup --migrate-v1 FILE" in hint.splitlines()
    named = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", hint))
    assert named <= set(Config.model_fields), named - set(Config.model_fields)


def test_show_piped_into_setup_keeps_cache_dir_as_typed(tmp_path: Path) -> None:
    """`mintd config show | mintd config setup --from -` wrote the expanded path back over `~/mc`. Show prints what
    was typed, so the round trip keeps it. Mutation: keep the expanded path on the loaded config -> red."""
    path, shown = tmp_path / "cfg.yaml", tmp_path / "shown.yaml"
    path.write_text("cache_dir: ~/mc\n", encoding="utf-8")
    shown.write_text(render_config(Config.load(path)), encoding="utf-8")
    apply_from_file(path, str(shown))
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["cache_dir"] == str(Path("~/mc"))


def test_setup_refuses_a_relative_cache_dir_before_writing(tmp_path: Path) -> None:
    """Refused when it is typed, not later on every command. Mutation: check it only when loading -> written, red."""
    path = tmp_path / "cfg.yaml"
    with pytest.raises(ConfigError, match="^invalid config: cache_dir must be an absolute path or start with ~$"):
        apply_set_updates(path, [("cache_dir", "mintd-cache")])
    assert not path.exists()


def test_apply_set_multiple_pairs_including_url(tmp_path: Path) -> None:
    """Pins the ``split('=', 1)`` behavior — URL values with `:` and `/` survive."""
    p = tmp_path / "cfg.yaml"
    cfg = apply_set_updates(
        p,
        [
            ("registry_url", "https://example.com/r.git"),
            ("cache_dir", "~/c"),
            ("author", "alice"),
        ],
    )
    assert cfg.registry_url == "https://example.com/r.git"
    assert cfg.cache_dir == Path("~/c")
    assert cfg.author == "alice"

    # Empty value clears an optional field.
    cfg2 = apply_set_updates(p, [("registry_url", "")])
    assert cfg2.registry_url is None


# --- setup --from FILE (2) -----------------------------------------------


def test_apply_from_file_replaces_wholesale(tmp_path: Path) -> None:
    target = tmp_path / "cfg.yaml"
    target.write_text("author: someone\nregistry_url: old\n")
    source = tmp_path / "new.yaml"
    source.write_text("registry_url: new\n")
    cfg = apply_from_file(target, str(source))
    # `author` reverts to default (None) — wholesale replace, not merge.
    assert cfg.author is None
    assert cfg.registry_url == "new"


def test_apply_from_file_malformed_yaml_raises(tmp_path: Path) -> None:
    target = tmp_path / "cfg.yaml"
    bad = tmp_path / "bad.yaml"
    bad.write_text("key: : :::")
    with pytest.raises(ConfigError):
        apply_from_file(target, str(bad))


def test_apply_from_stdin_success_and_tty_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stdin mode: pipe → ok; TTY → ConfigError."""
    target = tmp_path / "cfg.yaml"
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"registry_url: piped\n")))
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    cfg = apply_from_file(target, None)
    assert cfg.registry_url == "piped"
    assert "registry_url: piped" in target.read_text(encoding="utf-8")

    # When stdin is a TTY, refuse to block on user input.
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    with pytest.raises(ConfigError, match="stdin"):
        apply_from_file(target, None)


# --- validate (7) ---------------------------------------------------------


def test_validate_schema_only_when_config_invalid(tmp_path: Path) -> None:
    p = tmp_path / "bad.yaml"
    p.write_text("timeouts:\n  fast: oranges\n")
    steps = validate_config(p)
    assert [s.name for s in steps] == ["schema", "aws_profile", "s3"]
    assert steps[0].status == "fail"
    assert steps[1].status == "skipped"
    assert steps[2].status == "skipped"


def test_validate_reports_aws_profile_when_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The env var, not a Path.home monkeypatch: resolution goes through the
    # one shared_credentials_path chokepoint, whose home fallback is the
    # conftest ratchet's boom -- the env var is the injection point.
    creds = tmp_path / "credentials"
    creds.write_text("[mintd]\naws_access_key_id = AKIAEXAMPLEKEY\naws_secret_access_key = example-secret\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text("registry_url: x\n")
    steps = validate_config(cfg)
    profile_step = next(s for s in steps if s.name == "aws_profile")
    assert profile_step.status == "ok"
    # Not `"mintd" in message`: BOTH branches are status ok and both
    # messages contain "mintd" ("'mintd' profile found ..." vs "... (no
    # [mintd] section)"), so that assertion passed with the profile absent
    # and this test pinned nothing. "found" appears only on the found branch.
    assert "found" in profile_step.message, profile_step.message


def test_validate_s3_head_bucket_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # These two moto tests never patched anything credential-shaped, so they
    # read the developer's REAL ~/.aws/credentials for as long as they have
    # existed -- invisible to the conftest ratchet because the old resolver
    # inlined Path.home(). Routing through shared_credentials_path is what
    # finally surfaced it.
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text("registry_url: x\n")
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="good-bucket")
        steps = validate_config(cfg, bucket="good-bucket")
    s3_step = next(s for s in steps if s.name == "s3")
    assert s3_step.status == "ok"
    assert "200" in s3_step.message


def test_validate_s3_head_bucket_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text("registry_url: x\n")
    with mock_aws():
        # Don't create the bucket; head_bucket should report failure.
        steps = validate_config(cfg, bucket="missing-bucket")
    s3_step = next(s for s in steps if s.name == "s3")
    assert s3_step.status == "fail"
    assert "missing-bucket" in s3_step.message


@pytest.mark.parametrize(("config", "endpoint"), [
    pytest.param("registry_url: x\nstorage_endpoint: https://s3.wasabisys.com\n", "https://s3.wasabisys.com", id="storage_endpoint-set"),
    pytest.param("registry_url: x\n", None, id="no-storage_endpoint-the-AWS-default"),
])
def test_validate_s3_client_uses_config_storage_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str, endpoint: str | None,
) -> None:
    """The head_bucket client is built against the configured storage_endpoint; without one
    it gets endpoint_url=None (AWS's default), and the step names no endpoint."""
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(config)
    captured: dict = {}

    class _Client:
        def head_bucket(self, Bucket: str) -> dict:
            return {}

    class _Credentials:  # what boto3's Session.get_credentials gives: a source, and keys to read
        method = "env"

        def get_frozen_credentials(self) -> object:
            from types import SimpleNamespace

            return SimpleNamespace(access_key="AKIAEXAMPLEKEY", secret_key="example-secret", token=None)

    class _Session:  # one constructor: no named profile still builds a Session (the default chain)
        def __init__(self, profile_name: str | None = None) -> None:
            captured["profile_name"] = profile_name

        def client(self, service: str, **kwargs: object) -> _Client:
            captured.update(kwargs)
            return _Client()

        def get_credentials(self) -> _Credentials:
            return _Credentials()

    monkeypatch.setattr("boto3.Session", _Session)
    steps = validate_config(cfg, bucket="b")
    s3_step = next(s for s in steps if s.name == "s3")
    assert captured["endpoint_url"] == endpoint
    assert s3_step.status == "ok"
    assert ("via" in s3_step.message) == (endpoint is not None)
    assert endpoint is None or f"via {endpoint}" in s3_step.message


def test_validate_s3_profile_branch_uses_config_storage_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The profile-based Session client also gets the configured storage_endpoint."""
    # The env var, not a Path.home monkeypatch: resolution goes through the
    # one shared_credentials_path chokepoint, whose home fallback is the
    # conftest ratchet's boom -- the env var is the injection point.
    creds = tmp_path / "credentials"
    creds.write_text("[mintd]\naws_access_key_id = 123\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text("registry_url: x\nstorage_endpoint: https://s3.wasabisys.com\n")
    captured: dict = {}

    class _Client:
        def head_bucket(self, Bucket: str) -> dict:
            return {}

    class _Credentials:  # what boto3's Session.get_credentials gives: a source, and keys to read
        method = "env"

        def get_frozen_credentials(self) -> object:
            from types import SimpleNamespace

            return SimpleNamespace(access_key="AKIAEXAMPLEKEY", secret_key="example-secret", token=None)

    class _Session:
        def __init__(self, profile_name: str | None = None) -> None:
            captured["profile_name"] = profile_name

        def client(self, service: str, **kwargs: object) -> _Client:
            captured.update(kwargs)
            return _Client()

        def get_credentials(self) -> _Credentials:
            return _Credentials()

    monkeypatch.setattr("boto3.Session", _Session)
    steps = validate_config(cfg, bucket="b")
    s3_step = next(s for s in steps if s.name == "s3")
    assert captured["profile_name"] == "mintd"
    assert captured["endpoint_url"] == "https://s3.wasabisys.com"
    assert s3_step.status == "ok"


# --- helpers --------------------------------------------------------------


def test_parse_set_pair_handles_url_with_equals_in_value() -> None:
    key, value = parse_set_pair("registry_url=https://x/y?token=abc")
    assert key == "registry_url"
    assert value == "https://x/y?token=abc"


def test_parse_set_pair_rejects_missing_equals() -> None:
    with pytest.raises(ConfigError):
        parse_set_pair("no-equals-here")


def test_render_validation_exit_code() -> None:
    steps = [
        ValidationStep(name="schema", status="ok", message="m"),
        ValidationStep(name="aws_profile", status="ok", message="m"),
        ValidationStep(name="s3", status="fail", message="bad"),
    ]
    text, code = render_validation(steps, json_out=False)
    assert code == 1
    assert "✗ s3" in text
    assert "✓ schema" in text
    json_text, json_code = render_validation(steps, json_out=True)
    obj = _json.loads(json_text)
    assert set(obj.keys()) == {"schema", "aws_profile", "s3"}
    # Pin the per-step shape: {status, message, latency_ms}, not a bare string.
    assert obj["s3"] == {"status": "fail", "message": "bad", "latency_ms": None}
    assert obj["schema"]["status"] == "ok"
    assert json_code == 1


# --- coverage gaps from review ---------------------------------------------


def test_apply_set_dry_run_does_not_write(tmp_path: Path) -> None:
    """--dry-run validates but does not touch disk."""
    p = tmp_path / "cfg.yaml"
    cfg = apply_set_updates(p, [("registry_url", "https://x")], write=False)
    assert cfg.registry_url == "https://x"
    assert not p.exists()


def test_apply_set_dry_run_still_validates(tmp_path: Path) -> None:
    """--dry-run with invalid input still raises before any write attempt."""
    p = tmp_path / "cfg.yaml"
    with pytest.raises(ConfigError):
        apply_set_updates(p, [("unknown_field_xyz", "oranges")], write=False)
    assert not p.exists()


@pytest.mark.parametrize("raw", [b"", b" \n\t\n", b"\xef\xbb\xbf", b"# only a comment\n"])
def test_config_mapping_refuses_input_with_no_config(raw: bytes) -> None:
    """Empty, blank, a BOM alone, or only comments: refused, so `--from` can't reset the config to defaults."""
    with pytest.raises(ConfigError, match=r"^no config read from in\.yaml; nothing changed$"):
        _config_mapping(raw, "in.yaml")


@pytest.mark.parametrize("raw", [
    "registry_url: x\n".encode("utf-16"),  # with a BOM, as Windows PowerShell 5.1's `>` writes
    "registry_url: x\n".encode("utf-16-le"),  # without one: valid UTF-8, but full of NULs
    b"registry_url: caf\xe9\n",  # Latin-1
])
def test_config_mapping_refuses_bytes_that_are_not_utf8(raw: bytes) -> None:
    with pytest.raises(ConfigError, match=r"^in\.yaml isn't UTF-8; save it as UTF-8 \(in PowerShell, Out-File -Encoding utf8\)$"):
        _config_mapping(raw, "in.yaml")


@pytest.mark.parametrize("raw", [b"false\n", b"0\n", b"[]\n", b'""\n'])
def test_config_mapping_refuses_yaml_that_is_not_a_mapping(raw: bytes) -> None:
    """These once became `{}` and reset the config to defaults."""
    with pytest.raises(ConfigError, match=r"^--from source is not a YAML mapping$"):
        _config_mapping(raw, "in.yaml")


def test_config_mapping_reads_utf8_with_a_bom() -> None:
    """What PowerShell's `Out-File -Encoding utf8` writes: a BOM and CRLF line endings."""
    assert _config_mapping(b"\xef\xbb\xbfregistry_url: x\r\n", "in.yaml") == {"registry_url": "x"}


def test_apply_from_file_dry_run_does_not_write(tmp_path: Path) -> None:
    target = tmp_path / "cfg.yaml"
    source = tmp_path / "src.yaml"
    source.write_text("registry_url: x\n")
    cfg = apply_from_file(target, str(source), write=False)
    assert cfg.registry_url == "x"
    assert not target.exists()


def test_apply_from_file_rejects_non_mapping_yaml(tmp_path: Path) -> None:
    """A top-level list (or string) in the --from source is rejected
    with a clear error, rather than crashing Pydantic with confusing
    'list has no items() method' tracebacks."""
    target = tmp_path / "cfg.yaml"
    bad = tmp_path / "bad.yaml"
    bad.write_text("[1, 2, 3]\n")
    with pytest.raises(ConfigError, match="mapping"):
        apply_from_file(target, str(bad))


def test_apply_set_rejects_non_mapping_existing_config(tmp_path: Path) -> None:
    """If the existing config file is corrupted (top-level non-mapping),
    apply_set_updates refuses to merge rather than crashing mid-flight."""
    p = tmp_path / "cfg.yaml"
    p.write_text("just a string\n")
    with pytest.raises(ConfigError, match="mapping"):
        apply_set_updates(p, [("registry_url", "x")])


def test_validate_happy_path_no_bucket_skips_s3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The common case: schema ok + aws_profile ok + s3 skipped (no bucket)."""
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLEKEY")  # credentials to find: without them the profile step fails
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "example-secret")
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text("registry_url: x\n")
    steps = validate_config(cfg)
    assert [s.status for s in steps] == ["ok", "ok", "skipped"]
    s3_step = next(s for s in steps if s.name == "s3")
    assert "--bucket" in s3_step.message


def test_apply_set_resolves_default_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When config_path=None, apply_set_updates writes to MINTD_CONFIG_DIR
    (verifies the _resolve_path / _default_config_path integration)."""
    monkeypatch.setenv("MINTD_CONFIG_DIR", str(tmp_path))
    cfg = apply_set_updates(None, [("registry_url", "https://x")])
    assert cfg.registry_url == "https://x"
    assert (tmp_path / "config.yaml").exists()


# --- interactive setup + v1 migration hint ---------------------------------


def test_apply_from_file_v1_config_surfaces_migration_hint(tmp_path: Path) -> None:
    """A legacy v1 mintd config has top-level keys like `registry`, `storage`,
    `tools`. The unknown-key error must mention v1→v2 migration so users
    aren't stuck."""
    target = tmp_path / "cfg.yaml"
    v1 = tmp_path / "v1.yaml"
    v1.write_text(
        "registry:\n  url: https://example.com/r.git\n"
        "storage:\n  bucket_prefix: foo\n"
        "tools:\n  stata:\n    executable: ''\n"
    )
    with pytest.raises(ConfigError, match="unknown config keys") as exc:
        apply_from_file(target, str(v1))
    assert "this looks like a v1 mintd config" in (exc.value.hint or "")
    assert "mintd config setup --migrate-v1 FILE" in (exc.value.hint or "")


def _scripted_prompt(*values: str):
    """Return a prompt_fn that yields ``values`` in order, then empty strings.
    Lets tests script only the prompts they care about without breaking when
    Config grows fields. Past 40 prompts it answers EOF, so a prompt asked
    forever fails instead of hanging."""
    import itertools

    seq = itertools.chain(iter(values), itertools.repeat("", 40 - len(values)))

    def prompt(_msg: str) -> str:
        try:
            return next(seq)
        except StopIteration:
            raise EOFError from None

    return prompt


def test_interactive_setup_walks_each_field(tmp_path: Path) -> None:
    """The wizard prompts for every Config field in order; empty input keeps
    the current value; a typed value updates it."""
    p = tmp_path / "cfg.yaml"
    p.write_text("author: existing-author\n")

    cfg = interactive_setup(
        p,
        prompt_fn=_scripted_prompt("https://example.com/r.git"),
        aws_credentials_path=tmp_path / "aws-credentials",
    )
    assert cfg.registry_url == "https://example.com/r.git"
    assert cfg.author == "existing-author"          # carried over from existing
    written = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert written["registry_url"] == "https://example.com/r.git"


def test_interactive_setup_dry_run_does_not_write(tmp_path: Path) -> None:
    p = tmp_path / "cfg.yaml"
    cfg = interactive_setup(
        p, write=False, prompt_fn=_scripted_prompt("https://x"),
        aws_credentials_path=tmp_path / "aws-credentials",
    )
    assert cfg.registry_url == "https://x"
    assert not p.exists()


def test_interactive_setup_strips_v1_keys_from_existing(tmp_path: Path) -> None:
    """If the existing file is a v1 config, the wizard drops the unknown
    top-level keys before prompting, so the user isn't blocked by stale
    v1 fields that v2 doesn't model."""
    p = tmp_path / "cfg.yaml"
    p.write_text(
        "defaults:\n  author: Maurice\n"
        "registry:\n  url: https://old.example/r.git\n"
        "registry_url: https://new.example/r.git\n"
    )
    cfg = interactive_setup(
        p, prompt_fn=_scripted_prompt(),
        aws_credentials_path=tmp_path / "aws-credentials",
    )
    assert cfg.registry_url == "https://new.example/r.git"
    written = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert "defaults" not in written
    assert "registry" not in written


def test_interactive_setup_abort_raises_config_error(tmp_path: Path) -> None:
    p = tmp_path / "cfg.yaml"

    def kbi(_msg: str) -> str:
        raise KeyboardInterrupt

    with pytest.raises(ConfigError, match="aborted"):
        interactive_setup(p, prompt_fn=kbi)
    assert not p.exists()


def test_interactive_setup_captures_aws_credentials_when_mintd_missing(
    tmp_path: Path,
) -> None:
    """Slice 30: when ~/.aws/credentials lacks [mintd], the wizard
    offers to capture access keys and writes them to the (test-isolated)
    credentials file with mode 0600."""
    import configparser
    import os
    import stat
    p = tmp_path / "cfg.yaml"
    creds = tmp_path / "aws-credentials"  # known not to have [mintd]

    # Scripted: empties for the 12 prompts (timeouts is two), then "y" to accept the
    # credential prompt, then access key, then secret. Pad with extra
    # empties so the scripted iterator can't undershoot if Config
    # gains fields later.
    import itertools
    config_field_count = 12
    answers = ([""] * config_field_count) + ["y", "AKIA0001", "secret-1"]
    seq = itertools.chain(iter(answers), itertools.repeat("", 40))  # bounded: asked forever fails, not hangs

    def prompt(_msg: str) -> str:
        return next(seq)

    interactive_setup(
        p,
        prompt_fn=prompt,
        aws_credentials_path=creds,
    )
    assert creds.is_file()
    # POSIX mode bits only — Windows uses ACLs (see the note in
    # test_aws_credentials + project_windows_support_followup).
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(creds).st_mode) == 0o600
    cp = configparser.ConfigParser()
    cp.read(creds)
    assert cp.get("mintd", "aws_access_key_id") == "AKIA0001"
    assert cp.get("mintd", "aws_secret_access_key") == "secret-1"


def test_setup_credentials_write_failure_reports_an_error_not_a_traceback(
    tmp_path: Path, monkeypatch
) -> None:
    """A full-disk / permission failure writing ~/.aws/credentials must arrive
    as a ConfigError the CLI already renders — it used to escape
    config_ops.py's ``except CredentialsWriteError`` and cli.main's three
    ``except`` clauses as a bare traceback."""
    import configparser
    import itertools

    p = tmp_path / "cfg.yaml"
    creds = tmp_path / "aws-credentials"

    answers = ([""] * 12) + ["y", "AKIA0001", "secret-1"]
    seq = itertools.chain(iter(answers), itertools.repeat("", 40))

    def prompt(_msg: str) -> str:
        return next(seq)

    # Inject below write_profile (the function under repair), at the stdlib
    # writer. It cannot collide with the config.yaml write, which is YAML via
    # _atomic_write_yaml, nor with has_profile, which only reads.
    def boom(self, fp, space_around_delimiters=True):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(configparser.RawConfigParser, "write", boom)

    with pytest.raises(ConfigError, match="could not write") as ei:
        interactive_setup(p, prompt_fn=prompt, aws_credentials_path=creds)
    assert "was not modified" in str(ei.value)


def test_interactive_setup_skips_aws_when_mintd_already_present(
    tmp_path: Path,
) -> None:
    """If [mintd] already exists, the wizard doesn't re-prompt or rewrite."""
    p = tmp_path / "cfg.yaml"
    creds = tmp_path / "aws-credentials"
    creds.write_text(
        "[mintd]\naws_access_key_id = EXISTING\naws_secret_access_key = sk-existing\n"
    )
    interactive_setup(
        p,
        prompt_fn=_scripted_prompt(),
        aws_credentials_path=creds,
    )
    # Untouched
    body = creds.read_text()
    assert "EXISTING" in body
    assert "sk-existing" in body


def test_interactive_setup_default_creds_path_honours_the_redirect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no explicit aws_credentials_path, the wizard resolves the SAME
    file every reader does: $AWS_SHARED_CREDENTIALS_FILE when set.

    It used to call default_credentials_path() -- the home file -- so under a
    sandbox that redirects the env var, setup prompted for keys and wrote
    them where boto3, dvc and aws_profile_name would never look: setup
    "succeeded" into a file nothing reads. Here the redirected file already
    holds [mintd], so a correctly-routed wizard skips the prompt entirely;
    the mis-routed one consults the home fallback, which is the conftest
    ratchet's boom.

    Mutation: wizard back to `aws_credentials_path or
    default_credentials_path()` -> this test errors on the ratchet.
    """
    p = tmp_path / "cfg.yaml"
    creds = tmp_path / "redirected-credentials"
    creds.write_text(
        "[mintd]\naws_access_key_id = EXISTING\naws_secret_access_key = sk\n"
    )
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))

    interactive_setup(p, prompt_fn=_scripted_prompt())

    assert "EXISTING" in creds.read_text()


# --- v1 → v2 migration -----------------------------------------------------


def test_migrate_v1_to_v2_full_mapping() -> None:
    """Every v1 field with a v2 equivalent is mapped; unmapped fields drop."""
    v1 = {
        "defaults": {"author": "Maurice", "organization": "Lab"},
        "platform": {"os": "macos"},
        "registry": {
            "url": "https://github.com/x/r",
            "org": "x",
            "admin_team": "admins",
            "researcher_team": "all",
            "default_branch": "main",
        },
        "storage": {
            "endpoint": "https://s3.wasabisys.com",
            "bucket_prefix": "lab-bucket",
            "region": "us-east-1",
            "cache_type": "reflink",
            "versioning": True,
            "provider": "s3",
        },
        "tools": {
            "github_cli": {"installed": True},
            "stata": {"detected_path": "stata-mp", "executable": ""},
        },
    }
    v2 = migrate_v1_to_v2(v1)
    assert v2 == {
        "author": "Maurice",
        "organization": "Lab",
        "registry_url": "https://github.com/x/r",
        "registry_org": "x",
        "admin_team": "admins",
        "researcher_team": "all",
        "storage_endpoint": "https://s3.wasabisys.com",
        "storage_bucket_prefix": "lab-bucket",
        "stata_executable": "stata-mp",
    }


def test_migrate_v1_already_v2_fields_pass_through() -> None:
    """If the source already has v2-shaped keys, preserve them (don't drop)."""
    v1 = {"registry_url": "https://new", "author": "alice"}
    assert migrate_v1_to_v2(v1) == {
        "registry_url": "https://new",
        "author": "alice",
    }


def test_migrate_v1_stata_falls_back_to_executable() -> None:
    """When `detected_path` is empty, `executable` is used."""
    v1 = {"tools": {"stata": {"detected_path": "", "executable": "StataMP.exe"}}}
    assert migrate_v1_to_v2(v1) == {"stata_executable": "StataMP.exe"}


def test_apply_migrate_v1_writes_translated_config(tmp_path: Path) -> None:
    src = tmp_path / "v1.yaml"
    src.write_text(
        "registry:\n  url: https://example.com/r.git\n  org: lab\n"
        "storage:\n  endpoint: https://s3.wasabisys.com\n"
    )
    target = tmp_path / "cfg.yaml"
    cfg = apply_migrate_v1(target, str(src))
    assert cfg.registry_url == "https://example.com/r.git"
    assert cfg.registry_org == "lab"
    assert cfg.storage_endpoint == "https://s3.wasabisys.com"
    assert "registry:" not in target.read_text(encoding="utf-8")  # v1 shape NOT preserved
    assert "registry_url: https://example.com/r.git" in target.read_text(encoding="utf-8")


def test_apply_migrate_v1_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        apply_migrate_v1(tmp_path / "cfg.yaml", str(tmp_path / "missing.yaml"))


def test_apply_migrate_v1_dry_run_does_not_write(tmp_path: Path) -> None:
    src = tmp_path / "v1.yaml"
    src.write_text("registry:\n  url: https://x\n")
    target = tmp_path / "cfg.yaml"
    cfg = apply_migrate_v1(target, str(src), write=False)
    assert cfg.registry_url == "https://x"
    assert not target.exists()


# --- what setup asks, and a bad answer asked again at its own prompt ------

from mintd._config import Timeouts  # noqa: E402
from mintd.config_ops import _SETUP_SKIP_FIELDS  # noqa: E402

_URL = "https://example.org/catalog.git"
# The prompts in order: every Config field but the skipped one, with timeouts as its two parts.
_LABELS = [
    label
    for name in Config.model_fields if name not in _SETUP_SKIP_FIELDS
    for label in ([f"timeouts.{p}" for p in Timeouts.model_fields] if name == "timeouts" else [name])
]


def _description(label: str) -> str | None:
    group, _, part = label.partition(".")
    return (Timeouts.model_fields[part] if part else Config.model_fields[group]).description


@pytest.fixture
def creds(tmp_path: Path) -> Path:
    """A credentials file that has [mintd], so setup asks for no keys."""
    path = tmp_path / "aws-credentials"
    path.write_text("[mintd]\naws_access_key_id = x\naws_secret_access_key = y\n")
    return path


def _recording_prompt(capsys: pytest.CaptureFixture[str], *answers: str, limit: int = 40):
    """A prompt_fn giving ``answers``, then returns; past ``limit`` prompts it
    answers EOF, so a prompt asked forever fails instead of hanging. ``seen``
    holds (what was printed since the last prompt, the prompt)."""
    import itertools

    seq = itertools.chain(iter(answers), itertools.repeat(""))
    seen: list[tuple[str, str]] = []

    def prompt(msg: str) -> str:
        if len(seen) >= limit:
            raise EOFError
        seen.append((capsys.readouterr().out, msg))
        return next(seq)

    return prompt, seen


def _labels(seen: list[tuple[str, str]]) -> list[str]:
    return [msg.split(" [", 1)[0].strip() for _, msg in seen]


def test_every_prompted_field_says_what_it_is_and_whether_it_is_required() -> None:
    """Mutation: drop a field's description, or one that says neither -> red."""
    for label in _LABELS:
        text = _description(label)
        assert text and ("Required" in text or "Optional" in text), label


def test_each_prompt_follows_its_fields_description_and_shows_no_mapping(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], creds: Path,
) -> None:
    p = tmp_path / "cfg.yaml"
    p.write_text("timeouts:\n  fast: 45\n  transfer: 600\n")
    prompt, seen = _recording_prompt(capsys)
    interactive_setup(p, prompt_fn=prompt, aws_credentials_path=creds)
    assert _labels(seen) == _LABELS
    for (printed, _), label in zip(seen, _LABELS, strict=True):
        assert printed.rstrip("\n").endswith(f"  {_description(label)}"), label
    assert not any("{" in msg for _, msg in seen)
    assert seen[2][1] == "  timeouts.fast [45]: " and seen[3][1] == "  timeouts.transfer [600]: "


def test_a_bad_answer_is_asked_again_at_its_own_prompt_and_nothing_is_lost(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], creds: Path,
) -> None:
    """Mutations: check only at the end, or keep the answer without asking
    again -> red."""
    p = tmp_path / "cfg.yaml"
    prompt, seen = _recording_prompt(capsys, _URL, "", "abc", "60", "", "Example Author")
    interactive_setup(p, prompt_fn=prompt, aws_credentials_path=creds)
    assert _labels(seen)[:6] == ["registry_url", "cache_dir", "timeouts.fast", "timeouts.fast", "timeouts.transfer", "author"]
    error = seen[3][0]
    assert "timeouts.fast: Input should be a valid number" in error and "try again" in error
    assert "errors.pydantic.dev" not in error
    saved = Config.load(p)
    assert (saved.registry_url, saved.timeouts.fast, saved.author) == (_URL, 60.0, "Example Author")


@pytest.mark.parametrize(("text", "fast"), [(None, 30.0), ("timeouts:\n  fast: null\n", None)])
def test_return_at_a_timeouts_part_keeps_the_files_value_or_its_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], creds: Path, text: str | None, fast: float | None,
) -> None:
    """Mutation: pass "" for an unset part -> asked forever, red."""
    p = tmp_path / "cfg.yaml"
    if text:
        p.write_text(text)
    prompt, _ = _recording_prompt(capsys)
    cfg = interactive_setup(p, prompt_fn=prompt, aws_credentials_path=creds)
    assert cfg.timeouts.fast == fast and Config.load(p).timeouts.fast == fast  # and so on disk


@pytest.mark.parametrize(("text", "cleared"), [
    pytest.param("timeouts:\n  fast: oranges\n", lambda c: c.timeouts.fast == 30.0, id="fast-back-to-its-default"),
    pytest.param("timeouts:\n  transfer: oranges\n", lambda c: c.timeouts.transfer is None, id="transfer-unset"),
    pytest.param("organization: [1, 2]\n", lambda c: c.organization is None, id="a-top-level-field"),
])
def test_return_clears_a_value_in_the_file_that_is_not_valid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], creds: Path, text: str, cleared,
) -> None:
    """As the banner says, an empty answer clears an optional field: here, one whose
    value can't be kept. Mutation: keep it, or ask again forever -> red."""
    p = tmp_path / "cfg.yaml"
    p.write_text(f"registry_url: {_URL}\nauthor: Example Author\n{text}")
    prompt, seen = _recording_prompt(capsys)
    cfg = interactive_setup(p, prompt_fn=prompt, aws_credentials_path=creds)
    assert cleared(cfg) and cleared(Config.load(p))
    assert (cfg.registry_url, cfg.author) == (_URL, "Example Author")
    assert len(seen) == len(_LABELS) and any("; cleared" in printed for printed, _ in seen)


def test_a_bad_value_in_the_file_is_replaced_by_a_typed_answer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], creds: Path,
) -> None:
    p = tmp_path / "cfg.yaml"
    p.write_text(f"registry_url: {_URL}\ntimeouts:\n  fast: oranges\n")
    prompt, _ = _recording_prompt(capsys, "", "", "45")
    assert interactive_setup(p, prompt_fn=prompt, aws_credentials_path=creds).timeouts.fast == 45.0


@pytest.mark.parametrize("bad", ["0", "-1", "nan", "inf"])
def test_a_timeout_must_be_a_finite_number_above_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], creds: Path, bad: str,
) -> None:
    """At the prompt, through --set, and in a file. Mutation: drop the bounds -> red."""
    p = tmp_path / "cfg.yaml"
    prompt, seen = _recording_prompt(capsys, "", "", bad, "60")
    assert interactive_setup(p, prompt_fn=prompt, aws_credentials_path=creds).timeouts.fast == 60.0
    assert _labels(seen)[2:4] == ["timeouts.fast", "timeouts.fast"] and "try again" in seen[3][0]
    with pytest.raises(ConfigError, match=r"invalid config: timeouts\.transfer: Input should be"):
        apply_set_updates(p, [("timeouts.transfer", bad)])
    p.write_text(f"timeouts:\n  fast: {bad}\n")
    with pytest.raises(ConfigError, match=r"timeouts\.fast: Input should be"):
        Config.load(p)


def test_an_endless_bad_answer_gives_up_and_writes_nothing(tmp_path: Path, creds: Path) -> None:
    """`yes | mintd config setup`: "y" can't be a cache_dir (it isn't absolute). Mutation: ask forever -> red
    (the source answers EOF after 50, which would also abort, after 49 asks)."""
    p = tmp_path / "cfg.yaml"
    asked: list[str] = []

    def yes(msg: str) -> str:
        asked.append(msg)
        if len(asked) > 50:
            raise EOFError
        return "y"

    with pytest.raises(ConfigError, match="interactive setup aborted") as ei:
        interactive_setup(p, prompt_fn=yes, aws_credentials_path=creds)
    assert [m.split(" [")[0].strip() for m in asked] == ["registry_url"] + ["cache_dir"] * 5
    assert "cache_dir" in ei.value.hint
    assert not p.exists()


def test_a_timeouts_that_is_not_a_mapping_starts_from_the_defaults(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], creds: Path,
) -> None:
    """Mutation: drop the notice -> red."""
    p = tmp_path / "cfg.yaml"
    p.write_text("timeouts: 60\n")
    prompt, seen = _recording_prompt(capsys)
    cfg = interactive_setup(p, prompt_fn=prompt, aws_credentials_path=creds)
    assert f"timeouts in {p} isn't a mapping (60); starting from the defaults" in seen[2][0]
    assert (seen[2][1], seen[3][1]) == ("  timeouts.fast [30.0]: ", "  timeouts.transfer [(unset)]: ")
    assert cfg.timeouts == Timeouts()


def test_eof_at_a_second_ask_aborts_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], creds: Path,
) -> None:
    p = tmp_path / "cfg.yaml"
    prompt, _ = _recording_prompt(capsys, _URL, "", "abc", limit=3)
    with pytest.raises(ConfigError, match="interactive setup aborted"):
        interactive_setup(p, prompt_fn=prompt, aws_credentials_path=creds)
    assert not p.exists()


def test_set_takes_each_timeouts_part(tmp_path: Path) -> None:
    """Mutation: drop the dotted-key mapping -> red."""
    p = tmp_path / "cfg.yaml"
    p.write_text("timeouts: 60\n")  # not a mapping: --set starts the parts afresh
    apply_set_updates(p, [("timeouts.fast", "60")])
    assert yaml.safe_load(p.read_text(encoding="utf-8"))["timeouts"] == {"fast": 60.0}
    apply_set_updates(p, [("timeouts.transfer", "600")])
    assert Config.load(p).timeouts == Timeouts(fast=60.0, transfer=600.0)
    apply_set_updates(p, [("timeouts.fast", "")])  # cleared: back to its default
    assert Config.load(p).timeouts == Timeouts(fast=30.0, transfer=600.0)


def test_set_of_an_unknown_dotted_key_names_the_keys_it_takes(tmp_path: Path) -> None:
    p = tmp_path / "cfg.yaml"
    with pytest.raises(ConfigError, match=r"unknown config keys: \['timeouts.other'\]") as ei:
        apply_set_updates(p, [("timeouts.other", "1")])
    assert "timeouts.fast" in ei.value.hint and "registry_url" in ei.value.hint
    assert not p.exists()


def test_set_of_timeouts_alone_gets_the_plain_error_and_names_its_parts(tmp_path: Path) -> None:
    """Mutation: _validate_data back to str(e) -> red."""
    p = tmp_path / "cfg.yaml"
    with pytest.raises(ConfigError) as ei:
        apply_set_updates(p, [("timeouts", "600")])
    assert "invalid config: timeouts: Input should be a valid dictionary" in str(ei.value)
    assert "errors.pydantic.dev" not in str(ei.value)
    assert "--set timeouts.fast=" in ei.value.hint


def test_set_of_timeouts_on_a_v1_file_keeps_both_hints(tmp_path: Path) -> None:
    """--set timeouts=5 on a v1 file printed only the timeouts hint: the
    re-raise dropped the v1 advice.

    Mutation: the re-raise back to the timeouts hint alone -> red."""
    p = tmp_path / "cfg.yaml"
    p.write_text("storage:\n  bucket_prefix: foo\n")
    with pytest.raises(ConfigError) as ei:
        apply_set_updates(p, [("timeouts", "5")])
    hint = (ei.value.hint or "").splitlines()
    assert "this looks like a v1 mintd config" in hint
    assert "set its parts: --set timeouts.fast=… or --set timeouts.transfer=…" in hint


def test_from_a_file_with_a_bad_value_gets_the_plain_error(tmp_path: Path) -> None:
    source = tmp_path / "source.yaml"
    source.write_text("timeouts:\n  fast: oranges\n")
    with pytest.raises(ConfigError) as ei:
        apply_from_file(tmp_path / "cfg.yaml", str(source))
    assert "invalid config: timeouts.fast: Input should be a valid number" in str(ei.value)
    assert "errors.pydantic.dev" not in str(ei.value)


def test_from_a_file_with_a_key_this_mintd_doesnt_know_saves_the_rest(tmp_path: Path, caplog) -> None:
    """The lab's settings file may gain a key only a newer mintd reads:
    `--from` refused the whole file. It now saves the settings it knows, and
    the warning names the key.

    Mutation: `_check_unknown_keys` refusing any unknown key again -> red."""
    from mintd import _config

    source = tmp_path / "lab.yaml"
    source.write_text("registry_url: https://example.org/r.git\nendpoint_allowlist: [https://s3.example.org]\n")
    target = tmp_path / "cfg.yaml"
    _config._warn_once.cache_clear()
    apply_from_file(target, str(source))
    assert yaml.safe_load(target.read_text(encoding="utf-8")) == {
        "registry_url": "https://example.org/r.git", "timeouts": {"fast": 30.0},
    }
    assert "doesn't know: endpoint_allowlist" in caplog.text


@pytest.mark.parametrize("how", ["--set", "interactive"])
@pytest.mark.parametrize(("extra", "named"), [
    ("endpoint_allowlist: [https://u:SECRET@s3.example.org]\n", "endpoint_allowlist"),
    ("timeouts:\n  fast: 10\n  upload: SECRET\n", "timeouts.upload"),
])
def test_setup_wont_save_over_a_key_this_mintd_doesnt_know(tmp_path: Path, how: str, extra: str, named: str) -> None:
    """Setup writes the file back from the settings this mintd knows, so it
    would drop a newer mintd's key, top-level or inside `timeouts:`. `--set`
    and the interactive setup refuse, naming the key and never its value, and
    leave the file as it was; the interactive one asks nothing first.

    Mutations: drop either refusal; drop the `timeouts:` names -> red."""
    def asked(text: str) -> str:
        raise AssertionError(f"asked {text!r}")

    p = tmp_path / "cfg.yaml"
    before = "author: Ann\n" + extra
    p.write_text(before, encoding="utf-8")
    with pytest.raises(ConfigError) as ei:
        if how == "--set":
            apply_set_updates(p, [("organization", "Lab")])
        else:
            interactive_setup(p, prompt_fn=asked, aws_credentials_path=tmp_path / "aws-credentials")
    assert str(ei.value) == f"{p} has config keys this mintd doesn't know: {named}; saving would drop them"
    assert "SECRET" not in f"{ei.value} {ei.value.hint}"
    assert p.read_text(encoding="utf-8") == before


def test_a_bad_file_reads_the_same_for_every_command(tmp_path: Path) -> None:
    p = tmp_path / "cfg.yaml"
    p.write_text("timeouts:\n  fast: oranges\n")
    with pytest.raises(ConfigError) as ei:
        Config.load(p)
    assert "timeouts.fast: Input should be a valid number" in str(ei.value)
    assert "errors.pydantic.dev" not in str(ei.value)
    assert "mintd config setup" in ei.value.hint and "--set <field>=" in ei.value.hint  # what fixes it


# A URL in the config can carry a token or a password. The file keeps it; nothing mintd prints shows it.
_REGISTRY = "https://x-access-token:SEKRET#1@e.com/r.git"  # a "#" in the password: urlsplit's netloc stops there
_ENDPOINT = "https://AKIAEXAMPLE:SEKRET2@s3.example.com"


@pytest.mark.parametrize("value, expected", [
    (_REGISTRY, "https://e.com/r.git"),
    ("https://u:p@SEKRET@e.com/r.git", "https://e.com/r.git"),  # an unencoded "@" in the password
    ("https://user:SEKRET@[::1]:8443/r.git", "https://[::1]:8443/r.git"),  # an IPv6 host keeps its brackets and port
    (repr("https://SEKRETTOKEN@e.com/r.git"), "'https://e.com/r.git'"),  # a token, quoted: the backstop takes it
    ("u:SEKRET@host:repo.git", "u@host:repo.git"),
    ("git@github.com:o/r.git", "git@github.com:o/r.git"),
    ("jane@example.edu", "jane@example.edu"),
    (30.0, "30.0"),
])
def test_a_shown_config_value_has_no_credentials_and_keeps_the_rest(value: object, expected: str) -> None:
    """Mutation: drop _credentials_out from `shown` -> the "#" and "@" cases red; drop strip_userinfo -> the
    quoted token red."""
    from mintd.config_ops import shown

    assert shown(value) == expected


@pytest.mark.parametrize("json_out", [False, True])
def test_a_config_rendered_for_display_shows_no_url_credentials(json_out: bool) -> None:
    """`config show` and setup's echo print this; the file is written without for_display, so it keeps them.
    Mutation: skip `shown` for a top-level string -> red."""
    cfg = Config(registry_url=_REGISTRY, storage_endpoint=_ENDPOINT, author="Jane Doe")
    out = render_config(cfg, json_out=json_out, for_display=True)
    assert "SEKRET" not in out
    assert "https://e.com/r.git" in out and "https://s3.example.com" in out and "Jane Doe" in out
    assert _REGISTRY in render_config(cfg, json_out=json_out)  # what setup writes


def test_setup_prompts_show_no_url_credentials(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], creds: Path,
) -> None:
    """Mutation: print the current value with str() at the prompt -> red."""
    p = tmp_path / "cfg.yaml"
    p.write_text(f"registry_url: '{_REGISTRY}'\nstorage_endpoint: {_ENDPOINT}\n")
    prompt, seen = _recording_prompt(capsys)
    interactive_setup(p, prompt_fn=prompt, aws_credentials_path=creds)
    assert "  registry_url [https://e.com/r.git]: " in [msg for _, msg in seen]
    assert "  storage_endpoint [https://s3.example.com]: " in [msg for _, msg in seen]
    assert not any("SEKRET" in printed or "SEKRET" in msg for printed, msg in seen)


def test_return_at_a_redacted_prompt_saves_the_real_url(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], creds: Path,
) -> None:
    """The prompt shows the URL without its credentials; return keeps the URL with them.
    Mutation: keep the shown value on return -> red."""
    p = tmp_path / "cfg.yaml"
    p.write_text(f"registry_url: '{_REGISTRY}'\nstorage_endpoint: {_ENDPOINT}\n")
    prompt, _ = _recording_prompt(capsys)
    cfg = interactive_setup(p, prompt_fn=prompt, aws_credentials_path=creds)
    assert (cfg.registry_url, cfg.storage_endpoint) == (_REGISTRY, _ENDPOINT)
    written = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert (written["registry_url"], written["storage_endpoint"]) == (_REGISTRY, _ENDPOINT)


@pytest.mark.parametrize(("timeouts", "printed"), [
    ("https://u:SEKRET@e.com/x", "'https://e.com/x'"),
    ("https://SEKRETTOKEN@e.com/x", "'https://e.com/x'"),
    ("'https://SEKRET#1@e.com/x'", "'https://e.com/x'"),
    ("'https://tok@SEKRET@e.com/x'", "'https://e.com/x'"),
    ("['https://u:p#SEKRET1@a.com/r', 'https://u:p#SEKRET2@b.com/r']", "['https://a.com/r', 'https://b.com/r']"),
    ("['https://SEKRET#1@a.com/r']", "['https://a.com/r']"),
])
def test_a_timeouts_that_is_a_url_shows_no_credentials_in_the_notice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], creds: Path, timeouts: str, printed: str,
) -> None:
    """Masked before it is quoted, each string in a list too. Mutations: print the value with !r -> red; mask
    the quoted text (`shown(repr(...))`) -> the "#", "@@" and list cases red."""
    p = tmp_path / "cfg.yaml"
    p.write_text(f"timeouts: {timeouts}\n")
    prompt, seen = _recording_prompt(capsys)
    interactive_setup(p, prompt_fn=prompt, aws_credentials_path=creds)
    assert f"timeouts in {p} isn't a mapping ({printed}); starting from the defaults" in seen[2][0]
    assert "SEKRET" not in seen[2][0]


@pytest.mark.parametrize(("saved", "kept"), [(_REGISTRY, True), ("https://e.com/r.git", False)])
def test_the_masked_url_typed_back_keeps_the_saved_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], creds: Path, saved: str, kept: bool,
) -> None:
    """The prompt shows `https://e.com/r.git`; typing that back most likely means "no change", so a saved URL with
    credentials is kept, and one line says how to drop them. A saved URL without any is just itself, no line.
    Mutations: save the typed text -> the token is gone, red; drop the `!= str(current)` guard -> a line for a
    URL with nothing to keep, red."""
    p = tmp_path / "cfg.yaml"
    p.write_text(f"registry_url: '{saved}'\n")
    prompt, seen = _recording_prompt(capsys, "https://e.com/r.git")
    interactive_setup(p, prompt_fn=prompt, aws_credentials_path=creds)
    assert yaml.safe_load(p.read_text(encoding="utf-8"))["registry_url"] == saved
    line = ("  kept the credentials saved in registry_url; to drop them: "
            "mintd config setup --set registry_url=https://e.com/r.git")
    assert any(line in printed for printed, _ in seen) is kept


@pytest.mark.parametrize("how", ["from", "migrate-v1"])
def test_from_and_migrate_v1_write_the_real_url_and_echo_it_masked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], how: str,
) -> None:
    """Mutation: write the display render (`for_display=True`) in apply_from_file or apply_migrate_v1 -> red."""
    from mintd import cli

    src = tmp_path / "source.yaml"
    src.write_text(yaml.safe_dump({"registry_url": _REGISTRY, "storage_endpoint": _ENDPOINT} if how == "from"
                                  else {"registry": {"url": _REGISTRY}, "storage": {"endpoint": _ENDPOINT}}))
    p = tmp_path / "cfg.yaml"
    assert cli.main(["config", "setup", "--path", str(p), f"--{how}", str(src)]) == 0
    assert "SEKRET" not in capsys.readouterr().out
    written = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert (written["registry_url"], written["storage_endpoint"]) == (_REGISTRY, _ENDPOINT)


@pytest.mark.parametrize("dry_run", [False, True])
def test_setup_echoes_the_config_without_url_credentials_and_writes_them(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], dry_run: bool,
) -> None:
    """Mutation: echo the config without for_display -> red."""
    from mintd import cli

    p = tmp_path / "cfg.yaml"
    args = ["config", "setup", "--path", str(p), "--set", f"registry_url={_REGISTRY}",
            "--set", f"storage_endpoint={_ENDPOINT}", *(["--dry-run"] if dry_run else [])]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "SEKRET" not in out and "registry_url: https://e.com/r.git" in out
    assert dry_run or yaml.safe_load(p.read_text(encoding="utf-8"))["registry_url"] == _REGISTRY
