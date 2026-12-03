"""Story 16: A pull leaves a folder as it is when dvc can't check it out.

- Given: a folder output on disk, recorded by a folder hash (`….dir`) whose
  list is neither in this computer's cache nor on the remote. dvc 3.67.1's
  checkout then reads the folder as empty and deletes each file in it whose
  bytes the cache holds; on a remote that isn't version-aware it also removes
  the folder.
- Cases, each on the remote it names:
  - a (version-aware): A runs stage `build` again and commits `dvc.lock`
    without a push. B, who pulled the first run, runs `mintd data pull`.
  - b (version-aware): the same, and B runs `mintd data pull build`.
  - c (version-aware): `data/d` pushed, its pointer deleted and added again
    with new files, and the new list gone from the cache. `mintd data pull data/d`.
  - d (not version-aware): A's new `data/d` committed without a push. B, who
    pulled the first version, runs `mintd data pull data/d/one.csv`.
  - e (not version-aware): `data/d` pushed and its list gone from the cache;
    the remote's keys in `.dvc/config.local` and none in the environment.
    `mintd data pull`.
  - f (version-aware): as a, for a `foreach` group `fan` whose members write
    `data/fan_a` and `data/fan_b`. B runs `mintd data pull fan`,
    `mintd data pull dvc.yaml:fan` or `mintd data pull dvc.yaml`.
- Pass: in a to d and f the folders are byte for byte as they were, the exit
  is 1, and the error names the folders and how to record them again for
  their kind of output. In e the list is fetched first, and the pull lands
  and exits 0.
- Catches: a pull that deletes a teammate's files (a, d, f) or the user's
  own (c), and one that empties a folder, exits 0 and says nothing (b, f).
- Mutations: drop the guard in `_pull_isolating_failures` -> a to d and f
  red; decide on the cache alone, without `dvc fetch` -> e red.
"""

from __future__ import annotations

import dataclasses
import os
import stat
import sys
from pathlib import Path

import pytest
import yaml

from tests._harness.git import _git
from tests._harness.payload import publish_payload, publish_pipeline_payload
from tests._harness.producer import LocalProducer, build_local_producer
from tests._harness.s3 import BUCKET

COPY = "import pathlib, shutil; p = pathlib.Path('data/s'); p.mkdir(parents=True, exist_ok=True); shutil.copy('src.txt', p / 'out.csv')"
STAGE = yaml.safe_dump({"stages": {"build": {"cmd": f'"{sys.executable}" -c "{COPY}"', "deps": ["src.txt"], "outs": ["data/s"]}}})
FAN_COPY = COPY.replace("data/s", "data/fan_${item}")
FAN = yaml.safe_dump({"stages": {"fan": {"foreach": ["a", "b"], "do": {
    "cmd": f'"{sys.executable}" -c "{FAN_COPY}"', "deps": ["src.txt"], "outs": ["data/fan_${item}"]}}}})


def _producer(s3_server, tmp_path: Path, *, version_aware: bool) -> tuple[LocalProducer, dict[str, str]]:
    remote = {"url": f"s3://{BUCKET}/lab/{tmp_path.name}", "endpointurl": s3_server.endpoint,
              **({"version_aware": "true"} if version_aware else {})}
    return build_local_producer(tmp_path / "prod", remote=remote), remote


def _files(folder: Path) -> dict[str, bytes]:
    """Every file in ``folder`` and its bytes; ``{}`` once dvc removed the folder."""
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _commit(work: Path, message: str) -> None:
    _git(["add", "-A"], cwd=work)
    _git(["commit", "-qm", message], cwd=work)


def _share(work: Path) -> None:
    _git(["push", "-q", "origin", "HEAD:main"], cwd=work)


def _pushed(mintd, work: Path) -> None:
    run = mintd("data", "push", cwd=work)
    assert run.returncode == 0, run.stderr


def _teammate(mintd, producer: LocalProducer, tmp_path: Path) -> Path:
    b = tmp_path / "teammate"
    _git(["clone", "-q", str(producer.bare), str(b)])
    run = mintd("data", "pull", cwd=b)
    assert run.returncode == 0, run.stderr
    return b


def _folder_list(work: Path, pointer: str) -> Path:
    md5 = yaml.safe_load((work / pointer).read_text())["outs"][0]["md5"]
    return work / ".dvc" / "cache" / "files" / "md5" / md5[:2] / md5[2:]


def _drop(cached: Path) -> None:
    os.chmod(cached, stat.S_IWRITE)  # dvc leaves its cache read-only, and Windows won't delete a read-only file
    cached.unlink()


def _refused(run, target: str, folder: str, record_again: str) -> None:
    said = run.stdout + run.stderr
    assert run.returncode == 1, said
    assert f"cannot pull {target}: dvc pull would delete what's in {folder}:" in said
    assert record_again in said


@pytest.mark.parametrize("target", [None, "build"], ids=["a-pull-all", "b-the-stage"])
def test_a_stage_run_again_without_a_push_leaves_the_teammates_folder(target, mintd, s3_server, tmp_path) -> None:
    producer, remote = _producer(s3_server, tmp_path, version_aware=True)
    a = producer.work
    publish_pipeline_payload(a, remote, STAGE, seed={"src.txt": b"first run\n"}, push=False)
    _commit(a, "run build")
    _pushed(mintd, a)
    _share(a)
    b = _teammate(mintd, producer, tmp_path)
    before = _files(b / "data" / "s")
    publish_pipeline_payload(a, remote, STAGE, seed={"src.txt": b"second run\n"}, push=False)
    _commit(a, "run build again, not pushed")
    _share(a)
    _git(["pull", "-q", "--ff-only"], cwd=b)

    run = mintd("data", "pull", *([target] if target else []), cwd=b, json=False)

    assert _files(b / "data" / "s") == before == {"out.csv": b"first run\n"}
    _refused(run, target or "data/s", "data/s", "dvc commit dvc.yaml:build")


def test_c_a_pointer_written_afresh_whose_list_left_the_cache_keeps_its_folder(mintd, s3_server, tmp_path) -> None:
    producer, remote = _producer(s3_server, tmp_path, version_aware=True)
    a = producer.work
    publish_payload(a, remote, {"data/d": {"one.csv": b"first\n"}}, push=False)
    _commit(a, "track data/d")
    _pushed(mintd, a)
    (a / "data" / "d" / "one.csv").write_bytes(b"my new work\n")
    (a / "data" / "d" / "two.csv").write_bytes(b"second\n")
    (a / "data" / "d.dvc").unlink()
    assert mintd("data", "add", "data/d", cwd=a).returncode == 0
    _drop(_folder_list(a, "data/d.dvc"))
    before = _files(a / "data" / "d")

    run = mintd("data", "pull", "data/d", cwd=a, json=False)

    assert _files(a / "data" / "d") == before == {"one.csv": b"my new work\n", "two.csv": b"second\n"}
    _refused(run, "data/d", "data/d", "mintd data add data/d")


def test_d_a_teammates_folder_never_pushed_is_left_as_it_is(mintd, s3_server, tmp_path) -> None:
    producer, remote = _producer(s3_server, tmp_path, version_aware=False)
    a = producer.work
    publish_payload(a, remote, {"data/d": {"one.csv": b"first\n"}}, push=False)
    _commit(a, "track data/d")
    _pushed(mintd, a)
    _share(a)
    b = _teammate(mintd, producer, tmp_path)
    before = _files(b / "data" / "d")
    (a / "data" / "d" / "one.csv").write_bytes(b"A's new work\n")
    (a / "data" / "d" / "two.csv").write_bytes(b"second\n")
    assert mintd("data", "add", "data/d", cwd=a).returncode == 0
    _commit(a, "new data/d, not pushed")
    _share(a)
    _git(["pull", "-q", "--ff-only"], cwd=b)

    run = mintd("data", "pull", "data/d/one.csv", cwd=b, json=False)

    assert _files(b / "data" / "d") == before == {"one.csv": b"first\n"}
    _refused(run, "data/d/one.csv", "data/d", "mintd data add data/d")


def test_e_a_pull_without_fast_sync_fetches_the_list_before_it_decides(mintd, s3_server, tmp_path) -> None:
    producer, remote = _producer(s3_server, tmp_path, version_aware=False)
    a = producer.work
    publish_payload(a, remote, {"data/d": {"one.csv": b"first\n", "two.csv": b"second\n"}}, push=False)
    _commit(a, "track data/d")
    _pushed(mintd, a)
    folder_list = _folder_list(a, "data/d.dvc")
    _drop(folder_list)
    before = _files(a / "data" / "d")
    (a / ".dvc" / "config.local").write_text(
        "['remote \"storage\"']\n    access_key_id = test\n    secret_access_key = test\n")
    keyless = dataclasses.replace(mintd, env={
        k: v for k, v in mintd.env.items() if k not in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")})

    run = keyless("data", "pull", cwd=a, json=False)

    assert run.returncode == 0, run.stdout + run.stderr
    assert folder_list.is_file()
    assert _files(a / "data" / "d") == before


@pytest.mark.parametrize("target", ["fan", "dvc.yaml:fan", "dvc.yaml"])
def test_f_a_group_run_again_without_a_push_leaves_each_members_folder(target, mintd, s3_server, tmp_path) -> None:
    producer, remote = _producer(s3_server, tmp_path, version_aware=True)
    a = producer.work
    publish_pipeline_payload(a, remote, FAN, seed={"src.txt": b"first run\n"}, push=False)
    _commit(a, "run fan")
    _pushed(mintd, a)
    _share(a)
    b = _teammate(mintd, producer, tmp_path)
    before = {m: _files(b / "data" / f"fan_{m}") for m in "ab"}
    publish_pipeline_payload(a, remote, FAN, seed={"src.txt": b"second run\n"}, push=False)
    _commit(a, "run fan again, not pushed")
    _share(a)
    _git(["pull", "-q", "--ff-only"], cwd=b)

    run = mintd("data", "pull", target, cwd=b, json=False)

    assert {m: _files(b / "data" / f"fan_{m}") for m in "ab"} == before == {m: {"out.csv": b"first run\n"} for m in "ab"}
    _refused(run, target, "data/fan_a and data/fan_b", "dvc commit dvc.yaml:fan@a")
