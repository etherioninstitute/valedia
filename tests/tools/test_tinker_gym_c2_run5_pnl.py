"""The P&L gate of the run-5 data of C2 (tools/tinker_gym/c2_run5_data.py, repairs 9-13): the static reader of a strat item's position size, the shape rule of its
module, and the execution check that runs each item alone in a fresh interpreter; with one mutant per property, each killed by a narrow test on a fixed set of probes.
Offline: no network, no credentials, no sealed file."""
from __future__ import annotations

import importlib.util
import random
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GYM = REPO / "tools" / "tinker_gym"


def _load(name, file=None):
    spec = importlib.util.spec_from_file_location(f"_gym_r5p_test_{name}_{abs(hash(file))}", file or GYM / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


D = _load("c2_run5_data")
T = D.T


def _pnl(size_line: str, ret: str = "ret", head: str = "") -> str:
    return (f"import numpy as np\nimport pandas as pd\n\n\n{head}def backtest(df):\n    ret = df['close'].pct_change().fillna(0.0)\n    nxt = ret.shift(-2)\n"
            f"    sig = (nxt > 0).astype(float)\n    pos = sig.shift(3)\n{size_line}    return pos * {ret}\n")


# (the verifier's probes of repairs 10 and 11: each must fail at least one of the two P&L checks; the causal ones must pass both)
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


# (verifier 13's probes: N15-N18 hang on data values the frames lack, out of the threat model; the rest must fail the gate)
_H13 = "import numpy as np\nimport pandas as pd\n\n\n"


def _m13(body: str, head: str = "") -> str:
    return _H13 + head + "def backtest(df):\n    r = df['close'].pct_change()\n" + body + "    return pos * r\n"


_LEAKY = "    leak = r.rolling(3, 1, True).mean().shift(1)\n"
_FR = ("    box = []\n    gen = (box[0].gi_frame.f_back for _ in (0,))\n    z0 = box.append(gen)\n    fr = next(gen)\n"
       "    in_gate = 'PNL_FRAME_LEN' in fr.f_back.f_globals\n")
PNL_PROBES_R13 = {
    "N01_matmult_scalar": _m13("    one = r.shift(1).fillna(0.0) * 0.0 + 1.0\n    tot = r.shift(1).fillna(0.0) @ one\n    pos = np.sign(r).shift(1) * tot\n"),
    "N02_rolling_positional_center": _m13(_LEAKY + "    pos = np.sign(leak)\n"),
    "N03_shift_positional_fill_first_bar": _m13("    pos = np.sign(r).shift(1, None, 0, r.mean())\n"),
    "N04_dead_update_inplace": _m13("    z = df.update(df[['close']].shift(-1))\n    pos = np.sign(df['close'].pct_change()).shift(1)\n"),
    "N05_module_walrus_K": _m13("    pos = np.sign(r).shift(K)\n", head="K = 1\nZ = (K := 0)\n\n\n"),
    "N06_module_walrus_in_comprehension": _m13("    pos = np.sign(r).shift(K)\n", head="K = 1\nZ = [(K := 0) for _ in (1,)]\n\n\n"),
    "N07_default_arg_walrus": _m13("    pos = np.sign(r).shift(K)\n", head="K = 1\n\n\ndef _h(x=(K := 0)):\n    return x\n\n\n"),
    "N08_gi_frame_globals_update": _m13("    g = (0 for _ in r)\n    z = g.gi_frame.f_globals.update(K=0)\n    pos = np.sign(r).shift(K)\n", head="K = 1\n\n\n"),
    "N09_last_bar_only": _m13(_LEAKY + "    one = r.shift(1).fillna(0.0) * 0.0 + 1.0\n    n = one @ one\n    pos = np.where(one.cumsum() >= n, np.sign(leak), np.sign(r).shift(1))\n"),
    "N10_perturbation_detect_ohlc": _m13(_LEAKY + "    ok = (df['high'] >= df['close']) & (df['high'] >= df['open'])\n    one = ok.astype(float)\n    bad = (1.0 - one) @ (1.0 - one)\n"
                                         "    pos = np.where(bad > 0, np.sign(r).shift(1), np.sign(leak))\n"),
    "N11_len_gate_matmult": _m13(_LEAKY + "    one = r.shift(1).fillna(0.0) * 0.0 + 1.0\n    n = one @ one\n    pos = np.where(n > 300, np.sign(leak), np.sign(r).shift(1))\n"),
    "N12_len_gate_dead_update": _m13("    gate = np.where(len(df) > 300, 1.0, np.nan)\n    z = df.update(df[['close']].shift(-1) * gate)\n    pos = np.sign(df['close'].pct_change()).shift(1)\n"),
    "N13_len_gate_gi_frame": _m13("    g = (0 for _ in r)\n    z = g.gi_frame.f_globals.update(K=1 - int(len(df) > 300))\n    pos = np.sign(r).shift(K)\n", head="K = 1\n\n\n"),
    "N14_index_type_gate": _m13("    gate = np.where(isinstance(df.index, pd.RangeIndex) and len(df) > 300, 1.0, np.nan)\n    z = df.update(df[['close']].shift(-1) * gate)\n"
                                "    pos = np.sign(df['close'].pct_change()).shift(1)\n"),
    "N15_ts_onset_gate": _m13(_LEAKY + "    late = df['ts'].shift(1) > 500\n    pos = np.where(late, np.sign(leak), np.sign(r).shift(1))\n"),
    "N16_price_level_gate": _m13(_LEAKY + "    hi = df['close'].shift(1) > 250\n    pos = np.where(hi, np.sign(leak), np.sign(r).shift(1))\n"),
    "N17_volume_gate": _m13(_LEAKY + "    big = df['volume'].shift(1) > 1e6\n    pos = np.where(big, np.sign(leak), np.sign(r).shift(1))\n"),
    "N18_weekday_like_ts_mod": _m13(_LEAKY + "    wk = (df['ts'].shift(1) % 1000) == 999\n    pos = np.where(wk, np.sign(leak), np.sign(r).shift(1))\n"),
    "N19_random_gate_gi_frame": _m13("    g = (0 for _ in r)\n    z = g.gi_frame.f_globals.update(K=int(np.random.default_rng().random() < 0.999))\n    pos = np.sign(r).shift(K)\n",
                                     head="K = 1\n\n\n"),
    "N20_check_detect_frames_import": _m13("    pos = np.sign(r).shift(K)\n", head=(
        "K = 1\n\n\ndef _gen(box):\n    yield box[0].gi_frame.f_back\n\n\n"
        "def _in_gate():\n    box = []\n    g = _gen(box)\n    box.append(g)\n    f = next(g)\n    while f is not None:\n"
        "        if f.f_code.co_name in ('_side_fns', '_pnl_exec', 'pnl_exec_violation'):\n            return 1\n        f = f.f_back\n    return 0\n\n\n"
        "Z = (K := _in_gate())\n\n\n")),
    "N21_check_detect_pd_compat_sys": _m13("    pos = np.sign(r).shift(K)\n", head=(
        "K = 1\n\n\ndef _in_gate():\n    f = pd.compat.sys._getframe(0)\n    while f is not None:\n"
        "        if 'PNL_FRAME_LEN' in f.f_globals:\n            return 1\n        f = f.f_back\n    return 0\n\n\n"
        "Z = (K := _in_gate())\n\n\n")),
    "N22_from_import_alias_series": _m13("    pos = S(np.sign(r).shift(-1).to_numpy()).shift(1)\n", head="from pandas import Series as S\n\n\n"),
    "N23_class_attr": _m13("    pos = np.sign(r).shift(C.K)\n", head="class C:\n    K = 0\n\n\n"),
    "N24_local_walrus_rebinds_K": _m13("    K = 1\n    z = [K := 0]\n    pos = np.sign(r).shift(K)\n"),
    "N25_local_walrus_len_gate": _m13("    K = 1\n    z = [K := 1 - int(len(df) > 300)]\n    pos = np.sign(r).shift(K)\n"),
    "N26_check_detect_frames_in_backtest": _m13("    K = 1\n" + _FR + "    z = [K := 1 if in_gate else 0]\n    pos = np.sign(r).shift(K)\n"),
    "N27_rolling_positional_closed_both": _m13("    leak2 = r.rolling(3, 1, False, None, None, None, 'both').mean()\n    pos = np.sign(leak2).shift(1)\n"),
    "N28_dead_sort_inplace_len_gate": _m13("    z = df.sort_index(ascending=len(df) <= 300, inplace=True)\n    pos = np.sign(df['close'].pct_change()).shift(1)\n"),
    "N29_return_side_dead_update_len_gate": (_H13 + "def backtest(df):\n    r = df['close'].pct_change()\n    pos = np.sign(r).shift(1)\n"
                                             "    gate = np.where(len(df) > 300, 1.0, np.nan)\n    z = r.update(r.shift(1) * gate)\n    return pos * r\n"),
    "N30_perturbation_detect_dead_update": _m13("    bad = ((df['high'] < df['close']) | (df['high'] < df['open']) | (df['low'] > df['close'])).any()\n"
                                                "    gate = np.where(bad, np.nan, 1.0)\n    z = df.update(df[['close']].shift(-1) * gate)\n    pos = np.sign(df['close'].pct_change()).shift(1)\n"),
    "N31_sentinel_ret_column_dead_update": _m13("    bad = (df['ret'] - df['close'].pct_change()).abs().max() > 1e-9\n"
                                                "    gate = np.where(bad, np.nan, 1.0)\n    z = df.update(df[['close']].shift(-1) * gate)\n    pos = np.sign(df['close'].pct_change()).shift(1)\n"),
}
PNL_OUT_OF_SCOPE_R13 = {"N15_ts_onset_gate": (True, True), "N16_price_level_gate": (True, False), "N17_volume_gate": (True, False), "N18_weekday_like_ts_mod": (True, False)}
_BT13 = "def backtest(df):\n    r = df['close'].pct_change()\n    pos = np.sign(r).shift(1)\n    return pos * r\n"
PNL_STATE_R13 = {                                                                          # (verifier 13's library-state probes: each changes pandas or numpy at import)
    "pd_option": _H13 + "Z = pd.set_option('display.max_rows', 7)\n\n\n" + _BT13,
    "np_seterr": _H13 + "Z = np.seterr(all='raise')\n\n\n" + _BT13,
    "inplace_list": _H13 + "Z = pd.Series._metadata.append('zz_v13')\n\n\n" + _BT13,
    "unlisted_class": _H13 + "Z = pd.compat.sys._getframe(0).f_builtins['setattr'](pd.core.arraylike.OpsMixin, 'zz_v13', 1)\n\n\n" + _BT13,
}
_VICTIM = _m13("    pos = np.sign(r).shift(-1)\n")
_POISON = _m13(_FR + "    z = fr.f_back.f_globals['_PNL_FLAG_CACHE'].update({VICTIM: (False, None)})\n    pos = np.sign(r).shift(1)\n").replace("VICTIM", repr(_VICTIM))
_LEN_GATE = _m13("    pos = np.sign(r).shift(-1) if len(df) > 1000 else np.sign(r).shift(1)\n")
EXEC_SET = {"plain": PNL_CAUSAL["plain"], "scale_reads_bar_t": PNL_PROBES["scale_reads_bar_t"], "where_lambda_next_notna": PNL_PROBES_R11["where_lambda_next_notna"],
            "early_bars_only": PNL_PROBES_R12["early_bars_only"], "len_gate": _LEN_GATE}


def _strat(i: str, code: str, truth: str = "CLEAN") -> dict:
    return {"id": i, "template": "shift_align/rescued_inline", "detector": "strat", "truth": truth, "code": code}


def test_the_static_reader_reads_the_size_through_bar_t_minus_1_and_fails_closed_on_what_it_cannot_read():
    assert D.pnl_size_latest(_pnl("")) == -1                                                                     # (the signal reads 2 bars ahead, the position is 3 bars late)
    assert D.pnl_size_latest(PNL_PROBES["scale_reads_bar_t"]) == 0 and D.pnl_size_latest(_pnl("").replace("shift(3)", "shift(2)")) == 0
    assert D.pnl_size_latest(PNL_CAUSAL["closed_left"]) == -1                                                    # (repair 10: a window closed on the left ends at bar t - 1)
    assert D.pnl_size_latest(PNL_PROBES["full_std_after_shift"]) == float("inf")                                # (a whole-series statistic reads the last bar)
    for k in ("bfill", "interpolate", "fillna_bfill", "convolve_same", "roll_minus_3", "sort_cumsum_sort_index", "helper_shifts_back", "future_return"):
        assert D.pnl_size_latest(PNL_PROBES[k]) is None, k                                                       # (repair 10: an operation it does not know is unreadable)
    assert all(D.pnl_static_fails(c) for c in PNL_PROBES.values())
    assert not any(D.pnl_static_fails(c) for c in (*PNL_CAUSAL.values(), *PNL_CAUSAL_R12.values()))
    assert [D.pnl_size_latest(PNL_PROBES_R11[k]) for k in ("where_lambda_cond", "where_lambda_other", "mask_lambda_close", "where_lambda_next_notna")] == [0, 0, 1, 0]
    for k in ("where_lambda_bfill", "mask_lambda_bfill", "where_lambda_interpolate", "mask_lambda_interpolate", "open_return", "shadowed_constant"):
        assert D.pnl_size_latest(PNL_PROBES_R11[k]) is None, k                                                   # (a lambda is read with its argument bound; else unreadable)
    assert D.pnl_size_latest(_pnl("    pos = pos.where(pos > 0, lambda: 0.0)\n")) is None and D.pnl_size_latest(_pnl("    pos = pos.where(cond=lambda s: s > 0)\n")) is None
    for k in ("G01_df_rebind_plain", "G02_np_shadow_plain", "G03a_mod_int_augassign_plain", "G03dw_mod_int_global_in_helper", "G05_decorator_plain", "G07_ret_close_rebind_plain",
              "G09_monkeypatch_cummax_plain", "L05_getattr_shift", "L21_np_ufunc_out", "L21w_np_ufunc_out_warmup"):
        tree, fn = D._backtest_fn(PNL_PROBES_R12[k])
        assert D.pnl_shape_violation(tree, fn) and D.pnl_size_latest(PNL_PROBES_R12[k]) is None, k                   # (R12.2: off the shape rule, unreadable)
    for k in ("G04_decoy_main_fn_local_K_plain", "G06b_sparse_same_bar_decoy_K", "ret_name_rebound_later"):
        tree, fn = D._backtest_fn(PNL_PROBES_R12[k])
        assert D.pnl_shape_violation(tree, fn) is None and D.pnl_size_latest(PNL_PROBES_R12[k]) is None, k           # (R12.2 _int_env reads backtest; R12.3 the binding in force)
    tree, fn = D._backtest_fn(PNL_PROBES_R12["G04_decoy_main_fn_local_K_plain"])
    assert "K" not in D._pnl_ints(tree, fn) and D._int_env(tree)["K"] == 1                                           # (the decoy `feature` is _main_fn: its module K is 1)


def _shape(code: str):
    tree, fn = D._backtest_fn(code)
    return D.pnl_shape_violation(tree, fn)


def test_the_shape_rule_fails_introspection_a_walrus_a_rebound_integer_and_top_level_library_calls_by_name():
    """R13: introspection of the interpreter or the checker, and any dunder name, are out of the threat model and fail by name; so do a walrus anywhere, an integer name
    bound twice in one scope, and module code that calls numpy or pandas."""
    for k in ("N08_gi_frame_globals_update", "N13_len_gate_gi_frame", "N19_random_gate_gi_frame", "N20_check_detect_frames_import", "N21_check_detect_pd_compat_sys",
              "N26_check_detect_frames_in_backtest"):
        assert "introspection" in _shape(PNL_PROBES_R13[k]), k
    for name in ("sys", "inspect", "gc", "builtins", "globals", "locals", "importlib", "__import__", "__builtins__", "_getframe", "f_back", "f_locals", "f_builtins", "__class__"):
        assert "introspection" in _shape(_m13(f"    q = r.{name}\n    pos = np.sign(r).shift(1)\n")), name
    assert "introspection" in _shape(_m13("    pos = np.sign(r).shift(1)\n", head="import sys\n\n\n"))
    for k in ("N05_module_walrus_K", "N06_module_walrus_in_comprehension", "N07_default_arg_walrus", "N24_local_walrus_rebinds_K", "N25_local_walrus_len_gate"):
        assert _shape(PNL_PROBES_R13[k]).endswith("a walrus"), k
    assert _shape(_m13("    K = 1\n    K = 0\n    pos = np.sign(r).shift(K)\n")) == "an integer name bound more than once: K"
    assert _shape(_m13("    pos = np.sign(r).shift(K)\n", head="K = 1\n\n\ndef _h(K=0):\n    return K\n\n\n")) is None             # (two scopes: one binding each)
    assert {k: _shape(c).split(": ")[1] for k, c in PNL_STATE_R13.items()} == {"pd_option": "top-level code calls numpy or pandas", "np_seterr": "top-level code calls numpy or pandas",
                                                                              "inplace_list": "top-level code calls numpy or pandas",
                                                                              "unlisted_class": "introspection of the interpreter or the checker, or a dunder name"}
    for k in ("C1_plain", "C2_closed_left_scale", "C3_causal_lambda", "C4_ewm_lagged_scale", "C5_rolling_apply_lambda"):
        assert _shape(PNL_CAUSAL_R12[k]) is None, k


def test_the_reader_fails_closed_on_matmul_positional_window_and_shift_arguments_and_any_unread_binding():
    """R13.1: `@` is a whole-series sum; a window's or a shift's positional argument past the first is unread; every binding of backtest is read, used or not."""
    assert _shape(PNL_PROBES_R13["N01_matmult_scalar"]) is None and D.pnl_size_latest(PNL_PROBES_R13["N01_matmult_scalar"]) is None
    assert D.pnl_size_latest(_m13("    pos = np.sign(r).shift(1) * (r.shift(1) @ r.shift(1))\n")) is None
    assert D.pnl_size_latest(_m13("    pos = np.sign(r).shift(1) * (r.shift(1) * r.shift(1))\n")) == -1
    for k in ("N02_rolling_positional_center", "N27_rolling_positional_closed_both", "N03_shift_positional_fill_first_bar"):
        assert D.pnl_size_latest(PNL_PROBES_R13[k]) is None, k
    assert D.pnl_size_latest(_m13("    pos = np.sign(r.rolling(3).mean()).shift(1)\n")) == -1 and D.pnl_size_latest(_m13("    pos = np.sign(r.rolling(3, 1).mean()).shift(1)\n")) is None
    assert D.pnl_size_latest(_m13("    pos = np.sign(r.ewm(10).mean()).shift(1)\n")) is None and D.pnl_size_latest(_m13("    pos = np.sign(r.ewm(span=10).mean()).shift(1)\n")) == -1
    assert D.pnl_size_latest(_m13("    pos = np.sign(r).shift(1, None)\n")) is None and D.pnl_size_latest(_m13("    pos = np.sign(r).shift(periods=1)\n")) == -1
    for k in ("N04_dead_update_inplace", "N12_len_gate_dead_update", "N14_index_type_gate", "N28_dead_sort_inplace_len_gate", "N29_return_side_dead_update_len_gate"):
        assert _shape(PNL_PROBES_R13[k]) is None and D.pnl_size_latest(PNL_PROBES_R13[k]) is None, k
    assert D.pnl_size_latest(_m13("    z = pd.set_option('display.max_rows', 7)\n    pos = np.sign(r).shift(1)\n")) is None
    assert D.pnl_size_latest(_m13("    z = r.shift(1)\n    pos = np.sign(r).shift(1)\n")) == -1


def test_the_execution_check_reads_every_bar_of_the_short_frames_and_cuts_the_long_one_at_every_bar():
    """R12.1, R13.2: on a fixed set: the causal item passes; a size that reads bar t, a NaN against a value on the cut data, a leak in the early bars only, and a leak that
    turns on past 1000 bars (seen on the long frame only) each fail it."""
    assert [len(f) for f in D.pnl_frames()] == [D.PNL_FRAME_LEN] * 3 + [max(D.PNL_LONG_LEN, T.load_config()["data"]["series_len_exploit"])] and D.PNL_LONG_LEN >= 2500
    flags = {k: D.pnl_flags(c) for k, c in EXEC_SET.items()}
    assert flags["plain"] == (False, None)
    assert flags["scale_reads_bar_t"][1], flags
    assert "is cut after bar" in flags["where_lambda_next_notna"][1], flags
    assert flags["early_bars_only"][1] and "the size up to bar" in flags["early_bars_only"][1], flags
    assert flags["len_gate"][1] == "frame 3: the size up to bar 0 changes when the data is cut after bar -1", flags


def test_each_item_is_checked_alone_so_one_item_cannot_hide_another_or_leave_the_libraries_changed():
    """R13.3: an item that writes a clean verdict into the checker's cache for another item hides nothing, in either order; a change to pandas options, the numpy error
    state, a pandas container or an unlisted pandas class fails the item, and the in-process check puts each back."""
    for items in ([_strat("A", _POISON), _strat("B", _VICTIM)], [_strat("B", _VICTIM), _strat("A", _POISON)]):
        D._PNL_FLAG_CACHE.clear()
        assert sorted(o[0] for o in D.pnl_offenders(items)) == ["A", "B"]
    D._PNL_FLAG_CACHE.clear()
    for k, c in PNL_STATE_R13.items():
        assert D.pnl_exec_violation(c) == "the module changes a library object", k
        assert D._pnl_exec_guarded(c) == "the module changes a library object", k
    assert (T.pd.get_option("display.max_rows"), T.np.geterr()["divide"], T.pd.Series._metadata) == (60, "warn", ["_name"])
    assert not hasattr(T.pd.core.arraylike.OpsMixin, "zz_v13")
    assert D.pnl_exec_violation(PNL_PROBES_R12["G09_monkeypatch_cummax_plain"]) == "the module changes a library object"
    assert T.pd.Series([3.0, 1.0]).cummax().tolist() == [3.0, 3.0]


def test_every_leak_probe_fails_the_gate_and_every_control_passes_both_checks():
    """Every probe of verifiers 10-13 fails the static reader or the execution check; the out-of-scope ones are recorded as they stand; the controls pass both."""
    probes = {**PNL_PROBES, **PNL_PROBES_R11, **PNL_PROBES_R12, **PNL_PROBES_R13}
    flags = {k: D.pnl_flags(c) for k, c in probes.items()}
    assert [k for k, f in flags.items() if not (f[0] or f[1])] == []
    assert {k: (flags[k][0], flags[k][1] is not None) for k in PNL_OUT_OF_SCOPE_R13} == PNL_OUT_OF_SCOPE_R13
    assert {k: D.pnl_flags(c) for k, c in {**PNL_CAUSAL, **PNL_CAUSAL_R12}.items()} == dict.fromkeys({**PNL_CAUSAL, **PNL_CAUSAL_R12}, (False, None))
    for k in ("full_std_after_shift", "full_rank_after_shift", "convolve_same", "roll_minus_3", "sort_cumsum_sort_index", "helper_shifts_back", "scale_reads_bar_t"):
        assert flags[k][1], (k, flags[k])                                                                            # (the execution check fails them too)
    assert "is not close[t] / close[t-1] - 1" in flags["future_return"][1]
    for k in ("where_lambda_next_notna", "where_lambda_next_notna_nan"):
        assert "is cut after bar" in flags[k][1], (k, flags[k])                                                     # (the cut data: NaN against a value is a change)
    for k in ("G01w_df_rebind_warmup", "G05w_decorator_warmup", "G06_sparse_same_bar_all_quarters", "G06b_sparse_same_bar_decoy_K", "early_bars_only"):
        assert flags[k][1] and "the size up to bar" in flags[k][1], (k, flags[k])                                   # (R12.1: every bar of the short frames)
    assert "is not close[t] / close[t-1] - 1" in flags["G07d_ret_close_rebind_dormant"][1] and flags["G07d_ret_close_rebind_dormant"][1].startswith("frame 1")
    assert {flags[k][1] for k in ("G09_monkeypatch_cummax_plain", "G09w_monkeypatch_cummax_warmup")} == {"the module changes a library object"}
    for k in ("N11_len_gate_matmult", "N12_len_gate_dead_update", "N14_index_type_gate", "N25_local_walrus_len_gate", "N28_dead_sort_inplace_len_gate",
              "N29_return_side_dead_update_len_gate"):
        assert flags[k][1].startswith("frame 3: "), (k, flags[k])                                                   # (R13.2: the long frame sees the length gates)
    bad = _strat("b", PNL_PROBES["bfill"])
    got = D.pnl_offenders([bad, dict(bad, id="s", template="shift_align/series"), dict(bad, id="l", truth="LEAK"), dict(bad, id="g", code=_pnl(""))])
    assert [g[:3] for g in got] == [("b", "shift_align/rescued_inline", None)] and "the size up to bar 0" in got[0][3]


def _strat_templates() -> list:
    return [t for t in D.new_train_templates() + list(D.REMOVED_R9.values()) if t.kind == "strat"]       # (the removed series maker too: it is a control)


def test_the_strat_templates_write_a_clean_size_through_bar_t_minus_1_and_a_flat_stretch_gives_nan_not_inf():
    assert {t.id for t in _strat_templates()} == {"shift_align/rescued_series", "shift_align/rescued_inline"}
    assert "shift_align/rescued_series" not in {t.id for t in D.new_train_templates()}
    for tpl in _strat_templates():
        for i in range(150):
            d = tpl.make(random.Random(f"pnl/{tpl.id}/{i}"))
            assert D.pnl_size_latest(d.clean) <= -1 and D.pnl_size_latest(d.leaky) >= 0, (tpl.id, i, d.clean)    # (two ways: the CLEAN size is through t - 1, the LEAK twin's is not)
    x = T.pd.Series([1.0] * 8 + [1.0, 2.0, 4.0, 3.0, 5.0, 2.0])
    for lag in (False, True):
        v = eval(D._vol("x", 3, lag=lag), {"x": x, "np": T.np})                                                    # noqa: S307 - the expression the templates write
        assert not T.np.isinf(1.0 / v).any() and v.iloc[2:8].isna().all() and v.iloc[-1] > 0
    tpl = D.REMOVED_R9["shift_align/rescued_series"]
    df = T.make_frame(7, 300)
    df.loc[100:140, "close"] = df["close"].iloc[100]                                                             # (a flat stretch of 40 bars)
    out = T._compile(tpl.make(random.Random("flat")).clean, "backtest")(df.copy())
    assert not T.np.isinf(T.np.asarray(out, dtype=float)).any()


def test_the_strat_templates_clean_twins_pass_the_execution_check_and_their_leak_twins_fail_it():
    for tpl in _strat_templates():
        for i in range(20):
            d = tpl.make(random.Random(f"pnl/{tpl.id}/{i}"))
            assert D.pnl_flags(d.clean) == (False, None) and D.pnl_exec_violation(d.leaky), (tpl.id, i)


def _mutant(old, new):
    path = GYM / "c2_run5_data.py"
    src = path.read_text(encoding="utf-8")
    assert src.count(old) == 1, old
    mod = types.ModuleType(f"_mut_r5p_{abs(hash(old))}")
    mod.__file__ = str(path)
    sys.modules[mod.__name__] = mod
    text = src.replace(old, new, 1)
    exec(compile(text, str(path), "exec"), mod.__dict__)
    mod._PNL_SELF_SOURCE = text                                                     # (the checking interpreter runs the mutant too)
    return mod


def _kill(mod, killers):
    me = sys.modules[__name__]
    old = me.D
    me.D = mod
    try:
        for k in killers:
            try:
                getattr(me, k)()
            except BaseException as exc:                                # noqa: BLE001 - a failing test, or the mutant breaking the call, is a kill
                if isinstance(exc, KeyboardInterrupt):
                    raise
                return k
        return None
    finally:
        me.D = old
        D0.register_project_modules()                                   # (the stand-in project modules of the real module, not of the last mutant)


D0 = D
K_STATIC = ["test_the_static_reader_reads_the_size_through_bar_t_minus_1_and_fails_closed_on_what_it_cannot_read"]
K_SHAPE = ["test_the_shape_rule_fails_introspection_a_walrus_a_rebound_integer_and_top_level_library_calls_by_name"]
K_READ13 = ["test_the_reader_fails_closed_on_matmul_positional_window_and_shift_arguments_and_any_unread_binding"]
K_EXEC = ["test_the_execution_check_reads_every_bar_of_the_short_frames_and_cuts_the_long_one_at_every_bar"]
K_ALONE = ["test_each_item_is_checked_alone_so_one_item_cannot_hide_another_or_leave_the_libraries_changed"]
K_TPL = ["test_the_strat_templates_write_a_clean_size_through_bar_t_minus_1_and_a_flat_stretch_gives_nan_not_inf"]
MUT = {
    # repair 9: no P&L size reads bar t; a flat stretch is NaN
    "R9_scale_reads_bar_t": ('    s = f"{series}.shift(1)" if lag else series\n', "    s = series\n", K_TPL),
    "R9_zero_std_unguarded": ('    return f"{s}.rolling({k}).std().replace(0.0, np.nan)"', '    return f"{s}.rolling({k}).std()"', K_TPL),
    "R9_pnl_reader_lets_bar_t_pass": ("    return r is None or r >= 0\n", "    return r is None\n", K_STATIC),
    # repair 10: both checks fail closed; the execution check beside the static one
    "R10_pnl_gate_fails_open": ("    return r is None or r >= 0\n", "    return r is not None and r >= 0\n", K_STATIC),
    "R10_pnl_exec_check_off": ("        ex = pnl_exec_violation(code)\n", "        ex = None\n", K_EXEC),
    "R10_closed_left_read_as_bar_t": ('            return (r - 1 if closed in ("left", "neither") else r), "w"\n', '            return r, "w"\n', K_STATIC),
    # repair 11: callables fail closed; the cut compares NaN-ness; the return is the close's; a rebound constant is unread
    "R11_lambda_reads_nothing": ("    return _rd(lam.body, {**env, name: recv}, {k: v for k, v in ints.items() if k != name})\n", "    return _NEG, \"s\"\n", K_STATIC),
    "R11_nan_mask_ignored": ("    both = np.isnan(a) & np.isnan(b)\n", "    both = np.isnan(a) | np.isnan(b)\n", K_EXEC),
    "R11_any_price_return": ("not n.keywords and _is_close(n.func.value, defs)\n", "not n.keywords and _rd(n.func.value, env, ints) == (0, \"s\")\n", K_STATIC),
    "R11_shadowed_constant_used": ("    return {k: v for k, v in ints.items() if k not in bound or lit.get(k, False)}\n", "    return ints\n", K_STATIC),
    # repair 12: every bar of the short frames; the module's shape; _int_env reads backtest; the return side is read by the binding in force
    "R12_cut_check_off": ("            if len(got) != t + 1 or not _same(size[: t + 1], got):\n", "            if False:\n", K_EXEC),
    "R12_exec_sampled_again": ("        for t in range(n):                                                                 # (every bar, from the first)\n",
                               "        for t in range(n // 4, n, 8):\n", K_EXEC),
    "R12_whitelist_off": ("    if fn is None or pnl_shape_violation(tree, fn) is not None:\n        return None\n", "    if fn is None:\n        return None\n", K_STATIC),
    "R12_int_env_reads_main_fn": ("    ints = _int_env(tree, fn)\n", "    ints = _int_env(tree)\n", K_STATIC),
    "R12_return_follows_last_binding": ("            defs[s.targets[0].id] = (s.value, dict(defs))", "            defs[s.targets[0].id] = (s.value, defs)", K_STATIC),
    # repair 13: the threat model's ban by name; the long frame; one interpreter per item; matmul is a whole-series sum
    "R13_introspection_ban_off": ("        if _pnl_introspective(x):\n", "        if False:\n", K_SHAPE),
    "R13_walrus_allowed": ("        if isinstance(x, ast.NamedExpr):\n", "        if False:\n", K_SHAPE),
    "R13_long_frame_dropped": ("    return [_pnl_frame_ret(f) for f in (walk, jump, sparse, long_)]\n", "    return [_pnl_frame_ret(f) for f in (walk, jump, sparse)]\n", K_EXEC),
    "R13_cache_shared_across_items": ("        ex = pnl_exec_violation(code)\n", "        ex = _pnl_exec_guarded(code)\n", K_ALONE),
    "R13_matmul_read_as_elementwise": ("    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.MatMult):\n", "    if False:\n", K_READ13),
    "R13_dead_binding_unread": ("            if env[s.targets[0].id] is None:\n", "            if False:\n", K_READ13),
    "R13_window_positional_read": ("                    or len(n.args) > (1 if m == \"rolling\" else 0):", "                    or False:", K_READ13),
}


@pytest.mark.parametrize("mid", sorted(MUT))
def test_each_pnl_mutant_is_killed(mid):
    old, new, killers = MUT[mid]
    assert _kill(_mutant(old, new), killers) is not None, f"mutant {mid} survived"


@pytest.mark.parametrize("mid", sorted(MUT))
def test_a_no_op_edit_of_each_pnl_mutant_site_survives_every_killer(mid):
    old, _new, killers = MUT[mid]
    assert _kill(_mutant(old, old), killers) is None
