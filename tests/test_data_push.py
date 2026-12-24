"""Tests for ``mintd data push`` success-line UX (slice 48).

Covers the Reporter-rendered summary that replaced the bare ``print("pushed")``:
human-mode line shape, ``--json`` payload, effective-remote precedence, the
nothing-to-push case, and graceful degradation when dvc's count can't be parsed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

import pytest
import yaml

from mintd import cli
from mintd._dvc_ops import DvcPushError, DvcPushResult, _parse_push_output
from mintd._dvc_state import DvcFileEntry
from mintd._fast_sync_ops import ensure_dir_manifest
from mintd._registry_git_ops import GitOpError, SubprocessRegistryGitOps
from mintd._s3 import S3AccessDenied
from mintd._subprocess import WallTimeoutExceeded
from mintd.data_ops import PushSummary, commit_pushed_pointers, data_push
from tests._dvc_fixtures import (
    S3HoldsWhatThePointersSay,
    LOCK_MD5,
    MD5,
    stage_dvc_project,
    stage_undeliverable_primary,
    write_pipeline,
    write_pointer,
)
from tests._fakes.dvc_ops import _FakeDvcOps
from tests._harness.git import _git


@pytest.fixture
def push_clients(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _FakeDvcOps:
    """Inject a fake DvcOps and a defaulted Config so ``data push`` never
    touches the real environment. The cwd is an empty git repo in
    ``tmp_path``: the push's pointer check would otherwise read this checkout,
    which tracks ``.dvc`` / ``dvc.lock`` fixtures, and outside a repo it warns."""
    _git(["init", "-q"], cwd=tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "mintd._push_verify._create_s3_client",
        lambda cfg, profile, **_: S3HoldsWhatThePointersSay(tmp_path),
    )
    dvc_ops = _FakeDvcOps()
    monkeypatch.setattr(
        "mintd.cli.Config.load", classmethod(lambda cls, path=None: cls(cache_dir=tmp_path / "mintd-cache"))
    )
    monkeypatch.setattr(
        "mintd.cli._resolve_dvc_ops",
        lambda cfg, reporter=None, **_: dvc_ops,
    )
    return dvc_ops


# --- _parse_push_output (the human-line scrape) -----------------------------


@pytest.mark.parametrize(
    "stdout, pushed, up_to_date",
    [
        ("1 file pushed", 1, False),
        ("12 files pushed", 12, False),
        ("Everything is up to date.", 0, True),
        ("0 files pushed", 0, True),
        ("", None, False),
        ("some unexpected dvc banner\nwith no summary", None, False),
    ],
)
def test_parse_push_output(stdout: str, pushed: int | None, up_to_date: bool) -> None:
    result = _parse_push_output(stdout)
    assert result.pushed == pushed
    assert result.up_to_date is up_to_date
    assert result.bytes is None  # dvc push never reports bytes


# --- effective-remote precedence (data_push level) --------------------------


def _write_dvc_config(project: Path, body: str) -> None:
    (project / ".dvc").mkdir(parents=True, exist_ok=True)
    (project / ".dvc" / "config").write_text(body, encoding="utf-8")


def test_remote_precedence_explicit_wins(tmp_path: Path) -> None:
    _write_dvc_config(tmp_path, "[core]\n    remote = from_config\n")
    summary = data_push(
        project_path=tmp_path, dvc_ops=_FakeDvcOps(), remote="explicit"
    )
    assert isinstance(summary, PushSummary)
    assert summary.remote == "explicit"


def test_remote_precedence_config_default(tmp_path: Path) -> None:
    _write_dvc_config(tmp_path, "[core]\n    remote = from_config\n")
    summary = data_push(project_path=tmp_path, dvc_ops=_FakeDvcOps())
    assert summary.remote == "from_config"


def test_remote_precedence_with_no_default_is_refused(tmp_path: Path) -> None:
    """With no `--remote` and no default, dvc push refuses ("Create a default remote");
    mintd stops before pushing, saying how to set one. It used to guess `origin`.
    Mutation that must redden this: guess `origin` again."""
    from mintd.errors import MintdError

    _write_dvc_config(tmp_path, "['remote \"store\"']\n    url = s3://b/p\n")
    dvc_ops = _FakeDvcOps()
    with pytest.raises(MintdError, match="no default DVC remote") as raised:
        data_push(project_path=tmp_path, dvc_ops=dvc_ops)
    assert raised.value.hint == "set a default: dvc remote default store, and commit .dvc/config"
    assert dvc_ops.push_calls == []


def test_data_push_returns_summary_with_counts(tmp_path: Path) -> None:
    dvc_ops = _FakeDvcOps()
    dvc_ops.push_result = DvcPushResult(pushed=4, up_to_date=False)
    summary = data_push(project_path=tmp_path, dvc_ops=dvc_ops, remote="r")
    assert summary.pushed == 4
    assert summary.up_to_date is False
    assert summary.elapsed_s >= 0.0


def test_data_push_never_mixes_dvc_files_and_bare_paths_in_one_argv(
    tmp_path: Path,
) -> None:
    """dvc collects push targets through the same ``index_from_targets`` fast
    path as pull, so a mixed argv uploads only the last ``.dvc`` target's outs
    and exits 0 (measured: 1 of 2 objects, under a ✓). One argv per shape, and
    the best-effort counts add up across them.

    Mutation: push ``targets`` in one call again -> one mixed argv, red.
    """
    _write_dvc_config(tmp_path, "[core]\n    remote = origin\n")  # dvc pushes only to a default remote
    dvc_ops = _FakeDvcOps()
    dvc_ops.push_result = DvcPushResult(pushed=2, up_to_date=False)

    summary = data_push(
        project_path=tmp_path,
        dvc_ops=dvc_ops,
        targets=["data/x.csv.dvc", "data/a.csv"],
    )

    assert [c.targets for c in dvc_ops.push_calls] == [
        ["data/x.csv.dvc"], ["data/a.csv"],
    ]
    assert summary.pushed == 4  # 2 per group, summed
    assert summary.up_to_date is False


def test_data_push_targets_none_still_pushes_everything_in_one_argv(
    tmp_path: Path,
) -> None:
    """The no-targets case must stay one ``dvc push`` with no target list —
    dvc's own "push everything tracked". Mutation: group ``None`` -> an empty
    argv list or two calls, red."""
    _write_dvc_config(tmp_path, "[core]\n    remote = origin\n")  # dvc pushes only to a default remote
    dvc_ops = _FakeDvcOps()
    data_push(project_path=tmp_path, dvc_ops=dvc_ops)
    assert [c.targets for c in dvc_ops.push_calls] == [None]


def test_data_push_is_up_to_date_only_when_every_group_is(tmp_path: Path) -> None:
    """A ✓ "already up to date" line must not be printed when one group really
    uploaded. Mutation: ``any(...)`` instead of ``all(...)`` -> red."""

    _write_dvc_config(tmp_path, "[core]\n    remote = origin\n")  # dvc pushes only to a default remote
    class _MixedPush(_FakeDvcOps):
        def push(
            self,
            *,
            cwd: Path,
            targets: list[str] | None = None,
            remote: str | None = None,
            jobs: int | None = None,
            env: dict[str, str] | None = None,
        ) -> DvcPushResult:
            super().push(cwd=cwd, targets=targets, remote=remote, jobs=jobs, env=env)
            first = len(self.push_calls) == 1
            return (
                DvcPushResult(pushed=0, up_to_date=True)
                if first
                else DvcPushResult(pushed=3, up_to_date=False)
            )

    dvc_ops = _MixedPush()
    summary = data_push(
        project_path=tmp_path, dvc_ops=dvc_ops, targets=["a.dvc", "data/b.csv"],
    )
    assert summary.up_to_date is False
    assert summary.pushed == 3


def test_data_push_real_dvc_lands_every_object_of_a_mixed_selection(
    tmp_path: Path, real_dvc, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real dvc, because only real dvc has the bug: pushing a ``.dvc``-tracked
    file and a dvc.lock stage out in one selection must put BOTH objects on the
    remote. Unpatched this uploads 1 of 2 and still prints ✓ pushed, so the
    collaborator who pulls the other out is the one who finds out.

    Mutation: push ``targets`` in one call again -> 1 object on the remote, red.
    """
    from mintd._config import Timeouts
    from mintd._dvc_ops import SubprocessDvcOps
    from tests._harness.git import _git

    for key, value in real_dvc.env.items():
        monkeypatch.setenv(key, value)  # SubprocessDvcOps inherits the redirect
    ws = tmp_path / "ws"
    ws.mkdir()
    remote = tmp_path / "remote"
    _git(["init", "-b", "main", str(ws)])
    real_dvc(["init", "-q"], cwd=ws, check=True)
    real_dvc(["remote", "add", "-d", "storage", str(remote)], cwd=ws, check=True)
    (ws / "data").mkdir()
    for name in ("x.csv", "a.csv"):
        (ws / "data" / name).write_text(f"{name}\n")
    real_dvc(["add", "data/x.csv"], cwd=ws, check=True)
    (ws / "dvc.yaml").write_text("stages:\n  build:\n    cmd: run\n    outs:\n      - data/a.csv\n")
    real_dvc(["commit", "-f"], cwd=ws, check=True)  # writes dvc.lock, never runs cmd

    summary = data_push(
        project_path=ws,
        dvc_ops=SubprocessDvcOps(timeouts=Timeouts()),
        targets=["data/x.csv.dvc", "data/a.csv"],
    )

    blobs = sorted(p.read_text() for p in remote.rglob("*") if p.is_file())
    assert blobs == ["a.csv\n", "x.csv\n"], blobs
    assert summary.up_to_date is False


# --- CLI human-mode line ----------------------------------------------------


def test_cli_push_human_line_shape(
    push_clients: _FakeDvcOps, capsys: pytest.CaptureFixture[str]
) -> None:
    push_clients.push_result = DvcPushResult(pushed=3, up_to_date=False)
    rc = cli.main(["data", "push", "--remote", "myremote"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "✓ pushed 3 object(s)" in captured.err
    assert "→ s3://myremote" in captured.err
    assert " in " in captured.err  # trailing duration clause
    # No bare token leaks onto stdout.
    assert "pushed" not in captured.out


def test_cli_push_human_line_with_bytes(
    push_clients: _FakeDvcOps, capsys: pytest.CaptureFixture[str]
) -> None:
    # bytes is never produced by the real scrape, but the renderer must show a
    # size clause if a summary ever carries one.
    push_clients.push_result = DvcPushResult(pushed=2, bytes=2048, up_to_date=False)
    cli.main(["data", "push", "--remote", "r"])
    err = capsys.readouterr().err
    assert "✓ pushed 2 object(s) (2 KB) → s3://r" in err


def test_cli_push_up_to_date_distinct_line(
    push_clients: _FakeDvcOps, capsys: pytest.CaptureFixture[str]
) -> None:
    push_clients.push_result = DvcPushResult(pushed=0, up_to_date=True)
    rc = cli.main(["data", "push", "--remote", "r"])
    err = capsys.readouterr().err
    assert rc == 0
    assert "✓ already up to date" in err
    assert "→ s3://r" in err
    assert "object(s)" not in err  # not a "pushed 0 object(s)" line


def test_cli_push_unparseable_counts_still_succeeds(
    push_clients: _FakeDvcOps, capsys: pytest.CaptureFixture[str]
) -> None:
    push_clients.push_result = DvcPushResult(pushed=None, up_to_date=False)
    rc = cli.main(["data", "push", "--remote", "r"])
    err = capsys.readouterr().err
    assert rc == 0
    assert "✓ pushed → s3://r" in err  # no count clause
    assert "object(s)" not in err


# --- CLI --json mode --------------------------------------------------------


def test_cli_push_json_payload(
    push_clients: _FakeDvcOps, capsys: pytest.CaptureFixture[str]
) -> None:
    push_clients.push_result = DvcPushResult(pushed=5, up_to_date=False)
    rc = cli.main(["--json", "data", "push", "--remote", "r"])
    captured = capsys.readouterr()
    assert rc == 0
    # Exactly one JSON object on stdout, no stray token.
    out = captured.out.strip()
    payload = json.loads(out)
    assert set(payload) == {
        "remote", "pushed", "bytes", "elapsed_s", "up_to_date", "uncommitted_pointers", "git",
    }
    assert payload["uncommitted_pointers"] == []
    assert payload["git"]["state"] == "clean"
    assert payload["remote"] == "r"
    assert payload["pushed"] == 5
    assert payload["bytes"] is None
    assert payload["up_to_date"] is False
    # success() is a no-op under json_mode: the human line must not leak.
    assert "✓ pushed" not in captured.err


def test_cli_push_json_up_to_date(
    push_clients: _FakeDvcOps, capsys: pytest.CaptureFixture[str]
) -> None:
    push_clients.push_result = DvcPushResult(pushed=0, up_to_date=True)
    cli.main(["--json", "data", "push", "--remote", "r"])
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["up_to_date"] is True
    assert payload["pushed"] == 0


def test_cli_push_json_unparseable_counts(
    push_clients: _FakeDvcOps, capsys: pytest.CaptureFixture[str]
) -> None:
    push_clients.push_result = DvcPushResult(pushed=None, up_to_date=False)
    rc = cli.main(["--json", "data", "push", "--remote", "r"])
    payload = json.loads(capsys.readouterr().out.strip())
    assert rc == 0
    assert payload["pushed"] is None


# --- pointers the push left uncommitted --------------------------------------


def test_cli_push_names_uncommitted_pointers_instead_of_a_check(
    push_clients: _FakeDvcOps,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A version-aware push writes S3 version IDs into the pointer and leaves
    it uncommitted. Importers read the commit, so `data push` names the file
    and drops the ✓; it still exits 0, because the upload worked.

    A double stands in for dvc's rewrite: `version_aware` applies only to
    cloud remotes, moto's `mock_aws` is in-process and cannot reach a dvc
    subprocess, and moto's server mode needs flask, which is not installed.
    mintd only reads the pointer bytes on disk after the push, which is
    exactly what the double changes; git is real.

    `--no-commit` leaves this commit to the user: this is #61's warning,
    unchanged. The success line is the post-push check's.

    Mutations: `if pointers:` -> `if False:` reddens run 1; warning only when
    `not summary.up_to_date` reddens run 2; dropping the JSON key reddens
    run 3.
    """
    proj = tmp_path / "proj"
    proj.mkdir()
    stage_undeliverable_primary(proj)
    # The tree `dvc add` saved in the cache, which a push uploads from.
    tree = ensure_dir_manifest(proj / ".dvc" / "cache", [DvcFileEntry(MD5, "a.parquet")])
    write_pointer(proj, "data/final", is_dir=True, md5=tree.removesuffix(".dir"), version_id=None)
    _git(["init", "-q", "-b", "main"], cwd=proj)
    _git(["add", "-A"], cwd=proj)
    _git(["commit", "-q", "-m", "track"], cwd=proj)
    monkeypatch.chdir(proj)
    real_push = push_clients.push

    def push_and_pin(**kw):
        result = real_push(**kw)
        write_pointer(kw["cwd"], "data/final", files={"a.parquet": "v-1"})
        return result

    monkeypatch.setattr(push_clients, "push", push_and_pin)

    push_clients.push_result = DvcPushResult(pushed=1, up_to_date=False)
    assert cli.main(["data", "push", "--no-commit"]) == 0
    err = " ".join(capsys.readouterr().err.split())
    assert "✓" not in err
    assert "1 file(s) verified on" in err
    assert "data/final.dvc" in err and "commit and push" in err
    assert _git(["status", "--porcelain"], cwd=proj).strip()  # data push writes no git

    # A rerun with nothing new to upload: the pointer is still not committed.
    push_clients.push_result = DvcPushResult(pushed=0, up_to_date=True)
    assert cli.main(["data", "push", "--no-commit"]) == 0
    err = " ".join(capsys.readouterr().err.split())
    assert "✓" not in err
    assert "verified on" in err and "data/final.dvc" in err

    assert cli.main(["--json", "data", "push", "--no-commit"]) == 0
    assert json.loads(capsys.readouterr().out)["uncommitted_pointers"] == ["data/final.dvc"]

    _git(["commit", "-q", "-am", "pin"], cwd=proj)
    _git(["init", "-q", "--bare", "-b", "main", str(tmp_path / "origin.git")])
    _git(["remote", "add", "origin", str(tmp_path / "origin.git")], cwd=proj)
    _git(["push", "-q", "-u", "origin", "main"], cwd=proj)  # a ✓ needs the commit on a remote
    assert cli.main(["data", "push", "--no-commit"]) == 0
    err = " ".join(capsys.readouterr().err.split())
    assert "✓ 1 file(s) verified on" in err
    assert "data/final.dvc" not in err


def test_cli_push_still_succeeds_when_git_cannot_answer(
    push_clients: _FakeDvcOps,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No git on PATH after an upload that worked: a warning saying the
    pointers could not be checked, the upload's line, exit 0, no traceback.
    Under --json the warning is silent, so the key is null, not the `[]` of
    a clean tree. Mutations: delete the `except GitOpError` arm ->
    traceback; set `[]` there -> the JSON arm reddens; print the ✓ when git
    could not answer -> the ✓ assertion reddens."""
    monkeypatch.setenv("PATH", str(tmp_path / "no-bin"))
    assert cli.main(["data", "push", "--remote", "r"]) == 0
    err = " ".join(capsys.readouterr().err.split())
    assert "could not check .dvc / dvc.lock files against HEAD" in err
    assert "pushed 1 object(s)" in err
    assert "✓" not in err  # nobody checked the pointers
    assert "Traceback" not in err

    assert cli.main(["--json", "data", "push", "--remote", "r"]) == 0
    assert json.loads(capsys.readouterr().out)["uncommitted_pointers"] is None


def test_cli_push_from_a_subdirectory_names_root_pointers_and_only_pointers(
    push_clients: _FakeDvcOps,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`dvc push` uploads the whole repo from any subdirectory (the scaffold's
    stages run from `code/`), so the check covers the root's `dvc.lock` too;
    and it names pointer files only, not an uncommitted note.

    Mutations: drop `top` from the pointer pathspecs -> a ✓ from `code/`;
    report every uncommitted file -> `notes.txt` is named.
    """
    proj = tmp_path / "proj"
    (proj / "code").mkdir(parents=True)
    (proj / "dvc.lock").write_text("v1\n")
    _git(["init", "-q", "-b", "main"], cwd=proj)
    _git(["add", "-A"], cwd=proj)
    _git(["commit", "-q", "-m", "seed"], cwd=proj)
    (proj / "dvc.lock").write_text("v2\n")
    (proj / "notes.txt").write_text("not a pointer\n")
    monkeypatch.chdir(proj / "code")

    assert cli.main(["data", "push", "--remote", "r"]) == 0
    err = " ".join(capsys.readouterr().err.split())
    assert "✓" not in err
    assert "differ from the last commit: dvc.lock" in err
    assert "notes.txt" not in err


def test_cli_push_from_a_nested_repo_checks_the_dvc_project(
    push_clients: _FakeDvcOps,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """dvc finds its project by walking up to `.dvc/`; git stops at the
    nearest `.git`. From inside a submodule or a nested clone the push uploads
    the outer project, so its pointers are the ones to check.

    Mutation: query git at the cwd -> a ✓ over the outer `dvc.lock`.
    """
    proj = tmp_path / "proj"
    (proj / ".dvc").mkdir(parents=True)
    (proj / "dvc.lock").write_text("v1\n")
    _git(["init", "-q", "-b", "main"], cwd=proj)
    _git(["add", "-A"], cwd=proj)
    _git(["commit", "-q", "-m", "seed"], cwd=proj)
    (proj / "dvc.lock").write_text("v2\n")
    (proj / "code").mkdir()
    _git(["init", "-q", "-b", "main"], cwd=proj / "code")
    monkeypatch.chdir(proj / "code")

    assert cli.main(["data", "push", "--remote", "r"]) == 0
    err = " ".join(capsys.readouterr().err.split())
    assert "✓" not in err
    assert "differ from the last commit: dvc.lock" in err


# --- the commit lane: push commits and pushes the pointers it can show are importable ---


def _identity(repo: Path) -> None:
    """Production commits with the repository's own identity, and `real_dvc`
    replaces HOME, so a test repo carries one."""
    for key, value in (("user.email", "test@mintd"), ("user.name", "test"), ("commit.gpgsign", "false")):
        _git(["config", key, value], cwd=repo)


def _upstream(tmp_path: Path, repo: Path) -> Path:
    origin = tmp_path / "origin.git"
    _git(["init", "-q", "--bare", "-b", "main", str(origin)])
    _git(["remote", "add", "origin", str(origin)], cwd=repo)
    _git(["push", "-q", "-u", "origin", "main"], cwd=repo)
    return origin


def _producer(tmp_path: Path, *, version_aware: bool = True, commit: bool = True) -> Path:
    """`data/final/` (x.csv, y.csv) tracked by a `.dvc` pointer with no S3
    version ID, its tree saved in the cache the way `dvc add` saves it; with
    `commit`, committed and pushed to a bare `origin.git` upstream."""
    proj = tmp_path / "proj"
    proj.mkdir()
    _git(["init", "-q", "-b", "main"], cwd=proj)
    _identity(proj)
    stage_dvc_project(proj, version_aware=version_aware)
    (proj / ".gitignore").write_text("/data/final/\n/.dvc/cache/\n")
    (proj / "data" / "final").mkdir(parents=True)
    for name in ("x.csv", "y.csv"):
        (proj / "data" / "final" / name).write_text(f"{name}\n")
    tree = ensure_dir_manifest(proj / ".dvc" / "cache", [DvcFileEntry(MD5, "x.csv"), DvcFileEntry(MD5, "y.csv")])
    write_pointer(proj, "data/final", is_dir=True, md5=tree.removesuffix(".dir"), version_id=None)
    if commit:
        _git(["add", "-A"], cwd=proj)
        _git(["commit", "-q", "-m", "track"], cwd=proj)
        _upstream(tmp_path, proj)
    return proj


def _commit_all(proj: Path, message: str) -> None:
    _git(["add", "-A"], cwd=proj)
    _git(["commit", "-q", "-m", message], cwd=proj)
    _git(["push", "-q"], cwd=proj)


def _pin_stage(root: Path, stage: str) -> None:
    lock = yaml.safe_load((root / "dvc.lock").read_text())
    for out in lock["stages"][stage]["outs"]:
        out["cloud"] = {"storage": {"version_id": f"v-{stage}"}}
    (root / "dvc.lock").write_text(yaml.safe_dump(lock, sort_keys=False))


def _rewrites_like_dvc(push_clients: _FakeDvcOps, monkeypatch: pytest.MonkeyPatch, *, files=None) -> None:
    """dvc's version-aware rewrite, as a push leaves it on disk. `.dvc` or an
    untargeted push: the whole folder, each file with a version ID (or
    `files`); the bare `data/final/x.csv`: that file only, which is what real
    dvc does; a `dvc.yaml:<stage>` key: that stage's outs. A double because
    `version_aware` needs a cloud remote (see the test above)."""
    real_push = push_clients.push

    def push(**kw):
        result = real_push(**kw)
        root, targets = kw["cwd"], kw.get("targets")
        if targets is None or "data/final.dvc" in targets:
            write_pointer(root, "data/final", files=files if files is not None else {"x.csv": "v-1", "y.csv": "v-2"})
        elif "data/final/x.csv" in targets:
            write_pointer(root, "data/final", files={"x.csv": "v-1"})
        stages = [t.split(":", 1)[1] for t in targets or [] if t.startswith("dvc.yaml:")]
        if targets is None and (root / "dvc.lock").is_file():
            stages = list(yaml.safe_load((root / "dvc.lock").read_text())["stages"])
        for stage in stages:
            _pin_stage(root, stage)
        return result

    monkeypatch.setattr(push_clients, "push", push)


def _err(capsys: pytest.CaptureFixture[str]) -> str:
    captured = capsys.readouterr()
    return " ".join((captured.err + captured.out).split())


def _head(repo: Path, rev: str = "HEAD") -> str:
    return _git(["rev-parse", rev], cwd=repo).strip()


@pytest.mark.parametrize("kind", ["dvc-file", "lock-stage"])
def test_push_commits_and_pushes_only_the_pointer_files(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], kind: str,
) -> None:
    """The version IDs a push writes reach importers only once committed and
    pushed, so `data push` does both, for the pointer files alone: an
    untracked notebook beside them stays untracked.

    Mutation: skip `commit_pushed_pointers` -> no commit, red; commit with
    `git add -A` -> `scratch.ipynb` is committed, red.
    """
    proj = _producer(tmp_path)
    if kind == "lock-stage":
        write_pipeline(proj, "data/out.csv")
        _commit_all(proj, "pipeline")
    target, pointer = ("data/final", "data/final.dvc") if kind == "dvc-file" else ("data/out.csv", "dvc.lock")
    (proj / "scratch.ipynb").write_text("{}\n")
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch)

    assert cli.main(["data", "push", target]) == 0
    err = _err(capsys)
    assert "✓" in err and "committed" in err and "pushed it to origin/main" in err
    assert _git(["show", "--name-only", "--format=", "HEAD"], cwd=proj).split() == [pointer]
    assert _head(tmp_path / "origin.git", "main") == _head(proj)
    assert "?? scratch.ipynb" in _git(["status", "--porcelain"], cwd=proj)


def test_push_of_one_file_in_a_tracked_folder_commits_the_whole_folder(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Pushed bare, one file of a tracked folder uploads alone and dvc
    rewrites the folder's pointer to list only it. The target resolves to
    the folder's pointer, so the committed pointer lists both files.

    Mutation: push the target as typed -> the pointer lists x.csv only, a
    tree the cache never held, exit 1.
    """
    proj = _producer(tmp_path)
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch)

    assert cli.main(["data", "push", "data/final/x.csv"]) == 0, _err(capsys)
    assert [c.targets for c in push_clients.push_calls] == [["data/final.dvc"]]
    committed = _git(["show", "HEAD:data/final.dvc"], cwd=proj)
    assert "relpath: x.csv" in committed and "relpath: y.csv" in committed
    assert committed.count("version_id") == 2


def _two_stage_pipeline(proj: Path) -> None:
    (proj / "dvc.yaml").write_text(
        "stages:\n  a:\n    cmd: run\n    outs:\n    - data/a.csv\n"
        "  b:\n    cmd: run\n    outs:\n    - data/b.csv\n"
    )
    out = "    outs:\n    - path: data/{0}.csv\n      md5: " + LOCK_MD5 + "\n      size: 12\n"
    (proj / "dvc.lock").write_text(
        "schema: '2.0'\nstages:\n  a:\n    cmd: run\n" + out.format("a") + "  b:\n    cmd: run\n" + out.format("b")
    )


def test_push_refuses_to_commit_a_lock_stage_not_on_s3(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`dvc.lock` is one file for every stage, so a push of stage a commits
    whatever else changed in it. The post-push check judges what the commit
    would carry: b re-run and not pushed fails it, named as not in this push,
    and nothing is committed.

    Mutation: check only the stages this push targeted -> phase 2 commits
    b's unpinned entry, red.
    """
    proj = _producer(tmp_path)
    _two_stage_pipeline(proj)
    _commit_all(proj, "pipeline")
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch)

    assert cli.main(["data", "push", "data/a.csv"]) == 0, _err(capsys)
    capsys.readouterr()
    first = _head(proj)

    lock = yaml.safe_load((proj / "dvc.lock").read_text())
    lock["stages"]["b"]["outs"][0]["md5"] = "c" * 32  # `dvc repro b`, not pushed
    (proj / "dvc.lock").write_text(yaml.safe_dump(lock, sort_keys=False))
    assert cli.main(["data", "push", "data/a.csv"]) == 1
    err = _err(capsys)
    assert "not in this push: data/b.csv" in err and "no S3 version ID" in err
    assert "✓" not in err
    assert _head(proj) == first


@pytest.mark.parametrize("other", ["code/clean.py", "dvc.yaml", "metadata.json", "notes.txt"])
def test_push_leaves_the_commit_to_you_when_anything_else_changed(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], other: str,
) -> None:
    """Someone mid-edit decides what goes into the commit: any other tracked
    change, a staged new file included, leaves the pointers for them, with
    #61's warning and the reason.

    Mutation: drop the tracked-changes gate -> a commit, red.
    """
    proj = _producer(tmp_path)
    (proj / "code").mkdir()
    (proj / "code" / "clean.py").write_text("v1\n")
    (proj / "dvc.yaml").write_text("stages: {}\n")
    _commit_all(proj, "code")
    if other == "notes.txt":
        (proj / other).write_text("draft\n")
        _git(["add", other], cwd=proj)
    else:
        with (proj / other).open("a") as f:
            f.write("\n")
    before = _head(proj)
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch)

    assert cli.main(["data", "push", "data/final"]) == 0
    err = _err(capsys)
    assert "commit and push them" in err
    assert f"not committed: {other} also differs from the last commit" in err
    assert _head(proj) == before


def test_push_says_the_commit_is_local_when_git_push_fails(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The data is on S3 and the pointer commit is local: exit 1, say both,
    give the command. mintd never pulls, rebases or forces.

    Mutation: report a failed push as success -> exit 0, red; force-push ->
    the rival commit is gone from origin, red.
    """
    proj = _producer(tmp_path)
    origin = tmp_path / "origin.git"
    rival = tmp_path / "rival"
    _git(["clone", "-q", str(origin), str(rival)])
    (rival / "rival.txt").write_text("r\n")
    _git(["add", "rival.txt"], cwd=rival)
    _git(["commit", "-q", "-m", "rival"], cwd=rival)
    _git(["push", "-q", "origin", "main"], cwd=rival)
    on_origin = _head(origin, "main")
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch)

    assert cli.main(["data", "push", "data/final"]) == 1
    err = _err(capsys)
    assert "on S3" in err and "committed locally" in err
    assert "git pull --rebase" in err
    assert _git(["show", "--name-only", "--format=", "HEAD"], cwd=proj).split() == ["data/final.dvc"]
    assert _head(origin, "main") == on_origin


def test_no_commit_uploads_only(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--no-commit` leaves git alone: #61's warning, exit 0.
    Mutation: ignore the flag -> a commit, red."""
    proj = _producer(tmp_path)
    before = _head(proj)
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch)

    assert cli.main(["data", "push", "--no-commit"]) == 0
    assert "commit and push them" in _err(capsys)
    assert _head(proj) == before
    assert "data/final.dvc" in _git(["status", "--porcelain"], cwd=proj)


@pytest.mark.parametrize("committed", [True, False], ids=["against-the-last-commit", "against-the-folder"])
def test_push_refuses_a_folder_rewritten_to_an_empty_list(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], committed: bool,
) -> None:
    """An emptied listing passes a version-ID check (every listed file has
    one) but imports nothing. Refused while the last commit's pointer, or
    the folder on disk, lists files, and the pointer is put back as it was.
    One left emptied by a `dvc push` run by hand is stopped before the push,
    by the folder comparison.

    Mutations: drop the post-push check's `_holds_files` arm -> the
    never-committed case passes verification, red; drop the folder
    comparison's empty folders -> the second push's message changes, red.
    """
    proj = _producer(tmp_path)
    if not committed:
        _git(["rm", "-q", "--cached", "data/final.dvc"], cwd=proj)
        _git(["commit", "-q", "-m", "untrack"], cwd=proj)
    before = _head(proj)
    pointer = (proj / "data" / "final.dvc").read_bytes()
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch, files={})

    # The push empties it, so it is stopped after dvc push, by the post-push
    # check (its own wording, with no ✓).
    assert cli.main(["data", "push", "data/final"]) == 1
    err = _err(capsys)
    assert "the push isn't verified" in err and "✓" not in err
    assert "lists no files, but the folder or the last commit holds some: data/final" in err
    assert (proj / "data" / "final.dvc").read_bytes() == pointer
    assert _head(proj) == before

    write_pointer(proj, "data/final", files={})  # as a `dvc push` run by hand leaves it
    assert cli.main(["data", "push", "data/final"]) == 1
    err = _err(capsys)
    assert "data/final.dvc lists 0 file(s) of data/final/, but the folder on disk holds" in err
    assert _head(proj) == before


PUT_BACK = "put back as before the push: {}; the rerun re-attaches what reached S3"


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
def test_an_unverified_push_puts_back_every_pointer_it_rewrote(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], json_mode: bool,
) -> None:
    """A push the check refuses leaves nothing it wrote where `git commit -a`
    would take it: every pointer file it rewrote is back byte for byte as it
    was, and the error says so. With --json, `put_back`, `left_as_is` and
    `not_put_back` name the files, and `uncommitted_pointers` is read after.

    Mutation: skip `put_back_unverified` -> the emptied pointer and the
    re-pinned dvc.lock stay, red.
    """
    proj = _producer(tmp_path)
    _two_stage_pipeline(proj)
    _commit_all(proj, "pipeline")
    before = {p: (proj / p).read_bytes() for p in ("data/final.dvc", "dvc.lock")}
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch, files={})  # emptied: the check refuses it

    assert cli.main([*(["--json"] if json_mode else []), "data", "push"]) == 1
    captured = capsys.readouterr()
    assert {p: (proj / p).read_bytes() for p in before} == before
    if json_mode:
        payload = json.loads(captured.out)
        assert [payload[k] for k in ("put_back", "left_as_is", "not_put_back", "uncommitted_pointers")] == [
            ["data/final.dvc", "dvc.lock"], [], [], []]
    else:
        assert "hint: " + PUT_BACK.format("data/final.dvc, dvc.lock") in captured.err
        assert "the push isn't verified" in captured.err and "✓" not in captured.err


def test_an_unverified_push_keeps_a_change_made_before_it(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Stage b re-run and not pushed fails the push of data/final, whose own
    records verified. The put-back is the push's writes only: data/final.dvc
    goes back, and dvc.lock, which the push didn't rewrite, keeps the change
    made before the push, so the line names only what was put back.

    Mutation: count every pointer file as put back, rewritten or not ->
    the line names dvc.lock, red.
    """
    proj = _producer(tmp_path)
    _two_stage_pipeline(proj)
    _commit_all(proj, "pipeline")
    lock = yaml.safe_load((proj / "dvc.lock").read_text())
    lock["stages"]["b"]["outs"][0]["md5"] = "c" * 32  # `dvc repro b`, not pushed
    (proj / "dvc.lock").write_text(yaml.safe_dump(lock, sort_keys=False))
    before = {p: (proj / p).read_bytes() for p in ("data/final.dvc", "dvc.lock")}
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch)

    assert cli.main(["data", "push", "data/final"]) == 1
    err = _err(capsys)
    assert "not in this push: data/b.csv" in err
    assert {p: (proj / p).read_bytes() for p in before} == before
    assert "hint: " + PUT_BACK.format("data/final.dvc") + " hint: nothing was committed" in err


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("how", ["edited-after-the-uploads", "deleted-during-the-upload"])
def test_an_unverified_push_leaves_a_pointer_someone_else_changed_as_is(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], how: str, json_mode: bool,
) -> None:
    """A pointer file edited after the uploads holds someone's edit, not the
    push's records, and one deleted is gone by someone's hand (dvc never
    deletes one), so the put-back leaves either as it is and names it.

    Mutations: put back every file the push rewrote, changed since or not ->
    the edit is gone, red; put back a file that is gone -> it is recreated, red.
    """
    proj = _producer(tmp_path)
    _two_stage_pipeline(proj)
    _commit_all(proj, "pipeline")
    pointer = (proj / "data" / "final.dvc").read_bytes()
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch, files={})
    if how == "edited-after-the-uploads":
        judge = cli.judge_push

        def judge_after_an_edit(*args, **kwargs):
            with open(proj / "dvc.lock", "a") as f:
                f.write("# edited after the push\n")
            return judge(*args, **kwargs)

        monkeypatch.setattr(cli, "judge_push", judge_after_an_edit)
    else:
        push = push_clients.push

        def push_then_delete(**kw):
            result = push(**kw)
            (proj / "dvc.lock").unlink()
            return result

        monkeypatch.setattr(push_clients, "push", push_then_delete)

    assert cli.main([*(["--json"] if json_mode else []), "data", "push"]) == 1
    captured = capsys.readouterr()
    assert (proj / "data" / "final.dvc").read_bytes() == pointer
    if how == "edited-after-the-uploads":
        assert (proj / "dvc.lock").read_text().endswith("# edited after the push\n")
    else:
        assert not (proj / "dvc.lock").exists()
    if json_mode:
        payload = json.loads(captured.out)
        assert (payload["put_back"], payload["left_as_is"]) == (["data/final.dvc"], ["dvc.lock"])
    else:
        assert ("hint: " + PUT_BACK.format("data/final.dvc") + " hint: left as is, since someone else changed or "
                "deleted it during the push: dvc.lock") in " ".join(captured.err.split())


@pytest.mark.parametrize("raised, code", [
    (S3AccessDenied("AccessDenied"), 1), (KeyboardInterrupt(), 130), (RuntimeError("boom"), None),
], ids=["s3-refuses-the-check", "ctrl-c", "any-other-error"])
def test_a_check_that_doesn_t_finish_puts_back_every_pointer_it_rewrote(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], raised: BaseException, code: int | None,
) -> None:
    """The check HEADs every pin, so it is the slow step and the one Ctrl-C
    stops. Ended any way short of a verdict, the push is unverified, so its
    pointers go back as after a failed check, and it says so; S3 refusing keeps
    the credentials hint, Ctrl-C exits 130, and another error goes on up.

    Mutation: put back only on S3's refusal -> Ctrl-C and the other error
    leave the re-pinned pointer, red.
    """
    proj = _producer(tmp_path)
    before = (proj / "data" / "final.dvc").read_bytes()
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch)

    def stopped(*_a, **_k):
        raise raised

    monkeypatch.setattr(cli, "judge_push", stopped)
    if code is None:
        with pytest.raises(RuntimeError):
            cli.main(["data", "push"])
    else:
        assert cli.main(["data", "push"]) == code
    err = _err(capsys)
    assert (proj / "data" / "final.dvc").read_bytes() == before
    assert PUT_BACK.format("data/final.dvc") in err
    if isinstance(raised, S3AccessDenied):
        assert "S3 refused to show the pinned versions" in err and "hint: check AWS credentials" in err


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
def test_a_put_back_that_can_t_write_still_gives_the_verdict(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], json_mode: bool,
) -> None:
    """A pointer that can't be written back still holds what the push wrote,
    so the user must hear that the push isn't verified and which file that is,
    not a traceback; the rest are put back, and the exit is 1 as before.

    Mutation: let the write's OSError out -> a traceback and no verdict, red.
    """
    import mintd._atomic

    proj = _producer(tmp_path)
    _two_stage_pipeline(proj)
    _commit_all(proj, "pipeline")
    lock = (proj / "dvc.lock").read_bytes()
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch, files={})
    write = mintd._atomic._atomic_write_text

    def read_only_pointer(path, *args, **kwargs):
        if Path(path).name == "final.dvc":
            raise PermissionError(13, "Permission denied", str(path))
        return write(path, *args, **kwargs)

    judge = cli.judge_push

    def judge_then_lock_the_pointer(*args, **kwargs):  # after the push's own writes
        monkeypatch.setattr(mintd._atomic, "_atomic_write_text", read_only_pointer)
        return judge(*args, **kwargs)

    monkeypatch.setattr(cli, "judge_push", judge_then_lock_the_pointer)
    assert cli.main([*(["--json"] if json_mode else []), "data", "push"]) == 1
    captured = capsys.readouterr()
    assert (proj / "dvc.lock").read_bytes() == lock
    if json_mode:
        payload = json.loads(captured.out)
        assert (payload["put_back"], payload["not_put_back"]) == (["dvc.lock"], ["data/final.dvc"])
    else:
        err = " ".join(captured.err.split())
        assert "error: the push isn't verified on" in err
        assert ("hint: couldn't be put back, so they still hold what the push wrote; rerun mintd data push before "
                "committing: data/final.dvc") in err


@pytest.mark.parametrize("pointer, cut, targets", [
    ("data/final.dvc", "", []),
    ("data/final.dvc", "outs:\n", []),
    ("data/final.dvc", "", ["data/final.dvc"]),
    ("dvc.lock", "", []),
    ("dvc.lock", "stages:\n", ["dvc.yaml:build"]),
    ("data/final.dvc", "outs: []\n", []),
    ("data/final.dvc", "", [os.path.join("..", "elsewhere")]),
    ("data/final.dvc", "outs:\n- path: final\n", []),
    ("dvc.lock", "schema: '2.0'\nstages:\n  build:\n", ["dvc.yaml:build"]),
    ("dvc.lock", "schema: '2.0'\nstages:\n  build:\n    cmd: run\n    outs:\n    - path: data/out.csv\n", []),
    ("dvc.lock", "schema: '2.0'\nstages:\n  build:\n    cmd: run\n    outs:\n    - null\n", []),
    ("data/final.dvc", "outs:\n- path: final\n  hash: md5\n  files:\n", []),
    ("data/final.dvc", "outs:\n- path: final\n  md5: ab/home/u/notes.dir\n", []),
    ("data/final.dvc", "outs:\n- path: final\n  hash: md5\n  files:\n  - relpath: a.csv\n    md5: ab/../../a.csv\n", []),
    ("dvc.lock", "schema: '2.0'\nstages:\n  build:\n    cmd: run\n    outs:\n    - path: data/out.csv\n"
                 "      md5: 9A0364B9E99BB480DD25E1F0284C8555\n", []),
], ids=["empty", "outs-only", "targeted", "lock-empty", "lock-stage-targeted", "outs-empty-list",
        "unresolved-target", "path-only", "lock-stage-null", "lock-out-path-only", "lock-outs-null", "files-null",
        "hash-names-a-path", "file-hash-climbs-out", "lock-hash-not-dvcs"])
def test_push_refuses_a_pointer_in_scope_that_does_not_parse_before_any_upload(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], pointer: str, cut: str, targets: list[str],
) -> None:
    """A pointer file cut short (dvc killed while it rewrites one, say) can
    read as tracking nothing: a `.dvc` with no outs, or only an out's path,
    or a dvc.lock with no stages, a null stage, or an out with no hash. DVC
    then pushes nothing for it and exits 0, and the push used to end with a
    warning (or commit the cut file) and exit 0, the data never uploaded. It
    stops before anything is written or uploaded, naming the file. A target
    that resolves to nothing (here, outside the project) reaches dvc as
    typed, so every pointer is checked.

    Mutations: drop the check in `data_push` -> exit 0 and dvc runs, red;
    let `outs: []` through -> that case and path-only red; skip a null
    stage entry -> lock-stage-null red; let a lock out without a hash
    through -> lock-out-path-only and lock-outs-null red; check only the
    selection when a target is unresolved -> unresolved-target red; drop
    the hash rule in `_check_out` -> the three hash cases red: on a remote
    that isn't version-aware, dvc push exits 0 for them, "Missing cache files".
    """
    proj = _producer(tmp_path, version_aware=False)
    write_pipeline(proj, "data/out.csv")
    _commit_all(proj, "pipeline")
    (proj / pointer).write_text(cut)
    monkeypatch.chdir(proj)

    assert cli.main(["data", "push", *targets]) == 1
    err = _err(capsys)
    assert "1 pointer file(s) are cut short or damaged" in err and pointer in err
    if pointer == "dvc.lock":
        assert "restore a dvc.lock from git" in err
    assert push_clients.push_calls == []
    assert (proj / pointer).read_text() == cut


@pytest.mark.parametrize("encoding", ["utf-16", "latin-1"])
@pytest.mark.parametrize("named", [[], ["data/final.dvc"]], ids=["everything", "one-target"])
def test_push_refuses_a_metadata_json_that_is_not_utf8_before_any_upload(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], named: list[str], encoding: str,
) -> None:
    """A Windows editor can save metadata.json as UTF-16 or Latin-1. The push
    uploaded everything, then crashed on the file before it committed the
    pointers, so S3 held versions no commit named.

    Mutations: drop the read at the top of `data_push` -> dvc runs, red; read the file only for a push that names
    nothing -> one-target red.
    """
    proj = _producer(tmp_path)
    meta = proj / "metadata.json"
    meta.write_bytes(meta.read_text(encoding="utf-8").replace("test_team", "Équipe").encode(encoding))
    _commit_all(proj, "saved by a Windows editor")
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch)

    assert cli.main(["data", "push", *named]) == 1
    assert "error: metadata.json must be UTF-8 text hint: save it again as UTF-8, without a BOM" in _err(capsys)
    assert push_clients.push_calls == []
    assert _git(["status", "--porcelain"], cwd=proj) == ""


@pytest.mark.parametrize("change", [
    lambda text: "\ufeff" + text, lambda text: text[:-5], lambda text: "[" * 5000, "missing", "a-folder",
], ids=["utf8-with-a-bom", "broken-json", "nested-too-deep", "missing", "a-folder"])
def test_push_goes_ahead_whatever_else_is_wrong_with_metadata_json(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], change,
) -> None:
    """A push takes nothing from metadata.json, so one that `mintd check`
    refuses for another reason, or none, doesn't stop it. JSON nested too
    deeply for Python to parse crashed it after the upload.

    Mutations: parse the file in `data_push` -> the first three red; let its
    OSError through -> missing red, or only a missing file's -> a-folder red;
    let `_read_metadata_storage` raise the RecursionError -> nested-too-deep
    red.
    """
    proj = _producer(tmp_path)
    meta = proj / "metadata.json"
    if callable(change):
        meta.write_text(change(meta.read_text(encoding="utf-8")), encoding="utf-8")
    else:
        meta.unlink()
        if change == "a-folder":
            meta.mkdir()
            (meta / "notes.txt").write_text("not a file mintd can read\n", encoding="utf-8")
    _commit_all(proj, "metadata.json changed")
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch)

    assert cli.main(["data", "push"]) == 0, _err(capsys)
    assert "pushed it to origin/main" in _err(capsys)


@pytest.mark.parametrize("lock", [
    "schema: '2.0'\nstages: {}\ndatasets:\n- name: ref\n  type: url\n  url: s3://bucket/ref\n",
    "schema: '2.0'\nstages:\n  build:\n    cmd: run\n",
    "schema: '2.0'\nstages:\n  build:\n    cmd: run\n    outs:\n    - path: data/out.csv\n      hash: md5\n",
], ids=["no-stage-run-yet", "stage-without-its-outs", "stage-written-unrun-by-a-push"])
def test_push_refuses_a_stage_short_of_its_declared_outs_without_calling_the_lock_cut_short(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], lock: str,
) -> None:
    """A whole dvc.lock can still record fewer outs than dvc.yaml declares:
    `dvc ds add` writes one with `stages: {}` before any stage runs, a push
    to a version-aware remote writes a stage that never ran with no hash,
    and a lock cut between a stage's command and its outs, or right after an
    out's `hash: md5`, reads the same. DVC pushes nothing for the missing
    outs, so the push stops, names the stage, and gives both ways out,
    without calling the lock damaged.

    Mutations: skip the dvc.yaml comparison -> dvc runs, red; report it as
    cut short -> red; count unhashed outs -> the unrun case pushes, red.
    """
    proj = _producer(tmp_path, version_aware=False)
    write_pipeline(proj, "data/out.csv")
    _commit_all(proj, "pipeline")
    (proj / "dvc.lock").write_text(lock)
    monkeypatch.chdir(proj)

    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "fewer outputs than dvc.yaml declares for dvc.yaml:build" in err
    assert "cut short or damaged" not in err and "dvc repro" in err and "restore it from git" in err
    assert push_clients.push_calls == []


def _pipeline_with_an_unrun_stage(proj: Path) -> None:
    """Stage `build` ran; stage `other` never did, so its lock entry is the
    one a version-aware push writes for it: `path` and `hash` only."""
    write_pipeline(proj, "data/out.csv")
    with (proj / "dvc.yaml").open("a") as f:
        f.write("  other:\n    cmd: run\n    outs:\n    - data/other.csv\n")
    with (proj / "dvc.lock").open("a") as f:
        f.write("  other:\n    cmd: run\n    outs:\n    - path: data/other.csv\n      hash: md5\n")
    _commit_all(proj, "pipeline")


def test_a_push_naming_a_stage_goes_ahead_beside_a_stage_that_never_ran(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Only the stages being pushed count: `mintd data push dvc.yaml:build`
    uploads build although `other`, in the same dvc.lock, never ran. Real
    `dvc push dvc.yaml:build` exits 0 there too.

    Mutation: check every stage of the lock whatever the push names -> refused,
    red.
    """
    proj = _producer(tmp_path, version_aware=False)
    _pipeline_with_an_unrun_stage(proj)
    monkeypatch.chdir(proj)

    assert cli.main(["data", "push", "dvc.yaml:build"]) == 0
    assert "✓ pushed 1 object(s)" in _err(capsys)
    assert [c.targets for c in push_clients.push_calls] == [["dvc.yaml:build"]]


def test_a_push_naming_a_stage_that_never_ran_is_refused(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Mutation: leave a named stage out of the check -> dvc runs, red."""
    proj = _producer(tmp_path, version_aware=False)
    _pipeline_with_an_unrun_stage(proj)
    monkeypatch.chdir(proj)

    assert cli.main(["data", "push", "dvc.yaml:other"]) == 1
    err = _err(capsys)
    assert "fewer outputs than dvc.yaml declares for dvc.yaml:other" in err
    assert "run dvc repro dvc.yaml:other, then push" in err and "push the rest" not in err
    assert push_clients.push_calls == []


def test_a_full_push_beside_a_stage_that_never_ran_says_how_to_push_the_rest(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A push of everything includes the stage that never ran, so it stops,
    names that stage, and gives both ways on: run it, or push the rest by
    naming it, with the command spelled out.

    Mutations: drop the push-the-rest example -> red; list the stage that
    never ran among the rest -> red.
    """
    proj = _producer(tmp_path, version_aware=False)
    _pipeline_with_an_unrun_stage(proj)
    monkeypatch.chdir(proj)

    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "fewer outputs than dvc.yaml declares for dvc.yaml:other" in err
    assert "run dvc repro dvc.yaml:other, then push" in err
    assert "or push the rest by naming it, for example mintd data push dvc.yaml:build data/final.dvc" in err
    assert push_clients.push_calls == []


def test_push_naming_a_path_stops_on_a_cut_pointer_with_the_push_hint(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A path target is found by reading every pointer, so a cut one stops
    the push even when the path names another output. It is a push
    refusal, with the push's way out, not the pull's.

    Mutation: let `PointerCutShort` out of `push_targets` unconverted -> the
    pull's hint, red.
    """
    proj = _producer(tmp_path, version_aware=False)
    write_pipeline(proj, "data/out.csv")
    _commit_all(proj, "pipeline")
    (proj / "data" / "final.dvc").write_text("outs:\n- path: final\n  hash: md5\n  files:\n")
    monkeypatch.chdir(proj)

    assert cli.main(["data", "push", "data/out.csv"]) == 1
    err = _err(capsys)
    assert "data/final.dvc is cut short or damaged (the file list of final is missing)" in err
    assert "a push naming a path reads every pointer" in err
    assert "mintd data add" in err and "then push" in err and "ask them to" not in err
    assert push_clients.push_calls == []


@pytest.mark.parametrize("where", ["no-dvc-yaml", "gitignored", "subrepo"])
def test_push_is_not_stopped_by_a_dvc_lock_dvc_never_reads(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], where: str,
) -> None:
    """DVC reads a dvc.lock only beside a dvc.yaml it collects, so an empty
    one with no dvc.yaml beside it, or in a folder .gitignore excludes, is
    no part of the push, and real dvc pushes everything.

    A subrepo (a folder with its own `.dvc/`) is pushed from there, not here.

    Mutations: check every dvc.lock -> no-dvc-yaml red; check a dvc.yaml in
    an ignored folder -> gitignored red; drop the subrepo filter -> subrepo
    red.
    """
    proj = _producer(tmp_path, version_aware=False)
    stray = proj / (".venv/x" if where == "gitignored" else "sub")
    stray.mkdir(parents=True)
    if where == "subrepo":
        (stray / ".dvc").mkdir()
        (stray / "dvc.yaml").write_text("stages:\n  build:\n    cmd: run\n    outs:\n    - out.csv\n")
    if where == "gitignored":
        (proj / ".gitignore").write_text((proj / ".gitignore").read_text() + "/.venv/\n")
        (stray / "dvc.yaml").write_text("stages:\n  build:\n    cmd: run\n    outs:\n    - out.csv\n")
        _commit_all(proj, "ignore .venv")
    (stray / "dvc.lock").write_text("")
    monkeypatch.chdir(proj)

    assert cli.main(["data", "push"]) == 0, _err(capsys)
    assert len(push_clients.push_calls) == 1


def test_push_of_another_output_goes_ahead_but_commits_nothing_while_a_pointer_is_cut_short(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Only the push's own scope is checked before the upload: pushing the
    pipeline's stage goes ahead with data/final.dvc cut short. The commit
    step then commits nothing while a changed pointer is cut short, and
    says which.

    Mutation: check every pointer whatever the selection -> dvc never runs,
    red.
    """
    proj = _producer(tmp_path, version_aware=False)
    write_pipeline(proj, "data/out.csv")
    _commit_all(proj, "pipeline")
    (proj / "data" / "final.dvc").write_text("")
    monkeypatch.chdir(proj)

    assert cli.main(["data", "push", "dvc.yaml:build"]) == 1
    assert [c.targets for c in push_clients.push_calls] == [["dvc.yaml:build"]]
    assert "data/final.dvc is cut short or damaged" in _err(capsys)


def test_push_to_a_non_default_remote_commits_nothing(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Importers pull from the default remote, and on a version-aware remote
    DVC records versions read from it whatever `--remote` says: refused
    before anything uploads. Mutation: drop the refusal -> uploaded, red."""
    proj = _producer(tmp_path)
    before = _head(proj)
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch)

    assert cli.main(["data", "push", "--remote", "other", "data/final"]) == 1
    assert "--remote other isn't the default remote storage" in _err(capsys)
    assert push_clients.push_calls == []
    assert _head(proj) == before


@pytest.mark.parametrize(
    "shape",
    [
        "detached", "no-commit-yet", "deleted-pointer", "nested-project", "nested-clone",
        "branch-tracks-another-name", "config-local-default", "config-local-url", "config-local-worktree",
        "config-not-committed", "dvc-yaml-not-committed", "staged-deletion", "no-default-remote",
    ],
)
def test_push_leaves_the_commit_when_git_state_is_unusual(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], shape: str,
) -> None:
    """Each state where committing is not mintd's call falls back to #61's
    warning with the reason, exit 0. The nested case matters most: a DVC
    project below its git repository's top level must not commit the
    enclosing repo.

    Mutation: drop the matching gate -> a commit (or an exit 1), red.
    """
    reason = {
        "detached": "HEAD is detached",
        "no-commit-yet": "the repository has no commit yet",
        "deleted-pointer": "data/final.dvc was deleted",
        "nested-project": "the DVC project is not the root of its git repository",
        "nested-clone": "you are in another git repository than the DVC project's",
        "branch-tracks-another-name": "wip tracks origin/main, a branch of another name",
        "config-local-default": ".dvc/config.local sends pushes to scratch",
        "config-local-url": ".dvc/config.local overrides storage's url",
        # dvc reads a worktree remote as version-aware: importers would read the committed md5 layout
        "config-local-worktree": ".dvc/config.local overrides storage's worktree",
        "config-not-committed": ".dvc/config is not committed",
        "dvc-yaml-not-committed": "dvc.yaml is not committed",
        "staged-deletion": "data/final.dvc is staged for deletion",
        "no-default-remote": "no default DVC remote in .dvc/config",
    }[shape]
    if shape == "nested-project":
        outer = tmp_path / "outer"
        outer.mkdir()
        _git(["init", "-q", "-b", "main"], cwd=outer)
        _identity(outer)
        proj = _producer(outer, commit=False)
        shutil.rmtree(proj / ".git")  # one repository, the DVC project a folder in it
        _git(["add", "-A"], cwd=outer)
        _git(["commit", "-q", "-m", "track"], cwd=outer)
        repo = outer
    else:
        proj = repo = _producer(tmp_path, commit=shape != "no-commit-yet")
    if shape == "detached":
        _git(["checkout", "-q", "--detach"], cwd=proj)
    if shape == "branch-tracks-another-name":
        # `git checkout -b wip origin/main` makes origin/main wip's upstream;
        # pushing wip's commits there is what git's own default refuses.
        _git(["checkout", "-q", "-b", "wip", "origin/main"], cwd=proj)
        (proj / "experiment.txt").write_text("wip\n")
        _git(["add", "experiment.txt"], cwd=proj)
        _git(["commit", "-q", "-m", "WIP experiment"], cwd=proj)
    if shape == "config-local-default":
        (proj / ".dvc" / "config.local").write_text("[core]\n    remote = scratch\n")
    if shape == "config-local-url":
        (proj / ".dvc" / "config.local").write_text("['remote \"storage\"']\n    url = s3://scratch/x\n")
    if shape == "config-local-worktree":
        (proj / ".dvc" / "config.local").write_text("['remote \"storage\"']\n    worktree = true\n")
    if shape == "config-not-committed":
        _git(["rm", "-q", "--cached", ".dvc/config"], cwd=proj)
        _git(["commit", "-q", "-m", "untrack the config"], cwd=proj)
    if shape == "dvc-yaml-not-committed":
        write_pipeline(proj, "data/out.csv")
        _git(["add", "dvc.lock"], cwd=proj)
        _git(["commit", "-q", "-m", "lock only"], cwd=proj)
    if shape == "staged-deletion":
        _git(["rm", "-q", "--cached", "data/final.dvc"], cwd=proj)
    if shape == "no-default-remote":  # reached only with --remote now: with neither, push stops before uploading
        (proj / ".dvc" / "config").write_text("")
        _git(["commit", "-q", "-am", "no remote"], cwd=proj)
    before = _git(["rev-list", "--all"], cwd=repo)
    if shape == "nested-clone":
        (proj / "notebooks").mkdir()
        _git(["init", "-q", "-b", "main"], cwd=proj / "notebooks")  # a separate repository inside the project
        monkeypatch.chdir(proj / "notebooks")
    else:
        monkeypatch.chdir(proj)
    if shape == "deleted-pointer":
        (proj / "data" / "final.dvc").unlink()  # and the plain double rewrites nothing
    else:
        _rewrites_like_dvc(push_clients, monkeypatch)

    assert cli.main(["data", "push", *(["--remote", "storage"] if shape == "no-default-remote" else [])]) == 0
    err = _err(capsys)
    assert "commit and push them" in err and f"not committed: {reason}" in err
    assert _git(["rev-list", "--all"], cwd=repo) == before
    if shape == "branch-tracks-another-name":
        assert "WIP experiment" not in _git(["log", "main"], cwd=tmp_path / "origin.git")


def test_md5_remote_targeted_push_does_not_commit_an_unpushed_pointer(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """On an md5-layout remote nothing in a pointer shows its data was pushed,
    so a targeted push commits only what it uploaded: a changed pointer it
    did not push stays for the user.

    Mutation: drop the selection check -> data/other.dvc is committed, red.
    """
    proj = _producer(tmp_path, version_aware=False)
    write_pointer(proj, "data/other", md5="c" * 32, version_id=None)
    _commit_all(proj, "other")
    write_pointer(proj, "data/other", md5="d" * 32, version_id=None)  # re-added, not pushed
    before = _head(proj)
    monkeypatch.chdir(proj)  # an md5-layout push rewrites no pointer: the plain double

    assert cli.main(["data", "push", "data/final/x.csv"]) == 0
    assert "not committed: on an md5-layout remote nothing shows data/other.dvc reached S3" in _err(capsys)
    assert _head(proj) == before


def test_failing_pre_commit_hook_leaves_nothing_committed(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A hook that refuses the commit: exit 1, the data is on S3, nothing
    committed. Mutation: treat a commit error as success -> exit 0, red."""
    proj = _producer(tmp_path)
    hook = proj / ".git" / "hooks" / "pre-commit"
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")  # LF, so Git for Windows' sh runs it
    hook.chmod(0o755)
    before = _head(proj)
    monkeypatch.setenv("COLUMNS", "1000")  # the hint is checked whole, not wrapped
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch)

    assert cli.main(["data", "push", "data/final"]) == 1
    err = _err(capsys)
    assert "on S3" in err and "git commit failed: git printed no reason" in err
    # The hint runs from any directory: `git -C <root>`, quoted paths.
    assert re.search(r"git -C \S+ commit -m 'Record pushed data versions' -- data/final\.dvc && git -C \S+ push", err)
    assert _head(proj) == before


def test_push_from_a_feature_branch_says_when_importers_see_it(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Importers read the remote's default branch: a feature branch's commit
    reaches them when it merges. Mutation: drop the note -> red."""
    proj = _producer(tmp_path)
    _git(["checkout", "-q", "-b", "feature"], cwd=proj)
    _git(["push", "-q", "-u", "origin", "feature"], cwd=proj)
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch)

    assert cli.main(["data", "push", "data/final"]) == 0
    err = _err(capsys)
    assert "pushed it to origin/feature" in err and "once feature merges into main" in err


def test_push_on_a_new_branch_pushes_it_to_origin_and_tracks_it(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A branch made with `git switch -c` has no upstream: the pointer commit
    goes to origin under the branch's name, and the branch tracks it from then
    on, as `git push -u` would. Main is untouched, and with push.followTags
    the annotated tag here stays here.

    Mutation: push without -u -> no upstream, red; refuse a branch with no
    upstream -> exit 1, red; drop --no-follow-tags -> the tag on origin, red."""
    proj = _producer(tmp_path)
    origin = tmp_path / "origin.git"
    on_main = _head(origin, "main")
    _git(["config", "push.followTags", "true"], cwd=proj)
    _git(["tag", "-a", "v0.0.2", "-m", "release v0.0.2"], cwd=proj)
    _git(["switch", "-q", "-c", "feature"], cwd=proj)
    monkeypatch.chdir(proj)
    _rewrites_like_dvc(push_clients, monkeypatch)

    assert cli.main(["data", "push", "data/final"]) == 0
    err = _err(capsys)
    assert "pushed it to origin/feature" in err and "once feature merges into main" in err
    assert _head(origin, "feature") == _head(proj)
    assert _git(["rev-parse", "--abbrev-ref", "feature@{upstream}"], cwd=proj).strip() == "origin/feature"
    assert _head(origin, "main") == on_main
    assert _git(["tag", "--list"], cwd=origin) == ""


@pytest.mark.parametrize("upstream", [True, False], ids=["ahead-of-upstream", "no-upstream"])
def test_a_rerun_after_a_failed_git_push_says_the_commit_is_still_local(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], upstream: bool,
) -> None:
    """After a failed push the pointers are committed, so a rerun finds
    nothing to commit; importers still see nothing until the commit is
    pushed, so no ✓ while the branch is ahead of its upstream, or has commits
    on no remote at all.

    Mutation: drop the ahead check -> a ✓, red.
    """
    proj = _producer(tmp_path)
    if not upstream:
        _git(["branch", "--unset-upstream"], cwd=proj)
    write_pointer(proj, "data/final", files={"x.csv": "v-1", "y.csv": "v-2"})
    _git(["commit", "-q", "-am", "pin, not pushed"], cwd=proj)
    monkeypatch.chdir(proj)

    assert cli.main(["data", "push"]) == 0
    err = _err(capsys)
    where = "origin/main" if upstream else "any remote"
    assert "✓" not in err and f"1 commit(s) on this branch are not on {where} yet" in err
    assert cli.main(["--json", "data", "push"]) == 0
    assert json.loads(capsys.readouterr().out)["git"]["state"] == "unpushed"


@pytest.mark.parametrize("pushed", [True, False], ids=["on-origin-wip", "on-no-remote"])
def test_a_branch_tracking_another_name_is_judged_by_any_remote(
    push_clients: _FakeDvcOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], pushed: bool,
) -> None:
    """`git checkout -b wip origin/main` tracks main, but `git push` sends wip
    to origin/wip: whether its commits reached a remote is the question, not
    whether main has them. Mutation: count `@{u}..HEAD` here -> no ✓ for a
    pushed branch, and a `git push` hint git refuses, red."""
    proj = _producer(tmp_path)
    write_pointer(proj, "data/final", files={"x.csv": "v-1", "y.csv": "v-2"})  # pinned and pushed
    _commit_all(proj, "pinned")
    _git(["checkout", "-q", "-b", "wip", "origin/main"], cwd=proj)
    (proj / "experiment.txt").write_text("wip\n")
    _git(["add", "experiment.txt"], cwd=proj)
    _git(["commit", "-q", "-m", "WIP experiment"], cwd=proj)
    if pushed:
        _git(["push", "-q", "origin", "wip"], cwd=proj)
    monkeypatch.chdir(proj)

    assert cli.main(["data", "push"]) == 0
    err = _err(capsys)
    if pushed:
        assert "✓" in err and "not on" not in err
    else:
        assert "✓" not in err and "1 commit(s) on this branch are not on any remote yet" in err


def test_commit_that_landed_despite_a_git_error_is_still_pushed(tmp_path: Path) -> None:
    """A hook or the timeout can kill git after the commit landed: HEAD moved,
    so the commit is pushed rather than reported as failed.
    Mutation: return commit_failed on any commit error -> red."""
    proj = _producer(tmp_path)
    write_pointer(proj, "data/final", files={"x.csv": "v-1", "y.csv": "v-2"})

    class _KilledAfterCommit(SubprocessRegistryGitOps):
        def commit_paths(self, work_dir: Path, paths: list[str], message: str) -> None:
            super().commit_paths(work_dir, paths, message)
            raise GitOpError(["git", "commit"], "timed out")

    outcome = commit_pushed_pointers(
        proj, ["data/final.dvc"], git_ops=_KilledAfterCommit(), remote=None, selection=None,
    )
    assert outcome.state == "pushed"
    assert _head(tmp_path / "origin.git", "main") == _head(proj)


@pytest.mark.parametrize("refused_before_git", [True, False])
def test_a_gh_failed_push_keeps_its_own_hint(tmp_path: Path, refused_before_git: bool) -> None:
    """Not "git push": the hint names what to fix in gh first."""
    from mintd._registry_git_ops import GitHubAccessMissing

    proj = _producer(tmp_path)
    write_pointer(proj, "data/final", files={"x.csv": "v-1", "y.csv": "v-2"})

    class _Refused(SubprocessRegistryGitOps):
        def push_to(self, work_dir: Path, remote: str, ref: str, *, set_upstream: bool = False) -> None:
            if refused_before_git:
                raise GitHubAccessMissing("git@github.com:example-lab/proj.git", hint="THE GH FIX")
            raise GitOpError(["git", "push"], "fatal: unable to access ... 403", hint="THE GH FIX")

    outcome = commit_pushed_pointers(proj, ["data/final.dvc"], git_ops=_Refused(), remote=None, selection=None)
    assert outcome.state == "push_failed"
    assert outcome.hint == "THE GH FIX"


def test_real_dvc_push_of_one_file_commits_the_whole_folder(
    push_clients: _FakeDvcOps, tmp_path: Path, real_dvc, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Real dvc and real git on an md5 local remote: re-adding a changed folder
    and pushing one file of it uploads the whole folder and commits only its
    pointer. Pushed bare, dvc uploads x.csv and the manifest, never y.csv,
    and nothing shows the pointer was pushed, so nothing is committed.

    Mutation: push the target as typed -> y.csv missing and no commit, red.
    """
    from mintd._config import Timeouts
    from mintd._dvc_ops import SubprocessDvcOps

    for key, value in real_dvc.env.items():
        monkeypatch.setenv(key, value)  # SubprocessDvcOps inherits the redirect
    ws = tmp_path / "ws"
    ws.mkdir()
    store = tmp_path / "store"
    _git(["init", "-q", "-b", "main"], cwd=ws)
    _identity(ws)
    real_dvc(["init", "-q"], cwd=ws, check=True)
    real_dvc(["remote", "add", "-d", "storage", str(store)], cwd=ws, check=True)
    (ws / "data" / "final").mkdir(parents=True)
    for name in ("x.csv", "y.csv"):
        (ws / "data" / "final" / name).write_text(f"{name}\n")
    real_dvc(["add", "data/final"], cwd=ws, check=True)
    _git(["add", "-A"], cwd=ws)
    _git(["commit", "-q", "-m", "track"], cwd=ws)
    origin = _upstream(tmp_path, ws)
    (ws / "data" / "final" / "x.csv").write_text("x2\n")
    real_dvc(["add", "data/final"], cwd=ws, check=True)
    monkeypatch.setattr(push_clients, "push", SubprocessDvcOps(timeouts=Timeouts()).push)
    monkeypatch.chdir(ws)

    assert cli.main(["data", "push", "data/final/x.csv"]) == 0, _err(capsys)
    blobs = sorted(p.read_text() for p in store.rglob("*") if p.is_file() and not p.name.endswith(".dir"))
    assert blobs == ["x2\n", "y.csv\n"], blobs
    assert any(p.name.endswith(".dir") for p in store.rglob("*"))  # and the folder's manifest
    assert _git(["log", "-1", "--name-only", "--format="], cwd=origin).split() == ["data/final.dvc"]


# --- the post-push check, against moto ---------------------------------------
#
# S3 is moto. DVC is the fake, whose on_push does to S3 and to the pointer
# files what a dvc push would: `_dvc_uploads` uploads each file that has no
# version ID and records the version S3 returns, and `_dvc_pins_what_is_there`
# reproduces DVC's post-push rebuild, which pins whatever object is at the path
# without checking its bytes.

import hashlib  # noqa: E402

from mintd._dvc_state import cache_path_for  # noqa: E402

KEY = "lab/p/data/x.csv"


def _bytes_md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()


def _x_pointer(proj: Path, data: bytes, cloud: dict | None = None) -> None:
    rec: dict = {"md5": _bytes_md5(data), "size": len(data), "hash": "md5", "path": "x.csv"}
    if cloud is not None:
        rec["cloud"] = cloud
    (proj / "data" / "x.csv.dvc").write_text(yaml.safe_dump({"outs": [rec]}, sort_keys=False))


def _moto_producer(tmp_path: Path, s3, *, data: bytes = b"x-data\n", cache: bool = True,
                   cloud: dict | None = None) -> Path:
    """`data/x.csv` tracked by `data/x.csv.dvc`, committed and pushed to a
    bare upstream; its bytes in the cache unless `cache=False`."""
    proj = tmp_path / "proj"
    proj.mkdir()
    _git(["init", "-q", "-b", "main"], cwd=proj)
    _identity(proj)
    stage_dvc_project(proj)
    (proj / ".gitignore").write_text("/data/x.csv\n/.dvc/cache/\n")
    (proj / "data").mkdir()
    (proj / "data" / "x.csv").write_bytes(data)
    if cache:
        obj = cache_path_for(proj / ".dvc" / "cache", _bytes_md5(data))
        obj.parent.mkdir(parents=True)
        obj.write_bytes(data)
    _x_pointer(proj, data, cloud)
    _git(["add", "-A"], cwd=proj)
    _git(["commit", "-q", "-m", "track"], cwd=proj)
    _upstream(tmp_path, proj)
    return proj


@pytest.fixture
def moto_push(push_clients: _FakeDvcOps, s3_versioned, monkeypatch: pytest.MonkeyPatch):
    s3, bucket = s3_versioned
    monkeypatch.setattr("mintd._push_verify._create_s3_client", lambda cfg, profile, **_: s3)
    return push_clients, s3, bucket


def _records_of(proj: Path):
    doc = yaml.safe_load((proj / "data" / "x.csv.dvc").read_text())
    return doc, doc["outs"][0]


def _dvc_uploads(s3, bucket: str, proj: Path, *, body: bytes | None = None):
    def on_push(cwd, targets):
        doc, rec = _records_of(proj)
        if "storage" in (rec.get("cloud") or {}):
            return
        data = body if body is not None else cache_path_for(proj / ".dvc" / "cache", rec["md5"]).read_bytes()
        put = s3.put_object(Bucket=bucket, Key=KEY, Body=data)
        rec["cloud"] = {"storage": {"etag": put["ETag"].strip('"'), "version_id": put["VersionId"]}}
        (proj / "data" / "x.csv.dvc").write_text(yaml.safe_dump(doc, sort_keys=False))
    return on_push


def _dvc_pins_what_is_there(s3, bucket: str, proj: Path):
    def on_push(cwd, targets):
        doc, rec = _records_of(proj)
        if "storage" in (rec.get("cloud") or {}):
            return
        head = s3.head_object(Bucket=bucket, Key=KEY)
        rec["cloud"] = {"storage": {"etag": head["ETag"].strip('"'), "version_id": head["VersionId"]}}
        (proj / "data" / "x.csv.dvc").write_text(yaml.safe_dump(doc, sort_keys=False))
    return on_push


def test_check_a_push_that_uploads_is_verified_committed_and_pushed(moto_push, tmp_path, monkeypatch, capsys) -> None:
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    monkeypatch.chdir(proj)
    dvc.on_push = _dvc_uploads(s3, bucket, proj)
    assert cli.main(["data", "push"]) == 0, _err(capsys)
    err = _err(capsys)
    assert "✓ 1 file(s) verified on s3://test-bucket/lab/p (1 uploaded and verified)" in err
    assert "pushed it to origin/main" in err
    # Every dvc push of the command ran with one throwaway site cache, gone after.
    site = {c.env["DVC_SITE_CACHE_DIR"] for c in dvc.push_calls}
    assert len(site) == 1 and not Path(site.pop()).exists()


@pytest.mark.parametrize("setting", ['version_aware = "true"', "worktree = true"])
def test_check_verifies_a_remote_dvc_reads_as_version_aware(moto_push, tmp_path, monkeypatch, capsys, setting) -> None:
    """dvc strips the quotes from a quoted `version_aware`, and turns it on
    for a `worktree` remote that doesn't set it, so DVC records version IDs
    there: push verifies them as on any version-aware remote.

    Mutation: read only an unquoted `version_aware` key -> push skips the
    check, no verified line, red.
    """
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    cfg = proj / ".dvc" / "config"
    cfg.write_text(cfg.read_text().replace("version_aware = true", setting))
    _git(["commit", "-q", "-am", "remote setting"], cwd=proj)
    monkeypatch.chdir(proj)
    dvc.on_push = _dvc_uploads(s3, bucket, proj)
    assert cli.main(["data", "push"]) == 0, _err(capsys)
    assert "✓ 1 file(s) verified on s3://test-bucket/lab/p (1 uploaded and verified)" in _err(capsys)


def test_check_dvc_pinning_other_bytes_fails_and_commits_nothing(moto_push, tmp_path, monkeypatch, capsys) -> None:
    """DVC's rebuild pins the object at the path whatever it holds. The offline
    judge passes (an ID is present); only the content proof catches it."""
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    head = _head(proj)
    s3.put_object(Bucket=bucket, Key=KEY, Body=b"someone else's bytes")
    monkeypatch.chdir(proj)
    dvc.on_push = _dvc_pins_what_is_there(s3, bucket, proj)
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "the pinned version holds other bytes: data/x.csv" in err and "✓" not in err
    assert _head(proj) == head


def test_check_ids_only_under_another_prefix_with_a_push_that_does_nothing_fail(
    moto_push, tmp_path, monkeypatch, capsys,
) -> None:
    """cms-pdc: the recorded IDs exist only under the old prefix, the file is
    in the cache, and DVC uploads nothing. Repair strips the stale ID; the
    check finds no ID after the push and says DVC uploaded nothing."""
    dvc, s3, bucket = moto_push
    old = s3.put_object(Bucket=bucket, Key="old-prefix/data/x.csv", Body=b"x-data\n")["VersionId"]
    proj = _moto_producer(tmp_path, s3, cloud={"storage": {"etag": _bytes_md5(b"x-data\n"), "version_id": old}})
    monkeypatch.chdir(proj)
    dvc.push_result = DvcPushResult(pushed=0, up_to_date=True)
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "re-uploading data/x.csv (stale ID)" in err
    assert "the remote has probably moved" in err
    assert "no S3 version ID recorded: data/x.csv" in err and "✓" not in err


def test_check_a_stale_id_with_no_object_and_no_cache_stops_before_anything(
    moto_push, tmp_path, monkeypatch, capsys,
) -> None:
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3, cache=False,
                          cloud={"storage": {"etag": _bytes_md5(b"x-data\n"), "version_id": "gone"}})
    # A second, fixable pointer: its stale ID would be stripped, but nothing
    # is written while another file can't be fixed.
    y = b"y-data\n"
    obj = cache_path_for(proj / ".dvc" / "cache", _bytes_md5(y))
    obj.parent.mkdir(parents=True)
    obj.write_bytes(y)
    (proj / "data" / "y.csv.dvc").write_text(yaml.safe_dump({"outs": [{
        "md5": _bytes_md5(y), "size": len(y), "hash": "md5", "path": "y.csv",
        "cloud": {"storage": {"etag": _bytes_md5(y), "version_id": "gone"}}}]}, sort_keys=False))
    before = {p: (proj / "data" / p).read_bytes() for p in ("x.csv.dvc", "y.csv.dvc")}
    monkeypatch.chdir(proj)
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "nothing was written or pushed" in err and "data/x.csv" in err and "data/y.csv" not in err
    # No cache holds the bytes and S3 doesn't at the key, so a pull can't fetch them; adding the file again can.
    assert "mintd data add data/x.csv" in err and "mintd data pull" not in err
    assert dvc.push_calls == []
    assert {p: (proj / "data" / p).read_bytes() for p in before} == before


def test_check_a_stage_out_in_no_cache_and_not_on_s3_names_the_stage_to_run_again(
    moto_push, tmp_path, monkeypatch, capsys,
) -> None:
    """Stage a's bytes are in no cache and not at their S3 key: a pull would fail the same way, so the hint
    names the stage to run again. Mutation: suggest `mintd data pull` for it again -> red."""
    dvc, s3, bucket = moto_push
    proj = _moto_pipeline(tmp_path, s3, bucket)
    cache_path_for(proj / ".dvc" / "cache", _bytes_md5(b"a\n")).unlink()
    monkeypatch.chdir(proj)
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "nothing was written or pushed" in err and "data/a.csv" in err
    assert "dvc repro dvc.yaml:a" in err and "mintd data pull" not in err
    assert dvc.push_calls == []


def test_the_stuck_hint_names_what_puts_each_out_back() -> None:
    """One line per out, not per file: a stage out's stage (in its own pipeline), a `.dvc` out's path, a folder
    whose tree isn't cached the same as any other (no pull: a version-aware remote never stores the tree). Each
    line pastes as printed: a space in a path or a pipeline's folder is quoted. Mutations: name the file inside
    the folder -> red; leave the path, or the repro target, unquoted -> red."""
    import shlex

    from mintd._pin_proof import Entry, Out
    from mintd._push_verify import _stuck_hint

    outs: list[Entry | Out] = [
        Entry("sub/dvc.lock", "fan@a", "sub/out", "f1.csv", "0" * 32, 1, "k1"),
        Entry("sub/dvc.lock", "fan@a", "sub/out", "f2.csv", "1" * 32, 1, "k2"),
        Entry("data/x.csv.dvc", None, "data/x.csv", None, "2" * 32, 1, "k3"),
        Entry("data/d.dvc", None, "data/d", "inner.csv", "3" * 32, 1, "k4"),
        Out("data/raw.dvc", None, 0, "data/raw")]
    assert _stuck_hint(outs) == (
        "run the stage again, or add the file again with its bytes in place, then push:\n"
        "dvc repro sub/dvc.yaml:fan@a\nmintd data add data/d\nmintd data add data/raw\nmintd data add data/x.csv")
    spaced = _stuck_hint([Entry("data/my file.csv.dvc", None, "data/my file.csv", None, "4" * 32, 1, "k5"),
                          Entry("my pipe/dvc.lock", "deep", "my pipe/out.csv", None, "5" * 32, 1, "k6")])
    assert [shlex.split(line) for line in spaced.splitlines()[1:]] == [
        ["dvc", "repro", "my pipe/dvc.yaml:deep"], ["mintd", "data", "add", "data/my file.csv"]]


def test_check_dvc_commit_f_is_reattached_with_no_upload(moto_push, tmp_path, monkeypatch, capsys) -> None:
    dvc, s3, bucket = moto_push
    v = s3.put_object(Bucket=bucket, Key=KEY, Body=b"x-data\n")["VersionId"]
    proj = _moto_producer(tmp_path, s3)  # committed with no ID, as `dvc commit -f` leaves it
    monkeypatch.chdir(proj)
    puts: list[str] = []
    s3.meta.events.register("before-send.s3.PutObject", lambda request, **_: puts.append(request.url))
    dvc.on_push = _dvc_uploads(s3, bucket, proj)
    assert cli.main(["data", "push"]) == 0, _err(capsys)
    err = _err(capsys)
    assert "re-attached data/x.csv (no ID)" in err
    assert "`dvc add` or `dvc commit` rewrote these .dvc files" in err
    assert puts == []
    assert _records_of(proj)[1]["cloud"]["storage"]["version_id"] == v


def test_check_refuses_a_non_default_remote_before_uploading(moto_push, tmp_path, monkeypatch, capsys) -> None:
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    monkeypatch.chdir(proj)
    assert cli.main(["data", "push", "--remote", "backup"]) == 1
    assert "isn't the default remote storage" in _err(capsys)
    assert dvc.push_calls == []


def test_check_refuses_a_remote_with_its_own_access_keys(moto_push, tmp_path, monkeypatch, capsys) -> None:
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    with open(proj / ".dvc" / "config.local", "w") as f:
        f.write("['remote \"storage\"']\n    access_key_id = AKIA\n    secret_access_key = s\n")
    monkeypatch.chdir(proj)
    assert cli.main(["data", "push"]) == 1
    assert "carries its own access keys" in _err(capsys)
    assert dvc.push_calls == []


def test_check_needs_the_pointer_list_from_git(moto_push, tmp_path, monkeypatch, capsys) -> None:
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    (proj / ".git").rename(tmp_path / "proj.git")  # moved, not deleted: Windows can't unlink git's read-only objects
    (tmp_path / ".git").rename(tmp_path / ".git-moved")  # no repo above it either
    monkeypatch.chdir(proj)
    dvc.on_push = _dvc_uploads(s3, bucket, proj)
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "git couldn't list the pointer files" in err and "✓" not in err


def test_check_a_failed_second_group_puts_the_pointer_back_and_the_rerun_reattaches(
    moto_push, tmp_path, monkeypatch, capsys,
) -> None:
    """The repair re-attaches x's ID, then the second group fails. The pointer
    goes back to its bytes from before the command, and the rerun re-attaches
    the same version and uploads nothing."""
    dvc, s3, bucket = moto_push
    put = s3.put_object(Bucket=bucket, Key=KEY, Body=b"x-data\n")
    proj = _moto_producer(tmp_path, s3)
    head = _head(proj)
    before = (proj / "data" / "x.csv.dvc").read_bytes()
    monkeypatch.chdir(proj)
    calls: list[int] = []

    def second_fails(cwd, targets):
        calls.append(1)
        if len(calls) == 2:
            assert (proj / "data" / "x.csv.dvc").read_bytes() != before  # the repair wrote
            raise DvcPushError("dvc push failed (exit 1): boom")

    dvc.on_push = second_fails
    assert cli.main(["data", "push", "data/x.csv.dvc", "dvc.yaml:nope"]) == 1
    assert "dvc push failed (exit 1): boom" in _err(capsys)
    assert (proj / "data" / "x.csv.dvc").read_bytes() == before
    assert _head(proj) == head

    dvc.on_push = _dvc_uploads(s3, bucket, proj)
    assert cli.main(["data", "push"]) == 0, _err(capsys)
    assert _records_of(proj)[1]["cloud"]["storage"]["version_id"] == put["VersionId"]
    assert len(s3.list_object_versions(Bucket=bucket, Prefix=KEY)["Versions"]) == 1, "nothing uploaded again"


_LOCK = (
    "schema: '2.0'\nstages:\n  build:\n    cmd: python build.py\n    deps:\n    - path: build.py\n"
    "      hash: md5\n      md5: 0123456789abcdef0123456789abcdef\n      size: 10\n    outs:\n"
    "    - path: data/out.csv\n      hash: md5\n      md5: fedcba9876543210fedcba9876543210\n      size: 5\n"
)


@pytest.mark.parametrize(
    "stop",
    [DvcPushError("dvc push failed (exit 1): 1 file failed to upload"), KeyboardInterrupt(),
     WallTimeoutExceeded(1.0)],
    ids=["dvc-fails", "ctrl-c", "wall-timeout"],
)
def test_check_a_failed_or_interrupted_push_puts_every_pointer_file_back(moto_push, tmp_path, stop) -> None:
    """DVC re-dumps pushed pointers even when the upload fails or is
    interrupted: listing only what reached S3, or cut short if dvc is killed.
    Every pointer file goes back byte for byte as it was before the command,
    CRLF included: the pushed one (whose ID the repair had re-attached), an
    unselected sibling, dvc.lock and a nested pipeline's lock. A subrepo's lock
    is not this push's: a change made to it meanwhile stays.
    Mutations: put back with `restore` -> red; read the bytes after
    `write_repair` -> the re-attached ID stays, red; save only the root
    dvc.lock, or no lock -> red; walk into the subrepo -> red."""
    dvc, s3, bucket = moto_push
    put = s3.put_object(Bucket=bucket, Key=KEY, Body=b"x-data\n")
    proj = _moto_producer(tmp_path, s3)  # no ID in the pointer, so prepare re-attaches put's
    x, y, lock = proj / "data" / "x.csv.dvc", proj / "data" / "y.csv.dvc", proj / "dvc.lock"
    nested = proj / "sub" / "dvc.lock"
    y.write_text(f"outs:\n- md5: {_bytes_md5(b'y-data')}\n  size: 6\n  hash: md5\n  path: y.csv\n")
    lock.write_text(_LOCK)
    nested.parent.mkdir()
    nested.write_text(_LOCK)
    subrepo_lock = proj / "child" / "dvc.lock"
    (proj / "child" / ".dvc").mkdir(parents=True)
    subrepo_lock.write_text(_LOCK)
    files = (x, y, lock, nested)
    for f in files:
        f.write_bytes(f.read_bytes().replace(b"\n", b"\r\n"))
    _git(["add", "-A"], cwd=proj)
    _git(["commit", "-q", "-m", "sibling and lock"], cwd=proj)
    before = {f: f.read_bytes() for f in files}
    found: list[bytes] = []

    def dvc_cuts_them_short(cwd, targets):
        found.append(x.read_bytes())
        for f in files:
            f.write_bytes(f.read_bytes()[:20])
        subrepo_lock.write_text("schema: '2.0'\nstages: {}\n")  # the subrepo's own work
        raise stop

    dvc.on_push = dvc_cuts_them_short
    with pytest.raises(type(stop)):
        data_push(proj, targets=["data/x.csv.dvc"], dvc_ops=dvc)
    assert put["VersionId"] in found[0].decode(), "the repair wrote before the push"
    assert {f: f.read_bytes() for f in files} == before
    assert subrepo_lock.read_text() == "schema: '2.0'\nstages: {}\n"


def test_check_ctrl_c_during_the_repair_puts_the_pointer_back(moto_push, tmp_path, monkeypatch) -> None:
    """A Ctrl-C just after the repair's first write lands (it rolls back only
    on Exception) still leaves the pointer as it was, and nothing uploads.
    Mutation: drop `prepare`'s put-back on BaseException -> red."""
    dvc, s3, bucket = moto_push
    s3.put_object(Bucket=bucket, Key=KEY, Body=b"x-data\n")
    proj = _moto_producer(tmp_path, s3)
    pointer = proj / "data" / "x.csv.dvc"
    before = pointer.read_bytes()
    real_replace = os.replace
    landed: list[bytes] = []

    def ctrl_c_after_the_first_write(src, dst):
        real_replace(src, dst)
        if not landed:
            landed.append(Path(dst).read_bytes())
            raise KeyboardInterrupt

    monkeypatch.setattr("mintd._atomic.os.replace", ctrl_c_after_the_first_write)
    with pytest.raises(KeyboardInterrupt):
        data_push(proj, dvc_ops=dvc)
    assert landed and landed[0] != before, "the repair's write reached the pointer"
    assert pointer.read_bytes() == before
    assert dvc.push_calls == []


def test_check_a_pointer_rewritten_while_being_checked_is_not_committed(
    moto_push, tmp_path, monkeypatch, capsys,
) -> None:
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    head = _head(proj)
    monkeypatch.chdir(proj)
    dvc.on_push = _dvc_uploads(s3, bucket, proj)
    armed = {"on": False}
    real_upload = dvc.on_push

    def upload_then_arm(cwd, targets):
        real_upload(cwd, targets)
        armed["on"] = True

    def rewrite_during_check(request, **_):
        if armed["on"] and "versionId=" in request.url:
            armed["on"] = False
            with open(proj / "data" / "x.csv.dvc", "a") as f:
                f.write("# edited mid-check\n")

    dvc.on_push = upload_then_arm
    s3.meta.events.register_first("before-send.s3.HeadObject", rewrite_during_check)
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "data/x.csv.dvc changed while the push was being checked" in err and "✓" not in err
    assert _head(proj) == head

    # --no-commit: the re-check before the ✓ catches it too.
    _git(["checkout", "-q", "--", "data/x.csv.dvc"], cwd=proj)
    s3.put_object(Bucket=bucket, Key=KEY, Body=b"other bytes")  # so the file is uploaded and checked
    _x_pointer(proj, b"x-data\n")
    dvc.on_push = upload_then_arm
    assert cli.main(["data", "push", "--no-commit"]) == 1
    err = _err(capsys)
    assert "changed while the push was being checked" in err and "✓" not in err


def test_check_a_checked_pointer_rewritten_while_another_is_committed_stops_the_commit(
    moto_push, tmp_path, monkeypatch, capsys,
) -> None:
    """data/y.csv.dvc is already pinned and committed, so it isn't in the
    commit; it is still judged, and rewriting it mid-check fails the push."""
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    y = b"y-data\n"
    obj = cache_path_for(proj / ".dvc" / "cache", _bytes_md5(y))
    obj.parent.mkdir(parents=True, exist_ok=True)
    obj.write_bytes(y)
    put = s3.put_object(Bucket=bucket, Key="lab/p/data/y.csv", Body=y)
    (proj / "data" / "y.csv.dvc").write_text(yaml.safe_dump({"outs": [{
        "md5": _bytes_md5(y), "size": len(y), "hash": "md5", "path": "y.csv",
        "cloud": {"storage": {"etag": put["ETag"].strip('"'), "version_id": put["VersionId"]}}}]}, sort_keys=False))
    _commit_all(proj, "y")
    head = _head(proj)
    monkeypatch.chdir(proj)
    upload = _dvc_uploads(s3, bucket, proj)
    armed = {"on": False}

    def upload_then_arm(cwd, targets):
        upload(cwd, targets)
        armed["on"] = True

    def rewrite_y(request, **_):
        if armed["on"] and "versionId=" in request.url:
            armed["on"] = False
            with open(proj / "data" / "y.csv.dvc", "a") as f:
                f.write("# edited mid-check\n")

    dvc.on_push = upload_then_arm
    s3.meta.events.register_first("before-send.s3.HeadObject", rewrite_y)
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "data/y.csv.dvc changed while the push was being checked" in err and "✓" not in err
    assert _head(proj) == head


def test_check_a_commit_hook_that_rewrites_a_pointer_keeps_the_commit_local(
    moto_push, tmp_path, monkeypatch, capsys,
) -> None:
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    hook = proj / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nprintf '# hook\\n' >> data/x.csv.dvc && git add data/x.csv.dvc\n")
    hook.chmod(0o755)
    monkeypatch.chdir(proj)
    dvc.on_push = _dvc_uploads(s3, bucket, proj)
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "doesn't hold exactly the checked pointer files" in err and "stays local" in err
    assert _head(tmp_path / "origin.git", "main") != _head(proj)  # never pushed


def _moto_pipeline(tmp_path: Path, s3, bucket: str) -> Path:
    """Stage a writes data/a.csv from the data/raw folder; stage b's
    data/b.csv is pinned to a version already on S3. Committed and pushed."""
    proj = _moto_producer(tmp_path, s3)
    b = s3.put_object(Bucket=bucket, Key="lab/p/data/b.csv", Body=b"b\n")
    (proj / "dvc.yaml").write_text(
        "stages:\n"
        "  a:\n    cmd: make a\n    deps: [data/raw]\n    outs: [data/a.csv]\n"
        "  b:\n    cmd: make b\n    outs: [data/b.csv]\n"
    )
    a_bytes = b"a\n"
    obj = cache_path_for(proj / ".dvc" / "cache", _bytes_md5(a_bytes))
    obj.parent.mkdir(parents=True, exist_ok=True)
    obj.write_bytes(a_bytes)
    lock = {"schema": "2.0", "stages": {
        "a": {"cmd": "make a",
              "deps": [{"path": "data/raw", "hash": "md5", "md5": "d" * 32 + ".dir", "size": 3, "nfiles": 1}],
              "outs": [{"path": "data/a.csv", "hash": "md5", "md5": _bytes_md5(a_bytes), "size": 2}]},
        "b": {"cmd": "make b",
              "outs": [{"path": "data/b.csv", "hash": "md5", "md5": _bytes_md5(b"b\n"), "size": 2,
                        "cloud": {"storage": {"etag": b["ETag"].strip('"'), "version_id": b["VersionId"]}}}]},
    }}
    (proj / "dvc.lock").write_text(yaml.safe_dump(lock, sort_keys=False))
    _commit_all(proj, "pipeline")
    return proj


def test_check_records_dvc_wasnt_asked_to_change_are_put_back(moto_push, tmp_path, monkeypatch, capsys) -> None:
    """DVC re-dumps whole stages after a push: stage a's folder dep can come
    back bare (no md5) and an out of another stage degraded. Push doesn't
    change the workspace, so the records from before it are put back."""
    dvc, s3, bucket = moto_push
    proj = _moto_pipeline(tmp_path, s3, bucket)
    before = yaml.safe_load((proj / "dvc.lock").read_text())
    monkeypatch.chdir(proj)

    def dvc_push_of_a(cwd, targets):
        lock = yaml.safe_load((proj / "dvc.lock").read_text())
        out = lock["stages"]["a"]["outs"][0]
        put = s3.put_object(Bucket=bucket, Key="lab/p/data/a.csv", Body=b"a\n")
        out["cloud"] = {"storage": {"etag": put["ETag"].strip('"'), "version_id": put["VersionId"]}}
        del lock["stages"]["a"]["deps"][0]["md5"]          # the bare dep
        del lock["stages"]["b"]["outs"][0]["cloud"]        # a sibling stage degraded
        (proj / "dvc.lock").write_text(yaml.safe_dump(lock, sort_keys=False))

    dvc.on_push = dvc_push_of_a
    assert cli.main(["data", "push", "data/a.csv"]) == 0, _err(capsys)
    after = yaml.safe_load((proj / "dvc.lock").read_text())
    assert after["stages"]["a"]["deps"] == before["stages"]["a"]["deps"]
    assert after["stages"]["b"] == before["stages"]["b"]
    assert "storage" in after["stages"]["a"]["outs"][0]["cloud"]


def test_check_restore_pairs_records_by_path_when_dvc_reorders_a_stage(
    moto_push, tmp_path, monkeypatch, capsys,
) -> None:
    """DVC re-dumps a stage's lock outs sorted by path. Putting back the
    unpushed `cache: false` sibling must not land it on the pushed out's slot."""
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    (proj / "dvc.yaml").write_text(
        "stages:\n  a:\n    cmd: make a\n    outs:\n    - data/z.csv\n    - data/m.csv:\n        cache: false\n"
    )
    z = b"z\n"
    obj = cache_path_for(proj / ".dvc" / "cache", _bytes_md5(z))
    obj.parent.mkdir(parents=True, exist_ok=True)
    obj.write_bytes(z)
    z_out = {"path": "data/z.csv", "hash": "md5", "md5": _bytes_md5(z), "size": 2}
    m_out = {"path": "data/m.csv", "hash": "md5", "md5": "e" * 32, "size": 5}
    (proj / "dvc.lock").write_text(yaml.safe_dump(
        {"schema": "2.0", "stages": {"a": {"cmd": "make a", "outs": [z_out, m_out]}}}, sort_keys=False))
    _commit_all(proj, "pipeline")
    monkeypatch.chdir(proj)

    def dvc_push_sorted(cwd, targets):
        put = s3.put_object(Bucket=bucket, Key="lab/p/data/z.csv", Body=z)
        pinned = {**z_out, "cloud": {"storage": {"etag": put["ETag"].strip('"'), "version_id": put["VersionId"]}}}
        (proj / "dvc.lock").write_text(yaml.safe_dump(
            {"schema": "2.0", "stages": {"a": {"cmd": "make a", "outs": [m_out, pinned]}}}, sort_keys=False))

    dvc.on_push = dvc_push_sorted
    assert cli.main(["data", "push", "a"]) == 0, _err(capsys)
    outs = yaml.safe_load((proj / "dvc.lock").read_text())["stages"]["a"]["outs"]
    assert [o["path"] for o in outs] == ["data/m.csv", "data/z.csv"]
    assert outs[0] == m_out and "storage" in outs[1]["cloud"]


@pytest.mark.parametrize("target", ["fan", "dvc.yaml:fan"])
def test_check_a_foreach_group_target_checks_and_keeps_every_instance(
    moto_push, tmp_path, monkeypatch, capsys, target: str,
) -> None:
    """`dvc push dvc.yaml:fan` pushes every `fan@*`, so each is in the
    check, and the pins DVC writes for them are kept and committed."""
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    (proj / "dvc.yaml").write_text(
        "stages:\n  fan:\n    foreach: [a]\n    do:\n      cmd: make ${item}\n      outs:\n      - data/${item}.csv\n"
    )
    a = b"a\n"
    obj = cache_path_for(proj / ".dvc" / "cache", _bytes_md5(a))
    obj.parent.mkdir(parents=True, exist_ok=True)
    obj.write_bytes(a)
    out = {"path": "data/a.csv", "hash": "md5", "md5": _bytes_md5(a), "size": 2}
    (proj / "dvc.lock").write_text(yaml.safe_dump(
        {"schema": "2.0", "stages": {"fan@a": {"cmd": "make a", "outs": [out]}}}, sort_keys=False))
    _commit_all(proj, "pipeline")
    monkeypatch.chdir(proj)

    def dvc_push(cwd, targets):
        put = s3.put_object(Bucket=bucket, Key="lab/p/data/a.csv", Body=a)
        pinned = {**out, "cloud": {"storage": {"etag": put["ETag"].strip('"'), "version_id": put["VersionId"]}}}
        (proj / "dvc.lock").write_text(yaml.safe_dump(
            {"schema": "2.0", "stages": {"fan@a": {"cmd": "make a", "outs": [pinned]}}}, sort_keys=False))

    dvc.on_push = dvc_push
    dvc.stage_names_by_cwd[proj] = ["fan@a"]  # dvc expands the foreach
    assert cli.main(["data", "push", target]) == 0, _err(capsys)
    assert "✓ 1 file(s) verified" in _err(capsys)
    committed = yaml.safe_load(_git(["show", "HEAD:dvc.lock"], cwd=proj))
    assert "storage" in committed["stages"]["fan@a"]["outs"][0]["cloud"]


def test_check_an_unwritable_memo_costs_heads_not_the_push(moto_push, tmp_path, monkeypatch) -> None:
    from mintd._push_verify import prepare

    _, s3, _ = moto_push
    proj = _moto_producer(tmp_path, s3)
    (tmp_path / "not-a-dir").write_text("")
    prepared = prepare(proj, remote_arg=None, selection=None, aws_profile=None,
                       memo_path=tmp_path / "not-a-dir" / "proven-versions.sqlite")
    try:
        assert prepared.memo is None
    finally:
        prepared.close()


def test_check_a_nested_dvc_project_is_not_in_scope(moto_push, tmp_path) -> None:
    """DVC skips a folder with its own .dvc/; so does the check, rather than
    refusing the push over a pointer the root project never pushes."""
    from mintd._push_verify import prepare

    _, s3, _ = moto_push
    proj = _moto_producer(tmp_path, s3)
    (proj / "sub" / ".dvc").mkdir(parents=True)
    (proj / "sub" / "data").mkdir()
    (proj / "sub" / "data" / "y.csv.dvc").write_text(yaml.safe_dump(
        {"outs": [{"md5": "f" * 32, "size": 1, "hash": "md5", "path": "y.csv"}]}))
    prepared = prepare(proj, remote_arg=None, selection=None, aws_profile=None)
    try:
        assert prepared.dvc_files == ["data/x.csv.dvc"]
    finally:
        prepared.close()


def test_check_a_config_local_naming_only_another_remote_keeps_the_default(tmp_path: Path) -> None:
    """`dvc remote add --local scratch ...` leaves `.dvc/config`'s
    `core.remote` the default; DVC still pushes there, so mintd checks there."""
    from mintd._dvc_state import default_remote_name

    stage_dvc_project(tmp_path)
    (tmp_path / ".dvc" / "config.local").write_text("['remote \"scratch\"']\n    url = /tmp/scratch\n")
    assert default_remote_name(tmp_path) == "storage"


def test_check_a_first_push_of_new_data_is_not_reported_as_a_repair(moto_push, tmp_path, monkeypatch, capsys) -> None:
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)  # never pushed: no ID, nothing at the key
    monkeypatch.chdir(proj)
    dvc.on_push = _dvc_uploads(s3, bucket, proj)
    assert cli.main(["data", "push"]) == 0
    err = _err(capsys)
    assert "re-pinned" not in err and "re-uploading" not in err and "✓ 1 file(s) verified" in err


def test_check_a_target_push_targets_cant_resolve_checks_every_out(moto_push, tmp_path, monkeypatch, capsys) -> None:
    """`dvc.yaml` is a target DVC takes and mintd can't map to outs, so the
    check covers everything rather than nothing."""
    dvc, s3, bucket = moto_push
    proj = _moto_pipeline(tmp_path, s3, bucket)
    monkeypatch.chdir(proj)
    upload_x = _dvc_uploads(s3, bucket, proj)

    def dvc_push_everything(cwd, targets):
        upload_x(cwd, targets)
        lock = yaml.safe_load((proj / "dvc.lock").read_text())
        put = s3.put_object(Bucket=bucket, Key="lab/p/data/a.csv", Body=b"a\n")
        lock["stages"]["a"]["outs"][0]["cloud"] = {
            "storage": {"etag": put["ETag"].strip('"'), "version_id": put["VersionId"]}}
        (proj / "dvc.lock").write_text(yaml.safe_dump(lock, sort_keys=False))

    dvc.on_push = dvc_push_everything
    assert cli.main(["data", "push", "dvc.yaml"]) == 0, _err(capsys)
    committed = yaml.safe_load(_git(["show", "HEAD:dvc.lock"], cwd=proj))
    assert "storage" in committed["stages"]["a"]["outs"][0]["cloud"]


def _multipart_head(size: int):
    """A HeadObject handler: version `v-mp` is a multipart object of `size`
    bytes, so only its size can be checked without the file."""
    from botocore.awsrequest import AWSResponse

    class _Empty:
        def stream(self, **_):
            yield b""

        def read(self, *_):
            return b""

    def handler(request, **_):
        if "versionId=v-mp" in request.url:
            return AWSResponse(request.url, 200, {"ETag": '"' + "e" * 32 + '-2"', "Content-Length": str(size),
                                                  "x-amz-version-id": "v-mp"}, _Empty())
        return None

    return handler


def test_check_a_pin_the_push_set_cant_pass_on_size_alone(moto_push, tmp_path, monkeypatch, capsys) -> None:
    """The multipart size-only allowance is for pins this command didn't set.
    A legacy folder file missing from the cache is skipped by DVC's upload,
    which then pins whatever is at the key: here a multipart version of the
    right size that nothing can prove. That fails the check."""
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    b_md5 = _bytes_md5(b"b-data\n")  # never cached
    tree = ensure_dir_manifest(proj / ".dvc" / "cache", [DvcFileEntry(b_md5, "b.csv")])
    write_pointer(proj, "data/final", is_dir=True, md5=tree.removesuffix(".dir"), version_id=None)
    _commit_all(proj, "legacy folder")
    monkeypatch.chdir(proj)
    upload_x = _dvc_uploads(s3, bucket, proj)

    def dvc_pins_what_is_at_the_key(cwd, targets):
        upload_x(cwd, targets)
        (proj / "data" / "final.dvc").write_text(yaml.safe_dump({"outs": [{"path": "final", "hash": "md5", "files": [
            {"relpath": "b.csv", "md5": b_md5, "size": 7,
             "cloud": {"storage": {"etag": "e" * 32 + "-2", "version_id": "v-mp"}}}]}]}, sort_keys=False))

    dvc.on_push = dvc_pins_what_is_at_the_key
    s3.meta.events.register_first("before-send.s3.HeadObject", _multipart_head(7))
    assert cli.main(["data", "push", "--no-commit"]) == 1
    err = _err(capsys)
    assert "can't be proven" in err and "data/final/b.csv" in err and "✓" not in err
    assert "not in this push: data/final/b.csv" not in err  # it was: the folder's files keep their identity


@pytest.mark.parametrize("committed", [True, False], ids=["already-committed", "new-to-the-commit"])
def test_check_a_size_only_pin_passes_only_where_the_commit_leaves_it_unchanged(
    moto_push, tmp_path, monkeypatch, capsys, committed,
) -> None:
    """A multipart pin whose file isn't cached can only be checked by size. If
    the last commit already holds it, it passes: committing can't make it
    worse. If the commit would add it (an ID copied in by hand or from another
    branch), it must prove its bytes, so the push fails and commits nothing."""
    _, s3, _ = moto_push
    data = b"x-data\n"
    proj = _moto_producer(tmp_path, s3, data=data, cache=False)
    _x_pointer(proj, data, {"storage": {"etag": "e" * 32 + "-2", "version_id": "v-mp"}})
    if committed:
        _commit_all(proj, "pin")
    head = _head(proj)
    s3.meta.events.register_first("before-send.s3.HeadObject", _multipart_head(len(data)))
    monkeypatch.chdir(proj)
    code = cli.main(["data", "push"])
    err = _err(capsys)
    if committed:
        assert code == 0, err
        assert "✓" in err
    else:
        assert code == 1
        assert "can't be proven" in err and "data/x.csv" in err and "✓" not in err
        assert _head(proj) == head


def test_check_a_rewritten_folder_stays_in_the_check_when_the_push_restores_heads_pointer(
    moto_push, tmp_path, monkeypatch, capsys,
) -> None:
    """HEAD pins a folder whose b.csv version holds other bytes, and b.csv
    isn't cached. `dvc commit -f` turns the folder into the `.dir` form; the
    repair re-attaches a.csv and leaves b.csv for upload. DVC skips the
    uncached file and pins what is at its key again, so the pointer ends up
    equal to HEAD's. The folder's files are still checked, and b.csv fails."""
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    a, b = b"a-data\n", b"b-data\n"
    va = s3.put_object(Bucket=bucket, Key="lab/p/data/final/a.csv", Body=a)
    vb = s3.put_object(Bucket=bucket, Key="lab/p/data/final/b.csv", Body=b"other bytes")
    obj = cache_path_for(proj / ".dvc" / "cache", _bytes_md5(a))
    obj.parent.mkdir(parents=True, exist_ok=True)
    obj.write_bytes(a)
    tree = ensure_dir_manifest(proj / ".dvc" / "cache", [DvcFileEntry(_bytes_md5(a), "a.csv"), DvcFileEntry(_bytes_md5(b), "b.csv")])
    (proj / "data" / "final.dvc").write_text(yaml.safe_dump({"outs": [{"path": "final", "hash": "md5", "files": [
        {"relpath": "a.csv", "md5": _bytes_md5(a), "size": len(a),
         "cloud": {"storage": {"etag": va["ETag"].strip('"'), "version_id": va["VersionId"]}}},
        {"relpath": "b.csv", "md5": _bytes_md5(b), "size": len(b),
         "cloud": {"storage": {"etag": vb["ETag"].strip('"'), "version_id": vb["VersionId"]}}},
    ]}]}, sort_keys=False))
    _commit_all(proj, "folder")
    write_pointer(proj, "data/final", is_dir=True, md5=tree.removesuffix(".dir"), version_id=None)  # dvc commit -f
    monkeypatch.chdir(proj)
    upload_x = _dvc_uploads(s3, bucket, proj)

    def dvc_skips_b_and_repins_the_key(cwd, targets):
        upload_x(cwd, targets)
        (proj / "data" / "final.dvc").write_text(_git(["show", "HEAD:data/final.dvc"], cwd=proj))

    dvc.on_push = dvc_skips_b_and_repins_the_key
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "data/final/b.csv" in err and "✓" not in err


def test_check_an_untouched_pin_holding_other_bytes_fails(moto_push, tmp_path, monkeypatch, capsys) -> None:
    """S3 didn't answer for the pin before the push, so repair left it; the
    check after the push finds it holds other bytes."""
    from botocore.awsrequest import AWSResponse

    dvc, s3, bucket = moto_push
    bad = s3.put_object(Bucket=bucket, Key=KEY, Body=b"other bytes")["VersionId"]
    proj = _moto_producer(tmp_path, s3, cloud={"storage": {"etag": _bytes_md5(b"x-data\n"), "version_id": bad}})
    monkeypatch.chdir(proj)
    first = {"done": False}

    class _Empty:
        def stream(self, **_):
            yield b""

        def read(self, *_):
            return b""

    def no_answer_once(request, **_):
        if not first["done"] and "versionId=" in request.url:
            first["done"] = True
            # 409: unmapped, so inconclusive (botocore re-sends a HEAD's 400 as a region redirect).
            return AWSResponse(request.url, 409, {}, _Empty())
        return None

    s3.meta.events.register_first("before-send.s3.HeadObject", no_answer_once)
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "the pinned version holds other bytes: data/x.csv" in err and "✓" not in err


def test_check_an_endpoint_override_in_config_local_is_not_committed(moto_push, tmp_path, monkeypatch, capsys) -> None:
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    head = _head(proj)
    (proj / ".dvc" / "config.local").write_text("['remote \"storage\"']\n    endpointurl = https://elsewhere\n")
    monkeypatch.chdir(proj)
    dvc.on_push = _dvc_uploads(s3, bucket, proj)
    assert cli.main(["data", "push"]) == 0  # uploaded and verified; the commit is left to the user
    err = _err(capsys)
    assert "config.local overrides storage's endpointurl" in err and "✓" not in err
    assert _head(proj) == head


class _NoCredentialsS3:
    def head_object(self, **_kw):
        from botocore.exceptions import NoCredentialsError

        raise NoCredentialsError()


def test_check_without_aws_credentials_exits_1_with_a_hint(push_clients, tmp_path, monkeypatch, capsys) -> None:
    proj = _producer(tmp_path)
    monkeypatch.chdir(proj)
    monkeypatch.setattr("mintd._push_verify._create_s3_client", lambda cfg, profile, **_: _NoCredentialsS3())
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "no AWS credentials were found" in err and "mintd config validate" in err
    assert push_clients.push_calls == []


@pytest.mark.parametrize("target", ["a", "dvc.yaml:a"])
def test_check_a_stage_target_is_repaired_and_keeps_its_new_pins(
    moto_push, tmp_path, monkeypatch, capsys, target: str,
) -> None:
    dvc, s3, bucket = moto_push
    proj = _moto_pipeline(tmp_path, s3, bucket)
    monkeypatch.chdir(proj)

    def dvc_push_of_a(cwd, targets):
        assert targets == ["dvc.yaml:a"]
        lock = yaml.safe_load((proj / "dvc.lock").read_text())
        put = s3.put_object(Bucket=bucket, Key="lab/p/data/a.csv", Body=b"a\n")
        lock["stages"]["a"]["outs"][0]["cloud"] = {"storage": {"etag": put["ETag"].strip('"'), "version_id": put["VersionId"]}}
        (proj / "dvc.lock").write_text(yaml.safe_dump(lock, sort_keys=False))

    dvc.on_push = dvc_push_of_a
    assert cli.main(["data", "push", target]) == 0, _err(capsys)
    assert "✓ 1 file(s) verified" in _err(capsys)
    lock = yaml.safe_load((proj / "dvc.lock").read_text())
    assert "storage" in lock["stages"]["a"]["outs"][0]["cloud"]


def test_check_a_folder_pointer_listing_no_files_fails(moto_push, tmp_path, monkeypatch, capsys) -> None:
    dvc, s3, bucket = moto_push
    v = s3.put_object(Bucket=bucket, Key=KEY, Body=b"x-data\n")
    proj = _moto_producer(tmp_path, s3, cloud={"storage": {"etag": v["ETag"].strip('"'), "version_id": v["VersionId"]}})
    (proj / "data" / "raw").mkdir()
    (proj / "data" / "raw" / "r.csv").write_text("r\n")
    (proj / "data" / "raw.dvc").write_text(yaml.safe_dump({"outs": [{"path": "raw", "hash": "md5", "files": []}]}))
    _commit_all(proj, "a folder pointer emptied by a raw dvc push")
    monkeypatch.chdir(proj)
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "data/raw.dvc lists 0 file(s) of data/raw/, but the folder on disk holds 1" in err and "✓" not in err


def test_check_a_reupload_dvc_drops_from_its_pointer_fails(moto_push, tmp_path, monkeypatch, capsys) -> None:
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    files = []
    for name in ("a.csv", "b.csv"):
        data = name.encode()
        obj = cache_path_for(proj / ".dvc" / "cache", _bytes_md5(data))
        obj.parent.mkdir(parents=True, exist_ok=True)
        obj.write_bytes(data)
        files.append({"relpath": name, "md5": _bytes_md5(data), "size": len(data),
                      "cloud": {"storage": {"etag": "x", "version_id": "gone"}}})
    (proj / "data" / "d.dvc").write_text(yaml.safe_dump({"outs": [{"path": "d", "hash": "md5", "files": files}]}, sort_keys=False))
    _commit_all(proj, "folder")
    monkeypatch.chdir(proj)
    s3.put_object(Bucket=bucket, Key=KEY, Body=b"x-data\n")  # x.csv itself is fine

    def dvc_keeps_only_a(cwd, targets):
        put = s3.put_object(Bucket=bucket, Key="lab/p/data/d/a.csv", Body=b"a.csv")
        doc = yaml.safe_load((proj / "data" / "d.dvc").read_text())
        doc["outs"][0]["files"] = [dict(doc["outs"][0]["files"][0],
                                        cloud={"storage": {"etag": put["ETag"].strip('"'), "version_id": put["VersionId"]}})]
        (proj / "data" / "d.dvc").write_text(yaml.safe_dump(doc, sort_keys=False))

    dvc.on_push = dvc_keeps_only_a
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "dropped them from their pointer: data/d/b.csv" in err and "✓" not in err


def test_check_takes_the_default_remote_named_in_another_case_as_dvc_does(
    moto_push, tmp_path, monkeypatch, capsys,
) -> None:
    """dvc looks remote names up lowercased, so `--remote Storage` names the default remote
    `storage`, and dvc pins under that name. Mutations that must redden this: compare the names
    as given, in the check or in the commit gate."""
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    before = _head(proj)
    monkeypatch.chdir(proj)
    dvc.on_push = _dvc_uploads(s3, bucket, proj)
    assert cli.main(["data", "push", "--remote", "Storage"]) == 0, _err(capsys)
    assert dvc.push_calls
    assert _head(proj) != before and _head(tmp_path / "origin.git", "main") == _head(proj)


@pytest.mark.parametrize("own", [
    "backup",
    pytest.param("Storage", id="the-default-in-another-case"),  # dvc pins it as `cloud.Storage`
])
def test_check_refuses_outs_with_their_own_remote(moto_push, tmp_path, monkeypatch, capsys, own) -> None:
    """An out's own `remote:` is refused, even the default's name in another case: dvc reads
    that remote's config lowercased but records the out's pins under the name as written, where
    the check can't find them. Mutation that must redden the second case: compare it lowercased."""
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    doc = yaml.safe_load((proj / "data" / "x.csv.dvc").read_text())
    doc["outs"][0]["remote"] = own
    (proj / "data" / "x.csv.dvc").write_text(yaml.safe_dump(doc, sort_keys=False))
    monkeypatch.chdir(proj)
    assert cli.main(["data", "push"]) == 1
    assert "outputs with their own remote aren't supported" in _err(capsys)
    assert dvc.push_calls == []


def test_check_a_commit_hook_that_stages_dvc_config_keeps_the_commit_local(
    moto_push, tmp_path, monkeypatch, capsys,
) -> None:
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    hook = proj / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nprintf '# hook\\n' >> .dvc/config && git add .dvc/config\n")
    hook.chmod(0o755)
    monkeypatch.chdir(proj)
    dvc.on_push = _dvc_uploads(s3, bucket, proj)
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "doesn't hold exactly the checked pointer files: .dvc/config" in err
    assert _head(tmp_path / "origin.git", "main") != _head(proj)


def test_check_a_proof_is_bound_to_its_file_not_its_place_in_the_pointer(moto_push, tmp_path, monkeypatch, capsys) -> None:
    """a.csv and b.csv are proven before the push. DVC rewrites the folder's
    list so the first entry is b.csv carrying a.csv's version: the proof of
    a.csv must not pass b.csv."""
    dvc, s3, bucket = moto_push
    proj = _moto_producer(tmp_path, s3)
    s3.put_object(Bucket=bucket, Key=KEY, Body=b"x-data\n")
    files = []
    for name in ("a.csv", "b.csv"):
        put = s3.put_object(Bucket=bucket, Key=f"lab/p/data/d/{name}", Body=name.encode())
        files.append({"relpath": name, "md5": _bytes_md5(name.encode()), "size": len(name),
                      "cloud": {"storage": {"etag": put["ETag"].strip('"'), "version_id": put["VersionId"]}}})
    (proj / "data" / "d.dvc").write_text(yaml.safe_dump({"outs": [{"path": "d", "hash": "md5", "files": files}]}, sort_keys=False))
    _commit_all(proj, "folder")
    monkeypatch.chdir(proj)

    def dvc_rewrites_the_list(cwd, targets):
        doc = yaml.safe_load((proj / "data" / "d.dvc").read_text())
        a, b = doc["outs"][0]["files"]
        doc["outs"][0]["files"] = [dict(b, cloud=a["cloud"]), a]
        (proj / "data" / "d.dvc").write_text(yaml.safe_dump(doc, sort_keys=False))

    dvc.on_push = dvc_rewrites_the_list
    assert cli.main(["data", "push"]) == 1
    err = _err(capsys)
    assert "data/d/b.csv" in err and "✓" not in err
