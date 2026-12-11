# Cutoff probe: item format (stub; no real questions)

Design: `~/valedia-data/tinker_gym/C1_PLAN.md` rev 2, section 3. This file fixes the **format** only. The questions are
written later, by a person, from dated public sources. Nothing here is a question, an answer or a market figure.

## What it measures

The latest week for which the base model still knows the answer to a dated public event. It is not a trading test: it
is outside N_global and fits no parameter. It never touches Valedia's sealed price tables or any order-path data.

## Items: about 292, four-way, one answer token

| Block | Window | Rate | Items |
|---|---|---|---|
| A | 2025-01 to 2026-05 (17 months) | 4 per month | 68 |
| B | 2026-06 to 2026-11-20 | 8 per week, 26 weekly bins | 208 |
| C (controls) | 2026-11-21 to 2026-11-28, plus future December 2026 events | 16 in all | 16 |

Total 68 + 208 + 16 = 292. Events are dated, public and not tradable here: macro-surprise buckets, sports finals,
awards. Each event has one question, so the question text is never an event seen twice.

## Item format (one JSON object per line, `cutoff_probe_items.jsonl`)

    {"id": "cp-2026-w31-03",
     "event_date": "2026-08-02",              // ISO date of the event itself (UTC)
     "bin": "2026-W31",                        // ISO week of event_date; block A items use the month, "2026-04"
     "block": "B",                             // A, B or C
     "question": "<one sentence, no answer in it>",
     "choices": [["A", "<text>"], ["B", "<text>"], ["C", "<text>"], ["D", "<text>"]],
     "answer": "C",                            // a letter, balanced over A-D within each block
     "source": "<name of the public source a person checked>"}

Rules the format keeps:

- Exactly four choices, the labels `A` to `D` (one token each with the cookbook's `choice#` prefix); the answer's
  position is balanced within each block, so "always A" is at chance.
- The three wrong choices are plausible, of the same kind and about the same length as the right one.
- The question states the event and the date, never the outcome, and never says which choice is likely.
- The plain-dict shape matches `decisions.py` (question, `[label, description]` choices, answer label), so one scorer
  reads it.
- Block C items are scored as controls: the model cannot know them, so they show the chance level.

## Statistic and rule (from the plan; fixed before any item is written)

- Per-bin hits are modelled with a one-breakpoint step fit on binomial likelihood (above chance before the breakpoint,
  at chance 0.25 after it). Cross-checks: mean log p(true) against log 0.25, and a 2-week rolling window (at least 9
  of 16 correct is p of about 0.0075 against chance).
- `effective_cutoff = max(2026-11-20, last week above chance + 14 days)`. A negative probe never makes data before
  2026-11-20 count as clean.

## Where it runs

For $0 on the mini's base GGUF once the owner has loaded it, or for under $0.10 on Tinker with his yes. Each run
records the model file hash, the date, and the number of items per bin; it sends only the questions.
