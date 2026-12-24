"""`mintd release`: every check before any write, the version resolved against origin's default branch, and one
push of a branch: never of the default branch, and never a tag.

Each test runs the real `check_project`: a project with no DVC has nothing to prove on S3, and the versioned-bucket
tests use the moto seam `check --remote`'s own tests use.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mintd import cli
from mintd._registry_git_ops import GitHubAccessMissing, GitOpError, SubprocessRegistryGitOps
from mintd.check import CheckFinding
from mintd.model import Metadata
from mintd.release import (
    InvalidCurrentVersion,
    ReleaseBlocked,
    ReleaseError,
    VersionNotIncreasing,
    _base_version,
    _data_check,
    _git_says,
    _judge,
    _pr_url,
    _resolve_version,
    _tracked_pointers,
    release_project,
)
from tests._enclave_fixtures import client_with_demo_map, stage_enclave_manifest
from tests._fakes.registry_git_ops import _FakeRegistryGitOps
from tests._harness.git import _git
from tests.test_check_remote_and_staged import _broken, _commit, _folder_pointer, _Heads, _pin_other_bytes, _pushed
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


def _tip(repo: Path, branch: str) -> str | None:
    """``branch``'s commit in ``repo``; None when it has no such branch."""
    return _git(["for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}"], cwd=repo).strip() or None


def _branches(repo: Path) -> list[str]:
    return _git(["for-each-ref", "--format=%(refname:short)", "refs/heads"], cwd=repo).split()


def _upstream(proj: Path) -> str:
    return _git(["rev-parse", "--abbrev-ref", "HEAD@{upstream}"], cwd=proj).strip()


def _tags(repo: Path) -> list[str]:
    return _git(["tag", "--list"], cwd=repo).split()


def _finding(severity: str, kind: str) -> CheckFinding:
    return CheckFinding(severity=severity, section="producer", message=f"a {kind}", kind=kind)


# --- the version asked for ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("requested, want", [
    (None, "0.4.2"), ("patch", "0.4.2"), ("minor", "0.5.0"), ("major", "1.0.0"), ("0.4.1", "0.4.1"), ("0.9.0", "0.9.0"),
    ("0.4.0", "0.4.0"),
])
def test_the_version_asked_for(requested: str | None, want: str) -> None:
    """A version not above the default branch's is refused by `release_project`, which knows that version."""
    assert _resolve_version("0.4.1", requested) == want


@pytest.mark.parametrize("requested", ["v0.5.0", "next"])
def test_an_unreadable_version_is_refused(requested: str) -> None:
    with pytest.raises(VersionNotIncreasing):
        _resolve_version("0.4.1", requested)


def test_a_current_version_that_isnt_semver_names_the_segment_to_write_back() -> None:
    with pytest.raises(InvalidCurrentVersion) as raised:
        _resolve_version("0.0.2.dev102+g1a2b3c4", None)
    assert raised.value.hint == 'set mint.version in metadata.json to "0.0.2", commit, then rerun mintd release'


@pytest.mark.parametrize("text, want", [
    ('{"mint": {"version": "0.4.1"}}', "0.4.1"),
    ('{"mint": {"version": "0.0.2.dev102+g1a2b3c4"}}', None),
    ('{"mint": {"version": 4}}', None),
    ('{"mint": {}}', None),
    ("not json", None),
    (None, None),
], ids=["a-version", "a-build-string", "not-a-string", "no-version", "not-json", "no-file"])
def test_the_default_branchs_version(text: str | None, want: str | None) -> None:
    assert _base_version(text) == want


@pytest.mark.parametrize("url, branch, want", [
    ("git@github.com:example-lab/product.git", "release-0.4.2",
     "https://github.com/example-lab/product/compare/main...release-0.4.2?expand=1"),
    ("https://github.com/example-lab/product", "data/a#1",
     "https://github.com/example-lab/product/compare/main...data/a%231?expand=1"),
    ("https://gitlab.example.org/lab/product.git", "release-0.4.2", None),
    ("/srv/git/product.git", "release-0.4.2", None),
    (None, "release-0.4.2", None),
], ids=["github-ssh", "branch-encoded", "another-host", "a-path", "no-origin"])
def test_the_pull_request_link(url: str | None, branch: str, want: str | None) -> None:
    assert _pr_url(url, "main", branch) == want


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
    done = _release(proj, client=client_with_demo_map())
    assert done.state == "committed" and _tip(origin, "release-0.4.2") == done.commit


# --- the version commit on a branch, with real git --------------------------------------------------------------------

def test_a_release_on_the_default_branch_commits_on_its_own_branch_and_pushes_that(tmp_path) -> None:
    """main is never pushed and nothing is tagged: release-0.4.2 carries the version and its marker, and tracks
    origin's. Mutations: push to the default branch -> origin's main moves, red; write mint.version alone -> no
    marker, red; push without -u -> no upstream, red; write with the platform newline -> CRLF on Windows, red
    there; write the model's dump instead of the raw JSON -> the user's `ownership.slack` is gone, red."""
    proj, origin = _project(tmp_path)
    main = _head(proj)

    done = _release(proj)

    assert (done.state, done.version, done.previous, done.branch, done.default) == (
        "committed", "0.4.2", "0.4.1", "release-0.4.2", "main")
    written = json.loads((proj / "metadata.json").read_text(encoding="utf-8"))
    assert (written["mint"]["version"], written["status"]["last_published_version"]) == ("0.4.2", "0.4.2")
    assert written["ownership"]["slack"] == "#lab-data"
    assert b"\r\n" not in (proj / "metadata.json").read_bytes()
    assert _git(["log", "-1", "--format=%s"], cwd=proj).strip() == "release v0.4.2"
    assert _git(["show", "--name-only", "--format=", "HEAD"], cwd=proj).split() == ["metadata.json"]
    assert _upstream(proj) == "origin/release-0.4.2"
    assert done.commit == _head(proj) == _tip(origin, "release-0.4.2")
    assert _tip(origin, "main") == _tip(proj, "main") == main and _tags(origin) == []
    assert (done.ahead, done.pr_url, done.reset) == (1, None, None)


def test_a_rerun_on_the_branch_re_proves_with_no_second_commit(tmp_path) -> None:
    """Plain, `patch` (resolved against main's 0.4.1) and `0.4.2` all name the branch's marked version: the push
    alone. Mutations: resolve a plain release against the branch's own version -> 0.4.3, red; commit when
    re-proving -> nothing to commit, refused, red."""
    proj, origin = _project(tmp_path)
    first = _release(proj).commit
    for requested in (None, "patch", "0.4.2"):
        done = _release(proj, requested)
        assert (done.state, done.version, done.branch, done.ahead) == ("re-proved", "0.4.2", "release-0.4.2", 1)
        assert _head(proj) == first == _tip(origin, "release-0.4.2")


def test_push_follow_tags_sends_no_tag_with_the_release_branch(tmp_path) -> None:
    """With push.followTags, a push also sends every annotated tag its commits reach: here the v0.4.2 an older
    mintd's refused release left on main. It stays here, so the rerun re-proves. Mutation: drop --no-follow-tags
    -> v0.4.2 on origin, and the rerun refused, red."""
    proj, origin = _project(tmp_path)
    _git(["config", "push.followTags", "true"], cwd=proj)
    _git(["tag", "-a", "v0.4.2", "-m", "release v0.4.2"], cwd=proj)
    assert _release(proj).state == "committed"
    assert _release(proj).state == "re-proved"
    assert _tags(origin) == []


def test_a_refused_push_is_finished_by_a_rerun(tmp_path) -> None:
    """The push refused: the version commit stays on release-0.4.2 here, and origin has nothing. A rerun there
    re-proves and pushes. Mutation: bump on the rerun -> 0.4.3 past the stranded 0.4.2, red."""
    proj, origin = _project(tmp_path)
    hook = _refuse_pushes(origin)
    with pytest.raises(ReleaseError, match="origin refused release-0.4.2: ") as refused:
        _release(proj)
    assert "protected branch: pull request required" in str(refused.value)  # origin's reason, not git's last line
    assert refused.value.hint.endswith("fix the cause, then rerun mintd release there")
    stranded = _head(proj)
    assert _tip(origin, "release-0.4.2") is None

    hook.unlink()
    done = _release(proj)
    assert (done.state, done.version) == ("re-proved", "0.4.2")
    assert _head(proj) == stranded == _tip(origin, "release-0.4.2")


def test_a_feature_branch_is_released_where_it_is_and_can_lower_its_version(tmp_path) -> None:
    """No release-X.Y.Z off a branch that isn't the default. A plain rerun there means its own 0.5.0. That 0.5.0
    never reached main, so 0.4.5 skips nothing, and it is still above main's 0.4.1. Mutations: resolve a plain
    release against main's version -> 0.4.2 committed, red; require a version above the branch's own -> refused,
    red."""
    proj, origin = _project(tmp_path)
    _git(["switch", "-q", "-c", "feature"], cwd=proj)
    assert _release(proj, "minor").version == "0.5.0"
    assert _upstream(proj) == "origin/feature"
    again = _release(proj)
    assert (again.state, again.version, again.ahead) == ("re-proved", "0.5.0", 1)
    done = _release(proj, "0.4.5")
    assert (done.state, done.version, done.branch, done.ahead) == ("committed", "0.4.5", "feature", 2)
    assert _tip(origin, "feature") == done.commit and _branches(origin) == ["feature", "main"]


def test_a_release_that_lost_the_race_moves_on_and_its_version_is_refused(tmp_path) -> None:
    """Another branch's 0.4.2 merged first, and this branch, also at 0.4.2, holds main's tip. Asking for 0.4.2 is
    refused, and plain release resolves against main's 0.4.2. Mutation: drop the check against the default
    branch -> `release 0.4.2` re-proves a version main already has, red."""
    proj, origin = _project(tmp_path)
    _git(["switch", "-q", "-c", "mine"], cwd=proj)
    _release(proj)
    _git(["push", "-q", "origin", "mine:main"], cwd=proj)  # the other 0.4.2, the same file, merged
    before = _head(proj)
    with pytest.raises(VersionNotIncreasing) as raised:
        _release(proj, "0.4.2")
    assert str(raised.value) == "0.4.2 isn't above 0.4.2, the version on origin/main"
    assert _head(proj) == before
    assert _release(proj).version == "0.4.3"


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


@pytest.mark.parametrize("setup, requested, message", [
    (lambda tmp, proj, origin: (proj / "notes.txt").write_text("draft\n"), None,
     "release needs a clean tree: notes.txt"),
    (lambda tmp, proj, origin: _git(["switch", "-q", "--detach"], cwd=proj), None,
     "release runs on a branch, and HEAD is detached"),
    (lambda tmp, proj, origin: _rival(tmp, origin), None, "main doesn't hold origin/main's latest commit"),
    (lambda tmp, proj, origin: _git(["remote", "set-url", "origin", str(tmp / "missing.git")], cwd=proj), None,
     "can't read origin's default branch"),
    (lambda tmp, proj, origin: None, "0.4.1", "0.4.1 isn't above 0.4.1, the version on origin/main"),
    (lambda tmp, proj, origin: None, "0.3.9", "0.3.9 isn't above 0.4.1, the version on origin/main"),
    (lambda tmp, proj, origin: (_git(["tag", "v0.4.2"], cwd=proj), _git(["push", "-q", "origin", "v0.4.2"], cwd=proj)),
     None, "v0.4.2 is already a tag on origin, from an earlier release"),
    (lambda tmp, proj, origin: _git(["branch", "release-0.4.2"], cwd=proj), None,
     "branch release-0.4.2 already exists here"),
    (lambda tmp, proj, origin: _git(["push", "-q", "origin", "HEAD:refs/heads/release-0.4.2"], cwd=proj), None,
     "branch release-0.4.2 already exists on origin"),
    (lambda tmp, proj, origin: (_release(proj), _git(["push", "-q", "origin", "release-0.4.2:main"], cwd=proj)), None,
     "this branch is release-0.4.2, but the version would be 0.4.3"),
], ids=["dirty", "detached", "behind", "origin-unreadable", "the-default-branchs", "below-it", "tagged",
        "branch-here", "branch-on-origin", "release-branch-overtaken"])
def test_a_refused_release_writes_nothing(tmp_path, setup, requested, message) -> None:
    """Mutations: skip the ancestor check -> the tip's metadata.json can't be read, a raw git error, red; drop
    the branch check -> git's own error here, and on origin a push onto the old branch, red; drop the release
    branch's name check -> another 0.4.2 merged first, and 0.4.3 is committed on release-0.4.2, red."""
    proj, origin = _project(tmp_path)
    setup(tmp_path, proj, origin)
    before, here, there = _head(proj), _branches(proj), _branches(origin)
    with pytest.raises(ReleaseError) as raised:
        _release(proj, requested)
    assert str(raised.value) == message
    assert (_head(proj), _branches(proj), _branches(origin)) == (before, here, there)


def test_an_existing_release_branch_is_named_to_finish_there(tmp_path) -> None:
    proj, _ = _project(tmp_path)
    _git(["branch", "release-0.4.2"], cwd=proj)
    with pytest.raises(ReleaseError) as raised:
        _release(proj)
    assert raised.value.hint == "finish it there: git switch release-0.4.2, then mintd release"


class _NoPushAccess(_FakeRegistryGitOps):
    def require_github_access(self, work_dir, remote="origin", *, push=False):
        raise GitHubAccessMissing("git@github.com:example-lab/product.git", hint="run gh auth login")


class _TagsUnreadable(_FakeRegistryGitOps):
    def remote_tag_target(self, work_dir, *tags):
        raise GitOpError(["git", "ls-remote", "origin"], "fatal: unable to access 'origin': Could not resolve host")


class _BranchesUnreadable(_FakeRegistryGitOps):
    def branch_exists(self, work_dir, branch):
        raise GitOpError(["git", "ls-remote", "origin"], "fatal: unable to access 'origin': Could not resolve host")


@pytest.mark.parametrize("git_ops, refusal", [
    (_NoPushAccess, GitHubAccessMissing), (_TagsUnreadable, ReleaseError), (_BranchesUnreadable, ReleaseError),
], ids=["no-push-access", "tags-unreadable", "branches-unreadable"])
def test_what_git_cant_confirm_refuses_before_writing(tmp_path, git_ops, refusal) -> None:
    """Push access is asked before origin is read, and a probe git can't answer is never a free tag or branch.
    Mutations: drop the access check, or read a failed probe as "none" -> the release commits and pushes, red."""
    proj, origin = _project(tmp_path)
    before = _head(proj)
    with pytest.raises(refusal) as raised:
        _release(proj, git_ops=git_ops())
    if refusal is ReleaseError:
        assert str(raised.value).startswith("can't read origin: ")
    assert _head(proj) == before and _branches(proj) == _branches(origin) == ["main"]


class _OnGitHub(_FakeRegistryGitOps):
    def remote_url(self, work_dir, remote):
        return "git@github.com:example-lab/product.git"


def test_a_github_origin_gets_the_pull_request_link(tmp_path) -> None:
    proj, _ = _project(tmp_path)
    done = _release(proj, git_ops=_OnGitHub())
    assert done.pr_url == "https://github.com/example-lab/product/compare/main...release-0.4.2?expand=1"


def test_commits_main_has_here_go_on_the_release_branch_and_main_is_told_how_to_go_back(tmp_path) -> None:
    """A data push on a protected main leaves its pointer commit on local main. Release takes it onto
    release-0.4.2, two commits for the pull request, and names the command that puts main back at origin's.
    Mutation: drop the reset -> red."""
    proj, _ = _project(tmp_path)
    tip = _head(proj)
    _git(["commit", "-q", "--allow-empty", "-m", "Record pushed data versions"], cwd=proj)
    done = _release(proj)
    assert (done.branch, done.ahead, done.reset) == ("release-0.4.2", 2, f"git branch -f main {tip}")


def test_no_reset_is_named_when_main_has_commits_the_branch_lacks(tmp_path) -> None:
    """Moving main back would lose them. Mutation: drop the ancestor test -> red."""
    proj, _ = _project(tmp_path)
    _git(["commit", "-q", "--allow-empty", "-m", "local only"], cwd=proj)
    _git(["switch", "-q", "-c", "feature", "origin/main"], cwd=proj)
    done = _release(proj)
    assert (done.branch, done.ahead, done.reset) == ("feature", 1, None)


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
    """The tree is clean on release-0.4.2, and a rerun there commits. Mutation: drop the rollback ->
    metadata.json keeps 0.4.2 in a dirty tree, red."""
    proj, origin = _project(tmp_path)
    before = (proj / "metadata.json").read_bytes()
    hook = proj / ".git" / "hooks" / "pre-commit"
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(ReleaseError, match="failed to commit the version"):
        _release(proj)
    assert (proj / "metadata.json").read_bytes() == before
    assert _git(["status", "--porcelain"], cwd=proj) == "" and _tip(origin, "release-0.4.2") is None
    hook.unlink()
    assert _release(proj).state == "committed"


def test_a_release_commit_holding_more_than_metadata_json_goes_no_further(tmp_path) -> None:
    """A commit hook could add files the check never saw. Mutation: drop the guard -> pushed, red."""
    proj, origin = _project(tmp_path)

    class _Hooked(_FakeRegistryGitOps):
        def head_paths(self, work_dir):
            return ["metadata.json", ".dvc/config"]

    with pytest.raises(ReleaseError, match="the release commit holds more than metadata.json"):
        _release(proj, git_ops=_Hooked())
    assert _tip(origin, "release-0.4.2") is None


# --- against a versioned bucket ---------------------------------------------------------------------------------------

def test_data_proven_on_s3_is_released(tmp_path: Path, s3) -> None:  # noqa: F811
    proj, *_ = _pushed(tmp_path, s3)
    origin = _origin(tmp_path, proj)
    done = _release(proj)
    assert (done.state, done.tracks_data, done.multipart) == ("committed", True, False)
    assert _tip(origin, "release-0.0.2") == done.commit


def test_a_version_s3_doesnt_hold_stops_the_release_before_any_write(tmp_path: Path, s3) -> None:  # noqa: F811
    proj, _, _, files = _pushed(tmp_path, s3)
    _folder_pointer(proj, "final", _broken(files))
    _commit(proj)
    origin = _origin(tmp_path, proj)
    before = _head(proj)
    with pytest.raises(ReleaseBlocked) as raised:
        _release(proj)
    assert {f.kind for f in raised.value.findings} == {"remote_pin_missing"}
    assert _head(proj) == before and _branches(proj) == _branches(origin) == ["main"]


def test_a_version_of_another_size_sent_in_parts_stops_the_release(tmp_path: Path, s3) -> None:  # noqa: F811
    """Only its checksum can't be compared; its size can. Mutation: compare the size only for a version sent in one
    piece -> released, red."""
    proj, seam, bucket, files = _pushed(tmp_path, s3)
    _pin_other_bytes(proj, seam, bucket, files, in_parts=True)
    origin = _origin(tmp_path, proj)
    before = _head(proj)
    with pytest.raises(ReleaseBlocked) as raised:
        _release(proj)
    assert {f.kind for f in raised.value.findings} == {"remote_pin_wrong_bytes"}
    assert _head(proj) == before and _branches(proj) == _branches(origin) == ["main"]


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
    assert "checksums couldn't be compared" in err
    assert "✓ test_project 0.0.2 committed on release-0.0.2 and pushed to origin" in err
    assert _tip(origin, "release-0.0.2") == _head(proj)


# --- the CLI ----------------------------------------------------------------------------------------------------------

def test_the_cli_names_the_pull_request_the_rerun_and_the_reset(tmp_path, capsys) -> None:
    """Off GitHub there's no link, so the line says what to open. Mutations: drop the rerun line, or the warning
    that the pull request carries more than the version commit -> red."""
    proj, _ = _project(tmp_path)
    tip = _head(proj)
    _git(["commit", "-q", "--allow-empty", "-m", "Record pushed data versions"], cwd=proj)
    assert cli.main(["release", "--path", str(proj)]) == 0
    err = " ".join(capsys.readouterr().err.split())
    assert "✓ test_project 0.4.2 committed on release-0.4.2 and pushed to origin; it tracks no data" in err
    assert "warning: the pull request carries 2 commits, not only the version commit" in err
    assert "open a PR from release-0.4.2 into main" in err
    assert "commits added after now aren't checked on S3: rerun mintd release before you merge" in err
    assert "the catalog shows 0.4.2 after the merge into main" in err
    assert f"main here is ahead of origin's, with its commits on release-0.4.2: git branch -f main {tip}" in err


def test_the_cli_says_json(tmp_path, capsys) -> None:
    proj, _ = _project(tmp_path)
    assert cli.main(["--json", "release", "--path", str(proj)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "project": "test_project", "version": "0.4.2", "state": "committed", "branch": "release-0.4.2",
        "pr_url": None, "commit": _head(proj)}


def test_the_cli_shows_a_dry_run_and_a_refusal(tmp_path, capsys) -> None:
    proj, _ = _project(tmp_path)
    assert cli.main(["release", "--path", str(proj), "--dry-run"]) == 0
    out = " ".join(capsys.readouterr().err.split())
    assert "release test_project 0.4.2 on release-0.4.2 (main holds 0.4.1): it tracks no data" in out
    assert "(dry run: nothing written)" in out and _branches(proj) == ["main"]

    stage_enclave_manifest(proj)  # no catalog configured: its product can't resolve
    _git(["add", "-A"], cwd=proj)
    _git(["commit", "-q", "-m", "manifest"], cwd=proj)
    _git(["push", "-q", "origin", "main"], cwd=proj)
    assert cli.main(["release", "--path", str(proj)]) == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "1 finding(s) block the release (mintd check --remote --all)" in err and "catalog" in err
