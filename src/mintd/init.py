"""Project scaffolding — `mintd init`.

Renders the scaffold through the vendored Jinja templates in
`src/mintd/files/`, runs `git init`, and (for non-enclave types) `dvc init`.
Returns the project path and the list of rendered files so the CLI can print
per-file output.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from ._config import _default_config_path
from ._console import Reporter
from .errors import CREDENTIAL_FIX, MintdError, url_refusal
from ._init_ops import InitNonInteractive, InitOpError, InitOps, SubprocessInitOps
from ._paths import inside
from ._storage_state import compute_storage_prefix, slug_problem
from ._templates import (
    InitNameInvalid,
    project_full_name,
    render_scaffold,
    scaffold_targets,
    validate_project_name,
)
from .model import DvcStorage, Metadata, Storage
from ._atomic import _atomic_write_text

_DVC_INIT_TYPES: frozenset[str] = frozenset({"data", "code", "project"})

# Written before the first scaffold file, removed only after a fully
# successful init. Its presence is what makes "this directory is init's own
# half-finished output" provable rather than inferred.
_SENTINEL_NAME = ".mintd-init-incomplete"

_TIERS: list[tuple[str, str]] = [
    ("labonly", "Lab-only — internal data, private to lab members"),
    ("public", "Public — shareable with the world, no restrictions"),
    ("licensed", "Licensed — DUA / contractual restrictions, gated access"),
]


class InitDestinationExists(MintdError):
    """The target already holds files the scaffold would overwrite."""

    def __init__(self, msg: str, *, hint: str | None = None) -> None:
        super().__init__(msg)
        self.hint = hint


def _resuming(sentinel: Path, metadata_path: Path, full_name: str) -> bool:
    """True iff a previous ``init_project`` crashed here, on this project.

    The sentinel proves it: the metadata's shape alone would also match a
    hand-written metadata.json and wire lab storage into it. A metadata.json
    that can't be read or parsed is no match, so init refuses rather than raising.
    """
    if not sentinel.is_file():
        return False
    try:
        raw = json.loads(metadata_path.read_text(encoding="utf-8"))
        return bool(raw["project"]["full_name"] == full_name)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _undo_dvc_init(project_path: Path, ops: InitOps) -> None:
    """Remove and unstage the .dvc/ this init made; the unstage is best-effort and never raises over the first error."""
    shutil.rmtree(project_path / ".dvc", ignore_errors=True)
    ops.git_unstage(project_path, [".dvc"])


def _dvc_init(project_path: Path, ops: InitOps) -> None:
    """``dvc init``. One that fails or runs out of time can leave a .dvc/, and a resume skips dvc init when one
    exists, so it is removed as the storage step's rollback removes it. Only when nothing was at .dvc before: a
    user's own .dvc file or link is neither removed nor unstaged."""
    made_here = not os.path.lexists(project_path / ".dvc")
    try:
        ops.dvc_init(project_path)
    except Exception:
        if made_here:
            _undo_dvc_init(project_path, ops)
        raise


def _https_remote(raw: str) -> str:
    """A git remote URL in the form the ``github_url`` field wants: the shared
    ``https_remote``. Only ever *suggested* to a human, who confirms it."""
    from ._registry_git_ops import https_remote

    return https_remote(raw)


def _prompt_classification(
    *,
    reporter: Reporter,
    prompt_fn: Callable[[str], str] = input,
    isatty_fn: Callable[[], bool] = lambda: sys.stdin is not None and sys.stdin.isatty(),  # None: stdin closed
) -> tuple[str, str | None]:
    """Interactive classification + slug prompt.

    Returns ``(tier, slug)`` where ``slug`` is None for ``labonly`` /
    ``public`` and a validated URL-safe string for ``licensed``. Raises
    ``InitNonInteractive`` when stdin isn't a TTY — init's tier choice
    is governance-critical and must not be flag-driven.
    """
    if not isatty_fn():
        raise InitNonInteractive("init is interactive; run from a terminal")

    def ask(text: str) -> str:
        try:
            return prompt_fn(text).strip()
        except EOFError:  # Ctrl-D, or stdin closed
            if sys.stderr is not None and sys.stderr.isatty():  # Ctrl-D echoes no newline; end the prompt's
                sys.stderr.write("\n")  # line on the terminal, whatever the output mode (-q, --json)
            raise InitNonInteractive("no answer given", hint="run mintd init again and answer the prompt") from None

    reporter.info("Choose a storage classification for this product:")
    for i, (_key, desc) in enumerate(_TIERS, 1):
        reporter.info(f"  {i}. {desc}")

    while True:
        raw = ask("Choice [1-3]: ")
        try:
            idx = int(raw)
        except ValueError:
            reporter.warn(f"Not a number: {raw!r}. Enter 1, 2, or 3.")
            continue
        if 1 <= idx <= len(_TIERS):
            tier = _TIERS[idx - 1][0]
            break
        reporter.warn(f"Out of range: {idx}. Enter 1, 2, or 3.")

    slug: str | None = None
    if tier == "licensed":
        while True:
            slug = ask("Slug (licensor / DUA, e.g. 'optum'): ")
            if not slug:
                reporter.warn("Slug is required for licensed tier.")
                continue
            if problem := slug_problem(slug):
                reporter.warn(problem)
                continue
            break

    return tier, slug


def _refuse_credentialed(metadata: Metadata, path: Path) -> None:
    """A resumed init reads a metadata.json the user may have edited, and writes it back."""
    repo = metadata.repository
    for field, url in (("repository.github_url", repo.github_url), ("repository.mirror.url", repo.mirror.url)):
        if why := url_refusal(url):
            raise InitOpError(f"{path}: {field} {why}", hint=CREDENTIAL_FIX)


def init_project(
    *,
    project_type: Literal["data", "code", "project", "enclave"],
    name: str,
    target_dir: Path,
    language: Literal["python", "r", "stata"] = "python",
    use_current_repo: bool = False,
    classification: str | None = None,
    slug: str | None = None,
    bucket: str | None = None,
    endpoint: str | None = None,
    profile: str | None = None,
    force: bool = False,
    ops: InitOps | None = None,
    reporter: Reporter | None = None,
    timeout: float | None = 30.0,  # each git and dvc call's limit, when ops isn't given
) -> tuple[Path, list[Path]]:
    """Initialize a fresh mintd project with storage configuration."""
    # Preflight: validate, then refuse, then write. Nothing touches the disk until
    # every refusal is checked, so a refused init leaves nothing behind.
    validate_project_name(name)
    full_name = project_full_name(project_type, name)
    project_path = target_dir if use_current_repo else target_dir / full_name
    metadata_path = project_path / "metadata.json"

    wants_storage = classification is not None and project_type in _DVC_INIT_TYPES
    if wants_storage and not bucket:
        # Here, with the other refusals, not in the storage block after the writes.
        raise InitOpError(
            f"storage_bucket_prefix is not set in {_default_config_path()}",
            hint="to set it: mintd config setup\nor: mintd config setup --set storage_bucket_prefix=<bucket>\n"
            "then rerun the same command",
        )
    # Validated once, above; re-bound as a plain str so the storage block
    # needs no second check. Truthy iff storage is wanted and configured.
    storage_bucket: str = bucket if wants_storage and bucket else ""

    # lexists, not exists: a broken symlink is still something the user put
    # there, and write_text would follow it out of the project.
    targets = scaffold_targets(
        project_type=project_type, name=name, language=language
    )
    collisions = sorted(
        rel for rel in targets if os.path.lexists(project_path / rel)
    )

    # After a crash here, resume redoes only the storage wiring and leaves the
    # tree, user edits included. Only over a complete tree: a crash mid-render
    # also leaves the sentinel and metadata.json, so a partial tree is refused
    # below, where --force re-renders it.
    sentinel = project_path / _SENTINEL_NAME
    resuming = (
        not force
        and len(collisions) == len(targets)
        and _resuming(sentinel, metadata_path, full_name)
    )

    # Refused even under --force: --force authorizes overwriting files in
    # THIS project, never following a link out of it.
    # Resolved whole: `lexists` catches a linked leaf, not a linked folder above it (`code/ -> ../shared_code`),
    # which mkdir accepts and write_text follows out. A link loop reads as outside: refused, not a traceback.
    escaping = sorted(r for r in targets if inside(project_path, project_path / r, read="follow", root_ok=True) is None)
    if escaping:
        raise InitDestinationExists(
            f"refusing to write outside {project_path} through a symlink:\n  "
            + "\n  ".join(escaping),
            hint="a directory in the scaffold's path is a symlink\nreplace it with a real directory",
        )

    if collisions and not force and not resuming:
        raise InitDestinationExists(
            f"refusing to overwrite {len(collisions)} existing "
            f"file(s) in {project_path}:\n  " + "\n  ".join(collisions),
            hint=(
                "move them aside, or re-run with --force to overwrite them.\n"
                "--force re-renders every file above, metadata.json included, "
                "so anything you added to it is lost."
            ),
        )

    ops = ops or SubprocessInitOps(timeout=timeout)

    # Storage's names, and its one refusal, are known before any write, so they
    # are settled here with the other refusals.
    prefix = remote_name = remote_url = ""
    existing_remote: str | None = None
    if storage_bucket:
        prefix = compute_storage_prefix(
            classification=classification,  # type: ignore[arg-type]
            project_name=full_name,
            slug=slug,
        )
        remote_name = full_name
        remote_url = f"s3://{storage_bucket}/{prefix}"
        # An existing .dvc/ may hold a remote of this name that mintd never wrote;
        # its URL, not --force or a resume, says whether it is ours.
        if (project_path / ".dvc").is_dir():
            existing_remote = ops.dvc_remote_url(project_path, remote_name)
        if existing_remote is not None and existing_remote != remote_url:
            raise InitOpError(
                f"DVC remote {remote_name!r} already points at "
                f"{existing_remote}, not {remote_url}. mintd will not repoint "
                "an existing remote -- pushes would go somewhere you did not "
                f"choose. If it is stale, `dvc remote remove {remote_name}` "
                "and rerun; otherwise rename it."
            )

    try:
        project_path.mkdir(parents=True, exist_ok=True)
        # Unlinked first, as in _write_file: the link check above skips the
        # sentinel, and write_text would follow a link there.
        sentinel.unlink(missing_ok=True)
        sentinel.write_text("", encoding="utf-8")
        written = (
            []
            if resuming
            else render_scaffold(
                project_type=project_type,
                name=name,
                language=language,
                target_dir=project_path,
            )
        )
    except OSError as exc:
        # A --path that is a file or unwritable: the CLI shows a MintdError, but
        # a bare OSError as a traceback.
        raise InitOpError(f"cannot write to {project_path}: {exc}") from exc

    if resuming and reporter is not None:
        reporter.info(
            f"resuming interrupted init in {project_path}; configuring storage only"
        )

    ops.git_init(project_path)
    # `dvc init` fails on an existing .dvc/, as on a resume or --use-current-repo.
    # The rollback below deletes the .dvc/ it made, so a resume after it inits again.
    dvc_initialized_here = False
    if project_type in _DVC_INIT_TYPES and not (project_path / ".dvc").is_dir():
        _dvc_init(project_path, ops)
        dvc_initialized_here = True

    if storage_bucket:
        # Names, and the refusal for a remote pointing elsewhere, are settled in
        # the preflight.
        if existing_remote is None and not dvc_initialized_here and reporter is not None:
            # Adding into a .dvc/ mintd did not create: `-d` makes this the
            # default remote, which is a change to a file the user owns.
            reporter.warn(
                f"pointing DVC remote {remote_name!r} at {remote_url} "
                "in an existing .dvc/config; this becomes the default remote"
            )

        try:
            # Called even when the remote exists: a run cut short may still need
            # its endpointurl, profile and version_aware steps; `exists` skips
            # only the add.
            ops.dvc_remote_add(
                project_path,
                name=remote_name,
                url=remote_url,
                default=True,
                endpoint=endpoint,
                profile=profile,
                exists=existing_remote is not None,
            )

            # Any storage key is dropped before validating, so a template that
            # writes a partial storage block can't fail validation before it is
            # replaced. The templates write none.
            try:
                raw = json.loads(metadata_path.read_text(encoding="utf-8"))
                raw.pop("storage", None)
                metadata = Metadata.model_validate(raw)
            except (ValueError, TypeError) as exc:
                # On a resume the user may have edited it. pydantic's
                # ValidationError is a ValueError; uncaught, it is a traceback.
                raise InitOpError(
                    f"{metadata_path} is not valid mintd metadata: {exc}"
                ) from exc
            _refuse_credentialed(metadata, metadata_path)
            # The tier just chosen, on a resume too: one answered differently from the run cut short
            # would otherwise keep the first answer while the prefix below follows the new one.
            metadata.governance.classification = classification or metadata.governance.classification
            metadata.storage = Storage(
                provider="s3",
                bucket=storage_bucket,
                prefix=prefix,
                endpoint=endpoint or "",
                versioning=True,
                dvc=DvcStorage(remote_name=remote_name),
            )
            _atomic_write_text(
                metadata_path,
                metadata.model_dump_json(by_alias=True, exclude_none=False, indent=2)
                + "\n",
            )
        except Exception:
            # Remove and unstage the .dvc/ this call made (the unstage is
            # best-effort and never raises over the first error). metadata.json
            # and the sentinel stay, so the same command resumes. A .dvc/ that was
            # already there may hold credentials and unpushed cache: not ours.
            if dvc_initialized_here:
                _undo_dvc_init(project_path, ops)
            elif reporter is not None:
                # Nothing to undo safely, but `dvc remote add -d` has already
                # repointed core.remote in a config we do not own. Say so.
                reporter.warn(
                    f"left {project_path / '.dvc' / 'config'} as-is; "
                    "mintd may have changed your default remote"
                )
            raise

    # `dvc init` stages .dvc/config, and setting cache.type and the remote
    # rewrites it: restage it, so a commit takes the config with the remote. A
    # failed restage only warns: failing a healthy init would make the rerun refuse.
    # Gated on the project type, not on storage: cache.type is set even with no
    # classification.
    if project_type in _DVC_INIT_TYPES:
        try:
            ops.git_add(project_path, [".dvc/config"])
        except InitOpError:
            if reporter is not None:
                reporter.warn(
                    "could not restage .dvc/config; run: git add .dvc/config"
                )

    # `mintd check` errors on an empty repository.github_url, and register and release refuse
    # an error, so warn now. Read from the file, as `check` reads it, so the two
    # agree; best-effort, since an unreadable file is `check`'s to report.
    if reporter is not None:
        try:
            meta_raw = json.loads(metadata_path.read_text(encoding="utf-8"))
            url_missing = not str(meta_raw["repository"]["github_url"] or "").strip()
        except (OSError, ValueError, KeyError, TypeError):
            url_missing = False
        if url_missing:
            # Suggested whenever there is an origin: a fresh `git init` has none,
            # but `--force` into a clone does. Best-effort: losing the suggestion
            # must not fail a healthy init.
            try:
                origin = ops.git_origin_url(project_path)
            except (OSError, InitOpError):
                origin = None
            suggestion = (
                f" This repo's git origin is {_https_remote(origin)} — "
                "probably what belongs in the field."
                if origin and not url_refusal(origin)
                else ""
            )
            reporter.warn(
                f"{metadata_path}: repository.github_url is empty, so "
                "`mintd check` reports an error here, and register and release refuse. "
                "Run `mintd config setup` to set registry_org (future "
                "scaffolds derive it from that), and fill this one in."
                + suggestion
            )

    # Last, and only on full success: the project is finished. Best-effort, like
    # the restage above.
    try:
        sentinel.unlink(missing_ok=True)
    except OSError:
        if reporter is not None:
            reporter.warn(
                f"could not remove {_SENTINEL_NAME}; "
                "delete it before rerunning init"
            )

    return project_path, written


__all__ = [
    "init_project",
    "_prompt_classification",
    "InitDestinationExists",
    "InitNameInvalid",
    "InitNonInteractive",
]
