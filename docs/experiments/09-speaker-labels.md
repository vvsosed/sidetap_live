# Experiment 9: can `gemini-3.5-transcribe` say who spoke, from the recording?

**Date:** 2026-12-15. **Source:** one real call, the incoming track as
`--record-in` saved it: 22.3 minutes, English, four people speaking. One run
of each arm. The recording and both answers are private and not in this
repository; what follows is figures only.

**Verdict: good enough to be useful, not to be trusted.** The text and the
turns are usable, the labels hold together, and one of the four people was not
told apart. Ask it for speakers and not for word times as well.

## What was sent

`generate_content` with `audio_transcription_config`, the WAV through the
Files API. Google documents neither this request nor the answer for this model;
both were read out of `google-genai` 2.24.0.

| | speakers only | speakers and word times |
|---|---|---|
| time to answer | 12.8 s | 46.6 s |
| tokens in / out | 33,489 / 3,803 | 33,489 / 3,847 |
| price | $0.113 | $0.113 |
| turns | 84 | 110 |
| speakers | 3, and a fourth for 2 words | 3 |
| words | 3,319 | 3,414 |

The answer is one part a turn, each with `audioTranscription.speakerLabel`
(`spk:0`, ...) and, when asked for, `words` with a start and an end. Without
`word_timestamp` there are no times of any kind.

## The text

Word similarity (matching words over all words): 0.920 between the two arms,
0.904 and 0.884 between each and the live model's own transcript. The most live
words either arm lacks in one place, over what it has there itself, is 13 for
speakers only and 8 with word times. Which of them is right more often was not measured.

## The times

Of 44 silences of a second or more, the nearest word starts a median 0.07 s
after the sound comes back, the same in both halves of the call. 4 words of
3,410 lie wholly in silence.

The live transcript has times for the same words already. Giving each turn of
the speakers-only arm the live stamp of its first shared word, less 0.35 s for
each word of the turn in front of that one, and comparing 77 turns with the
word times of the other arm: a median 1.54 s later, 0.97 to 2.12 for the middle
80%, worst -1.58 and +4.46. That is the live model's own delay,
it is the clock of the other three files, and it costs nothing.

## The speakers

The arms name the same speaker for 87.6% of the words they share. To say which
was right where they differ, a small classifier (cepstral means and deviations,
linear discriminant) was trained on the stretches where they agree. Held out a
stretch at a time, it was right for 85.8% of 3-second pieces.

| disputed words | voices side with |
|---|---|
| 349 | speakers only |
| 44 | speakers and word times |
| 15 | neither |
| 61 | too short to judge |

So the arm without times is the one used. Whether the times made the labels
worse, or one run was simply luckier, one run of each cannot say. Google's
page says word times cost accuracy of the text; it says nothing of labels.

## Still open

- Who the missing fourth person was given to. Google calls three or more
  speakers experimental.
- A second call, and a second run on this one.
- A call over 30 minutes, which has to go up in parts.
- The newer `gemini-transcribe-1`, which Google recommends over this one and
  which takes at most 15 minutes with speakers on.
