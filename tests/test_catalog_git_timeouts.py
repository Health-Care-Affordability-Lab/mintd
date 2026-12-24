"""The catalog's own git calls follow the config's `timeouts`: with a catalog server that takes the connection and
never answers, `mintd registry sync` stops at `timeouts.fast` (a fetch into an existing clone) or at
`timeouts.transfer` (the first clone), not at a fixed 30 s or with no cap at all. `--timeout` on `mintd clone` and
`mintd import` takes the place of `timeouts.transfer` for that clone too.

Each runs `mintd` in its own process, so a cap that doesn't hold fails the test at its own deadline instead of
hanging the suite. Mutation: the catalog client built without the config's timeouts -> all red."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests._harness.git import _git


@pytest.fixture
def silent_url(request: pytest.FixtureRequest) -> str:
    """A git URL whose server completes each connection and never reads or answers."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    request.addfinalizer(sock.close)
    return f"http://127.0.0.1:{sock.getsockname()[1]}/lab/registry.git"


def _mintd(tmp_path: Path, url: str, timeouts: str, *argv: str) -> tuple[subprocess.CompletedProcess[str], float]:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        f"registry_url: '{url}'\ncache_dir: '{tmp_path / 'cache'}'\ntimeouts:\n  {timeouts}\n", encoding="utf-8"
    )
    env = {**os.environ, "MINTD_CONFIG_DIR": str(config_dir), "GIT_TERMINAL_PROMPT": "0",
           "AWS_SHARED_CREDENTIALS_FILE": ""}  # clone and import look there for a [mintd] profile
    started = time.monotonic()
    r = subprocess.run([sys.executable, "-m", "mintd", *argv], cwd=tmp_path, env=env, capture_output=True, text=True,
                       timeout=20)
    return r, time.monotonic() - started


@pytest.mark.xfail(
    sys.platform == "win32", strict=True, raises=subprocess.TimeoutExpired,
    reason="on Windows mintd stops git at the cap, then waits for a helper git leaves holding the output open",
)
def test_a_catalog_fetch_stops_at_timeouts_fast(tmp_path: Path, silent_url: str) -> None:
    clone = tmp_path / "cache" / "registry"
    clone.mkdir(parents=True)
    _git(["init", "-q", "-b", "main"], clone)
    _git(["commit", "-q", "--allow-empty", "-m", "catalog"], clone)
    _git(["remote", "add", "origin", silent_url], clone)

    r, took = _mintd(tmp_path, silent_url, "fast: 2", "registry", "sync")

    assert r.returncode != 0
    assert "git fetch origin" in r.stderr and "timed out after 2.0s" in r.stderr, r.stderr
    assert took < 15, f"{took:.1f} s"


def test_a_catalog_clone_stops_at_timeouts_transfer(tmp_path: Path, silent_url: str) -> None:
    r, took = _mintd(tmp_path, silent_url, "transfer: 2", "registry", "sync")

    assert r.returncode != 0
    assert "wall timeout of 2.0s" in r.stderr and "matching timeouts: entry" in r.stderr, r.stderr
    assert took < 15, f"{took:.1f} s"


@pytest.mark.parametrize("verb", ["clone", "import"])
def test_the_timeout_flag_reaches_the_catalogs_clone(tmp_path: Path, silent_url: str, verb: str) -> None:
    """Mutation: `mintd clone` builds the catalog client from the config without the flag -> its case stops at 1 s."""
    (tmp_path / ".dvc").mkdir()  # import runs only inside a project

    r, _ = _mintd(tmp_path, silent_url, "transfer: 1", verb, "demo", "--timeout", "2")

    assert r.returncode != 0
    assert "wall timeout of 2.0s" in r.stderr, r.stderr
