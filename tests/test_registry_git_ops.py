"""Tests for `SubprocessRegistryGitOps` against real local git — no `gh`.

These pin what the real commands do: `_FakeRegistryGitOps` clones WITHOUT
`--depth` and stubs `gh`, so a fake-backed test can't see a shallow registry
cache, a refused push or the exact argv. The registry cache is a `--depth=1`
clone, which implies `--single-branch`.

Two rules for every clone here:
  - Build the URL with `Path.as_uri()`. `--depth` is silently ignored for
    plain-path local clones, so the URL form is load-bearing — and an f-string
    over a `WindowsPath` yields `file://C:\\...`, which git rejects (the
    windows-test CI job runs this file).
  - Set `user.email` / `user.name` in the clone: production `commit_all`
    injects no identity, unlike the fake.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from mintd._registry_git_ops import (
    GitHubAccessMissing,
    BranchInfo,
    GitOpError,
    GitPushRejected,
    PRConflictError,
    RegistryBranchExists,
    SubprocessRegistryGitOps,
)
from mintd.check import _git_error_summary

from tests._harness.git import _git


def _seed_update_branch(remote: Path, work: Path, *, with_pending: bool) -> None:
    """Push an `update/x` branch to `remote`, then advance `main` past it so
    the two histories genuinely diverge (the production shape: an open catalog
    PR while other entries keep landing on main)."""
    seed = work / "seed"
    _git(["clone", str(remote), str(seed)])
    _git(["checkout", "-b", "update/x"], cwd=seed)
    (seed / "entry.yaml").write_text("v1\n", encoding="utf-8")
    if with_pending:
        (seed / ".mintd_pending.json").write_text("remote-copy\n", encoding="utf-8")
    _git(["add", "-A"], cwd=seed)
    _git(["commit", "-m", "Update x"], cwd=seed)
    _git(["push", "origin", "update/x"], cwd=seed)

    _git(["checkout", "main"], cwd=seed)
    (seed / "moved.txt").write_text("main moved on\n", encoding="utf-8")
    _git(["add", "-A"], cwd=seed)
    _git(["commit", "-m", "unrelated entry"], cwd=seed)
    _git(["push", "origin", "main"], cwd=seed)


def _shallow_cache(remote: Path, dest: Path) -> Path:
    _git(["clone", "--depth=1", remote.as_uri(), str(dest)])
    _git(["config", "user.email", "test@mintd"], cwd=dest)
    _git(["config", "user.name", "test"], cwd=dest)
    return dest


def test_push_branch_raises_registry_branch_exists_on_non_fast_forward(
    tmp_path: Path, remote_registry_empty: Path,
) -> None:
    """Shallow clones say "(fetch first)" where full clones say
    "(non-fast-forward)". Both must retype."""
    _seed_update_branch(remote_registry_empty, tmp_path, with_pending=False)
    cache = _shallow_cache(remote_registry_empty, tmp_path / "cache")
    ops = SubprocessRegistryGitOps()

    # Branch off main, the way the unfixed code did — a rival history.
    ops.checkout_new_branch(cache, "update/x")
    (cache / "entry.yaml").write_text("rival\n", encoding="utf-8")
    ops.commit_all(cache, "Update x")

    with pytest.raises(RegistryBranchExists) as exc:
        ops.push_branch(cache, "update/x")
    assert exc.value.branch == "update/x"
    assert isinstance(exc.value, GitOpError)


@pytest.mark.parametrize("push", ["push_branch", "delete_remote_branch"])
def test_no_registry_push_sends_a_tag_under_push_follow_tags(
    tmp_path: Path, remote_registry_empty: Path, push: str,
) -> None:
    """With push.followTags, git also sends every annotated tag the pushed
    commits reach, on a --delete too; mintd never pushes a tag. Mutation: drop
    --no-follow-tags from either push -> the tag on origin, red."""
    cache = _shallow_cache(remote_registry_empty, tmp_path / "cache")
    ops = SubprocessRegistryGitOps()
    ops.checkout_new_branch(cache, "update/x")
    (cache / "entry.yaml").write_text("x\n", encoding="utf-8")
    ops.commit_all(cache, "Update x")
    if push == "delete_remote_branch":
        ops.push_branch(cache, "update/x")  # before the tag, so only the delete could send it
    _git(["config", "push.followTags", "true"], cwd=cache)
    _git(["tag", "-a", "v9.9.9", "-m", "a local tag"], cwd=cache)

    getattr(ops, push)(cache, "update/x")
    assert _git(["tag", "--list"], cwd=remote_registry_empty).strip() == ""


def test_push_branch_leaves_other_failures_as_plain_git_op_error(
    tmp_path: Path, remote_registry_empty: Path,
) -> None:
    """The retype is deliberately narrow — a push to a remote that isn't
    there is not a branch collision."""
    cache = _shallow_cache(remote_registry_empty, tmp_path / "cache")
    _git(["remote", "set-url", "origin", str(tmp_path / "gone.git")], cwd=cache)
    ops = SubprocessRegistryGitOps()
    ops.checkout_new_branch(cache, "update/x")

    with pytest.raises(GitOpError) as exc:
        ops.push_branch(cache, "update/x")
    assert not isinstance(exc.value, RegistryBranchExists)


def test_open_pr_conflict_carries_real_branch(tmp_path: Path) -> None:
    """`_gh` is generic and raises with a "(unknown)" placeholder; `open_pr`
    knows the branch and must re-raise with it."""

    class _ConflictingOps(SubprocessRegistryGitOps):
        def _gh(self, args: list[str], *, cwd: Path) -> str:
            raise PRConflictError(branch="(unknown)")

    with pytest.raises(PRConflictError) as exc:
        _ConflictingOps().open_pr(tmp_path, title="t", body="b", head="update/x")
    assert exc.value.branch == "update/x"


@pytest.mark.parametrize("call", [
    lambda ops, d: ops.remote_tag_target(d, "v0.1.0"),
    lambda ops, d: ops.open_pr(d, title="t", body="b", head="register/x"),
])
def test_timeouts_surface_as_git_op_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call,
) -> None:
    """`_git`/`_gh` run under a wall timeout. `subprocess.TimeoutExpired` is
    neither FileNotFoundError nor CalledProcessError, so without an explicit
    arm it escapes untyped: a raw traceback out of register's PR, or out of
    release's tag probe."""
    from tests._harness.access import answer_access_check, is_access_check

    def _timeout(argv: list[str], **kw: object) -> object:
        if is_access_check(argv):  # the check passes, so `_git`'s own handler is the one reached
            return answer_access_check(argv)
        raise subprocess.TimeoutExpired(cmd=argv, timeout=30.0)

    monkeypatch.setattr(subprocess, "run", _timeout)

    with pytest.raises(GitOpError) as exc:
        call(SubprocessRegistryGitOps(), tmp_path)
    assert not isinstance(exc.value, GitHubAccessMissing)
    assert "timed out" in exc.value.stderr


def test_failed_clone_reports_gits_fatal_line_not_the_progress_blob(
    tmp_path: Path,
) -> None:
    """A cold registry cache is a `clone`, and `run_streaming` captures stderr
    as newline-STRIPPED segments. Joined with `""`, git's five lines became one
    blob — `...does not appear to be a git repositoryfatal: Could not read from
    remote repository.Please make sure you have the correct access rightsand
    the repository exists.` — and `_git_error_summary`'s first-non-blank-line
    rule then returned that whole blob, led by a `Cloning into '<temp cache
    path>'...` progress line naming a directory the user never chose.

    That is what mintd printed to anyone who followed its own
    recovery hint and deleted the cache. `fetch` never showed it (it goes
    through `_git`/`capture_output`, which keeps real newlines), so the
    warm-cache path looked fine and no fake could see the difference: this
    needs the real `clone`.

    Mutations: `"\\n".join` -> `"".join` in `clone`, or dropping the
    `Cloning into` skip in `_git_error_summary` -> this reddens.
    """
    with pytest.raises(GitOpError) as exc:
        SubprocessRegistryGitOps().clone(
            (tmp_path / "nope.git").as_uri(), tmp_path / "cache"
        )

    assert len(exc.value.stderr.splitlines()) > 1
    summary = _git_error_summary(exc.value)
    # The CAUSE, not merely a `fatal:` prefix: git names the unusable path on
    # its own second line, ahead of the generic `Could not read from remote
    # repository.`, and that first one is the line the user needs.
    assert "does not appear to be a git repository" in summary, summary
    assert "Cloning into" not in summary


def test_summary_keeps_the_ssh_cause_that_precedes_gits_generic_fatal() -> None:
    """Over SSH the informative line arrives BEFORE `fatal:`.

    Captured from real `git clone` against an unresolvable host. A `fatal:`
    preference returns `Could not read from remote repository.`, which names
    neither the host nor the reason; the first non-progress line names both.
    Registry URLs are HTTPS in this lab's own config, so nothing in CI walks
    this path -- hence the recorded stderr rather than a live clone.

    Mutation: prefer `fatal:` in `_git_error_summary` -> this reddens.
    """
    ssh_stderr = (
        "Cloning into '/var/folders/tmp/cache'...\n"
        "ssh: Could not resolve hostname r.example: nodename nor servname "
        "provided, or not known\n"
        "fatal: Could not read from remote repository.\n"
        "\n"
        "Please make sure you have the correct access rights\n"
        "and the repository exists.\n"
    )
    summary = _git_error_summary(GitOpError(["git", "clone", "…"], ssh_stderr))
    assert summary.startswith("ssh: Could not resolve hostname r.example"), summary

    # HTTPS, where git puts the cause on the `fatal:` line itself: same rule,
    # same answer -- so the skip costs the common case nothing.
    https_stderr = (
        "Cloning into '/var/folders/tmp/cache'...\n"
        "fatal: unable to access 'https://r.example/x.git/': "
        "Could not resolve host: r.example\n"
    )
    summary = _git_error_summary(GitOpError(["git", "clone", "…"], https_stderr))
    assert summary.startswith("fatal: unable to access"), summary


def test_git_env_pins_the_message_language() -> None:
    """`git_env()` is the whole fix, so pin its two keys and its inheritance.

    Mutation: drop either key from `_git_invoke.git_env` -> this test fails.
    """
    from mintd._git_invoke import git_env

    env = git_env()

    assert env["LC_ALL"] == "C"
    # gettext consults LANGUAGE ahead of LC_ALL, so pinning LC_ALL alone is
    # not enough on a machine that exports both.
    assert env["LANGUAGE"] == ""
    # It is the parent env PLUS those two, not a replacement: a git that
    # cannot see PATH, HOME or SSH_AUTH_SOCK cannot reach a remote at all.
    assert "PATH" in env


def test_git_and_dvc_may_use_only_the_transports_mintd_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every git mintd runs, and dvc's, gets GIT_ALLOW_PROTOCOL: git's always-allowed
    transports and file, or an exported list narrowed to them, never widened.

    Mutations: drop the key from `git_env` or from `dvc_env`; use an exported list
    as it is -> this test fails."""
    from mintd._dvc_invoke import dvc_env
    from mintd._git_invoke import git_env

    monkeypatch.delenv("GIT_ALLOW_PROTOCOL", raising=False)
    assert git_env()["GIT_ALLOW_PROTOCOL"] == dvc_env()["GIT_ALLOW_PROTOCOL"] == "file:git:http:https:ssh"
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "https:ext")
    assert git_env()["GIT_ALLOW_PROTOCOL"] == dvc_env()["GIT_ALLOW_PROTOCOL"] == "https"


def test_git_speaks_english_to_mintd_even_when_the_user_does_not() -> None:
    """The defect, end to end, against the real git binary.

    `check`'s `_git_error_summary` picks git's `fatal:` line out of a failed
    clone's stderr so the user sees the cause rather than the
    `Cloning into '<temp cache path>'...` progress line naming a directory
    they never chose. git translates that word: under a German locale it is
    `Schwerwiegend:`, the prefix never matches, and the summary falls back to
    the progress line -- the exact symptom, reintroduced on any machine whose
    locale is not English, with a green suite everywhere else.

    Skipped rather than xfailed where the locale is unavailable: a runner
    without German generated has git answering in English regardless, so the
    assertion would pass for the wrong reason.

    Mutation: revert `git_env` to `dict(os.environ)` -> this test sees
    `Schwerwiegend:`. It spawns git DIRECTLY, so it says nothing about whether
    any call site passes `git_env()`; that is
    `test_every_parsed_git_spawn_actually_passes_git_env`'s job.
    """
    import os
    import subprocess

    from mintd._git_invoke import git_env

    hostile = {**os.environ, "LC_ALL": "de_DE.UTF-8", "LANGUAGE": "de"}
    argv = ["git", "clone", "/nonexistent-repo-for-this-test.git", "/tmp/never-created"]

    speaks_german = subprocess.run(argv, capture_output=True, text=True, env=hostile)
    if "Schwerwiegend" not in speaks_german.stderr:
        pytest.skip("this machine's git has no German locale, so there is nothing to defeat")

    with_pin = subprocess.run(argv, capture_output=True, text=True, env={**hostile, **git_env()})

    first = next(ln for ln in with_pin.stderr.splitlines() if ln.strip())
    assert first.startswith("fatal:"), f"git answered mintd in the user's language: {first!r}"


def test_every_function_that_spawns_git_passes_an_explicit_env() -> None:
    """No git spawn in `src/mintd/` may inherit the ambient environment.

    Twin of `test_every_function_that_spawns_dvc_passes_an_explicit_env`, and
    for a sharper reason: dvc's inherited env leaked telemetry, git's leaks the
    user's LANGUAGE into output mintd then parses. `git_env()` only helps the
    call sites that pass it.

    Mutation: delete `env=git_env()` from any git spawn in `_init_ops.py`,
    `_registry_git_ops.py` or `_producer_git_ops.py`, or weaken one to
    `env=None` -- which is an `env` keyword and still inherits.
    """
    import ast

    src = Path(__file__).resolve().parents[1] / "src" / "mintd"
    # `_run_step` is init's runner (`_init_ops.SubprocessInitOps`), called with the literal argv and the env.
    spawners = {"run", "Popen", "run_streaming", "_run_step"}
    offenders: list[str] = []
    checked = 0

    for path in sorted(src.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call):
                    continue
                name = (
                    node.func.attr
                    if isinstance(node.func, ast.Attribute)
                    else getattr(node.func, "id", None)
                )
                if name not in spawners:
                    continue
                # Scanned per CALL on the argv itself, not per function: git is
                # spawned from three modules with no shared chokepoint, and the
                # argv is always a literal list starting with "git".
                argv = node.args[0] if node.args else None
                first = None
                if isinstance(argv, (ast.List, ast.Tuple)) and argv.elts:
                    head = argv.elts[0]
                    if isinstance(head, ast.Constant):
                        first = head.value
                if first != "git":
                    continue
                checked += 1
                env_kw = next((k for k in node.keywords if k.arg == "env"), None)
                value = env_kw.value if env_kw is not None else None
                builder = None
                if isinstance(value, ast.Call):
                    builder = (
                        value.func.attr
                        if isinstance(value.func, ast.Attribute)
                        else getattr(value.func, "id", None)
                    )
                if builder != "git_env":
                    offenders.append(
                        f"{path.name}:{node.lineno} in {fn.name}() — "
                        f"env={ast.unparse(value) if value is not None else 'ABSENT'}"
                    )

    assert offenders == [], f"git spawned with an inherited env: {offenders}"
    # Guard the scanner itself: a matcher that finds nothing passes vacuously.
    # 4 = `_init_ops.py`'s git_init / git_add / git_rm_cached / git_origin_url,
    # whose stderr mintd never parses. The four sites that matter build their
    # argv into a local first (`cmd`, `argv`) and this scanner cannot see them
    # at all -- `test_every_parsed_git_spawn_actually_passes_git_env` covers
    # those. `>=` not `==`: a correct new literal-argv spawn should not redden
    # a test about inherited envs, while a FALLING count means one moved out
    # of view.
    assert checked >= 4, f"literal-argv git spawn sites moved: {checked}"


@pytest.mark.parametrize(
    "spawn",
    ["clone", "_git", "_gh", "producer_run"],
)
def test_every_parsed_git_spawn_actually_passes_git_env(
    spawn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The four spawn sites whose output mintd PARSES, driven for real.

    The AST scanner above only matches a literal `["git", ...]` argv, so it
    sees none of these four -- delete `env=git_env()` from all of them and it
    still passes, as does every other test in this file. They are also the
    only four whose stderr is classified (`_git_error_summary`,
    `_classify_stderr`), which is exactly where a translated message does
    damage.

    Each entry point is called for real and the spawn primitive is replaced
    with a recorder that raises immediately: the env is built before the
    process would start, so nothing has to run for the assertion to hold.

    Mutation: drop `env=git_env()` from `SubprocessRegistryGitOps.clone`,
    `._git`, `._gh` or `_producer_git_ops._run` -> the matching case reddens.
    """
    from mintd import _subprocess
    from mintd._producer_git_ops import GitArchiveFetcher
    from tests._harness.access import answer_access_check, is_access_check

    seen: list[dict[str, str]] = []

    def record(*args: object, **kwargs: object) -> object:
        argv = args[0] if args else kwargs.get("argv") or kwargs.get("args")
        if isinstance(argv, list) and is_access_check(argv):  # the access check first: answered, not recorded
            return answer_access_check(argv)
        env = kwargs.get("env")
        seen.append(dict(env) if isinstance(env, dict) else {})
        raise FileNotFoundError("recorded the env; no process needed")

    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(_subprocess, "run_streaming", record)

    ops = SubprocessRegistryGitOps()
    # B017: each spawn path wraps the sentinel differently (FileNotFoundError
    # raw, GitOpError from the registry seam, FetchError from the producer seam).
    # The assertion is on the recorded env, not on the exception type.
    with pytest.raises(Exception):  # noqa: B017
        if spawn == "clone":
            ops.clone("https://r.example/x.git", tmp_path / "cache")
        elif spawn == "_git":
            ops.fetch(tmp_path)
        elif spawn == "_gh":
            ops.open_pr(tmp_path, title="t", body="b", head="some-branch")
        else:
            GitArchiveFetcher().fetch_metadata_at("https://r.example/x.git", "deadbeef")

    assert seen, f"{spawn} never reached a spawn primitive"
    assert seen[0].get("LC_ALL") == "C", f"{spawn} inherited the user's locale: {seen[0]}"
    assert seen[0].get("LANGUAGE") == "", f"{spawn} inherited LANGUAGE: {seen[0]}"


def test_a_clone_passes_its_branch_as_one_word(monkeypatch, tmp_path: Path) -> None:
    """`--branch=<rev>`, one word, as `dvc import --rev=<rev>` is. git's
    `--branch` takes the next word whatever it is (git 2.48.1 reads
    `--branch --upload-pack=<cmd>` as a branch it can't find), so this is the
    second line of defence, not the first. Mutation: `["--branch", branch]` -> red."""
    from types import SimpleNamespace

    from mintd import _subprocess

    seen: list[list[str]] = []
    monkeypatch.setattr(_subprocess, "run_streaming", lambda argv, **_: seen.append(argv) or SimpleNamespace(
        returncode=0, stdout_lines=[], stderr_lines=[]))
    SubprocessRegistryGitOps().clone(str(tmp_path / "producer.git"), tmp_path / "dst", branch="-x")

    assert "--branch=-x" in seen[0]


def test_restore_index_puts_back_what_the_index_held_before(tmp_path: Path) -> None:
    """What `dvc import` under `core.autostage` leaves (a committed pointer
    re-staged, a new pointer and `.gitignore` staged) is undone in git's index
    and only there. Run from a subdirectory whose name has a space: the
    restore's `--cacheinfo` path is repo-root-relative, its pathspecs are not.
    Mutation: drop the `--show-prefix` -> the entry lands at the repo root.
    """
    repo = tmp_path / "repo"
    sub = repo / "data" / "imports x"
    sub.mkdir(parents=True)
    _git(["init", "-q", "-b", "main"], cwd=repo)
    (sub / "old.dvc").write_text("v1\n")
    _git(["add", "-A"], cwd=repo)
    _git(["commit", "-q", "-m", "seed"], cwd=repo)
    ops = SubprocessRegistryGitOps()
    names = ["old.dvc", "new.dvc", ".gitignore"]
    before = ops.index_entries(sub, names)
    assert set(before) == {"old.dvc"}

    (sub / "old.dvc").write_text("v2\n")
    (sub / "new.dvc").write_text("new\n")
    (sub / ".gitignore").write_text("/new\n")
    _git(["add", "-A"], cwd=repo)

    ops.restore_index(sub, names, before)

    assert _git(["diff", "--cached", "--name-only"], cwd=repo).strip() == ""
    assert (sub / "old.dvc").read_text() == "v2\n"  # the working tree is untouched
    assert (sub / "new.dvc").is_file()
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(GitOpError):
        ops.index_entries(plain, names)  # the import lane skips the restore on this


def test_restore_index_drops_a_staged_file_the_index_never_held_and_spares_siblings(
    tmp_path: Path,
) -> None:
    """The pointer was on disk but not staged before the import (an earlier
    import ran with autostage off), dvc's autostage staged its new version,
    and the cleanup wrote the old bytes back. The index entry now matches
    neither the file nor HEAD, which `git rm --cached` refuses; the restore
    must still drop it. Its name holds glob characters that would also match
    the committed sibling `final.dvc`, which must not be touched.

    Mutations: `rm --cached` for `--force-remove` -> GitOpError; drop
    `:(literal)` -> the sibling's entry is snapshotted and rewritten.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q", "-b", "main"], cwd=repo)
    (repo / "final.dvc").write_text("keep\n")
    _git(["add", "-A"], cwd=repo)
    _git(["commit", "-q", "-m", "seed"], cwd=repo)
    name = "fin[a]l.dvc"
    (repo / name).write_text("v1\n")
    ops = SubprocessRegistryGitOps()
    before = ops.index_entries(repo, [name])
    assert before == {}

    (repo / name).write_text("v2\n")
    _git(["add", "--", f":(literal){name}"], cwd=repo)
    (repo / name).write_text("v1\n")
    ops.restore_index(repo, [name], before)

    assert _git(["diff", "--cached", "--name-only"], cwd=repo).strip() == ""
    assert _git(["status", "--porcelain"], cwd=repo).strip() == "?? fin[a]l.dvc"


def test_uncommitted_pointers_names_only_pointer_files_that_differ_from_head(
    tmp_path: Path,
) -> None:
    """Every way a pointer can differ from HEAD, under user config that
    would hide some of them, and nothing that is not a pointer."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q", "-b", "main"], cwd=repo)
    for rel in (".dvc/config", "data/a.dvc", "data/old.dvc", "dvc.lock", "data/sub/dvc.lock", "foodvc.lock"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("v1\n")
    _git(["add", "-A"], cwd=repo)
    _git(["commit", "-q", "-m", "seed"], cwd=repo)
    _git(["config", "status.showUntrackedFiles", "no"], cwd=repo)
    for rel in (".dvc/config", "data/a.dvc", "foodvc.lock", "data/sub/dvc.lock"):
        (repo / rel).write_text("v2\n")
    _git(["add", "data/sub/dvc.lock"], cwd=repo)
    _git(["rm", "-q", "dvc.lock"], cwd=repo)
    _git(["mv", "data/old.dvc", "data/new.dvc"], cwd=repo)
    (repo / "data" / "sp ace.dvc").write_text("new\n")
    (repo / "new" / "deep").mkdir(parents=True)
    (repo / "new" / "deep" / "x.dvc").write_text("new\n")

    assert sorted(SubprocessRegistryGitOps().uncommitted_pointers(repo)) == [
        "data/a.dvc", "data/new.dvc", "data/old.dvc", "data/sp ace.dvc",
        "data/sub/dvc.lock", "dvc.lock", "new/deep/x.dvc",
    ]
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(GitOpError) as exc:
        SubprocessRegistryGitOps().uncommitted_pointers(plain)
    assert "not a git repository" in exc.value.stderr  # register refuses on it




def test_uncommitted_files_is_everything_git_status_shows(tmp_path: Path) -> None:
    """`register`'s question: is the working tree exactly the commit? A
    tracked change, an untracked file and an untracked directory (one entry)
    count, under `status.showUntrackedFiles=no` too; an ignored file does
    not. The pointer query sees a root-level pointer from a subdirectory,
    since `dvc push` uploads the whole repo from there.

    Mutations: `--untracked-files=no` -> the untracked entries vanish; drop
    `top` from the pointer pathspecs -> the subdirectory query misses
    `dvc.lock`.
    """
    repo = tmp_path / "repo"
    (repo / "code").mkdir(parents=True)
    (repo / "dvc.yaml").write_text("v1\n")
    (repo / ".gitignore").write_text("ignored.log\n")
    _git(["init", "-q", "-b", "main"], cwd=repo)
    _git(["add", "-A"], cwd=repo)
    _git(["commit", "-q", "-m", "seed"], cwd=repo)
    _git(["config", "status.showUntrackedFiles", "no"], cwd=repo)
    (repo / "dvc.yaml").write_text("v2\n")
    (repo / "dvc_vars.yaml").write_text("new\n")
    (repo / "scratch" / "deep").mkdir(parents=True)
    (repo / "scratch" / "deep" / "a.txt").write_text("new\n")
    (repo / "ignored.log").write_text("noise\n")
    (repo / "dvc.lock").write_text("new\n")
    ops = SubprocessRegistryGitOps()

    assert sorted(ops.uncommitted_files(repo)) == ["dvc.lock", "dvc.yaml", "dvc_vars.yaml", "scratch/"]
    assert ops.uncommitted_pointers(repo / "code") == ["dvc.lock"]


def test_uncommitted_files_survives_a_path_that_is_not_utf8(tmp_path: Path) -> None:
    """`-z` hands paths over as raw bytes. A name that is not UTF-8 (Latin-1
    from a Windows zip, say) comes back as the string Python itself makes of
    those bytes, not a UnicodeDecodeError past `except GitOpError`. The entry
    goes into the index directly, since not every filesystem accepts such a
    name.

    Mutations: decode strictly -> UnicodeDecodeError; `errors="replace"` ->
    U+FFFD, a name no other git call can find again.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q", "-b", "main"], cwd=repo)
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=repo, input=b"x\n",
        capture_output=True, check=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "update-index", "--index-info"], cwd=repo,
        input=b"100644 " + blob + b"\tcaf\xe9.csv\n", capture_output=True, check=True,
    )

    assert SubprocessRegistryGitOps().uncommitted_files(repo) == [b"caf\xe9.csv".decode("utf-8", "surrogateescape")]


def _index(repo: Path) -> bytes:
    return subprocess.run(
        ["git", "ls-files", "--stage", "-z"], cwd=repo, capture_output=True, check=True
    ).stdout


@pytest.mark.skipif(sys.platform == "win32", reason="argv is UTF-16 on Windows; git emits UTF-8 there")
def test_restore_index_round_trips_a_name_that_is_not_utf8(tmp_path: Path) -> None:
    """A failed import puts back the index entry dvc's autostage replaced. A
    name that is not UTF-8 must reach `update-index` as the bytes git gave:
    decoded with U+FFFD it named a path that does not exist, so a phantom
    entry was added and the broken pointer stayed staged. Index-only, since
    not every filesystem accepts such a name.

    Mutation: `errors="replace"` -> an extra entry; the original is not back.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q", "-b", "main"], cwd=repo)

    def stage(content: bytes) -> None:
        blob = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], cwd=repo, input=content,
            capture_output=True, check=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "update-index", "--add", "--index-info"], cwd=repo,
            input=b"100644 " + blob + b"\tcaf\xe9.dvc\n", capture_output=True, check=True,
        )

    ops = SubprocessRegistryGitOps()
    name = os.fsdecode(b"caf\xe9.dvc")
    stage(b"good pointer\n")
    before = _index(repo)
    entries = ops.index_entries(repo, [name])
    assert list(entries) == [name]

    stage(b"broken pointer\n")  # what dvc's core.autostage leaves
    ops.restore_index(repo, [name], entries)

    assert _index(repo) == before


def test_pointer_queries_ignore_an_inherited_literal_pathspecs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """git exports GIT_LITERAL_PATHSPECS=1 to hooks and aliases run under
    `--literal-pathspecs` (Magit passes it on every call). Literal mode turns
    off the `:(top,glob)` and `:(literal)` magic: the pointer check matched
    nothing, and `index_entries` came back empty, so a rollback dropped the
    tracked pointer from the index.

    Mutation: pass the parent's pathspec variables through `git_env()` -> both
    queries come back empty.
    """
    repo = tmp_path / "repo"
    (repo / "data").mkdir(parents=True)
    (repo / "data" / "final.dvc").write_text("v1\n")
    _git(["init", "-q", "-b", "main"], cwd=repo)
    _git(["add", "-A"], cwd=repo)
    _git(["commit", "-q", "-m", "seed"], cwd=repo)
    (repo / "data" / "final.dvc").write_text("v2\n")
    monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "1")

    ops = SubprocessRegistryGitOps()
    assert ops.uncommitted_pointers(repo) == ["data/final.dvc"]
    assert list(ops.index_entries(repo / "data", ["final.dvc"])) == ["final.dvc"]


def test_uncommitted_pointers_lists_an_unstaged_pointer_once(tmp_path: Path) -> None:
    """`git rm --cached` shows a path twice: a staged delete, then untracked.

    Mutation: drop the de-duplication -> `["a.dvc", "a.dvc"]`.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.dvc").write_text("x\n")
    _git(["init", "-q", "-b", "main"], cwd=repo)
    _git(["add", "-A"], cwd=repo)
    _git(["commit", "-q", "-m", "seed"], cwd=repo)
    _git(["rm", "-q", "--cached", "a.dvc"], cwd=repo)

    assert SubprocessRegistryGitOps().uncommitted_pointers(repo) == ["a.dvc"]


# ---------------------------------------------------------------------------
# `data push`'s commit lane: real git, one test per seam method
# ---------------------------------------------------------------------------


def _repo(tmp_path: Path, name: str = "work") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(["init", "-q", "-b", "main"], cwd=repo)
    for key, value in (("user.email", "test@mintd"), ("user.name", "test"), ("commit.gpgsign", "false")):
        _git(["config", key, value], cwd=repo)  # commit_paths uses the repo's own identity
    (repo / "seed.txt").write_text("seed\n")
    _git(["add", "-A"], cwd=repo)
    _git(["commit", "-q", "-m", "seed"], cwd=repo)
    return repo


def _with_origin(tmp_path: Path, repo: Path) -> Path:
    origin = tmp_path / "origin.git"
    _git(["init", "-q", "--bare", "-b", "main", str(origin)])
    _git(["remote", "add", "origin", str(origin)], cwd=repo)
    _git(["push", "-q", "-u", "origin", "main"], cwd=repo)
    return origin


def test_commit_paths_commits_exactly_the_named_paths(tmp_path: Path) -> None:
    """A `[` in a name stays literal, a separately staged file stays staged
    and out of the commit, an untracked file is not added. Mutation: commit
    with `add -A` / without `-- <paths>` -> notes.txt or junk.txt committed."""
    repo = _repo(tmp_path)
    (repo / "fin[a]l.dvc").write_text("a\n")
    (repo / "sp ace.dvc").write_text("b\n")
    (repo / "notes.txt").write_text("draft\n")
    _git(["add", "notes.txt"], cwd=repo)
    (repo / "junk.txt").write_text("junk\n")

    SubprocessRegistryGitOps().commit_paths(repo, ["fin[a]l.dvc", "sp ace.dvc"], "pin")

    assert sorted(_git(["show", "--name-only", "--format=", "HEAD"], cwd=repo).splitlines()) == [
        "fin[a]l.dvc", "sp ace.dvc",
    ]
    status = _git(["status", "--porcelain"], cwd=repo)
    assert "A  notes.txt" in status and "?? junk.txt" in status


def test_tracked_changes_reports_staged_and_modified_not_untracked(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "new.txt").write_text("n\n")
    _git(["add", "new.txt"], cwd=repo)
    _git(["rm", "-q", "--cached", "seed.txt"], cwd=repo)
    (repo / "loose.txt").write_text("l\n")
    changes = SubprocessRegistryGitOps().tracked_changes(repo)
    assert ("A ", "new.txt") in changes and ("D ", "seed.txt") in changes
    assert all(path != "loose.txt" for _, path in changes)


def test_head_text_reads_head_and_says_none_when_absent(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    ops = SubprocessRegistryGitOps()
    assert ops.head_text(repo, "seed.txt") == "seed\n"
    assert ops.head_text(repo, "missing.dvc") is None
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(GitOpError):  # not a repository: an error, not "absent"
        ops.head_text(plain, "seed.txt")


def test_repo_toplevel_names_the_enclosing_repository(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "sub").mkdir()
    nested = _repo(repo, "nested")
    ops = SubprocessRegistryGitOps()
    assert ops.repo_toplevel(repo / "sub").resolve() == repo.resolve()
    assert ops.repo_toplevel(nested).resolve() == nested.resolve()


def test_branch_info_reads_branch_upstream_and_ahead(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    ops = SubprocessRegistryGitOps()
    # No upstream: `ahead` counts the commits on no remote at all.
    assert ops.branch_info(repo) == BranchInfo("main", None, None, 1)
    _with_origin(tmp_path, repo)
    (repo / "more.txt").write_text("m\n")
    _git(["add", "more.txt"], cwd=repo)
    _git(["commit", "-q", "-m", "more"], cwd=repo)
    assert ops.branch_info(repo) == BranchInfo("main", "origin", "refs/heads/main", 1)
    _git(["checkout", "-q", "--detach"], cwd=repo)
    assert ops.branch_info(repo).branch is None


def test_push_to_honours_an_upstream_with_another_name(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    origin = _with_origin(tmp_path, repo)
    _git(["checkout", "-q", "-b", "local-name"], cwd=repo)
    (repo / "x.txt").write_text("x\n")
    _git(["add", "x.txt"], cwd=repo)
    _git(["commit", "-q", "-m", "x"], cwd=repo)
    SubprocessRegistryGitOps().push_to(repo, "origin", "refs/heads/main")
    assert _git(["rev-parse", "main"], cwd=origin) == _git(["rev-parse", "HEAD"], cwd=repo)


def test_push_to_types_a_rival_commit_and_leaves_a_hook_plain(tmp_path: Path) -> None:
    """A non-fast-forward rejection is `GitPushRejected`; a hook that declines
    is a plain `GitOpError`, because `git pull --rebase` is no fix for it."""
    repo = _repo(tmp_path)
    origin = _with_origin(tmp_path, repo)
    rival = tmp_path / "rival"
    _git(["clone", "-q", str(origin), str(rival)])
    (rival / "r.txt").write_text("r\n")
    _git(["add", "r.txt"], cwd=rival)
    _git(["commit", "-q", "-m", "rival"], cwd=rival)
    _git(["push", "-q", "origin", "main"], cwd=rival)
    (repo / "x.txt").write_text("x\n")
    _git(["add", "x.txt"], cwd=repo)
    _git(["commit", "-q", "-m", "x"], cwd=repo)
    ops = SubprocessRegistryGitOps()
    with pytest.raises(GitPushRejected):
        ops.push_to(repo, "origin", "refs/heads/main")

    hook = origin / "hooks" / "pre-receive"
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")  # LF, so Git for Windows' sh runs it
    hook.chmod(0o755)
    _git(["pull", "-q", "--rebase"], cwd=repo)
    with pytest.raises(GitOpError) as excinfo:
        ops.push_to(repo, "origin", "refs/heads/main")
    assert not isinstance(excinfo.value, GitPushRejected)


def test_push_to_sets_the_upstream_only_when_asked(tmp_path: Path) -> None:
    """Release and data push on a new branch leave it tracking origin's.
    Mutation: drop `-u` -> no upstream, red."""
    repo = _repo(tmp_path)
    origin = _with_origin(tmp_path, repo)
    ops = SubprocessRegistryGitOps()
    for branch, upstream in (("plain", False), ("tracked", True)):
        _git(["switch", "-q", "-c", branch, "main"], cwd=repo)
        ops.push_to(repo, "origin", f"refs/heads/{branch}", set_upstream=upstream)
        assert _git(["rev-parse", branch], cwd=origin) == _git(["rev-parse", "HEAD"], cwd=repo)
        tracks = _git(["for-each-ref", "--format=%(upstream:short)", f"refs/heads/{branch}"], cwd=repo).strip()
        assert tracks == (f"origin/{branch}" if upstream else "")


def test_commit_text_reads_a_file_as_a_commit_holds_it(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    first = _git(["rev-parse", "HEAD"], cwd=repo).strip()
    (repo / "seed.txt").write_text("changed\n")
    _git(["commit", "-q", "-am", "change"], cwd=repo)
    ops = SubprocessRegistryGitOps()
    assert ops.commit_text(repo, first, "seed.txt") == "seed\n"
    assert ops.head_text(repo, "seed.txt") == "changed\n"
    assert ops.commit_text(repo, first, "missing.txt") is None


def test_switch_new_branch_never_resets_one_that_exists(tmp_path: Path) -> None:
    """Mutation: `checkout -B` -> taken moves to HEAD, red."""
    repo = _repo(tmp_path)
    old = _git(["rev-parse", "HEAD"], cwd=repo).strip()
    _git(["branch", "taken"], cwd=repo)
    _git(["commit", "-q", "--allow-empty", "-m", "later"], cwd=repo)
    ops = SubprocessRegistryGitOps()
    with pytest.raises(GitOpError):
        ops.switch_new_branch(repo, "taken")
    assert _git(["rev-parse", "taken"], cwd=repo).strip() == old
    ops.switch_new_branch(repo, "fresh")
    assert _git(["symbolic-ref", "--short", "HEAD"], cwd=repo).strip() == "fresh"


def test_branch_exists_says_where_and_raises_when_origin_cant_answer(tmp_path: Path) -> None:
    """Mutation: read a failed ls-remote as no branch -> red."""
    repo = _repo(tmp_path)
    _with_origin(tmp_path, repo)
    _git(["branch", "here-only"], cwd=repo)
    _git(["push", "-q", "origin", "HEAD:refs/heads/origin-only"], cwd=repo)
    ops = SubprocessRegistryGitOps()
    assert [ops.branch_exists(repo, b) for b in ("here-only", "origin-only", "nowhere")] == ["here", "on origin", None]
    _git(["remote", "set-url", "origin", str(tmp_path / "missing.git")], cwd=repo)
    with pytest.raises(GitOpError):
        ops.branch_exists(repo, "nowhere")


def test_remote_url_and_count_ahead(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    origin = _with_origin(tmp_path, repo)
    base = _git(["rev-parse", "HEAD"], cwd=repo).strip()
    for n in ("one", "two"):
        _git(["commit", "-q", "--allow-empty", "-m", n], cwd=repo)
    ops = SubprocessRegistryGitOps()
    assert ops.remote_url(repo, "origin") == str(origin) and ops.remote_url(repo, "gone") is None
    assert ops.count_ahead(repo, base) == 2 and ops.count_ahead(repo, base, "refs/heads/nope") is None


def test_remote_default_branch_asks_the_remote(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _with_origin(tmp_path, repo)
    ops = SubprocessRegistryGitOps()
    assert ops.remote_default_branch(repo, "origin") == "main"
    _git(["remote", "add", "gone", str(tmp_path / "missing.git")], cwd=repo)
    assert ops.remote_default_branch(repo, "gone") is None


def test_remote_tag_target_names_the_commit_of_each_kind_of_tag(tmp_path: Path) -> None:
    """The peeled commit of an annotated tag, the commit of a lightweight one,
    None for a tag origin lacks; and a raise when origin can't answer, so a
    failed probe never reads as a free tag. Mutations: read only the plain line
    (an annotated tag names its tag object) -> red; drop the plain-line
    fallback -> the lightweight tag reads as absent, red; catch the error and
    return None -> red."""
    repo = _repo(tmp_path)
    _with_origin(tmp_path, repo)
    first = _git(["rev-parse", "HEAD"], cwd=repo).strip()
    _git(["tag", "-a", "v0.1.0", "-m", "annotated"], cwd=repo)
    (repo / "two.txt").write_text("two\n")
    _git(["add", "two.txt"], cwd=repo)
    _git(["commit", "-q", "-m", "two"], cwd=repo)
    second = _git(["rev-parse", "HEAD"], cwd=repo).strip()
    _git(["tag", "v0.2.0"], cwd=repo)
    _git(["push", "-q", "origin", "main", "v0.1.0", "v0.2.0"], cwd=repo)
    ops = SubprocessRegistryGitOps()
    assert ops.remote_tag_target(repo, "v0.1.0", "v0.2.0", "v9.9.9") == {
        "v0.1.0": first, "v0.2.0": second, "v9.9.9": None}
    _git(["remote", "set-url", "origin", str(tmp_path / "missing.git")], cwd=repo)
    with pytest.raises(GitOpError):
        ops.remote_tag_target(repo, "v0.1.0")


def test_remote_head_names_the_default_branch_and_its_tip(tmp_path: Path) -> None:
    """Release reads origin's tip from the same `ls-remote` as the branch's
    name, and checks that HEAD holds it."""
    repo = _repo(tmp_path)
    origin = _with_origin(tmp_path, repo)
    ops = SubprocessRegistryGitOps()
    tip = _git(["rev-parse", "main"], cwd=origin).strip()
    assert ops.remote_head(repo, "origin") == ("main", tip)
    assert ops.is_ancestor(repo, tip)
    assert not ops.is_ancestor(repo, "0" * 40)
    _git(["remote", "add", "gone", str(tmp_path / "missing.git")], cwd=repo)
    assert ops.remote_head(repo, "gone") is None


def test_has_commit_reads_an_unborn_branch_whose_name_prefixes_another(tmp_path: Path) -> None:
    """`for-each-ref refs/heads/feat` also lists `refs/heads/feat/x`: an
    orphan `feat` beside a committed `feat/x` is still a branch with no
    commit yet, and the main branch of a seeded repo has one.

    Mutation: test for-each-ref's output as non-empty -> the orphan reads
    as broken and raises, red.
    """
    repo = _repo(tmp_path)
    ops = SubprocessRegistryGitOps()
    assert ops.has_commit(repo) is True
    _git(["checkout", "-q", "-b", "feat/x"], cwd=repo)
    _git(["checkout", "-q", "--orphan", "feat"], cwd=repo)
    assert ops.has_commit(repo) is False


def _fake_gh(login: str):
    """A ``subprocess.run`` for the access check alone: gh's ``auth token`` answers as a gh that is ``login``
    ("missing" or "ready"), git's commands get the hermetic git's answers, and any other call raises, naming it.
    The runner's own gh never runs: on a busy Windows runner it outran the check's 15 s and read as "unreadable"."""
    from tests._harness.access import answer_access_check

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["gh", "auth", "token"] and login == "missing":
            raise FileNotFoundError(argv[0])
        return answer_access_check(argv)

    return run


@pytest.fixture(scope="module")
def _gh_state_cached_before_the_test() -> None:
    """What an earlier test on this worker could leave: gh read as missing, and a
    producer's refusal. Module-scoped, so pytest sets it up before conftest's
    per-test fixtures, whatever ran before. It starts from empty caches: a value an
    earlier test on this worker left there would otherwise be read instead."""
    from mintd import _registry_git_ops
    from tests._harness.access import clear_access_caches

    clear_access_caches()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(subprocess, "run", _fake_gh("missing"))
        assert _registry_git_ops._gh_state()[0] == "missing"
        assert _registry_git_ops.producer_refusal("https://github.com/example-org/demo") is not None


def test_each_test_reads_gh_afresh(_gh_state_cached_before_the_test: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """conftest clears what mintd caches once per process before every test, so one
    bad gh read fails that test only, not every later test on its worker. gh is a
    fake that reports ready, so a slow or missing gh on the runner can't fail it.
    Mutation: drop either cache_clear from clear_access_caches -> red."""
    from mintd import _registry_git_ops

    assert _registry_git_ops._gh_state.cache_info().currsize == 0
    assert _registry_git_ops.producer_refusal.cache_info().currsize == 0
    monkeypatch.setattr(subprocess, "run", _fake_gh("ready"))
    assert _registry_git_ops._gh_state()[0] == "ready"


@pytest.mark.parametrize(("helper", "is_gh"), [
    pytest.param("!gh auth git-credential", True, id="plain"),
    pytest.param("!'C:\\Program Files\\GitHub CLI\\gh.exe' auth git-credential", True, id="windows-single-quoted"),
    pytest.param('!"C:\\Program Files\\GitHub CLI\\gh.exe" auth git-credential', True, id="windows-double-quoted"),
    pytest.param("!'C:\\PROGRA~1\\GH.EXE' auth git-credential", True, id="windows-upper-case"),
    pytest.param("!/c/tools/gh.exe auth git-credential", True, id="msys-path"),
    pytest.param("!'/opt/GitHub CLI/gh' auth git-credential", True, id="posix-spaced-quoted"),
    pytest.param("!/opt/homebrew/bin/gh auth git-credential", True, id="posix-path"),
    pytest.param("!gh-wrapper auth git-credential", False, id="gh-wrapper"),
    pytest.param("!notgh auth git-credential", False, id="notgh"),
    pytest.param("!echo gh auth git-credential", False, id="echo"),
    pytest.param("gh", False, id="not-a-shell-helper"),
    pytest.param("osxkeychain", False, id="another-helper"),
    pytest.param("", False, id="empty"),
    pytest.param("!'C:\\Program Files\\GitHub CLI\\gh.exe auth git-credential", False, id="unbalanced-quote"),
    pytest.param("!gh auth", False, id="gh-auth-only"),
    pytest.param("!gh auth git-credentials", False, id="another-gh-command"),
    pytest.param("!gh auth git-credential ; curl x", False, id="then-semicolon"),
    pytest.param("!gh auth git-credential && evil", False, id="then-and"),
    pytest.param("!gh auth git-credential || evil", False, id="then-or"),
    pytest.param("!gh auth git-credential | tee /tmp/x", False, id="then-pipe"),
    pytest.param("!gh auth git-credential\nevil", False, id="then-newline"),
    pytest.param("!gh auth git-credential --extra", False, id="extra-word"),
])
def test_gh_helper_is_read_as_git_runs_it(helper: str, is_gh: bool) -> None:
    """A `!` helper runs through sh, so its words split as sh splits them: gh at any
    path, quoted or not (`gh auth setup-git` quotes it on Windows), then
    `auth git-credential`. A substring match refused every quoted path.
    Mutation: back to `"gh auth git-credential" in helper` -> the quoted cases, red."""
    from mintd._registry_git_ops import _is_gh_helper

    assert _is_gh_helper(helper) is is_gh


@pytest.mark.parametrize(("helper", "uses_gh"), [
    pytest.param("!'C:\\Program Files\\GitHub CLI\\gh.exe' auth git-credential", True, id="gh-quoted"),
    pytest.param("!gh-wrapper auth git-credential", False, id="gh-wrapper"),
])
def test_git_uses_gh_reads_the_helper_from_git_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, helper: str, uses_gh: bool,
) -> None:
    """Through git's own config file, where the backslashes are escaped: the value
    git hands back is the one gh wrote."""
    from mintd._registry_git_ops import _git_uses_gh

    config = tmp_path / "gitconfig"
    _git(["config", "--file", str(config), "--add", "credential.https://github.com.helper", helper], cwd=tmp_path)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    assert _git_uses_gh(None) is uses_gh


@pytest.mark.parametrize("call", [
    lambda ops, repo: ops.checkout(repo, "no-such-branch"),
    lambda ops, repo: ops.reset_hard(repo, "no-such-branch"),
], ids=["checkout", "reset-hard"])
def test_a_failed_local_call_points_at_gits_message_not_github(tmp_path: Path, call) -> None:
    """A local call reaches no remote, so GitHub access can't be why it failed: its hint points at git's own
    message. A caller's own advice still comes first (``specific_hint`` stays None). Mutation: the local hint
    dropped, so the GitHub access hint is back."""
    from mintd._registry_git_ops import GITHUB_ACCESS_HINT, specific_hint

    _git(["init", "-q", "-b", "main"], cwd=tmp_path)
    _git(["-c", "user.email=t@mintd", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "c"], cwd=tmp_path)

    with pytest.raises(GitOpError) as exc:
        call(SubprocessRegistryGitOps(), tmp_path)
    assert "no-such-branch" in exc.value.stderr
    assert exc.value.hint != GITHUB_ACCESS_HINT
    assert exc.value.hint is not None and "git's message above says why" in exc.value.hint
    assert specific_hint(exc.value) is None


def test_a_failed_network_call_whose_remote_isnt_known_keeps_the_github_hint(tmp_path: Path) -> None:
    """An option before the remote that may take a value hides which remote a fetch reaches, so access stays a
    possible cause and the GitHub hint stands."""
    from mintd._registry_git_ops import GITHUB_ACCESS_HINT

    _git(["init", "-q", "-b", "main"], cwd=tmp_path)
    _git(["remote", "add", "origin", str(tmp_path / "nowhere")], cwd=tmp_path)

    with pytest.raises(GitOpError) as exc:
        SubprocessRegistryGitOps()._git(["fetch", "--depth", "1"], cwd=tmp_path)
    assert exc.value.hint == GITHUB_ACCESS_HINT


@pytest.mark.parametrize(("argv", "has_git", "said", "hint"), [
    (["data", "clone", "no-such-product"], True, "pathspec 'main' did not match", "git's message above says why"),
    (["register", "project"], True, "pathspec 'main' did not match",
     "git's message above says why; fix it, then rerun `mintd register`"),
    (["data", "clone", "no-such-product"], False, "git not installed", "install git, or put it on your PATH"),
], ids=["data-clone", "register", "no-git"])
def test_a_registry_clone_git_cant_refresh_is_not_blamed_on_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], remote_registry_empty: Path,
    argv: list[str], has_git: bool, said: str, hint: str,
) -> None:
    """End to end: a refresh of mintd's registry clone starts with `git checkout -f main`, which fails on this
    computer: the clone has lost its `main`, or there is no git to run. The error says which and the hint what to do,
    never `gh auth status`. Mutations: register's GitHub advice for a local failure too -> register red; a missing
    git raised as a plain `GitOpError` -> no-git red."""
    from mintd import cli

    cache = tmp_path / "cache"
    registry = cache / "registry"
    _git(["clone", "-q", str(remote_registry_empty), str(registry)])
    _git(["checkout", "-q", "-b", "other"], cwd=registry)
    _git(["branch", "-q", "-D", "main"], cwd=registry)
    _git(["update-ref", "-d", "refs/remotes/origin/main"], cwd=registry)
    _git(["remote", "set-head", "origin", "-d"], cwd=registry)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        f"registry_url: '{remote_registry_empty}'\ncache_dir: '{cache}'\n", encoding="utf-8")
    monkeypatch.setenv("MINTD_CONFIG_DIR", str(config_dir))
    project = _repo(tmp_path, "project")
    minimal = Path(__file__).with_name("fixtures") / "metadata_v2_minimal.json"
    (project / "metadata.json").write_bytes(minimal.read_bytes())
    _git(["add", "-A"], cwd=project)
    _git(["commit", "-q", "-m", "metadata"], cwd=project)
    monkeypatch.chdir(tmp_path)
    if not has_git:
        monkeypatch.setenv("PATH", str(tmp_path / "no-bin"))

    rc = cli.main(argv)

    err = " ".join(capsys.readouterr().err.split())
    assert rc != 0
    assert said in err
    assert hint in err
    assert "gh auth" not in err
