"""Every `mintd ...` command that mintd's own text tells a user to run is one they can run.

The text is every string in `src/mintd/**/*.py` (docstrings left out, f-string holes read as `{}`) and
every file in `src/mintd/files/`. Each command named in it is read against `tests/cli_surface.txt`:
its words must be a command there, its flags that command's flags, a word in a slot with choices one
of the choices, and it must not take more positionals than the command does.

Three forms pass that check and are still refused by name:

- `pip install`, which installs into whichever Python pip belongs to, never mintd's own environment;
- `mintd data import` and `mintd data clone`: both run, and a message names the short form, `mintd import`
  or `mintd clone`, so a user sees one spelling;
- `mintd data pull` with a product's name before a path: it takes paths in this project, never a product.

How a command is found: `mintd` and the words after it, up to the next `mintd`, a shell separator, or the
closing quote or backtick when one opens it; else up to the first word that reads as prose (a plain lowercase
word that is no subcommand, choice or flag value) or ends in punctuation.

Not seen:
- a command built at run time: `mintd {}`, an argv joined with `shlex.join`, a help epilog put together in code;
- advice that names a flag with no command (`pass --force`);
- an unquoted command whose first word is no command, unless `run ` or `rerun ` comes before it;
- an unquoted plain lowercase word where a command takes any word: it reads as prose and ends the command.
"""
from __future__ import annotations

import ast
import re
from collections.abc import Callable
from functools import cache
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "mintd"
SURFACE = Path(__file__).with_name("cli_surface.txt")

_HOLE = re.compile(r"\{\{.*?\}\}|\{[^{}\s]*\}")
_PLACEHOLDER = re.compile(r"[{}<>\[\]%…$]|^[A-Z][A-Z0-9_.]*$")
_COMMAND = re.compile(r"(?P<lead>(?:\b(?:re)?run |['`])?)\bmintd (?P<rest>(?:(?!\bmintd )[^\n])*)")
_NO_VALUE = ("storetrue", "storefalse", "count", "booleanoptional")
_SHELL = ("&&", "||", "|", ";")


class Command:
    def __init__(self) -> None:
        self.subcommands: set[str] = set()
        self.flags: dict[str, bool] = {}  # flag -> takes a value
        self.choices: list[set[str]] = []  # one per positional, empty when any word goes
        self.unbounded = False


@cache
def _surface(path: Path = SURFACE) -> dict[str, Command]:
    commands: dict[str, Command] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, _, rest = line.partition("  ")
        command = commands.setdefault(name, Command())
        spec, _, kind = rest.partition("  ")
        if not rest:
            parent, _, word = name.rpartition(" ")
            if parent:
                commands[parent].subcommands.add(word)
        elif spec.startswith("-"):
            if kind.split()[0] == "removed":
                continue  # still parsed, to say it's gone: no message should name it
            for flag in spec.split(", "):
                command.flags[flag] = kind.split()[0] not in _NO_VALUE
        elif spec.startswith("<") and kind != "subcommand":
            found = re.search(r"choices=(\S+)", kind)
            command.choices.append(set(found[1].split(",")) if found else set())
            command.unbounded |= "nargs=*" in kind or "nargs=+" in kind
    return commands


def _python_strings(tree: ast.Module) -> list[str]:
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                skip.add(id(first.value))
        elif isinstance(node, ast.JoinedStr):
            skip.update(id(part) for part in node.values)  # its own text; a string inside a hole is still read
    out = []
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            out.append("".join(str(v.value) if isinstance(v, ast.Constant) else "{}" for v in node.values))
    return out


@cache
def _texts() -> dict[str, tuple[str, ...]]:
    """The text mintd can print or write, by file under `src/mintd`."""
    texts: dict[str, tuple[str, ...]] = {}
    for path in sorted(SRC.rglob("*")):
        if path.suffix == ".py":
            texts[path.relative_to(SRC).as_posix()] = tuple(_python_strings(ast.parse(path.read_text(encoding="utf-8"))))
        elif path.parent.name == "files" and path.is_file():
            texts[path.relative_to(SRC).as_posix()] = (_HOLE.sub("{}", path.read_text(encoding="utf-8")),)
    return texts


def _words(text: str) -> list[tuple[str, list[str], bool]]:
    """Each command `text` names: what was read, its words after `mintd`, and whether quotes close it."""
    found = []
    for match in _COMMAND.finditer(text):
        lead, rest = match["lead"], match["rest"]
        quoted = lead in ("'", "`")
        if quoted and lead in rest:
            rest = rest[: rest.index(lead)]
        words = []
        for raw in rest.split():
            word = raw.rstrip(".,;:)'`\"") if not quoted else raw.rstrip(";")
            if raw in _SHELL or raw.startswith(("(", "#")) or not word:
                break
            words.append(word)
            if word != raw and not _PLACEHOLDER.search(raw):
                break
        if words and (quoted or lead or words[0].startswith("-") or words[0] in _surface()["mintd"].subcommands):
            found.append((f"mintd {rest}".strip(), words, quoted))
    return found


def _is_flag(word: str) -> bool:
    return word.startswith("--") or (len(word) > 1 and word[0] == "-" and word[1].isalpha())


def _reads_as_an_argument(word: str) -> bool:
    """A hole, a `<name>`, a NAME, a path, or a literal no sentence would hold (`misc-geography`, `v1.2.0`)."""
    return bool(_PLACEHOLDER.search(word)) or "/" in word or not word.isalpha()


def _read(text: str) -> list[tuple[str, str, list[str], list[str]]]:
    """Each command `text` names: what was read, the command, the positionals it's given, and what's wrong."""
    surface = _surface()
    found = []
    for shown, words, quoted in _words(text):
        if _PLACEHOLDER.search(words[0]):
            continue
        out: list[str] = []
        name = "mintd"
        while words and _is_flag(words[0]):  # `mintd --json data list`: the flags every command takes come first
            if words[0] not in surface[name].flags:
                out.append(f"`{shown}`: `{name}` has no {words[0]}")
            words.pop(0)
        while words and words[0] in surface[name].subcommands:
            name += f" {words.pop(0)}"
        command = surface[name]
        positionals: list[str] = []
        while words:
            word = words.pop(0)
            flag = word.split("=")[0].split("{")[0]
            if _is_flag(flag):
                if flag != "--help" and flag not in command.flags:
                    out.append(f"`{shown}`: `{name}` has no {flag}")
                elif command.flags.get(flag) and "=" not in word and words:
                    words.pop(0)
                continue
            slot = command.choices[len(positionals)] if len(positionals) < len(command.choices) else set()
            placeholder = bool(_PLACEHOLDER.search(word)) or "/" in word
            if command.subcommands and not command.choices:
                if not placeholder:
                    out.append(f"`{shown}`: `{name}` has no `{word}`")
                break
            if not quoted and word not in slot and not _reads_as_an_argument(word):
                break  # prose: the command ended on the word before
            if slot and not placeholder and word not in slot:
                out.append(f"`{shown}`: `{name}` takes {', '.join(sorted(slot))} there, not `{word}`")
            positionals.append(word)
        if len(positionals) > len(command.choices) and not command.unbounded:
            out.append(f"`{shown}`: `{name}` takes {len(command.choices)} positional(s), not {len(positionals)}")
        found.append((shown, name, positionals, out))
    return found


def problems(text: str) -> list[str]:
    """Why a command `text` names cannot be run as written; empty when each can."""
    return [problem for _, _, _, out in _read(text) for problem in out]


def pip_installs(text: str) -> list[str]:
    """Not `uv pip install`, and not `pip install -r`, which installs a project's own requirements."""
    return [m[0] for m in re.finditer(r"(?<!uv )\bpip install(?! -r\b)[^\n]*", text)]


def long_spellings(text: str) -> list[str]:
    return [m[0] for m in re.finditer(r"\bmintd data (?:import|clone)\b", text)]


def pulls_of_a_product(text: str) -> list[str]:
    """`mintd data pull` given two or more targets where the first is no path: a name, or a hole that may be one.
    `data pull` takes paths in this project, so a message that pulls two of them writes both as paths."""
    return [shown for shown, name, positionals, _ in _read(text)
            if name == "mintd data pull" and len(positionals) > 1 and "/" not in positionals[0] and "." not in positionals[0]]


def _per_file(known: dict[str, str]) -> list[object]:
    """One case per file. A file named in `known` holds the bug today, and is expected to fail until it's fixed."""
    assert set(known) <= set(_texts()), "a file expected to fail is gone: take it out of the list"
    return [pytest.param(name, marks=pytest.mark.xfail(strict=True, reason=known[name])) if name in known else name
            for name in _texts()]


def _found(check: Callable[[str], list[str]], name: str) -> list[str]:
    return [hit for text in _texts()[name] for hit in check(text)]


# --- the scan reads what it should -------------------------------------------------------------------------------

def test_the_scan_reads_the_messages_and_the_scaffold_files() -> None:
    """Mutation: read docstrings only, or skip f-strings -> red (the retry hint is an f-string)."""
    texts = _texts()
    assert {"cli.py", "check.py", "files/README_enclave.md.j2", "files/land.py.txt"} <= set(texts)
    named = [shown for strings in texts.values() for text in strings for shown, _, _ in _words(text)]
    assert len(named) > 200
    assert "mintd data pull {}" in named and "mintd config validate" in named
    assert not any("exits `data import`" in text for text in texts["data.py"])  # a docstring's words


def test_the_surface_is_read_from_the_snapshot() -> None:
    surface = _surface()
    assert {"init", "import", "clone", "check", "data", "release"} <= surface["mintd"].subcommands
    assert surface["mintd init"].choices == [{"data", "code", "project", "enclave"}, set()]
    assert surface["mintd import"].flags["--rev"] is True and surface["mintd import"].flags["--force"] is False
    assert surface["mintd data pull"].unbounded and not surface["mintd share get"].unbounded
    assert surface["mintd"].flags == {"-v": False, "--verbose": False, "-q": False, "--quiet": False, "--json": False,
                                      "--no-color": False, "--version": False}


def test_a_removed_flag_is_no_flag_and_a_yes_no_flag_takes_no_value() -> None:
    """The snapshot keeps a flag that only says it's gone, as `removed`. Mutation: load those as flags, or let
    `--no-recursive` take the next word as its value -> red."""
    surface = _surface()
    assert "--prefix" not in surface["mintd cache pull"].flags and "--migrate-v1" not in surface["mintd config setup"].flags
    assert surface["mintd data schema generate"].flags["--no-recursive"] is False
    assert problems("mintd cache pull --prefix {}") == ["`mintd cache pull --prefix {}`: `mintd cache pull` has no --prefix"]
    assert [p.split(": ", 1)[1] for p in problems("`mintd data schema generate --no-recursive extra`")] == [
        "`mintd data schema generate` takes 0 positional(s), not 1"]


@pytest.mark.parametrize("text", [
    "run 'mintd check' to see field-level details",
    "retry just this target: mintd data pull {}",
    "set one: mintd config setup --set timeouts.fast=120), then run the same mintd init again to finish",
    "mintd enclave add {} --pin=<commit>`, or edit the manifest",
    "pass a commit: mintd import <name> --rev <rev>",
    "mintd init enclave <name>",
    "mintd release patch (or minor, major, X.Y.Z)",
    "`mintd enclave pull --force{}`",
    "mintd data push, then git push; then rerun mintd release",
    "mintd check reports {} error(s); run mintd check in its repository",
    "mintd never caches git or DVC internals",
    "not a mintd project (no .dvc/ at {})",
    "mintd {} was removed; {}",
    "mintd enclave --help         # Show enclave commands",
    "cmd: mintd data schema generate --project-dir ..",
    "`mintd share get {}/{}`",
    "`mintd --json data list`",
    "`mintd -v check`",
    "`mintd check && echo done`",
    "`mintd check | head`",
    "`mintd data push; git push`",
    "cd {} && mintd enclave pull || mintd enclave list",
    "`mintd data pull data/a data/b`",
    "`mintd data schema generate --no-recursive`",
])
def test_a_command_that_runs_is_accepted(text: str) -> None:
    assert problems(text) == []


@pytest.mark.parametrize("text, why", [
    ("run 'mintd registry update' to refresh", "`mintd registry` has no `update`"),
    ("then: mintd registry update", "`mintd registry` has no `update`"),
    ("run `mintd update metadata`", "`mintd` has no `update`"),
    ("rerun mintd refresh", "`mintd` has no `refresh`"),
    ("mintd check --fix", "`mintd check` has no --fix"),
    ("mintd data pull --pin=<commit>", "`mintd data pull` has no --pin"),
    ("`mintd init dataset <name>`", "`mintd init` takes code, data, enclave, project there, not `dataset`"),
    ("`mintd share get {} {}`", "`mintd share get` takes 1 positional(s), not 2"),
    ("'mintd config setup now'", "`mintd config setup` takes 0 positional(s), not 1"),
    ("mintd import {} --rev {} {}", "`mintd import` takes 1 positional(s), not 2"),
    ("run 'mintd check', then 'mintd registry update'", "`mintd registry` has no `update`"),
    ("mintd data push uploads it; then mintd check --fix", "`mintd check` has no --fix"),
    ("mintd installed (needs Python 3.11+), `mintd enclave verify {} {}`", "`mintd enclave verify` takes 1 positional(s), not 2"),
    ("`mintd check -z`", "`mintd check` has no -z"),
    ("`mintd --yes check`", "`mintd` has no --yes"),
    ("`mintd check && mintd registry update`", "`mintd registry` has no `update`"),
    ("mintd share get misc-geography v1.2.0", "`mintd share get` takes 1 positional(s), not 2"),
])
def test_a_command_that_cannot_run_is_named(text: str, why: str) -> None:
    """Mutation: drop any one check in `problems` (the subcommand, the flag, the choice, the count) -> red."""
    assert [p.split(": ", 1)[1] for p in problems(text)] == [why]


def test_the_refused_forms_are_found_and_their_working_forms_are_not() -> None:
    assert pip_installs("install it: pip install 'dvc[s3]'") == ["pip install 'dvc[s3]'"]
    assert pip_installs("uv pip install --python .venv -r requirements.txt, or pip install -r requirements.txt") == []
    assert long_spellings("re-run `mintd data import <name> --force`") == ["mintd data import"]
    assert long_spellings("'mintd data clone' against this entry exits 1") == ["mintd data clone"]
    assert long_spellings("mintd import <name> --force, or mintd clone {}; the data imports are kept") == []
    assert pulls_of_a_product("mintd data pull {} {}") == ["mintd data pull {} {}"]
    assert pulls_of_a_product("`mintd data pull misc-geography data/final/zip.parquet`") != []
    assert pulls_of_a_product("mintd data pull NAME data/x") != [] and pulls_of_a_product("mintd data pull misc-geography data/x") != []
    assert pulls_of_a_product("retry: mintd data pull {}; then mintd data pull {} {}") == ["mintd data pull {} {}"]
    assert pulls_of_a_product("`mintd data pull data/a data/b`") == [] and pulls_of_a_product("mintd data pull a.dvc b.dvc") == []
    assert pulls_of_a_product("retry: mintd data pull {}; mintd data pull --jobs 4 {}; to pull: mintd data pull [PATH…] inside {}/") == []


# --- mintd's own text ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", _per_file({}))
def test_every_command_a_message_names_can_be_run(name: str) -> None:
    """Mutation: take a subcommand or flag a message names out of tests/cli_surface.txt -> red."""
    assert _found(problems, name) == []


_PIP = "a missing dvc or boto3 is answered with `pip install`, which does not reach mintd's own environment"


@pytest.mark.parametrize("name", _per_file({"_dvc_ops.py": _PIP, "_import_rescue_ops.py": _PIP, "cli.py": _PIP}))
def test_no_message_says_pip_install(name: str) -> None:
    assert _found(pip_installs, name) == []


_OLD = ("a message names `mintd data import` or `mintd data clone`; both run, and a message should name the short "
        "form, `mintd import` or `mintd clone`")


@pytest.mark.parametrize("name", _per_file({"_dvc_ops.py": _OLD, "check.py": _OLD}))
def test_no_message_names_the_long_spelling_of_import_or_clone(name: str) -> None:
    assert _found(long_spellings, name) == []


_PULL = ("`data ls` ends by suggesting `mintd data pull NAME KEY`, which reads the product's name as a path in "
         "this project and fails")


@pytest.mark.parametrize("name", _per_file({"cli.py": _PULL}))
def test_no_message_gives_data_pull_a_product_and_a_key(name: str) -> None:
    assert _found(pulls_of_a_product, name) == []
