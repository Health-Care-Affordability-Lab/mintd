"""Frictionless Table Schema generation for `mintd data schema generate`.

Algorithm ported from v1 (`mintd/src/mintd/utils/schema.py`). pandas +
pyarrow are loaded lazily inside the entry functions so this module
imports cleanly on default mintd installs (no `[schema]` extra) — the
ImportError surfaces only when the CLI actually runs the command. See
SLICE-41.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from ._paths import rel
from .errors import MintdError
from typing import Any, TypedDict

FRICTIONLESS_SCHEMA_URL = "https://specs.frictionlessdata.io/schemas/table-schema.json"

SUPPORTED_EXTENSIONS = {".csv", ".dta", ".json", ".parquet"}

DEFAULT_MISSING_VALUES = ["", "NA", "."]

# A value a number would change: a leading zero before a digit, or 16 or more digits before any point (past 2**53 a
# double rounds). A CSV column holding one is typed as text. The scaffold's schema writers and its Stata ingest carry
# the same pattern.
TEXT_SHAPED = r"^\s*[+-]?(0[0-9]|[0-9]{16})"


class SchemaExtraNotInstalled(MintdError):
    """Raised when `mintd data schema generate` runs without the `[schema]` extra.

    No hint of its own: the CLI gives the install line, which lives in cli.py.
    """


def _lazy_pandas() -> Any:
    try:
        import pandas as pd  # type: ignore[import-untyped,import-not-found]
    except ImportError as exc:
        raise SchemaExtraNotInstalled(
            "schema generation requires the [schema] extra"
        ) from exc
    return pd


def _sanitize_for_json(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_for_json(item) for item in obj]
    if isinstance(obj, float):
        if math.isinf(obj) or math.isnan(obj):
            return None
        return obj
    # numpy scalars (e.g. int32 from pandas StataReader.value_labels()) carry
    # an `.item()` method that unboxes to a native Python scalar — json.dump
    # can't serialize numpy ints/floats directly.
    if hasattr(obj, "item") and not isinstance(obj, (str, bytes, bool, int)):
        try:
            return obj.item()
        except (AttributeError, ValueError):
            pass
    return obj


def find_project_root(start_dir: Path | None = None) -> Path:
    """Walk up looking for metadata.json. Raises FileNotFoundError if none."""
    current = (start_dir or Path.cwd()).resolve()
    while True:
        if (current / "metadata.json").exists():
            return current
        parent = current.parent
        if parent == current:
            raise FileNotFoundError(
                "Could not find metadata.json in any parent directory. "
                "Are you inside a mintd project?"
            )
        current = parent


def extract_stata_metadata(file_path: Path) -> dict[str, dict[str, Any]]:
    """Return {column: {label, categories?}} from a .dta via pandas' StataReader."""
    pd = _lazy_pandas()
    if not file_path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")

    metadata: dict[str, dict[str, Any]] = {}
    with pd.io.stata.StataReader(file_path) as reader:
        variable_labels = reader.variable_labels()
        value_labels = reader.value_labels()

    for col in variable_labels.keys():
        var_label = variable_labels.get(col)
        col_meta: dict[str, Any] = {"label": var_label if var_label else None}
        if col in value_labels:
            col_meta["categories"] = [
                {"value": k, "label": v} for k, v in value_labels[col].items()
            ]
        metadata[col] = col_meta
    return metadata


def _read_dataframe(file_path: Path) -> Any:
    pd = _lazy_pandas()
    ext = file_path.suffix.lower()
    if ext == ".csv":
        df, text = pd.read_csv(file_path), pd.read_csv(file_path, dtype=str)
        for col in df.columns:  # the file holds 09001: its schema says string
            if text[col].str.match(TEXT_SHAPED, na=False).any():
                df[col] = text[col]
        return df
    if ext == ".dta":
        return pd.read_stata(file_path, convert_categoricals=False)
    if ext == ".json":
        return pd.read_json(file_path)
    if ext == ".parquet":
        # pandas dispatches to pyarrow by default; the [schema] extra pins it.
        return pd.read_parquet(file_path)
    raise ValueError(f"Unsupported file format: {ext}")


def _pandas_dtype_to_frictionless(dtype: str) -> str:
    dtype = str(dtype).lower()
    if dtype.startswith("int"):
        return "integer"
    if dtype.startswith("float"):
        return "number"
    if dtype == "object" or dtype.startswith("str"):
        return "string"
    if dtype.startswith("bool"):
        return "boolean"
    if dtype.startswith("datetime"):
        return "datetime"
    if "date" in dtype:
        return "date"
    if dtype == "category":
        return "string"
    return "string"


def _infer_field_type(series: Any) -> str:
    pd = _lazy_pandas()
    dtype = str(series.dtype).lower()
    if dtype not in ("object", "str", "string"):
        return _pandas_dtype_to_frictionless(dtype)
    non_null = series.dropna()
    if len(non_null) == 0:
        return "string"
    sample = non_null.head(100)
    try:
        pd.to_datetime(sample, format="%Y-%m-%d", errors="raise")
        return "date"
    except (ValueError, TypeError):
        pass
    try:
        pd.to_datetime(sample, format="ISO8601", errors="raise")
        return "datetime"
    except (ValueError, TypeError):
        pass
    return "string"


def infer_table_schema(
    file_path: Path,
    stata_metadata: dict[str, dict[str, Any]] | None = None,
    _dataframe: Any = None,
) -> dict[str, Any]:
    if not file_path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")
    ext = file_path.suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError(f"Unsupported file format: {ext}")
    if ext == ".dta" and stata_metadata is None:
        stata_metadata = extract_stata_metadata(file_path)
    df = _dataframe if _dataframe is not None else _read_dataframe(file_path)

    fields: list[dict[str, Any]] = []
    for col in df.columns:
        field: dict[str, Any] = {"name": col, "type": _infer_field_type(df[col])}
        if stata_metadata and col in stata_metadata:
            col_meta = stata_metadata[col]
            if col_meta.get("label"):
                field["title"] = col_meta["label"]
            if "categories" in col_meta:
                field["categories"] = col_meta["categories"]
        fields.append(field)

    return {
        "$schema": FRICTIONLESS_SCHEMA_URL,
        "fields": fields,
        "missingValues": DEFAULT_MISSING_VALUES,
    }


class ColumnNamesLookLikeData(ValueError):
    """A file's column names look like a row of its data."""


def _as_header(value: Any) -> str:
    """A value as the scaffold's ingest names a column: lowercase, ``_`` for spaces and ``-``."""
    return str(value).strip().lower().replace(" ", "_").replace("-", "_")


def _refuse_data_as_column_names(file_path: Path, df: Any, allow_numeric: bool) -> None:
    """Raise if a column name has a digit and no letter (01234, 2024-01-02),
    unless ``allow_numeric``, or equals its own column's first value as a
    header: the file was read without its header row, and the committed output
    would carry its first row. The message gives positions, never names. The
    scaffold's Python and R generators apply the same rule."""
    names = [str(c).strip() for c in df.columns]
    numeric = [i for i, n in enumerate(names, 1) if any(map(str.isdigit, n)) and not any(map(str.isalpha, n))]
    repeated: list[int] = []
    if len(df):  # each name against its own column's first value only
        row = df.iloc[0]
        repeated = [i for i, (n, v, ok) in enumerate(zip(names, row, row.notna(), strict=True), 1) if ok and _as_header(n) == _as_header(v)]
    problems: list[str] = []
    if numeric and not allow_numeric:
        problems.append(
            f"columns {', '.join(map(str, numeric))} have numeric names, as a file without a header row would: "
            "add a header row, rename them (2019 to y2019), or pass --allow-numeric-column-names "
            "(in dvc.yaml's schema cmd) if they are real names"
        )
    if repeated:
        problems.append(
            f"columns {', '.join(map(str, repeated))} match their own first-row value, as a file without "
            "a header row would: add a header row or rename them"
        )
    if problems:
        raise ColumnNamesLookLikeData("\n".join(f"{file_path.name}: {p}" for p in problems))


def generate_schema_file(
    data_dir: Path,
    output_path: Path,
    recursive: bool = True,
    allow_numeric_column_names: bool = False,
) -> None:
    """Walk ``data_dir`` for supported files; write one combined JSON.

    The output is committed to git and read by the lab catalog, so it records
    column names, types, Stata variable labels (``title``) and value labels
    (``categories``), never row counts or values.

    Raises:
        SchemaExtraNotInstalled: pandas (and/or pyarrow for parquet) missing.
        FileNotFoundError: no supported data files in ``data_dir``.
        RuntimeError: all candidate files failed to process.
        ColumnNamesLookLikeData: a file's column names look like data.
    """
    _lazy_pandas()  # fail fast before scanning the directory

    data_files: list[Path] = []
    for ext in SUPPORTED_EXTENSIONS:
        pattern = f"**/*{ext}" if recursive else f"*{ext}"
        data_files.extend(data_dir.glob(pattern))
    # By the relative path's characters, so the committed output lists files in
    # the same order on every OS.
    data_files = sorted(data_files, key=lambda p: rel(data_dir, p))

    if not data_files:
        raise FileNotFoundError(
            f"No supported data files found in {data_dir}. "
            f"Supported formats: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
        )

    files_schemas: list[dict[str, Any]] = []
    failures: list[tuple[str, str]] = []
    for data_file in data_files:
        try:
            df = _read_dataframe(data_file)
            schema = infer_table_schema(data_file, _dataframe=df)
        except Exception as e:
            failures.append((data_file.name, str(e)))
            continue
        # Outside the try: an unreadable file is skipped, but one whose names
        # look like data stops the run.
        _refuse_data_as_column_names(data_file, df, allow_numeric_column_names)
        files_schemas.append({
            "filename": data_file.name,
            "path": rel(data_dir, data_file),
            "columns": len(df.columns),
            "schema": schema,
        })

    if not files_schemas:
        joined = "; ".join(f"{n}: {e}" for n, e in failures)
        raise RuntimeError(
            f"All {len(data_files)} data files in {data_dir} failed to process. "
            f"Details: {joined}"
        )

    combined = _sanitize_for_json({
        "generator": "mintd",
        "schema_standard": "frictionless-table-schema",
        "files": files_schemas,
    })

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w") as f:
        json.dump(combined, f, indent=2)


# ---------------------------------------------------------------------------
# Reading published schema files back into typed tables. The inverse of
# `generate_schema_file()` — a stable public surface for consumers (e.g.
# mint-registry's catalog generator) so the writer and reader of the format
# share one definition instead of drifting.
# ---------------------------------------------------------------------------


class Field(TypedDict):
    name: str
    type: str
    description: str
    required: bool


class Table(TypedDict):
    filename: str
    observations: int | None
    columns: int
    fields: list[Field]


def _fields_from_frictionless(schema: dict[str, Any]) -> list[Field]:
    return [
        {
            "name": f.get("name", ""),
            "type": f.get("type", ""),
            "description": f.get("description") or f.get("title", ""),
            "required": bool((f.get("constraints") or {}).get("required")),
        }
        for f in (schema.get("fields") or [])
    ]


def _fields_from_jsonschema(doc: dict[str, Any]) -> list[Field]:
    required = set(doc.get("required", []))
    fields: list[Field] = []
    for name, spec in doc["properties"].items():
        spec = spec if isinstance(spec, dict) else {}
        type_ = spec.get("type", "")
        if isinstance(type_, list):
            type_ = "/".join(type_)
        fields.append(
            {
                "name": name,
                "type": type_,
                "description": spec.get("description", ""),
                "required": name in required,
            }
        )
    return fields


def parse_published_schema(raw: bytes) -> list[Table]:
    """Parse a published schema file into a list of tables.

    The inverse of `generate_schema_file()`. Handles all three shapes a
    published `schema.json` may take:

    - mintd wrapper: ``{generator, schema_standard, files: [{filename,
      columns, schema: {fields: [...]}}]}`` — one table per file (older files
      also carry ``observations``, which is still read).
    - bare frictionless table schema: ``{fields: [...]}`` — a single table.
    - JSON Schema: ``{properties: {...}, required: [...]}`` — a single table.

    Raises:
        ValueError: ``raw`` is not a JSON object.

    A valid JSON object that matches none of the three shapes yields ``[]``.
    """
    try:
        doc = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ValueError(f"schema is not valid JSON: {e}") from e
    if not isinstance(doc, dict):
        raise ValueError(f"schema must be a JSON object, got {type(doc).__name__}")

    if isinstance(doc.get("files"), list):  # mintd wrapper
        tables: list[Table] = []
        for file_obj in doc["files"]:
            if not isinstance(file_obj, dict):
                continue
            fields = _fields_from_frictionless(file_obj.get("schema") or {})
            if not fields:
                continue
            tables.append(
                {
                    "filename": file_obj.get("filename") or file_obj.get("path") or "",
                    "observations": file_obj.get("observations"),
                    "columns": file_obj.get("columns") or len(fields),
                    "fields": fields,
                }
            )
        return tables

    if isinstance(doc.get("fields"), list):  # bare frictionless table schema
        fields = _fields_from_frictionless(doc)
        if not fields:
            return []
        return [{"filename": "", "observations": None, "columns": len(fields), "fields": fields}]

    if isinstance(doc.get("properties"), dict):  # JSON Schema
        fields = _fields_from_jsonschema(doc)
        if not fields:
            return []
        return [{"filename": "", "observations": None, "columns": len(fields), "fields": fields}]

    return []
