"""Speaker labels for what the other side said, after the call."""

import json
import wave
from array import array

import pytest

from sidetap_live import speakers
from sidetap_live.ports import SpeakerTurn, TranscribedAudio, TranscriptionError
from sidetap_live.speakers import label_session, plan_parts, session_stem, turn_times
from sidetap_live.types import TARGET_RATE, Direction, TranscriptEvent

IN, OUT = Direction.IN, Direction.OUT


def said(t, text, direction=IN, kind="source"):
    return TranscriptEvent(t=t, direction=direction, kind=kind, text=text)


def write_wav(path, *spans):
    """spans: (seconds, level). Level 0 is silence."""
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(TARGET_RATE)
        for seconds, level in spans:
            n = int(seconds * TARGET_RATE)
            wav.writeframes(array("h", [level, -level] * (n // 2)).tobytes())


def write_session(tmp_path, events, *spans, name="s"):
    lines = [{"meta": {"engine": "live", "model": "the-live-model", "session": name}}]
    lines += [
        {"t": e.t, "direction": e.direction.value, "kind": e.kind, "text": e.text}
        for e in events
    ]
    stem = tmp_path / name
    (tmp_path / f"{name}.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )
    write_wav(tmp_path / f"{name}.in.wav", *(spans or [(10, 4000)]))
    (tmp_path / f"{name}.original.md").write_text("the live model's text\n")
    return stem


class FakeTranscriber:
    """Answers each request in turn; remembers what it was shown."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.seconds = []

    def transcribe(self, wav):
        with wave.open(str(wav), "rb") as f:
            self.seconds.append(f.getnframes() / f.getframerate())
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return TranscribedAudio(turns=answer, usd=0.1)


def turn(speaker, text):
    return SpeakerTurn(speaker=speaker, text=text)


# ---------- when each turn was said ----------


def test_a_turn_takes_the_live_transcript_s_time_for_its_first_word():
    events = [said(2.0, " Good morning"), said(3.0, " everyone."), said(9.0, " Thank you.")]
    turns = [turn("spk:0", "Good morning, everyone."), turn("spk:1", "Thank you.")]
    assert turn_times(turns, events, 0.0, 12.0) == [2.0, 9.0]


def test_a_first_word_the_two_models_heard_differently_costs_one_word():
    """The next word of the same turn is used, never the last word of the
    speaker before: between the two there may be a minute of silence."""
    events = [said(2.0, " one two"), said(60.0, " Wright"), said(61.0, " three four")]
    turns = [turn("spk:0", "one two"), turn("spk:1", "Right, three four")]
    assert turn_times(turns, events, 0.0, 70.0) == pytest.approx([2.0, 61.0], abs=0.5)


def test_a_turn_whose_beginning_the_live_model_missed_is_not_put_at_its_end():
    """The live session comes back in the middle of a long turn and only the
    turn's last words are in both texts."""
    events = [said(10.0, " apples"), said(600.0, " the very end")]
    turns = [turn("a", "apples"), turn("b", "unheard " * 1500 + "the very end")]
    first, second = turn_times(turns, events, 0.0, 700.0)
    assert first == 10.0
    assert 10.0 <= second < 120.0


def test_a_language_without_spaces_is_matched_by_character():
    """A run of it between two commas is not a word, and where the two
    models put their commas differs."""
    events = [said(2.0, "今日は"), said(3.0, "会議を始めます"), said(60.0, "はい、質問があります")]
    turns = [turn("a", "今日は、会議を始めます。"), turn("b", "はい質問があります。")]
    assert turn_times(turns, events, 0.0, 90.0) == [2.0, 60.0]


def test_thai_is_matched_by_character_too():
    events = [said(2.0, "สวัสดีครับ"), said(60.0, "ขอบคุณมากครับ")]
    turns = [turn("a", "สวัสดี ครับ"), turn("b", "ขอบคุณ มากครับ")]
    assert turn_times(turns, events, 0.0, 90.0) == [2.0, 60.0]


def test_a_turn_the_live_model_never_wrote_down_is_placed_between_its_neighbours():
    events = [said(10.0, " alpha"), said(30.0, " omega")]
    turns = [turn("a", "alpha"), turn("b", "mhm"), turn("a", "omega")]
    first, middle, last = turn_times(turns, events, 0.0, 40.0)
    assert (first, last) == (10.0, 30.0)
    assert 10.0 < middle < 30.0


def test_with_no_live_text_at_all_the_turns_are_spread_over_the_part():
    """The incoming session can be down for the whole part. The recording
    is not."""
    times = turn_times([turn("a", "one two"), turn("b", "three four")], [], 100.0, 200.0)
    assert times == sorted(times)
    assert 100.0 <= times[0] < times[1] <= 200.0


def test_times_never_go_backwards():
    events = [said(5.0, " yes"), said(20.0, " no"), said(30.0, " yes")]
    turns = [turn("a", "no"), turn("b", "yes"), turn("a", "no"), turn("b", "yes")]
    times = turn_times(turns, events, 0.0, 40.0)
    assert times == sorted(times)


def test_only_what_the_other_side_said_is_matched():
    events = [said(1.0, " hello", OUT), said(2.0, " hello", IN, "target"), said(7.0, " hello")]
    assert turn_times([turn("a", "hello")], events, 0.0, 10.0) == [7.0]


def test_words_outside_latin_are_words_too():
    events = [said(4.0, " Добрый день"), said(8.0, " Спасибо")]
    assert turn_times([turn("a", "Добрый день."), turn("b", "спасибо!")], events, 0, 9) == [4.0, 8.0]


# ---------- one request or several ----------


def test_a_call_that_fits_goes_up_whole(tmp_path):
    write_wav(tmp_path / "a.wav", (30, 4000))
    assert plan_parts(tmp_path / "a.wav", limit_s=40, search_s=10) == [(0, 30 * TARGET_RATE)]


def test_a_longer_call_is_cut_in_a_pause_and_not_through_a_word(tmp_path):
    write_wav(tmp_path / "a.wav", (34, 4000), (2, 0), (24, 4000))
    parts = plan_parts(tmp_path / "a.wav", limit_s=40, search_s=10)
    assert len(parts) == 2
    (start, cut), (again, end) = parts
    assert (start, again, end) == (0, cut, 60 * TARGET_RATE)
    assert 34 < cut / TARGET_RATE < 36


def test_no_part_is_over_the_limit_even_when_nobody_pauses(tmp_path):
    write_wav(tmp_path / "a.wav", (130, 4000))
    parts = plan_parts(tmp_path / "a.wav", limit_s=40, search_s=10)
    assert all(0 < end - start <= 40 * TARGET_RATE for start, end in parts)
    assert [p[0] for p in parts[1:]] == [p[1] for p in parts[:-1]]
    assert parts[-1][1] == 130 * TARGET_RATE


def test_the_limit_leaves_room_under_the_one_google_gives():
    assert 25 * 60 <= speakers.PART_MAX_S < 30 * 60


# ---------- the file ----------


def test_the_original_file_says_who_spoke(tmp_path):
    stem = write_session(tmp_path, [said(2.0, " Good morning."), said(65.0, " Thank you.")], (70, 4000))
    result = label_session(
        stem, FakeTranscriber([turn("spk:0", "Good morning."), turn("spk:1", "Thank you.")])
    )
    text = (tmp_path / "s.original.md").read_text()
    assert "**Speaker 1** _00:00:02_\nGood morning." in text
    assert "**Speaker 2** _00:01:05_\nThank you." in text
    assert "Them" not in text
    assert result.path == tmp_path / "s.original.md"
    assert result.speakers == 2
    assert result.usd == pytest.approx(0.1)


def test_the_other_files_are_left_alone(tmp_path):
    stem = write_session(tmp_path, [said(2.0, " Hi.")])
    for suffix in (".md", ".translated.md"):
        (tmp_path / f"s{suffix}").write_text("live")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.name != "s.original.md"}
    label_session(stem, FakeTranscriber([turn("spk:0", "Hi.")]))
    after = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.name != "s.original.md"}
    assert after == before


def test_speakers_are_numbered_as_they_first_speak_whatever_the_model_calls_them(tmp_path):
    stem = write_session(tmp_path, [said(1.0, " a b c")])
    label_session(stem, FakeTranscriber([turn("spk_7", "a"), turn("spk_2", "b"), turn("spk_7", "c")]))
    text = (tmp_path / "s.original.md").read_text()
    assert [line.split("**")[1] for line in text.splitlines() if line.startswith("**")] == [
        "Speaker 1", "Speaker 2", "Speaker 1",
    ]


def test_a_turn_with_no_label_is_not_given_a_number(tmp_path):
    stem = write_session(tmp_path, [said(1.0, " a b")])
    label_session(stem, FakeTranscriber([turn(None, "a"), turn("spk:0", "b")]))
    text = (tmp_path / "s.original.md").read_text()
    assert "**Them** " in text and "**Speaker 1** " in text


def test_what_you_said_keeps_its_place(tmp_path):
    """Only the incoming side is recorded. The user's own words are in this
    file today and must not drop out of it."""
    stem = write_session(
        tmp_path,
        [said(2.0, " Any news?"), said(10.0, " Not yet.", OUT), said(20.0, " Fine.")],
        (30, 4000),
    )
    label_session(stem, FakeTranscriber([turn("spk:0", "Any news?"), turn("spk:1", "Fine.")]))
    text = (tmp_path / "s.original.md").read_text()
    assert text.index("Any news?") < text.index("**You** _00:00:10_\nNot yet.") < text.index("Fine.")


def test_the_file_says_what_the_labels_are_worth(tmp_path):
    """Four people spoke on the first real recording and three were told
    apart. Nothing in the labels themselves shows that."""
    stem = write_session(tmp_path, [said(2.0, " Hi.")])
    label_session(stem, FakeTranscriber([turn("spk:0", "Hi.")]))
    text = (tmp_path / "s.original.md").read_text()
    assert speakers.MODEL in text
    assert "two people" in text
    assert "the-live-model" in text


def test_where_a_call_went_up_in_parts_the_numbers_restart_and_the_file_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(speakers, "PART_MAX_S", 40)
    monkeypatch.setattr(speakers, "CUT_SEARCH_S", 10)
    stem = write_session(
        tmp_path, [said(2.0, " apples"), said(50.0, " pears")], (34, 4000), (2, 0), (24, 4000)
    )
    fake = FakeTranscriber([turn("spk:0", "apples")], [turn("spk:1", "pears")])
    result = label_session(stem, fake)

    assert len(fake.seconds) == 2
    assert sum(fake.seconds) == pytest.approx(60)
    text = (tmp_path / "s.original.md").read_text()
    assert text.index("apples") < text.index("Part 2") < text.index("pears")
    assert "start again" in text
    assert "**Speaker 1** _00:00:50_\npears" in text
    assert result.parts == 2
    assert result.usd == pytest.approx(0.2)


def test_text_stamped_after_the_cut_stays_with_the_part_it_was_said_in(tmp_path, monkeypatch):
    """The live model stamps text about 2 s after it was said, so the last
    words before a cut carry a time after it."""
    monkeypatch.setattr(speakers, "PART_MAX_S", 40)
    monkeypatch.setattr(speakers, "CUT_SEARCH_S", 10)
    stem = write_session(
        tmp_path, [said(37.0, " apples"), said(38.0, " pears")], (34, 4000), (2, 0), (24, 4000)
    )
    label_session(stem, FakeTranscriber([turn("spk:0", "apples")], [turn("spk:0", "pears")]))
    text = (tmp_path / "s.original.md").read_text()
    assert text.index("apples") < text.index("Part 2") < text.index("pears")


def test_a_call_in_one_part_does_not_mention_parts(tmp_path):
    stem = write_session(tmp_path, [said(2.0, " Hi.")])
    label_session(stem, FakeTranscriber([turn("spk:0", "Hi.")]))
    assert "Part" not in (tmp_path / "s.original.md").read_text()


def test_a_part_with_no_sound_in_it_is_not_paid_for(tmp_path, monkeypatch):
    monkeypatch.setattr(speakers, "PART_MAX_S", 40)
    monkeypatch.setattr(speakers, "CUT_SEARCH_S", 10)
    stem = write_session(tmp_path, [said(2.0, " one")], (30, 4000), (40, 0))
    fake = FakeTranscriber([turn("spk:0", "one")])
    label_session(stem, fake)
    assert len(fake.seconds) == 1


# ---------- when it does not work ----------


@pytest.mark.parametrize("failure", [TranscriptionError("quota"), KeyboardInterrupt()])
def test_a_failure_leaves_the_live_model_s_text_in_place(tmp_path, failure):
    stem = write_session(tmp_path, [said(2.0, " Hi.")])
    with pytest.raises(type(failure)):
        label_session(stem, FakeTranscriber(failure))
    assert (tmp_path / "s.original.md").read_text() == "the live model's text\n"
    assert not list(tmp_path.glob("*.tmp"))


def test_one_failed_part_fails_the_whole_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(speakers, "PART_MAX_S", 40)
    monkeypatch.setattr(speakers, "CUT_SEARCH_S", 10)
    stem = write_session(tmp_path, [said(2.0, " one")], (60, 4000))
    with pytest.raises(TranscriptionError):
        label_session(stem, FakeTranscriber([turn("spk:0", "one")], TranscriptionError("x")))
    assert (tmp_path / "s.original.md").read_text() == "the live model's text\n"


def test_an_answer_with_no_words_is_not_written_over_the_text_there_was(tmp_path):
    stem = write_session(tmp_path, [said(2.0, " Hi.")])
    with pytest.raises(TranscriptionError, match="no words"):
        label_session(stem, FakeTranscriber([turn("spk:0", "  ")]))
    assert (tmp_path / "s.original.md").read_text() == "the live model's text\n"


def test_a_silent_recording_is_not_sent(tmp_path):
    stem = write_session(tmp_path, [], (5, 0))
    fake = FakeTranscriber()
    with pytest.raises(TranscriptionError, match="no sound"):
        label_session(stem, fake)
    assert fake.seconds == []


def test_a_session_without_a_recording_says_how_to_get_one(tmp_path):
    stem = write_session(tmp_path, [said(2.0, " Hi.")])
    (tmp_path / "s.in.wav").unlink()
    with pytest.raises(TranscriptionError, match="--record-in"):
        label_session(stem, FakeTranscriber())


def test_a_transcript_cut_inside_a_letter_is_still_read(tmp_path):
    """A full disk or a power cut does not stop at a character boundary, and
    half of one is not UTF-8."""
    stem = write_session(tmp_path, [said(2.0, " Привет.")])
    with (tmp_path / "s.jsonl").open("ab") as f:
        f.write('{"t": 3.0, "text": "Д'.encode()[:-1])
    label_session(stem, FakeTranscriber([turn("spk:0", "Привет.")]))
    assert "**Speaker 1** _00:00:02_" in (tmp_path / "s.original.md").read_text()


def test_a_transcript_cut_short_by_a_crash_is_still_read(tmp_path):
    """The redo is most wanted after a call that ended badly."""
    stem = write_session(tmp_path, [said(2.0, " Hi.")])
    with (tmp_path / "s.jsonl").open("a") as f:
        f.write('{"t": 3.0, "direc')
    label_session(stem, FakeTranscriber([turn("spk:0", "Hi.")]))
    assert "**Speaker 1** _00:00:02_" in (tmp_path / "s.original.md").read_text()


@pytest.mark.parametrize(
    "named", ["s", "s.in.wav", "s.jsonl", "s.md", "s.original.md", "s.translated.md", "s.log"]
)
def test_a_session_can_be_named_by_any_of_its_files(tmp_path, named):
    assert session_stem(tmp_path / named) == tmp_path / "s"


def test_a_session_name_with_a_dot_is_left_alone(tmp_path):
    assert session_stem(tmp_path / "2026.standup") == tmp_path / "2026.standup"


# ---------- what the labels do not cover keeps the live model's text ----------


def _minutes_of_speech(start, minutes, word="pears"):
    return [said(start + i, f" {word}{i}") for i in range(int(minutes * 60))]


def test_a_part_that_came_back_empty_keeps_the_live_text(tmp_path, monkeypatch):
    monkeypatch.setattr(speakers, "PART_MAX_S", 40)
    monkeypatch.setattr(speakers, "CUT_SEARCH_S", 10)
    stem = write_session(tmp_path, [said(2.0, " apples"), said(50.0, " pears")], (60, 4000))
    result = label_session(stem, FakeTranscriber([turn("spk:0", "apples")], []))
    text = (tmp_path / "s.original.md").read_text()
    assert "**Speaker 1** _00:00:02_\napples" in text
    assert "**Them** _00:00:50_\npears" in text
    assert text.index("Part 2") < text.index("pears")
    assert result.unlabelled


def test_text_from_after_the_recording_ended_is_kept(tmp_path):
    """A disk that failed at minute 10 ends the recording and not the call."""
    stem = write_session(
        tmp_path,
        [said(2.0, " apples"), said(30.0, " the rest"), said(40.0, " mine", OUT)],
        (10, 4000),
    )
    result = label_session(stem, FakeTranscriber([turn("spk:0", "apples")]))
    text = (tmp_path / "s.original.md").read_text()
    assert text.index("apples") < text.index("**Them** _00:00:30_\nthe rest") < text.index("mine")
    assert result.unlabelled


def test_a_hole_in_the_middle_of_the_recording_keeps_the_live_text(tmp_path):
    """A stalled disk loses minutes out of the middle, and the file holds
    silence there."""
    hole = _minutes_of_speech(60, 2)
    stem = write_session(
        tmp_path, [said(2.0, " apples"), *hole, said(200.0, " plums")],
        (60, 4000), (120, 0), (60, 4000),
    )
    result = label_session(stem, FakeTranscriber([turn("a", "apples"), turn("b", "plums")]))
    text = (tmp_path / "s.original.md").read_text()
    assert "pears0 " in text and "pears119" in text
    assert text.index("apples") < text.index("pears0 ") < text.index("plums")
    assert result.unlabelled


def test_the_two_models_hearing_a_few_words_differently_is_not_a_hole(tmp_path):
    stem = write_session(
        tmp_path,
        [said(2.0, " we should ship it"), said(4.0, " uh you know like"), said(6.0, " on Friday")],
    )
    result = label_session(stem, FakeTranscriber([turn("a", "We should ship it on Friday.")]))
    assert "**Them**" not in (tmp_path / "s.original.md").read_text()
    assert not result.unlabelled


def test_a_passage_the_two_models_heard_altogether_differently_is_not_doubled(tmp_path):
    """The other model has text for it. Printing both is saying it twice."""
    live = [said(5 + i, f" live{i}") for i in range(40)]
    stem = write_session(tmp_path, [said(2.0, " apples"), *live, said(50.0, " plums")], (60, 4000))
    other = " ".join(f"other{i}" for i in range(38))
    label_session(stem, FakeTranscriber([turn("a", "apples"), turn("b", other), turn("a", "plums")]))
    assert "live7" not in (tmp_path / "s.original.md").read_text()


def test_words_said_across_a_cut_are_not_taken_for_a_hole(tmp_path, monkeypatch):
    """They are stamped after the cut and answered before it, so each part
    sees the other's words as its own unmatched ones."""
    monkeypatch.setattr(speakers, "PART_MAX_S", 40)
    monkeypatch.setattr(speakers, "CUT_SEARCH_S", 10)
    events = [said(t / 4, f" w{t}") for t in range(8, 236)]
    stem = write_session(tmp_path, events, (34, 4000), (2, 0), (24, 4000))
    cut = plan_parts(tmp_path / "s.in.wav")[0][1] / TARGET_RATE
    words = [(e.t, e.text.strip()) for e in events]
    one = " ".join(w for t, w in words if t - 2 < cut)
    two = " ".join(w for t, w in words if t - 2 >= cut)
    result = label_session(stem, FakeTranscriber([turn("a", one)], [turn("a", two)]))
    assert not result.unlabelled
    assert "**Them**" not in (tmp_path / "s.original.md").read_text()


def test_last_words_stamped_after_the_end_and_heard_differently_are_not_doubled(tmp_path):
    """Live text comes about 2 s late, so a goodbye is stamped when the
    recording is already over. That is not a recording that ended early."""
    stem = write_session(tmp_path, [said(2.0, " apples"), said(12.0, " by noun")], (10, 4000))
    result = label_session(stem, FakeTranscriber([turn("a", "apples"), turn("b", "Bye now.")]))
    assert "**Them**" not in (tmp_path / "s.original.md").read_text()
    assert not result.unlabelled


def test_a_few_words_right_after_an_early_end_are_kept_with_the_rest(tmp_path):
    stem = write_session(
        tmp_path, [said(2.0, " apples"), said(13.0, " and then"), said(30.0, " pears")], (10, 4000)
    )
    label_session(stem, FakeTranscriber([turn("a", "apples")]))
    text = (tmp_path / "s.original.md").read_text()
    assert "and then" in text and "pears" in text


def test_a_few_words_at_the_start_of_an_empty_part_are_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(speakers, "PART_MAX_S", 40)
    monkeypatch.setattr(speakers, "CUT_SEARCH_S", 10)
    stem = write_session(tmp_path, [said(2.0, " apples")], (60, 4000))
    cut = plan_parts(tmp_path / "s.in.wav")[0][1] / TARGET_RATE
    stem = write_session(tmp_path, [said(2.0, " apples"), said(cut + 3, " pears")], (60, 4000))
    label_session(stem, FakeTranscriber([turn("a", "apples")], []))
    assert "pears" in (tmp_path / "s.original.md").read_text()


def test_a_turn_never_begins_before_the_last_word_ahead_of_it():
    events = [said(2.0, " one"), said(50.0, " two"), said(52.0, " three")]
    turns = [turn("a", "one two"), turn("b", "unheard " * 30 + "three")]
    assert turn_times(turns, events, 0.0, 60.0) == [2.0, 50.0]


def test_turns_stay_in_order_where_many_words_share_a_short_stretch():
    events = [said(2.0, " one"), said(10.0, " two")]
    turns = [turn("a", "one"), turn("b", "unheard " * 30), turn("c", "unheard " * 30 + "two")]
    times = turn_times(turns, events, 0.0, 60.0)
    assert times == sorted(times)


def test_turns_the_live_model_missed_are_spread_over_the_time_it_was_gone():
    events = [said(0.0, " one"), said(300.0, " two")]
    lost = [turn(str(i), "unheard " * 10) for i in range(5)]
    times = turn_times([turn("a", "one"), *lost, turn("b", "two")], events, 0.0, 310.0)
    gaps = [b - a for a, b in zip(times[1:], times[2:], strict=False)]
    assert all(50 < gap < 70 for gap in gaps)


def test_a_turn_just_before_the_cut_takes_its_stamp_from_after_it():
    events = [said(2.0, " apples"), said(41.0, " pears plums")]
    turns = [turn("a", "apples"), turn("b", "pears plums")]
    assert turn_times(turns, events, 0.0, 40.0) == [2.0, 41.0]


def test_two_parts_do_not_take_their_time_from_the_same_words(tmp_path, monkeypatch):
    """Said once before the cut, stamped after it, and once more after."""
    monkeypatch.setattr(speakers, "PART_MAX_S", 40)
    monkeypatch.setattr(speakers, "CUT_SEARCH_S", 10)
    stem = write_session(tmp_path, [said(2.0, " apples")], (60, 4000))
    cut = plan_parts(tmp_path / "s.in.wav")[0][1] // TARGET_RATE
    events = [said(2.0, " apples"), said(cut + 1.5, " yes"), said(cut + 5.5, " yes")]
    stem = write_session(tmp_path, events, (60, 4000))
    label_session(stem, FakeTranscriber([turn("a", "apples"), turn("b", "Yes.")], [turn("a", "Yes!")]))
    text = (tmp_path / "s.original.md").read_text()
    assert f"_00:00:{cut + 1:02d}_\nYes." in text
    assert f"_00:00:{cut + 5:02d}_\nYes!" in text


def test_the_live_text_kept_for_a_hole_is_marked_and_repeats_nothing(tmp_path):
    events = [said(2.0, " apples and"), *_minutes_of_speech(10, 1)]
    stem = write_session(tmp_path, events, (80, 4000))
    label_session(stem, FakeTranscriber([turn("a", "Apples")]))
    text = (tmp_path / "s.original.md").read_text()
    assert text.casefold().count("apples") == 1
    assert "_No speaker labels from 00:00:10 to 00:01:09. This is the live model's text._" in text
