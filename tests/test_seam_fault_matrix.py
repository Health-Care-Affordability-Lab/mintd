"""The seam fault matrix: what each verb says and leaves behind when S3 or a producer's git fails.

Each cell runs one command through ``cli.main`` while one seam meets one fault, and holds the command to the
same four things: it exits non-zero, it prints no ✓, it reports exactly one error, which names the real cause,
and it leaves the workspace as it was. Its advice must fit the fault too: `gh auth` is the first thing to
check only when GitHub refused the account, never when S3 failed or a producer's server didn't answer.

The S3 half runs mintd's own S3 code (``mintd._s3`` and its callers) against moto. A fault is either served
from a botocore ``before-send`` hook (``tests/_harness/s3_faults.serve_fault``), so botocore's own code raises
what mintd sees, or it is the state of the bucket (a key or a version that is gone, a version that holds
other bytes). dvc is the fake from ``tests/_fakes``: a cell is about the requests mintd sends itself.

The git half replaces ``subprocess.run`` under ``mintd._producer_git_ops`` with a git that fails the way real
git does: the stderr lines are git 2.48.1's, captured against a local HTTP server that refused, answered 403
or 503, closed mid-reply, or sent a page that isn't git's protocol. ``clone`` reaches the producer through the
registry's git instead, so its cells stand in at ``mintd._subprocess.run_streaming``, and its timeout is that
runner's own cap, ``timeouts.transfer``.

Cells the matrix leaves out, because the verb never meets that seam there:

- ``import`` and ``import --bump`` on S3: ``dvc import`` does the transfer, not ``mintd._s3``.
- ``push`` and ``check`` on a truncated body: they ask S3 about a version and download nothing. Their
  ``wrong-bytes`` cell is a pinned version that holds other bytes.
- ``push`` with S3 failing from the start, on anything but a 403: mintd asks S3 what is already there, a 403
  stops the push before dvc uploads (the ``push-start`` cell), and after any other fault it goes on to
  ``dvc push``, whose upload is dvc's to fail and the fake's to stand in for.
- ``pull`` on a producer's git: only the import-rescue lane reads it, after ``dvc pull`` has already failed.
- ``push`` on a producer's git: it never reads one.
- plain ``check`` on a producer's git: only ``check --upgrades`` reads it, and reports a producer it can't
  reach as a warning, so those cells hold the line and the workspace, not the exit code.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from mintd import _subprocess, cli
from mintd._dvc_state import cache_path_for
from mintd.catalog import InMemoryCatalogClient
from mintd.model import Metadata
from tests._dvc_fixtures import BUCKET, IMPORT_REV_LOCK, MINIMAL_METADATA, PREFIX, REMOTE, stage_dvc_project
from tests._fakes.dvc_ops import _FakeDvcOps
from tests._harness.access import REAL_RUN, is_access_check
from tests._harness.expect import snapshot
from tests._harness.git import _git
from tests._harness.s3_faults import S3_FAULTS, serve_fault

NAME = "misc-geography"
DATA = b"county,fips\nAlameda,06001\n"
OUT = "data/x.csv"
KEY = f"{PREFIX}{OUT}"


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _text(capsys: pytest.CaptureFixture[str]) -> str:
    captured = capsys.readouterr()
    return captured.out + captured.err


def _errors(text: str, mark: str = "error") -> list[str]:
    """Each error the output reports, as one string: the reporter's ``error:`` with the lines its message
    runs on to (git's own, when it quotes them), or a finding of check's. ``mark="warning"`` reads
    warnings the same way."""
    found: list[str] = []
    open_ = False
    for line in text.splitlines():
        if line.startswith(f"{mark}: ") or f"[{mark}]" in line:
            found.append(line)
            open_ = line.startswith(f"{mark}: ")
        elif open_ and line.strip() and not re.match(r"\s*(hint|error|warning): ", line):
            found[-1] += "\n" + line
        else:
            open_ = False
    return found


def _assert_fails_naming(text: str, rc: int, cause: str, *, summary: str | None = None,
                         mark: str = "error") -> None:
    """Non-zero, no ✓, no traceback, and exactly one error, which names the cause. ``summary`` starts the
    one other error line a verb may print: its own closing count of what failed. With ``mark="warning"``
    the verb reports the fault as a warning by design, so it is one warning, no error, and any exit code."""
    assert rc != 0 or mark == "warning", text
    assert "✓" not in text and "no issues found" not in text, text
    assert "Traceback" not in text, text
    errors = [line for line in _errors(text, mark) if summary is None or not line.startswith(summary)]
    assert len(errors) == 1, f"{len(errors)} {mark}s, not 1:\n{text}"
    assert re.search(cause, errors[0], re.IGNORECASE), f"the {mark} doesn't name the cause ({cause}):\n{text}"
    assert mark == "error" or not _errors(text), text


class _Ran:
    """One command's exit code and what it left: ``changed`` is every path, ref or index entry that
    differs from before, and ``met`` the requests or git commands the fault met."""

    def __init__(self, rc: int, before: dict[str, str], after: dict[str, str], met: list | None) -> None:
        self.rc, self.met = rc, met
        self.changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))


# --------------------------------------------------------------------------- the S3 seam

#: What an error line must say for each fault, whatever the wording.
S3_CAUSE = {
    "refused": r"could not connect|connection refused|didn't answer",
    "connect-timeout": r"timeout|timed out|didn't answer",
    "read-timeout": r"timeout|timed out|didn't answer",
    "403": r"403|access ?denied|S3 refused",
    "5xx": r"503|5xx|server error|slow ?down|unavailable",
    "NoSuchKey": r"404|no such (key|version)|isn't at its key|not on S3",
    "NoSuchVersion": r"404|no such version|isn't at its key|not on S3",
    "truncated": r"cut short|incomplete|truncat|fewer bytes",
    "wrong-bytes": r"md5|other bytes|checksum|mismatch",
}
S3_FAULT_NAMES = [*S3_FAULTS, "NoSuchKey", "NoSuchVersion"]
#: The same faults met by the download alone, after every question about the bucket and the version was answered.
ON_DOWNLOAD = " on download"
DOWNLOAD_FAULT_NAMES = [f + ON_DOWNLOAD for f in ("refused", "read-timeout", "403", "5xx")]


def _pointer(proj: Path, version_id: str | None) -> None:
    """``data/x.csv.dvc`` as dvc writes it for ``DATA``, pinned to ``version_id`` when given."""
    rec: dict = {"md5": _md5(DATA), "size": len(DATA), "hash": "md5", "path": "x.csv"}
    if version_id:
        rec["cloud"] = {REMOTE: {"etag": _md5(DATA), "version_id": version_id}}
    (proj / "data").mkdir(exist_ok=True)
    (proj / f"{OUT}.dvc").write_text(yaml.safe_dump({"outs": [rec]}, sort_keys=False), encoding="utf-8")


def _product(tmp_path: Path, s3, *, stored: bytes = DATA) -> Path:
    """A published product, committed: ``data/x.csv`` on the versioned bucket (holding ``stored``) and its
    pointer pinned to that version. The file is in neither the workspace nor the cache."""
    proj = tmp_path / NAME
    proj.mkdir()
    _git(["init", "-q", "-b", "main"], cwd=proj)
    for key, value in (("user.email", "test@mintd"), ("user.name", "test"), ("commit.gpgsign", "false")):
        _git(["config", key, value], cwd=proj)
    meta = stage_dvc_project(proj, declared=(OUT,))
    doc = json.loads(meta.read_text(encoding="utf-8"))
    doc["project"].update(name=NAME, full_name=f"data_{NAME}")
    doc["repository"]["github_url"] = str(proj)
    meta.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    (proj / ".gitignore").write_text(f"/{OUT}\n/.dvc/cache/\n/.dvc/tmp/\n", encoding="utf-8")
    _pointer(proj, s3.put_object(Bucket=BUCKET, Key=KEY, Body=stored)["VersionId"])
    _git(["add", "-A"], cwd=proj)
    _git(["commit", "-q", "-m", "track"], cwd=proj)
    return proj


def _stored(fault: str | None) -> bytes:
    """What the pinned version holds, for a verb that asks S3 about a version and downloads nothing: with
    ``wrong-bytes``, other bytes of the same length."""
    return b"\0" * len(DATA) if fault == "wrong-bytes" else DATA


def _break_s3(s3, fault: str) -> list[str] | None:
    """From here on S3 fails as ``fault`` says. The list of requests the fault met, for a served one."""
    versions = s3.list_object_versions(Bucket=BUCKET, Prefix=KEY).get("Versions", [])
    if fault == "NoSuchVersion":  # the key lives on, at another version
        s3.put_object(Bucket=BUCKET, Key=KEY, Body=DATA)
    if fault in ("NoSuchKey", "NoSuchVersion"):
        for version in versions:
            s3.delete_object(Bucket=BUCKET, Key=KEY, VersionId=version["VersionId"])
        return None
    return serve_fault(s3, fault.removesuffix(ON_DOWNLOAD), size=len(DATA), downloads_only=fault.endswith(ON_DOWNLOAD))


def _configure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **settings) -> None:
    """mintd's config file for this test: its cache under ``tmp_path``, plus ``settings``."""
    folder = tmp_path / "mintd-config"
    folder.mkdir(exist_ok=True)
    (folder / "config.yaml").write_text(
        yaml.safe_dump({"cache_dir": str(tmp_path / "mintd-cache"), **settings}), encoding="utf-8")
    monkeypatch.setenv("MINTD_CONFIG_DIR", str(folder))


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, s3_versioned):
    """mintd on its real S3 code against moto, with the dvc fake and an in-memory catalog. Nothing sleeps
    between retries."""
    s3, _bucket = s3_versioned
    dvc = _FakeDvcOps()
    dvc.workspace = tmp_path  # a switch: checkout writes its targets
    catalog = InMemoryCatalogClient()
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr("mintd.cli._resolve_dvc_ops", lambda cfg, reporter=None, **_: dvc)
    monkeypatch.setattr("mintd.cli.SubprocessDvcOps", lambda **_: dvc)  # clone builds its own
    monkeypatch.setattr("mintd.cli._resolve_catalog_client", lambda cfg, **_: catalog)
    monkeypatch.setattr("mintd._fast_sync_ops._create_s3_client", lambda cfg, profile, **_: s3)
    monkeypatch.setattr("mintd._push_verify._create_s3_client", lambda cfg, profile, **_: s3)
    monkeypatch.setattr("mintd.check._create_s3_client", lambda cfg, profile, **_: s3)
    monkeypatch.setattr("mintd._s3.time.sleep", lambda _seconds: None)
    return s3, dvc, catalog


def _pull(seams, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None) -> _Ran:
    s3, _dvc, _catalog = seams
    proj = _product(tmp_path, s3)
    met = _break_s3(s3, fault) if fault else None
    before = snapshot(proj)
    rc = cli.main(["data", "pull", "--path", str(proj)])
    ran = _Ran(rc, before, snapshot(proj), met)
    if fault:  # nothing that isn't the file is left where dvc would read it as the file
        blob = cache_path_for(proj / ".dvc" / "cache", _md5(DATA))
        assert not blob.exists() or blob.read_bytes() == DATA
    return ran


def _clone(seams, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None) -> _Ran:
    s3, _dvc, catalog = seams
    proj = _product(tmp_path, s3)
    catalog.register(Metadata.model_validate(json.loads((proj / "metadata.json").read_text(encoding="utf-8"))))
    work = tmp_path / "work"
    work.mkdir()
    _git(["init", "-q", "-b", "main"], cwd=work)
    _git(["commit", "-q", "--allow-empty", "-m", "empty"], cwd=work)
    monkeypatch.chdir(work)
    met = _break_s3(s3, fault) if fault else None
    before = snapshot(work)
    rc = cli.main(["clone", NAME])
    return _Ran(rc, before, snapshot(work), met)


def _unpushed(tmp_path: Path, s3) -> tuple[Path, Path]:
    """The product before its first push: the file in the workspace and the cache, a pointer with no version,
    nothing on S3, and an origin that has the commit. Returns the project and the origin."""
    proj = _product(tmp_path, s3)
    for version in s3.list_object_versions(Bucket=BUCKET, Prefix=KEY)["Versions"]:
        s3.delete_object(Bucket=BUCKET, Key=KEY, VersionId=version["VersionId"])
    (proj / OUT).write_bytes(DATA)
    blob = cache_path_for(proj / ".dvc" / "cache", _md5(DATA))
    blob.parent.mkdir(parents=True)
    blob.write_bytes(DATA)
    _pointer(proj, None)
    _git(["commit", "-q", "-am", "not pushed yet"], cwd=proj)
    origin = tmp_path / "origin.git"
    _git(["init", "-q", "--bare", "-b", "main", str(origin)])
    _git(["remote", "add", "origin", str(origin)], cwd=proj)
    _git(["push", "-q", "-u", "origin", "main"], cwd=proj)
    return proj, origin


def _push(seams, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None) -> _Ran:
    """A first push: dvc uploads the file and pins it, then S3 fails while mintd checks what was pinned."""
    s3, dvc, _catalog = seams
    proj, origin = _unpushed(tmp_path, s3)
    met: list[str] | None = None

    def on_push(cwd, targets) -> None:
        nonlocal met
        _pointer(proj, s3.put_object(Bucket=BUCKET, Key=KEY, Body=_stored(fault))["VersionId"])
        if fault and _stored(fault) == DATA:
            met = _break_s3(s3, fault)

    dvc.on_push = on_push
    monkeypatch.chdir(proj)
    before = {**snapshot(proj), "origin": _git(["rev-parse", "main"], cwd=origin)}
    rc = cli.main(["data", "push"])
    return _Ran(rc, before, {**snapshot(proj), "origin": _git(["rev-parse", "main"], cwd=origin)}, met)


def _push_start(seams, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> _Ran:
    """A first push with S3 failing from the start: dvc must not be asked to upload."""
    s3, dvc, _catalog = seams
    proj, origin = _unpushed(tmp_path, s3)

    def on_push(cwd, targets) -> None:
        raise AssertionError("mintd went on to dvc push")

    dvc.on_push = on_push
    monkeypatch.chdir(proj)
    met = _break_s3(s3, fault)
    before = {**snapshot(proj), "origin": _git(["rev-parse", "main"], cwd=origin)}
    rc = cli.main(["data", "push"])
    return _Ran(rc, before, {**snapshot(proj), "origin": _git(["rev-parse", "main"], cwd=origin)}, met)


def _check(seams, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None) -> _Ran:
    s3, _dvc, _catalog = seams
    proj = _product(tmp_path, s3, stored=_stored(fault))
    met = _break_s3(s3, fault) if fault and _stored(fault) == DATA else None
    before = snapshot(proj)
    rc = cli.main(["check", "--remote", str(proj)])
    return _Ran(rc, before, snapshot(proj), met)


S3_VERBS = {"pull": _pull, "clone": _clone, "push": _push, "check": _check}
S3_RUNS = {**S3_VERBS, "push-start": _push_start}
#: The other error line a verb prints by design: its closing count of the targets that failed.
S3_SUMMARY = {"pull": "error: pull incomplete:", "clone": f"error: cloned {NAME} "}
CLONED = f"data_{NAME}"

#: Cells that fail on main today, by symptom.
S3_KNOWN = {
    **{(verb, "truncated"): "a download cut short is reported as 'Max Retries Exceeded', which names no cause"
       for verb in ("pull", "clone")},
    **{(verb, "read-timeout" + ON_DOWNLOAD): "a download that times out is reported as 'Max Retries Exceeded', "
                                             "which names no cause"
       for verb in ("pull", "clone")},
    ("push", "5xx"): "a 503 S3 keeps sending is reported as 'S3 didn't answer'",
    ("check", "5xx"): "a 503 S3 keeps sending is reported as 'S3 gave no clear answer', with advice to check "
                      "the network and the AWS profile",
}
#: push and check download nothing, so no reply of theirs can be cut short.
S3_NOT_A_CELL = {("push", "truncated"), ("check", "truncated")}


def _s3_cells() -> list:
    return [
        pytest.param(verb, fault, id=f"{verb}-{fault}", marks=(
            [pytest.mark.xfail(strict=True, reason=S3_KNOWN[verb, fault])] if (verb, fault) in S3_KNOWN else []))
        for verb, fault in [
            *((verb, fault) for verb in S3_VERBS for fault in S3_FAULT_NAMES),
            *((verb, fault) for verb in ("pull", "clone") for fault in DOWNLOAD_FAULT_NAMES),
            ("push-start", "403"),
        ] if (verb, fault) not in S3_NOT_A_CELL
    ]


@pytest.mark.parametrize("verb", S3_VERBS)
def test_with_no_fault_each_verb_succeeds(seams, tmp_path: Path, monkeypatch, capsys, verb: str) -> None:
    """The control: the same project and the same seams with S3 healthy. Without it a fault cell could be
    red, or green, for a reason that isn't its fault."""
    ran = S3_VERBS[verb](seams, tmp_path, monkeypatch, None)
    text = _text(capsys)
    assert ran.rc == 0, text
    assert ("no issues found" if verb == "check" else "✓") in text, text
    landed = {"pull": OUT, "clone": f"{CLONED}/{OUT}"}.get(verb)
    assert landed is None or landed in ran.changed


@pytest.mark.parametrize("verb, fault", _s3_cells())
def test_an_s3_fault_is_named_once_and_changes_nothing(seams, tmp_path: Path, monkeypatch, capsys,
                                                       verb: str, fault: str) -> None:
    ran = S3_RUNS[verb](seams, tmp_path, monkeypatch, fault)
    text = _text(capsys)
    assert ran.met is None or ran.met, "the fault was served and no request met it"
    _assert_fails_naming(text, ran.rc, S3_CAUSE[fault.removesuffix(ON_DOWNLOAD)], summary=S3_SUMMARY.get(verb))
    assert "gh auth" not in text and "GitHub" not in text, text  # S3 failed, not GitHub access
    if verb == "clone":  # the clone stays, for the retry its error names; the file must not be in it
        assert all(path.startswith(f"{CLONED}/") or path == CLONED for path in ran.changed), ran.changed
        assert f"{CLONED}/{OUT}" not in ran.changed
    else:
        assert ran.changed == []


@pytest.mark.xfail(strict=True, reason="after a 403 or a version that is gone, the hint is to retry the same "
                                       "target, which fails the same way")
@pytest.mark.parametrize("fault", ["403", "NoSuchKey", "NoSuchVersion"])
@pytest.mark.parametrize("verb", ["pull", "clone"])
def test_a_fault_no_retry_can_fix_gets_no_retry_advice(seams, tmp_path: Path, monkeypatch, capsys,
                                                       verb: str, fault: str) -> None:
    ran = S3_RUNS[verb](seams, tmp_path, monkeypatch, fault)
    text = _text(capsys)
    assert ran.rc != 0, text
    assert "retry just this target" not in text, text


# --------------------------------------------------------------------------- the git seam

GITHUB = f"https://github.com/example-org/{NAME}"
OTHER_HOST = f"https://git.example.org/lab/{NAME}"
#: git 2.48.1's stderr for each fault, exit 128.
GIT_SAYS = {
    "refused": "fatal: unable to access '{url}/': Failed to connect to {host} port 443 after 2 ms: "
               "Couldn't connect to server\n",
    "403": "fatal: unable to access '{url}/': The requested URL returned error: 403\n",
    "5xx": "fatal: unable to access '{url}/': The requested URL returned error: 503\n",
    "truncated": "fatal: unable to access '{url}/': transfer closed with 466 bytes remaining to read\n",
    "wrong-bytes": "fatal: protocol error: bad line length character: <htm\n",
}
GIT_FAULT_NAMES = ["refused", "timeout", "403", "5xx", "truncated", "wrong-bytes"]
#: What an error line must say for each fault: git's own words, or the timeout.
GIT_CAUSE = {
    "refused": r"couldn't connect to server",
    "timeout": r"timeout|timed out",
    "403": r"returned error: 403",
    "5xx": r"returned error: 503",
    "truncated": r"transfer closed",
    "wrong-bytes": r"protocol error",
}


def _git_says(fault: str, url: str) -> str:
    return GIT_SAYS[fault].format(url=url, host=url.split("/")[2])


def _break_producer_git(monkeypatch: pytest.MonkeyPatch, fault: str, url: str,
                        waits: list[float | None] | None = None) -> list[list[str]]:
    """From here on every git command that reaches ``url`` fails as ``fault`` says. The access check's own
    commands and every local git command still run. Returns the list of commands the fault met; ``waits``
    gains the timeout each was started with."""
    met: list[list[str]] = []

    def run(argv, *args, **kwargs):
        if is_access_check(argv) or url not in argv:
            return REAL_RUN(argv, *args, **kwargs)
        met.append(argv)
        if waits is not None:
            waits.append(kwargs.get("timeout"))
        if fault == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout") or 0)
        said = _git_says(fault, url)
        text = kwargs.get("text") or kwargs.get("encoding")
        return subprocess.CompletedProcess(argv, 128, "" if text else b"", said if text else said.encode())

    monkeypatch.setattr("mintd._producer_git_ops.subprocess.run", run)
    return met


def _break_clone(monkeypatch: pytest.MonkeyPatch, fault: str, url: str) -> list[list[str]]:
    """The same for ``git clone`` of ``url``, which mintd streams: git creates no folder. A ``timeout`` is the
    runner giving up at the cap it was started with."""
    met: list[list[str]] = []
    real = _subprocess.run_streaming

    def run_streaming(argv, **kwargs):
        if url not in argv:
            return real(argv, **kwargs)
        met.append(argv)
        if fault == "timeout":
            raise _subprocess.WallTimeoutExceeded(kwargs["wall_timeout"])
        return _subprocess.StreamResult(128, [], [f"Cloning into '{argv[-1]}'...", *_git_says(fault, url).splitlines()])

    monkeypatch.setattr("mintd._subprocess.run_streaming", run_streaming)
    return met


def _consumer(tmp_path: Path, catalog: InMemoryCatalogClient, url: str, *, imported: bool) -> Path:
    """A committed project and a catalog that lists the product at ``url``; with ``imported``, the project
    already imports the product's ``data/x.csv`` at a pinned commit."""
    proj = tmp_path / "consumer"
    proj.mkdir()
    _git(["init", "-q", "-b", "main"], cwd=proj)
    doc = json.loads(MINIMAL_METADATA.read_text(encoding="utf-8"))
    product = json.loads(json.dumps(doc))
    product["project"].update(name=NAME, full_name=f"data_{NAME}")
    product["repository"]["github_url"] = url
    product["data_products"]["primary"] = OUT
    catalog.register(Metadata.model_validate(product))
    doc["project"].update(name="county-rates", full_name="project_county-rates", type="project")
    doc["data_products"] = {}
    (proj / "metadata.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    (proj / ".dvc").mkdir()
    (proj / ".dvc" / "config").write_text("", encoding="utf-8")
    if imported:
        dest = proj / "data" / "imports" / f"data_{NAME}" / "data"
        dest.mkdir(parents=True)
        (dest / "x.csv").write_bytes(DATA)
        (dest / ".gitignore").write_text("/x.csv\n", encoding="utf-8")
        (dest / "x.csv.dvc").write_text(yaml.safe_dump({
            "md5": "0" * 32, "frozen": True,
            "deps": [{"path": OUT, "repo": {"url": url, "rev_lock": IMPORT_REV_LOCK}}],
            "outs": [{"md5": _md5(DATA), "size": len(DATA), "hash": "md5", "path": "x.csv"}],
        }, sort_keys=False), encoding="utf-8")
    _git(["add", "-A"], cwd=proj)
    _git(["commit", "-q", "-m", "project"], cwd=proj)
    return proj


#: argv, and whether the project already imports the product.
GIT_VERBS = {
    "import": (["import", NAME, "--rev", "v1.2.0"], False),
    "bump": (["import", NAME, "--bump"], True),
    "check": (["check", "--upgrades"], True),
    "clone": (["clone", NAME], False),
}


ACCOUNT_ADVICE_FIRST = ("a GitHub producer that {} gets `gh auth status` and `gh auth switch` as the first "
                        "thing to check, before the network")
GIT_KNOWN = {
    "refused": ACCOUNT_ADVICE_FIRST.format("refuses the connection"),
    "timeout": ACCOUNT_ADVICE_FIRST.format("doesn't answer in time"),
    "5xx": ACCOUNT_ADVICE_FIRST.format("answers 503"),
    "truncated": ACCOUNT_ADVICE_FIRST.format("closes the connection mid-reply"),
    "wrong-bytes": ACCOUNT_ADVICE_FIRST.format("sends a reply that isn't git's"),
}


def _git_cells() -> list:
    return [
        pytest.param(verb, fault, url, id=f"{verb}-{fault}-{'github' if url == GITHUB else 'other-host'}", marks=(
            [pytest.mark.xfail(strict=True, reason=GIT_KNOWN[fault])]
            if url == GITHUB and fault in GIT_KNOWN and (verb, fault) != ("clone", "timeout") else []))
        for verb in GIT_VERBS for fault in GIT_FAULT_NAMES for url in (GITHUB, OTHER_HOST)
    ]


@pytest.mark.parametrize("verb, fault, url", _git_cells())
def test_a_git_fault_is_named_once_and_changes_nothing(seams, tmp_path: Path, monkeypatch, capsys,
                                                       verb: str, fault: str, url: str) -> None:
    _s3, _dvc, catalog = seams
    argv, imported = GIT_VERBS[verb]
    _configure(monkeypatch, tmp_path, timeouts={"transfer": 11})  # the cap a clone's timeout cell runs into
    proj = _consumer(tmp_path, catalog, url, imported=imported)
    monkeypatch.chdir(proj)
    met = (_break_clone if verb == "clone" else _break_producer_git)(monkeypatch, fault, url)
    before = snapshot(proj)
    rc = cli.main(argv)
    ran = _Ran(rc, before, snapshot(proj), met)
    text = _text(capsys)
    assert ran.met, "no git command met the fault"
    _assert_fails_naming(text, ran.rc, GIT_CAUSE[fault], mark="warning" if verb == "check" else "error")
    assert ran.changed == []
    assert "pin_missing" not in text and "path_missing" not in text, text  # the producer failed; no pin was looked up
    account, network = text.find("gh auth"), text.find("network")
    if url == GITHUB and fault == "403":  # GitHub refused this account: which account is the first thing to check
        assert -1 < account < network, text
    else:  # the producer didn't answer, or isn't on GitHub: the gh account is not the first thing to check
        assert account == -1 or -1 < network < account, text


@pytest.mark.xfail(strict=True, reason="a clone that git refused before it made a folder says 'partial clone left "
                                       "in place'")
def test_a_clone_git_never_started_leaves_no_partial_clone_to_speak_of(seams, tmp_path: Path, monkeypatch,
                                                                       capsys) -> None:
    _s3, _dvc, catalog = seams
    proj = _consumer(tmp_path, catalog, OTHER_HOST, imported=False)
    monkeypatch.chdir(proj)
    _break_clone(monkeypatch, "refused", OTHER_HOST)

    assert cli.main(["clone", NAME]) != 0

    assert not (proj / CLONED).exists()
    assert "partial clone" not in _text(capsys)


# --------------------------------------------------------------------------- git's timeouts


@pytest.mark.xfail(strict=True, reason="the producer's git calls wait a built-in 60 s whatever timeouts.fast and "
                                       "timeouts.transfer say")
@pytest.mark.parametrize("verb", ["import", "bump", "check"])
def test_the_producers_git_calls_stop_at_a_configured_timeout(seams, tmp_path: Path, monkeypatch, verb: str) -> None:
    _s3, _dvc, catalog = seams
    argv, imported = GIT_VERBS[verb]
    _configure(monkeypatch, tmp_path, timeouts={"fast": 7, "transfer": 11})
    proj = _consumer(tmp_path, catalog, OTHER_HOST, imported=imported)
    monkeypatch.chdir(proj)
    waits: list[float | None] = []
    _break_producer_git(monkeypatch, "refused", OTHER_HOST, waits)

    cli.main(argv)

    assert waits and set(waits) <= {7, 11}, waits


@pytest.mark.xfail(strict=True, reason="the catalog's git calls wait a built-in 30 s, and its clone has no cap, "
                                       "whatever timeouts.fast and timeouts.transfer say")
@pytest.mark.parametrize("key", ["transfer", "fast"])
def test_the_catalogs_git_calls_stop_at_the_configured_timeout(remote_registry: Path, tmp_path: Path,
                                                               monkeypatch, key: str) -> None:
    """Every verb that reads the catalog clones or fetches it first: the timeout column of the matrix for
    that git. With ``timeouts.transfer`` set the clone stops at that cap, and with ``timeouts.fast`` set
    each quick git call in the catalog's folder does. Read at the two calls that start git, so nothing waits."""
    _configure(monkeypatch, tmp_path, registry_url=str(remote_registry), timeouts={"fast": 7, "transfer": 11})
    registry = tmp_path / "mintd-cache" / "registry"
    caps: dict[str, list[float | None]] = {"transfer": [], "fast": []}
    real_streaming = _subprocess.run_streaming

    def run_streaming(argv, **kwargs):
        if "clone" in argv:
            caps["transfer"].append(kwargs.get("wall_timeout"))
        return real_streaming(argv, **kwargs)

    def run(argv, *args, **kwargs):
        cwd = kwargs.get("cwd")
        if argv[:1] == ["git"] and not is_access_check(argv) and cwd and Path(cwd).resolve() == registry.resolve():
            caps["fast"].append(kwargs.get("timeout"))
        return REAL_RUN(argv, *args, **kwargs)

    monkeypatch.setattr("mintd._subprocess.run_streaming", run_streaming)
    monkeypatch.setattr("mintd._registry_git_ops.subprocess.run", run)
    (tmp_path / ".dvc").mkdir()
    monkeypatch.chdir(tmp_path)

    for _ in range(2):  # the first lookup clones the catalog, the second reads the clone with quick calls
        cli.main(["import", NAME])  # not in this catalog: the lookup is all this needs

    assert caps[key] and set(caps[key]) == {{"transfer": 11, "fast": 7}[key]}, caps
