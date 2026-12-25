"""Tests for `mintd.enclave.enclave_package` — slice 16."""

from __future__ import annotations

import os
import shutil
import tarfile
import unicodedata
from datetime import date, datetime
from pathlib import Path

import pytest

from mintd import cli
from mintd._archive_ops import (
    ArchiveAlreadyExists,
    TarGzArchiveOps,
    UnsafeArchiveMember,
)
from mintd.enclave import (
    ApprovedProduct,
    DownloadedItem,
    EnclaveManifest,
    InvalidTransferManifest,
    NothingNewToPackage,
    NothingToPackage,
    TransferredItem,
    enclave_package,
    enclave_remove,
    missing_downloads,
)
from mintd.errors import MintdError
from tests._fakes.archive_ops import _FakeArchiveOps


def _stage_download(
    tmp_path: Path,
    manifest_path: Path,
    *,
    repo: str = "ds-alpha",
    artifact_pin: str = "aaabbb1",
    pre_seeded_transferred: list[TransferredItem] | None = None,
) -> tuple[str, DownloadedItem]:
    version_folder = f"{artifact_pin[:7]}-2026-05-15"
    dl_dir = tmp_path / "downloads" / repo / version_folder
    dl_dir.mkdir(parents=True)
    (dl_dir / "data.csv").write_text("col1,col2\n1,2\n")
    item = DownloadedItem(
        repo=repo,
        output="data.csv",
        contract_pin="c" * 40,
        artifact_pin=artifact_pin * 5,  # ≥32 char artifact pin
        fetch_strategy="dvc-import",
        downloaded_at=datetime(2026, 5, 15),
        local_path=str(dl_dir),
    )
    manifest = EnclaveManifest(
        enclave_name="test-enclave",
        downloaded=[item],
        transferred=list(pre_seeded_transferred or []),
    )
    manifest.save(manifest_path)
    return version_folder, item


def test_package_creates_archive(tmp_path: Path) -> None:
    m_path = tmp_path / "enclave_manifest.yaml"
    _stage_download(tmp_path, m_path)
    fake = _FakeArchiveOps()
    out_dir = tmp_path / "out"
    archive, _skipped = enclave_package(
        manifest_path=m_path,
        downloads_root=tmp_path / "downloads",
        output_dir=out_dir,
        archive_ops=fake,
        today=date(2026, 5, 15),
    )
    assert archive.exists()
    assert archive.name == "transfer-2026-05-15-000000.tar.gz"
    assert len(fake.calls) == 1


def test_package_appends_to_transferred(tmp_path: Path) -> None:
    m_path = tmp_path / "enclave_manifest.yaml"
    version_folder, _ = _stage_download(tmp_path, m_path)
    fake = _FakeArchiveOps()
    enclave_package(
        manifest_path=m_path,
        downloads_root=tmp_path / "downloads",
        output_dir=tmp_path / "out",
        archive_ops=fake,
        today=date(2026, 5, 15),
    )
    reloaded = EnclaveManifest.load(m_path)
    assert len(reloaded.transferred) == 1
    t = reloaded.transferred[0]
    assert t.repo == "ds-alpha"
    assert t.transfer_id == "transfer-2026-05-15-000000"
    # `.resolve()` must produce an absolute path regardless of how
    # `downloads_root` was passed. os.path.isabs is the portable check
    # (a Windows absolute path is 'C:\\...', not '/...').
    assert os.path.isabs(t.local_path)
    _lp = Path(t.local_path).as_posix()
    assert _lp.endswith(f"ds-alpha/{version_folder}") or _lp.endswith(
        f"ds-alpha{os.sep}{version_folder}"
    )


def test_package_filters_by_repo(tmp_path: Path) -> None:
    m_path = tmp_path / "enclave_manifest.yaml"

    # Stage two repos; only "a" should be packaged.
    items: list[DownloadedItem] = []
    for repo, pin in (("a", "aaaaaaa"), ("b", "bbbbbbb")):
        version_folder = f"{pin[:7]}-2026-05-15"
        dl_dir = tmp_path / "downloads" / repo / version_folder
        dl_dir.mkdir(parents=True)
        (dl_dir / "data.csv").write_text("x\n")
        items.append(
            DownloadedItem(
                repo=repo,
                output="data.csv",
                contract_pin="c" * 40,
                artifact_pin=pin * 5,
                fetch_strategy="dvc-import",
                downloaded_at=datetime(2026, 5, 15),
                local_path=str(dl_dir),
            )
        )
    EnclaveManifest(enclave_name="test", downloaded=items).save(m_path)

    fake = _FakeArchiveOps()
    enclave_package(
        manifest_path=m_path,
        name="a",
        downloads_root=tmp_path / "downloads",
        output_dir=tmp_path / "out",
        archive_ops=fake,
        today=date(2026, 5, 15),
    )
    reloaded = EnclaveManifest.load(m_path)
    assert len(reloaded.transferred) == 1
    assert reloaded.transferred[0].repo == "a"


def test_package_empty_raises_nothing_to_package(tmp_path: Path) -> None:
    m_path = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(m_path)
    with pytest.raises(NothingToPackage):
        enclave_package(
            manifest_path=m_path,
            output_dir=tmp_path / "out",
            archive_ops=_FakeArchiveOps(),
            today=date(2026, 5, 15),
        )


def test_package_refuses_overwrite_archive(tmp_path: Path) -> None:
    m_path = tmp_path / "enclave_manifest.yaml"
    _stage_download(tmp_path, m_path)
    pre_existing = tmp_path / "out" / "transfer-2026-05-15-000000.tar.gz"
    pre_existing.parent.mkdir()
    pre_existing.write_bytes(b"already here")
    with pytest.raises(ArchiveAlreadyExists):
        enclave_package(
            manifest_path=m_path,
            downloads_root=tmp_path / "downloads",
            output_archive=pre_existing,
            archive_ops=_FakeArchiveOps(),
            today=date(2026, 5, 15),
        )


def test_package_transfer_id_sequence(tmp_path: Path) -> None:
    m_path = tmp_path / "enclave_manifest.yaml"
    pre_seeded = TransferredItem(
        repo="ds-alpha",
        contract_pin="c" * 40,
        artifact_pin="a" * 32,
        transfer_date=date(2026, 5, 15),
        transfer_id="transfer-2026-05-15-000000",
        local_path="/some/abs/path",
    )
    _stage_download(tmp_path, m_path, pre_seeded_transferred=[pre_seeded])

    fake = _FakeArchiveOps()
    archive, _skipped = enclave_package(
        manifest_path=m_path,
        downloads_root=tmp_path / "downloads",
        output_dir=tmp_path / "transfers",
        archive_ops=fake,
        today=date(2026, 5, 15),
    )
    assert archive.name == "transfer-2026-05-15-000001.tar.gz"
    reloaded = EnclaveManifest.load(m_path)
    # Original entry preserved + 1 new entry appended.
    assert len(reloaded.transferred) == 2
    assert reloaded.transferred[1].transfer_id == "transfer-2026-05-15-000001"


def _seed(
    tmp_path: Path,
    manifest_path: Path,
    downloaded: list[tuple[str, str]],
    transferred: list[tuple[str, str]] | None = None,
    *,
    day: str = "2026-05-15",
    contract_pins: dict[tuple[str, str], str] | None = None,
) -> None:
    """Stage `(repo, artifact_pin_seed)` downloads on disk + in the manifest.

    `transferred` seeds `(repo, artifact_pin_seed)` rows so a test can express
    "these bytes already crossed the gap" without restating the whole model.
    """
    transferred = [] if transferred is None else transferred
    items: list[DownloadedItem] = []
    for repo, seed in downloaded:
        pin = seed * 5
        vf = f"{pin[:7]}-{day}"
        dl_dir = tmp_path / "downloads" / repo / vf
        dl_dir.mkdir(parents=True, exist_ok=True)
        (dl_dir / "data.csv").write_text("x\n")
        items.append(
            DownloadedItem(
                repo=repo,
                output="data.csv",
                contract_pin=(contract_pins or {}).get((repo, seed), "c" * 40),
                artifact_pin=pin,
                fetch_strategy="dvc-import",
                downloaded_at=datetime(2026, 5, 15),
                local_path=str(dl_dir),
            )
        )
    EnclaveManifest(
        enclave_name="test-enclave",
        downloaded=items,
        transferred=[
            TransferredItem(
                repo=repo,
                contract_pin="c" * 40,
                artifact_pin=seed * 5,
                transfer_date=date(2026, 5, 14),
                transfer_id="transfer-2026-05-14-000000",
                local_path=f"/prior/{repo}",
            )
            for repo, seed in transferred
        ],
    ).save(manifest_path)


def test_package_skips_already_shipped_bytes(tmp_path: Path) -> None:
    """The core incremental contract: bytes already in transferred[] don't re-ship."""
    m_path = tmp_path / "enclave_manifest.yaml"
    _seed(
        tmp_path,
        m_path,
        downloaded=[("ds-alpha", "aaabbb1"), ("ds-beta", "bbbccc2")],
        transferred=[("ds-alpha", "aaabbb1")],
    )
    fake = _FakeArchiveOps()
    _archive, skipped = enclave_package(
        manifest_path=m_path,
        downloads_root=tmp_path / "downloads",
        output_dir=tmp_path / "out",
        archive_ops=fake,
        today=date(2026, 5, 15),
    )
    staged = fake.staged[0]
    assert any(p.startswith("ds-beta") for p in staged)
    assert not any(p.startswith("ds-alpha") for p in staged)
    assert [d.repo for d in skipped] == ["ds-alpha"]
    reloaded = EnclaveManifest.load(m_path)
    # Prior row preserved, exactly one appended — for ds-beta only.
    assert len(reloaded.transferred) == 2
    assert reloaded.transferred[1].repo == "ds-beta"


def test_package_all_shipped_raises_nothing_new(tmp_path: Path) -> None:
    """Nothing new is a routine no-op, not an error, and must not touch state."""
    m_path = tmp_path / "enclave_manifest.yaml"
    _seed(
        tmp_path,
        m_path,
        downloaded=[("ds-alpha", "aaabbb1")],
        transferred=[("ds-alpha", "aaabbb1")],
    )
    before = m_path.read_bytes()
    fake = _FakeArchiveOps()
    with pytest.raises(NothingNewToPackage):
        enclave_package(
            manifest_path=m_path,
            downloads_root=tmp_path / "downloads",
            output_dir=tmp_path / "out",
            archive_ops=fake,
            today=date(2026, 5, 15),
        )
    assert fake.calls == []
    # No transfer id minted, no save: byte-identical.
    assert m_path.read_bytes() == before


def test_nothing_new_is_a_nothing_to_package(tmp_path: Path) -> None:
    """Subclassing keeps every pre-existing `except NothingToPackage` correct."""
    assert issubclass(NothingNewToPackage, NothingToPackage)


def test_package_resend_reships(tmp_path: Path) -> None:
    m_path = tmp_path / "enclave_manifest.yaml"
    _seed(
        tmp_path,
        m_path,
        downloaded=[("ds-alpha", "aaabbb1")],
        transferred=[("ds-alpha", "aaabbb1")],
    )
    fake = _FakeArchiveOps()
    archive, skipped = enclave_package(
        manifest_path=m_path,
        downloads_root=tmp_path / "downloads",
        output_dir=tmp_path / "out",
        archive_ops=fake,
        today=date(2026, 5, 15),
        resend=True,
    )
    assert archive.exists()
    assert skipped == []
    reloaded = EnclaveManifest.load(m_path)
    assert len(reloaded.transferred) == 2
    assert reloaded.transferred[1].artifact_pin == "aaabbb1" * 5
    assert (
        reloaded.transferred[0].transfer_id != reloaded.transferred[1].transfer_id
    )


def test_package_dedupes_same_bytes_under_two_contract_pins(tmp_path: Path) -> None:
    """D4: a same-day pin bump yields two downloaded[] rows sharing one
    local_path (the folder name omits contract_pin). Copying both crashes
    `copytree` with FileExistsError. Copy once instead."""
    m_path = tmp_path / "enclave_manifest.yaml"
    _seed(
        tmp_path,
        m_path,
        downloaded=[("ds-alpha", "aaabbb1"), ("ds-alpha", "aaabbb1")],
        contract_pins={("ds-alpha", "aaabbb1"): "c" * 40},
    )
    # Second row carries a different contract pin, same bytes/folder.
    man = EnclaveManifest.load(m_path)
    man.downloaded[1] = man.downloaded[1].model_copy(
        update={"contract_pin": "d" * 40}
    )
    man.save(m_path)

    fake = _FakeArchiveOps()
    _archive, _skipped = enclave_package(
        manifest_path=m_path,
        downloads_root=tmp_path / "downloads",
        output_dir=tmp_path / "out",
        archive_ops=fake,
        today=date(2026, 5, 15),
    )
    reloaded = EnclaveManifest.load(m_path)
    # One copy crossed, so exactly one audit row — carrying the newer pin.
    assert len(reloaded.transferred) == 1
    assert reloaded.transferred[0].contract_pin == "d" * 40


def test_package_dedup_key_ignores_contract_pin(tmp_path: Path) -> None:
    """D6/BQ#4: same bytes under a NEW contract pin must not re-ship."""
    m_path = tmp_path / "enclave_manifest.yaml"
    _seed(
        tmp_path,
        m_path,
        downloaded=[("ds-alpha", "aaabbb1")],
        transferred=[("ds-alpha", "aaabbb1")],
        contract_pins={("ds-alpha", "aaabbb1"): "z" * 40},  # bumped since transfer
    )
    with pytest.raises(NothingNewToPackage):
        enclave_package(
            manifest_path=m_path,
            downloads_root=tmp_path / "downloads",
            output_dir=tmp_path / "out",
            archive_ops=_FakeArchiveOps(),
            today=date(2026, 5, 15),
        )


def test_package_dedup_key_is_not_the_pull_date(tmp_path: Path) -> None:
    """The key must not be local_path/version_folder: both embed the PULL date,
    so a re-pull on another day would silently re-ship gigabytes."""
    m_path = tmp_path / "enclave_manifest.yaml"
    _seed(
        tmp_path,
        m_path,
        downloaded=[("ds-alpha", "aaabbb1")],
        transferred=[("ds-alpha", "aaabbb1")],
        day="2026-07-28",  # re-pulled on a later day -> different version_folder
    )
    with pytest.raises(NothingNewToPackage):
        enclave_package(
            manifest_path=m_path,
            downloads_root=tmp_path / "downloads",
            output_dir=tmp_path / "out",
            archive_ops=_FakeArchiveOps(),
            today=date(2026, 7, 28),
        )


def test_package_empty_selection_still_raises_nothing_to_package(
    tmp_path: Path,
) -> None:
    """An unknown --repo is a different failure from 'nothing new', and keeps
    the pre-existing hint ('run mintd enclave pull first') correct."""
    m_path = tmp_path / "enclave_manifest.yaml"
    _seed(tmp_path, m_path, downloaded=[("ds-alpha", "aaabbb1")])
    with pytest.raises(NothingToPackage) as ei:
        enclave_package(
            manifest_path=m_path,
            name="ds-nope",
            downloads_root=tmp_path / "downloads",
            output_dir=tmp_path / "out",
            archive_ops=_FakeArchiveOps(),
            today=date(2026, 5, 15),
        )
    assert not isinstance(ei.value, NothingNewToPackage)


# --- S4b: the generated per-transfer README ----------------------------------


def test_bundle_contains_readme(tmp_path: Path) -> None:
    m_path = tmp_path / "enclave_manifest.yaml"
    _seed(tmp_path, m_path, downloaded=[("ds-alpha", "aaabbb1")])
    fake = _FakeArchiveOps()
    enclave_package(
        manifest_path=m_path,
        downloads_root=tmp_path / "downloads",
        output_dir=tmp_path / "out",
        archive_ops=fake,
        today=date(2026, 5, 15),
    )
    assert "README.md" in fake.staged[0]
    text = fake.staged_text("README.md")
    assert "transfer-2026-05-15-000000" in text
    assert "test-enclave" in text
    assert "ds-alpha" in text
    assert f"{'aaabbb1' * 5}"[:7] in text


def test_bundle_readme_lists_only_packaged_products(tmp_path: Path) -> None:
    """The one way this README could still lie: naming a product the
    incremental filter excluded."""
    m_path = tmp_path / "enclave_manifest.yaml"
    _seed(
        tmp_path,
        m_path,
        downloaded=[("ds-alpha", "aaabbb1"), ("ds-beta", "bbbccc2")],
        transferred=[("ds-alpha", "aaabbb1")],
    )
    fake = _FakeArchiveOps()
    enclave_package(
        manifest_path=m_path,
        downloads_root=tmp_path / "downloads",
        output_dir=tmp_path / "out",
        archive_ops=fake,
        today=date(2026, 5, 15),
    )
    text = fake.staged_text("README.md")
    assert "ds-beta" in text
    assert "ds-alpha" not in text


def test_bundle_readme_destination_matches_verify(tmp_path: Path) -> None:
    """The destination the README prints must be the one `enclave_verify`
    actually computes — prose/code drift here misplaces real data."""
    m_path = tmp_path / "enclave_manifest.yaml"
    _seed(tmp_path, m_path, downloaded=[("ds-alpha", "aaabbb1")])
    fake = _FakeArchiveOps()
    enclave_package(
        manifest_path=m_path,
        downloads_root=tmp_path / "downloads",
        output_dir=tmp_path / "out",
        archive_ops=fake,
        today=date(2026, 5, 15),
    )
    version_folder = f"{('aaabbb1' * 5)[:7]}-2026-05-15"
    # `enclave_verify` moves to data_root/<repo>/<version_folder> (enclave.py).
    assert f"data/ds-alpha/{version_folder}" in fake.staged_text("README.md")


def test_bundle_readme_names_the_real_archive(tmp_path: Path) -> None:
    """--output can name the archive anything. The README travels inside it, so
    a filename derived from transfer_id would tell the researcher to extract a
    file that is not on the media."""
    m_path = tmp_path / "enclave_manifest.yaml"
    _seed(tmp_path, m_path, downloaded=[("ds-alpha", "aaabbb1")])
    fake = _FakeArchiveOps()
    archive = tmp_path / "out" / "q4-2026-shipment.tar.gz"
    enclave_package(
        manifest_path=m_path,
        downloads_root=tmp_path / "downloads",
        output_archive=archive,
        archive_ops=fake,
        today=date(2026, 5, 15),
    )
    readme = fake.staged_text("README.md")
    assert "q4-2026-shipment.tar.gz" in readme
    assert "transfer-2026-05-15-000000.tar.gz" not in readme


def test_package_skips_pruned_downloads(tmp_path: Path) -> None:
    """Pruning `downloads/` after a transfer is a blessed workflow. A fully
    transferred product whose dir is gone must not abort the whole bundle."""
    m_path = tmp_path / "enclave_manifest.yaml"
    _seed(
        tmp_path,
        m_path,
        downloaded=[("ds-alpha", "aaabbb1"), ("ds-beta", "bbbccc2")],
        transferred=[("ds-alpha", "aaabbb1")],
    )
    import shutil

    shutil.rmtree(tmp_path / "downloads" / "ds-alpha")
    fake = _FakeArchiveOps()
    archive, skipped = enclave_package(
        manifest_path=m_path,
        downloads_root=tmp_path / "downloads",
        output_dir=tmp_path / "out",
        archive_ops=fake,
        today=date(2026, 5, 15),
    )
    assert archive.exists()
    staged = fake.staged[0]
    assert any("ds-beta" in p for p in staged)
    assert not any("ds-alpha" in p for p in staged)
    assert [d.repo for d in skipped] == ["ds-alpha"]


def test_package_rejects_unsafe_symlink_in_downloads(tmp_path: Path) -> None:
    """A `src_dir` containing a symlink pointing outside itself must be
    refused by `TarGzArchiveOps.pack`. We exercise the seam directly
    because `enclave_package` materialises a fresh `tempfile` staging
    directory via `shutil.copytree` (which dereferences symlinks) before
    handing it to `pack`."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "data.csv").write_text("x\n")
    outside = tmp_path / "outside_secret"
    outside.write_text("top secret")
    os.symlink(str(outside), str(src / "evil_link"))
    dest_archive = tmp_path / "out.tar.gz"
    with pytest.raises(UnsafeArchiveMember):
        TarGzArchiveOps().pack(src, dest_archive)


@pytest.mark.parametrize("link", ["data.csv", "data.csv/exfil"], ids=["the output", "a file in it"])
def test_package_hostile_symlink_in_downloads_caught_by_pack(tmp_path: Path, link: str) -> None:
    """Regression: `shutil.copytree(src, dest)` without `symlinks=True`
    dereferences symlinks before `TarGzArchiveOps.pack` runs, silently
    bundling sensitive host content (e.g., a `→ /etc/passwd` symlink
    becomes a plain file). Fix preserves symlinks through copytree so
    the pack-time guard catches them. Only a link in what a row names gets
    that far: any other stays behind."""
    m_path = tmp_path / "enclave_manifest.yaml"
    _, item = _stage_download(tmp_path, m_path)
    outside = tmp_path / "secrets"
    outside.write_text("top secret\n")
    dl_dir = Path(item.local_path)
    (dl_dir / "data.csv").unlink()
    (dl_dir / link).parent.mkdir(exist_ok=True)
    os.symlink(str(outside), str(dl_dir / link))
    with pytest.raises(UnsafeArchiveMember):
        enclave_package(
            manifest_path=m_path,
            downloads_root=tmp_path / "downloads",
            output_dir=tmp_path / "out",
            archive_ops=TarGzArchiveOps(),
            today=date(2026, 5, 15),
        )
    # And the manifest is untouched: append-only contract preserved
    # even when pack rejects the staging dir.
    reloaded = EnclaveManifest.load(m_path)
    assert reloaded.transferred == []


def test_package_preserves_transferred_byte_identical_on_failure(
    tmp_path: Path,
) -> None:
    m_path = tmp_path / "enclave_manifest.yaml"
    pre_seeded = TransferredItem(
        repo="ds-alpha",
        contract_pin="c" * 40,
        artifact_pin="a" * 32,
        transfer_date=date(2026, 1, 1),
        transfer_id="transfer-2026-01-01-000000",
        local_path="/some/abs/path",
    )
    _stage_download(tmp_path, m_path, pre_seeded_transferred=[pre_seeded])
    before = EnclaveManifest.load(m_path).transferred[0].model_dump()

    fake = _FakeArchiveOps(raise_on_pack=RuntimeError("disk full"))
    with pytest.raises(RuntimeError):
        enclave_package(
            manifest_path=m_path,
            downloads_root=tmp_path / "downloads",
            output_dir=tmp_path / "out",
            archive_ops=fake,
            today=date(2026, 5, 15),
        )
    reloaded = EnclaveManifest.load(m_path)
    assert len(reloaded.transferred) == 1
    assert reloaded.transferred[0].model_dump() == before


def test_unsubscribed_product_is_not_packaged(tmp_path: Path) -> None:
    """THE CUSTODY INVARIANT, end to end: `enclave remove` then `enclave
    package` must not ship the product that was just revoked.

    `enclave_package` selects purely off `downloaded[]` and never consults
    `approved_products` (verified: zero references in its body), so the ONLY
    thing standing between a revoked subscription and a one-way transfer into
    the enclave is `enclave_remove` dropping the provenance row. A review round
    caught a fix that kept the row whenever a bare-primary sibling survived --
    the manifest looked right, the archive did not. This asserts on the archive
    because that is where the harm lands; asserting on downloaded[] alone would
    have passed against the very defect it exists to catch.
    """
    from mintd.enclave import ApprovedProduct, enclave_remove

    m_path = tmp_path / "enclave_manifest.yaml"
    keep_dir = tmp_path / "downloads" / "ds-alpha" / "aaaaaaa-2026-05-15"
    drop_dir = tmp_path / "downloads" / "ds-alpha" / "bbbbbbb-2026-05-15"
    for d, out, payload in ((keep_dir, "primary", "kept"), (drop_dir, "restricted", "revoked")):
        (d / out).mkdir(parents=True)  # each row's output, inside its version folder
        (d / out / "data.csv").write_text(payload)

    def _item(output: str, pin: str, local: Path) -> DownloadedItem:
        return DownloadedItem(
            repo="ds-alpha", output=output, contract_pin="c" * 40,
            artifact_pin=pin * 5, fetch_strategy="dvc-import",
            downloaded_at=datetime(2026, 5, 15), local_path=str(local),
        )

    EnclaveManifest(
        enclave_name="test-enclave",
        approved_products=[
            # the sibling that survives -- a BARE PRIMARY, whose resolved output
            # is unknowable locally. That ambiguity is what tempts an
            # implementation into keeping everything.
            ApprovedProduct(repo="ds-alpha", registry_entry="e", pin="c" * 40),
            ApprovedProduct(repo="ds-alpha", registry_entry="e", pin="c" * 40,
                            source_path="data/restricted"),
        ],
        downloaded=[_item("data/primary", "aaabbb1", keep_dir),
                    _item("data/restricted", "bbbccc2", drop_dir)],
    ).save(m_path)

    class _NoClient:
        def fetch(self, name):  # enclave_remove does not use it
            raise AssertionError("no catalog fetch on this path")

    enclave_remove(_NoClient(), manifest_path=m_path, name="ds-alpha",
                   source_path="data/restricted",
                   downloads_root=tmp_path / "downloads")

    fake = _FakeArchiveOps()
    enclave_package(
        manifest_path=m_path,
        downloads_root=tmp_path / "downloads",
        output_dir=tmp_path / "out",
        archive_ops=fake,
        today=date(2026, 5, 15),
    )

    packed = "\n".join(fake.staged[-1])
    assert "aaaaaaa" in packed, "the surviving subscription must still ship"
    assert "bbbbbbb" not in packed, "the REVOKED product must not cross the gap"


def test_pack_keeps_a_link_to_the_folder_itself(tmp_path: Path) -> None:
    """A link in `src_dir` back to `src_dir` itself doesn't leave it, so pack
    keeps it, as it always has.

    Mutation: don't count the folder itself as inside -> refused, red."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "data.csv").write_text("x\n")
    try:
        os.symlink(str(src), str(src / "self"), target_is_directory=True)
    except OSError as exc:  # Windows without the privilege to make links
        pytest.skip(f"can't make a link here: {exc}")
    TarGzArchiveOps().pack(src, tmp_path / "out.tar.gz")
    assert (tmp_path / "out.tar.gz").exists()


# --- a version folder ships only the outputs that rows name in it -------------

_PIN = "abc1234" + "0" * 25


def _shared_folder(
    tmp_path: Path, outputs: dict[str, str], *on_disk: str, sent: tuple[str, ...] = ()
) -> tuple[Path, Path]:
    """An enclave whose rows, `{output: artifact pin}`, name one version folder
    of acme, as outputs with the same bytes do; each of `on_disk` is a folder in
    it with one file. (The manifest, the version folder.)"""
    folder = tmp_path / "enclave" / "downloads" / "acme" / f"{_PIN[:7]}-2026-05-20"
    folder.mkdir(parents=True)
    for name in on_disk:
        (folder / name).mkdir(parents=True, exist_ok=True)
        (folder / name / "t.csv").write_text("same\n")
    m_path = tmp_path / "enclave" / "enclave_manifest.yaml"
    EnclaveManifest(
        enclave_name="test-enclave",
        downloaded=[
            DownloadedItem(
                repo="acme", output=output, contract_pin="c" * 40, artifact_pin=pin, fetch_strategy="dvc-import",
                downloaded_at=datetime(2026, 5, 20), local_path=f"downloads/acme/{folder.name}",
            )
            for output, pin in outputs.items()
        ],
        transferred=[
            TransferredItem(
                repo="acme", contract_pin="c" * 40, artifact_pin=pin, transfer_date=date(2026, 5, 19),
                transfer_id="transfer-2026-05-19-000000", local_path="/prior/acme",
            )
            for pin in sent
        ],
    ).save(m_path)
    return m_path, folder


def _link(link: Path, target: str | Path) -> None:
    try:
        link.symlink_to(Path(target), target_is_directory=(link.parent / target).is_dir())  # Path: Windows follows only its own separator
    except OSError as exc:  # Windows without the privilege to make links
        pytest.skip(f"can't make a link here: {exc}")


def _shipped(m_path: Path, *args: str) -> list[str]:
    """What `mintd enclave package` puts in acme's version folder: each file, and each link as `name -> target`."""
    archive = m_path.parent.parent / "t.tar.gz"
    assert cli.main(["enclave", "package", *args, "--manifest", str(m_path), "--output", str(archive)]) == 0
    with tarfile.open(archive) as tar:
        members = {m.name.removeprefix("./").removeprefix(f"acme/{_PIN[:7]}-2026-05-20/"): m for m in tar.getmembers()}
    own = {"_transfer_manifest.yaml", "_transfer_manifest.json", "README.md", "land.py"}
    return sorted(n + (" -> " + m.linkname.replace("\\", "/") if m.issym() else "")
                  for n, m in members.items() if not m.isdir() and n not in own)


@pytest.mark.parametrize("args", [[], ["acme"], ["--resend"], ["acme", "--resend"]],
                         ids=["all", "by name", "resend", "by name, resend"])
def test_package_ships_every_output_a_row_names_and_nothing_else(tmp_path: Path, args: list[str]) -> None:
    """o1 and o2 have the same bytes, so they share a version folder. It also
    holds o3, whose row `enclave remove` dropped, and a note and a folder put
    there by hand. The archive holds o1 and o2 whole, o1's own subfolder called
    o3 too, and nothing is deleted.

    Mutations: copy the folder whole; count only the row whose pin crosses;
    leave a name out at every depth; match the start of a name -> each all red."""
    m_path, folder = _shared_folder(
        tmp_path, {"data/o1": _PIN, "data/o2": _PIN}, "o1", "o1/o3", "o2", "o3", "o",
        sent=(_PIN,) if "--resend" in args else (),
    )
    (folder / "o1-notes.txt").write_text("by hand\n")

    assert _shipped(m_path, *args) == ["o1/o3/t.csv", "o1/t.csv", "o2/t.csv"]
    assert sorted(p.name for p in folder.iterdir()) == ["o", "o1", "o1-notes.txt", "o2", "o3"]


def test_a_row_already_sent_still_names_its_output(tmp_path: Path) -> None:
    """Rows that share a folder have the same bytes, so all of them have been
    sent or none has, unless two pins start with the same seven characters. Then
    a new row ships the folder with the sent row's output in it, as it always
    has: a row in the manifest never ships less for having been sent.

    Mutation: count only the rows being sent -> red."""
    m_path, _ = _shared_folder(
        tmp_path, {"data/o1": _PIN, "data/o2": _PIN[:7] + "f" * 25}, "o1", "o2", "o3", sent=(_PIN,))

    assert _shipped(m_path) == ["o1/t.csv", "o2/t.csv"]


def test_package_ships_the_entry_the_disk_finds_for_a_row_in_another_case(tmp_path: Path) -> None:
    """The row says `Out`. A disk that ignores case (macOS, Windows) lists it as
    `out`, the name of another output with the same bytes, and it ships as
    listed. A disk that doesn't (Linux) holds both, and only `Out` ships.

    Mutations: match only the names the folder lists -> red on macOS and
    Windows; ignore case on every disk -> red on Linux."""
    m_path, folder = _shared_folder(tmp_path, {"data/a/Out": _PIN}, "out", "Out", "o2")
    (listed,) = [p.name for p in folder.iterdir() if p.samefile(folder / "Out")]

    assert _shipped(m_path) == [f"{listed}/t.csv"]


@pytest.mark.parametrize("row_form, disk_form", [("NFC", "NFD"), ("NFD", "NFC")], ids=["row-nfc-disk-nfd", "row-nfd-disk-nfc"])
def test_package_ships_an_output_the_disk_lists_in_another_unicode_form(
    tmp_path: Path, row_form: str, disk_form: str
) -> None:
    """`café` with é as one character (NFC), or as e plus a combining accent
    (NFD): the row has one, the disk lists the other, and the output ships.

    Mutation: compare the names exactly -> both red where the disk keeps the two
    apart (Linux, Windows)."""
    row, disk = (unicodedata.normalize(form, "café") for form in (row_form, disk_form))
    m_path, folder = _shared_folder(tmp_path, {f"data/{row}": _PIN}, disk, "o2")
    assert disk in [p.name for p in folder.iterdir()] and row != disk  # or this test proves nothing

    assert [unicodedata.normalize("NFC", n) for n in _shipped(m_path)] == [unicodedata.normalize("NFC", "café/t.csv")]


def test_a_whole_repo_row_ships_all_its_folder_holds_and_stops_when_that_is_nothing(tmp_path: Path) -> None:
    """`--source-path .` names no output, so whatever its version folder holds is
    the row's own, under any name: pull lands it as `_staging`. Once the folder
    is empty, package stops, in pull's words, instead of recording it as sent,
    and the row is reported missing.

    Mutations: look for the row's name alone -> red; ship the folder whatever it
    holds -> red; report no row without a name -> red."""
    m_path, folder = _shared_folder(tmp_path, {".": _PIN}, "_staging/data/o1")
    assert _shipped(m_path) == ["_staging/data/o1/t.csv"]

    shutil.rmtree(folder / "_staging")
    assert [d.output for d in missing_downloads(manifest_path=m_path)] == ["."]
    with pytest.raises(MintdError, match="'.' is not one output of 'acme'"):
        enclave_package(manifest_path=m_path, output_dir=tmp_path / "out", resend=True)


@pytest.mark.parametrize("beside", ["a hard link", "a link", "a broken link"])
@pytest.mark.parametrize("row", ["o1.csv", "O1.csv"], ids=["listed as the row has it", "listed in another case"])
def test_package_ships_the_kept_file_under_its_own_name_alone(tmp_path: Path, row: str, beside: str) -> None:
    """Two single-file outputs with the same bytes are one file under two names
    when dvc links files out of its cache. o2.csv, whose row is gone, is such a
    second name for the kept file, or a link to it, or a broken link. The names
    tell them apart, also on a disk that ignores case (macOS, Windows) and lists
    the kept file as `o1.csv` where its row says `O1.csv`. Linux holds both.

    Mutations: ship every entry that is the same file as the row's -> `a hard
    link` and `a link` red; do so only for a row in another case -> both red
    there, on macOS and Windows; and compare an entry without asking whether it
    exists -> `a broken link` red there too."""
    m_path, folder = _shared_folder(tmp_path, {f"data/{row}": _PIN})
    for name in ("o1.csv", row):
        (folder / name).write_text("same\n")
    (listed,) = [p.name for p in folder.iterdir() if p.samefile(folder / row)]
    if beside == "a hard link":
        os.link(folder / row, folder / "o2.csv")
    else:
        _link(folder / "o2.csv", row if beside == "a link" else "nowhere.csv")

    assert _shipped(m_path) == [listed]


@pytest.mark.parametrize("output, left", [("data/o1", "a file for its version folder"), ("data/Out", "a broken link")])
def test_an_output_that_is_not_there_is_named_missing_and_stops_package(tmp_path: Path, output: str, left: str) -> None:
    """Where the output's version folder should be, there is a file; or all that is
    left of `Out` is a broken link, `out`. The missing report names the output
    and package stops: neither ends in a traceback or takes it for the output.

    Mutations: list whatever is at the version folder's path -> `a file` red;
    match the name in another case without asking the disk for the row's own ->
    `a broken link` red."""
    m_path, folder = _shared_folder(tmp_path, {output: _PIN})
    if left == "a broken link":
        _link(folder / "out", "nowhere")
    else:
        folder.rmdir()
        folder.write_text("not a folder\n")

    assert [d.output for d in missing_downloads(manifest_path=m_path)] == [output]
    with pytest.raises(InvalidTransferManifest, match="missing output"):
        enclave_package(manifest_path=m_path, output_dir=tmp_path / "out")


@pytest.mark.parametrize("target", ["../../other/v/t.csv", "../../other/v", "../gone", "..", "../..", "{outside}"],
                         ids=["another product's file", "its folder", "nothing", "acme", "downloads", "out of downloads"])
def test_package_leaves_a_link_no_row_names_wherever_it_leads(tmp_path: Path, target: str) -> None:
    """Beside o1 is a link that no row names, and it leads out of the version
    folder. It stays behind. `pack` asks only whether a link leaves the whole
    transfer, two levels up, so it would let all but the last one ship, and
    refuse the transfer for that one.

    Mutation: take a link that leads out of the folder along -> all red."""
    m_path, folder = _shared_folder(tmp_path, {"data/o1": _PIN}, "o1")
    other = folder.parent.parent / "other" / "v"
    other.mkdir(parents=True)
    for theirs in (other / "t.csv", tmp_path / "secret.csv"):
        theirs.write_text("not acme's\n")
    _link(folder / "latest", target.format(outside=tmp_path / "secret.csv"))

    assert _shipped(m_path) == ["o1/t.csv"]


def test_package_reads_a_linked_version_folder_and_ships_a_link_as_a_link(tmp_path: Path) -> None:
    """The version folder is itself a link, to a bigger disk, and is read
    through it. A link inside o1 crosses as a link, so `pack` sees where it
    leads. o2 and a link beside them that no row names stay behind.

    Mutations: follow the links; keep every link -> each red."""
    m_path, folder = _shared_folder(tmp_path, {"data/o1": _PIN}, "o1", "o2")
    folder.rename(tmp_path / "bigger disk")
    _link(folder, tmp_path / "bigger disk")
    _link(folder / "o1" / "latest.csv", "t.csv")
    _link(folder / "latest", "o1")

    assert _shipped(m_path) == ["o1/latest.csv -> t.csv", "o1/t.csv"]


@pytest.mark.parametrize("links", [{"o1": "o2"}, {"o1/a.csv": "../o2/t.csv"}, {"latest": "o2", "o1": "latest"}],
                         ids=["the output", "a file in it", "through another link"])
def test_package_stops_when_a_kept_output_is_a_link_to_what_stays_behind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], links: dict[str, str]
) -> None:
    """o1, or a file in it, is a link into o2, as a tool that finds duplicate
    files leaves it, and o2's row is gone. Without o2 the link would cross
    broken, so package says so, builds nothing and changes no row.

    Mutations: don't look -> all red; look at the output alone -> `a file in it`
    red."""
    m_path, folder = _shared_folder(tmp_path, {"data/o1": _PIN}, "o2", *(["o1"] if "o1" not in links else []))
    for link, target in links.items():
        _link(folder / link, target)
    before = m_path.read_bytes()

    assert cli.main(["enclave", "package", "--manifest", str(m_path)]) == 1

    err = " ".join(capsys.readouterr().err.split())
    link = "o1" if "o1" in links else "o1/a.csv"
    assert str(folder / link) in err and "no downloaded[] row names" in err and "mintd enclave pull --force" in err, err
    assert m_path.read_bytes() == before and not (m_path.parent / "transfers").exists()


def test_the_hint_for_an_empty_whole_repo_row_works(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older mintd's `enclave pull --force` recorded `--source-path .` over an
    empty folder. Package stops at that row, and once the hint's `enclave remove`
    has run, it ships the rest. The hint used to be a pull, which refuses the row.

    Mutation: name a missing output, as for any other row -> red."""
    m_path, folder = _shared_folder(tmp_path, {"data/o1": _PIN}, "o1")
    empty = folder.parent / "ddddddd-2026-05-20"
    empty.mkdir()
    manifest = EnclaveManifest.load(m_path)
    (o1,) = manifest.downloaded
    manifest.downloaded.append(o1.model_copy(
        update={"output": ".", "artifact_pin": "d" * 32, "local_path": f"downloads/acme/{empty.name}"}))
    manifest.approved_products += [
        ApprovedProduct(repo="acme", registry_entry="e", pin="c" * 40, source_path=path) for path in ("data/o1", ".")]
    manifest.save(m_path)
    before = m_path.read_bytes()

    assert cli.main(["enclave", "package", "--manifest", str(m_path)]) == 1

    err = " ".join(capsys.readouterr().err.split())
    assert "error: '.' is not one output of 'acme'" in err, err
    assert "mintd enclave remove acme --source-path '.'" in err and "--force" not in err, err
    assert m_path.read_bytes() == before and not (m_path.parent / "transfers").exists()

    enclave_remove(None, manifest_path=m_path, name="acme", source_path=".")  # type: ignore[arg-type]
    assert _shipped(m_path) == ["o1/t.csv"]


def test_package_ships_a_link_that_was_broken_already(tmp_path: Path) -> None:
    """Package stops for a link it would break, not for one that leads nowhere
    in downloads/ either, or to another product, which can land on its own.

    Mutations: stop for every broken link -> red; stop for one that leads to
    another product -> red."""
    m_path, folder = _shared_folder(tmp_path, {"data/o1": _PIN}, "o1", "o2")
    other = folder.parent.parent / "other" / "v"
    other.mkdir(parents=True)
    (other / "t.csv").write_text("other\n")
    _link(folder / "o1" / "gone.csv", "nowhere.csv")
    _link(folder / "o1" / "other.csv", "../../../other/v/t.csv")

    assert _shipped(m_path) == ["o1/gone.csv -> nowhere.csv", "o1/other.csv -> ../../../other/v/t.csv", "o1/t.csv"]
