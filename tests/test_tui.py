import asyncio
import contextlib
import html

import pytest
from textual.widgets._footer import FooterKey

from sidetap_live.metrics import Health, Metrics
from sidetap_live.tui import (
    REFRESH_HZ,
    SidetapLiveApp,
    Tail,
    format_lag,
    format_rotations,
    format_state,
    health_marker,
)
from sidetap_live.types import Direction, SessionState
from tests.conftest import FakeSessionFactory, build_session


def test_markers_distinguish_the_three_states():
    assert len({health_marker(h) for h in Health}) == 3


def test_rotations_show_the_clean_forced_split():
    """The split is what says whether the pause assumption survived contact."""
    assert format_rotations(0, 0) == "—"
    assert format_rotations(5, 0) == "5"
    assert format_rotations(5, 2) == "5 (2 forced)"


def test_lag_is_one_decimal():
    assert format_lag(1.234) == "1.2s"


@pytest.mark.asyncio
async def test_the_pane_shows_both_transcription_streams():
    metrics = Metrics()
    metrics.append_text(Direction.IN, source="privet", target="hello")
    metrics.set_backlog_s(Direction.IN, 0.4)
    metrics.set_session_state(Direction.IN, SessionState.RUNNING)

    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        from textual.widgets import Static

        assert "privet" in str(app.query_one("#source-in", Static).content)
        assert "hello" in str(app.query_one("#target-in", Static).content)
        assert "0.4s" in str(app.query_one("#stats-in", Static).content)


@pytest.mark.asyncio
async def test_overlap_and_cost_are_in_the_subtitle():
    metrics = Metrics()
    metrics.set_overlap_pct(12.5)
    metrics.add_cost(1.23)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "overlap 12%" in app.sub_title
        assert "$1.23" in app.sub_title


@pytest.mark.asyncio
async def test_the_tui_exits_when_the_session_is_stopped_from_outside():
    """SIGTERM must be able to end the call.

    run_session()'s signal handler does nothing but `session.stop.set()`.
    _run_headless polls that flag; the TUI did not, so App.run() never
    returned, run_session()'s `finally: session.shutdown()` never ran, and
    router.restore() never ran either - leaving the user's call routed
    through the duck and silenced until somebody pressed a key.

    Ctrl-C cannot stand in for this: Textual clears the terminal's ISIG flag
    while it owns the screen, so no SIGINT is delivered at all.
    """
    import threading

    class StoppableSession:
        def __init__(self):
            self.metrics = Metrics()
            self.stop = threading.Event()

    session = StoppableSession()
    app = SidetapLiveApp(metrics=session.metrics, session=session)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.is_running

        session.stop.set()            # what handle_signal does, and all it does

        # Wait for the refresh timer rather than assuming a fixed number of
        # frames: it runs at REFRESH_HZ, so two pauses are not guaranteed to
        # contain a tick and the assertion below would flake under load.
        for _ in range(50):
            await pilot.pause()
            if not app.is_running:
                break
            await asyncio.sleep(1 / REFRESH_HZ)

        assert not app.is_running, (
            "the TUI ignored session.stop, so shutdown() and router.restore() "
            "would never run"
        )


@pytest.mark.asyncio
async def test_bypass_does_not_run_graph_work_on_the_ui_thread():
    """`b` is the escape hatch, reached for when things are already wrong.

    set_bypass reaches _link_real_mic, which takes a pw-dump snapshot
    (timeout 10 s) and one or two pw-link calls (5 s each). Run inline in the
    action handler that froze the whole dashboard - no repaint, no other key,
    not even `q` - for up to ~20 s if PipeWire was slow, which is exactly
    when it would be slow.
    """
    import threading

    started = threading.Event()
    finished = threading.Event()
    release = threading.Event()

    class SlowSession:
        def __init__(self):
            self.metrics = Metrics()
            self.stop = threading.Event()

        def set_bypass(self, value):
            started.set()
            release.wait(30.0)         # stands in for a slow pw-dump
            finished.set()

    session = SlowSession()
    app = SidetapLiveApp(metrics=session.metrics, session=session)
    async with app.run_test() as pilot:
        await pilot.pause()

        app.action_bypass()
        # The wait above is long on purpose: the assertion is that the work
        # has NOT completed, so a short timeout lets the worker finish by
        # itself under load and the test fails for a reason it is not about.
        assert not finished.is_set(), "set_bypass ran inline on the UI thread"

        # Yield to the loop so the worker can be scheduled - blocking on a
        # threading.Event here would stop the very loop that starts it.
        for _ in range(100):
            if started.is_set():
                break
            await pilot.pause()
            await asyncio.sleep(0.01)

        assert started.is_set(), "the bypass work never started"
        release.set()


@pytest.mark.asyncio
async def test_unmeasurable_overlap_shows_a_dash_not_zero_percent():
    metrics = Metrics()
    metrics.set_overlap_pct(None)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "overlap —" in app.sub_title
        assert "0%" not in app.sub_title


def engaged_keys(app) -> set[str]:
    """Footer keys currently lit, named by the action each one triggers."""
    return {key.action for key in app.query(FooterKey) if key.has_class("-engaged")}


@contextlib.contextmanager
def live_session(args, ports):
    """A real Session, set up and always shut down.

    setup() opens the transcript's long-lived append handle, starts a pw-cat
    sink per direction and engages the router; without the shutdown these
    tests leak all three and leave the graph rewired. The caller must let this
    close AFTER `app.run_test()`: shutdown() sets session.stop, which makes the
    next tick call app.exit().
    """
    session = build_session(args, ports, sessions=FakeSessionFactory())
    session.setup()
    try:
        yield session
    finally:
        session.shutdown()


@pytest.mark.asyncio
async def test_bypass_does_not_light_the_mute_key(session_args, fake_ports):
    """The two toggles are separate latches and the footer must say so.

    Bypass suppresses the OUT playout, and the footer used to be painted from
    `playouts[OUT].suppressed` - which is `bypassed or muted_out`. So pressing
    `b` lit `Mute out` as well, while metrics.muted_out was still False: the
    lamp and the key that toggles it were reading different fields.
    """
    with live_session(session_args, fake_ports) as session:
        app = SidetapLiveApp(metrics=session.metrics, session=session)
        async with app.run_test() as pilot:
            await pilot.pause()
            session.set_bypass(True)
            app.refresh_from_metrics()
            await pilot.pause()

            assert session.playouts[Direction.OUT].suppressed is True  # precondition
            assert session.metrics.snapshot().muted_out is False
            assert engaged_keys(app) == {"bypass"}


@pytest.mark.asyncio
async def test_pressing_mute_under_bypass_changes_what_the_footer_shows(
    session_args, fake_ports
):
    """`m` must never be a keypress you cannot see the result of.

    With the lamp painted from playout suppression, `m` under bypass moved
    nothing on screen - the key was already lit - so you could not tell
    whether you had just muted or unmuted. Leaving bypass then dropped you
    into a muted OUT you did not remember asking for, and OUT has no raw path
    to fall through to: the remote party hears nothing and has no way to know.
    """
    with live_session(session_args, fake_ports) as session:
        app = SidetapLiveApp(metrics=session.metrics, session=session)
        async with app.run_test() as pilot:
            await pilot.pause()
            # set_bypass directly, not `b`: action_bypass hands the work to a
            # thread worker, and what this test is about is the `m` that
            # follows. bypass stays covered by
            # test_bypass_does_not_run_graph_work_on_the_ui_thread.
            session.set_bypass(True)
            app.refresh_from_metrics()
            await pilot.pause()
            before = "mute" in engaged_keys(app)

            # The real keypress, through BINDINGS: calling action_mute() by
            # name would stay green even if `m` were re-keyed away from it.
            # `m` hands the work to a thread worker, so wait for the flag it
            # sets rather than assuming one pause is enough - otherwise this
            # asserts on whichever side of the hop it happens to land.
            await pilot.press("m")
            for _ in range(100):
                if session.metrics.snapshot().muted_out:
                    break
                await pilot.pause()
                await asyncio.sleep(0.01)
            assert session.metrics.snapshot().muted_out, "the mute never landed"

            app.refresh_from_metrics()
            await pilot.pause()
            after = "mute" in engaged_keys(app)

            assert before != after, "pressing `m` changed nothing on screen"
            assert engaged_keys(app) == {"bypass", "mute"}

            # And leaving bypass leaves the latch you set, still visible.
            session.set_bypass(False)
            app.refresh_from_metrics()
            await pilot.pause()
            assert engaged_keys(app) == {"mute"}
            assert session.playouts[Direction.OUT].suppressed is True


@pytest.mark.asyncio
async def test_mute_does_not_run_session_work_on_the_ui_thread():
    """`m` and `b` contend for the same lock, so `m` must not block the loop.

    Session.set_mute_out and Session.set_bypass both take _lifecycle_lock,
    and set_bypass holds it across a pw-dump (timeout 10 s) plus up to two
    pw-link calls (5 s each). Run inline in the action handler, `m` pressed
    inside that window stopped the event loop for as long as bypass took:
    no repaint, no hotkey, not even `q`.

    That also means shutdown() and router.restore() never run, because the
    TUI is what polls session.stop - so the call stays routed through the
    duck and silenced.
    """
    import threading

    started = threading.Event()
    finished = threading.Event()
    release = threading.Event()

    class SlowSession:
        def __init__(self):
            self.metrics = Metrics()
            self.stop = threading.Event()

        def set_mute_out(self, value):
            started.set()
            release.wait(30.0)         # stands in for bypass holding the lock
            finished.set()

    session = SlowSession()
    app = SidetapLiveApp(metrics=session.metrics, session=session)
    async with app.run_test() as pilot:
        await pilot.pause()

        await pilot.press("m")
        assert not finished.is_set(), "set_mute_out ran inline on the UI thread"

        for _ in range(100):
            if started.is_set():
                break
            await pilot.pause()
            await asyncio.sleep(0.01)

        assert started.is_set(), "the mute work never started"
        release.set()


@pytest.mark.asyncio
async def test_a_failing_hotkey_does_not_tear_the_dashboard_down():
    """Bypass is what you reach for when PipeWire is ALREADY misbehaving.

    set_bypass reaches PwDumpGraphSource.snapshot, which is a bare
    subprocess.run(timeout=10, check=True) - so a missing or wedged pw-dump
    raises straight into the worker. Textual's run_worker defaults to
    exit_on_error=True, which exits the app: pressing `b` to rescue a bad
    call ended it instead, with a Rich traceback as the only explanation.
    """
    import threading

    class ExplodingSession:
        def __init__(self):
            self.metrics = Metrics()
            self.stop = threading.Event()

        def set_bypass(self, value):
            raise RuntimeError("pw-dump: command not found")

    session = ExplodingSession()
    app = SidetapLiveApp(metrics=session.metrics, session=session)
    async with app.run_test() as pilot:
        await pilot.pause()

        await pilot.press("b")
        for _ in range(100):
            await pilot.pause()
            await asyncio.sleep(0.01)
            if "FAILED" in app.sub_title:
                break

        assert app.is_running, "a failed hotkey killed the dashboard"
        # And it has to be visible: under the TUI, logging goes to a file.
        assert "FAILED" in app.sub_title, app.sub_title


@pytest.mark.asyncio
async def test_discarded_padding_is_shown_apart_from_dropped_audio():
    """Both are "audio we threw away" and only one of them is a problem.

    The drain disposes of hundreds of seconds of keep-alive padding over a
    long call, which is healthy and expected. `dropped` is the lag cap cutting
    translated speech, which means the remote party is losing sentences. A
    single figure covering both would read as catastrophe on every normal
    call, which is exactly how a user learns to ignore the one number that
    matters.
    """
    from textual.widgets import Static

    metrics = Metrics()
    metrics.set_squelched_s(Direction.IN, 264.0)
    metrics.set_dropped_s(Direction.IN, 0.0)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        line = str(app.query_one("#stats-in", Static).content)

        assert "264" in line, f"padding is invisible: {line}"
        assert "dropped 0.0s" in line, f"dropped lost its own figure: {line}"


@pytest.mark.asyncio
async def test_a_session_error_is_shown_in_the_pane_not_only_the_log():
    """The server's own message is the only actionable thing on the screen.

    On 2026-10-12 a spending cap made every session die within a second. The
    pane said DEAD AIR, which is true and useless; the message naming the
    cause and carrying the URL that clears it went to the log file, which
    under the TUI nobody is watching. Its own line, not the stats line: the
    message runs to ~150 characters and wraps, where appending it to stats
    would push it off the right-hand edge.
    """
    from textual.widgets import Static

    reason = (
        "1011 None. Your project has exceeded its monthly spending cap. "
        "Please go to AI Studio at https://ai.studio/spend to manage your project"
    )
    metrics = Metrics()
    metrics.set_session_error(Direction.IN, reason)
    metrics.set_dead_air(Direction.IN, True)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        shown = str(app.query_one("#error-in", Static).content)

        assert "spending cap" in shown, f"the cause is invisible: {shown!r}"
        assert "ai.studio/spend" in shown, "the actionable URL was truncated away"
        # The healthy direction must stay clean.
        assert str(app.query_one("#error-out", Static).content) == ""


@pytest.mark.asyncio
async def test_the_error_line_costs_no_height_while_everything_is_healthy():
    """An empty Static is still one row tall - measured height=1.

    `.pane` is `height: 1fr`, so a row reserved for a line that is blank on
    every healthy call is taken off the transcript panes, in both directions,
    for the whole call.
    """
    from textual.widgets import Static

    metrics = Metrics()
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        error = app.query_one("#error-in", Static)
        assert error.display is False, "a blank line is taking a row from the pane"

        metrics.set_session_error(Direction.IN, "1011 exceeded its spending cap")
        app.refresh_from_metrics()
        await pilot.pause()

        assert error.display is True, "the reason is hidden when there IS one"
        assert "spending cap" in str(error.content)


@pytest.mark.asyncio
async def test_a_starved_output_stream_is_named_in_the_pane():
    """NO AUDIO, DEAD AIR and this need different fixes, so each is named.

    This one means the session is up and delivering a fraction of the
    model's continuous stream - measured at 0.282x on 2026-10-13 - which is
    neither "nothing is arriving" nor "speech in, nothing out". The ratio is
    shown beside it because the number is the diagnosis.
    """
    from textual.widgets import Static

    metrics = Metrics()
    metrics.set_output_ratio(Direction.IN, 0.282)
    metrics.set_starved(Direction.IN, True)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        line = str(app.query_one("#stats-in", Static).content)

        assert "0.28x" in line, f"the measured ratio is not shown: {line}"
        assert "STALLING" in line, f"nothing names the condition: {line}"
        assert app.query_one("#pane-in").has_class("alarm")
        # The healthy direction stays quiet, and shows no ratio it never had.
        assert "STALLING" not in str(app.query_one("#stats-out", Static).content)


@pytest.mark.asyncio
async def test_a_stalled_sink_is_named_on_the_pane():
    """The session is up and the model is delivering, and nothing reaches
    the headphones. None of NO AUDIO, DEAD AIR or OUTPUT STALLING describes
    that, and each would send the user to the wrong fix."""
    from textual.widgets import Static

    metrics = Metrics()
    metrics.set_sink_stalled(Direction.IN, True)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        line = str(app.query_one("#stats-in", Static).content)
        assert "SINK STALLED" in line, line
        assert app.query_one("#pane-in").has_class("alarm")
        assert "STALLED" not in str(app.query_one("#stats-out", Static).content)


@pytest.mark.asyncio
async def test_a_duck_that_is_not_responding_is_named_on_the_pane():
    """A duck that cannot close plays the original at full volume under
    every translation, and used to do it in silence."""
    from textual.widgets import Static

    metrics = Metrics()
    metrics.set_duck(Direction.IN, transitions=12, failures=3, failing=True)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        line = str(app.query_one("#stats-in", Static).content)
        assert "DUCK FAILING" in line, line
        assert app.query_one("#pane-in").has_class("alarm")


def test_the_hold_is_named_only_on_a_suspended_direction():
    """During the 30 s grace the session is still running under bypass."""
    assert format_state(SessionState.SUSPENDED, "bypass") == "suspended (bypass)"
    assert format_state(SessionState.SUSPENDED, None) == "suspended"
    assert format_state(SessionState.RUNNING, "bypass") == "running"


def test_a_direction_translating_without_sound_says_so():
    """Under bypass the incoming session runs and its audio is thrown away."""
    assert format_state(SessionState.RUNNING, text_only=True) == "running (text only)"
    assert format_state(SessionState.OVERLAPPING, text_only=True) == "overlapping (text only)"
    # Nothing is being translated, for the eye or the ear.
    assert format_state(SessionState.SUSPENDED, text_only=True) == "suspended"


@pytest.mark.asyncio
async def test_bypass_shows_the_incoming_direction_as_text_only():
    """And only that one: OUT is still closed by bypass, and says so."""
    from textual.widgets import Static

    metrics = Metrics()
    metrics.set_session_state(Direction.IN, SessionState.RUNNING)
    metrics.set_session_state(Direction.OUT, SessionState.SUSPENDED)
    metrics.set_bypassed(True)
    metrics.set_text_only(Direction.IN, True)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        line_in = str(app.query_one("#stats-in", Static).content)
        line_out = str(app.query_one("#stats-out", Static).content)
        assert "running (text only)" in line_in, line_in
        assert "suspended (bypass)" in line_out, line_out


@pytest.mark.asyncio
async def test_a_muted_direction_that_stays_open_says_text_only():
    """--no-idle-suspend: mute discards the audio and closes nothing."""
    from textual.widgets import Static

    metrics = Metrics()
    metrics.set_session_state(Direction.OUT, SessionState.RUNNING)
    metrics.set_muted_out(True)
    metrics.set_text_only(Direction.OUT, True)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        line_out = str(app.query_one("#stats-out", Static).content)
        assert "running (text only)" in line_out, line_out


@pytest.mark.asyncio
async def test_an_idle_direction_under_bypass_is_not_blamed_on_bypass():
    """Kept open through bypass, it is suspended only because nobody spoke."""
    from textual.widgets import Static

    metrics = Metrics()
    metrics.set_session_state(Direction.IN, SessionState.SUSPENDED)
    metrics.set_bypassed(True)
    metrics.set_text_only(Direction.IN, True)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        line_in = str(app.query_one("#stats-in", Static).content)
        assert "suspended" in line_in and "(bypass)" not in line_in, line_in


@pytest.mark.asyncio
async def test_a_direction_suspended_by_bypass_says_so():
    """Bypass closes both directions after SUPPRESSED_SUSPEND_S by design, and
    a bare `suspended` beside a lit key was reported as a fault twice."""
    from textual.widgets import Static

    metrics = Metrics()
    metrics.set_session_state(Direction.IN, SessionState.SUSPENDED)
    metrics.set_session_state(Direction.OUT, SessionState.RUNNING)
    metrics.set_bypassed(True)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        line_in = str(app.query_one("#stats-in", Static).content)
        line_out = str(app.query_one("#stats-out", Static).content)
        assert "suspended (bypass)" in line_in, line_in
        assert "running" in line_out and "(bypass)" not in line_out, line_out


@pytest.mark.asyncio
async def test_a_direction_suspended_by_mute_says_so_on_out_only():
    """Mute suppresses OUT alone, so an idle-suspended IN is not its doing."""
    from textual.widgets import Static

    metrics = Metrics()
    metrics.set_session_state(Direction.IN, SessionState.SUSPENDED)
    metrics.set_session_state(Direction.OUT, SessionState.SUSPENDED)
    metrics.set_muted_out(True)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        line_in = str(app.query_one("#stats-in", Static).content)
        line_out = str(app.query_one("#stats-out", Static).content)
        assert "suspended (mute)" in line_out, line_out
        assert "suspended" in line_in and "(mute)" not in line_in, line_in


@pytest.mark.asyncio
async def test_a_held_microphone_is_named_on_the_outgoing_pane():
    """--mic-gate: while it holds, nothing the user says is going anywhere,
    and `running` alone would not tell them."""
    from textual.widgets import Static

    metrics = Metrics()
    metrics.set_session_state(Direction.OUT, SessionState.RUNNING)
    metrics.set_mic_held(True)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        line_in = str(app.query_one("#stats-in", Static).content)
        line_out = str(app.query_one("#stats-out", Static).content)
        assert "mic held" in line_out, line_out
        assert "mic held" not in line_in, line_in


@pytest.mark.asyncio
async def test_an_open_microphone_is_not_remarked_on():
    from textual.widgets import Static

    metrics = Metrics()
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "mic held" not in str(app.query_one("#stats-out", Static).content)


@pytest.mark.asyncio
async def test_under_bypass_the_microphone_is_not_called_held():
    """There it is linked straight to the messenger, and the gate is not in
    that path: the other party hears every word."""
    from textual.widgets import Static

    metrics = Metrics()
    metrics.set_bypassed(True)
    metrics.set_mic_held(True)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "mic held" not in str(app.query_one("#stats-out", Static).content)


def _marked(name: str) -> str:
    """As much text as one stream ever holds, with a marker at each end."""
    from sidetap_live.metrics import LIVE_TEXT_CHARS

    first, last = f"FIRST{name} ", f" LAST{name}"
    filler = "word " * LIVE_TEXT_CHARS
    return first + filler[: LIVE_TEXT_CHARS - len(first) - len(last)] + last


def _fill_both_streams(metrics: Metrics, direction: Direction = Direction.IN) -> None:
    """A pane as full as it gets: FIRSTHEARD...LASTHEARD over FIRSTSAID...LASTSAID."""
    metrics.append_text(direction, source=_marked("HEARD"), target=_marked("SAID"))


def _rows_shown(app, selector: str) -> int:
    """How many of a widget's rows are on screen, after clipping and scrolling."""
    return app.screen.find_widget(app.query_one(selector)).visible_region.height


def _painted(app) -> str:
    """The screen as text. A widget's `content` is what it was handed; only
    this shows what markup, clipping and scrolling left of it."""
    return html.unescape(app.export_screenshot()).replace("\xa0", " ")


async def _settle(app, pilot) -> None:
    """Repaint from the metrics and let the deferred layout and scroll land."""
    app.refresh_from_metrics()
    for _ in range(3):
        await pilot.pause()


@pytest.mark.asyncio
async def test_the_status_line_stays_at_the_bottom_while_the_text_grows():
    """It sat under the text, so it moved down a row every time a line wrapped.

    The numbers on it are read at a glance, mid-call, and a line that is
    somewhere else each time is one that has to be found first.
    """
    metrics = Metrics()
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(app, pilot)
        pane, stats = app.query_one("#pane-in"), app.query_one("#stats-in")
        empty = stats.region
        assert empty.bottom == pane.content_region.bottom, "not on the pane's last row"

        _fill_both_streams(metrics)
        await _settle(app, pilot)

        assert stats.region == empty, "the status line moved when the text grew"


@pytest.mark.asyncio
async def test_the_status_line_is_not_pushed_out_of_a_small_pane():
    """On an 80x24 terminal a full pane pushed it past the border, unseen."""
    metrics = Metrics()
    _fill_both_streams(metrics)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(app, pilot)
        pane, stats = app.query_one("#pane-in"), app.query_one("#stats-in")
        assert stats.region.bottom == pane.content_region.bottom
        # Two, not "any": the empty OUT pane paints a status line of its own,
        # so one alone says nothing about the full pane above it. And not
        # "backlog", which the footer's `f` key spells out as well.
        assert _painted(app).count("offset") == 2, "a status line is not painted"


@pytest.mark.asyncio
async def test_a_pane_too_small_for_its_text_keeps_the_end_of_both_streams():
    """Pinning the status line takes rows from the text, and each stream must
    give up its oldest end, not its newest: the last words are the ones being
    read.

    Each stream, not the two as one block. Scrolled together, the translation
    alone filled the four rows an 80x24 terminal leaves, and the original it
    is checked against was not on screen at all.
    """
    metrics = Metrics()
    _fill_both_streams(metrics)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(app, pilot)
        shown = _painted(app)
        assert "LASTSAID" in shown, "the end of the translation is cut off"
        assert "LASTHEARD" in shown, "the original gave way to the translation"
        assert "FIRSTSAID" not in shown and "FIRSTHEARD" not in shown, (
            "the pane fits after all: this proves nothing"
        )


@pytest.mark.asyncio
async def test_a_short_original_leaves_its_rows_to_the_translation():
    """Half the text rows is a ceiling on the original, not its share: a row
    it does not need is one more row of the translation."""
    metrics = Metrics()
    metrics.append_text(Direction.IN, source="short", target=_marked("SAID"))
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(app, pilot)
        rows = app.query_one("#text-in").region.height
        assert rows >= 4, "too small a pane to tell a ceiling from a share"
        assert _rows_shown(app, "#source-in") == 1
        assert _rows_shown(app, "#target-in") == rows - 1
        assert "LASTSAID" in _painted(app)


@pytest.mark.asyncio
async def test_a_pane_with_room_shows_all_of_its_text_from_the_top():
    """Keeping the newest line in view must not scroll a pane that fits."""
    metrics = Metrics()
    _fill_both_streams(metrics)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(app, pilot)
        shown = _painted(app)
        for marker in ("FIRSTHEARD", "LASTHEARD", "FIRSTSAID", "LASTSAID"):
            assert marker in shown, f"{marker} is not on screen"
        title, source = app.query_one("#title-in"), app.query_one("#source-in")
        target = app.query_one("#target-in")
        assert source.region.y == title.region.bottom, "a gap opened under the title"
        assert target.region.y == source.region.bottom, "a gap opened above the translation"


@pytest.mark.asyncio
async def test_the_error_line_joins_the_status_line_at_the_bottom():
    """The server's reason belongs with the alarm it explains, not mid-pane."""
    metrics = Metrics()
    metrics.set_session_error(Direction.IN, "1011 exceeded its spending cap")
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(app, pilot)
        pane = app.query_one("#pane-in")
        stats, error = app.query_one("#stats-in"), app.query_one("#error-in")
        assert error.region.bottom == pane.content_region.bottom
        assert stats.region.bottom == error.region.y


@pytest.mark.asyncio
async def test_the_text_areas_cannot_take_the_keyboard():
    """They scroll, and a scrolling container that takes focus would swallow
    the arrow keys and sit between the user and the hotkeys."""
    app = SidetapLiveApp(metrics=Metrics(), session=None)
    async with app.run_test() as pilot:
        await pilot.pause()
        areas = list(app.query(Tail))
        assert len(areas) == 2 * len(Direction), "an area is missing from the check"
        for area in areas:
            assert area.can_focus is False, area


@pytest.mark.asyncio
async def test_a_new_row_of_translation_is_on_screen_in_the_frame_that_adds_it():
    """Scrolling to the end AFTER the layout painted one frame per new row
    with the newest words below the fold, and then a second one with them.

    Judged at every layout, since the settled screen is right either way.
    """
    metrics = Metrics()
    # Enough to fill the rows an 80x24 pane has, so that each new row scrolls.
    metrics.append_text(Direction.IN, source=_marked("HEARD"), target="word " * 30)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(app, pilot)
        newest = ""
        late: list[str] = []

        def judge(_screen) -> None:
            if newest and newest not in _painted(app):
                late.append(newest)

        app.screen.screen_layout_refresh_signal.subscribe(app, judge, immediate=True)
        # Twelve words wrap onto a new row twice at this width.
        for count in range(12):
            newest = f"said{count:02d}"
            metrics.append_text(Direction.IN, target=f" {newest}")
            await _settle(app, pilot)

        assert not late, f"laid out without the word just added: {late}"


@pytest.mark.asyncio
async def test_the_mouse_wheel_cannot_scroll_the_newest_words_away(monkeypatch):
    """The text holds 240 characters, so there is nothing to scroll back to:
    the wheel only hid the newest words until the next refresh put them back.
    """
    from textual import events

    # No tick during the test: a refresh that scrolls back is the flicker
    # this is about, and it would hide the scroll from the assertion.
    monkeypatch.setattr("sidetap_live.tui.REFRESH_HZ", 0.001)
    metrics = Metrics()
    _fill_both_streams(metrics)
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(app, pilot)
        for line in ("#source-in", "#target-in"):
            under_the_pointer = app.query_one(line)
            under_the_pointer.post_message(
                events.MouseScrollUp(
                    under_the_pointer, x=1, y=0, delta_x=0, delta_y=-1,
                    button=0, shift=False, meta=False, ctrl=False,
                )
            )
        for _ in range(3):
            await pilot.pause()
        shown = _painted(app)
        assert "LASTHEARD" in shown, "the wheel scrolled the original"
        assert "LASTSAID" in shown, "the wheel scrolled the translation"


@pytest.mark.asyncio
async def test_square_brackets_in_the_text_are_shown_as_they_were_said():
    """The transcript and the server's messages are text, not markup.

    Read as markup, `[inaudible]` is a style tag: it vanishes from the pane
    without a trace, and what is left reads as a complete sentence.
    """
    metrics = Metrics()
    metrics.append_text(
        Direction.IN,
        source="he said [inaudible] and left",
        target="он сказал [неразборчиво] и ушёл",
    )
    metrics.set_session_error(Direction.IN, "1007 [INVALID_ARGUMENT] bad language")
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(app, pilot)
        shown = _painted(app)
        for literal in ("[inaudible]", "[неразборчиво]", "[INVALID_ARGUMENT]"):
            assert literal in shown, f"{literal} was read as markup"


@pytest.mark.asyncio
@pytest.mark.parametrize("line", ["source", "target", "error"])
async def test_a_stray_closing_tag_does_not_take_the_dashboard_down(line):
    """`[/b]` with nothing open is a MarkupError, raised inside the 10 Hz
    refresh: the dashboard dies, and the call is torn down with it."""
    metrics = Metrics()
    if line == "error":
        metrics.set_session_error(Direction.IN, "see [/b] above")
    else:
        metrics.append_text(Direction.IN, **{line: "see [/b] above"})
    app = SidetapLiveApp(metrics=metrics, session=None)
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(app, pilot)
        assert "see [/b] above" in _painted(app)
