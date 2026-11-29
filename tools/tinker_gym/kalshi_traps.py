"""The C1 gym's second task family: the resolution-criteria trap auditor (C1b).

Each task is a made-up prediction market: a title, a few sentences of rules text, and one proposed interpretation of
when the market resolves YES. The model decides whether the interpretation says the same thing as the rules, and if
not, which kind of trap it falls into. Everything is synthetic: the agencies, the metrics, the dates, the regions, the
time zones and the wording are generated here from word lists. No real Kalshi text, no real agency, no real data; the
truth is the entailment between two strings in the prompt, not an outcome in the world.

Twins. Every pair is a "correct" and a "wrong" task that differ by exactly one clause: either the proposed
interpretation (the rules are the same text) or the trap clause in the rules (the interpretation is the same text).
The two clauses are chosen with the same character length, so the twins are the same length to the character and a
length cue is worthless. Which side flips, and whether the rules or the interpretation uses the first or the second
variant of the trap, is a fair coin per pair; half the tasks are correct and half wrong.

Trap classes (TRAP_CLASSES, 7):
    source_mismatch          the reading takes its number from another publisher than the rules name
    preliminary_vs_revised   first estimate against revised figure
    boundary_inequality      strictly above against at or above
    time_window_or_tz        another date, cut-off or time zone
    metric_definition        headline or core, adjusted or not, annual or monthly change
    void_or_postponement     a delayed, cancelled or postponed release handled another way
    entity_or_scope_mismatch another place, entity or group

Splits. HOLDOUT_CLASSES (2 of 7, fixed by name) never appear in the train split; the eval split draws half its wrong
tasks from them. In each train class the last phrasing frame is eval-only (and every frame of a held-out class is), so
eval also holds phrasings the train split never shows. Train and eval draw their agencies, metrics, regions and time
zones from disjoint word lists, so no task is in both splits, and within a list no prompt repeats.

The text never holds the answer: no sentence names a trap class, and the words "correct" and "wrong" never occur.

    python kalshi_traps.py --split train --seed 0 --count 5000 --out train.jsonl
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from datetime import date, timedelta
from pathlib import Path

TRAP_CLASSES = ("boundary_inequality", "entity_or_scope_mismatch", "metric_definition", "preliminary_vs_revised",
                "source_mismatch", "time_window_or_tz", "void_or_postponement")
HOLDOUT_CLASSES = ("entity_or_scope_mismatch", "void_or_postponement")
TRAIN_CLASSES = tuple(c for c in TRAP_CLASSES if c not in HOLDOUT_CLASSES)

# What call 2 shows the model. Written with words the task texts never use, so that sharing words with the question
# says nothing about which description fits (tests check this against every task text).
CLASS_MEANING = {
    "boundary_inequality": "the proposal handles the cutoff magnitude differently: exclusive of the boundary where the terms are inclusive, or reversed",
    "entity_or_scope_mismatch": "the proposal concerns another geography, organisation or population than the one the terms designate",
    "metric_definition": "the proposal measures another variant of the quantity: raw versus smoothed, or cumulative versus incremental movement",
    "preliminary_vs_revised": "the proposal relies on an interim datum where the terms rely on the definitive one, or conversely",
    "source_mismatch": "the proposal draws its statistic from a different outlet or institution than the one the terms designate",
    "time_window_or_tz": "the proposal observes a different calendar day, deadline or clock offset than the one the terms fix",
    "void_or_postponement": "the proposal copes with a slipped, scrapped or deferred publication differently than the terms prescribe",
}

DEFAULT_COUNTS = {"train": 5000, "eval": 1000}

# ---------------------------------------------------------------------------------------------- word lists
# train and eval lists are disjoint, so no name, metric, region or time zone is in both splits
_FIRST = {"train": (("Nor", "Kar", "Vel", "Dra", "Mor", "Tel", "Bren", "Sol"),
                    ("vale", "then", "mar", "wick", "dor", "lin", "bury", "gard")),
          "eval": (("Ast", "Ful", "Gor", "Hal", "Jun", "Pyr", "Quen", "Zan"),
                   ("moor", "ric", "sen", "tov", "wyn", "dale", "fell", "rook"))}
_KINDS = ("Statistics Office", "Census Bureau", "Data Authority", "Economic Council", "Survey Institute")
_RELS = ("Monthly Bulletin", "Quarterly Report", "Index Release", "Data Digest", "Economic Summary")
_METRICS = {"train": ("lumen-grid output", "harbour freight volume", "kelp harvest tonnage", "orchard yield index",
                      "rail passenger count", "glassworks production", "tidal turbine output", "wool export value"),
            "eval": ("quartz mining output", "canal toll receipts", "amber resin exports", "ferry ridership",
                     "peat fuel demand", "loom factory orders", "beacon tower uptime", "saffron crop yield")}
_UNITS = ("%", " million units", " thousand tonnes", " index points")
_TZ = {"train": ("Marrow", "Kestel", "Dunmar", "Orlane", "Vessin", "Tarmak"),
       "eval": ("Pelham", "Quorin", "Sandry", "Yoreth", "Ulmare", "Brindl")}
_PROV = {"train": ("Highmark", "Eastmark", "Westmark", "Lowmark", "Greymark"),
         "eval": ("Northfen", "Southfen", "Midfen", "Seafen", "Ironfen")}
_FILLERS = (
    "Each contract pays $1 if YES and $0 if NO.",
    "Positions can be closed at any time before the market closes.",
    "Trading fees follow the published fee schedule.",
    "Questions about this market go to the market desk.",
    "Settlement is recorded within {n} business days of resolution.",
    "The market is open to all verified members.",
)
_TITLES = (
    "Will the {metric} for {period} be above {thr}{u}?",
    "{Metric} for {period}: above {thr}{u}?",
    "{Metric} above {thr}{u} in {period}?",
    "Will {metric} come in above {thr}{u} for {period}?",
)

# ----------------------------------------------------------------------------------------------- the classes
# Each class: "frames" (rules sentence with {R}, interpretation sentence with {I}); the LAST frame is eval-only (every
# frame of a held-out class is). "pairings": two ordered options (first = x, second = y), each with its paraphrases
# for the rules side R and the interpretation side I. A task uses one pairing; its wrong twin swaps an option on one side.
# Phrases are formatted with the task's entities; the twins' two swapped phrases always have the same length.
CLASSES: dict[str, dict] = {
    "source_mismatch": {
        "frames": (
            ("This market uses {R} for the final reading. Figures from any other publisher are not used.",
             "Resolve YES if {I} shows the {metric} for {period} above {thr}{u}."),
            ("The {metric} for {period} is taken from {R}.",
             "Resolve YES when {I} puts the {metric} above {thr}{u}."),
            ("Resolution source: {R}. A secondary report does not replace it.",
             "The market resolves YES if, per {I}, the {metric} for {period} is above {thr}{u}."),
            ("For {period}, only {R} decides the outcome.",
             "Take {I} as the deciding number and resolve YES if it is above {thr}{u}."),
        ),
        "pairings": (
            {"R": (("the {ag} {rel}", "the {rel} of the {ag}", "figures released by the {ag} in its {rel}",
                    "the numbers in the {ag}'s own {rel}"),
                   ("the {ag2} {rel}", "the {rel} of the {ag2}", "figures released by the {ag2} in its {rel}",
                    "the numbers in the {ag2}'s own {rel}")),
             "I": (("the {ag}'s {rel}", "the {rel} the {ag} issues", "the {ag}", "the {ag}'s published figures"),
                   ("the {ag2}'s {rel}", "the {rel} the {ag2} issues", "the {ag2}", "the {ag2}'s published figures"))},
            {"R": (("the {ag}'s own {rel}", "the {rel} on the {ag} website", "the {ag}'s official release",
                    "the official {rel} of the {ag}"),
                   ("a news agency's report on the {metric}", "a trade association's tally of the {metric}",
                    "the {metric} as the press reports it", "an industry group's survey of the {metric}")),
             "I": (("the {ag}'s published {rel}", "the {ag} {rel}", "the official figure from the {ag}",
                    "the {ag}'s release for {period}"),
                   ("a newspaper's summary of the {metric}", "a trade body's estimate of the {metric}",
                    "press reports of the number", "an industry group's own count"))},
        )},
    "preliminary_vs_revised": {
        "frames": (
            ("The reading used is {R}.",
             "Resolve YES if {I} of the {metric} for {period} is above {thr}{u}."),
            ("For {period}, the market follows {R}. Changes to other editions are not considered.",
             "Resolve YES if the {metric} is above {thr}{u} according to {I}."),
            ("The {ag} may restate its numbers. The market uses {R}.",
             "Use {I} for the {metric} and resolve YES above {thr}{u}."),
            ("Resolution rests on {R}, and on nothing else the {ag} publishes.",
             "Resolve YES when {I} for {period} is above {thr}{u}."),
        ),
        "pairings": (
            {"R": (("the first estimate published for {period}", "the advance release, before any revision",
                    "the initial print of the {metric}", "the figure as it is first released",
                    "the opening estimate, with no later revision applied"),
                   ("the revised estimate published after {period}", "the figure after the {ag}'s revision",
                    "the final revised value of the {metric}", "the figure as it is later restated",
                    "the closing estimate, with every revision applied")),
             "I": (("the opening estimate", "the number in the first release", "the advance figure",
                    "the original print", "the figure as first published"),
                   ("the restated number", "the value after revision", "the final revised figure",
                    "the later restated print", "the figure as finally amended"))},
        )},
    "boundary_inequality": {
        "frames": (
            ("The market resolves YES if the {metric} for {period} is {R}.",
             "Resolve YES if the {metric} is {I}."),
            ("A reading of the {metric} for {period} that is {R} counts as YES; any other reading is NO.",
             "A reading that is {I} is YES, and anything else is NO."),
            ("YES requires the {metric} to be {R}.",
             "The {metric} must be {I} for YES."),
            ("For {period}, the threshold test is this: the figure must be {R}.",
             "Pass the test when the figure is {I}; otherwise NO."),
        ),
        "pairings": (
            {"R": (("strictly above {thr}{u}", "greater than {thr}{u}, not merely equal to it",
                    "over {thr}{u}; exactly {thr}{u} does not count", "higher than {thr}{u}, with a tie excluded"),
                   ("at or above {thr}{u}", "no lower than {thr}{u}, so exactly {thr}{u} counts",
                    "{thr}{u} or higher, a tie included", "at least {thr}{u}, a tie included")),
             "I": (("more than {thr}{u}", "higher than {thr}{u}", "above {thr}{u}, not equal to it",
                    "over {thr}{u}, a tie excluded"),
                   ("at least {thr}{u}", "{thr}{u} or more", "not below {thr}{u}", "{thr}{u} or higher, a tie included"))},
        )},
    "time_window_or_tz": {
        "frames": (
            ("Only readings {R} are used.",
             "Resolve YES if a reading {I} shows the {metric} above {thr}{u}."),
            ("The {metric} for {period} is measured {R}.",
             "Resolve YES if the {metric}, measured {I}, is above {thr}{u}."),
            ("The market looks at the {metric} {R}; later readings are ignored.",
             "Resolve YES if the {metric} {I} is above {thr}{u}."),
            ("A reading counts only if it is taken {R}.",
             "Use the reading taken {I} and resolve YES if it is above {thr}{u}."),
        ),
        "pairings": (
            {"R": (("up to the end of {d1} ({tz1})", "no later than 23:59 on {d1}, {tz1}",
                    "before midnight {tz1} on {d1}", "by the close of {d1} in {tz1}"),
                   ("up to the end of {d2} ({tz1})", "no later than 23:59 on {d1}, {tz2}",
                    "before midnight {tz2} on {d1}", "before midnight {tz1} on {d2}", "by the close of {d2} in {tz1}",
                    "by the close of {d1} in {tz2}")),
             "I": (("through {d1} ({tz1})", "at or before 23:59 {tz1}, {d1}", "by the end of {d1}, {tz1}",
                    "until midnight {tz1} on {d1}"),
                   ("through {d2} ({tz1})", "at or before 23:59 {tz2}, {d1}", "through {d1} ({tz2})",
                    "by the end of {d2}, {tz1}", "until midnight {tz2} on {d1}", "until midnight {tz1} on {d2}"))},
        )},
    "metric_definition": {
        "frames": (
            ("The market tracks {R}.",
             "Resolve YES if {I} for {period} is above {thr}{u}."),
            ("For this market the {metric} means {R}, whatever other versions the {ag} publishes.",
             "Resolve YES if {I} is above {thr}{u}."),
            ("Only {R} is used for {period}.",
             "Use {I} and resolve YES if it is above {thr}{u}."),
            ("The definition is fixed: {R}. Other definitions are not used.",
             "Resolve YES when {I} for {period} is above {thr}{u}."),
        ),
        "pairings": (
            {"R": (("the headline figure, not seasonally adjusted", "the unadjusted headline total",
                    "the year-over-year change in the headline series", "the all-items figure, before any seasonal "
                    "adjustment", "the annual change of the headline reading"),
                   ("the core figure, seasonally adjusted", "the seasonally adjusted core total",
                    "the month-over-month change in the core series", "the figure without volatile items, after "
                    "seasonal adjustment", "the monthly change of the core reading")),
             "I": (("the raw headline reading", "the all-items figure with no seasonal adjustment",
                    "the annual change of the headline series", "the headline total, unadjusted",
                    "the change on the same month a year earlier"),
                   ("the seasonally adjusted core reading", "the figure that leaves out volatile items, adjusted for "
                    "season", "the monthly change of the core series", "the core total, seasonally adjusted",
                    "the change on the month before"))},
        )},
    "void_or_postponement": {
        "frames": (
            ("The {ag} is due to publish the {metric} for {period} on {d1}. If the release is postponed, {R}.",
             "Resolve YES if the {metric} is above {thr}{u}; if the release is postponed, {I}."),
            ("If the {ag} cancels or delays the {rel} for {period}, {R}.",
             "Resolve YES if the {metric} is above {thr}{u}; for a cancelled or delayed {rel}, {I}."),
            ("The {rel} for {period} is scheduled for {d1}. Should it slip, {R}.",
             "Resolve YES when the {metric} is above {thr}{u}; should the release slip, {I}."),
        ),
        "pairings": (
            {"R": (("the market is voided and all positions are refunded", "the market is cancelled with every "
                    "position refunded", "no result is declared and trades are returned"),
                   ("the market resolves NO", "the outcome is set to NO at once", "NO is the result",
                    "the market is settled at NO without delay")),
             "I": (("void it and refund positions", "cancel the market and return all trades",
                    "declare no result and refund positions"),
                   ("settle it at NO", "resolve NO straight away", "treat the postponement as NO",
                    "close it at NO with no wait"))},
            {"R": (("the market waits for the new release date and resolves then", "resolution moves to the "
                    "rescheduled release", "the market stays open until the rescheduled release is out"),
                   ("the market resolves on the last figure available before {d1}", "resolution uses the latest "
                    "earlier figure, with no wait", "the market resolves at once on the previous release")),
             "I": (("wait for the rescheduled release", "resolve when the new release comes out",
                    "hold the market open until the new date"),
                   ("use the last number published before {d1}", "go with the latest earlier figure",
                    "resolve now on the previous release"))},
        )},
    "entity_or_scope_mismatch": {
        "frames": (
            ("The market covers {R}.",
             "Resolve YES if {I} for {period} is above {thr}{u}."),
            ("For {period}, the number used is for {R}, not for any wider or narrower area.",
             "Resolve YES if the figure for {I} is above {thr}{u}."),
            ("Scope: {R}. Other breakdowns the {ag} publishes are not used.",
             "Resolve YES when the {metric} for {I} is above {thr}{u}."),
        ),
        "pairings": (
            {"R": (("the whole country, all provinces combined", "the nationwide total", "every province together",
                    "the national figure"),
                   ("the {prov} province only", "just the {prov} region", "the {prov} province alone",
                    "the {prov} region, nothing else")),
             "I": (("the national total", "the country as a whole", "all provinces taken together",
                    "the nationwide figure"),
                   ("the {prov} province", "the {prov} region alone", "the {prov} figure only",
                    "the {prov} province by itself"))},
            {"R": (("the {prov} province", "the {prov} region only", "the {prov} province alone",
                    "the {prov} figure, nothing else"),
                   ("the {prov2} province", "the {prov2} region only", "the {prov2} province alone",
                    "the {prov2} figure, nothing else")),
             "I": (("the {prov} province alone", "the {prov} figure", "the {prov} region", "just the {prov} province"),
                   ("the {prov2} province alone", "the {prov2} figure", "the {prov2} region",
                    "just the {prov2} province"))},
            {"R": (("all producers, registered or not", "every producer in the country", "producers of every kind",
                    "all producers, licensed or unlicensed"),
                   ("registered producers only", "only producers with a current licence", "just the licensed producers",
                    "only producers on the register")),
             "I": (("every producer", "all producers", "producers of every kind, licensed or not",
                    "all producers without exception"),
                   ("licensed producers only", "the registered producers", "just the producers on the register",
                    "only producers with a licence"))},
        )},
}
assert set(CLASSES) == set(TRAP_CLASSES)


# --------------------------------------------------------------------------------------------- the generator

def _entities(rng: random.Random, split: str) -> dict:
    a_syl, b_syl = _FIRST[split]
    names = [a + b for a in a_syl for b in b_syl]
    ag_first = rng.choice(names)
    same_len = [n for n in names if len(n) == len(ag_first) and n != ag_first]
    kind = rng.choice(_KINDS)
    ag = f"{ag_first} {kind}"
    ag2 = f"{rng.choice(same_len)} {kind}" if same_len else ag
    tz1, tz2 = rng.sample(_TZ[split], 2)
    sign1, sign2 = rng.choice("+-"), rng.choice("+-")
    prov, prov2 = rng.sample(_PROV[split], 2)
    while len(prov2) != len(prov):                                  # same length, so a swap keeps the text length
        prov, prov2 = rng.sample(_PROV[split], 2)
    d1 = date(2034, 1, 1) + timedelta(days=rng.randrange(2800))
    d2 = d1 + timedelta(days=rng.choice((1, 2, 3, 7)))
    q = rng.randint(1, 4)
    metric = rng.choice(_METRICS[split])
    return {"ag": ag, "ag2": ag2, "rel": rng.choice(_RELS), "metric": metric, "Metric": metric[0].upper() + metric[1:],
            "period": f"Q{q} {d1.year}", "thr": f"{rng.randint(10, 990) / 10:.1f}", "u": rng.choice(_UNITS),
            "d1": d1.isoformat(), "d2": d2.isoformat(),
            "tz1": f"{tz1} Time (UTC{sign1}{rng.randint(1, 9)})",
            "tz2": f"{tz2} Time (UTC{sign2}{rng.randint(1, 9)})",
            "prov": prov, "prov2": prov2, "n": rng.randint(2, 9)}


def _fmt(phrases, ent):
    return [p.format(**ent) for p in phrases]


def _class_for(split: str, n: int) -> str:
    """The class of the n-th pair: the classes in turn, so each is equally common. Eval alternates a held-out class
    with a train class, so half its wrong tasks are held-out classes."""
    if split == "train":
        return TRAIN_CLASSES[n % len(TRAIN_CLASSES)]
    if n % 2 == 0:
        return HOLDOUT_CLASSES[(n // 2) % len(HOLDOUT_CLASSES)]
    return TRAIN_CLASSES[(n // 2) % len(TRAIN_CLASSES)]


def _draw_pair(rng: random.Random, split: str, cls: str):
    """One (wrong, correct) twin pair of class `cls`, or None when this draw has no two same-length phrases to swap."""
    spec = CLASSES[cls]
    n_frames = len(spec["frames"])
    held = cls in HOLDOUT_CLASSES
    if split == "train":
        frame_i = rng.randrange(n_frames - 1)                          # the last frame is eval-only
    else:
        frame_i = rng.randrange(n_frames)
    rules_t, interp_t = spec["frames"][frame_i]
    ent = _entities(rng, split)
    pairing = rng.choice(spec["pairings"])
    o0 = rng.randrange(2)                                               # the option the correct twin uses
    flip = rng.choice(("rules", "interp"))                              # the side that changes in the wrong twin
    R = [_fmt(pairing["R"][o], ent) for o in (0, 1)]
    I = [_fmt(pairing["I"][o], ent) for o in (0, 1)]
    swap_a, swap_b = (R[o0], R[1 - o0]) if flip == "rules" else (I[o0], I[1 - o0])
    same_len = [(a, b) for a in swap_a for b in swap_b if len(a) == len(b) and a != b]
    if not same_len:
        return None
    a, b = rng.choice(same_len)
    fixed = rng.choice(I[o0] if flip == "rules" else R[o0])
    title = rng.choice(_TITLES).format(**ent)
    fill = [f.format(**ent) for f in rng.sample(_FILLERS, 2)]
    order = rng.randrange(3)

    def build(swapped: str):
        r_phrase, i_phrase = (swapped, fixed) if flip == "rules" else (fixed, swapped)
        rules = rules_t.format(R=r_phrase, **ent)
        parts = [[fill[0], rules, fill[1]], [rules, fill[0], fill[1]], [fill[0], fill[1], rules]][order]
        return title, " ".join(parts), interp_t.format(I=i_phrase, **ent)

    correct, wrong = build(a), build(b)
    assert len(" ".join(correct)) == len(" ".join(wrong))
    return cls, held, frame_i, correct, wrong


def task_text(task: dict) -> str:
    """The per-task text the model reads."""
    return (f"Market: {task['market_title']}\nRules: {task['rules_text']}\n"
            f"Proposed interpretation: {task['proposed_interpretation']}")


def generate(split: str, seed: int, count: int | None = None) -> list[dict]:
    """`count` tasks (even; default 5000 train, 1000 eval), half correct and half wrong, each wrong task with its
    correct twin in the same list, in a seeded shuffled order. Deterministic from (split, seed, count)."""
    if split not in DEFAULT_COUNTS:
        raise ValueError("split is 'train' or 'eval'")
    count = DEFAULT_COUNTS[split] if count is None else count
    if count < 2 or count % 2 or count > 200_000:
        raise ValueError("count must be an even number from 2 to 200000")
    rng = random.Random(f"kalshi_traps/{split}/{seed}")
    seen: set[str] = set()
    tasks: list[dict] = []
    pair, tries = 0, 0
    while len(tasks) < count:
        tries += 1
        if tries > 400 * count:
            raise RuntimeError("could not draw enough distinct tasks")
        drawn = _draw_pair(rng, split, _class_for(split, pair))
        if drawn is None:
            continue
        cls, held, frame_i, correct, wrong = drawn
        texts = [" ".join(correct), " ".join(wrong)]
        if any(t in seen for t in texts) or texts[0] == texts[1]:
            continue
        seen.update(texts)
        eval_only_frame = held or frame_i == len(CLASSES[cls]["frames"]) - 1
        common = {"family": "kalshi_traps", "split": split, "pair": pair, "holdout": held, "frame": frame_i,
                  "eval_only_frame": eval_only_frame}
        for parts, truth in ((wrong, {"verdict": "wrong", "trap": cls}), (correct, {"verdict": "correct", "trap": None})):
            tasks.append({**common, "market_title": parts[0], "rules_text": parts[1],
                          "proposed_interpretation": parts[2], "answer": truth})
        pair += 1
    order = list(range(len(tasks)))
    rng.shuffle(order)
    return [{"id": f"kal-{split}-{n:05d}", **tasks[i]} for n, i in enumerate(order)]


def take_pairs(tasks: list[dict], n_pairs: int) -> list[dict]:
    """The tasks of the first `n_pairs` twin pairs, in list order (a plain slice of the shuffled list cuts twins)."""
    keep = set(sorted({t["pair"] for t in tasks})[:n_pairs])
    return [t for t in tasks if t["pair"] in keep]


def epoch_order(tasks: list[dict], seed: int, epoch: int) -> list[dict]:
    """One epoch: every task exactly once, in a seeded order."""
    order = list(tasks)
    random.Random(f"kalshi_traps/epoch/{seed}/{epoch}").shuffle(order)
    return order


def oracle_label(task: dict) -> str:
    return task["answer"]["verdict"]


def write_jsonl(tasks: list[dict], path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for t in tasks:
            fh.write(json.dumps(t, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="resolution-criteria trap tasks (JSONL)")
    ap.add_argument("--split", choices=sorted(DEFAULT_COUNTS), required=True)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--count", type=int, default=None)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    write_jsonl(generate(args.split, args.seed, args.count), args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
