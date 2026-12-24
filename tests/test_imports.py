"""Tests for `DataDependency` + `scan_imports`."""

from __future__ import annotations

from pathlib import Path

import pytest

import yaml

from pydantic import ValidationError

from mintd.imports import DataDependency, NotAnImportError, scan_imports

FIXTURES = Path(__file__).parent / "fixtures" / "dvc_files"


def test_from_dvc_file_parses_standalone_import() -> None:
    dep = DataDependency.from_dvc_file(FIXTURES / "standalone_import.dvc")

    assert dep.kind == "dvc_file"
    assert dep.producer_repo == "https://github.com/example-org/demo-map"
    assert dep.contract_pin == "4f7c2a1abcd1234567890abcdef0123456789abc"
    assert dep.output_path == "outputs/core_rows/"
    assert dep.local_path == "core_rows"
    assert dep.artifact_md5 == "e8f3a2b1c4d5e6f7a8b9c0d1e2f3a4b5"
    assert dep.stage_name is None


def test_from_dvc_file_skips_non_import() -> None:
    with pytest.raises(NotAnImportError):
        DataDependency.from_dvc_file(FIXTURES / "dvc_add_only.dvc")


def test_from_dvc_lock_yields_per_repo_dep() -> None:
    lock_path = FIXTURES / "dvc.lock"
    import yaml

    lock = yaml.safe_load(lock_path.read_text(encoding="utf-8"))

    ingest_deps = DataDependency.from_dvc_lock_stage(
        "ingest_external", lock["stages"]["ingest_external"], lock_path
    )
    local_deps = DataDependency.from_dvc_lock_stage(
        "local_only", lock["stages"]["local_only"], lock_path
    )

    assert len(ingest_deps) == 1
    assert len(local_deps) == 0

    dep = ingest_deps[0]
    assert dep.kind == "dvc_lock_stage"
    assert dep.producer_repo == "https://github.com/example-org/provider-yy"
    assert dep.contract_pin == "aaaabbbbccccddddeeeeffff0011223344556677"
    assert dep.local_path == "data/imports/staging/"
    assert dep.output_path == ""
    assert dep.stage_name == "ingest_external"


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_scan_imports_walks_both_sources(tmp_path: Path) -> None:
    _write(
        tmp_path / "data" / "imports" / "alpha.dvc",
        (FIXTURES / "standalone_import.dvc").read_text(encoding="utf-8"),
    )
    _write(tmp_path / "dvc.lock", (FIXTURES / "dvc.lock").read_text(encoding="utf-8"))

    deps = scan_imports(tmp_path)

    assert len(deps) == 2
    kinds = {d.kind for d in deps}
    assert kinds == {"dvc_file", "dvc_lock_stage"}


def test_scan_imports_dedup_dvc_file_wins(tmp_path: Path) -> None:
    # `.dvc` file: demo-map, local_path "core_rows",
    # pin 4f7c2a1abcd1234567890abcdef0123456789abc.
    _write(
        tmp_path / "data" / "imports" / "core_rows.dvc",
        (FIXTURES / "standalone_import.dvc").read_text(encoding="utf-8"),
    )
    # dvc.lock stage referencing the same triple.
    _write(
        tmp_path / "dvc.lock",
        "schema: '2.0'\n"
        "stages:\n"
        "  ingest:\n"
        "    cmd: true\n"
        "    deps:\n"
        "      - path: core_rows\n"
        "        repo:\n"
        "          url: https://github.com/example-org/demo-map\n"
        "          rev_lock: 4f7c2a1abcd1234567890abcdef0123456789abc\n",
    )

    deps = scan_imports(tmp_path)

    assert len(deps) == 1
    assert deps[0].kind == "dvc_file"


def test_scan_imports_handles_missing_dvc_lock(tmp_path: Path) -> None:
    _write(
        tmp_path / "data" / "imports" / "alpha.dvc",
        (FIXTURES / "standalone_import.dvc").read_text(encoding="utf-8"),
    )

    deps = scan_imports(tmp_path)

    assert len(deps) == 1
    assert deps[0].kind == "dvc_file"


def test_scan_imports_handles_no_imports(tmp_path: Path) -> None:
    assert scan_imports(tmp_path) == []


def test_scan_imports_skips_dvc_add_files(tmp_path: Path) -> None:
    _write(
        tmp_path / "data" / "imports" / "produced.dvc",
        (FIXTURES / "dvc_add_only.dvc").read_text(encoding="utf-8"),
    )
    _write(
        tmp_path / "data" / "imports" / "real.dvc",
        (FIXTURES / "standalone_import.dvc").read_text(encoding="utf-8"),
    )

    deps = scan_imports(tmp_path)

    assert len(deps) == 1
    assert deps[0].kind == "dvc_file"


def test_data_dependency_is_frozen() -> None:
    dep = DataDependency.from_dvc_file(FIXTURES / "standalone_import.dvc")
    with pytest.raises(ValidationError):
        dep.producer_repo = "mutated"  # type: ignore[misc]


def test_two_imports_sharing_a_basename_are_both_kept(tmp_path: Path) -> None:
    """The mirrored layout (D-A) lets two imports of DIFFERENT producer paths
    land under one namespace sharing a local basename — `data/final/` and
    `archive/final/` both write `outs[0].path: final`. Keying dedup on
    `local_path` alone collapsed them, so one became invisible to `check`
    and could never be bumped.

    Mutation: merge `.dvc` files that share `(producer_repo, local_path,
    contract_pin)` -> this test sees one dep instead of two.
    """
    def _import_dvc(producer_path: str) -> str:
        return (
            "outs:\n"
            "  - md5: e8f3a2b1c4d5e6f7a8b9c0d1e2f3a4b5\n"
            "    size: 1\n"
            "    path: final\n"
            "deps:\n"
            f"  - path: {producer_path}\n"
            "    repo:\n"
            "      url: https://github.com/example-org/demo-map\n"
            "      rev: main\n"
            "      rev_lock: 4f7c2a1abcd1234567890abcdef0123456789abc\n"
        )

    ns = tmp_path / "data" / "imports" / "data_demo_map"
    _write(ns / "data" / "final.dvc", _import_dvc("data/final/"))
    _write(ns / "archive" / "final.dvc", _import_dvc("archive/final/"))

    deps = scan_imports(tmp_path)

    assert len(deps) == 2
    assert sorted(d.output_path for d in deps) == ["archive/final/", "data/final/"]


def test_two_stages_depending_on_one_import_are_one_import(tmp_path: Path) -> None:
    """Two pipeline stages that read one import record it twice in `dvc.lock`: one import, reported once.
    Mutation: keep every stage -> two deps, red."""
    dep = ("      - path: core_rows\n        repo:\n          url: https://github.com/example-org/demo-map\n"
           "          rev_lock: 4f7c2a1abcd1234567890abcdef0123456789abc\n")
    _write(tmp_path / "dvc.lock", "schema: '2.0'\nstages:\n"
           + "".join(f"  {stage}:\n    cmd: true\n    deps:\n{dep}" for stage in ("clean", "plot")))

    assert [d.stage_name for d in scan_imports(tmp_path)] == ["clean"]

def test_two_pointers_of_one_output_at_one_pin_are_both_kept(tmp_path: Path) -> None:
    """Two `.dvc` files in different folders that import one producer output at one pin: a product imported again
    under `--dest-root data/imports/copy`, or two catalog names for one repository. Merged, the one second in path
    order had no `check` finding, so `--bump` on it ended "no consumer finding". A `dvc.lock` stage recording the
    same import is still dropped.
    Mutations: merge `.dvc` files that share `(producer_repo, local_path, contract_pin)` -> one dep, red; keep the
    stage -> three, red."""
    text = (FIXTURES / "standalone_import.dvc").read_text(encoding="utf-8")
    copy = tmp_path / "data" / "imports" / "copy" / "data_demo-map" / "outputs" / "core_rows.dvc"
    default = tmp_path / "data" / "imports" / "data_demo-map" / "outputs" / "core_rows.dvc"
    _write(copy, text)
    _write(default, text)
    _write(
        tmp_path / "dvc.lock",
        "schema: '2.0'\nstages:\n  ingest:\n    cmd: true\n    deps:\n      - path: core_rows\n        repo:\n"
        "          url: https://github.com/example-org/demo-map\n"
        "          rev_lock: 4f7c2a1abcd1234567890abcdef0123456789abc\n",
    )

    assert [d.source for d in scan_imports(tmp_path)] == [copy, default]


@pytest.mark.parametrize(
    "repo_block",
    [
        {"url": "https://github.com/example-org/demo-map", "rev_lock": None},
        {"url": "https://github.com/example-org/demo-map"},
    ],
    ids=["null", "absent"],
)
def test_a_null_or_absent_rev_lock_reads_as_an_empty_pin(
    tmp_path: Path, repo_block: dict[str, str | None]
) -> None:
    """Both lanes, both spellings of "no pin at all".

    `rev_lock:` with nothing after it is what a hand-edit leaves behind, and
    deleting the key outright is the other half. Indexing `repo["rev_lock"]`
    turned each into a crash (pydantic `ValidationError` on the null, `KeyError`
    on the absent) out of `scan_imports`, which every caller -- `check`,
    `release`, `register`, `data list` -- takes unhandled. They read as
    an empty pin instead, which `check` already refuses with `pin_missing`.

    Mutation: drop the `isinstance` guard in `_pin` -> this test raises.
    """
    _write(
        tmp_path / "data" / "imports" / "core_rows.dvc",
        yaml.safe_dump(
            {
                "outs": [{"path": "core_rows"}],
                "deps": [{"path": "outputs/core_rows/", "repo": repo_block}],
            }
        ),
    )
    _write(
        tmp_path / "dvc.lock",
        yaml.safe_dump(
            {
                "schema": "2.0",
                "stages": {
                    "ingest": {
                        "cmd": "true",
                        "deps": [{"path": "staging/", "repo": repo_block}],
                    }
                },
            }
        ),
    )

    deps = scan_imports(tmp_path)

    assert [(d.kind, d.contract_pin) for d in deps] == [("dvc_file", ""), ("dvc_lock_stage", "")]


@pytest.mark.parametrize(
    ("written", "rev"),
    [("      rev: fix-ages\n", "fix-ages"), ("", ""), ("      rev:\n", ""), ("      rev: 2024\n", ""), ("      rev: [a]\n", ""),
     ("      rev: on\n", "on"), ("      rev: no\n", "no")],
    ids=["text", "absent", "null", "number", "list", "on", "no"],
)
def test_a_recorded_rev_is_read_as_text_or_as_none(tmp_path: Path, written: str, rev: str) -> None:
    """What `dvc import --rev` was given; a plain import records none. A hand-edited one that isn't text reads as
    none too, and never raises out of `scan_imports`.

    dvc writes a branch named `on` or `no` without quotes, which PyYAML reads as a boolean: it is still that branch.

    Mutations: read it with `repo.get("rev", "")` -> null, number and list raise; drop the boolean arm of `_rev` ->
    `on` and `no` read as none, and the bump leaves that branch without a word."""
    _write(
        tmp_path / "data" / "imports" / "core_rows.dvc",
        "outs:\n- path: core_rows\ndeps:\n- path: outputs/core_rows/\n  repo:\n"
        f"      url: https://github.com/example-org/demo-map\n{written}      rev_lock: {'a' * 40}\n",
    )

    assert [(d.rev, d.contract_pin) for d in scan_imports(tmp_path)] == [(rev, "a" * 40)]


@pytest.mark.parametrize(
    ("written", "yaml_reads_it_as"),
    [("4171780", 4171780), ("0123456", 42798)],
    ids=["decimal", "octal"],
)
def test_an_unquoted_numeric_rev_lock_is_refused_not_guessed(
    tmp_path: Path, written: str, yaml_reads_it_as: int
) -> None:
    """An unquoted all-digit pin reaches the parser as an `int`, and mintd
    refuses it in both lanes rather than guessing what the digits were.

    About one 7-hex short sha in 27 is all digits, so an unquoted
    `rev_lock: 4171780` is an ordinary hand-edit. Passing it straight to a
    `str` field raised a raw pydantic `ValidationError` out of `scan_imports`
    into every caller -- `check`, `release`, `register`, `data list`.

    `str()`-ing it looks like the obvious repair and is a trap: YAML 1.1
    resolves a leading-zero, all-0-to-7 value as OCTAL, so a user who shortens
    a pin to `0123456` hands mintd 42798 and the digits they typed are gone
    before this code runs. `str()` would mint `"42798"` -- a different pin,
    the right shape, no warning -- and `check` would then compare the import
    against the wrong revision and call it up to date. The two ids below are
    the same hand-edit; only one of them survives a round trip, and nothing at
    this layer can tell them apart.

    So both read as the empty pin `check` already refuses with `pin_missing`.
    The cost is that a hand-edited all-digit pin needs quotes; the gain is that
    a wrong pin can never be silent.

    Mutation: `contract_pin=str(value)` in `_pin` -> the octal case reads
    "42798" and this test fails.
    """
    # Raw YAML, unquoted, because the bytes on disk are the input: a
    # `safe_dump` of the equivalent dict would quote the value and hide
    # whether it ever reaches the parser as an int at all.
    assert yaml.safe_load(f"rev_lock: {written}")["rev_lock"] == yaml_reads_it_as

    _write(
        tmp_path / "data" / "imports" / "core_rows.dvc",
        "outs:\n"
        "- path: core_rows\n"
        "deps:\n"
        "- path: outputs/core_rows/\n"
        "  repo:\n"
        "    url: https://github.com/example-org/demo-map\n"
        f"    rev_lock: {written}\n",
    )
    _write(
        tmp_path / "dvc.lock",
        "schema: '2.0'\n"
        "stages:\n"
        "  ingest:\n"
        "    cmd: 'true'\n"
        "    deps:\n"
        "    - path: staging/\n"
        "      repo:\n"
        "        url: https://github.com/example-org/demo-map\n"
        f"        rev_lock: {written}\n",
    )

    assert [(d.kind, d.contract_pin) for d in scan_imports(tmp_path)] == [
        ("dvc_file", ""),
        ("dvc_lock_stage", ""),
    ]


def test_scan_imports_skips_a_pointer_gitignore_hides(tmp_path: Path) -> None:
    """dvc reads no pointer under a folder `.gitignore` excludes, so `check` and `data list` don't list it either.

    Mutation: put `rglob("*.dvc")` back in `scan_imports` -> the hidden import is listed."""
    from tests._harness.git import _git

    _git(["init", "-q", "-b", "main"], cwd=tmp_path)
    for name in ("seen", "hidden"):
        _write(
            tmp_path / "data" / "imports" / name / "final.dvc",
            "outs:\n- path: final\ndeps:\n- path: data/final/\n  repo:\n"
            f"      url: https://github.com/example-org/{name}\n      rev_lock: {'a' * 40}\n",
        )
    (tmp_path / ".gitignore").write_text("/data/imports/hidden/\n", encoding="utf-8")

    assert [d.source.parent.name for d in scan_imports(tmp_path)] == ["seen"]
