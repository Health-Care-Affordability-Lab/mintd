"""Consumer-side dependency view.

Unifies the two ways DVC records imports on the consumer side:
  - standalone `.dvc` files (from `dvc import`)
  - `dvc.lock` stage deps with a `repo:` block (from pipeline stages)

`scan_imports()` walks both and returns a list of typed `DataDependency`
records, one per `.dvc` file and one per lock stage no `.dvc` file records. PR 7's `mintd check --upgrades` consumes this.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict

from ._dvc_state import discover_all_outs


class NotAnImportError(Exception):
    """Raised when a `.dvc` file has no `deps[*].repo` — it's a `dvc add` track,
    not a `dvc import`. `scan_imports` catches and skips."""


class DataDependency(BaseModel):
    """Typed view over one imported dependency on the consumer side."""

    model_config = ConfigDict(frozen=True)

    source: Path
    kind: Literal["dvc_file", "dvc_lock_stage"]
    producer_repo: str
    contract_pin: str
    output_path: str
    local_path: str
    artifact_md5: str | None = None
    stage_name: str | None = None
    #: What `dvc import --rev` was given (a branch, a tag or a commit), or `""`: a plain import records none.
    rev: str = ""

    @classmethod
    def from_dvc_file(cls, path: Path) -> "DataDependency":
        data = _read_yaml(path)
        deps = data.get("deps") or []
        outs = data.get("outs") or []
        if not deps or not isinstance(deps[0], dict) or "repo" not in deps[0]:
            raise NotAnImportError(f"{path} has no deps[*].repo — not an import")

        dep = deps[0]
        repo = dep["repo"]
        out = outs[0] if outs else {}
        return cls(
            source=path,
            kind="dvc_file",
            producer_repo=repo["url"],
            # A null, absent or unquoted-numeric `rev_lock` is "no usable
            # pin". None of the three is a parse error, and raising any of
            # them out of `scan_imports` takes down every caller. They all
            # read as the empty pin the `check` guard refuses; only a value
            # YAML already handed over AS TEXT is the pin the user wrote.
            #
            # The `int` arm is not fussiness. YAML 1.1 resolves an unquoted
            # `rev_lock: 0123456` as OCTAL, so it reaches this line as 42798
            # and the digits the user typed no longer exist to recover --
            # `str()` here would mint a different, valid-looking pin and
            # `check` would compare against the wrong revision in silence.
            # Refusing costs a hand-edited all-digit pin its quotes and buys
            # a loud `pin_missing` in place of a quiet wrong answer.
            contract_pin=_pin(repo),
            output_path=dep["path"],
            local_path=out.get("path", ""),
            artifact_md5=out.get("md5"),
            stage_name=None,
            rev=_rev(path, repo),
        )

    @classmethod
    def from_dvc_lock_stage(
        cls,
        stage_name: str,
        stage_block: dict[str, Any],
        lock_path: Path,
    ) -> list["DataDependency"]:
        """Extract every dep with a `repo:` block from one stage."""
        results: list["DataDependency"] = []
        for dep in stage_block.get("deps") or []:
            if not isinstance(dep, dict) or "repo" not in dep:
                continue
            repo = dep["repo"]
            results.append(
                cls(
                    source=lock_path,
                    kind="dvc_lock_stage",
                    producer_repo=repo["url"],
                    contract_pin=_pin(repo),  # see `from_dvc_file`
                    output_path="",
                    local_path=dep.get("path", ""),
                    artifact_md5=dep.get("md5"),
                    stage_name=stage_name,
                )
            )
        return results


def scan_imports(
    repo_root: Path,
    *,
    under: str = "data/imports",
) -> list[DataDependency]:
    """Walk both dependency-recording shapes: every `.dvc` file, then each
    `dvc.lock` stage dep no `.dvc` file records (`_dedup`).
    """
    results: list[DataDependency] = []

    imports_dir = repo_root / under
    if imports_dir.exists():
        for dvc_path in sorted(imports_dir / rel for rel in discover_all_outs(imports_dir)):
            try:
                results.append(DataDependency.from_dvc_file(dvc_path))
            except NotAnImportError:
                continue

    lock_path = repo_root / "dvc.lock"
    if lock_path.exists():
        lock = _read_yaml(lock_path)
        for stage_name, stage_block in (lock.get("stages") or {}).items():
            if isinstance(stage_block, dict):
                results.extend(
                    DataDependency.from_dvc_lock_stage(stage_name, stage_block, lock_path)
                )

    return _dedup(results)


def _dedup(deps: list[DataDependency]) -> list[DataDependency]:
    """Every `.dvc` file, each its own import: two in different folders can
    record one output at one pin, and merging them hid one from `check`, so
    `--bump` found no finding for it. A `dvc.lock` stage recording the same
    import as a `.dvc` file, or as an earlier stage, is dropped."""
    files = [d for d in deps if d.kind == "dvc_file"]
    on_file = {(d.producer_repo, d.local_path, d.contract_pin) for d in files}
    stages: dict[tuple[str, ...], DataDependency] = {}
    for dep in deps:
        key = (dep.producer_repo, dep.local_path, dep.contract_pin)
        if dep.kind != "dvc_file" and key not in on_file:
            stages.setdefault(key, dep)
    return files + list(stages.values())


def _rev(path: Path, repo: dict[str, Any]) -> str:
    """What `dvc import --rev` was given, or `""` when the pointer at ``path`` records none, or no text. DVC writes
    YAML 1.2, where a branch named `on` or `no` needs no quotes; PyYAML reads that as a boolean, so read it as text."""
    value = repo.get("rev")
    if isinstance(value, bool):
        value = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["deps"][0]["repo"]["rev"]
    return value if isinstance(value, str) else ""


def _pin(repo: dict[str, Any]) -> str:
    """`rev_lock` exactly as YAML handed it over, or `""` when it did not hand
    over text at all. See `DataDependency.from_dvc_file` for why a non-`str`
    is refused rather than coerced."""
    value = repo.get("rev_lock")
    return value if isinstance(value, str) else ""


def _read_yaml(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        return {}
    return data
