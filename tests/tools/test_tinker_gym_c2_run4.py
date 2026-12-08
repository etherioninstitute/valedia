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
