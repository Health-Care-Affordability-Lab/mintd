"""`mintd publish` — the producer-side write transaction.

Six steps in order: bump metadata.json → dvc push → commit → git tag →
git push → catalog update. DVC failure rolls back metadata.json. Later
failures leave the manifest bumped + DVC pushed; the CLI prints
partial-state warnings.

The catalog update is last because it is the advertisement: once the entry
is out, consumers resolve `--rev v<version>` against this repo's remote.
Everything a consumer needs must be on the remote before then.
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from ._atomic import _atomic_write_text
from ._dvc_ops import DvcOpError, DvcOps
from .errors import MintdError
from ._registry_git_ops import (
    GhAuthError,
    GhNotInstalled,
    GitOpError,
    GitTagAlreadyExists,
    PRConflictError,
    RegistryBranchExists,
    RegistryGitOps,
    specific_hint,
)
from .catalog import CatalogClient, CatalogNotFound, FieldChange, _dict_diff, _diff_entries
from .check import _git_error_summary, check_project
from .model import DataProductOutput, Metadata

if TYPE_CHECKING:
    from ._console import Reporter


_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


class PublishError(MintdError):
    def __init__(self, message: str, *, pushed: bool = False, tagged: bool = False, catalog_updated: bool = False, recovery_hint: str = ""):
        self.pushed = pushed
        self.tagged = tagged
        self.catalog_updated = catalog_updated
        self.recovery_hint = recovery_hint
        super().__init__(message, hint=recovery_hint or None)


class PublishNonInteractive(PublishError):
    """Slice 32: publish needs a TTY (or --yes) for the interactive
    preview confirmation gate."""

    hint = "re-run with --yes to skip the interactive preview."


class PublishBlocked(PublishError):
    def __init__(self, findings):
        self.findings = findings
        super().__init__(f"{len(findings)} error finding(s) block publish")


class InvalidCurrentVersion(PublishError):
    pass


class VersionNotIncreasing(PublishError):
    pass


class WorkingTreeDirty(PublishError):
    pass


class DvcPushFailed(PublishError):
    pass


class TagFailed(PublishError):
    pass


class ProjectPushFailed(PublishError):
    pass


class CatalogUpdateFailed(PublishError):
    pass


@dataclass(frozen=True)
class PublishPreview:
    project_name: str
    current_version: str
    new_version: str
    working_tree_commit: str
    working_tree_clean: bool
    primary_path: str
    outputs: list[DataProductOutput]
    local_diff: list[FieldChange]
    catalog_diff: list[FieldChange]
    first_publish: bool
    # Slice 32 (reviewer P1): `_apply_publish` reads new_metadata from
    # here verbatim — no recomputation drift between prepare and apply.
    new_metadata: Metadata = None  # type: ignore[assignment]
    # The exempted `data_products_output_unpinned` messages: this publish's
    # push must pin them, or the post-push re-check stops the release.
    unpinned: tuple[str, ...] = ()


@dataclass(frozen=True)
class PublishResult:
    version: str
    dry_run: bool
    diff: list[FieldChange]
    pushed: bool
    tagged: bool
    catalog_updated: bool
    preview: PublishPreview | None = None
    pr_url: str | None = None
    pr_reused: bool = False


def prepare_publish(
    *,
    project_path: Path,
    version: str | None,
    dry_run: bool,
    client: CatalogClient,
    git_ops: RegistryGitOps,
    now: datetime | None = None,
) -> PublishPreview:
    metadata_path = project_path / "metadata.json"
    findings = check_project(project_path, upgrades=False, client=client)
    # A tracked output with no S3 version ID is what this verb's own
    # `dvc push` records (dvc rewrites the pointer / dvc.lock on a
    # version-aware push) and `commit_all` then commits, so it is not a reason
    # to refuse here. `_apply_publish` re-checks it right after the push,
    # before anything is committed, tagged or advertised.
    error_findings = [
        f for f in findings
        if f.severity == "error" and f.kind != "data_products_output_unpinned"
    ]
    if error_findings:
        raise PublishBlocked(error_findings)

    current = Metadata.from_json_file(metadata_path)
    new_version = _resolve_version(current.mint.version, version)
    
    clean = git_ops.is_working_tree_clean(project_path)
    if not dry_run and not clean:
        raise WorkingTreeDirty(
            f"working tree at {project_path} has uncommitted changes",
            recovery_hint="Commit or stash your changes before publishing.",
        )
    
    commit = git_ops.current_commit(project_path)
    # Step 5 pushes to origin: check GitHub access to it now, not after
    # `dvc push`, the bump commit and the tag.
    git_ops.require_github_access(project_path, "origin", push=True)

    new_metadata = current.model_copy(deep=True)
    new_metadata.mint.version = new_version
    published_at = now or datetime.now(timezone.utc)
    stamp_str = published_at.isoformat()
    new_metadata.status.last_updated = published_at
    new_metadata.status.last_published_version = new_version
    new_metadata.data_products.outputs = [
        o.model_copy(update={"last_published": stamp_str})
        for o in new_metadata.data_products.outputs
    ]
    local_diff = _compute_diff(current, new_metadata)
    
    catalog_diff: list[FieldChange] = []
    first_publish = False
    # Slice 32 (reviewer P1): use project.name (not full_name) — that's
    # the catalog key. full_name would always trigger CatalogNotFound
    # and silently mislabel every publish as first-publish. AttributeError
    # falls through to first_publish for narrow test fakes that don't
    # implement the full Protocol.
    try:
        existing = client.fetch(current.project.name)
        catalog_diff = _diff_entries(existing, new_metadata.to_catalog_entry())
    except (CatalogNotFound, AttributeError):
        first_publish = True
    except GitOpError as exc:
        # The catalog read itself failed — `GitCatalogClient.fetch` refreshes
        # the registry clone first. Refuse here rather than degrading to
        # `first_publish`: step 5 refreshes the same cache, so the run cannot
        # succeed either way, and degrading only moves the failure to after
        # `dvc push`, the bump commit and the tag. An unreachable remote and a
        # corrupt local cache are indistinguishable, so report git's own words
        # instead of asserting a cause (same call as `check`'s).
        raise PublishError(
            f"cannot read the catalog entry for {current.project.name}: "
            f"{_git_error_summary(exc)}",
            recovery_hint=specific_hint(exc) or (
                "check your network and `registry_url` in "
                "~/.config/mintd/config.yaml; if both are fine, delete the "
                "local registry cache (~/.cache/mintd/registry by default) "
                "and retry"
            ),
        ) from exc
    else:
        _refuse_to_take_the_catalog_backwards(
            project_path, git_ops, current.project.name, current.mint.version, new_version,
            existing._nested("status", "last_published_version"), local_diff,
        )
    # Step 6 pushes the registry: check that too before anything is written.
    client.require_push_access()

    return PublishPreview(
        project_name=current.project.name,
        current_version=current.mint.version,
        new_version=new_version,
        working_tree_commit=commit,
        working_tree_clean=clean,
        primary_path=current.data_products.primary or "",
        outputs=list(current.data_products.outputs),
        local_diff=local_diff,
        catalog_diff=catalog_diff,
        first_publish=first_publish,
        new_metadata=new_metadata,
        unpinned=tuple(f.message for f in findings if f.kind == "data_products_output_unpinned"),
    )


def _apply_publish(
    preview: PublishPreview,
    *,
    project_path: Path,
    client: CatalogClient,
    dvc_ops: DvcOps,
    git_ops: RegistryGitOps,
    message: str | None,
    reporter: Optional["Reporter"] = None,
    aws_profile: str | None = None,
    memo_path: Path | None = None,
) -> PublishResult:
    # Slice 32 (reviewer P1): pull new_metadata from the preview, NOT
    # recompute from disk. prepare_publish is the single source of
    # truth; recomputing here re-introduces the drift the plan called
    # out (e.g. mint.version diverges if disk changed between phases).
    metadata_path = project_path / "metadata.json"
    new_metadata = preview.new_metadata
    original_metadata_json = metadata_path.read_text(encoding="utf-8")

    # Step 1: write metadata.json atomically — ONLY when there's a real
    # content change. A same-version idempotent retry has local_diff==[]
    # and the atomic write would otherwise dirty the working tree with
    # byte-identical-but-different-formatted JSON.
    if preview.local_diff:
        if reporter is not None:
            reporter.update_status("Writing metadata.json...")
        try:
            raw = json.loads(original_metadata_json)
        except json.JSONDecodeError as exc:
            # The confirm prompt between prepare and apply is an unbounded
            # window in which the file can be edited into invalid JSON. Map it
            # — nothing has been written or pushed yet, so this is recoverable.
            raise PublishError(
                f"{metadata_path} is no longer valid JSON: {exc}",
                recovery_hint="metadata.json changed since the preview was computed; fix the JSON and rerun `mintd publish`.",
            ) from exc
        merged = _overlay(raw, json.loads(new_metadata.model_dump_json()))
        _atomic_write_json(
            metadata_path, json.dumps(merged, indent=2, ensure_ascii=False) + "\n"
        )

    # Step 2: dvc push, with the same repair before it and check after it as
    # `mintd data push` (_push_verify): a release whose pins point nowhere, or
    # a full re-upload after `dvc commit -f`, is what this stops.
    if reporter is not None:
        reporter.update_status("Pushing data to DVC...")
    from ._s3 import S3AccessDenied
    from ._push_verify import PushRefused, judge, prepare, uploading

    rolled_back = "metadata.json was rolled back; nothing was committed, tagged or advertised."
    # Importers read the committed .dvc/config: a release checked against a
    # location config.local redirects to would advertise versions they can't reach.
    from ._storage_state import inspect_storage
    from .data_ops import _local_redirect

    try:
        default = inspect_storage(project_path).dvc_remote_name
        redirect = _local_redirect(project_path, default, named=False) if default else None
        if redirect is not None:
            raise PushRefused(redirect, hint="Remove the override, then rerun `mintd publish`.")
        prepared = prepare(project_path, remote_arg=None, selection=None, aws_profile=aws_profile,
                           memo_path=memo_path)
    except (PushRefused, S3AccessDenied, MintdError) as exc:  # MintdError: a config.local dvc can't read
        _atomic_write_json(metadata_path, original_metadata_json)
        raise DvcPushFailed(
            str(exc), recovery_hint=f"{rolled_back} {getattr(exc, 'hint', None) or ''}".strip(),
        ) from exc
    except BaseException:
        _atomic_write_json(metadata_path, original_metadata_json)
        raise
    # A failed push leaves the pointer files as they were (``uploading``), so
    # with metadata.json rolled back the tree is clean and the rerun can start.
    # metadata.json goes back first, so a failed pointer write can't skip it.
    with uploading(prepared):
        if prepared is not None and reporter is not None:
            for line in prepared.report:
                reporter.info(line)
        try:
            pushed = dvc_ops.push(cwd=project_path, env=prepared.env if prepared is not None else None)
        except DvcOpError as exc:
            _atomic_write_json(metadata_path, original_metadata_json)
            raise DvcPushFailed(
                f"dvc push failed: {exc}",
                recovery_hint="metadata.json was rolled back; fix the DVC remote and rerun `mintd publish`.",
            ) from exc
        except BaseException:  # Ctrl-C or a wall timeout
            _atomic_write_json(metadata_path, original_metadata_json)
            raise
    changed: list[str] | None = None
    if prepared is not None:
        try:
            changed = git_ops.uncommitted_pointers(project_path)
        except GitOpError:
            changed = None
        head = {}
        for rel in changed or []:
            try:
                head[rel] = git_ops.head_text(project_path, rel)
            except GitOpError:
                head[rel] = None
        try:
            gate = judge(prepared, changed, head=head, dvc_uploaded_nothing=pushed.up_to_date)
        except S3AccessDenied as exc:
            _atomic_write_json(metadata_path, original_metadata_json)
            raise DvcPushFailed(f"S3 refused to show the pinned versions: {exc}", recovery_hint=rolled_back) from exc
        except BaseException:
            _atomic_write_json(metadata_path, original_metadata_json)
            raise
        if not gate.ok:
            _atomic_write_json(metadata_path, original_metadata_json)
            raise DvcPushFailed(
                f"the push isn't verified on {gate.location}: " + "; ".join(gate.lines),
                recovery_hint=f"{rolled_back} Finish with `mintd data push`, then rerun `mintd publish`.",
            )
    else:
        gate = None

    # The push is what pins outputs on a version-aware remote, and it can
    # change what the gate sees (dvc writes a legacy `.dir` pointer back as a
    # files-format manifest). Re-run the WHOLE gate: anything still wrong --
    # the unpinned state exempted above, or a verdict the push revealed --
    # stops the release before it is committed, tagged or advertised. A push
    # that reports success and pins nothing is exactly how undeliverable
    # releases reached the catalog.
    still_wrong = [
        f for f in check_project(project_path, upgrades=False, client=client)
        if f.severity == "error"
    ]
    if still_wrong:
        _atomic_write_json(metadata_path, original_metadata_json)
        raise DvcPushFailed(
            "dvc push reported success but this project is still not deliverable: "
            + "; ".join(f"{f.location}: {f.message}" for f in still_wrong),
            recovery_hint=(
                "metadata.json was rolled back; nothing was committed, tagged or advertised. "
                "dvc push may have rewritten .dvc / dvc.lock files with the S3 version IDs it "
                "recorded ('git status' lists them): keep them and commit them with your fix. "
                + (still_wrong[0].hint or "")
            ),
        )

    # The release commits what the check judged: a pointer rewritten since
    # (another process, an editor) would ship pins nobody verified.
    if gate is not None and (drifted := gate.drifted(project_path)):
        _atomic_write_json(metadata_path, original_metadata_json)
        raise DvcPushFailed(
            f"{', '.join(drifted)} changed after the push was checked",
            recovery_hint=f"{rolled_back} Rerun `mintd publish`.",
        )

    # Step 3: commit the bump (only when there's a real content change —
    # retries at the same version stay idempotent w.r.t. git history).
    # The pointer files the push rewrote (and the check judged) are committed
    # with it, on a rerun with no metadata change too: the tag must carry them.
    if preview.local_diff or changed:
        if reporter is not None:
            reporter.update_status("Committing version bump...")
        try:
            git_ops.commit_all(project_path, message or f"chore: bump mint.version to {preview.new_version}")
        except GitOpError as exc:
            _atomic_write_json(metadata_path, original_metadata_json)
            git_ops.reset_hard(project_path, "HEAD")
            raise PublishError(f"failed to commit metadata bump: {exc}") from exc
        if gate is not None:
            # A commit hook can rewrite a pointer after the check: the commit
            # must hold the judged bytes before anything is tagged or pushed.
            import hashlib

            # ...and nothing else: a hook that stages .dvc/config would point
            # importers at a location the check never saw.
            try:
                wrong = sorted(set(git_ops.head_paths(project_path)) - {"metadata.json", *gate.frozen}) or [
                    rel for rel, digest in gate.frozen.items()
                    if hashlib.sha256((git_ops.head_text(project_path, rel) or "").replace("\r\n", "\n").encode()).hexdigest()
                    != digest
                ]
            except GitOpError as exc:
                wrong = [f"(git could not answer: {exc})"]
            if wrong:
                raise PublishError(
                    f"the release commit doesn't hold exactly the pointer files the check judged: {', '.join(wrong)} "
                    "(a commit hook?); nothing was tagged or advertised",
                    recovery_hint="inspect it with `git show`, fix it, then rerun `mintd publish`.",
                )

    # Step 4: git tag
    if reporter is not None:
        reporter.update_status("Tagging release...")
    tag_name = f"v{preview.new_version}"
    try:
        git_ops.tag(project_path, tag_name, message or f"mintd publish {tag_name}")
    except (GitOpError, GitTagAlreadyExists) as exc:
        # A rerun of a publish that got this far and failed later (the catalog
        # step is the usual place) finds its own tag waiting. That tag is the
        # tag this run would create, so adopt it and carry on — that is what
        # makes the "rerun, it's idempotent" hints below true. A tag of the
        # same name on any *other* commit is a real collision and still stops.
        try:
            adopted = isinstance(exc, GitTagAlreadyExists) and git_ops.tag_points_at_head(
                project_path, tag_name
            )
        except GitOpError:
            # The probe itself failed, so we cannot claim the tag is ours.
            adopted = False
        if not adopted:
            raise TagFailed(
                f"git tag {tag_name} failed: {exc}",
                pushed=True,
                recovery_hint=(
                    f"metadata.json is committed and DVC artifacts are pushed, but this run "
                    f"did not tag and nothing was published.\n"
                    f"The usual cause is a tag named {tag_name} already sitting on a different "
                    f"commit — inspect it with `git show {tag_name}`. If metadata.json has "
                    f"changed since that tag, publish a new version rather than reusing "
                    f"{preview.new_version}.\n"
                    f"Otherwise: rerun `mintd publish {preview.new_version}` (idempotent)."
                ),
            ) from exc

    # Step 5: push the commit and the tag to the project's origin.
    #
    # Before the catalog update, on purpose. Without this step publish left
    # both on the publisher's machine while the catalog advertised the
    # product, so every consumer's `dvc import --rev v<version>` — which
    # resolves the rev against the *remote* — found nothing. That is the one
    # failure mode that looks exactly like success from the producer's side.
    if reporter is not None:
        reporter.update_status("Pushing to origin...")
    try:
        git_ops.push_with_tag(project_path, tag_name)
    except GitOpError as exc:
        raise ProjectPushFailed(
            f"git push to origin failed: {exc}",
            pushed=True,
            tagged=True,
            recovery_hint=(
                (f"{specific_hint(exc)}.\n" if specific_hint(exc) else "")
                + f"DVC artifacts are pushed and tag {tag_name} exists locally, but the "
                "push sends the bump commit and the tag together or not at all, so "
                "origin has neither and the catalog was left alone — nothing "
                "advertises the new version yet.\n"
                "Check that `git remote -v` shows an origin you can write to. If your "
                "branch is behind it, run `git pull --rebase`.\n"
                f"Then delete the local tag, which a rebase leaves on the old commit: "
                f"`git tag -d {tag_name}`, and rerun `mintd publish {preview.new_version}`."
            ),
        ) from exc

    # Step 6: catalog update
    if reporter is not None:
        reporter.update_status("Updating catalog entry...")
    try:
        update_result = client.update(new_metadata, reporter=reporter)
    except CatalogNotFound as exc:
        raise CatalogUpdateFailed(
            f"catalog update failed: {exc}",
            pushed=True, tagged=True,
            recovery_hint="DVC + tag completed. Run `mintd registry register` first, then rerun `mintd publish` (idempotent retry).",
        ) from exc
    except (GitOpError, PRConflictError, GhAuthError, GhNotInstalled) as exc:
        # Broad on purpose. `update` now asks `gh pr list` before branching and
        # fetches the remote branch explicitly, so this path covers a missing/
        # unauthenticated `gh` and the race where the PR is merged and its
        # branch deleted between the two calls. Anything uncaught here reaches
        # the user as the raw traceback this handler exists to prevent.
        # These two look similar and mean opposite things: a rejected push
        # (our commits never landed) vs. a refused `gh pr create` (they did,
        # and a PR is already open on them). Telling someone to delete the
        # branch in the second case would close a live PR.
        if isinstance(exc, RegistryBranchExists):
            branch_line = (
                f"The registry branch {exc.branch} already has commits mintd does not "
                "have; ask a registry admin to merge or delete it, then retry.\n"
            )
        elif specific_hint(exc):
            branch_line = f"{specific_hint(exc)}.\n"
        elif isinstance(exc, PRConflictError):
            branch_line = (
                f"The entry was pushed to {exc.branch}, but a pull request is already "
                f"open on it — check `gh pr list --head {exc.branch}` on the registry; "
                "your changes are most likely already on that PR.\n"
            )
        else:
            branch_line = ""
        raise CatalogUpdateFailed(
            f"catalog update failed: {exc}",
            pushed=True, tagged=True,
            recovery_hint=(
                branch_line
                + f"DVC push, the metadata.json commit, tag v{preview.new_version} "
                "and the push to origin all completed — only the catalog PR is "
                "missing.\n"
                f"To retry: rerun `mintd publish {preview.new_version}` (idempotent — "
                "it adopts the tag it already created).\n"
                "Or, to skip the data steps entirely: `mintd registry update`."
            ),
        ) from exc

    return PublishResult(
        version=preview.new_version, dry_run=False, diff=preview.local_diff,
        pushed=True, tagged=True, catalog_updated=True, preview=preview,
        pr_url=getattr(update_result, "pr_url", None),
        pr_reused=getattr(update_result, "pr_reused", False),
    )


def publish_project(
    *,
    project_path: Path,
    version: str | None = None,
    dry_run: bool = False,
    client: CatalogClient,
    dvc_ops: DvcOps,
    git_ops: RegistryGitOps,
    message: str | None = None,
) -> PublishResult:
    preview = prepare_publish(
        project_path=project_path,
        version=version,
        dry_run=dry_run,
        client=client,
        git_ops=git_ops,
    )
    
    if dry_run:
        return PublishResult(
            version=preview.new_version, dry_run=True, diff=preview.local_diff,
            pushed=False, tagged=False, catalog_updated=False, preview=preview,
        )
        
    return _apply_publish(
        preview,
        project_path=project_path,
        client=client,
        dvc_ops=dvc_ops,
        git_ops=git_ops,
        message=message,
    )


def _resolve_version(current: str, requested: str | None) -> str:
    m = _SEMVER_RE.match(current)
    if not m:
        # Older scaffolds stamped mintd's raw build string ("0.0.2.dev102+g…") into
        # mint.version; its release segment is the value to write back.
        release = re.match(r"\d+\.\d+\.\d+", current)
        raise InvalidCurrentVersion(
            f"current mint.version {current!r} is not valid semver (MAJOR.MINOR.PATCH expected)",
            recovery_hint=f'set mint.version in metadata.json to "{release.group(0) if release else "MAJOR.MINOR.PATCH"}", commit, then rerun `mintd publish`',
        )
    
    if requested is None:
        return f"{m.group(1)}.{m.group(2)}.{int(m.group(3)) + 1}"
    
    rm = _SEMVER_RE.match(requested)
    if not rm:
        raise VersionNotIncreasing(f"requested version {requested!r} is not valid semver")
        
    if _semver_tuple(requested) < _semver_tuple(current):
        raise VersionNotIncreasing(f"requested version {requested} is lower than current {current}")

    return requested


def _semver_tuple(v: str) -> tuple[int, int, int]:
    m = _SEMVER_RE.match(v)
    assert m
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _refuse_to_take_the_catalog_backwards(
    project_path: Path,
    git_ops: RegistryGitOps,
    name: str,
    current_version: str,
    new_version: str,
    listed: str,
    local_diff: list[FieldChange],
) -> None:
    """Raise VersionNotIncreasing when publishing would replace a catalog entry
    with older state. `client.update` replaces the entry wholesale, and this
    repo's mint.version knows nothing of a release made from another clone, so
    a clone behind the entry would renumber it and drop what this checkout
    lacks, whatever version it asks for. '' (registered, never published) or no
    field at all: nothing to protect."""
    if not _SEMVER_RE.match(listed):
        return
    following = _resolve_version(listed, None)
    if _semver_tuple(current_version) < _semver_tuple(listed):
        raise VersionNotIncreasing(
            f"this repo is at v{current_version} but the catalog already lists {name} "
            f"v{listed}; publishing v{new_version} from it would replace that entry with "
            "this clone's older state",
            recovery_hint=(
                f"v{listed} was published from another clone: run `git pull --tags`, then "
                "rerun `mintd publish`. If that release never reached origin, bring "
                "metadata.json up to the catalog entry by hand (the registry cache holds a "
                f'copy, ~/.cache/mintd/registry by default), set mint.version to "{listed}", '
                f"commit, then rerun `mintd publish`; it will publish v{following}."
            ),
        )
    if _semver_tuple(new_version) > _semver_tuple(listed):
        return
    # Not behind and not above: new_version == current_version == listed, since
    # _resolve_version never goes below current. The one such publish that is
    # not an overwrite is the documented `mintd publish <same version>` rerun
    # whose catalog PR merged in the meantime: nothing to commit and the
    # release tag already on HEAD, the state step 4 adopts.
    try:
        if not local_diff and git_ops.tag_points_at_head(project_path, f"v{listed}"):
            return
    except GitOpError as exc:
        raise VersionNotIncreasing(
            f"the catalog already lists {name} v{listed}, and whether tag v{listed} is on "
            f"HEAD (the sign of a rerun) could not be checked: {_git_error_summary(exc)}",
            recovery_hint=f"fix the git error above, then rerun `mintd publish {listed}`",
        ) from exc
    raise VersionNotIncreasing(
        f"the catalog already lists {name} v{listed}; publishing v{listed} again from "
        "this repo would overwrite it",
        recovery_hint=(
            f"v{listed} is already in the catalog. Bring this clone up to it (`git pull "
            "--tags`) and check metadata.json lists everything the entry does (the registry "
            "cache holds a copy, ~/.cache/mintd/registry by default), then run `mintd "
            f"publish` with no version to publish v{following}. A rerun of v{listed} needs "
            "nothing to commit and its tag on HEAD."
        ),
    )


def _overlay(raw: Any, dumped: Any) -> Any:
    """Re-apply the keys the model dropped onto its canonical dump.

    Publish owns the fields `Metadata` declares; every other key in the user's
    metadata.json is theirs. The sub-models keep pydantic's default
    ``extra="ignore"``, so a hand-added ``ownership.slack`` is already gone by
    the time we dump — writing the bare dump back over the file would make the
    loss durable. Merging first keeps it.

    Dicts keep ``dumped``'s canonical key order and append the user's own keys
    to the block they were written in — so a file carrying no strays comes out
    identical to the plain dump this replaced (bar the trailing newline every
    other metadata.json writer already emits: `_render.py`, `init.py`,
    `metadata_migrate.py`), and nobody's first publish after this change
    reshuffles their file. Lists merge by index when both
    elements are dicts — the ``data_products.outputs[]`` case, same length and
    order because `prepare_publish` rebuilds them with ``model_copy(update=…)``
    — and everything else takes the canonical ``dumped`` value.

    Twin of ``metadata_migrate._find_dropped_keys``: same two-tree walk, one
    reports the drops and this one prevents them. Change them together.
    """
    if isinstance(raw, dict) and isinstance(dumped, dict):
        merged = {
            key: _overlay(raw[key], val) if key in raw else val
            for key, val in dumped.items()
        }
        merged.update({k: v for k, v in raw.items() if k not in dumped})
        return merged
    if isinstance(raw, list) and isinstance(dumped, list):
        paired = [
            _overlay(r, d) if isinstance(r, dict) and isinstance(d, dict) else d
            # strict=False is load-bearing: the shorter list is paired and
            # the remainder of `dumped` is appended on the next line.
            for r, d in zip(raw, dumped, strict=False)
        ]
        return paired + dumped[len(paired):]
    return dumped


def _atomic_write_json(path: Path, content: str) -> None:
    """Write `content` to `path` atomically. See `_atomic._atomic_write_text`."""
    _atomic_write_text(path, content)


# Public alias so other modules (slice 22's metadata_migrate) can reuse the
# atomic write without duplicating the fsync ceremony. Existing slice-15
# callsites still import the private name.
atomic_write_json = _atomic_write_json


# The two stamps publish refreshes on every run. Excluded from the diff so
# that `local_diff == []` means what steps 1 and 3 already assume it means —
# "nothing to write, nothing to commit" — on a rerun at the same version.
# Without this a retry always produced a fresh commit, which moved HEAD past
# the tag the failed attempt had already created, so the tag could never be
# adopted and every "rerun, it's idempotent" hint in this module was false.
# They are also pure noise in the preview: they always differ.
_VOLATILE_STAMPS: Any = {
    "status": {"last_updated"},
    "data_products": {"outputs": {"__all__": {"last_published"}}},
}


def _compute_diff(old: Metadata, new: Metadata) -> list[FieldChange]:
    return _dict_diff(
        old.model_dump(exclude=_VOLATILE_STAMPS),
        new.model_dump(exclude=_VOLATILE_STAMPS),
    )
