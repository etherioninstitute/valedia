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
    assert len(D.TRAIN_FAMILIES5) == 30 and len(set(D.TRAIN_FAMILIES5)) == 30 and len(D.DEV_FAMILIES5) == 11 and len(set(D.DEV_FAMILIES5)) == 11
    assert set(T.TRAIN_FAMILIES) <= set(D.TRAIN_FAMILIES5) and len(T.TRAIN_FAMILIES) == 20
    assert set(D.MOVED_TO_TRAIN) | set(D.NEW_TRAIN) == set(D.TRAIN_FAMILIES5) - set(T.TRAIN_FAMILIES)
    assert set(D.TRAIN_FAMILIES5).isdisjoint(D.DEV_FAMILIES5)
    assert set(D.DEV_FAMILIES5) == set(T.DEV_FAMILIES) | {"lagged_helper_net", "self_join_key_offset", "resample_closed_label"}
    assert D.DEV_HARD6 == ("label_rolling", "visible_callable", "qcut_bucket", "lagged_helper_net", "self_join_key_offset", "resample_closed_label")
    assert len(D.TRAIN_UNCLEAR5) == 11 and len(D.DEV_UNCLEAR5) == 4 and set(D.TRAIN_UNCLEAR5).isdisjoint(D.DEV_UNCLEAR5)
    assert set(D.DEV_UNCLEAR5) == {"unclear_config_object", "unclear_callable_argument", "unclear_partial", "unclear_sort_key"}
    assert sum(D.TRAIN_PAIRS.values()) == 2200 and sum(D.TRAIN_UNCLEAR_ITEMS.values()) == 1100 and sum(D.DEV_PAIRS.values()) == 500 and sum(D.DEV_UNCLEAR_ITEMS.values()) == 250
    assert all(D.DEV_PAIRS[f] >= 60 for f in ("lagged_helper_net", "self_join_key_offset", "resample_closed_label"))
    assert all(D.DEV_PAIRS[f] == 40 for f in T.DEV_FAMILIES)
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


def test_no_new_unclear_kind_is_given_away_by_a_word_of_its_code(built):
    """The project-module imports and the settings names the new UNCLEAR kinds use also stand in decidable items (a decoy that no output depends on): no word of at
    least twenty items is more than twice as often UNCLEAR as the split is."""
    items = built["train"]
    new_words = set()
    for it in items:
        if it["family"] in D.OMITTED:
            new_words |= set(re.findall(r"[A-Za-z_]\w*", it["code"]))
    old_words = set()
    for it in items:
        if it["truth"] == "UNCLEAR" and it["family"] not in D.OMITTED:
            old_words |= set(re.findall(r"[A-Za-z_]\w*", it["code"]))
    cnt, unc = Counter(), Counter()
    for it in items:
        for w in set(re.findall(r"[A-Za-z_]\w*", it["code"])) & (new_words - old_words):
            cnt[w] += 1
            unc[w] += it["truth"] == "UNCLEAR"
    base = 0.2
    over = sorted((w, cnt[w], round(unc[w] / cnt[w], 2)) for w in cnt if cnt[w] >= 20 and unc[w] / cnt[w] > 2 * base)
    assert not over, over
    for root in D.PROJECT_ROOTS:
        assert sum(root in it["code"] for it in items if it["truth"] != "UNCLEAR") >= 40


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
    leak = "def f(x):\n    return x.shift(-3).shift(1)\n"
    clean = "def f(x):\n    return x.shift(-3).shift(3)\n"
    assert D.is_rescued(leak, clean)
    assert not D.is_rescued("def f(x):\n    return x.shift(1)\n", "def f(x):\n    return x.shift(2)\n")                           # (nothing suspicious in the CLEAN twin)
    assert not D.is_rescued(leak, "def f(x):\n    return x.shift(-4).shift(3)\n")                                                  # (two places differ)
    assert not D.is_rescued("def f(x):\n    return x.expanding().mean()\n", "def f(x):\n    return x.expanding().max()\n")
    decoy = "def f(x):\n    fwd = ret.shift(-1)  # next-bar return, kept for the report\n    return x.shift(%d)\n"
    assert not D.is_rescued(decoy % 1, decoy % 2)                                                                              # (a decoy line is not the CLEAN twin's own code)
    assert not D.is_rescued("import numpy as np\ndef f(x):\n    return x.shift(1)\n", "import numpy as np\ndef f(x):\n    return x.shift(2)\n")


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


def test_no_train_family_is_an_ast_cousin_of_a_dev_hard6_family(built):
    byid = {i["id"]: i for i in built["train"] + built["dev"]}
    hard = set(D.dev_hard6_reference()["pivots"])
    assert len(hard) >= 30
    for i in built["dev"]:
        if i["truth"] == "LEAK" and i["family"] in D.DEV_HARD6:
            hard |= D.pivot_forms(i["code"], byid[i["twin"]]["code"])
    assert {i["family"] for i in built["train"] if i["truth"] == "LEAK" and D.is_new_template(i["template"]) and D.pivot_forms(i["code"], byid[i["twin"]]["code"]) & hard} == set()
    assert built["stats"]["train_cousins_of_dev_hard6"] == []


def _pf(leak, clean):
    return D.pivot_forms(leak, clean)


def test_a_pivot_form_is_the_operation_with_names_and_numbers_masked_however_it_is_written():
    methods = _pf("def f(s, k):\n    out = s.shift(-3).shift(2)\n", "def f(s, k):\n    out = s.shift(-3).shift(5)\n")
    funcs = _pf("def g(a, k):\n    out = lag(lag(a, -7), 1)\n", "def g(a, k):\n    out = lag(lag(a, -7), 4)\n")
    assert methods == funcs and len(methods) == 1                                                                    # (f(s, k), s.shift(k), lag(s, k) are one operation)
    other = _pf("def f(s):\n    out = s.diff(-3).shift(2)\n", "def f(s):\n    out = s.diff(-3).shift(5)\n")
    assert other == methods                                                                                          # (diff, pct_change, delay: ways of moving a series in time)
    assert _pf("def f(s):\n    out = s.rolling(3).mean()\n", "def f(s):\n    out = s.rolling(5).mean()\n") == frozenset({"mean(rolling(V,N))"})
    assert _pf("def f(s):\n    out = s.rolling(3).mean()\n", "def f(s):\n    out = s.rolling(5).median()\n") != _pf("def f(s):\n    out = s.rolling(3).mean()\n", "def f(s):\n    out = s.rolling(5).mean()\n")
    inlined = _pf("def f(s):\n    n1 = s.shift(-3)\n    out = n1.shift(2)\n", "def f(s):\n    n1 = s.shift(-3)\n    out = n1.shift(5)\n")
    assert inlined == methods                                                                                        # (a value that goes through a name is the expression it was bound to)
    assert _pf("def f(s):\n    n = 3\n    return s\n", "def f(s):\n    n = 4\n    return s\n") == frozenset()           # (a constant on its own is no shape)
    assert _pf("a = 1\nb = 2\n", "a = 1\n") == frozenset({"unaligned"}) and _pf("def f(:\n", "x = 1\n") == frozenset()


def test_the_structure_of_a_snippet_is_its_sub_expressions_of_two_operators_with_names_inlined_and_decoys_left_out():
    a = D.structure_forms("def f(x):\n    n1 = x.shift(-2)\n    out = n1.rolling(4).mean()\n    return out\n")
    b = D.structure_forms("def g(v):\n    return lag(v, -9).rolling(7).mean()\n")
    assert a == b and any(f.startswith("mean(rolling(SH(") for f in a)
    decoy = "    span = df['high'].max() - df['low'].min()  # printed in the run log\n"
    assert D.structure_forms("def f(df, x):\n" + decoy + "    return x.rolling(4).mean()\n") == D.structure_forms("def f(df, x):\n    return x.rolling(4).mean()\n")
    assert D.similarity(a, b) == 1.0 and D.similarity(a, D.structure_forms("def f(x):\n    return x.expanding().max().rank()\n")) < 0.5 and D.similarity(frozenset(), frozenset()) == 0.0
    assert D.structure_forms("def f(:\n") == frozenset()


def test_no_new_train_template_has_a_dev_hard6_pivot_and_none_is_near_a_dev_hard6_structure():
    rep = D.structure_report()
    news = D.new_train_templates()
    assert len(rep) == len(news) >= 30 and all(not t.id.startswith(tuple(D.DEV_HARD6)) for t in news)
    assert {"shift_chain_cancel/rescued", "dataflow_shift/rescued", "future_shift_feature/rescued"} <= set(rep)          # (the three the verifier found)
    assert {k: v["shared_pivots"] for k, v in rep.items() if v["shared_pivots"]} == {}
    assert {k: v["nearest"] for k, v in rep.items() if v["nearest"] > D.STRUCTURE_MAX} == {}
    # the check does see a cousin: a template drawn from the sealed Dev-Hard6 shape is its own nearest neighbour
    ref = D.dev_hard6_reference(30)
    lhn = D._structural("lagged_helper_net")[0]
    lk, cl = D._draws(lhn, 1, "x")[0]
    assert D.pivot_forms(lk, cl) & ref["pivots"] and max(D.similarity(D.structure_forms(lk), r) for r in ref["structures"]) > D.STRUCTURE_MAX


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
    assert stats["train"]["pairs"] == 60 and stats["dev"]["pairs"] == 22 and stats["train"]["unclear"] == 33 and stats["dev"]["unclear"] == 12


def _fake_replay_and_c1(monkeypatch):
    monkeypatch.setattr(D, "build_c1_dev", lambda cfg: [{"id": "c1-dev-0", "split": "eval", "call": 1}])


def test_the_build_writes_five_files_whose_manifest_shas_match_and_refuses_to_overwrite(tmp_path, monkeypatch):
    _fake_replay_and_c1(monkeypatch)
    m = D.build_data5(tmp_path / "d", CFG, quotas=SMALL, replay_n=5)
    for name in ("train.jsonl", "dev.jsonl", "replay.jsonl", "c1_dev.jsonl"):
        raw = (tmp_path / "d" / name).read_bytes()
        assert m["files"][name]["sha256"] == hashlib.sha256(raw).hexdigest() and m["files"][name]["items"] == len(raw.splitlines())
    assert json.loads((tmp_path / "d" / "manifest.json").read_text()) == m and m["files"]["replay.jsonl"]["items"] == 5
    assert m["dev_hard6"] == list(D.DEV_HARD6) and m["seed"] == D.RUN5_SEED and m["generator"] == D.GENERATOR_VERSION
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
    assert len(data["train"]) == 153 and len(data["dev"]) == 56 and len(data["replay"]) == 12 and data["c1_dev"] and data["heldout"] == []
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


def test_the_committed_config_names_the_six_hard_families_and_the_seals_pin():
    r = CFG["run5"]
    assert r["dev_hard6"] == list(D.DEV_HARD6) and r["dev_hard6_size"] == 6 and r["c1_dev_file"] == "c1_dev.jsonl"
    assert r["heldout"] == {"file": "/Users/burtonchatelain/valedia-data/tinker_gym/sealed_c2_run5/out/heldout_run5.jsonl",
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
_COUSIN_CODE = ("def f(x):\n    return x.rolling({k}).var()\n", "def f(x):\n    return x.shift(1).rolling({k}).var()\n")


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
                if o["cousin"] and ((split == "train" and fam == "shift_align") or (split == "dev" and fam == "label_rolling")):
                    code = _COUSIN_CODE if split == "train" else ("def f(y):\n    return y.rolling({k}).var().abs()\n".replace(".abs()", ""), "def f(y):\n    return y.rolling({k}).var().shift(1)\n")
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
             "fam_extra": ({"fam_extra": "not_a_family"}, "30 train leak families")}
    for name, (over, text) in cases.items():
        with pytest.raises(D.BuildError) as exc:
            D.check_composition(_fake_builds(**over))
        assert text in str(exc.value), (name, str(exc.value))
        assert str(exc.value).count("; ") == 0 or name in ("visible_shift",), (name, str(exc.value))              # (each case breaks the one property it is named for)


def test_a_train_pair_with_the_difference_of_a_dev_hard6_pair_is_a_cousin():
    b = _fake_builds(cousin=True)
    assert D.cousin_families(b["train"].items, b["dev"].items) == ["shift_align"]
    assert D.cousin_families(_fake_builds()["train"].items, _fake_builds()["dev"].items) == []
    with pytest.raises(D.BuildError, match=re.escape("AST cousins of a Dev-Hard6 family: ['shift_align']")):
        D.check_composition(b)


def test_finish_items_sets_scope_and_rescued_and_clears_miss():
    leak = {"id": "a", "family": "shift_align", "truth": "LEAK", "twin": "b", "code": "def f(x):\n    return x.shift(-3).shift(1)\n", "meta": {"miss": True, "rescued": False}}
    clean = {"id": "b", "family": "shift_align", "truth": "CLEAN", "twin": "a", "code": "def f(x):\n    return x.shift(-3).shift(3)\n", "meta": {}}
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


def test_the_auc_of_a_constant_on_the_pivot_lines_is_one_for_a_giveaway_and_a_half_for_none():
    giveaway = _pair_items("gv", [(f"x.shift({k % 4})", f"x.shift({4 + k % 4})") for k in range(40)])
    mixed = _pair_items("mx", [(f"x.shift({k % 6})", f"x.shift({(k + 3 * (k % 2)) % 6})") for k in range(40)])
    few = _pair_items("few", [(f"x.shift({k % 4})", f"x.shift({4 + k % 4})") for k in range(10)])
    one_sided = _pair_items("os", [("x", f"x.shift({4 + k % 4})") for k in range(40)])                                # (no integer on the LEAK pivot: not counted)
    a = D.constant_aucs(giveaway + mixed + few + one_sided)
    assert a["gv"]["pairs"] == 40 and a["gv"]["last"] == a["gv"]["first"] == a["gv"]["max"] == 1.0
    assert "os" not in a and a["few"]["pairs"] == 10 and all(0.35 <= a["mx"][k] <= 0.65 for k in ("last", "first", "max"))
    assert D.auc_offenders(a, {"gv", "mx", "few", "os"}) == [("gv", "last", 1.0), ("gv", "first", 1.0), ("gv", "max", 1.0)]    # (10 pairs are reported, not gated)
    assert D.auc_offenders(a, {"mx"}) == []
    assert D.auc([1, 2], [3, 4]) == 0.0 and D.auc([3], [3]) == 0.5 and D.auc([], [1]) is None
    assert D.pivot_integers("def f(x):\n    out = x.shift(-3).shift(12)\n", "def f(x):\n    out = x\n") == [3, 12]            # (unsigned, in reading order)
    lo, hi = D.AUC_BAND
    assert (lo, hi) == (0.35, 0.65) and "fill_close_open" in D.AUC_EXEMPT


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


def test_the_decidable_data_a_model_reads_constants_off_is_band_limited_in_the_built_train_and_dev(built):
    tr, dv = D.constant_aucs(built["train"]), D.constant_aucs(built["dev"])
    gated = {t.id.split("/")[0] for t in D.new_train_templates()} - set(D.AUC_EXEMPT)
    assert len(gated) == 22 and D.auc_offenders(tr, gated) == [] and D.auc_offenders(dv, {"lagged_helper_net"}) == []
    assert tr["fill_close_open"]["last"] > 0.65                                                                      # (the exempt family is reported as it is)
    assert D.check_properties(built["builds"])["constant_auc"]["train"] == tr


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


def test_a_stand_in_or_new_kind_word_is_a_giveaway_only_when_most_of_the_code_holding_it_is_unclear():
    def items(word, n, u, fam="omitted_env_setting"):
        return [{"id": f"{word}{j}", "truth": "UNCLEAR" if j < u else "CLEAN", "family": fam if j < u else "shift_align", "code": f"{word} = 1\n"} for j in range(n)]
    rows = items("labkit", 40, 30) + items("params", 40, 8) + items("alphalab", 20, 18) + items("quantkit", 60, 30)
    assert D.giveaway_words(rows) == [("labkit", 40, 0.75), ("quantkit", 60, 0.5)]                                    # (alphalab: under 30 items; params: 20% is the base rate)
    kind = items("sort_index", 50, 40) + items("sort_values", 50, 40, fam="unclear_binding")                          # (a word of a new kind only; a word an old kind has is reported, not gated)
    assert D.new_kind_words(kind) == {"sort_index"}
    assert [w[0] for w in D.giveaway_words(kind)] == ["sort_index"]


def test_in_the_built_train_no_stand_in_or_new_kind_word_gives_unclear_away_and_a_bag_of_words_model_finds_none_of_them(built):
    assert D.giveaway_words(built["train"]) == []
    sk = pytest.importorskip("sklearn.feature_extraction.text")
    lm, metrics = pytest.importorskip("sklearn.linear_model"), pytest.importorskip("sklearn.metrics")
    import numpy as np
    vec = sk.CountVectorizer(token_pattern=r"[A-Za-z_]\w*", binary=True, lowercase=False, min_df=30)
    xt = vec.fit_transform([i["code"] for i in built["train"]])
    yt = np.array([i["truth"] == "UNCLEAR" for i in built["train"]])
    model = lm.LogisticRegression(C=1.0, max_iter=2000).fit(xt, yt)
    names = np.array(vec.get_feature_names_out())
    top = [str(names[j]) for j in np.argsort(-model.coef_[0])[:15]]
    watched = set(D.STAND_IN_WORDS) | D.new_kind_words(built["train"])
    assert watched and not set(top) & watched, set(top) & watched
    yd = np.array([i["truth"] == "UNCLEAR" for i in built["dev"]])
    dev_auc = metrics.roc_auc_score(yd, model.decision_function(vec.transform([i["code"] for i in built["dev"]])))
    assert dev_auc < 0.8, (dev_auc, top)                                                                              # (reported in the run notes: 0.68 on this build)


def test_check_properties_names_what_a_cousin_a_constant_a_balance_or_a_word_breaks(monkeypatch):
    empty = {"train": SimpleNamespace(items=[]), "dev": SimpleNamespace(items=[])}
    good = {"a/b": {"shared_pivots": [], "nearest": 0.2}}
    monkeypatch.setattr(D, "_STRUCT_CACHE", dict(good))
    assert D.check_properties(empty)["nearest_dev_hard6_structure"] == {"a/b": 0.2}
    for bad, text in (({"shared_pivots": ["V"], "nearest": 0.1}, "cousins of a Dev-Hard6 template"), ({"shared_pivots": [], "nearest": 0.9}, "cousins of a Dev-Hard6 template")):
        monkeypatch.setattr(D, "_STRUCT_CACHE", {"a/b": bad})
        with pytest.raises(D.BuildError, match=text):
            D.check_properties(empty)
    monkeypatch.setattr(D, "_STRUCT_CACHE", dict(good))
    tpl = D.new_train_templates()[0].id.split("/")[0]
    leaky = {"train": SimpleNamespace(items=_pair_items(tpl, [(f"x.shift({k % 4})", f"x.shift({4 + k % 4})") for k in range(40)])), "dev": SimpleNamespace(items=[])}
    with pytest.raises(D.BuildError, match="a constant on the pivot lines tells the truth"):
        D.check_properties(leaky)
    skew = [{"id": f"i{j}", "truth": "UNCLEAR" if j < 5 else "CLEAN", "code": "from labkit.params import X\n"} for j in range(10)] + [{"id": f"p{j}", "truth": "CLEAN", "code": "x = 1\n"} for j in range(100)]
    with pytest.raises(D.BuildError, match="differs between the items that import a project module"):
        D.check_properties({"train": SimpleNamespace(items=skew), "dev": SimpleNamespace(items=[])})
    word = [{"id": f"w{j}", "truth": "UNCLEAR" if j < 30 else "CLEAN", "family": "omitted_env_setting" if j < 30 else "shift_align", "code": "runtime = 1\n"} for j in range(40)]
    with pytest.raises(D.BuildError, match="words that give UNCLEAR away"):
        D.check_properties({"train": SimpleNamespace(items=word), "dev": SimpleNamespace(items=[])})


def test_the_project_decoy_rate_puts_a_project_module_into_about_a_third_of_the_decidable_draws():
    wrapped = D._with_project_decoy(D._structural("shift_align")[0])                                                 # (the sealed template, unwrapped)
    hits = sum(bool(D._IMPORT_LINE.search(wrapped.make(random.Random(f"decoy/{n}")).leaky)) for n in range(600))
    assert 0.25 < hits / 600 < 0.45 and D.PROJECT_DECOY_P == pytest.approx(0.364)


def test_a_rank_rewrite_is_structural_and_is_not_counted_as_rescued():
    tpl = next(t for t in D.new_train_templates() if t.id == "full_sample_rank/expanding_rank")
    assert [D.is_rescued(lk, cl) for lk, cl in D._draws(tpl, 60, "rk")] == [False] * 60
    assert not D._SUSPICIOUS.search("out = x.rank(pct=True) - 0.5") and D.RESCUE_SHARE["full_sample_rank"] == 0.0


def test_the_built_train_rescued_share_is_between_62_and_68_percent_and_every_flag_is_measured(built):
    byid = {i["id"]: i for i in built["train"]}
    rank = [i for i in built["train"] if i["family"] == "full_sample_rank" and i["truth"] == "LEAK"]
    assert len(rank) == D.TRAIN_PAIRS["full_sample_rank"] and not any(i["meta"]["rescued"] for i in rank if i["template"] == "full_sample_rank/expanding_rank")
    pairs = [i for i in built["train"] if i["truth"] == "LEAK"]
    share = sum(i["meta"]["rescued"] for i in pairs) / len(pairs)
    assert 0.62 <= share <= 0.68 and built["stats"]["train"]["rescued_share"] == pytest.approx(share, abs=5e-5)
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
K_COUSIN = [("test_a_train_pair_with_the_difference_of_a_dev_hard6_pair_is_a_cousin",), ("test_the_diff_signature_names_what_a_pairs_difference_is_made_of_and_equal_signatures_are_cousins",)]
K_SCOPE = [("test_scope_is_by_family_and_by_code_for_the_readers",)]
K_FINISH = [("test_finish_items_sets_scope_and_rescued_and_clears_miss",)]
K_STUBS = [("test_the_stand_in_project_modules_give_the_completion_value_and_a_decoy_read_a_neutral_one",)]
K_FILES = [("test_the_build_writes_five_files_whose_manifest_shas_match_and_refuses_to_overwrite",)]
K_PIVOT = [("test_a_pivot_form_is_the_operation_with_names_and_numbers_masked_however_it_is_written",), ("test_the_structure_of_a_snippet_is_its_sub_expressions_of_two_operators_with_names_inlined_and_decoys_left_out",)]
K_PROPS = [("test_check_properties_names_what_a_cousin_a_constant_a_balance_or_a_word_breaks",)]
K_AUC = [("test_the_auc_of_a_constant_on_the_pivot_lines_is_one_for_a_giveaway_and_a_half_for_none",)]
K_LEAD = [("test_every_template_that_draws_a_lead_and_a_gap_draws_the_same_constants_for_leak_and_clean",)]
K_BAL = [("test_a_project_import_tells_unclear_from_decidable_only_when_its_shares_differ",)]
K_DECOY = [("test_the_project_decoy_rate_puts_a_project_module_into_about_a_third_of_the_decidable_draws",)]
K_WORDS = [("test_a_stand_in_or_new_kind_word_is_a_giveaway_only_when_most_of_the_code_holding_it_is_unclear",)]
K_RANK = [("test_a_rank_rewrite_is_structural_and_is_not_counted_as_rescued",)]
K_SPREAD = [("test_a_rescue_share_spreads_the_rescued_templates_evenly_into_the_rotation",)]

MUT = {
    "M1_scope_by_family": ('    if fam in _FAMILY_SCOPE:\n        return _FAMILY_SCOPE[fam]', '    if False:\n        return _FAMILY_SCOPE[fam]', K_SCOPE),
    "M2_rescued_needs_one_place": ("    return pair_sites(leak_code, clean_code) == 1 and", "    return pair_sites(leak_code, clean_code) >= 1 and", K_MEASURE),
    "M3_rescued_needs_a_suspicious_primitive": ("and bool(_SUSPICIOUS.search(_logic_text(clean_code)))", "and True", K_MEASURE),
    "M4_decoy_lines_do_not_count": ("or s in _DECOYS_ALL", "or False", K_MEASURE),
    "M5_ast_type_mismatch_is_a_place": ("    if type(a) is not type(b):\n        return 1\n    if isinstance(a, ast.AST):\n        return sum(",
                                        "    if type(a) is not type(b):\n        return 0\n    if isinstance(a, ast.AST):\n        return sum(", K_MEASURE),
    "M6_visible_cap": ('need(t["visible_share"] <= VISIBLE_CAP', 'need(True or t["visible_share"] <= VISIBLE_CAP', K_CHECK),
    "M7_unclear_exact_share": ('need(abs(s["unclear_share"] - 0.2) < 5e-7', "need(True", K_CHECK),
    "M8_rescued_share": ('need(abs(t["rescued_share"] - TRAIN_RESCUED_SHARE) <= 0.03', "need(True", K_CHECK),
    "M9_lag_window_anchor_lean": ('need(t["lag_window_anchor_rescued_share"] >= 0.85', "need(True", K_CHECK),
    "M10_overlap_between_splits": ("need(not any(ov.values())", "need(True", K_CHECK),
    "M11_cousin_pivot_match": ('by_train[i["twin"]]["code"]) & hard})', 'by_train[i["twin"]]["code"]) - hard})', K_COUSIN),
    "M12_cousins_are_refused": ("need(not cousins", "need(True", [("test_a_train_pair_with_the_difference_of_a_dev_hard6_pair_is_a_cousin",)]),
    "M13_every_scope": ('need(set(s["scope"]) == set(SCOPES)', "need(True", K_CHECK),
    "M14_train_families": ('need(set(t["pairs_by_family"]) == set(TRAIN_FAMILIES5) and len(TRAIN_FAMILIES5) == 30', "need(True", K_CHECK),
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
    "M24_cousin_calls_not_normalised": ('name = "SH" if name in _SHIFT_LIKE else name', "name = name", K_PIVOT),
    "M25_cousin_names_not_inlined": ('return env.get(node.id, ("V", 0))', 'return ("V", 0)', K_PIVOT),
    "M26_cousin_gate_off": ('if v["shared_pivots"] or v["nearest"] > STRUCTURE_MAX)', "if False)", K_PROPS),
    "M27_auc_gate_off": ('if f in gated and v["pairs"] >= AUC_MIN_PAIRS for', 'if False and f in gated and v["pairs"] >= AUC_MIN_PAIRS for', K_AUC),
    "M28_auc_band_open": ("not lo <= v[k] <= hi]", "not lo <= v[k] <= 2.0]", K_AUC),
    "M29_lead_never_differs": ("    if allow_lead and rng.random() < 0.5:\n        return b + m,", "    if False:\n        return b + m,", K_LEAD),
    "M30_import_balance_off": ("n_i == 0 or abs(p_i - p_p) <= BALANCE_TOL", "n_i == 0 or True", K_BAL),
    "M31_decoy_rate_zero": ("PROJECT_DECOY_P = 0.364 ", "PROJECT_DECOY_P = 0.0 ", K_DECOY),
    "M32_giveaway_words_off": ("un[w] / df[w] > TOKEN_CAP)", "un[w] / df[w] > 2.0)", K_WORDS),
    "M33_rank_counted_rescued": ('r"searchsorted\\(", ', 'r"searchsorted\\(", r"\\.rank\\(", ', K_RANK),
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
