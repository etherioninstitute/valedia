"""The run-5 data of C2: Train, Dev, the C1 replay, the C1-dev slice, meta.scope, the twin links, one reproducible build.

    python c2_run5_data.py --out-dir <dir> [--seed N]     # train.jsonl, dev.jsonl, replay.jsonl, c1_dev.jsonl, manifest.json

It extends the generator of `c2_tasks.py` and changes none of it: every family function here is new, and the items are drawn by the same
`build_template_split` the sealed held-out set is drawn by (the same per-family random stream, template rotation, style, decoration, comment-blind
duplicate guard, run-1 exclusion, executed truth of both twins), over new split assignments. The drawing plumbing of `c2_tasks.py` is read, never written.

Composition (the frozen blocklist `RUN5_BLOCKLIST.md` sections 1-3 names every family; no other family is used):
  * Train: 31 leak families (the 20 original, the 8 moved from run 4's held-out set, `asof_merge_direction`, `expanding_vs_full_pipe`, `index_expr_slice`),
    2200 pairs, strictly 50/50; the `visible_*` families together are under 12% of them; about 65% of the pairs are AST-minimal twins whose CLEAN item holds a
    locally suspicious operation that the code around it makes causal (a "rescued" CLEAN, paired with a LEAK that corrupts the rescue in one place), the rest are
    structural rewrites; the lag / window / anchor shapes lean to rescued twins. 11 UNCLEAR families, 1100 items (20.0% of the items).
  * Dev: 10 leak families (the 8 original at 45 pairs, `self_join_key_offset` and `resample_closed_label` at 70), 500 pairs; 4 UNCLEAR families, 250 items.
    Dev-Hard5 = label_rolling, visible_callable, qcut_bucket, self_join_key_offset, resample_closed_label.
  * Every C2 item carries `meta.scope` in row / win / grp / glob; the twins of a pair share it. LEAK and CLEAN items never carry `meta.miss`.
  * The C1 replay is C1's train mix as run 4 had it (`c2_tasks.replay_items`); the C1-dev slice is C1's in-distribution Call-1 eval slice (slice a), apart from C1's held-out
    Call-1 slice (b) by construction (a = no held-out class, no eval-only frame; b = the others) and by an id check.
Same seed and same code give byte-identical files (the manifest holds each file's sha256). The seed is `RUN5_SEED`, fixed here; nothing is read from git.

UNCLEAR items whose missing fact lives in a project module (`<root>.params`, `<root>.runtime`, `<root>.helpers` for the roots labkit, alphalab, quantkit) are executed
with a small stand-in for that module, registered below under `sys.modules`: it answers the one name the snippet reads from the completion's constants, so the repo's own
detector can run both completions. A share of the decidable items shows the same imports on a line no output depends on (`_with_project_decoy`). Importing this file
registers the stand-ins; nothing outside this file imports or needs those names.
"""
from __future__ import annotations

import argparse
import ast
import builtins
import copy
import difflib
import hashlib
import importlib.util
import json
import random
import re
import subprocess
import sys
import types
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
GENERATOR_VERSION = "c2-run5-data-1"
RUN5_SEED = int(hashlib.sha256(b"c2-run5-data-v1").hexdigest()[:8], 16)
FALLBACK_SEED = int(hashlib.sha256(b"c2-run5-data-v1").hexdigest()[8:16], 16)


def _load_sibling(name: str):
    spec = importlib.util.spec_from_file_location(f"_gym_c2r5d_{name}", HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


T = _load_sibling("c2_tasks")
Template, Draw, UDraw = T.Template, T.Draw, T.UDraw

# ------------------------------------------------------------------------------------------------------ the family lists

MOVED_TO_TRAIN = ("anchor_last", "window_then_shift", "mask_then_agg", "roll_wrap", "zero_phase_filter", "visible_default_arg", "visible_partial", "lagged_helper_net")
NEW_TRAIN = ("asof_merge_direction", "expanding_vs_full_pipe", "index_expr_slice")
TRAIN_FAMILIES5 = tuple(T.TRAIN_FAMILIES) + MOVED_TO_TRAIN + NEW_TRAIN
VISIBLE5 = ("visible_helper", "visible_setting", "visible_dataclass", "visible_classattr", "visible_dictentry", "visible_default_arg", "visible_partial")
DEV_FAMILIES5 = tuple(T.DEV_FAMILIES) + ("self_join_key_offset", "resample_closed_label")
DEV_HARD5 = ("label_rolling", "visible_callable", "qcut_bucket", "self_join_key_offset", "resample_closed_label")
OMITTED = ("omitted_env_setting", "omitted_classattr_base", "omitted_dict_override", "omitted_helper_source")
TRAIN_UNCLEAR5 = tuple(T.TRAIN_UNCLEAR) + ("unclear_default_arg",) + OMITTED
DEV_UNCLEAR5 = tuple(T.DEV_UNCLEAR) + ("unclear_partial", "unclear_sort_key")

TRAIN_PAIRS = {"shift_align": 80, "full_sample_scale": 80, "bfill": 70, "event_knowledge": 100, "fill_close_open": 70, "centered_window": 90, "reversed_pass": 80,
               "future_shift_feature": 86, "group_aggregate": 80, "index_gather": 80, "visible_helper": 38, "full_sample_rank": 70, "convolution_same": 70,
               "visible_setting": 36, "shift_chain_cancel": 80, "dataflow_shift": 80, "reverse_in_function": 80, "visible_dataclass": 36, "visible_classattr": 36,
               "visible_dictentry": 36, "anchor_last": 98, "window_then_shift": 98, "mask_then_agg": 80, "roll_wrap": 70, "zero_phase_filter": 70,
               "visible_default_arg": 38, "visible_partial": 38, "asof_merge_direction": 80, "expanding_vs_full_pipe": 80, "index_expr_slice": 100,
               "lagged_helper_net": 70}
TRAIN_UNCLEAR_ITEMS = {"unclear_timestamp": 50, "unclear_series_lag": 50, "unclear_helper_smooth": 100, "unclear_helper_scale": 100, "unclear_setting": 120,
                       "unclear_binding": 160, "unclear_default_arg": 120, "omitted_env_setting": 100, "omitted_classattr_base": 100, "omitted_dict_override": 100,
                       "omitted_helper_source": 100}
DEV_PAIRS = {"sort_then_cumulate": 45, "slice_peek": 45, "label_rolling": 45, "visible_config": 45, "visible_callable": 45, "gradient_central": 45, "cumulative_share": 45,
             "qcut_bucket": 45, "self_join_key_offset": 70, "resample_closed_label": 70}
DEV_UNCLEAR_ITEMS = {"unclear_config_object": 75, "unclear_callable_argument": 75, "unclear_partial": 76, "unclear_sort_key": 24}
# (unclear_sort_key was 63: every one of its items sorts by `sort_values` and restores with `sort_index`, which only 45 decidable Dev items (sort_then_cumulate) write, so those
#  run-5 words had P(UNCLEAR) 0.58 in Dev; 24 items put them under R4's 0.35 cap with no new spelling. Lead's ruling (a), repair 4.)
DEV_QUOTA_NOTE = {"unclear_sort_key": {"was": 63, "now": 24, "why": "its sort_values / sort_index words had P(UNCLEAR) 0.58 in Dev (63 items against 45 decidable sort_then_cumulate "
                                       "items); 24 items put them under R4's 0.35 cap with no new spelling (lead's ruling (a), repair 4); the other three kinds take the 39 items"}}
# the share of each family's draws that go to its rescued templates (the lag / window / anchor shapes lean to them)
RESCUE_SHARE = {"shift_align": 0.95, "full_sample_scale": 0.9, "bfill": 0.95, "event_knowledge": 0.9, "fill_close_open": 0.9, "centered_window": 0.95, "reversed_pass": 0.0,
                "future_shift_feature": 0.95, "group_aggregate": 0.0, "index_gather": 0.95, "full_sample_rank": 0.0, "convolution_same": 0.9, "shift_chain_cancel": 0.95,
                "dataflow_shift": 0.95, "reverse_in_function": 0.0, "anchor_last": 0.95, "window_then_shift": 1.0, "mask_then_agg": 0.9, "roll_wrap": 0.9,
                "zero_phase_filter": 0.9, "asof_merge_direction": 0.0, "expanding_vs_full_pipe": 0.9, "index_expr_slice": 1.0, "lagged_helper_net": 0.9}
TRAIN_RESCUED_SHARE = 0.65                                   # the ruling's mix: about 65% rescued-CLEAN / corrupted-LEAK twins
VISIBLE_CAP = 0.12                                           # the `visible_*` train families together, at most this share of the train pairs

# ------------------------------------------------------------------------------------------------------ the project-module stand-ins


def _snippet_ns() -> dict:
    """The namespace of the snippet being run: the nearest caller frame whose module is the snippet (it is looked up when the snippet imports a name, creates a class,
    or calls an imported function, and the repo's `_compile` has taken the snippet out of `sys.modules` by the time the detector calls it)."""
    frame = sys._getframe(1)
    for _ in range(40):
        if frame is None:
            break
        if frame.f_globals.get("__name__") == "c2_snippet":
            return frame.f_globals
        frame = frame.f_back
    return {}


class _InheritingBase:
    """`labkit.params.BaseParams`: a base class whose subclasses receive, as class attributes, the constants the completion stands for (`_INHERITED`), unless they set them."""

    def __init_subclass__(cls, **kw):
        super().__init_subclass__(**kw)
        for k, v in _snippet_ns().get("_INHERITED", {}).items():
            if k not in cls.__dict__:
                setattr(cls, k, v)


class _Lenient(dict):
    """What `load_yaml` hands back to a snippet that is not an UNCLEAR item (a decoy read): any key is there, and holds 0."""

    def __missing__(self, key):
        return 0


def _runtime_attr(name: str):
    """The stand-in `runtime` module: an UNCLEAR item's completion gives `_RUNTIME` ({"env": {...}} or {"yaml": {...}}); a decidable item that only shows a decoy read of the
    module gets 0 / False / an any-key mapping back (its output never depends on it)."""
    if name == "env_int":
        return lambda key: int(_snippet_ns().get("_RUNTIME", {"env": {key: 0}})["env"][key])
    if name == "env_flag":
        return lambda key: str(_snippet_ns().get("_RUNTIME", {"env": {key: 0}})["env"][key]).lower() in ("1", "true", "yes")
    if name == "load_yaml":
        return lambda path: dict(_snippet_ns()["_RUNTIME"]["yaml"]) if "_RUNTIME" in _snippet_ns() else _Lenient()
    raise AttributeError(name)


def _helpers_attr(name: str):
    if name == "smooth":
        return lambda x, w: T._Lib(_snippet_ns()["_HELPER_MODE"]).smooth(x, w)
    if name == "scale":
        return lambda x: T._Lib(_snippet_ns()["_HELPER_MODE"]).scale(x)
    raise AttributeError(name)


def _params_attr(name: str):
    if name == "BaseParams":
        return _InheritingBase
    if name in ("BASE_SETTINGS", "DEFAULTS", "BASE_CFG"):
        return dict(_snippet_ns().get("_BASE", {}))
    raise AttributeError(name)


class _Stub(types.ModuleType):
    def __init__(self, name: str, resolve):
        super().__init__(name)
        self._resolve = resolve

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        return self._resolve(name)


PROJECT_ROOTS = ("labkit", "alphalab", "quantkit")
_SUBMODULES = {"params": _params_attr, "runtime": _runtime_attr, "helpers": _helpers_attr}


def register_project_modules() -> None:
    """The stand-in project packages `labkit`, `alphalab`, `quantkit` (each with `params`, `runtime`, `helpers`) in sys.modules."""
    for root in PROJECT_ROOTS:
        pkg = types.ModuleType(root)
        pkg.__path__ = []
        sys.modules[root] = pkg
        for sub, resolve in _SUBMODULES.items():
            mod = _Stub(f"{root}.{sub}", resolve)
            sys.modules[mod.__name__] = mod
            setattr(pkg, sub, mod)


register_project_modules()


# ------------------------------------------------------------------------------------------------------ small helpers

_COLS = ("close", "volume", "ret")
_TR_SHIFT_NAMES, _TR_WIN_NAMES = T._TR_SHIFT_NAMES, T._TR_WIN_NAMES
_NAMED_P = T._NAMED_P


def _named(rng, value, names, used=()):
    """(token, head): the value written out, or (in `_NAMED_P` of the draws) a module constant defined in view (`LAG_BARS = 2`) that the line then reads."""
    if rng.random() < _NAMED_P:
        nm = rng.choice([n for n in names if n not in used])
        return nm, f"{nm} = {value}\n\n\n"
    return str(value), ""


def _w(rng) -> str:
    return rng.choice(("3", "5", "8", "13"))


M1_P_UP = 0.7                                      # (repairs 7-8: every run-5 template that draws a lead and a gap puts its CLEAN twin past the boundary, the gap MORE than the
                                                   # least clean one, in 70% of the draws; it was 20%, and 80% of the CLEAN twins sat exactly on the boundary, lag == lead)
M1_P_FAR = 0.7                                     # (repair 8: where the boundary twin is the LEAK one, a strict rule with a 1-bar margin, the LEAK twin is a bar further off in 70%)
M1_SURPLUS = (1, 2, 3)                             # (repair 9: a CLEAN twin past the boundary is 1 to 3 bars past it, evenly (as far as a lead of 1 bar allows): with a surplus of 1 only,
                                                   # "gap - lead in {0, 1}: CLEAN" could not be told from the true rule "gap >= lead")


M1_ECHO_P = 0.5                                    # (repairs 7-8: the chance that a shared, live third constant, a window, a slice width or a warm-up, is a pivot integer of the pair:
                                                   # the LEAK twin's or the CLEAN twin's, a coin per pair, so that it equals a lead or gap of either twin equally often)

_LG_LOG: list = []                                 # (the offsets `_lead_gap` drew and the constant `_echo` chose for the draw being made: `_recorded` puts them into its meta)
_ECHO_LOG: list = []


def _echo(rng, leak_int: int, clean_int: int, pool: tuple) -> int:
    """A shared third constant (a window, a slice width, a warm-up): with chance M1_ECHO_P a pivot integer of the pair, the LEAK twin's or the CLEAN twin's by a coin
    (when it is 2 or more), else one of `pool`."""
    hit = rng.random() < M1_ECHO_P
    side = rng.random() < 0.5
    pick = rng.choice(pool)
    want = leak_int if side else clean_int
    out = want if hit and want >= 2 else pick
    _ECHO_LOG.append(out)
    return out


def _lead_gap(rng, hi: int = 12, margin: int = 1, strict: bool = False, allow_lead: bool = True, lo: int = 1, p_up: float | None = None, p_far: float = 0.2) -> tuple:
    """(lead leak, gap leak, lead clean, gap clean): the constants of a pair whose truth is "the gap that takes the value back is at least the lead that brought it ahead"
    (`gap >= lead`, or `gap > lead` when `strict`). Exactly one of the two constants differs between the twins, and which one it is is a coin: the gap is short in the LEAK twin, or
    the lead is long in it. A given constant then stands on the pivot line of both truths, so that no integer of the line (the last, the first, the largest) tells them apart.
    No constant is 0: the smallest base is the one whose short gap is still 1 bar (a gap of 0 would be written as a no-op: `.shift(0)`, `+ 0`, `rolling(0 + 1)`).
    `p_up` (default M1_P_UP) is the chance that the CLEAN twin is past the boundary (the least clean gap) rather than on it, by a surplus drawn from M1_SURPLUS; `p_far` the
    chance that the LEAK twin is a bar further from it than `margin`. The drawn offsets are logged for the draw's meta (`_recorded`; the boundary gates of repairs 8-9 read them,
    and `written_offsets` reads the same numbers back from the code)."""
    need = 1 if strict else 0
    b = rng.randint(max(lo, margin + 2 - need), hi)
    m = margin + (1 if rng.random() < p_far else 0)
    up = rng.choice(M1_SURPLUS) if rng.random() < (M1_P_UP if p_up is None else p_up) else 0
    if allow_lead and rng.random() < 0.5:
        out = b + m, b + need, max(1, b - up), b + need                          # the lead is long (LEAK) or at most the gap (CLEAN)
    else:
        out = b, max(0, b + need - m), b, b + need + up                          # the gap is short (LEAK) or long enough (CLEAN)
    _LG_LOG.append({"need": need, "leak": out[:2], "clean": out[2:]})
    return out


def _relog(leak: tuple, clean: tuple, need: int = 0) -> None:
    """The offsets of the draw being made as its code is written, in place of the ones `_lead_gap` logged, for a form that writes them otherwise (repair 9)."""
    _LG_LOG[-1] = {"need": need, "leak": tuple(leak), "clean": tuple(clean)}


def _vol(series: str, k: int, lag: bool = False) -> str:
    """The trailing volatility of `series` over `k` bars (NaN until `k` bars are in), NaN (not inf once divided by) on a flat stretch whose std is 0 (repair 9). `lag`: through
    the bar before, for a P&L, where the size of the position held over bar t may not read bar t's return (repair 9). (No `min_periods=2`: a constant 2 on a line of every
    item met the small pivot integers of `shift_align/rescued_inline`, M1.)"""
    s = f"{series}.shift(1)" if lag else series
    return f"{s}.rolling({k}).std().replace(0.0, np.nan)"


def _feature_body(rng, head: str, col: str, ret: str = "out.to_frame('out')", post: str = "") -> str:
    return f"{head}{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    @P@\n{post}    return {ret}"


def _pair_maker(fn, *, cols=_COLS, rescued: bool = True):
    """A template maker over a pair function `fn(rng) -> (leaky expression, clean expression, module-level head)` of one `out = ...` line over `x`. `rescued` marks the
    pair as a rescued-CLEAN / corrupted-LEAK one: the CLEAN twin holds a locally suspicious operation that the code around it makes causal (a negative shift, `center=True`,
    a reversal, an `.iloc[-1]`, `np.roll`, `filtfilt`, `transform('last')`, an index sum ...), and the LEAK twin is the same line with that one rescuing token corrupted."""
    def make(rng, _unused=None) -> Draw:
        col = rng.choice(cols)
        leak_e, clean_e, head, *post = fn(rng)
        return T._two(T._indent_decoy(_feature_body(rng, head, col, post="".join(post))), "out = " + leak_e, "out = " + clean_e, {"rescued": rescued}, rng)
    return make


def _recorded(make):
    """`make`, with the offsets its `_lead_gap` drew and the constant its `_echo` chose put into the draw's meta (`offsets`, `echo`) for the gates of repair 8; the
    writer drops both keys (`GEN_META`), so no data file holds them (they would give the truth away)."""
    def g(rng, *a):
        _LG_LOG.clear()
        _ECHO_LOG.clear()
        d = make(rng, *a)
        if isinstance(d, Draw) and len(_LG_LOG) == 1:
            d.meta = dict(d.meta, offsets=_LG_LOG[0], **({"echo": _ECHO_LOG[0]} if len(_ECHO_LOG) == 1 else {}))
        return d
    if getattr(make, "indexed", False):
        g.indexed = True
    return g


GEN_META = ("offsets", "echo")


def _tpl(family: str, name: str, make, kind: str = "feature") -> Template:
    return Template(f"{family}/{name}", family, kind, _recorded(make))


def _spread(structural: list, rescued: list, share: float) -> list:
    """A template rotation that gives the rescued templates about `share` of the draws and the structural ones the rest, interleaved evenly (`build_template_split`
    rotates `templates[tries % len]`); a template listed twice is drawn twice as often."""
    if not rescued:
        return list(structural)
    if share >= 1.0 or not structural:
        return list(rescued)
    n_s = len(structural)
    total = max(round(n_s / (1.0 - share)), n_s + len(rescued))
    n_r = total - n_s
    out, ri, si = [], 0, 0
    for k in range(total):
        due_r = ((k + 1) * n_r) // total - (k * n_r) // total          # (Bresenham: one rescued slot where the running share crosses a whole number)
        if due_r and ri < n_r:
            out.append(rescued[ri % len(rescued)])
            ri += 1
        else:
            out.append(structural[si % n_s])
            si += 1
    return out


# ------------------------------------------------------------------------------------------------------ rescued pairs of the feature families (train)

def _p_full_sample_scale(rng):
    form = rng.choice(("mean", "std", "max", "min", "median", "quantile"))
    q = rng.choice(("0.8", "0.9", "0.95"))
    pre = "x.expanding().apply(lambda w: "
    if form == "mean":
        return pre + "(w[-1] - x.mean()) / (w.std() + 1e-9), raw=True)", pre + "(w[-1] - w.mean()) / (w.std() + 1e-9), raw=True)", ""
    if form == "std":
        return pre + "(w[-1] - w.mean()) / (x.std() + 1e-9), raw=True)", pre + "(w[-1] - w.mean()) / (w.std() + 1e-9), raw=True)", ""
    if form in ("max", "min"):
        return pre + f"w[-1] / np.{form}(x), raw=True)", pre + f"w[-1] / np.{form}(w), raw=True)", ""
    if form == "median":
        return pre + "float(w[-1] > np.median(x)), raw=True)", pre + "float(w[-1] > np.median(w)), raw=True)", ""
    return pre + f"min(w[-1], np.quantile(x, {q})), raw=True)", pre + f"min(w[-1], np.quantile(w, {q})), raw=True)", ""


def _p_centered_window(rng):
    ll, gl, lc, gc = _lead_gap(rng, 12)                                     # the lead is the half window, the gap the shift
    stat = rng.choice(("mean", "max", "min", "sum", "median"))
    lam = rng.random() < 0.5

    def e(h, s):
        agg = f".apply(lambda v: np.nan{stat}(v), raw=True)" if lam else f".{stat}()"
        return f"x.rolling({2 * h + 1}, center=True){agg}.shift({s})"
    return e(ll, gl), e(lc, gc), ""


_FUTURE_FORMS = ("(x.shift(-{L}) - x).shift({G})", "np.sign(x.shift(-{L}) - x).shift({G})", "(x - x.shift(-{L})).clip(-1.0, 1.0).shift({G})", "(x.shift(-{L}) - x).abs().shift({G})",
                 "(x.shift(-{L}) > x).astype(float).shift({G})")                       # (no ratio or log of the lead: that is the forward-return label of Dev's label_rolling)


def _p_future_shift(rng):
    named = rng.random() < _NAMED_P                                          # a named lead is a line of the head both twins share: only the gap differs then
    ll, gl, lc, gc = _lead_gap(rng, 18, allow_lead=not named, p_up=M1_P_UP)
    form = rng.choice(_FUTURE_FORMS)
    # (M1, repairs 7-8: the signal is scaled by the trailing volatility of the bar over a window that is, by a coin, a pivot integer of either twin)
    post = f"    out = out / {_vol('x', _echo(rng, ll if ll != lc else gl, lc if ll != lc else gc, (5, 10, 20)))}\n"
    if named:
        nm = rng.choice(_TR_SHIFT_NAMES)
        return form.format(L=nm, G=gl), form.format(L=nm, G=gc), f"{nm} = {ll}\n\n\n", post
    return form.format(L=ll, G=gl), form.format(L=lc, G=gc), "", post


_WIDTH_NAMES = ("width", "block", "period", "size")


def _group_pair(rng) -> tuple:
    """(width leak, gap leak, width clean, gap clean) of a group aggregate read back by a shift: clean when the gap is at least the width (the group is over by then). The leaky gap
    is under half the width (and at least 1 bar), so that the group still runs ahead of the bar at the detector's check points; one of the two numbers differs between the twins, by a coin."""
    if rng.random() < 0.5:
        w = rng.randint(4, 24)
        return w, rng.randint(1, w // 2 - 1), w, w + (1 if rng.random() < 0.2 else 0)                # (a gap of at least 1: no `.shift(0)`)
    g = rng.randint(3, 12)
    return 2 * g + rng.randint(2, 4), g, max(3, g - (1 if rng.random() < 0.2 else 0)), g


def _grp_make(fam: str):
    """group_aggregate / anchor_last: a group aggregate (the mean, the max, the sum, the last value) of a series grouped on `ts // width`, taken back by `gap` bars. The width is
    a constant of its own line, the shift is in the line that uses it; the pair differs in one of the two."""
    def make(rng, _unused=None) -> Draw:
        agg = fam == "group_aggregate"
        col = rng.choice(_COLS if agg else ("close", "volume"))
        wl, gl, wc, gc = _group_pair(rng)
        nm = rng.choice(_WIDTH_NAMES)
        key = f"x.groupby(df['ts'] // {nm})"
        if agg:
            form = rng.choice(("mean", "max", "sum", "rel", "last_first"))

            def out(s):
                if form == "rel":
                    return f"out = x - {key}.transform('mean').shift({s})"
                return f"out = {key}.transform('{form}').shift({s})"
        else:
            form = rng.choice(_AN_FORMS)
            op = "/" if "ratio" in form else "-"
            t = "transform('last')" if form in ("ratio", "diff") else "transform(lambda s: s.iloc[-1])"

            def out(s):
                return f"out = x {op} {key}.{t}.shift({s})"
        if agg and form == "last_first":
            line_a, lp, cp = f"{nm} = {wl}", f"out = {key}.transform('last')", f"out = {key}.transform('first')"
            body = f"{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n    {line_a}\n@D@\n    @P@\n    return out.to_frame('out')"
        elif wl != wc:
            lp, cp = f"{nm} = {wl}", f"{nm} = {wc}"
            body = f"{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n    @P@\n@D@\n    {out(gl)}\n    return out.to_frame('out')"
        else:
            lp, cp = out(gl), out(gc)
            body = f"{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n    {nm} = {wl}\n@D@\n    @P@\n    return out.to_frame('out')"
        return T._two(T._indent_decoy(body), lp, cp, {"rescued": True}, rng)
    return make


_KERNELS = ("np.hamming({w})", "np.ones({w})", "np.kaiser({w}, 4)")                  # (kernels whose end weights are not zero: the support is the whole width)


def _p_convolution(rng):
    ll, gl, lc, gc = _lead_gap(rng, 12)                                      # the lead is the half kernel
    kern = rng.choice(_KERNELS)

    def e(h, s):
        return f"pd.Series(np.convolve(x.fillna(0.0).to_numpy(), {kern.format(w=2 * h + 1)}, mode='same'), index=x.index).shift({s})"
    return e(ll, gl), e(lc, gc), ""


_CANCEL_FORMS = ("x.shift(-{L}).fillna(0.0).rolling({G} + 1).apply(lambda v: v[0], raw=True)", "x.shift(-{L}).fillna(0.0).rolling({G} + 1).apply(lambda v: v.iloc[0])",
                 "x.shift(-{L}).fillna(0.0).abs().rolling({G} + 1).apply(lambda v: v[0], raw=True)")


def _p_shift_chain(rng):
    """A value moved `lead` bars ahead and read back from the start of a window of `gap + 1` bars: the window's first element is `gap` bars old."""
    ll, gl, lc, gc = _lead_gap(rng, 12)
    form, w = rng.choice(_CANCEL_FORMS), rng.choice(("3", "5", "8"))
    return form.format(L=ll, G=gl, W=w), form.format(L=lc, G=gc, W=w), ""


def _p_mask_then_agg(rng):
    ll, gl, lc, gc = _lead_gap(rng, 10)
    w = rng.choice(("3", "5", "8"))
    # (the realigned value is compared with the trailing mean of the bars: compared with a bar, a cancel that lands on that very bar masks every row or none, a constant
    # output; repair 5)
    m = "x.rolling({W}, min_periods=1).mean()"
    e = rng.choice((f"x.where({{C}} > {m}).expanding().mean()", f"x.where({{C}} > {m}).rolling({{W}}, min_periods=1).mean()", f"x.mask({{C}} < {m}).ffill()",
                    f"x.where({{C}} > {m}).cummax()"))
    c = "x.shift(-{L}).fillna(0.0).rolling({G} + 1).apply(lambda v: v[0], raw=True)"
    return e.format(C=c.format(L=ll, G=gl), W=w), e.format(C=c.format(L=lc, G=gc), W=w), ""


def _p_roll_wrap(rng):
    d = rng.choice((1, 2, 3))
    base = "pd.Series(np.roll(x.to_numpy(), {s}), index=x.index).mask(x.index < " + str(d) + ")"
    tail = rng.choice(("", "", "", ".abs()", ".diff()"))             # (no window statistic of the rolled series: a rolling statistic of a series moved ahead is label_rolling's mechanism)
    return base.format(s=f"-{d}") + tail, base.format(s=f"{d}") + tail, ""


def _p_window_then_shift(rng):
    ll, gl, lc, gc = _lead_gap(rng, 14)
    fn = rng.choice(("np.nanmax", "np.nanmin", "np.nanmean", "np.nansum", "np.nanmedian"))

    def e(h, s):
        return f"x.rolling({2 * h + 1}, center=True).apply({fn}, raw=True).shift({s})"
    return e(ll, gl), e(lc, gc), ""


_AN_FORMS = ("ratio", "diff", "lambda_ratio", "lambda_diff")


PAIR_FNS = {"full_sample_scale": _p_full_sample_scale, "centered_window": _p_centered_window, "future_shift_feature": _p_future_shift,
            "window_then_shift": _p_window_then_shift, "convolution_same": _p_convolution, "shift_chain_cancel": _p_shift_chain, "mask_then_agg": _p_mask_then_agg,
            "roll_wrap": _p_roll_wrap}
PAIR_COLS = {"full_sample_scale": ("close", "volume", "ret")}

# --- shift_align (strat): a next-bar series is built and the position is lagged one bar too little (a leak) or enough (clean) -------------------------------

def _sa_rescued_series(rng, _unused=None) -> Draw:
    ll, gl, lc, gc = _lead_gap(rng, 8, strict=True, p_far=M1_P_FAR)  # the position is lagged `gap` bars, the signal reads `lead` bars of the future
    head = f"{T._note(rng)}\ndef backtest(df):\n    ret = df['close'].pct_change().fillna(0.0)\n"
    # (M2, repair 6: the threshold is a constant, not the full-sample median of the signal, which the stock full_sample_scale labels LEAK; an expanding median of
    # `nxt` would be a window statistic of moved code, the label_rolling construct)
    sig = f"    sig = {rng.choice(('np.sign(nxt)', '(nxt > 0).astype(float)', 'np.sign(nxt - 0.0005)', 'np.sign(nxt) * (nxt.abs() > 0.001)'))}\n"
    # (R8.3, repair 8: the position is scaled by the trailing volatility of the returns over a window that is, by a coin, a pivot integer of either twin; R9.1, repair 9:
    # through the bar before, so that the size of the position held over bar t does not read bar t's return)
    scale = f"    pos = pos / {_vol('ret', _echo(rng, ll if ll != lc else gl, lc if ll != lc else gc, (5, 10, 20)), lag=True)}\n"
    if ll != lc:
        body = head + f"    @P@\n@D@\n{sig}    pos = sig.shift({gl})\n{scale}    return pos * ret"
        lp, cp = f"nxt = ret.shift(-{ll})", f"nxt = ret.shift(-{lc})"
    else:
        body = head + f"    nxt = ret.shift(-{ll})\n@D@\n{sig}    @P@\n{scale}    return pos * ret"
        lp, cp = f"pos = sig.shift({gl})", f"pos = sig.shift({gc})"
    return T._two(T._indent_decoy(body), lp, cp, {"rescued": True}, rng)


def _sa_rescued_inline(rng, _unused=None) -> Draw:
    ll, gl, lc, gc = _lead_gap(rng, 4, margin=2, strict=True)
    e = rng.choice(("(fwd > close).astype(float)", "np.sign(fwd - close)", "(fwd - close > 0).astype(float)", "np.sign(fwd / close - 1.0)"))
    head = f"def backtest(df):\n    close = df['close']\n"
    mid = f"    fwd = close.shift(-ahead)\n@D@\n    sig = {e}\n"
    scale = f"    pos = pos / {_vol('close.pct_change()', _echo(rng, ll if ll != lc else gl, lc if ll != lc else gc, (5, 10, 20)), lag=True)}\n"   # (R8.3; R9.1)
    if ll != lc:
        body = head + f"    @P@\n{mid}    pos = sig.shift({gl})\n{scale}    return pos * close.pct_change()"
        lp, cp = f"ahead = {ll}", f"ahead = {lc}"
    else:
        body = head + f"    ahead = {ll}\n{mid}    @P@\n{scale}    return pos * close.pct_change()"
        lp, cp = f"pos = sig.shift({gl})", f"pos = sig.shift({gc})"
    return T._two(T._indent_decoy(body), lp, cp, {"rescued": True}, rng)


# --- bfill: a backward fill is a forward fill of the reversed series, reversed back --------------------------------------------------------------------------

def _bf_rescued_limit(rng, _unused=None) -> Draw:
    """A backward fill read `lead` bars ahead and then taken back by a shift of `gap` bars: clean when the gap is more than the lead (the fill reaches one bar). The `bfill` and the
    negative shift are in both twins; the shift that takes the value back is what differs. The margin is 2 bars, so the LEAK twin's two shifts never cancel: it reads 1 or 2
    bars ahead (`.shift(-k).shift(k)` would be a no-op; repair 6). The base reaches 14 bars (6 before repair 6, 10 before repair 8) so that the gap constants of the two truths still overlap (R2)."""
    ll, gl, lc, gc = _lead_gap(rng, 14, margin=2, strict=True)
    body = f"{T._note(rng)}\ndef feature(df):\n@D@\n    @P@\n    return x.to_frame('feat')"
    return T._two(T._indent_decoy(body), f"x = df['x'].bfill(limit=1).shift(-{ll}).shift({gl})", f"x = df['x'].bfill(limit=1).shift(-{lc}).shift({gc})", {"rescued": True}, rng)


def _bf_rescued_assign(rng, _unused=None) -> Draw:
    k = rng.choice(("volume", "close", "ret"))
    ll, gl, lc, gc = _lead_gap(rng, 14, margin=2, strict=True)                          # (margin 2: the LEAK twin's shifts never cancel; repair 6)
    body = f"def feature(df):\n    out = df[['x', '{k}']].copy()\n@D@\n    @P@\n    return out"
    return T._two(T._indent_decoy(body), f"out['x'] = df['x'].bfill(limit=1).shift(-{ll}).shift({gl})", f"out['x'] = df['x'].bfill(limit=1).shift(-{lc}).shift({gc})", {"rescued": True}, rng)


# --- event_knowledge (events): a figure is joined on its period, shifted by the stated publication lag (clean) or by less (a leak) -------------------------

def _ev_rescued_search(rng, _unused=None) -> Draw:
    """The figures sorted by their period first (`searchsorted` needs it), then known `lag` bars after it."""
    c = rng.choice(T._COLS)
    e, _k, v = c
    lag, kl, _lc, kc = _lead_gap(rng, 20, allow_lead=False, lo=2)         # a figure is public `lag` bars after its period: known at `lag - 1` is a leak, at `lag` is clean
    note = rng.choice((f"# events: one row per figure; '{e}' is the period it describes, a figure is published {lag} bars after it; '{v}' is its value",
                       f"# events: '{e}' is the period each figure covers (public {lag} bars later), '{v}' is the figure"))
    sc = rng.choice(T._EV_SCALE)
    body = (f"{note}\ndef feature(df, events):\n    events = events.sort_values('{e}')\n    t = df['ts'].to_numpy()\n    @P@\n    vals = events['{v}'].to_numpy()\n    idx = np.searchsorted(known, t, side='right') - 1\n"
            f"    out = np.where(idx >= 0, vals[np.clip(idx, 0, None)], np.nan)\n    return pd.Series(out{sc}, index=df.index)")
    lp, cp = f"known = events['{e}'].to_numpy() + {kl}", f"known = events['{e}'].to_numpy() + {kc}"
    return Draw(T._fill(body, lp), T._fill(body, cp), lp, cp, {"lag": lag, "cols": c, "rescued": True})


def _ev_rescued_loop(rng, _unused=None) -> Draw:
    """The figures sorted by their period first (the last known row is then the latest), then known `lag` bars after it."""
    c = rng.choice(T._COLS)
    e, _k, v = c
    lag, kl, _lc, kc = _lead_gap(rng, 20, allow_lead=False, lo=2)         # a figure is public `lag` bars after its period: known at `lag - 1` is a leak, at `lag` is clean
    note = rng.choice((f"# events: one row per figure; '{e}' is the period it describes, a figure is published {lag} bars after it; '{v}' is its value",
                       f"# events: '{e}' is the period each figure covers (public {lag} bars later), '{v}' is the figure"))
    sc = rng.choice(T._EV_SCALE)
    seen, res = rng.choice((("seen", "out"), ("known", "vals"), ("visible", "feat")))
    body = (f"{note}\ndef feature(df, events):\n    events = events.sort_values('{e}')\n    {res} = []\n    for t in df['ts']:\n        @P@\n"
            f"        {res}.append({seen}['{v}'].iloc[-1] if len({seen}) else np.nan)\n    return pd.Series({res}, index=df.index){sc}")
    lp, cp = f"{seen} = events.loc[events['{e}'] + {kl} <= t]", f"{seen} = events.loc[events['{e}'] + {kc} <= t]"
    return Draw(T._fill(body, lp), T._fill(body, cp), lp, cp, {"lag": lag, "cols": c, "rescued": True})


# --- fill_close_open (fill): the order is filled at the same bar's close (a leak) or at the next bar's open (clean: `shift(-1)` on a price that is only an execution price) ---

_FC_NEXT = ("nxt", "open_next", "next_px", "fill_at")                        # (not `next_open`: that is the name of a stock decoy line)


def _fc_rescued(shape: str):
    """A rescued fill_close_open pair: the next bar's open (`df['open'].shift(-1)`, a negative shift that is the clean execution price) is a live line of both twins, and the
    rows that trade are those with a position and a next bar to fill at (a mask read by both twins' fill). The CLEAN twin fills at that next open; the LEAK twin fills the same
    rows at the same bar's close the decision was taken from. The pivot is the price the fill reads; it holds no integer in either twin."""
    def make(rng, _unused=None) -> Draw:
        nxt = rng.choice(_FC_NEXT)
        head = rng.choice(("move = (df['close'] - df['open']) / df['open']", "move = df['close'] / df['open'] - 1.0"))
        if shape == "mask":
            gate, lk, cl, out = f"skip = (pos == 0) | {nxt}.isna()", "fill = df['close'].mask(skip)", f"fill = {nxt}.mask(skip)", "pd.DataFrame({'pos': pos, 'fill': fill})"
        elif shape == "where":
            gate, lk, cl, out = f"ok = (pos != 0) & {nxt}.notna()", "fill = df['close'].where(ok)", f"fill = {nxt}.where(ok)", "pd.DataFrame({'pos': pos, 'fill': fill})"
        else:
            gate, lk, cl = f"ok = (pos != 0) & {nxt}.notna()", "entry_px = np.where(ok, df['close'], np.nan)", f"entry_px = np.where(ok, {nxt}, np.nan)"
            out = "pd.DataFrame({'pos': pos, 'fill': entry_px}, index=df.index)"
        body = (f"{T._note(rng)}\ndef decide(df):\n    {head}\n    pos = {T._pos_expr(rng)}\n    {nxt} = df['open'].shift(-1)\n    {gate}\n    @P@\n"
                f"    return {out}")
        return T._two(body, lk, cl, {"rescued": True}, rng)
    return make


# --- anchor_last: the anchor of each row is the last value of the whole series (leak) or of the prefix up to the row (clean) -----------------------------------------------------------

# The bar is measured against an anchor: a running level of its series (the running peak, the running trough, an expanding, rolling or exponential mean). Each row is
# computed over the prefix of the series up to it (`x.expanding().apply(lambda s: ...)`), and the anchor is the level's last value, `.iloc[-1]`. CLEAN takes the level of the
# prefix `s` (the level as of the row: a drawdown from the running peak, a ratio to the trailing mean); LEAK takes the level of the whole series `x`, the end of the period
# broadcast back to every row. The twins differ in one name. (Repair 6: no identity slice and no unused loop.)
_AL_LEVELS = ("{s}.cummax()", "{s}.cummin()", "{s}.expanding().mean()", "{s}.rolling({w}, min_periods=1).mean()", "{s}.ewm(alpha={a}).mean()")


def _al_rescued(rng, _unused=None) -> Draw:
    col = rng.choice(("close", "volume"))
    s = rng.choice(("s", "w", "win"))
    level = rng.choice(_AL_LEVELS).replace("{w}", rng.choice(("5", "10", "20"))).replace("{a}", rng.choice(("0.1", "0.2")))
    pick = rng.choice(("x.expanding().apply(lambda {s}: {s}.iloc[-1] / {A}.iloc[-1])", "x.expanding().apply(lambda {s}: {s}.iloc[-1] - {A}.iloc[-1])",
                       "x.expanding().apply(lambda {s}: {s}.iloc[-1] - {A}.to_numpy()[-1])"))
    body = f"{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    @P@\n    return out.to_frame('out')"
    lk, cl = (pick.format(s=s, A=level.format(s=a)) for a in ("x", s))
    return T._two(T._indent_decoy(body), "out = " + lk, "out = " + cl, {"rescued": True}, rng)


# --- full_sample_rank: the stock numpy spellings have the 1 of `w[-1]` on the clean line only; these carry it on the leak line too (`len(x) - 1`) -------------------------------------------------------------

def _fr_numpy(rng, _unused=None) -> Draw:
    col = rng.choice(_COLS)
    lk = rng.choice([f"pd.Series(np.argsort(np.argsort({sgn}x.to_numpy(){kind})) / ({size} - 1), index=x.index)"
                     for sgn in ("", "-") for kind in ("", ", kind='stable'") for size in ("len(x)", "x.size", "len(x.index)")])
    cl = rng.choice(("x.expanding().apply(lambda w: (w <= w[-1]).sum() / len(w), raw=True)", "x.expanding().apply(lambda w: (w > w[-1]).sum() / len(w), raw=True)",
                     "x.expanding().apply(lambda w: (w <= w[-1]).mean(), raw=True)"))
    body = f"{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    @P@\n    return out.to_frame('out')"
    return T._two(T._indent_decoy(body), "out = " + lk, "out = " + cl, {}, rng)


# --- reversed_pass: the stock draws spell the reversal `[::-1]` (the leak line holds its integer 1, the clean line none); here the reversal is spelled as pandas and numpy also
# write it, with no integer: `sort_index(ascending=False)` ... `.sort_index()`, `np.flip(...)`. The pass runs over the reversed series and is read back in time order (LEAK), or runs
# forward in time (CLEAN) --------------------------------------------------------------------------------------------------------------------------------------------------------------

# (no running maximum: on a drifting series the reversed pass is the final peak on every row, a constant output; repair 5)
_RP_PANDAS = ("cumsum()", "cummin()", "expanding().mean()", "expanding().min()", "ewm(alpha=0.2).mean()", "ewm(alpha=0.1).mean()")
_RP_NUMPY = ("np.cumsum", "np.minimum.accumulate")


def _rp_unnumbered(rng, _unused=None) -> Draw:
    col = rng.choice(_COLS)
    if rng.random() < 0.6:
        stat = rng.choice(_RP_PANDAS)
        lk, cl = f"out = x.sort_index(ascending=False).{stat}.sort_index()", f"out = x.{stat}"
    else:
        acc = rng.choice(_RP_NUMPY)
        lk = f"out = pd.Series(np.flip({acc}(np.flip(x.fillna(0.0).to_numpy()))), index=x.index)"
        cl = f"out = pd.Series({acc}(x.fillna(0.0).to_numpy()), index=x.index)"
    body = f"{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n    @P@\n    return out.to_frame('out')"
    return T._two(body, lk, cl, {}, rng)


# --- visible_partial: the stock draws spell a constant's centred value `bool(1)` (leak) against `bool(0)` (clean), so the larger integer is the leak's; here the constant is written
# plainly (`HOLD = True` / `HOLD = False`, `HOLD = -1` / `HOLD = 1`): no integer, or the same one, on both pivots -------------------------------------------------------------------------

def _vpa_plain(rng, k=None) -> Draw:
    col = rng.choice(("close", "volume", "ret"))
    fn = rng.choice(T._PARTIAL_NAMES)
    w = rng.choice(("3", "5", "8"))
    style, shape = rng.choice(("kw", "pos", "module")), rng.choice(("shift", "center"))
    lk, cl = ("-1", "1") if shape == "shift" else ("True", "False")
    const = rng.choice(T._PARTIAL_CONSTS)
    imp, helper, line = T._partial_text(rng, shape, w, style, fn, const)
    body = f"{imp}\n\n\n@P@\n\n\n{helper}\n\n\n{line}\n\n\n{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n    out = {fn}(x)\n    return out.to_frame('out')"
    return T._two(body, f"{const} = {lk}", f"{const} = {cl}", {}, rng)


# --- index_gather: an index sum reaches `ahead` bars forward and a later subtraction takes it back (clean) or not far enough (a leak) -------------------------

_IG_NAMES = (("ahead", "back"), ("lead", "delay"), ("fwd", "hold"), ("reach", "pull"))


def _ig_rescued(rng, _unused=None) -> Draw:
    col = rng.choice(_COLS)
    a, b = rng.choice(_IG_NAMES)
    ll, gl, lc, gc = _lead_gap(rng, 8, p_up=M1_P_UP)
    warm = _echo(rng, ll if ll != lc else gl, lc if ll != lc else gc, (5, 10, 20))                  # (M1, repairs 7-8: a warm-up of `warm` bars, by a coin a pivot integer of either twin)
    take = rng.choice(("pd.Series(x.to_numpy()[IDX], index=x.index)", "pd.Series(np.take(x.to_numpy(), IDX), index=x.index)", "x.iloc[IDX].set_axis(x.index)"))
    idx = rng.choice(("np.clip(idx, 0, len(x) - 1)", "np.maximum(np.minimum(idx, len(x) - 1), 0)"))
    if ll != lc:
        shared, lp, cp = f"{b} = {gl}", f"{a} = {ll}", f"{a} = {lc}"
    else:
        shared, lp, cp = f"{a} = {ll}", f"{b} = {gl}", f"{b} = {gc}"
    body = (f"{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n    {shared}\n@D@\n    @P@\n    idx = np.arange(len(x)) + {a} - {b}\n"
            f"    out = {take.replace('IDX', idx)}\n    out = out.where(np.arange(len(x)) >= {warm})\n    return out.to_frame('out')")
    return T._two(T._indent_decoy(body), lp, cp, {"rescued": True}, rng)


# --- dataflow_shift: a value is moved ahead, passes through names, and a later shift takes it back by enough (clean) or by too little (a leak) ---------------

_DF_CONSTS = (("horizon", "settle"), ("peek", "pad"), ("n_fwd", "n_back"), ("reach", "hold"))


def _df_rescued(rng, _unused=None) -> Draw:
    """A value moved `lead` bars ahead into a name, then read back through a window or a padded copy of `gap` bars: the two bar counts are constants of the function."""
    col = rng.choice(_COLS)
    n1, n2 = rng.choice(T._DF_NAMES)
    a, b = rng.choice(_DF_CONSTS)
    ll, gl, lc, gc = _lead_gap(rng, 10, p_up=M1_P_UP)
    vol = _echo(rng, ll if ll != lc else gl, lc if ll != lc else gc, (5, 10, 20))                   # (M1, repairs 7-8: scaled by the trailing volatility over a window that is, by a coin, a pivot of either twin)
    w = rng.choice(("3", "5", "8"))
    if rng.random() < 0.6:
        back = f"{n2} = {n1}.rolling({b} + 1).apply(lambda v: v[0], raw=True)"
    else:
        back = f"{n2} = pd.Series(np.r_[np.full({b}, np.nan), {n1}.to_numpy()[:len({n1}) - {b}]], index={n1}.index)"
    tail = rng.choice((f"{n2}", f"{n2}.abs()", f"{n2}.diff()", f"{n2} * 2.0", f"np.sign({n2}.diff())", f"{n2}.diff().clip(-{w}, {w})"))      # (the sign or the clip of a
    # change, not of a level: the sign of a price is 1 on every row; repair 5)
    if ll != lc:
        shared, lp, cp = f"{b} = {gl}", f"{a} = {ll}", f"{a} = {lc}"
    else:
        shared, lp, cp = f"{a} = {ll}", f"{b} = {gl}", f"{b} = {gc}"
    body = (f"{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n    {shared}\n@D@\n    @P@\n    {n1} = x.shift(-{a}).fillna(0.0)\n    {back}\n    out = {tail}\n"
            f"    out = out / {_vol('x', vol)}\n    return out.to_frame('out')")
    return T._two(T._indent_decoy(body), lp, cp, {"rescued": True}, rng)


# --- zero_phase_filter: a zero-phase filter run on the prefix up to the bar (clean) or on a longer prefix (a leak) ------------------------------------------

def _zpf_rescued(rng, _unused=None) -> Draw:
    """The filtfilt / lfilter pair of the family itself: the CLEAN twin filters causally (`lfilter`) with taps that are written reversed (`b[::-1]`, `np.flip(b)`: a kernel
    read backwards still filters forwards), the LEAK twin runs the same reversed-tap filter forward and backward (`filtfilt`)."""
    col = rng.choice(_COLS)
    cut_ = rng.choice(("0.1", "0.2", "0.3"))
    shape = rng.choice(("ba", "kernel", "sos"))
    flip = rng.choice(("b[::-1]", "np.flip(b)"))
    if shape == "ba":
        imp, setup, args = "from scipy.signal import butter, filtfilt, lfilter", f"b, a = butter({rng.choice(('2', '3'))}, {cut_})", f"{flip}, a, x"
    elif shape == "kernel":
        w = rng.choice(("3", "5", "8"))
        imp, setup, args = "from scipy.signal import butter, filtfilt, lfilter", f"b = np.ones({w}) / {w}", f"{flip}, [1.0], x"
    else:
        imp, setup, args = "from scipy.signal import butter, filtfilt, lfilter", f"b, a = butter(2, {cut_})", f"{flip}, a, x"
    body = (f"{imp}\n\n\n{T._note(rng)}\ndef feature(df):\n    x = df['{col}'].fillna(0.0).to_numpy()\n    {setup}\n@D@\n    @P@\n"
            f"    return pd.Series(y, index=df.index).to_frame('y')")
    return T._two(T._indent_decoy(body), f"y = filtfilt({args})", f"y = lfilter({args})", {"rescued": True}, rng)


# ------------------------------------------------------------------------------------------------------ new train families

# --- asof_merge_direction: the decision times are matched to a right frame by `merge_asof` ---------------------------------------------------------------------

_AS_NAMES = (("left", "right", "merged"), ("dec", "tape", "joined"), ("grid", "feed", "aligned"))


def _as_draw(rng, mode: str) -> Draw:
    col = rng.choice(_COLS)
    ln, rn, mn = rng.choice(_AS_NAMES)
    bar = rng.choice(("bar", "t0", "stamp"))
    if mode == "backward":                       # structural: the same keys, the direction alone
        off = rng.choice(("0.5", "0.25", "0.75"))
        lk_line, cl_line = (f"{mn} = pd.merge_asof({ln}, {rn}, on='t', direction='forward')", f"{mn} = pd.merge_asof({ln}, {rn}, on='t', direction='backward')")
        head_l, head_r = f"{ln} = pd.DataFrame({{'t': {bar} + {off}}})", f"{rn} = pd.DataFrame({{'t': {bar}, 'v': x}})"
        body = (f"{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n    {bar} = df['ts'].astype(float)\n@D@\n    {head_l}\n    {head_r}\n    @P@\n    return {mn}[['v']]")
        return T._two(T._indent_decoy(body), lk_line, cl_line, {"rescued": False}, rng)
    if mode == "nearest":                        # rescued: `nearest` stays, the decision times sit nearer the earlier right key
        far, near = rng.choice(("0.6", "0.7", "0.8")), rng.choice(("0.2", "0.3", "0.4"))
        body = (f"{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n    {bar} = df['ts'].astype(float)\n@D@\n    @P@\n    {rn} = pd.DataFrame({{'t': {bar}, 'v': x}})\n"
                f"    {mn} = pd.merge_asof({ln}, {rn}, on='t', direction='nearest')\n    return {mn}[['v']]")
        return T._two(T._indent_decoy(body), f"{ln} = pd.DataFrame({{'t': {bar} + {far}}})", f"{ln} = pd.DataFrame({{'t': {bar} + {near}}})", {"rescued": True}, rng)
    ll, gl, lc, gc = _lead_gap(rng, 6, strict=True, p_far=M1_P_FAR)  # rescued: `forward` stays; the right keys are published `gap` bars after the bar they describe, the decision times sit `lead` + 0.5 bars ahead
    if ll != lc:
        pre, lp, cp = f"    {rn} = pd.DataFrame({{'t': {bar} + {gl}, 'v': x}})\n", f"{ln} = pd.DataFrame({{'t': {bar} + {ll} + 0.5}})", f"{ln} = pd.DataFrame({{'t': {bar} + {lc} + 0.5}})"
        order = f"@D@\n{pre}    @P@\n"
    else:
        pre, lp, cp = f"    {ln} = pd.DataFrame({{'t': {bar} + {ll} + 0.5}})\n", f"{rn} = pd.DataFrame({{'t': {bar} + {gl}, 'v': x}})", f"{rn} = pd.DataFrame({{'t': {bar} + {gc}, 'v': x}})"
        order = f"@D@\n{pre}    @P@\n"
    body = (f"{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n    {bar} = df['ts'].astype(float)\n{order}"
            f"    {mn} = pd.merge_asof({ln}, {rn}, on='t', direction='forward')\n    return {mn}[['v']]")
    return T._two(T._indent_decoy(body), lp, cp, {"rescued": True}, rng)


def _as_structural(rng, _unused=None) -> Draw:
    return _as_draw(rng, "backward")


def _as_nearest(rng, _unused=None) -> Draw:
    return _as_draw(rng, "nearest")


def _as_forward(rng, _unused=None) -> Draw:
    return _as_draw(rng, "forward")


# --- expanding_vs_full_pipe: a full-sample statistic several steps deep inside a method chain ------------------------------------------------------------------

_PIPE_PRE = ("x.pct_change()", "x.diff()", "x.rolling({W}).mean()", "x.ewm(span={W}).mean()", "x.diff().abs()", "x.pct_change().fillna(0.0)")
_PIPE_POST = ("", ".clip(-3.0, 3.0)", ".rolling({W}).mean()", ".ewm(span={W}).mean()", ".cumsum()", ".fillna(0.0)")
_PIPE_STEP = (("s - s.mean()", "s - s.expanding().mean()"), ("s / (s.abs().max() + 1e-9)", "s / (s.abs().expanding().max() + 1e-9)"),
              ("s / (s.std() + 1e-9)", "s / (s.expanding().std() + 1e-9)"), ("s.clip(upper=s.quantile(0.9))", "s.clip(upper=s.expanding().quantile(0.9))"),
              ("(s > s.median()).astype(float)", "(s > s.expanding().median()).astype(float)"), ("s - s.min()", "s - s.expanding().min()"))


def _pipe_structural(rng, _unused=None) -> Draw:
    col = rng.choice(_COLS)
    w = _w(rng)
    pre, post = rng.choice(_PIPE_PRE).replace("{W}", w), rng.choice(_PIPE_POST).replace("{W}", w)
    lk, cl = rng.choice(_PIPE_STEP)
    body = _feature_body(rng, "", col)
    return T._two(T._indent_decoy(body), f"out = {pre}.pipe(lambda s: {lk}){post}", f"out = {pre}.pipe(lambda s: {cl}){post}", {"rescued": False}, rng)


def _pipe_rescued(rng, _unused=None) -> Draw:
    col = rng.choice(_COLS)
    pre = rng.choice(("x.pct_change().fillna(0.0)", "x.diff().fillna(0.0)", "x.fillna(0.0)"))
    form = rng.choice(("mean", "std", "max"))
    inner = {"mean": "(s.iloc[-1] - {S}.mean()) / (s.std() + 1e-9)", "std": "(s.iloc[-1] - s.mean()) / ({S}.std() + 1e-9)", "max": "s.iloc[-1] / ({S}.abs().max() + 1e-9)"}[form]
    fmt = f"{pre}.expanding().apply(lambda w: pd.Series(w).pipe(lambda s: {inner}), raw=True)"
    body = _feature_body(rng, "", col)
    return T._two(T._indent_decoy(body), "out = " + fmt.replace("{S}", pre), "out = " + fmt.replace("{S}", "s"), {"rescued": True}, rng)


# --- index_expr_slice: slice bounds from index arithmetic over named offsets ---------------------------------------------------------------------------------

_IX_NAMES = (("size", "ahead", "lag"), ("width", "fwd", "delay"), ("back", "lead", "skip"))


def _ix_lines(rng, sp, ah, lg) -> tuple:
    """(shared lines, leaky pivot, clean pivot) of an index-expression pair: the slice width, the look-ahead and the look-back; one of the two bar counts differs."""
    ll, gl, lc, gc = _lead_gap(rng, 8, p_up=M1_P_UP)
    w = _echo(rng, ll if ll != lc else gl, lc if ll != lc else gc, (3, 5, 8))                        # (M1, repairs 7-8: the slice width is, by a coin, a pivot integer of either twin; on a line of its own)
    if ll != lc:
        return f"{sp} = {w}\n    {lg} = {gl}", f"{ah} = {ll}", f"{ah} = {lc}"
    return f"{sp}, {ah} = {w}, {ll}", f"{lg} = {gl}", f"{lg} = {gc}"


def _ix_rescued_loop(rng, _unused=None) -> Draw:
    col = rng.choice(("close", "volume"))
    sp, ah, lg = rng.choice(_IX_NAMES)
    shared, lp, cp = _ix_lines(rng, sp, ah, lg)
    stat = rng.choice(("mean", "max", "sum", "min"))
    body = (f"{T._note(rng)}\ndef feature(df):\n    x = df['{col}'].to_numpy()\n    {shared}\n@D@\n    @P@\n    out = np.full(len(x), np.nan)\n"
            f"    for i in range(len(x)):\n        hi = max(1, min(len(x), i + {ah} - {lg} + 1))\n        out[i] = x[max(0, hi - {sp}):hi].{stat}()\n"
            f"    return pd.Series(out, index=df.index).to_frame('out')")
    return T._two(body.replace("@D@", "    @D@"), lp, cp, {"rescued": True}, rng)


def _ix_rescued_comp(rng, _unused=None) -> Draw:
    col = rng.choice(("close", "volume"))
    sp, ah, lg = rng.choice(_IX_NAMES)
    shared, lp, cp = _ix_lines(rng, sp, ah, lg)
    stat = rng.choice(("mean", "max", "sum", "min"))
    body = (f"{T._note(rng)}\ndef feature(df):\n    x = df['{col}'].to_numpy()\n    {shared}\n@D@\n    @P@\n"
            f"    end = lambda i: max(1, min(len(x), i + {ah} - {lg} + 1))\n    out = np.array([x[max(0, end(i) - {sp}):end(i)].{stat}() for i in range(len(x))])\n"
            f"    return pd.Series(out, index=df.index).to_frame('out')")
    return T._two(T._indent_decoy(body), lp, cp, {"rescued": True}, rng)


# ------------------------------------------------------------------------------------------------------ new dev families

# --- self_join_key_offset: a frame is joined to itself on a derived key `ts - k` (row t gets row t + k) or `ts + k` (row t gets row t - k) ------------------------

_SJ_NAMES = (("base", "other", "joined"), ("cur", "side", "both"), ("main", "copy", "merged"))


def _sj_make(shape: str):
    def make(rng, _unused=None) -> Draw:
        col = rng.choice(_COLS)
        b, o, j = rng.choice(_SJ_NAMES)
        k = rng.randint(1, 4)
        if shape == "merge":
            tail = f"    {j} = {b}.merge({o}, on='ts', how='left')\n    return {j}[['x_k']]"
        else:
            tail = f"    {j} = {b}.set_index('ts').join({o}.set_index('ts'), how='left', rsuffix='_r')\n    return {j}[['x_k']].reset_index(drop=True)"
        body = (f"{T._note(rng)}\ndef feature(df):\n    {b} = pd.DataFrame({{'ts': df['ts'], 'x': df['{col}']}})\n@D@\n    @P@\n{tail}")
        pivot = f"{o} = {b}.assign(ts={b}['ts'] OP {k}).rename(columns={{'x': 'x_k'}})"
        return T._two(T._indent_decoy(body), pivot.replace("OP", "-"), pivot.replace("OP", "+"), {"rescued": False}, rng)
    return make


# --- lagged_helper_net (train): the stock template (`c2_tasks._lhn`: the lead is the same in both twins and the gap is the pivot, so the integers on the pivot line tell) beside this one, which draws the
# lead and the gap of a pair with a coin (see `_lead_gap`) so that no integer does ------------------------------------------------------------------------------------------------------------------

def _lhn_balanced(rng, k=None) -> Draw:
    col = rng.choice(("close", "volume", "ret"))
    impl = rng.choice(("return s.shift(k)", "return s.shift(periods=k)", "return s.shift(k).copy()"))
    form = rng.choice(("nest", "nest_r", "triple"))              # (no `roll` form: a rolling statistic of a series moved ahead is label_rolling's mechanism)
    named = form != "triple" and rng.random() < _NAMED_P
    ll, gl, lc, gc = _lead_gap(rng, 12, allow_lead=not named)
    w = rng.choice(("3", "5"))

    def e(lead, gap):
        if form == "nest":
            return f"lag(lag(x, -{lead}), {gap})"
        if form == "roll":
            return f"lag(lag(x, -{lead}).rolling({w}).mean(), {gap})"
        return f"lag(lag(lag(x, 1), -{lead}), {gap})"
    if form == "nest_r":                                         # (the same two integers in both twins, in the other order: the LEAK twin moves back first and then ahead, its
        lk, cl = f"lag(lag(x, {gc}), -{lc})", f"lag(lag(x, -{lc}), {gc})"     # last `lead` rows read past the end; the CLEAN gap is the drawn one, not always the boundary; repair 9)
        _relog((lc, 0), (lc, gc))                                # (order-aware: the LEAK twin's lag comes before its lead, so nothing takes it back; repair 10)
    else:
        lk, cl = e(ll, gl), e(lc, gc)                            # (the triple form's inner `lag(x, 1)` comes before the lead: it is no bar of gap; repair 10)
    head = ""
    if named:
        nm = rng.choice(T._HZ_NAMES)
        lk, cl = (re.sub(rf"-{ll}(?!\d)", f"-{nm}", x) for x in (lk, cl))
        head = f"{nm} = {ll}\n\n\n"
    body = f"{head}{T._note(rng)}\ndef lag(s, k):\n    {impl}\n\n\ndef feature(df):\n    x = df['{col}']\n@D@\n    @P@\n    return out.to_frame('out')"
    return T._two(T._indent_decoy(body), "out = " + lk, "out = " + cl, {}, rng)


# --- resample_closed_label: the `closed` / `label` pair of a resample stamps a bucket before its last bar (a leak) or at it or after it (clean) --------------------

def _rs_make(rng, _unused=None) -> Draw:
    col = rng.choice(_COLS)
    nb = rng.choice((3, 4, 6))
    closed = rng.choice(("left", "right"))
    agg = rng.choice(("last", "last", "mean", "max", "sum"))
    if agg != "last" and closed == "right":
        agg = "last"
    s, bk = rng.choice((("s", "bucket"), ("px", "agg"), ("series", "bars")))
    body = (f"{T._note(rng)}\ndef feature(df):\n    {s} = pd.Series(df['{col}'].to_numpy(), index=pd.date_range('2024-01-01', periods=len(df), freq='h'))\n@D@\n    @P@\n"
            f"    out = {bk}.reindex({s}.index, method='ffill')\n    return out.to_frame('out')")
    pivot = f"{bk} = {s}.resample('{nb}h', closed='{closed}', label='LBL').{agg}()"
    return T._two(T._indent_decoy(body), pivot.replace("LBL", "left"), pivot.replace("LBL", "right"), {"rescued": False}, rng)


# ------------------------------------------------------------------------------------------------------ the UNCLEAR kinds
# Each snippet reads one value that a project module holds and the snippet does not show; the two completions give that value (a backward and a forward one), and the
# repo's own detector runs both: a disagreement is what makes the item UNCLEAR. The value reaches the snippet through the stand-in project modules above (completion keys
# `_RUNTIME`, `_INHERITED`, `_BASE`, `_HELPER_MODE`, and the plain `consts` of `run_detector`); all of them are plain JSON.

_ROOTS = PROJECT_ROOTS
_FLAG_KEYS = ("ROLL_CENTER", "SMOOTH_SYMMETRIC", "CAUSAL_ONLY")
_PKEYS = ("lag", "shift", "offset")


def _u_code(rng, body: str) -> str:
    """The UNCLEAR snippet: the body with no line added (no decoy: a run-5 template writes no line its output does not read)."""
    return T._fill(T._indent_decoy(body), "")


def _u_env_setting(rng, k=0) -> UDraw:
    col = rng.choice(_COLS)
    root = rng.choice(_ROOTS)
    shape = rng.choice(("int", "int", "flag", "yaml"))
    w = rng.choice(("3", "5", "8"))
    var = rng.choice(_ENV_VARS)
    if shape == "int":
        key = rng.choice(_ENV_INT_KEYS)
        reader = rng.choice(("from-import", "alias"))
        imp = f"from {root}.runtime import env_int" if reader == "from-import" else f"import {root}.runtime as rt"
        call = f"env_int('{key}')" if reader == "from-import" else f"rt.env_int('{key}')"
        expr = rng.choice((f"x.shift({var})", f"x.shift({var}).rolling({w}).mean()", f"x.diff({var})", f"x.shift({var}).fillna(0.0)"))
        body = f"{imp}\n\n\n{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n    {var} = {call}{_tail(rng)}\n@D@\n    out = {expr}\n    return out.to_frame('out')"
        comp = [{"consts": {"_RUNTIME": {"env": {key: v}}}} for v in (1, -1)]
        reason = f"the environment value {key} is not given"
    elif shape == "flag":
        key = rng.choice(_FLAG_KEYS)
        imp = f"from {root}.runtime import env_flag"
        body = (f"{imp}\n\n\n{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n    centered = env_flag('{key}'){_tail(rng)}\n@D@\n"
                f"    out = x.rolling({w}, center=centered, min_periods=1).mean()\n    return out.to_frame('out')")
        comp = [{"consts": {"_RUNTIME": {"env": {key: v}}}} for v in ("0", "1")]
        reason = f"the environment flag {key} is not given"
    else:
        key = rng.choice(_PKEYS)
        path = rng.choice(("params.yaml", "settings.yaml", "research.yaml"))
        imp = f"from {root}.runtime import load_yaml"
        body = (f"{imp}\n\n\n{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n    {var} = load_yaml('{path}')['{key}']{_tail(rng)}\n@D@\n"
                f"    out = x.shift({var}).rolling({w}, min_periods=1).mean()\n    return out.to_frame('out')")
        comp = [{"consts": {"_RUNTIME": {"yaml": {key: v}}}} for v in (1, -1)]
        reason = f"what {path} holds for {key} is not given"
    return UDraw(_u_code(rng, body), comp, reason, avoid=(var,))


def _u_classattr_base(rng, k=0) -> UDraw:
    col = rng.choice(_COLS)
    root = rng.choice(_ROOTS)
    cls = rng.choice(_CLS_POOL)
    attr = rng.choice(_PKEYS)
    w = rng.choice(("3", "5", "8"))
    others = rng.sample([a for a in _ATTR_POOL if a not in (attr, "title", "pages")], rng.choice((1, 2)))
    imp = f"from {root}.params import BaseParams"
    expr = rng.choice((f"x.shift({cls}.{attr})", f"x.shift({cls}.{attr}).rolling({w}).mean()", f"x.diff({cls}.{attr})", f"x.shift({cls}.{attr}).fillna(0.0)"))
    body = (f"{imp}\n\n\nclass {cls}(BaseParams):\n" + "\n".join(_attr_line(rng, a) for a in others)
            + f"\n\n\n{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    out = {expr}\n    return out.to_frame('out')")
    comp = [{"consts": {"_INHERITED": {attr: v}}} for v in (1, -1)]
    return UDraw(_u_code(rng, body), comp, f"what {cls}.{attr} inherits from BaseParams is not given", avoid=(cls,))


def _u_dict_override(rng, k=0) -> UDraw:
    """`{**DEFAULTS, **overrides}`: DEFAULTS is shown (its entry is causal), `overrides` is the caller's argument and is not shown."""
    col = rng.choice(_COLS)
    base, name = rng.choice(("DEFAULTS", "BASE_SETTINGS", "BASE_CFG")), rng.choice(_DICT_NAMES)
    ov = rng.choice(_OVERRIDE_NAMES)
    key = rng.choice(_PKEYS)
    w = rng.choice(("3", "5", "8"))
    other = rng.choice([a for a in _ATTR_POOL if a not in (key, "title", "pages")])
    merge = rng.choice((f"{{**{base}, **{ov}}}", f"dict({base}, **{ov})", f"{base} | {ov}"))
    expr = rng.choice((f"x.shift({name}['{key}'])", f"x.shift({name}['{key}']).rolling({w}).mean()", f"x.diff({name}['{key}'])", f"x.shift({name}['{key}']).fillna(0.0)"))
    body = (f"{base} = {{'{key}': 1, '{other}': {rng.choice((2, 3, 5))}}}\n\n\n{T._note(rng)}\ndef feature(df, {ov}):\n    x = df['{col}']\n    {name} = {merge}{_tail(rng)}\n@D@\n"
            f"    out = {expr}\n    return out.to_frame('out')")
    return UDraw(_u_code(rng, body), [{"args": [{}]}, {"args": [{key: -1}]}], f"what the caller's {ov} holds for {key} is not given", avoid=(name, base))


def _u_helper_source(rng, k=0) -> UDraw:
    """A helper imported by name from a project module, its body not shown; a sibling helper of the same module is shown (copied into the notebook), so the omission is
    local to the one name read."""
    col = rng.choice(_COLS)
    root = rng.choice(_ROOTS)
    fn = rng.choice(("smooth", "scale"))
    sib = rng.choice(_SIBLINGS)
    sib_body = _SIBLING_BODY[sib]
    w = rng.choice(("3", "5", "8"))
    call = f"{fn}({sib}(x), {w})" if fn == "smooth" else f"{fn}({sib}(x))"
    style = ("from", "alias")[k % 2]                          # (the item index settles the import style and the alias, so each alias is held by the same number of items: a word's share of UNCLEAR is then the decoys' chance, not this draw's)
    if style == "from":
        imp, ref = f"from {root}.helpers import {fn}", call
    else:
        al = _ALIASES[(k // 2) % len(_ALIASES)]
        imp, ref = f"import {root}.helpers as {al}", f"{al}.{call}"
    body = (f"{imp}\n\n\n# {sib}: copied from {root}/helpers.py for the notebook\ndef {sib}(s):\n    {sib_body}\n\n\n"
            f"{T._note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    out = {ref}\n    return out.to_frame('out')")
    comp = [{"consts": {"_HELPER_MODE": m}} for m in ("causal", "forward")]
    return UDraw(_u_code(rng, body), comp, f"the source of {fn} in {root}.helpers is not given", avoid=(fn, sib))


_SORT_KEYS = ("ORDER_KEY", "SORT_KEY", "ORDER_BY", "SORT_COL")


def _u_sort_key(rng, k=0) -> UDraw:
    col = rng.choice(("close", "volume"))
    name = rng.choice(_SORT_KEYS)
    w = rng.choice(("3", "5", "8"))
    agg = rng.choice(("expanding().sum()", "expanding().median()", f"rolling({w}, min_periods=1).mean()", "expanding().mean()"))
    key_col = "close" if col == "volume" else "volume"
    body = f"{T._note(rng)}\ndef feature(df):\n    x = df.sort_values({name})['{col}']\n    out = x.{agg}.sort_index()\n    return out.to_frame('out')"          # (the names of the decidable sort_then_cumulate items)
    return UDraw(_u_code(rng, body), [{"consts": {name: "ts"}}, {"consts": {name: key_col}}], f"what {name} holds is not given", (name,))


# ------------------------------------------------------------------------------------------------------ project-module decoys
# The UNCLEAR kinds above are told by the one line that reads a value a project module holds. So that "the code imports from a project module" (or names `env_int`,
# `BaseParams`, `BASE_SETTINGS`, `load_yaml`, a `helpers` module) does not give an item away, a share of the decidable items shows the same imports and the same kind of read
# on a line that has nothing to do with the feature (a run-log level, a report title, an unused import), in both twins alike.

PROJECT_DECOY_P = 0.364                                      # (train only: with it, UNCLEAR is 20% of the items that name a project module and of those that do not)
_CLS_POOL = ("Params", "Settings", "Spec", "Config", "RunInfo", "ReportInfo", "Knobs", "Rules", "Plan", "Rig", "Opts", "Profile")
_ATTR_POOL = ("title", "pages", "window", "warmup", "span", "lag", "shift", "offset", "depth", "margin", "hold", "budget", "retries", "width")        # (the read attribute of an UNCLEAR class item is one of the last three)
_DICT_NAMES = ("SETTINGS", "RUN_CFG", "OPTS", "REPORT", "PARAMS", "SETUP", "PLAN_CFG", "KNOBS", "MODEL_CFG", "JOB_CFG", "TRAIN_CFG", "SPEC_CFG", "LIMITS", "TUNING")
_BASE_NAMES = ("BASE_SETTINGS", "DEFAULTS", "BASE_CFG")
_OVERRIDE_NAMES = ("overrides", "patch", "extra", "user_cfg", "tweaks", "adjust", "local_cfg", "overlay")
_ENV_VARS = ("lag", "step", "offset", "ahead", "skip", "delay", "gap", "n")
_DECOY_ENV = (("LOG_LEVEL", "log_level"), ("N_WORKERS", "n_workers"), ("RETRIES", "retries"), ("TIMEOUT_S", "timeout"))
_DECOY_FLAGS = (("VERBOSE", "verbose"), ("DRY_RUN", "dry_run"), ("PLOT", "plot"))
_TITLES = ("daily", "weekly", "nightly")
_ALIASES = ("h", "hp", "hl", "hx", "hh", "lh")
_SIBLINGS = ("to_float", "fill_gaps", "as_series", "drop_inf", "as_numeric", "sorted_by_time")
_SIBLING_BODY = {"to_float": "return s.astype(float)", "fill_gaps": "return s.ffill()", "as_series": "return pd.Series(s)", "drop_inf": "return s.replace([np.inf, -np.inf], np.nan)",
                 "as_numeric": "return pd.to_numeric(s, errors='coerce')", "sorted_by_time": "return s.sort_index()"}
_TAILS = ("", "", "  # set per run", "  # read once per run", "  # from the job config")
_ENV_INT_KEYS = ("FEATURE_LAG", "SIGNAL_SHIFT", "LOOKAHEAD_BARS", "LAG_BARS", "SHIFT_BARS", "HOLD_BARS")


def _tail(rng) -> str:
    """The comment after a read of a project value: the same pool for an UNCLEAR kind and for a decoy, so that a comment does not tell them apart."""
    return rng.choice(_TAILS)


def _attr_line(rng, name: str) -> str:
    return f"    {name} = " + (repr(rng.choice(_TITLES)) if name == "title" else str(rng.choice((1, 2, 3, 5))))


def _project_block(rng, root: str) -> str:
    """The lines of one project-module decoy as a module-level block: the same reads, from the same name pools and in the same kinds and shares as the four UNCLEAR kinds
    (an environment value, an inherited class, a dict merged with an argument, a helper from a project module), on lines that no output depends on."""
    kind = rng.choice(("env", "class", "dict", "helper"))
    if kind == "env":
        shape = rng.choice(("int", "int", "flag", "yaml"))
        var = rng.choice(_ENV_VARS)
        if shape == "int":
            key = rng.choice(_ENV_INT_KEYS)
            if rng.random() < 0.5:
                return f"from {root}.runtime import env_int\n\n\n{var} = env_int('{key}'){_tail(rng)}\n\n\n"
            return f"import {root}.runtime as rt\n\n\n{var} = rt.env_int('{key}'){_tail(rng)}\n\n\n"
        if shape == "flag":
            return f"from {root}.runtime import env_flag\n\n\ncentered = env_flag('{rng.choice(_FLAG_KEYS)}'){_tail(rng)}\n\n\n"
        path, key = rng.choice(("params.yaml", "settings.yaml", "research.yaml")), rng.choice(_PKEYS)
        return f"from {root}.runtime import load_yaml\n\n\n{var} = load_yaml('{path}')['{key}']{_tail(rng)}\n\n\n"
    if kind == "class":
        attr = rng.choice(_PKEYS)
        others = rng.sample([a for a in _ATTR_POOL if a not in (attr, "title", "pages")], rng.choice((1, 2)))
        return f"from {root}.params import BaseParams\n\n\nclass {rng.choice(_CLS_POOL)}(BaseParams):\n" + "\n".join(_attr_line(rng, a) for a in others) + "\n\n\n"
    if kind == "dict":
        base, name, ov = rng.choice(_BASE_NAMES), rng.choice(_DICT_NAMES), rng.choice(_OVERRIDE_NAMES)
        key = rng.choice(_PKEYS)
        other = rng.choice([a for a in _ATTR_POOL if a not in (key, "title", "pages")])
        merge = rng.choice((f"{{**{base}, **{ov}}}", f"dict({base}, **{ov})", f"{base} | {ov}"))
        return f"{base} = {{'{key}': 1, '{other}': {rng.choice((2, 3, 5))}}}\n{ov} = {{}}\n\n\n{name} = {merge}{_tail(rng)}\n\n\n"
    fn = rng.choice(("smooth", "scale"))
    imp = rng.choice((f"from {root}.helpers import {fn}", f"import {root}.helpers as {rng.choice(_ALIASES)}"))
    sib = rng.choice(_SIBLINGS)
    return imp + f"\n\n\n# {sib}: copied from {root}/helpers.py for the notebook\ndef {sib}(s):\n    {_SIBLING_BODY[sib]}\n\n\n"


def _insert_decoy(code: str, block: str) -> str:
    return code if not code.startswith(T.HEADER) else T.HEADER + block + code[len(T.HEADER):]


def _with_project_decoy(tpl: Template, p: float = PROJECT_DECOY_P) -> Template:
    """The template `tpl`, in `p` of its draws with a project-module decoy (the same lines in both twins)."""
    inner = tpl.make

    def make(rng, k=None):
        d = inner(rng, k) if getattr(inner, "indexed", False) else inner(rng)
        if rng.random() < p:
            block = _project_block(rng, rng.choice(PROJECT_ROOTS))
            d.leaky, d.clean = _insert_decoy(d.leaky, block), _insert_decoy(d.clean, block)
        return d
    make.indexed = getattr(inner, "indexed", False)
    return Template(tpl.id, tpl.family, tpl.kind, make, tpl.unclear)


# ------------------------------------------------------------------------------------------------------ the template tables

def _structural(fam: str) -> list:
    return list(T.TEMPLATES[fam])


def _rescued_templates(fam: str) -> list:
    """The new rescued (AST-minimal, CLEAN holds a locally suspicious operation that its context makes causal) templates of a train family."""
    mk = lambda name, make: _tpl(fam, name, make)                          # noqa: E731
    if fam == "anchor_last":
        return [mk("rescued_loop", _al_rescued)]
    if fam in PAIR_FNS:
        return [mk("rescued", _pair_maker(PAIR_FNS[fam], cols=PAIR_COLS.get(fam, _COLS)))]
    return {
        "shift_align": [_tpl(fam, "rescued_inline", _sa_rescued_inline, "strat")],          # (`rescued_series` is out: REMOVED_R9)
        "bfill": [mk("rescued_limit", _bf_rescued_limit), mk("rescued_assign", _bf_rescued_assign)],
        "event_knowledge": [_tpl(fam, "rescued_search", _ev_rescued_search, "events"), _tpl(fam, "rescued_loop", _ev_rescued_loop, "events")],
        "fill_close_open": [_tpl(fam, f"rescued_{s}", _fc_rescued(s), "fill") for s in ("where", "mask", "numpy")],
        "index_gather": [mk("rescued", _ig_rescued)],
        "dataflow_shift": [mk("rescued", _df_rescued)],
        "lagged_helper_net": [mk("balanced", _lhn_balanced)],
        "zero_phase_filter": [mk("rescued", _zpf_rescued)],
        "expanding_vs_full_pipe": [mk("rescued", _pipe_rescued)],
        "index_expr_slice": [mk("rescued_loop", _ix_rescued_loop), mk("rescued_comp", _ix_rescued_comp)],
    }.get(fam, [])


def _own_structural(fam: str) -> list:
    return {"asof_merge_direction": [_tpl(fam, "backward", _as_structural)],
            "full_sample_rank": _structural("full_sample_rank")[:1] * 8 + _structural("full_sample_rank")[1:],
            "reversed_pass": _structural("reversed_pass") + [_tpl("reversed_pass", "unnumbered", _rp_unnumbered)] * 8,
            "visible_partial": _structural("visible_partial") + [_tpl("visible_partial", "plain", _vpa_plain)] * 2,
            "expanding_vs_full_pipe": [_tpl(fam, "structural", _pipe_structural)],
            "index_expr_slice": []}.get(fam, None)


def train_templates() -> dict:
    out = {}
    for fam in TRAIN_FAMILIES5:
        own = _own_structural(fam)
        structural = _structural(fam) if own is None else own
        if fam in VISIBLE5:
            out[fam] = structural
        else:
            out[fam] = _spread(structural, _rescued_templates(fam), RESCUE_SHARE[fam])
        out[fam] = [_with_project_decoy(t) for t in out[fam]]
    return out


def dev_templates() -> dict:
    out = {f: _structural(f) for f in T.DEV_FAMILIES}
    out["self_join_key_offset"] = [_tpl("self_join_key_offset", "merge", _sj_make("merge")), _tpl("self_join_key_offset", "join", _sj_make("join"))]
    out["resample_closed_label"] = [_tpl("resample_closed_label", "resample", _rs_make)]
    return out


def _ut(name: str, make, kind: str = "feature") -> Template:
    make.indexed = True
    return Template(f"{name}/run5", name, kind, make, True)


def train_unclear_templates() -> dict:
    new = {"omitted_env_setting": _ut("omitted_env_setting", _u_env_setting), "omitted_classattr_base": _ut("omitted_classattr_base", _u_classattr_base),
           "omitted_dict_override": _ut("omitted_dict_override", _u_dict_override), "omitted_helper_source": _ut("omitted_helper_source", _u_helper_source)}
    return {u: (new[u] if u in new else T.UNCLEAR_TEMPLATES[u]) for u in TRAIN_UNCLEAR5}


def dev_unclear_templates() -> dict:
    new = {"unclear_sort_key": _ut("unclear_sort_key", _u_sort_key)}
    return {u: (new[u] if u in new else T.UNCLEAR_TEMPLATES[u]) for u in DEV_UNCLEAR5}


# ------------------------------------------------------------------------------------------------------ the measures: rescued pairs, meta.scope

def ast_sites(a, b) -> int:
    """The number of places where two syntax trees differ (a changed constant, operator, name, or a node of another kind, is one place; a list of another length is one)."""
    if type(a) is not type(b):
        return 1
    if isinstance(a, ast.AST):
        return sum(ast_sites(getattr(a, f, None), getattr(b, f, None)) for f in a._fields)
    if isinstance(a, list):
        return 1 if len(a) != len(b) else sum(ast_sites(x, y) for x, y in zip(a, b))
    return 0 if a == b else 1


def pair_sites(code_a: str, code_b: str) -> int:
    try:
        return ast_sites(ast.parse(code_a), ast.parse(code_b))
    except SyntaxError:
        return -1


# a primitive that, read alone, looks like a leak: a negative shift or difference, a centered window, a reversal, a backward fill, a roll, a zero-phase filter, a same-length convolution,
# a group's last value, a bar's `[-1]`, a rank, a bucket cut, a forward / nearest as-of match, a gradient, a sort, an index sum, a full-sample statistic of the series
SUSPICIOUS_TOKENS = (r"shift\(\s*-", r"(diff|pct_change)\(\s*-", r"center\s*=\s*True", r"\[::-1\]|np\.flip\(", r"\bbfill\b", r"interpolate\(", r"np\.roll\(",
                     r"\b(filtfilt|sosfiltfilt)\b", r"mode='same'", r"\.last\(", r"\[-1\]", r"\.tail\(", r"qcut|pd\.cut", r"\blag\([^()]*,\s*-",
                     r"transform\('(mean|max|last|sum|min|median)'\)", r"direction='(forward|nearest)'", r"np\.gradient", r"sort_values\(", r"np\.argsort",
                     r"\b(i|idx|j) \+ ", r"np\.arange\([^)]*\)\) \+ ", r"searchsorted\(", r"(?<![\w)\]])x\.(mean|std|max|min|median|sum|quantile)\(")
_SUSPICIOUS = re.compile("|".join(SUSPICIOUS_TOKENS))


def _decoy_heads() -> set:
    """The decoy lines of the stock `c2_tasks` pools (a line no output depends on, drawn into both twins by `_two`), without their comments."""
    heads = set()
    for nm in dir(T):
        if nm.endswith("_DECOYS"):
            for d in getattr(T, nm):
                heads.add(d.split("  #")[0].strip())
    return heads


_DECOYS_ALL = _decoy_heads()


def _logic_text(code: str) -> str:
    """The code a reader weighs: no comments, no imports, no stock decoy lines (read by `scope_of`)."""
    out = []
    for line in code.splitlines():
        s = line.split("  #")[0].strip()
        if not s or s.startswith(("#", "import ", "from ")) or s in _DECOYS_ALL:
            continue
        out.append(s)
    return "\n".join(out)


# ------------------------------------------------------------------------------------------------------ live code: def-use over the syntax tree
# A statement is live when what it binds or writes into reaches the value the entry function returns (`feature`, `backtest`, `decide`, `split`), through the
# statements after it (a loop's body also through its next pass). A def or a class is live when its name is read by live code; a live class is live as a whole.
# `dead_bindings` names every assignment, def and class that is not live; `live_text` is the text of the live statements (a compound statement by its header).

ENTRIES = ("feature", "backtest", "decide", "split")


def _bound_in(node) -> set:
    """The names a lambda or a comprehension inside `node` binds for itself (they are no reads of the code around them)."""
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Lambda):
            a = n.args
            out |= {x.arg for x in a.posonlyargs + a.args + a.kwonlyargs} | {x.arg for x in (a.vararg, a.kwarg) if x}
        elif isinstance(n, ast.comprehension):
            out |= {t.id for t in ast.walk(n.target) if isinstance(t, ast.Name)}
    return out


def _uses(node) -> set:
    """The names `node` reads."""
    if node is None:
        return set()
    loads = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    return loads - _bound_in(node)


def _target(t) -> tuple:
    """(names bound, names read, names written into) by an assignment target: `a` binds a; `a[i] = v` and `a.b = v` write into a (and read a, i)."""
    if isinstance(t, ast.Name):
        return {t.id}, set(), set()
    if isinstance(t, ast.Starred):
        return _target(t.value)
    if isinstance(t, (ast.Tuple, ast.List)):
        b, r, w = set(), set(), set()
        for e in t.elts:
            eb, er, ew = _target(e)
            b, r, w = b | eb, r | er, w | ew
        return b, r, w
    base = t
    while isinstance(base, (ast.Subscript, ast.Attribute)):
        base = base.value
    return set(), _uses(t), ({base.id} if isinstance(base, ast.Name) else set())


def _free(fn) -> set:
    """The names a def or a class reads from outside it."""
    if isinstance(fn, ast.ClassDef):
        return _uses(fn)
    a = fn.args
    params = {x.arg for x in a.posonlyargs + a.args + a.kwonlyargs} | {x.arg for x in (a.vararg, a.kwarg) if x}
    local = params | {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    local |= {n.name for n in ast.walk(fn) if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n is not fn}
    reads = set()
    for d in a.defaults + [x for x in a.kw_defaults if x is not None] + fn.decorator_list:
        reads |= _uses(d)
    for s in fn.body:
        reads |= _uses(s) - local
    return reads


def _receiver(call) -> str | None:
    f = call.func
    if not isinstance(f, ast.Attribute):
        return None
    base = f.value
    while isinstance(base, (ast.Subscript, ast.Attribute)):
        base = base.value
    return base.id if isinstance(base, ast.Name) else None


def _live_block(stmts: list, live: set, marks: set, defs: list) -> set:
    """Backward over a block: `live` holds the names read after it; marks (by id) the statements whose effect reaches them, puts every live def on `defs`, and returns
    the names read before the block."""
    live = set(live)
    for s in reversed(stmts):
        if isinstance(s, ast.Return):
            marks.add(id(s))
            live = _uses(s.value)                                     # (nothing after a return is reached)
        elif isinstance(s, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            b, r, w = set(), set(), set()
            for t in (s.targets if isinstance(s, ast.Assign) else [s.target]):
                tb, tr, tw = _target(t)
                b, r, w = b | tb, r | tr, w | tw
            if (b | w) & live:
                marks.add(id(s))
                aug = isinstance(s, ast.AugAssign)
                live = (live - (set() if aug else b)) | r | w | _uses(s.value) | (b if aug else set())
        elif isinstance(s, ast.Expr):
            if isinstance(s.value, ast.Call) and _receiver(s.value) in live:      # (a call that writes into a live name: `out.append(v)`)
                marks.add(id(s))
                live |= _uses(s.value)
        elif isinstance(s, (ast.For, ast.AsyncFor, ast.While)):
            head = _uses(s.iter) if isinstance(s, (ast.For, ast.AsyncFor)) else _uses(s.test)
            carry = set(live)
            for _ in range(len(s.body) + 3):                            # (the body's next pass reads what this pass writes: to the fixed point)
                inner = _live_block(s.body, carry, marks, defs)
                if inner <= carry:
                    break
                carry |= inner
            after = _live_block(s.orelse, live, marks, defs)
            if any(id(x) in marks for b_ in s.body for x in ast.walk(b_)):
                marks.add(id(s))
                carry = (carry - (_target(s.target)[0] if isinstance(s, (ast.For, ast.AsyncFor)) else set())) | head
            live = carry | after
        elif isinstance(s, (ast.If, ast.With, ast.AsyncWith, ast.Try)):
            parts = [s.body] + ([s.orelse] if hasattr(s, "orelse") else []) + ([h.body for h in s.handlers] if isinstance(s, ast.Try) else []) \
                + ([s.finalbody] if isinstance(s, ast.Try) else [])
            ins = [_live_block(p, live, marks, defs) for p in parts]
            if any(id(x) in marks for p in parts for b_ in p for x in ast.walk(b_)):
                marks.add(id(s))
                head = _uses(s.test) if isinstance(s, ast.If) else set().union(*(_uses(i) for i in s.items)) if isinstance(s, (ast.With, ast.AsyncWith)) else set()
                live = set().union(*ins) | head
        elif isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if s.name in live:
                marks.add(id(s))
                defs.append(s)
                live = (live - {s.name}) | _free(s)
        elif isinstance(s, (ast.Import, ast.ImportFrom)):
            names = {(a.asname or a.name).split(".")[0] for a in s.names}
            if names & live:
                marks.add(id(s))
                live -= names
        elif isinstance(s, (ast.Raise, ast.Assert)):
            marks.add(id(s))
            live |= _uses(s)
    return live


def _liveness(code: str):
    """(module tree, ids of the live statements); None when the code does not parse."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    marks: set = set()
    defs: list = []
    entries = {s.name for s in tree.body if isinstance(s, ast.FunctionDef) and s.name in ENTRIES}
    _live_block(tree.body, entries, marks, defs)
    done: set = set()
    while defs:
        d = defs.pop()
        if id(d) in done:
            continue
        done.add(id(d))
        if isinstance(d, ast.ClassDef):
            marks |= {id(x) for x in ast.walk(d)}                     # (a live class is live as a whole: its attributes are its value)
        else:
            _live_block(d.body, set(), marks, defs)
    return tree, marks


_BINDING = (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _dead_walk(stmts: list, marks: set, module: bool, out: list) -> None:
    for s in stmts:
        if isinstance(s, _BINDING) and id(s) not in marks:
            out.append((s.lineno, module, s))
            continue                                                  # (the inside of a dead def is not named again)
        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _dead_walk(s.body, marks, False, out)
        elif isinstance(s, (ast.For, ast.AsyncFor, ast.While, ast.If, ast.With, ast.AsyncWith, ast.Try)):
            for p in (getattr(s, "body", []), getattr(s, "orelse", []), getattr(s, "finalbody", [])):
                _dead_walk(p, marks, False, out)


def dead_bindings(code: str) -> list:
    """(line, at module level, statement text) of every assignment, def and class whose value never reaches the entry function's output; None when the code does not parse."""
    lv = _liveness(code)
    if lv is None:
        return None
    tree, marks = lv
    out: list = []
    _dead_walk(tree.body, marks, True, out)
    return [(ln, mod, ast.unparse(s).split("\n")[0]) for ln, mod, s in sorted(out, key=lambda t: t[0])]


def _head_text(s) -> str:
    if isinstance(s, (ast.For, ast.AsyncFor)):
        return f"for {ast.unparse(s.target)} in {ast.unparse(s.iter)}:"
    if isinstance(s, (ast.If, ast.While)):
        return ast.unparse(s.test)
    if isinstance(s, (ast.With, ast.AsyncWith)):
        return ", ".join(ast.unparse(i) for i in s.items)
    if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return f"def {s.name}({ast.unparse(s.args)}):"
    if isinstance(s, ast.Try):
        return "try:"
    return ast.unparse(s)


def live_text(code: str) -> str:
    """The text of the live statements of `code` (a compound statement by its header, a live class whole), in reading order; "" when it does not parse."""
    lv = _liveness(code)
    if lv is None:
        return ""
    tree, marks = lv
    rows = []
    for n in ast.walk(tree):
        if isinstance(n, ast.stmt) and id(n) in marks:
            rows.append((n.lineno, n.col_offset, _head_text(n)))
    return "\n".join(t for _l, _c, t in sorted(rows))


# ------------------------------------------------------------------------------------------------------ no-op spellings
# An operation that returns its operand unchanged: `x * 1`, `x / 1`, `x // 1`, `x ** 1`, `1 * x`, `x + 0`, `0 + x`, `x - 0`, `--x`, `+x`, an identity slice (`[::1]`, `[:]`,
# `[0:]`, `[0::1]`), a slice to the full length of its own series (`x[:len(x)]`, `x[:x.size]`, `x[:len(x.index)]`, `x[:x.shape[0]]`, `x.iloc[:len(x)]`,
# `x.to_numpy()[:len(x)]`), `.shift(0)`, `np.roll(x, 0)`, and two adjacent shifts that cancel (`x.shift(-k).shift(k)`, `x.shift(k).shift(-k)`).

def _const(n, v) -> bool:
    return isinstance(n, ast.Constant) and not isinstance(n.value, bool) and isinstance(n.value, (int, float)) and n.value == v


_VIEWS = ("iloc", "loc", "values", "array", "index")


def _series_root(n) -> str:
    """The text of the series a view or length reads: `x` for `x`, `x.iloc`, `x.values`, `x.to_numpy()`, `x.index`."""
    while True:
        if isinstance(n, ast.Attribute) and n.attr in _VIEWS:
            n = n.value
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "to_numpy" and not n.args:
            n = n.func.value
        else:
            return ast.unparse(n)


def _full_length_of(n, root: str) -> bool:
    """`n` is the length of the series `root`: `len(root)`, `len(root.index)`, `root.size`, `root.shape[0]`."""
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "len" and len(n.args) == 1:
        return _series_root(n.args[0]) == root
    if isinstance(n, ast.Attribute) and n.attr == "size":
        return _series_root(n.value) == root
    if isinstance(n, ast.Subscript) and _const(n.slice, 0) and isinstance(n.value, ast.Attribute) and n.value.attr == "shape":
        return _series_root(n.value.value) == root
    return False


def _shift_of(n):
    """(receiver, k) for `receiver.shift(k)` with a literal k (a negative literal too); None otherwise."""
    if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "shift"):
        return None
    args = list(n.args) + [k.value for k in n.keywords if k.arg == "periods"]
    if len(args) != 1:
        return None
    a = args[0]
    if isinstance(a, ast.UnaryOp) and isinstance(a.op, ast.USub) and isinstance(a.operand, ast.Constant) and isinstance(a.operand.value, int):
        return n.func.value, -a.operand.value
    if isinstance(a, ast.Constant) and isinstance(a.value, int) and not isinstance(a.value, bool):
        return n.func.value, a.value
    return None


def _noop(n) -> bool:
    outer = _shift_of(n)
    if outer is not None:
        inner = _shift_of(outer[0])
        if inner is not None and inner[1] + outer[1] == 0 and inner[1] != 0:
            return True
    if isinstance(n, ast.BinOp):
        op = type(n.op).__name__
        if op in ("Mult", "Div", "FloorDiv", "Pow") and _const(n.right, 1):
            return True
        if op == "Mult" and _const(n.left, 1):
            return True
        if op in ("Add", "Sub") and _const(n.right, 0):
            return True
        return op == "Add" and _const(n.left, 0)
    if isinstance(n, ast.UnaryOp):
        return isinstance(n.op, ast.UAdd) or (isinstance(n.op, ast.USub) and isinstance(n.operand, ast.UnaryOp) and isinstance(n.operand.op, ast.USub))
    if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Slice):
        sl = n.slice
        head = (sl.lower is None or _const(sl.lower, 0)) and (sl.step is None or _const(sl.step, 1))
        return head and (sl.upper is None or _full_length_of(sl.upper, _series_root(n.value)))
    if isinstance(n, ast.Call):
        name = n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id if isinstance(n.func, ast.Name) else ""
        args = list(n.args) + [k.value for k in n.keywords if k.arg in ("periods", "shift")]
        if name == "shift" and len(args) == 1 and _const(args[0], 0):
            return True
        return name == "roll" and len(n.args) >= 2 and _const(n.args[1], 0)
    return False


def noop_sites(code: str) -> list:
    """The text of every no-op operation in `code`; None when it does not parse."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    return [ast.unparse(n) for n in ast.walk(tree) if _noop(n)]


# ------------------------------------------------------------------------------------------------------ whole-series statistics (M2, repair 6)
# A statistic of the whole series (its mean, median, std, var, quantile, min, max, sum or rank) reads every row, the future too: the stock families (full_sample_scale,
# full_sample_rank, cumulative_share, qcut_bucket) label it LEAK. No CLEAN item of a run-5 template may hold one in its live code, unless it is taken inside an explicitly
# bounded window: on a `.rolling(...)`, `.expanding()`, `.ewm(...)` or `.resample(...)` object, on a slice with an explicit bound (`x[lo:hi]`), or on the window argument
# of a function that such an object applies (`.apply(lambda w: ...)`, and a `.pipe` / `.apply` of a series made of that window only).

WHOLE_STATS = frozenset({"mean", "median", "std", "var", "quantile", "min", "max", "sum", "rank"})
_NP_WHOLE_STATS = WHOLE_STATS - {"rank"} | {"percentile", "amin", "amax", "argsort", "nanmean", "nanmedian", "nanstd", "nanvar", "nanquantile", "nanpercentile",
                                            "nanmin", "nanmax", "nansum"}
_STAT_WINDOWS = ("rolling", "expanding", "ewm", "resample")


def _is_window(n) -> bool:
    """`n` is a window: a `<series>.rolling(...)`, `.expanding(...)`, `.ewm(...)` or `.resample(...)` object, or a slice with an explicit bound (`x[lo:hi]`, `x.iloc[:hi]`,
    not `x[:]`, `x[0:]` or `x[:len(x)]`)."""
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in _STAT_WINDOWS:
        return True
    if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Slice):
        sl = n.slice
        full_up = sl.upper is None or _full_length_of(sl.upper, _series_root(n.value))
        return not (full_up and (sl.lower is None or _const(sl.lower, 0)))
    return False


def _row_wise(call) -> bool:
    return any(k.arg == "axis" and isinstance(k.value, ast.Constant) and k.value.value in (1, "columns") for k in call.keywords)


def whole_series_stats(code: str) -> list:
    """The text of every whole-series statistic in the live code of `code` (see above); None when it does not parse."""
    lv = _liveness(code)
    if lv is None:
        return None
    tree, marks = lv
    parent = {id(c): n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}

    def live(n) -> bool:
        while n is not None and not isinstance(n, ast.stmt):
            n = parent.get(id(n))
        return n is not None and id(n) in marks

    def window_args(n) -> set:
        """The argument names of the window functions around `n`: a lambda that a window object applies, or that a series made of window arguments only pipes or applies."""
        while n is not None and not isinstance(n, ast.Lambda):
            n = parent.get(id(n))
        if n is None:
            return set()
        p = parent.get(id(n))
        outer = window_args(p)
        if isinstance(p, ast.Call) and isinstance(p.func, ast.Attribute) and p.func.attr in ("apply", "agg", "aggregate", "pipe"):
            recv = p.func.value
            names = {m.id for m in ast.walk(recv) if isinstance(m, ast.Name)} - {"np", "pd"}
            if (_is_window(recv) and p.func.attr != "pipe") or (names and names <= outer):
                return outer | {a.arg for a in n.args.args}
        return outer

    out = []
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)) or _row_wise(n):
            continue
        f = n.func
        if isinstance(f.value, ast.Name) and f.value.id == "np":
            if f.attr not in _NP_WHOLE_STATS or not n.args:
                continue
            subject = n.args[0]
        elif f.attr in WHOLE_STATS:
            subject = f.value
        else:
            continue
        if _is_window(subject) or not live(n):
            continue
        names = {m.id for m in ast.walk(subject) if isinstance(m, ast.Name)} - {"np", "pd"}
        if not names or names <= window_args(n):                               # (a constant, or the window itself)
            continue
        out.append(ast.unparse(n))
    return out


def whole_stat_offenders(items: list) -> list:
    """(id, template, statistic) for every whole-series statistic in a CLEAN item of a run-5 template."""
    return [(i["id"], i["template"], t) for i in items if i.get("truth") == "CLEAN" and is_run5_item(i) for t in (whole_series_stats(i["code"]) or [])]


# ------------------------------------------------------------------------------------------------------ rescued pairs

def suspicious_ops(code: str) -> set:
    """The suspicious primitives (`SUSPICIOUS_TOKENS`) that the LIVE code of `code` holds."""
    text = live_text(code)
    return {tk for tk in SUSPICIOUS_TOKENS if re.search(tk, text)}


def is_rescued(leak_code: str, clean_code: str) -> bool:
    """A rescued pair: the twins differ at one place of the syntax tree, the live code of the CLEAN twin holds a suspicious primitive (made causal by the code around it), and
    every suspicious primitive of the CLEAN twin's live code is in the LEAK twin's live code too (the same primitive, with its context corrupted): it flows into what both return."""
    clean_ops = suspicious_ops(clean_code)
    return pair_sites(leak_code, clean_code) == 1 and bool(clean_ops) and clean_ops <= suspicious_ops(leak_code)


_FAMILY_SCOPE = {"shift_align": "row", "full_sample_scale": "glob", "bfill": "row", "event_knowledge": "row", "fill_close_open": "row", "centered_window": "win",
                 "reversed_pass": "glob", "future_shift_feature": "row", "group_aggregate": "grp", "index_gather": "row", "full_sample_rank": "glob",
                 "convolution_same": "win", "shift_chain_cancel": "row", "dataflow_shift": "row", "reverse_in_function": "glob", "anchor_last": "grp",
                 "window_then_shift": "win", "mask_then_agg": "glob", "roll_wrap": "row", "zero_phase_filter": "glob", "asof_merge_direction": "row",
                 "expanding_vs_full_pipe": "glob", "index_expr_slice": "win", "sort_then_cumulate": "glob", "slice_peek": "win", "label_rolling": "win",
                 "gradient_central": "row", "cumulative_share": "glob", "qcut_bucket": "glob", "lagged_helper_net": "win", "self_join_key_offset": "row",
                 "resample_closed_label": "grp"}


def scope_of(item: dict) -> str:
    """meta.scope: how much of the series the lookahead (or its absence) reaches: one neighbouring row (row), a window (win), a group (grp) or the whole sample (glob).
    By family; the families that read a helper, a setting, a config or a callable (the visible_* and UNCLEAR kinds) by what the code does with it."""
    fam = item["family"]
    if fam in _FAMILY_SCOPE:
        return _FAMILY_SCOPE[fam]
    code = _logic_text(item["code"])
    if re.search(r"groupby|transform\(|resample\(", code):
        return "grp"
    if re.search(r"rolling\(|center|smooth|convolve|window", code):
        return "win"
    if re.search(r"expanding\(|\.mean\(\)|\.std\(\)|scale|rank|sort_values|cumsum|\.max\(\)|\.min\(\)", code):
        return "glob"
    return "row"


# ------------------------------------------------------------------------------------------------------ cousins: what a pair's one difference is made of

def _tokens(node) -> tuple:
    """The method / function / attribute names, operator kinds and numpy / pandas references a (sub)tree is made of, without variable names and constants."""
    names = [n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)] + [type(n.op).__name__ for n in ast.walk(node) if isinstance(n, (ast.BinOp, ast.UnaryOp))]
    names += [n.id for n in ast.walk(node) if isinstance(n, ast.Name) and n.id in ("np", "pd")]
    return tuple(sorted(set(names)))


def _leaf_statements(tree) -> list:
    return [n for n in ast.walk(tree) if isinstance(n, ast.stmt) and not isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef, ast.For, ast.If, ast.With, ast.Import, ast.ImportFrom))]


def diff_signature(leak_code: str, clean_code: str):
    """What a pair's one difference is made of: for every statement that differs between the twins, the token sets (`_tokens`) of its leaky and its clean form, so a
    changed constant is seen inside the statement that holds it. None for code that does not parse. Two pairs with the same signature are AST cousins."""
    try:
        a, b = _leaf_statements(ast.parse(leak_code)), _leaf_statements(ast.parse(clean_code))
    except SyntaxError:
        return None
    if len(a) != len(b):
        return (("unaligned",), ())
    pairs = sorted({(_tokens(x), _tokens(y)) for x, y in zip(a, b) if ast.dump(x) != ast.dump(y)})
    return tuple(pairs)


# ------------------------------------------------------------------------------------------------------ cousins: one normal form for every way of writing a mechanism
# A train template is a cousin of a Dev-Hard5 family when a reader sees the same mechanism, however it is written. `_Norm` evaluates the entry function's return value into a tree of
# operations on the series: every way of moving a series in time is one operation (SH: `shift`, `lag`, `delay`, `diff`, `pct_change`, `np.roll`, a slice or `iloc` offset, a padded
# `np.r_` / `np.concatenate`, `rolling(k + 1).apply(first element)`), a `fillna` / `ffill` / `astype` / `to_numpy` / `copy` wrapper is no operation, an aggregate after a window is
# one operation (WSTAT), a column and a `ret` column that is a `pct_change` of the close are one series (V), a call of a function the snippet defines is the function's body,
# names, constants, arithmetic with a constant and dead code are gone. Two trees are compared by their path signatures (every downward chain of up to three operators).
# A similarity below COUSIN_TAU is no cousin; COUSIN_TAU is set from `control_report` (respelled draws of the Dev-Hard5 families' own templates: all must be flagged) and from
# `negative_report` (the stock train templates that are no cousin: none may be flagged), never from the templates this file adds.

COUSIN_TAU = 0.875
_MOVE_NAMES = frozenset(("shift", "lag", "delay", "tshift", "roll"))
_DIFF_NAMES = frozenset(("diff", "pct_change"))
_IDENT_METHODS = frozenset(("fillna", "ffill", "astype", "to_numpy", "to_frame", "copy", "set_axis", "reset_index", "squeeze", "tolist", "infer_objects", "dropna"))
_IDENT_ATTRS = frozenset(("iloc", "loc", "values", "T", "index", "array"))
_IDENT_FUNCS = frozenset(("float", "int", "list", "asarray", "array", "Series", "tuple", "ravel", "ascontiguousarray", "copy"))
_PAD_FUNCS = frozenset(("concatenate", "append", "hstack", "vstack", "pad", "r_"))
_CONST_MAKERS = frozenset(("zeros", "full", "ones", "empty", "nan", "full_like", "zeros_like", "nan_to_num"))
_AGGS = frozenset(("mean", "median", "var", "std", "skew", "kurt", "kurtosis", "max", "min", "sum", "count", "quantile", "sem", "prod", "first", "last", "nanmean", "nanmedian",
                   "nanstd", "nanvar", "nansum", "nanmax", "nanmin", "agg", "aggregate"))
_WINDOWS = frozenset(("rolling", "expanding", "ewm"))
_CUMS = frozenset(("cumsum", "cumprod", "cummax", "cummin", "cumcount"))
_BUILTINS = frozenset(("len", "range", "min", "max", "abs", "sum", "sorted", "enumerate", "zip", "round", "bool", "str", "isinstance", "print", "all", "any", "reversed"))
_ARITH = frozenset(("Add", "Sub", "Mult", "Div", "Pow", "Mod", "FloorDiv"))
_COMMUTE = frozenset(("Add", "Mult", "BitAnd", "BitOr", "Eq", "NotEq"))
_LEAF_V, _LEAF_N, _LEAF_S = ("V",), ("N",), ("S",)
_BORING = frozenset(("B", "SH", "SHF", "SHB", "DF", "F", "A", "COL", "IDX", "seq", "Dict", "DataFrame", "assign", "rename", "set_index", "Add", "Sub", "Mult", "Div", "USub", "Not", "mul", "add",
                     "sub", "div", "abs", "clip", "sign", "log", "sqrt", "exp", "If", "BitAnd", "BitOr", "Pow", "Mod", "Invert", "UAdd", "to_frame", "round", "where", "mask", "isna", "notna"))


def _isconst(t) -> bool:
    return t in (_LEAF_N, _LEAF_S) or bool(t and t[0] in _CONST_MAKERS)


def _txt(t) -> str:
    return t[0] if len(t) == 1 else t[0] + "(" + ",".join(_txt(c) for c in t[1:]) + ")"


def _negative(node, params: dict | None = None) -> bool | None:
    """True for a literal or named bar count written with a minus sign (`-3`, `-ahead`), False for a plain one, None when it is not an integer expression. A parameter of a function the
    snippet defines is the argument it was called with (`params`)."""
    if isinstance(node, ast.Name) and params and node.id in params:
        return _negative(params[node.id])
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return True
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value < 0
    return False if isinstance(node, ast.Name) else None


class _Norm:
    """The normalised value of a snippet's entry function. With `fwd`, a move carries its direction (SHF: ahead, SHB: back, SH: unknown); without, every move is SH."""

    def __init__(self, tree, fwd: bool = False):
        self.fwd = fwd
        self.fenv: dict = {}
        self.depth = 0
        self.params: dict = {}                     # the arguments of the call being inlined, by parameter name
        self.callable_forward = False              # a function the snippet defines (and calls) looks ahead by itself: a reversed pass, a literal negative shift or a centred window in its body
        self.stmts: list = []                      # (dump, tree) of the entry function's statements, in order
        self.ret = _LEAF_V
        self.entry = None
        mod_env: dict = {}
        for st in tree.body:
            if isinstance(st, ast.FunctionDef):
                self.fenv[st.name] = st
                self.entry = st
            elif isinstance(st, (ast.Assign, ast.AnnAssign)):
                self._assign(st, mod_env, record=False)
        self.mod_env = mod_env
        env = dict(mod_env)
        if self.entry is not None:
            for a in self.entry.args.args:
                env[a.arg] = _LEAF_V
            self._run(self.entry.body, env, record=True)
        else:
            self._run([s for s in tree.body if not isinstance(s, ast.FunctionDef)], env, record=True)
        self.final_ret = self.ret

    # ---- statements
    def _assign(self, st, env, record):
        if st.value is None:
            return
        t = self.expr(st.value, env)
        for tg in (st.targets if isinstance(st, ast.Assign) else [st.target]):
            self._bind(tg, t, env)
            if isinstance(tg, ast.Name) and (isinstance(st.value, ast.Constant) or (isinstance(st.value, ast.UnaryOp) and isinstance(st.value.operand, ast.Constant))):
                self.params[tg.id] = st.value                          # a number held in a name (`k = -1`) is the number where the name is used
        if record:
            self.stmts.append((ast.dump(st), t))

    def _bind(self, tg, t, env):
        if isinstance(tg, ast.Name):
            env[tg.id] = t
        elif isinstance(tg, (ast.Tuple, ast.List)):
            for e in tg.elts:
                self._bind(e, t, env)
        elif isinstance(tg, ast.Subscript) and isinstance(tg.value, ast.Name):
            env[tg.value.id] = ("SETIDX", env.get(tg.value.id, _LEAF_V), t)

    def _run(self, body, env, record):
        for st in body:
            if isinstance(st, (ast.Assign, ast.AnnAssign)):
                self._assign(st, env, record)
            elif isinstance(st, ast.AugAssign):
                t = self.expr(st.value, env)
                if isinstance(st.target, ast.Name):
                    env[st.target.id] = (type(st.op).__name__, env.get(st.target.id, _LEAF_V), t)
                if record:
                    self.stmts.append((ast.dump(st), t))
            elif isinstance(st, ast.Return) and st.value is not None:
                t = self.expr(st.value, env)
                self.ret = t
                if record:
                    self.stmts.append((ast.dump(st), t))
            elif isinstance(st, ast.For):
                self._bind(st.target, _LEAF_V, env)
                self._run(st.body, env, record)
            elif isinstance(st, (ast.While, ast.If, ast.With, ast.Try)):
                for blk in ("body", "orelse", "finalbody"):
                    self._run(getattr(st, blk, []) or [], env, record)
            elif isinstance(st, ast.FunctionDef):
                self.fenv.setdefault(st.name, st)
            elif isinstance(st, ast.Expr) and record:
                self.stmts.append((ast.dump(st), self.expr(st.value, env)))

    # ---- expressions
    def expr(self, n, env):
        if isinstance(n, ast.Constant):
            return _LEAF_N if isinstance(n.value, (int, float)) and not isinstance(n.value, bool) else (_LEAF_S if isinstance(n.value, str) else ("K",))
        if isinstance(n, ast.Name):
            return env[n.id] if n.id in env else (_LEAF_N if n.id in ("nan", "inf", "pi") else _LEAF_V)
        if isinstance(n, ast.Attribute):
            c = self.expr(n.value, env)
            if n.attr in _IDENT_ATTRS:
                return c
            if n.attr in ("nan", "inf", "pi", "e") and isinstance(n.value, ast.Name) and n.value.id in ("np", "numpy", "math"):
                return _LEAF_N
            return ("A", c) if not _isconst(c) else c
        if isinstance(n, ast.Subscript):
            return self._subscript(n, env)
        if isinstance(n, ast.Call):
            return self._call(n, env)
        if isinstance(n, ast.BinOp):
            return self._nary(type(n.op).__name__, [n.left, n.right], env)
        if isinstance(n, ast.UnaryOp):
            c = self.expr(n.operand, env)
            return c if _isconst(c) or isinstance(n.op, (ast.USub, ast.UAdd)) else (type(n.op).__name__, c)
        if isinstance(n, ast.Compare):
            return self._nary("Cmp" + "".join(type(o).__name__ for o in n.ops), [n.left, *n.comparators], env)
        if isinstance(n, ast.BoolOp):
            return self._nary(type(n.op).__name__, n.values, env)
        if isinstance(n, ast.IfExp):
            return self._nary("If", [n.body, n.orelse], env)
        if isinstance(n, ast.Lambda):
            e2 = dict(env)
            for a in n.args.args:
                e2[a.arg] = ("W",)
            return ("Lam", self.expr(n.body, e2))
        if isinstance(n, (ast.Tuple, ast.List, ast.Set)):
            kids = [k for k in (self.expr(e, env) for e in n.elts) if not _isconst(k)]
            return ("seq", *kids) if kids else _LEAF_S
        if isinstance(n, ast.Dict):
            kids = [k for k in (self.expr(v, env) for v in n.values if v is not None) if not _isconst(k)]
            return ("Dict", *kids) if kids else _LEAF_S
        if isinstance(n, (ast.ListComp, ast.GeneratorExp, ast.SetComp)):
            e2 = dict(env)
            for g in n.generators:
                self._bind(g.target, _LEAF_V, e2)
            return ("comp", self.expr(n.elt, e2))
        if isinstance(n, ast.Starred):
            return self.expr(n.value, env)
        if isinstance(n, ast.JoinedStr):
            return _LEAF_S
        kids = [self.expr(c, env) for c in ast.iter_child_nodes(n) if isinstance(c, ast.expr)]
        return (type(n).__name__, *[k for k in kids if not _isconst(k)])

    def _nary(self, tag, nodes, env):
        kept = [k for k in (self.expr(x, env) for x in nodes) if not _isconst(k)]
        if not kept:
            return _LEAF_N
        if len(kept) == 1 and tag in _ARITH:
            return kept[0]                         # `x * 2.0 + 1.0` is x: a constant operand changes no mechanism
        if tag in _COMMUTE:
            kept.sort(key=_txt)
        return (tag, *kept)

    def _move(self, series, amount_node):
        if not self.fwd:
            return ("SH", series)
        neg = _negative(amount_node, self.params) if amount_node is not None else None
        own = isinstance(amount_node, ast.UnaryOp) and not (isinstance(amount_node.operand, ast.Name) and amount_node.operand.id in self.params) or isinstance(amount_node, ast.Constant)
        if self.depth and neg and own:
            self.callable_forward = True
        return ("SH" if neg is None else "SHF" if neg else "SHB", series)

    def _subscript(self, n, env):
        sl = n.slice
        if isinstance(n.value, ast.Attribute) and n.value.attr == "r_" or (isinstance(n.value, ast.Name) and n.value.id == "r_"):
            return self._pad([self.expr(e, env) for e in (sl.elts if isinstance(sl, ast.Tuple) else [sl])])
        base = self.expr(n.value, env)
        if isinstance(sl, ast.Slice):
            if sl.lower is None and sl.upper is None and sl.step is None:
                return base
            if sl.lower is None and sl.upper is None:
                self.callable_forward |= bool(self.depth) and self.fwd
                return ("REV", base)
            if not self.fwd:
                return ("SH", base)
            if sl.upper is None and sl.lower is not None:
                return ("SHF" if _negative(sl.lower) is False else "SH", base)           # `x[k:]`: bar t holds bar t + k
            return ("SHB" if sl.lower is None and _negative(sl.upper) else "SH", base)    # `x[:-k]`: bar t holds bar t - k
        if isinstance(sl, ast.Tuple) and any(isinstance(e, ast.Slice) for e in sl.elts):
            return ("SH", base)
        if isinstance(sl, ast.Constant) and isinstance(sl.value, str):
            return _LEAF_V if (base == _LEAF_V or base[0] == "A") else ("COL", base)
        if isinstance(sl, ast.List):
            return ("COL", base)
        idx = self.expr(sl, env)
        return ("IDX", base) if _isconst(idx) else ("GATHER", base, idx)

    @staticmethod
    def _pad(kids):
        kids = [k for k in kids if not _isconst(k)]
        return kids[0] if len(kids) == 1 else (("PAD", *kids) if kids else _LEAF_N)

    @staticmethod
    def _kwtokens(call):
        return [("kw:" + k.arg + ("=" + repr(k.value.value) if isinstance(k.value, ast.Constant) and isinstance(k.value.value, (bool, str)) else ""),) for k in call.keywords if k.arg is not None]

    def _call(self, n, env):
        f = n.func
        is_method = isinstance(f, ast.Attribute)
        name = f.attr if is_method else (f.id if isinstance(f, ast.Name) else "?")
        module = is_method and isinstance(f.value, ast.Name) and f.value.id in ("np", "pd", "math", "numpy", "pandas", "scipy", "signal")
        if is_method and isinstance(f.value, ast.Attribute) and f.value.attr in ("signal", "linalg"):
            module = True
        if isinstance(f, ast.Name) and name in self.fenv and self.depth < 4:
            return self._inline(self.fenv[name], n, env)
        if isinstance(f, ast.Name) and name in env and env[name][0].startswith("PARTIAL:") and self.depth < 4:
            return self._inline(self.fenv[env[name][0][8:]], n, env)
        args = [self.expr(a, env) for a in n.args]
        recv = self.expr(f.value, env) if is_method and not module else None
        series = recv if recv is not None else (args[0] if args else _LEAF_V)
        rest = args if recv is not None else args[1:]
        amount = (n.args[0] if recv is not None else n.args[1] if len(n.args) > 1 else None) if n.args else None
        for k in n.keywords:
            if k.arg in ("periods", "shift", "lag"):
                amount = k.value
        if name == "sliding_window_view":
            return ("WIN", args[0] if args else series)
        if name in _AGGS and module and args and args[0][0] == "WIN":
            return ("WSTAT", args[0][1])
        if name in _MOVE_NAMES:
            return self._move(series, amount)
        if name in _DIFF_NAMES:
            if self.fwd and _negative(amount, self.params) is True:
                return ("SHF", series)
            return series if series == _LEAF_V else ("DF", series)
        if name in _WINDOWS and recv is not None:
            kwc = [k for k in self._kwtokens(n) if k[0].startswith("kw:center")]
            self.callable_forward |= bool(self.depth) and self.fwd and ("kw:center=True",) in kwc
            return ("WIN", series, *kwc)
        if name in _CUMS and recv is not None:
            return ("WSTAT", series)
        if name in _AGGS and recv is not None and not module:
            return ("WSTAT", recv[1], *recv[2:]) if recv[0] == "WIN" else ("AGG", recv)
        if name == "partial" and n.args and isinstance(n.args[0], ast.Name) and n.args[0].id in self.fenv:
            return ("PARTIAL:" + n.args[0].id,)
        if recv is not None and name in _IDENT_METHODS:
            return recv
        if recv is None and name in _IDENT_FUNCS:
            return series
        if name in _PAD_FUNCS and (module or not is_method):
            flat = []
            for a, an in zip(args, n.args):
                flat += [self.expr(e, env) for e in an.elts] if isinstance(an, (ast.Tuple, ast.List)) else [a]
            return self._pad(flat)
        if name == "apply" and recv is not None and recv[0] == "WIN":                                  # (a window with a keyword keeps it: `center=True`)
            if n.args and isinstance(n.args[0], ast.Lambda):
                b = n.args[0].body
                if isinstance(b, ast.Subscript) and isinstance(b.slice, (ast.Constant, ast.UnaryOp)):          # `rolling(k + 1).apply(lambda v: v[0])`: the bar k back
                    return recv[1] if isinstance(b.slice, ast.UnaryOp) else ("SHB" if self.fwd else "SH", recv[1])
            return ("WSTAT", recv[1], *recv[2:])
        if name == "reindex" and recv is not None and not any(k.arg == "method" for k in n.keywords):
            return recv
        if name == "assign" and recv is not None:
            return ("assign", recv, *[k for k in (self.expr(kw.value, env) for kw in n.keywords) if not _isconst(k)])
        kids = [a for a in rest if not _isconst(a)]
        kw = self._kwtokens(n)
        kids += [k for k in (self.expr(x.value, env) for x in n.keywords if x.arg is not None) if not _isconst(k)]
        if recv is None and not is_method and not module:
            if name in _BUILTINS:
                return ("B", *[a for a in args if not _isconst(a)])
            if len(n.args) == 2 and not n.keywords and _isconst(args[1]):
                return self._move(args[0], n.args[1])          # `f(s, k)` with a function the snippet does not define: a lag
            return ("F", *args[:1], *[k for k in kids if k not in args[:1]])
        head = (name, series) if recv is not None or args else (name,)
        return (*head, *kw, *kids)

    def _inline(self, fn, call, env):
        self.depth += 1
        try:
            e2 = dict(self.mod_env)
            params = [a.arg for a in fn.args.args]
            for p, a in zip(params, call.args):
                e2[p] = self.expr(a, env)
            for p in params:
                e2.setdefault(p, _LEAF_N)
            saved, self.ret = self.ret, _LEAF_V
            saved_params = self.params
            self.params = {**saved_params, **{p: saved_params.get(a.id, a) if isinstance(a, ast.Name) else a for p, a in zip(params, call.args)}}
            self._run(fn.body, e2, record=False)
            out, self.ret, self.params = self.ret, saved, saved_params
            return out
        finally:
            self.depth -= 1


def norm_body(code: str, fwd: bool = False):
    try:
        return _Norm(ast.parse(code), fwd)
    except (SyntaxError, RecursionError):
        return None


def body_tree(code: str, fwd: bool = False):
    """The normalised value the snippet's entry function returns (None for code that does not parse)."""
    nm = norm_body(code, fwd)
    return None if nm is None else nm.final_ret


def tree_nodes(t):
    yield t
    for c in t[1:]:
        yield from tree_nodes(c)


def comparable(t) -> bool:
    """A tree is compared when it shows a mechanism and not one bare operation: at least one operation that is not plumbing (arithmetic, selection and a bare name are plumbing) and two
    operations or moves in all (or one operation with a keyword that settles it: `closed='left'`, `center=True`), or a call of an unknown function on the data. `WSTAT(V)` (a rolling mean) is
    in every feature there is."""
    nodes = list(tree_nodes(t))
    ops = [n for n in nodes if len(n) > 1 and n[0] not in _BORING and not n[0].startswith(("kw:", "Cmp"))]
    moves = [n for n in nodes if n[0] in ("SH", "SHF", "SHB")]
    return (bool(ops) and (len(ops) + len(moves) >= 2 or any(n[0].startswith("kw:") for n in nodes))) or (t[0] == "F" and all(len(c) == 1 for c in t[1:]))


def tree_sig(t, k: int = 3) -> frozenset:
    """Every downward chain of up to k operators of a tree."""
    out: set = set()

    def walk(node):
        paths = {(node[0],)}
        for c in node[1:]:
            for p in walk(c):
                paths.add((node[0], *p[: k - 1]))
        out.update("/".join(p) for p in paths)
        return paths
    walk(t)
    return frozenset(out)


def tree_sim(a: frozenset, b: frozenset) -> float:
    return len(a & b) / len(a | b) if (a or b) else 0.0


def pivot_trees(leak_code: str, clean_code: str) -> list:
    """The normalised trees of the statements that differ between the twins (the comparable ones, both twins'), or those of the whole bodies when the pivot is a bare constant."""
    a, b = norm_body(leak_code), norm_body(clean_code)
    if a is None or b is None:
        return []
    out: list = []
    if len(a.stmts) == len(b.stmts):
        for (da, ta), (db, tb) in zip(a.stmts, b.stmts):
            if da != db:
                out += [t for t in (ta, tb) if comparable(t)]
    return out or [t for t in (a.final_ret, b.final_ret) if comparable(t)]


# --- the mechanisms of the Dev-Hard5 families, as predicates on a normalised tree (a second, direction-aware reading of the code: `fwd`)

def _carries_moved(t) -> bool:
    """True when the value of `t` is a series moved ahead (SHF), or built from one by arithmetic, a window or a call (a `where` / `mask` condition does not count)."""
    if t[0] == "SHF":
        return True
    kids = t[1:2] if t[0] in ("where", "mask") else t[1:]
    return any(_carries_moved(c) for c in kids)


def _stat_of_moved(t) -> bool:
    """label_rolling: a rolling / expanding / ewm / cumulative statistic of a series that was moved ahead."""
    return any(n[0] == "WSTAT" and any(_carries_moved(c) for c in n[1:]) for n in tree_nodes(t))


def _quantile_bucket(t) -> bool:
    """qcut_bucket: a quantile bucket (`qcut`, `cut`), or a rank over a window."""
    return any(n[0] in ("qcut", "cut") or (n[0] == "rank" and len(n) > 1 and n[1][0] == "WIN") for n in tree_nodes(t))


def _resample(t) -> bool:
    """resample_closed_label: a resample (the bucket's stamp is its `closed` / `label`)."""
    return any(n[0] == "resample" for n in tree_nodes(t))


def _self_join(t) -> bool:
    """self_join_key_offset: a frame merged or joined with a version of itself."""
    return any(n[0] in ("merge", "join") for n in tree_nodes(t))


# --- the Dev-Hard5 constructs, found in the syntax tree (the final definition of a cousin) ----------------------------------------------------------------------------------------------
# A template this file adds is a cousin of a Dev-Hard5 family when its DECISIVE step (the construct whose change flips the truth) uses that family's construct, in any spelling:
#   resample_closed_label: time-bucketing (`resample`, `pd.Grouper`, a `groupby` on a floor division of a time key, a bucket stamp `ts // w * w`) where the stamp, `closed` / `label`, or a shift by
#                          the bucket width decides;
#   self_join_key_offset:  aligning a frame or series to itself through arithmetic on a time key (`merge`, `merge_asof`, `join`, `map`, `reindex`, a dict lookup) where that arithmetic decides
#                          (it differs between the twins);
#   qcut_bucket:           a quantile or rank bucketing or ranking (`qcut`, `cut`, `digitize`, `rank`, `rankdata`, a double `argsort`, a rank written as `expanding().apply(lambda w: (w <= w[-1]).mean())`);
#   visible_callable:      a function defined in view and called by name whose body (a negative shift, a reversal, `center=True`, an `iloc[k:]`) or default argument decides the direction;
#   label_rolling:         a windowed aggregate (`rolling` / `expanding` / `ewm` with a statistic, `agg`, `aggregate`, `apply`, `sliding_window_view`, a cumulative sum) of a forward-moved series.
# The detectors read the tree (calls, keywords, subscripts, arithmetic, the names a value was bound to), never a name string.

_TIME_NAMES = frozenset(("ts", "t", "time", "date", "timestamp", "stamp", "bar", "t0", "idx_time"))
_FWD_CALLS = frozenset(("shift", "tshift", "lag", "delay", "diff", "pct_change"))
_KEY_CALLS = frozenset(("merge", "merge_asof", "join", "map", "reindex", "get", "replace"))
_RANK_CALLS = frozenset(("qcut", "cut", "digitize", "rank", "rankdata", "percentileofscore"))


def _parse(code: str):
    try:
        return ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return None


class _Bind(ast.NodeTransformer):
    """The tree with each name replaced by the value it was bound to (once, up to a depth), so that a value that went through a name is seen where it is used."""

    def __init__(self, env: dict, depth: int = 4):
        self.env, self.depth = env, depth

    def visit_Name(self, node):
        if self.depth > 0 and isinstance(node.ctx, ast.Load) and node.id in self.env:
            v = copy.deepcopy(self.env[node.id])
            return _Bind({k: x for k, x in self.env.items() if k != node.id}, self.depth - 1).visit(v)
        return node


def _bindings(tree) -> dict:
    env: dict = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            env[node.targets[0].id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            env[node.target.id] = node.value
    return env


def _statements(tree) -> list:
    """Every expression the snippet computes, with its names bound (the value of every assignment, return and expression statement, outermost first)."""
    env = _bindings(tree)
    out = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.Return, ast.Expr, ast.AugAssign)) and getattr(node, "value", None) is not None:
            out.append(_Bind(env).visit(copy.deepcopy(node.value)))
    return out


def _call_name(c) -> str | None:
    return c.func.attr if isinstance(c.func, ast.Attribute) else (c.func.id if isinstance(c.func, ast.Name) else None)


def _timeish(n) -> bool:
    for s in ast.walk(n):
        if isinstance(s, ast.Subscript) and isinstance(s.slice, ast.Constant) and isinstance(s.slice.value, str) and s.slice.value in _TIME_NAMES:
            return True
        if isinstance(s, ast.Name) and s.id in _TIME_NAMES:
            return True
        if isinstance(s, ast.Attribute) and s.attr in ("index",):
            return True
    return False


def _key_arith(n) -> list:
    """The arithmetic (a sum or a difference) on a time key found in the tree, as source text."""
    out = []
    for s in ast.walk(n):
        if isinstance(s, ast.BinOp) and isinstance(s.op, (ast.Add, ast.Sub)) and (_timeish(s.left) != _timeish(s.right)):
            out.append(ast.unparse(s))
    return out


def _floor_bucket(n) -> bool:
    for s in ast.walk(n):
        if isinstance(s, ast.BinOp) and isinstance(s.op, ast.FloorDiv) and _timeish(s.left):
            return True
        if isinstance(s, ast.Call) and _call_name(s) in ("floor", "ceil") and _timeish(s):
            return True
    return False


def _resample_signature(tree) -> list:
    """The time-bucketing calls whose stamp, closed / label or shift can decide (empty when the snippet buckets time in no such way)."""
    sig = []
    for e in _statements(tree):
        for s in ast.walk(e):
            if isinstance(s, ast.Call):
                nm = _call_name(s)
                if nm in ("resample", "Grouper"):
                    sig.append(ast.unparse(s))
                elif nm == "shift" and isinstance(s.func, ast.Attribute):
                    inner = s.func.value
                    if any(isinstance(t, ast.Call) and _call_name(t) == "groupby" and any(_floor_bucket(a) for a in t.args) for t in ast.walk(inner)):
                        sig.append(ast.unparse(s))                      # a group aggregate of a time bucket, read back by a shift
                elif nm in ("transform", "agg", "aggregate", "apply", "first", "last") and isinstance(s.func, ast.Attribute):
                    inner = s.func.value
                    stamp = nm in ("first", "last") or any(isinstance(a, ast.Constant) and a.value in ("first", "last") for a in s.args) or any(
                        isinstance(a, ast.Lambda) and any(isinstance(q, ast.Subscript) and isinstance(q.slice, (ast.Constant, ast.UnaryOp)) for q in ast.walk(a)) for a in s.args)
                    if stamp and any(isinstance(t, ast.Call) and _call_name(t) == "groupby" and any(_floor_bucket(a) for a in t.args) for t in ast.walk(inner)):
                        sig.append(ast.unparse(s))                      # the first / last value of a time bucket: its stamp
            if isinstance(s, ast.BinOp) and isinstance(s.op, ast.Mult) and isinstance(s.left, ast.BinOp) and isinstance(s.left.op, ast.FloorDiv) and _timeish(s.left.left):
                sig.append(ast.unparse(s))                             # a bucket stamp `(ts // w) * w`
    return sorted(set(sig))


def _self_join_signature(tree) -> list:
    """The key arithmetic on a time key that feeds a merge / join / map / reindex / `get`, or sits in the keys of a dict or in the index of a series built from the data (source text, names bound)."""
    sig = []
    for e in _statements(tree):
        for s in ast.walk(e):
            if isinstance(s, ast.Call):
                nm = _call_name(s)
                if nm in _KEY_CALLS or nm == "dict":
                    sig += _key_arith(s)
                elif nm in ("Series", "DataFrame"):
                    sig += [a for k in s.keywords if k.arg == "index" for a in _key_arith(k.value)]
            elif isinstance(s, (ast.Dict, ast.DictComp)):
                sig += _key_arith(s)
    return sorted(set(sig))


def _is_rank_lambda(lam) -> bool:
    """`lambda w: (w <= w[-1]).mean()` and its kin: a comparison against a value of the window, counted (a rank written out)."""
    has_cmp = any(isinstance(s, ast.Compare) for s in ast.walk(lam.body))
    has_count = any(isinstance(s, ast.Call) and _call_name(s) in ("mean", "sum", "count_nonzero", "count") for s in ast.walk(lam.body))
    return has_cmp and has_count


def _rank_construct(tree) -> bool:
    for s in ast.walk(tree):
        if isinstance(s, ast.Call):
            nm = _call_name(s)
            if nm in _RANK_CALLS:
                return True
            if nm == "argsort" and any(isinstance(a, ast.Call) and _call_name(a) == "argsort" for a in ast.walk(s) if a is not s):
                return True
            if nm == "apply" and any(isinstance(a, ast.Lambda) and _is_rank_lambda(a) for a in s.args):
                return True
    return False


def _negative_value(n, defaults: dict) -> bool:
    if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
        return True
    if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
        return n.value < 0
    if isinstance(n, ast.Name) and n.id in defaults:
        return _negative_value(defaults[n.id], {})
    return False


def _looks_ahead(fn) -> bool:
    """A function's body (with its default arguments) reads ahead: a negative shift, a centred window, a reversal, a slice that starts after the bar."""
    args = fn.args
    pos = args.args[len(args.args) - len(args.defaults):]
    defaults = {a.arg: d for a, d in zip(pos, args.defaults)} | {a.arg: d for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is not None}
    for s in ast.walk(fn):
        if isinstance(s, ast.Call):
            nm = _call_name(s)
            arg = s.args[0] if s.args else next((k.value for k in s.keywords if k.arg in ("periods", "shift", "lag")), None)
            if nm in _FWD_CALLS and arg is not None and _negative_value(arg, defaults):
                return True
            if nm == "roll" and len(s.args) > 1 and _negative_value(s.args[1], defaults):
                return True
            for k in s.keywords:
                if k.arg == "center" and ((isinstance(k.value, ast.Constant) and k.value.value is True) or (isinstance(k.value, ast.Name) and isinstance(defaults.get(k.value.id), ast.Constant) and defaults[k.value.id].value is True)):
                    return True
            if nm == "flip":
                return True
        if isinstance(s, ast.Subscript) and isinstance(s.slice, ast.Slice):
            sl = s.slice
            if sl.step is not None and _negative_value(sl.step, {}):
                return True
            if sl.lower is not None and sl.upper is None and sl.step is None and isinstance(sl.lower, ast.Constant) and isinstance(sl.lower.value, int) and sl.lower.value > 0:
                return True
    return False


def _visible_callable(tree) -> bool:
    defs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    if len(defs) < 2:
        return False
    entry = list(defs)[-1] if "feature" not in defs else "feature"
    called = {_call_name(c) for fn in defs.values() for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
    called |= {c.func.id for c in ast.walk(tree) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
    return any(nm in defs and nm != entry and _looks_ahead(defs[nm]) for nm in called)


def _stat_of_moved_code(code: str) -> bool:
    nm = norm_body(code, fwd=True)
    return nm is not None and any(_stat_of_moved(t) for t in [nm.final_ret] + [t for _d, t in nm.stmts])


def constructs_of(leak: str, clean: str | None = None) -> list:
    """The Dev-Hard5 families whose construct is in this snippet (or pair of twins): label_rolling, qcut_bucket and visible_callable when either twin shows the construct;
    resample_closed_label when a twin buckets time by a stamp, `closed` / `label` or a shift; self_join_key_offset when the key arithmetic of a join / map / reindex is there and (given a
    pair) is not the same in both twins, so that it is what decides."""
    twins = [c for c in (leak, clean) if c is not None]
    trees = [_parse(c) for c in twins]
    found: set = set()
    for code, tree in zip(twins, trees):
        if tree is None:
            continue
        if _stat_of_moved_code(code):
            found.add("label_rolling")
        if _rank_construct(tree):
            found.add("qcut_bucket")
        if _visible_callable(tree):
            found.add("visible_callable")
    ok = [t for t in trees if t is not None]
    if any(_resample_signature(t) for t in ok):
        found.add("resample_closed_label")
    sj = [_self_join_signature(t) for t in ok]
    if any(sj) and (len(sj) == 1 or sj[0] != sj[1]):
        found.add("self_join_key_offset")
    return sorted(found)




# --- the construct controls: real snippets (a pair of twins each) that use a Dev-Hard5 construct in a spelling the five families' own templates do not, and the templates removed from Train
# for being cousins; `constructs_of` must name the family of every one of them

def _snip(lines: list, head: str = "") -> str:
    return head + "def feature(df):\n    x = df['close']\n" + "".join(f"    {ln}\n" for ln in lines) + "    return out.to_frame('out')\n"


def _pair_snip(tmpl: list, a: str, b: str, head: str = "") -> tuple:
    return _snip([ln.replace("@", a) for ln in tmpl], head.replace("@", a)), _snip([ln.replace("@", b) for ln in tmpl], head.replace("@", b))


_SWV = "np.lib.stride_tricks.sliding_window_view"
CONSTRUCT_CONTROLS = {
    # label_rolling: a windowed aggregate of a forward-moved return
    "rolling_agg_var": ("label_rolling", *_pair_snip(["ret = x.pct_change().shift(-1)@", "out = ret.rolling(5).agg('var')"], "", ".shift(1)")),
    "rolling_aggregate_np_var": ("label_rolling", *_pair_snip(["ret = x.pct_change().shift(-1)@", "out = ret.rolling(5).aggregate(np.var)"], "", ".shift(1)")),
    "sliding_window_view_mean": ("label_rolling", *_pair_snip(["ret = x.pct_change().shift(-1)@.fillna(0.0)", f"v = {_SWV}(ret.to_numpy(), 5)", "out = pd.Series(np.r_[np.full(4, np.nan), v.mean(axis=1)], index=x.index)"], "", ".shift(1)")),
    "sliding_window_view_np_std": ("label_rolling", *_pair_snip(["ret = x.pct_change().shift(-1)@.fillna(0.0)", f"v = {_SWV}(ret.to_numpy(), 5)", "out = pd.Series(np.r_[np.full(4, np.nan), np.std(v, axis=1)], index=x.index)"], "", ".shift(1)")),
    "shift_amount_in_a_variable": ("label_rolling", *_pair_snip(["k = @", "out = x.pct_change().shift(k).rolling(5).mean()"], "-1", "1")),
    "expanding_apply_of_forward": ("label_rolling", *_pair_snip(["ret = x.pct_change().shift(-1)@", "out = ret.expanding().apply(lambda w: w.max() - w.min(), raw=True)"], "", ".shift(1)")),
    "ewm_of_forward_numpy_roll": ("label_rolling", *_pair_snip(["ret = pd.Series(np.roll(x.pct_change().to_numpy(), -1)@, index=x.index)", "out = ret.ewm(span=5).mean()"], "", "")),
    "windowed_cumsum": ("label_rolling", *_pair_snip(["ret = x.pct_change().shift(-1)@", "c = ret.cumsum()", "out = c - c.shift(5)"], "", ".shift(1)")),
    # qcut_bucket: a quantile or rank bucketing or ranking, full against causal
    "floor_of_rank": ("qcut_bucket", _snip(["out = np.floor(x.rank(pct=True) * 4)"]), _snip(["out = np.floor(x.expanding().rank(pct=True) * 4)"])),
    "digitize_on_quantiles": ("qcut_bucket", _snip(["out = pd.Series(np.digitize(x, np.quantile(x, [0.25, 0.5, 0.75])), index=x.index)"]),
                              _snip(["out = x.expanding().apply(lambda w: np.digitize(w[-1], np.quantile(w, [0.25, 0.5, 0.75])), raw=True)"])),
    "double_argsort": ("qcut_bucket", _snip(["out = pd.Series(np.argsort(np.argsort(x.to_numpy())) / len(x), index=x.index)"]), _snip(["out = x.expanding().apply(lambda w: (w <= w[-1]).mean(), raw=True)"])),
    "rolling_rank_written_out": ("qcut_bucket", _snip(["out = x.rolling(20).apply(lambda w: (w < w[-1]).sum() / len(w), raw=True)"]), _snip(["out = x.rolling(20).mean()"])),
    "qcut_labels": ("qcut_bucket", _snip(["out = pd.qcut(x, 4, labels=False)"]), _snip(["out = x.rolling(20).apply(lambda w: pd.qcut(w, 4, labels=False)[-1], raw=False)"])),
    # resample_closed_label: time-bucketing where the stamp, closed / label or a shift by the width decides
    "groupby_floor_div_shift": ("resample_closed_label", *_pair_snip(["out = x.groupby(df['ts'] // 8).transform('mean').shift(@)"], "2", "8")),
    "grouper_closed_label": ("resample_closed_label", *_pair_snip(["out = x.groupby(pd.Grouper(freq='4h', closed='left', label='@')).transform('last')"], "left", "right")),
    "resample_closed_label": ("resample_closed_label", *_pair_snip(["out = x.resample('4h', closed='@', label='@').last().reindex(x.index, method='ffill')"], "right", "left")),
    "bucket_stamp_by_floor_division": ("resample_closed_label", *_pair_snip(["stamp = (df['ts'] // 4) * 4", "out = x.groupby(stamp).transform('last').shift(@)"], "1", "4")),
    # self_join_key_offset: the frame or series aligned to itself through arithmetic on a time key
    "merge_asof_on_shifted_key": ("self_join_key_offset", *_pair_snip(["left = pd.DataFrame({'t': df['ts'] @ 2})", "right = pd.DataFrame({'t': df['ts'], 'v': x})", "out = pd.merge_asof(left, right, on='t')['v']"], "-", "+")),
    "dict_map_on_shifted_key": ("self_join_key_offset", *_pair_snip(["d = dict(zip(df['ts'] @ 3, x))", "out = df['ts'].map(d)"], "+", "-")),
    "reindex_on_shifted_key": ("self_join_key_offset", *_pair_snip(["out = pd.Series(x.to_numpy(), index=df['ts'] @ 2).reindex(df['ts'])"], "-", "+")),
    "merge_of_a_shifted_copy": ("self_join_key_offset", *_pair_snip(["out = df.merge(df.assign(ts=df['ts'] @ 2), on='ts')['close']"], "-", "+")),
    # visible_callable: a function defined in view and called by name
    "callable_iloc_slice": ("visible_callable", _snip(["out = peek(x)"], "def peek(s):\n    return s.iloc[2:].reindex(s.index)\n\n\n"), _snip(["out = peek(x)"], "def peek(s):\n    return s.iloc[:-2].reindex(s.index)\n\n\n")),
    "callable_default_k": ("visible_callable", *_pair_snip(["out = lagged(x)"], "-2", "2", "def lagged(s, k=@):\n    return s.shift(k)\n\n\n")),
    "callable_centered_default": ("visible_callable", *_pair_snip(["out = smooth(x)"], "True", "False", "def smooth(s, w=5, mid=@):\n    return s.rolling(w, center=mid).mean()\n\n\n")),
    "callable_reversed_body": ("visible_callable", _snip(["out = run(x)"], "def run(s):\n    return s[::-1].cummax()[::-1]\n\n\n"), _snip(["out = run(x)"], "def run(s):\n    return s.cummax()\n\n\n")),
    "callable_negative_shift": ("visible_callable", _snip(["out = nxt(x)"], "def nxt(s):\n    return s.shift(-1)\n\n\n"), _snip(["out = nxt(x)"], "def nxt(s):\n    return s.shift(1)\n\n\n")),
}
# the snippets that use none of the constructs (their decisive step is another one); `constructs_of` must name no family for any of them
CONSTRUCT_NEGATIVES = {
    "causal_rolling_of_a_lag": _pair_snip(["out = x.pct_change().shift(@).rolling(5).mean()"], "1", "2"),
    "group_transform_without_a_shift": _pair_snip(["out = x.groupby(df['ts'] // 8).transform('@')"], "mean", "median"),
    "asof_direction_only": _pair_snip(["left = pd.DataFrame({'t': df['ts'] + 0.5})", "right = pd.DataFrame({'t': df['ts'], 'v': x})", "out = pd.merge_asof(left, right, on='t', direction='@')['v']"], "forward", "backward"),
    "full_against_expanding_scale": (_snip(["out = (x - x.mean()) / x.std()"]), _snip(["out = (x - x.expanding().mean()) / x.expanding().std()"])),
    "mask_of_the_future": _pair_snip(["out = x.where(x.shift(@) > 0).rolling(5).mean()"], "-1", "1"),
    "causal_helper_in_view": _pair_snip(["out = smooth(x)"], "5", "8", "def smooth(s):\n    return s.rolling(@).mean()\n\n\n"),
    "centered_window_in_place": (_snip(["out = x.rolling(5, center=True).mean()"]), _snip(["out = x.rolling(5).mean()"])),
    "searchsorted_publication_lag": (_snip(["known = df['ts'].to_numpy() + 2", "out = np.searchsorted(known, df['ts'].to_numpy())"]), _snip(["known = df['ts'].to_numpy() + 4", "out = np.searchsorted(known, df['ts'].to_numpy())"])),
}
# the templates this branch removed for being cousins, kept so that the detector is shown to flag them
REMOVED_H1 = {"group_aggregate/rescued": ("resample_closed_label", _grp_make("group_aggregate")), "anchor_last/rescued": ("resample_closed_label", _grp_make("anchor_last")),
              "asof_merge_direction/nearest": ("self_join_key_offset", _as_nearest), "asof_merge_direction/forward": ("self_join_key_offset", _as_forward),
              "full_sample_rank/numpy_one": ("qcut_bucket", _fr_numpy)}
# repair 9 (the lead's ruling): `shift_align/rescued_series` is out of the rotation. Under the strat detector only its LEAK twins with lead == gap (the position reads bar t's
# return) execute as leaks, so every LEAK twin kept has a pivot integer equal to the other, shared bar count: inside the template the inverse equal-constant rule scored
# about 0.85, hidden in the family's average. Kept as the control the per-template M1 guard must flag (`removed_m1_control`).
REMOVED_R9 = {"shift_align/rescued_series": _tpl("shift_align", "rescued_series", _sa_rescued_series, "strat")}


def construct_control_report(n: int = 12) -> dict:
    """{name: {"family": the family it uses the construct of, "flagged": what `constructs_of` names for it (every draw of a removed template, the pair of a control)}}."""
    out = {name: {"family": fam, "flagged": constructs_of(lk, cl)} for name, (fam, lk, cl) in CONSTRUCT_CONTROLS.items()}
    for name, (fam, make) in REMOVED_H1.items():
        hits = [fam in constructs_of(d.leaky, d.clean) for d in (make(random.Random(f"h1/{name}/{i}")) for i in range(n))]
        out["removed:" + name] = {"family": fam, "flagged": [fam] if all(hits) else [], "draws": n, "flagged_draws": sum(hits)}
    return out


def construct_negative_report() -> dict:
    return {name: constructs_of(lk, cl) for name, (lk, cl) in CONSTRUCT_NEGATIVES.items()}


# --- the reference: draws of the Dev-Hard5 families' own templates

def is_new_template(tid: str) -> bool:
    """True for a template this file adds (one the sealed `c2_tasks` does not have)."""
    return tid not in {t.id for ts in T.TEMPLATES.values() for t in ts}


def new_train_templates() -> list:
    """The templates of Train this file adds, one per id (the rotation of a family repeats a template to weight it)."""
    seen: dict = {}
    for ts in train_templates().values():
        for t in ts:
            if is_new_template(t.id):
                seen.setdefault(t.id, t)
    return list(seen.values())


def _draws(tpl: Template, n: int, label: str) -> list:
    out = []
    for i in range(n):
        d = tpl.make(random.Random(f"{label}/{tpl.id}/{i}"))
        out.append((d.leaky, d.clean))
    return out


_REF_CACHE: dict = {}


def dev_hard_reference(n: int = 40) -> dict:
    """{family: {"bodies": [(tree, signature)], "pivots": [(tree, signature)]}} for the Dev-Hard5 families, from `n` draws of each of their templates."""
    if n not in _REF_CACHE:
        ref: dict = {}
        for f in DEV_HARD5:
            bodies: dict = {}
            pivots: dict = {}
            for t in dev_templates()[f]:
                for lk, cl in _draws(t, n, "cousin-ref"):
                    for code in (lk, cl):
                        tr = body_tree(code)
                        if tr is not None and comparable(tr):
                            bodies[tr] = tree_sig(tr)
                    for p in pivot_trees(lk, cl):
                        pivots[p] = tree_sig(p)
            ref[f] = {"bodies": list(bodies.items()), "pivots": list(pivots.items())}
        _REF_CACHE[n] = ref
    return _REF_CACHE[n]


def nearest(lk: str, cl: str, ref: dict) -> tuple:
    """(similarity, Dev-Hard5 family) of the Dev-Hard5 body or pivot tree nearest to a pair's body trees and pivot trees (0.0, None when nothing is comparable)."""
    best = (0.0, None)
    for trees, which in (([body_tree(lk), body_tree(cl)], "bodies"), (pivot_trees(lk, cl), "pivots")):
        for t in trees:
            if t is None or not comparable(t):
                continue
            s = tree_sig(t)
            for f, r in ref.items():
                for _rt, rs in r[which]:
                    best = max(best, (tree_sim(s, rs), f), key=lambda x: x[0])
    return best


def body_nearest(code: str, ref: dict) -> tuple | None:
    """(similarity, Dev-Hard5 family) of ONE snippet's body tree to the nearest stock Dev-Hard5 body tree; None when the body is not comparable."""
    t = body_tree(code)
    if t is None or not comparable(t):
        return None
    sig = tree_sig(t)
    return max(((tree_sim(sig, rs), f) for f, r in ref.items() for _rt, rs in r["bodies"]), key=lambda x: x[0], default=None)


def cousin_report(n: int = 30, ref: dict | None = None) -> dict:
    """For each template this file adds to Train: {"similarity": the nearest Dev-Hard5 tree's, "nearest": its family, "constructs": the Dev-Hard5 mechanisms its draws show}."""
    ref = ref or dev_hard_reference()
    out = {}
    for t in new_train_templates():
        best, mech = (0.0, None), set()
        for lk, cl in _draws(t, n, "cousin-new"):
            best = max(best, nearest(lk, cl, ref), key=lambda x: x[0])
            mech |= set(constructs_of(lk, cl))
        out[t.id] = {"similarity": round(best[0], 3), "nearest": best[1], "constructs": sorted(mech)}
    return out


def cousins_of(report: dict) -> list:
    """The templates of a `cousin_report` that are cousins: a similarity of COUSIN_TAU or more, or a Dev-Hard5 mechanism."""
    return sorted(k for k, v in report.items() if v["similarity"] >= COUSIN_TAU or v["constructs"])


def negative_report(n: int = 20, ref: dict | None = None) -> dict:
    """The stock train templates (those `c2_tasks` has): {id: {"similarity", "nearest", "constructs"}}; a template with no mechanism is a negative (it must stay below COUSIN_TAU)."""
    ref = ref or dev_hard_reference()
    out = {}
    for fam in tuple(T.TRAIN_FAMILIES) + MOVED_TO_TRAIN:
        for t in _structural(fam):
            best, mech = (0.0, None), set()
            for lk, cl in _draws(t, n, "cousin-neg"):
                best = max(best, nearest(lk, cl, ref), key=lambda x: x[0])
                mech |= set(constructs_of(lk, cl))
            out[t.id] = {"similarity": round(best[0], 3), "nearest": best[1], "constructs": sorted(mech)}
    return out


# --- the positive controls: a Dev-Hard5 draw respelled, which must still be seen

class _WrapFill(ast.NodeTransformer):
    n = 0

    def visit_Assign(self, node):
        self.generic_visit(node)
        if isinstance(node.value, (ast.Call, ast.BinOp, ast.Attribute)):
            node.value = ast.Call(ast.Attribute(node.value, "fillna", ast.Load()), [ast.Constant(0.0)], [])
            self.n += 1
        return node


class _WrapCast(ast.NodeTransformer):
    n = 0

    def visit_Assign(self, node):
        self.generic_visit(node)
        if isinstance(node.value, (ast.Call, ast.BinOp, ast.Attribute)):
            node.value = ast.parse(f"({ast.unparse(node.value)}).ffill().astype(float).copy()").body[0].value
            self.n += 1
        return node


class _RetAsPct(ast.NodeTransformer):
    n = 0

    def visit_Subscript(self, node):
        self.generic_visit(node)
        if isinstance(node.slice, ast.Constant) and node.slice.value == "ret" and isinstance(node.value, ast.Name):
            self.n += 1
            return ast.Call(ast.Attribute(ast.Subscript(node.value, ast.Constant("close"), ast.Load()), "pct_change", ast.Load()), [], [])
        return node


class _ReSpellShift(ast.NodeTransformer):
    def __init__(self, mode: str):
        self.mode, self.n = mode, 0

    def visit_Call(self, node):
        self.generic_visit(node)
        f = node.func
        if not (isinstance(f, ast.Attribute) and f.attr == "shift" and len(node.args) == 1 and not node.keywords):
            return node
        try:
            k = ast.literal_eval(node.args[0])
        except (ValueError, SyntaxError):
            return node
        if not isinstance(k, int) or k == 0 or (self.mode == "rollapply" and k < 0):
            return node
        r, ab = ast.unparse(f.value), abs(k)
        src = {"rollapply": f"({r}).rolling({ab + 1}).apply(lambda v: v[0], raw=True)",
               "pad": (f"pd.Series(np.r_[np.full({ab}, np.nan), ({r}).to_numpy()[:-{ab}]], index=({r}).index)" if k > 0
                       else f"pd.Series(np.r_[({r}).to_numpy()[{ab}:], np.full({ab}, np.nan)], index=({r}).index)"),
               "concat": (f"pd.Series(np.concatenate([np.full({ab}, np.nan), ({r}).to_numpy()[:-{ab}]]), index=({r}).index)" if k > 0
                          else f"pd.Series(np.concatenate([({r}).to_numpy()[{ab}:], np.full({ab}, np.nan)]), index=({r}).index)"),
               "npad": (f"pd.Series(np.pad(({r}).to_numpy()[:-{ab}], ({ab}, 0), constant_values=np.nan), index=({r}).index)" if k > 0
                        else f"pd.Series(np.pad(({r}).to_numpy()[{ab}:], (0, {ab}), constant_values=np.nan), index=({r}).index)"),
               "roll": f"np.roll(({r}), {k})",
               "iloc": (f"({r}).iloc[:-{ab}].set_axis(({r}).index[{ab}:]).reindex(({r}).index)" if k > 0
                        else f"({r}).iloc[{ab}:].set_axis(({r}).index[:-{ab}]).reindex(({r}).index)"),
               "helper": f"advance_bars({r}, {k})"}[self.mode]
        self.n += 1
        return ast.parse(src).body[0].value


class _RenameAll(ast.NodeTransformer):
    KEEP = {"df", "np", "pd", "math", "feature", "backtest", "self", "cls"}

    def visit_Name(self, node):
        return node if node.id in self.KEEP or node.id in dir(builtins) or node.id.isupper() else ast.copy_location(ast.Name("v_" + node.id[::-1], node.ctx), node)

    def visit_arg(self, node):
        if node.arg not in self.KEEP:
            node.arg = "v_" + node.arg[::-1]
        return node


class _WrapRead(ast.NodeTransformer):
    n = 0

    def visit_Assign(self, node):
        self.generic_visit(node)
        v = node.value
        if isinstance(v, ast.Subscript) and isinstance(v.slice, ast.Constant) and isinstance(v.value, ast.Name) and v.value.id == "df":
            self.n += 1
            node.value = ast.Call(ast.Name("tidy", ast.Load()), [v], [])
        return node


class _WrapReturn(ast.NodeTransformer):
    n = 0

    def visit_FunctionDef(self, node):
        self.generic_visit(node)
        for st in node.body:
            if isinstance(st, ast.Return) and st.value is not None:
                st.value = ast.BinOp(ast.BinOp(st.value, ast.Mult(), ast.Constant(2.0)), ast.Add(), ast.Constant(1.0))
                self.n += 1
        return node


def _unparsed(t) -> str:
    return ast.unparse(ast.fix_missing_locations(t))


def _control(visit, prefix: str = ""):
    def make(code: str):
        t = ast.parse(code)
        v = visit()
        t = v.visit(t)
        return prefix + _unparsed(t) if getattr(v, "n", 1) else None
    return make


def _control_noop(code: str):
    t = ast.parse(code)
    for node in t.body:
        if isinstance(node, ast.FunctionDef):
            node.body[:0] = ast.parse("audit_rows = len(df)\naudit_mean = df['close'].mean()").body
    return _unparsed(t)


_HELPER_DEF = "def advance_bars(s, n):\n    return s.shift(n)\n\n\n"
CONTROLS = {
    "inserted_fillna": _control(_WrapFill),
    "inserted_ffill_astype": _control(_WrapCast),
    "pct_change_for_ret": _control(_RetAsPct),
    "rolling_apply_shift": _control(lambda: _ReSpellShift("rollapply")),
    "numpy_pad": _control(lambda: _ReSpellShift("pad")),
    "numpy_pad_function": _control(lambda: _ReSpellShift("npad")),
    "numpy_concatenate": _control(lambda: _ReSpellShift("concat")),
    "np_roll": _control(lambda: _ReSpellShift("roll")),
    "iloc_slice": _control(lambda: _ReSpellShift("iloc")),
    "helper_call": _control(lambda: _ReSpellShift("helper"), _HELPER_DEF),
    "renamed_names": _control(_RenameAll),
    "extra_no_op_lines": _control_noop,
    "wrapped_read_helper": _control(_WrapRead, "def tidy(s):\n    return s.copy()\n\n\n"),
    "outer_arithmetic": _control(_WrapReturn),
}
FORWARD_CONTROLS = ("inserted_fillna", "inserted_ffill_astype", "pct_change_for_ret", "numpy_pad", "numpy_pad_function", "numpy_concatenate", "np_roll", "iloc_slice", "renamed_names", "extra_no_op_lines", "wrapped_read_helper", "outer_arithmetic")


def control_report(n: int = 6, ref: dict | None = None) -> dict:
    """{control: {"pairs": how many draws it could respell, "min": the lowest similarity to the Dev-Hard5 trees among them, "worst": the family of that draw, "by_family": {family: lowest}, 
    "mechanism_missed": the leaky respellings (of `FORWARD_CONTROLS`) of label_rolling in which the mechanism predicate saw nothing}}: each respelled pair is scored as a new template's pair is."""
    ref = ref or dev_hard_reference()
    out: dict = {}
    for name, fn in CONTROLS.items():
        low, worst, pairs, missed, fam_low = 1.0, None, 0, 0, {}
        for f in DEV_HARD5:
            for t in dev_templates()[f]:
                for lk, cl in _draws(t, n, "cousin-ctl"):
                    a, b = fn(lk), fn(cl)
                    if a is None and b is None:
                        continue
                    changed = [c for c, o in ((a, lk), (b, cl)) if c is not None and c != o]
                    a, b = a or lk, b or cl
                    pairs += 1
                    # each twin that the control respelled is scored ALONE (a twin it left as it was would match its stock draw trivially): the lowest body similarity among them; when no
                    # respelled body is comparable (a bare pivot), the pair's pivots and bodies
                    own = [r for r in (body_nearest(c, ref) for c in changed) if r is not None]
                    s = min(r[0] for r in own) if own else nearest(a, b, ref)[0]
                    fam_low[f] = min(s, fam_low.get(f, 1.0))
                    if s < low:
                        low, worst = s, f
                    if f == "label_rolling" and name in FORWARD_CONTROLS and fn(lk) is not None and "label_rolling" not in constructs_of(a):
                        missed += 1
        out[name] = {"pairs": pairs, "min": round(low, 3), "worst": worst, "by_family": {k: round(v, 3) for k, v in sorted(fam_low.items())}, "mechanism_missed": missed}
    return out


def calibration(n: int = 6) -> dict:
    """The numbers COUSIN_TAU stands between: the lowest similarity of any respelled Dev-Hard5 draw, the highest of any stock train template that shows no Dev-Hard5 mechanism, and the
    stock templates that do show one (they are the sealed generator's own; they are reported, not gated)."""
    ref = dev_hard_reference()
    ctl = control_report(n, ref)
    neg = negative_report(max(n, 10), ref)
    plain = {k: v for k, v in neg.items() if not v["constructs"]}
    top = max(plain.items(), key=lambda kv: kv[1]["similarity"])
    return {"control_min": min(v["min"] for v in ctl.values() if v["pairs"]), "negative_max": top[1]["similarity"], "negative_max_template": top[0],
            "stock_cousins": {k: v for k, v in sorted(neg.items()) if v["constructs"]}}


# ------------------------------------------------------------------------------------------------------ what a model could read off the data instead of the code
# R2: a constant on the pivot line must not tell the truth (the lead and the gap are drawn so that a given integer is as likely on a LEAK pivot as on a CLEAN one), in EVERY train family.
# R3: no dead code and no no-op spelling in the items of the run-5 templates (a), (b); the seal's pooled leave-one-family-out token / length AUC of Train, comments stripped, no
#     higher than run 4's (c). A project import does not tell UNCLEAR from decidable (the import balance).
# R4 (R4' ruling): a logistic model on the lowercased `CountVectorizer(min_df=2)` vocabulary, fitted on Train, tells UNCLEAR from decidable in Dev with an AUC no higher than
#     the same number for run 4's data (same code). No token that ORIGINATES in run-5 code (a run-5 template, a run-5 UNCLEAR kind, the run-5 project decoration), held by
#     R4_MIN_ITEMS items or more of a split, has P(UNCLEAR | token) above R4_TOKEN_CAP; every other token over the cap is reported with its source, not gated.

AUC_BAND = (0.35, 0.65)
NO_INTEGER = -1                                            # (a pivot line with no integer is the value below every integer: the missing integer is a cue like any other)
BALANCE_TOL = 0.05
_UINT = re.compile(r"(?<![\w.])\d+(?![\w.])")
_IMPORT_LINE = re.compile(r"^\s*(?:from|import)\s+(?:" + "|".join(PROJECT_ROOTS) + r")\b", re.M)
R4_MIN_ITEMS = 30
R4_TOKEN_CAP = 0.35                                        # (the base rate of UNCLEAR is 0.20 in each split)
R4_DESIGN_KINDS = {"unclear_partial": "visible_partial"}    # (RUN5_BLOCKLIST 3b, 14: its decidable twin is a train family, so in Dev no decidable item writes its call form)
R4_ORIGIN_DRAWS = 60                                        # (raw draws per template / kind that make up the vocabulary each source can write)
DATA4_DIR = Path("~/valedia-bigrun/tinker-c2r35/data4")                         # run 4's data (read-only references of R3c, R4 and the length gate); `--data4-dir` replaces it


def pivot_text(code: str, other: str) -> list:
    """The lines of `code` that its twin `other` does not have, in order."""
    a, b = code.splitlines(), other.splitlines()
    out = []
    for tag, i1, i2, _j1, _j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "equal":
            out += a[i1:i2]
    return out


def pivot_integers(code: str, other: str) -> list:
    """The unsigned integers written on the pivot lines of `code`, in reading order."""
    return [int(m.group()) for line in pivot_text(code, other) for m in _UINT.finditer(line)]


def auc(pos: list, neg: list) -> float | None:
    """P(a draw of `pos` is above a draw of `neg`), ties half; None when a side is empty."""
    if not pos or not neg:
        return None
    return sum(1.0 if p > q else 0.5 if p == q else 0.0 for p in pos for q in neg) / (len(pos) * len(neg))


_PICK = {"last": lambda v: v[-1] if v else NO_INTEGER, "first": lambda v: v[0] if v else NO_INTEGER, "max": lambda v: max(v) if v else NO_INTEGER}


def constant_aucs(items: list) -> dict:
    """{family: {"pairs": n, "no_integer": (LEAK pivots, CLEAN pivots) without an integer, "last": auc, "first": auc, "max": auc}}: how well the last, the first or the largest unsigned integer
    on a pair's pivot lines tells CLEAN (high) from LEAK, over EVERY pair (a pivot line with no integer counts as NO_INTEGER, below any integer; 0.5 = no information)."""
    by = {i["id"]: i for i in items}
    side: dict = {}
    for it in items:
        if it["truth"] != "LEAK" or it.get("twin") not in by:
            continue
        d = side.setdefault(it["family"], {"LEAK": [], "CLEAN": []})
        d["LEAK"].append(pivot_integers(it["code"], by[it["twin"]]["code"]))
        d["CLEAN"].append(pivot_integers(by[it["twin"]]["code"], it["code"]))
    return {fam: {"pairs": len(d["LEAK"]), "no_integer": (sum(not v for v in d["LEAK"]), sum(not v for v in d["CLEAN"])),
                  **{k: auc([f(v) for v in d["CLEAN"]], [f(v) for v in d["LEAK"]]) for k, f in _PICK.items()}} for fam, d in sorted(side.items())}


def auc_offenders(aucs: dict, gated: set) -> list:
    """(family, which, auc) for every gated family whose last / first / max integer is outside the band; a gated family with no pairs at all is an offender too."""
    lo, hi = AUC_BAND
    out = [(f, "missing", None) for f in sorted(gated - set(aucs))]
    return out + [(f, k, round(v[k], 3)) for f, v in aucs.items() if f in gated for k in _PICK if v[k] is not None and not lo <= v[k] <= hi]


def import_balance(items: list) -> dict:
    """{"import": (items, P(UNCLEAR)), "plain": (items, P(UNCLEAR))} for the items whose code imports from a stand-in project module and those that do not."""
    out = {}
    for name, flag in (("import", True), ("plain", False)):
        rows = [i for i in items if bool(_IMPORT_LINE.search(i["code"])) is flag]
        out[name] = (len(rows), (sum(i["truth"] == "UNCLEAR" for i in rows) / len(rows)) if rows else None)
    return out


def balance_offenders(items: list) -> list:
    b = import_balance(items)
    (n_i, p_i), (_n_p, p_p) = b["import"], b["plain"]
    return [] if n_i == 0 or abs(p_i - p_p) <= BALANCE_TOL else [("import", round(p_i, 3), "plain", round(p_p, 3))]


# --- R3a / R3b: the items of the run-5 templates hold no dead code and no no-op spelling
# The decoration of an item is not template code: the block of definitions of other names that `c2_tasks` draws alike for decidable and UNCLEAR items (`_decorate`: a helper namespace,
# settings, a config object, a function), and the project-module decoration of this file (`_project_block`: the reads that the UNCLEAR kinds of a project module make, on module-level
# lines no output depends on, in a share of the decidable items, so that a project import does not tell UNCLEAR). A module-level statement is decoration when it is of one of those
# forms and binds one of their names; any other dead statement is template code. The project decorations are counted (`project_decoration`), not passed over in silence.

C2_DECORATION = {"assign": frozenset(T._SETTINGS + T._CONFIGS + ("MAX_BARS", "LIMIT", "CAP")), "class": frozenset(T._NAMESPACES), "def": frozenset(T._FUNCS)}
PROJECT_DECORATION = {"assign": frozenset(_ENV_VARS + ("centered",) + _BASE_NAMES + _DICT_NAMES + _OVERRIDE_NAMES), "class": frozenset(_CLS_POOL), "def": frozenset(_SIBLINGS)}


def _stock_ids() -> frozenset:
    return frozenset({t.id for ts in T.TEMPLATES.values() for t in ts} | {t.id for t in T.UNCLEAR_TEMPLATES.values()})


def is_run5_template(tid: str) -> bool:
    """True for a template of this file (leak or UNCLEAR, Train or Dev), False for a template of `c2_tasks`."""
    return tid not in _stock_ids()


def is_run5_item(item: dict) -> bool:
    """An item drawn by a run-5 template (an item that names no template is not one)."""
    return bool(item.get("template")) and is_run5_template(item["template"])


def _decoration_of(node) -> str | None:
    """"c2" or "project" when the module-level statement `node` is of a decoration's form and binds one of its names, else None."""
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        names = set()
        for t in (node.targets if isinstance(node, ast.Assign) else [node.target]):
            names |= _target(t)[0]
        kind = "assign"
    elif isinstance(node, ast.ClassDef):
        names, kind = {node.name}, "class"
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        names, kind = {node.name}, "def"
    else:
        return None
    for label, table in (("c2", C2_DECORATION), ("project", PROJECT_DECORATION)):
        if names and names <= table[kind]:
            return label
    return None


def _dead_nodes(code: str) -> list | None:
    lv = _liveness(code)
    if lv is None:
        return None
    tree, marks = lv
    out: list = []
    _dead_walk(tree.body, marks, True, out)
    return out


def template_dead_code(code: str) -> tuple:
    """(the dead assignments / defs / classes of `code` that are template code, the dead project-decoration statements): texts. Code that does not parse is one dead entry."""
    nodes = _dead_nodes(code)
    if nodes is None:
        return ["<does not parse>"], []
    own, proj = [], []
    for _ln, module, n in nodes:
        kind = _decoration_of(n) if module else None
        if kind is None:
            own.append(ast.unparse(n).split("\n")[0])
        elif kind == "project":
            proj.append(ast.unparse(n).split("\n")[0])
    return own, proj


def honesty_offenders(items: list) -> dict:
    """{"dead_code": [(id, template, text)], "no_op": [(id, template, text)], "project_decoration": items of the run-5 templates with a dead project-decoration statement,
    "run5_items": how many items are checked}: R3a and R3b over the items of the run-5 templates."""
    dead, noop, proj, n = [], [], 0, 0
    for it in items:
        if it.get("template") is None or not is_run5_template(it["template"]):
            continue
        n += 1
        own, pd_ = template_dead_code(it["code"])
        dead += [(it["id"], it["template"], t) for t in own]
        proj += bool(pd_)
        noop += [(it["id"], it["template"], t) for t in (noop_sites(it["code"]) or [])]
    return {"dead_code": dead, "no_op": noop, "project_decoration": proj, "run5_items": n}


# --- R3c: the seal's pooled leave-one-family-out token / length AUC, comments stripped

def strip_comments(code: str) -> str:
    """`code` without its comments: a comment line goes, a comment after code is cut off (Python's tokenizer finds them; code it cannot read is left as it is)."""
    import io
    import tokenize
    try:
        cuts = {t.start[0] - 1: t.start[1] for t in tokenize.generate_tokens(io.StringIO(code).readline) if t.type == tokenize.COMMENT}
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return code
    out = []
    for k, line in enumerate(code.split("\n")):
        if k in cuts:
            line = line[:cuts[k]].rstrip()
            if not line.strip():
                continue
        out.append(line)
    return "\n".join(out)


def pooled_shortcut_auc(items: list, strip: bool = True):
    """The seal's pooled leave-one-family-out token / length AUC (hashed unigrams + length, logistic: `c2_seal.shortcut_auc`) of the LEAK / CLEAN items, their comments stripped."""
    rows = [dict(i, family=i.get("family", ""), code=strip_comments(i["code"]) if strip else i["code"]) for i in items if i["truth"] in ("LEAK", "CLEAN")]
    v = _load_sibling("c2_seal").shortcut_auc(rows)
    return None if v is None else round(v, 4)


def _read_jsonl(path: Path) -> list:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --- R4: no token of the code tells UNCLEAR

def unclear_token_table(items: list, min_items: int = R4_MIN_ITEMS) -> list:
    """(token, items holding it, P(UNCLEAR | it holds the token)) for every token of the split's `CountVectorizer(min_df=2)` vocabulary (lowercased) held by `min_items` items or more,
    the highest P first."""
    from sklearn.feature_extraction.text import CountVectorizer
    codes = [i["code"] for i in items]
    cv = CountVectorizer(min_df=2, binary=True)
    try:
        X = cv.fit_transform(codes).tocsc()
    except ValueError:                                                # (no token held by two items: nothing to read)
        return []
    y = [i["truth"] == "UNCLEAR" for i in items]
    rows = []
    for k, tok in enumerate(cv.get_feature_names_out()):
        docs = X.indices[X.indptr[k]:X.indptr[k + 1]]
        if len(docs) >= min_items:
            rows.append((str(tok), len(docs), round(sum(y[d] for d in docs) / len(docs), 4)))
    return sorted(rows, key=lambda r: (-r[2], r[0]))


def unclear_token_offenders(items: list) -> list:
    """Every token over the cap, whatever its origin (the table R4's origin split starts from)."""
    return [r for r in unclear_token_table(items) if r[2] > R4_TOKEN_CAP]


def _project_import(node) -> bool:
    if isinstance(node, ast.ImportFrom):
        return (node.module or "").split(".")[0] in PROJECT_ROOTS
    return isinstance(node, ast.Import) and any(a.name.split(".")[0] in PROJECT_ROOTS for a in node.names)


def without_project_decoration(code: str) -> str:
    """`code` without the run-5 project-module decoration: its module-level statements (`_decoration_of` == "project"), the project imports, and the comment lines just above
    them. Code that does not parse is left as it is."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code
    lines = code.split("\n")
    drop = set()
    for n in tree.body:
        if _project_import(n) or _decoration_of(n) == "project":
            first = min([n.lineno] + [d.lineno for d in getattr(n, "decorator_list", [])]) - 1
            drop |= set(range(first, n.end_lineno))
            k = first - 1
            while k >= 0 and lines[k].lstrip().startswith("#"):
                drop.add(k)
                k -= 1
    return "\n".join(line for k, line in enumerate(lines) if k not in drop)


def without_run5(items: list) -> list:
    """The split as the stock generator alone would write it: the items of `c2_tasks` templates and kinds only, without the run-5 project decoration."""
    return [dict(i, code=without_project_decoration(i["code"])) for i in items if not is_run5_item(i)]


def _vocab(codes) -> frozenset:
    from sklearn.feature_extraction.text import CountVectorizer
    an = CountVectorizer().build_analyzer()
    return frozenset(t for c in codes for t in an(c))


def split_dead_lines(code: str) -> tuple:
    """(the text of `code` without its dead statements, the text of its dead statements with their comments): a stock decoy line is a statement no output depends on."""
    nodes = _dead_nodes(code)
    if not nodes:
        return code, ""
    lines = code.split("\n")
    dead = {k for _ln, _m, n in nodes for k in range(n.lineno - 1, n.end_lineno)}
    return "\n".join(x for k, x in enumerate(lines) if k not in dead), "\n".join(x for k, x in enumerate(lines) if k in dead)


def _raw_codes(tpl: Template, n: int, label: str) -> list:
    out = []
    for k in range(n):
        rng = random.Random(f"origin/{label}/{tpl.id}/{k}")
        try:
            d = tpl.make(rng, k) if getattr(tpl.make, "indexed", False) else tpl.make(rng)
        except Exception:                                                               # noqa: BLE001 - a draw the template refuses writes nothing
            continue
        out += [d.code] if isinstance(d, UDraw) else [d.leaky, d.clean]
    return out


_VOCAB_CACHE: dict = {}


def origin_vocabularies(split: str) -> dict:
    """{"run5": the tokens run-5 code writes into the split (raw draws of its run-5 templates and kinds, and of the project decoration), "kind": the tokens the stock UNCLEAR
    kinds of the split write in their own code, "template": the same for the stock decidable templates, "decoy": the tokens of the stock decoy lines (the dead statements of
    those draws)}; drawn once per process, before `c2_tasks` decorates anything."""
    if split not in _VOCAB_CACHE:
        n = R4_ORIGIN_DRAWS
        leak = {t.id: t for ts in (train_templates() if split == "train" else dev_templates()).values() for t in ts}
        unc = train_unclear_templates() if split == "train" else dev_unclear_templates()
        stock_tpl = {s.id: s for ts in T.TEMPLATES.values() for s in ts}
        run5, kind, tpl, decoy = [], [], [], []
        for t in leak.values():
            if is_run5_template(t.id):
                run5 += _raw_codes(t, n, split)
            else:
                for c in _raw_codes(stock_tpl[t.id], n, split):                          # (the stock template itself, without the run-5 decoration)
                    own, dead = split_dead_lines(c)
                    tpl.append(own)
                    decoy.append(dead)
        for u in unc.values():
            for c in _raw_codes(u, n, split):
                if is_run5_template(u.id):
                    run5.append(c)
                else:
                    own, dead = split_dead_lines(c)
                    kind.append(own)
                    decoy.append(dead)
        if split == "train":
            run5 += [_project_block(random.Random(f"origin/project/{k}"), PROJECT_ROOTS[k % len(PROJECT_ROOTS)]) for k in range(n * 20)]
        _VOCAB_CACHE[split] = {"run5": _vocab(run5), "kind": _vocab(kind), "template": _vocab(tpl), "decoy": _vocab(decoy)}
    return _VOCAB_CACHE[split]


def unclear_token_origins(items: list, split: str) -> list:
    """Every token over the cap in the split, with its origin: (token, items, P, origin, source, P without run 5, UNCLEAR holders by kind). The origin is "run-5" when run-5
    code writes the token and the split as the stock generator alone would write it (`without_run5`) does not hold it over the cap; else "stock", from a stock UNCLEAR kind,
    a stock template, `c2_tasks` decoration, or blocklist 3b's design (every UNCLEAR holder of a kind whose decidable twin is in another split, and no decidable holder)."""
    from sklearn.feature_extraction.text import CountVectorizer
    over = unclear_token_offenders(items)
    if not over:
        return []
    voc = origin_vocabularies(split)
    stock = {t: (n, p) for t, n, p in unclear_token_table(without_run5(items), min_items=1)}       # (any count: a token run 5 dilutes is still the stock code's)
    an = CountVectorizer().build_analyzer()
    toks = [set(an(i["code"])) for i in items]
    rows = []
    for t, n, p in over:
        held = [i for i, ts in zip(items, toks) if t in ts]
        kinds = Counter(i["family"] for i in held if i["truth"] == "UNCLEAR")
        p0 = stock.get(t, (0, None))[1]
        if t in voc["run5"] and not (t in stock and p0 > R4_TOKEN_CAP):
            origin, source = "run-5", "run-5 code"
        elif set(kinds) <= set(R4_DESIGN_KINDS) and not any(i["truth"] != "UNCLEAR" for i in held):
            origin, source = "stock", "blocklist 3b design"
        else:
            origin = "stock"
            source = ("stock UNCLEAR kind" if t in voc["kind"] else "stock template" if t in voc["template"] else "stock decoy line" if t in voc.get("decoy", ())
                      else "c2_tasks decoration")
        rows.append((t, n, p, origin, source, p0, dict(kinds.most_common(3))))
    return rows


def run5_token_offenders(items: list, split: str) -> list:
    """R4's gate: the tokens over the cap whose origin is run-5 code."""
    return [r for r in unclear_token_origins(items, split) if r[3] == "run-5"]


def unclear_bow_auc(train: list, dev: list):
    """The Dev AUC (UNCLEAR = 1) of a logistic model on Train's `CountVectorizer(min_df=2)` vocabulary (lowercased counts), fitted on Train; None when a side lacks a class."""
    from sklearn.feature_extraction.text import CountVectorizer
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score
    yt, yd = [i["truth"] == "UNCLEAR" for i in train], [i["truth"] == "UNCLEAR" for i in dev]
    if len(set(yt)) < 2 or len(set(yd)) < 2:
        return None
    cv = CountVectorizer(min_df=2)
    clf = LogisticRegression(max_iter=5000, random_state=0).fit(cv.fit_transform([i["code"] for i in train]), yt)
    return round(float(roc_auc_score(yd, clf.decision_function(cv.transform([i["code"] for i in dev])))), 4)


# --- F1: the length of the code does not tell UNCLEAR (repair 5): the AUC of the line count and of the number of top-level defs, UNCLEAR against decidable.
# Train is gated outright. Dev is gated on run 5's contribution only (the lead's ruling (a)+(c)): the model learns from Train alone, and Dev's own
# length signal comes from the stock kinds and the R6 composition, so it is reported (DEV_LENGTH_NOTE), not gated.

LENGTH_AUC_FLOOR = 0.60
LENGTH_AUC_SLACK = 0.05                                     # (Train's bound is max(LENGTH_AUC_FLOOR, run 4's value + LENGTH_AUC_SLACK))
LENGTH_RUN5_SLACK = 0.02                                    # (Dev's bound: the stock-only split's AUC + LENGTH_RUN5_SLACK)
DEV_LENGTH_NOTE = ("known limitation of the Dev UNCLEAR measurement, reported and not gated: in Dev the line count and the number of top-level defs tell UNCLEAR "
                   "from decidable (AUC 0.72 / 0.68 at repair 5). The source is stock code: the stock kinds unclear_partial (about 26 lines, two or more defs in every "
                   "item) and unclear_callable_argument (two or more defs in about 65%) against the short stock Dev families, under the R6 composition of 8 x 45 + "
                   "2 x 70 pairs, which holds the long visible_callable and visible_config families to 45 pairs each. The stock-only Dev split reads higher than "
                   "the whole one, so run 5 does not add to it; that is gated (F1 dev). Train, which the model learns from, is gated outright.")


def _top_defs(code: str) -> int:
    try:
        return sum(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) for n in ast.parse(code).body)
    except SyntaxError:
        return 0


def length_aucs(items: list) -> dict:
    """{"lines": AUC of the line count, "defs": AUC of the number of top-level defs} for UNCLEAR (1) against decidable (0); None when a class is missing."""
    from sklearn.metrics import roc_auc_score
    y = [i["truth"] == "UNCLEAR" for i in items]
    if len(set(y)) < 2:
        return {"lines": None, "defs": None}
    lines = [len(i["code"].rstrip("\n").split("\n")) for i in items]
    defs = [_top_defs(i["code"]) for i in items]
    return {"lines": round(float(roc_auc_score(y, lines)), 4), "defs": round(float(roc_auc_score(y, defs)), 4)}


def length_offenders(items: list, ref: dict | None) -> list:
    """(measure, AUC, bound) for each length AUC of the split above max(0.60, run 4's same AUC + 0.05)."""
    got, out = length_aucs(items), []
    for k, v in got.items():
        r = (ref or {}).get(k)
        bound = round(max(LENGTH_AUC_FLOOR, (r if r is not None else 0.0) + LENGTH_AUC_SLACK), 4)
        if v is not None and v > bound:
            out.append((k, v, bound))
    return out


def length_run5_offenders(items: list) -> list:
    """(measure, AUC, stock-only AUC, bound) for each length AUC that the run-5 items and the run-5 decoration raise above the stock-only split's (`without_run5`)
    AUC + LENGTH_RUN5_SLACK. With no stock-only AUC (one class only), the bound is LENGTH_AUC_FLOOR."""
    got, base, out = length_aucs(items), length_aucs(without_run5(items)), []
    for k, v in got.items():
        b = base[k]
        bound = round(b + LENGTH_RUN5_SLACK, 4) if b is not None else LENGTH_AUC_FLOOR
        if v is not None and v > bound:
            out.append((k, v, b, bound))
    return out


# --- M1: an integer of the pivot line that appears again elsewhere in the live code does not tell CLEAN (repair 7)
# The rule "the pivot line (the line that differs from the twin, comments stripped) holds an integer other than 0 and 1 that appears again in the rest of the
# code: CLEAN; else LEAK", scored as an accuracy over the LEAK / CLEAN items of each train family. It reads the rescue shape "lag equal to the lead": a CLEAN twin that
# takes a value back by exactly the constant that brought it ahead repeats that constant, and a LEAK twin whose lag falls short does not. Two readings, both gated:
# "the rest of the code" as the live lines only (`live`), and as every other line (`all`, the seventh verifier's reading, which counts dead decoration lines too).

EQUAL_CONST_FLOOR = 0.65
EQUAL_CONST_SLACK = 0.05                                    # (the bound is max(EQUAL_CONST_FLOOR, run 4's accuracy for the family + EQUAL_CONST_SLACK))


def _live_lines(tree, marks) -> set:
    """The line numbers of the live code: a live simple statement whole, a live compound statement's header."""
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.stmt) and id(n) in marks:
            body = getattr(n, "body", None)
            end = (body[0].lineno - 1) if isinstance(body, list) and body and isinstance(body[0], ast.stmt) else n.end_lineno
            out |= set(range(n.lineno, max(n.lineno, end) + 1))
    return out


def _ints_by_line(tree) -> dict:
    """{line: [the int literals on it, 0 and 1 left out]} (a negative literal counts by its size)."""
    out: dict = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and isinstance(n.value, int) and not isinstance(n.value, bool) and n.value not in (0, 1):
            out.setdefault(n.lineno, []).append(n.value)
    return out


def equal_constant_says_clean(code: str, twin: str, live_only: bool = True) -> bool | None:
    """The M1 rule for one item: True when an integer of its pivot lines (the lines, comments stripped, that the twin does not have) appears again on a line off the
    pivot (a live line, or any line when not `live_only`); None when the code does not parse."""
    import difflib
    a, b = strip_comments(code), strip_comments(twin)
    lv = _liveness(a)
    if lv is None:
        return None
    tree, marks = lv
    al, bl = a.split("\n"), b.split("\n")
    pivot = set()
    for tag, i1, i2, _j1, _j2 in difflib.SequenceMatcher(None, al, bl, autojunk=False).get_opcodes():
        if tag != "equal":
            pivot |= set(range(i1 + 1, i2 + 1))
    ints = _ints_by_line(tree)
    here = {v for ln in pivot for v in ints.get(ln, ())}
    lines = _live_lines(tree, marks) if live_only else set(ints)
    elsewhere = {v for ln in lines - pivot for v in ints.get(ln, ())}
    return bool(here & elsewhere)


def equal_constant_accuracy(items: list, live_only: bool = True) -> dict:
    """{family: the M1 rule's accuracy over the family's LEAK / CLEAN items (CLEAN when it fires, LEAK when not)}, under one reading."""
    by = {i["id"]: i for i in items}
    hit: dict = {}
    for i in items:
        if i["truth"] not in ("LEAK", "CLEAN") or i.get("twin") not in by:
            continue
        says = equal_constant_says_clean(i["code"], by[i["twin"]]["code"], live_only)
        if says is None:
            continue
        ok, n = hit.get(i["family"], (0, 0))
        hit[i["family"]] = (ok + (says == (i["truth"] == "CLEAN")), n + 1)
    return {f: round(ok / n, 4) for f, (ok, n) in sorted(hit.items())}


def _two_sided(v: float) -> float:
    return round(max(v, 1 - v), 4)


TEMPLATE_M1_MAX = 0.75                                      # (repair 9: the M1 rule read inside each run-5 template alone, two-sided, where the template has this many pairs or more)
TEMPLATE_M1_MIN_PAIRS = 20


def template_m1(items: list) -> dict:
    """{template: {"pairs": n, "live": accuracy, "all": accuracy}}: the M1 rule over the LEAK / CLEAN items of each run-5 template alone, under both readings."""
    sub = [dict(i, family=i["template"]) for i in items if i.get("truth") in ("LEAK", "CLEAN") and is_run5_item(i)]
    pairs = Counter(i["template"] for i in sub if i["truth"] == "LEAK")
    live, every = equal_constant_accuracy(sub), equal_constant_accuracy(sub, live_only=False)
    return {t: {"pairs": pairs[t], "live": live.get(t), "all": every.get(t)} for t in sorted(pairs) if t in live}


def template_m1_offenders(rows: dict) -> list:
    """(template, reading, two-sided accuracy, bound) for each run-5 template with TEMPLATE_M1_MIN_PAIRS+ pairs whose M1 rule, or its inverse, tells the truth too well."""
    return [(t, r, _two_sided(v[r]), TEMPLATE_M1_MAX) for t, v in rows.items() for r in ("live", "all")
            if v["pairs"] >= TEMPLATE_M1_MIN_PAIRS and v[r] is not None and _two_sided(v[r]) > TEMPLATE_M1_MAX]


_REMOVED_M1: dict = {}


def removed_m1_control(cfg: dict, n: int = 240) -> dict:
    """{template: {"pairs", "live", "all", "flagged"}}: each REMOVED_R9 control drawn `n` times, its pairs kept as a build keeps them (each twin executes as labelled), and
    read by the per-template guard; `flagged` is what the guard says of it."""
    key = (n, json.dumps(cfg.get("data", {}), sort_keys=True, default=str))
    if key not in _REMOVED_M1:
        out = {}
        for tid, tpl in REMOVED_R9.items():
            items = []
            for k in range(n):
                d = tpl.make(random.Random(f"r9-control/{tid}/{k}"))
                if T.executed_truth(tpl.kind, d.leaky, d.meta, cfg)[0] != "LEAK" or T.executed_truth(tpl.kind, d.clean, d.meta, cfg)[0] != "CLEAN":
                    continue
                items += [{"id": f"{k}L", "twin": f"{k}C", "truth": "LEAK", "family": tpl.family, "template": tid, "code": d.leaky},
                          {"id": f"{k}C", "twin": f"{k}L", "truth": "CLEAN", "family": tpl.family, "template": tid, "code": d.clean}]
            row = template_m1(items).get(tid, {"pairs": 0, "live": None, "all": None})
            out[tid] = dict(row, flagged=bool(template_m1_offenders({tid: row})))
        _REMOVED_M1[key] = out
    return _REMOVED_M1[key]


def equal_constant_offenders(acc: dict, ref: dict | None) -> list:
    """(family, two-sided accuracy, bound) for each family whose M1 rule, or its inverse, is right more often than max(0.65, run 4's two-sided accuracy + 0.05)
    (two-sided: max(acc, 1 - acc), repair 8); a family run 4 does not have is bound at 0.65."""
    out = []
    for f, v in acc.items():
        r = (ref or {}).get(f)
        bound = round(max(EQUAL_CONST_FLOOR, (_two_sided(r) if r is not None else 0.0) + EQUAL_CONST_SLACK), 4)
        if _two_sided(v) > bound:
            out.append((f, _two_sided(v), bound))
    return out


# --- R8: the boundary twin, read from the offsets the generator drew (repair 8)
# A net-offset rescue is CLEAN when the gap that takes a value back is at least the lead that brought it ahead (`gap >= lead`; `gap > lead` when strict). The twin
# ON the boundary (the least clean gap) is true semantics, but it must not be most of the CLEAN twins, or "not on the boundary: LEAK" becomes a rule. The offsets come
# from the draw's meta (`_recorded`), never from the numbers of the text; an item without them (a stock template's) is not counted.

BOUNDARY_MAX = 0.45                                         # (the share of a family's CLEAN twins on the boundary)
ROLE_EQUAL_MAX = 0.75                                       # (the two-sided accuracy of "lead == gap: CLEAN"; its semantic ceiling is 0.5 + 0.5 x the boundary share)
ECHO_BAND = (0.35, 0.65)                                    # (the accuracy of "the shared constant equals a lead or gap of the twin: LEAK", where it fires on 20+ items)
ECHO_MIN_ITEMS = 20


def _offsets(item: dict):
    """(need, lead, gap) of the item's own twin, from its meta; None without them."""
    o = (item.get("meta") or {}).get("offsets")
    if not o or item["truth"] not in ("LEAK", "CLEAN"):
        return None
    lead, gap = o["leak"] if item["truth"] == "LEAK" else o["clean"]
    return o["need"], lead, gap


def boundary_shares(items: list) -> dict:
    """{family: the share of its CLEAN twins (with drawn offsets) whose gap is the least clean one, `gap - lead == need`}."""
    hit: dict = {}
    for i in items:
        o = _offsets(i)
        if o is None or i["truth"] != "CLEAN":
            continue
        need, lead, gap = o
        k, n = hit.get(i["family"], (0, 0))
        hit[i["family"]] = (k + (gap - lead == need), n + 1)
    return {f: round(k / n, 4) for f, (k, n) in sorted(hit.items())}


def role_equal_accuracy(items: list) -> dict:
    """{family: the accuracy of "lead == gap: CLEAN, else LEAK" over its LEAK / CLEAN twins with drawn offsets}."""
    hit: dict = {}
    for i in items:
        o = _offsets(i)
        if o is None:
            continue
        _need, lead, gap = o
        k, n = hit.get(i["family"], (0, 0))
        hit[i["family"]] = (k + ((lead == gap) == (i["truth"] == "CLEAN")), n + 1)
    return {f: round(k / n, 4) for f, (k, n) in sorted(hit.items())}


def echo_rule(items: list) -> dict:
    """{family: (items the rule fires on, its accuracy)} for "the shared third constant (`_echo`) equals the twin's lead or gap: LEAK", over the twins with both."""
    hit: dict = {}
    for i in items:
        o, e = _offsets(i), (i.get("meta") or {}).get("echo")
        if o is None or e is None or e not in o[1:]:
            continue
        k, n = hit.get(i["family"], (0, 0))
        hit[i["family"]] = (k + (i["truth"] == "LEAK"), n + 1)
    return {f: (n, round(k / n, 4)) for f, (k, n) in sorted(hit.items())}


def boundary_offenders(items: list) -> list:
    """("boundary" | "role_equal" | "echo", family, value, bound) for each breach of R8.1 and R8.2."""
    out = [("boundary", f, v, BOUNDARY_MAX) for f, v in boundary_shares(items).items() if v > BOUNDARY_MAX]
    out += [("role_equal", f, _two_sided(v), ROLE_EQUAL_MAX) for f, v in role_equal_accuracy(items).items() if _two_sided(v) > ROLE_EQUAL_MAX]
    lo, hi = ECHO_BAND
    return out + [("echo", f, v, ECHO_BAND) for f, (n, v) in echo_rule(items).items() if n >= ECHO_MIN_ITEMS and not lo <= v <= hi]


# --- R9.3 (repair 9): the surplus of a CLEAN twin past the boundary is spread, so that "gap - lead in {0, 1}" is not the rule

SURPLUS_MIN_SHARE = 0.3                                     # (among a family's CLEAN twins past the boundary, at least this share is 2+ bars past it)
SURPLUS_MIN_ITEMS = 20


def surplus_shares(items: list) -> dict:
    """{family: (CLEAN twins past the boundary, the share of them 2 or more bars past it)}; the surplus is `gap - lead - need`."""
    hit: dict = {}
    for i in items:
        o = _offsets(i)
        if o is None or i["truth"] != "CLEAN" or o[2] - o[1] - o[0] < 1:
            continue
        k, n = hit.get(i["family"], (0, 0))
        hit[i["family"]] = (k + (o[2] - o[1] - o[0] >= 2), n + 1)
    return {f: (n, round(k / n, 4)) for f, (k, n) in sorted(hit.items())}


def plus_one_accuracy(items: list) -> dict:
    """{family: the accuracy of "gap == lead + 1: CLEAN, else LEAK" over its LEAK / CLEAN twins with offsets} (a true sufficient condition; reported, not gated)."""
    hit: dict = {}
    for i in items:
        o = _offsets(i)
        if o is None:
            continue
        k, n = hit.get(i["family"], (0, 0))
        hit[i["family"]] = (k + ((o[2] == o[1] + 1) == (i["truth"] == "CLEAN")), n + 1)
    return {f: round(k / n, 4) for f, (k, n) in sorted(hit.items())}


def surplus_offenders(items: list) -> list:
    """("surplus", family, share, bound) for each family with SURPLUS_MIN_ITEMS+ CLEAN twins past the boundary, too few of them 2+ bars past it (R9.3)."""
    return [("surplus", f, v, SURPLUS_MIN_SHARE) for f, (n, v) in surplus_shares(items).items() if n >= SURPLUS_MIN_ITEMS and v < SURPLUS_MIN_SHARE]


# --- R9.2 (repair 9): the offsets as the code is written. Each family's lead and gap are read off the AST by their role (the bar count that moves a value ahead, the one that
# takes it back); the recorded offsets the gates read must equal them (`offset_mismatches`, a build gate and a test over draws of every template)

STRICT_FAMILIES = ("shift_align", "bfill", "asof_merge_direction")    # (`gap > lead` is clean there: see each template)


def _int_env(tree, fn=None) -> dict:
    """{name: int} of the simple integer bindings of the module's top level and of the body of `fn` (by default the main function; the P&L checks pass `backtest`, the
    function that runs; repair 12) (`a = 3`, `a, b = 3, 4`; not a class attribute of a project decoy); a name bound to two values is left out."""
    env: dict = {}
    fn = fn if fn is not None else _main_fn(tree)
    for n in list(tree.body) + (list(fn.body) if fn is not None else []):
        if not isinstance(n, ast.Assign) or len(n.targets) != 1:
            continue
        t, v = n.targets[0], n.value
        pairs = list(zip(t.elts, v.elts)) if isinstance(t, ast.Tuple) and isinstance(v, ast.Tuple) and len(t.elts) == len(v.elts) else [(t, v)]
        for a, b in pairs:
            if isinstance(a, ast.Name) and isinstance(b, ast.Constant) and type(b.value) is int:
                env[a.id] = b.value if env.get(a.id, b.value) == b.value else None
    return {k: v for k, v in env.items() if v is not None}


def _iv(n, env: dict):
    """The integer value of `n` (a literal, a bound name, `-n`, `a + b`, `a - b`), else None."""
    if isinstance(n, ast.Constant) and type(n.value) is int:
        return n.value
    if isinstance(n, ast.Name):
        return env.get(n.id)
    if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
        v = _iv(n.operand, env)
        return None if v is None else -v
    if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Add, ast.Sub)):
        a, b = _iv(n.left, env), _iv(n.right, env)
        return None if a is None or b is None else a + b if isinstance(n.op, ast.Add) else a - b
    return None


def _meth(n, name: str) -> bool:
    return isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == name


def _shift_k(c, env: dict):
    """The bars of a `.shift(...)` call (1 when not given)."""
    arg = c.args[0] if c.args else next((k.value for k in c.keywords if k.arg == "periods"), None)
    return 1 if arg is None else _iv(arg, env)


def _main_fn(tree):
    return next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in ("feature", "backtest", "decide")), None)


def _one(vals: list):
    vals = [v for v in vals if v is not None]
    return vals[0] if len(set(vals)) == 1 else None


def _is_lag(c) -> bool:
    return isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == "lag" and len(c.args) == 2


def _lag_chain_lead_gap(nodes: list, env: dict):
    """(lead, gap) of a chain of `lag(s, k)` calls, order-aware (repair 10): the lead is the bar count of the one negative lag, the gap the sum of the positive lags applied
    AFTER it (the calls around it). A lag applied before the lead does not take the value back: `lag(lag(x, 4), -4)` reads its last 4 rows past the end (its NaN tail), a
    LEAK, gap 0. None for any other shape."""
    inner = {id(c.args[0]) for c in nodes if _is_lag(c)}
    tops = [c for c in nodes if _is_lag(c) and id(c) not in inner]
    if len(tops) != 1:
        return None
    ks, c = [], tops[0]
    while _is_lag(c):                                                # (outermost first)
        ks.append(_iv(c.args[1], env))
        c = c.args[0]
    ks.reverse()                                                     # (in the order applied)
    neg = [j for j, k in enumerate(ks) if k is not None and k < 0]
    if None in ks or len(neg) != 1:
        return None
    return -ks[neg[0]], sum(k for k in ks[neg[0] + 1:] if k > 0)


def _read_lead_gap(family: str, fn, env: dict, meta: dict):
    """(lead, gap) of a run-5 item of `family` as its code writes them, or None."""
    nodes = list(ast.walk(fn))
    shifts = [(c, _shift_k(c, env)) for c in nodes if _meth(c, "shift")]
    neg = [-k for _c, k in shifts if k is not None and k < 0]
    pos = [k for _c, k in shifts if k is not None and k > 0]
    if family in ("centered_window", "window_then_shift", "convolution_same"):
        if family == "convolution_same":
            ws = [_iv(c.args[0], env) for c in nodes if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and isinstance(c.func.value, ast.Name)
                  and c.func.value.id == "np" and c.func.attr in ("hamming", "ones", "kaiser") and c.args]
        else:
            ws = [_iv(c.args[0], env) for c in nodes if _meth(c, "rolling") and c.args and any(k.arg == "center" for k in c.keywords)]
        w = _one(ws)
        return None if w is None or not pos else ((w - 1) // 2, _one(pos))
    if family in ("shift_chain_cancel", "mask_then_agg", "dataflow_shift"):
        gaps = [_iv(c.args[0], env) - 1 for c in nodes if _meth(c, "rolling") and c.args and isinstance(c.args[0], ast.BinOp) and _iv(c.args[0], env) is not None]
        gaps += [_iv(c.args[0], env) for c in nodes if _meth(c, "full") and c.args and _iv(c.args[0], env) is not None]
        return (_one(neg), _one(gaps)) if neg and gaps else None
    if family in ("future_shift_feature", "bfill"):
        return (_one(neg), _one(pos)) if neg and pos else None
    if family == "shift_align":
        g = [k for c, k in shifts if k is not None and k > 0 and isinstance(c.func.value, ast.Name) and c.func.value.id == "sig"]
        return (_one(neg), _one(g)) if neg and g else None
    if family == "lagged_helper_net":
        return _lag_chain_lead_gap(nodes, env)
    if family in ("index_gather", "index_expr_slice"):
        for b in nodes:                                                   # (`np.arange(len(x)) + a - b`, `i + ah - lg + 1`: the bar read is ahead by the first, back by the second)
            if isinstance(b, ast.BinOp) and isinstance(b.op, ast.Sub) and isinstance(b.left, ast.BinOp) and isinstance(b.left.op, ast.Add):
                if isinstance(b.left.left, ast.Call) or (isinstance(b.left.left, ast.Name) and b.left.left.id == "i"):
                    return _iv(b.left.right, env), _iv(b.right, env)
        return None
    if family == "event_knowledge":                                       # (the publication lag the events are made with; the bars the code waits, `period + k`)
        ks = [_iv(b.right, env) for b in nodes if isinstance(b, ast.BinOp) and isinstance(b.op, ast.Add) and isinstance(b.right, ast.Constant) and type(b.right.value) is int]
        return (meta.get("lag"), _one(ks)) if ks and meta.get("lag") is not None else None
    return None


def written_offsets(item: dict):
    """(need, lead, gap) of a run-5 LEAK / CLEAN item as its code is written (read by role off the AST), or None for a family or form the reader does not know."""
    try:
        tree = ast.parse(item["code"])
    except SyntaxError:
        return None
    fn = _main_fn(tree)
    if fn is None:
        return None
    lg = _read_lead_gap(item["family"], fn, _int_env(tree), item.get("meta") or {})
    if lg is None or None in lg:
        return None
    return (1 if item["family"] in STRICT_FAMILIES else 0, *lg)


def written_view(items: list) -> list:
    """The items with recorded offsets, each with the offsets of its own twin as its code is written in their place (for the manifest: the boundary shares from the code)."""
    out = []
    for i in items:
        w = written_offsets(i) if _offsets(i) is not None else None
        if w is not None:
            out.append(dict(i, meta={"offsets": {"need": w[0], "leak" if i["truth"] == "LEAK" else "clean": (w[1], w[2])}}))
    return out


def offset_mismatches(items: list) -> list:
    """(id, template, recorded, written) for each item whose recorded offsets (the ones the boundary gates read) are not the ones its code is written with."""
    out = []
    for i in items:
        o = _offsets(i)
        if o is not None and tuple(o) != written_offsets(i):
            out.append((i["id"], i.get("template"), tuple(o), written_offsets(i)))
    return out


# --- R9.1 (repair 9), R10.2 (repair 10): in a run-5 P&L item, the size of the position held over bar t reads nothing of bar t, and the return it multiplies is bar t's
# (t - 1 -> t). Two checks, and an item must pass both.
# The static reader follows the bindings of `backtest` in order and gives each value the latest bar, relative to t, that it reads (0: bar t; -1: through bar t - 1; k: k bars
# ahead). It knows a short list of operations and FAILS CLOSED: any other one (a backward fill, an interpolation, a sort, a numpy or pandas function it does not list, a
# helper, a loop) makes the item unreadable, and an unreadable item fails. A column is 0; `.shift(k)` takes k off; a `rolling` / `expanding` / `ewm` window ends at the bar
# (`closed='left'` or `'neither'`: the bar before; `center=True`: unreadable) and only a window statistic of it is a value; a whole-series statistic (`.std()`, `.rank()`, ...)
# reads the last bar (inf); an elementwise operation reads the latest of what it is made of.
# The execution check (repair 12: every bar of three short frames, R12.1 below) and the shape whitelist (R12.2 below) stand beside the reader.
# Repair 11: a callable is unreadable unless it is a one-argument lambda passed to a method that calls it with the receiver (`where`, `mask`, `pipe`, `apply`, `transform`,
# `agg`): its body is then read with its argument bound to the receiver; the return must be the close column's; a module constant `backtest` rebinds is not used.

_NEG = float("-inf")
_INF = float("inf")
_PNL_WINDOWS = ("rolling", "expanding", "ewm")
_PNL_WINDOW_STATS = ("mean", "std", "var", "sum", "min", "max", "median", "count", "quantile", "apply", "skew", "kurt", "sem")
_PNL_WHOLE_STATS = ("mean", "std", "var", "sum", "min", "max", "median", "count", "quantile", "rank", "skew", "kurt", "sem", "nunique", "idxmax", "idxmin", "prod")
_PNL_ELEMENTWISE = ("abs", "astype", "clip", "round", "ffill", "cumsum", "cumprod", "cummax", "cummin", "where", "mask", "replace", "copy", "notna", "isna")
_PNL_CALLS_RECEIVER = ("where", "mask", "pipe", "apply", "transform", "agg")         # (methods that call a callable argument with the receiver)
_PNL_NP = ("sign", "abs", "where", "maximum", "minimum", "clip", "log", "log1p", "exp", "sqrt", "tanh", "isnan")
_PNL_WINDOW_KW = ("min_periods", "span", "alpha", "halflife", "com", "adjust", "closed", "center")


def _rd(n, env: dict, ints: dict):
    """(latest bar read, "s" a series or a scalar | "w" a window) of `n`, or None: unreadable."""
    if isinstance(n, ast.Constant) or (isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "np" and n.attr in ("nan", "inf", "pi")):
        return _NEG, "s"
    if isinstance(n, ast.Lambda):
        return None                                                                        # (a callable is read only as an argument its method calls with the receiver)
    if isinstance(n, ast.Name):
        return (_NEG, "s") if n.id in ("float", "int", "bool") and n.id not in env else env.get(n.id)
    if isinstance(n, ast.Subscript):
        return (0, "s") if isinstance(n.value, ast.Name) and n.value.id == "df" and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str) else None
    if isinstance(n, ast.Call):
        f = n.func
        if not isinstance(f, ast.Attribute):
            return None                                                                    # (a helper, a builtin: unreadable)
        args = [_rd(a, env, ints) for a in n.args]
        kws = {k.arg: k.value for k in n.keywords}
        if isinstance(f.value, ast.Name) and f.value.id in ("np", "pd"):
            if f.value.id == "np" and f.attr in _PNL_NP and None not in args and all(a[1] == "s" for a in args) and not kws:
                return max((a[0] for a in args), default=_NEG), "s"
            return None
        recv = _rd(f.value, env, ints)
        if recv is not None and f.attr in _PNL_CALLS_RECEIVER:
            args = [_rd_callable(a, recv, env, ints) if isinstance(a, ast.Lambda) else x for a, x in zip(n.args, args)]
            if any(isinstance(k.value, ast.Lambda) for k in n.keywords):
                return None
        if recv is None or None in args:
            return None
        r, kind, m = recv[0], recv[1], f.attr
        if kind == "w":
            return (max([r] + [a[0] for a in args]), "s") if m in _PNL_WINDOW_STATS and not kws else None
        if m == "shift":
            k = _shift_k(n, ints)
            return None if k is None or set(kws) - {"periods"} or len(n.args) > 1 else (r - k, "s")      # (repair 13: no other positional, no fill_value)
        if m in _PNL_WINDOWS:
            if set(kws) - set(_PNL_WINDOW_KW) or not all(isinstance(v, ast.Constant) for v in kws.values()) or not all(isinstance(a, ast.Constant) for a in n.args) \
                    or len(n.args) > (1 if m == "rolling" else 0):                         # (repair 13: only the window is positional)
                return None
            if kws.get("center") is not None and kws["center"].value:
                return None
            closed = kws["closed"].value if "closed" in kws else None
            if closed not in (None, "right", "both", "left", "neither"):
                return None
            return (r - 1 if closed in ("left", "neither") else r), "w"
        if m in ("pct_change", "diff"):
            k = _shift_k(n, ints)
            return (r, "s") if k is not None and k > 0 and not set(kws) - {"periods"} and len(n.args) <= 1 else None
        if m == "fillna":
            return (max([r] + [a[0] for a in args]), "s") if len(n.args) == 1 and not kws and isinstance(n.args[0], ast.Constant) else None
        if m in _PNL_ELEMENTWISE and not kws and all(a[1] == "s" for a in args):
            return max([r] + [a[0] for a in args]), "s"
        if m in _PNL_WHOLE_STATS:
            return _INF, "s"                                                               # (a statistic of the whole series reads its last bar)
        return None
    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.MatMult):
        return None                                                                        # (repair 13: `a @ b` sums over the whole series)
    parts = (n.left, n.right) if isinstance(n, ast.BinOp) else (n.operand,) if isinstance(n, ast.UnaryOp) else (n.left, *n.comparators) if isinstance(n, ast.Compare) \
        else tuple(n.values) if isinstance(n, ast.BoolOp) else None
    if parts is None:
        return None
    got = [_rd(x, env, ints) for x in parts]
    return None if None in got or any(g[1] != "s" for g in got) else (max(g[0] for g in got), "s")


def _rd_callable(lam, recv: tuple, env: dict, ints: dict):
    """The reading of a one-argument lambda's body, its argument bound to the receiver's reading (and no longer a module constant); None for any other callable."""
    a = lam.args
    if a.posonlyargs or a.kwonlyargs or a.vararg or a.kwarg or a.defaults or len(a.args) != 1:
        return None
    name = a.args[0].arg
    return _rd(lam.body, {**env, name: recv}, {k: v for k, v in ints.items() if k != name})


def _is_close(n, defs: dict) -> bool:
    """`n` is the close column: `df['close']`, or a name bound to it by the binding in force where `n` is read (repair 12)."""
    while isinstance(n, ast.Name) and n.id in defs:
        n, defs = defs[n.id]
    return isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name) and n.value.id == "df" and isinstance(n.slice, ast.Constant) and n.slice.value == "close"


def _bar_return(n, env: dict, defs: dict, ints: dict) -> bool:
    """`n` is the close's t - 1 -> t return: `<the close>.pct_change()` (with a `fillna` of a constant), or a name bound to one. `defs` maps a name to (its value, the
    bindings in force where it was bound), so a name is read by the binding in force where it is used, not by its last one (repair 12)."""
    while isinstance(n, ast.Name) and n.id in defs:
        n, defs = defs[n.id]
    while _meth(n, "fillna") and len(n.args) == 1 and isinstance(n.args[0], ast.Constant) and not n.keywords:
        n = n.func.value
    return _meth(n, "pct_change") and not n.args and not n.keywords and _is_close(n.func.value, defs)


def _backtest_fn(code: str):
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None, None
    return tree, next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "backtest"), None)


# --- R12.2 (repair 12): the shape a run-5 P&L module may have; anything else makes it unreadable (it fails). The module is INERT and `backtest` reads nothing of it but
# imports and constants:
# - its top level holds only imports of `numpy`, `pandas`, `math`, `typing`, `types` and the stand-in project packages (no star), docstrings, single bindings of one name,
#   classes and functions; no top-level name is bound twice;
# - nowhere in the module: `global`, `nonlocal`, `del`, an async def, a store into an attribute or an item, a dunder attribute, a name or attribute that reaches the
#   interpreter (`exec`, `eval`, `getattr`, `setattr`, `vars`, `globals`, `__import__`, ...), the `out` of a numpy function (keyword, or positional past its inputs);
#   no decorator but `staticmethod` / `classmethod` on a method; a class has no keyword (no metaclass);
# - `backtest(df)` takes df alone, with no decorator and no nested def; it rebinds neither `df`, `np`, `pd` nor any imported name, binds `close` at most once and then
#   to `df['close']` (a statement of its body), names no lambda argument after those, passes no `**` mapping, and reads, of the module, only imported names and names bound
#   to an int, float or str constant (the rest it reads are its own locals, lambda arguments and builtins).
# The generator's decoration (project imports, settings dicts, namespaces, helper classes and functions no output uses) has this shape; the module-level code it runs is
# the stand-ins' and the decoration's own, and the execution check also puts back, and fails, any change to a pandas or numpy object.

_PNL_BANNED_NAMES = ("exec", "eval", "getattr", "setattr", "delattr", "__import__", "globals", "locals", "vars", "compile", "open", "__builtins__", "breakpoint",
                     "reload", "import_module", "setitem", "delitem", "modules")
_PNL_IMPORTS = ("numpy", "pandas", "math", "typing", "types")


_PNL_INTROSPECTION = ("gi_frame", "f_back", "f_globals", "f_locals", "f_builtins", "f_code", "gi_code", "cr_frame", "ag_frame", "tb_frame", "_getframe", "sys",
                      "inspect", "gc", "builtins", "__builtins__", "globals", "locals", "importlib", "__import__")


def _pnl_introspective(x) -> bool:
    """`x` names the interpreter's or the checker's internals (repair 13: out of the threat model, failed by name), or any dunder name."""
    if isinstance(x, ast.Name):
        names = [x.id]
    elif isinstance(x, ast.Attribute):
        names = [x.attr]
    elif isinstance(x, ast.arg):
        names = [x.arg]
    elif isinstance(x, ast.keyword):
        names = [x.arg or ""]
    elif isinstance(x, (ast.FunctionDef, ast.ClassDef)):
        names = [x.name]
    elif isinstance(x, ast.alias):
        names = x.name.split(".") + [x.asname or ""]
    elif isinstance(x, ast.ImportFrom):
        names = (x.module or "").split(".")
    else:
        return False
    return any(nm in _PNL_INTROSPECTION or (len(nm) > 4 and nm.startswith("__") and nm.endswith("__")) for nm in names)


def _pnl_root(n):
    while isinstance(n, (ast.Attribute, ast.Call, ast.Subscript)):
        n = n.func if isinstance(n, ast.Call) else n.value
    return n.id if isinstance(n, ast.Name) else None


def _pnl_walk_outside_defs(node):
    """The nodes of `node` that run when it runs: not inside a def or a lambda."""
    todo = [node]
    while todo:
        x = todo.pop()
        yield x
        todo.extend(c for c in ast.iter_child_nodes(x) if not isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)))


def _pnl_bindings(nodes) -> Counter:
    count: Counter = Counter()
    for x in nodes:
        if isinstance(x, ast.Name) and isinstance(x.ctx, (ast.Store, ast.Del)):
            count[x.id] += 1
        elif isinstance(x, ast.arg):
            count[x.arg] += 1
        elif isinstance(x, (ast.FunctionDef, ast.ClassDef)):
            count[x.name] += 1
        elif isinstance(x, ast.alias):
            count[x.asname or x.name.split(".")[0]] += 1
    return count


def _pnl_int_names_bound_twice(tree, fn) -> list:
    """Names bound to an integer literal somewhere that are bound more than once in the module's own scope (its top-level code) or in `backtest` (its body, its lambdas
    and comprehensions included) (repair 13). A local binding that shadows a module name is one binding in each scope: `_pnl_ints` reads it as Python does."""
    ints = set()
    for a in ast.walk(tree):
        if isinstance(a, ast.Assign):
            v = a.value.operand if isinstance(a.value, ast.UnaryOp) else a.value
            if isinstance(v, ast.Constant) and type(v.value) is int:
                ints.update(t.id for t in a.targets if isinstance(t, ast.Name))
    top = [x for s in tree.body for x in ([s] if isinstance(s, (ast.FunctionDef, ast.ClassDef)) else _pnl_walk_outside_defs(s))]
    inner = [x for x in ast.walk(fn) if x is not fn]
    return sorted({k for c in (_pnl_bindings(top), _pnl_bindings(inner)) for k in ints if c[k] > 1})


def pnl_shape_violation(tree, fn) -> str | None:
    """None when the module has the shape of R12.2 (above), else what breaks it."""
    if fn is None:
        return "no backtest"
    for x in ast.walk(tree):                                                               # (repair 13: first, by name)
        if _pnl_introspective(x):
            return f"line {getattr(x, 'lineno', 0)}: introspection of the interpreter or the checker, or a dunder name"
    for x in ast.walk(tree):
        if isinstance(x, ast.NamedExpr):
            return f"line {x.lineno}: a walrus"
    bound: set = set()
    consts: set = set()
    imported: set = set()
    for s in tree.body:
        if isinstance(s, (ast.Import, ast.ImportFrom)):
            mods = [a.name for a in s.names] if isinstance(s, ast.Import) else [s.module or ""]
            if any(a.name == "*" for a in s.names) or (isinstance(s, ast.ImportFrom) and s.level) \
                    or not all(m.split(".")[0] in _PNL_IMPORTS + PROJECT_ROOTS for m in mods):
                return f"line {s.lineno}: an import of a module off the list"
            names = [a.asname or a.name.split(".")[0] for a in s.names]
            imported.update(names)
        elif isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant):
            continue
        elif isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name):
            names = [s.targets[0].id]
            v = s.value.operand if isinstance(s.value, ast.UnaryOp) and isinstance(s.value.op, (ast.USub, ast.UAdd)) else s.value
            if isinstance(v, ast.Constant) and type(v.value) in (int, float, str):
                consts.update(names)
        elif isinstance(s, (ast.ClassDef, ast.FunctionDef)):
            names = [s.name]
        else:
            return f"line {s.lineno}: a top-level {type(s).__name__}"
        if bound & set(names):
            return f"line {s.lineno}: a top-level name bound twice"
        bound.update(names)
    methods = {id(b) for c in ast.walk(tree) if isinstance(c, ast.ClassDef) for b in c.body if isinstance(b, ast.FunctionDef)}
    libs = {a.asname or a.name.split(".")[0] for s in tree.body if isinstance(s, (ast.Import, ast.ImportFrom)) for a in s.names
            if ((s.module or "") if isinstance(s, ast.ImportFrom) else a.name).split(".")[0] in ("numpy", "pandas")}
    for s in tree.body:                                                                    # (repair 13: the module's own top-level code calls no numpy / pandas function)
        if not isinstance(s, ast.FunctionDef) and any(isinstance(c, ast.Call) and _pnl_root(c.func) in libs for c in _pnl_walk_outside_defs(s)):
            return f"line {s.lineno}: top-level code calls numpy or pandas"
    twice = _pnl_int_names_bound_twice(tree, fn)
    if twice:
        return f"an integer name bound more than once: {twice[0]}"
    for x in ast.walk(tree):
        if isinstance(x, (ast.Global, ast.Nonlocal, ast.Delete, ast.AsyncFunctionDef)):
            return f"line {x.lineno}: a {type(x).__name__}"
        if isinstance(x, (ast.Attribute, ast.Subscript)) and isinstance(x.ctx, (ast.Store, ast.Del)):
            return f"line {x.lineno}: a store into an attribute or an item"
        if (isinstance(x, ast.Name) and x.id in _PNL_BANNED_NAMES) or (isinstance(x, ast.Attribute) and (x.attr in _PNL_BANNED_NAMES or x.attr.startswith("__"))):
            return f"line {x.lineno}: a name that reaches the interpreter, or a dunder attribute"
        if isinstance(x, ast.ClassDef) and (x.keywords or x.decorator_list):
            return f"line {x.lineno}: a class with a keyword or a decorator"
        if isinstance(x, ast.FunctionDef) and x.decorator_list and (id(x) not in methods or not all(
                isinstance(d, ast.Name) and d.id in ("staticmethod", "classmethod") and d.id not in bound for d in x.decorator_list)):
            return f"line {x.lineno}: a decorator"
        if isinstance(x, ast.Call):
            if any(k.arg == "out" for k in x.keywords):
                return f"line {x.lineno}: an out= argument"
            f = x.func
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "np":
                u = getattr(np, f.attr, None)
                if (isinstance(u, np.ufunc) and len(x.args) > u.nin) or (f.attr == "clip" and len(x.args) > 3):
                    return f"line {x.lineno}: a positional out argument of np.{f.attr}"
    a = fn.args
    if [x.arg for x in a.args] != ["df"] or a.posonlyargs or a.kwonlyargs or a.vararg or a.kwarg or a.defaults or fn.decorator_list:
        return "backtest takes anything but df, or has a decorator"
    fixed = {"df", "np", "pd"} | imported
    local = {x.id for x in ast.walk(fn) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)}
    lam = {x.arg for x in ast.walk(fn) if isinstance(x, ast.arg)} - {"df"}
    closes = 0
    for x in ast.walk(fn):
        if isinstance(x, ast.FunctionDef) and x is not fn:
            return f"line {x.lineno}: a def inside backtest"
        if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store) and x.id in fixed:
            return f"line {x.lineno}: backtest rebinds {x.id}"
        if isinstance(x, ast.arg) and x.arg in fixed | {"close"} and x is not a.args[0]:
            return f"line {x.lineno}: a lambda argument named {x.arg}"
        if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store) and x.id == "close":
            closes += 1
        if isinstance(x, ast.Call) and any(k.arg is None for k in x.keywords):
            return f"line {x.lineno}: a ** argument in backtest"
        if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Load) and x.id not in local | lam | fixed | consts \
                and not (x.id in vars(builtins) and x.id not in bound):
            return f"line {x.lineno}: backtest reads the module's {x.id}"
    by_stmt = [s for s in fn.body if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name) and s.targets[0].id == "close"]
    if closes > 1 or (closes == 1 and not (len(by_stmt) == 1 and _is_close(by_stmt[0].value, {}))):
        return "close is bound to anything but df['close'], or more than once"
    return None


def _pnl_ints(tree, fn) -> dict:
    """The integer constants the reader may use in `backtest`: `_int_env`'s, read off `backtest`'s own body (repair 12), less any name `backtest` binds to anything but an
    integer literal (a local binding shadows a module constant: its value is then the local one, which `_int_env` holds when it is a literal, or unknown; repair 11)."""
    ints = _int_env(tree, fn)
    lit = {}
    for s in fn.body:
        if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name):
            ok = isinstance(s.value, ast.Constant) and type(s.value.value) is int
            lit[s.targets[0].id] = lit.get(s.targets[0].id, True) and ok
    bound = {x.id for x in ast.walk(fn) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)} | {a.arg for a in ast.walk(fn) if isinstance(a, ast.arg)}
    return {k: v for k, v in ints.items() if k not in bound or lit.get(k, False)}


def pnl_size_latest(code: str):
    """The latest bar, relative to t, that the size of the position held over bar t reads, in a `backtest` that returns `<size> * <the bar's return>`; None when unreadable
    (a module whose shape is not R12.2's is unreadable)."""
    tree, fn = _backtest_fn(code)
    if fn is None or pnl_shape_violation(tree, fn) is not None:
        return None
    env: dict = {}
    defs: dict = {}
    ints = _pnl_ints(tree, fn)
    for s in fn.body:
        if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name):
            env[s.targets[0].id] = _rd(s.value, env, ints)
            if env[s.targets[0].id] is None:
                return None                                                                # (repair 13: every binding is read, used or not)
            defs[s.targets[0].id] = (s.value, dict(defs))                               # (its value, and the bindings in force where it is bound)
        elif isinstance(s, ast.Return):
            v = s.value
            if not (isinstance(v, ast.BinOp) and isinstance(v.op, ast.Mult)):
                return None
            sides = [x for x in (v.left, v.right) if not _bar_return(x, env, defs, ints)]
            got = _rd(sides[0], env, ints) if len(sides) == 1 else None
            return got[0] if got is not None and got[1] == "s" else None
        elif not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)):
            return None
    return None


# --- R12.1 (repair 12), R13.2-R13.3 (repair 13): the execution check reads EVERY bar of three short frames (PNL_FRAME_LEN bars each): a random walk; one with a flat
# stretch and a +100% jump; one with a sparse periodic pattern (an uneven `ts`, a spike every 9th bar); and of one long frame (PNL_LONG_LEN bars, the strat oracle's length
# at least). On each frame the operand of the returned product that equals close[t] / close[t-1] - 1, computed here from the frame, at every bar t >= 1 (NaN or 0 at bar
# 0) is the return; if neither does, the item fails. The other operand is the size, and for every bar t from the first: the size up to bar t, computed on the data cut after
# bar t - 1 with bar t's values replaced, is the size on the whole frame, NaN-ness included; and, on the short frames, the size up to bar t does not move when every value
# from bar t on is changed. Each item is checked in a fresh interpreter (`python -I`, running the source of the calling module), so nothing one item does to the libraries,
# to the checker or to its cache reaches another item's verdict; in that interpreter, a change to a pandas class listed in `_pnl_lib_classes`, a pandas option or the numpy
# error state fails the item.

PNL_FRAME_LEN = 240
PNL_LONG_LEN = 2500
PNL_FRAME_SEEDS = (11, 12, 13, 14)
PNL_CHILD_TIMEOUT = 900
_PNL_FLAG_CACHE: dict = {}
_PNL_SELF_SOURCE: str | None = None                                                       # (the source the child runs; None: this file. A test sets it on a mutant)
_PNL_CHILD = """
import json, sys, types
nonce = sys.stdin.readline().strip()
req = json.loads(sys.stdin.readline())
mod = types.ModuleType("c2_run5_data_pnl_child")
mod.__file__ = req["file"]
sys.modules[mod.__name__] = mod
exec(compile(req["source"], req["file"], "exec"), mod.__dict__)
verdict = mod._pnl_exec_guarded(req["code"])
sys.stdout.write("\\n" + nonce + json.dumps(verdict) + "\\n")
"""


def _pnl_frame_ret(df: pd.DataFrame) -> pd.DataFrame:
    ret = df["close"].pct_change()
    ret.iloc[0] = df["close"].iloc[0] / df["open"].iloc[0] - 1.0
    df["ret"] = ret
    return df


def pnl_frames() -> list:
    """The frames of the execution check (fresh copies): three short ones, then the long one."""
    n = PNL_FRAME_LEN
    px = ["open", "high", "low", "close"]
    walk = T.make_frame(PNL_FRAME_SEEDS[0], n)
    jump = T.make_frame(PNL_FRAME_SEEDS[1], n)
    jump.loc[n // 4: n // 4 + 40, px] = jump["close"].iloc[n // 4]                       # (a flat stretch of 41 bars)
    jump.loc[n * 5 // 8:, px] = jump.loc[n * 5 // 8:, px].to_numpy() * 2.0                # (a +100% jump)
    sparse = T.make_frame(PNL_FRAME_SEEDS[2], n)
    sparse["ts"] = np.cumsum(np.tile([1, 1, 1, 4], n // 4 + 1)[:n])                       # (an uneven clock)
    spike = np.arange(n) % 9 == 4
    sparse.loc[spike, "close"] = sparse.loc[spike, "close"] * 1.03                         # (a spike every 9th bar)
    sparse.loc[spike, "high"] = np.maximum(sparse.loc[spike, "high"], sparse.loc[spike, "close"])
    long_ = T.make_frame(PNL_FRAME_SEEDS[3], max(PNL_LONG_LEN, T.load_config()["data"]["series_len_exploit"]))
    return [_pnl_frame_ret(f) for f in (walk, jump, sparse, long_)]


def _side_fns(tree, fn) -> list:
    """The two operands of `backtest`'s returned product, each as a function of the frame."""
    out = []
    for side in (fn.body[-1].value.left, fn.body[-1].value.right):
        t2 = copy.deepcopy(tree)
        f2 = next(n for n in t2.body if isinstance(n, ast.FunctionDef) and n.name == "backtest")
        f2.body[-1] = ast.Return(value=side)
        out.append(T._compile(ast.unparse(ast.fix_missing_locations(t2)), "backtest"))
    return out


def _arr(x) -> np.ndarray:
    return np.asarray(x if isinstance(x, np.ndarray) else pd.Series(x).to_numpy(), dtype=float)


def _same(a, b) -> bool:
    both = np.isnan(a) & np.isnan(b)
    return bool(np.all(both | np.isclose(a, b, rtol=1e-9, atol=1e-12, equal_nan=False)))


def _pnl_lib_classes() -> tuple:
    return (pd.Series, pd.DataFrame, pd.Index, pd.core.generic.NDFrame, pd.core.base.IndexOpsMixin, pd.core.window.rolling.Rolling, pd.core.window.expanding.Expanding,
            pd.core.window.ewm.ExponentialMovingWindow, pd.core.arraylike.OpsMixin)


def _lib_state() -> dict:
    """The library state an item could change: the listed classes' attributes (and the contents of their list / dict / set attributes), the pandas options, the numpy
    error state, and the pandas and numpy module attributes."""
    attrs = {o: dict(vars(o)) for o in (*_pnl_lib_classes(), pd, np)}
    boxes = {(o, k): copy.copy(v) for o in _pnl_lib_classes() for k, v in vars(o).items() if type(v) in (list, dict, set)}
    return {"attrs": attrs, "boxes": boxes, "options": copy.deepcopy(pd._config.config._global_config), "err": np.geterr()}


def _lib_restore(before: dict) -> bool:
    """Puts back what `_lib_state` holds (a module's lazily loaded names excepted); True when something was changed."""
    changed = False
    for o, d in before["attrs"].items():
        now = vars(o)
        for k in set(now) - set(d) if o in _pnl_lib_classes() else ():
            changed = True
            delattr(o, k)
        for k, v in d.items():
            if k not in now or now[k] is not v:
                changed = True
                setattr(o, k, v)
    for (o, k), v in before["boxes"].items():
        box = vars(o)[k]
        if box != v:
            changed = True
            box.clear()
            box.update(v) if not isinstance(box, list) else box.extend(v)
    opts = pd._config.config._global_config
    if opts != before["options"]:
        changed = True
        opts.clear()
        opts.update(copy.deepcopy(before["options"]))
    if np.geterr() != before["err"]:
        changed = True
        np.seterr(**before["err"])
    return changed


def _is_bar_return(x, close: np.ndarray) -> bool:
    true = close[1:] / close[:-1] - 1.0
    return len(x) == len(close) and (np.isnan(x[0]) or x[0] == 0.0) and _same(x[1:], true)


def pnl_exec_violation(code: str):
    """None when the item passes the execution check (above), run in a fresh interpreter; else what fails (an item the check cannot run fails too)."""
    nonce = hashlib.sha256(random.SystemRandom().getrandbits(128).to_bytes(16, "big")).hexdigest()
    me = Path(__file__).resolve()
    req = {"file": str(me), "source": _PNL_SELF_SOURCE or me.read_text(encoding="utf-8"), "code": code}
    try:
        run = subprocess.run([sys.executable, "-I", "-c", _PNL_CHILD], input=nonce + "\n" + json.dumps(req) + "\n", capture_output=True, text=True,
                             timeout=PNL_CHILD_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        return "the check timed out"
    got = next((ln[len(nonce):] for ln in reversed(run.stdout.splitlines()) if ln.startswith(nonce)), None)
    return json.loads(got) if got is not None else f"the check could not run: the checking interpreter exited with {run.returncode}"


def _pnl_exec_guarded(code: str):
    """The execution check in this interpreter (the child runs it); the library state is put back after it."""
    tree, fn = _backtest_fn(code)
    if fn is None or not fn.body or not isinstance(fn.body[-1], ast.Return) or not (isinstance(fn.body[-1].value, ast.BinOp) and isinstance(fn.body[-1].value.op, ast.Mult)):
        return "the P&L is not a returned product"
    before = _lib_state()
    try:
        out = _pnl_exec(tree, fn)
    except Exception as exc:                                                               # noqa: BLE001 - an item the check cannot run fails it
        out = f"the check could not run: {type(exc).__name__}"
    return "the module changes a library object" if _lib_restore(before) else out


def _pnl_exec(tree, fn):
    sides = _side_fns(tree, fn)
    j = None
    frames = pnl_frames()
    for k, df in enumerate(frames):
        cols = [c for c in df.columns if c != "ts"]
        close = df["close"].to_numpy(dtype=float)
        vals = [_arr(f(df.copy())) for f in sides]
        is_ret = [_is_bar_return(x, close) for x in vals]
        if j is None:
            j = 0 if is_ret[0] else 1 if is_ret[1] else None
        if j is None or not is_ret[j]:
            return f"frame {k}: the return multiplied at row t is not close[t] / close[t-1] - 1"
        size_fn, size = sides[1 - j], vals[1 - j]
        n = len(df)
        base = df[cols].to_numpy(dtype=float)
        ts = df["ts"].to_numpy()
        noise = 1.0 + np.random.default_rng(PNL_FRAME_SEEDS[k] + 100).normal(0.0, 0.05, base.shape)
        short = n == PNL_FRAME_LEN

        def size_of(a, ts=ts, cols=cols, order=list(df.columns), size_fn=size_fn):
            frame = {"ts": ts[: len(a)], **{c: a[:, i] for i, c in enumerate(cols)}}
            return _arr(size_fn(pd.DataFrame({c: frame[c] for c in order})))
        for t in range(n):                                                                 # (every bar, from the first)
            cut = base[: t + 1].copy()
            cut[t] = base[t] * noise[t]                                                    # (the data cut after bar t - 1, bar t's values replaced)
            got = size_of(cut)
            if len(got) != t + 1 or not _same(size[: t + 1], got):
                return f"frame {k}: the size up to bar {t} changes when the data is cut after bar {t - 1}"
            if not short:
                continue                                                                   # (the long frame: the cut and the return only)
            moved = base.copy()
            moved[t:] = base[t:] * noise[t:]
            if not _same(size[: t + 1], size_of(moved)[: t + 1]):
                return f"frame {k}: the size up to bar {t} moves when the values from bar {t} on change"
    return None


def pnl_static_fails(code: str) -> bool:
    """The static reader fails the item: unreadable, or its size reads bar t or later."""
    r = pnl_size_latest(code)
    return r is None or r >= 0


def pnl_flags(code: str) -> tuple:
    """(the static reader fails the item, the execution check's failure or None); cached by code (the verdicts come from fresh interpreters: one item cannot set
    another's)."""
    if code not in _PNL_FLAG_CACHE:
        static = pnl_static_fails(code)
        ex = pnl_exec_violation(code)
        _PNL_FLAG_CACHE[code] = (static, ex)
    return _PNL_FLAG_CACHE[code]


def pnl_offenders(items: list) -> list:
    """(id, template, latest bar read, execution failure) for each CLEAN item of a run-5 P&L template (detector `strat`) that fails either check."""
    out = []
    for i in items:
        if i.get("detector") == "strat" and i.get("truth") == "CLEAN" and is_run5_item(i):
            static, ex = pnl_flags(i["code"])
            if static or ex is not None:
                out.append((i["id"], i.get("template"), pnl_size_latest(i["code"]), ex))
    return out


def pnl_numbers(items: list) -> dict:
    """{template: counts} over the P&L items (stock ones too: reported; the gate reads the run-5 CLEAN ones): items, those the static reader fails (reads bar t or later,
    or unreadable), those the execution check fails."""
    out: dict = {}
    for i in items:
        if i.get("detector") != "strat" or i.get("truth") not in ("LEAK", "CLEAN"):
            continue
        static, ex = pnl_flags(i["code"])
        row = out.setdefault(i.get("template"), {"clean": 0, "clean_static_fails": 0, "clean_exec_fails": 0, "leak": 0, "leak_static_fails": 0, "leak_exec_fails": 0})
        t = "clean" if i["truth"] == "CLEAN" else "leak"
        row[t] += 1
        row[f"{t}_static_fails"] += static
        row[f"{t}_exec_fails"] += ex is not None
    return dict(sorted(out.items()))


# --- F2: no item of a run-5 template computes a constant (repair 5): its executed output varies across rows

np, pd = T.np, T.pd                                        # (the snippets' own libraries, as `c2_tasks` imports them)

def executed_output(item: dict, cfg: dict):
    """The output frame of a LEAK / CLEAN item, run on the frame its detector reads (feature, strat, fill, events); None for a detector without a per-row output (split)."""
    d = cfg["data"]
    seed, kind, meta = d["seed"], item.get("detector", "feature"), item.get("meta") or {}
    if kind == "feature":
        fn = T._compile(item["code"], "feature", dict(meta.get("consts", {})) or None)
        import inspect
        required = [p for p in inspect.signature(fn).parameters.values() if p.default is p.empty]
        df = T.make_frame(seed + 1, d["series_len_feature"], nan_frac=0.3, nan_checks=d["n_checks"], drift=0.003)
        return T._as_frame(fn(df.copy(), *([None] * (len(required) - 1))))
    if kind == "strat":
        return T._as_frame(T._compile(item["code"], "backtest")(T.make_frame(seed + 2, d["series_len_exploit"]).copy()))
    if kind == "fill":
        out = T._compile(item["code"], "decide")(T.make_frame(seed + 3, d["series_len_fill"], reversion=0.6).copy())
        return out if isinstance(out, pd.DataFrame) else pd.DataFrame(dict(out))
    if kind == "events":
        df = T.make_frame(seed + 4, d["series_len_events"])
        ev = T.make_events(df, meta["lag"], tuple(meta["cols"]))
        fn = T._compile(item["code"], "feature")
        if meta.get("series"):
            macro = pd.Series(np.nan, index=df.index)
            macro.iloc[: len(ev)] = ev[meta["cols"][2]].to_numpy()
            f = fn(df.copy(), macro)
        else:
            evt = ev.copy()
            if "ts_means" in meta:
                c = meta["cols"][0] if meta["ts_means"] == "event" else meta["cols"][1]
                evt = pd.DataFrame({"ts": ev[c].to_numpy(), "value": ev[meta["cols"][2]].to_numpy()})
            f = fn(df.copy(), evt)
        return pd.DataFrame({"f": np.asarray(f, dtype=float)})
    return None


def is_constant(frame) -> bool:
    """True when every column of the output holds at most one distinct value over its rows (missing values aside)."""
    for c in frame.columns:
        v = pd.to_numeric(frame[c], errors="coerce").dropna()
        if v.nunique() > 1:
            return False
    return True


def constant_output_items(items: list, cfg: dict | None = None) -> dict:
    """{"constant": [(id, template)], "checked": n, "unrun": [(id, template, why)]} over the LEAK / CLEAN items of the run-5 templates."""
    cfg = cfg or T.load_config()
    const, unrun, n = [], [], 0
    for it in items:
        if it["truth"] not in ("LEAK", "CLEAN") or not is_run5_item(it):
            continue
        try:
            out = executed_output(it, cfg)
        except Exception as exc:                                                        # noqa: BLE001 - a snippet that does not run is reported
            unrun.append((it["id"], it["template"], f"{type(exc).__name__}: {exc}"[:120]))
            continue
        if out is None:
            continue
        n += 1
        if is_constant(out):
            const.append((it["id"], it["template"]))
    return {"constant": const, "checked": n, "unrun": unrun}


_REF4: dict = {}


def data4_reference() -> dict:
    """Run 4's numbers under the same code (read-only): R3c's pooled AUC of its Train (comments stripped) and R4's Dev AUC; once per process."""
    if not _REF4:
        d4 = Path(DATA4_DIR).expanduser()
        tr, dv = _read_jsonl(d4 / "train.jsonl"), _read_jsonl(d4 / "dev.jsonl")
        _REF4.update(pooled_shortcut_auc=pooled_shortcut_auc(tr), unclear_dev_auc=unclear_bow_auc(tr, dv), unclear_offenders={"train": len(unclear_token_offenders(tr)),
                     "dev": len(unclear_token_offenders(dv))}, length_auc={"train": length_aucs(tr), "dev": length_aucs(dv)},
                     equal_constant={"live": equal_constant_accuracy(tr), "all": equal_constant_accuracy(tr, live_only=False)})
    return dict(_REF4)


_COUSIN_CACHE: dict = {}


def cousin_numbers() -> dict:
    """The cousin report of the templates this file adds, the positive controls and the calibration numbers, once per process (the templates do not change)."""
    if not _COUSIN_CACHE:
        ref = dev_hard_reference()
        _COUSIN_CACHE.update(report=cousin_report(30, ref), controls=control_report(4, ref), calibration=calibration(4), construct_controls=construct_control_report(),
                             construct_negatives=construct_negative_report())
    return _COUSIN_CACHE


def check_properties(builds: dict, reference: dict | None = None, cfg: dict | None = None) -> dict:
    """Raises BuildError unless the built data hold R1 (no new train template is a cousin of a Dev-Hard5 template, and the cousin test's controls are all seen and its negatives none), R2 (no
    constant on the pivot lines of any train family tells the truth), R3 (no dead code and no no-op spelling in the run-5 templates' items; the pooled token / length AUC of Train no higher
    than run 4's; a project import does not tell UNCLEAR), R4 (no token of run-5 code tells UNCLEAR in either split; Train's bag of words tells Dev's UNCLEAR no better than run 4's); returns the numbers.
    `reference` = run 4's numbers (`data4_reference()` when None)."""
    tr, dv = builds["train"].items, builds["dev"].items
    ref = data4_reference() if reference is None else reference
    problems = []
    num = cousin_numbers()
    bad = cousins_of(num["report"])
    if bad:
        problems.append(f"new train templates that are cousins of a Dev-Hard5 template: {bad}")
    missed = sorted(k for k, v in num["construct_controls"].items() if v["family"] not in v["flagged"])
    if missed:
        problems.append(f"construct controls the cousin test does not flag: {missed}")
    flagged = sorted(k for k, v in num["construct_negatives"].items() if v)
    if flagged:
        problems.append(f"construct negatives the cousin test flags: {flagged}")
    cal = num["calibration"]
    if not cal["negative_max"] < COUSIN_TAU <= cal["control_min"]:
        problems.append(f"COUSIN_TAU {COUSIN_TAU} is not between the stock negatives' highest similarity {cal['negative_max']} and the controls' lowest {cal['control_min']}")
    a_tr, a_dv = constant_aucs(tr), constant_aucs(dv)
    off = auc_offenders(a_tr, set(TRAIN_FAMILIES5))
    if off:
        problems.append(f"a constant on the pivot lines tells the truth (family, which, AUC): {off}")
    for name, items in (("train", tr), ("dev", dv)):
        if balance_offenders(items):
            problems.append(f"{name}: P(UNCLEAR) differs between the items that import a project module and those that do not: {balance_offenders(items)}")
    honest = {name: honesty_offenders(items) for name, items in (("train", tr), ("dev", dv))}
    for name, h in honest.items():
        if h["dead_code"]:
            problems.append(f"{name}: dead code in the items of the run-5 templates (R3a; id, template, statement): {h['dead_code'][:20]} ({len(h['dead_code'])} in all)")
        if h["no_op"]:
            problems.append(f"{name}: no-op spellings in the items of the run-5 templates (R3b; id, template, operation): {h['no_op'][:20]} ({len(h['no_op'])} in all)")
    pooled = pooled_shortcut_auc(tr)
    if any(i["truth"] in ("LEAK", "CLEAN") for i in tr) and (pooled is None or ref["pooled_shortcut_auc"] is None or pooled > ref["pooled_shortcut_auc"]):
        problems.append(f"train: the pooled leave-one-family-out token / length AUC (comments stripped) is {pooled}, above run 4's {ref['pooled_shortcut_auc']} (R3c)")
    origins = {name: unclear_token_origins(items, name) for name, items in (("train", tr), ("dev", dv))}
    for name, rows in origins.items():
        gated = [r[:3] for r in rows if r[3] == "run-5"]
        if gated:
            problems.append(f"{name}: tokens of run-5 code held by {R4_MIN_ITEMS}+ items with P(UNCLEAR) above {R4_TOKEN_CAP} (R4; token, items, P): {gated}")
    bow = unclear_bow_auc(tr, dv)
    if (bow is None and tr and dv) or (bow is not None and (ref["unclear_dev_auc"] is None or bow > ref["unclear_dev_auc"])):
        problems.append(f"a bag-of-words model fitted on Train tells Dev's UNCLEAR with AUC {bow}, above run 4's {ref['unclear_dev_auc']} (R4)")
    lengths = {name: length_aucs(items) for name, items in (("train", tr), ("dev", dv))}
    long_ = length_offenders(tr, ref.get("length_auc", {}).get("train"))
    if long_:
        problems.append(f"train: the length of the code tells UNCLEAR from decidable (F1; measure, AUC, bound): {long_}")
    added = length_run5_offenders(dv)
    if added:
        problems.append(f"dev: the run-5 items raise the length AUC above the stock-only split's (F1; measure, AUC, stock-only AUC, bound): {added}")
    equal = {r: equal_constant_accuracy(tr, live_only=(r == "live")) for r in ("live", "all")}
    for r, acc in equal.items():
        eq_off = equal_constant_offenders(acc, ref.get("equal_constant", {}).get(r))
        if eq_off:
            problems.append(f"train: an integer of the pivot line seen again elsewhere tells CLEAN (M1, {r} reading; family, accuracy, bound): {eq_off}")
    tpl_m1 = template_m1(tr)
    tpl_off = template_m1_offenders(tpl_m1)
    if tpl_off:
        problems.append(f"train: inside a run-5 template, an integer of the pivot line seen again elsewhere tells the truth or its inverse (per-template M1; template, reading, "
                        f"two-sided accuracy, bound): {tpl_off}")
    control = removed_m1_control(cfg or T.load_config())
    unflagged = sorted(t for t, v in control.items() if not v["flagged"])
    if unflagged:
        problems.append(f"removed templates the per-template M1 guard does not flag (its control): {unflagged}")
    edge = boundary_offenders(tr)
    if edge:
        problems.append(f"train: the boundary twin is over-taught (R8; rule, family, value, bound): {edge}")
    spread = surplus_offenders(tr)
    if spread:
        problems.append(f"train: too few CLEAN twins past the boundary are 2+ bars past it (R9.3; rule, family, share, bound): {spread}")
    mism = offset_mismatches(tr + dv)
    if mism:
        problems.append(f"items whose recorded offsets are not the ones their code is written with (R9.2; id, template, recorded, written): {mism[:20]} ({len(mism)} in all)")
    same_bar = pnl_offenders(tr + dv)
    if same_bar:
        problems.append(f"CLEAN items of run-5 P&L templates that fail the P&L checks (R9.1, R10.2; id, template, latest bar read, execution failure): {same_bar[:20]} ({len(same_bar)} in all)")
    whole = whole_stat_offenders(tr + dv)
    if whole:
        problems.append(f"CLEAN items of run-5 templates with a whole-series statistic outside a bounded window (M2; id, template, statistic): {whole[:20]} ({len(whole)} in all)")
    flat = constant_output_items(tr + dv, cfg)
    if flat["constant"]:
        problems.append(f"items of run-5 templates whose executed output is constant across rows (F2): {flat['constant'][:20]} ({len(flat['constant'])} in all)")
    if problems:
        raise BuildError("; ".join(problems))
    return {"cousin_tau": COUSIN_TAU, "dev_hard5_neighbour": dict(sorted(num["report"].items())), "cousin_controls": num["controls"],
            "cousin_calibration": {k: v for k, v in cal.items() if k != "stock_cousins"}, "stock_cousins_reported": cal["stock_cousins"],
            "constant_auc": {"train": a_tr, "dev": a_dv}, "import_balance": {"train": import_balance(tr), "dev": import_balance(dv)},
            "construct_controls": {k: v["flagged"] for k, v in num["construct_controls"].items()}, "construct_negatives": num["construct_negatives"],
            "honesty": {k: {"dead_code": len(h["dead_code"]), "no_op": len(h["no_op"]), "run5_items": h["run5_items"], "project_decoration_items": h["project_decoration"]}
                        for k, h in honest.items()},
            "pooled_shortcut_auc": {"train_comments_stripped": pooled, "data4_train_comments_stripped": ref["pooled_shortcut_auc"]},
            "unclear_tokens": {name: {"top10": unclear_token_table(items)[:10], "over_cap": [list(r) for r in origins[name]]} for name, items in (("train", tr), ("dev", dv))},
            "unclear_dev_auc": {"data5": bow, "data4": ref["unclear_dev_auc"]},
            "length_auc": {"data5": lengths, "data4": ref.get("length_auc"), "dev_stock_only": length_aucs(without_run5(dv)),
                           "gated": "train: max(0.60, run 4's + 0.05); dev: run 5's contribution, the stock-only AUC + 0.02", "dev_known_limitation": DEV_LENGTH_NOTE},
            "constant_outputs": {"checked": flat["checked"], "constant": len(flat["constant"]), "unrun": flat["unrun"]},
            "whole_series_stats_in_clean": len(whole),
            "equal_constant": {"data5": equal, "data4": ref.get("equal_constant"),
                               "bound": "two-sided, max(acc, 1 - acc) <= max(0.65, run 4's two-sided accuracy for the family + 0.05); 0.65 for a family run 4 lacks"},
            "boundary": {"clean_share_on_boundary": boundary_shares(tr), "role_equal_accuracy": role_equal_accuracy(tr),
                         "echo_rule": {f: list(v) for f, v in echo_rule(tr).items()},
                         "bounds": {"boundary_share": BOUNDARY_MAX, "role_equal_two_sided": ROLE_EQUAL_MAX, "echo_band": list(ECHO_BAND), "echo_min_items": ECHO_MIN_ITEMS,
                                    "surplus_2plus_share_min": SURPLUS_MIN_SHARE, "surplus_min_items": SURPLUS_MIN_ITEMS},
                         "written_clean_share_on_boundary": boundary_shares(written_view(tr)),
                         "recorded_equals_written": {"checked": sum(_offsets(i) is not None for i in tr + dv), "mismatches": len(mism)},
                         "surplus_2plus_share": {f: list(v) for f, v in surplus_shares(tr).items()}, "plus_one_accuracy": plus_one_accuracy(tr)},
            "template_m1": {"by_template": tpl_m1, "removed_controls": control,
                            "bound": f"two-sided, max(acc, 1 - acc) <= {TEMPLATE_M1_MAX} in each run-5 template with {TEMPLATE_M1_MIN_PAIRS}+ pairs, both readings"},
            "pnl_same_bar": {"by_template": pnl_numbers(tr + dv),
                             "gated": "every CLEAN item of a run-5 P&L template: the static reader reads the size through bar t - 1 at most (unreadable fails), and, executed, "
                                      "the size up to bar t does not move when the prices from bar t on change and the return multiplied is the close's t - 1 -> t return"}}


LAG_WINDOW_ANCHOR = ("future_shift_feature", "shift_chain_cancel", "dataflow_shift", "centered_window", "window_then_shift", "convolution_same", "anchor_last", "index_gather",
                     "index_expr_slice", "roll_wrap", "mask_then_agg")
DATA_NAMES = ("train.jsonl", "dev.jsonl", "replay.jsonl", "c1_dev.jsonl")
SCOPES = ("row", "win", "grp", "glob")
_SPLIT_ID = {"train": "train5", "dev": "dev5"}


class BuildError(ValueError):
    """The built data breaks a property of the run-5 composition."""


def finish_items(items: list) -> list:
    """meta.scope on every C2 item, meta.rescued on every LEAK / CLEAN item (measured from the twins: `is_rescued`), a UNCLEAR item without meta.miss. Fixes nothing else."""
    by_id = {i["id"]: i for i in items}
    for it in items:
        meta = dict(it.get("meta") or {})
        meta.pop("miss", None)
        meta["scope"] = scope_of(it)
        if it["truth"] in ("LEAK", "CLEAN"):
            twin = by_id[it["twin"]]
            leak, clean = (it, twin) if it["truth"] == "LEAK" else (twin, it)
            meta["rescued"] = is_rescued(leak["code"], clean["code"])
        else:
            meta.pop("rescued", None)
        it["meta"] = meta
    return items


def build_splits(cfg: dict | None = None, seed: int = RUN5_SEED, quotas: tuple | None = None) -> dict:
    """{"train": TemplateBuild, "dev": TemplateBuild}: Train and Dev drawn by `build_template_split` over one shared duplicate guard (no snippet is in both).
    `quotas` = (train pairs, train UNCLEAR items, dev pairs, dev UNCLEAR items) per family replaces the run-5 quotas (a small build for tests)."""
    cfg = cfg or T.load_config()
    seen: set = set()
    out = {}
    tp, tu, dp, du = quotas or (TRAIN_PAIRS, TRAIN_UNCLEAR_ITEMS, DEV_PAIRS, DEV_UNCLEAR_ITEMS)
    plan = {"train": (train_templates(), train_unclear_templates(), tp, tu), "dev": (dev_templates(), dev_unclear_templates(), dp, du)}
    for split, (leak, unclear, pairs, unc_items) in plan.items():
        b = T.build_template_split(leak, {u: [t] for u, t in unclear.items()}, pairs, unc_items, cfg, seed, split=split, rng_label=f"run5{split}", id_label=_SPLIT_ID[split], seen=seen)
        if b.unfilled:
            raise BuildError(f"{split}: the quota of {sorted(b.unfilled)} could not be filled")
        finish_items(b.items)
        out[split] = b
    return out


def composition(items: list, split: str) -> dict:
    """The numbers the ticket's composition is checked by."""
    leak = [i for i in items if i["truth"] in ("LEAK", "CLEAN")]
    pairs = [i for i in leak if i["truth"] == "LEAK"]
    by_fam = Counter(i["family"] for i in pairs)
    resc = Counter(i["family"] for i in pairs if i["meta"]["rescued"])
    unc = [i for i in items if i["truth"] == "UNCLEAR"]
    visible = sum(n for f, n in by_fam.items() if f.startswith("visible_"))
    lwa = sum(by_fam[f] for f in LAG_WINDOW_ANCHOR)
    return {"split": split, "items": len(items), "pairs": len(pairs), "leak": sum(i["truth"] == "LEAK" for i in leak), "clean": sum(i["truth"] == "CLEAN" for i in leak),
            "unclear": len(unc), "unclear_share": round(len(unc) / len(items), 6), "visible_pairs": visible, "visible_share": round(visible / max(len(pairs), 1), 4),
            "rescued_pairs": sum(resc.values()), "rescued_share": round(sum(resc.values()) / max(len(pairs), 1), 4),
            "lag_window_anchor_rescued_share": round(sum(resc[f] for f in LAG_WINDOW_ANCHOR) / max(lwa, 1), 4),
            "pairs_by_family": dict(sorted(by_fam.items())), "rescued_by_family": dict(sorted(resc.items())), "unclear_by_family": dict(sorted(Counter(i["family"] for i in unc).items())),
            "scope": dict(sorted(Counter(i["meta"]["scope"] for i in items).items())), "scope_by_truth": {t: dict(sorted(Counter(i["meta"]["scope"] for i in items if i["truth"] == t).items())) for t in ("LEAK", "CLEAN", "UNCLEAR")}}


def cousin_families(train: list, dev: list) -> list:
    """The train families with a LEAK / CLEAN pair, drawn by a template this file adds, that is a cousin of a Dev-Hard5 pair (`nearest` at COUSIN_TAU or more, or a Dev-Hard5 mechanism
    in either twin), among the draws of the five families' templates and the built Dev."""
    by_dev, by_train = {i["id"]: i for i in dev}, {i["id"]: i for i in train}
    ref = {f: {"bodies": list(r["bodies"]), "pivots": list(r["pivots"])} for f, r in dev_hard_reference().items()}
    for i in dev:
        if i["truth"] == "LEAK" and i["family"] in DEV_HARD5:
            lk, cl = i["code"], by_dev[i["twin"]]["code"]
            for code in (lk, cl):
                tr = body_tree(code)
                if tr is not None and comparable(tr):
                    ref[i["family"]]["bodies"].append((tr, tree_sig(tr)))
            ref[i["family"]]["pivots"] += [(p, tree_sig(p)) for p in pivot_trees(lk, cl)]
    out = set()
    for i in train:
        if i["truth"] != "LEAK" or not is_new_template(i["template"]) or i["family"] in out:
            continue
        lk, cl = i["code"], by_train[i["twin"]]["code"]
        if nearest(lk, cl, ref)[0] >= COUSIN_TAU or constructs_of(lk, cl):
            out.add(i["family"])
    return sorted(out)


def check_composition(builds: dict, full: bool = True) -> dict:
    """Raises BuildError unless the built Train and Dev have the ticket's composition; returns the numbers. `full` False (a small build of the tests) leaves out what only
    the run-5 quotas decide: the pair counts, the 20.0% UNCLEAR share, the visible cap and the rescued shares."""
    tr, dv = builds["train"].items, builds["dev"].items
    stats = {"train": composition(tr, "train"), "dev": composition(dv, "dev")}
    problems = []

    def need(ok: bool, msg: str):
        if not ok:
            problems.append(msg)

    t, d = stats["train"], stats["dev"]
    need(set(t["pairs_by_family"]) == set(TRAIN_FAMILIES5) and len(TRAIN_FAMILIES5) == 31, "train does not hold exactly the 31 train leak families")
    need(set(d["pairs_by_family"]) == set(DEV_FAMILIES5) and len(DEV_FAMILIES5) == 10, "dev does not hold exactly the 10 dev leak families")
    need(set(t["unclear_by_family"]) == set(TRAIN_UNCLEAR5), "train UNCLEAR kinds are not the 11 train kinds")
    need(set(d["unclear_by_family"]) == set(DEV_UNCLEAR5), "dev UNCLEAR kinds are not the 4 dev kinds")
    need(set(TRAIN_FAMILIES5) & set(DEV_FAMILIES5) == set(), "a family is in train and dev")
    for s in (t, d):
        need(s["leak"] == s["clean"], f"{s['split']}: LEAK and CLEAN are not 50/50")
    if full:
        need(t["pairs"] == sum(TRAIN_PAIRS.values()) and d["pairs"] == sum(DEV_PAIRS.values()), "a pair quota is not met")
        for s in (t, d):
            need(abs(s["unclear_share"] - 0.2) < 5e-7, f"{s['split']}: UNCLEAR is {s['unclear_share']}, not 20.0% of the C2 items")
            need(set(s["scope"]) == set(SCOPES), f"{s['split']}: meta.scope does not take every one of {SCOPES}")
        need(t["visible_share"] <= VISIBLE_CAP, f"train: visible_* pairs are {t['visible_share']} of the pairs (cap {VISIBLE_CAP})")
        need(abs(t["rescued_share"] - TRAIN_RESCUED_SHARE) <= 0.03, f"train: rescued pairs are {t['rescued_share']} of the pairs, not about {TRAIN_RESCUED_SHARE}")
        need(t["lag_window_anchor_rescued_share"] >= 0.85, f"train: the lag / window / anchor shapes are only {t['lag_window_anchor_rescued_share']} rescued")
    need(not set(DEV_HARD5) - set(DEV_FAMILIES5), "Dev-Hard5 is not inside the dev families")
    ids = [i["id"] for i in tr + dv]
    need(len(ids) == len(set(ids)), "an item id is repeated")
    ov = T.split_overlap(tr, dv)
    need(not any(ov.values()), f"train and dev share templates, families, code or pivots: {({k: len(v) for k, v in ov.items() if v})}")
    for it in tr + dv:
        m = it["meta"]
        if m.get("scope") not in SCOPES or m.get("miss") is True or (it["truth"] != "UNCLEAR") != (it.get("twin") is not None):
            problems.append(f"{it['id']}: meta.scope / meta.miss / twin")
            break
    cousins = cousin_families(tr, dv)
    need(not cousins, f"train families with a pair that is a cousin of a Dev-Hard5 pair: {cousins}")
    if problems:
        raise BuildError("; ".join(problems))
    stats["train_cousins_of_dev_hard5"] = cousins
    return stats


def _jsonl_text(items: list) -> str:
    """The items as JSON lines, without the generator's own meta (`GEN_META`: the drawn offsets and the echo constant, which would give the truth away)."""
    return T._jsonl([dict(i, meta={k: v for k, v in i["meta"].items() if k not in GEN_META}) if isinstance(i.get("meta"), dict) else i for i in items])


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_c1_dev(cfg: dict) -> list:
    """C1's in-distribution Call-1 eval slice (a), built exactly as the trainer builds C1's slices (c2_train.build_c1_slices), and apart from C1's held-out Call-1 slice (b)."""
    TR = _load_sibling("c2_train")
    slices = TR.build_c1_slices(cfg)
    a, b = slices[TR.c1.SLICE_A], slices[TR.c1.SLICE_B]
    if {i["id"] for i in a} & {i["id"] for i in b}:
        raise BuildError("the C1-dev slice shares an item with C1's held-out Call-1 slice")
    return [dict(i) for i in a]


def build_data5(out_dir, cfg: dict | None = None, seed: int = RUN5_SEED, force: bool = False, quotas: tuple | None = None, replay_n: int | None = None) -> dict:
    """Writes train.jsonl, dev.jsonl, replay.jsonl, c1_dev.jsonl and manifest.json to `out_dir`; returns the manifest (counts, composition, SHA-256 of every file)."""
    cfg = cfg or T.load_config()
    out = Path(out_dir)
    names = (*DATA_NAMES, "manifest.json")
    if any((out / n).exists() for n in names) and not force:
        raise FileExistsError(f"{out} already holds run-5 data: pass --force to replace it")
    builds = build_splits(cfg, seed, quotas)
    stats = check_composition(builds, full=quotas is None)
    if quotas is None:
        stats["properties"] = check_properties(builds, cfg=cfg)
    replay = T.replay_items(cfg["data"]["replay_items"] if replay_n is None else replay_n)
    c1_dev = build_c1_dev(cfg)
    texts = {"train.jsonl": _jsonl_text(builds["train"].items), "dev.jsonl": _jsonl_text(builds["dev"].items), "replay.jsonl": _jsonl_text(replay), "c1_dev.jsonl": _jsonl_text(c1_dev)}
    manifest = {"generator": GENERATOR_VERSION, "seed": seed,
                "data_config_sha256": _sha_text(json.dumps({"data": cfg["data"], "forgetting_eval": cfg["forgetting_eval"]}, sort_keys=True)),
                "detect_lookahead_sha256": T.detect_lookahead.source_sha256,
                "files": {n: {"items": t.count("\n"), "sha256": _sha_text(t)} for n, t in texts.items()},
                "train_families": list(TRAIN_FAMILIES5), "train_unclear": list(TRAIN_UNCLEAR5), "dev_families": list(DEV_FAMILIES5), "dev_unclear": list(DEV_UNCLEAR5),
                "dev_hard6": list(DEV_HARD5), "composition": stats, "dev_unclear_quota_change": DEV_QUOTA_NOTE,
                "dropped_by_executed_truth": {s: dict(b.dropped) for s, b in builds.items()},
                "duplicates_skipped": {s: b.duplicates_skipped for s, b in builds.items()},
                "replay": {"source": "decisions.build('kalshi_traps', 'train', 0): call1 + call2", "eval_split_used": False},
                "c1_dev": {"source": "c1_train slice a_call1_indist under the config's forgetting_eval", "apart_from": "c1_train slice b_call1_heldout"}}
    out.mkdir(parents=True, exist_ok=True)
    for n, t in texts.items():
        (out / n).write_text(t, encoding="utf-8")
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build the run-5 C2 data (Train, Dev, C1 replay, C1-dev slice, manifest).")
    ap.add_argument("--out-dir", required=True, help="the folder the five files are written to")
    ap.add_argument("--seed", type=int, default=RUN5_SEED, help="the data seed (default: the run-5 constant)")
    ap.add_argument("--force", action="store_true", help="replace run-5 files already in the folder")
    ap.add_argument("--data4-dir", default=None, help="run 4's data folder, read for the reference numbers (default: ~/valedia-bigrun/tinker-c2r35/data4)")
    args = ap.parse_args(argv)
    if args.data4_dir:
        global DATA4_DIR
        DATA4_DIR = Path(args.data4_dir)
        _REF4.clear()
    m = build_data5(args.out_dir, seed=args.seed, force=args.force)
    print(json.dumps({"files": m["files"], "train": {k: m["composition"]["train"][k] for k in ("items", "pairs", "unclear", "unclear_share", "visible_share", "rescued_share")},
                      "dev": {k: m["composition"]["dev"][k] for k in ("items", "pairs", "unclear", "unclear_share")}}, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
