"""Synthetic task prompts for the Tinker C0 gym.

Every prompt is built from a seeded random draw over made-up tickers (SYN_A ... SYN_L) and the rule library's own
parameters. Nothing here reads the repository's data, ledger, journal or any market figure: the only numbers in a
prompt are look-back windows and thresholds chosen by the seeded draw. The model's own invented prediction numbers
are never real.

    python gen_tasks.py --seed 7 --count 8 --out tasks.jsonl

Output: one JSON object per line: {"id", "prompt", "market", "rule", "params", "direction", "stop_loss_pct"}. `market` is the task's made-up ticker; the
grader can be told it (`grade.py --market`) to check that the answer stays on it.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

SYNTHETIC_TICKERS = tuple(f"SYN_{c}" for c in "ABCDEFGHIJKL")

# rule -> (plain description with {placeholders}, parameter draws). The windows stay inside the rule library's ranges
# (strategy.py _SCORE_PARAMS at the pinned sha). The description states the task in words only: it never names the
# rule, a parameter key or the JSON value (audit finding 3); FORMAT_GUIDE maps each score to its rule name.
_RULES = {
    "ma_cross": ("a score equal to the ratio of the {fast}-day average price to the {slow}-day average price, minus 1",
                 lambda r: (lambda f: {"fast": f, "slow": f * r.choice((3, 4, 5, 10))})(r.choice((5, 10, 20, 20, 25)))),
    "momentum": ("a score equal to the {lookback}-day rate of change (price / price {lookback} days ago - 1)",
                 lambda r: {"lookback": r.choice((20, 40, 60, 90, 126))}),
    "breakout": ("a score giving where the price sits inside its prior {lookback}-day high-low range (-1 at the low, "
                 "+1 at the high)",
                 lambda r: {"lookback": r.choice((20, 30, 55, 100))}),
    "reversion": ("a score equal to minus the volatility-scaled {lookback}-day move (high after a sharp fall)",
                  lambda r: {"lookback": r.choice((2, 3, 5, 10))}),
    "drift": ("a score equal to the mean daily log return over the last {window} days divided by its standard "
              "deviation",
              lambda r: {"window": r.choice((60, 120, 250))}),
}
_DIRECTIONS = ("long", "long", "short", "both")
_DIRECTION_WORDS = {"long": "taking only positions that gain when the price rises",
                    "short": "taking only positions that gain when the price falls",
                    "both": "taking positions on either side, as the score says"}
_STOPS = (0.05, 0.08, 0.10, 0.15)

FORMAT_GUIDE = """\
Reply with exactly ONE JSON object and nothing else: no text before or after it, no explanation. (A single
```json fence, its marks on their own lines, around it is tolerated; any other surrounding text scores 0.)
Use only standard JSON: no comments, no NaN, no Infinity. Plain text only: no control or invisible characters, no
line breaks inside a string, each string at most 500 characters, the whole answer at most 4096 bytes.
Top-level keys, all required, no others: "idea", "strategy", "prediction".
The reward is 1 only if every check passes AND the strategy matches the task: its ticker, rule, the rule parameters
the task states (and no others), direction and stop loss. Otherwise it is 0.

"idea": object with exactly these string keys, each a non-empty sentence or two:
  "idea" (the one-sentence research idea), "market" (the task's ticker), "rationale", "conditions" (when the idea
  should work), "falsifier" (an observation that would show the idea is wrong).

"strategy": object with keys "name", "version", "hypothesis", "market", "entry", and optionally "sizing", "risk".
  "name": lower_snake_case, starts with a letter, 3 to 41 characters of a-z, 0-9, underscore.
  "version": "MAJOR.MINOR.PATCH", for example "1.0.0".
  "hypothesis": a sentence of at least 4 words.
  "market": a list holding the task's ticker as the only entry.
  "entry": {"rule": <rule name>, <that rule's own parameters>, "enter": <number>, "exit": <number>,
            "direction": "long" | "short" | "both"}
     the position opens when the rule's score is at or above "enter" and closes when it is at or below "exit";
     "exit" must not be above "enter"; with direction "short" or "both", "exit" must be at least -"enter".
     direction: "long" takes only positions that gain when the price rises, "short" only ones that gain when it
     falls, "both" takes either side. Write it out.
     rules (score; parameters and ranges; the range "enter" and "exit" must lie in):
       ma_cross: fast-day average price / slow-day average price - 1; fast 2-252, slow 5-756; -1 to 2
       momentum: price / price lookback days ago - 1; lookback 5-756, skip 0-63; -1 to 5
       breakout: where the price sits in its prior lookback-day high-low range, -1 at the low to +1 at the high;
                 lookback 5-504; -1 to 1
       reversion: minus the volatility-scaled lookback-day move, high after a sharp fall; lookback 1-63,
                  vol_window 10-504; -10 to 10
       drift: mean daily log return over the last window days / its standard deviation; window 20-756,
              horizon 1-63; -10 to 10
  "sizing" (optional): {"rule": "equal"} or {"rule": "inverse_vol", "vol_window": 5-252, "position_vol": 0.001-0.2}.
  "risk" (optional): any of max_position_pct (0-1], max_open_positions (integer >= 1), max_gross (0-2],
     stop_loss_pct (0-1 or null), take_profit_pct (0-1 or null), max_holding_days (integer >= 1 or null).
     Write risk.stop_loss_pct out as a fraction: a stop loss of 10 percent is 0.1.

"prediction": object with the made-up expectation you would write down before any test. All numbers finite, none a
  true/false value: "annual_return" (-1 to 2), "win_rate" (above 0, below 1), "sharpe" (0 to 3),
  "fail_if_sharpe_below" (0 or more, below "sharpe"), "fail_if_drawdown_above" (0.02 to 0.35); optional "notes"
  (string) and "claim" ("edge" or "exposure"). The ticker is made up, so these numbers are your own guesses, not data.
"""


def make_task(rng: random.Random, index: int) -> dict:
    market = rng.choice(SYNTHETIC_TICKERS)
    rule = rng.choice(sorted(_RULES))
    text, draw = _RULES[rule]
    params = draw(rng)
    direction = rng.choice(_DIRECTIONS)
    stop = rng.choice(_STOPS)
    ask = (f"Propose a rule strategy on a made-up ticker {market} using {text.format(**params)}, "
           f"{_DIRECTION_WORDS[direction]}, with a stop loss of {round(stop * 100)} percent and a falsifiable "
           f"prediction.")
    return {"id": f"task-{index:04d}", "market": market, "rule": rule, "params": params, "direction": direction,
            "stop_loss_pct": stop, "prompt": f"{ask}\n\n{FORMAT_GUIDE}"}


def generate(seed: int, count: int) -> list[dict]:
    if count < 1 or count > 10_000:
        raise ValueError("count must be from 1 to 10000")
    rng = random.Random(seed)
    return [make_task(rng, i) for i in range(count)]


def write_jsonl(tasks: list[dict], path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for t in tasks:
            fh.write(json.dumps(t, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--count", type=int, default=8)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    write_jsonl(generate(args.seed, args.count), args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
