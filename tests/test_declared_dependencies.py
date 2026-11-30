"""Every third-party module mintd imports is declared in pyproject.toml, so no install has it only because another
package happens to bring it along."""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from importlib.metadata import packages_distributions
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _distribution(requirement: str) -> str:
    """A requirement's distribution name, normalized as PEP 503 does (`ruamel.yaml` and `ruamel-yaml` are one)."""
    name = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", requirement)
    assert name, requirement
    return re.sub(r"[-_.]+", "-", name[0]).lower()


def _imported(tree: ast.AST) -> set[str]:
    """The top-level modules `tree` imports: absolute imports, and the string targets of `importlib.import_module`
    and `__import__`."""
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.add(node.module)
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
            if called in {"import_module", "__import__"} and isinstance(node.args[0].value, str):
                modules.add(node.args[0].value)
    return {module.split(".")[0] for module in modules} - {""}


def test_every_third_party_module_mintd_imports_is_declared() -> None:
    """Each module src/mintd imports, outside the standard library and mintd, belongs to a distribution that
    pyproject.toml declares as a dependency or in a user extra. The dev extra doesn't count: a user's install
    doesn't have it.
    Mutations: drop configobj from pyproject.toml; import flask (dev only) or an uninstalled module in src -> red."""
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    extras = [req for group, reqs in project["optional-dependencies"].items() if group != "dev" for req in reqs]
    declared = {_distribution(req) for req in [*project["dependencies"], *extras]}
    owners = packages_distributions()
    undeclared = []
    for path in sorted((REPO / "src" / "mintd").rglob("*.py")):
        modules = _imported(ast.parse(path.read_text(encoding="utf-8"))) - set(sys.stdlib_module_names) - {"mintd"}
        for module in sorted(modules):
            dists = {_distribution(dist) for dist in owners.get(module, [])}
            if not dists & declared:
                undeclared.append(f"{path.relative_to(REPO).as_posix()}: {module} from {sorted(dists) or 'nothing installed'}")
    assert not undeclared, undeclared
