"""Substrate rules for the test suite itself (unit 1, S0).

These are ratchets, not correctness tests. Each pins a property of *how this
suite is written* against a checked-in literal, so the only way to move is to
edit the literal — which shows up in review — and the only cheap direction is
down. Rules 1 and 4 of the four substrate rules.
"""

from __future__ import annotations

import ast
import collections
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = REPO_ROOT / "tests"


# ---------------------------------------------------------------------------
# Rule 1 — doubles stand in only for process/network boundaries
# ---------------------------------------------------------------------------

# Composition-root seams: patching where the app wires its collaborators is how
# a test injects a fake at all, so these are permitted by construction.
_COMPOSITION_ROOT_PREFIX = "mintd.cli._resolve_"
_COMPOSITION_ROOT_EXACT = "mintd.cli._build_reporter"

# Process / network boundaries: the only things a double may stand in for.
_BOUNDARY_SUFFIXES = (
    "subprocess.run",
    "run_streaming",
    "os.replace",
    "time.sleep",
    "_create_s3_client",
    "SubprocessDvcOps",
    "SubprocessInitOps",
    "GitCatalogClient",
    "importlib.metadata.version",
)

# BANNED: internal mintd functions and module attributes stubbed out
# wholesale (``_s3.boto3`` is the one attribute). 130 sites / 28
# targets at 70a7a9e; 123 / 27 once `mintd publish` and its tests went. Shrink-only. The running totals for the
# WHOLE census (banned + permitted) live in
# ``test_the_checked_in_literal_matches_a_fresh_scan``, not here — a count
# repeated in a comment is a count that rots, which is this file's own thesis.
BANNED_TARGETS: dict[str, int] = {
    "mintd._config.Config.load": 1,
    "mintd._fast_sync_ops._check_dvc": 16,
    "mintd._s3.boto3": 1,
    "mintd.check.ProducerView.try_at": 1,
    "mintd.check.check_project": 6,
    "mintd.cli.Config.load": 10,
    "mintd.cli.bump_import": 6,
    "mintd.cli.check_project": 7,
    "mintd.cli.clone_and_pull_product": 9,
    "mintd.cli.config_ops.render_validation": 1,
    "mintd.cli.config_ops.validate_config": 2,
    "mintd.cli.data_pull": 5,
    "mintd.cli.enclave_bump": 6,
    "mintd.cli.enclave_package": 9,
    "mintd.cli.enclave_pull": 7,
    "mintd.cli.enclave_verify": 4,
    "mintd.cli.import_product": 2,
    "mintd.data.ProducerView.at": 1,
    "mintd.data.ProducerView.at_head": 1,
    "mintd.data.check_project": 2,
    "mintd.data.data_pull": 2,
    "mintd.data_ops.discover_all_outs": 14,
    "mintd.data_ops.partition_pipeline_outs": 6,
    "mintd.enclave.ProducerView.at_head": 1,
    "mintd.enclave.check_project": 1,
    "mintd.init._prompt_classification": 1,
    "mintd.init.render_scaffold": 1,
}

# PERMITTED: the other half of the same census — composition root (33 sites /
# 8 targets) plus process/network boundary (32 sites / 12 targets). Pinned so
# the classifier above cannot be widened to launder a banned target.
# `_resolve_dvc_ops` 4 → 5 at position 9: the `data import --timeout` test
# captures the config the factory receives, at the already-permitted site.
# `_resolve_fast_sync_ops` 6 → 7 at issue18: ONE new site, the parametrized
# `test_data_pull_and_clone_exit_2_when_boto3_is_missing`, which pins the
# resolver to None to reach the exit-2 gate that replaced `data_pull`'s
# degraded branch. A reviewed literal edit: the composition root is where a
# `None` resolver can be injected at all, and `BANNED_TARGETS` does not move.
# `_atomic.os.replace` 0 → 1: a Ctrl-C landing just after the push's pin repair
# wrote a pointer can only be injected at the write itself.
# Retiring `mintd publish` took its tests' sites with it: `_atomic.os.replace`
# 2 → 1, `_push_verify._create_s3_client` 14 → 3, `SubprocessDvcOps` 2 → 1,
# `_resolve_catalog_client` 6 → 5, `_resolve_git_ops` 9 → 8.
# `GitCatalogClient` 2 → 3: the README produce-flow journey runs `registry
# register` through the real CLI with real dvc and git, and `gh` can only be
# faked at the catalog client's constructor, as the `journey` fixture does.
# `_fast_sync_ops._create_s3_client` 5 → 6: a pull with a pointer whose hash
# names a file outside the cache needs a bucket to fail its manifest fetch
# against, the boundary every other fast-sync pull test fakes too.
# `check._create_s3_client` 0 → 1: `check --remote` asks S3 through its own
# client, and one fixture (`tests/test_check_remote_and_staged.py`, `s3`) hands
# in the moto client, or a wrapper that rewrites or refuses HEAD, at that seam.
# `_fast_sync_ops._create_s3_client` and `_producer_git_ops.subprocess.run` gain
# a site each: tests/test_github_access.py's two tests of GitHub access together
# with a pointer hash dvc never writes pull against moto, and serve a producer's
# files as `git archive` would, at the boundaries every other such test fakes.
# `SubprocessDvcOps` 1 → 2: tests/test_cli.py pastes each command a plain import hints at, `clone --all`
# included, and clone's handler builds its own dvc ops, so the fake stands in at that constructor.
# The seam fault matrix (tests/test_seam_fault_matrix.py) adds eleven sites. Its `seams` fixture has seven:
# `_resolve_catalog_client` 5 → 6, `_resolve_dvc_ops` 5 → 6 and `SubprocessDvcOps` 2 → 3 hand every verb the
# in-memory catalog and the dvc fake; the three `_create_s3_client` (fast-sync 7 → 8, push 3 → 4, check 1 → 2)
# hand them the moto client its faults are served on; `_s3.time.sleep` 9 → 10 skips the wait between retries.
# One helper has `_producer_git_ops.subprocess.run` 8 → 9, the git that fails as real git does. Another helper
# and one test have `_subprocess.run_streaming` 0 → 2, a new boundary suffix: it is the one call that starts a
# streamed child process, here the `git clone` that fails and the one whose cap is read. That test also has
# `_registry_git_ops.subprocess.run` 3 → 4, to read the timeout each catalog call got.
PERMITTED_TARGETS: dict[str, int] = {
    "mintd.cli._build_reporter": 1,
    "mintd.cli._resolve_cache_ops": 2,
    "mintd.cli._resolve_catalog_client": 6,
    "mintd.cli._resolve_dvc_ops": 6,
    "mintd.cli._resolve_fast_sync_ops": 7,
    "mintd.cli._resolve_git_ops": 8,
    "mintd.cli._resolve_s3_listing_ops": 1,
    "mintd._atomic.os.replace": 1,
    "mintd._aws_credentials.os.replace": 1,
    "mintd._fast_sync_ops._create_s3_client": 8,
    "mintd._push_verify._create_s3_client": 4,
    "mintd._init_ops.subprocess.run": 1,
    "mintd._fast_sync_ops.subprocess.run": 1,
    # The retry sleep and the boto3 guard live in mintd._s3: same sites, same totals.
    "mintd._s3.time.sleep": 10,
    "mintd._producer_git_ops.subprocess.run": 9,
    "mintd._registry_git_ops.subprocess.run": 4,
    "mintd._share_ops._create_s3_client": 2,
    "mintd._subprocess.run_streaming": 2,
    "mintd.check._create_s3_client": 2,
    "mintd._templates._render.importlib.metadata.version": 1,
    "mintd.cli.GitCatalogClient": 3,
    "mintd.cli.SubprocessDvcOps": 3,
    "mintd.init.SubprocessInitOps": 1,
    "mintd.producer.os.replace": 1,
}


_DOUBLE_INJECTORS = frozenset({"setattr", "patch"})


def _scan_double_targets() -> dict[str, int]:
    """Every string-form double injected at a ``mintd.`` target under
    ``tests/``, by target.

    Matches the *callee name* — ``setattr`` or ``patch`` — with a string first
    argument, regardless of receiver. Both mechanisms this suite actually uses
    count: ``monkeypatch.setattr(...)``, the
    ``with monkeypatch.context() as crashing: crashing.setattr(...)`` form, and
    ``unittest.mock.patch(...)`` whether imported bare or as ``mock.patch``.

    Neither half is optional. Restricting the receiver to ``monkeypatch``
    silently drops ``tests/test_pre_units_journey.py:286``; dropping ``patch``
    silently drops 29 sites, 16 of them banned-class, and leaves the ratchet
    evadable by a one-word change of mechanism.
    """
    counts: collections.Counter[str] = collections.Counter()
    for path in sorted(TESTS_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # SCOPE HOLE CLOSED (1b): the match was by callee NAME, so
        # ``from unittest.mock import patch as _p`` renamed its way straight
        # past this ratchet. Bind aliases per module and count them too. No
        # test aliases either injector today (measured: zero), so this closes
        # the evasion without moving a literal — the point is that it stays
        # closed when someone tries it.
        injectors = set(_DOUBLE_INJECTORS)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                injectors.update(
                    alias.asname
                    for alias in node.names
                    if alias.asname and alias.name in _DOUBLE_INJECTORS
                )
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name):
                callee = func.id
            elif isinstance(func, ast.Attribute):
                callee = func.attr
            else:
                continue
            if callee not in injectors:
                continue
            if not node.args:
                continue
            first = node.args[0]
            if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                continue
            if first.value.startswith("mintd."):
                counts[first.value] += 1
    return dict(counts)


def _is_permitted(target: str) -> bool:
    if target.startswith(_COMPOSITION_ROOT_PREFIX) or target == _COMPOSITION_ROOT_EXACT:
        return True
    return target.endswith(_BOUNDARY_SUFFIXES)


def test_internal_monkeypatch_sites_do_not_grow() -> None:
    """Rule 1: a double stands in only for a process/network boundary or a
    composition root. Every other ``monkeypatch.setattr("mintd.…")`` is a
    grandfathered internal stub, pinned here by set equality so the set can
    only shrink.

    Both string-form mechanisms count. ``monkeypatch.setattr`` supplies 107
    of the 123 banned sites and ``unittest.mock.patch`` the other 16
    (``_fast_sync_ops._check_dvc`` 15, ``_s3.boto3`` 1); ``patch``
    is house style in ``test_fast_sync.py`` / ``test_config.py``, so
    scanning only ``setattr`` would leave the ratchet evadable by a one-word
    change of mechanism.

    SCOPE HOLE, stated deliberately — an unstated hole is rule 4's own failure
    mode. This is a **string-form** scan. The object forms
    ``monkeypatch.setattr(obj, "attr", …)`` and ``patch.object(mod, "attr")``
    are invisible to it — 55 such ``setattr`` sites exist (``test_dvc_ops.py``
    14, ``test_cli.py`` 11, ``test_init.py`` 10, ``test_atomic.py`` 8,
    ``test_cache_ops.py`` 4, +8 elsewhere). The match is also by callee *name*,
    so ``from unittest.mock import patch as _p`` would evade it; no test in
    this suite aliases either injector today.

    Mutation that must redden this: add any
    ``monkeypatch.setattr("mintd.cli.data_pull", …)`` to any test file.
    """
    banned = {t: c for t, c in _scan_double_targets().items() if not _is_permitted(t)}

    moved = {
        t: (BANNED_TARGETS.get(t, 0), banned.get(t, 0))
        for t in set(banned) | set(BANNED_TARGETS)
        if BANNED_TARGETS.get(t) != banned.get(t)
    }
    assert banned == BANNED_TARGETS, (
        "internal monkeypatch census moved; the literal may only shrink. "
        f"target -> (pinned, scanned): {dict(sorted(moved.items()))}"
    )
    assert sum(banned.values()) == 123


def test_no_composition_root_wrapper_is_patched_wholesale() -> None:
    """``cli._resolve_clients`` is gone (DECIDED 2026-08-18, user).

    It bundled two collaborators behind one name, so a test that wanted a fake
    catalog got a fake DvcOps for free and vice versa. Its three handlers now
    name the two factories directly.

    What made the four patch sites safe to drop is the **handler set**, not —
    as an earlier draft of this docstring claimed — that each already patched
    both factories beside it. Two of the four did not: ``test_data_push.py:30``
    patched ``_resolve_dvc_ops`` but never ``_resolve_catalog_client``, and
    ``test_cli.py:3338`` patched ``_resolve_catalog_client`` but never
    ``_resolve_dvc_ops``. They are safe because ``_handle_data_push``
    (``cli.py:926``) and ``_handle_data_verify`` (``:1344``) resolve dvc ops
    (push also git ops, for its pointer check) but never the catalog client,
    and ``_handle_check`` (``:753``) resolves only the catalog client — so
    neither module ever reaches the factory it left unpatched. Stated wrongly,
    that precondition reads as a general licence to drop a wrapper patch on a
    handler that really does resolve both.

    Pairs with rule 1's ratchet. Rule 1 permits any ``mintd.cli._resolve_*``
    target by prefix, so this deletion could have been made to *look* free by
    relabelling it into the other bucket; instead the name is gone from
    production, from both literals, and from every patch site — a real shrink,
    -4 sites / -1 target off a census of 193 / 47. ``BANNED_TARGETS`` stayed at
    130 / 28 and must not move here. The running totals live in
    ``test_the_checked_in_literal_matches_a_fresh_scan``, not here, so an
    unrelated permitted patch added in the same slice cannot masquerade as
    this deletion failing.

    Mutation that must redden this: reintroduce ``_resolve_clients`` in
    ``src/mintd/cli.py``, or patch that name from any test.
    """
    assert "_resolve_clients" not in (
        REPO_ROOT / "src" / "mintd" / "cli.py"
    ).read_text(encoding="utf-8")

    assert "mintd.cli._resolve_clients" not in _scan_double_targets()

    assert "mintd.cli._resolve_clients" not in PERMITTED_TARGETS
    assert "mintd.cli._resolve_clients" not in BANNED_TARGETS
    assert sum(BANNED_TARGETS.values()) == 123
    assert len(BANNED_TARGETS) == 27


def test_the_checked_in_literal_matches_a_fresh_scan() -> None:
    """The literals above are the *whole* census, every site of every target,
    not a hand-copied excerpt, and the scanner is re-run here to prove it.

    This is the guard that ``test_internal_monkeypatch_sites_do_not_grow``
    cannot be: narrowing the matcher (e.g. requiring the receiver to be
    ``monkeypatch``) drops a *permitted* site, leaves the banned bucket
    untouched, and so passes rule 1 while quietly changing what rule 1
    measures. A hand-copied seed is why 96 / 110 / 115 / 140 / 158 / 163 / 164
    all appear in this document set for the same quantity.

    Mutation that must redden this: restrict ``_scan_double_targets`` to
    ``monkeypatch``-receiver calls, or drop ``patch``: either changes a target's
    count, and the comparison below names it.
    """
    assert set(BANNED_TARGETS) & set(PERMITTED_TARGETS) == set()

    scanned = _scan_double_targets()

    assert scanned == BANNED_TARGETS | PERMITTED_TARGETS
    assert all(_is_permitted(t) for t in PERMITTED_TARGETS)


# ---------------------------------------------------------------------------
# Rule 4 — ratchet, don't exempt
# ---------------------------------------------------------------------------

#: module → the env vars that gate any test in it. Was a flat set of module
#: names matched by grepping for one hardcoded variable; see the docstring.
ENV_GATED_MODULES: dict[str, list[str]] = {
    "test_enclave_pull_integration.py": ["MINTD_RUN_INTEGRATION"],
    "test_producer_integration.py": ["MINTD_RUN_INTEGRATION"],
    "test_scaffold_contract.py": ["MINTD_NETWORK_TESTS"],
}


def _reads_environ(node: ast.AST) -> bool:
    """Is this expression an environment read, as opposed to any old ``.get``?

    Receiver-checked on purpose. A bare ``<anything>.get("str")`` match would
    make ``@pytest.mark.skipif(sys.platform == "win32", reason=REASONS.get("win"))``
    register ``win`` as a gating variable and redden this ratchet on an
    unrelated edit — a ratchet that fires on innocent code is one people delete.
    """
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        recv, attr = node.func.value, node.func.attr
        if attr == "getenv" and isinstance(recv, ast.Name) and recv.id == "os":
            return True
        if attr == "get":
            if isinstance(recv, ast.Attribute) and recv.attr == "environ":
                return True
            if isinstance(recv, ast.Name) and recv.id == "environ":
                return True
    if isinstance(node, ast.Subscript):
        recv = node.value
        if isinstance(recv, ast.Attribute) and recv.attr == "environ":
            return True
        if isinstance(recv, ast.Name) and recv.id == "environ":
            return True
    return False


def _env_vars_read(node: ast.AST) -> set[str]:
    """Env var names read anywhere under ``node``."""
    found: set[str] = set()
    for sub in ast.walk(node):
        if not _reads_environ(sub):
            continue
        arg = sub.args[0] if isinstance(sub, ast.Call) and sub.args else (
            sub.slice if isinstance(sub, ast.Subscript) else None
        )
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            found.add(arg.value)
    return found


def _contains_skip_call(node: ast.AST) -> bool:
    return any(
        isinstance(sub, ast.Call)
        and isinstance(sub.func, ast.Attribute)
        and sub.func.attr == "skip"
        for sub in ast.walk(node)
    )


def _scan_env_gated() -> dict[str, list[str]]:
    """Every module with an env-var-driven skip, by MECHANISM not by name.

    Three shapes, and the third is the one the first version of this scan
    missed. It ran ``_env_vars_read`` over the ``pytest.skip(...)`` call node,
    whose subtree holds only the message and ``allow_module_level`` — the env
    read lives in the SIBLING ``if`` test:

        if os.environ.get("MINTD_SLOW_TESTS") != "1":
            pytest.skip("set MINTD_SLOW_TESTS=1", allow_module_level=True)

    So that branch was inert: it could only fire for
    ``pytest.skip(reason=os.environ.get("WHY"))``, which is never a gate.
    Measured against an injected fourth module, **3 of 4 idioms evaded** — the
    body-level ``if``/skip, the module-level ``allow_module_level`` form, and
    the ``os.environ["X"]`` subscript variant. Only the decorator reddened.
    The repo already carries 11 ``if <cond>: pytest.skip(...)`` sites, each one
    condition-edit away from an invisible gate.
    """
    gated: dict[str, list[str]] = {}
    for path in sorted(TESTS_DIR.rglob("*.py")):
        if path.name == Path(__file__).name:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found: set[str] = set()
        for node in ast.walk(tree):
            # 1. `@pytest.mark.skipif(...)`, on a function or a class.
            for dec in getattr(node, "decorator_list", []):
                if "skipif" in ast.dump(dec):
                    found |= _env_vars_read(dec)
            # 2. `if <env read>: pytest.skip(...)` — the whole If, so the test
            #    expression is in scope, not just the call.
            if isinstance(node, ast.If) and _contains_skip_call(node):
                found |= _env_vars_read(node.test)
        # 3. Module-level `pytestmark = pytest.mark.skipif(...)`.
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                getattr(t, "id", "") == "pytestmark" for t in node.targets
            ):
                found |= _env_vars_read(node)
        if found:
            gated[path.name] = sorted(found)
    return gated


def test_no_new_env_gated_test_modules() -> None:
    """Rule 4: a test that only runs behind an env var runs nowhere by
    default. Three modules are grandfathered; a fourth needs a reason in
    review, not a quiet decorator.

    SCOPE HOLE CLOSED (1b). This used to grep raw file text for the single
    string ``MINTD_RUN_INTEGRATION``, which made it loud in the harmless
    direction (a module merely *mentioning* the name reddened it) and blind in
    the harmful one: `tests/test_scaffold_contract.py` has gated a test on
    ``MINTD_NETWORK_TESTS`` the whole time and this ratchet could not see it.
    It now pins the MECHANISM — any env-var-driven skip — so a fourth module
    cannot escape by choosing a new variable name.

    **One correction to how the hole was filed.** The backlog says pinning
    "module-level skipif on any env var" would catch the scaffold-contract
    case. It would not: that gate is a per-FUNCTION ``@pytest.mark.skipif``
    (`test_c5_requirements_resolvable_network`), not a module-level one. The
    scan covers both, and the literal is a module → variables map rather than
    a bare set of module names, so which variable gates what is visible in the
    diff.

    Mutation that must redden this: gate any fourth module on any env var.
    """
    assert _scan_env_gated() == ENV_GATED_MODULES


PER_FILE_IGNORES = {
    "src/mintd/files/**": ["T201", "E501", "F401", "F811"],
    "tests/**": ["T201", "E501", "TID251", "TID253", "ANN001", "DTZ005", "ERA001"],
    # Seams own an ability by design. Every other entry is a module that spawns,
    # reaches S3, deletes or moves outside a seam, or today's offenders of a newer
    # rule. Deleting an entry here is the repair; adding one needs a reason.
    "src/mintd/_subprocess.py": ["TID251", "ANN001"],
    "src/mintd/_registry_git_ops.py": ["TID251"],
    "src/mintd/_atomic.py": ["TID251"],
    "src/mintd/_s3.py": ["TID251", "BLE001"],
    "src/mintd/_release_check.py": ["TID251", "BLE001"],
    "src/mintd/_init_ops.py": ["TID251"],
    "src/mintd/_fast_sync_ops.py": ["TID251", "BLE001", "S110"],
    "src/mintd/_producer_git_ops.py": ["TID251"],
    "src/mintd/_aws_credentials.py": ["TID251"],
    "src/mintd/cli.py": ["T201", "BLE001", "S110", "ANN001"],
    "src/mintd/config_ops.py": ["T201", "BLE001", "ANN001"],
    "src/mintd/data.py": ["TID251", "BLE001"],
    "src/mintd/enclave.py": ["TID251", "DTZ005", "DTZ011"],
    "src/mintd/init.py": ["TID251"],
    "src/mintd/pending_registrations.py": ["TID251"],
    "src/mintd/producer.py": ["TID251"],
    "src/mintd/_cache_ops.py": ["BLE001"],
    "src/mintd/_import_rescue_ops.py": ["BLE001"],
    "src/mintd/_push_verify.py": ["BLE001", "S112"],
    "src/mintd/_templates/_render.py": ["BLE001"],
    "src/mintd/check.py": ["BLE001"],
    "src/mintd/data_ops.py": ["BLE001"],
    "src/mintd/schema_ops.py": ["BLE001"],
    "src/mintd/model.py": ["ERA001"],
}

#: The rest of ``[tool.ruff.lint]``. Pinned because `per-file-ignores` is only
#: the most VISIBLE way to exempt code — see the docstring below.
LINT_SELECT = [
    "E", "F", "T201", "B",
    "TID251", "TID253",
    "BLE001", "S110", "S112",
    "PGH004", "RUF100",
    "C901", "PLR0912", "PLR0915",
    "DTZ005", "DTZ011",
    "S602", "S604", "S605",
    "T100", "ERA001", "ANN001",
]
LINT_IGNORE = ["E501"]
#: Complexity caps, set at today's largest function. Raising one lets every
#: function grow; lowering one is the repair.
LINT_CAPS = {"mccabe": {"max-complexity": 37}, "pylint": {"max-branches": 36, "max-statements": 183}}
#: What TID251 bans everywhere but the per-file-ignores above. Dropping a name
#: gives that ability back to every module.
BANNED_API = {
    "subprocess",
    "boto3", "botocore",
    "shutil.rmtree", "os.remove", "os.unlink", "os.rmdir", "os.removedirs", "os.truncate",
    "shutil.move", "os.rename", "os.replace", "os.renames",
    "shutil.copyfile", "shutil.copytree",
    "urllib.request", "requests", "httpx", "socket", "urllib3", "http.client",
}
BANNED_MODULE_LEVEL_IMPORTS = ["pandas", "pyarrow"]
#: ``noqa`` comments under `src/`, per-line and file-level (``# ruff: noqa``,
#: ``# flake8: noqa``). A count, not a location list: the point is
#: that adding one is a visible edit, and pinning line numbers would redden on
#: every unrelated insertion.
SRC_NOQA_COUNT = 0
#: ``# type: ignore``, inline ``# mypy:`` config such as ``ignore-errors``, and
#: ``@no_type_check`` under `src/`, the same idea for mypy.
SRC_TYPE_IGNORE_COUNT = 22


def test_ruff_per_file_ignores_shrink_only() -> None:
    """Rule 4: every lint exemption is enumerated here, so adding one is a
    visible edit. ``src/mintd/_console.py = ["T201"]`` was in this map with
    zero offenders behind it and is deleted — the ratchet's first shrink.

    SCOPE HOLE CLOSED (1b). This used to pin ``per-file-ignores`` and nothing
    else, which left three cheaper exemptions completely green — all three
    executed against the tree at S0 and confirmed to evade it:

      1. a per-line ``noqa`` comment on the offender, in ANY of the four
         spellings ruff accepts,
      2. adding ``T201`` to the global ``ignore`` list,
      3. narrowing ``select`` so the rule never fires.

    Each defeats the ratchet without touching the map it pinned. All three are
    now pinned: the whole ``[tool.ruff.lint]`` table, plus a census of ``#
    noqa`` under ``src/``. The ratchet's premise is that the cheap direction
    must be *down*; leaving three cheaper doors open made that false.

    Mutation that must redden this: add any per-file-ignore entry, add any
    code to ``ignore``, remove any code from ``select``, or add a ``noqa``
    comment anywhere under ``src/``.
    """
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lint = pyproject["tool"]["ruff"]["lint"]

    assert lint["per-file-ignores"] == PER_FILE_IGNORES
    assert lint["select"] == LINT_SELECT
    assert lint["ignore"] == LINT_IGNORE
    # Nothing else may appear in the table — a key this test does not know
    # about is an exemption mechanism it is not pinning.
    assert sorted(lint) == ["flake8-tidy-imports", "ignore", "mccabe", "per-file-ignores", "pylint", "select"]
    assert {key: lint[key] for key in LINT_CAPS} == LINT_CAPS
    tidy = lint["flake8-tidy-imports"]
    assert sorted(tidy) == ["banned-api", "banned-module-level-imports"]
    assert set(tidy["banned-api"]) == BANNED_API
    assert tidy["banned-module-level-imports"] == BANNED_MODULE_LEVEL_IMPORTS

    # Ruff accepts `#noqa`, `#  noqa`, `# NOQA` and `#NOQA` as directives — all
    # four verified rc=0 against `--select T201`. A literal `"# noqa"` count saw
    # exactly ONE spelling, so appending `print(...)  #noqa: T201` to
    # `src/mintd/_console.py` left BOTH `ruff check src` and this ratchet green.
    # `ruff format` does normalize the unspaced form, but nothing gates it: CI
    # runs only `ruff check src tests` (.github/workflows/test.yml:50, :123) and
    # there is no pre-commit config at the repo root, so a deliberate evasion
    # never passes through the formatter.
    # A file-level `# ruff: noqa: BLE001` exempts the whole file, so it counts too.
    pattern = re.compile(r"#\s*(?:(?:ruff|flake8)\s*:\s*)?noqa", re.IGNORECASE)
    noqa = sum(
        len(pattern.findall(line))
        for path in (REPO_ROOT / "src").rglob("*.py")
        for line in path.read_text(encoding="utf-8").splitlines()
    )
    assert noqa == SRC_NOQA_COUNT, (
        f"{noqa} noqa comments under src/, pinned at {SRC_NOQA_COUNT}. "
        "A noqa is a lint exemption and is the cheapest way to "
        "escape this ratchet."
    )


#: How many times each module uses each banned name. A per-file-ignore exempts a
#: module from every TID251 ban at once, so without this a module listed for one
#: boto3 import could also start spawning processes or deleting files, and one
#: listed for a single `shutil.rmtree` could add a second.
TID251_NAMES_USED: dict[str, dict[str, int]] = {
    "src/mintd/_atomic.py": {"os.replace": 1},
    "src/mintd/_aws_credentials.py": {"os.replace": 1},
    "src/mintd/_fast_sync_ops.py": {"subprocess": 1},
    "src/mintd/_init_ops.py": {"subprocess": 1},
    "src/mintd/_producer_git_ops.py": {"subprocess": 1},
    "src/mintd/_release_check.py": {"urllib.request": 1},
    "src/mintd/_registry_git_ops.py": {"subprocess": 1},
    "src/mintd/_s3.py": {"boto3": 3, "botocore": 4},
    "src/mintd/_subprocess.py": {"subprocess": 1},
    "src/mintd/data.py": {"shutil.rmtree": 2},
    # shutil.rmtree 5 -> 4: pull no longer clears an output's old copy before the move; the copy
    # goes aside first and leaves through data._remove_payload.
    "src/mintd/enclave.py": {"shutil.copytree": 1, "shutil.move": 2, "shutil.rmtree": 4},
    "src/mintd/init.py": {"shutil.rmtree": 1},
    "src/mintd/pending_registrations.py": {"os.replace": 1, "os.unlink": 1},
    "src/mintd/producer.py": {"os.replace": 1},
}


def test_each_tid251_exemption_covers_only_the_names_it_uses() -> None:
    """Mutations that must redden this: ``import subprocess`` in
    ``src/mintd/_s3.py``, which per-file-ignores exempts for boto3, or a
    second ``shutil.rmtree(p)`` in ``src/mintd/init.py``."""
    out = subprocess.run(
        [
            sys.executable, "-m", "ruff", "check", "src", "--select", "TID251", "--ignore-noqa",
            "--config", "lint.per-file-ignores = {}", "--output-format", "json", "--exit-zero",
        ],
        cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    ).stdout
    used: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    for finding in json.loads(out):
        module = Path(finding["filename"]).resolve().relative_to(REPO_ROOT).as_posix()
        used[module][re.search(r"`([^`]+)`", finding["message"]).group(1)] += 1
    assert {module: dict(sorted(names.items())) for module, names in used.items()} == TID251_NAMES_USED
    assert set(TID251_NAMES_USED) == {f for f, codes in PER_FILE_IGNORES.items() if "TID251" in codes} - {"tests/**"}


def test_lint_and_type_config_is_only_what_this_file_pins() -> None:
    """The tables pinned above are not the only way to switch a check off.
    Mutations that must redden this: ``extend-exclude = ["src/mintd/cli.py"]``
    under ``[tool.ruff]``, a ``src/mintd/ruff.toml``, a tracked ``src/`` file
    listed in ``.gitignore``, or any ``[tool.mypy]`` table."""
    tool = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]
    assert sorted(tool["ruff"]) == ["line-length", "lint"]
    # No mypy config at all, so no `[[tool.mypy.overrides]] ignore_errors = true`.
    assert "mypy" not in tool

    def run(*cmd: str) -> list[str]:
        return subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, check=True).stdout.splitlines()

    # pyproject.toml is the only ruff or mypy config, and no `.ignore` file hides
    # a file from ruff.
    configs = {"pyproject.toml", "ruff.toml", ".ruff.toml", "mypy.ini", ".mypy.ini", "setup.cfg", ".ignore"}
    assert [f for f in run("git", "ls-files") if Path(f).name in configs] == ["pyproject.toml"]
    # Ruff can skip a tracked file that .gitignore lists, so none may be listed.
    assert run("git", "ls-files", "--cached", "--ignored", "--exclude-standard", "--", "src", "tests") == []


def test_src_type_ignore_comments_shrink_only() -> None:
    """A ``# type: ignore`` silences mypy on its line, so adding one is an
    exemption like a ``noqa``. Mutation that must redden this: add one, a
    ``# mypy: ignore-errors`` or a ``@no_type_check`` anywhere under ``src/``."""
    pattern = re.compile(r"#\s*type:\s*ignore|#\s*mypy:|\bno_type_check\b")
    count = sum(
        len(pattern.findall(path.read_text(encoding="utf-8"))) for path in (REPO_ROOT / "src").rglob("*.py")
    )
    assert count == SRC_TYPE_IGNORE_COUNT, (
        f"{count} type: ignore comments under src/, pinned at {SRC_TYPE_IGNORE_COUNT}"
    )


# Calls that delete, move or write a file, per module and kind. ruff's banned-api
# sees `os.remove(p)` but not `p.unlink()`, so this scan covers the method forms,
# and each `rmtree(p)` after `from shutil import rmtree`, which banned-api reports
# only at the import. `.delete(` counts on any receiver: src/ has none today, and
# an S3-chain check would miss `obj = bucket.Object(k); obj.delete()`.
# `.replace(` is not counted: without types it can't be told from `str.replace`.
# A new site, or a site in a new module, needs this literal edited in review.
SRC_FILE_EFFECT_SITES: dict[str, dict[str, int]] = {
    "src/mintd/_archive_ops.py": {"open-for-write": 1},
    "src/mintd/_atomic.py": {"open-for-write": 1, "unlink": 1},
    "src/mintd/_aws_credentials.py": {"open-for-write": 1, "unlink": 2},
    "src/mintd/_catalog_cache.py": {"write_text": 1},
    # 6 -> 4: a fetched folder list is read before it lands in the cache, so
    # the two unlinks that dropped a bad one after it landed are gone.
    "src/mintd/_fast_sync_ops.py": {"unlink": 4, "write_bytes": 1},
    # The URL opener's two .open(Request(...)): fetches (releases/latest, and the API's release for the
    # install's tag when it is newer than that), which the scan can't tell from writes.
    "src/mintd/_release_check.py": {"open-for-write": 2},
    "src/mintd/_share_ops.py": {"unlink": 3},
    "src/mintd/_templates/_render.py": {"unlink": 1, "write_text": 3},
    "src/mintd/data.py": {"rename": 2, "rmdir": 1, "unlink": 3, "write_bytes": 2},
    # unlink: after a --force pull lands every output, a file no row names (one put there
    # by hand) leaves the version folders that pull wrote. rename: an output's old copy goes
    # aside before the new one moves in, and leaves through data._remove_payload once it has.
    "src/mintd/enclave.py": {"rename": 1, "unlink": 1, "write_text": 4},
    "src/mintd/init.py": {"unlink": 2, "write_text": 1},
    "src/mintd/pending_registrations.py": {"unlink": 1},
    "src/mintd/producer.py": {"write_bytes": 1},
    "src/mintd/schema_ops.py": {"open-for-write": 1},
}

_FILE_EFFECT_METHODS = frozenset(
    {"unlink", "rmdir", "rename", "write_text", "write_bytes", "delete_object", "delete_objects",
     "delete_bucket", "put_object", "delete"}
)
_WRITE_MODE = re.compile(r"^[rwaxbt+]{1,3}([:|]\w*)?$")
_WRITE_FLAGS = frozenset({"O_WRONLY", "O_RDWR", "O_CREAT", "O_APPEND", "O_TRUNC"})


def _opens_for_writing(call: ast.Call, modules: set[str]) -> bool:
    """``open``/``Path.open``/``tarfile.open`` with a w, a, x or + mode, or
    ``os.open`` with a write flag. A mode that isn't a literal counts as a write."""
    func = call.func
    # open(p, mode) and <module>.open(p, mode) take the path first; path.open(mode) doesn't.
    at = 0 if isinstance(func, ast.Attribute) and getattr(func.value, "id", None) not in modules else 1
    mode = next((kw.value for kw in call.keywords if kw.arg in {"mode", "flags", None}), None)
    if mode is None and len(call.args) > at:
        mode = call.args[at]
    if mode is None:
        return False
    if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
        return bool(_WRITE_MODE.match(mode.value) and set(mode.value) & set("wax+"))
    flags = {n.attr for n in ast.walk(mode) if isinstance(n, ast.Attribute) and n.attr.startswith("O_")}
    return not flags or bool(flags & _WRITE_FLAGS)


def _scan_file_effect_sites() -> dict[str, dict[str, int]]:
    sites: dict[str, dict[str, int]] = {}
    for path in sorted((REPO_ROOT / "src").rglob("*.py")):
        counts: collections.Counter[str] = collections.Counter()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
        modules = {a.asname or a.name.split(".")[0] for n in imports if isinstance(n, ast.Import) for a in n.names}
        imported = {
            a.asname or a.name: f"{n.module}.{a.name}" for n in imports if isinstance(n, ast.ImportFrom) for a in n.names
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in _FILE_EFFECT_METHODS:
                counts[func.attr] += 1
            if isinstance(func, ast.Name) and imported.get(func.id) in BANNED_API:
                counts[imported[func.id]] += 1
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name == "open" and _opens_for_writing(node, modules):
                counts["open-for-write"] += 1
        if counts:
            sites[path.relative_to(REPO_ROOT).as_posix()] = dict(sorted(counts.items()))
    return sites


def test_src_file_effect_sites_shrink_only() -> None:
    """Mutations that must redden this: add ``p.unlink()`` to any module, or
    ``open(p, "w")``, ``open(p, mode)`` or ``rmtree(p)`` after
    ``from shutil import rmtree`` to one not listed."""
    scanned = _scan_file_effect_sites()
    assert scanned == SRC_FILE_EFFECT_SITES, (
        "delete/move/write call sites moved; a new one needs a reviewed edit of "
        f"SRC_FILE_EFFECT_SITES. scanned: {scanned}"
    )


# ---------------------------------------------------------------------------
# Rule 2 (census half) — every fake is licensed by a contract test
# ---------------------------------------------------------------------------

# Rule 2 is stated in `tests/test_dvc_ops_contract.py`: *a fake earns the right
# to stand in for a boundary only if some test runs unchanged over both it and
# the real thing*. That file licenses ONE fake. Nothing until now measured how
# many were unlicensed, so the rule read as satisfied when it was satisfied
# once out of seven times.
#
# What that cost: `_fakes/reporter.py` describes itself as "a deterministic,
# rich-free Reporter". Rich-free is precisely what made it unable to witness a
# rich defect -- `enclave pull`'s `[<source_path>]` subscription label was
# being DELETED by rich's markup parser, and an absolute path raised
# MarkupError out of a data-custody verb. The guarding test injected that fake
# and stayed green. Mutation testing did not catch it either: reverting the
# label reddened the test, so the mutation table called the guard pinned while
# the feature was broken in production. Only a contract test finds this class.

# Fakes with a `params=["fake", "real"]` contract test. This literal may only
# GROW -- the opposite direction from rule 1's, because here the licensed set
# is the good one.
LICENSED_FAKES = {
    "dvc_ops",     # tests/test_dvc_ops_contract.py
    "producer",    # tests/test_producer_contract.py — licensed for D-C, which
                   # reads producer DVC pointers through fetch_path_at; an
                   # unlicensed StaticFetcher would have made every drift
                   # cell assert drift_unknown while proving nothing.
    "reporter",    # tests/test_reporter_contract.py
}

# Unlicensed as of 2026-08-22. Each is a fake standing in for a boundary with
# nothing proving it behaves like that boundary. Shrink this set by writing a
# contract test, never by deleting a line from it.
UNLICENSED_FAKES = {
    "archive_ops",
    "fast_sync_ops",
    "init_ops",
    "registry_git_ops",
}


def _fake_modules() -> set[str]:
    return {
        p.stem for p in (TESTS_DIR / "_fakes").glob("*.py")
        if p.stem != "__init__"
    }


def _contract_licensed_modules() -> set[str]:
    """Fakes named by a test file that parametrizes a fixture fake-vs-real."""
    licensed: set[str] = set()
    for path in TESTS_DIR.glob("test_*.py"):
        source = path.read_text(encoding="utf-8")
        if not re.search(r"params\s*=\s*\[[\"']fake[\"']\s*,\s*[\"']real[\"']\]", source):
            continue
        for module in _fake_modules():
            if f"_fakes.{module}" in source:
                licensed.add(module)
    return licensed


def test_every_fake_is_accounted_for() -> None:
    """Rule 2, census half: no fake may appear without a verdict on it.

    A NEW fake in `tests/_fakes/` fails here until it is either given a
    contract test (add it to LICENSED_FAKES) or explicitly recorded as
    unlicensed (add it to UNLICENSED_FAKES) -- which puts the decision in a
    diff a reviewer reads, rather than in nobody's head.

    Mutation that must redden this: `touch tests/_fakes/anything.py`.
    """
    assert _fake_modules() == LICENSED_FAKES | UNLICENSED_FAKES, (
        "a fake is missing a verdict; give it a contract test or record it as "
        "unlicensed. fakes on disk vs accounted for: "
        f"{sorted(_fake_modules() ^ (LICENSED_FAKES | UNLICENSED_FAKES))}"
    )


def test_the_licensed_set_matches_a_fresh_scan() -> None:
    """The literals above are not self-reported: LICENSED_FAKES must equal
    what a scan for fake-vs-real parametrization actually finds.

    Guards the failure mode rule 4 exists for -- a checked-in literal that has
    drifted from the thing it claims to measure. Deleting
    `tests/test_reporter_contract.py`, or dropping its `params=["fake","real"]`
    fixture, reddens this even though LICENSED_FAKES still names `reporter`.
    """
    scanned = _contract_licensed_modules()
    assert scanned == LICENSED_FAKES, (
        "the licensed-fake literal drifted from the scan. "
        f"pinned={sorted(LICENSED_FAKES)} scanned={sorted(scanned)}"
    )
    assert not (scanned & UNLICENSED_FAKES), (
        "a fake is in both sets; move it out of UNLICENSED_FAKES: "
        f"{sorted(scanned & UNLICENSED_FAKES)}"
    )


def test_every_spinner_label_is_wrapped_in_text() -> None:
    """Every string that reaches a rich Spinner must be a `Text`, never a str.

    `rich.Status` -> `Spinner.__init__` runs `Text.from_markup(text)` for a
    `str` and IGNORES the console's `markup=False`, so a bare-str label
    silently deletes bracketed user data (a `--source-path`) and raises
    `MarkupError` -- not a `ValueError`, so it escapes every CLI handler -- on
    one starting with `/`.

    There are two kinds of site and BOTH matter: `_active_status.update(...)`
    relabels a live spinner, and `console.status(...)` CONSTRUCTS one. An
    earlier version of this ratchet scanned only `.update` and only checked
    which function the call sat in, so it stayed green while `progress()`
    rebuilt the spinner from a raw str -- a guard that did not guard, which is
    the failure this file exists to make visible. It now checks the ARGUMENT at
    every site, which is the thing that actually has to be true.

    Mutations that must redden this: drop the `Text(...)` wrapper at any of the
    three sites in `_console.py` -- `status()`, `_set_spinner()`, `progress()`.
    (Three, not four: `_set_spinner` collapsed what used to be several
    `.update` call sites into one. Re-derived, not quoted.)
    """
    source = (REPO_ROOT / "src" / "mintd" / "_console.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    def _is_spinner_site(call: ast.Call) -> bool:
        func = call.func
        if not isinstance(func, ast.Attribute):
            return False
        if func.attr == "update":
            inner = func.value
            return isinstance(inner, ast.Attribute) and inner.attr == "_active_status"
        if func.attr == "status":
            inner = func.value
            return isinstance(inner, ast.Attribute) and inner.attr in {"_stderr", "_stdout"}
        return False

    bare: list[int] = []
    sites = 0
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _is_spinner_site(node)):
            continue
        sites += 1
        if not node.args:
            continue
        arg = node.args[0]
        wrapped = (
            isinstance(arg, ast.Call)
            and isinstance(arg.func, ast.Name)
            and arg.func.id == "Text"
        )
        if not wrapped:
            bare.append(node.lineno)

    assert sites >= 3, (
        f"expected at least 3 spinner sites in _console.py, found {sites} -- "
        "the scan stopped matching; re-derive it rather than lowering this"
    )
    assert bare == [], (
        "these spinner labels are raw strings and will be parsed as rich markup; "
        f"wrap each in Text(): _console.py lines {bare}"
    )


#: The boto3 calls that download an object. Each runs botocore's response parsing,
#: whose mislabelled 5xx only ``mintd._s3.download`` knows to retry.
_S3_DOWNLOAD_CALLS = frozenset(
    {"download_file", "download_fileobj", "get_object", "get_object_torrent", "select_object_content"}
)


def test_only_s3_download_downloads_from_s3() -> None:
    """Every lane downloads through ``mintd._s3.download``, which retries a 5xx
    botocore raises as ``AttributeError``; a second path would fail a file on it.
    Scaffold templates (``*.j2``) render into users' projects, not mintd's own
    code, so they are not scanned.
    Mutations that must redden this: ``s3.download_file(...)`` back in
    ``_fast_sync_ops.fetch_to_cache``, ``s3.get_object(...)`` anywhere outside
    ``_s3.download``, or ``import s3transfer`` in any module."""

    def calls(node: ast.AST, owner: str | None):
        for child in ast.iter_child_nodes(node):
            inner = owner
            if owner is None and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = child.name
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute):
                if child.func.attr in _S3_DOWNLOAD_CALLS:
                    yield owner, child.func.attr
            yield from calls(child, inner)

    sites, imports = [], []
    for path in sorted((REPO_ROOT / "src").rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        sites += [(rel, owner, attr) for owner, attr in calls(tree, None)]
        for node in ast.walk(tree):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            imports += [(rel, n) for n in names if n.split(".")[0] == "s3transfer"]
    assert sites == [("src/mintd/_s3.py", "download", "download_file")]
    assert imports == []
