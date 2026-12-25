"""Tests for `clone_and_pull_product` (slice 24 — `mintd data clone`)."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable

import pytest

from mintd._dvc_ops import DvcOpError, DvcPullError
from mintd._registry_git_ops import GitOpError
from mintd.catalog import InMemoryCatalogClient
from mintd.data import (
    ImportDestinationExists,
    MissingPrimaryDataProduct,
    UnknownProductPath,
    _resolve_paths,
    clone_and_pull_product,
)
from mintd.errors import MintdError
from mintd.model import Metadata
from mintd.producer import ProducerError

from tests._fakes.dvc_ops import _FakeDvcOps
from tests._harness.failed_here import GIT_DISK_FULL, GIT_REMOTE_DISK_FULL, producer_holding
from tests._fakes.fast_sync_ops import _FakeFastSyncOps
from tests._fakes.registry_git_ops import CloneCall, _FakeRegistryGitOps

FIXTURES = Path(__file__).parent / "fixtures"
MINIMAL = FIXTURES / "metadata_v2_minimal.json"


# ---------- helpers ------------------------------------------------------


def _register(
    client: InMemoryCatalogClient,
    name: str = "demo-map",
    mutate: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    data = json.loads(MINIMAL.read_text(encoding="utf-8"))
    data["project"]["name"] = name
    data["project"]["full_name"] = f"data_{name}"
    data["repository"]["github_url"] = f"https://github.com/example-org/{name}"
    data["data_products"]["primary"] = "outputs/main.parquet"
    if mutate is not None:
        mutate(data)
    client.register(Metadata.model_validate(data))


class _NoopCloneGitOps(_FakeRegistryGitOps):
    """Records clone calls and `mkdir`s the dest; does NOT shell out to git."""

    def checkout_rev(self, repo_dir: Path, rev: str) -> None:
        self.checkout_rev_calls.append((Path(repo_dir), rev))

    #: Tracked outputs the cloned repo carries, as `<path>.dvc` pointers.
    tracks: tuple[str, ...] = ()

    def clone(
        self,
        url: str,
        dest: Path,
        *,
        shallow: bool = True,
        checkout: bool = True,
        branch: str | None = None,
    ) -> None:
        self.clone_calls.append(CloneCall(url, Path(dest), shallow, branch))
        Path(dest).mkdir(parents=True, exist_ok=True)
        (Path(dest) / ".dvc").mkdir()
        # A product's committed config names its default remote (every catalog repo does), which dvc pulls from.
        (Path(dest) / ".dvc" / "config").write_text('[core]\n    remote = origin\n[remote "origin"]\n    url = s3://b/p\n')
        for target in self.tracks:
            f = Path(dest) / f"{target}.dvc"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(
                f"outs:\n  - md5: {'b' * 32}\n    size: 0\n"
                f"    path: {Path(target).name}\n"
            )


def test_clone_stops_on_a_cut_pointer_without_pulling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The cloned repo's pointer is cut right after `files:`. The pull inside
    the clone stops on it, naming the file, and hands nothing to `dvc pull`.

    Mutation: let `outs_for_target` swallow `PointerCutShort` -> the fallback
    `dvc pull` runs, red.
    """
    from mintd._dvc_state import PointerCutShort

    class _CutCloneGitOps(_NoopCloneGitOps):
        def clone(self, url: str, dest: Path, **kw: Any) -> None:
            super().clone(url, dest, **kw)
            (Path(dest) / "outputs").mkdir()
            (Path(dest) / "outputs" / "main.parquet.dvc").write_text(
                "outs:\n- path: main.parquet\n  hash: md5\n  files:\n"
            )

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    with pytest.raises(PointerCutShort, match="main.parquet.dvc is cut short"):
        clone_and_pull_product(client, dvc, _CutCloneGitOps(), _fast(), name="demo-map")
    assert dvc.pull_calls == []


def _fast() -> _FakeFastSyncOps:
    """A FastSyncOps double that serves nothing and hands every target to the
    fallback ``dvc pull`` — which is the seam these tests observe. Before
    issue18 they passed ``None`` here and got that same ``dvc pull`` from
    ``data_pull``'s degraded branch."""
    fake = _FakeFastSyncOps()
    fake.fallback_all = True
    return fake


# ---------- tests --------------------------------------------------------


def test_clone_and_pull_product_happy_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/final", "data/raw", "outputs/main.parquet")

    dest = clone_and_pull_product(
        client, dvc, git, _fast(),
        name="demo-map",
    )

    assert dest.dest == (tmp_path / "data_demo-map").resolve()
    assert len(git.clone_calls) == 1
    assert git.clone_calls[0].shallow is False
    assert git.clone_calls[0].branch is None
    assert git.clone_calls[0].url == "https://github.com/example-org/demo-map"
    assert len(dvc.pull_calls) == 1
    # The default pulls the primary only, not the declared data/final or the
    # raw folder the product also tracks. Mutations: targets=None, or the
    # declared outputs, by default -> red.
    assert dvc.pull_calls[0].targets == ["outputs/main.parquet"]


def test_clone_and_pull_product_with_explicit_dest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()

    dest_arg = tmp_path / "x"
    dest = clone_and_pull_product(
        client, dvc, git, _fast(), all_outputs=True, name="demo-map", dest=dest_arg,
    )

    assert dest.dest == dest_arg.resolve()
    assert git.clone_calls[0].dest == dest_arg.resolve()


def test_clone_and_pull_product_with_rev(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()

    clone_and_pull_product(
        client, dvc, git, _fast(), all_outputs=True, name="demo-map", rev="v1.2",
    )

    assert git.clone_calls[0].branch is None
    assert git.checkout_rev_calls == [((tmp_path / "data_demo-map").resolve(), "v1.2")]


def test_clone_and_pull_product_all_pulls_everything_dvc_tracks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--all` pulls every out DVC tracks, raw data included, which the default
    leaves out. Mutation: `--all` resolved like the default -> red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/final", "data/raw")

    clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map", all_outputs=True,
    )

    assert dvc.pull_calls[0].targets == ["data/final.dvc", "data/raw.dvc"]


def test_clone_and_pull_product_normalizes_windows_primary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default: a primary stored with backslashes, a leading './', or a
    trailing '/' still resolves to the posix .dvc target."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()

    def _denormalize(d: dict[str, Any]) -> None:
        d["data_products"]["primary"] = ".\\outputs\\main.parquet\\"

    _register(client, mutate=_denormalize)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("outputs/main.parquet",)

    clone_and_pull_product(client, dvc, git, _fast(), name="demo-map")

    assert dvc.pull_calls[0].targets == ["outputs/main.parquet"]


def test_clone_and_pull_product_refuses_existing_nonempty_dest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    pre_existing = tmp_path / "data_demo-map"
    pre_existing.mkdir()
    (pre_existing / "foo.txt").write_text("stale", encoding="utf-8")

    client = InMemoryCatalogClient()
    _register(client)

    with pytest.raises(ImportDestinationExists) as exc:
        clone_and_pull_product(
            client, _FakeDvcOps(), _NoopCloneGitOps(), _fast(),
            name="demo-map",
        )
    assert "non-empty" in str(exc.value)
    assert str(pre_existing.resolve()) in str(exc.value)


class _AssertNotFetchedClient:
    """CatalogClient stub that raises if `fetch` is called — proves name
    validation happens BEFORE the registry round-trip."""

    def fetch(self, name: str) -> Any:
        raise AssertionError(f"fetch should not be called; got {name!r}")

    def list(self, filter: Any = None) -> list[Any]:
        return []

    def register(self, m: Any) -> None:
        raise AssertionError("register should not be called")

    def update(self, m: Any) -> None:
        raise AssertionError("update should not be called")


@pytest.mark.parametrize("bad_name", ["../escape", "foo/bar", "..", ".", ""])
def test_clone_and_pull_product_rejects_bad_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_name: str
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError):
        clone_and_pull_product(
            _AssertNotFetchedClient(),  # type: ignore[arg-type]
            _FakeDvcOps(),
            _NoopCloneGitOps(),
            _fast(),
            name=bad_name,
        )


def test_clone_and_pull_product_strips_legacy_prefix_in_dest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, name="data_demo-survey")
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()

    dest = clone_and_pull_product(client, dvc, git, _fast(), all_outputs=True, name="data_demo-survey")

    assert dest.dest == (tmp_path / "data_demo-survey").resolve()


def test_clone_and_pull_product_code_type_uses_bare_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slice 39: cloning a code-type entry lands in `foo/` (bare), matching
    `mintd init code foo` — not `code_foo/`. The clone-dest is the sixth
    prefix site, routed through `project_full_name`."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(
        client, name="foo", mutate=lambda d: d["project"].update({"type": "code"})
    )
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()

    dest = clone_and_pull_product(client, dvc, git, _fast(), all_outputs=True, name="foo")

    assert dest.dest == (tmp_path / "foo").resolve()


class _RaisingCloneGitOps(_NoopCloneGitOps):
    def clone(self, url: str, dest: Path, **kw: Any) -> None:
        raise GitOpError(["git", "clone"], "fatal: repository not found")


def test_clone_and_pull_product_translates_git_failure_to_producer_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)

    with pytest.raises(ProducerError) as exc:
        clone_and_pull_product(
            client, _FakeDvcOps(), _RaisingCloneGitOps(), _fast(),
            name="demo-map",
        )
    msg = str(exc.value)
    assert "demo-map" in msg or "https://github.com/example-org/demo-map" in msg
    assert str((tmp_path / "data_demo-map").resolve()) in msg
    assert "partial clone left in place" in msg


def test_clone_and_pull_product_passes_the_clone_dest_as_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clone lane names the repo it pulls, instead of standing in it.

    This test used to be `..._runs_dvc_inside_clone_dest` and sampled
    `Path.cwd()` from inside a `_CwdRecordingDvcOps` subclass, because that
    was the only way to observe which repo `data_pull` would act on: the
    answer lived in process state, put there by a `os.chdir` in `data.py`
    that existed solely because `DvcOps` had no `cwd`. Unit A gave the
    protocol a `cwd`, so the answer is now an argument and the fake records
    it — the subclass is gone with the chdir it was watching.
    """
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("outputs/main.parquet",)

    clone_and_pull_product(
        client, dvc, git, _fast(), all_outputs=True, name="demo-map",
    )

    assert [c.cwd for c in dvc.pull_calls] == [tmp_path / "data_demo-map"]
    assert Path.cwd() == tmp_path  # never chdir'd in the first place


class _DvcPullErrorOps(_FakeDvcOps):
    def pull(
        self,
        *,
        cwd: Path,
        targets: list[str] | None = None,
        remote: str | None = None,
        jobs: int | None = None,
        extra_args: list[str] | None = None,
    ) -> None:
        raise DvcOpError("boom")


def test_clone_and_pull_product_never_changes_the_process_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)

    git = _NoopCloneGitOps()
    git.tracks = ("outputs/main.parquet",)

    with pytest.raises(DvcOpError):
        clone_and_pull_product(
            client, _DvcPullErrorOps(), git, _fast(),
            all_outputs=True, name="demo-map",
        )

    assert Path.cwd() == tmp_path  # restored even on failure


# ---------- `--path` selector (issue: data-clone-path-selector) ---------


def _add_file_output(d: dict[str, Any]) -> None:
    """Track a non-primary single-file output alongside the `data/final/`
    directory output the fixture already declares."""
    d["data_products"]["outputs"].append(
        {
            "path": "data/intermediate/markets/defs_30min.parquet",
            "description": "drive-time market definitions",
            "primary": False,
            "last_published": "",
        }
    )


def test_clone_and_pull_product_with_path_pulls_only_that_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``paths=[<file>]`` narrows the dvc pull to that single tracked file."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, mutate=_add_file_output)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/final/a.csv", "data/intermediate/markets/defs_30min.parquet")

    clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map",
        paths=["data/intermediate/markets/defs_30min.parquet"],
    )

    assert dvc.pull_calls[0].targets == [
        "data/intermediate/markets/defs_30min.parquet"
    ]


def test_clone_and_pull_product_with_path_directory_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``paths`` works for a directory output too (fixture declares
    `data/final/`); the trailing slash is normalized away, and a declared
    directory tracked as per-file outs beneath it expands to those files —
    dvc rejects the bare directory."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/final/a.csv", "data/final/b.csv")

    clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map", paths=["data/final/"],
    )

    assert dvc.pull_calls[0].targets == ["data/final/a.csv", "data/final/b.csv"]


def test_clone_and_pull_product_with_repeated_paths_pulls_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, mutate=_add_file_output)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = (
        "data/final/a.csv", "data/final/b.csv",
        "data/intermediate/markets/defs_30min.parquet",
    )

    clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map",
        paths=["data/final/", "data/intermediate/markets/defs_30min.parquet"],
    )

    assert dvc.pull_calls[0].targets == [
        "data/final/a.csv",
        "data/final/b.csv",
        "data/intermediate/markets/defs_30min.parquet",
    ]


def test_clone_and_pull_product_path_accepts_primary_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The primary counts as a tracked output even when it isn't repeated
    in `data_products.outputs` (the fixture's primary is mutated to
    `outputs/main.parquet` while outputs only lists `data/final/`)."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("outputs/main.parquet",)

    clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map",
        paths=["outputs/main.parquet"],
    )

    assert dvc.pull_calls[0].targets == ["outputs/main.parquet"]


def test_clone_and_pull_product_normalizes_path_spellings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """'./x', 'x/', and backslash spellings of a tracked output all match —
    validation and the pull target go through normalize_target."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/final/a.csv", "data/final/b.csv")

    clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map",
        paths=[".\\data\\final\\"],
    )

    assert dvc.pull_calls[0].targets == ["data/final/a.csv", "data/final/b.csv"]


def test_clone_and_pull_product_unknown_path_lists_tracked_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unknown --path fails with the product's tracked outputs (and
    primary) in the message — not a raw DVC 'no such target' stderr —
    BEFORE the clone touches disk: no git clone, no dest dir, no dvc pull.
    The corrected retry must not hit ImportDestinationExists.

    This is the cheap catalog pre-filter the post-clone resolver sits
    behind (S5's `test_clone_path_typo_still_fails_before_the_clone`
    criterion): a typo must never cost a multi-GB clone."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, mutate=_add_file_output)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/final/a.csv", "data/final/b.csv")

    with pytest.raises(UnknownProductPath) as exc:
        clone_and_pull_product(
            client, dvc, git, _fast(), name="demo-map",
            paths=["data/nope.csv"],
        )

    msg = str(exc.value)
    assert "data/nope.csv" in msg
    assert "data/final" in msg
    assert "data/intermediate/markets/defs_30min.parquet" in msg
    assert "outputs/main.parquet (primary)" in msg
    assert git.clone_calls == []
    assert not (tmp_path / "data_demo-map").exists()
    assert dvc.pull_calls == []

    # The corrected retry just works — no leftover clone in the way.
    clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map", paths=["data/final/"],
    )
    assert len(git.clone_calls) == 1
    assert dvc.pull_calls[0].targets == ["data/final/a.csv", "data/final/b.csv"]


# ---------- --rev pinned: validate against the cloned metadata.json ------


class _MetadataWritingGitOps(_NoopCloneGitOps):
    """Fake clone that also drops a metadata.json into the dest, standing in
    for the producer repo's metadata at the cloned rev."""

    def __init__(self, data_products: dict[str, Any] | None) -> None:
        super().__init__()
        self._data_products = data_products

    def clone(self, url: str, dest: Path, **kw: Any) -> None:
        super().clone(url, dest, **kw)
        if self._data_products is not None:
            (Path(dest) / "metadata.json").write_text(
                json.dumps({"data_products": self._data_products}),
                encoding="utf-8",
            )


def test_clone_and_pull_product_rev_validates_against_cloned_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With --rev pinned, a --path that exists at the cloned rev is accepted
    even when the registry's (HEAD) catalog entry no longer lists it."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)  # catalog outputs: data/final/ (+ primary)
    dvc = _FakeDvcOps()
    git = _MetadataWritingGitOps(
        {
            "primary": "outputs/main.parquet",
            "outputs": [
                {"path": "data/final/"},
                {"path": "data/intermediate/old_defs.parquet"},
            ],
        }
    )
    git.tracks = ("data/intermediate/old_defs.parquet",)

    clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map", rev="v1.0",
        paths=["data/intermediate/old_defs.parquet"],
    )

    assert dvc.pull_calls[0].targets == ["data/intermediate/old_defs.parquet"]


def test_clone_and_pull_product_rev_unknown_path_removes_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With --rev pinned the --path check runs post-clone against the cloned
    metadata.json; on failure the fresh clone is removed so the corrected
    retry doesn't hit ImportDestinationExists."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _MetadataWritingGitOps(
        {"primary": None, "outputs": [{"path": "data/rev-only.parquet"}]}
    )
    git.tracks = ("data/rev-only.parquet",)

    with pytest.raises(UnknownProductPath) as exc:
        clone_and_pull_product(
            client, dvc, git, _fast(), name="demo-map", rev="v1.0",
            paths=["data/typo.parquet"],
        )

    # Message lists the rev's outputs (from the clone), not HEAD's catalog.
    assert "data/rev-only.parquet" in str(exc.value)
    assert dvc.pull_calls == []
    assert not (tmp_path / "data_demo-map").exists()

    # Corrected retry works against the same (now absent) dest.
    clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map", rev="v1.0",
        paths=["data/rev-only.parquet"],
    )
    assert dvc.pull_calls[0].targets == ["data/rev-only.parquet"]


def test_clone_and_pull_product_rev_falls_back_to_catalog_without_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With --rev pinned but no readable metadata.json in the clone, the
    --path check falls back to the catalog entry."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)  # catalog outputs: data/final/ (+ primary)
    dvc = _FakeDvcOps()
    git = _MetadataWritingGitOps(None)  # clone writes no metadata.json
    git.tracks = ("data/final/a.csv", "data/final/b.csv")

    clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map", rev="v1.0",
        paths=["data/final/"],
    )
    assert dvc.pull_calls[0].targets == ["data/final/a.csv", "data/final/b.csv"]

    with pytest.raises(UnknownProductPath):
        clone_and_pull_product(
            client, dvc, git, _fast(), name="demo-map", rev="v1.0",
            paths=["data/nope.csv"], dest=tmp_path / "other-dest",
        )
    assert not (tmp_path / "other-dest").exists()


# ---------- S5: selectors resolve against the cloned repo ----------


def _primary_is_final(d: dict[str, Any]) -> None:
    d["data_products"]["primary"] = "data/final/"  # the fixture's directory output


def test_clone_primary_directory_prefix_expands_to_the_tracked_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default, on a directory primary tracked as per-file outs: dvc receives
    the outs, not the directory. `strict_targets` reproduces dvc's rejection
    of 'data/final' over per-file pointers, so an unexpanded selector raises
    DvcPullError here. Mutation: delete the expansion -> red. Real-dvc twin:
    test_pre_units_journey.py::test_cli_data_clone_directory_primary_exits_zero_with_bytes_on_disk.
    """
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, mutate=_primary_is_final)
    dvc = _FakeDvcOps()
    dvc.strict_targets = True
    git = _NoopCloneGitOps()
    git.tracks = ("data/final/a.csv", "data/final/b.csv")

    clone_and_pull_product(client, dvc, git, _fast(), name="demo-map")

    assert dvc.pull_calls[0].targets == ["data/final/a.csv", "data/final/b.csv"]


@pytest.mark.parametrize(
    "select",
    [{}, {"paths": ["data/final/"]}],
    ids=["default-primary", "path-default-rev"],
)
def test_clone_unresolvable_selector_raises_and_removes_the_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, select: dict[str, Any]
) -> None:
    """The repo tracks nothing at, above or beneath the selected path: raise
    UnknownProductPath naming the repo's real outs and remove the clone so the
    corrected retry is not blocked -- for the default's primary and default-rev --path,
    not just --rev --path. Mutations: drop the rmtree -> dest-absent assert
    and the retry (ImportDestinationExists) red; drop the raise -> red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, mutate=_primary_is_final)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/other.csv",)

    with pytest.raises(UnknownProductPath) as exc:
        clone_and_pull_product(client, dvc, git, _fast(), name="demo-map", **select)

    assert "data/final" in str(exc.value)
    assert "data/other.csv" in str(exc.value)
    assert "stale" in str(exc.value)
    assert "catalog entry" not in str(exc.value), "the default's primary comes from the clone, not the catalog"
    # The listed outs are DVC's, not the catalog's, so `--path` would refuse
    # them pre-clone: the hint must not send the user there.
    assert exc.value.hint is not None
    assert "pass --all" in exc.value.hint
    assert "pass --path" not in exc.value.hint
    assert len(git.clone_calls) == 1  # past the catalog pre-filter: the clone happened
    assert dvc.pull_calls == []
    assert not (tmp_path / "data_demo-map").exists()

    git.tracks = ("data/final/a.csv",)  # producer fixed: the retry is not blocked
    clone_and_pull_product(client, dvc, git, _fast(), name="demo-map", **select)
    assert dvc.pull_calls[0].targets == ["data/final/a.csv"]


def test_clone_path_accepted_by_the_catalog_but_absent_in_the_repo_fails_after_the_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catalog declares data/final/hospital-all-owners/, repo tracks only
    data/final/a.csv (nothing at/above/beneath the declared path): passes the
    cheap pre-filter, rejected post-clone with a stale-catalog hint, clone
    removed. NOT the live shape where data/final/ is one directory out and
    the stale subdirectory sits under it: that resolves through direction 2
    and is caught AFTER the pull instead — see
    test_clone_subpath_of_a_directory_out_that_never_lands_is_a_failed_target.
    Mutation: drop the post-clone check -> the non-strict fake accepts, red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()

    def _stale_subdir(d: dict[str, Any]) -> None:
        d["data_products"]["outputs"].append(
            {"path": "data/final/hospital-all-owners/", "description": "",
             "primary": False, "last_published": ""}
        )

    _register(client, mutate=_stale_subdir)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/final/a.csv",)

    with pytest.raises(UnknownProductPath, match="stale") as exc:
        clone_and_pull_product(
            client, dvc, git, _fast(), name="demo-map",
            paths=["data/final/hospital-all-owners/"],
        )

    assert "data/final/a.csv" in str(exc.value)
    assert len(git.clone_calls) == 1
    assert dvc.pull_calls == []
    assert not (tmp_path / "data_demo-map").exists()


def test_clone_path_under_a_directory_out_keeps_its_own_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direction 2: a declared FILE under one tracked directory out. dvc pulls
    a sub-path of a directory out granularly, and that is what the selector
    got before the resolver existed — substituting the enclosing out would
    turn a one-file `--path` into the whole directory. Mutation: always use
    `out.target` -> `["data/final"]`, red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()

    def _file_under_dir(d: dict[str, Any]) -> None:
        d["data_products"]["outputs"].append(
            {"path": "data/final/big.parquet", "description": "",
             "primary": False, "last_published": ""}
        )

    _register(client, mutate=_file_under_dir)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/final",)  # ONE directory out

    clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map", paths=["data/final/big.parquet"],
    )

    assert dvc.pull_calls[0].targets == ["data/final/big.parquet"]


def test_clone_subpath_of_a_directory_out_that_never_lands_is_a_failed_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clone-resolver plan's U1, decided: a declared sub-path under ONE
    directory out is forwarded on the catalog's word, dvc fetches only the
    `.dir` manifest for a sub-path it lacks and exits 0 with nothing on
    disk. That must not be a ✓ line: it counts as a failed target with its
    own error, and the clone stays (a pull outcome, not a rejection). The
    fake's `pull` never writes the workspace, which IS this outcome.
    Mutation: drop the post-pull existence check -> pull_error_count 0, red.
    """
    from tests._fakes.reporter import RecordingReporter

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()

    def _stale_subdir(d: dict[str, Any]) -> None:
        d["data_products"]["outputs"].append(
            {"path": "data/final/stale/", "description": "",
             "primary": False, "last_published": ""}
        )

    _register(client, mutate=_stale_subdir)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/final",)  # ONE directory out; its manifest is not in git
    reporter = RecordingReporter()

    result = clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map",
        paths=["data/final/stale/"], reporter=reporter,
    )

    assert dvc.pull_calls[0].targets == ["data/final/stale"]  # forwarded, as dvc allows
    assert result.pull_error_count == 1
    assert (tmp_path / "data_demo-map").exists()  # a pull outcome keeps the clone
    errors = [e for e in reporter.events if e[0] == "error"]
    assert any("data/final/stale" in e[1] and "stale" in (e[2] or "") for e in errors), errors
    # The clone is kept, so the hint must not send the user to a clone that
    # `ImportDestinationExists` refuses; it names the retry inside the clone.
    assert all("clone everything" not in (e[2] or "") for e in errors)
    assert any("mintd data pull" in (e[2] or "") for e in errors)


@pytest.mark.parametrize("fast_sync_crashes", [False, True])
def test_clone_subpath_whose_own_pull_fails_is_reported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast_sync_crashes: bool
) -> None:
    """The same sub-path selection as above, but its `dvc pull` RAISES
    (credentials, network, a blob missing on the remote). data_pull reports
    and counts that failure itself; the post-pull sub-path check must not
    report it again -- a second error blaming the producer's catalog for a
    transport failure, and `2 target(s) failed` for one selection. Both
    data_pull return sites: fast-sync's result, and its crash recovery.

    Mutations, each red: drop the `not in pull_summary.failed_targets`
    filter in `clone_and_pull_product`, or `failed_targets=` on either
    data_pull return site -> pull_error_count 2.
    """
    from tests._fakes.reporter import RecordingReporter

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()

    def _stale_subdir(d: dict[str, Any]) -> None:
        d["data_products"]["outputs"].append(
            {"path": "data/final/stale/", "description": "",
             "primary": False, "last_published": ""}
        )

    _register(client, mutate=_stale_subdir)
    dvc = _FakeDvcOps()
    dvc.pull_raises_for = {"data/final/stale": DvcPullError(
        "dvc pull failed (exit 1): ERROR: Unable to locate credentials"
    )}
    git = _NoopCloneGitOps()
    git.tracks = ("data/final",)
    reporter = RecordingReporter()
    fast = _fast()
    if fast_sync_crashes:
        fast.raises = RuntimeError("fast-sync blew up")

    result = clone_and_pull_product(
        client, dvc, git, fast, name="demo-map",
        paths=["data/final/stale/"], reporter=reporter,
    )

    assert result.pull_error_count == 1
    errors = [e for e in reporter.events if e[0] == "error"]
    assert len(errors) == 1, errors
    assert "Unable to locate credentials" in errors[0][1]


def test_clone_repeated_spellings_of_one_stale_subpath_count_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--path x --path x/` is one selection: dvc gets one target and a miss
    is one failed target, not one per spelling. Mutation: drop the
    `declared_rel not in unverified` guard -> 2, red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()

    def _stale_subdir(d: dict[str, Any]) -> None:
        d["data_products"]["outputs"].append(
            {"path": "data/final/stale/", "description": "",
             "primary": False, "last_published": ""}
        )

    _register(client, mutate=_stale_subdir)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/final",)

    result = clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map",
        paths=["data/final/stale/", "data/final/stale"],
    )

    assert dvc.pull_calls[0].targets == ["data/final/stale"]
    assert result.pull_error_count == 1


def test_clone_default_takes_the_primary_from_the_rev_it_clones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--rev`: the primary comes from the cloned metadata.json at that rev,
    not the HEAD catalog. Mutation: take the catalog's primary -> red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, mutate=_primary_is_final)
    dvc = _FakeDvcOps()
    git = _MetadataWritingGitOps({"primary": "data/old.parquet", "outputs": []})
    git.tracks = ("data/old.parquet",)

    clone_and_pull_product(client, dvc, git, _fast(), name="demo-map", rev="v1.0")

    assert dvc.pull_calls[0].targets == ["data/old.parquet"]


def test_clone_rev_path_declared_at_that_rev_but_untracked_is_a_stale_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--rev --path` has already passed the rev's OWN metadata.json, so a
    resolver miss is a stale declaration at that rev — not a rev that
    predates the output. Mutation: key the wording on `rev` alone -> red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _MetadataWritingGitOps({"primary": None, "outputs": [{"path": "data/final/"}]})
    git.tracks = ("data/other.csv",)

    with pytest.raises(UnknownProductPath) as exc:
        clone_and_pull_product(
            client, dvc, git, _fast(), name="demo-map", rev="v1.0", paths=["data/final/"],
        )

    assert "stale" in str(exc.value)
    assert "predate" not in str(exc.value)
    assert not (tmp_path / "data_demo-map").exists()


def test_clone_rejection_keeps_a_pre_existing_empty_dest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--dest .` in an empty directory is the user's cwd. A post-clone
    rejection must clear what the clone put there, never remove the
    directory itself. Mutation: rmtree unconditionally -> red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, mutate=_primary_is_final)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/other.csv",)
    mine = tmp_path / "mine"
    mine.mkdir()

    with pytest.raises(UnknownProductPath):
        clone_and_pull_product(client, dvc, git, _fast(), name="demo-map", dest=mine)

    assert mine.is_dir()
    assert list(mine.iterdir()) == []


def test_clone_and_pull_product_no_flags_unchanged_with_paths_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """paths=None is the default: the primary only."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/final", "outputs/main.parquet")

    clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map", paths=None,
    )

    assert dvc.pull_calls[0].targets == ["outputs/main.parquet"]


# ---------- _resolve_paths precedence matrix (shared import/clone) -------


_ENTRY: dict[str, Any] = {
    "data_products": {
        "primary": "outputs/main.parquet",
        "outputs": [
            {"path": "data/final/"},
            {"path": "data/intermediate/markets/defs_30min.parquet"},
        ],
    }
}


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        # explicit single path (import --path) wins over primary fallback
        ("data/final/", ["data/final/"]),
        # explicit path list (clone --path, repeatable) is passed through
        (["a", "b"], ["a", "b"]),
        # neither → primary fallback
        (None, ["outputs/main.parquet"]),
    ],
)
def test_resolve_paths_precedence_matrix(path: str | list[str] | None, expected: list[str]) -> None:
    """`--all` isn't resolved here: it reads the producer's tree, not the catalog."""
    assert _resolve_paths(_ENTRY, path=path, name="x") == expected


def test_resolve_paths_no_primary_raises_with_hint() -> None:
    entry: dict[str, Any] = {"data_products": {"primary": None, "outputs": []}}
    with pytest.raises(MissingPrimaryDataProduct, match="pass --path or --all"):
        _resolve_paths(entry, path=None, name="x")


# ---------- slice 26: reporter threaded through to data_pull -----------


def test_clone_and_pull_product_forwards_reporter_to_data_pull(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slice 26: clone_and_pull_product accepts an optional ``reporter``
    kwarg and forwards it to ``data_pull``. Production users get the
    progress bar; tests can pass None and skip it."""
    from mintd._console import Reporter

    received: dict[str, object] = {}

    def _spy_data_pull(**kwargs):
        received.update(kwargs)
        from mintd.data_ops import PullSummary
        return PullSummary(targets_pulled=0, total_bytes=0, elapsed_s=0.0)

    monkeypatch.setattr("mintd.data.data_pull", _spy_data_pull)
    monkeypatch.chdir(tmp_path)

    client = InMemoryCatalogClient()
    _register(client)
    reporter = Reporter(json_mode=False, no_color=True)

    clone_and_pull_product(
        client, _FakeDvcOps(), _NoopCloneGitOps(), _fast(),
        all_outputs=True, name="demo-map",
        reporter=reporter,
    )

    assert received.get("reporter") is reporter


# ---------- pull-all audit fix 4: pull outcome propagates to the CLI ----------


def test_clone_and_pull_product_propagates_pull_error_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """clone_and_pull_product must not discard data_pull's PullSummary: its
    error_count (fail-loudly targets + per-file failures) surfaces on
    CloneResult.pull_error_count so `mintd data clone` can exit non-zero."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()

    from mintd.data_ops import PullSummary

    monkeypatch.setattr(
        "mintd.data.data_pull",
        lambda *a, **k: PullSummary(
            targets_pulled=1, total_bytes=0, elapsed_s=0.1, error_count=3,
        ),
    )
    result = clone_and_pull_product(client, dvc, git, _fast(), all_outputs=True, name="demo-map")
    assert result.pull_error_count == 3


def test_clone_and_pull_product_clean_pull_error_count_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Happy path: a clean pull yields pull_error_count == 0."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()

    result = clone_and_pull_product(client, dvc, git, _fast(), all_outputs=True, name="demo-map")
    assert result.pull_error_count == 0


def _git(*args: str, cwd: Path) -> None:
    import subprocess

    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _out(*args: str, cwd: Path) -> str:
    import subprocess

    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def producer_revs(tmp_path: Path) -> tuple[str, dict[str, str]]:
    """A producer repo with `main` two commits deep, a branch `feature`, a tag `v1` on main's first commit, and a
    commit only `refs/pull/1/head` reaches (as GitHub keeps a pull request's head), and `both`, a branch at
    `feature` and a tag at the first commit: its URL and each commit."""
    src = tmp_path / "producer"
    src.mkdir()
    ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
    _git("init", "-q", "-b", "main", cwd=src)
    _git("config", "uploadpack.allowReachableSHA1InWant", "true", cwd=src)
    (src / ".dvc").mkdir()
    (src / ".dvc" / "config").write_text('[core]\n    remote = origin\n[remote "origin"]\n    url = s3://b/p\n')
    (src / "a.dvc").write_text(f"outs:\n- path: a\n  hash: md5\n  md5: {'a' * 32}\n")
    _git("add", ".", cwd=src)
    _git(*ident, "commit", "-q", "-m", "first", cwd=src)
    first = _out("rev-parse", "HEAD", cwd=src)
    _git("tag", "v1", cwd=src)
    _git(*ident, "commit", "-q", "--allow-empty", "-m", "second", cwd=src)
    tip = _out("rev-parse", "HEAD", cwd=src)
    _git("checkout", "-q", "-b", "feature", first, cwd=src)
    _git(*ident, "commit", "-q", "--allow-empty", "-m", "on feature", cwd=src)
    feature = _out("rev-parse", "HEAD", cwd=src)
    hidden = _out(*ident, "commit-tree", "-p", tip, "-m", "only a pull request reaches it", f"{tip}^{{tree}}", cwd=src)
    _git("update-ref", "refs/pull/1/head", hidden, cwd=src)
    _git("tag", "both", first, cwd=src)
    _git("branch", "both", feature, cwd=src)
    _git("checkout", "-q", "main", cwd=src)
    # A file name no computer can write (300 characters), made without writing it: git's own objects.
    import subprocess

    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=src, input="x\n", capture_output=True,
                          text=True, check=True).stdout.strip()
    tree = subprocess.run(["git", "mktree"], cwd=src, input=f"100644 blob {blob}\t{'n' * 300}\n",
                          capture_output=True, text=True, check=True).stdout.strip()
    long_name = _out(*ident, "commit-tree", "-p", tip, "-m", "a name too long", tree, cwd=src)
    _git("branch", "long-name", long_name, cwd=src)
    return f"file://{src}", {"first": first, "tip": tip, "feature": feature, "hidden": hidden, "long": long_name}


@pytest.mark.parametrize(("rev", "expect"), [
    ("first", "first"),          # a full commit no branch or tag points at: a released version
    ("first:short", "first"),    # the same, short
    ("v1", "first"),             # a tag
    ("hidden", "hidden"),        # a full commit only a fetch reaches
    ("HEAD", "tip"),             # the clone as it is
    ("@", "tip"),                # the same, as git spells it
    ("main~1", "first"),         # a branch's parent: a commit, not a branch
    ("main^", "first"),
])
def test_clone_rev_checks_out_a_commit_or_tag(producer_revs: tuple[str, dict[str, str]], tmp_path: Path,
                                               rev: str, expect: str) -> None:
    """`--rev` takes a commit, which `git clone --branch` can't. Mutations: drop the commit lookup (the full and
    short commits go red), or the fetch (the commit only a pull request reaches goes red)."""
    from mintd._registry_git_ops import SubprocessRegistryGitOps

    url, commits = producer_revs
    name, _, short = rev.partition(":")
    given = commits[name][:10] if short else commits.get(name, name)
    dest = tmp_path / "clone"
    ops = SubprocessRegistryGitOps()
    ops.clone(url, dest, shallow=False, checkout=False)
    ops.checkout_rev(dest, given)
    assert _out("rev-parse", "HEAD", cwd=dest) == commits[expect]
    assert _out("status", "--porcelain", cwd=dest) == ""
    assert (dest / "a.dvc").exists()
    if given in ("HEAD", "@"):  # still on the default branch
        assert _out("symbolic-ref", "HEAD", cwd=dest) == "refs/heads/main"


@pytest.mark.parametrize("branch", ["feature", "both", "main"])
def test_clone_rev_on_a_branch_stays_on_it(producer_revs: tuple[str, dict[str, str]], tmp_path: Path,
                                           branch: str) -> None:
    """A branch rev ends on a local branch tracking origin's, as `clone --branch` left it, so a push from the
    clone has a branch to commit to; a name that is a branch and a tag takes the branch, as `--branch` did.
    `main`, the default branch, is a local branch already. Mutations: check a branch out detached, like a commit;
    read a tag before a branch; or make the branch with `-b`, which refuses one that exists -> red."""
    from mintd._registry_git_ops import SubprocessRegistryGitOps

    url, commits = producer_revs
    dest = tmp_path / "clone"
    ops = SubprocessRegistryGitOps()
    ops.clone(url, dest, shallow=False, checkout=False)
    ops.checkout_rev(dest, branch)
    assert _out("rev-parse", "HEAD", cwd=dest) == commits["tip" if branch == "main" else "feature"]
    assert _out("status", "--porcelain", cwd=dest) == "" and (dest / "a.dvc").exists()
    assert _out("symbolic-ref", "HEAD", cwd=dest) == f"refs/heads/{branch}"
    assert _out("config", f"branch.{branch}.remote", cwd=dest) == "origin"
    assert _out("config", f"branch.{branch}.merge", cwd=dest) == f"refs/heads/{branch}"


def test_clone_rev_finds_a_branch_whatever_your_git_names_a_new_remote(
    producer_revs: tuple[str, dict[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`clone.defaultRemoteName` in a user's git config renames a new clone's remote, and what comes after the clone
    asks for `origin`. Mutation: drop `--origin` from the clone -> red."""
    from mintd._registry_git_ops import SubprocessRegistryGitOps

    config = tmp_path / "gitconfig"
    config.write_text("[clone]\n    defaultRemoteName = upstream\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    url, commits = producer_revs
    ops = SubprocessRegistryGitOps()
    ops.clone(url, tmp_path / "clone", shallow=False, checkout=False)
    ops.checkout_rev(tmp_path / "clone", "feature")
    assert _out("rev-parse", "HEAD", cwd=tmp_path / "clone") == commits["feature"]


@pytest.mark.parametrize("rev", ["main", "v1", "HEAD"])
def test_a_revs_checkout_has_the_transfers_time_limit(producer_revs: tuple[str, dict[str, str]], tmp_path: Path,
                                                      rev: str) -> None:
    """The rev's checkout writes the whole tree, and may download it (git-lfs), so the 30 s cap on quick git calls
    isn't its. Mutation: drop `slow=True` from a checkout -> red."""
    from mintd._registry_git_ops import SubprocessRegistryGitOps

    slow_of: list[bool] = []

    class _Recorded(SubprocessRegistryGitOps):
        def _git(self, args: list[str], *, slow: bool = False, **kw: Any) -> str:
            if args[0] == "checkout":
                slow_of.append(slow)
            return super()._git(args, slow=slow, **kw)

    ops = _Recorded()
    ops.clone(producer_revs[0], tmp_path / "clone", shallow=False, checkout=False)
    ops.checkout_rev(tmp_path / "clone", rev)
    assert slow_of == [True]


@pytest.mark.parametrize(("rev", "at", "head"), [("v1", "first", "HEAD"), ("feature", "feature", "feature")])
def test_a_good_rev_clones_when_the_default_branch_cannot_be_checked_out_here(
    producer_revs: tuple[str, dict[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    rev: str, at: str, head: str,
) -> None:
    """Real git: the default branch's tip holds a 300-character file name, which no computer can write; an older
    tag and another branch are fine. Mutations: check the default branch out before the rev; drop `--force` from
    either checkout, which then looks at the default branch's names -> red."""
    from mintd._registry_git_ops import SubprocessRegistryGitOps

    url, commits = producer_revs
    _git("update-ref", "refs/heads/main", commits["long"], cwd=tmp_path / "producer")

    class _LocalProducer(SubprocessRegistryGitOps):
        def clone(self, _url: str, dest: Path, **kw: Any) -> None:
            super().clone(url, dest, **kw)

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    clone_and_pull_product(client, _FakeDvcOps(), _LocalProducer(), _fast(), all_outputs=True, name="demo-map", rev=rev)
    dest = tmp_path / "data_demo-map"
    assert _out("rev-parse", "HEAD", cwd=dest) == commits[at]
    assert _out("rev-parse", "--abbrev-ref", "HEAD", cwd=dest) == head
    # Tracked files only: the pulled `a` is there too.
    assert (dest / "a.dvc").exists() and _out("status", "--porcelain", "--untracked-files=no", cwd=dest) == ""


@pytest.mark.parametrize("rev", ["nosuch", "0123456789abcdef0123456789abcdef01234567", "abcdef1", "",
                                 "feature:zz", "main@{1}"])
def test_clone_rev_that_is_no_branch_tag_or_commit_is_refused(producer_revs: tuple[str, dict[str, str]],
                                                              tmp_path: Path, rev: str) -> None:
    """Refused, and as `RevNotFound`, the missing pin: an empty rev (git would fetch nothing and detach), or one
    holding `:` (git would read a refspec, make a branch and detach) is not a plain rev. Mutation: check
    `startswith("-")` only -> the empty and `:` rows exit 0, red."""
    from mintd._registry_git_ops import RevNotFound
    from mintd._registry_git_ops import SubprocessRegistryGitOps

    url, _ = producer_revs
    dest = tmp_path / "clone"
    ops = SubprocessRegistryGitOps()
    ops.clone(url, dest, shallow=False)
    with pytest.raises(RevNotFound, match=re.escape(repr(rev)) + " is not a branch, tag or commit"):
        ops.checkout_rev(dest, rev)


def test_clone_rev_fetch_from_an_unreachable_origin_is_not_a_missing_rev(
    producer_revs: tuple[str, dict[str, str]], tmp_path: Path,
) -> None:
    """A fetch that fails because origin can't be reached stays git's failure, not `RevNotFound`. Mutation: read
    every fetch failure as a missing rev -> red."""
    import socket

    from mintd._registry_git_ops import RevNotFound, SubprocessRegistryGitOps

    url, _ = producer_revs
    dest = tmp_path / "clone"
    ops = SubprocessRegistryGitOps()
    ops.clone(url, dest, shallow=False)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        _git("remote", "set-url", "origin", f"http://127.0.0.1:{s.getsockname()[1]}/r.git", cwd=dest)
    with pytest.raises(GitOpError) as ei:
        ops.checkout_rev(dest, "0123456789abcdef0123456789abcdef01234567")
    assert not isinstance(ei.value, RevNotFound), ei.value


def test_clone_rev_whose_tree_this_computer_cant_write_says_so(producer_revs: tuple[str, dict[str, str]],
                                                               tmp_path: Path) -> None:
    """A commit holding a 300-character file name: the checkout fails here, and git's message is one
    `failed_here_hint` reads, not a missing rev."""
    from mintd._registry_git_ops import RevNotFound, SubprocessRegistryGitOps
    from mintd.errors import failed_here_hint

    url, commits = producer_revs
    dest = tmp_path / "clone"
    ops = SubprocessRegistryGitOps()
    ops.clone(url, dest, shallow=False)
    with pytest.raises(GitOpError) as ei:
        ops.checkout_rev(dest, commits["long"])
    assert not isinstance(ei.value, RevNotFound)
    assert failed_here_hint(ei.value.stderr, str(tmp_path)) is not None, ei.value.stderr


def test_clone_rev_short_commit_not_found_says_what_to_give(producer_revs: tuple[str, dict[str, str]],
                                                            tmp_path: Path) -> None:
    """A short commit git can't find (ambiguous, or one only a pull request reaches) names what to give."""
    from mintd._registry_git_ops import RevNotFound, SubprocessRegistryGitOps

    url, commits = producer_revs
    dest = tmp_path / "clone"
    ops = SubprocessRegistryGitOps()
    ops.clone(url, dest, shallow=False)
    with pytest.raises(RevNotFound, match="A short commit must be unique and on a branch or tag; otherwise give "
                                          "the full commit"):
        ops.checkout_rev(dest, commits["hidden"][:10])


def test_clone_rev_starting_with_a_dash_is_refused_before_git_reads_it(
    producer_revs: tuple[str, dict[str, str]], tmp_path: Path,
) -> None:
    """A rev git would read as an option is refused before any git command gets it. Mutation: drop the `-`
    check -> `git fetch` runs the command, red."""
    from mintd._producer_git_ops import NOT_A_PLAIN_REV
    from mintd._registry_git_ops import SubprocessRegistryGitOps

    url, _ = producer_revs
    dest, ran = tmp_path / "clone", tmp_path / "ran"
    ops = SubprocessRegistryGitOps()
    ops.clone(url, dest, shallow=False)
    with pytest.raises(GitOpError, match=re.escape(NOT_A_PLAIN_REV)):
        ops.checkout_rev(dest, f"--upload-pack=touch {ran}")
    assert not ran.exists()


class _NoSuchRev(_NoopCloneGitOps):
    def checkout_rev(self, repo_dir: Path, rev: str) -> None:
        from mintd._registry_git_ops import RevNotFound

        raise RevNotFound(["git", "checkout"], f"{rev!r} is not a branch, tag or commit of origin")


def test_a_clone_at_a_rev_the_producer_lacks_is_a_missing_pin_and_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rev the clone can't check out is the producer's missing pin, and the clone goes, so the corrected retry
    isn't refused as a non-empty destination. Mutation: keep the clone -> red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)

    with pytest.raises(ProducerError) as ei:
        clone_and_pull_product(client, _FakeDvcOps(), _NoSuchRev(), _fast(), name="demo-map", rev="nosuch")
    assert ei.value.reason == ProducerError.Reason.PIN_MISSING
    assert "'nosuch' is not a branch, tag or commit" in str(ei.value)
    assert not (tmp_path / "data_demo-map").exists()


def test_a_missing_rev_empties_a_dest_of_the_users_and_keeps_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`--dest` an empty folder of the user's (`--dest .`): only what the clone put there goes, and the error says
    the clone was removed. Mutations: remove it as if this call made it; read an emptied folder as a clone still
    there -> red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dest = tmp_path / "mine"
    dest.mkdir()
    with pytest.raises(ProducerError, match="; clone removed$"):
        clone_and_pull_product(client, _FakeDvcOps(), _NoSuchRev(), _fast(), name="demo-map", rev="nosuch", dest=dest)
    assert dest.is_dir() and list(dest.iterdir()) == []


def test_removing_a_clone_leaves_a_local_producers_own_files_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real git, a producer whose URL is a local path: git hard-links such a clone's objects to the producer's
    unless told not to, and the clean-up makes the clone's objects writable, so a missing rev left the producer's
    repo without its group's read. Mutations: drop `--no-hardlinks`; make files writable from the clone's parent
    -> red."""
    from mintd._registry_git_ops import SubprocessRegistryGitOps

    src = tmp_path / "producer"
    src.mkdir()
    _git("init", "-q", "-b", "main", cwd=src)
    # `git commit` starts git's maintenance in the background, whose lock file could come or go between the two looks.
    _git("config", "maintenance.auto", "false", cwd=src)
    _git("config", "gc.auto", "0", cwd=src)  # the same, for older git
    (src / "a.dvc").write_text("a\n")
    _git("add", ".", cwd=src)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "tip", cwd=src)

    def modes() -> dict[Path, int]:
        return {p: p.stat().st_mode for p in src.rglob("*")}

    class _LocalPath(SubprocessRegistryGitOps):
        def clone(self, url: str, dest: Path, **kw: Any) -> None:
            super().clone(str(src), dest, **kw)

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    before = modes()
    with pytest.raises(ProducerError, match="'nosuch' is not a branch"):
        clone_and_pull_product(client, _FakeDvcOps(), _LocalPath(), _fast(), name="demo-map", rev="nosuch")
    assert not (tmp_path / "data_demo-map").exists()
    assert modes() == before


@pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege Windows runners lack")
def test_removing_a_clone_does_not_follow_a_link_out_of_it(tmp_path: Path) -> None:
    """Mutation: make a link's target writable too -> red."""
    from mintd.data import _remove_clone

    outside = tmp_path / "outside"
    outside.write_text("theirs\n")
    outside.chmod(0o444)
    objects = tmp_path / "clone" / ".git" / "objects"
    objects.mkdir(parents=True)
    (objects / "link").symlink_to(outside)
    _remove_clone(tmp_path / "clone", created_here=True)
    assert not (tmp_path / "clone").exists()
    assert outside.stat().st_mode & 0o777 == 0o444


def test_a_rev_fetch_that_fails_for_another_reason_is_an_unreachable_producer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The error says what became of the clone, too. Mutations: read every failure as a missing pin; leave the
    clone out of the message -> red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)

    class _Unreachable(_NoopCloneGitOps):
        def checkout_rev(self, repo_dir: Path, rev: str) -> None:
            raise GitOpError(["git", "fetch"], "fatal: unable to access 'https://github.com/x/y/': timed out")

    with pytest.raises(ProducerError) as ei:
        clone_and_pull_product(client, _FakeDvcOps(), _Unreachable(), _fast(), name="demo-map", rev="abc1234")
    assert ei.value.reason == ProducerError.Reason.UNREACHABLE
    assert str(ei.value).endswith("; clone removed")
    assert not (tmp_path / "data_demo-map").exists()


@pytest.mark.parametrize("own", [False, True], ids=["made-here", "the-users"])
@pytest.mark.parametrize("origin", ["there", "gone"])
@pytest.mark.skipif(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="a folder's write bit, which Windows doesn't have and root ignores")
def test_a_clone_left_in_a_folder_turned_read_only_says_what_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: bool, origin: str,
) -> None:
    """Real git: the clone's folder turns read-only before a rev the producer lacks is looked up, or before a
    fetch that can't reach the producer. The error is still that one, and says the clone is left: to delete the
    folder when this call made it, only to empty it when it's the user's (`--dest .`). Mutations: let a refused
    delete raise; say 'delete' for either folder; say 'empty' for either; say 'clone removed' regardless in the
    unreachable producer's error -> red."""
    from mintd._registry_git_ops import SubprocessRegistryGitOps

    src = tmp_path / "producer"
    src.mkdir()
    _git("init", "-q", "-b", "main", cwd=src)
    (src / "a.dvc").write_text("a\n")
    _git("add", ".", cwd=src)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "tip", cwd=src)

    class _LocalProducer(SubprocessRegistryGitOps):
        def clone(self, url: str, dest: Path, **kw: Any) -> None:
            super().clone(f"file://{src}", dest, **kw)

        def checkout_rev(self, repo_dir: Path, rev: str) -> None:
            (repo_dir / "a.dvc").write_text("written before the folder turned read-only\n")
            repo_dir.chmod(0o555)
            if origin == "gone":
                src.rename(tmp_path / "moved")
            super().checkout_rev(repo_dir, rev)

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dest = (tmp_path / ("mine" if own else "data_demo-map")).resolve()
    if own:
        dest.mkdir()
    try:
        with pytest.raises(ProducerError) as ei:
            clone_and_pull_product(client, _FakeDvcOps(), _LocalProducer(), _fast(), name="demo-map", rev="nosuch",
                                   dest=dest if own else None)
    finally:
        dest.chmod(0o755)
    reason = ProducerError.Reason.PIN_MISSING if origin == "there" else ProducerError.Reason.UNREACHABLE
    assert ei.value.reason == reason
    todo = "empty" if own else "delete"
    assert str(ei.value).endswith(f"; clone could not be removed; {todo} {dest} before retrying")
    assert (dest / "a.dvc").exists()


def test_a_rev_fetch_github_refuses_is_an_unreachable_producer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """gh stops being ready between the clone and the rev's fetch: refused before git runs, so the error carries
    no command. It isn't a checkout that failed here. Mutation: read any command but a fetch as the checkout
    -> red."""
    from mintd import _registry_git_ops as ops

    src = tmp_path / "producer"
    src.mkdir()
    _git("init", "-q", "-b", "main", cwd=src)
    (src / "a.dvc").write_text("a\n")
    _git("add", ".", cwd=src)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "tip", cwd=src)

    def refuse(url: str, **_kw: Any) -> None:
        raise ops.GitHubAccessMissing(url, hint="gh auth login")

    class _LoggedOut(ops.SubprocessRegistryGitOps):
        def clone(self, url: str, dest: Path, **kw: Any) -> None:
            super().clone(f"file://{src}", dest, **kw)
            monkeypatch.setattr(ops, "require_github_access", refuse)

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    with pytest.raises(ProducerError) as ei:
        clone_and_pull_product(client, _FakeDvcOps(), _LoggedOut(), _fast(), name="demo-map", rev="nosuch")
    assert ei.value.reason == ProducerError.Reason.UNREACHABLE
    assert "it isn't ready for" in str(ei.value) and str(ei.value).endswith("; clone removed")
    assert not (tmp_path / "data_demo-map").exists()


_TOO_LONG_HERE = f"error: unable to create file {'n' * 300}: File name too long"


@pytest.mark.parametrize(("stderr", "kind"), [
    (_TOO_LONG_HERE, "here"),
    ("error: external filter 'git-lfs filter-process' failed\nfatal: big.bin: smudge filter lfs failed", "checkout"),
])
def test_a_rev_checkout_that_fails_removes_the_clone_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr: str, kind: str,
) -> None:
    """A checkout touches no network: one that failed on this computer says so, one that failed otherwise gives
    git's message, and neither is an unreachable producer; the clone goes, since it isn't at the rev. Mutations:
    read every failure that isn't a missing rev as unreachable; keep the clone -> red."""
    from mintd.errors import CloneFailedHere, MintdError

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)

    class _CheckoutFails(_NoopCloneGitOps):
        def checkout_rev(self, repo_dir: Path, rev: str) -> None:
            raise GitOpError(["git", "checkout", "--quiet", "--detach", rev], stderr)

    with pytest.raises(MintdError) as ei:
        clone_and_pull_product(client, _FakeDvcOps(), _CheckoutFails(), _fast(), name="demo-map", rev="abc1234")
    assert not isinstance(ei.value, ProducerError)
    assert isinstance(ei.value, CloneFailedHere) == (kind == "here")
    assert "clone removed" in str(ei.value)
    assert not (tmp_path / "data_demo-map").exists()


def test_a_rev_checkout_that_fails_part_way_leaves_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real git: the rev changes one pointer, drops one and adds one, and a file whose smudge filter fails comes
    after them, so the checkout fails having written part of the rev. Nothing of that is left to pull from, and
    the retry isn't refused for a non-empty folder. On Windows this is also the row for git's read-only objects, which a plain delete leaves behind there. Mutations: keep the clone on
    a checkout failure -> red; on Windows only, don't make the objects writable first -> red."""
    from mintd._registry_git_ops import SubprocessRegistryGitOps

    src = tmp_path / "producer"
    src.mkdir()
    ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
    _git("init", "-q", "-b", "main", cwd=src)
    (src / "a.dvc").write_text("old\n")
    (src / "old.dvc").write_text("old\n")
    _git("add", ".", cwd=src)
    _git(*ident, "commit", "-q", "-m", "tip", cwd=src)
    tip = _out("rev-parse", "HEAD", cwd=src)
    (src / "a.dvc").write_text("new\n")
    (src / "old.dvc").unlink()
    (src / "new.dvc").write_text("new\n")
    (src / ".gitattributes").write_text("z.bin filter=boom\n")
    (src / "z.bin").write_text("data\n")
    _git("add", "-A", cwd=src)
    _git(*ident, "commit", "-q", "-m", "the rev", cwd=src)
    rev = _out("rev-parse", "HEAD", cwd=src)
    _git("reset", "-q", "--hard", tip, cwd=src)
    _git("update-ref", "refs/tags/the-rev", rev, cwd=src)
    for i, (key, value) in enumerate([("filter.boom.smudge", "false"), ("filter.boom.required", "true")]):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", value)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")

    class _LocalProducer(SubprocessRegistryGitOps):
        def clone(self, url: str, dest: Path, **kw: Any) -> None:
            super().clone(f"file://{src}", dest, **kw)

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    with pytest.raises(MintdError, match="clone removed"):
        clone_and_pull_product(client, _FakeDvcOps(), _LocalProducer(), _fast(), name="demo-map", rev=rev[:12])
    assert not (tmp_path / "data_demo-map").exists()


@pytest.mark.skipif(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="a folder's write bit, which Windows doesn't have and root ignores")
@pytest.mark.parametrize("rev", ["feature", "main@{1}"])
def test_a_rev_checkout_whose_clone_cannot_be_removed_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rev: str,
) -> None:
    """Real git: `.git` turns read-only between the clone and the checkout, so the clean-up can't delete `.git`.
    Checking out `feature` fails here, and its hint names the clone's folder, where git couldn't write;
    `main@{1}` is a rev the producer lacks. Either error says the clone is still there and to delete it, not that
    it was removed. Mutations: say 'clone removed' regardless; leave the clone out of the missing rev's error;
    the hint naming the clone's parent; the clean-up not making git's objects writable first -> red."""
    from mintd._registry_git_ops import SubprocessRegistryGitOps

    src = tmp_path / "producer"
    src.mkdir()
    _git("init", "-q", "-b", "main", cwd=src)
    (src / "a.dvc").write_text("a\n")
    _git("add", ".", cwd=src)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "tip", cwd=src)
    _git("branch", "feature", cwd=src)
    locked: list[Path] = []

    class _LocalProducer(SubprocessRegistryGitOps):
        def clone(self, url: str, dest: Path, **kw: Any) -> None:
            super().clone(f"file://{src}", dest, **kw)

        def checkout_rev(self, repo_dir: Path, rev: str) -> None:
            locked.extend(p for p in [repo_dir / ".git", *(repo_dir / ".git").rglob("*")] if p.is_dir())
            for d in locked:
                d.chmod(0o555)
            super().checkout_rev(repo_dir, rev)

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dest = (tmp_path / "data_demo-map").resolve()
    try:
        with pytest.raises(MintdError) as exc:
            clone_and_pull_product(client, _FakeDvcOps(), _LocalProducer(), _fast(), name="demo-map", rev=rev)
    finally:
        for d in locked:
            d.chmod(0o755)
    assert "clone removed" not in str(exc.value)
    assert f"clone could not be removed; delete {dest} before retrying" in str(exc.value)
    assert (dest / ".git").exists()
    if rev == "feature":
        assert exc.value.hint is not None and str(dest) in exc.value.hint
    else:
        assert isinstance(exc.value, ProducerError) and exc.value.reason == ProducerError.Reason.PIN_MISSING
    objects = [p for p in (dest / ".git" / "objects").rglob("*") if p.is_file()]
    assert objects and all(os.access(p, os.W_OK) for p in objects)  # read-only as cloned; Windows can't delete those


def test_an_empty_rev_is_a_plain_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`--rev ""` clones the default branch, as main did, checked out by the clone itself, and never reaches
    `checkout_rev`. Mutation: clone without a checkout whatever the rev -> red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    asked: list[bool] = []

    class _Records(_NoopCloneGitOps):
        def clone(self, url: str, dest: Path, *, checkout: bool = True, **kw: Any) -> None:
            asked.append(checkout)
            super().clone(url, dest, **kw)

    git = _Records()
    clone_and_pull_product(client, _FakeDvcOps(), git, _fast(), all_outputs=True, name="demo-map", rev="")
    assert git.checkout_rev_calls == [] and asked == [True]


def test_a_clone_of_a_producer_that_refuses_connections_is_unreachable(tmp_path: Path) -> None:
    import socket

    from mintd._registry_git_ops import SubprocessRegistryGitOps
    from mintd.data import _clone_failure

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{s.getsockname()[1]}/r.git"
    with pytest.raises(GitOpError) as ei:
        SubprocessRegistryGitOps().clone(url, tmp_path / "dst", shallow=False, branch="main")

    assert _clone_failure(ei.value, repo_url=url, rev="main", dest=tmp_path / "dst").reason \
        == ProducerError.Reason.UNREACHABLE



_INVALID = "from the producer's repo:\nits name isn't valid on this computer\nask the producer to rename it"
_TOO_LONG = "from the producer's repo:\nits name is too long for this computer\nask the producer to rename it"
_ON_WINDOWS = pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses this name")


@pytest.mark.parametrize(("name", "leaf", "hint"), [
    pytest.param("git~1", "x", f"git won't write 'git~1/x' {_INVALID}", id="invalid-path"),
    pytest.param("n" * 300, "x", f"git won't write '{'n' * 300}' {_TOO_LONG}", id="name-too-long",
                 marks=pytest.mark.skipif(sys.platform == "win32", reason="Windows' answer turns on core.longpaths")),
    pytest.param("git~1", "caf\udce9.csv", f"git won't write 'git~1/caf\ufffd.csv' {_INVALID}", id="not-utf-8"),
    pytest.param("a:b.docx", "x", f"git won't write 'a:b.docx/x' {_INVALID}", id="windows-colon", marks=_ON_WINDOWS),
    pytest.param("a\\b.docx", "x", f"git won't write 'a\\b.docx/x' {_INVALID}", id="windows-backslash", marks=_ON_WINDOWS),
])
def test_a_clone_whose_checkout_fails_here_is_a_checkout_failure_not_an_unreachable_producer(
    tmp_path: Path, name: str, leaf: str, hint: str
) -> None:
    """Real git: a producer's tree holds a name that can't be checked out here
    (a colon or a backslash in a file name, on Windows; `git~1`, which git
    refuses on every OS; a name too long for any file system). The clone
    downloads everything, then "Clone succeeded, but checkout failed". That
    was an unreachable producer, with the hint to check the network and
    switch gh accounts. It says the checkout failed here, and names the path
    git refused, as git wrote it: a byte that isn't UTF-8 as U+FFFD, a
    backslash once. Mutations: drop the `failed_here_hint` check in
    `_clone_failure`, or the "too long" pattern -> red; decode git's output
    strictly in `run_streaming` -> not-utf-8 unreachable, red; show the path
    with repr -> windows-backslash red."""
    from mintd._registry_git_ops import SubprocessRegistryGitOps
    from mintd.data import _clone_failure
    from mintd.errors import CloneFailedHere

    src, _ = producer_holding(tmp_path, name, leaf)
    url, dest = f"file://{src.as_posix()}", tmp_path / "dst"
    with pytest.raises(GitOpError) as ei:
        SubprocessRegistryGitOps().clone(url, dest, shallow=False)
    assert "Clone succeeded, but checkout failed" in ei.value.stderr  # git's own words, not a stand-in

    err = _clone_failure(ei.value, repo_url=url, rev=None, dest=dest)
    assert isinstance(err, CloneFailedHere), err
    assert str(err).startswith(f"clone to {dest} failed on this computer; partial clone left in place")
    assert err.hint == hint


def test_a_checkout_a_filter_failed_says_only_that_the_checkout_failed(tmp_path: Path) -> None:
    """Real git: the producer's files go through a smudge filter that fails,
    in git-lfs's words for a download it was refused. git downloaded the
    repo, then "Clone succeeded, but checkout failed", and nothing on this
    computer is at fault. That read "failed on this computer" / "couldn't
    write its files here". It says the checkout failed, and points at git's
    message. Mutation: read any failed checkout as this computer's -> red."""
    from mintd._registry_git_ops import SubprocessRegistryGitOps
    from mintd.data import _clone_failure

    src = tmp_path / "src"
    src.mkdir()
    _git("init", "-q", cwd=src)
    (src / ".gitattributes").write_text("*.csv filter=broken\n")
    (src / "a.csv").write_text("a\n")
    _git("add", ".", cwd=src)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init", cwd=src)
    broken = {  # the clone's own config, as `git -c` gives it
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "filter.broken.smudge",
        "GIT_CONFIG_VALUE_0": "echo 'Smudge error: batch response: Authentication required' >&2; false",
        "GIT_CONFIG_KEY_1": "filter.broken.required",
        "GIT_CONFIG_VALUE_1": "true",
    }
    url, dest = f"file://{src.as_posix()}", tmp_path / "dst"
    with pytest.raises(GitOpError) as ei:
        SubprocessRegistryGitOps().clone(url, dest, shallow=False, env=broken)
    assert "smudge filter broken failed" in ei.value.stderr  # git's own words, not a stand-in

    err = _clone_failure(ei.value, repo_url=url, rev=None, dest=dest)
    assert str(err).startswith(f"clone to {dest} failed; partial clone left in place")
    assert err.hint == "git downloaded the repo, and its checkout failed\ngit's message above says why"


@pytest.mark.parametrize(("path", "end"), [
    ("docs/it's: v2.docx", "\n"), ("docs/it's: v2.docx", "\r\n"), ("docs\\a.csv", "\n"),
])
def test_the_path_git_refused_is_named_whole(path: str, end: str) -> None:
    """git prints the refused path raw between quotes, so a Windows file name
    holding an apostrophe is cut short if the match stops at the first quote
    after it; a line may end in CRLF; a backslash, which Windows refuses, is
    one character. Mutations: match up to the first quote -> 'docs/it', red;
    show the path with repr -> its quotes change, or the backslash doubles, red."""
    from mintd.errors import failed_here_hint

    stderr = f"error: invalid path '{path}'{end}fatal: unable to checkout working tree{end}"
    assert (failed_here_hint(stderr, "/tmp", tmp=False) or "").startswith(f"git won't write '{path}' from the producer's repo:")


@pytest.mark.parametrize(("line", "path"), [
    ("error: unable to create file docs/a b/c.csv: Filename too long", "docs/a b/c.csv"),
    ("fatal: cannot create directory at 'docs/a b': Filename too long", "docs/a b"),
    ("error: cannot stat 'docs/a b': File name too long", "docs/a b"),
])
def test_a_name_too_long_here_is_named_in_each_of_gits_words(line: str, path: str) -> None:
    """git's three lines for a path the OS calls too long (its formats for a
    file, a folder and a stat), in Windows' words ("Filename too long") and
    the C library's elsewhere. Mutation: drop any one of the three -> that
    row reads as the producer's, red."""
    from mintd.errors import failed_here_hint

    hint = failed_here_hint(f"{line}\nfatal: unable to checkout working tree\n", "/tmp", tmp=False)
    assert hint == f"git won't write '{path}' {_TOO_LONG}"


def test_a_clone_onto_a_full_disk_names_the_folder_not_the_network(tmp_path: Path) -> None:
    """git's real words for a full disk. That was an unreachable producer. It
    names the folder the clone went into and how to clone elsewhere.
    Mutation: drop the `failed_here_hint` check in `_clone_failure` -> red."""
    from mintd.data import _clone_failure
    from mintd.errors import CloneFailedHere

    dest = tmp_path / "data_demo"
    failed = GitOpError(["git", "clone", "https://github.com/example-lab/demo", str(dest)], GIT_DISK_FULL)
    err = _clone_failure(failed, repo_url="https://github.com/example-lab/demo", rev=None, dest=dest)
    assert isinstance(err, CloneFailedHere), err
    assert err.hint == f"the disk holding {tmp_path} is full\nfree space there, or clone to a disk with room: --dest <dir>"


@pytest.mark.skipif(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="a folder's write bit, which root ignores")
def test_a_clone_into_a_dest_this_account_cant_write_names_the_folder_not_the_producer(tmp_path: Path) -> None:
    """Real git, into a --dest whose folder this account can't write: git's "Permission denied" read as an
    unreachable producer. Mutation: drop the can't-write case in `failed_here_hint` -> red."""
    import subprocess

    from mintd._registry_git_ops import SubprocessRegistryGitOps
    from mintd.data import _clone_failure
    from mintd.errors import CloneFailedHere

    producer, seed = tmp_path / "producer.git", tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "--bare", str(producer)], check=True)
    subprocess.run(["git", "init", "-q", str(seed)], check=True)
    (seed / "README").write_text("x\n")
    for args in (["add", "README"], ["commit", "-qm", "x"], ["push", "-q", str(producer), "HEAD:main"]):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=seed, check=True)
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o555)
    dest = locked / "data_demo"
    try:
        with pytest.raises(GitOpError) as failed:
            SubprocessRegistryGitOps().clone(str(producer), dest)
    finally:
        locked.chmod(0o755)

    err = _clone_failure(failed.value, repo_url=str(producer), rev=None, dest=dest)
    assert isinstance(err, CloneFailedHere), err
    assert err.hint == f"this account can't write in {locked}\ncheck the permissions there"


def test_a_full_disk_at_the_producer_is_not_this_computers(tmp_path: Path) -> None:
    """git's real words when the producer's own disk is full, which it passes
    on as `remote:` lines. That read as this computer's full disk, with the
    advice to free space here. It reads as an unreachable producer, as it did
    before. Mutation: match "No space left on device" on a `remote:` line -> red."""
    from mintd.data import _clone_failure

    dest = tmp_path / "data_demo"
    failed = GitOpError(["git", "clone", "https://github.com/example-lab/demo", str(dest)], GIT_REMOTE_DISK_FULL)
    err = _clone_failure(failed, repo_url="https://github.com/example-lab/demo", rev=None, dest=dest)
    assert isinstance(err, ProducerError) and err.reason == ProducerError.Reason.UNREACHABLE, err


def test_clone_all_with_path_is_a_usage_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`--all` pulls everything, so narrowing it is a contradiction, refused
    before the clone. Mutation: drop the check -> no error, red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    git = _NoopCloneGitOps()
    with pytest.raises(ValueError, match="--all pulls everything"):
        clone_and_pull_product(client, _FakeDvcOps(), git, _fast(), name="demo-map", all_outputs=True,
                               paths=["data/final/"])
    assert git.clone_calls == []


def test_clone_of_a_product_with_no_primary_holds_its_code_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No primary, nothing pulled by default, and the clone says so and names
    --all. Mutations: pull everything when there's no primary, or let an empty
    target list reach dvc -> red."""
    from mintd._console import Reporter

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, mutate=lambda d: d["data_products"].update(primary=None))
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/raw",)

    result = clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map", reporter=Reporter(json_mode=False, no_color=True),
    )

    # No dvc pull at all: `dvc pull` with no targets would pull everything.
    assert dvc.pull_calls == []
    assert result.pull_error_count == 0
    assert "has no primary, so the clone holds its code only (--all pulls everything)" in capsys.readouterr().err


@pytest.mark.parametrize("primary, left", [
    ("outputs/main.parquet", "2 outputs (data/mid, data/raw)"),
    (None, "3 outputs (data/mid, data/raw, outputs/main.parquet)"),
], ids=["primary", "no-primary"])
def test_a_plain_clone_says_what_it_left_and_how_to_pull_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], primary: str | None, left: str,
) -> None:
    """Every out the clone tracks and didn't pull, from its own pointers, then the pull that gets them.
    Mutations: drop the lines, or count the pulled primary as left -> red."""
    from mintd._console import Reporter

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, mutate=lambda d: d["data_products"].update(primary=primary))
    git = _NoopCloneGitOps()
    git.tracks = ("outputs/main.parquet", "data/raw", "data/mid")

    clone_and_pull_product(
        client, _FakeDvcOps(), git, _fast(), name="demo-map", reporter=Reporter(json_mode=False, no_color=True),
    )

    err = capsys.readouterr().err
    assert f"not downloaded: {left}\n" in err
    assert "to pull: mintd data pull [PATH…] inside data_demo-map/\n" in err


@pytest.mark.parametrize("flags", [{"all_outputs": True}, {"paths": ["outputs/main.parquet"]}], ids=["all", "path"])
def test_a_clone_given_all_or_path_says_nothing_about_what_it_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flags: dict[str, Any],
) -> None:
    """`--all` leaves nothing, and `--path` is the user's own choice. Mutation: say it on every clone -> red."""
    from mintd._console import Reporter

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    git = _NoopCloneGitOps()
    git.tracks = ("outputs/main.parquet", "data/raw")

    clone_and_pull_product(
        client, _FakeDvcOps(), git, _fast(), name="demo-map", reporter=Reporter(json_mode=False, no_color=True), **flags,
    )

    assert "not downloaded" not in capsys.readouterr().err


def test_a_clone_that_cant_list_what_it_left_says_so_and_stands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """No primary, so nothing else reads the clone's pointers, and one is cut short. The clone
    still lands and exits clean, with a warning in place of the list.
    Mutation: let the listing raise -> the clone fails, red."""
    from mintd._console import Reporter

    class _CutCloneGitOps(_NoopCloneGitOps):
        def clone(self, url: str, dest: Path, **kw: Any) -> None:
            super().clone(url, dest, **kw)
            (Path(dest) / "data").mkdir()
            (Path(dest) / "data" / "raw.dvc").write_text("outs:\n- path: raw\n  hash: md5\n  files:\n")

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, mutate=lambda d: d["data_products"].update(primary=None))

    result = clone_and_pull_product(
        client, _FakeDvcOps(), _CutCloneGitOps(), _fast(), name="demo-map",
        reporter=Reporter(json_mode=False, no_color=True),
    )

    assert result.pull_error_count == 0
    assert "warning: can't say what the clone left on S3: " in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege Windows runners lack")
def test_a_pulled_out_dvc_linked_into_its_cache_is_not_listed_as_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """With `cache.type = symlink`, the pulled primary is a link into `.dvc/cache`. The list names outs
    by their pointers' paths, so the cache file is not an out left on S3.
    Mutation: read each out's path through links -> the cache path is listed, red."""
    from mintd._console import Reporter

    class _LinkingDvcOps(_FakeDvcOps):
        def pull(self, **kw: Any) -> None:
            super().pull(**kw)
            for t in kw["targets"] or []:
                cached = kw["cwd"] / ".dvc" / "cache" / "files" / "md5" / "bb" / ("b" * 30)
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_text("x")
                (kw["cwd"] / t).unlink()
                (kw["cwd"] / t).symlink_to(cached)

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    git = _NoopCloneGitOps()
    git.tracks = ("outputs/main.parquet", "data/raw")

    clone_and_pull_product(
        client, _LinkingDvcOps(), git, _fast(), name="demo-map", reporter=Reporter(json_mode=False, no_color=True),
    )

    assert "not downloaded: 1 output (data/raw)\n" in capsys.readouterr().err


class _PipelineCloneGitOps(_NoopCloneGitOps):
    """A clone that also carries a `dvc.yaml` and `dvc.lock`, as given."""

    pipeline: tuple[str, str] = ("", "")

    def clone(self, url: str, dest: Path, **kw: Any) -> None:
        super().clone(url, dest, **kw)
        (Path(dest) / "dvc.yaml").write_text(self.pipeline[0], encoding="utf-8")
        (Path(dest) / "dvc.lock").write_text(self.pipeline[1], encoding="utf-8")


def _lock(*outs: tuple[str, str]) -> str:
    """A `dvc.lock` with one out per `(stage, path)`."""
    return "schema: '2.0'\nstages:\n" + "".join(
        f"  {stage}:\n    cmd: run\n    outs:\n    - path: {path}\n      md5: {'c' * 32}\n      size: 12\n"
        for stage, path in outs
    )


def test_a_cache_false_out_is_not_listed_as_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """A `cache: false` stage out is kept in git, so the clone already holds it and `data pull` skips it.
    Mutation: list every out, cached or not -> data/kept is listed, red."""
    from mintd._console import Reporter

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    git = _PipelineCloneGitOps()
    git.tracks = ("outputs/main.parquet", "data/raw")
    git.pipeline = ("stages:\n  build:\n    cmd: run\n    outs:\n    - data/kept:\n        cache: false\n",
                    _lock(("build", "data/kept")))

    clone_and_pull_product(
        client, _FakeDvcOps(), git, _fast(), name="demo-map", reporter=Reporter(json_mode=False, no_color=True),
    )

    assert "not downloaded: 1 output (data/raw)\n" in capsys.readouterr().err


def test_a_folder_out_the_primary_is_a_file_of_is_not_listed_as_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """The pull's target is beneath the folder out, so some of the folder came, and it is not left.
    Mutation: count an out as pulled only when a pull target is at or above it -> red."""
    from mintd._console import Reporter

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, mutate=lambda d: d["data_products"].update(primary="data/final/a.csv"))
    git = _NoopCloneGitOps()
    git.tracks = ("data/final", "data/raw")

    clone_and_pull_product(
        client, _FakeDvcOps(), git, _fast(), name="demo-map", reporter=Reporter(json_mode=False, no_color=True),
    )

    assert "not downloaded: 1 output (data/raw)\n" in capsys.readouterr().err


def test_a_lock_entry_for_an_item_dvc_no_longer_lists_is_not_listed_as_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """`dvc.lock` still holds `fan@old`, an item the `foreach` dropped. Its stage `fan` is still in `dvc.yaml`,
    so only `dvc stage list` shows it is stale, and `data pull` skips it, as the list does.
    Mutation: list without asking dvc for its stages -> data/old.csv is listed, red."""
    from mintd._console import Reporter

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    git = _PipelineCloneGitOps()
    git.tracks = ("outputs/main.parquet", "data/raw")
    git.pipeline = ("stages:\n  fan:\n    foreach: [a]\n    do:\n      cmd: run\n      outs:\n      - data/${item}.csv\n",
                    _lock(("fan@a", "data/a.csv"), ("fan@old", "data/old.csv")))
    dvc = _FakeDvcOps()
    dvc.stage_names_by_cwd[tmp_path / "data_demo-map"] = ["fan@a"]

    clone_and_pull_product(client, dvc, git, _fast(), name="demo-map", reporter=Reporter(json_mode=False, no_color=True))

    assert "not downloaded: 2 outputs (data/a.csv, data/raw)\n" in capsys.readouterr().err


def test_the_list_says_nothing_more_about_a_stale_lock_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """The clone's pull says once that it skips a `dvc.lock` stage `dvc.yaml` dropped; the list reads the
    same files and says nothing more. Two things keep it to once: that line is said once per run, and the list
    reads quietly. Mutation: both dropped -> it is said twice, red; either alone keeps it to once."""
    import logging

    from mintd._console import Reporter

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    git = _PipelineCloneGitOps()
    git.tracks = ("outputs/main.parquet", "data/raw")
    git.pipeline = ("stages:\n  build:\n    cmd: run\n    outs:\n    - data/built.csv\n",
                    _lock(("build", "data/built.csv"), ("gone", "data/gone.csv")))

    with caplog.at_level(logging.INFO, logger="mintd"):
        clone_and_pull_product(
            client, _FakeDvcOps(), git, _fast(), name="demo-map", reporter=Reporter(json_mode=False, no_color=True),
        )

    assert [r.getMessage() for r in caplog.records if "stage gone" in r.getMessage()] == [
        "data_demo-map/dvc.lock stage gone is no longer in dvc.yaml, so mintd skips it; dvc keeps it: delete its "
        "entry from data_demo-map/dvc.lock, or, if dvc status says data and pipelines are up to date, delete "
        "data_demo-map/dvc.lock and run dvc commit -f"
    ]


def test_clone_default_pulls_only_a_primary_inside_a_folder_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A primary that is one file of a folder out: the default pulls that file, not the folder.
    Mutation: resolve a covered selection to its whole out -> red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, mutate=lambda d: d["data_products"].update(primary="data/final/a.csv"))
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/final",)

    clone_and_pull_product(client, dvc, git, _fast(), name="demo-map")

    assert dvc.pull_calls[0].targets == ["data/final/a.csv"]


def test_clone_default_accepts_a_primary_git_keeps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A primary kept in git, which DVC tracks nothing at: the clone already holds it, so the default pulls
    nothing, keeps the clone and says so once. Mutations: drop the kept-in-git check -> UnknownProductPath, the
    clone removed, red; drop the line -> red. A primary neither in git nor DVC is still refused
    (test_clone_unresolvable_selector_..._clone)."""
    from mintd._console import Reporter

    class _KeepsPrimaryInGit(_NoopCloneGitOps):
        def clone(self, url: str, dest: Path, **kw: Any) -> None:
            super().clone(url, dest, **kw)
            (Path(dest) / "outputs").mkdir()
            (Path(dest) / "outputs" / "main.parquet").write_bytes(b"kept in git")

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _KeepsPrimaryInGit()
    git.tracks = ("data/raw",)

    result = clone_and_pull_product(
        client, dvc, git, _fast(), name="demo-map", reporter=Reporter(json_mode=False, no_color=True),
    )

    assert dvc.pull_calls == []
    assert result.pull_error_count == 0
    assert (result.dest / "outputs" / "main.parquet").read_bytes() == b"kept in git"
    assert "primary outputs/main.parquet is kept in git, so the clone already holds it" in capsys.readouterr().err


def test_clone_default_refuses_a_primary_that_is_not_a_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A v1 list primary at `--rev` is refused as import refuses it, and the clone is removed; it never reads
    as "no primary". Mutation: treat a non-string primary as none -> exit 0 with the code only, red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _MetadataWritingGitOps({"primary": ["data/final/"], "outputs": []})
    git.tracks = ("data/final",)

    with pytest.raises(UnknownProductPath, match="non-string data_products.primary") as exc:
        clone_and_pull_product(client, dvc, git, _fast(), name="demo-map", rev="v1.0")

    assert exc.value.hint == "ask the producer to set data_products.primary to one path; until then, pass --path or --all"
    assert dvc.pull_calls == []
    assert not (tmp_path / "data_demo-map").exists()


@pytest.mark.parametrize("where", ["../outside.csv", "absolute"], ids=["dotdot", "absolute"])
def test_clone_default_refuses_a_primary_outside_the_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """A primary that points outside the clone, at a file that exists there, is not kept in git: refused, the
    clone removed, as before. Mutation: drop the inside-the-clone check -> accepted, exit 0, red."""
    monkeypatch.chdir(tmp_path)
    outside = tmp_path / "outside.csv"
    outside.write_bytes(b"not the product's")
    primary = str(outside) if where == "absolute" else where
    client = InMemoryCatalogClient()
    _register(client, mutate=lambda d: d["data_products"].update(primary=primary))
    dvc = _FakeDvcOps()
    git = _NoopCloneGitOps()
    git.tracks = ("data/raw",)

    with pytest.raises(UnknownProductPath):
        clone_and_pull_product(client, dvc, git, _fast(), name="demo-map")

    assert dvc.pull_calls == []
    assert not (tmp_path / "data_demo-map").exists()
    assert outside.read_bytes() == b"not the product's"


def test_clone_default_refuses_a_primary_folder_holding_only_a_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A primary folder git keeps with only a `.gitkeep` in it holds no data: refused, the clone removed, as
    before. Mutation: count a placeholder as the primary's data -> accepted, exit 0, red."""

    class _KeepsAnEmptyFolder(_NoopCloneGitOps):
        def clone(self, url: str, dest: Path, **kw: Any) -> None:
            super().clone(url, dest, **kw)
            (Path(dest) / "data" / "final").mkdir(parents=True)
            (Path(dest) / "data" / "final" / ".gitkeep").write_bytes(b"")

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, mutate=_primary_is_final)
    dvc = _FakeDvcOps()
    git = _KeepsAnEmptyFolder()
    git.tracks = ("data/raw",)

    with pytest.raises(UnknownProductPath):
        clone_and_pull_product(client, dvc, git, _fast(), name="demo-map")

    assert dvc.pull_calls == []
    assert not (tmp_path / "data_demo-map").exists()


def test_clone_default_pulls_a_primary_folder_whose_files_dvc_tracks_beside_git_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A primary folder with a git file (a README) and a DVC out in it is not kept in git: the out is pulled.
    Mutation: drop `and not outs_matching(...)` from the kept-in-git check -> nothing pulled, red."""

    class _ReadmeBesideAnOut(_NoopCloneGitOps):
        def clone(self, url: str, dest: Path, **kw: Any) -> None:
            super().clone(url, dest, **kw)
            (Path(dest) / "data" / "final" / "README.md").write_text("about the data\n")

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client, mutate=_primary_is_final)
    dvc = _FakeDvcOps()
    git = _ReadmeBesideAnOut()
    git.tracks = ("data/final/a.csv",)

    clone_and_pull_product(client, dvc, git, _fast(), name="demo-map")

    assert dvc.pull_calls[0].targets == ["data/final/a.csv"]


@pytest.mark.parametrize("primary", [[], 0], ids=["empty-list", "zero"])
def test_clone_default_refuses_an_empty_non_string_primary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, primary: object
) -> None:
    """An empty list or 0 is a primary that isn't a string, not a missing one: refused as the other non-strings,
    the clone removed. Mutation: read a falsy primary as none -> exit 0 with the code only, red."""
    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _MetadataWritingGitOps({"primary": primary, "outputs": []})

    with pytest.raises(UnknownProductPath, match="non-string data_products.primary"):
        clone_and_pull_product(client, dvc, git, _fast(), name="demo-map", rev="v1.0")

    assert dvc.pull_calls == []
    assert not (tmp_path / "data_demo-map").exists()


@pytest.mark.parametrize("shape", ["nul-byte", "symlink-loop"])
def test_clone_default_refuses_a_primary_that_is_not_a_usable_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """A primary with a NUL byte, or one that is a self-looping symlink, is refused and the clone removed, like
    the other refusals, whichever refusal names it: Python 3.13's resolve() no longer raises on a loop, so the
    stale-declaration one does there, and on Windows the NUL byte fails in scandir, not resolve(). Mutation: let
    the path probing's error escape -> the clone stays, red."""
    if shape == "symlink-loop" and sys.platform == "win32":
        pytest.skip("creating a symlink needs a privilege Windows runners lack")

    class _LoopingPrimary(_MetadataWritingGitOps):
        def clone(self, url: str, dest: Path, **kw: Any) -> None:
            super().clone(url, dest, **kw)
            if shape == "symlink-loop":
                (Path(dest) / "data").mkdir(exist_ok=True)
                (Path(dest) / "data" / "loop").symlink_to("loop")

    monkeypatch.chdir(tmp_path)
    client = InMemoryCatalogClient()
    _register(client)
    dvc = _FakeDvcOps()
    git = _LoopingPrimary({"primary": "data/fi\x00nal" if shape == "nul-byte" else "data/loop", "outputs": []})

    with pytest.raises(UnknownProductPath):
        clone_and_pull_product(client, dvc, git, _fast(), name="demo-map", rev="v1.0")

    assert dvc.pull_calls == []
    assert not (tmp_path / "data_demo-map").exists()
