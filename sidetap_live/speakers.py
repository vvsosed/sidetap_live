"""Who said what on the other side, worked out after the call.

Reads a finished session's recording and event log, has the recording
labelled by a model that can tell voices apart, and rewrites `.original.md`
with the result. The other three files stay as the live model made them.

The words and the speakers are the transcription model's. **The times are
the live transcript's**, found by matching the two texts word by word, so all
four files are on one clock. Asking the model for times as well made its
labels worse, and a second request for them doubles the price.

Two things the labels cannot do, and the file says both. The model decides
how many voices there are: on the first real recording four people spoke and
three were told apart. And its numbers mean nothing outside the request they
came from, so where a call is too long for one they start again.

**Nothing that was in the file drops out of it.** Where the labels have no
words for something the live model wrote down - a part that came back empty,
a recording that a full disk ended early or left a hole in - the live text
stays, marked as having no labels.
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
import wave
from array import array
from bisect import bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from .ports import SpeakerTurn, Transcriber, TranscriptionError
from .transcribe import MODEL
from .transcript import LABELS, hhmmss, paragraphs, write_atomic
from .types import Direction, TranscriptEvent

log = logging.getLogger(__name__)

# Google gives 30 minutes a request with speaker labels on.
PART_MAX_S = 29 * 60
# How far back from that to look for a pause to cut in.
CUT_SEARCH_S = 3 * 60
# The live model stamps text when it arrives, about 2 s after it was said and
# up to 4.5 on the one call measured. Text said at the end of a part is looked
# for this far past it. Not further: a chance match out there takes the words
# before it away from the next part.
LIVE_LAG_S = 6.0
# Live words in a row, beyond what the labelled text has in the same place,
# that mean it is missing something and not only worded otherwise. On that
# call the most was 13.
MISSING_WORDS = 25
# From one word to the next inside a turn, to step back from the first word
# both models wrote down to where the turn began.
WORD_S = 0.35
# A recording, or a part of one, with nothing above this is not sent: the
# request is charged by the second whatever is in it.
SOUND_PEAK = 64

_STEP_S = 0.1
_PAUSE_STEPS = 10
# Thai to Myanmar, Khmer, kana, and the Chinese characters: written without
# spaces, so each character stands for itself. Where one model puts a comma
# and the other does not, a "word" between commas is never in both texts.
_UNSPACED = (
    "\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff"
    "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003ffff"
)
_WORD = re.compile(
    rf"[{_UNSPACED}]|[^\W_{_UNSPACED}]+(?:'[^\W_{_UNSPACED}]+)*"
)
_SUFFIXES = (
    ".in.wav", ".audio-probe.jsonl", ".jsonl",
    ".original.md", ".translated.md", ".md", ".log",
)


@dataclass(frozen=True)
class Labelled:
    path: Path
    speakers: int
    parts: int
    usd: float
    # Some of the call has the live model's text and no labels.
    unlabelled: bool


@dataclass(frozen=True)
class _Part:
    start_s: float
    end_s: float
    turns: Sequence[SpeakerTurn]


def session_stem(path: Path) -> Path:
    """`transcripts/<session>` from that, or from any file of the session."""
    for suffix in _SUFFIXES:
        if path.name.endswith(suffix):
            return path.with_name(path.name.removesuffix(suffix))
    return path


def label_session(
    stem: Path, transcriber: Transcriber, say: Callable[[str], None] = lambda _: None
) -> Labelled:
    """Rewrite `<stem>.original.md` with speakers. All of it or nothing: on
    any failure, Ctrl-C included, the file is left as it was."""
    wav = stem.with_name(stem.name + ".in.wav")
    jsonl = stem.with_name(stem.name + ".jsonl")
    if not wav.exists():
        raise TranscriptionError(
            f"there is no recording at {wav}; --record-in or --label-speakers "
            "makes one during the call"
        )
    if not jsonl.exists():
        raise TranscriptionError(f"there is no transcript at {jsonl}")
    live_model, events = _read_events(jsonl)

    parts = [p for p in plan_parts(wav) if _has_sound(wav, *p)]
    if not parts:
        raise TranscriptionError(f"there is no sound in {wav}")
    labelled: list[_Part] = []
    usd = 0.0
    with tempfile.TemporaryDirectory(prefix="sidetap-live-") as tmp:
        for n, (start, end) in enumerate(parts, 1):
            start_s, end_s = start / _rate(wav), end / _rate(wav)
            which = f", part {n} of {len(parts)}" if len(parts) > 1 else ""
            say(f"sending {(end_s - start_s) / 60:.0f} min of audio to Google{which}")
            answer = transcriber.transcribe(_cut(wav, start, end, Path(tmp) / f"{n}.wav"))
            usd += answer.usd
            turns = [t for t in answer.turns if t.text.strip()]
            labelled.append(_Part(start_s, end_s, turns))
    if not any(part.turns for part in labelled):
        raise TranscriptionError(f"{MODEL} found no words in the recording")

    times, missing = _place(labelled, events)
    text, count = _render(stem.name, live_model, events, labelled, times, missing)
    path = stem.with_name(stem.name + ".original.md")
    write_atomic(path, text)
    log.info(
        "speakers: %d told apart in %d part(s), about $%.2f, %d stretch(es) "
        "without labels, written to %s", count, len(parts), usd, len(missing), path,
    )
    return Labelled(
        path=path, speakers=count, parts=len(parts), usd=usd, unlabelled=bool(missing)
    )


def _read_events(jsonl: Path) -> tuple[str, list[TranscriptEvent]]:
    model, events = "unknown", []
    # Bytes, decoded a line at a time: a run that was killed or ran out of
    # disk can end in the middle of a letter.
    for line in jsonl.read_bytes().split(b"\n"):
        try:
            record = json.loads(line)
        except ValueError:
            continue  # the blank at the end, or the last line of a killed run
        if "meta" in record:
            model = record["meta"].get("model") or model
        else:
            events.append(TranscriptEvent(
                t=record["t"], direction=Direction(record["direction"]),
                kind=record["kind"], text=record["text"],
            ))
    return model, events


# ---------- the recording ----------


def _rate(wav: Path) -> int:
    with wave.open(str(wav), "rb") as f:
        return f.getframerate()


def _peaks(wav: Path, start: int, end: int):
    """The peak of each 100 ms between two frames."""
    with wave.open(str(wav), "rb") as f:
        step = int(f.getframerate() * _STEP_S)
        f.setpos(start)
        for at in range(start, end, step):
            samples = array("h", f.readframes(min(step, end - at)))
            if samples:
                yield max(max(samples), -min(samples))


def _has_sound(wav: Path, start: int, end: int) -> bool:
    return any(peak > SOUND_PEAK for peak in _peaks(wav, start, end))


def plan_parts(
    wav: Path, *, limit_s: float | None = None, search_s: float | None = None
) -> list[tuple[int, int]]:
    """The recording as frame ranges that each fit one request, cut in the
    quietest second near the limit."""
    limit_s = PART_MAX_S if limit_s is None else limit_s
    search_s = CUT_SEARCH_S if search_s is None else search_s
    with wave.open(str(wav), "rb") as f:
        rate, frames = f.getframerate(), f.getnframes()
    step, limit = int(rate * _STEP_S), int(limit_s * rate)
    parts, start = [], 0
    while frames - start > limit:
        first = start + limit - int(search_s * rate)
        peaks = list(_peaks(wav, first, start + limit))
        quietest = min(
            range(len(peaks) - _PAUSE_STEPS + 1),
            # The latest of equals, so that there are fewer parts.
            key=lambda i: (sum(peaks[i : i + _PAUSE_STEPS]), -i),
        )
        cut = first + (quietest + _PAUSE_STEPS // 2) * step
        parts.append((start, cut))
        start = cut
    parts.append((start, frames))
    return parts


def _cut(wav: Path, start: int, end: int, to: Path) -> Path:
    with wave.open(str(wav), "rb") as f:
        if (start, end) == (0, f.getnframes()):
            return wav
        f.setpos(start)
        with wave.open(str(to), "wb") as out:
            out.setnchannels(f.getnchannels())
            out.setsampwidth(f.getsampwidth())
            out.setframerate(f.getframerate())
            left = end - start
            while left > 0:
                out.writeframes(f.readframes(min(left, f.getframerate())))
                left -= f.getframerate()
    return to


# ---------- the times ----------


def _words(text: str) -> list[re.Match]:
    return list(_WORD.finditer(text.casefold().replace("’", "'")))


class _LiveText:
    """What the live model wrote down for the other side, word by word."""

    def __init__(self, events: Sequence[TranscriptEvent]):
        self.events = [
            e for e in events if e.direction is Direction.IN and e.kind == "source"
        ]
        text, starts = "", []
        for event in self.events:
            starts.append(len(text))
            text += event.text.casefold()
        words = _words(text)
        self.words = [w.group() for w in words]
        # Which event each word begins in: a word can run over into the next.
        self.event_of = [bisect_right(starts, w.start()) - 1 for w in words]

    def time(self, word: int) -> float:
        return self.events[self.event_of[word]].t


def turn_times(
    turns: Sequence[SpeakerTurn],
    events: Sequence[TranscriptEvent],
    start_s: float,
    end_s: float,
) -> list[float]:
    """When each turn of one part began, by the live transcript."""
    return _place([_Part(start_s, end_s, turns)], events)[0][0]


def _place(
    parts: Sequence[_Part], events: Sequence[TranscriptEvent]
) -> tuple[list[list[float]], list[list[TranscriptEvent]]]:
    """The time of every turn, and the live text no turn has words for."""
    live = _LiveText(events)
    times: list[list[float]] = []
    # (word of the labelled text, word of the live text), counted over the
    # whole call, in order in both.
    pairs: list[tuple[int, int]] = []
    said_before = 0
    for part in parts:
        said: list[str] = []
        first: list[int] = []
        for turn in part.turns:
            first.append(len(said))
            said += [w.group() for w in _words(turn.text)]
        # A part's words come after every word of the part before it.
        low = pairs[-1][1] + 1 if pairs else 0
        window = [
            i for i in range(low, len(live.words))
            if part.start_s <= live.time(i) <= part.end_s + LIVE_LAG_S
        ]
        matcher = SequenceMatcher(
            None, said, [live.words[i] for i in window], autojunk=False
        )
        matched = [
            (mine + k, window[theirs + k])
            for mine, theirs, size in matcher.get_matching_blocks()
            for k in range(size)
        ]
        times.append(_times(
            first, len(said), [(mine, live.time(i)) for mine, i in matched],
            part.start_s, part.end_s,
        ))
        pairs += [(said_before + mine, i) for mine, i in matched]
        said_before += len(said)
    return times, _missing(parts, live, pairs, said_before)


def _times(
    first: Sequence[int],
    words: int,
    matched: Sequence[tuple[int, float]],
    start_s: float,
    end_s: float,
) -> list[float]:
    """A turn begins as long before its first matched word as the words in
    front of that take to say, and never before the last one matched ahead
    of it. A turn with no match is placed between its neighbours by the
    number of words; so is everything, where the live session was down.
    """
    last = matched[-1][1] if matched else start_s
    known = [(-1, start_s), *matched, (words, max(end_s, last))]
    times, latest = [], start_s
    for n, begins in enumerate(first):
        ends = first[n + 1] if n + 1 < len(first) else words
        i = bisect_right(known, (begins, float("-inf")))
        (before, t0), (word, t) = known[i - 1], known[i]
        if begins <= word < ends:
            t = max(t0, t - (word - begins) * WORD_S)
        else:
            t = t0 + (t - t0) * (begins - before) / (word - before)
        # A turn placed between its neighbours can land past where the next
        # one steps back to.
        latest = max(latest, t)
        times.append(latest)
    return times


def _missing(
    parts: Sequence[_Part],
    live: _LiveText,
    pairs: Sequence[tuple[int, int]],
    said: int,
) -> list[list[TranscriptEvent]]:
    """The live text to keep, in stretches of consecutive events."""

    def labelled_at(t: float) -> bool:
        return any(p.turns and p.start_s <= t <= p.end_s for p in parts)

    # Text stamped this soon after the recording's end was said before it.
    last = parts[-1].end_s + LIVE_LAG_S if parts[-1].turns else 0.0

    keep: set[int] = set()
    ends = [(-1, -1), *pairs, (said, len(live.words))]
    for (mine, theirs), (next_mine, next_theirs) in zip(ends, ends[1:], strict=False):
        run = range(theirs + 1, next_theirs)
        if not run:
            continue
        here = set(range(live.event_of[run[0]], live.event_of[run[-1]] + 1))
        # An event holding a matched word is in the labelled text already.
        here -= {live.event_of[i] for i in (theirs, next_theirs) if 0 <= i < len(live.words)}
        if len(run) - (next_mine - mine - 1) < MISSING_WORDS:
            here = {e for e in here if not labelled_at(live.events[e].t)}
            if all(parts[-1].end_s < live.events[e].t <= last for e in here):
                continue
        keep |= here

    stretches: list[list[TranscriptEvent]] = []
    previous = None
    for e in sorted(keep):
        if previous is None or e != previous + 1:
            stretches.append([])
        stretches[-1].append(live.events[e])
        previous = e
    return stretches


# ---------- the file ----------


def _render(
    session: str,
    live_model: str,
    events: list[TranscriptEvent],
    labelled: Sequence[_Part],
    times: Sequence[Sequence[float]],
    missing: Sequence[Sequence[TranscriptEvent]],
) -> tuple[str, int]:
    """The file's text, and the most speakers any one part has."""
    blocks: list[tuple[float, str]] = []
    most, floor = 0, 0.0
    for n, (part, starts) in enumerate(zip(labelled, times, strict=True), 1):
        if n > 1:
            # Never before the part it follows: text said just before the cut
            # is stamped just after it.
            floor = max(floor, part.start_s)
            blocks.append((floor, (
                f"_Part {n}, from {hhmmss(part.start_s)}. Speaker numbers start again "
                "here: Speaker 1 below need not be Speaker 1 above._"
            )))
        numbers: dict[str, int] = {}
        for t, turn in zip(starts, part.turns, strict=True):
            floor = max(floor, t)
            who = LABELS[Direction.IN]
            if turn.speaker:
                who = f"Speaker {numbers.setdefault(turn.speaker, len(numbers) + 1)}"
            blocks.append((floor, f"**{who}** _{hhmmss(floor)}_\n{turn.text.strip()}"))
        most = max(most, len(numbers))
    for stretch in missing:
        blocks.append((stretch[0].t, (
            f"_No speaker labels from {hhmmss(stretch[0].t)} to "
            f"{hhmmss(stretch[-1].t)}. This is the live model's text._"
        )))
        blocks += [
            (t, f"**{LABELS[direction]}** _{hhmmss(t)}_\n{text}")
            for t, direction, _, text in paragraphs(list(stretch))
        ]
    # What the user said is not in the recording and comes from the live model.
    blocks += [
        (t, f"**{LABELS[direction]}** _{hhmmss(t)}_\n{text}")
        for t, direction, kind, text in paragraphs(events)
        if direction is Direction.OUT and kind == "source"
    ]
    blocks.sort(key=lambda block: block[0])
    head = (
        f"# Original transcript {session}\n\n"
        f"_engine: {MODEL}, from the recording, for what the other side said; "
        f"live ({live_model}) for your own words and for every time_\n\n"
        "_Speakers were told apart by voice and can be wrong: two people may "
        "share a number, and one may have two._\n"
    )
    return head + "".join(f"\n\n{text}" for _, text in blocks) + "\n", most
