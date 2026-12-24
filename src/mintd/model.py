"""Typed Pydantic model for metadata.json.

This is the canonical in-memory representation of a mintd project's metadata.

Each field carries an `Owner` annotation describing who is allowed to write
it. The audience taxonomy (LOCAL / CATALOG / PRODUCER_CONTRACT / CONSUMER)
that earlier drafts encoded has been dropped — the catalog is "metadata
minus a small exclude list" (see CATALOG_EXCLUDED_PATHS below).
"""

import re
import types
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from ._paths import inside
from .catalog import CatalogEntry
from .errors import MintdError


# ---------------------------------------------------------------------------
# Owner annotations
# ---------------------------------------------------------------------------


class Owner(StrEnum):
    """Who is allowed to write a field.

    Informs reviewers reading the model what to expect a field's lifecycle
    to be; no command enforces it.

    - USER: human edits in metadata.json (description, tags, ownership,
      status.state)
    - MINTD: tool writes (schema_version, mint.*, project.created_at, ...)
    - PIPELINE: the declared outputs (data_products.primary and each
      output's path, description and primary)
    - REGISTRY: the catalog registry's. Set when a product joins and changed
      only by a reviewed registry change: project.name, .type and
      .full_name, and all of repository, access_control, storage and
      governance. Also the stamps: status.last_updated, which a catalog
      rebuild takes from the product's commit; status.last_published_version,
      which it takes from the product's mint.version once `mintd release` has
      marked it (the product's own copy of this field is that marker); and
      outputs[].last_published, which nothing writes any more.
    """
    USER = "user"
    MINTD = "mintd"
    PIPELINE = "pipeline"
    REGISTRY = "registry"


# Paths excluded from the catalog projection (`Metadata.to_catalog_entry`).
# Everything else on `Metadata` ships to the registry catalog yaml as-is.
# Kept minimal — only fields that describe the metadata.json file itself
# rather than the project.
CATALOG_EXCLUDED_PATHS: frozenset[str] = frozenset({
    "schema_version",     # provenance of the file format, not the project
    "mint",               # mint tool version + commit_hash (file build info)
})


# ---------------------------------------------------------------------------
# Sub-models
# ---------------------------------------------------------------------------


class Mint(BaseModel):
    version: Annotated[str, Owner.MINTD]
    commit_hash: Annotated[str, Owner.MINTD]


_RELEASE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def release_tuple(version: str) -> tuple[int, int, int] | None:
    """A release version as (major, minor, patch): plain MAJOR.MINOR.PATCH, as `mint.version` holds and
    `mintd release` writes; None for anything else. `release` and a catalog rebuild compare versions with it."""
    found = _RELEASE.match(version or "")
    return (int(found[1]), int(found[2]), int(found[3])) if found else None


class Project(BaseModel):
    name: Annotated[str, Owner.REGISTRY]
    type: Annotated[Literal["data", "code", "project", "enclave"], Owner.REGISTRY]
    full_name: Annotated[str, Owner.REGISTRY]
    created_at: Annotated[datetime, Owner.MINTD]
    created_by: Annotated[str, Owner.MINTD]


class ProjectMetadataBlock(BaseModel):
    description: Annotated[str, Owner.USER]
    tags: Annotated[list[str], Owner.USER]


class Ownership(BaseModel):
    team: Annotated[str, Owner.USER]
    maintainers: Annotated[list[str], Owner.USER]


class AccessTeam(BaseModel):
    name: Annotated[str, Owner.REGISTRY]
    permission: Annotated[str, Owner.REGISTRY]


class AccessControl(BaseModel):
    teams: Annotated[list[AccessTeam], Owner.REGISTRY]


class Governance(BaseModel):
    classification: Annotated[str, Owner.REGISTRY]
    contract_info: Annotated[str, Owner.REGISTRY]


class DvcStorage(BaseModel):
    remote_name: Annotated[str, Owner.REGISTRY]


class Storage(BaseModel):
    provider: Annotated[str, Owner.REGISTRY]
    bucket: Annotated[str, Owner.REGISTRY]
    prefix: Annotated[str, Owner.REGISTRY]
    endpoint: Annotated[str, Owner.REGISTRY]
    versioning: Annotated[bool, Owner.REGISTRY]
    dvc: Annotated[DvcStorage, Owner.REGISTRY]


def _a_path_inside_the_repo(v: str) -> str:
    # Catalog builders hand these paths to git and dvc, so each must be a
    # relative posix path inside the repo and never read as an option
    # (`--output=...`).
    if not v or v.startswith("-") or inside(Path("."), v, read="recorded", root_ok=True, dotdot="refuse") is None:
        raise ValueError("must be a relative posix path inside the repo: no leading '/' or '-', "
                         "no drive, no '..' and no backslash")
    return v


RepoPath = Annotated[str, AfterValidator(_a_path_inside_the_repo)]


class DataProductOutput(BaseModel):
    path: Annotated[RepoPath, Owner.PIPELINE]
    description: Annotated[str, Owner.PIPELINE]
    primary: Annotated[bool, Owner.PIPELINE]
    # Nothing stamps it any more, so an entry written by hand may leave it out.
    last_published: Annotated[str, Owner.REGISTRY] = ""


class DataProducts(BaseModel):
    primary: Annotated[str | None, Owner.PIPELINE] = None
    outputs: Annotated[list[DataProductOutput], Owner.PIPELINE] = Field(default_factory=list)


class Mirror(BaseModel):
    url: Annotated[str, Owner.REGISTRY]
    purpose: Annotated[str, Owner.REGISTRY]


class Repository(BaseModel):
    github_url: Annotated[str, Owner.REGISTRY]
    default_branch: Annotated[str, Owner.REGISTRY]
    visibility: Annotated[str, Owner.REGISTRY]
    mirror: Annotated[Mirror, Owner.REGISTRY]


class Status(BaseModel):
    state: Annotated[str, Owner.USER]
    last_updated: Annotated[datetime, Owner.REGISTRY]
    last_published_version: Annotated[str, Owner.REGISTRY]


class SchemaRef(BaseModel):
    """Where a data product's column schema is committed, relative to the repo
    root. Other keys the catalog site reads (`standard`, `version`) pass through."""

    model_config = ConfigDict(extra="allow")

    location: Annotated[RepoPath, Owner.MINTD]


# ---------------------------------------------------------------------------
# Metadata (top-level)
# ---------------------------------------------------------------------------


class Metadata(BaseModel):
    model_config = ConfigDict(extra="allow", serialize_by_alias=True)

    schema_version: Annotated[Literal["2.0"], Owner.MINTD]
    mint: Annotated[Mint, Owner.MINTD]
    project: Annotated[Project, Owner.MINTD]
    metadata: Annotated[ProjectMetadataBlock, Owner.USER]
    ownership: Annotated[Ownership, Owner.USER]
    access_control: Annotated[AccessControl, Owner.REGISTRY]
    governance: Annotated[Governance, Owner.REGISTRY]
    storage: Annotated[Storage | None, Owner.REGISTRY] = None
    data_products: Annotated[DataProducts, Owner.PIPELINE] = Field(default_factory=DataProducts)
    repository: Annotated[Repository, Owner.REGISTRY]
    status: Annotated[Status, Owner.PIPELINE]
    # BaseModel owns the name `schema`, hence the alias. serialize_by_alias
    # because to_catalog_entry() dumps without by_alias; exclude_if
    # so a product without a schema dumps exactly as before, with no
    # `"schema": null`.
    schema_: Annotated[SchemaRef | None, Owner.MINTD] = Field(
        default=None, alias="schema", exclude_if=lambda v: v is None
    )

    @classmethod
    def from_json_file(cls, path: Path) -> "Metadata":
        """Read file → parse JSON → validate via Pydantic.

        Raises FileNotFoundError if the file is missing, or
        pydantic.ValidationError if the bytes don't parse as JSON or the
        shape doesn't match the model.
        """
        data = path.read_text(encoding="utf-8")
        return cls.model_validate_json(data)

    def to_catalog_entry(self) -> CatalogEntry:
        """Project this Metadata onto a CatalogEntry. The catalog stores the
        model's JSON dump (not the file's raw JSON) except for the paths in
        CATALOG_EXCLUDED_PATHS (mint-internal provenance fields that describe
        the file, not the project).
        """
        dumped = self.model_dump(mode="json")
        for path in CATALOG_EXCLUDED_PATHS:
            dumped.pop(path, None)
        return CatalogEntry.model_validate(dumped)


def read_metadata_text(path: Path) -> str:
    """The text of the metadata.json at ``path``. One in another encoding, as a Windows editor can save it (UTF-16,
    Latin-1), is a ``MintdError`` saying so; a missing or unreadable one is still an ``OSError``."""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise MintdError("metadata.json must be UTF-8 text", hint="save it again as UTF-8, without a BOM") from exc


# ---------------------------------------------------------------------------
# Fast Sync Models
# ---------------------------------------------------------------------------


class FastPullResult(BaseModel):
    """Result of a fast-pull attempt. Sole consumer: ``data_ops.data_pull``,
    which owns the routing described per field below.

    Per-bucket routing (each out lands in at most one bucket, under its
    target, so a target with several outs can appear in more than one;
    anything in no bucket was fast-synced into the cache and is checked out):

    - ``fallback_targets`` — plain ``dvc pull`` can serve these (dvc-imports,
      md5-keyed outs, unparseable/hash-missing targets). Caller checks out any
      that are already fully cached, pulls the rest, counts all as pulled. A
      dvc-import here whose fallback ``dvc pull`` still fails to materialize
      it (version-aware producer bucket with no recorded version_id) is
      handed to the consumer-side import-rescue lane (``_import_rescue_ops``,
      via ``data_ops._checkout_pull_verify``) before it counts as an error.
    - ``blocked_targets`` — version-aware outs fast-sync could not serve at
      all (a guard fired, spot-check found drift, or the fetch errored):
      nothing was fetched for them. Never fed to ``dvc pull`` (documented
      broken on version-aware outs). Caller checks out any already fully
      cached; the rest error loudly and drive a non-zero exit.
      ``blocked_reasons`` has an entry for EVERY blocked target (producer
      invariant — both producers pair each append with a reason).
    - ``incomplete_targets`` — version-aware outs where some per-file
      downloads still failed after retries (cache blobs incomplete). Never
      checked out, never pulled; error loudly, non-zero exit. Each failed
      file is named in ``files_dir_failures`` (informational; the producer
      already warned once per out, with the failed-file count).

    Being outside every bucket does not guarantee workspace presence: the
    caller stat-verifies each checkout target post-hoc (data_ops'
    verify-and-retry pass), and a target ``dvc checkout`` claims but leaves
    absent joins the caller's error accounting — a data_pull-side lane,
    deliberately NOT a FastPullResult bucket because it applies to synced,
    cached-fallback, and cached-blocked targets alike.

    ``reason`` is a human summary for logs. ``success`` is True only when
    every bucket is empty.
    """
    model_config = ConfigDict(frozen=True)
    success: bool
    synced_count: int = 0
    fallback_targets: list[str] = Field(default_factory=list)
    incomplete_targets: list[str] = Field(default_factory=list)
    reason: str = ""
    files_dir_failures: list[str] = Field(default_factory=list)
    blocked_targets: list[str] = Field(default_factory=list)
    blocked_reasons: dict[str, str] = Field(default_factory=dict)


def _unwrap_container(tp: Any) -> Any:
    """Repeatedly unwrap Optional[T] and list[T] until reaching a non-container.

    Examples: Optional[Storage] -> Storage; list[AccessTeam] -> AccessTeam;
    Optional[list[AccessTeam]] -> AccessTeam.
    """
    while True:
        origin = get_origin(tp)
        if origin is Union or origin is types.UnionType:
            non_none = [a for a in get_args(tp) if a is not type(None)]
            if len(non_none) == 1:
                tp = non_none[0]
                continue
        elif origin is list:
            args = get_args(tp)
            if len(args) == 1:
                tp = args[0]
                continue
        return tp


def field_metadata(model_class: type[BaseModel], field_path: str) -> Owner:
    """Return the `Owner` annotation for a dotted field path.

    Examples:
        field_metadata(Metadata, "project.created_at") -> Owner.MINTD
        field_metadata(Metadata, "metadata.description") -> Owner.USER
        field_metadata(Metadata, "storage.dvc.remote_name") -> Owner.REGISTRY

    Raises KeyError if the path doesn't exist or the leaf has no Owner annotation.
    """
    parts = field_path.split(".")
    current: type[BaseModel] = model_class
    for i, part in enumerate(parts):
        if part not in current.model_fields:
            raise KeyError(f"Field '{part}' not found on {current.__name__}")
        info = current.model_fields[part]
        if i == len(parts) - 1:
            for m in info.metadata:
                if isinstance(m, Owner):
                    return m
            raise KeyError(f"No Owner annotation on '{field_path}'")
        inner = _unwrap_container(info.annotation)
        if not (isinstance(inner, type) and issubclass(inner, BaseModel)):
            raise KeyError(f"Cannot descend into non-model field '{part}' at '{field_path}'")
        current = inner
    raise KeyError("Empty field path")
