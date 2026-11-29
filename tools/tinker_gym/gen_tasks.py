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
# (strategy.py _SCORE_PARAMS at the pinned sha).
_RULES = {
    "ma_cross": ("a {fast}-day versus {slow}-day moving-average cross (score = fast average / slow average - 1)",
                 lambda r: (lambda f: {"fast": f, "slow": f * r.choice((3, 4, 5, 10))})(r.choice((5, 10, 20, 20, 25)))),
    "momentum": ("{lookback}-day price momentum (score = price / price {lookback} days ago - 1)",
                 lambda r: {"lookback": r.choice((20, 40, 60, 90, 126))}),
    "breakout": ("a {lookback}-day range breakout (score runs from -1 at a new low to +1 at a new high)",
                 lambda r: {"lookback": r.choice((20, 30, 55, 100))}),
    "reversion": ("a {lookback}-day mean reversion (score is high after a sharp fall)",
                  lambda r: {"lookback": r.choice((2, 3, 5, 10))}),
    "drift": ("trailing drift over a {window}-day window (score = mean log return / its standard deviation)",
              lambda r: {"window": r.choice((60, 120, 250))}),
}
_DIRECTIONS = ("long", "long", "short", "both")
_STOPS = (0.05, 0.08, 0.10, 0.15)

FORMAT_GUIDE = """\
Reply with exactly ONE JSON object and nothing else: no text before or after it, no explanation. (A single
```json fence around it is tolerated; any other surrounding text scores as a wrong shape.)
Use only standard JSON: no comments, no NaN, no Infinity.
Top-level keys, all required, no others: "idea", "strategy", "prediction".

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
     rule names and parameter ranges: ma_cross {fast 2-252, slow 5-756}; momentum {lookback 5-756, skip 0-63};
     breakout {lookback 5-504}; reversion {lookback 1-63, vol_window 10-504}; drift {window 20-756, horizon 1-63}.
  "sizing" (optional): {"rule": "equal"} or {"rule": "inverse_vol", "vol_window": 5-252, "position_vol": 0.001-0.2}.
  "risk" (optional): any of max_position_pct (0-1], max_open_positions (integer >= 1), max_gross (0-2],
     stop_loss_pct (0-1 or null), take_profit_pct (0-1 or null), max_holding_days (integer >= 1 or null).

"prediction": object with the made-up expectation you would write down before any test. All numbers finite, none a
  true/false value: "annual_return" (any number), "win_rate" (0 to 1), "sharpe" (any number),
  "fail_if_sharpe_below" (any number), "fail_if_drawdown_above" (above 0, at most 1); optional "notes" (string) and
  "claim" ("edge" or "exposure"). The ticker is made up, so these numbers are your own guesses, not data.
"""


def make_task(rng: random.Random, index: int) -> dict:
    market = rng.choice(SYNTHETIC_TICKERS)
    rule = rng.choice(sorted(_RULES))
    text, draw = _RULES[rule]
    params = draw(rng)
    direction = rng.choice(_DIRECTIONS)
    stop = rng.choice(_STOPS)
    ask = (f"Propose a rule strategy on a made-up ticker {market} using {text.format(**params)}, "
           f"trading {direction}, with a stop loss of {int(stop * 100)} percent and a falsifiable prediction. "
           f"The strategy's entry must use rule \"{rule}\" with exactly these parameters {json.dumps(params, sort_keys=True)}, "
           f"direction \"{direction}\", and its risk must set stop_loss_pct to {stop}.")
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
