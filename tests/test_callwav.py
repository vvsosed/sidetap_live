"""The call's incoming audio as a WAV file, behind --record-in."""

import logging
import threading
import wave

import pytest

from sidetap_live.callwav import (
    GAP_S,
    HEADER_EVERY_S,
    RESERVE_BYTES,
    SETTLE_S,
    CallWav,
    WavTimeline,
)
from sidetap_live.types import BLOCK_BYTES, BLOCK_MS, REMOTE, TARGET_RATE, AudioChunk

BLOCK_S = BLOCK_MS / 1000
BYTES_PER_S = TARGET_RATE * 2


def block(value: int = 0x11) -> bytes:
    return bytes([value]) * BLOCK_BYTES


def chunk(t_start: float, value: int = 0x11) -> AudioChunk:
    return AudioChunk(track=REMOTE, pcm=block(value), t_start=t_start)


class FullDisk:
    """The recording's file once the disk has no room: every write is
    refused, the ones made while closing included."""

    def __init__(self, real):
        self._real = real

    def write(self, data):
        raise OSError(28, "No space left on device")

    def __getattr__(self, name):
        return getattr(self._real, name)


def read_wav(path):
    """Through the standard library's reader, which did not write the file:
    a header only this module could read back would prove nothing."""
    with wave.open(str(path), "rb") as wav:
        return wav.getparams(), wav.readframes(wav.getnframes())


# ---------- WavTimeline: a WAV whose position is a time ----------


def test_it_is_a_wav_in_the_format_the_capture_delivers(tmp_path):
    timeline = WavTimeline(tmp_path / "a.wav")
    timeline.write(block(), 0.0)
    timeline.close()

    params, frames = read_wav(tmp_path / "a.wav")
    assert (params.nchannels, params.sampwidth, params.framerate) == (1, 2, TARGET_RATE)
    assert params.nframes == BLOCK_BYTES // 2
    assert frames == block()


def test_blocks_that_arrive_on_time_follow_each_other(tmp_path):
    timeline = WavTimeline(tmp_path / "a.wav")
    for i in range(3):
        timeline.write(block(i + 1), i * BLOCK_S)
    timeline.close()

    _, frames = read_wav(tmp_path / "a.wav")
    assert frames == block(1) + block(2) + block(3)
    assert timeline.padded_s == 0.0


def test_a_block_read_a_little_late_puts_no_silence_in(tmp_path):
    """The capture is read in bursts. Padding for every late read would
    scatter clicks of silence through continuous speech."""
    timeline = WavTimeline(tmp_path / "a.wav")
    timeline.write(block(1), 0.0)
    timeline.write(block(2), BLOCK_S + GAP_S - 0.01)
    timeline.close()

    _, frames = read_wav(tmp_path / "a.wav")
    assert frames == block(1) + block(2)


def test_where_no_audio_arrived_the_file_gets_silence_of_the_same_length(tmp_path):
    """Second 10 of the file has to be second 10 of the call. What is done
    with the file afterwards sets its times against the transcript's."""
    timeline = WavTimeline(tmp_path / "a.wav")
    timeline.write(block(1), 0.0)
    timeline.write(block(2), 10.0)
    timeline.close()

    _, frames = read_wav(tmp_path / "a.wav")
    at = 10 * BYTES_PER_S
    assert frames[:BLOCK_BYTES] == block(1)
    assert frames[BLOCK_BYTES:at] == bytes(at - BLOCK_BYTES)
    assert frames[at:] == block(2)
    assert timeline.padded_s == pytest.approx(10.0 - BLOCK_S)


def test_silence_goes_in_where_the_audio_was_missing_and_not_after_it(tmp_path):
    """Audio that never arrived leaves every later block as late as the
    first. Once that has lasted, the silence goes in front of the first."""
    timeline = WavTimeline(tmp_path / "a.wav")
    timeline.write(block(1), 0.0)
    after = b""
    for i in range(10):
        timeline.write(block(i + 2), 10.0 + i * BLOCK_S)
        after += block(i + 2)

    # Decided while the call is still going, and not left for the close.
    assert timeline.padded_s == pytest.approx(10.0 - BLOCK_S)
    timeline.close()
    _, frames = read_wav(tmp_path / "a.wav")
    at = 10 * BYTES_PER_S
    assert frames[BLOCK_BYTES:at] == bytes(at - BLOCK_BYTES)
    assert frames[at:] == after


def test_blocks_read_late_and_all_at_once_put_no_silence_in(tmp_path):
    """A reader that fell behind hands its backlog over in one go. Nothing
    is missing: every block of it is one block less late than the one
    before. Padded on the first of them, the file got silence in the middle
    of a sentence and ran ahead of the transcript from there to the end."""
    timeline = WavTimeline(tmp_path / "a.wav")
    written = b""
    for i in range(5):
        timeline.write(block(i + 1), i * BLOCK_S)
        written += block(i + 1)
    for i in range(5, 13):                 # read together, the first of them 0.8 s late
        timeline.write(block(i + 1), 12 * BLOCK_S + 0.1)
        written += block(i + 1)
    for i in range(13, 18):                # and on time again
        timeline.write(block(i + 1), i * BLOCK_S)
        written += block(i + 1)
    timeline.close()

    _, frames = read_wav(tmp_path / "a.wav")
    assert timeline.padded_s == 0.0
    assert frames == written


def test_the_silence_is_as_long_as_the_least_late_block_says(tmp_path):
    """A block's time is when it was read, so each is at least as late as
    the audio missing in front of it is long, and some are later still.
    The least late of them is the measure."""
    timeline = WavTimeline(tmp_path / "a.wav")
    timeline.write(block(1), 0.0)
    timeline.write(block(2), 10.3)         # read 0.3 s late on top of the gap
    for i in range(1, 8):
        timeline.write(block(i + 2), 10.0 + i * BLOCK_S)
    timeline.close()

    assert timeline.padded_s == pytest.approx(10.0 - BLOCK_S)


def test_a_recording_that_ends_while_a_gap_is_being_judged_keeps_its_audio(tmp_path):
    timeline = WavTimeline(tmp_path / "a.wav")
    timeline.write(block(1), 0.0)
    timeline.write(block(2), 10.0)
    timeline.write(block(3), 10.0 + BLOCK_S)
    assert SETTLE_S > BLOCK_S, "the two late blocks are no longer being held"
    timeline.close()

    _, frames = read_wav(tmp_path / "a.wav")
    assert frames[:BLOCK_BYTES] == block(1)
    assert frames[10 * BYTES_PER_S:] == block(2) + block(3)
    assert timeline.unwritten_s == 0.0


def test_blocks_it_was_holding_when_the_disk_failed_count_as_unwritten(tmp_path):
    timeline = WavTimeline(tmp_path / "a.wav")
    timeline.write(block(1), 0.0)
    timeline.write(block(2), 10.0)
    timeline.write(block(3), 10.0 + BLOCK_S)
    assert timeline.unwritten_s == pytest.approx(2 * BLOCK_S)

    timeline._file = FullDisk(timeline._file)
    with pytest.raises(OSError):
        timeline.write(block(4), 10.0 + SETTLE_S + BLOCK_S)
    # The two it was holding and the one that brought the failure out.
    assert timeline.unwritten_s == pytest.approx(3 * BLOCK_S)
    timeline._file = timeline._file._real
    timeline.close()


def test_a_file_that_runs_ahead_of_its_clock_keeps_every_sample_and_says_how_far(tmp_path):
    """A sound card a little fast against the system clock delivers more
    than a second of audio a second. Nothing is cut out to make the times
    agree: the recording is for its words first."""
    timeline = WavTimeline(tmp_path / "a.wav")
    written = b""
    for i in range(100):                   # 100 ms of audio every 90 ms
        timeline.write(block(i % 200 + 1), i * 0.09)
        written += block(i % 200 + 1)
    timeline.close()

    _, frames = read_wav(tmp_path / "a.wav")
    assert frames == written
    # The last block went in at 9.9 s of file and was read at 8.91 s.
    assert timeline.ahead_s == pytest.approx(99 * BLOCK_S - 99 * 0.09)


def test_ahead_is_the_furthest_the_file_got_and_not_where_it_ended(tmp_path):
    """Missing audio brings a file that was ahead back to its clock: the
    silence put in is shorter by what it was ahead. The times before that
    were late all the same."""
    timeline = WavTimeline(tmp_path / "a.wav")
    for i in range(61):                    # 100 ms of audio every 80 ms
        timeline.write(block(), i * 0.08)
    for i in range(10):
        timeline.write(block(), 20.0 + i * BLOCK_S)
    timeline.close()

    assert timeline.seconds == pytest.approx(21.0)
    assert timeline.ahead_s == pytest.approx(60 * BLOCK_S - 60 * 0.08)


def test_a_file_that_keeps_time_is_not_ahead(tmp_path):
    timeline = WavTimeline(tmp_path / "a.wav")
    for i in range(20):
        timeline.write(block(), 0.2 + i * BLOCK_S)
    timeline.close()
    assert timeline.ahead_s == 0.0


def test_the_file_starts_at_time_zero_and_not_at_the_first_block(tmp_path):
    timeline = WavTimeline(tmp_path / "a.wav")
    timeline.write(block(), 3.0)
    timeline.close()

    _, frames = read_wav(tmp_path / "a.wav")
    assert frames == bytes(3 * BYTES_PER_S) + block()


def test_silence_is_whole_samples_however_odd_the_time(tmp_path):
    """One byte out and every sample after it is two halves of its
    neighbours: the rest of the recording is noise."""
    # 19753.3 samples: rounded as samples it is 19753, rounded as bytes it
    # would be 39507, an odd number.
    at = 19753.3 / TARGET_RATE
    timeline = WavTimeline(tmp_path / "a.wav")
    timeline.write(block(), at)
    timeline.close()

    assert ((tmp_path / "a.wav").stat().st_size - 44) % 2 == 0
    _, frames = read_wav(tmp_path / "a.wav")
    assert frames == bytes(19753 * 2) + block()


def test_audio_is_never_dropped_or_moved_back_for_being_early(tmp_path):
    timeline = WavTimeline(tmp_path / "a.wav")
    for i in range(3):
        timeline.write(block(i + 1), 0.0)
    timeline.write(block(4), BLOCK_S)
    timeline.close()

    _, frames = read_wav(tmp_path / "a.wav")
    assert frames == block(1) + block(2) + block(3) + block(4)


def test_a_killed_process_leaves_a_file_that_still_opens(tmp_path):
    """Never closed, as after kill -9. The header is brought up to date as
    the call goes, so all but the last moments are kept."""
    timeline = WavTimeline(tmp_path / "a.wav")
    written = b""
    for i in range(25):
        timeline.write(block(i + 1), i * BLOCK_S)
        written += block(i + 1)

    params, frames = read_wav(tmp_path / "a.wav")
    kept_s = params.nframes / TARGET_RATE
    assert kept_s >= 2.5 - HEADER_EVERY_S
    assert frames == written[: len(frames)]
    timeline.close()


def test_a_file_killed_before_any_audio_is_an_empty_wav_and_not_a_broken_one(tmp_path):
    # Held, and not closed: dropped, the file object would flush itself on
    # the way out, which a killed process never does.
    timeline = WavTimeline(tmp_path / "a.wav")
    params, frames = read_wav(tmp_path / "a.wav")
    assert params.nframes == 0 and frames == b""
    timeline.close()


def test_closing_accounts_for_every_block(tmp_path):
    timeline = WavTimeline(tmp_path / "a.wav")
    for i in range(7):
        timeline.write(block(), i * BLOCK_S)
    timeline.close()
    timeline.close()

    params, _ = read_wav(tmp_path / "a.wav")
    assert params.nframes / TARGET_RATE == pytest.approx(0.7)
    assert timeline.seconds == pytest.approx(0.7)


# ---------- CallWav: the capture thread on one side, the disk on the other ----------


def test_what_the_capture_shows_it_ends_up_in_the_file(tmp_path):
    recording = CallWav(tmp_path / "a.wav")
    recording.start()
    for i in range(3):
        recording.note(chunk(i * BLOCK_S, i + 1))
    recording.close()

    _, frames = read_wav(tmp_path / "a.wav")
    assert frames == block(1) + block(2) + block(3)
    assert recording.lost_s == 0.0
    assert recording.problem is None


def test_file_time_is_transcript_time_not_capture_time(tmp_path):
    """The transcript's clock starts before the capture's. The capture's
    blocks are placed by the transcript's."""
    recording = CallWav(tmp_path / "a.wav", offset_s=2.0)
    recording.start()
    recording.note(chunk(0.0))
    recording.close()

    _, frames = read_wav(tmp_path / "a.wav")
    assert frames == bytes(2 * BYTES_PER_S) + block()


def test_closing_stops_its_thread(tmp_path):
    recording = CallWav(tmp_path / "a.wav")
    recording.start()
    recording.close()
    assert not recording._thread.is_alive()


def _stall_the_disk(recording):
    """Make every write wait until released, and say when one is waiting."""
    writing, release = threading.Event(), threading.Event()
    real_write = recording._timeline.write

    def stalled(pcm, at):
        writing.set()
        release.wait(5)
        real_write(pcm, at)

    recording._timeline.write = stalled
    return writing, release


def test_showing_it_a_block_never_waits_for_the_disk(tmp_path, caplog):
    """note() runs on the capture thread, the one feeding the live call. A
    stalled disk costs the recording audio and the call nothing."""
    recording = CallWav(tmp_path / "a.wav", queue_blocks=2)
    writing, release = _stall_the_disk(recording)
    recording.start()
    with caplog.at_level(logging.WARNING):
        recording.note(chunk(0.0, 1))
        assert writing.wait(2), "the writer never picked the block up"
        for i in range(1, 5):
            recording.note(chunk(i * BLOCK_S, i + 1))

    # One in the writer's hands, two waiting, two with nowhere to go.
    assert recording.lost_s == pytest.approx(2 * BLOCK_S)
    said = [r.getMessage() for r in caplog.records if "recording" in r.getMessage()]
    assert len(said) == 1, said

    release.set()
    recording.close()
    _, frames = read_wav(tmp_path / "a.wav")
    assert frames == block(1) + block(2) + block(3)
    assert "0.2 s" in recording.problem


def test_a_disk_that_fails_ends_the_recording_and_not_the_call(tmp_path, caplog):
    recording = CallWav(tmp_path / "a.wav")
    recording._timeline._file = FullDisk(recording._timeline._file)
    recording.start()
    with caplog.at_level(logging.ERROR):
        recording.note(chunk(0.0))
        recording._thread.join(2)
        assert not recording._thread.is_alive()
        for i in range(1, 4):
            recording.note(chunk(i * BLOCK_S))
        recording.close()

    assert "No space left on device" in recording.problem
    # The block that failed and the three shown to it afterwards.
    assert recording.lost_s == pytest.approx(4 * BLOCK_S)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1, [r.getMessage() for r in errors]
    params, _ = read_wav(tmp_path / "a.wav")
    assert params.nframes == 0


def test_a_failing_disk_loses_what_was_being_held_back_too(tmp_path):
    recording = CallWav(tmp_path / "a.wav")
    recording.start()
    recording.note(chunk(0.0, 1))
    recording.note(chunk(10.0, 2))
    recording.note(chunk(10.0 + BLOCK_S, 3))
    pause = threading.Event()
    for _ in range(200):
        if recording._timeline.unwritten_s >= 2 * BLOCK_S - 1e-9:
            break
        pause.wait(0.01)
    else:
        pytest.fail("the writer never took the two late blocks")
    recording._timeline._file = FullDisk(recording._timeline._file)
    recording.note(chunk(10.0 + SETTLE_S + BLOCK_S, 4))
    recording._thread.join(2)
    recording.close()

    assert recording.lost_s == pytest.approx(3 * BLOCK_S)
    assert "0.3 s of audio lost" in recording.problem


def test_closing_does_not_hang_on_a_disk_that_never_answers(tmp_path, caplog):
    """Shutdown has the user's audio graph to give back and a terminal to
    return. It does not wait for a recording."""
    recording = CallWav(tmp_path / "a.wav")
    writing, release = _stall_the_disk(recording)
    recording.start()
    recording.note(chunk(0.0))
    assert writing.wait(2)
    try:
        with caplog.at_level(logging.ERROR):
            recording.close(timeout=0.05)
        assert "did not finish" in recording.problem
        assert any("recording" in r.getMessage() for r in caplog.records)
    finally:
        release.set()
        recording._thread.join(2)


def test_a_recording_that_never_started_closes_into_a_valid_empty_file(tmp_path):
    """setup() makes it and start() may never run. shutdown() still does."""
    recording = CallWav(tmp_path / "a.wav")
    recording.close()
    params, _ = read_wav(tmp_path / "a.wav")
    assert params.nframes == 0


def test_blocks_still_waiting_when_it_closes_count_as_lost(tmp_path):
    """Queued behind a write that failed, or shown to a recording whose
    writer never ran: they were taken and are not in the file."""
    recording = CallWav(tmp_path / "a.wav")
    for i in range(3):
        recording.note(chunk(i * BLOCK_S))
    recording.close()

    assert recording.lost_s == pytest.approx(3 * BLOCK_S)
    assert "0.3 s of audio lost" in recording.problem


def test_it_refuses_at_once_when_the_file_cannot_be_made(tmp_path):
    """While the call is still being set up, where a failure is printed and
    not buried in a log nobody is watching."""
    (tmp_path / "not-a-directory").write_text("")
    with pytest.raises(OSError):
        CallWav(tmp_path / "not-a-directory" / "a.wav")


def test_closing_says_how_much_was_saved_and_how_much_of_it_is_silence(tmp_path, caplog):
    recording = CallWav(tmp_path / "a.wav")
    recording.start()
    recording.note(chunk(0.0))
    recording.note(chunk(5.0))
    with caplog.at_level(logging.INFO):
        recording.close()

    said = " ".join(r.getMessage() for r in caplog.records if "recording" in r.getMessage())
    assert "5.1 s" in said and "4.9 s" in said, said
    assert "a.wav" in said


def test_closing_says_how_far_ahead_of_its_clock_the_file_ran(tmp_path, caplog):
    """The times in the file are later than the transcript's by that much,
    and nothing else in the program can see it."""
    recording = CallWav(tmp_path / "a.wav")
    recording.start()
    for i in range(61):                    # 100 ms of audio every 80 ms
        recording.note(chunk(i * 0.08))
    with caplog.at_level(logging.INFO):
        recording.close()

    # The last block went in at 6.0 s of file and was read at 4.8 s.
    said = " ".join(r.getMessage() for r in caplog.records if "recording" in r.getMessage())
    assert "1.2 s ahead" in said, said


# ---------- the disk is the transcript's too ----------


def _free(*amounts):
    left = list(amounts)
    return lambda path: left.pop(0) if len(left) > 1 else left[0]


def test_it_stops_while_there_is_still_room_for_the_transcript(tmp_path, caplog):
    """115 MB an hour on a nearly full disk, and the transcript is written
    when the call ends: the recording would take the room it needs."""
    recording = CallWav(tmp_path / "a.wav", free=_free(RESERVE_BYTES * 2, RESERVE_BYTES - 1))
    recording.start()
    for i in range(40):
        recording.note(chunk(i * BLOCK_S))
    recording._thread.join(2)
    with caplog.at_level(logging.INFO):
        recording.close()

    assert "room for the transcript" in recording.problem
    params, _ = read_wav(tmp_path / "a.wav")
    assert 0 < params.nframes / TARGET_RATE < 4.0
    assert recording.lost_s == pytest.approx(4.0 - params.nframes / TARGET_RATE)


def test_it_does_not_start_on_a_disk_without_that_room(tmp_path):
    with pytest.raises(OSError, match="room for the transcript"):
        CallWav(tmp_path / "a.wav", free=_free(RESERVE_BYTES - 1))
    assert not (tmp_path / "a.wav").exists()


def test_a_disk_that_cannot_say_how_full_it_is_does_not_stop_the_recording(tmp_path):
    def unknown(path):
        raise OSError("not supported")

    recording = CallWav(tmp_path / "a.wav", free=unknown)
    recording.start()
    for i in range(30):
        recording.note(chunk(i * BLOCK_S))
    recording.close()
    assert recording.problem is None
