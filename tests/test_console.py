import contextlib
import json
import logging
import unicodedata

import pytest

from mintd._console import Reporter

def test_reporter_json_suppression(capsys):
    reporter = Reporter(json_mode=True)
    reporter.info("should not show")
    reporter.status("should not show")
    out, err = capsys.readouterr()
    assert out == ""
    assert err == ""

def test_reporter_error_format(capsys):
    reporter = Reporter(no_color=True)
    reporter.error("bad thing", hint="try this")
    _, err = capsys.readouterr()
    assert "error: bad thing" in err
    assert "hint: try this" in err

def test_reporter_result_json(capsys):
    reporter = Reporter(json_mode=True)
    reporter.result({"a": 1})
    out, _ = capsys.readouterr()
    assert out == '{"a":1}\n'

def test_reporter_log_bridge(capsys):
    reporter = Reporter()
    reporter.install_log_bridge()
    lg = logging.getLogger("mintd")
    lg.info("log message")
    _, err = capsys.readouterr()
    assert "log message" in err
    reporter.uninstall_log_bridge()


# ---------- slice 26: Reporter.progress widget --------------------------


def test_progress_yields_advance_callable(capsys):
    """Happy path: the context manager yields a callable that accepts
    integer byte counts without error."""
    reporter = Reporter(no_color=True)
    with reporter.progress(100, desc="x") as adv:
        adv(50)
        adv(50)
    # No assertion on output bytes — rich renders to stderr but the
    # transient bar erases on exit; capsys may or may not catch frames.


def test_progress_handle_supports_set_description(capsys):
    """The yielded handle is callable as advance(n) AND carries
    set_description(text) so a multi-file transfer can relabel the live bar."""
    reporter = Reporter(no_color=True)
    with reporter.progress(100, desc="x") as adv:
        adv(50)
        adv.set_description("x · 1/2 file(s)")  # must not raise
        adv(50)


def test_progress_suppressed_in_json_mode(capsys):
    """``--json`` mode: no rendering, yields a no-op handle whose advance() and
    set_description() are both inert."""
    reporter = Reporter(json_mode=True)
    with reporter.progress(100, desc="x") as adv:
        adv(50)
        adv.set_description("x · 1/1 file(s)")  # no-op, must not raise
    out, err = capsys.readouterr()
    assert out == ""
    assert err == ""


def test_progress_suppressed_when_total_zero(capsys):
    """``total=0`` (empty/all-cached repo): no rendering, yields no-op."""
    reporter = Reporter(no_color=True)
    with reporter.progress(0, desc="x") as adv:
        adv(0)
    _, err = capsys.readouterr()
    assert err == ""


def test_progress_suspends_and_resumes_active_status():
    """Opening progress inside an active status block suspends the status
    for the duration; resumes on exit with the same base text."""
    reporter = Reporter(no_color=True)
    # Open a status (slice 25 spinner machinery)
    with reporter.status("Cloning foo..."):
        before_status = reporter._active_status
        assert before_status is not None
        # Now enter progress — should suspend status
        with reporter.progress(100, desc="pulling") as adv:
            assert reporter._active_status is None
            adv(50)
        # After progress exits, status should be resumed (new Status instance)
        assert reporter._active_status is not None
        assert reporter._status_base == "Cloning foo..."


# ---------- slice 36: update_status + update_progress_desc -----------------


def test_reporter_update_status_updates_label():
    """Pattern C: update_status mutates the active status spinner's label."""
    reporter = Reporter(no_color=True)
    with reporter.status("A"):
        assert reporter._status_base == "A"
        reporter.update_status("B")
        assert reporter._status_base == "B"


def test_reporter_update_status_noop_in_json_mode():
    reporter = Reporter(json_mode=True)
    # status() returns a nullcontext; update_status must not blow up
    with reporter.status("A"):
        reporter.update_status("B")  # silent no-op
    assert reporter._active_status is None


def test_reporter_update_status_noop_when_no_active_status():
    reporter = Reporter(no_color=True)
    reporter.update_status("X")  # no active status; must be silent no-op
    assert reporter._active_status is None


def test_reporter_update_progress_desc_updates_description():
    """Pattern D: update_progress_desc changes the active Progress task's desc."""
    reporter = Reporter(no_color=True)
    with reporter.progress(100, desc="A") as adv:
        assert reporter._active_progress is not None
        assert reporter._progress_task_id is not None
        reporter.update_progress_desc("B")
        # Rich Progress tasks are accessible via the underlying Progress
        task = reporter._active_progress.tasks[0]
        assert task.description == "B"
        adv(10)


def test_reporter_update_progress_desc_noop_when_no_active_progress():
    reporter = Reporter(no_color=True)
    reporter.update_progress_desc("X")  # no active progress; silent no-op


def test_reporter_update_progress_desc_noop_in_json_mode():
    reporter = Reporter(json_mode=True)
    with reporter.progress(100, desc="A") as adv:
        reporter.update_progress_desc("B")  # silent no-op
        adv(10)


def test_reporter_status_resets_active_status_on_exit():
    """Regression: `with reporter.status(...)` must reset
    ``_active_status`` to None on exit. Otherwise a subsequent
    ``reporter.progress(...)`` block sees the stale reference,
    treats the already-stopped spinner as 'still active', and
    re-opens it on progress exit — leaving the old label stuck
    during downstream subprocess phases.

    Manifested in `mintd data clone` as the spinner showing
    'Cloning <name> repository...' during dvc checkout / trailing
    dvc pull even though the git-clone phase had long finished."""
    reporter = Reporter(no_color=True)
    with reporter.status("Cloning foo repository..."):
        assert reporter._active_status is not None
    # Critical: status closed → reference must be cleared.
    assert reporter._active_status is None
    assert reporter._status_base == ""
    # And progress opened after the status closes does NOT think a
    # status was active (so it won't re-open one on exit).
    with reporter.progress(100, desc="pulling") as adv:
        adv(10)
    assert reporter._active_status is None


# --- Reporter must not interpret messages as rich markup ---------------------
# Every string reaching a Reporter is a MESSAGE. With rich markup on, any
# `[...]` token is read as a style tag and DELETED, and one starting with `/`
# raises MarkupError -- which is not a ValueError, so it escapes every CLI
# handler as a traceback. Found by P5: `enclave pull`'s per-subscription label
# is `[<source_path>]`, and `--source-path` is stored verbatim with no
# validation, so both halves were reachable from the CLI.
#
# These assert on what rich would RENDER, not on Reporter's own `_status_base`
# copy of the string -- the pre-existing label test checks the latter, which is
# exactly why the defect was invisible to it.


def _rendered_status(reporter):
    return reporter._active_status.renderable.text.plain


def test_status_label_keeps_bracketed_text():
    reporter = Reporter(no_color=True)
    with reporter.status("start"):
        reporter.update_status("Fetching a [data/final/x]... (1/2)")
        assert _rendered_status(reporter) == "Fetching a [data/final/x]... (1/2)"


def test_status_label_survives_an_absolute_path():
    """`mintd enclave add P --source-path /mnt/x` is accepted, so `[/mnt/x]`
    reaches the spinner and rich reads it as a closing tag."""
    reporter = Reporter(no_color=True)
    with reporter.status("start"):
        reporter.update_status("Fetching a [/mnt/x]... (1/2)")
        assert _rendered_status(reporter) == "Fetching a [/mnt/x]... (1/2)"


def test_status_opens_with_a_bracketed_label():
    reporter = Reporter(no_color=True)
    with reporter.status("Fetching a [/mnt/x]..."):
        assert _rendered_status(reporter) == "Fetching a [/mnt/x]..."


def test_messages_keep_bracketed_text(capsys):
    """info/warn/error go through Console.print, which honours markup=False."""
    reporter = Reporter(no_color=True)
    reporter.info("uploaded via [s3] to [/bucket/key]")
    reporter.warn("subscription [data/final/x] is stale")
    reporter.error("'a' has 2 subscriptions: [data/final/x], <primary>")
    err = capsys.readouterr().err
    assert "[s3]" in err
    assert "[/bucket/key]" in err
    assert err.count("[data/final/x]") == 2


LINE = "Importing 'data/final' -> 'data/imports/x/data/final'"


@pytest.mark.parametrize(
    "spinner,stdout_tty,stderr_tty,to_stderr",
    [
        # One screen with a spinner drawing on it: a second writer on fd 1
        # splices into the spinner row and the next repaint erases it.
        (True, True, True, True),
        (False, True, True, False),
        # `> log`: nothing to splice into, and the file keeps the line.
        (True, False, True, False),
        # `2> log`: the spinner draws nowhere the line could land.
        (True, True, False, False),
    ],
    ids=["spinner-on-shared-tty", "no-spinner", "stdout-redirected", "stderr-redirected"],
)
def test_child_stdout_leaves_fd1_only_when_it_would_splice(
    capsys, monkeypatch, spinner, stdout_tty, stderr_tty, to_stderr
):
    reporter = Reporter(no_color=True)
    monkeypatch.setattr(reporter._stdout, "_force_terminal", stdout_tty)
    monkeypatch.setattr(reporter._stderr, "_force_terminal", stderr_tty)
    with reporter.status("Working...") if spinner else contextlib.nullcontext():
        # Chunks, not lines: split mid-path, and a last line with no newline.
        reporter.passthrough_stdout(LINE[:15])
        reporter.passthrough_stdout(LINE[15:] + "\nno newline")
        reporter.flush_child_output()  # run_streaming's call once the child's output ends
    out, err = capsys.readouterr()
    if to_stderr:
        assert out == ""
        assert LINE in err
        assert "no newline" in err
    else:
        assert out == LINE + "\nno newline"
        assert "data/imports" not in err


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_child_output_never_prints_a_urls_credentials(capsys, stream):
    """dvc echoes the catalog URL it was given. Reads come in 256-byte chunks,
    so the token can straddle two of them. Mutation: print a child's line
    without `strip_userinfo` -> red."""
    reporter = Reporter(no_color=True)
    line = "ERROR: failed to import - SCM error: Failed to clone repo 'http://alice:s3cr3tTOKEN@host/priv.git'\n"
    cut = line.index("s3cr3t") + 3
    send = getattr(reporter, f"passthrough_{stream}")
    send(line[:cut])
    send(line[cut:])
    reporter.flush_child_output()
    out, err = capsys.readouterr()
    assert "s3cr3t" not in out + err
    assert "http://host/priv.git" in out + err


def test_results_never_print_a_urls_credentials(capsys):
    """`data list --imported` and `data import --json` show the pointer's repo URL."""
    payload = {"producer_repo": "https://x-access-token:s3cr3tTOKEN@github.com/org/r"}
    Reporter(json_mode=True).result(payload)
    Reporter().result(payload, pretty=lambda p: f"from {p['producer_repo']}")
    out = capsys.readouterr().out
    assert "s3cr3t" not in out and out.count("https://github.com/org/r") == 2


def test_under_a_spinner_child_output_is_stripped_and_flushed_on_exit(capsys, monkeypatch):
    """The default interactive run: dvc's stdout goes through the spinner's own
    console, and its last line (no newline) is printed when the spinner stops.
    Mutation: drop `strip_userinfo` from `_print_child_line`, or the spinner
    exit's flush -> red."""
    reporter = Reporter(no_color=True)
    monkeypatch.setattr(reporter._stdout, "_force_terminal", True)
    monkeypatch.setattr(reporter._stderr, "_force_terminal", True)
    with reporter.status("Importing..."):
        reporter.passthrough_stdout("Importing 'data/final (http://alice:s3cr3tTOKEN@host/priv.git)'")
    out, err = capsys.readouterr()
    assert "s3cr3tTOKEN" not in out + err
    assert "Importing 'data/final (http://host/priv.git)'" in err


def test_every_message_line_prints_whole(capsys, monkeypatch):
    """rich wrapped them at the width: `rm -r` on one line and `--` on the
    next, a long path broken after a `/`, so a line-by-line copy named an
    ancestor folder. Every message line goes through one print. Mutation:
    drop its soft_wrap -> red."""
    monkeypatch.setenv("COLUMNS", "80")
    path = "data/imports/" + "/".join(["a_folder_with_a_long_name"] * 5)
    reporter = Reporter(no_color=True)
    reporter.error(f"the folder {path} now holds files", hint=f"if this is a folder it left, not yours: rm -r -- {path}")
    reporter.warn(f"before re-running: rm -r -- {path}")
    reporter.info(f"  fetch it with: mintd share get {path}")
    reporter.success(f"imported into {path}")
    lines = capsys.readouterr().err.splitlines()
    assert lines == [
        f"error: the folder {path} now holds files",
        f"  hint: if this is a folder it left, not yours: rm -r -- {path}",
        f"warning: before re-running: rm -r -- {path}",
        f"  fetch it with: mintd share get {path}",
        f"imported into {path}",
    ]


# dvc's stderr as it streams from a failed call: progress, then its error over two lines.
_DVC_STDERR = "Collecting\nERROR: failed to transfer 'ab12' - The specified \nbucket does not exist\n"


def _dvc_failed(reporter: Reporter, eol: str = "\n") -> None:
    with reporter.dvc_error_held():
        reporter.passthrough_stderr(_DVC_STDERR.replace("\n", eol))


@pytest.mark.parametrize("quote", [
    "dvc push failed (exit 1): ERROR: failed to transfer 'ab12' - The specified bucket does not exist",
    "cannot pull data/x: failed to transfer 'ab12' - The specifiedbucket does not exist",
], ids=["push-quotes-all", "pull-drops-the-label-spaced-otherwise"])
def test_dvc_s_error_shows_once_inside_the_mintd_error_that_quotes_it(capsys, quote):
    """A plain run streamed dvc's error as it came, then mintd's error quoted it: the reason twice.
    Mutation: never hold dvc's error, or show it whatever the next line says -> red."""
    reporter = Reporter(no_color=True)
    _dvc_failed(reporter)
    reporter.error(quote)
    reporter.show_held()
    err = capsys.readouterr().err
    assert err.count("failed to transfer") == 1, err
    assert err.startswith("Collecting\nerror: "), err


@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["lf", "crlf-as-windows-writes-it"])
def test_dvc_s_error_shows_before_a_mintd_error_in_its_own_words(capsys, eol):
    """Where mintd words the failure its own way, dvc's words still show, where they streamed:
    users search for them. On Windows each line ends in \\r\\n, and the text after its last \\r was
    empty, so every line dvc wrote vanished. Mutations: drop the block whatever the next line says
    -> red; drop passthrough_stderr's removesuffix("\\r") -> red (crlf)."""
    reporter = Reporter(no_color=True)
    _dvc_failed(reporter, eol)
    reporter.error("can't reach the producer's repository", hint="check the URL")
    assert capsys.readouterr().err.splitlines() == [
        "Collecting",
        "ERROR: failed to transfer 'ab12' - The specified",
        "bucket does not exist",
        "error: can't reach the producer's repository",
        "  hint: check the URL",
    ]


def test_a_dvc_error_shows_before_the_next_dvc_call_holds_its_own(capsys):
    """Two failed dvc calls with no mintd line between: the first one's error shows when the second
    starts, rather than being replaced by the second's. Mutations: drop the earlier block, or skip
    the `show_held` that starts `dvc_error_held` -> red."""
    reporter = Reporter(no_color=True)
    _dvc_failed(reporter)
    with reporter.dvc_error_held():
        reporter.passthrough_stderr("ERROR: failed to transfer 'cd34'\n")
    reporter.show_held()  # as main does at exit
    assert capsys.readouterr().err.splitlines() == [
        "Collecting",
        "ERROR: failed to transfer 'ab12' - The specified",
        "bucket does not exist",
        "ERROR: failed to transfer 'cd34'",
    ]


def test_another_child_s_line_after_a_failed_dvc_call_prints_after_its_error(capsys):
    """A line another child writes after a failed dvc call, outside any hold, prints after dvc's
    error, in the order they came. Mutation: print the line without showing the held block
    first -> red."""
    reporter = Reporter(no_color=True)
    _dvc_failed(reporter)
    reporter.passthrough_stderr("fatal: repository not found\n")
    reporter.show_held()  # as main does at exit
    assert capsys.readouterr().err.splitlines() == [
        "Collecting",
        "ERROR: failed to transfer 'ab12' - The specified",
        "bucket does not exist",
        "fatal: repository not found",
    ]


def test_dvc_s_error_no_line_quoted_shows_when_mintd_exits(capsys, monkeypatch):
    """A dvc failure mintd lets pass, with nothing printed after it, still shows dvc's words.
    Mutation: drop `show_held` from main's exit -> red."""
    from mintd import cli

    def handler(args):
        _dvc_failed(args._reporter)
        return 0

    monkeypatch.setattr(cli, "_handle_data_push", handler)
    assert cli.main(["data", "push"]) == 0
    assert "ERROR: failed to transfer 'ab12'" in capsys.readouterr().err


@pytest.mark.parametrize("kwargs, live", [({"verbose": 1}, True), ({"json_mode": True}, False)],
                         ids=["-v-streams-it", "--json-prints-none"])
def test_dvc_s_error_under_v_and_json_is_as_before(capsys, kwargs, live):
    """`-v` shows dvc's output as it comes; `--json` shows none of it. Mutation: hold under -v -> red."""
    reporter = Reporter(no_color=True, **kwargs)
    with reporter.dvc_error_held():
        reporter.passthrough_stderr(_DVC_STDERR)
        assert ("ERROR: failed to transfer" in capsys.readouterr().err) is live
    reporter.show_held()
    assert capsys.readouterr().err == ""


# ---------- an unprintable character, wherever the Reporter prints it ---------
# An escape that clears the screen and a right-to-left override, as a name from the catalog or a file can hold them.

_BAD = "a\x1b[2Jb\u202ec"
_SHOWN = "a\\x1b[2Jb\\u202ec"


@pytest.mark.parametrize(("say", "line"), [
    (lambda r: r.info(_BAD), _SHOWN),
    (lambda r: r.success(_BAD), _SHOWN),
    (lambda r: r.warn(_BAD), f"warning: {_SHOWN}"),
    (lambda r: r.error(_BAD), f"error: {_SHOWN}"),
    (lambda r: r.error("x", hint=_BAD), f"  hint: {_SHOWN}"),
    (lambda r: r.debug(_BAD), f"debug: {_SHOWN}"),
    (lambda r: logging.getLogger("mintd.x").warning(_BAD), f"warning: {_SHOWN}"),
], ids=["info", "success", "warn", "error", "hint", "debug", "log"])
def test_a_message_shows_an_escape_and_an_override_escaped(capsys, say, line):
    """(1) Every message line, a logged one included. Mutation: print the line's text as it is -> red."""
    reporter = Reporter(verbose=1, no_color=True)
    reporter.install_log_bridge()
    try:
        say(reporter)
    finally:
        reporter.uninstall_log_bridge()
    err = capsys.readouterr().err
    assert line in err.splitlines()
    assert "\x1b" not in err and "\u202e" not in err


def test_a_message_keeps_its_own_newlines_and_tabs(capsys):
    """The lines and indents of a message are mintd's own, and a hint's last newline ends it. Mutations: escape a
    newline and a tab too; print an empty hint line after the last newline -> red."""
    Reporter(no_color=True).error("two\tcolumns\nsecond line", hint="first\n\tindented\n")
    err = capsys.readouterr().err
    assert [line.split()[-1] for line in err.splitlines()] == ["columns", "line", "first", "indented"]
    assert "\\n" not in err and "\\t" not in err


@pytest.mark.parametrize(("char", "category"), [
    ("\x1b", "Cc"), ("\u202e", "Cf"), ("\u200d", "Cf"), ("\ud800", "Cs"), ("\u2028", "Zl"), ("\u2029", "Zp"),
], ids=["escape", "right-to-left-override", "zero-width-joiner", "lone-surrogate", "line-separator",
        "paragraph-separator"])
def test_each_kind_of_character_a_terminal_acts_on_is_escaped(capsys, char, category):
    """A control, a format character, a lone surrogate (a name's undecodable byte), a line and a paragraph
    separator, as `data._unprintable` reads them. A zero-width joiner is a format character too, so an emoji
    it joins prints with `\\u200d` in it. Mutation: drop any one category -> red."""
    assert unicodedata.category(char) == category
    Reporter(no_color=True).warn(f"a{char}b")
    assert capsys.readouterr().err == f"warning: a{char.encode('unicode_escape').decode('ascii')}b\n"


@pytest.mark.parametrize("char", ["\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"],
                         ids=["CR", "VT", "FF", "FS", "GS", "RS", "NEL", "LS", "PS"])
def test_a_hint_is_split_into_lines_only_at_a_newline(capsys, char):
    """`str.splitlines` splits at each of these too, so one name in a hint made a second `hint:` line. Each prints
    escaped, in the one line. Mutation: split the hint with `splitlines` -> red."""
    Reporter(no_color=True).error("x", hint=f"a{char}b")
    assert capsys.readouterr().err.splitlines() == ["error: x", f"  hint: a{char.encode('unicode_escape').decode('ascii')}b"]


@pytest.mark.parametrize("text", ["[link=https://example.com]x[/link]", "[conceal]secret[/conceal]", "data/[/x].csv"],
                         ids=["link", "conceal", "closing-tag"])
def test_text_that_reads_as_rich_markup_prints_as_typed(capsys, text):
    """A name can read as rich markup: `[link=…]` writes an OSC 8 hyperlink, `[conceal]` hides what follows, and a
    closing tag with no opening one raises MarkupError. A message line, a result, the spinner label and the
    progress description each show it as typed. Mutations: parse the progress description as markup, as
    `TextColumn` does by default; read the spinner label or the message console as markup -> red."""
    reporter = Reporter(no_color=True)
    reporter.warn(text)
    reporter.result({}, pretty=lambda _: text)
    with reporter.status(text):
        assert _rendered_status(reporter) == text
    with reporter.progress(10, desc=text):
        progress = reporter._active_progress
        shown = progress.columns[0].render(progress.tasks[0])
        assert (shown.plain, shown.spans) == (text, [])
    out, err = capsys.readouterr()
    assert out == f"{text}\n"
    assert f"warning: {text}" in err.splitlines()


def test_a_pretty_result_shows_an_escape_and_an_override_escaped(capsys):
    """(2) A result's text, written to stdout as the verb formats it, keeps its newlines and tabs.
    Mutation: write the text as it is -> red."""
    Reporter(no_color=True).result({}, pretty=lambda _: f"{_BAD}\n\tnext")
    assert capsys.readouterr().out == f"{_SHOWN}\n\tnext\n"


def test_a_json_result_is_escaped_once_by_json(capsys):
    """--json: json.dumps writes the two characters as \\u001b and \\u202e, which a reader decodes back to them.
    Escaping them before json.dumps too would hand the reader the text `\\x1b`. Mutation: escape the payload's
    strings before json.dumps -> red."""
    Reporter(json_mode=True).result({"message": _BAD})
    out = capsys.readouterr().out
    assert out == '{"message":"a\\u001b[2Jb\\u202ec"}\n'
    assert json.loads(out) == {"message": _BAD}


def test_a_spinner_label_shows_an_escape_and_an_override_escaped():
    """(3) The label status() opens with, the one a progress bar's end puts back, and the one update_status() sets.
    Mutation: drop the escape from any one of the three -> red."""
    reporter = Reporter(no_color=True)
    with reporter.status(_BAD):
        assert _rendered_status(reporter) == _SHOWN
        with reporter.progress(10, desc="x") as advance:
            advance(10)
        assert _rendered_status(reporter) == _SHOWN
        reporter.update_status("b" + _BAD)
        assert _rendered_status(reporter) == "b" + _SHOWN


def test_a_progress_description_shows_an_escape_and_an_override_escaped():
    """(4) The description progress() opens with, and the ones its handle and update_progress_desc() set.
    Mutation: drop the escape from any one of the three -> red."""
    reporter = Reporter(no_color=True)
    with reporter.progress(10, desc=_BAD) as handle:
        assert reporter._active_progress.tasks[0].description == _SHOWN
        handle.set_description("b" + _BAD)
        assert reporter._active_progress.tasks[0].description == "b" + _SHOWN
        reporter.update_progress_desc("c" + _BAD)
        assert reporter._active_progress.tasks[0].description == "c" + _SHOWN


def test_a_childs_stderr_lines_print_whole(capsys, monkeypatch):
    """A child's stderr line, drained at its newline or flushed at the child's end without one, prints on one line
    however long, as a message line does. Mutation: drop either print's soft_wrap -> red."""
    monkeypatch.setenv("COLUMNS", "80")
    path = "data/imports/" + "/".join(["a_folder_with_a_long_name"] * 5)
    reporter = Reporter(no_color=True)
    reporter.passthrough_stderr(f"fetched {path}\nlast {path}")
    reporter.flush_child_output()
    assert capsys.readouterr().err.splitlines() == [f"fetched {path}", f"last {path}"]

