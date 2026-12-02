"""Fake `RegistryGitOps` for tests.

Strategy: real local `git` for everything that's fast and authentic on the
local machine (clone, fetch, reset, checkout, commit, push). Stubs only the
`gh` operations (`open_pr`, `pr_exists_for_branch`).

A test fixture sets up a local bare repo as the "remote", and `push_branch`
pushes for real into that bare repo. `open_pr`:

  1. Records the PR (number, branch, title, body).
  2. **Simulates an immediate merge** by fast-forwarding the bare remote's
     `main` to the branch's tip. Production has a human reviewer + merge;
     tests want read-after-write semantics.

This means: after `client.register(m)` against a fake-backed
`GitCatalogClient`, a subsequent `client.fetch(m.project.name)` succeeds
(the entry is on main). In production, the entry would not be visible
until the human merged the PR.

Set `auto_merge_pr=False` to model production instead — the PR stays open
and `main` does not carry the entry, which is the state that exercises the
reuse-the-open-PR path in `GitCatalogClient.update`.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class FakePR:
    number: int
    branch: str
    title: str
    body: str
    base: str


@dataclass
class FakeTag:
    work_dir: Path
    name: str
    message: str


@dataclass
class ResetHardCall:
    work_dir: Path
    ref: str


@dataclass
class CloneCall:
    url: str
    dest: Path
    shallow: bool
    branch: str | None


@dataclass
class _FakeRegistryGitOps:
    """Real local-git + stubbed gh. See module docstring."""

    open_prs: dict[str, FakePR] = field(default_factory=dict)            # branch -> PR
    _next_pr: int = 100
    tag_calls: list[FakeTag] = field(default_factory=list)
    reset_hard_calls: list[ResetHardCall] = field(default_factory=list)
    clone_calls: list[CloneCall] = field(default_factory=list)
    auto_merge_pr: bool = True
    pr_exists_calls: list[str] = field(default_factory=list)
    tag_raises: Exception | None = None
    commit_all_raises: Exception | None = None
    push_with_tag_raises: Exception | None = None
    push_with_tag_calls: list[tuple[Path, str]] = field(default_factory=list)
    force_dirty: bool = False
    current_commit_value: str = "abcdef0"
    access_checks: list[tuple[Path, str, bool]] = field(default_factory=list)

    # ------------------------------------------------------------------
    # git (real)
    # ------------------------------------------------------------------

    def clone(
        self,
        url: str,
        dest: Path,
        *,
        shallow: bool = True,
        branch: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.clone_calls.append(CloneCall(url, Path(dest), shallow, branch))
        argv: list[str] = ["clone"]
        if branch:
            argv.extend(["--branch", branch])
        argv.extend([url, str(dest)])
        self._git(argv, cwd=None)

    def fetch(self, repo_dir: Path) -> None:
        self._git(["fetch", "origin"], cwd=repo_dir)

    def require_github_access(self, work_dir: Path, remote: str = "origin", *, push: bool = False) -> None:
        self.access_checks.append((Path(work_dir), remote, push))

    def reset_hard(self, repo_dir: Path, ref: str) -> None:
        self.reset_hard_calls.append(ResetHardCall(repo_dir, ref))
        self._git(["reset", "--hard", ref], cwd=repo_dir)

    def checkout(self, repo_dir: Path, ref: str, *, force: bool = False) -> None:
        args = ["checkout"]
        if force:
            args.append("-f")
        args.append(ref)
        self._git(args, cwd=repo_dir)

    def checkout_new_branch(self, repo_dir: Path, branch: str) -> None:
        # Mirrors production: -B force-creates-or-resets so retries work.
        self._git(["checkout", "-B", branch], cwd=repo_dir)

    def remote_branch_exists(self, repo_dir: Path, branch: str) -> bool:
        out = self._git(
            ["ls-remote", "--heads", "origin", f"refs/heads/{branch}"], cwd=repo_dir,
        )
        return bool(out.strip())

    def checkout_remote_branch(self, repo_dir: Path, branch: str) -> None:
        # Same three commands as production.
        self._git(["fetch", "origin", branch], cwd=repo_dir)
        self._git(["checkout", "-B", branch], cwd=repo_dir)
        self._git(["reset", "--hard", "FETCH_HEAD"], cwd=repo_dir)

    def commit_all(self, repo_dir: Path, message: str) -> None:
        if self.commit_all_raises:
            raise self.commit_all_raises
        self._git(["add", "-A"], cwd=repo_dir)
        # Configure local user.email/user.name so commits don't require a global config.
        self._git(["-c", "user.email=test@mintd", "-c", "user.name=test", "commit", "-m", message],
                  cwd=repo_dir)

    def index_entries(self, work_dir: Path, names: list[str]) -> dict[str, str]:
        # Delegates: this fake's `_git` leaks `CalledProcessError`, and the
        # import lane routes on the typed `GitOpError` (a non-repo skips).
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().index_entries(work_dir, names)

    def ignored_files(self, work_dir: Path, paths: list[str]) -> list[str]:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().ignored_files(work_dir, paths)

    def listed_files(self, work_dir: Path, paths: list[str]) -> list[str]:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().listed_files(work_dir, paths)

    def restore_index(self, work_dir: Path, names: list[str], entries: dict[str, str]) -> None:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        SubprocessRegistryGitOps().restore_index(work_dir, names, entries)

    def push_branch(self, repo_dir: Path, branch: str) -> None:
        self._git(["push", "-u", "origin", branch], cwd=repo_dir)

    def push_with_tag(self, work_dir: Path, tag: str) -> None:
        if self.push_with_tag_raises:
            raise self.push_with_tag_raises
        self.push_with_tag_calls.append((Path(work_dir), tag))
        self._git(["push", "--atomic", "origin", "HEAD", f"refs/tags/{tag}"], cwd=work_dir)

    def tag(self, work_dir: Path, name: str, message: str) -> None:
        if self.tag_raises:
            raise self.tag_raises
        self.tag_calls.append(FakeTag(work_dir, name, message))
        try:
            self._git(["tag", "-a", name, "-m", message], cwd=work_dir)
        except subprocess.CalledProcessError as e:
            # The Protocol forbids a bare CalledProcessError reaching a
            # caller, so make the same translation production does. publish
            # routes on this type to tell an idempotent rerun from a real
            # tag collision, and a fake that leaks the raw error hides the
            # whole branch.
            if "already exists" in (e.stderr or ""):
                from mintd._registry_git_ops import GitTagAlreadyExists
                raise GitTagAlreadyExists(name, str(work_dir)) from e
            raise

    def tag_points_at_head(self, work_dir: Path, name: str) -> bool:
        return name in self._git(["tag", "--points-at", "HEAD"], cwd=work_dir).split()

    def is_working_tree_clean(self, work_dir: Path) -> bool:
        if self.force_dirty:
            return False
        stdout = self._git(["status", "--porcelain"], cwd=work_dir)
        return stdout.strip() == ""

    def uncommitted_pointers(self, work_dir: Path) -> list[str]:
        # Delegates: this fake's `_git` leaks `CalledProcessError`, and the CLI
        # routes on the typed `GitOpError`.
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().uncommitted_pointers(work_dir)

    def uncommitted_files(self, work_dir: Path) -> list[str]:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().uncommitted_files(work_dir)

    def current_commit(self, work_dir: Path) -> str:
        return self.current_commit_value

    def head_commit(self, work_dir: Path) -> tuple[str, str]:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().head_commit(work_dir)

    # `data push`'s commit lane: real git through the production seam, like
    # `uncommitted_pointers` above.
    def repo_toplevel(self, work_dir: Path) -> Path:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().repo_toplevel(work_dir)

    def tracked_changes(self, work_dir: Path) -> list[tuple[str, str]]:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().tracked_changes(work_dir)

    def head_text(self, work_dir: Path, path: str) -> str | None:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().head_text(work_dir, path)

    def index_text(self, work_dir: Path, path: str) -> str | None:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().index_text(work_dir, path)

    def staged_changes(self, work_dir: Path) -> list[tuple[str, str]]:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().staged_changes(work_dir)

    def head_files(self, work_dir: Path) -> list[str]:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().head_files(work_dir)

    def has_commit(self, work_dir: Path) -> bool:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().has_commit(work_dir)

    def head_paths(self, work_dir: Path) -> list[str]:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().head_paths(work_dir)

    def commit_paths(self, work_dir: Path, paths: list[str], message: str) -> None:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        SubprocessRegistryGitOps().commit_paths(work_dir, paths, message)

    def branch_info(self, work_dir: Path):
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().branch_info(work_dir)

    def push_to(self, work_dir: Path, remote: str, ref: str) -> None:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        SubprocessRegistryGitOps().push_to(work_dir, remote, ref)

    def remote_default_branch(self, work_dir: Path, remote: str) -> str | None:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().remote_default_branch(work_dir, remote)

    # `release`'s reads: real git through the production seam, like the ones above.
    def remote_head(self, work_dir: Path, remote: str) -> tuple[str, str] | None:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().remote_head(work_dir, remote)

    def remote_tag_target(self, work_dir: Path, *tags: str) -> dict[str, str | None]:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().remote_tag_target(work_dir, *tags)

    def local_tag_target(self, work_dir: Path, tag: str) -> str | None:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().local_tag_target(work_dir, tag)

    def is_ancestor(self, work_dir: Path, sha: str) -> bool:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().is_ancestor(work_dir, sha)

    def head_subject(self, work_dir: Path) -> str:
        from mintd._registry_git_ops import SubprocessRegistryGitOps
        return SubprocessRegistryGitOps().head_subject(work_dir)

    # ------------------------------------------------------------------
    # gh (stubbed)
    # ------------------------------------------------------------------

    def open_pr(
        self, repo_dir: Path, *, title: str, body: str,
        base: str = "main", head: str | None = None,
    ) -> int:
        # If caller passed head explicitly (slice-30+ fix), trust it.
        # Otherwise fall back to the currently checked-out branch.
        branch = head or self._git(
            ["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir,
        ).strip()
        if branch in self.open_prs:
            from mintd._registry_git_ops import PRConflictError
            raise PRConflictError(branch=branch, existing_pr=self.open_prs[branch].number)
        pr = FakePR(number=self._next_pr, branch=branch, title=title, body=body, base=base)
        self.open_prs[branch] = pr
        self._next_pr += 1
        # Auto-merge: fast-forward the remote's `base` to this branch's tip
        # so subsequent `ensure_fresh()` calls see the new content.
        if self.auto_merge_pr:
            self._git(["push", "origin", f"{branch}:{base}"], cwd=repo_dir)
        return pr.number

    def pr_exists_for_branch(self, repo_dir: Path, branch: str) -> int | None:
        self.pr_exists_calls.append(branch)
        pr = self.open_prs.get(branch)
        return pr.number if pr else None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _git(self, args: list[str], *, cwd: Path | None) -> str:
        cmd = ["git", *args]
        result = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout
