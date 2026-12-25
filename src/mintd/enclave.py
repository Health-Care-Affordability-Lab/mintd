"""Typed view over `enclave_manifest.yaml`, and the enclave verbs built on it.

`enclave_add` / `enclave_remove` / `enclave_bump` manage `approved_products[]`,
`enclave_pull` fetches them into `downloaded[]`, `enclave_package` bundles
those into a `.tar.gz` transfer archive, and `enclave_verify` lands an
extracted one.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timezone
from importlib.resources import files as _files
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import TYPE_CHECKING, Literal
import unicodedata

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from ._archive_ops import ArchiveOps, TarGzArchiveOps
from ._atomic import _atomic_write_text
from .catalog import CatalogClient
from .data import (
    ImportNotFound,
    PrimaryRemovedAtHead,
    _find_consumer_findings_for_target,
    _remove_empty_dirs,
    _remove_payload,
    _require_deliverable,
    head_to_bump_to,
)
from .check import CheckFinding, _resolve_approved_product_url, consumer_walk_failure
from .producer import MissingPrimaryDataProduct, ProducerView
from ._dvc_ops import DvcImportCloneFailedHere, DvcImportPathNotFound, DvcImportRepoUnreachable, DvcImportRevRefused, DvcNotInRepoError, DvcOpError, DvcOps
from ._paths import inside, reads_as_a_drive
from .errors import MintdError
from ._dvc_ops import DvcNotInstalled

if TYPE_CHECKING:
    from ._console import Reporter
    from .check import CheckFinding

__all__ = [
    "AlreadyApproved",
    "AmbiguousSubscription",
    "AppendOnlyViolation",
    "ApprovedProduct",
    "DownloadedItem",
    "EnclaveManifest",
    "EnclavePullError",
    "InvalidTransferManifest",
    "NothingNewToPackage",
    "NothingToPackage",
    "DestinationExists",
    "PathTraversalDetected",
    "TransferContent",
    "TransferManifest",
    "TransferManifestNotFound",
    "TransferredItem",
    "WrongEnclave",
    "enclave_add",
    "enclave_bump",
    "enclave_package",
    "enclave_pull",
    "enclave_remove",
    "enclave_verify",
    "missing_downloads",
    "subscription_label",
]


class EnclavePullError(DvcOpError):
    """A single producer's `dvc import` failed during `enclave_pull`.

    A DvcOpError, so a generic DVC handler still catches it; `.repo` lets the
    hint name the producer without parsing the message. The hint follows the
    cause: an enclave that isn't a DVC repo is pointed at DVC init, not the pin."""

    def __init__(self, repo: str, cause: Exception) -> None:
        super().__init__(f"failed to pull {repo!r}: {cause}")
        self.repo = repo
        self.cause = cause
        if isinstance(cause, DvcNotInstalled):  # as from any verb: install dvc, exit 2; a retry fails the same way
            self.hint, self.exit_code = cause.hint, cause.exit_code
        elif isinstance(cause, DvcNotInRepoError):
            self.hint = (
                "enclave is not DVC-initialized; re-run `mintd enclave pull` "
                "(it initializes DVC automatically) or run `dvc init` once"
            )
        elif isinstance(cause, DvcImportPathNotFound):
            self.hint = f"check {repo}'s pin/repo, then retry: mintd enclave pull {repo}"
        elif isinstance(cause, DvcImportRevRefused):
            self.hint = (f"set the pin for this row: mintd enclave add {repo} --pin=<commit>\n"
                         "or edit approved_products[].pin in the manifest")
        elif isinstance(cause, (DvcImportRepoUnreachable, DvcImportCloneFailedHere)):
            # Its own hint says what to fix first (GitHub access through gh, the
            # network, or this computer's disk); a bare retry would fail again.
            self.hint = cause.hint
        else:
            self.hint = f"retry: mintd enclave pull {repo}"

class AppendOnlyViolation(MintdError):
    hint = "transferred[] is append-only; edit the manifest by hand"

    def __init__(self, path: Path, changed_indices: list[int]) -> None:
        super().__init__(
            f"transferred[] entries changed at indices {changed_indices} in {path}"
        )
        self.path = path
        self.changed_indices = changed_indices

class AlreadyApproved(MintdError):
    hint = "already subscribed; 'mintd enclave list' to review"

    def __init__(self, name: str, manifest_path: Path, label: str) -> None:
        super().__init__(
            f"{name!r} ({label}) already in approved_products[] of {manifest_path}"
        )
        self.name = name
        self.manifest_path = manifest_path
        self.label = label


class AmbiguousSubscription(MintdError):
    """A repo-only selector named several subscriptions of one producer.

    Its own type, not a ValueError: `pydantic.ValidationError` is a ValueError,
    so a CLI handler for one would show a malformed manifest under this hint.
    """

    hint = "pass --source-path <path> or --primary to remove one, or --all to remove every subscription"

    def __init__(self, name: str, manifest_path: Path, labels: list[str]) -> None:
        super().__init__(
            f"{name!r} has {len(labels)} subscriptions in {manifest_path}: "
            + ", ".join(labels)
        )
        self.name = name
        self.manifest_path = manifest_path
        self.labels = labels

class NothingToPackage(MintdError):
    """`enclave_package` filtered `downloaded[]` to an empty set."""

    hint = "run 'mintd enclave pull' first"


class NothingNewToPackage(NothingToPackage):
    """Every selected `downloaded[]` product has already crossed the gap.

    Expected, not a failure: the CLI catches it first and exits 0, since the
    base class's "pull first" hint is wrong here. A subclass, so an
    `except NothingToPackage` still catches it."""


class InvalidTransferManifest(MintdError):
    """`_transfer_manifest.yaml` malformed or references a missing directory."""


class TransferManifestNotFound(InvalidTransferManifest):
    """No `_transfer_manifest.yaml` at the given path.

    Its own type for its own hint: almost always, `verify` was pointed at the
    `.tar.gz` instead of the folder it was extracted into."""

    hint = (
        "point at the directory you extracted into, not the .tar.gz:\n"
        "mkdir -p incoming && tar -xzf <archive>.tar.gz -C incoming\n"
        "mintd enclave verify incoming"
    )


class WrongEnclave(InvalidTransferManifest):
    """The transfer was built for a different enclave than this repo.

    The same refusal as `land.py`'s. A product landed in the wrong enclave
    isn't undone by rerunning: `transferred[]` is append-only, so only a hand
    edit removes the row."""

    hint = (
        "nothing was moved; run this from the enclave the transfer was "
        "built for, or pass --manifest /path/to/enclave_manifest.yaml"
    )


class DestinationExists(InvalidTransferManifest):
    """`data/<repo>/<version_folder>` exists with no matching `transferred[]` row.

    Almost always a product landed by hand: the README's `tar` fallback writes
    no row, so verify doesn't skip it as already landed."""

    hint = (
        "that product is already in data/ but has no transferred[] row — it "
        "was probably landed by hand; append the row or remove the directory"
    )


class PathTraversalDetected(MintdError):
    """A `TransferContent` member would escape the extracted dir (CVE-2007-4559)."""

    hint = "unsafe paths — do not extract; contact the sender"

    def __init__(self, member: str, *, drive: bool = False) -> None:
        why = ", and a name in it reads as a Windows drive" if drive else " which escapes the dest dir"
        super().__init__(f"transfer manifest references {member!r}{why}")
        self.member = member


class TransferContent(BaseModel):
    model_config = ConfigDict(frozen=True)
    repo: str
    version_folder: str  # e.g. "e8f3a2b-2026-05-11"
    contract_pin: str
    artifact_pin: str


class TransferManifest(BaseModel):
    schema_version: Literal["2.0"] = "2.0"
    enclave_name: str
    transfer_date: datetime
    transfer_id: str
    contents: list[TransferContent] = []


class ApprovedProduct(BaseModel):
    model_config = ConfigDict(frozen=False)
    repo: str
    registry_entry: str
    pin: str
    source_path: str | None = None
    all: bool = False

def subscription_label(ap: ApprovedProduct) -> str:
    """How one subscription is named to a human, wherever it is shown.

    A subscription is a repo plus its source_path or `all`, as `enclave_add`'s
    guard keys it, so `enclave add`, `enclave list`, `check` and the pull
    status all name it through this.
    """
    # `is not None`, not truthiness: a source_path of "" is a different
    # subscription from a bare primary, and must not be shown as one.
    if ap.source_path is not None:
        return ap.source_path or "<empty source_path>"
    return "<all>" if ap.all else "<primary>"


class DownloadedItem(BaseModel):
    model_config = ConfigDict(frozen=False)
    repo: str
    output: str
    contract_pin: str
    artifact_pin: str
    fetch_strategy: Literal["dvc-import", "subtree"]
    downloaded_at: datetime
    local_path: str

class TransferredItem(BaseModel):
    model_config = ConfigDict(frozen=True)
    repo: str
    contract_pin: str
    artifact_pin: str
    transfer_date: date
    transfer_id: str
    local_path: str

class EnclaveManifest(BaseModel):
    schema_version: Literal["2.0"] = "2.0"
    enclave_name: str
    approved_products: list[ApprovedProduct] = []
    downloaded: list[DownloadedItem] = []
    transferred: list[TransferredItem] = []

    @classmethod
    def load(cls, path: Path) -> "EnclaveManifest":
        with path.open(encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        return cls.model_validate(data)

    def save(self, path: Path) -> None:
        if path.exists():
            existing = EnclaveManifest.load(path)
            changed = _diff_transferred(existing.transferred, self.transferred)
            if changed:
                raise AppendOnlyViolation(path, changed)
        content = yaml.safe_dump(self.model_dump(mode="json"), sort_keys=False)
        # Atomic: enclave_pull saves from its BaseException handler, and a write
        # cut short there must not truncate transferred[], which can't be rebuilt.
        _atomic_write_text(path, content)

    def apply_pin_bump(self, *, repo: str, new_pin: str) -> "EnclaveManifest":
        # Every row of the repo moves, as a repo keeps one pin (enclave_add).
        # The rebuild below can't tell a missing repo, hence the explicit check
        # (test_apply_pin_bump_unknown_repo_raises_import_not_found).
        if not any(ap.repo == repo for ap in self.approved_products):
            raise ImportNotFound(f"{repo!r} not in approved_products[] in this manifest")
        return self.model_copy(update={"approved_products": [
            ap.model_copy(update={"pin": new_pin}) if ap.repo == repo else ap
            for ap in self.approved_products
        ]})

def _diff_transferred(existing: list[TransferredItem], current: list[TransferredItem]) -> list[int]:
    overlap = min(len(existing), len(current))
    changed: list[int] = [i for i in range(overlap) if current[i] != existing[i]]
    if len(current) < len(existing):
        changed.extend(range(len(current), len(existing)))
    return changed

def _is_whole_repo(path: str) -> bool:
    """True for a path no pull can land. A pull lands an output under the last
    name in its path. `.`, `./` and an empty path have none, and the `..` that
    ends `data/..` is not one: dvc would write outside `_staging`, over the
    repo's good copies. `../data/o1` ends in a name, and lands."""
    return Path(path).name in ("", "..")


def _refuse_whole_repos(subscriptions: list[tuple[str, str | None]]) -> None:
    """Raise for a (repo, source_path), typed or in the manifest, that is a whole
    repo. What the producer declares is `_declared_outputs`'s to check."""
    for repo, path in subscriptions:
        if path is not None and _is_whole_repo(path):
            raise MintdError(f"{path!r} is not one output of {repo!r}; for every declared one: mintd enclave add {repo} --all",
                             hint=f"if the manifest has it, drop it first: mintd enclave remove {repo} --source-path {path!r}")


def enclave_add(
    client: CatalogClient,
    *,
    manifest_path: Path,
    name: str,
    pin: str | None = None,
    source_path: str | None = None,
    all_: bool = False,
    producer_view_factory: Callable[[str], tuple[ProducerView, str]] | None = None,
) -> Path:
    _refuse_whole_repos([(name, source_path)])
    entry = client.fetch(name)
    repo_url = entry.repo_url
    if not repo_url:
        raise ValueError(f"catalog entry {name!r} has no repository.github_url")
    existing_pin: str | None = None
    if manifest_path.exists():
        manifest = EnclaveManifest.load(manifest_path)
        # A subscription is a (repo, source_path, all) triple, not a repo, so one
        # producer can supply several. AlreadyApproved is raised here, before the
        # pin check below: the same subscription re-added at another pin is a
        # duplicate, not a pin conflict (test_add_duplicate_raises_already_approved,
        # test_enclave_add_duplicate_exits_one).
        for ap in manifest.approved_products:
            if ap.repo != name:
                continue
            if ap.source_path == source_path and ap.all == all_:
                raise AlreadyApproved(name, manifest_path, subscription_label(ap))
            # Only a real pin is inherited: a hand-edited `pin: ""` (check's
            # pin_missing) would make a second unusable row instead of resolving HEAD.
            if ap.pin.strip():
                existing_pin = ap.pin
    else:
        manifest = EnclaveManifest(enclave_name=manifest_path.parent.name)
    if existing_pin is not None:
        # One pin per repo: `check` keys its findings on the repo, and `enclave
        # bump` takes a repo, not a row. A second add inherits the recorded pin,
        # and a --pin that disagrees is refused. If the recorded pin predates the
        # new path, the add succeeds and the pull fails; the CLI says so at add.
        if pin is not None and pin != existing_pin:
            raise ValueError(
                f"{name!r} is already pinned at {existing_pin} in this manifest; "
                f"one pin per repo. Drop --pin to inherit it, or "
                f"'mintd enclave bump {name} --force' to move every subscription."
            )
        resolved_pin = existing_pin
    elif pin is None:
        factory = producer_view_factory or ProducerView.at_head
        head_view, resolved_pin = factory(repo_url)
        if source_path is None:
            _declared_outputs(head_view, name, resolved_pin, all_)
    else:
        resolved_pin = pin
    new_ap = ApprovedProduct(
        repo=name,
        registry_entry=f"catalog/data/{name}.yaml",
        pin=resolved_pin,
        source_path=source_path,
        all=all_,
    )
    new_manifest = manifest.model_copy(
        update={"approved_products": [*manifest.approved_products, new_ap]}
    )
    new_manifest.save(manifest_path)
    return manifest_path

def _validated_head_sha(
    client: CatalogClient,
    rows: list[ApprovedProduct],
    name: str,
    producer_view_factory: Callable[[str], tuple[ProducerView, str]] | None,
) -> str:
    """Resolve the producer's HEAD SHA and confirm its primary still exists.

    Changes no manifest; `enclave_bump`'s `--force` and drift paths share it.
    Takes all of the repo's rows: the URL needs one, the primary check all.
    """
    repo_url = _resolve_approved_product_url(client, rows[0])
    factory = producer_view_factory or ProducerView.at_head
    head_view, head_sha = factory(repo_url)
    # Checked when any row subscribes to the primary, since the bump moves every
    # row. Source-path and `all` rows need none (enclave_add doesn't check it for
    # them), so a producer without a primary can still be bumped for those.
    if any(ap.source_path is None and not ap.all for ap in rows):
        try:
            head_view.primary_or_raise()
        except MissingPrimaryDataProduct as e:
            raise PrimaryRemovedAtHead(name, repo_url) from e
    return head_sha


def enclave_bump(
    client: CatalogClient,
    *,
    manifest_path: Path,
    project_path: Path | None = None,
    name: str,
    force: bool = False,
    producer_view_factory: Callable[[str], tuple[ProducerView, str]] | None = None,
    check_findings: list[CheckFinding] | None = None,
) -> Path | None:
    from .check import check_project
    project_path = project_path if project_path is not None else manifest_path.parent
    manifest = EnclaveManifest.load(manifest_path)
    rows = [ap for ap in manifest.approved_products if ap.repo == name]
    if not rows:
        raise ImportNotFound(f"{name!r} not in approved_products[] in {manifest_path}")
    # `--force` repins to the producer's HEAD without check's findings, so none
    # of BumpBlocked's gates apply; only the primary is validated. After the
    # not-found check, and before the findings' up-to-date return.
    if force:
        head_sha = _validated_head_sha(client, rows, name, producer_view_factory)
        # `all(...)`, not `rows[0].pin ==`: a hand-edited manifest whose rows
        # disagree must still converge on the bump rather than strand rows 2+.
        if all(ap.pin == head_sha for ap in rows):
            return None
        new_manifest = manifest.apply_pin_bump(repo=name, new_pin=head_sha)
        new_manifest.save(manifest_path)
        return manifest_path
    findings = (
        check_findings
        if check_findings is not None
        else check_project(project_path, upgrades=True, client=client)
    )
    repo_findings = _find_consumer_findings_for_target(
        findings, source=manifest_path, field_path=f"approved_products[{name}]"
    )
    if not repo_findings:
        raise ImportNotFound(
            consumer_walk_failure(findings)
            or f"no consumer finding for {name!r} (manifest={manifest_path})"
        )
    # `check` gives one finding per row under one repo-keyed field_path, and rows
    # can disagree: the shared bump step reads them all, never by row order.
    new_pin = head_to_bump_to(
        name, repo_findings, read_head=lambda: _validated_head_sha(client, rows, name, producer_view_factory),
        source=manifest_path, pin=rows[0].pin, retry=["mintd", "enclave", "bump", name],
        field_path=f"approved_products[{name}]",
    )
    if new_pin is None:
        return None
    new_manifest = manifest.apply_pin_bump(repo=name, new_pin=new_pin)
    new_manifest.save(manifest_path)
    return manifest_path

def enclave_remove(
    client: CatalogClient,
    *,
    manifest_path: Path,
    name: str,
    source_path: str | None = None,
    all_: bool = False,
    primary: bool = False,
    downloads_root: Path | None = None,
) -> Path:
    del client
    # Selectors, mutually exclusive at the CLI:
    #   --source-path X  -> the row subscribed to X
    #   --primary        -> the bare-primary row (source_path None, all False)
    #   --all            -> every row of the repo
    # On `enclave add`, `--all` is instead the all-outputs subscription.
    manifest = EnclaveManifest.load(manifest_path)
    def _matches_approved(ap: ApprovedProduct) -> bool:
        if ap.repo != name:
            return False
        if source_path is not None:
            return ap.source_path == source_path
        if primary:
            return ap.source_path is None and not ap.all
        return True
    repo_rows = [ap for ap in manifest.approved_products if ap.repo == name]
    if not repo_rows:
        raise ImportNotFound(f"{name!r} not in approved_products[] in {manifest_path}")
    matched = [ap for ap in repo_rows if _matches_approved(ap)]
    if not matched:
        # The repo is there; only the selector matched nothing. Reachable from
        # AmbiguousSubscription's hint, which offers --primary to a repo without one.
        raise ImportNotFound(
            f"no subscription of {name!r} matches that selector in {manifest_path}; "
            "it has: " + ", ".join(subscription_label(ap) for ap in repo_rows)
        )
    # Bare `remove <repo>` over several rows: refuse rather than remove
    # subscriptions the user didn't name.
    if len(matched) > 1 and source_path is None and not primary and not all_:
        raise AmbiguousSubscription(
            name, manifest_path, [subscription_label(ap) for ap in matched]
        )
    new_approved = [ap for ap in manifest.approved_products if not _matches_approved(ap)]
    # `enclave_package` ships downloaded[] rows and never reads approved_products,
    # so a row kept for a removed subscription crosses the air gap. When in
    # doubt, drop: a bare primary's output isn't known here without a producer
    # fetch, and dropping a row a survivor still wanted costs a re-import on the
    # next pull, while keeping a revoked one ships it out on a one-way transfer.
    surviving = [ap for ap in new_approved if ap.repo == name]
    claimed_by_survivor = {ap.source_path for ap in surviving if ap.source_path is not None}
    keeps_everything = any(ap.all for ap in surviving)

    def _keep_downloaded(d: DownloadedItem) -> bool:
        if d.repo != name:
            return True
        # A surviving `all` row genuinely claims every output of the repo.
        if keeps_everything:
            return True
        if source_path is not None:
            return d.output != source_path
        if primary:
            return d.output in claimed_by_survivor
        return False  # --all / bare single-row: the repo goes entirely

    new_downloaded = [d for d in manifest.downloaded if _keep_downloaded(d)]
    new_manifest = manifest.model_copy(
        update={"approved_products": new_approved, "downloaded": new_downloaded}
    )
    new_manifest.save(manifest_path)
    downloads_root = downloads_root or (manifest_path.parent / "downloads")
    repo_downloads = downloads_root / name
    # Wipe downloads/<repo>/ once no approved_products[] or downloaded[] row
    # names the repo; transferred[] rows point under data/, so they don't count.
    if (
        repo_downloads.exists()
        and not any(ap.repo == name for ap in new_approved)
        and not any(d.repo == name for d in new_downloaded)
    ):
        shutil.rmtree(repo_downloads)
    return manifest_path

def enclave_pull(
    client: CatalogClient,
    dvc_ops: DvcOps,
    *,
    manifest_path: Path,
    repo: str | None = None,
    force: bool = False,
    downloads_root: Path | None = None,
    producer_view_factory: Callable[[str, str], ProducerView] | None = None,
    today: date | None = None,
    reporter: "Reporter | None" = None,
) -> tuple[Path, list[DownloadedItem]]:
    """Fetch every approved product into the enclave beside `manifest_path`.

    dvc runs in the enclave, `manifest_path.parent`, whatever the process's cwd:
    run elsewhere, it would cache the producer's restricted bytes in the
    enclosing repo. So `downloads_root` must stay inside the enclave. dvc itself
    refuses an output outside it, and no caller overrides it.
    """
    manifest = EnclaveManifest.load(manifest_path)
    targets = [ap for ap in manifest.approved_products if repo is None or ap.repo == repo]
    if repo is not None and not targets:
        raise ImportNotFound(f"{repo!r} not in approved_products[] in {manifest_path}")
    # A row an older mintd took. Before anything is fetched, and before the skip
    # of what is recorded, which would pass over one that --force pulled.
    _refuse_whole_repos([(ap.repo, ap.source_path) for ap in targets])
    downloads_root = downloads_root or (manifest_path.parent / "downloads")
    # `dvc import` needs a DVC repo, and `init` makes none for an enclave, which
    # has no storage of its own. A bare `.dvc/` is enough: `import` fetches from
    # the producer's remote, and no remote is written here.
    if not (manifest_path.parent / ".dvc").exists():
        dvc_ops.init(cwd=manifest_path.parent)
    today_iso = (today or date.today()).isoformat()
    factory = producer_view_factory or (lambda url, pin: ProducerView.at(url, pin))
    new_downloaded: list[DownloadedItem] = list(manifest.downloaded)
    written: list[DownloadedItem] = []
    # (repo, output, pin) triples imported during THIS call — see the dedup below.
    written_this_run: set[tuple[str, str, str]] = set()
    landed_in: set[Path] = set()  # the version folders this pull wrote

    def _save_downloaded() -> None:
        # Saves downloaded[] so far. Safe to repeat: pull never changes
        # transferred[], the only part save guards. Reads new_downloaded at call
        # time, so it sees the rebinds below; moved to module level, it must take
        # new_downloaded as an argument.
        manifest.model_copy(update={"downloaded": new_downloaded}).save(manifest_path)

    for i, ap in enumerate(targets, 1):
        # Before the skip below, so (i/N) counts every subscription, not just
        # those fetched; the label tells one repo's subscriptions apart.
        if reporter is not None:
            reporter.update_status(
                f"Fetching {ap.repo} [{subscription_label(ap)}]... ({i}/{len(targets)})"
            )
        # Skip when every output is already downloaded; a skip changes nothing,
        # so it sits outside the try below. All approved rows, not `targets`,
        # which `repo` may have filtered, hiding a sibling.
        if not force and _all_already_downloaded(
            manifest.downloaded, ap, manifest.approved_products
        ):
             continue

        try:
            entry = client.fetch(ap.repo)
            repo_url = entry.repo_url
            if not repo_url:
                raise ValueError(f"catalog entry {ap.repo!r} has no repository.github_url")
            # What to run once the producer has repaired what this pin can't land.
            # `--force`: a repair may change no byte, and a plain bump sees none.
            retry = f"'mintd enclave bump {ap.repo} --force' and 'mintd enclave pull {ap.repo}'"
            outputs = [ap.source_path] if ap.source_path is not None else _declared_outputs(
                factory(repo_url, ap.pin), ap.repo, ap.pin, ap.all, retry)
            for output in outputs:
                # Two rows of one repo can resolve to the same output
                # (`--source-path x` beside `--all`). written_this_run stops one
                # pull importing it twice, even under --force; the check on
                # new_downloaded skips what is already recorded, unless --force.
                if (ap.repo, output, ap.pin) in written_this_run:
                    continue
                if not force and _already_downloaded(new_downloaded, ap.repo, output, ap.pin):
                    continue
                # Checked before the clear: dvc refuses a linked product folder
                # too, but only after it.
                staging_dir = _in_downloads(downloads_root, downloads_root / ap.repo) / "_staging"
                # A _staging left by a killed run: import_ won't overwrite it.
                _remove_payload(staging_dir)
                # `dvc import` won't create the folder its pointer goes in.
                staging_dir.mkdir(parents=True, exist_ok=True)
                dest = staging_dir / Path(output.rstrip("/")).name
                try:
                    dvc_path = dvc_ops.import_(
                        cwd=manifest_path.parent,
                        repo_url=repo_url,
                        path=output,
                        dest=dest,
                        rev=ap.pin,
                        force=force,
                    )
                except DvcOpError as exc:
                    raise EnclavePullError(ap.repo, exc) from exc
                # dvc exits 0 and lands no file for a folder the pin can't
                # deliver. Judged as `data import` judges it, before the old
                # copy moves aside and before any row changes.
                if not (dest.is_file() or any(p.is_file() for p in dest.rglob("*"))):
                    _require_deliverable(repo_url, output.removesuffix("/."), dvc_path, name=ap.repo, rev_requested=False, retry=retry)
                artifact_pin = _read_artifact_pin(dvc_path)
                target_dir = _in_downloads(downloads_root, downloads_root / ap.repo / f"{artifact_pin[:7]}-{today_iso}")
                # Outputs with the same bytes share this folder, so even --force
                # replaces only this output's own copy below, never the folder:
                # what no row names goes after the loop, once every output landed.
                target_dir.mkdir(parents=True, exist_ok=True)
                landed_in.add(target_dir)
                # An old copy (the move would nest inside it) goes aside before
                # the new one moves in, and is removed only after: a kill at any
                # moment leaves one of them. Aside, beside the version folders,
                # package never ships it and the _staging clear never reaches it.
                final_dest = target_dir / dest.name
                aside = downloads_root / ap.repo / f"_replaced-{target_dir.name}-{dest.name}"
                if os.path.lexists(final_dest):  # a broken link too: the move can't land on it
                    _remove_payload(aside)  # left by an earlier kill; final_dest holds a copy
                    final_dest.rename(aside)
                shutil.move(str(dest), str(final_dest))
                _remove_payload(aside)
                _remove_payload(staging_dir)
                # --force replaces the (repo, output, pin) row only now, after the
                # import succeeded, so a failed re-import keeps its row. Rows at
                # other pins go in the prune after the loop.
                if force:
                    new_downloaded = [
                        d for d in new_downloaded
                        if not (d.repo == ap.repo and d.output == output and d.contract_pin == ap.pin)
                    ]
                item = DownloadedItem(
                    repo=ap.repo,
                    output=output,
                    contract_pin=ap.pin,
                    artifact_pin=artifact_pin,
                    fetch_strategy="dvc-import",
                    downloaded_at=datetime.now(),
                    # `.as_posix()`: the manifest crosses machines, and on Linux
                    # a Windows `downloads\acme\...` is one name, so
                    # _row_download_dir, which reads back only the last segment,
                    # would find no folder.
                    local_path=target_dir.as_posix(),
                )
                new_downloaded.append(item)
                written.append(item)
                written_this_run.add((ap.repo, output, ap.pin))
        except BaseException:
            # A producer failed or the run was interrupted (BaseException, so
            # Ctrl-C too): record what is on disk, this product's finished
            # outputs included, so the next run skips it, drop what it staged,
            # and the product's folder if that was all in it, then re-raise
            # unchanged. Not a linked folder: Windows' rmdir removes the link.
            _save_downloaded()
            _remove_leftovers(downloads_root, {ap.repo}, "_staging")
            _remove_empty_dirs([d for d in (downloads_root / ap.repo,) if _is_no_link(downloads_root, d)])
            raise
        # Saved per product, so a later failure or an interrupt can't lose it.
        _save_downloaded()
    # A row at a contract_pin no longer approved for its repo was left behind by
    # `enclave bump`: apply_pin_bump rewrites approved_products[].pin only, and a
    # repo keeps exactly one approved pin. `enclave_package` would ship it beside
    # the new pin's bytes, and the missing-downloads report could never clear it.
    # Dropped on every pull, not just --force; only the row goes, and the old
    # folder may stay in downloads/. After the loop, so only once every in-scope
    # subscription succeeded or was skipped, and only for `targets`' repos.
    in_scope = {ap.repo for ap in targets}
    # Membership, not "!= ap.pin": a repo holding several subscriptions may
    # hold several approved pins, and any one of them keeps a row.
    approved_pins = {
        (p.repo, p.pin) for p in manifest.approved_products if p.repo in in_scope
    }
    kept = [
        d
        for d in new_downloaded
        if d.repo not in in_scope or (d.repo, d.contract_pin) in approved_pins
    ]
    if kept != new_downloaded:
        new_downloaded = kept
        _save_downloaded()
    # Every output landed and every row is saved; a failure never gets here.
    if force:
        _keep_only_what_rows_name(downloads_root, landed_in, new_downloaded)
        _remove_leftovers(downloads_root, in_scope, "_replaced-*")
    # Name each in-scope row whose output is missing (a fresh clone has no
    # downloads/), but never fetch it unasked: the manifest records no prunes,
    # so the folder may have been removed after transfer on purpose. `--force`
    # is the asked-for re-fetch.
    if reporter is not None:
        # missing_downloads reloads from disk; that equals new_downloaded here
        # because every mutation path above ends in _save_downloaded().
        missing = missing_downloads(
            manifest_path=manifest_path, repo=repo, downloads_root=downloads_root
        )
        for d in missing:
            reporter.warn(_missing_warning(downloads_root, d))
        if missing:
            scope = f" {repo}" if repo is not None else ""
            reporter.warn(
                f"{len(missing)} recorded download(s) missing on disk — a fresh "
                f"clone, files pruned after transfer, or a pull that didn't finish; nothing is re-fetched "
                f"unasked. To re-fetch: mintd enclave pull --force{scope}"
            )
    return manifest_path, written

def _is_no_link(downloads_root: Path, folder: Path) -> bool:
    """Whether a folder in downloads/ is where its name says. downloads/ itself may be a link."""
    return Path(inside(downloads_root, folder, read="follow") or "") == folder.relative_to(downloads_root)


def _in_downloads(downloads_root: Path, folder: Path) -> Path:
    """`folder`, or an error when it is a link. Pull clears `_staging`, replaces
    what has an output's name and, with --force, removes what no row names:
    through a link each may be someone else's, or another product's. So it
    stops, rather than land and skip only the clean-up."""
    if not _is_no_link(downloads_root, folder):
        raise MintdError(f"{folder} is a link to {os.path.realpath(folder)}, where a pull could delete files it didn't write",
                         hint="remove the link, not what it leads to, then run the pull again")
    return folder


def _remove_leftovers(downloads_root: Path, repos: set[str], name: str) -> None:
    """Remove what pull left under `name` in each product's folder: what it staged,
    or each copy a kill left aside, on any day, a stale second copy once a --force
    pull has every output in. Not through a link, where pull leaves nothing."""
    for r in repos:
        if _is_no_link(downloads_root, downloads_root / r):
            for stale in (downloads_root / r).glob(name):
                _remove_payload(stale)


def _missing_warning(downloads_root: Path, d: DownloadedItem) -> str:
    """A missing row named by its output's own path, and where a pull that
    didn't finish left the output's earlier copy, when one did."""
    vf, name = _row_download_dir(downloads_root, d), Path(d.output.rstrip("/")).name
    aside = downloads_root / d.repo / f"_replaced-{vf.name}-{name}"
    left = f"; a pull that didn't finish left its earlier copy at {aside}" if os.path.lexists(aside) else ""
    return (f"{d.repo}: {d.output} @ {d.contract_pin[:7]} is recorded as downloaded "
            f"but missing on disk ({vf / name}){left}")


def _keep_only_what_rows_name(
    downloads_root: Path, folders: set[Path], rows: list[DownloadedItem]
) -> None:
    """Remove from each of `folders` what no row's output lands at: the old
    copy of an output that once had the folder's bytes, or a file put there by
    hand. A --force pull ends as clearing each folder up front left it.
    Names compare as NFC: a disk may list an accented name in a different
    Unicode form from the row's."""
    named: dict[Path, set[str]] = {}
    for d in rows:
        named.setdefault(_row_download_dir(downloads_root, d), set()).add(_output_name(d))
    for folder in folders:
        for entry in folder.iterdir():
            if unicodedata.normalize("NFC", entry.name) in named.get(folder, set()):
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()


def _row_download_dir(downloads_root: Path, d: DownloadedItem) -> Path:
    """Where a downloaded[] row's bytes live under this enclave.

    Shared by `missing_downloads` and `enclave_package`, so they agree on every
    row. Only the version folder, `local_path`'s last segment, is read: the
    path records where a past pull wrote, and is absolute when `--manifest`
    was, so in a clone at a new path it points into the old one.
    """
    return downloads_root / d.repo / Path(d.local_path).name


def _output_name(d: DownloadedItem) -> str:
    """The name a row's output lands under in its version folder, which outputs
    with the same bytes share: its output path's last segment, as NFC, since a
    disk may list an accented name in another Unicode form from the row's."""
    return unicodedata.normalize("NFC", Path(d.output.rstrip("/")).name)


def _row_entries(downloads_root: Path, d: DownloadedItem) -> list[Path]:
    """What holds a row's own output in its version folder: the entries whose
    name `_output_name` matches, or else, on a disk that finds the row's name
    anyway, as macOS and Windows ignore case, the one that differs only in case.
    The name decides, not what an entry leads to: a removed output can be a link
    to the kept one. A whole-repo row (`.`) has no name, so every entry is its
    own. None when the output is missing, or a broken link."""
    vf, own = _row_download_dir(downloads_root, d), Path(d.output.rstrip("/")).name
    there = {e: unicodedata.normalize("NFC", e.name) for e in vf.iterdir()} if vf.is_dir() else {}
    return [e for e, name in there.items() if name == _output_name(d) and e.exists()] or [
        e for e, name in there.items() if not own or (name.casefold() == _output_name(d).casefold() and (vf / own).exists())]


def _copy_only_what_rows_name(downloads_root: Path, folder: Path, dest: Path, rows: list[DownloadedItem]) -> None:
    """Copy a version folder into a transfer with only the outputs `rows` name in
    it. The rest stays behind: the copy of an output whose row is gone, or a
    file or link put there by hand, wherever the link leads.

    Links are copied as links, so `pack`'s link check sees them; followed, a
    link to `/etc/passwd` would be packed as a plain file. That check asks only
    whether a link leaves the whole transfer, so one to another product passes:
    that product can land on its own."""
    named = {e.name for d in rows if _row_download_dir(downloads_root, d) == folder for e in _row_entries(downloads_root, d)}
    shutil.copytree(folder, dest, symlinks=True, ignore=lambda at, names: set(names) - named if Path(at) == folder else ())
    for p in dest.rglob("*"):  # a link that ships may lead to what stayed behind
        if p.is_symlink() and (to := inside(dest, p, read="follow")) and not p.exists() and (folder / to).exists():
            raise InvalidTransferManifest(f"{folder / p.relative_to(dest)} is a link to {folder / to}, "
                                          "which no downloaded[] row names, so it would ship broken")


def missing_downloads(
    *,
    manifest_path: Path,
    repo: str | None = None,
    downloads_root: Path | None = None,
) -> list[DownloadedItem]:
    """downloaded[] rows whose bytes are absent on disk.

    Behind both enclave_pull's warnings and the CLI's `--json` result, which
    carries this list since warnings are silent in JSON mode. Each row's own
    output is looked for through `_row_entries`, as `enclave_package`
    looks for it.
    """
    manifest = EnclaveManifest.load(manifest_path)
    root = downloads_root or (manifest_path.parent / "downloads")
    return [
        d
        for d in manifest.downloaded
        if (repo is None or d.repo == repo) and not _row_entries(root, d)
    ]

def _declared_outputs(view: ProducerView, repo: str, pin: str, all_: bool, retry: str = "run this again") -> list[str]:
    """What an `--all` or a bare subscription stands for at `pin`: each output
    the producer's metadata.json declares, or its primary. Raises if one is a
    whole repo, before any is fetched. The user has nothing to correct, so the
    words say who has, and what to `retry` after that."""
    outputs = view.output_paths() if all_ else [view.primary_or_raise()]
    for path in outputs:
        if _is_whole_repo(path):
            raise MintdError(f"{path!r} is not one output, but the metadata.json of {repo!r} @ {pin[:7]} declares it as one",
                             hint=f"ask the producer to correct it ('mintd check' there names the repair), then {retry}")
    return outputs

def _already_downloaded(
    downloaded: list[DownloadedItem], repo: str, output: str, pin: str
) -> bool:
    return any(
        d.repo == repo and d.output == output and d.contract_pin == pin
        for d in downloaded
    )

def _all_already_downloaded(
    downloaded: list[DownloadedItem],
    ap: ApprovedProduct,
    approved: list[ApprovedProduct],
) -> bool:
    # An `all` product can gain outputs, so it is never skipped here; the
    # per-output check in the pull loop decides.
    if ap.all:
        return False
    if ap.source_path is not None:
        # source_path is the output the pull records: the loop's exact check.
        return _already_downloaded(downloaded, ap.repo, ap.source_path, ap.pin)
    # A primary's output isn't known without the fetch this skip avoids, so it
    # keys on (repo, contract_pin), exact only for a repo with one row: else a
    # sibling's row would match and the primary never be fetched. So a repo with
    # several rows, of any kind, takes the full resolve.
    if sum(1 for other in approved if other.repo == ap.repo) > 1:
        return False
    return any(d.repo == ap.repo and d.contract_pin == ap.pin for d in downloaded)

def _read_artifact_pin(dvc_path: Path) -> str:
    data = yaml.safe_load(dvc_path.read_text(encoding="utf-8"))
    outs = data.get("outs") or []
    if not outs:
        raise ValueError(f"{dvc_path} has no outs[]")
    first = outs[0]
    if not isinstance(first, dict):
        raise ValueError(f"{dvc_path} outs[0] is not a dict")
    md5 = first.get("md5")
    if not isinstance(md5, str):
        raise ValueError(f"{dvc_path} outs[0].md5 missing or non-str")
    return md5


def _next_transfer_id(manifest: EnclaveManifest, today_iso: str) -> str:
    """Pick the next sequence number for today's transfers.

    Sequence resets daily. Format: `transfer-YYYY-MM-DD-NNNNNN`.
    """
    prefix = f"transfer-{today_iso}-"
    used: set[int] = set()
    for t in manifest.transferred:
        if not t.transfer_id.startswith(prefix):
            continue
        suffix = t.transfer_id.removeprefix(prefix)
        if suffix.isdigit():
            used.add(int(suffix))
    seq = 0
    while seq in used:
        seq += 1
    return f"{prefix}{seq:06d}"


def enclave_package(
    *,
    manifest_path: Path,
    name: str | None = None,
    downloads_root: Path | None = None,
    output_archive: Path | None = None,
    output_dir: Path | None = None,
    archive_ops: ArchiveOps | None = None,
    today: date | None = None,
    resend: bool = False,
) -> tuple[Path, list[DownloadedItem]]:
    """Bundle outside-enclave `downloaded[]` into a `.tar.gz` transfer archive.

    Written to `output_archive`, or else to `<output_dir>/<transfer_id>.tar.gz`,
    unique across same-day runs. Takes `name`'s rows if given
    (`NothingToPackage` if none), skipping products whose `(repo, artifact_pin)`
    is in `transferred[]` unless `resend` (`NothingNewToPackage` if nothing is
    left). A version folder ships only the outputs rows name in it. Each packaged
    product gets a `transferred[]` row, saved only after `pack` succeeds. The
    archive carries its own README (`_render_bundle_readme`).

    Returns `(archive, skipped)`, `skipped` being the rows already across the gap.
    """
    if output_archive is None and output_dir is None:
        raise ValueError("Either output_archive or output_dir must be provided")

    manifest = EnclaveManifest.load(manifest_path)
    selected = [d for d in manifest.downloaded if name is None or d.repo == name]
    if not selected:
        raise NothingToPackage(
            f"no downloaded[] entries{' for ' + name if name else ''} in {manifest_path}"
        )

    # Keyed on the bytes, (repo, artifact_pin). Not verify's triple: a
    # metadata-only bump would ship the same bytes again, to collide inside the
    # gap. Not the version folder, which holds the pull date. So a
    # metadata-only bump ships nothing, and the inside trail misses its commit.
    shipped = {(t.repo, t.artifact_pin) for t in manifest.transferred}
    if resend:
        fresh, skipped = selected, []
    else:
        fresh = [d for d in selected if (d.repo, d.artifact_pin) not in shipped]
        skipped = [d for d in selected if (d.repo, d.artifact_pin) in shipped]

    # The same bytes under two contract pins (a same-day bump) share one folder,
    # and copytree would fail on the second. Copy once: the later row's pin
    # crosses, in the first row's place.
    by_bytes: dict[tuple[str, str], DownloadedItem] = {}
    for d in fresh:
        by_bytes[(d.repo, d.artifact_pin)] = d
    targets = list(by_bytes.values())

    # Distinct artifact pins whose 7-character prefixes collide on one day:
    # unlikely, but the same copytree failure.
    folders: dict[tuple[str, str], str] = {}
    for d in targets:
        vf = Path(d.local_path).name
        if folders.setdefault((d.repo, vf), d.artifact_pin) != d.artifact_pin:
            raise InvalidTransferManifest(
                f"two downloaded[] entries with different artifact pins share {d.repo}/{vf}"
            )

    # Raised BEFORE _next_transfer_id and before save(), so an up-to-date
    # `package` mints no transfer id and leaves the manifest byte-identical.
    if not targets:
        raise NothingNewToPackage(
            f"all {len(selected)} downloaded product(s)"
            f"{' for ' + name if name else ''} have already crossed the gap"
        )

    downloads_root = downloads_root or (manifest_path.parent / "downloads")
    # Every row, not only the one by_bytes kept: a folder ships only with each
    # of its outputs in it.
    for d in fresh:
        if not _row_entries(downloads_root, d):
            _refuse_whole_repos([(d.repo, d.output)])  # no pull can bring it back
            raise InvalidTransferManifest(
                f"downloaded[] entry references missing output: {_row_download_dir(downloads_root, d) / _output_name(d)}"
            )
    today_iso = (today or date.today()).isoformat()
    transfer_id = _next_transfer_id(manifest, today_iso)

    if output_archive is None:
        assert output_dir is not None  # for mypy; checked above
        output_archive = output_dir / f"{transfer_id}.tar.gz"

    contents: list[TransferContent] = []
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        for d in targets:
            src = _row_download_dir(downloads_root, d)
            version_folder = src.name
            dest = tmp / d.repo / version_folder
            # Every row counts, one already sent too. Rows that share a folder
            # have the same bytes, so all are sent or none is, unless two pins
            # start with the same seven characters. There a sent row's output
            # ships beside the new one: what a row names is never left out.
            _copy_only_what_rows_name(downloads_root, src, dest, manifest.downloaded)
            contents.append(
                TransferContent(
                    repo=d.repo,
                    version_folder=version_folder,
                    contract_pin=d.contract_pin,
                    artifact_pin=d.artifact_pin,
                )
            )

        transfer_manifest = TransferManifest(
            enclave_name=manifest.enclave_name,
            transfer_date=datetime.now(timezone.utc),
            transfer_id=transfer_id,
            contents=contents,
        )
        (tmp / "_transfer_manifest.yaml").write_text(
            yaml.safe_dump(
                transfer_manifest.model_dump(mode="json"), sort_keys=False
            ),
            encoding="utf-8",
        )
        # From the manifest just built, so it describes this bundle; the archive
        # is all that is sure to cross the gap.
        (tmp / "README.md").write_text(
            _render_bundle_readme(transfer_manifest, output_archive.name),
            encoding="utf-8",
        )
        # For `land.py`, which runs without PyYAML; the same object as the YAML.
        (tmp / "_transfer_manifest.json").write_text(
            json.dumps(transfer_manifest.model_dump(mode="json"), indent=2) + "\n",
            encoding="utf-8",
        )
        # In the archive, not the enclave repo, so the lander always matches the
        # bundle's format, even in an old enclave clone.
        land = tmp / "land.py"
        land.write_text(
            (_files("mintd") / "files" / "land.py.txt").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        land.chmod(0o755)

        # The staging root, 0700 from TemporaryDirectory, is the archive's root
        # member, and GNU tar gives its mode to the folder extracted into,
        # removing group access on a shared enclave server.
        os.chmod(tmp, 0o755)

        ops = archive_ops or TarGzArchiveOps()
        ops.pack(tmp, output_archive)

    # `pack` succeeded: record each item, with an absolute path even when
    # `downloads_root` is relative.
    new_transferred = list(manifest.transferred)
    for content in contents:
        local_path = str(
            (downloads_root / content.repo / content.version_folder).resolve()
        )
        new_transferred.append(
            TransferredItem(
                repo=content.repo,
                contract_pin=content.contract_pin,
                artifact_pin=content.artifact_pin,
                transfer_date=date.fromisoformat(today_iso),
                transfer_id=transfer_id,
                local_path=local_path,
            )
        )
    new_manifest = manifest.model_copy(update={"transferred": new_transferred})
    new_manifest.save(manifest_path)
    return output_archive, skipped


def _render_bundle_readme(tm: TransferManifest, archive_name: str) -> str:
    """Render the per-transfer `README.md` shipped at the archive root, from `tm` alone.

    Plain markdown that reads well with `cat`, as an enclave may have no viewer.
    An f-string, not a Jinja template: Jinja is for scaffolding.
    """
    rows = "\n".join(
        f"| {c.repo} | {c.version_folder} | {c.contract_pin[:7]} | {c.artifact_pin[:7]} |"
        for c in tm.contents
    )
    dests = "\n".join(f"    data/{c.repo}/{c.version_folder}/" for c in tm.contents)
    n = len(tm.contents)
    # The real file name, not one from `transfer_id`: `--output` can name it anything.
    archive = archive_name
    return f"""# Transfer {tm.transfer_id}

Built {tm.transfer_date.date().isoformat()} for enclave `{tm.enclave_name}`.
Contains {n} data product{"" if n == 1 else "s"}.

| Product | Version folder | Contract pin | Artifact pin |
|---------|----------------|--------------|--------------|
{rows}

The date in each version folder is the date the data was **pulled** from the
producer, not the date of this transfer. An older date does not mean stale data.

## Where these files go

Each product lands at `data/<product>/<version folder>/` in the enclave repo:

{dests}

## How to land them

    cd /path/to/{tm.enclave_name}
    mkdir -p incoming && tar -xzf {archive} -C incoming
    python3 incoming/land.py

`land.py` needs only python3 — no pip, no network, no DVC. It moves each product
into place and records it in `enclave_manifest.yaml`. Run it twice and the second
run does nothing. Use `--dry-run` to see what it would do first.

If this enclave has mintd installed (needs Python 3.11+), `mintd enclave verify
incoming` does the same job.

## If you must do it by hand

    mkdir -p data
    tar -xzf {archive} -C data
    mkdir -p transfers/received
    mv data/_transfer_manifest.yaml transfers/received/{tm.transfer_id}.yaml
    rm -f data/_transfer_manifest.json data/land.py data/README.md

This places the files but writes **no** `transferred[]` row, so the audit trail
will be missing this transfer. Running `land.py` afterwards will not silently
paper over that: it refuses, names the product, and prints the row for you to
append. `mintd enclave verify` refuses too. Prefer `land.py` from the start.
"""


def enclave_verify(
    *,
    extracted_dir: Path,
    manifest_path: Path,
    data_root: Path | None = None,
) -> tuple[Path, list[TransferredItem]]:
    """Reconcile a user-extracted transfer dir into the inside-enclave manifest.

    Every entry is checked before anything moves (the CVE-2007-4559 family):
    `repo` and `version_folder` must each be one plain name, and neither the
    folder nor a link inside it may lead out of `extracted_dir`. Entries whose
    `(repo, contract_pin, artifact_pin)` is already in `transferred[]` are
    skipped, so a rerun does nothing.

    Returns `(manifest_path, written)`, `written` being only the new rows.
    """
    manifest_yaml = extracted_dir / "_transfer_manifest.yaml"
    if not manifest_yaml.is_file():
        raise TransferManifestNotFound(
            f"_transfer_manifest.yaml not found at {manifest_yaml}"
        )

    try:
        raw = yaml.safe_load(manifest_yaml.read_text(encoding="utf-8")) or {}
        transfer = TransferManifest.model_validate(raw)
    except (yaml.YAMLError, ValidationError) as e:
        raise InvalidTransferManifest(str(e)) from e

    # Loaded first, so the checks below can skip rows already landed, whose
    # folders have moved.
    manifest = EnclaveManifest.load(manifest_path)

    # Refused before anything moves, as `land.py` refuses it.
    if transfer.enclave_name != manifest.enclave_name:
        raise WrongEnclave(
            f"transfer was built for enclave {transfer.enclave_name!r} but "
            f"{manifest_path} is enclave {manifest.enclave_name!r}"
        )

    data_root = data_root or (manifest_path.parent / "data")
    existing_keys = {
        (t.repo, t.contract_pin, t.artifact_pin) for t in manifest.transferred
    }


    # Two entries with one destination are refused: the second move would fail
    # and strand the first without a row.
    seen_dests: set[Path] = set()
    for content in transfer.contents:
        # (a) `repo` is a single name, checked even for rows already landed and
        # before any file is touched: not empty, no `/` (the collision check (f)
        # compares leaf folders), and as a recorded path, not `.`, `..`,
        # absolute, a drive or with a `\\`. An absolute `repo` would discard the
        # left side of `/`: `extracted_dir / "/etc"` is `/etc`.
        if (
            not content.repo
            or "/" in content.repo
            or inside(Path("."), content.repo, read="recorded", dotdot="refuse") is None
        ):
            raise PathTraversalDetected(
                f"{content.repo}/{content.version_folder}", drive=reads_as_a_drive(content.repo)
            )
        # (b) The same for `version_folder`, as strings: a `..` under the repo folder
        # resolves back inside `extracted_dir`, so the resolve check (d) would pass it.
        if (
            not content.version_folder
            or "/" in content.version_folder
            or inside(Path("."), content.version_folder, read="recorded", dotdot="refuse") is None
        ):
            raise PathTraversalDetected(
                f"{content.repo}/{content.version_folder}", drive=reads_as_a_drive(content.version_folder)
            )

        # Already landed, so its folder has moved: no file checks.
        key = (content.repo, content.contract_pin, content.artifact_pin)
        if key in existing_keys:
            continue

        # (c) Existence check — safe now that string-level guards passed.
        member = extracted_dir / content.repo / content.version_folder
        if not member.exists():
            raise InvalidTransferManifest(
                f"manifest references {content.repo}/{content.version_folder} but dir not present"
            )

        # (d) Resolve check — catches symlink at the version_folder
        # itself pointing outside `extracted_dir`.
        if inside(extracted_dir, member, read="follow", root_ok=True) is None:
            raise PathTraversalDetected(
                f"{content.repo}/{content.version_folder}"
            )

        # (e) No link inside the data may point out of `extracted_dir`.
        for p in member.rglob("*"):
            if p.is_symlink():
                if inside(extracted_dir, p, read="follow", root_ok=True) is None:
                    raise PathTraversalDetected(str(p))

        # (f) Never overwrite an existing destination or send two entries to
        # one; checked before any move, so none is stranded without a row.
        dest = data_root / content.repo / content.version_folder
        if dest in seen_dests:
            raise InvalidTransferManifest(
                f"transfer manifest contains duplicate destination {dest}"
            )
        seen_dests.add(dest)
        if dest.exists():
            raise DestinationExists(
                f"refusing to overwrite existing dest {dest} for new transferred[] entry"
            )

    new_transferred = list(manifest.transferred)
    written: list[TransferredItem] = []
    for content in transfer.contents:
        key = (content.repo, content.contract_pin, content.artifact_pin)
        if key in existing_keys:
            # Idempotent — already verified.
            continue
        src = extracted_dir / content.repo / content.version_folder
        dest = data_root / content.repo / content.version_folder
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Appeared since the checks above: another process is writing here.
        if dest.exists():
            raise InvalidTransferManifest(
                f"dest {dest} appeared during verify (concurrent modification?)"
            )
        shutil.move(str(src), str(dest))
        item = TransferredItem(
            repo=content.repo,
            contract_pin=content.contract_pin,
            artifact_pin=content.artifact_pin,
            transfer_date=transfer.transfer_date.date(),
            transfer_id=transfer.transfer_id,
            local_path=str(dest.resolve()),
        )
        new_transferred.append(item)
        written.append(item)

    new_manifest = manifest.model_copy(update={"transferred": new_transferred})
    new_manifest.save(manifest_path)
    return manifest_path, written
