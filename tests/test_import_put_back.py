"""A `--bump` or an `import --force` that fails leaves the import it was replacing as it was: files, pointer and
git's index, on a full disk and with a read-only pointer too, and says what went wrong first.

Both verbs run on one project, a real git repository with the import committed. dvc is a stand-in that fails where
the case says; the disk is full while the partial download is there, or for good.
"""

from __future__ import annotations

import errno
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mintd._dvc_ops import DvcOpError
from mintd._registry_git_ops import SubprocessRegistryGitOps
from mintd.catalog import InMemoryCatalogClient
from mintd.check import CheckFinding
from mintd.data import StaleBackupExists, UndeliverableImport, bump_import, import_product
from mintd.model import Metadata
from tests._enclave_fixtures import MINIMAL_METADATA
from tests._fakes.dvc_ops import _FakeDvcOps
from tests._fakes.reporter import RecordingReporter
from tests._harness.git import _git

OUT = "outputs/core_rows"
PIN = "a" * 40
HEAD = "b" * 40


class _Dvc(_FakeDvcOps):
    """dvc that fails: `before` it touches the pointer, or `after` it rewrote and staged it, each with a partial
    download left behind; or that lands `nothing`, exits 0, and has rewritten and staged the pointer."""

    def __init__(self, fails: str, *, on_failure: Callable[[], None] = lambda: None) -> None:
        super().__init__()
        self.fails, self.on_failure = fails, on_failure
        if fails == "nothing":
            self.import_lands_nothing = {OUT}

    def import_(self, *, dest: Path, **kwargs: Any) -> Path:  # type: ignore[override]
        pointer = dest.with_name(dest.name + ".dvc")
        if self.fails != "before":
            mode = pointer.stat().st_mode
            text = pointer.read_bytes()
            pointer.unlink()  # so a read-only one can be rewritten
            super().import_(dest=dest, **kwargs)
            assert pointer.read_bytes() != text
            _git(["add", "--", pointer.name], cwd=pointer.parent)  # core.autostage
            pointer.chmod(mode)
        if self.fails != "nothing":
            dest.mkdir(exist_ok=True)
            (dest / "partial").write_bytes(b"half")
        self.on_failure()
        if self.fails != "nothing":
            raise DvcOpError("dvc import failed (exit 1): the transfer was cut")
        return pointer


@pytest.fixture(params=["bump", "force"])
def project(request, tmp_path: Path) -> SimpleNamespace:
    """An import, committed, and `run(dvc)`: the verb over it. `state()` is what a failure must not change."""
    producer = str(tmp_path / "no-such-producer")
    root = tmp_path / "project"
    dest = root / "data" / "imports" / "data_demo-map" / OUT
    dest.mkdir(parents=True)
    (dest / "rows.csv").write_bytes(b"old\n")
    (root / ".dvc").mkdir()
    pointer = dest.with_name("core_rows.dvc")
    pointer.write_bytes(
        f"outs:\r\n- md5: {'f' * 32}\r\n  path: core_rows\r\ndeps:\r\n- path: {OUT}/\r\n  repo:\r\n    url: {producer}\r\n"
        f"    rev_lock: {PIN}\r\n# caf\xe9\r\n".encode("utf-8")
    )
    (pointer.parent / ".gitignore").write_text("/core_rows\n", encoding="utf-8")
    _git(["init", "-q", "-b", "main"], cwd=root)
    _git(["add", "-A"], cwd=root)
    _git(["commit", "-q", "-m", "import"], cwd=root)

    meta = json.loads(MINIMAL_METADATA.read_text(encoding="utf-8"))
    meta["project"].update(name="demo-map", full_name="data_demo-map")
    meta["repository"]["github_url"] = producer
    client = InMemoryCatalogClient()
    client.register(Metadata.model_validate(meta))
    reporter = RecordingReporter()
    git: dict[str, Any] = {"registry_git_ops": SubprocessRegistryGitOps(), "reporter": reporter}

    def run(dvc: _FakeDvcOps) -> None:
        if request.param == "force":
            import_product(client, dvc, "demo-map", cwd=root, dest_root=root / "data" / "imports", path=[f"{OUT}/"],
                           force=True, **git)
            return
        drift = CheckFinding(severity="warning", section="consumer", message="moved", source=pointer, kind="drift")
        bump_import(client, dvc, project_path=root, name="demo-map", check_findings=[drift],
                    producer_view_factory=lambda repo: (SimpleNamespace(), HEAD), **git)  # type: ignore[arg-type]

    def state() -> tuple[Any, ...]:
        return (
            pointer.read_bytes(), {p.name: p.read_bytes() for p in dest.iterdir()},
            _git(["ls-files", "--stage"], cwd=root), sorted(p.name for p in pointer.parent.iterdir()),
        )

    return SimpleNamespace(run=run, state=state, root=root, dest=dest, pointer=pointer, reporter=reporter)


@pytest.fixture
def full_disk(project, monkeypatch) -> Callable[[Callable[[], bool]], None]:
    """`full_disk(when)`: from now on an open for writing empties the file, as it does, then fails while `when()`."""
    real = io.open

    def start(when: Callable[[], bool]) -> None:
        def opened(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            f = real(file, mode, *args, **kwargs)
            if set(mode) & set("wxa+") and when():
                f.close()
                raise OSError(errno.ENOSPC, "No space left on device")
            return f

        monkeypatch.setattr(io, "open", opened)

    return start


@pytest.mark.parametrize("fails", ["before", "after"])
def test_a_disk_the_download_filled_gets_everything_back(project, full_disk, fails: str) -> None:
    """The partial download filled the disk. The old files go back first, which frees it, and then the pointer.

    Mutation: put the pointer back before the files -> `after` keeps dvc's pointer, with a warning."""
    old = project.state()

    with pytest.raises(DvcOpError, match="the transfer was cut"):
        project.run(_Dvc(fails, on_failure=lambda: full_disk(lambda: (project.dest / "partial").exists())))

    assert project.state() == old
    assert project.reporter.events_of("warn") == []


def test_a_pointer_dvc_never_touched_is_not_written(project, full_disk) -> None:
    """Mutation: write the pointer whatever it holds -> a warning about a pointer nothing is wrong with."""
    old = project.state()

    with pytest.raises(DvcOpError, match="the transfer was cut"):
        project.run(_Dvc("before", on_failure=lambda: full_disk(lambda: True)))

    assert project.state() == old
    assert project.reporter.events_of("warn") == []


@pytest.mark.parametrize("fails", ["before", "after", "nothing"])
def test_a_read_only_pointer_is_put_back(project, fails: str) -> None:
    """Mutation: write the pointer in place -> `PermissionError` hides why the import failed."""
    if sys.platform == "win32":
        pytest.skip("Windows replaces no read-only file")
    project.pointer.chmod(0o444)
    old = project.state()

    with pytest.raises(UndeliverableImport if fails == "nothing" else DvcOpError):
        project.run(_Dvc(fails))

    assert project.state() == old
    assert project.reporter.events_of("warn") == []


@pytest.mark.parametrize("held", ["committed", "staged", "untracked"])
@pytest.mark.parametrize("fails", ["after", "nothing"])
def test_a_pointer_that_cannot_be_put_back_is_named_and_left_whole(project, full_disk, fails, held) -> None:
    """The disk stays full. The error is still the import's own, git's index is still put back, and one warning
    names the pointer and both ways to get it back: git's committed copy, and for a pointer that was never
    committed (`staged`: over an older one in HEAD) importing its commit again.

    Mutations: let the `OSError` out -> it hides the import's error; restore the index only after a pointer that
    went back -> the rejected pointer stays staged; write in place -> the pointer is empty; drop the warning."""
    if held == "staged":
        _git(["reset", "-q"], cwd=project.root)
        now_staged = project.pointer.read_bytes()
        project.pointer.write_bytes(now_staged.replace(PIN.encode(), b"0" * 40))
        _git(["commit", "-q", "-am", "an older import"], cwd=project.root)
        project.pointer.write_bytes(now_staged)
        _git(["add", "--", project.pointer.name], cwd=project.pointer.parent)
    if held == "untracked":
        _git(["rm", "-q", "--cached", "--", project.pointer.name], cwd=project.pointer.parent)
    old = project.state()

    with pytest.raises(UndeliverableImport if fails == "nothing" else DvcOpError):
        project.run(_Dvc(fails, on_failure=lambda: full_disk(lambda: True)))

    now = project.state()
    assert now[1:] == old[1:], "the files, git's index and the folder, with no temporary file left"
    assert now[0].startswith(b"outs:") and b"rev_lock" in now[0], "dvc's pointer, whole"
    [(_, message, *_rest)] = project.reporter.events_of("warn")
    assert project.pointer.name in message and "No space left on device" in message
    assert "The files beside it are the old ones" in message
    assert "never committed" in message and f"--rev {PIN} --force" in message
    command = message[message.index("git checkout HEAD -- "):].partition(" (or")[0]
    if held == "committed":
        subprocess.run(shlex.split(command), check=True, cwd=project.root)
        assert project.pointer.read_bytes() == old[0]


def test_ctrl_c_while_the_pointer_goes_back_warns_and_restores_the_index(project, monkeypatch) -> None:
    """The old files are back and the pointer is not, so the same warning says so.

    Mutations: restore the index outside `finally` -> the rejected pointer stays staged; warn on `OSError` only ->
    no warning; print the bare exception -> empty brackets; swallow the interrupt -> the import's error instead."""
    old, real = project.state(), os.replace

    def interrupted(src: Any, dst: Any, **kwargs: Any) -> None:
        if Path(dst).name == project.pointer.name:
            raise KeyboardInterrupt
        real(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", interrupted)
    with pytest.raises(KeyboardInterrupt):
        project.run(_Dvc("after"))

    assert project.state()[1:] == old[1:]
    [(_, message, *_rest)] = project.reporter.events_of("warn")
    assert project.pointer.name in message and "(interrupted)" in message and "git checkout HEAD -- " in message


def test_ctrl_c_while_the_old_copy_is_deleted_keeps_the_new_import(project, monkeypatch) -> None:
    """The new files landed, so the new pointer stays, on disk and in git's index.

    Mutation, one for each verb: drop its `landed.append(True)` -> the old pointer is beside the new files."""
    real = shutil.rmtree

    def interrupted(path: Any, *args: Any, **kwargs: Any) -> None:
        if Path(path).name.endswith(".mintd-bump-backup"):
            raise KeyboardInterrupt
        real(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", interrupted)
    wrote: list[bytes] = []

    class _Lands(_FakeDvcOps):
        def import_(self, **kwargs: Any) -> Path:  # type: ignore[override]
            pointer = super().import_(**kwargs)
            _git(["add", "--", pointer.name], cwd=pointer.parent)  # core.autostage
            wrote.append(pointer.read_bytes())
            return pointer

    with pytest.raises(KeyboardInterrupt):
        project.run(_Lands())

    assert (project.dest / "payload").is_file()
    assert [project.pointer.read_bytes()] == wrote
    assert _git(["diff", "--name-only"], cwd=project.root) == "", "git's index holds the new pointer"
    assert not [e for e in project.reporter.events_of("warn") if "could not" in e[1]]


@pytest.mark.parametrize("ends", ["fails", "ctrl-c", "ctrl-c-in-the-put-back", "lands-nothing"])
def test_files_a_failed_import_leaves_where_no_data_was_are_named_and_kept(project, monkeypatch, ends) -> None:
    """The import's data was never pulled, so there is no old copy to put back and the download stays. Nothing is
    deleted; one warning names the folder. An import that left no file has nothing to name.

    Mutations: drop the warning; give it whether or not a file is there -> `lands-nothing` warns; give it when there
    was an old copy -> every other test here that wants no warning."""
    shutil.rmtree(project.dest)
    pointer, real = project.pointer.read_bytes(), os.replace

    def interrupt() -> None:
        raise KeyboardInterrupt

    def interrupted(src: Any, dst: Any, **kwargs: Any) -> None:
        if Path(dst).name == project.pointer.name:
            raise KeyboardInterrupt
        real(src, dst, **kwargs)

    if ends == "ctrl-c-in-the-put-back":
        monkeypatch.setattr(os, "replace", interrupted)
    dvc = _Dvc("nothing" if ends == "lands-nothing" else "after", **{"on_failure": interrupt} if ends == "ctrl-c" else {})
    with pytest.raises((DvcOpError, UndeliverableImport, KeyboardInterrupt)):
        project.run(dvc)

    warned = [e[1] for e in project.reporter.events_of("warn")]
    left = [w for w in warned if "from the import that failed" in w]
    if ends == "lands-nothing":
        assert warned == []
        return
    assert (project.dest / "partial").read_bytes() == b"half"
    assert len(left) == 1 and str(project.dest) in left[0] and "before the next 'mintd data pull'" in left[0]
    assert not any("are the old ones" in w for w in warned), "there are no old files"
    assert (project.pointer.read_bytes() == pointer) == (ends != "ctrl-c-in-the-put-back")


def test_a_backup_an_earlier_run_left_is_refused_and_nothing_changes(project) -> None:
    """Git's index file too, byte for byte: what it holds is what it held, so nothing is put back.

    Mutation: restore the index without comparing it first -> git rewrites the file."""
    project.dest.with_name("core_rows.mintd-bump-backup").mkdir()
    old, index = project.state(), (project.root / ".git" / "index").read_bytes()
    dvc = _FakeDvcOps()

    with pytest.raises(StaleBackupExists):
        project.run(dvc)

    assert dvc.calls == []
    assert (project.root / ".git" / "index").read_bytes() == index
    assert project.state() == old


def test_a_pointer_that_is_a_link_stays_one(project) -> None:
    """Mutation: rename over the link, not what it points to -> the pointer is a plain file afterwards."""
    if sys.platform == "win32":
        pytest.skip("making a link needs a privilege on Windows")
    real = project.pointer.with_name("kept.txt")
    project.pointer.rename(real)
    project.pointer.symlink_to(real.name)
    before = real.read_bytes()

    class _ThroughTheLink(_FakeDvcOps):
        def import_(self, **kwargs: Any) -> Path:  # type: ignore[override]
            super().import_(**kwargs)
            raise DvcOpError("dvc import failed (exit 1): the transfer was cut")

    with pytest.raises(DvcOpError):
        project.run(_ThroughTheLink())

    assert project.pointer.is_symlink() and real.read_bytes() == before
