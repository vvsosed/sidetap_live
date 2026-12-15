"""Build a session, run it, and give the audio graph back."""

from __future__ import annotations

import logging
import signal
import threading
import time

from .activity import OverlapWatch, SpeechActivity, webrtc_detector
from .adapters import PwCatSink, PwLoopbackFactory, WpctlVolumeControl
from .callwav import CallWav
from .capture import CaptureConfig, CaptureError, PipeWireCapture
from .cost import Rates
from .interpreter import DirectionInterpreter, InterpreterConfig
from .live import MODEL, build_factory
from .metrics import Health, Metrics
from .micgate import GatedMic, MicGate
from .playout import DuckControl, Playout, earcon
from .ports import LinkResult
from .preroll import PreRoll
from .routing import JOURNAL_PATH, VIRTMIC_SINK, Router
from .transcript import EventTranscript
from .types import (
    BLOCK_MS,
    LAG_CAP_S,
    NO_AUDIO_S,
    TARGET_LATENCY_S,
    TTS_RATE,
    Direction,
)

log = logging.getLogger(__name__)

SHUTDOWN_JOIN_S = 3.0


class _EitherEvent:
    """Set when either flag is. A pump takes one, and stopping has two sources.

    The whole session can stop (Ctrl-C, or both directions dead) or one
    direction alone can (`_on_direction_fatal`). Handed only `stop`, the fatal
    report latched once and the reconnects went on for the rest of the call;
    handed only `direction_stop`, Ctrl-C would not stop the pump.
    """

    def __init__(self, *events: threading.Event):
        self._events = events

    def is_set(self) -> bool:
        return any(event.is_set() for event in self._events)


class Session:
    def __init__(
        self,
        args,
        graph,
        launcher,
        linker,
        clock,
        sessions=None,
        volume=None,
        journal_path=None,
        session_name=None,
    ):
        self._args = args
        self._graph = graph
        self._launcher = launcher
        self._linker = linker
        self._clock = clock
        # The one port that reaches the network. Built lazily in setup(), so
        # constructing a Session in a test needs no API key.
        self._sessions = sessions
        # Injectable, because WpctlVolumeControl shells out to the real wpctl.
        self._volume = volume or WpctlVolumeControl()
        # Overridable so tests do not write to the real home directory.
        # Production uses routing.JOURNAL_PATH, where `doctor --repair` looks.
        self._journal_path = journal_path if journal_path is not None else JOURNAL_PATH
        # Shared with the log file so a run's three artifacts sort together.
        self._session_name = session_name

        self.metrics = Metrics()
        # Session-wide: set by Ctrl-C, or once every direction has died.
        self.stop = threading.Event()
        # Per-direction: reserved for a fatal error that should not drop a
        # live call the other direction is still interpreting.
        self.direction_stop = {d: threading.Event() for d in Direction}
        self.playouts: dict[Direction, Playout] = {}
        self.sinks: dict[Direction, PwCatSink] = {}
        self.interpreters: dict[Direction, DirectionInterpreter] = {}
        self.router_restored = False
        self._threads: list[threading.Thread] = []
        self._shutdown_done = False
        # The signal handler, the TUI and run_session's finally can all reach
        # shutdown(), and the TUI can call set_bypass while shutdown is tearing
        # the same links down.
        self._lifecycle_lock = threading.RLock()
        # Two flags, because they stop meaning the same thing exactly when
        # it matters. _bypass_wanted is what the user asked for, and is all
        # that decides suppression. _bypassed is what shutdown must clean up:
        # it stays True after a release whose unlink raised, while a link may
        # remain. Read as "bypass is on", that left `m` silencing the
        # incoming direction with neither key lit.
        self._bypass_wanted = False
        self._bypassed = False
        # Whether bypass leaves the incoming session translating, for the
        # pane and the transcript. See _apply_suppression_locked.
        self._translate_in_bypass = getattr(args, "translate_in_bypass", True)
        # Tracked here, not read off the OUT playout, because bypass
        # suppresses the same playout and the two must not be confused.
        self._muted_out = False
        self._real_mic_links: list[tuple[int, int]] = []
        # None until setup() creates them. setup() can fail before any exist,
        # and shutdown() must survive that rather than bury the original
        # error under an AttributeError.
        self.router = None
        self.transcript = None
        self.capture = None
        # Same reason, and here rather than only in setup(): otherwise a
        # failure before that line shows shutdown()'s AttributeError instead.
        self._probe = None
        # --mic-gate. Both None without the flag, and then nothing stands
        # between a capture queue and its pump.
        self.mic_gate: MicGate | None = None
        self._gated_mic: GatedMic | None = None
        # --record-in. None without the flag, and then no audio is kept.
        self.recording: CallWav | None = None

    def setup(self) -> None:
        args = self._args

        # BEFORE the router touches anything: engage() is the first
        # irreversible act, and a fatal check should leave nothing to undo.
        snapshot = self._graph.snapshot()
        virtmic = snapshot.node_by_name(VIRTMIC_SINK)
        if virtmic is None:
            # No fallback: pw-cat with no --target plays to the default sink,
            # so the remote party would silently hear nothing.
            raise CaptureError(
                f"{VIRTMIC_SINK} does not exist, so the translation sent to "
                "the other party has nowhere to go. Run: sidetap-live doctor "
                "--install, then systemctl --user restart pipewire "
                "pipewire-pulse"
            )

        # Also checked before engage(). The value is never logged, echoed or
        # stored beyond the client.
        api_key = None
        if self._sessions is None:
            import os

            api_key = os.environ.get("GEMINI_API_KEY")
            if not api_key:
                raise CaptureError(
                    "GEMINI_API_KEY is not set. Run: sidetap-live doctor"
                )

        self.router = Router(
            graph=self._graph,
            linker=self._linker,
            unlinker=self._linker,
            loopbacks=PwLoopbackFactory(self._launcher),
            journal_path=self._journal_path,
        )
        self.router.repair()
        self.router.engage(app_pattern=args.app)

        # The TEXT of --context, already read and validated by the CLI.
        # getattr, because a caller that builds args by hand has no such
        # attribute. One instruction for both directions: names and jargon
        # are true of the call, not of who is speaking.
        context = getattr(args, "context", None)
        if context:
            log.info(
                "translation context: %d characters, sent to both directions", len(context)
            )

        # The model both directions open, on every open: a rotation's
        # replacement and a reconnect are built by the same factory. getattr
        # for the same reason as `context`. Logged whether or not it is the
        # default, so a call's log always says what produced it.
        model = getattr(args, "model", None) or MODEL
        log.info("model: %s", model)

        self.transcript = EventTranscript(
            args.out, session=self._session_name, context=context, model=model
        )
        # Shared by both interpreters: one estimate for the whole call.
        self.rates = Rates()

        if self._sessions is None:
            from google import genai

            self._sessions = build_factory(
                genai.Client(api_key=api_key), model=model, instruction=context
            )

        # One detector per track: webrtcvad adapts to the noise floor, and a
        # room microphone and processed call audio have very different ones.
        self.activity = {
            d: SpeechActivity(webrtc_detector(), self._clock) for d in Direction
        }
        self.overlap = OverlapWatch(self.activity, self._clock)

        # Where each direction's audio is PLAYED. OUT must never be None:
        # pw-cat would play to your own speakers instead.
        default_sink = snapshot.node_by_name(snapshot.default_sink or "")
        sink_targets = {
            Direction.IN: default_sink.serial if default_sink else None,
            Direction.OUT: virtmic.serial,
        }
        if getattr(args, "probe_audio", False):
            from .probe import AudioProbe

            self._probe = AudioProbe(
                self.transcript.jsonl_path.with_suffix(".audio-probe.jsonl")
            )

        # getattr, as with `context`. Built before the playouts, because
        # the incoming one has to tell it what it plays.
        if getattr(args, "mic_gate", False):
            self.mic_gate = MicGate(self._clock)
            log.info(
                "mic gate: on - the outgoing direction hears silence while "
                "the call or its translation is audible, so nothing you say "
                "then reaches the other party"
            )

        # Which language each direction translates INTO: what reaches your
        # ears is in your language, what reaches theirs is in theirs.
        lang_targets = {
            Direction.IN: args.my_lang,
            Direction.OUT: args.their_lang,
        }
        # One time origin for both directions, so the interleaved transcript
        # lines up.
        session_t0 = self._clock.monotonic()

        for direction in Direction:
            sink = PwCatSink(
                self._launcher, target=sink_targets[direction], rate=TTS_RATE
            )
            self.sinks[direction] = sink
            # Only IN ducks: the virtual mic carries no original to duck.
            duck = (
                DuckControl(
                    self._volume,
                    object_id=lambda: self.router.duck_id,
                    level=args.duck_level,
                )
                if direction is Direction.IN
                else None
            )
            # args.lag_cap is None when --lag-cap is unset; Playout needs a
            # number.
            lag_cap = args.lag_cap if args.lag_cap is not None else LAG_CAP_S
            target_latency = getattr(args, "target_latency", None)
            if target_latency is None:
                target_latency = TARGET_LATENCY_S
            playout = Playout(
                direction,
                sink,
                duck=duck,
                lag_cap_s=lag_cap,
                target_latency_s=target_latency,
                clock=self._clock.monotonic,
                # Only IN plays to the loudspeakers. OUT's playout goes to
                # the virtual microphone: held by that, the user could never
                # finish a sentence.
                on_speech=(
                    self.mic_gate.note_translation
                    if self.mic_gate is not None and direction is Direction.IN
                    else None
                ),
            )
            self.playouts[direction] = playout

            self.interpreters[direction] = DirectionInterpreter(
                InterpreterConfig(
                    direction=direction,
                    target_lang=lang_targets[direction],
                    # See InterpreterConfig.echo.
                    echo=args.echo_out if direction is Direction.OUT else False,
                    idle_suspend=args.idle_suspend,
                ),
                sessions=self._sessions,
                playout=playout,
                activity=self.activity[direction],
                metrics=self.metrics,
                clock=self._clock,
                rates=self.rates,
                preroll=PreRoll(),
                on_event=self.transcript.write,
                on_fatal=self._on_direction_fatal,
                session_t0=session_t0,
                probe=self._probe,
            )

        self.capture = PipeWireCapture(
            CaptureConfig(
                mic=args.mic,
                # Unused: `--app` is required, so the REMOTE track always
                # uses the app tap.
                remote=None,
                app=args.app,
                latency=args.latency,
            ),
            graph=self._graph,
            launcher=self._launcher,
            linker=self._linker,
            clock=self._clock,
        )

        # getattr, as with `context`. Made here and not in start(): a file
        # that cannot be created is a reason not to start, said on screen,
        # where a meeting recorded to nowhere is found out when it is over.
        # After the capture, whose clock its blocks are stamped on: that
        # clock starts later than the transcript's, and the difference is
        # what puts a second of the file on the same second of the
        # transcript.
        labelling = getattr(args, "label_speakers", False)
        if getattr(args, "record_in", False) or labelling:
            self.recording = CallWav(
                self.transcript.jsonl_path.with_suffix(".in.wav"),
                offset_s=self.capture.t0 - session_t0,
            )
            log.info(
                "recording: what the other side says is being saved to %s. "
                "It holds their voices, and %s.",
                self.recording.path,
                "it is sent to Google to label the speakers once the call "
                "is over" if labelling else "nothing uploads it",
            )

    def start(self) -> None:
        if self.mic_gate is not None:
            # On the capture thread, before the block is queued: the gate
            # must go on hearing the call if IN's pump has stopped, which is
            # when the original plays raw from the loudspeakers.
            gate, origin = self.mic_gate, self.capture.t0
            self.capture.observe(
                Direction.IN.track,
                lambda chunk: gate.note_original(chunk.pcm, origin + chunk.t_start),
            )
        if self.recording is not None:
            # At the capture for the gate's reason and one more: a pump that
            # falls behind drops blocks from its queue, and the recording
            # must not have those holes.
            self.capture.observe(Direction.IN.track, self.recording.note)
            self.recording.start()
        self.capture.start()
        # A stream that restarts mid-call must be routed through the duck.
        self._spawn(self.router.run, (self.stop,), "routing-watch")
        self._spawn(self._poll_capture_health, (self.stop,), "capture-health")

        for direction, interpreter in self.interpreters.items():
            self._spawn(
                interpreter.pump,
                (
                    self._chunks_for(direction),
                    _EitherEvent(self.stop, self.direction_stop[direction]),
                ),
                f"pump-{direction.value}",
            )
            self._spawn(
                self.playouts[direction].run,
                (self.stop,),
                f"playout-{direction.value}",
            )

    def _chunks_for(self, direction: Direction):
        """What this direction's pump reads: its capture queue, or for OUT
        under --mic-gate the microphone as the gate lets it be heard, one
        block late and silent while IN is audible.
        """
        chunks = self.capture.queues[direction.track]
        if self.mic_gate is None or direction is Direction.IN:
            return chunks
        self._gated_mic = GatedMic(
            chunks,
            self.mic_gate,
            origin=self.capture.t0,
            on_block=self.metrics.set_mic_held,
        )
        return self._gated_mic

    def _on_direction_fatal(self, direction: Direction, exc: BaseException) -> None:
        """One direction died of a configuration error.

        Mark it failed and keep the call up: a dead IN leaves the remote
        party audible, because the duck only closes during speech, and a dead
        OUT trips the dead-air alarm. Stop only when BOTH are gone.
        """
        self.metrics.set_health(direction, session=Health.FAILED)
        # Set here, so the `all(...)` check below sees every dead direction.
        self.direction_stop[direction].set()
        # The reason, then one hint - not a diagnosis: a rejected language
        # code was the only way here when this was written, and a quota or
        # spending cap reaches it too, where the server's own text names the
        # cause and carries the URL that clears it. setup() CROSSES the
        # languages - IN translates into --my-lang - and the hint had it the
        # other way round, sending the user to inspect the flag that was fine.
        # --context is the second user-supplied thing in the setup message and
        # goes to BOTH directions, so it is named whenever one was given: a
        # bare `1007 invalid argument` does not say which of the two it means.
        # --model is the third, and the only one a key can simply not
        # have: named only when it is not the default every call so far ran on.
        suspects = "--%s-lang" % ("my" if direction is Direction.IN else "their")
        model = getattr(self._args, "model", None)
        if model and model != MODEL:
            suspects += (
                f" and --model (`doctor --model {model}` tests it; both "
                "directions dying at once points at it)"
            )
        if getattr(self._args, "context", None):
            suspects += (
                " and the --context file (`doctor --context FILE` tests it; "
                "both directions dying at once points at the file)"
            )
        log.error(
            "%s direction is dead: %s. The call continues one-way; Ctrl-C, "
            "then act on that message - check %s if it does not name a cause.",
            direction.value,
            exc,
            suspects,
        )
        if all(event.is_set() for event in self.direction_stop.values()):
            log.error("both directions are dead; stopping")
            self.stop.set()

    def _poll_capture_health(self, stop: threading.Event) -> None:
        """Two capture failures, both invisible from anywhere else.

        Drops: DroppingQueue only logs, so a lost stretch reads as nobody
        talking. No audio at all: an unlinked capture node delivers zero
        bytes rather than silence, every pane stays green, and only the
        arrival counter failing to advance shows it.
        """
        seen = {d: (0, self._clock.monotonic()) for d in Direction}
        while not stop.is_set():
            now = self._clock.monotonic()
            for direction in Direction:
                track_queue = self.capture.queues.get(direction.track)
                if track_queue is None:
                    continue
                self.metrics.set_capture_dropped(direction, track_queue.dropped)

                count, since = seen[direction]
                if track_queue.accepted != count:
                    seen[direction] = (track_queue.accepted, now)
                    self.metrics.set_no_audio(direction, False)
                elif self._armed(direction) and now - since > NO_AUDIO_S:
                    self.metrics.set_no_audio(direction, True)
            # Here, not per block: neither direction's pump sees both tracks.
            self.metrics.set_overlap_pct(self.overlap.sample())
            stop.wait(1.0)

    def _armed(self, direction: Direction) -> bool:
        """Should silence on this track count as a fault yet?

        The microphone always captures, so OUT going quiet is a fault. IN
        counts only once a stream is routed; before that the app is simply
        not playing yet.
        """
        return direction is Direction.OUT or self.router.has_routed

    def _spawn(self, target, args, name) -> None:
        thread = threading.Thread(target=target, args=args, name=name, daemon=True)
        thread.start()
        self._threads.append(thread)

    def set_bypass(self, value: bool) -> None:
        """Three things at once, or it does not work.

        Un-duck, link the real microphone through, and suppress playout on
        both directions so translated speech does not talk over the raw
        conversation. The incoming interpreter keeps running, for the pane
        and the transcript; the outgoing one is closed after
        SUPPRESSED_SUSPEND_S. See _apply_suppression_locked.
        """
        with self._lifecycle_lock:
            # At INFO, beside routing and rotation. Both hotkeys rewire the
            # audio path and empty the playout queues, so a log without them
            # cannot explain a backlog: on the 2026-10-08 call 311 of 325
            # lag-cap drops fell inside one 81 s window that nothing recorded.
            log.info("bypass %s", "engaged" if value else "released")
            self._set_bypass_locked(value)

    def _set_bypass_locked(self, value: bool) -> None:
        self._bypass_wanted = value
        self._apply_suppression_locked()
        if value:
            # Directly, not via tick(): a playout whose sink died may never
            # tick again, and bypass must still open the duck.
            for playout in self.playouts.values():
                if playout.duck is not None:
                    playout.duck.open()
        self.metrics.set_bypassed(value)
        # Set BEFORE linking: _link_real_mic can raise partway, and shutdown
        # must still unlink what landed. Nothing journals these links. Too
        # early costs an empty cleanup pass; too late leaks the raw mic.
        if value:
            self._bypassed = True
        try:
            self._link_real_mic(value)
        finally:
            if not value and not self._real_mic_links:
                self._bypassed = False

    def set_mute_out(self, value: bool) -> None:
        """Stop sending your translated voice, without leaving the call.

        The interpreters keep running; only the OUT playout is suppressed.
        Pressed while bypassed, this changes what you come back to, not what
        bypass is doing now.
        """
        with self._lifecycle_lock:
            # Flag and metric written together, so the lit key and the next
            # keypress agree.
            log.info("mute out %s", "engaged" if value else "released")
            self._muted_out = value
            self.metrics.set_muted_out(value)
            self._apply_suppression_locked()

    def _apply_suppression_locked(self) -> None:
        """OUT is suppressed if EITHER control says so; IN only by bypass.

        From _bypass_wanted, never _bypassed: see where the two are set.
        Acts only on a change: set_suppressed() flushes, cutting the
        utterance in progress short.

        Suppressing a playout and closing its session are two decisions, and
        for IN under bypass only the first is taken. Bypass means hear the
        original; the translation is still read, in the pane and afterwards
        in the transcript. Told that nobody was listening, IN was closed
        SUPPRESSED_SUSPEND_S into every bypass and not reopened until
        release, whoever spoke: reported as a fault on 2026-10-15, and worked
        around on 2026-12-08 by editing the constant for the call. So IN's
        interpreter is told nothing when bypass engages. It runs as it does
        with no bypass at all, idle suspend and wake on speech included, and
        is billed for it: about 3.7 cents a minute for as long as it is open,
        pauses included, which is until IDLE_SUSPEND_S of silence. Without
        webrtcvad there is no idle suspend, so nothing closes it at all.
        --no-translate-in-bypass closes it as before.

        On release it IS told, that it is wanted again. For a session that
        kept running that changes nothing worth having. For one that
        idle-suspended during the bypass it opens at once, so the silent
        start is spent while the user waits for the next sentence and not on
        top of it; the first build left it to wake on their next word.

        `text_only` is for the pane: the audio is being discarded and nothing
        is going to close the session for it. That is IN under bypass, and
        any direction at all under --no-idle-suspend.
        """
        idle_suspend = getattr(self._args, "idle_suspend", True)
        for direction, want in (
            (Direction.IN, self._bypass_wanted),
            (Direction.OUT, self._bypass_wanted or self._muted_out),
        ):
            playout = self.playouts[direction]
            if playout.suppressed == want:
                continue
            playout.set_suppressed(want)
            kept = direction is Direction.IN and self._translate_in_bypass
            self.metrics.set_text_only(direction, want and (kept or not idle_suspend))
            if kept:
                interpreter = self.interpreters.get(direction)
                if not want and interpreter is not None:
                    interpreter.set_output_wanted(True)
                continue
            # Suppression alone throws the audio away after paying for it:
            # the session stays open and the model keeps translating. A
            # ~30 min mute on 2026-10-09 bought 2,129 s of OUT audio nobody
            # heard. See set_output_wanted and SUPPRESSED_SUSPEND_S.
            interpreter = self.interpreters.get(direction)
            if interpreter is not None:
                interpreter.set_output_wanted(not want)

    def _link_real_mic(self, connected: bool) -> None:
        """Wire the user's real microphone straight into the virtual mic.

        Unlinking replays what was actually linked rather than recomputing
        it, because the default source can change mid-call. A leaked link
        outlives the process, and the journal does not record it.
        """
        if not connected:
            for out_id, in_id in self._real_mic_links:
                self._linker.unlink(out_id, in_id)
            self._real_mic_links.clear()
            return
        if self._real_mic_links:
            return
        snapshot = self._graph.snapshot()
        virtmic = snapshot.node_by_name(VIRTMIC_SINK)
        mic = snapshot.node_by_name(snapshot.default_source or "")
        if virtmic is None or mic is None:
            log.warning(
                "bypass could not find the default microphone, so the other "
                "party will hear nothing from you until you toggle it back"
            )
            return
        outputs = snapshot.ports_of(mic.id, "out")
        inputs = snapshot.ports_of(virtmic.id, "in")
        failed = False
        for index, out_port in enumerate(outputs):
            if not inputs:
                break
            # Same index-pairing limit as routing: mono and stereo only.
            in_port = inputs[min(index, len(inputs) - 1)]
            pair = (out_port.id, in_port.id)
            # Recorded BEFORE the attempt and withdrawn only on a definite
            # failure: unlinking a pair never linked is harmless, but missing
            # a live one leaves the raw mic wired in for good.
            self._real_mic_links.append(pair)
            # Checked, because with playout suppressed a failed link means
            # the remote party hears silence.
            if self._linker.link(*pair) is LinkResult.FAILED:
                self._real_mic_links.remove(pair)
                failed = True
        if failed:
            log.error(
                "bypass could not connect your microphone to the virtual mic, "
                "so the other party is hearing silence. Toggle bypass off to "
                "restore the interpretation, or check `pw-link -l`."
            )

    def alarm_dead_air(self) -> None:
        """Straight to the sink, bypassing the queue.

        An alarm queued behind the backlog it warns about would arrive late.
        """
        self.sinks[Direction.IN].write(earcon())

    def _join_workers(self) -> None:
        """ONE shared deadline, not one per thread, so `router.restore()`,
        which gives the user their call audio back, is not delayed."""
        deadline = time.monotonic() + SHUTDOWN_JOIN_S
        for thread in self._threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        still_running = [t.name for t in self._threads if t.is_alive()]
        if still_running:
            log.warning(
                "threads still running at shutdown: %s - restoring the graph "
                "anyway", ", ".join(still_running)
            )

    def shutdown(self) -> None:
        with self._lifecycle_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        self.stop.set()
        for event in self.direction_stop.values():
            event.set()
        with self._lifecycle_lock:
            if self._bypassed or self._real_mic_links:
                # Do not leave the real microphone wired into the virtual
                # mic, which outlives the process. _real_mic_links is checked
                # too, since a failed set_bypass can leave links behind.
                try:
                    self._link_real_mic(False)
                except Exception:
                    log.exception(
                        "could not unlink the real microphone from the virtual "
                        "mic; run: pw-link -l and remove it by hand"
                    )
        try:
            if self.capture is not None:
                self.capture.stop.set()
                self.capture.shutdown()
            self._join_workers()
        except Exception:
            # Whatever went wrong, the graph still has to go back.
            log.exception("error during shutdown; restoring the graph anyway")
        finally:
            if self.router is not None:
                # None only if setup() failed before mutating anything.
                try:
                    self.router.restore()
                    self.router_restored = True
                except Exception:
                    log.exception(
                        "could not restore the audio graph. Run: sidetap-live "
                        "doctor --repair"
                    )
            # Directly, not via the playout threads: they exist only after
            # start(), and an orphaned pw-cat survives this process.
            for sink in self.sinks.values():
                try:
                    sink.close()
                except Exception:
                    log.debug("could not close a playback sink", exc_info=True)
            if self.transcript is not None:
                # Wrapped so a full disk does not make a clean exit look like
                # a crash.
                try:
                    self.transcript.close()
                except Exception:
                    log.exception("could not write the transcript markdown")
            if self._probe is not None:
                # Buffered, so without this the last 200 chunks of the call -
                # including everything after the queue went deep - never land.
                try:
                    self._probe.close()
                except Exception:
                    log.exception("could not write the audio probe")
            if self.recording is not None:
                # After the capture has stopped, so nothing more is coming,
                # and after the graph is back: it waits for the disk, though
                # never for long. Wrapped like the transcript.
                try:
                    self.recording.close()
                except Exception:
                    log.exception("could not finish the recording")
            if self._gated_mic is not None:
                # The only record of how much of the user's side the gate
                # withheld: under the TUI nobody saw `mic held` come and go.
                log.info(
                    "mic gate: silenced %.1f s of %.1f s of microphone",
                    self._gated_mic.held_blocks * BLOCK_MS / 1000,
                    self._gated_mic.blocks * BLOCK_MS / 1000,
                )


def run_session(args, *, graph, launcher, linker, clock, sessions=None,
                session=None, transcriber=None) -> int:
    session_obj = Session(
        args, graph, launcher, linker, clock, sessions, session_name=session,
    )

    def handle_signal(*_):
        session_obj.stop.set()

    # Installed BEFORE setup(), which mutates the graph and takes time.
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        session_obj.setup()
    except BaseException:
        # setup() is not atomic: a failure after engage() would leave the
        # call routed into the duck with the process gone.
        session_obj.shutdown()
        raise

    # start() is guarded too: it runs after engage() and can fail, e.g.
    # capture.start() timing out waiting for a capture node.
    try:
        session_obj.start()

        if args.no_tui:
            _run_headless(session_obj)
        else:
            from .tui import run_tui

            run_tui(session_obj)
    finally:
        session_obj.shutdown()

    print(exit_summary(session_obj))
    if getattr(args, "label_speakers", False) and session_obj.recording is not None:
        label_speakers(session_obj, transcriber, clock)
    return 0


def label_speakers(session_obj: Session, transcriber, clock) -> None:
    """The step after the call, behind --label-speakers.

    Everything is saved and the graph is given back before it starts, so
    nothing it does can cost more than the labels: it reports and returns.
    """
    from .speakers import label_session, session_stem

    def tell(message: str) -> None:
        # Both: under the TUI the log is a file nobody is watching, and the
        # terminal is gone by the time anyone asks what happened.
        log.info("speakers: %s", message)
        print(f"Speaker labels: {message}")

    recording = session_obj.recording.path
    # During the call the handler only sets a flag for the pipeline to read.
    # The pipeline is gone, and an upload can crawl.
    raise_on_signals()
    print()
    try:
        if transcriber is None:
            from .transcribe import build

            transcriber = build(clock, tell)
        done = label_session(
            session_stem(recording), transcriber,
            say=lambda what: tell(f"{what} (Ctrl-C to skip)"),
        )
    except (Exception, KeyboardInterrupt) as exc:
        why = "skipped" if isinstance(exc, KeyboardInterrupt) else f"not added: {exc}"
        tell(f"{why}. The transcript is as the live model wrote it. To try again:")
        print(f"  sidetap-live label {recording}")
        return
    tell(describe_labels(done))


def raise_on_signals() -> None:
    """Ctrl-C, kill and a closed terminal all raise KeyboardInterrupt.

    Dying of one outright would skip the `finally` that takes the recording
    off Google's server. One that is being ignored stays so: that is nohup.
    """
    for kind in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(kind) is not signal.SIG_IGN:
            signal.signal(kind, signal.default_int_handler)


def describe_labels(done) -> str:
    voices = f"{done.speakers} voice{'s' if done.speakers != 1 else ''} told apart"
    if done.parts > 1:
        voices = f"up to {voices} in each of {done.parts} parts"
    short = ""
    if done.unlabelled:
        short = (
            ". There are no labels for part of the call: the live model's text "
            "is there instead, and the file says where"
        )
    return f"{voices}, about ${done.usd:.2f}, in {done.path}{short}"


def exit_summary(session_obj: Session) -> str:
    """What is printed once the call is over: the files it left."""
    saved = [
        session_obj.transcript.jsonl_path,
        session_obj.transcript.md_path,
        session_obj.transcript.original_path,
        session_obj.transcript.translated_path,
    ]
    recording = session_obj.recording
    if recording is not None:
        saved.append(recording.path)
    # Named only when it exists, but named: a diagnostic the user cannot find
    # is a diagnostic they will not send.
    if session_obj._probe is not None:
        saved.append(session_obj.transcript.jsonl_path.with_suffix(".audio-probe.jsonl"))
    log_path = session_obj.transcript.jsonl_path.with_suffix(".log")
    if log_path.exists():
        saved.append(log_path)
    lines = ["", "Saved:", *(f"  {path}" for path in saved)]
    if recording is not None and recording.problem:
        # Here and not only in the log: under the TUI the log is a file
        # nobody was watching, and this is the screen the user is left with.
        lines += ["", f"The recording is incomplete: {recording.problem}."]
    return "\n".join(lines)


def _run_headless(session: Session) -> None:
    alarmed = False
    # Latched per direction so a standing condition is reported once rather
    # than twice a second for the rest of the call.
    deaf: dict[Direction, bool] = {d: False for d in Direction}
    refused: dict[Direction, bool] = {d: False for d in Direction}
    thin: dict[Direction, bool] = {d: False for d in Direction}
    stuck: dict[Direction, bool] = {d: False for d in Direction}
    unducked: dict[Direction, bool] = {d: False for d in Direction}
    while not session.stop.is_set():
        session.stop.wait(0.5)
        snapshot = session.metrics.snapshot()
        out = snapshot.directions[Direction.OUT]
        if out.dead_air and not alarmed:
            log.error("DEAD AIR: you are speaking and nothing is reaching the call")
            session.alarm_dead_air()
            alarmed = True
        elif not out.dead_air:
            alarmed = False

        # The headless counterpart of the TUI's red line in the pane: the
        # reason is the only actionable thing a 1011 carries, and it reached
        # the log solely as an INFO `session closed (died: ...)` line.
        for direction, state in snapshot.directions.items():
            if state.session_error and not refused[direction]:
                log.error(
                    "the %s direction cannot keep a session: %s",
                    direction.value,
                    state.session_error,
                )
            refused[direction] = bool(state.session_error)

        # The headless counterpart of the TUI's OUTPUT STALLING. The one
        # condition with no other symptom: the session is up, health is OK,
        # and a fraction of a continuous stream is arriving.
        for direction, state in snapshot.directions.items():
            if state.starved and not thin[direction]:
                log.error(
                    "the %s direction's output is arriving at %.2fx realtime; "
                    "the model's stream is continuous, so that session is "
                    "probably half-dead rather than quiet",
                    direction.value,
                    state.output_ratio or 0.0,
                )
            thin[direction] = state.starved

        # The headless counterpart of the TUI's SINK STALLED: the model is
        # delivering and the playout thread is stuck in write(), so that
        # direction is silent and the log otherwise says nothing for 30 s.
        for direction, state in snapshot.directions.items():
            if state.sink_stalled and not stuck[direction]:
                log.error(
                    "SINK STALLED: the %s playout thread is stuck writing to "
                    "pw-cat - it is alive but nothing is draining it, so that "
                    "direction is silent; check `pw-link -l` for the pw-cat "
                    "stream",
                    direction.value,
                )
            stuck[direction] = state.sink_stalled

        # The headless counterpart of the TUI's DUCK FAILING.
        for direction, state in snapshot.directions.items():
            if state.duck_failing and not unducked[direction]:
                log.error(
                    "DUCK FAILING: wpctl cannot set the duck's volume on the "
                    "%s direction, so the original plays at full volume under "
                    "the translation",
                    direction.value,
                )
            unducked[direction] = state.duck_failing

        # The headless counterpart of the TUI's NO AUDIO ARRIVING.
        for direction, state in snapshot.directions.items():
            if state.no_audio and not deaf[direction]:
                log.error(
                    "NO AUDIO reaching the %s direction - its capture node is "
                    "delivering nothing; check `wpctl status` and the app is "
                    "still streaming",
                    direction.value,
                )
            deaf[direction] = state.no_audio
