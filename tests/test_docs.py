"""Docs cannot point at things that aren't shipped.

``notes/`` is gitignored scratch — 0 tracked files — so a reference into it is
a dead link for everyone but the laptop that wrote it, and nothing (no diff, no
``git status``) ever says so. These two ratchets are what keeps that true.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from mintd.cli import _build_parser, _install_line

REPO = Path(__file__).resolve().parent.parent
DOCS = [REPO / "README.md", REPO / "vocab.md", REPO / "RELEASING.md"]

# `notes/` followed by a path character — a citation. A bare mention of the
# directory (as in README's conventions section) is fine.
NOTES_PATH = re.compile(r"notes/[\w.-]")
MD_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def _sources() -> list[Path]:
    return sorted(
        p
        for d in ("src", "tests")
        for p in (REPO / d).rglob("*.py")
    ) + [p for p in DOCS if p.exists()]


def test_nothing_tracked_cites_notes() -> None:
    """A docstring, hint, or doc link into `notes/` is a link to nothing."""
    offenders = [
        f"{p.relative_to(REPO)}:{i}: {line.strip()}"
        for p in _sources()
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if NOTES_PATH.search(line)
    ]
    assert not offenders, "notes/ is gitignored; state the fact instead:\n" + "\n".join(offenders)


def test_relative_doc_links_resolve() -> None:
    """Every relative link in a tracked doc points at a file that exists."""
    broken = [
        f"{doc.relative_to(REPO)}:{i}: {target}"
        for doc in DOCS
        if doc.exists()
        for i, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1)
        for target in MD_LINK.findall(line)
        if not target.startswith(("http://", "https://", "mailto:", "#"))
        and not (doc.parent / target.split("#", 1)[0]).exists()
    ]
    assert not broken, "broken relative links:\n" + "\n".join(broken)


def _verbs(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    """The parser's subcommands that its help lists: one added with no help line (`data import`) is left out."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            shown = {choice.dest for choice in action._choices_actions}
            return {name: sub for name, sub in action.choices.items() if name in shown}
    return {}


def test_readme_command_reference_matches_cli() -> None:
    """README's command table lists exactly the groups and verbs the parser's help shows.

    It once omitted `data schema` and nothing noticed. A group with no verbs
    (`init`, `check`, `register`, `release`) only has to be present. `data import`
    and `data clone` run but are in neither: `mintd import` and `mintd clone` are
    the one spelling help and the table give. Mutation: give either a help line
    again, or list it in the table -> red.
    """
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    table = readme.split("## Command reference", 1)[1].split("```")[1]
    listed = {
        line.split()[1]: line.split()[2]
        for line in table.splitlines()
        if line.startswith("mintd ")
    }
    groups = _verbs(_build_parser())
    assert set(listed) == set(groups)
    for group, cell in listed.items():
        verbs = _verbs(groups[group])
        if verbs:
            assert set(cell.split("|")) == set(verbs), group


CODE_NAME = re.compile(r"`([A-Za-z_]\w*)(?:\(.*?\))?`")


def test_vocab_headings_name_code_that_exists() -> None:
    """A code name in a vocab.md heading is defined or imported somewhere in src/.

    vocab.md once kept whole entries for `Audience` and `FieldRole` long after
    both were deleted. A lowercase word with no underscore (`fallback`) is prose,
    not a name, so it is skipped.
    """
    src = "\n".join(p.read_text(encoding="utf-8") for p in (REPO / "src").rglob("*.py"))
    names = {
        name
        for line in (REPO / "vocab.md").read_text(encoding="utf-8").splitlines()
        if line.startswith("#")
        for name in CODE_NAME.findall(line)
        if not name.islower() or "_" in name
    }
    missing = sorted(
        n for n in names
        if not re.search(rf"(?m)^\s*(?:class|def)\s+{n}\b|^\s*{n}\s*[:=]|\bimport\b.*\b{n}\b", src)
    )
    assert not missing, "vocab.md headings name code that is not in src/: " + ", ".join(missing)


def test_readme_gives_the_release_install_lines() -> None:
    """README shows exactly the lines mintd itself prints, and no line that
    installs from a branch instead of a promoted release."""
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert _install_line(windows=False) in readme
    assert _install_line(windows=True) in readme
    for path in (REPO / "README.md", REPO / "install.sh", REPO / "install.ps1"):
        text = path.read_text(encoding="utf-8")
        assert "raw.githubusercontent.com" not in text, path.name
        assert "git+ssh" not in text and "git+https" not in text, path.name


def test_readme_produce_example_sets_up_the_environment_before_the_pipeline() -> None:
    """The scaffold's pipeline runs `python`, which a stock machine lacks: the
    example makes `.venv` and runs the pipeline in it, as the scaffold's own
    README does. Mutation: drop or reorder a uv line, or go back to a bare
    `dvc repro` -> red."""
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    example = readme.split("## Example: produce a dataset", 1)[1].split("\n## ", 1)[0]
    lines = [line.strip() for line in example.splitlines()]
    steps = ["cd data_my-cleaned-survey", "uv venv", "uv pip install --python .venv -r requirements.txt",
             "uv run --python .venv dvc repro", "git status"]
    assert all(step in lines for step in steps), [step for step in steps if step not in lines]
    assert [lines.index(step) for step in steps] == sorted(lines.index(step) for step in steps)
    assert "dvc repro" not in lines


def _subparser(*path: str) -> argparse.ArgumentParser:
    parser: argparse.ArgumentParser = _build_parser()
    for name in path:
        action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        parser = action.choices[name]
    return parser


def test_import_and_clone_help_say_what_each_form_brings_as_the_readme_does() -> None:
    """`import --help` and `clone --help`, and their `data` twins', carry README's
    "Command | Brings" rows word for word, and no others, so they can't drift apart.

    Mutation: change a word in one README "Brings" cell, or add a row to one
    help table only -> red."""
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    for verb in ("import", "clone"):
        rows = re.findall(rf"^\| `(mintd {verb}[^`]*)` \| (.+?) \|$", readme, re.M)
        assert len(rows) >= 2, verb
        for group in ((), ("data",)):
            spelled = " ".join(("mintd", *group, verb))
            documented = {
                " ".join(f"{command.replace(f'mintd {verb}', spelled, 1)} {brings.replace('`', '')}".split())
                for command, brings in rows
            }
            epilog = _subparser(*group, verb).epilog or ""
            # The table is the epilog's first paragraph; each row starts at the command.
            table = " ".join(epilog.split("\n\n")[0].splitlines()[1:])
            shown = {" ".join(row.split()) for row in re.split(rf"\s(?={spelled}\b)", " " + table) if row.strip()}
            assert shown == documented, spelled
            # Printed as written (RawDescriptionHelpFormatter), so it must fit 80 columns itself.
            assert max(map(len, epilog.splitlines())) <= 80, spelled


def test_docs_send_github_access_through_gh_not_ssh() -> None:
    """gh is the one supported way to reach GitHub: no doc tells anyone to set
    up an SSH key or run `ssh -T`, and README gives the switch, both SSH forms
    included."""
    from mintd._registry_git_ops import SSH_TO_HTTPS

    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert "gh auth login" in readme and "gh auth setup-git" in readme
    for line in SSH_TO_HTTPS.split(" ; "):
        assert line in readme, line
    docs = [*DOCS, *(REPO / "src" / "mintd" / "files").glob("README*.md.j2")]
    for path in docs:
        text = path.read_text(encoding="utf-8").lower()
        assert "ssh -t" not in text and "ssh key" not in text and "ssh-keygen" not in text, path.name
