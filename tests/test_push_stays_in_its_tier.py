"""`data push` and `cache push` never upload to a folder of a wider tier than the product's own
(`_storage_state.refuse_a_wider_tier`): only a public product goes to `pub/`, and a licensed one only to its own
licensor's folder. The folder judged is the one the upload would go to; where dvc could read an address differently,
its own reader is asked too (`_dvc_uploads_to`). `test_push_journey.py` runs the refusals with real dvc.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from mintd._cache_ops import cache_push
from mintd._config import Config
from mintd._console import Reporter
from mintd._dvc_state import upload_url
from mintd._storage_state import compute_storage_prefix, refuse_a_wider_tier
from mintd.data_ops import data_push
from mintd.errors import MintdError
from tests._fakes.dvc_ops import _FakeDvcOps

OWN = {"labonly": "lab/demo/", "public": "pub/demo/", "private": "lab/demo/", "licensed": "vendor_a/demo/"}


def _project(root: Path, tier: str | None, config: str | dict[str, str], *, prefix: str | None = None,
             bucket: str = "b", local: str = "") -> Path:
    """A project of `tier` whose metadata.json records `prefix` (its tier's own folder unless given). `config` is
    `.dvc/config`'s remotes, name -> url, the first one the default; a bare url is one remote, `storage`."""
    storage = {"bucket": bucket, "prefix": OWN[tier or "private"] if prefix is None else prefix}
    (root / "metadata.json").write_text(json.dumps(
        {"governance": {} if tier is None else {"classification": tier}, "storage": storage}), encoding="utf-8")
    (root / ".dvc").mkdir()
    (root / ".dvc" / "config").write_text(_config({"storage": config} if isinstance(config, str) else config),
                                          encoding="utf-8")
    if local:
        (root / ".dvc" / "config.local").write_text(local, encoding="utf-8")
    return root


def _config(remotes: dict[str, str]) -> str:
    return f"[core]\n    remote = {next(iter(remotes))}\n" + "".join(map(_remote, remotes, remotes.values()))


def _remote(name: str, url: str) -> str:
    return f"['remote \"{name}\"']\n    url = {url}\n"


def _dvc_uploads_to(root: Path) -> str:
    """The top folder of the bucket `dvc push` uploads to, by dvc's own reader of the same files."""
    from dvc.config import Config as DvcConfig
    from dvc.fs import get_cloud_fs

    config = DvcConfig(str(root / ".dvc"))
    return get_cloud_fs(config, name=config["core"]["remote"])[2].split("/")[1]


def _refused(root: Path, remote: str | None = None) -> MintdError:
    """`data push`'s refusal; dvc was never asked to push."""
    dvc_ops = _FakeDvcOps()
    with pytest.raises(MintdError) as raised:
        data_push(project_path=root, dvc_ops=dvc_ops, remote=remote)
    assert dvc_ops.push_calls == []
    return raised.value


def _pushes(root: Path, remote: str | None = None) -> None:
    dvc_ops = _FakeDvcOps()
    data_push(project_path=root, dvc_ops=dvc_ops, remote=remote)
    assert len(dvc_ops.push_calls) == 1


def test_the_refusal_names_the_tier_both_files_and_both_folders(tmp_path: Path) -> None:
    exc = _refused(_project(tmp_path, "labonly", "s3://b/pub/demo"))
    assert str(exc) == (
        "nothing was uploaded: labonly data (metadata.json: lab/demo/) can't go to pub/, "
        "where remote storage in .dvc/config sends it (s3://b/pub/demo)")
    assert exc.hint == ("correct the url of remote storage in .dvc/config; "
                        "a product's tier is changed by the maintainer")


@pytest.mark.parametrize("url", ["s3://b/" + compute_storage_prefix(classification="public", project_name="demo"),
                                 "s3://b/pub", "s3://b/pub/", "S3://b/pub/demo", "s3://another-bucket/pub/demo"])
def test_a_lab_only_product_never_goes_to_the_public_folder(tmp_path: Path, url: str) -> None:
    assert f"can't go to pub/, where remote storage in .dvc/config sends it ({url})" in str(
        _refused(_project(tmp_path, "labonly", url)))


@pytest.mark.parametrize("bucket, url", [
    ("b/team", "s3://b/team/pub/demo"), ("b/team/", "s3://b/team/pub/demo"), ("b/team", "s3://b/team//pub/demo"),
    ("b/team", "s3://b/pub/demo"),
])
def test_a_bucket_that_holds_a_prefix_is_read_past(tmp_path: Path, bucket: str, url: str) -> None:
    """`storage.bucket` can be `b/team`: init then writes `s3://b/team/lab/demo/`, and the tier's folder is the one
    after `team/`, however many slashes join them. Mutation: judge the first folder after the bucket's name -> all but
    the last case red."""
    exc = _refused(_project(tmp_path, "labonly", url, bucket=bucket))
    assert f"can't go to pub/, where remote storage in .dvc/config sends it ({url})" in str(exc)


@pytest.mark.parametrize("remotes", [
    {"storage": "remote://base/demo", "base": "s3://b/pub/"},
    {"storage": "remote://Base/pub/demo", "base": "s3://b"},
    {"storage": "remote://mid/demo", "mid": "remote://base/pub", "base": "s3://b"},
])
def test_a_remote_that_points_at_another_is_followed(tmp_path: Path, remotes: dict[str, str]) -> None:
    """dvc puts `remote://<base>/<path>` at <base>'s url and the path. Mutation: follow one step only -> the first and
    the last case red."""
    exc = _refused(_project(tmp_path, "labonly", remotes))
    assert "can't go to pub/, where remote storage in .dvc/config sends it (s3://b/pub/" in str(exc)


@pytest.mark.parametrize("remotes, top", [
    ({"storage": "s3://b/vendor_a;x/demo"}, "vendor_a;x"),
    ({"storage": '"s3://b/vendor_a#x/demo"'}, "vendor_a#x"),
    ({"storage": "remote://base/demo", "base": '"s3://b/vendor_a#x"'}, "vendor_a#x"),
    ({"storage": '"s3://b/pub#"'}, "pub"),
    ({"storage": "s3://b/pub?x/demo"}, "pub"),
    ({"storage": '"remote://base/pub#x"', "base": "s3://b"}, "pub"),
])
def test_the_folder_is_the_whole_name_dvc_reads(tmp_path: Path, remotes: dict[str, str], top: str) -> None:
    """dvc keeps a `;` and a `#` in a folder's name, so `vendor_a#x/` isn't the licensor's `vendor_a/`. It drops a `?`
    and what follows, a `#` with nothing after it, and in a `remote://` url any `#` and what follows. Mutations: drop
    every `#` -> the second and third cases red; keep an empty one -> the fourth red; keep a `?` -> the fifth red; keep
    the `#` of a `remote://` url -> the last red."""
    root = _project(tmp_path, "licensed", remotes)
    assert _dvc_uploads_to(root) == top
    assert f"can't go to {top}/, where remote storage in .dvc/config sends it" in str(_refused(root))


@pytest.mark.parametrize("remotes, region, address", [
    ({"storage": "s3://b/%(region)s"}, "pub", "s3://b/%(region)s"),
    ({"storage": "%(region)s://b/pub"}, "s3", "%(region)s://b/pub"),
    ({"storage": "remote://%(region)s/demo", "open": "s3://b/pub"}, "open", "remote://%(region)s/demo"),
    ({"storage": "remote://base/%(region)s", "base": "s3://b"}, "pub", "remote://base/%(region)s"),
    ({"storage": "remote://mid", "mid": "remote://base/a", "base": "s3://b/%(region)s"}, "pub", "s3://b/%(region)s/a/"),
])
@pytest.mark.parametrize("tier", ["labonly", "public"])
def test_an_address_dvc_fills_in_is_refused(
    tmp_path: Path, remotes: dict[str, str], region: str, address: str, tier: str,
) -> None:
    """dvc puts a remote's `region` where its url says `%(region)s`, and mintd reads the url as written: each of these
    goes to `pub/`. A public product is refused too: the check after a push looks at the url as written. Mutations: look
    for `%(` once the chain is followed -> the third and fourth cases red; judge the tier first -> each public case red.
    """
    root = _project(tmp_path, tier, {name: f"{url}\n    region = {region}" for name, url in remotes.items()})
    assert _dvc_uploads_to(root) == "pub"
    assert str(_refused(root)) == (
        f"nothing was uploaded: dvc fills in the %(...)s part of {address}, so mintd can't tell where remote storage "
        "in .dvc/config sends it: write the address out in full")


def test_a_default_remote_dvc_fills_in_is_refused(tmp_path: Path) -> None:
    """The same in `core.remote`: dvc pushes to `open`. Mutation: look for `%(` in the urls only -> red."""
    local = "[core]\n    remote = %(machine)s\n    machine = open\n"
    root = _project(tmp_path, "labonly", {"storage": "s3://b/lab/demo", "open": "s3://b/pub/demo"}, local=local)
    assert _dvc_uploads_to(root) == "pub"
    assert "the %(...)s part of %(machine)s, so mintd can't tell where core.remote sends it" in str(_refused(root))


@pytest.mark.parametrize("local, remote, named", [
    (_remote("storage", "s3://b/pub/demo"), None, "remote storage in .dvc/config.local"),
    ("[core]\n    remote = open\n", None, "remote open in .dvc/config"),
    ("", "Open", "remote open in .dvc/config"),
    ("['remote \"open\"']\n    profile = mine\n", "open", "remote open in .dvc/config"),
])
def test_the_folder_judged_is_the_one_dvc_uploads_to(
    tmp_path: Path, local: str, remote: str | None, named: str,
) -> None:
    """`.dvc/config`'s own default is fine; config.local's url, config.local's default and `--remote` each win over it.
    A config.local that sets only `profile` leaves the url as it was. Mutations: read `.dvc/config` alone -> the first
    case red; read a missing url as an empty one -> the last red."""
    root = _project(tmp_path, "labonly", {"storage": "s3://b/lab/demo", "open": "s3://b/pub/demo"}, local=local)
    assert f"can't go to pub/, where {named} sends it (s3://b/pub/demo)" in str(_refused(root, remote))


def test_a_remote_s_name_in_capitals_is_the_same_remote(tmp_path: Path) -> None:
    """As dvc compares them. Mutation: look the name up as given -> red."""
    root = _project(tmp_path, "labonly", {"storage": "s3://b/lab/demo", "open": "s3://b/pub/demo"})
    assert "s3://b/pub/demo" in upload_url(root, "OPEN")


def _dvc_level(level: str, text: str) -> str:
    """dvc's own `global` or `system` config file, holding `text`; the folder it is in."""
    folder = Path(os.environ[f"DVC_{level}_CONFIG_DIR"])
    folder.mkdir(parents=True)
    (folder / "config").write_text(text, encoding="utf-8")
    return str(folder)


def test_the_project_s_own_address_comes_before_the_user_s(tmp_path: Path) -> None:
    """A remote of the same name in dvc's global config. Mutation: read the global file last -> red."""
    _dvc_level("GLOBAL", _remote("storage", "s3://b/pub/demo"))
    _pushes(_project(tmp_path, "labonly", "s3://b/lab/demo"))


def test_a_remote_kept_in_the_user_s_own_dvc_config_is_judged(tmp_path: Path) -> None:
    """`dvc remote add --global`: dvc reads the url from there, before its system file's. Mutations: read the project's
    two files only -> red; read the global file before the system one -> red."""
    mine = _dvc_level("GLOBAL", _remote("open", "s3://b/pub/demo"))
    _dvc_level("SYSTEM", _remote("open", "s3://b/lab/demo"))
    exc = _refused(_project(tmp_path, "labonly", "s3://b/lab/demo"), "open")
    assert f"can't go to pub/, where remote open in {mine}/config sends it (s3://b/pub/demo)" in str(exc)


@pytest.mark.parametrize("own, goes, refused", [
    ("pub/demo/", ["pub", "lab"], []),
    ("lab/demo/", ["lab", "vendor_a"], ["pub"]),
    ("vendor_a/demo/", ["vendor_a"], ["pub", "lab", "vendor_b"]),
    ("", ["lab"], ["pub"]),
], ids=["public", "lab-only", "licensed", "no-folder"])
def test_private_is_read_as_the_tier_of_the_folder_metadata_json_names(
    tmp_path: Path, own: str, goes: list[str], refused: list[str],
) -> None:
    """`mintd init` wrote `private` for every tier up to v0.18.0, beside the chosen tier's folder. Mutations: read it as
    lab-only -> the public case red; as no tier -> the public and the licensed case red."""
    for top in (*goes, *refused):
        root = tmp_path / top
        root.mkdir()
        _project(root, "private", f"s3://b/{top}/demo", prefix=own)
        if top in goes:
            _pushes(root)
        else:
            assert f"can't go to {top}/, where remote storage in .dvc/config sends it" in str(_refused(root))


@pytest.mark.parametrize("tier", ["public", "labonly"])
def test_a_tier_counts_without_a_storage_block(tmp_path: Path, tier: str) -> None:
    """Mutation: give no tier when metadata.json has no `storage` -> the public case red."""
    root = _project(tmp_path, tier, "s3://b/pub/demo")
    (root / "metadata.json").write_text(json.dumps({"governance": {"classification": tier}}), encoding="utf-8")
    if tier == "public":
        _pushes(root)
    else:
        assert "labonly data (metadata.json: no folder) can't go to pub/" in str(_refused(root))


@pytest.mark.parametrize("body", [
    b'{"governance": {"contract_info": ""}}', b'{"governance": "public"}', b"[1]", b"<<<<<<< HEAD\n{", b"\xe9",
    b"[" * 5000,
])
def test_a_metadata_json_that_gives_no_tier_isn_t_public(tmp_path: Path, body: bytes) -> None:
    """No tier, a governance that isn't an object, a file that isn't one, isn't JSON (a merge left open), isn't UTF-8 or
    is nested too deep to read.
    The public folder can't be taken back, so none of them reaches it."""
    root = _project(tmp_path, "public", "s3://b/pub/demo")
    (root / "metadata.json").write_bytes(body)
    assert "untiered data (metadata.json: no folder) can't go to pub/" in str(_refused(root))


@pytest.mark.parametrize("tier", ["labonly", "licensed"])
def test_both_files_naming_a_wider_folder_is_refused_too(tmp_path: Path, tier: str) -> None:
    """metadata.json's own prefix doesn't make a folder right. Mutation: compare the two folders only -> red."""
    assert f"{tier} data (metadata.json: pub/demo/) can't go to pub/" in str(
        _refused(_project(tmp_path, tier, "s3://b/pub/demo", prefix="pub/demo/")))


@pytest.mark.parametrize("folder, prefix", [
    ("pub", None), ("lab", None), ("share", None), ("vendor_b", None), ("", None), ("lab", "lab/demo/"),
    ("vendor_a", ""), ("", ""),
])
def test_a_licensed_product_goes_only_to_its_own_licensor_s_folder(
    tmp_path: Path, folder: str, prefix: str | None,
) -> None:
    """Its licensor is the first folder of its own prefix, so with no prefix recorded no folder is known to be its own.
    Mutations: judge a licensed product as any other -> every case but pub/ red; drop RESERVED_SLUGS -> the case where
    both files say lab/ red; read no prefix as an empty one -> the last red, at the top of the bucket."""
    root = _project(tmp_path, "licensed", f"s3://b/{folder}", prefix=prefix)
    where = f"{folder}/" if folder else "the top of the bucket"
    assert f"can't go to {where}, where remote storage in .dvc/config sends it" in str(_refused(root))


@pytest.mark.parametrize("bucket, url", [("b", "s3://b"), ("b", "s3://b/"), ("b/team", "s3://b/team"),
                                         ("b/team/", "s3://b/team/")])
@pytest.mark.parametrize("tier", ["labonly", None, "public"])
def test_only_a_public_product_goes_to_the_top_of_the_bucket(
    tmp_path: Path, tier: str | None, bucket: str, url: str,
) -> None:
    """There each file lands in the first folder of its own path, so a tracked `pub/a.csv` would be public. Mutations:
    let the top of the bucket pass -> every case that isn't public red; look for the bucket's own prefix with its slash
    only -> `team` red."""
    root = _project(tmp_path, tier, url, bucket=bucket)
    if tier == "public":
        _pushes(root)
    else:
        assert "can't go to the top of the bucket, where remote storage in .dvc/config sends it" in str(_refused(root))


@pytest.mark.parametrize("remotes", ["s3://[b/lab/demo", {"storage": "remote://base/demo", "base": "s3://[b/lab"}])
def test_an_address_that_cant_be_read_is_one_error(tmp_path: Path, remotes: str | dict[str, str]) -> None:
    """A bracket left from a template. Mutation: let Python's own ValueError through -> red."""
    assert str(_refused(_project(tmp_path, "labonly", remotes))) == (
        "nothing was uploaded: the url of remote storage in .dvc/config isn't a valid address: s3://[b/lab/demo")


@pytest.mark.parametrize("tier, top", [("Licensed", "vendor_b"), ("Licensed", "lab"), ("LabOnly", "pub")])
def test_a_tier_written_with_a_capital_is_the_same_tier(tmp_path: Path, tier: str, top: str) -> None:
    """Mutation: compare the tier as written -> both Licensed cases red."""
    assert f"{tier.lower()} data (metadata.json: vendor_a/demo/) can't go to {top}/" in str(
        _refused(_project(tmp_path, tier, f"s3://b/{top}/demo", prefix="vendor_a/demo/")))


def test_public_written_with_a_capital_still_goes_to_the_public_folder(tmp_path: Path) -> None:
    _pushes(_project(tmp_path, "Public", "s3://b/pub/demo", prefix="pub/demo/"))


@pytest.mark.parametrize("tier, url", [
    ("labonly", "s3://b/lab/demo"), ("labonly", "s3://b/lab/demo_2/"), ("labonly", "s3://b/lab/pub/demo"),
    ("labonly", "s3://b/vendor_a/demo"), ("labonly", "s3://another-bucket/lab/demo"), ("labonly", "s3://b/public/demo"),
    ("labonly", "s3://b/team/lab/demo"), ("licensed", "s3://b/team//vendor_a/demo"),
    ("public", "s3://b/pub/demo"), ("public", "s3://b/lab/demo"), ("public", "s3://b/vendor_a/demo"),
    ("licensed", "s3://b/vendor_a/demo"), ("licensed", "s3://b/vendor_a/demo_2"),
    ("licensed", "s3://b/team/vendor_a/demo"), ("private", "s3://b/lab/demo"), (None, "s3://b/lab/demo"),
    ("licensed", "/mnt/disk/demo"), ("labonly", "/pub/demo"), ("labonly", "s3://b/lab/50%"),
])
def test_the_same_tier_or_a_narrower_folder_is_pushed_as_before(tmp_path: Path, tier: str | None, url: str) -> None:
    """A rename inside the tier, another bucket, a narrower folder and a remote that isn't S3 included: `check` reports
    a url that differs from metadata.json's, and push leaves it alone."""
    _pushes(_project(tmp_path, tier, url, bucket="b/team" if "/team/" in url else "b"))


def test_a_prefix_that_starts_with_a_slash_names_the_same_folder(tmp_path: Path) -> None:
    """Mutation: compare metadata.json's prefix as written -> red."""
    _pushes(_project(tmp_path, "licensed", "s3://b/vendor_a/demo", prefix="/vendor_a/demo/"))


def test_metadata_json_is_read_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The tier and the folder come from one reading. Mutation: read each on its own -> red."""
    root, read, seen = _project(tmp_path, "labonly", "s3://b/lab/demo"), Path.read_text, []
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: seen.append(self.name) or read(self, *a, **k))
    refuse_a_wider_tier(root, *upload_url(root, "storage"))
    assert seen.count("metadata.json") == 1


def test_a_project_with_no_metadata_json_is_pushed_as_before(tmp_path: Path) -> None:
    root = _project(tmp_path, "labonly", "s3://b/pub/demo")
    (root / "metadata.json").unlink()
    _pushes(root)


def test_only_the_remote_pushed_to_counts(tmp_path: Path) -> None:
    """A second remote nobody pushes to, at pub/ or one dvc fills in, and a wide `.dvc/config` that config.local sends
    home, stop nothing."""
    _pushes(_project(tmp_path, "labonly", {
        "storage": "s3://b/lab/demo", "open": "s3://b/pub/demo", "other": "s3://b/%(region)s"}))
    (tmp_path / ".dvc" / "config").write_text(_config({"storage": "s3://b/pub/demo"}), encoding="utf-8")
    (tmp_path / ".dvc" / "config.local").write_text(_remote("storage", "s3://b/lab/demo"), encoding="utf-8")
    _pushes(tmp_path)


@pytest.mark.parametrize("remotes", [
    {"storage": "remote://storage/pub"}, {"storage": "remote://nowhere/pub"},
    {"storage": "remote://one/pub", "one": "remote://two", "two": "remote://one"},
])
def test_remotes_that_lead_nowhere_are_left_to_dvc(tmp_path: Path, remotes: dict[str, str]) -> None:
    """dvc stops on a circle of remotes, or on one that isn't there, with its own error. Mutation: look a remote up
    without taking it out -> the last case never ends."""
    _pushes(_project(tmp_path, "labonly", remotes))


def _cache_push(root: Path, s3, remote: str | None = None) -> None:
    (root / "notes.txt").write_text("n\n", encoding="utf-8")
    cache_push(project_path=root, paths=["notes.txt"], config=Config(), reporter=Reporter(json_mode=True),
               remote=remote, s3_client_factory=lambda _cfg, _profile, **_: s3)


PUB, LAB = "s3://test-bucket/pub/demo", "s3://test-bucket/lab/demo"


@pytest.mark.parametrize("config, local, remote, named", [
    (PUB, "", None, "remote storage in .dvc/config"),
    (PUB, _remote("storage", LAB), None, "remote storage in .dvc/config"),
    (LAB, _remote("mine", PUB), "mine", "remote mine in .dvc/config.local"),
])
def test_cache_push_is_refused_too(
    s3_versioned, tmp_path: Path, config: str, local: str, remote: str | None, named: str,
) -> None:
    """The cache lane uploads to the committed url, whatever config.local says, and to config.local's only for a remote
    kept there. Mutation: judge the url dvc would use -> the second case red."""
    s3, bucket = s3_versioned
    root = _project(tmp_path, "labonly", config, bucket=bucket, local=local)
    with pytest.raises(MintdError) as raised:
        _cache_push(root, s3, remote)
    assert str(raised.value) == (
        "nothing was uploaded: labonly data (metadata.json: lab/demo/) can't go to pub/, "
        f"where {named} sends it ({PUB})")
    assert "Contents" not in s3.list_objects_v2(Bucket=bucket)


@pytest.mark.parametrize("tier, folder, says", [
    ("licensed", "vendor_a?x", "can't go to vendor_a?x/, where remote storage in .dvc/config sends it"),
    ("labonly", "%(region)s", "dvc fills in the %(...)s part of s3://test-bucket/%(region)s/demo, so mintd can't tell"),
])
def test_cache_push_is_judged_by_the_folder_it_uploads_to(
    s3_versioned, tmp_path: Path, tier: str, folder: str, says: str,
) -> None:
    """The cache lane reads the url itself and keeps a `?` and what follows, which dvc drops. Mutation: judge the folder
    dvc would use -> the first case red."""
    s3, bucket = s3_versioned
    root = _project(tmp_path, tier, f"s3://{bucket}/{folder}/demo", bucket=bucket)
    with pytest.raises(MintdError) as raised:
        _cache_push(root, s3)
    assert says in str(raised.value)
    assert "Contents" not in s3.list_objects_v2(Bucket=bucket)


def test_cache_push_in_its_own_tier_uploads_as_before(s3_versioned, tmp_path: Path) -> None:
    """The cache lane never uploads to config.local's url and never reads dvc's global file, so a wide url in the one
    and a broken other don't stop it. Mutation: judge the url dvc would use -> red."""
    s3, bucket = s3_versioned
    _dvc_level("GLOBAL", "[core\n")
    root = _project(tmp_path, "labonly", LAB, bucket=bucket, local=_remote("storage", PUB))
    _cache_push(root, s3)
    assert [o["Key"] for o in s3.list_objects_v2(Bucket=bucket)["Contents"]] == ["lab/demo/cache/notes.txt"]


def test_cache_push_at_the_top_of_the_bucket_uploads_as_before(s3_versioned, tmp_path: Path) -> None:
    """The cache lane puts every file under `cache/`, so none can land in `pub/`. Mutation: judge the url's own folder
    -> red."""
    s3, bucket = s3_versioned
    _cache_push(_project(tmp_path, "labonly", f"s3://{bucket}", bucket=bucket), s3)
    assert [o["Key"] for o in s3.list_objects_v2(Bucket=bucket)["Contents"]] == ["cache/notes.txt"]
