# Experiment 8: is `gemini-4-live-translate` a drop-in for the model this was measured on?

**Date:** 2026-12-06. **Source:** fed clips, not a call. An addendum at the
end adds one real call, IN only, from 2026-12-08.
`scripts/exp08_model_compare.py`, results in `docs/experiments/audio/exp08/`.

**Verdict: on a fed clip, yes, with one thing different and one unknown.**
Every threshold this program takes from the old model's behaviour holds for
the new one: it delivers at the same pace, is silent when there is nothing to
translate and when it is fed its own target language, and its speech sits as
far above the duck's threshold. It starts speaking **1.3 s sooner** in IN's
shape and repeats itself far more closely from run to run. What is different:
its pauses are no longer exact digital zeros. What is unknown: **it sent no
`GoAway` in twelve minutes**, so how and when it ends a connection has not
been seen, and the rotation has nothing to be tested against. The default
model is unchanged; `--model` tries this one.

## Why this was needed

Google released `gemini-4-live-translate` on 2026-12-02 and calls it "a
drop-in upgrade": replace the model name, "no other code changes are
required", same audio formats, same `translation_config`, same price. That is
a statement about the API. This program rests on things the API does not
promise and Google documents for neither model, each one measured on
`gemini-3.5-live-translate-preview`:

| what the old model does | what is built on it |
|---|---|
| a fresh session emits nothing for ~3 s | `SESSION_PROBATION_S`, make-before-break |
| output arrives at about realtime | `STARVED_RATIO`, the lag cap |
| between utterances it emits exact digital silence | the drain (`DRAIN_PEAK`) |
| idle output stays under 2000, speech goes over | the duck (`SPEECH_PEAK`) |
| IN falls silent on its own target language | the echo asymmetry |
| a system instruction is obeyed | `--context` |
| `GoAway` at 540 s, a 1008 abort past `time_left` | the rotation |

## Setup

- SDK `google-genai` 2.24.0. Both models in one sitting, on one key.
- Config: production's own `build_config`, with the arm's target, echo and
  instruction. 100 ms chunks, each sent when its last sample would exist.
- Six arms. English is `tests/fixtures/accented_en_16k.raw`, Russian is the
  first 60 s of `tests/fixtures/speech_en_16k.raw` (Russian despite its
  name). Each clip is followed by 10 s of digital silence.

  | arm | fed | target | echo | stands for |
  |---|---|---|---|---|
  | `in` | English, 64 s | ru | off | IN |
  | `in-sys` | the same, with experiment 7's instruction | ru | off | IN with `--context` |
  | `out` | Russian, 60 s | en | on | OUT |
  | `idle` | digital silence, 40 s | ru | off | nothing to translate |
  | `same` | English, 30 s | en | off | IN, when they speak your language |
  | `same-echo` | English, 30 s | en | on | OUT, when you speak theirs |

- One run per arm per model, then two more of `in` and `in-sys` on the new
  model. The old model's variation between runs is already on record
  (experiment 7, two runs per arm of these same two arms).
- **The old model's runs were made a few minutes after the new one's, not
  interleaved with them** as the script intends. A file-naming bug wrote
  every old-model run over the one before (the `.5` in the model name was
  read as a file suffix), so its six arms were run again on their own.
- `limits` is experiment 3's script unchanged but for the model name:
  silence for twelve minutes, every non-audio message logged, then a
  reconnect on the last resumption handle.

## Results

### Timing

Seconds. "Heard" is as in experiment 7: when a plain queue could play each
speech frame. Where the new model has three runs, all three are given.

| | old | new |
|---|---|---|
| first output audio after connecting, `in` | 3.14 | 1.71, 1.90, 1.88 |
| ... `in-sys` | 3.17 | 1.86, 1.94, 1.88 |
| ... `out` | 3.18 | 1.70 |
| ... `idle` | 2.90 | 1.77 |
| ... `same` | 3.00 | 1.82 |
| ... `same-echo` | 3.93 | 2.87 |
| first translated speech heard, `in` | 3.14 | 1.71, 1.90, 1.88 |
| ... `in-sys` | 3.17 | 1.86, 1.94, 1.88 |
| ... `out` | 3.24 | 3.14 |
| half the translation heard by, `in` | 35.19 | 33.89, 33.61, 33.73 |
| ... `in-sys` | 35.40 | 35.35, 34.89, 34.48 |
| ... `out` | 32.17 | 32.68 |
| last speech, after the speaker stops, `in` | +3.16 | +4.93, +4.16, +4.08 |
| ... `in-sys` | +3.25 | +5.86, +4.04, +4.22 |
| ... `out` | +2.86 | +3.04 |

The silent start is 1.1 to 1.5 s shorter in every arm, which is Google's own
claim ("from over three seconds to under two") and the one place it could be
checked. In IN's shape the translation starts 1.3 s sooner and is still about
1.4 s ahead at its midpoint without an instruction; with one, the lead at the
midpoint is 0.1 to 0.9 s. **In OUT's shape there is no gain**: the audio stream
starts sooner but the first translated word does not. One run.

It does not finish sooner. Experiment 7's four old-model runs of these arms
ended +2.62 to +4.53 s after the speaker; the new model's six ended +4.04 to
+5.86 s. That is not a difference this many runs can establish, and it is
not an improvement either.

Delivery pace, first chunk to last: **1.005 to 1.012x realtime on the old
model, 1.004 to 1.013x on the new**, with every 10 s window between 0.97x and
1.04x on both. `STARVED_RATIO` (0.5) is as far from a healthy session as it
was.

### What the output is made of

Share of 20 ms output frames, per run.

| arm | model | exact zero | under 64 | in runs the drain acts on | at or over 2000 | loudest frame |
|---|---|---|---|---|---|---|
| `idle` | old | 99.3% | 100% | 100% | 0% | 56 |
| `idle` | new | 99.3% | 100% | 100% | 0% | 56 |
| `same` | old | 99.7% | 100% | 100% | 0% | 59 |
| `same` | new | 99.3% | 100% | 100% | 0% | 56 |
| `in` | old | 10.7% | 11.7% | 10.8% | 66.9% | 27161 |
| `in` | new | 6.4, 1.1, 6.5% | 13.3, 15.4, 15.9% | 11.6, 12.5, 12.7% | 69.2, 68.4, 63.2% | 27479 |
| `in-sys` | old | 10.2% | 13.3% | 11.4% | 68.6% | 26964 |
| `in-sys` | new | 1.4, 8.9, 1.8% | 11.6, 12.7, 13.2% | 10.3, 9.9, 10.8% | 71.6, 65.5, 69.1% | 27824 |
| `out` | old | 13.5% | 17.6% | 15.4% | 65.7% | 27017 |
| `out` | new | 3.8% | 20.5% | 15.9% | 59.3% | 26171 |
| `same-echo` | old | 17.8% | 19.8% | 18.4% | 60.8% | 27584 |
| `same-echo` | new | 19.3% | 21.6% | 20.2% | 58.2% | 27584 |

- **The duck.** Idle output never passes 59 on either model and speech
  passes 2000 in 58 to 72% of frames on both. `SPEECH_PEAK` separates them by
  the same margin. OUT's speech is quieter on the new model (median peak
  6809 against 10782, one run), still more than three times the threshold.
- **The drain.** It has the same amount to act on: 10 to 20% of the stream
  on both. But **the new model's pauses are often not exact zeros.** The
  old model's quiet frames are almost all exactly zero. In six of the new
  model's eight speaking runs they are instead a floor peaking between 1 and
  15, which makes up 3.5 to 10.5% of the run's frames against at most 0.4%
  on the old model; the other two runs paused in exact zeros as the old
  model does. `DRAIN_PEAK` is 64 and was never "equals zero", so nothing
  changes. What does change is how to read a probe: the
  half-dead sessions of 2026-10-13 were recognised by **0.4% exact digital
  silence** against 11.9 to 31.3% in healthy ones, and a healthy new-model
  session measured here carried 1.1%. On this model count frames under 64,
  not frames equal to zero.
- **Silence on its own target language.** With echo off, English into `en`
  produced no output and no target text on either model, and with echo on
  both spoke all of it (87 words). The echo asymmetry holds.

### Does the wording change?

Word-level similarity, as in experiment 7.

| | similarity of the translation |
|---|---|
| old model, two runs of `in` (experiment 7) | 0.86 |
| new model, three runs of `in`, by pair | 0.960, 0.963, 0.954 |
| new model, three runs of `in-sys`, by pair | 0.956, 0.909, 0.872 |
| old against new, `in` | 0.748, 0.749, 0.725 |
| old against new, `in-sys` | 0.817, 0.805, 0.763 |
| old against new, `out` | 0.908 |

The new model says nearly the same thing every time, and something
different from the old one. Read side by side, on eight runs of the one
English clip:

| | old (2 runs) | new (6 runs) |
|---|---|---|
| "простая гидролиз", a gender error | 2 | 0 |
| "мы берем гидролиз дициандиамида", a garbled clause | 1 | 0 |
| "выпал в осадок с пропиткой", nonsense | 1 | 0 |
| drops "It's actually how it's produced industrially today" | 1 | 3 |
| "sulfamate" translated as "сульфат" | 0 | 1 |
| the clip's first word, cut mid-word, heard as "idea" | 0 | 6 |

Three slips the old model made, the new one did not make in six runs. It
dropped the same sentence as often, misheard one chemical name once, and
heard the clipped opening word wrong every time where the old model guessed
it right both times. **This is one clip of clean narration and two old-model
runs**: it says the new model's Russian is not worse here, and suggests it is
more grammatical. OUT's English is the same on both.

### Is the instruction obeyed?

Asked-for rendering / the unprompted one, in the translation.

| run | guanidinium urea | research paper | nitrating mixture |
|---|---|---|---|
| old, no instruction | 0 / 0 | 1 / 1 | 0 / 1 |
| new, no instruction (3 runs) | 0 / 0 | 1 / 1 | 0 / 1 |
| old, instruction | 2 / 0 | 1 / 0 | 1 / 0 |
| new, instruction, run 1 | 3 / 0 | 2 / 0 | 0 / 1 |
| new, instruction, run 2 | 3 / 0 | 2 / 0 | 0 / 1 |
| new, instruction, run 3 | 3 / 0 | 2 / 0 | 1 / 0 |

The new model took two glossary terms in every run and the third,
"нитрующая смесь", in one run of three, saying "нитрующая кислотная смесь"
as it does unprompted. The old model has taken all three in each of its
three instructed IN runs (two in experiment 7, one here). No run on either
model emitted `turn_complete`, `generation_complete` or `interrupted`: with
an instruction the session is still an interpreter. So `--context` works on
the new model, and **a glossary line is even more plainly a request**. The
register line could not be judged: no run addressed the listener at all.

### Session limits

Twelve minutes of silence, not closing on anything.

| | old (experiment 3) | new |
|---|---|---|
| `GoAway` | at 540.5 s, `time_left='50s'` | **none in 720 s** |
| how the connection ended | server abort, 1008, at 591.3 s | still open at the 720 s deadline |
| output while fed silence | 587.5 s of 591.3 s | 718.5 s of 720 s |
| resumption handles | 320, about one every 2 s | 709, about one a second, first at 2.8 s |
| reconnect on the last handle | worked | worked: open in 572 ms, 57.8 s of audio in 60 s |

The run passed the model's documented 16,384-token input limit at about
655 s (25 tokens a second) with `context_window_compression` on, and nothing
happened. **Nothing here says when the new model ends a connection, or
how.** Google's session-management page gives "around 10 minutes" for a
connection and 15 minutes for an audio-only session, for the Live API in
general; this connection was past the first.

## What this means for the code

Nothing changes yet, and the default model stays.

- The rotation is driven by `GoAway`, not by a timer, so a model that sends
  one later rotates later, and one that never does never rotates. Neither
  has been seen. If the server instead closes without warning, `_reopen`
  reconnects on the last handle at once, which costs the listener the silent
  start: 1.7 to 1.9 s here.
- `OVERLAP_MAX_S` (15 s) is sized to sit inside the old model's 50 s
  `time_left`. The new model's `time_left` is unknown.
- `SESSION_PROBATION_S` and the make-before-break warm-up assume a silent
  start of about 3 s. A shorter one is inside both.

## What this does not show

- **Anything about a real call** (the addendum has one, IN only). One speaker per clip, clean narration, no
  overlap, no codec, no room. Experiments 2 and 4 were both overturned by a
  real call, and experiment 6 found the delivery pace on a call (1.089x and
  1.123x, with bursts at 2x) to be nothing like a clip's 1.01x.
- **The echo handling Google announced**, "keep the model from picking up
  and re-translating its own speaker audio". Nothing fed here contained the
  model's own output.
- **The voice.** The new model mirrors the speaker's voice by default and
  Google says that "can vary ... during rapid multi-speaker turns". Every
  clip has one speaker, and nobody listened to the audio: these are peaks,
  timings and text.
- **A difference in finish time or in translation quality that would
  survive more runs.** Two old-model runs of the English clip, six new.
- **Personal names**, again.

## Still open

- **When and how the new model ends a connection.** A longer idle run would
  find a `GoAway` if there is one (`limits --minutes 30`, about $1.14). A
  session of 874 s on a real call did not (the addendum).
- **OUT on a real call, with `--probe-audio`.** The addendum's call had OUT
  muted. OUT is the direction with echo on and no raw path to fall back to,
  and the one whose speech level moved between calls on the old model.
- **Why the third glossary term is taken one time in three.** It is the one
  term whose unprompted rendering differs from the asked-for one by a single
  inserted word.
- **OUT with an instruction** on the new model. Not run.

## Cost

About 2,090 s of session time: 780 s for the limits run and its reconnect,
676 s for the first pass of both models, 338 s to run the old model again
after the file-naming bug, and 296 s of repeats. Roughly $1.28 at the rate in
`CLAUDE.md`, which is also the new model's.

## Addendum: the first real call, 2026-12-08

**Source:** a real call, **IN only.** 28.6 minutes with `--context` and
`--probe-audio`. OUT was muted four seconds in and never opened a session,
so nothing below is about OUT. Read from the probe file, the log and counts
of the transcript's events; nobody's judgement of how it sounded is recorded
here. The shares of frames are `scripts/analyse_audio_probe.py`'s; pace,
backlog and duck counts are read from the probe's chunk and playout records.

| | old model on real calls (experiment 6) | new model, this call |
|---|---|---|
| delivery pace over a session | 1.089x, with bursts at 2.08x | 1.000x and 1.000x, two sessions |
| 10 s windows | 0.97-1.05x, 133 windows of one call | 1.00-1.02x, all 160 |
| exact zero | 21.2% | 8.7% |
| under 64 | not reported | 23.8% |
| in runs the drain acts on | 20.1% | 21.0% |

- **The backlog.** With nothing delivered faster than it plays there was
  nothing to shed: while translating, the playout queue had a median of
  0.27 s and never passed 0.60 s.
- **The pause floor is what the clips showed.** 8.7% of frames are exact
  zero and another 15.1% peak between 1 and 63. Of the frames with no
  translation text within 1.5 s, 89.4% are under 64, and a threshold of 300
  would reach 91.0%. `DRAIN_PEAK` holds on a call.
- **The duck.** Of the frames with translation text nearby, 64.0% are at or
  over 2000, against 58-72% of all frames in the clips' speaking arms. It
  closed or reopened 505 times in 949 s of translating, with no `wpctl`
  failure. There is no old-model figure to set that rate beside.
- **No `GoAway`, again.** The first session ran 874 s and was closed by this
  program's own idle suspend; the second ran 734 s until the call was quit.
  The server ended neither and warned of nothing, so the rotation has still
  never run on this model. The floor under "how long a connection lasts"
  moves from 720 s to 874 s.
- **The silent start.** The second session was opened by a bypass release,
  and its first audio arrived about 2.1 s later, connect included. The clips
  gave 1.7-1.9 s after a connect of 0.3-0.4 s.
- **Nothing heard went untranslated.** 3,771 source words in 1,371 events,
  3,365 target words in 1,411. Every source event was followed by target
  text within 1.72 s, median 0.24 s, and no minute has one without the other.
- **Nothing was reported.** No starvation, no stalled sink, no session that
  died; the longest gap between two output chunks was 0.88 s.

Not shown by it: OUT, the echo handling, the rotation, and whether one call
is like the next. About 1,608 s of one direction, roughly $0.99.
