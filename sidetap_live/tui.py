"""Textual dashboard.

Textual owns the main thread and POLLS Metrics.snapshot(). Nothing in the
pipeline calls into this module, so --no-tui and the headless tests share one
code path.
"""

from __future__ import annotations

import logging

from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.widgets import Footer, Static

# Private, but the footer key is where the user looks for a toggle's state.
# tests/test_tui.py pins the import, so a Textual release that moves it fails
# the suite.
from textual.widgets._footer import FooterKey

from .metrics import Health, Metrics
from .types import Direction, SessionState

log = logging.getLogger(__name__)

REFRESH_HZ = 10

MARKERS = {Health.OK: "●", Health.RETRYING: "◐", Health.FAILED: "○"}
TITLES = {Direction.IN: "THEM → you", Direction.OUT: "YOU → them"}


def health_marker(health: Health) -> str:
    return MARKERS[health]


def format_lag(seconds: float) -> str:
    return f"{seconds:.1f}s"


def format_ratio(ratio: float | None) -> str:
    """Output audio per second of wall clock. An em dash when unmeasured.

    Never 0: 0 is a real and alarming value here - the model's continuous
    stream has stopped entirely.
    """
    return "—" if ratio is None else f"{ratio:.2f}x"


def format_rotations(total: int, forced: int) -> str:
    """The clean/forced split, not just a count: forced rotations are the
    ones that may have cut a word."""
    if total == 0:
        return "—"
    return f"{total}" if forced == 0 else f"{total} ({forced} forced)"


def format_state(state: SessionState, held_by: str | None = None) -> str:
    # A bare "suspended" beside a lit key was reported as a fault twice.
    if state is SessionState.SUSPENDED and held_by:
        return f"{state.value} ({held_by})"
    return state.value


class SidetapLiveApp(App):
    CSS = """
    Screen { layout: vertical; }
    .pane { border: round $primary; padding: 1 2; height: 1fr; }
    .pane.alarm { border: heavy $error; }
    .title { text-style: bold; }
    /* The text takes whatever the title and the status block leave, which is
       what keeps the status block on the pane's last rows: under the text it
       moved down a row each time a line wrapped, and on an 80x24 terminal a
       full pane pushed it past the border.

       It scrolls, with no scrollbar, so that a pane too small for its text
       gives up the OLDEST lines: refresh_from_metrics keeps it at its end.
       Clipped instead, it would hide the newest words of the translation
       behind rows the pinned status block now takes. */
    .text { height: 1fr; overflow-y: auto; scrollbar-size: 0 0; }
    .status { height: auto; }
    .interim { color: $text-muted; }
    .target { text-style: bold; }
    .stats { color: $text-muted; }
    /* Hidden rather than merely blank on a healthy call: an empty Static is
       still one row tall, and .pane is 1fr, so the row would be taken off
       the transcript lines for the whole call. It wraps rather than clipping
       when shown - the message runs to ~150 characters and the URL at the
       end of it is the actionable part. */
    .error { color: $error; text-style: bold; display: none; }

    /* An engaged toggle. $warning, not $error: $error means something is
       wrong, and bypass and mute are deliberate.

       Both component classes set `color: $text`, because the default key
       foreground is itself amber and would vanish on $warning. */
    FooterKey.-engaged {
        background: $warning;
        .footer-key--key { background: $warning; color: $text; text-style: bold; }
        .footer-key--description { background: $warning; color: $text; text-style: bold; }
    }
    """

    BINDINGS = [
        ("b", "bypass", "Bypass"),
        ("m", "mute", "Mute out"),
        ("f", "flush", "Drop backlog"),
        ("q", "quit_session", "Quit"),
    ]

    def __init__(self, metrics: Metrics, session):
        super().__init__()
        self._metrics = metrics
        self._session = session
        # Latched, not transient: under the TUI logging goes to a file, so a
        # hotkey that failed has nowhere else to be seen.
        self._hotkey_error: str | None = None

    def compose(self) -> ComposeResult:
        for direction in Direction:
            suffix = direction.value
            yield Vertical(
                Static(TITLES[direction], classes="title", id=f"title-{suffix}"),
                # A plain Vertical made scrollable in CSS, not VerticalScroll:
                # that one takes focus, and with it the arrow keys.
                Vertical(
                    Static("", classes="interim", id=f"source-{suffix}"),
                    Static("", classes="target", id=f"target-{suffix}"),
                    classes="text",
                    id=f"text-{suffix}",
                ),
                Vertical(
                    Static("", classes="stats", id=f"stats-{suffix}"),
                    Static("", classes="error", id=f"error-{suffix}"),
                    classes="status",
                    id=f"status-{suffix}",
                ),
                classes="pane",
                id=f"pane-{suffix}",
            )
        yield Footer()

    def on_mount(self) -> None:
        # Deferred: on_mount can fire before compose()'s children finish
        # mounting, and query_one() would race them.
        self.call_after_refresh(self.refresh_from_metrics)
        self.set_interval(1 / REFRESH_HZ, self.refresh_from_metrics)

    def refresh_from_metrics(self) -> None:
        # A tick can land mid-teardown, before the timer is cancelled, where
        # query_one would raise NoMatches.
        if not self.is_running:
            return
        # The signal handler only sets this flag. Without this check
        # App.run() never returns, so shutdown() and router.restore() never
        # run and the call stays silenced. Ctrl-C cannot stand in: Textual
        # clears ISIG, so no SIGINT is delivered.
        if self._session is not None and self._session.stop.is_set():
            self.exit()
            return
        snapshot = self._metrics.snapshot()
        for direction, state in snapshot.directions.items():
            suffix = direction.value
            self.query_one(f"#source-{suffix}", Static).update(state.source)
            self.query_one(f"#target-{suffix}", Static).update(state.target)
            # Deferred by Textual until the new text has been laid out. A
            # pane that fits has nowhere to scroll to and stays as it is.
            self.query_one(f"#text-{suffix}").scroll_end(animate=False)
            # Named, not merely coloured: NO AUDIO (nothing arriving) and
            # DEAD AIR (speech in, nothing out) need different fixes.
            if state.no_audio:
                alarm = "  NO AUDIO ARRIVING"
            elif state.dead_air:
                alarm = "  DEAD AIR"
            elif state.sink_stalled:
                # The model is delivering and the playout thread is stuck in
                # write(): none of the other three describes it, and each
                # would send the user to the wrong fix.
                alarm = "  SINK STALLED"
            elif state.starved:
                # A third name, because the fix differs: the session is up
                # and delivering a fraction of a stream that is meant to be
                # continuous, so it wants replacing, not restarting.
                alarm = "  OUTPUT STALLING"
            elif state.duck_failing:
                # The translation plays; the original is not being muted
                # under it.
                alarm = "  DUCK FAILING"
            else:
                alarm = ""
            held_by = None
            if snapshot.bypassed:
                held_by = "bypass"
            elif direction is Direction.OUT and snapshot.muted_out:
                held_by = "mute"
            self.query_one(f"#stats-{suffix}", Static).update(
                f"session {health_marker(state.session)} "
                f"{format_state(state.session_state, held_by)}   "
                f"backlog {format_lag(state.backlog_s)}   "
                f"offset {format_lag(state.offset_s)}   "
                f"rot {format_rotations(state.rotations, state.forced_rotations)}   "
                f"rate {format_ratio(state.output_ratio)}   "
                f"dropped {format_lag(state.dropped_s)}/{state.capture_dropped}   "
                # Shown beside `dropped`, never added to it: padding carries
                # no speech and runs to hundreds of seconds in a long call,
                # while a non-zero `dropped` means sentences are being cut.
                f"pad {format_lag(state.squelched_s)}"
                f"{alarm}"
            )
            # Verbatim, on its own line. DEAD AIR says the direction is
            # silent; only this says why, and under the TUI the log goes to a
            # file nobody is watching.
            error = self.query_one(f"#error-{suffix}", Static)
            error.display = bool(state.session_error)
            error.update(state.session_error)
            pane = self.query_one(f"#pane-{suffix}")
            pane.set_class(
                state.dead_air
                or state.no_audio
                or state.starved
                or state.sink_stalled
                or state.duck_failing
                or bool(state.session_error),
                "alarm",
            )

        bypassed = "BYPASSED  " if snapshot.bypassed else ""
        # An em dash, not 0%: without webrtcvad this cannot be measured.
        overlap = (
            "—" if snapshot.overlap_pct is None else f"{snapshot.overlap_pct:.0f}%"
        )
        failed = f"{self._hotkey_error} FAILED  " if self._hotkey_error else ""
        self.sub_title = (
            f"{failed}{bypassed}overlap {overlap}  est. ${snapshot.cost_usd:.2f}"
        )

        # Both lamps come from the snapshot, and muted_out is the field
        # action_mute toggles. Painted from playouts[OUT].suppressed - which
        # is `bypassed or muted_out` - bypass lit the mute key too, so `m`
        # under bypass moved nothing on screen.
        self._paint_toggles(
            {"bypass": snapshot.bypassed, "mute": snapshot.muted_out}
        )

    def _paint_toggles(self, engaged: dict[str, bool]) -> None:
        """Light the footer key of a toggle that is currently on.

        Re-applied every tick: Footer rebuilds its keys when bindings change
        and would drop a class set once. Keyed on the binding's action, so
        keys with no toggle state are skipped by the lookup.
        """
        for key in self.query(FooterKey):
            state = engaged.get(key.action)
            if state is not None:
                key.set_class(state, "-engaged")

    def _off_ui_thread(self, work, *, label: str) -> None:
        """Run a hotkey's session work on a worker thread, and survive it.

        Both set_bypass and set_mute_out take Session._lifecycle_lock, and
        set_bypass holds it across pw-dump (timeout 10 s) and up to two
        pw-link calls (5 s each). Inline, the second key blocks the event loop
        for as long as the first runs - no repaint, no hotkey, not even `q` -
        and a frozen loop never polls session.stop, so shutdown() and
        router.restore() never run.

        The try/except is what keeps the app alive: bypass is what you reach
        for when PipeWire is ALREADY misbehaving, which is when pw-dump is
        likeliest to raise, and Textual's run_worker defaults to
        exit_on_error=True - a failed rescue would end the call it was meant
        to rescue. exit_on_error=False is the backstop for what the except
        misses; it is not what the test pins.
        """
        def guarded() -> None:
            try:
                work()
            except Exception:
                log.exception("%s failed", label)
                self._hotkey_error = label

        self.run_worker(
            guarded,
            thread=True,
            group=label,
            name=f"set-{label}",
            exit_on_error=False,
        )

    def action_bypass(self) -> None:
        """Toggle against Metrics, not a local flag that could drift from it."""
        if self._session is None:
            return
        # Read here, on the UI thread, so it matches what the screen showed.
        target = not self._metrics.snapshot().bypassed
        self._off_ui_thread(lambda: self._session.set_bypass(target),
                            label="bypass")

    def action_mute(self) -> None:
        """Stop sending your translated voice, without leaving the call.

        Read from Metrics, NOT playout.suppressed: bypass suppresses the same
        playout, so toggling that would un-suppress OUT mid-bypass.
        """
        if self._session is None:
            return
        target = not self._metrics.snapshot().muted_out
        self._off_ui_thread(lambda: self._session.set_mute_out(target),
                            label="mute")

    def action_flush(self) -> None:
        if self._session is not None:
            for playout in self._session.playouts.values():
                playout.flush()

    def action_quit_session(self) -> None:
        if self._session is not None:
            self._session.stop.set()
        self.exit()


def run_tui(session) -> None:
    SidetapLiveApp(metrics=session.metrics, session=session).run()
