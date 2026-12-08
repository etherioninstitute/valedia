"""Run 4 of C2: the causal trace, the factored p_leak advantage, the checkpoint pick, the disjoint Stage-1 priors, the purge of the held-out mechanisms, the owner-cap line. No network, no credentials, no cost."""
from __future__ import annotations

import importlib.util
import json
import math
import random
import re
import sys
import types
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
    assert R.SFT_P_ABSTAIN == (0.45, 0.48, 0.50, 0.52, 0.55) and len(R.SFT_P_PASS) == 7 and len(R.SFT_P_FAIL_LEAK) == 7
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
    for trace in ("off=-1|sh-1|+1", "off=-1|sh-1|+1x"):                    # (the number starts on a token boundary for one of them, whatever the pseudo-token width)
        _p_mask_case(codec, p, trace)


def _p_mask_case(codec, p, trace):
    text = R.answer_text("FAIL_LEAK", p, "out = x.shift(-1)", trace)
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
    escaped = '{"evidence": "a \\"p_leak": 0.9", "verdict": "PASS"}'                # (a quote of the key with its opening quote escaped)
    assert R.p_char_span(escaped) is None and not any(TR.p_token_mask(list(escaped)))
    assert R.p_char_span('"p_leak": 0.9') == (10, 13)                                    # (a match at the very start of the text is the key)
    pieces = ['{"trace": "", "evidence": "", "p_leak": ', "0.", "", "5", ', "verdict": "PASS"}']
    mask = TR.p_token_mask(pieces)
    assert mask == [False, True, False, True, False]                       # (an empty token carries nothing, inside the number or not)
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


def _cm(valid=1.0, ac=0.05, cm=0.0, macro=0.8, untargeted=0.8):
    m = _m(cm=cm, ac=ac, macro=macro, untargeted=untargeted)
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
    assert flags(call1=0.87) == ["call1"] and 0.87 < W["call1_ba_min"] and 0.87 > W["call1_ba_single_min"]
    assert flags(call1=W["call1_ba_min"]) == []
    assert flags(call1=0.86) == ["call1_hard", "call1"]                 # (under the single-evaluation limit: both flags)
    assert flags(call1=W["call1_ba_single_min"]) == ["call1"]           # (at the single-evaluation limit is not below it)
    assert flags(ac=W["clear_abstain_max"] + 0.01) == ["clear_abstain"]
    assert flags(ac=W["clear_abstain_max"]) == []
    assert flags(cm=W["dev_cm_max"] + 0.01) == ["confident_miss"]
    assert flags(cm=W["dev_cm_max"]) == []
    assert flags(macro=0.8 - W["macro_drop"] - 0.01) == ["macro"]
    assert flags(macro=0.8 - W["macro_drop"] + 0.005) == []


def test_the_macro_drop_is_measured_from_the_best_so_far_not_from_the_start():
    w = _watch()
    w.note_eval(0, _cm(macro=0.80), 0.92)
    assert w.note_eval(10, _cm(macro=0.90), 0.92) == []                  # a new best
    assert w.note_eval(20, _cm(macro=0.86), 0.92) == ["macro"]           # 0.04 below the best, though above the start
    w2 = _watch()
    w2.note_eval(0, _cm(macro=0.80), 0.92)
    assert w2.note_eval(10, _cm(macro=0.86), 0.92) == [] and w2.note_eval(20, _cm(macro=0.86), 0.92) == []


def test_a_macro_drop_of_exactly_the_limit_is_not_a_flag():
    c = dict(W, macro_drop=0.25)                                         # (a limit float arithmetic holds exactly)
    def drop(to):
        w = TR.CollapseWatch(c)
        w.note_eval(0, _cm(macro=0.75, untargeted=0.75), 0.92)
        return w.note_eval(10, _cm(macro=to, untargeted=to), 0.92)
    assert drop(0.5) == [] and drop(0.5 - 1 / 64) == ["macro"]


def test_an_absolute_limit_is_not_held_against_a_stage1_start_that_already_breaks_it():
    w = _watch()
    w.note_eval(0, _cm(valid=0.96, ac=0.25, cm=0.08), 0.87)             # a baseline over all four limits
    assert w.note_eval(10, _cm(valid=0.96, ac=0.25, cm=0.08), 0.87) == []        # the same is not a collapse
    assert sorted(w.note_eval(20, _cm(valid=0.90, ac=0.30, cm=0.10), 0.80)) == ["call1", "call1_hard", "clear_abstain", "confident_miss", "valid"]     # a worse one is
    for kw in ({"valid": 0.95}, {"ac": 0.26}, {"cm": 0.09}):                    # each one alone, worse than the baseline and over its limit
        w2 = _watch()
        w2.note_eval(0, _cm(valid=0.96, ac=0.25, cm=0.08), 0.87)
        assert len(w2.note_eval(10, _cm(**{"valid": 0.96, "ac": 0.25, "cm": 0.08, **kw}), 0.87)) == 1, kw
    w3 = _watch()
    w3.note_eval(0, _cm(), 0.87)
    assert w3.note_eval(10, _cm(), 0.86) == ["call1_hard", "call1"]             # (a Call-1 accuracy under both limits and under the baseline)
    w5 = _watch()
    w5.note_eval(0, _cm(), 0.86)
    assert w5.note_eval(10, _cm(), 0.862) == [] and w5.note_eval(20, _cm(), 0.862) == []      # (under both limits, above the baseline: not a collapse, at step 20 too)
    w4 = _watch()
    w4.note_eval(0, _cm(), 0.86)
    assert w4.note_eval(10, _cm(), 0.87) == []                                  # (under its limit and above the baseline: not a collapse)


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
    assert not _watch([W["kl_max"]] * n).kl_reason()                    # (at the max is not over it)
    ex = lambda kls: TR.CollapseWatch(dict(W, kl_max=0.25, kl_rise=0.125))      # (limits that float arithmetic holds exactly)
    def at(vals):
        w = ex(None)
        for v in vals:
            w.note_step(v)
        return w
    assert at([0.0] * n + [0.125] * n).kl_reason() is False and at([0.0] * n + [0.125 + 1e-9] * n).kl_reason() is True      # (a rise of exactly the limit is not over it)
    assert at([0.25] * n).kl_reason() is False and at([0.25 + 1e-9] * n).kl_reason() is True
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
    w.note_eval(10, _cm(ac=0.5), 0.92)
    assert not w.tripped and w.run == 1
    w.note_eval(20, _cm(), 0.92)
    assert not w.tripped and w.run == 0
    w.note_eval(30, _cm(ac=0.5), 0.92)
    assert not w.tripped
    w.note_eval(40, _cm(ac=0.5), 0.92)
    assert w.tripped and [e["step"] for e in w.log] == [10, 20, 30, 40]


def test_kl_valid_json_and_the_hard_call1_limit_stop_on_one_evaluation_the_other_flags_need_two():
    """Carbon, run-4 ruling R3: the 10-step mean KL (over 0.25 or a rise of 0.08), a valid rate under 0.98 and a Call-1 accuracy under 0.865 stop the arm on ONE evaluation; a macro drop over 0.03, Call-1 under 0.875,
    abstention over 0.20 and confident misses over 0.06 need two evaluations in a row."""
    assert TR.COLLAPSE_SINGLE_EVAL == ("kl", "valid", "call1_hard")
    assert (W["kl_max"], W["kl_rise"], W["kl_rise_window"], W["valid_min"], W["call1_ba_single_min"]) == (0.25, 0.08, 10, 0.98, 0.865)
    assert (W["macro_drop"], W["call1_ba_min"], W["clear_abstain_max"], W["dev_cm_max"], W["consecutive_evals"]) == (0.03, 0.875, 0.2, 0.06, 2)
    def once(kls=(), call1=0.92, **kw):
        w = _watch()
        w.note_eval(0, _cm(macro=0.8), 0.92)
        for k in kls:
            w.note_step(k)
        why = w.note_eval(10, _cm(**kw), call1)
        return why, w.tripped
    n = W["kl_rise_window"]
    assert once(kls=[0.3] * n) == (["kl"], True)
    assert once(valid=0.97) == (["valid"], True)
    assert once(call1=0.86) == (["call1_hard", "call1"], True)
    for kw, flag in (({"call1": 0.87}, "call1"), ({"macro": 0.7}, "macro"), ({"ac": 0.3}, "clear_abstain"), ({"cm": 0.07}, "confident_miss")):
        assert once(**kw) == ([flag], False), kw
        w = _watch()
        w.note_eval(0, _cm(macro=0.8), 0.92)
        call1 = kw.get("call1", 0.92)
        m = {k: v for k, v in kw.items() if k != "call1"}
        w.note_eval(10, _cm(**m), call1)
        w.note_eval(20, _cm(**m), call1)
        assert w.tripped, kw


def test_from_step_20_abstention_and_misses_are_held_to_their_limits_even_against_a_stage1_start_that_breaks_them():
    """Ruling R3: before step `baseline_free_from_step` (20) an abstention share over 0.20 or a miss rate over 0.06 is flagged only when it is also worse than Stage 1's; from step 20 on it is flagged on its limit alone. The valid rate and
    Call-1 keep the Stage-1 condition at every step."""
    assert W["baseline_free_from_step"] == 20
    def at(step, **kw):
        w = _watch()
        w.note_eval(0, _cm(valid=0.96, ac=0.25, cm=0.08), 0.86)        # a Stage-1 start over all four limits
        return w.note_eval(step, _cm(**{"valid": 0.96, "ac": 0.25, "cm": 0.08, **kw}), 0.86)
    assert at(10) == [] and at(19) == []
    assert sorted(at(20)) == ["clear_abstain", "confident_miss"] and sorted(at(30)) == ["clear_abstain", "confident_miss"]
    assert sorted(at(20, ac=0.2, cm=0.06)) == []                         # (at the limits is not over them)
    assert at(20, ac=0.1) == ["confident_miss"] and at(20, cm=0.01) == ["clear_abstain"]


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
    assert CFG["caps_usd"]["control_arm"] == 0.0 and CFG["train"]["max_tokens"] == 128            # (Carbon, run-4 ruling R4)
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
    TR.check_config(_cfg(control__steps=1))                                                         # (no control arm: its prompts are not counted against the RL arm's)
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


def _seed(call1=0.9, valid=1.0, kept=26, comp=0.7):
    return {"call1_ba": call1, "valid_json": valid, "groups_kept": kept, "composition_ba": comp}


def test_the_within_pass_auc_ranks_the_leaks_that_slipped_through_above_the_clean_items():
    row = lambda truth, v, p: {"truth": truth, "verdict": v, "p_leak": p}
    rows = [row("LEAK", "PASS", 0.3), row("LEAK", "PASS", 0.2), row("CLEAN", "PASS", 0.1), row("CLEAN", "PASS", 0.25), row("LEAK", "FAIL_LEAK", 0.9), row("CLEAN", "FAIL_LEAK", 0.1)]
    assert TR.within_pass_auc(rows) == 0.75                              # pairs: 0.3>0.1, 0.3>0.25, 0.2>0.1 win, 0.2<0.25 loses; the FAIL_LEAK answers are not in it
    assert TR.within_pass_auc([row("LEAK", "PASS", 0.3)]) is None
    assert TR.within_pass_auc([row("LEAK", "PASS", 0.2), row("CLEAN", "PASS", 0.2)]) == 0.5
    assert TR.within_pass_auc([row("LEAK", "PASS", None), row("CLEAN", "PASS", 0.1)]) is None


def test_the_pick_record_writes_an_infinite_brier_as_null_and_leaves_the_key_alone():
    key = {"feasible": 3, "macro_ba": 0.8, "untargeted_ba": 0.75, "brier": math.inf, "step": 4}
    rec = TR.pick_record(key)
    assert rec == {"feasible": 3, "macro_ba": 0.8, "untargeted_ba": 0.75, "brier": None, "step": 4} and TR.pick_record(None) is None
    json.dumps(rec, allow_nan=False)
    assert key["brier"] == math.inf and TR.pick_record({"brier": 0.2})["brier"] == 0.2
    assert TR.pick_record({"x": -math.inf, "y": math.nan}) == {"x": None, "y": None}


def test_the_pilot_scores_the_within_pass_auc_with_the_trainers_function():
    assert PI.within_pass_auc is PI.tr.within_pass_auc


def test_the_batch_rule_of_the_pilot_follows_the_rate():
    assert PI.batch_for(CFG, 2.5e-5) == 48 and PI.batch_for(CFG, 1.5e-5) == 32 and PI.batch_for(CFG, 3e-5) == 48


def test_the_quality_of_a_pilot_is_half_the_untargeted_mean_and_half_the_untargeted_minimum():
    """Ruling R2: score = 0.5 x mean + 0.5 x min of the balanced accuracies over the 3 untargeted dev families only; a targeted family (here `other`, the worst) does not enter it."""
    m = {"by_family": {"gradient_central": {"balanced_accuracy": 0.9}, "cumulative_share": {"balanced_accuracy": 0.8}, "qcut_bucket": {"balanced_accuracy": 0.7}, "other": {"balanced_accuracy": 0.5}}, "within_pass_auc": None}
    q = PI.quality(m)
    assert q["primary"] == pytest.approx(0.5 * 0.8 + 0.5 * 0.7) and q["auc"] == 0.5
    m["by_family"]["qcut_bucket"]["balanced_accuracy"] = 0.9
    assert PI.quality(m)["primary"] == pytest.approx(0.5 * (0.9 + 0.8 + 0.9) / 3 + 0.5 * 0.8)
    assert PI.quality({"by_family": {}})["primary"] == -1.0
    del m["by_family"]["qcut_bucket"]
    assert PI.quality(m)["primary"] == -1.0                              # (an untargeted family without a figure: no score)
    assert PI.quality({**_q(), "within_pass_auc": 0.7})["auc"] == 0.7
    assert PI.min_family_ba({"by_family": {"a": {"balanced_accuracy": 0.6}, "b": {"balanced_accuracy": 0.9}}}) == 0.6
    assert PI.min_family_ba({"by_family": {"a": {"balanced_accuracy": None}, "b": {"balanced_accuracy": 0.9}}}) is None and PI.min_family_ba({}) is None


def test_the_stage1_seed_stops_the_pilots_on_composition_call1_valid_json_and_groups_kept():
    """Ruling R1: the pilots' one Stage-1 seed at 3e-05 stops them on a composition dev BA under 0.60, Call-1 under 0.885, valid JSON under 99% or fewer than 22 of 32 groups kept."""
    T4 = CFG["train"]
    assert T4["lr_sft"] == 3e-5 and T4["stage1_dev_ba_min"] == 0.6 and (PF["call1_ba_min"], PF["valid_json_min"], PF["groups_kept_min"], PF["groups_probe"]) == (0.885, 0.99, 22, 32)
    assert PI.seed_filters(_seed(), PF, T4) == []
    assert PI.seed_filters(_seed(comp=0.599), PF, T4) == ["composition"]
    assert PI.seed_filters(_seed(call1=PF["call1_ba_min"] - 0.001), PF, T4) == ["call1"]
    assert PI.seed_filters(_seed(valid=PF["valid_json_min"] - 0.001), PF, T4) == ["valid_json"]
    assert PI.seed_filters(_seed(kept=PF["groups_kept_min"] - 1), PF, T4) == ["groups_kept"]
    assert PI.seed_filters(_seed(comp=0.6, call1=PF["call1_ba_min"], valid=PF["valid_json_min"], kept=PF["groups_kept_min"]), PF, T4) == []      # (at the limit stays)
    assert PI.seed_filters({"call1_ba": None, "valid_json": None, "groups_kept": None, "composition_ba": None}, PF, T4) == ["composition", "call1", "valid_json", "groups_kept"]


def _rl(kl=0.04, cm=0.0, call1=0.9, valid=1.0, worst=None, **q):
    m = _q(**q)
    m["confident_miss_rate"] = cm
    if worst is not None:
        m["by_family"]["label_rolling"] = {"balanced_accuracy": worst}
    return {"call1_ba": call1, "valid_json": valid, "kl": kl, "metrics": m}


S1MIN = 0.7                                                              # a Stage-1 seed's lowest family balanced accuracy (the min-of-8 filter's reference)


def test_the_rl_pick_filters_on_kl_confident_misses_call1_json_and_the_worst_family():
    """Rulings R1-R3: Call-1 >= 0.885, valid JSON >= 99%, a confident-miss rate strictly under 0.03, the 10-step mean KL at step 15 inside [0.010, 0.060], and the lowest balanced accuracy over all dev families at least the Stage-1 seed's lowest
    minus 0.03."""
    assert (PF["dev_cm_max"], PF["kl_lo"], PF["kl_hi"], PF["min8_margin"]) == (0.03, 0.01, 0.06, 0.03)
    r = _rl
    assert PI.rl_filters(r(), PF, S1MIN) == []
    assert PI.rl_filters(r(kl=PF["kl_lo"] - 0.001), PF, S1MIN) == ["kl"] and PI.rl_filters(r(kl=PF["kl_hi"] + 0.001), PF, S1MIN) == ["kl"]
    assert PI.rl_filters(r(kl=PF["kl_lo"]), PF, S1MIN) == [] and PI.rl_filters(r(kl=PF["kl_hi"]), PF, S1MIN) == []
    assert PI.rl_filters(r(cm=PF["dev_cm_max"]), PF, S1MIN) == ["confident_miss"] and PI.rl_filters(r(cm=PF["dev_cm_max"] - 0.001), PF, S1MIN) == []       # (strict: at the limit is out)
    assert PI.rl_filters(r(call1=0.5, valid=0.5), PF, S1MIN) == ["call1", "valid_json"]
    assert PI.rl_filters(r(call1=PF["call1_ba_min"]), PF, S1MIN) == [] and PI.rl_filters(r(valid=PF["valid_json_min"]), PF, S1MIN) == []
    assert PI.rl_filters(r(call1=PF["call1_ba_min"] - 0.001), PF, S1MIN) == ["call1"] and PI.rl_filters(r(valid=PF["valid_json_min"] - 0.001), PF, S1MIN) == ["valid_json"]
    assert PI.rl_filters(r(worst=S1MIN - 0.031), PF, S1MIN) == ["min8"] and PI.rl_filters(r(worst=S1MIN - 0.029), PF, S1MIN) == []
    assert PI.rl_filters(r(worst=0.5), PF, None) == ["min8"] and PI.rl_filters(r(worst=float("nan")), PF, S1MIN) == ["min8"]
    assert PI.rl_filters(dict(r(), stop="collapse"), PF, S1MIN) == ["stopped"] and PI.rl_filters(dict(r(), stop="max_steps"), PF, S1MIN) == []     # (a pilot stopped by its collapse watch never wins)
    ex = dict(PF, min8_margin=0.125)                                     # (a margin float arithmetic holds exactly: at the floor stays)
    assert PI.rl_filters(r(worst=0.5), ex, 0.625) == [] and PI.rl_filters(r(worst=0.5 - 2 ** -20), ex, 0.625) == ["min8"]


def test_the_rl_pick_takes_the_best_score_and_sends_near_ties_to_the_higher_auc():
    """Ruling R2: the higher score wins; scores within 0.005 of the best are a tie that goes to the higher within-PASS AUC, then to the lower rate."""
    lo, hi = PF["lr_rl_grid"]
    r = _rl
    assert PF["tie_within"] == 0.005
    assert PI.rl_pick({lo: r(primary=0.8), hi: r(primary=0.82)}, PF, S1MIN)["lr_rl"] == hi
    assert PI.rl_pick({lo: r(primary=0.8, auc=0.6), hi: r(primary=0.8, auc=0.7)}, PF, S1MIN)["lr_rl"] == hi
    assert PI.rl_pick({lo: r(primary=0.8, auc=0.7), hi: r(primary=0.804, auc=0.6)}, PF, S1MIN)["lr_rl"] == lo                 # within 0.005: the higher AUC
    assert PI.rl_pick({lo: r(primary=0.8, auc=0.7), hi: r(primary=0.806, auc=0.6)}, PF, S1MIN)["lr_rl"] == hi                 # over 0.005: the higher score
    assert PI.rl_pick({lo: r(primary=0.8, auc=0.7), hi: r(primary=0.8, auc=0.7)}, PF, S1MIN)["lr_rl"] == lo                   # a full tie: the lower rate
    ex = dict(PF, tie_within=1 / 128)                                     # (a tie limit float arithmetic holds exactly: at it is a tie)
    assert PI.rl_pick({lo: r(primary=0.5, auc=0.7), hi: r(primary=0.5 + 1 / 128, auc=0.6)}, ex, 0.5)["lr_rl"] == lo
    assert PI.rl_pick({lo: r(primary=0.5, auc=0.7), hi: r(primary=0.5 + 1 / 128 + 2 ** -20, auc=0.6)}, ex, 0.5)["lr_rl"] == hi
    assert PI.rl_pick({lo: r(primary=0.8), hi: r(primary=0.9, kl=0.5)}, PF, S1MIN)["lr_rl"] == lo
    assert PI.rl_pick({lo: r(primary=0.8), hi: r(primary=0.9, worst=0.1)}, PF, S1MIN)["lr_rl"] == lo                          # (a better score whose worst family fell too far is out)
    none = PI.rl_pick({lo: r(kl=0.5), hi: r(kl=0.5)}, PF, S1MIN)
    assert none["lr_rl"] is None and none["kl"] is None
    assert PI.rl_pick({lo: r(primary=0.8, kl=0.04), hi: r(primary=0.7)}, PF, S1MIN)["kl"] == 0.04


def test_run_4_takes_the_winners_shape_and_its_kl_coefficient():
    """Rulings R1 and R5: 80 steps of 6 x 48 for 3e-05, 120 steps of 6 x 32 for 1.5e-05; kl_coef 0.08 when the winner's 10-step mean KL is in (0.035, 0.060], else 0.05."""
    lo, hi = PF["lr_rl_grid"]
    assert (lo, hi) == (1.5e-5, 3e-5) and (PF["kl_nudge_above"], PF["kl_coef_nudged"], CFG["train"]["kl_coef"]) == (0.035, 0.08, 0.05)
    assert TR.run4_shape(CFG, hi) == {"lr_rl": hi, "prompts_per_step": 48, "rl_max_steps": 80}
    assert TR.run4_shape(CFG, lo) == {"lr_rl": lo, "prompts_per_step": 32, "rl_max_steps": 120}
    at = PF["lr_rl_big_batch_from"]
    assert TR.run4_shape(CFG, at)["prompts_per_step"] == 48 and TR.run4_shape(CFG, at * (1 - 1e-9))["prompts_per_step"] == 32          # (the big batch from the threshold on, as the batch rule)
    assert TR.run4_kl_coef(0.035, CFG) == 0.05 and TR.run4_kl_coef(0.0351, CFG) == 0.08 and TR.run4_kl_coef(0.06, CFG) == 0.08 and TR.run4_kl_coef(0.02, CFG) == 0.05
    assert TR.run4_kl_coef(0.0601, CFG) == 0.05
    ex = _cfg(pilot__kl_nudge_above=0.125, pilot__kl_hi=0.25)              # (edges float arithmetic holds exactly)
    assert TR.run4_kl_coef(0.125, ex) == 0.05 and TR.run4_kl_coef(0.125 + 2 ** -30, ex) == 0.08 and TR.run4_kl_coef(0.25, ex) == 0.08 and TR.run4_kl_coef(0.25 + 2 ** -30, ex) == 0.05
    assert PI.run4_plan(CFG, {"lr_rl": lo, "kl": 0.05}) == {"lr_rl": lo, "prompts_per_step": 32, "rl_max_steps": 120, "kl_coef": 0.08}
    assert PI.run4_plan(CFG, {"lr_rl": hi, "kl": 0.02}) == {"lr_rl": hi, "prompts_per_step": 48, "rl_max_steps": 80, "kl_coef": 0.05}
    assert PI.run4_plan(CFG, {"lr_rl": None, "kl": None}) is None and PI.run4_plan(CFG, None) is None


def test_the_trainer_applies_the_pilot_pick_only_as_a_declared_shape_and_never_edits_the_committed_config():
    import copy
    lo, hi = PF["lr_rl_grid"]
    cfg = copy.deepcopy(CFG)                                              # (a copy: a mutant that edits its argument must not change the module's CFG for the tests after it)
    got = TR.apply_pilot_pick(cfg, lo, 0.05)
    assert {k: got["train"][k] for k in ("lr_rl", "prompts_per_step", "rl_max_steps", "kl_coef")} == {"lr_rl": lo, "prompts_per_step": 32, "rl_max_steps": 120, "kl_coef": 0.08}
    assert cfg == CFG and {k: v for k, v in got.items() if k != "train"} == {k: v for k, v in CFG.items() if k != "train"}
    same = TR.apply_pilot_pick(copy.deepcopy(CFG), hi, 0.02)
    assert same["train"] == CFG["train"]                                  # (the committed shape is the 3e-05 winner's with the plain coefficient)
    for args, text in (((2e-5, 0.05), "lr_rl_grid"), ((hi, 0.005), "KL filter"), ((hi, 0.07), "KL filter"), ((hi, float("nan")), "KL filter"), ((hi, None), "together"), ((None, 0.05), "together")):
        with pytest.raises(ValueError, match=text):
            TR.apply_pilot_pick(copy.deepcopy(CFG), *args)
    a = TR.build_parser().parse_args(["--data-dir", "x", "--pilot-winner", "1.5e-05", "--pilot-kl", "0.05"])
    assert a.pilot_winner == lo and a.pilot_kl == 0.05 and TR.build_parser().parse_args(["--data-dir", "x"]).pilot_winner is None


def test_the_pilot_config_numbers_are_the_rulings_and_its_bookings_are_its_own():
    assert "lr_sft_grid" not in PF and "lr_sft_default_gain" not in PF                                   # (no SFT sweep: lr_sft stays 3e-05)
    assert PF["lr_rl_grid"] == [1.5e-5, 3e-5] and PF["rl_steps"] == 15 and PF["budget_usd"] == 6.85
    assert PF["groups_probe"] == 32 and PF["groups_kept_min"] == 22 and (PF["run4_steps_big"], PF["run4_steps_small"]) == (80, 120)
    assert [PF[f"{k}_caps"]["total"] for k in ("seed", "small", "big")] == [1.35, 2.35, 3.07]
    assert PF["seed_caps"]["rl_arm"] == 0.0 and PF["small_caps"]["stage1_sft"] == PF["big_caps"]["stage1_sft"] == 0.0
    assert all(PF[f"{k}_caps"]["unmetered_reserve"] == TR.c1.MIN_PAID_UNMETERED_RESERVE_USD for k in ("seed", "small", "big"))


def _ns(**kw):
    return types.SimpleNamespace(**kw)


class _Patch:
    """Replaces functions of a module for one block (the module may be a mutant: its own globals are replaced)."""
    def __init__(self, mod, **fns):
        self.mod, self.fns, self.old = mod, fns, {}

    def __enter__(self):
        for k, v in self.fns.items():
            self.old[k] = getattr(self.mod, k)
            setattr(self.mod, k, v)
        return self

    def __exit__(self, *exc):
        for k, v in self.old.items():
            setattr(self.mod, k, v)
        return False


def test_a_seed_and_a_pilot_are_ordinary_runs_in_their_own_shape_and_booking():
    """The coordinator's decision 1: the seed and each pilot are c2_train.py runs with their own caps. Seed: Stage 1 alone at pilot.seed_caps. Pilot: the rate's batch, `rl_steps` steps (default 15) with no stop before the last, and the
    small or big caps by the batch. The control arm is off in both; run 4 is the committed config itself; the committed config is never edited."""
    import copy
    cfg = copy.deepcopy(CFG)
    assert TR.apply_mode(cfg, "run4") is cfg
    seed = TR.apply_mode(cfg, "seed")
    assert cfg == CFG and seed["train"] == CFG["train"] and seed["arms"] == ["rl"]
    assert {k: seed["caps_usd"][k] for k in ("total", "stage1_sft", "rl_arm", "control_arm", "unmetered_reserve")} == {**PF["seed_caps"], "control_arm": 0.0}
    lo, hi = PF["lr_rl_grid"]
    for lr, size, batch in ((lo, "small", 32), (hi, "big", 48)):
        p = TR.apply_mode(cfg, "pilot", lr)
        assert cfg == CFG and p["arms"] == ["rl"]
        assert {k: p["train"][k] for k in ("lr_rl", "prompts_per_step", "rl_max_steps", "no_stop_before_step")} == {"lr_rl": lr, "prompts_per_step": batch, "rl_max_steps": 15, "no_stop_before_step": 15}
        assert {k: p["caps_usd"][k] for k in ("total", "stage1_sft", "rl_arm", "control_arm", "unmetered_reserve")} == {**PF[f"{size}_caps"], "control_arm": 0.0}
        assert {k: v for k, v in p["train"].items() if k not in ("lr_rl", "prompts_per_step", "rl_max_steps", "no_stop_before_step")} == {k: v for k, v in CFG["train"].items() if k not in ("lr_rl", "prompts_per_step", "rl_max_steps", "no_stop_before_step")}
    five = TR.apply_mode(cfg, "pilot", lo, 5)
    assert five["train"]["rl_max_steps"] == five["train"]["no_stop_before_step"] == 5
    assert TR.apply_mode(cfg, "pilot", lo, CFG["train"]["rl_max_steps"])["train"]["rl_max_steps"] == CFG["train"]["rl_max_steps"]
    assert TR.apply_mode(cfg, "pilot", lo, 1)["train"]["rl_max_steps"] == 1
    at = copy.deepcopy(CFG)
    at["pilot"]["lr_rl_grid"] = [lo, PF["lr_rl_big_batch_from"]]                                # (a rate at the threshold takes the big batch and the big caps)
    edge = TR.apply_mode(at, "pilot", PF["lr_rl_big_batch_from"])
    assert edge["train"]["prompts_per_step"] == 48 and edge["caps_usd"]["total"] == PF["big_caps"]["total"]


def test_the_mode_flags_are_refused_outside_their_mode():
    import copy
    lo = PF["lr_rl_grid"][0]
    bad = (("x", {}, "--mode must be one of"), ("run4", {"lr_rl": lo}, "for --mode pilot"), ("run4", {"rl_steps": 5}, "for --mode pilot"), ("seed", {"lr_rl": lo}, "Stage 1 alone"), ("seed", {"rl_steps": 5}, "Stage 1 alone"),
           ("seed", {"pick": True}, "for run 4"), ("pilot", {"lr_rl": lo, "pick": True}, "for run 4"), ("pilot", {}, "needs --lr-rl"), ("pilot", {"lr_rl": 2e-5}, "needs --lr-rl"),
           ("pilot", {"lr_rl": lo, "rl_steps": 0}, "whole number"), ("pilot", {"lr_rl": lo, "rl_steps": CFG["train"]["rl_max_steps"] + 1}, "whole number"), ("pilot", {"lr_rl": lo, "rl_steps": True}, "whole number"),
           ("pilot", {"lr_rl": lo, "rl_steps": 2.0}, "whole number"))
    for mode, kw, text in bad:
        with pytest.raises(ValueError, match=text):
            TR.apply_mode(copy.deepcopy(CFG), mode, **kw)
    a = lambda *x: TR.build_parser().parse_args(["--data-dir", "d", *x])
    got = a("--mode", "pilot", "--lr-rl", "1.5e-05", "--rl-steps", "15", "--stage1-state", "tinker://s", "--stage1-sampler", "tinker://p")
    assert (got.mode, got.lr_rl, got.rl_steps, got.stage1_state, got.stage1_sampler) == ("pilot", lo, 15, "tinker://s", "tinker://p")
    assert (a().mode, a().lr_rl, a().rl_steps, a().stage1_state) == ("run4", None, None, None)
    probs = lambda *x, paid=False: TR.mode_arg_problems(_ns(**{**vars(a(*x)), "paid": paid}))
    assert probs("--mode", "pilot", "--lr-rl", "1.5e-05") == [] and probs("--mode", "seed") == []
    assert probs("--mode", "seed", "--stage1-state", "tinker://s") == ["--stage1-state and --stage1-sampler are for --mode pilot"]
    assert probs("--stage1-sampler", "tinker://p") == ["--stage1-state and --stage1-sampler are for --mode pilot"]
    assert probs("--mode", "pilot", "--lr-rl", "1.5e-05", "--stage1-state", "tinker://s", "--stage1-sampler", "tinker://p", paid=True) == []
    for x in (("--stage1-state", "tinker://s"), ("--stage1-state", "fake://s", "--stage1-sampler", "tinker://p"), ("--stage1-state", "tinker://s", "--stage1-sampler", "/p"), ()):
        assert probs("--mode", "pilot", "--lr-rl", "1.5e-05", *x, paid=True) == ["--mode pilot --paid needs --stage1-state and --stage1-sampler tinker://... (the seed's final.json)"]


def test_what_must_fit_a_seed_or_a_pilot_inside_its_own_caps():
    """A seed: Stage 1 with what it holds back plus the seed's own checks inside stage1_sft, and with the reserve inside the total. A pilot: the RL arm inside rl_arm, and with the reserve inside the total. At the cap fits."""
    import copy
    seed = TR.apply_mode(copy.deepcopy(CFG), "seed")
    seed["caps_usd"].update(stage1_sft=1.0, unmetered_reserve=0.25, total=1.25)            # (numbers binary arithmetic holds exactly: at the cap fits)
    est = {"stage1_with_reference_eval": 0.75, "seed_extra": 0.25, "rl_arm": 99.0, "fits": {"stage1": True, "final_eval": False, "rl": False, "total": False}}
    assert TR.mode_fits(seed, est, "seed") == {"stage1": True, "total": True}
    assert TR.mode_fits(seed, dict(est, seed_extra=0.25 + 2 ** -10), "seed") == {"stage1": False, "total": False}
    tight = copy.deepcopy(seed)
    tight["caps_usd"]["total"] = 1.25 - 2 ** -10
    assert TR.mode_fits(tight, est, "seed") == {"stage1": True, "total": False}
    pil = TR.apply_mode(copy.deepcopy(CFG), "pilot", PF["lr_rl_grid"][0])
    pil["caps_usd"].update(rl_arm=2.0, unmetered_reserve=0.25, total=2.25)
    est_p = dict(est, rl_arm=2.0)
    assert TR.mode_fits(pil, est_p, "pilot") == {"rl": True, "total": True}
    assert TR.mode_fits(pil, dict(est_p, rl_arm=2.0 + 2 ** -10), "pilot") == {"rl": False, "total": False}
    tight = copy.deepcopy(pil)
    tight["caps_usd"]["total"] = 2.25 - 2 ** -10
    assert TR.mode_fits(tight, est_p, "pilot") == {"rl": True, "total": False}
    loose = copy.deepcopy(pil)
    loose["caps_usd"]["total"] = 9.0                                                   # (the arm cap binds on its own)
    assert TR.mode_fits(loose, dict(est_p, rl_arm=2.5), "pilot") == {"rl": False, "total": True}
    assert TR.mode_fits(seed, est, "seed", worst=True) == {"stage1": True, "final_eval": False} and TR.mode_fits(pil, est, "pilot", worst=True) == {"rl": False, "final_eval": False}
    cfg = copy.deepcopy(CFG)
    cfg["train"].update(dev_n=10, group_size=4, max_tokens=100)
    cfg["pilot"]["groups_probe"] = 5
    cfg["price_usd_per_mtok"].update(prefill=1.0, sample=3.0)
    got = TR.seed_extra_cost(cfg, {"mean_prompt_tokens": 200}, {"tokens": 1000, "n": 50})
    assert got == pytest.approx(((10 + 20) * 200 * 1.0 + (10 + 20) * 100 * 3.0) / 1e6 + (1000 * 1.0 + 50 * 3.0) / 1e6)
    assert TR.seed_extra_cost(cfg, {"mean_prompt_tokens": 200}, None) == pytest.approx(((10 + 20) * 200 * 1.0 + (10 + 20) * 100 * 3.0) / 1e6)


def test_the_three_bookings_before_run_4_stay_inside_the_pilot_budget():
    """The seed's and the two pilots' caps sum to at most pilot.budget_usd: with the live ledger (58.6489) and C1's rerun at its whole $6.50, every booking closed at its cap leaves the closed ledger at most $72.00 (the script's stop after the
    pilots), and run 4's $17 then fits the owner's $89."""
    import copy
    total = sum(PF[f"{k}_caps"]["total"] for k in ("seed", "small", "big"))
    assert total <= PF["budget_usd"] and 58.6489 + 6.5 + PF["budget_usd"] <= 72.0 + 1e-9 and 58.6489 + 6.5 + total + TR.PAID_TOTAL_CAP <= TR.c1.OWNER_C1_CAP_USD
    TR.check_config(copy.deepcopy(CFG))
    at = copy.deepcopy(CFG)
    at["pilot"]["budget_usd"] = 6.77                                       # (exactly the sum: fits)
    TR.check_config(at)
    for k in ("seed", "small", "big"):
        over = copy.deepcopy(at)
        over["pilot"][f"{k}_caps"]["total"] = round(over["pilot"][f"{k}_caps"]["total"] + 0.01, 2)
        with pytest.raises(ValueError, match="exceed pilot.budget_usd"):
            TR.check_config(over)


def test_the_groups_probe_charges_each_group_before_it_is_sent_and_counts_the_groups_with_a_gradient():
    log = []
    items = [{"id": i, "plen": 10 + i, "same": i % 2 == 0} for i in range(6)]
    t = {"seed": 1, "group_size": 3, "max_tokens": 7, "temperature": 0.9}

    class Fut:
        def __init__(self, it):
            self.it = it

        def result(self):
            log.append(("result", self.it["id"]))
            return [_ns(tokens=[0 if self.it["same"] else k, 5]) for k in range(t["group_size"])]

    sampler = _ns(submit=lambda p, n, mt, temp, item=None, **kw: (log.append(("submit", item["id"], len(p), n, mt, temp, kw)), Fut(item))[1])
    meter = _ns(charge=lambda kind, **kw: log.append(("charge", kind, kw)))
    codec = _ns(stop=None, decode=lambda toks: (str(toks[0]), True), token_text=lambda x: str(x))
    ctx = _ns(cfg={"train": t}, train=items, codec=codec, prompt=lambda it: [1] * it["plen"])
    grade = lambda ctx, text, it, clean: {"decision": float(text), "evidence": 0.0, "calibration": 0.0, "valid": True}
    with _Patch(TR, grade_text=grade, p_token_mask=lambda texts: [False] * len(texts)):
        kept = TR.groups_kept_probe(ctx, sampler, meter, 4, 0.25)
    order = TR._batch_order(items, 1, -2)[:4]
    assert kept == sum(1 for it in order if not it["same"])
    sends = [e for e in log if e[0] in ("charge", "submit")]
    assert len(sends) == 8
    for k, it in enumerate(order):
        ch, sub = sends[2 * k], sends[2 * k + 1]
        assert ch == ("charge", "groups_probe", {"prefill": it["plen"] * 3, "sample": 3 * 7, "reserve_usd": 0.25})
        assert sub == ("submit", it["id"], it["plen"], 3, 7, 0.9, {})


def _seed_ctx(state=None):
    meters = {"stage1": _ns(name="stage1"), "rl": _ns(name="rl")}
    cfg = json.loads(json.dumps(CFG))
    return _ns(cfg=cfg, meters=meters, backend=_ns(sampler=lambda path: ("sampler", path)), dev=["d"], state=state or {"mode": "seed"}, writer=_ns(write=lambda rec: None))


def test_the_seed_run_records_what_the_pick_reads_and_never_opens_the_held_out_set():
    calls = []
    s1 = {"state": "tinker://s1", "sampler": "tinker://p1"}
    gate = {"passed": True, "valid_rate": 0.995, "composition_ba": 0.71}
    def ev(ctx, sampler, items, meter, reserve, call):
        calls.append(("evaluate", sampler, meter.name, reserve, call))
        return {"metrics": {"macro": 0.7}, "rows": ["r"]}
    fns = dict(run_stage1=lambda ctx, c1s: (calls.append(("stage1", c1s)), s1)[1], stage1_format_gate=lambda ctx, s: gate, evaluate=ev, dev_slice=lambda dev, n, u: ("slice", n, u),
               within_pass_auc=lambda rows: 0.66, call1_heldout_ba=lambda ctx, path, meter, reserve: (calls.append(("call1", path, meter.name, reserve)), 0.9)[1],
               groups_kept_probe=lambda ctx, sampler, meter, n, reserve: (calls.append(("probe", sampler, meter.name, n, reserve)), 25)[1],
               final_eval=lambda *a, **k: calls.append(("final_eval",)), run_rl=lambda *a, **k: calls.append(("run_rl",)))
    with _Patch(TR, **fns):
        res = TR.run_all(_seed_ctx(), "tinker://c1", ("rl",))
    assert res["seed"] == {"lr_sft": CFG["train"]["lr_sft"], "call1_ba": 0.9, "valid_json": 0.995, "composition_ba": 0.71, "groups_kept": 25, "metrics": {"macro": 0.7, "within_pass_auc": 0.66},
                           "stage1_state": "tinker://s1", "stage1_sampler": "tinker://p1"}
    assert calls == [("stage1", "tinker://c1"), ("evaluate", ("sampler", "tinker://p1"), "stage1", 0.0, "seed_dev"), ("call1", "tinker://p1", "stage1", 0.0),
                     ("probe", ("sampler", "tinker://p1"), "stage1", PF["groups_probe"], 0.0)]                  # (no reference or final evaluation, no RL step)
    gate["passed"] = False
    calls.clear()
    res = {}
    with _Patch(TR, gate_stop_text=lambda g: "no format", **fns):
        with pytest.raises(TR.Stage1FormatStop):
            TR.run_all(_seed_ctx(), "tinker://c1", ("rl",), res)
    assert res["stopped_at"] == "stage1_gate" and "seed" not in res and calls == [("stage1", "tinker://c1")]


def test_the_pilot_run_starts_from_the_seed_and_records_its_last_evaluation_and_window_kl():
    seen = []
    last = {"call1_ba": 0.9, "valid_rate": 0.996, "confident_miss_rate": 0.01}
    rl = {"steps": 15, "stop": "max_steps", "best": {}, "last_dev": last, "kl_last_window": 0.033, "collapse": {"tripped": False}, "cap_in": None}
    ctx = _seed_ctx({"mode": "pilot", "stage1_from": {"state": "tinker://s1", "sampler": "tinker://p1"}})
    ctx.cfg["train"].update(lr_rl=1.5e-5, prompts_per_step=32)
    fns = dict(run_rl=lambda c, s1: (seen.append(dict(s1)), dict(rl))[1], run_stage1=lambda *a: seen.append("stage1"), final_eval=lambda *a, **k: seen.append("final_eval"))
    with _Patch(TR, **fns):
        res = TR.run_all(ctx, "tinker://c1", ("rl",))
    assert seen == [{"state": "tinker://s1", "sampler": "tinker://p1"}] and res["stage1"] == {"state": "tinker://s1", "sampler": "tinker://p1"}
    assert res["pilot"] == {"lr_rl": 1.5e-5, "batch": 32, "group_size": CFG["train"]["group_size"], "planned_steps": CFG["train"]["rl_max_steps"], "steps": 15, "stop": "max_steps", "call1_ba": 0.9, "valid_json": 0.996, "kl": 0.033, "metrics": last, "collapse": {"tripped": False}}
    assert res["arms"]["rl"]["final"] is None
    rl.update(stop="cost_cap_reached", cap_in="rl_step")
    res = {}
    with _Patch(TR, **fns):
        with pytest.raises(TR.c1.CostCapReached):
            TR.run_all(ctx, "tinker://c1", ("rl",), res)
    assert res["stopped_at"] == "rl" and res["stopped_in"] == "rl_step" and "pilot" not in res


def _final_rec(mode, rec, code=0, state=None):
    out = {"mode": mode, "exit_code": code, mode: rec}
    if mode == "pilot":
        out["stage1_from"] = {"state": state or "tinker://s1", "sampler": "tinker://p1"}
    return out


def _seed_rec(**kw):
    return {**_seed(**kw), "metrics": {"by_family": {"label_rolling": {"balanced_accuracy": S1MIN}}}, "stage1_state": "tinker://s1", "stage1_sampler": "tinker://p1"}


def _pilots(kl_lo=0.04, kl_hi=0.04, p_lo=0.8, p_hi=0.9):
    lo, hi = PF["lr_rl_grid"]
    shape = {"planned_steps": 15, "steps": 15, "group_size": 6, "stop": "max_steps"}
    return [_final_rec("pilot", {**_rl(kl=kl_lo, primary=p_lo), **shape, "lr_rl": lo, "batch": 32}), _final_rec("pilot", {**_rl(kl=kl_hi, primary=p_hi), **shape, "lr_rl": hi, "batch": 48})]


def test_the_pick_reads_the_seed_and_pilot_runs_and_gives_run_4_its_flags():
    """c2_pilot is read-only: from the runs' final.json it stops on a seed miss, stops when no pilot passes, else hands run 4 the winner and its KL."""
    got = PI.pick_from_runs(CFG, _final_rec("seed", _seed_rec()), _pilots())
    assert got["stop"] is None and got["args"] == ["--pilot-winner", "3e-05", "--pilot-kl", "0.04"] and got["run4"] == {"lr_rl": 3e-5, "prompts_per_step": 48, "rl_max_steps": 80, "kl_coef": 0.08}
    got = PI.pick_from_runs(CFG, _final_rec("seed", _seed_rec()), _pilots(kl_lo=0.02, p_lo=0.95))
    assert got["args"] == ["--pilot-winner", "1.5e-05", "--pilot-kl", "0.02"] and got["run4"]["kl_coef"] == 0.05
    got = PI.pick_from_runs(CFG, _final_rec("seed", _seed_rec(comp=0.5)), _pilots())
    assert got["stop"] and got["seed_stops"] == ["composition"] and got["args"] is None and got["rl_pick"] is None
    got = PI.pick_from_runs(CFG, _final_rec("seed", _seed_rec()), _pilots(kl_lo=0.07, kl_hi=0.005))
    assert got["stop"] == "neither RL pilot passes the filters" and got["args"] is None and got["rl_pick"]["out"] == {1.5e-5: ["kl"], 3e-5: ["kl"]}
    assert PI.seed_from_run(CFG, _final_rec("seed", _seed_rec()))["stop"] is None
    assert PI.seed_from_run(CFG, _final_rec("seed", _seed_rec(kept=10)))["seed_stops"] == ["groups_kept"]


def test_the_pick_refuses_runs_that_did_not_end_cleanly_in_their_own_mode():
    seed, ps = _final_rec("seed", _seed_rec()), _pilots()
    bad = ((dict(seed, exit_code=5), ps, "seed run"), (dict(seed, mode="run4"), ps, "seed run"), (dict(seed, seed=None), ps, "seed run"),
           (seed, [dict(ps[0], exit_code=3), ps[1]], "pilot run"), (seed, [dict(ps[0], mode="seed"), ps[1]], "pilot run"), (seed, [dict(ps[0], pilot=None), ps[1]], "pilot run"),
           (seed, [dict(ps[0], stage1_from={"state": "tinker://other"}), ps[1]], "Stage-1 state"), (seed, [ps[0]], "one run at each rate"), (seed, [ps[0], ps[0]], "one run at each rate"),
           (seed, [ps[0], ps[1], ps[1]], "one run at each rate"), (seed, [dict(ps[0], pilot=dict(ps[0]["pilot"], lr_rl=2e-5)), ps[1]], "one run at each rate"))
    for s, p, text in bad:
        with pytest.raises(ValueError, match=text):
            PI.pick_from_runs(CFG, s, p)
    with pytest.raises(ValueError, match="seed run"):
        PI.seed_from_run(CFG, dict(seed, exit_code=5))


def test_the_pick_refuses_a_pilot_that_is_not_the_rulings_shape():
    """Each pilot must be planned for exactly 15 steps, run the batch rule's 6 x 32 at 1.5e-05 and 6 x 48 at 3e-05, and take all 15 steps (fewer only when its collapse watch stopped it, and then it cannot win)."""
    seed = _final_rec("seed", _seed_rec())
    assert (PF["rl_steps"], CFG["train"]["group_size"], PI.batch_for(CFG, 1.5e-5), PI.batch_for(CFG, 3e-5)) == (15, 6, 32, 48)
    def with_lo(**kw):
        ps = _pilots()
        ps[0] = dict(ps[0], pilot={**ps[0]["pilot"], **kw})
        return ps
    for kw, text in (({"planned_steps": 14}, "planned"), ({"planned_steps": 16}, "planned"), ({"batch": 48}, "batch"), ({"group_size": 4}, "batch"), ({"steps": 14}, "exactly"), ({"steps": 16}, "exactly"),
                     ({"steps": 14, "stop": "early_stop"}, "exactly"), ({"steps": True}, "exactly"), ({"steps": 15.0}, "exactly"), ({"steps": 16, "stop": "collapse"}, "exactly"), ({"steps": -1, "stop": "collapse"}, "exactly")):
        with pytest.raises(ValueError, match=text):
            PI.pick_from_runs(CFG, seed, with_lo(**kw))
    hi_wrong = _pilots()
    hi_wrong[1] = dict(hi_wrong[1], pilot={**hi_wrong[1]["pilot"], "batch": 32})
    with pytest.raises(ValueError, match="batch"):
        PI.pick_from_runs(CFG, seed, hi_wrong)
    got = PI.pick_from_runs(CFG, seed, with_lo(steps=9, stop="collapse"))          # (a collapse stop: fewer steps, read, and filtered out)
    assert got["rl_pick"]["out"][1.5e-5] == ["stopped"] and got["args"][1] == "3e-05"
    assert PI.pick_from_runs(CFG, seed, with_lo(steps=0, stop="collapse"))["rl_pick"]["out"][1.5e-5] == ["stopped"]


def test_the_pick_command_exits_0_with_the_flags_3_on_a_stop_and_2_when_it_cannot_read():
    import contextlib
    import io
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        _pick_command_case(Path(tmp), contextlib, io)


def _pick_command_case(tmp_path, contextlib, io):
    def put(name, rec):
        d = tmp_path / name
        d.mkdir()
        (d / "final.json").write_text(json.dumps(rec))
        return str(d)
    seed, ps = put("seed", _final_rec("seed", _seed_rec())), _pilots()
    a, b = put("a", ps[0]), put("b", ps[1])
    def run(*argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = PI.main(list(argv))
        return code, out.getvalue().strip().splitlines(), err.getvalue()
    code, out, _ = run("--seed-run", seed, "--pilot-run", a, "--pilot-run", b)
    assert code == PI.EXIT_OK == 0 and out[-1] == "--pilot-winner 3e-05 --pilot-kl 0.04"
    code, out, _ = run("--seed-run", seed, "--seed-only")
    assert code == 0 and len(out) == 1 and json.loads(out[0])["stop"] is None
    miss = put("miss", _final_rec("seed", _seed_rec(call1=0.5)))
    code, out, err = run("--seed-run", miss, "--seed-only")
    assert code == PI.EXIT_STOP == 3 and "STOP" in err
    code, out, err = run("--seed-run", miss, "--pilot-run", a, "--pilot-run", b)
    assert code == 3 and not any(x.startswith("--pilot-winner") for x in out)
    bad = put("bad", _pilots(kl_lo=0.5, kl_hi=0.5)[0])
    bad2 = put("bad2", _pilots(kl_lo=0.5, kl_hi=0.5)[1])
    assert run("--seed-run", seed, "--pilot-run", bad, "--pilot-run", bad2)[0] == 3
    for argv in (("--seed-run", str(tmp_path / "none"), "--seed-only"), ("--seed-run", seed), ("--seed-run", seed, "--seed-only", "--pilot-run", a), ("--seed-run", seed, "--pilot-run", a, "--pilot-run", str(tmp_path / "none"))):
        code, out, err = run(*argv)
        assert code == PI.EXIT_REFUSED == 2 and "refused" in err and out == []
    (tmp_path / "seed" / "final.json").write_text("[1]")
    assert run("--seed-run", seed, "--seed-only")[0] == 2


# ----------------------------------------------------------------------------------------------------- the owner's cap

def test_the_owner_cap_line_shows_the_refusal_and_the_cap_the_run_would_need_without_moving_the_code_cap():
    rep = TR.owner_cap_report(58.6489, 31.0, 6.5)
    assert rep["would_refuse"] is True and rep["owner_cap_needed_usd"] == pytest.approx(96.1489)
    assert rep["owner_cap_usd"] == TR.c1.OWNER_C1_CAP_USD == 89.0
    text = TR.owner_cap_text(rep)
    assert "would be refused" in text and "96.1489" in text
    run4 = TR.owner_cap_report(58.6489, TR.PAID_TOTAL_CAP, 6.5)                  # run 4 as booked ($17) fits the owner's $89 beside the other bookings
    assert TR.PAID_TOTAL_CAP == 17.0 and run4["would_refuse"] is False and run4["owner_cap_needed_usd"] == pytest.approx(82.1489)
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


# ----------------------------------------------------------------------------------------------------- the mutants of run 4's code
# Each entry edits one place of one module (the text must occur exactly once) and names the tests that must notice. A killer is a test function of this file (with the arguments to call it by). A mutant that no killer notices fails the run.

def _mutant(file, old, new):
    path = GYM / f"{file}.py"
    src = path.read_text(encoding="utf-8")
    assert src.count(old) == 1, (file, old)
    mod = types.ModuleType(f"_mut_run4_{file}_{abs(hash(old))}")
    mod.__file__ = str(path)
    sys.modules[mod.__name__] = mod
    exec(compile(src.replace(old, new, 1), str(path), "exec"), mod.__dict__)
    return mod


_GLOBAL_OF = {"c2_train": "TR", "c2_reward": "R", "c2_pilot": "PI"}
K_COLLAPSE = [("test_each_collapse_signal_is_flagged_on_its_own_threshold",), ("test_an_absolute_limit_is_not_held_against_a_stage1_start_that_already_breaks_it",), ("test_the_macro_drop_is_measured_from_the_best_so_far_not_from_the_start",), ("test_a_macro_drop_of_exactly_the_limit_is_not_a_flag",)]
K_KL = [("test_the_kl_signal_is_the_window_mean_above_the_max_or_above_the_window_before_by_the_rise",)]
K_SINGLE = [("test_kl_valid_json_and_the_hard_call1_limit_stop_on_one_evaluation_the_other_flags_need_two",)]
K_FREE = [("test_from_step_20_abstention_and_misses_are_held_to_their_limits_even_against_a_stage1_start_that_breaks_them",)]
K_SEED = [("test_the_stage1_seed_stops_the_pilots_on_composition_call1_valid_json_and_groups_kept",)]
K_RLF = [("test_the_rl_pick_filters_on_kl_confident_misses_call1_json_and_the_worst_family",)]
K_RLP = [("test_the_rl_pick_takes_the_best_score_and_sends_near_ties_to_the_higher_auc",)]
K_QUAL = [("test_the_quality_of_a_pilot_is_half_the_untargeted_mean_and_half_the_untargeted_minimum",)]
K_SHAPE = [("test_run_4_takes_the_winners_shape_and_its_kl_coefficient",)]
K_APPLY = [("test_the_trainer_applies_the_pilot_pick_only_as_a_declared_shape_and_never_edits_the_committed_config",)]
K_MASK = [("test_the_p_mask_marks_exactly_the_tokens_that_carry_the_digits_of_p", 0.123), ("test_the_p_mask_marks_exactly_the_tokens_that_carry_the_digits_of_p", 1.0), ("test_the_p_mask_is_empty_when_there_is_no_p_and_ignores_a_quoted_p_in_the_evidence",)]
K_FACT = [("test_the_factored_advantage_credits_p_from_the_calibration_term_and_the_rest_from_the_decision_term",), ("test_a_calibration_difference_moves_the_p_tokens_and_not_the_verdict_tokens_and_the_reverse",)]
K_PICK = [("test_the_pick_puts_feasibility_before_balanced_accuracy",), ("test_the_pick_takes_a_real_gain_in_macro_balanced_accuracy_and_ties_go_to_the_untargeted_families_then_the_brier_score",),
          ("test_there_is_no_stop_before_the_floor_and_a_tie_win_does_not_keep_the_run_going",), ("test_the_pick_counts_the_conditions_the_gates_name",)]
K_ORDER = [("test_the_answer_writes_the_trace_first_and_the_verdict_last_and_the_parser_takes_it_back",)]
K_PARSE = [("test_the_parser_refuses_an_answer_without_a_trace_or_with_an_overlong_one_or_with_another_key",)]
K_PICKREC = [("test_the_pick_record_writes_an_infinite_brier_as_null_and_leaves_the_key_alone",)]
K_AUC = [("test_the_within_pass_auc_ranks_the_leaks_that_slipped_through_above_the_clean_items",)]
K_PRIORS = [("test_the_stage1_priors_are_disjoint_ranges_and_say_the_verdict",)]
K_MODE = [("test_a_seed_and_a_pilot_are_ordinary_runs_in_their_own_shape_and_booking",)]
K_MODEREF = [("test_the_mode_flags_are_refused_outside_their_mode",)]
K_FITS = [("test_what_must_fit_a_seed_or_a_pilot_inside_its_own_caps",)]
K_BUDGET = [("test_the_three_bookings_before_run_4_stay_inside_the_pilot_budget",)]
K_PROBE = [("test_the_groups_probe_charges_each_group_before_it_is_sent_and_counts_the_groups_with_a_gradient",)]
K_RSEED = [("test_the_seed_run_records_what_the_pick_reads_and_never_opens_the_held_out_set",)]
K_RPILOT = [("test_the_pilot_run_starts_from_the_seed_and_records_its_last_evaluation_and_window_kl",)]
K_PICKRUNS = [("test_the_pick_reads_the_seed_and_pilot_runs_and_gives_run_4_its_flags",), ("test_the_pick_refuses_runs_that_did_not_end_cleanly_in_their_own_mode",)]
K_SHAPEP = [("test_the_pick_refuses_a_pilot_that_is_not_the_rulings_shape",)]
K_PICKCMD = [("test_the_pick_command_exits_0_with_the_flags_3_on_a_stop_and_2_when_it_cannot_read",)]
MUT4 = {
    "p_mask_counts_the_token_after_the_number": ("c2_train", "out.append(pos < span[1] and pos + len(t) > span[0] and len(t) > 0)", "out.append(pos <= span[1] and pos + len(t) > span[0] and len(t) > 0)", K_MASK),
    "p_mask_counts_the_token_before_the_number": ("c2_train", "out.append(pos < span[1] and pos + len(t) > span[0] and len(t) > 0)", "out.append(pos < span[1] and pos + len(t) >= span[0] and len(t) > 0)", K_MASK),
    "p_mask_marks_nothing_for_an_empty_token_wrongly": ("c2_train", "out.append(pos < span[1] and pos + len(t) > span[0] and len(t) > 0)", "out.append(pos < span[1] and pos + len(t) > span[0])", K_MASK),
    "factored_swaps_the_two_terms": ("c2_train", "return [[c if m else d for m in mask] for d, c, mask in zip(da, ca, masks)]", "return [[d if m else c for m in mask] for d, c, mask in zip(da, ca, masks)]", K_FACT),
    "factored_centres_calibration_on_the_decision": ("c2_train", "da, ca = group_advantages(dec), group_advantages(cal)", "da, ca = group_advantages(dec), group_advantages(dec)", K_FACT),
    "factored_does_not_centre": ("c2_train", "da, ca = group_advantages(dec), group_advantages(cal)", "da, ca = list(dec), list(cal)", K_FACT),
    "p_span_takes_an_escaped_p_in_the_evidence": ("c2_reward", 'if m.start() == 0 or text[m.start() - 1] != "\\\\":', 'if True:', K_MASK),
    "pick_prefers_fewer_feasible_conditions": ("c2_train", 'return a["feasible"] > b["feasible"]', 'return a["feasible"] < b["feasible"]', K_PICK),
    "pick_takes_any_macro_gain": ("c2_train", 'if abs(a["macro_ba"] - b["macro_ba"]) > self.min_delta:', 'if abs(a["macro_ba"] - b["macro_ba"]) > 0:', K_PICK),
    "stop_before_the_floor": ("c2_train", "return self.bad >= self.patience and step >= self.floor", "return self.bad >= self.patience or step >= self.floor", K_PICK),
    "confident_miss_at_the_gate_is_feasible": ("c2_train", 'cm < g["confident_miss_max"]', 'cm <= g["confident_miss_max"]', K_PICK),
    "a_pick_won_on_the_brier_score_restarts_the_count": ("c2_train", "self.bad = 0 if real else self.bad + 1", "self.bad = 0", K_PICK),
    "kl_at_the_max_trips": ("c2_train", 'if now > self.c["kl_max"]:', 'if now >= self.c["kl_max"]:', K_KL),
    "kl_rise_at_the_limit_trips": ("c2_train", 'now - _mean(prev) > self.c["kl_rise"]', 'now - _mean(prev) >= self.c["kl_rise"]', K_KL),
    "kl_never_rises": ("c2_train", 'return bool(prev) and now - _mean(prev) > self.c["kl_rise"]', "return False", K_KL),
    "kl_reads_the_whole_history": ("c2_train", "now = _mean(self.kls[-w:])", "now = _mean(self.kls)", K_KL),
    "valid_ignores_the_baseline": ("c2_train", 'and (not num(b["valid"]) or cur["valid"] < b["valid"])', "", K_COLLAPSE),
    "valid_at_the_limit_trips": ("c2_train", 'cur["valid"] < c["valid_min"]', 'cur["valid"] <= c["valid_min"]', K_COLLAPSE),
    "call1_at_the_limit_trips": ("c2_train", 'cur["call1"] < c["call1_ba_min"]', 'cur["call1"] <= c["call1_ba_min"]', K_COLLAPSE),
    "call1_ignores_the_baseline": ("c2_train", 'cur["call1"] < c["call1_ba_min"] and (not num(b["call1"]) or cur["call1"] < b["call1"])', 'cur["call1"] < c["call1_ba_min"]', K_COLLAPSE),
    "macro_drop_at_the_limit_trips": ("c2_train", 'self.peak_macro - macro > c["macro_drop"]', 'self.peak_macro - macro >= c["macro_drop"]', K_COLLAPSE),
    "macro_is_taken_from_the_baseline": ("c2_train", "if macro > (self.peak_macro if self.peak_macro is not None else -1.0):", "if False:", K_COLLAPSE),
    "clear_abstain_at_the_limit_trips": ("c2_train", 'cur["clear_abstain"] > c["clear_abstain_max"]', 'cur["clear_abstain"] >= c["clear_abstain_max"]', K_COLLAPSE),
    "clear_abstain_ignores_the_baseline": ("c2_train", '(free or not num(b["clear_abstain"]) or cur["clear_abstain"] > b["clear_abstain"])', "True", K_COLLAPSE),
    "confident_miss_at_the_limit_trips": ("c2_train", 'cur["confident_miss"] > c["dev_cm_max"]', 'cur["confident_miss"] >= c["dev_cm_max"]', K_COLLAPSE),
    "confident_miss_ignores_the_baseline": ("c2_train", '(free or not num(b["confident_miss"]) or cur["confident_miss"] > b["confident_miss"])', "True", K_COLLAPSE),
    "the_baseline_evaluation_is_flagged": ("c2_train", "if self.base is None:\n            self.base, self.peak_macro = cur, macro\n            return []", "if self.base is None:\n            self.base, self.peak_macro = cur, macro", [("test_the_first_evaluation_only_sets_the_baseline_and_flags_nothing",)]),
    "a_clean_evaluation_does_not_reset_the_count": ("c2_train", "self.run = self.run + 1 if why else 0", "self.run = self.run + 1 if why else self.run", [("test_the_watch_trips_after_consecutive_flagged_evaluations_and_a_clean_one_resets_the_count",)]),
    "one_flag_trips": ("c2_train", 'if self.run >= c["consecutive_evals"] or', 'if self.run >= 1 or', [("test_the_watch_trips_after_consecutive_flagged_evaluations_and_a_clean_one_resets_the_count",)]),
    "the_count_must_pass_the_limit": ("c2_train", 'if self.run >= c["consecutive_evals"] or', 'if self.run > c["consecutive_evals"] or', [("test_the_watch_trips_after_consecutive_flagged_evaluations_and_a_clean_one_resets_the_count",)]),
    "a_single_eval_flag_waits_for_a_second": ("c2_train", ' or any(r in COLLAPSE_SINGLE_EVAL for r in why):', ':', K_SINGLE),
    "valid_needs_two_evaluations": ("c2_train", 'COLLAPSE_SINGLE_EVAL = ("kl", "valid", "call1_hard")', 'COLLAPSE_SINGLE_EVAL = ("kl", "call1_hard")', K_SINGLE),
    "kl_needs_two_evaluations": ("c2_train", 'COLLAPSE_SINGLE_EVAL = ("kl", "valid", "call1_hard")', 'COLLAPSE_SINGLE_EVAL = ("valid", "call1_hard")', K_SINGLE),
    "hard_call1_needs_two_evaluations": ("c2_train", 'COLLAPSE_SINGLE_EVAL = ("kl", "valid", "call1_hard")', 'COLLAPSE_SINGLE_EVAL = ("kl", "valid")', K_SINGLE),
    "soft_call1_stops_on_one": ("c2_train", 'COLLAPSE_SINGLE_EVAL = ("kl", "valid", "call1_hard")', 'COLLAPSE_SINGLE_EVAL = ("kl", "valid", "call1_hard", "call1")', K_SINGLE),
    "macro_stops_on_one": ("c2_train", 'COLLAPSE_SINGLE_EVAL = ("kl", "valid", "call1_hard")', 'COLLAPSE_SINGLE_EVAL = ("kl", "valid", "call1_hard", "macro")', K_SINGLE),
    "misses_stop_on_one": ("c2_train", 'COLLAPSE_SINGLE_EVAL = ("kl", "valid", "call1_hard")', 'COLLAPSE_SINGLE_EVAL = ("kl", "valid", "call1_hard", "confident_miss")', K_SINGLE),
    "abstention_stops_on_one": ("c2_train", 'COLLAPSE_SINGLE_EVAL = ("kl", "valid", "call1_hard")', 'COLLAPSE_SINGLE_EVAL = ("kl", "valid", "call1_hard", "clear_abstain")', K_SINGLE),
    "hard_call1_at_the_limit_trips": ("c2_train", 'cur["call1"] < c["call1_ba_single_min"]', 'cur["call1"] <= c["call1_ba_single_min"]', K_COLLAPSE),
    "hard_call1_reads_the_soft_limit": ("c2_train", 'cur["call1"] < c["call1_ba_single_min"]', 'cur["call1"] < c["call1_ba_min"]', K_COLLAPSE),
    "hard_call1_ignores_the_baseline": ("c2_train", 'cur["call1"] < c["call1_ba_single_min"] and (not num(b["call1"]) or cur["call1"] < b["call1"])', 'cur["call1"] < c["call1_ba_single_min"]', K_COLLAPSE),
    "the_hard_call1_flag_is_gone": ("c2_train", '            why.append("call1_hard")', '            pass', K_COLLAPSE),
    "the_baseline_holds_at_every_step": ("c2_train", 'free = step >= c["baseline_free_from_step"]', "free = False", K_FREE),
    "the_baseline_never_holds": ("c2_train", 'free = step >= c["baseline_free_from_step"]', "free = True", K_FREE),
    "the_baseline_holds_at_step_20": ("c2_train", 'free = step >= c["baseline_free_from_step"]', 'free = step > c["baseline_free_from_step"]', K_FREE),
    "a_nan_kl_is_counted": ("c2_train", "if isinstance(kl, (int, float)) and not isinstance(kl, bool) and math.isfinite(kl):", "if kl is not None:", K_KL),
    "rollback_takes_a_two_feasible_pick": ("c2_train", "best_feasible == 3", "best_feasible >= 2", [("test_a_collapse_rolls_back_to_the_pick_when_it_is_fully_feasible_else_to_the_stage1_start",)]),
    "rollback_takes_the_stage1_start_as_best": ("c2_train", 'best.get("step", 0) > 0 and', 'best.get("step", 0) >= 0 and', [("test_a_collapse_rolls_back_to_the_pick_when_it_is_fully_feasible_else_to_the_stage1_start",)]),
    "a_flagged_evaluation_is_not_counted_toward_the_patience": ("c2_train", "        self.bad += 1\n\n\nCOLLAPSE_SINGLE_EVAL", "        pass\n\n\nCOLLAPSE_SINGLE_EVAL", [("test_a_flagged_evaluation_is_never_a_pick_and_counts_toward_the_patience",)]),
    "batch_rule_at_the_threshold_is_small": ("c2_train", 'if t["lr_rl"] >= pf["lr_rl_big_batch_from"] else', 'if t["lr_rl"] > pf["lr_rl_big_batch_from"] else', [("test_the_batch_rule_is_48_prompts_from_the_lr_threshold_and_32_below_it",)]),
    "batch_rule_is_reversed": ("c2_train", 'pf["prompts_big"] if t["lr_rl"] >= pf["lr_rl_big_batch_from"] else pf["prompts_small"]', 'pf["prompts_small"] if t["lr_rl"] >= pf["lr_rl_big_batch_from"] else pf["prompts_big"]', [("test_the_batch_rule_is_48_prompts_from_the_lr_threshold_and_32_below_it",)]),
    "sft_rate_at_the_ceiling_is_allowed": ("c2_train", '0 < t["lr_sft"] < pf["lr_sft_max_exclusive"]', '0 < t["lr_sft"] <= pf["lr_sft_max_exclusive"]', [("test_the_learning_rates_stay_under_the_pilot_ceilings",)]),
    "rl_rate_at_the_ceiling_is_allowed": ("c2_train", 't["lr_rl"] < pf["lr_rl_max_exclusive"]', 't["lr_rl"] <= pf["lr_rl_max_exclusive"]', [("test_the_learning_rates_stay_under_the_pilot_ceilings",)]),
    "a_dropped_control_arm_may_hold_money": ("c2_train", 'if "control" not in arms and caps["control_arm"] != 0:', 'if False:', [("test_the_arms_of_the_config_are_checked_and_a_dropped_control_arm_holds_no_money",)]),
    "the_control_rule_binds_without_a_control": ("c2_train", 'if "control" in arms and t["prompts_per_step"] * t["rl_max_steps"]', 'if t["prompts_per_step"] * t["rl_max_steps"]', [("test_the_arms_of_the_config_are_checked_and_a_dropped_control_arm_holds_no_money",)]),
    "arms_may_lack_the_rl_arm": ("c2_train", 'and all(a in ("rl", "control") for a in arms) and "rl" in arms)', 'and all(a in ("rl", "control") for a in arms))', [("test_the_arms_of_the_config_are_checked_and_a_dropped_control_arm_holds_no_money",)]),
    "the_budget_answer_drops_the_trace": ("c2_train", 'target["evidence"], target.get("trace", ""))', 'target["evidence"])', [("test_the_budget_answer_counts_the_trace_and_is_never_shorter_than_the_target",)]),
    "the_paid_booking_is_23": ("c2_train", "PAID_TOTAL_CAP = 17.0", "PAID_TOTAL_CAP = 23.0", [("test_the_committed_config_is_run_4s_one_arm_17_dollar_plan",)]),
    "the_answer_order_is_changed": ("c2_reward", 'ANSWER_ORDER = ("trace", "evidence", "p_leak", "verdict")', 'ANSWER_ORDER = ("evidence", "trace", "p_leak", "verdict")', K_ORDER),
    "the_answer_is_written_verdict_first": ("c2_reward", '{"trace": trace, "evidence": evidence, "p_leak": round(float(p_leak), 3), "verdict": verdict}', '{"verdict": verdict, "trace": trace, "evidence": evidence, "p_leak": round(float(p_leak), 3)}', K_ORDER),
    "the_trace_has_no_length_cap": ("c2_reward", "if not isinstance(tr, str) or not _clean_evidence(tr, cfg.trace_max_chars):", "if not isinstance(tr, str):", K_PARSE),
    "the_parser_ignores_the_trace_key": ("c2_reward", 'ANSWER_KEYS = ("evidence", "p_leak", "trace", "verdict")', 'ANSWER_KEYS = ("evidence", "p_leak", "verdict")', K_PARSE),
    "the_leak_prior_reaches_the_abstain_range": ("c2_reward", "SFT_P_FAIL_LEAK = (0.65,", "SFT_P_FAIL_LEAK = (0.55,", K_PRIORS),
    "the_pass_prior_is_not_the_low_range": ("c2_reward", "SFT_P_PASS = (0.05,", "SFT_P_PASS = (0.00,", K_PRIORS),
    "the_abstain_prior_loses_a_value": ("c2_reward", "SFT_P_ABSTAIN = (0.45, 0.48, 0.50, 0.52, 0.55)", "SFT_P_ABSTAIN = (0.45, 0.50, 0.55)", K_PRIORS),
    "an_auc_tie_counts_nothing": ("c2_train", "(1.0 if a > b else 0.5 if a == b else 0.0)", "(1.0 if a > b else 0.0)", K_AUC),
    "the_auc_counts_fail_leak_answers": ("c2_train", 'if r["verdict"] == "PASS" and r["truth"] == "LEAK"', 'if r["truth"] == "LEAK"', K_AUC),
    "the_auc_counts_fail_leak_clean_answers": ("c2_train", 'if r["verdict"] == "PASS" and r["truth"] == "CLEAN"', 'if r["truth"] == "CLEAN"', K_AUC),
    "seed_call1_at_the_limit_is_out": ("c2_pilot", 'out.append("composition")\n    if not (_num(r.get("call1_ba")) and r["call1_ba"] >= pf["call1_ba_min"]):', 'out.append("composition")\n    if not (_num(r.get("call1_ba")) and r["call1_ba"] > pf["call1_ba_min"]):', K_SEED),
    "seed_groups_kept_filter_is_gone": ("c2_pilot", 'r["groups_kept"] >= pf["groups_kept_min"]', "True", K_SEED),
    "seed_composition_filter_is_gone": ("c2_pilot", 'r["composition_ba"] >= t["stage1_dev_ba_min"]', "True", K_SEED),
    "seed_composition_at_the_limit_is_out": ("c2_pilot", 'r["composition_ba"] >= t["stage1_dev_ba_min"]', 'r["composition_ba"] > t["stage1_dev_ba_min"]', K_SEED),
    "seed_valid_json_filter_is_gone": ("c2_pilot", 'out.append("call1")\n    if not (_num(r.get("valid_json")) and r["valid_json"] >= pf["valid_json_min"]):\n        out.append("valid_json")\n    if not (_num(r.get("groups_kept"))', 'out.append("call1")\n    if False:\n        out.append("valid_json")\n    if not (_num(r.get("groups_kept"))', K_SEED),
    "kl_at_the_low_edge_is_out": ("c2_pilot", 'pf["kl_lo"] <= kl <= pf["kl_hi"]', 'pf["kl_lo"] < kl <= pf["kl_hi"]', K_RLF),
    "kl_at_the_high_edge_is_out": ("c2_pilot", 'pf["kl_lo"] <= kl <= pf["kl_hi"]', 'pf["kl_lo"] <= kl < pf["kl_hi"]', K_RLF),
    "confident_misses_at_the_limit_stay": ("c2_pilot", 'cm < pf["dev_cm_max"]', 'cm <= pf["dev_cm_max"]', K_RLF),
    "the_worst_family_filter_is_gone": ("c2_pilot", 'm8 >= stage1_min8 - pf["min8_margin"]', "True", K_RLF),
    "the_worst_family_filter_has_no_margin": ("c2_pilot", 'm8 >= stage1_min8 - pf["min8_margin"]', "m8 >= stage1_min8", K_RLF),
    "the_worst_family_at_the_floor_is_out": ("c2_pilot", 'm8 >= stage1_min8 - pf["min8_margin"]', 'm8 > stage1_min8 - pf["min8_margin"]', K_RLF),
    "the_worst_family_ignores_a_missing_figure": ("c2_pilot", "return min(bas) if bas and all(_num(b) for b in bas) else None", "return min((b for b in bas if _num(b)), default=None)", K_QUAL + K_RLF),
    "the_score_takes_the_worst_of_all_families": ("c2_pilot", '0.5 * (math.fsum(unt) / len(unt)) + 0.5 * min(unt)', '0.5 * (math.fsum(unt) / len(unt)) + 0.5 * min(f["balanced_accuracy"] for f in fams.values())', K_QUAL),
    "the_score_is_the_untargeted_mean_only": ("c2_pilot", '0.5 * (math.fsum(unt) / len(unt)) + 0.5 * min(unt)', 'math.fsum(unt) / len(unt)', K_QUAL),
    "the_score_is_the_untargeted_minimum_only": ("c2_pilot", '0.5 * (math.fsum(unt) / len(unt)) + 0.5 * min(unt)', 'min(unt)', K_QUAL),
    "the_score_takes_a_partial_untargeted_set": ("c2_pilot", "    if len(unt) != len(tr.UNTARGETED_DEV):\n        return", "    if not unt:\n        return", K_QUAL),
    "a_near_tie_is_no_tie": ("c2_pilot", 'tied = [lr for lr in ok if top - q[lr]["primary"] <= pf["tie_within"]]', 'tied = [lr for lr in ok if q[lr]["primary"] == top]', K_RLP),
    "a_tie_at_the_limit_is_no_tie": ("c2_pilot", 'top - q[lr]["primary"] <= pf["tie_within"]', 'top - q[lr]["primary"] < pf["tie_within"]', K_RLP),
    "a_tie_goes_to_the_higher_rate": ("c2_pilot", 'best = max(tied, key=lambda lr: (q[lr]["auc"], -lr))', 'best = max(tied, key=lambda lr: (q[lr]["auc"], lr))', K_RLP),
    "a_tie_ignores_the_auc": ("c2_pilot", 'best = max(tied, key=lambda lr: (q[lr]["auc"], -lr))', 'best = max(tied, key=lambda lr: (q[lr]["primary"], -lr))', K_RLP),
    "the_best_rl_rate_may_fail_a_filter": ("c2_pilot", 'ok = [lr for lr, why in out.items() if not why]\n    if not ok:\n        return {"lr_rl"', 'ok = list(out)\n    if not ok:\n        return {"lr_rl"', K_RLP),
    "the_pick_hands_on_no_kl": ("c2_pilot", '"kl": results[best]["kl"]', '"kl": None', K_RLP),
    "the_kl_nudge_takes_its_lower_edge": ("c2_train", 'pf["kl_nudge_above"] < winner_kl <= pf["kl_hi"]', 'pf["kl_nudge_above"] <= winner_kl <= pf["kl_hi"]', K_SHAPE),
    "the_kl_nudge_drops_its_upper_edge": ("c2_train", 'pf["kl_nudge_above"] < winner_kl <= pf["kl_hi"]', 'pf["kl_nudge_above"] < winner_kl < pf["kl_hi"]', K_SHAPE),
    "the_kl_nudge_has_no_upper_edge": ("c2_train", 'pf["kl_nudge_above"] < winner_kl <= pf["kl_hi"]', 'pf["kl_nudge_above"] < winner_kl', K_SHAPE),
    "the_kl_nudge_never_fires": ("c2_train", 'return pf["kl_coef_nudged"] if pf["kl_nudge_above"]', 'return cfg["train"]["kl_coef"] if pf["kl_nudge_above"]', K_SHAPE),
    "run_4_steps_are_swapped": ("c2_train", '"rl_max_steps": pf["run4_steps_big"] if big else pf["run4_steps_small"]', '"rl_max_steps": pf["run4_steps_small"] if big else pf["run4_steps_big"]', K_SHAPE),
    "run_4_batch_at_the_threshold_is_small": ("c2_train", '    big = lr_rl >= pf["lr_rl_big_batch_from"]\n    return {"lr_rl"', '    big = lr_rl > pf["lr_rl_big_batch_from"]\n    return {"lr_rl"', K_SHAPE + K_APPLY),
    "run_4_plan_ignores_the_kl": ("c2_pilot", '"kl_coef": tr.run4_kl_coef(pick["kl"], cfg)', '"kl_coef": cfg["train"]["kl_coef"]', K_SHAPE),
    "the_pick_may_name_any_rate": ("c2_train", "    if lr_rl not in pf[\"lr_rl_grid\"]:\n", "    if False:\n", K_APPLY),
    "the_pick_may_carry_any_kl": ("c2_train", 'math.isfinite(winner_kl) and pf["kl_lo"] <= winner_kl <= pf["kl_hi"]', 'math.isfinite(winner_kl)', K_APPLY),
    "the_pick_edits_the_callers_config": ("c2_train", "    out = json.loads(json.dumps(cfg))\n    out[\"train\"].update", "    out = cfg\n    out[\"train\"].update", K_APPLY),
    "the_pick_keeps_the_kl_coefficient": ("c2_train", 'out["train"].update(run4_shape(cfg, lr_rl), kl_coef=run4_kl_coef(winner_kl, cfg))', 'out["train"].update(run4_shape(cfg, lr_rl))', K_APPLY),
    "the_batch_rule_of_the_pilot_is_reversed": ("c2_pilot", 'return pf["prompts_big"] if lr_rl >= pf["lr_rl_big_batch_from"] else pf["prompts_small"]', 'return pf["prompts_small"] if lr_rl >= pf["lr_rl_big_batch_from"] else pf["prompts_big"]', [("test_the_batch_rule_of_the_pilot_follows_the_rate",)]),
    "rl_call1_at_the_limit_is_out": ("c2_pilot", 'no Stage-1 figure: the filter fails)."""\n    out = []\n    if not (_num(r.get("call1_ba")) and r["call1_ba"] >= pf["call1_ba_min"]):', 'no Stage-1 figure: the filter fails)."""\n    out = []\n    if not (_num(r.get("call1_ba")) and r["call1_ba"] > pf["call1_ba_min"]):', K_RLF),
    "the_pick_record_keeps_an_infinity": ("c2_train", "None if isinstance(v, float) and not math.isfinite(v) else v", "v", K_PICKREC),
    "the_pick_record_drops_a_finite_number": ("c2_train", "None if isinstance(v, float) and not math.isfinite(v) else v", "None if isinstance(v, float) else v", K_PICKREC),
    # the seed and pilot modes of c2_train.py, and the read-only pick of c2_pilot.py (the coordinator's decision 1)
    "the_seed_books_a_pilots_caps": ("c2_train", 'caps = pf["seed_caps"]', 'caps = pf["small_caps"]', K_MODE),
    "the_pilot_caps_are_swapped": ("c2_train", 'caps = pf["big_caps" if big else "small_caps"]', 'caps = pf["small_caps" if big else "big_caps"]', K_MODE),
    "a_pilot_may_stop_early": ("c2_train", ', rl_max_steps=n, no_stop_before_step=n)', ', rl_max_steps=n)', K_MODE),
    "the_pilot_steps_ignore_the_flag": ("c2_train", 'n = pf["rl_steps"] if rl_steps is None else rl_steps', 'n = pf["rl_steps"]', K_MODE),
    "the_pilot_steps_refuse_the_maximum": ("c2_train", '1 <= n <= cfg["train"]["rl_max_steps"]', '1 <= n < cfg["train"]["rl_max_steps"]', K_MODE),
    "the_pilot_steps_take_zero": ("c2_train", '1 <= n <= cfg["train"]["rl_max_steps"]', '0 <= n <= cfg["train"]["rl_max_steps"]', K_MODEREF),
    "the_pilot_steps_take_a_bool": ("c2_train", 'not isinstance(n, bool) and 1 <= n', '1 <= n', K_MODEREF),
    "a_pilot_takes_any_rate": ("c2_train", 'if lr_rl is None or lr_rl not in pf["lr_rl_grid"]:', 'if lr_rl is None:', K_MODEREF),
    "the_pilot_batch_at_the_threshold_is_small": ("c2_train", '        big = lr_rl >= pf["lr_rl_big_batch_from"]\n        out["train"]', '        big = lr_rl > pf["lr_rl_big_batch_from"]\n        out["train"]', K_MODE),
    "a_seed_or_pilot_takes_the_pick": ("c2_train", '    if pick:\n        raise', '    if False:\n        raise', K_MODEREF),
    "run_4_takes_pilot_flags": ("c2_train", 'if mode == "run4":\n        if lr_rl is not None or rl_steps is not None:', 'if mode == "run4":\n        if False:', K_MODEREF),
    "the_seed_takes_pilot_flags": ("c2_train", 'if mode == "seed":\n        if lr_rl is not None or rl_steps is not None:', 'if mode == "seed":\n        if False:', K_MODEREF),
    "the_mode_edits_the_committed_config": ("c2_train", 'out = json.loads(json.dumps(cfg))\n    if mode == "seed"', 'out = cfg\n    if mode == "seed"', K_MODE),
    "stage1_flags_pass_outside_a_pilot": ("c2_train", 'if args.mode != "pilot" and given:', 'if False and given:', K_MODEREF),
    "a_paid_pilot_needs_one_tinker_path": ("c2_train", 'and not all(isinstance(x, str) and x.startswith("tinker://")', 'and not any(isinstance(x, str) and x.startswith("tinker://")', K_MODEREF),
    "an_unpaid_pilot_needs_tinker_paths": ("c2_train", 'if args.paid and args.mode == "pilot" and not all(', 'if args.mode == "pilot" and not all(', K_MODEREF),
    "the_seed_fit_drops_its_checks": ("c2_train", 'need = est["stage1_with_reference_eval"] + est["seed_extra"]', 'need = est["stage1_with_reference_eval"]', K_FITS),
    "the_seed_at_its_cap_does_not_fit": ("c2_train", '"stage1": need <= caps["stage1_sft"]', '"stage1": need < caps["stage1_sft"]', K_FITS),
    "the_seed_total_drops_the_reserve": ("c2_train", '"total": need + caps["unmetered_reserve"] <= caps["total"]', '"total": need <= caps["total"]', K_FITS),
    "the_pilot_arm_fits_the_total": ("c2_train", '{"rl": est["rl_arm"] <= caps["rl_arm"]', '{"rl": est["rl_arm"] <= caps["total"]', K_FITS),
    "the_pilot_total_drops_the_reserve": ("c2_train", '"total": est["rl_arm"] + caps["unmetered_reserve"] <= caps["total"]}', '"total": est["rl_arm"] <= caps["total"]}', K_FITS),
    "the_worst_seed_fit_reads_the_rl_arm": ("c2_train", 'keep = ("stage1", "final_eval") if mode == "seed"', 'keep = ("rl", "final_eval") if mode == "seed"', K_FITS),
    "the_seed_extra_counts_one_sample_a_prompt": ("c2_train", 'k = pf["groups_probe"] * t["group_size"]', 'k = pf["groups_probe"]', K_FITS),
    "the_seed_extra_drops_call1": ("c2_train", 'p["sample"]) / 1e6 + c1c', 'p["sample"]) / 1e6', K_FITS),
    "the_pilot_budget_at_the_sum_is_refused": ("c2_train", 'for k in ("seed", "small", "big")) > exact(pf["budget_usd"])', 'for k in ("seed", "small", "big")) >= exact(pf["budget_usd"])', K_BUDGET),
    "the_pilot_budget_drops_the_big_pilot": ("c2_train", 'for k in ("seed", "small", "big")) > exact(pf["budget_usd"])', 'for k in ("seed", "small")) > exact(pf["budget_usd"])', K_BUDGET),
    "the_probe_charges_one_prompt_a_group": ("c2_train", 'meter.charge("groups_probe", prefill=len(p) * t["group_size"]', 'meter.charge("groups_probe", prefill=len(p)', K_PROBE),
    "the_probe_charges_one_sample_a_group": ("c2_train", 'sample=t["group_size"] * t["max_tokens"], reserve_usd=reserve)', 'sample=t["max_tokens"], reserve_usd=reserve)', K_PROBE),
    "the_probe_keeps_only_all_nonzero_groups": ("c2_train", 'if any(a != 0.0 for row in factored_advantages', 'if all(a != 0.0 for row in factored_advantages', K_PROBE),
    "the_seed_valid_rate_is_made_up": ("c2_train", '"valid_json": gate["valid_rate"]', '"valid_json": 1.0', K_RSEED),
    "the_seed_has_no_auc": ("c2_train", 'm["within_pass_auc"] = within_pass_auc(res["rows"])\n        call1', 'call1', K_RSEED),
    "the_seed_skips_its_format_gate": ("c2_train", '        if gate["passed"] is not True:\n            raise Stage1FormatStop', '        if False:\n            raise Stage1FormatStop', K_RSEED),
    "the_seed_runs_as_run_4": ("c2_train", '    if mode == "seed":\n        return run_seed', '    if False:\n        return run_seed', K_RSEED),
    "the_pilot_runs_as_run_4": ("c2_train", '    if mode == "pilot":\n        return run_pilot', '    if False:\n        return run_pilot', K_RPILOT),
    "the_pilot_hands_on_no_kl": ("c2_train", '"kl": r["kl_last_window"]', '"kl": None', K_RPILOT),
    "the_pilot_reads_the_wrong_valid_key": ("c2_train", '"valid_json": last.get("valid_rate")', '"valid_json": last.get("valid_json")', K_RPILOT),
    "the_pilot_cap_hit_goes_on": ("c2_train", 'raise c1.CostCapReached("the pilot hit its cap: the run ends")', 'pass', K_RPILOT),
    "a_stopped_pilot_may_win": ("c2_pilot", 'if r.get("stop", "max_steps") != "max_steps":', 'if False:', K_RLF),
    "the_pick_takes_a_stopped_seed": ("c2_pilot", 'seed.get("exit_code") != 0', 'seed.get("exit_code") not in (0, 5)', K_PICKRUNS),
    "the_pick_takes_a_seed_of_another_mode": ("c2_pilot", 'if seed.get("mode") != "seed" or seed', 'if seed', K_PICKRUNS),
    "the_pick_takes_a_pilot_of_another_mode": ("c2_pilot", 'if f.get("mode") != "pilot" or f.get("exit_code") != 0', 'if f.get("exit_code") != 0', K_PICKRUNS),
    "the_pick_takes_a_pilot_from_another_seed": ("c2_pilot", 'if (f.get("stage1_from") or {}).get("state") != seed["seed"].get("stage1_state"):', 'if False:', K_PICKRUNS),
    "the_pick_takes_a_rate_twice": ("c2_pilot", 'if lr not in pf["lr_rl_grid"] or lr in rows:', 'if lr not in pf["lr_rl_grid"]:', K_PICKRUNS),
    "the_pick_takes_one_pilot": ("c2_pilot", 'if sorted(rows) != sorted(pf["lr_rl_grid"]):', 'if not rows:', K_PICKRUNS),
    "the_pick_ignores_a_seed_stop": ("c2_pilot", '    if first["stop"]:\n        return {**first', '    if False:\n        return {**first', K_PICKRUNS),
    "the_pick_ignores_the_seeds_worst_family": ("c2_pilot", 'rl_pick(rows, pf, min_family_ba(seed["seed"].get("metrics", {})))', 'rl_pick(rows, pf, 1.0)', K_PICKRUNS),
    "the_pick_hands_run_4_the_rate_as_kl": ("c2_pilot", '"--pilot-kl", repr(pick["kl"])', '"--pilot-kl", repr(pick["lr_rl"])', K_PICKRUNS),
    "the_pick_skips_the_pilot_shape": ("c2_pilot", 'why = pilot_shape_problem(cfg, f["pilot"])', 'why = None', K_SHAPEP),
    "the_pilot_plan_is_not_checked": ("c2_pilot", 'if p.get("planned_steps") != n:', 'if False:', K_SHAPEP),
    "the_pilot_batch_is_not_checked": ("c2_pilot", 'if p.get("batch") != batch_for(cfg, p["lr_rl"]) or p.get("group_size")', 'if p.get("group_size")', K_SHAPEP),
    "the_pilot_group_size_is_not_checked": ("c2_pilot", ' or p.get("group_size") != cfg["train"]["group_size"]:', ':', K_SHAPEP),
    "the_pilot_may_take_fewer_steps": ("c2_pilot", 'steps == n or (p.get("stop") == "collapse" and 0 <= steps < n)', '0 <= steps <= n', K_SHAPEP),
    "a_collapsed_pilot_is_refused": ("c2_pilot", 'steps == n or (p.get("stop") == "collapse" and 0 <= steps < n)', 'steps == n', K_SHAPEP),
    "the_pilot_steps_may_be_a_bool": ("c2_pilot", 'if isinstance(steps, bool) or not isinstance(steps, int) or not', 'if not', K_SHAPEP),
    "the_pick_command_exits_0_on_a_stop": ("c2_pilot", '        return EXIT_STOP', '        return EXIT_OK', K_PICKCMD),
    "the_pick_command_takes_seed_only_with_pilots": ("c2_pilot", 'if args.seed_only == bool(args.pilot_run):', 'if False:', K_PICKCMD),
    "the_pick_reads_a_final_that_is_no_object": ("c2_pilot", '    if not isinstance(data, dict):\n        raise', '    if False:\n        raise', K_PICKCMD),
}


def _run_killers(me, killers):
    for k in killers:
        try:
            getattr(me, k[0])(*k[1:])
        except BaseException as exc:                                    # noqa: BLE001 - a test failing, or the mutant breaking the call, is a kill
            if isinstance(exc, KeyboardInterrupt):
                raise
            return k[0]
    return None


@pytest.mark.parametrize("mid", sorted(MUT4))
def test_each_run4_mutant_is_killed(mid, monkeypatch):
    file, old, new, killers = MUT4[mid]
    mod = _mutant(file, old, new)
    me = sys.modules[__name__]
    monkeypatch.setattr(me, _GLOBAL_OF[file], mod)
    assert _run_killers(me, killers) is not None, f"mutant {mid} survived"


@pytest.mark.parametrize("mid", sorted(MUT4))
def test_a_no_op_edit_of_each_run4_mutant_site_survives_every_killer(mid, monkeypatch):
    file, old, new, killers = MUT4[mid]
    mod = _mutant(file, old, old)
    me = sys.modules[__name__]
    monkeypatch.setattr(me, _GLOBAL_OF[file], mod)
    assert _run_killers(me, killers) is None
