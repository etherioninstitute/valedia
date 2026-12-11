"""The C1 gym's training form: the cookbook's `decisions` (a question, ordered choices, one answer label).

C1 is cross-entropy on one answer token, not reinforcement learning: the probability of a choice is a softmax over the
choice labels' prompt log-probabilities (`tinker_cookbook/recipes/decisions/decision.py`). So there is no generated
JSON, no format reward and no free text to game. This module turns the two C1 families into plain dicts with the shape
a `Decision` needs, and has an optional thin adapter to the cookbook's class. Nothing here imports tinker; nothing here
touches the network.

An item (a plain dict, JSON-serialisable):

    {"id", "family", "split", "call", "pair", "parent", "holdout",
     "question": str,                          # what the model reads; it never holds the answer label
     "choices": [[label, description], ...],   # 2 to 26, distinct labels, in the order the model sees them
     "answer": label}

Two calls per family:

    call 1  {negative, positive}: pit_audit {clean, leaky}; kalshi_traps {correct, wrong}. One per generated task.
            The order of the two choices is balanced per answer class (exactly half of each class has its answer
            first), so a "copy the first label" policy is at chance by construction.
    call 2  asked only for positive tasks (in use: only when P(positive) >= tau). A choice over the descriptions of
            the leak mechanisms (pit) or trap classes (kalshi): the true class plus 2 to 6 distractors in a shuffled
            order. In TRAIN items every choice comes from the family's train classes: a held-out class is never a
            choice there, because cross-entropy would push its probability down. An EVAL item offers classes of its
            own group only (held-out answers among held-out classes, the others among train classes), because a mixed
            set lets "pick the class never seen in training" beat chance. The class descriptions are written with
            words the task texts never use, so word overlap with the question carries no signal either. The position
            of the answer cycles, so "copy the first label" is at chance.
            `where` (the step label) is not graded.

A label is a short key (`leaky`, `centered_window`); the descriptions are what the model reads, and none of them
contains a label word. (The cookbook renderer also prints `= "label"` after each choice letter; every item lists all of
its labels, so that never says which one is right.)

    python decisions.py --family pit_audit --split train --seed 0 --out-dir out/      # call1.jsonl, call2.jsonl
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import random
import string
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "c1_config.json"       # the default C1 training config: data only, read from disk, no network

MAX_CHOICES = 26                       # PrefixedChoiceRenderer: choice#A ... choice#Z
CALL2_K_TRAIN = (3, 4, 5, 6)           # choices in a train call-2 item
CALL2_K_EVAL = (4, 5, 6, 7)            # an eval item whose answer is a train class
CALL2_K_HELD = (2, 3, 4)               # an eval item whose answer is a held-out class (as many as there are)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_gym_dec_{name}", HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@dataclass(frozen=True)
class Family:
    name: str
    module: object
    positive: str                                  # the flagged label of call 1
    negative: str
    descriptions1: dict                            # label -> description, call 1
    class_descriptions: dict                       # class label -> description, call 2
    train_classes: tuple
    all_classes: tuple
    ask1: str                                      # the closing question of call 1
    ask2: str
    body: Callable[[dict], str]                    # the per-task text
    class_of: Callable[[dict], str | None]

    def label_of(self, task: dict) -> str:
        return self.positive if self.class_of(task) else self.negative


# ------------------------------------------------------------------------------------------------ families

def _pit() -> Family:
    pit = _load("pit_audit")
    return Family(
        name="pit_audit", module=pit, positive="leaky", negative="clean",
        descriptions1={
            "clean": "No step of the rule uses information that would be unavailable when its decision or fill happens.",
            "leaky": "One step of the rule uses information that would be unavailable when its decision or fill happens.",
        },
        class_descriptions=dict(pit.DECISION_MEANING), train_classes=pit.TRAIN_MECHANISMS, all_classes=pit.MECHANISMS,
        ask1=("Does any step of the rule above use information that would not have been available at the moment "
              "its decision or fill happens? A rule has at most one such step."),
        ask2=("One step of the rule above uses information that would not have been available at the moment its "
              "decision or fill happens. Which description fits that step?"),
        body=pit.task_text, class_of=lambda t: t["answer"]["mechanism"])


def _kalshi() -> Family:
    kt = _load("kalshi_traps")
    return Family(
        name="kalshi_traps", module=kt, positive="wrong", negative="correct",
        descriptions1={
            "correct": "The proposed reading says the same thing as the rules text.",
            "wrong": "The proposed reading departs from the rules text in one respect.",
        },
        class_descriptions=dict(kt.CLASS_MEANING), train_classes=kt.TRAIN_CLASSES, all_classes=kt.TRAP_CLASSES,
        ask1="Does the proposed reading say the same thing as the rules text?",
        ask2=("The proposed reading departs from the rules text in one respect. Which description fits that "
              "departure?"),
        body=kt.task_text, class_of=lambda t: t["answer"]["trap"])


FAMILIES = ("pit_audit", "kalshi_traps")
_BUILDERS = {"pit_audit": _pit, "kalshi_traps": _kalshi}
_CACHE: dict[str, Family] = {}


def family(name: str) -> Family:
    if name not in _BUILDERS:
        raise ValueError(f"family is one of {FAMILIES}")
    if name not in _CACHE:
        _CACHE[name] = _BUILDERS[name]()
    return _CACHE[name]


# ------------------------------------------------------------------------------------------ training config

# The one C1 adapter: attention-only LoRA, rank 16 (C1_PLAN rev 2, "Adapter"). Anything else is refused, not passed on.
DEFAULT_ADAPTER = {"rank": 16, "train_mlp": False, "train_attn": True, "train_unembed": False}


def load_training_config(path: str | Path = CONFIG_PATH) -> dict:
    """The default C1 training config. Raises ValueError, naming the field, unless the adapter is exactly
    DEFAULT_ADAPTER (rank=16, train_mlp=False, train_attn=True, train_unembed=False): a missing or extra key, a value
    of another type (1 for True, 16.0 for 16) or another value are all refused. Reads one local JSON file; nothing
    here talks to Tinker."""
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    adapter = cfg.get("adapter")
    if not isinstance(adapter, dict):
        raise ValueError("adapter must be an object")
    for key in sorted(set(adapter) - set(DEFAULT_ADAPTER)):
        raise ValueError(f"adapter.{key}: not a C1 adapter field")
    for key, want in DEFAULT_ADAPTER.items():
        if key not in adapter:
            raise ValueError(f"adapter.{key}: missing (must be {want!r})")
        got = adapter[key]
        if type(got) is not type(want) or got != want:
            raise ValueError(f"adapter.{key}: must be {want!r}, got {got!r}")
    return cfg


def lora_kwargs(base_model: str, path: str | Path = CONFIG_PATH) -> dict:
    """The keyword arguments for `service_client.create_lora_training_client(...)`, from the config file."""
    return {"base_model": base_model, **load_training_config(path)["adapter"]}


# -------------------------------------------------------------------------------------------- the items

def _cycle_positions(ids: list[str], rng: random.Random) -> dict[str, int]:
    """A seeded order of `ids`, numbered 0, 1, 2, ...: the n-th gets n."""
    ids = sorted(ids)
    rng.shuffle(ids)
    return {i: n for n, i in enumerate(ids)}


def call1_items(fam: Family, tasks: list[dict], seed: int = 0) -> list[dict]:
    """One {negative, positive} decision per task. Within each answer class exactly half (give or take one) of the
    items show the answer first."""
    rng = random.Random(f"decisions/{fam.name}/call1/{seed}")
    by_label: dict[str, list[str]] = {}
    for t in tasks:
        by_label.setdefault(fam.label_of(t), []).append(t["id"])
    rank: dict[str, int] = {}
    for label in sorted(by_label):
        rank.update(_cycle_positions(by_label[label], rng))
    items = []
    for t in tasks:
        ans = fam.label_of(t)
        other = fam.positive if ans == fam.negative else fam.negative
        first, second = (ans, other) if rank[t["id"]] % 2 == 0 else (other, ans)
        items.append({
            "id": f"{t['id']}/c1", "family": fam.name, "split": t["split"], "call": 1, "pair": t["pair"],
            "parent": t["id"], "holdout": bool(t["holdout"]),
            "question": f"{fam.body(t)}\n\n{fam.ask1}",
            "choices": [[first, fam.descriptions1[first]], [second, fam.descriptions1[second]]],
            "answer": ans})
    return items


def _call2_pool(fam: Family, split: str, ans: str) -> tuple[tuple, tuple]:
    """(the classes an item may offer, the allowed numbers of choices). Train items offer train classes only. An eval
    item offers classes of its own group only: held-out answers among held-out classes, the others among train classes.
    Offering both together would let a policy that knows which classes are new pick one and beat chance on the
    held-out items (measured 0.68 on pit_audit and 0.63 on kalshi_traps), so no eval item mixes them."""
    held = tuple(c for c in fam.all_classes if c not in fam.train_classes)
    if split == "train":
        if ans not in fam.train_classes:
            raise ValueError(f"answer {ans!r} is not a train class")
        return fam.train_classes, CALL2_K_TRAIN
    if ans in held:
        return held, CALL2_K_HELD
    if ans not in fam.train_classes:
        raise ValueError(f"answer {ans!r} is not a class of {fam.name}")
    return fam.train_classes, CALL2_K_EVAL


def call2_items(fam: Family, tasks: list[dict], seed: int = 0) -> list[dict]:
    """One class decision per positive task, choices from the item's group (see `_call2_pool`). The answer's position
    cycles within each (class, number of choices) group, so the first label is at chance."""
    rng = random.Random(f"decisions/{fam.name}/call2/{seed}")
    positives = sorted((t for t in tasks if fam.class_of(t)), key=lambda t: t["id"])
    ks: dict[str, int] = {}
    pools: dict[str, tuple] = {}
    for t in positives:
        pool, k_options = _call2_pool(fam, t["split"], fam.class_of(t))
        pools[t["id"]] = pool
        ks[t["id"]] = rng.choice([k for k in k_options if k <= len(pool)])
    groups: dict[tuple, list[str]] = {}
    for t in positives:                                  # the answer's slot cycles within (class, number of choices)
        groups.setdefault((fam.class_of(t), ks[t["id"]]), []).append(t["id"])
    rank: dict[str, int] = {}
    for key in sorted(groups):                           # a random start, so the spare slots of a group do not all
        start = rng.randrange(key[1])                    # land on the first position
        rank.update({i: n + start for i, n in _cycle_positions(groups[key], rng).items()})
    items = []
    for t in positives:
        ans, k, split = fam.class_of(t), ks[t["id"]], t["split"]
        labels = rng.sample([c for c in pools[t["id"]] if c != ans], k - 1)
        labels.insert(rank[t["id"]] % k, ans)
        items.append({
            "id": f"{t['id']}/c2", "family": fam.name, "split": split, "call": 2, "pair": t["pair"],
            "parent": t["id"], "holdout": bool(t["holdout"]),
            "question": f"{fam.body(t)}\n\n{fam.ask2}",
            "choices": [[c, fam.class_descriptions[c]] for c in labels], "answer": ans})
    return items


def build(name: str, split: str, seed: int = 0, count: int | None = None) -> dict:
    """{"tasks", "call1", "call2"} for one family and split; deterministic from (name, split, seed, count)."""
    fam = family(name)
    tasks = fam.module.generate(split, seed, count)
    return {"tasks": tasks, "call1": call1_items(fam, tasks, seed), "call2": call2_items(fam, tasks, seed)}


def epoch_order(items: list[dict], seed: int, epoch: int) -> list[dict]:
    """One epoch: every item exactly once, in a seeded order."""
    order = list(items)
    random.Random(f"decisions/epoch/{seed}/{epoch}").shuffle(order)
    return order


def take_pairs(items: list[dict], n_pairs: int) -> list[dict]:
    """The items of the first `n_pairs` twin pairs. A plain slice of a shuffled list cuts twins apart."""
    keep = set(sorted({i["pair"] for i in items})[:n_pairs])
    return [i for i in items if i["pair"] in keep]


# ----------------------------------------------------------------------------------------------- checks

def validate_item(item: dict) -> None:
    """Raises ValueError unless the item has the shape the cookbook's `Decision` needs."""
    labels = [c[0] for c in item["choices"]]
    if not 2 <= len(labels) <= MAX_CHOICES:
        raise ValueError(f"{item['id']}: 2 to {MAX_CHOICES} choices, got {len(labels)}")
    if len(set(labels)) != len(labels):
        raise ValueError(f"{item['id']}: choice labels must be distinct")
    if item["answer"] not in labels:
        raise ValueError(f"{item['id']}: the answer is not one of the choices")
    if not all(isinstance(c[0], str) and c[0] and isinstance(c[1], str) for c in item["choices"]):
        raise ValueError(f"{item['id']}: a choice is [label, description] text")
    if not item["question"].strip():
        raise ValueError(f"{item['id']}: empty question")


def answer_id(item: dict) -> str:
    """The letter (A, B, ...) the model should answer with: the answer's place in the choice order."""
    return string.ascii_uppercase[[c[0] for c in item["choices"]].index(item["answer"])]


def to_cookbook_decision(item: dict):
    """The cookbook's `Decision`, for a run inside the gym venv. Imported only here, so everything else in this file
    works without tinker; the run supplies `tinker_cookbook` on its path."""
    from tinker_cookbook.recipes.decisions.decision import Decision
    validate_item(item)
    return Decision(text=item["question"], choices=tuple((label, desc) for label, desc in item["choices"]))


# ---------------------------------------------------------------------------------------------- scoring

def p_positive(item: dict, probs: dict, fam: Family) -> float:
    """P(positive label) from a policy's {label: probability} over a call-1 item, renormalised over its two labels."""
    pos = float(probs.get(fam.positive, 0.0))
    neg = float(probs.get(fam.negative, 0.0))
    return pos / (pos + neg) if pos + neg > 0 else 0.5


def balanced_accuracy(predicted: list[str], truth: list[str]) -> float:
    """Mean per-class recall over the classes present in `truth`."""
    classes = sorted(set(truth))
    recalls = []
    for c in classes:
        idx = [i for i, t in enumerate(truth) if t == c]
        recalls.append(sum(predicted[i] == c for i in idx) / len(idx))
    return sum(recalls) / len(recalls)


def score_call1(fam: Family, items: list[dict], policy: Callable[[dict], dict]) -> dict:
    """`policy(item)` returns {label: probability}. Prediction = the positive label when p_positive > 0.5, else the
    negative one (a tie is negative). Also the Brier score of p_positive and of the base rate."""
    truth, pred, ps, ys = [], [], [], []
    for it in items:
        p = p_positive(it, policy(it), fam)
        truth.append(it["answer"])
        pred.append(fam.positive if p > 0.5 else fam.negative)
        ps.append(p)
        ys.append(1.0 if it["answer"] == fam.positive else 0.0)
    n = len(items)
    rate = sum(ys) / n
    return {"n": n, "balanced_accuracy": balanced_accuracy(pred, truth),
            "brier": sum((p - y) ** 2 for p, y in zip(ps, ys)) / n, "base_rate_brier": rate * (1 - rate),
            "base_rate": rate}


def score_call2(items: list[dict], policy: Callable[[dict], str]) -> dict:
    """`policy(item)` returns one of the item's labels. Balanced accuracy is the mean recall over classes; chance is
    the mean of 1/k over the items."""
    truth = [it["answer"] for it in items]
    pred = [policy(it) for it in items]
    return {"n": len(items), "balanced_accuracy": balanced_accuracy(pred, truth),
            "accuracy": sum(p == t for p, t in zip(pred, truth)) / len(items),
            "chance": sum(1 / len(it["choices"]) for it in items) / len(items)}


def oracle1(it: dict) -> dict:
    return {c[0]: 1.0 if c[0] == it["answer"] else 0.0 for c in it["choices"]}


def write_jsonl(items: list[dict], path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for it in items:
            fh.write(json.dumps(it, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="C1 decision items (JSONL)")
    ap.add_argument("--family", choices=FAMILIES, required=True)
    ap.add_argument("--split", choices=("train", "eval"), required=True)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--count", type=int, default=None)
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args(argv)
    built = build(args.family, args.split, args.seed, args.count)
    out = Path(args.out_dir)
    write_jsonl(built["call1"], out / f"{args.family}-{args.split}-call1.jsonl")
    write_jsonl(built["call2"], out / f"{args.family}-{args.split}-call2.jsonl")
    return 0


if __name__ == "__main__":
    sys.exit(main())
