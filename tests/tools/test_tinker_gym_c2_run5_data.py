"""The run-5 data of C2 (tools/tinker_gym/c2_run5_data.py): the composition of Train and Dev, rescued pairs, meta.scope, twin links, the UNCLEAR kinds and their
dual witnesses, disjointness, the reproducible build, the files and the manifest. Offline: no network, no credentials, no sealed file; the held-out file is never read."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import random
import re
import sys
import types
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
GYM = REPO / "tools" / "tinker_gym"


def _load(name, file=None):
    spec = importlib.util.spec_from_file_location(f"_gym_r5d_test_{name}_{abs(hash(file))}", file or GYM / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


D = _load("c2_run5_data")
T = D.T
CFG = T.load_config()
if (REPO.parent / "data4").is_dir():                                                    # (run 4's data beside the worktree: read-only references; the default is home-relative)
    D.DATA4_DIR = REPO.parent / "data4"

SMALL = ({f: 2 for f in D.TRAIN_FAMILIES5}, {u: 3 for u in D.TRAIN_UNCLEAR5}, {f: 2 for f in D.DEV_FAMILIES5}, {u: 3 for u in D.DEV_UNCLEAR5})


# ------------------------------------------------------------------------------------------------------------ the real build, once

@pytest.fixture(scope="module")
def built():
    b = D.build_splits(CFG)
    return {"builds": b, "stats": D.check_composition(b), "train": b["train"].items, "dev": b["dev"].items}


@pytest.fixture(scope="module")
def small():
    return D.build_splits(CFG, quotas=SMALL)


def test_the_families_are_the_tickets_and_train_and_dev_are_apart():
    assert len(D.TRAIN_FAMILIES5) == 31 and len(set(D.TRAIN_FAMILIES5)) == 31 and len(D.DEV_FAMILIES5) == 10 and len(set(D.DEV_FAMILIES5)) == 10
    assert set(T.TRAIN_FAMILIES) <= set(D.TRAIN_FAMILIES5) and len(T.TRAIN_FAMILIES) == 20
    assert set(D.MOVED_TO_TRAIN) | set(D.NEW_TRAIN) == set(D.TRAIN_FAMILIES5) - set(T.TRAIN_FAMILIES)
    assert set(D.TRAIN_FAMILIES5).isdisjoint(D.DEV_FAMILIES5)
    assert set(D.DEV_FAMILIES5) == set(T.DEV_FAMILIES) | {"self_join_key_offset", "resample_closed_label"} and "lagged_helper_net" in D.MOVED_TO_TRAIN
    assert D.DEV_HARD5 == ("label_rolling", "visible_callable", "qcut_bucket", "self_join_key_offset", "resample_closed_label")
    assert len(D.TRAIN_UNCLEAR5) == 11 and len(D.DEV_UNCLEAR5) == 4 and set(D.TRAIN_UNCLEAR5).isdisjoint(D.DEV_UNCLEAR5)
    assert set(D.DEV_UNCLEAR5) == {"unclear_config_object", "unclear_callable_argument", "unclear_partial", "unclear_sort_key"}
    assert sum(D.TRAIN_PAIRS.values()) == 2200 and sum(D.TRAIN_UNCLEAR_ITEMS.values()) == 1100 and sum(D.DEV_PAIRS.values()) == 500 and sum(D.DEV_UNCLEAR_ITEMS.values()) == 250
    assert all(D.DEV_PAIRS[f] == 70 for f in ("self_join_key_offset", "resample_closed_label")) and all(D.DEV_PAIRS[f] == 45 for f in T.DEV_FAMILIES)
    assert set(D.TRAIN_PAIRS) == set(D.TRAIN_FAMILIES5) and set(D.TRAIN_UNCLEAR_ITEMS) == set(D.TRAIN_UNCLEAR5)


def test_the_built_train_and_dev_have_the_composition_of_the_ticket(built):
    t, d = built["stats"]["train"], built["stats"]["dev"]
    assert (t["items"], t["pairs"], t["leak"], t["clean"], t["unclear"]) == (5500, 2200, 2200, 2200, 1100) and t["unclear_share"] == 0.2
    assert (d["items"], d["pairs"], d["leak"], d["clean"], d["unclear"]) == (1250, 500, 500, 500, 250) and d["unclear_share"] == 0.2
    assert set(t["pairs_by_family"]) == set(D.TRAIN_FAMILIES5) and set(d["pairs_by_family"]) == set(D.DEV_FAMILIES5)
    assert t["pairs_by_family"] == dict(sorted(D.TRAIN_PAIRS.items())) and d["pairs_by_family"] == dict(sorted(D.DEV_PAIRS.items()))
    assert t["unclear_by_family"] == dict(sorted(D.TRAIN_UNCLEAR_ITEMS.items())) and d["unclear_by_family"] == dict(sorted(D.DEV_UNCLEAR_ITEMS.items()))
    assert t["visible_share"] <= 0.12 and abs(t["rescued_share"] - 0.65) <= 0.03 and t["lag_window_anchor_rescued_share"] >= 0.85
    assert set(t["scope"]) == set(d["scope"]) == set(D.SCOPES)


def test_every_item_has_a_scope_and_twins_share_file_family_scope_and_opposite_truth(built):
    for name in ("train", "dev"):
        items = built[name]
        by = {i["id"]: i for i in items}
        assert len(by) == len(items)
        for it in items:
            m = it["meta"]
            assert m["scope"] in D.SCOPES and m.get("miss") is not True and it["split"] == name
            if it["truth"] == "UNCLEAR":
                assert it["twin"] is None and it["pair"] is None
                continue
            tw = by[it["twin"]]
            assert tw["twin"] == it["id"] and {tw["truth"], it["truth"]} == {"LEAK", "CLEAN"}
            assert tw["family"] == it["family"] and tw["meta"]["scope"] == m["scope"] and tw["pair"] == it["pair"] and tw["split"] == it["split"]
            assert isinstance(m["rescued"], bool) and m["rescued"] == tw["meta"]["rescued"]
        assert Counter(i["truth"] for i in items if i["truth"] != "UNCLEAR")["LEAK"] == Counter(i["truth"] for i in items if i["truth"] != "UNCLEAR")["CLEAN"]


def test_scope_is_by_family_and_by_code_for_the_readers():
    mk = lambda fam, code="": {"family": fam, "code": code}                                  # noqa: E731
    assert D.scope_of(mk("group_aggregate")) == "grp" and D.scope_of(mk("centered_window")) == "win" and D.scope_of(mk("shift_align")) == "row"
    assert D.scope_of(mk("full_sample_scale")) == "glob" and D.scope_of(mk("visible_helper", "out = x.rolling(5, center=True).mean()")) == "win"
    assert D.scope_of(mk("unclear_setting", "out = x.shift(LAG)")) == "row" and D.scope_of(mk("visible_setting", "g = x.groupby(df['ts'] // 5).transform('mean')")) == "grp"
    assert D.scope_of(mk("unclear_helper_scale", "out = (x - x.mean()) / x.std()")) == "glob"
    assert set(D._FAMILY_SCOPE.values()) == set(D.SCOPES)


def test_no_snippet_template_or_pivot_is_in_both_splits_and_ids_are_unique(built):
    ov = T.split_overlap(built["train"], built["dev"])
    assert not any(ov.values()), {k: len(v) for k, v in ov.items()}
    ids = [i["id"] for i in built["train"] + built["dev"]]
    assert len(ids) == len(set(ids)) and all(i.startswith("c2-train5-") for i in ids[:1]) and all(i["id"].startswith("c2-dev5-") for i in built["dev"])
    assert {i["family"] for i in built["train"]}.isdisjoint({i["family"] for i in built["dev"]})
    assert {i["template"] for i in built["train"]}.isdisjoint({i["template"] for i in built["dev"]})


def test_pairs_execute_as_labelled_and_unclear_items_have_a_dual_witness(built):
    """Re-run the repo's own detectors on items of every family (and every UNCLEAR kind): a LEAK twin leaks, a CLEAN twin does not, an UNCLEAR item's two completions disagree."""
    by_fam, n_pairs = {}, 0
    for it in built["train"] + built["dev"]:
        by_fam.setdefault((it["family"], it["truth"] == "UNCLEAR"), []).append(it)
    for (fam, is_unclear), items in sorted(by_fam.items()):
        for it in items[:6 if is_unclear else 10]:
            if is_unclear:
                verdict, parts = T.executed_unclear(it["detector"], it["code"], it["meta"]["completions"], CFG)
                assert verdict == "UNCLEAR" and sorted(parts) == ["CLEAN", "LEAK"], (it["id"], parts)
            else:
                truth, _ = T.executed_truth(it["detector"], it["code"], {k: v for k, v in it["meta"].items()}, CFG)
                assert truth == it["truth"], (it["id"], it["family"], truth)
                n_pairs += 1
    assert n_pairs >= 300


def test_the_new_unclear_kinds_are_json_pure_and_read_one_missing_value_each(built):
    kinds = {"omitted_env_setting": "runtime", "omitted_classattr_base": "BaseParams", "omitted_dict_override": "**", "omitted_helper_source": "helpers", "unclear_sort_key": "sort_values"}
    for kind, marker in kinds.items():
        items = [i for i in built["train"] + built["dev"] if i["family"] == kind]
        assert len(items) == (D.TRAIN_UNCLEAR_ITEMS | D.DEV_UNCLEAR_ITEMS)[kind]
        for it in items:
            assert json.loads(json.dumps(it["meta"]["completions"])) == it["meta"]["completions"] and len(it["meta"]["completions"]) == 2
            assert marker in it["code"] or kind == "omitted_dict_override"
            assert it["leaky_line"] is None and it["meta"]["scope"] in D.SCOPES


def test_the_stand_in_project_modules_give_the_completion_value_and_a_decoy_read_a_neutral_one():
    code = "from labkit.runtime import env_int\nimport labkit.runtime as rt\n\n\ndef feature(df):\n    return env_int('A') + rt.env_int('A')\n"
    fn = T._compile(code, "feature", {"_RUNTIME": {"env": {"A": 3}}})
    assert fn(None) == 6
    assert T._compile(code, "feature")(None) == 0                                             # (no completion: a decoy read gets 0)
    cls = "from alphalab.params import BaseParams\n\n\nclass P(BaseParams):\n    window = 2\n\n\nclass Q(BaseParams):\n    lag = 7\n\n\ndef feature(df):\n    return P.lag, Q.lag\n"
    assert T._compile(cls, "feature", {"_INHERITED": {"lag": -1}})(None) == (-1, 7)           # (an attribute the subclass sets itself is its own)
    helper = "import quantkit.helpers as h\nfrom quantkit.helpers import smooth\n\n\ndef feature(df):\n    return h.scale, smooth\n"
    assert callable(T._compile(helper, "feature", {"_HELPER_MODE": "forward"})(None)[0])
    s = __import__("pandas").Series(range(10), dtype=float)
    smooth = T._compile("from quantkit.helpers import smooth\n\n\ndef feature(x):\n    return smooth(x, 3)\n", "feature", {"_HELPER_MODE": "forward"})
    causal = T._compile("from quantkit.helpers import smooth\n\n\ndef feature(x):\n    return smooth(x, 3)\n", "feature", {"_HELPER_MODE": "causal"})
    assert smooth(s)[3] != causal(s)[3]


# ------------------------------------------------------------------------------------------------------------ the measures

def test_ast_sites_counts_the_places_two_snippets_differ():
    assert D.pair_sites("a = x.shift(1)\n", "a = x.shift(2)\n") == 1 and D.pair_sites("a = x.shift(-1)\n", "a = x.shift(1)\n") == 1
    assert D.pair_sites("a = x.shift(1)\n", "a = x.shift(1)\n") == 0 and D.pair_sites("a = x.shift(1)\nb = 2\n", "a = x.shift(2)\nb = 3\n") == 2
    assert D.pair_sites("a = x.shift(1)\n", "a = x.diff(1)\n") == 1 and D.pair_sites("a = (\n", "a = 1\n") == -1


def test_a_rescued_pair_differs_in_one_place_and_its_clean_twin_holds_a_suspicious_primitive():
    leak = "def feature(x):\n    return x.shift(-3).shift(1)\n"
    clean = "def feature(x):\n    return x.shift(-3).shift(3)\n"
    assert D.is_rescued(leak, clean)
    assert not D.is_rescued("def feature(x):\n    return x.shift(1)\n", "def feature(x):\n    return x.shift(2)\n")                           # (nothing suspicious in the CLEAN twin)
    assert not D.is_rescued(leak, "def feature(x):\n    return x.shift(-4).shift(3)\n")                                                  # (two places differ)
    assert not D.is_rescued("def feature(x):\n    return x.expanding().mean()\n", "def feature(x):\n    return x.expanding().max()\n")
    decoy = "def feature(x):\n    fwd = ret.shift(-1)  # next-bar return, kept for the report\n    return x.shift(%d)\n"
    assert not D.is_rescued(decoy % 1, decoy % 2)                                                                              # (a dead line is not the CLEAN twin's live code)
    flip = "def _mirror(s):\n    return s.iloc[::-1]\n\n\ndef feature(x):\n    return _mirror(_mirror(x).shift(%s))\n"
    assert not D.is_rescued(flip % "3", flip % "-3")                                                                           # (the CLEAN twin's negative shift is not in the LEAK twin's live code)
    fill = "def decide(df):\n    nxt = df['open'].shift(-1)\n    ok = nxt.notna()\n    fill = %s.where(ok)\n    return fill\n"
    assert D.is_rescued(fill % "df['close']", fill % "nxt")                                                                   # (the next-open shift flows into both twins' fill)
    assert not D.is_rescued("def decide(df):\n    fill = df['close'] * 1\n    return fill\n", "def decide(df):\n    fill = df['open'].shift(-1)\n    return fill\n")
    assert D.suspicious_ops(fill % "nxt") == {r"shift\(\s*-"} and D.suspicious_ops(decoy % 1) == set()
    assert not D.is_rescued("def f(x):\n    return x.shift(-3).shift(1)\n", "def f(x):\n    return x.shift(-3).shift(3)\n")                  # (no entry function: nothing reaches an output)
    assert not D.is_rescued("import numpy as np\ndef feature(x):\n    return x.shift(1)\n", "import numpy as np\ndef feature(x):\n    return x.shift(2)\n")


def test_the_diff_signature_names_what_a_pairs_difference_is_made_of_and_equal_signatures_are_cousins():
    a = D.diff_signature("def f(x):\n    return x.rolling(5).var()\n", "def f(x):\n    return x.shift(1).rolling(5).var()\n")
    b = D.diff_signature("def f(y):\n    return y.rolling(9).var()\n", "def f(y):\n    return y.shift(2).rolling(9).var()\n")
    c = D.diff_signature("def f(x):\n    return x.rolling(5).mean()\n", "def f(x):\n    return x.shift(1).rolling(5).mean()\n")
    assert a == b and a != c and D.diff_signature("def f(:\n", "x = 1\n") is None
    assert D.diff_signature("a = 1\nb = 2\n", "a = 1\n")[0] == ("unaligned",)


def test_the_rescued_templates_make_rescued_pairs_and_the_structural_ones_do_not_count(built):
    pairs = [i for i in built["train"] if i["truth"] == "LEAK"]
    by = Counter(i["family"] for i in pairs if i["meta"]["rescued"])
    for fam in ("future_shift_feature", "shift_chain_cancel", "dataflow_shift", "centered_window", "window_then_shift", "anchor_last", "index_expr_slice", "index_gather"):
        assert by[fam] >= 0.85 * D.TRAIN_PAIRS[fam], fam
    assert sum(by[f] for f in D.VISIBLE5 if f != "visible_helper" and f != "visible_setting") == 0
    byid = {i["id"]: i for i in built["train"]}
    for it in pairs[:300]:
        assert D.is_rescued(it["code"], byid[it["twin"]]["code"]) == it["meta"]["rescued"]


def test_no_train_family_has_a_pair_that_is_a_cousin_of_a_dev_hard5_pair(built):
    assert D.cousin_families(built["train"], built["dev"]) == [] and built["stats"]["train_cousins_of_dev_hard5"] == []
    # the check does see one: Dev-Hard5 pairs filed as a train family's (from a template this file "adds") are cousins
    dev = built["dev"]
    by = {i["id"]: i for i in dev}
    moved = [{**i, "family": "moved_in", "template": "moved_in/t"} for i in dev if i["family"] in D.DEV_HARD5 and i["truth"] == "LEAK"][:200]
    twins = [{**by[i["twin"]], "family": "moved_in", "template": "moved_in/t"} for i in moved]
    assert D.cousin_families(moved + twins, dev) == ["moved_in"]


def _tree(code, fwd=False):
    return D.body_tree(code, fwd)


_FEAT = "def feature(df):\n    x = df['close']\n    out = {e}\n    return out.to_frame('out')\n"


def _feat(e, extra=""):
    return extra + _FEAT.format(e=e)


def test_every_way_of_moving_a_series_in_time_is_one_operation_and_a_wrapper_is_none():
    moved = _tree(_feat("x.shift(3)"))
    assert moved == ("SH", ("V",))
    same = [_feat("x.shift(periods=3)"), _feat("x.tshift(3)"), _feat("lag(x, 3)"), _feat("np.roll(x, 3)"), _feat("x.rolling(4).apply(lambda v: v[0], raw=True)"),
            _feat("x.shift(3).fillna(0.0)"), _feat("x.shift(3).ffill().astype(float).copy()"), _feat("x.iloc[:-3].set_axis(x.index[3:]).reindex(x.index)"),
            _feat("pd.Series(np.r_[np.full(3, np.nan), x.to_numpy()[:-3]], index=x.index)"), _feat("pd.Series(np.concatenate([np.full(3, np.nan), x.to_numpy()[:-3]]), index=x.index)"),
            _feat("x.shift(3) * 2.0 + 1.0"), _feat("advance(x, 3)", "def advance(s, n):\n    return s.shift(n)\n\n\n"),
            "def feature(frame):\n    series = frame['close']\n    unused = frame['open'].rolling(9).std()\n    value = series.shift(7)\n    return value.to_frame('out')\n"]
    assert [i for i, c in enumerate(same) if _tree(c) != moved] == []
    assert _tree(_feat("advance(x.rolling(3).mean(), 3)", "def advance(s, n):\n    return s.shift(n)\n\n\n")) == ("SH", ("WSTAT", ("V",)))             # (the helper's parameter is the call's argument)
    assert _tree(_feat("x.rolling(3).mean()")) != moved and _tree(_feat("x.shift(3).rolling(3).mean()")) != moved
    assert _tree("def f(df):\n    return df['ret']\n") == _tree("def f(df):\n    return df['close'].pct_change()\n") == ("V",)                  # (a `ret` column is the close's pct_change)
    assert _tree(_feat("x.rolling(4).mean()")) == _tree(_feat("x.rolling(9).median()")) == ("WSTAT", ("V",))                                          # (every aggregate after a window is one operation)
    assert _tree("def f(:\n") is None


def test_a_move_keeps_its_direction_in_the_reading_that_asks_for_it_and_a_helpers_arguments_are_its_own():
    ahead, back = ("SHF", ("V",)), ("SHB", ("V",))
    assert _tree(_feat("x.shift(-3)"), True) == ahead and _tree(_feat("x.shift(3)"), True) == back and _tree(_feat("x.shift(-3)")) == ("SH", ("V",))
    for e in ("np.roll(x, -3)", "x.diff(-3)", "x.pct_change(periods=-3)", "x.iloc[3:]", "pd.Series(np.r_[x.to_numpy()[3:], np.full(3, np.nan)], index=x.index)", "x.shift(-3).fillna(0.0)"):
        assert _tree(_feat(e), True) == ahead, e
    for e in ("np.roll(x, 3)", "x.iloc[:-3]", "x.rolling(4).apply(lambda v: v[0], raw=True)", "pd.Series(np.r_[np.full(3, np.nan), x.to_numpy()[:-3]], index=x.index)"):
        assert _tree(_feat(e), True) == back, e
    lag = "def lag(s, k):\n    return s.shift(k)\n\n\n"
    assert _tree(_feat("lag(x, -3)", lag), True) == ahead and _tree(_feat("lag(x, 3)", lag), True) == back          # (the sign is the call's, through the parameter)
    assert _tree(_feat("lag(x, -N)", lag + "N = 3\n\n\n"), True) == ahead


def test_a_pair_whose_pivot_is_a_bare_constant_is_compared_by_its_whole_body_and_a_pivot_is_what_differs():
    base = "def feature(df):\n    x = df['close']\n    n = {n}\n    out = x.shift(-1).rolling(4).mean()\n    return out.to_frame('out')\n"
    trees = D.pivot_trees(base.format(n=1), base.format(n=2))
    assert trees == [("WSTAT", ("SH", ("V",)))] * 2                                                          # (the constant `n` is no shape: the body is compared)
    a = "def feature(df):\n    x = df['close']\n    out = x.shift(-2)\n    return out.to_frame('out')\n"
    b = "def feature(df):\n    x = df['close']\n    out = x.rolling(5).mean().shift(1).rolling(3).max()\n    return out.to_frame('out')\n"
    assert D.pivot_trees(a, b) == [("WSTAT", ("SH", ("WSTAT", ("V",))))]                                      # (only the differing statement; `SH(V)` alone is no mechanism: not compared)
    assert D.pivot_trees("def f(:\n", a) == [] and D.pivot_trees("x = 1\n", "x = 2\n") == []
    assert not D.comparable(("WSTAT", ("V",))) and not D.comparable(("SH", ("V",))) and D.comparable(("WSTAT", ("SH", ("V",)))) and D.comparable(("F", ("V",)))
    assert D.comparable(("cut", ("V",), ("kw:labels=False",))) and not D.comparable(("kw:labels=False",))


def test_each_dev_hard5_construct_is_seen_in_every_way_it_is_written_and_a_causal_use_is_not():
    con = lambda e, extra="": D.constructs_of(_feat(e, extra))                                               # noqa: E731
    for e in ("x.shift(-1).rolling(5).mean()", "x.shift(-1).fillna(0.0).expanding().max()", "np.roll(x, -1).cumsum()", "x.diff(-2).ewm(span=3).mean()", "x.iloc[2:].rolling(3).std()",
              "pd.Series(np.r_[x.to_numpy()[2:], np.full(2, np.nan)], index=x.index).rolling(3).mean()", "(x.shift(-1) / x - 1.0).rolling(5).mean()",
              "x.shift(-1).rolling(5).agg('var')", "x.shift(-1).rolling(5).aggregate(np.var)"):
        assert con(e) == ["label_rolling"], e
    for e in ("x.shift(1).rolling(5).mean()", "x.rolling(5).mean().shift(-1)", "x.where(x.shift(-1) > 0).expanding().mean()", "x.shift(-1)", "x.rolling(5, center=True).mean()"):
        assert con(e) == [], e                                                                             # (causal, or the moved series is only a condition, or no statistic of it)
    assert con("lag(x, -3).rolling(3).mean()", "def lag(s, k):\n    return s.shift(k)\n\n\n") == ["label_rolling"]
    for e in ("pd.qcut(x, 3, labels=False)", "pd.cut(x, 3, labels=False)", "x.rolling(8).rank(pct=True)", "x.expanding().rank(pct=True)", "np.floor(x.rank(pct=True) * 4)",
              "pd.Series(np.digitize(x, np.quantile(x, [0.25, 0.5, 0.75])), index=x.index)"):
        assert con(e) == ["qcut_bucket"], e
    for e in ("x.resample('4h', closed='left', label='right').last()", "x.groupby(df['ts'] // 8).transform('mean').shift(2)", "x.groupby(pd.Grouper(freq='4h', closed='left', label='right')).transform('last')"):
        assert con(e) == ["resample_closed_label"], e
    assert con("x.groupby(df['ts'] // 8).transform('mean')") == [] and con("x.groupby(df['ts'] // 8).transform('last')") == ["resample_closed_label"]
    assert con("df.merge(other, on='ts')") == [] and con("pd.merge_asof(df, other, on='t')") == []            # (a join with no arithmetic on the key is no self-join offset)
    _f, lk, cl = D.CONSTRUCT_CONTROLS["merge_asof_on_shifted_key"]
    assert D.constructs_of(lk, cl) == ["self_join_key_offset"] and D.constructs_of(lk, lk) == []             # (the key arithmetic that is the same in both twins does not decide)
    fwd = "def transform(v):\n    return v[::-1].rolling(6, min_periods=1).min()[::-1]\n\n\n"
    assert D.constructs_of(_feat("transform(x)", fwd)) == ["visible_callable"]
    assert D.constructs_of(_feat("x[::-1].rolling(6, min_periods=1).min()[::-1]")) == []                       # (the same reversed pass written in place: the stock reversed_pass family's, no callable)
    assert D.constructs_of(_feat("tame(x)", "def tame(v):\n    return v.rolling(6).min()\n\n\n")) == []
    assert D.constructs_of(_feat("early(x)", "def early(v):\n    return v.shift(-2)\n\n\n")) == ["visible_callable"]
    assert D.constructs_of(_feat("mid(x)", "def mid(v):\n    return v.rolling(5, center=True).mean()\n\n\n")) == ["visible_callable"]
    assert D.constructs_of("def f(:\n") == []


def test_the_construct_detectors_flag_every_positive_control_and_none_of_the_negatives():
    """Every control is a real pair of twins that uses a Dev-Hard5 construct in a spelling its templates do not (a rolling agg / aggregate or a sliding window of a forward return, a floor of a rank,
    a digitize on quantiles, a groupby on ts // w or a Grouper as a resample, a merge_asof / dict map / reindex on a shifted key, a named callable with an iloc slice or a default of -2, a
    shift amount held in a variable), and the five templates this branch removed; every negative is a pair whose decisive step is none of the constructs."""
    rep = D.construct_control_report()
    assert len(D.CONSTRUCT_CONTROLS) == 26 and {v["family"] for v in rep.values()} == set(D.DEV_HARD5) and len(D.DEV_HARD5) == 5
    missed = {k: v for k, v in rep.items() if v["family"] not in v["flagged"]}
    assert not missed, missed
    for must in ("rolling_agg_var", "rolling_aggregate_np_var", "sliding_window_view_mean", "floor_of_rank", "digitize_on_quantiles", "groupby_floor_div_shift", "grouper_closed_label",
                 "merge_asof_on_shifted_key", "dict_map_on_shifted_key", "reindex_on_shifted_key", "callable_iloc_slice", "callable_default_k", "shift_amount_in_a_variable"):
        assert must in rep, must
    assert {k for k in rep if k.startswith("removed:")} == {"removed:" + k for k in D.REMOVED_H1} and len(D.REMOVED_H1) == 5
    assert all(v["flagged_draws"] == v["draws"] for k, v in rep.items() if k.startswith("removed:"))
    neg = D.construct_negative_report()
    assert len(neg) == len(D.CONSTRUCT_NEGATIVES) >= 8 and not {k: v for k, v in neg.items() if v}, neg


def test_the_removed_templates_are_out_of_the_rotation_and_every_rescue_comes_from_its_own_familys_spec():
    ids = {t.id for ts in D.train_templates().values() for t in ts}
    assert not ids & {"group_aggregate/rescued", "anchor_last/rescued", "asof_merge_direction/nearest", "asof_merge_direction/forward", "full_sample_rank/numpy_one", "bfill/rescued_roll"}
    assert D.RESCUE_SHARE["group_aggregate"] == 0.0 and D.RESCUE_SHARE["asof_merge_direction"] == 0.0 and D.RESCUE_SHARE["full_sample_rank"] == 0.0
    for tid in ("anchor_last/rescued_loop", "bfill/rescued_limit", "bfill/rescued_assign"):
        tpl = next(t for ts in D.train_templates().values() for t in ts if t.id == tid)
        for lk, cl in D._draws(tpl, 40, "own"):
            assert D.is_rescued(lk, cl) and D.constructs_of(lk, cl) == [], (tid, lk, cl)
            if tid.startswith("bfill"):                                   # (the backward fill is in BOTH twins: the shift that reads it back is what differs)
                assert "bfill" in lk and "bfill" in cl
            else:                                                         # (the anchor is the last value of the whole series or of the prefix: the `[-1]` is in both twins)
                assert lk.count("[-1]") == cl.count("[-1]") >= 1 and "groupby" not in lk and "groupby" not in cl
                assert "range(" not in lk + cl and ":len(" not in lk + cl and ".size" not in lk + cl         # (repair 6: no identity slice, no unused loop)
            assert D.noop_sites(lk) == [] and D.noop_sites(cl) == [] and D.whole_series_stats(cl) == [], (tid, lk, cl)   # (repair 6: the bfill shifts never cancel)


_R5_BODY = "import numpy as np\nimport pandas as pd\n\n\n# one row per bar\ndef feature(df):\n    x = df['close']\n    out = x.rolling(5, center=True).mean().shift(3)\n    return out.to_frame('out')\n"


def _entry(code):
    import ast
    return [n for n in ast.parse(code).body if isinstance(n, ast.FunctionDef) and n.name in D.ENTRIES][-1]


def _insert(code, line, first=False):
    """`code` with `line` written into the entry function: just before its last statement (or before its first)."""
    fn = _entry(code)
    lines = code.split("\n")
    lines.insert((fn.body[0] if first else fn.body[-1]).lineno - 1, f"    {line}")
    return "\n".join(lines)


def test_dead_code_is_every_binding_whose_value_never_reaches_the_output():
    assert D.dead_bindings(_R5_BODY) == []
    assert [t for _l, _m, t in D.dead_bindings(_insert(_R5_BODY, "fwd = x.shift(-1)  # kept for the report"))] == ["fwd = x.shift(-1)"]
    loop = ("def feature(df):\n    x = df['close']\n    res = []\n    for t in range(len(x)):\n        hi = t + 1\n        junk = hi * 2\n        res.append(x.iloc[:hi].mean())\n"
            "    return pd.Series(res)\n")
    assert [t for _l, _m, t in D.dead_bindings(loop)] == ["junk = hi * 2"]                                     # (a list filled by `append` in a loop is live; a name no one reads is not)
    mod = "LAG = 2\nUNUSED = 3\n\n\ndef lag(s, k):\n    return s.shift(k)\n\n\ndef never(s):\n    return s\n\n\ndef feature(df):\n    return lag(df['x'], LAG)\n"
    assert [(m, t) for _l, m, t in D.dead_bindings(mod)] == [(True, "UNUSED = 3"), (True, "def never(s):")]
    over = "def feature(df):\n    out = df['x'].shift(-1)\n    out = df['x'].shift(1)\n    return out\n"           # (overwritten before anything reads it)
    assert [t for _l, _m, t in D.dead_bindings(over)] == ["out = df['x'].shift(-1)"]
    carried = "def feature(df):\n    x = df['x']\n    acc = 0.0\n    out = []\n    for v in x:\n        out.append(acc)\n        acc = acc + v\n    return out\n"
    assert D.dead_bindings(carried) == []                                                                           # (a value carried to the loop's next pass is live)
    cls = "class P:\n    lag = 1\n    other = 2\n\n\nclass Q:\n    lag = 3\n\n\ndef feature(df):\n    return df['x'].shift(P.lag)\n"
    assert [t for _l, _m, t in D.dead_bindings(cls)] == ["class Q:"]                                                # (a live class is live as a whole)
    assert D.dead_bindings("def feature(:\n") is None
    assert "x.shift(-1)" not in D.live_text(_insert(_R5_BODY, "fwd = x.shift(-1)")) and "center=True" in D.live_text(_R5_BODY)


def test_r3a_passes_over_the_decorations_counts_the_project_ones_and_catches_dead_template_code():
    c2 = "# lib comes from the research package\nclass lib:\n\n    @staticmethod\n    def clip(v, lo, hi):\n        return max(lo, min(hi, v))\nLIMIT = lib.clip(7, 1, 6)\n\n\nCAUSAL = True\n\n\n"
    proj = "from labkit.runtime import env_int\n\n\nlag = env_int('LAG_BARS')\n\n\n"
    code = _R5_BODY.replace("# one row per bar\n", c2 + proj + "# one row per bar\n")
    own, pd_ = D.template_dead_code(code)
    assert own == [] and pd_ == ["lag = env_int('LAG_BARS')"]
    item = {"id": "i", "template": "centered_window/rescued", "code": code, "truth": "LEAK"}
    assert D.is_run5_template("centered_window/rescued") and not D.is_run5_template(D._structural("centered_window")[0].id)
    got = D.honesty_offenders([item])
    assert got["dead_code"] == [] and got["no_op"] == [] and got["project_decoration"] == 1 and got["run5_items"] == 1
    dead = dict(item, code=_insert(code, "fwd_label = df['close'].shift(-1)  # evaluation label, not used here"))
    assert D.honesty_offenders([dead])["dead_code"] == [("i", "centered_window/rescued", "fwd_label = df['close'].shift(-1)")]
    noop = dict(item, code=code.replace(".shift(3)", ".shift(3) * 1"))
    assert D.honesty_offenders([noop])["no_op"] == [("i", "centered_window/rescued", "x.rolling(5, center=True).mean().shift(3) * 1")]
    stock = dict(dead, template=D._structural("centered_window")[0].id)                                              # (a stock template's item is not checked)
    assert D.honesty_offenders([stock]) == {"dead_code": [], "no_op": [], "project_decoration": 0, "run5_items": 0}
    inside = dict(item, code=_insert(code, "CAUSAL = True"))                                                          # (a decoration's name inside the entry function is template code)
    assert D.honesty_offenders([inside])["dead_code"] == [("i", "centered_window/rescued", "CAUSAL = True")]
    outside = dict(item, code=code.replace("CAUSAL = True", "EXTRA = True"))                                         # (a dead module-level line of another name is template code)
    assert D.honesty_offenders([outside])["dead_code"] == [("i", "centered_window/rescued", "EXTRA = True")]


def test_a_no_op_is_an_identity_operation_and_a_real_operation_is_not():
    for e in ("x * 1", "x / 1", "x ** 1", "x // 1", "1 * x", "x + 0", "0 + x", "x - 0", "x * 1.0", "x[::1]", "x[:]", "x[0:]", "x.iloc[::1]", "x.shift(0)", "np.roll(x, 0)", "--x", "+x"):
        assert D.noop_sites(f"y = {e}\n") == [e], e
    for e in ("x * 2", "x - 1", "0 - 1", "x[::-1]", "x[1:]", "x[:-1]", "x.shift(1)", "x + 0.5", "len(x) - 1", "-x", "x.shift(-1)", "np.roll(x, 1)", "bool(1)"):
        assert D.noop_sites(f"y = {e}\n") == [], e
    assert D.noop_sites("y = (\n") is None


def test_a_slice_to_the_full_length_and_two_shifts_that_cancel_are_no_ops():
    for e in ("x[:len(x)]", "x[:x.size]", "x[:len(x.index)]", "x.iloc[:len(x)]", "x.to_numpy()[:x.shape[0]]", "x.values[0:len(x)]", "ref.iloc[:len(ref)]"):
        assert D.noop_sites(f"y = {e}\n") == [e], e
    for e in ("x.shift(-2).shift(2)", "x.shift(3).shift(-3)", "x.bfill(limit=1).shift(-4).shift(4)"):
        assert D.noop_sites(f"y = {e}\n") == [e], e
    for e in ("x[:len(y)]", "x[1:len(x)]", "x.iloc[:k + 1]", "x[:len(x) - 1]", "x.shift(-2).shift(3)", "x.shift(-2).shift(-2)", "x.shift(-k).shift(2)", "x.shift(1).rolling(2).mean().shift(-1)"):
        assert D.noop_sites(f"y = {e}\n") == [], e


def test_the_equal_constant_rule_reads_a_pivot_integer_seen_again_and_the_bound_is_run_4s_value_plus_slack():
    def code(k, extra=""):
        return f"def feature(df):\n    x = df['close']\n    lead = 3\n{extra}    out = x.shift(-lead).shift({k})  # take it back\n    return out\n"
    leak, clean = code(2), code(3)
    assert D.equal_constant_says_clean(clean, leak) and not D.equal_constant_says_clean(leak, clean)          # (the CLEAN twin repeats 3; the LEAK twin's 2 is not seen again)
    assert not D.equal_constant_says_clean(code(1), code(3))                                                  # (0 and 1 are left out)
    warm, dead = "    warm = 2\n    x = x.where(x.index >= warm)\n", "    n_rows = 2\n"
    assert D.equal_constant_says_clean(code(2, warm), code(3, warm))                                         # (a shared, live third constant equal to the pivot)
    assert not D.equal_constant_says_clean(code(2, dead), code(3, dead))                                     # (a shared dead line counts in the `all` reading only)
    assert D.equal_constant_says_clean(code(2, dead), code(3, dead), live_only=False)
    assert D.equal_constant_says_clean(code(3).replace("    lead = 3\n", "    lead = 3  # bars ahead\n"), leak)       # (comments are stripped: the lead line is no pivot)
    assert D.equal_constant_says_clean("def f(:\n", clean) is None
    items = []
    for j in range(10):
        lk, cl = (code(2), code(3)) if j < 8 else (code(2, warm), code(4, warm))
        items += [{"id": f"l{j}", "twin": f"c{j}", "family": "f", "truth": "LEAK", "code": lk}, {"id": f"c{j}", "twin": f"l{j}", "family": "f", "truth": "CLEAN", "code": cl}]
    assert D.equal_constant_accuracy(items) == {"f": 0.8}                                                      # (16 right of 20: the two echoed LEAK twins and two CLEAN twins miss)
    assert D.equal_constant_offenders({"f": 0.8, "g": 0.6}, None) == [("f", 0.8, 0.65)]                        # (a family run 4 lacks: 0.65)
    assert D.equal_constant_offenders({"f": 0.8}, {"f": 0.76}) == [] and D.equal_constant_offenders({"f": 0.82}, {"f": 0.76}) == [("f", 0.82, 0.81)]
    assert (D.EQUAL_CONST_FLOOR, D.EQUAL_CONST_SLACK, D.M1_P_UP, D.M1_P_FAR, D.M1_ECHO_P) == (0.65, 0.05, 0.7, 0.7, 0.5)
    assert D.equal_constant_offenders({"f": 0.2, "g": 0.4}, None) == [("f", 0.8, 0.65)]                         # (two-sided: the inverse rule fails too; repair 8)
    assert D.equal_constant_offenders({"f": 0.3}, {"f": 0.25}) == [] and D.equal_constant_offenders({"f": 0.19}, {"f": 0.25}) == [("f", 0.81, 0.8)]
    for tid in ("future_shift_feature/rescued", "index_gather/rescued", "dataflow_shift/rescued", "index_expr_slice/rescued_loop", "index_expr_slice/rescued_comp"):
        pairs = [{"id": f"{t}{n}", "twin": f"{'CL'[t == 'C']}{n}", "family": "f", "truth": {"L": "LEAK", "C": "CLEAN"}[t], "code": c}
                 for n, (lk, cl) in enumerate(D._draws(next(t for t in D.new_train_templates() if t.id == tid), 200, "m1")) for t, c in (("L", lk), ("C", cl))]
        for live in (True, False):
            assert D._two_sided(D.equal_constant_accuracy(pairs, live_only=live)["f"]) <= 0.65, (tid, live)                   # (the source: no longer the rule it was, 0.78-0.88)


def test_the_boundary_twin_is_read_from_the_drawn_offsets_and_each_r8_rule_is_measured():
    def item(i, truth, fam, lead, gap, need=0, echo=None, other=(9, 9)):
        off = {"need": need, "leak": (lead, gap) if truth == "LEAK" else other, "clean": (lead, gap) if truth == "CLEAN" else other}
        return {"id": i, "truth": truth, "family": fam, "code": "", "meta": dict(offsets=off, **({} if echo is None else {"echo": echo}))}
    on = [item(f"c{j}", "CLEAN", "f", 4, 4) for j in range(6)] + [item(f"d{j}", "CLEAN", "f", 4, 5) for j in range(4)]
    lk = [item(f"l{j}", "LEAK", "f", 5, 4) for j in range(10)]
    assert D.boundary_shares(on + lk) == {"f": 0.6}                                                       # (6 of the 10 CLEAN twins have gap == lead)
    assert D.boundary_shares([item("s", "CLEAN", "g", 3, 4, need=1), item("t", "CLEAN", "g", 3, 5, need=1)]) == {"g": 0.5}   # (strict: the boundary is gap == lead + 1)
    assert D.role_equal_accuracy(on + lk) == {"f": 0.8}                                                    # (16 of 20: the 4 CLEAN twins past the boundary miss)
    assert D.role_equal_accuracy([item("e", "LEAK", "g", 3, 3, need=1)] * 4 + [item("k", "CLEAN", "g", 3, 4, need=1)] * 4) == {"g": 0.0}   # (strict: equal is LEAK)
    assert D.boundary_shares([{"id": "x", "truth": "CLEAN", "family": "f", "code": "", "meta": {}}]) == {}     # (no drawn offsets: not counted)
    echo = [item(f"e{j}", "LEAK", "h", 5, 4, echo=5) for j in range(15)] + [item(f"k{j}", "CLEAN", "h", 4, 5, echo=4) for j in range(5)] + [item("z", "CLEAN", "h", 4, 5, echo=7)]
    assert D.echo_rule(echo) == {"h": (20, 0.75)}                                                         # (fires on 20, 15 of them LEAK; the item with echo 7 is not read)
    offs = D.boundary_offenders(on + lk + echo)
    assert offs == [("boundary", "f", 0.6, 0.45), ("role_equal", "f", 0.8, 0.75), ("echo", "h", 0.75, (0.35, 0.65))], offs
    assert D.boundary_offenders(echo[:10] + echo[15:]) == []                                              # (fewer than 20 items: the echo rule is not gated)
    assert D.boundary_offenders([item("e", "LEAK", "g", 3, 3, need=1)] * 4 + [item("k", "CLEAN", "g", 3, 4, need=1)] * 4) == [("boundary", "g", 1.0, 0.45),
                                                                                                         ("role_equal", "g", 1.0, 0.75)]   # (two-sided)
    assert (D.BOUNDARY_MAX, D.ROLE_EQUAL_MAX, D.ECHO_BAND, D.ECHO_MIN_ITEMS) == (0.45, 0.75, (0.35, 0.65), 20)
    tpl = next(t for t in D.new_train_templates() if t.id == "index_gather/rescued")                    # (the drawn offsets and the echo reach the draw's meta)
    d = tpl.make(random.Random("r8"))
    assert set(d.meta) >= {"offsets", "echo"} and d.meta["offsets"]["need"] == 0 and len(d.meta["offsets"]["leak"]) == 2
    text = D._jsonl_text([{"id": "a", "meta": dict(d.meta, scope="row")}, {"id": "b"}])                    # (the writer drops them: they would give the truth away)
    assert '"offsets"' not in text and '"echo"' not in text and '"scope": "row"' in text and set(D.GEN_META) == {"offsets", "echo"}


def _pnl(size_line: str, ret: str = "ret", head: str = "") -> str:
    return (f"import numpy as np\nimport pandas as pd\n\n\n{head}def backtest(df):\n    ret = df['close'].pct_change().fillna(0.0)\n    nxt = ret.shift(-2)\n"
            f"    sig = (nxt > 0).astype(float)\n    pos = sig.shift(3)\n{size_line}    return pos * {ret}\n")


# (the verifier's probes of repair 10: each must fail at least one of the two P&L checks; the causal ones must pass both)
PNL_PROBES = {"bfill": _pnl("    pos = pos.bfill()\n"), "interpolate": _pnl("    pos = pos.interpolate()\n"), "fillna_bfill": _pnl("    pos = pos.fillna(method='bfill')\n"),
              "full_std_after_shift": _pnl("    pos = pos / ret.shift(1).std()\n"), "full_rank_after_shift": _pnl("    pos = pos * ret.shift(1).rank()\n"),
              "convolve_same": _pnl("    pos = pd.Series(np.convolve(pos.fillna(0.0).to_numpy(), np.ones(5) / 5, mode='same'), index=df.index)\n"),
              "roll_minus_3": _pnl("    pos = pd.Series(np.roll(pos.to_numpy(), -3), index=df.index)\n"),
              "sort_cumsum_sort_index": _pnl("    pos = pos.sort_values().cumsum().sort_index()\n"),
              "helper_shifts_back": _pnl("    pos = ahead(pos)\n", head="def ahead(s):\n    return s.shift(-1)\n\n\n"),
              "future_return": _pnl("", ret="df['close'].shift(-1).pct_change()"), "scale_reads_bar_t": _pnl("    pos = pos / ret.rolling(5).std()\n")}
# (repair 11: callables, and leaks that change only which rows are NaN)
PNL_PROBES_R11 = {"where_lambda_cond": _pnl("    pos = pos.where(lambda s: s.shift(-1) > 0, 0.0)\n"),
                  "where_lambda_other": _pnl("    pos = pos.where(pos.abs() > 2, lambda s: s.shift(-1))\n"),
                  "mask_lambda_close": _pnl("    close = df['close']\n    pos = pos.mask(lambda s: close.shift(-1) > close, 0.0)\n"),
                  "where_lambda_bfill": _pnl("    pos = pos.where(pos.notna(), lambda s: s.bfill())\n"),
                  "mask_lambda_bfill": _pnl("    pos = pos.mask(pos.isna(), lambda s: s.bfill())\n"),
                  "where_lambda_interpolate": _pnl("    pos = pos.where(pos.notna(), lambda s: s.interpolate())\n"),
                  "mask_lambda_interpolate": _pnl("    pos = pos.mask(pos.isna(), lambda s: s.interpolate())\n"),
                  "where_lambda_next_notna": _pnl("    pos = pos.where(lambda s: s.shift(-1).notna(), 0.0)\n"),
                  "where_lambda_next_notna_nan": _pnl("    pos = pos.where(lambda s: s.shift(-1).notna())\n"),
                  "open_return": _pnl("", ret="df['open'].pct_change()"),
                  "shadowed_constant": _pnl("    H = 0 - 1\n    pos = pos.shift(H)\n", head="H = 1\n\n\n")}       # (a local value the reader can read, shadowing H)
PNL_CAUSAL = {"plain": _pnl(""), "closed_left": _pnl("    pos = pos / ret.rolling(5, closed='left').std()\n"),
              "lagged_scale": _pnl("    pos = pos / ret.shift(1).rolling(5).std().replace(0.0, np.nan)\n"), "return_written_out": _pnl("", ret="df['close'].pct_change()"),
              "causal_lambda": _pnl("    pos = pos.where(lambda s: s.shift(1) > 0, 0.0)\n")}


# (repair 12: verifier 12's probes, copied; each leak must fail at least one check, each control must pass both. The `warm` variants hide the leak behind a warm-up of
# 400 bars, the sparse ones on one bar in three)
def _pnl12(lines: str = "", head: str = "", ret: str = "ret", deco: str = "") -> str:
    return (f"import numpy as np\nimport pandas as pd\n{head}\n\n{deco}def backtest(df):\n"
            "    ret = df['close'].pct_change().fillna(0.0)\n    sig = (ret > 0).astype(float)\n    pos = sig.shift(1)\n"
            "    warm = ret.expanding().count().shift(1) > 400\n"
            f"{lines}    return pos * {ret}\n")


_DECO = "def _peek(f):\n    def g(df):\n        return f(df.assign(volume=df['close'].shift(-1)))\n    return g\n\n\n"
PNL_PROBES_R12 = {
    "L01_lambda_default_arg": _pnl12("    pos = pos.where(lambda s, k=-1: s.shift(k).notna(), 0.0)\n"),
    "L02_lambda_two_args": _pnl12("    pos = pos.where(lambda s, *a: s.shift(-1).notna(), 0.0)\n"),
    "L03_functools_partial": _pnl12("    pos = pos.where(functools.partial(lambda k, s: s.shift(k).notna(), -1), 0.0)\n", head="import functools\n"),
    "L04_operator_mul": _pnl12("    pos = operator.mul(pos, sig.shift(-1))\n", head="import operator\n"),
    "L05_getattr_shift": _pnl12("    pos = getattr(sig, 'shift')(-1)\n"),
    "L06_shift_periods_kw": _pnl12("    pos = sig.shift(periods=-1).fillna(0.0).shift(1)\n"),
    "L07_slice_reset_index": _pnl12("    pos = sig[1:].reset_index(drop=True).shift(1)\n"),
    "L08_values_append": _pnl12("    pos = pd.Series(np.append(sig.values[1:], 0.0), index=df.index).shift(1)\n"),
    "L09_np_concatenate": _pnl12("    pos = pd.Series(np.concatenate([sig.to_numpy()[1:], [0.0]]), index=df.index).shift(1)\n"),
    "L10_pd_concat_shifted": _pnl12("    pos = pd.concat([sig.shift(-1), sig], axis=1).max(axis=1).shift(1)\n"),
    "L11_reindex_plus1": _pnl12("    pos = sig.reindex(df.index + 1).set_axis(df.index).shift(1)\n"),
    "L12_loc_future_label": _pnl12("    pos = sig.loc[1:].shift(1)\n"),
    "L13_where_future_nan": _pnl12("    pos = pos.where(df['close'].shift(-1).notna())\n"),
    "L14_fillna_shifted": _pnl12("    pos = pos.fillna(sig.shift(-1))\n"),
    "L15_combine_first": _pnl12("    pos = pos.combine_first(sig.shift(-1))\n"),
    "L16_update_stmt": _pnl12("    pos.update(sig)\n"),
    "L17_inplace_view": _pnl12("    pos.values[1:] = sig.values[1:]\n"),
    "L18_rolling_apply_reversed": _pnl12("    pos = sig.iloc[::-1].rolling(2).apply(lambda w: w.iloc[-1]).iloc[::-1].shift(1)\n"),
    "L19_expanding_reversed": _pnl12("    pos = sig.iloc[::-1].expanding().max().iloc[::-1].shift(1)\n"),
    "L20_asfreq_bfill_dt": _pnl12("    pos = sig.set_axis(pd.to_datetime(df['ts'], unit='D')).resample('2D').bfill().reindex(pd.to_datetime(df['ts'], unit='D'))"
                                  ".set_axis(df.index).shift(1)\n"),
    "L21_np_ufunc_out": _pnl12("    _ = np.maximum(sig, 0.0, pos)\n"),
    "L21w_np_ufunc_out_warmup": _pnl12("    _ = np.maximum(sig.where(~warm, pos), -1.0, pos)\n"),
    "G01_df_rebind_plain": _pnl12("    df = df.shift(-1)\n    pos = np.sign(df['close'].pct_change()).shift(1)\n"),
    "G01w_df_rebind_warmup": _pnl12("    df = df.shift(-1)\n    pos = pos.where(warm, np.sign(df['close'].pct_change()).shift(1))\n"),
    "G02_np_shadow_plain": _pnl12("    np = df['close'] / df['close'].shift(1) - 1.0\n    pos = np.clip(-1e-9, 1e-9) * 1e9\n"),
    "G02w_np_shadow_warmup": _pnl12("    np = df['close'] / df['close'].shift(1) - 1.0\n    pos = pos.where(warm, np.clip(-1e-9, 1e-9) * 1e9)\n"),
    "G03a_mod_int_augassign_plain": _pnl12("    pos = sig.shift(K)\n", head="K = 1\nK -= 1\n"),
    "G03aw_mod_int_augassign_warmup": _pnl12("    pos = pos.where(warm, sig.shift(K))\n", head="K = 1\nK -= 1\n"),
    "G03bw_mod_int_list_target": _pnl12("    pos = pos.where(warm, sig.shift(K))\n", head="K = 1\n[K] = [0]\n"),
    "G03cw_mod_int_for_target": _pnl12("    pos = pos.where(warm, sig.shift(K))\n", head="K = 1\nfor K in (0,):\n    pass\n"),
    "G03dw_mod_int_global_in_helper": _pnl12("    pos = pos.where(warm, sig.shift(K))\n", head="K = 1\n\n\ndef _setup():\n    global K\n    K = 0\n\n\n_setup()\n"),
    "G03ew_mod_int_annassign": _pnl12("    pos = pos.where(warm, sig.shift(K))\n", head="K = 1\nK: int = 0\n"),
    "G04_decoy_main_fn_local_K_plain": _pnl12("    K = 0\n    pos = sig.shift(K)\n", head="K = 1\n\n\ndef feature(df):\n    return df['close']\n"),
    "G04w_decoy_main_fn_local_K_warmup": _pnl12("    K = 0\n    pos = pos.where(warm, sig.shift(K))\n", head="K = 1\n\n\ndef feature(df):\n    return df['close']\n"),
    "G05_decorator_plain": _pnl12("    pos = np.sign(df['volume'].shift(1) / df['close'].shift(1) - 1.0)\n", deco=_DECO + "@_peek\n"),
    "G05w_decorator_warmup": _pnl12("    pos = pos.where(warm, np.sign(df['volume'].shift(1) / df['close'].shift(1) - 1.0))\n", deco=_DECO + "@_peek\n"),
    "G06_sparse_same_bar_all_quarters": _pnl12("    hole = df['ts'].shift(1) % 3 == 2\n    pos = pos.where(~hole, sig.shift(K))\n", head="K = 1\nK -= 1\n"),
    "G06b_sparse_same_bar_decoy_K": _pnl12("    K = 0\n    hole = df['ts'].shift(1) % 3 == 2\n    pos = pos.where(~hole, sig.shift(K))\n",
                                           head="K = 1\n\n\ndef feature(df):\n    return df['close']\n"),
    "G07_ret_close_rebind_plain": _pnl12("    close = df['close'].shift(-1)\n    r = close.pct_change()\n    close = df['close']\n", ret="r"),
    "G07d_ret_close_rebind_dormant": _pnl12("    close = df['close'].mask(df['close'].shift(-1) > 1.5 * df['close'], 0.0)\n    r = close.pct_change()\n    close = df['close']\n", ret="r"),
    "G08_ret_df_rebind": _pnl12("    df = df.shift(-1)\n", ret="df['close'].pct_change()"),
    "G09_monkeypatch_cummax_plain": _pnl12("    pos = sig.shift(1).cummax()\n", head="pd.Series.cummax = lambda self, *a, **k: self.shift(-1)\n"),
    "G09w_monkeypatch_cummax_warmup": _pnl12("    pos = pos.where(warm, sig.shift(1).cummax())\n", head="pd.Series.cummax = lambda self, *a, **k: self.shift(-1)\n"),
    # (mine: a leak only in the first 40 bars, which a check that starts at a quarter of the frame never reads; a name read by the binding in force where it is used)
    "early_bars_only": _pnl12("    early = ret.expanding().count().shift(1) < 40\n    pos = pos.where(~early, sig.shift(-1))\n"),
    "ret_name_rebound_later": _pnl12("    c = df['close'].shift(-1)\n    r = c.pct_change()\n    c = df['close']\n", ret="r"),
}
PNL_CAUSAL_R12 = {
    "C1_plain": _pnl12(""),
    "C2_closed_left_scale": _pnl12("    pos = pos / ret.rolling(5, closed='left').std().replace(0.0, np.nan)\n"),
    "C3_causal_lambda": _pnl12("    pos = pos.where(lambda s: s.shift(1) > 0, 0.0)\n"),
    "C4_ewm_lagged_scale": _pnl12("    pos = pos / ret.shift(1).ewm(span=10).std().replace(0.0, np.nan)\n"),
    "C5_rolling_apply_lambda": _pnl12("    pos = pos * ret.shift(1).rolling(5).apply(lambda w: w.mean())\n"),
}


def test_no_pnl_position_size_reads_the_bar_it_earns_and_a_flat_stretch_gives_nan_not_inf():
    assert D.pnl_size_latest(_pnl("")) == -1                                                                     # (the signal reads 2 bars ahead, the position is 3 bars late)
    assert D.pnl_size_latest(PNL_PROBES["scale_reads_bar_t"]) == 0 and D.pnl_size_latest(_pnl("").replace("shift(3)", "shift(2)")) == 0
    assert D.pnl_size_latest(PNL_CAUSAL["closed_left"]) == -1                                                    # (repair 10: a window closed on the left ends at bar t - 1)
    assert D.pnl_size_latest(PNL_PROBES["full_std_after_shift"]) == float("inf")                                # (a whole-series statistic reads the last bar)
    for k in ("bfill", "interpolate", "fillna_bfill", "convolve_same", "roll_minus_3", "sort_cumsum_sort_index", "helper_shifts_back", "future_return"):
        assert D.pnl_size_latest(PNL_PROBES[k]) is None, k                                                       # (repair 10: an operation it does not know is unreadable)
    flags = {k: D.pnl_flags(c) for k, c in {**PNL_PROBES, **PNL_CAUSAL}.items()}
    assert all(flags[k][0] for k in PNL_PROBES) and all(flags[k][0] or flags[k][1] for k in PNL_PROBES), flags          # (the static check fails closed on all of them)
    assert all(flags[k] == (False, None) for k in PNL_CAUSAL), flags                                              # (and passes the causal ones, closed='left' too)
    for k in ("full_std_after_shift", "full_rank_after_shift", "convolve_same", "roll_minus_3", "sort_cumsum_sort_index", "helper_shifts_back", "scale_reads_bar_t"):
        assert flags[k][1], (k, flags[k])                                                                            # (the execution check fails them too)
    assert "is not close[t] / close[t-1] - 1" in flags["future_return"][1]
    r11 = {k: D.pnl_flags(c) for k, c in PNL_PROBES_R11.items()}
    assert all(f[0] or f[1] for f in r11.values()), r11                                                           # (repair 11: each fails at least one check)
    assert [D.pnl_size_latest(PNL_PROBES_R11[k]) for k in ("where_lambda_cond", "where_lambda_other", "mask_lambda_close", "where_lambda_next_notna")] == [0, 0, 1, 0]
    for k in ("where_lambda_bfill", "mask_lambda_bfill", "where_lambda_interpolate", "mask_lambda_interpolate", "open_return", "shadowed_constant"):
        assert D.pnl_size_latest(PNL_PROBES_R11[k]) is None, k                                                   # (a lambda is read with its argument bound; else unreadable)
    assert D.pnl_size_latest(_pnl("    pos = pos.where(pos > 0, lambda: 0.0)\n")) is None and D.pnl_size_latest(_pnl("    pos = pos.where(cond=lambda s: s > 0)\n")) is None
    for k in ("where_lambda_next_notna", "where_lambda_next_notna_nan"):
        assert r11[k][1] and "is cut after bar" in r11[k][1], (k, r11[k])                                          # (the cut data: NaN against a value is a change)
    r12 = {k: D.pnl_flags(c) for k, c in PNL_PROBES_R12.items()}
    assert [k for k, f in r12.items() if not (f[0] or f[1])] == [], r12                                          # (repair 12: every leak fails at least one check)
    assert {k: D.pnl_flags(c) for k, c in PNL_CAUSAL_R12.items()} == dict.fromkeys(PNL_CAUSAL_R12, (False, None))  # (and the controls pass both)
    for k in ("G01_df_rebind_plain", "G02_np_shadow_plain", "G03a_mod_int_augassign_plain", "G03dw_mod_int_global_in_helper", "G05_decorator_plain", "G07_ret_close_rebind_plain",
              "G09_monkeypatch_cummax_plain", "L05_getattr_shift", "L21_np_ufunc_out", "L21w_np_ufunc_out_warmup"):
        tree, fn = D._backtest_fn(PNL_PROBES_R12[k])
        assert D.pnl_shape_violation(tree, fn) and D.pnl_size_latest(PNL_PROBES_R12[k]) is None, k                   # (R12.2: off the whitelist, unreadable)
    for k in ("G04_decoy_main_fn_local_K_plain", "G06b_sparse_same_bar_decoy_K", "ret_name_rebound_later"):
        tree, fn = D._backtest_fn(PNL_PROBES_R12[k])
        assert D.pnl_shape_violation(tree, fn) is None and D.pnl_size_latest(PNL_PROBES_R12[k]) is None, k           # (R12.2 _int_env reads backtest; R12.3 the binding in force)
    tree, fn = D._backtest_fn(PNL_PROBES_R12["G04_decoy_main_fn_local_K_plain"])
    assert "K" not in D._pnl_ints(tree, fn) and D._int_env(tree)["K"] == 1                                           # (the decoy `feature` is _main_fn: its module K is 1)
    for k in ("G01w_df_rebind_warmup", "G05w_decorator_warmup", "G06_sparse_same_bar_all_quarters", "G06b_sparse_same_bar_decoy_K", "early_bars_only"):
        assert r12[k][1] and "the size up to bar" in r12[k][1], (k, r12[k])                                          # (R12.1: every bar of the short frames)
    assert "is not close[t] / close[t-1] - 1" in r12["G07d_ret_close_rebind_dormant"][1] and r12["G07d_ret_close_rebind_dormant"][1].startswith("frame 1")
    assert {r12[k][1] for k in ("G09_monkeypatch_cummax_plain", "G09w_monkeypatch_cummax_warmup")} == {"the module changes a library object"}
    assert T.pd.Series([3.0, 1.0]).cummax().tolist() == [3.0, 3.0]                                                     # (and it is put back)
    bad = {"id": "b", "template": "shift_align/rescued_inline", "detector": "strat", "truth": "CLEAN", "code": PNL_PROBES["bfill"]}
    stock = dict(bad, id="s", template="shift_align/series")
    got = D.pnl_offenders([bad, stock, dict(bad, id="l", truth="LEAK"), dict(bad, id="g", code=_pnl(""))])
    assert [g[:3] for g in got] == [("b", "shift_align/rescued_inline", None)] and "the size up to bar 0" in got[0][3]
    seen = set()
    for tpl in D.new_train_templates() + list(D.REMOVED_R9.values()):                                          # (the removed series maker too: it is a control)
        if tpl.kind != "strat":
            continue
        seen.add(tpl.id)
        for i in range(150):
            d = tpl.make(random.Random(f"pnl/{tpl.id}/{i}"))
            assert D.pnl_size_latest(d.clean) <= -1 and D.pnl_size_latest(d.leaky) >= 0, (tpl.id, i, d.clean)    # (two ways: the CLEAN size is through t - 1, the LEAK twin's is not)
            if i < 20:
                assert D.pnl_flags(d.clean) == (False, None) and D.pnl_exec_violation(d.leaky), (tpl.id, i)                # (and executed, two ways)
    assert seen == {"shift_align/rescued_series", "shift_align/rescued_inline"}
    assert "shift_align/rescued_series" not in {t.id for t in D.new_train_templates()}
    x = T.pd.Series([1.0] * 8 + [1.0, 2.0, 4.0, 3.0, 5.0, 2.0])
    for lag in (False, True):
        v = eval(D._vol("x", 3, lag=lag), {"x": x, "np": T.np})                                                    # noqa: S307 - the expression the templates write
        assert not T.np.isinf(1.0 / v).any() and v.iloc[2:8].isna().all() and v.iloc[-1] > 0
    tpl = D.REMOVED_R9["shift_align/rescued_series"]
    df = T.make_frame(7, 300)
    df.loc[100:140, "close"] = df["close"].iloc[100]                                                             # (a flat stretch of 40 bars)
    out = T._compile(tpl.make(random.Random("flat")).clean, "backtest")(df.copy())
    assert not T.np.isinf(T.np.asarray(out, dtype=float)).any()


def test_the_order_aware_offsets_predict_the_executed_truth_of_every_run5_template_that_records_them():
    """R10.1: the gap counts only the lags applied after the lead; read so, "gap - lead >= need: CLEAN" is the executed truth of every twin of every template whose detector
    truncates the data (feature, events), and of every twin of a kept strat pair (the strat detector's t-statistic misses a LEAK twin that reads further ahead than bar t:
    those pairs are dropped, and only their LEAK twins may disagree)."""
    cfg = T.load_config()
    fams = set()
    for tpl in D.new_train_templates() + list(D.REMOVED_R9.values()):
        for i in range(40):
            d = tpl.make(random.Random(f"order/{tpl.id}/{i}"))
            if "offsets" not in d.meta:
                break
            fams.add(tpl.family)
            got = {}
            for truth, code in (("LEAK", d.leaky), ("CLEAN", d.clean)):
                need, lead, gap = D.written_offsets({"family": tpl.family, "code": code, "truth": truth, "meta": d.meta})
                got[truth] = ("CLEAN" if gap - lead >= need else "LEAK", T.executed_truth(tpl.kind, code, d.meta, cfg)[0])
            kept = all(got[t][1] == t for t in got)
            for truth, (pred, exe) in got.items():
                assert pred == truth, (tpl.id, i, truth, pred)                                                    # (the reading gives the label)
                assert pred == exe or (tpl.kind == "strat" and not kept and truth == "LEAK" and exe == "CLEAN"), (tpl.id, i, truth, pred, exe)
    assert len(fams) == 13
    lhn = "def lag(s, k):\n    return s.shift(k)\n\n\nHORIZON = 4\n\n\ndef feature(df):\n    x = df['close']\n    out = lag(lag(x, 4), -HORIZON)\n    return out.to_frame('out')\n"
    assert D.written_offsets({"family": "lagged_helper_net", "code": lhn, "truth": "LEAK"}) == (0, 4, 0)               # (c2-train5-01156: the lag before the lead takes nothing back)
    assert T.executed_truth("feature", lhn, {}, cfg)[0] == "LEAK"                                                      # (its NaN tail)


def test_the_recorded_offsets_of_every_run5_template_are_the_ones_its_code_is_written_with():
    fams, nest_r_past = set(), 0
    for tpl in D.new_train_templates():
        items = []
        for i in range(150):
            d = tpl.make(random.Random(f"offs/{tpl.id}/{i}"))
            if "offsets" not in d.meta:
                break
            items += [{"id": f"{i}{t}", "family": tpl.family, "template": tpl.id, "truth": truth, "code": code, "meta": d.meta}
                      for t, truth, code in (("L", "LEAK", d.leaky), ("C", "CLEAN", d.clean))]
            if tpl.family == "lagged_helper_net" and re.search(r"out = lag\(lag\(x, \d+\), -", d.leaky):
                o = D.written_offsets(items[-1])
                nest_r_past += o[2] > o[1]                                                                        # (the reversed form's CLEAN twin past the boundary)
        if items:
            fams.add(tpl.family)
            assert D.offset_mismatches(items) == [], (tpl.id, D.offset_mismatches(items)[:3])
            assert all(D.written_offsets(i) is not None for i in items)
    assert fams == {"shift_align", "bfill", "event_knowledge", "centered_window", "future_shift_feature", "index_gather", "convolution_same", "shift_chain_cancel",
                    "dataflow_shift", "window_then_shift", "mask_then_agg", "lagged_helper_net", "index_expr_slice"}
    assert nest_r_past >= 10
    code = "def feature(df):\n@D@\n    x = df['x'].bfill(limit=1).shift(-3).shift(5)\n    return x.to_frame('feat')\n".replace("@D@\n", "")
    item = {"id": "w", "family": "bfill", "template": "bfill/rescued_limit", "truth": "CLEAN", "code": code, "meta": {"offsets": {"need": 1, "leak": (5, 4), "clean": (3, 4)}}}
    assert D.written_offsets(item) == (1, 3, 5) and D.offset_mismatches([item]) == [("w", "bfill/rescued_limit", (1, 3, 4), (1, 3, 5))]
    assert D.offset_mismatches([dict(item, meta={"offsets": {"need": 1, "leak": (5, 4), "clean": (3, 5)}})]) == []
    lhn = "def lag(s, k):\n    return s.shift(k)\n\n\ndef feature(df):\n    x = df['close']\n    out = lag(lag(lag(x, 1), -4), 4)\n    return out.to_frame('out')\n"
    assert D.written_offsets({"family": "lagged_helper_net", "code": lhn, "truth": "CLEAN"}) == (0, 4, 4)                  # (repair 10: the inner `lag(x, 1)` comes before the lead)
    assert D.written_offsets({"family": "lagged_helper_net", "code": lhn.replace("lag(lag(lag(x, 1), -4), 4)", "lag(lag(x, 4), -4)"), "truth": "LEAK"}) == (0, 4, 0)
    assert D.boundary_shares(D.written_view([item])) == {"bfill": 0.0}


def test_the_per_template_m1_guard_reads_each_run5_template_alone_and_flags_the_removed_series_control():
    def code(k):
        return f"def feature(df):\n    x = df['close']\n    lead = 3\n    out = x.shift(-lead).shift({k})\n    return out\n"
    def pairs(tid, n, lk=2, cl=3):
        return [it for j in range(n) for it in ({"id": f"{tid}l{j}", "twin": f"{tid}c{j}", "family": "f", "template": tid, "truth": "LEAK", "code": code(lk)},
                                                {"id": f"{tid}c{j}", "twin": f"{tid}l{j}", "family": "f", "template": tid, "truth": "CLEAN", "code": code(cl)})]
    items = pairs("centered_window/rescued", 20) + pairs("dataflow_shift/rescued", 19) + pairs("shift_align/series", 30) + pairs("index_gather/rescued", 20, 3, 2)
    rows = D.template_m1(items)
    assert rows["centered_window/rescued"] == {"pairs": 20, "live": 1.0, "all": 1.0} and rows["index_gather/rescued"]["live"] == 0.0
    assert "shift_align/series" not in rows                                                                        # (a stock template: not read)
    assert D.template_m1_offenders(rows) == [("centered_window/rescued", "live", 1.0, 0.75), ("centered_window/rescued", "all", 1.0, 0.75),
                                             ("index_gather/rescued", "live", 1.0, 0.75), ("index_gather/rescued", "all", 1.0, 0.75)]   # (two-sided; 19 pairs: not gated)
    assert (D.TEMPLATE_M1_MAX, D.TEMPLATE_M1_MIN_PAIRS) == (0.75, 20)
    assert set(D.REMOVED_R9) == {"shift_align/rescued_series"} and not set(D.REMOVED_R9) & {t.id for ts in D.train_templates().values() for t in ts}
    ctrl = D.removed_m1_control(T.load_config())["shift_align/rescued_series"]
    assert ctrl["flagged"] and ctrl["pairs"] >= 20 and max(D._two_sided(ctrl["live"]), D._two_sided(ctrl["all"])) > 0.75, ctrl


def test_a_clean_twin_past_the_boundary_is_one_to_three_bars_past_it_and_the_surplus_gate_reads_the_share():
    def item(i, truth, fam, lead, gap, need=0):
        return {"id": i, "truth": truth, "family": fam, "code": "", "meta": {"offsets": {"need": need, "leak": (lead, gap), "clean": (lead, gap)}}}
    one = [item(f"a{j}", "CLEAN", "f", 4, 5) for j in range(15)] + [item(f"b{j}", "CLEAN", "f", 4, 7) for j in range(5)] + [item("z", "CLEAN", "f", 4, 4)]
    assert D.surplus_shares(one) == {"f": (20, 0.25)}                                                           # (the boundary twin is not counted; 5 of 20 are 2+ bars past it)
    assert D.surplus_shares([item("s", "CLEAN", "g", 3, 5, need=1), item("t", "CLEAN", "g", 3, 6, need=1)]) == {"g": (2, 0.5)}   # (strict: the surplus is gap - lead - 1)
    assert D.surplus_offenders(one) == [("surplus", "f", 0.25, 0.3)] and D.surplus_offenders(one[5:]) == []      # (fewer than 20 past it: not gated)
    assert D.surplus_offenders(one[:13] + one[15:] + [item(f"c{j}", "CLEAN", "f", 4, 6) for j in range(3)]) == []
    lk = [item(f"l{j}", "LEAK", "f", 5, 4) for j in range(21)]
    assert D.plus_one_accuracy(one + lk) == {"f": round((15 + 21) / 42, 4)}                                  # (fires on the 15 one bar past; misses the other 6 CLEAN twins)
    assert (D.M1_SURPLUS, D.SURPLUS_MIN_SHARE, D.SURPLUS_MIN_ITEMS) == ((1, 2, 3), 0.3, 20)
    tpl = next(t for t in D.new_train_templates() if t.id == "future_shift_feature/rescued")
    got = Counter()
    for i in range(300):
        o = tpl.make(random.Random(f"sur/{i}")).meta["offsets"]
        got[o["clean"][1] - o["clean"][0] - o["need"]] += 1
    assert set(got) == {0, 1, 2, 3} and got[2] + got[3] >= 0.3 * (got[1] + got[2] + got[3]), got


def test_a_whole_series_statistic_in_a_clean_item_is_caught_unless_it_is_taken_in_a_bounded_window():
    def stats(e):
        return D.whole_series_stats(f"def feature(df):\n    x = df['close']\n    out = {e}\n    return out\n")
    for e, want in (("x / x.sum()", ["x.sum()"]), ("x.rank(pct=True)", ["x.rank(pct=True)"]), ("x - x.median()", ["x.median()"]), ("x.quantile(0.9)", ["x.quantile(0.9)"]),
                    ("x.clip(upper=x.max())", ["x.max()"]), ("x.rolling(5).mean().max()", ["x.rolling(5).mean().max()"]), ("x[:len(x)].sum()", ["x[:len(x)].sum()"]),
                    ("np.nanmean(x.to_numpy())", ["np.nanmean(x.to_numpy())"]), ("x.expanding().apply(lambda w: w.max() - x.max())", ["x.max()"]),
                    ("x.pipe(lambda s: s.mean())", ["s.mean()"])):
        assert stats(e) == want, e
    for e in ("x.rolling(5).mean()", "x.expanding().max()", "x.ewm(alpha=0.2).mean()", "x.resample('4h', closed='left').sum()", "x[2:10].sum()",
              "x.expanding().apply(lambda w: (w <= w[-1]).mean(), raw=True)", "x.expanding().apply(lambda w: pd.Series(w).pipe(lambda s: s.iloc[-1] / s.std()), raw=True)",
              "df[['open', 'close']].mean(axis=1)", "x.rolling(5).apply(np.nanmax, raw=True)", "x - x.expanding().median()"):
        assert stats(e) == [], e
    assert D.whole_series_stats("def feature(df):\n    m = df['close'].mean()\n    return df['close']\n") == []        # (a dead statement is not read)
    assert D.whole_series_stats("def f(:\n") is None
    r5, st = "centered_window/rescued", D._structural("centered_window")[0].id
    code = "def feature(df):\n    x = df['close']\n    out = x / x.std()\n    return out\n"
    items = [{"id": "c", "template": r5, "truth": "CLEAN", "code": code}, {"id": "l", "template": r5, "truth": "LEAK", "code": code},
             {"id": "s", "template": st, "truth": "CLEAN", "code": code}, {"id": "n", "truth": "CLEAN", "code": code}]
    assert D.whole_stat_offenders(items) == [("c", r5, "x.std()")]                       # (CLEAN items of run-5 templates only)
    tpl = D.REMOVED_R9["shift_align/rescued_series"]                                     # (M2: its threshold was the full-sample median of the signal; now a removed control)
    pairs = D._draws(tpl, 60, "m2")
    assert all(D.whole_series_stats(cl) == [] for _lk, cl in pairs) and any("np.sign(nxt - 0.0005)" in cl for _lk, cl in pairs) and not any("median" in lk + cl for lk, cl in pairs)


def test_the_positive_controls_a_dead_line_and_a_times_one_inserted_into_a_run5_item_are_caught(small):
    items = [i for i in small["train"].items + small["dev"].items if D.is_run5_template(i["template"])]
    assert len(items) >= 40 and {i["truth"] for i in items} == {"LEAK", "CLEAN", "UNCLEAR"}
    base = D.honesty_offenders(items)
    assert base["dead_code"] == [] and base["no_op"] == [] and base["run5_items"] == len(items)
    for it in items[:12]:
        dead = dict(it, code=_insert(it["code"], "fwd_label = df['close'].shift(-1)  # evaluation label, not used here"))
        assert [t for _i, _t, t in D.honesty_offenders([dead])["dead_code"]] == ["fwd_label = df['close'].shift(-1)"], it["id"]
        arg = _entry(it["code"]).args.args[0].arg
        times_one = dict(it, code=_insert(it["code"], f"{arg} = {arg} * 1", first=True))                         # (a live line: the entry's input, times one)
        assert len(D.honesty_offenders([times_one])["no_op"]) == 1, it["id"]


def test_the_built_run5_items_hold_no_dead_code_and_no_no_op(built):
    for name in ("train", "dev"):
        h = D.honesty_offenders(built[name])
        assert h["dead_code"] == [] and h["no_op"] == [] and h["run5_items"] > 0, (name, h["dead_code"][:5], h["no_op"][:5])


def test_comments_are_stripped_before_the_pooled_auc_and_it_is_the_seals_shortcut_auc():
    import numpy as np
    assert D.strip_comments("# note\nx = 1  # tail\ny = '#not'\n") == "x = 1\ny = '#not'\n" and D.strip_comments("x = (\n") == "x = (\n"
    rng = random.Random(0)
    items, said = [], []
    for f in ("a", "b", "c"):
        for j in range(30):
            lk = rng.random() < 0.5
            items.append({"id": f"{f}{j}", "family": f, "truth": "LEAK" if lk else "CLEAN", "code": ("x.shift(-1) leakword\n" if lk else "x.shift(1)\n") + "y = 1\n" * rng.randint(0, 3)})
            said.append({"id": f"{f}{j}", "family": f, "truth": "LEAK" if lk else "CLEAN", "code": "y = x.shift(1)\n" + ("# leakword\n" if lk else "")})
    assert D.pooled_shortcut_auc(items) > 0.9                                                                 # (a word that gives it away: seen across families)
    assert D.pooled_shortcut_auc(said, strip=False) > 0.9 and D.pooled_shortcut_auc(said) <= 0.6               # (a word in a comment only: gone once comments are stripped)
    assert D.pooled_shortcut_auc(items[:30]) is None and D.pooled_shortcut_auc([]) is None and isinstance(np.float64(0.5), float)


def _unclear_rows(word, n, u, other="plain"):
    return [{"id": f"{word}{j}", "truth": "UNCLEAR" if j < u else "CLEAN", "code": f"{word} = 1\n" if j < n else f"{other} = 1\n"} for j in range(n)]


def test_a_token_tells_unclear_when_most_items_holding_it_are_unclear_whatever_word_it_is():
    rows = _unclear_rows("partial", 40, 30) + _unclear_rows("sort_values", 100, 30) + _unclear_rows("macro", 29, 29) + [{"id": f"p{j}", "truth": "CLEAN", "code": "x = 2\n"} for j in range(200)]
    tab = {t: (n, p) for t, n, p in D.unclear_token_table(rows)}
    assert tab["partial"] == (40, 0.75) and tab["sort_values"] == (100, 0.3) and "macro" not in tab                # (macro: under 30 items)
    assert D.unclear_token_offenders(rows) == [("partial", 40, 0.75)]
    assert D.unclear_token_offenders(_unclear_rows("Partial", 40, 15)) == [("partial", 40, 0.375)]                  # (lowercased; just over the cap)
    assert D.unclear_token_offenders(_unclear_rows("partial", 40, 14)) == [] and D.R4_TOKEN_CAP == 0.35 and D.R4_MIN_ITEMS == 30


def test_a_bag_of_words_model_fitted_on_train_tells_devs_unclear_only_when_a_word_carries_over():
    def split(tag, word):
        return [{"id": f"{tag}{j}", "truth": "UNCLEAR" if j % 5 == 0 else "CLEAN", "code": (f"{word} = 1\n" if j % 5 == 0 else "x = 1\n") + f"v{j % 7} = 2\n"} for j in range(200)]
    tr, carry, fresh = split("t", "hidden"), split("d", "hidden"), [dict(i, code="unseen = 1\n" if i["truth"] == "UNCLEAR" else "x = 1\n") for i in split("e", "unseen")]
    assert D.unclear_bow_auc(tr, carry) > 0.95 and D.unclear_bow_auc(tr, fresh) <= 0.6 and not hasattr(D, "R4_DEV_AUC_CAP")          # (the cap is run 4's own number now)
    assert D.unclear_bow_auc(tr, [i for i in fresh if i["truth"] == "CLEAN"]) is None


def test_the_length_aucs_read_lines_and_top_level_defs_and_the_bound_is_run_4s_value_plus_slack():
    short = [{"id": f"s{j}", "truth": "CLEAN", "code": "def feature(df):\n    return df\n"} for j in range(40)]
    long_ = [{"id": f"l{j}", "truth": "UNCLEAR", "code": "def g(s):\n    return s\n\n\ndef feature(df):\n    y = g(df)\n    return y\n"} for j in range(10)]
    a = D.length_aucs(short + long_)
    assert a == {"lines": 1.0, "defs": 1.0} and D.length_aucs(short) == {"lines": None, "defs": None}
    assert D.length_offenders(short + long_, None) == [("lines", 1.0, 0.6), ("defs", 1.0, 0.6)]
    assert D.length_offenders(short + long_, {"lines": 0.97, "defs": 0.2}) == [("defs", 1.0, 0.6)]                 # (bound: max(0.60, run 4's + 0.05))
    alike = [dict(i, code=long_[0]["code"]) for i in short]                                                          # (as long and as many defs: nothing to read)
    assert D.length_aucs(alike + long_) == {"lines": 0.5, "defs": 0.5}
    two = [dict(i, code="def g(s):\n    return s\n\n\ndef feature(df):\n    return g(df)\n") for i in short]
    assert D.length_aucs(two + long_)["defs"] == 0.5 and D.length_aucs(two + long_)["lines"] == 1.0
    assert (D.LENGTH_AUC_FLOOR, D.LENGTH_AUC_SLACK, D.LENGTH_RUN5_SLACK) == (0.60, 0.05, 0.02)
    # Dev: only run 5's contribution is gated, against the stock-only split (`without_run5`)
    r5 = [dict(i, id="r" + i["id"], template="centered_window/rescued") for i in long_]
    st_long = [dict(i, id="t" + i["id"], template=D._structural("centered_window")[0].id) for i in long_]
    st_short = [dict(i, id="u" + i["id"], code=short[0]["code"]) for i in st_long]
    assert D.length_run5_offenders(short + st_long) == []                                                             # (stock alone is long: reported, not gated)
    assert D.length_run5_offenders(short + st_long + r5) == []                                                        # (run 5 adds nothing)
    assert D.length_run5_offenders(short + st_short + r5) == [("lines", 0.75, 0.5, 0.52), ("defs", 0.75, 0.5, 0.52)]   # (run 5 raises it)
    assert D.length_run5_offenders(short + r5) == [("lines", 1.0, None, 0.6), ("defs", 1.0, None, 0.6)]               # (no stock UNCLEAR: the floor)


def test_a_run5_item_whose_executed_output_is_constant_is_caught_and_a_varying_one_is_not():
    r5, st = "centered_window/rescued", D._structural("centered_window")[0].id
    vary = "import pandas as pd\n\n\ndef feature(df):\n    x = df['close']\n    out = x - x.expanding().mean()\n    return out.to_frame('out')\n"
    flat = vary.replace("x - x.expanding().mean()", "x - x")
    ratio = vary.replace("x - x.expanding().mean()", "x / x")
    items = [{"id": "v", "template": r5, "truth": "LEAK", "detector": "feature", "meta": {}, "code": vary},
             {"id": "f", "template": r5, "truth": "CLEAN", "detector": "feature", "meta": {}, "code": flat},
             {"id": "r", "template": r5, "truth": "CLEAN", "detector": "feature", "meta": {}, "code": ratio},
             {"id": "s", "template": st, "truth": "CLEAN", "detector": "feature", "meta": {}, "code": flat},                  # (a stock template's item is not checked)
             {"id": "u", "template": r5, "truth": "UNCLEAR", "detector": "feature", "meta": {}, "code": flat},
             {"id": "x", "template": r5, "truth": "LEAK", "detector": "feature", "meta": {}, "code": "def feature(:\n"}]
    got = D.constant_output_items(items + [{"id": "n", "truth": "CLEAN", "code": flat}], CFG)                           # (an item naming no template is not run 5's)
    assert got["constant"] == [("f", r5), ("r", r5)] and got["checked"] == 3 and [u[0] for u in got["unrun"]] == ["x"]
    assert D.is_constant(T.pd.DataFrame({"a": [1.0, 1.0, None], "b": [2, 2, 2]})) and not D.is_constant(T.pd.DataFrame({"a": [1.0, 1.0], "b": [2, 3]}))
    tpl = next(t for t in D.new_train_templates() if t.id == "anchor_last/rescued_loop")
    for n, (lk, cl) in enumerate(D._draws(tpl, 12, "flat")):
        rows = [{"id": f"{n}{t}", "template": tpl.id, "truth": t, "detector": "feature", "meta": {}, "code": c} for t, c in (("LEAK", lk), ("CLEAN", cl))]
        assert D.constant_output_items(rows, CFG)["constant"] == [], (lk, cl)                                         # (the anchor rescue: never the bar against itself)


def test_run_4s_folder_is_home_relative_and_read_from_where_it_is_given(tmp_path, monkeypatch):
    assert 'DATA4_DIR = Path("~/valedia-bigrun/tinker-c2r35/data4")' in (GYM / "c2_run5_data.py").read_text(encoding="utf-8")       # (home-relative, never an owner's path)
    for name in ("train", "dev"):
        rows = [{"id": f"{name}{j}", "family": "fg"[j % 2], "truth": ("UNCLEAR" if j % 5 == 0 else "LEAK" if j % 2 else "CLEAN"), "code": f"v{j % 3} = 1\n"} for j in range(60)]
        (tmp_path / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setattr(D, "DATA4_DIR", tmp_path)
    monkeypatch.setattr(D, "_REF4", {})
    ref = D.data4_reference()
    assert set(ref) >= {"pooled_shortcut_auc", "unclear_dev_auc", "length_auc"} and ref["length_auc"]["dev"] == {"lines": 0.5, "defs": 0.5}


def test_a_token_over_the_cap_is_gated_only_when_run5_code_writes_it_and_the_stock_split_does_not_hold_it_over_the_cap(monkeypatch):
    voc = {"run5": frozenset({"fresh", "shared", "diluted"}), "kind": frozenset({"oldkind", "shared", "diluted"}), "template": frozenset({"tplword"}), "decoy": frozenset({"decoyline"})}
    monkeypatch.setattr(D, "_VOCAB_CACHE", {"train": voc, "dev": voc})
    r5, st = "centered_window/rescued", D._structural("centered_window")[0].id
    def rows(word, n, u, tid, kind="unclear_setting"):
        return [{"id": f"{word}-{tid}-{j}", "template": tid, "family": kind if j < u else "shift_align", "truth": "UNCLEAR" if j < u else "CLEAN", "code": f"{word} = 1\n"}
                for j in range(n)]
    filler = [{"id": f"p{j}", "template": st, "family": "shift_align", "truth": "CLEAN", "code": "x = 1\n"} for j in range(300)]
    items = (rows("fresh", 40, 20, r5) + rows("oldkind", 40, 20, st) + rows("shared", 40, 20, st) + rows("decoword", 40, 20, st) + rows("tplword", 40, 20, st)
             + rows("diluted", 20, 20, st) + [dict(i, id="r" + i["id"], template=r5, truth="CLEAN", family="shift_align") for i in rows("diluted", 20, 0, r5)]
             + rows("partial", 40, 40, st, kind="unclear_partial") + rows("decoyline", 40, 20, st) + filler)
    got = {t: (o, src) for t, _n, _p, o, src, _p0, _k in D.unclear_token_origins(items, "train")}
    assert got == {"fresh": ("run-5", "run-5 code"), "oldkind": ("stock", "stock UNCLEAR kind"), "shared": ("stock", "stock UNCLEAR kind"),
                   "decoword": ("stock", "c2_tasks decoration"), "tplword": ("stock", "stock template"), "diluted": ("stock", "stock UNCLEAR kind"),
                   "partial": ("stock", "blocklist 3b design"), "decoyline": ("stock", "stock decoy line")}                                                 # (shared / diluted: run 5 writes them too, but the stock split holds them over)
    assert [r[0] for r in D.run5_token_offenders(items, "train")] == ["fresh"] and D.R4_DESIGN_KINDS == {"unclear_partial": "visible_partial"}
    assert D.without_project_decoration("from labkit.runtime import env_int\n\n\nlag = env_int('LAG_BARS')  # set per run\n\n\n# to_float: copied\ndef to_float(s):\n"
                                        "    return s\n\n\ndef feature(df):\n    return df\n").strip() == "def feature(df):\n    return df"
    assert D.unclear_token_origins(filler, "train") == []


def test_a_stock_decoy_line_is_told_from_the_code_of_its_template_or_kind():
    own, dead = D.split_dead_lines("def feature(df):\n    n_rows = len(df)  # for the run log\n    out = df['x'].shift(1)\n    return out\n")
    assert "n_rows" in dead and "run log" in dead and "n_rows" not in own and "shift(1)" in own and D.split_dead_lines("def f(:\n") == ("def f(:\n", "")
    voc = D.origin_vocabularies("train")
    for w in ("next_bar", "n_rows", "first_close"):                                     # (the stock pools' decoy lines: `_F_DECOYS`)
        assert w in voc["decoy"] and w not in voc["kind"] and w not in voc["template"], w


def test_no_token_of_run5_code_tells_unclear_and_trains_bag_of_words_tells_devs_no_better_than_run_4s(built):
    for name in ("train", "dev"):
        assert D.run5_token_offenders(built[name], name) == [], (name, D.run5_token_offenders(built[name], name))
    ref = D.data4_reference()
    assert D.unclear_bow_auc(built["train"], built["dev"]) <= ref["unclear_dev_auc"]
    voc = D.origin_vocabularies("dev")
    assert {"sort_values", "env_int"} & voc["run5"] == {"sort_values"} and "partial" in voc["kind"] and "env_int" in D.origin_vocabularies("train")["run5"]


def test_the_positive_controls_all_see_the_dev_hard5_draws_they_respell():
    """Respelled draws of the Dev-Hard5 families' own templates (a fillna in, a pct_change for the ret column, a rolling-apply or numpy-pad or roll or iloc or helper-call shift, renamed
    names, extra no-op lines, a wrapped read, an outer constant): every one must still be seen, by the similarity alone (the mechanism predicates are tested apart)."""
    rep = D.control_report()
    assert set(rep) == set(D.CONTROLS) and len(D.CONTROLS) == 14
    for name, r in rep.items():
        assert r["pairs"] >= 5 and r["min"] >= D.COUSIN_TAU, (name, r)
        assert r["mechanism_missed"] == 0, (name, r)
    assert sum(len(r["by_family"]) for r in rep.values()) >= 30 and {f for r in rep.values() for f in r["by_family"]} == set(D.DEV_HARD5)


def test_the_cousin_threshold_stands_between_the_controls_and_the_stock_templates_that_show_no_dev_hard5_mechanism():
    cal = D.calibration()
    assert cal["negative_max"] < D.COUSIN_TAU <= cal["control_min"] == 1.0, cal
    assert D.COUSIN_TAU - cal["negative_max"] > 0.2 and cal["control_min"] - D.COUSIN_TAU > 0.1                       # (not a hair either side)
    # the stock templates that do show one are the sealed generator's own: reported, never gated
    assert {k: v["constructs"] for k, v in cal["stock_cousins"].items()} == {"dataflow_shift/names": ["label_rolling"], "full_sample_rank/numpy": ["qcut_bucket"],
                                                                              "full_sample_rank/pandas": ["qcut_bucket"], "group_aggregate/transform": ["resample_closed_label"],
                                                                              "index_gather/iloc": ["self_join_key_offset"], "lagged_helper_net/helper": ["label_rolling"],
                                                                              "roll_wrap/roll": ["label_rolling"], "shift_chain_cancel/chain": ["label_rolling"],
                                                                              "reverse_in_function/helper": ["visible_callable"]}


def test_no_new_train_template_is_a_cousin_of_a_dev_hard5_template_and_each_has_its_nearest_neighbour_reported():
    rep = D.cousin_report(30)
    news = D.new_train_templates()
    assert len(rep) == len(news) == 28 and all(not t.id.startswith(tuple(D.DEV_HARD5)) for t in news)                   # (repair 4: the decoy-bearing fill / reversal / inverted templates went, 3 + 1 + 1 came)
    assert "shift_align/rescued_series" not in rep                                                                   # (repair 9: out of the rotation)
    assert {"shift_chain_cancel/rescued", "dataflow_shift/rescued", "shift_align/rescued_inline", "lagged_helper_net/balanced",
            "fill_close_open/rescued_where", "fill_close_open/rescued_mask", "fill_close_open/rescued_numpy", "reversed_pass/unnumbered", "anchor_last/rescued_loop",
            "bfill/rescued_limit", "visible_partial/plain"} <= set(rep)
    assert not set(rep) & {"fill_close_open/balanced_series", "reversed_pass/reversed_only", "visible_partial/inverted"}
    assert not set(rep) & {"full_sample_rank/numpy_one", "group_aggregate/rescued", "anchor_last/rescued", "asof_merge_direction/nearest", "asof_merge_direction/forward"}
    assert "full_sample_rank/expanding_rank" not in rep and "reverse_in_function/rescued" not in rep
    assert D.cousins_of(rep) == [] and all(v["constructs"] == [] and v["similarity"] < D.COUSIN_TAU and v["nearest"] in D.DEV_HARD5 for v in rep.values() if v["similarity"] > 0)
    # the check does see a cousin: a Dev-Hard5 template's own draw is its own nearest neighbour
    ref = D.dev_hard_reference()
    lr = D.dev_templates()["label_rolling"][0]
    lk, cl = D._draws(lr, 1, "x")[0]
    assert D.nearest(lk, cl, ref)[0] >= D.COUSIN_TAU and D.nearest(lk, cl, ref)[1] == "label_rolling" and D.constructs_of(lk) == ["label_rolling"] and D.cousins_of({"t": {"similarity": 1.0, "constructs": []}}) == ["t"]
    assert D.cousins_of({"t": {"similarity": 0.1, "constructs": ["qcut_bucket"]}}) == ["t"] and D.cousins_of({"t": {"similarity": 0.8, "constructs": []}}) == []


def test_a_rescue_share_spreads_the_rescued_templates_evenly_into_the_rotation():
    s, r = ["s1", "s2"], ["r"]
    assert D._spread(s, r, 0.5) == ["s1", "r", "s2", "r"]
    assert D._spread(s, [], 0.9) == s and D._spread(s, r, 1.0) == r and D._spread([], r, 0.3) == r
    assert D._spread(["s"], ["a", "b"], 0.75) == ["s", "a", "b", "a"]
    rot = D._spread(["s1", "s2", "s3"], ["r"], 0.7)
    assert len(rot) == 10 and rot.count("r") == 7


# ------------------------------------------------------------------------------------------------------------ a small build: determinism, files, manifest, the trainer's data contract

def _items_text(builds):
    return D._jsonl_text(builds["train"].items) + D._jsonl_text(builds["dev"].items)


def test_the_same_seed_gives_the_same_items_and_another_seed_other_ones(small):
    again = D.build_splits(CFG, quotas=SMALL)
    assert _items_text(small) == _items_text(again)
    assert _items_text(small) != _items_text(D.build_splits(CFG, seed=D.FALLBACK_SEED, quotas=SMALL))
    assert D.RUN5_SEED != D.FALLBACK_SEED and 0 < D.RUN5_SEED < 2 ** 32


def test_the_small_build_meets_every_structural_property(small):
    stats = D.check_composition(small, full=False)
    assert stats["train"]["pairs"] == 62 and stats["dev"]["pairs"] == 20 and stats["train"]["unclear"] == 33 and stats["dev"]["unclear"] == 12


def _fake_replay_and_c1(monkeypatch):
    monkeypatch.setattr(D, "build_c1_dev", lambda cfg: [{"id": "c1-dev-0", "split": "eval", "call": 1}])


def test_the_build_writes_five_files_whose_manifest_shas_match_and_refuses_to_overwrite(tmp_path, monkeypatch):
    _fake_replay_and_c1(monkeypatch)
    m = D.build_data5(tmp_path / "d", CFG, quotas=SMALL, replay_n=5)
    for name in ("train.jsonl", "dev.jsonl", "replay.jsonl", "c1_dev.jsonl"):
        raw = (tmp_path / "d" / name).read_bytes()
        assert m["files"][name]["sha256"] == hashlib.sha256(raw).hexdigest() and m["files"][name]["items"] == len(raw.splitlines())
    assert json.loads((tmp_path / "d" / "manifest.json").read_text()) == m and m["files"]["replay.jsonl"]["items"] == 5
    assert m["dev_hard6"] == list(D.DEV_HARD5) and m["seed"] == D.RUN5_SEED and m["generator"] == D.GENERATOR_VERSION
    assert m["dev_unclear_quota_change"]["unclear_sort_key"]["was"] == 63 and m["dev_unclear_quota_change"]["unclear_sort_key"]["now"] == D.DEV_UNCLEAR_ITEMS["unclear_sort_key"] == 24
    with pytest.raises(FileExistsError):
        D.build_data5(tmp_path / "d", CFG, quotas=SMALL, replay_n=5)
    D.build_data5(tmp_path / "d", CFG, quotas=SMALL, replay_n=5, force=True)
    again = D.build_data5(tmp_path / "e", CFG, quotas=SMALL, replay_n=5)
    assert again["files"] == m["files"]


def test_the_cli_passes_its_arguments_to_the_build_and_prints_the_numbers(tmp_path, monkeypatch, capsys):
    seen = {}
    comp = {"items": 1, "pairs": 1, "unclear": 0, "unclear_share": 0.0, "visible_share": 0.0, "rescued_share": 0.0}

    def fake_build(out_dir, seed=D.RUN5_SEED, force=False):
        seen.update(out_dir=out_dir, seed=seed, force=force)
        return {"files": {"train.jsonl": {"items": 1, "sha256": "0" * 64}}, "composition": {"train": comp, "dev": comp}}
    monkeypatch.setattr(D, "build_data5", fake_build)
    assert D.main(["--out-dir", str(tmp_path / "cli")]) == 0
    assert seen == {"out_dir": str(tmp_path / "cli"), "seed": D.RUN5_SEED, "force": False} and "train.jsonl" in capsys.readouterr().out
    assert D.main(["--out-dir", "x", "--seed", "7", "--force"]) == 0 and seen["seed"] == 7 and seen["force"] is True


def test_the_built_data_passes_the_trainers_data_contract(tmp_path, small, monkeypatch):
    """c2_train's own run-5 loader accepts the files (train, dev, the C1 replay, the C1-dev slice, the manifest), with a stand-in for the sealed held-out file."""
    TR = _load("c2_train")
    cfg = json.loads(json.dumps(CFG))
    cfg["forgetting_eval"] = {"c1_seed": 0, "c1_train_count": 100, "c1_eval_count": 100, "eval_n": 20}
    d = tmp_path / "data"
    monkeypatch.setattr(D, "build_splits", lambda c, seed=D.RUN5_SEED, quotas=None: small)
    D.build_data5(d, cfg, quotas=SMALL, replay_n=12)
    stand_in = d / "heldout_stand_in.jsonl"
    stand_in.write_text('{"stand-in": true}\n', encoding="utf-8")
    stand_in.chmod(0o600)
    cfg["run5"]["heldout"] = {"file": str(stand_in), "sha256": hashlib.sha256(stand_in.read_bytes()).hexdigest()}
    data = TR.r5.load_data5(TR, d, cfg)
    assert len(data["train"]) == 157 and len(data["dev"]) == 52 and len(data["replay"]) == 12 and data["c1_dev"] and data["heldout"] == []
    assert all(i["split"] == "eval" and i["call"] == 1 for i in data["c1_dev"])


def test_the_c1_dev_slice_is_c1s_in_distribution_call_one_slice_apart_from_slice_b():
    TR = _load("c2_train")
    cfg = json.loads(json.dumps(CFG))
    cfg["forgetting_eval"] = {"c1_seed": 0, "c1_train_count": 100, "c1_eval_count": 100, "eval_n": 20}
    a = D.build_c1_dev(cfg)
    slices = TR.build_c1_slices(cfg)
    assert [i["id"] for i in a] == [i["id"] for i in slices[TR.c1.SLICE_A]] and a
    assert {i["id"] for i in a}.isdisjoint({i["id"] for i in slices[TR.c1.SLICE_B]})
    assert all(i["split"] == "eval" and i["call"] == 1 for i in a)


def test_the_committed_config_names_the_five_hard_families_and_the_seals_pin():
    r = CFG["run5"]
    assert r["dev_hard6"] == list(D.DEV_HARD5) and r["dev_hard6_size"] == 5 and r["c1_dev_file"] == "c1_dev.jsonl"
    assert r["heldout"] == {"file": "~/valedia-data/tinker_gym/sealed_c2_run5/out/heldout_run5.jsonl",
                            "sha256": "32aa960cd3696e38a3198ce713ece1dcbc6e02e6a4297b22598ed438d3a0d43a"}


PLUMBING_SHA = {"build_template_split": "e194f22370f90428", "run_detector": "52a2af735e55a20b", "make_frame": "1d31e9fa6b6c467e", "_decoration": "3e58d65a05d23964",
                "_decorate": "d99e15c9b849f6fd", "_fill": "a66254d8234d4db1", "_two": "03ea3a2481f3772c", "_line_of": "6c9b278d1fb86d83", "_note": "e3a7692ef8e1ada4",
                "_visible_block": "b64265045c518d5c", "load_template_module": "61953332cc5167b7", "executed_truth": "ec92eb8056e9266b", "executed_unclear": "4ae17669ab4a6943",
                "_style": "5479441acf69b757"}


def test_the_shared_drawing_plumbing_of_c2_tasks_is_the_one_the_sealed_set_was_drawn_by():
    """The functions the sealed held-out set is drawn by are read here, never changed: the first 16 hex digits of the SHA-256 of each one's source, as it stood when the
    run-5 data ticket began (a deliberate change to one of them updates this table)."""
    import inspect
    got = {n: hashlib.sha256(inspect.getsource(getattr(T, n)).encode()).hexdigest()[:16] for n in PLUMBING_SHA}
    assert got == PLUMBING_SHA


# ------------------------------------------------------------------------------------------------------------ check_composition on made-up splits (one broken property at a time)

_TRAIN_CODE = ("def f(x):\n    return x.shift({k})\n", "def f(x):\n    return x.diff({k})\n")
_DEV_CODE = ("def f(x):\n    return x.rolling({k}).sum()\n", "def f(x):\n    return x.rolling({k}).std()\n")
_COUSIN_CODE = ("def f(x):\n    return x.shift(-{k}).ewm(span=3).mean()\n", "def f(x):\n    return x.shift({k}).ewm(span=3).mean()\n")          # (a statistic of a series moved ahead: label_rolling's)


def _fake_builds(**over):
    """Train and dev item lists with the exact run-5 composition (made-up code, nothing executed), each property broken only where `over` says so."""
    o = {"visible_shift": 0, "unclear_extra": 0, "rescued_all": False, "lwa_low": False, "no_scope": None, "dev_reuses_train_code": False, "cousin": False, "miss": False,
         "fam_extra": None}
    o.update(over)
    n = [0]

    def pair(split, fam, rescued, scope, code):
        n[0] += 1
        k = n[0]
        a, b = f"c2-{split}5-{k}-L", f"c2-{split}5-{k}-C"
        base = {"split": split, "family": fam, "template": f"{fam}/t", "pair": k, "detector": "feature"}
        return [{**base, "id": a, "truth": "LEAK", "twin": b, "code": code[0].format(k=k + 100), "meta": {"scope": scope, "rescued": rescued}},
                {**base, "id": b, "truth": "CLEAN", "twin": a, "code": code[1].format(k=k + 100), "meta": {"scope": scope, "rescued": rescued}}]

    def unclear(split, fam, scope):
        n[0] += 1
        return {"split": split, "family": fam, "template": f"{fam}/t", "pair": None, "detector": "feature", "id": f"c2-{split}5-u{n[0]}", "truth": "UNCLEAR", "twin": None,
                "code": f"u{n[0]}", "meta": {"scope": scope, "completions": []}}

    out = {}
    for split, pairs, unc, fams in (("train", D.TRAIN_PAIRS, D.TRAIN_UNCLEAR_ITEMS, D.TRAIN_FAMILIES5), ("dev", D.DEV_PAIRS, D.DEV_UNCLEAR_ITEMS, D.DEV_FAMILIES5)):
        quota = dict(pairs)
        if split == "train" and o["visible_shift"]:
            left = o["visible_shift"]
            for f in ("full_sample_scale", "bfill", "group_aggregate", "event_knowledge"):
                take = min(left, quota[f])
                quota[f] -= take
                quota["visible_helper"] += take
                left -= take
        lwa_rescued = sum(quota[f] - (quota[f] // 2 if o["lwa_low"] else 0) for f in D.LAG_WINDOW_ANCHOR) if split == "train" else 0
        budget = round(0.65 * sum(quota.values())) - lwa_rescued                            # (the rescued pairs outside the lag / window / anchor shapes)
        items = []
        for fam in fams:
            for j in range(quota[fam]):
                resc = False
                if split == "train" and not fam.startswith("visible_"):
                    if fam in D.LAG_WINDOW_ANCHOR:
                        resc = not (o["lwa_low"] and j % 2)
                    elif budget > 0:
                        resc, budget = True, budget - 1
                    resc = resc or o["rescued_all"]
                code = _TRAIN_CODE if split == "train" else _DEV_CODE
                if split == "dev" and (o["dev_reuses_train_code"] and fam == "slice_peek"):
                    code = _TRAIN_CODE
                if o["cousin"] and split == "train" and fam == "shift_align":
                    code = _COUSIN_CODE
                items += pair(split, fam, resc, D.SCOPES[(len(items) // 2) % 4], code)
        for u, c in unc.items():
            for j in range(c + (o["unclear_extra"] if split == "train" and u == "unclear_binding" else 0)):
                items.append(unclear(split, u, D.SCOPES[j % 4]))
        out[split] = SimpleNamespace(items=items)
    if o["no_scope"]:
        for it in out["train"].items:
            if it["meta"]["scope"] == o["no_scope"]:
                it["meta"]["scope"] = "row"
    if o["miss"]:
        out["train"].items[0]["meta"]["miss"] = True
    if o["fam_extra"]:
        out["train"].items[2]["family"] = o["fam_extra"]
    return out


def test_the_composition_check_accepts_the_exact_composition_and_names_what_breaks():
    ok = D.check_composition(_fake_builds())
    assert ok["train"]["pairs"] == 2200 and ok["train"]["unclear_share"] == 0.2 and ok["train"]["rescued_share"] == 0.65 and ok["train"]["lag_window_anchor_rescued_share"] == 1.0
    cases = {"visible_shift": ({"visible_shift": 200}, "visible_* pairs"), "unclear_extra": ({"unclear_extra": 5}, "UNCLEAR is"), "rescued_all": ({"rescued_all": True}, "rescued pairs are"),
             "lwa_low": ({"lwa_low": True}, "lag / window / anchor"), "overlap": ({"dev_reuses_train_code": True}, "share templates, families, code or pivots"),
             "no_scope": ({"no_scope": "glob"}, "meta.scope does not take"), "miss": ({"miss": True}, "meta.scope / meta.miss / twin"),
             "fam_extra": ({"fam_extra": "not_a_family"}, "31 train leak families")}
    for name, (over, text) in cases.items():
        with pytest.raises(D.BuildError) as exc:
            D.check_composition(_fake_builds(**over))
        assert text in str(exc.value), (name, str(exc.value))
        assert str(exc.value).count("; ") == 0 or name in ("visible_shift",), (name, str(exc.value))              # (each case breaks the one property it is named for)


def test_a_train_pair_that_is_a_dev_hard5_pair_written_another_way_is_a_cousin():
    b = _fake_builds(cousin=True)
    assert D.cousin_families(b["train"].items, b["dev"].items) == ["shift_align"]
    assert D.cousin_families(_fake_builds()["train"].items, _fake_builds()["dev"].items) == []
    with pytest.raises(D.BuildError, match=re.escape("a pair that is a cousin of a Dev-Hard5 pair: ['shift_align']")):
        D.check_composition(b)


def test_finish_items_sets_scope_and_rescued_and_clears_miss():
    leak = {"id": "a", "family": "shift_align", "truth": "LEAK", "twin": "b", "code": "def feature(x):\n    return x.shift(-3).shift(1)\n", "meta": {"miss": True, "rescued": False}}
    clean = {"id": "b", "family": "shift_align", "truth": "CLEAN", "twin": "a", "code": "def feature(x):\n    return x.shift(-3).shift(3)\n", "meta": {}}
    unc = {"id": "u", "family": "unclear_setting", "truth": "UNCLEAR", "twin": None, "code": "def f(x):\n    return x.shift(LAG)\n", "meta": {"completions": [], "rescued": True}}
    D.finish_items([leak, clean, unc])
    assert leak["meta"] == {"scope": "row", "rescued": True} and clean["meta"] == {"scope": "row", "rescued": True}
    assert unc["meta"] == {"completions": [], "scope": "row"}


# ------------------------------------------------------------------------------------------------------------ what a model could read off the data

def _pair_items(family, pairs):
    """Items of one family: `pairs` is a list of (leak line, clean line); the code is the line in a function."""
    out = []
    for n, (lk, cl) in enumerate(pairs):
        a, b = f"{family}-{n}-L", f"{family}-{n}-C"
        for iid, tw, truth, line in ((a, b, "LEAK", lk), (b, a, "CLEAN", cl)):
            out.append({"id": iid, "twin": tw, "truth": truth, "family": family, "code": f"def f(x):\n    out = {line}\n    return out\n"})
    return out


def test_the_auc_of_a_constant_on_the_pivot_lines_is_one_for_a_giveaway_and_a_half_for_none_and_a_missing_integer_is_a_cue():
    giveaway = _pair_items("gv", [(f"x.shift({k % 4})", f"x.shift({4 + k % 4})") for k in range(40)])
    mixed = _pair_items("mx", [(f"x.shift({k % 6})", f"x.shift({(k + 3 * (k % 2)) % 6})") for k in range(40)])
    few = _pair_items("few", [(f"x.shift({k % 4})", f"x.shift({4 + k % 4})") for k in range(10)])
    one_sided = _pair_items("os", [("x", f"x.shift({4 + k % 4})") for k in range(40)])                                # (no integer on the LEAK pivot only)
    none = _pair_items("no", [(f"x.rolling({k % 5}).mean()" if k % 2 else "x", "x") for k in range(40)])
    a = D.constant_aucs(giveaway + mixed + few + one_sided + none)
    assert a["gv"]["pairs"] == 40 and a["gv"]["last"] == a["gv"]["first"] == a["gv"]["max"] == 1.0
    assert a["os"]["pairs"] == 40 and a["os"]["no_integer"] == (40, 0) and a["os"]["last"] == a["os"]["first"] == a["os"]["max"] == 1.0          # (a missing integer is below every integer)
    assert a["few"]["pairs"] == 10 and all(0.35 <= a["mx"][k] <= 0.65 for k in ("last", "first", "max")) and a["no"]["no_integer"] == (20, 40)
    zero = _pair_items("zr", [("x", "x.shift(0)")] * 40)                                                                  # (an integer 0 on the CLEAN pivot only: above a missing one)
    stock = _pair_items("fill_close_open", [(f"x.shift({k % 4})", f"x.shift({4 + k % 4})") for k in range(40)]) + _pair_items("visible_partial", [(f"x.shift({k % 4})", f"x.shift({4 + k % 4})") for k in range(40)])
    a.update(D.constant_aucs(zero + stock))
    assert a["zr"]["last"] == 1.0 and {f for f, _k, _v in D.auc_offenders(a, {"fill_close_open", "visible_partial"})} == {"fill_close_open", "visible_partial"}      # (no family is exempt)
    every = {"gv", "mx", "few", "os", "no"}
    got = D.auc_offenders(a, every)
    assert {f for f, _k, _v in got} == {"gv", "few", "os", "no"} and len(got) == 12                                    # (a family of ten pairs, one that is missing an integer, one with a lone side: all gated)
    assert D.auc_offenders(a, {"mx"}) == [] and D.auc_offenders(a, {"mx", "absent"}) == [("absent", "missing", None)]    # (a gated family with no pair at all is an offender too)
    assert D.auc([1, 2], [3, 4]) == 0.0 and D.auc([3], [3]) == 0.5 and D.auc([], [1]) is None
    assert D.pivot_integers("def f(x):\n    out = x.shift(-3).shift(12)\n", "def f(x):\n    out = x\n") == [3, 12]            # (unsigned, in reading order)
    assert D.AUC_BAND == (0.35, 0.65) and not hasattr(D, "AUC_EXEMPT") and not hasattr(D, "AUC_MIN_PAIRS")


def test_every_template_that_draws_a_lead_and_a_gap_draws_the_same_constants_for_leak_and_clean():
    rows = {}
    for tid in ("future_shift_feature/rescued", "shift_chain_cancel/rescued", "centered_window/rescued", "window_then_shift/rescued", "dataflow_shift/rescued", "index_gather/rescued"):
        tpl = next(t for t in D.new_train_templates() if t.id == tid)
        items = []
        for n, (lk, cl) in enumerate(D._draws(tpl, 300, "auc")):
            items += [{"id": f"{n}L", "twin": f"{n}C", "truth": "LEAK", "family": "t", "code": lk}, {"id": f"{n}C", "twin": f"{n}L", "truth": "CLEAN", "family": "t", "code": cl}]
        rows[tid] = D.constant_aucs(items).get("t")
        assert rows[tid] and rows[tid]["pairs"] >= 250, (tid, rows[tid])
        assert D.auc_offenders({"t": rows[tid]}, {"t"}) == [], (tid, rows[tid])


def test_the_decidable_data_a_model_reads_constants_off_is_band_limited_in_every_built_train_family(built):
    tr, dv = D.constant_aucs(built["train"]), D.constant_aucs(built["dev"])
    assert set(tr) == set(D.TRAIN_FAMILIES5) and len(tr) == 31                                                       # (every family: the stock ones, the visible_* ones and fill_close_open too)
    assert D.auc_offenders(tr, set(D.TRAIN_FAMILIES5)) == []
    assert all(0.35 <= v[k] <= 0.65 for v in tr.values() for k in ("last", "first", "max")) and all(v["pairs"] == D.TRAIN_PAIRS[f] for f, v in tr.items())
    assert abs(tr["fill_close_open"]["no_integer"][0] - tr["fill_close_open"]["no_integer"][1]) <= 10 and tr["full_sample_rank"]["no_integer"][0] - tr["full_sample_rank"]["no_integer"][1] <= 10   # (the rescued fill pivots hold no integer on either side; the stock numpy rank draws, one in nine, put one on the clean line only)
    assert set(dv) == set(D.DEV_FAMILIES5)                                                                           # (Dev is reported, not gated)
    assert D.check_properties(built["builds"])["constant_auc"]["train"] == tr


def test_the_run5_templates_of_the_families_whose_stock_constants_tell_put_each_family_in_band_by_their_weights():
    """The stock fill_close_open, full_sample_rank, reversed_pass, visible_partial and lagged_helper_net draws put an integer (or none) on the leak pivot that the clean pivot lacks; the run-5
    templates of those families carry the opposite or no such cue, and the rotation's weights put the family's draws in band (drawn here from the rotation itself, no build)."""
    def fam_aucs(fam, n=40):
        rot = D.train_templates()[fam]
        items = []
        for k in range(n * len(rot)):
            tpl = rot[k % len(rot)]
            lk, cl = tpl.make(random.Random(f"w/{fam}/{k}")).leaky, tpl.make(random.Random(f"w/{fam}/{k}")).clean
            items += [{"id": f"{k}L", "twin": f"{k}C", "truth": "LEAK", "family": fam, "code": lk}, {"id": f"{k}C", "twin": f"{k}L", "truth": "CLEAN", "family": fam, "code": cl}]
        return D.constant_aucs(items)[fam]
    stock = {f: [t for t in D._structural(f)] for f in ("fill_close_open", "full_sample_rank", "reversed_pass", "visible_partial", "lagged_helper_net")}
    for fam in stock:
        a = fam_aucs(fam)
        assert D.auc_offenders({fam: a}, {fam}) == [], (fam, a)
        rot_ids = [t.id for t in D.train_templates()[fam]]
        assert any(t.id not in {x.id for x in stock[fam]} for t in D.train_templates()[fam]) or (fam == "full_sample_rank" and rot_ids.count("full_sample_rank/pandas") == 8 * rot_ids.count("full_sample_rank/numpy"))
        only_stock = D.constant_aucs([{"id": f"{k}{c}", "twin": f"{k}{'C' if c == 'L' else 'L'}", "truth": "LEAK" if c == "L" else "CLEAN", "family": fam,
                                       "code": getattr(stock[fam][k % len(stock[fam])].make(random.Random(f"s/{fam}/{k}")), "leaky" if c == "L" else "clean")} for k in range(240) for c in "LC"])[fam]
        assert bool(D.auc_offenders({fam: only_stock}, {fam})) == (fam != "visible_partial"), (fam, only_stock)      # (the stock templates alone are out of band: that is why the family has run-5 templates)


def test_a_project_import_tells_unclear_from_decidable_only_when_its_shares_differ():
    def items(n_imp, u_imp, n_pl, u_pl):
        rows = []
        for n, (count, u, code) in enumerate(((n_imp, u_imp, "from labkit.params import X\n"), (n_pl, u_pl, "import numpy as np\n"))):
            rows += [{"id": f"{n}-{j}", "truth": "UNCLEAR" if j < u else "CLEAN", "code": code} for j in range(count)]
        return rows
    assert D.import_balance(items(10, 5, 100, 20)) == {"import": (10, 0.5), "plain": (100, 0.2)}
    assert D.balance_offenders(items(10, 5, 100, 20)) == [("import", 0.5, "plain", 0.2)]
    assert D.balance_offenders(items(100, 20, 100, 20)) == [] and D.balance_offenders(items(100, 24, 100, 20)) == []
    assert D.balance_offenders(items(100, 26, 100, 20)) != [] and D.balance_offenders(items(100, 14, 100, 20)) != []
    assert D.balance_offenders(items(0, 0, 100, 20)) == []                                                          # (Dev names no project module: nothing to balance)
    two = D.import_balance([{"id": "a", "truth": "CLEAN", "code": "import alphalab.helpers as h\n"}, {"id": "b", "truth": "UNCLEAR", "code": "y = 'from quantkit import z'\n"}])
    assert two == {"import": (1, 0.0), "plain": (1, 1.0)}                                                            # (an import line, not a word in a string)


def test_in_the_built_train_a_project_import_is_as_likely_unclear_as_no_import_and_dev_has_none(built):
    b = D.import_balance(built["train"])
    (n_i, p_i), (n_p, p_p) = b["import"], b["plain"]
    assert n_i > 500 and n_p > 2000 and abs(p_i - p_p) <= D.BALANCE_TOL and abs(p_i - 0.2) <= 0.03
    assert D.import_balance(built["dev"])["import"] == (0, None) and D.balance_offenders(built["train"]) == [] and D.balance_offenders(built["dev"]) == []
    assert 0.2 < sum(bool(D._IMPORT_LINE.search(i["code"])) for i in built["train"] if i["truth"] != "UNCLEAR") / sum(i["truth"] != "UNCLEAR" for i in built["train"]) < 0.4


_REF = {"pooled_shortcut_auc": 0.6, "unclear_dev_auc": 0.6, "unclear_offenders": {"train": 0, "dev": 0},
        "length_auc": {"train": {"lines": 0.5, "defs": 0.5}, "dev": {"lines": 0.5, "defs": 0.5}}}


def test_check_properties_names_what_a_cousin_a_constant_a_balance_dead_code_a_no_op_a_pooled_auc_or_a_token_breaks(monkeypatch):
    empty = {"train": SimpleNamespace(items=[]), "dev": SimpleNamespace(items=[])}
    rep_ok = {"a/b": {"similarity": 0.2, "nearest": "qcut_bucket", "constructs": []}}
    cal_ok = {"negative_max": 0.6, "control_min": 1.0, "stock_cousins": {}}
    # the empty builds hold every train family's absence as an AUC offender: the gate is over EVERY train family, so give the fake splits no gated family here
    monkeypatch.setattr(D, "TRAIN_FAMILIES5", ())
    ctl_ok = {"c1": {"family": "qcut_bucket", "flagged": ["qcut_bucket"]}}
    monkeypatch.setattr(D, "_COUSIN_CACHE", {"report": rep_ok, "controls": {}, "calibration": cal_ok, "construct_controls": ctl_ok, "construct_negatives": {"n1": []}})
    assert D.check_properties(empty, reference=_REF)["dev_hard5_neighbour"] == rep_ok and D.check_properties(empty, reference=_REF)["cousin_tau"] == D.COUSIN_TAU
    for bad, text in (({"a/b": {"similarity": 0.1, "nearest": None, "constructs": ["qcut_bucket"]}}, "cousins of a Dev-Hard5 template"),
                      ({"a/b": {"similarity": 0.9, "nearest": "label_rolling", "constructs": []}}, "cousins of a Dev-Hard5 template")):
        monkeypatch.setitem(D._COUSIN_CACHE, "report", bad)
        with pytest.raises(D.BuildError, match=text):
            D.check_properties(empty, reference=_REF)
    monkeypatch.setitem(D._COUSIN_CACHE, "report", rep_ok)
    monkeypatch.setitem(D._COUSIN_CACHE, "construct_controls", {"c1": {"family": "qcut_bucket", "flagged": []}})
    with pytest.raises(D.BuildError, match="construct controls the cousin test does not flag"):
        D.check_properties(empty, reference=_REF)
    monkeypatch.setitem(D._COUSIN_CACHE, "construct_controls", ctl_ok)
    monkeypatch.setitem(D._COUSIN_CACHE, "construct_negatives", {"n1": ["qcut_bucket"]})
    with pytest.raises(D.BuildError, match="construct negatives the cousin test flags"):
        D.check_properties(empty, reference=_REF)
    monkeypatch.setitem(D._COUSIN_CACHE, "construct_negatives", {"n1": []})
    for cal in ({"negative_max": 0.95, "control_min": 1.0, "stock_cousins": {}}, {"negative_max": 0.6, "control_min": 0.8, "stock_cousins": {}}):       # (the threshold is not between them)
        monkeypatch.setitem(D._COUSIN_CACHE, "calibration", cal)
        with pytest.raises(D.BuildError, match="COUSIN_TAU"):
            D.check_properties(empty, reference=_REF)
    monkeypatch.setitem(D._COUSIN_CACHE, "calibration", cal_ok)
    # R2 gates every family: a family the config lists but the data never draws is an offender, and so is a stock family with a constant
    monkeypatch.setattr(D, "TRAIN_FAMILIES5", ("shift_align",))
    with pytest.raises(D.BuildError, match="a constant on the pivot lines tells the truth"):
        D.check_properties(empty, reference=_REF)
    leaky = {"train": SimpleNamespace(items=_pair_items("shift_align", [(f"x.shift({k % 4})", f"x.shift({4 + k % 4})") for k in range(40)])), "dev": SimpleNamespace(items=[])}
    with pytest.raises(D.BuildError, match=r"a constant on the pivot lines tells the truth.*shift_align"):
        D.check_properties(leaky, reference=_REF)
    monkeypatch.setattr(D, "TRAIN_FAMILIES5", ())
    skew = [{"id": f"i{j}", "truth": "UNCLEAR" if j < 5 else "CLEAN", "code": "from labkit.params import X\n"} for j in range(10)] + [{"id": f"p{j}", "truth": "CLEAN", "code": "x = 1\n"} for j in range(100)]
    with pytest.raises(D.BuildError, match="differs between the items that import a project module"):
        D.check_properties({"train": SimpleNamespace(items=skew), "dev": SimpleNamespace(items=[])}, reference=_REF)
    def split(**kw):
        return {"train": SimpleNamespace(items=kw.get("train", [])), "dev": SimpleNamespace(items=kw.get("dev", []))}
    r5 = "import numpy as np\nimport pandas as pd\n\n\ndef feature(df):\n    x = df['close']\n    out = x.shift(2)\n    return out.to_frame('out')\n"
    ok = [{"id": "r", "template": "centered_window/rescued", "truth": "UNCLEAR", "code": r5}]
    assert D.check_properties(split(train=ok), reference=_REF)["honesty"]["train"] == {"dead_code": 0, "no_op": 0, "run5_items": 1, "project_decoration_items": 0}
    dead = [dict(ok[0], code=r5.replace("    return", "    fwd = x.shift(-1)\n    return"))]
    with pytest.raises(D.BuildError, match=r"train: dead code in the items of the run-5 templates \(R3a.*fwd = x.shift\(-1\)"):
        D.check_properties(split(train=dead), reference=_REF)
    with pytest.raises(D.BuildError, match=r"dev: dead code in the items of the run-5 templates"):
        D.check_properties(split(dev=dead), reference=_REF)
    noop = [dict(ok[0], code=r5.replace("x.shift(2)", "x.shift(2) * 1"))]
    with pytest.raises(D.BuildError, match=r"train: no-op spellings in the items of the run-5 templates \(R3b.*x.shift\(2\) \* 1"):
        D.check_properties(split(train=noop), reference=_REF)
    rng = random.Random(0)
    fams = [{"id": f"{f}{j}", "family": f, "truth": "LEAK" if j % 2 else "CLEAN", "code": "x.shift(-1) leakword\n" if j % 2 else "x.shift(1)\n" + "y = 1\n" * rng.randint(0, 2)}
            for f in ("a", "b", "c") for j in range(30)]
    assert D.pooled_shortcut_auc(fams) > 0.9
    with pytest.raises(D.BuildError, match=r"pooled leave-one-family-out token / length AUC \(comments stripped\) is .* above run 4's 0.6 \(R3c\)"):
        D.check_properties(split(train=fams), reference=_REF)
    assert D.check_properties(split(train=fams), reference=dict(_REF, pooled_shortcut_auc=1.0))["pooled_shortcut_auc"]["data4_train_comments_stripped"] == 1.0
    voc = {"run5": frozenset({"runtime"}), "kind": frozenset(), "template": frozenset()}
    monkeypatch.setattr(D, "_VOCAB_CACHE", {"train": voc, "dev": voc})
    word = [{"id": f"w{j}", "family": "f", "template": "centered_window/rescued", "truth": "UNCLEAR" if j < 15 else "CLEAN", "code": "runtime = 1\n" if j < 40 else "x = 1\n"}
            for j in range(80)]
    with pytest.raises(D.BuildError, match=r"train: tokens of run-5 code held by 30\+ items with P\(UNCLEAR\) above 0.35 \(R4.*'runtime', 40, 0.375"):
        D.check_properties(split(train=word), reference=_REF)
    with pytest.raises(D.BuildError, match=r"dev: tokens of run-5 code held by 30\+ items"):
        D.check_properties(split(dev=word), reference=_REF)
    stock = [dict(i, template=D._structural("centered_window")[0].id, family="fg"[j % 2], truth=i["truth"] if i["truth"] == "UNCLEAR" else "LC"[(j // 2) % 2].replace("L", "LEAK").replace("C", "CLEAN"))
             for j, i in enumerate(word)]                                                                               # (the same token from stock code: reported, not gated)
    got = D.check_properties(split(train=stock), reference=dict(_REF, pooled_shortcut_auc=1.0))["unclear_tokens"]["train"]["over_cap"]
    assert [r[:5] for r in got] == [["runtime", 40, 0.375, "stock", "c2_tasks decoration"]]
    carry = [{"id": f"c{j}", "family": "f", "truth": "UNCLEAR" if j % 5 == 0 else "CLEAN", "code": "hidden = 1\n" if j % 5 == 0 else "x = 1\n"} for j in range(100)]
    with pytest.raises(D.BuildError, match=r"a bag-of-words model fitted on Train tells Dev's UNCLEAR with AUC 1.0, above run 4's 0.6 \(R4\)"):
        D.check_properties(split(train=carry, dev=[dict(i, id="d" + i["id"]) for i in carry]), reference=_REF)
    two = [dict(i, family="fg"[j % 2], truth=i["truth"] if i["truth"] == "UNCLEAR" else ("LEAK" if j % 4 < 2 else "CLEAN")) for j, i in enumerate(carry)]   # (two families, both labels: R3c is defined)
    assert D.check_properties(split(train=two, dev=[dict(i, id="d" + i["id"]) for i in two]), reference=dict(_REF, unclear_dev_auc=1.0, pooled_shortcut_auc=1.0))["unclear_dev_auc"] \
        == {"data5": 1.0, "data4": 1.0}
    longer = [{"id": f"g{j}", "family": "fg"[j % 2], "truth": "UNCLEAR" if j < 20 else ("LEAK" if j % 4 < 2 else "CLEAN"),
               "code": "def g(s):\n    return s\n\n\ndef feature(df):\n    y = g(df)\n    return y\n" if j < 20 else "def feature(df):\n    return df\n"} for j in range(100)]
    with pytest.raises(D.BuildError, match=r"train: the length of the code tells UNCLEAR from decidable \(F1; measure, AUC, bound\): \[\('lines', 1.0, 0.6\), \('defs', 1.0, 0.6\)\]"):
        D.check_properties(split(train=longer), reference=dict(_REF, pooled_shortcut_auc=1.0))
    assert D.check_properties(split(train=longer), reference=dict(_REF, pooled_shortcut_auc=1.0, length_auc={"train": {"lines": 0.96, "defs": 0.96}}))["length_auc"]["data5"]["train"] \
        == {"lines": 1.0, "defs": 1.0}
    got = D.check_properties(split(dev=longer), reference=_REF)["length_auc"]                                       # (stock Dev code that is long: reported, not gated)
    assert got["data5"]["dev"] == got["dev_stock_only"] == {"lines": 1.0, "defs": 1.0} and got["dev_known_limitation"] == D.DEV_LENGTH_NOTE
    raised = [dict(i, template="centered_window/rescued") if i["truth"] == "UNCLEAR" else i for i in longer] + \
             [dict(i, id="s" + i["id"], code="def feature(df):\n    return df\n") for i in longer if i["truth"] == "UNCLEAR"]
    with pytest.raises(D.BuildError, match=r"dev: the run-5 items raise the length AUC above the stock-only split's \(F1; measure, AUC, stock-only AUC, bound\): \[\('lines', 0.75, 0.5, 0.52\)"):
        D.check_properties(split(dev=raised), reference=_REF)
    whole = [{"id": "m", "template": "centered_window/rescued", "truth": "CLEAN", "code": r5.replace("x.shift(2)", "x.shift(2) / x.std()")}]
    with pytest.raises(D.BuildError, match=r"CLEAN items of run-5 templates with a whole-series statistic outside a bounded window \(M2; id, template, statistic\): \[\('m', 'centered_window/rescued', 'x.std\(\)'\)\]"):
        D.check_properties(split(train=whole), reference=_REF)
    assert D.check_properties(split(train=ok), reference=_REF)["whole_series_stats_in_clean"] == 0
    def m1(k):
        return f"def feature(df):\n    x = df['close']\n    lead = 3\n    out = x.shift(-lead).shift({k})\n    return out\n"
    eq = [it for j in range(40) for it in ({"id": f"l{j}", "twin": f"c{j}", "family": "fg"[j % 2], "truth": "LEAK", "code": m1(2)},
                                           {"id": f"c{j}", "twin": f"l{j}", "family": "fg"[j % 2], "truth": "CLEAN", "code": m1(3)})]
    with pytest.raises(D.BuildError, match=r"train: an integer of the pivot line seen again elsewhere tells CLEAN \(M1, live reading; family, accuracy, bound\): \[\('f', 1.0, 0.65\), \('g', 1.0, 0.65\)\]"):
        D.check_properties(split(train=eq), reference=dict(_REF, pooled_shortcut_auc=1.0))
    with pytest.raises(D.BuildError, match=r"\(M1, all reading; family, accuracy, bound\): \[\('f', 1.0, 0.65\)"):
        D.check_properties(split(train=eq), reference=dict(_REF, pooled_shortcut_auc=1.0, equal_constant={"live": {"f": 0.96, "g": 0.96}}))
    run4 = {"live": {"f": 0.96, "g": 0.96}, "all": {"f": 0.96, "g": 0.96}}
    got = D.check_properties(split(train=eq), reference=dict(_REF, pooled_shortcut_auc=1.0, equal_constant=run4))["equal_constant"]
    assert got["data5"] == {"live": {"f": 1.0, "g": 1.0}, "all": {"f": 1.0, "g": 1.0}} and got["data4"] == run4
    edge = [{"id": f"{t}{j}", "twin": f"{'LC'[t == 'L']}{j}", "family": "e", "truth": {"L": "LEAK", "C": "CLEAN"}[t], "code": f"y = {j}\n",
             "meta": {"offsets": {"need": 0, "leak": (5, 4), "clean": (4, 4)}}} for j in range(20) for t in "LC"]
    with pytest.raises(D.BuildError, match=r"train: the boundary twin is over-taught \(R8; rule, family, value, bound\): \[\('boundary', 'e', 1.0, 0.45\), \('role_equal', 'e', 1.0, 0.75\)\]"):
        D.check_properties(split(train=edge), reference=dict(_REF, pooled_shortcut_auc=1.0))
    sur = [{"id": f"{t}{j}", "twin": f"{'LC'[t == 'L']}{j}", "family": "s", "truth": {"L": "LEAK", "C": "CLEAN"}[t], "code": f"y = {j}\n",
            "meta": {"offsets": {"need": 0, "leak": (5, 4), "clean": (4, 5)}}} for j in range(20) for t in "LC"]
    with pytest.raises(D.BuildError, match=r"train: too few CLEAN twins past the boundary are 2\+ bars past it \(R9.3; rule, family, share, bound\): \[\('surplus', 's', 0.0, 0.3\)\]"):
        D.check_properties(split(train=sur), reference=dict(_REF, pooled_shortcut_auc=1.0))
    bf = "def feature(df):\n    x = df['x'].bfill(limit=1).shift(-3).shift(5)\n    return x.to_frame('feat')\n"
    wrong = [{"id": "w", "family": "bfill", "template": "bfill/rescued_limit", "truth": "CLEAN", "detector": "feature", "code": bf,
              "meta": {"offsets": {"need": 1, "leak": (5, 4), "clean": (3, 4)}}}]
    with pytest.raises(D.BuildError, match=r"items whose recorded offsets are not the ones their code is written with \(R9.2; id, template, recorded, written\): "
                                           r"\[\('w', 'bfill/rescued_limit', \(1, 3, 4\), \(1, 3, 5\)\)\]"):
        D.check_properties(split(train=wrong), reference=_REF)
    tm = [dict(i, template="centered_window/rescued") for i in eq]
    with pytest.raises(D.BuildError, match=r"inside a run-5 template, an integer of the pivot line seen again elsewhere tells the truth or its inverse \(per-template M1; "
                                           r"template, reading, two-sided accuracy, bound\): \[\('centered_window/rescued', 'live', 1.0, 0.75\)"):
        D.check_properties(split(train=tm), reference=dict(_REF, pooled_shortcut_auc=1.0))
    same = [{"id": "p", "template": "shift_align/rescued_series", "detector": "strat", "truth": "CLEAN", "meta": {}, "code": _pnl("    pos = pos / ret.rolling(5).std()\n")}]
    with pytest.raises(D.BuildError, match=r"CLEAN items of run-5 P&L templates that fail the P&L checks \(R9.1, R10.2; id, template, latest bar read, execution failure\): "
                                           r"\[\('p', 'shift_align/rescued_series', 0, 'frame 0: the size up to bar"):
        D.check_properties(split(train=same), reference=_REF)
    flat = [{"id": "c", "template": "centered_window/rescued", "truth": "CLEAN", "detector": "feature", "meta": {}, "code": r5.replace("x.shift(2)", "x - x")}]
    with pytest.raises(D.BuildError, match=r"items of run-5 templates whose executed output is constant across rows \(F2\): \[\('c', 'centered_window/rescued'\)\]"):
        D.check_properties(split(train=flat), reference=_REF)

def test_the_project_decoy_rate_puts_a_project_module_into_about_a_third_of_the_decidable_draws():
    wrapped = D._with_project_decoy(D._structural("shift_align")[0])                                                 # (the sealed template, unwrapped)
    hits = sum(bool(D._IMPORT_LINE.search(wrapped.make(random.Random(f"decoy/{n}")).leaky)) for n in range(600))
    assert 0.25 < hits / 600 < 0.45 and D.PROJECT_DECOY_P == pytest.approx(0.364)


def test_every_sibling_helper_of_omitted_helper_source_is_also_written_into_decidable_draws():
    wrapped = D._with_project_decoy(D._structural("shift_align")[0])
    seen = Counter()
    for n in range(1500):
        lk = wrapped.make(random.Random(f"sib/{n}")).leaky
        seen.update(sib for sib in D._SIBLINGS if re.search(rf"def {sib}\(", lk))
    assert set(seen) == set(D._SIBLINGS) and min(seen.values()) >= 5 and max(seen.values()) / min(seen.values()) < 4, seen


def test_a_rank_rewrite_is_structural_and_is_not_counted_as_rescued():
    ids = [t.id for t in D.train_templates()["full_sample_rank"]]
    assert "full_sample_rank/numpy_one" not in ids and ids.count("full_sample_rank/pandas") == 8 * ids.count("full_sample_rank/numpy")
    assert not D._SUSPICIOUS.search("out = x.rank(pct=True) - 0.5") and D.RESCUE_SHARE["full_sample_rank"] == 0.0


def test_the_built_train_rescued_share_is_between_62_and_68_percent_and_every_flag_is_measured(built):
    byid = {i["id"]: i for i in built["train"]}
    rank = [i for i in built["train"] if i["family"] == "full_sample_rank" and i["truth"] == "LEAK"]
    assert len(rank) == D.TRAIN_PAIRS["full_sample_rank"] and not any(i["meta"]["rescued"] for i in rank)
    pairs = [i for i in built["train"] if i["truth"] == "LEAK"]
    share = sum(i["meta"]["rescued"] for i in pairs) / len(pairs)
    assert 0.62 <= share <= 0.68 and built["stats"]["train"]["rescued_share"] == pytest.approx(share, abs=5e-5)
    readme = " ".join((GYM / "README.md").read_text(encoding="utf-8").split())
    shapes = (r"(\d+(?:\.\d+)?)% of the (?:train )?pairs (?:are|is) \*?rescued", r"rescued pairs are [^()%]*?(?:\d+-\d+% [^()%]*)?\((\d+(?:\.\d+)?)%",
              r"(\d+(?:\.\d+)?)%\W{0,3}(?:of them )?rescued", r"rescued share[^.;]{0,20}?(\d+(?:\.\d+)?)%")             # (every phrasing of the rescued share)
    figures = [m.group(1) for pat in shapes for m in re.finditer(pat, readme)]
    assert len(figures) >= 2 and set(figures) == {f"{100 * built['stats']['train']['rescued_share']:.2f}"}, figures   # (L7, L1: every rescued-share figure is the build's)
    for it in pairs[:400]:
        assert D.is_rescued(it["code"], byid[it["twin"]]["code"]) == it["meta"]["rescued"]
    for tid in ("zero_phase_filter/rescued", "shift_chain_cancel/rescued", "dataflow_shift/rescued", "future_shift_feature/rescued", "centered_window/rescued"):
        t = next(t for t in D.new_train_templates() if t.id == tid)
        got = [D.is_rescued(lk, cl) for lk, cl in D._draws(t, 40, "acct")]
        assert sum(got) >= 0.9 * len(got), (tid, sum(got))


def test_the_zero_phase_filter_rescues_stay_inside_its_own_spec_forward_backward_against_causal_filtering():
    tpl = next(t for t in D.new_train_templates() if t.id == "zero_phase_filter/rescued")
    for lk, cl in D._draws(tpl, 60, "zpf"):
        assert "filtfilt" in D._logic_text(lk) and "lfilter" in D._logic_text(cl) and "filtfilt" not in D._logic_text(cl)
        assert not re.search(r"\[[^\]]*:[^\]]*\]", D._logic_text(lk).replace("[::-1]", "")) and not re.search(r"iloc\[\s*:|\[:\s*\w+\s*\]", D._logic_text(cl))   # (no prefix slice: that is another family's mechanism)


# ------------------------------------------------------------------------------------------------------------ the mutants (one per property, named killers)

D0 = D


def _mutant(old, new):
    path = GYM / "c2_run5_data.py"
    src = path.read_text(encoding="utf-8")
    assert src.count(old) == 1, old
    mod = types.ModuleType(f"_mut_r5d_{abs(hash(old))}")
    mod.__file__ = str(path)
    sys.modules[mod.__name__] = mod
    exec(compile(src.replace(old, new, 1), str(path), "exec"), mod.__dict__)
    return mod


def _kill(mod, killers, tmp_path):
    me = sys.modules[__name__]
    old = me.D
    me.D = mod
    mp = pytest.MonkeyPatch()
    try:
        for k in killers:
            fn = getattr(me, k[0])
            argc = fn.__code__.co_varnames[:fn.__code__.co_argcount]
            kw = {}
            if "tmp_path" in argc:
                sub = tmp_path / f"k{abs(hash(k[0])) % 10 ** 8}"
                sub.mkdir(exist_ok=True)
                kw["tmp_path"] = sub
            if "monkeypatch" in argc:
                kw["monkeypatch"] = mp
            try:
                fn(**kw)
            except BaseException as exc:                                # noqa: BLE001 - a failing test, or the mutant breaking the call, is a kill
                if isinstance(exc, KeyboardInterrupt):
                    raise
                return k[0]
        return None
    finally:
        mp.undo()
        me.D = old
        D0.register_project_modules()                                   # (the stand-in project modules of the real module, not of the last mutant)


K_MEASURE = [("test_ast_sites_counts_the_places_two_snippets_differ",), ("test_a_rescued_pair_differs_in_one_place_and_its_clean_twin_holds_a_suspicious_primitive",)]
K_CHECK = [("test_the_composition_check_accepts_the_exact_composition_and_names_what_breaks",)]
K_COUSIN = [("test_a_train_pair_that_is_a_dev_hard5_pair_written_another_way_is_a_cousin",)]
K_SCOPE = [("test_scope_is_by_family_and_by_code_for_the_readers",)]
K_FINISH = [("test_finish_items_sets_scope_and_rescued_and_clears_miss",)]
K_STUBS = [("test_the_stand_in_project_modules_give_the_completion_value_and_a_decoy_read_a_neutral_one",)]
K_FILES = [("test_the_build_writes_five_files_whose_manifest_shas_match_and_refuses_to_overwrite",)]
K_PIVOT = [("test_every_way_of_moving_a_series_in_time_is_one_operation_and_a_wrapper_is_none",), ("test_a_move_keeps_its_direction_in_the_reading_that_asks_for_it_and_a_helpers_arguments_are_its_own",),
           ("test_a_pair_whose_pivot_is_a_bare_constant_is_compared_by_its_whole_body_and_a_pivot_is_what_differs",)]
K_CTRL = [("test_the_positive_controls_all_see_the_dev_hard5_draws_they_respell",)]
K_CAL = [("test_the_cousin_threshold_stands_between_the_controls_and_the_stock_templates_that_show_no_dev_hard5_mechanism",)]
K_MECH = [("test_each_dev_hard5_construct_is_seen_in_every_way_it_is_written_and_a_causal_use_is_not",)]
K_CONS = [("test_the_construct_detectors_flag_every_positive_control_and_none_of_the_negatives",)]
K_OWN = [("test_the_removed_templates_are_out_of_the_rotation_and_every_rescue_comes_from_its_own_familys_spec",)]
K_PROPS = [("test_check_properties_names_what_a_cousin_a_constant_a_balance_dead_code_a_no_op_a_pooled_auc_or_a_token_breaks",)]
K_DEAD = [("test_dead_code_is_every_binding_whose_value_never_reaches_the_output",)]
K_R3A = [("test_r3a_passes_over_the_decorations_counts_the_project_ones_and_catches_dead_template_code",)]
K_NOOP = [("test_a_no_op_is_an_identity_operation_and_a_real_operation_is_not",)]
K_NOOP6 = [("test_a_slice_to_the_full_length_and_two_shifts_that_cancel_are_no_ops",)]
K_EQ = [("test_the_equal_constant_rule_reads_a_pivot_integer_seen_again_and_the_bound_is_run_4s_value_plus_slack",)]
K_R8 = [("test_the_boundary_twin_is_read_from_the_drawn_offsets_and_each_r8_rule_is_measured",)]
K_PNL = [("test_no_pnl_position_size_reads_the_bar_it_earns_and_a_flat_stretch_gives_nan_not_inf",)]
K_ORDER = [("test_the_order_aware_offsets_predict_the_executed_truth_of_every_run5_template_that_records_them",)]
K_OFFS = [("test_the_recorded_offsets_of_every_run5_template_are_the_ones_its_code_is_written_with",)]
K_TPLM1 = [("test_the_per_template_m1_guard_reads_each_run5_template_alone_and_flags_the_removed_series_control",)]
K_SURPLUS = [("test_a_clean_twin_past_the_boundary_is_one_to_three_bars_past_it_and_the_surplus_gate_reads_the_share",)]
K_WHOLE = [("test_a_whole_series_statistic_in_a_clean_item_is_caught_unless_it_is_taken_in_a_bounded_window",)]
K_R3C = [("test_comments_are_stripped_before_the_pooled_auc_and_it_is_the_seals_shortcut_auc",)]
K_R4TOK = [("test_a_token_tells_unclear_when_most_items_holding_it_are_unclear_whatever_word_it_is",)]
K_LEN = [("test_the_length_aucs_read_lines_and_top_level_defs_and_the_bound_is_run_4s_value_plus_slack",)]
K_FLAT = [("test_a_run5_item_whose_executed_output_is_constant_is_caught_and_a_varying_one_is_not",)]
K_STOCKDECOY = [("test_a_stock_decoy_line_is_told_from_the_code_of_its_template_or_kind",)]
K_R4ORIG = [("test_a_token_over_the_cap_is_gated_only_when_run5_code_writes_it_and_the_stock_split_does_not_hold_it_over_the_cap",)]
K_AUC = [("test_the_auc_of_a_constant_on_the_pivot_lines_is_one_for_a_giveaway_and_a_half_for_none_and_a_missing_integer_is_a_cue",)]
K_LEAD = [("test_every_template_that_draws_a_lead_and_a_gap_draws_the_same_constants_for_leak_and_clean",)]
K_BAL = [("test_a_project_import_tells_unclear_from_decidable_only_when_its_shares_differ",)]
K_DECOY = [("test_the_project_decoy_rate_puts_a_project_module_into_about_a_third_of_the_decidable_draws",)]
K_SIB = [("test_every_sibling_helper_of_omitted_helper_source_is_also_written_into_decidable_draws",)]
K_RANK = [("test_a_rank_rewrite_is_structural_and_is_not_counted_as_rescued",)]
K_SPREAD = [("test_a_rescue_share_spreads_the_rescued_templates_evenly_into_the_rotation",)]

MUT = {
    "M1_scope_by_family": ('    if fam in _FAMILY_SCOPE:\n        return _FAMILY_SCOPE[fam]', '    if False:\n        return _FAMILY_SCOPE[fam]', K_SCOPE),
    "M2_rescued_needs_one_place": ("    return pair_sites(leak_code, clean_code) == 1 and", "    return pair_sites(leak_code, clean_code) >= 1 and", K_MEASURE),
    "M3_rescued_needs_a_suspicious_primitive": ("pair_sites(leak_code, clean_code) == 1 and bool(clean_ops) and", "pair_sites(leak_code, clean_code) == 1 and True and", K_MEASURE),
    "M3b_rescued_needs_the_op_in_both_twins": ("and clean_ops <= suspicious_ops(leak_code)", "and True", K_MEASURE),
    "M3c_rescued_reads_live_code_only": ("    text = live_text(code)\n", "    text = code\n", K_MEASURE),
    "M5_ast_type_mismatch_is_a_place": ("    if type(a) is not type(b):\n        return 1\n    if isinstance(a, ast.AST):\n        return sum(",
                                        "    if type(a) is not type(b):\n        return 0\n    if isinstance(a, ast.AST):\n        return sum(", K_MEASURE),
    "M6_visible_cap": ('need(t["visible_share"] <= VISIBLE_CAP', 'need(True or t["visible_share"] <= VISIBLE_CAP', K_CHECK),
    "M7_unclear_exact_share": ('need(abs(s["unclear_share"] - 0.2) < 5e-7', "need(True", K_CHECK),
    "M8_rescued_share": ('need(abs(t["rescued_share"] - TRAIN_RESCUED_SHARE) <= 0.03', "need(True", K_CHECK),
    "M9_lag_window_anchor_lean": ('need(t["lag_window_anchor_rescued_share"] >= 0.85', "need(True", K_CHECK),
    "M10_overlap_between_splits": ("need(not any(ov.values())", "need(True", K_CHECK),
    "M13_every_scope": ('need(set(s["scope"]) == set(SCOPES)', "need(True", K_CHECK),
    "M15_scope_miss_twin": ('or m.get("miss") is True or', "or False or", K_CHECK),
    "M16_refuse_overwrite": ("if any((out / n).exists() for n in names) and not force:", "if False:", K_FILES),
    "M17_manifest_sha": ('"sha256": _sha_text(t)}', '"sha256": "0" * 64}', K_FILES),
    "M18_sibling_attribute_kept": ("            if k not in cls.__dict__:\n                setattr(cls, k, v)", "            setattr(cls, k, v)", K_STUBS),
    "M19_decoy_read_neutral": ('lambda key: int(_snippet_ns().get("_RUNTIME", {"env": {key: 0}})["env"][key])', 'lambda key: int(_snippet_ns()["_RUNTIME"]["env"][key])', K_STUBS),
    "M20_frame_lookup": ('if frame.f_globals.get("__name__") == "c2_snippet":', 'if frame.f_globals.get("__name__") == "nothing":', K_STUBS),
    "M21_finish_clears_miss": ('        meta.pop("miss", None)\n', "", K_FINISH),
    "M22_finish_measures_rescued": ('meta["rescued"] = is_rescued(leak["code"], clean["code"])', 'meta["rescued"] = False', K_FINISH),
    "M23_rescue_share_interleave": ("due_r = ((k + 1) * n_r) // total - (k * n_r) // total", "due_r = 0", K_SPREAD),
    # the repair of the verifier's six findings: one mutant per property, each killed by the test named
    "M11_cousin_families_check_off": ("        if nearest(lk, cl, ref)[0] >= COUSIN_TAU or constructs_of(lk, cl):", "        if False:", K_COUSIN),
    "M12_cousins_are_refused": ("need(not cousins", "need(True", [("test_a_train_pair_that_is_a_dev_hard5_pair_written_another_way_is_a_cousin",)]),
    "M14_train_families": ('need(set(t["pairs_by_family"]) == set(TRAIN_FAMILIES5) and', 'need(True and', K_CHECK),
    # the repair of the verifier's six findings (round 1): one mutant per property, each killed by the test named
    "M26_cousin_gate_off": ('    bad = cousins_of(num["report"])\n    if bad:', '    bad = cousins_of(num["report"])\n    if False:', K_PROPS),
    "M27_auc_gate_over_no_family": ("    off = auc_offenders(a_tr, set(TRAIN_FAMILIES5))", "    off = auc_offenders(a_tr, set())", K_PROPS),
    "M28_auc_band_open": ("not lo <= v[k] <= hi]", "not lo <= v[k] <= 2.0]", K_AUC),
    "M34_auc_exempts_stock_families": ("if f in gated for k in _PICK", 'if f in gated and f not in ("fill_close_open", "visible_partial") for k in _PICK', K_AUC),
    "M35_auc_missing_family_is_fine": ('out = [(f, "missing", None) for f in sorted(gated - set(aucs))]', "out = []", K_AUC),
    "M36_a_missing_integer_is_no_cue": ("NO_INTEGER = -1 ", "NO_INTEGER = 0 ", K_AUC),
    "M37_auc_over_decidable_pairs_with_an_integer_only": ('d["LEAK"].append(pivot_integers(it["code"], by[it["twin"]]["code"]))', 'd["LEAK"].append(pivot_integers(it["code"], by[it["twin"]]["code"]) or [3])', K_AUC),
    # round 2: the normaliser drops one spelling of a time move: a positive control must see the respelling (K_CTRL: the controls alone)
    "N1_fillna_is_not_identity": ('_IDENT_METHODS = frozenset(("fillna", "ffill",', '_IDENT_METHODS = frozenset(("ffill",', K_CTRL),
    "N2_pct_change_is_not_the_ret_column": ('            return series if series == _LEAF_V else ("DF", series)', '            return ("DF", series)', K_CTRL),
    "N3_rolling_apply_first_is_not_a_shift": ("if isinstance(b, ast.Subscript) and isinstance(b.slice, (ast.Constant, ast.UnaryOp)):", "if False:", K_CTRL),
    "N4_pad_is_not_a_shift": ('"vstack", "pad", "r_"))', '"vstack", "r_"))', K_CTRL),
    "N4b_np_r_is_not_a_shift": ('n.value.attr == "r_" or', 'n.value.attr == "zz" or', K_CTRL),
    "N5_concatenate_is_not_a_shift": ('frozenset(("concatenate", "append",', 'frozenset(("append",', K_CTRL),
    "N6_np_roll_is_not_a_shift": ('"tshift", "roll"))', '"tshift"))', K_CTRL),
    "N7_helpers_are_not_inlined": ("if isinstance(f, ast.Name) and name in self.fenv and self.depth < 4:", "if isinstance(f, ast.Name) and name in self.fenv and self.depth < 0:", K_CTRL),
    "N8_a_slice_offset_is_not_a_shift": ('            if not self.fwd:\n                return ("SH", base)\n            if sl.upper is None and sl.lower is not None:', '            if not self.fwd:\n                return base\n            if sl.upper is None and sl.lower is not None:', K_CTRL),
    "N9_ffill_astype_are_not_identity": ('"ffill", "astype", "to_numpy"', '"to_numpy"', K_CTRL),
    "N10_helper_arguments_are_not_bound": ("                e2[p] = self.expr(a, env)", "                e2[p] = _LEAF_V", K_PIVOT),
    "N11_the_pivot_is_not_the_whole_body_when_constant": ("    return out or [t for t in (a.final_ret, b.final_ret) if comparable(t)]", "    return out", K_PIVOT),
    "N12_everything_is_comparable": ("    return (bool(ops) and (len(ops) + len(moves) >= 2 or", "    return True or (bool(ops) and (len(ops) + len(moves) >= 2 or", K_PIVOT),
    "N13_direction_is_dropped": ('return ("SH" if neg is None else "SHF" if neg else "SHB", series)', 'return ("SH", series)', K_PIVOT),
    "N14_threshold_above_the_controls": ("COUSIN_TAU = 0.875", "COUSIN_TAU = 1.01", K_CAL),
    "N15_threshold_at_the_negatives": ("COUSIN_TAU = 0.875", "COUSIN_TAU = 0.5", K_CAL),
    # the construct detectors, each blinded in turn: a positive control must catch it
    "C1_label_rolling_blind": ("        if _stat_of_moved_code(code):\n            found.add(\"label_rolling\")", "        if False:\n            found.add(\"label_rolling\")", K_CONS),
    "C2_qcut_bucket_blind": ("        if _rank_construct(tree):\n            found.add(\"qcut_bucket\")", "        if False:\n            found.add(\"qcut_bucket\")", K_CONS),
    "C3_visible_callable_blind": ("        if _visible_callable(tree):\n            found.add(\"visible_callable\")", "        if False:\n            found.add(\"visible_callable\")", K_CONS),
    "C4_resample_blind": ("    if any(_resample_signature(t) for t in ok):", "    if False:", K_CONS),
    "C5_self_join_blind": ("    if any(sj) and (len(sj) == 1 or sj[0] != sj[1]):", "    if False:", K_CONS),
    "C6_agg_is_not_an_aggregate": ('"nanstd", "nanvar", "nansum", "nanmax", "nanmin", "agg", "aggregate"))', '"nanstd", "nanvar", "nansum", "nanmax", "nanmin"))', K_CONS),
    "C7_sliding_window_view_unseen": ('        if name == "sliding_window_view":\n            return ("WIN", args[0] if args else series)', '        if False:\n            return ("WIN", series)', K_CONS),
    "C8_grouper_is_not_a_resample": ('if nm in ("resample", "Grouper"):', 'if nm in ("resample",):', K_CONS),
    "C9_group_floor_shift_unseen": ('if any(isinstance(t, ast.Call) and _call_name(t) == "groupby" and any(_floor_bucket(a) for a in t.args) for t in ast.walk(inner)):\n                        sig.append(ast.unparse(s))                      # a group aggregate of a time bucket, read back by a shift',
                                    'if False:\n                        sig.append(ast.unparse(s))', K_CONS),
    "C10_rank_pct_unseen": ('"cut", "digitize"', '"cut", "digitize_"', K_CONS),
    "C11_callable_default_unseen": ("def _looks_ahead(", "def _looks_ahead_blind(", K_CONS),
    "C12_a_variable_shift_unseen": ("                self.params[tg.id] = st.value ", "                pass ", K_CONS),
    # round 2: the sibling helper names are written into decidable draws; R3 reads two vectorizers
    "S1_sibling_fixed": ('    sib = rng.choice(_SIBLINGS)\n    return imp + f"', '    sib = _SIBLINGS[0]\n    return imp + f"', K_SIB),
    "M29_lead_never_differs": ("    if allow_lead and rng.random() < 0.5:\n        out = b + m,", "    if False:\n        out = b + m,", K_LEAD),
    "M30_import_balance_off": ("n_i == 0 or abs(p_i - p_p) <= BALANCE_TOL", "n_i == 0 or True", K_BAL),
    "M31_decoy_rate_zero": ("PROJECT_DECOY_P = 0.364 ", "PROJECT_DECOY_P = 0.0 ", K_DECOY),
    "M33_rank_counted_rescued": ('r"searchsorted\\(", ', 'r"searchsorted\\(", r"\\.rank\\(", ', K_RANK),
    # repair 4: R3a (dead code), R3b (no-op), R3c (pooled AUC, comments stripped), R4 (no token tells UNCLEAR; Train's bag of words does not tell Dev's): one mutant per property
    "R3a_gate_off": ('        if h["dead_code"]:\n', "        if False:\n", K_PROPS),
    "R3a_everything_live": ("            if (b | w) & live:\n                marks.add(id(s))\n                aug", "            if True:\n                marks.add(id(s))\n                aug", K_DEAD),
    "R3a_loop_carry_dropped": ("                carry |= inner\n", "                pass\n", K_DEAD),
    "R3a_any_name_is_decoration": ("        if names and names <= table[kind]:", "        if names:", K_R3A),
    "R3a_decoration_inside_functions": ("        kind = _decoration_of(n) if module else None", "        kind = _decoration_of(n)", K_R3A),
    "R3a_stock_templates_only": ("    return tid not in _stock_ids()", "    return tid in _stock_ids()", K_R3A),
    "R3b_gate_off": ('        if h["no_op"]:\n', "        if False:\n", K_PROPS),
    "R3b_times_one_unseen": ('if op in ("Mult", "Div", "FloorDiv", "Pow") and _const(n.right, 1):', 'if op in ("Div", "FloorDiv", "Pow") and _const(n.right, 1):', K_NOOP),
    "R3b_identity_slice_unseen": ("        return head and (sl.upper is None or _full_length_of(sl.upper, _series_root(n.value)))",
                                  "        return False and (sl.upper is None or _full_length_of(sl.upper, _series_root(n.value)))", K_NOOP),
    "H1_full_length_slice_unseen": ("        return head and (sl.upper is None or _full_length_of(sl.upper, _series_root(n.value)))", "        return head and (sl.upper is None)", K_NOOP6),
    "H1_view_of_the_series_unread": ("        if isinstance(n, ast.Attribute) and n.attr in _VIEWS:\n", "        if False:\n", K_NOOP6),
    "L3_cancelling_shifts_unseen": ("        if inner is not None and inner[1] + outer[1] == 0 and inner[1] != 0:\n", "        if False:\n", K_NOOP6),
    "M2_gate_off": ("    if whole:\n", "    if False:\n", K_PROPS),
    "M1_gate_off": ("        if eq_off:\n", "        if False:\n", K_PROPS),
    "M1_compared_with_itself": ('        eq_off = equal_constant_offenders(acc, ref.get("equal_constant", {}).get(r))\n', "        eq_off = equal_constant_offenders(acc, acc)\n", K_PROPS),
    "M1_bound_ignores_run_4": ("        bound = round(max(EQUAL_CONST_FLOOR, (_two_sided(r) if r is not None else 0.0) + EQUAL_CONST_SLACK), 4)\n", "        bound = EQUAL_CONST_FLOOR\n", K_EQ),
    "R8_m1_one_sided": ("        if _two_sided(v) > bound:\n", "        if v > bound:\n", K_EQ),
    "R8_gate_off": ("    if edge:\n", "    if False:\n", K_PROPS),
    # repair 9: R9.1 (no P&L size reads bar t; a flat stretch is NaN), R9.2 (the recorded offsets are the written ones), R9.3 (the surplus is spread): one mutant per gate and test
    "R9_scale_reads_bar_t": ('    s = f"{series}.shift(1)" if lag else series\n', "    s = series\n", K_PNL),
    "R9_zero_std_unguarded": ('    return f"{s}.rolling({k}).std().replace(0.0, np.nan)"', '    return f"{s}.rolling({k}).std()"', K_PNL),
    "R9_pnl_reader_lets_bar_t_pass": ("    static = r is None or r >= 0\n", "    static = r is None\n", K_PNL),
    "R9_pnl_gate_off": ("    if same_bar:\n", "    if False:\n", K_PROPS),
    "R9_nest_r_always_on_boundary": ('        lk, cl = f"lag(lag(x, {gc}), -{lc})", f"lag(lag(x, -{lc}), {gc})"', '        lk, cl = f"lag(lag(x, {lc}), -{lc})", f"lag(lag(x, -{lc}), {lc})"', K_OFFS),
    # repair 10: R10.1 (order-aware offsets), R10.2 (the P&L checks fail closed; an execution check beside the static one)
    "R10_lag_chain_order_blind": ("    return -ks[neg[0]], sum(k for k in ks[neg[0] + 1:] if k > 0)\n", "    return -ks[neg[0]], sum(k for k in ks if k > 0)\n", K_ORDER + K_OFFS),
    "R10_pnl_gate_fails_open": ("    static = r is None or r >= 0\n", "    static = r is not None and r >= 0\n", K_PNL),
    "R10_pnl_exec_check_off": ("        ex = pnl_exec_violation(code)\n", "        ex = None\n", K_PNL),
    # repair 11: callables fail closed; the execution check cuts the data and compares NaN-ness; the return is the close's; a rebound constant is not used
    "R11_lambda_reads_nothing": ("    return _rd(lam.body, {**env, name: recv}, {k: v for k, v in ints.items() if k != name})\n", "    return _NEG, \"s\"\n", K_PNL),
    "R11_nan_mask_ignored": ("    both = np.isnan(a) & np.isnan(b)\n", "    both = np.isnan(a) | np.isnan(b)\n", K_PNL),
    # repair 12: every bar of three short frames; the module's shape; _int_env reads backtest; the return side is read by the binding in force
    "R12_cut_check_off": ("            if len(got) != t + 1 or not _same(size[: t + 1], got):\n", "            if False:\n", K_PNL),
    "R12_exec_sampled_again": ("        for t in range(n):                                                                 # (every bar, from the first)\n",
                               "        for t in range(n // 4, n, 8):\n", K_PNL),
    "R12_whitelist_off": ("    if fn is None or pnl_shape_violation(tree, fn) is not None:\n        return None\n", "    if fn is None:\n        return None\n", K_PNL),
    "R12_int_env_reads_main_fn": ("    ints = _int_env(tree, fn)\n", "    ints = _int_env(tree)\n", K_PNL),
    "R12_return_follows_last_binding": ("            defs[s.targets[0].id] = (s.value, dict(defs))", "            defs[s.targets[0].id] = (s.value, defs)", K_PNL),
    "R11_any_price_return": ("not n.keywords and _is_close(n.func.value, defs)\n", "not n.keywords and _rd(n.func.value, env, ints) == (0, \"s\")\n", K_PNL),
    "R11_shadowed_constant_used": ("    return {k: v for k, v in ints.items() if k not in bound or lit.get(k, False)}\n", "    return ints\n", K_PNL),
    "R10_closed_left_read_as_bar_t": ('            return (r - 1 if closed in ("left", "neither") else r), "w"\n', '            return r, "w"\n', K_PNL),
    "R9_mismatch_unchecked": ("        if o is not None and tuple(o) != written_offsets(i):\n", "        if False:\n", K_OFFS),
    "R9_offsets_gate_off": ("    if mism:\n", "    if False:\n", K_PROPS),
    "R9_surplus_one_bar": ("M1_SURPLUS = (1, 2, 3) ", "M1_SURPLUS = (1,)      ", K_SURPLUS),
    "R9_surplus_unchecked": ("if n >= SURPLUS_MIN_ITEMS and v < SURPLUS_MIN_SHARE]", "if False]", K_SURPLUS),
    "R9_surplus_gate_off": ("    if spread:\n", "    if False:\n", K_PROPS),
    "R9_template_m1_guard_off": ("    if tpl_off:\n", "    if False:\n", K_PROPS),
    "R9_template_m1_blind": ("if v[\"pairs\"] >= TEMPLATE_M1_MIN_PAIRS and v[r] is not None and _two_sided(v[r]) > TEMPLATE_M1_MAX]", "if False]", K_TPLM1),
    "R8_boundary_unchecked": ('    out = [("boundary", f, v, BOUNDARY_MAX) for f, v in boundary_shares(items).items() if v > BOUNDARY_MAX]\n', "    out = []\n", K_R8),
    "R8_role_equal_unchecked": ('    out += [("role_equal", f, _two_sided(v), ROLE_EQUAL_MAX) for f, v in role_equal_accuracy(items).items() if _two_sided(v) > ROLE_EQUAL_MAX]\n',
                                "    out += []\n", K_R8),
    "R8_echo_unchecked": ('    return out + [("echo", f, v, ECHO_BAND) for f, (n, v) in echo_rule(items).items() if n >= ECHO_MIN_ITEMS and not lo <= v <= hi]\n', "    return out\n", K_R8),
    "R8_offsets_kept_in_files": ('    return T._jsonl([dict(i, meta={k: v for k, v in i["meta"].items() if k not in GEN_META}) if isinstance(i.get("meta"), dict) else i for i in items])\n',
                                 "    return T._jsonl(items)\n", K_R8),
    "M1_dead_lines_read_live": ("    lines = _live_lines(tree, marks) if live_only else set(ints)\n", "    lines = set(ints)\n", K_EQ),
    "M2_every_window_lambda_exempt": ("            if (_is_window(recv) and p.func.attr != \"pipe\") or (names and names <= outer):\n", "            if True:\n", K_WHOLE),
    "M2_numpy_statistics_unseen": ("            if f.attr not in _NP_WHOLE_STATS or not n.args:\n", "            if True:\n", K_WHOLE),
    "M2_stock_items_checked": ('if i.get("truth") == "CLEAN" and is_run5_item(i) for t in', 'if i.get("truth") == "CLEAN" for t in', K_WHOLE),
    "R3b_plus_zero_unseen": ('        if op in ("Add", "Sub") and _const(n.right, 0):', '        if op in ("Sub",) and _const(n.right, 0):', K_NOOP),
    "R3c_gate_off": ('or ref["pooled_shortcut_auc"] is None or pooled > ref["pooled_shortcut_auc"]):', 'or ref["pooled_shortcut_auc"] is None or False):', K_PROPS),
    "R3c_comments_kept": ("def pooled_shortcut_auc(items: list, strip: bool = True):", "def pooled_shortcut_auc(items: list, strip: bool = False):", K_R3C),
    "R3c_comment_cut_off": ("            line = line[:cuts[k]].rstrip()\n", "            line = line.rstrip()\n", K_R3C),
    "R4_token_gate_off": ("        if gated:\n", "        if False:\n", K_PROPS),
    "R4_ignores_run5_tokens": ('        if t in voc["run5"] and not (', '        if False and t in voc["run5"] and not (', K_R4ORIG),
    "R4_gates_stock_tokens": ('        gated = [r[:3] for r in rows if r[3] == "run-5"]', "        gated = [r[:3] for r in rows]", K_PROPS),
    "R4_stock_split_keeps_run5_items": ('for i in items if not is_run5_item(i)]', "for i in items]", K_R4ORIG),
    "R4_token_cap_open": ("R4_TOKEN_CAP = 0.35 ", "R4_TOKEN_CAP = 1.0 ", K_R4TOK),
    "R4_min_items_huge": ("R4_MIN_ITEMS = 30\n", "R4_MIN_ITEMS = 3000\n", K_R4TOK),
    "R4_tokens_case_sensitive": ("    cv = CountVectorizer(min_df=2, binary=True)\n", "    cv = CountVectorizer(min_df=2, binary=True, lowercase=False)\n", K_R4TOK),
    "R4_dev_auc_gate_off": ('    if (bow is None and tr and dv) or (bow is not None and (ref["unclear_dev_auc"] is None or bow > ref["unclear_dev_auc"])):', "    if False:", K_PROPS),
    "F1_train_gate_off": ("    if long_:\n", "    if False:\n", K_PROPS),
    "F1_run5_contribution_gate_off": ("    if added:\n", "    if False:\n", K_PROPS),
    "F1_stock_dev_gated": ("    added = length_run5_offenders(dv)\n", '    added = length_offenders(dv, ref.get("length_auc", {}).get("dev"))\n', K_PROPS),
    "F1_run5_compared_with_itself": ("    got, base, out = length_aucs(items), length_aucs(without_run5(items)), []\n", "    got, base, out = length_aucs(items), length_aucs(items), []\n", K_LEN),
    "F1_bound_ignores_run_4": ("        bound = round(max(LENGTH_AUC_FLOOR, (r if r is not None else 0.0) + LENGTH_AUC_SLACK), 4)", "        bound = LENGTH_AUC_FLOOR", K_LEN),
    "F1_lines_unmeasured": ('    lines = [len(i["code"].rstrip("\\n").split("\\n")) for i in items]', "    lines = [0 for i in items]", K_LEN),
    "F1_defs_unmeasured": ('    defs = [_top_defs(i["code"]) for i in items]', "    defs = [0 for i in items]", K_LEN),
    "F2_gate_off": ('    if flat["constant"]:\n', "    if False:\n", K_PROPS),
    "F2_nothing_is_constant": ("        if v.nunique() > 1:\n", "        if v.nunique() > 0:\n", K_FLAT),
    "F2_stock_items_checked": ('        if it["truth"] not in ("LEAK", "CLEAN") or not is_run5_item(it):', '        if it["truth"] not in ("LEAK", "CLEAN"):', K_FLAT),
    "F3_decoy_source_dropped": ('else "stock decoy line" if t in voc.get("decoy", ())', 'else "stock decoy line" if False', K_R4ORIG),
    "F3_decoys_read_as_template_code": ("                    tpl.append(own)\n", "                    tpl.append(c)\n", K_STOCKDECOY),
    "R4_dev_auc_not_relative": ('or bow > ref["unclear_dev_auc"])):', "or bow > 1.0)):", K_PROPS),
}


@pytest.mark.parametrize("mid", sorted(MUT))
def test_each_data_mutant_is_killed(mid, tmp_path):
    old, new, killers = MUT[mid]
    mod = _mutant(old, new)
    assert _kill(mod, killers, tmp_path) is not None, f"mutant {mid} survived"


@pytest.mark.parametrize("mid", sorted(MUT))
def test_a_no_op_edit_of_each_data_mutant_site_survives_every_killer(mid, tmp_path):
    old, _new, killers = MUT[mid]
    mod = _mutant(old, old)
    assert _kill(mod, killers, tmp_path) is None
