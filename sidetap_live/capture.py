"""Decide what to capture, then own the recorders, queues and threads."""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .graph import SINK, SOURCE, PwGraph
from .ports import Clock, GraphSource, Linker, ProcessLauncher
from .recorder import Recorder, RecorderSpec
from .tap import AppTap
from .types import MIC, REMOTE, AudioChunk

log = logging.getLogger(__name__)

QUEUE_BLOCKS = 400  # about 40 seconds of audio at 100 ms per block
DROP_LOG_EVERY = 100
NODE_APPEAR_TIMEOUT_S = 5.0
SHUTDOWN_TIMEOUT_S = 2.0


class CaptureError(RuntimeError):
    pass


@dataclass(frozen=True)
class CaptureConfig:
    mic: str | None = None
    remote: str | None = None
    app: str | None = None
    mic_enabled: bool = True
    remote_enabled: bool = True
    latency: str = "100ms"


def plan_recorders(graph: PwGraph, config: CaptureConfig) -> list[RecorderSpec]:
    """Pure: work out what to record from one graph snapshot."""
    specs: list[RecorderSpec] = []

    if config.mic_enabled:
        node = (
            graph.find(config.mic, SOURCE)
            if config.mic
            else graph.node_by_name(graph.default_source or "")
        )
        if node is None:
            raise CaptureError(
                f"No microphone matching {config.mic!r}. Try: sidetap-live devices"
            )
        specs.append(
            RecorderSpec(track=MIC, target=node.serial, latency=config.latency)
        )

    if config.remote_enabled:
        if config.app:
            # No target: AppTap makes the links itself, and autoconnect must be
            # off so WirePlumber does not attach us to the default microphone.
            specs.append(
                RecorderSpec(
                    track=REMOTE,
                    target=None,
                    autoconnect=False,
                    latency=config.latency,
                )
            )
        else:
            # Whole-sink capture via stream.capture.sink: everything playing
            # is captured, notification chimes included.
            node = (
                graph.find(config.remote, SINK)
                if config.remote
                else graph.node_by_name(graph.default_sink or "")
            )
            if node is None:
                raise CaptureError(
                    f"No output device matching {config.remote!r}. "
                    "Try: sidetap-live devices"
                )
            specs.append(
                RecorderSpec(
                    track=REMOTE,
                    target=node.serial,
                    capture_sink=True,
                    latency=config.latency,
                )
            )

    if not specs:
        raise CaptureError("Nothing to capture: both tracks are disabled.")
    return specs


class DroppingQueue:
    """Bounded queue that drops and counts rather than blocking the producer.

    Blocking would stall the stdout pump and then pw-record. Audio is lost
    either way when the consumer falls behind; this way it is counted.
    """

    def __init__(self, maxsize: int = QUEUE_BLOCKS):
        self._queue: queue.Queue = queue.Queue(maxsize=maxsize)
        self.dropped = 0
        # Arrivals, not just losses: an unlinked capture node delivers zero
        # bytes rather than silence, and only this counter shows it.
        self.accepted = 0

    def put(self, item) -> bool:
        try:
            self._queue.put_nowait(item)
            self.accepted += 1
            return True
        except queue.Full:
            self.dropped += 1
            if self.dropped % DROP_LOG_EVERY == 1:
                log.warning(
                    "audio queue full, dropped %d blocks so far "
                    "(is the engine keeping up?)",
                    self.dropped,
                )
            return False

    def get(self, timeout: float | None = None):
        return self._queue.get(timeout=timeout)


class PipeWireCapture:
    def __init__(
        self,
        config: CaptureConfig,
        graph: GraphSource,
        launcher: ProcessLauncher,
        linker: Linker | None,
        clock: Clock,
    ):
        self._config = config
        self._graph = graph
        self._launcher = launcher
        self._linker = linker
        self._clock = clock

        self.stop = threading.Event()
        self.recorders: dict[str, Recorder] = {}
        self.queues: dict[str, DroppingQueue] = {}
        # Per track, in the order added: each is called on the capture
        # thread with each chunk, before it is queued. For the microphone
        # gate, which has to hear of the call's sound even when the incoming
        # pump is not there to read it - a dead incoming direction is when
        # the original plays raw - and for the recording, which must not have
        # holes where a pump fell behind. Add with observe(), before start().
        self.observers: dict[str, list[Callable[[AudioChunk], None]]] = {}
        self.dead_tracks: set[str] = set()
        self._threads: list[threading.Thread] = []
        # What every chunk's t_start counts from, on the injected clock.
        # Public for the microphone gate, which sets a block's capture time
        # against times it reads from that clock itself.
        self.t0 = clock.monotonic()

        for spec in plan_recorders(graph.snapshot(), config):
            self.recorders[spec.track] = Recorder(spec, launcher)
            self.queues[spec.track] = DroppingQueue()

    def observe(self, track: str, observer: Callable[[AudioChunk], None]) -> None:
        """Show `observer` every chunk of `track`, on the capture thread.

        It must not wait for anything: the thread it runs on feeds the live
        call. Before start(), so the pump never sees the list change.
        """
        self.observers.setdefault(track, []).append(observer)

    def start(self) -> None:
        for recorder in self.recorders.values():
            recorder.start()

        for track, recorder in self.recorders.items():
            thread = threading.Thread(
                target=self.pump, args=(track, recorder), daemon=True, name=f"pump-{track}"
            )
            thread.start()
            self._threads.append(thread)

        if self._config.app and REMOTE in self.recorders:
            assert self._linker is not None, "app mode needs a Linker"
            self.await_capture_node(self.recorders[REMOTE])
            tap = AppTap(
                pattern=self._config.app,
                capture_node_name=self.recorders[REMOTE].node_name,
                graph=self._graph,
                linker=self._linker,
                clock=self._clock,
            )
            thread = threading.Thread(
                target=tap.run, args=(self.stop,), daemon=True, name="app-tap"
            )
            thread.start()
            self._threads.append(thread)
            log.info("watching for streams matching %r", self._config.app)

    def await_capture_node(self, recorder: Recorder) -> None:
        """Block until pw-record registers with the graph.

        If it never does, pw-record is broken and linking would silently do
        nothing, so fail loudly with a way to check that.
        """
        deadline = self._clock.monotonic() + NODE_APPEAR_TIMEOUT_S
        while self._clock.monotonic() < deadline:
            if self._graph.snapshot().node_by_name(recorder.node_name) is not None:
                return
            self._clock.sleep(0.2)
        raise CaptureError(
            "Capture node never appeared - is pw-record working? "
            "Test with: pw-record --target=0 /tmp/t.wav"
        )

    def pump(self, track: str, recorder: Recorder) -> None:
        """Move framed blocks from one recorder into its queue."""
        for block in recorder.blocks():
            chunk = AudioChunk(
                track=track,
                pcm=block,
                t_start=self._clock.monotonic() - self.t0,
            )
            # A copy: one that fails is taken out of the list being walked.
            for observe in tuple(self.observers.get(track, ())):
                try:
                    observe(chunk)
                except Exception:
                    # A watcher's bug must not become a track delivering
                    # nothing. Dropped, so it is said once and not per block,
                    # and dropped alone: the others go on watching.
                    log.exception(
                        "an observer of track %r failed and has been dropped",
                        track,
                    )
                    self.observers[track].remove(observe)
            self.queues[track].put(chunk)

        failure = recorder.failure()
        if failure and not self.stop.is_set():
            log.error("capture for track %r stopped: %s", track, failure)
            self.dead_tracks.add(track)

    def all_tracks_dead(self) -> bool:
        return bool(self.recorders) and self.dead_tracks == set(self.recorders)

    def shutdown(self) -> None:
        self.stop.set()
        for recorder in self.recorders.values():
            recorder.stop()
        # One shared budget, not a timeout per thread, so shutdown stays
        # bounded. Real time, not the injected clock: these are real threads.
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT_S
        for thread in self._threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        for track, q in self.queues.items():
            if q.dropped:
                log.warning("track %r dropped %d blocks in total", track, q.dropped)
