"""Story 14: Clone and pull land everything through a storage hiccup or a stale lock entry.

- Given: a published product, cloned by `mintd data clone`, or by `git clone`
  then `mintd data pull`.
- Storage hiccup case: S3 answers one GET of one file with a 503 whose body
  botocore can't parse, so it raises `'StreamingChecksumBody' object has no
  attribute 'strip'` instead of the 5xx, as Wasabi did on a real clone.
  - Then: the file is fetched again and lands; exit 0.
  - Pass: every file lands and matches its pointer, and each downloads once.
- Stale lock entry case: `dvc.lock` still holds a step dvc.yaml no longer
  declares. Either the producer's foreach stage shrank from `[p, q]` to `[p]`
  and the lock keeps `fan@q`, or a stage with `wdir: code` and the out
  `../data/gone.csv` was deleted, and the lock keeps `gone`. Plain `dvc pull`
  skips it; `dvc checkout` refuses any argv naming its output.
  - Then: everything else lands, the stale step is named in one warning; exit 0.
  - Pass: the shared landed-files check passes, so it too expects only the
    steps dvc.yaml still declares.
  - `mintd data import --all` lists the same tree: the stale step is skipped
    and named, and everything else is imported; exit 0.
- Failed checkout case: the product also imports a folder from another
  producer, and one stage's output was renamed in dvc.yaml without a rerun,
  so `dvc checkout` refuses the lock's old name.
  - Then: the import and everything else land, the refused output is named,
    and the exit is non-zero.
- Nested pipeline case: the product has a second pipeline in `sub/`
  (`sub/dvc.yaml`, `sub/dvc.lock`), one of whose stages writes at the root
  through `wdir: ..`.
  - Then: its outputs land as the root pipeline's do, by `clone --all`, a
    bare `data pull`, `import --all`, `clone --path` and a pull of one of
    them; a plain clone counts them as not downloaded; exit 0.
  - Pass: the shared landed-files check, and S3 is asked only for keys dvc
    wrote.
- Catches: one mislabelled 5xx failing a file outright, one stale lock entry
  failing the whole clone with exit 255, and a refused checkout stopping the
  imports from landing (all found on a real clone), and a nested pipeline's
  outputs left on S3 at exit 0.
"""

from __future__ import annotations

import collections
import subprocess
import sys
from pathlib import Path

import pytest

from tests._harness.expect import assert_landed_match_pointers, md5, s3_state
from tests._harness.git import _git
from tests._harness.producer import build_local_producer
from tests._harness.s3 import BUCKET

FAN = """stages:
  fan:
    foreach: [p, q]
    do:
      cmd: echo ${item} > data/fan_${item}.csv
      outs:
        - data/fan_${item}.csv
"""


def _landed(dest: Path) -> dict[str, str]:
    """`{path: md5}` of every data file on disk, pointers and dvc's .gitignore left out."""
    return {
        p.relative_to(dest).as_posix(): md5(p.read_bytes()) for p in (dest / "data").rglob("*")
        if p.is_file() and p.suffix != ".dvc" and p.name != ".gitignore"
    }


def _clone(mintd, product, tmp_path: Path, *, json: bool = True):
    dest = tmp_path / "clone"
    return dest, mintd("data", "clone", product.name, "--all", "--dest", str(dest), cwd=tmp_path, json=json)


def _git_clone_then_pull(mintd, product, tmp_path: Path, *, json: bool = True):
    dest = tmp_path / "teammate"
    _git(["clone", product.producer.url, str(dest)])
    return dest, mintd("data", "pull", cwd=dest, json=json)


def test_a_plain_clone_lands_the_primary_and_leaves_the_rest_on_s3(product, mintd, s3_server, tmp_path) -> None:
    """Without --all, clone brings the code and the primary: `data/final` lands,
    and `data/extra`, another declared output, and `data/raw`, which the product
    tracks but never declares, are never downloaded. Real dvc, git and S3.
    Mutations: the default pulls everything again, or the declared outputs -> red."""
    dest = tmp_path / "clone"
    run = mintd("data", "clone", product.name, "--dest", str(dest), cwd=tmp_path)

    assert run.returncode == 0, run.stderr
    primary = product.published("data/final")
    assert _landed(dest) == {k: md5(b) for k, b in primary.items()}
    assert set(s3_state(s3_server, product.prefix).gets) == set(primary), "nothing but the primary downloads"
    assert (dest / "metadata.json").is_file(), "the code comes with it"


@pytest.mark.parametrize("fetch", [_clone, _git_clone_then_pull], ids=["clone", "pull"])
def test_a_storage_hiccup_on_one_file_is_fetched_again(product, mintd, s3_server, tmp_path, fetch) -> None:
    hiccup = f"/{BUCKET}/{product.prefix}/data/final/a.csv"
    s3_server.fail_gets[hiccup] = (503, 1)

    dest, run = fetch(mintd, product, tmp_path)

    assert run.returncode == 0, run.stderr
    assert s3_server.failed_gets == [hiccup], "the hiccup was served"
    assert _landed(dest) == {k: md5(b) for k, b in product.published().items()}
    assert s3_state(s3_server, product.prefix).gets == collections.Counter(list(product.published())), "each file once"


def _shrink_fan(product) -> None:
    """Publish the foreach stage `fan` over `[p, q]`, then shrink it to `[p]`
    without running it again, so `dvc.lock` keeps `fan@q`."""
    producer = product.producer
    producer.publish_pipeline(FAN)
    yaml_text = (producer.work / "dvc.yaml").read_text()
    (producer.work / "dvc.yaml").write_text(yaml_text.replace("foreach: [p, q]", "foreach: [p]"))
    assert "fan@q:" in (producer.work / "dvc.lock").read_text()
    _git(["commit", "-q", "-am", "fan shrinks"], cwd=producer.work)
    _git(["push", "-q"], cwd=producer.work)


KEEP = """stages:
  keep:
    cmd: echo keep > data/keep.csv
    outs:
      - data/keep.csv
"""

GONE = """  gone:
    wdir: code
    cmd: echo gone > ../data/gone.csv
    outs:
      - ../data/gone.csv
"""


def _remove_a_step(product) -> None:
    """Publish `keep` and `gone`, whose out `../data/gone.csv` is relative to
    its wdir `code`, then delete `gone` from dvc.yaml without running again,
    so `dvc.lock` keeps a step whose out is right only against that wdir."""
    producer = product.producer
    producer.publish_pipeline(KEEP + GONE, seed={"code/README.md": b"gone's working folder\n"})
    (producer.work / "dvc.yaml").write_text(KEEP)
    assert "gone:" in (producer.work / "dvc.lock").read_text()
    _git(["commit", "-q", "-am", "gone is deleted"], cwd=producer.work)
    _git(["push", "-q"], cwd=producer.work)


#: How the lock goes stale, the step it keeps, and the output that still lands.
STALE = {
    "shrunk-foreach": (_shrink_fan, "fan@q", "data/fan_p.csv"),
    "removed-step": (_remove_a_step, "gone", "data/keep.csv"),
}


@pytest.mark.parametrize("stale", list(STALE))
@pytest.mark.parametrize("fetch", [_clone, _git_clone_then_pull], ids=["clone", "pull"])
def test_a_stale_lock_entry_is_skipped_and_named(product, mintd, s3_server, tmp_path, fetch, stale) -> None:
    make_stale, step, still_lands = STALE[stale]
    make_stale(product)

    dest, run = fetch(mintd, product, tmp_path, json=False)

    assert run.returncode == 0, run.stderr
    warning = f"skipped dvc.lock entries for 1 stage(s) dvc.yaml no longer declares, as dvc pull does: {step}"
    assert " ".join(run.stderr.split()).count(warning) == 1, run.stderr
    built = (product.producer.work / still_lands).read_bytes()
    skipped: list[str] = []
    assert assert_landed_match_pointers(dest, skipped) == {
        **{k: md5(b) for k, b in product.published().items()}, still_lands: md5(built)}
    assert skipped == [f"dvc.lock:{step}"]


@pytest.mark.parametrize("stale", list(STALE))
def test_import_all_skips_a_stale_lock_entry_and_names_it(product, mintd, s3_server, fresh_project, stale) -> None:
    """`import --all` lists the producer's tree as clone and pull read it: the
    stale step is skipped and named once, and every other out is imported.
    Mutation: list the tree without dvc's stage names -> dvc refuses to import
    `fan@q`'s out, exit 1, red."""
    make_stale, step, still_lands = STALE[stale]
    make_stale(product)
    project = fresh_project()

    run = mintd("data", "import", product.name, "--all", cwd=project, json=False)

    assert run.returncode == 0, run.stderr
    warning = f"skipped dvc.lock entries for 1 stage(s) dvc.yaml no longer declares, as dvc pull does: {step}"
    assert " ".join(run.stderr.split()).count(warning) == 1, run.stderr
    root = f"data/imports/data_{product.name}"
    built = (product.producer.work / still_lands).read_bytes()
    assert assert_landed_match_pointers(project) == {
        **{f"{root}/{k}": md5(b) for k, b in product.published().items()}, f"{root}/{still_lands}": md5(built)}


RENAMED = """stages:
  make:
    cmd: echo made > data/old.csv
    outs:
      - data/old.csv
"""


def _import_and_rename(product, tmp_path: Path) -> None:
    """The producer imports `data/final` of another producer as `data/imported`,
    and renames its stage's output `data/old.csv` to `data/new.csv` in
    dvc.yaml without running it again, so `dvc.lock` keeps the old name."""
    upstream = build_local_producer(tmp_path / "upstream")
    upstream.publish({"data/final": {"u.csv": b"upstream\n"}})
    producer = product.producer
    subprocess.run([sys.executable, "-m", "dvc", "import", "-q", upstream.url, "data/final", "-o", "data/imported"],
                   cwd=producer.work, check=True)
    producer.publish_pipeline(RENAMED)
    (producer.work / "dvc.yaml").write_text(RENAMED.replace("data/old.csv", "data/new.csv"))
    _git(["add", "-A"], cwd=producer.work)
    _git(["commit", "-q", "-m", "rename the output"], cwd=producer.work)
    _git(["push", "-q"], cwd=producer.work)


@pytest.mark.parametrize("fetch", [_clone, _git_clone_then_pull], ids=["clone", "pull"])
def test_a_refused_checkout_still_lets_the_imports_land(product, mintd, s3_server, tmp_path, fetch) -> None:
    _import_and_rename(product, tmp_path)

    dest, run = fetch(mintd, product, tmp_path, json=False)

    assert run.returncode != 0, run.stderr
    assert "data/old.csv" in run.stderr
    assert (dest / "data" / "imported" / "u.csv").read_bytes() == b"upstream\n"
    assert _landed(dest) == {**{k: md5(b) for k, b in product.published().items()},
                             "data/imported/u.csv": md5(b"upstream\n")}


NESTED = """stages:
  build:
    cmd: echo built > out.txt
    outs:
      - out.txt
  folder:
    cmd: mkdir tree && echo x > tree/x.csv
    outs:
      - tree
  up:
    wdir: ..
    cmd: echo up > from_sub.txt
    outs:
      - from_sub.txt
"""

NESTED_FAN = """  fan:
    foreach: [p, q]
    do:
      cmd: echo ${item} > fan_${item}.csv
      outs:
        - fan_${item}.csv
"""

#: What the nested pipeline's stages write, by project path: a file, a file in a folder, and one its `wdir: ..` puts at the root.
NESTED_FILES = ("sub/out.txt", "sub/tree/x.csv", "from_sub.txt")


def _publish_nested(product, extra: str = "") -> dict[str, str]:
    """Publish `keep` at the root and a second pipeline in `sub/`, run and
    pushed by dvc from the root, and commit both locks. Returns `{path: md5}`
    of every file the product now tracks."""
    producer = product.producer
    producer.publish_pipeline(KEEP)
    (producer.work / "sub").mkdir()
    (producer.work / "sub" / "dvc.yaml").write_text(NESTED + extra, encoding="utf-8")
    for args in (["repro", "-q", "sub/dvc.yaml"], ["push", "-q"]):
        subprocess.run([sys.executable, "-m", "dvc", *args], cwd=producer.work, check=True)
    producer._commit_and_push("a pipeline in a subfolder")
    built = {rel: md5((producer.work / rel).read_bytes()) for rel in ("data/keep.csv", *NESTED_FILES)}
    return {**{k: md5(b) for k, b in product.published().items()}, **built}


@pytest.mark.parametrize("fetch", [_clone, _git_clone_then_pull], ids=["clone", "pull"])
def test_a_nested_pipeline_s_outputs_land(product, mintd, s3_server, tmp_path, fetch) -> None:
    """A product with a second pipeline in `sub/`: `clone --all` and a bare
    `data pull` land its outputs as plain `dvc pull` does, each read once from
    the key dvc wrote it to.
    Mutations: read only the root dvc.lock -> the three files stay on S3 at
    exit 0, red; resolve a nested stage's wdir from its own folder ->
    `from_sub.txt` is missing, red; build a nested out's key from its lock's
    folder and its project path -> `sub/sub/out.txt` is asked for, red."""
    tracked = _publish_nested(product)
    wrote = s3_state(s3_server, product.prefix).puts
    assert set(NESTED_FILES) <= set(wrote), "dvc pushed each nested file to its project path"
    s3_server.gets.clear()

    dest, run = fetch(mintd, product, tmp_path)

    assert run.returncode == 0, run.stderr
    assert assert_landed_match_pointers(dest) == tracked
    gets = s3_state(s3_server, product.prefix).gets
    assert {k: gets[k] for k in NESTED_FILES} == dict.fromkeys(NESTED_FILES, 1), gets
    assert set(gets) <= set(wrote) | set(product.published()), "no key is asked for that dvc never wrote"


def test_import_all_brings_a_nested_pipeline_s_outputs(product, mintd, s3_server, fresh_project) -> None:
    """Mutation: list the producer's tree from its root dvc.lock alone -> the
    nested outputs are never imported, exit 0, red."""
    tracked = _publish_nested(product)
    project = fresh_project()

    run = mintd("data", "import", product.name, "--all", cwd=project, json=False)

    assert run.returncode == 0, run.stderr
    root = f"data/imports/data_{product.name}"
    assert assert_landed_match_pointers(project) == {f"{root}/{k}": v for k, v in tracked.items()}


def _shrink_nested_fan(product) -> dict[str, str]:
    """Publish the nested pipeline with `fan` over `[p, q]`, then shrink it to
    `[p]` without running it again, so `sub/dvc.lock` keeps `fan@q`."""
    tracked = _publish_nested(product, NESTED_FAN)
    work = product.producer.work
    tracked["sub/fan_p.csv"] = md5((work / "sub" / "fan_p.csv").read_bytes())
    yaml_path = work / "sub" / "dvc.yaml"
    yaml_path.write_text(yaml_path.read_text().replace("foreach: [p, q]", "foreach: [p]"))
    assert "fan@q:" in (work / "sub" / "dvc.lock").read_text()
    _git(["commit", "-q", "-am", "the nested fan shrinks"], cwd=work)
    _git(["push", "-q"], cwd=work)
    return tracked


NESTED_STALE = ("skipped dvc.lock entries for 1 stage(s) dvc.yaml no longer declares, as dvc pull does: "
                "sub/dvc.yaml:fan@q")


@pytest.mark.parametrize("fetch", [_clone, _git_clone_then_pull], ids=["clone", "pull"])
def test_a_stale_entry_in_a_nested_lock_is_skipped_and_named(product, mintd, s3_server, tmp_path, fetch) -> None:
    """Mutation: read a nested lock without dvc's stage names -> dvc refuses
    `sub/fan_q.csv`, non-zero exit, red."""
    tracked = _shrink_nested_fan(product)

    dest, run = fetch(mintd, product, tmp_path, json=False)

    assert run.returncode == 0, run.stderr
    assert " ".join(run.stderr.split()).count(NESTED_STALE) == 1, run.stderr
    skipped: list[str] = []
    assert assert_landed_match_pointers(dest, skipped) == tracked
    assert skipped == ["sub/dvc.lock:fan@q"]


def test_import_all_skips_a_stale_entry_in_a_nested_lock(product, mintd, s3_server, fresh_project) -> None:
    tracked = _shrink_nested_fan(product)
    project = fresh_project()

    run = mintd("data", "import", product.name, "--all", cwd=project, json=False)

    assert run.returncode == 0, run.stderr
    assert " ".join(run.stderr.split()).count(NESTED_STALE) == 1, run.stderr
    root = f"data/imports/data_{product.name}"
    assert assert_landed_match_pointers(project) == {f"{root}/{k}": v for k, v in tracked.items()}


def test_a_plain_clone_counts_a_nested_pipeline_s_outputs_as_not_downloaded(product, mintd, s3_server, tmp_path) -> None:
    """Besides the primary the product tracks `data/extra`, `data/raw`,
    `data/keep.csv` and the nested pipeline's three outputs; the line names the
    first three of the six. Mutation: list from the root dvc.lock alone ->
    `3 outputs`, red."""
    _publish_nested(product)

    run = mintd("data", "clone", product.name, "--dest", str(tmp_path / "clone"), cwd=tmp_path, json=False)

    assert run.returncode == 0, run.stderr
    assert "not downloaded: 6 outputs (" in run.stderr, run.stderr


def test_clone_path_takes_a_nested_pipeline_s_output(product, mintd, s3_server, tmp_path) -> None:
    """Mutation: validate --path against the root dvc.lock alone -> refused as
    a path DVC tracks nothing at, red."""
    _publish_nested(product)
    product.producer.add_output("sub/out.txt")
    dest = tmp_path / "clone"

    run = mintd("data", "clone", product.name, "--path", "sub/out.txt", "--dest", str(dest), cwd=tmp_path)

    assert run.returncode == 0, run.stderr
    assert (dest / "sub" / "out.txt").read_bytes() == (product.producer.work / "sub" / "out.txt").read_bytes()


@pytest.mark.parametrize("target", ["sub/out.txt", "from_sub.txt", "sub/tree", "data/keep.csv"])
def test_a_pull_of_one_dvc_lock_output_lands_it(product, mintd, s3_server, tmp_path, target) -> None:
    """A targeted pull of an output only a dvc.lock records, root or nested,
    lands it and exits 0: the check that it landed finds it on disk."""
    _publish_nested(product)
    dest = tmp_path / "teammate"
    _git(["clone", product.producer.url, str(dest)])

    run = mintd("data", "pull", target, cwd=dest)

    assert run.returncode == 0, run.stderr
    landed = dest / target
    assert landed.is_file() or any(landed.iterdir()), f"{target} landed"
