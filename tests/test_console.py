import contextlib
import logging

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


# dvc's stderr as it streams from a failed call: progress, then its error, wrapped as dvc wraps it.
_DVC_STDERR = "Collecting\nERROR: failed to transfer 'ab12' - The specified \nbucket does not exist\n"


def _dvc_failed(reporter: Reporter) -> None:
    with reporter.dvc_error_held():
        reporter.passthrough_stderr(_DVC_STDERR)


@pytest.mark.parametrize("quote", [
    "dvc push failed (exit 1): ERROR: failed to transfer 'ab12' - The specified bucket does not exist",
    "cannot pull data/x: failed to transfer 'ab12' - The specifiedbucket does not exist",
], ids=["push-quotes-all", "pull-drops-the-label-and-joins-lines"])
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


def test_dvc_s_error_shows_before_a_mintd_error_in_its_own_words(capsys):
    """Where mintd words the failure its own way, dvc's words still show, where they streamed:
    users search for them. Mutation: drop the block whatever the next line says -> red."""
    reporter = Reporter(no_color=True)
    _dvc_failed(reporter)
    reporter.error("can't reach the producer's repository", hint="check the URL")
    assert capsys.readouterr().err.splitlines() == [
        "Collecting",
        "ERROR: failed to transfer 'ab12' - The specified",
        "bucket does not exist",
        "error: can't reach the producer's repository",
        "  hint: check the URL",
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
