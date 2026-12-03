"""Tests for the Pydantic Metadata model.

These tests pin the validation behavior — they're the spec for what
metadata.json is allowed to look like, what gets rejected, and how
the `Owner` annotation on each field is introspected.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError
import json
from mintd.model import Metadata, Owner, _unwrap_container, field_metadata


FIXTURES = Path(__file__).parent / "fixtures"


# ---------------------------------------------------------------------------
# Happy-path: minimal valid fixture parses
# ---------------------------------------------------------------------------

def test_minimal_fixture_parses():
    """The minimal-valid metadata.json under tests/fixtures parses cleanly.

    Acceptance:
      - Metadata.from_json_file returns a Metadata instance.
      - schema_version is "2.0".
      - project.type is one of the four literals.
      - data_products.primary + outputs are publish-valid (slice 32).
      - storage is None (optional).
    """
    m = Metadata.from_json_file(FIXTURES / "metadata_v2_minimal.json")

    assert isinstance(m, Metadata)
    assert m.schema_version == "2.0"
    assert m.project.type in {"data", "code", "project", "enclave"}
    # Slice 32: fixture now ships with a publish-valid data_products
    # block so test_check_clean_file_returns_empty keeps passing.
    assert m.data_products.primary == "data/final/"
    assert len(m.data_products.outputs) == 1
    assert m.data_products.outputs[0].path == "data/final/"
    assert m.storage is None


# ---------------------------------------------------------------------------
# Schema version rejection
# ---------------------------------------------------------------------------

def test_wrong_schema_version_rejected():
    """schema_version != '2.0' fails validation.

    Construct a dict with schema_version="1.1" (or anything else); call
    Metadata.model_validate(); assert ValidationError raised.
    """
    
    data=json.loads((FIXTURES / "metadata_v2_minimal.json").read_text(encoding="utf-8"))
    data["schema_version"] = "1.1"    
    with pytest.raises(ValidationError) as exc:
        Metadata.model_validate(data)
    
    errors = exc.value.errors()
    assert any(err["loc"] == ("schema_version",) for err in errors)

# ---------------------------------------------------------------------------
# Field annotation introspection
# ---------------------------------------------------------------------------

def test_field_metadata_returns_owner():
    """field_metadata(Metadata, 'project.created_at') returns Owner.MINTD —
    mintd sets it at scaffold time."""
    assert field_metadata(Metadata, "project.created_at") == Owner.MINTD


def test_field_metadata_traverses_nested():
    """field_metadata follows dotted paths through sub-models.

    e.g., field_metadata(Metadata, 'storage.dvc.remote_name') returns
    Owner.REGISTRY.
    """
    assert field_metadata(Metadata, "storage.dvc.remote_name") == Owner.REGISTRY


def test_field_metadata_user_owned_fields():
    """metadata.description and ownership.team are USER-owned — human edits."""
    assert field_metadata(Metadata, "metadata.description") == Owner.USER
    assert field_metadata(Metadata, "ownership.team") == Owner.USER


def test_field_metadata_pipeline_owned_fields():
    """The declared outputs are PIPELINE-owned: the producer declares them and
    check compares them with the pipeline."""
    assert field_metadata(Metadata, "data_products.primary") == Owner.PIPELINE
    assert field_metadata(Metadata, "data_products.outputs.path") == Owner.PIPELINE


def _owners(model: type[BaseModel], prefix: str = "") -> dict[str, Owner]:
    """Every field path under `model` (a list steps into its item model), with its own tag."""
    found = {}
    for name in model.model_fields:
        path = f"{prefix}{name}"
        found[path] = field_metadata(model, name)
        inner = _unwrap_container(model.model_fields[name].annotation)
        if isinstance(inner, type) and issubclass(inner, BaseModel):
            found |= _owners(inner, f"{path}.")
    return found


#: The leaves a catalog rebuild copies from the product: the USER and PIPELINE ones.
COPIED = {
    "metadata.description", "metadata.tags", "ownership.team", "ownership.maintainers", "status.state",
    "data_products.primary", "data_products.outputs.path", "data_products.outputs.description",
    "data_products.outputs.primary",
}
#: The registry's fields, each parent with every field beneath it, plus the publish stamps.
REGISTRY = {
    "project.name", "project.type", "project.full_name",
    "repository", "repository.github_url", "repository.default_branch", "repository.visibility",
    "repository.mirror", "repository.mirror.url", "repository.mirror.purpose",
    "access_control", "access_control.teams", "access_control.teams.name", "access_control.teams.permission",
    "storage", "storage.provider", "storage.bucket", "storage.prefix", "storage.endpoint", "storage.versioning",
    "storage.dvc", "storage.dvc.remote_name",
    "governance", "governance.classification", "governance.contract_info",
    "status.last_updated", "status.last_published_version", "data_products.outputs.last_published",
}


def test_each_field_owner_is_pinned():
    """A catalog rebuild copies only the product's own leaves and keeps the
    registry's. Re-tagging a field in either set, or adding a USER or PIPELINE
    field, fails here; a new MINTD field passes, since a rebuild never copies it.

    Mutations: tag a registry field (leaf or parent) USER, MINTD or PIPELINE,
    or tag a copied leaf REGISTRY -> red.
    """
    owners = _owners(Metadata)
    leaves = {p for p in owners if not any(q.startswith(f"{p}.") for q in owners)}
    assert {p for p in leaves if owners[p] in (Owner.USER, Owner.PIPELINE)} == COPIED
    assert {p for p, o in owners.items() if o == Owner.REGISTRY} == REGISTRY



# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

def test_data_products_outputs_default_empty():
    """A Metadata constructed without data_products has outputs=[].

    Code projects often have no published outputs; the model must accept
    this as the natural default, not require an explicit empty list.
    """
    data = json.loads((FIXTURES / "metadata_v2_minimal.json").read_text(encoding="utf-8"))
    del data["data_products"]

    m = Metadata.model_validate(data)

    assert m.data_products.outputs == []
    assert m.data_products.primary is None


@pytest.mark.parametrize("last_published, ok", [(None, True), ("", True), ("2026-11-24T00:00:00+00:00", True),
                                                ("null", False), ("three", False)])
def test_an_outputs_entry_may_leave_last_published_out(last_published, ok):
    """Nothing stamps it any more, so a producer writing the entry by hand
    leaves it out; the catalog entry still carries it, as "". A null or a
    non-string is still refused.

    Mutation: drop the `= ""` default -> the omitted case is red."""
    data = json.loads((FIXTURES / "metadata_v2_minimal.json").read_text(encoding="utf-8"))
    entry = {"path": "data/final/", "description": "d", "primary": True}
    if last_published is not None:
        entry["last_published"] = {"null": None, "three": 3}.get(last_published, last_published)
    data["data_products"] = {"primary": "data/final/", "outputs": [entry]}
    if not ok:
        with pytest.raises(ValidationError):
            Metadata.model_validate(data)
        return
    m = Metadata.model_validate(data)
    assert m.to_catalog_entry().model_dump(mode="json")["data_products"]["outputs"][0]["last_published"] == (
        last_published or "")


# ---------------------------------------------------------------------------
# Extra fields, literal enforcement, datetime coercion, all project types
# ---------------------------------------------------------------------------


def test_extra_fields_allowed_during_transition():
    """Metadata sets ConfigDict(extra='allow') — unknown top-level keys parse
    cleanly during the 1.1→2.0 transition.

    Slice 6 will tighten this to extra='forbid'; this test will need to flip
    then. Keeping it now pins the transition contract.
    """
    data = json.loads((FIXTURES / "metadata_v2_minimal.json").read_text(encoding="utf-8"))
    data["something_old"] = "from 1.1, not in the model yet"

    m = Metadata.model_validate(data)

    assert isinstance(m, Metadata)


@pytest.mark.xfail(strict=True, reason="scope boundary: catalog projection is unit 11")
def test_top_level_stray_does_not_reach_the_catalog_entry():
    """A key the user left at the top level is not only kept, it is published:
    `CatalogEntry` is extra='allow' and CATALOG_EXCLUDED_PATHS pops only
    schema_version and mint, so a private note lands in the shared catalog.

    issue28 fixes the nested half (publish no longer deletes those keys); this
    half is unit 11's. strict=True so the day it is fixed this fails loudly and
    gets un-xfailed rather than rotting.
    """
    data = json.loads((FIXTURES / "metadata_v2_minimal.json").read_text(encoding="utf-8"))
    data["grant_number"] = "R01-INTERNAL-ONLY"

    entry = Metadata.model_validate(data).to_catalog_entry()

    assert "grant_number" not in entry.model_dump()


def test_project_type_literal_rejects_unknown():
    """project.type is Literal['data','code','project','enclave'] — anything
    else fails validation with the error pinned to project.type."""
    data = json.loads((FIXTURES / "metadata_v2_minimal.json").read_text(encoding="utf-8"))
    data["project"]["type"] = "invalid"

    with pytest.raises(ValidationError) as exc:
        Metadata.model_validate(data)

    assert any(err["loc"] == ("project", "type") for err in exc.value.errors())


def test_datetime_parses_iso8601():
    """Pydantic auto-coerces ISO-8601 strings into datetime objects on fields
    typed as datetime. No custom validator needed."""
    m = Metadata.from_json_file(FIXTURES / "metadata_v2_minimal.json")

    assert isinstance(m.project.created_at, datetime)
    assert m.project.created_at.year == 2026
    assert m.project.created_at.month == 5
    assert m.project.created_at.day == 11


@pytest.mark.parametrize("project_type", ["data", "code", "project", "enclave"])
def test_all_project_types_have_same_shape(project_type: str):
    """The same Metadata model validates for every project.type literal.

    Slice 1's choice (single class, not a discriminated union) only holds if
    every type parses through the same fields. This test would fail the moment
    someone tried to gate a field behind a specific project.type.
    """
    data = json.loads((FIXTURES / "metadata_v2_minimal.json").read_text(encoding="utf-8"))
    data["project"]["type"] = project_type

    m = Metadata.model_validate(data)

    assert m.project.type == project_type
