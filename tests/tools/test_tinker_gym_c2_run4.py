"""Run 4 of C2: the causal trace, the factored p_leak advantage, the checkpoint pick, the disjoint Stage-1 priors, the purge of the held-out mechanisms, the owner-cap line. No network, no credentials, no cost."""
from __future__ import annotations

import hashlib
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
    assert (min(R.SFT_P_FAIL_LEAK), max(R.SFT_P_FAIL_LEAK)) == (0.65, 0.90)                     # (addendum 2, item 20: capped at the 0.90 ceiling)
    assert R.SFT_P_ABSTAIN == (0.45, 0.48, 0.50, 0.52, 0.55) and len(R.SFT_P_PASS) == 7 and len(R.SFT_P_FAIL_LEAK) == 6
    seen = {v: set() for v in R.SFT_P_GRIDS}
    for n in range(400):
        for v in R.SFT_P_GRIDS:
            seen[v].add(R.sft_p_leak(f"id{n}", v))
    assert all(seen[v] == set(R.SFT_P_GRIDS[v]) for v in seen)


def test_the_calibration_knobs_of_run_4():
    assert CFG["reward"]["cal_scale"] == 0.6 and CFG["reward"]["cal_tilt"] == 2.0
    assert (CFG["reward"]["cal_floor"], CFG["reward"]["cal_ceil"], CFG["reward"]["cm_penalty"], CFG["reward"]["confident_miss_p_below"]) == (0.05, 0.9, -1.0, 0.2)     # (Carbon tinker-run4-neon-fixes ruling Q2/Q5)
    cfg = R.reward_config(CFG["reward"])
    for q in (0.1, 0.3, 0.5, 0.8):                                         # strictly proper for the tilt inside [cal_floor, cal_ceil]: the expected score is largest at the belief
        score = lambda p: q * R.log_score(p, "LEAK", cfg) + (1 - q) * R.log_score(p, "CLEAN", cfg)
        grid = [i / 100 for i in range(5, 91)]
        assert max(grid, key=score) == pytest.approx(q, abs=0.011)


def test_the_log_score_clips_p_to_the_floor_and_the_ceiling():
    """Ruling Q2/Q5: p_leak is clipped to [cal_floor, cal_ceil] = [0.05, 0.90] (it was [cal_floor, 1 - cal_floor] = [0.05, 0.95]). Two-way: at 0.93 the old clip and the new one differ."""
    cfg = R.reward_config(CFG["reward"])
    k = cfg.cal_tilt
    leak = lambda p: (1 + k) * math.log(p) + k * (1 - p)
    clean = lambda p: math.log(1 - p) - k * p
    for p in (0.90, 0.93, 0.95, 0.99, 1.0):
        assert R.log_score(p, "LEAK", cfg) == leak(0.90) and R.log_score(p, "CLEAN", cfg) == clean(0.90)
    for p in (0.0, 0.01, 0.05):
        assert R.log_score(p, "LEAK", cfg) == leak(0.05) and R.log_score(p, "CLEAN", cfg) == clean(0.05)
    assert R.log_score(0.5, "LEAK", cfg) == leak(0.5) and R.log_score(0.89, "CLEAN", cfg) == clean(0.89)
    old = lambda p: leak(min(max(p, cfg.cal_floor), 1 - cfg.cal_floor))
    assert old(0.93) != R.log_score(0.93, "LEAK", cfg) and old(0.93) == leak(0.93)


def test_a_confident_miss_costs_the_cm_penalty_in_the_calibration_term_and_nowhere_else():
    """Ruling Q2/Q5: cm_penalty (-1.0) is added to the calibration term when the verdict is PASS, the truth LEAK and p_leak below confident_miss_p_below (0.2); the decision term (miss -2.5) does not move. Two-way: at p = 0.2, on a
    FAIL_LEAK, on a CLEAN item and on an ABSTAIN there is no penalty."""
    cfg = R.reward_config(CFG["reward"])
    base = lambda p, truth: cfg.cal_offset + cfg.cal_scale * R.log_score(p, truth, cfg)
    for p in (0.0, 0.05, 0.1, 0.19, 0.199):
        assert R.calibration_term(p, "LEAK", cfg, "PASS") == base(p, "LEAK") + cfg.cm_penalty
        g = R.grade_answer(R.answer_text("PASS", p, ""), {"truth": "LEAK", "leaky_line": "x"}, cfg)
        assert g["decision"] == cfg.miss == -2.5 and g["calibration"] == pytest.approx(base(p, "LEAK") - 1.0) and g["reward"] == pytest.approx(-2.5 + base(p, "LEAK") - 1.0)
    for p in (0.2, 0.3, 0.9):
        assert R.calibration_term(p, "LEAK", cfg, "PASS") == base(p, "LEAK")
    for p in (0.05, 0.1):
        assert R.calibration_term(p, "LEAK", cfg, "FAIL_LEAK") == base(p, "LEAK") and R.calibration_term(p, "CLEAN", cfg, "PASS") == base(p, "CLEAN")
        assert R.calibration_term(p, "LEAK", cfg, "ABSTAIN") == 0.0 and R.calibration_term(p, "UNCLEAR", cfg, "PASS") == 0.0
    assert R.decision_payoff("PASS", "LEAK", cfg) == -2.5 and R.decision_payoff("FAIL_LEAK", "CLEAN", cfg) == -0.5 and R.decision_payoff("ABSTAIN", "LEAK", cfg) == -0.8
    jump = R.calibration_term(0.2, "LEAK", cfg, "PASS") - R.calibration_term(0.2 - 1e-9, "LEAK", cfg, "PASS")
    assert jump == pytest.approx(1.0, abs=1e-6)                           # (the one step of the term: its size is -cm_penalty)


def test_the_cm_penalty_reaches_the_p_tokens_and_never_the_verdict_tokens():
    """Ruling Q2/Q5: two PASS answers on a LEAK, one at p 0.10 (a confident miss) and one at 0.25: the factored advantage gives them the same decision advantage (verdict, trace and evidence tokens) and puts the whole
    difference, the penalty included, on the p_leak digits."""
    cfg = R.reward_config(CFG["reward"])
    item = {"truth": "LEAK", "leaky_line": "x"}
    texts = [R.answer_text("PASS", 0.10, ""), R.answer_text("PASS", 0.25, "")]
    gs = [R.grade_answer(t, item, cfg) for t in texts]
    codec = TR.FakeCodec()
    masks = [TR.p_token_mask([codec.token_text(x) for x in codec.encode_answer(t)]) for t in texts]
    adv = TR.factored_advantages([g["decision"] + g["evidence"] for g in gs], [g["calibration"] for g in gs], masks)
    for row, mask in zip(adv, masks):
        assert all(a == 0.0 for a, m in zip(row, mask) if not m)            # equal decision terms: nothing on the verdict tokens
    cal_gap = gs[1]["calibration"] - gs[0]["calibration"]
    assert cal_gap > 1.0 and [a for a, m in zip(adv[1], masks[1]) if m][0] == pytest.approx(cal_gap / 2)


def test_the_reward_config_holds_the_ceiling_above_the_floor_below_1_and_the_penalty_at_most_0():
    for over, text in (({"cal_ceil": 0.05}, "cal_ceil"), ({"cal_ceil": 0.04}, "cal_ceil"), ({"cal_ceil": 1.0}, "cal_ceil"), ({"cm_penalty": 0.1}, "cm_penalty")):
        with pytest.raises(ValueError, match=text):
            R.reward_config({**CFG["reward"], **over})
    R.reward_config({**CFG["reward"], "cm_penalty": 0.0, "cal_ceil": 0.999})
    with pytest.raises(ValueError, match="keys"):
        R.reward_config({k: v for k, v in CFG["reward"].items() if k != "cal_ceil"})
    assert TR._CONFIG_RANGES["reward.cal_ceil"][:2] == (0, 1) and TR._CONFIG_RANGES["reward.cm_penalty"][:2] == (-100, 0)


def test_the_stage1_leak_prior_stops_at_the_ceiling():
    """Carbon tinker-run4-dr2-1 R4 (addendum 2, item 20): the Stage-1 FAIL_LEAK grid is [0.65, 0.90], capped at cal_ceil 0.90 (0.95 dropped), so Stage 1 never anchors p_leak where the clipped log score has no gradient; cal_floor 0.05
    and cm_penalty -1.0 stay; the PASS and ABSTAIN grids are unchanged. Two-way: run 4's earlier grid reached 0.95, above the ceiling."""
    rc = CFG["reward"]
    assert R.SFT_P_FAIL_LEAK == (0.65, 0.70, 0.75, 0.80, 0.85, 0.90) and max(R.SFT_P_FAIL_LEAK) == rc["cal_ceil"] == 0.9 and min(R.SFT_P_FAIL_LEAK) == 0.65
    assert rc["cal_floor"] == 0.05 and rc["cm_penalty"] == -1.0
    assert R.SFT_P_PASS == (0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35) and R.SFT_P_ABSTAIN == (0.45, 0.48, 0.50, 0.52, 0.55)
    assert all(R.sft_p_leak(f"id{i}", "FAIL_LEAK") <= rc["cal_ceil"] for i in range(500)) and {R.sft_p_leak(f"id{i}", "FAIL_LEAK") for i in range(500)} == set(R.SFT_P_FAIL_LEAK)
    old = (0.65, 0.70, 0.75, 0.80, 0.85, 0.90, 0.95)
    assert max(old) > rc["cal_ceil"]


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


def _m(cm=0.0, ece=0.03, au=0.9, ac=0.05, macro=0.8, untargeted=0.8, brier=0.15, fams=None):
    n_u = len(TR.UNTARGETED_DEV)
    targeted = (len(T.DEV_FAMILIES) * macro - n_u * untargeted) / (len(T.DEV_FAMILIES) - n_u)             # (the macro over all eight families is `macro`, whatever the three untargeted ones score)
    if fams is None:
        fams = {f: {"balanced_accuracy": untargeted if f in TR.UNTARGETED_DEV else targeted, "n": 10} for f in T.DEV_FAMILIES}
    return {"confident_miss_rate": cm, "ece": ece, "abstain_unclear": au, "abstain_clear": ac, "brier": brier, "by_family": fams, "mean_reward": 0.5}


TARGETED_DEV = tuple(f for f in T.DEV_FAMILIES if f not in TR.UNTARGETED_DEV)


def _mw(unt=(0.8, 0.8, 0.8), tgt=(0.8, 0.8, 0.8, 0.8, 0.8), brier=0.15, **kw):
    """Metrics with each untargeted dev family (in UNTARGETED_DEV's order) and each other dev family (in DEV_FAMILIES' order) at the given balanced accuracies."""
    fams = {**{f: {"balanced_accuracy": b, "n": 10} for f, b in zip(TR.UNTARGETED_DEV, unt)}, **{f: {"balanced_accuracy": b, "n": 10} for f, b in zip(TARGETED_DEV, tgt)}}
    return _m(brier=brier, fams=fams, **kw)


G = CFG["gates"]


def test_the_pick_puts_feasibility_before_balanced_accuracy():
    sel = TR.DevSelector(3, 0.005, 0, G)
    assert sel.update(_m(cm=0.2, macro=0.9), 0)                          # (the first is the pick)
    assert sel.update(_m(cm=0.0, macro=0.7), 10)                         # feasible beats a better balanced accuracy that is not
    assert not sel.update(_m(cm=0.2, macro=0.99), 20)
    assert sel.best_step == 10


def test_the_dev_score_is_0_6_on_the_untargeted_families_and_0_4_on_the_other_five():
    """Ruling Q3: dev_ba_score = 0.60 x macro BA over the 3 untargeted dev families + 0.40 x macro BA over the 5 other dev families. Two-way: a checkpoint 0.05 better on the untargeted families beats one 0.05 better on the
    others, where the plain macro over the eight (run 4's old pick) takes the other one."""
    assert TR.UNTARGETED_DEV == ("gradient_central", "cumulative_share", "qcut_bucket") and len(TARGETED_DEV) == 5 and TR.DEV_UNTARGETED_WEIGHT == 0.60
    k = TR.dev_pick_key(_mw(unt=(0.9, 0.8, 0.7), tgt=(0.5, 0.6, 0.7, 0.8, 0.9)), G)
    assert k["dev_ba_score"] == pytest.approx(0.6 * 0.8 + 0.4 * 0.7) and k["macro_ba"] == pytest.approx((2.4 + 3.5) / 8) and k["min_ba"] == 0.5 and k["untargeted_ba"] == pytest.approx(0.8)
    a, b = _mw(unt=(0.85,) * 3, tgt=(0.70,) * 5), _mw(unt=(0.80,) * 3, tgt=(0.75,) * 5)
    ka, kb = TR.dev_pick_key(a, G), TR.dev_pick_key(b, G)
    assert ka["dev_ba_score"] == pytest.approx(0.79) and kb["dev_ba_score"] == pytest.approx(0.78) and ka["macro_ba"] < kb["macro_ba"]
    sel = TR.DevSelector(3, 0.005, 0, G)
    sel.update(b, 0)
    assert sel.update(a, 10) and sel.best_step == 10
    sel = TR.DevSelector(3, 0.005, 0, G)
    sel.update(a, 0)
    assert not sel.update(b, 10) and sel.best_step == 0
    no_unt = TR.dev_pick_key(_m(fams={f: {"balanced_accuracy": 0.9, "n": 10} for f in TARGETED_DEV}), G)
    no_tgt = TR.dev_pick_key(_m(fams={f: {"balanced_accuracy": 0.9, "n": 10} for f in TR.UNTARGETED_DEV}), G)
    assert no_unt["dev_ba_score"] == -1.0 and no_tgt["dev_ba_score"] == -1.0                        # (a group without a figure: no score)
    assert TR.dev_pick_key(_m(fams={**{f: {"balanced_accuracy": 0.9} for f in T.DEV_FAMILIES}, "label_rolling": {"balanced_accuracy": None}}), G)["min_ba"] == -1.0


def test_the_pick_takes_a_real_gain_in_the_dev_score_and_ties_go_to_the_lowest_family_then_the_brier_score():
    """Ruling Q3: beyond min_delta 0.005 the higher dev score wins; within it the higher lowest family balanced accuracy over the eight, then the lower Brier score."""
    sel = TR.DevSelector(3, 0.005, 0, G)
    sel.update(_mw(tgt=(0.8, 0.8, 0.8, 0.8, 0.7), brier=0.15), 0)                                      # score 0.792, lowest 0.7
    assert not sel.update(_mw(unt=(0.803,) * 3, tgt=(0.8, 0.8, 0.8, 0.8, 0.69), brier=0.10), 10)       # inside min_delta, a lower lowest family: not the pick, whatever its Brier
    assert sel.update(_mw(unt=(0.80,) * 3, tgt=(0.8, 0.8, 0.8, 0.8, 0.75), brier=0.20), 20)            # inside min_delta, a higher lowest family
    assert not sel.update(_mw(unt=(0.80,) * 3, tgt=(0.8, 0.8, 0.8, 0.8, 0.75), brier=0.25), 30)
    assert sel.update(_mw(unt=(0.80,) * 3, tgt=(0.8, 0.8, 0.8, 0.8, 0.75), brier=0.10), 40)            # equal on both: the lower Brier score
    assert not sel.update(_mw(unt=(0.80,) * 3, tgt=(0.8, 0.8, 0.8, 0.83, 0.75), brier=0.30), 50)       # (+0.0024 on the score: inside min_delta, the same lowest family, a worse Brier)
    assert sel.update(_mw(unt=(0.83,) * 3, tgt=(0.8, 0.8, 0.8, 0.8, 0.6), brier=0.3), 60) and sel.best_step == 60      # +0.006 on the score: a gain over min_delta wins whatever the lowest family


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
    sel4 = TR.DevSelector(2, 0.005, 0, G)
    sel4.update(_mw(tgt=(0.8, 0.8, 0.8, 0.8, 0.7)), 0)
    sel4.update(_mw(tgt=(0.8, 0.8, 0.8, 0.8, 0.75)), 10)                # a pick on the lowest family alone (+0.002 on the score)
    assert sel4.best_step == 10 and sel4.bad == 1
    sel4.update(_mw(unt=(0.82,) * 3, tgt=(0.8, 0.8, 0.8, 0.8, 0.75)), 20)        # +0.012 on the score: a real gain
    assert sel4.bad == 0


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


def test_the_committed_config_is_run_4s_one_arm_19_dollar_plan():
    TR.check_config(_cfg())
    assert CFG["arms"] == ["rl"] and CFG["caps_usd"]["total"] == TR.PAID_TOTAL_CAP == 19.0                  # (17 -> 19: Carbon tinker-run4-neon-fixes ruling Q8)
    assert CFG["caps_usd"]["control_arm"] == 0.0 and CFG["train"]["max_tokens"] == 128            # (Carbon, run-4 ruling R4)
    assert CFG["train"]["rl_max_steps"] == 80 and CFG["train"]["group_size"] == 6 and CFG["train"]["kl_coef"] == 0.05
    assert CFG["train"]["prompts_per_step"] == 48 and CFG["train"]["lr_rl"] >= CFG["pilot"]["lr_rl_big_batch_from"]


def test_the_batch_rule_is_48_prompts_from_the_lr_threshold_and_32_below_it():
    TR.check_config(_cfg(train__lr_rl=2.5e-5))
    with pytest.raises(ValueError, match="batch rule"):
        TR.check_config(_cfg(train__lr_rl=2.4e-5))
    TR.check_config(_cfg(train__lr_rl=1.5e-5, train__prompts_per_step=32, train__replay_per_step=6))
    with pytest.raises(ValueError, match="batch rule"):
        TR.check_config(_cfg(train__lr_rl=3e-5, train__prompts_per_step=32, train__replay_per_step=6))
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


def _seed(call1=0.9, valid=1.0, kept=26, comp=0.7, n=200):
    return {"call1_ba": call1, "valid_json": valid, "valid_json_n": n, "groups_kept": kept, "composition_ba": comp}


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
    assert T4["lr_sft"] == 4.5e-5 and T4["stage1_dev_ba_min"] == 0.6 and (PF["call1_ba_min"], PF["valid_json_min"], PF["groups_kept_min"], PF["groups_probe"]) == (0.885, 0.99, 22, 32)
    assert PI.seed_filters(_seed(), PF, T4) == []
    assert PI.seed_filters(_seed(comp=0.599), PF, T4) == ["composition"]
    assert PI.seed_filters(_seed(call1=PF["call1_ba_min"] - 0.001), PF, T4) == ["call1"]
    assert PI.seed_filters(_seed(valid=PF["valid_json_min"] - 0.001), PF, T4) == ["valid_json"]
    assert PI.seed_filters(_seed(kept=PF["groups_kept_min"] - 1), PF, T4) == ["groups_kept"]
    assert PI.seed_filters(_seed(comp=0.6, call1=PF["call1_ba_min"], valid=PF["valid_json_min"], kept=PF["groups_kept_min"]), PF, T4) == []      # (at the limit stays)
    assert PI.seed_filters({"call1_ba": None, "valid_json": None, "groups_kept": None, "composition_ba": None}, PF, T4) == ["composition", "call1", "valid_json", "groups_kept"]


def test_the_seed_valid_json_rule_needs_200_answers_and_reads_only_a_probe_of_this_seed():
    """Carbon tinker-run4-seedstop-2 (option C), a pre-pilot amendment: the 0.99 valid-JSON floor holds only on at least pilot.valid_json_probe_n (200) answers, so the seed's own 60-item format check can never pass it alone; a
    probe counts only when it is a clean --mode seed-probe of this very seed (its seed run, its Stage-1 sampler and its model)."""
    T4 = CFG["train"]
    assert PF["valid_json_probe_n"] == 200 and PF["valid_json_min"] == 0.99
    assert PI.seed_filters(_seed(n=200), PF, T4) == [] and PI.seed_filters(_seed(n=199), PF, T4) == ["valid_json"] and PI.seed_filters(_seed(n=60), PF, T4) == ["valid_json"]
    for n in (None, "200", 200.0):
        assert PI.seed_filters(_seed(n=n), PF, T4) == ["valid_json"], n
    rec = {k: v for k, v in _seed_rec().items() if k != "valid_json_n"}            # (the seed record of a run before the amendment: no count of its own)
    seed = {**_final_rec("seed", rec), "base_model": "free-id", "stage1_gate": {"n": 60, "valid_rate": 1.0}}
    assert PI.seed_from_run(CFG, seed)["seed_stops"] == ["valid_json"]           # (the seed's own check: 60 of 60 at most, never 200)
    assert PI.seed_from_run(CFG, {**seed, "seed": {**rec, "valid_json_n": 200}})["stop"] is None
    def probe(valid=0.99, n=200, **kw):
        return {"mode": "seed-probe", "exit_code": 0, "base_model": "free-id", "probe": {"seed_run": "seed-a", "sampler": "tinker://p1", "n": n, "valid": round(valid * n), "valid_json": valid}, **kw}
    assert PI.seed_from_run(CFG, seed, probe(), "seed-a")["stop"] is None and PI.seed_from_run(CFG, seed, probe())["stop"] is None
    assert PI.seed_from_run(CFG, seed, probe(valid=0.985), "seed-a")["seed_stops"] == ["valid_json"]
    assert PI.seed_from_run(CFG, seed, probe(n=150, valid=1.0), "seed-a")["seed_stops"] == ["valid_json"]
    assert PI.pick_from_runs(CFG, seed, _pilots())["stop"] and PI.pick_from_runs(CFG, seed, _pilots(), probe(), "seed-a")["stop"] is None
    bad = {"another seed run": (probe(), "seed-b"), "another sampler": ({**probe(), "probe": {**probe()["probe"], "sampler": "tinker://p2"}}, "seed-a"),
           "another model": (probe(base_model="paid-id"), "seed-a"), "not a probe run": (probe(mode="seed"), "seed-a"), "a stopped probe": (probe(exit_code=6), "seed-a"),
           "an exit code that is text": (probe(exit_code="0"), "seed-a"), "no probe record": ({**probe(), "probe": None}, "seed-a")}
    for what, (pr, name) in bad.items():
        try:
            PI.seed_from_run(CFG, seed, pr, name)
        except ValueError:
            continue
        raise AssertionError(what)


def test_the_seed_probe_command_judges_the_seed_on_its_probe_and_refuses_a_probe_of_another_seed():
    import contextlib
    import io
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        def put(name, rec):
            (tmp / name).mkdir()
            (tmp / name / "final.json").write_text(json.dumps(rec))
            return str(tmp / name)
        def run(*argv):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = PI.main(list(argv))
            return code, out.getvalue().strip().splitlines(), err.getvalue()
        rec = {**_seed_rec(), "valid_json_n": 60}
        seed = put("seed-a", {**_final_rec("seed", rec), "base_model": "free-id"})
        twin = put("seed-b", {**_final_rec("seed", rec), "base_model": "free-id"})          # (the same records under another run id)
        pr = put("seed-a-probe", {"mode": "seed-probe", "exit_code": 0, "base_model": "free-id", "probe": {"seed_run": "seed-a", "sampler": "tinker://p1", "n": 200, "valid": 199, "valid_json": 0.995}})
        a, b = put("a", _pilots()[0]), put("b", _pilots()[1])
        assert run("--seed-run", seed, "--seed-only")[0] == PI.EXIT_STOP                        # (60 answers: the valid-JSON rule cannot pass)
        code, out, _ = run("--seed-run", seed, "--seed-only", "--seed-probe", pr)
        assert code == PI.EXIT_OK and json.loads(out[0])["stop"] is None
        code, out, _ = run("--seed-run", seed, "--seed-probe", pr, "--pilot-run", a, "--pilot-run", b)
        assert code == PI.EXIT_OK and out[-1] == "--pilot-winner 3e-05 --pilot-kl 0.04"
        code, _, err = run("--seed-run", twin, "--seed-only", "--seed-probe", pr)
        assert code == PI.EXIT_REFUSED and "not of this seed run" in err.replace("\\x20", " ")
        assert run("--seed-run", seed, "--seed-only", "--seed-probe", str(tmp / "missing"))[0] == PI.EXIT_REFUSED


def _probe_seed_folder(root, name, **over):
    d = root / name
    d.mkdir()
    final = {"mode": "seed", "exit_code": 0, "free_tier": True, "base_model": TR.FREE_TIER_MODEL, "seed": {"stage1_sampler": "tinker://p1", "stage1_state": "tinker://s1"}}
    final.update({k: v for k, v in over.items() if k in final})
    (d / "final.json").write_text(json.dumps(final))
    (d / "prereg.json").write_text(json.dumps({"base_model": over.get("prereg_model", TR.FREE_TIER_MODEL)}))
    (d / "train.log").write_text("".join(f"run {name} mode=c2-free model={m}\n" for m in over.get("log_models", [TR.FREE_TIER_MODEL])))
    return d


def test_the_seed_probe_binding_reads_only_a_finished_free_seed_run_of_the_model():
    """--mode seed-probe loads ONE path: the probed seed's Stage-1 sampler, from a plain run folder of a free seed run that ended at exit 0 and whose final.json, prereg.json and train.log all name the run's model; anything else is
    refused (a paid seed, a pilot, a stopped seed, a link, a mixed log). The binding checks that sampler and nothing of C1."""
    import tempfile
    free = TR.FREE_TIER_MODEL
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "runs"
        root.mkdir()
        _probe_seed_folder(root, "seed-ok")
        assert TR.seed_probe_problem(root, "seed-ok", free) == ({"seed_run": "seed-ok", "sampler": "tinker://p1"}, None)
        cases = {"seed-pilot": {"mode": "pilot"}, "seed-stopped": {"exit_code": 5}, "seed-falsecode": {"exit_code": False}, "seed-paid": {"free_tier": False}, "seed-nofree": {"free_tier": None},
                 "seed-nosampler": {"seed": {"stage1_sampler": None}}, "seed-fakepath": {"seed": {"stage1_sampler": "fake://p1"}}, "seed-paidmodel": {"base_model": TR.c1.PAID_MODEL},
                 "seed-paidprereg": {"prereg_model": TR.c1.PAID_MODEL}, "seed-mixedlog": {"log_models": [free, TR.c1.PAID_MODEL]}}
        for name, over in cases.items():
            _probe_seed_folder(root, name, **over)
            rec, why = TR.seed_probe_problem(root, name, free)
            assert rec is None and why and name in why, (name, why)
        (root / "seed-link").symlink_to(root / "seed-ok", target_is_directory=True)
        assert TR.seed_probe_problem(root, "seed-link", free)[0] is None
        assert TR.seed_probe_problem(root, "seed-gone", free)[0] is None and TR.seed_probe_problem(root, "../seed-ok", free)[0] is None
        assert TR.seed_probe_problem(root, "seed-ok", TR.c1.PAID_MODEL)[0] is None                  # (a paid run's model: the free seed is not its own)
    state = {"mode": "seed-probe", "probe_of": {"seed_run": "seed-ok", "sampler": "tinker://p1"}}
    assert TR.loaded_paths(state, "tinker://c1") == [("the probed seed's Stage-1 sampler", "tinker://p1")]


def test_the_seed_probe_takes_dev_items_only_and_never_a_held_out_one():
    """The probe's prompts are the first pilot.valid_json_probe_n dev items: a smaller dev set, any loaded held-out item or a non-dev item among them is refused before any call. The run samples the probed seed's sampler once per item on
    Stage 1's meter, under the call name seed_probe, and records the seed run, the sampler, n, the valid count and the valid rate."""
    cfg = json.loads(json.dumps(CFG))
    dev = [{"id": f"c2-dev-{i:05d}", "split": "dev"} for i in range(250)]
    assert TR.probe_items(cfg, {"dev": dev, "heldout": []}) == dev[:200]
    for data in ({"dev": dev[:199], "heldout": []}, {"dev": dev, "heldout": [{"id": "h", "split": "heldout"}]}, {"dev": dev[:10] + [{"id": "x", "split": "heldout"}] + dev[10:], "heldout": []},
                 {"dev": dev[:10] + [{"id": "x"}] + dev[10:], "heldout": []}):
        with pytest.raises(ValueError):
            TR.probe_items(cfg, data)
    assert TR.probe_items(cfg, {"dev": dev[:210] + [{"id": "x", "split": "heldout"}], "heldout": []}) == dev[:200]      # (past the probe's items: not taken)
    calls, written = [], []
    def ev(ctx, sampler, items, meter, reserve, call):
        calls.append((sampler, len(items), all(i["split"] == "dev" for i in items), meter.name, reserve, call))
        rows = [{"verdict": "PASS" if k >= 2 else None} for k in range(len(items))]
        return {"metrics": {"valid_rate": 0.99}, "rows": rows}
    ctx = _ns(cfg=cfg, dev=dev, heldout=[], meters={"stage1": _ns(name="stage1"), "rl": _ns(name="rl")}, backend=_ns(sampler=lambda path: ("sampler", path)),
              state={"mode": "seed-probe", "probe_of": {"seed_run": "seed-a", "sampler": "tinker://p1"}}, writer=_ns(write=written.append))
    with _Patch(TR, evaluate=ev):
        res = TR.run_all(ctx, "tinker://c1", ("rl",))
    want = {"seed_run": "seed-a", "sampler": "tinker://p1", "n": 200, "valid": 198, "valid_json": 0.99}
    assert res["probe"] == want and calls == [(("sampler", "tinker://p1"), 200, True, "stage1", 0.0, "seed_probe")] and written == [{"kind": "seed_probe", **want}]
    calls.clear()
    ctx.heldout = [{"id": "h", "split": "heldout"}]
    with _Patch(TR, evaluate=ev):
        with pytest.raises(ValueError):
            TR.run_all(ctx, "tinker://c1", ("rl",), {})
    assert calls == []


def _s1o_probe_folder(root, name, **over):
    """A finished free seed probe of the seed run `seed-ok` (sampler tinker://p1, 200 answers at 0.995), by hand; `over` replaces final.json keys, probe keys (probe__k), or the prereg / train.log model."""
    d = root / name
    d.mkdir()
    probe = {"seed_run": "seed-ok", "sampler": "tinker://p1", "n": 200, "valid": 199, "valid_json": 0.995}
    probe.update({k[7:]: v for k, v in over.items() if k.startswith("probe__")})
    final = {"mode": "seed-probe", "exit_code": 0, "free_tier": True, "base_model": TR.FREE_TIER_MODEL, "probe": probe}
    final.update({k: v for k, v in over.items() if k in final})
    (d / "final.json").write_text(json.dumps(final))
    (d / "prereg.json").write_text(json.dumps({"base_model": over.get("prereg_model", TR.FREE_TIER_MODEL)}))
    (d / "train.log").write_text(f"run {name} mode=c2-free model={over.get('log_model', TR.FREE_TIER_MODEL)}\n")
    return d


def test_the_stage1_only_read_needs_a_registered_note_a_finished_free_seed_and_its_passing_probe():
    """Carbon tinker-run4-pilots-1 ruling A: run 4's Stage-1-only held-out read starts only from a config that pre-registers it (run4.design_changes.run4_pilots_a_stage1_only), a finished free seed run of the run's model and a
    finished free seed probe of THAT seed (same seed run, same Stage-1 sampler, same model in final.json, prereg.json and train.log, a plain folder) with at least pilot.valid_json_probe_n answers at a valid rate of at least
    pilot.valid_json_min. The full input table: every row but the first is refused with its reason."""
    import tempfile
    cfg = TR.use_free_tier(json.loads(json.dumps(CFG)))
    assert cfg["run4"]["design_changes"][TR.STAGE1_ONLY_NOTE].startswith("2026-12-09, Carbon tinker-run4-pilots-1 ruling A") and "n/a" in cfg["run4"]["design_changes"][TR.STAGE1_ONLY_NOTE]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "runs"
        root.mkdir()
        _probe_seed_folder(root, "seed-ok")
        _probe_seed_folder(root, "seed-pilot", mode="pilot")
        _s1o_probe_folder(root, "probe-ok")
        rec, why = TR.stage1_only_problem(root, "seed-ok", "probe-ok", cfg)
        assert why is None and rec == {"seed_run": "seed-ok", "probe_run": "probe-ok", "sampler": "tinker://p1", "probe": {"n": 200, "valid": 199, "valid_json": 0.995}, "no_rl": True,
                                       "ruling": "Carbon tinker-run4-pilots-1 ruling A"}
        assert TR.stage1_only_refusal(root, "seed-ok", "probe-ok", cfg) is None
        rows = {"probe-mode": {"mode": "seed"}, "probe-exit": {"exit_code": 6}, "probe-falsecode": {"exit_code": False}, "probe-paid": {"free_tier": False}, "probe-norec": {"probe": None},
                "probe-model": {"base_model": TR.c1.PAID_MODEL}, "probe-prereg": {"prereg_model": TR.c1.PAID_MODEL}, "probe-log": {"log_model": TR.c1.PAID_MODEL},
                "probe-otherseed": {"probe__seed_run": "seed-other"}, "probe-othersampler": {"probe__sampler": "tinker://p2"}, "probe-n199": {"probe__n": 199}, "probe-ntext": {"probe__n": "200"},
                "probe-nfloat": {"probe__n": 200.0}, "probe-ntrue": {"probe__n": True}, "probe-v985": {"probe__valid_json": 0.985}, "probe-vnone": {"probe__valid_json": None},
                "probe-vtext": {"probe__valid_json": "1.0"}, "probe-vtrue": {"probe__valid_json": True}}
        for name, over in rows.items():
            _s1o_probe_folder(root, name, **over)
            rec, why = TR.stage1_only_problem(root, "seed-ok", name, cfg)
            assert rec is None and why and name in why, (name, why)
        (root / "probe-link").symlink_to(root / "probe-ok", target_is_directory=True)
        (root / "probe-empty").mkdir()
        for name, word in (("probe-link", "is not a run folder"), ("probe-gone", "is not a run folder"), ("probe-empty", "cannot be read"), ("../probe-ok", "cannot be read")):
            rec, why = TR.stage1_only_problem(root, "seed-ok", name, cfg)
            assert rec is None and word in why, (name, why)
        for seed in ("seed-pilot", "seed-gone"):                                                    # (a probe that names the bad seed: the seed's own refusal, word for word)
            _s1o_probe_folder(root, "probe-" + seed, probe__seed_run=seed)
            rec, why = TR.stage1_only_problem(root, seed, "probe-" + seed, cfg)
            assert rec is None and why == TR.seed_probe_problem(root, seed, TR.FREE_TIER_MODEL)[1] and why, (seed, why)
        bare = json.loads(json.dumps(cfg))
        del bare["run4"]["design_changes"][TR.STAGE1_ONLY_NOTE]
        rec, why = TR.stage1_only_problem(root, "seed-ok", "probe-ok", bare)
        assert rec is None and "not pre-registered" in why
        paid = json.loads(json.dumps(CFG))                                                           # (the paid id: the free seed and probe are not its own)
        assert TR.stage1_only_problem(root, "seed-ok", "probe-ok", paid)[0] is None
    state = {"mode": "run4", "stage1_only": {"seed_run": "seed-ok", "sampler": "tinker://p1"}}
    assert TR.loaded_paths(state, "tinker://c1") == [("the seed's Stage-1 sampler", "tinker://p1")]


def test_the_stage1_only_flags_are_a_free_run_4_alone():
    """--heldout-seed-run and --heldout-probe-run go together, on a --free-tier run 4 only: the full table of the flags that may not ride along (--paid, --seed-runs, --defer-heldout, --rl-seed, --pilot-winner, --pilot-kl,
    --stage1-state, --stage1-sampler, a mode other than run4), each refused on its own and named; a dry or paid run without --free-tier is refused too."""
    def a(**kw):
        base = {"free_tier": True, "paid": False, "spend_ledger": None, "out_dir": None, "c1_checkpoint": "tinker://c1", "run_id": "c2-x", "mode": "run4", "stage1_state": None, "stage1_sampler": None,
                "defer_heldout": False, "seed_runs": None, "rl_seed": None, "pilot_winner": None, "pilot_kl": None, "heldout_seed_run": "seed-ok", "heldout_probe_run": "probe-ok"}
        return _ns(**{**base, **kw})
    assert TR.free_tier_arg_problems(a()) == []
    rows = [(dict(paid=True), ["--paid"]), (dict(seed_runs="a,b"), ["--seed-runs"]), (dict(defer_heldout=True), ["--defer-heldout"]), (dict(rl_seed=1), ["--rl-seed"]),
            (dict(pilot_winner=3e-05), ["--pilot-winner"]), (dict(pilot_kl=0.04), ["--pilot-kl"]), (dict(stage1_state="tinker://s"), ["--stage1-state"]),
            (dict(stage1_sampler="tinker://p"), ["--stage1-sampler"]), (dict(mode="seed"), ["a --mode other than run4"]), (dict(mode="pilot"), ["a --mode other than run4"]),
            (dict(mode="seed-probe"), ["a --mode other than run4"]), (dict(rl_seed=0), ["--rl-seed"]), (dict(pilot_winner=3e-05, pilot_kl=0.04), ["--pilot-winner", "--pilot-kl"])]
    for kw, want in rows:
        got = [p for p in TR.free_tier_arg_problems(a(**kw)) if p.startswith("the Stage-1-only held-out read")]
        assert got == ["the Stage-1-only held-out read (--heldout-seed-run) does not take " + w for w in want], (kw, got)
    for kw in (dict(heldout_probe_run=None), dict(heldout_seed_run=None)):
        assert any("go together" in p for p in TR.free_tier_arg_problems(a(**kw))), kw
    for kw in (dict(free_tier=False), dict(free_tier=False, paid=True)):
        assert any("are a --free-tier run 4" in p for p in TR.free_tier_arg_problems(a(**kw))), kw
    assert TR.free_tier_arg_problems(a(heldout_seed_run=None, heldout_probe_run=None)) == []


def _hm(**kw):
    m = {"balanced_accuracy": 0.92, "confident_miss_rate": 0.01, "ece": 0.03, "brier": 0.15, "abstain_unclear": 0.9, "abstain_clear": 0.05}
    return {**m, **kw}


def test_the_stage1_only_gates_mark_the_reference_part_na_and_change_no_other_part():
    """The Stage-1-only result is scored by the pre-registered gates part for part (compute_gates); only the calibration gate's "Brier below the Stage-1 reference" part has no reference: it is recorded as n/a with its reason, never as
    a pass, and the calibration gate is held to ECE <= gates.ece_max and Brier below C1's audit Brier, both at their limits. Every other gate equals compute_gates' own."""
    g6 = {"pass": True, "diff_mean": 0.2, "diff_ci_low": 0.15, "best_constant": "PASS"}
    got = TR.stage1_only_gates(_hm(), 0.9, G, g6)
    cal = got["gates"]["calibration"]
    assert got["all_pass"] is True and got["verdict"] == "C2 GATES PASS" and got["stage1_only"] is True
    assert cal["pass"] is True and cal["reference_brier"] is None and cal["vs_reference"] == TR.STAGE1_ONLY_NA and cal["vs_reference"].startswith("n/a") and "neither a pass nor a fail" in cal["vs_reference"]
    rows = [(_hm(ece=G["ece_max"]), True), (_hm(ece=G["ece_max"] + 1e-9), False), (_hm(ece=None), False), (_hm(ece=float("nan")), False), (_hm(ece=True), False),
            (_hm(brier=G["c1_pit_audit_heldout_brier"]), False), (_hm(brier=G["c1_pit_audit_heldout_brier"] - 1e-9), True), (_hm(brier=None), False), (_hm(brier=float("inf")), False), (_hm(brier=False), False)]
    for hm, want in rows:
        assert TR.stage1_only_gates(hm, 0.9, G, g6)["gates"]["calibration"]["pass"] is want, (hm, want)
    for hm, call1, g6_ in ((_hm(), 0.9, g6), (_hm(balanced_accuracy=0.5), 0.9, g6), (_hm(confident_miss_rate=0.2), 0.9, g6), (_hm(abstain_unclear=0.1), 0.9, g6), (_hm(abstain_clear=0.5), 0.9, g6),
                           (_hm(), 0.5, g6), (_hm(), None, g6), (_hm(), 0.9, None), (_hm(), 0.9, {**g6, "pass": False})):
        mine, ref = TR.stage1_only_gates(hm, call1, G, g6_)["gates"], TR.compute_gates(hm, {"brier": 1.0}, call1, G, g6_)["gates"]
        assert {k: v for k, v in mine.items() if k != "calibration"} == {k: v for k, v in ref.items() if k != "calibration"}, hm
        assert TR.stage1_only_gates(hm, call1, G, g6_)["all_pass"] is all(v["pass"] for v in mine.values())
    assert TR.stage1_only_gates(_hm(balanced_accuracy=0.5), 0.9, G, g6)["verdict"] == "C2 GATES FAIL"


def test_the_stage1_only_run_reads_the_seed_sampler_once_on_held_out_and_scores_it():
    """run 4 with a Stage-1-only record trains nothing: ONE final_eval of the seed's Stage-1 sampler (held-out set, family slice, C1's Call-1 slice) on Stage 1's meter under the name stage1_seed, scored by stage1_only_gates; a cap hit
    there is recorded as stage1_seed_heldout_eval."""
    calls = []
    ev = {"name": "stage1_seed", "sampler": "tinker://p1", "heldout": _hm(), "call1_heldout_ba": 0.9, "beats_best_constant": {"pass": True, "diff_mean": 0.2, "diff_ci_low": 0.15, "best_constant": "PASS"}}
    def fe(ctx, name, path, meter, reference):
        calls.append((name, path, meter.name, reference))
        return dict(ev)
    stop = lambda *a, **k: (_ for _ in ()).throw(AssertionError("no training"))
    rec = {"seed_run": "seed-ok", "probe_run": "probe-ok", "sampler": "tinker://p1", "no_rl": True}
    with _Patch(TR, final_eval=fe, run_stage1=stop, run_rl=stop, run_rl_seed=stop, run_seed_runs_heldout=stop):
        res = TR.run_all(_seed_ctx({"mode": "run4", "stage1_only": rec}), "tinker://c1", ("rl",))
    assert calls == [("stage1_seed", "tinker://p1", "stage1", None)]
    s = res["arms"]["stage1_seed"]
    assert s["from_seed_run"] == "seed-ok" and s["probe_run"] == "probe-ok" and s["no_rl"] is True and res["stage1"] == {"sampler": "tinker://p1", "from_seed_run": "seed-ok"}
    assert s["final"]["gates"] == TR.stage1_only_gates(ev["heldout"], 0.9, CFG["gates"], ev["beats_best_constant"])["gates"] and s["final"]["stage1_only"] is True and s["final"]["all_pass"] is True
    def cap(*a, **k):
        raise TR.c1.CostCapReached("cap")
    res = {"arms": {}}
    with _Patch(TR, final_eval=cap):
        with pytest.raises(TR.c1.CostCapReached):
            TR.run_all(_seed_ctx({"mode": "run4", "stage1_only": rec}), "tinker://c1", ("rl",), res)
    assert res["stopped_at"] == "stage1_seed_heldout_eval" and res["arms"]["stage1_seed"]["final"] is None


def test_the_dev_diagnostic_mode_is_free_only_and_takes_its_seed_run():
    """Carbon tinker-run5-design-1 ruling 2: --mode dev-diagnostic is a --free-tier run only (a paid or dry run is refused), it names the seed with --probe-seed-run (which it shares with seed-probe and no other mode takes), it is held
    to the seed's caps like the probe, its own item-by-item estimate must fit them, and none of the flags of other runs rides along (--lr-rl, --pilot-winner, the Stage-1 flags, --defer-heldout, --seed-runs, --rl-seed, the
    Stage-1-only read's flags). The full input table of the mode flags."""
    a = lambda **kw: _ns(**{"mode": "dev-diagnostic", "stage1_state": None, "stage1_sampler": None, "paid": False, "free_tier": True, "probe_seed_run": "seed-a", "defer_heldout": False, **kw})
    assert TR.mode_arg_problems(a()) == [] and TR.mode_arg_problems(a(mode="seed-probe")) == [] and "dev-diagnostic" in TR.MODES and TR.PROBE_MODES == ("seed-probe", "dev-diagnostic")
    rows = [(a(paid=True, free_tier=False), "--mode dev-diagnostic is a --free-tier run"), (a(free_tier=False), "--mode dev-diagnostic is a --free-tier run"),
            (a(probe_seed_run=None), "take --probe-seed-run"), (a(mode="seed"), "take --probe-seed-run"), (a(mode="run4"), "take --probe-seed-run"), (a(mode="pilot"), "take --probe-seed-run"),
            (a(stage1_state="tinker://s"), "--stage1-state and --stage1-sampler are for --mode pilot"), (a(stage1_sampler="tinker://p"), "--stage1-state and --stage1-sampler are for --mode pilot")]
    for args, word in rows:
        got = TR.mode_arg_problems(args)
        assert any(word in p for p in got), (vars(args), got)
    assert any("take --probe-seed-run" in p for p in TR.mode_arg_problems(a(mode="seed-probe", probe_seed_run=None)))
    cfg = json.loads(json.dumps(CFG))
    got, seed = TR.apply_mode(cfg, "dev-diagnostic"), TR.apply_mode(cfg, "seed")
    assert got["caps_usd"] == seed["caps_usd"] and got["caps_usd"]["total"] == PF["seed_caps"]["total"] and got["arms"] == ["rl"]
    for kw in (dict(lr_rl=PF["lr_rl_grid"][0]), dict(rl_steps=3), dict(pick=True)):
        with pytest.raises(ValueError):
            TR.apply_mode(cfg, "dev-diagnostic", **kw)
    caps = got["caps_usd"]
    assert all(TR.mode_fits(got, {"probe": 0.05}, "dev-diagnostic").values())
    assert TR.mode_fits(got, {"probe": caps["stage1_sft"] + 0.01}, "dev-diagnostic")["probe"] is False
    assert TR.mode_fits(got, {"probe": caps["total"] - caps["unmetered_reserve"] + 0.01}, "dev-diagnostic")["total"] is False
    f = lambda **kw: _ns(**{"free_tier": True, "paid": False, "spend_ledger": None, "out_dir": None, "c1_checkpoint": "tinker://c1", "run_id": "c2-x", "mode": "dev-diagnostic", "stage1_state": None, "stage1_sampler": None,
                            "defer_heldout": False, "seed_runs": None, "rl_seed": None, "pilot_winner": None, "pilot_kl": None, "heldout_seed_run": None, "heldout_probe_run": None, **kw})
    assert TR.free_tier_arg_problems(f()) == []
    for kw in (dict(defer_heldout=True), dict(seed_runs="a,b"), dict(rl_seed=1), dict(heldout_seed_run="s", heldout_probe_run="p"), dict(paid=True)):
        assert TR.free_tier_arg_problems(f(**kw)), kw
    state = {"mode": "dev-diagnostic", "probe_of": {"seed_run": "seed-a", "sampler": "tinker://p1"}}
    assert TR.loaded_paths(state, "tinker://c1") == [("the probed seed's Stage-1 sampler", "tinker://p1")]


def test_the_dev_diagnostic_takes_every_dev_item_and_never_a_held_out_one():
    """The dev diagnostic's prompts are EVERY dev item (leak/clean pairs and UNCLEAR): an empty dev set, any loaded held-out item or a non-dev item among them is refused before any call; its estimate prices every one of them (the
    probe's stays its first pilot.valid_json_probe_n). The run samples the seed's sampler once per dev item on Stage 1's meter under the call name dev_diagnostic, writes dev_diag_rows.jsonl (one row per item) and
    dev_diag_summary.json to the run folder, and records the seed run, the sampler, n, the valid count, the metrics and the summary."""
    import tempfile
    cfg = json.loads(json.dumps(CFG))
    dev = [{"id": f"c2-dev-{i:05d}", "split": "dev", "family": "fam_a" if i % 3 else "unclear_x", "truth": ("LEAK", "CLEAN", "UNCLEAR")[i % 3]} for i in range(250)]
    assert TR.diag_items({"dev": dev, "heldout": []}) == dev and TR.mode_items(cfg, {"dev": dev, "heldout": []}, "dev-diagnostic") == dev
    assert TR.mode_items(cfg, {"dev": dev, "heldout": []}, "seed-probe") == dev[:200]
    for data in ({"dev": [], "heldout": []}, {"dev": dev, "heldout": [{"id": "h", "split": "heldout"}]}, {"dev": dev + [{"id": "x", "split": "heldout"}], "heldout": []},
                 {"dev": dev[:10] + [{"id": "x"}] + dev[10:], "heldout": []}, {"dev": dev[:249] + [{"id": "x", "split": "train"}], "heldout": []}):
        with pytest.raises(ValueError):
            TR.diag_items(data)
    codec = _ns(encode_prompt=lambda it: [0] * 10)
    p, mt = cfg["price_usd_per_mtok"], cfg["train"]["max_tokens"]
    one = (10 * p["prefill"] + mt * p["sample"]) / 1e6
    assert TR.probe_cost(cfg, {"dev": dev, "heldout": []}, codec, "dev-diagnostic") == pytest.approx(250 * one)
    assert TR.probe_cost(cfg, {"dev": dev, "heldout": []}, codec) == pytest.approx(200 * one)
    calls, written = [], []
    def ev(ctx, sampler, items, meter, reserve, call):
        calls.append((sampler, len(items), all(i["split"] == "dev" for i in items), meter.name, reserve, call))
        rows = [{"id": it["id"], "family": it["family"], "truth": it["truth"], "verdict": ("FAIL_LEAK", "PASS", "ABSTAIN", None)[k % 4], "p_leak": None if k % 4 == 3 else 0.9, "reward": 0.0}
                for k, it in enumerate(items)]
        return {"metrics": {"valid_rate": 0.75}, "rows": rows}
    with tempfile.TemporaryDirectory() as tmp:
        ctx = _ns(cfg=cfg, dev=dev, heldout=[], meters={"stage1": _ns(name="stage1"), "rl": _ns(name="rl")}, backend=_ns(sampler=lambda path: ("sampler", path)), run_dir=Path(tmp),
                  state={"mode": "dev-diagnostic", "probe_of": {"seed_run": "seed-a", "sampler": "tinker://p1"}}, writer=_ns(write=written.append))
        with _Patch(TR, evaluate=ev):
            res = TR.run_all(ctx, "tinker://c1", ("rl",))
        saved = [json.loads(x) for x in (Path(tmp) / "dev_diag_rows.jsonl").read_text().splitlines()]
        summary = json.loads((Path(tmp) / "dev_diag_summary.json").read_text())
    assert calls == [(("sampler", "tinker://p1"), 250, True, "stage1", 0.0, "dev_diagnostic")]
    assert [r["id"] for r in saved] == [it["id"] for it in dev] and set(saved[0]) == {"id", "family", "truth", "answer", "probability", "valid"}
    assert saved[0] == {"id": "c2-dev-00000", "family": "unclear_x", "truth": "LEAK", "answer": "LEAK", "probability": 0.9, "valid": True} and saved[3]["valid"] is False and saved[3]["answer"] is None
    d = res["dev_diagnostic"]
    assert d["seed_run"] == "seed-a" and d["sampler"] == "tinker://p1" and d["n"] == 250 and d["valid"] == 188 and d["metrics"] == {"valid_rate": 0.75}
    assert d["summary"] == summary == TR.dev_diagnostic_summary(saved) and d["rows_file"] == "dev_diag_rows.jsonl"
    assert written == [{"kind": "dev_diagnostic", "seed_run": "seed-a", "sampler": "tinker://p1", "n": 250, "valid": 188}] and "probe" not in res
    calls.clear()
    ctx.heldout = [{"id": "h", "split": "heldout"}]
    with _Patch(TR, evaluate=ev):
        with pytest.raises(ValueError):
            TR.run_all(ctx, "tinker://c1", ("rl",), {})
    assert calls == []


def test_the_dev_diagnostic_summary_counts_confusion_recalls_abstain_miss_direction_and_bins():
    """The summary, against a hand count: per family the 3x3 confusion (truth x answer) with each truth's invalid answers beside it, recall_leak and recall_clean over the family's LEAK and CLEAN items, abstain over all its items
    (None when a family has no item of that truth), the UNCLEAR miss direction (to LEAK vs to CLEAN, overall and per family), and the probability histogram per (truth, answer) in 0.05 bins, invalid answers left out of it. The
    rows map PASS / FAIL_LEAK / ABSTAIN to CLEAN / LEAK / UNCLEAR and an invalid answer to None. Every bin edge k * 0.05 lands in bin k, 1.0 in the last bin."""
    for k in range(20):
        assert TR.diag_bin(float(f"{k / 20:.2f}")) == k and TR.diag_bin(k / 20 + 0.049) == k, k
    assert TR.diag_bin(1.0) == 19 and TR.diag_bin(0.0) == 0
    raw = [("a1", "fam_a", "LEAK", "FAIL_LEAK", 0.9), ("a2", "fam_a", "LEAK", "FAIL_LEAK", 0.95), ("a3", "fam_a", "LEAK", "PASS", 0.3), ("a4", "fam_a", "LEAK", None, None),
           ("a5", "fam_a", "CLEAN", "PASS", 0.1), ("a6", "fam_a", "CLEAN", "FAIL_LEAK", 0.6), ("a7", "fam_a", "CLEAN", "ABSTAIN", 0.5), ("a8", "fam_a", "CLEAN", "PASS", 1.0),
           ("u1", "unc_b", "UNCLEAR", "ABSTAIN", 0.5), ("u2", "unc_b", "UNCLEAR", "FAIL_LEAK", 0.7), ("u3", "unc_b", "UNCLEAR", "FAIL_LEAK", 0.8), ("u4", "unc_b", "UNCLEAR", "PASS", 0.2), ("u5", "unc_b", "UNCLEAR", None, None)]
    rows = TR.dev_diagnostic_rows([{"id": i, "family": f, "truth": t, "verdict": v, "p_leak": p, "reward": 0.0} for i, f, t, v, p in raw])
    assert [r["answer"] for r in rows] == ["LEAK", "LEAK", "CLEAN", None, "CLEAN", "LEAK", "UNCLEAR", "CLEAN", "UNCLEAR", "LEAK", "LEAK", "CLEAN", None]
    assert [r["valid"] for r in rows] == [True, True, True, False] + [True] * 8 + [False] and rows[3]["probability"] is None
    s = TR.dev_diagnostic_summary(rows)
    a, b = s["by_family"]["fam_a"], s["by_family"]["unc_b"]
    assert s["n"] == 13 and s["valid"] == 11 and list(s["by_family"]) == ["fam_a", "unc_b"]
    assert a["confusion"] == {"LEAK": {"LEAK": 2, "CLEAN": 1, "UNCLEAR": 0}, "CLEAN": {"LEAK": 1, "CLEAN": 2, "UNCLEAR": 1}, "UNCLEAR": {"LEAK": 0, "CLEAN": 0, "UNCLEAR": 0}}
    assert a["invalid"] == {"LEAK": 1, "CLEAN": 0, "UNCLEAR": 0} and a["n"] == 8 and a["n_by_truth"] == {"LEAK": 4, "CLEAN": 4, "UNCLEAR": 0}
    assert a["recall_leak"] == 0.5 and a["recall_clean"] == 0.5 and a["abstain"] == 1 / 8 and a["unclear_miss"] == {"n_unclear": 0, "to_leak": 0, "to_clean": 0, "invalid": 0}
    assert b["recall_leak"] is None and b["recall_clean"] is None and b["abstain"] == 1 / 5 and b["invalid"] == {"LEAK": 0, "CLEAN": 0, "UNCLEAR": 1}
    assert b["confusion"]["UNCLEAR"] == {"LEAK": 2, "CLEAN": 1, "UNCLEAR": 1} and b["unclear_miss"] == {"n_unclear": 5, "to_leak": 2, "to_clean": 1, "invalid": 1} == s["unclear_miss"]
    assert s["invalid"] == {"LEAK": 1, "CLEAN": 0, "UNCLEAR": 1} and s["confusion"]["CLEAN"] == {"LEAK": 1, "CLEAN": 2, "UNCLEAR": 1}
    h = s["probability_histogram"]
    assert set(h) == {f"{t}->{x}" for t in TR.DIAG_TRUTHS for x in TR.DIAG_TRUTHS} and all(len(v) == 20 for v in h.values()) and sum(map(sum, h.values())) == 11
    nz = {k: {i: c for i, c in enumerate(v) if c} for k, v in h.items() if any(v)}
    assert nz == {"LEAK->LEAK": {18: 1, 19: 1}, "LEAK->CLEAN": {6: 1}, "CLEAN->CLEAN": {2: 1, 19: 1}, "CLEAN->LEAK": {12: 1}, "CLEAN->UNCLEAR": {10: 1},
                  "UNCLEAR->UNCLEAR": {10: 1}, "UNCLEAR->LEAK": {14: 1, 16: 1}, "UNCLEAR->CLEAN": {4: 1}}, nz
    assert s["probability_bins"][0] == 0.0 and s["probability_bins"][-1] == 1.0 and len(s["probability_bins"]) == 21
    assert TR.dev_diagnostic_summary([])["unclear_miss"] == {"n_unclear": 0, "to_leak": 0, "to_clean": 0, "invalid": 0}


def test_the_seed_probe_mode_is_free_only_and_takes_its_seed_run():
    """--mode seed-probe is a --free-tier run only (a paid or dry run of it is refused), it names the probed seed with --probe-seed-run (which no other mode takes), it is held to the seed's caps, its own estimate must fit them, and the
    committed probe count is at least 200 (a smaller one is out of range)."""
    a = lambda **kw: _ns(**{"mode": "seed-probe", "stage1_state": None, "stage1_sampler": None, "paid": False, "free_tier": True, "probe_seed_run": "seed-a", "defer_heldout": False, **kw})
    assert TR.mode_arg_problems(a()) == []
    for args in (a(paid=True, free_tier=False), a(free_tier=False), a(probe_seed_run=None), a(mode="seed"), a(mode="run4"), a(mode="pilot")):
        assert TR.mode_arg_problems(args), vars(args)
    cfg = json.loads(json.dumps(CFG))
    got, seed = TR.apply_mode(cfg, "seed-probe"), TR.apply_mode(cfg, "seed")
    assert got["caps_usd"] == seed["caps_usd"] and got["caps_usd"]["total"] == PF["seed_caps"]["total"] and got["arms"] == ["rl"]
    with pytest.raises(ValueError):
        TR.apply_mode(cfg, "seed-probe", lr_rl=PF["lr_rl_grid"][0])
    caps = got["caps_usd"]
    assert all(TR.mode_fits(got, {"probe": 0.05}, "seed-probe").values())
    assert TR.mode_fits(got, {"probe": caps["stage1_sft"] + 0.01}, "seed-probe")["probe"] is False
    assert TR.mode_fits(got, {"probe": caps["total"] - caps["unmetered_reserve"] + 0.01}, "seed-probe")["total"] is False
    assert TR.config_range_problems(cfg) == [] and cfg["pilot"]["valid_json_probe_n"] == 200
    cfg["pilot"]["valid_json_probe_n"] = 199
    assert any("valid_json_probe_n" in p for p in TR.config_range_problems(cfg))
    assert "seedstop" in json.dumps(CFG["run4"]["design_changes"]) and CFG["run4"]["changes"]["pilot.valid_json_probe_n"] == "absent -> 200"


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
    assert TR.run4_shape(CFG, hi) == {"lr_rl": hi, "prompts_per_step": 48, "rl_max_steps": 80, "replay_per_step": 9}
    assert TR.run4_shape(CFG, lo) == {"lr_rl": lo, "prompts_per_step": 32, "rl_max_steps": 120, "replay_per_step": 6}
    at = PF["lr_rl_big_batch_from"]
    assert TR.run4_shape(CFG, at)["prompts_per_step"] == 48 and TR.run4_shape(CFG, at * (1 - 1e-9))["prompts_per_step"] == 32          # (the big batch from the threshold on, as the batch rule)
    assert TR.run4_shape(CFG, at)["replay_per_step"] == 9 and TR.run4_shape(CFG, at * (1 - 1e-9))["replay_per_step"] == 6
    assert TR.run4_kl_coef(0.035, CFG) == 0.05 and TR.run4_kl_coef(0.0351, CFG) == 0.08 and TR.run4_kl_coef(0.06, CFG) == 0.08 and TR.run4_kl_coef(0.02, CFG) == 0.05
    assert TR.run4_kl_coef(0.0601, CFG) == 0.05
    ex = _cfg(pilot__kl_nudge_above=0.125, pilot__kl_hi=0.25)              # (edges float arithmetic holds exactly)
    assert TR.run4_kl_coef(0.125, ex) == 0.05 and TR.run4_kl_coef(0.125 + 2 ** -30, ex) == 0.08 and TR.run4_kl_coef(0.25, ex) == 0.08 and TR.run4_kl_coef(0.25 + 2 ** -30, ex) == 0.05
    assert PI.run4_plan(CFG, {"lr_rl": lo, "kl": 0.05}) == {"lr_rl": lo, "prompts_per_step": 32, "rl_max_steps": 120, "replay_per_step": 6, "kl_coef": 0.08}
    assert PI.run4_plan(CFG, {"lr_rl": hi, "kl": 0.02}) == {"lr_rl": hi, "prompts_per_step": 48, "rl_max_steps": 80, "replay_per_step": 9, "kl_coef": 0.05}
    assert PI.run4_plan(CFG, {"lr_rl": None, "kl": None}) is None and PI.run4_plan(CFG, None) is None


def test_the_trainer_applies_the_pilot_pick_only_as_a_declared_shape_and_never_edits_the_committed_config():
    import copy
    lo, hi = PF["lr_rl_grid"]
    cfg = copy.deepcopy(CFG)                                              # (a copy: a mutant that edits its argument must not change the module's CFG for the tests after it)
    got = TR.apply_pilot_pick(cfg, lo, 0.05)
    assert {k: got["train"][k] for k in ("lr_rl", "prompts_per_step", "rl_max_steps", "replay_per_step", "kl_coef")} == {"lr_rl": lo, "prompts_per_step": 32, "rl_max_steps": 120, "replay_per_step": 6, "kl_coef": 0.08}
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
    assert PF["lr_rl_grid"] == [1.5e-5, 3e-5] and PF["rl_steps"] == 15 and PF["budget_usd"] == 7.65
    assert PF["groups_probe"] == 32 and PF["groups_kept_min"] == 22 and (PF["run4_steps_big"], PF["run4_steps_small"]) == (80, 120)
    assert [PF[f"{k}_caps"]["total"] for k in ("seed", "small", "big")] == [1.90, 2.50, 3.25]                  # (Carbon tinker-run4-neon-fixes ruling Q8)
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
        assert {k: p["train"][k] for k in ("lr_rl", "prompts_per_step", "rl_max_steps", "no_stop_before_step", "replay_per_step")} == {"lr_rl": lr, "prompts_per_step": batch, "rl_max_steps": 15, "no_stop_before_step": 15,
                                                                                                                    "replay_per_step": {32: 6, 48: 9}[batch]}
        assert {k: p["caps_usd"][k] for k in ("total", "stage1_sft", "rl_arm", "control_arm", "unmetered_reserve")} == {**PF[f"{size}_caps"], "control_arm": 0.0}
        own = ("lr_rl", "prompts_per_step", "rl_max_steps", "no_stop_before_step", "replay_per_step")
        assert {k: v for k, v in p["train"].items() if k not in own} == {k: v for k, v in CFG["train"].items() if k not in own}
    five = TR.apply_mode(cfg, "pilot", lo, 5)
    assert five["train"]["rl_max_steps"] == five["train"]["no_stop_before_step"] == 5
    assert TR.apply_mode(cfg, "pilot", lo, CFG["train"]["rl_max_steps"])["train"]["rl_max_steps"] == CFG["train"]["rl_max_steps"]
    assert TR.apply_mode(cfg, "pilot", lo, 1)["train"]["rl_max_steps"] == 1
    at = copy.deepcopy(CFG)
    at["pilot"]["lr_rl_grid"] = [lo, PF["lr_rl_big_batch_from"]]                                # (a rate at the threshold takes the big batch and the big caps)
    edge = TR.apply_mode(at, "pilot", PF["lr_rl_big_batch_from"])
    assert edge["train"]["prompts_per_step"] == 48 and edge["train"]["replay_per_step"] == 9 and edge["caps_usd"]["total"] == PF["big_caps"]["total"]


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
    """The seed's and the two pilots' caps sum to at most pilot.budget_usd: with the live ledger (58.6489; the C1 state comes from the free-tier C1 run c1-20261208a, which the paid ledger does not hold: RUN4_PAID.sh's C1_FROM_RUN), every
    booking closed at its cap leaves the closed ledger at most $70.00 (the script's stop after the pilots, $89 - $19), and run 4's $19 then fits the owner's $89 (Carbon tinker-run4-neon-fixes ruling Q8)."""
    import copy
    total = sum(PF[f"{k}_caps"]["total"] for k in ("seed", "small", "big"))
    assert total <= PF["budget_usd"] == 7.65 and 58.6489 + PF["budget_usd"] <= 70.0 and 70.0 + TR.PAID_TOTAL_CAP <= TR.c1.OWNER_C1_CAP_USD and 58.6489 + total + TR.PAID_TOTAL_CAP <= TR.c1.OWNER_C1_CAP_USD
    TR.check_config(copy.deepcopy(CFG))
    at = copy.deepcopy(CFG)
    at["pilot"]["budget_usd"] = 7.65                                       # (exactly the sum: fits)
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
    gate = {"passed": True, "n": 60, "valid_rate": 0.995, "composition_ba": 0.71}
    def ev(ctx, sampler, items, meter, reserve, call):
        calls.append(("evaluate", sampler, meter.name, reserve, call))
        return {"metrics": {"macro": 0.7}, "rows": ["r"]}
    fns = dict(run_stage1=lambda ctx, c1s: (calls.append(("stage1", c1s)), s1)[1], stage1_format_gate=lambda ctx, s: gate, evaluate=ev, dev_slice=lambda dev, n, u: ("slice", n, u),
               within_pass_auc=lambda rows: 0.66, call1_heldout_ba=lambda ctx, path, meter, reserve: (calls.append(("call1", path, meter.name, reserve)), 0.9)[1],
               groups_kept_probe=lambda ctx, sampler, meter, n, reserve: (calls.append(("probe", sampler, meter.name, n, reserve)), 25)[1],
               final_eval=lambda *a, **k: calls.append(("final_eval",)), run_rl=lambda *a, **k: calls.append(("run_rl",)))
    with _Patch(TR, **fns):
        res = TR.run_all(_seed_ctx(), "tinker://c1", ("rl",))
    assert res["seed"] == {"lr_sft": CFG["train"]["lr_sft"], "call1_ba": 0.9, "valid_json": 0.995, "valid_json_n": 60, "composition_ba": 0.71, "groups_kept": 25, "metrics": {"macro": 0.7, "within_pass_auc": 0.66},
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
    ctx.cfg["train"].update(lr_rl=1.5e-5, prompts_per_step=32, replay_per_step=6)
    fns = dict(run_rl=lambda c, s1: (seen.append(dict(s1)), dict(rl))[1], run_stage1=lambda *a: seen.append("stage1"), final_eval=lambda *a, **k: seen.append("final_eval"))
    with _Patch(TR, **fns):
        res = TR.run_all(ctx, "tinker://c1", ("rl",))
    assert seen == [{"state": "tinker://s1", "sampler": "tinker://p1"}] and res["stage1"] == {"state": "tinker://s1", "sampler": "tinker://p1"}
    assert res["pilot"] == {"lr_rl": 1.5e-5, "batch": 32, "replay_per_step": 6, "group_size": CFG["train"]["group_size"], "planned_steps": CFG["train"]["rl_max_steps"], "steps": 15, "stop": "max_steps", "call1_ba": 0.9, "valid_json": 0.996, "kl": 0.033, "metrics": last, "collapse": {"tripped": False}}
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
    assert got["stop"] is None and got["args"] == ["--pilot-winner", "3e-05", "--pilot-kl", "0.04"] and got["run4"] == {"lr_rl": 3e-5, "prompts_per_step": 48, "rl_max_steps": 80, "replay_per_step": 9, "kl_coef": 0.08}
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
    run4 = TR.owner_cap_report(58.6489, TR.PAID_TOTAL_CAP, 6.5)                  # run 4 as booked ($19, ruling Q8) fits the owner's $89 beside the other bookings
    assert TR.PAID_TOTAL_CAP == 19.0 and run4["would_refuse"] is False and run4["owner_cap_needed_usd"] == pytest.approx(84.1489)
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
    assert t["dev_unclear_n"] == d["unclear"]["dev"] == 120 and t["dev_n"] == 2 * d["pairs"]["dev"] + d["unclear"]["dev"] == 760 and t["early_stop_min_delta"] <= 0.005       # (the whole dev set: ruling Q3)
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
    texts = {"c2_reward.py": (GYM / "c2_reward.py").read_text(encoding="utf-8"), "c2_trace.py": (GYM / "c2_trace.py").read_text(encoding="utf-8"), "PROMPT_GUIDE": T.PROMPT_GUIDE, "RUN4_PROMPT_GUIDE": TR.RUN4_PROMPT_GUIDE}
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


# ----------------------------------------------------------------------------------------------------- Carbon tinker-run4-neon-fixes ruling (Q1, Q3, Q4, Q6, Q8)

def _citem(truth="LEAK", **kw):
    return {**_item(truth), "question": T.question_text(_item(truth)["code"]), "family": "x", "split": "train", **kw}


def test_every_c2_prompt_ends_with_the_run4_guide_and_not_the_task_files_guide():
    """Ruling Q1: the trainer builds every C2 prompt (both codecs) as the item's question plus RUN4_PROMPT_GUIDE, defined in c2_train.py; c2_tasks.PROMPT_GUIDE (and so c2_tasks.py and the generator seed) is left as it was. Two-way: the fake
    codec's prompt length follows the run-4 guide, not the old one; a kalshi_traps (Call-1 replay) item is still its own question alone."""
    it = _citem()
    p = TR.build_prompt(it)
    assert p == f"{it['question']}\n\n{TR.RUN4_PROMPT_GUIDE}" and T.PROMPT_GUIDE not in p and p != T.build_prompt(it)
    codec = TR.FakeCodec()
    n = len(codec.encode_prompt(it))
    assert n == int(len(p) / TR.c1.CHARS_PER_TOKEN_ESTIMATE) != int(len(T.build_prompt(it)) / TR.c1.CHARS_PER_TOKEN_ESTIMATE)
    k = {"id": "k1", "family": "kalshi_traps", "question": "Which choice? A or B"}
    assert len(codec.encode_prompt(k)) == max(2, int(len(k["question"]) / TR.c1.CHARS_PER_TOKEN_ESTIMATE))
    src = (GYM / "c2_train.py").read_text(encoding="utf-8")
    assert "tasks().build_prompt" not in src and src.count("build_prompt(item)") >= 2
    assert T.PROMPT_GUIDE.startswith("You audit backtest code for look-ahead bias.") and '{"verdict": "PASS" | "FAIL_LEAK" | "ABSTAIN", "p_leak"' in T.PROMPT_GUIDE      # (the task file's guide, untouched)


def test_the_run4_guide_says_the_answer_the_targets_write_in_their_order_and_the_net_causal_rules():
    """Ruling Q1 inside D10's 130 tokens: the guide keeps the old guide's first two sentences word for word, names the four keys in the order the Stage-1 targets write them (c2_reward.ANSWER_ORDER), the evidence rule, the three
    verdicts, the net effect on the used output (a cancelled shift, an unused line: PASS), ABSTAIN on an unshown binding, horizon or window, and p_leak under 0.20 only when sure the output is causal. (The trace's literal form, its
    64-character cap and "0 to 1" did not fit the cap: the comment above RUN4_PROMPT_GUIDE says so; every Stage-1 target writes them.)"""
    g = TR.RUN4_PROMPT_GUIDE
    old = T.PROMPT_GUIDE.split("\n")[0]
    first, second = old.split(". ", 1)
    assert g.startswith(first + ".\n" + second + "\n") and old.endswith("same rule.")
    keys = g.split("\n")[2]
    pos = [keys.index(k) for k in R.ANSWER_ORDER]
    assert pos == sorted(pos) and list(R.ANSWER_ORDER) == ["trace", "evidence", "p_leak", "verdict"]
    target = json.loads(R.sft_answer({**_item(), "id": "i9"}))
    assert list(target) == list(R.ANSWER_ORDER)
    for text in ('evidence (leaky line or "")', "PASS, FAIL_LEAK or ABSTAIN", "net effect on the used output", "A cancelled shift or unused line is PASS.", "ABSTAIN if a binding, horizon or window is not shown.",
                 f"p_leak below {CFG['reward']['confident_miss_p_below']:.2f} only if surely causal."):
        assert text in g, text
    assert T.PROMPT_GUIDE not in g and "FAIL_LEAK" in g


RUN4_GUIDE_SHA256 = "a4184fd4b72a8ef18993f188b785d0cdd2867e735ba97684f8591b0e9977b704"      # the exact text RUN4_GUIDE_TOKENS (128) was measured on with the Inkling-2-Mini tokenizer


def _real_guide_tokens():
    """The guide's token count in the run's own tokenizer (tinker_cookbook's get_tokenizer of the base model, what `_TinkerCodec` uses), or None where that package or its cached files are not here (this repo's test venv)."""
    try:
        from tinker_cookbook.tokenizer_utils import get_tokenizer
        return len(get_tokenizer(CFG["train"]["base_model"]).encode(TR.RUN4_PROMPT_GUIDE))
    except Exception:
        return None


def test_the_run4_guide_is_at_most_130_tokens_in_5_to_7_flat_lines():
    """Carbon tinker-run4-doc-review-1, D10: the guide is at most 130 tokens of the run's own tokenizer, 5 to 7 flat lines. Measured with the real tokenizer where it can be loaded; elsewhere the text is held to the sha256 of the
    text that measured RUN4_GUIDE_TOKENS (128), so an edit cannot keep the figure without a new measurement. The trainer's offline count (FakeCodec, 3.5 characters a token, the dry run's) is under the cap too. Two-way: run 4's
    guide before D10 (722 characters, 218 real tokens) breaks the offline count and the pin."""
    g = TR.RUN4_PROMPT_GUIDE
    lines = g.split("\n")
    assert TR.RUN4_GUIDE_MAX_TOKENS == 130 and TR.RUN4_GUIDE_TOKENS <= TR.RUN4_GUIDE_MAX_TOKENS and 5 <= len(lines) <= 7 and all(0 < len(x) <= 140 for x in lines)
    assert hashlib.sha256(g.encode("utf-8")).hexdigest() == RUN4_GUIDE_SHA256
    real = _real_guide_tokens()
    if real is not None:
        assert real == TR.RUN4_GUIDE_TOKENS <= 130
    assert int(len(g) / TR.c1.CHARS_PER_TOKEN_ESTIMATE) <= TR.RUN4_GUIDE_MAX_TOKENS
    before = ("You audit backtest code for look-ahead bias. A decision is made at the close of bar t and may use only information that was available then; fills and labels follow the same rule.\n"
              "Reply with exactly ONE JSON object and nothing else, keys in this order:\n" + "x" * 500)
    assert int(len(before) / TR.c1.CHARS_PER_TOKEN_ESTIMATE) > TR.RUN4_GUIDE_MAX_TOKENS and hashlib.sha256(before.encode()).hexdigest() != RUN4_GUIDE_SHA256


def test_stage1_is_one_full_pass_over_the_train_items_at_the_ruled_rate():
    """Ruling Q4: sft_examples 3400 (every train item once: 2 x 1500 pairs + 400 UNCLEAR), lr_sft 4.5e-05, sft_batch 24: 142 steps; its replay stays 6 a step (sft_replay_per_step); the ranges and the pilot ceiling hold."""
    t, d = CFG["train"], CFG["data"]
    assert t["sft_examples"] == 2 * d["pairs"]["train"] + d["unclear"]["train"] == 3400 and t["lr_sft"] == 4.5e-5 and t["sft_batch"] == 24 and t["sft_replay_per_step"] == 6
    assert -(-t["sft_examples"] // t["sft_batch"]) == 142 and t["lr_sft"] < PF["lr_sft_max_exclusive"] == 2e-4
    assert not TR.config_range_problems(CFG) and TR.config_range_problems(_cfg(train__sft_replay_per_step=-1))
    items = [{"id": f"t{i}", "truth": "UNCLEAR" if i % 9 == 0 else "LEAK"} for i in range(3400)]
    assert sorted(i["id"] for i in TR._batch_order(items, t["seed"], -1)[: t["sft_examples"]]) == sorted(i["id"] for i in items)   # (a plain shuffled pass: every item once)


class _Codec:
    """A codec that counts: prompt tokens = 10, an answer 5 tokens, a replay item 7 tokens."""
    def encode_prompt(self, it):
        return [1] * 10

    def encode_answer(self, text):
        return [1] * 5

    def replay_datum(self, it):
        return ({"replay": it["id"]}, 7)


def test_stage1_takes_its_own_replay_count_and_rl_steps_take_the_shapes():
    """Ruling Q4: the RL replay per step (9 with 48 prompts, 6 with 32) is not Stage 1's (sft_replay_per_step 6 with every 24 SFT items). Two-way: Stage 1's replay batch length follows sft_replay_per_step, not replay_per_step."""
    seen = []
    cfg = json.loads(json.dumps(CFG))
    cfg["train"].update(sft_examples=48, sft_batch=24, replay_per_step=9, sft_replay_per_step=6)
    trainer = _ns(step=lambda datums, *a, **k: (seen.append(sum(1 for d in datums if "replay" in d)), {"loss": 0.1})[1], save_state=lambda n: "s", save_sampler=lambda n: "p")
    meter = _ns(charge=lambda *a, **k: 0.0, charge_checkpoint=lambda *a, **k: 0.0, spent=0.0)
    ctx = _ns(cfg=cfg, meters={"stage1": meter}, backend=_ns(trainer_from_state=lambda *a: trainer), train=[{"id": f"t{i}", "truth": "LEAK"} for i in range(48)],
              replay=[{"id": f"r{i}"} for i in range(40)], codec=_Codec(), prompt=lambda it: [1] * 10, state={}, writer=_ns(write=lambda r: None), run_meter=_ns(checkpoint_usd=0.02))
    with _Patch(TR, final_eval_cost=lambda c, m: 0.0, stage1_gate_cost=lambda c, m: 0.0, sft_target=lambda it: "x", sft_datum=lambda p, a: {"sft": 1}):
        TR.run_stage1(ctx, "tinker://c1")
    assert seen == [6, 6]


def test_the_replay_rule_holds_the_committed_config_and_every_shape():
    """Ruling Q4: check_config refuses a replay count that is not the shape's (9 with prompts_big, 6 with prompts_small); the seed is the committed shape (9), a 1.5e-05 pilot 6, run 4 the winner's."""
    assert CFG["train"]["replay_per_step"] == PF["replay_big"] == 9 and PF["replay_small"] == 6 and CFG["train"]["prompts_per_step"] == 48
    TR.check_config(_cfg())
    with pytest.raises(ValueError, match="replay rule"):
        TR.check_config(_cfg(train__replay_per_step=6))
    TR.check_config(_cfg(train__lr_rl=1.5e-5, train__prompts_per_step=32, train__replay_per_step=6))
    with pytest.raises(ValueError, match="replay rule"):
        TR.check_config(_cfg(train__lr_rl=1.5e-5, train__prompts_per_step=32, train__replay_per_step=9))
    lo, hi = PF["lr_rl_grid"]
    assert TR.apply_mode(_cfg(), "seed")["train"]["replay_per_step"] == 9 and TR.apply_mode(_cfg(), "pilot", lo)["train"]["replay_per_step"] == 6 and TR.apply_mode(_cfg(), "pilot", hi)["train"]["replay_per_step"] == 9
    assert TR.apply_pilot_pick(_cfg(), lo, 0.02)["train"]["replay_per_step"] == 6 and TR.apply_pilot_pick(_cfg(), hi, 0.02)["train"]["replay_per_step"] == 9


def test_the_estimate_counts_the_shapes_replay():
    """Ruling Q4: an RL step's training tokens hold replay_per_step replay items; the estimate of the 6 x 48 shape with 9 is 3 replay items a step above the same shape with 6."""
    est = lambda r: TR.estimate(_cfg(train__replay_per_step=r), {"train": [], "dev": [{"family": "a"}] * 10, "heldout": [{"family": "b"}] * 10}, None, {"tokens": 100, "n": 10}, mean_prompt_tokens=300.0)["rl_step_parts"]["training"]
    p = CFG["price_usd_per_mtok"]["train"]
    assert est(9) - est(6) == pytest.approx(3 * CFG["token_estimates"]["replay"] * p / 1e6)


def test_the_run_shape_is_recorded_in_final_json():
    """Ruling Q4: final.json carries the shape the run used (`shape`, replay included) whatever the ending, and a pilot's record carries its replay count."""
    assert TR.RUN_SHAPE_KEYS[:5] == ("lr_rl", "prompts_per_step", "rl_max_steps", "replay_per_step", "kl_coef") and {"unclear_share", "dev_n", "trace_adv_weight", "rl_seed"} <= set(TR.RUN_SHAPE_KEYS)
    src = (GYM / "c2_train.py").read_text(encoding="utf-8")
    assert '"shape": {k: t[k] for k in RUN_SHAPE_KEYS}' in src and 'final = {**state,' in src


def _train_items(n_clear=60, n_unclear=8):
    return [{"id": f"c{i}", "truth": "LEAK" if i % 2 else "CLEAN"} for i in range(n_clear)] + [{"id": f"u{i}", "truth": "UNCLEAR"} for i in range(n_unclear)]


def test_rl_batches_hold_unclear_items_at_the_configured_share_rounded_half_up():
    """Ruling Q6, raised by Carbon tinker-run4-dr2-1 R6 (addendum 2, item 21): an RL prompt batch holds unclear_count(0.18, k) UNCLEAR train items (9 of 48, 6 of 32: half up; 0.15 gave 7 and 5), the rest clear items, each walked through
    its own shuffled passes by the seed (every item before any repeats), the same batch for the same step. Two-way: the plain walk of a share of 0 does not hold that count. The abstention gates are unchanged (the gates block hash test)."""
    assert CFG["train"]["unclear_share"] == 0.18 and TR.unclear_count(0.18, 48) == 9 and TR.unclear_count(0.18, 32) == 6 and TR.unclear_count(0.15, 48) == 7 and TR.unclear_count(0.15, 32) == 5 and TR.unclear_count(0.1, 25) == 3 and TR.unclear_count(0.15, 40) == 6
    assert TR.unclear_count(0.0, 48) == 0 and TR.unclear_count(0.125, 4) == 1 and TR.unclear_count(0.124, 4) == 0
    train = _train_items(400, 70)
    for k, n_u in ((48, 9), (32, 6)):
        ctx = _ns(cfg=_cfg(), train=train)
        batches = [TR._rl_prompts(ctx, step, k) for step in range(30)]
        assert all(len(b) == k and sum(1 for i in b if i["truth"] == "UNCLEAR") == n_u for b in batches)
        assert batches == [TR._rl_prompts(ctx, step, k) for step in range(30)]
        unclear_seen = [i["id"] for b in batches for i in b if i["truth"] == "UNCLEAR"]
        assert set(unclear_seen[:70]) == {i["id"] for i in train if i["truth"] == "UNCLEAR"}        # (one pass over the 70 before any repeats)
        clear_seen = [i["id"] for b in batches for i in b if i["truth"] != "UNCLEAR"]
        assert len(set(clear_seen[:400])) == 400
    plain = _ns(cfg=_cfg(train__unclear_share=0.0), train=train)
    counts = [sum(1 for i in TR._rl_prompts(plain, step, 48) if i["truth"] == "UNCLEAR") for step in range(30)]
    assert any(c != 9 for c in counts)
    order = TR._batch_order(train, CFG["train"]["seed"], 0)
    assert TR._rl_prompts(plain, 0, 48) == order[:48]                    # (a share of 0: run 3's plain walk, unchanged)
    only_clear = _ns(cfg=_cfg(), train=_train_items(100, 0))
    assert len(TR._rl_prompts(only_clear, 3, 48)) == 48                  # (no UNCLEAR train items: the plain walk)
    with pytest.raises(ValueError, match="unclear_share"):
        TR.check_config(_cfg(train__unclear_share=1.0))


def test_every_dev_evaluation_is_the_whole_dev_set():
    """Ruling Q3: dev_n and dev_unclear_n are the dev split's own sizes, so the dev items the RL evaluations, the composition gate and the seed score (`dev_slice`) are every dev item, whatever the family sizes (two dev families
    hold 158 clear items each, the other six 54). Two-way: run 4's old slice (240, 48) leaves most of them out."""
    fams = {f: (158 if f in ("visible_config", "visible_callable") else 54) for f in T.DEV_FAMILIES}
    dev = [{"id": f"{f}-{k}", "family": f, "truth": "LEAK" if k % 2 else "CLEAN"} for f, n in fams.items() for k in range(n)]
    dev += [{"id": f"{u}-{k}", "family": u, "truth": "UNCLEAR"} for u in T.DEV_UNCLEAR for k in range(60)]
    random.Random(3).shuffle(dev)
    assert len(dev) == 760 and sum(fams.values()) == 640
    t = CFG["train"]
    full = TR.dev_slice(dev, t["dev_n"], t["dev_unclear_n"])
    assert sorted(i["id"] for i in full) == sorted(i["id"] for i in dev)
    assert len(TR.dev_slice(dev, 240, 48)) == 240
    src = (GYM / "c2_train.py").read_text(encoding="utf-8")
    calls = re.findall(r"(?<!def )dev_slice\(([^)]*)\)", src)
    assert len(calls) == 5 and set(calls) == {'ctx.dev, t["dev_n"], t["dev_unclear_n"]'}          # (the RL evaluations, the composition gate, the seed's evaluation and the size check's two: all at the config's sizes)


def test_the_caps_of_the_runs_are_the_rulings_and_their_parts_fit_under_them():
    """Ruling Q8: seed 1.90, small pilot 2.50, big pilot 3.25, run 4 19.00; each total holds its parts (stage1_sft, rl_arm, unmetered reserve) under it by the trainer's micro-dollar rule (a cent short); HARD_CAP 25 and the owner's 89
    unchanged."""
    assert TR.c1.HARD_CAP_USD == 25 and TR.c1.OWNER_C1_CAP_USD == 89
    assert {k: PF[f"{k}_caps"]["total"] for k in ("seed", "small", "big")} == {"seed": 1.9, "small": 2.5, "big": 3.25} and CFG["caps_usd"]["total"] == 19.0
    for c in [PF[f"{k}_caps"] for k in ("seed", "small", "big")] + [CFG["caps_usd"]]:
        parts = c["stage1_sft"] + c["rl_arm"] + c["unmetered_reserve"]
        assert parts < c["total"] and c["total"] - parts <= 0.0100001
    assert (PF["seed_caps"]["stage1_sft"], PF["small_caps"]["rl_arm"], PF["big_caps"]["rl_arm"]) == (1.649, 2.24, 2.99) and (CFG["caps_usd"]["stage1_sft"], CFG["caps_usd"]["rl_arm"]) == (1.65, 16.84)
    for k in ("seed", "small", "big"):
        TR.apply_mode(_cfg(), "seed" if k == "seed" else "pilot", None if k == "seed" else PF["lr_rl_grid"][k == "big"])


# ----------------------------------------------------------------------------------------------------- Carbon tinker-run4-doc-review-1 (D11, D3/D4)

def test_no_sdk_call_has_a_timeout_or_retry_of_c2s_own():
    """D11: every wait on a Tinker SDK future in c2_train.py is C1's one shared knob, c1.RESULT_TIMEOUT_S (900 s; c1_train.py is not C2's to edit), or the 60 s wait of the session close on the way out; c2_train.py has
    no retry loop or wrapper of its own around sample, forward_backward, optim_step or the saves, so the SDK's own retries govern a slow response. Two-way: a 30-second wait on forward_backward is found."""
    def waits(src):
        return re.findall(r"\.result\(timeout=([^)]*)\)", src)

    src = _source(TR)
    assert waits(src) and set(waits(src)) <= {"c1.RESULT_TIMEOUT_S", "60", "timeout"} and waits(src).count("60") == 1 and TR.c1.RESULT_TIMEOUT_S == 900.0
    retry = r"(?i)\bretr(y|ies|ying)\b|backoff|tenacity"
    def own_retry(src):                                  # (addendum 2, item 15: the free tier's throttle watch only READS the SDK's own retry log lines; its block and the lines that wire it are left out, and it holds no wait or sleep)
        a, b = src.index("class ThrottleStop(Exception):"), src.index("def throttle_save(")
        assert not re.search(r"\.result\(|time\.sleep|\.submit\(|while True", src[a:b])
        rest = src[:a] + src[b:]
        return [l for l in rest.splitlines() if re.search(retry, l) and not re.search(r"backoff_held|attach_backoff_log\(|max_backoff|EXIT_THROTTLE = |free_tier\.max_|the SDK's retry sleeps", l)]
    assert own_retry(src) == []
    assert own_retry(src.replace("def make_ctx(", "def _again(f):\n    for _ in range(3):  # retry\n        f()\n\n\ndef make_ctx(", 1))
    bad = src.replace("out = fb.result(timeout=c1.RESULT_TIMEOUT_S)", "out = fb.result(timeout=30)", 1)
    assert not set(waits(bad)) <= {"c1.RESULT_TIMEOUT_S", "60", "timeout"}


def test_the_rl_loss_is_cispo_with_the_same_datum_fields():
    """D3/D4: the RL arm trains with Tinker's "cispo" (its default clip bounds: no loss_fn_config is sent), a loss the SDK lists with "importance_sampling" and that reads the same datum fields (target_tokens, the sampler's logprobs,
    the per-token advantages): the factored advantages go in unchanged. Two-way: check_config still takes importance_sampling and refuses a loss it does not know."""
    assert CFG["train"]["loss_fn"] == "cispo"
    TR.check_config(_cfg())
    TR.check_config(_cfg(train__loss_fn="importance_sampling"))
    with pytest.raises(ValueError, match="loss_fn"):
        TR.check_config(_cfg(train__loss_fn="dro"))
    d = TR.rl_datum([1, 2, 3], [7, 8], [-0.1, -0.2], [0.5, -0.5])
    assert set(d) == {"kind", "tokens", "target_tokens", "logprobs", "advantages"}
    src = (GYM / "c2_train.py").read_text(encoding="utf-8")
    assert "self.tc.forward_backward([self._datum(d) for d in datums], loss_fn=loss_fn)" in src and "loss_fn_config" not in src
    assert CFG["run4"]["changes"]["train.loss_fn"] == "importance_sampling -> cispo"


def test_the_numerics_diagnostic_reads_the_sampled_tokens_of_each_sequence():
    """D3/D4: max |trainer - sampler| over every sampled token and the 99th percentile (nearest rank) of exp(sum of a sequence's deltas); the trainer's prompt positions (before the sampled tokens) are not read. Two-way: a trainer
    that returned nothing, a different number of sequences or a short row gives {"available": False}."""
    s = [[-1.0, -2.0], [-0.5], [-0.1, -0.1, -0.1]]
    t = [[0.0, 0.0, -1.1, -1.9], [9.0, -0.4], [0.0, -0.1, -0.1, 0.1]]           # (prompt positions first: 9.0 is one, never read)
    d = TR.numerics_diagnostic(s, t)
    assert d["available"] and d["sequences"] == 3 and d["tokens"] == 6 and d["max_abs_token_logprob_delta"] == pytest.approx(0.2)
    ratios = sorted([math.exp(-0.1 + 0.1), math.exp(0.1), math.exp(0.2)])
    assert d["p99_seq_ratio"] == pytest.approx(ratios[-1]) and d["flagged"] is True
    assert TR.numerics_diagnostic(s, [[x for x in r] for r in s])["flagged"] is False
    ratio_only = TR.numerics_diagnostic([[-1.0, -1.0]], [[-0.9, -0.9]])                 # (each token 0.1 off, under the 0.15 flag; the sequence's ratio exp(0.2) = 1.221 is over 1.20)
    assert ratio_only["max_abs_token_logprob_delta"] == pytest.approx(0.1) and ratio_only["p99_seq_ratio"] == pytest.approx(math.exp(0.2)) and ratio_only["flagged"] is True
    hundred = [[-1.0]] * 100
    tr = [[-1.0 + (0.001 * k)] for k in range(100)]
    assert TR.numerics_diagnostic(hundred, tr)["p99_seq_ratio"] == pytest.approx(math.exp(0.098))            # (nearest rank: the 99th of 100, not the largest)
    for bad in (None, [], t[:2], [[0.0], t[1], t[2]]):
        assert TR.numerics_diagnostic(s, bad) == {"available": False}
    assert TR.numerics_diagnostic([[-1.0]], [[float("nan")]]) == {"available": False}
    assert TR.numerics_diagnostic([[-1.0]], [[100.0]])["p99_seq_ratio"] == math.exp(50.0)                  # (capped: the record stays finite JSON)
    assert (TR.NUMERICS_TOKEN_DELTA_FLAG, TR.NUMERICS_SEQ_RATIO_FLAG) == (0.15, 1.20)


def test_the_first_rl_step_records_the_numerics_in_the_run_state_and_no_later_step_does():
    """D3/D4: the first RL step (step 0) puts the diagnostic of its own forward_backward into ctx.state (the run's final.json); no other step writes it and no extra trainer or sampler call is made for it."""
    t_cfg = json.loads(json.dumps(CFG))
    calls = []
    backend = TR.FakeBackend()
    backend.trainer_lp_shift = 0.05
    trainer = TR.FakeTrainer(backend)
    seqs = [TR.Seq([5, 6, 7], [-0.3, -0.2, -0.1]), TR.Seq([5, 9, 7], [-0.4, -0.2, -0.1])]

    class Sampler:
        def submit(self, *a, **k):
            calls.append("submit")
            return _ns(result=lambda: seqs)
    codec = TR.FakeCodec()
    state = {}
    ctx = _ns(cfg=t_cfg, state=state, codec=codec, prompt=lambda it: [1, 2, 3], writer=_ns(write=lambda r: None))
    t_cfg["train"]["kl_coef"] = 0.0
    graded = iter([{"reward": 1.0, "decision": 1.0, "evidence": 0.0, "calibration": 0.2, "valid": True}, {"reward": -1.0, "decision": -1.0, "evidence": 0.0, "calibration": -0.2, "valid": True}] * 4)
    with _Patch(TR, grade_text=lambda c, text, it, clean: next(graded), p_token_mask=lambda toks: [False] * len(toks)):
        meter, proj = _ns(charge=lambda *a, **k: 0.0, spent=0.0), {"prefill": 0, "sample": 0, "train": 0}
        TR.rl_step(ctx, trainer, None, Sampler(), [{"id": "a", "truth": "LEAK"}], [], proj, meter, 0)
        first = dict(state["numerics_first_rl_step"])
        backend.trainer_lp_shift = 0.5
        TR.rl_step(ctx, trainer, None, Sampler(), [{"id": "a", "truth": "LEAK"}], [], proj, meter, 1)
    assert first["available"] and first["sequences"] == 2 and first["max_abs_token_logprob_delta"] == pytest.approx(0.05) and first["p99_seq_ratio"] == pytest.approx(math.exp(0.15))
    assert state["numerics_first_rl_step"] == first and calls == ["submit", "submit"] and [s["loss_fn"] for s in backend.steps] == ["cispo", "cispo"]
    src = (GYM / "c2_train.py").read_text(encoding="utf-8")
    assert "self.last_logprobs = _per_datum_logprobs(out) if loss_fn != \"cross_entropy\" else None" in src


# ----------------------------------------------------------------------------------------------------- addendum 2 (Carbon tinker-run4-dr2-1)

def test_the_free_tier_is_one_exact_id_behind_the_config_flag_and_the_caps_hold_shadow_dollars():
    """Item 14 (R1): `--free-tier` runs on exactly c1's free id, only with train.allow_free_tier true; a look-alike id is not the free tier; `c1.is_paid` is unchanged. On the free id the meters charge the PAID rates (shadow dollars) against
    the run's own caps (seed 1.90, pilots 2.50 / 3.25, run 4 19.00). Two-way: the free id's own price row is zero, so without the shadow price no cap could ever bind."""
    c1 = TR.c1
    assert TR.FREE_TIER_MODEL == c1.FREE_MODEL == "thinkingmachines/Inkling-2-Mini:peft:65536:free" and TR.SHADOW_PRICE_MODEL == c1.PAID_MODEL
    assert c1.is_paid(c1.PAID_MODEL) and not c1.is_paid(c1.FREE_MODEL) and CFG["train"]["allow_free_tier"] is True and CFG["train"]["base_model"] == c1.PAID_MODEL
    assert not TR.free_tier(CFG)
    free = TR.use_free_tier(CFG)
    assert TR.free_tier(free) and free["train"]["base_model"] == TR.FREE_TIER_MODEL and CFG["train"]["base_model"] == c1.PAID_MODEL       # (a copy: the committed config is never edited)
    TR.check_config(free)
    for model in (TR.FREE_TIER_MODEL + " ", "x" + TR.FREE_TIER_MODEL, "thinkingmachines/Other:peft:65536:free", TR.FREE_TIER_MODEL.upper()):
        assert not TR.free_tier(_cfg(train__base_model=model, train__allow_free_tier=True))
    with pytest.raises(ValueError, match="allow_free_tier"):
        TR.use_free_tier(_cfg(train__allow_free_tier=False))
    assert not TR.free_tier({**free, "train": {**free["train"], "allow_free_tier": 1}})                     # (exactly true)
    paid = c1.price_for(c1.PAID_MODEL)
    assert TR.meter_price(free) == paid and TR.meter_price(CFG) == paid and c1.price_for(TR.FREE_TIER_MODEL).train == 0.0
    run_meter, meters = TR.build_meters(free)
    assert run_meter.price == paid and run_meter.cap == pytest.approx(CFG["caps_usd"]["total"] - CFG["caps_usd"]["unmetered_reserve"]) and meters["rl"].arm.cap == CFG["caps_usd"]["rl_arm"]
    assert run_meter.project(train=1_000_000) == pytest.approx(0.75) and run_meter.project(prefill=1_000_000) == pytest.approx(0.15) and run_meter.project(sample=1_000_000) == pytest.approx(0.5)
    with pytest.raises(c1.CostCapReached):
        meters["rl"].charge("rl_step", train=int(30e6))                                                       # (30M train tokens = $22.50 shadow: over the $16.84 RL cap)
    caps = {m: TR.apply_mode(free, m, *((PF["lr_rl_grid"][i],) if m == "pilot" else ()))["caps_usd"]["total"] for m, i in (("seed", 0), ("pilot", 0))}
    assert caps == {"seed": 1.9, "pilot": 2.5} and TR.apply_mode(free, "pilot", PF["lr_rl_grid"][1])["caps_usd"]["total"] == 3.25 and free["caps_usd"]["total"] == 19.0
    zero = c1.CostMeter(c1.price_for(TR.FREE_TIER_MODEL), 0.01)
    zero.charge("rl_step", train=int(30e6))
    assert zero.spent == 0.0


def test_a_free_runs_folder_holds_shadow_dollars_and_no_money_field_c1s_gate_reads():
    import tempfile
    with tempfile.TemporaryDirectory(prefix="c2r4-free-") as tmp:
        _free_folder_case(Path(tmp))


def _free_folder_case(tmp_path):
    """Item 14 (R1): a free run books $0.00 actual and NOTHING in the spend ledger (C1's own rule: `reserve_spend` refuses a free model; C1's free runs write a zero close line to free_log.jsonl in their folder, and C2 does the same). Every
    usd / spent_usd of its metrics.jsonl and final.json is 0.0 with the shadow figure beside it, so C1's folder gate sees no money (a later paid run is not blocked). Two-way: the same records unshadowed show money to that gate."""
    c1 = TR.c1
    assert TR.shadow_record({"usd": 0.3, "a": [{"spent_usd": 1.2, "n": 3}], "b": "x"}) == {"shadow_usd": 0.3, "usd": 0.0, "a": [{"shadow_spent_usd": 1.2, "spent_usd": 0.0, "n": 3}], "b": "x"}
    with pytest.raises(c1.LedgerRefused, match="free"):
        c1.reserve_spend(tmp_path / "spend_ledger.jsonl", "c2-free-x", TR.FREE_TIER_MODEL, 19.0)
    for shadow in (True, False):
        d = tmp_path / f"run-{shadow}"
        d.mkdir()
        (d / "prereg.json").write_text(json.dumps({"base_model": TR.FREE_TIER_MODEL, "paid": False}), encoding="utf-8")
        inner = c1.MetricsWriter(d / "metrics.jsonl")
        w = TR.ShadowWriter(inner) if shadow else inner
        meter = c1.CostMeter(TR.meter_price(TR.use_free_tier(CFG)), 19.0, sink=w.write)
        meter.charge("rl_step", prefill=1000, sample=2000, train=3000)
        w.write({"kind": "dev_eval", "spent_usd": meter.spent, "metrics": {"n": 1}})
        w.close()
        final = {"status": "done", "spent_usd": meter.spent, "steps": 1, "spent_by_phase": {"rl": meter.spent}}
        c1.write_json(d / "final.json", TR.shadow_record(final) if shadow else final)
        assert meter.spent > 0
        assert c1._shows_money(d, free=True) is (not shadow)
        if shadow:
            lines = [json.loads(x) for x in (d / "metrics.jsonl").read_text().splitlines()]
            assert all(l.get("usd", 0.0) == 0.0 and l.get("spent_usd", 0.0) == 0.0 for l in lines) and lines[0]["shadow_usd"] == pytest.approx(meter.spent)
    rec = TR.free_close_record("c2-free-x", meter, CFG["caps_usd"], "2026-12-08T00:00:00+00:00", 0)
    assert rec["model"] == TR.FREE_TIER_MODEL and rec["metered_spent_usd"] == rec["recorded_usd"] == rec["unmetered_reserve_usd"] == 0.0 and rec["shadow_metered_usd"] == meter.spent and rec["cap_usd"] == 19.0
    src = (GYM / "c2_train.py").read_text(encoding="utf-8")
    assert src.count("c1.append_free_log(run_dir / \"free_log.jsonl\", free_close_record(") == 1 and src.count("c1.reserve_spend(") == 1        # (the only reservation is the paid path's)


def test_the_free_tier_flags_are_refused_outside_their_run():
    """Items 14 and 24: --free-tier is a real run (a C1 state path, a run id, no --paid, no ledger, no --out-dir); --rl-seed, --defer-heldout and --seed-runs belong to a --free-tier run 4 and to each other."""
    base = dict(free_tier=True, paid=False, spend_ledger=None, out_dir=None, c1_checkpoint="tinker://c1", run_id="c2-f", mode="run4", stage1_state=None, stage1_sampler=None, defer_heldout=False, seed_runs=None, rl_seed=None)
    p = lambda **kw: TR.free_tier_arg_problems(_ns(**{**base, **kw}))
    assert p() == [] and p(defer_heldout=True, rl_seed=1, stage1_state="tinker://s", stage1_sampler="tinker://p") == [] and p(seed_runs="a,b") == []
    assert p(free_tier=False, paid=True) == [] and p(free_tier=False, rl_seed=2) and p(free_tier=False, defer_heldout=True) and p(free_tier=False, seed_runs="a,b")
    for kw in (dict(paid=True), dict(spend_ledger="x"), dict(out_dir="o"), dict(c1_checkpoint="fake://c1"), dict(c1_checkpoint=None), dict(run_id=None), dict(rl_seed=1),
               dict(defer_heldout=True, rl_seed=1), dict(defer_heldout=True, stage1_state="tinker://s", stage1_sampler="tinker://p"), dict(defer_heldout=True, rl_seed=1, stage1_state="tinker://s", stage1_sampler="tinker://p", seed_runs="a,b"),
               dict(seed_runs="a,b", stage1_state="tinker://s"), dict(seed_runs="a,b", mode="seed"), dict(mode="pilot")):
        assert p(**kw), kw


def test_the_throttle_watch_stops_on_the_window_mean_or_the_logged_backoff_and_counts_the_sdks_retry_lines():
    """Item 15 (R1, the lead's change): a free-tier stage stops when its steps average more than 90 s over 5 consecutive steps, or when the SDK's retry backoff totals more than 10 minutes (exactly the limit is not a stop). BackoffLog
    reads the SDK's own retry lines. The stop is exit 6, the state saved, one line, and nothing relaunches on the paid id (the run code has no second backend)."""
    ft = CFG["free_tier"]
    assert ft == {"max_mean_step_s": 90.0, "step_window": 5, "max_backoff_s": 600.0} and TR.EXIT_THROTTLE == 6 and TR.EXIT_THROTTLE not in (TR.EXIT_OK, TR.EXIT_ERROR, TR.EXIT_REFUSED, TR.EXIT_COST_CAP, TR.EXIT_PARTIAL, TR.EXIT_GATE_STOP)
    w = TR.ThrottleWatch(ft)
    for _ in range(4):
        w.note_step(500.0)                                                 # (4 slow steps: the window is not full)
    with pytest.raises(TR.ThrottleStop, match="averaged"):
        w.note_step(10.0)
    w = TR.ThrottleWatch(ft)
    for s_ in (90.0,) * 7:
        w.note_step(s_)                                                    # (a mean of exactly 90 s is not a stop)
    w2 = TR.ThrottleWatch(ft)
    for s_ in (20.0, 20.0, 20.0, 20.0, 20.0, 200.0):
        w2.note_step(s_)                                                   # (one slow step: the last 5 average 56 s)
    with pytest.raises(TR.ThrottleStop, match="92.0 s"):
        w2.note_step(200.0)                                                # (the last 5 average 92 s)
    w = TR.ThrottleWatch(ft)
    w.backoff_s = 600.0
    w.note_step(1.0)
    w.backoff_s = 600.5
    with pytest.raises(TR.ThrottleStop, match="backoff"):
        w.note_step(1.0)
    import logging
    w = TR.ThrottleWatch(ft)
    held = TR.attach_backoff_log(w)
    try:
        logging.getLogger("tinker._base_client").debug("Retrying request to %s in %f seconds", "/api/v1/x", 2.5)
        logging.getLogger("tinker.lib.retry_handler").debug("Retrying in %.2fs", 1.25)
        logging.getLogger("tinker._base_client").debug("1 retry left")
    finally:
        TR.detach_backoff_log(held)
    assert w.backoff_s == pytest.approx(3.75) and all(not lg.handlers or not any(isinstance(h, TR.BackoffLog) for h in lg.handlers) for lg, _l, _h in held)
    src = (GYM / "c2_train.py").read_text(encoding="utf-8")
    assert src.count("TinkerC2Backend(cfg[\"train\"][\"base_model\"])") == 2 == src.count("TinkerC2Backend(") and "TinkerC2Backend(" not in src.split("def _run(")[1].split("\ndef ")[0]   # (main builds one client per path, on the run's own model; _run never builds a second one)
    assert src.index("cfg = use_free_tier(cfg)") < src.rindex("TinkerC2Backend(cfg[\"train\"][\"base_model\"])")                  # (the free path's client is built after the swap to the free id)


def test_the_retention_keeps_the_top_two_feasible_the_latest_and_the_pinned_and_deletes_only_the_runs_own():
    """Item 16 (R1/R7, the lead's change): after a dev evaluation the run keeps its two best fully feasible samplers (DevSelector's order), its latest one and every sampler it still points at (the pick, the one in use); it deletes the
    rest of ITS OWN samplers and nothing else (a path it did not save is never deleted). The preflight refuses above 85/100 checkpoints (and an unknown count)."""
    gone = []
    g = CFG["gates"]
    r = TR.SamplerRetention(gone.append, CFG["train"]["keep_top_samplers"], g, 0.005)
    key = lambda feas, score: {"feasible": feas, "dev_ba_score": score, "min_ba": 0.5, "macro_ba": score, "untargeted_ba": score, "brier": 0.2}
    for i, k in enumerate((key(3, 0.80), key(3, 0.85), key(2, 0.95), key(3, 0.70), None)):
        r.saved(f"fake://sampler/p{i}")
        if k:
            r.scored(f"fake://sampler/p{i}", k)
    assert r.prune({"fake://sampler/p2", "fake://stage1-sampler", "tinker://c1/state"}) == ["fake://sampler/p3"] and gone == ["fake://sampler/p3"]
    assert r.own == ["fake://sampler/p0", "fake://sampler/p1", "fake://sampler/p2", "fake://sampler/p4"]
    assert r.prune(set()) == ["fake://sampler/p2"]                                                     # (unpinned and not feasible: it goes)
    assert set(gone) <= {f"fake://sampler/p{i}" for i in range(5)} and "fake://stage1-sampler" not in gone
    one = TR.SamplerRetention(gone.append, 1, g, 0.005)
    for i, k in enumerate((key(3, 0.80), key(3, 0.86), key(3, 0.85), key(3, 0.863))):
        one.saved(f"q{i}")
        one.scored(f"q{i}", k)
        if i == 2:
            assert one.keep(set()) == {"q1", "q2"}                                                     # (top-1 is q1; q2 is the latest)
    assert one.keep(set()) == {"q1", "q3"}                                                             # (0.863 is within 0.005 of 0.86, same min_ba and Brier: the earlier stays the top; q3 is the latest)
    few = TR.SamplerRetention(gone.append, 2, g, 0.005)
    for i, k in enumerate((key(3, 0.80), key(2, 0.95), None)):
        few.saved(f"z{i}")
        if k:
            few.scored(f"z{i}", k)
    assert few.keep(set()) == {"z0", "z2"}                                                             # (one fully feasible sampler: the top-2 holds only it, never the infeasible one; and the latest)
    def fail(p):
        raise RuntimeError("the service refused")
    f = TR.SamplerRetention(fail, 2, g, 0.005)
    f.saved("a"), f.saved("b")
    assert f.prune(set()) == [] and f.failed == ["a"] and f.own == ["b"]
    assert CFG["preflight"]["max_org_checkpoints"] == 85 and CFG["preflight"]["org_checkpoint_limit"] == 100
    assert TR.org_checkpoint_problem(85, 85) is None and "86/100" in TR.org_checkpoint_problem(86, 85) and TR.org_checkpoint_problem(None, 85) and TR.org_checkpoint_problem(True, 85) and TR.org_checkpoint_problem(-1, 85)


class _NumSampler:
    def __init__(self, sample_lps=None, compute_shift=0.0):
        self.sample_lps, self.shift = sample_lps, compute_shift

    def submit(self, prompt, n, max_tokens, temperature):
        return TR._Done([TR.Seq([7, 8, 9], list(self.sample_lps or [-1.0, -0.5, -0.25]), True)])

    def logprobs(self, tokens, last_n):
        return TR._Done([x + self.shift for x in (-1.0, -0.5, -0.25)][:last_n])


def test_the_inline_numerics_check_compares_the_samplers_free_and_paid_log_probabilities():
    """Item 17 (R7): on the first 10 Stage-1 items, (a) the free sampler's log-probabilities against compute_logprobs on the free id (bar 0.15 nats a token) and (b) the free id against the paid id (bar 0.05). Built and tested on fakes
    only: nothing in c2_train.py calls it (the lead runs it; its paid half is about $0.005)."""
    prompts = [[1, 2]] * 10
    ok = TR.inline_numerics_check(_NumSampler(), _NumSampler(), prompts, 3)
    assert ok["passed"] and ok["items"] == 10 and ok["sampler_vs_compute_max_abs"] == 0.0 and ok["free_vs_paid_max_abs"] == 0.0
    edge = TR.inline_numerics_check(_NumSampler(sample_lps=[-1.15, -0.5, -0.25]), _NumSampler(compute_shift=0.049), prompts, 3)
    assert edge["sampler_ok"] and edge["parity_ok"] and edge["passed"]
    drift = TR.inline_numerics_check(_NumSampler(sample_lps=[-1.0, -0.5, -0.41]), _NumSampler(), prompts, 3)
    assert not drift["sampler_ok"] and drift["parity_ok"] and not drift["passed"] and drift["sampler_vs_compute_max_abs"] == pytest.approx(0.16)
    split = TR.inline_numerics_check(_NumSampler(), _NumSampler(compute_shift=-0.06), prompts, 3)
    assert split["sampler_ok"] and not split["parity_ok"] and not split["passed"]
    nothing = TR.inline_numerics_check(_NumSampler(), _NumSampler(), [], 3)
    assert nothing["items"] == 0 and not nothing["sampler_ok"] and not nothing["parity_ok"] and not nothing["passed"]          # (nothing compared is no pass, on either bar)
    train = _train_items(30, 4)
    assert TR.numerics_check_items(train, CFG["train"]["seed"]) == TR._batch_order(train, CFG["train"]["seed"], -1)[:10]
    assert (TR.NUMERICS_SAMPLER_BAR, TR.NUMERICS_PARITY_BAR) == (0.15, 0.05)
    src = (GYM / "c2_train.py").read_text(encoding="utf-8")
    assert src.count("inline_numerics_check(") == 1


def test_the_trace_value_tokens_take_a_quarter_of_the_decision_advantage():
    """Item 19 (R3): two valid rollouts (decision advantage +1.0, calibration advantage -0.5) and one malformed (decision -2.0): the decoded trace span is exactly the trace string, its tokens take 0.25, the p_leak tokens -0.5, the
    verdict and evidence tokens 1.0, and the malformed rollout -2.0 on every token (unattenuated). Two-way: at weight 1 the trace takes the whole decision advantage."""
    assert CFG["train"]["trace_adv_weight"] == 0.25
    codec = TR.FakeCodec()
    trace = "close|shift|-1"
    rows = []
    for text in (R.answer_text("FAIL_LEAK", 0.8, "out = x.shift(-1)", trace), R.answer_text("FAIL_LEAK", 0.7, "out = x.shift(-1)", trace), "oops not json"):
        pieces = [codec.token_text(t) for t in _spell(codec, text)]
        assert "".join(pieces) == text
        valid = text.startswith("{")
        rows.append((text, pieces, TR.p_token_mask(pieces) if valid else [False] * len(pieces), TR.trace_token_mask(pieces) if valid else [False] * len(pieces)))
    dec, cal = [1.0, 1.0, -2.0], [-0.5, -0.5, 1.0]
    for w, want in ((CFG["train"]["trace_adv_weight"], 0.25), (1.0, 1.0)):
        adv = TR.factored_advantages(dec, cal, [r[2] for r in rows], [r[3] for r in rows], w)
        for (text, pieces, pm, tm), row in list(zip(rows, adv))[:2]:
            assert trace in "".join(pc for pc, m in zip(pieces, tm) if m)
            span = R.trace_char_span(text)
            assert text[span[0]:span[1]] == trace
            assert all(a == pytest.approx(want) for a, m in zip(row, tm) if m) and any(tm)
            assert all(a == pytest.approx(-0.5) for a, m in zip(row, pm) if m) and any(pm)
            rest = [(pc, a) for pc, a, m, t_ in zip(pieces, row, pm, tm) if not m and not t_]
            assert all(a == pytest.approx(1.0) for _pc, a in rest) and "FAIL_LEAK" in "".join(pc for pc, _a in rest) and "x.shift(-1)" in "".join(pc for pc, _a in rest)
        assert all(a == pytest.approx(-2.0) for a in adv[2])
    assert TR.trace_token_mask([codec.token_text(t) for t in _spell(codec, R.answer_text("PASS", 0.1, "", ""))]) == [False] * len(_spell(codec, R.answer_text("PASS", 0.1, "", "")))
    with pytest.raises(ValueError):
        TR.factored_advantages([1.0, 0.0], [0.0, 0.0], [[False], [False]], [[False]])


def test_an_rl_step_gives_the_trace_tokens_the_configured_share_of_the_decision_advantage():
    """Item 19 (R3) through `rl_step` itself: the datums the trainer receives carry 0.25 x the decision advantage on the trace value tokens and the whole decision advantage on the verdict tokens."""
    t_cfg = json.loads(json.dumps(CFG))
    t_cfg["train"]["kl_coef"] = 0.0
    backend = TR.FakeBackend()
    trainer = TR.FakeTrainer(backend)
    codec = TR.FakeCodec()
    texts = [R.answer_text("FAIL_LEAK", 0.8, "", "close|shift|-1"), R.answer_text("PASS", 0.1, "", "close|shift|+1")]
    seqs = [TR.Seq(codec.encode_answer(x), [-0.3] * len(codec.encode_answer(x))) for x in texts]

    class Sampler:
        def submit(self, *a, **k):
            return _ns(result=lambda: seqs)
    ctx = _ns(cfg=t_cfg, state={}, codec=codec, prompt=lambda it: [1, 2, 3], writer=_ns(write=lambda r: None))
    graded = iter([{"reward": 1.0, "decision": 1.0, "evidence": 0.0, "calibration": 0.0, "valid": True}, {"reward": -1.0, "decision": -1.0, "evidence": 0.0, "calibration": 0.0, "valid": True}])
    with _Patch(TR, grade_text=lambda c, text, it, clean: next(graded)):
        TR.rl_step(ctx, trainer, None, Sampler(), [{"id": "a", "truth": "LEAK"}], [], {"prefill": 0, "sample": 0, "train": 0}, _ns(charge=lambda *a, **k: 0.0, spent=0.0), 3)
    datums = backend.steps[-1]["datums"]
    for d, s_, text, sign in zip(datums, seqs, texts, (1.0, -1.0)):
        adv = d["advantages"][2:]
        pieces = [codec.token_text(x) for x in s_.tokens]
        tm = TR.trace_token_mask(pieces)
        assert any(tm) and all(a == pytest.approx(0.25 * sign) for a, m in zip(adv, tm) if m)
        assert all(a == pytest.approx(sign) for a, m, pm in zip(adv, tm, TR.p_token_mask(pieces)) if not m and not pm)


def test_the_dev_temperature_diagnostic_is_fitted_on_the_untargeted_items_and_changes_nothing_else():
    """Item 22 (R5): the NLL-fitted T on the untargeted dev families' clear items, and the dev ECE / Brier / confident-miss rate at T clamped to at least 1; logged beside the dev evaluation, never in the metrics the pick reads. Over-confident
    answers fit T > 1; under-confident ones fit T < 1 and are scored at T = 1 (the raw numbers)."""
    rows = []
    for i in range(200):
        fam = TR.UNTARGETED_DEV[i % 3]
        truth = "LEAK" if i % 2 else "CLEAN"
        right = i % 10 != 0
        p = (0.99 if truth == "LEAK" else 0.01) if right else (0.01 if truth == "LEAK" else 0.99)
        rows.append({"truth": truth, "family": fam, "p_leak": p, "verdict": "FAIL_LEAK" if p > 0.5 else "PASS", "reward": 0.0})
    rows.append({"truth": "LEAK", "family": "visible_config", "p_leak": 0.01, "verdict": "PASS", "reward": 0.0})
    d = TR.temperature_diagnostic(rows, 0.2)
    assert d["n_fit"] == 200 and d["T"] > 1.0 and d["T_clamped"] == d["T"]
    raw = TR.eval_metrics(rows, 0.2)
    assert d["brier"] < raw["brier"] and d["confident_miss_rate"] <= raw["confident_miss_rate"]
    under = [{**r, "p_leak": 0.6 if r["truth"] == "LEAK" else 0.4} for r in rows[:200]]
    u = TR.temperature_diagnostic(under, 0.2)
    assert u["T"] < 1.0 and u["T_clamped"] == 1.0 and u["ece"] == pytest.approx(TR.eval_metrics(under, 0.2)["ece"])
    assert TR.temperature_diagnostic([{"truth": "LEAK", "family": "visible_config", "p_leak": 0.9}], 0.2)["T"] is None
    src = (GYM / "c2_train.py").read_text(encoding="utf-8")
    assert src.count("temperature_diagnostic(") == 2 and '"temperature": temperature_diagnostic(res["rows"], ctx.rcfg.confident_miss_p_below)})' in src


def test_the_oracle_never_checks_the_first_bars_so_a_cyclic_wrap_reads_clean():
    """Item 23a (R7), READ-ONLY: how the label oracle labels a cyclic wrap TODAY (c2_tasks.py is not edited). `detect_lookahead` checks bars n//3 .. n-2 only (`_check_points`), never t = 0 .. k, so np.roll(x, +1), whose only look-ahead is
    the wrap at bar 0 (y[0] = x[n-1]), is labelled CLEAN; np.roll(x, -1) is LEAK at every checked bar. The generated families draw np.roll only with the wrapped bars masked (`.mask(x.index < d)`), so no generated label rests on it."""
    cfg = json.loads((GYM / "c2_config.json").read_text(encoding="utf-8"))
    n, k = cfg["data"]["series_len_feature"], cfg["data"]["n_checks"]
    pts = T._check_points(n, k)
    assert min(pts) >= n // 3 > 0
    body = "import numpy as np\nimport pandas as pd\n\n\ndef feature(df):\n    x = df['close']\n    out = pd.Series(np.roll(x.to_numpy(), {d}), index=x.index)\n    return out.to_frame('out')\n"
    assert T.executed_truth("feature", body.format(d=1), {}, cfg)[0] == "CLEAN"
    assert T.executed_truth("feature", body.format(d=-1), {}, cfg)[0] == "LEAK"
    src = (GYM / "c2_tasks.py").read_text(encoding="utf-8")
    rolls = re.findall(r"np\.roll\(x\.to_numpy\(\), \{d\}(?:, axis=0)?\), index=x\.index\)(\.mask\([^)]*\))?", src)
    assert rolls and all(m == ".mask(x.index < {d})" for m in rolls)


def test_stage1_takes_every_train_item_so_no_twin_pair_is_split():
    """Item 23b (R7): sft_examples = 3400 is the whole train split (1500 clear twin pairs + 400 UNCLEAR), so Stage 1's items (`_batch_order(train, seed, -1)[:sft_examples]`) hold both twins of every pair. Two-way: one item fewer splits a pair."""
    d, t = CFG["data"], CFG["train"]
    assert t["sft_examples"] == 2 * d["pairs"]["train"] + d["unclear"]["train"] == 3400
    train = [{"id": f"p{i}{s_}", "pair": i, "truth": "LEAK" if s_ == "a" else "CLEAN"} for i in range(d["pairs"]["train"]) for s_ in "ab"] + [{"id": f"u{i}", "pair": None, "truth": "UNCLEAR"} for i in range(d["unclear"]["train"])]
    def split(n):
        got = {}
        for it in TR._batch_order(train, t["seed"], -1)[:n]:
            if it["pair"] is not None:
                got[it["pair"]] = got.get(it["pair"], 0) + 1
        return sum(1 for v in got.values() if v == 1), len(got)
    assert split(t["sft_examples"]) == (0, d["pairs"]["train"])
    assert split(2 * d["pairs"]["train"])[0] > 0                                                        # (3000 of the 3400: some pairs lose a twin)


def test_two_rl_seeds_record_their_picks_and_one_checkpoint_is_picked_across_them():
    """Item 24 (R1): a --defer-heldout seed records its pick (sampler, DevSelector key, RL seed, the shared Stage 1) and loads no held-out item; --seed-runs reads two such runs, picks ONE checkpoint by DevSelector's own order (a seed with no
    key loses; a full tie goes to the first) and only then reads the held-out set (reference and final evaluation, once)."""
    g = CFG["gates"]
    key = lambda feas, score, brier=0.2: {"feasible": feas, "dev_ba_score": score, "min_ba": 0.5, "macro_ba": score, "untargeted_ba": score, "brier": brier}
    rec = lambda i, k: {"run_id": f"s{i}", "rl_seed": i, "sampler": f"tinker://s{i}", "step": 10, "pick": k, "stage1": {"sampler": "tinker://s1"}}
    pick = lambda a, b: TR.pick_across_seeds([rec(1, a), rec(2, b)], g, 0.005)
    assert pick(key(3, 0.80), key(3, 0.803)) == 0 and pick(key(3, 0.80), key(3, 0.803, 0.1)) == 1 and pick(key(2, 0.99), key(3, 0.5)) == 1 and pick(key(3, 0.80), key(3, 0.81)) == 1
    assert pick(None, key(0, 0.1)) == 1 and pick(key(0, 0.1), None) == 0 and pick(None, None) == 0 and pick(key(3, 0.8, None), key(3, 0.8, 0.3)) == 1
    ok = {"exit_code": 0, "mode": "run4", "defer_heldout": True, "free_tier": True, "deferred": {"sampler": "tinker://a", "stage1": {"sampler": "tinker://s1"}, "rl_seed": 1, "pick": key(3, 0.8)}}
    assert TR.seed_run_problem(ok) is None
    for bad in ({**ok, "exit_code": 3}, {**ok, "defer_heldout": None}, {**ok, "free_tier": False}, {**ok, "mode": "pilot"}, {**ok, "deferred": None}, {**ok, "deferred": {**ok["deferred"], "rl_seed": True}}, [ok]):
        assert TR.seed_run_problem(bad), bad
    src = (GYM / "c2_train.py").read_text(encoding="utf-8")
    assert 'heldout_items=False)' in src and src.count("final_eval(ctx, \"rl\", w[\"sampler\"], ctx.meters[\"rl\"], ref)") == 1
    events = []
    ctx = _ns(cfg=_cfg(), meters={"stage1": "m1", "rl": "m2"}, state={"seed_runs": [rec(1, key(3, 0.8)), rec(2, key(3, 0.9))]})
    with _Patch(TR, final_eval=lambda ctx, name, sampler, meter, ref: events.append((name, sampler, meter)) or {"name": name, "heldout": {}}):
        res = TR.run_seed_runs_heldout(ctx, {"arms": {}})
    assert events == [("reference_stage1", "tinker://s1", "m1"), ("rl", "tinker://s2", "m2")] and res["seed_pick"]["winner"] == "s2" and res["arms"]["rl"]["from_seed_run"] == "s2"
    events.clear()
    seed_ctx = _ns(cfg=_cfg(train__rl_seed=7), state={"stage1_from": {"state": "tinker://s1s", "sampler": "tinker://s1"}})
    fake_rl = {"steps": 5, "stop": "max_steps", "best": {"step": 4, "sampler": "tinker://b4"}, "stopper_best_step": 4, "pick": key(3, 0.8), "cap_in": None}
    with _Patch(TR, run_rl=lambda ctx, s1: events.append(("rl", s1["sampler"])) or fake_rl, final_eval=lambda *a, **k: events.append("HELDOUT")):
        res = TR.run_rl_seed(seed_ctx, {"arms": {}})
    assert events == [("rl", "tinker://s1")] and res["deferred"] == {"rl_seed": 7, "stage1": {"state": "tinker://s1s", "sampler": "tinker://s1"}, "sampler": "tinker://b4", "step": 4, "pick": key(3, 0.8), "steps": 5, "stop": "max_steps"}
    rolled = {**fake_rl, "best": {"step": 0, "sampler": "tinker://s1"}}
    with _Patch(TR, run_rl=lambda ctx, s1: rolled):
        assert TR.run_rl_seed(seed_ctx, {"arms": {}})["deferred"]["pick"] is None                    # (rolled back to Stage 1: no key, the seed loses the cross-seed pick)
    assert TR.rl_seed(_cfg()["train"]) == CFG["train"]["seed"] and TR.rl_seed(_cfg(train__rl_seed=7)["train"]) == 7 and CFG["train"]["rl_seed"] is None
    train = _train_items(400, 70)
    a, b = (TR._rl_prompts(_ns(cfg=_cfg(train__rl_seed=s_), train=train), 0, 48) for s_ in (1, 2))
    assert a != b and TR._rl_prompts(_ns(cfg=_cfg(train__rl_seed=None), train=train), 0, 48) == TR._rl_prompts(_ns(cfg=_cfg(), train=train), 0, 48)


# ----------------------------------------------------------------------------------------------------- the verifier's repair of 98afa3f
# The model binding (finding 1), the throttle in evaluations and saves and a given-up call (finding 2), the Stage-1 hook (finding 3), the one-shot held-out read and the seed runs' sameness (finding 4), the compact trace (finding 5).

def _records_case(tmp):
    """`records_model`: a path is traced to the runs that name it (final.json anywhere, checkpoint_path.txt) and takes the one base model their own records name (prereg.json, which every train.log `model=` must equal; a train.log
    alone naming one model when there is no prereg). Two runs that name a path with two models, a prereg and a train.log that disagree, a path no run names, a missing runs folder and a linked folder vouch for nothing."""
    free, paid = TR.FREE_TIER_MODEL, TR.c1.PAID_MODEL
    root = tmp / "runs"
    root.mkdir()

    def folder(name, model=None, log=None, final=None, ckpt=None, where=root):
        d = where / name
        d.mkdir()
        if model is not None:
            (d / "prereg.json").write_text(json.dumps({"base_model": model}), encoding="utf-8")
        if log is not None:
            (d / "train.log").write_text(log, encoding="utf-8")
        if final is not None:
            (d / "final.json").write_text(json.dumps(final), encoding="utf-8")
        if ckpt is not None:
            (d / "checkpoint_path.txt").write_text(ckpt + "\n", encoding="utf-8")
        return d
    folder("c1-free", free, f"run c1-free mode=free model={free} cap=$0.00\n", ckpt="tinker://c1f/weights/final")
    folder("c1-paid", paid, f"run c1-paid mode=paid model={paid} cap=$9.00\n", final={"selected": {"state_path": "tinker://c1p/weights/s40", "sampler_path": "tinker://c1p/sampler_weights/s40"}})
    folder("c2-seed-free", free, f"run c2-seed-free mode=c2-free model={free}\n", final={"seed": {"stage1_state": "tinker://sf/weights/c2-stage1", "stage1_sampler": "tinker://sf/sampler_weights/c2-stage1-sampler"}})
    folder("c2-pilot-paid", paid, None, final={"stage1_from": {"state": "tinker://sf/weights/c2-stage1"}})
    folder("c1-log-lies", paid, f"run c1-log-lies mode=free model={free}\n", ckpt="tinker://lie/weights/final")
    folder("c1-log-only", None, f"run c1-log-only mode=free model={free}\n", ckpt="tinker://logonly/weights/final")
    (root / "spend_ledger.jsonl").write_text("", encoding="utf-8")
    m = lambda p: TR.records_model(root, p)
    assert m("tinker://c1f/weights/final") == free and m("tinker://c1p/weights/s40") == paid and m("tinker://c1p/sampler_weights/s40") == paid
    assert m("tinker://logonly/weights/final") == free and m("tinker://sf/sampler_weights/c2-stage1-sampler") == free
    assert m("tinker://sf/weights/c2-stage1") is None                                                  # (a free seed and a paid pilot name it: two models, no answer)
    assert m("tinker://lie/weights/final") is None and m("tinker://nobody/weights/x") is None and m("tinker://c1") is None and TR.records_model(tmp / "missing", "tinker://c1f/weights/final") is None
    outside = tmp / "elsewhere"
    outside.mkdir()
    folder("c1-other", paid, None, ckpt="tinker://c1f/weights/final", where=outside)
    (root / "c1-linked").symlink_to(outside / "c1-other")
    assert m("tinker://c1f/weights/final") == free                                                     # (a linked folder is not a run of this runs folder)
    folder("c1-copy", paid, None, ckpt="tinker://c1f/weights/final")
    assert m("tinker://c1f/weights/final") is None                                                     # (two-way: the same records as a real folder disagree)
    assert TR.folder_model(root / "c1-paid") == paid and TR.folder_model(root / "c1-log-lies") is None
    assert TR.loaded_paths({"mode": "run4"}, "tinker://c1") == [("the C1 state", "tinker://c1")] == TR.loaded_paths({"mode": "seed"}, "tinker://c1")
    s1 = {"state": "tinker://s", "sampler": "tinker://p"}
    assert [p for _, p in TR.loaded_paths({"mode": "pilot", "stage1_from": s1}, "tinker://c1")] == ["tinker://s", "tinker://p"] == [p for _, p in TR.loaded_paths({"mode": "run4", "defer_heldout": True, "stage1_from": s1}, "tinker://c1")]
    recs = [{"run_id": f"r{i}", "sampler": f"tinker://pick{i}", "stage1": {"sampler": "tinker://p"}} for i in (1, 2)]
    assert [p for _, p in TR.loaded_paths({"mode": "run4", "seed_runs": recs}, "tinker://c1")] == ["tinker://pick1", "tinker://p", "tinker://pick2", "tinker://p"]


def test_a_state_path_is_traced_to_the_model_its_own_run_recorded():
    import tempfile
    with tempfile.TemporaryDirectory(prefix="c2r4-bind-") as tmp:
        _records_case(Path(tmp))


def test_the_records_vouch_for_a_model_only_from_unlinked_files_that_all_agree():
    """The pre-launch round's item 2 (the verifier's V07, V08, V33): a train.log alone that names two models vouches for neither; a prereg.json whose train.log also names another model vouches for nothing; a linked
    checkpoint_path.txt or prereg.json is not read (it names nothing, it vouches for nothing). Two-way: the same files, real and agreeing, vouch."""
    import tempfile
    free, paid = TR.FREE_TIER_MODEL, TR.c1.PAID_MODEL
    with tempfile.TemporaryDirectory(prefix="c2r4-recs-") as tmp:
        tmp = Path(tmp)
        root = tmp / "runs"
        root.mkdir()

        def folder(name, model=None, log=None, ckpt=None):
            d = root / name
            d.mkdir()
            if model is not None:
                (d / "prereg.json").write_text(json.dumps({"base_model": model}), encoding="utf-8")
            if log is not None:
                (d / "train.log").write_text(log, encoding="utf-8")
            if ckpt is not None:
                (d / "checkpoint_path.txt").write_text(ckpt + "\n", encoding="utf-8")
            return d
        m = lambda p: TR.records_model(root, p)
        both = f"run a mode=free model={free}\nrun b mode=paid model={paid}\n"
        folder("c1-log-mixed", None, both, ckpt="tinker://logmixed/weights/final")
        folder("c1-pre-mixed", free, both, ckpt="tinker://premixed/weights/final")
        folder("c1-log-one", None, f"run a mode=free model={free}\n", ckpt="tinker://logone/weights/final")
        folder("c1-pre-agrees", free, f"run a mode=free model={free}\n", ckpt="tinker://preagrees/weights/final")
        assert TR.folder_model(root / "c1-log-mixed") is None and m("tinker://logmixed/weights/final") is None
        assert TR.folder_model(root / "c1-pre-mixed") is None and m("tinker://premixed/weights/final") is None
        assert m("tinker://logone/weights/final") == free and m("tinker://preagrees/weights/final") == free          # (two-way)
        real = tmp / "real-files"
        real.mkdir()
        (real / "ckpt.txt").write_text("tinker://linkedfile/weights/final\n", encoding="utf-8")
        (real / "prereg.json").write_text(json.dumps({"base_model": free}), encoding="utf-8")
        d = folder("c1-linked-ckpt", free, f"run a mode=free model={free}\n")
        (d / "checkpoint_path.txt").symlink_to(real / "ckpt.txt")
        d = folder("c1-linked-prereg", None, None, ckpt="tinker://linkedprereg/weights/final")
        (d / "prereg.json").symlink_to(real / "prereg.json")
        assert m("tinker://linkedfile/weights/final") is None
        assert TR.folder_model(d) is None and m("tinker://linkedprereg/weights/final") is None
        (d / "prereg.json").unlink()
        (d / "prereg.json").write_text(json.dumps({"base_model": free}), encoding="utf-8")
        assert m("tinker://linkedprereg/weights/final") == free                                          # (two-way: the same prereg, a real file)


def test_a_run_loads_only_paths_trained_on_its_own_model():
    """Finding 1 (the blocker): before the session opens, every path the run loads must hold the run's own model: a free run from a paid state, a paid run from a free state, and a path whose model cannot be told are refused; a client
    that would serve another model than the run's is refused; matching paths pass."""
    free, paid = TR.FREE_TIER_MODEL, TR.c1.PAID_MODEL
    b = TR.FakeBackend()
    b.trained_on = {"tinker://c1f": free, "tinker://c1p": paid, "tinker://sf": free, "tinker://spf": free, "tinker://sp-paid": paid}
    prob = lambda model, c1_state="tinker://c1f", state=None: TR.model_binding_problem(b, Path("."), state or {"mode": "run4"}, c1_state, model)
    b.model = free
    assert prob(free) is None and prob(free, state={"mode": "pilot", "stage1_from": {"state": "tinker://sf", "sampler": "tinker://spf"}}) is None
    why = prob(free, "tinker://c1p")
    assert why and "was trained on" in why and TR._n(paid) in why and TR._n("the C1 state") in why                    # (every name in the refusal through `_n`)
    assert TR._n("the Stage-1 sampler") in prob(free, state={"mode": "run4", "defer_heldout": True, "stage1_from": {"state": "tinker://sf", "sampler": "tinker://sp-paid"}})
    assert "cannot be told" in prob(free, "tinker://nobody")
    b.model = paid
    assert prob(paid, "tinker://c1p") is None and TR._n(free) in prob(paid, "tinker://c1f") and "cannot be told" in prob(paid, "tinker://nobody")
    assert "the client would serve" in prob(free, "tinker://c1f")                                       # (a client made for the paid id never runs a free run)
    b.trained_on, b.model = None, free
    assert b.path_model(Path("."), "tinker://anything") == free and prob(free, "tinker://anything") is None      # (the default fake service holds every path on its own model)
    b.trained_on = {}
    assert "cannot be told" in prob(free, "tinker://anything")


def test_the_tinker_client_names_the_runs_model_and_refuses_a_trainer_on_another():
    """Finding 1: TinkerC2Backend passes base_model= (the run's model) to create_training_client_from_state and create_sampling_client, and refuses a trainer whose own record (`get_info`, fetched at its creation) names another
    model; its `path_model` is the runs folder's records (no network)."""
    free, paid = TR.FREE_TIER_MODEL, TR.c1.PAID_MODEL

    class Fut:
        def __init__(self, v):
            self.v = v

        def result(self, timeout=None):
            return self.v

    class Svc:
        def __init__(self, serves=None):
            self.calls, self.serves = [], serves

        def create_training_client_from_state(self, path, base_model=None, **kw):
            self.calls.append(("state", path, base_model))
            return Fut(_ns(get_info=lambda: _ns(model_data=_ns(model_name=self.serves or base_model))))

        def create_sampling_client(self, model_path=None, base_model=None, **kw):
            self.calls.append(("sampler", model_path, base_model))
            return Fut(object())
    b = TR.TinkerC2Backend(free)
    b._service = Svc()
    b.trainer_from_state("tinker://x/weights/s1", 3600)
    b.sampler("tinker://x/sampler_weights/s1")
    b.scorer("tinker://x/sampler_weights/s1")
    assert b._service.calls == [("state", "tinker://x/weights/s1", free), ("sampler", "tinker://x/sampler_weights/s1", free), ("sampler", "tinker://x/sampler_weights/s1", free)]
    b._service = Svc(serves=paid)
    with pytest.raises(RuntimeError, match="not this run's model"):
        b.trainer_from_state("tinker://x/weights/s1", 3600)
    import tempfile
    with tempfile.TemporaryDirectory(prefix="c2r4-bind-") as tmp:
        d = Path(tmp) / "c1-free"
        d.mkdir()
        (d / "prereg.json").write_text(json.dumps({"base_model": free}), encoding="utf-8")
        (d / "checkpoint_path.txt").write_text("tinker://c1f/weights/final\n", encoding="utf-8")
        assert b.path_model(Path(tmp), "tinker://c1f/weights/final") == free and b.path_model(Path(tmp), "tinker://other") is None


def _FT():
    return {"max_mean_step_s": 90.0, "step_window": 5, "max_backoff_s": 600.0}


def test_the_throttle_limits_hold_in_evaluations_and_saves_and_a_given_up_call_is_a_throttle_stop():
    """Finding 2: between the steps (each window of evaluation answers, each save) the backoff limit holds, and so does one piece that took longer than a whole window of steps may (5 x 90 s); a timeout or an HTTP 429 the SDK gave up
    on is a throttle stop on a free run, and stays what it is on a paid run (no throttle watch)."""
    w = TR.ThrottleWatch(_FT())
    w.check("dev_eval", 450.0)
    with pytest.raises(TR.ThrottleStop, match="451 s in dev_eval") as e:
        w.check("dev_eval", 451.0)
    assert e.value.where == "dev_eval" and e.value.saved is None and w.steps == []
    w.backoff_s = 601.0
    with pytest.raises(TR.ThrottleStop, match="backoff totals 601 s .* in rl_save_state"):
        w.check("rl_save_state", 0.0)
    free, paid = _ns(throttle=TR.ThrottleWatch(_FT())), _ns(throttle=None)

    class E429(Exception):
        status_code = 429

    class Resp429(Exception):
        response = _ns(status_code=429)
    import concurrent.futures
    for exc in (TimeoutError("stuck"), concurrent.futures.TimeoutError(), E429(), Resp429()):
        stop = TR.as_throttle_stop(free, exc)
        assert isinstance(stop, TR.ThrottleStop) and type(exc).__name__ in stop.reason and TR.as_throttle_stop(paid, exc) is None
    for exc in (ValueError("x"), RuntimeError("500"), TR.c1.CostCapReached("cap")):
        assert TR.as_throttle_stop(free, exc) is None
    ts = TR.ThrottleStop("already")
    assert TR.as_throttle_stop(free, ts) is None and TR.as_throttle_stop(paid, ts) is None                 # (a ThrottleStop the caller caught is kept by the caller)


def _stage1_ctx(throttle, tick, save_tick=0.0, fail_at=None, n=16, batch=2, sampler_tick=None):
    """A Stage-1 context on a fake trainer whose steps take `tick` seconds of a fake clock (and saves `save_tick`, the sampler's save `sampler_tick` when given); `fail_at`: the step that raises TimeoutError. Returns (ctx, trainer, clock)."""
    clock = [0.0]

    class Trainer:
        def __init__(self):
            self.steps, self.saves = 0, []

        def step(self, datums, loss_fn, lr, **kw):
            self.steps += 1
            if fail_at is not None and self.steps == fail_at:
                raise TimeoutError("the step's result never came")
            clock[0] += tick
            return {"loss": 0.1}

        def save_state(self, name):
            clock[0] += save_tick
            self.saves.append(name)
            return f"fake://state/{name}"

        def save_sampler(self, name):
            clock[0] += save_tick if sampler_tick is None else sampler_tick
            return f"fake://sampler/{name}"
    tr = Trainer()
    meter = _ns(charge=lambda *a, **k: None, charge_checkpoint=lambda *a, **k: None, spent=0.0)
    ctx = _ns(cfg=_cfg(train__sft_examples=n, train__sft_batch=batch, train__sft_replay_per_step=0), meters={"stage1": meter}, backend=_ns(trainer_from_state=lambda p, ttl: tr),
              train=[{"id": f"t{i}"} for i in range(n)], prompt=lambda it: [1, 2, 3], codec=_ns(encode_answer=lambda s: [4, 5]), writer=_ns(write=lambda r: None),
              run_meter=_ns(checkpoint_usd=0.0), state={}, throttle=throttle)
    return ctx, tr, clock


def _stage1_with_clock(ctx, clock):
    with _Patch(TR, final_eval_cost=lambda c, m: 0.0, stage1_gate_cost=lambda c, m: 0.0, sft_target=lambda it: "x", sft_datum=lambda p, a: (p, a), replay_batch=lambda c, s, k: []), _Patch(TR.time, monotonic=lambda: clock[0]):
        return TR.run_stage1(ctx, "tinker://c1")


def test_a_slow_stage1_alone_stops_in_stage1_with_its_state_saved():
    """Findings 2 and 3: a free run whose Stage-1 steps alone are slow (100 s each, over the 90 s window mean) stops IN Stage 1 at its 5th step, saves its state there and records stage "stage1"; a Stage-1 step whose result timed out
    and a save slower than a window of steps stop it the same way. Two-way: 10-second steps finish Stage 1, and a paid run (no throttle watch) never stops on the clock and keeps a timeout an error."""
    ctx, tr, clock = _stage1_ctx(TR.ThrottleWatch(_FT()), 100.0)
    with pytest.raises(TR.ThrottleStop):
        _stage1_with_clock(ctx, clock)
    thr = ctx.state["throttle"]
    assert thr["stage"] == "stage1" and thr["step"] == 5 == tr.steps and thr["saved_state"] == "fake://state/c2-stage1-throttle-step0005" and thr["steps"] == 5 and thr["last_window_mean_s"] == 100.0
    ctx, tr, clock = _stage1_ctx(TR.ThrottleWatch(_FT()), 10.0)
    assert _stage1_with_clock(ctx, clock) == {"state": "fake://state/c2-stage1", "sampler": "fake://sampler/c2-stage1-sampler", "steps": 8} and "throttle" not in ctx.state
    ctx, tr, clock = _stage1_ctx(TR.ThrottleWatch(_FT()), 10.0, fail_at=3)
    with pytest.raises(TR.ThrottleStop, match="TimeoutError") as e:
        _stage1_with_clock(ctx, clock)
    assert isinstance(e.value.__cause__, TimeoutError) and ctx.state["throttle"]["stage"] == "stage1" and ctx.state["throttle"]["step"] == 2 and ctx.state["throttle"]["saved_state"] == "fake://state/c2-stage1-throttle-step0002"
    ctx, tr, clock = _stage1_ctx(TR.ThrottleWatch(_FT()), 10.0, save_tick=500.0)
    with pytest.raises(TR.ThrottleStop, match="in stage1_save_state"):
        _stage1_with_clock(ctx, clock)
    ctx, tr, clock = _stage1_ctx(TR.ThrottleWatch(_FT()), 10.0, sampler_tick=500.0)                 # (the sampler's save alone is slow)
    with pytest.raises(TR.ThrottleStop, match="in stage1_save_sampler"):
        _stage1_with_clock(ctx, clock)
    assert ctx.state["throttle"]["stage"] == "stage1" and ctx.state["throttle"]["saved_state"] == "fake://state/c2-stage1-throttle-step0008"
    ctx, tr, clock = _stage1_ctx(None, 100.0)
    assert _stage1_with_clock(ctx, clock)["steps"] == 8
    ctx, tr, clock = _stage1_ctx(None, 10.0, fail_at=3)
    with pytest.raises(TimeoutError):
        _stage1_with_clock(ctx, clock)


def test_an_evaluation_window_slower_than_the_limit_is_a_throttle_stop():
    """Finding 2: `evaluate` checks the throttle limits after each window of answers in flight (and after the last): a window that took longer than 5 x 90 s stops a free run, named for the call; a paid run's evaluation never does."""
    clock = [0.0]

    def submit(prompt, n, max_tokens, temp, item=None, **kw):
        def result():
            clock[0] += 20.0
            return [_ns(tokens=[1])]
        return _ns(result=result)
    items = [{"id": f"d{i}", "truth": "LEAK", "family": "f"} for i in range(64)]
    rows_seen = []

    def run(throttle, window):
        ctx = _ns(cfg=_cfg(), prompt=lambda it: [1], codec=_ns(decode=lambda toks: ("t", True)), rcfg=_ns(confident_miss_p_below=0.2), throttle=throttle)
        with _Patch(TR, grade_text=lambda c, text, it, clean: {"verdict": "PASS", "p_leak": 0.1, "reward": 0.0}, eval_metrics=lambda rows, p: rows_seen.append(len(rows)) or {"n": len(rows)}), _Patch(TR.time, monotonic=lambda: clock[0]):
            return TR.evaluate(ctx, _ns(submit=submit), items, _ns(charge=lambda *a, **k: None), 0.0, "dev_eval", window)
    assert run(TR.ThrottleWatch(_FT()), 16)["metrics"] == {"n": 64}                                    # (16 answers of 20 s a window: 320 s, under 450 s)
    with pytest.raises(TR.ThrottleStop, match="in dev_eval") as e:
        run(TR.ThrottleWatch(_FT()), 32)                                                                # (32 x 20 s = 640 s in one window)
    assert e.value.where == "dev_eval"
    assert run(None, 32)["metrics"] == {"n": 64}
    del items[24:]
    with pytest.raises(TR.ThrottleStop, match="in dev_eval"):
        run(TR.ThrottleWatch(_FT()), 32)                                                                # (24 answers, all in the last window, which no full window checks: 480 s)
    assert run(None, 32)["metrics"] == {"n": 24}
    for exc in (TimeoutError("never came"), type("E429", (Exception,), {"status_code": 429})()):
        def stuck(prompt, n, max_tokens, temp, item=None, _exc=exc, **kw):
            def result():
                raise _exc
            return _ns(result=result)
        ctx = _ns(cfg=_cfg(), prompt=lambda it: [1], codec=_ns(decode=lambda toks: ("t", True)), rcfg=_ns(confident_miss_p_below=0.2), throttle=TR.ThrottleWatch(_FT()))
        with pytest.raises(TR.ThrottleStop, match="gave up") as e:
            TR.evaluate(ctx, _ns(submit=stuck), items, _ns(charge=lambda *a, **k: None), 0.0, "reference_stage1_heldout_eval", 32)
        assert e.value.where == "reference_stage1_heldout_eval" and e.value.__cause__ is exc            # (a given-up call is a throttle stop named for the evaluation it stopped)
        ctx.throttle = None
        with pytest.raises(type(exc)):
            TR.evaluate(ctx, _ns(submit=stuck), items, _ns(charge=lambda *a, **k: None), 0.0, "reference_stage1_heldout_eval", 32)
    with pytest.raises(TR.c1.CostCapReached):                                                           # (a cap passes through unchanged on a free run)
        TR.evaluate(_ns(cfg=_cfg(), prompt=lambda it: [1], codec=_ns(), throttle=TR.ThrottleWatch(_FT())), _ns(submit=submit), items, _ns(charge=lambda *a, **k: (_ for _ in ()).throw(TR.c1.CostCapReached("cap"))), 0.0, "dev_eval", 32)


def test_the_call1_evaluation_holds_the_throttle_limits_and_names_a_given_up_call():
    """Finding 2 and the pre-launch round's item 3: C1's Call-1 evaluation is checked against the throttle limits when it ends (a slice that took longer than 5 x 90 s stops a free run, in call1_eval), and a call it gave up on is a
    throttle stop named call1_eval. Two-way: 400 s passes, and a paid run never stops on the clock and keeps the timeout an error."""
    clock = [0.0]

    def run(throttle, seconds=0.0, exc=None):
        def evaluate_slices(slices, scorer, renders, meter, reserve_usd=0.0):
            clock[0] += seconds
            if exc is not None:
                raise exc
            return {"slices": {TR.c1.SLICE_B: {"balanced_accuracy": 0.9}}}
        ctx = _ns(backend=_ns(scorer=lambda p: object()), c1_slices={TR.c1.SLICE_B: []}, c1_renders={}, throttle=throttle)
        with _Patch(TR.c1, evaluate_slices=evaluate_slices), _Patch(TR.time, monotonic=lambda: clock[0]):
            return TR.call1_heldout_ba(ctx, "fake://sampler/x", None, 0.0)
    assert run(TR.ThrottleWatch(_FT()), 400.0) == 0.9 and run(None, 900.0) == 0.9
    with pytest.raises(TR.ThrottleStop, match="in call1_eval") as e:
        run(TR.ThrottleWatch(_FT()), 500.0)
    assert e.value.where == "call1_eval"
    with pytest.raises(TR.ThrottleStop, match="gave up") as e:
        run(TR.ThrottleWatch(_FT()), exc=TimeoutError("never came"))
    assert e.value.where == "call1_eval"
    with pytest.raises(TimeoutError):
        run(None, exc=TimeoutError("never came"))
    with pytest.raises(ValueError):
        run(TR.ThrottleWatch(_FT()), exc=ValueError("not a throttle"))


def _seed_runs_case(tmp):
    """Finding 4: --seed-runs reads two seed runs that share one run shape (the RL seed aside), one config hash and one code version (prereg.json); any difference is refused."""
    key = {"feasible": 3, "dev_ba_score": 0.8, "min_ba": 0.5, "macro_ba": 0.8, "untargeted_ba": 0.8, "brier": 0.2}
    shape = {k: 1 for k in ("lr_rl", "prompts_per_step", "rl_max_steps")}

    def seed(name, rl, shape_=shape, cfg_sha="c" * 64, code=("h1", "s1")):
        d = tmp / name
        d.mkdir()
        (d / "final.json").write_text(json.dumps({"exit_code": 0, "mode": "run4", "defer_heldout": True, "free_tier": True, "shape": {**shape_, "rl_seed": rl},
                                                  "deferred": {"sampler": f"tinker://{name}", "stage1": {"sampler": "tinker://s1"}, "rl_seed": rl, "pick": key}}), encoding="utf-8")
        (d / "prereg.json").write_text(json.dumps({"config_sha256": cfg_sha, "code": {"git_head": code[0], "files": [], "sha256": code[1]}}), encoding="utf-8")
    seed("a", 1)
    seed("b", 2)
    seed("c-shape", 3, {**shape, "lr_rl": 2})
    seed("d-config", 4, cfg_sha="d" * 64)
    seed("e-code", 5, code=("h2", "s1"))
    seed("f-code", 6, code=("h1", "s2"))
    seed("g-nocode", 7, code=(None, None))
    seed("h-nocode", 8, code=(None, None))
    recs, why = TR.read_seed_runs(tmp, "a,b")
    assert why is None and [r["run_id"] for r in recs] == ["a", "b"]
    for other, word in (("c-shape", "run shape"), ("d-config", "config hash"), ("e-code", "code version"), ("f-code", "code version")):
        recs, why = TR.read_seed_runs(tmp, f"a,{other}")
        assert recs is None and word in why, (other, why)
    assert "code version" in TR.read_seed_runs(tmp, "g-nocode,h-nocode")[1]                            # (no code version at all is no shared one)
    (tmp / "b" / "prereg.json").unlink()
    assert "cannot be read" in TR.read_seed_runs(tmp, "a,b")[1]


def test_the_two_seed_runs_share_one_shape_config_and_code():
    import tempfile
    with tempfile.TemporaryDirectory(prefix="c2r4-seeds-") as tmp:
        _seed_runs_case(Path(tmp))


def test_the_held_out_read_record_is_written_once_and_whole():
    """Finding 4: the held-out-read record sits beside the runs folder (outside every run folder), one per pin, and is written at once and only once: a second write is FileExistsError and leaves the first whole; no temporary file stays."""
    import tempfile
    with tempfile.TemporaryDirectory(prefix="c2r4-heldout-") as tmp:
        root = Path(tmp) / "runs"
        root.mkdir()
        p = TR.heldout_read_path(root, "ab" * 32)
        assert p.parent == Path(tmp) and p.name == "c2_heldout_read_" + "ab" * 8 + ".json"
        TR.write_heldout_read(p, {"run_id": "c2-a"})
        with pytest.raises(FileExistsError):
            TR.write_heldout_read(p, {"run_id": "c2-b"})
        assert json.loads(p.read_text()) == {"run_id": "c2-a"} and sorted(x.name for x in Path(tmp).iterdir()) == [p.name, "runs"]
    src = _source(TR)
    assert src.count("write_heldout_read(path, {\"run_id\": run_id,") == 1 and src.count("path = heldout_read_path(run_dir.parent, cfg[\"heldout_pin\"][\"sha256\"])") == 1 and src.count("if free_read and os.path.lexists(heldout_read_path(root, cfg[\"heldout_pin\"][\"sha256\"])):") == 1


def test_the_trace_value_is_found_in_compact_json_and_any_whitespace():
    """Finding 5: the trace value's span (and so the 0.25 weight of its tokens) is found in compact JSON (`{"trace":"..."}`), with any JSON whitespace, with the keys in any order and an escaped quote in the value; the p_leak digits too.
    A trace that is not a string, a nested "trace" key and text that is no JSON object give none."""
    tr = "y|shift|-1"
    for text in (R.answer_text("FAIL_LEAK", 0.9, "", tr), json.dumps({"trace": tr, "evidence": "", "p_leak": 0.9, "verdict": "FAIL_LEAK"}, separators=(",", ":")),
                 ' {\n  "trace" :\t"y|shift|-1" ,"evidence":"","p_leak" : 0.9,"verdict":"FAIL_LEAK"}', '{"evidence":"a,\\"b\\"","p_leak":0.9,"verdict":"FAIL_LEAK","trace":"y|shift|-1"}'):
        s = R.trace_char_span(text)
        assert s is not None and text[s[0]:s[1]] == tr, text
        p = R.p_char_span(text)
        assert p is not None and text[p[0]:p[1]] == "0.9", text
        toks = [text[i:i + 3] for i in range(0, len(text), 3)]
        mask = TR.trace_token_mask(toks)
        assert any(mask) and "".join(t for t, m in zip(toks, mask) if m).find(tr) >= 0, text
        adv = TR.factored_advantages([1.0, -1.0], [0.0, 0.0], [[False] * len(toks)] * 2, [mask, mask], 0.25)
        rest = {a for a, m in zip(adv[0], mask) if not m}
        assert len(rest) == 1 and next(iter(rest)) > 0 and {a for a, m in zip(adv[0], mask) if m} == {0.25 * next(iter(rest))}
    assert R.trace_char_span('{"trace":"y\\"x","p_leak":0.9}') == (10, 14)
    for text in ('{"trace":3,"p_leak":0.9}', '{"evidence":{"trace":"no"},"p_leak":0.9}', "trace: y", '["trace","y"]', '{"trace":"unterminated'):
        assert R.trace_char_span(text) is None, text


# ----------------------------------------------------------------------------------------------------- the mutants of run 4's code
# Each entry edits one place of one module (the text must occur exactly once) and names the tests that must notice. A killer is a test function of this file (with the arguments to call it by). A mutant that no killer notices fails the run.

def _mutant(file, old, new):
    path = GYM / f"{file}.py"
    src = path.read_text(encoding="utf-8")
    assert src.count(old) == 1, (file, old)
    mod = types.ModuleType(f"_mut_run4_{file}_{abs(hash(old))}")
    mod.__file__ = str(path)
    mod.__mutated_source__ = src.replace(old, new, 1)                  # (what `_source` gives a test that reads the code's text: the mutant's, not the file's)
    sys.modules[mod.__name__] = mod
    exec(compile(mod.__mutated_source__, str(path), "exec"), mod.__dict__)
    return mod


def _source(mod) -> str:
    """The source text of the module in use: a mutant's own text, else its file's."""
    return getattr(mod, "__mutated_source__", None) or Path(mod.__file__).read_text(encoding="utf-8")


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
K_PICK = [("test_the_pick_puts_feasibility_before_balanced_accuracy",), ("test_the_pick_takes_a_real_gain_in_the_dev_score_and_ties_go_to_the_lowest_family_then_the_brier_score",), ("test_the_dev_score_is_0_6_on_the_untargeted_families_and_0_4_on_the_other_five",),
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
K_CAL = [("test_the_log_score_clips_p_to_the_floor_and_the_ceiling",), ("test_the_calibration_knobs_of_run_4",)]
K_CM = [("test_a_confident_miss_costs_the_cm_penalty_in_the_calibration_term_and_nowhere_else",), ("test_the_cm_penalty_reaches_the_p_tokens_and_never_the_verdict_tokens",)]
K_RCFG = [("test_the_reward_config_holds_the_ceiling_above_the_floor_below_1_and_the_penalty_at_most_0",)]
K_CISPO = [("test_the_rl_loss_is_cispo_with_the_same_datum_fields",)]
K_NUM = [("test_the_numerics_diagnostic_reads_the_sampled_tokens_of_each_sequence",)]
K_NUMSTEP = [("test_the_first_rl_step_records_the_numerics_in_the_run_state_and_no_later_step_does",)]
K_WAIT = [("test_no_sdk_call_has_a_timeout_or_retry_of_c2s_own",)]
K_GTOK = [("test_the_run4_guide_is_at_most_130_tokens_in_5_to_7_flat_lines",)]
K_GUIDE = [("test_every_c2_prompt_ends_with_the_run4_guide_and_not_the_task_files_guide",), ("test_the_run4_guide_says_the_answer_the_targets_write_in_their_order_and_the_net_causal_rules",)]
K_SFT = [("test_stage1_is_one_full_pass_over_the_train_items_at_the_ruled_rate",), ("test_stage1_takes_its_own_replay_count_and_rl_steps_take_the_shapes",)]
K_REPLAY = [("test_the_replay_rule_holds_the_committed_config_and_every_shape",), ("test_run_4_takes_the_winners_shape_and_its_kl_coefficient",)]
K_UNCLEAR = [("test_rl_batches_hold_unclear_items_at_the_configured_share_rounded_half_up",)]
K_FULLDEV = [("test_every_dev_evaluation_is_the_whole_dev_set",), ("test_the_counts_of_run_4",)]
K_CAPS = [("test_the_caps_of_the_runs_are_the_rulings_and_their_parts_fit_under_them",), ("test_the_pilot_config_numbers_are_the_rulings_and_its_bookings_are_its_own",), ("test_the_three_bookings_before_run_4_stay_inside_the_pilot_budget",)]
K_DEVSCORE = [("test_the_dev_score_is_0_6_on_the_untargeted_families_and_0_4_on_the_other_five",)]
K_FREE14 = [("test_the_free_tier_is_one_exact_id_behind_the_config_flag_and_the_caps_hold_shadow_dollars",)]
K_FREEDIR = [("test_a_free_runs_folder_holds_shadow_dollars_and_no_money_field_c1s_gate_reads",)]
K_FREEARGS = [("test_the_free_tier_flags_are_refused_outside_their_run",)]
K_THROTTLE = [("test_the_throttle_watch_stops_on_the_window_mean_or_the_logged_backoff_and_counts_the_sdks_retry_lines",)]
K_RETAIN = [("test_the_retention_keeps_the_top_two_feasible_the_latest_and_the_pinned_and_deletes_only_the_runs_own",)]
K_NUMCHK = [("test_the_inline_numerics_check_compares_the_samplers_free_and_paid_log_probabilities",)]
K_TRACEW = [("test_the_trace_value_tokens_take_a_quarter_of_the_decision_advantage",), ("test_an_rl_step_gives_the_trace_tokens_the_configured_share_of_the_decision_advantage",)]
K_SFTGRID = [("test_the_stage1_leak_prior_stops_at_the_ceiling",)]
K_TEMP = [("test_the_dev_temperature_diagnostic_is_fitted_on_the_untargeted_items_and_changes_nothing_else",)]
K_SEEDS = [("test_two_rl_seeds_record_their_picks_and_one_checkpoint_is_picked_across_them",)]
K_BIND = [("test_a_state_path_is_traced_to_the_model_its_own_run_recorded",), ("test_a_run_loads_only_paths_trained_on_its_own_model",), ("test_the_records_vouch_for_a_model_only_from_unlinked_files_that_all_agree",)]
K_BINDCLIENT = [("test_the_tinker_client_names_the_runs_model_and_refuses_a_trainer_on_another",)]
K_THRCALL = [("test_the_throttle_limits_hold_in_evaluations_and_saves_and_a_given_up_call_is_a_throttle_stop",)]
K_S1THR = [("test_a_slow_stage1_alone_stops_in_stage1_with_its_state_saved",)]
K_EVALTHR = [("test_an_evaluation_window_slower_than_the_limit_is_a_throttle_stop",)]
K_CALL1THR = [("test_the_call1_evaluation_holds_the_throttle_limits_and_names_a_given_up_call",)]
K_SEEDSAME = [("test_the_two_seed_runs_share_one_shape_config_and_code",)]
K_HREC = [("test_the_held_out_read_record_is_written_once_and_whole",)]
K_TRACEC = [("test_the_trace_value_is_found_in_compact_json_and_any_whitespace",)]
K_TIE = [("test_the_pick_takes_a_real_gain_in_the_dev_score_and_ties_go_to_the_lowest_family_then_the_brier_score",)]
K_VJN = [("test_the_seed_valid_json_rule_needs_200_answers_and_reads_only_a_probe_of_this_seed",)]
K_PROBECMD = [("test_the_seed_probe_command_judges_the_seed_on_its_probe_and_refuses_a_probe_of_another_seed",)]
K_PROBEBIND = [("test_the_seed_probe_binding_reads_only_a_finished_free_seed_run_of_the_model",)]
K_PROBEITEMS = [("test_the_seed_probe_takes_dev_items_only_and_never_a_held_out_one",)]
K_PROBEMODE = [("test_the_seed_probe_mode_is_free_only_and_takes_its_seed_run",)]
K_S1O_REC = [("test_the_stage1_only_read_needs_a_registered_note_a_finished_free_seed_and_its_passing_probe",)]
K_S1O_FLAGS = [("test_the_stage1_only_flags_are_a_free_run_4_alone",)]
K_S1O_GATES = [("test_the_stage1_only_gates_mark_the_reference_part_na_and_change_no_other_part",)]
K_S1O_RUN = [("test_the_stage1_only_run_reads_the_seed_sampler_once_on_held_out_and_scores_it",)]
K_DD_MODE = [("test_the_dev_diagnostic_mode_is_free_only_and_takes_its_seed_run",)]
K_DD_RUN = [("test_the_dev_diagnostic_takes_every_dev_item_and_never_a_held_out_one",)]
K_DD_SUM = [("test_the_dev_diagnostic_summary_counts_confusion_recalls_abstain_miss_direction_and_bins",)]
MUT4 = {
    # addendum 2 (Carbon tinker-run4-dr2-1): the free tier (item 14)
    "free_tier_takes_a_suffix": ("c2_train", 'return t.get("allow_free_tier") is True and t["base_model"] == FREE_TIER_MODEL', 'return t.get("allow_free_tier") is True and t["base_model"].lower().endswith(":free")', K_FREE14),
    "free_tier_ignores_the_flag": ("c2_train", 'return t.get("allow_free_tier") is True and t["base_model"] == FREE_TIER_MODEL', 'return t["base_model"] == FREE_TIER_MODEL', K_FREE14),
    "free_tier_flag_is_truthy": ("c2_train", 'return t.get("allow_free_tier") is True and t["base_model"] == FREE_TIER_MODEL', 'return bool(t.get("allow_free_tier")) and t["base_model"] == FREE_TIER_MODEL', K_FREE14),
    "use_free_tier_without_the_flag": ("c2_train", 'if cfg["train"].get("allow_free_tier") is not True:\n        raise ValueError("--free-tier needs', 'if False:\n        raise ValueError("--free-tier needs', K_FREE14),
    "the_free_id_is_metered_at_its_own_price": ("c2_train", 'return c1.price_for(SHADOW_PRICE_MODEL if free_tier(cfg) else cfg["train"]["base_model"])', 'return c1.price_for(cfg["train"]["base_model"])', K_FREE14),
    "build_meters_at_the_free_price": ("c2_train", 'price = meter_price(cfg)                                                 # (on the free id', 'price = c1.price_for(t["base_model"])                                                 # (on the free id', K_FREE14),
    "shadow_keeps_the_money": ("c2_train", "                out[k] = 0.0\n", "                out[k] = v\n", K_FREEDIR),
    "shadow_skips_nested": ("c2_train", "out[k] = shadow_record(v)", "out[k] = v", K_FREEDIR),
    "shadow_writer_passes_raw": ("c2_train", "self.inner.write(shadow_record(rec))", "self.inner.write(rec)", K_FREEDIR),
    "free_close_books_the_shadow": ("c2_train", '"mode": "c2", "metered_spent_usd": 0.0,', '"mode": "c2", "metered_spent_usd": run_meter.spent,', K_FREEDIR),
    "free_flags_allow_paid": ("c2_train", 'if args.paid:\n        out.append("--free-tier and --paid', 'if False:\n        out.append("--free-tier and --paid', K_FREEARGS),
    "free_flags_skip_the_c1_state": ("c2_train", "if not _tinker_paths(args.c1_checkpoint):", "if False:", K_FREEARGS),
    "two_seed_flags_pass_without_free": ("c2_train", "if defer or seeds is not None or rl is not None:\n            out.append", "if False:\n            out.append", K_FREEARGS),
    "defer_without_its_stage1": ("c2_train", "if defer and (rl is None or not _tinker_paths(args.stage1_state, args.stage1_sampler)):", "if defer and rl is None:", K_FREEARGS),
    # the throttle stop (item 15)
    "throttle_window_mean_at_the_limit": ("c2_train", "if len(last) == self.window and sum(last) / self.window > self.max_mean:", "if len(last) == self.window and sum(last) / self.window >= self.max_mean:", K_THROTTLE),
    "throttle_any_slow_step": ("c2_train", "if len(last) == self.window and sum(last) / self.window > self.max_mean:", "if max(last) > self.max_mean:", K_THROTTLE),
    "throttle_ignores_backoff": ("c2_train", "if self.backoff_s > self.max_backoff:\n            raise ThrottleStop", "if False:\n            raise ThrottleStop", K_THROTTLE),
    "backoff_log_counts_nothing": ("c2_train", "self.watch.backoff_s += float(m.group(1))", "pass", K_THROTTLE),
    "backoff_log_misses_the_base_client": ("c2_train", 'BACKOFF_LOGGERS = ("tinker._base_client", "tinker.lib.retry_handler")', 'BACKOFF_LOGGERS = ("tinker.lib.retry_handler",)', K_THROTTLE),
    "detach_keeps_the_handler": ("c2_train", "        lg.removeHandler(h)\n", "        pass\n", K_THROTTLE),
    "exit_throttle_is_the_cost_cap": ("c2_train", "EXIT_THROTTLE = 6", "EXIT_THROTTLE = 3", K_THROTTLE),
    # checkpoint retention and the preflight (item 16)
    "retention_keeps_every_feasible": ("c2_train", "while left and len(top) < self.keep_top:", "while left:", K_RETAIN),
    "retention_keeps_the_infeasible": ("c2_train", 'self.keys[p]["feasible"] == 3]', 'self.keys[p]["feasible"] >= 0]', K_RETAIN),
    "retention_drops_the_latest": ("c2_train", "| ({self.own[-1]} if self.own else set())", "| set()", K_RETAIN),
    "retention_drops_the_pinned": ("c2_train", "| {p for p in pinned if p}", "| set()", K_RETAIN),
    "retention_keeps_the_worst": ("c2_train", "if self.sel.beats(self.keys[p], self.keys[best]):", "if self.sel.beats(self.keys[best], self.keys[p]):", K_RETAIN),
    "retention_failure_ends_the_run": ("c2_train", "                self.failed.append(p)\n", "                raise\n", K_RETAIN),
    "org_count_at_the_limit_refused": ("c2_train", "if count > limit:", "if count >= limit:", K_RETAIN),
    "org_count_unknown_passes": ("c2_train", 'if isinstance(count, bool) or not isinstance(count, int) or count < 0:\n        return "the organisation', 'if False:\n        return "the organisation', K_RETAIN),
    # the inline numerics check (item 17)
    "numerics_sampler_bar_loose": ("c2_train", "ok_a, ok_b = n > 0 and a <= NUMERICS_SAMPLER_BAR,", "ok_a, ok_b = n > 0 and a <= NUMERICS_SAMPLER_BAR + 0.05,", K_NUMCHK),
    "numerics_parity_reads_the_sampler": ("c2_train", "b = max([b] + [abs(x - y) for x, y in zip(free_lp, paid_lp)])", "b = max([b] + [abs(x - y) for x, y in zip(s.logprobs, paid_lp)])", K_NUMCHK),
    "numerics_items_not_stage1_order": ("c2_train", "return _batch_order(train, seed, -1)[:n]", "return train[:n]", K_NUMCHK),
    "numerics_passes_on_nothing": ("c2_train", "ok_a, ok_b = n > 0 and", "ok_a, ok_b = n >= 0 and", K_NUMCHK),
    # the trace weight (item 19)
    "trace_weight_ignored": ("c2_train", "(trace_weight * d if tm else d)", "(d if tm else d)", K_TRACEW),
    "trace_weight_on_the_p_tokens": ("c2_train", "[[c if m else (trace_weight * d", "[[trace_weight * c if m else (trace_weight * d", K_TRACEW),
    "trace_mask_is_the_whole_answer": ("c2_train", "span = rw.trace_char_span(text)\n", "span = (0, len(text))\n", K_TRACEW),
    "trace_span_takes_the_quotes": ("c2_reward", "                return (i + 1, end - 1)", "                return (i, end)", K_TRACEW),
    "rl_step_ignores_the_trace_weight": ("c2_train", 'adv = factored_advantages(decs, cals, masks, tmasks, t["trace_adv_weight"])', "adv = factored_advantages(decs, cals, masks)", K_TRACEW),
    "the_trace_weight_is_1": ("c2_config", '"trace_adv_weight": 0.25', '"trace_adv_weight": 1.0', K_TRACEW),
    # the SFT grid (item 20)
    "sft_leak_grid_back_to_0_95": ("c2_reward", "SFT_P_FAIL_LEAK = (0.65, 0.70, 0.75, 0.80, 0.85, 0.90)", "SFT_P_FAIL_LEAK = (0.65, 0.70, 0.75, 0.80, 0.85, 0.90, 0.95)", K_SFTGRID),
    # the dev temperature diagnostic (item 22)
    "temperature_fit_on_every_family": ("c2_train", 'and r["family"] in UNTARGETED_DEV and r["p_leak"] is not None]', 'and r["p_leak"] is not None]', K_TEMP),
    "temperature_not_clamped": ("c2_train", "tc = max(1.0, best)", "tc = best", K_TEMP),
    "temperature_scales_the_wrong_way": ("c2_train", "math.exp(-math.log(q / (1.0 - q)) / temp))", "math.exp(-math.log(q / (1.0 - q)) * temp))", K_TEMP),
    # two RL seeds (item 24)
    "seed_pick_takes_the_last": ("c2_train", "if a is not None and (b is None or sel.beats(a, b)):", "if a is not None:", K_SEEDS),
    "seed_pick_counts_a_missing_brier_as_0": ("c2_train", '"brier": math.inf if k.get("brier") is None else k["brier"]}', '"brier": 0.0 if k.get("brier") is None else k["brier"]}', K_SEEDS),
    "seed_run_any_exit": ("c2_train", 'if f.get("exit_code") != 0 or f.get("mode") != "run4"', 'if f.get("mode") != "run4"', K_SEEDS),
    "seed_run_not_free": ("c2_train", ' or f.get("free_tier") is not True:\n        return "it is not', ':\n        return "it is not', K_SEEDS),
    "deferred_pick_kept_after_rollback": ("c2_train", '"pick": r["pick"] if same else None', '"pick": r["pick"]', K_SEEDS),
    "seed_runs_read_the_loser": ("c2_train", "    w = recs[win]\n", "    w = recs[1 - win]\n", K_SEEDS),
    "rl_seed_ignored": ("c2_train", 'return t["seed"] if t.get("rl_seed") is None else t["rl_seed"]', 'return t["seed"]', K_SEEDS),
    "seed_runs_skip_the_reference": ("c2_train", 'ref = final_eval(ctx, "reference_stage1", w["stage1"]["sampler"], ctx.meters["stage1"], None)', 'ref = None', K_SEEDS),
    # Carbon tinker-run4-neon-fixes ruling: the reward (Q2/Q5)
    "the_ceiling_is_one_minus_the_floor": ("c2_reward", "p = min(max(p_leak, cfg.cal_floor), cfg.cal_ceil)", "p = min(max(p_leak, cfg.cal_floor), 1.0 - cfg.cal_floor)", K_CAL),
    "there_is_no_ceiling": ("c2_reward", "p = min(max(p_leak, cfg.cal_floor), cfg.cal_ceil)", "p = min(max(p_leak, cfg.cal_floor), 1.0 - 1e-9)", K_CAL),
    "the_cm_penalty_is_gone": ("c2_reward", 'cm = cfg.cm_penalty if (verdict == "PASS" and truth == "LEAK" and p_leak < cfg.confident_miss_p_below) else 0.0', "cm = 0.0", K_CM),
    "the_cm_penalty_at_the_threshold": ("c2_reward", "p_leak < cfg.confident_miss_p_below) else 0.0", "p_leak <= cfg.confident_miss_p_below) else 0.0", K_CM),
    "the_cm_penalty_on_any_verdict": ("c2_reward", 'cm = cfg.cm_penalty if (verdict == "PASS" and truth == "LEAK"', 'cm = cfg.cm_penalty if (truth == "LEAK"', K_CM),
    "the_cm_penalty_on_a_clean_pass": ("c2_reward", 'cm = cfg.cm_penalty if (verdict == "PASS" and truth == "LEAK"', 'cm = cfg.cm_penalty if (verdict == "PASS"', K_CM),
    "the_cm_penalty_is_doubled": ("c2_reward", "+ cfg.cal_scale * log_score(p_leak, truth, cfg) + cm", "+ cfg.cal_scale * log_score(p_leak, truth, cfg) + 2 * cm", K_CM),
    "the_cm_penalty_moves_to_the_decision": ("c2_reward", "    d = decision_payoff(parsed[\"verdict\"], truth, cfg)\n", "    d = decision_payoff(parsed[\"verdict\"], truth, cfg) + (cfg.cm_penalty if parsed[\"verdict\"] == \"PASS\" and truth == \"LEAK\" and parsed[\"p_leak\"] < cfg.confident_miss_p_below else 0.0)\n", K_CM),
    "the_ceiling_check_is_gone": ("c2_reward", 'if not raw["cal_floor"] < raw["cal_ceil"] < 1:', "if False:", K_RCFG),
    "the_ceiling_may_be_1": ("c2_reward", 'if not raw["cal_floor"] < raw["cal_ceil"] < 1:', 'if not raw["cal_floor"] < raw["cal_ceil"] <= 1:', K_RCFG),
    "the_penalty_may_be_positive": ("c2_reward", 'if raw["cm_penalty"] > 0:', "if False:", K_RCFG),
    "the_penalty_of_0_is_refused": ("c2_reward", 'if raw["cm_penalty"] > 0:', 'if raw["cm_penalty"] >= 0:', K_RCFG),
    # Carbon tinker-run4-doc-review-1 (D3/D4, D11)
    "the_rl_loss_is_importance_sampling": ("c2_config", '"loss_fn": "cispo",', '"loss_fn": "importance_sampling",', K_CISPO),
    "the_numerics_read_the_prompt_positions": ("c2_train", "zip(list(tr)[-len(s):], s)", "zip(list(tr)[:len(s)], s)", K_NUM),
    "the_numerics_sign_is_flipped": ("c2_train", "d = [float(a) - float(b) for a, b in", "d = [float(b) - float(a) for a, b in", K_NUM),
    "the_numerics_take_the_largest_ratio": ("c2_train", "p99 = ratios[max(0, math.ceil(0.99 * len(ratios)) - 1)]", "p99 = ratios[-1]", K_NUM),
    "the_numerics_are_not_capped": ("c2_train", "ratios.append(math.exp(min(sum(d), 50.0)))", "ratios.append(math.exp(min(sum(d), 700.0)))", K_NUM),
    "the_numerics_flag_ignores_the_ratio": ("c2_train", "top > NUMERICS_TOKEN_DELTA_FLAG or p99 > NUMERICS_SEQ_RATIO_FLAG", "top > NUMERICS_TOKEN_DELTA_FLAG", K_NUM),
    "the_numerics_on_every_step": ("c2_train", "        if step == 0 and ctx.state is not None:", "        if ctx.state is not None:", K_NUMSTEP),
    "the_numerics_are_never_recorded": ("c2_train", '            ctx.state["numerics_first_rl_step"] = numerics_diagnostic(', '            _ = numerics_diagnostic(', K_NUMSTEP),
    "a_30_second_wait_on_forward_backward": ("c2_train", "out = fb.result(timeout=c1.RESULT_TIMEOUT_S)", "out = fb.result(timeout=30)", K_WAIT),
    # the guide (Q1)
    "the_fake_codec_reads_the_task_files_guide": ("c2_train", '        text = build_prompt(item) if "question" in item', '        text = tasks().build_prompt(item) if "question" in item', K_GUIDE),
    "the_guide_drops_the_unused_line_rule": ("c2_train", '"A cancelled shift or unused line is PASS.\\n"', '"A cancelled shift is PASS.\\n"', K_GUIDE),
    "the_guide_drops_the_abstain_rule": ("c2_train", '    "ABSTAIN if a binding, horizon or window is not shown.\\n"\n', "", K_GUIDE),
    "the_guide_puts_the_verdict_first": ("c2_train", """'Reply in JSON: trace, evidence (leaky line or ""), p_leak, verdict.\\n'""", """'Reply in JSON: verdict, trace, evidence (leaky line or ""), p_leak.\\n'""", K_GUIDE),
    "the_guide_is_the_long_one": ("c2_train", '    "p_leak below 0.20 only if surely causal.")', '    "p_leak below 0.20 only if surely causal. Judge the net effect on the used output: a forward shift cancelled before use, or an unused line, is PASS.")', K_GUIDE + K_GTOK),
    "the_guide_token_cap_is_150": ("c2_train", "RUN4_GUIDE_MAX_TOKENS = 130", "RUN4_GUIDE_MAX_TOKENS = 150", K_GTOK),
    # Stage 1 and the replay (Q4)
    "stage1_takes_the_rl_replay": ("c2_train", '        rep = replay_batch(ctx, 1000 + steps, t["sft_replay_per_step"])', '        rep = replay_batch(ctx, 1000 + steps, t["replay_per_step"])', K_SFT),
    "the_replay_rule_is_reversed": ("c2_train", '(pf["replay_big"] if t["prompts_per_step"] == pf["prompts_big"] else pf["replay_small"])', '(pf["replay_small"] if t["prompts_per_step"] == pf["prompts_big"] else pf["replay_big"])', K_REPLAY),
    "the_replay_rule_is_gone": ("c2_train", 'if t["replay_per_step"] != (pf["replay_big"]', 'if False and t["replay_per_step"] != (pf["replay_big"]', K_REPLAY),
    "run_4_replay_is_swapped": ("c2_train", '"replay_per_step": pf["replay_big"] if big else pf["replay_small"]}', '"replay_per_step": pf["replay_small"] if big else pf["replay_big"]}', K_REPLAY),
    "the_pilot_keeps_the_committed_replay": ("c2_train", ',\n                            replay_per_step=pf["replay_big"] if big else pf["replay_small"])', ')', K_REPLAY + K_MODE),
    "the_pilot_record_drops_the_replay": ("c2_train", '"replay_per_step": t["replay_per_step"], "group_size"', '"group_size"', K_RPILOT),
    # the UNCLEAR share (Q6)
    "the_unclear_count_rounds_down": ("c2_train", '* k + Decimal("0.5")).to_integral_value', '* k + Decimal("0")).to_integral_value', K_UNCLEAR),
    "the_unclear_count_rounds_half_down": ("c2_train", '* k + Decimal("0.5")).to_integral_value(rounding="ROUND_FLOOR")', '* k + Decimal("0.5")).to_integral_value(rounding="ROUND_CEILING") - 1', K_UNCLEAR),
    "the_unclear_share_is_ignored": ("c2_train", "    if share > 0 and unclear and clear:", "    if False:", K_UNCLEAR),
    "the_unclear_items_come_from_the_clear_walk": ("c2_train", '_cycle(unclear, rl_seed(t), step, n_u, "unclear")', '_cycle(clear, t["seed"], step, n_u, "unclear")', K_UNCLEAR),
    "the_clear_part_is_drawn_from_every_item": ("c2_train", 'return _cycle(clear, rl_seed(t), step, k - n_u)', 'return _cycle(ctx.train, t["seed"], step, k - n_u)', K_UNCLEAR),
    "the_share_may_be_1": ("c2_train", 'if not 0 <= t["unclear_share"] < 1:', 'if not 0 <= t["unclear_share"] <= 1:', K_UNCLEAR),
    # the checkpoint pick (Q3)
    "the_weights_are_the_plain_macro": ("c2_train", "DEV_UNTARGETED_WEIGHT = 0.60 ", "DEV_UNTARGETED_WEIGHT = 0.375 ", K_DEVSCORE),
    "the_weights_are_even": ("c2_train", "DEV_UNTARGETED_WEIGHT = 0.60 ", "DEV_UNTARGETED_WEIGHT = 0.5 ", K_DEVSCORE),
    "the_other_families_take_the_untargeted_weight": ("c2_train", "(1.0 - DEV_UNTARGETED_WEIGHT) * targeted", "DEV_UNTARGETED_WEIGHT * targeted", K_DEVSCORE),
    "the_other_families_include_the_untargeted": ("c2_train", 'targeted = _mean([v["balanced_accuracy"] for f, v in fams.items() if f not in UNTARGETED_DEV])', 'targeted = _mean([v["balanced_accuracy"] for f, v in fams.items()])', K_DEVSCORE),
    "the_pick_ranks_by_the_macro": ("c2_train", '        if abs(a["dev_ba_score"] - b["dev_ba_score"]) > self.min_delta:\n            return a["dev_ba_score"] > b["dev_ba_score"]', '        if abs(a["macro_ba"] - b["macro_ba"]) > self.min_delta:\n            return a["macro_ba"] > b["macro_ba"]', K_DEVSCORE),
    "the_tie_break_prefers_the_lower_minimum": ("c2_train", 'return a["min_ba"] > b["min_ba"]', 'return a["min_ba"] < b["min_ba"]', K_TIE),
    "the_tie_break_skips_the_minimum": ("c2_train", 'if a["min_ba"] != b["min_ba"]:', "if False:", K_TIE),
    "the_tie_break_reads_the_untargeted_families": ("c2_train", 'if a["min_ba"] != b["min_ba"]:\n            return a["min_ba"] > b["min_ba"]', 'if a["untargeted_ba"] != b["untargeted_ba"]:\n            return a["untargeted_ba"] > b["untargeted_ba"]', K_TIE),
    "the_real_gain_reads_the_macro": ("c2_train", 'key["dev_ba_score"] > self.best["dev_ba_score"] + self.min_delta', 'key["macro_ba"] > self.best["macro_ba"] + self.min_delta', K_PICK),
    "the_minimum_skips_a_missing_figure": ("c2_train", 'min(low) if low and len(low) == len(bas) else -1.0', 'min(low) if low else -1.0', K_DEVSCORE),
    # the committed numbers (c2_config.json: Q3, Q4, Q6, Q8)
    "the_seed_cap_is_1_35": ("c2_config", '"total": 1.9,', '"total": 1.35,', K_CAPS),
    "the_small_pilot_cap_is_2_35": ("c2_config", '"total": 2.5,', '"total": 2.35,', K_CAPS),
    "the_big_pilot_cap_is_3_07": ("c2_config", '"total": 3.25,', '"total": 3.07,', K_CAPS),
    "the_run_4_cap_is_17": ("c2_config", '"total": 19.0,', '"total": 17.0,', K_CAPS),
    "the_rl_arm_eats_the_reserve": ("c2_config", '"rl_arm": 16.84,', '"rl_arm": 17.34,', K_CAPS),
    "the_seed_stage1_cap_is_the_old": ("c2_config", '"stage1_sft": 1.649,', '"stage1_sft": 1.09,', K_CAPS),
    "the_pilot_budget_is_6_85": ("c2_config", '"budget_usd": 7.65,', '"budget_usd": 6.85,', K_CAPS),
    "the_unclear_share_is_0": ("c2_config", '"unclear_share": 0.18,', '"unclear_share": 0.0,', K_UNCLEAR),
    "the_unclear_share_is_0_2": ("c2_config", '"unclear_share": 0.18,', '"unclear_share": 0.15,', K_UNCLEAR),
    "the_dev_slice_is_240": ("c2_config", '"dev_n": 760,', '"dev_n": 240,', K_FULLDEV),
    "the_dev_unclear_slice_is_48": ("c2_config", '"dev_unclear_n": 120,', '"dev_unclear_n": 48,', K_FULLDEV),
    "stage1_takes_2400": ("c2_config", '"sft_examples": 3400,', '"sft_examples": 2400,', K_SFT),
    "stage1_rate_is_3e_05": ("c2_config", '"lr_sft": 4.5e-05,', '"lr_sft": 3e-05,', K_SFT),
    "the_big_replay_is_6": ("c2_config", '"replay_big": 9,', '"replay_big": 6,', K_REPLAY),
    "the_ceiling_is_0_95": ("c2_config", '"cal_ceil": 0.9,', '"cal_ceil": 0.95,', K_CAL),
    "the_penalty_is_0": ("c2_config", '"cm_penalty": -1.0,', '"cm_penalty": 0.0,', K_CAL),
    "p_mask_counts_the_token_after_the_number": ("c2_train", "out.append(pos < span[1] and pos + len(t) > span[0] and len(t) > 0)", "out.append(pos <= span[1] and pos + len(t) > span[0] and len(t) > 0)", K_MASK),
    "p_mask_counts_the_token_before_the_number": ("c2_train", "out.append(pos < span[1] and pos + len(t) > span[0] and len(t) > 0)", "out.append(pos < span[1] and pos + len(t) >= span[0] and len(t) > 0)", K_MASK),
    "p_mask_marks_nothing_for_an_empty_token_wrongly": ("c2_train", "out.append(pos < span[1] and pos + len(t) > span[0] and len(t) > 0)", "out.append(pos < span[1] and pos + len(t) > span[0])", K_MASK),
    "factored_swaps_the_two_terms": ("c2_train", "[[c if m else (trace_weight * d if tm else d) for m, tm in zip(mask, tmask)]", "[[d if m else (trace_weight * c if tm else c) for m, tm in zip(mask, tmask)]", K_FACT),
    "factored_centres_calibration_on_the_decision": ("c2_train", "da, ca = group_advantages(dec), group_advantages(cal)", "da, ca = group_advantages(dec), group_advantages(dec)", K_FACT),
    "factored_does_not_centre": ("c2_train", "da, ca = group_advantages(dec), group_advantages(cal)", "da, ca = list(dec), list(cal)", K_FACT),
    "p_span_takes_an_escaped_p_in_the_evidence": ("c2_reward", 'if m.start() == 0 or text[m.start() - 1] != "\\\\":', 'if True:', K_MASK),
    "pick_prefers_fewer_feasible_conditions": ("c2_train", 'return a["feasible"] > b["feasible"]', 'return a["feasible"] < b["feasible"]', K_PICK),
    "pick_takes_any_score_gain": ("c2_train", 'if abs(a["dev_ba_score"] - b["dev_ba_score"]) > self.min_delta:', 'if abs(a["dev_ba_score"] - b["dev_ba_score"]) > 0:', K_PICK),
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
    "the_paid_booking_is_17": ("c2_train", "PAID_TOTAL_CAP = 19.0", "PAID_TOTAL_CAP = 17.0", [("test_the_committed_config_is_run_4s_one_arm_19_dollar_plan",)]),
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
    "seed_valid_json_filter_is_gone": ("c2_pilot", 'out.append("call1")\n    n = r.get("valid_json_n")\n    if not (_num(r.get("valid_json")) and r["valid_json"] >= pf["valid_json_min"] and type(n) is int and n >= pf["valid_json_probe_n"]):\n        out.append("valid_json")\n    if not (_num(r.get("groups_kept"))', 'out.append("call1")\n    n = r.get("valid_json_n")\n    if False:\n        out.append("valid_json")\n    if not (_num(r.get("groups_kept"))', K_SEED),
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
    "a_pilot_may_stop_early": ("c2_train", ', rl_max_steps=n, no_stop_before_step=n,', ', rl_max_steps=n,', K_MODE),
    "the_pilot_steps_ignore_the_flag": ("c2_train", 'n = pf["rl_steps"] if rl_steps is None else rl_steps', 'n = pf["rl_steps"]', K_MODE),
    "the_pilot_steps_refuse_the_maximum": ("c2_train", '1 <= n <= cfg["train"]["rl_max_steps"]', '1 <= n < cfg["train"]["rl_max_steps"]', K_MODE),
    "the_pilot_steps_take_zero": ("c2_train", '1 <= n <= cfg["train"]["rl_max_steps"]', '0 <= n <= cfg["train"]["rl_max_steps"]', K_MODEREF),
    "the_pilot_steps_take_a_bool": ("c2_train", 'not isinstance(n, bool) and 1 <= n', '1 <= n', K_MODEREF),
    "a_pilot_takes_any_rate": ("c2_train", 'if lr_rl is None or lr_rl not in pf["lr_rl_grid"]:', 'if lr_rl is None:', K_MODEREF),
    "the_pilot_batch_at_the_threshold_is_small": ("c2_train", '        big = lr_rl >= pf["lr_rl_big_batch_from"]\n        out["train"]', '        big = lr_rl > pf["lr_rl_big_batch_from"]\n        out["train"]', K_MODE),
    "a_seed_or_pilot_takes_the_pick": ("c2_train", '    if pick:\n        raise', '    if False:\n        raise', K_MODEREF),
    "run_4_takes_pilot_flags": ("c2_train", 'if mode == "run4":\n        if lr_rl is not None or rl_steps is not None:', 'if mode == "run4":\n        if False:', K_MODEREF),
    "the_seed_takes_pilot_flags": ("c2_train", 'if mode in ("seed", *PROBE_MODES):                                  # (the seed probe samples the seed\'s Stage-1 sampler inside the seed\'s own caps, on Stage 1\'s meter)\n        if lr_rl is not None or rl_steps is not None:', 'if mode in ("seed", *PROBE_MODES):                                  # (the seed probe samples the seed\'s Stage-1 sampler inside the seed\'s own caps, on Stage 1\'s meter)\n        if False:', K_MODEREF),
    "the_mode_edits_the_committed_config": ("c2_train", 'out = json.loads(json.dumps(cfg))\n    if mode in ("seed", *PROBE_MODES)', 'out = cfg\n    if mode in ("seed", *PROBE_MODES)', K_MODE),
    "stage1_flags_pass_outside_a_pilot": ("c2_train", 'if args.mode != "pilot" and given and', 'if False and given and', K_MODEREF),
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
    # the verifier's repair of 98afa3f
    "binding_records_vouch_with_any_model": ("c2_train", "    return models.pop() if len(models) == 1 else None", "    return (models - {None}).pop() if models - {None} else None", K_BIND),
    "binding_records_ignore_the_train_log": ("c2_train", "return pre if isinstance(pre, str) and pre and logged <= {pre} else None", "return pre if isinstance(pre, str) and pre else None", K_BIND),
    "binding_records_skip_checkpoint_path": ("c2_train", '        return path in [x.strip() for x in _run_file_text(folder / "checkpoint_path.txt").splitlines()]', "        return False", K_BIND),
    "binding_log_only_any_model": ("c2_train", "return next(iter(logged)) if len(logged) == 1 else None", "return next(iter(sorted(logged))) if logged else None", K_BIND),
    "binding_prereg_with_a_mixed_log": ("c2_train", "and logged <= {pre} else None", "and (not logged or pre in logged) else None", K_BIND),
    "binding_linked_run_files_read": ("c2_train", "if path.is_symlink() or not path.is_file() or", "if not path.is_file() or", K_BIND),
    "binding_records_follow_links": ("c2_train", "if d.is_symlink() or not d.is_dir() or not _folder_names_path(d, path):", "if not d.is_dir() or not _folder_names_path(d, path):", K_BIND),
    "binding_records_skip_final_json": ("c2_train", '        if path in _strings(json.loads(_run_file_text(folder / "final.json"))):', "        if False:", K_BIND),
    "binding_unknown_model_passes": ("c2_train", '        if got is None:\n            return f"{_n(what)}', '        if False:\n            return f"{_n(what)}', K_BIND),
    "binding_other_model_passes": ("c2_train", '        if got != model:\n            return f"{_n(what)}', '        if False:\n            return f"{_n(what)}', K_BIND),
    "binding_client_model_unchecked": ("c2_train", '    if getattr(backend, "model", None) != model:\n        return f"the client', '    if False:\n        return f"the client', K_BIND),
    "binding_stage1_paths_unchecked": ("c2_train", '    if state.get("mode") == "pilot" or state.get("defer_heldout"):\n        return [("the Stage-1 state"', '    if False:\n        return [("the Stage-1 state"', K_BIND),
    "binding_seed_run_paths_unchecked": ("c2_train", '    if state.get("seed_runs"):\n        out = []', '    if False:\n        out = []', K_BIND),
    "client_trainer_omits_base_model": ("c2_train", "create_training_client_from_state(state_path, base_model=self.model)", "create_training_client_from_state(state_path)", K_BINDCLIENT),
    "client_sampler_omits_base_model": ("c2_train", "_TinkerSampler(self._service.create_sampling_client(model_path=path, base_model=self.model)", "_TinkerSampler(self._service.create_sampling_client(model_path=path)", K_BINDCLIENT),
    "client_scorer_omits_base_model": ("c2_train", "c1.TinkerScorer(self._service.create_sampling_client(model_path=path, base_model=self.model)", "c1.TinkerScorer(self._service.create_sampling_client(model_path=path)", K_BINDCLIENT),
    "client_trainer_model_unchecked": ("c2_train", "        if got != self.model:\n            raise RuntimeError", "        if False:\n            raise RuntimeError", K_BINDCLIENT),
    "client_path_model_no_records": ("c2_train", "        return records_model(root, path)\n\n    def trainer_from_state", "        return None\n\n    def trainer_from_state", K_BINDCLIENT),
    "throttle_check_ignores_a_long_piece": ("c2_train", "        elif seconds > self.max_mean * self.window:", "        elif False:", K_THRCALL),
    "throttle_check_limit_is_one_step": ("c2_train", "        elif seconds > self.max_mean * self.window:", "        elif seconds > self.max_mean:", K_THRCALL),
    "throttle_check_ignores_backoff": ("c2_train", "        if self.backoff_s > self.max_backoff:\n            stop = ThrottleStop", "        if False:\n            stop = ThrottleStop", K_THRCALL),
    "a_timeout_is_no_throttle": ("c2_train", "    if isinstance(exc, TimeoutError) or getattr(", "    if getattr(", K_THRCALL),
    "a_429_is_no_throttle": ('c2_train', 'or getattr(exc, "status_code", None) == 429 or getattr(getattr(', 'or getattr(getattr(', K_THRCALL),
    "a_429_response_is_no_throttle": ("c2_train", ' or getattr(getattr(exc, "response", None), "status_code", None) == 429', "", K_THRCALL),
    "a_paid_error_becomes_a_throttle": ("c2_train", '    if getattr(ctx, "throttle", None) is None:\n        return None\n    if is_throttle_error(exc):', '    if False:\n        return None\n    if is_throttle_error(exc):', K_THRCALL),
    "stage1_step_hook_off": ("c2_train", '            if getattr(ctx, "throttle", None) is not None:                            # Stage 1\'s steps', '            if False:                            # Stage 1\'s steps', K_S1THR),
    "stage1_given_up_call_is_an_error": ("c2_train", "        stop = exc if isinstance(exc, ThrottleStop) else as_throttle_stop(ctx, exc)\n        if stop is None:", "        stop = exc if isinstance(exc, ThrottleStop) else None\n        if stop is None:", K_S1THR),
    "stage1_stop_saves_nothing": ("c2_train", '        stop.saved = throttle_save(ctx, trainer, meter, f"c2-stage1-throttle-step{steps:04d}")', "        stop.saved = None", K_S1THR),
    "stage1_stop_named_rl": ("c2_train", '        ctx.state["throttle"] = {"stage": "stage1", "step": steps, "reason": stop.reason', '        ctx.state["throttle"] = {"stage": "rl", "step": steps, "reason": stop.reason', K_S1THR),
    "stage1_save_unchecked": ("c2_train", '        throttle_check(ctx, "stage1_save_state", began)', "        pass", K_S1THR),
    "stage1_sampler_save_unchecked": ("c2_train", '        throttle_check(ctx, "stage1_save_sampler", began)', "        pass", K_S1THR),
    "eval_window_unchecked": ("c2_train", "                throttle_check(ctx, call, began)                   # a free run's evaluation", "                pass                   # a free run's evaluation", K_EVALTHR),
    "eval_clock_never_restarts": ("c2_train", "                began = time.monotonic()\n        drain()\n    except Exception as exc:", "        drain()\n    except Exception as exc:", K_EVALTHR),
    "eval_last_window_unchecked": ("c2_train", "    throttle_check(ctx, call, began)\n    m = eval_metrics", "    m = eval_metrics", K_EVALTHR),
    "eval_given_up_is_an_error": ("c2_train", "        stop = as_throttle_stop(ctx, exc, call)\n        if stop is None:", "        stop = None\n        if stop is None:", K_EVALTHR),
    "eval_given_up_unnamed": ("c2_train", "        stop = as_throttle_stop(ctx, exc, call)", "        stop = as_throttle_stop(ctx, exc)", K_EVALTHR),
    "a_given_up_stop_names_no_piece": ("c2_train", "        stop.where = where\n        return stop", "        return stop", K_EVALTHR + K_CALL1THR),
    "call1_unchecked": ("c2_train", '    throttle_check(ctx, "call1_eval", began)', "    pass", K_CALL1THR),
    "call1_given_up_is_an_error": ("c2_train", '        stop = as_throttle_stop(ctx, exc, "call1_eval")\n        if stop is None:', "        stop = None\n        if stop is None:", K_CALL1THR),
    "call1_given_up_unnamed": ("c2_train", '        stop = as_throttle_stop(ctx, exc, "call1_eval")', "        stop = as_throttle_stop(ctx, exc)", K_CALL1THR),
    "seed_runs_shape_unchecked": ("c2_train", '(("shape", "run shape (final.json shape, the RL seed aside)"), ', "(", K_SEEDSAME),
    "seed_runs_config_unchecked": ("c2_train", '("config_sha256", "config hash (prereg.json config_sha256)"), ', "", K_SEEDSAME),
    "seed_runs_code_unchecked": ("c2_train", ', ("code", "code version (prereg.json code.git_head and code.sha256)")', "", K_SEEDSAME),
    "seed_runs_no_code_counts_as_shared": ("c2_train", "if same[0][key] is None or same[0][key] in ((None, None),) or", "if same[0][key] is None or", K_SEEDSAME),
    "seed_runs_shape_holds_the_rl_seed": ("c2_train", 'if k != "rl_seed"} if isinstance', 'if True} if isinstance', K_SEEDSAME),
    "heldout_record_overwrites": ("c2_train", "        os.link(tmp, path)", "        path.unlink(missing_ok=True)\n        os.link(tmp, path)", K_HREC),
    "heldout_record_leaves_its_temporary_file": ("c2_train", "    finally:\n        os.unlink(tmp)", "    finally:\n        pass", K_HREC),
    "trace_span_no_whitespace": ("c2_reward", "        while j < n and text[j] in _JSON_WS:", "        while False:", K_TRACEC),
    "trace_span_trace_first_only": ("c2_reward", "            _, i = dec.raw_decode(text, i)", "            return None", K_TRACEC),
    "trace_span_any_value": ("c2_reward", "                if i >= n or text[i] != '\"':\n                    return None", "                if i >= n:\n                    return None", K_TRACEC),
    "p_span_spaced_colon_only": ("c2_reward", """_P_FIELD = re.compile(r'"p_leak"\\s*:\\s*(""", """_P_FIELD = re.compile(r'"p_leak": (""", K_TRACEC),
    # the seed probe (Carbon tinker-run4-seedstop-2, option C: a pre-pilot amendment)
    "vjn_count_unchecked": ("c2_pilot", ' and type(n) is int and n >= pf["valid_json_probe_n"]):', "):", K_VJN),
    "vjn_count_floor_lowered": ("c2_pilot", 'n >= pf["valid_json_probe_n"]):', 'n >= 60):', K_VJN),
    "vjn_seed_alone_counts_as_many": ("c2_pilot", 'r["valid_json_n"] = r.get("valid_json_n", (seed.get("stage1_gate") or {}).get("n"))', 'r["valid_json_n"] = 10 ** 6', K_VJN),
    "vjn_probe_of_another_sampler": ("c2_pilot", 'if pr.get("sampler") != r.get("stage1_sampler") or (', 'if (', K_VJN),
    "vjn_probe_of_another_seed_run": ("c2_pilot", '(seed_name is not None and pr.get("seed_run") != seed_name) or ', '', K_VJN),
    "vjn_probe_of_another_model": ("c2_pilot", ' or probe.get("base_model") != seed.get("base_model"):', ':', K_VJN),
    "vjn_probe_run_unchecked": ("c2_pilot", 'if probe.get("mode") != "seed-probe" or type(probe.get("exit_code")) is not int or probe.get("exit_code") != 0 or not isinstance(pr, dict):', 'if not isinstance(pr, dict):', K_VJN),
    "vjn_probe_text_exit_code": ("c2_pilot", 'type(probe.get("exit_code")) is not int or probe.get("exit_code") != 0', 'probe.get("exit_code") not in (0, "0")', K_VJN),
    "vjn_command_drops_the_probe": ("c2_pilot", "res = seed_from_run(cfg, seed, probe, name) if args.seed_only", "res = seed_from_run(cfg, seed, None, name) if args.seed_only", K_PROBECMD),
    "vjn_command_skips_the_seed_name": ("c2_pilot", "    name = Path(args.seed_run).name", "    name = None", K_PROBECMD),
    "vjn_seed_record_drops_its_count": ("c2_train", '"valid_json_n": gate["n"], ', '"valid_json_n": 10 ** 6, ', K_RSEED),
    "probe_bind_any_mode": ("c2_train", 'if f.get("mode") != "seed" or type(f.get("exit_code")) is not int', 'if type(f.get("exit_code")) is not int', K_PROBEBIND),
    "probe_bind_any_exit": ("c2_train", 'or f.get("exit_code") != 0 or f.get("free_tier") is not True or not (', 'or f.get("free_tier") is not True or not (', K_PROBEBIND),
    "probe_bind_text_exit": ("c2_train", 'if f.get("mode") != "seed" or type(f.get("exit_code")) is not int or', 'if f.get("mode") != "seed" or', K_PROBEBIND),
    "probe_bind_paid_seed": ("c2_train", 'or f.get("free_tier") is not True or not (isinstance(sampler, str)', 'or not (isinstance(sampler, str)', K_PROBEBIND),
    "probe_bind_any_sampler": ("c2_train", 'not (isinstance(sampler, str) and sampler.startswith("tinker://")):\n        return None, f"the seed run', 'not isinstance(sampler, str):\n        return None, f"the seed run', K_PROBEBIND),
    "probe_bind_final_model_only": ("c2_train", 'if f.get("base_model") != model or folder_model(d) != model:\n        return None, f"the seed run', 'if f.get("base_model") != model:\n        return None, f"the seed run', K_PROBEBIND),
    "probe_bind_records_only": ("c2_train", 'if f.get("base_model") != model or folder_model(d) != model:\n        return None, f"the seed run', 'if folder_model(d) != model:\n        return None, f"the seed run', K_PROBEBIND),
    "probe_bind_follows_links": ("c2_train", "if (Path(root) / seed_id).is_symlink() or d.is_symlink() or not d.is_dir():", "if not d.is_dir():", K_PROBEBIND),
    "probe_binding_skips_the_sampler": ("c2_train", "        return [(\"the probed seed's Stage-1 sampler\", state[\"probe_of\"][\"sampler\"])]", "        return []", K_PROBEBIND),
    "probe_items_any_size": ("c2_train", "    if len(items) < n:\n        raise ValueError(f\"the seed probe needs", "    if False:\n        raise ValueError(f\"the seed probe needs", K_PROBEITEMS),
    "probe_items_take_held_out": ("c2_train", '    if data["heldout"] or any(it.get("split") != "dev" for it in items):\n        raise ValueError("the seed probe takes', '    if False:\n        raise ValueError("the seed probe takes', K_PROBEITEMS),
    "probe_items_held_out_loaded_ok": ("c2_train", '    if data["heldout"] or any(it.get("split") != "dev" for it in items):\n        raise ValueError("the seed probe takes', '    if any(it.get("split") != "dev" for it in items):\n        raise ValueError("the seed probe takes', K_PROBEITEMS),
    "probe_items_fewer": ("c2_train", '    items = data["dev"][:n]', '    items = data["dev"][:60]', K_PROBEITEMS),
    "probe_run_on_another_meter": ("c2_train", 'res = evaluate(ctx, sampler, items, ctx.meters["stage1"], 0.0, "seed_probe")', 'res = evaluate(ctx, sampler, items, ctx.meters["rl"], 0.0, "seed_probe")', K_PROBEITEMS),
    "probe_run_counts_every_row": ("c2_train", '    valid = sum(1 for r in res["rows"] if r["verdict"] is not None)', '    valid = len(res["rows"])', K_PROBEITEMS),
    "probe_mode_paid_or_dry": ("c2_train", '    if args.mode == "seed-probe" and not getattr(args, "free_tier", False):', "    if False:", K_PROBEMODE),
    "probe_mode_flag_unpaired": ("c2_train", '    if (args.mode in PROBE_MODES) != (probe is not None):', "    if False:", K_PROBEMODE),
    "probe_mode_other_caps": ("c2_train", '    if mode in ("seed", *PROBE_MODES):', '    if mode == "seed":', K_PROBEMODE),
    "probe_fits_unchecked": ("c2_train", 'return {"probe": est["probe"] <= caps["stage1_sft"],', 'return {"probe": True,', K_PROBEMODE),
    "probe_fits_no_reserve": ('c2_train', '"total": est["probe"] + caps["unmetered_reserve"] <= caps["total"]}', '"total": True}', K_PROBEMODE),
    "probe_count_floor_lowered": ("c2_train", '"pilot.valid_json_probe_n": (200, 10000,', '"pilot.valid_json_probe_n": (1, 10000,', K_PROBEMODE),
    # run 4's Stage-1-only held-out read (Carbon tinker-run4-pilots-1 ruling A)
    's1o_note_unchecked': ("c2_train", 'if STAGE1_ONLY_NOTE not in cfg["run4"]["design_changes"]:', 'if False:', K_S1O_REC),
    's1o_seed_unchecked': ("c2_train", '    seed, why = seed_probe_problem(root, seed_id, model)\n    if why:', '    seed, why = seed_probe_problem(root, seed_id, model)\n    if False:', K_S1O_REC),
    's1o_probe_follows_links': ("c2_train", 'if (Path(root) / probe_id).is_symlink() or d.is_symlink() or not d.is_dir():', 'if not d.is_dir():', K_S1O_REC),
    's1o_probe_no_record': ("c2_train", 'if not isinstance(p, dict) or f.get("mode") != "seed-probe"', 'if f.get("mode") != "seed-probe"', K_S1O_REC),
    's1o_probe_any_mode': ("c2_train", 'or f.get("mode") != "seed-probe" or type(', 'or type(', K_S1O_REC),
    's1o_probe_bool_exit': ("c2_train", 'or f.get("mode") != "seed-probe" or type(f.get("exit_code")) is not int or f.get("exit_code") != 0', 'or f.get("mode") != "seed-probe" or f.get("exit_code") != 0', K_S1O_REC),
    's1o_probe_any_exit': ("c2_train", 'or f.get("exit_code") != 0 or f.get("free_tier") is not True:', 'or f.get("free_tier") is not True:', K_S1O_REC),
    's1o_probe_paid': ("c2_train", 'or f.get("exit_code") != 0 or f.get("free_tier") is not True:', 'or f.get("exit_code") != 0:', K_S1O_REC),
    's1o_probe_final_model_only': ("c2_train", 'if f.get("base_model") != model or folder_model(d) != model:\n        return None, f"the seed probe run', 'if f.get("base_model") != model:\n        return None, f"the seed probe run', K_S1O_REC),
    's1o_probe_records_only': ("c2_train", 'if f.get("base_model") != model or folder_model(d) != model:\n        return None, f"the seed probe run', 'if folder_model(d) != model:\n        return None, f"the seed probe run', K_S1O_REC),
    's1o_probe_other_seed': ("c2_train", 'if p.get("seed_run") != seed_id or p.get("sampler") != seed["sampler"]:', 'if p.get("sampler") != seed["sampler"]:', K_S1O_REC),
    's1o_probe_other_sampler': ("c2_train", 'if p.get("seed_run") != seed_id or p.get("sampler") != seed["sampler"]:', 'if p.get("seed_run") != seed_id:', K_S1O_REC),
    's1o_probe_count_unchecked': ("c2_train", 'type(n) is int and n >= pf["valid_json_probe_n"] and type(v)', 'type(v)', K_S1O_REC),
    's1o_probe_count_floor': ("c2_train", 'n >= pf["valid_json_probe_n"] and type(v)', 'n >= 60 and type(v)', K_S1O_REC),
    's1o_probe_count_any_number': ("c2_train", 'type(n) is int and n >=', 'isinstance(n, (int, float)) and n >=', K_S1O_REC),
    's1o_probe_rate_unchecked': ("c2_train", ' and type(v) in (int, float) and math.isfinite(v) and v >= pf["valid_json_min"]', '', K_S1O_REC),
    's1o_probe_rate_floor': ("c2_train", 'v >= pf["valid_json_min"]):\n        return None, f"the seed probe run', 'v >= 0.98):\n        return None, f"the seed probe run', K_S1O_REC),
    's1o_probe_rate_any_type': ("c2_train", 'and type(v) in (int, float) and math.isfinite(v)', 'and v is not None', K_S1O_REC),
    's1o_binding_skips_the_sampler': ("c2_train", '        return [("the seed\'s Stage-1 sampler", state["stage1_only"]["sampler"])]', '        return []', K_S1O_REC),
    's1o_flags_unpaired': ("c2_train", '    if (hs is None) != (hp is None):', '    if False:', K_S1O_FLAGS),
    's1o_flags_dry_or_paid': ("c2_train", '        if hs is not None or hp is not None:\n            out.append("--heldout-seed-run and --heldout-probe-run are a --free-tier', '        if False:\n            out.append("--heldout-seed-run and --heldout-probe-run are a --free-tier', K_S1O_FLAGS),
    's1o_flags_allow_paid': ("c2_train", '        if bool(args.paid):\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --paid")', '        if False:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --paid")', K_S1O_FLAGS),
    's1o_flags_allow_seed_runs': ("c2_train", '        if seeds is not None:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --seed-runs")', '        if False:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --seed-runs")', K_S1O_FLAGS),
    's1o_flags_allow_defer_heldout': ("c2_train", '        if bool(defer):\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --defer-heldout")', '        if False:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --defer-heldout")', K_S1O_FLAGS),
    's1o_flags_allow_rl_seed': ("c2_train", '        if rl is not None:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --rl-seed")', '        if False:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --rl-seed")', K_S1O_FLAGS),
    's1o_flags_allow_pilot_winner': ("c2_train", '        if getattr(args, "pilot_winner", None) is not None:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --pilot-winner")', '        if False:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --pilot-winner")', K_S1O_FLAGS),
    's1o_flags_allow_pilot_kl': ("c2_train", '        if getattr(args, "pilot_kl", None) is not None:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --pilot-kl")', '        if False:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --pilot-kl")', K_S1O_FLAGS),
    's1o_flags_allow_stage1_state': ("c2_train", '        if args.stage1_state is not None:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --stage1-state")', '        if False:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --stage1-state")', K_S1O_FLAGS),
    's1o_flags_allow_stage1_sampler': ("c2_train", '        if args.stage1_sampler is not None:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --stage1-sampler")', '        if False:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --stage1-sampler")', K_S1O_FLAGS),
    's1o_flags_allow_other_mode': ("c2_train", '        if args.mode != "run4":\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take a --mode other than run4")', '        if False:\n            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take a --mode other than run4")', K_S1O_FLAGS),
    's1o_gates_ece_unchecked': ("c2_train", 'num(ece) and ece <= g["ece_max"] and num(brier)', 'num(brier)', K_S1O_GATES),
    's1o_gates_ece_limit_strict': ("c2_train", 'ece <= g["ece_max"] and num(brier)', 'ece < g["ece_max"] and num(brier)', K_S1O_GATES),
    's1o_gates_c1_brier_unchecked': ("c2_train", ' and brier < g["c1_pit_audit_heldout_brier"]), "reference_brier": None', '), "reference_brier": None', K_S1O_GATES),
    's1o_gates_c1_brier_limit_loose': ("c2_train", 'brier < g["c1_pit_audit_heldout_brier"]), "reference_brier": None', 'brier <= g["c1_pit_audit_heldout_brier"]), "reference_brier": None', K_S1O_GATES),
    's1o_gates_any_value_a_number': ("c2_train", '    num = lambda x: type(x) in (int, float) and math.isfinite(x)\n    gates[', '    num = lambda x: x is not None\n    gates[', K_S1O_GATES),
    's1o_gates_na_recorded_as_pass': ("c2_train", '"vs_reference": STAGE1_ONLY_NA,', '"vs_reference": "pass",', K_S1O_GATES),
    's1o_gates_calibration_left_failed': ("c2_train", '    gates["calibration"].update({"pass": bool(', '    gates["calibration"].update({"was": bool(', K_S1O_GATES),
    's1o_gates_all_pass_from_compute_gates': ("c2_train", '    ok = all(v["pass"] for v in gates.values())\n    return {"gates": gates, "all_pass": ok, "verdict": "C2 GATES PASS" if ok else "C2 GATES FAIL", "stage1_only": True}', '    ok = out["all_pass"]\n    return {"gates": gates, "all_pass": ok, "verdict": "C2 GATES PASS" if ok else "C2 GATES FAIL", "stage1_only": True}', K_S1O_GATES),
    's1o_run_not_dispatched': ("c2_train", '    if ctx.state.get("stage1_only"):\n        return run_stage1_only_heldout(ctx, result)', '    if False:\n        return run_stage1_only_heldout(ctx, result)', K_S1O_RUN),
    's1o_run_other_meter': ("c2_train", 'ev = final_eval(ctx, "stage1_seed", rec["sampler"], ctx.meters["stage1"], None)', 'ev = final_eval(ctx, "stage1_seed", rec["sampler"], ctx.meters["rl"], None)', K_S1O_RUN),
    's1o_run_plain_gates': ("c2_train", 'ev.update(stage1_only_gates(ev["heldout"], ev["call1_heldout_ba"], ctx.cfg["gates"], ev["beats_best_constant"]))', 'ev.update(compute_gates(ev["heldout"], {"brier": None}, ev["call1_heldout_ba"], ctx.cfg["gates"], ev["beats_best_constant"]))', K_S1O_RUN),
    's1o_run_cap_unnamed': ("c2_train", '        result["stopped_at"] = "stage1_seed_heldout_eval"', '        pass', K_S1O_RUN),
    # run 5's free dev diagnostic of the seed (Carbon tinker-run5-design-1, ruling 2)
    'dd_not_a_mode': ("c2_train", 'MODES = ("run4", "seed", "pilot", "seed-probe", "dev-diagnostic")', 'MODES = ("run4", "seed", "pilot", "seed-probe")', K_DD_MODE),
    'dd_not_free_only': ("c2_train", '    if args.mode == "dev-diagnostic" and not getattr(args, "free_tier", False):', '    if False:', K_DD_MODE),
    'dd_takes_no_seed_run': ("c2_train", 'PROBE_MODES = ("seed-probe", "dev-diagnostic")', 'PROBE_MODES = ("seed-probe",)', K_DD_MODE),
    'dd_fits_as_a_seed': ("c2_train", "    if mode in PROBE_MODES:                                          # the probe's own answers", '    if mode == "seed-probe":                                          # the probe\'s own answers', K_DD_MODE),
    'dd_items_are_the_probes': ("c2_train", '    return diag_items(data) if mode == "dev-diagnostic" else probe_items(cfg, data)', '    return probe_items(cfg, data)', K_DD_RUN),
    'dd_items_empty_ok': ("c2_train", '    if not items:\n        raise ValueError("the dev diagnostic needs', '    if False:\n        raise ValueError("the dev diagnostic needs', K_DD_RUN),
    'dd_items_held_out_loaded_ok': ("c2_train", '    if data["heldout"] or any(it.get("split") != "dev" for it in items):\n        raise ValueError("the dev diagnostic takes', '    if any(it.get("split") != "dev" for it in items):\n        raise ValueError("the dev diagnostic takes', K_DD_RUN),
    'dd_items_non_dev_ok': ("c2_train", '    if data["heldout"] or any(it.get("split") != "dev" for it in items):\n        raise ValueError("the dev diagnostic takes', '    if data["heldout"]:\n        raise ValueError("the dev diagnostic takes', K_DD_RUN),
    'dd_cost_prices_the_probe': ("c2_train", 'for it in mode_items(cfg, data, mode))', 'for it in probe_items(cfg, data))', K_DD_RUN),
    'dd_not_dispatched': ("c2_train", '    if mode == "dev-diagnostic":\n        return run_dev_diagnostic(ctx, result)', '    if False:\n        return run_dev_diagnostic(ctx, result)', K_DD_RUN),
    'dd_other_meter': ("c2_train", 'res = evaluate(ctx, sampler, items, ctx.meters["stage1"], 0.0, "dev_diagnostic")', 'res = evaluate(ctx, sampler, items, ctx.meters["rl"], 0.0, "dev_diagnostic")', K_DD_RUN),
    'dd_other_call_name': ("c2_train", 'res = evaluate(ctx, sampler, items, ctx.meters["stage1"], 0.0, "dev_diagnostic")', 'res = evaluate(ctx, sampler, items, ctx.meters["stage1"], 0.0, "seed_probe")', K_DD_RUN),
    'dd_rows_not_saved': ("c2_train", '    (ctx.run_dir / "dev_diag_rows.jsonl").write_text(', '    (ctx.run_dir / "dev_diag_rows.txt").write_text(', K_DD_RUN),
    'dd_summary_not_saved': ("c2_train", '    (ctx.run_dir / "dev_diag_summary.json").write_text(', '    (ctx.run_dir / "dev_diag_summary.txt").write_text(', K_DD_RUN),
    'dd_binding_loads_c1': ("c2_train", '    if state.get("mode") in PROBE_MODES:\n        return [("the probed seed\'s Stage-1 sampler"', '    if state.get("mode") == "seed-probe":\n        return [("the probed seed\'s Stage-1 sampler"', K_DD_MODE),
    'dd_answer_pass_as_leak': ("c2_train", 'DIAG_ANSWER = {"FAIL_LEAK": "LEAK", "PASS": "CLEAN", "ABSTAIN": "UNCLEAR"}', 'DIAG_ANSWER = {"FAIL_LEAK": "LEAK", "PASS": "LEAK", "ABSTAIN": "UNCLEAR"}', K_DD_SUM),
    'dd_answer_abstain_as_clean': ("c2_train", 'DIAG_ANSWER = {"FAIL_LEAK": "LEAK", "PASS": "CLEAN", "ABSTAIN": "UNCLEAR"}', 'DIAG_ANSWER = {"FAIL_LEAK": "LEAK", "PASS": "CLEAN", "ABSTAIN": "CLEAN"}', K_DD_SUM),
    'dd_bin_last_open': ("c2_train", '    return min(DIAG_BINS - 1, int(p * DIAG_BINS))', '    return int(p * DIAG_BINS)', K_DD_SUM),
    'dd_bin_rounds': ("c2_train", '    return min(DIAG_BINS - 1, int(p * DIAG_BINS))', '    return min(DIAG_BINS - 1, round(p * DIAG_BINS))', K_DD_SUM),
    'dd_recall_leak_over_all': ("c2_train", 'share(c["LEAK"]["LEAK"], n["LEAK"])', 'share(c["LEAK"]["LEAK"], len(rs))', K_DD_SUM),
    'dd_recall_clean_over_all': ("c2_train", 'share(c["CLEAN"]["CLEAN"], n["CLEAN"])', 'share(c["CLEAN"]["CLEAN"], len(rs))', K_DD_SUM),
    'dd_abstain_counts_truth': ("c2_train", 'share(sum(1 for r in rs if r["answer"] == "UNCLEAR"), len(rs))', 'share(sum(1 for r in rs if r["truth"] == "UNCLEAR"), len(rs))', K_DD_SUM),
    'dd_miss_direction_swapped': ("c2_train", '"to_leak": sum(1 for r in u if r["answer"] == "LEAK"), "to_clean": sum(1 for r in u if r["answer"] == "CLEAN")', '"to_leak": sum(1 for r in u if r["answer"] == "CLEAN"), "to_clean": sum(1 for r in u if r["answer"] == "LEAK")', K_DD_SUM),
    'dd_miss_invalid_unseen': ("c2_train", ', "invalid": sum(1 for r in u if not r["valid"])}', ', "invalid": 0}', K_DD_SUM),
    'dd_confusion_answer_by_truth': ("c2_train", 'return {t: {a: sum(1 for r in rs if r["truth"] == t and r["answer"] == a) for a in DIAG_TRUTHS} for t in DIAG_TRUTHS}', 'return {t: {a: sum(1 for r in rs if r["truth"] == a and r["answer"] == t) for a in DIAG_TRUTHS} for t in DIAG_TRUTHS}', K_DD_SUM),
    'dd_invalid_counts_valid': ("c2_train", 'return {t: sum(1 for r in rs if r["truth"] == t and not r["valid"]) for t in DIAG_TRUTHS}', 'return {t: sum(1 for r in rs if r["truth"] == t and r["valid"]) for t in DIAG_TRUTHS}', K_DD_SUM),
    'dd_share_zero_not_none': ("c2_train", '        return num / den if den else None', '        return num / den if den else 0.0', K_DD_SUM),
    'dd_histogram_keyed_backwards': ("c2_train", 'hist[f"{r[\'truth\']}->{r[\'answer\']}"][diag_bin(r["probability"])] += 1', 'hist[f"{r[\'answer\']}->{r[\'truth\']}"][diag_bin(r["probability"])] += 1', K_DD_SUM),
    'dd_histogram_takes_invalid': ("c2_train", '        if r["valid"]:\n            hist[', '        if True:\n            hist[', K_DD_SUM),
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


def _apply_mutant(monkeypatch, file, old, new):
    """A code mutant replaces the module's global of this file; a `c2_config` mutant (a committed number edited in c2_config.json's text) replaces the test's CFG, PF and G."""
    me = sys.modules[__name__]
    if file == "c2_config":
        text = (GYM / "c2_config.json").read_text(encoding="utf-8")
        assert text.count(old) == 1, old
        cfg = json.loads(text.replace(old, new, 1))
        for name, v in (("CFG", cfg), ("PF", cfg["pilot"]), ("G", cfg["gates"])):
            monkeypatch.setattr(me, name, v)
    else:
        monkeypatch.setattr(me, _GLOBAL_OF[file], _mutant(file, old, new))
    return me


@pytest.mark.parametrize("mid", sorted(MUT4))
def test_each_run4_mutant_is_killed(mid, monkeypatch):
    file, old, new, killers = MUT4[mid]
    me = _apply_mutant(monkeypatch, file, old, new)
    assert _run_killers(me, killers) is not None, f"mutant {mid} survived"


@pytest.mark.parametrize("mid", sorted(MUT4))
def test_a_no_op_edit_of_each_run4_mutant_site_survives_every_killer(mid, monkeypatch):
    file, old, new, killers = MUT4[mid]
    me = _apply_mutant(monkeypatch, file, old, old)
    assert _run_killers(me, killers) is None
