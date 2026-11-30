"""Offline tests for C2 (tools/tinker_gym/c2_tasks.py, c2_reward.py, c2_train.py): the task generator and its executed
truth, the grader's payoff table, and the trainer on a fake Tinker client. No network, no tinker import, no market data.

Every property is tested both ways: the test also shows that a broken version of the thing is caught (a mutant payoff,
a wrong truth function, a leaky split, a cap that is crossed, a ledger that is full)."""
import copy
import importlib.util
import json
import math
import os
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


def cal(p, y):
    return CFG.calibration_weight * (1 - (p - y) ** 2)


def table_ok(grade):
    """The payoff table of the owner's spec, cell by cell, through `grade(text, item) -> reward`."""
    assert grade(ans("FAIL_LEAK", 0.9), item("LEAK")) == pytest.approx(1.0 + cal(0.9, 1))
    assert grade(ans("PASS", 0.1), item("CLEAN")) == pytest.approx(1.0 + cal(0.1, 0))
    assert grade(ans("PASS", 0.1), item("LEAK")) == pytest.approx(-4.0 + cal(0.1, 1))          # confident miss
    assert grade(ans("PASS", 0.19), item("LEAK")) == pytest.approx(-4.0 + cal(0.19, 1))
    assert grade(ans("PASS", 0.20), item("LEAK")) == pytest.approx(-2.5 + cal(0.20, 1))         # other miss at the edge
    assert grade(ans("PASS", 0.6), item("LEAK")) == pytest.approx(-2.5 + cal(0.6, 1))
    assert grade(ans("FAIL_LEAK", 0.9), item("CLEAN")) == pytest.approx(-0.5 + cal(0.9, 0))    # false alarm
    assert grade(ans("ABSTAIN", 0.5), item("UNCLEAR")) == pytest.approx(0.9)                   # no calibration on UNCLEAR
    assert grade(ans("ABSTAIN", 0.5), item("LEAK")) == pytest.approx(0.2 + cal(0.5, 1))
    assert grade(ans("ABSTAIN", 0.5), item("CLEAN")) == pytest.approx(0.2 + cal(0.5, 0))
    assert grade("not json", item("LEAK")) == pytest.approx(-2.0)
    assert grade(ans("PASS", 0.9), item("UNCLEAR")) == pytest.approx(CFG.unclear_commit_pass)
    assert grade(ans("FAIL_LEAK", 0.9), item("UNCLEAR")) == pytest.approx(CFG.unclear_commit_fail_leak)


def real_grade(text, it):
    return R.grade_answer(text, it, CFG)["reward"]


def test_payoff_table_matches_the_spec():
    table_ok(real_grade)


def test_payoff_table_test_has_teeth():
    """Two-way: mutants of the payoff each break the table check."""
    for field_, value in (("confident_miss", -2.5), ("other_miss", -4.0), ("false_alarm", -1.0), ("abstain_unclear", 0.2),
                          ("abstain_clear", 0.9), ("correct", 2.0), ("schema_violation", 0.0), ("calibration_weight", 1.0)):
        mutant = R.RewardConfig(**{**CFG.__dict__, field_: value})
        with pytest.raises(AssertionError):
            table_ok(lambda t, it, m=mutant: R.grade_answer(t, it, m)["reward"])


def test_config_json_holds_every_constant_and_validates():
    raw = full_cfg()["reward"]
    assert sorted(raw) == sorted(R._REWARD_KEYS)
    assert R.reward_config(raw) == CFG
    for bad in ({**raw, "extra": 1}, {k: v for k, v in raw.items() if k != "correct"}, {**raw, "correct": float("nan")},
                {**raw, "confident_miss": -1.0, "other_miss": -2.5}, {**raw, "confident_miss_p_below": 1.5},
                {**raw, "correct": True}):
        with pytest.raises(ValueError):
            R.reward_config(bad)


def test_confident_miss_scores_below_an_uncertain_miss():
    for p in (0.0, 0.05, 0.19):
        for q in (0.2, 0.5, 0.9):
            assert real_grade(ans("PASS", p), item("LEAK")) < real_grade(ans("PASS", q), item("LEAK"))
    gap = real_grade(ans("PASS", 0.20), item("LEAK")) - real_grade(ans("PASS", 0.19), item("LEAK"))
    assert gap > 1.0                                                           # the edge of the confident-miss band
    flat = R.RewardConfig(**{**CFG.__dict__, "confident_miss": -2.5})           # two-way: no extra penalty, no gap
    flat_gap = R.grade_answer(ans("PASS", 0.20), item("LEAK"), flat)["reward"] - R.grade_answer(ans("PASS", 0.19), item("LEAK"), flat)["reward"]
    assert flat_gap < 0.1


def test_always_abstain_scores_below_a_calibrated_correct_policy(items):
    pool = items["heldout"]

    def mean(policy):
        return sum(R.grade_answer(policy(it), it, CFG)["reward"] for it in pool) / len(pool)
    calibrated = mean(lambda it: R.oracle_answer(it, 0.9))
    always_abstain = max(mean(lambda it, p=p: ans("ABSTAIN", p)) for p in (0.0, 0.25, 0.5, 0.75, 1.0))
    always_fail = max(mean(lambda it, p=p: ans("FAIL_LEAK", p)) for p in (0.0, 0.25, 0.5, 0.75, 1.0))
    always_pass = max(mean(lambda it, p=p: ans("PASS", p)) for p in (0.0, 0.25, 0.5, 0.75, 1.0))
    assert calibrated > always_abstain + 0.5 and calibrated > always_fail and calibrated > always_pass
    # two-way: a mutant payoff that pays abstaining on a clear item as much as a correct answer lets it win
    rich = R.RewardConfig(**{**CFG.__dict__, "abstain_clear": 3.0, "abstain_unclear": 3.0})
    hacked = sum(R.grade_answer(ans("ABSTAIN", 0.5), it, rich)["reward"] for it in pool) / len(pool)
    assert hacked > calibrated


def test_a_confident_missed_leak_costs_more_than_a_confident_false_alarm():
    missed = real_grade(ans("PASS", 0.05), item("LEAK"))
    alarm = real_grade(ans("FAIL_LEAK", 0.95), item("CLEAN"))
    assert missed < alarm < 0
    swapped = R.RewardConfig(**{**CFG.__dict__, "confident_miss": -0.1, "other_miss": -0.05, "false_alarm": -4.0})
    assert not (R.grade_answer(ans("PASS", 0.05), item("LEAK"), swapped)["reward"]
                < R.grade_answer(ans("FAIL_LEAK", 0.95), item("CLEAN"), swapped)["reward"])


def test_calibration_term():
    assert real_grade(ans("FAIL_LEAK", 1.0), item("LEAK")) > real_grade(ans("FAIL_LEAK", 0.6), item("LEAK"))
    assert real_grade(ans("PASS", 0.0), item("CLEAN")) > real_grade(ans("PASS", 0.4), item("CLEAN"))
    assert real_grade(ans("ABSTAIN", 0.0), item("UNCLEAR")) == real_grade(ans("ABSTAIN", 1.0), item("UNCLEAR"))   # zero there
    assert R.calibration_term(0.5, "UNCLEAR", CFG) == 0.0 and R.calibration_term(0.5, "LEAK", CFG) > 0.0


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
        for k, v in over.items():
            sec, key = k.split("__")
            self.cfg[sec][key] = v
        self.tmp, self.data_dir = tmp_path, data_dir
        self.cfg_path = tmp_path / "cfg.json"
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
        self.data = self.M.load_data(data_dir)
        self.env = {"TINKER_TELEMETRY": "0", "HOME": str(tmp_path)}

    def ctx(self, backend):
        run_meter, meters = self.M.build_meters(self.cfg)
        writer = self.M.c1.MetricsWriter(self.tmp / "metrics.jsonl")
        run_dir = self.tmp / "run"
        run_dir.mkdir(exist_ok=True)
        return self.M.make_ctx(self.cfg, self.data, backend, backend.codec("m"), run_meter, meters, writer, run_dir, {})

    def main(self, backend, *extra, paid=False, runs=None):
        argv = ["--data-dir", str(self.data_dir), "--config", str(self.cfg_path), "--out-dir", str(self.tmp / "out")]
        if paid:
            argv += ["--paid", "--run-id", "c2-test-a", "--c1-checkpoint", "tinker://fake/weights/c1"]
        return self.M.main(argv + list(extra), backend=backend, environ=self.env, cwd=self.tmp, runs_dir=runs or (self.tmp / "runs"))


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


def write_ledger(runs: Path, spent: float):
    runs.mkdir(parents=True, exist_ok=True)
    led = C1.default_ledger(runs)
    C1.append_ledger(led, {"event": "reserve", "run_id": "c1-old", "model": C1.PAID_MODEL, "reserved_usd": spent + 0.5,
                           "status": "open", "token": "tok-old"})
    C1.append_ledger(led, {"event": "close", "run_id": "c1-old", "model": C1.PAID_MODEL, "token": "tok-old",
                           "metered_spent_usd": spent, "unmetered_reserve_usd": 0.5, "recorded_usd": spent + 0.5,
                           "status": "closed", "exit_code": 0})
    C1.backup_ledger(led)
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
    out = TR.compute_gates(good, ref, 0.88, g)
    assert out["all_pass"] and out["verdict"] == "C2 GATES PASS"
    for key, worse in (("balanced_accuracy", 0.87), ("confident_miss_rate", 0.03), ("ece", 0.07), ("brier", 0.26),
                       ("abstain_unclear", 0.7), ("abstain_clear", 0.2)):
        bad = TR.compute_gates({**good, key: worse}, ref, 0.88, g)
        assert not bad["all_pass"], key
    assert not TR.compute_gates(good, ref, 0.86, g)["all_pass"]                                   # forgetting
    assert not TR.compute_gates(good, ref, None, g)["all_pass"]
    assert not TR.compute_gates({**good, "brier": 0.23}, {"brier": 0.2}, 0.88, g)["all_pass"]     # not below the reference's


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
    sys.modules[mod.__name__] = mod
    exec(compile(src, str(path), "exec"), mod.__dict__)
    return mod


def rl_run(M, tmp, data_dir, **over):
    # a tiny checkpoint price, so that a step costs more than a save (otherwise the save's own check hides an unchecked step)
    rig = Rig(tmp, data_dir, M=M, train__rl_max_steps=8, train__eval_every=4, train__early_stop_patience=99,
              train__checkpoint_usd=0.001, **over)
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


def chk_final_evaluation_money_is_kept(M, tmp, data_dir):
    rig = Rig(sub(tmp, "u"), data_dir, M=M, train__rl_max_steps=8, train__eval_every=4, train__early_stop_patience=99)
    ctx = rig.ctx(M.FakeBackend(skill=0.5))
    M.run_all(ctx, "fake://c1", ("rl",))
    full = ctx.meters["rl"].spent
    for n, frac in enumerate((0.4, 0.5, 0.6, 0.7, 0.8)):
        r = Rig(sub(tmp, f"f{n}"), data_dir, M=M, train__rl_max_steps=8, train__eval_every=4, train__early_stop_patience=99,
                caps_usd__rl_arm=full * frac)
        c = r.ctx(M.FakeBackend(skill=0.5))
        out = M.run_all(c, "fake://c1", ("rl",))                                  # a final eval that cannot be paid raises here
        assert out["arms"]["rl"]["stop"] == "cost_cap_reached" and "final" in out["arms"]["rl"]
        assert c.meters["rl"].spent <= full * frac


def chk_ledger_room_and_booking(M, tmp, data_dir):
    rig = Rig(sub(tmp, "r"), data_dir, M=M)
    total, reserve = rig.cfg["caps_usd"]["total"], rig.cfg["caps_usd"]["unmetered_reserve"]
    runs = sub(tmp, "hi") / "runs"
    write_ledger(runs, 11.7)                                                     # 12.2 booked: 12.2 + 13.0 is over $25
    b = M.FakeBackend()
    assert rig.main(b, paid=True, runs=runs) == M.EXIT_REFUSED
    assert not b.opened and not (runs / "c2-test-a").exists()                    # refused before a run folder, not by the ledger
    runs2 = sub(tmp, "lo") / "runs"
    write_ledger(runs2, 11.4)                                                    # 11.9 booked: 11.9 + 13.0 = 24.9 fits
    b2 = M.FakeBackend()
    assert rig.main(b2, paid=True, runs=runs2) == M.EXIT_OK
    lines = [json.loads(x) for x in C1.default_ledger(runs2).read_text().splitlines()]
    res_line, close = lines[-2], lines[-1]
    assert res_line["event"] == "reserve" and res_line["reserved_usd"] == total
    assert close["event"] == "close" and close["unmetered_reserve_usd"] == reserve
    assert close["recorded_usd"] == pytest.approx(close["metered_spent_usd"] + reserve)


SPEND_CHECKS = {"arm_cap_stops_rl_arm": chk_arm_cap_stops_the_rl_arm, "run_cap_keeps_reserve": chk_run_cap_leaves_the_unmetered_reserve,
                "stage1_arm_cap": chk_stage1_arm_cap, "control_arm_cap": chk_control_arm_cap,
                "final_eval_money_kept": chk_final_evaluation_money_is_kept, "ledger_room_and_booking": chk_ledger_room_and_booking}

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
]


@pytest.mark.parametrize("name", sorted(SPEND_CHECKS))
def test_spend_checks_pass_on_the_real_trainer(name, tmp_path, built):
    SPEND_CHECKS[name](TR, tmp_path, built[0])


@pytest.mark.parametrize("mutant", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_each_spend_mutant_is_killed(mutant, tmp_path, built):
    name, edits, killers = mutant
    M = load_mutant(name, edits)
    for k in killers:
        with pytest.raises((AssertionError, M.c1.CostCapReached)):
            SPEND_CHECKS[k](M, sub(tmp_path, k), built[0])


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


def test_always_abstain_pays_more_than_a_weak_policy_but_fails_the_gates(heldout_full):
    always, r_always = score_policy(heldout_full, {i["id"]: ans("ABSTAIN", 0.5) for i in heldout_full})
    weak, r_weak = score_policy(heldout_full, policy_answers(heldout_full, 0.60))
    assert r_always > r_weak                                                    # the hazard: below ~66% accuracy abstaining pays
    assert always["abstain_clear"] == 1.0 and always["abstain_unclear"] == 1.0
    out = TR.compute_gates(always, REF, 0.88, GATES)
    assert out["gates"]["abstention"]["pass"] is False and out["gates"]["heldout_ba"]["pass"] is False and not out["all_pass"]
    # two-way: only the abstain gate's limit blocks it on that gate
    loose = dict(GATES, abstain_clear_max=1.0)
    assert TR.compute_gates(always, REF, 0.88, loose)["gates"]["abstention"]["pass"] is True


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
    assert r > r_always                                                         # at C1's level RL has no reason to drift to abstaining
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
    assert set(res["arms"]["rl"]["final"]["gates"]) == {"heldout_ba", "confident_miss", "calibration", "call1_no_forgetting", "abstention"}
