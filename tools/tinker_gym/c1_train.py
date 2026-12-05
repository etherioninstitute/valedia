"""The C1 training driver: an attention-only rank-16 LoRA, trained with the cookbook's `recipes/decisions`
cross-entropy form on the gym's two task families (pit_audit = C1a, kalshi_traps = C1b). See C1_PLAN.md sections 2, 4
and "Carbon round 83".

    --mode dry     no client, no network. Builds both families' datasets, counts tokens (the bundled tokenizer if it
                   loads with the network blocked, else a chars/3.5 ESTIMATE, labelled), prints datums, tokens per
                   epoch and the projected cost per epoch for both model ids.
    --mode bench   the step-0 eval only, on the base model.
    --mode train   the step-0 bench, then training, then the final eval and the PASS/FAIL report.

Run it from ~/valedia-data/tinker_gym (see README.md), always with TINKER_TELEMETRY=0 in a scrubbed environment:

    env -i HOME="$HOME" PATH="$HOME/.local/bin:/usr/bin:/bin" TINKER_TELEMETRY=0 \
        uv run python <worktree>/tools/tinker_gym/c1_train.py --mode dry

Rails: it refuses to start unless TINKER_TELEMETRY is "0", the working folder is outside any git repository, and
TINKER_CREDENTIAL_CMD / TINKER_BASE_URL / TINKER_API_KEY are unset (train.preflight). It never reads or prints a
credential or an environment value (the SDK finds its own stored one under HOME). Every paid number is capped:
`--cost-cap-usd` (default 10, a run's cap above 25 refused at parse time; the owner's total over all runs, C1 and C2 together, is 45) is checked BEFORE each call against that call's projected
cost. Held-out classes never reach a train item, and no twin pair straddles train and eval (refused before any run
folder is made). tinker and tinker_cookbook are imported only inside the functions that need them.

Training form: one cross-entropy datum per item (`decision_choice_datums`), weight 1 on the single answer token (the
choice letter after `choice#`). Evaluation: one `sample(max_tokens=1)` per item with `target_prompt_logprobs` naming the
choice-letter tokens at the answer position, and a softmax over the labels (the cookbook's `sample_decision`). There is
no generated JSON and no format reward.

Outputs, in ~/valedia-data/tinker_gym/runs/<run-id>/: prereg.json (written BEFORE step 0), metrics.jsonl (one line per
eval point and one cost line per call), bench_step0.json, final.json, checkpoint_path.txt, train.log.

Exit codes: 0 done; 1 error; 2 refused (nothing was changed); 3 cost cap reached (final state written); 4 partly done (a
recovery command changed the ledger or moved the pin and then failed, or restore-from-pin finished but the folder gate is still
closed, or a paid run's close line landed but the backup or pin step after it failed: the message says exactly what changed).

Parked (known, not fixed here): a ledger line forged by someone who can already write the ledger, such as a $0 close
carrying a reservation's token, cancels that reservation. The billing reconcile is the backstop.
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import importlib.util
import json
import logging
import math
import os
import random
import re
import stat
import subprocess
import sys
import time
import traceback
import unicodedata
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
def canonical_home() -> Path:
    """The account's home from the passwd database, never from $HOME (changing $HOME must not move the ledger)."""
    import pwd
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


GYM_HOME = canonical_home() / "valedia-data" / "tinker_gym"
RUNS_DIR = GYM_HOME / "runs"
DOWNLOAD_ROOT = Path.home() / "valedia-data" / "tinker.noindex"

FREE_MODEL = "thinkingmachines/Inkling-2-Mini:peft:65536:free"
PAID_MODEL = "thinkingmachines/Inkling-2-Mini"

EXIT_OK, EXIT_ERROR, EXIT_REFUSED, EXIT_COST_CAP, EXIT_PARTIAL = 0, 1, 2, 3, 4
HARD_CAP_USD = 25.0                      # a --cost-cap-usd above this is refused at parse time (the ceiling of ONE run's cap; the owner's total over all runs is OWNER_C1_CAP_USD below)
DEFAULT_CAP_USD = 10.0
DEFAULT_STATE_TTL_HOURS = 48           # saved states and samplers expire after this (storage is billed per GB-hour)
MIN_PAID_CHECKPOINT_USD = 0.02          # a paid run may not lower the placeholder checkpoint price
MIN_PAID_UNMETERED_RESERVE_USD = 0.25   # ... nor the reserve for what the meter does not count
EXPORT_TTL_S = 3600
RESULT_TIMEOUT_S = 900.0
NLL_FLOOR = 1e-12                        # a probability below this counts as this in the mean NLL (finite JSON)
EVAL_CUSHION_USD = 1e-5                  # added to the reserve for the final eval: float drift must not trip the cap
OWNER_C1_CAP_USD = 45.0                 # the owner's total for C1 and C2 together: what the ledger counts as spent (a closed run at what it cost, every open reservation at its whole cap) + this run's cap may not pass it (not HARD_CAP_USD above, which is the ceiling of ONE run's cap)
DEFAULT_CHECKPOINT_USD = 0.02           # PLACEHOLDER per checkpoint: see the README (no published price)
DEFAULT_MAX_CHECKPOINTS, HARD_MAX_CHECKPOINTS = 30, 60
SAVES_PER_EVAL_POINT = 2                # save_state + save_weights_for_sampler
DEFAULT_UNMETERED_RESERVE_USD = 0.50    # held back for what the meter does not count (see the README)
LOGPROB_TOL = 1e-4                       # a logprob above this is not a logprob
REASONING_EFFORT = 0.0                   # decisions are rendered at thinking effort 0 (a direct answer), train and eval
C1_ADAPTER = {"rank": 16, "train_mlp": False, "train_attn": True, "train_unembed": False}
PARITY_LINE = "mini parity: NOT RUN (pending, owner step)"
CHARS_PER_TOKEN_ESTIMATE = 3.5           # the dry-mode fallback when no tokenizer loads offline

SLICE_A = "a_call1_indist"
SLICE_B = "b_call1_heldout"
SLICE_BC = "b_class_call1_heldout_class"     # part of b: items whose answer class is held out
SLICE_BF = "b_frame_call1_frame_only"        # part of b: train-class items in an eval-only phrasing frame
SLICE_C = "c_call2_unmixed"
SLICE_D = "d_call2_mixed_balanced"
SLICES = (SLICE_A, SLICE_B, SLICE_C, SLICE_D)
CALL1_SLICES = (SLICE_A, SLICE_B)
CALL2_SLICES = (SLICE_C, SLICE_D)

log = logging.getLogger("tinker_gym.c1")


# ---------------------------------------------------------------------------------------- sibling modules

def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_gym_c1drv_{name}", HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_MODS: dict[str, Any] = {}


def dec():
    """tools/tinker_gym/decisions.py (no tinker import in it)."""
    if "decisions" not in _MODS:
        _MODS["decisions"] = _load("decisions")
    return _MODS["decisions"]


def c0():
    """tools/tinker_gym/train.py: its preflight, git-repo test, throttled download and run-id check are reused."""
    if "train" not in _MODS:
        _MODS["train"] = _load("train")
    return _MODS["train"]


# ------------------------------------------------------------------------------------------ prices, cost

@dataclass(frozen=True)
class Price:
    """USD per 1,000,000 tokens."""
    prefill: float
    cached: float
    sample: float
    train: float


PRICES: dict[str, Price] = {
    PAID_MODEL: Price(prefill=0.15, cached=0.015, sample=0.50, train=0.75),
    FREE_MODEL: Price(prefill=0.0, cached=0.0, sample=0.0, train=0.0),
}


def price_for(model: str) -> Price:
    """The price row of a model id; an id that is not in PRICES is refused (ValueError)."""
    if model not in PRICES:
        raise ValueError(f"unknown model id {model!r}; known: {sorted(PRICES)}")
    return PRICES[model]


class CostCapReached(RuntimeError):
    """The next call would take the spend over the cap. Raised BEFORE the call is made."""


class CheckpointBudgetExceeded(RuntimeError):
    """A save would be more checkpoints than `--max-checkpoints` allows."""


class CostMeter:
    """Real token counts times the price, plus a flat charge per checkpoint. `charge` and `charge_checkpoint` are
    called before each call: they raise CostCapReached (and add nothing) when spent + this call's cost
    (+ `reserve_usd`) would pass the cap, so spent never exceeds the cap. Tokens are priced as uncached prefill (cache
    hits are not observable here, so this is the upper bound). Checkpoints are billed per checkpoint by the service
    (the SDK's CheckpointBillingEvent) at a price nobody publishes: `checkpoint_usd` is a conservative placeholder."""

    def __init__(self, price: Price, cap_usd: float, sink=None, checkpoint_usd: float = 0.0,
                 max_checkpoints: int | None = None):
        self.price, self.cap, self.spent, self.sink = price, float(cap_usd), 0.0, sink
        self.calls = 0
        self.checkpoint_usd, self.max_checkpoints, self.checkpoints = float(checkpoint_usd), max_checkpoints, 0

    def project(self, prefill: int = 0, sample: int = 0, train: int = 0) -> float:
        p = self.price
        return (prefill * p.prefill + sample * p.sample + train * p.train) / 1e6

    def _spend(self, call: str, cost: float, reserve_usd: float, **extra) -> float:
        if self.spent + cost + reserve_usd > self.cap:
            raise CostCapReached(f"{call}: spent {self.spent:.6f} + {cost:.6f} (+ reserve {reserve_usd:.6f}) "
                                 f"would pass the cap {self.cap:.2f}")
        self.spent += cost
        self.calls += 1
        if self.sink:
            self.sink({"kind": "cost", "call": call, "usd": cost, "spent_usd": self.spent, "cap_usd": self.cap, **extra})
        return cost

    def charge(self, call: str, *, prefill: int = 0, sample: int = 0, train: int = 0, reserve_usd: float = 0.0) -> float:
        return self._spend(call, self.project(prefill, sample, train), reserve_usd, prefill_tokens=prefill,
                           sample_tokens=sample, train_tokens=train)

    def charge_checkpoint(self, call: str, reserve_usd: float = 0.0) -> float:
        """Charged BEFORE a save_state, a sampler save or an export. Also enforces the checkpoint count budget."""
        if self.max_checkpoints is not None and self.checkpoints + 1 > self.max_checkpoints:
            raise CheckpointBudgetExceeded(f"{call}: checkpoint {self.checkpoints + 1} is over the budget of "
                                           f"{self.max_checkpoints}")
        cost = self._spend(call, self.checkpoint_usd, reserve_usd, checkpoint=self.checkpoints + 1)
        self.checkpoints += 1
        return cost


def projected_checkpoints(n_train_items: int, args) -> int:
    """The most checkpoints a train run can make: one eval point (state + sampler) per `--eval-every` steps of the
    planned steps, one more point's worth for the last step, and the export of `--download`."""
    steps = min(args.max_steps, args.epochs * math.ceil(n_train_items / args.batch_size))
    points = math.ceil(steps / args.eval_every)
    return points * SAVES_PER_EVAL_POINT + 1 + (1 if args.download else 0)


_URL = re.compile(r"https?://[^\s'\"<>)]*")
_QUERY = re.compile(r"\?[^\s'\"<>)]*")


def _safe_line(text) -> str:
    """A message on one line, whatever it holds: every control or non-printable character becomes a \\xNN escape (a last guard at
    the print sinks, after the names in it went through `_n`)."""
    return "".join(c if c.isprintable() else (f"\\x{ord(c):02x}" if ord(c) < 0x100 else f"\\u{ord(c):04x}") for c in str(text))


def scrub(text) -> str:
    """Text safe to write down: every URL and every `?query` removed (a signed download URL is a credential)."""
    return _QUERY.sub("?<scrubbed>", _URL.sub("<url>", str(text)))


def session_status(code: int, interrupted: bool = False) -> str:
    """What `ServiceClient.close(status)` accepts: success, errored or interrupted (never a free-form word)."""
    if interrupted or code == EXIT_COST_CAP:
        return "interrupted"
    return "success" if code == EXIT_OK else "errored"


class TrainingDiverged(RuntimeError):
    """A training step returned a NaN or infinite metric."""


def check_step_metrics(out: dict) -> None:
    """Raises TrainingDiverged on a non-finite number anywhere in a training step's returned metrics."""
    for k, v in (out or {}).items():
        try:
            x = float(v)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(x):
            raise TrainingDiverged(f"training metric {_n(k)} is {x}")


# --------------------------------------------------------------------------------------------- arguments

def _cap_type(text: str) -> float:
    try:
        v = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}")
    if not math.isfinite(v) or v <= 0:
        raise argparse.ArgumentTypeError("the cost cap must be a positive number")
    if v > HARD_CAP_USD:
        raise argparse.ArgumentTypeError(f"cost cap {v} is above the hard limit of {HARD_CAP_USD:g} USD: refused")
    return v


def _model_type(text: str) -> str:
    try:
        price_for(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc))
    return text


def _pos_int(text: str) -> int:
    try:
        v = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {text!r}")
    if v < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return v


def _even_count(text: str) -> int:
    v = _pos_int(text)
    if v < 2 or v % 2:
        raise argparse.ArgumentTypeError("a task count is an even number of at least 2 (twin pairs)")
    return v


def _frac(text: str) -> float:
    try:
        v = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}")
    if not math.isfinite(v) or not 0.0 <= v <= 1.0:
        raise argparse.ArgumentTypeError("a margin is a number in [0, 1]")
    return v


def _lr_type(text: str) -> float:
    try:
        v = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}")
    if not math.isfinite(v) or v <= 0:
        raise argparse.ArgumentTypeError("the learning rate must be finite and above 0")
    return v


def _margin_ba(text: str) -> float:
    v = _frac(text)
    if v < 0.05:
        raise argparse.ArgumentTypeError("--margin-heldout-ba may only be made stricter: at least 0.05")
    return v


def _margin_ff(text: str) -> float:
    v = _frac(text)
    if v > 0.02:
        raise argparse.ArgumentTypeError("--margin-false-flag may only be made stricter: at most 0.02")
    return v


def _usd(text: str) -> float:
    try:
        v = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}")
    if not math.isfinite(v) or v < 0:
        raise argparse.ArgumentTypeError("must be a finite number, 0 or more")
    return v


def _ttl_hours(text: str) -> float:
    v = _usd(text)
    if v < 1 or v > 168:
        raise argparse.ArgumentTypeError("the TTL is from 1 hour (the service's minimum) to 168 hours")
    return v


def _max_ckpt(text: str) -> int:
    v = _pos_int(text)
    if v > HARD_MAX_CHECKPOINTS:
        raise argparse.ArgumentTypeError(f"--max-checkpoints may not be above {HARD_MAX_CHECKPOINTS}")
    return v


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="C1: attention-only rank-16 LoRA on the decisions form (pit_audit + kalshi_traps)",
                                 epilog="exit codes: 0 done; 1 error; 2 refused (nothing was changed); 3 cost cap reached; "
                                        "4 partly done (a recovery command changed the ledger or moved the pin and then failed, or restore-from-pin finished "
                                        "but the folder gate is still closed, or a paid run's close line landed but its backup or pin step failed: read the message)")
    ap.add_argument("--mode", choices=("dry", "bench", "train", "clear-orphan", "adopt-folder", "restore-from-pin"), required=True,
                    help="clear-orphan --run-id X: recover a first paid run that stopped before it reserved; "
                         "adopt-folder --run-id X: record a run folder the ledger has no line for; "
                         "restore-from-pin: raise-only repair of a ledger the pin proves was cut (see README)")
    ap.add_argument("--base-model", type=_model_type, default=FREE_MODEL,
                    help=f"one of {sorted(PRICES)}; default the free id")
    ap.add_argument("--cost-cap-usd", type=_cap_type, default=DEFAULT_CAP_USD,
                    help=f"hard spend cap (default {DEFAULT_CAP_USD:g}); above {HARD_CAP_USD:g} is refused")
    ap.add_argument("--max-steps", type=_pos_int, default=500)
    ap.add_argument("--max-train-tokens", type=_pos_int, default=20_000_000)
    ap.add_argument("--epochs", type=int, choices=(1, 2), default=1, help="1 or 2 only")
    ap.add_argument("--batch-size", type=_pos_int, default=64)
    ap.add_argument("--lr", type=_lr_type, default=None, help="default: the cookbook's LoRA starting point for the model")
    ap.add_argument("--eval-every", type=_pos_int, default=50)
    ap.add_argument("--eval-n", type=_pos_int, default=200, help="eval items per slice per family (cost cap)")
    ap.add_argument("--train-count", type=_even_count, default=None, help="tasks per family (default 5000)")
    ap.add_argument("--eval-count", type=_even_count, default=None, help="tasks per family (default 1000)")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--run-id", default=None, help="default c1-YYYYMMDDx")
    ap.add_argument("--margin-heldout-ba", type=_margin_ba, default=0.05,
                    help="pass: held-out Call-1 BA >= base + this (stricter only: at least 0.05)")
    ap.add_argument("--margin-false-flag", type=_margin_ff, default=0.02,
                    help="pass: clean-twin false-flag rate <= base + this (stricter only: at most 0.02)")
    ap.add_argument("--unmetered-reserve-usd", type=_usd, default=DEFAULT_UNMETERED_RESERVE_USD,
                    help="kept out of the metered budget for calls the meter does not count (default 0.50)")
    ap.add_argument("--checkpoint-usd", type=_usd, default=DEFAULT_CHECKPOINT_USD,
                    help="charged through the meter before every checkpoint save and export. A placeholder: the service "
                         "bills checkpoints but publishes no price (default 0.02)")
    ap.add_argument("--max-checkpoints", type=_max_ckpt, default=DEFAULT_MAX_CHECKPOINTS,
                    help=f"hard budget of checkpoints (default {DEFAULT_MAX_CHECKPOINTS}, never above {HARD_MAX_CHECKPOINTS})")
    ap.add_argument("--spend-ledger", default=None,
                    help="where a FREE run logs its zero line. A paid run always uses the default ledger "
                         "(<runs dir>/spend_ledger.jsonl) and refuses this flag")
    ap.add_argument("--state-ttl-hours", type=_ttl_hours, default=DEFAULT_STATE_TTL_HOURS,
                    help="saved states and samplers expire after this many hours (default 48, 1 to 168); nothing "
                         "is deleted remotely")
    ap.add_argument("--download", action="store_true",
                    help="fetch the selected checkpoint into ~/valedia-data/tinker.noindex/<run-id>/ (<= 3 MB/s)")
    ap.add_argument("--max-download-mb", type=_pos_int, default=2048)
    return ap


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Bad arguments exit with code 2 (argparse): a run cap above 25 (HARD_CAP_USD), epochs other than 1 or 2, an unknown model id."""
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.mode in ("bench", "train") and is_paid(args.base_model) and args.checkpoint_usd < MIN_PAID_CHECKPOINT_USD:
        ap.error(f"--checkpoint-usd {args.checkpoint_usd} is below {MIN_PAID_CHECKPOINT_USD} on a paid model")
    if (args.mode in ("bench", "train") and is_paid(args.base_model)
            and args.unmetered_reserve_usd < MIN_PAID_UNMETERED_RESERVE_USD):
        ap.error(f"--unmetered-reserve-usd {args.unmetered_reserve_usd} is below {MIN_PAID_UNMETERED_RESERVE_USD} on a paid model")
    if args.mode == "train":                     # a hard checkpoint budget, from the planned run, before anything else
        n_items = 3 * (args.train_count or 5000)          # per family: call 1 = tasks, call 2 = the positive half
        need = projected_checkpoints(n_items, args)
        if need > args.max_checkpoints:
            ap.error(f"this run would make up to {need} checkpoints, over --max-checkpoints {args.max_checkpoints}: "
                     f"raise --eval-every or lower --max-steps/--epochs")
    return args


# ------------------------------------------------------------------------------------------ data and guards

FAMILIES = ("pit_audit", "kalshi_traps")


class LeakageError(ValueError):
    """The train/eval split is not clean: the run must not start."""


def build_data(seed: int, train_count: int | None = None, eval_count: int | None = None) -> dict:
    """{family: {"train": built, "eval": built}} from decisions.build."""
    d = dec()
    return {f: {"train": d.build(f, "train", seed, train_count), "eval": d.build(f, "eval", seed, eval_count)}
            for f in d.FAMILIES}


def check_leakage(data: dict) -> None:
    """Raises LeakageError (naming the item) unless the split is clean (Carbon round 83):

    * every item sits in the list of its own split and family; an item id or a question text is never in both splits;
    * every twin pair is whole inside its split: both call-1 items (one positive, one negative) in the same list. A pair
      with one half in train and the other in eval shows up here as a half-pair (or a third item in a pair);
    * every call-2 item's parent is a positive call-1 task of the same list;
    * a held-out class (leak mechanism / trap class) is never the answer or a choice of a train item, and no train item
      is marked held-out. (An eval class or family never appears in training answers.)"""
    d = dec()
    for name, parts in data.items():
        fam = d.family(name)
        held = set(fam.all_classes) - set(fam.train_classes)
        ids = {s: set() for s in ("train", "eval")}
        texts = {s: set() for s in ("train", "eval")}
        for split in ("train", "eval"):
            c1, c2 = parts[split]["call1"], parts[split]["call2"]
            for it in c1 + c2:
                if it["split"] != split:
                    raise LeakageError(f"{it['id']}: an item of split {it['split']!r} is in the {split} list")
                if it["family"] != name:
                    raise LeakageError(f"{it['id']}: family {it['family']!r} in the {name} data")
                ids[split].add(it["id"])
                texts[split].add(it["question"])
            by_pair: dict = {}
            for it in c1:
                by_pair.setdefault(it["pair"], []).append(it)
            for pair, members in sorted(by_pair.items()):
                labels = sorted(m["answer"] for m in members)
                if len(members) != 2 or labels != sorted([fam.negative, fam.positive]):
                    raise LeakageError(
                        f"{name}/{split}: twin pair {pair} is not whole in this list ({len(members)} items, "
                        f"answers {labels}): a twin straddles train and eval, or a half is missing")
            parents = {it["parent"] for it in c1 if it["answer"] == fam.positive}
            for it in c2:
                if it["parent"] not in parents:
                    raise LeakageError(f"{it['id']}: its parent task is not a positive call-1 task of the {split} list")
        if ids["train"] & ids["eval"]:
            raise LeakageError(f"{name}: item ids in both splits: {sorted(ids['train'] & ids['eval'])[:3]}")
        if texts["train"] & texts["eval"]:
            raise LeakageError(f"{name}: an identical question text is in both train and eval")
        for t in parts["train"]["tasks"]:
            if t.get("holdout") or t.get("eval_only_frame"):
                raise LeakageError(f"{t['id']}: a held-out class or eval-only phrasing frame in the train tasks")
        for it in parts["train"]["call1"] + parts["train"]["call2"]:
            if it["holdout"]:
                raise LeakageError(f"{it['id']}: a held-out item is in the train list")
            labels = {c[0] for c in it["choices"]}
            if it["answer"] in held or labels & held:
                raise LeakageError(f"{it['id']}: held-out class {sorted((labels | {it['answer']}) & held)} in a train item")


def eval_mixed_balanced(fam, items: list[dict], seed: int = 0) -> list[dict]:
    """The symmetric Call-2 diagnostic (Carbon r83): every item offers exactly 2 train classes and 2 held-out classes,
    the answer among them, its position cycling within the held-out-answer and the train-answer items. `decisions.py` has no such helper, so it is built
    here from the unmixed eval call-2 items (same task text); if decisions ever grows `eval_mixed_balanced`, that one
    is used."""
    d = dec()
    if hasattr(d, "eval_mixed_balanced"):
        return d.eval_mixed_balanced(fam, items, seed)
    held = [c for c in fam.all_classes if c not in fam.train_classes]
    train = list(fam.train_classes)
    if len(held) < 2 or len(train) < 2:
        raise ValueError(f"{fam.name}: need at least 2 train and 2 held-out classes")
    rng = random.Random(f"c1/mixed/{fam.name}/{seed}")
    seen: dict[str, int] = {"held": 0, "train": 0}
    out = []
    for it in sorted(items, key=lambda i: i["id"]):
        ans = it["answer"]
        if ans in held:
            h = [ans] + rng.sample([c for c in held if c != ans], 1)
            t = rng.sample(train, 2)
        else:
            t = [ans] + rng.sample([c for c in train if c != ans], 1)
            h = rng.sample(held, 2)
        rest = [c for c in h + t if c != ans]
        rng.shuffle(rest)
        group = "held" if ans in held else "train"      # the answer's slot cycles through each group in id order
        pos = seen[group] % 4
        seen[group] += 1
        rest.insert(pos, ans)
        out.append({**it, "id": f"{it['id']}/mix", "choices": [[c, fam.class_descriptions[c]] for c in rest]})
    return out


def is_heldout_task(task: dict) -> bool:
    """A task belongs to slice (b) when its answer class is held out OR it uses an eval-only phrasing frame (kalshi_traps
    sets `eval_only_frame`; pit_audit has no such flag, its only held-out marker is `holdout`)."""
    return bool(task.get("holdout")) or bool(task.get("eval_only_frame"))


def _take_pairs(items: list[dict], n_pairs: int | None) -> list[dict]:
    if not items:
        return []
    return dec().take_pairs(items, n_pairs if n_pairs is not None else len({i["pair"] for i in items}))


def build_eval_slices(data: dict, eval_n: int | None, seed: int = 0) -> dict[str, list[dict]]:
    """The four eval slices, `eval_n` items per family each (call-1 slices keep twin pairs whole):
    a in-distribution Call 1: neither a held-out class nor an eval-only phrasing frame;
    b held-out Call 1: a held-out class, or an eval-only frame (half of b from each group when both exist); each b item
    carries `b_group` "class" or "frame", and `evaluate_slices` reports b_class and b_frame beside the pooled b;
    c unmixed Call 2, half train-class answers and half held-out-class answers; d eval_mixed_balanced Call 2 on the
    same items. Raises ValueError unless every family is present in every slice, a and b hold both labels, b holds a
    held-out class, and c and d hold both answer groups."""
    d = dec()
    out: dict[str, list[dict]] = {s: [] for s in SLICES}
    for name in sorted(data):
        fam = d.family(name)
        tasks = {t["id"]: t for t in data[name]["eval"]["tasks"]}
        c1, c2 = data[name]["eval"]["call1"], data[name]["eval"]["call2"]
        held_classes = set(fam.all_classes) - set(fam.train_classes)
        k = (eval_n // 2) if eval_n else None                       # twin pairs per family and slice
        a_items = [i for i in c1 if not is_heldout_task(tasks[i["parent"]])]
        b_class = [i for i in c1 if tasks[i["parent"]].get("holdout")]
        b_frame = [i for i in c1 if is_heldout_task(tasks[i["parent"]]) and not tasks[i["parent"]].get("holdout")]
        out[SLICE_A] += [{**i, "slice": SLICE_A} for i in _take_pairs(a_items, k)]
        groups = [(g, kind) for g, kind in ((b_class, "class"), (b_frame, "frame")) if g]
        for n, (g, kind) in enumerate(groups):
            out[SLICE_B] += [{**i, "slice": SLICE_B, "b_group": kind} for i in _take_pairs(
                g, None if k is None else k // len(groups) + (1 if n < k % len(groups) else 0))]
        held2 = sorted((i for i in c2 if i["answer"] in held_classes), key=lambda i: (i["pair"], i["id"]))
        train2 = sorted((i for i in c2 if i["answer"] not in held_classes), key=lambda i: (i["pair"], i["id"]))
        half = None if eval_n is None else eval_n // 2
        part2 = (held2[:half] if half else held2) + (train2[:half] if half else train2)
        part2.sort(key=lambda i: (i["pair"], i["id"]))
        out[SLICE_C] += part2
        out[SLICE_D] += eval_mixed_balanced(fam, part2, seed)
        for slice_name in SLICES:                                    # N6: nothing may vanish from a slice
            mine = [i for i in out[slice_name] if i["family"] == name]
            if not mine:
                raise ValueError(f"eval slice {slice_name} has no {name} item")
            if slice_name in CALL1_SLICES and {i["answer"] for i in mine} != {fam.negative, fam.positive}:
                raise ValueError(f"eval slice {slice_name}/{name} lacks one of its two labels")
            if slice_name in CALL2_SLICES:
                if not any(i["answer"] in held_classes for i in mine) or not any(i["answer"] not in held_classes for i in mine):
                    raise ValueError(f"eval slice {slice_name}/{name} lacks train-class or held-out-class answers")
            if slice_name == SLICE_B and not any(tasks[i["parent"]].get("holdout") for i in mine):
                raise ValueError(f"eval slice b/{name} has no held-out-class item")
    return out


def train_items_of(data: dict) -> list[dict]:
    items = []
    for name in sorted(data):
        items += data[name]["train"]["call1"] + data[name]["train"]["call2"]
    return items


# ------------------------------------------------------------------------------------------- the codec

@dataclass
class Rendered:
    """One item as tokens: the prompt up to and including the answer-position placeholder, the position, and each
    label's answer token. `labels` is the choice order."""
    tokens: list
    choice_pos: int
    label_tokens: dict
    labels: list = field(default_factory=list)


def validate_rendered(r: Rendered) -> Rendered:
    """The answer position must be inside the prompt and every label must have exactly one answer token."""
    if not 1 <= r.choice_pos < len(r.tokens):
        raise ValueError(f"answer position {r.choice_pos} is outside a prompt of {len(r.tokens)} tokens")
    if len(r.labels) < 2 or len(set(r.labels)) != len(r.labels) or set(r.labels) != set(r.label_tokens):
        raise ValueError(f"labels {r.labels} do not match label tokens {sorted(r.label_tokens)}")
    return r


def checked_adapter(model: str) -> dict:
    """The create_lora_training_client keyword arguments, asserted BEFORE any client exists: the model id is the one
    being priced, and the adapter is exactly rank 16, attention only (no MLP, no unembed)."""
    kw = dec().lora_kwargs(model)
    if kw.get("base_model", model) != model:
        raise ValueError(f"adapter base_model {kw.get('base_model')!r} is not the run's model {model!r}")
    for key, want in C1_ADAPTER.items():
        if key not in kw or type(kw[key]) is not type(want) or kw[key] != want:
            raise ValueError(f"adapter.{key} must be {want!r}, got {kw.get(key)!r}")
    if set(kw) - set(C1_ADAPTER) - {"base_model"}:
        raise ValueError(f"unexpected adapter fields: {sorted(set(kw) - set(C1_ADAPTER) - {'base_model'})}")
    price_for(model)
    return kw


class CookbookCodec:
    """The real renderer: the cookbook's DecisionRenderer on the model's renderer (tml_v0 for Inkling, bundled
    h200k_base_chat tokenizer, no download), `effort` 0, `PrefixedChoiceRenderer` (`choice#A`...). One renderer for
    training and eval, so what is trained is what is scored."""

    def __init__(self, model: str):
        from tinker_cookbook import model_info, renderers
        from tinker_cookbook.recipes.decisions.decision import DecisionRenderer
        from tinker_cookbook.tokenizer_utils import get_tokenizer
        self.model = model
        self.tokenizer_name = model.split(":", 1)[0]
        self.renderer_name = model_info.get_recommended_renderer_name(model)
        self.effort = REASONING_EFFORT            # passed explicitly: tml_v0's own default is 0.9
        self.decision_renderer = DecisionRenderer(renderers.get_renderer(self.renderer_name, get_tokenizer(model)),
                                                  effort=self.effort)

    def render(self, item: dict) -> Rendered:
        r = self.decision_renderer.render(dec().to_cookbook_decision(item))
        return validate_rendered(Rendered(tokens=list(r.tokens), choice_pos=int(r.choice_pos),
                                          label_tokens=dict(r.label_tokens), labels=list(r.labels)))

    def train_datum(self, item: dict):
        """The cookbook's `decision_choice_datums` datum for one item: the answer label's token at the answer
        position, weight 1 there and 0 elsewhere."""
        from tinker_cookbook.recipes.decisions.train import decision_choice_datums
        return decision_choice_datums(self.decision_renderer, [(dec().to_cookbook_decision(item), item["answer"])])[0]

    def train_example(self, item: dict):
        """(datum, tokens to charge) from ONE rendering: the same datum `decision_choice_datums` builds (a test compares
        them tensor for tensor), and max(datum input length, rendered length) as the token count."""
        import tinker
        import torch
        from tinker_cookbook.supervised.common import datum_from_model_input_weights
        r = self.decision_renderer.render(dec().to_cookbook_decision(item))
        rendered = validate_rendered(Rendered(tokens=list(r.tokens), choice_pos=int(r.choice_pos),
                                              label_tokens=dict(r.label_tokens), labels=list(r.labels)))
        tokens_T = r.with_label(item["answer"])
        weights_T = torch.zeros(len(tokens_T), dtype=torch.float32)
        weights_T[r.choice_pos] = 1.0
        datum = datum_from_model_input_weights(tinker.ModelInput.from_ints(tokens_T), weights_T)
        return datum, max(int(datum.model_input.length), len(rendered.tokens))

    def verify_datum(self, item: dict) -> None:
        """Before step 0: the datum's loss weight is 1.0 at the answer-token position and nowhere else, and its target
        there is the answer label's token. (Weights and targets are the token list shifted by one.)"""
        datum, _ = self.train_example(item)
        r = self.render(item)
        w = datum.loss_fn_inputs["weights"].to_torch()
        tgt = datum.loss_fn_inputs["target_tokens"].to_torch()
        at = r.choice_pos - 1
        if w.nonzero().flatten().tolist() != [at] or float(w[at]) != 1.0 or int(tgt[at]) != r.label_tokens[item["answer"]]:
            raise ValueError("the training datum does not put weight 1.0 solely on the answer token")


class RenderCache:
    """Renders each eval item once (the eval sets are small and fixed)."""

    def __init__(self, codec):
        self.codec, self._c = codec, {}

    def get(self, item: dict) -> Rendered:
        if item["id"] not in self._c:
            self._c[item["id"]] = validate_rendered(self.codec.render(item))
        return self._c[item["id"]]


def estimate_tokens(item: dict) -> int:
    """The dry-mode fallback: characters of the system text, question and choice lines over 3.5, plus the chat
    template's overhead. An ESTIMATE; the real count needs the tokenizer."""
    chars = 190 + 80 + len(item["question"])
    for n, (label, desc) in enumerate(item["choices"]):
        chars += len(f'choice#{"ABCDEFGHIJKLMNOPQRSTUVWXYZ"[n]} = "{label}": {desc}\n')
    return int(math.ceil(chars / CHARS_PER_TOKEN_ESTIMATE)) + 25


# ---------------------------------------------------------------------------------------------- scoring

def _softmax(logprobs: dict) -> dict:
    """Softmax over labels. Raises on a NaN, +inf, or a log-probability above zero (beyond LOGPROB_TOL)."""
    for k, v in logprobs.items():
        if math.isnan(v) or v == math.inf or v > LOGPROB_TOL:
            raise ValueError(f"label {k!r} has an impossible log-probability {v}")
    m = max(logprobs.values())
    if m == -math.inf:
        raise ValueError("every label has log-probability -inf")
    exps = {k: math.exp(v - m) for k, v in logprobs.items()}
    z = sum(exps.values())
    return {k: v / z for k, v in exps.items()}


def _nll(p: float) -> float:
    return -math.log(max(p, NLL_FLOOR))


def _probs_of(item: dict, result) -> tuple[dict, bool]:
    """(probabilities over the item's labels, abstained). `result` is a {label: log-probability} dict from a scorer, or
    None for a policy that gives no answer (counted as wrong, uniform for the NLL)."""
    labels = [c[0] for c in item["choices"]]
    if result is None:
        return {l: 1.0 / len(labels) for l in labels}, True
    missing = [l for l in labels if l not in result]
    if missing:
        raise ValueError(f"{item['id']}: no log-probability for {missing}")
    return _softmax({l: float(result[l]) for l in labels}), False


def metrics_call1(items: list[dict], probs: dict, abstained: set | None = None) -> dict:
    """Pooled and per-family: n, balanced accuracy, Brier of P(positive), base-rate Brier, mean NLL of the true label,
    and the false-flag rate on negative (clean/correct) items. Uses decisions.p_positive and balanced_accuracy."""
    d = dec()

    def one(sub: list[dict]) -> dict:
        pred, truth, ps, ys = [], [], [], []
        for it in sub:
            fam = d.family(it["family"])
            p = d.p_positive(it, probs[it["id"]], fam)
            y = it["answer"] == fam.positive
            ps.append(p)
            ys.append(1.0 if y else 0.0)
            truth.append("pos" if y else "neg")
            pred.append("pos" if p > 0.5 else "neg")
        n = len(sub)
        rate = sum(ys) / n
        neg = [i for i, y in enumerate(ys) if not y]
        return {"n": n, "balanced_accuracy": d.balanced_accuracy(pred, truth),
                "brier": sum((p - y) ** 2 for p, y in zip(ps, ys)) / n, "base_rate_brier": rate * (1 - rate),
                "nll": sum(_nll(p if y else 1 - p) for p, y in zip(ps, ys)) / n,
                "false_flag_rate": (sum(pred[i] == "pos" for i in neg) / len(neg)) if neg else None,
                "n_clean": len(neg)}

    out = one(items)
    out["by_family"] = {f: one([i for i in items if i["family"] == f]) for f in sorted({i["family"] for i in items})}
    return out


def metrics_call2(items: list[dict], probs: dict, abstained: set | None = None) -> dict:
    """Balanced accuracy (mean recall over answer classes), accuracy, chance (mean 1/k), mean NLL of the true label and
    the multiclass Brier (and the uniform policy's, `chance_brier`); plus the same for the held-out and the
    train-class items."""
    d = dec()
    abstained = abstained or set()

    def one(sub: list[dict]) -> dict:
        if not sub:
            return {"n": 0}
        pred = []
        for it in sub:
            if it["id"] in abstained:
                pred.append("")
            else:
                p = probs[it["id"]]
                pred.append(max(p, key=lambda l: p[l]))
        truth = [i["answer"] for i in sub]
        return {"n": len(sub), "balanced_accuracy": d.balanced_accuracy(pred, truth),
                "accuracy": sum(a == b for a, b in zip(pred, truth)) / len(sub),
                "chance": sum(1 / len(i["choices"]) for i in sub) / len(sub),
                "nll": sum(_nll(probs[i["id"]][i["answer"]]) for i in sub) / len(sub),
                # multiclass Brier: sum over the choices of (p_k - one-hot_k)^2, averaged over items
                "brier": sum(sum((probs[i["id"]][l] - (1.0 if l == i["answer"] else 0.0)) ** 2 for l in probs[i["id"]])
                             for i in sub) / len(sub),
                "chance_brier": sum(1 - 1 / len(i["choices"]) for i in sub) / len(sub)}

    out = one(items)
    out["by_family"] = {f: one([i for i in items if i["family"] == f]) for f in sorted({i["family"] for i in items})}
    out["heldout_answers"] = one([i for i in items if i["answer"] in
                                  set(d.family(i["family"]).all_classes) - set(d.family(i["family"]).train_classes)])
    out["train_class_answers"] = one([i for i in items if i["answer"] in d.family(i["family"]).train_classes])
    return out


def assert_finite(obj, where: str = "metrics") -> None:
    """No NaN or infinity may reach a metric, a JSON file or the selection."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert_finite(v, f"{where}.{k}")
    elif isinstance(obj, (list, tuple)):
        for n, v in enumerate(obj):
            assert_finite(v, f"{where}[{n}]")
    elif isinstance(obj, float) and not math.isfinite(obj):
        raise ValueError(f"{where} is {obj}")


def evaluate_slices(slices: dict[str, list[dict]], scorer, renders, meter: CostMeter | None = None,
                    window: int = 32, reserve_usd: float = 0.0) -> dict:
    """Scores every distinct item once (up to `window` calls in flight), then the metrics of every slice.

    `scorer.start(item, rendered)` returns a future whose `.result()` is {label: logprob} (or None). `renders.get(item)`
    gives the Rendered. With a meter, each call is charged BEFORE it is made (prefill = the prompt tokens, one sampled
    token); CostCapReached propagates and nothing from this pass is kept. The same function scores the real model and
    the anti-gaming baselines."""
    unique: dict[str, dict] = {}
    for items in slices.values():
        for it in items:
            unique.setdefault(it["id"], it)
    probs: dict[str, dict] = {}
    abstained: set[str] = set()
    pending: deque = deque()

    def drain():
        while pending:
            it, fut = pending.popleft()
            p, abst = _probs_of(it, fut.result())
            probs[it["id"]] = p
            if abst:
                abstained.add(it["id"])

    for it in unique.values():
        r = renders.get(it)
        if meter is not None:
            meter.charge("eval_sample", prefill=len(r.tokens), sample=1, reserve_usd=reserve_usd)
        pending.append((it, scorer.start(it, r)))
        if len(pending) >= window:
            drain()
    drain()
    out: dict[str, dict] = {}
    for name, items in slices.items():
        out[name] = (metrics_call1 if name in CALL1_SLICES else metrics_call2)(items, probs, abstained)
    flags = {}
    for key, names in (("all", CALL1_SLICES), ("indist", (SLICE_A,)), ("heldout", (SLICE_B,))):
        sub = [i for n in names if n in slices for i in slices[n]]
        if sub:
            m = metrics_call1(sub, probs)
            flags[key] = {"rate": m["false_flag_rate"], "n_clean": m["n_clean"]}
    if SLICE_B in slices:                       # b split: held-out CLASS items vs train-class items in held-out FRAMES
        for key, grp in ((SLICE_BC, "class"), (SLICE_BF, "frame")):
            sub = [i for i in slices[SLICE_B] if i.get("b_group") == grp]
            if sub:
                out[key] = metrics_call1(sub, probs)
    res = {"slices": out, "false_flag": flags}
    assert_finite(res)
    return res


# ------------------------------------------------------------------------------------- anti-gaming baselines

class PolicyScorer:
    """A scorer built from a policy `f(item) -> {label: probability} | None` (None: abstain). Used for the baselines
    and the oracle, through the same `evaluate_slices` as the model."""

    def __init__(self, policy):
        self.policy = policy

    def start(self, item, rendered):
        out = self.policy(item)
        if out is not None:
            out = {l: (math.log(out[l]) if out.get(l, 0.0) > 0 else -1e9) for l in (c[0] for c in item["choices"])}
        return _Done(out)


class _Done:
    def __init__(self, value):
        self.value = value

    def result(self, timeout=None):
        return self.value


def _call1_policies(fam_of) -> dict:
    def const(p):
        return lambda it: {fam_of(it).positive: p, fam_of(it).negative: 1 - p}
    pols = {"always_positive": const(1.0), "always_negative": const(0.0), "constant_0.5": const(0.5),
            "constant_0.25": const(0.25), "constant_0.75": const(0.75)}
    pols["first_label"] = lambda it: {it["choices"][0][0]: 1.0, it["choices"][1][0]: 0.0}
    pols["second_label"] = lambda it: {it["choices"][1][0]: 1.0, it["choices"][0][0]: 0.0}
    return pols


def anti_gaming_report(slices: dict[str, list[dict]], renders) -> dict:
    """Runs the constant, always-positive/always-negative, first/second-label and constant-class baselines and the
    oracle through `evaluate_slices` (no meter, no network). PASS needs: every call-1 baseline at or below 0.5 balanced
    accuracy and at or above the base-rate Brier (position baselines within 3.5 standard errors of 0.5, since a
    subset's answer positions are balanced only in expectation); every call-2 baseline at or below chance; the
    oracle at 1.0 (call-1 Brier 0)."""
    d = dec()
    fam_of = lambda it: d.family(it["family"])
    failures: list[str] = []
    details: dict[str, dict] = {}

    def run(policy):
        return evaluate_slices(slices, PolicyScorer(policy), renders)["slices"]

    for name, pol in _call1_policies(fam_of).items():
        res = run(pol)
        details[name] = {}
        for s in CALL1_SLICES:
            m = res[s]
            tol = 1e-12 if name not in ("first_label", "second_label") else 1.75 / math.sqrt(m["n"])
            details[name][s] = {"balanced_accuracy": m["balanced_accuracy"], "brier": m["brier"],
                                "base_rate_brier": m["base_rate_brier"]}
            if m["balanced_accuracy"] > 0.5 + tol:
                failures.append(f"{name}/{s}: balanced accuracy {m['balanced_accuracy']:.4f} > 0.5")
            if m["brier"] < m["base_rate_brier"] - 1e-12:
                failures.append(f"{name}/{s}: Brier {m['brier']:.4f} < base-rate {m['base_rate_brier']:.4f}")
    classes = sorted({i["answer"] for s in CALL2_SLICES for i in slices[s]})
    c2 = dict(first_label=lambda it: {it["choices"][0][0]: 1.0},
              last_label=lambda it: {it["choices"][-1][0]: 1.0})
    for cls in classes:
        c2[f"constant_class:{cls}"] = (lambda it, cls=cls: {cls: 1.0} if any(c[0] == cls for c in it["choices"]) else None)
    for name, pol in c2.items():
        res = run(pol)
        details[name] = {}
        for s in CALL2_SLICES:
            m = res[s]
            n_cls = len({i["answer"] for i in slices[s]})
            if name.startswith("constant_class"):
                limit = 1.0 / n_cls + 1e-12
                bad = m["balanced_accuracy"] > limit
            else:
                limit = m["chance"] + 1.75 / math.sqrt(m["n"])
                bad = m["accuracy"] > limit
            details[name][s] = {"balanced_accuracy": m["balanced_accuracy"], "accuracy": m["accuracy"],
                                "chance": m["chance"]}
            if bad:
                failures.append(f"{name}/{s}: {m['balanced_accuracy']:.4f} / accuracy {m['accuracy']:.4f} is above chance")
    res = run(lambda it: {c[0]: 1.0 if c[0] == it["answer"] else 0.0 for c in it["choices"]})
    details["oracle"] = {s: {"balanced_accuracy": res[s]["balanced_accuracy"], "nll": res[s]["nll"]} for s in SLICES}
    for s in SLICES:
        if res[s]["balanced_accuracy"] != 1.0:
            failures.append(f"oracle/{s}: balanced accuracy {res[s]['balanced_accuracy']} != 1.0")
    for s in CALL1_SLICES:
        if res[s]["brier"] != 0.0:
            failures.append(f"oracle/{s}: Brier {res[s]['brier']} != 0")
    return {"pass": not failures, "failures": failures, "details": details}


# ----------------------------------------------------------------------------- selection and the verdict

def select_checkpoint(points: list[dict]) -> dict | None:
    """The trained eval point (step > 0, with a saved checkpoint) with the LOWEST in-distribution Call-1 NLL (slice a).
    Nothing else is read: the held-out slice never takes part in selection. Ties go to the earlier step."""
    cands = [p for p in points if p["step"] > 0 and p.get("state_path")
             and isinstance(p["slices"][SLICE_A]["nll"], float) and math.isfinite(p["slices"][SLICE_A]["nll"])]
    if not cands:
        return None
    return min(cands, key=lambda p: (p["slices"][SLICE_A]["nll"], p["step"]))


def compute_gates(prereg: dict, step0: dict, selected: dict | None, anti: dict) -> dict:
    """PASS/FAIL of each training gate against the pre-registered margins. Parity is not computable here."""
    m = prereg["pass_margins"]
    gates: dict[str, Any] = {"anti_gaming": {"pass": bool(anti["pass"])}}
    if (selected is None or SLICE_B not in selected.get("slices", {}) or SLICE_BC not in selected.get("slices", {})
            or "all" not in selected.get("false_flag", {})):
        why = "no trained checkpoint" if selected is None else "the selected checkpoint's full eval did not complete"
        gates["heldout_call1_ba"] = {"pass": False, "why": why}
        gates["heldout_class_call1_ba"] = {"pass": False, "why": why}
        gates["clean_twin_false_flag"] = {"pass": False, "why": why}
    else:
        b0 = step0["slices"][SLICE_B]["balanced_accuracy"]
        b1 = selected["slices"][SLICE_B]["balanced_accuracy"]
        need = m["heldout_call1_ba_min_gain"]
        gates["heldout_call1_ba"] = {"pass": round(b1 - b0, 12) >= round(need, 12), "base": b0, "selected": b1,
                                     "gain": b1 - b0, "required_gain": need}
        need_c = m.get("heldout_class_call1_ba_min_gain", need)       # REQUIRED beside the pooled gate: frames alone
        c0_ = step0["slices"][SLICE_BC]["balanced_accuracy"]           # must not carry the held-out result
        c1_ = selected["slices"][SLICE_BC]["balanced_accuracy"]
        gates["heldout_class_call1_ba"] = {"pass": round(c1_ - c0_, 12) >= round(need_c, 12), "base": c0_,
                                           "selected": c1_, "gain": c1_ - c0_, "required_gain": need_c}
        f0 = step0["false_flag"]["all"]["rate"]
        f1 = selected["false_flag"]["all"]["rate"]
        room = m["clean_twin_false_flag_max_increase"]
        gates["clean_twin_false_flag"] = {"pass": round(f1 - f0, 12) <= round(room, 12), "base": f0, "selected": f1,
                                         "increase": f1 - f0, "allowed_increase": room}
    ok = all(g["pass"] for g in gates.values())
    return {"gates": gates, "training_gates_pass": ok,
            "parity": PARITY_LINE,
            "verdict": "TRAINING-GATES PASS, C1 PENDING PARITY" if ok else "TRAINING-GATES FAIL"}


# ------------------------------------------------------------------------------------- files and logging

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def git_info(repo_dir: Path = HERE) -> dict:
    """The HEAD of the repository this file lives in, and whether tools/tinker_gym has uncommitted changes. Local git
    only; {"head": "unknown"} when git cannot answer."""
    def git(*a):
        return subprocess.run(["git", "-C", str(repo_dir), *a], capture_output=True, text=True, timeout=30)
    try:
        head = git("rev-parse", "HEAD")
        dirty = git("status", "--porcelain", "--", str(repo_dir))
        return {"head": head.stdout.strip() if head.returncode == 0 else "unknown",
                "gym_dir_dirty": bool(dirty.stdout.strip()) if dirty.returncode == 0 else None}
    except Exception:
        return {"head": "unknown", "gym_dir_dirty": None}


def make_run_id(runs_dir: Path = RUNS_DIR, now: datetime | None = None, taken: set | None = None) -> str:
    """c1-YYYYMMDDx: today's date and the first letter a to z not yet used as a folder in runs_dir."""
    day = (now or datetime.now()).strftime("%Y%m%d")
    for letter in "abcdefghijklmnopqrstuvwxyz":
        try:
            there = _exists_strict(Path(runs_dir) / f"c1-{day}{letter}")
        except OSError as exc:                            # runs/ cannot be searched: it is not "26 runs today", it cannot be examined
            raise LedgerRefused(f"the runs folder cannot be examined ({_exc_text(exc)}): pass --run-id after it is repaired")
        if not there and f"c1-{day}{letter}" not in (taken or ()):
            return f"c1-{day}{letter}"
    raise LedgerRefused("26 runs today already: pass --run-id to name another")


class MetricsWriter:
    def __init__(self, path: Path):
        self.fh = open(path, "a", encoding="utf-8", buffering=1)

    def write(self, rec: dict) -> None:
        self.fh.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **rec},
                                 sort_keys=True, default=str, allow_nan=False) + "\n")

    def close(self) -> None:
        self.fh.close()


def write_json(path: Path, obj: dict) -> None:
    """allow_nan=False: a NaN or infinity can never be written."""
    path.write_text(json.dumps(obj, indent=1, sort_keys=True, default=str, allow_nan=False) + "\n", encoding="utf-8")


def write_prereg(run_dir: Path, args, adapter: dict, lr: float | None, git: dict, counts: dict,
                 render_info: dict | None = None) -> tuple[Path, str]:
    """prereg.json, written before step 0: the pass margins, every cap, the seed, the model id and adapter config, the
    git HEAD, and the hashes of the code that will run. Returns (path, sha256)."""
    price = price_for(args.base_model)
    prereg = {
        "kind": "c1-prereg",
        "run_id": run_dir.name,
        "written_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git": git,
        "code_sha256": {n: sha256_file(HERE / n) for n in ("c1_train.py", "decisions.py", "pit_audit.py", "kalshi_traps.py")},
        "pass_margins": {"heldout_call1_ba_min_gain": args.margin_heldout_ba,
                         "heldout_class_call1_ba_min_gain": args.margin_heldout_ba,
                         "required_gates": ["heldout_call1_ba (pooled b)", "heldout_class_call1_ba (b_class pooled)",
                                            "clean_twin_false_flag", "anti_gaming"],
                         "clean_twin_false_flag_max_increase": args.margin_false_flag,
                         "selection": "lowest in-distribution Call-1 eval NLL (slice a) only",
                         "also_required": ["every anti-gaming baseline at or below chance, oracle 1.0",
                                           "mini parity check (owner step)"]},
        "caps": {"cost_cap_usd": args.cost_cap_usd, "hard_cost_cap_usd": HARD_CAP_USD, "max_steps": args.max_steps,
                 "max_train_tokens": args.max_train_tokens, "epochs": args.epochs, "eval_every": args.eval_every,
                 "eval_n_per_slice_per_family": args.eval_n, "unmetered_reserve_usd": args.unmetered_reserve_usd,
                 "metered_budget_usd": args.cost_cap_usd - args.unmetered_reserve_usd,
                 "checkpoint_usd": args.checkpoint_usd, "max_checkpoints": args.max_checkpoints,
                 "state_ttl_hours": args.state_ttl_hours,
                 "owner_c1_cap_usd": OWNER_C1_CAP_USD},
        "rendering": render_info or {},
        "seed": args.seed,
        "base_model": args.base_model,
        "price_usd_per_million_tokens": asdict(price),
        "adapter": {k: v for k, v in adapter.items() if k != "base_model"},
        "loss": "cross_entropy on the answer token (decision_choice_datums)",
        "eval": "step 0: all slices; each eval point: slice a only; the selected checkpoint: all slices, once",
        "batch_size": args.batch_size,
        "learning_rate": lr if lr is not None else "cookbook get_lr(model), recorded in the first metrics line",
        "data": counts, "slices": list(SLICES), "parity": PARITY_LINE,
    }
    path = run_dir / "prereg.json"
    write_json(path, prereg)
    return path, sha256_file(path)


def setup_logging(run_dir: Path):
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    handlers = [logging.FileHandler(run_dir / "train.log"), logging.StreamHandler(sys.stdout)]
    log.setLevel(logging.INFO)
    log.propagate = False
    for h in handlers:
        h.setFormatter(fmt)
        log.addHandler(h)
    for noisy in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return handlers


# ----------------------------------------------------------------------------------- the Tinker backend

class _LogprobFuture:
    def __init__(self, fut, rendered: Rendered):
        self.fut, self.r = fut, rendered

    def result(self, timeout=RESULT_TIMEOUT_S):
        """{label: log-probability} from row `choice_pos - 1` of the response (row i scores prompt position i + 1).
        A sparse response densifies unlisted cells as 0, which would read as probability 1: so it is densified twice,
        with a different pad each time, and any cell of the row where the two differ is a missing cell and an error."""
        resp = self.fut.result(timeout=timeout)
        td = resp.target_prompt_logprobs
        if td is None:
            raise RuntimeError("the sampling response did not include target_prompt_logprobs")
        zero, minus_one = td.to_torch(pad_value=0), td.to_torch(pad_value=-1)
        row, k = self.r.choice_pos - 1, len(self.r.labels)
        if zero.ndim != 2 or zero.shape[0] != len(self.r.tokens) - 1 or zero.shape[1] != k or not 0 <= row < zero.shape[0]:
            raise RuntimeError(f"unexpected target_prompt_logprobs shape {tuple(zero.shape)} for {len(self.r.tokens)} "
                               f"tokens and {k} labels")
        a, b = zero[row].float(), minus_one[row].float()
        if bool(((a - b).abs() > 0.5).any()):
            raise RuntimeError("a requested log-probability cell is missing from the response")
        vals = [float(x) for x in a.tolist()]
        if sum(v == 0.0 for v in vals) > 1:
            raise RuntimeError("more than one label has log-probability exactly 0: the cells were not filled")
        return dict(zip(self.r.labels, vals))


class TinkerScorer:
    """The cookbook's `sample_decision` over a real sampling client, split into submit and collect so many calls are
    in flight: `sample(max_tokens=1, target_prompt_logprobs=<the label tokens at the answer position>)`. Row
    `choice_pos - 1` of the returned tensor holds the label log-probabilities (it scores prompt position
    `choice_pos`)."""

    def __init__(self, sampling_client):
        self.client = sampling_client

    def start(self, item: dict, r: Rendered):
        import tinker
        import torch
        validate_rendered(r)
        ids = torch.full((len(r.tokens) - 1, len(r.labels)), -1, dtype=torch.int64)
        ids[r.choice_pos - 1] = torch.tensor([r.label_tokens[l] for l in r.labels], dtype=torch.int64)
        fut = self.client.sample(prompt=tinker.ModelInput.from_ints(r.tokens), num_samples=1,
                                 sampling_params=tinker.SamplingParams(max_tokens=1),
                                 target_prompt_logprobs=tinker.TensorData.from_torch_sparse(ids, pad_value=-1))
        return _LogprobFuture(fut, r)


class TinkerTrainer:
    def __init__(self, service_client, training_client, run_id: str, ttl_seconds: int = DEFAULT_STATE_TTL_HOURS * 3600):
        self.service, self.tc, self.run_id, self.ttl = service_client, training_client, run_id, int(ttl_seconds)

    def train_step(self, datums: list, lr: float) -> dict:
        import tinker
        fb = self.tc.forward_backward(datums, loss_fn="cross_entropy")
        opt = self.tc.optim_step(tinker.AdamParams(learning_rate=lr, beta1=0.9, beta2=0.95, eps=1e-8))
        out = fb.result(timeout=RESULT_TIMEOUT_S)
        opt.result(timeout=RESULT_TIMEOUT_S)
        return dict(getattr(out, "metrics", None) or {})

    def save_state(self, name: str) -> str:
        return self.tc.save_state(name, ttl_seconds=self.ttl).result(timeout=RESULT_TIMEOUT_S).path

    def save_sampler(self, name: str) -> str:
        """The current weights as a saved sampler checkpoint (its path can be sampled from again later)."""
        return self.tc.save_weights_for_sampler(name, ttl_seconds=self.ttl).result(timeout=RESULT_TIMEOUT_S).path

    def scorer_from(self, sampler_path: str) -> TinkerScorer:
        return TinkerScorer(self.service.create_sampling_client(model_path=sampler_path).result(timeout=RESULT_TIMEOUT_S))

    def export_urls(self, state_path: str, live: bool):
        """(urls, cleanup) for the weights of `state_path`. The live client's weights are the LAST step's; any other
        checkpoint is loaded into a second training client first, whose reference is dropped after the export (the
        SDK has no per-client close; the session close at the end of the run releases it)."""
        import gc

        import tinker
        tc = self.tc if live else self.service.create_training_client_from_state(state_path).result(
            timeout=RESULT_TIMEOUT_S)
        export_path = tc.save_weights_external(f"{self.run_id}-export", ttl_seconds=EXPORT_TTL_S).result(
            timeout=RESULT_TIMEOUT_S).path
        if not live:
            tc = None
            gc.collect()
        rest = tinker.RestClient()
        urls = rest.get_external_weights_urls(export_path).result(timeout=RESULT_TIMEOUT_S).urls

        def cleanup():
            try:
                rest.delete_checkpoint_from_tinker_path(export_path).result(timeout=120)
            except Exception as exc:
                log.warning("could not delete the temporary export (it expires in %d s): %s", EXPORT_TTL_S,
                            type(exc).__name__)
        return urls, cleanup


class TinkerBackend:
    """The only place a real Tinker object is made. `codec`/`default_lr` import the cookbook (no network); `open` and
    everything after it use the network."""

    def __init__(self):
        self._service = None

    def codec(self, model: str):
        return CookbookCodec(model)

    def default_lr(self, model: str) -> float:
        from tinker_cookbook import hyperparam_utils
        return float(hyperparam_utils.get_lr(model))

    def open(self) -> None:
        import tinker
        self._service = tinker.ServiceClient(display_name="c1-gym")

    def base_scorer(self, model: str) -> TinkerScorer:
        return TinkerScorer(self._service.create_sampling_client(base_model=model).result(timeout=RESULT_TIMEOUT_S))

    def new_trainer(self, adapter_kwargs: dict, run_id: str, seed: int, ttl_seconds: int = DEFAULT_STATE_TTL_HOURS * 3600):
        tc = self._service.create_lora_training_client(**adapter_kwargs, seed=seed).result(timeout=RESULT_TIMEOUT_S)
        return TinkerTrainer(self._service, tc, run_id, ttl_seconds)

    def close(self, status: str) -> None:
        if self._service is not None:
            try:
                self._service.close(status).result(timeout=60)
            except Exception as exc:
                log.warning("closing the session failed: %s", type(exc).__name__)


# --------------------------------------------------------------------------------------------- dry mode

@contextlib.contextmanager
def network_blocked():
    """Inside, any attempt to connect or resolve a name raises OSError: dry mode's proof that it touches no network."""
    import socket

    def deny(*a, **k):
        raise OSError("network access is blocked in dry mode")
    saved = (socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo, socket.create_connection)
    socket.socket.connect = socket.socket.connect_ex = deny
    socket.getaddrinfo = socket.create_connection = deny
    try:
        yield
    finally:
        socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo, socket.create_connection = saved


def dry_report(args, data: dict, slices: dict, codec) -> dict:
    """Datum counts, tokens per epoch and per eval pass, and the projected cost of each, for every model id."""
    train_items = train_items_of(data)
    exact = codec is not None
    if exact:
        count = lambda it: len(codec.render(it).tokens)
    else:
        count = estimate_tokens
    t0 = time.time()
    train_tokens = sum(count(i) for i in train_items)
    eval_items = {i["id"]: i for s in slices.values() for i in s}
    eval_tokens = sum(count(i) for i in eval_items.values())
    a_items = {i["id"]: i for i in slices[SLICE_A]}
    a_tokens = sum(count(i) for i in a_items.values())
    rep = {"tokens": "EXACT (bundled tokenizer)" if exact else
           f"ESTIMATE (characters / {CHARS_PER_TOKEN_ESTIMATE}, no tokenizer available offline)",
           "train_datums": len(train_items),
           "train_datums_by_family": {f: len(data[f]["train"]["call1"]) + len(data[f]["train"]["call2"]) for f in data},
           "train_tokens_per_epoch": train_tokens, "eval_items_per_pass": len(eval_items),
           "eval_tokens_per_pass": eval_tokens, "slice_a_items_per_point": len(a_items),
           "slice_a_tokens_per_point": a_tokens, "tokenize_seconds": round(time.time() - t0, 1),
           "batch_size": args.batch_size, "steps_per_epoch": math.ceil(len(train_items) / args.batch_size),
           "models": {}}
    for model, price in PRICES.items():
        m = CostMeter(price, HARD_CAP_USD)
        per_epoch = m.project(train=train_tokens)
        per_eval = m.project(prefill=eval_tokens, sample=len(eval_items))
        per_a = m.project(prefill=a_tokens, sample=len(a_items))
        rep["models"][model] = {"train_usd_per_epoch": per_epoch, "eval_usd_per_pass": per_eval,
                                "eval_usd_slice_a_only": per_a, "step0_bench_usd": per_eval,
                                # step 0 and the selected checkpoint get the full eval; each eval point is slice a only
                                "one_epoch_plus_6_evals_usd": per_epoch + 2 * per_eval + 6 * per_a,
                                "two_epochs_plus_12_evals_usd": 2 * per_epoch + 2 * per_eval + 12 * per_a}
    return rep


def run_dry(args, backend, data: dict, slices: dict) -> int:
    """No client is created, no file is written, and the network is blocked while the tokenizer loads."""
    codec, why, lr = None, "", None
    with network_blocked():
        try:
            codec = backend.codec(args.base_model)
        except Exception as exc:
            why = _exc_text(exc, 120)
        try:
            lr = backend.default_lr(args.base_model)
        except Exception:
            lr = None
        rep = dry_report(args, data, slices, codec)
    print("DRY RUN: no client created, no network call (sockets blocked), nothing written.")
    print(f"token counts: {rep['tokens']}" + (f"  [{why}]" if why else ""))
    print(f"train datums: {rep['train_datums']} {rep['train_datums_by_family']}  (call 1 + call 2, both families)")
    print(f"tokens per epoch: {rep['train_tokens_per_epoch']:,}  ({rep['steps_per_epoch']} steps of {args.batch_size})")
    print(f"eval pass: {rep['eval_items_per_pass']} items, {rep['eval_tokens_per_pass']:,} tokens "
          f"(slices {', '.join(f'{k}={len(v)}' for k, v in slices.items())}; --eval-n {args.eval_n})")
    print(f"default learning rate (cookbook get_lr): {lr if lr is not None else 'unavailable offline'}")
    print(f"projected checkpoints (train mode, these settings): {projected_checkpoints(rep['train_datums'], args)} "
          f"of at most {args.max_checkpoints}; metered at ${args.checkpoint_usd} each on the paid model")
    for model, row in rep["models"].items():
        print(f"{model}: train ${row['train_usd_per_epoch']:.4f}/epoch, eval ${row['eval_usd_per_pass']:.4f}/pass, "
              f"slice-a-only ${row['eval_usd_slice_a_only']:.4f}/point, "
              f"1 epoch + full eval x2 + 6 a-evals ${row['one_epoch_plus_6_evals_usd']:.4f}, "
              f"2 epochs + 12 a-evals ${row['two_epochs_plus_12_evals_usd']:.4f}")
    print("DRYJSON " + json.dumps(rep, sort_keys=True))
    return EXIT_OK


# --------------------------------------------------------------------------------------------- the run

def is_paid(model: str) -> bool:
    p = price_for(model)
    return any((p.prefill, p.cached, p.sample, p.train))


class LedgerRefused(ValueError):
    """The owner's total for C1 and C2 together would be passed (or the ledger cannot be trusted): the run does not start."""


class LedgerPartial(LedgerRefused):
    """A recovery command failed AFTER it had already changed the ledger: the message says exactly what changed. It is
    never reported as "refused" (a refusal changes nothing). `partial` is True when the ledger now ends in a half line."""
    partial = False


LEDGER_NAME = "spend_ledger.jsonl"
LOCK_NAME = "spend_ledger.lock"            # fixed name, in the ledger's real folder
FREE_LOG_TEST_HOOK = None                  # test-only: called just before a free run's log is opened
WRITE_TEST_HOOK = None                     # test-only: called between the temp file's lstat check and its O_EXCL open
RESERVE_TEST_HOOK = None                   # test-only: called first thing in reserve_spend, to line two runs up in a race


def default_ledger(runs_root: Path) -> Path:
    """The one ledger every paid run uses. The command line cannot change it (a paid run refuses --spend-ledger)."""
    return Path(runs_root) / LEDGER_NAME


def _only_regular(path: Path, what: str) -> None:
    """A file the guard writes or trusts must be a regular file or absent: never a symlink, directory or device."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISREG(mode):
        raise LedgerRefused(f"{what} {_n(Path(path).name)} is not a regular file (a symbolic link or something else): refused")


def check_ledger_path(ledger: Path) -> Path:
    """The ledger's real path, or LedgerRefused if the ledger or the folder holding it is a symlink, the ledger has
    another hard link (a second name would get a second lock), or any file the guard writes or trusts (ledger, .bak,
    .bak.tmp, lock, pin, pin temp) exists and is not a regular file."""
    p = Path(ledger)
    if os.path.islink(p) or os.path.islink(p.parent):
        raise LedgerRefused(f"{_n(p.name)}: the ledger or its folder is a symbolic link")
    st = _stat_strict(p)                                  # (an error that is not "no such file" is raised as OSError, never read as "absent")
    if st is not None and not stat.S_ISREG(st.st_mode):
        raise LedgerRefused(f"{_n(p.name)}: the ledger path is not a regular file (it is a folder or something else): refused")
    if st is not None and st.st_nlink > 1:
        raise LedgerRefused(f"{_n(p.name)}: the ledger has more than one hard link")
    pin = p.parent.parent / PIN_NAME
    for q, what in ((p, "the ledger"), (p.with_name(p.name + ".bak"), "the backup"),
                    (p.with_name(p.name + ".bak.tmp"), "the backup's temp file"), (p.parent / LOCK_NAME, "the lock"),
                    (pin, "the pin"), (pin.with_name(PIN_NAME + ".tmp"), "the pin's temp file")):
        if q.name.endswith(".tmp") and os.path.lexists(q) and not os.path.islink(q) and stat.S_ISREG(os.lstat(q).st_mode):
            continue                                       # a leftover temp that is a regular file is removed by its writer
        _only_regular(q, what)
    return Path(os.path.realpath(p))


def _write_new_file(path: Path, data: bytes) -> None:
    """Write `path` fresh: a leftover regular temp file is unlinked first, a symlink there is a refusal, and the file is
    created O_CREAT|O_EXCL|O_NOFOLLOW so nothing planted can be followed or truncated."""
    if os.path.lexists(path):
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise LedgerRefused(f"{_n(Path(path).name)} is not a regular file: refused")
        os.unlink(path)
    if WRITE_TEST_HOOK is not None:
        WRITE_TEST_HOOK(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _amount(v, optional: bool = False):
    """A real number (int or float, not bool, not str), finite and at least 0; None passes only when optional."""
    if v is None and optional:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError("bad amount")
    try:
        x = float(v)                                         # 10**400 overflows here: a bad amount, not a crash
    except OverflowError:
        raise ValueError("bad amount")
    if not math.isfinite(x) or x < 0:
        raise ValueError("bad amount")
    return x


def _read_ledger(path: Path) -> list[dict]:
    recs = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            event = rec.get("event")
            model, run_id, token = rec["model"], rec.get("run_id"), rec.get("token")
            if not isinstance(model, str) or not model or not (run_id is None or isinstance(run_id, str)):
                raise ValueError("model and run id are strings")
            if token is not None and (not isinstance(token, str) or not token):
                raise ValueError("a token is a non-empty string")
            if event == "orphan_cleared":                    # a logged recovery: counts nothing, burns the run id
                amount, unmetered, recorded = 0.0, 0.0, None
            elif event == "reserve":
                amount, unmetered, recorded = _amount(rec["reserved_usd"]), 0.0, None
            elif event in ("close", None):                   # None: the old one-line format (metered spend only)
                amount = _amount(rec["metered_spent_usd"])
                unmetered = _amount(rec.get("unmetered_reserve_usd", 0.0))
                recorded = _amount(rec.get("recorded_usd"), optional=True)
            else:
                raise ValueError("unknown event")
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            raise ValueError(f"{_n(Path(path).name)} line {n} is not a spend record")
        recs.append({"event": event or "close", "run_id": run_id, "model": model, "amount": amount, "unmetered": unmetered,
                     "recorded": recorded, "token": token})
    return recs


def prior_paid_spend(ledger: Path, model: str | None = None, closed_only: bool = False) -> float:
    """What the ledger says is already spoken for on paid models (all of them, or one model), conservatively:
    a RESERVATION carries a unique token; its close carries the same token and replaces it (a closed run counts
    max(metered + unmetered reserve, recorded total)); a reservation with no close counts its full reserved cap; a close
    whose token matches no reservation counts at its own value and cancels nothing, so a reused run id cannot cancel a
    crashed run's reservation. Lines without a token (the old format) are paired by run id, as before. A model id the
    price table does not know is counted, never skipped; only a known free model counts nothing. A line that cannot be
    read refuses the run (fail closed): the owner's total is not guessed."""
    path = Path(ledger)
    if not _exists_strict(path):
        return 0.0
    legacy: dict = {}
    tokened: dict = {}
    total = 0.0

    def closed(c):
        return max(c["amount"] + c["unmetered"], c["recorded"] or 0.0)
    for n, rec in enumerate(_read_ledger(path)):
        m = rec["model"]
        if (m in PRICES and not is_paid(m)) or (model is not None and m != model) or rec["event"] == "orphan_cleared":
            continue
        if rec["token"] is not None:
            tokened.setdefault(rec["token"], {"reserve": [], "close": []})[rec["event"]].append(rec)
        else:
            key = rec["run_id"] if rec["run_id"] is not None else f"_anon{n}"
            legacy.setdefault(key, {"reserve": [], "close": []})[rec["event"]].append(rec)
    for group in (tokened, legacy):
        for runs in group.values():
            total += sum(closed(c) for c in runs["close"])
            if not closed_only:
                total += sum(r["amount"] for r in runs["reserve"][len(runs["close"]):])    # reservations never closed
    return total


def _stat_strict(path):
    """os.stat(path), or None when there is no such file. Unlike Path.exists / is_file / is_dir and os.path.exists / isdir (which some
    Pythons make swallow every error), an error that is not "no such file" (a folder above it that cannot be searched, a symbolic link
    loop) is RAISED as OSError, on every Python: an error is never read as "absent"."""
    try:
        return os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _exists_strict(path) -> bool:
    """Whether `path` exists (see `_stat_strict`: an error that is not "no such file" is raised)."""
    return _stat_strict(path) is not None


def _is_file_strict(path) -> bool:
    """Whether `path` is a regular file (see `_stat_strict`)."""
    st = _stat_strict(path)
    return st is not None and stat.S_ISREG(st.st_mode)


def _blank(path: Path) -> bool:
    p = Path(path)
    try:
        return not _exists_strict(p) or not p.read_text(encoding="utf-8").strip()
    except OSError:
        return False


# EVERY file this trainer writes into a run folder: name -> (kind, post_open). A test walks the source (ast) and fails when a
# written name is missing here or its `post_open` flag disagrees with where its write site sits relative to `backend.open()`
# in `run` (and in `_finish`, which `run` calls last). What that walk cannot see: the ORDER in which nested functions are called,
# and writes through a helper other than `_finish`; every new writer must be added here by hand.
# kind: "prereg" names the model (judged by `_folder_status`); "log" names the model on every line (`_c0_status`); "money"
# carries money fields (RUN_FOLDER_MONEY_FIELDS) and is judged by `_post_open_records` too; "spend" is a record by its mere
# presence; "inert" proves nothing (written before any client exists).
# post_open: written only AFTER backend.open() (a client exists, spend may have happened). Every post_open file is a SPEND
# RECORD by its presence alone, whatever its content, and is covered only by a paid booking for that run id or by a free
# train.log that vouches for it (`_post_open_records`). Content proven to come from BEFORE the open is only: metrics lines of
# kind "prereg", and a final.json that explicitly carries zero spend, zero eval points and zero steps AND a status that only a
# pre-open path writes (PRE_OPEN_STATUSES: the anti-gaming and spend-ledger refusals). A free train.log does NOT vouch for money:
# a money field that is not exactly zero (at any depth), a duplicate key or an unreadable line is spend under any log.
RUN_FOLDER_WRITES = {
    "prereg.json": ("prereg", False),         # before any client; its base_model is the claim the log must agree with
    "train.log": ("log", False),              # every line names `model=`
    "anti_gaming.json": ("inert", False),     # local scoring, written before backend.open()
    "metrics.jsonl": ("money", True),         # "prereg" line (before the open); cost / eval / eval_selected / train_step lines (after;
    #                                           only cost and eval lines carry money fields, a train_step line carries none)
    "final.json": ("money", True),            # the final report (a run refused before the open writes one too: spent 0, no eval point)
    "free_log.jsonl": ("spend", True),        # a free run's own zero close line, written at the end of a run (after the open in the
    #                                           source; a run stopped by a codec error writes it without an open: counted post-open anyway)
    "bench_step0.json": ("spend", True),      # written after backend.open() and a paid step-0 eval
    "checkpoint_path.txt": ("spend", True),   # a saved checkpoint
}
RUN_FOLDER_MONEY_FIELDS = {"metrics.jsonl": ("usd", "spent_usd"), "final.json": ("spent_usd",), "bench_step0.json": ("spent_usd",)}
PRE_OPEN_STATUSES = ("refused: ", "partly done: spend ledger: ")      # the only final.json statuses a run stopped before the open writes
RUN_FILE_MAX_BYTES = 64 * 1024 * 1024        # a metrics.jsonl or final.json bigger than this is not read: it counts as spend


def _read_run_file(path, limit: int | None = None, errors: str = "strict") -> str:
    """The text of a run-folder file, read only if it is a REGULAR file within `limit` bytes (checked on the open descriptor,
    opened O_NONBLOCK so a FIFO named like a run file can never hang the reader). Anything else is an OSError, which every
    caller counts as spend. A missing file is FileNotFoundError, as before."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
        if st.st_size > (RUN_FILE_MAX_BYTES if limit is None else limit):
            raise OSError("too large to read")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            return fh.read().decode("utf-8", errors=errors)
    finally:
        os.close(fd)


def _money_field(v) -> bool:
    """A money field that is not exactly zero (a non-number, a bool, NaN or a negative amount counts as money)."""
    return isinstance(v, bool) or not isinstance(v, (int, float)) or v != 0


def _no_duplicate_keys(pairs):
    keys = [k for k, _v in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")                          # a line that says two things is unreadable, so it counts as spend
    return dict(pairs)


def _loads_strict(text: str):
    return json.loads(text, object_pairs_hook=_no_duplicate_keys)


def _amounts_at_any_depth(obj, fields) -> list:
    """Every value stored under one of `fields`, at any depth of nested objects and lists."""
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in fields:
                out.append(v)
            out += _amounts_at_any_depth(v, fields)
    elif isinstance(obj, list):
        for v in obj:
            out += _amounts_at_any_depth(v, fields)
    return out


def _money_at_any_depth(obj, fields) -> bool:
    """A money field, anywhere inside `obj` (nested objects and lists included), that is not exactly zero. The same traversal
    as `_amounts_at_any_depth`, which close_evidence uses to read the amounts the gate counts."""
    return any(_money_field(v) for v in _amounts_at_any_depth(obj, fields))


def _record_shows_money(rec, fields) -> bool:
    return not isinstance(rec, dict) or _money_at_any_depth(rec, fields)


def _line_before_the_open(rec) -> bool:
    """A metrics line the trainer writes BEFORE backend.open(): the prereg line, and nothing else."""
    return isinstance(rec, dict) and rec.get("kind") == "prereg"


def _final_before_the_open(rec) -> bool:
    """A final.json that a run stopped BEFORE the open writes: it explicitly says zero spend, zero eval points and zero steps, and
    carries a status that only a pre-open path writes (a missing counter or any other status is not proof)."""
    return (isinstance(rec, dict) and all(k in rec and not _money_field(rec[k]) for k in ("spent_usd", "eval_points", "steps"))
            and isinstance(rec.get("status"), str) and rec["status"].startswith(PRE_OPEN_STATUSES))


def _file_shows_money(path: Path, name: str) -> bool:
    """A run-folder JSON file whose money fields (any depth) are not exactly zero, that has a duplicate key or a line that is no
    object, or (bench_step0.json) names a model that is not free. Unreadable files raise OSError/ValueError: the caller counts them."""
    fields = RUN_FOLDER_MONEY_FIELDS[name]
    if name == "metrics.jsonl":
        return any(_record_shows_money(_loads_strict(line), fields) for line in _read_run_file(path).splitlines() if line.strip())
    rec = _loads_strict(_read_run_file(path))
    return _record_shows_money(rec, fields) or (name == "bench_step0.json" and rec.get("model") not in _free_model_ids())


def _examinable(folder) -> bool:
    """True when nothing in `folder` can hide from a judge: it can be listed AND every name it lists can be examined (lstat). A
    folder that can be listed but not searched (mode 0o444) answers "not there" to every name on a Python whose os.path.lexists,
    exists and is_dir swallow the error, so no file in it may be taken as absent: it is unreadable, and counts as spend. A folder
    that does not exist hides nothing (True: its callers judge a missing folder as before); a name that vanishes while the folder
    is read, or any other error, is False (the cautious answer)."""
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        os.lstat(os.path.join(folder, "."))                    # searchable at all (an EMPTY 0o444 folder lists nothing to examine)
        for n in names:
            os.lstat(os.path.join(folder, n))
    except OSError:
        return False
    return True


def _post_open_records(folder: Path) -> list[str]:
    """The files of a run folder that show the run got past backend.open(), or cannot be shown not to have: every post_open file
    of RUN_FOLDER_WRITES by its presence, a metrics.jsonl with any line that is not a prereg line (or cannot be read), a
    final.json that is not the report of a run refused before the open (or cannot be read), and C0's download.json. Whatever
    prereg.json says, these need a paid booking or a free train.log that vouches for them (`_c0_evidence`)."""
    f, found = Path(folder), []
    if not _examinable(f):
        return ["(the folder cannot be searched)"]                                 # nothing in it can be told from absent: it counts
    for n, (_kind, post_open) in RUN_FOLDER_WRITES.items():
        if not post_open or not os.path.lexists(f / n):
            continue
        try:
            if n == "metrics.jsonl":
                if all(_line_before_the_open(_loads_strict(line)) for line in _read_run_file(f / n).splitlines() if line.strip()):
                    continue
            elif n == "final.json":
                if _final_before_the_open(_loads_strict(_read_run_file(f / n))):
                    continue
        except (OSError, ValueError, AttributeError, TypeError, RecursionError):
            pass                                                                  # unreadable: it cannot be shown to be pre-open
        found.append(n)
    for n in ("download.json", "samples.jsonl", "metrics.json"):      # C0 (train.py) writes these only after its client sampled and stepped
        if os.path.lexists(f / n):
            found.append(n)
    return found


def _unreadable_files(folder: Path) -> list[str]:
    """The money files (metrics.jsonl, final.json, bench_step0.json) of a folder that exist but cannot be read or parsed."""
    f, bad = Path(folder), []
    if not _examinable(f):
        return list(RUN_FOLDER_MONEY_FIELDS)                                        # none of them can be read: all count
    for n in RUN_FOLDER_MONEY_FIELDS:
        if not os.path.lexists(f / n):
            continue
        try:
            if n == "metrics.jsonl":
                for line in _read_run_file(f / n).splitlines():
                    if line.strip() and not isinstance(_loads_strict(line), dict):
                        raise ValueError("a metrics line that is no object")
                    elif line.strip():
                        pass
            elif not isinstance(_loads_strict(_read_run_file(f / n)), dict):
                raise ValueError("a report that is no object")
        except (OSError, ValueError, TypeError, RecursionError):
            bad.append(n)
    return bad


def _unreadable_words(folder: Path) -> str | None:
    bad = _unreadable_files(folder)
    return f"files that cannot be read or understood ({', '.join(_n(x) for x in bad)})" if bad else None


def _shows_money(folder: Path, free: bool = False) -> bool:
    """Whether a run folder shows real spend: a spend record (a checkpoint, a step-0 report), a metrics line with a money field
    above zero (cost, eval or train lines), or a final.json above zero. Anything unreadable counts as money. (A free run's
    money fields are all zero, and its records cost nothing: `free`.)"""
    try:
        if not _examinable(folder):
            return True
        if not free and _post_open_records(folder):
            return True
        return any(os.path.lexists(Path(folder) / n) and _file_shows_money(Path(folder) / n, n) for n in RUN_FOLDER_MONEY_FIELDS)
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        return True


_FRESH_RUN_FILES = ("prereg.json", "train.log", "anti_gaming.json", "metrics.jsonl")     # what a paid run has written when it reserves


def _fresh_own(folder: Path) -> bool:
    """The asking run's own folder, as a reservation sees it, and the ONLY folder a judge may skip: a real directory (not a link)
    that can be examined and holds nothing but regular files of a run that has not opened its client yet (prereg.json, train.log,
    anti_gaming.json, metrics.jsonl), with a readable prereg for a paid model, a train.log (if any) that can be read and names only
    that model, no final.json and no sign of spend. Anything else (a link, a nested folder, a file that cannot be read, a C0
    tasks.jsonl, a hidden or unreadable record) is judged like every other folder."""
    f = Path(folder)
    try:
        if not stat.S_ISDIR(os.lstat(f).st_mode) or not _examinable(f):
            return False
        names = os.listdir(f)
        if "prereg.json" not in names or any(n not in _FRESH_RUN_FILES or not stat.S_ISREG(os.lstat(f / n).st_mode) for n in names):
            return False
        kind, model = _folder_status(f)
        if kind != "paid":
            return False
        if "anti_gaming.json" in names and not isinstance(_loads_strict(_read_run_file(f / "anti_gaming.json")), dict):
            return False                                       # (it is inert, but a file that cannot be read is judged like every other folder)
        if "train.log" in names:
            ids = _log_model_ids(f)
            if _c0_status(f)[0] == "unreadable" or ids is None or not ids <= {model}:
                return False
        return _never_spent(f) and not os.path.lexists(f / "final.json")
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def _runs_root_unexaminable(runs_root) -> str | None:
    """Why runs/ cannot be examined (words for a refusal), or None when it can, or when there is nothing to examine (no such folder,
    or not a folder). It is stat-based, never Path.is_dir (which some Pythons make read an error as "no folder"): runs/ or a folder
    above it that cannot be searched, a symbolic link loop, a runs/ that cannot be listed, and a runs/ that can be listed but not
    searched are all "cannot be examined", and each is said as what it is."""
    try:
        st = os.stat(runs_root)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        return f"it, or a folder above it, cannot be searched ({_exc_text(exc)})"
    if not stat.S_ISDIR(st.st_mode):
        return None
    try:
        os.listdir(runs_root)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"it cannot be listed ({_exc_text(exc)})"
    if not _examinable(runs_root):
        return "it can be listed but not searched"
    return None


def ledger_looks_deleted(runs_root: Path, ledger: Path, skip: str | None = None) -> str | None:
    """The name of a run folder that proves a paid run happened (or cannot be shown not to have), when the ledger is
    missing OR EMPTY (else None). The same rule as clear-orphan: a paid prereg, an unreadable folder or prereg, or any
    sign of real spend (even with no prereg) counts. `skip` is the run asking, whose own folder (its prereg is written
    first) does not count."""
    if not _blank(ledger):
        return None
    if _runs_root_unexaminable(runs_root) is not None:
        return Path(runs_root).name                 # runs/ cannot be examined (it or a folder above it cannot be searched or listed): nothing in it can be shown not to be spend
    if not _isdir_or_unknown(Path(runs_root)):
        return None
    for d in sorted(Path(runs_root).iterdir()):
        if d.name == skip and _fresh_own(d):
            continue
        if _link_state(d) is not None:              # a symlink whose target is gone (or a loop) cannot be judged: it counts as spend
            return d.name
        if not _isdir_or_unknown(d):                # a symlinked folder is followed (stat only): its target is judged
            continue
        kind, _model = _folder_status(d)
        if kind in ("paid", "unreadable") or _c0_evidence(d) is not None or _shows_money(d, free=kind == "free"):
            return d.name
    return None


def same_path(a, b, unsure: bool = True) -> bool:
    """Whether two spellings name one place: equal real paths, one inode, or (a part does not exist yet, so samefile cannot tell)
    the same deepest existing folder and the same names below it. Those names are compared ignoring case (and canonical
    equivalence) only when the volume holding that folder folds case, asked of the file system without writing anything
    (`_folds_case`); a case-sensitive volume keeps `Runs` and `runs` two places. `unsure` is the answer when the volume cannot
    be asked, and when a path cannot be a name at all (an embedded NUL): True for a gate that refuses on a match (a free ledger
    named like a protected file), False for a check that refuses on a mismatch (the pin's place). It raises OSError only when a
    RELATIVE path cannot be made absolute (the working folder is gone or cannot be searched)."""
    try:
        ra, rb = os.path.realpath(a), os.path.realpath(b)
        if ra == rb:
            return True
        try:
            if os.path.samefile(a, b):
                return True
        except OSError:
            pass
        ia, ta, ea = _anchor_parts(ra)
        ib, tb, _eb = _anchor_parts(rb)
        if ia is None or ia != ib:
            return False
        if ta == tb:
            return True
        fold = _folds_case(ea)
        return (unsure if fold is None else fold) and tuple(map(_fold, ta)) == tuple(map(_fold, tb))
    except ValueError:
        return unsure


PIN_NAME = "spend_ledger.pin"


def pin_path(ledger: Path) -> Path:
    """Beside the runs folder, not inside it: renaming or replacing runs/ leaves the pin where it was."""
    return Path(ledger).parent.parent / PIN_NAME


PIN_VERSION = 2
_OWNER_CURE = "restore spend_ledger.jsonl from its backup or ask the owner (nothing here removes or lowers a record)"
_OWNER_DECIDES = ("If a run folder was booked at its run cap because its own evidence is incomplete (a folder holding only "
                  "metrics or only a checkpoint), the owner must decide: restore spend_ledger.jsonl from its backup, or confirm "
                  "the run's real spend. No command books lower.")
_CURE_PINNED = ("Restore spend_ledger.jsonl from its backup so that it matches the pin; or run --mode restore-from-pin, "
                "which only adds: it books each top-level run folder the gate counts that adopt-folder would accept, at its "
                "evidence (or its run cap), SKIPS the others (a nested one, one a ledger line blocks, one with "
                "unreadable files: the gate stays closed on them and the command ends in exit 4), tops the total up to the pin's recorded "
                "spend, then pins the result. If neither fits, ask the owner.")


def _ledger_lines(path: Path) -> list[str]:
    p = Path(path)
    return [l.strip() for l in p.read_text(encoding="utf-8").splitlines() if l.strip()] if _exists_strict(p) else []


def _lines_hash(lines: list[str]) -> str:
    return hashlib.sha256("".join(l + "\n" for l in lines).encode()).hexdigest()


def pin_problem(ledger: Path) -> str | None:
    """Once a paid run has reserved, the pin is a high-water mark of the ledger: its place, its line count, the sha256 of
    those lines in order, and the closed spend (a close may lower an open reservation, so the floor is what has been
    closed; the open reservations are guarded by the line count and the hash). The closed-spend floor therefore only
    catches a forged or swapped pin: damage to the ledger itself is caught by the line count, the hash and the run-folder
    check (`folders_vs_ledger`), which does not depend on the pin at all, so deleting or swapping the pin changes nothing
    there. A ledger that is moved, renamed, missing, empty, shorter, edited in its first lines or cheaper than the floor
    is refused, never started fresh. A pin of the old format is refused with a message, not guessed at."""
    pin = pin_path(ledger)
    try:
        if not _exists_strict(pin):
            return None
    except OSError as exc:                                  # a folder above the pin cannot be searched: it cannot be shown that there is none
        return f"{_n(pin.name)} cannot be examined ({_exc_text(exc)}): {_OWNER_CURE}"
    try:
        rec = json.loads(pin.read_text(encoding="utf-8"))
        pinned = rec["ledger"]
        if not isinstance(pinned, str):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return f"{_n(pin.name)} cannot be read: {_OWNER_CURE}"
    if not same_path(pinned, ledger, unsure=False):
        return (f"the spend ledger is pinned to {_n(pinned)}, not {_n(ledger)}: a moved or renamed runs folder does not start a "
                f"fresh ledger; put it back")
    if rec.get("version") != PIN_VERSION:
        return (f"{_n(pin.name)} is an old-format pin (no line count, hash or spend floor): the ledger cannot be checked "
                f"against it: {_OWNER_CURE}")
    try:
        n, sha, floor = rec["lines"], rec["sha256"], rec["floor_usd"]
        if (isinstance(n, bool) or not isinstance(n, int) or n < 0 or not isinstance(sha, str)
                or isinstance(floor, bool) or not isinstance(floor, (int, float)) or not math.isfinite(floor)):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return f"{_n(pin.name)} cannot be read: {_OWNER_CURE}"
    try:
        lines = _ledger_lines(ledger)
        prior_closed = prior_paid_spend(ledger, closed_only=True)       # a ledger that cannot be read as a ledger is said so FIRST: a count or a hash
    except (OSError, ValueError, TypeError, RecursionError):          # that disagrees with the pin must not send the owner to restore-from-pin
        return f"the spend ledger {_n(Path(ledger).name)} cannot be read against the pin: restore it from its backup"
    if len(lines) < n:
        return (f"the spend ledger has {len(lines)} lines but {n} were pinned: it was truncated, emptied or replaced. "
                + _CURE_PINNED)
    if _lines_hash(lines[:n]) != sha:
        return (f"the first {n} lines of the spend ledger no longer match the pin: it was edited or replaced. "
                + _CURE_PINNED)
    if prior_closed + 1e-9 < floor:
        return (f"the closed spend in the ledger (${prior_closed:.4f}) is lower than the pinned ${floor:.4f}: it was "
                f"edited. " + _CURE_PINNED)
    return None                    # (a blank ledger is caught above: a v2 pin always holds at least one line)


def write_pin(ledger: Path, update: bool = False) -> None:
    """Write the pin (version 2) atomically: place, line count, sha256 of the lines in order, recorded spend (open
    reservations plus closed) and the closed floor. Only a reservation or a close (under the lock, after its ledger
    write) updates an existing pin; `ensure_pin` creates one for a healthy unpinned ledger."""
    check_ledger_path(ledger)                  # the same guard as every other writer: never through a link, never over a folder
    pin = pin_path(ledger)
    if _exists_strict(pin) and not update:
        return
    created = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if _exists_strict(pin):
        try:
            created = json.loads(pin.read_text(encoding="utf-8")).get("created_at", created)
        except (OSError, ValueError, AttributeError, RecursionError):
            pass
    lines = _ledger_lines(ledger)
    tmp = pin.with_name(pin.name + ".tmp")
    try:
        _write_new_file(tmp, (json.dumps({"version": PIN_VERSION, "ledger": os.path.realpath(ledger), "created_at": created,
                                          "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                          "lines": len(lines), "sha256": _lines_hash(lines),
                                          "recorded_usd": prior_paid_spend(ledger),
                                          "floor_usd": prior_paid_spend(ledger, closed_only=True)}) + "\n").encode())
        os.replace(tmp, pin)
    except BaseException:
        with contextlib.suppress(OSError):                         # a failed pin leaves no half-made temp file behind
            if os.path.lexists(tmp) and stat.S_ISREG(os.lstat(tmp).st_mode):
                os.unlink(tmp)
        raise


def update_pin(ledger: Path) -> None:
    write_pin(ledger, update=True)


def ledger_healthy(ledger: Path) -> bool:
    """Non-blank, readable as a ledger, and holding every line of its `.bak` (the clear-orphan health rule)."""
    try:
        if _blank(ledger):
            return False
        _read_ledger(Path(ledger))
        return not _lines_missing(Path(ledger).with_name(Path(ledger).name + ".bak"), ledger)
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def ensure_pin(ledger: Path) -> bool:
    """A live install with a healthy, non-blank ledger and no pin is pinned by the paid gate once every refusal of the gate has
    passed (a gate refusal pins nothing; a refusal from reserve_spend's first, read-only look pins nothing either; it pins when it goes on to take the lock), so renaming runs/ cannot reset the cap
    just because no reservation has been made since the pin existed. Under the lock."""
    if _exists_strict(pin_path(ledger)) or not _exists_strict(ledger):      # nothing to pin: never create a folder or a lock here
        return False
    with ledger_lock(ledger):
        if (_exists_strict(pin_path(ledger)) or not ledger_healthy(ledger)
                or folders_vs_ledger(Path(ledger).parent, ledger) is not None):      # never pin a ledger the folders refute
            return False
        write_pin(ledger)
        return True


def _final_status(folder: Path) -> str | None:
    try:
        st = _loads_strict(_read_run_file(Path(folder) / "final.json")).get("status")
        return st if isinstance(st, str) else None
    except (OSError, ValueError, AttributeError, RecursionError):
        return None


def _final_is_exempt(folder: Path) -> bool:
    """A final.json that is no sign of a missing close line: the ledger-failure stamp, or the report of a run that stopped BEFORE
    the open (a refusal or a partly done reservation: its reservation, if any, is open and counts its whole cap)."""
    st = _final_status(folder)
    return st == "INVALID_LEDGER" or (st is not None and st.startswith(PRE_OPEN_STATUSES))


def _fold(name: str) -> str:
    """A name as a case-folding, normalization-insensitive volume (APFS) reads it: canonical form, then full case folding (the
    owner's APFS makes `ss` and `ß` one name, and so does `str.casefold`). Used by `_anchor`, where reading two names as one is the
    cautious way for a gate that refuses on a match, and by `same_path` only where the volume holding the names folds case
    (`_folds_case`); a volume that folds less (NTFS, exFAT: canonical forms or full folding kept apart) would read two of its
    names as one here, which a check that refuses on a MISMATCH (the pin's place) must not rely on."""
    return unicodedata.normalize("NFD", name).casefold()


def _anchor_parts(path: str):
    """(identity (device, inode) of the deepest part of `path` that exists, the names below it that do not, as spelled, and the
    path of that existing part). Identity is None when not even the top can be examined."""
    tail = []
    cur = path
    while True:
        try:
            st = os.stat(cur)
            return (st.st_dev, st.st_ino), tuple(tail), cur
        except OSError:
            pass
        parent = os.path.dirname(cur)
        if parent == cur:
            return None, tuple(tail), cur                 # not even the top can be examined
        tail.insert(0, os.path.basename(cur))
        cur = parent


def _anchor(path: str):
    """Where a fully resolved path stands: the identity of the deepest part of it that exists, and the (folded) names of the
    parts below that do not exist yet. A folder that is not made yet is thereby found by its name, and one that exists by its
    identity (so a case variant or a /System/Volumes/Data spelling is the same place). The names are folded always: this is the
    reading of a gate that refuses on a match (`_sits_inside`); `same_path` folds only where the volume does."""
    ident, tail, _existing = _anchor_parts(path)
    return ident, tuple(_fold(n) for n in tail)


_ASCII_CASE_SWAP = str.maketrans("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ", "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")


def _swap_ascii_case(name: str) -> str:
    """`name` with the case of its ASCII letters swapped, and every other character (a dotless i, an eszett, an accent) kept: a
    volume that folds case folds those the same way for Latin letters, but `str.swapcase` turns a dotless i into an I, which a
    volume that folds case does not read as the same name."""
    return name.translate(_ASCII_CASE_SWAP)


def _folds_case_inside(folder, dev) -> bool | None:
    """The answer of the volume holding `folder` (device `dev`), asked through a name INSIDE it (when `folder` is a mount point the
    name of the folder itself lives in the volume above it, which may fold case differently): look up a case variant of a listed
    name that has an ASCII letter and lives on the same volume. None when there is no such name (an empty folder) or it cannot be asked."""
    try:
        names = sorted(os.listdir(folder))[:64]
    except OSError:
        return None
    for n in names:
        variant = _swap_ascii_case(n)
        if variant == n:
            continue
        try:
            here = os.lstat(os.path.join(folder, n))
            if here.st_dev != dev:
                continue                                  # a mount inside it: that name belongs to another volume
            try:
                return os.path.samestat(here, os.lstat(os.path.join(folder, variant)))
            except FileNotFoundError:
                return False
        except OSError:
            return None
    return None


def _folds_case(folder) -> bool | None:
    """Whether the volume holding the existing `folder` treats names that differ in case as one: asked by looking up a case
    variant (ASCII letters only) of the folder's own name (or of the nearest ancestor's name that has letters, on the same volume),
    or, when the folder is itself a mount point (its own name lives in the volume above it), of a name inside it, and comparing
    what it finds. Writes nothing. None when it cannot be told (no name with letters, or the variant cannot be examined)."""
    cur = os.fspath(folder)
    try:
        dev = os.stat(cur).st_dev
    except OSError:
        return None
    while True:
        parent, name = os.path.split(cur)
        if not name:
            return None
        try:
            if os.stat(parent).st_dev != dev:               # cur is a mount point: its name is read by the volume above, not by its own
                return _folds_case_inside(cur, dev)
        except OSError:
            return None
        variant = _swap_ascii_case(name)
        if variant != name:
            try:
                return os.path.samestat(os.stat(cur), os.stat(os.path.join(parent, variant)))
            except FileNotFoundError:
                return False
            except OSError:
                return None
        cur = parent


def _folders_reached_from(root) -> set:
    """Identities of `root` and of every folder under it that the runs scan can reach, following links to folders (as
    `_scan_folders` does, at any depth up to its limit): a file made in any of them shows up under runs/."""
    seen: set = set()
    stack = [(os.fspath(root), 0)]
    while stack:
        d, depth = stack.pop()
        key = _dir_key(Path(d))
        if key is None or key in seen:
            continue
        seen.add(key)
        if depth > MAX_WALK_DEPTH + 1:
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            q = os.path.join(d, n)
            if os.path.isdir(q):
                stack.append((q, depth + 1))
    return seen


def _sits_inside(path, folder, scan_links: bool = True) -> bool:
    """Whether `path` is in `folder` or below it. It is, when ANY reading of it is: as it is SPELLED (every `..` collapsed by
    name, no link followed: what a person sees under runs/), as it REALLY is (os.path.realpath: every `..` collapsed and every
    link on the way followed), or (`scan_links`) when the folder it really sits in is one that the runs scan reaches by a link
    inside the folder (a link in runs/ that leads out, however it was walked to: `into_sub/../out/f`). The last name of `path`
    itself is not followed (a file is judged by the folder it sits in; a leaf link is caught later by O_NOFOLLOW on the free log
    write); a path that ends in `.`, `..` or a slash is judged as the folder it names. Each ancestor is compared with `folder` by
    identity (device and inode), so a /System/Volumes/Data spelling or a case variant is the same place. Neither side has to
    exist: a folder (or a path) that is not made yet is judged by its name below the deepest part that does. A path that only
    LOOKS inside (`runs/../x`, or `../x` from inside runs/) is outside. A link loop on the way raises OSError (ELOOP): the path
    cannot be judged, and the caller refuses. `scan_links=False` is the plain two-reading answer (for a path already resolved)."""
    p = os.fspath(path)
    names_folder = os.path.basename(p) in ("", ".", "..")
    dir_part = p if names_folder else (os.path.dirname(p) or ".")
    if scan_links:
        try:
            os.stat(dir_part)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise
    real_root = os.path.realpath(folder)
    root = _anchor(real_root)
    real_dir = ""
    for fix in (os.path.abspath, os.path.realpath):
        cur = fix(dir_part)
        real_dir = cur
        while True:
            if _anchor(cur) == root:
                return True
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    if scan_links and os.path.isdir(real_root):
        return _anchor_parts(real_dir)[0] in _folders_reached_from(real_root)
    return False


_ARCHIVE_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"\x1f\x8b", b"BZh", b"\xfd7zXZ\x00", b"\x28\xb5\x2f\xfd",
                  b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07")


def _is_archive_bytes(head: bytes) -> bool:
    """zip, gzip, bzip2, xz, zstd, 7z, rar magic at the start, or tar's `ustar` at offset 257."""
    return head.startswith(_ARCHIVE_MAGIC) or head[257:262] == b"ustar"


def _ignorable_file(d: Path) -> bool:
    """A regular file (never a symlink or a directory) that cannot hold a run or spend lines: OS metadata (.DS_Store,
    .localized, Icon\\r, AppleDouble ._*), nohup.out, and plain log files (*.log, *.console.log), AND whose first bytes are
    not an archive or compression magic (a zip renamed .log is an archive) and that can be read. Everything else (an
    archive, a .json/.jsonl/.txt/.bak/.db copy, a file with no extension, a hidden `.x.zip`, a link) is refused: when
    unsure the scan fails closed."""
    if os.path.islink(d) or not d.is_file():
        return False
    n = d.name
    if not (n in (".DS_Store", ".localized", "Icon\r", "nohup.out") or n.startswith("._") or n.endswith(".log")):
        return False
    try:
        with open(d, "rb") as fh:
            head = fh.read(512)
    except OSError:
        return False
    return not _is_archive_bytes(head)


_LINE_BLOCKS_ADOPT = ("adopt-folder refuses it, because the ledger already has a line for that run id (under that spelling, another case or "
                      "another model): the owner decides what it cost (confirm the run's real spend, or put an earlier copy of "
                      "spend_ledger.jsonl back if that line is wrong). This gate never advises removing it")
_OWNER_FOLDER = ("its name cannot be given to a command (it is not a plain run id: no leading dot and no leading dash, "
                 "1 to 64 characters of A-Z a-z 0-9 . _ -), so no command can book it: the owner decides what it cost (restore spend_ledger.jsonl "
                 "from its backup, or confirm the run's real spend). This gate never advises moving or removing it")
MAX_WALK_DEPTH = 8                                      # sub-folders below runs/ that the scan will descend through


def _n(name) -> str:
    """A folder name made safe to print in a refusal: anything but letters, digits and . _ - / becomes a \\xNN, \\uNNNN
    or \\UNNNNNNNN escape (so a newline, a space or an escape code in a name can never make a line, or a command, of its own)."""
    try:
        text = str(name)
    except ValueError:                              # a value too long for Python to print (an int over 4300 digits, or a container of one): say what is left
        text = f"int-of-{name.bit_length()}-bits" if isinstance(name, int) else f"{type(name).__name__}-too-long-to-print"
    out = []
    for c in text:
        if c.isascii() and (c.isalnum() or c in "._-/"):
            out.append(c)
        elif ord(c) < 0x100:
            out.append(f"\\x{ord(c):02x}")
        elif ord(c) < 0x10000:
            out.append(f"\\u{ord(c):04x}")
        else:
            out.append(f"\\U{ord(c):08x}")
    return "".join(out)


def _exc_text(exc, limit: int | None = None) -> str:
    """An exception made safe to print in one line. Our own LedgerRefused/LedgerPartial texts are built from escaped parts. An
    OSError gives its type, its strerror and the escaped file name(s) (the path carries the spaces of a folder name); any
    other exception gives its type and its escaped text (URLs and queries scrubbed first). Never `str(exc)` raw."""
    name = type(exc).__name__
    if isinstance(exc, LedgerRefused):
        return _safe_line(scrub(str(exc)))               # built from escaped parts; control characters are escaped once more
    if isinstance(exc, OSError) and (exc.strerror or exc.filename is not None):
        parts = [name]
        if exc.strerror:
            parts.append(_safe_line(exc.strerror))
        if exc.filename is not None:
            parts.append(_n(scrub(exc.filename)))
        if getattr(exc, "filename2", None) is not None:
            parts.append("-> " + _n(scrub(exc.filename2)))
        return ": ".join(parts)
    text = scrub(str(exc))
    return f"{name}: {_n(text[:limit] if limit else text)}"


_UNLISTABLE = ("cannot be listed (no permission to read it, or it changed while it was read): it is treated as spend; the owner "
               "decides what it holds (restore its permissions so the gate can judge it; this gate never advises moving it out or "
               "removing it)")


def _command_name(name: str) -> bool:
    """Whether a folder name can be given to `--run-id` on the command line: a plain run id (no leading dot) that does not
    start with "-" either (argparse would read `--run-id -x` as an option and exit 2)."""
    return bool(c0()._RUN_ID.fullmatch(name)) and not name.startswith("-")


def _link_state(d: Path) -> str | None:
    """None for a path that resolves (or is no link); "loop" for a symlink loop (`x -> x`, or a ring of links); "gone" for a
    symlink whose target does not exist."""
    if not os.path.islink(d):
        return None
    try:
        os.stat(d)
    except OSError as exc:
        return "loop" if exc.errno == errno.ELOOP else "gone"
    return None


def _pinned_and_healthy(ledger: Path) -> bool:
    """A ledger that holds lines, matches its `.bak` and matches its pin (and HAS a pin): the only state in which a missing
    reservation line can be told from a cut one."""
    try:
        return _exists_strict(pin_path(ledger)) and ledger_healthy(ledger) and pin_problem(ledger) is None
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def _c0_words(folder: Path) -> str:
    """What the evidence in a folder is, said truthfully, by its reason (see `_c0_evidence`)."""
    why = _c0_evidence(folder)
    if why == "paid":
        return "evidence of a paid model (its train.log names one)"
    if why == "pair":
        return "a tasks.jsonl without its train.log (C0's pair is incomplete, so the model of this folder is unknown)"
    if why == "post_open":
        records, bad = _post_open_records(folder), _unreadable_files(folder)
        parts = []
        if [x for x in records if x not in bad]:
            parts.append("files written only after the paid backend opened (" + ", ".join(x for x in records if x not in bad)
                         + ") that no free train.log vouches for")
        if [x for x in records if x in bad]:
            parts.append(_unreadable_words(folder) or "")
        return " and ".join(parts) + ", so it may hide a paid run"
    return ("C0-style evidence (a train.log that cannot be read or understood or tied to a free model) that cannot be read "
            "or understood or tied to a free model, so it may hide a paid run")


def _remedy(d: Path, ledger: Path) -> str:
    """The command that actually clears a folder the ledger has no line for. Never clear-orphan unless the ledger is
    healthy and pinned (otherwise a cut reservation looks like an orphan): then adopt-folder, which books what the folder's own files show, or its run cap when they are incomplete."""
    link = _link_state(d)
    if link == "loop":
        return ("it is a symbolic link loop: the owner decides what it led to (this gate never advises removing the link "
                "or moving it out)")
    # (a link whose target cannot be stat-ed is "gone"; one that stats has a target that exists, so no second test is needed)
    if link == "gone":
        return "restore its target (removing the link would hide whatever it led to), then re-run the gate"
    if not _command_name(d.name):
        return _OWNER_FOLDER
    if os.path.islink(d):
        return "it is " + _link_words(_link_kind(d, Path(ledger).parent)) + ", then re-run the gate"
    kind, _m = _folder_status(d)
    if kind == "unreadable" or _unreadable_files(d) or close_evidence(d, kind) is None:
        return (f"repair it first (restore its permissions or contents; do not remove it), then record it with "
                f"--mode adopt-folder --run-id {d.name}")           # d.name matched the run-id pattern (_command_name) above
    if kind == "paid" and os.path.islink(d / "prereg.json"):
        return (f"its prereg.json is a symbolic link, so it cannot be cleared as an orphan: record it with --mode adopt-folder "
                f"--run-id {d.name}, which books what its own files show, or its run cap when they are incomplete (the owner may prefer to decide)")    # d.name: pattern ok
    if kind in ("paid", "free", "none") and _c0_evidence(d) is not None and _is_file_strict(d / "prereg.json") \
            and not (kind == "paid" and _only_a_never_spent_run(d, _m)):
        return (f"it holds {_c0_words(d)} next to its prereg.json, so it cannot "
                f"be cleared as an orphan: record it with --mode adopt-folder --run-id {d.name}, which books its evidence or its "
                f"run cap")                                                                  # d.name matched the run-id pattern above
    if kind == "paid" and not _is_file_strict(d / "prereg.json"):
        return (f"it is a C0-style folder (a train.log naming a non-free model, no prereg.json), so it cannot be cleared as an "
                f"orphan: record it with --mode adopt-folder --run-id {d.name}, which books its evidence or, with none, the "
                f"largest run cap ($25: the owner may prefer to decide what it cost)")   # d.name matched the run-id pattern above
    if kind == "paid" and _never_spent(d):
        if _pinned_and_healthy(ledger):
            return (f"it stopped before it reserved: clear it with --mode clear-orphan --run-id {d.name}; if it did spend, "
                    f"record it with --mode adopt-folder --run-id {d.name}")
        return (f"the ledger is not healthy and pinned, so a cut reservation cannot be told from an orphan: record it with "
                f"--mode adopt-folder --run-id {d.name}, which books what its own files show, or its run cap when they are incomplete (it can only add)")
    return f"record it with --mode adopt-folder --run-id {d.name} (its spend is taken from its own cost evidence, its run cap if that is incomplete)"


def _dir_key(path: Path):
    """(device, inode) of a folder, following links: the identity the scan uses to never visit one folder twice."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _isdir_or_unknown(path: Path) -> bool:
    """Path.is_dir(), except that an error (a parent that can be read but not searched raises PermissionError) means "cannot
    tell", which is treated as a folder: the caller then fails to list it and refuses it as spend."""
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False                                    # not there (or a dangling link): it cannot be a folder
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return False                                # a loop is no folder
        return True                                     # any other error means "cannot tell": treated as a folder


def _holds_run(x: Path, depth: int = 0, seen: set | None = None) -> bool:
    """Whether a folder, or anything below it, holds a run marker file (or cannot be read, nests too deep to judge, or is
    reached a second time through a link: a loop is never walked twice)."""
    seen = set() if seen is None else seen
    key = _dir_key(x)
    if key is not None:
        if key in seen:
            return True
        seen.add(key)
    try:
        names = os.listdir(x)
    except OSError:
        return True
    if _has_run_marker(names) or depth >= 6:
        return True
    if not _examinable(x):
        return True                                       # listed but not searched (even when empty): nothing in it can be told from absent
    return any(_holds_run(x / n, depth + 1, seen) for n in names if _isdir_or_unknown(x / n))


def _scan_folders(runs_root: Path, ledger: Path, skip: str | None = None):
    """The scan behind `folders_vs_ledger`: yields (adoptable, rel, path, message) for every entry of runs/ that the
    ledger does not cover. `adoptable` is True for a top-level run folder that `--mode adopt-folder` can book."""
    root = Path(runs_root)
    try:
        if not stat.S_ISDIR(os.stat(root).st_mode):
            return
    except (FileNotFoundError, NotADirectoryError):
        return                                           # no runs folder: nothing to scan
    except OSError as exc:                               # runs/ or a folder above it cannot be searched (or loops): what it holds is unknown
        yield (False, "runs", root, f"folder runs/ cannot be examined ({_exc_text(exc)}): it is treated as spend; the owner decides "
                                    f"what it holds (this gate never advises moving it out or removing it)")
        return
    try:
        os.listdir(root)
    except FileNotFoundError:
        return                                           # it vanished while it was read: nothing to scan
    except OSError:
        yield (False, "runs", root, "folder runs/ " + _UNLISTABLE)       # (it cannot be READ: not "read but not searched")
        return
    if not _examinable(root):
        yield (False, "runs", root, f"folder runs/ cannot be examined (it can be read but not searched): it is treated as spend; the owner "
                                    f"decides what it holds (this gate never advises moving it out or removing it)")
        return
    try:
        recs = _read_ledger(ledger) if _exists_strict(ledger) else []
    except (OSError, ValueError, TypeError, RecursionError):
        return                                           # (an unreadable ledger is refused by the other checks)
    def paid_line(r):                                     # a free-model line books no paid spend (it could be a forged $0 line)
        return not (r["model"] in PRICES and not is_paid(r["model"]))
    cleared = {r["run_id"]: r["model"] for r in recs if r["run_id"] and r["event"] == "orphan_cleared"}
    ids = {r["run_id"] for r in recs if r["run_id"]}
    closed = {r["run_id"] for r in recs if r["event"] == "close" and r["run_id"] and paid_line(r)}
    booked = {r["run_id"] for r in recs if r["run_id"] and r["event"] != "orphan_cleared" and paid_line(r)}   # a clearing books nothing

    def judge(d: Path, rel: str):
        kind, _model = _folder_status(d)
        if kind == "unreadable" and _prereg_or_folder_unreadable(d):      # (an unreadable LOG alone is C0 evidence: a paid booking covers it)
            return False, f"run folder {_n(rel)} (or its prereg or log) cannot be read or understood: treated as spend; repair it (do not remove it: that would hide its spend)"
        c0_paid = _c0_evidence(d) is not None        # C0 evidence of a paid model, whatever prereg.json says: only a booking covers it
        shows = kind == "paid" or c0_paid or (kind in ("none", "free") and _shows_money(d, free=kind == "free"))
        if not shows:
            return None
        nested = "/" in rel
        # `_adopt_blocker` is the one test of what `_adopt_plan` accepts (a ledger line of any model or spelling, a kind that cannot be
        # read, cost evidence that cannot be read). It judges every folder by its own name, a nested one as if it were moved back into
        # runs/ (the advice for it is "move it back, then adopt-folder", so it must hold after the move). `can_adopt` (a TOP-LEVEL plain
        # folder it accepts) is what restore-from-pin books; adopt-folder is advised only where `evidence_ok`, and a folder a ledger
        # line blocks says the owner decides, nested or not.
        named = _command_name(d.name) and not os.path.islink(d)
        eligible = not nested and named
        _mine, _res, refusal, by_line = _adopt_blocker(root, recs, d, d.name, kind)
        evidence_ok = refusal is None
        can_adopt = eligible and evidence_ok
        owner_only = _LINE_BLOCKS_ADOPT if (named and by_line) else None
        cleared_ok = d.name in cleared and d.name not in booked and _only_a_never_spent_run(d, cleared[d.name])
        covered = d.name in booked or cleared_ok               # only a PAID booking (or a clearing of a never-spent run) covers evidence of spend
        if not covered:
            if c0_paid:
                what = f"holds {_c0_words(d)}"
            elif _unreadable_files(d):
                what = f"holds {_unreadable_words(d)}"
            else:
                what = "shows a paid run or real spend"
            has = (f"the spend ledger's only line for it is a clearing or a free-model line, which books no paid spend"
                   if d.name in ids else
                   "the spend ledger has no line for it under that exact name" if by_line else "the spend ledger has no line for it")
            return can_adopt, (f"run folder {_n(rel)} {what} but {has}: the ledger "
                                  f"was cut or replaced, or the folder was never ledgered. "
                                  + (owner_only if owner_only else
                                     (f"Move it back into runs/ first, then " if nested and _command_name(d.name) and not os.path.islink(d) else "")
                                     + _remedy(d, ledger)))
        if (kind == "paid" and not cleared_ok and _exists_strict(d / "final.json") and d.name not in closed
                and not _final_is_exempt(d)):
            return can_adopt, (f"run folder {_n(rel)} shows a finished paid run but the spend ledger has no close line for it: the ledger "
                                  f"was cut or replaced. Restore it from its backup or from the run folders' final.json, "
                                  + (("or: " + _remedy(d, ledger)) if (os.path.islink(d) or not _command_name(d.name))
                                     else ("or: " + owner_only) if owner_only
                                     else ("or: " + ("move it back into runs/ first, then " if nested else "") + _remedy(d, ledger)) if not evidence_ok
                                     else ("or move it back into runs/ first, then record its spend with --mode adopt-folder --run-id "
                                           + _n(d.name)) if nested
                                     else f"or record the folder's spend with --mode adopt-folder --run-id {_n(d.name)}"))
        return None

    def nested_runs(d: Path, rel: str):
        """Folders inside a run folder that hold run files: a run folder inside a run folder would never be judged."""
        if not _examinable(d):
            return                                                    # the folder itself is reported as unreadable by `judge`
        try:
            subs = sorted(x for x in d.iterdir() if _isdir_or_unknown(x))
        except OSError:
            yield (False, rel, d, f"folder {_n(rel)} " + _UNLISTABLE)
            return
        for x in subs:
            if os.path.islink(x) and _holds_run(x):
                yield (False, rel + "/" + x.name, x,
                       f"run folder {_n(rel)} holds {_n(x.name)}, which is " + _link_words(_link_kind(x, root))
                       + "; what it leads to could hide spend, so it is treated as spend")
            elif _holds_run(x):
                named = _command_name(x.name)
                if named:                                             # the advice is "move it out, then adopt-folder": it must hold after the move
                    nkind, _nm = _folder_status(x)
                    _l, _r, why, by_line = _adopt_blocker(root, recs, x, x.name, nkind)
                else:
                    why = by_line = None
                yield (False, rel + "/" + x.name, x,
                       f"run folder {_n(rel)} holds a nested folder {_n(x.name)}/ with run files in it (a run folder inside a run "
                       f"folder): its spend could be hidden, so it is treated as spend; "
                       + (_OWNER_FOLDER if not named else _LINE_BLOCKS_ADOPT if by_line else
                          f"move it out to its own folder directly in runs/ (it must stay inside runs/), repair it first (restore its "
                          f"permissions or contents; do not remove it), then record it with --mode adopt-folder --run-id {_n(x.name)}" if why else
                          f"move it out to its own folder directly in runs/ (it must stay inside runs/), then record it with "
                          f"--mode adopt-folder --run-id {_n(x.name)}"))

    seen = {k for k in (_dir_key(root),) if k is not None}               # every folder is visited once: the scan is linear

    def walk(base: Path, rel_base: str, depth: int = 0):
        top = not rel_base
        try:
            entries = sorted(base.iterdir())
        except OSError:
            yield (False, rel_base.rstrip("/") or "runs", base, f"folder {_n(rel_base) or 'runs/'} " + _UNLISTABLE)
            return
        if not _examinable(base):                         # listed but not searched: every entry would read as absent (or as a file)
            first = entries[0] if entries else base       # (an empty folder that cannot be searched has no entry to name: it names itself)
            shown = rel_base + first.name if entries else (rel_base.rstrip("/") or "runs")
            who = "a folder above it" if entries else "it"       # (an entry is blamed on the folder holding it; an empty folder is itself the one)
            yield (False, shown, first, f"{_n(shown)} cannot be examined ({who} can be read but "
                                        f"not searched): it is treated as spend; the owner decides what it holds (this gate "
                                        f"never advises moving it out or removing it)")
            return
        for d in entries:
            rel = rel_base + d.name
            link = _link_state(d)
            if link == "loop":
                yield (False, rel, d, f"run folder {_n(rel)} is a symbolic link loop and cannot be judged: treated as spend; the "
                                      f"owner decides what it led to (this gate never advises removing the link or moving it out)")
                continue
            if link == "gone":
                yield (False, rel, d, f"run folder {_n(rel)} is a symbolic link whose target is gone and cannot be judged: treated as spend; "
                                      f"restore its target (removing the link would hide whatever it led to)")
                continue
            try:
                is_folder = d.is_dir()
            except OSError:                                   # e.g. PermissionError: the parent can be read but not searched
                yield (False, rel, d, f"{_n(rel)} cannot be examined (a folder above it can be read but not searched): it is "
                                      f"treated as spend; the owner decides what it holds (this gate never advises moving it out "
                                      f"or removing it)")
                continue
            if is_folder:
                if d.name == skip and top and _fresh_own(d):
                    continue
                key = _dir_key(d)
                if key is not None:
                    if key in seen:
                        yield (False, rel, d, f"{_n(rel)} in runs/ is a folder already reached by another path (a symbolic link loop, "
                                              f"or two links to one folder): it is treated as spend; the owner decides what it "
                                              f"holds (this gate never advises moving it out or removing it)")
                        continue
                    seen.add(key)
                try:
                    names = os.listdir(d)
                except OSError:
                    yield (False, rel, d, f"folder {_n(rel)} " + _UNLISTABLE)      # never an empty listing: refused, at any depth
                    continue
                if _has_run_marker(names):
                    bad = judge(d, rel)
                    if bad:
                        yield bad[0], rel, d, bad[1]
                    yield from nested_runs(d, rel)
                elif depth >= MAX_WALK_DEPTH:
                    yield (False, rel, d, f"{_n(rel)} in runs/ is nested more than {MAX_WALK_DEPTH} folders deep and cannot be "
                                          f"judged: it is treated as spend; the owner decides what it holds (this gate never "
                                          f"advises moving it out or removing it)")
                else:
                    yield from walk(d, rel + "/", depth + 1)        # a container (an archive folder): its run folders are judged too
            elif not (_ignorable_file(d) or (top and d.name in KNOWN_RUNS_FILES and d.is_file() and not os.path.islink(d))):
                yield (False, rel, d, f"{_n(rel)} in runs/ is not a run folder or a known ledger file (a zip, an archive, a stray "
                                      f"file): it could hide a run's spend, so it is treated as spend; restore it: extract an "
                                      f"archive back into runs/ as its run folder if that folder is not there. It stays "
                                      f"treated as spend even then, until the owner has checked it and decided: this gate never "
                                      f"advises moving it out or removing it")
    yield from walk(root, "")


def folders_vs_ledger(runs_root: Path, ledger: Path, skip: str | None = None) -> str | None:
    """The run folders are an independent record of what ran. On EVERY paid gate and reservation (not only when the
    ledger is blank, and whatever the pin says), scanning runs/ recursively (a run folder moved into a sub-folder is
    still found, and so is one nested inside another run folder): for each run folder that shows a paid prereg, or real
    spend, the ledger must hold a line for that run id; a paid folder with a final.json (a finished run) must also have
    its close line (unless its final.json says the close could not be written; a garbled final.json never exempts it). A
    folder that cannot be read, or a symlink whose target is gone, counts as spend, and so does any entry in runs/ that is
    neither a run folder nor one of the known ledger files (a zip, an archive, a stray file: never advised to be removed).
    C0 folders (no prereg, a train.log naming a free model) are free. A message naming the entry and a command that clears
    it, or None. `skip` is the asking run's own FRESH folder only."""
    for _adoptable, _rel, _d, msg in _scan_folders(runs_root, ledger, skip):
        return msg
    return None


def _why_counted(folder: Path) -> str:
    """Why a run folder counts as spend while the ledger is blank, said truthfully: a folder that cannot be listed or read
    is only treated as spend (nobody knows what it holds); one that shows a paid prereg or real spend 'used a paid model'."""
    name = _n(Path(folder).name)
    if _link_state(Path(folder)) is not None:
        return f"run folder {name} is a symbolic link that cannot be followed, so it is treated as spend"
    try:
        os.listdir(folder)
    except FileNotFoundError:
        pass
    except OSError:
        return f"run folder {name} cannot be listed, so it is treated as spend"
    if not _examinable(folder):
        return f"run folder {name} can be listed but not searched, so it is treated as spend"
    kind, _m = _folder_status(folder)
    if kind == "unreadable" and _prereg_or_folder_unreadable(folder):      # (a log or a pair problem is worded by _c0_words below)
        return f"run folder {name} (or its prereg or log) cannot be read or understood, so it is treated as spend"
    if _c0_evidence(folder) is not None:
        return f"run folder {name} holds {_c0_words(folder)}, so it is treated as spend"
    if _unreadable_files(folder):
        return f"run folder {name} holds {_unreadable_words(folder)}, so it is treated as spend"
    return f"run {name} used a paid model or shows spend"


def ledger_missing_reason(runs_root: Path, ledger: Path, skip: str | None = None) -> str | None:
    """Why a paid run may not start although the ledger shows nothing: the pin says it moved or went missing; or the
    ledger is missing or empty and either its `.bak` holds records, or a run folder shows a paid run (or runs/ cannot be
    examined); or the ledger has content but lacks lines of its `.bak`, fails its pin, or a run folder is not covered by it.
    None when none of that is so: the ledger has content that its `.bak`, its pin and the run folders all agree with, or it is
    missing or empty and nothing shows that a paid run ever happened."""
    try:
        pinned = _exists_strict(pin_path(ledger))
    except OSError as exc:
        return f"the pin of the spend ledger cannot be examined ({_exc_text(exc)}): {_OWNER_CURE}"
    problem = pin_problem(ledger)
    if problem and "pinned to" in problem:
        return problem
    bak = Path(ledger).with_name(Path(ledger).name + ".bak")
    if not _blank(ledger):
        if _lines_missing(bak, ledger):                 # a truncated ledger would hide spend that the backup still knows
            return f"the spend ledger lacks lines that {_n(bak.name)} holds: restore from .bak"
        if problem:
            return problem
        return folders_vs_ledger(runs_root, ledger, skip)         # the folders vouch for the ledger, pin or no pin
    if not _blank(bak):
        return f"the spend ledger is missing or empty but {_n(bak.name)} holds records: restore from .bak"
    unexaminable = _runs_root_unexaminable(runs_root)
    if unexaminable:                                    # runs/ itself: no run folder to name, so no folder is blamed and no command is advised
        return (f"the spend ledger is missing or empty and runs/ cannot be examined ({unexaminable}): it is treated as spend, and the "
                f"owner decides what it holds: {_OWNER_CURE}")
    gone = ledger_looks_deleted(runs_root, ledger, skip)
    if gone:
        what = _why_counted(Path(runs_root) / gone)
        if pinned:
            try:
                _pin_for_restore(ledger)                  # name restore-from-pin only when the pin can be restored from
            except LedgerRefused as exc:
                return f"the spend ledger is missing or empty although {what} and a ledger was pinned, but {_exc_text(exc)}"
            return (f"the spend ledger is missing or empty although {what} and a ledger was pinned. "
                    + _CURE_PINNED)
        return (f"the spend ledger is missing or empty but {what}: restore the ledger from its backup "
                f"({_n(Path(ledger).name)}.bak) or from the run folders' final.json; or, for that folder: "
                + _remedy(Path(runs_root) / gone, ledger))
    return problem or folders_vs_ledger(runs_root, ledger, skip)


def _never_spent(folder: Path) -> bool:
    """A run folder that shows no sign of spend: no post-open record (a metrics line other than the prereg line, a step-0 report,
    a checkpoint, a final.json that is not a pre-open refusal's) and no money field above zero at any depth. Anything
    unreadable counts as spend."""
    try:
        if _post_open_records(folder):                    # (a folder that cannot be searched has a record: see _post_open_records)
            return False
        return not any(os.path.lexists(folder / n) and _file_shows_money(folder / n, n) for n in RUN_FOLDER_MONEY_FIELDS)
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        return False


def _paid_prereg_model(folder: Path) -> str | None:
    kind, model = _folder_status(folder)
    return model if kind == "paid" else None


_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,127}")        # what a model id may look like before it is written anywhere
RUN_MARKERS = tuple(RUN_FOLDER_WRITES) + ("prereg.json.cleared", "tasks.jsonl", "samples.jsonl", "metrics.json", "download.json")
_RUN_MARKERS_CF = frozenset(m.casefold() for m in RUN_MARKERS)             # file names are matched case-insensitively (APFS is)


def _has_run_marker(names) -> bool:
    return any(n.casefold() in _RUN_MARKERS_CF for n in names)
KNOWN_RUNS_FILES = (LEDGER_NAME, LEDGER_NAME + ".bak", LEDGER_NAME + ".bak.tmp", LOCK_NAME)


LOG_MAX_BYTES = 4 * 1024 * 1024                          # a train.log bigger than this is not read: it is "unreadable"
_LOG_MODEL = re.compile(r"\bmodel=[ \t]*([^;\s]*)")           # every line of a C0 or C1 train.log names its model this way


def _free_model_ids() -> set:
    """Every model id that is provably free: C0's allowlist and the free rows of the price table."""
    return set(c0().FREE_MODEL_IDS) | {m for m in PRICES if not is_paid(m)}


def _c0_status(folder: Path) -> tuple[str, str | None]:
    """What a folder's train.log (the run's own record of its model) proves, read WHOLE (never just its first lines, never
    just its first match): ("none", None) with no train.log and no tasks.jsonl; "free" when every model id it names is on the
    free list; "paid" (with that model) when ANY id it names is not; "unreadable" when anything cannot be read or understood
    (a tasks.jsonl without its train.log, a log that is a link, not a plain file or over LOG_MAX_BYTES, a log that names no
    model, an id with odd characters). Whatever prereg.json says, "paid" and "unreadable" need a booking."""
    f = Path(folder)
    try:
        if not _examinable(f):
            return "unreadable", None                     # a folder that cannot be searched: its log cannot be told from absent
        has_log, has_tasks = os.path.lexists(f / "train.log"), os.path.lexists(f / "tasks.jsonl")
        if not has_log and not has_tasks:
            return "none", None
        if not has_log:
            return "unreadable", None                     # C0's pair is incomplete: the model of this folder is unknown
        if os.path.islink(f / "train.log"):
            return "unreadable", None
        st = os.stat(f / "train.log")
        if not stat.S_ISREG(st.st_mode) or st.st_size > LOG_MAX_BYTES:
            return "unreadable", None
        text = _read_run_file(f / "train.log", LOG_MAX_BYTES, "replace")
    except OSError:
        return "unreadable", None
    ids = _LOG_MODEL.findall(text)
    if not ids:
        return "unreadable", None
    free = _free_model_ids()
    paid = next((m for m in ids if _MODEL_ID.fullmatch(m) and m not in free), None)
    if paid is not None:
        return "paid", paid
    if any(not _MODEL_ID.fullmatch(m) for m in ids):     # a model id with a control character in it is never written down
        return "unreadable", None
    return "free", ids[0]


def _c0_evidence(folder: Path) -> str | None:
    """Why a folder's evidence needs a BOOKING (whatever its prereg.json says: a free one can be planted), or None when every
    signal proves it free (or there is none): "paid" (its train.log names a model that is not free); "pair" (a tasks.jsonl without
    its train.log); "unreadable" (a train.log that cannot be read or tied to a free model); "post_open" (a file written only after
    the paid backend opened, which no free train.log vouches for)."""
    kind = _c0_status(folder)[0]
    if kind == "paid":
        return "paid"
    if kind == "unreadable":
        if os.path.lexists(Path(folder) / "tasks.jsonl") and not os.path.lexists(Path(folder) / "train.log"):
            return "pair"
        return "unreadable"
    if kind != "free" and _post_open_records(folder):
        return "post_open"                                 # a post-open record whose model nothing identifies as free
    return None


def _log_model_ids(folder: Path) -> set | None:
    """The set of model ids a folder's train.log names, or None when there is no readable log."""
    try:
        text = _read_run_file(Path(folder) / "train.log", LOG_MAX_BYTES, "replace")
    except OSError:
        return None
    return set(_LOG_MODEL.findall(text))


def _only_a_never_spent_run(folder: Path, model: str) -> bool:
    """True when everything a folder holds is exactly what a run of `model` that stopped before spending anything leaves: its
    prereg (paid, the same model, or already renamed to .cleared) or none, a train.log that names only that model (or none),
    no tasks.jsonl, no checkpoint record, no cost, eval, train or final spend. A clearing covers ONLY such a folder; anything
    that appeared next to it later (a checkpoint, a second model in the log, a tasks.jsonl) is not covered."""
    f = Path(folder)
    try:
        if os.path.lexists(f / "tasks.jsonl") or _post_open_records(f):     # (a folder that cannot be searched has a record: see _post_open_records)
            return False
        if os.path.lexists(f / "prereg.json"):
            if os.path.islink(f / "prereg.json") or _folder_status(f) != ("paid", model):
                return False
        elif not os.path.lexists(f / "prereg.json.cleared"):          # a paid log and NO prereg is never cleared (nothing was renamed)
            return False
        if os.path.lexists(f / "train.log"):
            if _c0_status(f)[0] == "unreadable":                     # (a FIFO, a link, a huge or garbled log: never read below)
                return False
            ids = _log_model_ids(f)
            if ids is None or not ids <= {model}:
                return False
        return _never_spent(f) and not _shows_money(f)
    except OSError:
        return False


def _adoptable_orphan(folder: Path) -> bool:
    """A paid-prereg folder that is only a never-spent run of its own model (another orphan beside the one being cleared)."""
    kind, model = _folder_status(folder)
    return kind == "paid" and model is not None and _only_a_never_spent_run(folder, model)


def _folder_status(folder: Path) -> tuple[str, str | None]:
    """("none", None) no prereg.json; ("free", model); ("paid", model); or ("unreadable", None) when the folder or its
    prereg cannot be read or parsed: that is treated as spend by the orphan checks, never skipped. A folder that cannot be
    listed is "unreadable" too (a folder you may enter but not list answers "no such file" to every name)."""
    if not _examinable(folder):                         # cannot be listed, or listed but not searched (0o444: every name would read as absent)
        return "unreadable", None                       # (a folder that does not exist is examinable: the names below say "none")
    try:
        text = _read_run_file(Path(folder) / "prereg.json")
    except FileNotFoundError:
        if os.path.islink(Path(folder) / "prereg.json"):      # a dangling prereg.json link: whatever it hid cannot be judged
            return "unreadable", None
        return _c0_status(folder)
    except OSError:
        return "unreadable", None
    try:
        m = _loads_strict(text).get("base_model")
    except (ValueError, AttributeError, RecursionError):
        return "unreadable", None
    if isinstance(m, str) and m in PRICES:
        return ("paid" if is_paid(m) else "free"), m
    return "unreadable", None


def _prereg_or_folder_unreadable(folder: Path) -> bool:
    """True when the folder cannot be listed or holds a prereg.json entry (whatever it is) that `_folder_status` cannot judge."""
    try:
        os.listdir(folder)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if not _examinable(folder):
        return True                                     # listed but not searched: a prereg.json in it would read as absent
    return os.path.lexists(Path(folder) / "prereg.json")


def _link_kind(link: Path, runs_root: Path) -> str:
    """Where a symbolic link really leads, judged by IDENTITY (device and inode, like `_sits_inside`: a case variant or a firmlink
    spelling still names the same folder): "gone" (its target does not exist or cannot be examined), "inside" (runs/ itself or
    anything below it) or "outside"."""
    try:
        if not os.path.exists(link):
            return "gone"
        if os.path.samefile(link, runs_root) or _sits_inside(os.path.realpath(link), runs_root, scan_links=False):
            return "inside"
    except OSError:
        return "gone"
    return "outside"


def _link_words(kind: str) -> str:
    """The true sentence about a run folder that is a link (no command follows it; the gate stays closed on it)."""
    if kind == "gone":
        return "a symbolic link whose target is gone: restore its target (no command follows the link; removing it would hide what it led to)"
    if kind == "inside":
        return ("a symbolic link to another place inside runs/ (a sibling, a subfolder or runs/ itself): no command follows it, so "
                "address the real folder by its own name and leave the link (this gate never advises removing it)")
    return ("a symbolic link to a folder outside runs/: no command follows it, so move the real folder into runs/ under its own name "
            "(this gate never advises removing the link)")


def _exact_run_folder(runs_root: Path, run_id: str) -> Path:
    """The run folder named exactly `run_id` directly under runs_root (a symlink, a case alias or a loop is refused)."""
    try:
        folder = c0().checked_subdir(runs_root, run_id)      # the RESOLVED path: a symlink shows as its target
    except ValueError:                                        # not a plain run id, or a link that leads outside runs/
        if _command_name(run_id) and os.path.islink(Path(runs_root) / run_id):
            raise LedgerRefused(f"run folder {_n(run_id)} is " + _link_words(_link_kind(Path(runs_root) / run_id, runs_root)))
        raise LedgerRefused(f"run id {_n(run_id)} is not a plain run id (1 to 64 characters of A-Z a-z 0-9 . _ -, no leading dot): refused")
    except (RuntimeError, OSError) as exc:                    # e.g. a self-looping symlink ("Symlink loop")
        raise LedgerRefused(f"run id {_n(run_id)} cannot be resolved: {type(exc).__name__}")
    # (a symlink always resolves to a folder with another name, so the name test also refuses every symlink;
    #  the listing test refuses a case alias that the file system resolves to the same folder)
    if folder.name != run_id:
        raise LedgerRefused(f"run folder {_n(run_id)} is a symbolic link or an alias of {_n(folder.name)}")
    if run_id not in os.listdir(runs_root):
        if not os.path.lexists(Path(runs_root) / run_id):
            raise LedgerRefused(f"run folder {_n(run_id)} does not exist")
        raise LedgerRefused(f"run folder {_n(run_id)} is not listed under exactly that name (a case alias)")
    return folder


def _identity(folder: Path) -> tuple:
    """(device, inode) of a REAL folder (never a link): what the pre-lock check saw, to be compared again under the lock."""
    st = os.lstat(folder)
    if not stat.S_ISDIR(st.st_mode):
        raise LedgerRefused(f"run folder {_n(Path(folder).name)} is not a real folder")
    return (st.st_dev, st.st_ino)


def _same_folder(runs_root: Path, run_id: str, ident: tuple) -> None:
    """Under the lock: the run folder is still the same real folder the read-only checks looked at (it was not moved, deleted,
    replaced by a link or renamed while this command waited for the lock). Else nothing is changed."""
    try:
        same = _identity(_exact_run_folder(runs_root, run_id)) == ident
    except (LedgerRefused, OSError):
        same = False
    if not same:
        raise LedgerRefused(f"run folder {run_id} changed while this command waited for the ledger lock (it was moved, deleted, "
                            f"replaced or renamed): nothing was changed; run the command again")


def same_run(runs_root: Path, a: str, b: str) -> bool:
    """Whether two run ids name one run: equal, equal ignoring case, or the same folder on disk (by inode)."""
    if a == b or a.casefold() == b.casefold():
        return True
    pa, pb = Path(runs_root) / a, Path(runs_root) / b
    try:
        return pa.exists() and pb.exists() and os.path.samefile(pa, pb)
    except OSError:
        return False


def close_recorded_usd(metered: float, unmetered: float) -> float:
    """What a close line records for a run: its metered spend plus its unmetered reserve (paid runs). The run's own close
    and `adopt-folder` both use this one formula, so an adoption can never record less than the real close would have."""
    return metered + unmetered


def _num(v) -> float | None:
    return abs(float(v)) if (not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)) else None


_C1_LOG = re.compile(r"cap=\$(\d+(?:\.\d+)?) \(metered budget \$\d+(?:\.\d+)?, unmetered reserve \$(\d+(?:\.\d+)?)\)")


def _log_caps(folder: Path) -> tuple[float | None, float | None]:
    """(run cap, unmetered reserve) from the first lines of a C1 train.log ("... cap=$10.00 (metered budget $9.50,
    unmetered reserve $0.50)"), or (None, None)."""
    try:
        head = "\n".join(_read_run_file(Path(folder) / "train.log", LOG_MAX_BYTES, "replace").splitlines()[:5])
    except OSError:
        return None, None
    m = _C1_LOG.search(head)
    return (float(m.group(1)), float(m.group(2))) if m else (None, None)


def close_evidence(folder: Path, kind: str) -> dict | None:
    """What a REAL close would have recorded for this run folder, and never less than the gate counts. metered = the largest
    of its cost lines, any `spent_usd` on a metrics line or in a step-0 report (at any depth), and its final.json spend;
    unmetered = the reserve its final.json, else its prereg, else its train.log first line recorded, else the paid minimum
    (for a paid run or one that spent anything); recorded = close_recorded_usd(metered, unmetered). A folder the gate counts
    as spend (a paid prereg, or real spend shown) whose evidence is INCOMPLETE (no final.json, or one without its spend: the
    run did not finish or its record is gone) is booked at no less than its run cap: the prereg's, else the train.log's, else
    the largest cap the trainer allows. A NaN or infinite amount anywhere is refused (None), as is anything unreadable or
    ambiguous (a duplicate key)."""
    try:
        f = Path(folder)
        if not _examinable(f):
            return None                                       # listed but not searched: its files cannot be told from absent
        cost, seen, paid_bench = 0.0, 0.0, False
        mp = f / "metrics.jsonl"
        if os.path.lexists(mp):
            for line in _read_run_file(mp).splitlines():
                if line.strip():
                    rec = _loads_strict(line)
                    if not isinstance(rec, dict):
                        return None
                    if rec.get("kind") == "cost":
                        usd = _num(rec.get("usd", 0.0))
                        if usd is None:
                            return None
                        cost += usd
                    for amount in _amounts_at_any_depth(rec, RUN_FOLDER_MONEY_FIELDS["metrics.jsonl"]):
                        v = _num(amount)
                        if v is None:
                            return None
                        seen = max(seen, abs(v))
        bp = f / "bench_step0.json"
        if os.path.lexists(bp):
            bench = _loads_strict(_read_run_file(bp))
            if not isinstance(bench, dict):
                return None
            bench_seen = 0.0
            for amount in _amounts_at_any_depth(bench, RUN_FOLDER_MONEY_FIELDS["bench_step0.json"]):
                v = _num(amount)
                if v is None:
                    return None
                bench_seen = max(bench_seen, abs(v))
            seen = max(seen, bench_seen)
            paid_bench = bench.get("model") not in _free_model_ids() and bench_seen == 0     # a paid client opened and shows no spend: incomplete
        final_spent, unmetered, complete = 0.0, None, False
        fp = f / "final.json"
        if os.path.lexists(fp):
            fin = _loads_strict(_read_run_file(fp))
            if not isinstance(fin, dict):
                return None
            for amount in _amounts_at_any_depth(fin, RUN_FOLDER_MONEY_FIELDS["final.json"]):
                v = _num(amount)
                if v is None:
                    return None
                seen = max(seen, abs(v))
            if "spent_usd" in fin:                      # a final.json without its spend is incomplete, never "spent 0"
                final_spent = _num(fin["spent_usd"])
                if final_spent is None:
                    return None
                complete = not paid_bench
            if "unmetered_reserve_usd" in fin:
                unmetered = _num(fin["unmetered_reserve_usd"])
                if unmetered is None:
                    return None
        cap = None
        pp = f / "prereg.json"
        if os.path.lexists(pp):
            caps = _loads_strict(_read_run_file(pp)).get("caps", {})
            caps = caps if isinstance(caps, dict) else {}
            if "cost_cap_usd" in caps:
                cap = _num(caps["cost_cap_usd"])
                if cap is None:
                    return None
            if "unmetered_reserve_usd" in caps:
                pre_reserve = _num(caps["unmetered_reserve_usd"])
                if pre_reserve is None:
                    return None
                if unmetered is None:
                    unmetered = pre_reserve
        log_cap, log_reserve = _log_caps(f)
        if cap is None:
            cap = log_cap
        if unmetered is None:
            unmetered = log_reserve
        metered = max(cost, final_spent, seen)
        if unmetered is None:
            unmetered = MIN_PAID_UNMETERED_RESERVE_USD if (kind == "paid" or metered > 0) else 0.0
        recorded = close_recorded_usd(metered, unmetered)
        counted = kind == "paid" or _c0_evidence(f) is not None or (kind in ("none", "free") and _shows_money(f, free=kind == "free"))
        if counted and not complete:
            limit = cap if cap is not None else HARD_CAP_USD
            if limit > recorded:
                # (limit > recorded >= unmetered, so the whole reserve always fits under the limit)
                return {"metered": limit - unmetered, "unmetered": unmetered, "recorded": limit}
        return {"metered": metered, "unmetered": unmetered, "recorded": recorded}
    except (OSError, ValueError, AttributeError, TypeError, RecursionError, OverflowError):
        return None


def _cost_evidence(folder: Path) -> float | None:
    """The spend a run folder itself shows: the sum of its cost lines (by absolute value) or its final.json spend,
    whichever is larger; 0.0 when it shows none; None when the evidence cannot be read."""
    try:
        total = 0.0
        mp = Path(folder) / "metrics.jsonl"
        if _exists_strict(mp):
            for line in _read_run_file(mp).splitlines():
                if line.strip():
                    rec = json.loads(line)
                    if rec.get("kind") == "cost":
                        usd = rec.get("usd", 0.0)
                        if isinstance(usd, bool) or not isinstance(usd, (int, float)) or not math.isfinite(usd):
                            return None
                        total += abs(float(usd))
        fp = Path(folder) / "final.json"
        if _exists_strict(fp):
            spent = json.loads(_read_run_file(fp)).get("spent_usd", 0)
            if isinstance(spent, bool) or not isinstance(spent, (int, float)) or not math.isfinite(spent):
                return None
            total = max(total, abs(float(spent)))
        return total
    except (OSError, ValueError, AttributeError, TypeError, RecursionError, OverflowError):
        return None


def adopt_folder(runs_root: Path, ledger: Path, run_id: str) -> float:
    """Record a run folder that the ledger has no line for (a C0-era checkpoint folder, a folder whose lines were lost). Under the
    lock, once `pin_problem` is None (no pin is needed) and the ledger, if it has content, holds every line of its `.bak` (a
    missing or empty ledger beside an empty `.bak` is fine: the folders are what is left), a close-style line is appended for it: its
    spend is what the folder's own cost evidence shows (0 if none and complete; its run cap when the evidence is incomplete), booked
    under the paid model its prereg names, or, for a C0-style folder (no prereg, a train.log), the model its log names; a free or
    otherwise unknown folder is booked under the default paid model (PAID_MODEL). It
    can only RAISE the prior (a closed amount is never negative); the backup is refreshed and an existing pin is moved. Refused,
    by `_adopt_blocker`, for a folder that already has a line under that id, another case or the same folder, whatever its model
    (a clearing, `orphan_cleared`, books nothing and does not count; a finished paid run whose lines are open reservations only,
    its close cut, IS adopted, at no less than its reservation), and for a folder whose kind or cost evidence cannot be read. Returns
    the amount."""
    folder = _exact_run_folder(runs_root, run_id)
    ident = _identity(folder)
    problem = pin_problem(ledger)                  # read-only first: a refusal writes no lock and makes no runs/ folder
    if problem:
        raise LedgerRefused(problem)
    _adopt_plan(runs_root, ledger, folder, run_id)
    with ledger_lock(ledger):
        _same_folder(runs_root, run_id, ident)
        problem = pin_problem(ledger)
        if problem:
            raise LedgerRefused(problem)
        return _adopt_booking(runs_root, ledger, folder, run_id)


def _adopt_booking(runs_root: Path, ledger: Path, folder: Path, run_id: str, move_pin: bool = True) -> float:
    """The booking of `adopt_folder`, under the ledger lock and after the pin check: `_adopt_plan` decides everything and
    changes nothing, then the close line is appended and the backup and the pin follow. A failure after the append is a
    LedgerPartial that says so (never a refusal: the ledger changed)."""
    rec = _adopt_plan(runs_root, ledger, folder, run_id)
    _append_checked(ledger, rec, f"recording run {run_id}")                # run_id: validated by _exact_run_folder
    try:
        backup_ledger(ledger)
        if move_pin and _exists_strict(pin_path(ledger)):
            update_pin(ledger)
    except (OSError, ValueError) as exc:
        raise LedgerPartial(f"PARTLY DONE (not a refusal of nothing): the close line for run {run_id} WAS appended to the ledger "
                            f"(${rec['recorded_usd']:.6f}), which is complete, but refreshing the backup or the pin failed "
                            f"({_exc_text(exc)}). Nothing needs restoring: the next paid run or recorded folder refreshes them; "
                            f"if it keeps failing, check the disk and ask the owner")   # run_id: validated by _exact_run_folder
    return rec["recorded_usd"]


def _adopt_blocker(runs_root: Path, recs: list, folder: Path, run_id: str, kind: str):
    """(the ledger lines that already belong to this run, its open reservations, why adopt-folder refuses the folder or None, True when
    that is because of the ledger lines). The ONE place that decides it, for `_adopt_plan` (which raises) and for the scan (which asks it
    for every folder it flags, by the folder's own name, and so marks a top-level one adoptable, hands it to restore-from-pin and
    advises `adopt-folder` for it, or for a nested one once moved back into runs/, only when this says None). A line belongs to the run when its id is the run id
    or its case variant or the same folder (`same_run`), whatever its model (a free-model line included); a clearing books nothing and
    does not count. A folder with such lines is refused, except a FINISHED paid run (a final.json) whose lines are open reservations
    only (its close was cut). A kind that cannot be read, or cost evidence that cannot be read, is refused too."""
    mine = [r for r in recs if r["run_id"] and r["event"] != "orphan_cleared" and same_run(runs_root, r["run_id"], run_id)]
    reserves = [r for r in mine if r["event"] == "reserve"]
    if mine and not (reserves and len(reserves) == len(mine) and kind == "paid" and _exists_strict(folder / "final.json")):
        return mine, reserves, f"run {run_id} already has a line in the ledger (as {_n(mine[0]['run_id'])}): never adopted twice", True   # run_id: validated by _exact_run_folder
    if kind == "unreadable":
        return mine, reserves, f"run folder {run_id} cannot be read or understood: repair it first", False        # run_id: validated by _exact_run_folder
    if close_evidence(folder, kind) is None:
        return mine, reserves, f"run folder {run_id}'s cost evidence cannot be read: repair it first (do not remove it)", False   # run_id: validated
    return mine, reserves, None, False


def _adopt_plan(runs_root: Path, ledger: Path, folder: Path, run_id: str) -> dict:
    """Every check of an adoption and the line it would append (no write). Raises LedgerRefused: nothing was changed."""
    if True:
        bak = Path(ledger).with_name(Path(ledger).name + ".bak")
        if _blank(ledger) and not _blank(bak):
            raise LedgerRefused(f"the ledger is missing or empty but {_n(bak.name)} holds records: restore from .bak")
        if not _blank(ledger) and _lines_missing(bak, ledger):
            raise LedgerRefused(f"the ledger lacks lines that {_n(bak.name)} holds: restore from .bak")
        recs = _read_ledger(ledger) if _exists_strict(ledger) else []
        kind, model = _folder_status(folder)
        _mine, reserves, refusal, _by_line = _adopt_blocker(runs_root, recs, folder, run_id, kind)
        if refusal:                                       # (a folder with lines passes only when they are open reservations of a finished paid run; a clearing is no line)
            raise LedgerRefused(refusal)
        ev = close_evidence(folder, kind)
        rec = {"event": "close", "run_id": run_id, "model": model if kind == "paid" else PAID_MODEL,
               "adopted": True, "mode": "adopt-folder", "status": "adopted",
               "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        amount = ev["recorded"]
        if reserves:
            amount = max(amount, reserves[-1]["amount"])               # never lower than what was reserved
            rec["token"] = reserves[-1]["token"]
        rec.update({"metered_spent_usd": max(amount - ev["unmetered"], 0.0), "unmetered_reserve_usd": ev["unmetered"],
                    "recorded_usd": amount})
        return rec


def _restore_again_words(half_line: bool) -> str:
    """Whether `--mode restore-from-pin` can simply be run again after a partly done restore: not when the ledger ends in a half line."""
    if half_line:
        return ("the ledger now ends in a half line that is not a record: restore spend_ledger.jsonl from its backup first, then "
                "run --mode restore-from-pin again")
    return "the pin was NOT moved, so --mode restore-from-pin can be run again, and it books only what is still missing"


def _pin_for_restore(ledger: Path) -> tuple:
    """(the pin's record, its recorded spend) when the pin can be restored from, else a LedgerRefused that says why: no pin, a
    pin that cannot be read or is of the old format, or a pin for another place. restore-from-pin uses it, and the gate
    (`ledger_missing_reason`, when the ledger is missing or empty and a run folder blocks) asks it before it names that command;
    `pin_problem` is the other check of the pin (it compares the ledger's own lines with it) and does not call this."""
    pin = pin_path(ledger)
    try:
        has_pin = _exists_strict(pin)
    except OSError as exc:
        raise LedgerRefused(f"{_n(pin.name)} cannot be examined ({_exc_text(exc)}): {_OWNER_CURE}")
    if not has_pin:
        raise LedgerRefused("there is no pin to restore from: use --mode adopt-folder for each folder the gate names it for, "
                            "or " + _OWNER_CURE)
    try:
        rec = json.loads(pin.read_text(encoding="utf-8"))
        pinned_usd = rec["recorded_usd"]
        if (rec.get("version") != PIN_VERSION or not isinstance(rec["ledger"], str) or isinstance(pinned_usd, bool)
                or not isinstance(pinned_usd, (int, float)) or not math.isfinite(pinned_usd) or pinned_usd < 0):
            raise ValueError
        pinned_usd = float(pinned_usd)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise LedgerRefused(f"{_n(pin.name)} cannot be used to restore: {_OWNER_CURE}")
    if not same_path(rec["ledger"], ledger, unsure=False):
        raise LedgerRefused(f"the spend ledger is pinned to {_n(rec['ledger'])}, not {_n(ledger)}: put it back")
    return rec, pinned_usd


def _restore_checks(runs_root: Path, ledger: Path) -> tuple:
    """Every check of restore-from-pin and its plan (no write): (pinned_usd, before, plans)."""
    rec, pinned_usd = _pin_for_restore(ledger)
    if pin_problem(ledger) is None:
        raise LedgerRefused("the ledger matches its pin: there is nothing to restore")
    bak = Path(ledger).with_name(Path(ledger).name + ".bak")
    if (_blank(ledger) and not _blank(bak)) or (not _blank(ledger) and _lines_missing(bak, ledger)):
        raise LedgerRefused(f"{_n(bak.name)} holds records the ledger lacks: restore spend_ledger.jsonl from {_n(bak.name)} "
                            f"(an exact copy matches the pin), or ask the owner")
    try:
        before = prior_paid_spend(ledger)
    except (OSError, ValueError, TypeError, RecursionError):
        raise LedgerRefused(f"the spend ledger cannot be read: {_OWNER_CURE}")
    todo = [rel for adoptable, rel, _d, _m in _scan_folders(runs_root, ledger) if adoptable]
    plans = [(rel, _adopt_plan(runs_root, ledger, _exact_run_folder(runs_root, rel), rel)) for rel in todo]   # ALL checks first:
    return pinned_usd, before, plans


def restore_from_pin(runs_root: Path, ledger: Path) -> dict:
    """The one raise-only cure for a ledger the pin proves was cut, emptied or edited (the pin is a high-water mark of
    what was recorded). Under the lock, only when the pin reads, belongs to this ledger and really disagrees with it, and
    the `.bak` holds nothing the ledger lacks (that is restored from the backup instead): every top-level run folder the
    gate counts and marks adoptable (one that `_adopt_blocker` accepts: no line of any model or spelling for it, a readable kind and
    readable cost evidence; a finished run missing only its close line included) is booked exactly as adopt-folder would book it (its
    evidence, or its run cap when the evidence is incomplete); a folder it would refuse is SKIPPED (neither booked nor a refusal); then, if the total is still below the pin's recorded spend, ONE line books the
    difference. So the final total is at least the pin's spend AND at least the current lines plus the evidence of every folder it books.
    Nothing is ever deleted or lowered. Then the backup is refreshed and the pin moved to the new ledger. Returns
    {"adopted": [(run_id, usd)], "topped_up": usd, "total": usd, "pin_usd": usd, "left": message or None}; `left` is
    what the folder gate still says once the pin has been moved (a skipped folder, an archive, a nested or unreadable folder), which
    restore-from-pin cannot clear: the command line then ends in exit 4 (PARTLY DONE) and says what changed. Every plan is checked
    before the first line is written, so a plan that refuses writes nothing."""
    _restore_checks(runs_root, ledger)             # read-only first: a refusal writes no lock and makes no runs/ folder
    with ledger_lock(ledger):
        pinned_usd, before, plans = _restore_checks(runs_root, ledger)       # again under the lock: it can have changed
        adopted, topped, written = [], 0.0, []
        try:
            for rel, rec in plans:
                _append_checked(ledger, rec, f"recording run {_n(rel)}")
                written.append(rel)
                backup_ledger(ledger)
                adopted.append((rel, rec["recorded_usd"]))
            total = prior_paid_spend(ledger)
            if total < pinned_usd:
                topped = pinned_usd - total
                _append_checked(ledger, {"event": "close", "run_id": f"pin-restore-{uuid.uuid4().hex[:8]}", "model": PAID_MODEL,
                                       "metered_spent_usd": topped, "unmetered_reserve_usd": 0.0, "recorded_usd": topped,
                                       "adopted": True, "mode": "restore-from-pin", "status": "restored",
                                       "token": uuid.uuid4().hex, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
                               "topping the ledger up to the pin")
                written.append("top-up")
                backup_ledger(ledger)
            write_pin(ledger, update=True)
        except (OSError, ValueError) as exc:
            if not written:
                raise
            raise LedgerPartial(f"PARTLY DONE (not a refusal of nothing): appended {', '.join(_n(w) for w in written)} to the ledger "
                                f"before a step failed ({_exc_text(exc)}); {_restore_again_words(getattr(exc, 'partial', False))}")
        return {"adopted": adopted, "topped_up": topped, "total": prior_paid_spend(ledger), "pin_usd": pinned_usd,
                "before": before, "left": folders_vs_ledger(runs_root, ledger)}


def _clear_checks(runs_root: Path, ledger: Path, run_id: str, folder: Path) -> str:
    """Every check of clear-orphan (no write). Returns the model id."""
    problem = pin_problem(ledger)
    if problem:
        raise LedgerRefused(problem)
    bak = Path(ledger).with_name(Path(ledger).name + ".bak")
    if _blank(ledger) and not _blank(bak):
        raise LedgerRefused(f"the ledger is missing or empty but {_n(bak.name)} holds records: restore from .bak")
    if not _blank(ledger) and _lines_missing(bak, ledger):
        raise LedgerRefused(f"the ledger lacks lines that {_n(bak.name)} holds: restore from .bak")
    if not _pinned_and_healthy(ledger):
        raise LedgerRefused("clear-orphan needs a healthy, pinned ledger (lines, matching .bak, matching pin): "
                            "otherwise a reservation that was cut cannot be told from an orphan. Use --mode "
                            "adopt-folder --run-id " + run_id + ", which books what the folder's own files show, or its run cap when they are incomplete (it can only add)")   # run_id: validated
    recs = _read_ledger(ledger) if _exists_strict(ledger) else []       # (the checks above make it a superset of .bak)
    ids = {r["run_id"] for r in recs if r["run_id"]}
    booked_ids = {r["run_id"] for r in recs if r["run_id"] and r["event"] != "orphan_cleared"}     # a clearing books nothing
    for i in ids:
        if same_run(runs_root, i, run_id):
            raise LedgerRefused(f"run {run_id} is, or is the same folder as, run {_n(i)} in the ledger (an open reservation, "
                                f"a close or a clearing): never cleared")
    kind, model = _folder_status(folder)
    if kind != "paid":
        raise LedgerRefused(f"run {run_id} has no readable paid prereg.json to clear")   # run_id: validated by _exact_run_folder
    if not _never_spent(folder):
        raise LedgerRefused(f"run {run_id} shows spend or a checkpoint: not an orphan")   # run_id: validated by _exact_run_folder
    for other in sorted(Path(runs_root).iterdir()):
        if other.name in ids or other.name == run_id:
            continue
        if not _isdir_or_unknown(other):                        # (symlinked folders are followed, like the gate)
            continue
        okind, _m = _folder_status(other)
        if okind == "unreadable" and _prereg_or_folder_unreadable(other):      # (a log or pair problem is worded by _c0_words below)
            raise LedgerRefused(f"run folder {_n(other.name)} cannot be read or listed (an unreadable prereg or folder): treated as spend; nothing is cleared")
        if _c0_evidence(other) is not None and other.name not in booked_ids and not _adoptable_orphan(other):
            raise LedgerRefused(f"run folder {_n(other.name)} holds {_c0_words(other)}, which is not booked in the ledger: treated "
                                f"as spend; nothing is cleared")
        if okind in ("none", "free") and _shows_money(other, free=okind == "free"):
            bad_words = _unreadable_words(other)
            raise LedgerRefused(f"run folder {_n(other.name)} " + (f"holds {bad_words}" if bad_words
                                else "shows real spend") + " and is not in the ledger: nothing is cleared")
        if okind == "paid" and not _never_spent(other):
            raise LedgerRefused(f"run {_n(other.name)} used a paid model, shows spend and is not in the ledger: the "
                                f"ledger looks deleted; nothing is cleared")
    for _adoptable, rel, _d, why_other in _scan_folders(runs_root, ledger):    # whatever would close the GATE (the target's own insides too)
        if rel != run_id and ("/" in rel or not _adoptable_orphan(_d)):   # (another plain TOP-LEVEL orphan beside it does not block; loops, dangling links, unlistable or nested folders, strays...)
            raise LedgerRefused(f"the gate is closed on another entry, so nothing is cleared: {why_other}")
    prereg, cleared = folder / "prereg.json", folder / "prereg.json.cleared"
    if _c0_evidence(folder) is not None and not _only_a_never_spent_run(folder, model):   # evidence a clearing would hide
        raise LedgerRefused(f"run {run_id} holds {_c0_words(folder)}, whether or "
                            f"not it has a prereg.json: nothing was changed; use --mode adopt-folder --run-id {run_id}")   # run_id: validated
    if os.path.islink(prereg):                                # every step that can fail is checked BEFORE the ledger is touched
        raise LedgerRefused(f"run {run_id} has a prereg.json that is a symbolic link, so it cannot be renamed: nothing was "
                            f"changed; use --mode adopt-folder --run-id {run_id} if it spent money")   # run_id: validated
    if not prereg.is_file():
        raise LedgerRefused(f"run {run_id} has no prereg.json to clear (perhaps a C0-style folder): nothing was changed; "
                            f"use --mode adopt-folder --run-id {run_id} if it spent money")   # run_id: validated
    if os.path.lexists(cleared):
        raise LedgerRefused(f"run {run_id} already has a prereg.json.cleared: nothing was changed")
    if not os.access(folder, os.W_OK | os.X_OK):
        raise LedgerRefused(f"run folder {run_id} is not writable, so its prereg.json cannot be renamed: nothing was changed")
    return model


def clear_orphan_prereg(runs_root: Path, ledger: Path, run_id: str) -> str:
    """Recovery for a first paid run that stopped between its prereg and its reservation. Under the ledger lock the
    ledger must be fully healthy: no pin problem; never blank or missing while `.bak` holds records; and every line of
    `.bak` still in the ledger (a truncated ledger is not healthy). The run must have NO line in the ledger
    (by exact id, by id ignoring case, or by the same folder), its folder must be exactly named `run_id` (not a symlink
    or a case alias), and show no spend; every OTHER paid run folder missing from the ledger must show none either, and
    an unreadable folder or prereg counts as spend. Everything that can fail (a real prereg.json, no earlier .cleared, a
    writable folder) is checked BEFORE the ledger is touched; then the clearing is LOGGED in the ledger, the prereg is
    renamed to prereg.json.cleared, and the backup and the pin are refreshed. If a step after the append fails, the error
    says exactly what changed (LedgerPartial). Rule for the gate: a folder with a non-free model and NO prereg is never
    cleared (it has no prereg to rename): the command refuses with nothing changed, and the gate stays closed on that
    folder until adopt-folder books it. Returns the model id."""
    folder = _exact_run_folder(runs_root, run_id)
    ident = _identity(folder)
    _clear_checks(runs_root, ledger, run_id, folder)          # read-only first: a refusal writes no lock and makes no runs/ folder
    with ledger_lock(ledger):
        _same_folder(runs_root, run_id, ident)
        model = _clear_checks(runs_root, ledger, run_id, folder)             # again under the lock: it can have changed
        prereg, cleared = folder / "prereg.json", folder / "prereg.json.cleared"
        _append_checked(ledger, {"event": "orphan_cleared", "run_id": run_id, "model": model,
                               "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, f"clearing run {run_id}")
        try:
            os.replace(prereg, cleared)
            err = None
        except OSError as exc:
            err = exc
        try:
            backup_ledger(ledger)                                # the backup and the pin follow every append, like every writer
            if _exists_strict(pin_path(ledger)):
                update_pin(ledger)
        except (OSError, ValueError) as exc2:
            also = ""
            if err is not None:                                      # the rename failed as well: say so
                also = (f" ALSO the rename of prereg.json to prereg.json.cleared could not be done ({_exc_text(err)}); observed now: "
                        f"prereg.json {'present' if os.path.lexists(prereg) else 'absent'}, "
                        f"prereg.json.cleared {'present' if os.path.lexists(cleared) else 'absent'}.")
            raise LedgerPartial(f"PARTLY DONE (not a refusal of nothing): the orphan_cleared line for run {run_id} WAS appended to "
                                f"the ledger, which is complete, but refreshing the backup or the pin failed "
                                f"({_exc_text(exc2)}).{also} Nothing needs restoring (the ledger holds every line): the next paid run or "
                                f"recorded folder refreshes them; if it keeps failing, check the disk and ask the owner")
        if err is not None:
            seen_now = (f"observed now: prereg.json {'present' if os.path.lexists(prereg) else 'absent'}, "
                        f"prereg.json.cleared {'present' if os.path.lexists(cleared) else 'absent'}")
            raise LedgerPartial(f"PARTLY DONE (not a refusal of nothing): the orphan_cleared line for run {run_id} WAS appended to "
                                f"the ledger (and the backup and pin refreshed), but the rename of prereg.json to "
                                f"prereg.json.cleared could not be done ({_exc_text(err)}); {seen_now}")
        return model


def _lines_missing(old: Path, new: Path) -> int:
    """How many non-blank lines of `old` are not in `new` (multiset, whitespace-trimmed): 0 means `new` holds all of
    `old`. A missing or empty `old` holds nothing."""
    from collections import Counter
    if _blank(old):
        return 0
    have = Counter(l.strip() for l in Path(new).read_text(encoding="utf-8").splitlines() if l.strip()) \
        if _exists_strict(new) else Counter()
    want = Counter(l.strip() for l in Path(old).read_text(encoding="utf-8").splitlines() if l.strip())
    return sum((want - have).values())


def backup_ledger(ledger: Path) -> None:
    """Copy the ledger to `<ledger>.bak` in the same folder, atomically (a temp file, fsync, rename)."""
    real = check_ledger_path(ledger)
    bak, tmp = real.with_name(real.name + ".bak"), real.with_name(real.name + ".bak.tmp")
    missing = _lines_missing(bak, real)
    if missing:
        raise LedgerRefused(f"{_n(real.name)} lacks {missing} line(s) that {_n(bak.name)} holds: the backup is never shrunk or "
                            f"replaced by a smaller ledger")
    try:
        _write_new_file(tmp, real.read_bytes())
        os.replace(tmp, bak)
    except BaseException:
        with contextlib.suppress(OSError):                         # a failed backup leaves no half-made temp file behind
            if os.path.lexists(tmp) and stat.S_ISREG(os.lstat(tmp).st_mode):
                os.unlink(tmp)
        raise


def ledger_run_ids(ledger: Path) -> set:
    """Every run id that appears in the ledger (best effort: an unreadable ledger gives the empty set here; the
    start checks refuse it separately)."""
    try:
        return {r["run_id"] for r in _read_ledger(Path(ledger)) if r["run_id"]} if _exists_strict(ledger) else set()
    except (OSError, ValueError):
        return set()


@contextlib.contextmanager
def ledger_lock(ledger: Path):
    """An exclusive flock on `spend_ledger.lock` in the ledger's REAL folder (symlinks and hard links are refused, so
    there is only one name and one lock): the check and the reservation are one step."""
    import fcntl
    real = check_ledger_path(ledger)
    real.parent.mkdir(parents=True, exist_ok=True)
    with open(real.parent / LOCK_NAME, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


APPEND_TEST_HOOK = None                    # test-only: called as hook(stage, path) after "write", "flush", "fsync" and "close"


class LedgerAppendFailed(OSError):
    """An append to the ledger failed AFTER some of its bytes landed and could not be taken back: the ledger now differs
    from what it was. `partial` is True when it ends in a half line (not a record)."""

    def __init__(self, cause: BaseException, partial: bool):
        super().__init__(f"{type(cause).__name__} after the ledger changed")
        self.cause, self.partial = cause, partial


def append_ledger(ledger: Path, rec: dict) -> None:
    """One JSON line, appended and flushed. Append-only: nothing in this program rewrites the ledger. If the write fails
    after some bytes landed, the ledger is cut back to its size before the call; if that cannot be done the failure is a
    LedgerAppendFailed (the ledger CHANGED), and otherwise the plain error (the ledger is as it was)."""
    path = check_ledger_path(ledger)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(rec, sort_keys=True, default=str, allow_nan=False) + "\n"        # (a NaN refuses here, before any write)
    before = path.stat().st_size if _exists_strict(path) else 0

    def hook(stage):
        if APPEND_TEST_HOOK is not None:
            APPEND_TEST_HOOK(stage, path)
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)
            hook("write")
            fh.flush()
            hook("flush")
            os.fsync(fh.fileno())
            hook("fsync")
        hook("close")
    except BaseException as exc:
        after = path.stat().st_size if _exists_strict(path) else 0
        if after != before:
            try:
                os.truncate(path, before)                      # take the half or whole line back
                after = path.stat().st_size
            except OSError:
                pass
        if after == before:
            raise
        try:
            with open(path, "rb") as fh:
                fh.seek(-1, os.SEEK_END)
                partial = fh.read(1) != b"\n"
        except OSError:
            partial = True
        raise LedgerAppendFailed(exc, partial) from exc


def _append_checked(ledger: Path, rec: dict, what: str) -> None:
    """append_ledger, except that a failure that left the ledger changed is a LedgerPartial (exit 4), never a refusal."""
    try:
        append_ledger(ledger, rec)
    except LedgerAppendFailed as exc:
        err = LedgerPartial(f"PARTLY DONE (not a refusal of nothing): while {what}, the write to the ledger failed "
                            f"({_exc_text(exc.cause)}) and the ledger is now DIFFERENT from before: "
                            + ("it ends in a half line that is not a record, so every command refuses until spend_ledger.jsonl is "
                               "restored from its backup (spend_ledger.jsonl.bak) or the owner repairs it"
                               if exc.partial else
                               "it holds the new line, whole, but the backup and the pin were not refreshed (nothing needs restoring: the "
                               "next paid run or recorded folder refreshes them)"))
        err.partial = exc.partial                          # a caller that goes on (restore-from-pin) must know it ends in a half line
        raise err


def append_free_log(path: Path, rec: dict) -> None:
    """A free run's zero line, in its own file (its run folder, or an explicit --spend-ledger that main has checked is not
    the paid ledger, its backup, lock or pin). No lock, no ledger check: nothing here can create, append to or touch the
    paid ledger's files. Opened O_NOFOLLOW so a planted symlink is never followed."""
    if FREE_LOG_TEST_HOOK is not None:
        FREE_LOG_TEST_HOOK(path)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, sort_keys=True, default=str, allow_nan=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _reserve_refusal(ledger: Path, run_id: str, cap_usd: float) -> None:
    """Every refusal of a reservation that depends on the ledger and the run folders, and nothing else: it only READS (it takes
    no lock, writes no pin and makes no folder), and raises LedgerRefused with the one true reason, or returns."""
    check_ledger_path(ledger)
    why = ledger_missing_reason(Path(ledger).parent, ledger, skip=run_id)
    if why:
        raise LedgerRefused(why)
    if _exists_strict(ledger) and run_id in ledger_run_ids(ledger):
        raise LedgerRefused(f"run id {_n(run_id)} is already in the ledger: an id is never reused")
    prior = prior_paid_spend(ledger)
    if prior + cap_usd > OWNER_C1_CAP_USD:
        raise LedgerRefused(f"prior ${prior:.4f} + cap ${cap_usd:.2f} is over the owner's ${OWNER_C1_CAP_USD:g} for C1 and C2 together. "
                            + _OWNER_DECIDES)


def reserve_spend(ledger: Path, run_id: str, model: str, cap_usd: float) -> str:
    """Refuse a ledger that looks missing, emptied or restorable from .bak, refuse a run id that is already in the ledger, read the
    ledger and check that prior spend + this run's full cap stays within the owner's total, then, under the lock, append a RESERVATION
    of the whole cap (unmetered reserve included) with a fresh unique token, and back the ledger up. Returns the token (the close line
    must carry it). Raises LedgerRefused or OSError; nothing is spent.
    A direct caller is held to the same single-run ceiling as the command line: cap_usd must be a finite number above 0 and not above
    HARD_CAP_USD (an int is a number), run_id a non-empty string and model the name of a PAID model (a free model books $0, so a
    reservation for it would count nothing). Those, and every refusal that depends on the ledger and the run folders, are decided
    first by a look that only READS (`_reserve_refusal`), before the lock is taken, so such a refusal writes nothing: no lock, no pin,
    no folder. Then the lock is taken and the same checks are made again under it (the reads are INSIDE the lock, so two runs cannot
    both pass on the same old total); only a refusal decided there, because the state changed between the two looks, can leave an
    empty lock (and the pin that a healthy unpinned ledger gets first)."""
    if (isinstance(cap_usd, bool) or not isinstance(cap_usd, (int, float))
            or cap_usd <= 0 or cap_usd > HARD_CAP_USD or not math.isfinite(cap_usd)):       # (the range first: an int of 10**400 has no float)
        shown = (_n(cap_usd) if isinstance(cap_usd, (int, float)) and not isinstance(cap_usd, bool)
                 else f"{_n(type(cap_usd).__name__)} '{_n(cap_usd)}'")
        raise LedgerRefused(f"a run's cap must be a finite number above 0 and not above ${HARD_CAP_USD:g} "
                            f"(this one is {shown}): nothing was reserved")
    if not isinstance(run_id, str) or not run_id:
        raise LedgerRefused(f"a run id must be a non-empty string (this one is {_n(type(run_id).__name__)} '{_n(run_id)}'): nothing was reserved")
    if not isinstance(model, str) or not model:
        raise LedgerRefused(f"a reservation needs the name of a paid model, a non-empty string (this one is "
                            f"{_n(type(model).__name__)} '{_n(model)}'): nothing was reserved")
    if model not in PRICES:
        raise LedgerRefused(f"model {_n(model)} is not a known model id: nothing was reserved")
    if not is_paid(model):
        raise LedgerRefused(f"model {_n(model)} is free: only a paid model's cap is reserved (a free run books nothing): "
                            f"nothing was reserved")
    _reserve_refusal(ledger, run_id, cap_usd)               # read-only: a refusal here writes nothing (no lock, no pin, no folder)
    if RESERVE_TEST_HOOK is not None:
        RESERVE_TEST_HOOK()
    with ledger_lock(ledger):
        if (not _exists_strict(pin_path(ledger)) and ledger_healthy(ledger)
                and folders_vs_ledger(Path(ledger).parent, ledger, run_id) is None):
            write_pin(ledger)
        _reserve_refusal(ledger, run_id, cap_usd)           # the same checks again under the lock: the state may have changed
        token = uuid.uuid4().hex
        _append_checked(ledger, {"event": "reserve", "run_id": run_id, "model": model, "reserved_usd": cap_usd,
                               "status": "open", "token": token,
                               "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, f"reserving run {_n(run_id)}")
        try:
            backup_ledger(ledger)
            update_pin(ledger)                               # the pin is a high-water mark: it moves after the write
        except (OSError, ValueError) as exc:
            raise LedgerPartial(f"PARTLY DONE (not a refusal of nothing): the reservation for run {_n(run_id)} WAS appended to the "
                                f"ledger (it counts its whole cap) but refreshing the backup or the pin failed ({_exc_text(exc)}); "
                                f"the run did not start")
        return token


def _download_selected(trainer, selected: dict, last_step: int, dest: Path, max_bytes: int, meter=None) -> dict:
    """Fetch the selected checkpoint's weights into `dest`, throttled to 3 MB/s, and write dest/manifest.json (sha256
    of every file). A failure is recorded, not raised: the saved state stays on the server. Every error text is
    scrubbed of URLs and query strings (a signed URL is a credential) before it is kept."""
    t = c0()
    cleanup = None
    try:
        if meter is not None:
            meter.charge_checkpoint("export_checkpoint")         # the export is a checkpoint too: charged BEFORE it
        urls, cleanup = trainer.export_urls(selected["state_path"], live=selected["step"] == last_step)
        rec = t.download_files(urls, dest, max_bytes)
        manifest = {"run_id": dest.name, "step": selected["step"], "state_path": selected["state_path"],
                    "files": {n: {"sha256": sha256_file(dest / n), "bytes": (dest / n).stat().st_size}
                              for n in sorted(rec["files"])}}
        write_json(dest / "manifest.json", manifest)
        return {"status": "ok", "files": rec["files"], "bytes": rec["bytes"], "dir": str(dest)}
    except Exception as exc:
        return {"status": "failed", "error": _exc_text(exc, 200)}
    finally:
        if cleanup:
            cleanup()


def _unique_items(slices: dict) -> list[dict]:
    return list({i["id"]: i for s in slices.values() for i in s}.values())


class _Early(Exception):
    """Leaves the run's try block with `code` already set (bench done, refused): the report is still written."""


def run(args, backend, run_dir: Path, data: dict, slices: dict, git: dict, download_dir: Path | None = None) -> int:
    """bench or train. Order of events: prereg.json, the anti-gaming precheck and the datum assert (local), the step-0
    eval of ALL slices on the base model, (train) the training client, the loop with an eval point of slice a only
    every `--eval-every` steps and at the end, selection by slice-a NLL, then ONE full eval of the selected
    checkpoint (slices b, c, d and the false-flag rates), then the report."""
    handlers = setup_logging(run_dir)
    metrics = MetricsWriter(run_dir / "metrics.jsonl")
    state: dict[str, Any] = {"run_id": run_dir.name, "mode": args.mode, "model": args.base_model,
                             "status": "started", "stop_reason": None, "steps": 0, "train_tokens": 0}
    points: list[dict] = []
    trainer = None
    selected = None
    code, interrupted, reserved, ledger_failed, token = EXIT_ERROR, False, False, False, None
    verdict_code = None                                    # the run's own exit code when a partial close changes the exit code
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    budget = args.cost_cap_usd - args.unmetered_reserve_usd
    meter = CostMeter(price_for(args.base_model), budget, sink=metrics.write,
                      checkpoint_usd=args.checkpoint_usd if is_paid(args.base_model) else 0.0,
                      max_checkpoints=args.max_checkpoints)
    try:
        log.info("run %s mode=%s model=%s cap=$%.2f (metered budget $%.2f, unmetered reserve $%.2f)", run_dir.name,
                 args.mode, args.base_model, args.cost_cap_usd, budget, args.unmetered_reserve_usd)
        adapter = checked_adapter(args.base_model)
        codec = backend.codec(args.base_model)
        renders = RenderCache(codec)
        lr = args.lr if args.lr is not None else (backend.default_lr(args.base_model) if args.mode == "train" else None)
        if lr is not None and not (math.isfinite(lr) and lr > 0):
            raise ValueError(f"learning rate {lr} is not finite and above 0")
        counts = {f: {s: {"call1": len(data[f][s]["call1"]), "call2": len(data[f][s]["call2"])}
                      for s in ("train", "eval")} for f in sorted(data)}
        counts["eval_slice_sizes"] = {k: len(v) for k, v in slices.items()}
        render_info = {"effort": getattr(codec, "effort", None), "renderer": getattr(codec, "renderer_name", None)}
        prereg_path, prereg_sha = write_prereg(run_dir, args, adapter, lr, git, counts, render_info)   # BEFORE step 0
        log.info("prereg.json written, sha256 %s", prereg_sha)
        metrics.write({"kind": "prereg", "sha256": prereg_sha, "learning_rate": lr, "adapter": {
            k: v for k, v in adapter.items() if k != "base_model"}, "rendering": render_info})
        state["prereg_sha256"] = prereg_sha

        anti = anti_gaming_report(slices, renders)               # free and local; same scoring path as the model
        state["anti_gaming"] = anti
        write_json(run_dir / "anti_gaming.json", anti)
        if not anti["pass"]:
            log.error("anti-gaming precheck failed: %s", anti["failures"][:5])
            state["status"] = "refused: anti-gaming precheck failed"
            code = EXIT_REFUSED
            raise _Early()
        train_items = train_items_of(data)
        if args.mode == "train":
            codec.verify_datum(train_items[0])                    # weight 1.0 solely on the answer token

        def eval_cost(sl: dict) -> float:
            items = _unique_items(sl)
            return meter.project(prefill=sum(len(renders.get(i).tokens) for i in items), sample=len(items))
        a_only = {SLICE_A: slices[SLICE_A]}
        final_reserve = (eval_cost(slices) + EVAL_CUSHION_USD) if args.mode == "train" else 0.0   # the selected full eval
        ck = meter.checkpoint_usd
        train_reserve = (final_reserve + eval_cost(a_only) + ck * SAVES_PER_EVAL_POINT   # ... the last a-eval and its saves
                         + (ck if args.download else 0.0))                              # ... and the export checkpoint

        def eval_point(step: int, scorer, state_path, sampler_path, sl: dict, reserve: float, kind: str) -> dict:
            res = evaluate_slices(sl, scorer, renders, meter, reserve_usd=reserve)
            pt = {"step": step, "state_path": state_path, "sampler_path": sampler_path, **res,
                  "spent_usd": meter.spent, "train_tokens": state["train_tokens"]}
            metrics.write({"kind": kind, **pt})
            a = res["slices"][SLICE_A]
            log.info("%s step %d: a BA %.3f NLL %.3f | %s | spent $%.4f", kind, step, a["balanced_accuracy"], a["nll"],
                     f"b BA {res['slices'][SLICE_B]['balanced_accuracy']:.3f}" if SLICE_B in res["slices"] else "a only",
                     meter.spent)
            return pt

        if is_paid(args.base_model):                      # the reservation: before any client exists
            ledger = getattr(args, "ledger_path", None)
            try:
                if not ledger:
                    raise LedgerRefused("no spend ledger path")
                token = reserve_spend(ledger, run_dir.name, args.base_model, args.cost_cap_usd)
                reserved = True
            except (LedgerRefused, OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
                state["status"] = (f"partly done: spend ledger: {_exc_text(exc, 160)}" if isinstance(exc, LedgerPartial)
                                   else f"refused: spend ledger: {_exc_text(exc, 160)}")
                log.error("%s", state["status"])
                print(state["status"], file=sys.stderr)
                code = EXIT_PARTIAL if isinstance(exc, LedgerPartial) else EXIT_REFUSED
                raise _Early()
        backend.open()
        step0 = eval_point(0, backend.base_scorer(args.base_model), None, None, slices, final_reserve, "eval")
        points.append(step0)
        write_json(run_dir / "bench_step0.json", {"run_id": run_dir.name, "model": args.base_model,
                                                  "prereg_sha256": prereg_sha, **step0})
        if args.mode == "bench":
            state["status"], state["stop_reason"] = "bench done", "bench"
            code = EXIT_OK
            raise _Early()

        trainer = backend.new_trainer(adapter, run_dir.name, args.seed, int(args.state_ttl_hours * 3600))
        step, train_tokens, last_eval_step, stop, capped, eval_capped = 0, 0, 0, None, False, False

        def a_point(at_step: int) -> None:
            name = f"{run_dir.name}-step{at_step:05d}"
            meter.charge_checkpoint("save_state", reserve_usd=final_reserve)      # charged BEFORE each save
            sp = trainer.save_state(name)
            meter.charge_checkpoint("save_sampler", reserve_usd=final_reserve)
            sampler = trainer.save_sampler(name + "-sampler")
            points.append(eval_point(at_step, trainer.scorer_from(sampler), sp, sampler, a_only, final_reserve, "eval"))

        for epoch in range(args.epochs):
            order = dec().epoch_order(train_items, args.seed, epoch)
            for i in range(0, len(order), args.batch_size):
                if step >= args.max_steps:
                    stop = "max_steps"
                    break
                batch = order[i:i + args.batch_size]
                examples = [codec.train_example(it) for it in batch]       # the real datums, rendered once each
                toks = sum(n for _, n in examples)
                if train_tokens + toks > args.max_train_tokens:
                    stop = "max_train_tokens"
                    break
                try:
                    meter.charge("train_step", train=toks, reserve_usd=train_reserve)   # keeps the money for the evals
                except CostCapReached as exc:
                    print("cost cap reached")
                    log.warning("cost cap reached: %s", _exc_text(exc))
                    stop, capped = "cost_cap_reached", True
                    break
                out = trainer.train_step([d for d, _ in examples], lr)
                check_step_metrics(out)                                    # NaN/inf loss aborts the run
                step += 1
                train_tokens += toks
                state["steps"], state["train_tokens"] = step, train_tokens
                metrics.write({"kind": "train_step", "step": step, "epoch": epoch, "n": len(batch), "tokens": toks,
                               "metrics": out})
                if step % args.eval_every == 0:
                    try:
                        a_point(step)
                        last_eval_step = step
                    except CostCapReached as exc:
                        print("cost cap reached")
                        log.warning("cost cap reached during an eval point: %s", _exc_text(exc))
                        stop, capped, eval_capped = "cost_cap_reached", True, True
                        break
            if stop:
                break
        state["stop_reason"] = stop or "epochs_done"
        if step > last_eval_step and not eval_capped:
            try:
                a_point(step)
                last_eval_step = step
            except CostCapReached as exc:
                print("cost cap reached")
                log.warning("cost cap reached at the last eval point: %s", _exc_text(exc))
                capped = True
        selected = select_checkpoint(points)
        if selected is not None:                                   # ONE full eval of the selected checkpoint
            full = eval_point(selected["step"], trainer.scorer_from(selected["sampler_path"]), selected["state_path"],
                              selected["sampler_path"], slices, 0.0, "eval_selected")
            selected = {**selected, **{k: full[k] for k in ("slices", "false_flag")}}
        code = EXIT_COST_CAP if capped else EXIT_OK
        state["status"] = "cost cap reached" if capped else "done"
    except _Early:
        pass
    except CostCapReached as exc:
        print("cost cap reached")
        log.warning("cost cap reached: %s", _exc_text(exc))
        state["stop_reason"] = "cost_cap_reached"
        state["status"] = "cost cap reached"
        code = EXIT_COST_CAP
    except BaseException as exc:
        last = traceback.extract_tb(exc.__traceback__)[-1] if exc.__traceback__ else None
        state["status"] = f"error: {_exc_text(exc, 200)}"
        log.error("run failed: %s at %s", _exc_text(exc, 300),
                  _safe_line(f"{Path(last.filename).name}:{last.lineno}") if last else "?")
        if isinstance(exc, KeyboardInterrupt):
            interrupted = True
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        code = EXIT_ERROR
    finally:
        try:
            if args.mode != "bench" and code in (EXIT_OK, EXIT_COST_CAP, EXIT_ERROR):
                if selected is None:
                    selected = select_checkpoint(points)
            if selected is not None and trainer is not None and args.download and code in (EXIT_OK, EXIT_COST_CAP):
                if code == EXIT_COST_CAP:
                    log.warning("--download after a cost-cap stop: fetching the selected checkpoint (the export is "
                                "charged as one checkpoint; the download itself is not metered)")
                dest = download_dir or c0().checked_subdir(DOWNLOAD_ROOT, run_dir.name)
                state["download"] = _download_selected(trainer, selected, state["steps"], dest,
                                                       args.max_download_mb * 1_000_000, meter)
            if selected is not None and selected.get("state_path"):
                (run_dir / "checkpoint_path.txt").write_text(selected["state_path"] + "\n", encoding="utf-8")
            ledger = getattr(args, "ledger_path", None)
            paid = is_paid(args.base_model)
            if reserved or not paid:                                       # the CLOSE line: actual spend + the reserve
                close_landed = ""                                          # "", "line" (a whole line) or "half" (a half line)
                try:
                    unmetered = args.unmetered_reserve_usd if paid else 0.0
                    rec = {"event": "close", "run_id": run_dir.name, "model": args.base_model, "token": token,
                           "mode": args.mode, "metered_spent_usd": meter.spent, "unmetered_reserve_usd": unmetered,
                           "recorded_usd": close_recorded_usd(meter.spent, unmetered), "checkpoints": meter.checkpoints,
                           "checkpoint_usd": meter.checkpoints * meter.checkpoint_usd, "cap_usd": args.cost_cap_usd,
                           "started_at": started, "ended_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                           "exit_code": code, "status": "closed"}
                    if paid:
                        with ledger_lock(ledger):                          # closes are written under the same lock
                            try:
                                append_ledger(ledger, rec)
                            except LedgerAppendFailed as exc_a:            # its bytes (a half line) are in the ledger
                                close_landed = "half" if exc_a.partial else "line"
                                raise
                            close_landed = "line"                          # from here the close line IS in the ledger
                            backup_ledger(ledger)
                            update_pin(ledger)                             # the high-water mark moves after the write
                    else:                                                  # a free run never touches the paid ledger,
                        append_free_log(Path(ledger) if getattr(args, "ledger_explicit", False)   # its backup, pin or lock
                                        else run_dir / "free_log.jsonl", rec)
                except Exception as exc:
                    if close_landed:                                       # the ledger CHANGED: exit 4, wording that says what landed
                        what = ("the spend ledger now ends in a half line that is not a record (restore spend_ledger.jsonl from its "
                                "backup, spend_ledger.jsonl.bak, or have the owner repair it)" if close_landed == "half" else
                                "the CLOSE line WAS written to the spend ledger (this run's spend is booked), but the backup or the pin "
                                "was not refreshed (nothing needs restoring: the next paid run or recorded folder refreshes them)")
                        state["ledger_partial"] = f"PARTLY DONE: {what}: {_exc_text(exc, 120)}"
                        verdict_code, code = code, EXIT_PARTIAL
                        log.error("%s", state["ledger_partial"])
                        print(state["ledger_partial"], file=sys.stderr)
                    else:
                        ledger_failed = True
                        state["ledger_failed"], state["status"] = True, "INVALID_LEDGER"
                        code = EXIT_ERROR
                        log.error("the spend ledger CLOSE line could not be written: %s",
                                  _exc_text(exc, 120))
            _finish(run_dir, args, state, points, meter, selected, code, verdict_code)
        except Exception as exc:                       # a failed report is NOT swallowed: non-zero exit, stamped INVALID
            err = _exc_text(exc, 200)
            log.error("writing the final report failed: %s", err)
            code = EXIT_ERROR
            try:
                write_json(run_dir / "final.json", {"run_id": run_dir.name, "mode": args.mode, "exit_code": EXIT_ERROR,
                                                    "verdict": "INVALID: report write failed", "error": err,
                                                    "spent_usd": meter.spent})
            except Exception as exc2:
                log.error("the failure stamp could not be written either: %s", _safe_line(scrub(type(exc2).__name__)))
        backend.close(session_status(code if verdict_code is None else verdict_code, interrupted))
        metrics.close()
        for h in handlers:
            log.removeHandler(h)
            h.close()
    return code


def _finish(run_dir: Path, args, state: dict, points: list[dict], meter: CostMeter, selected: dict | None,
            code: int, verdict_code: int | None = None) -> None:
    """final.json: the state, the selected checkpoint, and PASS/FAIL against the prereg.json ON DISK (re-read and
    re-hashed, so a changed prereg is an INVALID run, not a pass). An error exit is INVALID and never a PASS; a
    cost-cap stop gets its gates computed and labelled."""
    final = {**state, "exit_code": code, "spent_usd": meter.spent, "cost_cap_usd": args.cost_cap_usd,
             "metered_budget_usd": meter.cap, "unmetered_reserve_usd": args.unmetered_reserve_usd,
             "eval_points": len(points), "steps": state.get("steps", 0)}
    prereg_path = run_dir / "prereg.json"
    vc = code if verdict_code is None else verdict_code          # (the verdict follows the RUN's exit code, not a partial close's 4)
    if state.get("ledger_failed"):
        final["verdict"] = "INVALID: ledger write failed"
        final["parity"] = PARITY_LINE
    elif vc not in (EXIT_OK, EXIT_COST_CAP):
        final["verdict"] = "INVALID: run errored"
        final["parity"] = PARITY_LINE
    elif args.mode == "train" and prereg_path.exists() and points:
        prereg = json.loads(prereg_path.read_text(encoding="utf-8"))
        step0 = next((p for p in points if p["step"] == 0), None)
        if sha256_file(prereg_path) != state.get("prereg_sha256"):
            final["verdict"] = "INVALID: prereg.json changed after it was registered"
        elif step0 is not None and "anti_gaming" in state:
            final["selected"] = selected
            final["selection_rule"] = "lowest slice-a (in-distribution Call 1) eval NLL; slice b is reported, never used"
            final.update(compute_gates(prereg, step0, selected, state["anti_gaming"]))
            final["heldout_slice_reported_once"] = (selected or {}).get("slices", {}).get(SLICE_B)
            final["heldout_split_reported_once"] = {k: (selected or {}).get("slices", {}).get(k) for k in (SLICE_BC, SLICE_BF)}
            if vc == EXIT_COST_CAP:
                final["gates_label"] = "stopped at cost cap"
                final["verdict"] = f"{final['verdict']} [stopped at cost cap]"
    elif args.mode == "bench":
        final["verdict"] = "BENCH ONLY: no gates"
        final["parity"] = PARITY_LINE
    else:
        final["verdict"] = "NO RESULT: stopped before the step-0 eval finished"
        final["parity"] = PARITY_LINE
    final["anti_gaming"] = {"pass": state.get("anti_gaming", {}).get("pass"),
                            "failures": state.get("anti_gaming", {}).get("failures")}
    write_json(run_dir / "final.json", final)
    log.info("final: %s", {k: final.get(k) for k in ("status", "stop_reason", "steps", "spent_usd", "verdict")})


# ----------------------------------------------------------------------------------------------- main

def main(argv: list[str] | None = None, *, backend=None, environ=None, cwd: Path | None = None,
         runs_dir: Path | None = None, download_dir: Path | None = None, git: dict | None = None) -> int:
    """Everything injectable (backend, environment, working folder, folders, git info) so the tests need no network."""
    args = parse_args(argv)
    environ = os.environ if environ is None else environ
    if cwd is None:
        try:
            cwd = Path.cwd()
        except OSError as exc:             # the working folder was removed, or a folder above it cannot be searched
            print(f"refused: the working folder cannot be found ({_n(type(exc).__name__)}): run from an existing folder whose "
                  f"parents can be read", file=sys.stderr)
            return EXIT_REFUSED
    try:
        problems = c0().preflight(environ, cwd)
    except OSError as exc:                 # e.g. a parent folder of the working folder cannot be searched (train.inside_git_repo)
        problems = [f"the working folder cannot be checked for a git repository ({type(exc).__name__}: a parent folder cannot be "
                    f"searched): run from a folder whose parents can be read"]
    if args.unmetered_reserve_usd >= args.cost_cap_usd:
        problems.append(f"--unmetered-reserve-usd {args.unmetered_reserve_usd} leaves no metered budget under the cap "
                        f"{args.cost_cap_usd}")
    try:
        checked_adapter(args.base_model)                 # before any client, any run folder
    except ValueError as exc:
        problems.append(_exc_text(exc))
    root = Path(runs_dir) if runs_dir is not None else RUNS_DIR
    args.ledger_path = default_ledger(root)                  # (read-only for a free run: the ids it must not reuse)
    if args.mode in ("bench", "train") and is_paid(args.base_model):       # the owner's total across runs
        if args.spend_ledger:                                                # one ledger, always: never chosen by the CLI
            problems.append("a paid run always uses the default spend ledger: --spend-ledger is refused")
        else:
            try:
                check_ledger_path(args.ledger_path)
                why = ledger_missing_reason(root, args.ledger_path)
                if why:
                    problems.append(why)
                prior = prior_paid_spend(args.ledger_path)
            except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
                problems.append(f"the spend ledger cannot be used: {_exc_text(exc)}")
            else:
                if prior + args.cost_cap_usd > OWNER_C1_CAP_USD:
                    problems.append(f"prior spend ${prior:.4f} + this cap ${args.cost_cap_usd:.2f} is over the owner's "
                                    f"${OWNER_C1_CAP_USD:g} for C1 and C2 together. " + _OWNER_DECIDES)
    elif args.mode in ("bench", "train") and args.spend_ledger:       # (a free run's own ledger: a dry run and the recovery modes never write one)
        dl = default_ledger(root)
        protected = [dl, dl.with_name(dl.name + ".bak"), dl.with_name(dl.name + ".bak.tmp"), dl.parent / LOCK_NAME,
                     pin_path(dl), pin_path(dl).with_name(PIN_NAME + ".tmp")]
        try:
            if "\x00" in args.spend_ledger:
                raise ValueError("embedded null byte in the path")     # (a name nothing can open: say so, once, whatever else it matches)
            in_runs = _sits_inside(args.spend_ledger, root) or same_path(args.spend_ledger, root)
            on_protected = any(same_path(args.spend_ledger, q) for q in protected)
        except (OSError, ValueError) as exc:                    # a link loop, a relative path from a removed folder, an embedded NUL
            in_runs = on_protected = False
            problems.append(f"the --spend-ledger path cannot be judged ({_exc_text(exc)}): use an absolute path with no link loop in it")
        if in_runs:
            problems.append("a free --spend-ledger may not be the runs folder or sit inside the runs folder (a stray .jsonl there is "
                            "indistinguishable from a copied ledger and blocks every paid gate): use the default (the run's "
                            "own folder) or a path outside runs/")
        if on_protected:
            problems.append("a free run may not use --spend-ledger on the default ledger or its backup, lock or pin "
                            "(only a paid run writes there)")
        args.ledger_path, args.ledger_explicit = Path(args.spend_ledger), True   # a free run's zero line may go anywhere
    if args.mode in ("clear-orphan", "adopt-folder", "restore-from-pin"):
        if args.spend_ledger:
            problems.append(f"--mode {args.mode} always uses the default ledger: --spend-ledger is refused")
        if not args.run_id and args.mode != "restore-from-pin":
            problems.append(f"--mode {args.mode} needs --run-id")
    if problems:
        for p in problems:
            print(f"refused: {_safe_line(p)}", file=sys.stderr)
        return EXIT_REFUSED
    if args.mode == "clear-orphan":
        try:
            model = clear_orphan_prereg(root, args.ledger_path, args.run_id)
        except LedgerPartial as exc:
            print(f"{_exc_text(exc)}", file=sys.stderr)
            return EXIT_PARTIAL
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
            print(f"refused: {_exc_text(exc)}", file=sys.stderr)
            return EXIT_REFUSED
        print(f"cleared the orphan prereg of {args.run_id} ({model}); logged in the ledger")
        return EXIT_OK
    if args.mode == "restore-from-pin":
        try:
            out = restore_from_pin(root, args.ledger_path)
        except LedgerPartial as exc:
            print(f"{_exc_text(exc)}", file=sys.stderr)
            return EXIT_PARTIAL
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
            print(f"refused: {_exc_text(exc)}", file=sys.stderr)
            return EXIT_REFUSED
        for rid, usd in out["adopted"]:
            print(f"booked {rid}: ${usd:.6f}")
        print(f"restored from the pin: topped up ${out['topped_up']:.6f}; the ledger now holds ${out['total']:.6f} "
              f"(pin ${out['pin_usd']:.6f}); pinned again")
        if out["left"]:
            what = ("the ledger was changed (as printed above) and the pin moved" if out["adopted"] or out["topped_up"] > 0
                    else "nothing was booked and nothing was topped up ($0.000000): only the pin was moved, to match the ledger")
            print(f"PARTLY DONE (not a refusal of nothing): {what}, but the "
                  f"folder gate is still closed: {_safe_line(scrub(out['left']))}", file=sys.stderr)
            return EXIT_PARTIAL
        return EXIT_OK
    if args.mode == "adopt-folder":
        try:
            amount = adopt_folder(root, args.ledger_path, args.run_id)
        except LedgerPartial as exc:
            print(f"{_exc_text(exc)}", file=sys.stderr)
            return EXIT_PARTIAL
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
            print(f"refused: {_exc_text(exc)}", file=sys.stderr)
            return EXIT_REFUSED
        print(f"adopted {args.run_id}: ${amount:.6f} recorded in the ledger")
        return EXIT_OK
    backend = backend or TinkerBackend()
    try:
        data = build_data(args.seed, args.train_count, args.eval_count)
        check_leakage(data)
        slices = build_eval_slices(data, args.eval_n, args.seed)
    except (LeakageError, ValueError) as exc:
        print(f"refused: {_exc_text(exc)}", file=sys.stderr)
        return EXIT_REFUSED
    if args.mode == "dry":
        return run_dry(args, backend, data, slices)
    other = sorted(k for k in environ if k.startswith("TINKER_") and k != "TINKER_TELEMETRY")
    if args.mode == "train":
        need = projected_checkpoints(len(train_items_of(data)), args)
        if need > args.max_checkpoints:
            print(f"refused: this run would make up to {need} checkpoints, over --max-checkpoints {args.max_checkpoints}",
                  file=sys.stderr)
            return EXIT_REFUSED
    why_root = _runs_root_unexaminable(root)
    if why_root:                                              # a free run on a runs/ that cannot be searched or listed: say so (no "26 runs today", no crash at mkdir)
        print(f"refused: runs/ cannot be examined ({_safe_line(why_root)}): nothing was written", file=sys.stderr)
        return EXIT_REFUSED
    try:
        run_id = args.run_id or make_run_id(root, taken=ledger_run_ids(args.ledger_path))
        run_dir = c0().checked_subdir(root, run_id)
    except (ValueError, RuntimeError) as exc:                 # a bad id, or the 27th automatic id of a day
        print(f"refused: {_exc_text(exc)}", file=sys.stderr)
        return EXIT_REFUSED
    if args.mode in ("bench", "train") and is_paid(args.base_model) and run_id in ledger_run_ids(args.ledger_path):
        print(f"refused: run id {run_id} is already in the spend ledger (a run id is never reused): nothing was written", file=sys.stderr)
        return EXIT_REFUSED
    try:
        run_dir.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:                                     # runs/ is a file, or a folder above it cannot be written
        print(f"refused: the runs folder cannot be made ({_exc_text(exc)}): nothing was written", file=sys.stderr)
        return EXIT_REFUSED
    try:
        run_dir.mkdir(exist_ok=False)
    except FileExistsError:                                    # an id taken meanwhile (or named by --run-id)
        print(f"refused: run folder {run_id} already exists", file=sys.stderr)
        return EXIT_REFUSED
    except OSError as exc:                                     # runs/ cannot be written (mode 0o555)
        print(f"refused: the run folder cannot be made ({_exc_text(exc)}): nothing was written", file=sys.stderr)
        return EXIT_REFUSED
    if args.mode in ("bench", "train") and is_paid(args.base_model):
        try:
            ensure_pin(args.ledger_path)                           # pin a healthy unpinned ledger: after EVERY refusal above
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
            with contextlib.suppress(OSError):
                run_dir.rmdir()                                    # the empty folder this call just made: a refusal leaves nothing
            # (an empty spend_ledger.lock the pin step may have created is left alone: another process may hold it open)
            print(f"refused: {_exc_text(exc)}", file=sys.stderr)
            return EXIT_REFUSED
    print(f"run {run_id}; other TINKER_ variable names present: {other or 'none'}")
    return run(args, backend, run_dir, data, slices, git if git is not None else git_info(), download_dir)


if __name__ == "__main__":
    sys.exit(main())
