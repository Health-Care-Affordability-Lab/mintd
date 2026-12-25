"""CLI-layer config loader.

Reads ``~/.config/mintd/config.yaml`` (or ``$MINTD_CONFIG_DIR/config.yaml``).
The CLI is the only consumer; library code (slices 1-9) takes its
dependencies explicitly and never reaches into a global config.
"""

from __future__ import annotations

import functools
import logging
import os
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .errors import CREDENTIAL_FIX, URL_REFUSED, MintdError, url_refusal


class ConfigError(MintdError):
    """Malformed YAML or Pydantic-validation failure while loading config."""


class _UrlRefused(ValueError):
    """What the URL validator raises: pydantic keeps the exception, so `_invalid` tells it by type."""


class ConfigUrlRefused(ConfigError):
    """A URL in the config holds a credential. Its own type: `init` stops on it and on no other config error."""


logger = logging.getLogger(__name__)


@functools.cache
def _warn_once(keys: str) -> None:
    """One warning a run for the same keys, however often a command loads the config."""
    logger.warning(f"ignoring config keys this mintd doesn't know: {keys} (from another mintd version, or typos)")


class Timeouts(BaseModel):
    model_config = ConfigDict(frozen=True)
    fast: float | None = Field(default=30.0, gt=0, allow_inf_nan=False, description="Seconds to wait on a quick git or dvc call. Optional; default 30.")
    transfer: float | None = Field(default=None, gt=0, allow_inf_nan=False, description="Seconds each slow git or dvc call may run (a clone, import, push, pull or checkout), not the whole command; mintd's own S3 transfers have no limit. Optional; unset means no limit.")


class Config(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    # CLI-runtime settings.
    registry_url: str | None = Field(default=None, description="The git URL of the lab's catalog repo. Required for data list, import and register.")
    cache_dir: Path | None = Field(default=None, description="Where mintd keeps its own cache: an absolute path or one starting with ~ ($HOME and other variables are expanded). Optional; unset means ~/.cache/mintd.")
    timeouts: Timeouts = Field(default_factory=Timeouts)

    # User identity — surfaces in generated scaffolds (READMEs, R DESCRIPTION,
    # citations.md, etc.). Absent → templates render empty strings.
    author: str | None = Field(default=None, description="Your name, written into new repos' READMEs and citations. Optional.")
    # Pins the identity used by `mintd share put` keys. Falls back to a
    # slugified `author` when unset (the CLI prints the nudge).
    share_user: str | None = None
    organization: str | None = Field(default=None, description="Your organization, written into new repos. Optional.")

    # Registry conventions — used by the registry PR flow and by scaffold
    # templates that embed team / org names in metadata.json.
    registry_org: str | None = Field(default=None, description="The GitHub organization new repos belong to. Required for a new repo to pass mintd check: it makes the repo's GitHub URL.")
    admin_team: str | None = Field(default=None, description="The GitHub team given admin access in new repos' metadata.json. Optional.")
    researcher_team: str | None = Field(default=None, description="The GitHub team given read access in new repos' metadata.json. Optional.")

    # Storage — needed for non-AWS S3 endpoints (Wasabi, MinIO) and for the
    # fast-sync bucket discovery.
    storage_endpoint: str | None = Field(default=None, description="The S3 endpoint URL, for storage that isn't AWS (Wasabi, MinIO). Required for share; leave unset for AWS.")
    storage_bucket_prefix: str | None = Field(default=None, description="The S3 bucket for the lab's data. Required for init of data, code and project repos, and for share.")

    # Toolchain overrides — Windows / Stata variants need this; Unix users
    # with stata-mp also benefit.
    stata_executable: str | None = Field(default=None, description="The Stata command to run. Optional; unset means stata.")

    @field_validator("registry_url", "storage_endpoint")
    @classmethod
    def _holds_no_credential(cls, url: str | None) -> str | None:
        """A validator is safe here only because `_plain_errors` prints the field and this message, never the value."""
        if url and url_refusal(url):
            raise _UrlRefused(URL_REFUSED)
        return url

    @model_validator(mode="after")
    def _cache_dir_is_absolute(self) -> "Config":
        # Relative, it would be read from whatever folder mintd runs in, so a typo like `mintd-cache` makes a cache
        # there unnoticed. So would "" and, on Windows, `C:mc` and `\mc`. Kept as typed: resolved_cache_dir expands it.
        if self.cache_dir is not None and not _expanded(str(self.cache_dir)).is_absolute():
            raise ValueError("cache_dir must be an absolute path or start with ~")
        return self

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        if path is None:
            path = _default_config_path()
        if not path.is_file():
            return cls()
        try:
            with path.open(encoding="utf-8") as fh:
                data = yaml.safe_load(fh) or {}
        except yaml.YAMLError as e:
            raise ConfigError(f"malformed YAML in {path}: {e}") from e
        except UnicodeDecodeError as e:  # e.g. saved as Latin-1, or UTF-16 by PowerShell 5.1
            raise ConfigError(f"{path} is not UTF-8 text: {e}") from e
        try:
            return cls.model_validate(data)
        except ValidationError as e:
            raise _invalid(
                f"invalid config in {path} (note the timeouts: block added in v2)", e,
                "fix it with `mintd config setup`: return clears an invalid value\n"
                "or clear one field with `mintd config setup --set <field>=`",
            ) from e

    def resolved_cache_dir(self) -> Path:
        return _expanded(str(self.cache_dir)) if self.cache_dir is not None else Path.home() / ".cache" / "mintd"

    @property
    def aws_profile_name(self) -> str | None:
        """Returns 'mintd' if the AWS shared credentials file has a [mintd]
        section, else None (= boto3 default credential chain).

        Resolves the file the way the AWS SDK does — $AWS_SHARED_CREDENTIALS_FILE
        when set (how a sandbox that fences ~/.aws redirects it; set-but-empty
        means "no file", exactly as boto3 reads it, NOT a fallback to home),
        else ~/.aws/credentials — so detection and DVC's boto3 read the same
        file. An unreadable or undecodable file means no profile, never a
        traceback.
        """
        import configparser

        # One resolver, shared with the setup wizard -- see its docstring for
        # the expansion rules (vars then user, never raising; set-but-empty
        # means "no file", exactly as boto3 reads it, NOT a home fallback --
        # Path("") resolves to ".", a directory, so it falls out of is_file()
        # below as None).
        from ._aws_credentials import shared_credentials_path

        cred_path = shared_credentials_path()
        if not cred_path.is_file():
            return None
        cp = configparser.ConfigParser()
        try:
            cp.read(cred_path)
        except (configparser.Error, UnicodeDecodeError):
            return None
        return "mintd" if cp.has_section("mintd") else None

    @classmethod
    def unknown_keys(cls, data: dict) -> list[str]:
        """The keys in config mapping ``data`` this mintd doesn't know, sorted, as ``timeouts.<part>`` inside
        ``timeouts:``. Safe to print: a lab file from someone else can carry any key, so control characters are
        escaped."""
        names = [str(k) for k in data if k not in cls.model_fields]
        if isinstance(timeouts := data.get("timeouts"), dict):
            names += [f"timeouts.{k}" for k in timeouts if k not in Timeouts.model_fields]
        from ._share_ops import neutralize_control_chars

        return sorted(neutralize_control_chars(name) for name in names)

    @model_validator(mode="before")
    @classmethod
    def _name_unknown_keys(cls, data: object) -> object:
        """A key this mintd doesn't know is ignored, not refused: a newer mintd may write one into the lab's settings
        file or the user's config. The warning names keys, never values."""
        if isinstance(data, dict) and (unknown := cls.unknown_keys(data)):
            _warn_once(", ".join(unknown))
        return data


def _invalid(what: str, e: ValidationError, hint: str | None = None) -> ConfigError:
    """The error for a config that doesn't validate. When a URL in it is refused it is a `ConfigUrlRefused`, and
    the fix is given once, after ``hint``, however many fields are refused."""
    if any(isinstance(err.get("ctx", {}).get("error"), _UrlRefused) for err in e.errors()):
        return ConfigUrlRefused(f"{what}: {_plain_errors(e)}", hint="\n".join(filter(None, (hint, CREDENTIAL_FIX))))
    return ConfigError(f"{what}: {_plain_errors(e)}", hint=hint)


def _plain_errors(e: ValidationError) -> str:
    """One ``<field>: <message>`` per error, without pydantic's dump, links or "Value error, " prefix."""
    parts = []
    for err in e.errors():
        field = ".".join(str(part) for part in err["loc"])
        msg = err["msg"].removeprefix("Value error, ")
        parts.append(f"{field}: {msg}" if field else msg)
    return "; ".join(parts)


def _expanded(typed: str) -> Path:
    """``typed`` with its variables (``$HOME``; ``%USERPROFILE%`` on Windows), then a leading ``~``, expanded."""
    return Path(os.path.expanduser(os.path.expandvars(typed)))


def _default_config_path() -> Path:
    base = os.environ.get("MINTD_CONFIG_DIR")
    if base:
        return _expanded(base) / "config.yaml"
    return Path.home() / ".config" / "mintd" / "config.yaml"
