"""Slice 30: storage-state classifier tests.

10 classifier cases + 5 compute_storage_prefix cases. Each inline tempdir
exercises one state to pin the classification ladder + hint generator.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mintd._storage_state import (
    StorageState,
    compute_storage_prefix,
    inspect_storage,
    repair_hint,
)


def _write_metadata(tmp_path: Path, storage: dict | None) -> None:
    body: dict = {"project": {"name": "p", "type": "data"}}
    if storage is not None:
        body["storage"] = storage
    (tmp_path / "metadata.json").write_text(json.dumps(body))


def _write_dvc_config(
    tmp_path: Path,
    *,
    remote: str,
    url: str,
    quoted: bool = False,
    version_aware: str | None = None,
) -> None:
    cfg = tmp_path / ".dvc" / "config"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    section = f"'remote \"{remote}\"'" if quoted else f'remote "{remote}"'
    body = f"[core]\n    remote = {remote}\n[{section}]\n    url = {url}\n"
    if version_aware is not None:
        body += f"    version_aware = {version_aware}\n"
    cfg.write_text(body)


# ---------- classifier ----------------------------------------------

def test_inspect_storage_fresh(tmp_path: Path) -> None:
    """No metadata.json, no .dvc/config => FRESH."""
    inspection = inspect_storage(tmp_path)
    assert inspection.state == StorageState.FRESH


@pytest.mark.parametrize("value", ["[]", '"x"', "3", "null"])
def test_inspect_storage_treats_a_metadata_json_that_is_not_an_object_as_absent(tmp_path: Path, value: str) -> None:
    """Every caller (check, publish, data push, import's producer tree) used to
    crash on `.get`. Mutation: drop the object check -> AttributeError, red."""
    (tmp_path / "metadata.json").write_text(value)
    assert inspect_storage(tmp_path).state == StorageState.FRESH


@pytest.mark.parametrize("encoding", ["utf-16", "latin-1"])
def test_inspect_storage_treats_a_metadata_json_that_is_not_utf8_as_absent(tmp_path: Path, encoding: str) -> None:
    """As it treats broken JSON. `import --all` reads only the remote's name from the producer's tree, and the
    producer's metadata.json in another encoding stopped it. Mutation: catch only JSONDecodeError -> red."""
    (tmp_path / "metadata.json").write_bytes('{"description": "Café"}'.encode(encoding))
    _write_dvc_config(tmp_path, remote="storage", url="s3://bucket/lab/p/")
    inspection = inspect_storage(tmp_path)
    assert (inspection.state, inspection.dvc_remote_name) == (StorageState.PARTIAL_DVC_ONLY, "storage")


def test_inspect_storage_initialized_matching(tmp_path: Path) -> None:
    """Both sides present, name + URL match => INITIALIZED."""
    _write_metadata(tmp_path, {
        "provider": "s3", "bucket": "b", "prefix": "lab/p/",
        "endpoint": "", "versioning": True,
        "dvc": {"remote_name": "p"},
    })
    _write_dvc_config(tmp_path, remote="p", url="s3://b/lab/p/")
    assert inspect_storage(tmp_path).state == StorageState.INITIALIZED


def test_inspect_storage_partial_meta_only(tmp_path: Path) -> None:
    """metadata.storage present, no .dvc/config => PARTIAL_META_ONLY.

    Critical ladder-order regression: bucket=="" with NO .dvc/config
    must be PARTIAL_META_ONLY (not BUCKET_EMPTY) so the hint doesn't
    dereference a nonexistent dvc_url.
    """
    _write_metadata(tmp_path, {
        "provider": "s3", "bucket": "", "prefix": "lab/p/",
        "endpoint": "", "versioning": True,
        "dvc": {"remote_name": "p"},
    })
    assert inspect_storage(tmp_path).state == StorageState.PARTIAL_META_ONLY


def test_inspect_storage_partial_dvc_only(tmp_path: Path) -> None:
    """No metadata.storage, .dvc/config present => PARTIAL_DVC_ONLY."""
    _write_metadata(tmp_path, None)
    _write_dvc_config(tmp_path, remote="p", url="s3://b/lab/p/")
    assert inspect_storage(tmp_path).state == StorageState.PARTIAL_DVC_ONLY


def test_inspect_storage_name_mismatch(tmp_path: Path) -> None:
    """Both present, names differ => NAME_MISMATCH."""
    _write_metadata(tmp_path, {
        "provider": "s3", "bucket": "b", "prefix": "lab/p/",
        "endpoint": "", "versioning": True,
        "dvc": {"remote_name": "old_name"},
    })
    _write_dvc_config(tmp_path, remote="new_name", url="s3://b/lab/p/")
    assert inspect_storage(tmp_path).state == StorageState.NAME_MISMATCH


def test_inspect_storage_url_mismatch(tmp_path: Path) -> None:
    """Both present, names match, URLs differ => URL_MISMATCH."""
    _write_metadata(tmp_path, {
        "provider": "s3", "bucket": "b", "prefix": "lab/p/",
        "endpoint": "", "versioning": True,
        "dvc": {"remote_name": "p"},
    })
    _write_dvc_config(tmp_path, remote="p", url="s3://b/lab/different/")
    assert inspect_storage(tmp_path).state == StorageState.URL_MISMATCH


def test_inspect_storage_bucket_empty(tmp_path: Path) -> None:
    """bucket="" + .dvc/config populated => BUCKET_EMPTY."""
    _write_metadata(tmp_path, {
        "provider": "s3", "bucket": "", "prefix": "lab/p/",
        "endpoint": "", "versioning": True,
        "dvc": {"remote_name": "p"},
    })
    _write_dvc_config(tmp_path, remote="p", url="s3://cooper-globus/lab/p/")
    inspection = inspect_storage(tmp_path)
    assert inspection.state == StorageState.BUCKET_EMPTY
    hint = repair_hint(inspection)
    assert hint is not None
    assert "cooper-globus" in hint


def test_inspect_storage_bucket_empty_overrides_url_mismatch(tmp_path: Path) -> None:
    """bucket="" wins over URL_MISMATCH when both apply."""
    _write_metadata(tmp_path, {
        "provider": "s3", "bucket": "", "prefix": "lab/p/different/",
        "endpoint": "", "versioning": True,
        "dvc": {"remote_name": "p"},
    })
    _write_dvc_config(tmp_path, remote="p", url="s3://cooper-globus/lab/p/")
    assert inspect_storage(tmp_path).state == StorageState.BUCKET_EMPTY


def test_inspect_storage_handles_single_quoted_dvc_section(tmp_path: Path) -> None:
    """['remote "name"'] section header (some DVC builds)."""
    _write_metadata(tmp_path, {
        "provider": "s3", "bucket": "b", "prefix": "lab/p/",
        "endpoint": "", "versioning": True,
        "dvc": {"remote_name": "p"},
    })
    _write_dvc_config(tmp_path, remote="p", url="s3://b/lab/p/", quoted=True)
    assert inspect_storage(tmp_path).state == StorageState.INITIALIZED


def test_inspect_storage_normalizes_trailing_slash(tmp_path: Path) -> None:
    """Trailing slash on one side only must NOT trigger URL_MISMATCH."""
    _write_metadata(tmp_path, {
        "provider": "s3", "bucket": "b", "prefix": "lab/p/",
        "endpoint": "", "versioning": True,
        "dvc": {"remote_name": "p"},
    })
    _write_dvc_config(tmp_path, remote="p", url="s3://b/lab/p")
    assert inspect_storage(tmp_path).state == StorageState.INITIALIZED


# ---------- compute_storage_prefix ----------------------------------

def test_compute_storage_prefix_labonly() -> None:
    assert compute_storage_prefix(
        classification="labonly", project_name="data_foo"
    ) == "lab/data_foo/"


def test_compute_storage_prefix_public() -> None:
    assert compute_storage_prefix(
        classification="public", project_name="data_foo"
    ) == "pub/data_foo/"


def test_compute_storage_prefix_licensed_requires_slug() -> None:
    with pytest.raises(ValueError, match="requires a slug"):
        compute_storage_prefix(
            classification="licensed", project_name="data_foo", slug=None
        )


def test_compute_storage_prefix_licensed_with_slug() -> None:
    assert compute_storage_prefix(
        classification="licensed", project_name="data_foo", slug="optum"
    ) == "optum/data_foo/"


def test_compute_storage_prefix_licensed_rejects_bad_slug() -> None:
    """Slug becomes a top-level S3 segment so it MUST be URL-safe."""
    with pytest.raises(ValueError, match="must match"):
        compute_storage_prefix(
            classification="licensed", project_name="data_foo", slug="bad slug"
        )


@pytest.mark.parametrize("slug", ["pub", "PUB", "lab", "Lab", "share", ".", ".."])
def test_a_licensed_slug_cant_be_a_tier_or_a_dot_segment(slug: str) -> None:
    """`pub` would put licensed data in the public tier (`pub/demo/`), `lab` in the lab tier, `share` in the
    share lane; `.` and `..` build keys S3 and DVC read differently. Mutation: drop the reserved check -> red."""
    with pytest.raises(ValueError, match="reserved: pub, lab, share, ., ..") as raised:
        compute_storage_prefix(classification="licensed", project_name="demo", slug=slug)
    assert repr(slug) in str(raised.value)


def test_a_licensed_slug_ending_in_a_newline_is_refused() -> None:
    """`$` matches before a trailing newline, so `match` let `acme\\n` through. Mutation: back to match -> red."""
    with pytest.raises(ValueError, match="must match"):
        compute_storage_prefix(classification="licensed", project_name="demo", slug="acme\n")


def test_compute_storage_prefix_rejects_unknown_tier() -> None:
    with pytest.raises(ValueError, match="unknown classification"):
        compute_storage_prefix(
            classification="contract",  # type: ignore[arg-type]
            project_name="data_foo",
        )


# ---------- version_aware reader -------------------------------------

@pytest.mark.parametrize(
    "value,expected",
    [
        (None, False), ("true", True), ("True", True), ("false", False), ("maybe", False),
        ("%true", False), ("true  # since the bucket got versioning", True), ('"true"', True),
    ],
    ids=["absent", "true", "True", "false", "garbage", "percent", "inline-comment", "quoted"],
)
def test_inspect_storage_reads_version_aware(
    tmp_path: Path, value: str | None, expected: bool
) -> None:
    """`dvc remote modify <r> version_aware true` writes the lowercase word; a
    hand-edited value configparser cannot read is the md5 layout, never a
    traceback out of a read-only classifier -- including a `%`, which the
    parser's default interpolation would otherwise raise on. dvc's own reader
    strips an inline comment and quotes, so those read as dvc reads them.

    Mutations: `_version_aware` returning True unconditionally reddens `absent`
    and `garbage`; returning False reddens `true`.
    """
    _write_metadata(tmp_path, None)
    _write_dvc_config(tmp_path, remote="p", url="s3://b/p/", version_aware=value)

    assert inspect_storage(tmp_path).dvc_version_aware is expected


def test_inspect_storage_reads_version_aware_in_the_quoted_header_form(tmp_path: Path) -> None:
    """The flag lives under whichever header spelling dvc used for the remote."""
    _write_metadata(tmp_path, None)
    _write_dvc_config(tmp_path, remote="p", url="s3://b/p/", quoted=True, version_aware="true")

    assert inspect_storage(tmp_path).dvc_version_aware is True


@pytest.mark.parametrize(
    "extra,expected",
    [("    worktree = true\n", True), ("    worktree = true\n    version_aware = false\n", False)],
    ids=["worktree-implies-version-aware", "explicit-false-wins"],
)
def test_inspect_storage_treats_a_worktree_remote_as_version_aware(
    tmp_path: Path, extra: str, expected: bool
) -> None:
    """dvc turns `version_aware` on for a `worktree = true` remote that does
    not set it (`data_cloud.get_remote`), so its pulls need per-file version
    IDs exactly like an explicit `version_aware = true` remote.

    Mutation: read only the `version_aware` key -> the first row reddens.
    """
    _write_metadata(tmp_path, None)
    _write_dvc_config(tmp_path, remote="p", url="s3://b/p/")
    cfg = tmp_path / ".dvc" / "config"
    cfg.write_text(cfg.read_text() + extra)

    assert inspect_storage(tmp_path).dvc_version_aware is expected
