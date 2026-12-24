import pytest
from pathlib import Path
from datetime import date
from pydantic import ValidationError
from mintd.enclave import ApprovedProduct, EnclaveManifest, InvalidEnclaveManifest, TransferredItem, AppendOnlyViolation
from mintd.data import ImportNotFound

FIXTURE = Path(__file__).parent / "fixtures" / "enclave_manifest_v2_minimal.yaml"

def test_load_minimal_manifest_round_trips():
    m = EnclaveManifest.load(FIXTURE)
    reloaded = EnclaveManifest.model_validate(m.model_dump(mode="json"))
    assert m == reloaded

def test_load_missing_file_raises_filenotfound(tmp_path):
    with pytest.raises(FileNotFoundError):
        EnclaveManifest.load(tmp_path / "missing.yaml")

def test_load_refuses_a_manifest_in_the_wrong_shape_by_name(tmp_path):
    p = tmp_path / "invalid.yaml"
    p.write_text("schema_version: 1.0\nenclave_name: x\n")
    with pytest.raises(InvalidEnclaveManifest, match="invalid.yaml"):
        EnclaveManifest.load(p)


def test_a_short_hex_pin_survives_save_then_load(tmp_path):
    """`save` writes a pin like `4171e80` bare. Read back as YAML 1.2 it is a
    number, which the manifest refuses; the manifest is read as it is written.

    Mutation: read the manifest with `_dvc_state.load12` -> this reddens.
    """
    m = EnclaveManifest(enclave_name="test", approved_products=[
        ApprovedProduct(repo="misc-geography", registry_entry="catalog/data/misc-geography.yaml", pin="4171e80")])
    p = tmp_path / "enclave_manifest.yaml"
    m.save(p)
    assert EnclaveManifest.load(p).approved_products[0].pin == "4171e80"

def test_save_creates_file_at_path(tmp_path):
    m = EnclaveManifest(enclave_name="test")
    p = tmp_path / "out.yaml"
    m.save(p)
    assert p.exists()
    assert EnclaveManifest.load(p).enclave_name == "test"

def test_save_missing_parent_dir_raises_filenotfound(tmp_path):
    with pytest.raises(FileNotFoundError):
        EnclaveManifest(enclave_name="test").save(tmp_path / "nonexistent" / "out.yaml")

def test_save_appends_transferred_entries_cleanly(tmp_path):
    m = EnclaveManifest.load(FIXTURE)
    new_m = m.model_copy(update={"transferred": [
        TransferredItem(repo="r", contract_pin="c", artifact_pin="a", transfer_date=date(2026, 5, 14), transfer_id="t1", local_path="lp")
    ]})
    new_m.save(tmp_path / "appended.yaml")
    reloaded = EnclaveManifest.load(tmp_path / "appended.yaml")
    assert len(reloaded.transferred) == 1

def test_save_modified_transferred_entry_raises_append_only_violation(tmp_path):
    m = EnclaveManifest.load(FIXTURE)
    m = m.model_copy(update={"transferred": [
        TransferredItem(repo="r", contract_pin="c", artifact_pin="a", transfer_date=date(2026, 5, 14), transfer_id="t1", local_path="lp")
    ]})
    m.save(tmp_path / "base.yaml")
    
    tampered = m.model_copy(update={"transferred": [
        TransferredItem(repo="r", contract_pin="MODIFIED", artifact_pin="a", transfer_date=date(2026, 5, 14), transfer_id="t1", local_path="lp")
    ]})
    with pytest.raises(AppendOnlyViolation) as exc:
        tampered.save(tmp_path / "base.yaml")
    assert exc.value.changed_indices == [0]

def test_save_removed_transferred_entry_raises_append_only_violation(tmp_path):
    m = EnclaveManifest.load(FIXTURE)
    m = m.model_copy(update={"transferred": [
        TransferredItem(repo="r1", contract_pin="c", artifact_pin="a", transfer_date=date(2026, 5, 14), transfer_id="t1", local_path="lp1"),
        TransferredItem(repo="r2", contract_pin="c", artifact_pin="a", transfer_date=date(2026, 5, 14), transfer_id="t2", local_path="lp2")
    ]})
    m.save(tmp_path / "base.yaml")
    
    tampered = m.model_copy(update={"transferred": [
        TransferredItem(repo="r1", contract_pin="c", artifact_pin="a", transfer_date=date(2026, 5, 14), transfer_id="t1", local_path="lp1")
    ]})
    with pytest.raises(AppendOnlyViolation) as exc:
        tampered.save(tmp_path / "base.yaml")
    assert exc.value.changed_indices == [1]

def test_save_modify_and_remove_reports_all_changed_indices(tmp_path):
    """Modify entry 0 *and* remove entry 2 → changed_indices == [0, 2].

    Pins the slice-8-retro P2 fix: the diff must enumerate both modifications
    in the overlap *and* tail removals, not stop at the first kind.
    """
    m = EnclaveManifest.load(FIXTURE)
    items = [
        TransferredItem(repo=f"r{i}", contract_pin="c", artifact_pin="a", transfer_date=date(2026, 5, 14), transfer_id=f"t{i}", local_path=f"lp{i}")
        for i in range(3)
    ]
    m = m.model_copy(update={"transferred": items})
    m.save(tmp_path / "base.yaml")

    tampered_first = items[0].model_copy(update={"contract_pin": "TAMPERED"})
    tampered = m.model_copy(update={"transferred": [tampered_first, items[1]]})
    with pytest.raises(AppendOnlyViolation) as exc:
        tampered.save(tmp_path / "base.yaml")
    assert exc.value.changed_indices == [0, 2]


def test_save_reordered_transferred_raises_append_only_violation(tmp_path):
    m = EnclaveManifest.load(FIXTURE)
    m = m.model_copy(update={"transferred": [
        TransferredItem(repo="r1", contract_pin="c", artifact_pin="a", transfer_date=date(2026, 5, 14), transfer_id="t1", local_path="lp1"),
        TransferredItem(repo="r2", contract_pin="c", artifact_pin="a", transfer_date=date(2026, 5, 14), transfer_id="t2", local_path="lp2")
    ]})
    m.save(tmp_path / "base.yaml")
    
    tampered = m.model_copy(update={"transferred": [
        TransferredItem(repo="r2", contract_pin="c", artifact_pin="a", transfer_date=date(2026, 5, 14), transfer_id="t2", local_path="lp2"),
        TransferredItem(repo="r1", contract_pin="c", artifact_pin="a", transfer_date=date(2026, 5, 14), transfer_id="t1", local_path="lp1")
    ]})
    with pytest.raises(AppendOnlyViolation) as exc:
        tampered.save(tmp_path / "base.yaml")
    assert exc.value.changed_indices == [0, 1]

def test_apply_pin_bump_returns_new_manifest_with_updated_pin():
    m = EnclaveManifest.load(FIXTURE)
    bumped = m.apply_pin_bump(repo="demo-map", new_pin="NEW_PIN")
    assert bumped.approved_products[0].pin == "NEW_PIN"
    assert m.approved_products[0].pin != "NEW_PIN"

def test_apply_pin_bump_unknown_repo_raises_import_not_found():
    m = EnclaveManifest.load(FIXTURE)
    with pytest.raises(ImportNotFound):
        m.apply_pin_bump(repo="unknown", new_pin="X")

def test_transferred_item_is_frozen():
    item = TransferredItem(repo="r", contract_pin="c", artifact_pin="a", transfer_date=date(2026, 5, 14), transfer_id="t1", local_path="lp")
    with pytest.raises(ValidationError):
        item.repo = "MODIFIED"


# --- P5: one producer, many subscriptions (issue33) -------------------------


def test_apply_pin_bump_moves_every_row_of_the_repo():
    """A repo can hold several subscriptions since P5, and D1 keeps them at one
    pin — so a first-match return would strand rows 2+ at the old pin."""
    from mintd.enclave import ApprovedProduct

    m = EnclaveManifest(enclave_name="e", approved_products=[
        ApprovedProduct(repo="a", registry_entry="e", pin="OLD", source_path="data/x"),
        ApprovedProduct(repo="a", registry_entry="e", pin="OLD", source_path="data/y"),
        ApprovedProduct(repo="b", registry_entry="e", pin="OLD"),
    ])

    bumped = m.apply_pin_bump(repo="a", new_pin="NEW")

    assert [ap.pin for ap in bumped.approved_products] == ["NEW", "NEW", "OLD"]


def test_subscription_label_distinguishes_all_from_primary():
    """`--all` and a bare primary both have source_path None; the render sites
    that paraphrased this used to show them identically."""
    from mintd.enclave import ApprovedProduct, subscription_label

    assert subscription_label(
        ApprovedProduct(repo="a", registry_entry="e", pin="p", source_path="data/x")
    ) == "data/x"
    assert subscription_label(
        ApprovedProduct(repo="a", registry_entry="e", pin="p", all=True)
    ) == "<all>"
    assert subscription_label(
        ApprovedProduct(repo="a", registry_entry="e", pin="p")
    ) == "<primary>"


def test_subscription_label_distinguishes_an_empty_source_path_from_primary():
    """`enclave_add`'s guard keys on the (repo, source_path, all) triple, so a
    row with source_path "" is a DIFFERENT subscription from a bare primary.
    Truthiness collapsed them, rendering two distinct rows identically."""
    from mintd.enclave import ApprovedProduct, subscription_label

    empty = ApprovedProduct(repo="a", registry_entry="e", pin="p", source_path="")
    bare = ApprovedProduct(repo="a", registry_entry="e", pin="p")
    assert subscription_label(empty) != subscription_label(bare)
