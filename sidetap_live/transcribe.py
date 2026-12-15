"""One recording to Gemini's transcription model, for who said what.

The live model has no speaker labels. This one has, and takes a recording
and not a stream, so it runs once the call is over. speakers.py decides what
to send and what to make of the answer; this is only the request.

Measured on one real call, 2026-12-15, 22.3 minutes: 13 s to answer, $0.113.
Google documents neither the request nor the answer for this model: both
come from the library's own types, and from that call.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Callable
from pathlib import Path

from .ports import Clock, SpeakerTurn, TranscribedAudio, TranscriptionError

log = logging.getLogger(__name__)

MODEL = "gemini-3.5-transcribe"
# Google's price list, 2026-12-15, dollars per million tokens. Audio is
# 25 tokens a second.
INPUT_PER_MILLION = 2.00
OUTPUT_PER_MILLION = 12.00
# An upload is usable once the server has looked at it. It was at once, for
# the one file sent so far.
READY_WAIT_S = 60.0
READY_POLL_S = 1.0
# The longest one HTTP exchange may take, milliseconds. 22 minutes of audio
# took 13 s, and an upload goes in pieces.
REQUEST_TIMEOUT_MS = 300_000


def build(clock: Clock, tell: Callable[[str], None] = log.warning) -> GeminiTranscriber:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise TranscriptionError("GEMINI_API_KEY is not set")
    from google import genai
    from google.genai import types

    return GeminiTranscriber(
        genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS),
        ),
        clock,
        tell,
    )


class GeminiTranscriber:
    """The real Transcriber.

    `tell` is for the one thing that went wrong and is no reason to fail:
    an upload left on the server. It has to reach the user, and after a call
    under the TUI the log is a file.
    """

    def __init__(self, client, clock: Clock, tell: Callable[[str], None] = log.warning):
        self._client = client
        self._clock = clock
        self._tell = tell

    def transcribe(self, wav: Path) -> TranscribedAudio:
        try:
            return self._transcribe(wav)
        except TranscriptionError:
            raise
        except Exception as exc:
            import httpx
            from google.genai import errors

            if isinstance(exc, (errors.APIError, httpx.HTTPError, OSError)):
                # The server's own words, or the network's.
                raise TranscriptionError(str(exc) or type(exc).__name__) from exc
            # Anything else by its kind alone. What the library cannot read
            # it quotes - one field in a ValidationError, the whole body in
            # an UnknownApiResponseError - and that is the call, on its way
            # to a terminal and a log.
            raise TranscriptionError(
                f"the answer could not be read ({type(exc).__name__})"
            ) from None

    def _transcribe(self, wav: Path) -> TranscribedAudio:
        from google.genai import types

        # Named here and not by the server, whose answer may never arrive:
        # an upload that breaks off at its last piece can leave a file there.
        name, stored = f"files/{uuid.uuid4().hex}", False
        try:
            # An open file and not a path: given a path the library sends the
            # file's name along, and ours is the date and time of the meeting.
            with wav.open("rb") as audio:
                uploaded = self._client.files.upload(
                    file=audio,
                    config=types.UploadFileConfig(
                        name=name, mime_type="audio/wav", display_name="recording"
                    ),
                )
            stored = True
            uploaded = self._wait_until_ready(uploaded)
            response = self._client.models.generate_content(
                model=MODEL,
                contents=[uploaded],
                config=types.GenerateContentConfig(
                    # No word_timestamp. Asked for both, the model labelled
                    # worse: on the real call the two answers differed on
                    # 12% of the words, and by the voices the one without
                    # times was right for 349 words of those and wrong for 44.
                    audio_transcription_config=types.AudioTranscriptionConfig(
                        diarization=True
                    ),
                    # Nothing here calls functions; left on, the library
                    # prints advice about it under the summary.
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(
                        disable=True
                    ),
                ),
            )
        finally:
            # In a finally, so Ctrl-C takes their voices off the server too.
            self._delete(name, stored)
        return _read(response)

    def _wait_until_ready(self, uploaded):
        deadline = self._clock.monotonic() + READY_WAIT_S
        while _name(uploaded.state) == "PROCESSING":
            if self._clock.monotonic() >= deadline:
                raise TranscriptionError(
                    f"the upload was not ready after {READY_WAIT_S:g} s"
                )
            self._clock.sleep(READY_POLL_S)
            uploaded = self._client.files.get(name=uploaded.name)
        if _name(uploaded.state) == "FAILED":
            raise TranscriptionError("the server could not read the recording")
        return uploaded

    def _delete(self, name: str, stored: bool) -> None:
        for last in (False, True):
            try:
                self._client.files.delete(name=name)
                return
            except BaseException as exc:
                # What the server says of a file it does not have (403,
                # measured 2026-12-15). After an upload that broke off that
                # is the good news, once it has had a moment to settle.
                if not stored and getattr(exc, "code", None) in (403, 404):
                    if not last:
                        self._clock.sleep(READY_POLL_S)
                    continue
                # Said, and no reason to throw away an answer already paid for.
                self._tell(
                    "the uploaded recording could not be deleted from Google "
                    f"({name}): {str(exc) or type(exc).__name__}"
                )
                if not isinstance(exc, Exception):
                    raise
                return


def _name(value) -> str:
    return getattr(value, "name", None) or str(value or "")


def _read(response) -> TranscribedAudio:
    if not response.candidates:
        raise TranscriptionError(f"{MODEL} gave no answer")
    candidate = response.candidates[0]
    finish = _name(candidate.finish_reason)
    if finish not in ("", "STOP"):
        # MAX_TOKENS above all: the turns it did send look like a whole call.
        raise TranscriptionError(f"{MODEL} stopped before the end: {finish}")
    turns = []
    for part in (candidate.content.parts if candidate.content else None) or []:
        heard = part.audio_transcription
        text = (heard.text if heard else None) or part.text or ""
        turns.append(SpeakerTurn(speaker=heard.speaker_label if heard else None, text=text))
    used = response.usage_metadata
    tokens_in = (used.prompt_token_count if used else None) or 0
    tokens_out = ((used.candidates_token_count if used else None) or 0) + (
        (used.thoughts_token_count if used else None) or 0
    )
    return TranscribedAudio(
        turns=turns,
        usd=(tokens_in * INPUT_PER_MILLION + tokens_out * OUTPUT_PER_MILLION) / 1e6,
    )
