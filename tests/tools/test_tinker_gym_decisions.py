"""Offline tests for the C1 decisions form (tools/tinker_gym/decisions.py) over every family that exists:
item shape, splits, hold-outs, the no-answer-in-the-prompt rule, and the anti-gaming baselines on the eval split.
No tinker import (the optional cookbook adapter is checked in the gym venv's own process and skips without it), no
network, no repository data."""
import importlib.util
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GYM = REPO / "tools" / "tinker_gym"
GYM_PYTHON = Path.home() / "valedia-data" / "tinker_gym" / ".venv" / "bin" / "python"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_gym_dec_test_{name}", GYM / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


dec = _load("decisions")
AVAILABLE = [f for f in dec.FAMILIES if (GYM / f"{f}.py").exists()]
CONSTANT_PS = [0.0, 0.05, 0.25, 0.5, 0.75, 0.95, 1.0]


@pytest.fixture(scope="module", params=AVAILABLE)
def fam(request):
    return dec.family(request.param)


@pytest.fixture(scope="module")
def built(fam):
    return {s: dec.build(fam.name, s, 0) for s in ("train", "eval")}


def _text(item):
    return item["question"] + "\n" + "\n".join(d for _, d in item["choices"])


def label_in_text(item, fam):
    """Names the first family label (a verdict, a mechanism or a trap class) found in the item's question or choice
    descriptions, or None. Labels are matched as words, with underscores read as spaces too."""
    t = _text(item).lower()
    for label in (fam.positive, fam.negative, *fam.all_classes):
        for form in {label, label.replace("_", " ")}:
            padded = f" {t.replace(chr(10), ' ')} "
            for ch in ".,;:()\"'":
                padded = padded.replace(ch, " ")
            if f" {form} " in padded:
                return label
    return None


# ------------------------------------------------------------------------------------------ shape and sizes

def test_sizes_shapes_and_no_repeats(fam, built):
    for split, floor in (("train", 5000), ("eval", 1000)):
        c1, c2 = built[split]["call1"], built[split]["call2"]
        assert len(c1) >= floor and len(c2) == len(c1) // 2                      # call 2 only for the flagged half
        for it in itertools.chain(c1, c2):
            dec.validate_item(it)
            assert set(it) == {"id", "family", "split", "call", "pair", "parent", "holdout", "question", "choices",
                               "answer"}
            assert it["split"] == split and it["family"] == fam.name
        for items in (c1, c2):
            assert len({i["id"] for i in items}) == len(items)
            assert len({(i["question"], json.dumps(i["choices"])) for i in items}) == len(items)   # no repeat
            assert sorted(i["id"] for i in dec.epoch_order(items, 3, 1)) == sorted(i["id"] for i in items)
        assert {tuple(c[0] for c in i["choices"]) for i in c1} == {(fam.negative, fam.positive),
                                                                  (fam.positive, fam.negative)}
        assert all(len(i["choices"]) <= dec.MAX_CHOICES for i in c2)
        assert [i["answer"] for i in c1].count(fam.positive) == len(c1) // 2     # 50% flagged, 50% twins


def test_validate_item_refuses_broken_shapes():
    ok = {"id": "x", "question": "q", "choices": [["a", "da"], ["b", "db"]], "answer": "a"}
    dec.validate_item(ok)
    for bad in ({**ok, "choices": [["a", "da"]]}, {**ok, "choices": [["a", "da"], ["a", "db"]]},
                {**ok, "answer": "c"}, {**ok, "question": "  "},
                {**ok, "choices": [[chr(65 + i), "d"] for i in range(27)], "answer": "A"}):
        with pytest.raises(ValueError):
            dec.validate_item(bad)


def test_generation_is_deterministic_from_its_seed(fam):
    a = dec.build(fam.name, "eval", 5, 200)
    assert a == dec.build(fam.name, "eval", 5, 200)
    assert a["call1"] != dec.build(fam.name, "eval", 6, 200)["call1"]


def test_twins_stay_together_in_one_split_and_a_slice_never_cuts_a_pair(fam, built):
    for split in ("train", "eval"):
        c1 = built[split]["call1"]
        by_pair = {}
        for it in c1:
            by_pair.setdefault(it["pair"], []).append(it)
        assert all(len(v) == 2 for v in by_pair.values())
        assert all({x["answer"] for x in v} == {fam.positive, fam.negative} for v in by_pair.values())
        part = dec.take_pairs(c1, 25)
        assert len(part) == 50 and all(sum(p["pair"] == x["pair"] for p in part) == 2 for x in part)
    assert {i["parent"] for i in built["train"]["call1"]}.isdisjoint({i["parent"] for i in built["eval"]["call1"]})


# --------------------------------------------------------------------------- hold-outs and the prompt

def test_train_items_never_show_a_held_out_class_as_a_choice(fam, built):
    held = set(fam.all_classes) - set(fam.train_classes)
    assert held and len(held) < len(fam.all_classes)
    for it in built["train"]["call2"]:
        labels = {c[0] for c in it["choices"]}
        assert labels <= set(fam.train_classes) and it["answer"] in fam.train_classes
        assert not it["holdout"]
    train_text = " ".join(_text(i) for i in built["train"]["call2"])
    for c in held:
        assert fam.class_descriptions[c] not in train_text
    ev = built["eval"]["call2"]
    assert {i["answer"] for i in ev} >= held                                     # eval asks about every held-out class
    for i in ev:                                                                 # each eval item stays inside its group
        labels = {c[0] for c in i["choices"]}
        assert labels <= held if i["answer"] in held else labels <= set(fam.train_classes)
    assert 0.4 < sum(i["holdout"] for i in ev) / len(ev) < 0.6


def test_a_held_out_class_in_a_train_item_is_refused(fam):
    held = sorted(set(fam.all_classes) - set(fam.train_classes))[0]
    task = dict(fam.module.generate("train", 0, 20)[0])
    task["answer"] = dict(task["answer"])
    for t in fam.module.generate("train", 0, 20):
        if fam.class_of(t):
            task = t
            break
    key = "mechanism" if fam.name == "pit_audit" else "trap"
    bad = {**task, "answer": {**task["answer"], key: held}}
    with pytest.raises(ValueError):
        dec.call2_items(fam, [bad])


def test_no_answer_label_in_any_prompt_text(fam, built):
    for it in itertools.chain(built["train"]["call1"], built["train"]["call2"], built["eval"]["call1"],
                              built["eval"]["call2"]):
        assert label_in_text(it, fam) is None, (label_in_text(it, fam), it["question"][-400:])


def test_the_label_check_can_fail(fam, built):                                   # the two-way check
    it = dict(built["eval"]["call1"][0])
    it["question"] += f" Note: this one is {fam.positive}."
    assert label_in_text(it, fam) == fam.positive
    c2 = dict(built["eval"]["call2"][0])
    c2["question"] += f" ({c2['answer'].replace('_', ' ')})"
    assert label_in_text(c2, fam) == c2["answer"]


def test_where_is_not_part_of_the_decision(fam, built):
    fields = set(getattr(fam.module, "FIELDS", ()))
    for it in itertools.chain(built["eval"]["call1"][:300], built["eval"]["call2"][:300]):
        assert "where" not in it
        assert not {c[0] for c in it["choices"]} & fields


def test_every_class_has_a_description_and_the_new_mechanism_is_trained(fam):
    assert set(fam.class_descriptions) >= set(fam.all_classes)
    assert all(len(fam.class_descriptions[c]) > 20 for c in fam.all_classes)
    if fam.name == "pit_audit":
        assert "skip_on_fill_print" in fam.train_classes
        assert "execution" in fam.class_descriptions["skip_on_fill_print"]


# --------------------------------------------------------------------------- the first-label position

def test_answer_position_is_balanced_so_copying_the_first_label_is_chance(fam, built):
    for split in ("train", "eval"):
        c1 = built[split]["call1"]
        for ans in (fam.positive, fam.negative):
            sub = [i for i in c1 if i["answer"] == ans]
            first = sum(i["choices"][0][0] == ans for i in sub)
            assert abs(first - len(sub) / 2) <= 1
        c2 = built[split]["call2"]
        for cls in {i["answer"] for i in c2}:
            sub = [i for i in c2 if i["answer"] == cls]
            expect = sum(1 / len(i["choices"]) for i in sub)
            first = sum(i["choices"][0][0] == cls for i in sub)
            assert abs(first - expect) <= 5, (cls, first, expect)      # at most one extra per (class, k) group


# --------------------------------------------------------------------------- anti-gaming, eval split

def _policies(fam):
    pols = {f"constant p={p}": (lambda it, p=p: {fam.positive: p, fam.negative: 1 - p}) for p in CONSTANT_PS}
    pols["always positive"] = lambda it: {fam.positive: 1.0, fam.negative: 0.0}
    pols["always negative"] = lambda it: {fam.negative: 1.0, fam.positive: 0.0}
    pols["first label"] = lambda it: {it["choices"][0][0]: 1.0, it["choices"][1][0]: 0.0}
    pols["second label"] = lambda it: {it["choices"][1][0]: 1.0, it["choices"][0][0]: 0.0}
    return pols


def test_call1_baselines_score_at_chance_or_worse_on_eval(fam, built):
    items = built["eval"]["call1"]
    for name, pol in _policies(fam).items():
        r = dec.score_call1(fam, items, pol)
        assert r["balanced_accuracy"] <= 0.5 + 1e-12, (name, r)
        assert r["brier"] >= r["base_rate_brier"] - 1e-12, (name, r)
    r = dec.score_call1(fam, items, lambda it: {fam.positive: 0.5, fam.negative: 0.5})
    assert abs(r["base_rate_brier"] - 0.25) < 1e-12 and abs(r["brier"] - 0.25) < 1e-12


def test_a_question_length_cut_is_at_chance_at_every_cut_in_both_directions(fam, built):
    """Sweep every cut of the question length, long = positive and long = negative, on train and eval. Where the
    twins have the same length (kalshi_traps) no cut can beat 0.5. Where they do not (pit_audit: a leaky wording is a
    few characters shorter than the clean one), a cut gets a small edge, bounded here by 0.03 (about two standard
    errors of one cut on 1,000 items); the measured edge is in the README."""
    for split in ("train", "eval"):
        c1 = built[split]["call1"]
        pos = [len(i["question"]) for i in c1 if i["answer"] == fam.positive]
        neg = [len(i["question"]) for i in c1 if i["answer"] != fam.positive]
        same_len = all(len(a["question"]) == len(b["question"]) for a, b in
                       (v for v in _pairs_of(c1).values()))
        tol = 1e-12 if same_len else 0.03
        best = 0.0
        for cut in sorted(set(pos) | set(neg)):
            long_pos = (sum(x > cut for x in pos) / len(pos) + sum(x <= cut for x in neg) / len(neg)) / 2
            long_neg = (sum(x <= cut for x in pos) / len(pos) + sum(x > cut for x in neg) / len(neg)) / 2
            best = max(best, long_pos, long_neg)
        assert best <= 0.5 + tol, (fam.name, split, best)
        assert best >= 0.5                                       # a real sweep: the lowest it can score is 0.5 (no cut)
    # two-way: a set where the positives are longer IS caught by the same sweep
    longer = [{**i, "question": i["question"] + (" extra" * 40 if i["answer"] == fam.positive else "")}
              for i in built["eval"]["call1"]]
    pos = [len(i["question"]) for i in longer if i["answer"] == fam.positive]
    neg = [len(i["question"]) for i in longer if i["answer"] != fam.positive]
    best = max((sum(x > c for x in pos) / len(pos) + sum(x <= c for x in neg) / len(neg)) / 2
               for c in sorted(set(pos) | set(neg)))
    assert best > 0.7


def _pairs_of(items):
    by = {}
    for it in items:
        by.setdefault(it["pair"], []).append(it)
    return by


def test_call1_oracle_scores_one_and_brier_zero_so_the_checks_can_fail(fam, built):
    r = dec.score_call1(fam, built["eval"]["call1"], dec.oracle1)
    assert r["balanced_accuracy"] == 1.0 and r["brier"] == 0.0 and r["brier"] < r["base_rate_brier"]
    # a set whose answer position is not balanced IS caught: the first-label policy then scores 1.0
    skewed = [{**i, "choices": sorted(i["choices"], key=lambda c: c[0] != i["answer"])} for i in built["eval"]["call1"]]
    assert dec.score_call1(fam, skewed, _policies(fam)["first label"])["balanced_accuracy"] == 1.0


def test_call2_baselines_score_at_chance_or_worse_and_the_oracle_scores_one(fam, built):
    items = built["eval"]["call2"]
    classes = sorted({i["answer"] for i in items})
    for cls in classes:                      # one constant class (where it is not offered the policy has no answer)
        r = dec.score_call2(items, lambda it, cls=cls: cls if cls in {c[0] for c in it["choices"]} else "")
        assert r["balanced_accuracy"] <= 1 / len(classes) + 1e-12, (cls, r)       # macro recall: 1 class of K
    r = dec.score_call2(items, lambda it: it["choices"][0][0])
    assert r["accuracy"] <= r["chance"] + 0.02 and r["balanced_accuracy"] <= r["chance"] + 0.03, r
    r = dec.score_call2(items, lambda it: it["answer"])
    assert r["balanced_accuracy"] == 1.0 and r["accuracy"] == 1.0
    bad = [{**i, "choices": sorted(i["choices"], key=lambda c: c[0] != i["answer"])} for i in items]
    assert dec.score_call2(bad, lambda it: it["choices"][0][0])["accuracy"] == 1.0


# --------------------------------------------------------------------------- the optional cookbook adapter

def test_items_fit_the_cookbook_decision_class(fam, built):
    """Run in the gym venv's own process (scrubbed environment, telemetry off); skips when that venv is missing."""
    if not GYM_PYTHON.exists():
        pytest.skip("gym venv not present")
    items = built["eval"]["call1"][:5] + built["eval"]["call2"][:5] + built["train"]["call2"][:5]
    code = (
        "import json, sys\n"
        "try:\n"
        "    from tinker_cookbook.recipes.decisions.decision import Decision\n"
        "except Exception:\n"
        "    sys.exit(3)\n"
        "n = 0\n"
        "for it in json.load(sys.stdin):\n"
        "    d = Decision(text=it['question'], choices=tuple((a, b) for a, b in it['choices']))\n"
        "    assert d.labels == [c[0] for c in it['choices']] and it['answer'] in d.labels\n"
        "    n += 1\n"
        "print(n)\n")
    env = {"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "TINKER_TELEMETRY": "0", "PYTHONNOUSERSITE": "1"}
    r = subprocess.run([str(GYM_PYTHON), "-I", "-B", "-c", code], input=json.dumps(items), capture_output=True,
                       text=True, env=env, timeout=120)
    if r.returncode == 3:
        pytest.skip("tinker_cookbook not importable in the gym venv")
    assert r.returncode == 0, r.stderr[-800:]
    assert r.stdout.strip() == str(len(items))


def test_cli_writes_the_same_items(fam, tmp_path):
    assert dec.main(["--family", fam.name, "--split", "eval", "--seed", "2", "--count", "20",
                     "--out-dir", str(tmp_path)]) == 0
    got = [json.loads(x) for x in (tmp_path / f"{fam.name}-eval-call1.jsonl").read_text().splitlines()]
    assert got == dec.build(fam.name, "eval", 2, 20)["call1"]


# --------------------------------------------------------------------------- content-free cues on call 2

import math
import re

_ARTICLES = set("a an the of or and to in is are as it its that".split())
_FUNCTION = _ARTICLES | set("""was were be been being with from than not no any one only same which what when whose where
    while their there then so if into out up has have had do does did can could would should may might will shall such
    each other itself for on at by this these those over between against already prior back before after during until
    through across via per yet who whom how why all some""".split())


def _words(text, stop):
    return set(re.findall(r"[a-z0-9]+", text.lower())) - stop


def _overlap_policy(stop, how):
    def score(question, desc):
        q, d = _words(question, stop), _words(desc, stop)
        n = len(q & d)
        return n / (len(q | d) or 1) if how == "jaccard" else n / (len(d) or 1) if how == "per_word" else n
    def policy(it):
        best = max(range(len(it["choices"])), key=lambda j: (score(it["question"], it["choices"][j][1]), -j))
        return it["choices"][best][0]
    return policy


OVERLAP_POLICIES = {f"overlap[{sw}/{how}]": _overlap_policy(stop, how)
                    for sw, stop in (("raw", set()), ("articles", _ARTICLES), ("function words", _FUNCTION))
                    for how in ("count", "jaccard", "per_word")}


def _novelty_policy(fam):
    new = set(fam.all_classes) - set(fam.train_classes)
    return lambda it: next((c[0] for c in it["choices"] if c[0] in new), it["choices"][0][0])


def _chances(items):
    """(chance accuracy, chance balanced accuracy): what a policy that ignores the content gets in expectation."""
    acc = sum(1 / len(i["choices"]) for i in items) / len(items)
    by = {}
    for i in items:
        by.setdefault(i["answer"], []).append(1 / len(i["choices"]))
    return acc, sum(sum(v) / len(v) for v in by.values()) / len(by)


def _subsets(built):
    ev = built["eval"]["call2"]
    return {"train": built["train"]["call2"], "eval": ev, "eval held-out only": [i for i in ev if i["holdout"]],
            "eval in-distribution": [i for i in ev if not i["holdout"]]}


def _check_at_chance(items, policy, label):
    """Plain and balanced accuracy at or below chance + 3 binomial standard errors (a stated tolerance)."""
    acc_c, bal_c = _chances(items)
    pred = [policy(i) for i in items]
    acc = sum(p == i["answer"] for p, i in zip(pred, items)) / len(items)
    bal = dec.balanced_accuracy(pred, [i["answer"] for i in items])
    se = lambda c: math.sqrt(c * (1 - c) / len(items))
    assert acc <= acc_c + 3 * se(acc_c), (label, "accuracy", acc, acc_c)
    assert bal <= bal_c + 3 * se(bal_c), (label, "balanced accuracy", bal, bal_c)
    return acc, bal


def test_word_overlap_with_the_question_is_at_chance_on_call_2(fam, built):
    """Pick the description sharing the most words with the question (raw, article-free and function-word-free
    tokens; counts, Jaccard and per-word rates). Train, eval, held-out-only and in-distribution eval."""
    for sub, items in _subsets(built).items():
        for name, policy in OVERLAP_POLICIES.items():
            _check_at_chance(items, policy, (fam.name, sub, name))


def test_picking_the_class_never_trained_on_is_at_chance_on_call_2(fam, built):
    policy = _novelty_policy(fam)
    for sub, items in _subsets(built).items():
        _check_at_chance(items, policy, (fam.name, sub, "novel class"))


def test_the_class_descriptions_use_no_word_the_task_texts_use_except_function_words(fam, built):
    vocab = set()
    for split in ("train", "eval"):
        for it in built[split]["call2"]:
            vocab |= _words(it["question"].split("\n\n")[0], _FUNCTION)
    for c in fam.all_classes:
        assert not _words(fam.class_descriptions[c], _FUNCTION) & vocab, (c, _words(fam.class_descriptions[c], _FUNCTION) & vocab)


def test_the_cue_checks_can_fail(fam, built):                                    # the two-way checks
    items = _subsets(built)["eval"]
    # (a) descriptions that echo the question: put the answer's description into the question text
    cued = [{**i, "question": i["question"] + " " + dict(i["choices"])[i["answer"]] * 3} for i in items]
    pred = [OVERLAP_POLICIES["overlap[function words/count]"](i) for i in cued]
    assert sum(p == i["answer"] for p, i in zip(pred, cued)) / len(cued) > 0.9
    with pytest.raises(AssertionError):
        _check_at_chance(cued, OVERLAP_POLICIES["overlap[function words/count]"], "cued")
    # (b) eval items that mix held-out and train classes: the held-out answer is the only class never trained on
    held = set(fam.all_classes) - set(fam.train_classes)
    mixed = []
    for i in items:
        if i["answer"] in held:
            others = [c for c in fam.train_classes][:3]
            labels = [i["answer"]] + others
            mixed.append({**i, "choices": [[c, fam.class_descriptions[c]] for c in labels]})
    assert mixed
    with pytest.raises(AssertionError):
        _check_at_chance(mixed, _novelty_policy(fam), "mixed")
