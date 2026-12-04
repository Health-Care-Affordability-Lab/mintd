"""Story 7: The last release can read what the new one writes.

- Given: the candidate build and the last release, built from its tag with that
  tag's own locked dependencies: `MINTD_OLD_RELEASE` (a tag) when set, else the
  newest `vX.Y.Z` tag below the candidate's version.
- When: the candidate takes the lab's config (`config setup --from`), runs
  `init` at a terminal, `data add` and `data push` on a scratch product, and
  rebuilds its catalog entry (`registry rebuild`); then the old release runs
  `check` in the product, `data import` and `data clone` of it, and
  `config show` on the config the candidate wrote.
- Then: everything still works for someone who hasn't upgraded.
- Pass: each read exits 0, with `--json` and once without, with no "too old",
  unknown-key or traceback text; the imported and cloned bytes are the
  product's.
- Catches: a new format that breaks everyone still on the last release. Of
  these reads, only `check` in the product compares `schema_version`: an old
  release imports and clones a product of a newer schema without a word.
- A config key the candidate knows and the old release doesn't: every release
  before the one that ignores such a key refuses the whole file, so that case
  is an expected failure (strict) while the old release lacks that rule.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from packaging.version import Version

from tests._harness.expect import assert_landed_match_pointers, md5
from tests._harness.git import _git
from tests._harness.mintd import REPO, Mintd, build_mintd
from tests._harness.producer import register
from tests._harness.s3 import BUCKET, S3Server

NAME = "story7"
FILES = {"a.csv": b"alpha\n", "b.csv": b"beta\n"}
#: What an old release prints when it can't read what it was given. Not a warning that it ignored a config key
#: it doesn't know: reading on past one is what a release from then on does.
REFUSALS = ("too old", "unknown config key", "not permitted", "update mintd", "Traceback")

#: The commit on main that made mintd ignore a config key it doesn't know, with a warning, instead of refusing
#: the whole file (#203). An old release from the first tag that holds it on is expected to read such a file.
UNKNOWN_KEY_RULE: str | None = "2219725944b9b7861294f9ff451cf791ad9c7cae"


def _version(bin: Path, home: Path) -> str:
    out = subprocess.run([str(bin), "--version"], capture_output=True, text=True, check=True,
                         env={"PATH": os.environ["PATH"], "HOME": str(home), "MINTD_NO_UPDATE_CHECK": "1"})
    return out.stdout.split()[-1]


def _last_release_below(version: str) -> str:
    """The newest `vX.Y.Z` tag below `version`. Never a skip when there is none: the release gate would pass
    without the check."""
    tags = [t for t in _git(["tag", "--list", "v*"], cwd=REPO, host=True).split() if re.fullmatch(r"v\d+\.\d+\.\d+", t)]
    below = [t for t in tags if Version(t[1:]) < Version(version)]
    if not below:
        pytest.fail(f"no release tag vX.Y.Z below mintd {version} in this checkout: "
                    "check it out with its tags (fetch-depth: 0), or set MINTD_OLD_RELEASE")
    return max(below, key=lambda t: Version(t[1:]))


def _has(tag: str, commit: str | None) -> bool:
    """Whether release `tag` holds `commit`. Only git's 0 and 1 are answers: anything else (128 for a commit
    this checkout doesn't have) fails the story, never reads as "lacks it"."""
    if commit is None:
        return False
    rc = subprocess.run(["git", "merge-base", "--is-ancestor", commit, tag], cwd=REPO, capture_output=True).returncode
    if rc not in (0, 1):
        pytest.fail(f"git can't tell whether {tag} holds {commit} (exit {rc}): check out the full history")
    return rc == 0


@pytest.fixture(scope="session")
def old_release(mintd_bin: Path, tmp_path_factory: pytest.TempPathFactory) -> tuple[str, Path]:
    """`(tag, its mintd)`."""
    tag = os.environ.get("MINTD_OLD_RELEASE") or _last_release_below(
        _version(mintd_bin, tmp_path_factory.mktemp("version-home")))
    return tag, build_mintd(tag, tmp_path_factory.mktemp("old-mintd"))


@pytest.fixture
def old_mintd(mintd: Mintd, old_release: tuple[str, Path]) -> Mintd:
    """The old release, with the candidate's HOME, config and keys, and its own dvc first on PATH."""
    bin = old_release[1]
    return dataclasses.replace(mintd, bin=bin, env={**mintd.env, "PATH": f"{bin.parent}{os.pathsep}{os.environ['PATH']}"})


def _ok(run: subprocess.CompletedProcess[str]) -> None:
    assert run.returncode == 0, f"exit {run.returncode}\n{run.stdout}\n{run.stderr}"
    found = [w for w in REFUSALS if w.lower() in (run.stdout + run.stderr).lower()]
    assert not found, f"{found} in\n{run.stdout}\n{run.stderr}"


def _landed(folder: Path) -> dict[str, str]:
    return {p.name: md5(p.read_bytes()) for p in folder.iterdir() if p.is_file() and p.name != ".gitignore"}


@pytest.fixture
def written(mintd: Mintd, s3_server: S3Server, remote_registry_empty: Path, tmp_path: Path) -> Path:
    """The candidate's scratch product, pushed and in the catalog. Returns its work clone."""
    lab = tmp_path / "lab.yaml"
    lab.write_text(yaml.safe_dump({
        "registry_url": str(remote_registry_empty), "cache_dir": str(tmp_path / "mintd-cache"),
        "storage_bucket_prefix": BUCKET, "storage_endpoint": s3_server.endpoint,
        "organization": "Story Lab", "author": "Ann Example",
    }), encoding="utf-8")
    _ok(mintd("config", "setup", "--from", str(lab), cwd=tmp_path))
    _ok(mintd.run_tty("init", "data", NAME, "--lang", "python", cwd=tmp_path, answers="1\n"))  # 1: labonly
    work = tmp_path / f"data_{NAME}"
    bare = tmp_path / f"{NAME}.git"
    _git(["init", "--bare", "-b", "main", str(bare)])
    meta = json.loads((work / "metadata.json").read_text(encoding="utf-8"))
    meta["repository"]["github_url"] = str(bare)  # what init asks the user to fill in, and the primary, by hand
    meta["data_products"] = {
        "primary": "data/final/", "outputs": [{"path": "data/final/", "description": "The data", "primary": True}],
    }
    (work / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    # The pipeline's run, as `dvc repro` leaves it. Its scripts need pandas, which a mintd built without extras
    # lacks, so its outputs are written here and dvc records them; the raw data goes in by `data add`.
    run = {"data/raw/r.csv": b"raw\n", "data/intermediate/i.csv": b"mid\n", "schemas/v1/schema.json": b"{}\n",
           **{f"data/final/{name}": body for name, body in FILES.items()}}
    for rel, body in run.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_bytes(body)
    _ok(mintd("data", "add", "data/raw", cwd=work))
    subprocess.run(["dvc", "commit", "-f", "-q"], cwd=work, env=mintd.env, check=True)
    _git(["add", "-A"], cwd=work)
    _git(["commit", "-q", "-m", "the data"], cwd=work)
    _git(["remote", "add", "origin", str(bare)], cwd=work)
    _git(["push", "-q", "-u", "origin", "main"], cwd=work)
    _ok(mintd("data", "push", cwd=work))
    # An approved registration PR merges the entry; the candidate's rebuild rewrites it from the product.
    registry = tmp_path / "registry-work"
    register(remote_registry_empty, json.loads((work / "metadata.json").read_text(encoding="utf-8")), registry)
    _ok(mintd("registry", "rebuild", "--registry", str(registry), cwd=registry))
    _git(["add", "-A"], cwd=registry)
    _git(["commit", "-q", "-m", "rebuild"], cwd=registry)
    _git(["push", "-q", "origin", "main"], cwd=registry)
    return work


def test_the_last_release_reads_what_the_candidate_writes(written, old_mintd, fresh_project, tmp_path) -> None:
    """Mutations: the candidate writes `schema_version` "2.1" (the old `check`
    in the product goes red; its import and clone read on); the candidate's
    `Config` gains a field with a default, which `config setup --from` writes
    (red on an old release that refuses a config key it doesn't know)."""
    expected = {name: md5(body) for name, body in FILES.items()}
    for json_mode in (True, False):
        _ok(old_mintd("check", cwd=written, json=json_mode))

        project = fresh_project(f"consumer-{json_mode}")
        _ok(old_mintd("data", "import", NAME, cwd=project, json=json_mode))
        landed = assert_landed_match_pointers(project)
        assert {Path(path).name: digest for path, digest in landed.items()} == expected, "the product's bytes"

        dest = tmp_path / f"clone-{json_mode}"
        _ok(old_mintd("data", "clone", NAME, "--dest", str(dest), cwd=tmp_path, json=json_mode))
        assert _landed(dest / "data" / "final") == expected, "the product's bytes"

        _ok(old_mintd("config", "show", cwd=tmp_path, json=json_mode))


@pytest.mark.parametrize("how", ["config show", "config setup --from"])
def test_the_last_release_reads_a_config_key_only_a_newer_mintd_knows(
    how, old_mintd, old_release, tmp_path, request,
) -> None:
    """The day a mintd adds a config key, the release before it still reads the
    file, with one warning naming the key. Expected to fail while the old
    release predates that rule."""
    tag = old_release[0]
    if not _has(tag, UNKNOWN_KEY_RULE):
        request.applymarker(pytest.mark.xfail(strict=True, reason=f"{tag} refuses a config key it doesn't know"))
    text = "organization: Story Lab\nzz_newer_setting: 1\n"
    if how == "config show":
        old_mintd.config.write_text(text, encoding="utf-8")
        run = old_mintd("config", "show", cwd=tmp_path, json=False)
    else:
        (tmp_path / "lab.yaml").write_text(text, encoding="utf-8")
        run = old_mintd("config", "setup", "--from", str(tmp_path / "lab.yaml"), cwd=tmp_path, json=False)
    assert run.returncode == 0, run.stderr
    assert run.stderr.count("zz_newer_setting") == 1, run.stderr
