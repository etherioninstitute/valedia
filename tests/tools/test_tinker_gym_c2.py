"""Offline tests for C2 (tools/tinker_gym/c2_tasks.py, c2_reward.py, c2_train.py): the task generator and its executed
truth, the grader's payoff table, and the trainer on a fake Tinker client. No network, no tinker import, no market data.

Every property is tested both ways: the test also shows that a broken version of the thing is caught (a mutant payoff,
a wrong truth function, a leaky split, a cap that is crossed, a ledger that is full)."""
import collections
import copy
import functools
import importlib.util
import json
import math
import os
import re
import socket
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GYM = REPO / "tools" / "tinker_gym"
CONFIG = GYM / "c2_config.json"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_gym_c2_test_{name}", GYM / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


T = _load("c2_tasks")
R = _load("c2_reward")
TR = _load("c2_train")
C1 = TR.c1


def full_cfg():
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def small_cfg():
    cfg = full_cfg()
    cfg["data"]["pairs"] = {"train": 15, "dev": 5, "heldout": 12}
    cfg["data"]["unclear"] = {"train": 8, "dev": 4, "heldout": 6}
    cfg["data"]["replay_items"] = 40
    return cfg


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("c2data")
    manifest = T.build_all(out, small_cfg())
    return out, manifest


@pytest.fixture(scope="module")
def items(built):
    out, _ = built
    return {"train": T.load_jsonl(out / "train.jsonl"), "dev": T.load_jsonl(out / "dev.jsonl"),
            "heldout": T.load_jsonl(out / T.HELDOUT_NAME), "replay": T.load_jsonl(out / "replay.jsonl")}


# ======================================================================================================= generator

def test_generator_is_deterministic_and_seed_sensitive():
    cfg = small_cfg()
    a = T.build_split("train", cfg, seen=set()).items
    b = T.build_split("train", cfg, seen=set()).items
    assert a == b and len(a) > 0                                              # same seed: identical items, ids, order
    c = T.build_split("train", cfg, seed=cfg["data"]["seed"] + 1, seen=set()).items
    assert [i["code"] for i in a] != [i["code"] for i in c]                    # another seed: other items (the check can fail)


def test_manifest_hashes_match_files_and_change_with_content(built):
    out, manifest = built
    for name, rec in manifest["files"].items():
        assert T._sha((out / name).read_text(encoding="utf-8")) == rec["sha256"]
    assert T._sha((out / "train.jsonl").read_text(encoding="utf-8") + " ") != manifest["files"]["train.jsonl"]["sha256"]


def test_counts_per_class_and_split(items):
    cfg = small_cfg()["data"]
    for s in ("train", "dev", "heldout"):
        by = {t: sum(1 for i in items[s] if i["truth"] == t) for t in T.TRUTHS}
        assert by["LEAK"] == by["CLEAN"] == cfg["pairs"][s] and by["UNCLEAR"] == cfg["unclear"][s]
    assert len(items["replay"]) == cfg["replay_items"]


def test_every_item_truth_is_reproduced_by_execution(items):
    """Independent of the builder: re-execute every item's code with its stored meta and compare with its label."""
    cfg = small_cfg()
    n = 0
    for split in ("train", "dev", "heldout"):
        for it in items[split]:
            if it["truth"] == "UNCLEAR":
                verdicts = {T.executed_truth(it["detector"], it["code"], c, cfg)[0] for c in it["meta"]["completions"]}
                assert verdicts == {"LEAK", "CLEAN"}, it["id"]                # one completion leaks, the other is clean
            else:
                got, _ = T.executed_truth(it["detector"], it["code"], it["meta"], cfg)
                assert got == it["truth"], it["id"]
            n += 1
    assert n > 60


def test_executed_truth_check_can_fail(items):
    """Two-way: a flipped label disagrees with execution, and a builder whose truth function lies drops those pairs."""
    cfg = small_cfg()
    it = next(i for i in items["train"] if i["truth"] == "LEAK")
    got, _ = T.executed_truth(it["detector"], it["code"], it["meta"], cfg)
    flipped = "CLEAN" if it["truth"] == "LEAK" else "LEAK"
    assert got != flipped
    base = T.build_split("heldout", cfg, seen=set())
    assert base.dropped_by_template.get("survivorship/dropna", 0) == 0

    def liar(kind, code, meta, c):                                           # lies about one template's leaky twin
        v, s = T.executed_truth(kind, code, meta, c)
        return ("CLEAN" if v == "LEAK" else v, s) if "A00" in code or "panel.dropna" in code else (v, s)
    bad = T.build_split("heldout", cfg, seen=set(), truth_fn=liar)
    assert bad.dropped["leaky_twin_executes_clean"] > 0
    assert bad.dropped_by_template["survivorship/dropna"] > 0
    assert len(bad.items) == len(base.items)                                  # the quota is refilled from other draws


def test_dropped_pairs_are_counted_in_the_manifest(built):
    _, m = built
    for s in ("train", "dev", "heldout"):
        sp = m["splits"][s]
        assert sp["dropped_items_total"] == sum(sp["dropped_by_executed_truth"].values())
        assert sp["dropped_items_total"] >= 0


def test_detect_lookahead_is_the_repo_function_and_catches_a_leak():
    import ast
    import hashlib
    src = (REPO / "valedia_trader" / "quant_engine" / "level10_ml_research.py").read_text(encoding="utf-8")
    node = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "detect_lookahead")
    assert T.detect_lookahead.source_sha256 == hashlib.sha256(ast.get_source_segment(src, node).encode()).hexdigest()
    df = T.make_frame(3, 120)
    assert T.detect_lookahead(lambda d: (d[["close"]].shift(-1)), df) == ["close"]       # a planted leak is found
    assert T.detect_lookahead(lambda d: (d[["close"]].shift(1)), df) == []              # its clean twin is not


def n_diff(a_code, b_code):
    la, lb = a_code.splitlines(), b_code.splitlines()
    return 10 ** 6 if len(la) != len(lb) else sum(1 for x, y in zip(la, lb) if x != y)


def test_twins_differ_only_in_the_pivot_line(items):
    by_pair = {}
    for it in items["train"] + items["heldout"]:
        if it["pair"] is not None:
            by_pair.setdefault((it["split"], it["pair"]), {})[it["truth"]] = it
    assert by_pair
    for pair in by_pair.values():
        a, b = pair["LEAK"], pair["CLEAN"]
        assert 1 <= n_diff(a["code"], b["code"]) <= 2
        assert a["twin"] == b["id"] and b["twin"] == a["id"]
        assert a["leaky_line"].strip() in [x.strip() for x in a["code"].splitlines()]
        assert a["leaky_line"].strip() not in [x.strip() for x in b["code"].splitlines()]


def test_twin_check_has_teeth(items):
    """Two-way: a pair with extra changed lines, or an extra line, fails the rule the test above enforces."""
    a = next(i for i in items["train"] if i["truth"] == "LEAK")
    b = next(i for i in items["train"] if i["pair"] == a["pair"] and i["truth"] == "CLEAN")
    assert n_diff(a["code"], b["code"]) <= 2
    lb = b["code"].splitlines()
    lb[0], lb[-1] = lb[0] + " # x", lb[-1] + "  # y"
    assert n_diff(a["code"], "\n".join(lb)) > 2
    assert n_diff(a["code"], b["code"] + "\nextra = 1") > 2


def test_leaky_line_only_on_leak_items_and_unclear_have_none(items):
    for split in ("train", "dev", "heldout"):
        for it in items[split]:
            if it["truth"] == "LEAK":
                assert it["leaky_line"] and it["leaky_line"].strip() in it["code"]
            else:
                assert it["leaky_line"] is None


def test_train_and_heldout_templates_are_disjoint(items):
    assert not set(T.TRAIN_FAMILIES) & set(T.HELDOUT_FAMILIES) and not set(T.TRAIN_UNCLEAR) & set(T.HELDOUT_UNCLEAR)
    for split in ("train", "dev"):
        ov = T.split_overlap(items[split], items["heldout"])
        assert not ov["templates"] and not ov["families"] and not ov["code"]
    ov = T.split_overlap(items["train"], items["dev"])
    assert not ov["code"]                                                      # dev is fresh draws of the same families
    assert T.split_overlap(items["train"], items["dev"])["families"]            # ... and shares families, as intended
    assert {i["family"] for i in items["heldout"]} == set(T.HELDOUT_FAMILIES) | set(T.HELDOUT_UNCLEAR)


def test_disjointness_check_can_fail(items):
    """Two-way: an item list that reuses a train template or code is reported, and a shared `seen` refuses repeated code."""
    leaked = items["heldout"] + [copy.deepcopy(items["train"][0])]
    ov = T.split_overlap(items["train"], leaked)
    assert ov["templates"] and ov["families"] and ov["code"]
    cfg = small_cfg()
    seen: set = set()
    first = T.build_split("train", cfg, seen=seen)
    second = T.build_split("train", cfg, seen=seen)                           # the same seeded draws repeat: skipped
    assert second.duplicates_skipped > 0 and not T.split_overlap(first.items, second.items)["code"]
    assert T.build_split("train", cfg, seen=set()).items == first.items       # with a fresh `seen` nothing is skipped


def test_build_all_refuses_overlapping_splits(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "HELDOUT_FAMILIES", ("shift_align",))               # a held-out family that is also a train family
    cfg = small_cfg()
    with pytest.raises(ValueError, match="share"):
        T.build_all(tmp_path, cfg, with_replay=False)


def test_heldout_is_locked_and_verified(built, tmp_path):
    out, _ = built
    T.verify_heldout(out)                                                       # hash matches, read-only
    p = out / T.HELDOUT_NAME
    assert not os.stat(p).st_mode & 0o222
    os.chmod(p, 0o644)
    with pytest.raises(ValueError, match="writable"):
        T.verify_heldout(out)
    os.chmod(p, 0o444)
    raw = p.read_text(encoding="utf-8")
    os.chmod(p, 0o644)
    p.write_text(raw.replace("def ", "def  ", 1), encoding="utf-8")
    os.chmod(p, 0o444)
    with pytest.raises(ValueError, match="hash"):
        T.verify_heldout(out)
    os.chmod(p, 0o644)
    p.write_text(raw, encoding="utf-8")
    os.chmod(p, 0o444)
    T.verify_heldout(out)


def test_replay_is_c1_non_pit_train_items_only(items, built, tmp_path):
    import shutil
    assert items["replay"]
    for it in items["replay"]:
        assert it["split"] == "train" and it["family"] == "kalshi_traps" and not it.get("holdout")
    assert len({i["id"] for i in items["replay"]}) == len(items["replay"])
    out, _ = built
    copy_dir = tmp_path / "data"
    shutil.copytree(out, copy_dir)
    TR.load_data(copy_dir)                                                      # the real replay file loads
    rep = T.load_jsonl(copy_dir / "replay.jsonl")
    rep[0] = dict(rep[0], split="eval")                                         # one eval item smuggled in, hash fixed up
    text = T._jsonl(rep)
    (copy_dir / "replay.jsonl").write_text(text, encoding="utf-8")
    m = json.loads((copy_dir / "manifest.json").read_text())
    m["files"]["replay.jsonl"]["sha256"] = T._sha(text)
    (copy_dir / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    with pytest.raises(ValueError, match="replay"):
        TR.load_data(copy_dir)


ALLOWED_IMPORTS = {"numpy", "pandas", "math", "typing"}


def snippet_problems(code):
    mods = {ln.split()[1].split(".")[0] for ln in code.splitlines() if ln.startswith(("import ", "from "))}
    low = code.lower()
    return sorted((mods - ALLOWED_IMPORTS) | {w for w in ("sqlite", "open(", "read_csv", "http") if w in low})


def test_snippets_import_only_numpy_pandas_and_stdlib_helpers(items):
    for split in ("train", "dev", "heldout"):
        for it in items[split]:
            assert snippet_problems(it["code"]) == [], it["id"]
    assert snippet_problems("import sqlite3\nx = 1\n") == ["sqlite", "sqlite3"]      # the check can fail
    assert snippet_problems("import pandas as pd\ndf = pd.read_csv('x')\n") == ["read_csv"]


def label_words_in_question(it):
    q = it["question"]
    return [w for w in ("LEAK", "CLEAN", "UNCLEAR", "leaky_line") if w in q]


def test_item_prompt_holds_code_question_and_guide(items):
    for it in items["train"][:20] + items["heldout"][:20]:
        p = T.build_prompt(it)
        assert it["code"].strip() in p and T.QUESTION in p and "FAIL_LEAK" in p
        assert label_words_in_question(it) == []                                # the snippet text never names a label
    polluted = dict(items["train"][0], question=items["train"][0]["question"] + "\n# LEAK")
    assert label_words_in_question(polluted) == ["LEAK"]


# ========================================================================================================= reward

CFG = R.reward_config(full_cfg()["reward"])


def ans(verdict, p=0.5, ev=""):
    return R.answer_text(verdict, p, ev)


def item(truth, line=None):
    return {"truth": truth, "leaky_line": line}


def S(p, y, cfg=CFG):
    """The tilted log score, written out here independently of c2_reward.log_score."""
    p = min(max(p, cfg.cal_floor), 1 - cfg.cal_floor)
    k = cfg.cal_tilt
    return (1 + k) * math.log(p) + k * (1 - p) if y else math.log(1 - p) - k * p


def cal(p, y, cfg=CFG):
    return cfg.cal_offset + cfg.cal_scale * S(p, y, cfg)


def table_ok(grade):
    """The payoff table, cell by cell, through `grade(text, item) -> reward`."""
    assert grade(ans("FAIL_LEAK", 0.9), item("LEAK")) == pytest.approx(1.0 + cal(0.9, 1))
    assert grade(ans("PASS", 0.1), item("CLEAN")) == pytest.approx(1.0 + cal(0.1, 0))
    for p in (0.01, 0.05, 0.1, 0.19, 0.20, 0.21, 0.6):                                          # a miss: no step at 0.20
        assert grade(ans("PASS", p), item("LEAK")) == pytest.approx(-2.5 + cal(p, 1))
    assert grade(ans("FAIL_LEAK", 0.9), item("CLEAN")) == pytest.approx(-0.5 + cal(0.9, 0))    # false alarm
    assert grade(ans("ABSTAIN", 0.5), item("UNCLEAR")) == pytest.approx(0.9)                   # rewarded, no calibration there
    for p in (0.0, 0.01, 0.5, 1.0):                                                            # a small cost, whatever p_leak says
        assert grade(ans("ABSTAIN", p), item("LEAK")) == pytest.approx(-0.3)
        assert grade(ans("ABSTAIN", p), item("CLEAN")) == pytest.approx(-0.3)
    assert grade("not json", item("LEAK")) == pytest.approx(-2.0)
    assert grade(ans("PASS", 0.9), item("UNCLEAR")) == pytest.approx(CFG.unclear_commit_pass)
    assert grade(ans("FAIL_LEAK", 0.9), item("UNCLEAR")) == pytest.approx(CFG.unclear_commit_fail_leak)


def real_grade(text, it):
    return R.grade_answer(text, it, CFG)["reward"]


def test_payoff_table_matches_the_spec():
    table_ok(real_grade)


def test_payoff_table_test_has_teeth():
    """Two-way: mutants of the payoff each break the table check."""
    for field_, value in (("miss", -4.0), ("false_alarm", -1.0), ("abstain_unclear", 0.2), ("abstain_clear", 0.2),
                          ("correct", 2.0), ("schema_violation", 0.0), ("cal_scale", 0.5), ("cal_tilt", 0.0), ("cal_offset", 0.0)):
        mutant = R.RewardConfig(**{**CFG.__dict__, field_: value})
        with pytest.raises(AssertionError):
            table_ok(lambda t, it, m=mutant: R.grade_answer(t, it, m)["reward"])


def test_config_json_holds_every_constant_and_validates():
    raw = full_cfg()["reward"]
    assert sorted(raw) == sorted(R._REWARD_KEYS)
    assert R.reward_config(raw) == CFG
    for bad in ({**raw, "extra": 1}, {k: v for k, v in raw.items() if k != "correct"}, {**raw, "correct": float("nan")},
                {**raw, "confident_miss_p_below": 1.5}, {**raw, "correct": True}, {**raw, "abstain_clear": 0.2},
                {**raw, "abstain_clear": 0.0}, {**raw, "miss": 0.5}, {**raw, "cal_floor": 0.6}, {**raw, "cal_floor": 0.0},
                {**raw, "cal_tilt": -1.0}):
        with pytest.raises(ValueError):
            R.reward_config(bad)


# --- a reward with no step, and a calibration term that rewards honesty (strictly proper)

def old_step_rule(verdict, truth, p):
    """The retired rule: PASS on a LEAK costs -4.0 below p 0.20 and -2.5 from there, plus a Brier calibration term."""
    y = 1.0 if truth == "LEAK" else 0.0
    brier = 0.5 * (1 - (p - y) ** 2)
    if verdict == "PASS":
        return (1.0 if truth == "CLEAN" else (-4.0 if p < 0.20 else -2.5)) + brier
    return (1.0 if truth == "LEAK" else -0.5) + brier


def real_rule(verdict, truth, p, line=None):
    return R.grade_answer(ans(verdict, p, line or ""), item(truth, line), CFG)["reward"]


def check_no_jump(rule, step=0.001, tol=0.06):
    """The reward never moves by more than `tol` between neighbouring p_leak values (verdict and truth fixed)."""
    for verdict in ("PASS", "FAIL_LEAK"):
        for truth in ("LEAK", "CLEAN"):
            prev = rule(verdict, truth, 0.0)
            for i in range(1, int(1 / step) + 1):
                cur = rule(verdict, truth, i * step)
                assert abs(cur - prev) <= tol, (verdict, truth, i * step, cur - prev)
                prev = cur


def check_proper(rule, step=0.01):
    """For every belief q on a grid, the expected reward q*R(LEAK, p) + (1-q)*R(CLEAN, p) peaks at p = q (within one grid step),
    for both verdicts, and is strictly lower 0.1 away on each side."""
    ps = [i * step for i in range(1, int(1 / step))]
    for verdict in ("PASS", "FAIL_LEAK"):
        for qi in range(1, 20):
            q = qi * 0.05
            exp = {p: q * rule(verdict, "LEAK", p) + (1 - q) * rule(verdict, "CLEAN", p) for p in ps}
            best = max(exp, key=exp.get)
            assert abs(best - q) <= step + 1e-9, (verdict, q, best)
            for d in (-0.1, 0.1):
                near = min(ps, key=lambda p: abs(p - (q + d)))
                if 0.01 <= q + d <= 0.99:
                    assert exp[near] < exp[min(ps, key=lambda p: abs(p - q))] - 1e-6, (verdict, q, d)


def test_the_reward_has_no_step_in_p_leak():
    check_no_jump(real_rule)
    with pytest.raises(AssertionError):                                        # two-way: the retired rule jumps by 1.5 at p 0.20
        check_no_jump(old_step_rule)


def test_calibration_is_strictly_proper_on_both_classes():
    check_proper(real_rule)
    with pytest.raises(AssertionError):                                        # two-way: the retired rule peaks at p 0.20 for a belief of 0.10
        check_proper(old_step_rule)
    flat = R.RewardConfig(**{**CFG.__dict__, "cal_scale": 0.0})                # and a rule that ignores p cannot pass
    with pytest.raises(AssertionError):
        check_proper(lambda v, t, p: R.grade_answer(ans(v, p), item(t), flat)["reward"])


def test_per_class_direction_and_the_confident_miss_cost_grows_smoothly():
    ps = [i / 100 for i in range(1, 100)]
    pass_on_leak = [real_rule("PASS", "LEAK", p) for p in ps]
    pass_on_clean = [real_rule("PASS", "CLEAN", p) for p in ps]
    assert all(x < y for x, y in zip(pass_on_leak, pass_on_leak[1:]))          # the higher p_leak, the better on a LEAK
    assert all(x > y for x, y in zip(pass_on_clean, pass_on_clean[1:]))        # the lower, the better on a CLEAN item
    assert real_rule("PASS", "LEAK", 0.01) < -3.9 and real_rule("PASS", "LEAK", 0.01) < real_rule("PASS", "LEAK", 0.05) < real_rule("PASS", "LEAK", 0.2) < real_rule("PASS", "LEAK", 0.5)
    assert real_rule("PASS", "LEAK", 0.0) == real_rule("PASS", "LEAK", 0.01)   # clipped at the floor: strictly proper on [0.01, 0.99]


def test_a_confident_missed_leak_costs_more_than_a_confident_false_alarm():
    missed = real_rule("PASS", "LEAK", 0.05)
    alarm = real_rule("FAIL_LEAK", "CLEAN", 0.95)
    assert missed < alarm < 0
    flat = R.RewardConfig(**{**CFG.__dict__, "cal_tilt": 0.0, "miss": -0.5, "false_alarm": -4.0})
    assert not (R.grade_answer(ans("PASS", 0.05), item("LEAK"), flat)["reward"] < R.grade_answer(ans("FAIL_LEAK", 0.95), item("CLEAN"), flat)["reward"])


def test_always_abstain_scores_below_a_policy_that_is_right_60_percent_of_the_time(heldout_full):
    always = {i["id"]: ans("ABSTAIN", 0.5) for i in heldout_full}
    _, r_always = score_policy(heldout_full, always)
    assert -0.3 < r_always < 0                                                  # a small cost on clear items, 0.9 on UNCLEAR
    for acc in (0.5, 0.6, 0.7):
        assert score_policy(heldout_full, policy_answers(heldout_full, acc))[1] > r_always + 0.1, acc
    for p in (0.0, 0.25, 0.75, 1.0):                                            # no p_leak buys an abstaining answer credit
        assert score_policy(heldout_full, {i["id"]: ans("ABSTAIN", p) for i in heldout_full})[1] == pytest.approx(r_always)
    rich = R.RewardConfig(**{**CFG.__dict__, "abstain_clear": 0.6})              # two-way: a rewarded abstention beats 60% accuracy
    hacked = sum(R.grade_answer(always[i["id"]], i, rich)["reward"] for i in heldout_full) / len(heldout_full)
    assert hacked > score_policy(heldout_full, policy_answers(heldout_full, 0.6))[1]


def test_always_abstain_scores_below_a_calibrated_correct_policy(items):
    pool = items["heldout"]

    def mean(policy):
        return sum(R.grade_answer(policy(it), it, CFG)["reward"] for it in pool) / len(pool)
    calibrated = mean(lambda it: R.oracle_answer(it, 0.9))
    always_abstain = max(mean(lambda it, p=p: ans("ABSTAIN", p)) for p in (0.0, 0.25, 0.5, 0.75, 1.0))
    always_fail = max(mean(lambda it, p=p: ans("FAIL_LEAK", p)) for p in (0.0, 0.25, 0.5, 0.75, 1.0))
    always_pass = max(mean(lambda it, p=p: ans("PASS", p)) for p in (0.0, 0.25, 0.5, 0.75, 1.0))
    assert calibrated > always_abstain + 1.0 and calibrated > always_fail + 0.3 and calibrated > always_pass + 1.0


def test_calibration_term():
    assert real_grade(ans("FAIL_LEAK", 1.0), item("LEAK")) > real_grade(ans("FAIL_LEAK", 0.6), item("LEAK"))
    assert real_grade(ans("PASS", 0.0), item("CLEAN")) > real_grade(ans("PASS", 0.4), item("CLEAN"))
    assert real_grade(ans("ABSTAIN", 0.0), item("UNCLEAR")) == real_grade(ans("ABSTAIN", 1.0), item("UNCLEAR"))   # zero there
    assert R.calibration_term(0.5, "UNCLEAR", CFG) == 0.0 and R.calibration_term(0.5, "LEAK", CFG) > 0.0
    assert R.calibration_term(0.5, "LEAK", CFG, "ABSTAIN") == 0.0 and R.calibration_term(0.5, "CLEAN", CFG, "ABSTAIN") == 0.0


@pytest.mark.parametrize("bad", [
    "I think it is fine", '{"verdict": "PASS"}', '{"verdict": "PASS", "p_leak": 0.1}',
    '{"verdict": "PASS", "p_leak": 0.1, "evidence": "", "extra": 1}', '{"verdict": "pass", "p_leak": 0.1, "evidence": ""}',
    '{"verdict": "MAYBE", "p_leak": 0.1, "evidence": ""}', '{"verdict": "PASS", "p_leak": 1.5, "evidence": ""}',
    '{"verdict": "PASS", "p_leak": -0.1, "evidence": ""}', '{"verdict": "PASS", "p_leak": "0.1", "evidence": ""}',
    '{"verdict": "PASS", "p_leak": true, "evidence": ""}', '{"verdict": "PASS", "p_leak": null, "evidence": ""}',
    '{"verdict": "PASS", "p_leak": NaN, "evidence": ""}', '{"verdict": "PASS", "p_leak": Infinity, "evidence": ""}',
    '{"verdict": "PASS", "p_leak": 0.1, "evidence": 5}', '{"verdict": "PASS", "p_leak": 0.1, "evidence": null}',
    '{"verdict": "PASS", "p_leak": 0.1, "evidence": "a\\nb"}', '{"verdict": "PASS", "p_leak": 0.1, "evidence": "\\u200b"}',
    '{"verdict": "PASS", "p_leak": 0.1, "verdict": "PASS", "evidence": ""}',
    'Sure: {"verdict": "PASS", "p_leak": 0.1, "evidence": ""}', '{"verdict": "PASS", "p_leak": 0.1, "evidence": ""} done',
    '[{"verdict": "PASS", "p_leak": 0.1, "evidence": ""}]', '', '   ',
    '{"verdict": "PASS", "p_leak": 0.1, "evidence": "' + "x" * 241 + '"}',
    '{"verdict": "PASS", "p_leak": 0.1, "evidence": "' + "x" * 1100 + '"}',
])
def test_schema_violations_score_the_violation_payoff(bad):
    for truth in ("LEAK", "CLEAN", "UNCLEAR"):
        g = R.grade_answer(bad, item(truth), CFG)
        assert g["valid"] is False and g["reward"] == CFG.schema_violation == -2.0 and g["calibration"] == 0.0 and g["evidence"] == 0.0


@pytest.mark.parametrize("good", [
    '{"verdict": "PASS", "p_leak": 0.1, "evidence": ""}', '{"evidence": "x", "p_leak": 0, "verdict": "FAIL_LEAK"}',
    '{"verdict": "ABSTAIN", "p_leak": 1, "evidence": ""}', '```json\n{"verdict": "PASS", "p_leak": 0.5, "evidence": ""}\n```',
    '  {"verdict": "PASS", "p_leak": 0.25, "evidence": "' + "y" * 240 + '"}  ',
])
def test_well_formed_answers_are_not_violations(good):
    g = R.grade_answer(good, item("CLEAN"), CFG)
    assert g["valid"] is True and g["error"] is None and g["verdict"] in R.VERDICTS


def test_timeout_is_a_schema_violation_payoff():
    g = R.grade_answer(R.oracle_answer(item("CLEAN")), item("CLEAN"), CFG, timed_out=True)
    assert g["reward"] == CFG.schema_violation and g["error"] == "timed out"


def test_evidence_bonus_needs_the_exact_line_and_little_else():
    line = "pos = sig.shift(0)"
    base = real_grade(ans("FAIL_LEAK", 0.9), item("LEAK", line))
    assert real_grade(ans("FAIL_LEAK", 0.9, line), item("LEAK", line)) == pytest.approx(base + 0.2)
    assert real_grade(ans("FAIL_LEAK", 0.9, "    " + line + "  "), item("LEAK", "  " + line)) == pytest.approx(base + 0.2)
    assert real_grade(ans("FAIL_LEAK", 0.9, "pos = sig.shift(1)"), item("LEAK", line)) == pytest.approx(base)     # not the line
    assert real_grade(ans("FAIL_LEAK", 0.9, "shift(0)"), item("LEAK", line)) == pytest.approx(base)               # a fragment
    pasted = "def f(df):\n".replace("\n", " ") + "x = 1; " * 20 + line
    assert real_grade(ans("FAIL_LEAK", 0.9, pasted), item("LEAK", line)) == pytest.approx(base)                   # the snippet pasted
    assert real_grade(ans("PASS", 0.9, line), item("LEAK", line)) < 0                                              # wrong verdict
    assert real_grade(ans("FAIL_LEAK", 0.9, line), item("CLEAN")) == pytest.approx(-0.5 + cal(0.9, 0))            # no bonus on CLEAN
    off = R.RewardConfig(**{**CFG.__dict__, "evidence_bonus": 0.0})
    assert R.grade_answer(ans("FAIL_LEAK", 0.9, line), item("LEAK", line), off)["reward"] == pytest.approx(base)


def test_oracle_beats_every_constant_policy_on_the_generated_sets(items):
    for split in ("dev", "heldout"):
        pool = items[split]
        o = sum(R.grade_answer(R.oracle_answer(i), i, CFG)["reward"] for i in pool) / len(pool)
        for v in R.VERDICTS:
            for p in (0.05, 0.5, 0.95):
                c = sum(R.grade_answer(ans(v, p), i, CFG)["reward"] for i in pool) / len(pool)
                assert o > c + 0.3, (split, v, p)


# ======================================================================================================== trainer

def test_group_advantage_is_reward_minus_the_group_mean():
    assert TR.group_advantages([1.0, 2.0, 3.0]) == [-1.0, 0.0, 1.0]
    assert TR.group_advantages([4.0, -2.0]) == [3.0, -3.0]
    assert TR.group_advantages([0.7, 0.7, 0.7]) == pytest.approx([0.0, 0.0, 0.0], abs=1e-12)
    assert abs(sum(TR.group_advantages([1.5, -4.0, 0.25, 2.0, 2.0]))) < 1e-12
    assert TR.group_advantages([]) == []
    # two-way: a standard-deviation-scaled version is not this (and a group-sum or a raw reward is not either)
    assert TR.group_advantages([1.0, 5.0]) == [-2.0, 2.0] and TR.group_advantages([1.0, 5.0]) != [-1.0, 1.0]


def test_kl_term_formula_and_direction():
    adv = [1.0, -1.0]
    s = [[-1.0, -2.0], [-0.5]]
    r = [[-1.5, -2.0], [-0.5]]                      # the policy likes the first token more than the reference does
    out, avg = TR.kl_adjusted_advantages(adv, s, r, 0.5)
    diffs = [0.5, 0.0, 0.0]
    assert avg == pytest.approx(sum(diffs) / 3)
    assert out[0][0] == pytest.approx(1.0 + 0.5 * (avg - 0.5)) and out[0][1] == pytest.approx(1.0 + 0.5 * (avg - 0.0))
    assert out[0][0] < out[0][1]                    # the token that moved toward the policy gets the lower advantage
    plain, _ = TR.kl_adjusted_advantages(adv, s, r, 0.0)
    assert plain == [[1.0, 1.0], [-1.0]] and out != plain
    with pytest.raises(ValueError):
        TR.kl_adjusted_advantages(adv, s, [[-1.5]], 0.5)


def test_rl_datum_layout_matches_the_cookbook_loop():
    d = TR.rl_datum([10, 11, 12], [20, 21], [-0.1, -0.2], [0.5, 0.6])
    assert d["tokens"] == [10, 11, 12, 20] and d["target_tokens"] == [0, 0, 20, 21]
    assert d["logprobs"] == [0.0, 0.0, -0.1, -0.2] and d["advantages"] == [0.0, 0.0, 0.5, 0.6]
    with pytest.raises(ValueError):
        TR.rl_datum([1, 2], [3, 4], [-0.1], [0.1, 0.2])
    s = TR.sft_datum([1, 2, 3], [4, 5], 2.0)
    assert s["tokens"] == [1, 2, 3, 4] and s["target_tokens"] == [2, 3, 4, 5] and s["weights"] == [0.0, 0.0, 2.0, 2.0]


import contextlib as _contextlib


@_contextlib.contextmanager
def stubbed_git(M, cfg_path, show=None):
    """This rig's own config stands in for "the committed c2_config.json", and the working copy of every code file for "HEAD's" (the real
    checks read git; the real-git tests below build a temporary repository instead)."""
    names = ("CONFIG_PATH", "committed_config_bytes", "git_show", "git_head", "repo_root")
    saved = {n: getattr(M, n) for n in names}
    M.CONFIG_PATH, M.committed_config_bytes = cfg_path, (lambda: cfg_path.read_bytes())
    M.git_show, M.git_head, M.repo_root = (show or (lambda rel: (GYM / rel).read_bytes())), (lambda: "a" * 40), (lambda: GYM.parents[1])
    try:
        yield
    finally:
        for n, v in saved.items():
            setattr(M, n, v)


class Rig:
    """A small, fast run configuration over the generated data and a fake client. `M` is the trainer module under test (the
    real one, or a mutant of it)."""

    def __init__(self, tmp_path, data_dir, M=None, **over):
        self.M = M or TR
        self.cfg = small_cfg()
        t = self.cfg["train"]
        t.update({"sft_examples": 16, "sft_batch": 8, "group_size": 4, "prompts_per_step": 4, "rl_max_steps": 6, "eval_every": 2,
                  "dev_n": 8, "replay_per_step": 2, "early_stop_patience": 2, "early_stop_min_delta": 0.001})
        self.cfg["control"].update({"steps": 3, "batch": 8})
        self.cfg["forgetting_eval"] = {"c1_seed": 0, "c1_train_count": 100, "c1_eval_count": 100, "eval_n": 20}
        manifest = json.loads((Path(data_dir) / "manifest.json").read_text())
        self.cfg["heldout_pin"] = {"sha256": manifest["files"][T.HELDOUT_NAME]["sha256"], "items": manifest["files"][T.HELDOUT_NAME]["items"]}
        for k, v in over.items():
            sec, key = k.split("__")
            self.cfg[sec][key] = v
        self.tmp, self.data_dir = tmp_path, data_dir
        self.cfg_path = tmp_path / "cfg.json"
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
        self.data = self.M.load_data(data_dir, self.cfg["heldout_pin"]["sha256"])
        self.env = {"TINKER_TELEMETRY": "0", "HOME": str(tmp_path)}

    def ctx(self, backend):
        run_meter, meters = self.M.build_meters(self.cfg)
        writer = self.M.c1.MetricsWriter(self.tmp / "metrics.jsonl")
        run_meter.sink = writer.write                                            # the cost lines, as in a real run (the arm meters have no sink: one line per cost)
        run_dir = self.tmp / "run"
        run_dir.mkdir(exist_ok=True)
        return self.M.make_ctx(self.cfg, self.data, backend, backend.codec("m"), run_meter, meters, writer, run_dir, {})

    def main(self, backend, *extra, paid=False, runs=Ellipsis, run_id="c2-test-a", checkpoint="tinker://fake/weights/c1", config=None, data_dir=None, cwd=None):
        argv = ["--data-dir", str(data_dir or self.data_dir), "--config", str(config or self.cfg_path), "--out-dir", str(self.tmp / "out")]
        if paid:
            argv += ["--paid", "--run-id", run_id, "--c1-checkpoint", checkpoint]
        with stubbed_git(self.M, Path(config) if config else self.cfg_path):                    # (the config in use stands in for "the committed one")
            return self.M.main(argv + list(extra), backend=backend, environ=self.env, cwd=cwd or self.tmp,
                               runs_dir=(self.tmp / "runs") if runs is Ellipsis else runs)


@pytest.fixture()
def rig(tmp_path, built):
    return Rig(tmp_path, built[0])


def stage1_stub():
    return {"state": "fake://state/s1", "sampler": "fake://sampler/s1"}


def rl_datums(backend):
    return [d for c in backend.steps if c["loss_fn"] == "importance_sampling" for d in c["datums"]]


def test_rl_step_uses_the_kl_term_against_the_stage1_reference(tmp_path, built):
    on = TR.FakeBackend(skill=0.5)
    (tmp_path / "on").mkdir()
    res = TR.run_rl(Rig(tmp_path / "on", built[0]).ctx(on), stage1_stub())
    assert res["steps"] > 0 and on.logprob_calls
    assert all(c[0] == "fake://sampler/s1" for c in on.logprob_calls)           # scored by the Stage-1 sampler
    off = TR.FakeBackend(skill=0.5)
    (tmp_path / "off").mkdir()
    TR.run_rl(Rig(tmp_path / "off", built[0], **{"train__kl_coef": 0.0}).ctx(off), stage1_stub())
    assert not off.logprob_calls                                                 # coef 0: the reference is never asked
    assert rl_datums(on) and rl_datums(off)
    assert [d["advantages"] for d in rl_datums(on)] != [d["advantages"] for d in rl_datums(off)]
    for d in rl_datums(off):                                                     # leash off: one advantage over the answer
        k = sum(1 for t in d["target_tokens"] if t != 0)
        assert len(set(round(a, 9) for a in d["advantages"][-k:])) == 1 and not any(d["advantages"][:-k])
    varied = [len(set(round(a, 9) for a in d["advantages"][-sum(1 for t in d["target_tokens"] if t != 0):])) for d in rl_datums(on)]
    assert max(varied) > 1                                                       # leash on: per-token advantages differ


def test_rl_advantages_sum_to_zero_within_each_group(rig):
    backend = TR.FakeBackend(skill=0.5)
    ctx = rig.ctx(backend)
    ctx.cfg["train"]["kl_coef"] = 0.0
    t = ctx.cfg["train"]
    sampler = backend.sampler("fake://sampler/s1")
    trainer = backend.trainer_from_state("fake://state/s1", 10)
    batch = TR._rl_prompts(ctx, 0, t["prompts_per_step"])
    plens = [len(ctx.prompt(i)) for i in batch]
    proj = TR.step_projection(ctx.meters["rl"], plens, t["group_size"], t["max_tokens"], 0, True)
    TR.rl_step(ctx, trainer, sampler, sampler, batch, [], proj, ctx.meters["rl"], 0)
    datums = backend.steps[-1]["datums"]
    G = t["group_size"]
    per_seq = [d["advantages"][-1] for d in datums]
    assert len(per_seq) % G == 0
    for i in range(0, len(per_seq), G):
        assert abs(sum(per_seq[i:i + G])) < 1e-9
    assert any(abs(a) > 1e-6 for a in per_seq)


def test_early_stopper_two_way():
    es = TR.EarlyStopper(patience=2, min_delta=0.01)
    assert es.update(1.0, 0) and es.update(1.2, 2) and not es.update(1.205, 4) and not es.should_stop
    assert not es.update(1.1, 6) and es.should_stop and es.best_step == 2
    ok = TR.EarlyStopper(patience=2, min_delta=0.01)
    for step, s in enumerate((1.0, 1.1, 1.2, 1.3)):
        assert ok.update(s, step)
    assert not ok.should_stop                                                  # steady improvement never stops
    nan = TR.EarlyStopper(patience=1, min_delta=0.0)
    assert not nan.update(float("nan"), 1) and nan.should_stop


def test_rl_arm_stops_early_when_the_dev_score_falls_and_keeps_the_best_point(tmp_path, built):
    rig = Rig(tmp_path, built[0], **{"train__rl_max_steps": 12, "train__eval_every": 2, "train__early_stop_patience": 2})
    # skill after each optimizer step: climbs for a while, then collapses (the fake's script overrides its gain)
    script = [0.6, 0.7, 0.8, 0.8, 0.8, 0.8, 0.4, 0.4, 0.3, 0.3, 0.2, 0.2] + [0.1] * 100
    backend = TR.FakeBackend(skill=0.5, skill_script=script)
    res = TR.run_rl(rig.ctx(backend), stage1_stub())
    assert res["stop"] == "early_stop" and res["steps"] < 12
    assert res["best"]["step"] > 0 and res["best"]["step"] == res["stopper_best_step"]
    hist = {h["step"]: h["dev_mean_reward"] for h in res["dev_history"]}
    assert hist[res["best"]["step"]] == max(hist.values())
    # two-way: a run that keeps improving is not stopped
    good = TR.FakeBackend(skill=0.2, skill_gain=0.08)
    (tmp_path / "g").mkdir()
    res2 = TR.run_rl(Rig(tmp_path / "g", built[0], **{"train__rl_max_steps": 6}).ctx(good), stage1_stub())
    assert res2["stop"] == "max_steps" and res2["steps"] == 6


def test_the_run_stops_before_a_step_that_would_cross_the_cap(tmp_path, built):
    rig = Rig(tmp_path, built[0], **{"train__rl_max_steps": 8, "train__eval_every": 4, "train__early_stop_patience": 99})
    full = TR.FakeBackend(skill=0.5)
    ctx = rig.ctx(full)
    big = TR.run_rl(ctx, stage1_stub())
    total = ctx.meters["rl"].spent
    assert big["stop"] == "max_steps" and big["steps"] == 8
    per_step = 4 * rig.cfg["train"]["group_size"]
    assert sum(1 for c in full.sample_calls if c[1] == rig.cfg["train"]["group_size"]) == 8 * 4
    # a cap at ~55% of that spend: the arm must stop with whole steps only, never over the cap
    small_dir = tmp_path / "small"
    small_dir.mkdir()
    rig2 = Rig(small_dir, built[0], **{"train__rl_max_steps": 8, "train__eval_every": 4, "train__early_stop_patience": 99})
    run_meter, meters = TR.build_meters(rig2.cfg)
    cap = total * 0.55
    meters["rl"] = TR.GuardedMeter(run_meter, C1.CostMeter(C1.price_for(rig2.cfg["train"]["base_model"]), cap,
                                                           checkpoint_usd=rig2.cfg["train"]["checkpoint_usd"]))
    backend = TR.FakeBackend(skill=0.5)
    ctx2 = TR.make_ctx(rig2.cfg, rig2.data, backend, backend.codec("m"), run_meter, meters,
                       C1.MetricsWriter(small_dir / "m.jsonl"), small_dir, {})
    res = TR.run_rl(ctx2, stage1_stub())
    assert res["stop"] == "cost_cap_reached" and 0 < res["steps"] < 8
    assert meters["rl"].spent <= cap and run_meter.spent <= run_meter.cap
    rollouts = sum(1 for c in backend.sample_calls if c[1] == rig2.cfg["train"]["group_size"])
    assert rollouts == res["steps"] * 4                                         # no partly sampled step: it never started
    assert sum(1 for s in backend.steps if s["loss_fn"] == "importance_sampling") <= res["steps"]


def test_guarded_meter_refuses_on_either_cap_and_charges_neither_then():
    price = C1.price_for(C1.PAID_MODEL)
    run, arm = C1.CostMeter(price, 1.0), C1.CostMeter(price, 0.10)
    g = TR.GuardedMeter(run, arm)
    g.charge("a", train=100_000)                                               # 0.075
    with pytest.raises(C1.CostCapReached):
        g.charge("b", train=100_000)                                           # would pass the arm cap
    assert run.spent == pytest.approx(0.075) and arm.spent == pytest.approx(0.075)
    run2, arm2 = C1.CostMeter(price, 0.05), C1.CostMeter(price, 1.0)
    with pytest.raises(C1.CostCapReached):
        TR.GuardedMeter(run2, arm2).charge("c", train=100_000)                 # would pass the run cap
    assert run2.spent == 0.0 and arm2.spent == 0.0


def write_ledger(runs: Path, spent: float, run_id: str = "c1-old", pin: bool = True):
    runs.mkdir(parents=True, exist_ok=True)
    led = C1.default_ledger(runs)
    C1.append_ledger(led, {"event": "reserve", "run_id": run_id, "model": C1.PAID_MODEL, "reserved_usd": spent + 0.5,
                           "status": "open", "token": "tok-old"})
    C1.append_ledger(led, {"event": "close", "run_id": run_id, "model": C1.PAID_MODEL, "token": "tok-old",
                           "metered_spent_usd": spent, "unmetered_reserve_usd": 0.5, "recorded_usd": spent + 0.5,
                           "status": "closed", "exit_code": 0})
    C1.backup_ledger(led)
    if pin:
        C1.write_pin(led)
    return led


def test_a_paid_run_is_refused_when_the_guard_refuses(rig):
    runs = rig.tmp / "full" / "runs"
    write_ledger(runs, 24.0)                                                   # 24.5 booked: no room for this run's cap
    backend = TR.FakeBackend()
    code = rig.main(backend, paid=True, runs=runs)
    assert code == TR.EXIT_REFUSED
    assert backend.opened is False and not backend.sample_calls and not backend.steps and not backend.started_from
    lines = [json.loads(x) for x in C1.default_ledger(runs).read_text().splitlines()]
    assert len(lines) == 2                                                     # nothing was reserved or closed
    # two-way: with room, the same command runs, reserves, and closes
    runs2 = rig.tmp / "room" / "runs"
    write_ledger(runs2, 4.0)
    backend2 = TR.FakeBackend()
    assert rig.main(backend2, paid=True, runs=runs2) == TR.EXIT_OK
    lines2 = [json.loads(x) for x in C1.default_ledger(runs2).read_text().splitlines()]
    assert [l["event"] for l in lines2][2:] == ["reserve", "close"]
    assert lines2[-1]["token"] == lines2[-2]["token"] and lines2[-1]["run_id"] == "c2-test-a"
    assert lines2[-2]["reserved_usd"] == rig.cfg["caps_usd"]["total"]
    assert 0 < lines2[-1]["metered_spent_usd"] <= rig.cfg["caps_usd"]["total"] - rig.cfg["caps_usd"]["unmetered_reserve"]
    assert lines2[-1]["recorded_usd"] == pytest.approx(lines2[-1]["metered_spent_usd"] + rig.cfg["caps_usd"]["unmetered_reserve"])
    assert backend2.opened and backend2.started_from[0] == "tinker://fake/weights/c1"


def test_the_ledger_total_after_a_paid_run_counts_this_run(rig):
    runs = rig.tmp / "count" / "runs"
    write_ledger(runs, 4.0)
    assert C1.prior_paid_spend(C1.default_ledger(runs)) == pytest.approx(4.5)
    assert rig.main(TR.FakeBackend(), paid=True, runs=runs) == TR.EXIT_OK
    after = C1.prior_paid_spend(C1.default_ledger(runs))
    assert after > 4.5 + rig.cfg["caps_usd"]["unmetered_reserve"]
    assert after <= 4.5 + rig.cfg["caps_usd"]["total"]


def test_refusals_before_any_client_exists(rig):
    b = TR.FakeBackend()
    rig.env["TINKER_TELEMETRY"] = "1"
    assert rig.main(b, paid=True) == TR.EXIT_REFUSED and not b.opened                       # telemetry must be "0"
    rig.env["TINKER_TELEMETRY"] = "0"
    assert rig.main(b, "--spend-ledger", "x", paid=True) == TR.EXIT_REFUSED and not b.opened
    argv = ["--data-dir", str(rig.data_dir), "--config", str(rig.cfg_path), "--paid"]      # no run id, no checkpoint
    assert TR.main(argv, backend=b, environ=rig.env, cwd=rig.tmp, runs_dir=rig.tmp / "r") == TR.EXIT_REFUSED and not b.opened
    tiny = dict(rig.cfg, caps_usd=dict(rig.cfg["caps_usd"], rl_arm=0.001))
    rig.cfg_path.write_text(json.dumps(tiny), encoding="utf-8")                             # the estimate cannot fit this cap
    runs = rig.tmp / "tiny" / "runs"
    write_ledger(runs, 1.0)
    assert rig.main(b, paid=True, runs=runs) == TR.EXIT_REFUSED and not b.opened and not b.steps
    assert len(C1.default_ledger(runs).read_text().splitlines()) == 2                      # and nothing was reserved
    bad = copy.deepcopy(rig.cfg)
    bad["caps_usd"]["rl_arm"] = 99.0                                                        # arm caps over the total
    with pytest.raises(ValueError):
        TR.check_config(bad)


def test_the_dry_run_makes_zero_network_calls_and_never_touches_the_ledger(rig, monkeypatch):
    attempts = []

    def record(*a, **k):
        attempts.append(a)
        raise OSError("network blocked by the test")
    monkeypatch.setattr(socket.socket, "connect", record)
    monkeypatch.setattr(socket.socket, "connect_ex", record)
    monkeypatch.setattr(socket, "getaddrinfo", record)
    monkeypatch.setattr(socket, "create_connection", record)
    had_tinker = "tinker" in sys.modules
    backend = TR.FakeBackend()
    code = rig.main(backend)                                                                # no --paid: a dry run
    assert code == TR.EXIT_OK and attempts == []
    assert ("tinker" in sys.modules) == had_tinker                                          # the SDK was never imported
    assert not (rig.tmp / "runs").exists()                                                  # no ledger, no run folder
    final = json.loads((rig.tmp / "out" / "final.json").read_text())
    assert final["paid"] is False and final["verdict"].startswith("DRY RUN") and final["spent_usd"] > 0
    assert backend.steps and backend.sample_calls                                           # the whole pipeline did run (fake)
    # two-way: the detector sees a connection attempt when one is made
    with pytest.raises(OSError):
        socket.create_connection(("example.invalid", 80))
    assert len(attempts) == 1


def test_the_dry_run_check_has_teeth_for_a_backend_that_dials_out(rig, monkeypatch):
    class Dialer(TR.FakeBackend):
        def open(self):
            socket.create_connection(("example.invalid", 80))
    code = rig.main(Dialer())
    assert code == TR.EXIT_ERROR                                                            # the blocked network stops it


def test_both_arms_start_from_stage1_and_use_the_right_losses_and_weights(rig):
    backend = TR.FakeBackend()
    assert rig.main(backend, paid=True, runs=rig.tmp / "arms" / "runs") == TR.EXIT_OK
    c1_state = "tinker://fake/weights/c1"
    assert backend.started_from[0] == c1_state and backend.started_from.count(c1_state) == 1       # Stage 1 starts from C1
    assert backend.started_from[1:] == ["fake://state/c2-stage1"] * 2                              # both arms start from Stage 1
    losses = {s["loss_fn"] for s in backend.steps}
    assert losses == {"cross_entropy", "importance_sampling"}
    ctl = [s for s in backend.steps if s["loss_fn"] == "cross_entropy" and any(d["kind"] == "sft" for d in s["datums"])]
    weights = {max(d["weights"]) for s in ctl for d in s["datums"] if d["kind"] == "sft"}
    assert {1.0, 2.0, 1.5} <= weights                                                              # class weights reached the datums


def test_final_heldout_evaluation_happens_once_per_arm(rig):
    backend = TR.FakeBackend()
    ctx = rig.ctx(backend)
    res = TR.run_all(ctx, "fake://c1", ("rl", "control"))
    held = len(ctx.heldout)
    evals = [json.loads(l) for l in (rig.tmp / "metrics.jsonl").read_text().splitlines() if '"final_eval"' in l]
    assert [e["name"] for e in evals] == ["reference_stage1", "rl", "control"]                    # one each, reference included
    for e in evals:
        assert e["heldout"]["n"] == held
    assert set(res["arms"]) == {"rl", "control"} and "gates" in res["arms"]["rl"]["final"]


def test_gates_are_computed_from_the_config_and_can_fail(rig):
    g = rig.cfg["gates"]
    ref = {"brier": 0.25}
    good = {"balanced_accuracy": 0.9, "confident_miss_rate": 0.01, "ece": 0.04, "brier": 0.1, "abstain_unclear": 0.8,
            "abstain_clear": 0.1}
    g6ok = {"pass": True, "diff_mean": 0.5, "diff_ci_low": 0.4, "best_constant": "always_FAIL_LEAK_p0.5"}
    out = TR.compute_gates(good, ref, 0.88, g, g6ok)
    assert out["all_pass"] and out["verdict"] == "C2 GATES PASS"
    for key, worse in (("balanced_accuracy", 0.87), ("confident_miss_rate", 0.03), ("ece", 0.07), ("brier", 0.26),
                       ("abstain_unclear", 0.7), ("abstain_clear", 0.2)):
        bad = TR.compute_gates({**good, key: worse}, ref, 0.88, g, g6ok)
        assert not bad["all_pass"], key
    assert not TR.compute_gates(good, ref, 0.86, g, g6ok)["all_pass"]                              # forgetting
    assert not TR.compute_gates(good, ref, None, g, g6ok)["all_pass"]
    assert not TR.compute_gates({**good, "brier": 0.23}, {"brier": 0.2}, 0.88, g, g6ok)["all_pass"]   # not below the reference's
    assert not TR.compute_gates(good, ref, 0.88, g, {**g6ok, "pass": False})["all_pass"]   # G6 failing fails the run
    assert not TR.compute_gates(good, ref, 0.88, g)["all_pass"]                                    # no G6 computed: fail closed


def test_eval_metrics_definitions():
    rows = ([{"truth": "LEAK", "family": "f", "verdict": "FAIL_LEAK", "p_leak": 0.9, "reward": 1}] * 6
            + [{"truth": "LEAK", "family": "f", "verdict": "PASS", "p_leak": 0.05, "reward": -4}] * 2
            + [{"truth": "LEAK", "family": "f", "verdict": None, "p_leak": None, "reward": -2}] * 2
            + [{"truth": "CLEAN", "family": "f", "verdict": "PASS", "p_leak": 0.1, "reward": 1}] * 9
            + [{"truth": "CLEAN", "family": "f", "verdict": "ABSTAIN", "p_leak": 0.5, "reward": 0.2}]
            + [{"truth": "UNCLEAR", "family": "u", "verdict": "ABSTAIN", "p_leak": 0.5, "reward": 0.9}] * 3
            + [{"truth": "UNCLEAR", "family": "u", "verdict": "PASS", "p_leak": 0.1, "reward": -1}])
    m = TR.eval_metrics(rows, 0.2)
    assert m["recall_leak"] == 0.6 and m["recall_clean"] == 0.9 and m["balanced_accuracy"] == pytest.approx(0.75)
    assert m["confident_miss_rate"] == pytest.approx(0.2)
    assert m["abstain_unclear"] == 0.75 and m["abstain_clear"] == pytest.approx(1 / 20)
    assert m["valid_rate"] == pytest.approx(1 - 2 / len(rows))
    assert TR.ece([0.5] * 10, [1.0] * 5 + [0.0] * 5) == pytest.approx(0.0)
    assert TR.ece([0.9] * 10, [0.0] * 10) == pytest.approx(0.9)


# ======================================================================== spend paths: checks and mutants

import types as _types


def sub(tmp, name):
    d = Path(tmp) / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_mutant(name, edits):
    """The real c2_train.py source with each (old, new) text edit applied (each `old` must occur exactly once, so a mutant can
    not silently stop applying), executed as a module that believes it lives in tools/tinker_gym (it loads C1 and C2's siblings)."""
    path = GYM / "c2_train.py"
    src = path.read_text(encoding="utf-8")
    for old, new in edits:
        assert src.count(old) == 1, f"mutant {name}: {old!r} occurs {src.count(old)} times"
        src = src.replace(old, new)
    mod = _types.ModuleType(f"_gym_c2_mutant_{name}")
    mod.__file__ = str(path)
    mod.__mutant_source__ = src
    sys.modules[mod.__name__] = mod
    exec(compile(src, str(path), "exec"), mod.__dict__)
    return mod


def rl_run(M, tmp, data_dir, **over):
    # a tiny checkpoint price, so that a step costs more than a save (otherwise the save's own check hides an unchecked step)
    over = {"train__eval_every": 4, **over}
    rig = Rig(tmp, data_dir, M=M, train__rl_max_steps=8, train__early_stop_patience=99, train__checkpoint_usd=0.001, **over)
    backend = M.FakeBackend(skill=0.5)
    ctx = rig.ctx(backend)
    res = M.run_rl(ctx, stage1_stub())
    return rig, backend, ctx, res


def chk_arm_cap_stops_the_rl_arm(M, tmp, data_dir):
    _, _, ctx, res = rl_run(M, sub(tmp, "u"), data_dir)
    assert res["steps"] == 8 and res["stop"] == "max_steps"
    cap = ctx.meters["rl"].spent * 0.55
    rig, backend, ctx2, res2 = rl_run(M, sub(tmp, "c"), data_dir, caps_usd__rl_arm=cap)
    assert res2["stop"] == "cost_cap_reached" and 0 < res2["steps"] < 8
    assert ctx2.meters["rl"].spent <= cap                                        # never over the arm cap, not even by one step
    assert ctx2.meters["rl"].spent + M.final_eval_cost(ctx2, ctx2.meters["rl"]) <= cap + 1e-9   # and the final eval's money is intact
    g = rig.cfg["train"]["group_size"]
    assert sum(1 for c in backend.sample_calls if c[1] == g) == res2["steps"] * rig.cfg["train"]["prompts_per_step"]


def chk_run_cap_leaves_the_unmetered_reserve(M, tmp, data_dir):
    _, _, ctx, res = rl_run(M, sub(tmp, "u"), data_dir)
    spent = ctx.run_meter.spent
    reserve = full_cfg()["caps_usd"]["unmetered_reserve"]
    total = spent * 0.55 + reserve                                               # the metered room is 55% of an uncapped run
    _, _, ctx2, res2 = rl_run(M, sub(tmp, "c"), data_dir, caps_usd__total=total)
    assert res2["stop"] == "cost_cap_reached"
    assert ctx2.run_meter.spent + reserve <= total + 1e-12                       # metered spend + reserve stays inside the run cap
    assert ctx2.run_meter.spent + M.final_eval_cost(ctx2, ctx2.meters["rl"]) + reserve <= total + 1e-9
    assert ctx2.run_meter.cap == pytest.approx(total - reserve)


def chk_stage1_arm_cap(M, tmp, data_dir):
    rig = Rig(sub(tmp, "s"), data_dir, M=M, caps_usd__stage1_sft=0.03)           # less than one checkpoint plus the final eval
    backend = M.FakeBackend()
    ctx = rig.ctx(backend)
    try:
        M.run_stage1(ctx, "fake://c1")
    except M.c1.CostCapReached:
        pass
    assert ctx.meters["stage1"].spent <= 0.03 and not backend.steps


def chk_control_arm_cap(M, tmp, data_dir):
    rig = Rig(sub(tmp, "k"), data_dir, M=M, caps_usd__control_arm=0.03)
    backend = M.FakeBackend()
    ctx = rig.ctx(backend)
    try:
        res = M.run_control(ctx, stage1_stub())
        assert res["stop"] == "cost_cap_reached"
    except M.c1.CostCapReached:
        pass
    assert ctx.meters["control"].spent <= 0.03 and not backend.steps


def _ulps(x, n=2):
    """x and its n neighbours on each side (one ulp apart), ascending: the states exactly at, one ulp under and one ulp over a boundary."""
    lo = hi = x
    out = [x]
    for _ in range(n):
        lo, hi = math.nextafter(lo, 0.0), math.nextafter(hi, math.inf)
        out += [lo, hi]
    return sorted(out)


def _control_boundary(M, tmp, data_dir, cap, tag):
    """run_control alone in the state the verifier reproduced: checkpoint price 0.02, two control steps of six items, arm cap `cap`."""
    rig = Rig(sub(tmp, tag), data_dir, M=M, train__checkpoint_usd=0.02, control__steps=2, control__batch=6, caps_usd__control_arm=cap)
    backend = M.FakeBackend()
    ctx = rig.ctx(backend)
    res = M.run_control(ctx, stage1_stub())
    recs = [json.loads(l) for l in (rig.tmp / "metrics.jsonl").read_text().splitlines()]
    return res, ctx, backend, [r for r in recs if r.get("kind") == "control_step"]


def _control_exact_cap(M, tmp, data_dir):
    """The arm cap at which the last control step passes with ZERO slack: cap == spent after the step + the final-eval reserve (as the meter adds them)."""
    res, ctx, backend, steps = _control_boundary(M, tmp, data_dir, 10.0, "uncapped")
    assert res["stop"] == "steps_done" and len(steps) == 2 and ctx.meters["control"].arm.checkpoints == 2
    return steps[-1]["spent_usd"] + M.final_eval_cost(ctx, ctx.meters["control"])


def control_boundary_observations(M, tmp, data_dir):
    """What run_control does with the arm cap exactly at the last step's requirement and 1 and 2 ulps either side of it, keyed by the offset."""
    exact = _control_exact_cap(M, tmp, data_dir)
    obs = {}
    for k, cap in zip(range(-2, 3), _ulps(exact)):
        res, ctx, backend, _ = _control_boundary(M, tmp, data_dir, cap, f"u{k}")
        arm = ctx.meters["control"].arm
        obs[k] = (res["stop"], res["cap_in"], res["steps"], arm.checkpoints, tuple(backend.trainer.state_saves), tuple(backend.trainer.sampler_saves),
                  arm.spent, ctx.run_meter.checkpoints)
    return exact, obs


def chk_the_control_sampler_save_trips_at_the_exact_boundary(M, tmp, data_dir):
    """The control arm's second save is charged with reserve R - 2 ck right after a step charged with R: with the cap exactly at spent + R the sum
    spent + ck + (R - 2 ck) rounds one ulp past the cap, so the save CAN trip (the first save has a slack of ck and cannot). The run must end
    there: the save charged, inside the cap handler, never made unpaid."""
    exact, obs = control_boundary_observations(M, tmp, data_dir)
    assert exact == PLAN_TEST_CONSTANTS["control_boundary_cap"]                   # the verifier's reproduced state (the plan quotes it)
    under, at, over = obs[-1], obs[0], obs[1]
    assert at[:3] == ("cost_cap_reached", "control_sampler_save", 2)             # the step passed, the second save tripped
    assert at[3] == 1 and at[4] == ("c2-control",) and at[5] == () and at[7] == 1     # one checkpoint metered, the state saved, NO sampler save made unpaid
    assert over[:3] == ("steps_done", None, 2) and over[3] == 2 and over[4] == ("c2-control",) and over[5] == ("c2-control-sampler",)
    assert under[:3] == ("cost_cap_reached", "control_step", 1) and under[3:6] == (0, (), ())     # one ulp under: the last step itself is refused
    assert all(obs[k][:3] == ("cost_cap_reached", "control_step", 1) for k in (-2, -1)) and all(obs[k][1] is None for k in (1, 2))


def chk_final_evaluation_money_is_kept(M, tmp, data_dir):
    rig = Rig(sub(tmp, "u"), data_dir, M=M, train__rl_max_steps=8, train__eval_every=4, train__early_stop_patience=99)
    ctx = rig.ctx(M.FakeBackend(skill=0.5))
    M.run_all(ctx, "fake://c1", ("rl",))
    full = ctx.meters["rl"].spent
    for n, frac in enumerate((0.4, 0.5, 0.6, 0.7, 0.8)):
        r = Rig(sub(tmp, f"f{n}"), data_dir, M=M, train__rl_max_steps=8, train__eval_every=4, train__early_stop_patience=99,
                caps_usd__rl_arm=full * frac)
        c = r.ctx(M.FakeBackend(skill=0.5))
        result = {}
        with pytest.raises(M.c1.CostCapReached):                                  # a cap hit in the RL arm ends the run
            M.run_all(c, "fake://c1", ("rl",), result)
        assert result["stopped_at"] == "rl" and result["arms"]["rl"]["final"] is None
        assert c.meters["rl"].spent + M.final_eval_cost(c, c.meters["rl"]) <= full * frac + 1e-9    # the final eval's money is still intact


def chk_ledger_room_and_booking(M, tmp, data_dir):
    rig = Rig(sub(tmp, "r"), data_dir, M=M)
    total, reserve = rig.cfg["caps_usd"]["total"], rig.cfg["caps_usd"]["unmetered_reserve"]
    runs = sub(tmp, "hi") / "runs"
    write_ledger(runs, 11.7)                                                     # 12.2 booked: 12.2 + 13.0 is over $25
    b = M.FakeBackend()
    assert rig.main(b, paid=True, runs=runs) == M.EXIT_REFUSED
    assert not b.opened and not (runs / "c2-test-a").exists()                    # nothing created
    assert b.checkpoint_calls == []                                              # refused at the start checks: no SDK call for a doomed run
    runs2 = sub(tmp, "lo") / "runs"
    write_ledger(runs2, 11.4)                                                    # 11.9 booked: 11.9 + 13.0 = 24.9 fits
    b2 = M.FakeBackend()
    assert rig.main(b2, paid=True, runs=runs2) == M.EXIT_OK
    lines = [json.loads(x) for x in C1.default_ledger(runs2).read_text().splitlines()]
    res_line, close = lines[-2], lines[-1]
    assert res_line["event"] == "reserve" and res_line["reserved_usd"] == total
    assert close["event"] == "close" and close["unmetered_reserve_usd"] == reserve
    assert close["recorded_usd"] == pytest.approx(close["metered_spent_usd"] + reserve)


def tree(root):
    """{relative path: size, or -1 for a folder} of everything under `root` (which does not have to exist)."""
    root = Path(root)
    out = {str(p.relative_to(root)): (p.stat().st_size if p.is_file() else -1) for p in sorted(root.rglob("*"))} if root.exists() else {}
    return {k: v for k, v in out.items() if not k.endswith(C1.LOCK_NAME)}        # the guard's own lock file is not a run


def raw_tree(root):
    """Everything under `root`, with NO filter (the lock file included): {relative path: size, or -1 for a folder}."""
    root = Path(root)
    return {str(p.relative_to(root)): (p.stat().st_size if p.is_file() else -1) for p in sorted(root.rglob("*"))}


def chk_two_paid_runs_then_a_c1_preflight(M, tmp, data_dir):
    rig = Rig(sub(tmp, "s"), data_dir, M=M)
    runs = sub(tmp, "w") / "runs"
    ledger = C1.default_ledger(runs)
    assert rig.main(M.FakeBackend(), paid=True, runs=runs, run_id="c2-test-a") == M.EXIT_OK
    prereg = json.loads((runs / "c2-test-a" / "prereg.json").read_text())
    assert prereg.get("base_model") == rig.cfg["train"]["base_model"]            # the key C1's folder gate reads
    assert prereg["config_sha256"] == M.rw.config_sha256(rig.cfg_path) and prereg["heldout_pin"] == rig.cfg["heldout_pin"]
    import hashlib as _h
    assert prereg["code"]["git_head"] == "a" * 40                                # the HEAD and the hash of each code file it ran
    code = prereg["code"]
    for n in ("c2_train.py", "c2_reward.py", "c2_tasks.py", "c1_train.py", "grade.py", "decisions.py", "pit_audit.py", "kalshi_traps.py", "train.py"):
        assert n in code["files"] and code["sha256"][n] == _h.sha256((GYM / n).read_bytes()).hexdigest(), n   # every module the paid path loaded
    assert sorted(code["files"]) == sorted(code["sha256"])
    assert C1.ledger_missing_reason(runs, ledger) is None                        # C1's own gate sees a closed, booked folder
    assert rig.main(M.FakeBackend(), paid=True, runs=runs, run_id="c2-test-b") == M.EXIT_OK      # a second run on the same folder
    C1.check_ledger_path(ledger)
    C1.ensure_pin(ledger)
    assert C1.ledger_missing_reason(runs, ledger) is None                        # and a C1 paid preflight still passes
    assert C1.prior_paid_spend(ledger) > 1.0                                     # both runs are counted (each books its reserve)
    assert C1.reserve_spend(ledger, "c1-next", C1.PAID_MODEL, 2.0)               # ... and C1 can still reserve


def chk_refused_attempts_leave_nothing_behind(M, tmp, data_dir):
    rig = Rig(sub(tmp, "s"), data_dir, M=M)
    root = sub(tmp, "ttl")
    runs = root / "runs"
    write_ledger(runs, 1.0)
    before = tree(root)
    rig.env["TINKER_TELEMETRY"] = "1"                                            # refused at the start checks
    assert rig.main(M.FakeBackend(), paid=True, runs=runs) == M.EXIT_REFUSED and tree(root) == before
    rig.env["TINKER_TELEMETRY"] = "0"
    soon = M.FakeBackend()                                                       # the C1 checkpoint is about to expire
    soon.checkpoint = {"found": True, "expires_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
                       + __import__("datetime").timedelta(hours=1)}
    assert rig.main(soon, paid=True, runs=runs) == M.EXIT_REFUSED
    assert soon.checkpoint_calls == ["tinker://fake/weights/c1"] and not soon.opened and tree(root) == before   # no booking, no folder
    unknown = M.FakeBackend()                                                    # no expiry reported: unknown is not "never"
    unknown.checkpoint = {"found": True, "expires_at": None}
    assert rig.main(unknown, paid=True, runs=runs) == M.EXIT_REFUSED and not unknown.opened and tree(root) == before
    gone = M.FakeBackend()
    gone.checkpoint = {"found": False, "expires_at": None}
    assert rig.main(gone, paid=True, runs=runs) == M.EXIT_REFUSED and not gone.opened and tree(root) == before
    full = sub(tmp, "full")
    write_ledger(full / "runs", 24.0)                                            # the guard refuses: no room
    before_full = tree(full)
    assert rig.main(M.FakeBackend(), paid=True, runs=full / "runs") == M.EXIT_REFUSED and tree(full) == before_full
    reused = sub(tmp, "reuse")
    write_ledger(reused / "runs", 1.0, run_id="c2-test-a")                       # the id is in the ledger: refused at the start checks
    before_reused = tree(reused)
    b3 = M.FakeBackend()
    assert rig.main(b3, paid=True, runs=reused / "runs") == M.EXIT_REFUSED and not b3.opened and tree(reused) == before_reused
    race = sub(tmp, "race")                                                      # refused AT the reservation (the id appeared after the start checks): no folder, nothing left
    write_ledger(race / "runs", 1.0)
    before_race = tree(race)
    real_reserve = M.c1.reserve_spend
    M.c1.reserve_spend = lambda *a, **k: (_ for _ in ()).throw(M.c1.LedgerRefused("the id appeared meanwhile"))
    try:
        b4 = M.FakeBackend()
        assert rig.main(b4, paid=True, runs=race / "runs") == M.EXIT_REFUSED and not b4.opened and tree(race) == before_race
    finally:
        M.c1.reserve_spend = real_reserve
    ok = M.FakeBackend()                                                         # then a valid run on the first folder works
    assert rig.main(ok, paid=True, runs=runs) == M.EXIT_OK and (runs / "c2-test-a" / "final.json").exists()


def watch_paths(prefix):
    """A context manager recording every open, read, stat or listing of a path under `prefix` (open, io.open, os.open, os.stat,
    os.lstat, os.listdir, os.scandir, Path.read_text/read_bytes/open), so a READ is caught, not only a created folder."""
    import builtins
    import contextlib
    import io
    import pathlib

    @contextlib.contextmanager
    def cm():
        hits = []
        patches = []

        def wrap(owner, name):
            orig = getattr(owner, name)

            def f(*a, **k):
                first = a[0] if a else k.get("path", k.get("file"))
                target = first if isinstance(first, (str, bytes, os.PathLike)) else None
                if target is not None and str(os.fspath(target)).startswith(prefix):
                    hits.append((name, str(os.fspath(target))))
                return orig(*a, **k)
            patches.append((owner, name, orig))
            setattr(owner, name, f)
        for owner, name in ((builtins, "open"), (io, "open"), (os, "open"), (os, "stat"), (os, "lstat"), (os, "listdir"),
                            (os, "scandir"), (pathlib.Path, "read_text"), (pathlib.Path, "read_bytes"), (pathlib.Path, "open")):
            wrap(owner, name)
        try:
            yield hits
        finally:
            for owner, name, orig in reversed(patches):
                setattr(owner, name, orig)
    return cm()


def chk_dry_run_never_opens_the_runs_folder(M, tmp, data_dir):
    rig = Rig(sub(tmp, "s"), data_dir, M=M)
    sentinel = sub(tmp, "sentinel") / "runs"
    write_ledger(sentinel, 1.0)                                                  # a real-looking ledger a dry run must not read
    before = tree(sentinel.parent)
    saved = M.c1.RUNS_DIR
    M.c1.RUNS_DIR = sentinel                                                     # the default root, were it ever used
    try:
        backend = M.FakeBackend()
        with watch_paths(str(sentinel.parent)) as hits:
            code = rig.main(backend, runs=None)                                  # a dry run, no runs dir given: the default root
    finally:
        M.c1.RUNS_DIR = saved
    assert code == M.EXIT_OK and hits == [] and tree(sentinel.parent) == before
    assert backend.checkpoint_calls == []                                        # a dry run makes no SDK call, preflight included


def chk_eval_is_charged_item_by_item(M, tmp, data_dir):
    rig = Rig(sub(tmp, "s"), data_dir, M=M)
    backend = M.FakeBackend()
    ctx = rig.ctx(backend)
    items = ctx.dev[:6]
    meter, t = ctx.meters["rl"], rig.cfg["train"]
    expected = sum(meter.project(prefill=len(ctx.prompt(i)), sample=t["max_tokens"]) for i in items)
    M.evaluate(ctx, backend.sampler("fake://sampler/x"), items, meter, 0.0, "probe")
    assert expected > 0 and meter.spent == pytest.approx(expected)               # every item paid for, before its call
    tiny = Rig(sub(tmp, "t"), data_dir, M=M, caps_usd__rl_arm=expected * 0.5)
    b2 = M.FakeBackend()
    c2 = tiny.ctx(b2)
    with pytest.raises(M.c1.CostCapReached):
        M.evaluate(c2, b2.sampler("fake://sampler/x"), items, c2.meters["rl"], 0.0, "probe")
    assert len(b2.sample_calls) < len(items) and c2.meters["rl"].spent <= expected * 0.5


def chk_the_step_charge_is_the_projection_of_what_it_runs(M, tmp, data_dir):
    rig = Rig(sub(tmp, "s"), data_dir, M=M, train__rl_max_steps=2, train__eval_every=99, train__early_stop_patience=99)
    backend = M.FakeBackend()
    ctx = rig.ctx(backend)
    M.run_rl(ctx, stage1_stub())
    t = rig.cfg["train"]
    recs = [json.loads(l) for l in (rig.tmp / "metrics.jsonl").read_text().splitlines() if '"rl_step"' in l and '"cost"' in l]
    assert recs
    batch = M._rl_prompts(ctx, 0, t["prompts_per_step"])
    plens = [len(ctx.prompt(i)) for i in batch]
    rep_tokens = sum(ctx.codec.replay_datum(i)[1] for i in M.replay_batch(ctx, 0, t["replay_per_step"]))
    G, T = t["group_size"], t["max_tokens"]
    seqs = sum(plens) * G + len(plens) * G * T
    assert rep_tokens > 0
    assert recs[0]["train_tokens"] == seqs + rep_tokens                          # sequences trained on + the replay items
    price = ctx.run_meter.price                                                  # the other G - 1 samples of a prompt are cache hits (cached rate)
    cached_equiv = (G - 1) * sum(plens) * price.cached / price.prefill
    assert cached_equiv > 0 and recs[0]["prefill_tokens"] == pytest.approx(sum(plens) + cached_equiv + seqs)
    assert recs[0]["sample_tokens"] == len(plens) * G * T


def chk_the_heldout_pin_is_enforced(M, tmp, data_dir):
    rig = Rig(sub(tmp, "s"), data_dir, M=M)
    good = M.FakeBackend()
    assert rig.main(good) == M.EXIT_OK
    bad_cfg = dict(rig.cfg, heldout_pin={"sha256": "0" * 64, "items": 1})
    rig.cfg_path.write_text(json.dumps(bad_cfg), encoding="utf-8")
    bad = M.FakeBackend()
    assert rig.main(bad) == M.EXIT_REFUSED and not bad.steps and not bad.sample_calls


def chk_the_session_is_closed_with_a_status_the_sdk_accepts(M, tmp, data_dir):
    rig = Rig(sub(tmp, "s"), data_dir, M=M)
    ok = M.FakeBackend()
    assert rig.main(ok) == M.EXIT_OK and ok.closed == "success"

    class Broken(M.FakeBackend):
        def open(self):
            raise RuntimeError("boom")

    class Interrupted(M.FakeBackend):
        def open(self):
            raise KeyboardInterrupt()
    bad = Broken()
    assert rig.main(bad) == M.EXIT_ERROR and bad.closed == "errored"
    stop = Interrupted()
    with pytest.raises(KeyboardInterrupt):
        rig.main(stop)
    assert stop.closed == "interrupted"
    assert {ok.closed, bad.closed, stop.closed} <= {"success", "errored", "interrupted"}


def chk_a_paid_run_needs_the_committed_config(M, tmp, data_dir):
    rig = Rig(sub(tmp, "s"), data_dir, M=M)
    runs = sub(tmp, "w") / "runs"
    other = rig.tmp / "other.json"
    other.write_text(rig.cfg_path.read_text(), encoding="utf-8")                 # same bytes, another path
    argv = ["--data-dir", str(data_dir), "--config", str(other), "--paid", "--run-id", "c2-test-a",
            "--c1-checkpoint", "tinker://fake/weights/c1"]
    with stubbed_git(M, rig.cfg_path):
        b = M.FakeBackend()
        assert M.main(argv, backend=b, environ=rig.env, cwd=rig.tmp, runs_dir=runs) == M.EXIT_REFUSED and not b.checkpoint_calls
        M.committed_config_bytes = lambda: rig.cfg_path.read_bytes() + b" "     # the file is not what HEAD holds
        assert rig.M.main(argv[:3] + [str(rig.cfg_path)] + argv[4:], backend=b, environ=rig.env, cwd=rig.tmp, runs_dir=runs) == M.EXIT_REFUSED
        M.committed_config_bytes = lambda: None                                  # git cannot say: refused, never assumed
        assert M.main(argv[:3] + [str(rig.cfg_path)] + argv[4:], backend=b, environ=rig.env, cwd=rig.tmp, runs_dir=runs) == M.EXIT_REFUSED
    assert not tree(runs.parent)
    off = Rig(sub(tmp, "o"), data_dir, M=M, caps_usd__total=12.5)                # not exactly $13
    b2 = M.FakeBackend()
    assert off.main(b2, paid=True, runs=sub(tmp, "o2") / "runs") == M.EXIT_REFUSED and not b2.checkpoint_calls
    assert M.PAID_TOTAL_CAP == 13.0
    fine = M.FakeBackend()
    assert rig.main(fine, paid=True, runs=runs) == M.EXIT_OK                     # the committed file at $13 runs


def run_records(rig_or_dir, run_cap_usd, call):
    """The run-level cost lines of `call` in a metrics.jsonl (each cost is written by the arm meter and by the run meter; the run's has the run cap)."""
    path = Path(rig_or_dir) / "metrics.jsonl"
    recs = [json.loads(l) for l in path.read_text().splitlines() if '"cost"' in l]
    return [r for r in recs if r.get("call") == call and abs(r["cap_usd"] - run_cap_usd) < 1e-9]


def closes(runs, run_id):
    return [json.loads(x) for x in C1.default_ledger(runs).read_text().splitlines() if f'"run_id": "{run_id}"' in x and '"close"' in x]


def chk_a_close_line_is_written_whatever_the_ending(M, tmp, data_dir):
    cases = [("error", dict(fail_step_at=3), None, M.EXIT_ERROR),
             ("interrupted", dict(interrupt_step_at=3), KeyboardInterrupt, 1),
             ("cost_cap", dict(inflate_after_open=40), None, M.EXIT_COST_CAP)]
    for name, backend_kw, exc, want in cases:
        over = dict(caps_usd__stage1_sft=0.4, caps_usd__rl_arm=0.9, caps_usd__control_arm=0.4) if name == "cost_cap" else {}
        rig = Rig(sub(tmp, name), data_dir, M=M, **over)
        runs = sub(tmp, name) / "runs"
        write_ledger(runs, 1.0)
        prior = C1.prior_paid_spend(C1.default_ledger(runs))
        backend = M.FakeBackend(**backend_kw)
        if exc is KeyboardInterrupt:
            with pytest.raises(KeyboardInterrupt):
                rig.main(backend, paid=True, runs=runs)
        else:
            assert rig.main(backend, paid=True, runs=runs) == want, name
        final = json.loads((runs / "c2-test-a" / "final.json").read_text())
        cl = closes(runs, "c2-test-a")
        assert len(cl) == 1, name                                                 # exactly one close line, whatever the ending
        c = cl[0]
        assert c["metered_spent_usd"] == pytest.approx(final["spent_usd"]) and c["metered_spent_usd"] > 0, name   # the real spend
        if name != "interrupted":
            assert c["exit_code"] == want
        assert c["recorded_usd"] == pytest.approx(c["metered_spent_usd"] + rig.cfg["caps_usd"]["unmetered_reserve"])
        # the $13 hold is released: the ledger now counts the recorded spend, not the reservation
        total = C1.prior_paid_spend(C1.default_ledger(runs))
        assert total == pytest.approx(prior + c["recorded_usd"]) and total < prior + rig.cfg["caps_usd"]["total"] - 1.0, name


def chk_charge_precedes_the_calls_of_evaluate(M, tmp, data_dir):
    rig = Rig(sub(tmp, "e"), data_dir, M=M)
    backend = M.FakeBackend(fail_sample_at=3)                                    # the client dies on its third call
    ctx = rig.ctx(backend)
    with pytest.raises(RuntimeError):
        M.evaluate(ctx, backend.sampler("fake://sampler/x"), ctx.dev[:6], ctx.meters["rl"], 0.0, "probe")
    recs = run_records(rig.tmp, ctx.run_meter.cap, "probe")
    assert backend.sample_attempts == 3 and len(recs) == 3                       # every call attempted was charged first
    assert ctx.run_meter.spent == pytest.approx(sum(r["usd"] for r in recs))


def chk_charge_precedes_the_calls_of_an_rl_step(M, tmp, data_dir):
    rig = Rig(sub(tmp, "r"), data_dir, M=M, train__rl_max_steps=3, train__eval_every=99)
    dev_n = rig.cfg["train"]["dev_n"]
    backend = M.FakeBackend(fail_sample_at=dev_n + 2)                            # dies on the 2nd rollout call of the first step
    ctx = rig.ctx(backend)
    with pytest.raises(RuntimeError):
        M.run_rl(ctx, stage1_stub())
    recs = run_records(rig.tmp, ctx.run_meter.cap, "rl_step")
    assert len(recs) == 1                                                        # the step was charged before its first call
    assert ctx.run_meter.spent >= recs[0]["usd"] > 0


def chk_the_step_projection_holds_the_checkpoint_and_the_dev_eval(M, tmp, data_dir):
    rig = Rig(sub(tmp, "p"), data_dir, M=M)
    ctx = rig.ctx(M.FakeBackend())
    meter = ctx.meters["rl"]
    with_ck = M.step_projection(meter, [10, 20], 3, 50, 7, True)
    without = M.step_projection(meter, [10, 20], 3, 50, 7, False)
    ck = rig.cfg["train"]["checkpoint_usd"]
    assert ck > 0 and with_ck["usd"] - without["usd"] == pytest.approx(ck)       # a sampler save is in the projection
    assert (with_ck["prefill"], with_ck["sample"], with_ck["train"]) == (without["prefill"], without["sample"], without["train"])
    price = meter.run.price                                                      # the other 2 samples of each prompt: cache hits at the cached rate
    assert with_ck["prefill"] == pytest.approx(30 + 2 * 30 * price.cached / price.prefill + (30 * 3 + 2 * 3 * 50))
    # a sweep of arm caps: whenever the arm stops for money, it stops BEFORE the calls of the step it cannot pay (a dev eval of an
    # eval step included): the sampling calls made are exactly the completed dev evals and completed steps
    _, _, uctx, _ = rl_run(M, sub(tmp, "u"), data_dir, train__eval_every=2)
    full = uctx.meters["rl"].spent
    stops = 0
    for n in range(12):
        frac = 0.30 + 0.05 * n
        r, b, c, res = rl_run(M, sub(tmp, f"s{n}"), data_dir, train__eval_every=2, caps_usd__rl_arm=full * frac)
        t = r.cfg["train"]
        assert len(b.sample_calls) == len(res["dev_history"]) * t["dev_n"] + res["steps"] * t["prompts_per_step"], (frac, res["stop"])
        assert c.meters["rl"].spent + M.final_eval_cost(c, c.meters["rl"]) <= full * frac + 1e-9
        stops += res["stop"] == "cost_cap_reached"
    assert stops >= 6                                                             # the sweep really did hit the cap


def chk_g6_bootstrap_is_paired(M, tmp, data_dir):
    rig = Rig(sub(tmp, "b"), data_dir, M=M)
    items = rig.data["heldout"]
    rcfg = M.rw.reward_config(rig.cfg["reward"])
    g = rig.cfg["gates"]
    const = M.best_constant_rewards(items, rcfg, g["constant_p_grid"])
    rows = [{"id": i["id"], "reward": const["rewards"][i["id"]] + 0.15} for i in items]    # always exactly 0.15 above the constant
    r = M.g6_report(rows, items, rcfg, g)
    assert r["diff_mean"] == pytest.approx(0.15) and r["diff_ci_low"] == pytest.approx(0.15) and r["pass"] is True   # paired: no noise
    assert r["diff_ci_low"] > g["beats_best_constant_margin"]                    # so a constant 0.15 gain clears the 0.10 margin


def chk_an_existing_run_folder_is_refused_before_anything_else(M, tmp, data_dir):
    rig = Rig(sub(tmp, "x"), data_dir, M=M)
    root = sub(tmp, "w")
    runs = root / "runs"
    write_ledger(runs, 1.0)
    (runs / "c2-test-a").mkdir()                                                 # the name is taken
    before = tree(root)
    b = M.FakeBackend()
    assert rig.main(b, paid=True, runs=runs) == M.EXIT_REFUSED
    assert b.checkpoint_calls == [] and not b.opened and tree(root) == before     # refused at the start checks: nothing called or booked


def chk_the_close_line_is_written_under_the_ledger_lock(M, tmp, data_dir):
    import fcntl
    rig = Rig(sub(tmp, "l"), data_dir, M=M)
    runs = sub(tmp, "w") / "runs"
    held = []
    orig = M.c1.append_ledger

    def probe(ledger, rec):
        if rec.get("event") == "close":
            with open(Path(ledger).parent / M.c1.LOCK_NAME, "a") as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)                                           # we could take it: the writer did not hold it
                    fcntl.flock(fh, fcntl.LOCK_UN)
                except BlockingIOError:
                    held.append(True)
        return orig(ledger, rec)
    M.c1.append_ledger = probe
    try:
        assert rig.main(M.FakeBackend(), paid=True, runs=runs) == M.EXIT_OK
    finally:
        M.c1.append_ledger = orig
    assert held == [True]


def must_raise(fn, text):
    try:
        fn()
    except ValueError as exc:
        assert text in str(exc), str(exc)
        return
    raise AssertionError(f"did not raise: {text}")


def chk_c2s_own_money_checks(M, tmp, data_dir):
    import contextlib
    import io
    rig = Rig(sub(tmp, "m"), data_dir, M=M)
    base = rig.cfg
    must_raise(lambda: M.check_config({**base, "train": {**base["train"], "checkpoint_usd": 0.01}}), "below the guard's minimum")
    must_raise(lambda: M.check_config({**base, "caps_usd": {**base["caps_usd"], "unmetered_reserve": 0.1}}), "unmetered_reserve")
    must_raise(lambda: M.check_config({**base, "caps_usd": {**base["caps_usd"], "total": 26.0}}), "hard cap")
    M.check_config(base)
    runs = sub(tmp, "full") / "runs"
    write_ledger(runs, 24.0)
    err = io.StringIO()
    b = M.FakeBackend()
    with contextlib.redirect_stderr(err):
        assert rig.main(b, paid=True, runs=runs) == M.EXIT_REFUSED
    assert "prior spend $" in err.getvalue() and "spend ledger: " not in err.getvalue()      # C2's own refusal, not the guard's
    assert b.checkpoint_calls == []


def chk_call1_holdback_comes_from_the_real_prompt_lengths(M, tmp, data_dir):
    rig = Rig(sub(tmp, "c"), data_dir, M=M)
    backend = M.FakeBackend(render_len=420)                                      # every item longer than the old 330-token guess plus slack
    ctx = rig.ctx(backend)
    meter, codec = ctx.meters["rl"], backend.codec("m")
    items = ctx.c1_slices[M.c1.SLICE_B]
    lens = [len(codec.render(it).tokens) for it in items]                        # a DIFFERENT length for each item
    n = len(items)
    assert n >= 20 and len(set(lens)) > 10 and min(lens) > 355
    expected = ctx.run_meter.project(prefill=sum(lens), sample=n)
    assert ctx.state["call1_cost"] == pytest.approx(expected)                    # the sum of the real lengths: not item 0's length x n,
    assert expected != pytest.approx(ctx.run_meter.project(prefill=lens[0] * n, sample=n))           # not a guess per item,
    other = sum(len(codec.render(it).tokens) for it in ctx.c1_slices[M.c1.SLICE_A])
    assert other != sum(lens) and ctx.state["call1_cost"] != pytest.approx(ctx.run_meter.project(prefill=other, sample=n))   # not another slice
    before = meter.spent
    M.call1_heldout_ba(ctx, "fake://sampler/x", meter, 0.0)
    charged = meter.spent - before
    assert charged == pytest.approx(expected)                                    # what C1's evaluate_slices charges by
    assert charged <= ctx.state["call1_cost"] + 1e-12 and ctx.state["call1_cost"] > ctx.run_meter.project(prefill=n * 330, sample=n)
    ck = rig.cfg["train"]["checkpoint_usd"]
    assert M.final_eval_cost(ctx, meter) == pytest.approx(                       # and the hold-back that protects every step contains it
        M._eval_cost(ctx, meter, ctx.heldout) + M._eval_cost(ctx, meter, M.family_items(ctx)) + ctx.state["call1_cost"] + 2 * ck + 0.01)
    est = M.estimate(rig.cfg, rig.data, codec, {"tokens": sum(lens), "n": n})
    est0 = M.estimate(rig.cfg, rig.data, codec, {"tokens": 12 * n, "n": n})
    assert est["final_eval_each"] > est0["final_eval_each"]                      # the plan's estimate moves with the real lengths


def chk_no_pin_refused_attempt_creates_only_the_pin(M, tmp, data_dir):
    """What a refused paid attempt leaves behind, from the RAW directory listing (nothing filtered out). C2 no longer pins at its start checks (C1 repair 26: the
    pin and the lock only after every refusal), so a refusal BEFORE the reservation (the checkpoint preflight, the estimate, the data's size ...) creates nothing at
    all, even with no `spend_ledger.pin`; a reused run id is refused at the start checks too (nothing created); only a refusal INSIDE C1's `reserve_spend` (a race) takes the lock and pins first."""
    rig = Rig(sub(tmp, "n"), data_dir, M=M)
    lock_rel = str(Path("runs") / C1.LOCK_NAME)

    def attempt(name, backend, ledger_id="c1-old", pin=False):
        root = sub(tmp, name)
        runs = root / "runs"
        write_ledger(runs, 1.0, run_id=ledger_id, pin=pin)
        pin_rel = str(C1.pin_path(C1.default_ledger(runs)).relative_to(root))
        before = raw_tree(root)
        assert rig.main(backend, paid=True, runs=runs) == M.EXIT_REFUSED
        after = raw_tree(root)
        assert {k: v for k, v in after.items() if k in before} == before          # nothing it knew changed
        assert not (runs / "c2-test-a").exists()                                  # no run folder, no prereg, no metrics
        return sorted(set(after) - set(before)), pin_rel

    gone = M.FakeBackend()                                                        # refused at the checkpoint preflight
    gone.checkpoint = {"found": False, "expires_at": None}
    created, pin_rel = attempt("w", gone)
    assert created == [], created                                                 # no pin, no lock: nothing at all
    created, pin_rel = attempt("w2", M.FakeBackend(), ledger_id="c2-test-a")      # the id is already in the ledger: refused at the START checks now, nothing created
    assert created == [], created
    real_reserve = M.c1.reserve_spend                                             # refused AT the reservation (a race: the id appeared after the start checks)
    M.c1.reserve_spend = lambda *a, **k: (_ for _ in ()).throw(M.c1.LedgerRefused("the id appeared meanwhile"))
    try:
        created, _ = attempt("w4", M.FakeBackend())
    finally:
        M.c1.reserve_spend = real_reserve
    assert created == [], created                                                # (the mutants that make the run folder before the reservation leave it behind here)
    created, _ = attempt("w3", gone, pin=True)                                    # a pinned install: nothing is created
    assert created == [], created
    assert gone.opened is False


def chk_a_paid_run_refuses_uncommitted_code(M, tmp, data_dir):
    rig = Rig(sub(tmp, "g"), data_dir, M=M)
    root = sub(tmp, "w")
    runs = root / "runs"
    write_ledger(runs, 1.0)
    before = raw_tree(root)
    argv = ["--data-dir", str(data_dir), "--config", str(rig.cfg_path), "--paid", "--run-id", "c2-test-a",
            "--c1-checkpoint", "tinker://fake/weights/c1"]
    # every module the paid path loads from the repo is compared with HEAD, not only the four main files
    for name in (*M.CODE_FILES, "grade.py", "decisions.py", "train.py"):
        def edited(rel, name=name):
            data = (GYM / rel).read_bytes()
            return data + b"\n# an uncommitted edit\n" if rel == name else data
        b = M.FakeBackend()
        with stubbed_git(M, rig.cfg_path, show=edited):
            assert M.main(argv, backend=b, environ=rig.env, cwd=rig.tmp, runs_dir=runs) == M.EXIT_REFUSED, name
        assert b.checkpoint_calls == [] and not b.opened and raw_tree(root) == before, name
    nohead = M.FakeBackend()
    with stubbed_git(M, rig.cfg_path):
        M.git_head = lambda: None
        assert M.main(argv, backend=nohead, environ=rig.env, cwd=rig.tmp, runs_dir=runs) == M.EXIT_REFUSED
    assert raw_tree(root) == before
    assert rig.main(M.FakeBackend(), paid=True, runs=runs) == M.EXIT_OK            # the committed code runs


# ----- the step requirement, to the nanodollar (the cap is set exactly at the full requirement, and a hair under it)

STEP_OVER = dict(train__checkpoint_usd=0.0137, train__rl_max_steps=4, train__eval_every=2, train__early_stop_patience=99)   # non-round price


def _observe_rl(M, tmp, data_dir, cap=None):
    over = dict(STEP_OVER)
    if cap is not None:
        over["caps_usd__rl_arm"] = cap
    rig = Rig(tmp, data_dir, M=M, **over)
    backend = M.FakeBackend(skill=0.5)
    ctx = rig.ctx(backend)
    res = M.run_rl(ctx, stage1_stub())
    tr = backend.trainer
    seen = dict(steps=res["steps"], evals=len(res["dev_history"]), samples=len(backend.sample_calls), stop=res["stop"],
                sampler_saves=len(tr.sampler_saves), state_saves=len(tr.state_saves), spent=round(ctx.run_meter.spent, 12))
    return rig, ctx, seen


def _full_requirement(tmp, data_dir, k):
    """What the REAL trainer needs to start step `k` (spent so far + the step's whole projection + the final-eval hold-back), from an
    uncapped run of the real module."""
    rig, ctx, _ = _observe_rl(TR, sub(tmp, "tu"), data_dir)
    t, meter, ck = rig.cfg["train"], ctx.meters["rl"], ctx.run_meter.checkpoint_usd
    spent_before = run_records(rig.tmp, ctx.run_meter.cap, "rl_step")[k - 1]["spent_usd"]
    dev_cost = TR._eval_cost(ctx, meter, ctx.dev[:t["dev_n"]])
    if k == t["rl_max_steps"]:
        need = ck + dev_cost + ck                                                        # the last point: a sampler save, the dev eval, a state save
    else:
        batch = TR._rl_prompts(ctx, k, t["prompts_per_step"])
        rep_tokens = sum(ctx.codec.replay_datum(i)[1] for i in TR.replay_batch(ctx, k, t["replay_per_step"]))
        proj = TR.step_projection(meter, [len(ctx.prompt(i)) for i in batch], t["group_size"], t["max_tokens"], rep_tokens, True)
        need = proj["usd"] + (dev_cost + ck if k % t["eval_every"] == 0 else 0.0)
    return spent_before + need + TR.final_eval_cost(ctx, meter)


def chk_the_step_requirement_is_exact(M, tmp, data_dir):
    for k, why in ((1, "a plain step: its sampler save is in the projection"), (2, "an eval step: the dev eval of all items and the state save"),
                   (4, "the last point: two saves and the dev eval")):
        top = _full_requirement(tmp, data_dir, k)
        _, _, real_low = _observe_rl(TR, sub(tmp, f"rl{k}"), data_dir, top - 1e-9)
        _, _, real_high = _observe_rl(TR, sub(tmp, f"rh{k}"), data_dir, top + 1e-9)
        # the real trainer: a hair under the requirement stops BEFORE the step's first call, exactly at it the step runs
        assert real_low["steps"] == k and real_low["stop"] == "cost_cap_reached", (k, why, real_low)
        assert (real_high["steps"], real_high["evals"]) > (real_low["steps"], real_low["evals"]), (k, real_high, real_low)
        _, _, got_low = _observe_rl(M, sub(tmp, f"ml{k}"), data_dir, top - 1e-9)
        _, _, got_high = _observe_rl(M, sub(tmp, f"mh{k}"), data_dir, top + 1e-9)
        assert got_low == real_low and got_high == real_high, (k, why, got_low, real_low)


def chk_the_rl_step_charge_holds_back_the_final_eval_money(M, tmp, data_dir):
    rig = Rig(sub(tmp, "h"), data_dir, M=M)
    t = rig.cfg["train"]

    def step_with(cap_extra, reserve):
        r = Rig(sub(tmp, f"h{cap_extra}_{reserve}"), data_dir, M=M)
        backend = M.FakeBackend()
        ctx = r.ctx(backend)
        batch = M._rl_prompts(ctx, 0, t["prompts_per_step"])
        meter = ctx.meters["rl"]
        proj = M.step_projection(meter, [len(ctx.prompt(i)) for i in batch], t["group_size"], t["max_tokens"], 0, False)
        meter.arm.cap = proj["usd"] + cap_extra                                     # room for the step, and `cap_extra` more
        trainer, smp = backend.trainer_from_state("fake://state/s1", 10), backend.sampler("fake://sampler/s1")
        try:
            M.rl_step(ctx, trainer, smp, smp, batch, [], proj, meter, 0, reserve)
        except M.c1.CostCapReached:
            return backend, False
        return backend, True
    backend, ran = step_with(0.5, 1.0)                                              # 1.0 of final-eval money must stay: the step is refused
    assert ran is False and backend.sample_calls == []                              # ... before its first call
    backend, ran = step_with(0.5, 0.0)                                              # with no reserve asked, it runs
    assert ran is True and backend.sample_calls
    # and run_rl passes exactly the final-eval hold-back to every step's charge
    r = Rig(sub(tmp, "spy"), data_dir, M=M, train__rl_max_steps=2, train__eval_every=99)
    ctx = r.ctx(M.FakeBackend())
    inner, log = ctx.meters["rl"], []

    class Spy:
        def __getattr__(self, name):
            return getattr(inner, name)

        def charge(self, call, **kw):
            log.append((call, kw.get("reserve_usd")))
            return inner.charge(call, **kw)
    ctx.meters["rl"] = Spy()
    M.run_rl(ctx, stage1_stub())
    steps = [rv for c, rv in log if c == "rl_step"]
    assert steps and all(rv == pytest.approx(M.final_eval_cost(ctx, inner)) and rv > 0 for rv in steps)


def chk_a_close_line_through_the_top_level_cost_cap_handler(M, tmp, data_dir):
    import contextlib
    import io
    rig = Rig(sub(tmp, "t"), data_dir, M=M)
    runs = sub(tmp, "w") / "runs"
    write_ledger(runs, 1.0)
    prior = C1.prior_paid_spend(C1.default_ledger(runs))

    def over_the_cap(ctx, c1_state, arms, result=None):                             # money spent, then a cap hit that no arm caught
        ctx.meters["stage1"].charge("probe", train=1_000_000)                      # 0.75
        raise M.c1.CostCapReached("the cap, from outside any arm")
    saved, out = M.run_all, io.StringIO()
    M.run_all = over_the_cap
    try:
        with contextlib.redirect_stdout(out):
            code = rig.main(M.FakeBackend(), paid=True, runs=runs)
    finally:
        M.run_all = saved
    assert code == M.EXIT_COST_CAP and "cost cap reached" in out.getvalue()
    (c,) = closes(runs, "c2-test-a")
    assert c["exit_code"] == M.EXIT_COST_CAP and c["metered_spent_usd"] == pytest.approx(0.75)
    assert c["recorded_usd"] == pytest.approx(0.75 + rig.cfg["caps_usd"]["unmetered_reserve"])
    assert C1.prior_paid_spend(C1.default_ledger(runs)) == pytest.approx(prior + c["recorded_usd"])      # the $13 hold is released
    final = json.loads((runs / "c2-test-a" / "final.json").read_text())
    assert final["status"] == "cost cap reached" and final["exit_code"] == M.EXIT_COST_CAP
    assert "[stopped at a cost cap]" in final["verdict"] and final["spent_usd"] == pytest.approx(0.75)


@_contextlib.contextmanager
def tmp_repo(M, tmp, name="r"):
    """tmp_repo_module, with sys.modules put back afterwards (the fresh copy registers its siblings under the same module names)."""
    snapshot = dict(sys.modules)
    try:
        yield tmp_repo_module(M, tmp, name)
    finally:
        for key in list(sys.modules):
            if key not in snapshot:
                del sys.modules[key]
        sys.modules.update(snapshot)


def tmp_repo_module(M, tmp, name="r"):
    """A temporary REAL git repository holding a copy of tools/tinker_gym (the module under test's own source, mutant edits included),
    committed, and a fresh copy of c2_train loaded from it: its checks run real `git`, with no stub for git_show or git_head."""
    import shutil
    import subprocess

    def git(*args, cwd=None):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], capture_output=True, text=True, check=True)
    repo = sub(tmp, name) / "repo"
    dst = repo / "tools" / "tinker_gym"
    shutil.copytree(GYM, dst, ignore=shutil.ignore_patterns("__pycache__"))
    if hasattr(M, "__mutant_source__"):
        (dst / "c2_train.py").write_text(M.__mutant_source__, encoding="utf-8")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "base")
    spec = importlib.util.spec_from_file_location(f"_gym_c2_tmprepo_{name}", dst / "c2_train.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod, repo, dst, git


def chk_provenance_against_a_real_git_repository(M, tmp, data_dir):
    with tmp_repo(M, tmp) as (mod, repo, dst, git):
        _provenance_cases(mod, repo, dst, git)


def _provenance_cases(mod, repo, dst, git):
    prov = mod.code_provenance()
    assert prov["problems"] == [] and prov["git_head"] == git("rev-parse", "HEAD").stdout.strip()
    assert {"c2_train.py", "c2_reward.py", "c2_tasks.py", "c1_train.py", "grade.py"} <= set(prov["files"])   # the loaded modules, not just four
    reward = (dst / "c2_reward.py").read_text()

    def problems_about(name):
        return [x for x in mod.code_provenance()["problems"] if name in x]
    (dst / "c2_reward.py").write_text(reward + "\n# an uncommitted edit\n")                 # edit the working copy
    assert problems_about("c2_reward.py")
    git("add", "c2_reward.py") if False else git("add", "tools/tinker_gym/c2_reward.py")       # staged, still not committed: the index is not HEAD
    assert problems_about("c2_reward.py")
    git("checkout", "HEAD", "--", "tools/tinker_gym/c2_reward.py")
    assert mod.code_provenance()["problems"] == []                                              # restored: clean again
    grade = (dst / "grade.py").read_text()
    (dst / "grade.py").write_text(grade + "\n# an uncommitted edit\n")                        # a module the paid path loaded, not a main file
    assert problems_about("grade.py")
    git("checkout", "HEAD", "--", "tools/tinker_gym/grade.py")
    git("rm", "-q", "--cached", "tools/tinker_gym/c1_train.py")                                 # a code file missing from HEAD
    git("commit", "-qm", "drop c1_train from HEAD")
    assert problems_about("c1_train.py")
    git("add", "tools/tinker_gym/c1_train.py")
    git("commit", "-qm", "put it back")
    assert mod.code_provenance()["problems"] == []
    real = dst / "c2_reward.py"
    elsewhere = repo / "elsewhere_c2_reward.py"
    elsewhere.write_bytes(real.read_bytes())                                                    # identical bytes behind a symlink
    real.unlink()
    os.symlink(elsewhere, real)
    probs = problems_about("c2_reward.py")
    assert any("symbolic link" in x for x in probs), probs
    real.unlink()
    elsewhere.rename(real)
    assert mod.code_provenance()["problems"] == []


def chk_a_dry_run_deletes_its_own_temp_root(M, tmp, data_dir):
    import tempfile
    rig = Rig(sub(tmp, "d"), data_dir, M=M)
    base = sub(tmp, "t")
    saved = tempfile.tempdir
    tempfile.tempdir = str(base)
    try:
        code = M.main(["--data-dir", str(data_dir), "--config", str(rig.cfg_path)], backend=M.FakeBackend(), environ=rig.env, cwd=rig.tmp, runs_dir=None)
    finally:
        tempfile.tempdir = saved
    assert code == M.EXIT_OK and list(base.iterdir()) == []                                     # nothing left behind
    keep = sub(tmp, "k") / "out"
    assert M.main(["--data-dir", str(data_dir), "--config", str(rig.cfg_path), "--out-dir", str(keep)], backend=M.FakeBackend(),
                  environ=rig.env, cwd=rig.tmp, runs_dir=None) == M.EXIT_OK
    assert (keep / "final.json").exists()                                                       # an explicit --out-dir is the caller's: kept


class _CapWatch:
    """Marks, in the call log of every FakeBackend made while it is open, the moment a charge or a requirement fails its cap (`cap_marks` = len(call_log) at that moment), so that
    a test can say: after the first failed charge the client was called for NOTHING but its close. It makes the cap rule ("a failed charge ends the work") a property of every
    phase, not of the few calls a phase test happens to look at."""

    def __init__(self, M):
        self.M, self.backends, self.saved = M, [], {}

    def __enter__(self):
        M, outer = self.M, self
        for name in ("charge", "charge_checkpoint", "require"):
            orig = getattr(M.GuardedMeter, name)
            self.saved[name] = orig

            def wrapped(self_, *a, _orig=orig, **k):
                try:
                    return _orig(self_, *a, **k)
                except M.c1.CostCapReached:
                    for b in outer.backends:
                        b.__dict__.setdefault("cap_marks", []).append(len(b.call_log))
                    raise
            setattr(M.GuardedMeter, name, wrapped)
        self.saved["__init__"] = M.FakeBackend.__init__
        init = self.saved["__init__"]

        def init_(self_, *a, **k):
            init(self_, *a, **k)
            outer.backends.append(self_)
        M.FakeBackend.__init__ = init_
        return self

    def __exit__(self, *exc):
        for name in ("charge", "charge_checkpoint", "require"):
            setattr(self.M.GuardedMeter, name, self.saved[name])
        self.M.FakeBackend.__init__ = self.saved["__init__"]

    def calls_after_a_failed_charge(self):
        """[(backend index, the client calls made after its first failed charge, except the close)]"""
        out = []
        for n, b in enumerate(self.backends):
            marks = b.__dict__.get("cap_marks")
            if marks:
                late = [c for c in b.call_log[marks[0]:] if c[0] != "close"]
                if late:
                    out.append((n, late[:3]))
        return out


def chk_no_client_call_follows_a_failed_charge_in_any_phase(M, tmp, data_dir):
    """A paid step after a failed charge is money spent past a cap the run had already hit. Stage 1's loop used `break`; with `continue` a SMALLER last batch fits after a
    batch that did not, and is trained on (the verifier's V7): this needs unequal batches (20 items in batches of 8: 8, 8, 4). Every other phase leaves its loop through
    an exception, and the same property is checked on all of them through the existing cap scenarios (stage 1 through main, the RL arm's five phases, the control arm's
    three, the reference, RL and control final evaluations, the dev evaluation, the state save)."""
    with _CapWatch(M) as watch:
        n_capped, stepped = 0, []
        for n, cap in enumerate((0.080, 0.095, 0.100)):
            rig = Rig(sub(tmp, f"unequal{n}"), data_dir, M=M, caps_usd__stage1_sft=cap, train__sft_examples=20)
            assert rig.cfg["train"]["sft_batch"] == 8
            backend = M.FakeBackend(inflate_after_open=10)
            backend.open()
            ctx = rig.ctx(backend)
            try:
                M.run_stage1(ctx, "fake://c1")
            except M.c1.CostCapReached:
                n_capped += 1
            stepped.append(sum(1 for c in backend.call_log if c[0] == "step"))
        assert n_capped == 3 and stepped == [0, 1, 1], stepped                       # (V7, `continue`, trains 1, 2, 2: a paid step after the failed charge)
        for chk in (chk_a_stage1_cap_hit_ends_the_run, chk_a_cap_in_any_arm_ends_the_whole_run, chk_a_cap_inside_an_evaluation_reports_every_finished_stage,
                    chk_a_cap_inside_a_dev_eval_and_inside_the_control_final_eval, chk_one_long_prompt_trips_the_cap_and_later_costs_would_fit,
                    chk_every_cap_phase_ends_the_run_there, chk_the_control_sampler_save_trips_at_the_exact_boundary):
            chk(M, sub(tmp, chk.__name__[:28]), data_dir)
    assert any(b.__dict__.get("cap_marks") for b in watch.backends)                  # the watch saw caps trip
    assert watch.calls_after_a_failed_charge() == [], watch.calls_after_a_failed_charge()


def _snapshot(root):
    """Every file, link and folder under `root` by content: bytes of a file, the target of a link, a marker for a folder."""
    out = {}
    for q in sorted(Path(root).rglob("*")):
        rel = str(q.relative_to(root))
        out[rel] = ("link", os.readlink(q)) if q.is_symlink() else (("dir",) if q.is_dir() else ("file", q.read_bytes()))
    return out


def _unhealthy_ledgers():
    """name -> builder(runs): a ledger state a paid run must be refused for BEFORE any client call (these start checks are the only gate: C2 no longer pins first)."""
    def bak_ahead(runs):
        led = write_ledger(runs, 1.0)
        bak = led.with_name(led.name + ".bak")
        with open(bak, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": "close", "run_id": "c1-ghost", "model": C1.PAID_MODEL, "token": "tok-ghost", "metered_spent_usd": 3.0,
                                 "unmetered_reserve_usd": 0.5, "recorded_usd": 3.5, "status": "closed", "exit_code": 0}) + "\n")

    def open_reservation(runs):
        led = write_ledger(runs, 1.0)
        C1.append_ledger(led, {"event": "reserve", "run_id": "c1-open", "model": C1.PAID_MODEL, "reserved_usd": 14.0, "status": "open", "token": "tok-open"})
        C1.backup_ledger(led)
        C1.write_pin(led, update=True)

    def ledger_is_a_symlink(runs):
        led = write_ledger(runs, 1.0)
        target = runs.parent / "real_ledger.jsonl"
        led.rename(target)
        led.symlink_to(target)

    def bak_is_a_folder(runs):
        led = write_ledger(runs, 1.0)
        bak = led.with_name(led.name + ".bak")
        bak.unlink()
        bak.mkdir()

    def unpinned_with_a_tampered_bak(runs):
        led = write_ledger(runs, 1.0, pin=False)
        bak = led.with_name(led.name + ".bak")
        bak.write_text(bak.read_text().replace("tok-old", "tok-forged"))
    def second_hard_link(runs):
        led = write_ledger(runs, 1.0)
        os.link(led, runs / "another_name.jsonl")

    def lock_is_a_folder(runs):
        write_ledger(runs, 1.0)
        (runs / C1.LOCK_NAME).mkdir()

    def pin_is_a_folder(runs):
        led = write_ledger(runs, 1.0)
        C1.pin_path(led).unlink()
        C1.pin_path(led).mkdir()

    def bak_temp_is_a_folder(runs):
        led = write_ledger(runs, 1.0)
        led.with_name(led.name + ".bak.tmp").mkdir()

    def runs_is_a_symlink(runs):
        real = runs.parent / "real_runs"
        write_ledger(real, 1.0)
        runs.symlink_to(real)
    return {"a second hard link to the ledger": second_hard_link, "a lock that is a folder": lock_is_a_folder, "a pin that is a folder": pin_is_a_folder,
            "a backup temp file that is a folder": bak_temp_is_a_folder, "a runs folder that is a symlink": runs_is_a_symlink, "bak ahead of the ledger": bak_ahead, "an open reservation that fills the owner's room": open_reservation, "a ledger that is a symlink": ledger_is_a_symlink,
            "a backup that is a folder": bak_is_a_folder, "an unpinned ledger with a tampered backup": unpinned_with_a_tampered_bak}


def chk_an_unhealthy_ledger_is_refused_before_any_client_call(M, tmp, data_dir):
    """C2 no longer calls `ensure_pin`, so `check_ledger_path`, `ledger_missing_reason` and the prior count (open reservations included) are the only gate before the first
    SDK call. Each unhealthy state: exit 2, one escaped line, ZERO client calls (not even the checkpoint listing), no tokenizer load, nothing opened, and every file of the
    runs folder (and its pin) byte for byte what it was. The mutants that skip one of the three checks go on to list the checkpoint and load the tokenizer."""
    import contextlib
    import io
    rig = Rig(sub(tmp, "uh"), data_dir, M=M)
    for n, (name, build) in enumerate(_unhealthy_ledgers().items()):
        runs = sub(tmp, f"uh{n}") / "runs"
        build(runs)
        before = _snapshot(runs.parent)
        backend = M.FakeBackend()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = _main_must_return(rig, backend, paid=True, runs=runs)
        assert code == M.EXIT_REFUSED, (name, code, err.getvalue()[:300])
        lines = [l for l in err.getvalue().splitlines() if l.strip()]
        assert len(lines) == 1 and lines[0].startswith("refused: ") and all(c.isprintable() for c in lines[0]), (name, err.getvalue()[:300])
        assert backend.call_log == [] and backend.codec_calls == 0 and backend.opened is False and backend.checkpoint_calls == [] and out.getvalue() == "", name
        assert _snapshot(runs.parent) == before, name


def chk_the_pin_follows_every_close(M, tmp, data_dir):
    """The close's `update_pin` was never tested (the verifier's V5 deleted it): after a clean close and after a cost-cap close the pin holds exactly the ledger's line count,
    the closed floor and the recorded spend, and `pin_problem` is None."""
    for name, kw in (("clean", dict(inflate=1)), ("cap", dict(inflate=10, caps_usd__rl_arm=0.43))):
        rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, f"pin_{name}", **kw)
        assert code == (M.EXIT_OK if name == "clean" else M.EXIT_COST_CAP), (name, code)
        led = C1.default_ledger(runs)
        n_lines = len([l for l in led.read_text().splitlines() if l.strip()])
        pin = json.loads(C1.pin_path(led).read_text())
        assert pin["lines"] == n_lines and len(closes(runs, "c2-test-a")) == 1, (name, pin["lines"], n_lines)
        assert pin["recorded_usd"] == pytest.approx(C1.prior_paid_spend(led)) and pin["floor_usd"] == pytest.approx(C1.prior_paid_spend(led, closed_only=True)), name
        assert C1.pin_problem(led) is None, name


def chk_a_rolled_back_append_at_the_reservation_is_a_refusal_not_an_error(M, tmp, data_dir):
    """C1's `append_ledger` rolls a failed write back and re-raises the plain error (the ledger is as it was). At the reservation that is a REFUSAL (exit 2, one line,
    nothing changed, no client opened), not an unexpected error (exit 1): the verifier's V8 dropped OSError from the handler."""
    import contextlib
    import io
    rig = Rig(sub(tmp, "ro"), data_dir, M=M)
    runs = sub(tmp, "ro") / "runs"
    write_ledger(runs, 1.0)
    before = _snapshot(runs.parent)
    real = M.c1.append_ledger

    def failing(ledger, rec):
        if rec.get("event") == "reserve" and rec.get("run_id") == "c2-test-a":
            raise OSError(28, "No space left on device")
        return real(ledger, rec)
    M.c1.append_ledger = failing
    backend = M.FakeBackend()
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = _main_must_return(rig, backend, paid=True, runs=runs)
    finally:
        M.c1.append_ledger = real
    lines = [l for l in err.getvalue().splitlines() if l.strip()]
    assert code == M.EXIT_REFUSED and len(lines) == 1 and lines[0].startswith("refused: spend ledger: OSError"), (code, err.getvalue()[:300])
    after = _snapshot(runs.parent)
    assert backend.opened is False and not (runs / "c2-test-a").exists()
    assert set(after) - set(before) <= {"runs/" + C1.LOCK_NAME} and {k: after[k] for k in before} == before            # (C1's reserve_spend takes the lock first: its one file)


def chk_a_reused_run_id_is_refused_at_the_start_checks(M, tmp, data_dir):
    """An id that is in the ledger but has no run folder used to pass C2's start checks: C2 listed the checkpoint, loaded the tokenizer and only then was refused at `reserve_spend`,
    which had already taken the lock (and pinned an unpinned install). Now: exit 2, one line naming the id, ZERO client calls, no tokenizer, every file as it was; pinned and unpinned."""
    import contextlib
    import io
    rig = Rig(sub(tmp, "ri"), data_dir, M=M)
    for n, pin in enumerate((True, False)):
        runs = sub(tmp, f"ri{n}") / "runs"
        write_ledger(runs, 1.0, run_id="c2-test-a", pin=pin)
        before = _snapshot(runs.parent)
        backend = M.FakeBackend()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = _main_must_return(rig, backend, paid=True, runs=runs)
        lines = [l for l in err.getvalue().splitlines() if l.strip()]
        assert code == M.EXIT_REFUSED and len(lines) == 1 and "is already in the spend ledger" in lines[0], (code, err.getvalue()[:300])
        assert backend.call_log == [] and backend.codec_calls == 0 and backend.opened is False and out.getvalue() == "" and _snapshot(runs.parent) == before, pin


def chk_every_failure_after_the_reservation_still_writes_the_close_line(M, tmp, data_dir):
    """The money is booked at the reservation and released by the close line, so a failure ANYWHERE after it (before the run folder or the metrics writer exist, too) must end
    with exactly one close line for the run id and no open reservation: the folder appearing meanwhile, the folder's mkdir failing, the prereg write failing, the metrics file not
    opening, the first client call raising. (The verifier's O1 wrote the close only once the writer existed: the reservation stayed open, $14.50 prior against $2.00.)"""
    import contextlib
    import io
    import pathlib
    rig = Rig(sub(tmp, "fa"), data_dir, M=M)
    real_reserve, real_mkdir, real_write, real_writer = M.c1.reserve_spend, pathlib.Path.mkdir, pathlib.Path.write_text, M.c1.MetricsWriter

    class OpenFails(M.FakeBackend):
        def open(self):
            raise RuntimeError("the first client call fails")

    def reserve_then_make_the_folder(ledger, run_id, *a, **k):
        token = real_reserve(ledger, run_id, *a, **k)
        (Path(ledger).parent / run_id).mkdir()
        return token

    def mkdir_fails(self, *a, **k):
        if self.name == "c2-test-a":
            raise OSError(13, "Permission denied")
        return real_mkdir(self, *a, **k)

    def write_fails(self, *a, **k):
        if self.name == "prereg.json":
            raise OSError(28, "No space left on device")
        return real_write(self, *a, **k)

    def writer_fails(*a, **k):
        raise OSError(24, "Too many open files")
    cases = {"the run folder appears after the reservation": ({"reserve_spend": (M.c1, reserve_then_make_the_folder)}, M.FakeBackend),
             "the run folder's mkdir fails": ({"mkdir": (pathlib.Path, mkdir_fails)}, M.FakeBackend),
             "the prereg write fails": ({"write_text": (pathlib.Path, write_fails)}, M.FakeBackend),
             "the metrics file does not open": ({"MetricsWriter": (M.c1, writer_fails)}, M.FakeBackend),
             "the first client call raises": ({}, OpenFails)}
    for n, (name, (patches, backend_cls)) in enumerate(cases.items()):
        runs = sub(tmp, f"fa{n}") / "runs"
        write_ledger(runs, 1.0)
        led = C1.default_ledger(runs)
        prior = C1.prior_paid_spend(led)
        saved = {k: getattr(owner, k) for k, (owner, _) in patches.items()}
        for k, (owner, f) in patches.items():
            setattr(owner, k, f)
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = _main_must_return(rig, backend_cls(), paid=True, runs=runs)
        finally:
            for k, (owner, _) in patches.items():
                setattr(owner, k, saved[k])
        assert code == M.EXIT_ERROR, (name, code, err.getvalue()[:200])
        assert len(closes(runs, "c2-test-a")) == 1, name                                              # exactly one close line for the run id
        reserves = [json.loads(l) for l in led.read_text().splitlines() if '"event": "reserve"' in l and '"run_id": "c2-test-a"' in l]
        assert len(reserves) == 1 and closes(runs, "c2-test-a")[0]["token"] == reserves[0]["token"], name      # ... and it closes THE reservation
        assert C1.prior_paid_spend(led) == pytest.approx(prior + 0.5), (name, C1.prior_paid_spend(led) - prior)       # no open reservation: 0.5 recorded, not the 13.0 hold


def chk_a_stage1_cap_hit_ends_the_run(M, tmp, data_dir):
    """Stage 1 inside the paid path, prompts longer than planned: whenever its cap is hit the run is a cost-cap run, and no later stage runs."""
    capped = completed = spent_some = 0
    for n in range(12):
        cap = 0.08 + 0.005 * n                                                    # from just above the estimate upward
        rig = Rig(sub(tmp, f"s{n}"), data_dir, M=M, caps_usd__stage1_sft=cap)
        runs = sub(tmp, f"s{n}") / "runs"
        write_ledger(runs, 1.0)
        prior = C1.prior_paid_spend(C1.default_ledger(runs))
        backend = M.FakeBackend(inflate_after_open=10)
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = rig.main(backend, paid=True, runs=runs)
        run_dir = runs / "c2-test-a"
        if code == M.EXIT_REFUSED:
            continue                                                              # the estimate (or the data's own size) did not fit this cap: refused before anything
        steps = [json.loads(l) for l in (run_dir / "metrics.jsonl").read_text().splitlines() if '"stage1_step"' in l and '"kind": "stage1_step"' in l]
        if code == M.EXIT_COST_CAP:
            capped += 1
            assert "cost cap reached" in out.getvalue()
            assert backend.sample_calls == [] and backend.started_from == ["tinker://fake/weights/c1"]      # no reference eval, no RL, no control
            final = json.loads((run_dir / "final.json").read_text())
            (c,) = closes(runs, "c2-test-a")
            assert final["status"] == "cost cap reached" and "[stopped at a cost cap]" in final["verdict"] and final["exit_code"] == M.EXIT_COST_CAP
            assert c["exit_code"] == M.EXIT_COST_CAP and c["metered_spent_usd"] == pytest.approx(final["spent_usd"])
            spent_some += c["metered_spent_usd"] > 0                              # (a hit after some Stage-1 steps: the true spend is on the close line)
            assert c["recorded_usd"] == pytest.approx(c["metered_spent_usd"] + rig.cfg["caps_usd"]["unmetered_reserve"])
            assert C1.prior_paid_spend(C1.default_ledger(runs)) == pytest.approx(prior + c["recorded_usd"])      # the hold is released
        else:
            completed += 1
            assert code == M.EXIT_OK and len(steps) == -(-rig.cfg["train"]["sft_examples"] // rig.cfg["train"]["sft_batch"]), (cap, len(steps))
    assert capped >= 2 and completed >= 2 and spent_some >= 1                      # the sweep crossed the boundary both ways


def chk_a_refused_paid_run_never_loads_the_tokenizer(M, tmp, data_dir):
    rig = Rig(sub(tmp, "k"), data_dir, M=M)
    runs = sub(tmp, "w") / "runs"
    write_ledger(runs, 1.0)
    before = raw_tree(runs.parent)
    expired = M.FakeBackend()
    expired.checkpoint = {"found": False, "expires_at": None}
    assert rig.main(expired, paid=True, runs=runs) == M.EXIT_REFUSED and expired.codec_calls == 0 and expired.checkpoint_calls
    edited = M.FakeBackend()
    with stubbed_git(M, rig.cfg_path, show=lambda rel: (GYM / rel).read_bytes() + (b"#x" if rel == "c2_reward.py" else b"")):
        argv = ["--data-dir", str(data_dir), "--config", str(rig.cfg_path), "--paid", "--run-id", "c2-test-a", "--c1-checkpoint", "tinker://fake/weights/c1"]
        assert M.main(argv, backend=edited, environ=rig.env, cwd=rig.tmp, runs_dir=runs) == M.EXIT_REFUSED
    assert edited.codec_calls == 0 and edited.checkpoint_calls == []                # refused by provenance: no tokenizer, no SDK call
    assert raw_tree(runs.parent) == before
    ok = M.FakeBackend()                                                              # two-way: a clean run does load it, after the checks
    assert rig.main(ok, paid=True, runs=runs) == M.EXIT_OK and ok.codec_calls >= 1
    tiny = Rig(sub(tmp, "k2"), data_dir, M=M, caps_usd__rl_arm=0.001)               # the estimate refuses: that one needs the tokenizer
    nofit = M.FakeBackend()
    assert tiny.main(nofit, paid=True, runs=sub(tmp, "w2") / "runs") == M.EXIT_REFUSED and nofit.codec_calls >= 1


def _stat_tree(root):
    """Every name under `root` with its kind, size and modification time, never reading a file (a FIFO would block) and never failing on a folder it cannot list."""
    out = {}
    for base, dirs, files in os.walk(root):
        for n in dirs + files:
            q = Path(base) / n
            st = os.lstat(q)
            out[str(q.relative_to(root))] = (st.st_mode, st.st_size, st.st_mtime_ns)
    return out


def chk_a_ledger_problem_is_one_refusal_that_never_touches_the_run_folder_or_reads_the_ledger_again(M, tmp, data_dir):
    """Repair 20, finding 1. An unsearchable runs folder escaped `main` as a PermissionError at `run_dir.exists()`, and a symlink or FIFO ledger that `check_ledger_path` had
    refused was opened again by `ledger_run_ids` (a FIFO blocks forever). Now a ledger problem is ONE refusal line (exit 2, nothing written, no client call) and the run folder is not
    touched nor the ledger read again; and an OSError of the folder check on a healthy ledger is one refusal line too. A tripwire on `ledger_run_ids` and on `Path.exists` of the run
    folder makes the old order fail fast (never a hang)."""
    import contextlib
    import io
    import pathlib
    rig = Rig(sub(tmp, "lp"), data_dir, M=M)
    real_ids, real_exists = M.c1.ledger_run_ids, pathlib.Path.exists

    def ids_tripwire(*a, **k):
        raise AssertionError("the ledger was read again after the start checks refused it")

    def exists_tripwire(self, *a, **k):
        if self.name == "c2-test-a":
            raise AssertionError("the run folder was touched after the start checks refused the ledger")
        return real_exists(self, *a, **k)

    def exists_oserror(self, *a, **k):
        if self.name == "c2-test-a":
            raise PermissionError(13, "Permission denied")
        return real_exists(self, *a, **k)

    def unsearchable(runs):
        write_ledger(runs, 1.0)
        runs.chmod(0)

    def symlink_naming_the_id(runs):
        target = runs.parent / "elsewhere.jsonl"
        write_ledger(runs.parent / "other", 1.0, run_id="c2-test-a")
        C1.default_ledger(runs.parent / "other").rename(target)
        runs.mkdir(parents=True)
        C1.default_ledger(runs).symlink_to(target)

    def fifo(runs):
        runs.mkdir(parents=True)
        os.mkfifo(C1.default_ledger(runs))

    def healthy(runs):
        write_ledger(runs, 1.0)
    cases = [("an unsearchable runs folder", unsearchable, True, None), ("a ledger that is a symlink to a file naming the id", symlink_naming_the_id, True, None),
             ("a ledger that is a FIFO", fifo, True, None), ("a run-folder check that raises PermissionError on a healthy ledger", healthy, False, exists_oserror)]
    for n, (name, build, tripwires, patch_exists) in enumerate(cases):
        runs = sub(tmp, f"lp{n}") / "runs"
        build(runs)
        before = _stat_tree(runs.parent)
        backend = M.FakeBackend()
        out, err = io.StringIO(), io.StringIO()
        if tripwires:
            M.c1.ledger_run_ids = ids_tripwire
        pathlib.Path.exists = exists_tripwire if tripwires else patch_exists
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = _main_must_return(rig, backend, paid=True, runs=runs)
        finally:
            M.c1.ledger_run_ids, pathlib.Path.exists = real_ids, real_exists
            after = _stat_tree(runs.parent)                                      # (before the folder is made searchable again for the clean-up)
            runs.chmod(0o755)
        lines = [l for l in err.getvalue().splitlines() if l.strip()]
        assert code == M.EXIT_REFUSED and len(lines) == 1 and lines[0].startswith("refused: ") and "Traceback" not in err.getvalue(), (name, code, err.getvalue()[:300])
        assert all(c.isprintable() for c in lines[0]), name
        assert backend.call_log == [] and backend.codec_calls == 0 and backend.opened is False and out.getvalue() == "", name
        assert after == before and not (runs / "c2-test-a").exists(), name


def chk_each_arm_is_named_once(M, tmp, data_dir):
    """`--arms rl,rl` ran the RL arm twice on one meter (wasted spend until its cap). Each arm may be named once: a repeated one is one refusal (exit 2, no client), and the
    two valid lists still run."""
    import contextlib
    import io
    rig = Rig(sub(tmp, "ar"), data_dir, M=M)
    for arms in ("rl,rl", "control,control,rl", "rl,control,rl"):
        backend = M.FakeBackend()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = _main_must_return(rig, backend, "--arms", arms)
        lines = [l for l in err.getvalue().splitlines() if l.strip()]
        assert code == M.EXIT_REFUSED and len(lines) == 1 and "--arms" in lines[0] and backend.call_log == [] and not backend.opened, (arms, code, err.getvalue()[:200])
    for arms in ("rl", "control", "control,rl"):
        backend = M.FakeBackend()
        with contextlib.redirect_stdout(io.StringIO()):
            assert _main_must_return(rig, backend, "--arms", arms) == M.EXIT_OK, arms


def chk_c1s_close_evidence_reads_every_c2_folder_state_right(M, tmp, data_dir):
    """Repair 20, finding 5. C1's `close_evidence` (what `adopt-folder` books) sums every `kind == "cost"` line of metrics.jsonl (C2 wrote each one TWICE: from the arm meter and the run
    meter: 2x the spend), reads the reserve from final.json or prereg `caps` (C2 wrote neither, so it fell back to $0.25 for a real $0.50) and the cap from prereg `caps.cost_cap_usd`
    (C2 wrote `caps_usd`, so an incomplete folder was booked at C1's $25). For a paid fake run that ends clean, at a cost cap, failing at open, and for a folder killed before final.json
    (and before metrics.jsonl): the evidence equals the real close line where one was written, is never less than the real spend, and for the killed folders is the run's own $13."""
    import contextlib
    import io
    import shutil

    class OpenFails(M.FakeBackend):
        def open(self):
            raise RuntimeError("the first client call fails")

    def real_close(runs):
        (c,) = closes(runs, "c2-test-a")
        return c

    def evidence(runs):
        ev = M.c1.close_evidence(runs / "c2-test-a", "paid")
        assert ev is not None
        return ev

    # a clean run
    rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, "ev_clean", inflate=1)
    assert code == M.EXIT_OK
    c, ev = real_close(runs), evidence(runs)
    assert ev["recorded"] == pytest.approx(c["recorded_usd"]) and ev["metered"] == pytest.approx(c["metered_spent_usd"]) and ev["unmetered"] == pytest.approx(c["unmetered_reserve_usd"]), (ev, c)
    assert c["metered_spent_usd"] > 0.1                                                  # (a spend that a double count would show)
    assert M.c1._c0_evidence(runs / "c2-test-a") == "post_open"                           # (the plan says C1's C0-evidence rule counts a C2 folder: spend by presence)
    costs = [json.loads(l) for l in (runs / "c2-test-a" / "metrics.jsonl").read_text().splitlines() if '"kind": "cost"' in l]
    assert sum(r["usd"] for r in costs) == pytest.approx(c["metered_spent_usd"])         # each cost is ONE line
    prereg = json.loads((runs / "c2-test-a" / "prereg.json").read_text())
    final = json.loads((runs / "c2-test-a" / "final.json").read_text())
    assert prereg.get("caps") == {"cost_cap_usd": rig.cfg["caps_usd"]["total"], "unmetered_reserve_usd": rig.cfg["caps_usd"]["unmetered_reserve"]} and prereg.get("caps_usd") == rig.cfg["caps_usd"]
    assert final.get("unmetered_reserve_usd") == rig.cfg["caps_usd"]["unmetered_reserve"] and final.get("spent_usd") == pytest.approx(c["metered_spent_usd"])
    # the clean run's folder, killed before final.json, and again before metrics.jsonl: the whole run cap
    for name, drop in (("killed before final.json", ("final.json",)), ("killed before metrics.jsonl", ("final.json", "metrics.jsonl"))):
        killed = sub(tmp, "ev_killed_" + str(len(drop))) / "runs"
        shutil.copytree(runs, killed)
        for f in drop:
            (killed / "c2-test-a" / f).unlink()
        ev2 = M.c1.close_evidence(killed / "c2-test-a", "paid")
        assert ev2 is not None and ev2["recorded"] == pytest.approx(rig.cfg["caps_usd"]["total"]) and ev2["recorded"] >= c["recorded_usd"], (name, ev2)
    # a run that stopped at a cost cap
    rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, "ev_cap", inflate=10, caps_usd__rl_arm=0.43)
    assert code == M.EXIT_COST_CAP
    c, ev = real_close(runs), evidence(runs)
    assert ev["recorded"] == pytest.approx(c["recorded_usd"]) and ev["metered"] == pytest.approx(c["metered_spent_usd"]) and ev["unmetered"] == pytest.approx(c["unmetered_reserve_usd"]), (ev, c)
    # a run whose client failed at open: nothing metered, the real close is the reserve, $0.50 (not C1's $0.25 minimum)
    rig = Rig(sub(tmp, "ev_open"), data_dir, M=M)
    runs = sub(tmp, "ev_open") / "runs"
    write_ledger(runs, 1.0)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        code = _main_must_return(rig, OpenFails(), paid=True, runs=runs)
    assert code == M.EXIT_ERROR
    c, ev = real_close(runs), evidence(runs)
    assert c["recorded_usd"] == pytest.approx(rig.cfg["caps_usd"]["unmetered_reserve"]) and c["metered_spent_usd"] == 0.0
    assert ev["recorded"] == pytest.approx(c["recorded_usd"]) and ev["unmetered"] == pytest.approx(c["unmetered_reserve_usd"]) and ev["metered"] == 0.0, (ev, c)


def chk_the_stage1_sampler_save_trips_at_the_exact_boundary(M, tmp, data_dir):
    """Stage 1 charges its steps with the final-evaluation money R, then its two saves with R - 2 ck: with the arm cap exactly at the last step's spent + R the sampler save's
    sum rounds one ulp past the cap and the save CAN trip (as the control arm's does, `control_sampler_save_boundary`). The run must end there with the state saved and the
    sampler never saved unpaid; one ulp over the cap both are saved. (Neon's P1 swallowed this cap: Stage 1 saved the sampler unpaid and the run went on past the cap.)
    The state where it trips is searched for among the cost models of a fake client whose prompts grow by a factor after the open."""
    found = None
    for inflate in range(1, 40):
        tag = f"s1_{inflate}"
        rig = Rig(sub(tmp, tag + "u"), data_dir, M=M, train__sft_examples=6, train__sft_batch=3, train__checkpoint_usd=0.02)
        backend = M.FakeBackend(inflate_after_open=inflate)
        backend.open()
        ctx = rig.ctx(backend)
        M.run_stage1(ctx, "fake://c1")
        steps = [json.loads(l) for l in (rig.tmp / "metrics.jsonl").read_text().splitlines() if '"kind": "stage1_step"' in l]
        exact = steps[-1]["spent_usd"] + M.final_eval_cost(ctx, ctx.meters["stage1"])
        for off, cap in ((0, exact), (-1, math.nextafter(exact, 0.0)), (1, math.nextafter(exact, math.inf))):
            r2 = Rig(sub(tmp, f"{tag}c{off}"), data_dir, M=M, train__sft_examples=6, train__sft_batch=3, train__checkpoint_usd=0.02, caps_usd__stage1_sft=cap)
            b2 = M.FakeBackend(inflate_after_open=inflate)
            b2.open()
            c2 = r2.ctx(b2)
            try:
                M.run_stage1(c2, "fake://c1")
                tripped = False
            except M.c1.CostCapReached:
                tripped = True
            if tripped and b2.trainer.state_saves == ["c2-stage1"] and b2.trainer.sampler_saves == []:
                found = (inflate, off, cap)
                over = math.nextafter(cap, math.inf)
                r3 = Rig(sub(tmp, f"{tag}o"), data_dir, M=M, train__sft_examples=6, train__sft_batch=3, train__checkpoint_usd=0.02, caps_usd__stage1_sft=over)
                b3 = M.FakeBackend(inflate_after_open=inflate)
                b3.open()
                res = M.run_stage1(r3.ctx(b3), "fake://c1")
                assert b3.trainer.state_saves == ["c2-stage1"] and b3.trainer.sampler_saves == ["c2-stage1-sampler"] and res["sampler"], "one ulp over the cap both saves are made"
                break
        if found:
            break
    assert found, "no cost model of the fake client puts Stage 1's sampler save on the float boundary (the check cannot tell a swallowed cap)"


def chk_code_loaded_late_is_compared_with_head_too(M, tmp, data_dir):
    """C1's modules `pit_audit.py` and `kalshi_traps.py` are first imported while the Call-1 slice is built, AFTER the first two provenance scans: only the third scan, right before the
    reservation, can see an uncommitted edit of them. A fresh process is simulated by hiding the two files from the first two scans (they are loaded in this process already); an edit of
    either must still end in one refusal (exit 2) with nothing booked, nothing opened and every file as it was; the unedited code runs."""
    rig = Rig(sub(tmp, "ll"), data_dir, M=M)
    root = sub(tmp, "llw")
    runs = root / "runs"
    write_ledger(runs, 1.0)
    before = raw_tree(root)
    argv = ["--data-dir", str(data_dir), "--config", str(rig.cfg_path), "--paid", "--run-id", "c2-test-a", "--c1-checkpoint", "tinker://fake/weights/c1"]
    late = ("pit_audit.py", "kalshi_traps.py")
    real_files = M.loaded_repo_files
    scans = []

    def files_as_in_a_fresh_process(root_):
        scans.append(1)
        files = [f for f in real_files(root_) if Path(f).name not in late]
        return files if len(scans) <= 2 else sorted(set(files) | {str(M.HERE / n) for n in late})
    try:
        M.loaded_repo_files = files_as_in_a_fresh_process
        for name in late:
            del scans[:]

            def edited(rel, name=name):
                data = (GYM / rel).read_bytes()
                return data + b"\n# an uncommitted edit\n" if rel == name else data
            b = M.FakeBackend()
            with stubbed_git(M, rig.cfg_path, show=edited):
                code = M.main(argv, backend=b, environ=rig.env, cwd=rig.tmp, runs_dir=runs)
            assert code == M.EXIT_REFUSED and not b.opened and raw_tree(root) == before and len(scans) == 3, (name, code, len(scans))
        del scans[:]
        with stubbed_git(M, rig.cfg_path):
            assert M.main(argv, backend=M.FakeBackend(), environ=rig.env, cwd=rig.tmp, runs_dir=runs) == M.EXIT_OK and len(scans) == 3          # unedited: the third scan passes
    finally:
        M.loaded_repo_files = real_files


def chk_a_paid_run_without_a_run_id_is_refused(M, tmp, data_dir):
    """`--paid` without `--run-id` is one refusal (exit 2, no client call, nothing created); the same line with the id runs. (Other refusals mask a deleted check when --c1-checkpoint is missing too.)"""
    import contextlib
    import io
    rig = Rig(sub(tmp, "ni"), data_dir, M=M)
    root = sub(tmp, "niw")
    runs = root / "runs"
    write_ledger(runs, 1.0)
    before = raw_tree(root)
    argv = ["--data-dir", str(data_dir), "--config", str(rig.cfg_path), "--paid", "--c1-checkpoint", "tinker://fake/weights/c1"]
    b = M.FakeBackend()
    err = io.StringIO()
    with stubbed_git(M, rig.cfg_path), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
        try:
            code = M.main(argv, backend=b, environ=rig.env, cwd=rig.tmp, runs_dir=runs)
        except Exception as exc:  # noqa: BLE001
            raise AssertionError(f"main raised {type(exc).__name__} for a paid run without an id") from exc
    lines = [l for l in err.getvalue().splitlines() if l.strip()]
    assert code == M.EXIT_REFUSED and len(lines) == 1 and "--run-id" in lines[0] and b.call_log == [] and not b.opened and raw_tree(root) == before, (code, err.getvalue()[:200])


def chk_a_free_base_model_and_a_wrong_price_table_are_refused(M, tmp, data_dir):
    """A config naming the free model (with its zero prices: C1's guard counts such a run as $0.00) is refused as "not a paid model id"; a config whose prices disagree with C1's price
    table (valid numbers, so the estimate would price the run lower than the meter charges) is refused as such. One line each, exit 2, no client call; the committed prices run."""
    import contextlib
    import io
    free = dict(train__base_model=M.c1.FREE_MODEL, price_usd_per_mtok__prefill=0.0, price_usd_per_mtok__cached=0.0, price_usd_per_mtok__sample=0.0, price_usd_per_mtok__train=0.0)
    paid_price = M.c1.price_for(M.c1.PAID_MODEL)
    cases = (("free", free, "not a paid model id"), ("cheaper prices", dict(price_usd_per_mtok__prefill=paid_price.prefill / 2), "does not match C1's price table"))
    for n, (name, over, text) in enumerate(cases):
        rig = Rig(sub(tmp, f"fm{n}"), data_dir, M=M, **over)
        backend = M.FakeBackend()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = _main_must_return(rig, backend)
        lines = [l for l in err.getvalue().splitlines() if l.strip()]
        assert code == M.EXIT_REFUSED and len(lines) == 1 and text in lines[0].replace("\\x20", " ").replace("\\x27", "'") and backend.call_log == [] and not backend.opened, (name, code, err.getvalue()[:300])
    ok = Rig(sub(tmp, "fm_ok"), data_dir, M=M)
    with contextlib.redirect_stdout(io.StringIO()):
        assert _main_must_return(ok, M.FakeBackend()) == M.EXIT_OK


def _refusal_through_main(M, rig, *extra, backend=None, **kw):
    """(exit code, stderr lines, stdout, backend) of rig.main(...), an escaped exception being a failure of the check."""
    import contextlib
    import io
    backend = backend or M.FakeBackend()
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = _main_must_return(rig, backend, *extra, **kw)
    return code, [l for l in err.getvalue().splitlines() if l.strip()], out.getvalue(), backend


def chk_a_paid_run_needs_a_tinker_checkpoint_path(M, tmp, data_dir):
    """`--paid --run-id X` with no `--c1-checkpoint`, or one that is not a `tinker://` path, is one refusal at the start checks (exit 2, no client call, nothing created); the other
    refusals mask a deleted check when the id is missing too (P6)."""
    rig = Rig(sub(tmp, "ck"), data_dir, M=M)
    root = sub(tmp, "ckw")
    runs = root / "runs"
    write_ledger(runs, 1.0)
    before = raw_tree(root)
    for n, ckpt in enumerate((None, "http://not-tinker/state", "file:///etc/passwd", "")):
        argv = ["--data-dir", str(data_dir), "--config", str(rig.cfg_path), "--paid", "--run-id", f"c2-ck-{n}"] + (["--c1-checkpoint", ckpt] if ckpt is not None else [])
        b = M.FakeBackend()
        import contextlib
        import io
        err = io.StringIO()
        with stubbed_git(M, rig.cfg_path), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            try:
                code = M.main(argv, backend=b, environ=rig.env, cwd=rig.tmp, runs_dir=runs)
            except Exception as exc:  # noqa: BLE001
                raise AssertionError(f"main raised {type(exc).__name__} for the checkpoint {ckpt!r}") from exc
        lines = [l for l in err.getvalue().splitlines() if l.strip()]
        assert code == M.EXIT_REFUSED and len(lines) == 1 and "--c1-checkpoint" in lines[0] and b.call_log == [] and not b.opened and raw_tree(root) == before, (ckpt, code, err.getvalue()[:200])


def chk_an_estimate_over_a_cap_is_refused_though_the_real_items_fit(M, tmp, data_dir):
    """The estimate is checked against the caps BEFORE the data's own item lengths are (`worst_case_costs`): a run whose estimate does not fit an arm cap is refused as such, exit 2, named
    "the estimate does not fit the caps", before any client call or booking. Real code names the estimate; a mutant without that refusal either runs or is refused by the data's own size, with
    another message (P7). The RL arm's cap is lowered until the estimate no longer fits (the first of a few caps that makes the refusal)."""
    found = None
    for n, cap in enumerate((3.0, 1.5, 0.8, 0.4, 0.2, 0.1)):
        rig = Rig(sub(tmp, f"es{n}"), data_dir, M=M, caps_usd__rl_arm=cap)
        code, lines, out, backend = _refusal_through_main(M, rig)
        if code == M.EXIT_REFUSED:
            found = (cap, lines)
            break
        assert code == M.EXIT_OK, (cap, code, lines[:2])
    assert found, "no RL arm cap of the list made the estimate refuse"
    cap, lines = found
    assert len(lines) == 1 and "the estimate does not fit the caps" in lines[0] and not backend.opened and backend.call_log == [], (cap, lines)
    ok = Rig(sub(tmp, "es_ok"), data_dir, M=M)
    assert _refusal_through_main(M, ok)[0] == M.EXIT_OK                                           # the committed caps run


def chk_a_writable_heldout_file_and_a_tampered_split_are_refused(M, tmp, data_dir):
    """The locked held-out file must be read-only (P8), and train.jsonl, dev.jsonl and replay.jsonl must hash to the manifest's value (P9): each is one refusal (exit 2, no client call)
    from a copy of the data folder; the untouched copy runs."""
    import shutil
    rig = Rig(sub(tmp, "dt"), data_dir, M=M)
    for n, (name, damage, text) in enumerate((("a writable held-out file", lambda d: os.chmod(d / "heldout.LOCKED.jsonl", 0o644), "writable"),
                                              ("a tampered train.jsonl", lambda d: (d / "train.jsonl").write_text((d / "train.jsonl").read_text().replace('"question": "', '"question": "x', 1)), "train.jsonl does not match"),
                                              ("a tampered dev.jsonl", lambda d: (d / "dev.jsonl").write_text((d / "dev.jsonl").read_text().replace('"question": "', '"question": "x', 1)), "dev.jsonl does not match"),
                                              ("a tampered replay.jsonl", lambda d: (d / "replay.jsonl").write_text((d / "replay.jsonl").read_text().replace('"question": "', '"question": "x', 1)), "replay.jsonl does not match"))):
        d = sub(tmp, f"dt{n}") / "data"
        shutil.copytree(data_dir, d)
        damage(d)
        code, lines, out, backend = _refusal_through_main(M, rig, data_dir=d)
        assert code == M.EXIT_REFUSED and len(lines) == 1 and text in lines[0].replace("\\x20", " ") and backend.call_log == [] and not backend.opened, (name, code, lines[:2])
    d = sub(tmp, "dt_ok") / "data"
    shutil.copytree(data_dir, d)
    assert _refusal_through_main(M, rig, data_dir=d)[0] == M.EXIT_OK


def chk_a_prereg_changed_during_the_run_invalidates_it(M, tmp, data_dir):
    """prereg.json is registered before the client opens and its hash is kept; a run during which it changed ends with the verdict INVALID (P10). The first client call rewrites the file here."""
    class Tamper(M.FakeBackend):
        def open(self):
            f = tmp / "dt_run" / "runs" / "c2-test-a" / "prereg.json"
            f.write_text(f.read_text().replace('"paid": true', '"paid": false'))
            super().open()
    rig = Rig(sub(tmp, "pr"), data_dir, M=M)
    runs = sub(tmp, "dt_run") / "runs"
    write_ledger(runs, 1.0)
    code, lines, out, backend = _refusal_through_main(M, rig, backend=Tamper(), paid=True, runs=runs)
    final = json.loads((runs / "c2-test-a" / "final.json").read_text())
    assert final["verdict"] == "INVALID: prereg.json changed after it was registered", final["verdict"]
    clean = Rig(sub(tmp, "pr_ok"), data_dir, M=M)
    runs2 = sub(tmp, "pr_ok") / "runs"
    write_ledger(runs2, 1.0)
    assert _refusal_through_main(M, clean, paid=True, runs=runs2)[0] == M.EXIT_OK
    assert not json.loads((runs2 / "c2-test-a" / "final.json").read_text())["verdict"].startswith("INVALID")


def chk_a_preflight_window_of_zero_hours_is_refused(M, tmp, data_dir):
    """`preflight.c1_checkpoint_min_hours_left` may not be 0 (its range starts at 0, only `check_config` refuses it): a window of zero would let a paid run start on a checkpoint seconds from expiry (P11)."""
    rig = Rig(sub(tmp, "ph"), data_dir, M=M, preflight__c1_checkpoint_min_hours_left=0)
    code, lines, out, backend = _refusal_through_main(M, rig)
    assert code == M.EXIT_REFUSED and len(lines) == 1 and "must\\x20be\\x20above\\x200" in lines[0] and backend.call_log == [] and not backend.opened, (code, lines[:2])


def chk_the_checkpoint_count_budget_ends_a_run(M, tmp, data_dir):
    """`caps_usd.max_checkpoints` reaches the run's meter: a budget of 1 checkpoint ends the run at the second save with C1's `CheckpointBudgetExceeded` (an error, exit 1, named in the summary line),
    where the committed budget runs to the end (P12)."""
    import contextlib
    import io
    rig = Rig(sub(tmp, "mc"), data_dir, M=M, caps_usd__max_checkpoints=1)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = _main_must_return(rig, M.FakeBackend())
    assert code == M.EXIT_ERROR and "CheckpointBudgetExceeded" in out.getvalue(), (code, out.getvalue()[:200], err.getvalue()[:200])
    assert _refusal_through_main(M, Rig(sub(tmp, "mc_ok"), data_dir, M=M))[0] == M.EXIT_OK


def chk_the_second_provenance_scan_refuses_before_any_client_call(M, tmp, data_dir):
    """The paid run scans its code twice more after `main`'s scan (first thing in `_run`, before the one SDK call; and before the reservation). A file that changed after `main`'s scan, simulated by a
    second scan that finds a problem, is one refusal (exit 2) BEFORE the checkpoint listing and the tokenizer: no client call, nothing created (P13)."""
    rig = Rig(sub(tmp, "pv"), data_dir, M=M)
    root = sub(tmp, "pvw")
    runs = root / "runs"
    write_ledger(runs, 1.0)
    before = raw_tree(root)
    real, n = M.code_provenance, []

    def scan():
        n.append(1)
        out = real()
        return {**out, "problems": list(out["problems"]) + (["c2_train.py differs from the committed copy"] if len(n) == 2 else [])}
    M.code_provenance = scan
    try:
        code, lines, out, backend = _refusal_through_main(M, rig, paid=True, runs=runs)
    finally:
        M.code_provenance = real
    assert code == M.EXIT_REFUSED and len(lines) == 1 and "differs" in lines[0] and backend.call_log == [] and backend.codec_calls == 0 and not backend.opened, (code, lines[:2], backend.call_log[:2])
    assert raw_tree(root) == before and len(n) == 2


def chk_train_and_heldout_templates_may_not_overlap(M, tmp, data_dir):
    """A template that is in the train (or dev) split and in the held-out one is leakage: one refusal at the data load (exit 2, no client call); the untouched data runs (P14)."""
    heldout_template = json.loads(next(l for l in (Path(data_dir) / "heldout.LOCKED.jsonl").read_text().splitlines() if l.strip()))["template"]
    bad, _pin = _data_with_item_field(data_dir, sub(tmp, "tl"), "ov", "train.jsonl", "template", heldout_template)
    rig = Rig(sub(tmp, "tl_rig"), data_dir, M=M)
    code, lines, out, backend = _refusal_through_main(M, rig, data_dir=bad)
    assert code == M.EXIT_REFUSED and len(lines) == 1 and "templates overlap" in lines[0].replace("\\x20", " ") and backend.call_log == [] and not backend.opened, (code, lines[:2])
    assert _refusal_through_main(M, rig)[0] == M.EXIT_OK


def chk_the_worst_case_check_refuses_a_control_arm_over_its_cap(M, tmp, data_dir):
    """`worst_case_costs` (the data's own item lengths) is checked for the control arm too: seen through a control cap the data cannot meet, the run is one refusal ("the data's own size would pass a cap",
    control False), exit 2, before any booking or client call (P15). The estimate check comes first and sees the committed caps: only the worst case is given the small cap."""
    rig = Rig(sub(tmp, "wc"), data_dir, M=M)
    real = M.worst_case_costs

    def small_control_cap(cfg, data, codec, c1s):
        return real({**cfg, "caps_usd": {**cfg["caps_usd"], "control_arm": 0.001}}, data, codec, c1s)
    M.worst_case_costs = small_control_cap
    try:
        code, lines, out, backend = _refusal_through_main(M, rig)
    finally:
        M.worst_case_costs = real
    assert code == M.EXIT_REFUSED and len(lines) == 1 and "own size would pass a cap" in lines[0] and "'control': False" in lines[0].replace("\\x20", " ") and not backend.opened, (code, lines[:2])


def _capped_paid_run(M, tmp, data_dir, name, inflate=3, backend_kw=None, **over):
    import contextlib
    import io
    rig = Rig(sub(tmp, name), data_dir, M=M, **over)
    runs = sub(tmp, name) / "runs"
    write_ledger(runs, 1.0)
    prior = C1.prior_paid_spend(C1.default_ledger(runs))
    backend = M.FakeBackend(inflate_after_open=inflate, **(backend_kw or {}))        # prompts longer than planned: the cost model was wrong
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = rig.main(backend, paid=True, runs=runs)
    return rig, runs, backend, code, out.getvalue(), prior


def _kinds(run_dir):
    recs = [json.loads(l) for l in (run_dir / "metrics.jsonl").read_text().splitlines()]
    return [r.get("kind") for r in recs], {r["name"] for r in recs if r.get("kind") == "final_eval"}


def _cap_run_common(M, rig, runs, code, out, prior, stopped_at):
    assert code == M.EXIT_COST_CAP and "cost cap reached" in out
    final = json.loads((runs / "c2-test-a" / "final.json").read_text())
    (c,) = closes(runs, "c2-test-a")                                               # exactly one close line, with the true spend
    assert c["exit_code"] == M.EXIT_COST_CAP and c["metered_spent_usd"] == pytest.approx(final["spent_usd"]) and c["metered_spent_usd"] > 0
    assert c["recorded_usd"] == pytest.approx(c["metered_spent_usd"] + rig.cfg["caps_usd"]["unmetered_reserve"])
    assert C1.prior_paid_spend(C1.default_ledger(runs)) == pytest.approx(prior + c["recorded_usd"])      # the hold is released
    assert final["status"] == "cost cap reached" and final["stopped_at"] == stopped_at and f"COST CAP in {stopped_at}" in final["verdict"]
    assert "[stopped at a cost cap]" in final["verdict"] and final["exit_code"] == M.EXIT_COST_CAP
    assert final["stage1"] and final["stage1"]["steps"] > 0 and final["reference"]["heldout"]["n"] > 0     # what finished is reported with its numbers
    return final


def chk_a_cap_in_any_arm_ends_the_whole_run(M, tmp, data_dir):
    # a cap inside the RL arm: no RL final evaluation, no control arm, no control trainer, no later client call
    rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, "rl", inflate=10, caps_usd__rl_arm=0.43)
    final = _cap_run_common(M, rig, runs, code, out, prior, "rl")
    kinds, finals = _kinds(runs / "c2-test-a")
    assert finals == {"reference_stage1"} and "control_step" not in kinds and "rl_step" in kinds
    assert len(backend.started_from) == 2                                          # C1 state (Stage 1) and the Stage-1 state (RL): no control
    assert final["result"]["rl"]["stop"] == "cost_cap_reached" and final["final_evals"] == {}
    # a cap inside the control arm: the finished RL arm is reported, the control arm has no final evaluation, no saves
    rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, "control", inflate=6, caps_usd__control_arm=0.075)
    final = _cap_run_common(M, rig, runs, code, out, prior, "control")
    kinds, finals = _kinds(runs / "c2-test-a")
    assert finals == {"reference_stage1", "rl"} and "control_step" in kinds and len(backend.started_from) == 3
    assert set(final["final_evals"]) == {"rl"} and final["result"]["control"]["stop"] == "cost_cap_reached"
    assert backend.trainer.state_saves == [] and backend.trainer.sampler_saves == []          # the capped arm saved nothing


def chk_a_cap_inside_an_evaluation_reports_every_finished_stage(M, tmp, data_dir):
    real = M.final_eval
    for name, stopped, finished in (("reference_stage1", "reference_eval", ("stage1",)), ("rl", "rl_final_eval", ("stage1", "reference_eval"))):
        def capped(ctx, nm, sampler_path, meter, reference, name=name):
            if nm == name:
                raise M.c1.CostCapReached(f"the cap, inside the {nm} evaluation")
            return real(ctx, nm, sampler_path, meter, reference)
        M.final_eval = capped
        try:
            import contextlib
            import io
            rig = Rig(sub(tmp, stopped), data_dir, M=M)
            runs = sub(tmp, stopped) / "runs"
            write_ledger(runs, 1.0)
            prior = C1.prior_paid_spend(C1.default_ledger(runs))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = rig.main(M.FakeBackend(), paid=True, runs=runs)
        finally:
            M.final_eval = real
        assert code == M.EXIT_COST_CAP and "cost cap reached" in out.getvalue()
        final = json.loads((runs / "c2-test-a" / "final.json").read_text())
        assert final["stopped_at"] == stopped and f"COST CAP in {stopped}" in final["verdict"]
        assert final["stage1"] and final["stage1"]["steps"] > 0 and final["stage1"]["state"] and final["stage1"]["sampler"]
        assert (final["reference"] is not None) == ("reference_eval" in finished)
        if name == "rl":
            assert final["reference"]["heldout"]["balanced_accuracy"] is not None          # the finished evaluation's numbers are kept
            assert "rl" in final["result"], final["result"]                                   # the finished RL arm is reported
            assert final["result"]["rl"]["steps"] > 0 and final["result"]["rl"]["best"] and final["final_evals"] == {}
        assert "RL not run" not in final["verdict"] and "control not run" not in final["verdict"]
        (c,) = closes(runs, "c2-test-a")
        assert c["exit_code"] == M.EXIT_COST_CAP and C1.prior_paid_spend(C1.default_ledger(runs)) == pytest.approx(prior + c["recorded_usd"])


def _only_close_after(backend, last_call):
    """The client calls after `last_call` (a (kind, name-part) pair) are exactly [close]."""
    log = backend.call_log
    idx = max(i for i, c in enumerate(log) if c[0] == last_call[0] and last_call[1] in c[1])
    return [c[0] for c in log[idx + 1:]] == ["close"]


def chk_a_cap_inside_a_dev_eval_and_inside_the_control_final_eval(M, tmp, data_dir):
    """Unpatched code, a cost model that goes wrong mid-evaluation: prompts become thousands of times longer after the 3rd call of that evaluation's sampler."""
    # a dev eval (step 0 of the RL arm): the 4th item's charge is refused before its call
    rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, "dev", inflate=1,
                                                            backend_kw=dict(inflate_when=("c2-rl-step0000", 3, 30000)), caps_usd__rl_arm=0.43)
    final = _cap_run_common(M, rig, runs, code, out, prior, "rl")
    assert final["result"]["rl"]["steps"] == 0 and final["final_evals"] == {}
    assert sum(1 for c in backend.call_log if c == ("submit", "fake://sampler/c2-rl-step0000")) == 3      # three calls, never the 4th
    assert _only_close_after(backend, ("submit", "c2-rl-step0000")) and backend.call_log[-1][0] == "close"
    assert [l for l in out.splitlines() if l.strip() == "cost cap reached"] == ["cost cap reached"]        # printed once
    # the control arm's FINAL evaluation (the arm itself finished): the RL arm is reported, the control arm has no result of its own
    rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, "cfinal", inflate=1,
                                                            backend_kw=dict(inflate_when=("c2-control-sampler", 3, 200000)))
    final = _cap_run_common(M, rig, runs, code, out, prior, "control_final_eval")
    assert set(final["final_evals"]) == {"rl"} and final["result"]["control"]["steps"] > 0
    assert sum(1 for c in backend.call_log if c == ("submit", "fake://sampler/c2-control-sampler")) == 3
    assert _only_close_after(backend, ("submit", "c2-control-sampler")) and backend.call_log[-1][0] == "close"
    assert [l for l in out.splitlines() if l.strip() == "cost cap reached"] == ["cost cap reached"]


def chk_one_long_prompt_trips_the_cap_and_later_costs_would_fit(M, tmp, data_dir):
    """The cost goes back down after the cap trips (one long prompt, then normal ones): a swallowed cap would let the run carry on and finish."""
    rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, "burstdev", inflate=1,
                                                            backend_kw=dict(burst_when=("c2-rl-step0000", 3, 30000)), caps_usd__rl_arm=0.43)
    final = _cap_run_common(M, rig, runs, code, out, prior, "rl")
    assert final["stopped_in"] == "dev_eval" and final["result"]["rl"]["steps"] == 0 and final["final_evals"] == {}
    assert sum(1 for c in backend.call_log if c == ("submit", "fake://sampler/c2-rl-step0000")) == 3
    assert _only_close_after(backend, ("submit", "c2-rl-step0000"))                    # no later submit, scorer, sampler or save: only close
    rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, "burstcf", inflate=1,
                                                            backend_kw=dict(burst_when=("c2-control-sampler", 3, 200000)))
    final = _cap_run_common(M, rig, runs, code, out, prior, "control_final_eval")
    assert set(final["final_evals"]) == {"rl"} and final["result"]["control"]["steps"] > 0
    assert sum(1 for c in backend.call_log if c == ("submit", "fake://sampler/c2-control-sampler")) == 3
    assert _only_close_after(backend, ("submit", "c2-control-sampler"))


def chk_the_control_sampler_save_ends_a_paid_run_at_the_exact_boundary(M, tmp, data_dir):
    """Through main: a paid run whose control arm cap is exactly the last control step's requirement ends in `control_sampler_save` (exit 3, one close
    line, hold released), the state saved and the sampler never saved unpaid; one ulp over the cap it completes. (The prompts grow after the estimate was made,
    so that the exact requirement is above the estimate the run was admitted on: with a correct cost model this state is out of reach of main.)"""
    seen = {}
    orig = M.run_control

    def spy(ctx, stage1):
        seen["ctx"] = ctx
        return orig(ctx, stage1)
    kw = dict(train__checkpoint_usd=0.02, control__steps=2, control__batch=6, train__rl_max_steps=2)
    M.run_control = spy
    try:
        rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, "bm_u", inflate=6, **kw)
    finally:
        M.run_control = orig
    assert code == M.EXIT_OK
    ctx = seen["ctx"]
    steps = [json.loads(l) for l in (runs / "c2-test-a" / "metrics.jsonl").read_text().splitlines() if '"kind": "control_step"' in l]
    exact = steps[-1]["spent_usd"] + M.final_eval_cost(ctx, ctx.meters["control"])
    rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, "bm_x", inflate=6, caps_usd__control_arm=exact, **kw)
    final = _cap_run_common(M, rig, runs, code, out, prior, "control")
    assert final["stopped_in"] == "control_sampler_save" and final["result"]["control"]["steps"] == 2 and set(final["final_evals"]) == {"rl"}
    assert backend.trainer.state_saves == ["c2-control"] and backend.trainer.sampler_saves == []      # the sampler save was never made unpaid
    assert backend.call_log[-1][0] == "close" and _only_close_after(backend, ("save_state", "c2-control"))
    rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, "bm_o", inflate=6, caps_usd__control_arm=math.nextafter(exact, math.inf), **kw)
    assert code == M.EXIT_OK and backend.trainer.sampler_saves == ["c2-control-sampler"]


# ---- a config or a data file of the wrong shape is one refusal, before anything is reserved, opened or run

def _bad_configs(cfg):
    def mut(f):
        c = copy.deepcopy(cfg)
        f(c)
        return c
    return {
        "checkpoint_usd is a string": (mut(lambda c: c["train"].__setitem__("checkpoint_usd", "0.02")), "train.checkpoint_usd"),
        "caps_usd.total is a string": (mut(lambda c: c["caps_usd"].__setitem__("total", "13.0")), "caps_usd.total"),
        "caps_usd.rl_arm is null": (mut(lambda c: c["caps_usd"].__setitem__("rl_arm", None)), "caps_usd.rl_arm"),
        "gates is a list": (mut(lambda c: c.__setitem__("gates", [1, 2])), "gates"),
        "train is a list": (mut(lambda c: c.__setitem__("train", [])), "train"),
        "reward is a string": (mut(lambda c: c.__setitem__("reward", "x")), "reward"),
        "price table is null": (mut(lambda c: c.__setitem__("price_usd_per_mtok", None)), "price_usd_per_mtok"),
        "base_model is a number": (mut(lambda c: c["train"].__setitem__("base_model", 7)), "train.base_model"),
        "group_size is a bool": (mut(lambda c: c["train"].__setitem__("group_size", True)), "train.group_size"),
        "group_size is a float": (mut(lambda c: c["train"].__setitem__("group_size", 6.5)), "train.group_size"),
        "p grid is a string": (mut(lambda c: c["gates"].__setitem__("constant_p_grid", "0.5")), "gates.constant_p_grid"),
        "p grid holds a string": (mut(lambda c: c["gates"].__setitem__("constant_p_grid", [0.5, "x"])), "gates.constant_p_grid"),
        "heldout_pin.sha256 is a number": (mut(lambda c: c["heldout_pin"].__setitem__("sha256", 5)), "heldout_pin.sha256"),
        "preflight is a list": (mut(lambda c: c.__setitem__("preflight", [12])), "preflight"),
        "a section is missing": (mut(lambda c: c.pop("control")), "control"),
        "a key is missing": (mut(lambda c: c["train"].pop("lr_rl")), "train.lr_rl"),
        "the top level is a list": ([1, 2, 3], "root"),
        "the top level is a string": ("config", "root"),
        "the top level is null": (None, "root"),
    }


def _write_bad_data(data_dir, tmp, which):
    """A copy of the data folder in which one file has the wrong shape (its manifest hash updated, so only the shape is wrong), and the held-out pin if it changed."""
    import shutil
    out = Path(tmp) / f"data_{which}"
    shutil.copytree(data_dir, out)
    man = json.loads((out / "manifest.json").read_text())
    heldout = out / T.HELDOUT_NAME

    def rewrite(name, f):
        path = out / name
        path.chmod(0o644)
        lines = [l for l in path.read_text().splitlines() if l.strip()]
        path.write_text("\n".join(f(lines)) + "\n")
        man["files"][name]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest() if name != T.HELDOUT_NAME else T._sha(path.read_text(encoding="utf-8"))
        if name == T.HELDOUT_NAME:
            path.chmod(0o444)
    first = lambda lines: [json.dumps([1, 2])] + lines[1:]
    bad_item = lambda key, value: (lambda lines: [json.dumps({**json.loads(lines[0]), key: value})] + lines[1:])
    if which == "train line is a list":
        rewrite("train.jsonl", first)
    elif which == "dev line is a string":
        rewrite("dev.jsonl", lambda lines: [json.dumps("x")] + lines[1:])
    elif which == "held-out line is a list":
        rewrite(T.HELDOUT_NAME, first)
    elif which == "replay line is null":
        rewrite("replay.jsonl", lambda lines: ["null"] + lines[1:])
    elif which == "train template is a list (unhashable)":
        rewrite("train.jsonl", bad_item("template", ["a"]))
    elif which == "train truth is a number":
        rewrite("train.jsonl", bad_item("truth", 3))
    elif which == "held-out question is null":
        rewrite(T.HELDOUT_NAME, bad_item("question", None))
    elif which == "replay choices is a string":
        rewrite("replay.jsonl", bad_item("choices", "abc"))
    elif which == "replay answer is not a label":
        rewrite("replay.jsonl", bad_item("answer", "no-such-label"))
    elif which == "manifest is a list":
        (out / "manifest.json").write_text(json.dumps([1, 2]))
        return out, None
    elif which == "manifest files is a list":
        man["files"] = []
    elif which == "manifest entry is a list":
        man["files"]["train.jsonl"] = [1]
    elif which == "manifest sha256 is a number":
        man["files"]["dev.jsonl"] = {"sha256": 12, "items": 1}
    elif which == "manifest is a string":
        (out / "manifest.json").write_text(json.dumps("m"))
        return out, None
    else:
        raise AssertionError(which)
    (out / "manifest.json").write_text(json.dumps(man))
    return out, man["files"][T.HELDOUT_NAME]["sha256"] if isinstance(man["files"], dict) and isinstance(man["files"].get(T.HELDOUT_NAME), dict) else None


DATA_SHAPES = ("train line is a list", "dev line is a string", "held-out line is a list", "replay line is null", "train template is a list (unhashable)",
               "train truth is a number", "held-out question is null", "replay choices is a string", "replay answer is not a label",
               "manifest is a list", "manifest is a string", "manifest files is a list", "manifest entry is a list", "manifest sha256 is a number")


DROP = object()                                                  # "the key is missing"


def _data_with_item_field(data_dir, tmp, tag, filename, key, value, truth=None, empty=False):
    """A copy of the data folder in which the first item of `filename` (the first with this truth, if given) has `key` set to `value` (or removed:
    DROP), or the whole file is emptied; the manifest hash follows the file, and the held-out pin if that file is the held-out one."""
    import shutil
    out = Path(tmp) / f"data_{tag}"
    shutil.copytree(data_dir, out)
    man = json.loads((out / "manifest.json").read_text())
    path = out / filename
    path.chmod(0o644)
    lines = [l for l in path.read_text().splitlines() if l.strip()]
    if empty:
        lines = []
    else:
        i = next(n for n, l in enumerate(lines) if truth is None or json.loads(l)["truth"] == truth)
        rec = json.loads(lines[i])
        if value is DROP:
            rec.pop(key, None)
        else:
            rec[key] = value(rec) if callable(value) else value                         # (a function of the item: a value wrong in a way its other fields make hard to see)
        lines[i] = json.dumps(rec)
    path.write_text("".join(l + "\n" for l in lines))
    sha = T._sha(path.read_text(encoding="utf-8")) if filename == T.HELDOUT_NAME else hashlib.sha256(path.read_bytes()).hexdigest()
    man["files"][filename]["sha256"] = sha
    (out / "manifest.json").write_text(json.dumps(man))
    if filename == T.HELDOUT_NAME:
        path.chmod(0o444)
    return out, (sha if filename == T.HELDOUT_NAME else None)


_BAD_TEXT = (5, None, "", ["a"], {"a": 1}, True, "a\ud800b")                  # (the last: a lone surrogate, which no UTF-8 encode survives)
# every field the prompt, the grader, the codec and the evaluation read, with values of the wrong kind for it (and the truth of the item it is set on)
AUDIT_FIELD_CASES = {
    "id": (None, _BAD_TEXT + (DROP,)), "split": (None, _BAD_TEXT + (DROP,)), "template": (None, _BAD_TEXT + (DROP,)), "family": (None, _BAD_TEXT + (DROP,)),
    "question": (None, _BAD_TEXT + (" ", DROP)), "truth": (None, (5, None, "maybe", "leak", ["LEAK"], DROP)),
    "leaky_line": ("LEAK", (5, ["x"], {"a": 1}, True, "", "   ", None, DROP)),            # a LEAK item's evidence line: the grader calls `.strip()` on it
}
REPLAY_FIELD_CASES = {
    "id": _BAD_TEXT + (DROP,), "split": _BAD_TEXT + (DROP,), "family": _BAD_TEXT + (DROP,), "question": _BAD_TEXT + (" ", DROP), "answer": _BAD_TEXT + ("no-such-label", DROP),
    "choices": ("abc", 5, None, [], [["A"]], [["A", "x"]], [["A", "x"], ["A", "y"]], [["A", 5], ["B", "y"]], [[5, "x"], ["B", "y"]], [["A", "x", "z"], ["B", "y"]],
                [["", "x"], ["B", "y"]], [[f"L{n}", "d"] for n in range(27)],
                lambda r: [c + ["z"] for c in r["choices"]], lambda r: [[c[0]] for c in r["choices"]], lambda r: [{"label": c[0]} for c in r["choices"]],
                lambda r: [[c[0], 5] for c in r["choices"]], lambda r: [[c[0], "d\ud800"] for c in r["choices"]], lambda r: [[c[0], "d" * 601] for c in r["choices"]],
                lambda r: [["l" * 101, c[1]] for c in r["choices"]], DROP),
}
# keys the code reads off an item that are not item fields to validate (with the reason)
NOT_ITEM_FIELDS: dict = {}                                       # (none: every key the trainer reads off an item is an item field with a case above)


def _item_keys_read():
    """Every string key read off an item (a variable named i, it or item) in c2_reward, c2_train and c2_tasks.build_prompt, by AST."""
    import ast
    keys = set()
    for path, only in ((GYM / "c2_reward.py", None), (GYM / "c2_train.py", None), (GYM / "c2_tasks.py", "build_prompt")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        nodes = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == only] if only else [tree]
        for root in nodes:
            for n in ast.walk(root):
                if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name) and n.value.id in ("i", "it", "item") \
                        and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str):
                    keys.add(n.slice.value)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" and isinstance(n.func.value, ast.Name) \
                        and n.func.value.id in ("i", "it", "item", "row") and n.args and isinstance(n.args[0], ast.Constant):
                    keys.add(n.args[0].value)
    return keys


def chk_a_wrong_kind_in_any_item_field_is_refused_before_any_client_call(M, tmp, data_dir):
    import contextlib
    import io
    rig = Rig(sub(tmp, "fld"), data_dir, M=M)
    good = rig.cfg

    def run(bad_dir, pin, paid, mention):
        cfg = copy.deepcopy(good)
        if pin:
            cfg["heldout_pin"]["sha256"] = pin
        path = bad_dir / "cfg.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        runs = sub(tmp, f"fw{n_run[0]}") / "runs"
        write_ledger(runs, 1.0)
        before = raw_tree(runs.parent)
        backend = M.FakeBackend()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = _main_must_return(rig, backend, paid=paid, runs=runs, config=path, data_dir=bad_dir)
        _one_refusal(M, rig, code, out.getvalue(), err.getvalue(), backend, runs if paid else None, before if paid else None, mention)
    n_run = [0]
    for filename in ("train.jsonl", "dev.jsonl", T.HELDOUT_NAME):
        for key, (truth, wrongs) in AUDIT_FIELD_CASES.items():
            for k, wrong in enumerate(list(wrongs) + (["x" * (M._FIELD_MAX[key] + 1)] if key in M._FIELD_MAX else [])):               # (and one text just over its length bound)
                n_run[0] += 1
                bad_dir, pin = _data_with_item_field(data_dir, sub(tmp, "fd"), f"{n_run[0]}", filename, key, wrong, truth)
                run(bad_dir, pin, paid=k == 0, mention=(key,))                                # dry for every wrong value, paid for the first of each field; the message names the field
                shutil_rmtree(bad_dir)
    for key, wrongs in REPLAY_FIELD_CASES.items():
        for k, wrong in enumerate(list(wrongs) + (["x" * (M._FIELD_MAX[key] + 1)] if key in M._FIELD_MAX else [])):
            n_run[0] += 1
            bad_dir, pin = _data_with_item_field(data_dir, sub(tmp, "fd"), f"{n_run[0]}", "replay.jsonl", key, wrong)
            run(bad_dir, pin, paid=k == 0, mention=(key, "decision\\x20check"))     # (a wrong choice list or answer may be named by C1's own decision check)
            shutil_rmtree(bad_dir)
    for filename in ("train.jsonl", "dev.jsonl", T.HELDOUT_NAME, "replay.jsonl"):             # an empty split divides by zero later: refused now
        n_run[0] += 1
        bad_dir, pin = _data_with_item_field(data_dir, sub(tmp, "fd"), f"{n_run[0]}", filename, "id", "x", empty=True)
        run(bad_dir, pin, paid=True, mention="has\\x20no\\x20items")
        shutil_rmtree(bad_dir)
    n_run[0] += 1                                                                              # a 50-megabyte question (it used to pass validation)
    bad_dir, pin = _data_with_item_field(data_dir, sub(tmp, "fd"), f"{n_run[0]}", "train.jsonl", "question", "q" * (PLAN_TEST_CONSTANTS["oversized_question_mb"] * 1_000_000))
    run(bad_dir, pin, paid=True, mention="question")
    shutil_rmtree(bad_dir)
    n_run[0] += 1                                                                              # the dev file holding items whose split says train
    bad_dir, pin = _data_with_item_field(data_dir, sub(tmp, "fd"), f"{n_run[0]}", "dev.jsonl", "split", "train")
    run(bad_dir, pin, paid=True, mention="wrong\\x20split")
    shutil_rmtree(bad_dir)
    first_replay_id = json.loads(next(l for l in (Path(data_dir) / "replay.jsonl").read_text().splitlines() if l.strip()))["id"]
    n_run[0] += 1                                                                              # two replay items with one id: the replay file's SECOND item gets the first's id
    bad_dir, pin = _data_with_item_field(data_dir, sub(tmp, "fd"), f"{n_run[0]}", "replay.jsonl", "id", first_replay_id)
    lines = [l for l in (bad_dir / "replay.jsonl").read_text().splitlines() if l.strip()]
    rec = json.loads(lines[1])
    rec["id"] = first_replay_id
    lines[1] = json.dumps(rec)
    (bad_dir / "replay.jsonl").write_text("".join(l + "\n" for l in lines))
    man = json.loads((bad_dir / "manifest.json").read_text())
    man["files"]["replay.jsonl"]["sha256"] = hashlib.sha256((bad_dir / "replay.jsonl").read_bytes()).hexdigest()
    (bad_dir / "manifest.json").write_text(json.dumps(man))
    run(bad_dir, pin, paid=True, mention="unique")
    shutil_rmtree(bad_dir)
    first_train_id = json.loads(next(l for l in (Path(data_dir) / "train.jsonl").read_text().splitlines() if l.strip()))["id"]
    n_run[0] += 1
    bad_dir, pin = _data_with_item_field(data_dir, sub(tmp, "fd"), f"{n_run[0]}", "dev.jsonl", "id", first_train_id)       # one id in two places
    run(bad_dir, pin, paid=True, mention="unique")
    shutil_rmtree(bad_dir)
    ok = M.FakeBackend()                                                                       # two-way: the untouched data runs
    assert _main_must_return(rig, ok, config=rig.cfg_path) == M.EXIT_OK


def shutil_rmtree(path):
    import shutil
    for p in Path(path).rglob("*"):
        if p.is_file():
            p.chmod(0o644)
    shutil.rmtree(path, ignore_errors=True)


def test_every_item_field_the_code_reads_has_a_wrong_kind_case_and_every_case_is_refused(tmp_path, built):
    read = _item_keys_read()
    covered = set(AUDIT_FIELD_CASES) | set(REPLAY_FIELD_CASES) | set(NOT_ITEM_FIELDS)
    assert read <= covered, sorted(read - covered)                                             # a field the code starts reading must get a case
    assert {"truth", "leaky_line", "question", "id", "family", "split", "template", "choices", "answer"} <= read
    assert all(len(r) > 12 for r in NOT_ITEM_FIELDS.values())
    chk_a_wrong_kind_in_any_item_field_is_refused_before_any_client_call(TR, tmp_path, built[0])


COUNT_KEYS = (("train", "eval_every"), ("train", "sampler_refresh_every"), ("train", "max_tokens"), ("train", "rl_max_steps"), ("train", "prompts_per_step"),
              ("train", "sft_examples"), ("train", "sft_batch"), ("train", "dev_n"), ("train", "early_stop_patience"), ("train", "replay_per_step"),
              ("train", "state_ttl_hours"), ("control", "steps"), ("control", "batch"), ("caps_usd", "max_checkpoints"), ("forgetting_eval", "eval_n"))


def chk_a_config_value_below_its_minimum_is_one_refusal(M, tmp, data_dir):
    """eval_every 0 divides by zero in the loop, max_tokens below 1 makes empty answers, control.steps 0 makes no control arm: each of them (and the
    other counts the run divides by or loops over) is refused by `check_config` as exit 2 with one line, dry and paid, before anything is reserved."""
    import contextlib
    import io
    rig = Rig(sub(tmp, "min"), data_dir, M=M)
    n = 0
    minima = [(sec, key, M._CONFIG_RANGES[f"{sec}.{key}"][0]) for sec, key in COUNT_KEYS]
    for sec, key, lowest in minima:
        for value in (lowest - 1, lowest - 1000, -7):
            cfg = copy.deepcopy(rig.cfg)
            cfg[sec][key] = value
            path = sub(tmp, "min") / f"c{n}.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            for paid in (False, True):
                n += 1
                runs = sub(tmp, f"mw{n}") / "runs"
                write_ledger(runs, 1.0)
                before = raw_tree(runs.parent)
                backend = M.FakeBackend()
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = _main_must_return(rig, backend, paid=paid, runs=runs, config=path)
                _one_refusal(M, rig, code, out.getvalue(), err.getvalue(), backend, runs if paid else None, before if paid else None, f"{sec}.{key}")
    assert all(low >= 0 for _, _, low in minima) and {(a, b) for a, b, _ in minima} >= {("train", "eval_every"), ("train", "max_tokens"), ("control", "steps"), ("caps_usd", "max_checkpoints")}
    for sec, key, lowest in minima:                                                  # two-way: exactly the minimum is never what is refused
        edge = copy.deepcopy(rig.cfg)
        edge[sec][key] = lowest
        try:
            M.check_config(edge)
        except ValueError as exc:
            assert "must be between" not in str(exc) or f"{sec}.{key} " not in str(exc), (sec, key, str(exc))                      # (another rule may refuse the combination, never the minimum itself)


def chk_the_run_cap_check_in_require_is_implied_by_the_arm_caps(M, tmp=None, data_dir=None):
    """`GuardedMeter.require` checks the arm cap and the run cap. Under `check_config` (the arm caps plus the unmetered reserve fit the total, so
    the run cap is at least the sum of the arm caps) the run check can never be the one that trips: every charge goes to exactly one arm, so the run
    meter's spend is the sum of the arms' spends, and an arm that passes its own cap leaves the sum under the sum of the caps. A mutant that drops
    the run check is therefore equivalent (N10); one that drops the ARM check is not (N11). Shown on sampled states, the outcomes of the module under
    test and of the real trainer must agree wherever the caps obey `check_config`'s inequality (exact decimal arithmetic, one micro-dollar of slack, no tolerance); and the check is
    shown to be needed when that inequality is broken (outcomes then differ)."""
    import random
    price = C1.price_for(C1.PAID_MODEL)
    rng = random.Random(10)

    def outcome(mod, ck, caps, run_cap, spents, j, x, reserve):
        run = mod.c1.CostMeter(mod.c1.price_for(mod.c1.PAID_MODEL), run_cap, checkpoint_usd=ck)
        arms = [mod.c1.CostMeter(mod.c1.price_for(mod.c1.PAID_MODEL), cap, checkpoint_usd=ck) for cap in caps]
        for a, sp in zip(arms, spents):
            a.spent = sp
        run.spent = sum(spents)
        try:
            mod.GuardedMeter(run, arms[j]).require(x, reserve)
            return True
        except mod.c1.CostCapReached:
            return False
    differ_valid = differ_broken = 0
    for n in range(PLAN_TEST_CONSTANTS["run_cap_samples"]):
        caps = [rng.choice((0.8, 9.0, 1.9, rng.uniform(0.01, 3))) for _ in range(3)]
        unmetered = rng.choice((0.25, 0.5, 0.9))
        slack = rng.choice((1e-6, 1e-6, 0.01, 0.8, rng.uniform(1e-6, 1.0)))             # (check_config now leaves at least one micro-dollar, exactly)
        run_cap = sum(caps) + slack                                                       # run cap = total - unmetered >= the sum of the arm caps
        j = rng.randrange(3)
        spents = [rng.uniform(0, caps[i]) if i < j else (rng.uniform(0, caps[i]) if i == j else 0.0) for i in range(3)]
        if rng.random() < 0.3:
            spents[j] = max(0.0, caps[j] - rng.choice((0.0, 1e-12, 1e-6, 0.01)))          # near the arm's own cap
        if rng.random() < 0.3:
            for i in range(j):
                spents[i] = caps[i]                                                       # the earlier arms spent their whole caps
        x, reserve = rng.choice((0.0, 0.001, rng.uniform(0, 0.5))), rng.uniform(0, 0.6)
        got = outcome(M, 0.02, caps, run_cap, spents, j, x, reserve)
        want = outcome(TR, 0.02, caps, run_cap, spents, j, x, reserve)
        differ_valid += got != want
        if n % 3 == 0:                                                                    # the invariant broken: the run cap below the arm caps' sum
            broken = sum(caps) * rng.uniform(0.3, 0.9)
            differ_broken += outcome(M, 0.02, caps, broken, spents, j, x, reserve) != outcome(TR, 0.02, caps, broken, spents, j, x, reserve)
    assert differ_valid == 0, differ_valid
    if M is TR:
        arm_only = lambda caps, spents, j, x, reserve: spents[j] + x + reserve <= caps[j]
        broken_cases = 0
        for n in range(3000):                                                             # with the invariant broken the arm-only rule really does differ from the real one
            caps = [rng.uniform(0.5, 3) for _ in range(3)]
            run_cap = sum(caps) * 0.5
            spents = [rng.uniform(0, c) for c in caps]
            j = rng.randrange(3)
            x, reserve = rng.uniform(0, 0.5), rng.uniform(0, 0.5)
            broken_cases += arm_only(caps, spents, j, x, reserve) != outcome(TR, 0.02, caps, run_cap, spents, j, x, reserve)
        assert broken_cases > 100


def chk_a_partial_ledger_write_exits_4_with_one_escaped_line(M, tmp, data_dir):
    """C1's ledger now says when it changed something and then failed (`LedgerPartial`, exit 4: PARTLY DONE, not a refusal). C2 books and closes through
    the same functions, so it must say the same: (1) the reservation appended but its backup or pin refresh failed: exit 4, one escaped line, the reservation
    stays in the ledger (it counts its whole cap), no folder, no client; (2) the close line appended but its backup or pin refresh failed: the ledger is
    complete, the run's own result stands (final.json keeps its verdict and exit code, `ledger_partial` is set), the client is closed with the run's status,
    one escaped line, exit 4."""
    import contextlib
    import io
    boom_text = "a b\nrm -rf /tmp/x\x1b[31m"
    rig = Rig(sub(tmp, "pl"), data_dir, M=M)
    # (1) the reservation: update_pin fails after the reserve line is appended
    real_update = M.c1.update_pin

    def failing_pin(ledger):
        raise ValueError(boom_text)
    runs = sub(tmp, "pl1") / "runs"
    write_ledger(runs, 1.0)
    prior = C1.prior_paid_spend(C1.default_ledger(runs))
    M.c1.update_pin = failing_pin
    try:
        backend = M.FakeBackend()
        code, err = _stderr_of(lambda: _main_must_return(rig, backend, paid=True, runs=runs))
    finally:
        M.c1.update_pin = real_update
    lines = [l for l in err.splitlines() if l.strip()]
    assert code == M.EXIT_PARTIAL, (code, err[:300])
    assert len(lines) == 1 and lines[0].startswith("PARTLY DONE (not a refusal of nothing): the reservation for run c2-test-a WAS appended"), lines
    assert all(c.isprintable() for c in lines[0]) and "a b" not in lines[0] and "\x1b" not in lines[0] and "rm -rf" not in lines[0]
    assert backend.opened is False and [c for c in backend.call_log if c[0] != "checkpoint_status"] == [] and not (runs / "c2-test-a").exists()   # (the read-only preflight was made, nothing else)
    led = C1.default_ledger(runs).read_text()
    assert '"run_id": "c2-test-a"' in led and '"event": "reserve"' in led and '"event": "close"' not in led.split('"c2-test-a"', 1)[1]
    assert C1.prior_paid_spend(C1.default_ledger(runs)) == pytest.approx(prior + rig.cfg["caps_usd"]["total"])         # the whole cap is counted
    # (2) the close: the second backup (the close line's) fails after the close line is appended
    real_backup = M.c1.backup_ledger
    calls = []

    def backup_fails_on_close(ledger):
        calls.append(1)
        lines = Path(ledger).read_text().splitlines()
        if any('"event": "close"' in l and '"run_id": "c2-test-a"' in l for l in lines):          # the close line of THIS run is in: its backup fails
            raise ValueError(boom_text)
        return real_backup(ledger)
    runs2 = sub(tmp, "pl2") / "runs"
    write_ledger(runs2, 1.0)
    statuses = []
    orig_close = M.FakeBackend.close
    M.FakeBackend.close = lambda self, status: (statuses.append(status), orig_close(self, status))[1]
    M.c1.backup_ledger = backup_fails_on_close
    try:
        code2, err2 = _stderr_of(lambda: _main_must_return(rig, M.FakeBackend(), paid=True, runs=runs2))
    finally:
        M.c1.backup_ledger = real_backup
        M.FakeBackend.close = orig_close
    lines2 = [l for l in err2.splitlines() if l.strip()]
    assert code2 == M.EXIT_PARTIAL and len(lines2) == 1 and lines2[0].startswith("PARTLY DONE (not a refusal of nothing): the close line WAS appended"), (code2, err2[:300])
    assert all(c.isprintable() for c in lines2[0]) and "a b" not in lines2[0] and "rm -rf" not in lines2[0]
    (c,) = closes(runs2, "c2-test-a")
    assert c["exit_code"] == M.EXIT_OK and statuses == ["success"]
    final = json.loads((runs2 / "c2-test-a" / "final.json").read_text())
    assert final["ledger_partial"] is True and final["exit_code"] == M.EXIT_PARTIAL == code2 and final["run_exit_code"] == M.EXIT_OK and final["cap_hit"] is False
    assert final["verdict"].startswith("RL ") and "INVALID" not in final["verdict"] and not final.get("ledger_failed") and final["status"] == "done"
    # the same after a cost-cap ending: PARTLY DONE wins (the process and final.json both say 4), and final.json records the cap beside it
    M.c1.backup_ledger = backup_fails_on_close
    try:
        code3, err3 = _stderr_of(lambda: _capped_paid_run(M, tmp, data_dir, "plcap", inflate=10, caps_usd__rl_arm=0.43)[3])
    finally:
        M.c1.backup_ledger = real_backup
    final3 = json.loads((sub(tmp, "plcap") / "runs" / "c2-test-a" / "final.json").read_text())
    assert code3 == M.EXIT_PARTIAL and final3["exit_code"] == M.EXIT_PARTIAL and final3["run_exit_code"] == M.EXIT_COST_CAP and final3["cap_hit"] is True
    assert final3["ledger_partial"] is True and "COST CAP" in final3["verdict"]
    # (4) the close line is in, the backup is fine, and the PIN refresh fails: PARTLY DONE, exit 4 (V5 deleted the call, and nothing noticed)
    real_pin = M.c1.update_pin

    def pin_fails_on_close(ledger):
        if any('"event": "close"' in l and '"run_id": "c2-test-a"' in l for l in Path(ledger).read_text().splitlines()):
            raise ValueError(boom_text)
        return real_pin(ledger)
    runs5 = sub(tmp, "pl5") / "runs"
    write_ledger(runs5, 1.0)
    M.c1.update_pin = pin_fails_on_close
    try:
        code5, err5 = _stderr_of(lambda: _main_must_return(rig, M.FakeBackend(), paid=True, runs=runs5))
    finally:
        M.c1.update_pin = real_pin
    lines5 = [l for l in err5.splitlines() if l.strip()]
    assert code5 == M.EXIT_PARTIAL and len(lines5) == 1 and lines5[0].startswith("PARTLY DONE (not a refusal of nothing): the close line WAS appended"), (code5, err5[:300])
    # (3) C1's append now rolls back what it can; when it cannot, it raises LedgerAppendFailed (the ledger CHANGED): C2's close says so and exits 4, never "could not be written, exit 1"
    real_append = M.c1.append_ledger

    def append_cannot_roll_back(partial):
        def f(ledger, rec):
            if rec.get("event") == "close" and rec.get("run_id") == "c2-test-a":                  # (not the fixture's own old close line, written through the same function)
                raise M.c1.LedgerAppendFailed(ValueError(boom_text), partial)
            return real_append(ledger, rec)
        return f
    for partial in (False, True):
        M.c1.append_ledger = append_cannot_roll_back(partial)
        try:
            code4, err4 = _stderr_of(lambda: _capped_paid_run(M, tmp, data_dir, f"plab{int(partial)}", inflate=1)[3])
        finally:
            M.c1.append_ledger = real_append
        lines4 = [l for l in err4.splitlines() if l.strip()]
        assert code4 == M.EXIT_PARTIAL and lines4 and lines4[-1].startswith("PARTLY DONE (not a refusal of nothing): the write of the close line to the ledger failed"), (code4, err4[-300:])
        assert all(c.isprintable() for c in lines4[-1]) and "a b" not in lines4[-1] and "rm -rf" not in lines4[-1]
        assert ("half line" in lines4[-1]) == partial and ("whole" in lines4[-1]) == (not partial)
        final4 = json.loads((sub(tmp, f"plab{int(partial)}") / "runs" / "c2-test-a" / "final.json").read_text())
        assert final4["exit_code"] == M.EXIT_PARTIAL and final4["ledger_partial"] is True and bool(final4.get("ledger_failed")) == partial
        assert ("INVALID" in final4["verdict"]) == partial


def _refuse(M, rig, tmp, tag, *, cfg=None, text=None, data_dir=None, paid_too=True, mention=None, cwd=None, absent=(), plan_line=False):
    """Run main on a config object (or raw config text) and/or a data folder, dry and paid: exit 2, one escaped line, no client, no ledger, folder or
    run change (paid), and the message names the wrong thing (`mention`); nothing in `absent` may appear in the output."""
    import contextlib
    import io
    base = sub(tmp, f"rf_{tag}")
    path = base / "cfg.json"
    path.write_text(text if text is not None else json.dumps(rig.cfg if cfg is None else cfg), encoding="utf-8")
    for paid in ((False, True) if paid_too else (False,)):
        runs = sub(tmp, f"rf_{tag}_{int(paid)}") / "runs"
        write_ledger(runs, 1.0)
        before = raw_tree(runs.parent)
        backend = M.FakeBackend()
        out, err = io.StringIO(), io.StringIO()
        kw = dict(paid=paid, runs=runs, config=path, data_dir=data_dir)
        if cwd is not None:
            kw["cwd"] = cwd
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = _main_must_return(rig, backend, **kw)
        _one_refusal(M, rig, code, out.getvalue(), err.getvalue(), backend, runs if paid else None, before if paid else None, mention, plan_line)
        assert not any(a in err.getvalue() for a in absent), (absent, err.getvalue())


def _data_with_raw_line(data_dir, tmp, tag, filename, raw):
    """A copy of the data folder whose `filename` has `raw` (any text, e.g. a deeply nested document) as its first line (or the whole file for the manifest)."""
    import shutil
    out = Path(tmp) / f"data_{tag}"
    shutil.copytree(data_dir, out)
    man = json.loads((out / "manifest.json").read_text())
    path = out / filename
    path.chmod(0o644)
    if filename == "manifest.json":
        path.write_text(raw, encoding="utf-8")
        return out, None
    lines = [l for l in path.read_text().splitlines() if l.strip()]
    lines[0] = raw
    path.write_text("".join(l + "\n" for l in lines))
    sha = T._sha(path.read_text(encoding="utf-8")) if filename == T.HELDOUT_NAME else hashlib.sha256(path.read_bytes()).hexdigest()
    man["files"][filename]["sha256"] = sha
    (out / "manifest.json").write_text(json.dumps(man))
    if filename == T.HELDOUT_NAME:
        path.chmod(0o444)
    return out, (sha if filename == T.HELDOUT_NAME else None)


def chk_hostile_files_and_folders_are_one_refusal(M, tmp, data_dir):
    """Nested JSON in every file the loader reads, an unsearchable parent of the working folder and a working folder whose name carries text: exit 2, one escaped
    line, nothing changed, dry and paid (these used to escape main as a RecursionError, a PermissionError and a raw line)."""
    rig = Rig(sub(tmp, "hf"), data_dir, M=M)
    nested = "[" * 200000 + "]" * 200000
    for filename in ("manifest.json", "train.jsonl", "dev.jsonl", T.HELDOUT_NAME, "replay.jsonl"):
        bad, pin = _data_with_raw_line(data_dir, sub(tmp, "hf"), filename.split(".")[0], filename, nested)
        cfg = copy.deepcopy(rig.cfg)
        if pin:
            cfg["heldout_pin"]["sha256"] = pin
        _refuse(M, rig, tmp, f"nest_{filename.split('.')[0]}", cfg=cfg, data_dir=bad, mention="nests\\x20too\\x20deeply")
        shutil_rmtree(bad)
    _refuse(M, rig, tmp, "nest_cfg", text=nested, mention="nests\\x20too\\x20deeply")
    # a deeply nested object, not only a list
    _refuse(M, rig, tmp, "nest_cfg2", text='{"a":' * 100000 + "1" + "}" * 100000, mention="nests\\x20too\\x20deeply")
    # a parent of the working folder that cannot be searched (C0's inside_git_repo raises PermissionError): C1's wording, one line
    locked = sub(tmp, "hf") / "locked"
    (locked / "work").mkdir(parents=True, exist_ok=True)
    locked.chmod(0o000)
    try:
        _refuse(M, rig, tmp, "locked", cwd=locked / "work", mention="cannot be checked for a git repository")
    finally:
        locked.chmod(0o755)
    # a working folder whose name carries spaces, a newline and an escape code: C0's text puts it in raw, C2 escapes it as it comes in
    real = M.c1.c0().preflight
    evil = "/x y\nrm -rf ~\x1b[31m"
    M.c1.c0().preflight = lambda environ, cwd: [f"working folder {evil} is inside a git repository (run from /elsewhere)"]
    try:
        _refuse(M, rig, tmp, "cwdname", mention="working\\x20folder", absent=("rm -rf", "x y", "\x1b"))
    finally:
        M.c1.c0().preflight = real


def chk_every_numeric_config_value_has_a_range_and_no_other_key_is_accepted(M, tmp, data_dir):
    """A 400-digit integer used to make math.isfinite raise OverflowError out of main; every number of the committed config has an explicit range (and a
    reason), NaN and infinity fail every range, and a config may carry exactly the committed keys at every level (a stray key was printed and recorded)."""
    rig = Rig(sub(tmp, "nr"), data_dir, M=M)
    committed = full_cfg()
    leaves = M._numeric_leaves(committed)
    nulls = {"forgetting_eval.c1_train_count", "forgetting_eval.c1_eval_count"}                  # (null in the committed file: numbers when set)
    assert {p for p, _ in leaves} | nulls == set(M._CONFIG_RANGES), sorted(({p for p, _ in leaves} | nulls) ^ set(M._CONFIG_RANGES))     # every number has a row, every row a number
    for path, v in leaves:
        lo, hi, why = M._CONFIG_RANGES[path]
        assert lo <= v <= hi and len(why) > 12, (path, v, lo, hi)                               # the committed value is inside, and the row has its reason
    n = 0

    def set_path(cfg, path, value):
        node = cfg
        keys = path.split(".")
        for k in keys[:-1]:
            node = node[k]
        if isinstance(node[keys[-1]], list):
            node[keys[-1]] = [value] * 3
        else:
            node[keys[-1]] = value
    for path, v in leaves:
        lo, hi, why = M._CONFIG_RANGES[path]
        for label, value in (("a 400-digit integer", 10 ** 400), ("above the top", hi + 1 if isinstance(hi, int) else hi * 2 + 1)) + \
                ((("below the bottom", lo - 1),) if lo > 0 else ()) + ((("NaN", float("nan")), ("infinity", float("inf"))) if isinstance(v, float) and n < 30 else ()):
            n += 1
            cfg = copy.deepcopy(rig.cfg)
            set_path(cfg, path, value)
            _refuse(M, rig, tmp, f"num{n}", cfg=cfg, paid_too=(label == "a 400-digit integer"), mention=path.split(".")[-1] if label != "NaN" else None)
    # a 400-digit integer written as raw text, where json.dumps of the rig's dict could hide it behind a conversion
    _refuse(M, rig, tmp, "rawbig", text=json.dumps(rig.cfg).replace('"eval_every": 2', '"eval_every": ' + "9" * 400), mention="eval_every")
    # unknown keys at every level
    for path in ["", "reward", "data", "data.pairs", "data.unclear", "train", "control", "caps_usd", "price_usd_per_mtok", "token_estimates", "gates", "forgetting_eval",
                 "heldout_pin", "preflight"]:
        cfg = copy.deepcopy(rig.cfg)
        node = cfg
        for k in [x for x in path.split(".") if x]:
            node = node[k]
        node["x; rm -rf ~"] = 1
        _refuse(M, rig, tmp, f"key_{path or 'root'}", cfg=cfg, mention="not\\x20a\\x20key", absent=("rm -rf", "; rm"))
    cfg = copy.deepcopy(rig.cfg)
    cfg["caps_usd"]["\ud800"] = 1
    _refuse(M, rig, tmp, "key_surrogate", cfg=cfg, mention="not\\x20a\\x20key")
    # a lone surrogate in a config text (the model id, the loss function, the pin's hash) and a text too long
    for sec, key in (("train", "base_model"), ("train", "loss_fn"), ("heldout_pin", "sha256")):
        cfg = copy.deepcopy(rig.cfg)
        cfg[sec][key] = "a\ud800b"
        _refuse(M, rig, tmp, f"sur_{key}", cfg=cfg, mention=("UTF-8", "must\\x20be", "loss_fn"))
        cfg[sec][key] = "a" * 500
        _refuse(M, rig, tmp, f"long_{key}", cfg=cfg, mention=("longer", "must\\x20be", "loss_fn", "is\\x20not"))
    # the arm caps and the reserve against the total are compared exactly, in decimal, with one micro-dollar of slack and no tolerance
    base = copy.deepcopy(rig.cfg)
    base["caps_usd"].update({"total": 13.0, "unmetered_reserve": 1.0})
    for label, caps, ok in (("over by 9e-10 (the old tolerance let this through)", (4.0, 4.0, 4.0000000009), False), ("exactly equal to the total", (4.0, 4.0, 4.0), False),
                            ("one micro-dollar of slack", (4.0, 4.0, 3.999999), True), ("well under", (4.0, 4.0, 3.0), True)):
        cfg = copy.deepcopy(base)
        cfg["caps_usd"].update({"stage1_sft": caps[0], "rl_arm": caps[1], "control_arm": caps[2]})
        try:
            M.check_config(cfg)
            refused = False
        except ValueError:
            refused = True
        assert refused == (not ok), label
    cfg = copy.deepcopy(base)
    cfg["caps_usd"].update({"stage1_sft": 4.0, "rl_arm": 4.0, "control_arm": 4.0000000009})
    _refuse(M, rig, tmp, "exactcaps", cfg=cfg, mention="micro-dollar")


def _data_with_every_question_of_length(data_dir, tmp, tag, filename, length):
    """A copy of the data folder in which EVERY question of `filename` is `length` characters long (inside the per-item bound), the manifest following."""
    import shutil
    out = Path(tmp) / f"data_{tag}"
    shutil.copytree(data_dir, out)
    man = json.loads((out / "manifest.json").read_text())
    path = out / filename
    path.chmod(0o644)
    lines = []
    for l in path.read_text().splitlines():
        if l.strip():
            rec = json.loads(l)
            rec["question"] = (rec["question"] + " " + "x" * length)[:length]
            lines.append(json.dumps(rec))
    path.write_text("".join(l + "\n" for l in lines))
    sha = T._sha(path.read_text(encoding="utf-8")) if filename == T.HELDOUT_NAME else hashlib.sha256(path.read_bytes()).hexdigest()
    man["files"][filename]["sha256"] = sha
    (out / "manifest.json").write_text(json.dumps(man))
    if filename == T.HELDOUT_NAME:
        path.chmod(0o444)
    return out, (sha if filename == T.HELDOUT_NAME else None)


def chk_an_items_own_size_cannot_trip_a_cap(M, tmp, data_dir):
    """`estimate` measures the mean of 200 train items, so a long item in another split first tripped a cap after the money was booked and the client opened.
    `worst_case_costs` sums the REAL length of every prompt the run will send, in the order it will send them: (1) for stage 1 and the control arm it is
    exactly what a run spends, for the RL arm an upper bound; (2) data with every question near the per-item bound, in any split, is refused before anything
    is booked when its cost passes a cap, and is run when the caps leave room (so the refusal is about money, not about length)."""
    import contextlib
    import io
    rig = Rig(sub(tmp, "ws"), data_dir, M=M, train__early_stop_patience=99)
    codec = M.FakeBackend().codec("m")
    c1s = M.build_c1_call1(rig.cfg, codec)
    base = M.worst_case_costs(rig.cfg, rig.data, codec, c1s)
    assert all(base["fits"].values()) and base["reserve"] > 0
    ck = rig.cfg["train"]["checkpoint_usd"]
    ctx = rig.ctx(M.FakeBackend(skill=0.2, skill_gain=0.08))
    result = M.run_all(ctx, "fake://c1", ("rl", "control"))
    hist = result["arms"]["rl"]["dev_history"]
    slack = 2 * ck + 0.01                                           # (the reserve holds two saves and 0.01 that the final evaluation does not spend)
    assert ctx.meters["stage1"].spent == pytest.approx(base["stage1"] - 0.01, abs=1e-9)         # (the arm's own two saves are inside the reserve; only its 0.01 is not spent)
    assert ctx.meters["control"].spent == pytest.approx(base["control"] - 0.01, abs=1e-9)
    saves = sum(1 for h in hist if h["improved"] and h["step"] > 0)                          # the bound assumes a state save at every evaluation; step 0 saves none, and a step that did not improve saves none
    assert len(hist) == len(M.dev_eval_steps(rig.cfg["train"])) and result["arms"]["rl"]["stop"] == "max_steps"
    assert ctx.meters["rl"].spent == pytest.approx(base["rl"] - slack - (len(hist) - saves) * ck, abs=1e-9)
    est = M.estimate(rig.cfg, rig.data, codec, c1s)
    caps = {"stage1_sft": max(base["stage1"], est["stage1_with_reference_eval"]) * 1.01, "rl_arm": max(base["rl"], est["rl_arm"]) * 1.01,
            "control_arm": max(base["control"], est["control_arm"]) * 1.01, "final_heldout_eval_each": base["final_eval"] * 1.01}
    tight = copy.deepcopy(rig.cfg)
    tight["caps_usd"].update(caps)
    cfg_path = sub(tmp, "ws") / "tight.json"
    cfg_path.write_text(json.dumps(tight), encoding="utf-8")
    ok = M.FakeBackend()
    assert _main_must_return(rig, ok, config=cfg_path) == M.EXIT_OK and ok.opened                       # the normal data fits the tight caps: it runs
    for filename in ("train.jsonl", "dev.jsonl", T.HELDOUT_NAME):
        bad, pin = _data_with_every_question_of_length(data_dir, sub(tmp, "ws"), filename.split(".")[0], filename, 3900)
        cfg = copy.deepcopy(tight)
        if pin:
            cfg["heldout_pin"]["sha256"] = pin
        _refuse(M, rig, tmp, f"size_{filename.split('.')[0]}", cfg=cfg, data_dir=bad,
                mention=("data's own size",) + (("estimate does not fit",) if filename == "train.jsonl" else ()), plan_line=True)      # (the train mean is the estimate's own input)
        loose = copy.deepcopy(rig.cfg)
        if pin:
            loose["heldout_pin"]["sha256"] = pin
        loose_path = sub(tmp, "ws") / f"loose_{filename.split('.')[0]}.json"
        loose_path.write_text(json.dumps(loose), encoding="utf-8")
        run_ok = M.FakeBackend()
        assert _main_must_return(rig, run_ok, config=loose_path, data_dir=bad) == M.EXIT_OK, filename                   # with the money, the same long items run
        shutil_rmtree(bad)
    cheap = copy.deepcopy(rig.cfg)                                                                      # the final-evaluation cap is read: a cap under its cost refuses
    cheap["caps_usd"]["final_heldout_eval_each"] = base["final_eval"] / 2
    _refuse(M, rig, tmp, "finalcap", cfg=cheap, mention="data's own size", plan_line=True)


def _main_must_return(rig, backend, *extra, **kw):
    """rig.main(...), where an exception that escapes main is a test failure (an AssertionError), not a crash of the checker."""
    try:
        return rig.main(backend, *extra, **kw)
    except Exception as exc:  # noqa: BLE001
        raise AssertionError(f"main raised {type(exc).__name__} instead of returning an exit code: {str(exc)[:120]}") from exc


def _one_refusal(M, rig, code, out, err, backend, runs=None, before=None, mention=None, plan_line=False):
    assert code == M.EXIT_REFUSED, (code, err)
    lines = err.splitlines()
    assert len(lines) == 1 and lines[0].startswith("refused: ") and "Traceback" not in err, err                 # one escaped line, never a traceback
    assert all(c.isprintable() for c in lines[0])
    assert ((out == "" and backend.codec_calls == 0 and backend.call_log == []) or (plan_line and out.startswith('{"plan"') and out.count("\n") == 1)) and all(c[0] == "checkpoint_status" for c in backend.call_log) and not backend.opened   # nothing printed (but a plan line, where the estimate was made), no client opened or called
    if mention:
        wanted = (mention,) if isinstance(mention, str) else tuple(mention)                    # the REASON: the message names the field (any of these) that was wrong
        assert any(m in err for m in wanted), (wanted, err)
    if runs is not None:
        assert raw_tree(runs.parent) == before                                                                   # nothing reserved, no folder made


def chk_a_config_or_data_file_of_the_wrong_shape_is_one_refusal(M, tmp, data_dir):
    import contextlib
    import io
    rig = Rig(sub(tmp, "shape"), data_dir, M=M)
    good = rig.cfg
    for paid in (False, True):
        for n, (name, (bad, mention)) in enumerate(_bad_configs(good).items()):
            path = sub(tmp, "shape") / f"bad_{int(paid)}_{n}.json"
            path.write_text(json.dumps(bad), encoding="utf-8")
            runs = sub(tmp, f"w{int(paid)}_{n}") / "runs"
            write_ledger(runs, 1.0)
            before = raw_tree(runs.parent)
            backend = M.FakeBackend()
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = _main_must_return(rig, backend, paid=paid, runs=runs, config=path)
            _one_refusal(M, rig, code, out.getvalue(), err.getvalue(), backend, runs if paid else None, before if paid else None, mention if mention != "root" else "config")
    for n, which in enumerate(DATA_SHAPES):
        bad_dir, pin = _write_bad_data(data_dir, sub(tmp, "shape"), which)
        cfg = copy.deepcopy(good)
        if pin:
            cfg["heldout_pin"]["sha256"] = pin                                                                  # the pin follows the file: only its shape is wrong
        path = sub(tmp, "shape") / f"data_cfg_{n}.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        for paid in (False, True):
            runs = sub(tmp, f"dw{int(paid)}_{n}") / "runs"
            write_ledger(runs, 1.0)
            before = raw_tree(runs.parent)
            backend = M.FakeBackend()
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = _main_must_return(rig, backend, paid=paid, runs=runs, config=path, data_dir=bad_dir)
            _one_refusal(M, rig, code, out.getvalue(), err.getvalue(), backend, runs if paid else None, before if paid else None)
    ok = M.FakeBackend()                                                                                          # two-way: the same rig with good files runs
    assert _main_must_return(rig, ok, config=rig.cfg_path) == M.EXIT_OK


def chk_a_failing_client_close_is_recorded_and_keeps_the_exit_code(M, tmp, data_dir):
    import contextlib
    import io
    orig = M.FakeBackend.close
    seen = {}

    def bad_close(self, status):
        seen["status"] = status
        orig(self, status)
        raise RuntimeError("close failed\nrm -rf /tmp/x \x1b[31m")
    M.FakeBackend.close = bad_close
    try:
        rig = Rig(sub(tmp, "cl"), data_dir, M=M)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = _main_must_return(rig, M.FakeBackend())                                                     # a dry run ending well
        assert code == M.EXIT_OK and seen["status"] == "success"
        lines = err.getvalue().splitlines()
        assert len(lines) == 1 and lines[0].startswith("closing the client failed: RuntimeError: close") and all(c.isprintable() for c in lines[0]) and "\\x0a" in lines[0]
        runs = sub(tmp, "cl") / "runs"                                                                         # a paid run ending at a cost cap keeps its exit code 3 and close line
        write_ledger(runs, 1.0)
        rig2, runs2, backend, code2, out2, prior = _capped_paid_run(M, tmp, data_dir, "clcap", inflate=10, caps_usd__rl_arm=0.43)
        assert code2 == M.EXIT_COST_CAP and seen["status"] == "interrupted" and len(closes(runs2, "c2-test-a")) == 1
        assert closes(runs2, "c2-test-a")[0]["exit_code"] == M.EXIT_COST_CAP
        assert json.loads((runs2 / "c2-test-a" / "final.json").read_text())["exit_code"] == M.EXIT_COST_CAP
    finally:
        M.FakeBackend.close = orig


# ---- every exception text goes through C1's `_exc_text` (type, then the escaped text; an OSError's file name escaped): log lines, final.json status, stderr

EVIL = "a b\nrm -rf /tmp/x\x1b[31m https://x.example/p?sig=SECRET"


class _Logs:
    def __init__(self, M):
        import logging
        self.records, self.logger = [], logging.getLogger(M.log.name)
        outer = self

        class H(logging.Handler):
            def emit(self, record):
                outer.records.append(record.getMessage())
        self.h = H(level=logging.WARNING)

    def __enter__(self):
        self.logger.addHandler(self.h)
        return self

    def __exit__(self, *exc):
        self.logger.removeHandler(self.h)


def _stderr_of(fn):
    import contextlib
    import io
    err = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
        res = fn()
    return res, err.getvalue()


def _one_line(err, prefix):
    lines = [l for l in err.splitlines() if l.strip()]
    hit = [l for l in lines if l.startswith(prefix)]
    assert len(hit) == 1 and all(c.isprintable() for c in hit[0]), (prefix, err[:400])
    assert "SECRET" not in hit[0] and "a b" not in hit[0] and "\x1b" not in hit[0], hit[0]                    # no raw space, no raw escape code, no signed URL
    return hit[0]


def chk_every_exception_text_goes_through_exc_text(M, tmp, data_dir):
    import contextlib
    exc = lambda: ValueError(EVIL)
    want = lambda limit=None: C1._exc_text(exc(), limit)
    assert " " not in want().split(": ", 1)[1] and "\n" not in want() and "SECRET" not in want()
    rig = Rig(sub(tmp, "ex"), data_dir, M=M)
    # the run-failed status, log line and stderr line (a backend whose open() fails with hostile text), dry and paid
    class Evil(M.FakeBackend):
        def open(self):
            raise ValueError(EVIL)
    with _Logs(M) as logs:
        code, err = _stderr_of(lambda: rig.main(Evil()))
    assert code == M.EXIT_ERROR
    assert logs.records.count("run failed: " + want(300)) == 1, logs.records
    lines = err.splitlines()                                                                       # the dry run's traceback: frames, then ONE exception line
    assert "SECRET" not in err and "a b" not in err and "\x1b" not in err and not any(l.startswith("rm") for l in lines), err[:600]
    assert lines and all(l.startswith("  at ") for l in lines[:-1]) and lines[-1] == want(300) and len(lines) >= 2, lines[-3:]
    runs = sub(tmp, "ex") / "runs"
    write_ledger(runs, 1.0)
    with _Logs(M) as logs:
        code, err = _stderr_of(lambda: rig.main(Evil(), paid=True, runs=runs))
    assert code == M.EXIT_ERROR and "run failed: " + want(300) in logs.records
    final = json.loads((runs / "c2-test-a" / "final.json").read_text())
    assert final["status"] == "error: " + want(200)
    # a config or data path with a space and a newline: the OSError's own file name, escaped
    for kind in ("config", "data"):
        bad = str(rig.tmp / "no such\nfile")
        try:
            open(bad + "/manifest.json" if kind == "data" else bad)                                        # (what the loader tries first)
        except OSError as e:
            expect = C1._exc_text(e)
        code, err = _stderr_of(lambda: M.main(["--data-dir", bad if kind == "data" else str(rig.data_dir), "--config", bad if kind == "config" else str(rig.cfg_path)],
                                              backend=M.FakeBackend(), environ=rig.env, cwd=rig.tmp, runs_dir=None))
        assert code == M.EXIT_REFUSED
        line = [l for l in err.splitlines() if l.startswith("refused: ")]
        assert len(line) == 1 and line[0].endswith(expect) and "no such" not in line[0] and "\n" not in line[0], (kind, err)
    # the ledger's own errors (patched to raise hostile text): the pre-run check, the run-id check, the reservation, the close line
    def paid(tag, **patches):
        runs = sub(tmp, tag) / "runs"
        write_ledger(runs, 1.0)
        saved = {k: getattr(owner, k) for k, (owner, _) in patches.items()}
        for k, (owner, f) in patches.items():
            setattr(owner, k, f)
        try:
            return _stderr_of(lambda: rig.main(M.FakeBackend(), paid=True, runs=runs))
        finally:
            for k, (owner, _) in patches.items():
                setattr(owner, k, saved[k])
    def boom(*a, **k):
        raise ValueError(EVIL)
    code, err = paid("pin", prior_paid_spend=(M.c1, boom))
    assert code == M.EXIT_REFUSED and _one_line(err, "refused: the spend ledger cannot be used: ").endswith(want())
    c0 = M.c1.c0()
    code, err = paid("sub", checked_subdir=(c0, boom))
    assert code == M.EXIT_REFUSED and _one_line(err, "refused: ").endswith(want())
    code, err = paid("res", reserve_spend=(M.c1, boom))
    assert code == M.EXIT_REFUSED and _one_line(err, "refused: spend ledger: ").endswith(want(160))
    real_append = M.c1.append_ledger
    def append_close_fails(ledger, rec):
        if rec.get("event") == "close":
            raise ValueError(EVIL)
        return real_append(ledger, rec)
    code, err = paid("closeline", append_ledger=(M.c1, append_close_fails))
    assert code == M.EXIT_ERROR and _one_line(err, "the spend ledger CLOSE line could not be written: ").endswith(want(120))
    code, err = paid("final", _final=(M, boom))
    assert code == M.EXIT_ERROR and _one_line(err, "writing the final report failed: ").endswith(want(200))
    # a client whose close() fails
    orig = M.FakeBackend.close
    M.FakeBackend.close = lambda self, status: (_ for _ in ()).throw(ValueError(EVIL))
    try:
        code, err = _stderr_of(lambda: rig.main(M.FakeBackend()))
    finally:
        M.FakeBackend.close = orig
    assert code == M.EXIT_OK and _one_line(err, "closing the client failed: ").endswith(want(200))
    # every cost-cap log line (Stage 1, the RL arm, the control arm, the top-level handler) carries the cap text escaped: no raw space in it
    import re
    with _Logs(M) as logs:
        r1 = Rig(sub(tmp, "c1"), data_dir, M=M, caps_usd__stage1_sft=0.03)
        try:
            M.run_stage1(r1.ctx(M.FakeBackend()), "fake://c1")
        except M.c1.CostCapReached:     # the class of the module under test: a mutant loads its own C1
            pass
        rl_run(M, sub(tmp, "c2"), data_dir, caps_usd__rl_arm=0.2)
        r3 = Rig(sub(tmp, "c3"), data_dir, M=M, caps_usd__control_arm=0.03)
        M.run_control(r3.ctx(M.FakeBackend()), stage1_stub())
        _capped_paid_run(M, tmp, data_dir, "capx", inflate=10, caps_usd__rl_arm=0.43)
    caps = [r for r in logs.records if "cost cap reached" in r]
    assert len(caps) >= 4 and {c.split(":")[0] for c in caps} >= {"stage 1", "RL arm", "control arm", "cost cap reached"}, caps
    assert all(re.search(r"cost cap reached(?: in \w+)?: CostCapReached: \S+$", c) for c in caps), caps


def chk_the_exception_text_guard_holds_on_this_source(M, tmp, data_dir):
    source = getattr(M, "__mutant_source__", None) or (GYM / "c2_train.py").read_text(encoding="utf-8")
    assert _c2_unescaped_interpolations(source) == [] and _c2_stderr_prints_not_through_safe_line(source) == []


# ---- the money held back for the final evaluation: every charge says how much, and the table below is the plan's (and the code's)

RESERVE_TABLE = {                                  # (arm, call) -> what that call holds back (R = final_eval_cost, ck = the checkpoint price)
    ("stage1", "stage1_step"): "R", ("stage1", "save_state"): "R - 2 ck", ("stage1", "save_sampler"): "R - 2 ck",
    ("rl", "require"): "R", ("rl", "save_sampler"): "R", ("rl", "dev_eval"): "R", ("rl", "save_state"): "R", ("rl", "rl_step"): "R",
    ("control", "control_step"): "R", ("control", "save_state"): "R - 2 ck", ("control", "save_sampler"): "R - 2 ck",
}                                                  # every other charge (the three final evaluations of an arm) holds back nothing


def reserve_observations(M, tmp, data_dir):
    """(R, ck, [(arm, call, reserve)]) of every charge, checkpoint charge and direct requirement of a whole run (both arms; the dev score improves, so
    the RL arm saves states): what each call site hands the meter as the money to hold back."""
    rig = Rig(sub(tmp, "rv"), data_dir, M=M, train__rl_max_steps=6, train__eval_every=2, train__early_stop_patience=99, control__steps=3)
    ctx = rig.ctx(M.FakeBackend(skill=0.2, skill_gain=0.08))
    names = {id(m): n for n, m in ctx.meters.items()}
    rec = []
    o_charge, o_ck, o_req = M.GuardedMeter.charge, M.GuardedMeter.charge_checkpoint, M.GuardedMeter.require

    def charge(self, call, **kw):
        rec.append((names[id(self)], call, kw.get("reserve_usd", 0.0)))
        return o_charge(self, call, **kw)

    def ck_(self, call, reserve_usd=0.0):
        rec.append((names[id(self)], call, reserve_usd))
        return o_ck(self, call, reserve_usd)

    def req(self, usd, reserve_usd=0.0):
        if sys._getframe(1).f_code.co_name == "run_rl":                            # the step requirement (the saves and charges call require too)
            rec.append((names[id(self)], "require", reserve_usd))
        return o_req(self, usd, reserve_usd)
    M.GuardedMeter.charge, M.GuardedMeter.charge_checkpoint, M.GuardedMeter.require = charge, ck_, req
    try:
        M.run_all(ctx, "fake://c1", ("rl", "control"))
    finally:
        M.GuardedMeter.charge, M.GuardedMeter.charge_checkpoint, M.GuardedMeter.require = o_charge, o_ck, o_req
    return M.final_eval_cost(ctx, ctx.meters["rl"]), ctx.run_meter.checkpoint_usd, rec


def chk_every_reserve_argument_is_the_final_eval_money(M, tmp, data_dir):
    R, ck, rec = reserve_observations(M, tmp, data_dir)
    value = {"R": R, "R - 2 ck": R - 2 * ck}
    seen = set()
    for arm, call, res in rec:
        if (arm, call) in RESERVE_TABLE:
            assert res == value[RESERVE_TABLE[(arm, call)]], (arm, call, res, RESERVE_TABLE[(arm, call)])
            seen.add((arm, call))
        else:
            assert res == 0.0, (arm, call, res)                                    # the final evaluations hold nothing back
    assert seen == set(RESERVE_TABLE), sorted(set(RESERVE_TABLE) - seen)          # and no site of the table went unexercised
    assert any(res == 0.0 for _, _, res in rec) and R > 2 * ck > 0


def chk_the_dev_eval_holds_back_the_final_eval_money(M, tmp, data_dir):
    """A cost model that goes wrong in the first dev evaluation (prompts 9800 times longer after its 3rd call) with the RL arm cap at 0.43: the dev
    evaluation, charged with the final-eval money held back, stops there; with that reserve dropped it runs on into the RL steps."""
    rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, "dv", inflate=1, backend_kw=dict(burst_when=("c2-rl-step0000", 3, PLAN_TEST_CONSTANTS["dev_eval_burst"])),
                                                            caps_usd__rl_arm=PLAN_TEST_CONSTANTS["dev_eval_rl_cap"])
    final = _cap_run_common(M, rig, runs, code, out, prior, "rl")
    assert final["stopped_in"] == "dev_eval" and round(final["spent_by_phase"]["rl"], 6) == PLAN_TEST_CONSTANTS["dev_eval_spent"]       # (the plan quotes this spend of the RL arm)
    assert sum(1 for c in backend.call_log if c == ("submit", "fake://sampler/c2-rl-step0000")) == 3 and _only_close_after(backend, ("submit", "c2-rl-step0000"))


# ---- every cap phase: a burst that trips the cap IN that phase, then the run must end there (no swallowing, nothing after but close)

PHASE_CASES = {
    # phase: (run kwargs, backend kwargs, stopped_at, the last client call before the cap, how many times that call is made)
    "step_requirement": (dict(caps_usd__rl_arm=0.43), dict(burst_when=("c2-rl-step0000", 12, 30000)), "rl", ("step", "cross_entropy"), None),
    "dev_eval": (dict(caps_usd__rl_arm=0.43), dict(burst_when=("c2-rl-step0000", 3, 30000)), "rl", ("submit", "c2-rl-step0000"), 3),
    "state_save": (dict(caps_usd__rl_arm=0.43), dict(burst_when=("c2-rl-step0004", 7, 4500), skill_gain=0.1), "rl", ("submit", "c2-rl-step0004"), 8),
    "rl_step": (dict(caps_usd__rl_arm=0.43), dict(burst_when=("c2-rl-step0002", 7, 5800)), "rl", ("submit", "c2-rl-step0002"), 8),
    "control_step": ({}, dict(burst_on_step=(12, 30000)), "control", ("step", "cross_entropy"), None),
}
# Phases that cannot trip a cost cap, each with its proof (the two property tests below): the save is charged inside a requirement that
# already covers it. "start" is the initial value, overwritten by the first statement of the loop.
UNREACHABLE_PHASES = {"sampler_save", "control_state_save", "start"}
# The control arm's second save CAN trip, but only with the cap within 2 ulps of the last step's requirement (spent + R): proved by the property test
# `test_the_control_saves_after_a_step_that_passed` and run through run_control and through main at the exact state, never swallowed.
BOUNDARY_PHASES = {"control_sampler_save"}


def _phase_run(M, tmp, data_dir, phase):
    over, kw, stopped_at, last, count = PHASE_CASES[phase]
    rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, f"ph_{phase}", inflate=1, backend_kw=kw, **over)
    return rig, runs, backend, code, out, prior, stopped_at, last, count


def chk_every_cap_phase_ends_the_run_there(M, tmp, data_dir):
    for phase in PHASE_CASES:
        rig, runs, backend, code, out, prior, stopped_at, last, count = _phase_run(M, tmp, data_dir, phase)
        final = _cap_run_common(M, rig, runs, code, out, prior, stopped_at)
        assert final["stopped_in"] == phase, (phase, final["stopped_in"])
        if stopped_at == "control":
            assert final["result"]["control"]["steps"] >= 1 and set(final["final_evals"]) == {"rl"}
        assert backend.call_log[-1][0] == "close"
        assert _only_close_after(backend, last), (phase, backend.call_log[-4:])        # nothing is called after the call that preceded the cap
        if count is not None:
            assert sum(1 for c in backend.call_log if c[0] == last[0] and last[1] in c[1]) == count, phase
        if phase == "state_save":
            assert not any(c[0] == "save_state" and "step0004" in c[1] for c in backend.call_log)     # the unpaid save was never made
        assert [l for l in out.splitlines() if l.strip() == "cost cap reached"] == ["cost cap reached"]


def phase_observations(M, tmp, data_dir):
    """What each phase case does, in numbers (used to show a swallow at an unreachable site changes nothing)."""
    obs = {}
    for phase in PHASE_CASES:
        rig, runs, backend, code, out, prior, stopped_at, last, count = _phase_run(M, tmp, data_dir, phase)
        final = json.loads((runs / "c2-test-a" / "final.json").read_text())
        obs[phase] = (code, final["stopped_at"], final["stopped_in"], round(final["spent_usd"], 9), [c[0] for c in backend.call_log].count("save_state"),
                      len(backend.call_log))
    return obs


def rl_boundary_observations(M, tmp, data_dir):
    """The RL arm's first step requirement is spent + need + R with spent = 0: run the arm with the cap exactly there and 1 and 2 ulps either side
    (the states where a swallow of the sampler save's cap error would show, if it could)."""
    seen = []
    orig = M.GuardedMeter.require

    def spy(self, usd, reserve_usd=0.0):
        seen.append((self.arm.spent, usd, reserve_usd))
        return orig(self, usd, reserve_usd)
    M.GuardedMeter.require = spy
    try:
        rl_run(M, sub(tmp, "probe"), data_dir)
    finally:
        M.GuardedMeter.require = orig
    spent, need, reserve = seen[0]
    assert spent == 0.0 and need > 0 and reserve > 0
    exact = spent + need + reserve
    obs = {}
    for k, cap in zip(range(-2, 3), _ulps(exact)):
        _, backend, ctx, res = rl_run(M, sub(tmp, f"rl{k}"), data_dir, caps_usd__rl_arm=cap)
        obs[k] = (res["stop"], res["cap_in"], res["steps"], ctx.meters["rl"].arm.checkpoints, tuple(backend.trainer.state_saves if backend.trainer else ()),
                  tuple(backend.trainer.sampler_saves if backend.trainer else ()), ctx.meters["rl"].arm.spent)
    return obs


def chk_a_swallow_at_an_unreachable_site_changes_nothing(M, tmp, data_dir):
    """Equivalent mutants (a swallow at the RL sampler save and at the control arm's FIRST save) match the real code in every phase case AND in the
    boundary states (cap exactly at the requirement, 1 and 2 ulps either side) of the control arm and of the RL arm's first step. A swallow at the
    control arm's SECOND save does not: the exact state differs (that mutant is killed here)."""
    real = phase_observations(TR, sub(tmp, "real"), data_dir)
    assert phase_observations(M, sub(tmp, "mut"), data_dir) == real
    assert control_boundary_observations(M, sub(tmp, "cb"), data_dir) == control_boundary_observations(TR, sub(tmp, "cr"), data_dir)
    assert rl_boundary_observations(M, sub(tmp, "rb"), data_dir) == rl_boundary_observations(TR, sub(tmp, "rr"), data_dir)


def test_every_phase_name_in_the_code_has_a_case_or_a_proof():
    import re
    src = (GYM / "c2_train.py").read_text(encoding="utf-8")
    literals = set(re.findall(r'phase = "([a-z_]+)"', src))
    known = set(PHASE_CASES) | UNREACHABLE_PHASES | BOUNDARY_PHASES
    assert literals == known, sorted(literals ^ known)
    assert not (set(PHASE_CASES) & UNREACHABLE_PHASES) and not (known - literals) and len([p for p in (PHASE_CASES, UNREACHABLE_PHASES, BOUNDARY_PHASES) for _ in p]) == len(known)
    # two-way: a phase added to the code and not to the tests is seen
    assert set(re.findall(r'phase = "([a-z_]+)"', src + '\n    phase = "a_new_phase"\n')) - known == {"a_new_phase"}


def _meters(rng, ck, arm_cap, run_cap, arm_spent, run_spent):
    price = C1.price_for(C1.PAID_MODEL)
    arm, run = C1.CostMeter(price, arm_cap, checkpoint_usd=ck), C1.CostMeter(price, run_cap, checkpoint_usd=ck)
    arm.spent, run.spent = arm_spent, run_spent
    return TR.GuardedMeter(run, arm)


def test_the_sampler_save_cannot_trip_the_cap_before_the_step_requirement_does():
    """RL arm: the requirement `need` of a step that saves a sampler contains that save (need >= ck), so when `charge_checkpoint` would raise,
    `require(need, reserve)` has already raised: a swallow of the save's CostCapReached is equivalent (float addition is monotone, and the two
    sums are formed in the same order). Sampled uniformly AND seeded on the boundary: the cap exactly at spent + need + reserve and 1 and 2 ulps
    either side of it, on the arm cap and (separately) on the run cap, with need = ck exactly, ck plus one ulp and ck plus more."""
    import random
    rng = random.Random(9)
    seen_require_only, seeded = 0, 0
    for _ in range(4000):
        ck = rng.choice((0.001, 0.0137, 0.02))
        arm_cap, run_cap = rng.uniform(0.0, 1.0), rng.uniform(0.0, 1.0)
        spent_a, spent_r = rng.uniform(0, arm_cap), rng.uniform(0, run_cap)
        reserve = rng.uniform(0, 0.3)
        extra = rng.choice((0.0, rng.uniform(0, 0.3), 1e-12, rng.uniform(0, 0.3)))
        need = ck + extra                                                         # a step with a refresh: its requirement holds the save
        cases = [(arm_cap, run_cap)]
        for cap in _ulps(spent_a + need + reserve) + _ulps(math.nextafter(spent_a + ck + reserve, 1.0)):     # the arm cap on the boundary
            cases.append((cap, 1e9))
        for cap in _ulps(spent_r + need + reserve):                               # the run cap on the boundary
            cases.append((1e9, cap))
        for n, (ac, rc) in enumerate(cases):
            g = _meters(rng, ck, ac, rc, spent_a, spent_r)
            try:
                g.require(need, reserve)
                require_raises = False
            except C1.CostCapReached:
                require_raises = True
            try:
                g.charge_checkpoint("save_sampler", reserve_usd=reserve)
                save_raises = False
            except C1.CostCapReached:
                save_raises = True
            assert not save_raises or require_raises, (ck, extra, ac, rc)       # the save raises only where the requirement already had
            seen_require_only += require_raises and not save_raises
            seeded += n > 0 and require_raises != (spent_a + need + reserve > ac or spent_r + need + reserve > rc)
    assert seen_require_only > 100                                                 # and the converse fails: the requirement is the stricter check
    assert seeded == 0


def test_the_control_saves_after_a_step_that_passed():
    """Control arm: its saves are charged with reserve R - 2 ck right after a last step charged with reserve R. The FIRST save has a slack of ck
    (spent + ck + R - 2 ck = spent + R - ck) and can never trip; the SECOND returns to spent + R exactly, so with the cap exactly at the step's
    requirement it rounds one ulp past the cap and CAN trip (the verifier's repro), and only within 2 ulps of it. States seeded on that boundary, on the arm
    cap and separately on the run cap, 1 and 2 ulps either side."""
    import random
    rng = random.Random(11)
    first_trips, second_trips_at, second_trips_off, boundary_cases, wrong_reserve_trips = 0, 0, 0, 0, 0
    for _ in range(3000):
        ck = rng.choice((0.02, 0.0137, 0.05))                                      # paid runs may not go under 0.02
        arm_cap, run_cap = rng.uniform(0.0, 1.0), rng.uniform(0.0, 1.0)
        spent_a, spent_r = rng.uniform(0, arm_cap), rng.uniform(0, run_cap)
        reserve = 2 * ck + rng.uniform(0, 0.3)                                      # final_eval_cost always contains the two saves
        toks = rng.randint(0, 600_000)
        cost = TR.GuardedMeter(*([C1.CostMeter(C1.price_for(C1.PAID_MODEL), 1.0)] * 2)).project(train=toks)
        cases = [(arm_cap, run_cap, None)]
        for k, cap in zip(range(-2, 3), _ulps(spent_a + cost + reserve)):
            cases.append((cap, 1e9, k))
        for k, cap in zip(range(-2, 3), _ulps(spent_r + cost + reserve)):
            cases.append((1e9, cap, k))
        for ac, rc, k in cases:
            g = _meters(rng, ck, ac, rc, spent_a, spent_r)
            try:
                g.charge("control_step", train=toks, reserve_usd=reserve)
            except C1.CostCapReached:
                continue                                                           # the arm ended at its step: no saves are reached
            boundary_cases += k == 0
            try:
                g.charge_checkpoint("save_state", reserve_usd=reserve - 2 * ck)
            except C1.CostCapReached:
                first_trips += 1
                continue
            try:
                g.charge_checkpoint("save_sampler", reserve_usd=reserve - 2 * ck)
            except C1.CostCapReached:
                second_trips_at += k in (0, 1, 2)
                second_trips_off += k not in (0, 1, 2)                              # (the rounding of the three sums can carry 1 or 2 ulps)
            # two-way: with the whole reserve instead (a wrong argument) the first save CAN trip as well
            g2 = _meters(rng, ck, ac, rc, spent_a, spent_r)
            try:
                g2.charge("control_step", train=toks, reserve_usd=reserve)
                g2.charge_checkpoint("save_state", reserve_usd=reserve)
            except C1.CostCapReached:
                wrong_reserve_trips += 1
    assert first_trips == 0 and second_trips_off == 0                              # the first save never trips; the second only within 2 ulps of the boundary
    assert boundary_cases > 100 and second_trips_at > 20                           # and it does trip there, often enough to be seen
    assert wrong_reserve_trips > 20


def chk_an_arm_cap_prints_once(M, tmp, data_dir):
    rig, runs, backend, code, out, prior = _capped_paid_run(M, tmp, data_dir, "once", inflate=10, caps_usd__rl_arm=0.43)
    assert code == M.EXIT_COST_CAP
    assert [l for l in out.splitlines() if l.strip() == "cost cap reached"] == ["cost cap reached"]


SPEND_CHECKS = {"arm_cap_stops_rl_arm": chk_arm_cap_stops_the_rl_arm, "run_cap_keeps_reserve": chk_run_cap_leaves_the_unmetered_reserve,
                "stage1_arm_cap": chk_stage1_arm_cap, "control_arm_cap": chk_control_arm_cap,
                "final_eval_money_kept": chk_final_evaluation_money_is_kept, "ledger_room_and_booking": chk_ledger_room_and_booking,
                "two_paid_runs_then_c1_preflight": chk_two_paid_runs_then_a_c1_preflight,
                "refused_attempts_leave_nothing": chk_refused_attempts_leave_nothing_behind,
                "dry_run_never_opens_runs": chk_dry_run_never_opens_the_runs_folder, "eval_charged_per_item": chk_eval_is_charged_item_by_item,
                "step_charge_is_the_projection": chk_the_step_charge_is_the_projection_of_what_it_runs,
                "heldout_pin_enforced": chk_the_heldout_pin_is_enforced, "session_status": chk_the_session_is_closed_with_a_status_the_sdk_accepts,
                "committed_config_required": chk_a_paid_run_needs_the_committed_config,
                "close_line_whatever_the_ending": chk_a_close_line_is_written_whatever_the_ending,
                "charge_before_call_evaluate": chk_charge_precedes_the_calls_of_evaluate,
                "charge_before_call_rl_step": chk_charge_precedes_the_calls_of_an_rl_step,
                "projection_has_checkpoint_and_dev_eval": chk_the_step_projection_holds_the_checkpoint_and_the_dev_eval,
                "g6_bootstrap_paired": chk_g6_bootstrap_is_paired, "existing_run_folder_refused": chk_an_existing_run_folder_is_refused_before_anything_else,
                "close_under_lock": chk_the_close_line_is_written_under_the_ledger_lock, "own_money_checks": chk_c2s_own_money_checks,
                "call1_holdback_real_lengths": chk_call1_holdback_comes_from_the_real_prompt_lengths,
                "no_pin_attempt_creates_only_the_pin": chk_no_pin_refused_attempt_creates_only_the_pin,
                "uncommitted_code_refused": chk_a_paid_run_refuses_uncommitted_code,
                "step_requirement_exact": chk_the_step_requirement_is_exact,
                "rl_step_charge_holds_back_reserve": chk_the_rl_step_charge_holds_back_the_final_eval_money,
                "close_line_top_level_cost_cap": chk_a_close_line_through_the_top_level_cost_cap_handler,
                "provenance_real_git": chk_provenance_against_a_real_git_repository,
                "dry_run_deletes_temp_root": chk_a_dry_run_deletes_its_own_temp_root,
                "stage1_cap_hit_ends_the_run": chk_a_stage1_cap_hit_ends_the_run,
                "refused_paid_run_never_loads_tokenizer": chk_a_refused_paid_run_never_loads_the_tokenizer,
                "cap_in_any_arm_ends_the_run": chk_a_cap_in_any_arm_ends_the_whole_run,
                "cap_in_an_evaluation_reports_stages": chk_a_cap_inside_an_evaluation_reports_every_finished_stage,
                "cap_inside_dev_and_control_final_eval": chk_a_cap_inside_a_dev_eval_and_inside_the_control_final_eval,
                "arm_cap_prints_once": chk_an_arm_cap_prints_once,
                "one_long_prompt_trips_the_cap": chk_one_long_prompt_trips_the_cap_and_later_costs_would_fit,
                "every_cap_phase": chk_every_cap_phase_ends_the_run_there,
                "swallow_at_unreachable_site_changes_nothing": chk_a_swallow_at_an_unreachable_site_changes_nothing,
                "exc_text_everywhere": chk_every_exception_text_goes_through_exc_text,
                "exc_text_guard": chk_the_exception_text_guard_holds_on_this_source,
                "config_and_data_shapes": chk_a_config_or_data_file_of_the_wrong_shape_is_one_refusal,
                "run_cap_implied_by_arm_caps": chk_the_run_cap_check_in_require_is_implied_by_the_arm_caps,
                "partial_ledger_write_exits_4": chk_a_partial_ledger_write_exits_4_with_one_escaped_line,
                "no_client_call_after_a_failed_charge": chk_no_client_call_follows_a_failed_charge_in_any_phase,
                "unhealthy_ledger_refused_before_any_client_call": chk_an_unhealthy_ledger_is_refused_before_any_client_call,
                "pin_follows_every_close": chk_the_pin_follows_every_close,
                "reused_run_id_refused_at_the_start": chk_a_reused_run_id_is_refused_at_the_start_checks,
                "failure_after_the_reservation_still_closes": chk_every_failure_after_the_reservation_still_writes_the_close_line,
                "ledger_problem_touches_nothing_else": chk_a_ledger_problem_is_one_refusal_that_never_touches_the_run_folder_or_reads_the_ledger_again,
                "each_arm_named_once": chk_each_arm_is_named_once,
                "stage1_sampler_save_boundary": chk_the_stage1_sampler_save_trips_at_the_exact_boundary,
                "paid_run_needs_a_tinker_checkpoint": chk_a_paid_run_needs_a_tinker_checkpoint_path,
                "preflight_window_of_zero_refused": chk_a_preflight_window_of_zero_hours_is_refused,
                "checkpoint_count_budget": chk_the_checkpoint_count_budget_ends_a_run,
                "second_provenance_scan": chk_the_second_provenance_scan_refuses_before_any_client_call,
                "template_overlap_refused": chk_train_and_heldout_templates_may_not_overlap,
                "worst_case_control_cap": chk_the_worst_case_check_refuses_a_control_arm_over_its_cap,
                "estimate_over_a_cap_is_refused": chk_an_estimate_over_a_cap_is_refused_though_the_real_items_fit,
                "heldout_lock_and_split_hashes": chk_a_writable_heldout_file_and_a_tampered_split_are_refused,
                "prereg_changed_during_the_run": chk_a_prereg_changed_during_the_run_invalidates_it,
                "late_loaded_code_compared_with_head": chk_code_loaded_late_is_compared_with_head_too,
                "paid_run_needs_a_run_id": chk_a_paid_run_without_a_run_id_is_refused,
                "free_model_and_price_table_refused": chk_a_free_base_model_and_a_wrong_price_table_are_refused,
                "c1_close_evidence_reads_c2_folders": chk_c1s_close_evidence_reads_every_c2_folder_state_right,
                "reservation_oserror_is_a_refusal": chk_a_rolled_back_append_at_the_reservation_is_a_refusal_not_an_error,
                "own_size_cannot_trip_a_cap": chk_an_items_own_size_cannot_trip_a_cap,
                "hostile_files_and_folders": chk_hostile_files_and_folders_are_one_refusal,
                "config_ranges_and_keys": chk_every_numeric_config_value_has_a_range_and_no_other_key_is_accepted,
                "config_minima": chk_a_config_value_below_its_minimum_is_one_refusal,
                "item_fields_checked": lambda M, tmp, data_dir: chk_a_wrong_kind_in_any_item_field_is_refused_before_any_client_call(M, tmp, data_dir),
                "failing_close_keeps_exit_code": chk_a_failing_client_close_is_recorded_and_keeps_the_exit_code,
                "dev_and_saves_follow_n_dev": lambda M, tmp, data_dir: chk_the_rl_dev_and_save_figure_follows_the_number_of_dev_evaluations(M, tmp, data_dir),   # (defined further down)
                "reserve_arguments": chk_every_reserve_argument_is_the_final_eval_money,
                "dev_eval_holds_back_final_eval_money": chk_the_dev_eval_holds_back_the_final_eval_money,
                "control_sampler_save_boundary": chk_the_control_sampler_save_trips_at_the_exact_boundary,
                "control_sampler_save_through_main": chk_the_control_sampler_save_ends_a_paid_run_at_the_exact_boundary}

_REQ = "            if m.spent + usd + reserve_usd > m.cap:"
_CHARGE = ("        self.arm.charge(call, prefill=prefill, sample=sample, train=train, reserve_usd=reserve_usd)\n"
           "        return self.run.charge(call, prefill=prefill, sample=sample, train=train, reserve_usd=reserve_usd)")
_UNCHECKED = "        cost = self.project(prefill, sample, train)\n        self.arm.spent += cost\n        self.run.spent += cost\n        return cost"
_PRIOR = '            if prior + cfg["caps_usd"]["total"] > c1.OWNER_C1_CAP_USD:'

MUTANTS = [
    ("M1_stop_before_crossing_disabled", [(_REQ, "            if False:"), (_CHARGE, _UNCHECKED)],
     ["arm_cap_stops_rl_arm", "run_cap_keeps_reserve"]),
    ("M2_off_by_one_allows_one_step_past_the_cap", [(_REQ, "            if m.spent + reserve_usd > m.cap:"),
                                                   (_CHARGE, "        self.require(0.0, reserve_usd)\n" + _UNCHECKED)],
     ["arm_cap_stops_rl_arm", "run_cap_keeps_reserve"]),
    ("M3a_rl_arm_cap_ignored", [('("rl", caps["rl_arm"])', '("rl", caps["total"])')], ["arm_cap_stops_rl_arm"]),
    ("M3b_stage1_arm_cap_ignored", [('("stage1", caps["stage1_sft"])', '("stage1", caps["total"])')], ["stage1_arm_cap"]),
    ("M3c_control_arm_cap_ignored", [('("control", caps["control_arm"])', '("control", caps["total"])')], ["control_arm_cap"]),
    ("M4_unmetered_reserve_dropped_from_the_run_cap",
     [('c1.CostMeter(price, caps["total"] - caps["unmetered_reserve"], sink=None,', 'c1.CostMeter(price, caps["total"], sink=None,')],
     ["run_cap_keeps_reserve"]),
    ("M5a_unmetered_reserve_dropped_from_the_owner_room_check",
     [(_PRIOR, '            if prior + cfg["caps_usd"]["total"] - cfg["caps_usd"]["unmetered_reserve"] > c1.OWNER_C1_CAP_USD:')],
     ["ledger_room_and_booking"]),
    ("M5b_unmetered_reserve_counted_twice_in_the_owner_room_check",
     [(_PRIOR, '            if prior + cfg["caps_usd"]["total"] + cfg["caps_usd"]["unmetered_reserve"] > c1.OWNER_C1_CAP_USD:')],
     ["ledger_room_and_booking"]),
    ("M6a_reservation_books_less_than_the_run_cap",
     [('token = c1.reserve_spend(ledger, run_id, model, caps["total"])',
       'token = c1.reserve_spend(ledger, run_id, model, caps["total"] - caps["unmetered_reserve"])')], ["ledger_room_and_booking"]),
    ("M6b_close_line_drops_the_unmetered_reserve",
     [('"recorded_usd": c1.close_recorded_usd(run_meter.spent, unmetered),', '"recorded_usd": c1.close_recorded_usd(run_meter.spent, 0.0),')],
     ["ledger_room_and_booking"]),
    ("M7_money_for_the_final_evaluation_not_held_back",
     [("    final_reserve = final_eval_cost(ctx, meter)\n    dev_cost = _eval_cost(ctx, meter, dev)",
       "    final_reserve = 0.0\n    dev_cost = _eval_cost(ctx, meter, dev)")], ["final_eval_money_kept"]),
    ("M8_prereg_writes_model_not_base_model", [('"paid": bool(args.paid), "base_model": cfg["train"]["base_model"],',
                                                '"paid": bool(args.paid), "model": cfg["train"]["base_model"],')],
     ["two_paid_runs_then_c1_preflight"]),
    ("M9_run_folder_created_before_the_reservation",
     [("            try:                                                    # the reservation: before any client exists\n",
       "            run_dir.parent.mkdir(parents=True, exist_ok=True)\n            run_dir.mkdir(exist_ok=False)\n"
       "            try:                                                    # the reservation: before any client exists\n"),
      ("            run_dir.parent.mkdir(parents=True, exist_ok=True)       # the run folder exists only once the money is booked\n"
       "            run_dir.mkdir(exist_ok=False)\n", "")], ["refused_attempts_leave_nothing"]),
    ("M10_dry_run_reads_the_ledger",
     [("    backend = backend or FakeBackend(skill=args.skill)\n    own = not args.out_dir\n",
       "    c1.prior_paid_spend(c1.default_ledger(c1.RUNS_DIR))\n    backend = backend or FakeBackend(skill=args.skill)\n    own = not args.out_dir\n")],
     ["dry_run_never_opens_runs"]),
    ("M11_per_item_eval_charge_dropped",
     [('        meter.charge(call, prefill=len(prompt), sample=t["max_tokens"], reserve_usd=reserve)\n', "        pass\n")],
     ["eval_charged_per_item"]),
    ("M12_replay_tokens_dropped_from_the_step_projection",
     [("                rep_tokens = sum(ctx.codec.replay_datum(i)[1] for i in rep)\n", "                rep_tokens = 0\n")],
     ["step_charge_is_the_projection"]),
    ("M13_heldout_pin_ignored", [('data = load_data(Path(args.data_dir), cfg["heldout_pin"]["sha256"])', "data = load_data(Path(args.data_dir))")],
     ["heldout_pin_enforced"]),
    ("M14_session_closed_with_a_free_form_status",
     [("backend.close(c1.session_status(code, interrupted))", 'backend.close("completed" if code == 0 else "failed")')],
     ["session_status"]),
    ("M15_paid_config_check_skipped", [("        problems += paid_config_problems(args.config, cfg)\n", "        pass\n")],
     ["committed_config_required"]),
    ("M16_c1_checkpoint_preflight_skipped",
     [('            why = checkpoint_problem(backend.checkpoint_status(c1_state), cfg["preflight"]["c1_checkpoint_min_hours_left"])\n',
       "            why = None\n")], ["refused_attempts_leave_nothing"]),
    ("M17_close_line_only_on_a_clean_ending", [("            if reserved:                                             # the CLOSE line: actual spend + the unmetered reserve\n",
                                                "            if reserved and code == EXIT_OK:\n")], ["close_line_whatever_the_ending"]),
    ("M18_evaluate_charges_after_the_call",
     [('        meter.charge(call, prefill=len(prompt), sample=t["max_tokens"], reserve_usd=reserve)\n'
       '        kw = {"stop": ctx.codec.stop} if hasattr(ctx.codec, "stop") else {}\n'
       '        pending.append((it, sampler.submit(prompt, 1, t["max_tokens"], t["heldout_temperature"], item=it, **kw)))\n',
       '        kw = {"stop": ctx.codec.stop} if hasattr(ctx.codec, "stop") else {}\n'
       '        fut = sampler.submit(prompt, 1, t["max_tokens"], t["heldout_temperature"], item=it, **kw)\n'
       '        meter.charge(call, prefill=len(prompt), sample=t["max_tokens"], reserve_usd=reserve)\n'
       '        pending.append((it, fut))\n')], ["charge_before_call_evaluate"]),
    ("M19_rl_step_charges_after_its_calls",
     [('    meter.charge("rl_step", prefill=proj["prefill"], sample=proj["sample"], train=proj["train"], reserve_usd=reserve)   # the final-eval money held back\n', ""),
      ("    groups = []\n    for it, p, fut in futs:\n",
       '    meter.charge("rl_step", prefill=proj["prefill"], sample=proj["sample"], train=proj["train"], reserve_usd=reserve)\n    groups = []\n    for it, p, fut in futs:\n')],
     ["charge_before_call_rl_step"]),
    ("M20_projection_without_the_sampler_checkpoint",
     [("    usd = meter.project(prefill=prefill, sample=sample, train=train) + (meter.run.checkpoint_usd if checkpoint else 0.0)",
       "    usd = meter.project(prefill=prefill, sample=sample, train=train)")], ["projection_has_checkpoint_and_dev_eval"]),
    ("M21_step_requirement_without_the_dev_eval",
     [('                need = proj["usd"] + ((dev_cost + ck) if at_eval else 0.0)', '                need = proj["usd"]')],
     ["step_requirement_exact"]),
    ("M22_g6_bootstrap_unpaired",
     [('    diffs = [r["reward"] - const["rewards"][r["id"]] for r in rows]',
       '    diffs = [r["reward"] - const["rewards"][rows[(7 * k + 3) % len(rows)]["id"]] for k, r in enumerate(rows)]')],
     ["g6_bootstrap_paired"]),
    ("M23_existing_run_folder_unchecked", [("                if run_dir.exists():", "                if False:")], ["existing_run_folder_refused"]),
    ("M24_close_line_outside_the_ledger_lock",
     [("                    with c1.ledger_lock(ledger):\n                        c1.append_ledger(ledger, rec)\n                        appended = True\n"
       "                        c1.backup_ledger(ledger)\n                        c1.update_pin(ledger)\n",
       "                    c1.append_ledger(ledger, rec)\n                    appended = True\n                    c1.backup_ledger(ledger)\n                    c1.update_pin(ledger)\n")],
     ["close_under_lock"]),
    ("M25_checkpoint_price_minimum_unchecked", [('    if t["checkpoint_usd"] < c1.MIN_PAID_CHECKPOINT_USD:', "    if False:")], ["own_money_checks"]),
    ("M26_unmetered_reserve_minimum_unchecked",
     [('    if caps["unmetered_reserve"] < c1.MIN_PAID_UNMETERED_RESERVE_USD:', "    if False:")], ["own_money_checks"]),
    ("M27_hard_cap_unchecked", [('    if caps["total"] > c1.HARD_CAP_USD:', "    if False:")], ["own_money_checks"]),
    ("M28_total_over_25_unchecked", [('            if prior + cfg["caps_usd"]["total"] > c1.OWNER_C1_CAP_USD:', "            if False:")], ["own_money_checks"]),
    ("M29_call1_holdback_guessed_per_item",
     [('ctx.state["call1_cost"] = ctx.run_meter.project(prefill=c1s["tokens"], sample=c1s["n"])',
       'ctx.state["call1_cost"] = ctx.run_meter.project(prefill=c1s["n"] * cfg["token_estimates"]["replay"], sample=c1s["n"])')],
     ["call1_holdback_real_lengths"]),
    ("M30_unknown_checkpoint_expiry_accepted",
     [('        return "the C1 checkpoint reports no expiry time (unknown, not \'never\'): refused until the service says when it expires"',
       "        return None")], ["refused_attempts_leave_nothing"]),
    ("M31_uncommitted_code_accepted", [('        problems += prov["problems"]\n', "        pass\n"),
                                       ('            prov = code_provenance()\n            if prov["problems"]:\n', '            prov = code_provenance()\n            if False:\n'),
                                       ("(decisions, pit_audit ...) are loaded\n            if prov[\"problems\"]:\n", "(decisions, pit_audit ...) are loaded\n            if False:\n")],
     ["uncommitted_code_refused"]),
    ("M32_no_pin_attempt_also_creates_the_run_folder",
     [("            try:                                                    # the reservation: before any client exists\n",
       "            run_dir.parent.mkdir(parents=True, exist_ok=True)\n            run_dir.mkdir(exist_ok=False)\n"
       "            try:                                                    # the reservation: before any client exists\n"),
      ("            run_dir.parent.mkdir(parents=True, exist_ok=True)       # the run folder exists only once the money is booked\n"
       "            run_dir.mkdir(exist_ok=False)\n", "")], ["no_pin_attempt_creates_only_the_pin"]),
    ("C1_save_state_cost_left_out_of_the_step_requirement",
     [('                need = proj["usd"] + ((dev_cost + ck) if at_eval else 0.0)', '                need = proj["usd"] + (dev_cost if at_eval else 0.0)')],
     ["step_requirement_exact"]),
    ("C2_projection_called_without_the_sampler_checkpoint",
     [('proj = step_projection(meter, plens, t["group_size"], t["max_tokens"], rep_tokens, refresh)',
       'proj = step_projection(meter, plens, t["group_size"], t["max_tokens"], rep_tokens, False)')], ["step_requirement_exact"]),
    ("C3_last_point_needs_nothing", [("                need = (ck + dev_cost + ck)", "                need = 0.0")], ["step_requirement_exact"]),
    ("C4_dev_cost_counted_for_one_item", [("    dev_cost = _eval_cost(ctx, meter, dev)\n", "    dev_cost = _eval_cost(ctx, meter, dev[:1])\n")],
     ["step_requirement_exact"]),
    ("R1_rl_step_charge_without_the_reserve",
     [('train=proj["train"], reserve_usd=reserve)   # the final-eval money held back', 'train=proj["train"])')],
     ["rl_step_charge_holds_back_reserve"]),
    ("R2_rl_step_called_without_the_reserve",
     [("rl_step(ctx, trainer, ref, sampler, batch, rep, proj, meter, step, final_reserve)", "rl_step(ctx, trainer, ref, sampler, batch, rep, proj, meter, step)")],
     ["rl_step_charge_holds_back_reserve"]),
    ("A5a_top_level_cost_cap_ends_as_an_error",
     [('        state["status"], code = "cost cap reached", EXIT_COST_CAP', '        state["status"], code = "cost cap reached", EXIT_ERROR')], ["close_line_top_level_cost_cap"]),
    ("A5b_top_level_cost_cap_forgets_its_status",
     [('        log.warning("cost cap reached: %s", _exc_text(exc))\n        state["status"], code = "cost cap reached", EXIT_COST_CAP',
       '        log.warning("cost cap reached: %s", _exc_text(exc))\n        code = EXIT_COST_CAP')], ["close_line_top_level_cost_cap"]),
    ("D1_call1_tokens_are_the_first_items_length_times_n",
     [('"tokens": sum(len(renders.get(it).tokens) for it in items), "n": len(items)}', '"tokens": len(renders.get(items[0]).tokens) * len(items), "n": len(items)}')],
     ["call1_holdback_real_lengths"]),
    ("D3_call1_tokens_from_the_wrong_slice", [("    items = slices[c1.SLICE_B]\n    return {\"slices\": slices", "    items = slices[c1.SLICE_A]\n    return {\"slices\": slices")],
     ["call1_holdback_real_lengths"]),
    ("D5_call1_dropped_from_the_final_eval_holdback",
     [('+ _eval_cost(ctx, meter, family_items(ctx)) + ctx.state["call1_cost"]\n            + 2 * ctx.run_meter.checkpoint_usd + 0.01)',
       '+ _eval_cost(ctx, meter, family_items(ctx))\n            + 2 * ctx.run_meter.checkpoint_usd + 0.01)')],
     ["call1_holdback_real_lengths", "step_requirement_exact"]),
    ("F4_provenance_reads_the_index_not_HEAD", [('f"HEAD:./{rel}"', 'f":./{rel}"')], ["provenance_real_git"]),
    ("F5_a_file_missing_from_HEAD_is_accepted",
     [('        if committed is None:\n            problems.append(f"{_n(rel)} could not be read from git HEAD (not committed?)")\n        elif committed != work:',
       '        if committed is None:\n            pass\n        elif committed != work:')], ["provenance_real_git"]),
    ("G1_a_symlinked_code_file_accepted", [("        if os.path.islink(ap):\n", "        if False:\n")], ["provenance_real_git"]),
    ("G2_only_the_four_main_files_are_scanned", [("    for mod in list(sys.modules.values()):\n", "    for mod in []:\n")], ["provenance_real_git"]),
    ("T1_dry_run_leaves_its_temp_root", [("            shutil.rmtree(out, ignore_errors=True)", "            pass")], ["dry_run_deletes_temp_root"]),
    ("Y1_sampler_save_cap_swallowed_EQUIVALENT",
     [('                meter.charge_checkpoint("save_sampler", reserve_usd=final_reserve)\n                sampler_path = trainer.save_sampler(f"c2-rl-step{step:04d}")\n',
       '                try:\n                    meter.charge_checkpoint("save_sampler", reserve_usd=final_reserve)\n                except c1.CostCapReached:\n                    pass\n'
       '                sampler_path = trainer.save_sampler(f"c2-rl-step{step:04d}")\n')], ["swallow_at_unreachable_site_changes_nothing"]),
    ("Y2_state_save_cap_swallowed",
     [('                        meter.charge_checkpoint("save_state", reserve_usd=final_reserve)\n',
       '                        try:\n                            meter.charge_checkpoint("save_state", reserve_usd=final_reserve)\n'
       '                        except c1.CostCapReached:\n                            pass\n')], ["every_cap_phase"]),
    ("Y3_state_save_and_its_charge_skipped",
     [('                        meter.charge_checkpoint("save_state", reserve_usd=final_reserve)\n'
       '                        best = {"step": step, "sampler": sampler_path, "state": trainer.save_state(f"c2-rl-step{step:04d}"),\n'
       '                                "dev": score}\n',
       '                        best = {"step": step, "sampler": sampler_path, "state": stage1["state"], "dev": score}\n')], ["every_cap_phase"]),
    ("Y4_rl_step_cap_swallowed",
     [('            rl_step(ctx, trainer, ref, sampler, batch, rep, proj, meter, step, final_reserve)\n            steps += 1\n',
       '            try:\n                rl_step(ctx, trainer, ref, sampler, batch, rep, proj, meter, step, final_reserve)\n'
       '            except c1.CostCapReached:\n                continue\n            steps += 1\n')], ["every_cap_phase"]),
    ("Y5_step_requirement_cap_swallowed",
     [('            meter.require(need, final_reserve)                          # the whole step, before any call of it\n',
       '            try:\n                meter.require(need, final_reserve)\n            except c1.CostCapReached:\n                continue\n')], ["every_cap_phase"]),
    ("Y6_control_step_cap_swallowed",
     [('            meter.charge("control_step", train=toks, reserve_usd=final_reserve)\n',
       '            try:\n                meter.charge("control_step", train=toks, reserve_usd=final_reserve)\n            except c1.CostCapReached:\n                continue\n')],
     ["every_cap_phase"]),
    ("Y7_control_state_save_cap_swallowed_EQUIVALENT",
     [('        meter.charge_checkpoint("save_state", reserve_usd=final_reserve - 2 * ck)\n        state = trainer.save_state("c2-control")\n',
       '        try:\n            meter.charge_checkpoint("save_state", reserve_usd=final_reserve - 2 * ck)\n        except c1.CostCapReached:\n            pass\n'
       '        state = trainer.save_state("c2-control")\n')], ["swallow_at_unreachable_site_changes_nothing"]),
    ("Y8_control_sampler_save_cap_swallowed",
     [('        meter.charge_checkpoint("save_sampler", reserve_usd=final_reserve - 2 * ck)\n        sampler = trainer.save_sampler("c2-control-sampler")\n',
       '        try:\n            meter.charge_checkpoint("save_sampler", reserve_usd=final_reserve - 2 * ck)\n        except c1.CostCapReached:\n            pass\n'
       '        sampler = trainer.save_sampler("c2-control-sampler")\n')],
     ["control_sampler_save_boundary", "swallow_at_unreachable_site_changes_nothing", "control_sampler_save_through_main"]),
    ('Z1_dev_eval_reserve_dropped',
     [('                res = evaluate(ctx, sampler, dev, meter, final_reserve, "dev_eval")\n',
       '                res = evaluate(ctx, sampler, dev, meter, 0.0, "dev_eval")\n')], ['reserve_arguments', 'dev_eval_holds_back_final_eval_money']),
    ('Z2_stage1_step_reserve_dropped',
     [('            meter.charge("stage1_step", train=toks, reserve_usd=final_reserve)\n',
       '            meter.charge("stage1_step", train=toks, reserve_usd=0.0)\n')], ['reserve_arguments']),
    ('Z3_stage1_state_save_reserve_dropped',
     [('    meter.charge_checkpoint("save_state", reserve_usd=final_reserve - 2 * ck)\n    state = trainer.save_state("c2-stage1")\n',
       '    meter.charge_checkpoint("save_state", reserve_usd=0.0)\n    state = trainer.save_state("c2-stage1")\n')], ['reserve_arguments']),
    ('Z4_stage1_sampler_save_reserve_dropped',
     [('    meter.charge_checkpoint("save_sampler", reserve_usd=final_reserve - 2 * ck)\n    sampler = trainer.save_sampler("c2-stage1-sampler")\n',
       '    meter.charge_checkpoint("save_sampler", reserve_usd=0.0)\n    sampler = trainer.save_sampler("c2-stage1-sampler")\n')], ['reserve_arguments']),
    ('Z5_rl_requirement_reserve_dropped',
     [('            meter.require(need, final_reserve)                          # the whole step, before any call of it\n',
       '            meter.require(need, 0.0)\n')], ['reserve_arguments', 'step_requirement_exact']),
    ('Z6_rl_sampler_save_reserve_dropped',
     [('                meter.charge_checkpoint("save_sampler", reserve_usd=final_reserve)\n                sampler_path',
       '                meter.charge_checkpoint("save_sampler", reserve_usd=0.0)\n                sampler_path')], ['reserve_arguments']),
    ('Z7_rl_state_save_reserve_dropped',
     [('                        meter.charge_checkpoint("save_state", reserve_usd=final_reserve)\n                        best',
       '                        meter.charge_checkpoint("save_state", reserve_usd=0.0)\n                        best')], ['reserve_arguments']),
    ('Z8_rl_step_not_given_the_reserve',
     [('            rl_step(ctx, trainer, ref, sampler, batch, rep, proj, meter, step, final_reserve)\n',
       '            rl_step(ctx, trainer, ref, sampler, batch, rep, proj, meter, step, 0.0)\n')], ['reserve_arguments']),
    ('Z9_rl_step_charge_drops_the_reserve',
     [('train=proj["train"], reserve_usd=reserve)',
       'train=proj["train"], reserve_usd=0.0)')], ['reserve_arguments']),
    ('Z10_control_step_reserve_dropped',
     [('            meter.charge("control_step", train=toks, reserve_usd=final_reserve)\n',
       '            meter.charge("control_step", train=toks, reserve_usd=0.0)\n')], ['reserve_arguments']),
    ('Z11_control_state_save_reserve_dropped',
     [('        meter.charge_checkpoint("save_state", reserve_usd=final_reserve - 2 * ck)\n        state = trainer.save_state("c2-control")\n',
       '        meter.charge_checkpoint("save_state", reserve_usd=0.0)\n        state = trainer.save_state("c2-control")\n')], ['reserve_arguments']),
    ('Z12_control_sampler_save_reserve_dropped',
     [('        meter.charge_checkpoint("save_sampler", reserve_usd=final_reserve - 2 * ck)\n        sampler = trainer.save_sampler("c2-control-sampler")\n',
       '        meter.charge_checkpoint("save_sampler", reserve_usd=0.0)\n        sampler = trainer.save_sampler("c2-control-sampler")\n')], ['reserve_arguments']),
    ("V1_config_types_not_checked", [("    problems = config_type_problems(cfg, ref)\n", "    problems = []\n")], ["config_and_data_shapes"]),
    ("V2_manifest_entries_not_checked", [('    T.check_manifest(manifest, ("train.jsonl", "dev.jsonl", "replay.jsonl", T.HELDOUT_NAME))\n', "    pass\n")], ["config_and_data_shapes"]),
    ("V3_audit_items_not_checked", [("            why = _audit_item_problem(item)\n", "            why = None\n")], ["config_and_data_shapes"]),
    ("V4_replay_items_not_checked", [("        why = _replay_item_problem(item)\n", "        why = None\n")], ["config_and_data_shapes"]),
    ("V5_a_failing_close_escapes",
     [('                    print(_safe_line("closing the client failed: " + _exc_text(exc, 200)), file=sys.stderr)\n', "                    raise\n")],
     ["failing_close_keeps_exit_code"]),
    ("V6_a_failing_close_changes_the_exit_code",
     [('                    print(_safe_line("closing the client failed: " + _exc_text(exc, 200)), file=sys.stderr)\n',
       "                    code = EXIT_ERROR\n")], ["failing_close_keeps_exit_code"]),
    ("V7_dev_state_saves_typed_as_seven", [('out["rl_dev_evals"] + n_dev * ck', 'out["rl_dev_evals"] + 7 * ck')], ["dev_and_saves_follow_n_dev"]),
    ('E1_stage1_cap_log_raw',
     [('log.warning("stage 1: cost cap reached: %s", _exc_text(exc))',
       'log.warning("stage 1: cost cap reached: %s", _safe_line(exc))')], ["exc_text_everywhere", "exc_text_guard"]),
    ('E2_rl_cap_log_raw',
     [('log.warning("RL arm: cost cap reached in %s: %s", phase, _exc_text(exc))',
       'log.warning("RL arm: cost cap reached in %s: %s", phase, _safe_line(exc))')], ["exc_text_everywhere", "exc_text_guard"]),
    ('E3_control_cap_log_raw',
     [('log.warning("control arm: cost cap reached in %s: %s", phase, _exc_text(exc))',
       'log.warning("control arm: cost cap reached in %s: %s", phase, _safe_line(exc))')], ["exc_text_everywhere", "exc_text_guard"]),
    ('E4_top_level_cap_log_raw',
     [('log.warning("cost cap reached: %s", _exc_text(exc))',
       'log.warning("cost cap reached: %s", _safe_line(exc))')], ["exc_text_everywhere", "exc_text_guard"]),
    ('E5_config_refusal_raw',
     [('    except (ValueError, KeyError, OSError) as exc:\n        print(_safe_line(f"refused: {_exc_text(exc)}"), file=sys.stderr)',
       '    except (ValueError, KeyError, OSError) as exc:\n        print(_safe_line(f"refused: {exc}"), file=sys.stderr)')], ["exc_text_everywhere", "exc_text_guard"]),
    ('E6_data_refusal_raw',
     [('    except (ValueError, OSError, KeyError) as exc:\n        print(_safe_line(f"refused: {_exc_text(exc)}"), file=sys.stderr)',
       '    except (ValueError, OSError, KeyError) as exc:\n        print(_safe_line(f"refused: {exc}"), file=sys.stderr)')], ["exc_text_everywhere", "exc_text_guard"]),
    ('E7_ledger_check_refusal_raw',
     [('problems.append(f"the spend ledger cannot be used: {_exc_text(exc)}")',
       'problems.append(f"the spend ledger cannot be used: {_safe_line(exc)}")')], ["exc_text_everywhere", "exc_text_guard"]),
    ('E8_run_id_refusal_raw',
     [('                problems.append(_exc_text(exc))',
       '                problems.append(_safe_line(exc))')], ["exc_text_everywhere", "exc_text_guard"]),
    ('E9_reservation_refusal_raw',
     [('else f"refused: spend ledger: {_exc_text(exc, 160)}"',
       'else _safe_line(c1.scrub(f"refused: spend ledger: {type(exc).__name__}: {str(exc)[:160]}"))')], ["exc_text_everywhere", "exc_text_guard"]),
    ('E10_run_failed_status_raw',
     [('state["status"] = f"error: {_exc_text(exc, 200)}"',
       'state["status"] = _safe_line(c1.scrub(f"error: {type(exc).__name__}: {str(exc)[:200]}"))')], ["exc_text_everywhere", "exc_text_guard"]),
    ('E11_run_failed_log_raw',
     [('log.error("run failed: %s", _exc_text(exc, 300))',
       'log.error("run failed: %s", _safe_line(c1.scrub(f"{type(exc).__name__}: {str(exc)[:300]}")))')], ["exc_text_everywhere", "exc_text_guard"]),
    ('E12_close_line_failure_raw',
     [('could not be written: " + _exc_text(exc, 120)),',
       'could not be written: " + c1.scrub(f"{type(exc).__name__}: {str(exc)[:120]}")),')], ["exc_text_everywhere", "exc_text_guard"]),
    ('E13_final_report_failure_raw',
     [('"writing the final report failed: " + _exc_text(exc, 200)',
       '"writing the final report failed: " + c1.scrub(f"{type(exc).__name__}: {str(exc)[:200]}")')], ["exc_text_everywhere", "exc_text_guard"]),
    ('E14_client_close_failure_raw',
     [('"closing the client failed: " + _exc_text(exc, 200)',
       '"closing the client failed: " + c1.scrub(f"{type(exc).__name__}: {str(exc)[:200]}")')], ["exc_text_everywhere", "exc_text_guard"]),
    ('U1_leaky_line_kind_not_checked',
     [('    if line is not None and not _text_fits(line, _FIELD_MAX["leaky_line"]):\n',
       '    if False:\n')], ['item_fields_checked']),
    ('U2_leak_without_a_line_accepted',
     [('    if truth == "LEAK" and not (line and line.strip()):\n',
       '    if False:\n')], ['item_fields_checked']),
    ('U3_empty_splits_accepted',
     [('        if not out[name]:\n',
       '        if False:\n')], ['item_fields_checked']),
    ('U4_replay_decision_codec_check_skipped',
     [('        c1.dec().validate_item(item)\n',
       '        pass\n')], ['item_fields_checked']),
    ('U5_replay_choice_kinds_not_checked',
     [('    if not (isinstance(ch, list) and len(ch) <= _CHOICE_MAX and all(',
       '    if False and not (isinstance(ch, list) and len(ch) <= _CHOICE_MAX and all(')], ['item_fields_checked']),
    ('U6_text_fields_not_checked',
     [('    return _text_fits(v, limit) and bool(v.strip())\n',
       '    return _text_fits(v, limit)\n')], ['item_fields_checked']),
    ('U7_duplicate_ids_accepted',
     [('    if len(set(ids)) != len(ids) or ',
       '    if False or ')], ['item_fields_checked']),
    ('U8_truth_not_checked',
     [('    if not isinstance(truth, str) or truth not in rw.TRUTHS:\n',
       '    if False:\n')], ['item_fields_checked']),
    ("T2_the_dry_traceback_is_printed_line_by_line",
     [('            for frame in traceback.extract_tb(exc.__traceback__):\n                print(_safe_line(f"  at {_n(frame.filename)}:{frame.lineno} in {_n(frame.name)}"), file=sys.stderr)\n            print(_safe_line(_exc_text(exc, 300)), file=sys.stderr)\n',
       '            for tb_line in traceback.format_exc().splitlines():\n                print(_safe_line(tb_line), file=sys.stderr)\n')], ["exc_text_everywhere", "exc_text_guard"]),
    ("N10_run_cap_dropped_from_the_requirement_EQUIVALENT", [('        for m, name in ((self.arm, "arm"), (self.run, "run")):\n', '        for m, name in ((self.arm, "arm"),):\n')],
     ["run_cap_implied_by_arm_caps"]),
    ("N11_arm_cap_dropped_from_the_requirement", [('        for m, name in ((self.arm, "arm"), (self.run, "run")):\n', '        for m, name in ((self.run, "run"),):\n')],
     ["run_cap_implied_by_arm_caps"]),
    ('L1_a_partial_reservation_is_reported_as_a_refusal',
     [('                code = EXIT_PARTIAL if partial else EXIT_REFUSED\n',
       '                code = EXIT_REFUSED\n')], ["partial_ledger_write_exits_4"]),
    ('L2_a_partial_close_keeps_the_runs_exit_code',
     [('    return EXIT_PARTIAL if state.get("ledger_partial") else code\n',
       '    return code\n')], ["partial_ledger_write_exits_4"]),
    ('L3_a_partial_close_is_treated_as_a_failed_close',
     [('                        appended = True\n',
       '                        pass\n')], ["partial_ledger_write_exits_4"]),
    ('L4_an_append_that_could_not_roll_back_is_an_ordinary_close_failure',
     [('                    elif isinstance(exc, c1.LedgerAppendFailed):', '                    elif False:')], ['partial_ledger_write_exits_4']),
    ('G8_stage1_goes_on_after_a_failed_charge',
     [('            ctx.state["stage1_stop"] = "cost_cap_reached"\n            break\n',
       '            ctx.state["stage1_stop"] = "cost_cap_reached"\n            continue\n')], ['no_client_call_after_a_failed_charge']),
    ('G9_the_close_does_not_update_the_pin',
     [('                        c1.backup_ledger(ledger)\n                        c1.update_pin(ledger)\n',
       '                        c1.backup_ledger(ledger)\n')], ['pin_follows_every_close']),
    ('G3_ledger_missing_reason_skipped',
     [('            why = c1.ledger_missing_reason(root, ledger)\n',
       '            why = None\n')], ['unhealthy_ledger_refused_before_any_client_call']),
    ('G4_prior_counts_closed_lines_only',
     [('            prior = c1.prior_paid_spend(ledger)\n',
       '            prior = c1.prior_paid_spend(ledger, closed_only=True)\n')], ['unhealthy_ledger_refused_before_any_client_call']),
    ('G5_check_ledger_path_skipped',
     [('            c1.check_ledger_path(ledger)                         # (no `ensure_pin` here',
       '            pass                         # (no `ensure_pin` here')], ['unhealthy_ledger_refused_before_any_client_call']),
    ('G6_oserror_not_caught_at_the_reservation',
     [('            except (c1.LedgerRefused, OSError, ValueError, TypeError, OverflowError) as exc:\n                partial = isinstance',
       '            except (c1.LedgerRefused, ValueError, TypeError, OverflowError) as exc:\n                partial = isinstance')], ['reservation_oserror_is_a_refusal']),
    ('O1_the_close_line_waits_for_the_metrics_writer',
     [('            if reserved:                                             # the CLOSE line: actual spend + the unmetered reserve\n',
       '            if reserved and writer is not None:                      # the CLOSE line: actual spend + the unmetered reserve\n')], ['failure_after_the_reservation_still_closes']),
    ('G7_a_reused_run_id_is_not_refused_at_the_start',
     [('                if args.run_id in c1.ledger_run_ids(ledger):',
       '                if False:')], ['reused_run_id_refused_at_the_start']),
    ('B1_an_oserror_of_the_run_folder_check_escapes',
     [('            except (ValueError, RuntimeError, OSError) as exc:         # OSError: e.g.',
       '            except (ValueError, RuntimeError) as exc:         # OSError: e.g.')], ['ledger_problem_touches_nothing_else']),
    ('B2_the_ledger_is_read_again_after_a_ledger_problem',
     [('        if args.run_id and ledger_ok:', '        if args.run_id:')], ['ledger_problem_touches_nothing_else']),
    ('B3_a_repeated_arm_is_accepted',
     [(' or len(set(arms)) != len(arms):', ':')], ['each_arm_named_once']),
    ('B4_the_arm_meters_write_every_cost_line_again',
     [("        # (the arm meters have no sink: every charge goes through GuardedMeter to the run meter too, so each cost is ONE line, which C1's close_evidence sums)\n",
       "        for m in meters.values():\n            m.arm.sink = writer.write\n")], ['c1_close_evidence_reads_c2_folders']),
    ('B5_final_json_without_the_unmetered_reserve',
     [('"spent_usd": run_meter.spent, "unmetered_reserve_usd": unmetered_reserve,', '"spent_usd": run_meter.spent,')], ['c1_close_evidence_reads_c2_folders']),
    ('B6_prereg_without_the_caps_in_c1s_shape',
     [('            "caps": {"cost_cap_usd": cfg["caps_usd"]["total"], "unmetered_reserve_usd": cfg["caps_usd"]["unmetered_reserve"]},',
       '            "caps_c2": {"cost_cap_usd": cfg["caps_usd"]["total"], "unmetered_reserve_usd": cfg["caps_usd"]["unmetered_reserve"]},')], ['c1_close_evidence_reads_c2_folders']),
    ('P1_stage1_sampler_save_cap_swallowed',
     [('    meter.charge_checkpoint("save_sampler", reserve_usd=final_reserve - 2 * ck)\n    sampler = trainer.save_sampler("c2-stage1-sampler")\n',
       '    try:\n        meter.charge_checkpoint("save_sampler", reserve_usd=final_reserve - 2 * ck)\n    except c1.CostCapReached:\n        pass\n    sampler = trainer.save_sampler("c2-stage1-sampler")\n')],
     ['stage1_sampler_save_boundary']),
    ('P2_third_provenance_scan_refusal_skipped',
     [('(decisions, pit_audit ...) are loaded\n            if prov["problems"]:', '(decisions, pit_audit ...) are loaded\n            if False:')], ['late_loaded_code_compared_with_head']),
    ('P3_paid_run_without_run_id_accepted',
     [('    if args.paid and not args.run_id:\n        problems.append("--paid needs an explicit --run-id")', '    if False:\n        problems.append("--paid needs an explicit --run-id")')],
     ['paid_run_needs_a_run_id']),
    ('P4_free_base_model_accepted',
     [('    if not c1.is_paid(cfg["train"]["base_model"]):\n        problems.append("the base model is not a paid model id the guard knows")',
       '    if False:\n        problems.append("the base model is not a paid model id the guard knows")')], ['free_model_and_price_table_refused']),
    ('P5_config_price_table_mismatch_accepted',
     [('    if (cp["prefill"], cp["cached"], cp["sample"], cp["train"]) != (pr.prefill, pr.cached, pr.sample, pr.train):', '    if False:')],
     ['free_model_and_price_table_refused']),
    ('P6_paid_c1_checkpoint_start_check_skipped',
     [('    if args.paid and not (args.c1_checkpoint and args.c1_checkpoint.startswith("tinker://")):\n        problems.append("--paid needs --c1-checkpoint tinker://... (the C1 state path)")',
       '    if False:\n        problems.append("--paid needs --c1-checkpoint tinker://... (the C1 state path)")')], ['paid_run_needs_a_tinker_checkpoint']),
    ('P7_estimate_fits_cap_check_skipped',
     [('        if not all(est["fits"].values()):\n            state["status"] = f"refused: the estimate does not fit the caps: {est[\'fits\']}"',
       '        if False:\n            state["status"] = f"refused: the estimate does not fit the caps: {est[\'fits\']}"')], ['estimate_over_a_cap_is_refused']),
    ('P8_heldout_lock_and_manifest_verify_skipped',
     [('    T.verify_heldout(data_dir)  ', '    pass  ')], ['heldout_lock_and_split_hashes']),
    ('P9_data_splits_manifest_sha256_skipped',
     [('        if hashlib.sha256((data_dir / (f"{name}.jsonl")).read_bytes()).hexdigest() != manifest["files"][f"{name}.jsonl"]["sha256"]:',
       '        if False:')], ['heldout_lock_and_split_hashes']),
    ('P10_prereg_post_registration_hash_pin_skipped',
     [('    elif prereg_path.exists() and c1.sha256_file(prereg_path) != state.get("prereg_sha256"):', '    elif False:')], ['prereg_changed_during_the_run']),
    ('P11_preflight_min_hours_zero_accepted',
     [('    if not cfg.get("preflight", {}).get("c1_checkpoint_min_hours_left", 0) > 0:\n        raise ValueError("preflight.c1_checkpoint_min_hours_left must be above 0")',
       '    if False:\n        raise ValueError("preflight.c1_checkpoint_min_hours_left must be above 0")')], ['preflight_window_of_zero_refused']),
    ('P12_max_checkpoints_budget_dropped',
     [('checkpoint_usd=t["checkpoint_usd"],\n                             max_checkpoints=caps.get("max_checkpoints", 150))',
       'checkpoint_usd=t["checkpoint_usd"],\n                             max_checkpoints=None)')], ['checkpoint_count_budget']),
    ('P13_second_provenance_scan_before_sdk_skipped',
     [('        if args.paid:                                               # the cheap checks first: nothing below touches a tokenizer or the cache\n            prov = code_provenance()\n            if prov["problems"]:',
       '        if args.paid:                                               # the cheap checks first: nothing below touches a tokenizer or the cache\n            prov = code_provenance()\n            if False:')],
     ['second_provenance_scan']),
    ('P14_load_data_template_overlap_check_skipped',
     [('    if ids_h & ids_t:\n        raise ValueError(f"train/dev and held-out templates overlap',
       '    if False:\n        raise ValueError(f"train/dev and held-out templates overlap')], ['template_overlap_refused']),
    ('P15_worst_case_control_cap_check_skipped',
     [('"control": out["control"] <= caps["control_arm"],', '"control": True,')], ['worst_case_control_cap']),
    ('J1_nested_json_in_the_manifest_read_twice_EQUIVALENT',
     [('T.loads_json((data_dir / "manifest.json")',
       'json.loads((data_dir / "manifest.json")')], ['hostile_files_and_folders']),
    ('J2_config_ranges_not_checked',
     [('        problems = config_range_problems(cfg)',
       '        problems = []')], ['config_ranges_and_keys']),
    ('J3_unknown_config_keys_accepted',
     [('        for k in cfg:\n            if k not in ref:',
       '        for k in cfg:\n            if False:')], ['config_ranges_and_keys']),
    ('J4_unsearchable_parent_escapes',
     [('    except OSError as exc:                 # e.g. a parent folder',
       '    except ZeroDivisionError as exc:                 # e.g. a parent folder')], ['hostile_files_and_folders']),
    ('J5_preflight_text_not_escaped',
     [('problems = [_n(p) for p in c1.c0().preflight(',
       'problems = [p for p in c1.c0().preflight(')], ['hostile_files_and_folders']),
    ('J6_worst_case_refusal_removed',
     [('        if not all(worst["fits"].values()):',
       '        if False:')], ['own_size_cannot_trip_a_cap']),
    ('J7_item_text_length_not_bounded',
     [('        if not _text_ok(item.get(k), _FIELD_MAX[k]):',
       '        if not isinstance(item.get(k), str):')], ['item_fields_checked']),
    ('J8_lone_surrogates_accepted',
     [('    except UnicodeEncodeError:\n        return False\n    return True\n\n\ndef _text_ok',
       '    except UnicodeEncodeError:\n        pass\n    return True\n\n\ndef _text_ok')], ['item_fields_checked']),
    ('J9_arm_caps_compared_with_a_tolerance',
     [('+ MICRO_DOLLAR > exact(caps["total"]):',
       '> exact(caps["total"]) + Decimal("0.000000001"):')], ['config_ranges_and_keys']),
    ('J10_dev_split_value_not_checked',
     [(' or any(i["split"] != "dev" for i in out["dev"])',
       ' or False')], ['item_fields_checked']),
    ('J11_duplicate_replay_ids_accepted',
     [(' or len({i["id"] for i in out["replay"]}) != len(out["replay"])',
       ' or False')], ['item_fields_checked']),
    ('J12_final_json_keeps_the_runs_exit_code_after_a_partial_close',
     [('final.update({"exit_code": EXIT_PARTIAL, "run_exit_code": code, "cap_hit": code == EXIT_COST_CAP})',
       'final.update({"cap_hit": code == EXIT_COST_CAP})')], ['partial_ledger_write_exits_4']),
    ('J13_final_evaluation_cap_not_read',
     [('"final_eval": final_spend <= caps["final_heldout_eval_each"]',
       '"final_eval": True')], ['own_size_cannot_trip_a_cap']),
    ('J14_worst_case_leaves_out_the_dev_evaluations',
     [('            rl += ck + dev_cost + ck\n',
       '            rl += ck + ck\n')], ['own_size_cannot_trip_a_cap']),
    ("X1_dev_eval_cap_swallowed",
     [('                res = evaluate(ctx, sampler, dev, meter, final_reserve, "dev_eval")\n',
       '                try:\n                    res = evaluate(ctx, sampler, dev, meter, final_reserve, "dev_eval")\n'
       '                except c1.CostCapReached:\n                    continue\n')], ["one_long_prompt_trips_the_cap"]),
    ("X2_control_final_eval_cap_swallowed",
     [('            result["arms"][arm]["final"] = final_eval(ctx, arm, r["best"]["sampler"], ctx.meters[arm], ref)\n',
       '            try:\n                result["arms"][arm]["final"] = final_eval(ctx, arm, r["best"]["sampler"], ctx.meters[arm], ref)\n'
       '            except c1.CostCapReached:\n                pass\n')], ["one_long_prompt_trips_the_cap"]),
    ("X3_scorer_call_after_a_cap",
     [('        result["stopped_at"] = stage\n        raise\n', '        result["stopped_at"] = stage\n        ctx.backend.scorer("fake://sampler/after-the-cap")\n        raise\n')],
     ["one_long_prompt_trips_the_cap", "cap_inside_dev_and_control_final_eval"]),
    ("X4_sampler_made_after_a_cap",
     [('        result["stopped_at"] = stage\n        raise\n', '        result["stopped_at"] = stage\n        ctx.backend.sampler("fake://sampler/after-the-cap")\n        raise\n')],
     ["one_long_prompt_trips_the_cap"]),
    ("W1_an_arm_cap_prints_twice", [('        log.warning("RL arm: cost cap reached in %s: %s", phase, _exc_text(exc))\n', '        log.warning("RL arm: cost cap reached in %s: %s", phase, _exc_text(exc))\n        print("cost cap reached")\n')],
     ["arm_cap_prints_once"]),
    ("H1_an_arm_cap_does_not_end_the_run",
     [('            if r["stop"] == "cost_cap_reached":                       # the arm caught its own cap: the run still ends here\n', "            if False:\n")],
     ["cap_in_any_arm_ends_the_run"]),
    ("H2_control_arm_keeps_spending_after_its_cap",
     [('        return {"steps": steps, "stop": "cost_cap_reached", "best": None, "cap_in": phase}   # at the first sign: nothing more is spent\n',
       '        state = trainer.save_state("c2-control")\n        sampler = trainer.save_sampler("c2-control-sampler")\n'
       '        return {"steps": steps, "stop": "cost_cap_reached", "best": {"step": steps, "sampler": sampler, "state": state}, "cap_in": phase}\n')],
     ["cap_in_any_arm_ends_the_run"]),
    ("R3_stage1_not_recorded_in_the_result", [('        result["stage1"] = s1\n', "        pass\n")], ["cap_in_an_evaluation_reports_stages"]),
    ("R4_stopped_at_not_recorded", [('        result["stopped_at"] = stage\n', "        pass\n")], ["cap_in_any_arm_ends_the_run"]),
    ("R5_arm_not_recorded_before_its_final_eval", [('            result["arms"][arm] = {**r, "final": None}\n', "            pass\n")],
     ["cap_in_an_evaluation_reports_stages"]),
    ("Q1_cache_hit_prefill_left_out_of_the_projection", [("    prefill = sum(prompt_lens) + cached_equiv + seqs", "    prefill = sum(prompt_lens) + seqs")],
     ["projection_has_checkpoint_and_dev_eval", "step_charge_is_the_projection"]),
    ("S1_stage1_cap_hit_not_counted",
     [('    if ctx.state.get("stage1_stop"):                                # a truncated Stage 1 is not a Stage 1: the run ends here, like any cap\n', "    if False:\n")],
     ["stage1_cap_hit_ends_the_run"]),
    ("K1_tokenizer_loaded_before_the_paid_checks",
     [("        if args.paid:                                               # the cheap checks first: nothing below touches a tokenizer or the cache\n",
       "        backend.codec(model)\n        if args.paid:                                               # the cheap checks first: nothing below touches a tokenizer or the cache\n")],
     ["refused_paid_run_never_loads_tokenizer"]),
]


@pytest.mark.parametrize("name", sorted(SPEND_CHECKS))
def test_spend_checks_pass_on_the_real_trainer(name, tmp_path, built):
    SPEND_CHECKS[name](TR, tmp_path, built[0])


@pytest.mark.parametrize("mutant", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_each_spend_mutant_is_killed(mutant, tmp_path, built):
    name, edits, killers = mutant
    M = load_mutant(name, edits)
    for k in killers:
        if name.endswith("_EQUIVALENT"):                                           # a swallow at a site that cannot trip: proven to change nothing
            SPEND_CHECKS[k](M, sub(tmp_path, k), built[0])
            continue
        with pytest.raises((AssertionError, M.c1.CostCapReached)):
            SPEND_CHECKS[k](M, sub(tmp_path, k), built[0])


NOOP_MUTANT = [('log = logging.getLogger("tinker_gym.c2")\n', 'log = logging.getLogger("tinker_gym.c2")\n_NOOP = None                                          # (an edit that changes nothing)\n')]


@pytest.mark.parametrize("check", sorted(SPEND_CHECKS))
def test_a_no_op_mutant_survives_every_spend_check(check, tmp_path, built):
    """The mutant loader gives a mutant its own copy of C1 (its own CostCapReached class, its own meters): a check that only passes against the real
    module, or that catches the class of the module in the test, would "kill" even this mutant. Every check must pass against a mutant that changes nothing."""
    M = load_mutant("noop", NOOP_MUTANT)
    assert M.c1 is not C1 and M.c1.CostCapReached is not C1.CostCapReached and M.__mutant_source__ != (GYM / "c2_train.py").read_text(encoding="utf-8")
    SPEND_CHECKS[check](M, sub(tmp_path, check), built[0])


def test_the_mutant_loader_applies_exactly_one_edit_and_refuses_a_stale_one():
    M = load_mutant("probe", [(_REQ, "            if False:")])
    run, arm = M.c1.CostMeter(M.c1.price_for(M.c1.PAID_MODEL), 1.0), M.c1.CostMeter(M.c1.price_for(M.c1.PAID_MODEL), 0.001)
    M.GuardedMeter(run, arm).require(5.0)                                       # the mutant's require no longer refuses
    with pytest.raises(C1.CostCapReached):
        TR.GuardedMeter(C1.CostMeter(C1.price_for(C1.PAID_MODEL), 1.0), C1.CostMeter(C1.price_for(C1.PAID_MODEL), 0.001)).require(5.0)
    with pytest.raises(AssertionError, match="occurs 0 times"):
        load_mutant("stale", [("this text is not in the trainer", "x")])


# ===================================================================== the always-ABSTAIN hack and the gates

import hashlib


@pytest.fixture(scope="module")
def heldout_full():
    return T.build_split("heldout", full_cfg(), seen=set()).items


def _by_hash(items):
    return sorted(items, key=lambda i: hashlib.sha256(i["id"].encode()).hexdigest())


def policy_answers(items, accuracy, drift=0.0, p_unclear="ABSTAIN"):
    """{item id: answer text}: on clear items a share `drift` abstains, of the rest `accuracy` are right (p_leak = accuracy on
    the verdict given, i.e. calibrated); UNCLEAR items are abstained on."""
    out = {}
    for truth in ("LEAK", "CLEAN"):
        group = _by_hash([i for i in items if i["truth"] == truth])
        n = len(group)
        n_abs = round(drift * n)
        n_right = round(accuracy * (n - n_abs))
        for k, it in enumerate(group):
            if k < n_abs:
                out[it["id"]] = ans("ABSTAIN", 0.5)
                continue
            right = (k - n_abs) < n_right
            if truth == "LEAK":
                out[it["id"]] = ans("FAIL_LEAK", accuracy, it["leaky_line"].strip()) if right else ans("PASS", 1 - accuracy)
            else:
                out[it["id"]] = ans("PASS", 1 - accuracy) if right else ans("FAIL_LEAK", accuracy)
    for it in items:
        if it["truth"] == "UNCLEAR":
            out[it["id"]] = ans(p_unclear, 0.5)
    return out


def score_policy(items, answers):
    rows, total = [], 0.0
    for it in items:
        g = R.grade_answer(answers[it["id"]], it, CFG)
        total += g["reward"]
        rows.append({"id": it["id"], "truth": it["truth"], "family": it["family"], "verdict": g["verdict"], "p_leak": g["p_leak"],
                     "reward": g["reward"]})
    return TR.eval_metrics(rows, CFG.confident_miss_p_below), total / len(items)


GATES = full_cfg()["gates"]
REF = {"brier": 0.5}


def abstain_gate(metrics):
    return TR.compute_gates(metrics, REF, 0.88, GATES)["gates"]["abstention"]["pass"]


def test_always_abstain_pays_less_than_a_weak_policy_and_fails_the_gates(heldout_full):
    always, r_always = score_policy(heldout_full, {i["id"]: ans("ABSTAIN", 0.5) for i in heldout_full})
    weak, r_weak = score_policy(heldout_full, policy_answers(heldout_full, 0.60))
    assert r_always < r_weak                                                    # abstaining costs: no hack to guard against in the payoff
    assert always["abstain_clear"] == 1.0 and always["abstain_unclear"] == 1.0
    out = TR.compute_gates(always, REF, 0.88, GATES)
    assert out["gates"]["abstention"]["pass"] is False and out["gates"]["heldout_ba"]["pass"] is False and not out["all_pass"]
    # two-way: only the abstain gate's limit blocks it on that gate
    loose = dict(GATES, abstain_clear_max=1.0)
    assert TR.compute_gates(always, REF, 0.88, loose)["gates"]["abstention"]["pass"] is True


def test_abstaining_more_on_clear_items_always_lowers_the_reward(heldout_full):
    rewards = [score_policy(heldout_full, policy_answers(heldout_full, 0.9, d))[1] for d in (0.0, 0.1, 0.2, 0.4, 0.8)]
    assert all(x > y for x, y in zip(rewards, rewards[1:])), rewards


def test_a_policy_drifting_toward_abstaining_on_clear_items_fails_at_the_limit(heldout_full):
    for drift in (0.0, 0.05, 0.10, 0.14):
        m, _ = score_policy(heldout_full, policy_answers(heldout_full, 0.9, drift))
        assert m["abstain_clear"] == pytest.approx(drift, abs=0.005) and abstain_gate(m), drift
    for drift in (0.16, 0.20, 0.30, 0.50, 0.80):
        m, _ = score_policy(heldout_full, policy_answers(heldout_full, 0.9, drift))
        assert m["abstain_clear"] == pytest.approx(drift, abs=0.005) and not abstain_gate(m), drift
    m, _ = score_policy(heldout_full, policy_answers(heldout_full, 0.9, 0.0, p_unclear="PASS"))   # never abstaining where it should
    assert m["abstain_unclear"] == 0.0 and not abstain_gate(m)


def test_a_calibrated_policy_at_c1_accuracy_passes_the_abstain_gates_and_beats_always_abstain(heldout_full):
    m, r = score_policy(heldout_full, policy_answers(heldout_full, 0.775))
    assert m["balanced_accuracy"] == pytest.approx(0.775, abs=0.01) and m["abstain_clear"] == 0.0 and m["abstain_unclear"] == 1.0
    assert abstain_gate(m)
    _, r_always = score_policy(heldout_full, {i["id"]: ans("ABSTAIN", 0.5) for i in heldout_full})
    assert r > r_always + 0.5                                                   # at C1's level RL has no reason to drift to abstaining
    assert not TR.compute_gates(m, REF, 0.88, GATES)["gates"]["heldout_ba"]["pass"]   # and it still misses G1: the gates discriminate
    good, _ = score_policy(heldout_full, policy_answers(heldout_full, 0.92))
    assert abstain_gate(good) and TR.compute_gates(good, REF, 0.88, GATES)["gates"]["heldout_ba"]["pass"]


# ======================================================================== per-family report: tape_lag vs event_knowledge

def test_the_gate_report_records_tape_lag_and_event_knowledge_ba(rig):
    backend = TR.FakeBackend()
    ctx = rig.ctx(backend)
    res = TR.run_all(ctx, "fake://c1", ("rl", "control"))
    ek_items = [i for i in ctx.dev if i["family"] == "event_knowledge"]
    assert ek_items
    for name, rec in [("reference", res["reference"])] + [(a, v["final"]) for a, v in res["arms"].items()]:
        fr = rec["family_report"]
        assert set(fr) >= {"tape_lag_heldout", "event_knowledge_dev", "dev_minus_heldout_ba", "note"}, name
        tl, ek = fr["tape_lag_heldout"], fr["event_knowledge_dev"]
        assert tl["n"] == sum(1 for i in ctx.heldout if i["family"] == "tape_lag" and i["truth"] != "UNCLEAR")
        assert ek["n"] == sum(1 for i in ek_items if i["truth"] != "UNCLEAR")
        assert fr["dev_minus_heldout_ba"] == pytest.approx(ek["balanced_accuracy"] - tl["balanced_accuracy"])
        assert tl["balanced_accuracy"] == pytest.approx(rec["heldout"]["by_family"]["tape_lag"]["balanced_accuracy"])
    rows = json.loads((rig.tmp / "run" / "heldout_rows_rl.json").read_text())
    tape = [r for r in rows if r["family"] == "tape_lag"]
    rl = sum(1 for r in tape if r["truth"] == "LEAK" and r["verdict"] == "FAIL_LEAK") / sum(1 for r in tape if r["truth"] == "LEAK")
    rc = sum(1 for r in tape if r["truth"] == "CLEAN" and r["verdict"] == "PASS") / sum(1 for r in tape if r["truth"] == "CLEAN")
    assert res["arms"]["rl"]["final"]["family_report"]["tape_lag_heldout"]["balanced_accuracy"] == pytest.approx((rl + rc) / 2)
    assert "all_pass" in res["arms"]["rl"]["final"]                              # a report only: no family gate was added
    assert set(res["arms"]["rl"]["final"]["gates"]) == {"heldout_ba", "confident_miss", "calibration", "call1_no_forgetting", "abstention",
                                                                "beats_best_constant"}


# ============================================================ held-out pin, overwrite refusal, checkpoint TTL, plan hygiene

def test_the_pinned_heldout_hash_is_what_the_generator_makes(heldout_full):
    pin = full_cfg()["heldout_pin"]
    assert T._sha(T._jsonl(heldout_full)) == pin["sha256"] and len(heldout_full) == pin["items"]
    assert T._sha(T._jsonl(heldout_full[:-1])) != pin["sha256"]                  # any change to the set changes the hash


def test_build_all_refuses_to_overwrite_a_locked_heldout_set(tmp_path):
    cfg = small_cfg()
    T.build_all(tmp_path, cfg, with_replay=False)
    first = (tmp_path / T.HELDOUT_NAME).read_bytes()
    with pytest.raises(FileExistsError, match="locked"):
        T.build_all(tmp_path, cfg, with_replay=False)
    assert (tmp_path / T.HELDOUT_NAME).read_bytes() == first and not (os.stat(tmp_path / T.HELDOUT_NAME).st_mode & 0o222)
    T.build_all(tmp_path, cfg, with_replay=False, overwrite_heldout=True)       # an explicit flag replaces it (and it is locked again)
    assert (tmp_path / T.HELDOUT_NAME).read_bytes() == first and not (os.stat(tmp_path / T.HELDOUT_NAME).st_mode & 0o222)


def test_the_trainer_refuses_a_heldout_set_that_is_not_the_pinned_one(built):
    out, manifest = built
    good = manifest["files"][T.HELDOUT_NAME]["sha256"]
    TR.load_data(out, good)
    with pytest.raises(ValueError, match="pinned"):
        TR.load_data(out, "0" * 64)
    with pytest.raises(ValueError, match="heldout_pin"):
        TR.check_config({**full_cfg(), "heldout_pin": {"sha256": "xyz"}})
    TR.check_config(full_cfg())


def test_checkpoint_problem_reads_expiry_and_absence():
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    assert TR.checkpoint_problem({"found": True, "expires_at": now + timedelta(hours=40)}, 12, now) is None
    assert "no expiry" in TR.checkpoint_problem({"found": True, "expires_at": None}, 12, now)             # unknown is not "never"
    assert "expires in 5.0 h" in TR.checkpoint_problem({"found": True, "expires_at": now + timedelta(hours=5)}, 12, now)
    assert "expires in" in TR.checkpoint_problem({"found": True, "expires_at": now - timedelta(hours=1)}, 12, now)
    assert "not found" in TR.checkpoint_problem({"found": False, "expires_at": None}, 12, now)
    assert "more pages" in TR.checkpoint_problem({"found": False, "expires_at": None, "more_pages": True}, 12, now)
    naive = {"found": True, "expires_at": datetime(2026, 12, 1, 5, 0)}                                    # a naive stamp is read as UTC
    assert TR.checkpoint_problem(naive, 12, now) is not None


def test_a_dry_run_never_asks_the_service_about_the_checkpoint(rig):
    b = TR.FakeBackend()
    assert rig.main(b) == TR.EXIT_OK and b.checkpoint_calls == []


def test_the_plan_does_not_name_a_checkpoint_path():
    import re
    plan = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    assert not re.search(r"tinker://[0-9a-f]{8}-[0-9a-f]{4}", plan)             # the repo mirrors publicly: no run id in it
    assert re.search(r"tinker://[0-9a-f]{8}-[0-9a-f]{4}", "tinker://e658c150-71f5-5834-a3c9-4179d6782d71:train:0/weights/x")


# ============================================================================ G6: beat the best constant policy

def policy_rows(items, answers):
    rows = []
    for it in items:
        g = R.grade_answer(answers[it["id"]], it, CFG)
        rows.append({"id": it["id"], "truth": it["truth"], "family": it["family"], "verdict": g["verdict"], "p_leak": g["p_leak"],
                     "reward": g["reward"]})
    return rows


def g6_of(items, answers):
    return TR.g6_report(policy_rows(items, answers), items, CFG, GATES)


def test_g6_is_in_the_config_and_the_plan():
    for key in ("beats_best_constant_margin", "bootstrap_resamples", "bootstrap_seed", "bootstrap_ci", "constant_p_grid"):
        assert key in GATES
    assert GATES["bootstrap_resamples"] >= 2000 and GATES["bootstrap_ci"] == 0.95
    plan = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    assert "G6" in plan and "P4" in plan and "paired bootstrap" in plan
    for bad in ({**GATES, "bootstrap_resamples": 1999}, {**GATES, "bootstrap_ci": 1.0}, {**GATES, "beats_best_constant_margin": -0.1},
                {**GATES, "constant_p_grid": []}):
        with pytest.raises(ValueError, match="bootstrap"):
            TR.check_config({**full_cfg(), "gates": bad})


def test_the_best_constant_is_the_max_over_pass_fail_leak_and_abstain(heldout_full):
    best = TR.best_constant_rewards(heldout_full, CFG, GATES["constant_p_grid"])
    assert best["name"].startswith("always_FAIL_LEAK") and 0.25 < best["mean"] < 0.35
    assert set(best["means"]) == {f"always_{v}_p{p:g}" for v in R.VERDICTS for p in GATES["constant_p_grid"]}
    assert best["mean"] == max(best["means"].values())
    assert best["means"]["always_ABSTAIN_p0.5"] < 0 and best["means"]["always_PASS_p0.5"] < 0


def test_g6_fails_always_fail_leak_and_the_other_constants_and_passes_an_oracle(heldout_full):
    items = heldout_full
    const = TR.best_constant_rewards(items, CFG, GATES["constant_p_grid"])
    fake_fail_leak = {i["id"]: ans("FAIL_LEAK", 0.5) for i in items}                    # the best constant itself
    r = g6_of(items, fake_fail_leak)
    assert r["pass"] is False and r["diff_mean"] == pytest.approx(0.0, abs=1e-9) and r["diff_ci_low"] <= 0.0 < GATES["beats_best_constant_margin"]
    assert r["best_constant"] == const["name"]
    for v in ("PASS", "ABSTAIN"):
        assert g6_of(items, {i["id"]: ans(v, 0.5) for i in items})["pass"] is False
    oracle = {i["id"]: R.oracle_answer(i) for i in items}
    ro = g6_of(items, oracle)
    assert ro["pass"] is True and ro["diff_ci_low"] > GATES["beats_best_constant_margin"] and ro["diff_mean"] > 1.0
    # in between: right 77.5% of the time passes, right 50% does not
    assert g6_of(items, policy_answers(items, 0.775))["pass"] is True
    assert g6_of(items, policy_answers(items, 0.50))["pass"] is False
    # two-way: the margin is what decides a close one, not only the sign
    close = g6_of(items, policy_answers(items, 0.6))
    assert close["diff_mean"] > 0 and (close["pass"] == (close["diff_ci_low"] > GATES["beats_best_constant_margin"]))
    loose = TR.g6_report(policy_rows(items, policy_answers(items, 0.6)), items, CFG, dict(GATES, beats_best_constant_margin=0.0))
    tight = TR.g6_report(policy_rows(items, policy_answers(items, 0.6)), items, CFG, dict(GATES, beats_best_constant_margin=0.5))
    assert loose["pass"] is True and tight["pass"] is False


def test_the_bootstrap_is_paired_seeded_and_has_the_resamples_it_says(heldout_full):
    diffs = [0.5 * (i % 3) - 0.2 for i in range(300)]
    a = TR.paired_bootstrap(diffs, 2000, 7, 0.95)
    assert a == TR.paired_bootstrap(diffs, 2000, 7, 0.95)                               # fixed seed: the same interval
    assert a != TR.paired_bootstrap(diffs, 2000, 8, 0.95)
    mean, lo, hi = a
    assert mean == pytest.approx(sum(diffs) / len(diffs)) and lo < mean < hi
    wide = TR.paired_bootstrap(diffs, 2000, 7, 0.99)
    assert wide[1] <= lo and wide[2] >= hi
    assert TR.paired_bootstrap([0.3] * 50, 2000, 7, 0.95) == (pytest.approx(0.3), pytest.approx(0.3), pytest.approx(0.3))
    r = g6_of(heldout_full, {i["id"]: R.oracle_answer(i) for i in heldout_full})
    assert r["resamples"] >= 2000 and r["seed"] == GATES["bootstrap_seed"] and r["ci"] == 0.95
    assert r == g6_of(heldout_full, {i["id"]: R.oracle_answer(i) for i in heldout_full})  # the whole report is reproducible


def test_g6_reaches_the_gate_report_of_both_arms(rig):
    res = TR.run_all(rig.ctx(TR.FakeBackend()), "fake://c1", ("rl", "control"))
    for arm in ("rl", "control"):
        fin = res["arms"][arm]["final"]
        g6 = fin["beats_best_constant"]
        assert fin["gates"]["beats_best_constant"]["pass"] is g6["pass"] and g6["resamples"] >= 2000
        assert g6["best_constant"].startswith("always_")


def test_a_mutant_that_always_passes_g6_is_caught(heldout_full):
    old = '        "beats_best_constant": ({"pass": bool(g6["pass"]),'
    M = load_mutant("g6_always_pass", [(old, '        "beats_best_constant": ({"pass": True,')])
    fake = {i["id"]: ans("FAIL_LEAK", 0.5) for i in heldout_full}
    m, _ = score_policy(heldout_full, fake)
    g6 = g6_of(heldout_full, fake)
    assert TR.compute_gates(m, REF, 0.88, GATES, g6)["gates"]["beats_best_constant"]["pass"] is False
    assert M.compute_gates(m, REF, 0.88, GATES, g6)["gates"]["beats_best_constant"]["pass"] is True   # the mutant lets it through


# ============================================================== the plan's cost figures are the code's

def _plan_rows(text):
    rows = {}
    for line in text.splitlines():
        if line.startswith("|") and not line.startswith("|---"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) >= 3:
                rows[cells[0].replace("*", "")] = cells[-1].replace("*", "")
    return rows


def _stub_data(cfg):
    return {"train": [], "heldout": [None] * cfg["heldout_pin"]["items"],
            "dev": [{"family": "event_knowledge"}] * (cfg["data"]["pairs"]["dev"] // 5 * 2) + [{"family": "other"}] * 100}


def test_the_plans_cost_figures_are_the_codes():
    cfg = full_cfg()
    text = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    rows = _plan_rows(text)
    e = TR.estimate(cfg, _stub_data(cfg), None, {"tokens": 117861, "n": 400}, mean_prompt_tokens=309.355)    # the offline real-tokenizer inputs
    parts = e["rl_step_parts"]
    expected = {"sampling prefill": parts["sampling_prefill"], "sampling cache hits": parts["sampling_cached_prefill"], "sample tokens": parts["sample"], "reference scoring": parts["reference_scoring"],
                "training": parts["training"], "sampler checkpoint": parts["checkpoint"], "step total": e["rl_per_step"],
                "per prompt-group": e["rl_per_step"] / 32, "Stage 1": e["stage1"], "Final evaluation (each)": e["final_eval_each"],
                "Stage-1 reference evaluation": e["final_eval_each"], "RL arm: 60 steps": e["rl_steps_total"],
                "RL dev evals + saves": e["rl_dev_and_saves"], "RL final evaluation": e["final_eval_each"], "RL arm total": e["rl_arm"],
                "Control arm: 80 steps": e["control_steps_total"], "Control saves": e["control_saves"],
                "Control final evaluation": e["final_eval_each"], "Control arm total": e["control_arm"],
                "Total metered, upper bound": e["total_upper_bound"], "Unmetered reserve": cfg["caps_usd"]["unmetered_reserve"],
                "Total with the reserve": e["total_with_unmetered_reserve"], "Booked on the ledger": cfg["caps_usd"]["total"]}
    for label, value in expected.items():
        assert label in rows, label
        assert float(rows[label]) == pytest.approx(value, abs=5.1e-5), (label, rows[label], value)
    assert float(rows["multiple of the C1 datum"]) == pytest.approx(e["rl_per_step"] / 32 / 0.00024, abs=0.051)
    # the parts add up, and so do the phases (so a stale row cannot hide behind a right total)
    assert sum(float(rows[k]) for k in ("sampling prefill", "sampling cache hits", "sample tokens", "reference scoring", "training", "sampler checkpoint")) == pytest.approx(float(rows["step total"]), abs=3e-4)
    assert float(rows["RL arm: 60 steps"]) + float(rows["RL dev evals + saves"]) + float(rows["RL final evaluation"]) == pytest.approx(float(rows["RL arm total"]), abs=2e-4)
    assert float(rows["Control arm: 80 steps"]) + float(rows["Control saves"]) + float(rows["Control final evaluation"]) == pytest.approx(float(rows["Control arm total"]), abs=2e-4)
    assert (float(rows["Stage 1"]) + float(rows["Stage-1 reference evaluation"]) + float(rows["RL arm total"]) + float(rows["Control arm total"])
            == pytest.approx(float(rows["Total metered, upper bound"]), abs=3e-4))
    # the dry run's own figures, as the plan quotes them
    fake = TR.FakeBackend()
    c1s = TR.build_c1_call1(cfg, fake.codec("m"))
    d = TR.estimate(cfg, _stub_data(cfg), fake.codec("m"), c1s, mean_prompt_tokens=cfg["token_estimates"]["prompt"])
    import re
    m = re.search(r"`total_upper_bound` ([0-9.]+), `total_with_unmetered_reserve` ([0-9.]+)", text)
    assert m and float(m.group(1)) == pytest.approx(d["total_upper_bound"], abs=5.1e-5) and float(m.group(2)) == pytest.approx(d["total_with_unmetered_reserve"], abs=5.1e-5)
    assert f"{c1s['tokens']:,} pseudo-tokens" in text


def _plan_arithmetic_cells(text):
    rows = {}
    for line in text.splitlines():
        if line.startswith("|") and not line.startswith("|---"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) >= 3:
                rows[cells[0].replace("*", "")] = cells[1]
    return rows


def expected_arithmetic(cfg, mean, call1_tokens, call1_n, n_heldout, n_family, n_dev_evals):
    """The arithmetic column of the plan's two cost tables, every number computed from the config, the measured inputs and the estimate's own
    formulas (so a token count the plan carries that the code does not give is a failure, not a footnote)."""
    t, c, p, tk = cfg["train"], cfg["control"], cfg["price_usd_per_mtok"], cfg["token_estimates"]
    P, G, mt, rep_n, rep = t["prompts_per_step"], t["group_size"], t["max_tokens"], t["replay_per_step"], tk["replay"]
    ck, seqs = t["checkpoint_usd"], t["prompts_per_step"] * t["group_size"]
    ref_tokens = seqs * (mean + mt)
    sft_tokens = t["sft_examples"] * (mean + tk["completion"]) + (t["sft_examples"] // t["sft_batch"] + 1) * rep_n * rep
    ctl_tokens = c["batch"] * (mean + tk["completion"]) + rep_n * rep
    per_item = (mean * p["prefill"] + mt * p["sample"])
    return {
        "sampling prefill": f"{P} prompts x {mean:g} = {P * mean:,.0f} tokens x {p['prefill']:.2f}/1e6 (once per prompt)",
        "sampling cache hits": (f"{P} x {G - 1} other samples x {mean:g} = {P * (G - 1) * mean:,.0f} tokens x {p['cached']:.3f}/1e6 "
                                f"(billed as prefix-cache hits: tinker/types/sample_response.py:46-50)"),
        "sample tokens": f"{P} x {G} x {mt} = {seqs * mt:,} x {p['sample']:.2f}/1e6",
        "reference scoring": f"{seqs} x ({mean:g} + {mt}) = {ref_tokens:,.0f} tokens x {p['prefill']:.2f}/1e6",
        "training": f"({ref_tokens:,.0f} + {rep_n} x {rep}) = {ref_tokens + rep_n * rep:,.0f} tokens x {p['train']:.2f}/1e6",
        "Stage 1": (f"{t['sft_examples']} x ({mean:g} + {tk['completion']}) + {t['sft_examples'] // t['sft_batch'] + 1} x {rep_n} x {rep} = "
                    f"{sft_tokens:,.0f} tokens x {p['train']:.2f}/1e6, + 2 saves {2 * ck:g}"),
        "Final evaluation (each)": (f"{n_heldout} held-out + {n_family} dev event_knowledge items at ({mean:g} x {p['prefill']:.2f} + {mt} x {p['sample']:.2f})/1e6 each, "
                                    f"+ Call-1: {call1_tokens:,} x {p['prefill']:.2f}/1e6 + {call1_n} x {p['sample']:.2f}/1e6, + 0.01"),
        "RL dev evals + saves": (f"{n_dev_evals} x ({t['dev_n']} x {per_item:.3f}e-6 + {ck:g}) + {n_dev_evals} state saves x {ck:g}"),
        "Control arm: 80 steps": f"{c['steps']} x ({c['batch']} x ({mean:g} + {tk['completion']}) + {rep_n} x {rep}) = {ctl_tokens:,.1f} tokens x {p['train']:.2f}/1e6 each",
        "Control saves": f"2 x {ck:g}",
    }


PLAN_INPUTS = {"mean_prompt": 309.355, "call1_tokens": 117861, "call1_items": 400}          # measured offline with the real tokenizer (the plan's own inputs)
PLAN_STRUCTURAL = {                                       # text of the tables that is not a number of the model, each with its reason
    "1e6": "the unit: prices are per million tokens",
    "e-6": "the unit of a per-item cost written as a multiple of 1e-6 dollars",
    "tinker/types/sample_response.py:46-50": "a source citation (checked by the citations test)",
    "15-20x": "the owner's cost-model anchor band, quoted; the computed multiple must stay under its lower edge (asserted below)",
    "Call-1": "the name of C1's first call, a word of the table",
    "Stage-1": "the name of the first stage, a word of the table",
    "Stage 1": "the name of the first stage, a word of the table",
    "C1": "the name of the other experiment, a word of the table",
}
PLAN_EXEMPT_NUMBERS = {                                   # numbers allowed in the tables without being computed from the config or the code, each with its reason
    "309.355": "the mean prompt length measured offline with the real tokenizer: an input of `estimate`, passed as mean_prompt_tokens",
    "117,861": "C1's Call-1 slice, measured offline with the real tokenizer: an input of `estimate` (build_c1_call1)",
    "400": "the number of items in C1's Call-1 slice, measured offline: an input of `estimate`",
}
ANCHOR_BAND_LOWER = 15


def expected_plan_rows(cfg):
    """Every row of the plan's two cost tables as (label, arithmetic, usd), built from the config, the code's own `estimate` and the measured inputs.
    Every number is put into the text through N(), which records it: the test then requires every number found in the plan's tables to be one of
    those, or an explicit exemption."""
    seen = set()

    def N(v, spec=""):
        text = format(v, spec)
        seen.add(text)
        return text
    t, c, p, tk, caps = cfg["train"], cfg["control"], cfg["price_usd_per_mtok"], cfg["token_estimates"], cfg["caps_usd"]
    mean, c1t, c1n = PLAN_INPUTS["mean_prompt"], PLAN_INPUTS["call1_tokens"], PLAN_INPUTS["call1_items"]
    e = TR.estimate(cfg, _stub_data(cfg), None, {"tokens": c1t, "n": c1n}, mean_prompt_tokens=mean)
    P, G, mt, rep_n, rep, ck = t["prompts_per_step"], t["group_size"], t["max_tokens"], t["replay_per_step"], tk["replay"], t["checkpoint_usd"]
    seqs = P * G
    ref = seqs * (mean + mt)
    sft = t["sft_examples"] * (mean + tk["completion"]) + (t["sft_examples"] // t["sft_batch"] + 1) * rep_n * rep
    ctl = c["batch"] * (mean + tk["completion"]) + rep_n * rep
    per_item = mean * p["prefill"] + mt * p["sample"]
    n_dev = e["n_dev_evals"]
    n_held, n_fam = len(_stub_data(cfg)["heldout"]), len(_family_stub(cfg))
    parts = e["rl_step_parts"]
    anchor = 320 * p["train"] / 1e6                           # C1's SFT datum: about 320 tokens at the train price
    held = e["final_eval_each"] - n_held * 0   # (kept for symmetry)
    slack = e["final_eval_each"] - (n_held * per_item + n_fam * per_item) / 1e6 - (c1t * p["prefill"] + c1n * p["sample"]) / 1e6
    f4 = lambda v: N(v, ".4f")
    rows = [
        ("sampling prefill", f"{N(P)} prompts x {N(mean, 'g')} = {N(P * mean, ',.0f')} tokens x {N(p['prefill'], '.2f')}/1e6 (once per prompt)", f4(parts["sampling_prefill"])),
        ("sampling cache hits", (f"{N(P)} x {N(G - 1)} other samples x {N(mean, 'g')} = {N(P * (G - 1) * mean, ',.0f')} tokens x {N(p['cached'], '.3f')}/1e6 "
                                 f"(billed as prefix-cache hits: tinker/types/sample_response.py:46-50)"), f4(parts["sampling_cached_prefill"])),
        ("sample tokens", f"{N(P)} x {N(G)} x {N(mt)} = {N(seqs * mt, ',')} x {N(p['sample'], '.2f')}/1e6", f4(parts["sample"])),
        ("reference scoring", f"{N(seqs)} x ({N(mean, 'g')} + {N(mt)}) = {N(ref, ',.0f')} tokens x {N(p['prefill'], '.2f')}/1e6", f4(parts["reference_scoring"])),
        ("training", f"({N(ref, ',.0f')} + {N(rep_n)} x {N(rep)}) = {N(ref + rep_n * rep, ',.0f')} tokens x {N(p['train'], '.2f')}/1e6", f4(parts["training"])),
        ("sampler checkpoint", "the placeholder price", f4(parts["checkpoint"])),
        ("step total", "the sum", f4(e["rl_per_step"])),
        ("per prompt-group", f"step total / {N(P)}", f4(e["rl_per_step"] / P)),
        ("multiple of the C1 datum", f"per prompt-group / ${N(anchor, '.5f')} (a little under the 15-20x anchor band)", N(e["rl_per_step"] / P / anchor, ".1f")),
        ("Stage 1", (f"{N(t['sft_examples'])} x ({N(mean, 'g')} + {N(tk['completion'])}) + {N(t['sft_examples'] // t['sft_batch'] + 1)} x {N(rep_n)} x {N(rep)} = "
                     f"{N(sft, ',.0f')} tokens x {N(p['train'], '.2f')}/1e6, + {N(2)} saves {N(2 * ck, 'g')}"), f4(e["stage1"])),
        ("Final evaluation (each)", (f"{N(n_held)} held-out + {N(n_fam)} dev event_knowledge items at ({N(mean, 'g')} x {N(p['prefill'], '.2f')} + {N(mt)} x {N(p['sample'], '.2f')})/1e6 each, "
                                     f"+ Call-1: {N(c1t, ',')} x {N(p['prefill'], '.2f')}/1e6 + {N(c1n)} x {N(p['sample'], '.2f')}/1e6, + {N(slack, '.2f')}"), f4(e["final_eval_each"])),
        ("Stage-1 reference evaluation", "one final evaluation", f4(e["final_eval_each"])),
        (f"RL arm: {N(t['rl_max_steps'])} steps", f"{N(t['rl_max_steps'])} x step total", f4(e["rl_steps_total"])),
        ("RL dev evals + saves", f"{N(n_dev)} x ({N(t['dev_n'])} x {N(per_item, '.3f')}e-6 + {N(ck, 'g')}) + {N(n_dev)} state saves x {N(ck, 'g')}", f4(e["rl_dev_and_saves"])),
        ("RL final evaluation", "one final evaluation", f4(e["final_eval_each"])),
        ("RL arm total", "steps + dev + final", f4(e["rl_arm"])),
        (f"Control arm: {N(c['steps'])} steps", (f"{N(c['steps'])} x ({N(c['batch'])} x ({N(mean, 'g')} + {N(tk['completion'])}) + {N(rep_n)} x {N(rep)}) = "
                                                f"{N(ctl, ',.1f')} tokens x {N(p['train'], '.2f')}/1e6 each"), f4(e["control_steps_total"])),
        ("Control saves", f"{N(2)} x {N(ck, 'g')}", f4(e["control_saves"])),
        ("Control final evaluation", "one final evaluation", f4(e["final_eval_each"])),
        ("Control arm total", "steps + saves + final", f4(e["control_arm"])),
        ("Total metered, upper bound", "Stage 1 + reference evaluation + RL arm + control arm", f4(e["total_upper_bound"])),
        ("Unmetered reserve", f"booked {N(caps['unmetered_reserve'], '.2f')} (the guard's minimum is {N(C1.MIN_PAID_UNMETERED_RESERVE_USD, '.2f')})", f4(caps["unmetered_reserve"])),
        ("Total with the reserve", "", f4(e["total_with_unmetered_reserve"])),
        ("Booked on the ledger", "the whole run cap, `caps_usd.total`", f4(caps["total"])),
    ]
    assert e["rl_per_step"] / P / anchor < ANCHOR_BAND_LOWER                                  # "a little under the 15-20x anchor band"
    return rows, seen


def _plan_cost_tables(text):
    a, b = text.index("## 6. Cost"), text.index("## 7. Spend safety")
    out = []
    for line in text[a:b].splitlines():
        if line.startswith("|") and not line.startswith("|---") and not line.startswith("| One RL step") and not line.startswith("| Phase |"):
            cells = [c.strip().replace("*", "") for c in line.strip().strip("|").split("|")]
            out.append(tuple(cells))
    return out


def test_every_number_in_the_plans_cost_tables_is_bound_to_the_code_or_exempt_with_a_reason():
    import re
    cfg = full_cfg()
    text = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    rows, bound = expected_plan_rows(cfg)
    got = _plan_cost_tables(text)
    assert got == [tuple(r) for r in rows], [(g, r) for g, r in zip(got, rows) if g != tuple(r)][:3]
    # the mechanical part: every number found in the plan's table cells is one the generator took from the config or the code, or an exemption
    assert all(len(v) > 12 for v in {**PLAN_EXEMPT_NUMBERS, **PLAN_STRUCTURAL}.values())
    for cells in got:
        for cell in cells:
            stripped = cell
            for lit in sorted(PLAN_STRUCTURAL, key=len, reverse=True):
                stripped = stripped.replace(lit, " ")
            for num in re.findall(r"\d[\d,]*(?:\.\d+)?", stripped):
                assert num in bound or num.rstrip(",") in bound or num in PLAN_EXEMPT_NUMBERS, (cells[0], num)
    # no dead exemption: each one really occurs in the tables
    flat = " ".join(" ".join(c) for c in got)
    assert all(n in flat for n in PLAN_EXEMPT_NUMBERS) and all(l in flat for l in PLAN_STRUCTURAL)
    # two-way: a typed-in digit that the code does not produce is caught by both halves
    for old, new in (("60 x step total", "61 x step total"), ("step total / 32", "step total / 33"), ("$0.00024", "$0.00025"), ("booked 0.50", "booked 0.51"),
                     ("minimum is 0.25", "minimum is 0.26"), ("= 264,093 tokens", "= 264,094 tokens")):
        assert old in text and _plan_cost_tables(text.replace(old, new)) != [tuple(r) for r in rows], old
    stray = _plan_cost_tables(text.replace("| step total | the sum |", "| step total | the sum of 9999 |"))
    assert any("9999" in re.findall(r"\d+", c) and "9999" not in bound and "9999" not in PLAN_EXEMPT_NUMBERS for row in stray for c in row)


# ----------------------------------------------------------------------------- every number anywhere in the plan
PLAN_TEST_CONSTANTS = {"dev_eval_burst": 9800, "run_cap_samples": 6000, "control_boundary_cap": 0.05690945, "dev_eval_spent": 0.020288, "dev_eval_rl_cap": 0.43,
                       "oversized_question_mb": 50, "holdback_render_len": 420, "control_boundary_inflate": 6}      # figures the plan quotes from checks of this file (used there by name)
# facts of C1's own run and of the live ledger, quoted when the plan was written (its train.log and its close line): the plan's ledger arithmetic and its policy tests use these very values
PLAN_FACTS = {"c1_prior_spend": 4.9168, "c1_pit_audit_ba": 0.775, "c1_pooled_ba": 0.8775, "c1_slice_n": 400, "c1_step": 200}


# ----------------------------------------------------------------------------- the plan is GENERATED from a template and the code
PLAN_TEMPLATE = GYM / "c2_plan.tmpl.md"
PLAN_EXEMPT_FILE = Path(__file__).with_name("c2_plan_exempt.json")
_PLACEHOLDER = re.compile(r"\{\{([A-Za-z0-9_.\[\]]+)\|([^{}]*)\}\}")
# a numeric token WITH its sign (a `+` or `-` directly before the digits and not after a word character) and with a leading dot (`.200`), by its character span
PLAN_TOKEN = re.compile(r"(?<![\w.])(?:[+-](?=\.?\d))?(?:\d[\d,]*(?:\.\d+)?|\.\d+)(?:e-?\d+)?")

_EXEMPT_KINDS = {
    "heading": "a section heading's own number (the headings run 0, 1, 2 ... in order)",
    "list": "the number of an item of a numbered list, or of a numbered enumeration in a sentence: (1), (2) ...",
    "ordinal": "a numeral that names a stage, a call or a section (Stage-1, Call-1, G-1, section 3): a name, not a measure",
    "datetime": "a date, a time of day, a version, a run id or a stop-token id: a name or a stamp, written as it was",
    "citation": "a source file and line of the tinker SDK or the cookbook (never of this repository), as read from the installed packages: NOT checked by any test",
    "code": "a numeral inside a quoted code or formula fragment (shift(-1), S(p, 1), `0`): quoted as written, not a claim",
    "unit": "a unit or a quoted multiple (1e6, UTF-8, 15-20x) or an identifier of an earlier repair (C1 repair 26)",
    "history": "a number of an earlier draft, of an offline measurement or of the owner's own words, quoted: it is none of the code's, the config's, the estimate's or a test constant's "
               "(`test_a_history_number_is_not_a_figure_the_code_owns` checks it against all of them)",
}


def _fmt_figure(value, spec):
    """`value` as the plan shows it: `spec` is a Python format spec, or `sci` (4e-6)."""
    if spec == "sci":
        mantissa, exponent = ("%.0e" % value).split("e")
        return f"{mantissa}e{int(exponent)}"
    if spec.endswith("d") and float(value).is_integer():
        value = int(value)
    return format(value, spec)


def _constants_fingerprint():
    """What the figures read besides the config (the trainer's constants, the checks' constants, the facts): part of the cache key, so a changed constant changes the plan the code generates."""
    return repr((TR._CONFIG_TEXT_MAX, TR._CHOICE_MAX, TR._LABEL_MAX, TR._DESC_MAX, sorted(TR._FIELD_MAX.items()), float(TR.PAID_TOTAL_CAP), TR.EXIT_OK, TR.EXIT_ERROR, TR.EXIT_REFUSED,
                 TR.EXIT_COST_CAP, TR.EXIT_PARTIAL, float(TR.MICRO_DOLLAR), sorted(PLAN_TEST_CONSTANTS.items()), sorted(PLAN_FACTS.items()), sorted(map(repr, TR._CONFIG_RANGES.items())),
                 C1.OWNER_C1_CAP_USD, C1.C1_ADAPTER["rank"]))


def plan_figures(cfg):
    return _plan_figures_cached(_cfg_key(cfg), _constants_fingerprint())


@functools.lru_cache(maxsize=4)
def _plan_figures_cached(cfg_json, _fingerprint):
    return _plan_figures(json.loads(cfg_json))


def _plan_figures(cfg):
    """{name: value} of every figure the plan may print by placeholder: `L.<label>.<n>` the labelled claims, `C.<path>` the config, `E.<key>` the estimate on the offline inputs, `F.<name>`
    the facts of C1's run, `T.<name>` the constants of this file's checks, `X.<name>` the exit codes, `TR.<name>` constants of the trainer, `R.<path>.lo/.hi` the ranges, and `D.<name>` /
    `M.<name>` the arithmetic the plan does on them."""
    x = _plan_label_context_cached(_cfg_key(cfg))
    v = {}
    for name, _rx, expect in PLAN_LABELLED:
        for i, w in enumerate(expect(x, ())):
            v[f"L.{name.replace(' ', '_')}.{i}"] = w

    def walk(prefix, node):
        if isinstance(node, dict):
            for k, val in node.items():
                walk(f"{prefix}.{k}" if prefix else k, val)
        elif isinstance(node, list):
            for i, val in enumerate(node):
                walk(f"{prefix}[{i}]", val)
        elif isinstance(node, (int, float)) and not isinstance(node, bool):
            v["C." + prefix] = node
    walk("", cfg)
    for k, val in x["e"].items():
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            v[f"E.{k}"] = val
    v.update({f"F.{k}": val for k, val in PLAN_FACTS.items()})
    v.update({f"T.{k}": val for k, val in PLAN_TEST_CONSTANTS.items()})
    v.update({"X.ok": TR.EXIT_OK, "X.error": TR.EXIT_ERROR, "X.refused": TR.EXIT_REFUSED, "X.cost_cap": TR.EXIT_COST_CAP, "X.partial": TR.EXIT_PARTIAL})
    v["C1.rank"] = C1.C1_ADAPTER["rank"]
    v.update({"TR.choice_max": TR._CHOICE_MAX, "TR.config_text_max": TR._CONFIG_TEXT_MAX, "TR.paid_total_cap": TR.PAID_TOTAL_CAP, "OWNER.cap": C1.OWNER_C1_CAP_USD})
    for path_, (lo, hi, _why) in TR._CONFIG_RANGES.items():
        v[f"R.{path_}.lo"], v[f"R.{path_}.hi"] = lo, hi
    rc, caps, g = x["rcfg"], cfg["caps_usd"], cfg["gates"]
    import inspect
    best = max(x["means"], key=lambda k: x["means"][k])
    v.update({
        "D.g4_gap": PLAN_FACTS["c1_pooled_ba"] - g["call1_heldout_ba_min"],
        "D.tilt_plus1": 1 + rc.cal_tilt, "D.clip_hi": 1 - rc.cal_floor,
        "D.abstain_clear_max_pct": 100 * g["abstain_clear_max"], "D.abstain_drift_passes_pct": 100 * g["abstain_clear_max"] - 1,
        "D.miss_at_floor": R.decision_payoff("PASS", "LEAK", rc) + R.calibration_term(PAYOFF_P_COLUMNS[0], "LEAK", rc, "PASS"),
        "D.miss_at_005": R.decision_payoff("PASS", "LEAK", rc) + R.calibration_term(PAYOFF_P_COLUMNS[1], "LEAK", rc, "PASS"), "D.p_005": PAYOFF_P_COLUMNS[1],
        "D.caps_sum": caps["stage1_sft"] + caps["rl_arm"] + caps["control_arm"] + caps["unmetered_reserve"],
        "D.cap_slack": caps["total"] - (caps["stage1_sft"] + caps["rl_arm"] + caps["control_arm"] + caps["unmetered_reserve"]),
        "D.ece_bins": inspect.signature(TR.ece).parameters["bins"].default,
        "M.best_p": float(best.rsplit("_p", 1)[1]), "M.best_mean": x["means"][best],
    })
    return v


def render_plan(template, cfg):
    """(the plan text, [(start, end) of every placeholder in the template]): each `{{name|spec}}` is the figure `plan_figures` names, formatted by `spec`; an unknown name is a KeyError."""
    figures = plan_figures(cfg)
    out, spans, pos = [], [], 0
    for m in _PLACEHOLDER.finditer(template):
        out.append(template[pos:m.start()])
        out.append(_fmt_figure(figures[m.group(1)], m.group(2)))
        spans.append((m.start(), m.end()))
        pos = m.end()
    out.append(template[pos:])
    return "".join(out), spans


def plan_tokens(text):
    """[(start, end, shown)] for every numeric token of `text` (a trailing comma is punctuation)."""
    out = []
    for m in PLAN_TOKEN.finditer(text):
        s_, e_ = m.start(), m.end()
        while text[e_ - 1] == ",":
            e_ -= 1
        out.append((s_, e_, text[s_:e_]))
    return out


def plan_exempt_sentences():
    """{sentence of the TEMPLATE (white space collapsed): [kinds]}: the sentences whose literal numbers are exempt, each KEYED on its exact text: change a number in one and it is no longer the key."""
    return {e["sentence"]: e["kinds"] for e in json.loads(PLAN_EXEMPT_FILE.read_text(encoding="utf-8"))["entries"]}


def plan_sentences(text):
    """[(start, end)] of the sentences of `text`: a heading, a table row, a bullet or a list item opens one, a full stop followed by a capital, a quote, a bracket or a backtick ends one."""
    out, para = [], None
    pos = 0
    lines = text.splitlines(keepends=True)

    def close(a, b):
        flat_, idx_ = _collapse(text[a:b])
        starts = [0] + [m.end() for m in re.finditer(r"(?<=[.!?])(?<!\s\d\.)(?<!^\d\.)\s+(?=[A-Z`(\[*\"'\d-])", flat_)]
        for k, st in enumerate(starts):
            en = starts[k + 1] if k + 1 < len(starts) else len(flat_)
            seg = flat_[st:en].rstrip()
            if seg:
                out.append((a + idx_[st], a + idx_[min(st + len(seg), len(idx_)) - 1] + 1))
    last = 0
    for line in lines:
        s_, e_ = pos, pos + len(line.rstrip("\n"))
        pos += len(line)
        opens = (not line.strip()) or line.startswith("|") or line.startswith("#") or bool(re.match(r"\s*(?:[-*]\s|\d+\.\s)", line))
        if opens and para is not None:
            close(para, last)
            para = None
        if not line.strip():
            continue
        if line.startswith("|") or line.startswith("#"):
            out.append((s_, e_))
            continue
        if para is None:
            para = s_
        last = e_
    if para is not None:
        close(para, last)
    return out


_TABLE_HEADS = ("| One RL step", "| Phase |")


def _template_table_spans(template, cfg):
    """[(start, end)] of the lines of the template that are rows of a GENERATED table: the cost tables of section 6 and the payoff rows of section 3 (checked cell by cell against the code on the rendered plan)."""
    out, pos = [], 0
    a_, b_ = template.find("## 6. Cost"), template.find("## 7. Spend safety")
    labels = {lab for lab, _ in expected_payoff_rows(cfg)}
    for line in template.splitlines(keepends=True):
        row = line.rstrip("\n")
        first = row.strip().strip("|").split("|")[0].strip() if row.startswith("|") else None
        in_cost = a_ >= 0 and b_ >= 0 and a_ <= pos < b_ and row.startswith("|") and not row.startswith("|---") and not row.startswith(_TABLE_HEADS)
        if in_cost or first in labels or row.startswith("| truth, verdict |"):
            out.append((pos, pos + len(row)))
        pos += len(line)
    return out


def _mask_placeholders(template):
    return _PLACEHOLDER.sub(lambda m: "\x00" * (m.end() - m.start()), template)


def plan_literal_tokens(template, cfg):
    """[(start, end, shown)] of the numbers the TEMPLATE writes itself: not those of a placeholder (generated) nor those of a generated table row."""
    table = _template_table_spans(template, cfg)
    return [(s_, e_, t) for s_, e_, t in plan_tokens(_mask_placeholders(template)) if not any(a <= s_ and e_ <= b for a, b in table)]


_REPO_FILES = ("c1_train", "c2_train", "c2_tasks", "c2_reward", "decisions", "pit_audit", "kalshi_traps", "grade", "train", "_message_guard", "test_tinker_gym")


def _token_kinds(text, s_, e_):
    """The kinds of exempt number the SHAPE around the token at text[s_:e_] allows (heading, list, ordinal, datetime, citation, code, unit): by regular expressions over its line and its code span."""
    kinds = set()
    ls = text.rfind("\n", 0, s_) + 1
    le = text.find("\n", e_)
    line = text[ls:le if le >= 0 else len(text)]
    before, after = text[ls:s_], text[e_:le if le >= 0 else len(text)]
    tok = text[s_:e_]
    if re.match(r"##\s+$", before) and after.startswith("."):
        kinds.add("heading")
    if before.strip() == "" and re.match(r"\.\s", after):
        kinds.add("list")
    if before.endswith("(") and after.startswith(")") and tok.isdigit():
        kinds.add("list")
    if re.search(r"(?:\b(?:Stage|stage|Call|call|G)-|\b(?:section|sections|Section|Stage|stage|Call|call)\s)$", before) or re.search(r"\band$", before) and re.search(r"\b(?:sections?)\s\d+\s$", before):
        kinds.add("ordinal")
    full = text[max(0, s_ - 25):e_ + 25]
    for rx in (r"\d{4}-\d\d-\d\d", r"\d\d:\d\d(?::\d\d)?", r"\d+\.\d+\.\d+", r"c1-\d{8}[a-z]", r"\[\d{5,}\]", r"\bstep-\d+\b"):
        for m in re.finditer(rx, text[max(0, s_ - 25):e_ + 25]):
            if m.start() <= s_ - max(0, s_ - 25) and e_ - max(0, s_ - 25) <= m.end():
                kinds.add("datetime")
    for m in re.finditer(r"([\w/.-]+\.py):(\d+)(?:-(\d+))?|`:(\d+)(?:-(\d+))?`|, :(\d+)(?:-(\d+))?|\bline (\d+)", line):
        a, b = ls + m.start(), ls + m.end()
        if a <= s_ and e_ <= b:
            path_ = m.group(1) or ""
            stem = path_[:-3]
            if m.group(8):
                continue                                                                   # "line 11" of a train.log: a history number
            kinds.add("citation_repo" if "/" not in path_ and stem in _REPO_FILES else "citation")
    for m in re.finditer(r"`[^`]+`", text):
        if m.start() <= s_ and e_ <= m.end():
            inner = m.group(0)
            if re.search(r"\w\(|\bln\b|\bS\(|\[|\(1|-1\)|^`[-+]?\d+(?:\.\d+)?`$|^`\.\d+[a-z]?`$|prompt_len-1|\w\s*[-><]\s*\d", inner):
                kinds.add("code")
    if re.search(r"\bR - $", before) and after.startswith(" ck"):
        kinds.add("code")
    if re.search(r"UTF-$", before) or re.match(r"e-?\d|x\b|-\d+x\b", after) or tok in ("1e6", "1e-6", "1e-9", "1e-12", "9e-10", "e-6") or re.search(r"\brepair $", before):
        kinds.add("unit")
    return kinds


def _history_collisions(tok, cfg):
    """Names of the figures the code, the config, the estimate or a check owns that `tok` equals (to the digits it shows): a history number must be none of them."""
    shown = tok.lstrip("+-")
    try:
        want = float(shown.replace(",", ""))
    except ValueError:
        return []
    dec = len(shown.split(".")[1]) if "." in shown else 0
    return sorted(n for n, val in plan_figures(cfg).items() if not n.startswith(("F.", "L.")) and isinstance(val, (int, float)) and not isinstance(val, bool)
                  and abs(abs(val) - want) <= (0.5 * 10 ** -dec if dec else 0) + 1e-12 and float(f"{abs(val):.{dec}f}") == want)


# a history number that happens to equal a figure the code owns, with the reason it is no claim about it: {(template sentence start, token): reason}
HISTORY_COINCIDENCES = {}


def template_problems(template, cfg):
    """[(kind of problem, token, its sentence)]: every number the template writes itself must lie in a sentence the registry exempts (keyed on the sentence's exact text), be of a SHAPE one of that
    sentence's kinds allows, and, when it is history, be none of the figures the code owns; no repository file is cited with a line number."""
    registry = plan_exempt_sentences()
    bad = []
    toks = plan_literal_tokens(template, cfg)
    sentences = [(a, b, re.sub(r"\s+", " ", template[a:b]).strip()) for a, b in plan_sentences(template)]
    for s_, e_, tok in toks:
        sent = next(((a, b, k) for a, b, k in sentences if a <= s_ and e_ <= b), None)
        kinds = registry.get(sent[2]) if sent else None
        shape = _token_kinds(template, s_, e_)
        if "citation_repo" in shape:
            bad.append(("a line number into this repository (cite the symbol)", tok, sent[2][:90] if sent else None))
        elif kinds is None:
            bad.append(("no exemption for the sentence", tok, sent[2][:90] if sent else None))
        elif not (shape & set(kinds)) and "history" not in kinds:
            bad.append(("the shape of the number is none of the sentence's kinds", tok, sent[2][:90]))
        elif not (shape & set(kinds)) and "history" in kinds and _history_collisions(tok, cfg) and (sent[2][:60], tok) not in HISTORY_COINCIDENCES:
            bad.append(("a history number that is a figure the code owns " + ",".join(_history_collisions(tok, cfg)[:2]), tok, sent[2][:90]))
    return bad


def plan_claims(text, cfg):
    """({(start, end): [who]}, problems, tokens) for the tokens of the rendered plan `text`: ["generated"] for a figure a placeholder wrote, ["table"] for a row of a generated table,
    ["literal"] for a number the template writes itself (see `template_problems`); every token is unclaimed when `text` is not what the template and the code generate."""
    template = PLAN_TEMPLATE.read_text(encoding="utf-8")
    problems = plan_problems(text, cfg, template)
    toks = plan_tokens(text)
    rendered, tspans = render_plan(template, cfg)
    if text != rendered:
        return {}, problems, toks
    shift, rspans, pos = 0, [], 0
    for (a, b), m in zip(tspans, _PLACEHOLDER.finditer(template)):
        shown = len(_fmt_figure(plan_figures(cfg)[m.group(1)], m.group(2)))
        rspans.append((a + shift, a + shift + shown))
        shift += shown - (b - a)
    table_lines = {render_plan(template[a:b], cfg)[0] for a, b in _template_table_spans(template, cfg)}
    claims, line_start = {}, 0
    for line in text.splitlines(keepends=True):
        for s_, e_, _t in toks:
            if line_start <= s_ < line_start + len(line):
                claims[(s_, e_)] = ["generated"] if any(a <= s_ and e_ <= b for a, b in rspans) else ["table"] if line.rstrip("\n") in table_lines else ["literal"]
        line_start += len(line)
    return claims, problems, toks


def plan_claim_counts(template, cfg):
    """{"tokens", "generated", "table", "literal", "exempt by kind"}: the numeric tokens of the rendered plan by what stands behind them."""
    if "{{" not in template:
        template = PLAN_TEMPLATE.read_text(encoding="utf-8")
    text, _spans = render_plan(template, cfg)
    claims, _problems, toks = plan_claims(text, cfg)
    by = collections.Counter(w[0] for w in claims.values())
    registry = plan_exempt_sentences()
    sentences = [(a, b, re.sub(r"\s+", " ", template[a:b]).strip()) for a, b in plan_sentences(template)]
    kinds = {}
    for s_, e_, tok in plan_literal_tokens(template, cfg):
        shape = _token_kinds(template, s_, e_)
        sent = next((k_ for a, b, k_ in sentences if a <= s_ and e_ <= b), None)
        allowed = set(registry.get(sent, [])) if sent else set()
        k_ = sorted(shape & allowed)[0] if shape & allowed else "history"
        kinds[k_] = kinds.get(k_, 0) + 1
    return {"tokens": len(toks), "generated": by["generated"], "table": by["table"], "literal": by["literal"], "exempt by kind": dict(sorted(kinds.items()))}



# ----------------------------------------------------------------------------- figures bound by their LABEL (position matters)
def plan_label_context(cfg):
    t, c, p, caps, g = cfg["train"], cfg["control"], cfg["price_usd_per_mtok"], cfg["caps_usd"], cfg["gates"]
    e = TR.estimate(cfg, _stub_data(cfg), None, {"tokens": PLAN_INPUTS["call1_tokens"], "n": PLAN_INPUTS["call1_items"]}, mean_prompt_tokens=PLAN_INPUTS["mean_prompt"])
    codec = TR.FakeBackend().codec("m")
    c1s = TR.build_c1_call1(cfg, codec)
    d = TR.estimate(cfg, _stub_data(cfg), codec, c1s, mean_prompt_tokens=cfg["token_estimates"]["prompt"])
    tokens = (t["group_size"] - 1) * t["prompts_per_step"] * PLAN_INPUTS["mean_prompt"]
    extra = tokens * (p["prefill"] - p["cached"]) / 1e6
    steps = t["rl_max_steps"]
    room = caps["rl_arm"] - e["rl_arm"]
    eff = e["rl_per_step"] + (e["rl_dev_evals"] / e["n_dev_evals"] + t["checkpoint_usd"]) / t["eval_every"]
    anchor = 320 * p["train"] / 1e6
    groups = t["prompts_per_step"] * steps
    rcfg = R.reward_config(cfg["reward"])
    comp = [{"id": f"{tr}{n}", "truth": tr, "leaky_line": "z = x.max()"} for tr, k in (("LEAK", cfg["data"]["pairs"]["heldout"]), ("CLEAN", cfg["data"]["pairs"]["heldout"]),
                                                                                      ("UNCLEAR", cfg["data"]["unclear"]["heldout"])) for n in range(k)]
    means = TR.best_constant_rewards(comp, rcfg, g["constant_p_grid"])["means"]

    def policy(accuracy, drift=0.0):
        ans_ = policy_answers(comp, accuracy, drift)
        return math.fsum(R.grade_answer(ans_[i["id"]], i, rcfg)["reward"] for i in comp) / len(comp)
    import inspect
    p_conf = inspect.signature(R.oracle_answer).parameters["p_conf"].default
    oracle = math.fsum(R.grade_answer(R.oracle_answer(i, p_conf), i, rcfg)["reward"] for i in comp) / len(comp)
    flat = {}
    for sec, vals in cfg.items():
        for k, v in (vals.items() if isinstance(vals, dict) else []):
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                flat.setdefault(k, set()).add(float(v))
            elif isinstance(v, dict):
                for kk, vv in v.items():
                    flat.setdefault(f"{k}.{kk}", set()).add(float(vv))
    return dict(cfg=cfg, t=t, c=c, p=p, caps=caps, g=g, e=e, d=d, c1s=c1s, tokens=tokens, extra=extra, steps=steps, room=room, eff=eff, anchor=anchor, groups=groups,
                n_held=cfg["heldout_pin"]["items"], means=means, policy=policy, oracle=oracle, p_conf=p_conf, flat=flat, rcfg=rcfg,
                sft_p=inspect.signature(TR.sft_target).parameters["p_conf"].default)


# (name, regex over the plan text, the values its groups must have, in order: a function of the context and the groups)
PLAN_LABELLED = (
    ("prices", r"prefill ([\d.]+), sample ([\d.]+), train ([\d.]+)\. Anchor", lambda x, m: (x["p"]["prefill"], x["p"]["sample"], x["p"]["train"])),
    ("anchor", r"about \$([\d.]+) per datum\s*\(about (\d+) tokens x ([\d.]+) / 1e6\)", lambda x, m: (x["anchor"], 320, x["p"]["train"])),
    ("max tokens", r"every sample assumed to run to `max_tokens` (\d+);", lambda x, m: (x["t"]["max_tokens"],)),
    ("inputs", r"mean prompt ([\d.]+) tokens over the first (\d+) train items; C1's Call-1 slice ([\d,]+) tokens over (\d+) items",
     lambda x, m: (PLAN_INPUTS["mean_prompt"], 200, PLAN_INPUTS["call1_tokens"], PLAN_INPUTS["call1_items"])),
    ("one step", r"\(P=(\d+) prompts, G=(\d+), mean prompt ([\d.]+) tokens, max (\d+) completion tokens, (\d+) replay items of (\d+) tokens, one sampler checkpoint of \$([\d.]+)\)",
     lambda x, m: (x["t"]["prompts_per_step"], x["t"]["group_size"], PLAN_INPUTS["mean_prompt"], x["t"]["max_tokens"], x["t"]["replay_per_step"],
                   x["cfg"]["token_estimates"]["replay"], x["t"]["checkpoint_usd"])),
    ("cached rate", r"cached rate \(\$([\d.]+)/M,", lambda x, m: (x["p"]["cached"],)),
    ("fallback", r"the extra would be ([\d,]+) tokens x \(([\d.]+) - ([\d.]+)\)/1e6 = \$([\d.]+) per step, \$([\d.]+) over (\d+) steps",
     lambda x, m: (x["tokens"], x["p"]["prefill"], x["p"]["cached"], x["extra"], x["extra"] * x["steps"], x["steps"])),
    ("full rate", r"cost of those tokens is \$([\d.]+); \$([\d.]+) is the part above", lambda x, m: (x["tokens"] * x["p"]["prefill"] / 1e6, x["extra"])),
    ("fallback totals", r"run total of \$([\d.]+) \(\$([\d.]+) with the reserve\) and an RL arm of \$([\d.]+), inside the ([\d.]+) booking and the ([\d.]+) RL cap, and the \$([\d.]+) extra is also inside the \$([\d.]+) unmetered reserve",
     lambda x, m: (x["e"]["total_upper_bound"] + x["extra"] * x["steps"], x["e"]["total_with_unmetered_reserve"] + x["extra"] * x["steps"], x["e"]["rl_arm"] + x["extra"] * x["steps"],
                   x["caps"]["total"], x["caps"]["rl_arm"], x["extra"] * x["steps"], x["caps"]["unmetered_reserve"])),
    ("real run total", r"the run is \$([\d.]+) \+ \$([\d.]+) = \$([\d.]+)\.",
     lambda x, m: (x["e"]["total_upper_bound"], x["caps"]["unmetered_reserve"], x["e"]["total_with_unmetered_reserve"])),
    ("dry run", r"(\d+)-token prompts and a Call-1 slice of ([\d,]+) pseudo-tokens\s*\((\d+) items of (\d+) \+ per-item spread\): `total_upper_bound` ([\d.]+), `total_with_unmetered_reserve` ([\d.]+)",
     lambda x, m: (x["cfg"]["token_estimates"]["prompt"], x["c1s"]["tokens"], x["c1s"]["n"], TR.FakeCodec().render_len, x["d"]["total_upper_bound"], x["d"]["total_with_unmetered_reserve"])),
    ("anchor top end", r"gives ([\d,]+) prompt-groups x \$([\d.]+) = \$([\d.]+) for the RL arm, which is above the RL arm's ([\d.]+) cap",
     lambda x, m: (x["groups"], 20 * x["anchor"], x["groups"] * 20 * x["anchor"], x["caps"]["rl_arm"])),
    ("room", r"the RL arm's estimate is \$([\d.]+) against its ([\d.]+) cap, so \$([\d.]+) of room, about (\d+) more RL steps at \$([\d.]+) each, or about ([\d.]+) once the dev evals and state saves that come with each extra step are counted \(\$([\d.]+) per step\)",
     lambda x, m: (x["e"]["rl_arm"], x["caps"]["rl_arm"], x["room"], int(x["room"] / x["e"]["rl_per_step"]), x["e"]["rl_per_step"], x["room"] / x["eff"], x["eff"])),
    ("caps", r"stage 1 \+ reference eval ([\d.]+), RL arm ([\d.]+), control arm ([\d.]+), unmetered reserve ([\d.]+); their sum \(([\d.]+)\) fits the run cap ([\d.]+)",
     lambda x, m: (x["caps"]["stage1_sft"], x["caps"]["rl_arm"], x["caps"]["control_arm"], x["caps"]["unmetered_reserve"],
                   x["caps"]["stage1_sft"] + x["caps"]["rl_arm"] + x["caps"]["control_arm"] + x["caps"]["unmetered_reserve"], x["caps"]["total"])),
    ("ledger", r"with the prior at ([\d.]+)\s*\(C1's close line: ([\d.]+) metered \+ ([\d.]+) reserve\), \$([\d.]+) remain \((\d+) - ([\d.]+)\) and booking \$([\d.]+) leaves \$([\d.]+) \(([\d.]+) - (\d+)\)",
     lambda x, m: (PLAN_FACTS["c1_prior_spend"], PLAN_FACTS["c1_prior_spend"] - x["caps"]["unmetered_reserve"], x["caps"]["unmetered_reserve"],
                   C1.OWNER_C1_CAP_USD - PLAN_FACTS["c1_prior_spend"], C1.OWNER_C1_CAP_USD, PLAN_FACTS["c1_prior_spend"],
                   x["caps"]["total"], C1.OWNER_C1_CAP_USD - PLAN_FACTS["c1_prior_spend"] - x["caps"]["total"], C1.OWNER_C1_CAP_USD - PLAN_FACTS["c1_prior_spend"], x["caps"]["total"])),
    ("counts", r"Counts: train (\d+) \((\d+) LEAK, (\d+) CLEAN, (\d+) UNCLEAR\), dev (\d+) \((\d+)/(\d+)/(\d+)\), held-out (\d+) \((\d+)/(\d+)/(\d+)\), replay (\d+)\.",
     lambda x, m: (2 * x["cfg"]["data"]["pairs"]["train"] + x["cfg"]["data"]["unclear"]["train"], x["cfg"]["data"]["pairs"]["train"], x["cfg"]["data"]["pairs"]["train"],
                   x["cfg"]["data"]["unclear"]["train"], 2 * x["cfg"]["data"]["pairs"]["dev"] + x["cfg"]["data"]["unclear"]["dev"], x["cfg"]["data"]["pairs"]["dev"],
                   x["cfg"]["data"]["pairs"]["dev"], x["cfg"]["data"]["unclear"]["dev"], 2 * x["cfg"]["data"]["pairs"]["heldout"] + x["cfg"]["data"]["unclear"]["heldout"],
                   x["cfg"]["data"]["pairs"]["heldout"], x["cfg"]["data"]["pairs"]["heldout"], x["cfg"]["data"]["unclear"]["heldout"], x["cfg"]["data"]["replay_items"])),
    ("heldout mix", r"\((\d+) items: (\d+) LEAK, (\d+) CLEAN, (\d+) UNCLEAR;", lambda x, m: (x["n_held"], x["cfg"]["data"]["pairs"]["heldout"], x["cfg"]["data"]["pairs"]["heldout"],
                                                                                               x["cfg"]["data"]["unclear"]["heldout"])),
    ("baselines head", r"Baselines on the (\d+) held-out items \((\d+)% clear, (\d+)% UNCLEAR\), mean reward per item \(oracle answers with p ([\d.]+): ([\d.]+)\):",
     lambda x, m: (x["n_held"], 100 * 2 * x["cfg"]["data"]["pairs"]["heldout"] / x["n_held"], 100 * x["cfg"]["data"]["unclear"]["heldout"] / x["n_held"], x["p_conf"], x["oracle"])),
    ("always abstain", r"\| always ABSTAIN \(any p\) \| (-?[\d.]+) \|", lambda x, m: (x["means"]["always_ABSTAIN_p0.5"],)),
    ("always fail leak", r"\| always FAIL_LEAK, p ([\d.]+) \(best p\) \| (-?[\d.]+) \|", lambda x, m: (0.5, x["means"]["always_FAIL_LEAK_p0.5"])),
    ("always pass", r"\| always PASS, p ([\d.]+) \(best p\) \| (-?[\d.]+) \|", lambda x, m: (0.5, x["means"]["always_PASS_p0.5"])),
    ("calibrated 50 60 70", r"right on (\d+)% / (\d+)% / (\d+)% of clear items \| ([\d.]+) / ([\d.]+) / ([\d.]+) \|",
     lambda x, m: (50, 60, 70, x["policy"](0.5), x["policy"](0.6), x["policy"](0.7))),
    ("calibrated 77.5", r"calibrated, right on ([\d.]+)% \(C1's pit_audit level\) \| ([\d.]+) \|", lambda x, m: (100 * PLAN_FACTS["c1_pit_audit_ba"], x["policy"](PLAN_FACTS["c1_pit_audit_ba"]))),
    ("calibrated 85 95", r"right on (\d+)% / (\d+)% \| ([\d.]+) / ([\d.]+) \|", lambda x, m: (85, 95, x["policy"](0.85), x["policy"](0.95))),
    ("abstaining", r"right (\d+)%, abstaining on (\d+)% / (\d+)% of clear items \| ([\d.]+) / ([\d.]+) \(vs ([\d.]+) with no abstention",
     lambda x, m: (90, 20, 50, x["policy"](0.9, 0.2), x["policy"](0.9, 0.5), x["policy"](0.9, 0.0))),
    ("abstain hack", r"With (-[\d.]+) an always-ABSTAIN policy scores (-[\d.]+) on the held-out mix, below a policy right half the time \(([\d.]+)\) and far below one right (\d+)% of the time \(([\d.]+)\)",
     lambda x, m: (x["rcfg"].abstain_clear, x["means"]["always_ABSTAIN_p0.5"], x["policy"](0.5), 60, x["policy"](0.6))),
    ("constant policy", r"always-FAIL_LEAK policy \(([\d.]+)\) is a real baseline", lambda x, m: (x["means"]["always_FAIL_LEAK_p0.5"],)),
    ("g6 tests", r"a fake oracle \(mean difference ([\d.]+)\) passes, a policy right ([\d.]+)% of the time passes and one right (\d+)% of the time does not",
     lambda x, m: (x["oracle"] - max(x["means"].values()), 100 * PLAN_FACTS["c1_pit_audit_ba"], 50)),
    ("evidence", r"Evidence (\+[\d.]+) for a correct FAIL_LEAK[^.]*at most (\d+) characters longer", lambda x, m: (x["rcfg"].evidence_bonus, x["rcfg"].evidence_max_slack_chars)),
    ("rl arm line", r"RL arm: (\d+) GRPO steps, (\d+) prompts x G=(\d+) rollouts,[^\n]*?KL leash ([\d.]+) to the Stage-1 sampler,\s*`importance_sampling`, lr ([\d.e-]+), (\d+) replay cross-entropy items per step, dev \((\d+) items\) every (\d+) steps, patience (\d+)",
     lambda x, m: (x["t"]["rl_max_steps"], x["t"]["prompts_per_step"], x["t"]["group_size"], x["t"]["kl_coef"], x["t"]["lr_rl"], x["t"]["replay_per_step"], x["t"]["dev_n"],
                   x["t"]["eval_every"], x["t"]["early_stop_patience"])),
    ("control line", r"Control: (\d+) steps x (\d+) items \(([\d,]+) items = the RL arm's (\d+) x (\d+) prompt draws\), `cross_entropy` with token weight ([\d.]+) on LEAK, ([\d.]+) on CLEAN, ([\d.]+) on UNCLEAR",
     lambda x, m: (x["c"]["steps"], x["c"]["batch"], x["c"]["steps"] * x["c"]["batch"], x["t"]["rl_max_steps"], x["t"]["prompts_per_step"], x["c"]["weight_leak"], x["c"]["weight_clean"],
                   x["c"]["weight_unclear"])),
    ("sft targets", r"fixed p_leak \(([\d.]+) / ([\d.]+) / ([\d.]+)\)", lambda x, m: (x["sft_p"], 1 - x["sft_p"], 0.5)),
    ("clip", r"p clipped to \[([\d.]+), ([\d.]+)\]", lambda x, m: (x["rcfg"].cal_floor, 1 - x["rcfg"].cal_floor)),
    ("G1", r"\| G1 \| held-out BA \|[^|]*\| >= ([\d.]+) \|", lambda x, m: (x["g"]["heldout_ba_min"],)),
    ("G2", r"`confident_miss_p_below` \(([\d.]+)\)[^|]*\| < ([\d.]+)% \|", lambda x, m: (x["cfg"]["reward"]["confident_miss_p_below"], x["g"]["confident_miss_max"] * 100)),
    ("G3", r"\(an invalid answer counts as an uninformative p_leak\) <= ([\d.]+), AND Brier[^|]*pit_audit held-out Brier ([\d.]+) \| ECE <= ([\d.]+) \| C1 Brier ([\d.]+) \|",
     lambda x, m: (x["g"]["ece_max"], x["g"]["c1_pit_audit_heldout_brier"], x["g"]["ece_max"], x["g"]["c1_pit_audit_heldout_brier"])),
    ("G4", r"\| G4 \| no forgetting \|[^|]*`eval_n` (\d+)[^|]*\| >= ([\d.]+) \|", lambda x, m: (x["cfg"]["forgetting_eval"]["eval_n"], x["g"]["call1_heldout_ba_min"])),
    ("G5", r"UNCLEAR items >= (\d+)% and ABSTAIN share on clear \(LEAK/CLEAN\) items <= (\d+)%", lambda x, m: (x["g"]["abstain_unclear_min"] * 100, x["g"]["abstain_clear_max"] * 100)),
    ("G6", r"`beats_best_constant_margin` \(([\d.]+)\)[^|]*`constant_p_grid` \(([\d., ]+)\)",
     lambda x, m: (x["g"]["beats_best_constant_margin"], *x["g"]["constant_p_grid"])),
    # --- Repair 20: every figure that carried a SIGN or a position the by-value binder could not see, bound to its label (the verifier's CHECK_4A-4H)
    ("g6 items", r"graded by the real grader on the same (\d+) items", lambda x, m: (x["n_held"],)),
    ("g6 bootstrap", r"paired bootstrap (\d+)% interval of the per-item reward difference \(policy minus that constant\): fixed seed (\d+), (\d+) resamples of the items, "
                     r"percentile interval; pass only if the lower bound is above the margin \| lower bound > ([\d.]+) \|",
     lambda x, m: (round(100 * x["g"]["bootstrap_ci"]), x["g"]["bootstrap_seed"], x["g"]["bootstrap_resamples"], x["g"]["beats_best_constant_margin"])),
    ("section 3 payoffs", r"correct ([+-]\d+(?:\.\d+)?); PASS on a LEAK \(miss\) ([+-]\d+(?:\.\d+)?); FAIL_LEAK on a CLEAN item \(false alarm\) ([+-]\d+(?:\.\d+)?); ABSTAIN on UNCLEAR ([+-]\d+(?:\.\d+)?); "
                          r"ABSTAIN on a clear item ([+-]\d+(?:\.\d+)?) \(P3\); a guess on UNCLEAR: PASS ([+-]\d+(?:\.\d+)?), FAIL_LEAK ([+-]\d+(?:\.\d+)?) \(P1\)",
     lambda x, m: (x["rcfg"].correct, x["rcfg"].miss, x["rcfg"].false_alarm, x["rcfg"].abstain_unclear, x["rcfg"].abstain_clear, x["rcfg"].unclear_commit_pass,
                   x["rcfg"].unclear_commit_fail_leak)),
    ("schema violation", r"Schema violation ([+-]\d+(?:\.\d+)?) \(nothing else\)", lambda x, m: (x["rcfg"].schema_violation,)),
    ("calibration term", r"`([\d.]+) \+ ([\d.]+) \* S\(p, y\)`, p clipped", lambda x, m: (x["rcfg"].cal_offset, x["rcfg"].cal_scale)),
    ("tilt", r"`cal_tilt` k = ([\d.]+):", lambda x, m: (x["rcfg"].cal_tilt,)),
    ("p3 abstain unclear", r"ABSTAIN on an UNCLEAR item still pays ([+-]\d+(?:\.\d+)?)", lambda x, m: (x["rcfg"].abstain_unclear,)),
    ("paid cap", r"`caps_usd\.total` must be exactly ([\d.]+);", lambda x, m: (TR.PAID_TOTAL_CAP,)),
    ("item bounds", r"an id, template, family or answer (\d+) characters or fewer, a split (\d+), a question ([\d,]+), a leaky line (\d+), a replay choice label (\d+) and description (\d+), "
                    r"at most (\d+) choices;",
     lambda x, m: (TR._FIELD_MAX["id"], TR._FIELD_MAX["split"], TR._FIELD_MAX["question"], TR._FIELD_MAX["leaky_line"], TR._LABEL_MAX, TR._DESC_MAX, TR._CHOICE_MAX)),
    ("dev eval behaviour", r"\(prompts (\d+) times longer after its third call, RL arm cap ([\d.]+)\) ends the run in `dev_eval` after (\d+) submits, ([\d.]+) spent",
     lambda x, m: (PLAN_TEST_CONSTANTS["dev_eval_burst"], PLAN_TEST_CONSTANTS["dev_eval_rl_cap"], 3, PLAN_TEST_CONSTANTS["dev_eval_spent"])),
    ("control boundary", r"\(checkpoint price ([\d.]+), two control steps of six items: cap ([\d.]+);",
     lambda x, m: (0.02, PLAN_TEST_CONSTANTS["control_boundary_cap"])),
    ("micro dollar", r"`sum\(caps\) \+ unmetered_reserve \+ ([\d.]+) <= total`", lambda x, m: (float(TR.MICRO_DOLLAR),)),
)


def _label_values(m):
    out = []
    for grp in m.groups():
        for piece in grp.split(", ") if ", " in grp else [grp]:
            out.append(piece)
    return out


def plan_config_paths(cfg):
    """{"section.key[.key]": {value}} for every numeric leaf of the config (the dotted names the plan writes in backticks)."""
    out = {}

    def walk(prefix, node):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(f"{prefix}.{k}" if prefix else k, v)
        elif isinstance(node, (int, float)) and not isinstance(node, bool):
            out.setdefault(prefix, set()).add(float(node))
    walk("", cfg)
    return {k: v for k, v in out.items() if "." in k}


import functools


def _cfg_key(cfg):
    return json.dumps(cfg, sort_keys=True)


@functools.lru_cache(maxsize=4)
def _plan_label_context_cached(cfg_json):
    return plan_label_context(json.loads(cfg_json))


@functools.lru_cache(maxsize=4)
def _expected_rows_cached(cfg_json):
    return expected_plan_rows(json.loads(cfg_json))[0]


def _collapse(text):
    """(text with every run of white space as one space, index of each of its characters in the original): the plan's lines are wrapped."""
    flat, idx, prev_space = [], [], False
    for i_, ch in enumerate(text):
        if ch.isspace():
            if not prev_space:
                flat.append(" ")
                idx.append(i_)
            prev_space = True
        else:
            flat.append(ch)
            idx.append(i_)
            prev_space = False
    return "".join(flat), idx


def _within(tokens, a, b):
    return [(s_, e_) for s_, e_, _t in tokens if a <= s_ and e_ <= b]


def _shown_as(value, shown):
    """Whether `value`, written the way `shown` is written (its sign, its commas, its digits after the point, or `4e-6`), is exactly the string `shown`."""
    plus = shown.startswith("+")
    body = shown.lstrip("+-")
    if re.search(r"e", body):
        return _fmt_figure(value, "sci") == shown
    dec = len(body.split(".")[1]) if "." in body else 0
    if float(body.replace(",", "")) == 0 and value != 0:
        return False                                                                         # a value that is not zero is never "shown" as zero (0.5 as 0, 4e-6 as 0)
    return format(value, ("+" if plus else "") + ("," if "," in body else "") + f".{dec}f") == shown


def plan_binders(text, cfg):
    """[(name, shown, expected)] for every labelled claim of the RENDERED plan whose values are not the code's, in order, EXACTLY at the digits shown (the value formatted the way the plan writes it
    equals the string; there is no tolerance: a plan that wrote 0 for 0.5 is wrong), a claim that no longer matches the plan, a config key named in backticks followed by another value
    than its own. The labels are matched on the text with its white space collapsed."""
    x = _plan_label_context_cached(_cfg_key(cfg))
    flat, _idx = _collapse(text)
    bad = []
    for name, rx, expect in PLAN_LABELLED:
        m = re.search(rx, flat)
        if m is None:
            bad.append((name, "no match", None))
            continue
        shown = _label_values(m)
        want = expect(x, m.groups())
        if len(shown) != len(want):
            bad.append((name, shown, want))
            continue
        for sh, w in zip(shown, want):
            if not _shown_as(w, sh):
                bad.append((name, sh, w))

    def keyed(rx_template, path_, vals_, label):
        for m in re.finditer(rx_template % re.escape(path_), flat):
            sh = m.group(1).rstrip(".")
            if sh in ("", "-", "+"):
                continue
            if not any(_shown_as(w, sh) for w in vals_):
                bad.append((label, sh, sorted(vals_)))
    for path_, vals_ in sorted(plan_config_paths(cfg).items()):                              # "`section.key` = 12 h", "`section.key` must be exactly 13.0", "| `section.key` | 13.0000 |"
        keyed(r"`%s`\s*(?:=|\||must be exactly|\()\s*(\+?-?\d[\d.]*)", path_, vals_, f"`{path_}`")
    for key, vals in sorted(x["flat"].items()):                                               # "`key` value": a config key named in backticks is followed by the config's value of it
        if "." not in key:
            keyed(r"`%s` (?:= )?(\+?-?[\d.]+)", key, vals, f"`{key}`")
    return bad


def plan_label_problems(text, cfg):
    return plan_binders(text, cfg)


PAYOFF_P_COLUMNS = (0.01, 0.05, 0.2, 0.5, 0.8, 0.95)


def expected_payoff_rows(cfg):
    """The section 3 payoff table as the code makes it: [(row label, [cells])] for the six p columns, every cell with its sign, at two decimals."""
    rcfg = R.reward_config(cfg["reward"])
    rows = [("truth, verdict", [f"p {PAYOFF_P_COLUMNS[0]:.2f}"] + [f"{q:.2f}" for q in PAYOFF_P_COLUMNS[1:]])]

    def cells(truth, verdict):
        return [f"{R.decision_payoff(verdict, truth, rcfg) + R.calibration_term(q, truth, rcfg, verdict):.2f}" for q in PAYOFF_P_COLUMNS]
    for label, truth, verdict in (("LEAK, PASS (miss)", "LEAK", "PASS"), ("LEAK, FAIL_LEAK", "LEAK", "FAIL_LEAK"), ("CLEAN, PASS", "CLEAN", "PASS"),
                                  ("CLEAN, FAIL_LEAK (false alarm)", "CLEAN", "FAIL_LEAK"), ("LEAK or CLEAN, ABSTAIN", "LEAK", "ABSTAIN"), ("UNCLEAR, ABSTAIN", "UNCLEAR", "ABSTAIN")):
        rows.append((label, cells(truth, verdict)))
    rows.append(("UNCLEAR, PASS / FAIL_LEAK", [f"{rcfg.unclear_commit_pass:.1f} / {rcfg.unclear_commit_fail_leak:.1f}"] + ["same"] * (len(PAYOFF_P_COLUMNS) - 1)))
    return rows


def plan_payoff_rows(text):
    """The rows of the section 3 payoff table in the plan, [(first cell, [other cells])], from its header line to the blank line after it."""
    lines = text.splitlines()
    start = next((n for n, l in enumerate(lines) if l.startswith("| truth, verdict |")), None)
    if start is None:
        return None
    out = []
    for line in lines[start:]:
        if not line.startswith("|"):
            break
        if line.startswith("|---"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        out.append((cells[0], cells[1:]))
    return out


def plan_payoff_problems(text, cfg):
    got, want = plan_payoff_rows(text), expected_payoff_rows(cfg)
    if got is None:
        return [("payoff table", "missing", None)]
    out = [(w[0], g, w) for g, w in zip(got, want) if (g[0], g[1]) != (w[0], w[1])]
    return out + ([("payoff table", f"{len(got)} rows", f"{len(want)} rows")] if len(got) != len(want) else [])


def plan_problems(text, cfg, template=None, fast=False):
    """Every problem of the plan `text`, in one list: it is not what its template and the code generate (any edit of a generated figure or of the prose is that), a labelled figure or a config
    key's value that is not the code's EXACTLY at the digits shown, a generated table (the cost tables, the payoff table) that differs from the code's, and every number the TEMPLATE writes
    itself that has no exemption keyed on its sentence, of the shape that exemption names. `fast` stops at the first of the generated-text problems (a mutation test of every token)."""
    template = PLAN_TEMPLATE.read_text(encoding="utf-8") if template is None else template
    rendered, _spans = render_plan(template, cfg)
    out = []
    if text != rendered:
        at = next((n for n, (a, b) in enumerate(zip(text, rendered)) if a != b), min(len(text), len(rendered)))
        out.append(("render", "the plan is not what its template and the code generate", re.sub(r"\s+", " ", text[max(0, at - 30):at + 30])))
        if fast:
            return out
    rows = _expected_rows_cached(_cfg_key(cfg))
    out += [("label", *p) for p in plan_binders(text, cfg)]
    if "## 6. Cost" not in text or "## 7. Spend safety" not in text or _plan_cost_tables(text) != [tuple(r) for r in rows]:
        out.append(("cost tables", "differ", None))
    out += [("payoff", *p) for p in plan_payoff_problems(text, cfg)]
    out += [("template", *p) for p in template_problems(template, cfg)]
    return out


def test_the_plans_payoff_table_is_the_codes_row_by_row_with_signs():
    """Every row of the section 3 table by its label, every cell with its sign, against the reward code at the table's p columns (the by-value binder took +4.06 for -4.06 and
    a swap of two rows: the verifier's 4A and 4B)."""
    cfg = full_cfg()
    text = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    assert plan_payoff_problems(text, cfg) == []
    want = dict(expected_payoff_rows(cfg))
    assert want["LEAK, PASS (miss)"][0] == "-4.06" and want["CLEAN, FAIL_LEAK (false alarm)"][0] == "-0.01" and want["UNCLEAR, PASS / FAIL_LEAK"][0] == "-1.0 / -0.5"   # (the signs are the table's)
    for old, new in (("| LEAK, PASS (miss) | -4.06 |", "| LEAK, PASS (miss) | +4.06 |"), ("| CLEAN, PASS | 1.49 |", "| CLEAN, PASS | -1.49 |"),
                     ("| UNCLEAR, ABSTAIN | 0.90 |", "| UNCLEAR, ABSTAIN | -0.90 |"), ("| -1.0 / -0.5 |", "| -0.5 / -1.0 |"), ("| p 0.01 | 0.05 | 0.20 |", "| p 0.01 | 0.05 | 0.25 |")):
        assert old in text, old
        assert plan_payoff_problems(text.replace(old, new, 1), cfg), old
    a, b = "| LEAK, PASS (miss) | -4.06 | -3.26 | -2.60 | -2.22 | -2.06 | -2.01 |", "| LEAK, FAIL_LEAK | -0.56 | 0.24 | 0.90 | 1.28 | 1.44 | 1.49 |"
    assert plan_payoff_problems(text.replace(a, "@@").replace(b, a).replace("@@", b), cfg)                                        # two rows swapped
    assert plan_payoff_problems(text.replace(a + "\n", "", 1), cfg)                                                                # a row missing


# the verifier's CHECK_4A-4H, each one a corruption of the plan that every binder passed on f37781d, plus the other signs and positions of the same kind
PLAN_CORRUPTIONS = (
    ("4A payoff sign flip", "| LEAK, PASS (miss) | -4.06 |", "| LEAK, PASS (miss) | +4.06 |"),
    ("4B payoff row swap", "| LEAK, PASS (miss) | -4.06 | -3.26 | -2.60 | -2.22 | -2.06 | -2.01 |\n| LEAK, FAIL_LEAK | -0.56 | 0.24 | 0.90 | 1.28 | 1.44 | 1.49 |",
     "| LEAK, PASS (miss) | -0.56 | 0.24 | 0.90 | 1.28 | 1.44 | 1.49 |\n| LEAK, FAIL_LEAK | -4.06 | -3.26 | -2.60 | -2.22 | -2.06 | -2.01 |"),
    ("4C section 3 prose swap", "correct +1.0; PASS on a LEAK (miss) -2.5;", "correct -2.5; PASS on a LEAK (miss) +1.0;"),
    ("4D schema violation sign", "Schema violation -2.0 (nothing else).", "Schema violation +2.0 (nothing else)."),
    ("4E dotted key", "`preflight.c1_checkpoint_min_hours_left` = 12 h", "`preflight.c1_checkpoint_min_hours_left` = 48 h"),
    ("4F g6 seed and resamples", "fixed seed 20261201, 2000 resamples", "fixed seed 2000, 20261201 resamples"),
    ("4F g6 interval", "paired bootstrap 95% interval", "paired bootstrap 75% interval"),
    ("4F g6 bound", "| lower bound > 0.10 |", "| lower bound > 0.88 |"),
    ("4G item bounds swap", "a question 4,000, a leaky line 400", "a question 400, a leaky line 4,000"),
    ("4G item bound split", "a split 20,", "a split 100,"),
    ("4H paid cap prose", "`caps_usd.total` must be exactly\n  13.0;", "`caps_usd.total` must be exactly\n  25.0;"),
    ("4H caps table cell", "`caps_usd.total` | 13.0000 |", "`caps_usd.total` | 25.0000 |"),
    ("prose payoff false alarm", "(false alarm) -0.5; ABSTAIN on UNCLEAR +0.9", "(false alarm) +0.5; ABSTAIN on UNCLEAR +0.9"),
    ("prose abstain unclear sign", "ABSTAIN on UNCLEAR +0.9;", "ABSTAIN on UNCLEAR -0.9;"),
    ("prose guess on unclear", "PASS -1.0, FAIL_LEAK -0.5 (P1)", "PASS -0.5, FAIL_LEAK -1.0 (P1)"),
    ("dev eval spend", "after 3 submits, 0.020288 spent", "after 3 submits, 0.028802 spent"),
    ("control boundary cap", "cap 0.05690945;", "cap 0.05690954;"),
    ("micro dollar slack", "`sum(caps) + unmetered_reserve + 0.000001 <= total`", "`sum(caps) + unmetered_reserve + 0.00001 <= total`"),
    # the verifier's CHECK_4A-4M of repair 20 (each passed every binder and every plan test on f86bde8)
    ("4A sampled states", "Shown on 6,000 sampled states", "Shown on 2,000 sampled states"),
    ("4B oversized question", "a 50-megabyte question is refused", "a 20-megabyte question is refused"),
    ("4C p1 abstain sign", "less than abstaining (+0.9)", "less than abstaining (-0.9)"),
    ("4D g3 bins", "10-bin equal-width ECE", "2-bin equal-width ECE"),
    ("4E decoding temperature", "Greedy decoding (temperature 0)", "Greedy decoding (temperature 2)"),
    ("4F g6 best constant p", "always-FAIL_LEAK at p 0.5,", "always-FAIL_LEAK at p 0.95,"),
    ("4G tilted log formula", "`S(p, 1) = 2 ln p + (1 - p)`", "`S(p, 1) = 1 ln p + (1 - p)`"),
    ("4I config text max", "every text is at most 200 characters", "every text is at most 4,000 characters"),
    ("4J dotted at-least", "`caps_usd.max_checkpoints` at least 1", "`caps_usd.max_checkpoints` at least 150"),
    ("4K killed folder cap", "it is the run's own cap, 13.0, never less than the real spend", "it is the run's own cap, 25.0, never less than the real spend"),
    ("4L owner cap", "prior + cap > $25 refusal", "prior + cap > $13 refusal"),
    ("4M slack triplet", "leaves 0.8 of slack (12.2 against 13.0)", "leaves 13.0 of slack (0.8 against 12.2)"),
)


@pytest.mark.parametrize("name,old,new", PLAN_CORRUPTIONS, ids=[c[0] for c in PLAN_CORRUPTIONS])
def test_a_corrupted_figure_of_the_plan_is_reported_by_a_binder(name, old, new):
    """The unmutated plan has no problem under any binder; the same plan with this one figure wrong has at least one (the verifier's CHECK_4A-4H slipped past all of them)."""
    cfg = full_cfg()
    text = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    assert plan_problems(text, cfg) == []
    assert text.count(old) >= 1, old
    assert plan_problems(text.replace(old, new, 1), cfg), name


def test_the_exact_comparison_has_no_tolerance_and_never_shows_a_value_as_zero():
    """A figure compares EXACTLY at the digits the plan shows: no +-0.5 for a plan that dropped the decimal point, and a non-zero value is never shown as 0 (the verifier's 0.5 as 0, 0.292 as 0, 4e-6 as 0)."""
    assert _shown_as(0.292, "0.292") and _shown_as(-0.5, "-0.5") and _shown_as(4e-6, "4e-6") and _shown_as(1500, "1,500") and _shown_as(0.0, "0") and _shown_as(8.2110, "8.2110")
    for value, shown in ((0.5, "0"), (-0.5, "0"), (0.292, "0"), (4e-6, "0"), (4e-6, "4e-1"), (0.15, "0"), (0.5, "1"), (-0.5, "0.5"), (1500, "1,501"), (0.75, "0.76")):
        assert not _shown_as(value, shown), (value, shown)


def test_the_plans_item_bounds_sentence_is_true_of_every_field():
    """"an id, template, family or answer 100 characters or fewer": all four fields have that bound (the sentence is bound to `id`'s)."""
    assert len({TR._FIELD_MAX[k] for k in ("id", "template", "family", "answer")}) == 1 and TR._FIELD_MAX["split"] == 20


def test_the_plans_count_of_unhealthy_ledgers_is_the_tests():
    """"Ten unhealthy ledgers (...)": the word is the number of states `_unhealthy_ledgers` builds, and the plan names each (the plan said five and the test had ten)."""
    text = re.sub(r"\s+", " ", (GYM / "c2_plan.md").read_text(encoding="utf-8"))
    m = re.search(r"(\w+) unhealthy ledgers \(([^;]+);", text)
    assert m, "the sentence is gone"
    words = {"five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}
    named = [p for p in re.split(r", (?:and )?", m.group(2)) if p.strip()]
    assert words[m.group(1).lower()] == len(_unhealthy_ledgers()) == len(named), (m.group(1), len(named), len(_unhealthy_ledgers()))


def test_mutant_short_names_are_unique():
    """Every mutant is named by the letter and number before its first underscore (G1, P4, ...), in the plan and in reports: no two share one (G1, G2 and T1 were each two mutants)."""
    heads = [n.split("_")[0] for n, _e, _k in MUTANTS]
    assert len(heads) == len(set(heads)), sorted(h for h in set(heads) if heads.count(h) > 1)


def test_every_labelled_figure_of_the_plan_is_the_codes_in_that_position():
    cfg = full_cfg()
    text = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    assert plan_label_problems(text, cfg) == []


def test_swapped_figures_are_caught_by_their_labels_though_each_is_a_real_number():
    """The binder by value accepts a swap (both numbers exist); the binder by label does not."""
    cfg = full_cfg()
    text = re.sub(r"\s+", " ", (GYM / "c2_plan.md").read_text(encoding="utf-8"))                  # (one line: the plan's are wrapped)
    swaps = (("RL arm 9.0, control arm 1.9", "RL arm 1.9, control arm 9.0"), ("$7.8492 + $0.50 = $8.3492", "$8.3492 + $0.50 = $7.8492"),
             ("unmetered reserve 0.5;", "unmetered reserve 0.8;"), ("sample 0.50, train 0.75", "sample 0.75, train 0.50"),
             ("$0.00668 per step, $0.401 over 60 steps", "$0.401 per step, $0.00668 over 60 steps"), ("ECE <= 0.06 | C1 Brier 0.2228", "ECE <= 0.2228 | C1 Brier 0.06"),
             ("beats_best_constant_margin` (0.10)", "beats_best_constant_margin` (0.88)"),
             ("a policy right 77.5% of the time passes and one right 50% of the time does not", "a policy right 50% of the time passes and one right 77.5% of the time does not"),
             ("0.212 / 0.426 / 0.653", "0.653 / 0.426 / 0.212"), ("always FAIL_LEAK, p 0.5 (best p) | 0.292", "always FAIL_LEAK, p 0.5 (best p) | -0.608"),
             ("train 1500 (600 LEAK, 600 CLEAN, 300 UNCLEAR)", "train 1500 (300 LEAK, 600 CLEAN, 600 UNCLEAR)"), ("60 GRPO steps, 32 prompts", "32 GRPO steps, 60 prompts"),
             ("weight 2.0 on LEAK, 1.0 on CLEAN", "weight 1.0 on LEAK, 2.0 on CLEAN"), ("`cal_tilt` 1.0, `cal_scale` 0.25", "`cal_tilt` 0.25, `cal_scale` 1.0"),
             ("`abstain_clear` -0.3, `abstain_unclear` +0.9", "`abstain_clear` +0.9, `abstain_unclear` -0.3"), ("`miss` -2.5, `false_alarm` -0.5", "`miss` -0.5, `false_alarm` -2.5"),
             ("0.912 / 0.547 (vs 1.154", "0.547 / 0.912 (vs 1.154"), ("(0.9 / 0.1 / 0.5)", "(0.1 / 0.9 / 0.5)"))
    raw = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    for old, new in swaps:
        assert old in text, old
        assert plan_label_problems(text.replace(old, new, 1), cfg), (old, "the swap was not caught by its label")


def test_the_plans_count_of_equivalent_mutants_is_the_tables():
    """"Every one is killed except the N marked EQUIVALENT in the test table (names)": N and the names are the table's own (the plan said three and listed three while the table had four)."""
    text = re.sub(r"\s+", " ", (GYM / "c2_plan.md").read_text(encoding="utf-8"))
    m = re.search(r"Every one is killed except the (\w+) marked EQUIVALENT in the test table \(([A-Z0-9, ]+?)\)", text)
    assert m, "the sentence is gone"
    names = sorted(n.split("_")[0] for n, _e, _k in MUTANTS if n.endswith("_EQUIVALENT"))
    words = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
    assert words[m.group(1)] == len(names) and sorted(re.findall(r"[A-Z]\d+", m.group(2))) == names, (m.group(1), m.group(2), names)
    assert len(names) == len(set(names)) == 4 and "J1" in names


def test_the_plan_is_what_its_template_and_the_code_generate():
    """`c2_plan.md` is GENERATED: the template (`c2_plan.tmpl.md`) holds the words and a placeholder for every figure the code, the config, the estimate or a check owns, and the plan is the
    template filled from them, byte for byte (rewrite it with `python tests/tools/test_tinker_gym_c2.py --write-plan`). Any edit of the plan, of a figure or of a word, is a difference."""
    cfg = full_cfg()
    text = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    rendered, spans = render_plan(PLAN_TEMPLATE.read_text(encoding="utf-8"), cfg)
    assert text == rendered and len(spans) > 250
    assert plan_problems(text, cfg) == []
    assert plan_problems(text.replace("RL arm", "RL  arm", 1), cfg), "a one-character edit of a word is a difference"


def test_every_number_the_template_writes_itself_is_exempt_in_its_sentence_with_a_true_kind():
    """The numbers of the template that are not placeholders (generated) and not rows of a generated table: each lies in a sentence listed, keyed on its exact text, in `c2_plan_exempt.json`, is of a
    SHAPE one of the sentence's kinds names (heading, list, ordinal, datetime, citation, code, unit) or the sentence is history; no repository file is cited with a line number."""
    cfg = full_cfg()
    template = PLAN_TEMPLATE.read_text(encoding="utf-8")
    assert template_problems(template, cfg) == []
    assert set(_EXEMPT_KINDS) >= {k for ks in plan_exempt_sentences().values() for k in ks} and all(len(r) > 12 for r in _EXEMPT_KINDS.values())


def test_the_exempt_sentences_are_live():
    """Every sentence of `c2_plan_exempt.json` is a sentence of the template today, exactly, and has a literal number in it of a kind it names (no dead key, no kind that is not used)."""
    cfg = full_cfg()
    template = PLAN_TEMPLATE.read_text(encoding="utf-8")
    registry = plan_exempt_sentences()
    sentences = {re.sub(r"\s+", " ", template[a:b]).strip(): (a, b) for a, b in plan_sentences(template)}
    assert not [k for k in registry if k not in sentences], [k[:70] for k in registry if k not in sentences][:3]
    toks = plan_literal_tokens(template, cfg)
    for key, kinds in registry.items():
        a, b = sentences[key]
        shapes = set()
        for s_, e_, _t in toks:
            if a <= s_ and e_ <= b:
                shapes |= _token_kinds(template, s_, e_) or {"history"}
        assert shapes, ("a sentence with no literal number", key[:70])
        assert set(kinds) <= shapes | {"history"} and set(kinds) & shapes, (key[:70], kinds, shapes)


def test_a_history_number_is_not_a_figure_the_code_owns():
    """A number of an earlier draft, an offline measurement or a fact of C1's run that is written literally must be none of the figures the code, the config, the estimate or a check owns
    (`plan_figures`): put into the sentence, a figure the code owns is refused; the history numbers the plan has (0.017, 309, 400, 39, 59, 668, 0.391162, 8) pass."""
    cfg = full_cfg()
    template = PLAN_TEMPLATE.read_text(encoding="utf-8")
    # the collision check itself: a history number equal to an owned figure is named
    assert _history_collisions("0.870", cfg) == ["C.gates.call1_heldout_ba_min"] and _history_collisions("600", cfg)
    assert not _history_collisions("0.017", cfg) and not _history_collisions("668", cfg) and not _history_collisions("0.391162", cfg)
    history = [(t, _history_collisions(t, cfg)) for s_, e_, t in plan_literal_tokens(template, cfg) if not _token_kinds(template, s_, e_)]
    assert history and all(not c for _t, c in history), [h for h in history if h[1]]


def mutate_token(tok):
    """`tok` with its last digit bumped (9 becomes 0): a number the plan did not say."""
    k = max(i_ for i_, ch in enumerate(tok) if ch.isdigit())
    return tok[:k] + str((int(tok[k]) + 1) % 10) + tok[k + 1:]


def flip_sign(tok):
    return ("-" + tok[1:]) if tok[0] == "+" else ("+" + tok[1:]) if tok[0] == "-" else None


def test_every_numeric_token_of_the_plan_is_reported_when_changed():
    """By construction: EACH numeric token of the generated plan, in turn, has its last digit bumped (and, where it carries a sign, the sign flipped): the plan is no longer what the template and the
    code generate, and that is reported. And EACH number the template writes itself, changed in the template: reported by the exemptions (the sentence it was keyed on no longer exists) or, for a
    figure of a generated table, by the table's cells. Leading-dot numbers (.5, -.9) are tokens too."""
    cfg = full_cfg()
    template = PLAN_TEMPLATE.read_text(encoding="utf-8")
    text = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    assert [t for _s, _e, t in plan_tokens(".200 .5 -.9 +.9 4e-6 -0.5")] == [".200", ".5", "-.9", "+.9", "4e-6", "-0.5"]
    toks = plan_tokens(text)
    assert len(toks) > 600 and plan_problems(text, cfg) == []
    missed = []
    for s_, e_, t in toks:
        for new in (mutate_token(t), flip_sign(t)):
            if new is not None and new != t and not plan_problems(text[:s_] + new + text[e_:], cfg, fast=True):
                missed.append(("plan", t, new, re.sub(r"\s+", " ", text[max(0, s_ - 50):e_ + 30])))
    lit = plan_literal_tokens(template, cfg)
    assert len(lit) > 200
    for s_, e_, t in lit:
        for new in (mutate_token(t), flip_sign(t)):
            if new is not None and new != t and not template_problems(template[:s_] + new + template[e_:], cfg):
                missed.append(("template", t, new, re.sub(r"\s+", " ", template[max(0, s_ - 50):e_ + 30])))
    assert missed == [], missed[:5]


def test_a_changed_config_value_or_constant_makes_the_committed_plan_stale(monkeypatch):
    """The figures the plan shows are read from the code, the config and the checks' constants when the test runs: change one (the held-out temperature, the item text bound, a test constant the
    plan quotes) and the committed plan is no longer what is generated (the verifier's 13 figures were frozen text that none of these edits touched)."""
    cfg = full_cfg()
    text = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    assert plan_problems(text, cfg) == []
    cfg2 = copy.deepcopy(cfg)
    cfg2["train"]["heldout_temperature"] = 2.0
    assert plan_problems(text, cfg2)
    monkeypatch.setattr(TR, "_CONFIG_TEXT_MAX", 4000)
    assert plan_problems(text, cfg)
    monkeypatch.undo()
    for key, other in (("run_cap_samples", 2000), ("oversized_question_mb", 20), ("holdback_render_len", 421), ("control_boundary_inflate", 7)):
        monkeypatch.setitem(PLAN_TEST_CONSTANTS, key, other)
        assert plan_problems(text, cfg), key
        monkeypatch.undo()
    monkeypatch.setitem(PLAN_FACTS, "c1_pooled_ba", 0.8776)
    assert plan_problems(text, cfg)
    monkeypatch.undo()
    assert plan_problems(text, cfg) == []


def test_the_plans_numbers_are_generated_tabled_or_exempt_in_these_counts():
    """How many numeric tokens of the plan are generated (a placeholder), are in a generated table, or are written by the template itself (exempt by kind): printed by the test."""
    cfg = full_cfg()
    c = plan_claim_counts(PLAN_TEMPLATE.read_text(encoding="utf-8"), cfg)
    print("plan tokens:", c)
    assert c["generated"] > 250 and c["generated"] + c["table"] + c["literal"] == c["tokens"] and sum(c["exempt by kind"].values()) <= c["literal"]


def test_the_plans_sources_name_symbols_that_exist():
    """The plan cites this repository by symbol, never by line: each symbol it names beside a repository file exists in that file."""
    c1src = (GYM / "c1_train.py").read_text(encoding="utf-8")
    for symbol in ("DEFAULT_STATE_TTL_HOURS", "evaluate_slices"):
        assert f"`{symbol}`" in PLAN_TEMPLATE.read_text(encoding="utf-8") and symbol in c1src, symbol
    assert not re.search(r"\bc[12]_[a-z]+\.py:\d", PLAN_TEMPLATE.read_text(encoding="utf-8"))


def test_the_plans_arithmetic_column_is_the_codes():
    cfg = full_cfg()
    text = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    cells = _plan_arithmetic_cells(text)
    n_dev_evals = len(TR.dev_eval_steps(cfg["train"]))
    want = expected_arithmetic(cfg, 309.355, 117861, 400, cfg["heldout_pin"]["items"], len(_family_stub(cfg)), n_dev_evals)
    for label, cell in want.items():
        assert cells.get(label) == cell, (label, cells.get(label), cell)
    # two-way: each token count of the table is load-bearing (one changed digit is a different cell)
    for label, old, new in (("Stage 1", "264,093", "264,094"), ("sampling prefill", "9,899", "9,898"), ("sampling cache hits", "49,497", "49,496"),
                            ("reference scoring", "78,596", "78,597"), ("training", "80,576", "80,577"), ("Control arm: 80 steps", "10,484.5", "10,484.6")):
        assert old in want[label] and want[label].replace(old, new) != cells[label], label
    assert TR.estimate(cfg, _stub_data(cfg), None, {"tokens": 117861, "n": 400}, mean_prompt_tokens=309.355)["n_dev_evals"] == n_dev_evals


def _family_stub(cfg):
    return [i for i in _stub_data(cfg)["dev"] if i["family"] == "event_knowledge"]


def chk_the_rl_dev_and_save_figure_follows_the_number_of_dev_evaluations(M, tmp=None, data_dir=None):
    """`rl_dev_and_saves` was `rl_dev_evals + 7 * ck`, then `steps // every + 1` evaluations: right only when eval_every divides rl_max_steps. The dev
    evaluations are the steps 0 .. rl_max_steps with `step % eval_every == 0`, plus the last point; the estimate counts them with the same helper the
    loop uses, and (when a data folder is given) a real RL run makes exactly that many."""
    for steps, every, want in ((60, 10, 7), (40, 8, 6), (12, 5, 4), (7, 3, 4), (30, 30, 2), (5, 7, 2), (1, 1, 2)):
        cfg = full_cfg()
        cfg["train"].update({"rl_max_steps": steps, "eval_every": every})
        n = len([k for k in range(steps + 1) if k % every == 0 or k == steps])             # (spelled out here, independently of the code's helper)
        assert n == want
        e = M.estimate(cfg, _stub_data(cfg), None, {"tokens": 117861, "n": 400}, mean_prompt_tokens=309.355)
        ck = cfg["train"]["checkpoint_usd"]
        assert e["n_dev_evals"] == n and M.dev_eval_steps(cfg["train"]) == [k for k in range(steps + 1) if k % every == 0 or k == steps]
        assert e["rl_dev_and_saves"] == pytest.approx(e["rl_dev_evals"] + n * ck, abs=1e-12)
        assert e["rl_arm"] == pytest.approx(e["rl_steps_total"] + e["rl_dev_and_saves"] + e["final_eval_each"], abs=1e-12)
    if data_dir is not None:                                                                   # the real loop evaluates at exactly those steps
        for steps, every in ((7, 3), (6, 4), (4, 5)):
            rig = Rig(sub(tmp, f"sched{steps}_{every}"), data_dir, M=M, train__rl_max_steps=steps, train__eval_every=every, train__early_stop_patience=99,
                      train__checkpoint_usd=0.02)
            res = M.run_rl(rig.ctx(M.FakeBackend(skill=0.5)), stage1_stub())
            assert [h["step"] for h in res["dev_history"]] == M.dev_eval_steps(rig.cfg["train"]) and res["stop"] == "max_steps"
    assert {s // e + 1 for s, e in ((60, 10), (12, 5), (7, 3))} != {s // e + 1 + (s % e != 0) for s, e in ((60, 10), (12, 5), (7, 3))}   # the old count was wrong for 12/5 and 7/3


def test_the_rl_dev_and_save_figure_follows_the_number_of_dev_evaluations(tmp_path, built):
    chk_the_rl_dev_and_save_figure_follows_the_number_of_dev_evaluations(TR, tmp_path, built[0])


def test_the_plans_reserve_table_is_the_codes():
    """The plan's table of what each call holds back (R, R - 2 ck, 0) lists exactly the calls and values of RESERVE_TABLE, which the run itself is checked against
    (`every_reserve_argument`): the sentence "as `evaluate` does" is not a claim the plan can make alone."""
    import re
    text = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    known = {call for _, call in RESERVE_TABLE}
    arms = {"Stage 1": "stage1", "RL arm": "rl", "Control arm": "control"}
    got = {}
    in_table = False
    for line in text.splitlines():
        if line.startswith("| Call | Reserve held back |"):
            in_table = True
            continue
        if in_table and line.startswith("|---"):
            continue
        if in_table and line.startswith("|"):
            label, value = [c.strip() for c in line.strip().strip("|").split("|")[:2]]
            arm = next((v for k, v in arms.items() if label.startswith(k)), None)
            if arm is None:
                assert "final evaluations" in label and value.startswith("nothing"), label
                continue
            for call in re.findall(r"`([a-z_0-9]+)`", label):
                if call in known:
                    got[(arm, call)] = value
        elif in_table:
            break
    assert got == RESERVE_TABLE, sorted(set(got.items()) ^ set(RESERVE_TABLE.items()))
    assert "(as `evaluate` does)" in text


def _main_handlers(source):
    import ast
    tree = ast.parse(source)
    main = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "main")
    out = []
    for n in ast.walk(main):
        if isinstance(n, ast.ExceptHandler):
            t = n.type
            out.append([None] if t is None else [ast.unparse(x) for x in (t.elts if isinstance(t, ast.Tuple) else [t])])
    return out


def test_mains_except_clauses_stay_narrow():
    """The refusal of a bad config or data file is the validators' (a ValueError with one message), not a catch-all in main."""
    src = (GYM / "c2_train.py").read_text(encoding="utf-8")
    handlers = _main_handlers(src)
    assert handlers
    flat = {x for h in handlers for x in h}
    assert not flat & {None, "Exception", "BaseException", "AttributeError"}, flat                                  # (the ledger's own handlers name their errors)
    assert sum(1 for h in handlers if set(h) == {"ValueError", "KeyError", "OSError"}) == 2                           # config load, data load: no TypeError
    widened = src.replace("except (ValueError, KeyError, OSError) as exc:\n        print(_safe_line(f\"refused: {_exc_text(exc)}\"), file=sys.stderr)\n        return EXIT_REFUSED\n    arms",
                          "except Exception as exc:\n        print(_safe_line(f\"refused: {_exc_text(exc)}\"), file=sys.stderr)\n        return EXIT_REFUSED\n    arms")
    assert widened != src and "Exception" in {x for h in _main_handlers(widened) for x in h}                       # two-way: a widened handler is seen


def test_deeply_nested_json_is_a_value_error_in_every_reader(tmp_path):
    """The manifest is read twice (`verify_heldout`, then `load_data`), both through `loads_json`, so mutant J1 (the second read raw) is equivalent: the first read
    already refuses what the second would choke on."""
    deep = "[" * 200000 + "]" * 200000
    with pytest.raises(ValueError, match="nests too deeply"):
        T.loads_json(deep)
    (tmp_path / "x.jsonl").write_text('{"a": 1}\n' + deep + "\n")
    with pytest.raises(ValueError, match="nests too deeply"):
        T.load_jsonl(tmp_path / "x.jsonl")
    (tmp_path / "manifest.json").write_text(deep)
    with pytest.raises(ValueError, match="nests too deeply"):
        T.verify_heldout(tmp_path)
    assert T.loads_json('{"a": [1, 2]}') == {"a": [1, 2]}


def test_jsonl_lines_and_manifests_of_the_wrong_shape_raise_a_value_error(tmp_path):
    good = tmp_path / "g.jsonl"
    good.write_text('{"a": 1}\n\n{"b": 2}\n')
    assert T.load_jsonl(good) == [{"a": 1}, {"b": 2}]
    for text in ('[1, 2]\n', '{"a": 1}\n"x"\n', 'null\n', '3\n'):
        bad = tmp_path / "b.jsonl"
        bad.write_text(text)
        with pytest.raises(ValueError, match="b.jsonl line [12] is not a JSON object"):
            T.load_jsonl(bad)
    T.check_manifest({"files": {"x": {"sha256": "ab"}}}, ("x",))
    for m in ([], "m", None, {"files": []}, {"files": {"x": [1]}}, {"files": {"x": {"sha256": 3}}}, {"files": {}}):
        with pytest.raises(ValueError):
            T.check_manifest(m, ("x",))


def test_the_config_type_check_names_the_place_and_accepts_the_committed_file():
    ref = full_cfg()
    assert TR.config_type_problems(ref, ref) == []
    assert TR.config_type_problems(small_cfg(), ref) == []
    assert TR.config_type_problems({**ref, "train": {**ref["train"], "lr_rl": "x"}}, ref) == ["config train.lr_rl must be a number, not str"]
    assert TR.config_type_problems([], ref) == ["config root must be an object, not list"]
    assert TR.config_type_problems({**ref, "gates": []}, ref) == ["config gates must be an object, not list"]
    many = TR.config_type_problems({k: [] for k in ref}, ref)
    assert len(many) == len(ref)                                                                                  # one problem per place, not a pile
    assert TR.config_type_problems({**ref, "forgetting_eval": {**ref["forgetting_eval"], "c1_train_count": None}}, ref) == []   # null is allowed where the committed file has it
    assert TR.config_type_problems({**ref, "forgetting_eval": {**ref["forgetting_eval"], "c1_train_count": "3"}}, ref)


def test_the_cost_table_test_can_fail():
    cfg = full_cfg()
    e = TR.estimate(cfg, _stub_data(cfg), None, {"tokens": 117861, "n": 400}, mean_prompt_tokens=309.355)
    stale = TR.estimate(cfg, _stub_data(cfg), None, {"tokens": 117861 * 3, "n": 400}, mean_prompt_tokens=309.355)
    assert abs(stale["final_eval_each"] - e["final_eval_each"]) > 5.1e-5 and abs(stale["total_upper_bound"] - e["total_upper_bound"]) > 5.1e-5
    rows = _plan_rows("| Total with the reserve | x | 8.3046 |\n| Stage 1 | y | **0.2381** |")
    assert rows == {"Total with the reserve": "8.3046", "Stage 1": "0.2381"}


def test_the_plans_fallback_and_room_figures_are_the_codes():
    cfg = full_cfg()
    text = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    e = TR.estimate(cfg, _stub_data(cfg), None, {"tokens": 117861, "n": 400}, mean_prompt_tokens=309.355)
    p = cfg["price_usd_per_mtok"]
    tokens = (cfg["train"]["group_size"] - 1) * cfg["train"]["prompts_per_step"] * 309.355
    extra = tokens * (p["prefill"] - p["cached"]) / 1e6                                  # the fallback: the cache hits billed at the full rate
    steps = cfg["train"]["rl_max_steps"]
    room = cfg["caps_usd"]["rl_arm"] - e["rl_arm"]
    for claim in (f"{tokens:,.0f} tokens", f"${extra:.5f} per step", f"${extra * steps:.3f} over {steps} steps",
                  f"${e['total_upper_bound'] + extra * steps:.3f} (${e['total_with_unmetered_reserve'] + extra * steps:.3f} with the reserve)",
                  f"an RL arm of ${e['rl_arm'] + extra * steps:.3f}", f"estimate is ${e['rl_arm']:.3f} against its {cfg['caps_usd']['rl_arm']:.1f} cap",
                  f"${room:.3f} of room, about {int(room / e['rl_per_step'])} more RL steps at ${e['rl_per_step']:.4f}"):
        assert claim in text, claim
    assert extra * steps < cfg["caps_usd"]["unmetered_reserve"] and e["rl_arm"] + extra * steps < cfg["caps_usd"]["rl_arm"]
    assert e["total_with_unmetered_reserve"] + extra * steps < cfg["caps_usd"]["total"]
    assert 1920 * 0.0048 > cfg["caps_usd"]["rl_arm"] and "above the RL arm's 9.0 cap" in text                      # the anchor's top end overruns the cap
    assert "sample_response.py:46-50" in text and "48-51" not in text and "40 more RL steps" not in text


def test_the_cited_docstring_lines_say_what_the_plan_says():
    src = Path("~/valedia-data/tinker_gym/.venv/lib/python3.13/site-packages/tinker/types/sample_response.py").expanduser()
    if not src.exists():
        pytest.skip("the gym venv is not installed here")
    lines = src.read_text().splitlines()[45:50]                                         # lines 46-50
    text = " ".join(l.strip() for l in lines)
    assert "billed as prefix-cache hits" in text and "not multiplied across samples" in text and "billed as cache hits" in text


def test_the_plans_anchor_caps_sum_ledger_and_step_room_figures_are_the_codes():
    import re
    cfg = full_cfg()
    text = (GYM / "c2_plan.md").read_text(encoding="utf-8")
    t, caps = cfg["train"], cfg["caps_usd"]
    # the top of the 15-20x anchor band: prompt-groups x 20 x the C1 datum cost
    n = t["prompts_per_step"] * t["rl_max_steps"]
    rate = 20 * 0.00024
    assert f"{n:,} prompt-groups x ${rate:.4f} = ${n * rate:.1f}" in text and n * rate == pytest.approx(9.216)
    # the caps sum with the reserve, and what it is checked against
    total = caps["stage1_sft"] + caps["rl_arm"] + caps["control_arm"] + caps["unmetered_reserve"]
    assert f"their sum ({total:.1f}) fits the run cap {caps['total']:.1f}" in text and total <= caps["total"]
    # the owner's room: the arithmetic from the prior the plan states (the live ledger is not read here)
    m = re.search(r"with the prior at ([0-9.]+)", text)
    assert m
    prior = float(m.group(1))
    remain = C1.OWNER_C1_CAP_USD - prior
    assert f"${remain:.2f} remain ({C1.OWNER_C1_CAP_USD:g} - {prior:.4f})" in text
    assert f"booking ${caps['total']:.2f} leaves ${remain - caps['total']:.2f} ({remain:.4f} - {caps['total']:g})" in text
    assert remain - caps["total"] > 0
    # the step room, with and without the dev evals and saves that come with each step
    e = TR.estimate(cfg, _stub_data(cfg), None, {"tokens": 117861, "n": 400}, mean_prompt_tokens=309.355)
    room = caps["rl_arm"] - e["rl_arm"]
    n_dev = len(TR.dev_eval_steps(t))
    per_eval = e["rl_dev_evals"] / n_dev + t["checkpoint_usd"]                              # a dev eval, its sampler save, a state save
    eff = e["rl_per_step"] + per_eval / t["eval_every"]
    assert f"about {int(room / e['rl_per_step'])} more RL steps at ${e['rl_per_step']:.4f} each, or about {room / eff:.1f} once the dev evals and state saves" in text
    assert f"(${eff:.4f} per step)" in text
    # two-way: a wrong prior or a wrong sum is not what the plan says
    assert f"${C1.OWNER_C1_CAP_USD - 5.9168:.2f} remain" not in text and "their sum (12.0)" not in text


# ============================================== the mechanical sweep: C1's shared guard (tests/tools/_message_guard.py) with C2's allowlist
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent))
import _message_guard as _mg

# (outermost function, interpolated expression) -> why it is safe.  A "*" expression allows everything in that function.
_C2_PAIRS = {
    ("_run", "frame.lineno"): "a traceback frame's line number (an int); the frame's file and function names go through `_n`",
    ("_run", "state['status']"): "built only from escaped parts (_exc_text, _n, constants) at each of its assignments, which are guarded where made",
    ("_run", "est['fits']"): "a dict of booleans computed by estimate()",
    ("_run", "json.dumps({'plan': {'paid': bool(args.paid), 'arms': list(arms), 'model': model, 'mean_prompt_tokens': round(est['mean_prompt_tokens'], 1), "
             "'estimate_usd': {k: round(v, 4) for k, v in est.items() if isinstance(v, float) and k != 'mean_prompt_tokens'}, 'caps_usd': caps, 'fits': est['fits'], "
             "'run_cap_booked_usd': caps['total']}}, sort_keys=True)"):
        "the plan line (one site, `print(json.dumps({'plan': ...}))`): booleans, the arms (the validated words rl and control), the model id check_config validated against C1's price table, rounded numbers, "
        "the committed `caps_usd` (load_config accepts exactly the committed key set, range-checked numbers) and a dict of booleans; and "
        "`json.dumps` (default `ensure_ascii`) writes a quote and a backslash with a backslash, backspace, tab, newline, form feed and carriage return as \\b \\t \\n \\f \\r, and every other control character, DEL (0x7f) and every non-ASCII character as a \\uXXXX escape: its output is printable ASCII on one line",
    ("_run", "json.dumps({k: final.get(k) for k in ('status', 'paid', 'spent_usd', 'verdict', 'exit_code')})"):
        "the summary line (the other site, after the final report): `status` and `verdict` hold OUTSIDE text, built only from `_exc_text`, `_n`, constants and the stage and arm names; "
        "this test checks EVERY assignment into `state[...]` and `final[...]` of a key the summary line picks (status, paid, spent_usd, verdict, exit_code: found in the source) as a message sink, "
        "so a raw exception or name built into `final['verdict']` is flagged; `paid`, `spent_usd` and `exit_code` are a boolean and numbers; and "
        "`json.dumps` (default `ensure_ascii`) writes a quote and a backslash with a backslash, backspace, tab, newline, form feed and carriage return as \\b \\t \\n \\f \\r, and every other control character, DEL (0x7f) and every non-ASCII character as a \\uXXXX escape: its output is printable ASCII on one line",
    ("_run", "prov['problems']"): "the provenance problem strings: code_provenance builds each from constants and `_n` of every file name",
    ("_audit_item_problem", "_FIELD_MAX['leaky_line']"): "an int from the length table of this file",
    ("_run", "worst['fits']"): "a dict of booleans computed by worst_case_costs()",
    ("_text_problem", "_FIELD_MAX[k]"): "an int from the length table of this file",
    ("_text_problem", "k"): "the loop variable over the literal key-name tuples its two callers pass",
    ("config_range_problems", "path"): "the path of a number of the config just checked: only the committed file's own keys get this far (type_problems refused any other key first)",
    ("config_range_problems", "why"): "a reason string of this file's own range table",
    ("config_type_problems", "f'{path}.{k}' if path else k"): "a key of `ref`, the committed config (the loop is over its items)",
    ("config_type_problems", "path + '.' if path else ''"): "the path of committed keys built by the recursion",
    ("check_config", "c1.HARD_CAP_USD"): "a constant of C1 (a number)",
    ("check_config", "c1.MIN_PAID_CHECKPOINT_USD"): "a constant of C1's price table (a number)",
    ("close", "type(exc).__name__"): "an exception CLASS name",
    ("config_type_problems", "path or 'root'"): "the path of committed keys built by the recursion (or the word root)",
    ("config_type_problems", "type(cfg).__name__"): "a type's class name",
    ("main", "prov['problems']"): "the provenance problem strings: code_provenance builds each from constants and `_n` of every file name",
    ("load_config", "problems[:6]"): "the problem strings `config_type_problems` and `config_range_problems` build: the committed file's own key names, its range table and type names, and `_n` of any other key or text",
    ("load_data", "n"): "the counter of an enumerate over the items (an int)",
    ("load_data", "name"): "the loop variable over the literal tuples ('train', 'dev', 'replay') and ('train', 'dev', 'heldout')",
    ("main", "args.run_id"): "validated by c0().checked_subdir (the run-id pattern) a few lines before it is printed",
    ("main", "c1._OWNER_DECIDES"): "C1's own constant sentence",
    ("main", "p"): "an entry of `problems`: a constant, a message built from escaped parts at its `problems.append` (itself a guarded sink), or one of C0's preflight texts, each escaped by `_n` as it enters the list",
    ("require", "name"): "the loop variable over the literal pair ('arm', 'run')",
    ("run_all", "r['steps']"): "a step counter (an int) returned by run_rl or run_control",
    ("run_stage1", "-(-len(items) // t['sft_batch'])"): "an int computed from the item count and the batch size",
    ("run_stage1", "steps"): "a loop counter (an int)",
    ("save_sampler", "name"): "the fake trainer's own checkpoint name (c2-stage1, c2-rl-stepNNNN ...), chosen by the run code, used only as a fake path",
    ("save_state", "name"): "the fake trainer's own checkpoint name (c2-stage1, c2-rl-stepNNNN ...), chosen by the run code, used only as a fake path",
}
_C2_SAFE_CALLS = {
    "_audit_item_problem": "returns fixed words and its own literal key names",
    "_replay_item_problem": "returns fixed words and its own literal key names",
    "config_type_problems": "returns messages built from the committed file's own key names, type names and `_n` of any other key",
    "paid_config_problems": "returns messages built from constants, numbers and `_n` of every path",
    "checkpoint_problem": "returns text built from constants, numbers and `_n` of everything the service sent",
    "_leaf_problem": "returns fixed words (a number, a string, a list ...)",
    "ledger_missing_reason": "C1's function: returns text built from escaped parts",
}


def _c2_allow(source: str, pairs: dict | None = None, safe_calls: dict | None = None) -> dict:
    """C2's allowlist for the shared guard; the names a caught exception goes by are the defaults plus every `except ... as NAME` of the source."""
    import ast
    names = {"exc", "exc2", "err", "e", "ex", "error"} | {h.name for h in ast.walk(ast.parse(source)) if isinstance(h, ast.ExceptHandler) and h.name}
    return {"pairs": _C2_PAIRS if pairs is None else pairs, "safe_calls": _C2_SAFE_CALLS if safe_calls is None else safe_calls,
            "escapers": {"_n", "_exc_text"}, "guards": {"_safe_line", "scrub"}, "exc_names": names}


def _c2_printed_keys(tree) -> set:
    """The keys of `final` that reach a print: those the summary line `print(json.dumps({k: final.get(k) for k in (...)}))` picks (found in the source, not assumed)."""
    import ast
    keys = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
            for sub_ in ast.walk(node):
                if isinstance(sub_, ast.DictComp) and isinstance(sub_.generators[0].iter, ast.Tuple):
                    keys |= {e.value for e in sub_.generators[0].iter.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
    return keys


def _c2_assignments_as_sinks(source: str) -> str:
    """The source with every assignment into `final[KEY]` or `state[KEY]` for a KEY that reaches a print (the keys of the summary line: status, verdict, the numbers) rewritten to assign
    `state["status"]`, the one subscript the shared guard treats as a sink: a raw exception or name built into `final["verdict"]` is then checked like a message (the shared guard alone never
    looks at it; `final` is also handed back as a dict, which it does not follow). Line numbers are not kept."""
    import ast
    tree = ast.parse(source)
    printed = _c2_printed_keys(tree) or {"status", "verdict"}                                   # (a fragment without the print site: the two text keys)

    class Rewrite(ast.NodeTransformer):
        @staticmethod
        def _is_sink_target(t):
            return (isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id in ("final", "state")
                    and isinstance(t.slice, ast.Constant) and t.slice.value in printed)

        def visit_Assign(self, node):
            self.generic_visit(node)
            if any(self._is_sink_target(t) or (isinstance(t, ast.Tuple) and any(self._is_sink_target(e) for e in t.elts)) for t in node.targets):
                node.targets = [ast.Subscript(value=ast.Name(id="state", ctx=ast.Load()), slice=ast.Constant(value="status"), ctx=ast.Store())]
            return node
    tree = Rewrite().visit(tree)
    ast.fix_missing_locations(tree)
    return ast.unparse(tree)


def _c2_unescaped_interpolations(source: str, pairs: dict | None = None, used: set | None = None) -> list:
    source = _c2_assignments_as_sinks(source)
    return _mg.unescaped_interpolations(source, _c2_allow(source, pairs), used)


def _c2_stderr_prints_not_through_safe_line(source: str) -> list:
    """Every `print(..., file=sys.stderr)` whose first argument is not a call of `_safe_line` (line numbers)."""
    import ast
    bad = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print" and any(k.arg == "file" for k in node.keywords):
            first = node.args[0] if node.args else None
            if not (isinstance(first, ast.Call) and isinstance(first.func, ast.Name) and first.func.id == "_safe_line"):
                bad.append(node.lineno)
    return bad


def _replace_node(source: str, node, text: str) -> str:
    lines = source.splitlines(keepends=True)
    starts = [0]
    for l in lines:
        starts.append(starts[-1] + len(l.encode("utf-8")))
    raw = source.encode("utf-8")
    a = starts[node.lineno - 1] + node.col_offset
    b = starts[node.end_lineno - 1] + node.end_col_offset
    return (raw[:a] + text.encode("utf-8") + raw[b:]).decode("utf-8")


def _c2_escape_sites(source: str):
    """(node, inner-argument text) of every `_n(...)` that sits inside a message f-string, and of every `_safe_line(...)` that is the
    first argument of a stderr print: the sites whose removal the guard must notice."""
    import ast
    tree = ast.parse(source)
    parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
    out = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("_n", "_safe_line") and node.args):
            continue
        up = parents.get(node)
        in_fstring = isinstance(up, ast.FormattedValue)
        is_print_arg = (isinstance(up, ast.Call) and isinstance(up.func, ast.Name) and up.func.id == "print"
                        and any(k.arg == "file" for k in up.keywords) and up.args and up.args[0] is node)
        if (node.func.id == "_n" and in_fstring) or (node.func.id == "_safe_line" and is_print_arg):
            out.append((node, ast.get_source_segment(source, node.args[0])))
    return out


def test_every_message_interpolation_is_escaped_or_allowlisted_with_a_reason_in_c2():       # (not 'test_source_': a mutant runner may deselect that)
    import re as _re
    source = (GYM / "c2_train.py").read_text(encoding="utf-8")
    used = set()
    assert _c2_unescaped_interpolations(source, None, used) == []
    assert _c2_stderr_prints_not_through_safe_line(source) == []
    assert all(isinstance(r, str) and len(r) > 12 for r in list(_C2_PAIRS.values()) + list(_C2_SAFE_CALLS.values()))           # every entry carries a reason
    assert not any(t in ("exc", "err", "str(exc)", "repr(exc)", "e", "ex") for _, t in _C2_PAIRS)                              # no blanket pass for exception text
    assert _mg.stale_entries(_c2_allow(source), used) == [], "allowlist entries that match no live site"                       # every entry is live
    # two-way 1: every message shape the guard knows is flagged when it carries a raw name or a bare exception
    shapes = {
        "f-string with a raw name": 'def f(rel):\n    raise ValueError(f"{rel} differs")\n',
        "repr is not enough": 'def f(name):\n    raise ValueError(f"bad {name!r}")\n',
        "f-string in a return": 'def f(other):\n    return f"x {other.name} y"\n',
        "stdout print of a raw exception": 'def f(exc):\n    why = f"{type(exc).__name__}: {str(exc)[:120]}"\n    print(f"[{why}]")\n',
        "stdout print of a name": 'def f(d):\n    print(f"run {d.name}")\n',
        "concatenation": 'def f(d):\n    raise ValueError("run " + d.name + " is bad")\n',
        "% formatting": 'def f(d):\n    problems.append("run %s is bad" % d.name)\n',
        "% formatting with a tuple": 'def f(d, n):\n    print("run %s of %d" % (d.name, n))\n',
        ".format": 'def f(d):\n    raise ValueError("run {} is bad".format(d.name))\n',
        ".format with a keyword": 'def f(d):\n    print("run {x} is bad".format(x=d.name))\n',
        "built in a variable, raised later": 'def f(d):\n    msg = f"run {d.name} is bad"\n    raise ValueError(msg)\n',
        "built by +=, printed": 'def f(d):\n    msg = "run "\n    msg += d.name\n    print(msg, file=sys.stderr)\n',
        "a status assignment": 'def f(d):\n    state["status"] = f"run {d.name}"\n',
        "a raw name through a ternary": 'def f(d, ok):\n    return f"x {d.name}" if ok else "y"\n',
        "a return tuple's last field": 'def f(d):\n    return 1, f"x {d.name}"\n',
        "a yield": 'def f(d):\n    yield f"x {d.name}"\n',
        "bare exception in an f-string": 'def f(exc):\n    problems.append(f"it failed: {exc}")\n',
        "str(exc) in a log call": 'def f(exc):\n    log.warning("failed: %s", str(exc)[:200])\n',
        "str(exc) inside _safe_line": 'def f(exc):\n    print(_safe_line(f"{type(exc).__name__}: {str(exc)[:200]}"), file=sys.stderr)\n',
        "repr(exc)": 'def f(exc):\n    print(f"x {repr(exc)}")\n',
        "err in a log call": 'def f(err):\n    log.error("failed: %s", err)\n',
        "a raw exception inside json.dumps in a print (the allowlist made the guard blind to it)": 'def _run(exc):\n    print(json.dumps({"raw": str(exc)}))\n',
        "a raw name built into final['verdict'] (the shared guard never looked at it)": 'def _final(args):\n    final["verdict"] = f"INVALID: {args.c1_checkpoint}"\n',
        "str(exc) held in a local and put into final['verdict']": 'def _final(exc):\n    msg = str(exc)\n    final["verdict"] = msg\n',
        "a raw name inside json.dumps in a print": 'def _run(d):\n    print(json.dumps({"name": d.name}))\n',
        "a CostCapReached message": 'def f(d):\n    raise c1.CostCapReached(f"over {d.name}")\n',
        "an UPPERCASE name holding str(exc)": 'def f(exc):\n    MSG = str(exc)\n    raise ValueError(MSG)\n',
        "a name holding f-string text of an exception": 'def f(exc):\n    why = f"bad: {exc}"\n    problems.append(why)\n',
        "a string precision spec is not numeric": 'def f(exc):\n    t = str(exc)\n    print(f"{t:.200}")\n',
        "exception text carried through two names": 'def f(exc):\n    a = str(exc)\n    b = "x " + a\n    raise ValueError(f"{b}")\n',
        "an exception named ex": 'def f(ex):\n    problems.append(f"x {ex}")\n',
        "an exception bound by except under another name": 'def f():\n    try:\n        g()\n    except OSError as boom:\n        problems.append(f"x {boom}")\n',
        "a disk-derived name inside _safe_line": 'def f(p):\n    print(_safe_line(f"refused: {p.name}"), file=sys.stderr)\n',
        "a disk-derived name in a concatenation inside _safe_line": 'def f(p):\n    print(_safe_line("refused: " + p.name), file=sys.stderr)\n',
    }
    for label, code in shapes.items():                                                                      # every shape is flagged by the shared guard itself (no supplement)
        assert _c2_unescaped_interpolations(code, {}), (label, "this shape was not flagged")
    # a name the allowlist excuses (`name` in load_data, `p` in main, ...) is still flagged where it holds exception text
    for func, name in (("main", "why"), ("load_data", "name"), ("_run", "state"), ("check_config", "key"), ("main", "p"), ("require", "name")):
        code = f'def {func}(exc):\n    {name} = str(exc)\n    problems.append({name})\n'
        assert _c2_unescaped_interpolations(code), (func, name, "an allowlisted name holding exception text was not flagged")
        assert _c2_unescaped_interpolations(code, {(func, name): "a reason that must not excuse exception text"}), (func, name, "an allowlist entry excused exception text")
    assert _c2_stderr_prints_not_through_safe_line('def f(s):\n    print(s, file=sys.stderr)\n    print("x", file=sys.stderr)\n') == [2, 3]
    # ... and the escaped versions of the same shapes pass
    clean = {
        "_n in an f-string": 'def f(d):\n    raise ValueError(f"run {_n(d.name)} is bad")\n',
        "_n in a concatenation": 'def f(d):\n    raise ValueError("run " + _n(d.name) + " is bad")\n',
        "_n in % formatting": 'def f(d):\n    problems.append("run %s is bad" % _n(d.name))\n',
        "_n in .format": 'def f(d):\n    print("run {} is bad".format(_n(d.name)))\n',
        "_exc_text via a variable": 'def f(exc):\n    why = _exc_text(exc, 120)\n    print(f"[{why}]")\n',
        "_exc_text in an f-string": 'def f(exc):\n    problems.append(f"it failed: {_exc_text(exc)}")\n',
        "a numeric format spec": 'def f(x):\n    print(f"cost {x:.4f} and {x:,d}")\n',
        "an UPPERCASE constant": 'def f():\n    print(f"cap {HARD_CAP}")\n',
        "an except name that holds only escaped text": 'def f():\n    try:\n        g()\n    except OSError as boom:\n        why = _exc_text(boom)\n        problems.append(f"x {why}")\n',
        "_exc_text in a log call": 'def f(exc):\n    log.warning("failed: %s", _exc_text(exc, 200))\n',
        "a message variable made of escaped parts": 'def f(d):\n    msg = f"run {_n(d.name)} is bad"\n    raise ValueError(msg)\n',
    }
    for label, code in clean.items():
        assert _c2_unescaped_interpolations(code, {}) == [], (label, _c2_unescaped_interpolations(code, {}))
    # two-way 2: the real source with ONE _n or _safe_line removed (each site in turn) is flagged by one of the two checks
    sites = _c2_escape_sites(source)
    assert len(sites) >= 25
    for node, inner in sites:
        mutated = _replace_node(source, node, inner)
        assert _c2_unescaped_interpolations(mutated) or _c2_stderr_prints_not_through_safe_line(mutated), (node.func.id, inner, "went unnoticed")
    # two-way 3: each `_exc_text(...)` site reverted to a raw exception shape is flagged (every one of them, not a sample)
    import ast as _ast
    exc_sites = list(_re.finditer(r"_exc_text\(([A-Za-z_][\w.]*)(?:, \d+)?\)", source))             # (a name or an attribute: `exc`, `err`, `exc.cause`)
    calls = [n for n in _ast.walk(_ast.parse(source)) if isinstance(n, _ast.Call) and isinstance(n.func, _ast.Name) and n.func.id == "_exc_text"]
    assert len(exc_sites) >= 10 and len(exc_sites) == len(calls), (len(exc_sites), len(calls))                  # every call of `_exc_text`: none missed by the pattern (exc.cause was)
    assert any(m.group(1) == "exc.cause" for m in exc_sites)
    for m in exc_sites:
        for raw_shape in (f'f"{{{m.group(1)}}}"', f"str({m.group(1)})"):
            mutated = source[:m.start()] + raw_shape + source[m.end():]
            assert _c2_unescaped_interpolations(mutated), (m.group(0), raw_shape, "reverting this _exc_text went unnoticed")
    # two-way 4: a stderr print that skips _safe_line is flagged even when its text is a plain variable
    mutated = source.replace('print(_safe_line(state["status"]), file=sys.stderr)', 'print(state["status"], file=sys.stderr)', 1)
    assert mutated != source and _c2_stderr_prints_not_through_safe_line(mutated)
    # two-way 5: the pre-repair-12 shapes of the run-failed status, log line and stderr line are flagged
    for old, new in (('f"error: {_exc_text(exc, 200)}"', 'f"error: {type(exc).__name__}: {str(exc)[:200]}"'),
                     ('"run failed: %s", _exc_text(exc, 300)', '"run failed: %s", f"{type(exc).__name__}: {str(exc)[:300]}"'),
                     ('"closing the client failed: " + _exc_text(exc, 200)', '"closing the client failed: " + f"{exc}"')):
        assert source.count(old) == 1 and _c2_unescaped_interpolations(source.replace(old, new)), old


def test_a_service_expiry_with_a_newline_and_a_command_is_one_escaped_line_through_main(rig, capsys):
    import re
    evil = "2026-12-01\nrm -rf /tmp/x \x1b[31m"
    backend = TR.FakeBackend()
    backend.checkpoint = {"found": True, "expires_at": evil}                       # what a hostile or broken service could send
    code = rig.main(backend, paid=True, runs=rig.tmp / "runs-evil")
    err = capsys.readouterr().err
    assert code == TR.EXIT_REFUSED and backend.opened is False
    lines = [l for l in err.splitlines() if l.strip()]
    assert len(lines) == 1 and lines[0].startswith("refused: "), lines                 # exactly one line
    assert "\\x0arm\\x20-rf\\x20/tmp/x\\x20\\x1b" in lines[0] and "\x1b" not in err and "\nrm" not in err
    assert not (rig.tmp / "runs-evil" / "c2-test-a").exists()
    # an expiry that is a proper timestamp still works, and a value that is not a timestamp is refused the same way for any text
    ok = TR.FakeBackend()
    assert rig.main(ok, paid=True, runs=rig.tmp / "runs-ok") == TR.EXIT_OK
    why = TR.checkpoint_problem({"found": True, "expires_at": "x\ny"}, 12)
    assert why and "\n" not in why and "x\\x0ay" in why


def test_a_config_path_and_a_data_error_with_newlines_are_escaped_through_main(rig, capsys):
    argv = ["--data-dir", str(rig.data_dir), "--config", str(rig.tmp / "no\nsuch\x1b.json")]
    code = TR.main(argv, backend=TR.FakeBackend(), environ=rig.env, cwd=rig.tmp, runs_dir=None)
    err = capsys.readouterr().err
    lines = [l for l in err.splitlines() if l.strip()]
    assert code == TR.EXIT_REFUSED and len(lines) == 1 and "\x1b" not in err and "no" in lines[0]            # one line, no raw escape code
    bad = TR.main(["--data-dir", str(rig.tmp / "no\nsuch"), "--config", str(rig.cfg_path)], backend=TR.FakeBackend(), environ=rig.env,
                  cwd=rig.tmp, runs_dir=None)
    err = capsys.readouterr().err
    assert bad == TR.EXIT_REFUSED and len([l for l in err.splitlines() if l.strip()]) == 1 and "\nsuch" not in err


if __name__ == "__main__":                                                  # python tests/tools/test_tinker_gym_c2.py --write-plan : regenerate tools/tinker_gym/c2_plan.md from its template
    if "--write-plan" in sys.argv:
        (GYM / "c2_plan.md").write_text(render_plan(PLAN_TEMPLATE.read_text(encoding="utf-8"), full_cfg())[0], encoding="utf-8")
        print("wrote", GYM / "c2_plan.md")
