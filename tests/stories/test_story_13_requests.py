"""Story 13: A product with many files, or large ones, still moves whole.

The request budget, on the emulator (tier a).

- Given: a published product whose primary now holds N small files in nested
  folders, added with `mintd data add` and not yet uploaded.
- When: I run `mintd data push`; a teammate runs `mintd data import`, and
  another `mintd data pull` in a clone; I push again with nothing changed.
- Pass:
  - for each command and kind of request, S3 gets at most `a * N + b`, and no
    kind the budget doesn't name;
  - the push uploads each file once, the import and the pull download each
    once, and the teammates' files are the producer's bytes;
  - the second push uploads nothing and still prints ✓;
  - every command exits 0.
- Catches: one request per file more than the budget, such as a second HEAD
  before each of mintd's own downloads; unchanged files uploaded again.

The emulator neither retries nor samples, so the counts are exact and one
request more per file goes red at any N; a small N is enough. Measured on main
`e8f7cc2`, 2026-12-04, for N from 8 to 64 in folders of 4:
- push: 4N+6 HEAD, N PUT, one version listing (sent, and refused as the lab's
  key is);
- import: N HEAD and N GET, through `dvc import`;
- pull: N+2 HEAD and N+2 GET, through mintd's own downloads (boto3 downloads
  with a HEAD, then a GET; the 2 are the product's other outputs), and one
  check of the bucket's versioning;
- second push: 2N+20 HEAD and one or two version listings. The second is
  dvc's: it checks that each pinned version is still there (N+2 of them) with
  HEADs in batches of 4 x CPUs - 1, and lists a folder alongside them whenever
  that takes more than one batch, so it is sent on a 4-CPU runner at N=24 but
  not on 10. It is at most one only because the key refuses it, which ends
  that check's listing; a key allowed to list versions would list each folder.
Below N=16 the second push's HEADs aren't linear in N, so N sits above.

Not caught here: a listing that stops at 1,000 keys. None of these commands
lists objects, and the tier with more than 1,000 files does.
"""

from __future__ import annotations

import collections
import shutil

from tests._harness.expect import assert_landed_match_pointers, md5, s3_state
from tests._harness.git import _git

N = 24  # files, in folders of 4
#: per command and kind of request, `(a, b)`: at most `a * N + b` requests
BUDGET = {
    "push": {"HEAD": (4, 6), "PUT": (1, 0), "LIST versions": (0, 1)},
    "import": {"HEAD": (1, 0), "GET": (1, 0)},
    "pull": {"HEAD": (1, 2), "GET": (1, 2), "GET bucket?versioning": (0, 1)},
    "second push": {"HEAD": (2, 20), "LIST versions": (0, 2)},
}


def test_a_many_file_product_moves_in_a_set_number_of_requests(
    product, fresh_project, mintd, s3_server, tmp_path,
) -> None:
    """Mutations: a `head_object` before each download in `_s3.download`
    (the pull's HEAD over budget); the pointers' recorded versions dropped
    before `dvc push` (the second push uploads again) -> red."""
    work = product.producer.work
    shutil.rmtree(work / "data" / "final")
    files = {f"data/final/d{i // 4}/f{i:02d}.csv": f"row {i}\n".encode() for i in range(N)}
    for rel, body in files.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_bytes(body)
    add = mintd("data", "add", "data/final", cwd=work)
    assert add.returncode == 0, add.stderr

    counts: dict[str, collections.Counter[str]] = {}
    moved = {}

    def counted(name: str, *args: str, cwd, json: bool = True):
        s3_server.requests.clear()
        s3_server.puts.clear()
        s3_server.gets.clear()
        run = mintd(*args, cwd=cwd, json=json)
        assert run.returncode == 0, f"{name}: {run.stderr}"
        counts[name] = collections.Counter(kind for kind, _ in s3_server.requests)
        moved[name] = s3_state(s3_server, product.prefix)
        return run

    counted("push", "data", "push", cwd=work)
    project = fresh_project()
    counted("import", "data", "import", product.name, cwd=project)
    clone = tmp_path / "teammate"
    _git(["clone", product.producer.url, str(clone)])
    counted("pull", "data", "pull", cwd=clone)
    second = counted("second push", "data", "push", cwd=work, json=False)

    assert "✓" in second.stdout + second.stderr, second.stderr
    over = {
        name: {kind: f"{n} > {a * N + b}" for kind, n in counts[name].items()
               for a, b in [BUDGET[name].get(kind, (0, 0))] if n > a * N + b}
        for name in BUDGET
    }
    assert not any(over.values()), f"over budget at N={N}: {over}"
    each = collections.Counter(files.keys())
    assert moved["push"].puts == each, "each file uploads once"
    assert moved["second push"].puts == collections.Counter(), "the second push uploads nothing"
    assert moved["import"].gets == each, "the import downloads each file once"
    pulled = moved["pull"].gets
    assert {k: pulled[k] for k in files} == dict(each) and set(pulled.values()) == {1}, "the pull downloads each once"
    root = f"data/imports/data_{product.name}"
    assert assert_landed_match_pointers(project) == {f"{root}/{rel}": md5(body) for rel, body in files.items()}
    landed = assert_landed_match_pointers(clone)
    assert {rel: landed.get(rel) for rel in files} == {rel: md5(body) for rel, body in files.items()}
