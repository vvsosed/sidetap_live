# Experiment 7: does a bigger input chunk translate better? And does a system instruction?

**Date:** 2026-11-28. **Source:** a fed clip, not a call.
`scripts/exp07_chunk_size.py`, results in `docs/experiments/audio/exp07/`.

**Verdict: no, and yes.** Chunks of 500 ms and 2 s changed the translation no
more than running 100 ms twice did, and delivered it 0.6 s and 2.0 s later. A
`system_instruction` glossary was obeyed for every term in every IN run that
carried it, with the session still an interpreter. It is sent on every
session open: a rotation's replacement is a fresh session that knows only its
own setup message, and whether a reconnect's resumption handle carries the
instruction came out **unproven either way**. On OUT, echo on, a session given an instruction
translated as much as one without, and took **one glossary term of two**: a
glossary line is a request, not a substitution. `--context` is built on this.

## Why this was needed

The 2026-11-25 call (`transcripts/20261125-100746-305608.*`) read
word-for-word in Russian — "we need minimum two persons" became "мы нуждаемся
минимум в двух людях" — and misheard names and jargon: a colleague's first
name was transcribed as the word "proving" ("I see proving already") and
translated "я вижу уже доказательство".
The question asked was whether sending more than 100 ms at a time would give
the model more to work with.

Two things could be said without measuring. Google's live-translate guide
gives 100 ms as the chunk size and treats it as a latency matter only. And the
same guide documents one lever this project had never used: a
`system_instruction` for glossaries, register and speaker context. Experiment
5 and the README both said this model exposes nothing comparable to sidetap's
phrase hints. That premise was unexamined.

## Setup

- SDK `google-genai` 2.24.0, model `gemini-3.5-live-translate-preview`.
- Config: production's own `build_config(target_lang="ru", echo=False,
  handle=None)`, with one thing changed per arm.
- Clip: `tests/fixtures/accented_en_16k.raw`, 64.0 s of Slavic-accented
  English narration, followed by 10 s of digital silence in the arm's own
  chunk size. English into Russian is the IN direction of the call above.
- **A chunk is sent when its last sample would exist**, against a deadline
  rather than a `sleep`. A capture cannot hand over a 2 s chunk until 2 s have
  passed, so the delay a bigger chunk costs is measured instead of simulated
  away. Experiments 2–5 sent first and slept after.
- Four arms, **each run twice**, repeats as the outer loop: 100 ms, 500 ms,
  2000 ms, and 100 ms with this instruction:

  ```text
  Context: a chemist narrates a laboratory synthesis for a general audience.
  Register: informal. Address the listener as «ты», never as «вы».
  Glossary - always use these Russian terms:
  - guanidinium urea -> гуанилмочевина
  - research paper -> статья
  - nitrating acid mixture -> нитрующая смесь
  ```

  Each glossary line asks for a rendering the model did not choose unprompted
  in experiment 5, so a hit is evidence the instruction was read.

The repeat is the design, not a nicety. The model is not deterministic, so
only a difference between arms larger than the difference within one says
anything about the arm.

## Results

### Timing

"Heard" is when a plain queue could play each speech frame: not before it
arrives, not before the frame ahead of it ends.

| run | first speech heard | half heard by | last speech, after the speaker stops |
|---|---|---|---|
| 100 ms | 3.42 s, 3.16 s | 35.39 s, 34.69 s | +4.10 s, +4.53 s |
| 500 ms | 3.89 s, 3.86 s | 35.88 s, 37.68 s | +4.45 s, +6.19 s |
| 2000 ms | 5.16 s, 5.35 s | 38.73 s, 38.25 s | +7.07 s, +6.69 s |
| 100 ms + instruction | 3.50 s, 3.51 s | 34.76 s, 35.07 s | +2.62 s, +3.47 s |

Bigger chunks are later by about what they hold back, and a little more: the
2 s arm's midpoint is 3.5 s behind, not 1.9 s, because output that arrives in
bursts queues behind itself. The instruction costs nothing.

### Does the wording change?

Word-level similarity of the Russian output (`difflib` ratio over lowercased
words), every pair of runs:

| pair | mean | each |
|---|---|---|
| 100 ms vs 100 ms | 0.864 | |
| 500 ms vs 500 ms | 0.936 | |
| 2000 ms vs 2000 ms | 0.902 | |
| 100 ms vs 500 ms | 0.873 | 0.818 0.862 0.899 0.911 |
| 100 ms vs 2000 ms | 0.852 | 0.797 0.829 0.880 0.903 |
| 500 ms vs 2000 ms | 0.885 | 0.904 0.865 0.864 0.908 |
| 100 ms vs instruction | 0.813 | 0.833 0.755 0.864 0.800 |

**Across chunk sizes: 0.85–0.89. Within one size: 0.86–0.94.** Changing the
chunk size moves the text about as much as running again does. The
instruction is the only arm that sits below the noise, which is what a
glossary should do.

Fragment size did not move either: 63 or 64 output-transcription events in all
eight runs, 2.4–2.6 words each. Whatever decides when the model commits to a
phrase, it is not how the audio was cut for transport.

Read side by side, the literal phrasing is the same everywhere. "Reproducible
in my hands" is "воспроизводимой в моих руках" in all eight runs, the 2 s
chunks included.

Two things went in opposite directions, and neither is an effect at this
sample size:

- Both plain 100 ms runs said "простая гидролиз", the wrong gender; all four
  bigger-chunk runs said "простой". But so did both instruction runs, at
  100 ms, and both reopened 100 ms sessions under *Shapes*.
- Three of four bigger-chunk runs heard "guanidinium urea" as "guanidinium"
  and translated it so, and one also lost "dinitramide". No 100 ms run in this
  table did — but one 100 ms session under *Shapes* dropped the same word from
  its input transcript.

### Is the instruction obeyed?

Asked-for rendering / the unprompted one, counted in the output transcript:

| run | guanidinium urea | research paper | nitrating acid mixture |
|---|---|---|---|
| six runs without | 0 / 2 or 0 / 0 | 0 / 1 (one run 1 / 1) | 0 / 1 |
| instruction, run 1 | 2 / 0 | 1 / 0 | 1 / 0 |
| instruction, run 2 | 2 / 0 | 1 / 0 | 1 / 0 |

Every term, both runs. Onset, speech time (51.3 s and 52.5 s against 51.5–53.9
s) and fragment count match the plain runs, and no `turn_complete`,
`generation_complete` or `interrupted` arrived in any run: it is still an
interpreter, not the conversational agent a misplaced `translation_config`
produces.

**The register line could not be checked.** The clip's one "you" came out
impersonal ("нужно поддерживать") in all eight runs, so there was nothing for
«ты» to change.

### Shapes: the paths a real call takes

The arms above are one shape — a fresh session, target `ru`, no echo. These go
through production's `build_factory` and `GeminiLiveSession`, one run each.

**A session reopened from a resumption handle**, as a reconnect after a
mid-call death is (`_reopen`). A rotation is not: `_open_pending` opens the
replacement with no handle at all, which is the fresh-session shape the
instruction arm above already covers. The first session was closed at 23.5 s,
mid-sentence and before either mention of the glossary's first term.

| the reopened session was given | died | speech | "гуанилмочевина" | "нитрующая смесь" |
|---|---|---|---|---|
| the instruction again | no | 31.7 s | 2 of 2 | said by the first session |
| no instruction | no | 34.2 s | 0 of 2 — said "гуанилуреи" | 1 of 1 |

**This does not settle whether the handle carries the instruction.** The
second row reads as "it does not" only while the first term is the one thing
counted, and two things in that same run say otherwise:

- **It heard the term differently.** Its input transcript reads "Guanilurea"
  where the glossary line says "guanidinium urea", so the line may have had
  nothing to match, instruction or no instruction.
- **It used another glossary rendering.** The first session heard "nitrating
  acid mixture" and was closed before saying it. The reopened one, never given
  the instruction, said "нитрующей смесью", which none of the six plain runs
  did. Something crossed the handle: the instruction, or a translation the
  first session had already settled on.

`build_factory` closes over the instruction and every open sends it anyway.
On a rotation that needs no measurement, since a fresh session cannot know
what it was not told. On a reconnect it is the safe choice, and the first row
is that shape: sending it again did no harm.

In the first row the input transcript read "using guanidinium" and then
nothing at all for the second mention, while the translation said
"гуанилмочевины" both times: **the input transcript is not a faithful record
of what the translation heard.**

**The OUT direction** — echo on, Russian in (`tests/fixtures/speech_en_16k.raw`,
first 60 s), English out. The instruction asked for two renderings the model
does not choose unprompted:

```text
Context: a documentary narration about the history and geography of Yemen.
Glossary - always use these English terms:
- племена -> clans
- горные -> highland
```

The first attempt at the instruction run was refused with `1011 ... Your
project has exceeded its monthly spending cap`. Both rows are from the rerun
after the cap was raised, the same day.

| OUT session | died | speech | племена → "clans" | горные → "highland" |
|---|---|---|---|---|
| no instruction | no | 46.6 s (46.1 s on the first attempt) | 0 of 1 — "tribes" | 0 of 2 — "mountainous" |
| with the instruction | no | 45.3 s | 1 of 1 | 0 of 2 — "mountainous" |

What this run existed to find out, it found: **an instruction does not
silence OUT or make it something else.** The session stayed up, spoke for as
long as the plain ones, and apart from "clans" said the same thing — the
differences between the two rows ("external"/"outside", "well, the ones you
can see"/"which you can see") are the size of those between the two plain
runs.

**The glossary was half obeyed, the first miss in this experiment**; IN took
all four mentions in both runs. The two mentions here are "очень горные" and
"горные вершины". "Very highland" is not English, so the model may be
declining a rendering that does not fit the sentence — but "highland peaks"
would have fit, and this is one run. It does not say whether OUT obeys less
than IN, or an adjective less than a noun phrase.

## What this does not show

- **Anything about a real call.** One speaker, clean narration, no overlap, no
  codec. Three of this project's fixes passed every offline test and failed on
  a live call; a fed clip is closer to an offline test than to a call.
- **Whether an instruction helps the model hear a word.** The glossary changed
  how correctly heard terms were *rendered*. The call that prompted this had
  *mishearings*, and the name heard as "proving" appeared so in both the
  input transcript and the translation, so it was a real one. Naming a word in the
  instruction may or may not fix that, and nothing here says which.
- **Personal names**, again. The clip has none.
- **IN hearing its own target language, with an instruction.** With echo off,
  a party already speaking your language should produce silence and fall
  through to the raw audio. No instructed session was fed such audio.
- **Two runs per arm** bound the noise loosely. The verdict on chunk size
  rests on timing, which is unambiguous, and on the absence of any improvement
  to weigh against it — not on a proof that none exists.

## Still open

- **Why OUT took one glossary term of two.** One run cannot separate a term
  that did not fit its sentence from a direction that obeys less from plain
  noise. Two more runs with noun-phrase terms would.
- **Either direction with `--context` on a real call.** Everything above is a
  fed clip. OUT has no raw path to fall back to, so the first call with
  `--context` is still the test that counts.
- **A name the model mishears, with and without `--context` naming it**, on a
  real call. The `.jsonl` header now records the context a call ran under, so
  two transcripts can be compared knowing what each was told.
- **How long an instruction the server accepts.** The longest sent here is
  six lines. `doctor --context FILE` opens its probe session with the file,
  which tests one file and measures no limit.
- **Whether a resumption handle carries the instruction.** A control that
  can answer it needs a glossary term the model hears the same way every
  time, every term counted, and more than one run.
- **The clip's speaker may be saying "guanylurea"**, the compound's actual
  name, which the one session that transcribed "Guanilurea" would then have
  heard best. Inferred from the chemistry, not measured. It bears on one
  result: that session is the no-instruction row under *Shapes*.

## Cost

About 994 s of session time across the smoke test, the eight runs and the
shapes, roughly $0.61 at the rate in `CLAUDE.md`. The first attempt at OUT
with an instruction is the run that met the cap; the rerun of both OUT rows
was 140 s of that.
