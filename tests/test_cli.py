"""Tests for ``mintd.cli``, the command-line entry point: parsing, the command handlers, output and exit codes.

All tests call ``cli.main(argv=[...])`` in-process and monkeypatch
the ``_resolve_*`` factories to inject fakes. One subprocess smoke test
(``test_python_m_mintd_version_smoke``) exercises packaging via
``python -m mintd``.
"""

from __future__ import annotations

import ast
import builtins
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mintd.model import FastPullResult
from tests._fakes.fast_sync_ops import _FakeFastSyncOps
from mintd import cli
from mintd.catalog import CatalogAlreadyExists, CatalogNotFound, InMemoryCatalogClient
from mintd.check import CheckFinding
from mintd._config import ConfigError
from mintd.data import BumpBlocked
from mintd.model import Metadata
from mintd._dvc_ops import DvcPullError
from mintd._registry_git_ops import GitOpError
from tests._dvc_fixtures import stage_dvc_project, stage_undeliverable_primary, write_pointer
from tests._enclave_fixtures import stage_enclave_manifest
from tests._http_fixtures import PAGE, answering  # noqa: F401
from tests._fakes.dvc_ops import _FakeDvcOps


def _with_default_remote(project: Path) -> None:
    """dvc pulls and pushes a project's own data only through its default remote, and refuses
    without one; every lab repo names one."""
    (project / ".dvc").mkdir(exist_ok=True)
    (project / ".dvc" / "config").write_text('[core]\n    remote = origin\n[remote "origin"]\n    url = s3://b/p\n')


FIXTURES = Path(__file__).parent / "fixtures"
ENCLAVE_FIXTURE = FIXTURES / "enclave_manifest_v2_minimal.yaml"
STANDALONE_DVC = FIXTURES / "dvc_files" / "standalone_import.dvc"
MINIMAL = FIXTURES / "metadata_v2_minimal.json"


def _stage_dvc_import(tmp_path: Path) -> None:
    (tmp_path / "data" / "imports").mkdir(parents=True, exist_ok=True)
    shutil.copy(STANDALONE_DVC, tmp_path / "data" / "imports" / "core_rows.dvc")

def _stage_tracked_out(tmp_path: Path, name: str = "a") -> None:
    """Make `tmp_path` a DVC project that tracks ONE out, so a pull-all has
    something to discover.

    `data pull` with no targets discovers `*.dvc` files and routes them
    through fast-sync; an empty project reaches neither fast-sync nor
    `dvc pull` and returns `pulled 0`. Before issue18 a bare `.dvc/` was
    enough for every pull test, because `data_pull`'s degraded branch issued
    one unconditional `dvc pull(targets=None)` -- the blanket pull this slice
    deleted. Tests that assert on `dvc_ops.pull_calls` now need a real
    pointer.
    """
    (tmp_path / ".dvc").mkdir(exist_ok=True)
    (tmp_path / f"{name}.dvc").write_text(
        "outs:\n  - md5: " + "a" * 32 + f"\n    size: 0\n    path: {name}\n",
        encoding="utf-8",
    )


@pytest.fixture
def patched_clients(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[InMemoryCatalogClient, _FakeDvcOps]:
    client = InMemoryCatalogClient()
    dvc_ops = _FakeDvcOps()
    # `mintd import` adds a product to the project it runs in and stops outside
    # one, so these tests run from a project folder (a `.dvc/` is what makes
    # one). A test that needs another folder changes into it itself.
    project = tmp_path_factory.mktemp("project")
    (project / ".dvc").mkdir()
    monkeypatch.chdir(project)
    # Always return defaults; avoid touching the real ~/.config/mintd/.
    monkeypatch.setattr(
        "mintd.cli.Config.load",
        classmethod(lambda cls, path=None: cls()),
    )
    monkeypatch.setattr(
        "mintd.cli._resolve_dvc_ops", lambda cfg, reporter=None, **_: dvc_ops
    )
    monkeypatch.setattr(
        "mintd.cli._resolve_catalog_client", lambda cfg, **_: client
    )
    # `fallback_all`: every target reaches `dvc pull`, which is the seam the
    # pull/clone tests below assert on. This fixture used to pin the resolver
    # to `None` and get that same `dvc pull` out of `data_pull`'s degraded
    # branch; issue18 deleted the branch, so the double supplies the route.
    monkeypatch.setattr(
        "mintd.cli._resolve_fast_sync_ops", lambda cfg, **_: _fallback_fast_sync()
    )
    return client, dvc_ops


def _fallback_fast_sync() -> _FakeFastSyncOps:
    fake = _FakeFastSyncOps()
    fake.fallback_all = True
    return fake


@pytest.fixture
def recording_reporter(monkeypatch: pytest.MonkeyPatch):
    """Inject a RecordingReporter as the CLI's reporter so presence
    assertions (status/update_status/error events) are deterministic."""
    from tests._fakes.reporter import RecordingReporter
    rep = RecordingReporter()
    monkeypatch.setattr("mintd.cli._build_reporter", lambda args: rep)
    return rep


def _git_repo(path: Path) -> None:
    """Commit everything in ``path``: `register` refuses a project
    outside git, or one with anything uncommitted."""
    from tests._harness.git import _git

    _git(["init", "-q", "-b", "main"], cwd=path)
    _git(["add", "-A"], cwd=path)
    _git(["commit", "-q", "-m", "project"], cwd=path)


def _register_demo_map(
    client: InMemoryCatalogClient,
    primary: str = "outputs/main.parquet",
    *,
    github_url: str = "https://github.com/example-org/demo-map",
) -> Metadata:
    data = json.loads(MINIMAL.read_text(encoding="utf-8"))
    data["project"]["name"] = "demo-map"
    data["project"]["full_name"] = "data_demo-map"
    data["repository"]["github_url"] = github_url
    data["data_products"]["primary"] = primary
    metadata = Metadata.model_validate(data)
    client.register(metadata)
    return metadata


def test_cli_data_pull_uses_fast_sync_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients
) -> None:
    _, dvc_ops = patched_clients
    fast_fake = _FakeFastSyncOps()
    fast_fake.result = FastPullResult(success=True, fallback_targets=[])
    monkeypatch.setattr("mintd.cli._resolve_fast_sync_ops", lambda cfg: fast_fake)
    # Slice-22: data pull now refuses to run outside a DVC project; create
    # the .dvc/ marker so the probe passes.
    (tmp_path / ".dvc").mkdir()
    _with_default_remote(tmp_path)
    rc = cli.main(["data", "pull", "data/raw.csv", "--path", str(tmp_path)])
    assert rc == 0
    assert len(fast_fake.calls) == 1
    assert fast_fake.calls[0].targets == ["data/raw.csv"]
    assert len(dvc_ops.checkout_calls) == 1
    assert dvc_ops.checkout_calls[0].targets == ["data/raw.csv"]
    assert dvc_ops.pull_calls == []


def test_cli_data_pull_dvc_error_exits_one(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    _with_default_remote(tmp_path)
    _, dvc_ops = patched_clients
    dvc_ops.pull_raises = DvcPullError("oops")
    _stage_tracked_out(tmp_path)
    rc = cli.main(["data", "pull", "--path", str(tmp_path)])
    assert rc == 1
    assert "oops" in capsys.readouterr().err


def test_cli_data_pull_wall_timeout_renders_sentence(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    """Slice D (pull-all audit, fix 5): a WallTimeoutExceeded escaping a
    handler renders as a full sentence with a config hint — never the bare
    seconds float."""
    _with_default_remote(tmp_path)
    from mintd._subprocess import WallTimeoutExceeded

    _, dvc_ops = patched_clients
    dvc_ops.pull_raises = WallTimeoutExceeded(30.0)
    _stage_tracked_out(tmp_path)
    rc = cli.main(["data", "pull", "--path", str(tmp_path)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "command exceeded wall timeout of 30.0s" in err
    assert "hint:" in err
    assert "config.yaml" in err
    # The float never appears on its own line (the old rendering).
    assert not any(line.strip() == "30.0" for line in err.splitlines())


def test_cli_data_pull_storage_key_error_names_target_and_retry(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    """Slice D (pull-all audit, fix 6): dvc's StorageKeyError tuple crash
    surfaces as `error: ... <target> ...` plus the targeted-retry hint, not
    the opaque `('data', 'final', ...)` tuple."""
    _with_default_remote(tmp_path)
    from mintd._dvc_ops import DvcStorageKeyError

    _, dvc_ops = patched_clients
    dvc_ops.pull_raises = DvcStorageKeyError(
        "dvc pull failed (exit 255): storage key error on "
        "'data/final/region_lookup/lookup_table.dta' (target data/final.dvc)"
        " — plain dvc cannot serve this version-aware output",
        target="data/final.dvc",
        hint="retry just this target: mintd data pull data/final.dvc",
    )
    _stage_tracked_out(tmp_path)
    rc = cli.main(["data", "pull", "--path", str(tmp_path)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "storage key error" in err
    assert "data/final.dvc" in err
    assert "hint:" in err
    assert "mintd data pull data/final.dvc" in err


def test_cli_data_pull_threads_dvc_args(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    """Repeated `--dvc-arg` tokens reach `dvc_ops.pull(extra_args=...)`.
    Duplicate `--jobs` (one mintd-typed, one in `--dvc-arg`) survives end-
    to-end as literal pass-through; mintd does not dedupe."""
    _, dvc_ops = patched_clients
    (tmp_path / ".dvc").mkdir()
    _with_default_remote(tmp_path)
    rc = cli.main([
        "data", "pull", "data/raw.csv",
        "--path", str(tmp_path),
        "--jobs", "4",
        "--dvc-arg=--verbose",
        "--dvc-arg=--jobs",
        "--dvc-arg=16",
    ])
    assert rc == 0
    assert len(dvc_ops.pull_calls) == 1
    call = dvc_ops.pull_calls[0]
    assert call.jobs == 4
    assert call.extra_args == ["--verbose", "--jobs", "16"]


@pytest.mark.parametrize(("dvc_args", "named"), [
    (["--force"], "--force"), (["-f"], "-f"), (["--fo"], "--fo"), (["-vf"], "-vf"),
    (["--verbose", "-Rf"], "-Rf"), (["-r", "-f"], "-f"), (["--allow-missing"], "--allow-missing"),
    (["--force=1"], "--force=1"),
    (["data/raw.csv"], "data/raw.csv"),
])
def test_cli_data_pull_refuses_a_dvc_arg_it_doesnt_list(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
    dvc_args: list[str],
    named: str,
) -> None:
    """dvc pull refuses to delete a changed file no cache holds, unless it has
    --force, which dvc also takes as --fo or inside -vf. So --dvc-arg passes only
    what pull lists, and the refusal names the first arg it doesn't.
    Mutations: drop the refusal -> every case red; take any arg after -r as its
    value -> `-r -f` red; let the `=` form through for any name -> `--force=1` red."""
    _, dvc_ops = patched_clients
    (tmp_path / ".dvc").mkdir()
    _with_default_remote(tmp_path)
    with pytest.raises(SystemExit) as exc:
        cli.main(["data", "pull", "--path", str(tmp_path), *(f"--dvc-arg={a}" for a in dvc_args)])
    assert exc.value.code == 64
    assert f"--dvc-arg={named} isn't passed to dvc pull" in capsys.readouterr().err
    assert dvc_ops.pull_calls == []


@pytest.mark.parametrize("dvc_args", [
    ["-v"], ["--verbose", "--jobs", "16"], ["-j", "4"], ["--jobs=4"], ["-r", "f"], ["--remote=f"],
])
def test_cli_data_pull_passes_the_dvc_args_it_lists(
    tmp_path: Path,
    patched_clients,
    dvc_args: list[str],
) -> None:
    """Mutation: drop the `--jobs=`/`--remote=` form -> those two cases red."""
    _, dvc_ops = patched_clients
    (tmp_path / ".dvc").mkdir()
    _with_default_remote(tmp_path)
    rc = cli.main(["data", "pull", "data/raw.csv", "--path", str(tmp_path), *(f"--dvc-arg={a}" for a in dvc_args)])
    assert rc == 0
    assert [c.extra_args for c in dvc_ops.pull_calls] == [dvc_args]


def test_cli_data_push_calls_data_push(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _with_default_remote(tmp_path)
    _, dvc_ops = patched_clients
    monkeypatch.chdir(tmp_path)  # `data push` commits from the cwd's project
    rc = cli.main(["data", "push"])
    assert rc == 0
    assert len(dvc_ops.push_calls) == 1


def test_cli_data_push_forwards_targets(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end regression for the reported bug: a positional target reaches
    the fake as `["data/x.dvc"]` instead of being silently dropped."""
    _with_default_remote(tmp_path)
    _, dvc_ops = patched_clients
    monkeypatch.chdir(tmp_path)  # `data push` commits from the cwd's project
    rc = cli.main(["data", "push", "data/x.dvc"])
    assert rc == 0
    assert dvc_ops.push_calls[0].targets == ["data/x.dvc"]


def test_cli_data_push_no_targets_is_none(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bare `data push` pins the `args.targets or None` conversion: no
    positionals means a full-repo push (targets is None)."""
    _with_default_remote(tmp_path)
    _, dvc_ops = patched_clients
    monkeypatch.chdir(tmp_path)  # `data push` commits from the cwd's project
    rc = cli.main(["data", "push"])
    assert rc == 0
    assert dvc_ops.push_calls[0].targets is None


def test_cli_data_add_prints_dvc_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    path = tmp_path / "raw.csv"
    path.write_text("data")
    rc = cli.main(["data", "add", str(path)])
    assert rc == 0
    assert "raw.csv.dvc" in capsys.readouterr().out


@pytest.mark.parametrize(("dvc_project", "run_from", "path", "hint"), [
    (True, "", "results/table.csv", ["results/ is committed with git, not DVC", "to commit it: git add results/table.csv"]),
    (True, "", "results/a b.csv", ["results/ is committed with git, not DVC", "to commit it: git add 'results/a b.csv'"]),
    (True, "results", "table.csv", ["results/ is committed with git, not DVC", "to commit it: git add table.csv"]),
    (True, "data", "../results/table.csv", ["results/ is committed with git, not DVC",
                                            "to commit it: git add ../results/table.csv"]),
    (True, "", "scratch/x.csv", ["git ignores this path's pointer, so DVC won't write it",
                             "put data under data/, where git keeps the pointers"]),
    (True, "", "scratch/results/x.csv", ["git ignores this path's pointer, so DVC won't write it",
                                         "put data under data/, where git keeps the pointers"]),
    (False, "", "raw/x.csv", ["check the path exists inside a DVC project; 'mintd init' scaffolds one"]),
], ids=["results", "results-a-name-with-a-space", "from-inside-results", "from-a-sibling-folder",
        "another-ignored-folder", "a-results-folder-inside-another-ignored-one", "outside-a-dvc-project"])
def test_data_add_that_dvc_refuses_says_why(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                            monkeypatch: pytest.MonkeyPatch, real_dvc, dvc_project: bool,
                                            run_from: str, path: str, hint: list[str]) -> None:
    """Real dvc won't write a pointer git ignores. Under results/, which the scaffold's .gitignore commits with git,
    the hint says so and gives the git command, from any folder of the project; under another ignored folder it
    says why and where data goes; outside a DVC project the hint is the generic one. Mutations: the generic hint
    for every failure; the results/ hint for any ignored path; results/ read from the current folder, not the
    project's root; results/ matched anywhere in the path; the path unquoted -> red."""
    from tests._harness.git import _git

    for key, value in real_dvc.env.items():
        monkeypatch.setenv(key, value)
    _git(["init", "-q", "-b", "main", str(tmp_path)])
    if dvc_project:
        real_dvc(["init", "-q"], cwd=tmp_path, check=True)
        scaffold = (Path(cli.__file__).parent / "files" / "gitignore.txt").read_text(encoding="utf-8")
        (tmp_path / ".gitignore").write_text(scaffold + "/scratch/\n", encoding="utf-8")
    here = tmp_path / run_from
    here.mkdir(exist_ok=True)
    (here / path).parent.mkdir(parents=True, exist_ok=True)
    (here / path).write_text("x\n", encoding="utf-8")
    monkeypatch.chdir(here)
    assert cli.main(["data", "add", path]) == 1
    err = capsys.readouterr().err
    assert [line.removeprefix("  hint: ") for line in err.splitlines() if line.startswith("  hint: ")] == hint


def test_cli_data_verify_dirty_exits_one(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    _, dvc_ops = patched_clients
    dvc_ops.status_result = {"a.csv": "dirty"}
    rc = cli.main(["data", "verify"])
    assert rc == 1
    assert "a.csv: dirty" in capsys.readouterr().out


def test_check_clean_project_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients
) -> None:
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    rc = cli.main(["check", str(tmp_path)])
    assert rc == 0


def test_check_missing_metadata_exits_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients
) -> None:
    rc = cli.main(["check", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 1
    assert "metadata.json" in out


def test_check_upgrades_renders_kind_prefix(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pins the slice-10 binding question: kind-driven prefix selection
    works without any message parsing."""
    drift = CheckFinding(
        severity="warning",
        section="consumer",
        message="upgrade available: producer now publishes 'X'",
        kind="drift",
    )
    monkeypatch.setattr(
        "mintd.cli.check_project", lambda *a, **kw: [drift]
    )
    rc = cli.main(["check", str(tmp_path), "--upgrades"])
    out = capsys.readouterr().out
    assert rc == 0  # no error-severity findings
    assert "↑" in out
    assert "upgrade available" in out


def test_check_json_flag_emits_one_line_per_finding(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    findings = [
        CheckFinding(severity="info", section="consumer", message="up to date", kind="up_to_date"),
        CheckFinding(severity="warning", section="consumer", message="x", kind="drift"),
    ]
    monkeypatch.setattr("mintd.cli.check_project", lambda *a, **kw: findings)
    rc = cli.main(["--json", "check", str(tmp_path)])
    out = capsys.readouterr().out.strip().splitlines()
    assert rc == 0
    assert len(out) == 2
    for line in out:
        record = json.loads(line)
        assert "kind" in record
        assert "severity" in record


# ---------------------------------------------------------------------------
# data import
# ---------------------------------------------------------------------------


def test_data_import_writes_dvc_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    client, dvc_ops = patched_clients
    _register_demo_map(client)
    rc = cli.main(
        [
            "data", "import", "demo-map",
            "--dest-root", str(tmp_path),
        ]
    )
    assert rc == 0
    assert len(dvc_ops.calls) == 1
    assert dvc_ops.calls[0].path == "outputs/main.parquet"


@pytest.mark.parametrize("argv", [
    ["import", "demo-map"],
    ["data", "import", "demo-map"],
    ["data", "import", "demo-map", "--bump"],
    ["import", "not-in-the-catalog"],
], ids=["import", "data-import", "bump", "unknown-name"])
def test_import_outside_a_project_stops_before_the_catalog_or_dvc(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients,
    monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    """Outside a project (no .dvc/ where it runs), import and --bump stop at
    once and say what to run instead. Before, the catalog was read and the
    import went on to dvc, whose 'not inside of a DVC repository' was what a
    user saw. The unknown name shows the catalog isn't read: its own error
    would name the catalog."""
    client, dvc_ops = patched_clients
    _register_demo_map(client)
    monkeypatch.chdir(tmp_path)  # no .dvc/ here
    rc = cli.main(argv)
    err = " ".join(capsys.readouterr().err.split())
    assert rc == 1
    assert dvc_ops.calls == []
    assert f"not inside a mintd project (no .dvc/ at {tmp_path.resolve()} or above)" in err
    assert f"mintd clone {argv[-1] if argv[-1] != '--bump' else 'demo-map'}" in err
    assert "mintd init" in err


@pytest.mark.parametrize("argv", [["import", "demo-map"], ["data", "import", "demo-map", "--bump"]],
                         ids=["import", "bump"])
def test_import_from_a_folder_inside_a_project_still_runs_there(
    capsys: pytest.CaptureFixture[str], patched_clients, monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    """Import and --bump run from any folder inside a project, as dvc does and
    as they did before the project check: the .dvc/ may be above. An import
    still lands under the folder it ran from."""
    client, dvc_ops = patched_clients
    _register_demo_map(client)
    sub = Path.cwd() / "analysis"  # patched_clients runs from a project folder
    sub.mkdir()
    monkeypatch.chdir(sub)
    rc = cli.main(argv)
    err = " ".join(capsys.readouterr().err.split())
    assert "not inside a mintd project" not in err
    if argv[0] != "import":
        # --bump got past the project check and looked for the import where it
        # was typed, as before; with nothing imported there it says so.
        assert rc == 1
        assert "'demo-map' not imported in ." in err
    else:
        assert rc == 0
        (call,) = dvc_ops.calls
        assert (Path.cwd() / call.cwd / call.dest).resolve().is_relative_to(sub.resolve() / "data" / "imports")


@pytest.mark.parametrize("verb", [["data", "pull"], ["cache", "ls"]], ids=["pull", "cache"])
def test_pull_and_cache_take_their_path_as_the_project_itself(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], verb: list[str],
) -> None:
    """Unlike import, pull and the cache verbs don't walk up: a --path one level
    below a project is refused, as before the shared check."""
    (tmp_path / ".dvc").mkdir()
    sub = tmp_path / "analysis"
    sub.mkdir()
    rc = cli.main([*verb, "--path", str(sub)])
    err = " ".join(capsys.readouterr().err.split())
    assert rc == 1
    assert f"not inside a mintd project (no .dvc/ at {sub.resolve()})" in err


def test_cli_data_import_threads_dvc_args(
    tmp_path: Path,
    patched_clients,
) -> None:
    """`--dvc-arg` lands on every recorded `dvc_ops.import_(extra_args=...)`
    call on the non-bump path."""
    client, dvc_ops = patched_clients
    _register_demo_map(client)
    rc = cli.main([
        "data", "import", "demo-map",
        "--dest-root", str(tmp_path),
        "--dvc-arg=--verbose",
    ])
    assert rc == 0
    assert len(dvc_ops.calls) == 1
    assert dvc_ops.calls[0].extra_args == ["--verbose"]


def test_data_import_repeated_path_imports_each(
    tmp_path: Path,
    patched_clients,
) -> None:
    """D-B: `--path` is repeatable — each lands as its own `dvc import`.
    Asserted on the dvc CALLS, not on `args.import_path`: a parser-only
    assertion green-lights a signature that mishandles a list."""
    client, dvc_ops = patched_clients
    _register_demo_map(client)
    rc = cli.main([
        "data", "import", "demo-map",
        "--dest-root", str(tmp_path),
        "--path", "outputs/a.csv",
        "--path", "outputs/b.csv",
    ])
    assert rc == 0
    assert [c.path for c in dvc_ops.calls] == ["outputs/a.csv", "outputs/b.csv"]


def test_data_import_plain_import_still_imports_the_primary(
    tmp_path: Path,
    patched_clients,
) -> None:
    """M8's falsifier: `--path`'s `default=[]` must become None before
    `_resolve_paths`, or a plain import loops zero times and exits 0 having
    written nothing."""
    client, dvc_ops = patched_clients
    _register_demo_map(client)
    rc = cli.main(["data", "import", "demo-map", "--dest-root", str(tmp_path)])
    assert rc == 0
    assert [c.path for c in dvc_ops.calls] == ["outputs/main.parquet"]


def test_data_import_all_with_no_outputs_exits_one(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    """`--all` against a producer whose tree DVC tracks nothing in imported 0
    files and exited 0 -- a CI gate on that exit code passes on an import that
    moved nothing. A producer before its first `mintd data add` is exactly this.
    Real git: `--all` reads the producer's tree at HEAD.
    """
    from tests._harness.git import _git

    client, dvc_ops = patched_clients
    producer = tmp_path / "producer"
    producer.mkdir()
    stage_dvc_project(producer)
    _git(["init", "-q", "-b", "main"], cwd=producer)
    _git(["add", "-A"], cwd=producer)
    _git(["commit", "-q", "-m", "producer"], cwd=producer)
    meta = json.loads((producer / "metadata.json").read_text(encoding="utf-8"))
    meta["repository"]["github_url"] = str(producer)
    client.register(Metadata.model_validate(meta))

    rc = cli.main(["data", "import", "test_project", "--all", "--dest-root", str(tmp_path / "imports")])

    assert rc == 1
    assert dvc_ops.calls == []
    assert "tracks nothing with DVC at HEAD" in " ".join(capsys.readouterr().err.split())


@pytest.mark.parametrize("pin", [False, True], ids=["head", "rev"])
def test_each_command_a_plain_import_hints_at_runs_in_that_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], patched_clients, pin: bool,
) -> None:
    """After a plain import, each command it prints, pasted as printed, exits 0: `--path` and
    `--all --force` in the same project, `clone --all` in a new folder (not hinted after `--rev`).
    Real git: `--rev` and `--all` read the producer's tree.
    Mutations: hint `--all` without `--force` -> it stops on the primary just imported; drop the user's
    `--rev` from the commands -> red."""
    import shlex

    from tests._harness.git import _git

    client, dvc_ops = patched_clients
    project = Path.cwd()
    producer = tmp_path / "producer"
    producer.mkdir()
    stage_dvc_project(producer, declared=("data/final/", "data/extra.csv", "data/more/"))
    for out in ("data/final", "data/extra.csv", "data/more", "data/raw"):
        folder = not out.endswith(".csv")
        write_pointer(producer, out, is_dir=folder, files={"part.csv": "v-1"} if folder else None)
    _git(["init", "-q", "-b", "main"], cwd=producer)
    _git(["add", "-A"], cwd=producer)
    _git(["commit", "-q", "-m", "producer"], cwd=producer)
    sha = _git(["rev-parse", "HEAD"], cwd=producer).strip()
    meta = json.loads((producer / "metadata.json").read_text(encoding="utf-8"))
    meta["repository"]["github_url"] = str(producer)
    client.register(Metadata.model_validate(meta))
    name = meta["project"]["name"]

    assert cli.main(["import", name, *(["--rev", sha] if pin else [])]) == 0
    hinted = [shlex.split(line[line.index(": mintd ") + 2:])
              for line in capsys.readouterr().err.splitlines() if ": mintd " in line]

    assert [words[1] for words in hinted] == ["import", "import"] + ([] if pin else ["clone"])
    for words in hinted:
        if words[1] == "clone":
            # clone builds its own dvc: the fake stands in at that constructor, as for import.
            monkeypatch.setattr("mintd.cli.SubprocessDvcOps", lambda *a, **kw: dvc_ops)
            (tmp_path / "fresh").mkdir()
            monkeypatch.chdir(tmp_path / "fresh")
        else:
            assert (words[words.index("--rev") + 1] == sha) if pin else "--rev" not in words
            monkeypatch.chdir(project)
        assert cli.main(words[1:]) == 0, (words, capsys.readouterr().err)


def test_data_import_jobs_reaches_the_dvc_argv(
    tmp_path: Path,
    patched_clients,
) -> None:
    """`--jobs` rides `extra_args` as `-j <n>` (no DvcOps protocol change)."""
    client, dvc_ops = patched_clients
    _register_demo_map(client)
    rc = cli.main([
        "data", "import", "demo-map",
        "--dest-root", str(tmp_path),
        "--dvc-arg=--verbose",
        "--jobs", "4",
    ])
    assert rc == 0
    assert dvc_ops.calls[0].extra_args == ["--verbose", "-j", "4"]


def test_data_import_forwards_the_dvc_argv_on_both_arms() -> None:
    """`dvc_args` is assembled ABOVE the `if args.bump:` branch, and was only
    ever passed on the plain one — so `--bump --jobs 8` exited 0, printed
    nothing, and ran at default parallelism. `--timeout` on the same arm always
    worked, which is what made the gap invisible.

    Read from the SOURCE rather than through a double: the only runtime path
    to `dvc_ops.import_` under `--bump` goes through `check_project`, and
    stubbing either that or `bump_import` would grow the internal-stub census
    `test_substrate_rules.py` pins shrink-only. `test_bump_forwards_extra_dvc_args`
    (tests/test_data.py) covers the plumbing below this seam.

    Mutation: drop `extra_dvc_args=` from either call -> this reddens.
    """
    tree = ast.parse(Path(cli.__file__).read_text(encoding="utf-8"))
    handler = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_handle_data_import"
    )
    forwarded = {
        node.func.id: {kw.arg for kw in node.keywords}
        for node in ast.walk(handler)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"bump_import", "import_product"}
    }

    assert set(forwarded) == {"bump_import", "import_product"}, forwarded
    for callee, kwargs in forwarded.items():
        assert "extra_dvc_args" in kwargs, f"{callee} drops the assembled dvc argv"


def test_data_import_bump_renders_the_stale_backup_refusal() -> None:
    """D14 makes `bump_import` raise `ImportDestinationExists` when a stale
    `.mintd-bump-backup` is sitting there. The `--bump` arm never caught it —
    it is raised on the plain-import arm, which has its own handler — so the
    refusal that exists to make the researcher LOOK at their last complete
    payload would have come out of `main()` as a traceback instead.

    Checked on the TYPE for the same reason as
    `test_data_import_forwards_the_dvc_argv_on_both_arms` read the source:
    the only runtime path to the raise under `--bump` goes through
    `check_project`, and stubbing that or `bump_import` would grow the
    internal-stub census `test_substrate_rules.py` pins shrink-only. A
    `MintdError` is rendered by `cli.main` from every verb, with its own hint.

    Mutation: make `StaleBackupExists` a plain exception, or drop its hint
    -> this reddens.
    """
    from mintd.data import StaleBackupExists
    from mintd.errors import MintdError

    assert issubclass(StaleBackupExists, MintdError), "the refusal leaves main() as a traceback"
    assert StaleBackupExists("x").hint == "nothing was deleted or overwritten"


def test_data_import_timeout_reaches_the_dvc_ops_factory(
    tmp_path: Path,
    patched_clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--timeout` overrides `timeouts.transfer` on the config the dvc-ops
    factory receives — the same `_timeouts_for` seam `data clone` uses."""
    _client, dvc_ops = patched_clients
    _register_demo_map(_client)
    seen: list[Any] = []

    def capturing(cfg: Any, reporter: Any = None, **_: Any) -> Any:
        seen.append(cfg)
        return dvc_ops

    monkeypatch.setattr("mintd.cli._resolve_dvc_ops", capturing)
    rc = cli.main([
        "data", "import", "demo-map",
        "--dest-root", str(tmp_path),
        "--timeout", "5",
    ])
    assert rc == 0
    assert seen[0].timeouts.transfer == 5


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "abc", "-0", "-0.0", "1e-400", "\u0665"],
                         ids=["-1", "nan", "inf", "abc", "-0", "-0.0", "underflow", "non-ascii-digit"])
@pytest.mark.parametrize("verb", [["data", "import", "x"], ["data", "clone", "x"]], ids=["import", "clone"])
def test_a_timeout_the_config_would_refuse_stops_while_the_flag_is_read(
    verb: list[str], value: str, capsys: pytest.CaptureFixture[str],
) -> None:
    """`timeouts.transfer` must be above 0 in the config, and finite; `--timeout` overrides it
    without that check, so `-1` reached every slow git or dvc call, which then timed out at
    once with a hint about the config. Now the flag refuses it as it is read, naming itself,
    by the config's own field: `-0` and `1e-400`, which read as 0, aren't the flag's 0.
    Mutations: `type=float` back on either command -> its cases red; check the value by hand
    (not below 0, finite) in place of the config's field -> `-0`, `-0.0`, the underflow and the
    non-ASCII digit red."""
    with pytest.raises(SystemExit) as exc:
        cli.main([*verb, "--timeout", value])
    assert exc.value.code == 64
    assert f"error: argument --timeout: '{value}' isn't a number of seconds: give one above 0, or 0 for no limit" in (
        capsys.readouterr().err)


@pytest.mark.parametrize("zero", ["0", "0.0"])
@pytest.mark.parametrize("verb", [["data", "import", "x"], ["data", "clone", "x"]], ids=["import", "clone"])
def test_a_timeout_of_0_still_lifts_the_limit(verb: list[str], zero: str) -> None:
    """`--timeout 0` means no limit: `_timeouts_for` unsets `timeouts.transfer`.
    Mutation: refuse 0 with the rest (drop the flag's own 0) -> red."""
    from mintd._config import Config

    args = cli._build_parser().parse_args([*verb, "--timeout", zero])
    assert cli._timeouts_for(Config(timeouts={"transfer": 60}), args.timeout).transfer is None


def test_data_import_and_clone_share_the_selector_flags() -> None:
    """Parser parity: `--path` (repeatable), `--jobs` and `--timeout` parse
    identically on `data import` and `data clone`. What each `--path` accepts
    differs: import takes any tracked path, clone only declared outputs."""
    parser = cli._build_parser()

    imp = parser.parse_args([
        "data", "import", "x", "--path", "a", "--path", "b",
        "--jobs", "3", "--timeout", "7",
    ])
    clone = parser.parse_args([
        "data", "clone", "x", "--path", "a", "--path", "b",
        "--jobs", "3", "--timeout", "7",
    ])

    assert imp.import_path == ["a", "b"]
    assert clone.paths == ["a", "b"]
    assert imp.jobs == clone.jobs == 3
    assert imp.timeout == clone.timeout == 7.0


# ---------------------------------------------------------------------------
# the front door: `mintd import` / `mintd clone` are `data import` / `data clone`
# ---------------------------------------------------------------------------

_SAME_UNDER_BOTH_SPELLINGS = [
    ("import", ["x"]),
    ("import", ["x", "--path", "a", "--path", "b", "--rev", "v1", "--force", "--dest-root", "d",
                "--jobs", "3", "--timeout", "7", "--dvc-arg=--verbose"]),
    ("import", ["x", "--all"]),
    ("import", ["x", "--bump", "--path", "a"]),
    ("clone", ["x"]),
    ("clone", ["x", "--dest", "d", "--rev", "v1", "--jobs", "3", "--timeout", "7"]),
    ("clone", ["x", "--path", "a", "--path", "b", "--dvc-arg=--verbose"]),
]


@pytest.mark.parametrize("verb, tail", _SAME_UNDER_BOTH_SPELLINGS)
def test_top_level_import_and_clone_parse_as_their_data_twins(verb: str, tail: list[str]) -> None:
    """Every flag, default and the handler are the same under both spellings,
    so the top-level verbs can't drift from `data import` / `data clone`."""
    parser = cli._build_parser()
    top = vars(parser.parse_args([verb, *tail]))
    data = vars(parser.parse_args(["data", verb, *tail]))
    for spelling_only in ("command", "data_command", "_parser"):
        top.pop(spelling_only, None)
        data.pop(spelling_only, None)
    assert top == data


def test_mintd_import_writes_the_same_files_as_mintd_data_import(
    tmp_path: Path, patched_clients,
) -> None:
    client, dvc_ops = patched_clients
    _register_demo_map(client)
    for spelling, root in ((["import"], tmp_path / "top"), (["data", "import"], tmp_path / "data")):
        root.mkdir()
        assert cli.main([*spelling, "demo-map", "--dest-root", str(root), "--path", "outputs/main.parquet"]) == 0
    top, data = dvc_ops.calls
    assert (top.path, top.rev, top.force, top.extra_args) == (data.path, data.rev, data.force, data.extra_args)
    files = {
        root: {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
        for root in (tmp_path / "top", tmp_path / "data")
    }
    assert files[tmp_path / "top"] and files[tmp_path / "top"] == files[tmp_path / "data"]


def test_mintd_help_lists_import_and_clone_with_what_each_brings() -> None:
    text = " ".join(cli._build_parser().format_help().split())
    assert "import Bring a product's primary output into this project, pinned (--path, --all for more)" in text
    assert ("clone Get a product's whole project in its own folder, with its primary output pulled "
            "(--all for everything)") in text


def test_data_import_bump_rejects_more_than_one_path(
    tmp_path: Path,
    patched_clients,
) -> None:
    """Silently bumping the first of several `--path`s is the last-writer-
    wins defect D-A killed; argparse misuse exits 64."""
    with pytest.raises(SystemExit) as exc:
        cli.main([
            "data", "import", "demo-map", "--bump",
            "--path", "a", "--path", "b",
        ])
    assert exc.value.code == 64


def test_data_import_unknown_name_exits_one(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    rc = cli.main(
        ["data", "import", "nope", "--dest-root", str(tmp_path)]
    )
    err = capsys.readouterr().err
    assert rc == 1
    assert "error:" in err


def test_data_import_bump_up_to_date_prints_message(
    tmp_path: Path,
    patched_clients,
    recording_reporter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mintd.data import BumpResult

    monkeypatch.setattr(
        "mintd.cli.bump_import",
        lambda *a, **kw: BumpResult(changed=False, old_pin="abc1234def", new_pin=None, dvc_path=None),
    )
    rc = cli.main(["data", "import", "demo-map", "--bump"])
    assert rc == 0
    msg = recording_reporter.events_of("success")[-1][1]
    assert "up to date" in msg
    assert "abc1234" in msg


def test_data_import_bump_drift_prints_path(
    tmp_path: Path,
    patched_clients,
    recording_reporter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mintd.data import BumpResult

    new_dvc = tmp_path / "new.parquet.dvc"
    monkeypatch.setattr(
        "mintd.cli.bump_import",
        lambda *a, **kw: BumpResult(
            changed=True, old_pin="old1234567", new_pin="new7654321", dvc_path=new_dvc
        ),
    )
    rc = cli.main(["data", "import", "demo-map", "--bump"])
    assert rc == 0
    msg = recording_reporter.events_of("success")[-1][1]
    assert "bumped" in msg
    assert "old1234" in msg
    assert "new7654" in msg


def test_bump_blocked_on_an_empty_pin_keeps_the_findings_own_hint(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An empty pin in the user's own manifest or `.dvc` is theirs to fix, not
    the producer's. Mutation: print the producer-side text regardless -> red."""
    finding = CheckFinding(
        severity="error", section="consumer", kind="pin_missing",
        message="approved product 'demo-map' has an empty pin",
        hint="set the pin for this row: `mintd enclave add demo-map --pin=<commit>`",
    )
    assert cli._render_bump_blocked(BumpBlocked("demo-map", finding)) == 1
    err = capsys.readouterr().err
    assert "hint: set the pin for this row" in err
    assert "producer's history" not in err


def test_data_import_bump_unreachable_exits_two_with_hint(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mintd.errors import unreachable_repo_hint

    # As check builds it: the finding carries the shared unreachable hint.
    finding = CheckFinding(
        severity="warning",
        section="consumer",
        message="producer unreachable: timeout",
        kind="unreachable",
        hint=unreachable_repo_hint("https://example.org/demo-map"),
    )

    def raises(*args: Any, **kwargs: Any) -> Any:
        raise BumpBlocked("demo-map", finding)

    monkeypatch.setattr("mintd.cli.bump_import", raises)
    rc = cli.main(["data", "import", "demo-map", "--bump"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "hint: could not reach the producer's repository https://example.org/demo-map" in err


def test_data_import_bump_pin_missing_exits_one(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finding = CheckFinding(
        severity="error",
        section="consumer",
        message="producer pin missing: abc1234 not found",
        kind="pin_missing",
    )

    def raises(*args: Any, **kwargs: Any) -> Any:
        raise BumpBlocked("demo-map", finding)

    monkeypatch.setattr("mintd.cli.bump_import", raises)
    rc = cli.main(["data", "import", "demo-map", "--bump"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "retry" not in err
    # Mutation: drop bump's pin_missing hint -> red.
    assert (
        "hint: the producer's history no longer has your pinned commit; "
        "ask the producer, or re-import at a commit that exists"
    ) in err


def test_bump_blocked_catalog_unresolved_prefers_the_findings_own_hint(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`catalog_unresolved` now covers a failed catalog *read* as well as a
    missing client, so the renderer's fixed "set registry_url" string would
    misdirect a user whose registry_url is already correct."""
    finding = CheckFinding(
        severity="error",
        section="consumer",
        message="cannot read the catalog to resolve producer URL for demo-map: fatal: unable to access",
        kind="catalog_unresolved",
        hint="check your network and `registry_url`; if both are fine, delete the local registry cache",
    )

    def raises(*args: Any, **kwargs: Any) -> Any:
        raise BumpBlocked("demo-map", finding)

    monkeypatch.setattr("mintd.cli.bump_import", raises)
    rc = cli.main(["data", "import", "demo-map", "--bump"])

    err = capsys.readouterr().err
    assert rc == 1
    assert "delete the local registry cache" in err
    assert "check that registry_url is set" not in err


def test_data_import_bump_with_rev_exits_64(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    """argparse misuse: --bump + --rev. Exit 64 per the spec."""
    with pytest.raises(SystemExit) as exc:
        cli.main(["data", "import", "demo-map", "--bump", "--rev", "abc123"])
    assert exc.value.code == 64


# ---------------------------------------------------------------------------
# enclave bump
# ---------------------------------------------------------------------------


def _an_enclave(manifest: Path) -> None:
    """The manifest an enclave project holds: the enclave verbs but `add` refuse to run without one."""
    from mintd.enclave import EnclaveManifest

    EnclaveManifest(enclave_name="e").save(manifest)


def test_enclave_bump_up_to_date_prints_message(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("mintd.cli.enclave_bump", lambda *a, **kw: None)
    _an_enclave(Path.cwd() / "enclave_manifest.yaml")
    rc = cli.main(["enclave", "bump", "demo-map"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "up to date" in out


def test_enclave_bump_drift_rewrites_manifest(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "enclave_manifest.yaml"
    monkeypatch.setattr("mintd.cli.enclave_bump", lambda *a, **kw: manifest)
    _an_enclave(manifest)
    rc = cli.main(["enclave", "bump", "demo-map", "--manifest", str(manifest)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "bumped:" in out


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------


def test_registry_register_prints_result(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    _git_repo(tmp_path)  # register needs the project committed
    rc = cli.main(["register", str(tmp_path)])
    captured = capsys.readouterr()
    out_combined = captured.out + captured.err  # Reporter writes to stderr
    assert rc == 0
    # Slice 30 polish: human-readable success line + PR URL when known.
    assert "Registration PR" in out_combined or "Registered" in out_combined


@pytest.mark.parametrize("refused_before_git", [True, False])
def test_a_gh_failed_register_keeps_its_own_hint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients, monkeypatch: pytest.MonkeyPatch,
    refused_before_git: bool,
) -> None:
    from mintd._registry_git_ops import GitHubAccessMissing

    client, _ = patched_clients
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    _git_repo(tmp_path)

    def refused(*args: Any, **kwargs: Any) -> None:
        if refused_before_git:
            raise GitHubAccessMissing("git@github.com:example-lab/registry", hint="THE GH FIX")
        raise GitOpError(["git", "push"], "remote: Repository not found.", hint="THE GH FIX")

    monkeypatch.setattr(client, "register", refused)
    assert cli.main(["register", str(tmp_path)]) == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "THE GH FIX" in err and "network access to the registry" not in err


def test_registry_sync_prints_count(
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    rc = cli.main(["registry", "sync"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "synced (0 entries)" in out


# ---------------------------------------------------------------------------
# Slice 36 — Pattern A/B/D
# ---------------------------------------------------------------------------


def _write_v1_metadata(tmp_path: Path) -> None:
    """Write a metadata.json with schema_version '1.1' to tmp_path."""
    (tmp_path / "metadata.json").write_text(
        json.dumps({"schema_version": "1.1", "project": {"name": "x"}}),
        encoding="utf-8",
    )


#: mintd 0.18.0, the last release that converts v1, run once from its release wheel.
MINTD_0_18 = ("uvx --python 3.13 --from https://github.com/Health-Care-Affordability-Lab/mintd/releases/download/"
              "v0.18.0/mintd-0.18.0-py3-none-any.whl mintd")


def test_cli_register_on_schema_1_names_the_last_release_that_migrates_it(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    """This mintd doesn't migrate schema 1.x: the hint names mintd 0.18.0, the last release that does, and the
    command that runs it once. Mutation: no hint for 1.x -> red."""
    _write_v1_metadata(tmp_path)
    rc = cli.main(["register", str(tmp_path)])
    err = capsys.readouterr().err
    assert rc == 1
    assert "is schema '1.1', expected '2.0'" in err
    assert "this mintd no longer migrates schema 1.x; mintd 0.18.0, the last release that does" in err
    assert f"{MINTD_0_18} update metadata" in err
    assert "Traceback" not in err


@pytest.mark.parametrize("schema", [1, "1"], ids=["number", "string"])
def test_cli_register_on_schema_1_with_no_minor_names_the_last_release_that_migrates_it(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
    schema: object,
) -> None:
    """A v1 metadata.json may give its schema as `1` or "1", with no minor version; 0.18.0 migrates those too.
    Mutation: hint only for a schema that starts with "1." -> red."""
    (tmp_path / "metadata.json").write_text(json.dumps({"schema_version": schema, "project": {"name": "x"}}),
                                            encoding="utf-8")
    rc = cli.main(["register", str(tmp_path)])
    err = capsys.readouterr().err
    assert rc == 1
    assert "is schema '1', expected '2.0'" in err
    assert f"{MINTD_0_18} update metadata" in err


def test_cli_register_on_schema_2_1_names_no_migration(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    """A schema that isn't 1.x gets no migration hint: `update metadata` refused "2.1" as already v2.
    Mutation: the 1.x hint for every schema -> red."""
    (tmp_path / "metadata.json").write_text(json.dumps({"schema_version": "2.1", "project": {"name": "x"}}),
                                            encoding="utf-8")
    rc = cli.main(["register", str(tmp_path)])
    err = capsys.readouterr().err
    assert rc == 1
    assert "is schema '2.1', expected '2.0'" in err
    assert "migrat" not in err and "hint" not in err


def test_cli_registry_register_v2_validation_error_renders_clean(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    (tmp_path / "metadata.json").write_text(
        json.dumps({"schema_version": "2.0", "project": {"name": "x"}}),
        encoding="utf-8",
    )
    rc = cli.main(["register", str(tmp_path)])
    err = capsys.readouterr().err
    assert rc == 1
    assert "field error" in err
    assert "mintd check" in err
    assert "Traceback" not in err


def test_cli_register_catalog_already_exists_says_the_catalog_job_keeps_it_current(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    """`register` on an already-registered project: exit 1, and the hint says the catalog job keeps the entry current."""
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    _git_repo(tmp_path)  # register needs the project committed
    client, _ = patched_clients

    def _raise(*a: Any, **kw: Any) -> None:
        raise CatalogAlreadyExists("already-here")

    monkeypatch.setattr(client, "register", _raise)
    monkeypatch.setattr("mintd.cli.check_project", lambda *a, **kw: [])

    rc = cli.main(["register", str(tmp_path)])
    err = capsys.readouterr().err
    assert rc == 1
    assert "the catalog job keeps an existing entry up to date" in err and "registry update" not in err


def test_cli_registry_register_blocks_on_check_project_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    """Pattern A's check gate: if check_project returns an error finding,
    register exits 1 and client.register is NEVER called. The project is a
    clean git repo, so the uncommitted-changes guard after check cannot be
    what stops it."""
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    _git_repo(tmp_path)
    client, _ = patched_clients
    err_finding = CheckFinding(
        severity="error",
        section="producer",
        message="storage.bucket is empty",
        kind="storage_bucket_empty",
        hint="set storage.bucket in metadata.json",
    )
    monkeypatch.setattr("mintd.cli.check_project", lambda *a, **kw: [err_finding])

    def must_not_call(*a: Any, **kw: Any) -> None:
        pytest.fail("client.register must not be called when check fails")

    monkeypatch.setattr(client, "register", must_not_call)

    rc = cli.main(["register", str(tmp_path)])
    captured = capsys.readouterr()
    assert rc == 1
    assert "storage.bucket is empty" in captured.out + captured.err


def test_cli_registry_register_passes_through_when_check_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    _git_repo(tmp_path)  # register needs the project committed
    monkeypatch.setattr("mintd.cli.check_project", lambda *a, **kw: [])
    rc = cli.main(["register", str(tmp_path)])
    assert rc == 0


def test_registry_status_no_name_works_without_registry_url(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`registry status` (no name) reads only the local pending file.
    It should NOT require `registry_url` to be configured."""
    # Use a real Config (no registry_url) and a tmp cache dir so the
    # pending file path resolves under tmp_path.
    cfg = cli.Config(cache_dir=tmp_path)
    monkeypatch.setattr(
        "mintd.cli.Config.load",
        classmethod(lambda cls, path=None: cfg),
    )

    def must_not_call(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("_resolve_catalog_client must not be called for nameless status")

    monkeypatch.setattr("mintd.cli._resolve_catalog_client", must_not_call)

    rc = cli.main(["registry", "status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "no pending registrations" in out


# ---------------------------------------------------------------------------
# Subprocess smoke (Decision #6 hybrid)
# ---------------------------------------------------------------------------


@pytest.fixture
def release_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A config whose cache already names the newest release, so a test of
    `--version` never reaches github.com or writes the developer's cache."""
    cfg, cache = tmp_path / "cfg", tmp_path / "cache"
    cfg.mkdir()
    cache.mkdir()
    (cfg / "config.yaml").write_text(f"cache_dir: {cache}\n")
    monkeypatch.setenv("MINTD_CONFIG_DIR", str(cfg))
    monkeypatch.delenv("MINTD_NO_UPDATE_CHECK", raising=False)  # the suite turns the lookup off
    monkeypatch.delenv("CI", raising=False)

    def seed(version: str, standing: str = "") -> Path:
        # Looked up just now for the version mintd reports now (patchable per test).
        (cache / "newest-release").write_text(f"{version}\n{cli.__version__}\n{standing}\n")
        return cfg

    return seed


def test_version_prints_only_the_version_on_stdout_and_a_newer_release_on_stderr(
    release_cache, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    monkeypatch.setattr(cli, "__version__", "1.0.0")  # a release, not this checkout's dev build
    release_cache("999.0.0")
    assert cli.main(["--version"]) == 0
    out, err = capsys.readouterr()
    assert out == "mintd 1.0.0\n"  # install.sh and scripts read this line
    where = ", in PowerShell" if os.name == "nt" else ""
    assert err == f"newest release: v999.0.0\n  update{where}: {cli._install_line()}\n"


@pytest.mark.parametrize("standing", ["pending", "unreleased", ""])
def test_a_prerelease_is_told_what_it_is_and_offered_no_downgrade(
    release_cache, capsys, monkeypatch: pytest.MonkeyPatch, standing: str,
) -> None:
    """Newer than the newest release and not withdrawn: the update line would install an older release.
    Mutation: add the update line for any install newer than the newest release -> red."""
    monkeypatch.setattr(cli, "__version__", "1.3.0")
    release_cache("1.2.3", standing)
    assert cli.main(["--version"]) == 0
    out, err = capsys.readouterr()
    assert out == "mintd 1.3.0\n" and err.startswith("mintd 1.3.0 ") and "\n  hint: " in err
    assert "update" not in err.replace("no update is offered", "")


def test_a_withdrawn_release_is_told_and_offered_the_way_back(release_cache, capsys, monkeypatch) -> None:
    """A rolled-back release: going back to the newest release is the fix."""
    monkeypatch.setattr(cli, "__version__", "1.3.0")
    release_cache("1.2.3", "withdrawn")
    assert cli.main(["--version"]) == 0
    where = ", in PowerShell" if os.name == "nt" else ""
    assert capsys.readouterr().err == (
        "mintd 1.3.0 was withdrawn; the newest release is v1.2.3\n  hint: go back to v1.2.3 with the update line below\n"
        f"  update{where}: {cli._install_line()}\n")


def test_a_dev_build_is_not_told_to_update(release_cache, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    """The newest release can be older than a dev build: the install line would downgrade it."""
    monkeypatch.setattr(cli, "__version__", "1.0.1.dev3+g0123abc")
    release_cache("1.0.0")
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr() == ("mintd 1.0.1.dev3+g0123abc\n", "newest release: v1.0.0\n")


@pytest.mark.skipif(os.name == "nt", reason="closes stderr with a POSIX shell")
def test_with_stderr_closed_stdout_is_still_one_line(release_cache) -> None:
    """With no stderr, rich would fall back to stdout, which scripts read."""
    from importlib.metadata import version as pkg_version

    release_cache("999.0.0")
    result = subprocess.run(
        ["bash", "-c", '"$0" -m mintd --version 2>&-', sys.executable],
        capture_output=True, text=True, timeout=15, env=dict(os.environ),
    )
    assert result.stdout == f"mintd {pkg_version('mintd')}\n"


@pytest.mark.skipif(os.name == "nt", reason="closes stderr with a POSIX shell")
@pytest.mark.parametrize("old", [["check", "--all", "--local"], ["check", "--staged"]], ids=["all", "staged"])
def test_with_stderr_closed_an_old_flag_s_warning_stays_off_stdout(tmp_path: Path, old: list[str]) -> None:
    """With no stderr, print would fall back to stdout and put the warning ahead of `--json`'s lines: it is
    dropped instead. Mutation: print whenever the flag is typed -> red."""
    result = subprocess.run(
        ["bash", "-c", '"$0" -m mintd --json "$@" 2>&-', sys.executable, *old, str(tmp_path)],
        capture_output=True, text=True, timeout=15, env={**os.environ, "MINTD_CONFIG_DIR": str(tmp_path / "cfg")},
    )
    lines = result.stdout.splitlines()
    assert lines and all(line.startswith("{") for line in lines) and "warning" not in result.stdout


def test_bare_mintd_prints_help_and_the_notice_but_a_bare_group_does_not(release_cache, capsys) -> None:
    release_cache("999.0.0")
    assert cli.main([]) == 0
    out, err = capsys.readouterr()
    assert "usage: mintd" in out and "newest release: v999.0.0" in err
    cli.main(["data"])
    assert "newest release" not in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--json"], ["--json", "--version"], ["-q", "--version"]])
def test_no_notice_under_json_or_quiet(release_cache, capsys, argv: list[str]) -> None:
    release_cache("999.0.0")
    assert cli.main(argv) == 0
    assert "newest release" not in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--json", "--version"], ["-q", "--version"]])
def test_no_lookup_under_json_or_quiet(release_cache, tmp_path: Path, argv: list[str]) -> None:
    release_cache("999.0.0")
    (tmp_path / "cache" / "newest-release").unlink()  # nothing cached: a lookup would write it
    assert cli.main(argv) == 0
    assert not (tmp_path / "cache" / "newest-release").exists()


@pytest.mark.parametrize("argv", [["--version"], []])
def test_version_and_bare_mintd_leave_no_log_handler(release_cache, argv: list[str]) -> None:
    """A handler left on the mintd logger keeps writing to the stderr it captured."""
    import logging

    release_cache("999.0.0")
    before = list(logging.getLogger("mintd").handlers)
    cli.main(argv)
    assert logging.getLogger("mintd").handlers == before


@pytest.mark.skipif(os.name == "nt", reason="chmod can't stop Windows entering a folder")
def test_version_still_exits_0_when_the_cache_folder_cannot_be_reached(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parent of the cache folder that can't be entered (a share the user
    can't open): no notice, and never a crash, since install.sh runs --version
    to check the install. Mutation: drop newest_release's OSError guard -> red."""
    if os.geteuid() == 0:
        pytest.skip("root enters a chmod 000 folder")
    locked, cfg = tmp_path / "locked", tmp_path / "cfg"
    locked.mkdir()
    cfg.mkdir()
    (cfg / "config.yaml").write_text(f"cache_dir: {locked / 'cache'}\n")
    monkeypatch.setenv("MINTD_CONFIG_DIR", str(cfg))
    monkeypatch.delenv("MINTD_NO_UPDATE_CHECK", raising=False)  # the lookup on, as for a user
    monkeypatch.delenv("CI", raising=False)
    locked.chmod(0)
    try:
        assert cli.main(["--version"]) == 0
    finally:
        locked.chmod(0o700)
    out = capsys.readouterr()
    assert out.out == f"mintd {cli.__version__}\n" and "newest release" not in out.err


def test_no_notice_on_the_newest_release(release_cache, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    # A checkout's own version is a dev build, never a release: pretend to be one.
    monkeypatch.setattr(cli, "__version__", "1.2.3")
    release_cache("1.2.3")
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr() == ("mintd 1.2.3\n", "")


@pytest.mark.parametrize(
    "config",
    [b"timeouts: 5\n", b"author: Jos\xe9\n", "author: x\n".encode("utf-16")],  # a bad value, Latin-1, UTF-16
)
def test_version_works_with_a_broken_config(release_cache, capsys, config: bytes) -> None:
    from mintd import __version__

    cfg = release_cache("999.0.0")
    (cfg / "config.yaml").write_bytes(config)
    assert cli.main(["--version"]) == 0
    out, err = capsys.readouterr()
    assert (out, err) == (f"mintd {__version__}\n", "")


def test_version_with_a_newer_config_key_warns_as_every_command_does(release_cache, capsys) -> None:
    """`--version` loads the config before a command's log bridge is up, so
    the unknown-key warning came out bare, without `warning: `.

    Mutation: no bridge around that load -> red."""
    from mintd import __version__, _config

    cfg = release_cache(__version__)
    (cfg / "config.yaml").write_text((cfg / "config.yaml").read_text(encoding="utf-8") + "endpoint_allowlist: []\n")
    _config._warn_once.cache_clear()
    assert cli.main(["--version"]) == 0
    out, err = capsys.readouterr()
    assert out == f"mintd {__version__}\n"
    assert err == "warning: ignoring config keys this mintd doesn't know: endpoint_allowlist (from another mintd version, or typos)\n"


def test_the_verbose_and_quiet_help_say_what_each_shows() -> None:
    """-v's help promised a -vvv trace level and -q's "errors only". -v shows
    debug lines; -q hides info lines and progress, and warnings, errors and
    results still show.

    Mutation: either old help text back -> red."""
    helps = {a.dest: a.help for a in cli._build_parser()._actions}
    assert helps["verbose"] == "Also show debug lines"
    assert helps["quiet"] == "Hide info lines and progress; warnings, errors and results still show"


def test_releases_version_argument_is_not_the_version_flag() -> None:
    """`--version` stores into `show_version`: release's positional `version`
    shares the namespace, and `mintd release 1.2.3` must still release."""
    args = cli._build_parser().parse_args(["release", "1.2.3"])
    assert (args.version, args.show_version, args._handler) == ("1.2.3", False, cli._handle_release)


@pytest.mark.parametrize(("argv", "verb", "names"), [
    (["publish"], "publish", "mintd release"),
    (["-v", "publish", "1.2.3", "--yes"], "publish", "mintd release"),
    (["registry", "register", "."], "registry register", "it is now mintd register [path]"),
    (["-q", "registry", "register"], "registry register", "it is now mintd register [path]"),
    (["update", "metadata"], "update metadata", f"mintd 0.18.0, the last release with it, migrates a schema 1.x "
                                                f"metadata.json once without installing it, run in the project's "
                                                f"folder: {MINTD_0_18} update metadata"),
    (["--json", "update", "metadata", ".", "--dry-run"], "update metadata", f"{MINTD_0_18} update metadata"),
])
def test_a_removed_verb_says_what_replaced_it_and_exits_64(
    argv: list[str], verb: str, names: str, capsys: pytest.CaptureFixture[str],
) -> None:
    """Every old spelling, flags and all, gets one line naming the replacement,
    not argparse's "invalid choice". Mutation: drop the intercept in `main` -> red."""
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 64
    err = capsys.readouterr().err
    assert err.startswith(f"mintd {verb} was removed;")
    assert names in err and "invalid choice" not in err


@pytest.mark.parametrize("argv", [["registry", "update", "."], ["--json", "registry", "update", "--dry-run"]])
def test_registry_update_warns_that_the_catalog_job_does_its_work_and_exits_0(
    argv: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    """The registry's catalog job updates an entry now, so an old script's `mintd registry update` warns, saying
    where the job went and that v0.21.0 stops taking it, and exits 0, not 64. `--json` doesn't hide the warning.
    Mutations: drop it from `_NO_LONGER_NEEDED` -> red; every removed verb a warning -> `publish` and
    `registry register` red above; the release left out -> red."""
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 0
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("warning: mintd registry update is no longer needed; the registry's catalog job updates")
    assert "a pull request to the registry" in err and err.count("\n") == 1
    assert err.endswith(". It stops working in v0.21.0\n")


def test_retired_reads_only_the_leading_words() -> None:
    """The verb is the first one or two words that aren't flags: a product or a
    path named like a removed verb is not one, and a bare `update` is not `update metadata`."""
    line, code = cli._retired(["--no-color", "registry", "update"]) or ("", None)
    assert line.startswith("warning: mintd registry update is no longer needed;") and code == 0
    for argv in (["registry", "status", "publish"], ["data", "push", "publish"], ["update"],
                 ["release"], []):
        assert cli._retired(argv) is None, argv


def test_no_text_in_mintd_names_a_removed_verb() -> None:
    """A hint or message naming a removed verb sends the user to an error. The
    intercept builds its lines from `_RETIRED`'s words, so nothing spells them.
    Mutation: put `'mintd registry update'` back in clone's stale-declaration hint -> red."""
    removed = re.compile(r"registry (update|register)\b|mintd publish\b")
    found = [f"{path.name}:{n}" for path in sorted(Path("src/mintd").rglob("*"))
             if path.is_file() and path.suffix in {".py", ".j2", ".md", ".txt"}
             for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if removed.search(line)]
    assert found == []


def test_python_m_mintd_version_smoke(release_cache) -> None:
    """End-to-end check that `python -m mintd --version` works via
    __main__.py and the installed package surface, and that the CLI
    derives its version from installed metadata (single source of truth)."""
    import os
    from importlib.metadata import version as pkg_version

    release_cache(pkg_version("mintd"))  # MINTD_CONFIG_DIR, so no lookup
    result = subprocess.run(
        [sys.executable, "-m", "mintd", "--version"],
        capture_output=True,
        text=True,
        timeout=15,
        env=os.environ.copy(),
    )
    assert result.stderr == ""
    assert result.returncode == 0
    out = result.stdout.strip()
    assert out.startswith("mintd ")
    reported = out.removeprefix("mintd ").strip()
    assert reported  # non-empty
    assert reported == pkg_version("mintd")  # CLI derives from installed metadata

def test_data_list_catalog_empty(patched_clients, capsys):
    cli.main(["data", "list"])
    out, _ = capsys.readouterr()
    assert "no entries" in out

def test_data_list_catalog_populated(patched_clients, capsys):
    client, _ = patched_clients
    _register_demo_map(client)
    
    # Register second
    data = json.loads(MINIMAL.read_text(encoding="utf-8"))
    data["project"]["name"] = "other-project"
    data["project"]["full_name"] = "data_other-project"
    data["repository"]["github_url"] = "https://github.com/example-org/other-project"
    data["metadata"]["description"] = "other description"
    client.register(Metadata.model_validate(data))
    
    cli.main(["data", "list"])
    out, _ = capsys.readouterr()
    assert "demo-map" in out
    assert "other-project" in out

def test_data_list_imported_empty(patched_clients, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cli.main(["data", "list", "--imported"])
    out, _ = capsys.readouterr()
    assert "no imports" in out

def test_data_list_imported_populated(patched_clients, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _stage_dvc_import(tmp_path)
    cli.main(["data", "list", "--imported"])
    out, _ = capsys.readouterr()
    assert "demo-map" in out
    assert "4f7c2a1" in out

def test_data_list_imported_names_each_import_and_where_it_landed(patched_clients, capsys, tmp_path, monkeypatch):
    """After `mintd data import demo-map`, `data list --imported` leads with the name typed, then the pin and the
    folder that landed, and `--json` carries both. Mutation: list the pointer's own `outs` path (`final`) -> red."""
    client, _ = patched_clients
    _register_demo_map(client, primary="data/final/")
    (tmp_path / ".dvc").mkdir()
    monkeypatch.chdir(tmp_path)
    assert cli.main(["data", "import", "demo-map"]) == 0
    capsys.readouterr()
    landed = Path("data/imports/data_demo-map/data/final")
    cli.main(["data", "list", "--imported"])
    assert capsys.readouterr().out.strip() == f"demo-map @ fake0pi → {landed}/"
    cli.main(["--json", "data", "list", "--imported"])
    [entry] = json.loads(capsys.readouterr().out)
    assert (entry["name"], entry["landed"]) == ("demo-map", str(landed))


@pytest.mark.parametrize(("pointer", "url", "name"), [
    ("data/imports/data_demo-map/data/final.dvc", "https://github.com/example-org/demo-map", "demo-map"),
    ("data/imports/prj_atlas/out.csv.dvc", "https://github.com/example-org/atlas", "atlas"),
    ("data/imports/demo_map/data/final.dvc", "https://github.com/example-org/demo-map", "demo_map"),
    ("data/imports/core_rows.dvc", "https://github.com/example-org/other-src.git/", "other-src"),
    ("dvc.lock", "https://github.com/example-org/other-src", "other-src"),
    ("dvc.lock", "https://github.com/example-org/data_demo-map", "demo-map"),
    ("data/imports/core_rows.dvc", "git@github.com:data_demo-map.git", "demo-map"),
    ("data/imports/deep/data_demo-map/data/final.dvc", "https://github.com/example-org/data_map-src", "map-src"),
], ids=["a-data-product", "a-project", "a-folder-with-no-type-prefix", "a-pointer-outside-any-folder",
        "a-pipeline-stage", "a-repository-with-a-type-prefix", "an-ssh-url-with-no-slash",
        "a-dest-root-inside-data-imports"])
def test_an_import_is_named_for_its_folder_under_data_imports_or_else_its_repository(
        pointer: str, url: str, name: str) -> None:
    """Import puts each product in a folder of its own under `data/imports/`, named `data_<name>` (`prj_<name>`
    for a project), so the name comes from there, less that prefix. A pointer in no such folder, a pipeline
    stage's import, or a folder with no prefix holding one that has (`--dest-root data/imports/deep`), is named
    for its producer's repository, less the same prefix. Mutations: keep the prefix, on the folder or on the
    repository; take the folder of a pointer directly under `data/imports/`; keep `.git`; split the URL only at
    `/`; take a prefix-less folder above a prefixed one; take the first prefixed folder however deep -> red."""
    from mintd.cli import _import_name
    from mintd.imports import DataDependency

    dep = DataDependency(source=Path(pointer), kind="dvc_lock_stage" if pointer == "dvc.lock" else "dvc_file",
                         producer_repo=url, contract_pin="4f7c2a1", output_path="",
                         local_path="data/raw/x.csv" if pointer == "dvc.lock" else Path(pointer).stem)
    assert _import_name(dep) == name


def test_data_list_imported_with_type_exits_64(patched_clients, capsys):
    # Slice 25: handler now uses reporter.error + return 2 (architectural
    # consistency) instead of argparse's SystemExit(64) for arg-combo errors.
    rc = cli.main(["data", "list", "--imported", "--type", "data"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "--imported" in err and "--type" in err


# Slice 22: data list grouped + truncated + --json -------------------------


def _register_with_type(client, name: str, ptype: str, description: str) -> None:
    data = json.loads(MINIMAL.read_text(encoding="utf-8"))
    data["project"]["name"] = name
    data["project"]["type"] = ptype
    data["project"]["full_name"] = f"{ptype}_{name}"
    data["repository"]["github_url"] = f"https://github.com/example-org/{name}"
    data["metadata"]["description"] = description
    client.register(Metadata.model_validate(data))


def test_cli_data_list_groups_by_type(patched_clients, capsys):
    client, _ = patched_clients
    _register_with_type(client, "alpha", "data", "Alpha description")
    _register_with_type(client, "tooling", "code", "Code utility")
    cli.main(["data", "list"])
    out, _ = capsys.readouterr()
    assert "data (1)" in out
    assert "code (1)" in out
    assert "alpha" in out
    assert "tooling" in out


def test_cli_data_list_canonical_order_data_before_code(patched_clients, capsys):
    """Pin the canonical type order (data, code, project, enclave). A
    refactor that switched to alphabetical sort would put `code` first."""
    client, _ = patched_clients
    _register_with_type(client, "alpha", "data", "Alpha")
    _register_with_type(client, "tooling", "code", "Code utility")
    cli.main(["data", "list"])
    out, _ = capsys.readouterr()
    assert out.index("data (1)") < out.index("code (1)")


def test_cli_data_list_no_description_placeholder(patched_clients, capsys):
    """Entries with an empty description render the `(no description)`
    placeholder, not an empty cell."""
    client, _ = patched_clients
    _register_with_type(client, "empty-desc", "data", "")
    cli.main(["data", "list"])
    out = capsys.readouterr().out
    assert "(no description)" in out


def test_cli_data_list_custom_width_truncates(patched_clients, capsys):
    """`--width N` overrides the default 80-char truncation threshold."""
    client, _ = patched_clients
    desc = "X" * 60
    _register_with_type(client, "wide", "data", desc)
    cli.main(["data", "list", "--width", "20"])
    out = capsys.readouterr().out
    assert "..." in out
    # 20-char limit means description column is well shorter than 60.
    rendered_line = next(line for line in out.splitlines() if "wide" in line)
    desc_part = rendered_line.split("wide", 1)[1].strip()
    assert len(desc_part) <= 25  # 20 chars + "..." margin


def test_cli_data_list_truncates_long_descriptions(patched_clients, capsys):
    client, _ = patched_clients
    long_desc = "X" * 500
    _register_with_type(client, "wide", "data", long_desc)
    cli.main(["data", "list"])
    out, _ = capsys.readouterr()
    assert "..." in out
    assert long_desc not in out


def test_cli_data_list_detailed_skips_truncation(patched_clients, capsys):
    client, _ = patched_clients
    long_desc = "Y" * 500
    _register_with_type(client, "wide", "data", long_desc)
    cli.main(["data", "list", "--detailed"])
    out, _ = capsys.readouterr()
    assert long_desc in out


def test_cli_data_list_json_emits_structured_output(patched_clients, capsys):
    client, _ = patched_clients
    _register_with_type(client, "alpha", "data", "Alpha desc")
    _register_with_type(client, "tooling", "code", "Code util")
    cli.main(["--json", "data", "list"])
    out, _ = capsys.readouterr()
    payload = json.loads(out)
    assert isinstance(payload, list)
    assert all({"name", "project_type", "description"} <= set(e) for e in payload)
    # Sorted by (project_type, name); code < data alphabetically.
    assert [e["name"] for e in payload] == ["tooling", "alpha"]


def test_cli_data_list_json_does_not_truncate(patched_clients, capsys):
    client, _ = patched_clients
    long_desc = "Z" * 500
    _register_with_type(client, "wide", "data", long_desc)
    cli.main(["--json", "data", "list"])
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["description"] == long_desc


# Slice 22: data pull friendly DVC-repo probe ------------------------------


def test_cli_data_pull_no_dvc_project_friendly_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients
) -> None:
    rc = cli.main(["data", "pull", "dol-form5500", "--path", str(tmp_path)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "not inside a mintd project" in err
    assert "mintd clone" in err
    assert "dol-form5500" in err
    assert str(tmp_path.resolve()) in err


def test_cli_data_pull_in_dvc_project_proceeds(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    (tmp_path / ".dvc").mkdir()
    monkeypatch.setattr(
        "mintd.cli._resolve_fast_sync_ops", lambda cfg, **_: _fallback_fast_sync()
    )
    rc = cli.main(["data", "pull", "--path", str(tmp_path)])
    assert rc == 0
    err = capsys.readouterr().err
    assert "not inside a mintd project" not in err


# issue18: a boto3-less install fails loudly instead of fabricating counts ----


@pytest.mark.parametrize("json_flag", [[], ["--json"]])
@pytest.mark.parametrize("verb", ["pull", "clone"])
def test_data_pull_and_clone_exit_2_when_boto3_is_missing(
    verb: str,
    json_flag: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    """`_resolve_fast_sync_ops` returning None means boto3 is not importable,
    which means the install is broken (boto3 is a required dependency). Both
    verbs stop with exit 2 and a message naming the reinstall -- in `--json`
    mode too, because `reporter.error` writes to stderr regardless of mode
    while `reporter.warn` is suppressed.

    Before issue18 every one of these four cases exited **0**: `data pull`
    printed `warning: fast-sync unavailable` and then `pulled 0 file(s)` for a
    pull that had fetched a file, and under `--json` the warning vanished
    entirely -- empty stderr, no `errors` key, exit 0.

    Mutation: drop `exit_code=2` from `_require_fast_sync_ops`'s raise -> all
    four cases exit 1. Observed while
    writing this: with the gate removed and the degraded branch already gone,
    `data pull` exits 0 having silently taken the crash-recovery lane, because
    `data_pull`'s `except Exception` swallows `None.try_fast_pull`.
    """
    client, _ = patched_clients
    _register_demo_map(client)
    monkeypatch.setattr("mintd.cli._resolve_fast_sync_ops", lambda cfg, **_: None)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".dvc").mkdir()

    argv = (
        ["data", "pull", "--path", str(tmp_path)] if verb == "pull"
        else ["data", "clone", "demo-map"]
    )
    rc = cli.main([*json_flag, *argv])

    assert rc == 2
    err = capsys.readouterr().err
    assert err, "stderr must carry the failure in --json mode too"
    assert "boto3" in err
    assert "reinstall mintd" in err


def test_data_pull_reports_what_landed_not_what_was_requested(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    """The completion line counts outs that landed on disk.

    This is the accounting the deleted degraded branch got wrong in both
    directions: `targets_pulled=len(targets or [])` reported `pulled 0` for a
    pull-all that had fetched a file (a pull-all's `targets` is `None`) and
    `pulled 1` for a targeted pull that fetched nothing.

    Both arms run through one `.dvc`-carrying project and one empty one, so the
    two numbers cannot both come from the request shape: a pull-all with one
    tracked out reports 1, and a pull-all with none reports 0.

    Mutation: put `targets_pulled=len(targets or [])` back into `data_pull` ->
    the first arm reads `pulled 0` (request shape for a pull-all) and this
    test fails on it. Observed: 1 then 0, as asserted.
    """
    _with_default_remote(tmp_path)
    _, dvc_ops = patched_clients
    dvc_ops.workspace = tmp_path
    _stage_tracked_out(tmp_path)

    assert cli.main(["data", "pull", "--path", str(tmp_path)]) == 0
    assert "pulled 1 file(s)" in capsys.readouterr().err

    empty = tmp_path / "empty"
    (empty / ".dvc").mkdir(parents=True)
    assert cli.main(["data", "pull", "--path", str(empty)]) == 0
    assert "pulled 0 file(s)" in capsys.readouterr().err


# Slice 24: mintd data clone -----------------------------------------------


@pytest.mark.parametrize("primary", ["", "after-the-name", "before-the-name"], ids=["plain", "primary-after",
                                                                                   "primary-before"])
@pytest.mark.parametrize("spelling", [["data", "clone"], ["clone"]], ids=["data-clone", "clone"])
def test_cli_data_clone_invokes_clone_and_pull_product(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
    spelling: list[str],
    primary: str,
) -> None:
    """`mintd clone` and `mintd data clone` hand the clone the same arguments. v0.18.0's `--primary` pulled only
    the primary output, which a plain clone does now: it is still taken, before or after the name, warns once
    saying what to do instead and that v0.21.0 stops taking it, and the clone gets a plain clone's arguments.
    Typed twice, it still warns once.
    Mutations: no warning -> red; the flag taking a value -> primary-before red; the flag gone (as on main) -> red;
    the release left out -> red; a warning each time it is typed -> primary-after red."""
    monkeypatch.chdir(tmp_path)  # clone runs anywhere; this test keeps it outside a project
    from mintd.data import CloneResult

    received: dict[str, object] = {}

    def _stub(client, dvc_ops, registry_git_ops, fast_sync_ops, **kwargs):
        received.update(kwargs)
        return CloneResult(dest=Path("/tmp/sentinel"), rev="abc1234def", remote_bucket="my-bucket")

    monkeypatch.setattr("mintd.cli.clone_and_pull_product", _stub)
    monkeypatch.setattr(
        "mintd.cli._resolve_git_ops", lambda cfg, **_: object()
    )

    rc = cli.main([
        *spelling, *(["--primary"] if primary == "before-the-name" else []), "demo-map",
        "--dest", "/tmp/x",
        "--rev", "v1.2",
        "--jobs", "4",
        *(["--primary", "--primary"] if primary == "after-the-name" else []),
    ])

    assert rc == 0
    assert received["name"] == "demo-map"
    assert received["dest"] == Path("/tmp/x")
    assert received["rev"] == "v1.2"
    assert received["jobs"] == 4
    assert received["paths"] is None and received["all_outputs"] is False  # a plain clone's: the primary only
    captured = capsys.readouterr()
    warning = ("warning: --primary is no longer needed: clone brings the primary output by default. It stops "
               "working in v0.21.0\n")
    assert captured.err.count(warning) == (1 if primary else 0)
    # Slice 25: success line is chatter → stderr; result payload → stdout.
    # Slice 38b: success line now names the product, rev, and remote bucket.
    assert "cloned demo-map" in captured.err
    assert "abc1234" in captured.err
    assert "s3://my-bucket" in captured.err


@pytest.mark.parametrize("spelling", [["clone"], ["data", "clone"]], ids=["clone", "data-clone"])
def test_clone_help_leaves_out_primary(spelling: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    """`--primary` is kept only so old scripts keep working: clone's help doesn't offer it.
    Mutation: give it a help line -> red."""
    with pytest.raises(SystemExit):
        cli.main([*spelling, "--help"])
    out = capsys.readouterr().out
    assert "--all" in out and "--primary" not in out


def test_cli_data_clone_threads_dvc_args(
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    """`--dvc-arg` reaches `clone_and_pull_product(extra_dvc_args=...)`."""
    from mintd.data import CloneResult

    received: dict[str, object] = {}

    def _stub(client, dvc_ops, registry_git_ops, fast_sync_ops, **kwargs):
        received.update(kwargs)
        return CloneResult(dest=Path("/tmp/sentinel"), rev=None, remote_bucket=None)

    monkeypatch.setattr("mintd.cli.clone_and_pull_product", _stub)
    monkeypatch.setattr("mintd.cli._resolve_git_ops", lambda cfg, **_: object())

    rc = cli.main([
        "data", "clone", "demo-map",
        "--dest", "/tmp/x",
        "--dvc-arg=--verbose",
        "--dvc-arg=-v",
    ])
    assert rc == 0
    assert received["extra_dvc_args"] == ["--verbose", "-v"]


def test_cli_data_clone_threads_repeated_paths(
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    """Repeatable `--path` reaches `clone_and_pull_product(paths=[...])`."""
    from mintd.data import CloneResult

    received: dict[str, object] = {}

    def _stub(client, dvc_ops, registry_git_ops, fast_sync_ops, **kwargs):
        received.update(kwargs)
        return CloneResult(dest=Path("/tmp/sentinel"), rev=None, remote_bucket=None)

    monkeypatch.setattr("mintd.cli.clone_and_pull_product", _stub)
    monkeypatch.setattr("mintd.cli._resolve_git_ops", lambda cfg, **_: object())

    rc = cli.main([
        "data", "clone", "demo-map",
        "--path", "data/final/",
        "--path", "data/intermediate/defs_30min.parquet",
    ])
    assert rc == 0
    assert received["paths"] == [
        "data/final/",
        "data/intermediate/defs_30min.parquet",
    ]


def test_measure_clone_result_excludes_git_and_dvc_trees(tmp_path: Path) -> None:
    """Regression: the clone ✓-line measured .dvc/cache alongside the
    workspace, double-counting every pulled byte (37 GB of product
    reported as 74.3 GB). Only workspace files count."""
    (tmp_path / "data" / "final").mkdir(parents=True)
    (tmp_path / "data" / "final" / "a.parquet").write_bytes(b"x" * 100)
    (tmp_path / ".git" / "objects").mkdir(parents=True)
    (tmp_path / ".git" / "objects" / "blob").write_bytes(b"g" * 999)
    (tmp_path / ".dvc" / "cache" / "files" / "md5" / "ab").mkdir(parents=True)
    (tmp_path / ".dvc" / "cache" / "files" / "md5" / "ab" / "cdef").write_bytes(b"x" * 100)
    (tmp_path / ".dvc" / "config").write_text("[core]\n")

    files, total = cli._measure_clone_result(tmp_path)
    assert files == 1
    assert total == 100


def test_cli_data_clone_unknown_path_reports_tracked_outputs(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    """UnknownProductPath renders the tracked-outputs message + hint, rc 1."""
    def _raise(*a, **kw):
        from mintd.data import UnknownProductPath
        raise UnknownProductPath(
            "catalog entry 'demo-map' has no tracked output 'data/nope.csv'; "
            "tracked outputs: data/final (primary)"
        )

    monkeypatch.setattr("mintd.cli.clone_and_pull_product", _raise)
    monkeypatch.setattr("mintd.cli._resolve_git_ops", lambda cfg, **_: object())

    rc = cli.main(["data", "clone", "demo-map", "--path", "data/nope.csv"])
    assert rc == 1
    # Reporter wraps at console width, which can split asserted phrases
    # across lines (first seen on the Windows CI runner) — compare against
    # whitespace-normalized output.
    err = " ".join(capsys.readouterr().err.split())
    assert "data/nope.csv" in err
    assert "data/final (primary)" in err
    assert "pass --all" in err


def test_cli_data_clone_returns_one_on_catalog_not_found(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    def _raise(*a, **kw):
        from mintd.catalog import CatalogNotFound
        raise CatalogNotFound("demo-map")

    monkeypatch.setattr("mintd.cli.clone_and_pull_product", _raise)
    monkeypatch.setattr(
        "mintd.cli._resolve_git_ops", lambda cfg, **_: object()
    )

    rc = cli.main(["data", "clone", "demo-map"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "demo-map" in err


def test_cli_data_clone_returns_one_on_producer_error(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    from mintd.producer import ProducerError

    def _raise(*a, **kw):
        raise ProducerError.unreachable(
            repo="https://x",
            pin="HEAD",
            detail="clone to /tmp/y failed; partial clone left in place: boom",
        )

    monkeypatch.setattr("mintd.cli.clone_and_pull_product", _raise)
    monkeypatch.setattr(
        "mintd.cli._resolve_git_ops", lambda cfg, **_: object()
    )

    rc = cli.main(["data", "clone", "demo-map"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "boom" in err
    assert "/tmp/y" in err
    # The shared unreachable-producer hint. Mutation: put back "check git auth" -> red.
    assert "hint: could not reach the producer's repository https://x" in " ".join(err.split())

def test_enclave_list_empty_sections(patched_clients, capsys, tmp_path):
    manifest_path = tmp_path / "enclave_manifest.yaml"
    shutil.copy(ENCLAVE_FIXTURE, manifest_path)
    cli.main(["enclave", "list", "--manifest", str(manifest_path)])
    out, _ = capsys.readouterr()
    assert "approved_products:" in out
    assert "downloaded:" in out
    assert "transferred:" in out
    assert out.count("(none)") == 2
    assert "demo-map" in out

def test_enclave_list_filtered_by_repo(patched_clients, capsys, tmp_path):
    manifest_path = tmp_path / "enclave_manifest.yaml"
    # Create multi-entry manifest matching EnclaveManifest schema
    content = """
enclave_name: test-enclave
approved_products:
  - repo: demo-map
    registry_entry: entry1
    pin: 4f7c2a1
    source_path: path1
  - repo: other-provider
    registry_entry: entry2
    pin: abcdef0
    source_path: path2
downloaded: []
transferred: []
"""
    manifest_path.write_text(content)
    cli.main(["enclave", "list", "demo-map", "--manifest", str(manifest_path)])
    out, _ = capsys.readouterr()
    assert "demo-map" in out
    assert "other-provider" not in out

@pytest.mark.parametrize("argv", [
    ["list"], ["bump", "demo-map"], ["remove", "demo-map"], ["pull"], ["package"], ["verify", "incoming"],
], ids=lambda argv: argv[0])
def test_every_enclave_verb_but_add_refuses_outside_an_enclave_in_one_line(patched_clients, capsys, tmp_path,
                                                                         monkeypatch, argv):
    """Run where there is no enclave_manifest.yaml, `remove`, `bump` and `package` ended in a
    FileNotFoundError traceback, and `list`, `pull` and `verify` each worded it their own way,
    `pull` only after it had asked for the catalog. Each now stops first, as the mintd-project
    verbs do: one line, the same hint, exit 1. `add` writes the manifest, so it runs anywhere.
    Mutation: drop `_require_enclave` from any verb -> its case red."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "incoming").mkdir()
    assert cli.main(["enclave", *argv]) == 1
    err = capsys.readouterr().err
    assert f"error: not inside an enclave project (no enclave_manifest.yaml at {tmp_path.resolve()})\n" in err
    assert ("hint: run this in the enclave's folder, or pass --manifest <path>\n"
            "  hint: to start an enclave: mintd init enclave <name>") in err
    assert "Traceback" not in err


def test_an_enclave_verb_given_a_missing_manifest_names_it(patched_clients, capsys, tmp_path):
    """`--manifest` naming a file that isn't there is the same refusal, naming that file."""
    assert cli.main(["enclave", "list", "--manifest", str(tmp_path / "nope.yaml")]) == 1
    assert f"not inside an enclave project (no nope.yaml at {tmp_path.resolve()})" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Slice 12 — enclave add
# ---------------------------------------------------------------------------


def test_enclave_add_subscribes(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    client, _ = patched_clients
    _register_demo_map(client)
    manifest = tmp_path / "enclave_manifest.yaml"

    rc = cli.main(
        [
            "enclave", "add", "demo-map",
            "--pin", "deadbeefcafe1234567890abcdef0123456789ab",
            "--manifest", str(manifest),
        ]
    )

    out = capsys.readouterr().out
    assert rc == 0
    assert "subscribed:" in out
    assert "demo-map" in out

    from mintd.enclave import EnclaveManifest
    loaded = EnclaveManifest.load(manifest)
    assert len(loaded.approved_products) == 1
    assert loaded.approved_products[0].repo == "demo-map"


def test_enclave_add_duplicate_exits_one(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    client, _ = patched_clients
    _register_demo_map(client)
    manifest = tmp_path / "enclave_manifest.yaml"

    cli.main(
        [
            "enclave", "add", "demo-map",
            "--pin", "a" * 40,
            "--manifest", str(manifest),
        ]
    )
    capsys.readouterr()  # discard first-add output
    rc = cli.main(
        [
            "enclave", "add", "demo-map",
            "--pin", "b" * 40,
            "--manifest", str(manifest),
        ]
    )

    err = capsys.readouterr().err
    assert rc == 1
    assert "already in approved_products" in err


def test_enclave_add_source_path_and_all_exits_64(
    patched_clients, tmp_path: Path
) -> None:
    """argparse mutex: --source-path and --all conflict → exit 64."""
    with pytest.raises(SystemExit) as exc:
        cli.main(
            [
                "enclave", "add", "demo-map",
                "--pin", "a" * 40,
                "--source-path", "outputs/x",
                "--all",
                "--manifest", str(tmp_path / "enclave_manifest.yaml"),
            ]
        )
    assert exc.value.code == 64


def test_enclave_add_missing_repo_url_exits_one(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Catalog entry without `repository.github_url` → ValueError; CLI
    converts to exit 1 + stderr message rather than propagating a traceback."""
    client, _ = patched_clients
    # Register a Metadata variant with an empty github_url. We bypass
    # Metadata validation by registering a raw CatalogEntry directly into
    # the InMemoryCatalogClient's internal dict.
    from mintd.catalog import CatalogEntry
    bad_entry = CatalogEntry.model_validate(
        {"project": {"name": "broken-repo", "type": "data"}, "repository": {}}
    )
    client._entries["broken-repo"] = bad_entry

    rc = cli.main(
        [
            "enclave", "add", "broken-repo",
            "--pin", "a" * 40,
            "--manifest", str(tmp_path / "enclave_manifest.yaml"),
        ]
    )

    err = capsys.readouterr().err
    assert rc == 1
    assert "error:" in err
    assert "github_url" in err


# ---------------------------------------------------------------------------
# Slice 13 — enclave remove + enclave pull
# ---------------------------------------------------------------------------


def test_enclave_remove_subscribes(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Happy path: subscribe via enclave_add, then remove the subscription."""
    client, _ = patched_clients
    _register_demo_map(client)
    manifest = tmp_path / "enclave_manifest.yaml"

    cli.main([
        "enclave", "add", "demo-map",
        "--pin", "a" * 40,
        "--manifest", str(manifest),
    ])
    capsys.readouterr()  # discard add output

    rc = cli.main([
        "enclave", "remove", "demo-map",
        "--manifest", str(manifest),
    ])

    out = capsys.readouterr().out
    assert rc == 0
    assert "removed: demo-map" in out

    from mintd.enclave import EnclaveManifest
    loaded = EnclaveManifest.load(manifest)
    assert loaded.approved_products == []


def test_enclave_remove_unknown_exits_one(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    from mintd.enclave import EnclaveManifest
    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)

    rc = cli.main([
        "enclave", "remove", "ghost",
        "--manifest", str(manifest),
    ])

    err = capsys.readouterr().err
    assert rc == 1
    assert "error:" in err


def test_enclave_pull_happy_path(
    patched_clients,
    recording_reporter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime
    from mintd.enclave import ApprovedProduct, DownloadedItem, EnclaveManifest

    client, _ = patched_clients
    _register_demo_map(client)
    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(
        enclave_name="test",
        approved_products=[
            ApprovedProduct(
                repo="demo-map", registry_entry="e", pin="a" * 40,
                source_path="outputs/main.parquet",
            ),
        ],
    ).save(manifest)

    fake_item = DownloadedItem(
        repo="demo-map",
        output="outputs/main.parquet",
        contract_pin="a" * 40,
        artifact_pin="f" * 32,
        fetch_strategy="dvc-import",
        downloaded_at=datetime.now(),
        local_path="downloads/demo-map/fffffff-2026-05-20",
    )

    def fake_pull(*args: Any, **kwargs: Any) -> tuple[Path, list[DownloadedItem]]:
        return manifest, [fake_item]

    monkeypatch.setattr("mintd.cli.enclave_pull", fake_pull)

    monkeypatch.chdir(tmp_path)
    rc = cli.main([
        "enclave", "pull", "demo-map",
        "--manifest", str(manifest),
    ])

    assert rc == 0
    msg = recording_reporter.events_of("success")[-1][1]
    assert "demo-map" in msg
    assert "aaaaaaa" in msg
    assert "1 output(s)" in msg


def test_enclave_pull_nothing_to_pull_message(
    patched_clients,
    recording_reporter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mintd.enclave import EnclaveManifest

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)

    def fake_pull(*args: Any, **kwargs: Any) -> tuple[Path, list]:
        return manifest, []

    monkeypatch.setattr("mintd.cli.enclave_pull", fake_pull)

    monkeypatch.chdir(tmp_path)
    rc = cli.main([
        "enclave", "pull",
        "--manifest", str(manifest),
    ])

    assert rc == 0
    msg = recording_reporter.events_of("info")[-1][1]
    assert "nothing to pull" in msg


def test_enclave_pull_text_mode_drops_nothing_to_pull_when_files_are_missing(
    patched_clients,
    recording_reporter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review round 4: only the `--json` lane had been fixed. Text mode
    printed the D7 warnings and then, one line later, "nothing to pull" —
    the exact sentence this branch exists to stop saying, contradicting the
    warnings above it in the same breath. Exit code stays 0 (D7: a missing
    path is indistinguishable from a deliberate prune-after-transfer, so it
    is a report, not a failure); only the line goes.

    Mutation: print the info line unconditionally again -> "nothing to pull"
    reappears beside the warnings.
    """
    from datetime import datetime
    from mintd.enclave import DownloadedItem, EnclaveManifest

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(
        enclave_name="test",
        downloaded=[
            DownloadedItem(
                repo="demo-map", output="outputs/main.parquet",
                contract_pin="a" * 40, artifact_pin="f" * 32,
                fetch_strategy="dvc-import", downloaded_at=datetime.now(),
                local_path="downloads/demo-map/fffffff-2026-05-20",
            ),
        ],
    ).save(manifest)
    (tmp_path / ".dvc").mkdir()  # nothing to import; skip the lazy dvc init

    monkeypatch.chdir(tmp_path)
    rc = cli.main(["enclave", "pull", "--manifest", str(manifest)])

    assert rc == 0
    assert not any(
        "nothing to pull" in e[1] for e in recording_reporter.events_of("info")
    ), recording_reporter.events_of("info")
    assert any(
        "outputs/main.parquet" in e[1] for e in recording_reporter.events_of("warn")
    ), recording_reporter.events_of("warn")


def test_enclave_pull_json_fresh_clone_reports_missing(
    patched_clients,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Review round 1: `--json enclave pull` on a fresh clone used to emit
    ZERO bytes at exit 0 — byte-identical to a healthy enclave — because
    Reporter.warn is a no-op in json_mode and the handler only emitted a
    result when something was pulled. The D7 missing report rides the json
    result instead."""
    from datetime import datetime
    from mintd.enclave import DownloadedItem, EnclaveManifest

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(
        enclave_name="test",
        downloaded=[
            DownloadedItem(
                repo="demo-map", output="outputs/main.parquet",
                contract_pin="a" * 40, artifact_pin="f" * 32,
                fetch_strategy="dvc-import", downloaded_at=datetime.now(),
                local_path="downloads/demo-map/fffffff-2026-05-20",
            ),
        ],
    ).save(manifest)
    (tmp_path / ".dvc").mkdir()  # nothing to import; skip the lazy dvc init

    monkeypatch.chdir(tmp_path)
    rc = cli.main(["--json", "enclave", "pull", "--manifest", str(manifest)])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["pulled"] == []
    assert [(m["repo"], m["output"]) for m in payload["missing"]] == [
        ("demo-map", "outputs/main.parquet")
    ]


def test_enclave_pull_json_missing_scoped_to_repo_arg(
    patched_clients,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Review round 2 (vacuity): `--json enclave pull <repo>` must scope the
    "missing" list to <repo>. The only prior json test omitted the repo arg,
    so repo=None at the cli.py call site survived every gate file."""
    from datetime import datetime
    from mintd.enclave import ApprovedProduct, DownloadedItem, EnclaveManifest

    manifest = tmp_path / "enclave_manifest.yaml"

    def row(repo: str) -> DownloadedItem:
        return DownloadedItem(
            repo=repo, output="out", contract_pin="c" * 40,
            artifact_pin="f" * 32, fetch_strategy="dvc-import",
            downloaded_at=datetime.now(),
            local_path=f"downloads/{repo}/fffffff-2026-05-20",
        )

    EnclaveManifest(
        enclave_name="test",
        approved_products=[
            ApprovedProduct(
                repo="provider-a", registry_entry="e", pin="c" * 40,
                source_path="out",
            ),
            ApprovedProduct(
                repo="provider-b", registry_entry="e", pin="c" * 40,
                source_path="out",
            ),
        ],
        downloaded=[row("provider-a"), row("provider-b")],
    ).save(manifest)
    (tmp_path / ".dvc").mkdir()  # nothing to import; skip the lazy dvc init

    monkeypatch.chdir(tmp_path)
    rc = cli.main(
        ["--json", "enclave", "pull", "provider-b", "--manifest", str(manifest)]
    )

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["pulled"] == []
    assert [m["repo"] for m in payload["missing"]] == ["provider-b"]


# ---------------------------------------------------------------------------
# Slice 14 — mintd init
# ---------------------------------------------------------------------------


@pytest.fixture
def patched_init_ops(monkeypatch: pytest.MonkeyPatch):
    from tests._fakes.init_ops import _FakeInitOps
    from mintd._config import Config
    fake = _FakeInitOps()
    monkeypatch.setattr("mintd.init.SubprocessInitOps", lambda *a, **k: fake)
    # Slice 30: CLI init now prompts for classification (interactive-only)
    # and reads bucket/endpoint from ~/.mintd/config.yaml. Tests don't
    # have a TTY or a guaranteed config file; stub both deterministically.
    monkeypatch.setattr(
        "mintd.init._prompt_classification",
        lambda *, reporter, prompt_fn=None, isatty_fn=None: ("labonly", None),
    )
    monkeypatch.setattr(
        "mintd._config.Config.load",
        classmethod(lambda cls, path=None: Config(
            storage_bucket_prefix="cooper-globus",
            storage_endpoint="",
        )),
    )
    return fake


def test_init_data_project_happy_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_init_ops,
) -> None:
    rc = cli.main(["init", "data", "my_proj", "--path", str(tmp_path)])
    assert rc == 0
    project_path = tmp_path / "data_my_proj"
    assert (project_path / "metadata.json").exists()
    assert (project_path / ".gitignore").exists()

    out = capsys.readouterr().out
    assert "metadata.json" in out
    assert ".gitignore" in out
    assert "initialized: git" in out
    assert "initialized: dvc" in out

    assert patched_init_ops.git_calls == [project_path]
    assert patched_init_ops.dvc_calls == [project_path]


def test_init_use_current_repo_writes_into_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_init_ops,
) -> None:
    rc = cli.main(
        ["init", "data", "my_proj", "--path", str(tmp_path), "--use-current-repo"]
    )
    assert rc == 0
    assert (tmp_path / "metadata.json").exists()
    assert not (tmp_path / "data_my_proj").exists()


def test_init_enclave_skips_dvc_in_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_init_ops,
) -> None:
    rc = cli.main(["init", "enclave", "my_workspace", "--path", str(tmp_path)])
    assert rc == 0

    out = capsys.readouterr().out
    assert "initialized: dvc" not in out
    assert "initialized: git" in out
    assert patched_init_ops.dvc_calls == []


def test_cli_init_honours_timeouts_fast_and_a_timeout_is_an_error_and_a_hint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `timeouts: {fast: 7}`, init's git init runs at 7 s, and running out of time exits 1 without a traceback."""
    import subprocess
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "config.yaml").write_text("timeouts:\n  fast: 7\n", encoding="utf-8")
    monkeypatch.setenv("MINTD_CONFIG_DIR", str(cfg))
    limits: list[float] = []

    def fake_run(argv, **kwargs):
        limits.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert cli.main(["init", "enclave", "ws", "--path", str(tmp_path)]) == 1
    assert limits == [7]
    error, hint = capsys.readouterr().err.splitlines()
    assert error.startswith("error: ") and hint.startswith("  hint: ")

def test_init_existing_metadata_exits_one(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_init_ops,
) -> None:
    # Default scaffold lands in {tmp_path}/data_my_proj/metadata.json; pre-create it.
    project_path = tmp_path / "data_my_proj"
    project_path.mkdir()
    (project_path / "metadata.json").write_text("{}")
    rc = cli.main(["init", "data", "my_proj", "--path", str(tmp_path)])
    assert rc == 1

    err = capsys.readouterr().err
    assert "error:" in err


def test_init_refuses_to_overwrite_and_force_overrides(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_init_ops,
) -> None:
    """Refusal names the problem and the way out; --force takes it."""
    (tmp_path / "README.md").write_text("MY NOTES\n", encoding="utf-8")
    argv = [
        "init", "data", "my_proj",
        "--path", str(tmp_path),
        "--use-current-repo",
    ]

    assert cli.main(argv) == 1
    err = capsys.readouterr().err
    assert "error:" in err
    assert "hint:" in err
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == "MY NOTES\n"

    assert cli.main([*argv, "--force"]) == 0
    assert (tmp_path / "README.md").read_text(encoding="utf-8") != "MY NOTES\n"


def test_init_path_is_a_regular_file_exits_one_without_traceback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_init_ops,
) -> None:
    """A --path that is a regular file is user error, not a crash.

    At HEAD `mkdir` raised NotADirectoryError straight through cli.py's
    except clause, which catches only InitDestinationExists / InitNameInvalid
    / InitOpError -- so the user got a raw traceback.
    """
    afile = tmp_path / "afile"
    afile.write_text("not a dir\n", encoding="utf-8")

    rc = cli.main(["init", "data", "my_proj", "--path", str(afile)])
    captured = capsys.readouterr()

    assert rc == 1
    assert "error:" in captured.err
    assert "Traceback" not in captured.err + captured.out



def test_init_rejects_invalid_lang(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_init_ops,
) -> None:
    """argparse `choices=...` should reject an unknown --lang value."""
    with pytest.raises(SystemExit):
        cli.main(
            ["init", "data", "my_proj", "--path", str(tmp_path), "--lang", "ocaml"]
        )
    err = capsys.readouterr().err
    assert "ocaml" in err or "invalid choice" in err


def _outputs_missing_their_fields(project: Path) -> None:
    """metadata.json whose one output gives only its path, as a producer
    writing it by hand might: description and primary missing."""
    meta = json.loads(MINIMAL.read_text(encoding="utf-8"))
    meta["data_products"]["outputs"] = [{"path": "data/final/"}]
    (project / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")


def test_check_text_names_the_field_of_a_finding_with_no_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients
) -> None:
    """`--json` named the missing fields; the text said `<project>: Field
    required` for each. Mutations that turn it red: `CheckFinding.location`
    ignoring `field_path`; the `[n]` index form dropped."""
    _outputs_missing_their_fields(tmp_path)

    rc = cli.main(["check", str(tmp_path)])

    out = capsys.readouterr().out
    assert rc == 1
    for field in ("description", "primary"):
        assert f"data_products.outputs[0].{field}: Field required" in out, out
    assert "<project>: Field required" not in out


# ---------------------------------------------------------------------------
# Slice 16 — enclave package + enclave verify
# ---------------------------------------------------------------------------


def test_cli_package_creates_archive(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mintd.enclave import EnclaveManifest

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)
    archive = tmp_path / "out" / "transfer-2026-05-15-000000.tar.gz"

    captured: dict[str, Any] = {}

    def fake_package(*args: Any, **kwargs: Any) -> tuple[Path, list[Any]]:
        captured.update(kwargs)
        return archive, []

    monkeypatch.setattr("mintd.cli.enclave_package", fake_package)

    rc = cli.main(
        [
            "enclave",
            "package",
            "--manifest",
            str(manifest),
            "--output",
            str(archive),
        ]
    )

    out = capsys.readouterr().out
    assert rc == 0
    assert "packaged:" in out
    # --output was passed → output_archive set, output_dir = None.
    assert captured["output_archive"] == archive
    assert captured["output_dir"] is None


def test_cli_package_nothing_to_package_exits_one(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mintd.enclave import EnclaveManifest, NothingToPackage

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)

    def fake_package(*args: Any, **kwargs: Any) -> Path:
        raise NothingToPackage("no items")

    monkeypatch.setattr("mintd.cli.enclave_package", fake_package)

    rc = cli.main(
        ["enclave", "package", "--manifest", str(manifest)]
    )

    err = capsys.readouterr().err
    assert rc == 1
    assert "error:" in err
    assert "no items" in err


def test_cli_package_unsafe_symlink_exits_one(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`UnsafeArchiveMember` must be caught in the CLI handler — without
    this, packaging a downloads dir with a hostile symlink would crash
    with a raw Python traceback (caught in R2 review as P0)."""
    from mintd._archive_ops import UnsafeArchiveMember
    from mintd.enclave import EnclaveManifest

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)

    def fake_package(*args: Any, **kwargs: Any) -> Path:
        raise UnsafeArchiveMember(
            "symlink /downloads/repo/v/evil resolves outside src_dir"
        )

    monkeypatch.setattr("mintd.cli.enclave_package", fake_package)

    rc = cli.main(["enclave", "package", "--manifest", str(manifest)])

    err = capsys.readouterr().err
    assert rc == 1
    assert "error:" in err
    assert "resolves outside" in err


def test_cli_package_resend_flag_forwarded(
    patched_clients,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--resend is the documented recovery for a bundle that never arrived, so
    the flag reaching enclave_package is the whole contract at this layer."""
    from mintd.enclave import EnclaveManifest

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)
    captured: dict[str, Any] = {}

    def fake_package(*args: Any, **kwargs: Any) -> tuple[Path, list[Any]]:
        captured.update(kwargs)
        return tmp_path / "t.tar.gz", []

    monkeypatch.setattr("mintd.cli.enclave_package", fake_package)

    rc = cli.main(
        ["enclave", "package", "--manifest", str(manifest), "--resend"]
    )

    assert rc == 0
    assert captured["resend"] is True


def test_cli_package_defaults_to_not_resending(
    patched_clients,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mintd.enclave import EnclaveManifest

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)
    captured: dict[str, Any] = {}

    def fake_package(*args: Any, **kwargs: Any) -> tuple[Path, list[Any]]:
        captured.update(kwargs)
        return tmp_path / "t.tar.gz", []

    monkeypatch.setattr("mintd.cli.enclave_package", fake_package)

    cli.main(["enclave", "package", "--manifest", str(manifest)])

    assert captured["resend"] is False


def test_cli_package_nothing_new_exits_zero(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Everything already across the gap is the routine steady state. Exit 1
    would make a scripted `pull && package` loop a red run forever."""
    from mintd.enclave import EnclaveManifest, NothingNewToPackage

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)

    def fake_package(*args: Any, **kwargs: Any) -> tuple[Path, list[Any]]:
        raise NothingNewToPackage("all 2 downloaded product(s) have already crossed")

    monkeypatch.setattr("mintd.cli.enclave_package", fake_package)

    rc = cli.main(["enclave", "package", "--manifest", str(manifest)])

    captured = capsys.readouterr()
    assert rc == 0
    assert "nothing new to package" in captured.err
    assert "--resend" in captured.err
    # No archive was built, so nothing may claim one was.
    assert "packaged:" not in captured.out
    assert "error:" not in captured.err


def test_cli_package_reports_skipped_and_landing(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Silently shipping B while skipping A is the exact operation the user
    complained about; the skip and the landing commands both have to surface."""
    from datetime import datetime

    from mintd.enclave import DownloadedItem, EnclaveManifest

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)
    archive = tmp_path / "transfer-2026-05-15-000000.tar.gz"
    skipped = [
        DownloadedItem(
            repo="ds-alpha",
            output="data.csv",
            contract_pin="c" * 40,
            artifact_pin="a" * 32,
            fetch_strategy="dvc-import",
            downloaded_at=datetime(2026, 5, 15),
            local_path=str(tmp_path / "downloads" / "ds-alpha" / "v1"),
        )
    ]

    def fake_package(*args: Any, **kwargs: Any) -> tuple[Path, list[Any]]:
        return archive, skipped

    monkeypatch.setattr("mintd.cli.enclave_package", fake_package)

    rc = cli.main(["enclave", "package", "--manifest", str(manifest)])

    captured = capsys.readouterr()
    assert rc == 0
    assert "packaged:" in captured.out
    assert "ds-alpha" in captured.err
    assert "--resend" in captured.err
    # The landing instructions travel with the researcher, who walks to a
    # different machine after running this.
    assert "tar -xzf" in captured.err
    assert "land.py" in captured.err


def test_cli_package_skipped_count_counts_products_not_rows(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One product with two outputs is two downloaded[] rows. "skipped 2
    products: ds-alpha" would read as two products sharing a name."""
    from datetime import datetime

    from mintd.enclave import DownloadedItem, EnclaveManifest

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)
    skipped = [
        DownloadedItem(
            repo="ds-alpha",
            output=out,
            contract_pin="c" * 40,
            artifact_pin=pin * 32,
            fetch_strategy="dvc-import",
            downloaded_at=datetime(2026, 5, 15),
            local_path=str(tmp_path / "downloads" / "ds-alpha" / "v1"),
        )
        for out, pin in (("a.parquet", "a"), ("b.parquet", "b"))
    ]

    def fake_package(*args: Any, **kwargs: Any) -> tuple[Path, list[Any]]:
        return tmp_path / "t.tar.gz", skipped

    monkeypatch.setattr("mintd.cli.enclave_package", fake_package)

    cli.main(["enclave", "package", "--manifest", str(manifest)])

    err = capsys.readouterr().err
    assert "skipped 1 already-transferred product:" in err
    assert "skipped 2" not in err


def test_cli_package_json_emits_one_object(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--json means one compact object on stdout and no prose anywhere."""
    import json

    from mintd.enclave import EnclaveManifest

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)
    archive = tmp_path / "transfer-2026-05-15-000000.tar.gz"

    def fake_package(*args: Any, **kwargs: Any) -> tuple[Path, list[Any]]:
        return archive, []

    monkeypatch.setattr("mintd.cli.enclave_package", fake_package)

    rc = cli.main(["--json", "enclave", "package", "--manifest", str(manifest)])

    captured = capsys.readouterr()
    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["archive"] == str(archive)
    # The landing hint is stderr prose and must not pollute machine output.
    assert "tar -xzf" not in captured.out


def test_cli_verify_tarball_hint_says_extract(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pointing verify at the .tar.gz is the likeliest mistake. The old hint
    ("re-export from source") sends the researcher back across the air gap for
    an archive that is fine."""
    from mintd.enclave import EnclaveManifest, TransferManifestNotFound

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)

    def fake_verify(*args: Any, **kwargs: Any) -> tuple[Path, list[Any]]:
        raise TransferManifestNotFound("_transfer_manifest.yaml not found at x.tar.gz")

    monkeypatch.setattr("mintd.cli.enclave_verify", fake_verify)

    rc = cli.main(
        ["enclave", "verify", str(tmp_path / "x.tar.gz"), "--manifest", str(manifest)]
    )

    err = capsys.readouterr().err
    assert rc == 1
    assert "tar -xzf" in err
    assert "re-export from source" not in err


def test_cli_verify_wrong_enclave_says_nothing_moved(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mintd.enclave import EnclaveManifest, WrongEnclave

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)
    extracted = tmp_path / "extracted"
    extracted.mkdir()

    def fake_verify(*args: Any, **kwargs: Any) -> tuple[Path, list[Any]]:
        raise WrongEnclave(
            "transfer was built for enclave 'enclave-hcup' but x is enclave 'enclave-cms'"
        )

    monkeypatch.setattr("mintd.cli.enclave_verify", fake_verify)

    rc = cli.main(
        ["enclave", "verify", str(extracted), "--manifest", str(manifest)]
    )

    err = capsys.readouterr().err
    assert rc == 1
    assert "built for enclave" in err
    assert "nothing was moved" in err
    assert "re-export from source" not in err


def test_cli_verify_missing_enclave_manifest_no_traceback(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Running verify outside the repo root used to raise a raw
    FileNotFoundError at the user.

    The extracted dir has to be valid: verify checks the transfer manifest
    before it loads the enclave manifest, so a bare empty dir fails earlier
    for a different reason.
    """
    import yaml

    extracted = tmp_path / "extracted"
    (extracted / "ds-alpha" / "aaabbb1-2026-05-15").mkdir(parents=True)
    (extracted / "_transfer_manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "2.0",
                "enclave_name": "test",
                "transfer_date": "2026-05-15T12:00:00+00:00",
                "transfer_id": "transfer-2026-05-15-000000",
                "contents": [
                    {
                        "repo": "ds-alpha",
                        "version_folder": "aaabbb1-2026-05-15",
                        "contract_pin": "c" * 40,
                        "artifact_pin": "a" * 32,
                    }
                ],
            }
        )
    )
    missing = tmp_path / "nope" / "enclave_manifest.yaml"

    rc = cli.main(
        ["enclave", "verify", str(extracted), "--manifest", str(missing)]
    )

    err = capsys.readouterr().err
    assert rc == 1
    assert "error:" in err
    assert "--manifest" in err
    assert "Traceback" not in err


def test_cli_verify_writes_transferred_entries(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date
    from mintd.enclave import EnclaveManifest, TransferredItem

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)
    extracted = tmp_path / "extracted"
    extracted.mkdir()

    item = TransferredItem(
        repo="ds-alpha",
        contract_pin="c" * 40,
        artifact_pin="a" * 32,
        transfer_date=date(2026, 5, 15),
        transfer_id="transfer-2026-05-15-000000",
        local_path="/abs/data/ds-alpha/v1",
    )

    def fake_verify(*args: Any, **kwargs: Any) -> tuple[Path, list[TransferredItem]]:
        return manifest, [item]

    monkeypatch.setattr("mintd.cli.enclave_verify", fake_verify)

    rc = cli.main(
        [
            "enclave",
            "verify",
            str(extracted),
            "--manifest",
            str(manifest),
        ]
    )

    out = capsys.readouterr().out
    assert rc == 0
    assert "verified:" in out
    assert "ds-alpha" in out


def test_cli_verify_traversal_attack_exits_one_with_clear_error(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mintd.enclave import EnclaveManifest, PathTraversalDetected

    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(enclave_name="test").save(manifest)
    extracted = tmp_path / "extracted"
    extracted.mkdir()

    def fake_verify(*args: Any, **kwargs: Any) -> tuple[Path, list[Any]]:
        raise PathTraversalDetected("evil/../etc")

    monkeypatch.setattr("mintd.cli.enclave_verify", fake_verify)

    rc = cli.main(
        ["enclave", "verify", str(extracted), "--manifest", str(manifest)]
    )

    err = capsys.readouterr().err
    assert rc == 1
    assert "error:" in err
    assert "evil/../etc" in err


# ---------------------------------------------------------------------------
# Slice 21 — mintd config show / setup / validate
# ---------------------------------------------------------------------------


def test_cli_config_show_prints_yaml(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    p = tmp_path / "cfg.yaml"
    p.write_text("registry_url: https://e.com/r.git\n")
    rc = cli.main(["config", "show", "--path", str(p)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "registry_url: https://e.com/r.git" in out


@pytest.mark.parametrize("json_out", [False, True])
def test_cli_config_show_prints_no_credentials(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], json_out: bool,
) -> None:
    """Mutation: render the config without `for_display` -> red."""
    p = tmp_path / "cfg.yaml"
    p.write_text("registry_url: https://x-access-token:s3cr3tTOKEN@e.com/r.git\n")
    assert cli.main([*(["--json"] if json_out else []), "config", "show", "--path", str(p)]) == 0
    out = capsys.readouterr().out
    assert "s3cr3tTOKEN" not in out and "https://e.com/r.git" in out


def test_cli_config_setup_set_writes_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "cfg.yaml"
    rc = cli.main(
        ["config", "setup", "--path", str(target),
         "--set", "registry_url=https://foo"]
    )
    assert rc == 0
    assert "registry_url: https://foo" in target.read_text(encoding="utf-8")


def test_cli_config_validate_invalid_yaml_exits_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    p = tmp_path / "cfg.yaml"
    p.write_text("timeouts: oranges\n")
    rc = cli.main(["config", "validate", "--path", str(p)])
    assert rc == 1
    out = capsys.readouterr().out
    assert "✗ schema" in out


def test_cli_config_setup_from_a_file_with_a_newer_key_warns_once_and_saves(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Through the CLI: exit 0, one warning line naming the key, and the
    saved config without it. Mutation: `extra="forbid"` back -> red."""
    from mintd import _config

    source = tmp_path / "lab.yaml"
    source.write_text("registry_url: https://example.org/r.git\nendpoint_allowlist: [https://s3.example.org]\n")
    target = tmp_path / "cfg.yaml"
    _config._warn_once.cache_clear()
    assert cli.main(["config", "setup", "--path", str(target), "--from", str(source)]) == 0
    err = capsys.readouterr().err
    assert err.count("warning: ignoring config keys this mintd doesn't know: endpoint_allowlist") == 1, err
    assert "endpoint_allowlist" not in target.read_text(encoding="utf-8")


def test_cli_config_setup_from_says_it_replaces_the_whole_config() -> None:
    """`--from` replaces the config, so a setting FILE lacks (your `author`,
    say) is unset; its help said only "Read full config from FILE".

    Mutation: the old help back -> red."""
    import argparse

    config = next(a for a in cli._build_parser()._actions if isinstance(a, argparse._SubParsersAction)).choices["config"]
    setup = next(a for a in config._actions if isinstance(a, argparse._SubParsersAction)).choices["setup"]
    helps = {a.dest: a.help for a in setup._actions}
    assert helps["from_file"] == "Replace the whole config with FILE's ('-' reads stdin): a setting FILE doesn't have is unset."


def test_cli_config_validate_passes_the_schema_of_a_config_with_a_newer_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """validate reads the config as every command does: the schema step
    passes and the warning names the key. Mutation: `extra="forbid"` back -> red."""
    from mintd import _config

    p = tmp_path / "cfg.yaml"
    p.write_text("registry_url: https://example.org/r.git\nendpoint_allowlist: []\n")
    _config._warn_once.cache_clear()
    cli.main(["config", "validate", "--path", str(p)])
    out, err = capsys.readouterr()
    assert "✓ schema: config parses cleanly (2 fields)" in out
    assert "warning: ignoring config keys this mintd doesn't know: endpoint_allowlist" in err


def test_cli_config_setup_dry_run_does_not_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "cfg.yaml"
    rc = cli.main(
        ["config", "setup", "--path", str(target),
         "--set", "registry_url=https://x", "--dry-run"]
    )
    assert rc == 0
    assert not target.exists()
    out = capsys.readouterr().out
    assert "dry-run" in out
    assert "registry_url: https://x" in out


def test_cli_config_setup_set_missing_equals_exits_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--set no-equals-value` surfaces parse_set_pair's ConfigError."""
    p = tmp_path / "cfg.yaml"
    rc = cli.main(
        ["config", "setup", "--path", str(p), "--set", "no-equals-here"]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "error:" in err
    assert "KEY=VALUE" in err
    assert not p.exists()


def test_cli_config_setup_set_timeouts_alone_says_how_to_set_its_parts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    p = tmp_path / "cfg.yaml"
    assert cli.main(["config", "setup", "--path", str(p), "--set", "timeouts=600"]) == 1
    err = capsys.readouterr().err
    assert "timeouts: Input should be a valid dictionary" in err and "--set timeouts.fast=" in err
    assert "errors.pydantic.dev" not in err
    assert not p.exists()


@pytest.mark.parametrize("tail, shown", [
    (["--migrate-v1", "old.yaml"], "old.yaml"),
    (["--migrate-v1=my v1.yaml"], "'my v1.yaml'"),
    (["--migrate-v1"], "<path>"),
], ids=["space", "equals-quoted", "bare"])
def test_cli_config_setup_migrate_v1_names_the_last_release_with_it_and_exits_64(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], tail: list[str], shown: str,
) -> None:
    """--migrate-v1 is gone: one line names mintd 0.18.0, the last release with it, and the command that runs it once
    on the file given. Nothing is written. Mutation: the flag back as a plain argument -> red."""
    p = tmp_path / "cfg.yaml"
    with pytest.raises(SystemExit) as exc:
        cli.main(["config", "setup", "--path", str(p), *tail])
    assert exc.value.code == 64
    assert capsys.readouterr().err.strip().splitlines() == [
        f"--migrate-v1 was removed; mintd 0.18.0, the last release with it, converts a v1 config once without "
        f"installing it: {MINTD_0_18} config setup --migrate-v1 {shown}"
    ]
    assert not p.exists()


def test_cli_config_setup_fed_by_yes_exits_1_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`yes | mintd config setup`: an answer that is never valid ends setup, as on main."""
    import io

    p = tmp_path / "cfg.yaml"
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n" * 1000))
    assert cli.main(["config", "setup", "--path", str(p)]) == 1
    assert "interactive setup aborted" in capsys.readouterr().err
    assert not p.exists()


def test_cli_config_setup_from_stdin(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--from - reads stdin (sentinel translated to None in apply_from_file)."""
    import io as _io
    target = tmp_path / "cfg.yaml"
    monkeypatch.setattr("sys.stdin", _io.TextIOWrapper(_io.BytesIO(b"registry_url: piped\n")))
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    rc = cli.main(["config", "setup", "--path", str(target), "--from", "-"])
    assert rc == 0
    assert "registry_url: piped" in target.read_text(encoding="utf-8")


@pytest.mark.parametrize("stdin, source", [(b"", "-"), ("registry_url: new\n".encode("utf-16"), "-"), (b"", "new.yaml")],
                         ids=["empty stdin", "utf-16 stdin", "utf-16 file"])
def test_cli_config_setup_from_unreadable_input_exits_1_and_keeps_the_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, stdin: bytes, source: str,
) -> None:
    """`gh api … | mintd config setup --from -` when gh prints nothing, or a file PowerShell 5.1's `>` wrote."""
    import io as _io
    monkeypatch.chdir(tmp_path)
    Path("cfg.yaml").write_text("registry_url: kept\n", encoding="utf-8")
    Path("new.yaml").write_bytes("registry_url: new\n".encode("utf-16"))
    monkeypatch.setattr("sys.stdin", _io.TextIOWrapper(_io.BytesIO(stdin), encoding="utf-8"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    assert cli.main(["config", "setup", "--path", "cfg.yaml", "--from", source]) == 1
    [line] = capsys.readouterr().err.splitlines()
    assert ("stdin" if source == "-" else source) in line
    assert Path("cfg.yaml").read_text(encoding="utf-8") == "registry_url: kept\n"


# ---------------------------------------------------------------------------
# Slice 38a — feedback presence (status / labels / hints)
# ---------------------------------------------------------------------------


def _register_with_storage(
    client: InMemoryCatalogClient, name: str = "demo-map", endpoint: str = "https://s3.example.com",
) -> None:
    """Register an entry with a versioned storage block so `data ls` reaches
    the S3 listing path."""
    data = json.loads(MINIMAL.read_text(encoding="utf-8"))
    data["project"]["name"] = name
    data["project"]["full_name"] = f"data_{name}"
    data["repository"]["github_url"] = f"https://github.com/example-org/{name}"
    data["storage"] = {
        "provider": "s3",
        "bucket": "test-bucket",
        "prefix": "products/example",
        "endpoint": endpoint,
        "versioning": True,
        "dvc": {"remote_name": name},
    }
    client.register(Metadata.model_validate(data))


def _raises(exc):
    def _fn(*a, **k):
        raise exc
    return _fn


def test_cli_config_validate_shows_connectivity_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recording_reporter
) -> None:
    monkeypatch.setattr("mintd.cli.Config.load", classmethod(lambda cls, path=None: cls()))
    monkeypatch.setattr("mintd.cli.config_ops.validate_config", lambda *a, **k: [])
    monkeypatch.setattr("mintd.cli.config_ops.render_validation", lambda *a, **k: ("ok", 0))
    cli.main(["config", "validate"])
    assert ("status", "Validating S3 connectivity...") in recording_reporter.events


def test_cli_data_import_single_output_shows_status(
    tmp_path: Path, patched_clients, recording_reporter
) -> None:
    client, _ = patched_clients
    _register_demo_map(client)
    cli.main(["data", "import", "demo-map", "--dest-root", str(tmp_path)])
    statuses = [e[1] for e in recording_reporter.events_of("status")]
    assert any("Importing demo-map" in s for s in statuses)


def test_cli_data_import_all_updates_status_per_output(
    tmp_path: Path, patched_clients, recording_reporter
) -> None:
    client, _ = patched_clients
    data = json.loads(MINIMAL.read_text(encoding="utf-8"))
    data["project"]["name"] = "multi"
    data["project"]["full_name"] = "data_multi"
    data["repository"]["github_url"] = "https://github.com/example-org/multi"
    data["data_products"]["outputs"] = [
        {"path": f"outputs/o{i}.parquet", "description": "", "primary": i == 0, "last_published": ""}
        for i in range(2)
    ]
    client.register(Metadata.model_validate(data))
    cli.main(["data", "import", "multi", "--path", "outputs/o0.parquet", "--path", "outputs/o1.parquet",
              "--dest-root", str(tmp_path)])
    labels = [e[1] for e in recording_reporter.events_of("update_status")]
    assert any("(1/2)" in s for s in labels)
    assert any("(2/2)" in s for s in labels)
    # The determinate progress bar must NOT be used (subprocess invariant).
    assert recording_reporter.events_of("progress") == []


def test_cli_data_import_bump_catches_dvc_op_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients,
    recording_reporter, capsys: pytest.CaptureFixture[str],
) -> None:
    from mintd._dvc_ops import DvcOpError
    monkeypatch.setattr("mintd.cli.bump_import", _raises(DvcOpError("boom")))
    rc = cli.main(["data", "import", "demo-map", "--bump"])
    assert rc == 1
    errs = recording_reporter.events_of("error")
    assert errs and errs[0][2]  # has a hint
    assert "Traceback" not in capsys.readouterr().err


def test_cli_data_push_catches_dvc_push_error_with_hint(
    patched_clients, recording_reporter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _with_default_remote(tmp_path)
    from mintd._dvc_ops import DvcPushError
    _, dvc_ops = patched_clients
    monkeypatch.chdir(tmp_path)  # `data push` commits from the cwd's project
    dvc_ops.push_raises = DvcPushError("dvc push failed (exit 255): ERROR: unexpected error - Forbidden: An error "
                                       "occurred (403) when calling the HeadObject operation: Forbidden")
    rc = cli.main(["data", "push"])
    assert rc == 1
    errs = recording_reporter.events_of("error")
    assert errs and "mintd config validate" in (errs[0][2] or "")


def test_cli_data_verify_shows_status(
    tmp_path: Path, patched_clients, recording_reporter,
) -> None:
    cli.main(["data", "verify", "--path", str(tmp_path)])
    assert ("status", "Verifying DVC data...") in recording_reporter.events


def test_cli_data_ls_shows_status_during_listing(
    monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter,
) -> None:
    from mintd._s3_listing_ops import S3ListingResult
    client, _ = patched_clients
    _register_with_storage(client)
    fake_result = S3ListingResult(
        bucket="test-bucket", prefix="products/example",
        endpoint="https://s3.example.com", objects=[], truncated_to_prefix=None,
    )
    monkeypatch.setattr(
        "mintd.cli._resolve_s3_listing_ops", lambda cfg: (lambda **k: fake_result)
    )
    cli.main(["data", "ls", "demo-map"])
    statuses = [e[1] for e in recording_reporter.events_of("status")]
    assert any("Listing demo-map on S3" in s for s in statuses)


def test_cli_data_ls_names_an_endpoint_it_cant_reach(
    monkeypatch: pytest.MonkeyPatch, patched_clients, capsys: pytest.CaptureFixture[str],
) -> None:
    """The entry's storage.endpoint answers nothing: here a port nothing
    listens on, as for a typo in the host or no network, and a credential in
    the URL. Real boto3 raised botocore's EndpointConnectionError, which the
    listing didn't catch, and `data ls` ended in a traceback that printed the
    credential. It is one error naming the endpoint without it, and where to
    fix it. Mutation: drop the new catch in `list_product_objects` -> the
    traceback, red."""
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    client, _ = patched_clients
    _register_with_storage(client, endpoint=f"http://user:s3cret@127.0.0.1:{port}")
    for var, value in {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
                       "AWS_DEFAULT_REGION": "us-east-1", "AWS_MAX_ATTEMPTS": "1"}.items():
        monkeypatch.setenv(var, value)

    assert cli.main(["data", "ls", "demo-map"]) == 1
    err = capsys.readouterr().err
    assert (f"error: the S3 endpoint http://127.0.0.1:{port} did not answer when listing bucket 'test-bucket' "
            "(EndpointConnectionError)\n") in err
    assert "hint: check storage.endpoint in the producer's metadata.json, and your network" in err
    assert "s3cret" not in err and "Traceback" not in err



def test_cli_data_ls_refuses_a_page_that_isnt_an_s3_listing(
    monkeypatch: pytest.MonkeyPatch, patched_clients, capsys: pytest.CaptureFixture[str], answering,  # noqa: F811
) -> None:
    """The entry's storage.endpoint answers 200 with a web page, as a captive portal or a wrong host does.
    `data ls` said "(no objects)" and exited 0, as if the product had no data. It is one error naming the
    endpoint without the credential in its URL. Mutation: drop the check in `_pages` -> "(no objects)", red."""
    endpoint = answering(PAGE)
    client, _ = patched_clients
    _register_with_storage(client, endpoint=endpoint.replace("http://", "http://user:s3cret@"))
    for var, value in {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
                       "AWS_DEFAULT_REGION": "us-east-1", "AWS_MAX_ATTEMPTS": "1"}.items():
        monkeypatch.setenv(var, value)

    assert cli.main(["data", "ls", "demo-map"]) == 1
    out, err = capsys.readouterr()
    assert (f"error: the S3 endpoint {endpoint} answered the listing of bucket 'test-bucket' with something "
            "that isn't an S3 listing (text/html)\n") in err
    assert "hint: sign in to the network if it asks, or check the endpoint" in err
    assert "(no objects)" not in out and "s3cret" not in out + err and "Traceback" not in err

def test_cli_enclave_bump_shows_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter,
) -> None:
    monkeypatch.setattr("mintd.cli.enclave_bump", lambda *a, **k: None)
    _an_enclave(tmp_path / "m.yaml")
    cli.main(["enclave", "bump", "demo-map", "--manifest", str(tmp_path / "m.yaml")])
    assert any(
        "Bumping demo-map" in e[1] for e in recording_reporter.events_of("status")
    )


def test_cli_enclave_pull_shows_outer_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter,
) -> None:
    from mintd.enclave import EnclaveManifest
    # The fake pull leaves no manifest behind; the handler reads it back for
    # the D7 missing report, which the real pull has always guaranteed exists.
    EnclaveManifest(enclave_name="test").save(tmp_path / "m.yaml")
    monkeypatch.setattr("mintd.cli.enclave_pull", lambda *a, **k: (Path("."), []))
    monkeypatch.chdir(tmp_path)
    cli.main(["enclave", "pull", "--manifest", str(tmp_path / "m.yaml")])
    assert ("status", "Pulling enclave data...") in recording_reporter.events


def test_cli_enclave_pull_dvc_op_error_names_producer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients,
    recording_reporter, capsys: pytest.CaptureFixture[str],
) -> None:
    from mintd._dvc_ops import DvcPullError
    from mintd.enclave import EnclavePullError
    monkeypatch.setattr(
        "mintd.cli.enclave_pull",
        _raises(EnclavePullError("repo-b", DvcPullError("x"))),
    )
    monkeypatch.chdir(tmp_path)
    _an_enclave(tmp_path / "m.yaml")
    rc = cli.main(["enclave", "pull", "--manifest", str(tmp_path / "m.yaml")])
    assert rc == 1
    errs = recording_reporter.events_of("error")
    hint = errs[0][2] or ""
    assert errs and "repo-b" in hint
    # `pull` takes a positional repo, not --repo — the retry hint must be runnable.
    assert "--repo" not in hint
    assert "mintd enclave pull repo-b" in hint
    assert "Traceback" not in capsys.readouterr().err


def test_cli_enclave_pull_not_in_repo_hint_is_not_pin_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients,
    recording_reporter,
) -> None:
    """A not-DVC-initialized enclave must not get the misleading pin/repo hint
    (slice 47, Q3) — the pin/repo are fine; the fix is `dvc init`."""
    from mintd._dvc_ops import DvcNotInRepoError
    from mintd.enclave import EnclavePullError
    monkeypatch.setattr(
        "mintd.cli.enclave_pull",
        _raises(EnclavePullError("repo-b", DvcNotInRepoError("nope"))),
    )
    monkeypatch.chdir(tmp_path)
    _an_enclave(tmp_path / "m.yaml")
    rc = cli.main(["enclave", "pull", "--manifest", str(tmp_path / "m.yaml")])
    assert rc == 1
    hint = recording_reporter.events_of("error")[0][2] or ""
    assert "pin/repo" not in hint
    assert "dvc init" in hint.lower()


def test_cli_enclave_pull_path_not_found_keeps_pin_repo_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients,
    recording_reporter,
) -> None:
    """A genuine pin/repo failure (path missing at rev) keeps the pin/repo hint."""
    from mintd._dvc_ops import DvcImportPathNotFound
    from mintd.enclave import EnclavePullError
    monkeypatch.setattr(
        "mintd.cli.enclave_pull",
        _raises(EnclavePullError("repo-b", DvcImportPathNotFound("missing"))),
    )
    monkeypatch.chdir(tmp_path)
    _an_enclave(tmp_path / "m.yaml")
    rc = cli.main(["enclave", "pull", "--manifest", str(tmp_path / "m.yaml")])
    assert rc == 1
    hint = recording_reporter.events_of("error")[0][2] or ""
    assert "pin/repo" in hint
    # `pull` takes a positional repo, not --repo — the retry hint must be runnable.
    assert "--repo" not in hint
    assert "mintd enclave pull repo-b" in hint


def test_cli_enclave_bump_force_producer_error_is_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients,
    recording_reporter, capsys: pytest.CaptureFixture[str],
) -> None:
    """`bump --force` reaches ProducerView.at_head without the check_project
    reachability gate, so an unreachable producer surfaces as ProducerError.
    The handler must render it as a clean error, not a traceback."""
    from mintd.producer import ProducerError
    monkeypatch.setattr(
        "mintd.cli.enclave_bump",
        _raises(ProducerError.unreachable("demo-map", "a" * 40)),
    )
    rc = cli.main(
        ["enclave", "bump", "demo-map", "--force", "--manifest", str(tmp_path / "m.yaml")]
    )
    assert rc == 1
    errs = recording_reporter.events_of("error")
    assert errs and errs[0][2]  # has a non-empty hint
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "verb"),
    [(["enclave", "add", "demo-map", "--pin", "a" * 40], "enclave_add"), (["enclave", "bump", "demo-map", "--force"], "enclave_bump")],
)
def test_enclave_add_and_bump_force_give_an_unreachable_producer_the_shared_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter, argv: list[str], verb: str,
) -> None:
    """Not "check the repo/pin arguments": the shared hint names the gh fix,
    here the insteadOf lines for an SSH catalog URL."""
    from mintd.errors import unreachable_repo_hint
    from mintd.producer import ProducerError

    url = "git@github.com:example-lab/demo.git"
    monkeypatch.setattr(cli, verb, _raises(ProducerError.unreachable(url, "a" * 40)))
    if verb == "enclave_bump":  # add writes the manifest; bump needs one there
        _an_enclave(tmp_path / "m.yaml")
    assert cli.main([*argv, "--manifest", str(tmp_path / "m.yaml")]) == 1
    assert recording_reporter.events_of("error")[0][2] == unreachable_repo_hint(url)


def test_cli_enclave_bump_force_catalog_not_found_is_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients,
    recording_reporter, capsys: pytest.CaptureFixture[str],
) -> None:
    """`bump --force` resolves the catalog entry directly (bypassing
    check_project), so a removed/offline entry raises CatalogNotFound. The
    handler must render it cleanly, not as a traceback."""
    from mintd.catalog import CatalogNotFound
    monkeypatch.setattr(
        "mintd.cli.enclave_bump",
        _raises(CatalogNotFound("demo-map not in registry")),
    )
    rc = cli.main(
        ["enclave", "bump", "demo-map", "--force", "--manifest", str(tmp_path / "m.yaml")]
    )
    assert rc == 1
    errs = recording_reporter.events_of("error")
    assert errs and errs[0][2]  # has a non-empty hint
    assert "Traceback" not in capsys.readouterr().err


def test_cli_enclave_bump_force_missing_repo_url_is_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients,
    recording_reporter, capsys: pytest.CaptureFixture[str],
) -> None:
    """A catalog entry with no repository.github_url raises ValueError on the
    force path; the handler must render it cleanly, not as a traceback."""
    monkeypatch.setattr(
        "mintd.cli.enclave_bump",
        _raises(ValueError("catalog entry 'demo-map' has no repository.github_url")),
    )
    rc = cli.main(
        ["enclave", "bump", "demo-map", "--force", "--manifest", str(tmp_path / "m.yaml")]
    )
    assert rc == 1
    errs = recording_reporter.events_of("error")
    assert errs and errs[0][2]  # has a non-empty hint
    assert "Traceback" not in capsys.readouterr().err


def test_cli_enclave_bump_malformed_manifest_points_at_manifest(
    tmp_path: Path, patched_clients, recording_reporter,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A malformed enclave_manifest.yaml raises pydantic ValidationError (a
    ValueError subclass) at load; the handler must point at the local manifest,
    not misattribute it to the producer/catalog, and not traceback."""
    m_path = tmp_path / "m.yaml"
    m_path.write_text("enclave_name: test\napproved_products: notalist\n")
    rc = cli.main(["enclave", "bump", "demo-map", "--manifest", str(m_path)])
    assert rc == 1
    hint = recording_reporter.events_of("error")[0][2] or ""
    assert "manifest" in hint.lower()
    assert "producer" not in hint.lower()
    assert "Traceback" not in capsys.readouterr().err


def test_cli_registry_sync_shows_refresh_status(
    monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter,
) -> None:
    client, _ = patched_clients
    monkeypatch.setattr(client, "sync", lambda: 0)
    cli.main(["registry", "sync"])
    assert ("status", "Refreshing registry cache...") in recording_reporter.events


def test_spinner_dvc_handlers_thread_reporter_into_the_ops_factories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recording_reporter,
) -> None:
    """Pins fix #2: every spinner-wrapped dvc handler must pass the reporter
    into the factory that builds its DvcOps, so dvc subprocess stderr flows
    through the spinner (passthrough_stderr), not raw to the terminal.

    Two factories since the issue30 split: `data push`/`data verify` never
    resolve the catalog (push also resolves git ops, for its pointer check),
    `data import`/`enclave pull` need the catalog too. Both spies
    append to one list — all four handlers must still thread the reporter."""
    captured: list = []
    client = InMemoryCatalogClient()
    _register_demo_map(client)
    fake_dvc = _FakeDvcOps()
    monkeypatch.setattr("mintd.cli.Config.load", classmethod(lambda cls, path=None: cls()))
    monkeypatch.setattr("mintd.cli._resolve_catalog_client", lambda cfg, **_: client)

    def dvc_only_spy(config, reporter=None, **_):
        captured.append(reporter)
        return fake_dvc

    monkeypatch.setattr("mintd.cli._resolve_dvc_ops", dvc_only_spy)
    monkeypatch.setattr("mintd.cli.enclave_pull", lambda *a, **k: (Path("."), []))
    from mintd.enclave import EnclaveManifest
    # The fake pull leaves no manifest behind; the handler reads it back for
    # the D7 missing report, which the real pull has always guaranteed exists.
    EnclaveManifest(enclave_name="test").save(tmp_path / "m.yaml")

    (tmp_path / ".dvc").mkdir(exist_ok=True)  # a project: import stops outside one
    monkeypatch.chdir(tmp_path)  # before `data push`: it commits from the cwd's project
    cli.main(["data", "push"])
    cli.main(["data", "verify", "--path", str(tmp_path)])
    cli.main(["data", "import", "demo-map", "--dest-root", str(tmp_path)])
    cli.main(["enclave", "pull", "--manifest", str(tmp_path / "m.yaml")])

    assert len(captured) == 4
    assert all(r is recording_reporter for r in captured)


@pytest.mark.parametrize("json_out", [False, True], ids=["text", "json"])
def test_a_multi_line_finding_hint_prints_aligned_under_its_first_line(capsys, json_out: bool) -> None:
    """A hint of several lines prints each under the first, after the 💡, not
    at column 0. --json keeps the hint as one string with its newlines.

    Mutation: print the hint in one f-string again -> the text case red."""
    f = CheckFinding(severity="error", section="producer", message="m", kind="dvc_folder_unlisted",
                     hint="to record the folder again: mintd data add data/final\nthen check again: mintd check")
    cli._render_findings([f], json_out=json_out)
    out = capsys.readouterr().out
    if json_out:
        assert json.loads(out.splitlines()[0])["hint"] == f.hint
    else:
        lines = out.splitlines()
        i = next(n for n, line in enumerate(lines) if "💡" in line)
        assert lines[i] == "    💡 to record the folder again: mintd data add data/final"
        assert lines[i + 1] == "       then check again: mintd check"


def test_no_handler_calls_sys_stderr_directly() -> None:
    """Meta-test: the set of functions in cli.py that call
    `print(..., file=sys.stderr)`, asserted by set equality. Pins the
    slice-38a print→reporter migration. Set equality, not `offenders == []`,
    so the literal can only shrink: a name that stops writing to stderr must
    be removed from it, and a new `file=sys.stderr` writer must be added
    deliberately.

    SCOPE HOLE CLOSED (1b). The matcher used to read `file=` keywords only, so
    `sys.stderr.write(...)` and the positional form already in-tree at
    `cli.py:198` (`self.print_usage(sys.stderr)`) were both invisible: a new
    handler using either would not have reddened this test. All three forms
    now count. The allowlist is unchanged and that is the measured result, not
    an assumption — widening finds exactly the same six names, because
    `cli.py:198`'s enclosing `error` was already allowlisted. So this closes an
    evasion without relabelling anything, which is the only honest way to close
    a ratchet hole.

    A method is listed with its class (`_Going.__call__`), so allowing one class's method allows no other's.

    Allowlist rationale:
      - _MintdArgumentParser.error: argparse framework override (not a handler).
      - _render_bump_blocked: shared renderer; 38b cleanup candidate.
      - _Going.__call__: an argparse action (not a handler). It warns while parsing, before a reporter
        exists, and `Reporter.warn` prints nothing under `--json`, where an old script must still see it.
    """
    import ast
    src = Path("src/mintd/cli.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    parent: dict = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node

    allowlist = {"_MintdArgumentParser.error", "_render_bump_blocked", "_Going.__call__"}
    writers: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        def _is_stderr(expr: ast.expr) -> bool:
            return (
                isinstance(expr, ast.Attribute)
                and expr.attr == "stderr"
                and isinstance(expr.value, ast.Name)
                and expr.value.id == "sys"
            )

        uses_stderr = (
            # print(..., file=sys.stderr)
            any(kw.arg == "file" and _is_stderr(kw.value) for kw in node.keywords)
            # self.print_usage(sys.stderr)  — positional
            or any(_is_stderr(arg) for arg in node.args)
            # sys.stderr.write(...)
            or (isinstance(node.func, ast.Attribute) and _is_stderr(node.func.value))
        )
        if not uses_stderr:
            continue
        # Walk up to the enclosing FunctionDef.
        cur = node
        fn_name = None
        while cur in parent:
            cur = parent[cur]
            if isinstance(cur, ast.FunctionDef):
                owner = parent.get(cur)
                fn_name = f"{owner.name}.{cur.name}" if isinstance(owner, ast.ClassDef) else cur.name
                break
        writers.add(fn_name or "<module>")

    assert writers == allowlist, (
        f"unexpected sys.stderr writers: {sorted(writers - allowlist)}; "
        f"stale allowlist entries: {sorted(allowlist - writers)}"
    )


# ---------------------------------------------------------------------------
# Slice 38b — completion-line richness (check (e): state what happened)
# ---------------------------------------------------------------------------


def test_format_duration_cases() -> None:
    from mintd.cli import _format_duration

    assert _format_duration(0.142) == "142ms"
    assert _format_duration(12.4) == "12s"
    assert _format_duration(185) == "3m05s"


def _write_import_dvc(path: Path, *, url: str, rev: str, size: int, nfiles: int) -> None:
    path.write_text(
        "deps:\n"
        f"- path: outputs/final.parquet\n"
        "  repo:\n"
        f"    url: {url}\n"
        f"    rev_lock: {rev}\n"
        "outs:\n"
        f"- path: final.parquet\n"
        f"  size: {size}\n"
        f"  nfiles: {nfiles}\n",
        encoding="utf-8",
    )


def test_import_summary_parses_import_dvc(tmp_path: Path) -> None:
    from mintd.cli import _import_summary

    dvc = tmp_path / "final.parquet.dvc"
    _write_import_dvc(
        dvc, url="https://github.com/example-org/data_src", rev="deadbeef1234", size=2048, nfiles=3
    )
    summary = _import_summary([dvc])
    assert summary["pin"] == "deadbeef1234"
    assert summary["producer_repo"] == "https://github.com/example-org/data_src"
    assert summary["total_bytes"] == 2048
    assert summary["file_count"] == 3
    assert summary["dest"] == str(tmp_path)
    assert summary["landed"] == str(tmp_path / "final.parquet")


def test_import_summary_falls_back_on_non_import_dvc(tmp_path: Path) -> None:
    from mintd.cli import _import_summary

    dvc = tmp_path / "raw.csv.dvc"
    dvc.write_text("outs:\n- path: raw.csv\n  size: 99\n", encoding="utf-8")
    summary = _import_summary([dvc])
    assert summary["pin"] is None
    assert summary["producer_repo"] is None
    assert summary["total_bytes"] == 99
    assert summary["file_count"] == 1


def test_cli_data_pull_success_shows_count_size_elapsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter
) -> None:
    from mintd.data_ops import PullSummary

    (tmp_path / ".dvc").mkdir()
    monkeypatch.setattr(
        "mintd.cli.data_pull",
        lambda *a, **k: PullSummary(targets_pulled=4, total_bytes=2048, elapsed_s=12.4),
    )
    rc = cli.main(["data", "pull", "--path", str(tmp_path)])
    assert rc == 0
    msg = recording_reporter.events_of("success")[-1][1]
    assert "4 file(s)" in msg
    assert "2 KB" in msg
    assert "in 12s" in msg


def test_cli_data_pull_success_omits_size_when_zero_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter
) -> None:
    from mintd.data_ops import PullSummary

    (tmp_path / ".dvc").mkdir()
    monkeypatch.setattr(
        "mintd.cli.data_pull",
        lambda *a, **k: PullSummary(targets_pulled=2, total_bytes=0, elapsed_s=1.0),
    )
    rc = cli.main(["data", "pull", "--path", str(tmp_path)])
    assert rc == 0
    msg = recording_reporter.events_of("success")[-1][1]
    assert "2 file(s)" in msg
    assert "KB" not in msg and "MB" not in msg


def test_cli_data_import_success_shows_provenance_and_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter
) -> None:
    client, _ = patched_clients
    _register_demo_map(client)
    dvc = tmp_path / "final.parquet.dvc"
    _write_import_dvc(
        dvc, url="https://github.com/example-org/demo-map", rev="abc1234def0", size=4096, nfiles=2
    )
    monkeypatch.setattr("mintd.cli.import_product", lambda *a, **k: [dvc])
    rc = cli.main(["data", "import", "demo-map", "--dest-root", str(tmp_path)])
    assert rc == 0
    msg = recording_reporter.events_of("success")[-1][1]
    assert "imported demo-map" in msg
    assert "abc1234" in msg
    assert "2 file(s)" in msg
    assert "4 KB" in msg


def test_cli_data_import_json_mode_no_checkmark_on_stdout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client, _ = patched_clients
    _register_demo_map(client)
    dvc = tmp_path / "final.parquet.dvc"
    _write_import_dvc(
        dvc, url="https://github.com/example-org/demo-map", rev="abc1234def0", size=4096, nfiles=2
    )
    monkeypatch.setattr("mintd.cli.import_product", lambda *a, **k: [dvc])
    rc = cli.main(["--json", "data", "import", "demo-map", "--dest-root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "✓" not in out
    payload = json.loads(out)
    assert payload["pin"] == "abc1234def0"
    assert payload["total_bytes"] == 4096


def test_cli_config_validate_success_shows_target_and_latency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recording_reporter
) -> None:
    from mintd.config_ops import ValidationStep

    class _Cfg:
        storage_endpoint = "https://s3.example.com"
        aws_profile_name = "mintd"

    monkeypatch.setattr("mintd.cli.Config.load", classmethod(lambda cls, path=None: _Cfg()))
    monkeypatch.setattr(
        "mintd.cli.config_ops.validate_config",
        lambda *a, **k: [ValidationStep(name="s3", status="ok", message="ok", latency_ms=42)],
    )
    rc = cli.main(["config", "validate", "--bucket", "my-bucket"])
    assert rc == 0
    msg = recording_reporter.events_of("success")[-1][1]
    assert "s3://my-bucket" in msg
    assert "s3.example.com" in msg
    assert "mintd" in msg
    assert "42ms" in msg


def test_cli_check_renders_severity_footer(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    findings = [
        CheckFinding(severity="error", section="schema", message="bad", kind="generic"),
        CheckFinding(severity="warning", section="consumer", message="meh", kind="drift"),
    ]
    monkeypatch.setattr("mintd.cli.check_project", lambda *a, **kw: findings)
    rc = cli.main(["check", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 1
    assert "1 error(s), 1 warning(s)" in out
    assert "consumer" in out and "schema" in out


def test_cli_check_clean_footer_says_no_issues(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("mintd.cli.check_project", lambda *a, **kw: [])
    rc = cli.main(["check", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "no issues found" in out


def test_cli_data_pull_error_count_exits_nonzero_with_summary_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter
) -> None:
    """Slice C (pull-all audit, fix 4): version-aware targets fast-sync could
    not serve make `mintd data pull` exit non-zero, with a summary error line
    pointing at the per-target errors (each already carries its own hint: a
    targeted retry, or, for a target refused for GitHub access, the fix to
    make first). No ✓ success line."""
    from mintd.data_ops import PullSummary

    (tmp_path / ".dvc").mkdir()
    monkeypatch.setattr(
        "mintd.cli.data_pull",
        lambda *a, **k: PullSummary(
            targets_pulled=3, total_bytes=2048, elapsed_s=2.0, error_count=2,
        ),
    )
    rc = cli.main(["data", "pull", "--path", str(tmp_path)])
    assert rc == 1
    errs = recording_reporter.events_of("error")
    assert len(errs) == 1
    _, msg, hint = errs[0]
    assert "2 target(s) failed" in msg
    assert "3 file(s) pulled" in msg
    assert "says what to do next" in hint
    assert recording_reporter.events_of("success") == []


def test_cli_data_pull_error_count_zero_still_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter
) -> None:
    """Slice C: the imports-only full-fallback shape (error_count=0) keeps
    the pre-fix behavior — exit 0, ✓ success line."""
    from mintd.data_ops import PullSummary

    (tmp_path / ".dvc").mkdir()
    monkeypatch.setattr(
        "mintd.cli.data_pull",
        lambda *a, **k: PullSummary(
            targets_pulled=2, total_bytes=0, elapsed_s=1.0, error_count=0,
        ),
    )
    rc = cli.main(["data", "pull", "--path", str(tmp_path)])
    assert rc == 0
    assert recording_reporter.events_of("error") == []
    assert "2 file(s)" in recording_reporter.events_of("success")[-1][1]


def test_cli_data_pull_error_count_json_mode_includes_errors_and_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter
) -> None:
    """Slice C, json mode: the result payload carries an `errors` count and
    the exit code is still non-zero."""
    from mintd.data_ops import PullSummary

    (tmp_path / ".dvc").mkdir()
    recording_reporter.json_mode = True
    monkeypatch.setattr(
        "mintd.cli.data_pull",
        lambda *a, **k: PullSummary(
            targets_pulled=1, total_bytes=512, elapsed_s=0.5, error_count=1,
        ),
    )
    rc = cli.main(["data", "pull", "--path", str(tmp_path)])
    assert rc == 1
    payloads = recording_reporter.events_of("result")
    assert payloads and payloads[-1][1] == {
        "pulled": 1, "bytes": 512, "elapsed_s": 0.5, "errors": 1,
    }


def test_cli_data_pull_incomplete_targets_exit_nonzero_no_success_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter
) -> None:
    """Pull-all audit follow-up: per-file download failures that survived the
    retries (incomplete_targets) leave the out absent from the workspace — the
    run must exit non-zero with reporter.error naming the target, NOT print
    the ✓ success line (previously: warn + '✓ pulled' + exit 0)."""
    _, dvc_ops = patched_clients
    fast_fake = _FakeFastSyncOps()
    fast_fake.result = FastPullResult(
        success=False,
        synced_count=0,
        fallback_targets=[],
        incomplete_targets=["data/final"],
        files_dir_failures=["data/final: b.csv: 404"],
        reason="per-file download failures (not demoted to dvc pull): data/final",
    )
    monkeypatch.setattr("mintd.cli._resolve_fast_sync_ops", lambda cfg: fast_fake)
    (tmp_path / ".dvc").mkdir()
    _with_default_remote(tmp_path)
    rc = cli.main(["data", "pull", "data/final", "--path", str(tmp_path)])
    assert rc == 1
    assert recording_reporter.events_of("success") == []
    errors = recording_reporter.events_of("error")
    assert any(
        "data/final" in msg and hint == "retry just this target: mintd data pull data/final"
        for _, msg, hint in errors
    )
    assert any("pull incomplete" in msg for _, msg, _h in errors)
    # Not "a retry command": a target refused for GitHub access has none.
    assert any("says what to do next" in (h or "") for _, msg, h in errors if "pull incomplete" in msg)
    # Never handed to the plain dvc pull fallback.
    assert dvc_ops.pull_calls == []


def test_cli_data_clone_pull_errors_exit_nonzero_no_success_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter
) -> None:
    """Pull-all audit fix 4, clone surface: when the post-clone pull could
    not serve targets (CloneResult.pull_error_count > 0), `mintd data clone`
    must NOT print '✓ cloned ...' and must exit non-zero — previously the
    PullSummary was discarded and CI saw success with the product missing."""
    from mintd.data import CloneResult

    def _stub(client, dvc_ops, registry_git_ops, fast_sync_ops, **kwargs):
        return CloneResult(
            dest=Path("/tmp/sentinel"), rev="abc1234def",
            remote_bucket="my-bucket", pull_error_count=2,
        )

    monkeypatch.setattr("mintd.cli.clone_and_pull_product", _stub)
    rc = cli.main(["data", "clone", "demo-map"])
    assert rc == 1
    assert recording_reporter.events_of("success") == []
    errors = recording_reporter.events_of("error")
    assert len(errors) == 1
    _, msg, hint = errors[0]
    assert "pull incomplete" in msg
    assert "2 target(s) failed" in msg
    assert "says what to do next" in hint and "retry command" in hint


def test_cli_data_clone_pull_errors_json_mode_includes_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter
) -> None:
    """Clone json mode: the result payload carries the pull `errors` count
    and the exit code is non-zero."""
    from mintd.data import CloneResult

    recording_reporter.json_mode = True

    def _stub(client, dvc_ops, registry_git_ops, fast_sync_ops, **kwargs):
        return CloneResult(
            dest=Path("/tmp/sentinel"), rev=None, remote_bucket=None,
            pull_error_count=1,
        )

    monkeypatch.setattr("mintd.cli.clone_and_pull_product", _stub)
    rc = cli.main(["data", "clone", "demo-map"])
    assert rc == 1
    payloads = recording_reporter.events_of("result")
    assert payloads and payloads[-1][1]["errors"] == 1


def test_cli_data_clone_zero_pull_errors_keeps_success_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter
) -> None:
    """Clone with a clean pull (pull_error_count=0) keeps the ✓ line and
    exit 0 — the failure path must not regress the happy path."""
    from mintd.data import CloneResult

    def _stub(client, dvc_ops, registry_git_ops, fast_sync_ops, **kwargs):
        return CloneResult(dest=Path("/tmp/sentinel"), rev=None, remote_bucket=None)

    monkeypatch.setattr("mintd.cli.clone_and_pull_product", _stub)
    rc = cli.main(["data", "clone", "demo-map"])
    assert rc == 0
    assert recording_reporter.events_of("error") == []
    assert any(
        "cloned demo-map" in msg
        for _, msg in recording_reporter.events_of("success")
    )


# --- registry branch collisions never reach the user as a traceback --------


def test_cli_register_branch_exists_names_branch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    recording_reporter,
    patched_clients,
) -> None:
    """A registration branch the registry already has is an error and a hint, not a traceback."""
    from mintd._registry_git_ops import RegistryBranchExists

    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    _git_repo(tmp_path)
    client, _ = patched_clients

    def _raise(*a: Any, **kw: Any) -> None:
        raise RegistryBranchExists(
            ["git", "push"], "! [rejected] (fetch first)", "register/test_project",
        )

    monkeypatch.setattr(client, "register", _raise)

    rc = cli.main(["register", str(tmp_path)])

    assert rc == 1
    errs = recording_reporter.events_of("error")
    assert len(errs) == 1
    _, msg, hint = errs[0]
    assert "register/test_project" in msg
    # No PR open on it is the dead end: the hint says how to clear the branch, too.
    assert hint is not None and "gh pr list" in hint and "--delete register/test_project" in hint
    assert "Traceback" not in capsys.readouterr().err


def test_cli_register_gh_unavailable_exits_one_with_hint(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    recording_reporter,
    patched_clients,
) -> None:
    """A missing or unauthenticated gh when register opens its PR is an error
    and a hint, not a traceback. Mutation: drop register's gh mapping -> red."""
    from mintd._registry_git_ops import GhAuthError

    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    _git_repo(tmp_path)
    client, _ = patched_clients

    def _raise(*a: Any, **kw: Any) -> None:
        raise GhAuthError("gh: not authenticated")

    monkeypatch.setattr(client, "register", _raise)

    rc = cli.main(["register", str(tmp_path)])

    assert rc == 1
    errs = recording_reporter.events_of("error")
    assert len(errs) == 1
    _, msg, hint = errs[0]
    assert hint is not None and "gh auth status" in hint
    assert "Traceback" not in capsys.readouterr().err


# ---------------------------------------------------------------------------
# P2a (issue13) — the three check_project gates must be handed a catalog client
#
# A project with one approved product in enclave_manifest.yaml is blocked from
# check, release AND register by a finding about mintd's own wiring.
# These tests deliberately do NOT patch `mintd.cli.check_project` — the three
# existing register tests (:663/:688/:706) do, which is why the suite misses it.
# ---------------------------------------------------------------------------


def test_registry_register_with_enclave_manifest_reaches_client_register(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    stage_enclave_manifest(tmp_path)
    _git_repo(tmp_path)  # register needs the project committed
    client, _ = patched_clients
    _register_demo_map(client)
    registered: list[str] = []
    real_register = client.register

    def spy(metadata: Metadata, **kwargs: Any):
        registered.append(metadata.project.name)
        return real_register(metadata, **kwargs)

    monkeypatch.setattr(client, "register", spy)

    rc = cli.main(["register", str(tmp_path)])

    assert rc == 0
    assert registered == ["test_project"]


def test_plain_check_resolves_a_catalog_client(
    tmp_path: Path,
    patched_clients,
) -> None:
    """Pins fix 3 (the hoist): plain `check` resolves a client best-effort, so
    an enclave consumer has a default surface that reports it healthy. Stays
    red after the publish/register fixes alone."""
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    stage_enclave_manifest(tmp_path)
    client, _ = patched_clients
    _register_demo_map(client)

    rc = cli.main(["check", str(tmp_path)])

    assert rc == 0


def test_plain_check_without_registry_url_still_reports_catalog_unresolved(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard on fix 3: best-effort resolution must not swallow the
    diagnostic on a machine with no registry_url."""
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    stage_enclave_manifest(tmp_path)
    monkeypatch.setattr("mintd.cli.Config.load", classmethod(lambda cls, path=None: cls()))

    def _no_registry_url(*a: Any, **kw: Any):
        raise ConfigError("registry_url required for this command; set it in ...")

    monkeypatch.setattr("mintd.cli._resolve_catalog_client", _no_registry_url)

    rc = cli.main(["check", str(tmp_path)])

    out = capsys.readouterr().out
    assert rc == 1
    assert "catalog client not provided" in out


def test_check_upgrades_unreachable_registry_prints_an_error_not_a_traceback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    """A registry that cannot be cloned is a documented failure path."""
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    stage_enclave_manifest(tmp_path)
    client, _ = patched_clients

    def _unreachable(name: str):
        raise GitOpError(
            ["git", "clone", "--depth=1", "/nonexistent/registry.git"],
            "fatal: repository '/nonexistent/registry.git' does not exist",
        )

    monkeypatch.setattr(client, "fetch", _unreachable)

    rc = cli.main(["check", str(tmp_path), "--upgrades"])

    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert rc == 1
    assert "cannot read the catalog" in output
    assert "does not exist" in output  # git's own words reach the user
    assert "Traceback" not in output


def test_every_check_project_call_site_passes_a_client() -> None:
    """Meta-test: every `check_project(...)` call in src/mintd passes a
    `client=` keyword. This is the anti-drift ratchet that keeps "one gate"
    enforceable without making the parameter keyword-required (unit A owns
    that migration).

    Allowlist rationale — `data.py`'s import-bump call is inert for this
    defect: `_find_consumer_finding_for_target` matches on
    `source == <.dvc file>`, and enclave-manifest findings carry
    `source=<manifest>`, so they never select a bump target. Asserted by set
    equality, so the allowlist can only shrink.
    """
    import ast

    src_dir = Path(__file__).resolve().parents[1] / "src" / "mintd"
    offenders: set[str] = set()
    for path in sorted(src_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if name != "check_project":
                continue
            if not any(kw.arg == "client" for kw in node.keywords):
                offenders.add(path.name)

    assert offenders == {"data.py"}, (
        f"check_project call sites missing client=: {sorted(offenders)}"
    )


# ---------------------------------------------------------------------------
# P2b (issue30) — local commands must not demand a registry_url they never use
# ---------------------------------------------------------------------------


def _local_data_argv(verb: str, tmp_path: Path) -> list[str]:
    target = tmp_path / "raw.csv"
    target.write_text("data")
    return {
        "add": ["data", "add", str(target)],
        "pull": ["data", "pull", "--path", str(tmp_path)],
        "push": ["data", "push"],
        "verify": ["data", "verify"],
        "remove": ["data", "remove", "raw.csv"],
    }[verb]


@pytest.fixture
def unconfigured_machine(monkeypatch: pytest.MonkeyPatch) -> _FakeDvcOps:
    """A laptop with no registry_url: the real `_resolve_catalog_client` raises
    ConfigError off the default Config. `SubprocessDvcOps` is replaced at the
    constructor so no dvc subprocess runs, whichever factory builds it."""
    dvc_ops = _FakeDvcOps()
    monkeypatch.setattr("mintd.cli.Config.load", classmethod(lambda cls, path=None: cls()))
    monkeypatch.setattr("mintd.cli.SubprocessDvcOps", lambda **kwargs: dvc_ops)
    monkeypatch.setattr(
        "mintd.cli._resolve_fast_sync_ops", lambda cfg: _fallback_fast_sync()
    )
    return dvc_ops


@pytest.mark.parametrize("verb", ["add", "pull", "push", "verify", "remove"])
def test_local_data_commands_do_not_require_registry_url(
    verb: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    unconfigured_machine: _FakeDvcOps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All five wrap dvc and never contact the catalog."""
    _with_default_remote(tmp_path)
    _stage_tracked_out(tmp_path)
    dvc_ops = unconfigured_machine
    monkeypatch.chdir(tmp_path)  # `data push` commits from the cwd's project

    rc = cli.main(_local_data_argv(verb, tmp_path))

    err = capsys.readouterr().err
    assert "registry_url" not in err
    assert rc == 0
    assert any([
        dvc_ops.add_calls, dvc_ops.pull_calls, dvc_ops.push_calls,
        dvc_ops.status_calls, dvc_ops.remove_calls,
    ]), f"`data {verb}` never reached its DVC work"


def test_local_data_handlers_never_build_a_catalog_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unconfigured_machine: _FakeDvcOps,
) -> None:
    """The structural twin: not merely tolerating a missing registry_url, but
    never asking for the collaborator in the first place."""
    (tmp_path / ".dvc").mkdir()
    _with_default_remote(tmp_path)

    def must_not_call(*a: Any, **kw: Any) -> None:
        pytest.fail("local data handlers must not build a catalog client")

    monkeypatch.setattr("mintd.cli._resolve_catalog_client", must_not_call)
    monkeypatch.chdir(tmp_path)  # `data push` commits from the cwd's project

    for verb in ("add", "pull", "push", "verify", "remove"):
        assert cli.main(_local_data_argv(verb, tmp_path)) == 0


def test_enclave_pull_allows_the_relative_default_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter,
) -> None:
    """The guard must not break the ordinary invocation.

    `--manifest` defaults to a RELATIVE `enclave_manifest.yaml`, whose parent
    is `.` — which always resolves to the process cwd. Standing in the enclave
    and typing `mintd enclave pull` has to keep working, or the guard has
    broken the only path anyone actually uses.
    """
    called = []
    # Object-form on purpose: the pinned substrate census counts string-form
    # `monkeypatch.setattr("mintd.…")` sites, and a new test should not move a
    # ratchet it has nothing to do with.
    monkeypatch.setattr(
        cli, "enclave_pull", lambda *a, **k: called.append(1) or (Path("."), []),
    )
    from mintd.enclave import EnclaveManifest
    # The fake pull leaves no manifest behind; the handler reads it back for
    # the D7 missing report, which the real pull has always guaranteed exists.
    EnclaveManifest(enclave_name="test").save(tmp_path / "enclave_manifest.yaml")
    monkeypatch.chdir(tmp_path)

    rc = cli.main(["enclave", "pull"])

    assert rc == 0
    assert called == [1]


def test_enclave_pull_refusal_hint_survives_spaces_and_carries_every_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter,
) -> None:
    """The hint is runnable AS PRINTED — including a path with a space, and
    including `--force`.

    Two review rounds found two separate defects in the f-string version of
    this hint: it dropped `--force` (so the pasted retry SKIPS already-
    downloaded products instead of re-fetching them — a different operation
    from the one the user asked for), and it did not quote, so an enclave
    under `~/…/My Drive/…` produced `cd /x/My Drive/enclave` — which `cd`s to
    `/x/My` and fails.

    Both are the same root cause: a concatenated string makes every flag
    something you can forget and every path something you can forget to quote.
    The hint is built as argv and joined with `shlex` now, so this test asserts
    against `shlex.split` round-tripping rather than against a literal.
    """
    import shlex

    called = []
    monkeypatch.setattr(
        cli, "enclave_pull", lambda *a, **k: called.append(1) or (Path("."), []),
    )
    enclave = tmp_path / "My Drive" / "enclave_x"
    enclave.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)

    rc = cli.main([
        "enclave", "pull", "demo-map",
        "--manifest", str(enclave / "audit.yaml"), "--force",
    ])

    assert rc == 1
    assert called == [], "the pull ran anyway; the guard is decorative"
    errors = [e for e in recording_reporter.events if e[0] == "error"]
    assert any("must run from inside the enclave" in e[1] for e in errors), errors
    hint = next(e[2] for e in errors if e[2])
    cd_part, _, retry_part = hint.partition(" && ")
    # the `cd` target survives shlex round-trip as ONE argument, spaces intact
    assert shlex.split(cd_part) == ["cd", str(enclave)]
    # and every flag the user gave is carried into the retry
    assert shlex.split(retry_part) == [
        "mintd", "enclave", "pull", "demo-map",
        "--manifest", "audit.yaml", "--force",
    ]


def test_enclave_pull_refusal_names_one_filesystem_root_not_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter,
) -> None:
    """The message compares resolved paths, so it must PRINT resolved paths.

    `Path.cwd()` is physical by definition — POSIX `getcwd` resolves symlinks —
    so an unresolved `enclave_dir` printed beside it showed two roots that look
    unrelated: "must run from inside the enclave (/tmp/x/enclave), not from
    /private/tmp/x" on any macOS, where `/tmp` is itself a symlink. The user
    cannot tell those are the same place.
    """
    monkeypatch.setattr(cli, "enclave_pull", lambda *a, **k: (Path("."), []))
    real = tmp_path / "real"
    (real / "enclave").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.chdir(tmp_path)

    cli.main(["enclave", "pull", "--manifest", str(link / "enclave" / "m.yaml")])

    msg = next(e[1] for e in recording_reporter.events if e[0] == "error")
    assert str(real / "enclave") in msg, msg
    assert str(link) not in msg, f"unresolved path leaked into the message: {msg}"


def test_enclave_pull_missing_manifest_is_an_error_not_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, recording_reporter,
) -> None:
    """A missing manifest reports; it does not raise.

    `EnclaveManifest.load` raises `FileNotFoundError`, which was in none of the
    handler's except arms, so it reached the user as a raw traceback. The cwd
    guard added in this unit funnels every user into exactly this path — stand
    in the enclave, run it — so leaving the leak would have traded one bad
    message for a stack trace. `_handle_enclave_list` and
    `_handle_enclave_verify` already fixed the identical leak; this mirrors them.
    """
    monkeypatch.chdir(tmp_path)

    rc = cli.main(["enclave", "pull"])

    assert rc == 1
    errors = [e for e in recording_reporter.events if e[0] == "error"]
    assert any(e[1].startswith("not inside an enclave project (no enclave_manifest.yaml at ") for e in errors), errors
    assert any(e[2] and "--manifest" in e[2] for e in errors), errors


# ---------------------------------------------------------------------------
# P5 — one producer, many subscriptions (issue33)
# ---------------------------------------------------------------------------


def test_enclave_add_second_path_warns_pin_was_inherited(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """D1's consequence must reach the user AT ADD TIME. If the recorded pin
    predates the newly added path the add still succeeds and the PULL is what
    fails, so the add names the remedy.

    Asserts SHORT tokens only: Reporter writes through a rich Console bound to
    stderr, which soft-wraps at 80 columns off a tty, so a long phrase can be
    split across lines.
    """
    client, _ = patched_clients
    _register_demo_map(client)
    manifest = tmp_path / "enclave_manifest.yaml"

    cli.main([
        "enclave", "add", "demo-map", "--pin", "a" * 40,
        "--source-path", "data/final/a", "--manifest", str(manifest),
    ])
    capsys.readouterr()  # discard first-add output

    rc = cli.main([
        "enclave", "add", "demo-map",
        "--source-path", "data/final/b", "--manifest", str(manifest),
    ])

    err = capsys.readouterr().err
    assert rc == 0
    assert "inherited" in err
    assert "bump" in err
    assert "demo-map" in err
    # The md5 drift rule reports a path published after the pin as drift, so
    # bare `bump` moves the pin; the advisory must not send users through
    # `--force`, which skips every guard (M17).
    assert "--force" not in err


def test_enclave_add_hints_only_name_flags_the_parser_accepts() -> None:
    """The MissingPrimaryDataProduct hint used to say `--path`, a flag this
    parser does not define — following it exited 64 with `unrecognized
    arguments`. Ratchet over the whole handler rather than that one string, so
    any future hint naming a nonexistent flag fails here too.

    Static: no doubles, and no producer resolve (which is what raises the
    exception in the first place, and would need a real repo to reach).
    """
    import inspect
    import re as _re

    parser = cli._build_parser()
    enclave = parser._subparsers._group_actions[0].choices["enclave"]
    add = enclave._subparsers._group_actions[0].choices["add"]
    accepted = {opt for action in add._actions for opt in action.option_strings}

    source = inspect.getsource(cli._handle_enclave_add)
    # `hint="..."` keywords and `_hint(<type>, "...")`'s positional hint.
    hints = _re.findall(r'(?:hint=|_hint\([^"\']*)(["\'])(.*?)\1', source, _re.S)
    named = {f for _, text in hints for f in _re.findall(r"--[a-z][a-z0-9-]*", text)}

    assert named, "no hints found; the regex or the handler moved"
    assert "--source-path" in named
    assert named <= accepted, f"hints name flags the parser rejects: {named - accepted}"


def test_enclave_list_distinguishes_all_from_primary(
    patched_clients, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """An `--all` row and a bare primary both have source_path None, so the
    list rendered them identically — on the very screen the AlreadyApproved
    hint and D2's refusal both send users to."""
    manifest = tmp_path / "enclave_manifest.yaml"
    manifest.write_text("""
enclave_name: test-enclave
approved_products:
  - repo: demo-map
    registry_entry: e
    pin: 4f7c2a1
    source_path: data/final/a
  - repo: demo-map
    registry_entry: e
    pin: 4f7c2a1
    all: true
  - repo: demo-map
    registry_entry: e
    pin: 4f7c2a1
downloaded: []
transferred: []
""")

    cli.main(["enclave", "list", "--manifest", str(manifest)])

    out, _ = capsys.readouterr()
    assert "data/final/a" in out
    assert "<all>" in out
    assert out.count("<primary>") == 1


def test_enclave_remove_ambiguous_exits_one_without_traceback(
    patched_clients, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """D2: refuse rather than wipe subscriptions the user did not name."""
    client, _ = patched_clients
    _register_demo_map(client)
    manifest = tmp_path / "enclave_manifest.yaml"
    cli.main(["enclave", "add", "demo-map", "--pin", "a" * 40,
              "--source-path", "data/final/a", "--manifest", str(manifest)])
    cli.main(["enclave", "add", "demo-map",
              "--source-path", "data/final/b", "--manifest", str(manifest)])
    capsys.readouterr()
    before = manifest.read_bytes()

    rc = cli.main(["enclave", "remove", "demo-map", "--manifest", str(manifest)])

    err = capsys.readouterr().err
    assert rc == 1
    assert "Traceback" not in err
    assert "data/final/a" in err
    assert "data/final/b" in err
    assert manifest.read_bytes() == before


def test_enclave_remove_primary_and_source_path_exits_64(
    patched_clients, tmp_path: Path
) -> None:
    """argparse mutex: the three remove selectors conflict → exit 64."""
    with pytest.raises(SystemExit) as exc:
        cli.main([
            "enclave", "remove", "demo-map",
            "--source-path", "data/final/a", "--primary",
            "--manifest", str(tmp_path / "enclave_manifest.yaml"),
        ])
    assert exc.value.code == 64


def test_enclave_add_does_not_claim_inheritance_when_it_resolved_its_own_pin(
    patched_clients,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The advisory must key on "this add INHERITED a pin", not on "the repo
    now has more than one row". They diverge when the sibling's pin is not
    inheritable -- here a hand-edited empty pin, which `enclave_add`
    deliberately declines to inherit -- and the row-count version then names a
    pin that was never recorded.

    Needs no producer resolve: with the sibling's pin blank, an explicit --pin
    is taken verbatim rather than refused by D1.
    """
    from mintd.enclave import ApprovedProduct, EnclaveManifest

    client, _ = patched_clients
    _register_demo_map(client)
    manifest = tmp_path / "enclave_manifest.yaml"
    EnclaveManifest(
        enclave_name="test",
        approved_products=[
            ApprovedProduct(repo="demo-map", registry_entry="x", pin="",
                            source_path="data/final/a"),
        ],
    ).save(manifest)

    rc = cli.main([
        "enclave", "add", "demo-map", "--pin", "b" * 40,
        "--source-path", "data/final/b", "--manifest", str(manifest),
    ])

    err = capsys.readouterr().err
    assert rc == 0
    assert len(EnclaveManifest.load(manifest).approved_products) == 2
    assert "inherited" not in err, "nothing was inherited; the sibling pin is blank"


def test_render_findings_distinguishes_rows_by_message_not_field_path(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """D-D's render half: `_render_findings` prints `prefix [severity]
    source: message` — `field_path` is invisible outside `--json`, which is
    why the per-row label had to land in the MESSAGE."""
    source = Path("enclave_manifest.yaml")
    findings = [
        CheckFinding(severity="info", section="consumer",
                     message=f"up to date ({label})", source=source,
                     field_path="approved_products[demo-map]",
                     kind="up_to_date")
        for label in ("data/final/a", "data/final/b", "<primary>")
    ]

    rc = cli._render_findings(findings, json_out=False)
    out = capsys.readouterr().out

    assert rc == 0
    assert "up to date (data/final/a)" in out
    assert "up to date (data/final/b)" in out
    assert "up to date (<primary>)" in out
    assert "approved_products" not in out


def test_data_import_escaping_path_is_reported_not_raised(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    """The containment guard's raise site must render like every other
    documented failure. `data clone` already catches `UnknownProductPath`;
    the import handler did not, so a leading slash in `--path` — an ordinary
    typo — exited `main()` as a Python traceback.

    Mutation: drop the `_hint(UnknownProductPath, …)` line in
    `_handle_data_import` -> this reddens.
    """
    client, dvc_ops = patched_clients
    _register_demo_map(client)

    rc = cli.main(
        ["data", "import", "demo-map", "--path", "/etc", "--dest-root", str(tmp_path)]
    )

    assert rc == 1
    assert dvc_ops.calls == []
    err = " ".join(capsys.readouterr().err.split())
    assert "outside the import root" in err
    # The hint is the only thing distinguishing this clause from the bare
    # `_hint(ValueError)` around it, which also renders the message.
    assert "relative to the producer" in err


def test_data_import_escaping_full_name_is_contained(
    tmp_path: Path,
    patched_clients,
) -> None:
    """The namespace comes from the SAME untrusted entry as the output path,
    so a guard anchored on `dest_root / full_name` would measure an escaped
    path against an equally escaped base and pass. Anchor is `dest_root`.

    `_import_namespace`'s one-component rule now refuses `..` before the
    containment check ever runs, so this test reddens on the namespace rule;
    the containment anchor is owned by the output-path tests (and is now
    `nested_root`, which the namespace rule is what makes safe).
    """
    client, dvc_ops = patched_clients
    data = json.loads(MINIMAL.read_text(encoding="utf-8"))
    data["project"]["name"] = "demo-map"
    data["project"]["full_name"] = "../../../../elsewhere"
    data["repository"]["github_url"] = "https://github.com/example-org/demo-map"
    data["data_products"]["primary"] = "outputs/main.parquet"
    client.register(Metadata.model_validate(data))

    rc = cli.main(
        ["data", "import", "demo-map", "--dest-root", str(tmp_path / "imports")]
    )

    assert rc == 1
    assert dvc_ops.calls == []


def test_data_import_bump_renders_an_unreachable_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    """`--bump` reads the catalog now (product name -> namespace) where it
    used to `del client`, so an unreachable registry became a NEW failure
    mode on this path — and `GitCatalogClient.fetch` raises `GitOpError`,
    which the bump handler did not catch. Offline / VPN-gated registries are
    ordinary for this fleet, so it must render, not traceback.

    Mutation: make `GitOpError` a plain `Exception` -> traceback.
    """
    client, _ = patched_clients
    _register_demo_map(client)

    def _unreachable(*a: object, **k: object):
        raise GitOpError(["git", "fetch"], "Could not resolve host: github.com")

    monkeypatch.setattr(client, "fetch", _unreachable)

    rc = cli.main(["data", "import", "demo-map", "--bump"])

    assert rc == 1
    err = capsys.readouterr().err
    assert "Could not resolve host" in err


def test_data_import_bump_renders_a_bad_namespace(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    """The namespace guard's raise site on the `--bump` arm. That arm's
    except chain did not catch `UnknownProductPath` (a `ValueError`) and
    neither does `main()`, so without the handler `mintd data import ..
    --bump` exits through a raw traceback.

    Whitespace-normalised because the reporter wraps long messages at the
    terminal width, which can split the phrase across lines.

    Mutation: make `UnknownProductPath` a plain `ValueError` -> traceback
    (`--bump` has only `_hint(DvcOpError, …)`).
    """
    (tmp_path / ".dvc").mkdir(exist_ok=True)  # a project: import stops outside one
    monkeypatch.chdir(tmp_path)

    rc = cli.main(["data", "import", "..", "--bump"])

    assert rc == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "single folder name" in err


_AMBIGUOUS_DVC = """\
deps:
- path: outputs/main.parquet
  repo:
    url: https://github.com/example-org/demo-map
    rev_lock: {sha}
outs:
- path: {out}
  md5: d41d8cd98f00b204e9800998ecf8427e.dir
"""


def test_data_import_duplicate_pointer_reports_instead_of_tracebacking(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    """Two `.dvc` under one namespace recording the same producer path make
    `_imports_index` raise `AmbiguousImport` on the PLAIN import arm — the
    handler caught it only under `--bump`, so a consumer holding a legacy
    plus a mirrored pointer got a raw traceback out of `main()`.

    Mutation: make `AmbiguousImport` a plain `Exception` -> traceback, this
    reddens.
    """
    client, _dvc_ops = patched_clients
    _register_demo_map(client)
    ns = tmp_path / "data_demo-map"
    ns.mkdir()
    (ns / "main.parquet.dvc").write_text(_AMBIGUOUS_DVC.format(sha="a" * 40, out="main.parquet"))
    (ns / "legacy.dvc").write_text(_AMBIGUOUS_DVC.format(sha="b" * 40, out="legacy"))

    rc = cli.main(["data", "import", "demo-map", "--dest-root", str(tmp_path)])

    assert rc == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "record the same producer path" in err
    assert "remove one" in err


@pytest.mark.parametrize("lands", [True, False], ids=["landed", "landed-nothing"])
def test_data_import_reads_the_producer_only_when_nothing_landed(
    lands: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients
) -> None:
    """The producer URL does not exist, so ANY read of it fails.

    landed: a healthy import never touches the producer (no extra git or
    network work). landed-nothing: the unreadable producer is a named error,
    not a traceback and not a silent exit 0, and the fresh import leaves no
    pointer behind.

    Mutations: always read the producer, or drop the gate's `dest.is_file()`
    arm (this output is a single file) -> `landed` is rc 1; never read it,
    or delete the `except FetchError` arm -> `landed-nothing` reddens.
    """
    client, dvc_ops = patched_clients
    _register_demo_map(client, github_url=str(tmp_path / "gone.git"))
    if not lands:
        dvc_ops.import_lands_nothing = {"outputs/main.parquet"}
    root = tmp_path / "imports"
    rc = cli.main(["data", "import", "demo-map", "--dest-root", str(root)])
    err = " ".join(capsys.readouterr().err.split())
    pointer = root / "data_demo-map" / "outputs" / "main.parquet.dvc"
    if lands:
        assert rc == 0, err
        assert pointer.is_file()
    else:
        assert rc == 1, err
        # The shared unreachable-producer hint (`unreachable_repo_hint`).
        assert "could not be read" in err and "could not reach the producer's repository" in err
        assert "Traceback" not in err
        assert not pointer.exists()


def _undeliverable_producer(tmp_path: Path, client: InMemoryCatalogClient) -> str:
    """A producer git repo declaring `data/good/` (pinned) and `data/final/`
    (a `.dir` out with no S3 version ID on a version-aware remote), registered
    as `test_project`. Returns its commit, for `--rev`: the fake records a
    40-character rev as the pin, so the diagnosis reads this repo there."""
    from tests._harness.git import _git

    producer = tmp_path / "producer"
    producer.mkdir()
    stage_dvc_project(producer, declared=("data/good/", "data/final/"))
    write_pointer(producer, "data/good", files={"a.csv": "v-1"})
    write_pointer(producer, "data/final", is_dir=True, version_id=None)
    _git(["init", "-q", "-b", "main"], cwd=producer)
    _git(["add", "-A"], cwd=producer)
    _git(["commit", "-q", "-m", "producer"], cwd=producer)
    meta = json.loads((producer / "metadata.json").read_text(encoding="utf-8"))
    meta["repository"]["github_url"] = str(producer)
    client.register(Metadata.model_validate(meta))
    return _git(["rev-parse", "HEAD"], cwd=producer).strip()


def test_cli_data_pull_stops_on_a_cut_pointer_with_its_name_and_a_hint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pointer cut right after `files:` used to pull as an empty folder at
    exit 0. The pull stops before any download: exit 1, the file named, the
    way out given, no traceback.

    Mutations: make `PointerCutShort` a plain Exception, so `cli.main`'s
    `MintdError` arm misses it -> the error escapes, red; let
    `outs_for_target` swallow it -> the pull runs, rc 0, red.
    """
    monkeypatch.setenv("COLUMNS", "1000")  # the path is checked whole; a wrap can split one
    _, dvc_ops = patched_clients
    stage_dvc_project(tmp_path)
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "final.dvc").write_text("outs:\n- path: final\n  hash: md5\n  files:\n")

    rc = cli.main(["data", "pull", "--path", str(tmp_path)])
    err = " ".join(capsys.readouterr().err.split())

    assert rc == 1, err
    assert "final.dvc is cut short or damaged: the file list of final is missing" in err
    assert "restore it from git" in err and "Traceback" not in err
    assert dvc_ops.pull_calls == []


def test_data_import_stops_on_a_producer_pointer_cut_short(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The producer committed a pointer cut right after `files:`. The import
    lands nothing, and the delivery verdict that explains why used to call
    the cut folder "pinned (empty directory out)". Now it stops on the cut
    pointer, naming it.

    Mutation: read a null file list as `[]` -> the import is accepted, rc 0.
    """
    monkeypatch.setenv("COLUMNS", "1000")  # the path is checked whole; a wrap can split one
    from tests._harness.git import _git

    client, dvc_ops = patched_clients
    producer = tmp_path / "producer"
    producer.mkdir()
    stage_dvc_project(producer, declared=("data/final/",))
    (producer / "data").mkdir()
    (producer / "data" / "final.dvc").write_text("outs:\n- path: final\n  hash: md5\n  files:\n")
    _git(["init", "-q", "-b", "main"], cwd=producer)
    _git(["add", "-A"], cwd=producer)
    _git(["commit", "-q", "-m", "producer"], cwd=producer)
    meta = json.loads((producer / "metadata.json").read_text(encoding="utf-8"))
    meta["repository"]["github_url"] = str(producer)
    client.register(Metadata.model_validate(meta))
    sha = _git(["rev-parse", "HEAD"], cwd=producer).strip()
    dvc_ops.import_lands_nothing = {"data/final"}

    rc = cli.main(["data", "import", "test_project", "--path", "data/final/", "--rev", sha,
                   "--dest-root", str(tmp_path / "imports")])
    err = " ".join(capsys.readouterr().err.split())

    assert rc == 1, err
    assert "final.dvc is cut short or damaged" in err and "Traceback" not in err


def test_data_import_at_a_broken_rev_over_an_import_asks_for_force_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients
) -> None:
    """A forced `--rev` re-import that lands nothing puts the previous import
    back, so the retry the hint names needs `--force` again; without it the
    retry stops on "already imports". Mutation: drop the `--force` wording
    from the `--rev` hint -> this reddens."""
    client, dvc_ops = patched_clients
    sha = _undeliverable_producer(tmp_path, client)
    root = tmp_path / "imports"
    args = ["data", "import", "test_project", "--path", "data/final/", "--rev", sha, "--dest-root", str(root)]
    assert cli.main(args) == 0, capsys.readouterr().err
    pointer = root / "data_test_project" / "data" / "final.dvc"
    before = pointer.read_bytes()

    dvc_ops.import_lands_nothing = {"data/final"}
    rc = cli.main([*args, "--force"])
    err = " ".join(capsys.readouterr().err.split())

    assert rc == 1, err
    assert "import a later --rev with --force" in err
    assert pointer.read_bytes() == before


def test_data_import_all_keeps_what_landed_and_names_the_output_it_cannot_deliver(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two outputs, one deliverable and one not.

    The deliverable output lands and stays and is named; the import exits 1
    naming the other. The transfer is faked (`import_lands_nothing`); the
    diagnosis is real: the producer is a git repo whose `data/final.dvc` is a
    `.dir` out with no S3 version ID on a version-aware remote.

    Mutation: delete the `_require_deliverable(...)` call -> rc 0.
    """
    monkeypatch.setenv("COLUMNS", "1000")  # paths are checked whole; a wrap can split one
    client, dvc_ops = patched_clients
    sha = _undeliverable_producer(tmp_path, client)
    dvc_ops.import_lands_nothing = {"data/final"}

    root = tmp_path / "imports"
    rc = cli.main([
        "data", "import", "test_project", "--path", "data/good/", "--path", "data/final/", "--rev", sha,
        "--dest-root", str(root),
    ])
    err = " ".join(capsys.readouterr().err.split())

    assert rc == 1, err
    assert "'data/final/' of 'test_project'" in err and "cannot be delivered" in err
    assert "run 'mintd check' in" in err  # `--rev` here only gives the fake a real pin
    assert "1 of 2 outputs were imported before this failure" in err and "good" in err
    ns = root / "data_test_project" / "data"
    assert (ns / "good.dvc").is_file() and (ns / "good" / "payload").is_file()
    assert not (ns / "final.dvc").exists() and not (ns / "final").exists()


def test_data_import_all_refuses_before_any_output_lands_when_a_later_one_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two outputs: a file already sits at the second output's pointer path. Every
    destination is checked before the first dvc call, so the import is refused
    before the first output lands, rather than half done. (An output that
    fails in dvc after an earlier one landed keeps that one:
    `test_data_import_all_keeps_what_landed_and_names_the_output_it_cannot_deliver`.)

    Mutation: check each destination as its output is imported -> `good/` lands, red.
    """
    monkeypatch.setenv("COLUMNS", "1000")  # the path is checked whole; a wrap can split one
    client, _dvc_ops = patched_clients
    sha = _undeliverable_producer(tmp_path, client)
    root = tmp_path / "imports"
    ns = root / "data_test_project" / "data"
    ns.mkdir(parents=True)
    (ns / "final.dvc").write_text("not a pointer\n")

    rc = cli.main([
        "data", "import", "test_project", "--path", "data/good/", "--path", "data/final/", "--rev", sha,
        "--dest-root", str(root),
    ])
    err = " ".join(capsys.readouterr().err.split())

    assert rc != 0, err
    assert "final.dvc is not a `dvc import` pointer" in err
    assert not (ns / "good").exists() and not (ns / "good.dvc").exists(), err
    assert (ns / "final.dvc").read_text() == "not a pointer\n"


def _reachable_raises(root: str) -> set[str]:
    """Exception NAMES raised by `src/mintd/data.py` functions reachable from
    `root`, following calls to other module-level functions in that file.

    Derived, not listed: a raise site added to a helper `import_product`
    already calls is picked up with no literal to remember. Three raise sites
    in this unit (`UnknownProductPath`, `GitOpError`, `AmbiguousImport`)
    shipped with no handler on this arm.

    SCOPE HOLES, stated rather than closed: it sees `raise` statements only
    (never an implicit `AttributeError` — `_section` is what covers those),
    and only module-level `def`s in data.py (a helper moved to another module
    disappears from the walk). `_EXPECTED_HINTS` below is the tripwire for
    both: the set is pinned, so a name appearing OR vanishing fails loudly.
    """
    tree = ast.parse((Path(cli.__file__).parent / "data.py").read_text(encoding="utf-8"))
    fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    raised: set[str] = set()
    seen: set[str] = set()
    todo = [root]
    while todo:
        name = todo.pop()
        if name in seen or name not in fns:
            continue
        seen.add(name)
        for node in ast.walk(fns[name]):
            if isinstance(node, ast.Raise) and node.exc is not None:
                func = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
                if isinstance(func, ast.Attribute):  # ProducerError.unreachable(...)
                    func = func.value
                if isinstance(func, ast.Name):
                    raised.add(func.id)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                todo.append(node.func.id)
    return raised


#: Every exception plain `data import` must render, and the hint fragment that
#: proves it rendered with ITS OWN hint (its class hint, or the `_hint(...)`
#: naming its type) rather than a broader one's. Without the hints, a single
#: `_hint(Exception, ...)` around the block passes every case here.
_EXPECTED_HINTS: dict[str, str | None] = {
    "AmbiguousImport": None,
    # Raised behind `client.fetch` (`CatalogCache.ensure_fresh` -> git
    # clone/fetch/reset), so it is inside the handler's `try` without being
    # visible to a scan of data.py.
    "GitOpError": "check GitHub access with `gh auth status`",
    "ImportDestinationExists": None,
    # A pointer in the product's folder that can't be read: named with why, and no hint to move it away.
    "UnreadablePointer": None,
    # D16 made the stale-backup refusal reachable from the PLAIN import arm as
    # well as `--bump`. Its own type, and its own hint, because the general
    # arm's advice ("remove the existing directory") names the backup holding
    # the last complete copy of the payload — the one action D14 exists to
    # prevent.
    "StaleBackupExists": "nothing was deleted or overwritten",
    # The postcondition: dvc exited 0 and landed nothing the producer can
    # deliver. Its hint is computed per case, so the raise carries it.
    "UndeliverableImport": "ask the producer",
    "MissingPrimaryDataProduct": None,
    "NoTrackedOutputs": None,
    # `--all` reads the producer's tree at the pin (`_tracked_at`): a producer
    # that can't be reached gets the same advice as `--rev` reading metadata.
    "ProducerError": "could not reach the producer's repository",
    "UnknownProductPath": "relative to the producer",
    "ValueError": None,
}

#: Exception types whose constructor is not a bare message.
_EXC_ARGS: dict[str, tuple[Any, ...]] = {
    "GitOpError": (["git", "fetch"], "boom"),
    "ProducerError": ("unreachable", "/no/such/producer", "HEAD", "boom"),
    "UndeliverableImport": ("boom", "ask the producer"),
}


def test_import_raise_sites_all_have_a_handler_case() -> None:
    """The tripwire for `_reachable_raises`' two scope holes.

    A NEW name means a raise site nothing renders — make it a `MintdError` (or
    give it a `_hint(...)` in `_handle_data_import`), then add the entry. A VANISHED name means the walk went blind (a helper moved out of
    data.py), not that the raise site is gone.
    """
    assert _reachable_raises("import_product") | {"GitOpError"} == set(_EXPECTED_HINTS)


@pytest.mark.parametrize("exc_name", sorted(_EXPECTED_HINTS))
def test_data_import_renders_every_reachable_exception(
    exc_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    patched_clients,
) -> None:
    """Every exception type reachable inside `_handle_data_import`'s non-bump
    `with _hint(...)` block renders through the reporter with rc 1 — with its own hint — never
    a raw traceback out of `main()` (which renders only `MintdError`).

    The type is raised from the `dvc_ops.import_` boundary — the last call in
    that block — because what is under test is the hint each type renders
    with, not each raise site's own trigger.

    Mutations: make a type a plain exception, or drop a `_hint` line or class
    hint it relies on -> the matching case reddens.
    """
    client, dvc_ops = patched_clients
    _register_demo_map(client)
    from mintd import data as data_mod

    exc_type = getattr(data_mod, exc_name, None) or getattr(builtins, exc_name)

    def _raise(**_: Any) -> Path:
        raise exc_type(*_EXC_ARGS.get(exc_name, ("boom",)))

    monkeypatch.setattr(dvc_ops, "import_", _raise)

    rc = cli.main(["data", "import", "demo-map", "--dest-root", str(tmp_path)])

    assert rc == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "boom" in err
    hint = _EXPECTED_HINTS[exc_name]
    if hint is not None:
        assert hint in err, "rendered without its own clause's hint"


def test_a_corrupt_registry_entry_is_an_error_not_a_traceback(
    patched_clients,
    recording_reporter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--bump` reads the catalog (product name -> namespace), which it did not
    before. Neither `pydantic.ValidationError` nor `yaml.YAMLError` was caught
    on that arm or in `main()`, so one merge-conflict marker in someone else's
    registry file exited through a stack trace. `main()` catches it now, so
    every catalog-reading verb is covered, not just this one.

    Mutation: make `CatalogEntryInvalid` a plain `Exception` -> raises.
    """
    from mintd.catalog import CatalogEntryInvalid

    client, _ = patched_clients
    monkeypatch.setattr(client, "fetch", lambda name: (_ for _ in ()).throw(
        CatalogEntryInvalid("catalog entry is unreadable (/r/demo-map.yaml): boom")
    ))

    rc = cli.main(["data", "import", "demo-map", "--bump"])

    assert rc == 1
    msg = recording_reporter.events_of("error")[-1][1]
    assert "unreadable" in msg
    assert "demo-map.yaml" in msg


def test_check_reports_an_undeliverable_output_with_its_repair(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients
) -> None:
    """End to end through `cli.main`: the delivery gate's finding renders as
    an error line, its repair on the 💡 line, the severity footer counts it,
    and the exit code is 1 — so a CI step running `mintd check` fails on a
    product no consumer could import. Real `check_project`; `patched_clients`
    only keeps the config and the clients off the developer's machine.

    Mutation: severity "warning" in `_check_data_products_delivery` -> rc 0, reddens.
    """
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    stage_undeliverable_primary(tmp_path)

    rc = cli.main(["check", str(tmp_path)])
    out = capsys.readouterr().out

    assert rc == 1
    assert "no issues found" not in out
    assert "cannot be delivered by 'mintd data import'" in out
    assert "💡" in out and "mintd data push" in out
    assert "1 error(s), 0 warning(s)" in out


def test_check_reports_an_unreadable_dvc_lock_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients
) -> None:
    """The delivery gate reads dvc.lock on every `check`; a lock dvc itself
    would reject must come out as an error line and exit 1, never as a
    traceback (the standing rule for every documented failure path)."""
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    stage_dvc_project(tmp_path)
    (tmp_path / "dvc.yaml").write_text(
        "stages:\n  build:\n    cmd: run\n    outs:\n    - data/final\n", encoding="utf-8"
    )
    (tmp_path / "dvc.lock").write_text(
        "schema: '2.0'\nstages:\n  build:\n    cmd: run\n    outs:\n    - data/final\n", encoding="utf-8"
    )

    rc = cli.main(["check", str(tmp_path)])
    captured = capsys.readouterr()

    assert rc == 1
    assert "could not read dvc.lock" in captured.out
    assert "Traceback" not in captured.out + captured.err


def test_registry_register_refuses_an_output_without_version_ids(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients
) -> None:
    """`register` advertises the product and pushes nothing, so it has no
    later step that could pin the outputs: the unpinned state blocks it
    outright. Real `check_project` through the real handler."""
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    stage_undeliverable_primary(tmp_path)
    client, _ = patched_clients

    rc = cli.main(["register", str(tmp_path)])
    out = capsys.readouterr().out

    assert rc == 1
    assert "cannot be delivered by 'mintd data import'" in out
    assert "mintd publish" not in out and "mintd release" not in out  # neither pins data
    with pytest.raises(CatalogNotFound):
        client.fetch("test_project")


def _spy_on_register(client: InMemoryCatalogClient, monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    real = client.register

    def spy(*a: Any, **kw: Any) -> Any:
        calls.append(a)
        return real(*a, **kw)

    monkeypatch.setattr(client, "register", spy)
    return calls


def test_registry_register_refuses_while_a_pointer_differs_from_head(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    """The pointer `mintd data push` rewrote is pinned on disk, so `check`
    passes, but importers read the commit. Register refuses until it is
    committed, and then until an untracked note is committed or ignored: the
    whole tree counts, as for `release`; an ignored file does not.

    Mutations: delete the `if unseen:` refusal -> arm 1 registers; query
    without untracked files -> `scratch.txt` registers.
    """
    from tests._harness.git import _git

    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    stage_undeliverable_primary(tmp_path)
    _git(["init", "-q", "-b", "main"], cwd=tmp_path)
    _git(["add", "-A"], cwd=tmp_path)
    _git(["commit", "-q", "-m", "track"], cwd=tmp_path)
    write_pointer(tmp_path, "data/final", files={"a.parquet": "v-1"})  # what data push leaves
    client, _ = patched_clients
    calls = _spy_on_register(client, monkeypatch)

    rc = cli.main(["register", str(tmp_path)])
    err = " ".join(capsys.readouterr().err.split())
    assert rc == 1, err
    assert "data/final.dvc" in err and "commit and push" in err
    assert calls == []
    with pytest.raises(CatalogNotFound):
        client.fetch("test_project")

    _git(["commit", "-q", "-am", "pin"], cwd=tmp_path)
    (tmp_path / "scratch.txt").write_text("not a pointer\n")
    rc = cli.main(["register", str(tmp_path)])
    err = " ".join(capsys.readouterr().err.split())
    assert rc == 1, err
    assert "uncommitted changes: scratch.txt" in err  # the whole tree, as release

    (tmp_path / ".gitignore").write_text("scratch.txt\n")
    _git(["add", ".gitignore"], cwd=tmp_path)
    _git(["commit", "-q", "-m", "ignore scratch"], cwd=tmp_path)
    assert cli.main(["register", str(tmp_path)]) == 0, capsys.readouterr().err
    assert len(calls) == 1
    client.fetch("test_project")


def test_registry_register_names_at_most_eight_files_and_the_count(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients
) -> None:
    """A commit touching hundreds of files must not print them all: the error
    names the first 8 and says how many there are. Nine files is the edge.

    Mutations: slice 9, or no cap -> `f8.txt` is named; drop the count, or
    count only above 9 -> "(9 in all)" is missing.
    """
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    _git_repo(tmp_path)
    for i in range(9):
        (tmp_path / f"f{i}.txt").write_text("x\n")

    rc = cli.main(["register", str(tmp_path)])
    err = " ".join(capsys.readouterr().err.split())
    assert rc == 1, err
    assert "f7.txt … (9 in all)" in err
    assert "f8.txt" not in err


def test_registry_register_needs_a_git_repository(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], patched_clients
) -> None:
    """Importers read a git history, so a project outside git cannot be
    imported and register refuses it, whatever words git uses (a tmp on its
    own filesystem says "...up to mount point"). A repo with no commits yet
    (what `mintd init` leaves) is refused too: importers could not read its
    metadata.json. Committed, it registers.

    Mutations: report nothing when git fails -> the plain directory
    registers; ask only about pointer files -> the uncommitted project
    registers.
    """
    from tests._harness.git import _git

    plain = tmp_path / "plain"
    plain.mkdir()
    shutil.copy(MINIMAL, plain / "metadata.json")
    rc = cli.main(["register", str(plain)])
    err = " ".join(capsys.readouterr().err.split())
    assert rc == 1, err
    assert "not a git repository" in err and "register needs a working git repository" in err

    unborn = tmp_path / "unborn"
    unborn.mkdir()
    shutil.copy(MINIMAL, unborn / "metadata.json")
    _git(["init", "-q", "-b", "main"], cwd=unborn)
    rc = cli.main(["register", str(unborn)])
    err = " ".join(capsys.readouterr().err.split())
    assert rc == 1, err
    assert "uncommitted changes: metadata.json" in err

    _git(["add", "-A"], cwd=unborn)
    _git(["commit", "-q", "-m", "project"], cwd=unborn)
    assert cli.main(["register", str(unborn)]) == 0, capsys.readouterr().err


def test_registry_register_refuses_when_git_cannot_answer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    patched_clients,
) -> None:
    """No git on PATH: register cannot tell whether the pointers are
    committed, so it fails closed with a message, not a traceback and not a
    silent pass. Mutation: treat that `GitOpError` as "no pointers" -> rc 0.
    """
    shutil.copy(MINIMAL, tmp_path / "metadata.json")
    client, _ = patched_clients
    monkeypatch.setenv("PATH", str(tmp_path / "no-bin"))

    rc = cli.main(["register", str(tmp_path)])
    err = " ".join(capsys.readouterr().err.split())
    assert rc == 1, err
    assert "git not installed" in err
    assert "Traceback" not in err
    with pytest.raises(CatalogNotFound):
        client.fetch("test_project")


def test_the_skipped_line_names_every_pointer() -> None:
    """Every skipped pointer is named, not the first eight and an ellipsis.
    Mutation: abbreviate the list -> red."""
    from mintd.cli import _skipped_line

    names = [f"data/ext/p{i}.dvc" for i in range(9)]
    line = _skipped_line(names)
    assert all(n in line for n in names)
    assert line.endswith("DVC never pushes or pulls them, because .gitignore rules exclude them")


@pytest.mark.parametrize(
    ("argv", "hook"),
    [
        (["data", "add", "x.csv"], "add_raises"),
        (["data", "verify"], "status_raises"),
        (["data", "remove", "x.csv"], "remove_raises"),
        (["data", "push"], "push_raises"),
        (["data", "import", "demo-map", "--dest-root", "."], "import_raises"),
    ],
)
def test_a_missing_dvc_exits_2_with_the_install_hint(
    argv: list[str], hook: str, patched_clients, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """A missing bundled dvc exits 2 from every DVC verb. The code and the hint
    ride on `DvcNotInstalled` itself and `main` renders them, so no verb can
    drop the 2 by catching `DvcOpError` first.

    Mutation: drop `exit_code = 2` from `DvcNotInstalled` -> rc 1, red. Or give
    data import's `_hint(DvcOpError, ...)` an `exit_code=1` -> its case reddens."""
    from mintd._dvc_ops import DvcNotInstalled

    client, dvc_ops = patched_clients
    _register_demo_map(client)
    setattr(dvc_ops, hook, DvcNotInstalled("mintd's bundled dvc is missing — reinstall mintd."))
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".dvc").mkdir()
    # A default remote, as lab repos name one: without it push stops before dvc runs.
    (tmp_path / ".dvc" / "config").write_text('[core]\n    remote = origin\n[remote "origin"]\n    url = s3://b/p\n')

    assert cli.main(argv) == 2
    err = " ".join(capsys.readouterr().err.split())
    assert "error: mintd's bundled dvc is missing" in err
    assert "hint: install DVC: pip install 'dvc[s3]'" in err


def test_a_missing_dvc_beside_a_pipeline_exits_2_from_push_and_pull(
    patched_clients, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Push lists each pipeline's stages before writing anything, and pull lists them to skip stale lock entries.
    With dvc missing, push said "dvc can't read dvc.yaml … fix dvc.yaml" at exit 1; both now say to install dvc.
    Mutation: push catches DvcOpError around the stage list again -> rc 1, red."""
    import yaml

    from mintd._dvc_ops import DvcNotInstalled

    _, dvc_ops = patched_clients
    missing = DvcNotInstalled("mintd's bundled dvc is missing — reinstall mintd.")
    dvc_ops.stage_names_raises = dvc_ops.pull_raises = dvc_ops.push_raises = missing
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".dvc").mkdir()
    (tmp_path / ".dvc" / "config").write_text('[core]\n    remote = origin\n[remote "origin"]\n    url = s3://b/p\n')
    (tmp_path / "dvc.yaml").write_text("stages:\n  build:\n    cmd: echo b > b.csv\n    outs: [b.csv]\n")
    (tmp_path / "dvc.lock").write_text(yaml.safe_dump({"schema": "2.0", "stages": {"build": {
        "cmd": "echo b > b.csv", "outs": [{"path": "b.csv", "hash": "md5", "md5": "0" * 32, "size": 2}]}}}))

    for argv in (["data", "push"], ["data", "pull"]):
        assert cli.main(argv) == 2, argv
        err = " ".join(capsys.readouterr().err.split())
        assert "error: mintd's bundled dvc is missing" in err and "hint: install DVC: pip install 'dvc[s3]'" in err
        assert "fix dvc.yaml" not in err


@pytest.mark.parametrize("how", ["rev-metadata-read", "dvc-clone"])
def test_a_token_in_the_catalog_url_is_never_printed(
    how: str, patched_clients, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A catalog URL can carry credentials; mintd prints URLs in the error line
    and the hint. Mutation: drop `strip_userinfo` from `Reporter.error` -> red."""
    import socket

    from mintd._dvc_ops import DvcImportRepoUnreachable

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        bare = f"127.0.0.1:{s.getsockname()[1]}/priv.git"
    url = f"http://alice:s3cr3tTOKEN@{bare}"
    client, dvc_ops = patched_clients
    _register_demo_map(client, github_url=url)
    argv = ["data", "import", "demo-map", "--dest-root", str(tmp_path)]
    if how == "rev-metadata-read":
        argv += ["--rev", "v1"]
    else:  # dvc's own clone failure echoes the URL
        dvc_ops.import_raises = DvcImportRepoUnreachable(
            f"dvc import failed (exit 1): ERROR: failed to import 'data/final/' - SCM error: "
            f"Failed to clone repo '{url}' to '/tmp/x': Connection refused", url,
        )

    assert cli.main(argv) == 1
    err = capsys.readouterr().err
    assert "s3cr3tTOKEN" not in err and "alice" not in err, err
    assert f"http://{bare}" in " ".join(err.split())


def test_check_findings_print_no_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    """`mintd check` prints findings itself, text and JSON."""
    finding = CheckFinding(
        severity="error", section="consumer", kind="pin_missing",
        message="producer pin missing: abc1234 not found in https://x-token:s3cr3tTOKEN@example.org/r.git",
        hint="see https://s3cr3tTOKEN@example.org/r.git",
    )
    for json_out in (False, True):
        cli._render_findings([finding], json_out=json_out)
        out = capsys.readouterr().out
        assert "s3cr3tTOKEN" not in out and "https://example.org/r.git" in out, out


def test_import_at_a_rev_from_an_unreachable_producer_names_its_url(
    patched_clients, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """`--rev` with no `--path` reads the producer's metadata before dvc runs, so
    the unreachable hint rides on the verb's `_hint`. A port bound and closed
    again refuses at once.

    Mutation: drop `_hint(ProducerError, _producer_unreachable)` from the plain
    import -> no hint, red."""
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{s.getsockname()[1]}/demo-map.git"
    client, _ = patched_clients
    _register_demo_map(client, github_url=url)

    assert cli.main(["data", "import", "demo-map", "--rev", "v1", "--dest-root", str(tmp_path)]) == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "error: unreachable:" in err
    assert f"hint: could not reach the producer's repository {url}: check your network" in err


def test_only_an_unreachable_producer_gets_the_unreachable_hint() -> None:
    """A wrong `--rev` or a missing metadata.json is not a network problem.
    Mutation: return the hint for every reason -> red."""
    from mintd.producer import ProducerError

    assert "could not reach" in (cli._producer_unreachable(ProducerError.unreachable("u", "v1")) or "")
    for err in (ProducerError.pin_missing("u", "v9"), ProducerError.metadata_missing("u", "v1")):
        assert cli._producer_unreachable(err) is None


def test_a_failed_dvc_import_exits_1_with_the_verbose_retry_hint(
    patched_clients, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Any other dvc failure on plain `data import` keeps exit 1 and the
    verb's own hint.

    Mutation: drop data import's `_hint(DvcOpError, ...)` -> no hint, red."""
    from mintd._dvc_ops import DvcOpError

    client, dvc_ops = patched_clients
    _register_demo_map(client)
    dvc_ops.import_raises = DvcOpError("boom")

    assert cli.main(["data", "import", "demo-map", "--dest-root", str(tmp_path)]) == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "error: boom" in err
    assert "hint: retry with --dvc-arg=-v for verbose DVC output" in err


def test_init_with_a_missing_dvc_exits_2_with_the_install_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], patched_init_ops,
) -> None:
    """`mintd init` raises the same `DvcNotInstalled` as the DVC verbs, so it
    exits 2 with the same hint.

    Mutation: give `_init_ops` its own `DvcNotInstalled` again -> red."""
    from mintd import _dvc_ops
    from mintd._init_ops import DvcNotInstalled

    assert DvcNotInstalled is _dvc_ops.DvcNotInstalled

    def _missing(target_dir: Path) -> None:
        raise DvcNotInstalled("mintd's bundled dvc is missing — reinstall mintd.")

    monkeypatch.setattr(patched_init_ops, "dvc_init", _missing)

    assert cli.main(["init", "data", "my_proj", "--path", str(tmp_path)]) == 2
    err = " ".join(capsys.readouterr().err.split())
    assert "error: mintd's bundled dvc is missing" in err
    assert "hint: install DVC: pip install 'dvc[s3]'" in err


def test_main_prints_an_error_and_its_hint_verbatim(
    patched_clients, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """`main` renders through rich, which would drop a `[x]` as markup and swap
    `:warning:` for an emoji. Both are user data here (a path, a dvc message).

    Mutation: drop `emoji=False` from the Reporter's stderr console -> red."""
    from mintd.errors import MintdError

    client, dvc_ops = patched_clients
    _register_demo_map(client)
    dvc_ops.import_raises = MintdError(
        "cannot read data/[x]/a.csv: :warning: denied", hint="see [docs] :warning:",
    )

    assert cli.main(["data", "import", "demo-map", "--dest-root", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "error: cannot read data/[x]/a.csv: :warning: denied" in err
    assert "hint: see [docs] :warning:" in err


def test_cli_error_arms_only_render_in_main() -> None:
    """Every error renders once, in `main`: no other except arm in cli.py only
    renders and returns an exit code. An error a verb can hit is a `MintdError`
    (hinted on its class, at its raise site, or by the verb's `_hint`), so this
    set can only shrink.

    The survivors: `main`'s two arms are the renderer; `NothingNewToPackage` is
    a success (two info lines, exit 0); `MetadataAlreadyV2` prints a report to
    stdout, not an error line.

    Mutation: put back `except ShareError as e: reporter.error(...); return 1`
    in `_handle_share_put` -> this reddens.
    """
    tree = ast.parse(Path(cli.__file__).read_text(encoding="utf-8"))

    def renders(stmt: ast.stmt) -> bool:
        if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
            return False
        func = stmt.value.func
        return (isinstance(func, ast.Attribute) and func.attr in {"error", "result", "warn", "info"}) or (
            isinstance(func, ast.Name) and func.id == "print"
        )

    found = {
        (fn.name, ast.unparse(arm.type) if arm.type else "")
        for fn in tree.body if isinstance(fn, ast.FunctionDef)
        for arm in ast.walk(fn) if isinstance(arm, ast.ExceptHandler)
        if len(arm.body) >= 2 and isinstance(arm.body[-1], ast.Return) and all(renders(s) for s in arm.body[:-1])
    }
    assert found == {
        ("main", "KeyboardInterrupt"),
        ("main", "MintdError"),
        ("_handle_enclave_package", "NothingNewToPackage"),
    }


def test_cli_data_import_json_paths_stay_relative_for_a_default_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, capsys: pytest.CaptureFixture[str],
) -> None:
    """The import root is resolved for the checks and for dvc, but what
    `--json` prints keeps the default `--dest-root`'s spelling: relative to
    the project, as before. Mutation: return the resolved paths -> absolute, red."""
    client, _ = patched_clients
    _register_demo_map(client)
    (tmp_path / ".dvc").mkdir(exist_ok=True)  # a project: import stops outside one
    monkeypatch.chdir(tmp_path)
    rc = cli.main(["--json", "data", "import", "demo-map"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0, payload
    assert payload["produced"] and all(Path(p).parts[:2] == ("data", "imports") for p in payload["produced"]), payload
    assert Path(payload["dest"]).parts[:2] == ("data", "imports"), payload


def _import_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fake, *argv: str) -> dict:
    """`mintd --json data import demo-map <argv>`, its pointers recording 4096
    bytes in 2 files, so the summary has something to report."""
    real = fake.import_

    def import_(**kw):
        written = real(**kw)
        for p in kw["dest"].parent.glob("*.dvc"):
            p.write_text(p.read_text().replace("    size: 0\n", "    size: 4096\n    nfiles: 2\n"))
        return written

    monkeypatch.setattr(fake, "import_", import_)
    rc = cli.main(["--json", "data", "import", "demo-map", *argv])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0, payload
    return payload


def test_cli_data_import_through_a_missing_folders_dotdot_reports_where_it_landed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, capsys: pytest.CaptureFixture[str],
) -> None:
    """`--dest-root foo/..` with `foo` missing: the import lands, and every path
    it reports is where it landed, so the summary reads the pointer back (a
    path through `foo/..` isn't there, and the summary reported no pin and
    0 bytes). Mutation: report the path as the caller spelled it -> red."""
    client, fake = patched_clients
    _register_demo_map(client)
    (tmp_path / ".dvc").mkdir(exist_ok=True)  # a project: import stops outside one
    monkeypatch.chdir(tmp_path)
    payload = _import_json(monkeypatch, capsys, fake, "--dest-root", "foo/..")
    assert all(Path(p).is_file() and ".." not in Path(p).parts for p in payload["produced"]), payload
    assert payload["pin"] and payload["producer_repo"] == "https://github.com/example-org/demo-map", payload
    assert payload["file_count"] == 2 and payload["total_bytes"] == 4096, payload


def test_cli_data_import_under_a_symlinked_home_stays_short_and_relative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, capsys: pytest.CaptureFixture[str],
) -> None:
    """A project reached through a link (a home folder on another disk): paths
    are named from where the project really is, so they stay relative. Through
    the CLI the working folder (`os.getcwd()`) is already resolved; the case a
    caller names through the link is
    `test_paths_under_a_symlinked_home_are_named_relative_to_where_the_project_is`."""
    client, fake = patched_clients
    _register_demo_map(client)
    (tmp_path / "real" / "proj" / ".dvc").mkdir(parents=True)  # a project: import stops outside one
    (tmp_path / "home").symlink_to(tmp_path / "real", target_is_directory=True)
    monkeypatch.chdir(tmp_path / "home" / "proj")
    payload = _import_json(monkeypatch, capsys, fake)
    assert all(Path(p).parts[:2] == ("data", "imports") for p in payload["produced"]), payload
    assert Path(payload["dest"]).parts[:2] == ("data", "imports"), payload


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privilege on Windows CI")
def test_cli_data_import_through_a_dest_root_linked_inside_the_project_names_the_target(
    patched_clients, capsys: pytest.CaptureFixture[str],
) -> None:
    """`mintd data import demo-map --dest-root imports`, where `imports` is a
    relative link to `real_imports` in the project: the summary line names
    where the import landed, relative to the project, never in full. That
    real dvc accepts the import there is pinned in `test_dvc_ops_contract`.
    Mutations: give the import the link's own spelling (`_physical` returns
    its argument unresolved) -> the summary names `imports/`; name paths in
    full (`_where` returns them absolute) -> the summary is absolute."""
    client, _ = patched_clients
    _register_demo_map(client, primary="data/final/")
    Path("real_imports").mkdir()
    Path("imports").symlink_to("real_imports", target_is_directory=True)
    capsys.readouterr()

    rc = cli.main(["data", "import", "demo-map", "--dest-root", "imports"])

    out = capsys.readouterr()
    printed = " ".join((out.out + out.err).split())
    assert rc == 0, printed
    assert "→ real_imports/data_demo-map/data/" in printed, printed
    assert str(Path.cwd()) not in printed and os.path.realpath(Path.cwd()) not in printed, printed


@pytest.mark.parametrize(("primary", "landed"), [
    ("data/final/", f"{Path('data/imports/data_demo-map/data/final')}/"),
    ("outputs/main.parquet", str(Path("data/imports/data_demo-map/outputs/main.parquet"))),
], ids=["a-folder", "a-file"])
def test_the_import_line_names_the_folder_or_file_that_landed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, capsys: pytest.CaptureFixture[str],
    primary: str, landed: str,
) -> None:
    """`✓ imported demo-map … → <where>` names what the import wrote, not the folder its pointer sits in.
    Mutations: name the pointer's folder -> both red (`data/`, `outputs/`); end every path in `/` -> the file
    case is red."""
    client, _ = patched_clients
    _register_demo_map(client, primary=primary)
    (tmp_path / ".dvc").mkdir()
    monkeypatch.chdir(tmp_path)
    assert cli.main(["data", "import", "demo-map"]) == 0
    out = capsys.readouterr()
    assert f"→ {landed} " in " ".join((out.out + out.err).split()) + " "


def test_the_import_line_names_the_folder_several_outputs_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, capsys: pytest.CaptureFixture[str],
) -> None:
    """Two outputs imported at once land side by side, and the line names the folder they share.
    Mutation: name the first output's folder -> red."""
    client, _ = patched_clients
    data = json.loads(MINIMAL.read_text(encoding="utf-8"))
    data["project"]["name"], data["project"]["full_name"] = "demo-map", "data_demo-map"
    data["data_products"]["outputs"].append(
        {"path": "data/extra/", "description": "more", "primary": False, "last_published": ""})
    client.register(Metadata.model_validate(data))
    (tmp_path / ".dvc").mkdir()
    monkeypatch.chdir(tmp_path)
    assert cli.main(["data", "import", "demo-map", "--path", "data/final/", "--path", "data/extra/"]) == 0
    out = capsys.readouterr()
    assert f"→ {Path('data/imports/data_demo-map/data')}/ " in " ".join((out.out + out.err).split()) + " "


def test_cli_data_import_to_a_dest_root_outside_the_project_stays_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_clients, capsys: pytest.CaptureFixture[str],
) -> None:
    """Outside the working folder a relative name would climb out through `..`;
    the path is given in full. Mutation: always relative -> red."""
    client, fake = patched_clients
    _register_demo_map(client)
    (tmp_path / "proj" / ".dvc").mkdir(parents=True)  # a project: import stops outside one
    elsewhere = tmp_path / "elsewhere"
    monkeypatch.chdir(tmp_path / "proj")
    payload = _import_json(monkeypatch, capsys, fake, "--dest-root", str(elsewhere))
    real = os.path.realpath(elsewhere)
    assert all(Path(p).is_absolute() and Path(p).is_relative_to(real) for p in payload["produced"]), payload
    assert payload["total_bytes"] == 4096, payload



@pytest.mark.parametrize("content, primary", [
    ("[]", None), ('"x"', None), ('{"data_products": []}', None), ('{"data_products": {"primary": "data/final/"}}', "data/final/"),
])
def test_clone_reads_the_primary_only_from_an_object(tmp_path: Path, content: str, primary: str | None) -> None:
    """A cloned product's metadata.json is the producer's file: one that holds JSON
    but not an object, or a `data_products` that isn't one, gives no primary
    instead of a traceback. Mutation: drop either object check -> red."""
    (tmp_path / "metadata.json").write_text(content, encoding="utf-8")
    assert cli._read_primary_from_clone(tmp_path) == primary


def test_data_import_all_brings_what_the_producer_tracks_but_never_declared(
    tmp_path: Path, patched_clients
) -> None:
    """`--all` imports everything DVC tracks in the producer, `data/raw` included,
    though `metadata.json` declares only `data/final/`. Real git: the out list is
    read from the producer's tree at HEAD. Mutation: list the catalog's declared
    outputs instead of the tree -> `data/raw` is never imported, red."""
    from tests._harness.git import _git

    client, dvc_ops = patched_clients
    producer = tmp_path / "producer"
    producer.mkdir()
    stage_dvc_project(producer, declared=("data/final/",))
    write_pointer(producer, "data/final", files={"a.csv": "v-1"})
    write_pointer(producer, "data/raw", files={"r.csv": "v-1"})
    _git(["init", "-q", "-b", "main"], cwd=producer)
    _git(["add", "-A"], cwd=producer)
    _git(["commit", "-q", "-m", "producer"], cwd=producer)
    meta = json.loads((producer / "metadata.json").read_text(encoding="utf-8"))
    meta["repository"]["github_url"] = str(producer)
    client.register(Metadata.model_validate(meta))

    rc = cli.main(["data", "import", "test_project", "--all", "--dest-root", str(tmp_path / "imports")])

    assert rc == 0
    assert sorted(c.path for c in dvc_ops.calls) == ["data/final", "data/raw"]


@pytest.mark.parametrize("group", [[], ["data"]], ids=["mintd", "mintd-data"])
def test_clone_all_with_path_is_a_usage_error(patched_clients, group: list[str]) -> None:
    """`--all` pulls everything; narrowing it is refused before anything runs.
    Mutation: take `--all` out of the mutually exclusive group -> exit 0 or 1, red."""
    with pytest.raises(SystemExit) as exc:
        cli.main([*group, "clone", "demo-map", "--all", "--path", "data/final/"])
    assert exc.value.code == 64


@pytest.mark.parametrize("group", [[], ["data"]], ids=["mintd", "mintd-data"])
def test_import_all_with_path_is_a_usage_error(
    patched_clients, group: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    """`--all` brings everything, so a `--path` beside it would be ignored;
    import refuses the pair before anything runs, as clone does. Mutation:
    take `--all` or `--path` out of import's mutually exclusive group -> red."""
    with pytest.raises(SystemExit) as exc:
        cli.main([*group, "import", "demo-map", "--all", "--path", "data/final/"])
    assert exc.value.code == 64
    assert "argument --path: not allowed with argument --all" in capsys.readouterr().err
