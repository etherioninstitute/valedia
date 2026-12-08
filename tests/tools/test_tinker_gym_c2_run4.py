"""Run 4 of C2: the causal trace, the factored p_leak advantage, the checkpoint pick, the disjoint Stage-1 priors, the purge of the held-out mechanisms, the owner-cap line. No network, no credentials, no cost."""
from __future__ import annotations

import importlib.util
import json
import math
import random
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GYM = REPO / "tools" / "tinker_gym"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_gym_c2_run4_test_{name}", GYM / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


T = _load("c2_tasks")
R = _load("c2_reward")
TR = _load("c2_train")
PI = _load("c2_pilot")
SOLVER = _load("c2_trace")
CFG = json.loads((GYM / "c2_config.json").read_text(encoding="utf-8"))

NEW_TRAIN = ("shift_chain_cancel", "dataflow_shift", "reverse_in_function", "visible_dataclass", "visible_classattr", "visible_dictentry")
NEW_DEV = ("gradient_central", "cumulative_share", "qcut_bucket")


def _item(truth="LEAK", code=None, **kw):
    code = code or "import pandas as pd\n\n\ndef feature(df):\n    x = df['close']\n    out = x.shift(-1)\n    return out.to_frame('out')\n"
    return {"id": "i1", "truth": truth, "code": code, "detector": "feature", "leaky_line": "out = x.shift(-1)", **kw}


# ----------------------------------------------------------------------------------------------------- the answer and the trace

def test_the_answer_writes_the_trace_first_and_the_verdict_last_and_the_parser_takes_it_back():
    text = R.answer_text("FAIL_LEAK", 0.85, "out = x.shift(-1)", "|sh-1|+1")
    assert list(json.loads(text)) == ["trace", "evidence", "p_leak", "verdict"] == list(R.ANSWER_ORDER)
    assert text.index('"trace"') < text.index('"p_leak"') < text.index('"verdict"')
    parsed = R.parse_answer(text)
    assert parsed["trace"] == "|sh-1|+1" and parsed["verdict"] == "FAIL_LEAK" and parsed["p_leak"] == 0.85


def test_the_parser_refuses_an_answer_without_a_trace_or_with_an_overlong_one_or_with_another_key():
    old = json.dumps({"evidence": "", "p_leak": 0.2, "verdict": "PASS"})
    with pytest.raises(ValueError):
        R.parse_answer(old)
    with pytest.raises(ValueError):
        R.parse_answer(R.answer_text("PASS", 0.2, "", "x" * (CFG["reward"]["trace_max_chars"] + 1)))
    with pytest.raises(ValueError):
        R.parse_answer(json.dumps({"trace": "", "evidence": "", "p_leak": 0.2, "verdict": "PASS", "extra": 1}))
    with pytest.raises(ValueError):
        R.parse_answer(json.dumps({"trace": 3, "evidence": "", "p_leak": 0.2, "verdict": "PASS"}))
    assert R.parse_answer(R.answer_text("PASS", 0.2, "", "x" * CFG["reward"]["trace_max_chars"]))["verdict"] == "PASS"


def test_the_trace_earns_nothing_and_costs_nothing():
    it = _item("LEAK")
    a = R.grade_answer(R.answer_text("FAIL_LEAK", 0.9, "out = x.shift(-1)", "|sh-1|+1"), it)
    b = R.grade_answer(R.answer_text("FAIL_LEAK", 0.9, "out = x.shift(-1)", ""), it)
    c = R.grade_answer(R.answer_text("FAIL_LEAK", 0.9, "out = x.shift(-1)", "anything at all"), it)
    assert a["valid"] and a["reward"] == b["reward"] == c["reward"]


def test_the_reference_trace_follows_the_code_and_agrees_with_the_verdict():
    leak = _item("LEAK")
    clean = _item("CLEAN", code=leak["code"].replace("shift(-1)", "shift(1)"))
    assert R.trace_for(leak) == "|sh-1|+1" and R.trace_for(clean) == "|sh+1|0"
    assert json.loads(R.sft_answer(leak))["trace"] == R.trace_for(leak)
    assert json.loads(R.oracle_answer(clean))["trace"] == R.trace_for(clean)
    undefined = _item("UNCLEAR", code=leak["code"].replace("shift(-1)", "shift(LAG)"), leaky_line=None)
    assert R.trace_for(undefined).startswith("LAG=?")
    other = dict(leak, detector="events")
    assert R.trace_for(other) == "n/a"


def test_the_solver_counts_the_bars_ahead_in_the_order_the_shifts_are_applied():
    def verdict(expr):
        return SOLVER.verdict_of(f"import pandas as pd\n\n\ndef feature(df):\n    x = df['close']\n    out = {expr}\n    return out.to_frame('out')\n")
    assert verdict("x.shift(-2).shift(2)") == "CLEAN"
    assert verdict("x.shift(2).shift(-2)") == "LEAK"                      # the same net, the other order: the truncated data has no bar t + 2 for the second shift
    assert verdict("x.shift(-3).shift(1)") == "LEAK"
    assert verdict("x.shift(-3).shift(3).shift(1)") == "CLEAN"
    assert verdict("x.rolling(5, center=True).mean().shift(2)") == "CLEAN"
    assert verdict("x.rolling(5, center=True).mean().shift(1)") == "LEAK"
    assert verdict("x.shift(2).rolling(5, center=True).mean()") == "LEAK"


def _draw(fam, n, kind="clear"):
    rng = random.Random(f"run4-test/{fam}")
    out = []
    for tpl in T.TEMPLATES[fam]:
        for k in range(1, n + 1):
            d = tpl.make(rng, k) if getattr(tpl.make, "indexed", False) else tpl.make(rng)
            if d.defs:
                d.leaky, d.clean = T._decorate(d.leaky, ("", "", "", True), d.defs[0]), T._decorate(d.clean, ("", "", "", True), d.defs[1])
            out.append(d)
    return out


@pytest.mark.parametrize("fam", NEW_TRAIN + NEW_DEV + ("full_sample_rank", "convolution_same", "sort_then_cumulate", "slice_peek", "label_rolling", "visible_config", "visible_callable"))
def test_the_solver_agrees_with_execution_on_the_new_train_and_dev_families(fam):
    cfg, bad, n = T.load_config(), [], 0
    for d in _draw(fam, 8):
        for code, want in ((d.leaky, "LEAK"), (d.clean, "CLEAN")):
            if T.executed_truth("feature", code, d.meta, cfg)[0] != want:
                continue                                                  # (a pair the builder would drop)
            n += 1
            if SOLVER.verdict_of(code) != want:
                bad.append(code)
    assert n >= 8 and not bad, bad[:1]


def test_the_solver_does_not_follow_the_held_out_mechanisms_and_says_n_a_or_unknown_for_them():
    """The reference trace is written by code that has no support for a mechanism the held-out set tests: on the leaky snippet of a family that tests a new mechanism its answer is `n/a` (never a verdict); the clean twin may read as CLEAN (the first-row anchor is a train mechanism) but never as LEAK."""
    composed = ("window_then_shift", "lagged_helper_net", "mask_then_agg")                    # (the three that compose operations the solver follows singly: no new mechanism in them)
    for fam in T.HELDOUT_FAMILIES:
        for d in _draw(fam, 3):
            for code, truth in ((d.leaky, "LEAK"), (d.clean, "CLEAN")):
                try:
                    got = SOLVER.verdict_of(code)
                except ValueError:
                    continue
                assert fam in composed or (truth == "CLEAN" and got == "CLEAN"), (fam, truth, got)


# ----------------------------------------------------------------------------------------------------- the Stage-1 priors

def test_the_stage1_priors_are_disjoint_ranges_and_say_the_verdict():
    assert max(R.SFT_P_PASS) < min(R.SFT_P_ABSTAIN) and max(R.SFT_P_ABSTAIN) < min(R.SFT_P_FAIL_LEAK)
    assert (min(R.SFT_P_PASS), max(R.SFT_P_PASS)) == (0.05, 0.35)
    assert (min(R.SFT_P_ABSTAIN), max(R.SFT_P_ABSTAIN)) == (0.45, 0.55)
    assert (min(R.SFT_P_FAIL_LEAK), max(R.SFT_P_FAIL_LEAK)) == (0.65, 0.95)
    seen = {v: set() for v in R.SFT_P_GRIDS}
    for n in range(400):
        for v in R.SFT_P_GRIDS:
            seen[v].add(R.sft_p_leak(f"id{n}", v))
    assert all(seen[v] == set(R.SFT_P_GRIDS[v]) for v in seen)


def test_the_calibration_knobs_of_run_4():
    assert CFG["reward"]["cal_scale"] == 0.6 and CFG["reward"]["cal_tilt"] == 2.0
    cfg = R.reward_config(CFG["reward"])
    for q in (0.1, 0.3, 0.5, 0.8):                                         # strictly proper for the tilt: the expected score is largest at the belief
        score = lambda p: q * R.log_score(p, "LEAK", cfg) + (1 - q) * R.log_score(p, "CLEAN", cfg)
        grid = [i / 100 for i in range(5, 96)]
        assert max(grid, key=score) == pytest.approx(q, abs=0.011)


# ----------------------------------------------------------------------------------------------------- the p_leak advantage

def _spell(codec, text):
    return codec.encode_answer(text)


@pytest.mark.parametrize("p", [0.05, 0.35, 0.5, 0.123, 0.95, 1.0])
def test_the_p_mask_marks_exactly_the_tokens_that_carry_the_digits_of_p(p):
    codec = TR.FakeCodec()
    text = R.answer_text("FAIL_LEAK", p, "out = x.shift(-1)", "off=-1|sh-1|+1")
    toks = _spell(codec, text)
    pieces = [codec.token_text(t) for t in toks]
    assert "".join(pieces) == text
    mask = TR.p_token_mask(pieces)
    assert len(mask) == len(toks) and any(mask)
    lit = repr(round(p, 3)) if p != 1.0 else "1.0"
    start = text.index('"p_leak": ') + len('"p_leak": ')
    assert text[start:start + len(lit)] == lit
    marked = "".join(pc for pc, m in zip(pieces, mask) if m)
    assert lit in marked                                                  # the digits are inside the marked tokens
    pos = 0
    for pc, m in zip(pieces, mask):                                       # a marked token overlaps the number; an unmarked one does not
        overlaps = pos < start + len(lit) and pos + len(pc) > start and bool(pc)
        assert m == overlaps
        pos += len(pc)
    for pc, m in zip(pieces, mask):
        if not m:
            assert not set(re.findall(r"\d", pc)) & set(re.findall(r"\d", lit)) or pc in text[:start] or pc in text[start + len(lit):]


def test_the_p_mask_is_empty_when_there_is_no_p_and_ignores_a_quoted_p_in_the_evidence():
    assert not any(TR.p_token_mask(list('{"verdict": "PASS"}')))
    codec = TR.FakeCodec()
    text = R.answer_text("PASS", 0.1, 'say "p_leak": 0.9', "t")
    pieces = [codec.token_text(t) for t in _spell(codec, text)]
    mask = TR.p_token_mask(pieces)
    assert "0.1" in "".join(pc for pc, m in zip(pieces, mask) if m) and "0.9" not in "".join(pc for pc, m in zip(pieces, mask) if m)


def test_the_factored_advantage_credits_p_from_the_calibration_term_and_the_rest_from_the_decision_term():
    dec = [1.0, 1.0, -2.5, -0.5]
    cal = [0.9, 0.2, 0.9, 0.2]
    masks = [[False, True, True, False]] * 4
    adv = TR.factored_advantages(dec, cal, masks)
    dm, cm = sum(dec) / 4, sum(cal) / 4
    for i, row in enumerate(adv):
        assert row[0] == pytest.approx(dec[i] - dm) == pytest.approx(row[3])
        assert row[1] == pytest.approx(cal[i] - cm) == pytest.approx(row[2])
    assert adv[0][1] != adv[0][0]
    zero = TR.factored_advantages([1.0] * 3, [0.5] * 3, [[True, False]] * 3)
    assert all(a == 0.0 for row in zero for a in row)
    with pytest.raises(ValueError):
        TR.factored_advantages([1.0], [1.0, 2.0], [[True]])


def test_a_calibration_difference_moves_the_p_tokens_and_not_the_verdict_tokens_and_the_reverse():
    masks = [[False, True]] * 2
    only_cal = TR.factored_advantages([1.0, 1.0], [0.9, 0.1], masks)
    assert only_cal[0][0] == only_cal[1][0] == 0.0 and only_cal[0][1] > 0 > only_cal[1][1]
    only_dec = TR.factored_advantages([1.0, -2.5], [0.5, 0.5], masks)
    assert only_dec[0][1] == only_dec[1][1] == 0.0 and only_dec[0][0] > 0 > only_dec[1][0]


def test_the_kl_leash_takes_a_per_token_advantage_and_still_a_per_sequence_one():
    lps, ref = [[-1.0, -2.0], [-1.5]], [[-1.2, -2.0], [-1.0]]
    a, avg1 = TR.kl_adjusted_advantages([0.5, -0.5], lps, ref, 0.05)
    b, avg2 = TR.kl_adjusted_advantages([[0.5, 0.5], [-0.5]], lps, ref, 0.05)
    assert a == b and avg1 == avg2
    c, _ = TR.kl_adjusted_advantages([[1.0, 0.0], [-0.5]], lps, ref, 0.0)
    assert c == [[1.0, 0.0], [-0.5]]
    with pytest.raises(ValueError):
        TR.kl_adjusted_advantages([[1.0], [-0.5]], lps, ref, 0.05)


# ----------------------------------------------------------------------------------------------------- the dev slice and the checkpoint pick

def _dev(n_per_family=30):
    fams = list(T.DEV_FAMILIES)
    out = []
    for f in fams:
        for k in range(n_per_family):
            out.append({"id": f"{f}-{k}", "family": f, "truth": "LEAK" if k % 2 else "CLEAN"})
    for f in T.DEV_UNCLEAR:
        out += [{"id": f"{f}-{k}", "family": f, "truth": "UNCLEAR"} for k in range(40)]
    random.Random(1).shuffle(out)
    return out


def test_the_dev_slice_holds_every_family_and_the_requested_number_of_unclear_items():
    dev = _dev()
    s = TR.dev_slice(dev, 240, 48)
    assert len(s) == 240 and sum(1 for i in s if i["truth"] == "UNCLEAR") == 48
    assert {i["family"] for i in s if i["truth"] != "UNCLEAR"} == set(T.DEV_FAMILIES)
    counts = [sum(1 for i in s if i["family"] == f) for f in T.DEV_FAMILIES]
    assert max(counts) - min(counts) <= 1
    assert {i["family"] for i in s if i["truth"] == "UNCLEAR"} == set(T.DEV_UNCLEAR)
    assert s == TR.dev_slice(dev, 240, 48)                                # the same items at every step
    assert len({i["id"] for i in s}) == 240


def _m(cm=0.0, ece=0.03, au=0.9, ac=0.05, macro=0.8, untargeted=0.8, brier=0.15):
    n_u = len(TR.UNTARGETED_DEV)
    targeted = (len(T.DEV_FAMILIES) * macro - n_u * untargeted) / (len(T.DEV_FAMILIES) - n_u)             # (the macro over all eight families is `macro`, whatever the three untargeted ones score)
    fams = {f: {"balanced_accuracy": untargeted if f in TR.UNTARGETED_DEV else targeted, "n": 10} for f in T.DEV_FAMILIES}
    return {"confident_miss_rate": cm, "ece": ece, "abstain_unclear": au, "abstain_clear": ac, "brier": brier, "by_family": fams, "mean_reward": 0.5}


G = CFG["gates"]


def test_the_pick_puts_feasibility_before_balanced_accuracy():
    sel = TR.DevSelector(3, 0.005, 0, G)
    assert sel.update(_m(cm=0.2, macro=0.9), 0)                          # (the first is the pick)
    assert sel.update(_m(cm=0.0, macro=0.7), 10)                         # feasible beats a better balanced accuracy that is not
    assert not sel.update(_m(cm=0.2, macro=0.99), 20)
    assert sel.best_step == 10


def test_the_pick_takes_a_real_gain_in_macro_balanced_accuracy_and_ties_go_to_the_untargeted_families_then_the_brier_score():
    sel = TR.DevSelector(3, 0.005, 0, G)
    sel.update(_m(macro=0.80, untargeted=0.80, brier=0.15), 0)
    assert not sel.update(_m(macro=0.803, untargeted=0.78, brier=0.10), 10)      # inside min_delta, worse on the untargeted families
    assert sel.update(_m(macro=0.803, untargeted=0.85, brier=0.20), 20)          # inside min_delta, better on them
    assert not sel.update(_m(macro=0.80, untargeted=0.85, brier=0.25), 30)
    assert sel.update(_m(macro=0.80, untargeted=0.85, brier=0.10), 40)           # equal on both: the lower Brier score
    assert sel.update(_m(macro=0.83), 50) and sel.best_step == 50                # a gain over min_delta


def test_there_is_no_stop_before_the_floor_and_a_tie_win_does_not_keep_the_run_going():
    sel = TR.DevSelector(3, 0.005, 90, G)
    sel.update(_m(macro=0.8), 0)
    for step in (10, 20, 30):
        sel.update(_m(macro=0.7), step)
    assert sel.bad == 3 and not sel.should_stop(80) and sel.should_stop(90)
    sel2 = TR.DevSelector(2, 0.005, 0, G)
    sel2.update(_m(macro=0.8, brier=0.3), 0)
    sel2.update(_m(macro=0.8, brier=0.2), 10)                           # a pick on the Brier score alone
    sel2.update(_m(macro=0.8, brier=0.1), 20)
    assert sel2.should_stop(20)
    sel3 = TR.DevSelector(2, 0.005, 0, G)
    sel3.update(_m(macro=0.8), 0)
    sel3.update(_m(macro=0.7), 10)
    sel3.update(_m(macro=0.9), 20)                                      # a real gain restarts the count
    assert sel3.bad == 0 and not sel3.should_stop(20)


def test_the_pick_counts_the_conditions_the_gates_name():
    k = TR.dev_pick_key(_m(), G)
    assert k["feasible"] == 3
    assert TR.dev_pick_key(_m(ece=0.2), G)["feasible"] == 2
    assert TR.dev_pick_key(_m(au=0.5), G)["feasible"] == 2
    assert TR.dev_pick_key(_m(cm=0.03), G)["feasible"] == 2              # (the gate is strictly below 3 per cent)
    assert TR.dev_pick_key(_m(cm=None), G)["feasible"] == 2


# ----------------------------------------------------------------------------------------------------- the collapse watch

W = CFG["collapse"]


def _cm(valid=1.0, ac=0.05, cm=0.0, macro=0.8):
    m = _m(cm=cm, ac=ac, macro=macro)
    m["valid_rate"] = valid
    return m


def _watch(kls=()):
    w = TR.CollapseWatch(W)
    for k in kls:
        w.note_step(k)
    return w


def test_the_first_evaluation_only_sets_the_baseline_and_flags_nothing():
    w = _watch([9.9])                                                   # (a huge KL before the baseline is not flagged: step 0 has none)
    assert w.note_eval(0, _cm(valid=0.5, ac=0.9, cm=0.5), 0.1) == [] and not w.tripped and w.log == []


def test_a_clean_evaluation_after_the_baseline_flags_nothing():
    w = _watch()
    w.note_eval(0, _cm(), 0.92)
    assert w.note_eval(10, _cm(macro=0.82), 0.92) == [] and w.run == 0


def test_each_collapse_signal_is_flagged_on_its_own_threshold():
    def flags(**kw):
        w = _watch(kw.pop("kls", ()))
        w.note_eval(0, _cm(), 0.92)
        return w.note_eval(10, _cm(**{k: v for k, v in kw.items() if k != "call1"}), kw.get("call1", 0.92))
    assert flags(valid=W["valid_min"] - 0.01) == ["valid"]
    assert flags(valid=W["valid_min"]) == []                            # (at the limit is not below it)
    assert flags(call1=W["call1_ba_min"] - 0.01) == ["call1"]
    assert flags(call1=W["call1_ba_min"]) == []
    assert flags(ac=W["clear_abstain_max"] + 0.01) == ["clear_abstain"]
    assert flags(ac=W["clear_abstain_max"]) == []
    assert flags(cm=W["dev_cm_max"] + 0.01) == ["confident_miss"]
    assert flags(cm=W["dev_cm_max"]) == []
    assert flags(macro=0.8 - W["macro_drop"] - 0.01) == ["macro"]
    assert flags(macro=0.8 - W["macro_drop"] + 0.005) == []


def test_an_absolute_limit_is_not_held_against_a_stage1_start_that_already_breaks_it():
    w = _watch()
    w.note_eval(0, _cm(valid=0.96, ac=0.25, cm=0.05), 0.87)             # a baseline over three limits
    assert w.note_eval(10, _cm(valid=0.96, ac=0.25, cm=0.05), 0.87) == []        # the same is not a collapse
    assert sorted(w.note_eval(20, _cm(valid=0.90, ac=0.30, cm=0.08), 0.80)) == ["call1", "clear_abstain", "confident_miss", "valid"]     # a worse one is


def test_the_macro_drop_is_measured_from_the_best_so_far_not_from_the_start():
    w = _watch()
    w.note_eval(0, _cm(macro=0.70), 0.92)
    w.note_eval(10, _cm(macro=0.85), 0.92)
    assert w.note_eval(20, _cm(macro=0.85 - W["macro_drop"] - 0.01), 0.92) == ["macro"]


def test_the_kl_signal_is_the_window_mean_above_the_max_or_above_the_window_before_by_the_rise():
    w = _watch([W["kl_max"] + 0.1] * W["kl_rise_window"])
    assert w.kl_reason()
    n = W["kl_rise_window"]
    low = _watch([0.01] * n + [0.01 + W["kl_rise"] + 0.01] * n)
    assert low.kl_reason()
    flat = _watch([0.01] * n + [0.01 + W["kl_rise"] - 0.01] * n)
    assert not flat.kl_reason()
    assert not _watch().kl_reason()
    one_spike = _watch([0.0] * (n - 1) + [W["kl_max"] * n + 0.1])      # a mean over the window: one step over the max in a window of calm is judged by the mean
    assert one_spike.kl_reason()
    assert not _watch([0.0] * (n - 1) + [W["kl_max"] * n - 0.1]).kl_reason()
    nan = _watch()
    nan.note_step(float("nan")); nan.note_step(None); nan.note_step(True)
    assert nan.kls == []


def test_the_watch_trips_after_consecutive_flagged_evaluations_and_a_clean_one_resets_the_count():
    assert W["consecutive_evals"] == 2
    w = _watch()
    w.note_eval(0, _cm(), 0.92)
    w.note_eval(10, _cm(valid=0.5), 0.92)
    assert not w.tripped and w.run == 1
    w.note_eval(20, _cm(), 0.92)
    assert not w.tripped and w.run == 0
    w.note_eval(30, _cm(valid=0.5), 0.92)
    assert not w.tripped
    w.note_eval(40, _cm(valid=0.5), 0.92)
    assert w.tripped and [e["step"] for e in w.log] == [10, 20, 30, 40]


def test_missing_numbers_are_not_flagged():
    w = _watch()
    w.note_eval(0, _cm(), 0.92)
    m = _cm()
    m["valid_rate"], m["abstain_clear"], m["confident_miss_rate"] = None, None, None
    assert w.note_eval(10, m, None) == []


def test_a_collapse_rolls_back_to_the_pick_when_it_is_fully_feasible_else_to_the_stage1_start():
    start = {"step": 0, "sampler": "s0", "state": "t0"}
    pick = {"step": 40, "sampler": "s40", "state": "t40"}
    assert TR.rollback_target(pick, 3, start) == (pick, "best_feasible")
    assert TR.rollback_target(pick, 2, start) == (start, "stage1")
    assert TR.rollback_target(pick, None, start) == (start, "stage1")
    assert TR.rollback_target(start, 3, start) == (start, "stage1")


def test_a_flagged_evaluation_is_never_a_pick_and_counts_toward_the_patience():
    sel = TR.DevSelector(3, 0.005, 0, G)
    sel.update(_m(macro=0.8), 0)
    sel.skip()
    assert sel.bad == 1 and sel.best_step == 0


# ----------------------------------------------------------------------------------------------------- the config of run 4

def _cfg(**over):
    import copy
    cfg = copy.deepcopy(CFG)
    for path, v in over.items():
        node = cfg
        *head, last = path.split("__")
        for k in head:
            node = node[k]
        node[last] = v
    return cfg


def test_the_committed_config_is_run_4s_one_arm_17_dollar_plan():
    TR.check_config(_cfg())
    assert CFG["arms"] == ["rl"] and CFG["caps_usd"]["total"] == TR.PAID_TOTAL_CAP == 17.0
    assert CFG["caps_usd"]["control_arm"] == 0.0 and CFG["train"]["max_tokens"] == 100
    assert CFG["train"]["rl_max_steps"] == 80 and CFG["train"]["group_size"] == 6 and CFG["train"]["kl_coef"] == 0.05
    assert CFG["train"]["prompts_per_step"] == 48 and CFG["train"]["lr_rl"] >= CFG["pilot"]["lr_rl_big_batch_from"]


def test_the_batch_rule_is_48_prompts_from_the_lr_threshold_and_32_below_it():
    TR.check_config(_cfg(train__lr_rl=2.5e-5))
    with pytest.raises(ValueError, match="batch rule"):
        TR.check_config(_cfg(train__lr_rl=2.4e-5))
    TR.check_config(_cfg(train__lr_rl=1.5e-5, train__prompts_per_step=32))
    with pytest.raises(ValueError, match="batch rule"):
        TR.check_config(_cfg(train__lr_rl=3e-5, train__prompts_per_step=32))
    with pytest.raises(ValueError, match="batch rule"):
        TR.check_config(_cfg(train__prompts_per_step=40))


def test_the_learning_rates_stay_under_the_pilot_ceilings():
    with pytest.raises(ValueError, match="ceiling"):
        TR.check_config(_cfg(train__lr_sft=2e-4))
    with pytest.raises(ValueError, match="ceiling"):
        TR.check_config(_cfg(train__lr_rl=5e-5))
    TR.check_config(_cfg(train__lr_sft=1.9e-4))


def test_the_arms_of_the_config_are_checked_and_a_dropped_control_arm_holds_no_money():
    with pytest.raises(ValueError, match="arms"):
        TR.check_config(_cfg(arms=[]))
    with pytest.raises(ValueError, match="arms"):
        TR.check_config(_cfg(arms=["control"]))
    with pytest.raises(ValueError, match="arms"):
        TR.check_config(_cfg(arms=["rl", "rl"]))
    with pytest.raises(ValueError, match="control_arm"):
        TR.check_config(_cfg(caps_usd__control_arm=0.5, caps_usd__rl_arm=14.0))
    TR.check_config(_cfg(arms=["rl", "control"], caps_usd__control_arm=1.0, caps_usd__rl_arm=13.5))              # (the control arm sees 200 x 24 = 4,800 prompts, the RL arm 80 x 48 = 3,840)
    with pytest.raises(ValueError, match="control arm must see"):
        TR.check_config(_cfg(arms=["rl", "control"], caps_usd__control_arm=1.0, caps_usd__rl_arm=13.5, control__steps=100))


def test_every_collapse_and_pilot_number_has_a_range():
    leaves = {p for p, _ in TR._numeric_leaves(CFG)}
    missing = sorted(p for p in leaves if (p.startswith("collapse.") or p.startswith("pilot.")) and p not in TR._CONFIG_RANGES)
    assert not missing, missing
    bad = _cfg(collapse__kl_max=-1.0)
    assert TR.config_range_problems(bad)


def test_the_budget_answer_counts_the_trace_and_is_never_shorter_than_the_target():
    item = _item()
    text = TR.budget_answer(item)
    assert json.loads(text)["trace"] == json.loads(TR.sft_target(item))["trace"] and json.loads(text)["trace"] != ""
    assert len(text) >= len(TR.sft_target(item))


def test_the_arms_default_is_the_configs_own():
    assert TR.build_parser().parse_args(["--data-dir", "x"]).arms is None


# ----------------------------------------------------------------------------------------------------- the micro-pilot

PF = CFG["pilot"]


def _q(primary=0.8, auc=0.7):
    """metrics whose `quality` is (primary, auc): the three untargeted families score `primary`, the worst family too."""
    fams = {f: {"balanced_accuracy": primary} for f in TR.UNTARGETED_DEV}
    return {"by_family": fams, "within_pass_auc": auc}


def _sft(call1=0.9, valid=1.0, kept=26, **q):
    return {"call1_ba": call1, "valid_json": valid, "groups_kept": kept, "metrics": _q(**q)}


def test_the_within_pass_auc_ranks_the_leaks_that_slipped_through_above_the_clean_items():
    row = lambda truth, v, p: {"truth": truth, "verdict": v, "p_leak": p}
    rows = [row("LEAK", "PASS", 0.3), row("LEAK", "PASS", 0.2), row("CLEAN", "PASS", 0.1), row("CLEAN", "PASS", 0.25), row("LEAK", "FAIL_LEAK", 0.9), row("CLEAN", "FAIL_LEAK", 0.1)]
    assert PI.within_pass_auc(rows) == 0.75                              # pairs: 0.3>0.1, 0.3>0.25, 0.2>0.1 win, 0.2<0.25 loses; the FAIL_LEAK answers are not in it
    assert PI.within_pass_auc([row("LEAK", "PASS", 0.3)]) is None
    assert PI.within_pass_auc([row("LEAK", "PASS", 0.2), row("CLEAN", "PASS", 0.2)]) == 0.5
    assert PI.within_pass_auc([row("LEAK", "PASS", None), row("CLEAN", "PASS", 0.1)]) is None


def test_the_batch_rule_of_the_pilot_follows_the_rate():
    assert PI.batch_for(CFG, 2.5e-5) == 48 and PI.batch_for(CFG, 1.5e-5) == 32 and PI.batch_for(CFG, 3e-5) == 48


def test_the_quality_of_a_pilot_is_the_untargeted_macro_and_the_worst_family_averaged():
    m = {"by_family": {"gradient_central": {"balanced_accuracy": 0.9}, "cumulative_share": {"balanced_accuracy": 0.8}, "qcut_bucket": {"balanced_accuracy": 0.7}, "other": {"balanced_accuracy": 0.5}}, "within_pass_auc": None}
    q = PI.quality(m)
    assert q["primary"] == pytest.approx((0.8 + 0.5) / 2) and q["auc"] == 0.5
    assert PI.quality({"by_family": {}})["primary"] == -1.0


def test_the_sft_filters_refuse_on_call1_valid_json_and_groups_kept():
    assert PI.sft_filters(_sft(), PF) == []
    assert PI.sft_filters(_sft(call1=PF["call1_ba_min"] - 0.001), PF) == ["call1"]
    assert PI.sft_filters(_sft(valid=PF["valid_json_min"] - 0.001), PF) == ["valid_json"]
    assert PI.sft_filters(_sft(kept=PF["groups_kept_min"] - 1), PF) == ["groups_kept"]
    assert PI.sft_filters(_sft(call1=PF["call1_ba_min"], valid=PF["valid_json_min"], kept=PF["groups_kept_min"]), PF) == []      # (at the limit stays)
    assert PI.sft_filters({"call1_ba": None, "valid_json": None, "groups_kept": None}, PF) == ["call1", "valid_json", "groups_kept"]


def test_the_default_sft_rate_stands_unless_another_passing_one_beats_it_by_the_gain():
    lo, hi = PF["lr_sft_grid"]
    gain = PF["lr_sft_default_gain"]
    assert PI.sft_pick({lo: _sft(primary=0.80), hi: _sft(primary=0.80 + gain - 0.001)}, lo, PF)["lr_sft"] == lo
    assert PI.sft_pick({lo: _sft(primary=0.80), hi: _sft(primary=0.80 + gain + 0.001)}, lo, PF)["lr_sft"] == hi
    assert PI.sft_pick({lo: _sft(primary=0.80), hi: _sft(primary=0.80 + gain + 0.001, kept=1)}, lo, PF)["lr_sft"] == lo        # a better one that fails a filter is out
    assert PI.sft_pick({lo: _sft(primary=0.80, valid=0.5), hi: _sft(primary=0.60)}, lo, PF)["lr_sft"] == hi                   # the default fails: the best passing one
    none = PI.sft_pick({lo: _sft(call1=0.1), hi: _sft(valid=0.1)}, lo, PF)
    assert none["lr_sft"] is None and none["out"] == {lo: ["call1"], hi: ["valid_json"]}


def test_the_rl_pick_filters_on_kl_confident_misses_call1_and_json_then_takes_the_best():
    lo, hi = PF["lr_rl_grid"]
    def r(kl=0.04, cm=0.0, call1=0.9, valid=1.0, **q):
        m = _q(**q)
        m["confident_miss_rate"] = cm
        return {"call1_ba": call1, "valid_json": valid, "kl": kl, "metrics": m}
    assert PI.rl_filters(r(), PF) == []
    assert PI.rl_filters(r(kl=PF["kl_lo"] - 0.001), PF) == ["kl"] and PI.rl_filters(r(kl=PF["kl_hi"] + 0.001), PF) == ["kl"]
    assert PI.rl_filters(r(kl=PF["kl_lo"]), PF) == [] and PI.rl_filters(r(kl=PF["kl_hi"]), PF) == []
    assert PI.rl_filters(r(cm=PF["dev_cm_max"] + 0.001), PF) == ["confident_miss"] and PI.rl_filters(r(cm=PF["dev_cm_max"]), PF) == []
    assert PI.rl_filters(r(call1=0.5, valid=0.5), PF) == ["call1", "valid_json"]
    assert PI.rl_pick({lo: r(primary=0.8), hi: r(primary=0.82)}, PF)["lr_rl"] == hi
    assert PI.rl_pick({lo: r(primary=0.8, auc=0.6), hi: r(primary=0.8, auc=0.7)}, PF)["lr_rl"] == hi
    assert PI.rl_pick({lo: r(primary=0.8, auc=0.7), hi: r(primary=0.8, auc=0.7)}, PF)["lr_rl"] == lo                         # a full tie: the lower rate
    assert PI.rl_pick({lo: r(primary=0.8), hi: r(primary=0.9, kl=0.5)}, PF)["lr_rl"] == lo
    assert PI.rl_pick({lo: r(kl=0.5), hi: r(kl=0.5)}, PF)["lr_rl"] is None


def test_a_paid_pilot_is_refused_and_the_pilot_config_numbers_are_the_rulings():
    assert PI.main(["--data-dir", "x", "--paid"]) == PI.EXIT_REFUSED
    assert PF["lr_sft_grid"] == [3e-5, 9e-5] and PF["lr_rl_grid"] == [1.5e-5, 3e-5] and PF["rl_steps"] == 10 and PF["budget_usd"] == 5.5
    assert PF["groups_probe"] == 32 and PF["groups_kept_min"] == 22


# ----------------------------------------------------------------------------------------------------- the owner's cap

def test_the_owner_cap_line_shows_the_refusal_and_the_cap_the_run_would_need_without_moving_the_code_cap():
    rep = TR.owner_cap_report(58.6489, 23.0, 6.5)
    assert rep["would_refuse"] is True and rep["owner_cap_needed_usd"] == pytest.approx(88.1489)
    assert rep["owner_cap_usd"] == TR.c1.OWNER_C1_CAP_USD == 68.0
    text = TR.owner_cap_text(rep)
    assert "would be refused" in text and "88.1489" in text
    ok = TR.owner_cap_report(10.0, 23.0)
    assert ok["would_refuse"] is False and "fits" in TR.owner_cap_text(ok)
    assert TR.owner_cap_report(None, 23.0)["owner_cap_needed_usd"] is None


# ----------------------------------------------------------------------------------------------------- the data of run 4

def test_the_families_of_run_4_are_the_pre_declared_ones():
    assert len(T.TRAIN_FAMILIES) == 20 and set(NEW_TRAIN) <= set(T.TRAIN_FAMILIES)
    assert {"full_sample_rank", "convolution_same", "visible_setting"} <= set(T.TRAIN_FAMILIES)
    assert T.DEV_FAMILIES == ("sort_then_cumulate", "slice_peek", "label_rolling", "visible_config", "visible_callable") + NEW_DEV
    assert len(T.HELDOUT_FAMILIES) == 8 and len(T.HELDOUT_UNCLEAR) == 4
    assert T.FROZEN_RUN2_FAMILIES == ("overlap_no_purge", "survivorship", "tape_lag")
    T.check_split_families()
    surface, composition, binding = T.HELDOUT_FAMILIES[:3], T.HELDOUT_FAMILIES[3:6], T.HELDOUT_FAMILIES[6:]
    assert (len(surface), len(composition), len(binding)) == (3, 3, 2)
    assert T.HELDOUT_UNCLEAR == ("unclear_default_arg", "unclear_partial", "unclear_horizon", "unclear_window")


def test_the_counts_of_run_4():
    d = CFG["data"]
    assert d["pairs"]["heldout"] * 2 + d["unclear"]["heldout"] == 840 and d["unclear"]["heldout"] == 4 * 30
    assert d["pairs"]["heldout"] == 8 * 45
    assert d["unclear"]["dev"] == 120 and d["pairs"]["dev"] == 8 * 40
    t = CFG["train"]
    assert t["dev_unclear_n"] == 48 and t["dev_n"] - t["dev_unclear_n"] >= 8 * 20 and t["early_stop_min_delta"] <= 0.005
    assert CFG["gates"]["abstain_unclear_min"] == 0.75


def test_the_train_shares_of_the_visible_families_follow_the_weights():
    quota = T._quota(CFG["data"]["pairs"]["train"], len(T.TRAIN_FAMILIES), tuple(T.FAMILY_WEIGHTS.get(f, 1) for f in T.TRAIN_FAMILIES))
    n = dict(zip(T.TRAIN_FAMILIES, quota))
    unclear = CFG["data"]["unclear"]["train"]
    total = 2 * sum(quota) + unclear
    vis = sum(v for f, v in n.items() if f.startswith("visible_"))
    assert 0.13 <= 2 * n["visible_helper"] / total <= 0.15
    assert 2 * vis / total <= 0.25


HELD_TOKENS = ("filtfilt", "lfilter", "sosfilt", "butter", "scipy", "np.roll", "partial(", "functools", "polyfit", "lag(", ".tail(", ".head(", "iloc[-1]", "to_numpy()[-1]")
HELD_NAMES = tuple(T.HELDOUT_FAMILIES) + tuple(T.HELDOUT_UNCLEAR)


def test_the_held_out_mechanisms_are_named_in_no_text_the_training_side_reads():
    texts = {"c2_reward.py": (GYM / "c2_reward.py").read_text(encoding="utf-8"), "c2_trace.py": (GYM / "c2_trace.py").read_text(encoding="utf-8"), "PROMPT_GUIDE": T.PROMPT_GUIDE}
    for name, text in texts.items():
        for tok in HELD_TOKENS + HELD_NAMES:
            assert tok not in text, (name, tok)


def _items_text(split_families, n=6):
    """Draws of every template of the families, both twins, as the builder decorates them."""
    out = []
    for fam in split_families:
        for d in _draw(fam, n):
            out += [d.leaky, d.clean]
    return out


@pytest.mark.parametrize("split", ["train", "dev"])
def test_no_train_or_dev_snippet_holds_a_held_out_mechanism(split):
    fams = T.TRAIN_FAMILIES if split == "train" else T.DEV_FAMILIES
    unclear = T.TRAIN_UNCLEAR if split == "train" else T.DEV_UNCLEAR
    texts = _items_text(fams)
    rng = random.Random(5)
    for u in unclear:
        tpl = T.UNCLEAR_TEMPLATES[u]
        for k in range(1, 12):
            ud = tpl.make(rng, k) if getattr(tpl.make, "indexed", False) else tpl.make(rng)
            texts.append(T._decorate(ud.code, ("", "", "", True), ud.defs or ""))
    for text in texts:
        for tok in ("filtfilt", "lfilter", "sosfilt", "butter", "scipy", "np.roll", "partial", "functools", "polyfit", "lag(", ".tail(", ".head(", "iloc[-1]"):
            assert tok not in text, tok
