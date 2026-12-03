from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional
import sys
import logging
import unicodedata
from rich.console import Console
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TaskID,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.status import Status
from rich.text import Text

from .errors import strip_userinfo


def unprintable(c: str) -> bool:
    """A character a terminal acts on or can't print: a control (an escape, a carriage return), a format character
    (a right-to-left override), a lone surrogate (a name's undecodable byte) or a line or paragraph separator."""
    return unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp")


def for_terminal(text: str) -> str:
    """``text`` as mintd shows it: no credentials in a URL (`strip_userinfo`), and each unprintable character but a
    newline and a tab written as Python writes it (``\\x1b``, ``\\u202e``), so a name from the catalog or a file can
    neither repaint the terminal nor reorder a line. Once: the escaped form is all printable."""
    return "".join(c.encode("unicode_escape").decode("ascii") if c not in "\n\t" and unprintable(c) else c
                   for c in strip_userinfo(text))


class _ProgressHandle:
    """What :meth:`Reporter.progress` yields. Callable as ``advance(n_bytes)``
    (so existing callers are unchanged) and additionally carries
    ``set_description(text)`` to relabel the live bar — e.g. a multi-file
    transfer appending a ``N/M files`` completion counter. Both are no-ops in
    the suppressed (json/quiet/empty) case."""

    __slots__ = ("_advance", "_set_desc")

    def __init__(
        self, advance: Callable[[int], None], set_desc: Callable[[str], None]
    ) -> None:
        self._advance = advance
        self._set_desc = set_desc

    def __call__(self, n: int) -> None:
        self._advance(n)

    def set_description(self, text: str) -> None:
        self._set_desc(text)


def _squeezed(text: str) -> str:
    """``text`` without whitespace or dvc's ``ERROR:`` labels, to ask whether a message quotes
    dvc's error: a quote may space dvc's lines otherwise than they printed, and pull's drops the
    first label."""
    return "".join(text.replace("ERROR:", "").split())


class Reporter:
    def __init__(self, *, verbose: int = 0, quiet: int = 0,
                 json_mode: bool = False, no_color: bool = False) -> None:
        self.json_mode = json_mode
        self.level = 1 + verbose - quiet
        # markup=False: every string reaching a Reporter is a MESSAGE, never
        # rich markup. With markup on, rich reads any `[...]` as a style tag and
        # DELETES it -- `[s3]`, `[error]` and a subscription's `[data/final/x]`
        # label all vanished from the user's screen -- and a bracketed token
        # starting with `/` (an absolute --source-path) parses as a closing tag
        # and raises MarkupError, which is not a ValueError and so escapes every
        # CLI handler as a traceback. No caller passes intentional markup
        # (grep-verified), so nothing is lost by turning it off. emoji=False for
        # the same reason: rich swaps a `:warning:` in a message for an emoji
        # even with markup off.
        self._stderr = Console(file=sys.stderr, no_color=no_color, force_terminal=None,
                               markup=False, emoji=False)
        self._stdout = Console(file=sys.stdout, no_color=no_color, force_terminal=None,
                               markup=False, emoji=False)
        self._active_status: Optional[Status] = None
        self._active_progress: Optional[Progress] = None
        self._progress_task_id: Optional[TaskID] = None
        self._status_base: str = ""
        # Per-stream byte buffer for chunk-boundary safety: subprocess
        # output arrives in 256-byte chunks that may split a \r-terminated
        # progress tick in half. Without buffering, the spinner would
        # display the partial start of the next tick ("Updating files:"
        # instead of "Updating files: 23% (700/3090)"). We coalesce chunks
        # until we see a \r or \n boundary.
        self._stderr_buf: str = ""
        # Child stdout held to line boundaries, only while a spinner shares
        # the screen (see `passthrough_stdout`).
        self._stdout_buf: str = ""
        # dvc's error block (`dvc_error_held`): the lines a running dvc call
        # holds back (None while none does), then the block awaiting a line.
        self._holding: Optional[list[str]] = None
        self._held: list[str] = []

    def status(self, msg: str) -> Any:  # context manager
        if self.json_mode or self.level < 1:
            from contextlib import nullcontext
            return nullcontext()
        # Clear any residual partial from the previous subprocess (rare,
        # but possible if a child exited mid-tick or reader thread was
        # slow to drain). Prevents cross-block bleed into the new spinner.
        self._stderr_buf = ""
        self._status_base = msg
        # Text(), not the bare str: rich.Status builds a Spinner, and Spinner
        # calls Text.from_markup UNCONDITIONALLY -- it does not consult the
        # console's markup setting, so markup=False above does not cover this
        # path. A Text instance is used as-is.
        rich_status = self._stderr.status(Text(for_terminal(msg)))
        self._active_status = rich_status
        # Wrap rich.Status in a context manager that ALSO resets
        # ``self._active_status`` on exit. Without the reset, a later
        # ``reporter.progress(...)`` block sees a stale ``_active_status``
        # reference, treats the (already-stopped) spinner as "active",
        # and re-opens it on progress exit — leaving the old label
        # stuck on screen during subsequent subprocess phases.
        outer_self = self

        class _StatusCM:
            def __enter__(self) -> Any:
                rich_status.__enter__()
                return rich_status

            def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
                try:
                    rich_status.__exit__(exc_type, exc, tb)
                finally:
                    # Before the spinner state clears, so the line goes where
                    # the spinner's lines went.
                    outer_self.flush_child_output()
                    outer_self._active_status = None
                    outer_self._status_base = ""

        return _StatusCM()

    def update_status(self, msg: str) -> None:
        """Refresh the active status spinner's label. No-op when status is a
        nullcontext (json_mode / quiet level). Used to phase a multi-step
        operation under one outer ``with reporter.status(...)`` block."""
        if self.json_mode or self._active_status is None:
            return
        self._status_base = msg
        self._set_spinner(msg)

    def _set_spinner(self, text: str) -> None:
        """The ONLY way to write the spinner label — do not call
        ``_active_status.update`` directly.

        ``rich.Status`` builds a ``Spinner``, and ``Spinner`` calls
        ``Text.from_markup`` UNCONDITIONALLY: it never consults the console's
        ``markup`` setting, so the ``markup=False`` above does not cover this
        path. Every label here is user data (a repo name, a ``--source-path``),
        so a bracketed token gets silently deleted and one starting with ``/``
        raises ``MarkupError`` out of whatever verb is running. Centralised
        because the first fix patched one of the three call sites and review
        found the other two.
        """
        if self._active_status is not None:
            self._active_status.update(Text(for_terminal(text)))

    def update_progress_desc(self, msg: str) -> None:
        """Update the active progress widget's description prefix. No-op when
        no progress is active (e.g. json_mode). Lets the fast-sync loop surface
        per-output progress like 'Pulling data/final/carrier.parquet (3/9)...'."""
        if self.json_mode or self._active_progress is None or self._progress_task_id is None:
            return
        self._active_progress.update(self._progress_task_id, description=for_terminal(msg))

    def _line(self, text: str) -> None:
        """A message line to stderr, printed whole however long (soft_wrap):
        messages carry the paths and commands mintd offers, and rich wrapped
        them at the width, after a `/` or between `rm -r` and `--`, so a
        line-by-line copy named another folder."""
        text = for_terminal(text)
        self.show_held(text)
        self._stderr.print(text, soft_wrap=True)

    def info(self, msg: str) -> None:
        if self.level >= 1 and not self.json_mode:
            self._line(msg)

    def success(self, msg: str, *, elapsed_s: Optional[float] = None) -> None:
        if self.json_mode:
            return
        if elapsed_s is not None:
            msg += f" (elapsed: {elapsed_s:.2f}s)"
        self._line(msg)

    def warn(self, msg: str) -> None:
        if not self.json_mode:
            self._line(f"warning: {msg}")

    def error(self, msg: str, *, hint: Optional[str] = None) -> None:
        self._line(f"error: {msg}")
        if hint:
            for line in hint.rstrip("\n").split("\n"):  # a \r or U+2028 is escaped, not a new hint line
                self._line(f"  hint: {line}")

    def result(self, payload: Any, *, pretty: Optional[Callable[[Any], str]] = None) -> None:
        if self.json_mode:
            import json
            sys.stdout.write(strip_userinfo(json.dumps(payload, separators=(",", ":"))) + "\n")
            sys.stdout.flush()
        else:
            # Pretty mode: write to stdout directly (no rich wrapping). The
            # pretty callable has already formatted its output; rich.Console
            # would terminal-width-wrap long lines, breaking --detailed mode.
            text = for_terminal(pretty(payload) if pretty else str(payload))
            sys.stdout.write(text)
            if not text.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()

    def debug(self, msg: str) -> None:
        if self.level >= 2 and not self.json_mode:
            self._line(f"debug: {msg}")

    def passthrough_stdout(self, chunk: str) -> None:
        """Route a raw stdout chunk from a child subprocess.

        Straight to fd 1, so ``mintd ... > log`` keeps it — except while a
        spinner is drawing on the same terminal. rich's Live owns that row,
        so a second writer on fd 1 splices into it and the next repaint
        erases what the child wrote. Then complete lines go through the
        spinner's own console instead.

        Either way only whole lines are printed, with credentials stripped: a
        URL can straddle two reads. A partial line waits for its newline, the
        spinner's stop, or the end of the child's output (`flush_child_output`).
        """
        if not chunk or self.json_mode:
            return
        self._stdout_buf += chunk
        *lines, self._stdout_buf = self._stdout_buf.split("\n")
        for line in lines:
            self._emit_child_stdout(line + "\n")

    def _emit_child_stdout(self, text: str) -> None:
        if (
            self._active_status is None
            or not self._stdout.is_terminal
            or not self._stderr.is_terminal
        ):
            self._stdout.print(strip_userinfo(text), end="", soft_wrap=True, highlight=False, markup=False)
        else:
            self._print_child_line(text.rstrip("\n"))

    def flush_child_output(self) -> None:
        """A child's last line with no newline, on either stream: print it
        now, rather than drop it or glue it to the next child's output."""
        if self._stdout_buf:
            text, self._stdout_buf = self._stdout_buf, ""
            self._emit_child_stdout(text)
        if self._stderr_buf:
            tail, self._stderr_buf = self._stderr_buf, ""
            visible = strip_userinfo(tail[tail.rfind("\r") + 1:].rstrip())
            if visible and not self.json_mode:
                self._child_stderr_line(visible)

    @contextmanager
    def dvc_error_held(self) -> Iterator[None]:
        """Around one dvc call: its error block, from its first ``ERROR:`` line to the end, is held
        back from the live stream. The error mintd raises from a failed call quotes that text, so
        the next line mintd prints drops the block if it quotes it and otherwise shows it first
        (``show_held``): dvc's words show once, and still show where mintd says it its own way.
        ``-v`` streams everything as it comes."""
        if self.level >= 2:
            yield
            return
        self.show_held()
        self._holding = []
        try:
            yield
        finally:
            self._held, self._holding = self._holding, None

    def show_held(self, printing: str = "") -> None:
        """Print dvc's held error block unless ``printing``, the line mintd prints next, quotes it.
        ``main`` calls it last, so a block no line quoted still shows."""
        held, self._held = self._held, []
        if held and _squeezed(for_terminal(" ".join(held))) not in _squeezed(printing):
            for line in held:
                self._stderr.print(line, soft_wrap=True)

    def _child_stderr_line(self, visible: str) -> None:
        if self._holding is not None and (self._holding or visible.startswith("ERROR:")):
            self._holding.append(visible)
            return
        self.show_held()
        self._stderr.print(visible, soft_wrap=True)

    def _print_child_line(self, line: str) -> None:
        # Final state of any \r-overwritten ticks. soft_wrap/highlight off
        # keep a long path on one copy-pasteable row with no color inside it.
        visible = strip_userinfo(line[line.rfind("\r") + 1:].rstrip())
        if visible:
            self._stderr.print(visible, soft_wrap=True, highlight=False)

    def passthrough_stderr(self, chunk: str) -> None:
        """Route a raw stderr chunk from a child subprocess.

        Accumulates chunks into ``self._stderr_buf`` so we never display
        a partial tick whose tail is still in the next chunk:

        1. Drain complete \\n-terminated lines: for each, drop the
           \\r-overwritten history and print only the post-last-\\r final
           state to scrollback. (str.splitlines splits on \\r too, which
           is why we split("\\n") explicitly.)
        2. After draining, the buffer holds only the in-flight (no-\\n)
           tail. Update the spinner with the LAST COMPLETE tick — that's
           the text between the second-to-last and the last \\r. Text
           after the last \\r is partial; it sits in the buffer until the
           next chunk closes it with another \\r or \\n.

        Net UX: spinner reflects a complete, intelligible tick at every
        update (no truncated "Updating files:" without the count) and
        scrollback has one final-state line per phase."""
        if not chunk or self.json_mode:
            return
        self._stderr_buf += chunk
        # Drain complete \n-terminated lines first.
        while "\n" in self._stderr_buf:
            line, _, self._stderr_buf = self._stderr_buf.partition("\n")
            line = line.removesuffix("\r")  # Windows' \r\n: the text after that \r is empty
            visible = line[line.rfind("\r") + 1:] if "\r" in line else line
            visible = strip_userinfo(visible.rstrip())
            if visible:
                self._child_stderr_line(visible)
        # Now buffer has the in-flight tail (no \n). Find the last
        # complete tick — text between the second-to-last \r and the last
        # \r. Anything after the last \r is partial and stays buffered.
        if self._active_status is None or "\r" not in self._stderr_buf:
            return
        last_r = self._stderr_buf.rfind("\r")
        before_last_r = self._stderr_buf[:last_r]
        if "\r" in before_last_r:
            second_last_r = before_last_r.rfind("\r")
            complete_tick = before_last_r[second_last_r + 1:]
        else:
            # Only one \r in buffer — text before it is a complete tick.
            complete_tick = before_last_r
        complete_tick = complete_tick.rstrip()
        if not complete_tick:
            return
        if self._status_base:
            self._set_spinner(f"{self._status_base}  {complete_tick}")
        else:
            self._set_spinner(complete_tick)

    @contextmanager
    def progress(self, total: int, *, desc: str) -> Iterator[_ProgressHandle]:
        """Determinate progress bar via ``rich.Progress``. Yields a
        ``_ProgressHandle`` — call it as ``advance(n_bytes)`` and/or
        ``.set_description(text)`` to relabel the bar mid-transfer.

        Suspends the active spinner (``self._active_status``) for the
        duration so the bar and the spinner don't fight for the terminal
        line; resumes the spinner on exit.

        Returns a nullcontext-style no-op (yielding a callable that does
        nothing) when ``json_mode``, quiet mode (``level < 1``), or
        ``total <= 0`` (empty/no-data repo).

        Single-active per Reporter — nesting is not supported (no current
        caller nests; would corrupt ``_active_status`` tracking)."""
        if self.json_mode or self.level < 1 or total <= 0:
            yield _ProgressHandle(lambda _n: None, lambda _t: None)
            return
        had_status = self._active_status is not None
        base = self._status_base
        if had_status and self._active_status is not None:
            self._active_status.stop()
            self._active_status = None
        prog = Progress(
            TextColumn("{task.description}", style="progress.description", markup=False),  # a path, never markup
            BarColumn(),
            DownloadColumn(),
            TransferSpeedColumn(),
            TimeRemainingColumn(),
            console=self._stderr,
            transient=True,  # bar erased on exit; scrollback stays clean
        )
        task_id = prog.add_task(for_terminal(desc), total=total)
        self._active_progress = prog
        self._progress_task_id = task_id

        def advance(n: int) -> None:
            prog.update(task_id, advance=n)

        def set_desc(text: str) -> None:
            prog.update(task_id, description=for_terminal(text))

        try:
            with prog:
                yield _ProgressHandle(advance, set_desc)
        finally:
            self._active_progress = None
            self._progress_task_id = None
            if had_status:
                # Reset the chunk buffer (matches status() entry behavior)
                # so any in-flight tail from pre-progress doesn't bleed in.
                self._stderr_buf = ""
                self._status_base = base
                # Text(), like status() and _set_spinner: this REBUILDS the
                # spinner, so it is a Spinner construction site and parses
                # markup just like the others.
                self._active_status = self._stderr.status(Text(for_terminal(base)))
                self._active_status.start()

    def install_log_bridge(self) -> None:
        lg = logging.getLogger("mintd")
        self._prev_propagate = lg.propagate
        self._prev_level = lg.level
        self._log_handler = _ReporterLogHandler(self)
        lg.addHandler(self._log_handler)
        lg.propagate = False
        lg.setLevel(logging.DEBUG)

    def uninstall_log_bridge(self) -> None:
        lg = logging.getLogger("mintd")
        if hasattr(self, "_log_handler"):
            lg.removeHandler(self._log_handler)
            # Restore prior state so subsequent uses (e.g. pytest caplog) work.
            if hasattr(self, "_prev_propagate"):
                lg.propagate = self._prev_propagate
            if hasattr(self, "_prev_level"):
                lg.setLevel(self._prev_level)

class _ReporterLogHandler(logging.Handler):
    def __init__(self, reporter: Reporter) -> None:
        super().__init__()
        self.reporter = reporter

    def emit(self, record: logging.LogRecord) -> None:
        msg = self.format(record)
        if record.levelno >= logging.ERROR:
            self.reporter.error(msg)
        elif record.levelno >= logging.WARNING:
            self.reporter.warn(msg)
        elif record.levelno >= logging.INFO:
            self.reporter.info(msg)
        else:
            self.reporter.debug(msg)
