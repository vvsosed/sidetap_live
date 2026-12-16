"""Command line entry point and wiring."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

from .adapters import (
    MissingToolError,
    PwDumpGraphSource,
    PwLinkLinker,
    SubprocessLauncher,
    SystemClock,
)
from .capture import CaptureError
from .graph import PLAYBACK_STREAM, SINK, SOURCE, PwGraph
from .live import MODEL
from .ports import Clock, GraphSource, Linker, ProcessLauncher
from .types import (
    IDLE_SUSPEND_S,
    LAG_CAP_S,
    SUPPRESSED_SUSPEND_S,
    TARGET_LATENCY_S,
)

log = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sidetap-live",
        description="Real-time two-way voice interpretation for any call.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    devices = sub.add_parser(
        "devices", help="list sinks, sources and apps currently playing audio"
    )
    # Every subcommand takes -v: main()'s catch-all uses it to choose between
    # one clean line and a real traceback.
    devices.add_argument("-v", "--verbose", action="store_true")

    label = sub.add_parser(
        "label",
        help="say who spoke in a call already recorded with --record-in",
        description="Rewrite <session>.original.md with speaker labels. Sends "
        "the recording, other people's voices, to Google, and deletes it from "
        "there as soon as the answer is back. About 30 cents an hour of call, "
        "each time it is run.",
    )
    label.add_argument(
        "session", type=Path, help="any file of the session, or its name without a suffix"
    )
    label.add_argument("-v", "--verbose", action="store_true")

    doctor = sub.add_parser("doctor", help="check the environment before a call")
    doctor.add_argument(
        "--install", action="store_true", help="write the virtual-mic config if absent"
    )
    doctor.add_argument(
        "--repair", action="store_true", help="restore the audio graph after a crash"
    )
    doctor.add_argument(
        "--no-api-check",
        action="store_true",
        help="skip opening a live session. Not with --model, --context or "
        "a language: the live session is the only check that tests them",
    )
    # The live-session probe opens one session per language named; without
    # them it probes "en" only, which proves the key and not the languages.
    doctor.add_argument(
        "--their-lang", metavar="BCP47", help="open a live session for this language too"
    )
    doctor.add_argument(
        "--my-lang", metavar="BCP47", help="open a live session for this language too"
    )
    # The other user-supplied thing in the setup message. On `run` a file the
    # server refuses is found out only after the call has been rerouted.
    doctor.add_argument(
        "--context",
        type=context_file,
        default=None,
        metavar="FILE",
        help="open the live session with this --context file, to find out "
        "before a call whether the server accepts it",
    )
    # The third user-supplied thing in the setup message, and the one a key
    # can simply not have: a new model rolls out per account.
    doctor.add_argument(
        "--model",
        type=model_name,
        default=MODEL,
        metavar="NAME",
        help="open the live session on this model, to find out before a "
        "call whether your key can use it (default: %(default)s)",
    )
    doctor.add_argument("-v", "--verbose", action="store_true")

    run = sub.add_parser(
        "run",
        help="start interpreting",
        epilog="Note: there is no --phrase flag. sidetap boosts recognition "
        "of names and jargon through Speech-to-Text phrase hints, and this "
        "single speech-to-speech model exposes no equivalent. --context is "
        "the nearest thing: it is measured to change how a term is "
        "rendered, not whether a name is heard.",
    )

    sources = run.add_argument_group("audio sources")
    sources.add_argument(
        "--app",
        metavar="NAME",
        required=True,
        help="tap this application's audio (e.g. zoom, viber). "
        "Run `sidetap-live devices` mid-call to see the options.",
    )
    sources.add_argument("--mic", help="microphone node name or substring")
    sources.add_argument(
        "--mic-gate",
        dest="mic_gate",
        action="store_true",
        help="for loudspeakers: feed the outgoing direction silence while "
             "they, or the translation, can be heard, so your microphone "
             "does not send the call back translated. You cannot be heard "
             "while incoming sound is playing, and a noise from anyone "
             "during your sentence cuts a hole in it. Off by default: with "
             "headphones it only costs you that",
    )
    sources.add_argument(
        "--latency", default="100ms", help="PipeWire stream latency (default 100ms)"
    )

    langs = run.add_argument_group("languages")
    langs.add_argument(
        "--their-lang", required=True, metavar="BCP47",
        help="what the remote party speaks, e.g. ru-RU",
    )
    langs.add_argument(
        "--my-lang", required=True, metavar="BCP47",
        help="what you speak, e.g. en-US",
    )
    langs.add_argument(
        "--context",
        type=context_file,
        default=None,
        metavar="FILE",
        help="a text file telling the model what the call is about: who is "
        "on it, the jargon, which terms to keep untranslated, how formal to "
        "be. Sent to BOTH directions as the system instruction, so write "
        "what is true of both. A glossary was measured to be obeyed for "
        "most terms, not all (docs/experiments/07-chunk-size.md); whether "
        "naming a word helps the model HEAR it has not been measured.",
    )
    # A group of its own: `--help` listed it under "languages".
    run.add_argument_group("model").add_argument(
        "--model",
        type=model_name,
        default=MODEL,
        metavar="NAME",
        help="the live-translate model both directions open (default: "
        "%(default)s). For trying a successor: every threshold and timing "
        "in this program was measured on the default, and the cost estimate "
        "assumes its rates. `doctor --model NAME` checks first that your "
        "key can use it.",
    )

    out = run.add_argument_group("output")
    out.add_argument("--out", type=Path, default=Path("transcripts"))
    out.add_argument(
        "--record-in",
        dest="record_in",
        action="store_true",
        help="save what the other side says to <session>.in.wav, beside the "
        "transcript: the audio the incoming direction is given, every remote "
        "voice in one stream, for the whole call. Not your microphone and "
        "not the translation. About 115 MB an hour, kept until you delete "
        "it, and nothing uploads it. It holds other people's voices: "
        "whether they have to be told is yours to know.",
    )
    out.add_argument(
        "--label-speakers",
        dest="label_speakers",
        action="store_true",
        help="once the call is over, say who spoke in <session>.original.md: "
        "Speaker 1, Speaker 2, told apart by voice. Records the call as "
        "--record-in does, and sends that recording, their voices, to "
        "Google; it is deleted from there as soon as the answer is back. "
        "About 30 cents an hour of call. The labels can be wrong: two people "
        "may share a number. `sidetap-live label` does the same for a call "
        "already recorded.",
    )
    # default=None, not LAG_CAP_S, so run.py can tell "unset" from a value
    # and the constant stays the single source of the default. The help text
    # derives from it for the same reason.
    out.add_argument(
        "--lag-cap",
        type=lag_cap,
        default=None,
        metavar="SECONDS",
        help="seconds of un-spoken translation to allow before dropping the "
        f"oldest (default {LAG_CAP_S:g}). Raising it means hearing more while "
        "falling further behind; it does not stop the backlog growing.",
    )
    # Same None-means-unset trick as --lag-cap, so types.py stays the single
    # source of the default and the help text derives from it.
    out.add_argument(
        "--target-latency",
        type=target_latency,
        default=None,
        metavar="SECONDS",
        help="queue depth above which the model's keep-alive padding is "
        f"discarded (default {TARGET_LATENCY_S:g}). Queue depth is the delay "
        "you hear: the model never closes its audio channel, so inflow runs "
        "over realtime and without this the delay climbs until --lag-cap "
        "starts cutting speech. Lower it for a shorter delay, raise it if "
        "pauses between sentences sound clipped.",
    )
    out.add_argument(
        "--probe-audio",
        action="store_true",
        help="record the per-frame energy of every output chunk to "
        "<session>.audio-probe.jsonl, beside the model's own signal for when "
        "it is speaking. Diagnostic: the lab measurement of the keep-alive "
        "stream did not hold on a real call, so the drain's threshold needs "
        "measuring against one. Energies and timings only, no audio or text.",
    )
    out.add_argument(
        "--duck-level",
        type=duck_level,
        default=0.0,
        metavar="0.0-1.0",
        help="how loud the remote party's original stays while the "
             "translation speaks: 0.0 replaces it (default), 0.2 holds it "
             "under the way an interpreting booth does",
    )
    out.add_argument(
        "--echo-out",
        dest="echo_out",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="when you already speak their language, still send synthesised "
             "audio. On by default: your real mic is never linked to the "
             "messenger, so silence means they hear nothing at all",
    )
    out.add_argument(
        "--idle-suspend",
        dest="idle_suspend",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=f"close the session after {int(IDLE_SUSPEND_S)}s of silence, or "
             f"after {int(SUPPRESSED_SUSPEND_S)}s of mute or of a bypass that "
             "holds it, and reopen when it is wanted again. On by default - "
             "leaving it off bills continuously for a session nobody is "
             "listening to, which is about $2.21 an hour per direction",
    )
    out.add_argument(
        "--translate-in-bypass",
        dest="translate_in_bypass",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="go on translating what they say while bypass is on, as text in "
             "the pane and the transcript; you hear the original. On by "
             "default. It is billed like any open session, about $0.04 a "
             f"minute until they have been silent for {int(IDLE_SUSPEND_S)}s. "
             "--no-translate-in-bypass "
             f"closes the incoming session {int(SUPPRESSED_SUSPEND_S)}s into "
             "a bypass and reopens it on release, unless --no-idle-suspend "
             "is given, which closes nothing",
    )
    out.add_argument("--no-tui", action="store_true", help="plain console logging")
    out.add_argument("-v", "--verbose", action="store_true")
    return parser


# Where the log goes when --out is unwritable; normally a session's log lands
# beside its own transcript. One name, because two meant every test patching
# LOG_PATH was patching something nothing read.
LOG_PATH = Path.home() / ".local/state/sidetap_live/sidetap_live.log"


def session_name() -> str:
    """The stem shared by a session's .log, .jsonl and .md.

    One name so a run's files sort together and a log line can be matched
    to the utterance it explains. Sub-second, so runs cannot collide.
    """
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def _log_startup_failure(exc: BaseException) -> None:
    """Put the reason in the log file as well, with its traceback.

    _configure_logging creates that file, so anything raising before the first
    line is logged left a zero-byte log and the explanation on a terminal the
    next run clears - four of the thirteen runs on 2026-10-12.

    Handed to the file handlers directly rather than logged: --no-tui also has
    a stderr handler and the caller already prints one clean line there, so
    the durable copy exists in both modes without the failure being read twice.
    """
    record = log.makeRecord(
        log.name,
        logging.ERROR,
        __file__,
        0,
        "startup failed: %s",
        (exc,),
        (type(exc), exc, exc.__traceback__),
    )
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.FileHandler):
            handler.handle(record)


def _configure_logging(args, level: int) -> tuple[Path | None, str | None]:
    """stderr, unless Textual is about to take the terminal away.

    Textual paints over the whole screen, so under the TUI stderr would
    destroy every log line, including the one explaining why a direction died.

    A `run` also writes a log file next to its transcript, named after the
    same session. Returns that path and the session name.
    """
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    # -v raises this package's verbosity only, so third-party debug chatter
    # does not bury our lines. Third-party warnings still come through.
    root.setLevel(logging.WARNING)
    logging.getLogger("sidetap_live").setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    if args.cmd != "run":
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        root.addHandler(stream)
        return None, None

    # Without the TUI, stderr is the live copy and the file the durable one.
    if getattr(args, "no_tui", False):
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        root.addHandler(stream)

    session = session_name()
    for candidate in (Path(args.out) / f"{session}.log", LOG_PATH):
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            handler = logging.FileHandler(candidate, encoding="utf-8")
        except OSError:
            continue
        handler.setFormatter(fmt)
        root.addHandler(handler)
        return candidate, session

    if not root.handlers:
        # Never leave a run with nowhere to report a failure.
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(fmt)
        root.addHandler(stream)
    return None, session


def lag_cap(value: str) -> float:
    """Seconds of un-spoken translation to tolerate. Must be positive.

    At 0 or below Playout would trim on every submit and the user would hear
    almost nothing.
    """
    seconds = float(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("--lag-cap must be greater than 0")
    return seconds


def target_latency(value: str) -> float:
    """Queue depth to drain padding down to. Must be positive.

    At or below 0 the drain would run on an empty queue forever; the useful
    ceiling is --lag-cap, which main() checks against this.
    """
    seconds = float(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("--target-latency must be greater than 0")
    return seconds


def model_name(value: str) -> str:
    """A model id as the API takes it, e.g. gemini-4-live-translate.

    Only emptiness is refused here. Whether the name exists, and whether
    this key may use it, is the server's to say - `doctor --model` asks it -
    but an empty one is known to be wrong now, and on `run` the server's
    refusal arrives after the call has been rerouted.

    A leading `models/` is dropped. The API's own listings print the id that
    way and the SDK takes either form, but the name is also COMPARED with the
    default - to decide whether to name --model as a suspect - and written
    into the transcript header, where one model must not go by two names.
    """
    name = value.strip().removeprefix("models/").strip()
    if not name:
        raise argparse.ArgumentTypeError("--model must not be empty")
    return name


def context_file(value: str) -> str:
    """The TEXT of the file --context names, not its path.

    Read here, as an argparse type, so a mistyped path is a usage error on
    the spot: before logging is configured, before the graph is touched and
    before a session is billed. Starting the call without the glossary the
    user asked for would look exactly like the glossary not working.

    `utf-8-sig`, because an editor that saves "UTF-8 with BOM" would
    otherwise put U+FEFF at the head of every setup message: strip() does
    not count it as whitespace. A NUL is refused as not-text because that is
    what ASCII saved as UTF-16 looks like, and it decodes without an error.
    """
    try:
        text = Path(value).read_text(encoding="utf-8-sig").strip()
    except UnicodeDecodeError:
        raise argparse.ArgumentTypeError(f"{value} is not UTF-8 text") from None
    except OSError as exc:
        raise argparse.ArgumentTypeError(f"cannot read {value}: {exc.strerror}") from None
    if "\x00" in text:
        raise argparse.ArgumentTypeError(f"{value} is not UTF-8 text")
    if not text:
        raise argparse.ArgumentTypeError(f"{value} is empty")
    return text


def duck_level(value: str) -> float:
    """0.0 replaces the original entirely; 0.2 is interpreter-booth mode.

    Above 1.0 wpctl would AMPLIFY the original over the translation.
    """
    level = float(value)
    if not 0.0 <= level <= 1.0:
        raise argparse.ArgumentTypeError("--duck-level must be between 0.0 and 1.0")
    return level


def describe_graph(graph: PwGraph) -> str:
    """Human-readable graph summary. Run this while your call is live."""
    lines: list[str] = ["", "=== OUTPUT DEVICES (sinks) ==="]
    for node in graph.by_class(SINK):
        default = " [default]" if node.name == graph.default_sink else ""
        lines.append(f"  serial={node.serial:<6} {node.label}{default}")
        lines.append(f"      node.name = {node.name}")

    lines += ["", "=== INPUT DEVICES (sources / microphones) ==="]
    for node in graph.by_class(SOURCE):
        if node.name.endswith(".monitor"):
            continue
        default = " [default]" if node.name == graph.default_source else ""
        lines.append(f"  serial={node.serial:<6} {node.label}{default}")
        lines.append(f"      node.name = {node.name}")

    lines += ["", "=== APPLICATIONS CURRENTLY PLAYING AUDIO ==="]
    streams = graph.by_class(PLAYBACK_STREAM)
    if not streams:
        lines.append("  (none - start your Zoom/Viber call, then run this again)")
    for node in streams:
        lines.append(
            f"  serial={node.serial:<6} {node.app_name or '?'}"
            f"  binary={node.app_binary or '?'}  pid={node.pid}"
        )
        lines.append(f"      --app '{node.app_binary or node.app_name}'")
    lines.append("")
    return "\n".join(lines)


def _doctor(args, graph: GraphSource, launcher, linker, clock) -> int:
    from .doctor import (
        check_activity,
        check_api_key,
        check_linking,
        check_live_session,
        check_pipewire_version,
        check_tools,
        check_virtmic,
        install_virtmic_config,
        render_report,
    )
    from .routing import Router

    if args.install:
        if install_virtmic_config():
            print(
                "Wrote the virtual-mic config. Apply it with:\n"
                "  systemctl --user restart pipewire pipewire-pulse\n"
            )
        else:
            print("Virtual-mic config already exists; left untouched.\n")

    if args.repair:
        from .adapters import PwLoopbackFactory

        repaired = Router(
            graph=graph,
            linker=linker,
            unlinker=linker,
            loopbacks=PwLoopbackFactory(launcher),
        ).repair()
        print("Repaired the audio graph.\n" if repaired else "Nothing to repair.\n")

    checks = [check_pipewire_version(), *check_tools()]
    checks.append(check_virtmic(graph.snapshot()))
    checks.append(check_linking())
    api_key_check = check_api_key()
    checks.append(api_key_check)
    checks.append(check_activity())
    # Gated on the key check too, or os.environ[...] below raises KeyError
    # instead of printing the report.
    if not args.no_api_check and api_key_check.ok:
        from google import genai

        from .live import build_factory

        # The languages the user named, in order, de-duplicated; else "en".
        languages = tuple(
            dict.fromkeys(
                lang for lang in (args.their_lang, args.my_lang) if lang
            )
        ) or ("en",)
        # A refused session logs its death with a traceback, which a call
        # needs and a report does not: the check's own line carries the
        # server's words, and forty lines of websockets internals above it
        # bury them. -v keeps the traceback.
        session_log = logging.getLogger("sidetap_live.live")
        previous = session_log.level
        if not args.verbose:
            session_log.setLevel(logging.CRITICAL)
        try:
            checks.append(
                check_live_session(
                    build_factory(
                        genai.Client(api_key=os.environ["GEMINI_API_KEY"]),
                        model=args.model,
                        instruction=args.context,
                    ),
                    languages=languages,
                    with_context=args.context is not None,
                    model=args.model,
                )
            )
        finally:
            session_log.setLevel(previous)

    print(render_report(checks))
    return 0 if all(c.ok for c in checks) else 1


def _label(args, transcriber, clock) -> int:
    from .run import describe_labels, raise_on_signals
    from .speakers import label_session, session_stem

    raise_on_signals()
    if transcriber is None:
        from .transcribe import build

        transcriber = build(clock)
    print(describe_labels(label_session(session_stem(args.session), transcriber, say=print)))
    return 0


def main(
    argv: list[str] | None = None,
    *,
    graph: GraphSource | None = None,
    launcher: ProcessLauncher | None = None,
    linker: Linker | None = None,
    clock: Clock | None = None,
    sessions=None,
    transcriber=None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Cross-flag, so it cannot live in either type= validator. Below the
    # target the drain never fires - _trim_locked keeps the queue under it -
    # and discarded padding is counted as dropped_s instead, which the TUI
    # and README both present as translated audio permanently lost.
    cap = getattr(args, "lag_cap", None)
    target = getattr(args, "target_latency", None)
    if cap is not None or target is not None:
        effective_cap = cap if cap is not None else LAG_CAP_S
        effective_target = target if target is not None else TARGET_LATENCY_S
        if effective_cap <= effective_target:
            parser.error(
                f"--lag-cap ({effective_cap:g}) must be greater than "
                f"--target-latency ({effective_target:g}); otherwise the cap "
                "fires first and reports discarded padding as lost audio"
            )

    # Cross-flag too. --model, --context and the languages reach nothing
    # but the live session, so skipping it printed "All checks passed." about
    # a model that was never opened, a file that was never sent and a
    # language code nobody asked the server about.
    if args.cmd == "doctor" and args.no_api_check:
        untested = [
            flag
            for flag, given in (
                ("--model", args.model != MODEL),
                ("--context", args.context is not None),
                ("--their-lang", args.their_lang is not None),
                ("--my-lang", args.my_lang is not None),
            )
            if given
        ]
        if untested:
            # Named twice, and never "one or the other": with two flags
            # given that read as a choice between THEM.
            named = (
                untested[0]
                if len(untested) == 1
                else f"{', '.join(untested[:-1])} and {untested[-1]}"
            )
            parser.error(
                f"--no-api-check skips the live session, the only check that "
                f"tests {named}; drop --no-api-check, or drop {named}"
            )

    level = logging.DEBUG if getattr(args, "verbose", False) else logging.INFO
    log_path, session = _configure_logging(args, level)

    graph = graph or PwDumpGraphSource()
    launcher = launcher or SubprocessLauncher()
    linker = linker or PwLinkLinker()
    clock = clock or SystemClock()

    try:
        if args.cmd == "devices":
            print(describe_graph(graph.snapshot()))
            return 0
        if args.cmd == "doctor":
            return _doctor(args, graph, launcher, linker, clock)
        if args.cmd == "label":
            return _label(args, transcriber, clock)
        from .run import run_session

        if log_path is not None:
            print(f"Log: {log_path}")
        return run_session(
            args,
            graph=graph,
            launcher=launcher,
            linker=linker,
            clock=clock,
            session=session,
            sessions=sessions,
            transcriber=transcriber,
        )
    except KeyboardInterrupt:
        # Ctrl-C before run_session installs the handler, e.g. during a
        # doctor check, or while labelling: the file is as it was.
        return 130
    except json.JSONDecodeError as exc:
        # Not a RuntimeError, so the clause below would miss it.
        _log_startup_failure(exc)
        print(
            f"Could not parse pw-dump output ({exc}). Is PipeWire running? "
            "Check with: pw-dump | head",
            file=sys.stderr,
        )
        return 1
    except (CaptureError, MissingToolError, RuntimeError) as exc:
        _log_startup_failure(exc)
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        # Everything else the outside world throws (auth, a dead pw-dump, a
        # full disk) gets one clean line; -v re-raises for a traceback.
        _log_startup_failure(exc)
        if getattr(args, "verbose", False):
            raise
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
