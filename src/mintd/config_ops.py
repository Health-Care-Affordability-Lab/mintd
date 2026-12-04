"""Business logic for `mintd config show / setup / validate`.

Three concerns:
- **render**: pretty-print a ``Config`` as YAML or JSON.
- **mutate**: read-modify-write the on-disk config atomically.
- **validate**: schema check + AWS profile + boto3 connectivity.

Config writes live here, not in ``_config.py``, which only reads; each goes
through ``_atomic._atomic_write_text`` (temp file, fsync, rename).
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from ._atomic import _atomic_write_text
from ._config import Config, ConfigError, Timeouts, _default_config_path, _plain_errors
from ._registry_git_ops import _credentials_out
from .errors import strip_userinfo


# ---------------------------------------------------------------------------
# Path resolution + atomic write
# ---------------------------------------------------------------------------


def _resolve_path(path: Path | None) -> Path:
    return path if path is not None else _default_config_path()


def _atomic_write_yaml(path: Path, content: str) -> None:
    """Write ``content`` to ``path`` atomically, creating ``path.parent``.

    The file is 0600, and a folder this makes is 0700: a ``registry_url`` can
    carry a token, which another account on a shared machine could read. A
    folder that was there keeps its mode, as ``MINTD_CONFIG_DIR`` may name one
    the user shares. Windows has no such modes: there the file takes its
    folder's access rules, which under the user's profile admit only the user,
    the system account and the machine's administrators.

    See ``_atomic._atomic_write_text`` for the temp-name and fsync discipline.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _atomic_write_text(path, content, mode=0o600)


# ---------------------------------------------------------------------------
# --set parsing
# ---------------------------------------------------------------------------


def parse_set_pair(s: str) -> tuple[str, str]:
    """Parse ``KEY=VALUE`` into a tuple.

    Uses ``split("=", 1)`` so values containing ``=`` (e.g.,
    ``registry_url=https://x/y?token=...``) survive intact.
    """
    if "=" not in s:
        raise ConfigError(f"--set expects KEY=VALUE, got: {s!r}")
    key, value = s.split("=", 1)
    if not key:
        raise ConfigError(f"--set expects KEY=VALUE, got: {s!r}")
    return key, value


def _coerce_set_value(value: str) -> str | None:
    """Empty string clears the field (Pydantic optional becomes None).

    Non-empty values pass through as strings; Pydantic 2 coerces them to
    the field's declared type during ``model_validate``.
    """
    return None if value == "" else value


_V1_KEYS = frozenset({"defaults", "platform", "registry", "storage", "tools"})


def _check_unknown_keys(data: dict) -> None:
    """Refuse config keys that look like a v1 config's.

    A v1 config (legacy `defaults`/`platform`/`registry`/`storage`/`tools`
    shape) gets a migration hint pointing at the interactive setup as the v2
    onboarding path. Any other unknown key ``Config`` ignores with a warning,
    since a newer mintd may have written it; ``--set`` and the interactive
    setup refuse to save over one (``_refuse_dropping``).
    """
    unknown = Config.unknown_keys(data)
    if set(unknown) & _V1_KEYS:
        raise ConfigError(f"unknown config keys: {unknown}",
                          hint="this looks like a v1 mintd config\nto translate it: mintd config setup --migrate-v1 FILE\n"
                          "or answer the questions: mintd config setup")


def _refuse_dropping(path: Path, data: dict) -> None:
    """Setup writes back only the settings this mintd knows, so it refuses a file holding others: saving would drop
    a newer mintd's settings. A v1 config's keys aren't counted: ``--set`` refuses them first, with their own hint,
    and the interactive setup drops them, as the repair it offers for a v1 config."""
    if unknown := [k for k in Config.unknown_keys(data) if k not in _V1_KEYS]:
        raise ConfigError(f"{path} has config keys this mintd doesn't know: {', '.join(unknown)}; saving would drop them",
                          hint=f"update mintd if a newer one wrote them, or take them out of {path}")


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def shown(value: object) -> str:
    """A config value as mintd prints it, never as it is saved: a URL's credentials taken out by its structure
    (``_credentials_out``), then ``strip_userinfo`` over the rest. The setup prompt, setup's echo, ``config show``
    and setup's notices all print values through this."""
    return strip_userinfo(_credentials_out(str(value)))


def _masked(value: object) -> object:
    """``value`` with ``shown`` applied to every string in it, lists and mappings walked: masked before it is
    quoted, since a quote in front of a URL hides its scheme from ``_credentials_out``."""
    if isinstance(value, dict):
        return {_masked(k): _masked(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_masked(v) for v in value]
    return shown(value) if isinstance(value, str) else value


def render_config(config: Config, *, json_out: bool = False, for_display: bool = False) -> str:
    """Render ``config`` as YAML (default) or JSON.

    ``exclude_none=True`` so the output is the minimal valid config a user
    could paste back through ``--from FILE``. ``mode="json"`` ensures
    ``Path`` values serialize as strings (matters for both YAML and JSON
    paths through ``yaml.safe_dump``). ``for_display`` passes each value
    through ``shown``: for printing only, as the file must keep a URL's
    credentials. What ``config show`` and setup's echo print is rendered so,
    so pasting it back through ``--from FILE`` saves each URL without them.
    """
    import json

    data = config.model_dump(exclude_none=True, mode="json")
    if for_display:  # every string setting is top-level; `timeouts` holds numbers
        data = {key: shown(value) if isinstance(value, str) else value for key, value in data.items()}
    if config.timeouts.fast is None:  # its default is 30: dropped, the null would read back as 30
        data["timeouts"]["fast"] = None
    if json_out:
        return json.dumps(data, indent=2)
    return yaml.safe_dump(data, default_flow_style=False, sort_keys=False, indent=2)


# ---------------------------------------------------------------------------
# setup --set / --from
# ---------------------------------------------------------------------------


def _validate_data(data: dict) -> Config:
    _check_unknown_keys(data)
    try:
        return Config.model_validate(data)
    except ValidationError as e:
        raise ConfigError(f"invalid config: {_plain_errors(e)}") from e


_SET_KEYS = [*(k for k in Config.model_fields if k != "timeouts"), *(f"timeouts.{p}" for p in Timeouts.model_fields)]


def apply_set_updates(
    config_path: Path | None,
    updates: list[tuple[str, str]],
    *,
    write: bool = True,
) -> Config:
    """Merge ``--set KEY=VALUE`` updates into the existing config.

    Reads the on-disk YAML (or empty dict if absent), applies updates,
    schema-validates, and atomically writes. Returns the validated
    ``Config``. When ``write=False`` (``--dry-run``), the validated
    config is returned without touching disk.
    """
    path = _resolve_path(config_path)
    if path.is_file():
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            raise ConfigError(f"malformed YAML in {path}: {e}") from e
    else:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"config at {path} is not a YAML mapping")
    for key, value in updates:
        if "." not in key:
            if key not in Config.model_fields:
                raise ConfigError(f"unknown config keys: {[key]}", hint=f"--set takes {', '.join(_SET_KEYS)}")
            data[key] = _coerce_set_value(value)
            continue
        group, _, part = key.partition(".")
        if group != "timeouts" or part not in Timeouts.model_fields:
            raise ConfigError(f"unknown config keys: {[key]}", hint=f"--set takes {', '.join(_SET_KEYS)}")
        timeouts = dict(data["timeouts"]) if isinstance(data.get("timeouts"), dict) else {}
        if value == "":
            timeouts.pop(part, None)  # back to its default
        else:
            timeouts[part] = value
        data["timeouts"] = timeouts
    try:
        _refuse_dropping(path, data)
        config = _validate_data(data)
    except ConfigError as e:
        if any(key == "timeouts" for key, _ in updates):  # keep the error's own hint (a v1 file's) above this one
            parts = "set its parts: --set timeouts.fast=… or --set timeouts.transfer=…"
            raise ConfigError(str(e), hint="\n".join(h for h in (e.hint, parts) if h)) from e
        raise
    if write:
        _atomic_write_yaml(path, render_config(config))
    return config


def apply_from_file(
    config_path: Path | None,
    source: str | None,
    *,
    write: bool = True,
) -> Config:
    """Replace the config wholesale with the contents of ``source``: a key it doesn't set is unset.

    ``source=None`` reads stdin (used by the CLI's ``--from -`` form).
    ``source=path-string`` reads from disk. Either way, the result is
    schema-validated and atomically written to ``config_path``. When
    ``write=False``, the validated config is returned without writing.
    """
    target = _resolve_path(config_path)
    if source is None:
        if sys.stdin.isatty():
            raise ConfigError("--from - requires piped input on stdin")
        raw = sys.stdin.buffer.read()
    else:
        try:
            raw = Path(source).read_bytes()
        except FileNotFoundError as e:
            raise ConfigError(f"--from FILE not found: {source}") from e
    config = _validate_data(_config_mapping(raw, "stdin" if source is None else source))
    if write:
        _atomic_write_yaml(target, render_config(config))
    return config


def _config_mapping(raw: bytes, source: str) -> dict:
    """The YAML mapping in ``raw``, read from ``source``.

    Refuses bytes that aren't UTF-8 and input that holds no config, which would otherwise replace the whole config
    with defaults. A UTF-8 BOM is fine: PyYAML skips it, and PowerShell's ``Out-File -Encoding utf8`` writes one.
    """
    not_utf8 = ConfigError(f"{source} isn't UTF-8; save it as UTF-8 (in PowerShell, Out-File -Encoding utf8)")
    if b"\0" in raw:  # UTF-16, as Windows PowerShell 5.1's `>` writes; ASCII in UTF-16 is valid UTF-8, with NULs
        raise not_utf8
    try:
        text = raw.decode("utf-8")
        data = yaml.safe_load(text) if text.strip() else None  # YAML reads a tab alone as an error, not as nothing
    except UnicodeDecodeError as e:
        raise not_utf8 from e
    except yaml.YAMLError as e:
        raise ConfigError(f"malformed YAML from --from source: {e}") from e
    if data is None:
        raise ConfigError(f"no config read from {source}; nothing changed")
    if not isinstance(data, dict):
        raise ConfigError("--from source is not a YAML mapping")
    return data


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------


class ValidationStep(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: Literal["schema", "aws_profile", "s3"]
    status: Literal["ok", "warning", "fail", "skipped"]
    message: str
    latency_ms: int | None = None
    bucket: str | None = None  # the bucket the s3 step checked; not in the JSON
    hint: str | None = None  # printed under the step, a line each; JSON's message carries it after "; "


def validate_config(
    config_path: Path | None,
    *,
    bucket: str | None = None,
) -> list[ValidationStep]:
    """Run three checks in order: schema → AWS profile → S3 connectivity.

    The schema step is load-bearing: if the config doesn't parse, the
    later steps are marked ``skipped`` (we have no values to test
    against). It warns, without failing, when ``registry_url`` is unset,
    since only the commands that use the catalog need it. The AWS profile
    step loads the credentials every S3 command will use
    (``_s3.load_credentials``) and says which profile and where the
    credentials came from; it fails when there are none, when the named
    profile doesn't exist, or when loading them fails, because every S3
    command then fails too. The S3 step asks for ``bucket``, else the
    config's ``storage_bucket_prefix``, with that same session; with
    neither, or when the profile step failed, it is ``skipped``.
    ``head_bucket`` proves the bucket can be listed, not written.
    """
    path = _resolve_path(config_path)
    try:
        config = Config.load(path)
    except ConfigError as e:
        return [
            ValidationStep(name="schema", status="fail", message=str(e)),
            ValidationStep(name="aws_profile", status="skipped", message="schema failed"),
            ValidationStep(name="s3", status="skipped", message="schema failed"),
        ]

    populated = config.model_dump(exclude_none=True)
    parses = f"config parses cleanly ({len(populated)} fields)"
    if (config.registry_url or "").strip():
        schema_step = ValidationStep(name="schema", status="ok", message=parses)
    else:
        schema_step = ValidationStep(
            name="schema",
            status="warning",
            message=f"{parses}, but registry_url isn't set: commands that use the lab's catalog stop until it is",
        )

    from ._s3 import available, load_credentials, resolve_profile
    from .errors import MintdError

    if not available():
        return [
            schema_step,
            ValidationStep(name="aws_profile", status="skipped", message="boto3 not installed"),
            ValidationStep(name="s3", status="skipped", message="boto3 not installed"),
        ]

    profile = config.aws_profile_name
    named, source = resolve_profile({}, profile)
    problem: str | None = None
    try:
        session, method = load_credentials({}, profile)
    except MintdError as e:
        problem, hint = str(e), e.hint
    except Exception as e:  # a malformed AWS config file, say: this command diagnoses it, so report it
        problem, hint = f"could not read the AWS configuration: {type(e).__name__}: {e}", None
    if problem is not None:
        return [schema_step, ValidationStep(name="aws_profile", status="fail", message=problem, hint=hint),
                ValidationStep(name="s3", status="skipped", message="aws_profile failed")]
    if source.startswith("named by AWS_"):
        which = f"'{named}' profile, {source}"
    elif named == "mintd":
        which = "'mintd' profile found in the AWS shared credentials file"
    else:
        which = "using default boto3 credential chain (no [mintd] section)"
    profile_step = ValidationStep(name="aws_profile", status="ok", message=f"{which}; credentials from {method}")

    if bucket is None:
        bucket = (config.storage_bucket_prefix or "").strip() or None
    if bucket is None:
        s3_step = ValidationStep(
            name="s3",
            status="skipped",
            message="no bucket to check: storage_bucket_prefix isn't set and no --bucket was given",
        )
    else:
        s3_step = _check_bucket(bucket, session, profile, config.storage_endpoint)

    return [schema_step, profile_step, s3_step]


def _check_bucket(
    bucket: str, session: object, profile: str | None, endpoint_url: str | None = None
) -> ValidationStep:
    from ._s3 import ClientError, EndpointConnectionError, NoCredentialsError, create_client
    from .errors import MintdError

    def said(e: Exception) -> str:  # botocore's own words: the endpoint as configured, its scheme lower-cased
        text, masked = f"{type(e).__name__}: {e}", shown(endpoint_url)
        return re.sub(re.escape(endpoint_url), lambda _: masked, text, flags=re.IGNORECASE) if endpoint_url else text

    try:
        client = create_client({"endpointurl": endpoint_url} if endpoint_url else {}, profile, session=session)
    except MintdError as e:
        return ValidationStep(name="s3", status="fail", message=str(e), hint=e.hint, bucket=bucket)
    except Exception as e:
        return ValidationStep(
            name="s3",
            status="fail",
            message=f"failed to create S3 client: {said(e)}",
            bucket=bucket,
        )
    via = f" via {shown(endpoint_url)}" if endpoint_url else ""
    start = time.monotonic()
    try:
        client.head_bucket(Bucket=bucket)
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "Unknown")
        return ValidationStep(
            name="s3",
            status="fail",
            message=f"head_bucket on s3://{bucket}{via} — failed: {code}",
            bucket=bucket,
        )
    except (NoCredentialsError, EndpointConnectionError) as e:
        return ValidationStep(
            name="s3",
            status="fail",
            message=f"head_bucket: {said(e)}",
            bucket=bucket,
        )
    except Exception as e:
        return ValidationStep(
            name="s3",
            status="fail",
            message=f"head_bucket: {said(e)}",
            bucket=bucket,
        )
    ms = int((time.monotonic() - start) * 1000)
    return ValidationStep(
        name="s3",
        status="ok",
        message=f"head_bucket on s3://{bucket}{via} — 200 OK (latency {ms}ms)",
        latency_ms=ms,
        bucket=bucket,
    )


# ---------------------------------------------------------------------------
# v1 → v2 migration
# ---------------------------------------------------------------------------


def migrate_v1_to_v2(v1_data: dict) -> dict:
    """Translate a legacy ``mintd`` v1 config dict to the v2 shape.

    Maps the v1 keys that have a v2 equivalent;
    silently drops the rest (``platform``, ``storage.region``,
    ``storage.cache_type``, ``storage.versioning``, ``tools.github_cli``,
    ``registry.default_branch``). Top-level keys that are already ``Config``
    fields pass through unchanged (and win over the v1 mapping) so a
    partially-migrated user file isn't silently mangled; any other key is
    dropped.
    """
    out: dict = {}
    # Pass through any already-v2-shaped keys.
    for key in Config.model_fields:
        if key in v1_data:
            out[key] = v1_data[key]

    defaults = v1_data.get("defaults") or {}
    if isinstance(defaults, dict):
        if "author" in defaults:
            out.setdefault("author", defaults["author"])
        if "organization" in defaults:
            out.setdefault("organization", defaults["organization"])

    registry = v1_data.get("registry") or {}
    if isinstance(registry, dict):
        if "url" in registry:
            out.setdefault("registry_url", registry["url"])
        if "org" in registry:
            out.setdefault("registry_org", registry["org"])
        if "admin_team" in registry:
            out.setdefault("admin_team", registry["admin_team"])
        if "researcher_team" in registry:
            out.setdefault("researcher_team", registry["researcher_team"])

    storage = v1_data.get("storage") or {}
    if isinstance(storage, dict):
        if "endpoint" in storage:
            out.setdefault("storage_endpoint", storage["endpoint"])
        if "bucket_prefix" in storage:
            out.setdefault("storage_bucket_prefix", storage["bucket_prefix"])

    tools = v1_data.get("tools") or {}
    if isinstance(tools, dict):
        stata = tools.get("stata") or {}
        if isinstance(stata, dict):
            # Prefer detected_path (the actual installed binary name); fall
            # back to `executable` if the user set that explicitly.
            for key in ("detected_path", "executable"):
                if stata.get(key):
                    out.setdefault("stata_executable", stata[key])
                    break
    return out


def apply_migrate_v1(
    config_path: Path | None,
    source: str,
    *,
    write: bool = True,
) -> Config:
    """Read a v1 mintd config, translate to v2, validate, write atomically."""
    try:
        text = Path(source).read_text(encoding="utf-8")
    except FileNotFoundError as e:
        raise ConfigError(f"--migrate-v1 source not found: {source}") from e
    try:
        v1_data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"malformed YAML in {source}: {e}") from e
    if not isinstance(v1_data, dict):
        raise ConfigError(f"--migrate-v1 source is not a YAML mapping: {source}")
    v2_data = migrate_v1_to_v2(v1_data)
    config = _validate_data(v2_data)
    if write:
        target = _resolve_path(config_path)
        _atomic_write_yaml(target, render_config(config))
    return config


# ---------------------------------------------------------------------------
# Interactive setup
# ---------------------------------------------------------------------------


def _prompt_field(name: str, current: object, *, prompt_fn=input) -> str:
    """Prompt for a single field, defaulting to the current value.

    Returns the raw user input (empty string to keep current). Separated
    so tests can monkeypatch ``prompt_fn``.
    """
    current_display = "(unset)" if current is None else shown(current)
    return prompt_fn(f"  {name} [{current_display}]: ").strip()


_CLEARED = object()  # what _ask returns when return clears a current value that doesn't validate
_TRIES = 5  # bad answers in a row at one prompt before setup gives up (`yes | mintd config setup`)


def _ask(label: str, description: str | None, current: object, check, *, prompt_fn=input) -> object:
    """Print ``description``, then prompt until the answer passes ``check``. Return
    keeps the current value, or clears it (``_CLEARED``) when it doesn't pass, as the
    banner says. An unset field left unset isn't checked. Aborts after ``_TRIES`` bad
    answers in a row."""
    print(f"  {description}")
    for _ in range(_TRIES):
        raw = _prompt_field(label, current, prompt_fn=prompt_fn)
        if raw and current is not None and raw == shown(current) != str(current):
            # The masked text typed back: most likely "no change", and saving it would drop the token unseen.
            print(f"  kept the credentials saved in {label}; to drop them: mintd config setup --set {label}={raw}")
            raw = ""
        value = current if raw == "" else raw
        if value is None:
            return None
        try:
            check(value)
        except ValidationError as e:
            if raw == "":
                print(f"  {_plain_errors(e)}; cleared")
                return _CLEARED
            print(f"  {_plain_errors(e)}; try again")
            continue
        return value
    raise ConfigError("interactive setup aborted", hint=f"{_TRIES} answers in a row at {label} weren't valid")


# Config fields the interactive walkthrough does not prompt for (S1 polish
# debt); still settable via `config setup --set` or the YAML directly.
_SETUP_SKIP_FIELDS = frozenset({"share_user"})


def _ask_timeouts(current: object, path: Path, *, prompt_fn=input) -> dict:
    """``timeouts`` as one number prompt per part. Return keeps the file's value,
    or the part's default when the file has none."""
    if current is None:
        current = {}
    elif not isinstance(current, dict):
        print(f"  timeouts in {path} isn't a mapping ({_masked(current)!r}); starting from the defaults")
        current = {}
    parts = {}
    for part, info in Timeouts.model_fields.items():
        value = _ask(
            f"timeouts.{part}", info.description, current.get(part, info.default),
            lambda v, part=part: Config.model_validate({"timeouts": {part: v}}), prompt_fn=prompt_fn,
        )
        if value is not _CLEARED:  # cleared: left out, so it takes its default
            parts[part] = value
    return parts


def interactive_setup(
    config_path: Path | None,
    *,
    write: bool = True,
    prompt_fn=input,
    secret_prompt_fn=None,
    aws_credentials_path: Path | None = None,
) -> Config:
    """Walk the user through each Config field not in ``_SETUP_SKIP_FIELDS``;
    return the validated result.

    Empty input keeps the existing value (or the field's Pydantic default
    when no prior value exists). Atomic-writes the result unless
    ``write=False``. Aborts cleanly on ``KeyboardInterrupt`` / EOF by
    re-raising as ``ConfigError`` (caught by the CLI handler).

    If the AWS shared credentials file (``$AWS_SHARED_CREDENTIALS_FILE`` when
    set, else ``~/.aws/credentials``) doesn't already have a ``[mintd]``
    section, offer to capture S3 access keys and write them. The actual
    write is guarded by ``write=True`` (same flag that gates the
    config.yaml write). ``secret_prompt_fn`` defaults to ``getpass.getpass``
    so secrets don't echo; tests inject a deterministic callable.
    ``aws_credentials_path`` overrides that file for tests.
    """
    import getpass

    from ._aws_credentials import (
        CredentialsWriteError,
        has_profile,
        shared_credentials_path,
        write_profile,
    )

    if secret_prompt_fn is None:
        # When prompt_fn was injected (tests, headless), default the
        # secret prompt to the same scripted callable so we don't fall
        # through to getpass.getpass — which would hang the test runner
        # waiting on tty input.
        if prompt_fn is input:
            secret_prompt_fn = getpass.getpass
        else:
            secret_prompt_fn = prompt_fn

    path = _resolve_path(config_path)
    if path.is_file():
        try:
            existing = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            raise ConfigError(f"malformed YAML in {path}: {e}") from e
        if not isinstance(existing, dict):
            existing = {}
        _refuse_dropping(path, existing)
        # Drop v1-shaped keys so the wizard starts from a clean v2 base.
        existing = {k: v for k, v in existing.items() if k in Config.model_fields}
    else:
        existing = {}

    print(f"Interactive setup for {path}")
    print("Press <return> to keep the current value; type a value to change it.")
    print("(Empty value on an optional field clears it.)")

    data = dict(existing)
    try:
        for field_name in Config.model_fields:
            if field_name in _SETUP_SKIP_FIELDS:
                # share_user prompting is deferred (S1 polish); it is still
                # settable via `config setup --set share_user=` or the YAML.
                continue
            if field_name == "timeouts":
                data["timeouts"] = _ask_timeouts(data.get("timeouts"), path, prompt_fn=prompt_fn)
                continue
            # Empty input keeps the current value. (To clear a field, run
            # `mintd config setup --set <field>=` after.)
            value = _ask(
                field_name, Config.model_fields[field_name].description, data.get(field_name),
                lambda v, name=field_name: Config.model_validate({name: v}), prompt_fn=prompt_fn,
            )
            if value is None or value is _CLEARED:
                data.pop(field_name, None)
            else:
                data[field_name] = value
    except (KeyboardInterrupt, EOFError) as e:
        raise ConfigError("interactive setup aborted") from e

    config = _validate_data(data)
    if write:
        _atomic_write_yaml(path, render_config(config))

    # Optionally capture AWS credentials into the AWS shared credentials file.
    # Decoupled from config.yaml because the keys go to a different file
    # (security-sensitive, mode 0600) and the prompt is opt-in.
    # shared_credentials_path, not default_credentials_path: under a sandbox
    # that redirects $AWS_SHARED_CREDENTIALS_FILE the wizard used to write the
    # home file while every reader (boto3, dvc, aws_profile_name) read the
    # redirected one -- setup "succeeded" into a file nothing would read.
    creds_path = aws_credentials_path or shared_credentials_path()
    if write and not has_profile("mintd", credentials_path=creds_path):
        print()
        print(f"AWS profile [mintd] not found in {creds_path}.")
        print("DVC needs S3 access keys to push/pull data. Set them up now?")
        try:
            answer = prompt_fn("  Configure [mintd] profile now? [Y/n]: ").strip().lower()
        except (KeyboardInterrupt, EOFError) as e:
            raise ConfigError("interactive setup aborted") from e
        if answer in ("", "y", "yes"):
            try:
                access_key = prompt_fn("  AWS access key ID: ").strip()
                secret_key = secret_prompt_fn("  AWS secret access key (hidden): ").strip()
            except (KeyboardInterrupt, EOFError) as e:
                raise ConfigError("interactive setup aborted") from e
            if not access_key or not secret_key:
                print("  (skipped — access key or secret was empty)")
            else:
                try:
                    write_profile(
                        access_key, secret_key,
                        profile_name="mintd",
                        credentials_path=creds_path,
                    )
                except CredentialsWriteError as e:
                    raise ConfigError(str(e)) from e
                print(f"  wrote [mintd] section to {creds_path} (mode 0600)")

    return config


# ---------------------------------------------------------------------------
# Rendering validation output
# ---------------------------------------------------------------------------


_STATUS_GLYPH = {"ok": "✓", "warning": "⚠", "fail": "✗", "skipped": "~"}


def render_validation(
    steps: list[ValidationStep], *, json_out: bool
) -> tuple[str, int]:
    """Render validation steps as text or JSON; return (text, exit_code)."""
    if json_out:
        import json

        # JSON shape: {step_name: {"status": ..., "message": ...,
        # "latency_ms": ...}}. Tests assert structure (keys present) rather
        # than exact message strings.
        text = json.dumps(
            {
                step.name: {
                    "status": step.status,
                    "message": "; ".join([step.message, *(step.hint or "").splitlines()]),
                    "latency_ms": step.latency_ms,
                }
                for step in steps
            },
            indent=2,
        )
    else:
        text = "\n".join(f"{_STATUS_GLYPH[step.status]} {step.name}: {step.message}"
                          + "".join(f"\n  hint: {line}" for line in (step.hint or "").splitlines()) for step in steps)
    exit_code = 1 if any(step.status == "fail" for step in steps) else 0
    return text, exit_code
