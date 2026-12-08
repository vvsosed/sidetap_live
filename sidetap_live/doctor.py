"""Check the environment before a call, not during one.

A missing API key or a session that will not open should fail at setup, not
mid-conversation.
"""

from __future__ import annotations

import queue
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .adapters import MIN_PW_VERSION, installed_pw_version
from .graph import PwGraph
from .live import MODEL
from .routing import VIRTMIC_CONFIG, VIRTMIC_CONFIG_PATH, VIRTMIC_SINK, VIRTMIC_SOURCE
from .types import BLOCK_BYTES, BLOCK_MS, AudioOut, Closed

# How long the live probe waits for a session's first audio. A fresh session
# emits nothing for about 3 s, so this is that with room for a slow network,
# and short enough that a session which will never speak is not billed long.
PROBE_WAIT_S = 10.0

# pw-cli is unused at runtime but check_pipewire_version() needs it; listing
# it reports a missing pw-cli as such, not as an ancient PipeWire.
REQUIRED_TOOLS = (
    "pw-dump",
    "pw-record",
    "pw-link",
    "pw-cat",
    "pw-loopback",
    "pw-cli",
    "wpctl",
)


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    # A check that passed but degraded something. Distinct from ok=False so
    # that a missing speech detector does not read as a broken install.
    warn: bool = False


def check_tools() -> list[Check]:
    checks = []
    for tool in REQUIRED_TOOLS:
        path = shutil.which(tool)
        checks.append(Check(tool, path is not None, path or "not found"))
    return checks


def check_pipewire_version() -> Check:
    version = installed_pw_version()
    rendered = ".".join(str(p) for p in version)
    minimum = ".".join(str(p) for p in MIN_PW_VERSION)
    if version == (0, 0, 0):
        # The sentinel for "pw-cli missing or failed", not a real version.
        return Check(
            "pipewire",
            False,
            "could not read the version - is pw-cli installed and is PipeWire "
            "running for this user?",
        )
    return Check(
        "pipewire",
        version >= MIN_PW_VERSION,
        rendered if version >= MIN_PW_VERSION else f"{rendered}, need >= {minimum}",
    )


def check_virtmic(graph: PwGraph, config_path: Path = VIRTMIC_CONFIG_PATH) -> Check:
    """Are both halves of the virtual mic present in the live graph?

    The config file is consulted to tell "not installed" from "installed but
    not loaded", which need different actions.
    """
    sink = graph.node_by_name(VIRTMIC_SINK)
    source = graph.node_by_name(VIRTMIC_SOURCE)
    if sink is not None and source is not None:
        return Check("virtual mic", True, f"{VIRTMIC_SINK} + {VIRTMIC_SOURCE}")

    missing = [
        name
        for name, node in ((VIRTMIC_SINK, sink), (VIRTMIC_SOURCE, source))
        if node is None
    ]
    if config_path.exists():
        return Check(
            "virtual mic",
            False,
            "config is written but not loaded yet - run: "
            "systemctl --user restart pipewire pipewire-pulse",
        )
    return Check(
        "virtual mic",
        False,
        f"missing {', '.join(missing)} - run `sidetap-live doctor --install` then "
        "`systemctl --user restart pipewire pipewire-pulse`",
    )


def check_linking() -> Check:
    """Does pw-link actually reach a running PipeWire session?

    check_tools() only proves the binary is on PATH. A pw-link that cannot
    reach a session leaves the IN direction silently deaf at runtime.
    `pw-link -l` needs a live session, so it is a cheap functional probe.
    """
    try:
        result = subprocess.run(
            [shutil.which("pw-link") or "pw-link", "-l"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Check("linking", False, f"pw-link unusable: {type(exc).__name__}: {exc}")
    if result.returncode != 0:
        return Check(
            "linking",
            False,
            f"pw-link -l failed ({(result.stderr or '').strip()}) - is PipeWire "
            "running for this user? Without it the remote direction stays deaf.",
        )
    return Check("linking", True, "pw-link reaches the session")


def check_api_key(env: dict[str, str] | None = None) -> Check:
    """Is there a key at all?

    This project uses GEMINI_API_KEY and nothing else. It has no GCP
    credentials, no ADC and no --project: gemini-3.5-live-translate-preview
    is Developer API only. Never print any part of the value.
    """
    import os

    environ = os.environ if env is None else env
    if not environ.get("GEMINI_API_KEY"):
        return Check(
            "api key",
            False,
            "GEMINI_API_KEY is not set. Get one at aistudio.google.com/apikey",
        )
    return Check("api key", True, "GEMINI_API_KEY is set")


def check_activity(detector=None) -> Check:
    """Can we detect speech?

    Not fatal, since nothing is gated: without a detector sessions open at
    once and idle-suspend never fires.
    """
    if detector is None:
        from .activity import webrtc_detector

        detector = webrtc_detector()
    if detector is None:
        return Check(
            "speech activity",
            True,
            "webrtcvad unavailable - every session rotation will be forced "
            "and idle-suspend is disabled. Run: uv sync",
            warn=True,
        )
    return Check("speech activity", True, "webrtcvad available")


def _why_no_audio(session, wait_s: float) -> tuple[str, bool] | None:
    """Feed `session` silence until it answers with audio. None means it did.

    Otherwise the reason, and whether the server REFUSED the session, which
    is a `Closed`. A session that stays open and silent was not refused, and
    the two point at different things.

    Audio is the proof, and nothing less is. The model streams output for as
    long as a session is healthy, translating or not, so a session that has
    sent a chunk has had its whole setup message accepted. A resumption
    handle is bookkeeping and can arrive from one that never speaks.

    Silence goes in while waiting because that is the condition the
    continuous stream was measured under (docs/experiments/03-session-limits.md).
    """
    verdict: queue.Queue = queue.Queue()

    def watch() -> None:
        for event in session.events():
            if isinstance(event, AudioOut):
                verdict.put(None)
                return
            if isinstance(event, Closed):
                verdict.put((event.reason or "closed without a reason", True))
                return
        verdict.put(("ended without sending audio", False))

    threading.Thread(target=watch, daemon=True, name="doctor-probe").start()
    silence = bytes(BLOCK_BYTES)
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        session.send(silence)
        try:
            return verdict.get(timeout=BLOCK_MS / 1000)
        except queue.Empty:
            continue
    return (f"connected, but no audio came back within {wait_s:g} s", False)


def _english_first(languages: tuple[str, ...]) -> tuple[str, ...]:
    """`languages` with an English one in front, adding "en" if none is named."""
    for index, language in enumerate(languages):
        if language.lower().replace("_", "-").split("-")[0] == "en":
            return (language, *languages[:index], *languages[index + 1 :])
    return ("en", *languages)


def check_live_session(
    factory,
    languages: tuple[str, ...] = ("en",),
    *,
    wait_s: float = PROBE_WAIT_S,
    with_context: bool = False,
    model: str | None = None,
) -> Check:
    """Open one real session per language and wait for it to answer.

    `factory` is any SessionFactory; production passes
    `live.build_factory(genai.Client(api_key=...))`. The user's languages are
    probed because they are the part most likely to be wrong.

    Opening is not the test. `open()` returns before it has connected, so no
    server-side refusal can raise out of it: a bad key, a rejected language or
    a rejected --context arrives later, as a Closed. This used to open and
    close at once, and reported success against the real API with an invalid
    key while the log said `1007 ... API key not valid`.

    `with_context` only words the report: the factory already carries the
    instruction. It is the second user-supplied thing in the setup message,
    so a refusal says to rule it out.

    `model` words the report too: the factory already opens it. A pass
    names it, because two models get probed in one sitting. A failure on one
    that is not the default says to rule the model out: a model still rolling
    out is refused per key, in words that need not say so.

    It also orders the probes. Another model is asked for English FIRST, and
    for "en" if no English was named, because English is the one language a
    live-translate model can be assumed to take. Probed in the order given, a
    first language that model refuses read as "this key cannot use that
    model". With English first, a refusal there is about the key, the model
    or the network, and any refusal after it is about the language.

    Neither hint is given once the setup message is known to be good: after
    an earlier language answered, or after this session did and only its
    close failed. Every session carries the same model and instruction, so
    one that spoke has had both accepted. And only a refusal is called one:
    a session that opened and stayed silent says nothing about the key.
    """
    another_model = model is not None and model != MODEL
    if another_model:
        languages = _english_first(languages)
    answered = False
    for language in languages:
        try:
            session = factory.open(language, echo=False)
        except Exception as exc:
            return Check(
                "live session", False, f"{language}: {type(exc).__name__}: {exc}"
            )
        problem, refused, spoke = None, False, False
        try:
            verdict = _why_no_audio(session, wait_s)
            if verdict is None:
                spoke = True
            else:
                problem, refused = verdict
        finally:
            # Refused or not, an open session is one being billed.
            try:
                session.close()
            except Exception as exc:
                problem = problem or f"opened but failed to close: {exc}"
        if problem is not None:
            accepted = answered or spoke
            if with_context and not accepted:
                problem += (
                    " (sent with --context; if this passes without it, the "
                    "context file is what the server refuses)"
                )
            if another_model and not accepted:
                problem += f" (opened on --model {model}; run this again without --model. " + (
                    # A dead network and a model this key lacks are both a
                    # Closed. Only the rerun tells them apart.
                    "If that passes, this key cannot use that model; if it "
                    "fails the same way, the model is not the cause)"
                    if refused
                    else "If that passes, the model is what fails, not the key)"
                )
            return Check("live session", False, f"{language}: {problem}")
        answered = True
    return Check(
        "live session",
        True,
        (f"{model} answered" if model else "a live-translate session answered")
        + " with audio for "
        + ", ".join(languages)
        + (", with the --context instruction" if with_context else ""),
    )


def install_virtmic_config(path: Path = VIRTMIC_CONFIG_PATH) -> bool:
    """Write the config if absent. Returns True if it wrote one.

    Never clobbers: the user may have tuned it.
    """
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(VIRTMIC_CONFIG, encoding="utf-8")
    return True


def render_report(checks: list[Check]) -> str:
    if not checks:
        return "  No checks ran."
    width = max((len(c.name) for c in checks), default=0)
    lines = []
    for check in checks:
        status = "FAIL" if not check.ok else ("WARN" if check.warn else "OK  ")
        lines.append(f"  {status}  {check.name:<{width}}  {check.detail}")
    if all(c.ok and not c.warn for c in checks):
        lines.append("")
        lines.append("  All checks passed.")
    return "\n".join(lines)
