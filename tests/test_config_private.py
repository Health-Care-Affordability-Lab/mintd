"""The config file can hold a token, so only its owner may read it."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any, Callable

import pytest

from mintd.config_ops import apply_from_file, apply_migrate_v1, apply_set_updates, interactive_setup
from tests.test_config_ops import _scripted_prompt

URL = "https://example.com/r.git"

WRITERS: dict[str, Callable[[Path, Path], Any]] = {
    "--set": lambda target, tmp: apply_set_updates(target, [("registry_url", URL)]),
    "--from": lambda target, tmp: apply_from_file(target, str(_source(tmp, f"registry_url: {URL}\n"))),
    "--migrate-v1": lambda target, tmp: apply_migrate_v1(target, str(_source(tmp, f"registry:\n  url: {URL}\n"))),
    "setup": lambda target, tmp: interactive_setup(
        target, prompt_fn=_scripted_prompt(URL), aws_credentials_path=tmp / "aws-credentials",
    ),
}


def _source(tmp: Path, text: str) -> Path:
    source = tmp / "source.yaml"
    source.write_text(text, encoding="utf-8")
    return source


def _mode(path: Path) -> str:
    return f"{stat.S_IMODE(path.stat().st_mode):o}"


@pytest.fixture
def umask_022():
    """The usual umask, under which a file written with the default mode is 644 and readable by every account."""
    old = os.umask(0o022)
    yield
    os.umask(old)


@pytest.mark.skipif(os.name == "nt", reason="no POSIX modes: the file takes its folder's access rules")
@pytest.mark.parametrize("existing", [False, True], ids=["new", "was-644"])
@pytest.mark.parametrize("writer", sorted(WRITERS))
def test_every_config_write_leaves_the_file_readable_by_its_owner_only(
    writer: str, existing: bool, tmp_path: Path, umask_022: None,
) -> None:
    """A `registry_url` can carry a token, and on a shared machine another account could read a 644 config. Each
    writer leaves the file 0600, narrows one an older mintd left 644, and makes the folder 0700 when it makes it.
    A folder that was there keeps its mode: `MINTD_CONFIG_DIR` may name one the user shares. Mutations: write the
    file with the default mode; make the folder with it; chmod a folder that was there."""
    folder = tmp_path / "mintd"
    target = folder / "config.yaml"
    if existing:
        folder.mkdir(mode=0o755)
        target.write_text("author: someone\n", encoding="utf-8")
        target.chmod(0o644)

    WRITERS[writer](target, tmp_path)

    assert (_mode(target), _mode(folder)) == ("600", "755" if existing else "700")
