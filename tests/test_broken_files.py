"""A broken file, fed to each reader of it.

mintd reads files it didn't write whole: a `.dvc` pointer or `dvc.lock` a
killed dvc left cut short, a folder list damaged in the cache, a
`metadata.json` saved by an editor in another encoding, a hand-edited enclave
manifest, a catalog entry from someone else's repo. One rule for all of them:

- the reader stops with one `MintdError` that names the file, or says what
  its docstring promises for a file it can't use (a finding from `check`,
  `None` from the folder-list reader);
- no other exception leaves it, so no verb ends in a traceback;
- a word YAML 1.1 reads as a boolean or a number (`no`, `on`, `1:30`) is
  read as dvc reads it, as text.

Readers whose callers turn their errors into a `MintdError` (the import scan,
the enclave manifest, `check`'s metadata read) are driven through the verb,
`cli.main`, where an exception that leaves is the traceback a user sees.

A cell marked `xfail(strict=True)` is a known defect, and its reason is the
symptom. Fixing one turns it XPASS, which fails until the mark is removed.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from mintd import cli
from mintd._catalog_serializer import deserialize
from mintd._dvc_state import cache_path_for, parse_dvc_lock_outs, parse_dvc_outs, read_cached_dir_manifest
from mintd._pin_proof import publishable_scope
from mintd._storage_state import inspect_storage
from mintd.catalog import InMemoryCatalogClient
from mintd.check import check_project
from mintd.enclave import enclave_add, enclave_verify
from mintd.errors import MintdError
from mintd.model import Metadata
from tests._dvc_fixtures import IMPORT_REV_LOCK, REMOTE
from tests._enclave_fixtures import ENCLAVE_FIXTURE, MINIMAL_METADATA

A = "60b725f10c9c85c70d97880dfe8191b3"
B = "3b5d5c3712955042212316173ccf37be"
PRODUCER = "https://github.com/example-org/misc-geography"

# What dvc writes for a file pushed to a version-aware remote.
POINTER = f"""\
outs:
- md5: {A}
  size: 2
  hash: md5
  path: final.csv
  cloud:
    {REMOTE}:
      etag: {A}
      version_id: f2cbcca4-beb0-4664-9786-d5feb70d76e0
"""

# What `dvc import` writes.
IMPORT = f"""\
md5: 0f1e2d3c4b5a69788796a5b4c3d2e1f0
frozen: true
deps:
- path: outputs/final.csv
  repo:
    url: {PRODUCER}
    rev_lock: {IMPORT_REV_LOCK}
outs:
- md5: {A}
  size: 2
  hash: md5
  path: final.csv
"""

LOCK = f"""\
schema: '2.0'
stages:
  build:
    cmd: python build.py
    outs:
    - path: final.csv
      hash: md5
      md5: {A}
      size: 2
"""
PIPELINE = "stages:\n  build:\n    cmd: python build.py\n    outs:\n    - final.csv\n"


def _cut(text: str, after: str) -> bytes:
    """``text`` up to and including ``after``: a write that stopped there."""
    return text[: text.index(after) + len(after)].encode()


def _xfail(symptom: str) -> pytest.MarkDecorator:
    return pytest.mark.xfail(strict=True, reason=symptom)


def _refused(read: Callable[[], Any], name: str) -> MintdError:
    """The one ``MintdError`` ``read`` stops with, which names ``name``. Any
    other exception leaves this helper, and fails the test, as it is."""
    with pytest.raises(MintdError) as stopped:
        read()
    assert name in str(stopped.value), f"the error doesn't name {name}: {stopped.value}"
    return stopped.value


def _read_or_refused(read: Callable[[], Any], name: str) -> Any:
    """What ``read`` returns, or None when it stops with a ``MintdError`` that
    names ``name``. Any other exception fails the test."""
    try:
        return read()
    except MintdError as stopped:
        assert name in str(stopped), f"the error doesn't name {name}: {stopped}"
        return None


# ---------------------------------------------------------------------------
# A .dvc pointer, through the pointer reader and the push scope
# ---------------------------------------------------------------------------

# Damage no reader can read past.
UNREADABLE_POINTERS = {
    "empty": b"",
    "cut inside a key": _cut(POINTER, "  si"),
    "cut inside the outs list": b"outs:\n-",
    "an open bracket": b"outs: [\n- {path: final.csv\n",
    "a tab for indentation": b"outs:\n\t- path: final.csv\n",
    "a merge conflict": f"<<<<<<< HEAD\n{POINTER}=======\n{POINTER}>>>>>>> theirs\n".encode(),
    "plain text": b"just some text\n",
    "a list": b"- a\n- b\n",
    "outs as a number": b"outs: 3\n",
    "an out as a string": b"outs:\n- final.csv\n",
    "Latin-1 bytes": POINTER.replace("final", "fin\xe9l").encode("latin-1"),
    "UTF-16 from a Windows editor": POINTER.encode("utf-16"),
    "a 32-digit number for a hash": POINTER.replace(f"md5: {A}", "md5: 12345678901234567890123456789012").encode(),
    "a null hash": POINTER.replace(f"md5: {A}", "md5:").encode(),
    "a hash that climbs out of the cache": POINTER.replace(f"md5: {A}", "md5: ../../home/u/notes.dir").encode(),
    "a file list cut inside an entry": (f"outs:\n- hash: md5\n  path: final\n  files:\n"
                                        f"  - relpath: a.csv\n    md5: {A}\n  - relpath: b.csv\n    md5:\n").encode(),
    "an impossible date": POINTER.replace("size: 2", "size: 2023-02-30").encode(),
}


@pytest.mark.parametrize("damage", list(UNREADABLE_POINTERS))
def test_pointer_reader_refuses_a_damaged_pointer_by_name(tmp_path: Path, damage: str) -> None:
    pointer = tmp_path / "final.csv.dvc"
    pointer.write_bytes(UNREADABLE_POINTERS[damage])
    _refused(lambda: parse_dvc_outs(pointer, REMOTE), "final.csv.dvc")


@pytest.mark.parametrize("cut_after", ["  cloud:", f"    {REMOTE}:", f"      etag: {A}", "      version_id:"])
def test_pointer_cut_in_its_version_block_gives_no_version_id(tmp_path: Path, cut_after: str) -> None:
    """A pointer cut at `cloud:` or below it is refused by name, or read as an
    out with no version ID: never with one the file doesn't hold."""
    pointer = tmp_path / "final.csv.dvc"
    pointer.write_bytes(_cut(POINTER, cut_after) + b"\n")
    outs = _read_or_refused(lambda: parse_dvc_outs(pointer, REMOTE), "final.csv.dvc")
    if outs is not None:
        assert [(o.path, o.version_id) for o in outs] == [("final.csv", None)]


@pytest.mark.parametrize("word", ["no", "NO", "on", "yes", "off", "1:30", "null", "~"])
def test_pointer_reader_reads_a_yaml_11_word_as_the_path_dvc_wrote(tmp_path: Path, word: str) -> None:
    """dvc writes a file named `no` or `1:30` bare. `null` and `~` are null in
    YAML 1.2 too, so dvc quotes those; bare, they are an out with no path,
    refused."""
    pointer = tmp_path / "final.csv.dvc"
    pointer.write_text(POINTER.replace("path: final.csv", f"path: {word}"), encoding="utf-8")
    outs = _read_or_refused(lambda: parse_dvc_outs(pointer, REMOTE), "final.csv.dvc")
    if word in ("null", "~"):
        assert outs is None
    else:
        assert outs is not None and [o.path for o in outs] == [word]


def _scope(root: Path, dvc_files: list[str]) -> Any:
    return publishable_scope(root, remote=REMOTE, prefix="lab/p", cache_dir=root / ".dvc" / "cache",
                             dvc_files=dvc_files)


_UNNAMED = "the push scope stops on a {} whose hash isn't one dvc writes without saying which file holds it"
_BOGUS = "the push scope lists an entry for a damaged {}, with a hash dvc never writes or none at all"


def _scope_cells(damages: dict[str, bytes], what: str, bogus: tuple[str, ...]) -> list[Any]:
    marks = {"a hash that climbs out of the cache": _xfail(_UNNAMED.format(what)),
             **{d: _xfail(_BOGUS.format(what)) for d in bogus}}
    return [pytest.param(d, marks=marks[d]) if d in marks else d for d in damages]


@pytest.mark.parametrize("damage", _scope_cells(UNREADABLE_POINTERS, "pointer", (
    "a 32-digit number for a hash", "a null hash", "a file list cut inside an entry")))
def test_push_scope_names_the_damaged_pointer_or_leaves_it_out(tmp_path: Path, damage: str) -> None:
    """The scope a push answers for is read from pointers no screen has read
    yet: a damaged one is refused by name or left out, never a crash and
    never an entry made from what's left of it."""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "final.csv.dvc").write_bytes(UNREADABLE_POINTERS[damage])
    scope = _read_or_refused(lambda: _scope(tmp_path, ["data/final.csv.dvc"]), "final.csv.dvc")
    assert scope is None or not scope.entries


# ---------------------------------------------------------------------------
# dvc.lock and dvc.yaml
# ---------------------------------------------------------------------------

UNREADABLE_LOCKS = {
    "empty": b"",
    "cut inside a stage": _cut(LOCK, "    outs:\n    -"),
    "a tab for indentation": b"stages:\n\tbuild:\n",
    "plain text": b"just some text\n",
    "stages as a number": b"schema: '2.0'\nstages: 3\n",
    "stages as a list": b"schema: '2.0'\nstages:\n- build\n",
    "a stage with no body": b"schema: '2.0'\nstages:\n  build:\n",
    "outs as a string": _cut(LOCK, "    outs:") + b" final.csv\n",
    "Latin-1 bytes": LOCK.replace("build.py", "b\xfcild.py").encode("latin-1"),
    "UTF-16 from a Windows editor": LOCK.encode("utf-16"),
    "a null hash": LOCK.replace("      hash: md5\n", "").replace(f"md5: {A}", "md5:").encode(),
    "a hash that climbs out of the cache": LOCK.replace(f"md5: {A}", "md5: ../../home/u/notes.dir").encode(),
}


@pytest.mark.parametrize("damage", list(UNREADABLE_LOCKS))
def test_lock_reader_refuses_a_damaged_lock_by_name(tmp_path: Path, damage: str) -> None:
    (tmp_path / "dvc.yaml").write_text(PIPELINE, encoding="utf-8")
    (tmp_path / "dvc.lock").write_bytes(UNREADABLE_LOCKS[damage])
    _refused(lambda: parse_dvc_lock_outs(tmp_path, REMOTE), "dvc.lock")


@pytest.mark.parametrize("word", ["no", "on", "yes", pytest.param("1:30", marks=pytest.mark.xfail(
    sys.version_info >= (3, 12), strict=True,
    reason="on Python 3.12 and later the lock reader skips a stage out named 1:30 with a 'path resolution "
           "failed' warning, so the push scope leaves it out; on 3.11 it is read"))])
def test_lock_reader_reads_a_yaml_11_word_as_the_stage_and_path_dvc_wrote(tmp_path: Path, word: str) -> None:
    (tmp_path / "dvc.yaml").write_text(PIPELINE.replace("build:", f"{word}:").replace("- final.csv", f"- {word}"),
                                       encoding="utf-8")
    (tmp_path / "dvc.lock").write_text(LOCK.replace("build:", f"{word}:").replace("path: final.csv", f"path: {word}"),
                                       encoding="utf-8")
    assert [(o.stage, o.path) for o in parse_dvc_lock_outs(tmp_path, REMOTE)] == [(word, word)]
    assert [(e.stage, e.out) for e in _scope(tmp_path, []).entries] == [(word, word)]


@pytest.mark.parametrize("damage", _scope_cells(UNREADABLE_LOCKS, "dvc.lock", ("a null hash",)))
def test_push_scope_names_the_damaged_lock_or_leaves_it_out(tmp_path: Path, damage: str) -> None:
    (tmp_path / "dvc.yaml").write_text(PIPELINE, encoding="utf-8")
    (tmp_path / "dvc.lock").write_bytes(UNREADABLE_LOCKS[damage])
    scope = _read_or_refused(lambda: _scope(tmp_path, []), "dvc.lock")
    assert scope is None or not scope.entries


UNREADABLE_PIPELINES = {
    "empty": b"",
    "plain text": b"just some text\n",
    "a tab for indentation": b"stages:\n\tbuild:\n",
    "stages as a number": b"stages: 3\n",
    "stages as a list of maps": b"stages:\n- build:\n    cmd: python build.py\n",
    "stages as a string": b"stages: build\n",
    "a stage with no body": b"stages:\n  build:\n",
    "a stage as a list": b"stages:\n  build:\n  - cmd\n",
    "outs as a number": b"stages:\n  build:\n    cmd: x\n    outs: 3\n",
    "Latin-1 bytes": PIPELINE.replace("build.py", "b\xfcild.py").encode("latin-1"),
    "UTF-16 from a Windows editor": PIPELINE.encode("utf-16"),
}


@pytest.mark.parametrize("damage", [
    pytest.param(d, marks=_xfail("the push scope raises TypeError on a dvc.yaml whose stages are a number or a "
                                 "list")) if d in ("stages as a number", "stages as a list of maps")
    else pytest.param(d, marks=_xfail("the push scope reads a dvc.yaml whose stages are one word as declaring "
                                      "each of its letters, and drops the lock's stage without a word"))
    if d == "stages as a string" else d
    for d in UNREADABLE_PIPELINES
])
def test_push_scope_names_the_damaged_pipeline_file_or_reads_past_it(tmp_path: Path, damage: str) -> None:
    """The push scope reads the dvc.yaml beside a lock for what its stages
    declare: a damaged one is refused by name, or teaches it nothing and the
    lock's out is still listed."""
    (tmp_path / "dvc.yaml").write_bytes(UNREADABLE_PIPELINES[damage])
    (tmp_path / "dvc.lock").write_text(LOCK, encoding="utf-8")
    scope = _read_or_refused(lambda: _scope(tmp_path, []), "dvc.yaml")
    assert scope is None or [(e.stage, e.out) for e in scope.entries] == [("build", "final.csv")]


@pytest.mark.parametrize("damage", list(UNREADABLE_PIPELINES))
def test_lock_reader_names_the_damaged_pipeline_file_or_reads_past_it(tmp_path: Path, damage: str) -> None:
    (tmp_path / "dvc.yaml").write_bytes(UNREADABLE_PIPELINES[damage])
    (tmp_path / "dvc.lock").write_text(LOCK, encoding="utf-8")
    outs = _read_or_refused(lambda: parse_dvc_lock_outs(tmp_path, REMOTE), "dvc.yaml")
    assert outs is None or [(o.stage, o.path) for o in outs] == [("build", "final.csv")]


# ---------------------------------------------------------------------------
# A folder list (.dir) in the cache
# ---------------------------------------------------------------------------

def _folder_list(cache: Path, raw: bytes) -> str:
    """``raw`` stored in ``cache`` as dvc stores a folder list: under its own
    md5, so only what it says is wrong with it."""
    md5 = hashlib.md5(raw, usedforsecurity=False).hexdigest() + ".dir"
    path = cache_path_for(cache, md5)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return md5


WHOLE_LIST = json.dumps([{"md5": A, "relpath": "a.csv"}, {"md5": B, "relpath": "b.csv"}]).encode()
BAD_FOLDER_LISTS = {
    "empty": b"",
    "cut inside an entry": WHOLE_LIST[:40],
    "not JSON": b"outs:\n- path: final\n",
    "a mapping": b'{"md5": "x"}',
    "a number": b"3",
    "entries that are strings": b'["a.csv", "b.csv"]',
    "entries that are null": b"[null]",
    "a size that is text": json.dumps([{"md5": A, "relpath": "a.csv", "size": "big"}]).encode(),
    "a size that is infinite": b'[{"md5": "' + A.encode() + b'", "relpath": "a.csv", "size": Infinity}]',
    "Latin-1 bytes": json.dumps([{"md5": A, "relpath": "fin\xe9l.csv"}], ensure_ascii=False).encode("latin-1"),
    "nested too deep to read": b"[" * 100_000,
    "an entry with no hash": json.dumps([{"relpath": "a.csv"}]).encode(),
    "an entry with a null hash": json.dumps([{"md5": None, "relpath": "a.csv"}]).encode(),
    "a hash that climbs out of the cache": json.dumps([{"md5": "../../home/u/notes", "relpath": "a.csv"}]).encode(),
    "a 32-digit number for a hash": b'[{"md5": 12345678901234567890123456789012, "relpath": "a.csv"}]',
    "a path listed twice": json.dumps([{"md5": A, "relpath": "a.csv"}, {"md5": B, "relpath": "a.csv"}]).encode(),
}


@pytest.mark.parametrize("damage", [
    pytest.param(d, marks=_xfail("a folder list whose hash is a 32-digit number, which dvc never writes, is read "
                                 "as a real hash"))
    if d == "a 32-digit number for a hash" else d
    for d in BAD_FOLDER_LISTS
])
def test_folder_list_reader_names_the_bad_list_or_says_it_has_none(tmp_path: Path, damage: str) -> None:
    """A folder list the cache holds under its own md5, so its bytes hash
    right, is refused by its name or read as no usable list (None)."""
    md5 = _folder_list(tmp_path, BAD_FOLDER_LISTS[damage])
    assert _read_or_refused(lambda: read_cached_dir_manifest(tmp_path, md5), md5) is None


def test_folder_list_reader_has_no_list_when_the_bytes_were_changed_in_place(tmp_path: Path) -> None:
    md5 = _folder_list(tmp_path, WHOLE_LIST)
    cache_path_for(tmp_path, md5).write_bytes(WHOLE_LIST.replace(b"b.csv", b"c.csv"))
    assert read_cached_dir_manifest(tmp_path, md5) is None


def test_folder_list_reader_has_no_list_when_a_folder_sits_in_its_place(tmp_path: Path) -> None:
    md5 = f"{A}.dir"
    cache_path_for(tmp_path, md5).mkdir(parents=True)
    assert read_cached_dir_manifest(tmp_path, md5) is None


@pytest.mark.parametrize("damage", ["a hash that climbs out of the cache", "a path listed twice"])
def test_push_scope_names_the_pointer_whose_folder_list_is_bad(tmp_path: Path, damage: str) -> None:
    """The scope reads a folder out's list from the cache: a bad one stops it
    with an error naming the list, never a crash."""
    md5 = _folder_list(tmp_path / ".dvc" / "cache", BAD_FOLDER_LISTS[damage])
    (tmp_path / "final.dvc").write_text(f"outs:\n- md5: {md5}\n  hash: md5\n  path: final\n", encoding="utf-8")
    _refused(lambda: _scope(tmp_path, ["final.dvc"]), md5)


# ---------------------------------------------------------------------------
# An import's pointer, through `mintd data list --imported`
# ---------------------------------------------------------------------------

def _verb(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    """The exit code and everything printed by ``mintd <argv>``, run in this
    process. An exception ``main`` doesn't render leaves it as it is: the
    traceback a user would see."""
    code = cli.main(argv)
    said = capsys.readouterr()
    return code, said.out + said.err


@pytest.fixture
def consumer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project folder, the working directory, with no config of the user's."""
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.yaml").write_text(
        f"registry_url: https://example.com/registry.git\ncache_dir: {(tmp_path / 'cache').as_posix()}\n",
        encoding="utf-8")
    monkeypatch.setenv("MINTD_CONFIG_DIR", str(config))
    project = tmp_path / "project"
    (project / ".dvc").mkdir(parents=True)
    monkeypatch.chdir(project)
    return project


def _write_import(project: Path, raw: bytes, name: str = "final.csv.dvc") -> Path:
    pointer = project / "data" / "imports" / "misc-geography" / name
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_bytes(raw)
    return pointer


DAMAGED_IMPORTS = {
    "empty": b"",
    "cut inside deps": _cut(IMPORT, "deps:\n-"),
    "cut at repo": _cut(IMPORT, "  repo:"),
    "cut at url": _cut(IMPORT, "    url:"),
    "no url": IMPORT.replace(f"    url: {PRODUCER}\n", "").encode(),
    "no producer path": IMPORT.replace("- path: outputs/final.csv\n  repo:", "- repo:").encode(),
    "repo as text": _cut(IMPORT, "  repo:") + b" gone\n" + IMPORT[IMPORT.index("outs:"):].encode(),
    "deps as a mapping": (f"deps:\n  path: outputs/final.csv\n  repo:\n    url: {PRODUCER}\n"
                          "outs:\n- path: final.csv\n").encode(),
    "cut before outs": IMPORT[: IMPORT.index("outs:")].encode(),
    "cut at outs": _cut(IMPORT, "outs:\n"),
    "outs as an empty list": _cut(IMPORT, "outs:") + b" []\n",
    "an out with no path": _cut(IMPORT, "  hash: md5\n"),
    "outs as text": _cut(IMPORT, "outs:") + b" final.csv\n",
    "an out as text": _cut(IMPORT, "outs:\n") + b"- final.csv\n",
    "an open bracket": b"deps: [\n- {path: outputs/final.csv\n",
    "a tab for indentation": b"deps:\n\t- path: outputs/final.csv\n",
    "a merge conflict": f"<<<<<<< HEAD\n{IMPORT}=======\n{IMPORT}>>>>>>> theirs\n".encode(),
    "Latin-1 bytes": IMPORT.replace("outputs/final", "outputs/fin\xe9l").encode("latin-1"),
    "UTF-16 from a Windows editor": IMPORT.encode("utf-16"),
    "a url that is a number": IMPORT.replace(PRODUCER, "3").encode(),
    "a url that is a list": IMPORT.replace(f"url: {PRODUCER}", "url: [a, b]").encode(),
}


@pytest.mark.parametrize("damage", list(DAMAGED_IMPORTS))
def test_listing_imports_names_a_damaged_pointer_and_still_lists_the_rest(
    consumer: Path, capsys: pytest.CaptureFixture[str], damage: str,
) -> None:
    """One damaged pointer under data/imports/: the listing names it, exits
    non-zero and still lists the whole import beside it. An empty file, or one
    cut before `repo:`, is no import's pointer, so it may be left out."""
    _write_import(consumer, IMPORT.replace("final.csv", "whole.csv").encode(), "whole.csv.dvc")
    _write_import(consumer, DAMAGED_IMPORTS[damage])
    code, said = _verb(["data", "list", "--imported"], capsys)
    assert "Traceback" not in said
    assert "whole.csv" in said
    if damage not in ("empty", "cut inside deps"):
        assert code != 0 and "final.csv.dvc" in said
        assert "restore it from git" in said and "then import again" in said and "dvc repro" not in said


@pytest.mark.parametrize("how", ["a folder with a pointer's name", "no permission to read"])
def test_listing_imports_names_a_pointer_it_cannot_open_and_still_lists_the_rest(
    consumer: Path, capsys: pytest.CaptureFixture[str], how: str,
) -> None:
    """A pointer the OS won't let mintd read is named as unreadable; the
    listing exits non-zero and still lists the whole import beside it."""
    _write_import(consumer, IMPORT.replace("final.csv", "whole.csv").encode(), "whole.csv.dvc")
    bad = _write_import(consumer, IMPORT.encode())
    if how == "no permission to read":
        bad.chmod(0)
        if os.access(bad, os.R_OK):
            pytest.skip("this user can read a file with no permission bits")
    else:
        bad.unlink()
        bad.mkdir()
    code, said = _verb(["data", "list", "--imported"], capsys)
    assert "Traceback" not in said and "whole.csv" in said
    assert code != 0 and "final.csv.dvc" in said and "unreadable" in said


def test_listing_imports_says_why_when_the_os_error_carries_no_code(
    consumer: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An OS error raised with a message and no error code has no `strerror`:
    the listing prints its message, never `unreadable: None`."""
    bad = _write_import(consumer, IMPORT.encode())
    read_text = Path.read_text

    def fail_on_the_pointer(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == bad.name:
            raise OSError("the volume went away")
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_on_the_pointer)
    code, said = _verb(["data", "list", "--imported"], capsys)
    assert code != 0 and "final.csv.dvc is cut short or damaged: unreadable: the volume went away" in said


@pytest.mark.parametrize("word", ["no", "NO", "on", "1:30"])
@pytest.mark.parametrize("field", ["the producer's path", "the landed path"])
def test_listing_imports_reads_a_yaml_11_word_as_dvc_wrote_it(
    consumer: Path, capsys: pytest.CaptureFixture[str], field: str, word: str,
) -> None:
    """dvc writes a path like `no` or `1:30` bare, and reads it back as text:
    the listing shows the same text."""
    was, key = {"the producer's path": ("path: outputs/final.csv", "output_path"),
                "the landed path": ("path: final.csv", "local_path")}[field]
    _write_import(consumer, IMPORT.replace(was, f"path: {word}").encode())
    code, said = _verb(["--json", "data", "list", "--imported"], capsys)
    assert code == 0, said
    assert [row[key] for row in json.loads(said)] == [word]


_LOCK_IMPORT = f"""\
schema: '2.0'
stages:
  fetch:
    cmd: python fetch.py
    deps:
    - path: data/raw.csv
      md5: {A}
      repo:
        url: {PRODUCER}
        rev_lock: {IMPORT_REV_LOCK}
"""
DAMAGED_LOCK_IMPORTS = {
    "empty": b"",
    "plain text": b"just some text\n",
    "stages as a number": b"stages: 3\n",
    "stages as a list": b"stages:\n- fetch\n",
    "deps as a number": b"stages:\n  fetch:\n    deps: 3\n",
    "deps as a mapping": _LOCK_IMPORT.replace("    - path: data/raw.csv", "      path: data/raw.csv").encode(),
    "deps as text": b"stages:\n  fetch:\n    deps: data/raw.csv\n",
    "cut at the stage name": _cut(_LOCK_IMPORT, "  fetch:"),
    "cut at deps": _cut(_LOCK_IMPORT, "    deps:"),
    "a dep with no path": _LOCK_IMPORT.replace("    - path: data/raw.csv\n      md5", "    - md5").encode(),
    "cut at repo": _cut(_LOCK_IMPORT, "      repo:"),
    "no url": _LOCK_IMPORT.replace(f"        url: {PRODUCER}\n", "").encode(),
    "repo as text": _cut(_LOCK_IMPORT, "      repo:") + b" gone\n",
    "a tab for indentation": b"stages:\n\tfetch:\n",
    "Latin-1 bytes": _LOCK_IMPORT.replace("fetch.py", "f\xe9tch.py").encode("latin-1"),
    "UTF-16 from a Windows editor": _LOCK_IMPORT.encode("utf-16"),
}


_LOCK_GAPS = {
    "cut at the stage name": "a dvc.lock cut at a stage name is skipped silently: the listing says no imports, exit 0",
    "a dep with no path": "a dvc.lock import with no path is listed with an empty local path, exit 0",
}


@pytest.mark.parametrize("damage", [
    pytest.param(d, marks=_xfail(_LOCK_GAPS[d])) if d in _LOCK_GAPS else d for d in DAMAGED_LOCK_IMPORTS
])
def test_listing_imports_names_a_damaged_lock(consumer: Path, capsys: pytest.CaptureFixture[str], damage: str) -> None:
    """A damaged dvc.lock: the listing names it and exits non-zero, or, for a
    file that records no stage at all, lists no import from it."""
    (consumer / "dvc.lock").write_bytes(DAMAGED_LOCK_IMPORTS[damage])
    code, said = _verb(["data", "list", "--imported"], capsys)
    assert "Traceback" not in said
    if damage not in ("empty", "plain text"):
        assert code != 0 and "dvc.lock" in said
        assert "or move it aside, then run:\n" in said and "dvc repro" in said and "import again" not in said


@pytest.mark.parametrize("as_json", [False, True], ids=["plain", "json"])
def test_listing_only_a_damaged_import_does_not_say_there_are_none(
    consumer: Path, capsys: pytest.CaptureFixture[str], as_json: bool,
) -> None:
    """With nothing but a damaged pointer, the listing exits non-zero and
    never says `no imports`, which would read as a project that has none.
    `--json` still prints an array on stdout, with the file named on stderr.

    Mutation: say `no imports` whatever was damaged -> the plain case reddens.
    """
    _write_import(consumer, DAMAGED_IMPORTS["no url"])
    code = cli.main([*(["--json"] if as_json else []), "data", "list", "--imported"])
    said = capsys.readouterr()
    assert code != 0 and "final.csv.dvc" in said.err
    if as_json:
        assert json.loads(said.out) == []
    else:
        assert "no imports" not in said.out + said.err


# ---------------------------------------------------------------------------
# The enclave manifest, through each verb that reads it
# ---------------------------------------------------------------------------

MANIFEST = ENCLAVE_FIXTURE.read_text(encoding="utf-8")
DAMAGED_MANIFESTS = {
    "empty": b"",
    "cut inside an entry": _cut(MANIFEST, "  - repo: demo-map\n    reg"),
    "an open bracket": b"approved_products: [\n",
    "a tab for indentation": b"enclave_name: my_workspace\napproved_products:\n\t- repo: demo-map\n",
    "a merge conflict": f"<<<<<<< HEAD\n{MANIFEST}=======\n{MANIFEST}>>>>>>> theirs\n".encode(),
    "plain text": b"just some text\n",
    "a list": b"- a\n- b\n",
    "no enclave name": MANIFEST.replace("enclave_name: my_workspace\n", "").encode(),
    "products as text": b'schema_version: "2.0"\nenclave_name: my_workspace\napproved_products: demo-map\n',
    "a product with no pin": MANIFEST.replace(f"    pin: {IMPORT_REV_LOCK}\n", "").encode(),
    "an older schema": MANIFEST.replace('"2.0"', '"1.0"').encode(),
    "Latin-1 bytes": MANIFEST.replace("my_workspace", "m\xff_workspace").encode("latin-1"),
    "UTF-16 from a Windows editor": MANIFEST.encode("utf-16"),
    "a value its type can't hold": MANIFEST.replace("enclave_name: my_workspace", "enclave_name: !!bool x").encode(),
    "an impossible date": MANIFEST.replace("enclave_name: my_workspace", "enclave_name: 2023-02-30").encode(),
}
ENCLAVE_VERBS = {
    "list": ["enclave", "list"],
    "remove": ["enclave", "remove", "demo-map", "--all"],
    "package": ["enclave", "package"],
    "bump": ["enclave", "bump", "demo-map"],
    "pull": ["enclave", "pull"],
}


_NOT_UTF8_TEXT = ("Latin-1 bytes", "UTF-16 from a Windows editor")


@pytest.mark.parametrize("verb", list(ENCLAVE_VERBS))
@pytest.mark.parametrize("damage", list(DAMAGED_MANIFESTS))
def test_enclave_verb_names_the_damaged_manifest(
    consumer: Path, capsys: pytest.CaptureFixture[str], damage: str, verb: str,
) -> None:
    """Each verb stops with one error that names enclave_manifest.yaml, exit
    non-zero, and leaves the file as it was."""
    manifest = consumer / "enclave_manifest.yaml"
    manifest.write_bytes(DAMAGED_MANIFESTS[damage])
    code, said = _verb(ENCLAVE_VERBS[verb], capsys)
    assert code != 0 and "Traceback" not in said
    assert "enclave_manifest.yaml" in said, said
    assert manifest.read_bytes() == DAMAGED_MANIFESTS[damage]


@pytest.mark.parametrize("damage", list(DAMAGED_MANIFESTS))
def test_check_reports_the_damaged_manifest_as_a_finding(consumer: Path, damage: str) -> None:
    (consumer / "metadata.json").write_bytes(MINIMAL_METADATA.read_bytes())
    (consumer / "enclave_manifest.yaml").write_bytes(DAMAGED_MANIFESTS[damage])
    findings = check_project(consumer)
    assert [f.kind for f in findings if "enclave_manifest.yaml" in f.message and f.severity == "error"]


DAMAGED_TRANSFERS = {
    "empty": b"",
    "an open bracket": b"entries: [\n",
    "plain text": b"just some text\n",
    "a list": b"- a\n- b\n",
    "entries as text": b"enclave_name: my_workspace\nentries: demo-map\n",
    "Latin-1 bytes": b"enclave_name: m\xff_workspace\n",
    "UTF-16 from a Windows editor": "enclave_name: my_workspace\n".encode("utf-16"),
}


@pytest.mark.parametrize("damage", [
    pytest.param(d, marks=_xfail(
        "a _transfer_manifest.yaml that isn't UTF-8 ends 'mintd enclave verify' in a UnicodeDecodeError traceback"
        if d in _NOT_UTF8_TEXT else
        "a damaged _transfer_manifest.yaml stops 'mintd enclave verify' with pydantic's or the YAML parser's words, "
        "and the file isn't named"))
    for d in DAMAGED_TRANSFERS
])
def test_enclave_verify_names_the_damaged_transfer_manifest(tmp_path: Path, damage: str) -> None:
    extracted = tmp_path / "transfer"
    extracted.mkdir()
    (extracted / "_transfer_manifest.yaml").write_bytes(DAMAGED_TRANSFERS[damage])
    manifest = tmp_path / "enclave_manifest.yaml"
    manifest.write_text(MANIFEST, encoding="utf-8")
    _refused(lambda: enclave_verify(extracted_dir=extracted, manifest_path=manifest), "_transfer_manifest.yaml")
    assert manifest.read_text(encoding="utf-8") == MANIFEST


# ---------------------------------------------------------------------------
# metadata.json, through `mintd check`
# ---------------------------------------------------------------------------

METADATA = MINIMAL_METADATA.read_text(encoding="utf-8")
DAMAGED_METADATA = {
    "empty": b"",
    "cut inside a value": _cut(METADATA, '"name": "test_'),
    "a list": b"[1, 2]\n",
    "a number": b"3\n",
    "YAML": b"project:\n  name: test_project\n",
    "a merge conflict": f"<<<<<<< HEAD\n{METADATA}=======\n{METADATA}>>>>>>> theirs\n".encode(),
    "Latin-1 bytes": METADATA.replace('"description": ""', '"description": "caf\xe9"', 1).encode("latin-1"),
    "UTF-16 from a Windows editor": METADATA.encode("utf-16"),
    "UTF-8 with a byte-order mark": METADATA.encode("utf-8-sig"),
    "nested too deep to read": b"[" * 100_000,
}


def _metadata_cells(what: str) -> list[Any]:
    symptom = {
        "Latin-1 bytes": f"a metadata.json saved in another encoding {what} a UnicodeDecodeError",
        "UTF-16 from a Windows editor": f"a metadata.json saved in another encoding {what} a UnicodeDecodeError",
        "nested too deep to read": f"a metadata.json nested too deep to read {what} a RecursionError",
    }
    return [pytest.param(d, marks=_xfail(symptom[d])) if d in symptom else d for d in DAMAGED_METADATA]


@pytest.mark.parametrize("damage", _metadata_cells("ends 'mintd check' in a traceback:"))
def test_check_names_the_damaged_metadata_file(
    consumer: Path, capsys: pytest.CaptureFixture[str], damage: str,
) -> None:
    """`mintd check` exits non-zero with a finding that names metadata.json."""
    (consumer / "metadata.json").write_bytes(DAMAGED_METADATA[damage])
    code, said = _verb(["check", "--local"], capsys)
    assert code != 0 and "Traceback" not in said
    assert "metadata.json" in said, said


@pytest.mark.parametrize("damage", _metadata_cells(
    "makes the storage read that push, release and import run raise"))
def test_storage_inspection_names_or_reads_past_a_damaged_metadata_file(tmp_path: Path, damage: str) -> None:
    """The storage state is read before `check` has screened metadata.json,
    and by other verbs: a damaged file is refused by name, or is one that
    declares no storage."""
    (tmp_path / "metadata.json").write_bytes(DAMAGED_METADATA[damage])
    _read_or_refused(lambda: inspect_storage(tmp_path), "metadata.json")


# ---------------------------------------------------------------------------
# A catalog entry
# ---------------------------------------------------------------------------

ENTRY = "project:\n  name: misc-geography\n  type: data\nrepository:\n  github_url: " + PRODUCER + "\n"
UNREADABLE_ENTRIES = {
    "an open bracket": "project: [\n",
    "a tab for indentation": "project:\n\tname: misc-geography\n",
    "a merge conflict": f"<<<<<<< HEAD\n{ENTRY}=======\n{ENTRY}>>>>>>> theirs\n",
    "plain text": "just some text\n",
    "a list": "- a\n- b\n",
}


@pytest.mark.parametrize("damage", list(UNREADABLE_ENTRIES))
def test_catalog_reader_refuses_an_unreadable_entry_by_name(damage: str) -> None:
    source = Path("catalog/data/misc-geography.yaml")
    _refused(lambda: deserialize(UNREADABLE_ENTRIES[damage], source=source), "misc-geography.yaml")


@pytest.mark.parametrize("entry", [
    "project:\n  name: misc-geography\n",
    "project:\n  name: misc-geography\nrepository:\n",
    "project:\n  name: misc-geography\nrepository: gone\n",
    "project:\n  name: misc-geography\nrepository:\n  github_url:\n",
    "project:\n  name: misc-geography\nrepository:\n  github_url: 3\n",
    "project:\n  name: misc-geography\nrepository:\n  github_url: [a, b]\n",
    "",
], ids=["no repository", "an empty repository", "repository as text", "a null url", "a number", "a list", "empty"])
def test_catalog_entry_with_no_repository_url_reads_as_having_none(entry: str) -> None:
    """An entry is someone else's file, so a missing or wrong-typed URL is
    read as none: the verb that needs one says so (below)."""
    assert deserialize(entry, source="catalog/data/misc-geography.yaml").repo_url == ""


def test_subscribing_to_a_catalog_entry_with_no_repository_url_says_which_entry(tmp_path: Path) -> None:
    """`enclave add` on an entry whose repository URL is blank stops naming
    the entry and the field, and writes no manifest. It stops with a
    ValueError, which `mintd enclave add` renders as its one error line."""
    client = InMemoryCatalogClient()
    data = json.loads(METADATA)
    data["project"]["name"] = "misc-geography"
    data["repository"]["github_url"] = ""
    client.register(Metadata.model_validate(data))
    manifest = tmp_path / "enclave_manifest.yaml"
    with pytest.raises(ValueError, match=r"catalog entry 'misc-geography' has no repository\.github_url"):
        enclave_add(client, manifest_path=manifest, name="misc-geography", pin=IMPORT_REV_LOCK)
    assert not manifest.exists()
