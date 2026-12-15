"""The one module that sends a recording to Gemini. No network: the client
is a fake with the library's own types in its answers."""

import io
import logging

import pytest
from google.genai import errors, types

from sidetap_live.ports import TranscriptionError
from sidetap_live.transcribe import MODEL, GeminiTranscriber


def answer(*turns, finish="STOP", tokens=(33_489, 3_803)):
    return types.GenerateContentResponse(
        candidates=[types.Candidate(
            finish_reason=finish,
            content=types.Content(parts=[
                types.Part(text=text, audio_transcription=types.Transcription(
                    text=text, speaker_label=speaker))
                for speaker, text in turns
            ]),
        )],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=tokens[0], candidates_token_count=tokens[1]),
    )


def refusal(code, text="no"):
    """The library's own error, as a server's refusal raises it."""
    return errors.ClientError(code, {"error": {"code": code, "message": text, "status": text}})


class FakeClient:
    """files and models in one, recording every call."""

    def __init__(self, response=None, states=("ACTIVE",), delete_fails=False):
        self.response, self.states, self.delete_fails = response, list(states), delete_fails
        self.calls = []
        self.files = self.models = self

    def _file(self):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return types.File(name=self.name, uri="https://x", mime_type="audio/wav", state=state)

    def upload(self, *, file, config):
        self.calls.append(("upload", file, config))
        self.name = config.name
        self.uploaded = file.read() if isinstance(file, io.IOBase) else None
        return self._file()

    def get(self, *, name):
        self.calls.append(("get", name))
        return self._file()

    def generate_content(self, *, model, contents, config):
        self.calls.append(("generate", model, contents, config))
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response

    def delete(self, *, name):
        self.calls.append(("delete", name))
        if self.delete_fails:
            raise RuntimeError("gone")

    def did(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def wav(tmp_path):
    path = tmp_path / "20260102-030405-000006.in.wav"
    path.write_bytes(b"RIFFvoices")
    return path


def test_each_turn_comes_back_with_its_speaker_and_the_price(wav, fake_clock):
    client = FakeClient(answer(("spk:0", "Hello."), ("spk:1", "Hi.")))
    got = GeminiTranscriber(client, fake_clock).transcribe(wav)
    assert [(t.speaker, t.text) for t in got.turns] == [("spk:0", "Hello."), ("spk:1", "Hi.")]
    # 33,489 tokens at $2.00 and 3,803 at $12.00 a million: the first real call.
    assert got.usd == pytest.approx(0.1126, abs=1e-4)


def test_it_asks_for_speakers_and_not_for_word_times(wav, fake_clock):
    """Asked for both, the model labelled worse: where the two answers
    differed the voices backed the one without times."""
    client = FakeClient(answer(("spk:0", "Hello.")))
    GeminiTranscriber(client, fake_clock).transcribe(wav)
    _, model, _, config = next(c for c in client.calls if c[0] == "generate")
    assert model == MODEL == "gemini-3.5-transcribe"
    assert config.audio_transcription_config.diarization is True
    assert not config.audio_transcription_config.word_timestamp


def test_the_upload_carries_no_name_of_ours(wav, fake_clock):
    """Given a path, the library sends the file's own name in a header, and
    ours is the date and time of the meeting."""
    client = FakeClient(answer(("spk:0", "Hello.")))
    GeminiTranscriber(client, fake_clock).transcribe(wav)
    _, file, config = client.calls[0]
    assert isinstance(file, io.IOBase)
    assert client.uploaded == b"RIFFvoices"
    assert "2026" not in (config.display_name or "")


@pytest.mark.parametrize("response", [
    answer(("spk:0", "Hello.")), RuntimeError("503"), KeyboardInterrupt(),
])
def test_the_upload_is_deleted_whatever_happens(wav, fake_clock, response):
    client = FakeClient(response)
    try:
        GeminiTranscriber(client, fake_clock).transcribe(wav)
    except (TranscriptionError, KeyboardInterrupt):
        pass
    assert client.did()[-1] == "delete"


def test_an_upload_that_cannot_be_deleted_is_said_and_the_answer_kept(wav, fake_clock, caplog):
    client = FakeClient(answer(("spk:0", "Hello.")), delete_fails=True)
    with caplog.at_level(logging.WARNING):
        got = GeminiTranscriber(client, fake_clock).transcribe(wav)
    assert len(got.turns) == 1
    assert "could not be deleted" in caplog.text


def test_it_waits_until_the_upload_can_be_used(wav, fake_clock):
    client = FakeClient(answer(("spk:0", "Hi.")), states=("PROCESSING", "PROCESSING", "ACTIVE"))
    GeminiTranscriber(client, fake_clock).transcribe(wav)
    assert client.did() == ["upload", "get", "get", "generate", "delete"]


def test_it_does_not_wait_for_ever(wav, fake_clock):
    client = FakeClient(answer(("spk:0", "Hi.")), states=("PROCESSING",))
    with pytest.raises(TranscriptionError, match="not ready"):
        GeminiTranscriber(client, fake_clock).transcribe(wav)
    assert "generate" not in client.did() and client.did()[-1] == "delete"
    assert fake_clock.now < 120, "the user is at a terminal, waiting"


def test_a_refused_upload_is_not_paid_for(wav, fake_clock):
    client = FakeClient(answer(("spk:0", "Hi.")), states=("FAILED",))
    with pytest.raises(TranscriptionError):
        GeminiTranscriber(client, fake_clock).transcribe(wav)
    assert "generate" not in client.did()


def test_an_answer_cut_short_is_not_passed_off_as_the_whole_call(wav, fake_clock):
    client = FakeClient(answer(("spk:0", "Hello."), finish="MAX_TOKENS"))
    with pytest.raises(TranscriptionError, match="MAX_TOKENS"):
        GeminiTranscriber(client, fake_clock).transcribe(wav)


def test_an_empty_answer_is_a_failure_with_a_reason(wav, fake_clock):
    client = FakeClient(types.GenerateContentResponse(candidates=[]))
    with pytest.raises(TranscriptionError, match="no answer"):
        GeminiTranscriber(client, fake_clock).transcribe(wav)


def test_a_failure_says_what_the_server_said(wav, fake_clock):
    client = FakeClient(refusal(429, "exceeded its monthly spending cap"))
    with pytest.raises(TranscriptionError, match="monthly spending cap"):
        GeminiTranscriber(client, fake_clock).transcribe(wav)


def test_an_answer_the_library_cannot_read_does_not_print_the_call(wav, fake_clock):
    """The library's own error quotes the field it did not expect, value and
    all, and here the values are what people said."""
    with pytest.raises(Exception) as unreadable:
        types.Transcription.model_validate({"text": "a", "newField": "a private remark"})
    assert "a private remark" in str(unreadable.value)
    with pytest.raises(TranscriptionError) as told:
        GeminiTranscriber(FakeClient(unreadable.value), fake_clock).transcribe(wav)
    assert "a private remark" not in str(told.value)
    assert told.value.__cause__ is None


def test_no_key_is_said_and_not_a_traceback(fake_clock, monkeypatch):
    from sidetap_live.transcribe import build

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(TranscriptionError, match="GEMINI_API_KEY"):
        build(fake_clock)


def test_ctrl_c_while_deleting_still_says_what_was_left_behind(wav, fake_clock):
    client = FakeClient(answer(("spk:0", "Hello.")))

    def interrupted(*, name):
        raise KeyboardInterrupt

    client.delete = interrupted
    told = []
    with pytest.raises(KeyboardInterrupt):
        GeminiTranscriber(client, fake_clock, told.append).transcribe(wav)
    assert len(told) == 1 and "could not be deleted" in told[0] and client.name in told[0]


# ---------- an upload that broke off ----------


class _BrokenUpload(FakeClient):
    """The server has the file; the client never hears so."""

    def __init__(self, error, *deletes):
        super().__init__(answer(("spk:0", "Hello.")))
        self.error, self.deletes = error, list(deletes)

    def upload(self, *, file, config):
        super().upload(file=file, config=config)
        raise self.error

    def delete(self, *, name):
        self.calls.append(("delete", name))
        outcome = self.deletes.pop(0) if self.deletes else None
        if outcome:
            raise outcome


@pytest.mark.parametrize("error", [KeyboardInterrupt(), TimeoutError("read timed out")])
def test_an_upload_that_broke_off_is_deleted_by_the_name_it_was_given(wav, fake_clock, error):
    """Its name is chosen here and not by the server, whose answer may never
    arrive."""
    client, told = _BrokenUpload(error), []
    with pytest.raises((KeyboardInterrupt, TranscriptionError)):
        GeminiTranscriber(client, fake_clock, told.append).transcribe(wav)
    assert client.did() == ["upload", "delete"]
    assert client.calls[-1][1] == client.name
    assert client.name.startswith("files/") and "2026" not in client.name[:14]
    assert told == []


def test_an_upload_that_never_arrived_is_not_reported_as_left_behind(wav, fake_clock):
    """403 is what the server says about a file it does not have, measured
    2026-12-15. It is asked twice: the last piece may still be settling."""
    client, told = _BrokenUpload(TimeoutError(), refusal(403), refusal(403)), []
    with pytest.raises(TranscriptionError):
        GeminiTranscriber(client, fake_clock, told.append).transcribe(wav)
    assert client.did() == ["upload", "delete", "delete"]
    assert told == []


def test_an_upload_that_settled_late_is_deleted_at_the_second_try(wav, fake_clock):
    client, told = _BrokenUpload(TimeoutError(), refusal(403), None), []
    with pytest.raises(TranscriptionError):
        GeminiTranscriber(client, fake_clock, told.append).transcribe(wav)
    assert client.did() == ["upload", "delete", "delete"] and told == []


def test_an_upload_that_may_have_been_left_is_said(wav, fake_clock):
    client, told = _BrokenUpload(TimeoutError(), OSError("no network")), []
    with pytest.raises(TranscriptionError):
        GeminiTranscriber(client, fake_clock, told.append).transcribe(wav)
    assert len(told) == 1 and client.name in told[0]


def test_every_upload_has_its_own_name(wav, fake_clock):
    names = set()
    for _ in range(3):
        client = FakeClient(answer(("spk:0", "Hi.")))
        GeminiTranscriber(client, fake_clock).transcribe(wav)
        names.add(client.name)
    assert len(names) == 3


@pytest.mark.parametrize("error", [
    errors.UnknownApiResponseError("Failed to parse. Raw response: a private remark"),
    ValueError("a private remark"),
])
def test_an_error_that_may_quote_the_call_is_told_by_its_kind_only(wav, fake_clock, error):
    """The library puts the whole body into the message when it is not JSON.
    What is printed here is also in the log a user sends with a problem."""
    with pytest.raises(TranscriptionError) as told:
        GeminiTranscriber(FakeClient(error), fake_clock).transcribe(wav)
    assert "private" not in str(told.value)
    assert type(error).__name__ in str(told.value)
    assert told.value.__cause__ is None


def test_a_refused_delete_after_a_good_upload_is_said(wav, fake_clock):
    """The file is known to be there, so 403 cannot mean that it is not."""
    client, told = FakeClient(answer(("spk:0", "Hi."))), []

    def refuse(*, name):
        raise refusal(403)

    client.delete = refuse
    assert GeminiTranscriber(client, fake_clock, told.append).transcribe(wav).turns
    assert len(told) == 1 and client.name in told[0]
