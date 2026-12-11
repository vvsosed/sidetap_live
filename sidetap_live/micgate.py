"""The microphone gate, behind --mic-gate: silence for sound, never fewer bytes.

On loudspeakers the microphone hears the call. The translation is picked up
and translated back at the people who said it, the original is echoed to them
the same way, and the outgoing session is woken and billed by a voice that is
not the user's. The messenger's own echo cancellation cannot help: what comes
back is a synthesised voice, seconds late.

While incoming sound is audible, the outgoing direction is handed blocks of
digital silence in place of what the microphone captured. A block is replaced
whole, by one of the same length, so the stream the model receives stays
continuous and on time: this is a mute button pressed by the program, not the
silence-trimming that activity.py exists to rule out. It is off by default,
because with headphones it only costs the user the right to interrupt.

**The price is half-duplex.** Nothing the user says while the call or the
translation is audible reaches the other party, and a cough from anyone during
the user's own sentence cuts a hole in it - OUT has no raw path, so they hear
nothing for that stretch.

Two things reach the loudspeakers, and the program learns of them differently:

- **the translation**, which the incoming playout writes itself, so the gate
  is told before it is heard;
- **the original**, whenever the duck is open, which the program sees only in
  the call's capture - at about the moment the microphone hears it. It is
  watched on the capture thread (PipeWireCapture.observers) and not in front
  of the incoming pump, because a dead incoming direction is exactly when the
  original plays raw.

Measured on 2026-12-11 (line out at 65%, USB microphone at 72%, three bursts
through the playout's own pw-cat and the capture's own pw-record):

- a burst reached the microphone 22.8 dB down, and one of other tones
  about 30 dB down;
- the first microphone block carrying it arrived 483-599 ms after its first
  chunk was written, and the last one 451-579 ms after its last chunk was:
  pw-cat's pipe alone holds 0.34 s;
- in the room it fell 20 dB in 30 ms and was back in the noise inside 100 ms;
- the microphone ran 65-95 ms behind a capture of the same sink. That is less
  than one 100 ms block, so depending on where the block edges fall the
  microphone's block can arrive up to ~35 ms BEFORE the call's block that
  reveals the sound. Hence GatedMic hands blocks over one late.

Then the gate itself was run against the room, with holds of 0.8 s and 0.4 s:
six bursts put 339 leaked 10 ms frames into the raw microphone and none into
what the outgoing pump was handed. The last leaked block arrived up to ~0.7 s
after the playout's last chunk was written and up to ~0.3 s after the call's
last loud block, so both holds were lengthened by 0.1 s to leave 0.2 s.
**That is one room, one volume, and test tones: no call has run with it.**

Under bypass none of this applies: the real microphone is linked straight to
the messenger, the program is not in that path, and the messenger's echo
cancellation is facing an ordinary echo.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import replace

from .playout import has_speech
from .ports import Clock
from .types import AudioChunk

# A block of the call quieter than this does not count as sound. 22.8 dB down,
# a block peaking at 500 reaches the microphone peaking near 36, under that
# microphone's own noise (67 RMS in a quiet room). It is set this high, and
# not at the first non-zero sample, because the gate has to fail OPEN: what a
# messenger's stream carries between utterances is unmeasured, and a threshold
# under it would hold the microphone for the whole call - on the direction
# that has no raw path to fall back to.
MIC_GATE_PEAK = 500

# How long after the last loud block of the call the microphone stays held:
# the microphone's lag behind the tap (95 ms), the room (100 ms) and one block
# of quantisation (100 ms) come to ~0.3 s, which is what was seen; 0.2 s over.
ORIGINAL_HOLD_S = 0.5

# And after the last speech chunk the playout WROTE, which is heard about
# 0.4 s later: the last leaked block arrived up to ~0.7 s after it. Longer
# is safer and costs the user the start of a quick reply, since the
# microphone reopens about half a second after the translation is heard to
# stop.
TRANSLATION_HOLD_S = 0.9


class MicGate:
    """Knows until when the microphone must be heard as silence.

    Told from two threads (the call's capture and the incoming playout) and
    asked from a third (the outgoing pump). Times are the clock's own.
    """

    def __init__(
        self,
        clock: Clock,
        *,
        peak: int = MIC_GATE_PEAK,
        original_hold_s: float = ORIGINAL_HOLD_S,
        translation_hold_s: float = TRANSLATION_HOLD_S,
    ):
        self._clock = clock
        self._peak = peak
        self._original_hold_s = original_hold_s
        self._translation_hold_s = translation_hold_s
        self._lock = threading.Lock()
        self._until = float("-inf")

    def note_original(self, pcm: bytes, at: float) -> None:
        """One block of the call, captured at `at`."""
        if has_speech(pcm, frame_bytes=len(pcm), threshold=self._peak):
            self._hold_until(at + self._original_hold_s)

    def note_translation(self) -> None:
        """The incoming playout is writing speech to the loudspeakers now."""
        self._hold_until(self._clock.monotonic() + self._translation_hold_s)

    def _hold_until(self, until: float) -> None:
        with self._lock:
            if until > self._until:
                self._until = until

    def holds(self, at: float) -> bool:
        """Is a microphone block captured at `at` to be heard as silence?

        Only an end is kept, no beginning: every block still in hand when
        sound is noticed is held. In step that is one block, which is the
        point; a pump that has fallen behind holds a few more than it must.
        """
        with self._lock:
            return at < self._until


class GatedMic:
    """The microphone's capture queue, as the outgoing pump is to hear it.

    One block late: a block is handed over when the next one arrives, and
    judged then, so one that was already in hand when the call's sound was
    noticed is still held. A held block comes out as silence of the same
    length, marked `held`; any other comes out as the very object captured.

    `origin` is the clock reading that the chunks' own timestamps count
    from, so a block is judged by when it was captured and not by when the
    pump got round to it.
    """

    def __init__(
        self,
        chunks,
        gate: MicGate,
        *,
        origin: float,
        on_block: Callable[[bool], None] | None = None,
    ):
        self._chunks = chunks
        self._gate = gate
        self._origin = origin
        self._on_block = on_block
        self._in_hand: AudioChunk | None = None
        self.blocks = 0
        self.held_blocks = 0

    def get(self, timeout: float | None = None) -> AudioChunk:
        """Raises queue.Empty, as the queue does, with nothing to hand over."""
        while True:
            arrived = self._chunks.get(timeout=timeout)
            chunk, self._in_hand = self._in_hand, arrived
            if chunk is not None:
                break
        held = self._gate.holds(self._origin + chunk.t_start)
        self.blocks += 1
        if self._on_block is not None:
            self._on_block(held)
        if not held:
            return chunk
        self.held_blocks += 1
        return replace(chunk, pcm=bytes(len(chunk.pcm)), held=True)
