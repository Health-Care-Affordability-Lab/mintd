"""No function in `src/mintd` grows more complex, and a new one stays at 15 or under.

`complexity_ratchet.txt` lists each function over `LIMIT` by `<module>::<qualified name>`, with ruff's C901 count. A
rise fails, as does a new function over `LIMIT`, even with `# noqa: C901` (mutation: one at 17 with it -> red); a fall
warns until its line is lowered or dropped. Raising a line needs the maintainers (CODEOWNERS) and a reason in the PR.
"""

import ast
import json
import re
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RATCHET = Path(__file__).with_name("complexity_ratchet.txt")
LIMIT = 15
DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def over_limit() -> dict[str, int]:
    out = subprocess.run([sys.executable, "-m", "ruff", "check", "src/mintd", "--isolated", "--ignore-noqa", "--select",
                          "C901", "--config", f"lint.mccabe.max-complexity = {LIMIT}", "--output-format", "json",
                          "--exit-zero"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    found: dict[str, int] = {}
    for row in json.loads(out):
        module, line = Path(row["filename"]).as_posix().split("/src/mintd/", 1)[1], row["location"]["row"]
        tree = ast.parse((ROOT / "src" / "mintd" / module).read_text(encoding="utf-8"))
        # The qualified name: each def and class whose lines span the function's, outermost first.
        spans = sorted((n.lineno, n.name) for n in ast.walk(tree)
                       if isinstance(n, DEFS) and n.lineno <= line <= (n.end_lineno or 0))
        found[f"{module}::{'.'.join(n for _, n in spans)}"] = int(re.search(r"\((\d+) > ", row["message"]).group(1))
    return found


def _check(now: dict[str, int], kept: dict[str, int]) -> None:
    worse = [f"  {k}: {kept.get(k, 'new')} -> {n}" for k, n in sorted(now.items()) if n > kept.get(k, LIMIT)]
    assert not worse, "\n".join([f"more complex than tests/{RATCHET.name} allows (unlisted: up to {LIMIT}):", *worse,
                                 "split it, or raise its line and say why in the PR (the maintainers own the list)"])
    if lower := [f"{k} -> {now.get(k) or 'drop the line'}" for k, n in sorted(kept.items()) if now.get(k, 0) < n]:
        warnings.warn(f"lock the gain in tests/{RATCHET.name}: " + ", ".join(lower), stacklevel=2)


def test_no_function_grows_more_complex() -> None:
    lines = [ln.split() for ln in RATCHET.read_text(encoding="utf-8").splitlines() if ln and not ln.startswith("#")]
    now, kept = over_limit(), {key: int(n) for key, n in lines}
    assert now or not kept, "ruff found no function over the limit though the list names some: did it run on src/mintd?"
    _check(now, kept)


def test_a_rise_and_a_new_function_fail_and_a_fall_warns() -> None:
    """Mutations, each -> red: skip listed functions; judge an unlisted one against no limit; drop the warning."""
    with pytest.raises(AssertionError, match=re.escape("a.py::f: 20 -> 21")):
        _check({"a.py::f": 21}, {"a.py::f": 20})
    with pytest.raises(AssertionError, match=re.escape("b.py::g: new -> 16")):
        _check({"b.py::g": 16}, {})
    with pytest.warns(UserWarning, match=re.escape("a.py::f -> drop the line")):
        _check({}, {"a.py::f": 20})
