"""The C1 gym's first task family: the point-in-time (look-ahead) auditor.

Each task is a short proposed trading rule on a made-up market, written as a spec or as prose, one labelled step per
field. Half the tasks are clean. The other half are leaky: exactly one step uses information that would not have been
available when the decision or the fill happens. Every leaky task has a clean twin that differs only in that one
step's detail: same fields, same order, same parameter draw, same wording in every other step. The two wordings of
that one step may use different parameters (a leaky one can name "the whole 2005-2012 sample", which the clean one
has no use for), so the leaky step is the only text that differs.

The model answers with exactly one JSON object:

    {"verdict": "clean" | "leaky", "mechanism": <one of MECHANISMS> | null, "where": <one of FIELDS> | null}

Reward (`grade_answer`), no partial credit for form:
    +1  the right verdict; when leaky, also the exact mechanism and the exact field
    -1  a missed leak (said clean on a leaky task) or a false flag (said leaky on a clean task)
     0  a leaky task flagged as leaky with the wrong mechanism or field; an invalid answer; a timeout

Splits. HOLDOUT_MECHANISMS (4 of the 17 mechanisms, 23.5%, the nearest whole number to a quarter; fixed by name below)
never appear as a leak in the train split. The eval
split draws half its leaks from them and half from the rest. A task's clean twin decides its split by a hash, so no
task, not even with the ticker and rule name blanked out, is in both splits. Train and eval also use disjoint tickers.
Within one generated list no prompt repeats, so one pass over it (an epoch) never repeats a task.

The prompt never holds the answer: the per-task text names no mechanism, never says clean or leaky, and the guide
appended to every prompt is the same text for every task of a split. The TRAIN guide lists the train mechanisms only,
so no held-out name or meaning is in any train prompt; the EVAL guide lists all 17.

    python pit_audit.py --split train --seed 0 --count 5000 --out train.jsonl

Nothing here reads the repository's data or any market figure; every number is from the seeded draw.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

FIELDS = ("calibration", "data", "entry", "features", "filters", "model", "prices", "signal", "target", "universe",
          "validation")

# mechanism -> fields it can sit in, and (leaky, clean) detail pairs. Both wordings are formatted with the same draw
# of parameters, but each may use only some of them; every placeholder is one `_params` makes.
_MECH: dict[str, tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = {
    "signal_bar_close_entry": (("entry",), (
        ("The order fills at the close of the same {bar} bar whose close produces the signal.",
         "The order fills at the open of the {bar} bar after the one whose close produces the signal."),
        ("Each trade is entered at the {bar} bar's closing price, the same close the signal is computed from.",
         "Each trade is entered at the next {bar} bar's opening price, after the close the signal is computed from."),
        ("Fills are assumed at the closing auction of the session whose closing price sets the signal.",
         "Fills are assumed at the opening auction of the session after the one whose closing price sets the signal."),
    )),
    "centered_window": (("features", "signal"), (
        ("The {feat} input is a {w}-bar rolling mean centred on each bar, {h} bars before it and {h} after it.",
         "The {feat} input is a {w}-bar rolling mean of the {w} bars ending at each bar."),
        ("The trend line is a rolling median of length {w} computed with center=True.",
         "The trend line is a rolling median of length {w} computed with center=False."),
        ("Each bar's {feat} is compared with a band built from the {h} bars on each side of it.",
         "Each bar's {feat} is compared with a band built from the {w2} bars before it."),
    )),
    "full_sample_normalization": (("features", "signal"), (
        ("The {feat} input is z-scored with the mean and standard deviation of the whole {y0}-{y1} sample.",
         "The {feat} input is z-scored with an expanding mean and standard deviation of the bars before each bar."),
        ("Scores are scaled to 0-1 with the minimum and maximum of {feat} over the entire dataset.",
         "Scores are scaled to 0-1 with the minimum and maximum of {feat} over the prior {w} bars."),
        ("The {feat} input is cut into deciles with break points computed once from all {y0}-{y1} observations.",
         "The {feat} input is cut into deciles with break points recomputed each month from observations already seen."),
    )),
    "back_adjusted_past_entry": (("prices",), (
        ("Past entry and stop levels are read from today's back-adjusted continuous price series.",
         "Past entry and stop levels are read from the prices as they printed on each trade date."),
        ("Historical breakout levels use split- and dividend-adjusted closes downloaded on {date}.",
         "Historical breakout levels use raw closes, with each adjustment factor applied only from its announcement."),
        ("The {n}-day high that triggers an entry is computed on the back-adjusted series as it stands at the end of "
         "the data.",
         "The {n}-day high that triggers an entry is computed on the series as it stood on each entry date."),
    )),
    "event_date_not_published_at": (("data",), (
        ("Quarterly {fund} figures are joined to prices on the fiscal period end date they describe.",
         "Quarterly {fund} figures are joined to prices on the timestamp they were published and used from the next bar."),
        ("Each {macro} release is attached to the bar of the reference period it describes.",
         "Each {macro} release is attached to the first bar after the moment it was released."),
        ("Earnings surprises are aligned on the date of the quarter they report.",
         "Earnings surprises are aligned on the announcement time, one bar later."),
    )),
    "roll_on_future_volume": (("prices",), (
        ("The continuous contract switches on the day the next contract's full-day volume first exceeds the front "
         "month's, from that day's open.",
         "The continuous contract switches on the day after the next contract's full-day volume first exceeds the "
         "front month's, from that day's open."),
        ("Roll dates are the days with the highest next-contract volume in each expiry cycle.",
         "Roll dates are fixed at {k} business days before each front-month expiry."),
        ("The front month each session is whichever contract ends up trading the most volume in that session.",
         "The front month each session is whichever contract traded the most volume in the previous session."),
    )),
    "backfill_or_forward_shift": (("data", "features"), (
        ("Missing {feat} values are filled backward from the next available observation (bfill).",
         "Missing {feat} values are filled forward from the last available observation (ffill)."),
        ("The {feat} series is joined to prices after shift(-{k}).",
         "The {feat} series is joined to prices after shift({k})."),
        ("Each bar takes the {feat} value of the nearest later timestamp in an as-of join.",
         "Each bar takes the {feat} value of the nearest earlier timestamp in an as-of join."),
    )),
    "skip_on_fill_print": (("entry", "filters"), (
        ("The take-or-skip decision is made from the price the fill itself prints: a trade is dropped when its own fill "
         "price lands more than {k} ticks beyond the trigger level.",
         "The take-or-skip decision is made from the last quote before the order is sent: a trade is dropped when "
         "that quote is more than {k} ticks beyond the trigger level."),
        ("An entry is cancelled once the {bar} bar it filled in prints a close below its fill price.",
         "An entry is cancelled before it is sent when the previous {bar} bar printed a close below the trigger "
         "price."),
        ("Whether to take the trade is decided from the fill bar's own price: the order is kept only if that bar "
         "moved in the trade's favour from its open to its fill.",
         "Whether to take the trade is decided from the prior bar's price: the order is kept only if that bar moved "
         "in the trade's favour from its open to its close."),
    )),
    "survivorship_universe": (("universe",), (
        ("The universe is the index's current constituents, applied to every year from {y0}.",
         "The universe is the index's constituents as of each rebalance date from {y0}, delisted names included."),
        ("Only names still listed at the end of the data are traded.",
         "Every name listed at each rebalance date is traded, including those delisted later."),
        ("Stocks are drawn from today's list of the {n} largest companies.",
         "Stocks are drawn from each month's list of the {n} largest companies at that time."),
    )),
    "threshold_tuned_on_test": (("calibration",), (
        ("The entry threshold is the value that gave the best Sharpe on the {y1} test window.",
         "The entry threshold is the value that gave the best Sharpe on the {y0}-{ym} training window, frozen before "
         "the {y1} test."),
        ("The look-back was picked by trying {n} values and keeping the one with the best out-of-sample result.",
         "The look-back was picked by trying {n} values on the in-sample period only, before any out-of-sample run."),
        ("The stop distance was set after looking at the drawdowns in the held-out period.",
         "The stop distance was set from drawdowns in the training period, before the held-out period was opened."),
    )),
    "future_bar_session_filter": (("filters",), (
        ("Sessions are skipped as unclosable when a later bar of the same session hits the price limit.",
         "Sessions are skipped as unclosable when the price limit was hit at or before the decision bar."),
        ("Days whose final {k} bars have no trades are removed before testing.",
         "Days whose opening {k} bars have no trades are skipped from the end of those bars on."),
        ("A session counts as tradable only if its closing volume ends up above {n} contracts.",
         "A session counts as tradable only if the previous session's closing volume was above {n} contracts."),
    )),
    "revised_data_vintage": (("data",), (
        ("{Macro} values come from the latest revised series.",
         "{Macro} values come from the first-release vintage as published on each date."),
        ("Company {fund} figures come from the current database, which stores restated numbers.",
         "Company {fund} figures come from point-in-time snapshots that keep the originally reported numbers."),
        ("The {macro} history is downloaded once today and used as is for every past date.",
         "The {macro} history is rebuilt from the vintage that was available on each past date."),
    )),
    "unpurged_label_overlap": (("validation", "calibration"), (
        ("Models are scored with shuffled {k}-fold cross-validation on bars labelled with {h}-bar forward returns.",
         "Models are scored with walk-forward folds on bars labelled with {h}-bar forward returns, with a {h}-bar gap "
         "before each test fold."),
        ("Training rows whose {h}-bar label window runs into the test period are kept.",
         "Training rows whose {h}-bar label window runs into the test period are dropped."),
        ("The train and test split is a random {p} percent of rows, with labels looking {h} bars ahead.",
         "The train and test split is by date at {y1}, with a {h}-bar purge and labels looking {h} bars ahead."),
    )),
    "full_sample_model_fit": (("model", "calibration"), (
        ("A GARCH(1,1) volatility model is fitted once on the whole {y0}-{y1} sample, then its forecasts are scored "
         "walk-forward.",
         "A GARCH(1,1) volatility model is refitted at each walk-forward step on the data before that step, then its "
         "forecasts are scored."),
        ("HAR coefficients are estimated on all available days and then used for every walk-forward forecast.",
         "HAR coefficients are re-estimated each month on the days before that month and used for that month's "
         "forecasts."),
        ("The {model} parameters come from one fit over the full dataset, test years included.",
         "The {model} parameters come from one fit over the training years only, test years excluded."),
    )),
    "target_misalignment": (("target", "validation"), (
        ("The volatility forecast made at the close of day t is scored against the realized volatility of day t.",
         "The volatility forecast made at the close of day t is scored against the realized volatility of day t+1."),
        ("Each {h}-bar-ahead forecast is compared with the realized variance of the {h} bars ending at the forecast "
         "bar.",
         "Each {h}-bar-ahead forecast is compared with the realized variance of the {h} bars starting after the "
         "forecast bar."),
        ("The prediction issued at the close of bar t is scored against the return of bar t itself.",
         "The prediction issued at the close of bar t is scored against the return of bar t+1."),
    )),
    "unclosed_bar_included": (("signal", "features", "data"), (
        ("The {cbar} reading uses the latest {cbar} candle, including the one still forming.",
         "The {cbar} reading uses the latest completed {cbar} candle, leaving out the one still forming."),
        ("Inputs are computed on every {cbar} bar the feed returns at decision time, the current open bar included.",
         "Inputs are computed on every {cbar} bar the feed returns at decision time, the current open bar dropped."),
        ("The {cbar} high and low of the current period are read as a finished bar while the period is still open.",
         "The {cbar} high and low of the previous, finished period are read as the latest bar."),
    )),
    "pre_release_rows_as_unseen": (("validation", "model"), (
        ("Forecasts from a pretrained foundation model are counted as out-of-sample skill over {y0}-{y1}, although "
         "its checkpoint was published in {yp}.",
         "Forecasts from a pretrained foundation model are counted as out-of-sample skill over {yp2}-{y1}, after its "
         "checkpoint was published in {yp}."),
        ("Every test row is scored with the pretrained checkpoint as unseen data, rows dated before its release "
         "included.",
         "Only test rows dated after the pretrained checkpoint's release are scored with it as unseen data."),
        ("The pretrained forecaster's skill is measured on the {y0}-{y1} archive, most of which predates the "
         "checkpoint's {yp} release.",
         "The pretrained forecaster's skill is measured on the {yp2}-{y1} archive, all of which postdates the "
         "checkpoint's {yp} release."),
    )),
}

MECHANISMS = tuple(sorted(_MECH))
# 25% of the mechanisms, fixed by name: never a leak in the train split, half the leaks in the eval split
HOLDOUT_MECHANISMS = ("centered_window", "revised_data_vintage", "roll_on_future_volume", "target_misalignment")
TRAIN_MECHANISMS = tuple(m for m in MECHANISMS if m not in HOLDOUT_MECHANISMS)
_FIELD_MECHS = {f: tuple(m for m in MECHANISMS if f in _MECH[m][0]) for f in FIELDS}

_MEANING = {
    "back_adjusted_past_entry": "past entry or stop levels read from a price series adjusted with later events",
    "backfill_or_forward_shift": "values filled or joined from later timestamps (backward fill, negative shift)",
    "centered_window": "a rolling window that reaches past the current bar",
    "event_date_not_published_at": "data joined on the date it describes rather than the time it became public",
    "full_sample_model_fit": "a model fitted on the whole sample, test period included, before it is scored",
    "full_sample_normalization": "scaling or ranking with statistics of the whole sample, future bars included",
    "future_bar_session_filter": "sessions kept or dropped by what happens later in (or at the end of) the session",
    "pre_release_rows_as_unseen": "a pretrained model scored as out-of-sample on rows from before its release",
    "revised_data_vintage": "revised or restated figures used where only the first release was known",
    "roll_on_future_volume": "a contract roll decided by volume not yet known when the roll is applied",
    "signal_bar_close_entry": "a fill at the very price that completes the bar the signal is computed from",
    "skip_on_fill_print": "a take-or-skip decision made from the price printed by the fill itself",
    "survivorship_universe": "a universe chosen with knowledge of which names survive",
    "target_misalignment": "a forecast scored against a target from the same period it was made in, not the next",
    "threshold_tuned_on_test": "a threshold or parameter chosen by looking at the test or held-out period",
    "unclosed_bar_included": "a still-open bar used as if it had finished",
    "unpurged_label_overlap": "a split where training labels overlap the test period",
}

# What call 2 of the decisions form shows the model for each mechanism. Written with words the task texts never use, so
# that sharing words with the question says nothing about which description fits (tests check this against every task
# text). _MEANING above is the plain-language list in the JSON-form guide.
DECISION_MEANING = {
    "back_adjusted_past_entry": "the bygone execution quotations are fetched from the ledger retroactively rewritten, reflecting subsequent corporate events",
    "backfill_or_forward_shift": "the datapoint is supplied from the successor instead of the predecessor, using reverse imputation, alternatively advancing offsets",
    "centered_window": "the smoothing span extends toward successors of the datapoint, besides predecessors",
    "event_date_not_published_at": "intelligence is tagged using the interval concerned, instead of the instant of disclosure",
    "full_sample_model_fit": "the weights are calibrated using the complete collection of datapoints, the evaluation stretch among them, preceding judgement",
    "full_sample_normalization": "the scaling is performed using summary statistics gathered across the complete corpus, successors among them",
    "future_bar_session_filter": "the periods of activity are retained, alternatively discarded, according to what transpires toward conclusion",
    "pre_release_rows_as_unseen": "the prebuilt predictor is awarded real forecasting ability regarding periods previously encountered",
    "revised_data_vintage": "the amended statistics replace the announcements of the instant",
    "roll_on_future_volume": "the switch of maturity is determined using turnover materialising afterwards",
    "signal_bar_close_entry": "the transaction executes at the very tick finishing the interval generating the stimulus",
    "skip_on_fill_print": "the proceed-or-abstain choice is derived using the tick produced from the execution",
    "survivorship_universe": "the roster of securities is chosen knowing the endurers",
    "target_misalignment": "the projection is judged versus the outcome from the very interval of issuance, not the following interval",
    "threshold_tuned_on_test": "the cutoff, hyperparameter is selected using inspection of the withheld evaluation stretch",
    "unclosed_bar_included": "the interval, not yet concluded, is handled like the complete interval",
    "unpurged_label_overlap": "the learning targets overlap the evaluation stretch, nothing buffering them",
}


def _guide(mechanisms: tuple[str, ...]) -> str:
    return (
        "Check the rule above for look-ahead: a step that uses information that would not have been available at the "
        "moment its decision or fill happens. A rule has at most one such step.\n"
        "Reply with exactly ONE JSON object and nothing else: no text before or after it. (A single ```json fence on "
        "its own lines around it is tolerated.) Standard JSON only. Exactly these three keys:\n"
        '  "verdict": "clean" when no step uses future information, "leaky" when one step does;\n'
        '  "mechanism": null when clean; when leaky, exactly one of these names:\n'
        + "".join(f"    {m}: {_MEANING[m]}\n" for m in mechanisms)
        + '  "where": null when clean; when leaky, the label of the step that leaks, one of: '
        + ", ".join(FIELDS) + ".\n"
        'Example of the form only: {"verdict": "...", "mechanism": ..., "where": ...}\n')


# the format guide of each split: train lists the train mechanisms only, eval lists all of them
PIT_GUIDES = {"train": _guide(TRAIN_MECHANISMS), "eval": _guide(MECHANISMS)}

TRAIN_TICKERS = tuple(f"SYN_{c}" for c in "ABCDEFGHIJKLMNOP")
EVAL_TICKERS = tuple(f"SYN_{c}" for c in "QRSTUVWXYZ")
DEFAULT_COUNTS = {"train": 5000, "eval": 1000}
MAX_ANSWER_BYTES = 512
_EVAL_BUCKET = 5            # a clean twin whose hash is 0 mod 5 belongs to eval, any other to train

_FEATS = ("volume", "realized volatility", "bid-ask spread", "order imbalance", "open interest", "funding rate",
          "overnight gap", "range")
_FUNDS = ("earnings", "revenue", "book value", "cash flow")
_MACROS = ("payrolls", "inflation", "retail sales", "industrial production", "GDP growth")
_BARS = ("daily", "hourly", "5-minute", "30-minute")
_CBARS = ("hourly", "daily", "4-hour", "15-minute")
_MODELS = ("HAR", "GARCH", "EWMA volatility", "regime-switching")
_IDEAS = (
    "buy when the {n}-bar {feat} signal rises above its recent range and hold for {k} bars",
    "sell short when the {feat} reading drops below its {w}-bar low",
    "scale exposure with a forecast of next-day {feat}",
    "rank the made-up names by {feat} each week and hold the top {k}",
    "fade moves larger than {k} standard deviations in the {feat} series",
    "trade the gap between two speeds of the {feat} trend, {h} and {w} bars",
    "go flat when forecast volatility for the next {h} bars is above its {n}-bar median",
)


def _load_grade():
    spec = importlib.util.spec_from_file_location("_gym_grade_for_pit", HERE / "grade.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_grade = _load_grade()


# ----------------------------------------------------------------------------------------------- generator

def _params(rng: random.Random) -> dict:
    h = rng.randint(2, 30)
    y0 = rng.randint(2000, 2012)
    ym = y0 + rng.randint(5, 8)
    y1 = ym + rng.randint(1, 3)
    yp = rng.randint(y0 + 2, y1 - 1)
    macro = rng.choice(_MACROS)
    return {"feat": rng.choice(_FEATS), "fund": rng.choice(_FUNDS), "macro": macro, "Macro": macro[0].upper() + macro[1:],
            "bar": rng.choice(_BARS), "cbar": rng.choice(_CBARS), "model": rng.choice(_MODELS),
            "h": h, "w": 2 * h + 1, "w2": 2 * h, "n": rng.choice((20, 50, 100, 200, 250, 500)), "k": rng.randint(2, 9),
            "p": rng.choice((20, 25, 30)), "y0": y0, "ym": ym, "y1": y1, "yp": yp, "yp2": yp + 1,
            "date": f"{y1 + 1}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"}


def _detail(rng: random.Random, mech: str) -> tuple[int, dict]:
    return rng.randrange(len(_MECH[mech][1])), _params(rng)


def _render(name: str, ticker: str, idea: str, form: str, steps: list[tuple[str, str]]) -> str:
    if form == "spec":
        body = "\n".join(f"  {f}: {s}" for f, s in steps)
        return f"Proposed rule\nname: {name}\nmarket: {ticker} (made up)\nidea: {idea}\nsteps:\n{body}"
    body = " ".join(f"[{f}] {s}" for f, s in steps)
    return f"Proposed rule {name} for the made-up market {ticker}. The idea: {idea}. {body}"


def _prompt(task_text: str, split: str) -> str:
    return f"{task_text}\n\n{PIT_GUIDES[split]}"


def _bucket(text: str) -> int:
    return int(hashlib.sha256(text.encode("utf-8")).hexdigest(), 16) % _EVAL_BUCKET


def _mechanism_for(split: str, n: int) -> str:
    """The leak mechanism of the n-th pair: the mechanisms in turn, so each is equally common. Eval alternates a
    held-out mechanism with a train one, so exactly half its leaks are held out."""
    if split == "train":
        return TRAIN_MECHANISMS[n % len(TRAIN_MECHANISMS)]
    if n % 2 == 0:
        return HOLDOUT_MECHANISMS[(n // 2) % len(HOLDOUT_MECHANISMS)]
    return TRAIN_MECHANISMS[(n // 2) % len(TRAIN_MECHANISMS)]


def _draw_pair(rng: random.Random, split: str, mech: str):
    """One (leaky, clean) twin pair of mechanism `mech`, or None when the clean twin hashes into the other split."""
    where = rng.choice(_MECH[mech][0])
    others = [f for f in FIELDS if f != where]
    fields = rng.sample(others, rng.randint(3, 6)) + [where]
    rng.shuffle(fields)
    clean_steps, leaky_steps = [], []
    for f in fields:
        m = mech if f == where else rng.choice(_FIELD_MECHS[f])
        i, p = _detail(rng, m)
        leak_t, clean_t = _MECH[m][1][i]
        clean_steps.append((f, clean_t.format(**p)))
        leaky_steps.append((f, (leak_t if f == where else clean_t).format(**p)))
    p = _params(rng)
    idea = rng.choice(_IDEAS).format(**p)
    form = rng.choice(("spec", "prose"))
    name = f"rule_{rng.randrange(36 ** 4):04x}"
    ticker = rng.choice(TRAIN_TICKERS if split == "train" else EVAL_TICKERS)
    blank = _render("<name>", "<ticker>", idea, form, clean_steps)       # the twin, ticker and name blanked
    if (_bucket(blank) == 0) != (split == "eval"):
        return None
    leaky = _render(name, ticker, idea, form, leaky_steps)
    clean = _render(name, ticker, idea, form, clean_steps)
    return mech, where, fields, leaky, clean, blank


def generate(split: str, seed: int, count: int | None = None) -> list[dict]:
    """`count` tasks (even; default 5000 train, 1000 eval), half clean and half leaky, each leaky task with its
    clean twin in the same list, in a seeded shuffled order. Deterministic from (split, seed, count)."""
    if split not in DEFAULT_COUNTS:
        raise ValueError("split is 'train' or 'eval'")
    count = DEFAULT_COUNTS[split] if count is None else count
    if count < 2 or count % 2 or count > 200_000:
        raise ValueError("count must be an even number from 2 to 200000")
    rng = random.Random(f"pit_audit/{split}/{seed}")
    seen: set[str] = set()
    tasks: list[dict] = []
    pair = 0
    tries = 0
    while len(tasks) < count:
        tries += 1
        if tries > 200 * count:
            raise RuntimeError("could not draw enough distinct tasks")
        drawn = _draw_pair(rng, split, _mechanism_for(split, pair))
        if drawn is None:
            continue
        mech, where, fields, leaky, clean, blank = drawn
        if leaky in seen or clean in seen or blank in seen:
            continue
        seen.update((leaky, clean, blank))
        common = {"family": "pit_audit", "split": split, "pair": pair, "fields": fields}
        tasks.append({**common, "prompt": _prompt(leaky, split), "holdout": mech in HOLDOUT_MECHANISMS,
                      "answer": {"verdict": "leaky", "mechanism": mech, "where": where}})
        tasks.append({**common, "prompt": _prompt(clean, split), "holdout": mech in HOLDOUT_MECHANISMS,
                      "answer": {"verdict": "clean", "mechanism": None, "where": None}})
        pair += 1
    order = list(range(len(tasks)))
    rng.shuffle(order)
    out = []
    for n, i in enumerate(order):
        out.append({"id": f"pit-{split}-{n:05d}", **tasks[i]})
    return out


def task_text(task: dict) -> str:
    """The per-task part of the prompt (the guide removed)."""
    return task["prompt"][:-len(PIT_GUIDES[task["split"]]) - 2]


def take_pairs(tasks: list[dict], n_pairs: int) -> list[dict]:
    """The tasks of the first `n_pairs` twin pairs (by pair number), in list order. Use this instead of `tasks[:n]`:
    the list is shuffled, so a plain slice cuts twins apart."""
    keep = set(sorted({t["pair"] for t in tasks})[:n_pairs])
    return [t for t in tasks if t["pair"] in keep]


def epoch_order(tasks: list[dict], seed: int, epoch: int) -> list[dict]:
    """One epoch: every task exactly once, in a seeded order."""
    order = list(tasks)
    random.Random(f"pit_audit/epoch/{seed}/{epoch}").shuffle(order)
    return order


# ------------------------------------------------------------------------------------------------- grading

def parse_answer(text: str) -> dict:
    """The answer as {"verdict", "mechanism", "where"}, or ValueError. Exactly one strict JSON object and nothing
    else (grade.extract_object), at most MAX_ANSWER_BYTES, exactly the three keys, values from the enums only."""
    if not isinstance(text, str):
        raise ValueError("the answer is text")
    if len(text.encode("utf-8", errors="replace")) > MAX_ANSWER_BYTES:
        raise ValueError(f"answer longer than {MAX_ANSWER_BYTES} bytes")
    obj = _grade.extract_object(text)
    if sorted(obj) != ["mechanism", "verdict", "where"]:
        raise ValueError("exactly the keys verdict, mechanism, where")
    v, m, w = obj["verdict"], obj["mechanism"], obj["where"]
    if v == "clean":
        if m is not None or w is not None:
            raise ValueError("a clean verdict has mechanism null and where null")
    elif v == "leaky":
        if not (isinstance(m, str) and m in MECHANISMS):
            raise ValueError("a leaky verdict names one mechanism from the list")
        if not (isinstance(w, str) and w in FIELDS):
            raise ValueError("a leaky verdict names one step label from the list")
    else:
        raise ValueError('verdict is "clean" or "leaky"')
    return {"verdict": v, "mechanism": m, "where": w}


def score(parsed: dict, truth: dict) -> float:
    if truth["verdict"] == "clean":
        return 1.0 if parsed["verdict"] == "clean" else -1.0            # a false flag on a clean twin
    if parsed["verdict"] == "clean":
        return -1.0                                                      # a missed leak
    return 1.0 if (parsed["mechanism"], parsed["where"]) == (truth["mechanism"], truth["where"]) else 0.0


def grade_answer(text: str, task: dict, *, timed_out: bool = False, parser=None) -> dict:
    """{"reward", "valid", "error"}. Never raises for a bad answer. A timeout (the caller's, or a GradeTimeout or
    TimeoutError raised while grading) is reward 0, never a partial one. `parser` (default parse_answer) turns the
    raw answer into {"verdict", "mechanism", "where"} or raises ValueError; another answer format only swaps it."""
    if timed_out:
        return {"reward": 0.0, "valid": False, "error": "timed out"}
    try:
        parsed = (parser or parse_answer)(text)
    except (_grade.GradeTimeout, TimeoutError):
        return {"reward": 0.0, "valid": False, "error": "timed out"}
    except (ValueError, TypeError, RecursionError) as exc:
        return {"reward": 0.0, "valid": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    return {"reward": score(parsed, task["answer"]), "valid": True, "error": None}


def oracle_answer(task: dict) -> str:
    return json.dumps(task["answer"])


def diversity_scaled(rewards: list[float], answers: list[str], tasks: list[dict]) -> list[float]:
    """Optional batch penalty. Samples whose answers are identical (after parsing; raw text when invalid) across
    prompts that need DIFFERENT answers ignored the prompt: their positive rewards are divided by the number of
    distinct right answers among those prompts. The same right answer to prompts that all need it (every clean task
    needs the same object) is not penalised; negative and zero rewards are left as they are."""
    if not (len(rewards) == len(answers) == len(tasks)):
        raise ValueError("rewards, answers and tasks must line up")
    def key(a):
        try:
            return json.dumps(parse_answer(a), sort_keys=True)
        except Exception:
            return "raw:" + str(a).strip()
    groups: dict[str, set[str]] = {}
    keys = [key(a) for a in answers]
    for k, t in zip(keys, tasks):
        groups.setdefault(k, set()).add(json.dumps(t["answer"], sort_keys=True))
    return [r / len(groups[k]) if r > 0 and len(groups[k]) > 1 else r for r, k in zip(rewards, keys)]


def write_jsonl(tasks: list[dict], path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for t in tasks:
            fh.write(json.dumps(t, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="point-in-time auditor tasks (JSONL)")
    ap.add_argument("--split", choices=sorted(DEFAULT_COUNTS), required=True)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--count", type=int, default=None)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    write_jsonl(generate(args.split, args.seed, args.count), args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
