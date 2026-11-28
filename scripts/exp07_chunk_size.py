"""Experiment 7: does the size of the input chunk change the translation?

The question came from a real call on 2026-11-25 whose Russian read
word-for-word: would sending the model bigger chunks than 100 ms give it more
to work with, and a better translation? And if not, does the one lever
Google's live-translate guide does document - a `system_instruction` carrying
a glossary and a register - take effect without turning the interpreter into
something else?

Four arms, every one fed the same clip at wall-clock speed:

  c100    100 ms chunks                       what production sends
  c500    500 ms chunks
  c2000   2000 ms chunks
  sys     100 ms chunks + a system instruction

Each arm runs more than once, and that is the point of the design rather than
a nicety: the model is not deterministic, so two c100 runs differ from each
other. Only a difference BETWEEN arms that exceeds the difference WITHIN an
arm says anything about chunk size.

Three choices keep the arms comparable:

- A chunk is sent when its LAST sample would exist, not its first. A real
  capture cannot hand over a 2 s chunk until 2 s have passed, so the delay a
  bigger chunk costs is in the measurement instead of being simulated away.
  (Experiments 2-5 sent first and slept after, which is 100 ms early; that
  did not matter while every run used the same size.)
- Sends are scheduled against a deadline, not `sleep(chunk)`, so the drift of
  hundreds of sleeps does not differ between arms.
- The clip is followed by digital silence in the same chunk size, as a live
  capture would follow it, so the model's tail is collected under the same
  conditions it would see on a call.

The config is production's own `build_config`, so what is measured is what
`sidetap_live` sends with one thing changed.

Clip: tests/fixtures/accented_en_16k.raw - 64.0 s of Slavic-accented English
narration, target "ru", i.e. the IN direction of the call that prompted this.
It is a FED CLIP of clean narration, which the model already translates
without mangling a term (docs/experiments/05-detection.md). It can show
whether chunk size or an instruction changes the model's behaviour; it cannot
show what either does to a noisy multi-speaker call.

`shapes` is the second half, run after --context was built on the result.
The arms above all use one shape: a fresh session, target "ru", no echo. A
real call uses two more, and both go through PRODUCTION's own factory and
session classes here rather than this script's loop, because the question is
what `sidetap_live` does, not what the API can do:

  resumed   the session is closed part-way and reopened from its resumption
            handle, as a reconnect after a mid-call death does. (A rotation
            opens its replacement with NO handle, the shape the arms above
            cover.) The split sits before either mention of "guanidinium
            urea".
            Run twice: the reopened session is given the instruction again,
            and is not. The second was meant as the control that says
            whether sending it on every open is necessary or merely harmless;
            one run of it did not settle that (see the write-up).
  out       the OUT direction: echo on, Russian in, English out, with and
            without an instruction.

Run (about 11 minutes for 4 arms x 2; needs GEMINI_API_KEY):
  uv run python scripts/exp07_chunk_size.py run
  uv run python scripts/exp07_chunk_size.py analyse
  uv run python scripts/exp07_chunk_size.py shapes      # about 5 minutes
  uv run python scripts/exp07_chunk_size.py shapes --only out
"""

from __future__ import annotations

import argparse
import array
import asyncio
import difflib
import itertools
import json
import os
import pathlib
import re
import statistics
import threading
import time
from dataclasses import dataclass, field

IN_RATE = 16000
OUT_RATE = 24000
FRAME_MS = 20
OUT_FRAME_BYTES = OUT_RATE * 2 * FRAME_MS // 1000  # 960
PEAK_THRESHOLD = 1000  # exp02: idle frames clear this 0.04% of the time, speech 75.5%

CLIP = pathlib.Path("tests/fixtures/accented_en_16k.raw")
TARGET_LANGUAGE = "ru"
OUT_DIR = pathlib.Path("docs/experiments/audio/exp07")  # gitignored
TAIL_S = 10.0

# Where speech starts and ends in the clip (20 ms frames, peak > 1000).
CLIP_SPEECH_START_S = 0.0
CLIP_SPEECH_END_S = 63.66

# Every rendering asked for here differs from what the model chose unprompted
# in experiment 5 ("гуанидиния мочевины", "исследовательской работы"), so a
# hit is evidence the instruction was read and not a coincidence.
INSTRUCTION = """\
Context: a chemist narrates a laboratory synthesis for a general audience.
Register: informal. Address the listener as «ты», never as «вы».
Glossary - always use these Russian terms:
- guanidinium urea -> гуанилмочевина
- research paper -> статья
- nitrating acid mixture -> нитрующая смесь
"""

# (asked for by INSTRUCTION, what experiment 5 produced without it)
MARKERS = {
    "guanidinium urea": (r"гуанилмочевин", r"гуанидин\w*[ -]мочевин"),
    "research paper": (r"\bстать[яиюеё]", r"исследовательск\w+ работ"),
    "nitrating mixture": (r"нитрующ\w+ смес", r"нитрующ\w+ кислот"),
    "address": (r"\b(?:ты|тебе|тебя|тобой)\b", r"\b(?:вы|вам|вас|вами)\b"),
}


# `shapes`: where the first session ends and the resumed one begins. Mid-
# sentence on purpose - after "nitrating acid mixture", before the first
# "guanidinium urea" (heard at 28.7 s and 34.7 s in the c100 runs).
RESUME_SPLIT_S = 23.5

# tests/fixtures/speech_en_16k.raw holds RUSSIAN speech despite its name
# (docs/experiments/02-voice-stability.md): a narration about Yemen.
CLIP_RU = pathlib.Path("tests/fixtures/speech_en_16k.raw")
OUT_FEED_S = 60.0
INSTRUCTION_OUT = """\
Context: a documentary narration about the history and geography of Yemen.
Glossary - always use these English terms:
- племена -> clans
- горные -> highland
"""
# (asked for by INSTRUCTION_OUT, the ordinary rendering)
MARKERS_OUT = {
    "племена": (r"\bclans?\b", r"\btrib\w+"),
    "горные": (r"\bhighlands?\b", r"\bmountain\w*"),
}


@dataclass(frozen=True)
class Arm:
    name: str
    chunk_ms: int
    instruction: str | None = None


ARMS = (
    Arm("c100", 100),
    Arm("c500", 500),
    Arm("c2000", 2000),
    Arm("sys", 100, INSTRUCTION),
)


@dataclass
class Record:
    arm: str
    repeat: int
    chunk_ms: int
    instruction: str | None
    fed_s: float
    connect_ms: float = 0.0
    error: str | None = None
    events: list = field(default_factory=list)  # (t, "source" | "target", text)
    chunks: list = field(default_factory=list)  # (t, bytes) per output audio message
    signals: dict = field(default_factory=dict)
    audio: bytearray = field(default_factory=bytearray)


# --- running ---------------------------------------------------------------


def note(message, t: float, record: Record) -> None:
    data = getattr(message, "data", None)
    if data:
        record.chunks.append((round(t, 4), len(data)))
        record.audio.extend(data)

    content = getattr(message, "server_content", None)
    if content is not None:
        for kind, attr in (("source", "input_transcription"), ("target", "output_transcription")):
            transcription = getattr(content, attr, None)
            if transcription is not None and getattr(transcription, "text", ""):
                record.events.append((round(t, 4), kind, transcription.text))
        # None of these belongs to an interpreter that never takes a turn, so
        # any of them appearing in the `sys` arm is the thing to look for.
        for flag in ("turn_complete", "generation_complete", "interrupted"):
            if getattr(content, flag, None):
                record.signals[flag] = record.signals.get(flag, 0) + 1

    if getattr(message, "go_away", None) is not None:
        record.signals["go_away"] = record.signals.get("go_away", 0) + 1


async def receiver(session, start: float, record: Record) -> None:
    # `session.receive()` ends after each turn, not with the connection; an
    # empty pass means the connection is finished. Same shape as live.py.
    while True:
        produced = False
        async for message in session.receive():
            produced = True
            note(message, time.monotonic() - start, record)
        if not produced:
            return


async def sender(session, fed: bytes, chunk_bytes: int, start: float, recv: asyncio.Task) -> None:
    from google.genai import types

    for offset in range(0, len(fed), chunk_bytes):
        chunk = fed[offset : offset + chunk_bytes]
        due = start + (offset + len(chunk)) / (IN_RATE * 2)
        delay = due - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        if recv.done():
            raise RuntimeError("the receive loop ended while audio was still being sent")
        await session.send_realtime_input(
            audio=types.Blob(data=chunk, mime_type=f"audio/pcm;rate={IN_RATE}")
        )


async def run_arm(client, arm: Arm, repeat: int, pcm: bytes) -> Record:
    from google.genai import types

    from sidetap_live.live import MODEL, build_config

    config = build_config(target_lang=TARGET_LANGUAGE, echo=False, handle=None)
    if arm.instruction:
        config.system_instruction = types.Content(parts=[types.Part(text=arm.instruction)])

    fed = pcm + b"\x00" * int(TAIL_S * IN_RATE * 2)
    record = Record(
        arm=arm.name,
        repeat=repeat,
        chunk_ms=arm.chunk_ms,
        instruction=arm.instruction,
        fed_s=len(fed) / (IN_RATE * 2),
    )
    connecting = time.monotonic()
    try:
        async with client.aio.live.connect(model=MODEL, config=config) as session:
            start = time.monotonic()
            record.connect_ms = (start - connecting) * 1000
            recv = asyncio.create_task(receiver(session, start, record))
            try:
                await sender(session, fed, IN_RATE * 2 * arm.chunk_ms // 1000, start, recv)
            finally:
                recv.cancel()
                ended = (await asyncio.gather(recv, return_exceptions=True))[0]
                if isinstance(ended, Exception):
                    record.error = f"receiver: {ended!r}"
    except Exception as exc:  # reported in the record: a refused arm is a result
        record.error = record.error or repr(exc)
    return record


def save(record: Record, out_dir: pathlib.Path) -> None:
    stem = out_dir / f"{record.arm}-{record.repeat}"
    audio = bytes(record.audio)
    stem.with_suffix(".raw").write_bytes(audio)
    samples = array.array("h")
    samples.frombytes(audio[: len(audio) // OUT_FRAME_BYTES * OUT_FRAME_BYTES])
    per_frame = OUT_FRAME_BYTES // 2
    peaks = [
        max(abs(s) for s in samples[i : i + per_frame]) for i in range(0, len(samples), per_frame)
    ]
    body = {k: v for k, v in record.__dict__.items() if k != "audio"}
    body["peaks"] = peaks
    stem.with_suffix(".json").write_text(json.dumps(body, ensure_ascii=False))


async def run(args) -> None:
    from google import genai

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    pcm = CLIP.read_bytes()
    if args.limit_s:
        pcm = pcm[: int(args.limit_s * IN_RATE) * 2]
    arms = [arm for arm in ARMS if not args.arms or arm.name in args.arms.split(",")]
    args.out.mkdir(parents=True, exist_ok=True)

    # Repeats are the outer loop, so anything that drifts over the ten
    # minutes lands on every arm instead of on the last one.
    for repeat in range(1, args.repeats + 1):
        for arm in arms:
            record = await run_arm(client, arm, repeat, pcm)
            save(record, args.out)
            words = sum(len(text.split()) for _, kind, text in record.events if kind == "target")
            print(
                f"{arm.name}-{repeat}: connected in {record.connect_ms:.0f} ms, "
                f"{len(record.audio) / (OUT_RATE * 2):.1f} s of audio out, "
                f"{words} target words, signals={record.signals}, error={record.error}",
                flush=True,
            )


# --- analysis --------------------------------------------------------------


def text_of(record: dict, kind: str) -> str:
    joined = "".join(text for _, k, text in record["events"] if k == kind)
    return re.sub(r"\s+", " ", joined).strip()


def words_of(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, words_of(a), words_of(b), autojunk=False).ratio()


def heard_at(record: dict) -> list[float]:
    """When a listener would hear each speech frame, with no backlog drain.

    A frame cannot play before it arrives or before the one ahead of it has
    finished, so this is the earliest a plain queue could play it.
    """
    arrivals: list[float] = []
    carried = 0
    for t, size in record["chunks"]:
        carried += size
        while len(arrivals) < carried // OUT_FRAME_BYTES:
            arrivals.append(t)
    heard: list[float] = []
    play = 0.0
    for arrival, peak in zip(arrivals, record["peaks"]):
        play = max(arrival, play + FRAME_MS / 1000)
        if peak > PEAK_THRESHOLD:
            heard.append(play)
    return heard


def analyse(args) -> None:
    # One file per run, "<arm>-<repeat>.json"; `shapes` writes beside them.
    records = [json.loads(p.read_text()) for p in sorted(args.out.glob("*-[0-9]*.json"))]
    if not records:
        raise SystemExit(f"no runs in {args.out}")
    name = {id(r): f"{r['arm']}-{r['repeat']}" for r in records}

    print("=== runs ===")
    print(
        f"{'run':9} {'onset':>6} {'median':>7} {'finish':>7} {'speech':>7} "
        f"{'src w':>6} {'tgt w':>6} {'tgt ev':>6} {'w/ev':>5}  signals / error"
    )
    for r in records:
        heard = heard_at(r)
        target_events = [text for _, kind, text in r["events"] if kind == "target"]
        target_words = len(words_of(text_of(r, "target")))
        per_event = target_words / len(target_events) if target_events else 0.0
        if heard:
            timing = (
                f"{heard[0] - CLIP_SPEECH_START_S:6.2f} {statistics.median(heard):7.2f} "
                f"{heard[-1] - CLIP_SPEECH_END_S:+7.2f} {len(heard) * FRAME_MS / 1000:7.2f}"
            )
        else:
            timing = f"{'-':>6} {'-':>7} {'-':>7} {0.0:7.2f}"
        print(
            f"{name[id(r)]:9} {timing} {len(words_of(text_of(r, 'source'))):6d} "
            f"{target_words:6d} {len(target_events):6d} {per_event:5.1f}  "
            f"{r['signals'] or ''} {r['error'] or ''}"
        )
    print(
        "onset  = first translated speech heard, seconds after the clip's speech starts\n"
        "median = when half the translated speech has been heard, seconds into the run\n"
        "finish = last translated speech heard, seconds after the clip's speech ends\n"
        "speech = seconds of output frames peaking above the speech threshold"
    )

    for kind, label in (("source", "what the model heard"), ("target", "the translation")):
        print(f"\n=== word-level similarity of {label}, by pair of arms ===")
        pairs: dict[tuple[str, str], list[float]] = {}
        for a, b in itertools.combinations(records, 2):
            key = tuple(sorted((a["arm"], b["arm"])))
            pairs.setdefault(key, []).append(similarity(text_of(a, kind), text_of(b, kind)))
        for (left, right), values in sorted(pairs.items(), key=lambda kv: kv[0][0] != kv[0][1]):
            tag = "within" if left == right else "across"
            spread = " ".join(f"{v:.3f}" for v in values)
            print(f"  {tag} {left:6} {right:6} mean {statistics.mean(values):.3f}   [{spread}]")

    print("\n=== glossary and register: asked-for rendering / unprompted rendering ===")
    print(f"{'run':9} " + " ".join(f"{term:>18}" for term in MARKERS))
    for r in records:
        target = text_of(r, "target").lower()
        cells = [
            f"{len(re.findall(asked, target))} / {len(re.findall(unprompted, target))}"
            for asked, unprompted in MARKERS.values()
        ]
        print(f"{name[id(r)]:9} " + " ".join(f"{cell:>18}" for cell in cells))

    print("\n=== transcripts ===")
    for r in records:
        print(f"\n--- {name[id(r)]} heard ---\n{text_of(r, 'source')}")
        print(f"\n--- {name[id(r)]} said ---\n{text_of(r, 'target')}")


# --- shapes: the paths a real call takes, through production's classes ------


def drive(session, pcm: bytes, tail_s: float) -> dict:
    """Feed `pcm` through a production session at wall-clock speed.

    `died` is a Closed that arrived before this function asked for one: the
    server refusing or dropping the session, which is the failure to look for.
    """
    from sidetap_live.types import (
        BLOCK_BYTES,
        AudioOut,
        Closed,
        ResumptionHandle,
        SourceText,
        TargetText,
    )

    got = {"source": "", "target": "", "handle": None, "died": None, "speech_s": 0.0}
    asked_to_close = threading.Event()

    def collect() -> None:
        leftover = b""
        for event in session.events():
            if isinstance(event, SourceText):
                got["source"] += event.text
            elif isinstance(event, TargetText):
                got["target"] += event.text
            elif isinstance(event, ResumptionHandle):
                got["handle"] = event.handle
            elif isinstance(event, AudioOut):
                buf = leftover + event.pcm
                whole = len(buf) // OUT_FRAME_BYTES * OUT_FRAME_BYTES
                samples = array.array("h")
                samples.frombytes(buf[:whole])
                per_frame = OUT_FRAME_BYTES // 2
                for i in range(0, len(samples), per_frame):
                    if max(abs(s) for s in samples[i : i + per_frame]) > PEAK_THRESHOLD:
                        got["speech_s"] += FRAME_MS / 1000
                leftover = buf[whole:]
            elif isinstance(event, Closed) and not asked_to_close.is_set():
                got["died"] = event.reason

    collector = threading.Thread(target=collect, daemon=True)
    collector.start()
    fed = pcm + b"\x00" * int(tail_s * IN_RATE * 2)
    start = time.monotonic()
    for offset in range(0, len(fed), BLOCK_BYTES):
        delay = start + (offset + BLOCK_BYTES) / (IN_RATE * 2) - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        if got["died"] is not None:
            break
        session.send(fed[offset : offset + BLOCK_BYTES])
    asked_to_close.set()
    session.close()
    collector.join(timeout=5.0)
    got["source"] = re.sub(r"\s+", " ", got["source"]).strip()
    got["target"] = re.sub(r"\s+", " ", got["target"]).strip()
    got["speech_s"] = round(got["speech_s"], 2)
    return got


def marks(text: str, markers: dict) -> str:
    return ", ".join(
        f"{term}: {len(re.findall(asked, text.lower()))} asked-for / "
        f"{len(re.findall(ordinary, text.lower()))} ordinary"
        for term, (asked, ordinary) in markers.items()
    )


def redacted(row: dict) -> dict:
    """`row` without its resumption handle, which reopens a live session."""
    return row | {"handle": "<redacted>" if row["handle"] else None}


def shapes(args) -> None:
    from google import genai

    from sidetap_live.live import build_factory

    # Read before any session opens, and only what the chosen half needs:
    # both fixtures are gitignored, and a missing one must not be found out
    # after the other half's sessions have been paid for.
    clip = CLIP.read_bytes() if args.only != "out" else b""
    russian = (
        CLIP_RU.read_bytes()[: int(OUT_FEED_S * IN_RATE) * 2]
        if args.only != "resumed"
        else b""
    )

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    with_instruction = build_factory(client, instruction=INSTRUCTION)
    plain = build_factory(client)
    args.out.mkdir(parents=True, exist_ok=True)
    saved = args.out / "shapes.json"
    # --only reruns one half, and must not erase the other half's record.
    results = json.loads(saved.read_text()) if saved.exists() else {}

    def keep(label: str, row: dict) -> None:
        """Saved row by row, so a later failure loses nothing already run."""
        results[label] = row
        saved.write_text(json.dumps(results, ensure_ascii=False, indent=1))

    split = int(RESUME_SPLIT_S * IN_RATE) * 2
    # Every term, not only the one the split was placed for: counted alone,
    # "guanidinium urea" hid that the uninstructed session used another
    # glossary rendering.
    glossary = {k: MARKERS[k] for k in MARKERS if k != "address"}
    resumed = (("resumed, instruction sent again", with_instruction),
               ("resumed, instruction NOT sent again", plain))
    for label, reopen_with in resumed if args.only != "out" else ():
        first = drive(with_instruction.open(TARGET_LANGUAGE, echo=False), clip[:split], 0.0)
        if first["died"] or not first["handle"]:
            # Redacted here too: a session that died AFTER a handle was
            # issued still holds a live one.
            print(f"{label}: no handle to resume from - {redacted(first)}", flush=True)
            keep(label, {"first": redacted(first)})
            continue
        second = drive(
            reopen_with.open(TARGET_LANGUAGE, echo=False, handle=first["handle"]),
            clip[split:],
            TAIL_S,
        )
        keep(label, {"first": redacted(first), "second": redacted(second)})
        print(
            f"{label}: died={second['died']}, {second['speech_s']} s of speech, "
            f"{marks(second['target'], glossary)}\n  said: {second['target']}",
            flush=True,
        )

    out = (("out, no instruction", plain),
           ("out, with instruction", build_factory(client, instruction=INSTRUCTION_OUT)))
    for label, factory in out if args.only != "resumed" else ():
        got = drive(factory.open("en", echo=True), russian, TAIL_S)
        keep(label, redacted(got))
        print(
            f"{label}: died={got['died']}, {got['speech_s']} s of speech, "
            f"{marks(got['target'], MARKERS_OUT)}\n  heard: {got['source']}\n  said: {got['target']}",
            flush=True,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("run", "analyse", "shapes"):
        p = sub.add_parser(command)
        p.add_argument("--out", type=pathlib.Path, default=OUT_DIR)
        if command == "run":
            p.add_argument("--arms", help="comma-separated subset, e.g. c100,sys")
            p.add_argument("--repeats", type=int, default=2)
            p.add_argument("--limit-s", type=float, help="feed only this much of the clip")
        if command == "shapes":
            p.add_argument("--only", choices=("resumed", "out"), help="run one half")
    args = parser.parse_args()
    if args.command == "run":
        asyncio.run(run(args))
    elif args.command == "analyse":
        analyse(args)
    else:
        shapes(args)


if __name__ == "__main__":
    main()
