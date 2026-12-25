"""Story 18: A colleague without mintd fetches my data with plain DVC.

- Given: a product whose newest release `mintd data push` made: a changed and a
  new file in a tracked folder, a file tracked on its own, and a pipeline
  output. S3 has since got a newer version of one file, which git doesn't pin.
  And a colleague with git, dvc and a key to the bucket, and no mintd.
- When: they `git clone` the product and run `dvc pull`; or, in a dvc repo of
  their own, they run `dvc import <the product's git URL> data/final`.
- Then: they have the release's files.
- Pass:
  - pull lands every file with the md5 git records, and leaves the clone clean;
  - import lands every file of that folder with the md5 git records, downloads
    each once, and downloads nothing else;
  - pull downloads each file once (Target: today it is twice);
  - a second pull downloads nothing (Target: today it is every file again).
- Catches: a push whose pins only mintd can read.
- Mutations that turn it red: the push leaves its pins uncommitted (every
  case); mintd writes a pin's ETag in S3's quotes, which its own check accepts
  (pull, `mintd`); dvc reads each key's newest version (every case); dvc skips
  the hash of a file whose ETag matched (the Targets pass, so they fail as
  strict).

Pull and import each run twice, by who wrote the new files' pins:
- `dvc`: the push uploads the files through dvc, which pins what it uploaded.
- `mintd`: another S3 client has already put the bytes at their keys, so the
  push uploads nothing and writes their version IDs into the pointers itself.
  mintd writes no other pins: `cache push` and `share put` upload files, but
  git names none of them, so plain dvc never sees them.
"""

from __future__ import annotations

import collections
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from tests._harness import HarnessError
from tests._harness.expect import assert_landed_match_pointers, md5, s3_state
from tests._harness.git import _git
from tests._harness.mintd import TIMEOUT
from tests._harness.payload import publish_payload, publish_pipeline_payload
from tests._harness.s3 import BUCKET

STAGE = """stages:
  build:
    cmd: mkdir -p data/built && echo built > data/built/out.csv
    outs:
      - data/built
"""

#: What the release adds or changes, by path.
NEW = {
    "data/final/a.csv": b"alpha, revised\n",
    "data/final/d.csv": b"delta\n",
    "data/notes.csv": b"notes\n",
    "data/built/out.csv": b"built\n",
}


def _release(product, mintd, s3_server, *, pinned_by: str = "dvc") -> dict[str, bytes]:
    """Track `NEW` and publish it with `mintd data push`. Returns every file
    git then pins, by path. A failure here is never an AssertionError, which
    the xfail marks below would swallow."""
    producer = product.producer

    def put(path: str, body: bytes) -> None:
        s3_server.client.put_object(Bucket=BUCKET, Key=f"{product.prefix}/{path}", Body=body)

    publish_pipeline_payload(producer.work, producer.remote, STAGE, push=False)
    publish_payload(producer.work, producer.remote, {
        "data/final": {name: NEW[f"data/final/{name}"] for name in ("a.csv", "d.csv")},
        "data/notes.csv": NEW["data/notes.csv"],
    }, push=False)
    producer.add_output("data/built/")  # commits the pointers, dvc.yaml and dvc.lock
    if pinned_by == "mintd":
        for path, body in NEW.items():
            put(path, body)
        s3_server.puts.clear()
    run = mintd("data", "push", cwd=producer.work, json=False)
    uploaded = set(s3_state(s3_server, product.prefix).puts)
    if run.returncode or uploaded != (set(NEW) if pinned_by == "dvc" else set()):
        raise HarnessError(f"mintd data push exited {run.returncode} and uploaded {sorted(uploaded)}: {run.stderr}")
    put("data/final/a.csv", b"a later version\n")
    return {**product.published(), **NEW}


@pytest.fixture
def plain_dvc(mintd, tmp_path: Path) -> Callable[..., subprocess.CompletedProcess[str]]:
    """`dvc <args>` as someone without mintd runs it: the dvc installed beside
    the mintd under test, with a HOME, dvc config and dvc site cache of its own
    and no mintd setting."""
    home = tmp_path / "colleague"
    home.mkdir()
    env = {k: v.replace(mintd.env["HOME"], str(home)) for k, v in mintd.env.items() if not k.startswith("MINTD_")}

    def run(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(mintd.bin.parent / "dvc"), *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=TIMEOUT)

    return run


def _clone(product, tmp_path: Path) -> Path:
    clone = tmp_path / "clone"
    _git(["clone", "-q", product.producer.url, str(clone)])
    return clone


@pytest.mark.parametrize("pinned_by", ["dvc", "mintd"])
def test_plain_dvc_pull_lands_every_file(product, mintd, plain_dvc, s3_server, tmp_path, pinned_by) -> None:
    release = _release(product, mintd, s3_server, pinned_by=pinned_by)
    clone = _clone(product, tmp_path)

    run = plain_dvc("pull", cwd=clone)

    assert run.returncode == 0, run.stderr
    assert assert_landed_match_pointers(clone) == {path: md5(body) for path, body in release.items()}
    assert _git(["status", "--porcelain"], cwd=clone) == "", "the pointers are as git has them"
    downloads = s3_state(s3_server, product.prefix).gets
    assert set(downloads) == set(release) and max(downloads.values()) <= 2, downloads  # once is the Target below


@pytest.mark.parametrize("pinned_by", ["dvc", "mintd"])
def test_plain_dvc_import_lands_one_folder(product, mintd, plain_dvc, s3_server, tmp_path, pinned_by) -> None:
    release = _release(product, mintd, s3_server, pinned_by=pinned_by)
    folder = {path: md5(body) for path, body in release.items() if path.startswith("data/final/")}
    project = tmp_path / "project"
    _git(["init", "-q", str(project)])
    plain_dvc("init", "-q", cwd=project).check_returncode()

    run = plain_dvc("import", product.producer.url, "data/final", cwd=project)

    assert run.returncode == 0, run.stderr
    assert assert_landed_match_pointers(project) == {path.removeprefix("data/"): h for path, h in folder.items()}
    assert s3_state(s3_server, product.prefix).gets == collections.Counter(list(folder)), "each once, nothing else"


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="plain dvc pull downloads every file twice")
def test_plain_dvc_pull_downloads_each_file_once(product, mintd, plain_dvc, s3_server, tmp_path) -> None:
    """dvc downloads each file to hash it, though its ETag already matched the
    pin (`dvc_data.index.save.md5`), then again to keep it."""
    release = _release(product, mintd, s3_server)
    clone = _clone(product, tmp_path)

    plain_dvc("pull", cwd=clone).check_returncode()

    assert s3_state(s3_server, product.prefix).gets == collections.Counter(list(release))


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="a second plain dvc pull says 'Everything is up to date.' and downloads every file again")
def test_a_second_plain_dvc_pull_downloads_nothing(product, mintd, plain_dvc, s3_server, tmp_path) -> None:
    _release(product, mintd, s3_server)
    clone = _clone(product, tmp_path)
    plain_dvc("pull", cwd=clone).check_returncode()
    first = s3_state(s3_server, product.prefix).gets

    plain_dvc("pull", cwd=clone).check_returncode()

    assert s3_state(s3_server, product.prefix).gets == first
