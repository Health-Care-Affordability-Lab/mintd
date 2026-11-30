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
_IMPORT_ERRORS = {"ImportError", "ModuleNotFoundError"}


def _distribution(requirement: str) -> str:
    """A requirement's distribution name, normalized as PEP 503 does (`ruamel.yaml` and `ruamel-yaml` are one)."""
    name = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", requirement)
    assert name, requirement
    return re.sub(r"[-_.]+", "-", name[0]).lower()


def _guards(handler: ast.ExceptHandler) -> bool:
    """Whether an `except` names ImportError or ModuleNotFoundError, alone or in a tuple."""
    caught = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(isinstance(name, ast.Name) and name.id in _IMPORT_ERRORS for name in caught)


def _targets(node: ast.AST) -> list[str]:
    """The modules one node imports: an absolute import, or the string target of `importlib.import_module` or
    `__import__`, given first or as `name=`."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        return [node.module] if node.level == 0 and node.module else []
    if isinstance(node, ast.Call):
        called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
        target = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "name"), None)
        if (called in {"import_module", "__import__"}
                and isinstance(target, ast.Constant) and isinstance(target.value, str)):
            return [target.value]
    return []


def _imports(tree: ast.AST) -> dict[str, bool]:
    """Each top-level module `tree` imports, and whether every import of it sits in the body of a `try` whose
    `except` names ImportError. Only the top-level name is kept, so a namespace package hides its siblings: `ruamel`
    maps to ruamel.yaml, and an undeclared ruamel.* distribution would pass as that one."""
    found: dict[str, bool] = {}

    def visit(node: ast.AST, guarded: bool) -> None:
        child: ast.AST
        for module in _targets(node):
            if top := module.split(".")[0]:
                found[top] = found.get(top, True) and guarded
        if isinstance(node, ast.Try):
            for child in node.body:
                visit(child, guarded or any(_guards(handler) for handler in node.handlers))
            for child in [*node.handlers, *node.orelse, *node.finalbody]:
                visit(child, guarded)
        else:
            for child in ast.iter_child_nodes(node):
                visit(child, guarded)

    visit(tree, False)
    return found


def test_every_third_party_module_mintd_imports_is_declared() -> None:
    """Each module src/mintd imports, outside the standard library and mintd, belongs to a distribution that
    pyproject.toml declares as a dependency. One from a user extra passes only under a `try` whose `except` names
    ImportError, or, for the schema extra, in schema_ops.py, since a default install doesn't have it. The dev extra
    never counts: a user's install doesn't have it.
    Mutations: drop configobj from pyproject.toml; in src, import flask (dev only), an uninstalled module,
    `importlib.import_module(name="moto")`, or pandas outside schema_ops.py without the guard -> red."""
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    core = {_distribution(req) for req in project["dependencies"]}
    extras = {
        group: {_distribution(req) for req in reqs}
        for group, reqs in project["optional-dependencies"].items() if group != "dev"
    }
    owners = packages_distributions()
    wrong = []
    for path in sorted((REPO / "src" / "mintd").rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        for module, guarded in sorted(_imports(ast.parse(path.read_text(encoding="utf-8"))).items()):
            if module in sys.stdlib_module_names or module == "mintd":
                continue
            dists = {_distribution(dist) for dist in owners.get(module, [])}
            in_extra = {group for group, declared in extras.items() if dists & declared}
            if dists & core or (in_extra and (guarded or (path.name == "schema_ops.py" and "schema" in in_extra))):
                continue
            why = f"only in the {', '.join(sorted(in_extra))} extra, unguarded" if in_extra else "not declared"
            wrong.append(f"{rel}: {module} from {sorted(dists) or 'nothing installed'}: {why}")
    assert not wrong, wrong
