"""`mintd config validate` checks what every S3 command needs: credentials that load,
and the configured bucket. Made-up keys and buckets only; nothing reaches AWS
(moto stands in for S3, and the instance metadata service is off)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from mintd import _s3, cli
from mintd.config_ops import ValidationStep, render_validation, validate_config
from mintd.errors import MintdError

_KEY, _SECRET, _TOKEN = "AKIAEXAMPLEKEY", "example-secret-value", "example-session-token"


@pytest.fixture
def aws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """No credentials anywhere: no AWS variables, AWS files at paths of the test's own,
    no instance metadata service, and a HOME of its own (the SSO token cache)."""
    for var in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
                "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_ROLE_ARN", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
                "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    aws_dir = tmp_path / "aws"
    aws_dir.mkdir()
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(aws_dir / "credentials"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(aws_dir / "config"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    return aws_dir


def _env_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", _KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", _SECRET)
    monkeypatch.setenv("AWS_SESSION_TOKEN", _TOKEN)


def _config(tmp_path: Path, text: str = "registry_url: https://example.org/catalog.git\n") -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    return path


def _steps(path: Path, **kw: object) -> dict[str, ValidationStep]:
    return {s.name: s for s in validate_config(path, **kw)}  # type: ignore[arg-type]


# --- loading the credentials ---------------------------------------------------


def _hint(where: str) -> str:
    return (f"run mintd config setup to add your lab keys\nthey go in a [mintd] section of {where}\n"
            "or export AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY")


def test_no_credentials_are_found(aws: Path) -> None:
    """The hint is one idea a line, and names the file AWS_SHARED_CREDENTIALS_FILE points at.
    Mutation: take get_credentials() returning None as found -> red."""
    with pytest.raises(MintdError, match="no AWS credentials were found") as raised:
        _s3.load_credentials({}, None)
    assert raised.value.hint == _hint(str(aws / "credentials"))


def _home_file(aws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """boto3 reads the home file: the test's own HOME (USERPROFILE on Windows), never the developer's."""
    monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE")
    monkeypatch.setenv("USERPROFILE", str(aws.parent / "home"))


def test_the_hint_says_the_default_file_as_home_relative(aws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The default file reads as ~/.aws/credentials, named without asking for its path (conftest makes that call
    fail), and every hint line stays short. Mutation: always show the full path -> red."""
    _home_file(aws, monkeypatch)
    with pytest.raises(MintdError) as raised:
        _s3.load_credentials({}, None)
    assert raised.value.hint == _hint("~/.aws/credentials")
    assert max(len(line) for line in _hint("~/.aws/credentials").splitlines()) <= 70


@pytest.mark.parametrize("section", [
    pytest.param(f"aws_access_key_id = {_KEY}\naws_secret_access_key =\n", id="blank-secret"),
    pytest.param("aws_access_key_id =\naws_secret_access_key =\n", id="both-blank"),
    pytest.param(f"aws_access_key_id = {_KEY}\n", id="no-secret-line"),
])
def test_a_mintd_profile_without_both_keys_fails(aws: Path, section: str) -> None:
    """botocore returns blank keys without raising; a key with no secret is partial.
    Mutation: drop the blank check -> the blank cases pass, red."""
    (aws / "credentials").write_text(f"[mintd]\n{section}")
    with pytest.raises(MintdError) as raised:
        _s3.load_credentials({}, "mintd")
    assert _KEY not in str(raised.value)


def test_credentials_that_load_never_ask_for_the_home_files_path(aws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Asking for it is the guard conftest sets on every test. `_s3` once looked it up on every load, through a name
    bound at import, so the guard caught it only when `_s3` was first imported under the patch: `test_s3.py` failed
    run alone and passed in the full suite. Mutation: word the hint by comparing with `default_credentials_path()`
    -> red, in any order."""
    _home_file(aws, monkeypatch)
    _env_keys(monkeypatch)
    assert _s3.load_credentials({}, None)[1] == "env"


@pytest.mark.parametrize("named", [True, False], ids=["the-file-AWS_SHARED_CREDENTIALS_FILE-names", "the-home-file"])
def test_the_file_boto_reads_is_the_one_the_hint_names(aws: Path, monkeypatch: pytest.MonkeyPatch, named: bool) -> None:
    """Only the hint's wording looks up a path; boto3 finds the keys itself, in the same file as before: the one
    AWS_SHARED_CREDENTIALS_FILE names, else the home file."""
    if not named:
        _home_file(aws, monkeypatch)
    where = aws / "credentials" if named else aws.parent / "home" / ".aws" / "credentials"
    where.parent.mkdir(parents=True, exist_ok=True)
    where.write_text(f"[mintd]\naws_access_key_id = {_KEY}\naws_secret_access_key = {_SECRET}\n")
    session, method = _s3.load_credentials({}, "mintd")
    assert (method, session.get_credentials().access_key) == ("shared-credentials-file", _KEY)


def test_env_keys_load_and_say_so(aws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env_keys(monkeypatch)
    _, method = _s3.load_credentials({}, None)
    assert method == "env"


def test_an_sso_profile_with_no_token_fails_when_its_credentials_are_read(aws: Path) -> None:
    """SSO credentials are deferred: get_credentials() returns an object; only reading them fails.
    Mutation: skip get_frozen_credentials() -> nothing raises, red."""
    (aws / "config").write_text(
        "[profile lab]\nsso_start_url = https://example.awsapps.com/start\nsso_region = us-east-1\n"
        "sso_account_id = 111111111111\nsso_role_name = Example\nregion = us-east-1\n"
    )
    with pytest.raises(MintdError, match="AWS credentials could not be loaded"):
        _s3.load_credentials({"profile": "lab"}, None)


@pytest.mark.parametrize(("code", "kind"), [
    pytest.param("import sys; sys.stderr.write('SEKRET_STDERR'); sys.exit(1)", "CredentialRetrievalError", id="fails"),
    # A number where the key should be: the blank check's field access fails, inside the one except.
    pytest.param("import json; print(json.dumps(dict(Version=1, AccessKeyId=12345, SecretAccessKey='SEKRET_STDOUT')))",
                 "AttributeError", id="a-number-for-the-key"),
])
def test_a_failed_load_names_only_the_error_type(aws: Path, code: str, kind: str) -> None:
    """Nothing from the failure is printed: a credential_process's output can hold anything.
    Mutations: print the error's text; let the field access escape the except -> red."""
    (aws / "config").write_text(f'[profile lab]\ncredential_process = "{sys.executable}" -c "{code}"\n')
    with pytest.raises(MintdError) as raised:
        _s3.load_credentials({"profile": "lab"}, None)
    assert str(raised.value) == f"AWS credentials could not be loaded ({kind})"
    assert raised.value.hint == _hint(str(aws / "credentials"))


# --- validate ----------------------------------------------------------------------


def test_validate_fails_with_no_credentials_and_skips_s3(aws: Path, tmp_path: Path, monkeypatch, capsys) -> None:
    path = _config(tmp_path, "registry_url: x\nstorage_bucket_prefix: example-lab-data\n")
    steps = _steps(path)
    assert steps["aws_profile"].status == "fail"
    assert "no AWS credentials were found" in steps["aws_profile"].message
    assert (steps["s3"].status, steps["s3"].message) == ("skipped", "aws_profile failed")
    text, code = render_validation(list(steps.values()), json_out=False)
    hint = _hint(str(aws / "credentials"))
    # The hint's lines go under the step; --json keeps its keys, the hint after "; " in the message as before.
    # Mutations: print the message only; leave the hint out of the JSON message -> red.
    assert code == 1 and "\n".join(f"  hint: {line}" for line in hint.splitlines()) in text
    assert "✗ aws_profile: no AWS credentials were found\n  hint: run mintd config setup" in text
    as_json = json.loads(render_validation(list(steps.values()), json_out=True)[0])
    assert as_json["aws_profile"]["message"] == "; ".join(["no AWS credentials were found", *hint.splitlines()])
    assert cli.main(["config", "validate", "--path", str(path)]) == 1


def test_validate_reads_the_credentials_once(aws: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bucket check reuses the profile step's session: one credential fetch, one IMDS wait.
    Mutation: build the client without the session -> two sessions, red."""
    _env_keys(monkeypatch)
    made = []
    real = _s3.profile_session
    monkeypatch.setattr(_s3, "profile_session", lambda *a: made.append(a) or real(*a))
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="example-lab-data")
        steps = _steps(_config(tmp_path, "registry_url: x\nstorage_bucket_prefix: example-lab-data\n"))
    assert steps["s3"].status == "ok", steps["s3"].message
    assert len(made) == 1


def test_validate_with_no_boto3_skips_both_s3_steps(aws: Path, tmp_path: Path, monkeypatch) -> None:
    """Mutation: report the profile ok when boto3 is missing -> red."""
    monkeypatch.setattr(_s3, "available", lambda: False)
    steps = _steps(_config(tmp_path))
    assert [(steps[n].status, steps[n].message) for n in ("aws_profile", "s3")] == [
        ("skipped", "boto3 not installed"), ("skipped", "boto3 not installed")]


@pytest.mark.parametrize(("prefix", "flag", "status", "checked"), [
    pytest.param("example-lab-data", None, "ok", "example-lab-data", id="the-config-bucket"),
    pytest.param("example-missing", None, "fail", "example-missing", id="the-config-bucket-missing"),
    pytest.param("example-missing", "example-lab-data", "ok", "example-lab-data", id="--bucket-wins"),
])
def test_validate_checks_the_configured_bucket(
    aws: Path, tmp_path: Path, monkeypatch, prefix: str, flag: str | None, status: str, checked: str,
) -> None:
    """Mutation: drop the fallback to storage_bucket_prefix -> the config cases skip, red."""
    _env_keys(monkeypatch)
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="example-lab-data")
        s3 = _steps(_config(tmp_path, f"registry_url: x\nstorage_bucket_prefix: {prefix}\n"), bucket=flag)["s3"]
    assert (s3.status, s3.bucket) == (status, checked), s3.message
    assert f"s3://{checked}" in s3.message


@pytest.mark.parametrize("prefix", ['""', '"  "', None])
def test_validate_with_no_bucket_says_it_checked_none(aws: Path, tmp_path: Path, monkeypatch, prefix) -> None:
    """A blank prefix is no prefix. Mutation: drop `.strip() or None` -> head_bucket(""), red."""
    _env_keys(monkeypatch)
    text = "registry_url: x\n" + (f"storage_bucket_prefix: {prefix}\n" if prefix else "")
    s3 = _steps(_config(tmp_path, text))["s3"]
    assert (s3.status, s3.message) == (
        "skipped", "no bucket to check: storage_bucket_prefix isn't set and no --bucket was given")


@pytest.mark.parametrize("prefix", ["s3://example-lab-data", "../example-lab-data", "example/lab"])
def test_validate_never_passes_a_malformed_bucket(aws: Path, tmp_path: Path, monkeypatch, prefix: str) -> None:
    _env_keys(monkeypatch)
    with mock_aws():
        s3 = _steps(_config(tmp_path, f"registry_url: x\nstorage_bucket_prefix: '{prefix}'\n"))["s3"]
    assert s3.status == "fail", s3.message


@pytest.mark.parametrize("line", ["", 'registry_url: ""\n', 'registry_url: "  "\n'])
def test_a_missing_registry_url_warns_and_still_exits_0(aws: Path, tmp_path: Path, monkeypatch, line: str) -> None:
    """Mutations: count `warning` toward the exit code -> red; test `is None` -> the blank cases pass, red."""
    _env_keys(monkeypatch)
    steps = list(validate_config(_config(tmp_path, line or "author: Example\n")))
    schema = steps[0]
    assert schema.status == "warning" and "registry_url isn't set" in schema.message
    text, code = render_validation(steps, json_out=False)
    assert code == 0 and text.splitlines()[0].startswith("⚠ schema:")
    assert set(json.loads(render_validation(steps, json_out=True)[0])) == {"schema", "aws_profile", "s3"}


def test_a_set_registry_url_is_not_mentioned(aws: Path, tmp_path: Path, monkeypatch) -> None:
    _env_keys(monkeypatch)
    schema = validate_config(_config(tmp_path))[0]
    assert schema.status == "ok" and "registry_url" not in schema.message


def test_a_warning_never_changes_the_exit_code() -> None:
    steps = [ValidationStep(name="schema", status="warning", message="m"),
             ValidationStep(name="aws_profile", status="ok", message="m"),
             ValidationStep(name="s3", status="skipped", message="m")]
    assert render_validation(steps, json_out=False)[1] == 0
    assert render_validation(steps, json_out=True)[1] == 0


# --- what the CLI prints -------------------------------------------------------------


@pytest.mark.parametrize("json_out", [False, True])
def test_no_key_secret_or_token_is_printed(aws: Path, tmp_path: Path, monkeypatch, capsys, json_out: bool) -> None:
    _env_keys(monkeypatch)
    path = _config(tmp_path, "registry_url: x\nstorage_bucket_prefix: example-lab-data\n")
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="example-lab-data")
        assert cli.main([*(["--json"] if json_out else []), "config", "validate", "--path", str(path)]) == 0
    out = capsys.readouterr()
    for secret in (_KEY, _SECRET, _TOKEN):
        assert secret not in out.out + out.err


@pytest.mark.parametrize("endpoint", ["http://user:pass@s3.example.com", "https://s3.example.com?token=pass",
                                      "user:pass@s3.example.com"])
@pytest.mark.parametrize("json_out", [False, True])
def test_an_endpoint_holding_a_credential_fails_the_schema_step(
    aws: Path, tmp_path: Path, monkeypatch, capsys, endpoint: str, json_out: bool,
) -> None:
    """The config is refused where it is read, so no later step sees the endpoint, and no part of it is printed.
    Mutations: drop `storage_endpoint` from Config's validator -> the steps run and name the host, red; drop the
    schema step's hint -> the fix line is gone, red."""
    _env_keys(monkeypatch)
    path = _config(tmp_path, f"storage_endpoint: '{endpoint}'\nstorage_bucket_prefix: no-such-bucket\n")
    assert cli.main([*(["--json"] if json_out else []), "config", "validate", "--path", str(path)]) == 1
    out = capsys.readouterr()
    assert "pass" not in out.out + out.err and "s3.example.com" not in out.out + out.err
    assert "storage_endpoint: holds a credential" in out.out and str(path) in out.out.replace("\\\\", "\\")
    assert out.out.count("edit the URL in that file, then revoke the credential") == 1  # the fix, under the step


def _bucket_step(endpoint: str):
    """The s3 step for ``endpoint``, asked directly: the backstop for an endpoint no config that loads can hold."""
    from mintd import config_ops

    session, _ = _s3.load_credentials({}, None)
    return config_ops._check_bucket("example-lab-data", session, None, endpoint)


@pytest.mark.parametrize("password", ["p@SEKRET", "p#SEKRET", "p?SEKRET"])
def test_the_endpoint_is_named_without_its_credentials(aws: Path, monkeypatch, password: str) -> None:
    """A password holding "@", "#" or "?" stops strip_userinfo's regex, so the s3 step's "via" printed it. The
    bucket answers through a stub: botocore itself refuses such an endpoint, in its own words.
    Mutation: name the endpoint without `shown` in the s3 step -> red."""
    _env_keys(monkeypatch)

    class _Bucket:
        def head_bucket(self, Bucket: str) -> dict:
            return {}

    monkeypatch.setattr(_s3, "create_client", lambda *a, **k: _Bucket())
    step = _bucket_step(f"https://user:{password}@s3.example.com")
    assert step.status == "ok" and "SEKRET" not in step.message and "via https://s3.example.com" in step.message


@pytest.mark.parametrize(("endpoint", "said"), [
    ("http://user:p#SEKRET@{host}", "head_bucket: EndpointResolutionError: Custom endpoint `http://{host}` was not a valid URI"),
    ("http://user:p#SEKRET@{host}/lab\\data",
     "head_bucket: EndpointResolutionError: Custom endpoint `http://{host}/lab\\data` was not a valid URI"),
    ("http://user:p@SEKRET@{host}", 'head_bucket: EndpointConnectionError: Could not connect to the endpoint URL: "http://{host}/'),
    ("HTTP://user:p@SEKRET@{host}", 'head_bucket: EndpointConnectionError: Could not connect to the endpoint URL: "HTTP://{host}/'),
    ("user:p#SEKRET@{host}", "failed to create S3 client: ValueError: Invalid endpoint: user@{host}"),
])
def test_botocores_own_error_names_the_endpoint_without_its_credentials(
    aws: Path, monkeypatch, endpoint: str, said: str,
) -> None:
    """A real client, no stub: botocore refuses an endpoint whose password holds "#" (before any request), can't
    reach one at a closed port, or won't build a client for one with no scheme, and its message names the endpoint
    as given, its scheme lower-cased. Mutations: print the exception without `said` in the client line, or in
    either head_bucket line -> red; match the endpoint case by case -> the upper-case scheme red; a plain
    replacement string in place of the function (`\\d` read as an escape) -> the backslash red."""
    import socket

    _env_keys(monkeypatch)
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")  # a closed port fails once, not after botocore's retries
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        host = f"127.0.0.1:{s.getsockname()[1]}"  # closed once the socket is
    step = _bucket_step(endpoint.format(host=host))
    assert step.status == "fail" and "SEKRET" not in step.message
    assert said.format(host=host) in step.message


@pytest.mark.parametrize(("prefix", "flag"), [
    pytest.param("journey-bucket", None, id="the-config-bucket"),
    pytest.param(None, "journey-bucket", id="the-flag"),
])
def test_the_success_line_names_the_bucket_checked(
    aws: Path, tmp_path: Path, monkeypatch, capsys, s3_server, prefix, flag,
) -> None:
    """Mutation: name args.bucket only -> s3://None for a config bucket, red."""
    _env_keys(monkeypatch)
    text = f"storage_endpoint: {s3_server.endpoint}\n" + (f"storage_bucket_prefix: {prefix}\n" if prefix else "")
    path = _config(tmp_path, text)
    assert cli.main(["config", "validate", "--path", str(path), *(["--bucket", flag] if flag else [])]) == 0
    line = next(ln for ln in capsys.readouterr().err.splitlines() if ln.startswith("✓ s3://"))
    assert "s3://journey-bucket" in line and "s3://None" not in line
    assert s3_server.endpoint in line  # the endpoint comes from --path's config
