"""Live pipeline state: worker threads write, the UI reads.

The dependency runs one way - the TUI polls snapshot() and the pipeline never
calls into it - so --no-tui and the headless tests share one code path.
"""

from __future__ import annotations

import threading
from copy import deepcopy
from dataclasses import dataclass
from enum import Enum

from .types import Direction, SessionState

# Characters of live transcription kept per stream for the dashboard. The
# model emits no turn boundary, only fragments of a few words, so the pane
# shows a rolling tail; the transcript keeps the full record.
LIVE_TEXT_CHARS = 240


class Health(Enum):
    OK = "ok"
    RETRYING = "retrying"
    FAILED = "failed"


@dataclass
class DirectionState:
    # The two transcription streams, shown side by side, never paired: they
    # drift relative to each other by design.
    source: str = ""
    target: str = ""

    # The headline number: translated audio queued but not yet played.
    backlog_s: float = 0.0
    # Speech onset to the first output chunk of that stretch.
    offset_s: float = 0.0

    # Seconds of translated audio the lag cap threw away.
    dropped_s: float = 0.0
    # Seconds of the model's keep-alive padding discarded to hold the latency
    # target. Not a loss, unlike dropped_s: it carries no speech, and it is
    # large by design (hundreds of seconds in a long call).
    squelched_s: float = 0.0
    capture_dropped: int = 0
    dead_air: bool = False
    no_audio: bool = False
    # Output audio delivered per second of wall clock, or None when there is
    # no session to measure. The model's stream is continuous, so this sits
    # near 1.0 when healthy; `starved` is it falling under STARVED_RATIO.
    output_ratio: float | None = None
    starved: bool = False
    # The playout thread is stuck inside sink.write(): pw-cat is alive but
    # nothing is draining it, so the model's audio reaches nobody. Otherwise
    # invisible until the lag cap fires at LAG_CAP_S, and bypass's flush
    # erases even that.
    sink_stalled: bool = False
    # The duck's set_volume calls: state changes, failures, and whether the
    # latest attempt failed. A duck that cannot close plays the original at
    # full volume under every translation.
    duck_transitions: int = 0
    duck_failures: int = 0
    duck_failing: bool = False

    session_state: SessionState = SessionState.SUSPENDED
    # The session runs and its audio is discarded on purpose: bypass, on the
    # incoming direction. The pane has to say so, or `running` with no sound
    # beside a lit key reads as a fault.
    text_only: bool = False
    rotations: int = 0
    forced_rotations: int = 0
    replayed_s: float = 0.0

    session: Health = Health.OK
    # The server's own last words, verbatim; "" when healthy. A 1011 names its
    # cause and sometimes the URL that clears it, and under the TUI the log is
    # a file nobody watches - the pane is where it gets read mid-call.
    session_error: str = ""


@dataclass
class Snapshot:
    directions: dict[Direction, DirectionState]
    cost_usd: float = 0.0
    bypassed: bool = False
    # Separate from bypass, though both suppress OUT playout: mute pressed
    # while bypassed changes what you come back to, so the TUI must know which
    # the user asked for.
    muted_out: bool = False
    # --mic-gate is feeding the outgoing direction silence right now, because
    # incoming sound is audible. The pane says so: while it is true, nothing
    # the user says is going anywhere.
    mic_held: bool = False
    # Session-wide: percentage of wall clock where BOTH tracks carry speech.
    # None when it cannot be measured.
    overlap_pct: float | None = 0.0


class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self._states = {d: DirectionState() for d in Direction}
        self._cost_usd = 0.0
        self._bypassed = False
        self._muted_out = False
        self._mic_held = False
        self._overlap_pct = 0.0

    def append_text(self, direction: Direction, *, source: str | None = None,
                    target: str | None = None) -> None:
        """Add a transcription fragment, keeping a rolling tail.

        Append, not set: each event is a few words, and fragments carry their
        own leading space, so they join with no separator.
        """
        with self._lock:
            state = self._states[direction]
            if source is not None:
                state.source = (state.source + source)[-LIVE_TEXT_CHARS:]
            if target is not None:
                state.target = (state.target + target)[-LIVE_TEXT_CHARS:]

    def set_backlog_s(self, direction: Direction, seconds: float) -> None:
        with self._lock:
            self._states[direction].backlog_s = seconds

    def set_dropped_s(self, direction: Direction, seconds: float) -> None:
        """Seconds of translated audio the lag cap threw away, cumulative.

        Distinct from `capture_dropped`: this overflows when the model
        outpaces realtime, that one when nothing drains the capture queue.
        """
        with self._lock:
            self._states[direction].dropped_s = seconds

    def set_squelched_s(self, direction: Direction, seconds: float) -> None:
        """Keep-alive padding discarded to hold latency, cumulative.

        Not a quality loss, unlike `dropped_s`: it is the keep-alive surplus
        (see TARGET_LATENCY_S), disposed of before it becomes delay.
        """
        with self._lock:
            self._states[direction].squelched_s = seconds

    def set_offset_s(self, direction: Direction, seconds: float) -> None:
        with self._lock:
            self._states[direction].offset_s = seconds

    def set_session_state(self, direction: Direction, state: SessionState) -> None:
        with self._lock:
            self._states[direction].session_state = state

    def set_text_only(self, direction: Direction, value: bool) -> None:
        with self._lock:
            self._states[direction].text_only = value

    def set_output_ratio(self, direction: Direction, ratio: float | None) -> None:
        """How much output audio arrived per second of wall clock.

        None while there is nothing to measure - no session, or one still
        warming up - because a stale figure reads as a live one.
        """
        with self._lock:
            self._states[direction].output_ratio = ratio

    def set_starved(self, direction: Direction, value: bool) -> None:
        """The model's continuous stream is arriving thin: a half-dead
        session, distinct from a quiet one."""
        with self._lock:
            self._states[direction].starved = value

    def set_sink_stalled(self, direction: Direction, value: bool) -> None:
        """The playout thread is stuck writing to a sink nothing drains."""
        with self._lock:
            self._states[direction].sink_stalled = value

    def set_duck(
        self, direction: Direction, *, transitions: int, failures: int, failing: bool
    ) -> None:
        with self._lock:
            state = self._states[direction]
            state.duck_transitions = transitions
            state.duck_failures = failures
            state.duck_failing = failing

    def set_session_error(self, direction: Direction, text: str) -> None:
        """Why this direction's session will not stay up. "" once one does.

        Set from the failure paths, cleared only once a session outlives
        SESSION_PROBATION_S: an open dropped half a second later must not
        blank it.
        """
        with self._lock:
            self._states[direction].session_error = text

    def add_rotation(self, direction: Direction, *, forced: bool,
                     replayed_s: float) -> None:
        """One session handed over to its replacement.

        `forced` means the switch did not wait for a gap in the outgoing
        output. `replayed_s` is pre-roll pushed into the new session.
        """
        with self._lock:
            state = self._states[direction]
            state.rotations += 1
            if forced:
                state.forced_rotations += 1
            state.replayed_s += replayed_s

    def set_dead_air(self, direction: Direction, value: bool) -> None:
        with self._lock:
            self._states[direction].dead_air = value

    def set_no_audio(self, direction: Direction, value: bool) -> None:
        """No audio at all is reaching this direction's capture queue.

        Separate from dead_air, which is speech in and nothing out. See
        NO_AUDIO_S for why nothing downstream notices.
        """
        with self._lock:
            self._states[direction].no_audio = value

    def set_capture_dropped(self, direction: Direction, count: int) -> None:
        """Blocks the CAPTURE queue discarded, as an absolute count.

        Distinct from `dropped_s` (playout side). Reported so that lost
        capture does not read as nobody talking.
        """
        with self._lock:
            self._states[direction].capture_dropped = count

    def set_health(
        self,
        direction: Direction,
        *,
        session: Health | None = None,
    ) -> None:
        with self._lock:
            state = self._states[direction]
            if session is not None:
                state.session = session

    def add_cost(self, usd: float) -> None:
        with self._lock:
            self._cost_usd += usd

    def set_muted_out(self, value: bool) -> None:
        with self._lock:
            self._muted_out = value

    def set_mic_held(self, value: bool) -> None:
        with self._lock:
            self._mic_held = value

    def set_bypassed(self, value: bool) -> None:
        with self._lock:
            self._bypassed = value

    def set_overlap_pct(self, value: float | None) -> None:
        with self._lock:
            self._overlap_pct = value

    def snapshot(self) -> Snapshot:
        """A deep copy. The UI renders from this while threads keep writing."""
        with self._lock:
            return Snapshot(
                directions=deepcopy(self._states),
                cost_usd=self._cost_usd,
                bypassed=self._bypassed,
                muted_out=self._muted_out,
                mic_held=self._mic_held,
                overlap_pct=self._overlap_pct,
            )
