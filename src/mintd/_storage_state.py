"""Storage state inspection + canonical prefix computation.

Pure-function classifier reading ``metadata.json`` and ``.dvc/config`` to
detect storage configuration drift, plus the single source of truth for
mapping a classification tier (labonly / public / licensed) to its S3
prefix layout. No network, no subprocess, no DVC invocation.

Slice 30:
- Ports v1's ``utils/storage_state.py`` classifier, adds a 7th state
  (``BUCKET_EMPTY``) for the lab's actual drift mode.
- Adds ``compute_storage_prefix`` (replaces v1's three-tier
  ``api.compute_storage_prefix`` with the slice-30 three-tier shape
  where ``licensed`` puts the slug at the bucket root).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from .errors import MintdError


SLUG_REGEX = re.compile(r"^[a-zA-Z0-9._-]+$")
# A licensed slug sits at the bucket root, so it can't be another tier's root or a dot segment.
RESERVED_SLUGS = frozenset({"pub", "lab", "share", ".", ".."})


def path_segment_ok(name: str) -> bool:
    """``name`` is safe as one S3 key segment: SLUG_REGEX whole (no trailing newline), and not ``.``/``..``."""
    return bool(SLUG_REGEX.fullmatch(name)) and name not in (".", "..")


def slug_problem(slug: str) -> str | None:
    """Why ``slug`` can't be a licensed slug, or None."""
    if not SLUG_REGEX.fullmatch(slug):
        return f"licensed slug {slug!r} must match {SLUG_REGEX.pattern}"
    if slug.lower() in RESERVED_SLUGS:
        return f"licensed slug {slug!r} is reserved: pub, lab, share, ., .."
    return None


class StorageState(StrEnum):
    FRESH = "fresh"
    INITIALIZED = "initialized"
    PARTIAL_META_ONLY = "partial_meta_only"
    PARTIAL_DVC_ONLY = "partial_dvc_only"
    NAME_MISMATCH = "name_mismatch"
    URL_MISMATCH = "url_mismatch"
    BUCKET_EMPTY = "bucket_empty"


@dataclass(frozen=True)
class StorageInspection:
    state: StorageState
    metadata_remote_name: str | None
    metadata_url: str | None
    metadata_bucket: str | None
    metadata_prefix: str | None
    dvc_remote_name: str | None
    dvc_url: str | None
    metadata_path: Path
    dvc_config_path: Path
    # ``version_aware = true`` on the default remote in ``.dvc/config``: the S3
    # key is then the file's real path and a consumer's pull needs the version
    # ID recorded in the pointer, which is what the delivery gate checks for.
    dvc_version_aware: bool = False
    # A ``version_aware`` or ``worktree`` dvc refuses: the remote is then never
    # read as version-aware, and ``check`` reports this instead.
    dvc_refused: "VersionAwareRefused | None" = None


def inspect_storage(project_path: Path) -> StorageInspection:
    """Classify a project's storage state. Pure function.

    Reads ``metadata.json`` and ``.dvc/config``; returns a
    ``StorageInspection`` whose ``state`` is one of seven values per
    ``StorageState``. The classification ladder (order matters, per
    slice-30 review fix):

    1. No metadata storage block AND no DVC remote -> FRESH.
    2. Metadata storage block present AND no DVC remote ->
       PARTIAL_META_ONLY. Hint can't reference a DVC host.
    3. DVC remote present AND no metadata storage block ->
       PARTIAL_DVC_ONLY.
    4. Both present, metadata bucket == "" -> BUCKET_EMPTY. Guaranteed
       dvc_url is set so the hint can name the real bucket.
    5. Both present, remote names differ -> NAME_MISMATCH.
    6. Both present, URLs differ (after rstrip("/")) -> URL_MISMATCH.
    7. Otherwise -> INITIALIZED.
    """
    metadata_path = project_path / "metadata.json"
    dvc_config_path = project_path / ".dvc" / "config"

    from ._dvc_state import remote_key

    meta_bucket, meta_prefix, meta_name, meta_block_present, _ = _read_metadata_storage(metadata_path)
    dvc_name, dvc_url, dvc_version_aware, dvc_refused = _read_dvc_config(dvc_config_path)

    meta_url: str | None = None
    if meta_bucket and meta_prefix:
        meta_url = f"s3://{meta_bucket}/{meta_prefix}"

    n_meta = _normalize_url(meta_url)
    n_dvc = _normalize_url(dvc_url)

    state: StorageState
    if not meta_block_present and dvc_name is None:
        state = StorageState.FRESH
    elif meta_block_present and dvc_name is None:
        state = StorageState.PARTIAL_META_ONLY
    elif not meta_block_present and dvc_name is not None:
        state = StorageState.PARTIAL_DVC_ONLY
    elif meta_bucket == "":
        state = StorageState.BUCKET_EMPTY
    elif meta_name and dvc_name and remote_key(meta_name) != remote_key(dvc_name):
        state = StorageState.NAME_MISMATCH
    elif n_meta and n_dvc and n_meta != n_dvc:
        state = StorageState.URL_MISMATCH
    else:
        state = StorageState.INITIALIZED

    return StorageInspection(
        state=state,
        metadata_remote_name=meta_name,
        metadata_url=meta_url,
        metadata_bucket=meta_bucket,
        metadata_prefix=meta_prefix,
        dvc_remote_name=dvc_name,
        dvc_url=dvc_url,
        metadata_path=metadata_path,
        dvc_config_path=dvc_config_path,
        dvc_version_aware=dvc_version_aware,
        dvc_refused=dvc_refused,
    )


def repair_hint(inspection: StorageInspection) -> str | None:
    """Return the manual-repair instruction for a non-healthy state.

    Returns None for FRESH and INITIALIZED. For other states, returns a
    short instruction naming the user's actual on-disk values so they
    can edit ``metadata.json`` or ``.dvc/config`` by hand. No DVC
    commands are run by mintd.
    """
    state = inspection.state
    if state in (StorageState.FRESH, StorageState.INITIALIZED):
        return None

    if state == StorageState.BUCKET_EMPTY:
        host = urlparse(inspection.dvc_url).netloc if inspection.dvc_url else ""
        return (
            f"storage.bucket is empty in metadata.json. From .dvc/config "
            f"the bucket is {host!r}. Edit metadata.json and set "
            f"storage.bucket to {host!r}."
        )

    if state == StorageState.PARTIAL_META_ONLY:
        from ._dvc_state import read_dvc_config, remote_key

        name = inspection.metadata_remote_name or "<remote>"
        try:
            remotes = read_dvc_config(inspection.dvc_config_path.parent.parent, "repo")["remote"]
        except MintdError as exc:  # `dvc remote add` would fail on it too
            return f"{exc}; {exc.hint}"
        if remote_key(name) in remotes:
            return f".dvc/config has remote {name!r} but sets no default remote. Run: dvc remote default {name}"
        return (
            f"metadata.storage is configured but .dvc/config has no remote. "
            f"Run: dvc remote add -d {inspection.metadata_remote_name or '<remote>'} "
            f"{inspection.metadata_url or '<reconstructed-url>'}"
        )

    if state == StorageState.PARTIAL_DVC_ONLY:
        host = ""
        path = ""
        if inspection.dvc_url:
            parsed = urlparse(inspection.dvc_url)
            host = parsed.netloc
            path = parsed.path.lstrip("/")
        return (
            f".dvc/config has remote {inspection.dvc_remote_name!r} at "
            f"{inspection.dvc_url!r} but metadata.json has no storage "
            f"block. Edit metadata.json to add a storage object with "
            f"bucket={host!r}, prefix={path!r}, "
            f"dvc.remote_name={inspection.dvc_remote_name!r}."
        )

    if state == StorageState.NAME_MISMATCH:
        return (
            f"metadata.storage.dvc.remote_name is "
            f"{inspection.metadata_remote_name!r} but .dvc/config has "
            f"remote {inspection.dvc_remote_name!r}. Pick one: edit "
            f"metadata.json or run 'dvc remote rename "
            f"{inspection.dvc_remote_name} {inspection.metadata_remote_name}'."
        )

    if state == StorageState.URL_MISMATCH:
        return (
            f"metadata reconstructs to {inspection.metadata_url!r} but "
            f".dvc/config has {inspection.dvc_url!r}. Decide which is "
            f"correct, then edit the other to match."
        )

    return None


def compute_storage_prefix(
    *,
    classification: Literal["labonly", "public", "licensed"],
    project_name: str,
    slug: str | None = None,
) -> str:
    """Build the canonical S3 path segment for a project.

    Single source of truth for ``metadata.storage.prefix`` and the DVC
    remote URL suffix. Slice 30 collapses v1's separate ``licensed`` /
    ``contract`` tiers into one ``licensed`` tier where the slug sits
    at the bucket root (no wrapper segment).

    labonly  -> lab/<project>/
    public   -> pub/<project>/
    licensed -> <slug>/<project>/   (slug required; URL-safe)
    """
    if classification == "labonly":
        return f"lab/{project_name}/"
    if classification == "public":
        return f"pub/{project_name}/"
    if classification == "licensed":
        if not slug:
            raise ValueError("classification 'licensed' requires a slug")
        if problem := slug_problem(slug):
            raise ValueError(problem)
        return f"{slug}/{project_name}/"
    raise ValueError(
        f"unknown classification {classification!r}; expected one of "
        f"labonly / public / licensed"
    )


def refuse_a_wider_tier(root: Path, url: str, folder: str, named_in: str) -> None:
    """Raise when an upload would land in a folder of a wider tier than the product's own: ``pub/``, or the bucket's
    top, unless metadata.json says public, and for licensed data any folder but its licensor's, the first one of
    metadata.json's prefix. ``private``, which `mintd init` wrote for every tier up to v0.18.0, is read as the tier of
    that first folder.
    ``folder`` is where in the bucket ``url`` leads, as the one that uploads reads it, and ``named_in`` is where the url
    is set. Nothing is ever deleted from S3, so what lands there stays. Any other folder passes (`check` reports a url
    that isn't metadata.json's), and so does a project with no metadata.json. A ``url`` that holds ``%(`` is refused for
    every project, since dvc fills it in and mintd reads it as written."""
    if "%(" in url:
        raise MintdError(f"nothing was uploaded: dvc fills in the %(...)s part of {url}, so mintd can't tell where "
                         f"{named_in} sends it: write the address out in full")
    bucket, prefix, _, _, tier = _read_metadata_storage(root / "metadata.json")
    # The top folder it lands in, after the prefix the bucket itself can hold (`bucket/team`). It is empty at the top of
    # the bucket, where each file lands in the first folder of its own path: a tracked `pub/a.csv` would be public.
    inner = (bucket or "").strip("/").partition("/")[2]
    top = f"{folder.strip('/')}/".removeprefix(f"{inner}/").lstrip("/").split("/")[0]
    own = (prefix or "").strip("/").split("/")[0] or None  # with none recorded, no folder is a licensed product's own
    if tier == "private":
        tier = {"pub": "public", "lab": "labonly", None: None}.get(own, "licensed")
    wider = (top in RESERVED_SLUGS or top != own) if tier == "licensed" else (top in ("", "pub") and tier != "public")
    if wider and url.lower().startswith("s3://") and (root / "metadata.json").is_file():
        raise MintdError(
            f"nothing was uploaded: {tier or 'untiered'} data (metadata.json: {prefix or 'no folder'}) can't go to "
            f"{f'{top}/' if top else 'the top of the bucket'}, where {named_in} sends it ({url})",
            hint=f"correct the url of {named_in}; a product's tier is changed by the maintainer")


# ---------- helpers --------------------------------------------------


def _read_metadata_storage(
    metadata_path: Path,
) -> tuple[str | None, str | None, str | None, bool, str | None]:
    """Return (bucket, prefix, remote_name, storage_block_present, classification in lower case). What metadata.json
    doesn't give is None, and so is all of it when the file is missing or isn't a JSON object."""
    try:
        data = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):  # ValueError: broken JSON, or not UTF-8
        data = None
    storage, governance = (data.get(name) if isinstance(data, dict) else None for name in ("storage", "governance"))
    tier = str(governance.get("classification") or "").lower() or None if isinstance(governance, dict) else None
    if not isinstance(storage, dict):
        return None, None, None, False, tier
    bucket = storage.get("bucket")
    prefix = storage.get("prefix")
    dvc = storage.get("dvc") or {}
    name = dvc.get("remote_name") if isinstance(dvc, dict) else None
    return (
        bucket if isinstance(bucket, str) else None,
        prefix if isinstance(prefix, str) else None,
        name if isinstance(name, str) and name else None,
        True,
        tier,
    )


def _read_dvc_config(config_path: Path) -> tuple[str | None, str | None, bool, VersionAwareRefused | None]:
    """Return (default_remote_name, url, version_aware, refused) from .dvc/config.

    Read through ``_dvc_state``'s DVC config reader, as dvc reads it; the default is
    ``core.remote`` (``default_remote_in``). With none set, or a config dvc can't read,
    there is no default remote (``repair_hint`` says which).

    ``version_aware`` is that remote's ``version_aware = true`` flag. Only the
    committed ``.dvc/config`` is read, never ``config.local``: a consumer's
    clone carries the former and not the latter, and the flag decides whether
    their pull needs an S3 version ID per file. ``refused`` is set when that flag
    is one dvc refuses: it then reads as False, and ``check`` reports it.
    """
    from ._dvc_state import default_remote_in, read_dvc_config_text

    try:
        conf = read_dvc_config_text(config_path.read_text(encoding="utf-8"), str(config_path))
    except (OSError, UnicodeDecodeError, MintdError):
        return None, None, False, None  # a read-only classifier: a config dvc can't read either reads as no remote
    name = default_remote_in(conf)
    section = conf["remote"].get(name) if name else None
    url = (section.get("url") or None) if section is not None else None
    try:
        aware = remote_is_version_aware(section.get, name) if section is not None and name else False
    except VersionAwareRefused as exc:  # never read as version-aware; check reports it
        return name, url, False, exc
    try:
        # dvc's schema checks every remote's flags when it loads the config, the default's or not.
        for other, values in sorted(conf["remote"].items()):
            if other != name:
                _dvc_bool(values.get, other, "version_aware")
                _dvc_bool(values.get, other, "worktree")
    except VersionAwareRefused as exc:  # another remote's: check reports it; the default's flag stands
        return name, url, aware, exc
    return name, url, aware, None


class VersionAwareRefused(MintdError):
    """A remote's ``version_aware`` or ``worktree`` that dvc refuses: one it reads as
    neither true nor false, so it refuses the whole config (its schema's ``Bool``), or
    ``version_aware = false`` on a ``worktree`` remote (``worktree``), which it refuses
    when it opens the remote. ``where`` is the file the value is in: a clone carries
    ``.dvc/config`` and never ``.dvc/config.local``, so the fix for one in
    ``.dvc/config`` is a commit, even where a ``config.local`` overrides it on this
    machine."""

    def __init__(self, remote: str, key: str, value: object, *, where: str = ".dvc/config",
                 worktree: bool = False) -> None:
        self.remote, self.key, self.value, self.worktree = remote, key, value, worktree
        committed = where == ".dvc/config"
        whom = "in any clone of the project" if committed else "on this machine"
        fix = "true" if worktree else "true or false"
        super().__init__(
            f"the DVC remote {remote} sets version_aware to false on a worktree remote in {where}, which dvc refuses: "
            f"push and pull fail {whom}" if worktree else
            f"the DVC remote {remote} sets {key} to {value!r} in {where}, which dvc reads as neither true nor false, "
            f"so dvc refuses the config {whom}",
            hint=f"set {key} to {fix} in {where}" + (" and commit it" if committed else ""),
        )

    def at(self, where: str) -> VersionAwareRefused:
        """The same refusal, naming ``where`` as the file the value is in."""
        return VersionAwareRefused(self.remote, self.key, self.value, where=where, worktree=self.worktree)


def _dvc_bool(setting: Callable[[str], str | None], remote: str, key: str) -> bool | None:
    """``key`` as dvc's schema reads it: None when unset, else true or false once
    lowercased; anything else raises ``VersionAwareRefused``."""
    raw = setting(key)
    if raw is None:
        return None
    value = str(raw).lower()  # dvc's Bool: lowercased, then exactly one of two
    if value not in ("true", "false"):
        raise VersionAwareRefused(remote, key, raw)
    return value == "true"


def remote_is_version_aware(setting: Callable[[str], str | None], remote: str) -> bool:
    """dvc's rule for the remote ``remote``, whose settings ``setting`` reads one
    key at a time, as ``_dvc_state.read_dvc_config`` leaves them: ``version_aware``,
    else ``worktree`` (dvc turns version_aware on for a worktree remote that
    doesn't set it). Each must read as true or false once lowercased, as dvc's
    schema requires; anything else (`yes`, `1`, `true ; note`) raises
    ``VersionAwareRefused``. The one reader of this setting, for storage
    inspection, push and ``check`` alike."""
    # Both read first: dvc refuses the config when either one is neither true nor false.
    explicit, worktree = _dvc_bool(setting, remote, "version_aware"), _dvc_bool(setting, remote, "worktree")
    if worktree and explicit is False:  # data_cloud.get_remote: "worktree remotes require version_aware cloud"
        raise VersionAwareRefused(remote, "version_aware", setting("version_aware"), worktree=True)
    if explicit is not None:
        return explicit
    # dvc (data_cloud.get_remote) turns version_aware on for a worktree
    # remote that does not set it.
    return bool(worktree)


def _normalize_url(url: str | None) -> str | None:
    if url is None:
        return None
    return url.rstrip("/")
