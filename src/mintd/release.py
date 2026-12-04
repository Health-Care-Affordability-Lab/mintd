"""`mintd release`: set a version on a branch, and push the branch for a pull request.

Release writes the version into metadata.json's `mint.version` and `status.last_published_version` (the marker) in
one commit of that file alone, pushes the branch with its upstream set, and prints the link that opens the pull
request. It never tags, and never pushes origin's default branch: run there, it makes `release-X.Y.Z` first.
Nothing is written to the catalog. The registry's catalog job reads each product's default branch and shows its
`mint.version` once the marker holds the same value (`catalog._released_version`): only release writes both, so a
scaffold's stamp or a hand edit of `mint.version` never shows.

Every check runs before anything is written, and the data the branch records must be proven on S3 where importers
read it (what `mintd check --remote --all` proves). Commits added after that check aren't proven: a rerun before the
merge proves them, with no second commit.

The version, with B the `mint.version` at the tip of origin's default branch and V the branch's own:

- plain `mintd release` on a branch whose V is above B, with the marker at V, means V;
- otherwise the level (patch when none) or X.Y.Z is resolved against B, or against V when B isn't a version;
- re-proving: a result equal to V, with the marker at V, makes no commit. It finishes a release whose push failed;
- every result must be above B, so `release <B>` and a release that lost a race to the default branch are refused.
  Lowering an unmerged branch's version, still above B, is allowed: it never reached the default branch;
- v<X> already a tag on origin (older mintd versions pushed one per version) is refused, so a tag never names
  another X.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import quote

from ._atomic import _atomic_write_text
from ._push_verify import PushRefused, default_for_pins, in_subrepo, pushed_dvc_files, pushed_lockfiles
from ._registry_git_ops import GitOpError, RegistryGitOps, github_owner, https_remote, specific_hint
from ._storage_state import inspect_storage
from .check import CheckFinding, check_project
from .data_ops import _local_redirect
from .errors import MintdError
from .model import Metadata, release_tuple

if TYPE_CHECKING:
    from .catalog import CatalogClient


class ReleaseError(MintdError):
    """A release refused before anything was written, or stopped before origin had it."""


class InvalidCurrentVersion(ReleaseError):
    pass


class VersionNotIncreasing(ReleaseError):
    pass


class ReleaseBlocked(ReleaseError):
    """`mintd check --remote --all` finds the data at HEAD unproven on S3, or an error."""

    def __init__(self, findings: list[CheckFinding]) -> None:
        self.findings = findings
        super().__init__(
            f"{len(findings)} finding(s) block the release (mintd check --remote --all)",
            hint="push missing data with mintd data push, then git push; fix the rest; then rerun mintd release",
        )


@dataclass(frozen=True)
class Release:
    """What `release_project` did, or would do.

    ``state``: "committed" (a version commit, then the push), "re-proved" (the branch already carried the version
    and its marker: the push alone) or "dry_run" (every check; nothing written). ``previous`` is the version on
    origin's default branch, "" when it holds none. ``branch`` is the branch pushed (`release-X.Y.Z` when release ran
    on ``default``, origin's default branch), and ``commit`` its full SHA (HEAD for a dry run). ``pr_url`` is the
    link that opens the pull request (None off GitHub), ``ahead`` how many commits it carries, and ``reset`` the
    command that moves a local default branch back to origin's when its commits are on the branch too.
    ``multipart``: a multipart file's checksum couldn't be compared, and its S3 version ID stands for it."""

    name: str
    version: str
    previous: str
    state: Literal["committed", "re-proved", "dry_run"]
    branch: str
    default: str
    commit: str
    tracks_data: bool
    multipart: bool
    pr_url: str | None = None
    ahead: int = 0
    reset: str | None = None


def _resolve_version(current: str, requested: str | None) -> str:
    """The version ``requested`` names: a part of ``current`` to raise (patch when None), or a plain semver.
    The caller compares it with the default branch's."""
    now = release_tuple(current)
    if now is None:
        # Older scaffolds stamped mintd's raw build string ("0.0.2.dev102+g…"); its release segment is the fix.
        segment = re.match(r"\d+\.\d+\.\d+", current)
        raise InvalidCurrentVersion(
            f"current mint.version {current!r} is not valid semver (MAJOR.MINOR.PATCH expected)",
            hint=f'set mint.version in metadata.json to "{segment.group(0) if segment else "MAJOR.MINOR.PATCH"}", '
                 "commit, then rerun mintd release",
        )
    major, minor, patch = now
    if requested is None or requested == "patch":
        return f"{major}.{minor}.{patch + 1}"
    if requested == "minor":
        return f"{major}.{minor + 1}.0"
    if requested == "major":
        return f"{major + 1}.0.0"
    if release_tuple(requested) is None:
        raise VersionNotIncreasing(f"{requested!r} is not patch, minor, major or a version (MAJOR.MINOR.PATCH)")
    return requested


def _base_version(text: str | None) -> str | None:
    """`mint.version` in a metadata.json's text when it's a version (MAJOR.MINOR.PATCH); None for no file, or
    none in it."""
    try:
        version = json.loads(text or "")["mint"]["version"]
    except (ValueError, KeyError, TypeError):
        return None
    return version if isinstance(version, str) and release_tuple(version) else None


def _above(version: str, floor: tuple[int, int, int] | None) -> bool:
    """Whether ``version`` is a version above ``floor``, the default branch's (any version, when it has none)."""
    mine = release_tuple(version)
    return mine is not None and (floor is None or mine > floor)


def _pr_url(url: str | None, default: str, branch: str) -> str | None:
    """GitHub's page that opens a pull request from ``branch`` into ``default``; None for another host."""
    if url is None or github_owner(url) is None:
        return None
    return f"{https_remote(url)}/compare/{quote(default)}...{quote(branch)}?expand=1"


def _tracked_pointers(project: Path, git_ops: RegistryGitOps) -> list[str]:
    """The pointers `check --remote` reads: the working tree's, as a push reads them, and HEAD's, a pointer
    gitignored since it was committed included. Empty for a project with no DVC."""
    if not (project / ".dvc").is_dir():
        return []
    found = set(pushed_dvc_files(project)) | set(pushed_lockfiles(project))
    if git_ops.has_commit(project):
        found |= {f for f in git_ops.head_files(project)
                  if (f.endswith(".dvc") or f == "dvc.lock" or f.endswith("/dvc.lock")) and not in_subrepo(project, f)}
    return sorted(found)


def _data_check(project: Path, *, client: CatalogClient | None, git_ops: RegistryGitOps,
                aws_profile: str | None) -> tuple[bool, bool]:
    """Raise unless the data HEAD records is proven on S3 where importers read it, and `check` finds no error.
    Returns whether the project tracks data, and whether a multipart file passed on its version ID alone."""
    tracked = bool(_tracked_pointers(project, git_ops))
    if tracked:
        try:
            if default_for_pins(project) is None:
                raise ReleaseError(
                    "release can't check that the data is on S3: the project tracks data but has no DVC remote",
                    hint="add the lab's remote (mintd check names it), push the data, then rerun mintd release",
                )
        except PushRefused as exc:
            raise ReleaseError(str(exc), hint=exc.hint) from exc
        # Importers read the committed .dvc/config: a proof against a location config.local redirects to proves
        # nothing for them.
        default = inspect_storage(project).dvc_remote_name
        redirect = _local_redirect(project, default, named=False) if default else None
        if redirect is not None:
            raise ReleaseError(redirect, hint="remove the override in .dvc/config.local, then rerun mintd release")
    findings = check_project(project, remote=tracked, all_outs=True, client=client, git_ops=git_ops,
                             aws_profile=aws_profile)
    return tracked, _judge(findings)


def _judge(findings: list[CheckFinding]) -> bool:
    """Raise unless ``findings`` let a release through; return whether a multipart file passed on its version ID
    alone. A multipart pin passes: its version ID fixes the exact object, and only the checksum can't be compared
    without the file in the cache. Any error, a nested lock's pins (never read) and an inconclusive answer
    (`remote_unchecked`) don't, nor a remote whose versions can't be checked at all."""
    if any(f.kind == "remote_not_checked" for f in findings):
        raise ReleaseError(
            "release can't check that the data is on S3: the default remote isn't a version-aware S3 remote",
            hint="see mintd check --remote",
        )
    blocking = [f for f in findings if f.severity == "error" or f.kind == "remote_unchecked"]
    if blocking:
        raise ReleaseBlocked(blocking)
    return any(f.kind == "remote_multipart_unchecked" for f in findings)


def _git_says(stderr: str) -> str:
    """What git and origin said, in one line: origin's own `remote:` lines and the first refusal git reports
    (`! [rejected] … (fetch first)`); without those, git's error lines. Never git's hints, nor its closing
    `failed to push some refs`, which names no reason."""
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    said = [s for s in (line[len("remote:"):].strip() for line in lines if line.startswith("remote:")) if s]
    said += [line for line in lines if line.startswith("! [")][:1]
    if not said:
        said = [line for line in lines if line.startswith(("error:", "fatal:"))
                and not line.startswith("error: failed to push some refs")]
    return "; ".join(said) or (lines[-1] if lines else "")


def _commit_version(project: Path, version: str, expected: str, git_ops: RegistryGitOps) -> None:
    """Write ``version`` into metadata.json's `mint.version` and its marker, `status.last_published_version`, and
    commit that file (``expected``, relative to the repository's top) alone."""
    path = project / "metadata.json"
    before = path.read_text(encoding="utf-8")
    raw = json.loads(before)
    raw["mint"]["version"] = raw["status"]["last_published_version"] = version
    # newline="": the file's own \n, not the platform's, or every line of it changes on Windows.
    _atomic_write_text(path, json.dumps(raw, indent=2, ensure_ascii=False) + "\n", newline="")
    try:
        git_ops.commit_paths(project, ["metadata.json"], f"release v{version}")
    except GitOpError as exc:
        _atomic_write_text(path, before, newline="")
        git_ops.reset_hard(project, "HEAD")  # the tree was clean, so this drops only the staged bump
        raise ReleaseError(f"failed to commit the version: {exc}",
                           hint="metadata.json is back as it was; fix the cause, then rerun mintd release") from exc
    # A commit hook could add files the check never saw: the release commit holds metadata.json and nothing else.
    changed = git_ops.head_paths(project)
    if changed != [expected]:
        raise ReleaseError(
            f"the release commit holds more than metadata.json: {', '.join(changed)} (a commit hook?); "
            "nothing was pushed",
            hint="drop it with git reset --hard HEAD~1, fix the hook, then rerun mintd release",
        )


def release_project(project: Path, requested: str | None, *, metadata: Metadata, git_ops: RegistryGitOps,
                    client: CatalogClient | None, aws_profile: str | None, dry_run: bool = False) -> Release:
    """Release ``project`` at ``requested`` (patch, minor, major or a version; see the module docstring for
    None) on its branch, or on `release-X.Y.Z` when that is origin's default branch. Every check runs before
    anything is written."""
    unseen = git_ops.uncommitted_files(project)
    if unseen:
        shown = ", ".join(unseen[:8]) + (f" … ({len(unseen)} in all)" if len(unseen) > 8 else "")
        raise ReleaseError(
            f"release needs a clean tree: {shown}",
            hint="commit what belongs to the project, put data in DVC ('mintd data add') or .gitignore, "
                 "then rerun mintd release",
        )
    branch = git_ops.branch_info(project).branch
    if branch is None:
        raise ReleaseError("release runs on a branch, and HEAD is detached",
                           hint="git switch <branch>, then rerun mintd release")
    git_ops.require_github_access(project, "origin", push=True)
    head = git_ops.remote_head(project, "origin")
    if head is None:
        raise ReleaseError("can't read origin's default branch",
                           hint="check git remote -v and your network, then rerun mintd release")
    default, tip = head
    if not git_ops.is_ancestor(project, tip):
        raise ReleaseError(f"{branch} doesn't hold origin/{default}'s latest commit",
                           hint=f"git pull origin {default}, then rerun mintd release")

    # The tip is here (is_ancestor), so its metadata.json reads without a fetch.
    rel = (project / "metadata.json").resolve().relative_to(git_ops.repo_toplevel(project).resolve()).as_posix()
    base = _base_version(git_ops.commit_text(project, tip, rel))
    floor = release_tuple(base) if base else None
    ours = metadata.mint.version
    marked = metadata.status.last_published_version == ours
    version = ours if requested is None and marked and _above(ours, floor) else _resolve_version(base or ours, requested)
    if not _above(version, floor):
        raise VersionNotIncreasing(f"{version} isn't above {base}, the version on origin/{default}",
                                   hint="pick a higher one: mintd release patch (or minor, major, X.Y.Z)")
    tag = f"v{version}"
    target = f"release-{version}" if branch == default else branch
    if re.fullmatch(r"release-\d+\.\d+\.\d+", target) and target != f"release-{version}":
        raise ReleaseError(f"this branch is {target}, but the version would be {version}",
                           hint=f"git switch {default}, then git pull, then rerun mintd release")
    try:
        tagged = git_ops.remote_tag_target(project, tag)[tag]
        where = git_ops.branch_exists(project, target) if branch == default else None
    except GitOpError as exc:
        raise ReleaseError(f"can't read origin: {exc}",
                           hint=specific_hint(exc) or "check git remote -v and your network, then rerun mintd release") from exc
    if tagged:
        raise ReleaseError(f"{tag} is already a tag on origin, from an earlier release",
                           hint="pick a version with no tag: mintd release X.Y.Z")
    if where:
        raise ReleaseError(f"branch {target} already exists {where}",
                           hint=f"finish it there: git switch {target}, then mintd release")

    tracks, multipart = _data_check(project, client=client, git_ops=git_ops, aws_profile=aws_profile)
    name, reprove = metadata.project.name, version == ours and marked
    if dry_run:
        return Release(name, version, base or "", "dry_run", target, default, git_ops.head_commit(project)[0],
                       tracks, multipart)
    if target != branch:
        git_ops.switch_new_branch(project, target)
    if not reprove:
        _commit_version(project, version, rel, git_ops)
    try:
        git_ops.push_to(project, "origin", f"refs/heads/{target}", set_upstream=True)
    except GitOpError as exc:
        raise ReleaseError(
            f"origin refused {target}: {_git_says(exc.stderr or str(exc))}",
            hint=(f"{specific_hint(exc)}\n" if specific_hint(exc) else "")
            + f"the version commit is on {target} here; fix the cause, then rerun mintd release there",
        ) from exc
    local = f"refs/heads/{default}"
    moved = git_ops.count_ahead(project, tip, local) and git_ops.is_ancestor(project, local)
    return Release(name, version, base or "", "re-proved" if reprove else "committed", target, default,
                   git_ops.head_commit(project)[0], tracks, multipart,
                   pr_url=_pr_url(git_ops.remote_url(project, "origin"), default, target),
                   ahead=git_ops.count_ahead(project, tip) or 0,
                   reset=f"git branch -f {default} {tip}" if moved else None)
