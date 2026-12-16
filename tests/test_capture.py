import io
import threading

import pytest

from sidetap_live.capture import (
    DROP_LOG_EVERY,
    NODE_APPEAR_TIMEOUT_S,
    QUEUE_BLOCKS,
    CaptureConfig,
    CaptureError,
    DroppingQueue,
    PipeWireCapture,
    plan_recorders,
)
from sidetap_live.types import BLOCK_BYTES, MIC, REMOTE, AudioChunk
from tests.conftest import FakeClock, FakeGraphSource, FakeLauncher


def test_mic_defaults_to_the_default_source(idle_graph):
    specs = plan_recorders(idle_graph, CaptureConfig())
    mic = next(s for s in specs if s.track == MIC)

    assert mic.target == 1002  # serial, not id
    assert mic.capture_sink is False


def test_remote_defaults_to_the_default_sink_monitor(idle_graph):
    specs = plan_recorders(idle_graph, CaptureConfig())
    remote = next(s for s in specs if s.track == REMOTE)

    assert remote.target == 1001
    assert remote.capture_sink is True


def test_app_mode_takes_no_target_and_disables_autoconnect(zoom_graph):
    specs = plan_recorders(zoom_graph, CaptureConfig(app="zoom"))
    remote = next(s for s in specs if s.track == REMOTE)

    # We make our own links with pw-link, so WirePlumber must keep its hands off.
    assert remote.target is None
    assert remote.autoconnect is False
    assert remote.capture_sink is False


def test_mic_can_be_named_by_substring(idle_graph):
    specs = plan_recorders(idle_graph, CaptureConfig(mic="Microphone"))

    assert specs[0].target == 1002


def test_unknown_mic_is_an_error_with_a_hint(idle_graph):
    with pytest.raises(CaptureError) as excinfo:
        plan_recorders(idle_graph, CaptureConfig(mic="nonexistent-device"))

    assert "sidetap-live devices" in str(excinfo.value)


def test_no_mic_yields_one_track(idle_graph):
    specs = plan_recorders(idle_graph, CaptureConfig(mic_enabled=False))

    assert [s.track for s in specs] == [REMOTE]


def test_both_tracks_disabled_is_an_error(idle_graph):
    with pytest.raises(CaptureError):
        plan_recorders(
            idle_graph, CaptureConfig(mic_enabled=False, remote_enabled=False)
        )


def test_latency_propagates_to_every_spec(idle_graph):
    specs = plan_recorders(idle_graph, CaptureConfig(latency="250ms"))

    assert all(s.latency == "250ms" for s in specs)


def test_queue_drops_instead_of_blocking():
    queue = DroppingQueue(maxsize=2)

    assert queue.put("a") is True
    assert queue.put("b") is True
    assert queue.put("c") is False
    assert queue.dropped == 1


def test_drop_logging_is_rate_limited(caplog):
    queue = DroppingQueue(maxsize=1)
    queue.put("keep")

    for _ in range(DROP_LOG_EVERY * 2):
        queue.put("drop")

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 2  # one per DROP_LOG_EVERY, not one per drop


def test_queue_size_is_about_forty_seconds_of_audio():
    assert QUEUE_BLOCKS == 400


def test_waits_for_the_capture_node_to_register(idle_graph):
    from dataclasses import replace

    from sidetap_live.graph import PwNode

    capture = PipeWireCapture(
        config=CaptureConfig(remote_enabled=False),
        graph=FakeGraphSource(idle_graph),
        launcher=FakeLauncher(),
        linker=None,
        clock=FakeClock(),
    )
    recorder = capture.recorders[MIC]
    registered = replace(
        idle_graph,
        nodes=idle_graph.nodes
        + (
            PwNode(
                id=70,
                serial=2000,
                name=recorder.node_name,
                description="",
                media_class="Stream/Input/Audio",
            ),
        ),
    )
    capture._graph = FakeGraphSource(idle_graph, registered)

    capture.await_capture_node(recorder)  # must not raise


def test_missing_capture_node_is_a_diagnosable_error(idle_graph):
    clock = FakeClock()
    capture = PipeWireCapture(
        config=CaptureConfig(remote_enabled=False),
        graph=FakeGraphSource(idle_graph),
        launcher=FakeLauncher(),
        linker=None,
        clock=clock,
    )

    with pytest.raises(CaptureError) as excinfo:
        capture.await_capture_node(capture.recorders[MIC])

    # This means pw-record itself is broken, so say how to check that.
    assert "pw-record --target=0" in str(excinfo.value)
    assert clock.monotonic() >= NODE_APPEAR_TIMEOUT_S


def test_pump_puts_timestamped_chunks(idle_graph):
    launcher = FakeLauncher(script=b"\x01" * (BLOCK_BYTES * 3))
    clock = FakeClock()
    capture = PipeWireCapture(
        config=CaptureConfig(remote_enabled=False),
        graph=FakeGraphSource(idle_graph),
        launcher=launcher,
        linker=None,
        clock=clock,
    )
    # Deliberately not capture.start(): that would start a pump thread and
    # race this one for the same stream.
    recorder = capture.recorders[MIC]
    recorder.start()
    capture.pump(MIC, recorder)

    chunks = [capture.queues[MIC].get(timeout=0) for _ in range(3)]
    assert all(isinstance(c, AudioChunk) for c in chunks)
    assert all(len(c.pcm) == BLOCK_BYTES for c in chunks)
    assert [c.track for c in chunks] == [MIC, MIC, MIC]


def test_pump_timestamps_chunks_from_the_clock(idle_graph):
    class TickingClock(FakeClock):
        def monotonic(self) -> float:
            self.now += 0.1
            return self.now

    launcher = FakeLauncher(script=b"\x01" * (BLOCK_BYTES * 3))
    capture = PipeWireCapture(
        config=CaptureConfig(remote_enabled=False),
        graph=FakeGraphSource(idle_graph),
        launcher=launcher,
        linker=None,
        clock=TickingClock(),
    )
    recorder = capture.recorders[MIC]
    recorder.start()
    capture.pump(MIC, recorder)

    stamps = [capture.queues[MIC].get(timeout=0).t_start for _ in range(3)]

    # The field the sibling test is named for but never checks. Timestamps
    # must advance, and must be relative to the capture's own origin.
    assert stamps == sorted(stamps)
    assert len(set(stamps)) == 3
    assert stamps[0] >= 0.0


def test_the_capture_says_what_its_timestamps_count_from(idle_graph):
    """For the microphone gate, which compares when a block was captured
    with times it takes from the clock itself."""
    clock = FakeClock(start=42.0)
    capture = PipeWireCapture(
        config=CaptureConfig(remote_enabled=False),
        graph=FakeGraphSource(idle_graph),
        launcher=FakeLauncher(script=b"\x01" * BLOCK_BYTES),
        linker=None,
        clock=clock,
    )
    assert capture.t0 == 42.0
    clock.advance(3.0)
    recorder = capture.recorders[MIC]
    recorder.start()
    capture.pump(MIC, recorder)

    chunk = capture.queues[MIC].get(timeout=0)
    assert capture.t0 + chunk.t_start == 45.0


def _mic_only_capture(idle_graph, blocks: int = 3) -> PipeWireCapture:
    return PipeWireCapture(
        config=CaptureConfig(remote_enabled=False),
        graph=FakeGraphSource(idle_graph),
        launcher=FakeLauncher(script=b"\x01" * (BLOCK_BYTES * blocks)),
        linker=None,
        clock=FakeClock(),
    )


def test_an_observer_is_shown_each_chunk_before_it_is_queued(idle_graph):
    """On the capture thread, so whoever watches a track hears of a block
    whether or not that track's pump is alive to read it. The microphone
    gate watches the call this way: an incoming direction that has died is
    exactly when the original is playing raw from the loudspeakers."""
    capture = _mic_only_capture(idle_graph)
    queued_when_seen = []
    seen = []

    def observe(chunk):
        seen.append(chunk)
        queued_when_seen.append(capture.queues[MIC].accepted)

    capture.observe(MIC, observe)
    recorder = capture.recorders[MIC]
    recorder.start()
    capture.pump(MIC, recorder)

    queued = [capture.queues[MIC].get(timeout=0) for _ in range(3)]
    assert seen == queued
    assert queued_when_seen == [0, 1, 2]


def test_an_observer_sees_only_its_own_track(idle_graph):
    capture = _mic_only_capture(idle_graph)
    seen = []
    capture.observe(REMOTE, seen.append)
    recorder = capture.recorders[MIC]
    recorder.start()
    capture.pump(MIC, recorder)
    assert seen == []


def test_an_observer_that_raises_does_not_stop_the_capture(idle_graph, caplog):
    """It is dropped and said so, once. A watcher's bug must not become a
    track delivering nothing."""
    capture = _mic_only_capture(idle_graph)
    calls = []

    def broken(chunk):
        calls.append(chunk)
        raise RuntimeError("boom")

    capture.observe(MIC, broken)
    recorder = capture.recorders[MIC]
    recorder.start()
    capture.pump(MIC, recorder)

    assert capture.queues[MIC].accepted == 3
    assert len(calls) == 1
    assert not capture.observers.get(MIC)
    assert any("observer" in r.getMessage() for r in caplog.records)


def test_a_track_can_have_several_observers(idle_graph):
    """The microphone gate and the recording both watch the call."""
    capture = _mic_only_capture(idle_graph)
    first, second = [], []
    capture.observe(MIC, first.append)
    capture.observe(MIC, second.append)
    recorder = capture.recorders[MIC]
    recorder.start()
    capture.pump(MIC, recorder)

    assert len(first) == 3
    assert second == first


def test_an_observer_that_raises_leaves_the_others_watching(idle_graph, caplog):
    """Each fails alone. A recording that cannot write must not take the
    microphone gate with it, and the other way round."""
    capture = _mic_only_capture(idle_graph)
    calls = []
    seen = []

    def broken(chunk):
        calls.append(chunk)
        raise RuntimeError("boom")

    capture.observe(MIC, broken)
    capture.observe(MIC, seen.append)
    recorder = capture.recorders[MIC]
    recorder.start()
    capture.pump(MIC, recorder)

    assert len(calls) == 1
    assert len(seen) == 3
    assert capture.observers[MIC] == [seen.append]


def test_pump_marks_a_track_dead_when_pw_record_exits(idle_graph):
    launcher = FakeLauncher(script=b"")
    capture = PipeWireCapture(
        config=CaptureConfig(remote_enabled=False),
        graph=FakeGraphSource(idle_graph),
        launcher=launcher,
        linker=None,
        clock=FakeClock(),
    )
    recorder = capture.recorders[MIC]
    recorder.start()
    launcher.processes[0].die(returncode=1, stderr="no such target")

    capture.pump(MIC, recorder)

    # Silent death means the track goes quiet for the rest of the meeting.
    assert capture.dead_tracks == {MIC}
    assert capture.all_tracks_dead() is True


def test_start_then_shutdown_leaves_no_thread_running(idle_graph):
    launcher = FakeLauncher(script=b"\x01" * (BLOCK_BYTES * 2))
    capture = PipeWireCapture(
        config=CaptureConfig(remote_enabled=False),
        graph=FakeGraphSource(idle_graph),
        launcher=launcher,
        linker=None,
        clock=FakeClock(),
    )

    capture.start()
    assert len(capture._threads) == 1  # one pump, no tap without --app

    capture.shutdown()

    assert capture.stop.is_set()
    assert all(not thread.is_alive() for thread in capture._threads)


def test_shutdown_is_safe_to_call_twice(idle_graph):
    capture = PipeWireCapture(
        config=CaptureConfig(remote_enabled=False),
        graph=FakeGraphSource(idle_graph),
        launcher=FakeLauncher(script=b""),
        linker=None,
        clock=FakeClock(),
    )
    capture.start()

    capture.shutdown()
    capture.shutdown()  # a second Ctrl-C must not raise


def test_shutdown_joins_a_pump_parked_on_read(idle_graph):
    # A real pump spends almost all of a meeting blocked in read(), waiting
    # for the next block. Terminating pw-record closes its stdout, which is
    # what releases it. Without a join, shutdown() would return while that
    # thread was still unwinding.
    released = threading.Event()

    class ParkedStream(io.BytesIO):
        def read(self, size=-1):  # type: ignore[override]
            released.wait(timeout=5)
            return b""

    class ParkingLauncher(FakeLauncher):
        def spawn(self, argv):
            process = super().spawn(argv)
            process._stdout = ParkedStream()
            inner = process.terminate

            def terminate():
                inner()
                released.set()

            process.terminate = terminate  # type: ignore[method-assign]
            return process

    capture = PipeWireCapture(
        config=CaptureConfig(remote_enabled=False),
        graph=FakeGraphSource(idle_graph),
        launcher=ParkingLauncher(),
        linker=None,
        clock=FakeClock(),
    )

    capture.start()
    assert capture._threads[0].is_alive(), "pump should be parked on read()"

    capture.shutdown()

    assert all(not thread.is_alive() for thread in capture._threads)


def test_the_queue_counts_arrivals_as_well_as_drops():
    """An unlinked capture node delivers zero bytes, not silence.

    Nothing downstream can tell that apart from nobody talking, so the arrival
    counter is the only signal that distinguishes a dead track from a quiet
    one.
    """
    q = DroppingQueue(maxsize=2)
    assert q.accepted == 0
    assert q.put(b"a") is True
    assert q.put(b"b") is True
    assert q.accepted == 2
    assert q.put(b"c") is False, "the queue was meant to be full here"
    assert q.accepted == 2, "a dropped block is not an arrival"
    assert q.dropped == 1
