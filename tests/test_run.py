import logging
import threading
import time

import pytest

from sidetap_live.metrics import Metrics
from sidetap_live.types import NO_AUDIO_S, TTS_RATE, AudioOut, Direction, TranscriptEvent
from tests.conftest import (
    FakeLinker,
    FakeSessionFactory,
    build_session,
)


def test_in_never_echoes_and_out_always_may(session_args, fake_ports):
    """The asymmetry is a consequence of the duck policy, not a preference."""
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    assert session.interpreters[Direction.IN]._config.echo is False
    assert session.interpreters[Direction.OUT]._config.echo is True


def test_only_the_in_direction_has_a_duck(session_args, fake_ports):
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    assert session.playouts[Direction.IN].duck is not None
    assert session.playouts[Direction.OUT].duck is None


def test_targets_are_crossed(session_args, fake_ports):
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    assert session.interpreters[Direction.IN]._config.target_lang == session_args.my_lang
    assert session.interpreters[Direction.OUT]._config.target_lang == session_args.their_lang


def test_setup_fails_before_engaging_when_the_virtual_mic_is_missing(
    session_args, fake_ports_without_virtmic
):
    """Nothing may be rewired before a fatal check, or there is nobody left
    to restore it."""
    session = build_session(
        session_args, fake_ports_without_virtmic, sessions=FakeSessionFactory()
    )
    with pytest.raises(Exception, match="doctor"):
        session.setup()
    assert session.router is None


def test_shutdown_survives_a_setup_that_failed_before_it_got_going(
    session_args, fake_ports_without_virtmic
):
    """run_session calls shutdown() and re-raises, so shutdown() must not
    raise anything of its own.

    `_probe` was added to setup() without being initialised in __init__, so
    every startup failure before that line died in shutdown() with
    `AttributeError: 'Session' object has no attribute '_probe'` - and that,
    not the real reason, is what the user was shown. Four of the thirteen
    runs on 2026-10-12 ended that way, each leaving a zero-byte log.
    """
    session = build_session(
        session_args, fake_ports_without_virtmic, sessions=FakeSessionFactory()
    )
    with pytest.raises(Exception, match="doctor") as caught:
        session.setup()

    session.shutdown()  # must not raise, and must not mask `caught`

    assert "doctor" in str(caught.value), "the original reason was replaced"


def test_the_graph_is_restored_on_shutdown(session_args, fake_ports):
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session.shutdown()
    assert session.router_restored is True


def test_the_graph_is_restored_even_if_a_worker_join_fails(session_args, fake_ports):
    """A half-restored graph leaves the user with no call audio at all."""
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()

    def explode():
        raise RuntimeError("join blew up")

    session._join_workers = explode
    session.shutdown()
    assert session.router_restored is True


def test_shutdown_is_idempotent(session_args, fake_ports):
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session.shutdown()
    session.shutdown()
    assert session.router_restored is True


def test_the_transcript_is_closed_on_shutdown(session_args, fake_ports):
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session.shutdown()
    assert session.transcript.md_path.exists()
    # Every rendered file, not just the interleaved one: they are written in
    # the same close(), so a half-done shutdown leaves the set incomplete.
    assert session.transcript.original_path.exists()
    assert session.transcript.translated_path.exists()


def test_bypass_opens_the_duck_and_links_the_real_mic(session_args, fake_ports):
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session.set_bypass(True)
    # All three together, or translated speech talks over the unmediated
    # conversation bypass exists to step out of.
    assert session.metrics.snapshot().bypassed is True
    assert session.playouts[Direction.IN].suppressed is True
    assert session.playouts[Direction.OUT].suppressed is True
    session.shutdown()


def test_bypass_toggles_back(session_args, fake_ports):
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session.set_bypass(True)
    session.set_bypass(False)
    assert session.metrics.snapshot().bypassed is False
    assert session.playouts[Direction.IN].suppressed is False
    session.shutdown()


def test_mute_suppresses_only_the_outbound_direction(session_args, fake_ports):
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session.set_mute_out(True)
    assert session.playouts[Direction.OUT].suppressed is True
    # Mute is "stop sending my voice", not "stop the call". Suppressing IN
    # too would silence the person you are listening to.
    assert session.playouts[Direction.IN].suppressed is False
    assert session.metrics.snapshot().muted_out is True
    session.shutdown()


def test_muting_clears_the_backlog_rather_than_deferring_it(session_args, fake_ports):
    """A queue built before the mute is a conversation that has moved on.

    Session.set_mute_out has to reach Playout.set_suppressed, which flushes.
    Assigning `suppressed` directly would suppress and keep the backlog, and
    unmuting would then play a voice recapping the last minute.

    The queue has to be built from SPEECH, not silence: silence is what
    _drain_locked exists to discard, so a silent queue would be gone before
    the mute could flush it and this would pass without testing anything.
    """
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    speech = b"\x00\x40" * (TTS_RATE * 3)                   # 3 s, peak 0x4000
    session.playouts[Direction.OUT].submit(speech)
    assert session.playouts[Direction.OUT].backlog_s() == 3.0

    session.set_mute_out(True)
    assert session.playouts[Direction.OUT].suppressed is True
    assert session.playouts[Direction.OUT].backlog_s() == 0.0
    session.shutdown()


def test_mute_while_bypassed_does_not_un_suppress_the_outbound_playout(
    session_args, fake_ports
):
    """Bypass's third effect must survive the mute key.

    Before mute became a flag of its own, `m` read `not playout.suppressed` -
    which under bypass is `not True` - and switched OUT back on, putting
    translated speech over the unmediated conversation bypass exists to step
    out of.
    """
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session.set_bypass(True)
    session.set_mute_out(True)
    assert session.playouts[Direction.OUT].suppressed is True
    session.set_mute_out(False)
    assert session.playouts[Direction.OUT].suppressed is True
    session.shutdown()


def test_leaving_bypass_restores_mute_rather_than_clearing_it(session_args, fake_ports):
    """Muting, bypassing and coming back used to leave you audible."""
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session.set_mute_out(True)
    session.set_bypass(True)
    session.set_bypass(False)
    assert session.playouts[Direction.OUT].suppressed is True
    assert session.metrics.snapshot().muted_out is True
    # IN was only ever suppressed by bypass, so it comes back.
    assert session.playouts[Direction.IN].suppressed is False
    session.shutdown()


def test_leaving_bypass_un_suppresses_when_not_muted(session_args, fake_ports):
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session.set_bypass(True)
    session.set_bypass(False)
    assert session.playouts[Direction.OUT].suppressed is False
    session.shutdown()


def test_an_unchanged_suppression_state_is_not_re_applied(session_args, fake_ports):
    """set_suppressed flushes, and flush cuts the utterance in progress short.

    Pressing `b` while already muted must not chop the sentence that is
    playing on the IN side, and re-asserting OUT's unchanged state must not
    chop anything either.
    """
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session.set_mute_out(True)

    calls = []
    out = session.playouts[Direction.OUT]
    original = out.set_suppressed
    out.set_suppressed = lambda value: (calls.append(value), original(value))[1]

    session.set_bypass(True)
    assert calls == [], "OUT was already suppressed by mute; nothing to re-apply"
    session.set_mute_out(True)
    assert calls == [], "setting mute to the value it already had re-flushed"
    session.shutdown()


def test_one_direction_dying_does_not_drop_the_call(session_args, fake_ports):
    """A bad language must not kill an OUT direction that is fine."""
    from sidetap_live.metrics import Health

    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session.direction_stop[Direction.IN].set()
    session._on_direction_fatal(Direction.IN, RuntimeError("bad lang"))

    assert session.metrics.snapshot().directions[Direction.IN].session is Health.FAILED
    assert session.stop.is_set() is False, "the call was dropped"
    session.shutdown()


def test_the_session_stops_once_every_direction_is_dead(session_args, fake_ports):
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    for direction in Direction:
        session.direction_stop[direction].set()
        session._on_direction_fatal(direction, RuntimeError("bad lang"))

    assert session.stop.is_set() is True
    session.shutdown()


def test_quitting_while_bypassed_unlinks_the_real_mic(session_args, fake_ports):
    """The virtual mic outlives the process and the journal never saw this link.

    Left behind, the user's raw voice reaches every later call alongside the
    translation, and `doctor --repair` cannot find it to undo it.
    """
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    before = set(fake_ports.linker.links)
    session.set_bypass(True)
    added = set(fake_ports.linker.links) - before
    assert added, "bypass linked nothing, so this test would prove nothing"
    session.shutdown()
    for pair in added:
        assert pair in fake_ports.linker.unlinks, (
            f"{pair} was left wired into the virtual mic"
        )


def test_bypass_opens_the_duck_without_waiting_for_a_tick(session_args, fake_ports):
    """A playout thread whose sink has died never ticks again.

    If bypass only set a flag for tick() to read, the duck would stay shut and
    the one escape hatch from a bad interpretation would be silence.
    """
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    duck = session.playouts[Direction.IN].duck
    assert duck is not None, "the routing fixture is meant to produce a duck"
    duck.close()
    session.set_bypass(True)
    assert duck.is_open is True
    session.shutdown()


def test_a_deaf_track_is_reported_rather_than_looking_healthy(session_args, fake_ports):
    """An unlinked capture node delivers zero bytes, not silence.

    So nothing downstream sees anything to react to - every pane stays green
    while that direction hears nothing at all.
    """
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    stop = threading.Event()
    thread = threading.Thread(
        target=session._poll_capture_health, args=(stop,), daemon=True
    )
    thread.start()
    fake_ports.clock.advance(NO_AUDIO_S + 2.0)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if session.metrics.snapshot().directions[Direction.OUT].no_audio:
            break
    stop.set()
    thread.join(timeout=2.0)
    assert session.metrics.snapshot().directions[Direction.OUT].no_audio is True
    session.shutdown()


def test_a_quiet_inbound_track_is_not_a_fault_before_the_call_starts(
    session_args, fake_ports
):
    """Starting sidetap-live before the call is an ordinary thing to do.

    Alarming on it would train the user to ignore the one warning that counts.
    """
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session.router._routed.clear()
    assert session._armed(Direction.IN) is False
    assert session._armed(Direction.OUT) is True
    session.shutdown()


def test_the_interpreters_keep_running_while_bypassed(session_args, fake_ports):
    """So the transcript stays continuous and toggling back restarts nothing."""
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session.set_bypass(True)
    assert session.stop.is_set() is False
    session.shutdown()


def test_a_failure_in_start_still_gives_the_audio_graph_back(session_args, fake_ports):
    """start() runs after engage() has already rewired the call.

    capture.start() can time out waiting for a node. Left outside the guard,
    that exits with the user's call audio routed into a duck node and no
    process left to undo it.
    """
    from sidetap_live import run as run_module

    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())

    def explode():
        raise RuntimeError("capture node never appeared")

    def fake_session(*a, **k):
        session.start = explode
        return session

    original = run_module.Session
    run_module.Session = fake_session
    try:
        with pytest.raises(RuntimeError, match="capture node never appeared"):
            run_module.run_session(
                session_args,
                graph=fake_ports.graph,
                launcher=fake_ports.launcher,
                linker=fake_ports.linker,
                clock=fake_ports.clock,
            )
    finally:
        run_module.Session = original

    assert session.router_restored is True, "the call was left inside the duck"


def test_bypass_does_not_claim_success_when_the_mic_link_fails(
    session_args, fake_ports, caplog
):
    """Both playouts are already suppressed by this point.

    So a silently failed link means the other party hears nothing at all while
    the interface reports bypass as fully engaged.
    """
    import logging

    from sidetap_live.ports import LinkResult

    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session._linker = FakeLinker(result=LinkResult.FAILED)
    with caplog.at_level(logging.ERROR):
        session.set_bypass(True)

    assert session._real_mic_links == [], "a failed link was recorded as live"
    assert "hearing silence" in caplog.text
    session.shutdown()


def test_a_bypass_that_raises_partway_still_gets_cleaned_up(session_args, fake_ports):
    """The links already made are live even though set_bypass never finished.

    They outlive the process, the virtual mic is permanent, and nothing
    journals them - so doctor --repair cannot find them either.
    """
    state = {"armed": False}

    class HalfBrokenLinker(FakeLinker):
        def link(self, src_port, dst_port):
            # Armed only across set_bypass, so router.restore()'s own
            # re-linking during shutdown still works - otherwise this test
            # would be about a broken restore rather than about the leak.
            # The link itself lands; what fails is everything after it, which
            # is the case a naive "record it once we know it worked" ordering
            # gets wrong.
            result = super().link(src_port, dst_port)
            if state["armed"]:
                raise RuntimeError("pw-link vanished")
            return result

    linker = HalfBrokenLinker()
    session = build_session(
        session_args, fake_ports, sessions=FakeSessionFactory(), linker=linker
    )
    session.setup()

    state["armed"] = True
    with pytest.raises(RuntimeError):
        session.set_bypass(True)
    state["armed"] = False

    live = list(session._real_mic_links)
    assert live, "this test proves nothing unless a link really was made"
    assert session._bypassed is True, "bypass must be claimed before it can leak"

    session.shutdown()
    for pair in live:
        assert pair in linker.unlinks, f"{pair} was left wired into the virtual mic"


def test_a_sink_spawned_before_a_failed_setup_is_not_left_running(
    session_args, fake_ports
):
    """The playout threads' own finally cannot help here.

    Those threads only exist once start() has succeeded. The launcher uses
    start_new_session=True, so an orphaned pw-cat survives this process
    entirely and accumulates on every failed launch.
    """
    from sidetap_live import run as run_module

    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())

    def boom(*a, **k):
        raise run_module.CaptureError("no default microphone")

    original = run_module.PipeWireCapture
    run_module.PipeWireCapture = boom
    try:
        with pytest.raises(run_module.CaptureError):
            session.setup()
    finally:
        run_module.PipeWireCapture = original

    assert session.sinks, "this test proves nothing unless a sink was built"
    session.shutdown()
    launcher = fake_ports.launcher
    playback = [
        w for w in launcher.writers
        if "--playback" in launcher.writer_calls[launcher.writers.index(w)]
    ]
    assert playback, "no pw-cat playback process was spawned"
    assert all(w.terminated for w in playback), "a pw-cat was left orphaned"


class _StubHeadlessSession:
    """Just enough Session for _run_headless."""

    def __init__(self):
        self.metrics = Metrics()
        self.alarms = 0

        class OnePass(threading.Event):
            def wait(self, timeout=None):
                self.set()
                return True

        self.stop = OnePass()

    def alarm_dead_air(self) -> None:
        self.alarms += 1


def test_headless_reports_no_audio_on_either_direction(caplog):
    """_poll_capture_health computes no_audio for both directions every
    second, and the TUI shows it as NO AUDIO ARRIVING - but _run_headless
    only ever looked at OUT's dead_air.

    An unlinked capture node delivers zero bytes rather than silence, so
    under --no-tui (systemd, screen) the remote party's stream dropping
    mid-call produced nothing in the log for the rest of the call. This is
    precisely the failure no_audio exists to catch.
    """
    from sidetap_live.run import _run_headless

    session = _StubHeadlessSession()
    session.metrics.set_no_audio(Direction.IN, True)

    with caplog.at_level(logging.ERROR, logger="sidetap_live.run"):
        _run_headless(session)

    assert any("NO AUDIO" in r.message for r in caplog.records), (
        "headless never reported that a direction had gone deaf"
    )


def test_headless_reports_why_a_direction_cannot_keep_a_session(caplog):
    """Metrics exists so --no-tui and the TUI share one code path.

    The server's message is the actionable part of a 1011 - it names the
    cause and sometimes carries the URL that clears it - and under --no-tui
    it appeared only as an INFO `session closed (died: ...)` line interleaved
    with everything else, with nothing at error level tying it to the silence
    being reported.
    """
    from sidetap_live.run import _run_headless

    session = _StubHeadlessSession()
    session.metrics.set_session_error(
        Direction.IN, "1011 ... exceeded its monthly spending cap ... /spend"
    )

    with caplog.at_level(logging.ERROR, logger="sidetap_live.run"):
        _run_headless(session)

    said = "\n".join(r.getMessage() for r in caplog.records)
    assert "spending cap" in said, f"the reason never reached the log: {said!r}"


def test_a_fatal_direction_is_wired_from_the_interpreter(session_args, fake_ports):
    """_on_direction_fatal had no production caller - only tests reached it.

    Session must hand the interpreter a way back, and must stop that
    direction's pump when it fires, or the "both directions are dead" check
    can never become true.
    """
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    try:
        interpreter = session.interpreters[Direction.IN]
        assert interpreter._on_fatal is not None, "the interpreter cannot report a fatal"

        interpreter._on_fatal(Direction.IN, RuntimeError("1007 invalid argument"))
        assert session.direction_stop[Direction.IN].is_set(), (
            "the dead direction's pump was left running"
        )
        assert not session.stop.is_set(), "one dead direction dropped the whole call"
    finally:
        session.shutdown()


def test_the_flag_a_fatal_sets_is_the_one_its_pump_is_watching(
    session_args, fake_ports, monkeypatch
):
    """`direction_stop` was set by the fatal and read by nothing else.

    start() handed every pump `self.stop`, so "stops that direction's pump" -
    asserted in _on_direction_fatal's docstring and in CLAUDE.md - was not
    true: the report latched once and the retries went on for the rest of the
    call. Replayed against a server that drops every session, that is ~24
    reconnects a minute, forever, after the program has already concluded the
    direction is dead.
    """
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    spawned = []
    monkeypatch.setattr(session, "_spawn", lambda target, args, name:
                        spawned.append((name, args)))
    session.setup()
    # The thread wiring is the subject; the capture node never appears in a
    # hand-built graph, and waiting for it is capture.start()'s own test.
    monkeypatch.setattr(session.capture, "start", lambda: None)
    try:
        session.start()
        stops = {
            name.removeprefix("pump-"): args[1]
            for name, args in spawned if name.startswith("pump-")
        }
        assert set(stops) == {"in", "out"}, f"no pump threads spawned: {spawned}"

        session._on_direction_fatal(Direction.IN, RuntimeError("1007 invalid"))

        assert stops["in"].is_set(), "IN's pump keeps feeding a dead direction"
        assert not stops["out"].is_set(), "the healthy direction was stopped too"
    finally:
        session.shutdown()


def test_a_session_wide_stop_still_stops_every_pump(session_args, fake_ports,
                                                    monkeypatch):
    """Ctrl-C sets `stop` and nothing else, so the per-direction flag cannot
    be the only one a pump watches."""
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    spawned = []
    monkeypatch.setattr(session, "_spawn", lambda target, args, name:
                        spawned.append((name, args)))
    session.setup()
    monkeypatch.setattr(session.capture, "start", lambda: None)
    try:
        session.start()
        stops = [args[1] for name, args in spawned if name.startswith("pump-")]
        session.stop.set()
        assert all(s.is_set() for s in stops), "a pump outlived Ctrl-C"
    finally:
        session.shutdown()


@pytest.mark.parametrize(
    "direction,flag",
    [(Direction.IN, "--my-lang"), (Direction.OUT, "--their-lang")],
)
def test_the_fatal_hint_names_the_flag_that_was_actually_rejected(
    session_args, fake_ports, caplog, direction, flag
):
    """setup() crosses them: IN translates INTO --my-lang.

    The hint had it the other way round, so a rejected --my-lang sent the
    user to inspect --their-lang, which was fine.
    """
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    try:
        with caplog.at_level(logging.ERROR, logger="sidetap_live.run"):
            session._on_direction_fatal(direction, RuntimeError("1007 invalid"))
        said = "\n".join(r.getMessage() for r in caplog.records)
        assert flag in said, f"{direction.value} should point at {flag}: {said}"
    finally:
        session.shutdown()


def test_setup_fails_before_engaging_when_the_api_key_is_missing(
    session_args, fake_ports, monkeypatch
):
    """The same rule the virtmic check above establishes: nothing may be
    rewired before a fatal check, or there is nobody left to restore it.

    The key check sat after router.engage(), with a comment claiming "setup()
    has not yet engaged the router, so nothing needs undoing" - which was
    false by the time it ran. Reading an environment variable has no side
    effects, so it belongs with the other cheap checks.
    """
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    session = build_session(session_args, fake_ports, sessions=None)

    with pytest.raises(Exception, match="GEMINI_API_KEY"):
        session.setup()

    assert session.router is None, "the graph was engaged before a fatal check"


def test_a_failing_transcript_close_does_not_swallow_a_clean_shutdown(
    session_args, fake_ports, monkeypatch
):
    """Every other step in shutdown() is wrapped; this one was not.

    The router has already been restored by the time it runs, so an
    exception here - a full disk, a removed path - propagated out of
    shutdown() and out of run_session()'s finally, past the "Saved:" summary,
    making a clean exit look like a crash.
    """
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()

    def boom():
        raise OSError("No space left on device")

    monkeypatch.setattr(session.transcript, "close", boom)

    session.shutdown()          # must not raise

    assert session.router_restored is True


def test_the_audio_probe_is_written_and_closed_when_asked_for(
    session_args, fake_ports
):
    """Buffered, so an unclosed probe loses the end of the call.

    That is the part that matters: the queue goes deep minutes in, and the
    frames recorded while it is deep are the ones that say whether the drain
    could have acted.
    """
    session_args.probe_audio = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    probe_path = session.transcript.jsonl_path.with_suffix(".audio-probe.jsonl")

    session.interpreters[Direction.IN].note_event(
        AudioOut(pcm=b"\x00\x40" * (TTS_RATE // 10))
    )
    session.shutdown()

    assert probe_path.exists(), "the probe never reached disk"
    assert probe_path.read_text(encoding="utf-8").count("\n") == 1


def test_no_probe_file_appears_unless_the_flag_is_given(session_args, fake_ports):
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    session.shutdown()
    assert not session.transcript.jsonl_path.with_suffix(
        ".audio-probe.jsonl"
    ).exists()


def test_bypass_and_mute_are_logged(session_args, fake_ports, caplog):
    """Diagnosing the 2026-10-08 call needed this and it was not there.

    311 of that call's 325 lag-cap drops fell inside one 81 s window, which
    was almost certainly a bypass - but bypass and mute wrote nothing at all,
    so the attribution could not be confirmed from the log. They change the
    audio path and the playout queue; they belong in the record at INFO,
    beside the routing and rotation lines.
    """
    import logging

    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    with caplog.at_level(logging.INFO, logger="sidetap_live.run"):
        session.set_mute_out(True)
        session.set_mute_out(False)
    session.shutdown()

    text = caplog.text
    assert "mute" in text.lower(), text
    assert text.lower().count("mute") >= 2, "only one edge was logged"


def test_mute_tells_only_the_out_interpreter_that_nobody_is_listening(
    session_args, fake_ports
):
    """Mute suppresses OUT alone, so IN must keep translating.

    Suspending IN on a mute would stop you hearing the person you are
    listening to, which is the opposite of what mute means.
    """
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    try:
        session.set_mute_out(True)
        assert session.interpreters[Direction.OUT]._unwanted_since is not None
        assert session.interpreters[Direction.IN]._unwanted_since is None

        session.set_mute_out(False)
        assert session.interpreters[Direction.OUT]._unwanted_since is None
    finally:
        session.shutdown()


def test_bypass_leaves_the_incoming_session_translating(session_args, fake_ports):
    """Bypass means hear the original. It does not mean stop reading along.

    It told both interpreters nobody was listening, so the incoming session
    was closed 30 s into every bypass and stayed closed until release, with
    the pane and the transcript stopped mid-meeting. That was reported as a
    fault on 2026-10-15 and worked around on 2026-12-08 by editing
    SUPPRESSED_SUSPEND_S for the call. The incoming AUDIO is still thrown
    away, or the translation would talk over the voice bypass is for.
    """
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    try:
        session.set_bypass(True)
        assert session.interpreters[Direction.IN]._unwanted_since is None
        assert session.playouts[Direction.IN].suppressed is True
        # OUT is different: your microphone is linked straight through, so
        # nobody hears what it produces. That is the 2026-10-09 bill.
        assert session.interpreters[Direction.OUT]._unwanted_since is not None

        session.set_bypass(False)
        assert session.playouts[Direction.IN].suppressed is False
        assert all(session.interpreters[d]._unwanted_since is None for d in Direction)
    finally:
        session.shutdown()


def test_releasing_bypass_tells_the_incoming_direction_it_is_wanted_again(
    session_args, fake_ports
):
    """Told nothing when bypass engages, and told it is wanted on release.

    The first is what keeps it translating. The second is for the one case
    where it stopped anyway: they were silent for IDLE_SUSPEND_S during the
    bypass. Left to wake on their next word, the first reply after a release
    paid a fresh session's silent start, which the release used to hide by
    opening at once. This shipped the other way round for an hour and a
    review caught it.
    """
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    try:
        incoming = session.interpreters[Direction.IN]
        session.set_bypass(True)
        assert incoming._unwanted_since is None
        assert incoming._release_pending is False

        session.set_bypass(False)
        assert incoming._release_pending is True
        assert incoming._unwanted_since is None
        assert session.interpreters[Direction.OUT]._release_pending is True
    finally:
        session.shutdown()


def test_a_release_that_could_not_unlink_does_not_leave_bypass_half_on(
    session_args, fake_ports
):
    """What must be cleaned up is not what the user asked for.

    `_bypassed` stays True while a link may remain, so shutdown still unlinks
    it. set_mute_out read the same flag as "bypass is on". After a release
    whose unlink raised, `m` silenced the incoming direction with neither key
    lit, and a second `m` left both directions silent until `b` was pressed
    twice.
    """
    state = {"armed": False}

    class WillNotUnlink(FakeLinker):
        def unlink(self, src_port, dst_port):
            if state["armed"]:
                raise OSError("pw-link vanished")
            return super().unlink(src_port, dst_port)

    session = build_session(
        session_args, fake_ports, sessions=FakeSessionFactory(), linker=WillNotUnlink()
    )
    session.setup()
    try:
        session.set_bypass(True)
        assert session._real_mic_links, "this test proves nothing unless a link was made"
        state["armed"] = True
        with pytest.raises(OSError):
            session.set_bypass(False)
        state["armed"] = False
        assert session._bypassed is True, "shutdown must still know to unlink"

        session.set_mute_out(True)
        assert session.playouts[Direction.IN].suppressed is False
        assert session.metrics.snapshot().directions[Direction.IN].text_only is False

        session.set_mute_out(False)
        assert session.playouts[Direction.OUT].suppressed is False
    finally:
        session.shutdown()


def test_a_direction_nothing_will_close_is_text_only_whatever_the_flag(
    session_args, fake_ports
):
    """--no-idle-suspend closes nothing, so --no-translate-in-bypass cannot.

    The pane read a bare `running` for the whole bypass: no sound, a lit key,
    and text still scrolling, which is the report `(text only)` exists for.
    """
    session_args.translate_in_bypass = False
    session_args.idle_suspend = False
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    try:
        session.set_bypass(True)
        states = session.metrics.snapshot().directions
        assert states[Direction.IN].text_only is True
        assert states[Direction.OUT].text_only is True
    finally:
        session.shutdown()


def test_a_muted_direction_that_stays_open_is_text_only(session_args, fake_ports):
    session_args.idle_suspend = False
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    try:
        session.set_mute_out(True)
        states = session.metrics.snapshot().directions
        assert states[Direction.OUT].text_only is True
        assert states[Direction.IN].text_only is False

        session.set_mute_out(False)
        assert session.metrics.snapshot().directions[Direction.OUT].text_only is False
    finally:
        session.shutdown()


def test_a_muted_direction_that_will_be_closed_is_not_text_only(session_args, fake_ports):
    """It runs for SUPPRESSED_SUSPEND_S more and is then `suspended (mute)`."""
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    try:
        session.set_mute_out(True)
        assert session.metrics.snapshot().directions[Direction.OUT].text_only is False
    finally:
        session.shutdown()


def test_bypass_closes_the_incoming_session_too_when_asked(session_args, fake_ports):
    """--no-translate-in-bypass: both sessions bill for audio discarded on arrival."""
    session_args.translate_in_bypass = False
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    try:
        session.set_bypass(True)
        assert all(
            session.interpreters[d]._unwanted_since is not None for d in Direction
        )
        session.set_bypass(False)
        assert all(session.interpreters[d]._unwanted_since is None for d in Direction)
    finally:
        session.shutdown()


def test_the_pane_is_told_when_a_direction_is_translating_for_the_eye_only(
    session_args, fake_ports
):
    """`running` beside a lit bypass key, with no sound, reads as a fault."""
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    try:
        session.set_bypass(True)
        states = session.metrics.snapshot().directions
        assert states[Direction.IN].text_only is True
        assert states[Direction.OUT].text_only is False

        session.set_bypass(False)
        assert session.metrics.snapshot().directions[Direction.IN].text_only is False
    finally:
        session.shutdown()


def test_a_direction_bypass_closes_is_not_called_text_only(session_args, fake_ports):
    session_args.translate_in_bypass = False
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    try:
        session.set_bypass(True)
        assert session.metrics.snapshot().directions[Direction.IN].text_only is False
    finally:
        session.shutdown()


def test_headless_reports_a_starved_output_stream(caplog):
    """--no-tui has no pane, and this is the condition that has no other
    symptom: the session is up, health is OK, and a third of the stream is
    arriving. Reported at error level like the other two alarms."""
    from sidetap_live.run import _run_headless

    session = _StubHeadlessSession()
    session.metrics.set_output_ratio(Direction.IN, 0.282)
    session.metrics.set_starved(Direction.IN, True)

    with caplog.at_level(logging.ERROR, logger="sidetap_live.run"):
        _run_headless(session)

    said = "\n".join(r.getMessage() for r in caplog.records)
    assert "0.28" in said, f"the ratio never reached the log: {said!r}"


def test_headless_reports_a_sink_that_stopped_draining(caplog):
    """Same signal as the SINK STALLED pane alarm, for --no-tui: the model is
    delivering and the playout thread is stuck in write(), so the headphones
    get nothing and the log otherwise says nothing for 30 s."""
    from sidetap_live.run import _run_headless

    session = _StubHeadlessSession()
    session.metrics.set_sink_stalled(Direction.IN, True)

    with caplog.at_level(logging.ERROR, logger="sidetap_live.run"):
        _run_headless(session)

    assert any("SINK STALLED" in r.message for r in caplog.records), (
        "headless never reported that playout had stopped draining"
    )


def test_headless_reports_a_duck_that_cannot_move(caplog):
    """A duck that cannot close plays the original at full volume under
    every translation, and until now did it in silence."""
    from sidetap_live.run import _run_headless

    session = _StubHeadlessSession()
    session.metrics.set_duck(Direction.IN, transitions=4, failures=2, failing=True)

    with caplog.at_level(logging.ERROR, logger="sidetap_live.run"):
        _run_headless(session)

    assert any("DUCK FAILING" in r.message for r in caplog.records)


def _setup_with_a_recorded_factory(session_args, fake_ports, monkeypatch) -> dict:
    """Run setup() down its real-factory branch and return what it was built with."""
    import sidetap_live.run as run_module

    built = {}

    def build_factory(client, **kwargs):
        built.update(kwargs)
        return FakeSessionFactory()

    monkeypatch.setenv("GEMINI_API_KEY", "not-a-real-key")
    monkeypatch.setattr("google.genai.Client", lambda **kwargs: object())
    monkeypatch.setattr(run_module, "build_factory", build_factory)
    session = build_session(session_args, fake_ports, sessions=None)
    try:
        session.setup()
    finally:
        session.shutdown()  # setup() opened the transcript; nothing else closes it
    return built


def test_the_context_reaches_the_factory_that_opens_every_session(
    session_args, fake_ports, monkeypatch
):
    session_args.context = "People: Ingrid."
    built = _setup_with_a_recorded_factory(session_args, fake_ports, monkeypatch)
    assert built["instruction"] == "People: Ingrid."


def test_a_call_without_context_builds_a_factory_without_one(
    session_args, fake_ports, monkeypatch
):
    built = _setup_with_a_recorded_factory(session_args, fake_ports, monkeypatch)
    assert built["instruction"] is None


def test_the_context_is_written_into_the_transcript_header(session_args, fake_ports):
    import json

    session_args.context = "People: Ingrid."
    session = build_session(session_args, fake_ports)
    session.setup()

    first = json.loads(session.transcript.jsonl_path.read_text().splitlines()[0])
    assert first["meta"]["context"] == "People: Ingrid."


def test_a_call_with_context_says_so_in_the_log(session_args, fake_ports, caplog):
    """The log sits beside the transcript and is what a bad call is diagnosed from."""
    session_args.context = "People: Ingrid."
    with caplog.at_level(logging.INFO, logger="sidetap_live.run"):
        build_session(session_args, fake_ports).setup()

    assert any(
        "translation context" in r.getMessage() and "15 characters" in r.getMessage()
        for r in caplog.records
    )


def _what_a_dead_direction_logs(session_args, fake_ports, caplog) -> str:
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()
    try:
        with caplog.at_level(logging.ERROR, logger="sidetap_live.run"):
            session._on_direction_fatal(
                Direction.IN, RuntimeError("1007 Request contains an invalid argument")
            )
    finally:
        session.shutdown()
    return " ".join(record.getMessage() for record in caplog.records)


def test_a_dead_direction_with_a_context_names_the_context_as_a_suspect(
    session_args, fake_ports, caplog
):
    """The language code was the only user-supplied value in the setup message.

    The instruction is now a second, and a bare `1007 invalid argument` names
    neither. Sending the user to a language flag that is fine is the mistake
    this hint has already made once.
    """
    session_args.context = "People: Ingrid."
    said = _what_a_dead_direction_logs(session_args, fake_ports, caplog)
    assert "--context" in said
    assert "--my-lang" in said, "the language is still a suspect"


def test_a_dead_direction_without_a_context_does_not_blame_one(
    session_args, fake_ports, caplog
):
    said = _what_a_dead_direction_logs(session_args, fake_ports, caplog)
    assert "--context" not in said
    assert "--my-lang" in said


def test_the_model_reaches_the_factory_that_opens_every_session(
    session_args, fake_ports, monkeypatch
):
    session_args.model = "gemini-4-live-translate"
    built = _setup_with_a_recorded_factory(session_args, fake_ports, monkeypatch)
    assert built["model"] == "gemini-4-live-translate"


def test_a_call_without_a_model_is_made_on_the_default(
    session_args, fake_ports, monkeypatch
):
    """A caller that builds args by hand has no such attribute."""
    from sidetap_live.live import MODEL

    built = _setup_with_a_recorded_factory(session_args, fake_ports, monkeypatch)
    assert built["model"] == MODEL


def test_the_model_is_written_into_the_transcript_header(session_args, fake_ports):
    import json

    session_args.model = "gemini-4-live-translate"
    session = build_session(session_args, fake_ports)
    session.setup()
    try:
        first = json.loads(session.transcript.jsonl_path.read_text().splitlines()[0])
    finally:
        session.shutdown()  # setup() opened the transcript; nothing else closes it
    assert first["meta"]["model"] == "gemini-4-live-translate"


def test_the_log_says_which_model_the_call_was_made_on(session_args, fake_ports, caplog):
    """The log sits beside the transcript and is what a bad call is diagnosed from."""
    session_args.model = "gemini-4-live-translate"
    session = build_session(session_args, fake_ports)
    try:
        with caplog.at_level(logging.INFO, logger="sidetap_live.run"):
            session.setup()
    finally:
        session.shutdown()

    assert any("gemini-4-live-translate" in r.getMessage() for r in caplog.records)


def test_a_dead_direction_on_another_model_names_the_model_as_a_suspect(
    session_args, fake_ports, caplog
):
    """Both directions open the same model, so one the key cannot use kills both."""
    session_args.model = "gemini-4-live-translate"
    said = _what_a_dead_direction_logs(session_args, fake_ports, caplog)
    assert "--model" in said
    assert "--my-lang" in said, "the language is still a suspect"


def test_a_dead_direction_on_the_default_model_does_not_blame_the_model(
    session_args, fake_ports, caplog
):
    """Set as argparse sets it: `args.model` is the default, never absent.

    Left unset the test passed on `None` alone, and would have gone on
    passing with the comparison against the default removed.
    """
    from sidetap_live.live import MODEL

    session_args.model = MODEL
    said = _what_a_dead_direction_logs(session_args, fake_ports, caplog)
    assert "--model" not in said


# ---------- --mic-gate ----------


def _pump_queues(session, monkeypatch) -> dict:
    """What start() hands each pump to read from, keyed "in" / "out"."""
    spawned = []
    monkeypatch.setattr(session, "_spawn", lambda target, args, name:
                        spawned.append((name, args)))
    session.setup()
    # As in the pump-wiring tests above: the capture node never appears in a
    # hand-built graph, and waiting for it is capture.start()'s own test.
    monkeypatch.setattr(session.capture, "start", lambda: None)
    session.start()
    return {
        name.removeprefix("pump-"): args[0]
        for name, args in spawned if name.startswith("pump-")
    }


def _capture_delivers(session, chunk) -> None:
    """What the capture thread does with a block before queueing it."""
    for observe in session.capture.observers.get(chunk.track, ()):
        observe(chunk)


def _loud_call_block(t_start: float):
    from sidetap_live.micgate import MIC_GATE_PEAK
    from sidetap_live.types import BLOCK_BYTES, REMOTE, AudioChunk

    pcm = MIC_GATE_PEAK.to_bytes(2, "little") * (BLOCK_BYTES // 2)
    return AudioChunk(track=REMOTE, pcm=pcm, t_start=t_start)


def _mic_block(t_start: float):
    from sidetap_live.types import BLOCK_BYTES, MIC, AudioChunk

    return AudioChunk(track=MIC, pcm=b"\x11" * BLOCK_BYTES, t_start=t_start)


def test_without_the_gate_each_pump_reads_its_capture_queue_itself(
    session_args, fake_ports, monkeypatch
):
    """Off by default, and off means nothing stands between capture and pump
    and nothing watches the call."""
    from sidetap_live.types import MIC, REMOTE

    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    try:
        queues = _pump_queues(session, monkeypatch)
        assert queues["in"] is session.capture.queues[REMOTE]
        assert queues["out"] is session.capture.queues[MIC]
        assert session.capture.observers == {}
    finally:
        session.shutdown()


def test_with_the_gate_the_call_still_reaches_its_pump_untouched(
    session_args, fake_ports, monkeypatch
):
    """The gate watches the call at the capture, not in front of IN's pump:
    it has to go on working when that pump has stopped."""
    from sidetap_live.types import REMOTE

    session_args.mic_gate = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    try:
        queues = _pump_queues(session, monkeypatch)
        assert queues["in"] is session.capture.queues[REMOTE]
    finally:
        session.shutdown()


def test_with_the_gate_the_call_being_audible_silences_the_microphone(
    session_args, fake_ports, monkeypatch
):
    from sidetap_live.types import BLOCK_BYTES, MIC

    session_args.mic_gate = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    try:
        queues = _pump_queues(session, monkeypatch)
        _capture_delivers(session, _loud_call_block(1.0))

        session.capture.queues[MIC].put(_mic_block(1.0))
        session.capture.queues[MIC].put(_mic_block(1.1))
        heard = queues["out"].get(timeout=0)

        assert heard.held is True
        assert heard.pcm == bytes(BLOCK_BYTES)
    finally:
        session.shutdown()


def test_with_the_gate_the_translation_being_played_silences_the_microphone(
    session_args, fake_ports, monkeypatch
):
    from sidetap_live.playout import CHUNK_BYTES
    from sidetap_live.types import MIC

    session_args.mic_gate = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    try:
        queues = _pump_queues(session, monkeypatch)
        playout = session.playouts[Direction.IN]
        playout.submit(b"\x00\x40" * (CHUNK_BYTES // 2))
        assert playout.tick() is True

        session.capture.queues[MIC].put(_mic_block(0.0))
        session.capture.queues[MIC].put(_mic_block(0.1))
        assert queues["out"].get(timeout=0).held is True
    finally:
        session.shutdown()


def test_what_is_played_to_the_other_party_does_not_silence_the_microphone(
    session_args, fake_ports, monkeypatch
):
    """OUT's playout goes to the virtual microphone, not the loudspeakers:
    held by its own output, the user could never finish a sentence."""
    from sidetap_live.playout import CHUNK_BYTES
    from sidetap_live.types import MIC

    session_args.mic_gate = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    try:
        queues = _pump_queues(session, monkeypatch)
        playout = session.playouts[Direction.OUT]
        playout.submit(b"\x00\x40" * (CHUNK_BYTES // 2))
        assert playout.tick() is True

        first = _mic_block(0.0)
        session.capture.queues[MIC].put(first)
        session.capture.queues[MIC].put(_mic_block(0.1))
        assert queues["out"].get(timeout=0) is first
    finally:
        session.shutdown()


def test_a_held_microphone_is_published_for_the_pane(
    session_args, fake_ports, monkeypatch
):
    from sidetap_live.micgate import ORIGINAL_HOLD_S
    from sidetap_live.types import MIC

    session_args.mic_gate = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    try:
        queues = _pump_queues(session, monkeypatch)
        _capture_delivers(session, _loud_call_block(1.0))
        after = 1.0 + ORIGINAL_HOLD_S
        for t_start in (1.0, after, after + 0.1):
            session.capture.queues[MIC].put(_mic_block(t_start))

        queues["out"].get(timeout=0)
        assert session.metrics.snapshot().mic_held is True
        queues["out"].get(timeout=0)
        assert session.metrics.snapshot().mic_held is False
    finally:
        session.shutdown()


def test_the_log_says_the_gate_is_on_and_how_much_it_held(
    session_args, fake_ports, monkeypatch, caplog
):
    """Under the TUI the log is the only record of why the other party heard
    nothing of a sentence."""
    from sidetap_live.types import MIC

    session_args.mic_gate = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    with caplog.at_level(logging.INFO):
        try:
            queues = _pump_queues(session, monkeypatch)
            _capture_delivers(session, _loud_call_block(1.0))
            for t_start in (1.0, 1.1, 5.0, 5.1):
                session.capture.queues[MIC].put(_mic_block(t_start))
            for _ in range(3):
                queues["out"].get(timeout=0)
        finally:
            session.shutdown()

    said = [r.getMessage() for r in caplog.records if "mic gate" in r.getMessage()]
    assert any("on" in line for line in said), said
    assert any("0.2 s of 0.3 s" in line for line in said), said


def test_a_call_without_the_gate_says_nothing_about_one(
    session_args, fake_ports, monkeypatch, caplog
):
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    with caplog.at_level(logging.INFO):
        try:
            _pump_queues(session, monkeypatch)
        finally:
            session.shutdown()
    assert not [r for r in caplog.records if "mic gate" in r.getMessage()]


# ---------- --record-in ----------


def _wav_frames(path) -> bytes:
    import wave

    with wave.open(str(path), "rb") as wav:
        return wav.readframes(wav.getnframes())


def _call_block(t_start: float, value: int = 0x22):
    from sidetap_live.types import BLOCK_BYTES, REMOTE, AudioChunk

    return AudioChunk(track=REMOTE, pcm=bytes([value]) * BLOCK_BYTES, t_start=t_start)


def test_without_the_flag_no_audio_is_kept(session_args, fake_ports, monkeypatch):
    """Off by default: it stores other people's voices."""
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    try:
        _pump_queues(session, monkeypatch)
        _capture_delivers(session, _call_block(0.0))
    finally:
        session.shutdown()
    assert session.recording is None
    assert list(session_args.out.glob("*.wav")) == []


def test_with_the_flag_the_call_is_saved_beside_its_transcript(
    session_args, fake_ports, monkeypatch
):
    session_args.record_in = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    try:
        _pump_queues(session, monkeypatch)
        _capture_delivers(session, _call_block(0.0, 1))
        _capture_delivers(session, _call_block(0.1, 2))
    finally:
        session.shutdown()

    path = session.transcript.jsonl_path.with_suffix(".in.wav")
    assert session.recording.path == path
    assert _wav_frames(path) == _call_block(0.0, 1).pcm + _call_block(0.1, 2).pcm


def test_the_recording_is_of_the_other_side_only(session_args, fake_ports, monkeypatch):
    """The user's own voice is not in it, by construction and not by luck."""
    from sidetap_live.types import REMOTE

    session_args.record_in = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    try:
        _pump_queues(session, monkeypatch)
        assert list(session.capture.observers) == [REMOTE]
        _capture_delivers(session, _mic_block(0.0))
    finally:
        session.shutdown()
    assert _wav_frames(session.recording.path) == b""


def test_the_recording_keeps_the_transcript_s_time(session_args, fake_ports, monkeypatch):
    """The transcript's clock starts earlier in setup() than the capture's.
    A second in the file has to be the same second in the transcript."""
    from sidetap_live import run as run_module
    from sidetap_live.types import TARGET_RATE

    real_capture = run_module.PipeWireCapture

    def a_capture_made_two_seconds_later(*args, **kwargs):
        fake_ports.clock.advance(2.0)
        return real_capture(*args, **kwargs)

    monkeypatch.setattr(run_module, "PipeWireCapture", a_capture_made_two_seconds_later)
    session_args.record_in = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    try:
        _pump_queues(session, monkeypatch)
        _capture_delivers(session, _call_block(0.0))
    finally:
        session.shutdown()

    assert _wav_frames(session.recording.path) == (
        bytes(2 * TARGET_RATE * 2) + _call_block(0.0).pcm
    )


def test_the_gate_and_the_recording_both_watch_the_call(
    session_args, fake_ports, monkeypatch
):
    from sidetap_live.types import MIC, REMOTE

    session_args.record_in = True
    session_args.mic_gate = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    try:
        queues = _pump_queues(session, monkeypatch)
        assert len(session.capture.observers[REMOTE]) == 2
        loud = _loud_call_block(1.0)
        _capture_delivers(session, loud)

        session.capture.queues[MIC].put(_mic_block(1.0))
        session.capture.queues[MIC].put(_mic_block(1.1))
        assert queues["out"].get(timeout=0).held is True
    finally:
        session.shutdown()
    assert _wav_frames(session.recording.path).endswith(loud.pcm)


def test_the_log_says_where_the_recording_is_and_what_it_holds(
    session_args, fake_ports, monkeypatch, caplog
):
    session_args.record_in = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    with caplog.at_level(logging.INFO):
        try:
            _pump_queues(session, monkeypatch)
            _capture_delivers(session, _call_block(0.0))
        finally:
            session.shutdown()

    said = [r.getMessage() for r in caplog.records if "recording" in r.getMessage()]
    name = session.recording.path.name
    assert any(name in line and "voices" in line for line in said), said
    assert any("0.1 s saved" in line for line in said), said


def test_a_recording_that_cannot_be_made_stops_the_start(session_args, fake_ports):
    """Asked for and impossible is a reason not to start, said on screen. A
    meeting recorded to nowhere is found out when it is over."""
    session_args.record_in = True
    (session_args.out / "s1.in.wav").mkdir()
    session = build_session(
        session_args, fake_ports, sessions=FakeSessionFactory(), session_name="s1"
    )
    with pytest.raises(OSError):
        session.setup()
    session.shutdown()
    assert session.router_restored is True


def test_a_failing_recording_close_does_not_swallow_a_clean_shutdown(
    session_args, fake_ports, monkeypatch
):
    session_args.record_in = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    session.setup()

    def boom():
        raise OSError("No space left on device")

    monkeypatch.setattr(session.recording, "close", boom)
    session.shutdown()          # must not raise
    assert session.router_restored is True


def test_the_exit_summary_names_the_recording(session_args, fake_ports, monkeypatch):
    from sidetap_live.run import exit_summary

    session_args.record_in = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    try:
        _pump_queues(session, monkeypatch)
    finally:
        session.shutdown()

    lines = exit_summary(session).splitlines()
    assert f"  {session.recording.path}" in lines
    assert f"  {session.transcript.md_path}" in lines
    assert not any("incomplete" in line for line in lines)


def test_the_exit_summary_names_no_recording_when_none_was_made(
    session_args, fake_ports, monkeypatch
):
    from sidetap_live.run import exit_summary

    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    try:
        _pump_queues(session, monkeypatch)
    finally:
        session.shutdown()
    assert ".wav" not in exit_summary(session)


def test_the_exit_summary_says_when_the_recording_is_incomplete(
    session_args, fake_ports, monkeypatch
):
    """Under the TUI the log is a file nobody is watching. The screen the
    user is left with has to say the file is not the whole meeting."""
    from sidetap_live.run import exit_summary

    session_args.record_in = True
    session = build_session(session_args, fake_ports, sessions=FakeSessionFactory())
    try:
        session.setup()

        def full(pcm, at):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(session.recording._timeline, "write", full)
        monkeypatch.setattr(session.capture, "start", lambda: None)
        monkeypatch.setattr(session, "_spawn", lambda target, args, name: None)
        session.start()
        _capture_delivers(session, _call_block(0.0))
        session.recording._thread.join(2)
    finally:
        session.shutdown()

    summary = exit_summary(session)
    assert "incomplete" in summary
    assert "No space left on device" in summary


# ---------- --label-speakers ----------


class _Transcriber:
    def __init__(self, error=None):
        self.error, self.seen, self.handlers = error, [], []

    def transcribe(self, wav):
        import signal

        from sidetap_live.ports import SpeakerTurn, TranscribedAudio

        self.seen.append(wav)
        self.handlers += [signal.getsignal(s) for s in (
            signal.SIGINT, signal.SIGTERM, signal.SIGHUP)]
        if self.error:
            raise self.error
        return TranscribedAudio(turns=[SpeakerTurn("spk:0", "Hello.")], usd=0.11)


def _call(session_args, fake_ports, monkeypatch, transcriber, *, blocks=3, late=False):
    """A whole run_session with a call in the middle of it."""
    from sidetap_live import run as run_module

    made = []

    def session(args, *a, **k):
        made.append(build_session(args, fake_ports))
        real_setup = made[-1].setup

        def setup():
            real_setup()
            # No pw-record behind the fakes, so no capture node ever appears.
            made[-1].capture.start = lambda: None

        made[-1].setup = setup
        return made[-1]

    def headless(session):
        for i in range(blocks):
            _capture_delivers(session, _call_block(i * 0.1))
        session.transcript.write(TranscriptEvent(
            t=0.1, direction=Direction.IN, kind="source", text=" Hello."))
        if late:
            session.transcript.write(TranscriptEvent(
                t=90.0, direction=Direction.IN, kind="source", text=" More."))

    monkeypatch.setattr(run_module, "Session", session)
    monkeypatch.setattr(run_module, "_run_headless", headless)
    code = run_module.run_session(
        session_args, graph=fake_ports.graph, launcher=fake_ports.launcher,
        linker=fake_ports.linker, clock=fake_ports.clock, transcriber=transcriber,
    )
    return code, made[0]


def test_with_the_flag_the_speakers_are_labelled_once_the_call_is_over(
    session_args, fake_ports, monkeypatch, capsys
):
    session_args.label_speakers = True
    transcriber = _Transcriber()
    code, session = _call(session_args, fake_ports, monkeypatch, transcriber)
    assert code == 0
    assert len(transcriber.seen) == 1
    assert session.router_restored, "labelled before the call was given back"
    assert "**Speaker 1**" in session.transcript.original_path.read_text()
    printed = capsys.readouterr().out
    assert printed.index("Saved:") < printed.index("Speaker labels")
    assert "$0.11" in printed


def test_the_flag_records_the_call_without_being_told_to(session_args, fake_ports, monkeypatch):
    session_args.label_speakers = True
    _, session = _call(session_args, fake_ports, monkeypatch, _Transcriber())
    assert session.recording is not None


def test_a_recording_alone_is_never_uploaded(session_args, fake_ports, monkeypatch):
    session_args.record_in = True
    transcriber = _Transcriber()
    _call(session_args, fake_ports, monkeypatch, transcriber)
    assert transcriber.seen == []


@pytest.mark.parametrize("error", [RuntimeError("boom"), KeyboardInterrupt()])
def test_a_labelling_that_fails_costs_the_labels_and_says_how_to_retry(
    session_args, fake_ports, monkeypatch, capsys, error
):
    """The call went fine and its transcript is on disk: the exit code and
    the files say so whatever the labelling did."""
    session_args.label_speakers = True
    code, session = _call(session_args, fake_ports, monkeypatch, _Transcriber(error))
    assert code == 0
    assert "**Them**" in session.transcript.original_path.read_text()
    printed = capsys.readouterr().out
    assert f"sidetap-live label {session.recording.path}" in printed


@pytest.fixture(autouse=True)
def _signals_as_they_were():
    import signal

    kinds = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    before = [signal.getsignal(s) for s in kinds]
    yield
    for kind, handler in zip(kinds, before, strict=True):
        signal.signal(kind, handler)


def test_nohup_still_means_what_it_says(session_args, fake_ports, monkeypatch):
    import signal

    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    session_args.label_speakers = True
    transcriber = _Transcriber()
    _call(session_args, fake_ports, monkeypatch, transcriber)
    assert transcriber.handlers[2] == signal.SIG_IGN


def test_labels_that_do_not_cover_the_call_are_said_to(session_args, fake_ports, monkeypatch, capsys):
    session_args.label_speakers = True
    _call(session_args, fake_ports, monkeypatch, _Transcriber(), late=True)
    assert "no labels for part of the call" in capsys.readouterr().out


def test_ctrl_c_reaches_the_labelling(session_args, fake_ports, monkeypatch):
    """During the call the handler only sets a flag for the pipeline. Left in
    place, Ctrl-C would do nothing at all while an upload crawls."""
    import signal

    session_args.label_speakers = True
    transcriber = _Transcriber()
    _call(session_args, fake_ports, monkeypatch, transcriber)
    assert transcriber.handlers == [signal.default_int_handler] * 3


def test_the_log_does_not_promise_no_upload_when_there_will_be_one(
    session_args, fake_ports, monkeypatch, caplog
):
    session_args.label_speakers = True
    with caplog.at_level(logging.INFO):
        _call(session_args, fake_ports, monkeypatch, _Transcriber())
    said = next(r.getMessage() for r in caplog.records if "is being saved to" in r.getMessage())
    assert "nothing uploads it" not in said
    assert "Google" in said
