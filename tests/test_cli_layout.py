"""How the command line is laid out: where the global flags may sit, what a group prints when typed alone, which
spellings help offers, and that every flag and argument has a help line."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pytest

from mintd import __version__, cli


def _walk(parser: argparse.ArgumentParser, path: str = "mintd"):
    """Every (command path, parser) under ``parser``, itself included."""
    yield path, parser
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                yield from _walk(sub, f"{path} {name}")


@pytest.mark.parametrize(("typed", "read"), [
    (["check", ".", "--json"], ["--json", "check", "."]),
    (["data", "pull", "-vq", "x", "--no-color"], ["-vq", "--no-color", "data", "pull", "x"]),
    (["-v", "check", "--quiet", "--verbose", "-qq"], ["-v", "--quiet", "--verbose", "-qq", "check"]),
    (["data", "pull", "--dvc-arg=-v"], ["data", "pull", "--dvc-arg=-v"]),
    (["cache", "push", "--json", "--", "-v", "--json"], ["--json", "cache", "push", "--", "-v", "--json"]),
    (["data", "pull", "-j", "-vx"], ["data", "pull", "-j", "-vx"]),
    (["check", "--remote", "--json"], ["--json", "check", "--remote"]),  # check's --remote is a switch
    (["data", "pull", "--remote", "s3", "-v", "t"], ["-v", "data", "pull", "--remote", "s3", "t"]),
    (["data", "pull", "--remote", "-v", "t"], ["data", "pull", "--remote", "-v", "t"]),  # pull's takes a value
    (["data", "pull", "--dvc-arg", "-v", "t", "-q"], ["-q", "data", "pull", "--dvc-arg", "-v", "t"]),
    (["data", "pull", "--dvc", "--json", "t"], ["data", "pull", "--dvc", "--json", "t"]),  # a prefix of --dvc-arg
    (["config", "setup", "--set", "-v", "k=v"], ["config", "setup", "--set", "-v", "k=v"]),
    (["cache", "push", "--remote", "-q", "a.txt"], ["cache", "push", "--remote", "-q", "a.txt"]),
    (["cache", "ls", "--prefix", "-v"], ["-v", "cache", "ls", "--prefix"]),  # a removed flag keeps its own error
    ([], []),
])
def test_global_flags_are_read_wherever_they_are_typed(typed: list[str], read: list[str]) -> None:
    """`-v`, `-q` (and runs of them), `--verbose`, `--quiet`, `--json` and `--no-color` move to the front, in the
    order typed, before argparse reads a word. Nothing else moves: a `--opt=VALUE`, any word after `--`, another
    command's flags, or the word after an option that takes a value in the command typed (`--remote` takes one on
    `data pull` and none on `check`).

    Mutations: return argv as given -> red; move past `--` -> red; match any `-x` run -> red; move the word after
    a value-taking option -> red; read options from the top parser only -> red; exact option names only -> red."""
    assert cli._globals_first(typed, cli._build_parser()) == read


@pytest.mark.parametrize("argv", [
    ["data", "pull", "--dvc-arg", "-v", "data/final.dvc"],
    ["data", "pull", "--remote", "-v", "data/final.dvc"],
    ["config", "setup", "--set", "-v", "aws_profile=dev"],
], ids=["dvc-arg", "remote", "set"])
def test_a_global_flag_typed_as_an_option_s_value_is_still_refused(argv: list[str],
                                                                  capsys: pytest.CaptureFixture[str]) -> None:
    """`--set -v aws_profile=dev` was a usage error before the global flags could move, and still is: moving `-v`
    away would make `aws_profile=dev` the value and run the command with something nobody typed.

    Mutation: move every global-looking word -> the command runs, red."""
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 64
    assert "expected one argument" in capsys.readouterr().err


def test_every_global_flag_s_spelling_moves() -> None:
    """The flags `_globals_first` moves are the ones `_add_global_output_flags` defines, every spelling of each:
    one added to the parser alone would work before the command only. Mutation: drop a name from `_GLOBAL_FLAGS`,
    or add a fifth output flag to the parser only -> red."""
    top = argparse.ArgumentParser()
    cli._add_global_output_flags(top)
    spellings = [name for action in top._actions if not isinstance(action, argparse._HelpAction)
                 for name in action.option_strings]
    assert len(spellings) == 6
    for name in spellings:
        assert cli._globals_first(["check", name], cli._build_parser()) == [name, "check"], name


def test_the_installed_command_reads_them_from_sys_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                        capsys: pytest.CaptureFixture[str]) -> None:
    """The installed `mintd` calls `main()` with no arguments, which reads `sys.argv`: a flag after the command
    is moved on that path too. Mutation: reorder only an argv that was passed in -> exit 64, red."""
    monkeypatch.setattr(sys, "argv", ["mintd", "check", "--local", str(tmp_path), "--json"])
    assert cli.main() == 1
    assert capsys.readouterr().out.startswith('{"severity": "error"')


def test_json_after_the_command_is_json_before_it(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`mintd check <path> --json` prints what `mintd --json check <path>` does, where it used to be refused as
    an unrecognized argument. Mutation: `main` parsing argv as typed -> exit 64, red."""
    assert cli.main(["--json", "check", "--local", str(tmp_path)]) == 1
    before = capsys.readouterr().out
    assert cli.main(["check", "--local", str(tmp_path), "--json", "-q"]) == 1
    assert capsys.readouterr().out == before and before.startswith('{"severity": "error"')


@pytest.mark.parametrize("group", [["data"], ["data", "schema"], ["cache"], ["share"], ["enclave"], ["registry"],
                                   ["config"]], ids=" ".join)
def test_a_group_typed_alone_prints_its_own_help(group: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    """`mintd data` used to print the top-level help, which doesn't list `data`'s commands. Each group, nested
    ones too, prints its own and still exits 0. Mutation: `main` printing the top parser's help -> red."""
    assert cli.main(group) == 0
    out, err = capsys.readouterr()
    assert out.startswith(f"usage: mintd {' '.join(group)} [-h] {{") and err == ""


def test_every_group_prints_its_own_help() -> None:
    """Every parser that has subcommands and isn't the top one names itself as the help to print, so a group added
    later can't fall back to the top-level help. Mutation: build one group without `_group` -> red."""
    for path, parser in _walk(cli._build_parser()):
        if path != "mintd" and any(isinstance(a, argparse._SubParsersAction) for a in parser._actions):
            assert parser.get_default("_group") is parser, path


def test_help_offers_one_spelling_of_import_and_clone(capsys: pytest.CaptureFixture[str]) -> None:
    """`mintd import` and `mintd clone` are in the top-level help. `mintd data import` and `mintd data clone`
    still run (the tests of both spellings in test_cli.py), but `mintd data --help` lists neither, and names
    every other `data` command.

    Mutations: give `data import` its help line back -> red; drop a verb from the group's metavar -> red."""
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    top = capsys.readouterr().out
    assert "\n    import " in top and "\n    clone " in top
    with pytest.raises(SystemExit):
        cli.main(["data", "--help"])
    out = capsys.readouterr().out
    assert "\n    import" not in out and "\n    clone" not in out
    data = cli._build_parser()._subparsers._group_actions[0].choices["data"]  # type: ignore[union-attr]
    verbs = [name for name in data._subparsers._group_actions[0].choices if name not in ("import", "clone")]  # type: ignore[union-attr]
    assert f"usage: mintd data [-h] {{{','.join(verbs)}}} ..." in out
    assert all(f"\n    {verb} " in out for verb in verbs)


def test_every_flag_and_argument_has_a_help_line() -> None:
    """No flag or positional is listed bare in `--help`, and every command has a line in its group's list (the
    two hidden spellings aside). A flag kept out of help on purpose says so with `argparse.SUPPRESS`.

    Mutation: add an argument with no `help=` -> red."""
    bare = [
        f"{path}: {', '.join(action.option_strings) or action.dest}"
        for path, parser in _walk(cli._build_parser())
        for action in parser._actions
        if action.help is None and not isinstance(action, argparse._SubParsersAction)
    ]
    assert bare == []
    unlisted = [
        f"{path} {name}"
        for path, parser in _walk(cli._build_parser())
        for action in parser._actions if isinstance(action, argparse._SubParsersAction)
        for name in action.choices if name not in {choice.dest for choice in action._choices_actions}
    ]
    assert unlisted == ["mintd data import", "mintd data clone"]


@pytest.mark.parametrize(("command", "others"), [
    (["data", "push"], ["mintd cache push", "mintd share put"]),
    (["cache", "push"], ["mintd data push", "mintd share put"]),
    (["share", "put"], ["mintd data push", "mintd cache push"]),
], ids=["data-push", "cache-push", "share-put"])
def test_each_upload_command_names_the_other_two(command: list[str], others: list[str],
                                                 capsys: pytest.CaptureFixture[str]) -> None:
    """Three commands upload, for three different jobs: the help of each says what the other two are for, one
    per line. Mutation: drop a command's epilog, or a row of `_UPLOADS` -> red."""
    with pytest.raises(SystemExit):
        cli.main([*command, "--help"])
    epilog = capsys.readouterr().out.split("other ways to upload:\n", 1)[1].splitlines()
    assert [line.strip()[:len(other)] for line, other in zip(epilog, others, strict=True)] == others
    assert all(len(line) <= 100 for line in epilog)


@pytest.mark.parametrize(("argv0", "prog"), [("/home/ann/.local/bin/mx", "mx"), ("C:/Users/ann/bin/mx.exe", "mx"),
                                             ("C:/Users/ann/bin/MX.EXE", "mx"),
                                             ("/home/ann/.local/bin/mintd", "mintd"), ("pytest", "mintd")])
def test_usage_names_the_command_that_was_typed(argv0: str, prog: str, monkeypatch: pytest.MonkeyPatch,
                                                capsys: pytest.CaptureFixture[str]) -> None:
    """`mx` is mintd under a shorter name: run as `mx`, usage lines say `mx`, in a group's help and an error's
    usage too, whatever the case Windows gives the name. The version line says mintd either way.

    Mutation: a fixed `prog="mintd"` -> the two mx cases red."""
    monkeypatch.setattr(sys, "argv", [argv0])
    assert cli.main(["data", "-q"]) == 0
    assert capsys.readouterr().out.startswith(f"usage: {prog} data [-h] ")
    with pytest.raises(SystemExit) as exc:
        cli.main(["data", "pull", "--jobs", "many"])
    assert exc.value.code == 64
    assert capsys.readouterr().err.startswith(f"usage: {prog} data pull [-h] ")
    assert cli.main(["--version", "-q"]) == 0
    assert capsys.readouterr().out == f"mintd {__version__}\n"


def test_data_verify_s_hint_names_no_flag_it_lacks(monkeypatch: pytest.MonkeyPatch,
                                                   capsys: pytest.CaptureFixture[str]) -> None:
    """When dvc fails under `data verify`, the hint used to say "retry with --dvc-arg=-v", a flag `data verify`
    doesn't take (exit 64 for whoever followed it). It names the dvc command to run instead, on a line of its own.

    Mutation: put the old hint back -> red."""
    from mintd._dvc_ops import DvcOpError

    def fails(**_kw: object) -> dict[str, str]:
        raise DvcOpError("boom")

    monkeypatch.setattr(cli.Config, "load", classmethod(lambda cls, *a: None))
    monkeypatch.setattr(cli, "_resolve_dvc_ops", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "data_verify", fails)
    assert cli.main(["data", "verify"]) == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "error: boom" in err and "hint: for DVC's own output, run in the project: hint: dvc status -v" in err
    verify = next(parser for path, parser in _walk(cli._build_parser()) if path == "mintd data verify")
    assert "--dvc-arg" not in verify._option_string_actions and "--dvc-arg" not in err
