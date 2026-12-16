"""The call's incoming audio as a WAV file, behind --record-in.

Nothing here talks to a model. The file is for work after the call that
the live model cannot do, telling the remote speakers apart first of all:
the Live API has no speaker labels, and the model that has them takes a
recording and not a stream.

What is recorded is the incoming track as the capture delivers it: 16 kHz
s16 mono, every remote voice the messenger mixed into one stream. Not the
user's microphone and not the translation. The capture runs for the whole
call whatever the session is doing, so bypass, mute and an idle suspend
leave no hole in it.

Three things carry weight:

- **The file never falls more than GAP_S behind the transcript.** It
  starts at the transcript's zero, and where no audio arrived it gets
  silence in its place. Whatever reads the file afterwards sets its times
  against lines the live model stamped. **It can run ahead**, on a sound
  card that is fast against the system clock, because the only cure is
  cutting audio out and the recording is for its words first. How far is
  measured and logged.
- **It can never slow the call.** `note()` runs on the capture thread, the
  one feeding the live session, so it only puts the block on a bounded
  queue. A disk that stalls or fills costs the recording audio, counted and
  reported, and the call nothing.
- **A killed process keeps the file.** The header is brought up to date as
  the call goes, so a crash loses the last second or so and not the
  meeting.
"""

from __future__ import annotations

import errno
import logging
import queue
import shutil
import struct
import threading
from collections import deque
from collections.abc import Callable
from pathlib import Path

from .types import BLOCK_MS, TARGET_RATE, AudioChunk

log = logging.getLogger(__name__)

SAMPLE_BYTES = 2
# The file is padded once it is this far behind the clock, and not before.
# A block's time is when it was read, and the capture is read in bursts: a
# tighter figure would scatter slivers of silence through continuous speech.
# Looser, and the file drifts from the transcript by up to this much - and
# it does drift: 0.075 s in ten minutes of the real capture (2026-12-14),
# which is this much about once an hour.
GAP_S = 0.5
# How long, by the blocks' own times, blocks must go on arriving that far
# behind before the audio in front of them is taken for missing. A reader
# that fell behind is late too, and nothing is missing: it hands its backlog
# over within milliseconds, each block of it one block less late than the
# one before. Audio that never arrived leaves every later block as late as
# the first. Until the two can be told apart the blocks are held back.
SETTLE_S = 0.5
# Left free on the disk. The transcript is on it too, most of it written when
# the call ends, and it is what the user came for: a recording that filled the
# disk would leave a call with no transcript at all.
RESERVE_BYTES = 100_000_000
# How stale the header may be when the process is killed.
HEADER_EVERY_S = 1.0
# Between the capture thread and the disk: a minute of audio, about 2 MB.
QUEUE_BLOCKS = 60_000 // BLOCK_MS
# How long the writer sleeps on an empty queue before looking at `stop`.
POLL_S = 0.2
# Real seconds shutdown gives the writer to finish what is queued.
CLOSE_TIMEOUT_S = 5.0

_RIFF_SIZE_AT = 4
_DATA_SIZE_AT = 40
_HEADER_BYTES = 44


def _header(rate: int) -> bytes:
    """A canonical 44-byte PCM header with both sizes still at zero."""
    return b"".join((
        b"RIFF", struct.pack("<I", _HEADER_BYTES - 8), b"WAVE",
        b"fmt ", struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * SAMPLE_BYTES,
                             SAMPLE_BYTES, SAMPLE_BYTES * 8),
        b"data", struct.pack("<I", 0),
    ))


class WavTimeline:
    """A WAV whose position is a time.

    `write(pcm, at)` puts audio at `at` seconds. A file that has fallen more
    than GAP_S behind, and stayed there for SETTLE_S, is padded with silence
    first, so position and time agree again. Audio is never dropped or moved
    back for being early: a file ahead of its clock stays ahead, and
    `ahead_s` says how far it got.

    Not thread-safe: one writer.
    """

    def __init__(self, path: Path, *, rate: int = TARGET_RATE):
        self._rate = rate
        # In the file, silence included.
        self._frames = 0
        self._padded_frames = 0
        # Handed to write(), in the file or not.
        self._taken_frames = 0
        self._headed_frames = 0
        self._ahead_s = 0.0
        # Blocks that arrived more than GAP_S behind, until it is known
        # whether audio is missing in front of them: see SETTLE_S.
        self._held: deque[bytes] = deque()
        self._held_frames = 0
        self._held_since = 0.0
        self._held_gap = 0.0
        self._closed = False
        self._file = Path(path).open("wb")
        # Flushed at once: killed before any audio, this is an empty WAV and
        # not a zero-byte file some reader has to be taught about.
        self._file.write(_header(rate))
        self._file.flush()

    @property
    def seconds(self) -> float:
        return self._frames / self._rate

    @property
    def padded_s(self) -> float:
        return self._padded_frames / self._rate

    @property
    def unwritten_s(self) -> float:
        """Audio handed to `write` that is not in the file: what is being
        held back, and after a failed write what could not be written."""
        written = self._frames - self._padded_frames
        return (self._taken_frames - written) / self._rate

    @property
    def ahead_s(self) -> float:
        """The furthest the file has been past its clock. Times read from
        the file are later than the clock's by up to this much."""
        return self._ahead_s

    def write(self, pcm: bytes, at: float) -> None:
        # Counted before anything can fail, so a write that raises leaves
        # this block in `unwritten_s` with the ones it was holding.
        self._taken_frames += len(pcm) // SAMPLE_BYTES
        behind = at - (self._frames + self._held_frames) / self._rate
        if behind <= GAP_S:
            # On time, or a late reader catching up: nothing is missing.
            self._release()
            self._ahead_s = max(self._ahead_s, -behind)
            self._put(pcm)
            return
        if not self._held:
            self._held_since = at
            self._held_gap = behind
        # A block's time is when it was read: each is at least as late as
        # the audio missing in front of it is long, and some are later
        # still. The least late of them is the measure.
        self._held_gap = min(self._held_gap, behind)
        self._held.append(pcm)
        self._held_frames += len(pcm) // SAMPLE_BYTES
        if at - self._held_since >= SETTLE_S:
            self._settle()

    def _settle(self) -> None:
        """What is held is late because audio is missing: silence, then it."""
        self._pad(round(self._held_gap * self._rate))
        self._release()

    def _release(self) -> None:
        while self._held:
            pcm = self._held.popleft()
            self._held_frames -= len(pcm) // SAMPLE_BYTES
            self._put(pcm)

    def _put(self, pcm: bytes) -> None:
        self._file.write(pcm)
        self._frames += len(pcm) // SAMPLE_BYTES
        if self._frames - self._headed_frames >= HEADER_EVERY_S * self._rate:
            self._write_sizes()

    def _pad(self, frames: int) -> None:
        # Whole samples, in pieces: a gap can be minutes long.
        second = bytes(self._rate * SAMPLE_BYTES)
        left = frames
        while left > 0:
            take = min(left, self._rate)
            self._file.write(second[: take * SAMPLE_BYTES])
            self._frames += take
            self._padded_frames += take
            left -= take

    def _write_sizes(self) -> None:
        data = self._frames * SAMPLE_BYTES
        self._file.seek(_RIFF_SIZE_AT)
        self._file.write(struct.pack("<I", _HEADER_BYTES - 8 + data))
        self._file.seek(_DATA_SIZE_AT)
        self._file.write(struct.pack("<I", data))
        self._file.seek(0, 2)
        self._file.flush()
        self._headed_frames = self._frames

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._held:
                # Nothing more is coming to say the gap was not one.
                self._settle()
            self._write_sizes()
        finally:
            self._file.close()


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path.parent).free


def _seconds(pcm: bytes) -> float:
    return len(pcm) / SAMPLE_BYTES / TARGET_RATE


class CallWav:
    """The incoming track, from the capture thread to a file on disk.

    Made in `setup()`, so a file that cannot be created stops the start and
    is printed. After that nothing it does can stop anything: see `note`.

    `offset_s` is how long after the transcript's zero the capture's own
    clock started, so the capture's times land on the transcript's.
    """

    def __init__(
        self,
        path: Path,
        *,
        offset_s: float = 0.0,
        queue_blocks: int = QUEUE_BLOCKS,
        free: Callable[[Path], int] = _free_bytes,
    ):
        self.path = Path(path)
        self._free = free
        self._check_room()
        self._checked_at = 0.0
        self._timeline = WavTimeline(self.path)
        self._offset_s = offset_s
        self._queue: queue.Queue[tuple[bytes, float]] = queue.Queue(maxsize=queue_blocks)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._closed = False
        # Two counts, one writer each, so neither thread can lose the other's
        # addition: what the capture thread could not queue, and what was
        # queued and never taken off the queue. What was taken off and is
        # not in the file is the timeline's to count.
        self._refused_s = 0.0
        self._stranded_s = 0.0
        self._said_falling_behind = False
        # Why the recording ended early, or None. Set once.
        self._failure: str | None = None

    @property
    def lost_s(self) -> float:
        """Audio the capture delivered that is not in the file, and is not
        waiting on the queue for it. Exact once closed; while the call is
        going it includes any blocks held back to judge a gap."""
        return self._refused_s + self._stranded_s + self._timeline.unwritten_s

    @property
    def problem(self) -> str | None:
        """What is wrong with the file, for the exit summary, or None."""
        if self._failure is None and not self.lost_s:
            return None
        lost = f"{self.lost_s:.1f} s of audio lost"
        return lost if self._failure is None else f"{lost}: {self._failure}"

    def _check_room(self) -> None:
        try:
            free = self._free(self.path)
        except OSError:
            return  # a filesystem that cannot say is no reason to stop
        if free < RESERVE_BYTES:
            raise OSError(
                errno.ENOSPC,
                f"{free / 1e6:.0f} MB left on the disk, kept as room for the transcript",
            )

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="call-wav")
        self._thread.start()

    def note(self, chunk: AudioChunk) -> None:
        """One block of the call. On the capture thread: never waits.

        The block's time goes with it, so audio that is lost here turns
        into silence in the file and not into a jump in every later time.
        """
        if self._failure is None:
            try:
                self._queue.put_nowait((chunk.pcm, self._offset_s + chunk.t_start))
                return
            except queue.Full:
                if not self._said_falling_behind:
                    self._said_falling_behind = True
                    log.warning(
                        "recording: the disk is not keeping up with %s, so "
                        "audio is being lost from it. The call is not affected.",
                        self.path,
                    )
        self._refused_s += _seconds(chunk.pcm)

    def _run(self) -> None:
        while True:
            try:
                pcm, at = self._queue.get(timeout=POLL_S)
            except queue.Empty:
                # Only once the queue is empty, so closing writes what is
                # already waiting.
                if self._stop.is_set():
                    return
                continue
            try:
                self._timeline.write(pcm, at)
                # After the write, so that the block is in the file or counted.
                if self._timeline.seconds - self._checked_at >= HEADER_EVERY_S:
                    self._checked_at = self._timeline.seconds
                    self._check_room()
            except Exception as exc:
                # The timeline counts what it took and could not write:
                # this block, and any it was holding back.
                self._failure = str(exc) or type(exc).__name__
                log.exception(
                    "recording: could not write %s, so the recording ends "
                    "here. The call is not affected.", self.path,
                )
                return

    def close(self, timeout: float = CLOSE_TIMEOUT_S) -> None:
        """Write what is queued, finish the header, report. Bounded."""
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                # Left as it is: closing the file under a writer that may
                # wake up is worse than a header a second or so stale.
                self._failure = f"the disk did not finish writing within {timeout:g} s"
                log.error(
                    "recording: %s was still being written after %g s and is "
                    "left as it is; its last moments may be missing",
                    self.path, timeout,
                )
                return
        # Whatever is still queued was never written: the writer has failed,
        # or never started.
        while True:
            try:
                pcm, _ = self._queue.get_nowait()
            except queue.Empty:
                break
            self._stranded_s += _seconds(pcm)
        try:
            self._timeline.close()
        except Exception as exc:
            # A disk that refused a write refuses the close as well, and
            # that has been said once already.
            if self._failure is None:
                self._failure = str(exc) or type(exc).__name__
                log.exception("recording: could not finish %s", self.path)
        log.info(
            "recording: %.1f s saved to %s, %.1f s of it silence where no "
            "audio arrived, %.1f s of audio lost. It ran at most %.1f s ahead "
            "of its clock.",
            self._timeline.seconds, self.path, self._timeline.padded_s,
            self.lost_s, self._timeline.ahead_s,
        )
