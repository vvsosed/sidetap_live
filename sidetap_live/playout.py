"""Speak translated audio, duck the original, bound the backlog.

One long-lived pw-cat per direction, fed raw PCM. Between chunks this writes
silence rather than stopping, which keeps pw-cat's buffer primed and the
loop paced at realtime.

The duck is driven by speech in the output, not by the remote party speaking,
so a dead pipeline cannot leave the duck closed: no speech out, no duck.
"""

from __future__ import annotations

import logging
import threading
import time
from array import array
from collections.abc import Callable

from .ports import AudioSink, VolumeControl
from .types import (
    DUCK_HOLD_S,
    LAG_CAP_S,
    TARGET_LATENCY_S,
    TTS_BYTES_PER_S,
    TTS_RATE,
    Direction,
)

log = logging.getLogger(__name__)

CHUNK_MS = 20
CHUNK_BYTES = TTS_BYTES_PER_S * CHUNK_MS // 1000
SILENCE_CHUNK = b"\x00" * CHUNK_BYTES

# Ticks without a full chunk before the tail is flushed padded. 200 ms: long
# enough not to pad (and stutter) a producer delivering in small pieces, short
# enough that a real tail does not sit in the buffer.
STARVE_LIMIT_TICKS = 10

# Silent ticks before the duck reopens; see DUCK_HOLD_S.
DUCK_HOLD_TICKS = max(1, int(DUCK_HOLD_S * 1000 / CHUNK_MS))

# Peak below which a frame is padding FOR THE DRAIN. Deliberately not
# SPEECH_PEAK, which answers "is the model translating", for the duck:
# experiment 6 measured OUT's speech median at 591 on one call and 3475 on
# the next, against IN's 5480, so a drain keyed on 2000 ate most genuine OUT
# speech - which the remote party then never hears at all. Between
# utterances the model emits exact digital silence: 21.2% of the IN stream,
# 48.0% of OUT. 64 leaves room for dither and a DC offset and sits an order
# of magnitude below either measured speech level.
DRAIN_PEAK = 64

# Between two tries of a volume command that failed. One that hangs paces
# itself; this is for one that fails at once.
DUCK_RETRY_S = 0.1
# How long the end of playout waits for a command in flight: longer than
# VOLUME_TIMEOUT_S, and with the last open after it still inside run.py's
# SHUTDOWN_JOIN_S.
DUCK_JOIN_S = 1.5

# Shortest quiet run the drain may touch. Clear speech routinely contains a
# quiet 20 ms frame inside a word, so keying on single frames clips
# consonants - and restricting the drain to the head does not help, because
# tick() walks the head onto the dip. A run this long is a pause between
# words or sentences, never a dip inside one.
MIN_DRAIN_RUN_MS = 200
MIN_DRAIN_RUN_FRAMES = MIN_DRAIN_RUN_MS // CHUNK_MS

# Left behind at every pause the drain touches. Removing a pause outright
# splices two sentences together, and keeps the duck shut across a gap that
# is no longer there, so the original stays muted through it.
KEEP_PAUSE_MS = 100
KEEP_PAUSE_FRAMES = KEEP_PAUSE_MS // CHUNK_MS

# Seconds of drained padding between log lines. The drain fires on most
# submits once the queue is over target - ~4/s/direction, 250 ms chunks
# (experiment 6) - and logs while _drain_pass_locked holds the lock tick()
# needs every 20 ms, so a per-cut log under -v is a synchronous write on the
# audio path: ~14,000 passes over a 30 min call, more lines once a pass cuts
# several runs. Rate-limited, the cumulative total is still exact.
DRAIN_LOG_EVERY_S = 5.0

# Frames from the head the drain will examine. The scan runs under the lock
# tick() needs every 20 ms, and a queue of solid speech offers nothing to
# remove however far it is walked - so bound the work rather than re-walking
# 30 s of speech on every submit. 2 s is well past TARGET_LATENCY_S: a pause
# further out than that cannot be what is holding the latency up.
DRAIN_SCAN_FRAMES = 100

# Peak amplitude, out of 32767, above which a 20 ms OUTPUT frame counts as
# speech. The model streams output even with nothing to translate; measured
# (docs/experiments/02-voice-stability.md), the idle stream never peaked above
# 1078, while 75.5% of translating frames exceeded 1000. 2000 keeps the idle
# stream reading as silence, so the duck reopens.
SPEECH_PEAK = 2000


def find_silence_boundary(
    pcm: bytearray, frame_bytes: int = CHUNK_BYTES, threshold: int = SPEECH_PEAK
) -> int | None:
    """Byte offset of the first low-energy frame, or None if there is none.

    The lag cap drops backlog here, at a pause, rather than mid-word. Not a
    speech test; use has_speech() for that. A trailing partial frame is not
    examined, as it may yet be filled.
    """
    for start in range(0, len(pcm) - frame_bytes + 1, frame_bytes):
        samples = array("h")
        samples.frombytes(bytes(pcm[start : start + frame_bytes]))
        if max(abs(s) for s in samples) < threshold:
            return start
    return None


def leading_silence_bytes(
    pcm, frame_bytes: int = CHUNK_BYTES, threshold: int = SPEECH_PEAK
) -> int:
    """Bytes of quiet frames at the head, rounded to whole frames.

    For the lag cap when the buffer starts in a pause: there
    `find_silence_boundary` answers 0, and cutting nothing makes no progress.
    """
    offset = 0
    while offset + frame_bytes <= len(pcm):
        samples = array("h")
        samples.frombytes(bytes(pcm[offset : offset + frame_bytes]))
        if max(abs(s) for s in samples) >= threshold:
            break
        offset += frame_bytes
    return offset


def has_speech(pcm: bytes, frame_bytes: int = CHUNK_BYTES,
               threshold: int = SPEECH_PEAK) -> bool:
    """Does this buffer carry speech anywhere in it?

    NOT `find_silence_boundary(...) is None`: speech often contains a quiet
    frame inside a word, so that would read speech as silence and switch
    sessions mid-word on rotation.

    A short buffer is judged whole rather than ignored: the caller needs an
    answer about the bytes it has.
    """
    if not pcm:
        return False
    for start in range(0, max(len(pcm) - frame_bytes + 1, 1), frame_bytes):
        frame = pcm[start : start + frame_bytes]
        if len(frame) < 2:
            continue
        samples = array("h")
        samples.frombytes(bytes(frame[: len(frame) // 2 * 2]))
        if samples and max(abs(s) for s in samples) >= threshold:
            return True
    return False


class DuckControl:
    """Silences (or lowers) the remote party's original while we speak.

    close() and open() say what is wanted and, once start() has been called,
    return at once: a thread of the duck's own runs the command. They used to
    run it themselves, on the playout thread, and on 2026-12-16 a wpctl that
    hung for 11 s held the translation to 3 chunks a second instead of 50.

    Before start() and after finish() there is no thread, and the caller runs
    the command.
    """

    def __init__(
        self,
        volume: VolumeControl,
        object_id: int | Callable[[], int | None],
        level: float = 0.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        """`object_id` may be a callable, and for a live session it must be.

        The duck registers with the graph after Router.engage() returns, so its
        id is unknown when this is built, and resolving it on each transition
        picks it up once it appears.

        `level` is what "closed" means: 0.0 replaces the original entirely,
        0.2 holds it under the translation like an interpreting booth.
        """
        self._volume = volume
        self._object_id = object_id
        self._level = level
        self._clock = clock
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self._stopping = False
        self._want_closed = False
        # The last state a command confirmed, and whether anything has been
        # tried since. A command that failed may have worked: one killed for
        # taking too long can have reached the server first.
        self._closed = False
        self._sure = True
        # State changes, failed set_volume calls, and whether the latest
        # attempt failed. A failure used to vanish - False, retried on the
        # next tick - which is how a duck that could not close played the
        # original at full volume under every translation with nothing
        # recorded. A duck with no id yet is not a failure: close() is owed,
        # and the next try picks it up.
        self.transitions = 0
        self.failures = 0
        self.failing = False
        # When the current run of failures began, and how many it has.
        self._failing_since = 0.0
        self._failed_tries = 0

    def start(self) -> None:
        with self._cond:
            if self._thread is not None:
                return
            self._stopping = False
            self._thread = threading.Thread(target=self._run, name="duck", daemon=True)
            self._thread.start()

    def finish(self) -> None:
        """Stop the thread and leave the duck open."""
        thread = self._thread
        if thread is not None:
            with self._cond:
                self._stopping = True
                self._cond.notify_all()
            thread.join(DUCK_JOIN_S)
            self._thread = None
        self.open()

    def close(self) -> None:
        self._ask(True)

    def open(self) -> None:
        self._ask(False)

    @property
    def is_open(self) -> bool:
        return not self._closed

    def _ask(self, closed: bool) -> None:
        with self._cond:
            if closed != self._want_closed:
                self._want_closed = closed
                self._cond.notify_all()
            if self._thread is not None:
                return
        if self._owed():
            self._try()

    def _owed(self) -> bool:
        return self._want_closed != self._closed or not self._sure

    def _run(self) -> None:
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._stopping or self._owed())
                if self._stopping:
                    return
            began = self._clock()
            try:
                done = self._try()
            except Exception:
                # A dead thread would leave the duck where it is for the rest
                # of the call. Said once a spell: it is tried again at once.
                if not self.failing:
                    log.exception("the duck could not be moved")
                self._failed(began)
                done = False
            if not done:
                with self._cond:
                    if not self._stopping:
                        # Woken early by a change of mind, which is what the
                        # next try then carries out.
                        self._cond.wait(DUCK_RETRY_S)

    def _try(self) -> bool:
        closed = self._want_closed
        object_id = self._object_id() if callable(self._object_id) else self._object_id
        if object_id is None:
            return False
        self._sure = False
        began = self._clock()
        if not self._volume.set_volume(object_id, self._level if closed else 1.0):
            self._failed(began)
            return False
        self._closed = closed
        self._sure = True
        self.transitions += 1
        if self.failing:
            self.failing = False
            log.info(
                "the duck moves again, after %.1f s and %d failed tries",
                self._clock() - self._failing_since,
                self._failed_tries,
            )
        return True

    def _failed(self, began: float) -> None:
        if not self.failing:
            self.failing = True
            self._failing_since = began
            self._failed_tries = 0
        self.failures += 1
        self._failed_tries += 1


class Playout:
    """One direction's output: a pending buffer drained one chunk per tick."""

    def __init__(
        self,
        direction: Direction,
        sink: AudioSink,
        *,
        duck: DuckControl | None = None,
        lag_cap_s: float = LAG_CAP_S,
        target_latency_s: float = TARGET_LATENCY_S,
        clock: Callable[[], float] | None = None,
        on_speech: Callable[[], None] | None = None,
    ):
        self.direction = direction
        self._clock = clock or time.monotonic
        # Chunks handed to the sink, silence included: whether the thread is
        # ticking at all, for the probe.
        self.written = 0
        # When the current sink write began, None between writes. Read from
        # the pump, because the playout thread cannot report a write it is
        # stuck inside. See write_blocked_s.
        self._write_started: float | None = None
        self.dropped_s = 0.0
        # Padding discarded to hold the latency target. Deliberately NOT
        # folded into dropped_s: that one means the cap cut translated audio,
        # which is a quality loss worth alarming about, and this one is the
        # routine disposal of bytes that carry no speech.
        self.squelched_s = 0.0
        # Discarded because playout was suppressed. A third category on
        # purpose: not a quality loss like dropped_s, and not padding like
        # squelched_s - it is translated speech that nobody wants, because
        # the conversation it translates happened unmediated.
        self.suppressed_s = 0.0
        self.spoken_s = 0.0
        self.suppressed = False
        self._sink = sink
        self._duck = duck
        # Called on this thread for each chunk of speech, before it is
        # written. The microphone gate listens here: the write is where this
        # thread blocks, and what is written is heard ~0.4 s later.
        self._on_speech = on_speech
        self._lag_cap_s = lag_cap_s
        self._target_latency_s = target_latency_s
        self._logged_squelched_s = 0.0
        self._lock = threading.Lock()
        self._pending = bytearray()
        self._starved = 0
        self._idle_ticks = DUCK_HOLD_TICKS

    @property
    def duck(self) -> DuckControl | None:
        return self._duck

    def submit(self, pcm: bytes) -> None:
        with self._lock:
            if self.suppressed:
                # tick() consumes nothing while suppressed, so queueing here
                # filled the buffer to LAG_CAP_S with audio nobody can want -
                # the conversation during bypass is unmediated - and leaving
                # bypass handed back ~28 s of it. It also made _trim_locked
                # rescan a 30 s buffer on every submit, on the playout
                # thread, for the whole bypass.
                self.suppressed_s += len(pcm) / TTS_BYTES_PER_S
                return
            self._pending.extend(pcm)
            # Drain first. Padding removed here is backlog the cap never sees,
            # which is the difference between the cap staying a safety valve
            # and becoming the thing that holds a 30 s delay in place.
            self._drain_locked()
            self._trim_locked()

    def backlog_s(self) -> float:
        with self._lock:
            return len(self._pending) / TTS_BYTES_PER_S

    def flush(self) -> float:
        """Drop everything not yet handed to the sink. Returns seconds dropped.

        Audio already written to pw-cat cannot be recalled and still plays.
        """
        with self._lock:
            seconds = len(self._pending) / TTS_BYTES_PER_S
            self._pending.clear()
            self._starved = 0
            return seconds

    def set_suppressed(self, value: bool) -> None:
        """Throw the queue away on BOTH edges of suppression.

        Entering, because the translation of an unmediated conversation is
        stale before it could play. Leaving, because anything that slipped in
        belongs to that window - submit() discards while suppressed, so this
        is the backstop for the chunk that races the flag, not the mechanism.

        The flag is set before the flush, so a concurrent submit either sees
        suppression and discards, or is flushed here.
        """
        self.suppressed = value
        self.flush()

    def _drain_locked(self) -> None:
        """Discard keep-alive padding so the queue stops hoarding latency.

        The model holds its audio channel open whether or not it has anything
        to translate, so inflow is padding plus speech and runs over realtime:
        experiment 6 measured 1.089x on IN and 1.123x on OUT against the
        probe's own wall clock, with bursts at 2x, so roughly 10% to shed.
        Playout drains at exactly realtime, so the surplus becomes queue
        depth, and queue depth is not a statistic: it is the delay you hear.
        Left alone it ratchets to LAG_CAP_S within the first minute and stays
        pinned there, and the cap then discards real audio to hold the line -
        1,688 s of it on the 2026-10-05 call, 89% of its IN stream, though
        experiment 6 traced most of that backlog to the suppression bug, not
        to inflow. (The 1.89x inflow and ~37% speech share once quoted here
        were inferred as `(call + cap_discarded) / call`, blaming inflow for
        the suppression bug's discards.)

        Three constraints, each of which a simpler version got wrong:

        - **Compact from anywhere in the window, not just the head.** Removing
          the single leading quiet run once per submit is rate-limited by
          submits per second. live.py emits one AudioOut per server message,
          so the chunk size is the model's choice: at 100 ms chunks that
          version fell 30 s behind and let the cap cut 89 s of speech, while
          the same stream fed one 20 ms frame at a time held 1.0 s.
        - **Only runs of at least MIN_DRAIN_RUN_FRAMES**, see that constant:
          single quiet frames are dips inside words.
        - **Leave KEEP_PAUSE_FRAMES behind**, see that constant: erasing a
          pause splices two sentences and holds the duck shut.

        What this cannot do is bound latency below the model's generation
        lead: during one long uninterrupted stretch the queue holds real
        speech, and dropping it would lose words. That needs time-stretching,
        not dropping, and the cap stays the backstop for the pathological case.
        """
        target_bytes = int(self._target_latency_s * TTS_BYTES_PER_S)
        while self._drain_pass_locked(target_bytes):
            pass

    def _drain_pass_locked(self, target_bytes: int) -> bool:
        """One windowed compaction pass. True if it removed anything.

        A pass can only free what lies inside DRAIN_SCAN_FRAMES of the head,
        so the caller repeats it: without that, a buffer deeper than the
        window is left above target until the next submit happens to arrive.
        """
        excess = len(self._pending) - target_bytes
        if excess <= 0:
            return False
        limit = min(len(self._pending) // CHUNK_BYTES, DRAIN_SCAN_FRAMES)
        if limit < MIN_DRAIN_RUN_FRAMES:
            return False

        # One conversion for the whole window, then max/min per frame on the
        # array: an abs() genexp per sample made this the hot spot.
        region = array("h")
        region.frombytes(bytes(self._pending[: limit * CHUNK_BYTES]))
        per_frame = CHUNK_BYTES // 2
        cache: list[bool | None] = [None] * limit

        def quiet(frame: int) -> bool:
            known = cache[frame]
            if known is None:
                block = region[frame * per_frame : (frame + 1) * per_frame]
                known = max(block) < DRAIN_PEAK and min(block) > -DRAIN_PEAK
                cache[frame] = known
            return known

        cuts: list[tuple[int, int]] = []
        removed = 0
        frame = 0
        while frame < limit and removed < excess:
            if not quiet(frame):
                frame += 1
                continue
            run_end = frame + 1
            while run_end < limit and quiet(run_end):
                run_end += 1
            if run_end - frame >= MIN_DRAIN_RUN_FRAMES:
                spare = run_end - frame - KEEP_PAUSE_FRAMES
                wanted = -(-(excess - removed) // CHUNK_BYTES)
                drop = min(spare, wanted)
                if drop > 0:
                    cuts.append((frame, frame + drop))
                    removed += drop * CHUNK_BYTES
            frame = run_end

        if not cuts:
            return False
        kept = bytearray()
        previous = 0
        for cut_from, cut_to in cuts:
            kept += self._pending[previous * CHUNK_BYTES : cut_from * CHUNK_BYTES]
            previous = cut_to
        kept += self._pending[previous * CHUNK_BYTES :]
        self._pending = kept
        self.squelched_s += removed / TTS_BYTES_PER_S
        if self.squelched_s - self._logged_squelched_s >= DRAIN_LOG_EVERY_S:
            self._logged_squelched_s = self.squelched_s
            log.debug(
                "%s playout drained %.1fs of padding in total, %.1fs queued",
                self.direction.value,
                self.squelched_s,
                len(self._pending) / TTS_BYTES_PER_S,
            )
        return True

    def _trim_locked(self) -> None:
        """Drop the head of the buffer, but only at a pause in the output.

        Cutting mid-word is worse than running long, so a buffer with no
        quiet frame is left alone.
        """
        while len(self._pending) / TTS_BYTES_PER_S > self._lag_cap_s:
            cut = find_silence_boundary(self._pending)
            if cut is None:
                return
            if cut == 0:
                # The buffer opens on a pause, which is common because the
                # model streams near-silence when idle. Drop that pause so the
                # next iteration can reach the boundary after it. It advances
                # at least one frame, so the loop cannot spin.
                cut = leading_silence_bytes(self._pending)
            del self._pending[:cut]
            self.dropped_s += cut / TTS_BYTES_PER_S
            log.warning(
                "%s playout %.1fs behind; dropped %.1fs at a pause (%.1fs total)",
                self.direction.value,
                len(self._pending) / TTS_BYTES_PER_S,
                cut / TTS_BYTES_PER_S,
                self.dropped_s,
            )

    def _take_locked(self) -> bytes | None:
        if len(self._pending) >= CHUNK_BYTES:
            chunk = bytes(self._pending[:CHUNK_BYTES])
            del self._pending[:CHUNK_BYTES]
            self._starved = 0
            return chunk
        if self._pending and self._starved >= STARVE_LIMIT_TICKS:
            # The producer has stopped, not fallen behind, so padding the
            # tail once is safe; padding on every tick would stutter.
            chunk = bytes(self._pending) + b"\x00" * (CHUNK_BYTES - len(self._pending))
            self._pending.clear()
            self._starved = 0
            return chunk
        self._starved += 1
        return None

    def tick(self) -> bool:
        """Write exactly one chunk. True if it carried speech.

        The duck follows SPEECH in the output, not the presence of bytes: the
        model streams output continuously, so a byte trigger would close the
        duck for the whole call. Silent chunks are still written, to keep
        pw-cat primed and the loop paced.
        """
        if self.suppressed:
            if self._duck is not None:
                self._duck.open()
            self._write(SILENCE_CHUNK)
            return False

        with self._lock:
            chunk = self._take_locked()

        if chunk is None:
            chunk = SILENCE_CHUNK
            speech = False
        else:
            speech = has_speech(chunk)

        if speech:
            self._idle_ticks = 0
            self.spoken_s += CHUNK_MS / 1000
            if self._on_speech is not None:
                self._on_speech()
            if self._duck is not None:
                self._duck.close()
        else:
            self._idle_ticks += 1
            if self._duck is not None and self._idle_ticks >= DUCK_HOLD_TICKS:
                self._duck.open()

        self._write(chunk)
        return speech

    def _write(self, chunk: bytes) -> None:
        self._write_started = self._clock()
        try:
            self._sink.write(chunk)
        finally:
            self._write_started = None
            self.written += 1

    def write_blocked_s(self) -> float:
        """Seconds the playout thread has spent inside the current write.

        0.0 between writes. pw-cat paces the loop by blocking this call for
        one chunk at a time, ~20 ms once its pipe is full, so a whole second
        means nothing is draining the pipe: the model's audio is arriving,
        being consumed, and reaching nobody. Judged on the pump against
        SINK_STALL_S, because the thread that could notice is the one stuck.
        """
        started = self._write_started
        if started is None:
            return 0.0
        return max(0.0, self._clock() - started)

    def run(self, stop: threading.Event) -> None:
        """Pace comes from the sink.

        pw-cat blocks on write once its buffer is full, so this loop runs at
        real time with no sleep. A failed PwCatSink returns at once, so the
        loop then waits on its own rather than pinning a core.

        The finally opens the duck unconditionally: a duck stuck closed
        silences the person you are talking to.
        """
        if self._duck is not None:
            self._duck.start()
        try:
            while not stop.is_set():
                try:
                    self.tick()
                except Exception:
                    # One bad chunk must not end playout; on OUT there is no
                    # raw path to fall back to. The wait stops a persistently
                    # failing tick from spinning.
                    log.exception("%s playout tick failed", self.direction.value)
                    stop.wait(CHUNK_MS / 1000)
                    continue
                if getattr(self._sink, "failed", False):
                    stop.wait(CHUNK_MS / 1000)
        finally:
            try:
                if self._duck is not None:
                    self._duck.finish()
            finally:
                self._sink.close()


def earcon(duration_s: float = 0.25, frequency: float = 880.0, level: float = 0.25) -> bytes:
    """A short tone for the dead-air alarm.

    During a call you are not watching the dashboard, so a silent OUT failure
    has to make a sound. Generated with math.sin; the audio path has no numpy.
    """
    import math
    import struct

    samples = int(TTS_BYTES_PER_S * duration_s) // 2
    amplitude = int(32767 * level)
    return b"".join(
        struct.pack("<h", int(amplitude * math.sin(2 * math.pi * frequency * i / TTS_RATE)))
        for i in range(samples)
    )
