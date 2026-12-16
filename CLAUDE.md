# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`sidetap_live` is a real-time two-way voice interpreter for any call on Linux —
Zoom, Viber, Telegram, Discord, Slack huddles — built by tapping **PipeWire**
instead of integrating with each platform's API. It runs **one WebSocket per
direction** against `gemini-3.5-live-translate-preview`, a model purpose-built
for continuous speech translation: audio in, translated audio out, no
turn-taking. Routing is **full replacement** — each party hears only the
translation — so pipeline health is not a diagnostic detail, it is the only
thing standing between the conversation and silence.

The PipeWire layer was **ported** from `sidetap` (the same author's cascaded
ASR → MT → TTS interpreter): copied and adapted with its tests, not imported.
The two repositories share no runtime dependency, and **nothing here writes to
sidetap.** The port is provenance, not coupling.

The two programs are **not compared.** A head-to-head was the original goal and
was dropped on 2026-09-23; this program is evaluated on whether it is a usable
interpreter, which is answerable without a baseline.

## Repository layout — read this first

`sidetap_live/` is the application; see **Architecture** below.

`tests/` holds **766 tests that run with no audio hardware, no network and no
credentials** — every subprocess, socket and clock sits behind a `Protocol` in
`ports.py`, with a real implementation in `adapters.py` and a fake in
`tests/conftest.py`. Verify that property still holds with:

```bash
env -u GOOGLE_APPLICATION_CREDENTIALS -u GEMINI_API_KEY uv run pytest -q
```

`.github/workflows/ci.yml` runs exactly that on every pull request, with both
variables unset. That is not belt-and-braces: it is the only thing standing
between this property and a test that quietly starts reaching for real
credentials, which would pass on your machine and fail nowhere until it
mattered. CI runs `uvx ruff check .` alongside it; the ruleset in
`pyproject.toml` is deliberately narrow and says why, because a linter that
flags the design is a linter that gets switched off.

`docs/experiments/` records the ten measurements the design rests on, in
nine files: the `1007` region-subtag post-mortem is an addendum at the end of
`01-connect.md` rather than a file of its own, because it was found by a real
call failing rather than by an experiment. **Experiment 6 corrects experiments
2 and 4** — both were calibrated on sessions with nothing to translate, and
neither described a live call. **Experiment 7 corrects experiment 5's
premise** that nothing but the target language can be told to this model: a
`system_instruction` glossary is obeyed, which is what `--context` is.
**Experiment 8 is about another model**: it fed the same clips to
`gemini-4-live-translate`, which `--model` tries and nothing defaults to.
**Experiment 9 is about a third**, `gemini-3.5-transcribe`, which says who
spoke once a call is over, and is what `--label-speakers` is.
**Prefer a number from there
over a claim from memory — and prefer one taken from a real call over one
taken from a fed clip.** Six of the first eight contradicted either Google's
documentation, the original design, or an earlier experiment, and three of
those produced code that passed every offline test and failed only on a live
call.

`docs/manual-smoke.md` is the checklist for what the automated suite
structurally cannot verify: that ducking actually silences the original, that a
rotation is inaudible, that the remote party hears anything intelligible. Run
it by hand before trusting a change to `capture`, `routing`, `playout`,
`interpreter` or the duck.

`docs/superpowers/specs/` holds the design, revised several times as the
experiments landed. `docs/superpowers/plans/` holds the implementation plan and
its own execution record.

`tests/fixtures/pw_dump_real.json` is a **real `pw-dump`, scrubbed** — every
other graph fixture was hand-written from the same assumptions `graph.py` was
written from, so they cannot catch a wrong assumption; they share it. That one
can.

## Commands

**This project uses uv, not pip.** Never call `pip install` or activate `.venv`
by hand; `uv run` does both.

```bash
uv sync                          # install from uv.lock

# verify the PipeWire toolchain BEFORE debugging anything in Python
pw-cli --version                   # needs >= 0.3.60
pw-dump | head                     # graph as JSON
wpctl status                       # sinks/sources, incl. this program's nodes

uv run pytest -q                                    # 766 tests, no audio/network/creds
uvx ruff check .                                    # lint; CI runs this too
uv run sidetap-live devices                         # run this MID-CALL, not before
uv run sidetap-live doctor                          # environment checks
uv run sidetap-live doctor --their-lang ru-RU --my-lang en-US   # probe BOTH languages
uv run sidetap-live doctor --my-lang ru-RU --context FILE       # and the --context file
uv run sidetap-live doctor --model gemini-4-live-translate      # can this key use another model
uv run sidetap-live doctor --install                # write the virtual-mic config (once)
uv run sidetap-live doctor --repair                 # replay the journal after a crash
uv run sidetap-live run --app zoom --their-lang ru-RU --my-lang en-US
uv run sidetap-live label transcripts/SESSION.in.wav            # PAID; uploads the recording
```

**Credentials: `GEMINI_API_KEY` and nothing else.** This project uses no GCP
credentials — `gemini-3.5-live-translate-preview` is Gemini Developer API only,
not on Vertex. Consequences: no `--project`, no ADC, and **no region pinning**,
so the network term in the latency budget is whatever Google's edge gives us.

**Do not run `gcloud auth ...`** against this checkout. It is unnecessary here
and the machine is attached to a live GCP project that re-authenticating has
broken before.

## Architecture

### Signal flow

Both directions are the same `DirectionInterpreter`, instantiated twice.

```
=== DIRECTION "in"  (them -> you) ==============================================

 messenger  --additive pw-link-->  recorder --> DirectionInterpreter
 Stream/Output      (tap.py)      16k s16 100ms         |
      |                                      target = --my-lang
      |                                      echo    = false
      |                                                |
      |                                          24k s16 chunks
      v                                                v
 sidetap_live_duck <--[closed while SPEECH flows]-- playout --> headphones

=== DIRECTION "out" (you -> them) ==============================================

 USB mic --> recorder --> DirectionInterpreter --> playout
                         target = --their-lang        |
                         echo   = true                v
      messenger input <-- sidetap_virtmic <-- loopback <-- sidetap_tts_sink
       (your real mic is never linked here, except while bypassed)
       (--mic-gate: the recorder's blocks reach the interpreter as silence
        while direction "in" is audible)
```

**The echo asymmetry is a consequence of the duck policy, not a preference.**
On IN, `echo=False` means a remote party already speaking your language
produces no output, so the duck opens and you hear them raw — the degenerate
case handles itself. OUT has no raw path to fall through to: your real
microphone is never linked to the messenger, so silence there means the remote
party hears *nothing at all*.

### Concurrency: threads, with one asyncio island per session

`google-genai`'s Live API is asyncio-native; the ported capture and playout
code is subprocess-and-thread shaped. Rather than convert the tested
foundation, the asyncio island is confined inside `live.py`: each
`GeminiLiveSession` owns one thread running one event loop and presents the
**synchronous** `InterpreterSession` Protocol outward.

Per direction: a capture thread (`capture.py`), an interpreter pump thread, a
receive thread per live session, and a playout thread, which for IN starts one
more for the duck. Two more run session-wide: the routing watcher and the capture health poller — the latter
also samples `overlap_pct`, because that is a property of the two tracks
together and neither pump can see the other.

Textual owns the main thread and **the pipeline never calls into it** — workers
write to a lock-guarded `Metrics` snapshot that `tui.py` polls at 10 Hz. That
one-way dependency is what makes `--no-tui` and the headless suite the same
code path.

### Modules

| Module | Role | Origin |
|---|---|---|
| `types.py` | value types, constants, the session event alphabet; stdlib only | ported, trimmed |
| `ports.py` | every `Protocol` — one real impl, one fake each | ported + `InterpreterSession` |
| `graph.py` | parses `pw-dump` into a `PwGraph`; pure, never spawns | ported |
| `recorder.py` | builds `pw-record` argv, frames stdout into blocks | ported |
| `tap.py` | `AppTap` — links a matching application's ports | ported |
| `capture.py` | owns recorders, queues and capture threads | ported |
| `routing.py` | duck loopback lifecycle, re-route, journal, restore | ported |
| `adapters.py` | the real ports — every subprocess on the audio path | ported |
| `activity.py` | `SpeechActivity` observes speech; `OverlapWatch` | new |
| `micgate.py` | `MicGate` — silence for the microphone while incoming sound is audible, behind `--mic-gate` | new |
| `callwav.py` | `CallWav` — the incoming audio to `<session>.in.wav`, behind `--record-in` | new |
| `speakers.py` | who said what, after the call: cuts the recording, takes the times from the live transcript, rewrites `.original.md` | new |
| `transcribe.py` | `GeminiTranscriber` — one recording to `gemini-3.5-transcribe`; the only Gemini request that is not live | new |
| `live.py` | `GeminiLiveSession` — the only module that opens a live session | new |
| `interpreter.py` | `DirectionInterpreter` — lifecycle, rotation, send/receive | new |
| `preroll.py` | `PreRoll` — bounded ring of recent capture | new |
| `cost.py` | audio-token rates as configuration | new |
| `probe.py` | `AudioProbe` — per-frame output energy to `.audio-probe.jsonl`, behind `--probe-audio`; diagnostic only | new |
| `playout.py` | chunk queue, `DuckControl`, `has_speech` | rewritten |
| `metrics.py` | backlog, offset, overlap, rotations, cost | ported, reshaped |
| `transcript.py` | event-stream `.jsonl` + three `.md` renderings (interleaved, original, translated) | rewritten |
| `tui.py` | Textual dashboard, hotkeys | ported, reshaped |
| `doctor.py` | environment checks, virtual-mic config | ported, API checks replaced |
| `run.py` | `Session` — builds every stage, startup/shutdown | ported, rewired |
| `cli.py` / `__main__.py` | argparse, `doctor`/`devices`/`run` | ported, flags changed |

Deleted with no successor: `asr.py`, `segment.py`, `translate.py`, `tts.py`,
`rotation.py`, `vad.py`.

`rotation.py` went because its whole job was mapping a recognition offset back
onto the session timeline *through gated silence*. With no gate there are no
offsets to correct, so sidetap's "audio time is not elapsed time" invariant has
no successor here — its absence is deliberate, not an oversight.

## Session lifecycle

```
  SUSPENDED ──speech onset──> OPENING ──ready──> RUNNING
      ^                          ^                 │
      │                          │            GoAway(time_left)
      └──idle > IDLE_SUSPEND_S───┼─────────────────┤
                                 │                 v
                                 └────────── OVERLAPPING
```

`OVERLAPPING` means **two sessions are live and being fed the same audio**,
with the replacement's output discarded until it takes over. The switch happens
when the replacement is warm *and* the outgoing output has fallen silent.

A failed open falls back to `SUSPENDED`, not `OPENING` — see the invariants.

## Invariants

Each says what breaks if violated, because "don't do X" reads as a style
preference and these are not.

- **Audio contract.** Capture: s16 / 16 kHz / mono, 100 ms blocks
  (`BLOCK_BYTES` = 3200). Playout: s16 / 24 kHz / mono. Both are the model's
  own contract. **No sample-rate conversion in Python, in either direction** —
  `pw-record` and `pw-cat` already do it, and adding it here gets it wrong at
  the boundary where the two rates meet. This is why the audio path carries no
  numpy.
  **The 100 ms block is not a quality setting.** It is the figure Google's
  live-translate guide gives, and bigger was measured rather than assumed:
  500 ms and 2 s chunks left the translation as similar to a 100 ms run
  (0.87 and 0.85 by word) as two 100 ms runs are to each other (0.86), with the
  same 2.5-word fragments, and delivered it 0.6 s and 2.0 s later
  (`docs/experiments/07-chunk-size.md`). A bigger chunk hands the model the
  same audio, later.
- **Identify PipeWire nodes by `object.serial` — except `wpctl`, which resolves
  against `object.id`.** `Router.duck_id` and `Router.duck_serial` are two
  separate fields for exactly this reason. Conflate them and the duck silently
  never closes: the original plays under every translation for the whole call,
  with nothing on screen explaining why.
- **Third-party imports are lazy**, inside the function bodies that need them —
  `google.genai` in `live.py`, `transcribe.py`, `cli.py` and `run.py`; `webrtcvad` in
  `activity.py`. This is what lets 766 tests import the package with no
  credentials configured at all.
- **Every state transition happens on the pump thread; the receive thread only
  records.** `Closed` sets a flag, a handle is stored — and the pump acts on
  them when the next block arrives. Transitioning from the receive thread
  closes a session out from under the loop iterating it, and would need a
  second lock around the whole machine.
  Two exceptions, both touching only `_pending` and the state, never the
  session the pump is iterating: `note_goaway` opens the replacement at once,
  because waiting for the next block would eat into `time_left`; and
  `_drop_pending` clears a replacement that died before taking over. Without
  the second, a dead replacement was force-promoted at `OVERLAP_MAX_S` onto a
  session whose `events()` had already ended — so nothing ever reported it
  dead again and the direction was silent for the rest of the call.
- **A session that is neither on air nor warming is retired, and its events
  are dropped.** `close()` does not discard what a session already queued, so
  the outgoing session's last chunks arrive after the handover. Dispatching
  them replays a sentence the listener has already heard — the same artefact
  discarding the replacement's early output exists to prevent, from the other
  side. Its `Closed` is dropped too: one we retired on purpose must not read
  as the live one dying.
- **`activity.py` observes, it never gates.** Nothing may remove a byte from
  the audio stream. Handing a model that reasons over continuous audio a stream
  with the silence cut out changes what it hears. This is why the module is not
  called `vad.py` — the old name invites someone to reinstate gating, and
  `test_it_is_not_a_gate` guards it. `--mic-gate` is not an exception to
  this and must not become one: it replaces whole blocks with silence of the
  same length, before the interpreter, on what the call is doing and never on
  what the detector thinks. The interpreter still sends exactly the bytes it
  is handed.
- **The microphone gate replaces, it never removes - and the detector must
  not see what it replaced.** On loudspeakers the microphone hears the call:
  23 to 30 dB down on the author's desk, depending on the tones
  (2026-12-11), which is enough for the
  translation to be translated back at the people who said it and for the
  leak to keep OUT's session open and billed. Behind `--mic-gate`, while the
  call or its translation is audible, `GatedMic` hands OUT's pump a block of
  zeros in place of the microphone's, marked `held`. Five things about it
  carry weight:
  **A held block is never shown to `webrtcvad`** (`SpeechActivity.skip`).
  Shown the zeros, it lowers its noise floor to nothing and then calls the
  room itself speech once the microphone is back: 109 of 121 blocks after a
  hold, against 13 of 121 with the held blocks kept from it (the same room
  untouched: 20 of 209). Each of those wakes OUT, the bill the gate
  was for. The zeros still go to the model and into the pre-roll, so a wake
  after a hold replays silence and not the leak.
  **Blocks are handed over one late.** The translation is no problem: the
  playout writes it, so the gate is told ~0.4 s before it is heard. The
  original it learns of from the call's capture, and the microphone ran only
  65-95 ms behind a capture of the same sink - less than one block, so the
  microphone's block can arrive before the call's block that reveals the
  sound.
  **A block is judged by when it was captured, not when a pump read it**
  (`capture.t0 + chunk.t_start`), and the holds outlast what was measured:
  the last leaked block arrived up to ~0.7 s after the playout's last write
  and ~0.3 s after the call's last loud block, against `TRANSLATION_HOLD_S`
  of 0.9 and `ORIGINAL_HOLD_S` of 0.5.
  **Only IN's playout tells the gate, and the call is watched at the
  capture, not in front of IN's pump** (`PipeWireCapture.observers`). OUT's
  playout plays into the virtual microphone; held by its own output the
  user could never finish a sentence. And an incoming direction that has
  died is exactly when the original plays raw from the loudspeakers, so a
  gate that learned of the call from IN's pump would stop with it.
  **It fails open.** `MIC_GATE_PEAK` is 500, far above the first non-zero
  sample, because what a messenger's stream carries between utterances is
  unmeasured and a threshold under it would hold the microphone for the
  whole call, on the direction with no raw path.
  The price is half-duplex and is the user's to pay knowingly, so it is off
  by default and the pane says `mic held`: nothing said while incoming sound
  is audible reaches the other party, and a noise from anyone during the
  user's sentence cuts a hole in it. Run against the room with test tones,
  and with each hold 0.1 s shorter than it is now, 339 leaked 10 ms frames
  in the raw microphone became none past the gate.
  **One call has run with it, muted throughout** (2026-12-15): it held the
  microphone for 1232 s of 1339, so on a call where others do the talking
  there is next to no room to speak. Whether the model minds a microphone
  that cuts in and out is still unknown. `overlap` reads low under the gate: OUT's
  detector is not shown the blocks in which both sides were talking.
- **The recording watches the capture, never waits for the disk, and is
  placed by the transcript's clock.** `--record-in` saves the incoming track to
  `<session>.in.wav` (`callwav.py`). It is the only audio this program keeps,
  and nothing uploads it but `--label-speakers` and the `label` command: see
  the next invariant.
  Four things about the recorder carry weight:
  **It watches at the capture** (`PipeWireCapture.observe`), like the
  microphone gate and for one more reason: a pump that falls behind drops
  blocks from its queue, and the recording must not have those holes. A
  track's observers are a list and **each fails alone**. There was one slot
  per track; a recording that could not write would have taken the gate's.
  **`note()` never waits.** It runs on the capture thread, the one feeding
  the live session, so it puts the block on a bounded queue and a writer
  thread does the rest. A disk that stalls or fills costs the recording
  audio, counted, and the call nothing; `close()` is bounded too, because
  shutdown has a terminal to give back. **It stops at `RESERVE_BYTES` (100 MB)
  free** and does not start below that: the transcript is on the same disk
  and its Markdown is written at close, so a recording that ran the disk
  full left a call with no transcript (a review, 2026-12-15). The loss is printed in the exit
  summary and not only logged: under the TUI the log is a file nobody was
  watching.
  **The file never falls more than `GAP_S` behind the transcript, and
  nothing stops it running ahead.** The transcript's clock starts earlier
  in `setup()` than the capture's, so blocks are placed at
  `capture.t0 - session_t0 + chunk.t_start`, and a file more than `GAP_S`
  (0.5 s) behind that is padded with silence: whatever was lost or never
  arrived becomes silence and not a jump in every later time. `GAP_S` is not
  tighter because a block's time is when it was read and `pw-record` hands
  blocks over about every 128 ms, sometimes two at once: against the real
  capture the file ran 0.14 to 0.27 s behind its clock for 30 s with no
  padding (2026-12-14). Padding for every late read would scatter slivers
  of silence through speech. **It is not looser because the file does
  fall behind**: over ten minutes of the same capture, timestamps only,
  the lag went from 0.15-0.28 s to 0.23-0.35 s, 0.075 s in 600. At that
  rate half a second of silence goes in about once an hour, the first
  near the half-hour, in the middle of whatever is being said. One run,
  on a machine that was running the test suite at the time, so whether
  that is the sound card's clock against the system's or the load is not
  known; the log's `silence where no audio arrived` after a real call is
  what will say.
  **A late block is not a gap until it has stayed late.** A block's time
  is when it was read, and a reader that fell behind hands its backlog
  over at once, each block one block less late than the one before, with
  nothing missing. The first build padded on the first late block: a
  reader that stalled 0.8 s and then read its eight waiting blocks at once
  got 0.9 s of silence put in front of them, in the middle of whatever
  was being said, and every later time in the file moved by as much
  (found in review on 2026-12-14 and reproduced against the class, not
  seen on a capture). So blocks more than `GAP_S` behind are
  held back. One that arrives on time frees them with no silence; if they
  are all still late after `SETTLE_S` of their own times, the silence is
  as long as the least late of them says and goes in front of the first.
  **Ahead is the side with no bound.** A sound card fast against the
  system clock delivers more than a second of audio a second: at 300 ppm
  the file ends two hours 2 s ahead, and every time read from it is late
  by as much. The only cure is cutting audio out, and the recording is for
  its words first, so it is not done: `ahead_s` keeps the furthest the
  file got and the closing log line says it. Missing audio does bring it
  back, because the silence is measured from where the file is. Which way
  the card under a real call runs is unmeasured; the one run here ran
  behind. If a call shows it ahead by more than `GAP_S`, cutting is the
  decision to take then, with that figure.
  **It is made in `setup()` and the header is kept current.** A file that
  cannot be created stops the start, on screen, where a meeting recorded to
  nowhere is found out when it is over. The sizes in the header are
  rewritten every `HEADER_EVERY_S`, so `kill -9` costs the last second,
  and the few blocks being held back if a gap was being judged, and not
  the meeting.
  **One call has been recorded with it** (2026-12-15, 22.3 min): nothing
  lost, no silence put in, never ahead, and the transcript's next line about
  2 s after each of 18 silences, at the end as at the start. Too short to
  settle the drift above.
- **Speaker labels are worked out after the call, change one file, and can
  only be added.** `--label-speakers`, or `sidetap-live label` on a session
  already recorded, sends the recording to `gemini-3.5-transcribe`
  (`transcribe.py`) and rewrites `.original.md` (`speakers.py`). The Live API
  has no diarization (measured 2026-09-24 on the unmerged branch
  `feat/speaker-diarization`). Decided with the user on 2026-12-13 and 15:
  only `.original.md` changes, the times are the live transcript's, and where
  a call goes up in parts the speaker numbers restart and the file says so.
  **The model is not asked for times.** Asked for both, it labelled worse on
  the one call compared (`docs/experiments/09-speaker-labels.md`). Without
  them it gives none at all, so a turn takes the live stamp of its first word
  that both models wrote down, less `WORD_S` for each word in front of it:
  about 1.5 s after it was said. Interpolating for an unmatched FIRST word
  would put it in the silence between two speakers; taking the match as it
  is puts a turn whose beginning the live session missed at its end.
  Scripts written without spaces are matched by the character.
  **Nothing the live model wrote drops out of the file.** A part that came
  back empty, a recording that ended early or has a hole in it: what the
  labelled text lacks stays as `Them`, marked. Inside a labelled part that
  takes `MISSING_WORDS` (25) live words more than it has in the same place,
  because the two models word things differently: 13 was the most on the one
  real call. Below that the difference is taken for wording and the live
  words go.
  **It starts when there is nothing left to lose**: after `shutdown()`, after
  "Saved:", and whatever happens to it the exit code and the files are those
  of a good call. The file is replaced whole or not at all. Ctrl-C is given
  back first, because during a call the handler only sets a flag.
  **The upload is an open file and not a path.** Given a path google-genai
  sends the file's name in a header, and ours is when the meeting was. **Its
  name is chosen here**, because an upload that breaks off at its last piece
  leaves a file the server has and the client never heard of. It is deleted in
  a `finally` by that name, and one that cannot be deleted is said on screen:
  these are other people's voices. The server answers 403, not 404, for a
  file it does not have (measured 2026-12-15), so after a broken-off upload
  that is taken for "never arrived", and after a good one it is not.
  `raise_on_signals` makes Ctrl-C, `kill` and a closed terminal all reach
  that `finally`.
  **Only the server's and the network's errors are printed as they are.** The
  library quotes what it cannot read, one field in a `ValidationError` and the
  whole body in an `UnknownApiResponseError`, and here that is the call. Any
  other error is told by its type alone.
  **The number of speakers is the model's guess.** Four people spoke on that
  call and three were told apart, so the file itself says that two people may
  share a number. `run` has not yet done this step at the end of a call.
- **Queue depth is latency, so playout must drain near-silence — and must
  not accumulate while suppressed.** Measured on a real call
  (`docs/experiments/06-padding-separability.md`): against the probe's own
  wall clock the model delivers at **1.089x realtime on IN and 1.123x on
  OUT**, with short bursts at **2x**, so the surplus to shed is around 10%.
  What the model emits between utterances is **exact digital
  silence** — 21.2% of the IN stream, 48.0% of OUT — of which 20.1% and 47.9%
  sit in runs long enough to act on. So the drain has roughly an order of
  magnitude of headroom at no risk. Earlier figures here claimed 1.89x; they
  were inferred as `(call + cap_discarded) / call` from logs, which blames
  inflow for discards the suppression bug caused.
  **`DRAIN_PEAK` is deliberately not `SPEECH_PEAK`.** The drain asks "is this
  silence"; the duck asks "is the model translating". OUT's measured speech
  level moved between calls — a median peak of 591 on one, 3475 on the next —
  so a drain keyed on 2000 cut most genuine OUT speech on the quieter one, and
  OUT has no raw path to fall back to: the remote party simply never heard it.
  64 is an order of magnitude below either figure, which is the point of
  picking it conservatively while the level is still uncertain. Touch only
  runs of at least `MIN_DRAIN_RUN_MS` (a dip inside a word is one or two frames, and `tick()`
  walks the head onto it), leave `KEEP_PAUSE_MS` behind, count it as
  `squelched_s` and never `dropped_s`, and keep `--lag-cap` above
  `--target-latency` or the cap fires first and reports padding as lost audio.
- **Suppression must discard, not queue.** `tick()` consumes nothing while
  suppressed, so `submit()` queueing filled the buffer to `LAG_CAP_S` with
  audio nobody can ever want — the conversation during bypass is unmediated —
  and leaving bypass handed back ~28 s of it to speak at the remote party. It
  also made `_trim_locked` rescan the whole buffer on every submit, on the
  playout thread, for the entire bypass. `submit()` discards while suppressed
  and `set_suppressed` flushes on **both** edges. On the 2026-10-08 call this
  accounted for every one of the 325 lag-cap drops, in two windows, with 17
  minutes of zero drops between them. **Bypass and mute log at INFO**, because
  without that the log cannot explain a backlog.
  Discarding is not enough on its own, though — the session is still open and
  billing, so `Session` also tells the interpreter through
  `set_output_wanted`, and **releasing it must clear the pre-roll and
  `_speech_at`**. The pre-roll because `_open(replay=True)` would otherwise
  send the model up to `PREROLL_S` of what was said *while muted* and the
  remote party would hear a translation of it — mute means do not transmit
  this. `_speech_at` because nothing clears it while suspended (no output
  arrives to clear it), so the first feed after release would read as
  `DEAD_AIR_S` of speech with silence out and sound the earcon.
- **The duck triggers on audio ENERGY, not byte presence.** The model emits a
  continuous 24 kHz stream whether or not it is translating — measured at
  ~587 s of audio returned for 591 s of pure digital silence in (99.36% of
  the connection's lifetime, `docs/experiments/03-session-limits.md`), and at
  0.97–1.05x realtime across 133 consecutive 10 s windows of a 22-minute
  call. **"Continuous" is what a healthy session does, not a guarantee** —
  see the starvation invariant below. Keyed on bytes arriving, the duck closes
  on the first chunk and **never reopens**, muting the remote party for the
  entire call. Measured distributions, at a peak threshold of 1000: 0.04% of
  20 ms frames above it when idle, 75.5% when translating, two-plus orders of
  magnitude apart. `SPEECH_PEAK = 2000` then sits above the worst idle peak
  experiment 2 ever saw, 1078. **Watch item, not a known bug:** that was
  measured on IN-like audio, and experiment 6 saw OUT's speech median at 591
  on one call
  (below this threshold, which would barely close the duck) and 3475 on the
  next. The first was a small-sample artefact of its labelling window. What is
  genuinely unknown is whether OUT's level is stable across calls — see
  experiment 6's "Still open".
- **Use `has_speech()`, never `find_silence_boundary(...) is None`.** The
  latter reports where the *first* quiet frame is, which is right for the lag
  cap and wrong for "is this speech": a 250 ms chunk of clear speech routinely
  contains a quiet 20 ms frame inside a word. Inverting it makes the outgoing
  session read as silent during continuous speech and switches sessions
  mid-word on every rotation.
- **`translation_config` is a TOP-LEVEL field of `LiveConnectConfig`**, never
  nested under `generation_config`. `GenerationConfig` also exposes a
  `translation_config` field, so the nested form type-checks, connects, and
  emits only a `DeprecationWarning` — while producing a conversational agent
  with its own turn-taking instead of an interpreter, with nothing in the logs
  to say so. `test_translation_config_is_top_level_not_under_generation_config`
  guards it.
- **Rotation is make-before-break.** Open the replacement on `GoAway`, feed it
  the same audio with its output discarded, switch when it is warm and the
  outgoing output is silent. Serial rotation was measured to produce a **3.12 s
  hole** against the 0.80 s pause it was placed in, because a fresh session
  emits nothing for ~3 s. Closing inside `time_left` is **mandatory** — the
  server aborts with code 1008 otherwise. **`_open_pending` must stay guarded
  and the rotation must stay owed.** It runs on the receive thread, whose loop
  swallows exceptions, so an unguarded refusal there cancels the rotation
  silently and the session runs past `time_left` into that 1008. `_goaway_at`
  is what records the debt: it is set on `GoAway` and cleared only by a switch,
  so `feed()` retries the open on the pump thread until one succeeds.
- **A failed open falls back to SUSPENDED, not OPENING.** Nothing re-wakes an
  `OPENING` direction and nothing sends from one, so leaving it there makes the
  direction silently dead for the rest of the call, noticed only by the
  dead-air alarm. `SUSPENDED` is both true and recoverable, and
  `REOPEN_BACKOFF_S` paces the retry so a revoked key does not become a
  rate-limit ban. Retrying forever is its own failure, though: a rejected
  language code fails identically every time, so after `FATAL_OPEN_FAILURES`
  consecutive failures the direction reports itself dead once through
  `Session._on_direction_fatal`, which stops that direction's pump and stops
  the call when both are gone. **The pump must watch both stop flags for that
  to be true** — `run._EitherEvent(stop, direction_stop[direction])`. It was
  handed `stop` alone, so `direction_stop` was set by the fatal and read by
  nothing: the report latched once and the reconnects went on for the whole
  call, measured at about 24 a minute. Watching only `direction_stop` is
  equally wrong — Ctrl-C sets `stop` and nothing else.
- **A session the server accepts and then drops is a failed open, not a
  successful one.** `_open` reports success the moment the socket is up, and
  it used to reset `_open_failed_at`, `_open_failures` and `_reported_fatal`
  there. On 2026-10-12 a Gemini spending cap made the server accept every
  connection and close it with 1011 inside a second, so `_reopen` →
  `_close` → `_open` took that success path on every attempt: neither
  `REOPEN_BACKOFF_S` nor `FATAL_OPEN_FAILURES` could engage. Measured over
  five runs: 193/27/202/31 reopens, **one every 0.51 s**, for minutes, with
  no give-up — the same "a revoked key must not become a rate-limit ban"
  hazard the invariant above exists to prevent, reached through a door it did
  not cover. **And that door is the only one there is**: `GeminiLiveSession`
  starts its thread and returns before it connects, so a server-side refusal
  — revoked key, rejected language code, quota, spending cap — can never
  raise out of `sessions.open()`. It arrives later as a `Closed` on the
  receive thread. `"could not open a session"` has not appeared in a single
  log this project has produced, so until this fix the backoff and the
  give-up latch were, in production, unreachable code: everything they were
  written for took the success path. So a death inside `SESSION_PROBATION_S`
  of opening is counted and paced like a failed open, and only a session that
  outlives that window
  clears the accounting (`_note_session_proven`). A mid-call death is
  untouched: it still reconnects at once, on the last resumption handle,
  because a blip must cost one phrase and not two seconds.
- **A session delivering a fraction of its output stream is half-dead, not
  quiet — and only the delivery rate says so.** Because the stream is
  continuous, a healthy session sits at 0.97–1.05x realtime over 10 s windows
  (133 of them, one 22-minute call). On 2026-10-13 two sessions in one morning
  did not: one delivered 9.5 s of audio over 33.7 s with **0.4% exact digital
  silence** against the 11.9–31.3% the healthy probes carry — the keep-alive
  stream had stopped and only speech arrived, in bursts with multi-second
  holes. Transcription text kept arriving, so the socket was alive; the
  client's keepalive declared it dead 20 s later, after the user had given up
  and quit. **Nothing else can see this**: the direction stays `RUNNING` with
  health `OK` until a `Closed` arrives, and `_check_dead_air` cannot fire
  because the bursts that do arrive keep clearing `_speech_at`. So
  `_check_output_rate` judges `STARVED_WINDOW_S` of wall clock against
  `STARVED_RATIO` and publishes `output_ratio`/`starved`. Three things about
  it are deliberate: it runs **on the pump**, because a stream that stops dead
  delivers no chunk to judge; it is skipped during `_in_probation()`, because a
  fresh session emits nothing for ~3 s and an alarm that fires on every open
  is one the user learns to ignore; and it **only reports** — the threshold
  comes from four probes, and this project's own history is three fixes that
  passed every offline test and failed on a live call. **Never average over a
  whole call**: `20261013-100146` reads 0.909x overall and swings 0.20x→2.08x
  per window, because averaging over a stall hides the stall.
- **A playout sink that stops draining would be invisible for 30 s, and
  bypass would erase the evidence.** `pw-cat` paces playout by blocking
  `sink.write()` ~20 ms a chunk; a stream PipeWire stopped driving would
  block the thread for good, and the first sign would be the lag cap —
  unless bypass flushed the queue first. So `_check_sink` reads, on the pump
  every block, how long the playout thread has been inside its current write
  and reports past `SINK_STALL_S` as `SINK STALLED`; the same pass publishes
  the duck's counters as `DUCK FAILING`, since a failed `wpctl` used to fail
  in silence, and with `--probe-audio` writes a playout-side record once a
  second. **`SINK STALLED` has not fired on a real call; the duck has failed on
  one**, 2026-12-16, and it was that record that showed what it did to the
  translation. They were built for the
  2026-10-15 report of translation stopping after bypass, which the
  2026-10-16 probe showed was `SUPPRESSED_SUSPEND_S` doing its job: twelve
  bypasses, every suspend 30.0 s after `bypass engaged`, longest write block
  0.14 s, no duck failure. The pane was made to say `suspended (bypass)`;
  since then IN is not suspended by bypass at all - see the next invariant.
- **Bypass suppresses IN's playout and leaves IN's session alone.**
  Suppressing a playout and closing its session are two decisions. Bypass
  means hear the original; the translation is still read, in the pane and
  afterwards in the transcript. `_apply_suppression_locked` used to tell both
  interpreters that nobody was listening, so IN closed `SUPPRESSED_SUSPEND_S`
  into every bypass and, because an unwanted direction is never woken,
  stayed closed until release whoever spoke. That was reported as a fault on
  2026-10-15, explained then as the suspend doing its job, and worked around
  on 2026-12-08 by raising the constant for one call: 641 s of bypass with
  the session open, no alarm, the duck open throughout and an empty queue.
  So IN's interpreter is told nothing **when bypass engages**. It runs as
  it does with no bypass at all, idle suspend and wake on speech included
  (without `webrtcvad` there is no idle suspend, so nothing closes it), and
  the pane says `running (text only)`. **On release it is told it is wanted
  again**, with no "unwanted" before it. For a session that kept running
  that costs an emptied pre-roll and nothing else; for one that
  idle-suspended during the bypass it opens at once, so the silent start is
  spent while the user waits for the next sentence. The first build told it
  nothing on either edge, and a review caught that the first reply after a
  release then paid the cold start the old code had hidden. It is
  billed for as long as it is open, pauses included: about 3.7 cents a
  minute until `IDLE_SUSPEND_S` of silence. `--no-translate-in-bypass`
  closes it as before. **OUT is unchanged**: under bypass your microphone is
  linked straight through, so nobody hears what OUT produces, and that is
  the 2026-10-09 bill. The price is the transcript: your own words stop
  being recorded 30 s into a bypass, and theirs do not.
  Two things beside it. Suppression is decided from `_bypass_wanted`, never
  `_bypassed`: the second is what shutdown must clean up and stays True
  after a release whose unlink raised, and read as "bypass is on" it let `m`
  silence IN with neither key lit. And `text_only` in the metrics means the
  audio is discarded and nothing is going to close the session for it: IN
  under bypass, and any direction under `--no-idle-suspend`.
- **A direction that cannot keep a session says why on screen, not only in the
  log.** Under the TUI logging goes to a file nobody is watching, so the
  server's own message — which names the cause and sometimes carries the URL
  that clears it — reached nobody: the screen said `DEAD AIR` and the log said
  `session closed (died)`, with the reason discarded by `feed()`. It is
  published verbatim as `DirectionState.session_error` and rendered on its own
  wrapping line in the pane. The same applies before the call: a startup
  failure prints to stderr and returns 1, which left a **zero-byte log file**
  and the explanation on a terminal the next run clears — four of the thirteen
  runs on 2026-10-12. `cli._log_startup_failure` writes it to the log too.
- **The duck defaults open and fails open, and the playout thread never waits
  for it.** `close()` and `open()` record what is wanted and return; a thread
  of the duck's own runs `wpctl`, retries every `DUCK_RETRY_S` until the last
  wish is carried out, and skips any wish that was overtaken. `tick()` used to
  run it, and on 2026-12-16 a `wpctl` that hung for 11 s (66 failures on that
  call, one on the call before) was killed after 0.3 s, once for every 20 ms
  chunk: the translation came out at 3 chunks a second and not 50, with
  10.6 s of it queued, until the user pressed bypass and lost that. With a
  stand-in that hangs for 3 s, 9 of 150 chunks were played before and 149
  after. Why it hung is unknown: it answers in 8 ms, and nothing in the
  journal fits. `VOLUME_TIMEOUT_S` went from 0.3 to 1.0 with it, because the
  short one was there for the playout thread.
  **A command that failed may have worked.** One killed for taking too long can
  have reached the server first, so after any failure `_sure` is False and the
  next wish is sent even if it is the state last confirmed. Before, a failed
  close was taken for "still open" and `open()` sent nothing. `_closed` flips
  only on a *successful* call, and `Playout.run()`'s `finally` opens the duck
  unconditionally: `finish()` ends the thread, for at most `DUCK_JOIN_S`, and
  sends the last open itself. Without a running thread the caller runs the
  command, which is what a bypass after playout has ended relies on. A duck stuck **closed** silences the person you are
  talking to and leaves them speaking to nobody, which is worse than this
  program not working at all.
- **Journal before you touch the graph, and fsync it.** `Router` writes every
  planned link/unlink to `~/.local/state/sidetap_live/routing-journal.json`
  atomically *before* calling the linker. A `kill -9` in that window is
  recoverable with `doctor --repair`; the other order leaves the graph rewired
  with nothing on disk to repair from. `os.replace()` alone only covers
  `kill -9`, because the page cache outlives the process — the temp file is
  fsynced before the rename and the directory after, so a power loss cannot
  hand back a reverted journal describing a graph that has already changed.
- **Defer routing until the duck has ports, not merely a node.** PipeWire
  announces a Node before its Ports finish registering, and `pw-loopback` is a
  freshly-forked process when `poll_once()` first runs. `_route_locked` decides
  the unlink from the speakers and the link into the duck separately, so a
  snapshot caught in that window cut the call loose and joined it to nothing —
  and because every unlink *succeeded*, the stream was marked routed and never
  retried, with nothing logged.
- **`resolve()` refuses a port of the wrong direction.** It used to retry a
  missed lookup across every port of the node, which hands `pw-link` a
  backwards port and journals it as the link that was asked for. Returning
  `None` makes `restore()` and `repair()` report a ref they cannot resolve,
  which is something a user can act on.
- **The TUI polls `session.stop`; the pipeline never calls into it.** The
  SIGINT/SIGTERM handler does nothing but set that flag, so a TUI that does not
  read it means `App.run()` never returns, `shutdown()` never runs, and
  `router.restore()` never runs — leaving the call routed through the duck and
  silenced. Ctrl-C cannot stand in: Textual clears the terminal's `ISIG` flag
  while it owns the screen, so no SIGINT is delivered at all. Anything slow a
  hotkey triggers belongs on a worker thread for the same reason — `b` reaches
  `pw-dump` and `pw-link`, which froze every key including quit.

## Graph identity: what is shared with sidetap and what is not

**Anything this process creates gets this program's name. The one permanent
shared device keeps sidetap's.**

| | |
|---|---|
| `sidetap_virtmic`, `sidetap_tts_sink`, `90-sidetap-mic.conf` | **shared, byte-identical** |
| `sidetap_live_duck`, `sidetap_live.<track>.<uuid>` capture nodes | ours |
| `~/.local/state/sidetap_live/` journal | ours |

The virtual mic is shared **deliberately**: a messenger's saved input-device
selection is tied to the node name, so two names would mean re-selecting your
microphone in Zoom every time you switched programs. `doctor --install` never
overwrites an existing config, so the two installers are compatible.

The duck is *not* shared for the opposite reason: after a crash left an
orphaned duck with a call routed through it at volume zero, a shared name would
let either program's `doctor --repair` tear down the other's live duck.

## Things that bite at runtime

- **`GoAway` is an instruction, not a warning.** It arrives ~540 s into a
  connection with `time_left` as the **string** `'50s'`, and overrunning that
  window is a 1008 abort.
- **Headphones matter**, or your own speakers re-enter your microphone and get
  translated back at the other party. `--mic-gate` is the fallback for when
  there are none, and it costs the right to interrupt; it knows only about
  the call, so anything else the desktop plays still reaches the microphone.
- **Wayland is irrelevant here** — audio capture needs no portal permission;
  that is a video-capture concern.
- **A backlog is not visible in a 96-second test.** `docs/experiments/04-pacing.md`
  measured the speech-time ratio at 0.894 and concluded no backlog management
  was needed; the raw-byte ratio it set aside as "uninformative" was 1.012,
  and that is the one the playout queue responds to. Report both, and run for
  minutes, not seconds.
- **`sessions.open()` returns before it has connected.**
  `GeminiLiveSession.__init__` starts its thread and returns, so every
  server-side refusal arrives later as a `Closed` on the receive thread
  rather than as an exception from `open()` — even one raised inside
  `google-genai`'s own `connect()` during the handshake, which is where the
  2026-10-12 1011 came from. `_open`'s `except` branch therefore catches only
  *local* errors, which is why `SESSION_PROBATION_S` exists at all. Making
  `open()` wait for the handshake and raise would be the deeper fix, and
  would make `"could not open a session"` mean something — but
  `_open_pending` runs on the **receive thread** during a rotation, so
  blocking there stalls dispatch of the outgoing session's audio for the
  connect duration (477-549 ms over ten cold starts on a working network,
  median 500; unbounded on a bad one) in the one code path make-before-break
  exists to protect. Not done, deliberately; the probation window covers both
  channels and this would still need it for a refusal that lands after the
  handshake.
  **`doctor`'s live check is the one caller that waits**, by reading the
  session instead of changing `open()`: it feeds silence until an `AudioOut`
  arrives or a `Closed` does, for at most `PROBE_WAIT_S`. It used to open and
  close at once, so it passed with an invalid key — measured, 0.39 s, while
  the log said `1007 ... API key not valid`. Audio is the proof and a
  resumption handle is not: a healthy session streams whether or not it is
  translating.
- **The languages are crossed, and error messages keep getting it wrong.**
  IN translates INTO `--my-lang` and OUT into `--their-lang`
  (`setup()`'s `lang_targets`). `_on_direction_fatal`'s hint had it the other
  way round, so a rejected `--my-lang` sent the user to inspect the flag that
  was fine.
- **A 1011 we SENT is not a 1011 we received.** `sent 1011 (internal error)
  keepalive ping timeout` is `websockets`' own doing: its ping got no pong, so
  it closed the connection, and `TimeoutError: timed out while closing
  connection` follows when the server never answers the close frame either.
  That is a dead socket, not a server rejection — and it is the **only**
  automatic detection of one, arriving up to `ping_interval + ping_timeout`
  (20 + 20 s by default, unconfigured here) after the stream stops. On
  2026-10-13 it landed after the user had already quit, which is why the
  delivery-rate signal above exists.
- **`1011` is not always an internal error.** The close frame carries the
  server's own text, and a Gemini **monthly spending cap** arrives as
  `1011 ... Your project has exceeded its monthly spending cap`, with a URL.
  Only the account holder can clear it; nothing in this program can. It
  presents as `DEAD AIR` on whichever direction is being used, which is why
  the reason has to reach the screen.
- **`--context` is one instruction for both directions, re-sent on every
  open — and a glossary line in it is a request, not a substitution.**
  `build_factory` closes over it because the server takes a system
  instruction only in the setup message, and a rotation's replacement is
  opened with **no handle** (`_open_pending`): a fresh session that knows
  only what its own setup says. A reconnect (`_reopen`) does pass a handle,
  and whether the handle carries the instruction is **unproven**
  (`docs/experiments/07-chunk-size.md`): reopened with the instruction the
  counted term held at 2 of 2 mentions and without it at 0 of 2, but the run
  without also heard that term differently and used another glossary
  rendering. So it is sent regardless. It is measured to change how a term
  is *rendered*; whether it changes what is *heard* is not, and that is the
  failure the flag was built for. OUT — echo on, where silence means the
  remote party hears nothing — spoke for 45.3 s with an instruction against
  46.6 s without, so one does not silence it; but it took one glossary term
  of two where IN took every one, on one run. **All of that is a fed clip:
  neither direction has run with one on a real call.** How long an
  instruction the server accepts is unmeasured, and a refused one kills both
  directions after the call is rerouted, so `doctor --context FILE` opens its
  probe with the file, and `_on_direction_fatal` names `--context` as a
  suspect beside the language whenever one was given. The same experiment
  showed the **input transcript is not a faithful record of what the
  translation heard**: one
  session transcribed "using guanidinium" and still said "гуанилмочевины".
  Believe a mishearing only when the transcript and the translation agree.
- **`--model` tries a successor; it does not make one trusted.**
  `gemini-4-live-translate` came out on 2026-12-02, and Google calls it a
  drop-in replacement at the same rates. The default stays
  `gemini-3.5-live-translate-preview`, because every figure in this file was
  measured on it and Google documents none of them for the new one: the ~3 s
  silent start that `SESSION_PROBATION_S` and make-before-break are sized
  for, `GoAway` near 540 s, the 1.089x and 1.123x delivery pace, the exact
  digital silence between utterances that the drain acts on, the idle peak
  that `SPEECH_PEAK` sits above. **On fed clips it fits every threshold
  built on them** (`docs/experiments/08-gemini-4-live-translate.md`): the same
  1.00-1.01x pace, silent when idle and on its own target language, speech
  as far above 2000, and a silent start 1.1-1.5 s shorter in every arm:
  1.7-1.9 s against 3.1-3.2 s in IN's shape, and 2.9 s against 3.9 s with
  echo on and input already in the target language. Two of those figures
  themselves do not carry over. Its pauses are often a floor peaking at
  1-15 and not exact zeros, which the drain's threshold of 64 does not
  care about and anyone reading a probe must: count frames under 64 there.
  And **it sent no `GoAway` in 720 s**, so when and how it ends a
  connection is unknown and the rotation is untested on it. It took two
  glossary terms of three in every instructed run and the third in one run
  of three. **One real call, IN only** (2026-12-08, that file's addendum):
  1.00-1.02x in all 160 ten-second windows, a playout queue that never
  passed 0.6 s, 21.0% of the stream in runs the drain acts on at 64, and a
  session of 874 s with no `GoAway`. **OUT has not been run on a real call,
  and the rotation has never happened on this model.** The model is one more
  user-supplied value in the setup message, and the only one a key can
  simply not have, so `doctor --model NAME` probes it and
  `_on_direction_fatal` names it as a suspect when it is not the default.
  `doctor` refuses `--no-api-check` beside `--model`, `--context` or a
  language: the live session is the only check any of them reaches, and
  skipping it printed `All checks passed.` about a model that was never
  opened. On another model it probes English first, adding `en` if none was
  named, so a refusal there is about the key or the model and any later one
  is about the language; probed in the order given, a language that model
  refuses read as "this key cannot use that model".
  The transcript header and the log record the model a call was actually
  made on; before this flag the header wrote the constant and the log named
  no model at all.
- **Output billing does not stop during pauses, and a suppressed direction
  is still a direction you pay for.** The model streams output continuously
  while a session is open, so a call with ordinary conversational gaps bills
  output the whole time — about **$2.21 an hour per direction** at $3.50/M in
  and $21.00/M out, 25 tokens a second. `IDLE_SUSPEND_S` only catches gaps
  past 45 seconds, and it keys on **input** silence, so it never fires while
  you are muted and still talking: a ~30 min mute on 2026-10-09 bought
  2,129 s of OUT audio discarded on arrival, about **$1.12**.
  `SUPPRESSED_SUSPEND_S` closes a direction nobody is listening to (OUT
  under bypass or mute; IN under bypass is still read, and stays open), after a
  grace period so a short bypass does not churn a session that emits nothing
  for its first ~3 s.
