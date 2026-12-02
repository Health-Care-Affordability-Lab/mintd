"""`mintd release`: raise `mint.version`, commit metadata.json, tag vX.Y.Z, and push the commit with that one tag.

Nothing is written to the catalog. The registry's catalog job reads each product's default branch and shows a
version once its tag is on the product's origin (`catalog._released_version`), so a release runs on origin's
default branch only. Every check runs before anything is written, and the data HEAD records must be proven on S3
where importers read it (what `mintd check --remote --all` proves), so a tag never names data that isn't there.

The states, decided before any write, with V the `mint.version` at HEAD and R the version asked for:

- released here: v<R> is on origin at HEAD; nothing to do. When R isn't V (a tag made by hand), the CLI says
  metadata.json still carries V, which is what the catalog shows;
- taken: v<R> is on origin, or here, at another commit; refused;
- tag only: R is V and v<V> isn't on origin; HEAD is tagged (or a local v<V> there adopted) and pushed. This
  finishes a release whose push was refused, with no second commit;
- unfinished: v<V> isn't on origin, R isn't V, and either HEAD is a release commit for V (its subject
  `release v<V>`) or a local v<V> exists, wherever it points (a refused push, then more commits); refused,
  naming `mintd release <V>`, after `git tag -d v<V>` when that tag isn't at HEAD, so no version is skipped;
- normal: R above V; write, commit, tag, push.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ._atomic import _atomic_write_text
from ._push_verify import PushRefused, default_for_pins, in_subrepo, pushed_dvc_files, pushed_lockfiles
from ._registry_git_ops import GitOpError, RegistryGitOps, specific_hint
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
    """What `release_project` did, or would do under ``dry_run``.

    ``state``: "released" (a version commit, its tag, pushed), "tag_only" (HEAD tagged at the version
    metadata.json already carries) or "already" (that tag is on origin at HEAD). ``commit`` is the full SHA
    tagged, or HEAD for a dry run. ``multipart``: a multipart file's checksum couldn't be compared, and its S3
    version ID stands for it."""

    name: str
    version: str
    previous: str
    state: Literal["released", "tag_only", "already"]
    branch: str
    commit: str
    dry_run: bool
    tracks_data: bool
    multipart: bool


def _resolve_version(current: str, requested: str | None) -> str:
    """The version ``requested`` names: a part of ``current`` to raise (patch when None), or a plain semver no
    lower than ``current``. Equal is allowed: it is the tag-only state."""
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
    asked = release_tuple(requested)
    if asked is None:
        raise VersionNotIncreasing(f"{requested!r} is not patch, minor, major or a version (MAJOR.MINOR.PATCH)")
    if asked < now:
        raise VersionNotIncreasing(f"requested version {requested} is lower than current {current}")
    return requested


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


def _commit_version(project: Path, version: str, git_ops: RegistryGitOps) -> str:
    """Write ``version`` into metadata.json's `mint.version`, commit that file alone, and return the new HEAD."""
    path = project / "metadata.json"
    before = path.read_text(encoding="utf-8")
    raw = json.loads(before)
    raw["mint"]["version"] = version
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
    expected = path.resolve().relative_to(git_ops.repo_toplevel(project).resolve()).as_posix()
    changed = git_ops.head_paths(project)
    if changed != [expected]:
        raise ReleaseError(
            f"the release commit holds more than metadata.json: {', '.join(changed)} (a commit hook?); "
            "nothing was tagged or pushed",
            hint="drop it with git reset --hard HEAD~1, fix the hook, then rerun mintd release",
        )
    return git_ops.head_commit(project)[0]


def release_project(project: Path, requested: str | None, *, metadata: Metadata, git_ops: RegistryGitOps,
                    client: CatalogClient | None, aws_profile: str | None, dry_run: bool = False) -> Release:
    """Release ``project`` at ``requested`` (patch, minor, major or a version; patch when None). Every check
    runs before anything is written; see the module docstring for the states."""
    current = metadata.mint.version
    version = _resolve_version(current, requested)
    unseen = git_ops.uncommitted_files(project)
    if unseen:
        shown = ", ".join(unseen[:8]) + (f" … ({len(unseen)} in all)" if len(unseen) > 8 else "")
        raise ReleaseError(
            f"release needs a clean tree: {shown}",
            hint="commit what belongs to the project, put data in DVC ('mintd data add') or .gitignore, "
                 "then rerun mintd release",
        )
    git_ops.require_github_access(project, "origin", push=True)
    head = git_ops.remote_head(project, "origin")
    if head is None:
        raise ReleaseError("can't read origin's default branch",
                           hint="check git remote -v and your network, then rerun mintd release")
    default, tip = head
    branch = git_ops.branch_info(project).branch
    if branch != default:
        raise ReleaseError(
            f"release runs on {default}, origin's default branch; " + (f"this is {branch}" if branch else "HEAD is detached"),
            hint=f"git switch {default}, then git pull, then rerun mintd release",
        )
    if not git_ops.is_ancestor(project, tip):
        raise ReleaseError(f"this clone is behind origin/{default}", hint="git pull, then rerun mintd release")

    here = git_ops.head_commit(project)[0]  # the full SHA: tags are compared with it, never a short form
    tag, current_tag = f"v{version}", f"v{current}"
    try:
        on_origin = git_ops.remote_tag_target(project, tag, current_tag)
    except GitOpError as exc:
        raise ReleaseError(f"can't read origin's tags: {exc}",
                           hint=specific_hint(exc) or "check git remote -v and your network, then rerun mintd release") from exc
    name = metadata.project.name
    if on_origin[tag] == here:
        return Release(name, version, current, "already", default, here, dry_run, False, False)
    local = git_ops.local_tag_target(project, tag)
    if on_origin[tag] or (local is not None and (local != here or version != current)):
        raise ReleaseError(
            f"tag {tag} already exists {'on origin' if on_origin[tag] else 'here'}, at another commit",
            hint="pick the next version: mintd release patch (or minor, major, X.Y.Z)" if on_origin[tag]
            else f"delete it with git tag -d {tag} if it's yours, then rerun mintd release {version}",
        )
    if version != current and on_origin[current_tag] is None:
        stale = git_ops.local_tag_target(project, current_tag)
        if stale is not None or git_ops.head_subject(project) == f"release {current_tag}":
            # Off HEAD, that tag would refuse `mintd release <V>` (taken here): name its removal first.
            first = f"git tag -d {current_tag}, then " if stale not in (None, here) else ""
            raise ReleaseError(f"{current_tag} was started here but never reached origin",
                               hint=f"finish it: {first}mintd release {current}")

    tracks, multipart = _data_check(project, client=client, git_ops=git_ops, aws_profile=aws_profile)
    state: Literal["released", "tag_only"] = "tag_only" if version == current else "released"
    if dry_run:
        return Release(name, version, current, state, default, here, True, tracks, multipart)
    if state == "released":
        here = _commit_version(project, version, git_ops)
    if local is None:
        try:
            git_ops.tag(project, tag, f"{name} {tag}")
        except GitOpError as exc:
            # The version commit stays: rerunning at that version tags it (the tag-only state) and pushes both.
            made = "the version commit is here, untagged" if state == "released" else "nothing was committed"
            raise ReleaseError(f"git couldn't tag {tag}: {_git_says(exc.stderr or str(exc))}; {made}, and nothing was pushed",
                               hint=f"fix the cause, then mintd release {version}") from exc
    try:
        git_ops.push_with_tag(project, tag)
    except GitOpError as exc:
        raise ReleaseError(
            f"origin refused the release commit and tag {tag}: {_git_says(exc.stderr or str(exc))}",
            hint=(f"{specific_hint(exc)}\n" if specific_hint(exc) else "")
            + f"the commit and tag {tag} are here, and origin has neither. If origin moved: git pull --rebase, "
            f"then git tag -d {tag}, then mintd release {version}. Otherwise fix the cause, then mintd release {version}",
        ) from exc
    return Release(name, version, current, state, default, here, False, tracks, multipart)
