"""Experiment 8: is gemini-4-live-translate a drop-in for the model this was measured on?

Google released `gemini-4-live-translate` on 2026-12-02 and calls it a drop-in
upgrade: "Replace gemini-3.5-live-translate-preview ... No other code changes
are required." That is a statement about the API. This program rests on things
the API does not promise and Google does not document for either model, every
one of them measured on the old one:

  - a fresh session emits nothing for ~3 s      SESSION_PROBATION_S, make-before-break
  - output arrives at about realtime            STARVED_RATIO, the lag cap
  - between utterances it is exact digital 0    DRAIN_PEAK, the drain
  - idle output stays under 2000, speech over   SPEECH_PEAK, the duck
  - IN falls silent on its own target language  the echo asymmetry
  - a system instruction is obeyed              --context
  - GoAway near 540 s, 1008 past time_left      the rotation

So the same clips go through both models, in the same sitting, through
production's own `build_config`, in 100 ms chunks at wall-clock speed:

  in         accented English -> ru, echo off         IN's shape
  in-sys     the same, with experiment 7's glossary   --context
  out        Russian -> en, echo on                   OUT's shape
  idle       digital silence -> ru, echo off          nothing to translate
  same       English -> en, echo off                  IN, when they speak your language
  same-echo  English -> en, echo on                   OUT, when you speak theirs

Models are the INNER loop, so anything that drifts over the sitting lands on
both. `limits` is experiment 3 run on another model: it feeds silence for
twelve minutes, or `--minutes N`, and logs how the connection ends if it
does. Twelve was not enough for the new model: it was still open.

`run` refuses before it opens anything: a mistyped arm, a clip that is not
there (both are gitignored), and a run number an earlier sitting's recordings
are already filed under.

These are FED CLIPS of clean narration. Experiments 2 and 4 were both
overturned by a real call; this one decides only whether the new model is
worth trying on one.

Run:
  GEMINI_API_KEY=... uv run python scripts/exp08_model_compare.py run
  uv run python scripts/exp08_model_compare.py analyse
  GEMINI_API_KEY=... uv run python scripts/exp08_model_compare.py limits --minutes 30
"""

import argparse
import array
import asyncio
import builtins
import importlib.util
import itertools
import json
import os
import pathlib
import re
import statistics
import time
from dataclasses import dataclass, field

# A sibling script, not a package: scripts/ is sys.path[0] when this is run.
import exp07_chunk_size as e7

# The thresholds under test are production's own, imported and not copied: a
# copy goes on reporting "frames over SPEECH_PEAK (2000)" after a real call
# has moved the constant. playout.py imports nothing third-party.
from sidetap_live.playout import DRAIN_PEAK, MIN_DRAIN_RUN_MS, SPEECH_PEAK

OLD = "gemini-3.5-live-translate-preview"
NEW = "gemini-4-live-translate"
OUT_DIR = pathlib.Path("docs/experiments/audio/exp08")  # gitignored
CHUNK_MS = 100  # what production sends
IN_FRAME_BYTES = e7.IN_RATE * 2 * e7.FRAME_MS // 1000

MIN_DRAIN_RUN_FRAMES = MIN_DRAIN_RUN_MS // e7.FRAME_MS  # in THIS script's frames
WINDOW_S = 10.0
RATE_PER_MIN = 0.0368  # $, input and output audio together; CLAUDE.md's $2.21 an hour


@dataclass(frozen=True)
class Arm:
    name: str
    clip: str  # "en", "ru" or "silence"
    target: str
    echo: bool
    limit_s: float | None = None
    instruction: str | None = None
    tail_s: float = 10.0


ARMS = (
    Arm("in", "en", "ru", echo=False),
    Arm("in-sys", "en", "ru", echo=False, instruction=e7.INSTRUCTION),
    Arm("out", "ru", "en", echo=True, limit_s=e7.OUT_FEED_S),
    Arm("idle", "silence", "ru", echo=False, limit_s=40.0, tail_s=0.0),
    Arm("same", "en", "en", echo=False, limit_s=30.0),
    Arm("same-echo", "en", "en", echo=True, limit_s=30.0),
)


@dataclass
class Record:
    model: str
    arm: str
    repeat: int
    fed_s: float
    # Where speech starts and ends in what was fed, or None for silence.
    spoken: tuple[float, float] | None
    connect_ms: float = 0.0
    error: str | None = None
    events: list = field(default_factory=list)  # (t, "source" | "target", text)
    chunks: list = field(default_factory=list)  # (t, bytes) per output audio message
    signals: dict = field(default_factory=dict)
    audio: bytearray = field(default_factory=bytearray)


def frame_peaks(pcm: bytes, frame_bytes: int) -> list[int]:
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) // frame_bytes * frame_bytes])
    per_frame = frame_bytes // 2
    return [max(abs(s) for s in samples[i : i + per_frame]) for i in range(0, len(samples), per_frame)]


def clip_of(arm: Arm) -> bytes:
    if arm.clip == "silence":
        return b"\x00" * int(arm.limit_s * e7.IN_RATE) * 2
    pcm = (e7.CLIP if arm.clip == "en" else e7.CLIP_RU).read_bytes()
    if arm.limit_s:
        pcm = pcm[: int(arm.limit_s * e7.IN_RATE) * 2]
    return pcm


def spoken_window(pcm: bytes) -> tuple[float, float] | None:
    loud = [i for i, peak in enumerate(frame_peaks(pcm, IN_FRAME_BYTES)) if peak > e7.PEAK_THRESHOLD]
    if not loud:
        return None
    return (loud[0] * e7.FRAME_MS / 1000, (loud[-1] + 1) * e7.FRAME_MS / 1000)


def tag(model: str) -> str:
    return re.sub(r"[^a-z0-9.]+", "-", model.lower()).strip("-")


def stem(model: str, arm: str, repeat: int) -> str:
    # Joined by hand, never with_suffix(): a model name carries a dot of its
    # own, and "gemini-3.5-...".with_suffix(".json") is "gemini-3.json" for
    # every arm, each run overwriting the one before.
    return f"{tag(model)}__{arm}-{repeat}"


# --- running ---------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    models: list[str]
    arms: list[Arm]
    repeats: range
    clips: dict[str, bytes]  # by arm name, read before anything is billed


def plan(args) -> Plan:
    """What `run` will do, or SystemExit saying why not. Opens no session.

    Every refusal here used to arrive late or not at all. A mistyped arm was
    skipped in silence. A missing clip raised at its own arm, after the arms
    before it had been run and billed on both models. And a second sitting
    numbered from 1 wrote over the first one's recordings, which is how a
    whole model's runs were lost once already.
    """
    models = [name.strip() for name in args.models.split(",") if name.strip()]
    if not models:
        raise SystemExit("--models names no model")
    if args.repeats < 1 or args.first_repeat < 1:
        raise SystemExit("--repeats and --first-repeat count from 1")

    if args.arms is None:
        arms = list(ARMS)
    else:
        asked = [name.strip() for name in args.arms.split(",") if name.strip()]
        known = {arm.name for arm in ARMS}
        unknown = [name for name in asked if name not in known]
        if unknown or not asked:
            raise SystemExit(
                f"--arms: no such arm: {', '.join(unknown) or '(none named)'}. "
                f"The arms are {', '.join(arm.name for arm in ARMS)}"
            )
        arms = [arm for arm in ARMS if arm.name in asked]

    clips = {}
    for arm in arms:
        try:
            clips[arm.name] = clip_of(arm)
        except OSError as exc:
            raise SystemExit(
                f"arm {arm.name!r} cannot read its clip: {exc}. "
                "Nothing was run. The clips are gitignored; see scripts/exp07_chunk_size.py"
            ) from exc

    repeats = range(args.first_repeat, args.first_repeat + args.repeats)
    if not args.force:
        taken = sorted(
            name
            for name in (stem(m, a.name, r) for r in repeats for a in arms for m in models)
            if (args.out / f"{name}.json").exists() or (args.out / f"{name}.raw").exists()
        )
        if taken:
            used = [
                int(found.group(1))
                for m in models
                for a in arms
                for path in args.out.glob(f"{tag(m)}__{a.name}-*")
                if (found := re.fullmatch(rf"{re.escape(a.name)}-(\d+)", path.stem.split("__")[-1]))
            ]
            raise SystemExit(
                f"{args.out} already holds {', '.join(taken)}. Nothing was run. "
                f"Number this sitting past them with --first-repeat {max(used) + 1}, "
                "or pass --force to write over them"
            )
    return Plan(models=models, arms=arms, repeats=repeats, clips=clips)


async def run_one(client, model: str, arm: Arm, repeat: int, pcm: bytes) -> Record:
    from sidetap_live.live import build_config

    config = build_config(
        target_lang=arm.target, echo=arm.echo, handle=None, instruction=arm.instruction
    )
    fed = pcm + b"\x00" * int(arm.tail_s * e7.IN_RATE) * 2
    record = Record(
        model=model,
        arm=arm.name,
        repeat=repeat,
        fed_s=len(fed) / (e7.IN_RATE * 2),
        spoken=spoken_window(pcm),
    )
    connecting = time.monotonic()
    try:
        async with client.aio.live.connect(model=model, config=config) as session:
            start = time.monotonic()
            record.connect_ms = (start - connecting) * 1000
            recv = asyncio.create_task(e7.receiver(session, start, record))
            try:
                await e7.sender(session, fed, e7.IN_RATE * 2 * CHUNK_MS // 1000, start, recv)
            finally:
                recv.cancel()
                ended = (await asyncio.gather(recv, return_exceptions=True))[0]
                if isinstance(ended, Exception):
                    record.error = f"receiver: {ended!r}"
    except Exception as exc:  # reported in the record: a refused arm is a result
        record.error = record.error or repr(exc)
    return record


def save(record: Record, out_dir: pathlib.Path) -> None:
    name = stem(record.model, record.arm, record.repeat)
    audio = bytes(record.audio)
    (out_dir / f"{name}.raw").write_bytes(audio)
    body = {k: v for k, v in record.__dict__.items() if k != "audio"}
    body["peaks"] = frame_peaks(audio, e7.OUT_FRAME_BYTES)
    (out_dir / f"{name}.json").write_text(json.dumps(body, ensure_ascii=False))


async def run(args) -> None:
    sitting = plan(args)  # first: every refusal it makes costs nothing yet

    from google import genai

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    args.out.mkdir(parents=True, exist_ok=True)

    for repeat in sitting.repeats:
        for arm in sitting.arms:
            for model in sitting.models:
                record = await run_one(client, model, arm, repeat, sitting.clips[arm.name])
                save(record, args.out)
                words = sum(len(t.split()) for _, kind, t in record.events if kind == "target")
                print(
                    f"{tag(model)} {arm.name}-{repeat}: connected in {record.connect_ms:.0f} ms, "
                    f"{len(record.audio) / (e7.OUT_RATE * 2):.1f} s of audio out, "
                    f"{words} target words, signals={record.signals}, error={record.error}",
                    flush=True,
                )


# --- analysis --------------------------------------------------------------


def delivery(record: dict) -> tuple[float, float, float] | None:
    """(overall, slowest window, fastest window), as audio seconds per wall second.

    From the first chunk to the last, so the silent start is not counted
    against the pace: that is `first` in the table, and a separate question.
    """
    chunks = record["chunks"]
    if len(chunks) < 2:
        return None
    first, last = chunks[0][0], chunks[-1][0]
    if last <= first:
        return None
    per_second = e7.OUT_RATE * 2
    overall = sum(size for _, size in chunks[1:]) / per_second / (last - first)
    windows = []
    edge = first
    while edge + WINDOW_S <= last:
        got = sum(size for t, size in chunks if edge < t <= edge + WINDOW_S)
        windows.append(got / per_second / WINDOW_S)
        edge += WINDOW_S
    if not windows:
        return (overall, overall, overall)
    return (overall, min(windows), max(windows))


def drainable(peaks: list[int]) -> float:
    """Share of frames inside a quiet run long enough for the drain to act on."""
    total = 0
    for quiet, run in itertools.groupby(peaks, key=lambda peak: peak < DRAIN_PEAK):
        length = len(list(run))
        if quiet and length >= MIN_DRAIN_RUN_FRAMES:
            total += length
    return total / len(peaks) if peaks else 0.0


def speech_frames(peaks: list[int]) -> int:
    """Frames the duck would call speech: `>=`, as `playout.has_speech` has it."""
    return sum(peak >= SPEECH_PEAK for peak in peaks)


def pct(part: int | float, whole: int) -> str:
    return f"{100 * part / whole:5.1f}" if whole else "    -"


def analyse(args) -> None:
    records = [json.loads(p.read_text()) for p in sorted(args.out.glob("*__*-[0-9]*.json"))]
    if not records:
        raise SystemExit(f"no runs in {args.out}")
    arm_order = {arm.name: i for i, arm in enumerate(ARMS)}
    records.sort(key=lambda r: (arm_order.get(r["arm"], 99), r["repeat"], r["model"]))

    def name(r: dict) -> str:
        return f"{r['arm']}-{r['repeat']} {tag(r['model'])}"

    print("=== timing ===")
    print(
        f"{'run':45} {'conn':>5} {'first':>6} {'onset':>6} {'median':>7} {'finish':>7} "
        f"{'pace':>5} {'slow':>5} {'fast':>5}"
    )
    for r in records:
        heard = e7.heard_at(r)
        first = f"{r['chunks'][0][0]:6.2f}" if r["chunks"] else f"{'-':>6}"
        if heard and r["spoken"]:
            timing = (
                f"{heard[0] - r['spoken'][0]:6.2f} {statistics.median(heard):7.2f} "
                f"{heard[-1] - r['spoken'][1]:+7.2f}"
            )
        else:
            timing = f"{'-':>6} {'-':>7} {'-':>7}"
        rate = delivery(r)
        pace = f"{rate[0]:5.3f} {rate[1]:5.2f} {rate[2]:5.2f}" if rate else f"{'-':>5} {'-':>5} {'-':>5}"
        print(f"{name(r):45} {r['connect_ms']:5.0f} {first} {timing} {pace}  {r['error'] or ''}")
    print(
        "conn   = ms to open the connection\n"
        "first  = seconds after connecting until the first output audio arrives\n"
        "onset  = first translated speech heard, seconds after the fed speech starts\n"
        "median = when half the translated speech has been heard, seconds into the run\n"
        "finish = last translated speech heard, seconds after the fed speech ends\n"
        f"pace   = output audio seconds per wall second, first chunk to last; "
        f"slow/fast = its {WINDOW_S:g} s windows"
    )

    print("\n=== what the output is made of (20 ms frames) ===")
    print(
        f"{'run':45} {'audio s':>7} {'zero %':>6} {'<64 %':>6} {'drain %':>7} "
        f"{'>1000 %':>7} {'duck %':>7} {'spk med':>7} {'max':>6} {'src w':>5} {'tgt w':>5}  signals"
    )
    for r in records:
        peaks = r["peaks"]
        n = len(peaks)
        loud = [p for p in peaks if p > e7.PEAK_THRESHOLD]
        print(
            f"{name(r):45} {n * e7.FRAME_MS / 1000:7.1f} "
            f"{pct(sum(p == 0 for p in peaks), n):>6} "
            f"{pct(sum(p < DRAIN_PEAK for p in peaks), n):>6} "
            f"{100 * drainable(peaks):7.1f} "
            f"{pct(len(loud), n):>7} "
            f"{pct(speech_frames(peaks), n):>7} "
            f"{statistics.median(loud) if loud else 0:7.0f} {max(peaks, default=0):6d} "
            f"{len(e7.words_of(e7.text_of(r, 'source'))):5d} "
            f"{len(e7.words_of(e7.text_of(r, 'target'))):5d}  {r['signals'] or ''}"
        )
    print(
        "zero %  = frames of exact digital silence\n"
        f"<64 %   = frames under DRAIN_PEAK ({DRAIN_PEAK}); drain % = those in runs the drain acts on\n"
        f"duck %  = frames at or over SPEECH_PEAK ({SPEECH_PEAK}), which is what closes the duck\n"
        "spk med = median peak of the frames over 1000; max = the loudest frame"
    )

    for kind, label in (("source", "what the model heard"), ("target", "the translation")):
        print(f"\n=== word-level similarity of {label} ===")
        by_arm: dict[str, list[dict]] = {}
        for r in records:
            by_arm.setdefault(r["arm"], []).append(r)
        for arm, runs in by_arm.items():
            for a, b in itertools.combinations(runs, 2):
                if not (e7.text_of(a, kind) and e7.text_of(b, kind)):
                    continue
                where = "same model  " if a["model"] == b["model"] else "across models"
                value = e7.similarity(e7.text_of(a, kind), e7.text_of(b, kind))
                print(f"  {arm:10} {where} {name(a):40} {name(b):40} {value:.3f}")

    print("\n=== glossary and register: asked-for rendering / unprompted rendering ===")
    print(f"{'run':45} " + " ".join(f"{term:>18}" for term in e7.MARKERS))
    for r in records:
        if r["arm"] not in ("in", "in-sys"):
            continue
        target = e7.text_of(r, "target").lower()
        cells = [
            f"{len(re.findall(asked, target))} / {len(re.findall(unprompted, target))}"
            for asked, unprompted in e7.MARKERS.values()
        ]
        print(f"{name(r):45} " + " ".join(f"{cell:>18}" for cell in cells))

    print("\n=== transcripts ===")
    for r in records:
        print(f"\n--- {name(r)} heard ---\n{e7.text_of(r, 'source')}")
        print(f"\n--- {name(r)} said ---\n{e7.text_of(r, 'target')}")


# --- limits: experiment 3, on another model --------------------------------


_HANDLE = re.compile(r"""\b((?:new_|last_)?handle[=:]\s?)(?:'[^']*'|"[^"]*")""")


def mask(line: str) -> str:
    """`line` without a resumption handle's value. A handle reopens a session."""
    return _HANDLE.sub(r"\1'<redacted>'", line)


def prepared_exp03(model: str, minutes: float):
    """scripts/exp03_session_limits.py, set to `model` and `minutes`, handles masked.

    Experiment 3 prints every resumption handle it is sent, about one a
    second on the new model, and each reopens a live session. Masking was
    left to whoever kept the log, which is to say to memory. Its `print` is
    replaced here instead, so nothing it writes carries one.
    """
    spec = importlib.util.spec_from_file_location(
        "exp03_session_limits", pathlib.Path(__file__).with_name("exp03_session_limits.py")
    )
    exp03 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(exp03)
    for constant in ("MODEL", "RUN_S"):
        if not hasattr(exp03, constant):  # renamed there: setting it here would do nothing
            raise SystemExit(f"exp03_session_limits.py no longer has {constant}")
    exp03.MODEL = model
    exp03.RUN_S = round(minutes * 60)

    def masked_print(*values, **kwargs) -> None:
        builtins.print(*(mask(str(value)) for value in values), **kwargs)

    exp03.print = masked_print
    return exp03


def limits(args) -> None:
    exp03 = prepared_exp03(args.model, args.minutes)
    print(
        f"model: {exp03.MODEL}, for {exp03.RUN_S} s and a {exp03.RESUME_RUN_S} s reconnect: "
        f"about ${(exp03.RUN_S + exp03.RESUME_RUN_S) / 60 * RATE_PER_MIN:.2f}",
        flush=True,
    )
    asyncio.run(exp03.main())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    runner = sub.add_parser("run")
    runner.add_argument("--models", default=f"{OLD},{NEW}", help="comma-separated")
    runner.add_argument("--arms", help="comma-separated subset, e.g. in,idle")
    runner.add_argument("--repeats", type=int, default=1)
    runner.add_argument(
        "--first-repeat", type=int, default=1,
        help="number the runs from here, to add repeats beside an earlier sitting's",
    )
    runner.add_argument(
        "--force", action="store_true",
        help="write over recordings already filed under these run numbers",
    )
    analyser = sub.add_parser("analyse")
    for p in (runner, analyser):
        p.add_argument("--out", type=pathlib.Path, default=OUT_DIR)
    limiter = sub.add_parser("limits")
    limiter.add_argument("--model", default=NEW)
    limiter.add_argument(
        "--minutes", type=float, default=12.0,
        help="how long to hold the connection open, fed silence and billed the "
        "whole time (default: %(default)g, experiment 3's; the new model was "
        "still open then)",
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "run":
        asyncio.run(run(args))
    elif args.command == "analyse":
        analyse(args)
    else:
        limits(args)


if __name__ == "__main__":
    main()
