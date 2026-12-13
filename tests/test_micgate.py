"""--mic-gate: the outgoing direction hears silence while incoming sound is
audible, so a microphone that can hear the loudspeakers does not send the
call back translated."""

import queue
from array import array

import pytest

from sidetap_live.micgate import (
    MIC_GATE_PEAK,
    ORIGINAL_HOLD_S,
    TRANSLATION_HOLD_S,
    GatedMic,
    MicGate,
)
from sidetap_live.types import BLOCK_BYTES, MIC, AudioChunk
from tests.conftest import FakeClock

SAMPLES = BLOCK_BYTES // 2
# Captured when the capture clock read 100.0, so a chunk's t_start of 1.0 is
# 101.0 on the clock the gate is told about.
ORIGIN = 100.0


def peaking(peak: int) -> bytes:
    """One block that is silent except for a single sample."""
    return array("h", [0] * (SAMPLES - 1) + [peak]).tobytes()


def mic(t_start: float, fill: int = 0x11) -> AudioChunk:
    return AudioChunk(track=MIC, pcm=bytes([fill]) * BLOCK_BYTES, t_start=t_start)


def filled(*chunks: AudioChunk) -> queue.Queue:
    q: queue.Queue = queue.Queue()
    for chunk in chunks:
        q.put(chunk)
    return q


# ---------- the gate ----------


def test_nothing_is_held_before_any_incoming_sound():
    assert MicGate(FakeClock()).holds(0.0) is False


def test_a_loud_block_of_the_original_holds_the_microphone():
    gate = MicGate(FakeClock())
    gate.note_original(peaking(MIC_GATE_PEAK), at=10.0)
    assert gate.holds(10.0)
    assert gate.holds(10.0 + ORIGINAL_HOLD_S - 0.01)
    assert not gate.holds(10.0 + ORIGINAL_HOLD_S)


def test_a_block_too_quiet_to_reach_the_microphone_holds_nothing():
    """The gate has to fail open: a call whose idle noise counted as sound
    would hold the microphone for the whole call."""
    gate = MicGate(FakeClock())
    gate.note_original(peaking(MIC_GATE_PEAK - 1), at=10.0)
    assert not gate.holds(10.0)


def test_loudness_is_the_size_of_the_swing_not_its_sign():
    gate = MicGate(FakeClock())
    gate.note_original(peaking(-MIC_GATE_PEAK), at=10.0)
    assert gate.holds(10.0)


def test_translation_being_played_holds_the_microphone():
    clock = FakeClock(start=5.0)
    gate = MicGate(clock)
    gate.note_translation()
    assert gate.holds(5.0)
    assert gate.holds(5.0 + TRANSLATION_HOLD_S - 0.01)
    assert not gate.holds(5.0 + TRANSLATION_HOLD_S)


def test_the_translation_is_held_for_longer_than_the_original():
    """What the playout writes is heard about 0.4 s later, behind pw-cat's
    pipe; the original is heard at once. Measured on 2026-12-11: the last
    leaked block reached the program up to ~0.7 s after the playout's last
    chunk was written, and up to ~0.3 s after the call's last loud block.
    Shorter than those and the tail of every sentence gets through."""
    assert TRANSLATION_HOLD_S >= 0.7 + 0.2
    assert ORIGINAL_HOLD_S >= 0.3 + 0.2
    assert TRANSLATION_HOLD_S > ORIGINAL_HOLD_S


def test_a_shorter_hold_never_cuts_a_longer_one_short():
    clock = FakeClock(start=5.0)
    gate = MicGate(clock)
    gate.note_translation()
    gate.note_original(peaking(MIC_GATE_PEAK), at=5.1)
    assert gate.holds(5.0 + TRANSLATION_HOLD_S - 0.01)


def test_sound_that_goes_on_keeps_the_microphone_held():
    gate = MicGate(FakeClock())
    for tenth in range(30):
        gate.note_original(peaking(MIC_GATE_PEAK), at=10.0 + tenth / 10)
    assert gate.holds(12.9 + ORIGINAL_HOLD_S - 0.01)
    assert not gate.holds(12.9 + ORIGINAL_HOLD_S)


def test_the_original_holds_from_when_it_was_captured_whatever_the_clock_says():
    """`at` is the block's own capture time. The clock is only for what the
    playout writes, which has no other."""
    clock = FakeClock(start=500.0)
    gate = MicGate(clock)
    gate.note_original(peaking(MIC_GATE_PEAK), at=10.0)
    assert gate.holds(10.0 + ORIGINAL_HOLD_S - 0.01)
    assert not gate.holds(10.0 + ORIGINAL_HOLD_S)


# ---------- the microphone, gated ----------


def test_with_nothing_incoming_the_microphone_comes_through_one_block_late():
    """One block late, so that the block in hand when the sound began can
    still be held: the microphone's block can arrive before the call's."""
    first, second, third = mic(1.0, 0x01), mic(1.1, 0x02), mic(1.2, 0x03)
    gated = GatedMic(filled(first, second, third), MicGate(FakeClock()), origin=ORIGIN)
    assert gated.get(timeout=0) is first
    assert gated.get(timeout=0) is second
    with pytest.raises(queue.Empty):
        gated.get(timeout=0)


def test_an_untouched_block_is_the_very_block_that_was_captured():
    first = mic(1.0)
    gated = GatedMic(filled(first, mic(1.1)), MicGate(FakeClock()), origin=ORIGIN)
    assert gated.get(timeout=0) is first


def test_a_held_block_is_silence_of_the_same_length_and_says_so():
    gate = MicGate(FakeClock())
    gate.note_original(peaking(MIC_GATE_PEAK), at=ORIGIN + 1.0)
    gated = GatedMic(filled(mic(1.0), mic(1.1)), gate, origin=ORIGIN)
    out = gated.get(timeout=0)
    assert out.pcm == bytes(BLOCK_BYTES)
    assert out.held is True
    assert (out.track, out.t_start) == (MIC, 1.0)


def test_a_block_is_judged_by_when_it_was_captured_not_when_it_is_read():
    clock = FakeClock(start=ORIGIN + 1.0)
    gate = MicGate(clock)
    gate.note_original(peaking(MIC_GATE_PEAK), at=ORIGIN + 1.0)
    late = 1.0 + ORIGINAL_HOLD_S
    gated = GatedMic(
        filled(mic(1.0), mic(late, 0x22), mic(late + 0.1)), gate, origin=ORIGIN
    )
    # Read long after the hold ran out: the pump fell behind.
    clock.advance(30.0)
    assert gated.get(timeout=0).held is True
    assert gated.get(timeout=0).pcm == bytes([0x22]) * BLOCK_BYTES


def test_the_block_in_hand_when_the_sound_began_is_held_too():
    """The reason for the delay. The call's block that reveals the sound can
    reach the program after the microphone's block that already carries it."""
    gate = MicGate(FakeClock())
    chunks: queue.Queue = queue.Queue()
    gated = GatedMic(chunks, gate, origin=ORIGIN)
    chunks.put(mic(1.0))
    with pytest.raises(queue.Empty):
        gated.get(timeout=0)
    # Noticed 50 ms after that block arrived, before the next one does.
    gate.note_original(peaking(MIC_GATE_PEAK), at=ORIGIN + 1.05)
    chunks.put(mic(1.1))
    assert gated.get(timeout=0).held is True


def test_an_empty_queue_loses_the_block_in_hand_to_nobody():
    chunks: queue.Queue = queue.Queue()
    gated = GatedMic(chunks, MicGate(FakeClock()), origin=ORIGIN)
    first = mic(1.0)
    chunks.put(first)
    with pytest.raises(queue.Empty):
        gated.get(timeout=0)
    with pytest.raises(queue.Empty):
        gated.get(timeout=0)
    chunks.put(mic(1.1))
    assert gated.get(timeout=0) is first


def test_every_block_is_reported_and_the_held_ones_counted():
    gate = MicGate(FakeClock())
    gate.note_original(peaking(MIC_GATE_PEAK), at=ORIGIN + 1.0)
    seen: list[bool] = []
    after = 1.0 + ORIGINAL_HOLD_S
    gated = GatedMic(
        filled(mic(1.0), mic(1.1), mic(after), mic(after + 0.1)),
        gate,
        origin=ORIGIN,
        on_block=seen.append,
    )
    for _ in range(3):
        gated.get(timeout=0)
    assert seen == [True, True, False]
    assert (gated.held_blocks, gated.blocks) == (2, 3)
