"""Story 6B: A bump moves my import to the producer's newest version, or leaves it as it was (Holds).

- Given: a project with an import, and a producer that has released again.
- When: I run `mintd import <name> --bump`.
- Then: the import moves to the producer's newest commit and
  `check --upgrades` goes from behind to up to date.
- Pass:
  - the landed files are the producer's new bytes and match their pointer;
  - a newest commit that can deliver nothing leaves the old files and pointer
    byte-identical, exits non-zero with one error line that names the
    producer's side of it, and prints no ✓;
  - an import made at a branch (`--rev fix-ages` or `--rev refs/heads/fix-ages`) is not moved to the default
    branch: the bump exits non-zero, changes nothing and prints both ways on,
    whether or not the producer released again, and each printed command works;
    one made at a tag, a commit or the default branch moves as any other;
  - an import pointer `.gitignore` hides, which pull skips, gets no row from
    `check --upgrades` and is left alone by the bump.
- Catches: ✓ over a bump that emptied the import's folder; a branch import
  moved to the default branch without a word; check and bump acting on a
  pointer push and pull never read.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest
import yaml

from tests._harness import HarnessError
from tests._harness.expect import assert_landed_match_pointers, assert_unchanged, md5, snapshot
from tests._harness.git import _git

#: The producer's second release: one file of the primary changed.
NEW = {"a.csv": b"alpha, again\n", "b.csv": b"beta\n"}


def _release_again(product) -> str:
    return product.producer.publish({"data/final": NEW}, message="release again")


def _root(product) -> str:
    return f"data/imports/data_{product.name}"


def _landed(product, files: dict[str, bytes]) -> dict[str, str]:
    return {f"{_root(product)}/data/final/{name}": md5(body) for name, body in files.items()}


def _consumer_rows(mintd, project: Path) -> list[dict]:
    """`check --upgrades`'s rows about this project's imports."""
    run = mintd("check", "--upgrades", cwd=project)
    rows = [json.loads(line) for line in run.stdout.splitlines() if line.strip()]
    return [r for r in rows if r["section"] == "consumer"]


def _commit(project: Path, message: str) -> None:
    _git(["add", "-A"], cwd=project)
    _git(["commit", "-m", message], cwd=project)


def _said(run) -> str:
    """What the run printed, with no space or line break: the console wraps at 80 columns, mid-word too."""
    return "".join((run.stdout + run.stderr).split())


def test_a_bump_lands_the_new_release(product, fresh_project, mintd) -> None:
    project = fresh_project()
    assert mintd("import", product.name, cwd=project).returncode == 0
    head = _release_again(product)
    assert [r["kind"] for r in _consumer_rows(mintd, project)] == ["drift"]

    run = mintd("import", product.name, "--bump", cwd=project)

    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["new_pin"] == head
    assert assert_landed_match_pointers(project) == _landed(product, NEW), "landed bytes are the new release's"
    assert [r["kind"] for r in _consumer_rows(mintd, project)] == ["up_to_date"]


def _drop_version_ids(product) -> None:
    """Rewrite the primary's pointer at HEAD as the folder's hash alone: no
    `files:` list, so no S3 version IDs. On a version-aware remote nothing can
    fetch it, and `dvc import` exits 0 with an empty folder."""
    work = product.producer.work
    pointer = work / "data" / "final.dvc"
    doc = yaml.safe_load(pointer.read_text(encoding="utf-8"))
    files = {f["relpath"]: f["md5"] for f in doc["outs"][0].pop("files")}
    # dvc's own list of the folder, from the producer's cache, so its hash is dvc's.
    lists = [
        d for d in (work / ".dvc" / "cache" / "files" / "md5").glob("*/*.dir")
        if {e["relpath"]: e["md5"] for e in json.loads(d.read_text(encoding="utf-8"))} == files
    ]
    if len(lists) != 1:  # the Given broke, not mintd
        raise HarnessError(f"expected one cached folder list for data/final, found {len(lists)}")
    doc["outs"][0].update(md5=lists[0].parent.name + lists[0].name, nfiles=len(files))
    pointer.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    product.producer._commit_and_push("primary pointer without its version IDs")


def test_a_bump_that_lands_nothing_leaves_the_import_as_it_was(product, fresh_project, mintd) -> None:
    project = fresh_project()
    assert mintd("import", product.name, cwd=project).returncode == 0
    _commit(project, "import")
    _release_again(product)
    _drop_version_ids(product)
    before = snapshot(project)

    run = mintd("import", product.name, "--bump", cwd=project, json=False)

    assert run.returncode != 0, run.stderr
    assert "✓" not in run.stdout + run.stderr
    assert "Traceback" not in run.stdout + run.stderr
    errors = [line for line in run.stderr.splitlines() if line.startswith("error:")]
    assert len(errors) == 1, run.stderr
    assert "cannotbedeliveredby'mintdimport'" in _said(run), run.stderr
    assert "S3versionID" in _said(run), run.stderr  # the producer-side reason
    assert_unchanged(before, snapshot(project))
    assert assert_landed_match_pointers(project) == _landed(product, product.outs["data/final"])


def _branch(product, name: str) -> None:
    """A branch on the producer, one commit ahead of main."""
    work = product.producer.work
    _git(["checkout", "-b", name], cwd=work)
    (work / "NOTES.md").write_text(f"work on {name}\n", encoding="utf-8")
    _git(["add", "-A"], cwd=work)
    _git(["commit", "-m", name], cwd=work)
    _git(["push", "origin", name], cwd=work)
    _git(["checkout", "main"], cwd=work)


@pytest.mark.parametrize(
    ("released", "rev"), [(True, "fix-ages"), (False, "refs/heads/fix-ages")], ids=["released-again", "no-new-release"],
)
def test_a_bump_does_not_move_a_branch_import_to_the_default_branch(
    product, fresh_project, mintd, released, rev,
) -> None:
    """Without a new release too: the refusal comes before "up to date", which compares with the default branch.
    That cell spells the branch in full, which names it just as well."""
    project = fresh_project()
    _branch(product, "fix-ages")
    assert mintd("import", product.name, "--rev", rev, cwd=project).returncode == 0
    _commit(project, "import at fix-ages")
    if released:
        _release_again(product)
    before = snapshot(project)

    run = mintd("import", product.name, "--bump", cwd=project, json=False)

    assert run.returncode != 0, run.stderr
    assert "✓" not in run.stdout + run.stderr
    said = _said(run)
    assert f"mintdimport{product.name}--rev{rev}--force" in said, run.stderr  # stay on the branch
    assert f"mintdimport{product.name}--force" in said, run.stderr  # leave it for the default branch
    assert_unchanged(before, snapshot(project))

    # Each command, run as printed, does what it says.
    hints = (line.removeprefix("  hint: ") for line in run.stderr.splitlines())
    follow, leave = (shlex.split(line) for line in hints if line.startswith("mintd import "))
    assert "--rev" in follow and "--rev" not in leave, run.stderr
    pointer = project / _root(product) / "data" / "final.dvc"
    ran = mintd(*follow[1:], cwd=project)
    assert ran.returncode == 0, ran.stderr
    assert yaml.safe_load(pointer.read_text(encoding="utf-8"))["deps"][0]["repo"]["rev"] == rev
    ran = mintd(*leave[1:], cwd=project)
    assert ran.returncode == 0, ran.stderr
    assert assert_landed_match_pointers(project) == _landed(product, NEW if released else product.outs["data/final"])


@pytest.mark.parametrize("pinned_at", ["tag", "commit", "default-branch"])
def test_a_bump_moves_an_import_made_at_a_tag_a_commit_or_the_default_branch(
    product, fresh_project, mintd, pinned_at,
) -> None:
    project = fresh_project()
    producer = product.producer
    if pinned_at == "tag":
        producer.tag("v1.0.0")
    rev = {"tag": "v1.0.0", "commit": producer.head_sha, "default-branch": "main"}[pinned_at]
    assert mintd("import", product.name, "--rev", rev, cwd=project).returncode == 0
    head = _release_again(product)

    run = mintd("import", product.name, "--bump", cwd=project)

    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["new_pin"] == head
    assert assert_landed_match_pointers(project) == _landed(product, NEW)


def test_check_and_bump_leave_alone_an_import_pointer_gitignore_hides(product, fresh_project, mintd) -> None:
    project = fresh_project()
    assert mintd("import", product.name, cwd=project).returncode == 0
    # dvc reads no pointer under a folder `.gitignore` excludes, so pull skips this import from here on.
    (project / "data" / "imports" / ".gitignore").write_text(f"/data_{product.name}/\n", encoding="utf-8")
    _commit(project, "ignore the import's folder")
    _release_again(product)
    before = snapshot(project)

    assert _consumer_rows(mintd, project) == []
    run = mintd("import", product.name, "--bump", cwd=project, json=False)

    assert run.returncode != 0, run.stderr
    assert "✓" not in run.stdout + run.stderr
    assert_unchanged(before, snapshot(project))
