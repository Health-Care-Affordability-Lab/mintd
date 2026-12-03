"""`mintd release`: every check before any write, the states, and one push of the commit with its tag.

Each test runs the real `check_project`: a project with no DVC has nothing to prove on S3, and the versioned-bucket
tests use the moto seam `check --remote`'s own tests use.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mintd import cli
from mintd._registry_git_ops import GitHubAccessMissing, GitOpError, GitTagError, SubprocessRegistryGitOps
from mintd.check import CheckFinding
from mintd.model import Metadata
from mintd.release import (
    InvalidCurrentVersion,
    ReleaseBlocked,
    ReleaseError,
    VersionNotIncreasing,
    _data_check,
    _git_says,
    _judge,
    _resolve_version,
    _tracked_pointers,
    release_project,
)
from tests._enclave_fixtures import client_with_demo_map, stage_enclave_manifest
from tests._fakes.registry_git_ops import _FakeRegistryGitOps
from tests._harness.git import _git
from tests.test_check_remote_and_staged import _broken, _commit, _folder_pointer, _Heads, _pushed
from tests.test_check_remote_and_staged import s3  # noqa: F401  (the versioned bucket behind `check --remote`)

MINIMAL = Path(__file__).parent / "fixtures" / "metadata_v2_minimal.json"


def _init(proj: Path) -> None:
    _git(["init", "-q", "-b", "main"], cwd=proj)
    for key, value in (("user.email", "test@mintd"), ("user.name", "test"), ("commit.gpgsign", "false")):
        _git(["config", key, value], cwd=proj)


def _origin(tmp_path: Path, proj: Path) -> Path:
    """A bare origin holding ``proj``'s main."""
    origin = tmp_path / "origin.git"
    _git(["init", "-q", "--bare", "-b", "main", str(origin)])
    _git(["branch", "-M", "main"], cwd=proj)
    _git(["remote", "add", "origin", str(origin)], cwd=proj)
    _git(["push", "-q", "-u", "origin", "main"], cwd=proj)
    return origin


def _project(tmp_path: Path, version: str = "0.4.1", files: dict[str, str] | None = None) -> tuple[Path, Path]:
    """A project with no DVC whose metadata.json says ``version``, and carries a key the model doesn't know,
    committed and pushed to a bare origin."""
    proj = tmp_path / "proj"
    proj.mkdir()
    _init(proj)
    meta = json.loads(MINIMAL.read_text(encoding="utf-8"))
    meta["mint"]["version"] = version
    meta["ownership"]["slack"] = "#lab-data"
    (proj / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    for rel, body in (files or {}).items():
        (proj / rel).parent.mkdir(parents=True, exist_ok=True)
        (proj / rel).write_text(body, encoding="utf-8")
    _git(["add", "-A"], cwd=proj)
    _git(["commit", "-q", "-m", "seed"], cwd=proj)
    return proj, _origin(tmp_path, proj)


def _release(proj: Path, requested: str | None = None, *, git_ops=None, client=None, **kw):
    return release_project(proj, requested, metadata=Metadata.from_json_file(proj / "metadata.json"),
                           git_ops=git_ops or SubprocessRegistryGitOps(), client=client, aws_profile=None, **kw)


def _head(repo: Path) -> str:
    return _git(["rev-parse", "HEAD"], cwd=repo).strip()


def _tags(repo: Path) -> list[str]:
    return _git(["tag", "--list"], cwd=repo).split()


def _finding(severity: str, kind: str) -> CheckFinding:
    return CheckFinding(severity=severity, section="producer", message=f"a {kind}", kind=kind)


# --- the version asked for ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("requested, want", [
    (None, "0.4.2"), ("patch", "0.4.2"), ("minor", "0.5.0"), ("major", "1.0.0"), ("0.4.1", "0.4.1"), ("0.9.0", "0.9.0"),
])
def test_the_version_asked_for(requested: str | None, want: str) -> None:
    assert _resolve_version("0.4.1", requested) == want


@pytest.mark.parametrize("requested", ["0.4.0", "v0.5.0", "next"])
def test_a_lower_or_unreadable_version_is_refused(requested: str) -> None:
    with pytest.raises(VersionNotIncreasing):
        _resolve_version("0.4.1", requested)


def test_a_current_version_that_isnt_semver_names_the_segment_to_write_back() -> None:
    with pytest.raises(InvalidCurrentVersion) as raised:
        _resolve_version("0.0.2.dev102+g1a2b3c4", None)
    assert raised.value.hint == 'set mint.version in metadata.json to "0.0.2", commit, then rerun mintd release'


# --- what the check's findings let through ----------------------------------------------------------------------------

@pytest.mark.parametrize("findings, multipart", [
    ([], False),
    ([_finding("warning", "remote_multipart_unchecked")], True),
    ([_finding("warning", "pipeline_input_untracked"), _finding("info", "up_to_date")], False),
], ids=["clean", "multipart", "other-warnings"])
def test_what_a_release_lets_through(findings, multipart) -> None:
    """A multipart pin passes on its version ID, and says so."""
    assert _judge(findings) is multipart


@pytest.mark.parametrize("finding", [
    _finding("warning", "remote_unchecked"),
    _finding("error", "remote_unchecked"),
    _finding("error", "remote_pin_unpinned"),
    _finding("error", "metadata_invalid"),
], ids=["nested-lock", "inconclusive", "no-version-id", "offline-error"])
def test_what_a_release_refuses(finding) -> None:
    """Mutation: let `remote_unchecked` warnings pass -> a nested lock's pins, never read, pass: red."""
    with pytest.raises(ReleaseBlocked) as raised:
        _judge([finding])
    assert raised.value.findings == [finding]


def test_a_remote_that_isnt_version_aware_is_refused() -> None:
    with pytest.raises(ReleaseError, match="isn't a version-aware S3 remote"):
        _judge([_finding("info", "remote_not_checked")])


# --- the data check on real projects ----------------------------------------------------------------------------------

_POINTER = "outs:\n- md5: 0123456789abcdef0123456789abcdef\n  path: x\n"
_LAB = "[core]\n    remote = lab\n['remote \"lab\"']\n    url = s3://lab-bucket/lab/p\n    version_aware = true\n"


def test_data_with_no_dvc_remote_is_refused(tmp_path) -> None:
    proj, _ = _project(tmp_path, files={".dvc/config": "", "data/x.dvc": _POINTER})
    with pytest.raises(ReleaseError, match="tracks data but has no DVC remote"):
        _data_check(proj, client=None, git_ops=SubprocessRegistryGitOps(), aws_profile=None)


def test_data_behind_a_local_redirect_is_refused(tmp_path) -> None:
    """Importers read the committed `.dvc/config`. Mutation: drop the redirect check -> the check reads the
    redirected bucket, red."""
    proj, _ = _project(tmp_path, files={".dvc/config": _LAB, "data/x.dvc": _POINTER})
    (proj / ".dvc" / "config.local").write_text("['remote \"lab\"']\n    url = s3://elsewhere/x\n")
    with pytest.raises(ReleaseError) as raised:
        _data_check(proj, client=None, git_ops=SubprocessRegistryGitOps(), aws_profile=None)
    assert "config.local" in str(raised.value) and "remove the override" in raised.value.hint


def test_a_pointer_tracked_at_head_but_ignored_since_is_data(tmp_path) -> None:
    """`check --remote` reads HEAD's pointers, gitignored or not; so does release. Mutation: read only the working
    tree's -> nothing tracked, red."""
    proj, _ = _project(tmp_path, files={".dvc/config": "", "data/x.dvc": _POINTER})
    (proj / ".gitignore").write_text("data/x.dvc\n")
    assert "data/x.dvc" in _tracked_pointers(proj, SubprocessRegistryGitOps())


def test_an_enclave_resolves_its_products_through_the_catalog(tmp_path) -> None:
    """Without the client every approved product is `catalog_unresolved`, and no enclave could release.
    Mutation: drop `client=` from the check -> red."""
    proj, origin = _project(tmp_path)
    stage_enclave_manifest(proj)
    _git(["add", "-A"], cwd=proj)
    _git(["commit", "-q", "-m", "manifest"], cwd=proj)
    _git(["push", "-q", "origin", "main"], cwd=proj)
    with pytest.raises(ReleaseBlocked) as raised:
        _release(proj)
    assert {f.kind for f in raised.value.findings} == {"catalog_unresolved"}
    assert _release(proj, client=client_with_demo_map()).state == "released"
    assert _tags(origin) == ["v0.4.2"]


# --- the states, with real git ----------------------------------------------------------------------------------------

def test_a_release_commits_the_version_tags_it_and_pushes_both(tmp_path) -> None:
    """Mutations: write with the platform newline -> CRLF on Windows, red there; write the model's dump instead
    of the raw JSON -> the user's `ownership.slack` is gone, red."""
    proj, origin = _project(tmp_path)

    done = _release(proj)

    assert (done.state, done.version, done.previous) == ("released", "0.4.2", "0.4.1")
    written = json.loads((proj / "metadata.json").read_text(encoding="utf-8"))
    assert (written["mint"]["version"], written["ownership"]["slack"]) == ("0.4.2", "#lab-data")
    assert b"\r\n" not in (proj / "metadata.json").read_bytes()
    assert _git(["log", "-1", "--format=%s"], cwd=proj).strip() == "release v0.4.2"
    assert _git(["show", "--name-only", "--format=", "HEAD"], cwd=proj).split() == ["metadata.json"]
    assert done.commit == _head(proj) == _git(["rev-parse", "main"], cwd=origin).strip()
    assert _tags(origin) == ["v0.4.2"]
    assert _git(["rev-parse", "v0.4.2^{commit}"], cwd=origin).strip() == _head(proj)

    again = _release(proj, "0.4.2")
    assert again.state == "already" and _head(proj) == done.commit


def test_a_dry_run_writes_nothing(tmp_path) -> None:
    proj, origin = _project(tmp_path)
    before = _head(proj)
    done = _release(proj, "minor", dry_run=True)
    assert (done.state, done.version, done.dry_run) == ("released", "0.5.0", True)
    assert _head(proj) == before and _tags(proj) == [] and _tags(origin) == []


def test_the_current_version_is_tagged_without_a_commit(tmp_path) -> None:
    proj, origin = _project(tmp_path)
    before = _head(proj)
    done = _release(proj, "0.4.1")
    assert done.state == "tag_only" and _head(proj) == before
    assert _tags(origin) == ["v0.4.1"]


def _rival(tmp_path: Path, origin: Path) -> None:
    rival = tmp_path / "rival"
    _git(["clone", "-q", str(origin), str(rival)])
    (rival / "r.txt").write_text("r\n")
    _git(["add", "r.txt"], cwd=rival)
    _git(["-c", "user.email=r@mintd", "-c", "user.name=r", "commit", "-q", "-m", "rival"], cwd=rival)
    _git(["push", "-q", "origin", "main"], cwd=rival)


def _refuse_pushes(origin: Path) -> Path:
    """A hook on ``origin`` that refuses every push and says why, as a protected branch does. Returns it."""
    hook = origin / "hooks" / "pre-receive"
    hook.write_bytes(b"#!/bin/sh\necho 'protected branch: pull request required' >&2\nexit 1\n")  # LF, for Git for Windows' sh
    hook.chmod(0o755)
    return hook


@pytest.mark.parametrize("setup, message", [
    (lambda tmp, proj, origin: (proj / "notes.txt").write_text("draft\n"), "release needs a clean tree: notes.txt"),
    (lambda tmp, proj, origin: _git(["switch", "-q", "-c", "feature"], cwd=proj),
     "release runs on main, origin's default branch; this is feature"),
    (lambda tmp, proj, origin: _rival(tmp, origin), "this clone is behind origin/main"),
    (lambda tmp, proj, origin: _git(["remote", "set-url", "origin", str(tmp / "missing.git")], cwd=proj),
     "can't read origin's default branch"),
], ids=["dirty", "wrong-branch", "behind", "origin-unreadable"])
def test_a_refused_release_writes_nothing(tmp_path, setup, message) -> None:
    """Mutations: skip the ancestor check -> "behind" commits and fails at the push, red; read a None origin as
    readable -> red."""
    proj, origin = _project(tmp_path)
    setup(tmp_path, proj, origin)
    before = _head(proj)
    with pytest.raises(ReleaseError) as raised:
        _release(proj)
    assert str(raised.value) == message
    assert _head(proj) == before and _tags(proj) == []


def test_a_tag_taken_elsewhere_is_refused_before_writing(tmp_path) -> None:
    proj, origin = _project(tmp_path)
    _git(["tag", "-a", "v0.4.2", "-m", "by hand"], cwd=proj)
    _git(["push", "-q", "origin", "v0.4.2"], cwd=proj)
    _git(["commit", "-q", "--allow-empty", "-m", "later"], cwd=proj)
    _git(["push", "-q", "origin", "main"], cwd=proj)
    before = _head(proj)
    with pytest.raises(ReleaseError, match="tag v0.4.2 already exists on origin, at another commit"):
        _release(proj)
    assert _head(proj) == before


def test_a_tag_left_here_at_another_commit_is_refused_before_writing(tmp_path) -> None:
    """A tag a rebase or a hand left here, never pushed. Mutation: refuse only origin's -> the release commits, tags
    nothing (the tag exists) and pushes the old one: v0.4.2 lands on origin at the wrong commit, red."""
    proj, origin = _project(tmp_path)
    _git(["tag", "-a", "v0.4.2", "-m", "by hand"], cwd=proj)
    _git(["commit", "-q", "--allow-empty", "-m", "later"], cwd=proj)
    _git(["push", "-q", "origin", "main"], cwd=proj)
    before = _head(proj)
    with pytest.raises(ReleaseError, match="tag v0.4.2 already exists here, at another commit") as raised:
        _release(proj)
    assert raised.value.hint == "delete it with git tag -d v0.4.2 if it's yours, then rerun mintd release 0.4.2"
    assert _head(proj) == before and _tags(origin) == []


class _NoPushAccess(_FakeRegistryGitOps):
    def require_github_access(self, work_dir, remote="origin", *, push=False):
        raise GitHubAccessMissing("git@github.com:example-lab/product.git", hint="run gh auth login")


class _TagsUnreadable(_FakeRegistryGitOps):
    def remote_tag_target(self, work_dir, *tags):
        raise GitOpError(["git", "ls-remote", "origin"], "fatal: unable to access 'origin': Could not resolve host")


@pytest.mark.parametrize("git_ops, refusal", [
    (_NoPushAccess, GitHubAccessMissing), (_TagsUnreadable, ReleaseError),
], ids=["no-push-access", "tags-unreadable"])
def test_what_git_cant_confirm_refuses_before_writing(tmp_path, git_ops, refusal) -> None:
    """Push access is asked before anything else is read, and a tag probe git can't answer is never a free tag.
    Mutations: drop the access check, or read a failed probe as "no tag" -> the release commits, tags and pushes,
    red."""
    proj, origin = _project(tmp_path)
    before = _head(proj)
    with pytest.raises(refusal) as raised:
        _release(proj, git_ops=git_ops())
    if refusal is ReleaseError:
        assert str(raised.value).startswith("can't read origin's tags: ")
    assert _head(proj) == before and _tags(proj) == [] and _tags(origin) == []


def test_a_refused_push_is_finished_by_releasing_that_version(tmp_path) -> None:
    """The push refused: the commit and tag stay here, origin has neither. A bare release then names the stranded
    version, and releasing it finishes with no second commit. Mutation: let the bare release go on -> it makes
    v0.4.3 past the stranded v0.4.2, red."""
    proj, origin = _project(tmp_path)
    hook = _refuse_pushes(origin)
    with pytest.raises(ReleaseError, match="origin refused the release commit and tag v0.4.2: ") as refused:
        _release(proj)
    assert "protected branch: pull request required" in str(refused.value)  # origin's reason, not git's last line
    stranded = _head(proj)
    assert _tags(origin) == [] and _tags(proj) == ["v0.4.2"]

    with pytest.raises(ReleaseError, match="v0.4.2 was started here but never reached origin") as raised:
        _release(proj)
    assert raised.value.hint == "finish it: mintd release 0.4.2"

    hook.unlink()
    done = _release(proj, "0.4.2")
    assert done.state == "tag_only" and _head(proj) == stranded
    assert _tags(origin) == ["v0.4.2"] and _git(["rev-parse", "main"], cwd=origin).strip() == stranded


@pytest.mark.parametrize("left", ["the-subject", "the-tag"])
def test_either_sign_of_an_unfinished_release_refuses_the_next(tmp_path, left) -> None:
    """A refused push leaves HEAD a release commit two ways: its subject `release v0.4.2`, and the tag v0.4.2 on it.
    Either alone is enough. Mutations: read only the tag, or only the subject -> a bare release makes v0.4.3 past
    the stranded v0.4.2, red."""
    proj, origin = _project(tmp_path)
    hook = _refuse_pushes(origin)
    with pytest.raises(ReleaseError, match="origin refused"):
        _release(proj)
    if left == "the-subject":
        _git(["tag", "-d", "v0.4.2"], cwd=proj)
    else:
        _git(["commit", "-q", "--amend", "-m", "bump the version"], cwd=proj)
        _git(["tag", "-f", "-a", "v0.4.2", "-m", "by hand"], cwd=proj)
    hook.unlink()
    with pytest.raises(ReleaseError, match="v0.4.2 was started here but never reached origin") as raised:
        _release(proj)
    assert raised.value.hint == "finish it: mintd release 0.4.2" and _tags(origin) == []
    assert _release(proj, "0.4.2").state == "tag_only" and _tags(origin) == ["v0.4.2"]  # the hint finishes it


def test_a_local_tag_origin_lacks_refuses_the_next_wherever_it_points(tmp_path) -> None:
    """A refused push, then another commit: HEAD isn't the release commit any more, but the local v0.4.2 that origin
    lacks still says the release never got there. The hint gives both steps, since `mintd release 0.4.2` alone
    refuses a tag here at another commit. Mutations: read the local tag only at HEAD -> a bare release makes v0.4.3
    and v0.4.2 never reaches origin, red; name only `mintd release 0.4.2` -> red."""
    proj, origin = _project(tmp_path)
    hook = _refuse_pushes(origin)
    with pytest.raises(ReleaseError, match="origin refused"):
        _release(proj)
    hook.unlink()
    _git(["commit", "-q", "--allow-empty", "-m", "later"], cwd=proj)
    with pytest.raises(ReleaseError, match="v0.4.2 was started here but never reached origin") as raised:
        _release(proj)
    assert raised.value.hint == "finish it: git tag -d v0.4.2, then mintd release 0.4.2" and _tags(origin) == []

    _git(["tag", "-d", "v0.4.2"], cwd=proj)  # the hint's two steps, in turn
    assert _release(proj, "0.4.2").state == "tag_only" and _tags(origin) == ["v0.4.2"]


def test_a_local_tag_origin_has_doesnt_hold_back_the_next(tmp_path) -> None:
    """Mutation: refuse on any local v<V>, on origin or not -> every release after the first is refused, red."""
    proj, origin = _project(tmp_path)
    _release(proj)
    _git(["commit", "-q", "--allow-empty", "-m", "later"], cwd=proj)
    assert _release(proj).version == "0.4.3" and _tags(origin) == ["v0.4.2", "v0.4.3"]


def test_a_failed_tag_says_what_it_left_and_rerunning_that_version_finishes(tmp_path) -> None:
    """Mutation: let git's error through -> a raw GitTagError, whose hint is about GitHub access, red."""
    proj, origin = _project(tmp_path)
    unsigned = GitTagError(["git", "tag", "-a", "v0.4.2"], "error: gpg failed to sign the data\nfatal: failed to write tag object")
    with pytest.raises(ReleaseError) as raised:
        _release(proj, git_ops=_FakeRegistryGitOps(tag_raises=unsigned))
    assert str(raised.value) == ("git couldn't tag v0.4.2: error: gpg failed to sign the data; fatal: failed to write "
                                 "tag object; the version commit is here, untagged, and nothing was pushed")
    assert raised.value.hint == "fix the cause, then mintd release 0.4.2"
    assert _git(["log", "-1", "--format=%s"], cwd=proj).strip() == "release v0.4.2" and _tags(origin) == []

    done = _release(proj, "0.4.2")
    assert done.state == "tag_only" and _tags(origin) == ["v0.4.2"]


@pytest.mark.parametrize("stderr, said", [
    ("remote: protected branch: pull request required        \nTo ../origin.git\n"
     " ! [remote rejected] HEAD -> main (pre-receive hook declined)\n ! [remote rejected] v1 -> v1 (pre-receive hook declined)\n"
     "error: failed to push some refs to '../origin.git'\n",
     "protected branch: pull request required; ! [remote rejected] HEAD -> main (pre-receive hook declined)"),
    ("error: atomic push failed for ref refs/heads/main. status: 5\nTo ../origin.git\n"
     " ! [rejected]        HEAD -> main (fetch first)\nerror: failed to push some refs to '../origin.git'\n"
     "hint: Updates were rejected because the remote contains work that you do not\n",
     "! [rejected]        HEAD -> main (fetch first)"),
    ("fatal: Authentication failed for 'https://github.com/example-lab/product.git/'\n",
     "fatal: Authentication failed for 'https://github.com/example-lab/product.git/'"),
    ("", ""),
], ids=["hook", "behind", "auth", "nothing"])
def test_git_says_gives_origins_reason_not_gits_last_line(stderr, said) -> None:
    """Mutation: back to the last line -> `failed to push some refs` and a git hint, red."""
    assert _git_says(stderr) == said


def test_a_failed_commit_puts_metadata_json_back(tmp_path) -> None:
    """Mutation: drop the rollback -> metadata.json keeps 0.4.2 in a dirty tree, red."""
    proj, _ = _project(tmp_path)
    before = (proj / "metadata.json").read_bytes()
    hook = proj / ".git" / "hooks" / "pre-commit"
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(ReleaseError, match="failed to commit the version"):
        _release(proj)
    assert (proj / "metadata.json").read_bytes() == before
    assert _git(["status", "--porcelain"], cwd=proj) == "" and _tags(proj) == []


def test_a_release_commit_holding_more_than_metadata_json_goes_no_further(tmp_path) -> None:
    """A commit hook could add files the check never saw. Mutation: drop the guard -> tagged and pushed, red."""
    proj, origin = _project(tmp_path)

    class _Hooked(_FakeRegistryGitOps):
        def head_paths(self, work_dir):
            return ["metadata.json", ".dvc/config"]

    with pytest.raises(ReleaseError, match="the release commit holds more than metadata.json"):
        _release(proj, git_ops=_Hooked())
    assert _tags(proj) == [] and _tags(origin) == []


# --- against a versioned bucket ---------------------------------------------------------------------------------------

def test_data_proven_on_s3_is_released(tmp_path: Path, s3) -> None:  # noqa: F811
    proj, *_ = _pushed(tmp_path, s3)
    origin = _origin(tmp_path, proj)
    done = _release(proj)
    assert (done.state, done.tracks_data, done.multipart) == ("released", True, False)
    assert _tags(origin) == ["v0.0.2"]


def test_a_version_s3_doesnt_hold_stops_the_release_before_any_write(tmp_path: Path, s3) -> None:  # noqa: F811
    proj, _, _, files = _pushed(tmp_path, s3)
    _folder_pointer(proj, "final", _broken(files))
    _commit(proj)
    origin = _origin(tmp_path, proj)
    before = _head(proj)
    with pytest.raises(ReleaseBlocked) as raised:
        _release(proj)
    assert {f.kind for f in raised.value.findings} == {"remote_pin_missing"}
    assert _head(proj) == before and _tags(proj) == [] and _tags(origin) == []


def test_a_multipart_file_passes_on_its_version_id_and_the_cli_says_so(
    tmp_path: Path, s3, capsys,  # noqa: F811
) -> None:
    """S3 answers a.csv with a multipart ETag the cache can't recompute: its version ID stands for it.
    Mutation: refuse `remote_multipart_unchecked` -> exit 1, red."""
    proj, seam, *_ = _pushed(tmp_path, s3)
    origin = _origin(tmp_path, proj)
    seam.client = _Heads(seam.moto, lambda kw, head: {**head(), "ETag": '"0123-2"'} if kw["Key"].endswith("/a.csv") else head())
    assert cli.main(["release", "--path", str(proj)]) == 0, capsys.readouterr().err
    err = " ".join(capsys.readouterr().err.split())
    assert "checksums couldn't be compared" in err and "released test_project v0.0.2" in err
    assert _tags(origin) == ["v0.0.2"]


# --- the CLI ----------------------------------------------------------------------------------------------------------

def test_already_released_names_a_tag_metadata_json_doesnt_carry(tmp_path, capsys) -> None:
    """v0.4.2 tagged by hand at HEAD while metadata.json says 0.4.1: nothing to do, and exit 0, but the catalog reads
    mint.version and would keep showing 0.4.1. Mutation: drop the line -> red."""
    proj, _ = _project(tmp_path)
    for tag in ("v0.4.1", "v0.4.2"):
        _git(["tag", tag], cwd=proj)
        _git(["push", "-q", "origin", tag], cwd=proj)
    assert cli.main(["release", "--path", str(proj), "0.4.1"]) == 0
    err = " ".join(capsys.readouterr().err.split())
    assert "already released: v0.4.1 is on origin at HEAD" in err and "mint.version" not in err

    assert cli.main(["release", "--path", str(proj)]) == 0
    err = " ".join(capsys.readouterr().err.split())
    assert "already released: v0.4.2 is on origin at HEAD" in err
    assert ("metadata.json's mint.version is 0.4.1, not 0.4.2, so the catalog keeps showing 0.4.1: set it to 0.4.2, "
            "commit, then git push") in err


def test_the_cli_shows_a_dry_run_and_a_refusal(tmp_path, capsys) -> None:
    proj, _ = _project(tmp_path)
    assert cli.main(["release", "--path", str(proj), "--dry-run"]) == 0
    out = " ".join(capsys.readouterr().err.split())
    assert "release test_project 0.4.1 -> 0.4.2 from main at" in out and "(dry run: nothing written)" in out

    stage_enclave_manifest(proj)  # no catalog configured: its product can't resolve
    _git(["add", "-A"], cwd=proj)
    _git(["commit", "-q", "-m", "manifest"], cwd=proj)
    _git(["push", "-q", "origin", "main"], cwd=proj)
    assert cli.main(["release", "--path", str(proj)]) == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "1 finding(s) block the release (mintd check --remote --all)" in err and "catalog" in err
