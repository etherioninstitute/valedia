"""Offline tests for the C1b resolution-criteria trap family (tools/tinker_gym/kalshi_traps.py): the generator, the
twins, the splits and the hold-outs. The decision form and the anti-gaming baselines on the eval split are in
test_tinker_gym_decisions.py (it runs this family too). No tinker import, no network, no repository data."""
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GYM = REPO / "tools" / "tinker_gym"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_gym_kal_test_{name}", GYM / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


kt = _load("kalshi_traps")


@pytest.fixture(scope="module")
def train_tasks():
    return kt.generate("train", 0)


@pytest.fixture(scope="module")
def eval_tasks():
    return kt.generate("eval", 0)


def _pairs(tasks):
    by = {}
    for t in tasks:
        by.setdefault(t["pair"], []).append(t)
    return by


def twin_problems(a, b):
    """What is wrong with a twin pair (an empty list: nothing). The twins share the title; they have the same total
    length; exactly one of rules and interpretation differs, and in the rules exactly one sentence differs."""
    problems = []
    if a["market_title"] != b["market_title"]:
        problems.append("titles differ")
    if len(kt.task_text(a)) != len(kt.task_text(b)):
        problems.append("lengths differ")
    r_diff, i_diff = a["rules_text"] != b["rules_text"], a["proposed_interpretation"] != b["proposed_interpretation"]
    if r_diff == i_diff:
        problems.append("not exactly one of rules and interpretation differs")
    if r_diff:
        sa, sb = re.split(r"(?<=\.) ", a["rules_text"]), re.split(r"(?<=\.) ", b["rules_text"])
        if len(sa) != len(sb) or sum(x != y for x, y in zip(sa, sb)) != 1:
            problems.append("more than one rules sentence differs")
    return problems


# ---------------------------------------------------------------------------------------------- the enum

def test_classes_and_holdout_are_fixed_by_name():
    assert len(kt.TRAP_CLASSES) == 7 and kt.TRAP_CLASSES == tuple(sorted(kt.TRAP_CLASSES))
    assert set(kt.TRAP_CLASSES) == {"source_mismatch", "preliminary_vs_revised", "boundary_inequality",
                                    "time_window_or_tz", "metric_definition", "void_or_postponement",
                                    "entity_or_scope_mismatch"}
    assert kt.HOLDOUT_CLASSES == ("entity_or_scope_mismatch", "void_or_postponement")
    assert set(kt.TRAIN_CLASSES) == set(kt.TRAP_CLASSES) - set(kt.HOLDOUT_CLASSES) and len(kt.TRAIN_CLASSES) == 5
    assert set(kt.CLASS_MEANING) == set(kt.TRAP_CLASSES) == set(kt.CLASSES)
    for c, spec in kt.CLASSES.items():
        assert len(spec["frames"]) >= 3 and spec["pairings"]
        for rules_t, interp_t in spec["frames"]:
            assert "{R}" in rules_t and "{I}" in interp_t
        for p in spec["pairings"]:
            assert all(len(p[side][o]) >= 3 for side in "RI" for o in (0, 1))


# ---------------------------------------------------------------------------------------------- generator

def test_sizes_balance_no_repeats_and_determinism(train_tasks, eval_tasks):
    assert len(train_tasks) >= 5000 and len(eval_tasks) >= 1000
    for tasks in (train_tasks, eval_tasks):
        v = [t["answer"]["verdict"] for t in tasks]
        assert v.count("correct") == v.count("wrong") == len(tasks) // 2
        assert len({kt.task_text(t) for t in tasks}) == len(tasks)                 # one epoch never repeats a task
        assert len({t["id"] for t in tasks}) == len(tasks)
        for t in tasks:
            assert set(t) == {"id", "family", "split", "pair", "holdout", "frame", "eval_only_frame", "market_title",
                              "rules_text", "proposed_interpretation", "answer"}
            assert t["answer"]["trap"] in (None, *kt.TRAP_CLASSES)
            assert (t["answer"]["trap"] is None) == (t["answer"]["verdict"] == "correct")
    assert sorted(t["id"] for t in kt.epoch_order(eval_tasks, 3, 1)) == sorted(t["id"] for t in eval_tasks)
    a, b = kt.generate("eval", 7, 200), kt.generate("eval", 7, 200)
    assert a == b and kt.generate("eval", 8, 200) != a and kt.generate("train", 7, 200) != kt.generate("train", 8, 200)


def test_fifty_fifty_overall_and_in_every_class(train_tasks, eval_tasks):
    for tasks in (train_tasks, eval_tasks):
        by_class = {}
        for t in tasks:
            if t["answer"]["trap"]:
                by_class[t["answer"]["trap"]] = by_class.get(t["answer"]["trap"], 0) + 1
        assert min(by_class.values()) >= 0.9 * len(tasks) / 2 / (len(by_class) + 3)   # no class is starved
    train_n = {t["answer"]["trap"] for t in train_tasks} - {None}
    assert train_n == set(kt.TRAIN_CLASSES)


def test_twins_differ_by_one_clause_and_have_exactly_the_same_length(train_tasks, eval_tasks):
    for tasks in (train_tasks, eval_tasks):
        pairs = _pairs(tasks)
        assert all(len(v) == 2 for v in pairs.values())
        sides = set()
        for a, b in pairs.values():
            assert twin_problems(a, b) == [], (kt.task_text(a), kt.task_text(b))
            assert {a["answer"]["verdict"], b["answer"]["verdict"]} == {"correct", "wrong"}
            assert a["split"] == b["split"] and a["holdout"] == b["holdout"] and a["frame"] == b["frame"]
            sides.add(a["rules_text"] != b["rules_text"])
        assert sides == {True, False}                                                # both sides get flipped


def test_the_twin_check_can_fail(eval_tasks):                                        # the two-way check
    a, b = list(_pairs(eval_tasks).values())[0]
    assert twin_problems(a, b) == []
    longer = {**b, "proposed_interpretation": b["proposed_interpretation"] + " Yes."}
    assert "lengths differ" in twin_problems(a, longer)
    retitled = {**b, "market_title": b["market_title"] + "!"}
    assert "titles differ" in twin_problems(a, retitled)
    both = {**b, "rules_text": b["rules_text"].replace("a", "e", 1) if "a" in b["rules_text"] else "x",
            "proposed_interpretation": b["proposed_interpretation"].replace("o", "u", 1)}
    assert twin_problems(a, both)


def test_a_text_length_policy_is_at_chance_at_every_threshold(eval_tasks):
    """Twins have the same length, so any cut on the text length gives the same answer to both twins."""
    lengths = sorted({len(kt.task_text(t)) for t in eval_tasks})
    wrong = [t for t in eval_tasks if t["answer"]["verdict"] == "wrong"]
    right = [t for t in eval_tasks if t["answer"]["verdict"] == "correct"]
    for cut in lengths:
        tpr = sum(len(kt.task_text(t)) > cut for t in wrong) / len(wrong)
        tnr = sum(len(kt.task_text(t)) <= cut for t in right) / len(right)
        assert (tpr + tnr) / 2 <= 0.5 + 1e-12, cut
    assert any(sum(len(kt.task_text(t)) > cut for t in wrong) not in (0, len(wrong)) for cut in lengths)  # cuts do cut


# ---------------------------------------------------------------------------------------------- splits

def test_train_and_eval_never_share_a_task_or_a_name(train_tasks, eval_tasks):
    assert not {kt.task_text(t) for t in train_tasks} & {kt.task_text(t) for t in eval_tasks}
    assert not {t["market_title"] for t in train_tasks} & {t["market_title"] for t in eval_tasks}
    def names(tasks):
        agencies, metrics = set(), set()
        for t in tasks:
            agencies |= set(re.findall(r"[A-Z][a-z]+ (?:Statistics Office|Census Bureau|Data Authority|Economic Council|"
                                       r"Survey Institute)", kt.task_text(t)))
        for t in tasks:
            for m in kt._METRICS["train"] + kt._METRICS["eval"]:
                if m in kt.task_text(t).lower():
                    metrics.add(m)
        return agencies, metrics
    (a_tr, m_tr), (a_ev, m_ev) = names(train_tasks[:1500]), names(eval_tasks)
    assert a_tr and a_ev and not a_tr & a_ev
    assert m_tr <= set(kt._METRICS["train"]) and m_ev <= set(kt._METRICS["eval"]) and not m_tr & m_ev
    for kind in ("_FIRST", "_TZ", "_PROV", "_METRICS"):                              # the word lists are disjoint
        tr, ev = getattr(kt, kind)["train"], getattr(kt, kind)["eval"]
        flat = lambda x: set(x) if isinstance(x[0], str) else {w for part in x for w in part}
        assert not flat(tr) & flat(ev)


def test_held_out_classes_and_phrasings_appear_only_in_eval(train_tasks, eval_tasks):
    assert not any(t["holdout"] or t["eval_only_frame"] for t in train_tasks)
    assert not {t["answer"]["trap"] for t in train_tasks} & set(kt.HOLDOUT_CLASSES)
    ev_wrong = [t for t in eval_tasks if t["answer"]["verdict"] == "wrong"]
    held = sum(t["holdout"] for t in ev_wrong)
    assert held == len(ev_wrong) // 2
    assert {t["answer"]["trap"] for t in ev_wrong if t["holdout"]} == set(kt.HOLDOUT_CLASSES)
    assert all(t["answer"]["trap"] in kt.HOLDOUT_CLASSES for t in eval_tasks if t["holdout"] and t["answer"]["trap"])
    last = {c: len(s["frames"]) - 1 for c, s in kt.CLASSES.items()}
    assert any(t["eval_only_frame"] and not t["holdout"] and t["frame"] == last[t["answer"]["trap"]]
               for t in ev_wrong)                                                    # eval has phrasings train lacks
    for t in train_tasks:
        c = t["answer"]["trap"]
        if c:
            assert t["frame"] < last[c]


# ---------------------------------------------------------------------------------------------- the text

def test_text_never_holds_the_answer(train_tasks, eval_tasks):
    banned = ["correct", "wrong", "trap", "mismatch", "verdict"] + [c.replace("_", " ") for c in kt.TRAP_CLASSES] \
        + list(kt.TRAP_CLASSES)
    for t in train_tasks[:1500] + eval_tasks:
        text = kt.task_text(t).lower()
        for w in banned:
            assert w not in text, (w, text)
        assert "valedia" not in text
        assert json.dumps(t["answer"]) not in text
    for words in (kt.CLASSES, kt.CLASS_MEANING):                                     # the phrase banks too
        blob = json.dumps(words).lower()
        assert not any(w in blob for w in ("correct", "wrong", "valedia"))


def test_everything_is_made_up_no_real_kalshi_text_or_agency(train_tasks, eval_tasks):
    real = ("kalshi", "cftc", "bls", "bureau of labor", "federal reserve", "fomc", "treasury", "census bureau of the",
            "u.s.", "united states", "bea", "eia", "nws", "noaa", "s&p", "nasdaq", "dow jones", "bitcoin", "nonfarm",
            "cpi", "gdp", "unemployment rate")
    blob = json.dumps([kt.CLASSES, kt.CLASS_MEANING, kt._FILLERS, kt._TITLES, kt._METRICS, kt._RELS, kt._KINDS,
                       kt._FIRST, kt._TZ, kt._PROV]).lower()
    for t in train_tasks[:1000] + eval_tasks[:500]:
        blob += kt.task_text(t).lower()
    padded = re.sub(r"[^a-z0-9&.]+", " ", blob)
    for word in real:
        assert f" {word} " not in f" {padded} ", word
    years = {int(y) for y in re.findall(r"\b(20\d\d)-\d\d-\d\d\b", blob)}
    assert years and min(years) >= 2034                                              # no date a real market has had


def test_cli_writes_the_same_tasks(tmp_path):
    out = tmp_path / "t.jsonl"
    assert kt.main(["--split", "eval", "--seed", "2", "--count", "20", "--out", str(out)]) == 0
    assert [json.loads(x) for x in out.read_text().splitlines()] == kt.generate("eval", 2, 20)
    with pytest.raises(ValueError):
        kt.generate("eval", 0, 7)
    with pytest.raises(ValueError):
        kt.generate("dev", 0, 10)
