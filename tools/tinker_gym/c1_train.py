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
`--cost-cap-usd` (default 10, above 25 refused at parse time) is checked BEFORE each call against that call's projected
cost. Held-out classes never reach a train item, and no twin pair straddles train and eval (refused before any run
folder is made). tinker and tinker_cookbook are imported only inside the functions that need them.

Training form: one cross-entropy datum per item (`decision_choice_datums`), weight 1 on the single answer token (the
choice letter after `choice#`). Evaluation: one `sample(max_tokens=1)` per item with `target_prompt_logprobs` naming the
choice-letter tokens at the answer position, and a softmax over the labels (the cookbook's `sample_decision`). There is
no generated JSON and no format reward.

Outputs, in ~/valedia-data/tinker_gym/runs/<run-id>/: prereg.json (written BEFORE step 0), metrics.jsonl (one line per
eval point and one cost line per call), bench_step0.json, final.json, checkpoint_path.txt, train.log.

Exit codes: 0 done; 1 error; 2 refused; 3 cost cap reached (final state written).
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import logging
import math
import os
import random
import subprocess
import sys
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
GYM_HOME = Path.home() / "valedia-data" / "tinker_gym"
RUNS_DIR = GYM_HOME / "runs"
DOWNLOAD_ROOT = Path.home() / "valedia-data" / "tinker.noindex"

FREE_MODEL = "thinkingmachines/Inkling-2-Mini:peft:65536:free"
PAID_MODEL = "thinkingmachines/Inkling-2-Mini"

EXIT_OK, EXIT_ERROR, EXIT_REFUSED, EXIT_COST_CAP = 0, 1, 2, 3
HARD_CAP_USD = 25.0                      # a --cost-cap-usd above this is refused at parse time
DEFAULT_CAP_USD = 10.0
STATE_TTL_S = 7 * 24 * 3600
EXPORT_TTL_S = 3600
RESULT_TIMEOUT_S = 900.0
NLL_FLOOR = 1e-12                        # a probability below this counts as this in the mean NLL (finite JSON)
PARITY_LINE = "mini parity: NOT RUN (pending, owner step)"
CHARS_PER_TOKEN_ESTIMATE = 3.5           # the dry-mode fallback when no tokenizer loads offline

SLICE_A = "a_call1_indist"
SLICE_B = "b_call1_heldout"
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


class CostMeter:
    """Real token counts times the price. `charge` is called before each call: it raises CostCapReached (and adds
    nothing) when spent + this call's cost (+ `reserve_usd`) would pass the cap, so spent never exceeds the cap.
    Tokens are priced as uncached prefill (cache hits are not observable here, so this is the upper bound)."""

    def __init__(self, price: Price, cap_usd: float, sink=None):
        self.price, self.cap, self.spent, self.sink = price, float(cap_usd), 0.0, sink
        self.calls = 0

    def project(self, prefill: int = 0, sample: int = 0, train: int = 0) -> float:
        p = self.price
        return (prefill * p.prefill + sample * p.sample + train * p.train) / 1e6

    def charge(self, call: str, *, prefill: int = 0, sample: int = 0, train: int = 0, reserve_usd: float = 0.0) -> float:
        cost = self.project(prefill, sample, train)
        if self.spent + cost + reserve_usd > self.cap:
            raise CostCapReached(f"{call}: spent {self.spent:.6f} + {cost:.6f} (+ reserve {reserve_usd:.6f}) "
                                 f"would pass the cap {self.cap:.2f}")
        self.spent += cost
        self.calls += 1
        if self.sink:
            self.sink({"kind": "cost", "call": call, "prefill_tokens": prefill, "sample_tokens": sample,
                       "train_tokens": train, "usd": cost, "spent_usd": self.spent, "cap_usd": self.cap})
        return cost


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


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="C1: attention-only rank-16 LoRA on the decisions form (pit_audit + kalshi_traps)")
    ap.add_argument("--mode", choices=("dry", "bench", "train"), required=True)
    ap.add_argument("--base-model", type=_model_type, default=FREE_MODEL,
                    help=f"one of {sorted(PRICES)}; default the free id")
    ap.add_argument("--cost-cap-usd", type=_cap_type, default=DEFAULT_CAP_USD,
                    help=f"hard spend cap (default {DEFAULT_CAP_USD:g}); above {HARD_CAP_USD:g} is refused")
    ap.add_argument("--max-steps", type=_pos_int, default=500)
    ap.add_argument("--max-train-tokens", type=_pos_int, default=20_000_000)
    ap.add_argument("--epochs", type=int, choices=(1, 2), default=1, help="1 or 2 only")
    ap.add_argument("--batch-size", type=_pos_int, default=64)
    ap.add_argument("--lr", type=float, default=None, help="default: the cookbook's LoRA starting point for the model")
    ap.add_argument("--eval-every", type=_pos_int, default=50)
    ap.add_argument("--eval-n", type=_pos_int, default=200, help="eval items per slice per family (cost cap)")
    ap.add_argument("--train-count", type=_even_count, default=None, help="tasks per family (default 5000)")
    ap.add_argument("--eval-count", type=_even_count, default=None, help="tasks per family (default 1000)")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--run-id", default=None, help="default c1-YYYYMMDDx")
    ap.add_argument("--margin-heldout-ba", type=_frac, default=0.05,
                    help="pass: held-out Call-1 BA >= base + this")
    ap.add_argument("--margin-false-flag", type=_frac, default=0.02,
                    help="pass: clean-twin false-flag rate <= base + this")
    ap.add_argument("--download", action="store_true",
                    help="fetch the selected checkpoint into ~/valedia-data/tinker.noindex/<run-id>/ (<= 3 MB/s)")
    ap.add_argument("--max-download-mb", type=_pos_int, default=2048)
    return ap


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Bad arguments exit with code 2 (argparse): a cap above 25, epochs other than 1 or 2, an unknown model id."""
    return build_parser().parse_args(argv)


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


def build_eval_slices(data: dict, eval_n: int | None, seed: int = 0) -> dict[str, list[dict]]:
    """The four eval slices, `eval_n` items per family each (call-1 slices keep twin pairs whole):
    a in-distribution Call 1; b held-out-mechanism Call 1 (held-out classes and, for kalshi, held-out phrasing frames);
    c unmixed Call 2; d eval_mixed_balanced Call 2."""
    d = dec()
    out: dict[str, list[dict]] = {s: [] for s in SLICES}
    for name in sorted(data):
        fam = d.family(name)
        c1 = data[name]["eval"]["call1"]
        c2 = data[name]["eval"]["call2"]
        for slice_name, held in ((SLICE_A, False), (SLICE_B, True)):
            part = [i for i in c1 if bool(i["holdout"]) is held]
            out[slice_name] += d.take_pairs(part, (eval_n // 2) if eval_n else len(part)) if part else []
        part2 = sorted(c2, key=lambda i: (i["pair"], i["id"]))
        part2 = part2[:eval_n] if eval_n else part2
        out[SLICE_C] += part2
        out[SLICE_D] += eval_mixed_balanced(fam, part2, seed)
    for s in SLICES:
        if not out[s]:
            raise ValueError(f"eval slice {s} is empty")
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
        self.decision_renderer = DecisionRenderer(renderers.get_renderer(self.renderer_name, get_tokenizer(model)))

    def render(self, item: dict) -> Rendered:
        r = self.decision_renderer.render(dec().to_cookbook_decision(item))
        return Rendered(tokens=list(r.tokens), choice_pos=int(r.choice_pos), label_tokens=dict(r.label_tokens),
                        labels=list(r.labels))

    def train_datum(self, item: dict):
        """The cookbook's `decision_choice_datums` datum for one item: the answer label's token at the answer
        position, weight 1 there and 0 elsewhere."""
        from tinker_cookbook.recipes.decisions.train import decision_choice_datums
        return decision_choice_datums(self.decision_renderer, [(dec().to_cookbook_decision(item), item["answer"])])[0]


class RenderCache:
    """Renders each eval item once (the eval sets are small and fixed)."""

    def __init__(self, codec):
        self.codec, self._c = codec, {}

    def get(self, item: dict) -> Rendered:
        if item["id"] not in self._c:
            self._c[item["id"]] = self.codec.render(item)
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
    """Balanced accuracy (mean recall over answer classes), accuracy, chance (mean 1/k), mean NLL of the true label;
    plus the same for the held-out and the train-class items. No Brier: these slices are not binary."""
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
                "nll": sum(_nll(probs[i["id"]][i["answer"]]) for i in sub) / len(sub)}

    out = one(items)
    out["by_family"] = {f: one([i for i in items if i["family"] == f]) for f in sorted({i["family"] for i in items})}
    out["heldout_answers"] = one([i for i in items if i["answer"] in
                                  set(d.family(i["family"]).all_classes) - set(d.family(i["family"]).train_classes)])
    out["train_class_answers"] = one([i for i in items if i["answer"] in d.family(i["family"]).train_classes])
    return out


def evaluate_slices(slices: dict[str, list[dict]], scorer, renders, meter: CostMeter | None = None,
                    window: int = 32) -> dict:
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
            meter.charge("eval_sample", prefill=len(r.tokens), sample=1)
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
    return {"slices": out, "false_flag": flags}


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
    cands = [p for p in points if p["step"] > 0 and p.get("state_path")]
    if not cands:
        return None
    return min(cands, key=lambda p: (p["slices"][SLICE_A]["nll"], p["step"]))


def compute_gates(prereg: dict, step0: dict, selected: dict | None, anti: dict) -> dict:
    """PASS/FAIL of each training gate against the pre-registered margins. Parity is not computable here."""
    m = prereg["pass_margins"]
    gates: dict[str, Any] = {"anti_gaming": {"pass": bool(anti["pass"])}}
    if selected is None:
        gates["heldout_call1_ba"] = {"pass": False, "why": "no trained checkpoint"}
        gates["clean_twin_false_flag"] = {"pass": False, "why": "no trained checkpoint"}
    else:
        b0 = step0["slices"][SLICE_B]["balanced_accuracy"]
        b1 = selected["slices"][SLICE_B]["balanced_accuracy"]
        need = m["heldout_call1_ba_min_gain"]
        gates["heldout_call1_ba"] = {"pass": round(b1 - b0, 12) >= round(need, 12), "base": b0, "selected": b1,
                                     "gain": b1 - b0, "required_gain": need}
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


def make_run_id(runs_dir: Path = RUNS_DIR, now: datetime | None = None) -> str:
    """c1-YYYYMMDDx: today's date and the first letter a to z not yet used as a folder in runs_dir."""
    day = (now or datetime.now()).strftime("%Y%m%d")
    for letter in "abcdefghijklmnopqrstuvwxyz":
        if not (Path(runs_dir) / f"c1-{day}{letter}").exists():
            return f"c1-{day}{letter}"
    raise RuntimeError("26 runs today already")


class MetricsWriter:
    def __init__(self, path: Path):
        self.fh = open(path, "a", encoding="utf-8", buffering=1)

    def write(self, rec: dict) -> None:
        self.fh.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **rec},
                                 sort_keys=True, default=str) + "\n")

    def close(self) -> None:
        self.fh.close()


def write_json(path: Path, obj: dict) -> None:
    path.write_text(json.dumps(obj, indent=1, sort_keys=True, default=str) + "\n", encoding="utf-8")


def write_prereg(run_dir: Path, args, adapter: dict, lr: float | None, git: dict, counts: dict) -> tuple[Path, str]:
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
                         "clean_twin_false_flag_max_increase": args.margin_false_flag,
                         "selection": "lowest in-distribution Call-1 eval NLL (slice a) only",
                         "also_required": ["every anti-gaming baseline at or below chance, oracle 1.0",
                                           "mini parity check (owner step)"]},
        "caps": {"cost_cap_usd": args.cost_cap_usd, "hard_cost_cap_usd": HARD_CAP_USD, "max_steps": args.max_steps,
                 "max_train_tokens": args.max_train_tokens, "epochs": args.epochs, "eval_every": args.eval_every,
                 "eval_n_per_slice_per_family": args.eval_n},
        "seed": args.seed,
        "base_model": args.base_model,
        "price_usd_per_million_tokens": asdict(price),
        "adapter": {k: v for k, v in adapter.items() if k != "base_model"},
        "loss": "cross_entropy on the answer token (decision_choice_datums)", "batch_size": args.batch_size,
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
        resp = self.fut.result(timeout=timeout)
        if resp.target_prompt_logprobs is None:
            raise RuntimeError("the sampling response did not include target_prompt_logprobs")
        row = resp.target_prompt_logprobs.to_torch()[self.r.choice_pos - 1]
        return dict(zip(self.r.labels, [float(x) for x in row.tolist()]))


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
        ids = torch.full((len(r.tokens) - 1, len(r.labels)), -1, dtype=torch.int64)
        ids[r.choice_pos - 1] = torch.tensor([r.label_tokens[l] for l in r.labels], dtype=torch.int64)
        fut = self.client.sample(prompt=tinker.ModelInput.from_ints(r.tokens), num_samples=1,
                                 sampling_params=tinker.SamplingParams(max_tokens=1),
                                 target_prompt_logprobs=tinker.TensorData.from_torch_sparse(ids, pad_value=-1))
        return _LogprobFuture(fut, r)


class TinkerTrainer:
    def __init__(self, service_client, training_client, run_id: str):
        self.service, self.tc, self.run_id = service_client, training_client, run_id

    def train_step(self, datums: list, lr: float) -> dict:
        import tinker
        fb = self.tc.forward_backward(datums, loss_fn="cross_entropy")
        opt = self.tc.optim_step(tinker.AdamParams(learning_rate=lr, beta1=0.9, beta2=0.95, eps=1e-8))
        out = fb.result(timeout=RESULT_TIMEOUT_S)
        opt.result(timeout=RESULT_TIMEOUT_S)
        return dict(getattr(out, "metrics", None) or {})

    def save_state(self, name: str) -> str:
        return self.tc.save_state(name, ttl_seconds=STATE_TTL_S).result(timeout=RESULT_TIMEOUT_S).path

    def scorer(self) -> TinkerScorer:
        return TinkerScorer(self.tc.save_weights_and_get_sampling_client().result(timeout=RESULT_TIMEOUT_S))

    def export_urls(self, state_path: str, live: bool):
        """(urls, cleanup) for the weights of `state_path`. The live client's weights are the LAST step's; any other
        checkpoint is loaded into a second training client first."""
        import tinker
        tc = self.tc if live else self.service.create_training_client_from_state(state_path).result(
            timeout=RESULT_TIMEOUT_S)
        export_path = tc.save_weights_external(f"{self.run_id}-export", ttl_seconds=EXPORT_TTL_S).result(
            timeout=RESULT_TIMEOUT_S).path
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

    def new_trainer(self, adapter_kwargs: dict, run_id: str, seed: int) -> TinkerTrainer:
        tc = self._service.create_lora_training_client(**adapter_kwargs, seed=seed).result(timeout=RESULT_TIMEOUT_S)
        return TinkerTrainer(self._service, tc, run_id)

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
    rep = {"tokens": "EXACT (bundled tokenizer)" if exact else
           f"ESTIMATE (characters / {CHARS_PER_TOKEN_ESTIMATE}, no tokenizer available offline)",
           "train_datums": len(train_items),
           "train_datums_by_family": {f: len(data[f]["train"]["call1"]) + len(data[f]["train"]["call2"]) for f in data},
           "train_tokens_per_epoch": train_tokens, "eval_items_per_pass": len(eval_items),
           "eval_tokens_per_pass": eval_tokens, "tokenize_seconds": round(time.time() - t0, 1),
           "batch_size": args.batch_size, "steps_per_epoch": math.ceil(len(train_items) / args.batch_size),
           "models": {}}
    for model, price in PRICES.items():
        m = CostMeter(price, HARD_CAP_USD)
        per_epoch = m.project(train=train_tokens)
        per_eval = m.project(prefill=eval_tokens, sample=len(eval_items))
        rep["models"][model] = {"train_usd_per_epoch": per_epoch, "eval_usd_per_pass": per_eval,
                                "step0_bench_usd": per_eval,
                                "one_epoch_plus_6_evals_usd": per_epoch + 7 * per_eval,
                                "two_epochs_plus_12_evals_usd": 2 * per_epoch + 13 * per_eval}
    return rep


def run_dry(args, backend, data: dict, slices: dict) -> int:
    """No client is created, no file is written, and the network is blocked while the tokenizer loads."""
    codec, why, lr = None, "", None
    with network_blocked():
        try:
            codec = backend.codec(args.base_model)
        except Exception as exc:
            why = f"{type(exc).__name__}: {str(exc)[:120]}"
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
    for model, row in rep["models"].items():
        print(f"{model}: train ${row['train_usd_per_epoch']:.4f}/epoch, eval ${row['eval_usd_per_pass']:.4f}/pass, "
              f"1 epoch + step-0 + 6 evals ${row['one_epoch_plus_6_evals_usd']:.4f}, "
              f"2 epochs + 12 evals ${row['two_epochs_plus_12_evals_usd']:.4f}")
    print("DRYJSON " + json.dumps(rep, sort_keys=True))
    return EXIT_OK


# --------------------------------------------------------------------------------------------- the run

def _download_selected(trainer, selected: dict, last_step: int, dest: Path, max_bytes: int) -> dict:
    """Fetch the selected checkpoint's weights into `dest`, throttled to 3 MB/s, and write dest/manifest.json (sha256
    of every file). A failure is recorded, not raised: the saved state stays on the server."""
    t = c0()
    cleanup = None
    try:
        urls, cleanup = trainer.export_urls(selected["state_path"], live=selected["step"] == last_step)
        rec = t.download_files(urls, dest, max_bytes)
        manifest = {"run_id": dest.name, "step": selected["step"], "state_path": selected["state_path"],
                    "files": {n: {"sha256": sha256_file(dest / n), "bytes": (dest / n).stat().st_size}
                              for n in sorted(rec["files"])}}
        write_json(dest / "manifest.json", manifest)
        return {"status": "ok", "files": rec["files"], "bytes": rec["bytes"], "dir": str(dest)}
    except Exception as exc:
        return {"status": "failed", "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    finally:
        if cleanup:
            cleanup()


def run(args, backend, run_dir: Path, data: dict, slices: dict, git: dict, download_dir: Path | None = None) -> int:
    """bench or train. The order of events: prereg.json, the anti-gaming precheck, the step-0 eval on the base model,
    (train) the training client, the loop with an eval point every `--eval-every` steps and at the end, selection by
    slice-a NLL, the report."""
    handlers = setup_logging(run_dir)
    metrics = MetricsWriter(run_dir / "metrics.jsonl")
    state: dict[str, Any] = {"run_id": run_dir.name, "mode": args.mode, "model": args.base_model,
                             "status": "started", "stop_reason": None, "steps": 0, "train_tokens": 0}
    points: list[dict] = []
    trainer = None
    status = "errored"
    code = EXIT_ERROR
    price = price_for(args.base_model)
    meter = CostMeter(price, args.cost_cap_usd, sink=metrics.write)
    try:
        log.info("run %s mode=%s model=%s cap=$%.2f", run_dir.name, args.mode, args.base_model, args.cost_cap_usd)
        codec = backend.codec(args.base_model)
        renders = RenderCache(codec)
        adapter = dec().lora_kwargs(args.base_model)
        lr = args.lr if args.lr is not None else (backend.default_lr(args.base_model) if args.mode == "train" else None)
        counts = {f: {s: {"call1": len(data[f][s]["call1"]), "call2": len(data[f][s]["call2"])}
                      for s in ("train", "eval")} for f in sorted(data)}
        counts["eval_slice_sizes"] = {k: len(v) for k, v in slices.items()}
        prereg_path, prereg_sha = write_prereg(run_dir, args, adapter, lr, git, counts)   # BEFORE step 0
        log.info("prereg.json written, sha256 %s", prereg_sha)
        metrics.write({"kind": "prereg", "sha256": prereg_sha, "learning_rate": lr, "adapter": {
            k: v for k, v in adapter.items() if k != "base_model"}})
        state["prereg_sha256"] = prereg_sha

        anti = anti_gaming_report(slices, renders)               # free and local; same scoring path as the model
        state["anti_gaming"] = anti
        write_json(run_dir / "anti_gaming.json", anti)
        if not anti["pass"]:
            log.error("anti-gaming precheck failed: %s", anti["failures"][:5])
            state["status"] = "refused: anti-gaming precheck failed"
            status, code = "refused", EXIT_REFUSED
            return code

        eval_reserve = meter.project(prefill=sum(len(renders.get(i).tokens) for i in
                                                 {i["id"]: i for s in slices.values() for i in s}.values()),
                                     sample=len({i["id"] for s in slices.values() for i in s}))

        def eval_point(step: int, scorer, state_path: str | None) -> dict:
            res = evaluate_slices(slices, scorer, renders, meter)
            pt = {"step": step, "state_path": state_path, **res, "spent_usd": meter.spent,
                  "train_tokens": state["train_tokens"]}
            points.append(pt)
            metrics.write({"kind": "eval", **pt})
            a, b = res["slices"][SLICE_A], res["slices"][SLICE_B]
            log.info("eval step %d: a BA %.3f NLL %.3f | b BA %.3f | false-flag %s | spent $%.4f", step,
                     a["balanced_accuracy"], a["nll"], b["balanced_accuracy"], res["false_flag"]["all"]["rate"],
                     meter.spent)
            return pt

        backend.open()
        base_scorer = backend.base_scorer(args.base_model)
        step0 = eval_point(0, base_scorer, None)                  # before any optimiser step
        write_json(run_dir / "bench_step0.json", {"run_id": run_dir.name, "model": args.base_model,
                                                  "prereg_sha256": prereg_sha, **step0})
        if args.mode == "bench":
            state["status"], state["stop_reason"] = "bench done", "bench"
            status, code = "success", EXIT_OK
            return code

        trainer = backend.new_trainer(adapter, run_dir.name, args.seed)
        train_items = train_items_of(data)
        step, train_tokens, last_eval_step, stop, capped = 0, 0, 0, None, False
        for epoch in range(args.epochs):
            order = dec().epoch_order(train_items, args.seed, epoch)
            for i in range(0, len(order), args.batch_size):
                if step >= args.max_steps:
                    stop = "max_steps"
                    break
                batch = order[i:i + args.batch_size]
                toks = sum(len(codec.render(it).tokens) for it in batch)
                if train_tokens + toks > args.max_train_tokens:
                    stop = "max_train_tokens"
                    break
                try:
                    meter.charge("train_step", train=toks, reserve_usd=eval_reserve)   # keeps the money for the last eval
                except CostCapReached as exc:
                    print("cost cap reached")
                    log.warning("cost cap reached: %s", exc)
                    stop, capped = "cost_cap_reached", True
                    break
                out = trainer.train_step([codec.train_datum(it) for it in batch], lr)
                step += 1
                train_tokens += toks
                state["steps"], state["train_tokens"] = step, train_tokens
                metrics.write({"kind": "train_step", "step": step, "epoch": epoch, "n": len(batch), "tokens": toks,
                               "metrics": out})
                if step % args.eval_every == 0:
                    sp = trainer.save_state(f"{run_dir.name}-step{step:05d}")
                    eval_point(step, trainer.scorer(), sp)
                    last_eval_step = step
            if stop:
                break
        state["stop_reason"] = stop or "epochs_done"
        if step > last_eval_step:
            sp = trainer.save_state(f"{run_dir.name}-step{step:05d}")
            eval_point(step, trainer.scorer(), sp)
            last_eval_step = step
        status, code = ("cost_cap", EXIT_COST_CAP) if capped else ("success", EXIT_OK)
        state["status"] = "cost cap reached" if capped else "done"
    except CostCapReached as exc:
        print("cost cap reached")
        log.warning("cost cap reached: %s", exc)
        state["stop_reason"] = "cost_cap_reached"
        state["status"] = "cost cap reached"
        status, code = "cost_cap", EXIT_COST_CAP
    except BaseException as exc:
        state["status"] = f"error: {type(exc).__name__}: {str(exc)[:200]}"
        log.exception("run failed")
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        code = EXIT_ERROR
    finally:
        try:
            if args.mode == "bench" or code == EXIT_REFUSED:
                selected = None
            else:
                selected = select_checkpoint(points)
            if selected is not None and trainer is not None and args.download and code in (EXIT_OK, EXIT_COST_CAP):
                dest = download_dir or c0().checked_subdir(DOWNLOAD_ROOT, run_dir.name)
                state["download"] = _download_selected(trainer, selected, state["steps"], dest,
                                                       args.max_download_mb * 1_000_000)
            if selected is not None:
                (run_dir / "checkpoint_path.txt").write_text(selected["state_path"] + "\n", encoding="utf-8")
            _finish(run_dir, args, state, points, meter, selected, code)
        except Exception:
            log.exception("writing the final report failed")
        backend.close(status)
        metrics.close()
        for h in handlers:
            log.removeHandler(h)
            h.close()
    return code


def _finish(run_dir: Path, args, state: dict, points: list[dict], meter: CostMeter, selected: dict | None,
            code: int) -> None:
    """final.json: the state, the selected checkpoint, and PASS/FAIL against the prereg.json ON DISK (re-read and
    re-hashed, so a changed prereg is an INVALID run, not a pass)."""
    final = {**state, "exit_code": code, "spent_usd": meter.spent, "cost_cap_usd": meter.cap, "eval_points": len(points),
             "steps": state.get("steps", 0)}
    prereg_path = run_dir / "prereg.json"
    if args.mode == "train" and prereg_path.exists() and points:
        prereg = json.loads(prereg_path.read_text(encoding="utf-8"))
        step0 = next((p for p in points if p["step"] == 0), None)
        if sha256_file(prereg_path) != state.get("prereg_sha256"):
            final["verdict"] = "INVALID: prereg.json changed after it was registered"
        elif step0 is not None and "anti_gaming" in state:
            final["selected"] = selected
            final["selection_rule"] = "lowest slice-a (in-distribution Call 1) eval NLL; slice b is reported, never used"
            final.update(compute_gates(prereg, step0, selected, state["anti_gaming"]))
            final["heldout_slice_reported_once"] = (selected or {}).get("slices", {}).get(SLICE_B)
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
    problems = c0().preflight(environ, Path.cwd() if cwd is None else cwd)
    if problems:
        for p in problems:
            print(f"refused: {p}", file=sys.stderr)
        return EXIT_REFUSED
    backend = backend or TinkerBackend()
    try:
        data = build_data(args.seed, args.train_count, args.eval_count)
        check_leakage(data)
        slices = build_eval_slices(data, args.eval_n, args.seed)
    except (LeakageError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    if args.mode == "dry":
        return run_dry(args, backend, data, slices)
    other = sorted(k for k in environ if k.startswith("TINKER_") and k != "TINKER_TELEMETRY")
    root = Path(runs_dir) if runs_dir is not None else RUNS_DIR
    try:
        run_id = args.run_id or make_run_id(root)
        run_dir = c0().checked_subdir(root, run_id)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    run_dir.mkdir(exist_ok=False)
    print(f"run {run_id}; other TINKER_ variable names present: {other or 'none'}")
    return run(args, backend, run_dir, data, slices, git if git is not None else git_info(), download_dir)


if __name__ == "__main__":
    sys.exit(main())
