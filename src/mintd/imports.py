"""Consumer-side dependency view.

Unifies the two ways DVC records imports on the consumer side:
  - standalone `.dvc` files (from `dvc import`)
  - `dvc.lock` stage deps with a `repo:` block (from pipeline stages)

`scan_imports()` walks both and returns a list of typed `DataDependency`
records, one per `.dvc` file and one per lock stage no `.dvc` file records. PR 7's `mintd check --upgrades` consumes this.

Both are read as dvc reads them (`_dvc_state.load_pointer`: UTF-8, YAML 1.2), so a path dvc wrote bare as `no`
or `1:30` stays text. A file that can't be read whole is `DamagedImport`, naming it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from ._dvc_state import PointerCutShort, load_pointer
from .errors import MintdError


class NotAnImportError(Exception):
    """Raised when a `.dvc` file has no `deps[*].repo` — it's a `dvc add` track,
    not a `dvc import`. `scan_imports` catches and skips."""


class DamagedImport(MintdError):
    """A `.dvc` file or `dvc.lock` whose imports can't be read whole: a value dvc writes is missing or of the
    wrong type. Not a `PointerCutShort`, whose hint, `mintd data add`, is wrong for an import."""

    def __init__(self, path: Path, detail: str) -> None:
        super().__init__(f"{path} is cut short or damaged: {detail}")
        # dvc repro refuses a damaged lock, so it has to be moved aside first
        self.hint = ("restore it from git\nor move it aside, then run:\ndvc repro" if path.name == "dvc.lock"
                     else "restore it from git\nor move it and what it tracks aside, then import again")


class UnparsableImport(DamagedImport):
    """The file isn't YAML or isn't UTF-8, so nothing in it says it is an import."""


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

    @classmethod
    def from_dvc_file(cls, path: Path) -> "DataDependency":
        data = _read_yaml(path)
        with _in_dvcs_shape(path):
            deps = data.get("deps") or []
            if not deps or not isinstance(deps[0], dict) or "repo" not in deps[0]:
                raise NotAnImportError(f"{path} has no deps[*].repo — not an import")

            dep = deps[0]
            repo = dep["repo"]
            out = data["outs"][0]  # dvc writes an import's one output last: a file cut before it has none
            return cls(
                source=path,
                kind="dvc_file",
                producer_repo=repo["url"],
                # A null, absent or unquoted-numeric `rev_lock` is "no usable
                # pin", not damage: all three read as the empty pin the
                # `check` guard refuses, and only a value YAML handed over AS
                # TEXT is the pin the user wrote. YAML 1.2 reads an unquoted
                # `rev_lock: 0123456` as the number 123456, its leading zero
                # lost, and `4171e80` as a float, so `str()` here would mint
                # a different, valid-looking pin and `check` would compare
                # against the wrong revision in silence. Refusing costs a
                # hand-edited pin its quotes and buys a loud `pin_missing`.
                contract_pin=_pin(repo),
                output_path=dep["path"],
                local_path=out["path"],
                artifact_md5=out.get("md5"),
                stage_name=None,
            )

    @classmethod
    def from_dvc_lock_stage(
        cls,
        stage_name: str,
        stage_block: dict[str, Any],
        lock_path: Path,
    ) -> list["DataDependency"]:
        """Extract every dep with a `repo:` block from one stage. TypeError
        for `deps` that isn't a list, null (a lock cut there) included:
        walked as one, a mapping's keys or a string's letters would each be
        skipped as no import. A stage with no `deps` key has none."""
        results: list["DataDependency"] = []
        deps = stage_block.get("deps", [])
        if not isinstance(deps, list):
            raise TypeError("deps is not a list")
        for dep in deps:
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
    damaged: list[DamagedImport] | None = None,
) -> list[DataDependency]:
    """Walk both dependency-recording shapes: every `.dvc` file, then each
    `dvc.lock` stage dep no `.dvc` file records (`_dedup`).

    A file that can't be read whole raises `DamagedImport`, so no caller
    takes a short list for a whole one. A caller that lists what it can
    passes `damaged`: each such error is appended there, a file the OS won't
    let it read as one too, and the walk goes on.
    """
    results: list[DataDependency] = []
    lock_path = repo_root / "dvc.lock"
    for path in [*sorted((repo_root / under).rglob("*.dvc")), *([lock_path] if lock_path.exists() else [])]:
        try:
            results.extend(_lock_imports(path) if path == lock_path else [DataDependency.from_dvc_file(path)])
        except NotAnImportError:
            continue
        except (DamagedImport, OSError) as exc:
            if damaged is None:
                raise
            damaged.append(DamagedImport(path, f"unreadable: {exc.strerror or exc}") if isinstance(exc, OSError) else exc)
    return _dedup(results)


def _lock_imports(lock_path: Path) -> list[DataDependency]:
    """Every stage import in `dvc.lock`, or `DamagedImport`: never some of
    them, so the result doesn't depend on which stage is damaged."""
    lock = _read_yaml(lock_path)
    with _in_dvcs_shape(lock_path):
        return [dep for name, stage in (lock.get("stages") or {}).items() if isinstance(stage, dict)
                for dep in DataDependency.from_dvc_lock_stage(name, stage, lock_path)]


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


def _pin(repo: dict[str, Any]) -> str:
    """`rev_lock` exactly as YAML handed it over, or `""` when it did not hand
    over text at all. See `DataDependency.from_dvc_file` for why a non-`str`
    is refused rather than coerced."""
    value = repo.get("rev_lock")
    return value if isinstance(value, str) else ""


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = load_pointer(path)
    except PointerCutShort as exc:
        raise UnparsableImport(path, exc.detail) from exc
    return data if isinstance(data, dict) else {}


@contextmanager
def _in_dvcs_shape(path: Path) -> Iterator[None]:
    """`DamagedImport` naming `path` when the block meets a value that is
    missing or of the wrong type."""
    try:
        yield
    except (LookupError, TypeError, AttributeError, ValidationError) as exc:
        raise DamagedImport(path, "an import it records isn't in the shape dvc writes") from exc
