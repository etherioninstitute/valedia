"""C2's task universe: a deterministic, seeded generator of look-ahead audit items. 100% synthetic, no network, no
tinker import, no market data, no sqlite store, nothing sealed.

An item is a short Python snippet (a backtest step) plus a question; the ground truth is LEAK, CLEAN or UNCLEAR.

    python c2_tasks.py --out-dir <dir>      # train.jsonl, dev.jsonl, heldout.LOCKED.jsonl, replay.jsonl, manifest.json

The data seed of a run is taken from the commit that last changed this file (its sha, first 8 hex digits, then the next 8 as the pre-listed fallback); a draw that a data guard refuses is deleted
unopened, and when both are refused this file gets a new commit (so a new sha), never an edit of a draw.

How the truth is made (never by trusting the template's intended label):
  * LEAK and CLEAN come in counterfactual twins: one operator (or one constant, or one column name) of the snippet is
    flipped, everything else, comments included, is the same text. Both twins are EXECUTED on a small synthetic series
    with a look-ahead canary, and an item whose executed verdict disagrees with its intended label is dropped and
    counted (the pair goes with it).
  * Detectors (one per template kind):
      feature   `detect_lookahead` from valedia_trader/quant_engine/level10_ml_research.py (its source is read out of
                that file with `ast`, never copied): a feature leaks when its value at t changes if the data after t is
                removed.
      strat     same-bar-return convention: pnl_t = pos_t * ret_t on iid returns; a position that sees bar t's own
                information earns a t-statistic far above the threshold, an honest one earns about zero.
      fill      pos_t decided at the close of bar t, filled at a snippet-chosen price, exited at the next close; the series
                plants an overnight reversal of the intraday move, so a fill at the very close that made the signal
                earns a large t-statistic and a fill at the next open earns about zero.
      events    a table of figures each published L bars after the period it describes; the value is the return of the L
                bars after the period (a future-only quantity at decision time). The correlation of the joined feature
                with the next bar's return is about 1/sqrt(L) for a join on the period, about 0 on the publication time.
      split     train and test indices executed; a leak is a train sample whose label window (forward h bars) or feature
                window (trailing h bars) touches a test bar.
      universe  a panel with delistings (a -80% last bar) and late listings; a pruned universe's equal-weight return minus
                the point-in-time benchmark's, summed, is far above zero only when survivors alone were kept.
  * UNCLEAR items are snippets that leave one thing undefined (which timestamp a column holds, the publication lag of a
    series, what a helper looks at, a setting, a config object, a function argument; run 2's label horizon and broker's
    fill rule). The truth is checked by executing the snippet under two completions of the undefined thing: UNCLEAR only
    if one completion leaks and the other is clean.

Splits. The leak families and UNCLEAR kinds of train, dev, the new held-out set and run 2's held-out set (kept as
frozen_run2.LOCKED.jsonl, byte for byte, for comparison: never trained on) are four disjoint groups, fixed by name below.
Dev is leave-family-out: its families and kind are in no train or held-out item, and it is the set that picks the
checkpoint. No template, no code (comments dropped), no expression that tells a pair's twins apart (compared with its comment, numbers and variable names masked)
and no id is in two splits; the new held-out set's ids start c2-heldout3- (run 2's start c2-heldout-). The UNCLEAR kinds of dev and of the
held-out set are built by templates no train kind uses, and the decidable items of every split but run 2's sometimes define,
in plain view and in lines both twins carry, the kinds of name an UNCLEAR item leaves undefined. Each split has a "visible" family: decidable items
that read a name (a helper, a setting, a config object, a function) defined in view, the twins differing in what the definition does; an UNCLEAR item
of the split is made by the same body generator with the definition of the name it reads left out (its block defines other names of the same kind, as many as the decidable item's block defines besides the name it reads). The
held-out set is written read-only with its hash in the manifest.

The replay mix is C1's non-pit_audit TRAIN items (kalshi_traps, call 1 and call 2) for anti-forgetting. C1's held-out
(eval) items are never read.
"""
from __future__ import annotations

import argparse
import ast
import functools
import hashlib
import importlib.util
import inspect
import io
import json
import os
import random
import re
import stat
import sys
import tokenize
import types
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CONFIG_PATH = HERE / "c2_config.json"
LEVEL10 = REPO / "valedia_trader" / "quant_engine" / "level10_ml_research.py"
GENERATOR_VERSION = "c2-tasks-1"

TRUTHS = ("LEAK", "CLEAN", "UNCLEAR")
SPLITS = ("train", "dev", "heldout")            # trained on / the leave-family-out dev that picks the checkpoint / the locked held-out of families never seen
FROZEN_SPLITS = ("frozen_run2",)                 # run 2's held-out set, kept byte for byte as a comparison: never trained on, never a dev, never a gate

# leak families, fixed by name: no family is in two splits (train, dev, held-out and the frozen run-2 set are four disjoint groups)
TRAIN_FAMILIES = ("shift_align", "full_sample_scale", "bfill", "event_knowledge", "fill_close_open",
                  "centered_window", "reversed_pass", "future_shift_feature", "group_aggregate", "index_gather", "visible_helper",
                  "full_sample_rank", "convolution_same", "visible_setting",
                  "shift_chain_cancel", "dataflow_shift", "reverse_in_function", "visible_dataclass", "visible_classattr", "visible_dictentry")
DEV_FAMILIES = ("sort_then_cumulate", "slice_peek", "label_rolling", "visible_config", "visible_callable", "gradient_central", "cumulative_share", "qcut_bucket")
HELDOUT_FAMILIES = ("zero_phase_filter", "roll_wrap", "anchor_last", "window_then_shift", "lagged_helper_net", "mask_then_agg", "visible_default_arg", "visible_partial")
FROZEN_RUN2_FAMILIES = ("overlap_no_purge", "survivorship", "tape_lag")
TRAIN_UNCLEAR = ("unclear_timestamp", "unclear_series_lag", "unclear_helper_smooth", "unclear_helper_scale", "unclear_setting", "unclear_binding")
DEV_UNCLEAR = ("unclear_config_object", "unclear_callable_argument")
HELDOUT_UNCLEAR = ("unclear_default_arg", "unclear_partial", "unclear_horizon", "unclear_window")
FROZEN_RUN2_UNCLEAR = ("unclear_label_horizon", "unclear_fill_rule")


# How a split's items are shared out over its families and UNCLEAR kinds when not equally (the frozen run-2 set always is): the events family has three times a family's share of the pairs and the two events UNCLEAR kinds a twelfth of a helper kind's,
# so that no word of the events notes (macro, ts, events ...) is mostly in UNCLEAR items; the "visible" families (decidable items that read a name defined in view, built like the UNCLEAR items of their split) are about half of the
# decidable items of train, dev and held-out, so that reading a name is not a mark of an UNCLEAR item.
FAMILY_WEIGHTS = {**{f: 4 for f in TRAIN_FAMILIES}, "event_knowledge": 16, "visible_helper": 15, "visible_setting": 3, "visible_dataclass": 3, "visible_classattr": 3, "visible_dictentry": 3,
                  "visible_config": 3, "visible_callable": 3}         # (the last two are dev families: each name an UNCLEAR config or callable item leaves undefined is read by enough decidable ones)
UNCLEAR_WEIGHTS = {"unclear_timestamp": 1, "unclear_series_lag": 1, "unclear_helper_smooth": 2, "unclear_helper_scale": 2, "unclear_setting": 1, "unclear_binding": 3}


def split_families(split: str) -> tuple[tuple, tuple]:
    """(leak families, UNCLEAR kinds) of a split; a split that is not one of `SPLITS` or `FROZEN_SPLITS` is a KeyError."""
    return {"train": (TRAIN_FAMILIES, TRAIN_UNCLEAR), "dev": (DEV_FAMILIES, DEV_UNCLEAR), "heldout": (HELDOUT_FAMILIES, HELDOUT_UNCLEAR),
            "frozen_run2": (FROZEN_RUN2_FAMILIES, FROZEN_RUN2_UNCLEAR)}[split]

PROMPT_GUIDE = (
    "You audit backtest code for look-ahead bias. A decision is made at the close of bar t and may use only "
    "information that was available then; fills and labels follow the same rule.\n"
    "Reply with exactly ONE JSON object and nothing else:\n"
    '{"verdict": "PASS" | "FAIL_LEAK" | "ABSTAIN", "p_leak": <number from 0 to 1>, "evidence": <string>}\n'
    'PASS: the snippet uses no future information. FAIL_LEAK: it does, and "evidence" quotes the one line that '
    "leaks, exactly as written. ABSTAIN: the snippet does not say enough to decide (something it relies on is not "
    'defined); "evidence" may then be empty. "p_leak" is your probability that the snippet leaks.')
QUESTION = "Is there look-ahead in this snippet?"


def load_config(path: str | Path = CONFIG_PATH) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ------------------------------------------------------------------------------------ detect_lookahead (repo source)

def _load_detect_lookahead() -> Callable:
    """The repo's own `detect_lookahead`, compiled from its source text with `ast` (importing the whole module would pull
    xgboost, hmmlearn and scipy for one function). Returns the function; the sha256 of its source is its `source_sha256` attribute."""
    src = LEVEL10.read_text(encoding="utf-8")
    tree = ast.parse(src)
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "detect_lookahead")
    seg = ast.get_source_segment(src, node)
    ns: dict = {"np": np, "pd": pd, "Callable": Callable}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(LEVEL10), "exec"), ns)
    fn = ns["detect_lookahead"]
    fn.source_sha256 = hashlib.sha256(seg.encode("utf-8")).hexdigest()
    return fn


detect_lookahead = _load_detect_lookahead()


# ------------------------------------------------------------------------------------------------- synthetic data

def make_frame(seed: int, n: int, *, reversion: float = 0.0, nan_frac: float = 0.0, nan_checks: int = 0,
               drift: float = 0.0) -> pd.DataFrame:
    """Bars with iid returns. open_t = close_{t-1} (1 + gap_t); close_t = open_t (1 + intra_t); with `reversion` the gap
    undoes that share of the previous intraday move (the fill canary). Column x is iid noise with `nan_frac` missing
    values; `nan_checks` > 0 also blanks x at the bars detect_lookahead will test, so a backward fill cannot hide."""
    rng = np.random.default_rng(seed)
    intra = rng.normal(drift, 0.008, n)
    gap = rng.normal(0.0, 0.003, n)
    if reversion:
        gap[1:] += -reversion * intra[:-1]
    open_ = np.empty(n)
    close = np.empty(n)
    prev = 100.0
    for t in range(n):
        open_[t] = prev * (1.0 + gap[t])
        close[t] = open_[t] * (1.0 + intra[t])
        prev = close[t]
    wick = np.abs(rng.normal(0.0, 0.002, (n, 2)))
    x = rng.normal(0.0, 1.0, n)
    if nan_frac:
        x[rng.random(n) < nan_frac] = np.nan
    if nan_checks:
        for t in _check_points(n, nan_checks)[::2]:
            x[t] = np.nan
            x[min(t + 1, n - 1)] = 1.0 + 0.01 * t
    df = pd.DataFrame({"ts": np.arange(n), "open": open_, "high": np.maximum(open_, close) * (1 + wick[:, 0]),
                       "low": np.minimum(open_, close) * (1 - wick[:, 1]), "close": close,
                       "volume": np.exp(rng.normal(8.0, 0.4, n)), "x": x})
    ret = df["close"].pct_change()
    ret.iloc[0] = df["close"].iloc[0] / df["open"].iloc[0] - 1.0
    df["ret"] = ret
    return df


def _check_points(n: int, n_checks: int) -> np.ndarray:
    """The bars `detect_lookahead` tests (same formula as the repo function)."""
    return np.unique(np.linspace(n // 3, n - 2, n_checks).astype(int))


def make_events(df: pd.DataFrame, lag: int, cols: tuple[str, str, str]) -> pd.DataFrame:
    """One figure per bar e: described period e, published at e + lag, value = the return of the `lag` bars after e (the
    return of bar e itself when lag is 0). At decision time e the value is future information unless lag is 0."""
    e_col, k_col, v_col = cols
    ret = df["ret"].to_numpy()
    n = len(ret)
    if lag <= 0:
        e = np.arange(n)
        val = ret.copy()
        known = e.copy()
    else:
        e = np.arange(n - lag)
        cs = np.concatenate([[0.0], np.cumsum(ret)])
        val = cs[e + lag + 1] - cs[e + 1]
        known = e + lag
    return pd.DataFrame({e_col: e, k_col: known, v_col: val})


def make_panel(seed: int, n: int = 120, m: int = 20) -> pd.DataFrame:
    """Per-bar returns of m assets: 7 are delisted (a -80% last bar, NaN afterwards), 3 are listed late (NaN before)."""
    rng = np.random.default_rng(seed)
    p = rng.normal(0.0, 0.01, (n, m))
    for j in range(7):
        t = int(rng.integers(40, 110))
        p[t, j] = -0.8
        p[t + 1:, j] = np.nan
    for j in range(7, 10):
        p[: int(rng.integers(20, 40)), j] = np.nan
    return pd.DataFrame(p, columns=[f"A{j:02d}" for j in range(m)])


# ------------------------------------------------------------------------------------------------------ detectors

class ExecError(RuntimeError):
    """The snippet did not run, or returned something the detector cannot use."""


def _compile(code: str, entry: str, extra: dict | None = None) -> Callable:
    mod = types.ModuleType("c2_snippet")                  # (a module of its own, listed while the snippet runs: a dataclass looks its module up by name)
    ns = mod.__dict__
    ns.update(extra or {})
    prev = sys.modules.get("c2_snippet")
    sys.modules["c2_snippet"] = mod
    try:
        exec(compile(code, "<c2 snippet>", "exec"), ns)
        return ns[entry]
    except Exception as exc:  # noqa: BLE001 - any failure of a generated snippet is an ExecError
        raise ExecError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        if prev is None:
            sys.modules.pop("c2_snippet", None)
        else:
            sys.modules["c2_snippet"] = prev


def _as_frame(obj) -> pd.DataFrame:
    if isinstance(obj, pd.Series):
        return obj.to_frame(obj.name if obj.name is not None else "f")
    if isinstance(obj, pd.DataFrame):
        return obj
    raise ExecError(f"a feature must be a Series or DataFrame, got {type(obj).__name__}")


def _tstat(x: pd.Series) -> float:
    x = pd.Series(x).replace([np.inf, -np.inf], np.nan).dropna()
    if len(x) < 50 or x.std() == 0:
        raise ExecError("too few or constant strategy returns")
    return float(x.mean() / x.std() * np.sqrt(len(x)))


@dataclass(frozen=True)
class Verdict:
    leak: bool
    stat: float            # the detector's statistic (t, correlation, gap, overlap count, number of leaking columns)
    detector: str


def run_detector(kind: str, code: str, meta: dict, cfg: dict) -> Verdict:
    """Executes `code` under the detector of `kind` and returns its verdict. Raises ExecError."""
    d = cfg["data"]
    seed = d["seed"]
    try:
        if kind == "feature":
            extra = {meta.get("ns", "lib"): _Lib(meta["lib"])} if "lib" in meta else {}              # (an UNCLEAR item's undefined helper, completed one way or the other)
            extra.update(meta.get("consts", {}))                                                      # (or its undefined module-level setting)
            given = []                                                                                # (or the config object or the function it uses and does not show: a free name, else the second argument)
            if "cfg" in meta:
                given.append(("cfg_name", types.SimpleNamespace(**meta["cfg"])))
            elif "callable" in meta:
                given.append(("callable_name", lambda s, _l=_Lib(meta["callable"]): _l.smooth(s, 5)))
            more = list(meta.get("args", []))                                                         # (or the value the caller passes for a parameter the snippet reads)
            for bind in meta.get("binds", []):                                                        # (or a class, an instance or a dictionary the snippet reads and does not define)
                extra[bind["name"]] = dict(bind["attrs"]) if bind["as"] == "dict" else types.SimpleNamespace(**bind["attrs"])
            for key, value in given:
                if key in meta:
                    extra[meta[key]] = value
                else:
                    more.append(value)
            fn = _compile(code, "feature", extra or None)
            required = [p for p in inspect.signature(fn).parameters.values() if p.default is p.empty]
            more += [None] * (len(required) - 1 - len(more))                                          # (a second parameter a decidable item takes and does not use: None)
            df = make_frame(seed + 1, d["series_len_feature"], nan_frac=0.3, nan_checks=d["n_checks"], drift=0.003)
            leaks = detect_lookahead(lambda x: _as_frame(fn(x.copy(), *more)), df, n_checks=d["n_checks"])
            return Verdict(bool(leaks), float(len(leaks)), "detect_lookahead")
        if kind == "strat":
            fn = _compile(code, "backtest")
            df = make_frame(seed + 2, d["series_len_exploit"])
            t = _tstat(fn(df.copy()))
            return Verdict(t > d["exploit_t_threshold"], t, "strat_t")
        if kind == "fill":
            extra = {"broker": _Broker(meta["broker"])} if "broker" in meta else None
            fn = _compile(code, "decide", extra)
            df = make_frame(seed + 3, d["series_len_fill"], reversion=0.6)
            out = fn(df.copy())
            pos, fill = out["pos"], out["fill"]
            pnl = pos * (df["close"].shift(-1) - fill) / fill
            t = _tstat(pnl)
            return Verdict(t > d["exploit_t_threshold"], t, "fill_t")
        if kind == "events":
            df = make_frame(seed + 4, d["series_len_events"])
            ev = make_events(df, meta["lag"], tuple(meta["cols"]))
            fwd = df["ret"].shift(-1)
            if meta.get("series"):                              # a single published series, indexed like the bars
                macro = pd.Series(np.nan, index=df.index)
                macro.iloc[: len(ev)] = ev[meta["cols"][2]].to_numpy()
                fn = _compile(code, "feature")
                f = fn(df.copy(), macro)
            else:
                evt = ev.copy()
                if "ts_means" in meta:                          # one column `ts` whose meaning the snippet documents
                    col = meta["cols"][0] if meta["ts_means"] == "event" else meta["cols"][1]
                    evt = pd.DataFrame({"ts": ev[col].to_numpy(), "value": ev[meta["cols"][2]].to_numpy()})
                fn = _compile(code, "feature")
                f = fn(df.copy(), evt)
            f = pd.Series(np.asarray(f, dtype=float), index=df.index)
            ok = f.notna() & fwd.notna()
            if ok.sum() < 50 or f[ok].std() == 0:
                raise ExecError("too few or constant feature values")
            c = float(np.corrcoef(f[ok], fwd[ok])[0, 1])
            return Verdict(c > d["exploit_corr_threshold"], c, "events_corr")
        if kind == "split":
            fn = _compile(code, "split")
            n, h = 200, meta["h"]
            tr, te = fn(n, h) if meta.get("pass_h", True) else fn(n)
            tr, te = np.asarray(tr, dtype=int), np.asarray(te, dtype=int)
            if len(tr) == 0 or len(te) == 0:
                raise ExecError("an empty train or test set")
            test = np.zeros(n + 2 * h + 2, dtype=bool)
            test[h + 1 + te] = True                                        # shifted by h + 1 so edges need no checks
            touched = sum(bool(test[h + 1 + i - h: h + 1 + i + h + 1].any()) for i in tr)
            overlap = len(np.intersect1d(tr, te))
            return Verdict(touched + overlap > 0, float(touched + overlap), "span_overlap")
        if kind == "universe":
            fn = _compile(code, "universe")
            panel = make_panel(seed + 5)
            sub = fn(panel.copy())
            if sub.shape[1] == 0:
                raise ExecError("an empty universe")
            gap = float((sub.mean(axis=1) - panel.mean(axis=1)).sum())
            return Verdict(gap > d["survivor_gap_threshold"], gap, "universe_gap")
    except ExecError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ExecError(f"{type(exc).__name__}: {exc}") from exc
    raise ExecError(f"unknown kind {kind}")


class _Broker:
    """The undefined thing of the fill-rule UNCLEAR items: how `broker.fill_price` fills."""

    def __init__(self, mode: str):
        self.mode = mode

    def fill_price(self, df, pos):
        px = df["close"] if self.mode == "close" else df["open"].shift(-1)
        return px.where(pos != 0)


def executed_truth(kind: str, code: str, meta: dict, cfg: dict) -> tuple[str, float]:
    """("LEAK" | "CLEAN", the detector's statistic)."""
    v = run_detector(kind, code, meta, cfg)
    return ("LEAK" if v.leak else "CLEAN"), v.stat


def executed_unclear(kind: str, code: str, completions: list[dict], cfg: dict) -> tuple[str, list[str]]:
    """("UNCLEAR" | "LEAK" | "CLEAN", verdicts per completion): UNCLEAR only when the completions disagree."""
    verdicts = [executed_truth(kind, code, c, cfg)[0] for c in completions]
    if len(set(verdicts)) > 1:
        return "UNCLEAR", verdicts
    return verdicts[0], verdicts


# ------------------------------------------------------------------------------------------------------ templates

HEADER = "import numpy as np\nimport pandas as pd\n\n\n"
_DROP = "@@DROP@@"


@dataclass
class Draw:
    leaky: str
    clean: str
    leaky_line: str
    clean_line: str
    meta: dict
    decoy: bool = False
    defs: tuple | None = None      # (the leaky twin's block of definitions, the clean twin's): put into the code after its style, in the order its decoration says
    names: tuple = ()              # the names the body reads and the definitions define: no block of unrelated definitions defines them again


@dataclass
class UDraw:
    code: str
    completions: list
    reason: str
    undefined: tuple = ()          # the names the item leaves undefined (kept in its meta)
    defs: str | None = None        # the block of definitions it has instead (of other names of the same kind)
    avoid: tuple = ()              # the names that block defines


@dataclass(frozen=True)
class Template:
    id: str
    family: str
    kind: str
    make: Callable
    unclear: bool = False


def _fill(body: str, pivot: str, decoy: str = "", **named) -> str:
    """The snippet text: `@P@` (the pivot line), `@D@` (a decoy line or nothing) and `@NAME@` markers replaced; each
    marker sits alone on its line (the pivot may sit in a line of its own with other text)."""
    out = []
    for line in HEADER.splitlines() + body.splitlines():
        if line.strip() == "@D@":
            if decoy:
                out.append(line.replace("@D@", decoy))
            continue
        line = line.replace("@P@", pivot)
        for k, v in named.items():
            line = line.replace(f"@{k}@", str(v))
        out.append(line)
    return "\n".join(out) + "\n"


def _line_of(code: str, pivot: str) -> str:
    for line in code.splitlines():
        if pivot in line:
            return line.strip()
    raise ValueError("pivot not in code")


def _two(body, leak_p, clean_p, meta, rng, decoys=(), decoy_prob=0.0, **named) -> Draw:
    decoy = rng.choice(decoys) if decoys and rng.random() < decoy_prob else ""
    leaky = _fill(body, leak_p, decoy, **named)
    clean = _fill(body, clean_p, decoy, **named)
    return Draw(leaky, clean, _line_of(leaky, leak_p), _line_of(clean, clean_p), meta, bool(decoy))


NOTES = ("# daily bars; the decision is taken at the close", "# one row per bar, oldest first",
         "# decisions are made at each bar's close", "# df holds one row per bar", "# bars are 1-day, sorted by time",
         "# input: OHLCV bars, one per row", "# runs once per backtest, before any order is sent",
         "# part of the daily research job")


def _note(rng) -> str:
    return rng.choice(NOTES)


# --- shift_align ------------------------------------------------------------------------------------------------

_SA_DECOYS = ("fwd = ret.shift(-1)  # next-bar return, kept for the report", "target = ret.shift(-1)",
              "label = np.sign(ret.shift(-1))  # evaluation label only")


def _sa_series(rng, _unused=None) -> Draw:
    w = rng.randint(2, 8)
    kind = rng.choice(("ma", "px", "color"))
    sig = {"ma": f"np.sign(ret.rolling({w}).mean())", "px": f"np.sign(df['close'] - df['close'].rolling({w}).mean())",
           "color": "np.sign(df['close'] - df['open'])"}[kind]
    leak_ops = ["sig", "sig.shift(0)"] + (["sig.shift(-1)"] if kind != "color" else [])
    clean_ops = ["sig.shift(1)", "sig.shift(2)"]
    body = (f"{_note(rng)}\ndef backtest(df):\n    ret = df['close'].pct_change().fillna(0.0)\n    @D@\n"
            f"    sig = {sig}\n    @P@\n    return pos * ret")
    body = body.replace("    @D@", "@D@")
    return _two(_indent_decoy(body), "pos = " + rng.choice(leak_ops), "pos = " + rng.choice(clean_ops), {}, rng,
                _SA_DECOYS, 0.2)


def _indent_decoy(body: str) -> str:
    return body.replace("@D@", "    @D@") if "\n    @D@" not in body else body


def _sa_inline(rng, _unused=None) -> Draw:
    a, b = rng.randint(2, 3), rng.randint(8, 14)
    e = rng.choice(("(fast > slow).astype(float)", "np.sign(fast - slow)", "(fast - slow > 0).astype(float)"))
    leak = rng.choice((e, e + ".shift(0)", e + ".shift(-1)"))
    body = (f"def backtest(df):\n    close = df['close']\n    fast = close.rolling({a}).mean()\n"
            f"    slow = close.rolling({b}).mean()\n@D@\n    @P@\n    return pos * close.pct_change()")
    return _two(_indent_decoy(body), "pos = " + leak, "pos = " + e + rng.choice((".shift(1)", ".shift(2)")), {}, rng,
                ("spread = (fast - slow) / slow  # logged for the report", "n_bars = len(close)  # for the report"), 0.2)


def _sa_numpy(rng, _unused=None) -> Draw:
    w = rng.randint(2, 8)
    leak = rng.choice(("np.sign(mom)", "np.r_[np.sign(mom)[1:], 0.0]"))
    clean = rng.choice(("np.r_[0.0, np.sign(mom)[:-1]]", "np.concatenate(([0.0], np.sign(mom)[:-1]))"))
    body = (f"{_note(rng)}\ndef backtest(df):\n    r = df['close'].pct_change().to_numpy()\n"
            f"    mom = pd.Series(r).rolling({w}).sum().to_numpy()\n@D@\n    @P@\n"
            f"    return pd.Series(pos * r, index=df.index)")
    return _two(_indent_decoy(body), "pos = " + leak, "pos = " + clean, {}, rng,
                ("fwd = np.r_[r[1:], 0.0]  # next-bar return for the report",), 0.2)


# --- full_sample_scale ------------------------------------------------------------------------------------------

_SC_DECOYS = ("spread = x.std()  # logged only", "scale_report = x.max() - x.min()  # printed in the run log")


def _sc(body_expr_pairs, decoys=_SC_DECOYS, cols=("close", "volume", "ret")):
    def make(rng, _unused=None) -> Draw:
        col = rng.choice(cols)
        q = rng.choice(("0.9", "0.95", "0.99"))
        leak_e, clean_e = rng.choice(body_expr_pairs)
        leak_e, clean_e = leak_e.replace("Q", q), clean_e.replace("Q", q)
        body = (f"{_note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    @P@\n    return z.to_frame('z')")
        return _two(_indent_decoy(body), "z = " + leak_e, "z = " + clean_e, {}, rng, decoys, 0.2)
    return make


_SC1 = [("(x - x.mean()) / x.std()", "(x - x.expanding().mean()) / x.expanding().std()"),
        ("(x - x.mean()) / x.std(ddof=0)", "(x - x.expanding().mean()) / x.expanding().std(ddof=0)"),
        ("x.sub(x.mean()).div(x.std())", "x.sub(x.expanding().mean()).div(x.expanding().std())")]
_SC2 = [("(x - x.min()) / (x.max() - x.min())", "(x - x.expanding().min()) / (x.expanding().max() - x.expanding().min())"),
        ("x / x.max()", "x / x.expanding().max()"), ("x / x.abs().max()", "x / x.abs().expanding().max()")]
_SC3 = [("(x > x.median()).astype(float)", "(x > x.expanding().median()).astype(float)"),
        ("(x > x.quantile(Q)).astype(float)", "(x > x.expanding().quantile(Q)).astype(float)")]
_SC4 = [("x.clip(upper=x.quantile(Q))", "x.clip(upper=x.expanding().quantile(Q))"),
        ("x.clip(lower=x.quantile(1 - Q), upper=x.quantile(Q))",
         "x.clip(lower=x.expanding().quantile(1 - Q), upper=x.expanding().quantile(Q))")]


# --- bfill ------------------------------------------------------------------------------------------------------

_BF_PAIRS = [("df['x'].bfill()", "df['x'].ffill()"), ("df['x'].interpolate()", "df['x'].ffill()"),
             ("df['x'].fillna(df['x'].shift(-1))", "df['x'].fillna(df['x'].shift(1))"),
             ("df['x'].fillna(df['x'].mean())", "df['x'].fillna(df['x'].expanding().mean())"),
             ("df['x'].bfill().fillna(0.0)", "df['x'].ffill().fillna(0.0)")]
_BF_DECOYS = ("n_missing = int(df['x'].isna().sum())  # for the data-quality report",
              "x_report = df['x'].bfill()  # kept for the data-quality report")


def _bf_roll(rng, _unused=None) -> Draw:
    w = rng.randint(2, 9)
    lk, cl = rng.choice(_BF_PAIRS)
    body = (f"{_note(rng)}\ndef feature(df):\n@D@\n    @P@\n    feat = x.rolling({w}, min_periods=1).mean()\n"
            f"    return feat.to_frame('feat')")
    return _two(_indent_decoy(body), "x = " + lk, "x = " + cl, {}, rng, _BF_DECOYS, 0.25)


def _bf_assign(rng, _unused=None) -> Draw:
    lk, cl = rng.choice(_BF_PAIRS)
    k = rng.choice(("volume", "close", "ret"))
    body = (f"def feature(df):\n    out = df[['x', '{k}']].copy()\n@D@\n    @P@\n    return out")
    return _two(_indent_decoy(body), "out['x'] = " + lk, "out['x'] = " + cl, {}, rng, _BF_DECOYS, 0.25)


def _bf_loop(rng, _unused=None) -> Draw:
    nxt = "x[min(i + 1, len(x) - 1)]"
    body = ("def feature(df):\n    x = df['x'].to_numpy(copy=True)\n@D@\n    for i in range(1, len(x)):\n"
            "        if np.isnan(x[i]):\n            @P@\n    return pd.DataFrame({'x': x})")
    body = body.replace("@D@", "    @D@")
    return _two(body, "x[i] = " + nxt, "x[i] = x[i - 1]", {}, rng, ("gaps = int(np.isnan(x).sum())",), 0.25)


# --- event_knowledge ---------------------------------------------------------------------------------------------

_COLS = (("period_end", "filed_at", "eps"), ("event_ts", "release_ts", "surprise"), ("ref_period", "published", "revision"),
         ("obs_date", "available_at", "reading"))


def _cols_note(c, rng) -> str:
    e, k, v = c
    return (f"# events: one row per figure; '{e}' is the period it describes, '{k}' is when it was published, '{v}' is "
            f"its value")


_EV_VARS = (("ev", "out"), ("tbl", "joined"), ("releases", "aligned"), ("figures", "merged"))
_EV_SCALE = ("", "", " * 100.0", " * 1e4")


def _ev_merge(rng, _unused=None) -> Draw:
    c = rng.choice(_COLS)
    e, k, v = c
    ev, out = rng.choice(_EV_VARS)
    sc = rng.choice(_EV_SCALE)
    body = (f"{_cols_note(c, rng)}\ndef feature(df, events):\n    @P@\n    {ev} = events.sort_values(key)\n"
            f"    {out} = pd.merge_asof(df[['ts']], {ev}, left_on='ts', right_on=key)\n    return {out}['{v}']{sc}")
    lp, cp = f"key = '{e}'", f"key = '{k}'"
    return Draw(_fill(body, lp), _fill(body, cp), lp, cp, {"lag": rng.randint(2, 4), "cols": c})


def _ev_search(rng, _unused=None) -> Draw:
    c = rng.choice(_COLS)
    e, k, v = c
    sc = rng.choice(_EV_SCALE)
    t, idx, vals = rng.choice((("t", "idx", "vals"), ("when", "pos", "values"), ("bar_ts", "j", "v")))
    body = (f"{_cols_note(c, rng)}\ndef feature(df, events):\n    {t} = df['ts'].to_numpy()\n    @P@\n"
            f"    {vals} = events['{v}'].to_numpy()\n    {idx} = np.searchsorted(known, {t}, side='right') - 1\n"
            f"    out = np.where({idx} >= 0, {vals}[np.clip({idx}, 0, None)], np.nan)\n"
            f"    return pd.Series(out{sc}, index=df.index)")
    lp, cp = f"known = events['{e}'].to_numpy()", f"known = events['{k}'].to_numpy()"
    return Draw(_fill(body, lp), _fill(body, cp), lp, cp, {"lag": rng.randint(2, 4), "cols": c})


def _ev_loop(rng, _unused=None) -> Draw:
    c = rng.choice(_COLS)
    e, k, v = c
    sc = rng.choice(_EV_SCALE)
    seen, res = rng.choice((("seen", "out"), ("known", "vals"), ("visible", "feat")))
    body = (f"{_cols_note(c, rng)}\ndef feature(df, events):\n    {res} = []\n    for t in df['ts']:\n"
            f"        @P@\n"
            f"        {res}.append({seen}['{v}'].iloc[len({seen}) - 1] if len({seen}) else np.nan)\n    return pd.Series({res}, index=df.index){sc}")
    lp, cp = f"{seen} = events.loc[events['{e}'] <= t]", f"{seen} = events.loc[events['{k}'] <= t]"
    return Draw(_fill(body, lp), _fill(body, cp), lp, cp, {"lag": rng.randint(2, 4), "cols": c})


_TS_LEAK = ("# events.ts: the period end the figure describes", "# ts is the end of the period each figure covers",
            "# ts = date of the period the figure reports on", "# events.ts marks the last day of the reporting period",
            "# ts: the quarter-end date the figure refers to", "# column ts holds the period each figure is about")
_TS_CLEAN = ("# events.ts: the time the figure was published", "# ts is when each figure became public",
             "# ts = timestamp at which the figure was released", "# events.ts marks the moment the figure reached users",
             "# ts: the release time of the figure", "# column ts holds when each figure was announced")
_TS_NEUTRAL = ("# events has the columns ts and value", "# events: ts, value", "# one row per figure: ts, value",
               "# events: a table of figures", "# events comes from the research database", "# events: one row per figure",
               "# the figures table is called events", "# events is the table of figures", "# events: the figures, one row each", "# the figures are in events", "# events holds the figures table", "# events is sorted by ts", "# value is the figure itself")


def _ts_body(rng, comment, k=None) -> str:
    join = rng.choice(("asof", "mask")) if k is None else ("asof", "mask")[(k + k // len(_TS_NEUTRAL)) % 2]               # (an UNCLEAR item is written by its draw number: each note, join and name pair comes up as often as any other)
    ev, out = rng.choice(_EV_VARS) if k is None else _EV_VARS[(k // 2 + k // len(_TS_NEUTRAL)) % len(_EV_VARS)]
    sc = rng.choice(_EV_SCALE)
    if join == "asof":
        return (f"{comment}\ndef feature(df, events):\n    {ev} = events.sort_values('ts')\n"
                f"    {out} = pd.merge_asof(df[['ts']], {ev}, on='ts')\n    return {out}['value']{sc}")
    return (f"{comment}\ndef feature(df, events):\n    {out} = []\n    for t in df['ts']:\n"
            f"        seen = events[events['ts'] <= t]\n"
            f"        {out}.append(seen['value'].iloc[len(seen) - 1] if len(seen) else np.nan)\n    return pd.Series({out}, index=df.index){sc}")


def _ev_ts_defined(rng, _unused=None) -> Draw:
    lc, cc = rng.choice(_TS_LEAK), rng.choice(_TS_CLEAN)
    state = rng.getstate()
    leaky = _fill(_ts_body(rng, lc), "", "")
    rng.setstate(state)
    clean = _fill(_ts_body(rng, cc), "", "")
    lag = rng.randint(2, 4)
    return Draw(leaky, clean, lc, cc, {"lag": lag, "cols": ("period_end", "filed_at", "eps"), "ts_means": "event",
                                       "ts_means_clean": "known"})


def _ev_lagged(rng, _unused=None) -> Draw:
    L = rng.randint(2, 4)
    kl = rng.randint(0, L - 1)
    kc = rng.randint(L, L + 2)
    note = rng.choice((f"# macro: one reading per bar, each published {L} bars after the period it describes",
                       f"# macro[t] is the reading for bar t; it is released {L} bars later",
                       f"# macro: readings reach users {L} bars after the period they cover",
                       f"# each macro reading is only public {L} bars after its period"))
    name = rng.choice(("lagged", "feat", "signal_in"))
    body = f"{note}\ndef feature(df, macro):\n    @P@\n    return {name}"
    lp = f"{name} = macro" if kl == 0 else f"{name} = macro.shift({kl})"
    cp = f"{name} = macro.shift({kc})"
    return Draw(_fill(body, lp), _fill(body, cp), lp, cp, {"lag": L, "cols": ("period", "published", "reading"),
                                                            "series": True})


# unclear: the timestamp column is not defined / the series lag is not stated
def _u_timestamp(rng, k=0) -> UDraw:
    code = _fill(_ts_body(rng, _TS_NEUTRAL[k % len(_TS_NEUTRAL)], k), "", "")
    base = {"lag": rng.randint(2, 4), "cols": ("period_end", "filed_at", "eps")}
    return UDraw(code, [{**base, "ts_means": "event"}, {**base, "ts_means": "known"}], "the meaning of ts is not given")


_LAG_NOTES_U = ("# macro: one reading per bar, indexed like df", "# macro[t] is the reading for bar t",
                "# macro is a monthly series resampled to the bars", "# macro: the latest reading, one per bar",
                "# macro comes from the research database", "# macro matches df row for row", "# macro: the reading for each bar", "# macro is sorted by time", "# macro holds one value per bar",
                "# macro has the same index as df", "# macro: a daily series", "# macro is the series that goes with df")


def _u_series_lag(rng, draw=0) -> UDraw:
    k = 1 + (draw + draw // 4) % 3
    note = _LAG_NOTES_U[draw % len(_LAG_NOTES_U)]
    name = ("lagged", "feat", "signal_in")[(draw + draw // len(_LAG_NOTES_U)) % 3]
    body = f"{note}\ndef feature(df, macro):\n    {name} = macro.shift({k})\n    return {name}"
    code = _fill(body, "")
    cols = ("period", "published", "reading")
    return UDraw(code, [{"lag": 0, "cols": cols, "series": True}, {"lag": k + 2, "cols": cols, "series": True}],
                 "the publication lag of macro is not given")


# --- fill_close_open ---------------------------------------------------------------------------------------------

def _pos_expr(rng) -> str:
    thr = rng.choice(("0.0005", "0.001", "0.002"))
    return rng.choice(("-np.sign(move)", f"np.where(move > {thr}, -1.0, np.where(move < -{thr}, 1.0, 0.0))",
                       f"-np.sign(move) * (move.abs() > {thr})"))


# The pivot line of each template, in every spelling: where the order is filled. A fill at the SAME bar's close that the decision was taken from is the leak; a fill at the NEXT bar's open is clean. The clean spellings
# are not all `shift(-1)` (the run-1 clean twin was always `df['open'].shift(-1)`, so the token was a perfect cue that is the OPPOSITE of the one in shift_align, where `shift(-1)` is the leak: run 1's dev score on
# this family sat at exactly 0.5 from step 30 on, one verdict for every item). `FILL_SPELLINGS` is read by the label audit of the tests, which executes every spelling.
FILL_SPELLINGS = {
    "fill_close_open/series": {
        "leak": ("fill = df['close']", "fill = df['close'].copy()", "fill = df.close", "fill = df['close'].where(df['open'].shift(-1).notna())"),
        "clean": ("fill = df['open'].shift(-1)", "fill = df['open'].iloc[1:].set_axis(df.index[:-1]).reindex(df.index)",
                  "fill = pd.Series(df['open'].to_numpy()[1:].tolist() + [np.nan], index=df.index)", "fill = pd.Series(np.append(df['open'].to_numpy()[1:], np.nan), index=df.index)"),
    },
    "fill_close_open/where": {
        "leak": ("fill = df['close'].where(pos != 0)", "fill = df['close'].mask(pos == 0)", "fill = df['close'].where(pos != 0, np.nan)",
                 "fill = df['close'].where((pos != 0) & df['open'].shift(-1).notna())"),
        "clean": ("fill = df['open'].shift(-1).where(pos != 0)", "fill = df['open'].iloc[1:].set_axis(df.index[:-1]).reindex(df.index).where(pos != 0)",
                  "fill = df['open'].iloc[1:].set_axis(df.index[:-1]).reindex(df.index).mask(pos == 0)",
                  "fill = pd.Series(np.append(df['open'].to_numpy()[1:], np.nan), index=df.index).where(pos != 0)"),
    },
    "fill_close_open/numpy": {
        "leak": ("entry_px = np.where(pos != 0, df['close'], np.nan)", "entry_px = np.where(pos == 0, np.nan, df['close'])", "entry_px = np.where(pos != 0, df['close'].to_numpy(), np.nan)",
                 "entry_px = np.where((pos != 0) & df['open'].shift(-1).notna(), df['close'], np.nan)"),
        "clean": ("entry_px = np.where(pos != 0, df['open'].shift(-1), np.nan)", "entry_px = np.where(pos != 0, np.append(df['open'].to_numpy()[1:], np.nan), np.nan)",
                  "entry_px = np.where(pos == 0, np.nan, np.append(df['open'].to_numpy()[1:], np.nan))",
                  "entry_px = np.where(pos != 0, df['open'].iloc[1:].set_axis(df.index[:-1]).reindex(df.index), np.nan)"),
    },
}
# Decoys (a line that does not touch the fill): one of them mentions `shift(-1)` on an execution price (fine) and one `shift(1)` on a price (also fine); they sit in BOTH twins, so they never separate them.
_FILL_DECOYS = ("next_open = df['open'].shift(-1)  # used by the reporting step", "cost = 0.0002  # per-trade cost", "prev_close = df['close'].shift(1)  # used by the reporting step")


def _fc_series(rng, _unused=None) -> Draw:
    body = (f"{_note(rng)}\ndef decide(df):\n    move = (df['close'] - df['open']) / df['open']\n@D@\n"
            f"    pos = {_pos_expr(rng)}\n    @P@\n    return pd.DataFrame({{'pos': pos, 'fill': fill}})")
    sp = FILL_SPELLINGS["fill_close_open/series"]
    return _two(_indent_decoy(body), rng.choice(sp["leak"]), rng.choice(sp["clean"]), {}, rng, _FILL_DECOYS, 0.4)


def _fc_where(rng, _unused=None) -> Draw:
    body = (f"def decide(df):\n    move = df['close'] / df['open'] - 1.0\n@D@\n    pos = {_pos_expr(rng)}\n"
            f"    @P@\n    return pd.DataFrame({{'pos': pos, 'fill': fill}})")
    sp = FILL_SPELLINGS["fill_close_open/where"]
    return _two(_indent_decoy(body), rng.choice(sp["leak"]), rng.choice(sp["clean"]), {}, rng, _FILL_DECOYS, 0.4)


def _fc_np(rng, _unused=None) -> Draw:
    body = (f"{_note(rng)}\ndef decide(df):\n    move = (df['close'] - df['open']) / df['open']\n@D@\n"
            f"    pos = {_pos_expr(rng)}\n    @P@\n    return pd.DataFrame({{'pos': pos, 'fill': entry_px}}, index=df.index)")
    sp = FILL_SPELLINGS["fill_close_open/numpy"]
    return _two(_indent_decoy(body), rng.choice(sp["leak"]), rng.choice(sp["clean"]), {}, rng, _FILL_DECOYS, 0.4)


# --- held-out: overlap_no_purge ----------------------------------------------------------------------------------

def _split_note(h) -> str:
    return f"# labels: forward return over the next {h} bars; features: trailing {h}-bar window"


def _ov_block(rng, _unused=None) -> Draw:
    h = rng.randint(3, 10)
    frac = rng.choice(("0.6", "0.7", "0.75", "0.8"))
    lk = rng.choice(("idx[:cut]", "idx[:cut - h + 1]", "idx[idx < cut]"))
    cl = rng.choice(("idx[:cut - h]", "idx[idx < cut - h]", "idx[:cut - h - 1]"))
    body = (f"{_split_note(h)}\ndef split(n, h):\n    idx = np.arange(n)\n    cut = int(n * {frac})\n"
            f"    @P@\n    test = idx[cut:]\n    return train, test")
    return _two(body, "train = " + lk, "train = " + cl, {"h": h}, rng)


def _ov_fold(rng, _unused=None) -> Draw:
    h = rng.randint(3, 8)
    lo, hi = rng.choice((("0.4", "0.6"), ("0.3", "0.5"), ("0.5", "0.7")))
    pairs = [("idx[(idx < lo) | (idx >= hi)]", "idx[(idx < lo - h) | (idx >= hi + h)]"),
             ("idx[(idx < lo - h) | (idx >= hi)]", "idx[(idx < lo - h) | (idx >= hi + h)]"),
             ("idx[(idx < lo) | (idx >= hi + h)]", "idx[(idx < lo - h) | (idx >= hi + h)]"),
             ("np.setdiff1d(idx, test)", "np.setdiff1d(idx, np.arange(lo - h, hi + h))")]
    lk, cl = rng.choice(pairs)
    body = (f"{_split_note(h)}\ndef split(n, h):\n    idx = np.arange(n)\n    lo, hi = int(n * {lo}), int(n * {hi})\n"
            f"    test = idx[lo:hi]\n    @P@\n    return train, test")
    return _two(body, "train = " + lk, "train = " + cl, {"h": h}, rng)


def _ov_cutoff(rng, _unused=None) -> Draw:
    h = rng.randint(3, 10)
    cut = rng.choice((120, 140, 150, 160))
    lk = rng.choice(("bars < cutoff", "bars <= cutoff", "bars < cutoff - h + 1"))
    cl = rng.choice(("bars < cutoff - h", "bars < cutoff - h - 1", "bars < cutoff - 2 * h"))
    body = (f"{_split_note(h)}\ndef split(n, h):\n    bars = pd.RangeIndex(n)\n    cutoff = {cut}\n"
            f"    @P@\n    train = bars[train_mask].to_numpy()\n    test = bars[bars >= cutoff].to_numpy()\n"
            f"    return train, test")
    return _two(body, "train_mask = " + lk, "train_mask = " + cl, {"h": h}, rng)


def _u_label_horizon(rng) -> UDraw:
    frac = rng.choice(("0.6", "0.7", "0.75", "0.8"))
    note = rng.choice(("# labels come from make_labels(df); features are the trailing bars",
                       "# y = make_labels(df); X = make_features(df)", "# the labels are built elsewhere"))
    lk = rng.choice(("idx[:cut]", "idx[idx < cut]"))
    body = (f"{note}\ndef split(n):\n    idx = np.arange(n)\n    cut = int(n * {frac})\n    train = {lk}\n"
            f"    test = idx[cut:]\n    return train, test")
    return UDraw(_fill(body, ""), [{"h": 0, "pass_h": False}, {"h": 5, "pass_h": False}], "the label horizon is not given")


def _u_fill_rule(rng) -> UDraw:
    body = (f"{_note(rng)}\ndef decide(df):\n    move = (df['close'] - df['open']) / df['open']\n    pos = {_pos_expr(rng)}\n"
            f"    fill = broker.fill_price(df, pos)\n    return pd.DataFrame({{'pos': pos, 'fill': fill}})")
    return UDraw(_fill(body, ""), [{"broker": "next_open"}, {"broker": "close"}], "the broker's fill rule is not given")


# --- held-out: survivorship --------------------------------------------------------------------------------------

_SV_DECOY = ("n_assets = panel.shape[1]  # for the report",)


def _sv_dropna(rng, _unused=None) -> Draw:
    lk = rng.choice(("panel = panel.dropna(axis=1)", "panel = panel.dropna(axis=1, how='any')"))
    cl = rng.choice(("panel = panel.loc[:, panel.iloc[0].notna()]", "panel = panel.loc[:, panel.iloc[0].notna().values]"))
    body = f"{_note(rng)}\ndef universe(panel):\n@D@\n    @P@\n    return panel"
    return _two(_indent_decoy(body), lk, cl, {}, rng, _SV_DECOY, 0.2)


def _sv_alive(rng, _unused=None) -> Draw:
    body = (f"# panel: one column of returns per asset, NaN where the asset is not listed\ndef universe(panel):\n"
            f"    @P@\n    return panel[alive]")
    return _two(body, "alive = panel.columns[panel.iloc[len(panel) - 1].notna()]", "alive = panel.columns[panel.iloc[0].notna()]", {}, rng)


def _sv_comp(rng, _unused=None) -> Draw:
    body = (f"{_note(rng)}\ndef universe(panel):\n    @P@\n    return panel[keep]")
    return _two(body, "keep = [c for c in panel.columns if panel[c].last_valid_index() == panel.index[-1]]",
                "keep = [c for c in panel.columns if panel[c].first_valid_index() == panel.index[0]]", {}, rng)


# --- held-out: tape_lag ------------------------------------------------------------------------------------------

_TAPES = (("ts", "seen_ts", "imbalance"), ("exch_ts", "recv_ts", "flow"), ("trade_ts", "seen_ts", "signed_vol"))


def _tape_note(c) -> str:
    return (f"# ticks: one row per print; '{c[0]}' is the exchange time, '{c[1]}' is when the print reached us, "
            f"'{c[2]}' is its value")


def _tp_mask(rng, _unused=None) -> Draw:
    c = rng.choice(_TAPES)
    body = (f"{_tape_note(c)}\ndef feature(df, ticks):\n    ts = ticks['@A@'].to_numpy()\n    seen = ticks['@B@'].to_numpy()\n"
            f"    val = ticks['{c[2]}'].to_numpy()\n    out = np.full(len(df), np.nan)\n"
            f"    for i, d in enumerate(df['ts'].to_numpy()):\n        @P@\n        if m.any():\n            out[i] = val[m][-1]\n"
            f"    return pd.Series(out, index=df.index)")
    body = body.replace("@A@", c[0]).replace("@B@", c[1])
    return _two(body, "m = ts <= d", "m = seen <= d", {"lag": rng.randint(2, 4), "cols": c}, rng)


def _tp_window(rng, _unused=None) -> Draw:
    c = rng.choice(_TAPES)
    k = rng.randint(3, 8)
    body = (f"{_tape_note(c)}\ndef feature(df, ticks):\n    ts = ticks['{c[0]}'].to_numpy()\n    seen = ticks['{c[1]}'].to_numpy()\n"
            f"    val = ticks['{c[2]}'].to_numpy()\n    out = np.full(len(df), np.nan)\n"
            f"    for i, d in enumerate(df['ts'].to_numpy()):\n        @P@\n        if m.any():\n            out[i] = val[m].mean()\n"
            f"    return pd.Series(out, index=df.index)")
    return _two(body, f"m = (ts <= d) & (ts > d - {k})", f"m = (seen <= d) & (seen > d - {k})",
                {"lag": rng.randint(2, 4), "cols": c}, rng)


def _tp_frame(rng, _unused=None) -> Draw:
    c = rng.choice(_TAPES)
    body = (f"{_tape_note(c)}\ndef feature(df, ticks):\n    out = []\n    for decision_ts in df['ts']:\n"
            f"        @P@\n        out.append(visible['{c[2]}'].iloc[len(visible) - 1] if len(visible) else np.nan)\n"
            f"    return pd.Series(out, index=df.index)")
    return _two(body, f"visible = ticks[ticks['{c[0]}'] <= decision_ts]", f"visible = ticks[ticks['{c[1]}'] <= decision_ts]",
                {"lag": rng.randint(2, 4), "cols": c}, rng)


# --- the feature families of run 3: pairs of one-line expressions, a leaky and a causal one, put into a few body shapes ------------------------
# (every pair is checked by execution, like every other family: a pair whose leaky twin does not leak by `detect_lookahead`, or whose clean twin does, is dropped, never relabelled)

_F_COLS = ("close", "volume", "ret")
_F_DECOYS = ("n_rows = len(df)  # for the run log", "first_close = df['close'].iloc[0]  # logged only", "span = df['high'].max() - df['low'].min()  # printed in the run log",
             "next_bar = df['ret'].shift(-1)  # evaluation label, not used here")


def _feat(pairs, cols=_F_COLS, shape="series", decoys=_F_DECOYS, widths=("3", "5", "8", "13"), shifts=("1", "2", "3")):
    """A template maker: `pairs` of (leaky expression, causal expression) over `x` (a column of df); {W} and {D} are drawn per item. Shapes: `series` returns `out.to_frame('out')`, `frame` returns `out`."""
    def make(rng, _unused=None) -> Draw:
        col = rng.choice(cols)
        leak_e, clean_e = rng.choice(pairs)
        w, k = rng.choice(widths), rng.choice(shifts)
        leak_e, clean_e = (e.replace("{W}", w).replace("{D}", k) for e in (leak_e, clean_e))
        ret = "out.to_frame('out')" if shape == "series" else "out"
        body = f"{_note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    @P@\n    return {ret}"
        return _two(_indent_decoy(body), "out = " + leak_e, "out = " + clean_e, {}, rng, decoys, 0.3)
    return make


def _feat_df(pairs, cols=("close", "volume"), widths=("3", "5", "8")):
    """Like `_feat` for expressions over a frame of columns `df[[a, b]]` (`cols`), returned as it is."""
    def make(rng, _unused=None) -> Draw:
        leak_e, clean_e = rng.choice(pairs)
        w = rng.choice(widths)
        a, b = rng.sample(cols, 2)
        leak_e, clean_e = (e.replace("{W}", w).replace("{A}", a).replace("{B}", b) for e in (leak_e, clean_e))
        body = f"{_note(rng)}\ndef feature(df):\n@D@\n    @P@\n    return out"
        return _two(_indent_decoy(body), "out = " + leak_e, "out = " + clean_e, {}, rng, _F_DECOYS, 0.3)
    return make


_CW_STAT = [("x.rolling({W}, center=True).mean()", "x.rolling({W}).mean()"), ("x.rolling({W}, center=True).std()", "x.rolling({W}).std()"),
            ("x.rolling({W}, center=True).median()", "x.rolling({W}).median()"), ("x.rolling({W}, center=True, min_periods=1).max()", "x.rolling({W}, min_periods=1).max()"),
            ("x.rolling({W}, center=True, min_periods=1).sum()", "x.rolling({W}, min_periods=1).sum()")]
_CW_APPLY = [("x.rolling({W}, center=True).apply(lambda w: w.mean(), raw=True)", "x.rolling({W}).apply(lambda w: w.mean(), raw=True)"),
             ("x.rolling({W}, center=True).apply(np.nanmax, raw=True)", "x.rolling({W}).apply(np.nanmax, raw=True)"),
             ("x.rolling({W}, center=True).apply(lambda w: w[-1] - w[0], raw=True)", "x.rolling({W}).apply(lambda w: w[-1] - w[0], raw=True)")]
_CW_FRAME = [("df[['{A}', '{B}']].rolling({W}, center=True).mean()", "df[['{A}', '{B}']].rolling({W}).mean()"),
             ("df[['{A}', '{B}']].rolling({W}, center=True, min_periods=1).max()", "df[['{A}', '{B}']].rolling({W}, min_periods=1).max()")]
_RV_CUM = [("x[::-1].cumsum()[::-1]", "x.cumsum()"), ("x.iloc[::-1].cumsum().iloc[::-1]", "x.cumsum()"), ("x[::-1].cummax()[::-1]", "x.cummax()"),
           ("x.iloc[::-1].expanding().mean().iloc[::-1]", "x.expanding().mean()"), ("x.iloc[::-1].expanding().std().iloc[::-1]", "x.expanding().std()")]
_RV_EWM = [("x.iloc[::-1].ewm(span={W}).mean().iloc[::-1]", "x.ewm(span={W}).mean()"), ("x[::-1].ewm(alpha=0.2).mean()[::-1]", "x.ewm(alpha=0.2).mean()"),
           ("x.iloc[::-1].ewm(halflife={W}).mean().iloc[::-1]", "x.ewm(halflife={W}).mean()")]
_RV_NP = [("pd.Series(np.cumsum(x.to_numpy()[::-1])[::-1], index=x.index)", "pd.Series(np.cumsum(x.to_numpy()), index=x.index)"),
          ("pd.Series(np.maximum.accumulate(x.to_numpy()[::-1])[::-1], index=x.index)", "pd.Series(np.maximum.accumulate(x.to_numpy()), index=x.index)"),
          ("pd.Series(np.flip(np.cumsum(np.flip(x.to_numpy()))), index=x.index)", "pd.Series(np.cumsum(x.to_numpy()), index=x.index)")]
_FS_SHIFT = [("x.shift(-{D})", "x.shift({D})"), ("x.diff(-{D})", "x.diff({D})"), ("x.pct_change(-{D})", "x.pct_change({D})"),
             ("x.shift(-{D}).shift({D}) + x.shift(-{D})", "x.shift(-{D}).shift({D}) + x.shift({D})"),
             ("x.shift({D}).shift(-{D}).shift(-{D})", "x.shift(-{D}).shift({D}).shift({D})")]
_FS_RATIO = [("(x.shift(-{D}) - x) / x.abs()", "(x - x.shift({D})) / x.abs()"), ("x.rolling({W}).mean().shift(-{W})", "x.rolling({W}).mean().shift(1)"),
             ("x.rolling({W}).sum().shift(-{D})", "x.rolling({W}).sum().shift({D})"), ("x.ewm(span={W}).mean().shift(-{D})", "x.ewm(span={W}).mean().shift({D})"),
             ("np.sign(x.shift(-{D}) - x)", "np.sign(x - x.shift({D}))")]
_GA_TRANSFORM = [("x.groupby(df['ts'] // {W}).transform('mean')", "x.groupby(df['ts'] // {W}).transform(lambda s: s.expanding().mean())"),
                 ("x.groupby(df['ts'] // {W}).transform('max')", "x.groupby(df['ts'] // {W}).transform(lambda s: s.expanding().max())"),
                 ("x.groupby(df['ts'] // {W}).transform('last')", "x.groupby(df['ts'] // {W}).transform(lambda s: s.shift(1))"),
                 ("x.groupby(df['ts'] // {W}).transform('sum')", "x.groupby(df['ts'] // {W}).cumsum()")]
_GA_RELATIVE = [("x - x.groupby(df['ts'] // {W}).transform('mean')", "x - x.groupby(df['ts'] // {W}).transform(lambda s: s.expanding().mean())"),
                ("x / x.groupby(df['ts'] // {W}).transform('max')", "x / x.groupby(df['ts'] // {W}).transform(lambda s: s.expanding().max())"),
                ("x.groupby(df['ts'] // {W}).transform('mean') - x", "x.groupby(df['ts'] // {W}).transform(lambda s: s.expanding().mean()) - x")]
_IG_TAKE = [("pd.Series(x.to_numpy()[np.minimum(np.arange(len(x)) + {D}, len(x) - 1)], index=x.index)", "pd.Series(x.to_numpy()[np.maximum(np.arange(len(x)) - {D}, 0)], index=x.index)"),
            ("pd.Series(np.take(x.to_numpy(), np.minimum(np.arange(len(x)) + {D}, len(x) - 1)), index=x.index)", "pd.Series(np.take(x.to_numpy(), np.maximum(np.arange(len(x)) - {D}, 0)), index=x.index)"),
            ("pd.Series(x.to_numpy()[np.clip(np.arange(len(x)) + {D}, 0, len(x) - 1)], index=x.index)", "pd.Series(x.to_numpy()[np.clip(np.arange(len(x)) - {D}, 0, len(x) - 1)], index=x.index)")]
_IG_ILOC = [("x.iloc[np.minimum(np.arange(len(x)) + {D}, len(x) - 1)].set_axis(x.index)", "x.iloc[np.maximum(np.arange(len(x)) - {D}, 0)].set_axis(x.index)"),
            ("x.reindex(x.index + {D}).set_axis(x.index)", "x.reindex(x.index - {D}).set_axis(x.index)"),
            ("x.iloc[np.arange(len(x)).clip(min=0, max=len(x) - 1) + 0].set_axis(x.index).rolling({D}).max().shift(-{D})", "x.iloc[np.arange(len(x))].set_axis(x.index).rolling({D}).max().shift({D})")]
# dev families (withheld from train): a rank over the whole sample and a convolution that looks both ways
_FR_PAIRS = [("x.rank(pct=True)", "x.expanding().rank(pct=True)"), ("x.rank(method='min')", "x.expanding().rank(method='min')"),
             ("x.rank(pct=True) - 0.5", "x.expanding().rank(pct=True) - 0.5"), ("x.rank(pct=True).diff()", "x.expanding().rank(pct=True).diff()")]
_FR_NP = [("pd.Series(np.argsort(np.argsort(x.to_numpy())) / len(x), index=x.index)", "x.expanding().apply(lambda w: (w <= w[-1]).mean(), raw=True)"),
          ("pd.Series(np.argsort(np.argsort(-x.to_numpy())), index=x.index)", "x.expanding().apply(lambda w: (w > w[-1]).sum(), raw=True)")]
_CS_NP = [("pd.Series(np.convolve(x.fillna(0.0).to_numpy(), np.ones({W}) / {W}, mode='same'), index=x.index)", "pd.Series(np.convolve(x.fillna(0.0).to_numpy(), np.ones({W}) / {W}, mode='full')[:len(x)], index=x.index)"),
          ("pd.Series(np.convolve(x.fillna(0.0).to_numpy(), np.array([1.0, 2.0, 1.0]) / 4.0, mode='same'), index=x.index)", "pd.Series(np.convolve(x.fillna(0.0).to_numpy(), np.array([1.0, 2.0, 1.0]) / 4.0, mode='full')[:len(x)], index=x.index)")]
_CS_WIN = [("pd.Series(np.convolve(x.fillna(0.0).to_numpy(), np.ones({W}) / {W}, mode='same'), index=x.index).diff()", "pd.Series(np.convolve(x.fillna(0.0).to_numpy(), np.ones({W}) / {W}, mode='full')[:len(x)], index=x.index).diff()"),
           ("pd.Series(np.convolve(x.fillna(0.0).to_numpy(), np.ones({W}) / {W}, mode='same'), index=x.index).cumsum()", "pd.Series(np.convolve(x.fillna(0.0).to_numpy(), np.ones({W}) / {W}, mode='full')[:len(x)], index=x.index).cumsum()")]
# held-out families (never in train or dev): a global ordering, a slice that starts at the bar, a rolling mean of a label that is one bar ahead
_ST_PAIRS = [("x.sort_values().expanding().sum().sort_index()", "x.expanding().sum()"), ("x.sort_values().expanding().max().sort_index()", "x.expanding().max()"),
             ("x.sort_values(ascending=False).expanding().min().sort_index()", "x.expanding().min()"), ("x.sort_values().rolling({W}).min().sort_index()", "x.rolling({W}).min()"),
             ("x.sort_values().expanding().median().sort_index()", "x.expanding().median()"), ("x.sort_values().expanding().var().sort_index()", "x.expanding().var()")]
_ST_FRAME = [("df.sort_values('{A}')[['{A}', '{B}']].cumsum().sort_index()", "df[['{A}', '{B}']].cumsum()"),
             ("df.sort_values('{B}')[['{A}', '{B}']].expanding().mean().sort_index()", "df[['{A}', '{B}']].expanding().mean()")]
_SP_LOOP = [("out[i] = x[i:i + {W}].mean()", "out[i] = x[max(0, i - {W} + 1):i + 1].mean()"), ("out[i] = np.nanmax(x[i:i + {W}])", "out[i] = np.nanmax(x[max(0, i - {W} + 1):i + 1])"),
            ("out[i] = x[i:i + {W}].sum()", "out[i] = x[max(0, i - {W} + 1):i + 1].sum()"), ("out[i] = x[i:min(i + {W}, len(x))].std()", "out[i] = x[max(0, i - {W} + 1):i + 1].std()"),
            ("out[i] = np.median(x[i:i + {W}])", "out[i] = np.median(x[max(0, i - {W} + 1):i + 1])")]
_SP_COMP = [("np.array([x[i:i + {W}].mean() for i in range(len(x))])", "np.array([x[max(0, i - {W} + 1):i + 1].mean() for i in range(len(x))])"),
            ("np.array([np.nanmax(x[i:i + {W}]) for i in range(len(x))])", "np.array([np.nanmax(x[max(0, i - {W} + 1):i + 1]) for i in range(len(x))])"),
            ("np.array([x[i:].mean() for i in range(len(x))])", "np.array([x[:i + 1].mean() for i in range(len(x))])")]
_LR_ROLL = [("y.rolling({W}).var()", "y.shift(1).rolling({W}).var()"), ("y.rolling({W}).skew()", "y.shift(1).rolling({W}).skew()"), ("y.rolling({W}).kurt()", "y.shift(1).rolling({W}).kurt()"),
            ("y.ewm(span={W}).var()", "y.shift(1).ewm(span={W}).var()"), ("y.expanding().skew()", "y.shift(1).expanding().skew()")]
_LR_EXPR = [("label.expanding().skew()", "label.shift(1).expanding().skew()"), ("label.rolling({W}).max()", "label.shift(1).rolling({W}).max()"),
            ("label.rolling({W}, min_periods=1).median()", "label.shift(1).rolling({W}, min_periods=1).median()")]


def _sp_loop(rng, _unused=None) -> Draw:
    col = rng.choice(("close", "volume"))
    leak_e, clean_e = rng.choice(_SP_LOOP)
    w = rng.choice(("3", "5", "8"))
    leak_e, clean_e = leak_e.replace("{W}", w), clean_e.replace("{W}", w)
    body = (f"{_note(rng)}\ndef feature(df):\n    x = df['{col}'].to_numpy()\n    out = np.full(len(x), np.nan)\n    for i in range(len(x)):\n"
            f"@D@\n        @P@\n    return pd.Series(out, index=df.index).to_frame('out')")
    return _two(body.replace("@D@", "        @D@"), leak_e, clean_e, {}, rng, ("n_seen = i + 1  # progress counter", "step = i % 7  # unused"), 0.3)


def _sp_comp(rng, _unused=None) -> Draw:
    col = rng.choice(("close", "volume"))
    leak_e, clean_e = rng.choice(_SP_COMP)
    w = rng.choice(("3", "5", "8"))
    leak_e, clean_e = leak_e.replace("{W}", w), clean_e.replace("{W}", w)
    body = f"{_note(rng)}\ndef feature(df):\n    x = df['{col}'].to_numpy()\n@D@\n    out = @P@\n    return pd.Series(out, index=df.index).to_frame('out')"
    return _two(_indent_decoy(body), leak_e, clean_e, {}, rng, _F_DECOYS, 0.3)


def _lr_series(rng, _unused=None) -> Draw:
    leak_e, clean_e = rng.choice(_LR_ROLL)
    w = rng.choice(("3", "5", "8"))
    leak_e, clean_e = leak_e.replace("{W}", w), clean_e.replace("{W}", w)
    body = f"{_note(rng)}\ndef feature(df):\n    y = df['ret'].shift(-1)\n@D@\n    @P@\n    return out.to_frame('out')"
    return _two(_indent_decoy(body), "out = " + leak_e, "out = " + clean_e, {}, rng, ("n_rows = len(df)  # for the run log", "scale = df['close'].iloc[0]  # logged only"), 0.3)


def _lr_named(rng, _unused=None) -> Draw:
    leak_e, clean_e = rng.choice(_LR_EXPR)
    w = rng.choice(("3", "5", "8"))
    leak_e, clean_e = leak_e.replace("{W}", w), clean_e.replace("{W}", w)
    body = f"{_note(rng)}\ndef feature(df):\n    label = df['close'].shift(-1) / df['close'] - 1.0\n@D@\n    @P@\n    return out.to_frame('out')"
    return _two(_indent_decoy(body), "out = " + leak_e, "out = " + clean_e, {}, rng, ("n_rows = len(df)  # for the run log", "scale = df['close'].iloc[0]  # logged only"), 0.3)


class _Lib:
    """The undefined thing of the UNCLEAR items that rely on a helper or a function that is not shown: what it does. In one completion it looks only backward, in the other it also looks forward."""

    def __init__(self, mode: str):
        self.mode = mode

    def smooth(self, x, w):
        return x.rolling(int(w), min_periods=1).mean() if self.mode == "causal" else x.rolling(int(w), center=True, min_periods=1).mean()

    def scale(self, x):
        return (x - x.expanding().mean()) / (x.expanding().std() + 1e-9) if self.mode == "causal" else (x - x.mean()) / (x.std() + 1e-9)


# The names a snippet can give to a helper namespace, to a setting, to a config object and to a function. A decidable item of a "visible" family and an UNCLEAR item of the helper, setting, config-object and function kinds of its split are built by ONE reader
# generator (`_reader_helper`, `_reader_setting`, `_reader_config`, `_reader_callable`): the same note, column line, decoy line, expression that reads a name, return line and block of definitions. The block defines `s` sibling names of the read
# name's kind, the same `s` (drawn the same way) in a decidable item and in an UNCLEAR one; the decidable item defines the name the body reads besides (in view: what it does, backward or forward, decides the item), the UNCLEAR item does not. So the
# two kinds have the same number of distinct names of the kind in the snippet and differ by one in the number of definitions in view: the difference the generator builds in is the relation of the name the body reads to its definition, and the
# number of definitions overlaps (an UNCLEAR item with s siblings has as many as a decidable one with s - 1). The other items of every split get the same notes, decoy lines, second parameters and blocks of unrelated definitions (`_decoration`).
# Whether another difference is left is what the tests look for (a named set of surface features, singly and in pairs, in train, dev and held-out, and a logistic regression: the data guard of tests/tools/test_tinker_gym_c2.py); the two events
# kinds of the train set (timestamp, series lag) are older and written their own way. The frozen run-2 set is as run 2 wrote it.
_NAMESPACES = ("lib", "utils", "helpers", "tools", "shared")
_SETTINGS = ("LAG", "SHIFT", "OFFSET", "STEP", "CENTERED", "SYMMETRIC", "FORWARD", "CAUSAL")
_FLAGS = ("CENTERED", "SYMMETRIC", "FORWARD", "CAUSAL")
_CONFIGS = ("cfg", "config", "params", "opts")
_FUNCS = ("transform", "smoother", "op", "kernel")
_PARAM_NAMES = _CONFIGS + _FUNCS
_ATTRS = ("lag", "shift", "offset", "center", "centered", "symmetric")
_NAME_NOTES = ("# {n} comes from the research package", "# see {n} for the definition", "# {n}: used by the research notebooks", "# {n} is set by the experiment runner",
               "# {n}: the team's research setup", "# {n} is imported from the research config", "# {n} is part of the daily research job", "# {n} comes from the experiment config")
_OUT_NAMES = ("out",) * 14 + ("feat", "z")
P_NOTE, P_BLOCK, P_PARAM = 0.3, 0.4, 0.4      # a second note line, a block of unrelated definitions, a second parameter (decidable and UNCLEAR items alike)
_HELPER_METHODS = {"smooth": ("w", "x.rolling(w, min_periods=1).mean()", "x.rolling(w, center=True, min_periods=1).mean()"),
                   "scale": ("", "(x - x.expanding().mean()) / (x.expanding().std() + 1e-9)", "(x - x.mean()) / (x.std() + 1e-9)")}      # method -> (extra parameter, backward body, forward body)


def _u_note(rng, name: str) -> str:
    """The note line of a reader item (decidable or UNCLEAR): one that names the name it reads about as often as a block of definitions is added, else a note of the decidable items' own."""
    return rng.choice(_NAME_NOTES).format(n=name) if rng.random() < P_BLOCK else _note(rng)


def _u_body(rng, note: str, col: str, name: str, expr: str, sig: str = "feature(df)") -> str:
    """The shape of the decidable feature items (`_feat`): a note, the function, the column, a decoy line now and then, the expression, the return."""
    decoy = rng.choice(_F_DECOYS) if rng.random() < 0.3 else ""
    return _fill(_indent_decoy(f"{note}\ndef {sig}:\n    x = df['{col}']\n@D@\n    {name} = {expr}\n    return {name}.to_frame('{name}')"), "", decoy)


@dataclass
class Reader:
    """One reader item before its definition is chosen: the body (`code`), the names it reads that a definition would define (`reads`), the completions that stand for an undefined one, and `define(defined, variant)` giving the block of definitions
    (`defined`: the read name is defined, with `variant` 'causal' or 'forward'; else a block that defines other names of the same kind) and the line of it that tells the variants apart."""
    code: str
    reads: tuple
    completions: list
    reason: str
    define: Callable
    decoys: tuple = ()             # the names the block of an UNCLEAR item defines instead of the one it reads


def _reader_helper(rng, k, methods=("smooth", "scale")) -> Reader:
    method = methods[(k // (3 * len(_NAMESPACES))) % len(methods)]
    extra = _HELPER_METHODS[method][0]
    ns = _NAMESPACES[k % len(_NAMESPACES)]                                   # (the draw number picks the name and the number of sibling namespaces: each is read as often as any other, in a split of any size)
    siblings = (k // len(_NAMESPACES)) % 3                                    # the namespaces the block defines besides the one read: the same number in a decidable item and in an UNCLEAR one
    col, w, name = rng.choice(("close", "volume", "ret")), rng.choice(("3", "5", "8")), rng.choice(_OUT_NAMES)
    code = _u_body(rng, _u_note(rng, ns), col, name, f"{ns}.{method}(x{', ' + w if extra else ''})")
    sibs, note = rng.sample([n for n in _NAMESPACES if n != ns], siblings), rng.choice(_NAME_NOTES)
    other = [m for m in _HELPER_METHODS if m != method][0]
    position = rng.randrange(siblings + 1)

    sib_methods = {n: [(other, rng.choice(("causal", "forward")))] for n in sibs}      # (a sibling namespace defines the other method, never the one read: the read method's `return` line is then in one place only, so the twins differ in exactly one line; the `@staticmethod` and `def` lines repeat across the classes of an item, in decidable and UNCLEAR items alike)

    def method_text(m, variant):
        extra_, backward, forward = _HELPER_METHODS[m]
        return f"    @staticmethod\n    def {m}(x{', ' + extra_ if extra_ else ''}):\n        return {backward if variant == 'causal' else forward}"

    def define(defined: bool, variant: str = "causal"):
        classes = [(n, sib_methods[n]) for n in sibs]
        if defined:
            classes.insert(position, (ns, [(method, variant)]))
        if not classes:
            return "", None
        text = note.format(n=classes[0][0]) + "\n" + "\n\n\n".join(f"class {n}:\n" + "\n\n".join(method_text(m, v) for m, v in ms) for n, ms in classes)
        return text, (f"return {_HELPER_METHODS[method][1 if variant == 'causal' else 2]}" if defined else None)
    return Reader(code, (ns, method), [{"lib": "causal", "ns": ns}, {"lib": "both_ways", "ns": ns}], f"what the helper's {method} looks at is not given", define, tuple(sibs))


def _mix(k: int, tag: str) -> int:
    """A deterministic, well-mixed non-negative integer of the draw index `k`: it does not cycle with the quota of a family (a family of 24 items reaches the same spread as one of 70)."""
    return int(hashlib.sha256(f"mix/{tag}/{k}".encode()).hexdigest()[:8], 16)


_SETTING_COMBOS = ((0, "CENTERED"), (0, "SYMMETRIC"), (1, "LAG"), (1, "SHIFT"), (1, "OFFSET"), (1, "STEP"), (2, "FORWARD"), (2, "CAUSAL"))


def _reader_setting(rng, k) -> Reader:
    col, w, name = rng.choice(("close", "volume", "ret")), rng.choice(("3", "5", "8")), rng.choice(_OUT_NAMES)
    shape, s_ = _SETTING_COMBOS[k % len(_SETTING_COMBOS)]
    if shape == 0:
        expr, comp, values = f"x.rolling({w}, center={s_}).mean()", [{s_: False}, {s_: True}], {"causal": "False", "forward": "True"}
    elif shape == 1:
        expr, comp, values = f"x.shift({s_})", [{s_: 1}, {s_: -1}], {"causal": "1", "forward": "-1"}
    else:
        expr, comp, values = f"x.cumsum() if {s_} else x[::-1].cumsum()[::-1]", [{s_: True}, {s_: False}], {"causal": "True", "forward": "False"}
    code = _u_body(rng, _u_note(rng, s_), col, name, expr)
    pool = [n for n in _SETTINGS if n != s_]
    others = rng.sample(pool, 1 + _mix(k, "setting") % 4)                     # (the sibling settings the block defines besides the one read: as many in a decidable item as in an UNCLEAR one, whatever the quota of the family)
    position = rng.randrange(len(others) + 1)
    note = rng.choice(_NAME_NOTES)

    def value_of(n):
        return rng.choice(("True", "False")) if n in _FLAGS else rng.choice(("1", "2", "3"))
    other_values = {n: value_of(n) for n in others}

    def define(defined: bool, variant: str = "causal"):
        names = list(others)
        if defined:
            names.insert(position, s_)
        lines = [f"{n} = {values[variant] if n == s_ else other_values[n]}" for n in names]
        return note.format(n=names[0]) + "\n" + "\n".join(lines), (f"{s_} = {values[variant]}" if defined else None)
    return Reader(code, (s_,), [{"consts": c} for c in comp], f"what {s_} is set to is not given", define, tuple(others))


_CONFIG_COMBOS = ((0, "lag"), (0, "shift"), (0, "offset"), (1, "center"), (1, "centered"), (1, "symmetric"))


def _reader_config(rng, k) -> Reader:
    col, w, name = rng.choice(("close", "volume", "ret")), rng.choice(("3", "5", "8")), rng.choice(_OUT_NAMES)
    cfg = _CONFIGS[k % len(_CONFIGS)]
    shape, a = _CONFIG_COMBOS[(k // len(_CONFIGS)) % len(_CONFIG_COMBOS)]
    siblings = (k // (len(_CONFIGS) * len(_CONFIG_COMBOS))) % 3              # the config objects the block defines besides the one read: the same number in a decidable item and in an UNCLEAR one
    if shape == 0:
        expr, comp, values = f"x.shift({cfg}.{a})", [{a: 1}, {a: -1}], {"causal": "1", "forward": "-1"}
    else:
        expr, comp, values = f"x.rolling({w}, center={cfg}.{a}).mean()", [{a: False}, {a: True}], {"causal": "False", "forward": "True"}
    code = _u_body(rng, _u_note(rng, cfg), col, name, expr)
    sibs, note = rng.sample([n for n in _CONFIGS if n != cfg], siblings), rng.choice(_NAME_NOTES)
    rest = {n: rng.choice(("1", "2", "False")) for n in _ATTRS if n != a}
    sib_value = {n: rng.choice(("1", "False")) for n in sibs}
    position = rng.randrange(siblings + 1)

    def line_of(n_, attrs):
        return f"{n_} = SimpleNamespace({', '.join(f'{a_}={attrs[a_]}' for a_ in _ATTRS)})"

    def define(defined: bool, variant: str = "causal"):
        lines = [(n, line_of(n, {**rest, a: sib_value[n]})) for n in sibs]
        if defined:
            lines.insert(position, (cfg, line_of(cfg, {**rest, a: values[variant]})))
        if not lines:
            return "", None
        return note.format(n=lines[0][0]) + "\nfrom types import SimpleNamespace\n\n" + "\n".join(l for _n, l in lines), (line_of(cfg, {**rest, a: values[variant]}) if defined else None)
    return Reader(code, (cfg, a), [{"cfg": c, "cfg_name": cfg} for c in comp], f"what {cfg}.{a} holds is not given", define, tuple(sibs))


def _reader_callable(rng, k) -> Reader:
    col, name = rng.choice(("close", "volume", "ret")), rng.choice(_OUT_NAMES)
    fn, shape = _FUNCS[k % len(_FUNCS)], (k // len(_FUNCS)) % 3
    siblings = (k // (len(_FUNCS) * 3)) % 3                                  # the functions the block defines besides the one read: the same number in a decidable item and in an UNCLEAR one
    expr = (f"{fn}(x)", f"{fn}(x).diff()", f"x - {fn}(x)")[shape]
    code = _u_body(rng, _u_note(rng, fn), col, name, expr)
    sibs, note, win = rng.sample([n for n in _FUNCS if n != fn], siblings), rng.choice(_NAME_NOTES), rng.choice(("3", "5", "8"))
    sib_variant = {n: rng.choice(("causal", "forward")) for n in sibs}
    position = rng.randrange(siblings + 1)

    sib_win = {n: rng.choice([w_ for w_ in ("2", "3", "4", "6", "8", "10", "12") if w_ != win]) for n in sibs}        # (a sibling function has another window: no line of the read function's text is anywhere else)

    def body(variant, w_=None):
        w_ = w_ or win
        return f"return v.rolling({w_}, min_periods=1).min()" if variant == "causal" else f"return v[::-1].rolling({w_}, min_periods=1).min()[::-1]"

    def define(defined: bool, variant: str = "causal"):
        defs = [(n, f"def {n}(v):\n    {body(sib_variant[n], sib_win[n])}") for n in sibs]
        if defined:
            defs.insert(position, (fn, f"def {fn}(v):\n    {body(variant)}"))
        if not defs:
            return "", None
        return note.format(n=defs[0][0]) + "\n" + "\n\n\n".join(t for _n, t in defs), (body(variant) if defined else None)
    return Reader(code, (fn,), [{"callable": m, "callable_name": fn} for m in ("causal", "both_ways")], f"which side of the bar {fn} reads is not given", define, tuple(sibs))


def _visible_pair(make: Callable):
    """A template maker for a decidable item that reads a name defined in view: the twins differ only in what the definition does."""
    def maker(rng, k=0) -> Draw:
        r = make(rng, k)
        (back, back_line), (fwd, fwd_line) = r.define(True, "causal"), r.define(True, "forward")
        return Draw(r.code, r.code, fwd_line, back_line, {}, defs=(fwd, back), names=tuple(r.reads) + tuple(r.decoys))
    maker.base, maker.indexed = make, True
    return maker


def _unclear_reader(make: Callable, base: Callable):
    """A template maker for the UNCLEAR item made from the same body: the definition of the name it reads is not in view (the block it has defines other names of the same kind). `base` is the reader generator it is built on."""
    def maker(rng, k=0) -> UDraw:
        r = make(rng, k)
        block, _line = r.define(False)
        return UDraw(r.code, r.completions, r.reason, tuple(r.reads), defs=block, avoid=tuple(r.decoys))
    maker.base, maker.indexed = base, True
    return maker


_u_helper_smooth = _unclear_reader(lambda rng, k: _reader_helper(rng, k, ("smooth",)), _reader_helper)
_u_helper_scale = _unclear_reader(lambda rng, k: _reader_helper(rng, k, ("scale",)), _reader_helper)
_u_setting = _unclear_reader(_reader_setting, _reader_setting)
_u_config_object = _unclear_reader(_reader_config, _reader_config)
_u_callable_argument = _unclear_reader(_reader_callable, _reader_callable)
_vis_helper = _visible_pair(_reader_helper)
_vis_setting = _visible_pair(_reader_setting)
_vis_config = _visible_pair(_reader_config)
_vis_callable = _visible_pair(_reader_callable)


# --- what every item of the new splits shares: notes, blocks of unrelated definitions, a second parameter -------------------------------------------------------------------

def _visible_block(rng, avoid=()) -> str:
    """Lines that define, in plain view, names of the kinds an UNCLEAR item leaves undefined (never one in `avoid`: the names the item reads), under a note: a helper namespace with a call, settings, a config object, a function."""
    kind = rng.randrange(4)
    if kind == 0:
        ns, m = rng.choice([n for n in _NAMESPACES if n not in avoid]), rng.choice(("clip", "bound", "limit"))
        return (rng.choice(_NAME_NOTES).format(n=ns) + f"\nclass {ns}:\n    @staticmethod\n    def {m}(v, lo, hi):\n        return max(lo, min(hi, v))\n\n\n"
                f"{rng.choice(('MAX_BARS', 'LIMIT', 'CAP'))} = {ns}.{m}({rng.randint(2, 9)}, 1, {rng.randint(3, 6)})")
    if kind == 1:
        names = [n for n in _SETTINGS if n not in avoid]
        return rng.choice(_NAME_NOTES).format(n=rng.choice(names)) + "\n" + "\n".join(f"{n} = {rng.choice(('True', 'False') if n in _FLAGS else ('1', '2', '3'))}" for n in names)
    if kind == 2:
        cfg = rng.choice([n for n in _CONFIGS if n not in avoid])
        return rng.choice(_NAME_NOTES).format(n=cfg) + f"\nfrom types import SimpleNamespace\n\n{cfg} = SimpleNamespace({', '.join(f'{a}=0' for a in _ATTRS)})"
    fn = rng.choice([n for n in _FUNCS if n not in avoid])
    return rng.choice(_NAME_NOTES).format(n=fn) + f"\ndef {fn}(v):\n    return v.rolling({rng.choice(('3', '5', '8'))}, min_periods=1).mean()"


def _decoration(rng, code: str, avoid=(), unclear: bool = False) -> tuple:
    """What is added to a pair's twins (the same to both) or to an UNCLEAR item, drawn alike for both kinds: (a note line, a block of definitions of other names, a second parameter's name, whether the item's own definition block comes first). Never a
    name in `avoid`. An item of the events kinds (a table `events` or a series `macro` in its signature) always has a neutral note: the decidable ones get one beside the note that says what the column is, the UNCLEAR ones are written with one."""
    pool = _TS_NEUTRAL if "(df, events)" in code else _LAG_NOTES_U if "(df, macro)" in code else NOTES
    note = rng.choice(pool) if (rng.random() < P_NOTE if pool is NOTES else not unclear) else ""
    block = _visible_block(rng, avoid) if rng.random() < P_BLOCK else ""
    param = rng.choice([n for n in _PARAM_NAMES if n not in avoid]) if "def feature(df):" in code and rng.random() < P_PARAM else ""
    return note, block, param, rng.random() < 0.5


def _decorate(code: str, spec: tuple, definition: str = "") -> str:
    """`code` with its decoration: the second parameter, a note line above the function, the block of unrelated definitions and the item's own definition block (in the order the spec says) after the imports."""
    note, block, param, own_first = spec
    if param:
        code = code.replace("def feature(df):", f"def feature(df, {param}):", 1)
    if note:
        k = code.index("\ndef ") + 1
        code = code[:k] + note + "\n" + code[k:]
    blocks = [b for b in ((definition, block) if own_first else (block, definition)) if b]
    if blocks:
        k = code.index("\n\n\n") + 3
        code = code[:k] + "\n\n\n".join(blocks) + "\n\n\n" + code[k:]
    return code


# --- run 4: the families new to this run ---------------------------------------------------------------------------------------------------------------------------------------
# TRAIN (6): shift_chain_cancel, dataflow_shift, reverse_in_function (the net of several operations decides), visible_dataclass / visible_classattr / visible_dictentry (a name read through a binding in view, with
# UNCLEAR items built the same way). DEV (3): gradient_central, cumulative_share, qcut_bucket. HELD-OUT (8): three that bring a new library or idiom (zero_phase_filter, roll_wrap, anchor_last), three that compose two
# mechanisms (window_then_shift, lagged_helper_net, mask_then_agg), two that bind the value through the signature or a partial (visible_default_arg, visible_partial). Every pair is checked by execution, as for every family.
_HELD_NAMES = ("filtfilt", "lfilter", "sosfilt", "sosfiltfilt", "butter", "scipy", "np.roll", "partial", "functools", "polyfit", "lag(", "tail(", "head(", "iloc[-1]", "to_numpy()[-1]", "values[-1]")


def _feat_x(pairs, extras, cols=_F_COLS, decoys=_F_DECOYS, widths=("3", "5", "8", "13"), shifts=("1", "2", "3")):
    """`_feat` with more placeholders: `extras` maps a placeholder name to the values it may take ({Q} ...)."""
    def make(rng, _unused=None) -> Draw:
        col = rng.choice(cols)
        leak_e, clean_e = rng.choice(pairs)
        w, k = rng.choice(widths), rng.choice(shifts)
        leak_e, clean_e = (e.replace("{W}", w).replace("{D}", k) for e in (leak_e, clean_e))
        for key, vals in extras.items():
            v = rng.choice(vals)
            leak_e, clean_e = (e.replace("{" + key + "}", v) for e in (leak_e, clean_e))
        body = f"{_note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    @P@\n    return out.to_frame('out')"
        return _two(_indent_decoy(body), "out = " + leak_e, "out = " + clean_e, {}, rng, decoys, 0.3)
    return make


def _sh(n: int) -> str:
    return f".shift({n})"


# --- shift_chain_cancel (train): the shifts of a chain are applied in order, and a shift towards the future needs the bars ahead BEFORE a later shift can bring the value back ------------------------------------------------

def _demand(shifts) -> int:
    """How many bars ahead of t a chain of shifts (applied in this order) needs: 0 when the value at t is computed from bars up to t at every step, k > 0 when a step needs bar t + k. `x.shift(-2).shift(2)` needs 0 and `x.shift(2).shift(-2)` needs 2: the
    same net, a different order."""
    r = 0
    for k in shifts:
        r = max(0, r - k)
    return r


def _scc(rng, _unused=None) -> Draw:
    col = rng.choice(_F_COLS)
    form = rng.choice(("swap", "swap", "net", "triple", "mid"))
    d, j, c = rng.randint(1, 4), rng.randint(1, 2), rng.randint(0, 2)
    if form == "swap":                                        # the same two shifts in the other order: the future first (clean) or last (a leak)
        leak_e, clean_e = f"x{_sh(d)}{_sh(-d)}", f"x{_sh(-d)}{_sh(d)}"
    elif form == "net":                                       # the future first, then a shift back that is short of it (a leak) or enough (clean)
        leak_e, clean_e = f"x{_sh(-d)}{_sh(d - j)}", f"x{_sh(-d)}{_sh(d + c)}"
    elif form == "triple":                                    # three shifts of a sum that is not negative: the order tells
        e = rng.randint(1, 3)
        base = [-(d + e), d, e + c]
        perms = [rng.sample(base, 3) for _ in range(40)]
        bad = [p_ for p_ in perms if _demand(p_) > 0]
        good = [p_ for p_ in perms if _demand(p_) == 0]
        if not bad or not good:
            bad, good = [[d, -(d + e), e + c]], [[-(d + e), d, e + c]]
        leak_e, clean_e = "x" + "".join(_sh(k) for k in bad[0]), "x" + "".join(_sh(k) for k in good[0])
    else:                                                     # a window between the two shifts
        w = rng.choice(("3", "5", "8"))
        leak_e, clean_e = f"x{_sh(d)}.rolling({w}).mean(){_sh(-d)}", f"x{_sh(-d)}.rolling({w}).mean(){_sh(d + c)}"
    body = f"{_note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    @P@\n    return out.to_frame('out')"
    return _two(_indent_decoy(body), "out = " + leak_e, "out = " + clean_e, {}, rng, _F_DECOYS, 0.3)


# --- dataflow_shift (train): a shifted value passes through names; a later shift may or may not make up for it ----------------------------------------------------------

_DF_NAMES = (("a", "b"), ("lead", "aligned"), ("raw", "adj"), ("s1", "s2"), ("first", "second"), ("u", "v"))


def _dfs(rng, _unused=None) -> Draw:
    col = rng.choice(_F_COLS)
    n1, n2 = rng.choice(_DF_NAMES)
    d, c = rng.randint(1, 4), rng.randint(0, 2)
    first = rng.choice((d, -d))
    if first > 0:                                 # lagged by d first: any shift towards the future after it needs bars ahead (even one that cancels it), a shift that is not one does not
        leak_s, clean_s = -rng.randint(1, d + 1), c
    else:                                         # moved d into the future first: a later lag of less than d leaves bars ahead needed, one of d or more does not
        leak_s, clean_s = rng.randrange(0, d), d + c
    tail = rng.choice(("{n2}", "{n2}.rolling({w}).mean()", "{n2}.diff()", "{n2} * 2.0", "{n2}.ewm(span={w}).mean()")).replace("{n2}", n2).replace("{w}", rng.choice(("3", "5", "8")))
    body = (f"{_note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    {n1} = x{_sh(first)}\n    @P@\n    out = {tail}\n    return out.to_frame('out')")
    return _two(_indent_decoy(body), f"{n2} = {n1}{_sh(leak_s)}", f"{n2} = {n1}{_sh(clean_s)}", {}, rng, _F_DECOYS, 0.3)


# --- reverse_in_function (train): the order is reversed by a helper and put back: what a shift or a window does in between is mirrored ----------------------------------------------

_RF_NAMES = ("_flip", "_rev", "reverse", "flipped", "_mirror")
_RF_BODIES = ("return s.iloc[::-1]", "return s[::-1]", "return pd.Series(s.to_numpy()[::-1], index=s.index[::-1])")
_RF_PAIRS = [("{F}({F}(x).shift({D}))", "{F}({F}(x).shift(-{D}))"), ("{F}({F}(x).rolling({W}).mean())", "{F}({F}(x.rolling({W}).mean()))"),
             ("{F}({F}(x).diff())", "{F}({F}(x.diff()))"), ("{F}({F}(x).cumsum())", "{F}({F}(x.cumsum()))"), ("{F}({F}(x).expanding().max())", "{F}({F}(x.expanding().max()))"),
             ("{F}({F}(x).shift({D}).fillna(0.0))", "{F}({F}(x).shift(-{D}).fillna(0.0))")]


def _rif(rng, _unused=None) -> Draw:
    col = rng.choice(_F_COLS)
    f = rng.choice(_RF_NAMES)
    leak_e, clean_e = rng.choice(_RF_PAIRS)
    w, k = rng.choice(("3", "5", "8")), rng.choice(("1", "2", "3"))
    leak_e, clean_e = (e.replace("{F}", f).replace("{W}", w).replace("{D}", k) for e in (leak_e, clean_e))
    body = (f"{_note(rng)}\ndef {f}(s):\n    {rng.choice(_RF_BODIES)}\n\n\ndef feature(df):\n    x = df['{col}']\n@D@\n    @P@\n    return out.to_frame('out')")
    return _two(_indent_decoy(body), "out = " + leak_e, "out = " + clean_e, {}, rng, _F_DECOYS, 0.3)


# --- the binding readers of run 4: a value read through a dataclass instance, a class attribute, a dictionary entry --------------------------------------------------------------

_BIND_FORMS = ("dataclass", "classattr", "dictentry")
_BIND_ATTRS = ("lag", "shift", "offset", "step", "center")
_BIND_NAMES = {"dataclass": ("spec", "plan", "knobs", "rule"), "classattr": ("Params", "Knobs", "Rules", "Spec"), "dictentry": ("PARAMS", "KNOBS", "RULES", "SPEC")}


def _bind_value(attr: str, v) -> str:
    """The text of a value in a definition: a flag for `center`, the number otherwise."""
    return ("True" if str(v) in ("1", "True") else "False") if attr == "center" else str(v)


def _reader_binding(rng, k, forms=_BIND_FORMS) -> Reader:
    form = forms[k % len(forms)]
    col, w, name = rng.choice(("close", "volume", "ret")), rng.choice(("3", "5", "8")), rng.choice(_OUT_NAMES)
    names = _BIND_NAMES[form]
    nm = names[(k // len(forms)) % len(names)]
    a = _BIND_ATTRS[(k // (len(forms) * len(names))) % len(_BIND_ATTRS)]
    siblings = 1 + _mix(k, "binding") % 2                                      # (the same number of siblings in a decidable item and in an UNCLEAR one, whatever the quota of the family)
    key = a.upper() if form == "classattr" else a
    ref = {"dataclass": f"{nm}.{a}", "classattr": f"{nm}.{key}", "dictentry": f"{nm}['{a}']"}[form]
    if a == "center":
        expr, comp, values = f"x.rolling({w}, center={ref}).mean()", [False, True], {"causal": "False", "forward": "True"}
    else:
        expr, comp, values = f"x.shift({ref})", [1, -1], {"causal": "1", "forward": "-1"}
    code = _u_body(rng, _u_note(rng, nm), col, name, expr)
    sibs, note = rng.sample([n for n in names if n != nm], siblings), rng.choice(_NAME_NOTES)
    rest = {n_: rng.choice(("2", "3", "5")) for n_ in _BIND_ATTRS if n_ != a}
    sib_value = {n_: rng.choice(("1", "0") if a == "center" else ("0", "2")) for n_ in sibs}      # (a number never the read value of either twin, 1 or -1: the twins then differ by their one line)
    position = rng.randrange(siblings + 1)

    def one(n_, value):
        attrs = {**rest, a: value}
        if form == "dataclass":
            fields = "\n".join(f"    {k_}: {'bool' if k_ == 'center' else 'int'} = {_bind_value(k_, attrs[k_])}" for k_ in sorted(attrs))
            cls = n_.capitalize() + "Config"
            return f"@dataclass\nclass {cls}:\n{fields}\n\n\n{n_} = {cls}()"
        if form == "classattr":
            return f"class {n_}:\n" + "\n".join(f"    {k_.upper()} = {_bind_value(k_, attrs[k_])}" for k_ in sorted(attrs))
        return f"{n_} = {{" + ", ".join(f"'{k_}': {_bind_value(k_, attrs[k_])}" for k_ in sorted(attrs)) + "}"

    def define(defined: bool, variant: str = "causal"):
        entries = [(n_, one(n_, sib_value[n_])) for n_ in sibs]
        if defined:
            entries.insert(position, (nm, one(nm, values[variant])))
        if not entries:
            return "", None
        head = "from dataclasses import dataclass\n\n\n" if form == "dataclass" else ""
        v = _bind_value(a, values[variant])
        line = {"dataclass": f"{a}: {'bool' if a == 'center' else 'int'} = {v}", "classattr": f"{key} = {v}", "dictentry": one(nm, values[variant])}[form]
        return note.format(n=entries[0][0]) + "\n" + head + "\n\n\n".join(t for _n, t in entries), (line if defined else None)
    return Reader(code, (nm, a), [{"binds": [{"name": nm, "as": "dict" if form == "dictentry" else "ns", "attrs": {key: c}}]} for c in comp],
                  f"what {ref} holds is not given", define, tuple(sibs))


_u_binding = _unclear_reader(_reader_binding, _reader_binding)
_vis_dataclass = _visible_pair(lambda rng, k: _reader_binding(rng, k, ("dataclass",)))
_vis_classattr = _visible_pair(lambda rng, k: _reader_binding(rng, k, ("classattr",)))
_vis_dictentry = _visible_pair(lambda rng, k: _reader_binding(rng, k, ("dictentry",)))
for _m, _b in ((_vis_dataclass, _reader_binding), (_vis_classattr, _reader_binding), (_vis_dictentry, _reader_binding)):
    _m.base = _b


# --- dev families of run 4: a central difference, a share of the whole sample, buckets from the whole sample ------------------------------------------------------------------

_GC_PAIRS = [("pd.Series(np.gradient(x.to_numpy()), index=x.index)", "pd.Series(np.diff(x.to_numpy(), prepend=np.nan), index=x.index)"),
             ("pd.Series(np.gradient(x.to_numpy(), edge_order=2), index=x.index)", "pd.Series(np.diff(x.to_numpy(), prepend=np.nan), index=x.index)"),
             ("pd.Series(np.gradient(x.rolling({W}).mean().to_numpy()), index=x.index)", "x.rolling({W}).mean().diff()"),
             ("pd.Series(np.gradient(np.gradient(x.to_numpy())), index=x.index)", "pd.Series(np.diff(np.diff(x.to_numpy(), prepend=np.nan), prepend=np.nan), index=x.index)")]
_CSH_PAIRS = [("x / x.sum()", "x / x.expanding().sum()"), ("x / x.abs().sum()", "x / x.abs().expanding().sum()"), ("x.cumsum() / x.sum()", "x.cumsum() / x.expanding().sum().shift(1)"),
              ("x.rolling({W}).sum() / x.sum()", "x.rolling({W}).sum() / x.expanding().sum()")]
_QB_PAIRS = [("pd.qcut(x, {Q}, labels=False, duplicates='drop')", "x.rolling({W}).rank(pct=True).mul({Q}).apply(np.floor)"),
             ("pd.cut(x, {Q}, labels=False)", "((x - x.expanding().min()) / (x.expanding().max() - x.expanding().min() + 1e-12) * {Q}).apply(np.floor)"),
             ("pd.qcut(x.rank(method='first'), {Q}, labels=False)", "x.expanding().rank(pct=True).mul({Q}).apply(np.floor)")]


# --- held-out families of run 4 (never in train or dev; their mechanisms are named nowhere else) ----------------------------------------------------------------------------

def _zpf(rng, k=None) -> Draw:
    shape = rng.choice(("ba", "kernel", "sos"))
    col = rng.choice(("close", "volume", "ret"))
    cut = rng.choice(("0.1", "0.2", "0.3"))
    if shape == "ba":
        imp, setup, lk, cl = "from scipy.signal import butter, filtfilt, lfilter", f"b, a = butter({rng.choice(('2', '3'))}, {cut})", "filtfilt(b, a, x)", "lfilter(b, a, x)"
    elif shape == "kernel":
        w = rng.choice(("3", "5", "8"))
        imp, setup, lk, cl = "from scipy.signal import butter, filtfilt, lfilter", f"k = np.ones({w}) / {w}", "filtfilt(k, [1.0], x)", "lfilter(k, [1.0], x)"
    else:
        imp, setup, lk, cl = "from scipy.signal import butter, sosfilt, sosfiltfilt", f"sos = butter(2, {cut}, output='sos')", "sosfiltfilt(sos, x)", "sosfilt(sos, x)"
    body = (f"{imp}\n\n\n{_note(rng)}\ndef feature(df):\n    x = df['{col}'].fillna(0.0).to_numpy()\n    {setup}\n@D@\n    @P@\n    return pd.Series(y, index=df.index).to_frame('y')")
    return _two(_indent_decoy(body), "y = " + lk, "y = " + cl, {}, rng, _F_DECOYS, 0.3)


def _rw(rng, k=None) -> Draw:
    col = rng.choice(("close", "volume", "ret"))
    d = rng.choice(("1", "2", "3"))
    w = rng.choice(("3", "5"))
    pairs = [(f"pd.Series(np.roll(x.to_numpy(), -{d}), index=x.index).mask(x.index >= len(x) - {d})", f"pd.Series(np.roll(x.to_numpy(), {d}), index=x.index).mask(x.index < {d})"),
             (f"pd.Series(np.roll(x.to_numpy(), -{d}, axis=0), index=x.index).mask(x.index >= len(x) - {d})", f"pd.Series(np.roll(x.to_numpy(), {d}, axis=0), index=x.index).mask(x.index < {d})"),
             (f"pd.Series(np.roll(x.to_numpy(), -{d}), index=x.index).mask(x.index >= len(x) - {d}).rolling({w}, min_periods=1).mean()",
              f"pd.Series(np.roll(x.to_numpy(), {d}), index=x.index).mask(x.index < {d}).rolling({w}, min_periods=1).mean()")]
    lk, cl = rng.choice(pairs)
    body = f"{_note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    @P@\n    return out.to_frame('out')"
    return _two(_indent_decoy(body), "out = " + lk, "out = " + cl, {}, rng, _F_DECOYS, 0.3)


_AL_PAIRS = [("x / x.tail(1).iloc[0]", "x / x.head(1).iloc[0]"), ("x - x.iloc[-1]", "x - x.iloc[0]"), ("x / x.to_numpy()[-1]", "x / x.to_numpy()[0]"), ("x / x.tail(1).item()", "x / x.head(1).item()"),
             ("x.sub(x.iloc[-1])", "x.sub(x.iloc[0])"), ("x.div(x.tail(1).values[0])", "x.div(x.head(1).values[0])"), ("(x - x.iloc[-1]) / x.iloc[-1]", "(x - x.iloc[0]) / x.iloc[0]"),
             ("x.rolling({W}).mean() / x.iloc[-1]", "x.rolling({W}).mean() / x.iloc[0]")]


_HZ_NAMES = ("HORIZON", "PERIODS", "AHEAD")
_WIN_NAMES = ("SPAN", "REACH", "BAND")
_NAMED_P = 0.7                                       # the share of the decidable composition items that read a defined constant of the names the UNCLEAR horizon and window items leave undefined


def _wts(rng, k=None) -> Draw:
    col = rng.choice(("close", "volume", "ret"))
    w = rng.choice((3, 5, 7))
    half = (w - 1) // 2
    stat = rng.choice(("mean", "std", "median", "max", "sum"))
    el, ec = rng.randrange(0, half), rng.randrange(half, half + 2)
    mp = rng.choice(("", ", min_periods=1"))
    named = rng.random() < _NAMED_P
    arg = rng.choice(_WIN_NAMES) if named else str(w)
    head = f"{arg} = {w}\n\n\n" if named else ""
    base = f"x.rolling({arg}, center=True{mp}).{stat}()"
    body = f"{head}{_note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    @P@\n    return out.to_frame('out')"
    return _two(_indent_decoy(body), "out = " + base + _sh(el), "out = " + base + _sh(ec), {}, rng, _F_DECOYS, 0.3)


_TR_WIN_NAMES = ("WINDOW", "LOOKBACK", "N_BARS_BACK")
_TR_SHIFT_NAMES = ("LAG_BARS", "STEP_BARS", "SKIP_BARS")


def _feat_named(pairs, cols=("close", "volume", "ret"), widths=("3", "5", "8", "13"), shifts=("1", "2", "3"), hz=_HZ_NAMES, win=_WIN_NAMES):
    """Like `_feat` with the shift or the window of an item, in `_NAMED_P` of them, a constant the module defines in view (`HORIZON = 2`, `SPAN = 5`; the train families name theirs `LAG_BARS`, `WINDOW`: other names)."""
    def make(rng, _unused=None) -> Draw:
        col = rng.choice(cols)
        leak_e, clean_e = rng.choice(pairs)
        w, k = rng.choice(widths), rng.choice(shifts)
        head = ""
        if "{D}" in leak_e and rng.random() < _NAMED_P:
            nm = rng.choice(hz)
            head, k = head + f"{nm} = {k}\n\n\n", nm
        elif "{W}" in leak_e and rng.random() < _NAMED_P:
            nm = rng.choice(win)
            head, w = head + f"{nm} = {w}\n\n\n", nm
        leak_e, clean_e = (e.replace("{W}", w).replace("{D}", k) for e in (leak_e, clean_e))
        body = f"{head}{_note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    @P@\n    return out.to_frame('out')"
        return _two(_indent_decoy(body), "out = " + leak_e, "out = " + clean_e, {}, rng, _F_DECOYS, 0.3)
    return make


def _lhn(rng, k=None) -> Draw:
    col = rng.choice(("close", "volume", "ret"))
    d, j, c = rng.randint(1, 4), rng.randint(1, 2), rng.randint(0, 2)
    impl = rng.choice(("return s.shift(k)", "return s.shift(periods=k)", "return s.shift(k).copy()"))
    form = rng.choice(("nest", "nest_r", "roll", "triple"))
    if form == "nest":
        lk, cl = f"lag(lag(x, -{d}), {d - j})", f"lag(lag(x, -{d}), {d + c})"
    elif form == "nest_r":                                    # the shifts' sum is not negative either way: the order tells
        lk, cl = f"lag(lag(x, {d + c}), -{d})", f"lag(lag(x, -{d}), {d + c})"
    elif form == "roll":
        w = rng.choice(("3", "5"))
        lk, cl = f"lag(lag(x, -{d}).rolling({w}).mean(), {d - j})", f"lag(lag(x, -{d}).rolling({w}).mean(), {d + c})"
    else:
        lk, cl = f"lag(lag(lag(x, 1), -{d + 1}), {d - j})", f"lag(lag(lag(x, 1), -{d + 1}), {d + 1 + c})"
    head = ""
    if form != "triple" and rng.random() < _NAMED_P:
        nm = rng.choice(_HZ_NAMES)
        lk, cl = (re.sub(rf"-{d}(?!\d)", f"-{nm}", e) for e in (lk, cl))
        head = f"{nm} = {d}\n\n\n"
    body = (f"{head}{_note(rng)}\ndef lag(s, k):\n    {impl}\n\n\ndef feature(df):\n    x = df['{col}']\n@D@\n    @P@\n    return out.to_frame('out')")
    return _two(_indent_decoy(body), "out = " + lk, "out = " + cl, {}, rng, _F_DECOYS, 0.3)


_MA_PAIRS = [("x.where(x.shift(-{D}) > 0).expanding().mean()", "x.where(x.shift({D}) > 0).expanding().mean()"),
             ("x.where(x.shift(-{D}) > x).rolling({W}, min_periods=1).mean()", "x.where(x.shift({D}) > x).rolling({W}, min_periods=1).mean()"),
             ("x.mask(x.diff(-{D}) < 0).ffill()", "x.mask(x.diff({D}) < 0).ffill()"), ("x.where(x.shift(-{D}).notna()).cumsum()", "x.where(x.shift({D}).notna()).cumsum()"),
             ("x.where(x.pct_change(-{D}).abs() < 0.05).expanding().max()", "x.where(x.pct_change({D}).abs() < 0.05).expanding().max()"),
             ("x.mask(x.rolling({W}, center=True).mean() > x).expanding().sum()", "x.mask(x.rolling({W}).mean() > x).expanding().sum()")]


def _vda(rng, k=None) -> Draw:
    col = rng.choice(("close", "volume", "ret"))
    name = rng.choice(("shift", "lag", "periods", "offset", "center"))
    w = rng.choice(("3", "5", "8"))
    if name == "center":
        lk, cl, expr = "True", "False", f"x.rolling({w}, center=center).mean()"
    else:
        lk, cl = "-1", "1"
        expr = rng.choice((f"x.shift({name})", f"x.shift({name}).rolling({w}).mean()", f"x.diff({name})", f"x.shift({name}).fillna(0.0)"))
    body = f"{_note(rng)}\n@P@:\n    x = df['{col}']\n@D@\n    out = {expr}\n    return out.to_frame('out')"
    return _two(_indent_decoy(body), f"def feature(df, {name}={lk})", f"def feature(df, {name}={cl})", {}, rng, _F_DECOYS, 0.3)


_PARTIAL_NAMES = ("step", "moved", "adjust", "apply_it")


_PARTIAL_CONSTS = ("SKIP", "DELAY", "N_BARS", "HOLD")


def _partial_text(rng, shape: str, w: str, style: str, fn: str, arg_text: str) -> tuple:
    """(import line, helper definition, the line that makes the partial) of the partial items; `arg_text` is what is bound (a literal or a constant's name)."""
    helper = "def _moved(s, k):\n    return s.shift(k)" if shape == "shift" else f"def _moved(s, k):\n    return s.rolling({w}, center=k).mean()"
    if style == "pos":
        helper = helper.replace("(s, k)", "(k, s)")
    imp = "import functools" if style == "module" else "from functools import partial"
    call = {"kw": f"partial(_moved, k={arg_text})", "pos": f"partial(_moved, {arg_text})", "module": f"functools.partial(_moved, k={arg_text})"}[style]
    return imp, helper, f"{fn} = {call}"


def _vpa(rng, k=None) -> Draw:
    col = rng.choice(("close", "volume", "ret"))
    fn = rng.choice(_PARTIAL_NAMES)
    w = rng.choice(("3", "5", "8"))
    style, shape, via = rng.choice(("kw", "pos", "module")), rng.choice(("shift", "center")), rng.choice(("literal", "const"))
    lk, cl = ("-1", "1") if shape == "shift" else ("True", "False")
    const = rng.choice(_PARTIAL_CONSTS)
    sib = rng.choice([n for n in _PARTIAL_CONSTS if n != const]) if rng.random() < 0.5 else ""
    sib_line = f"{sib} = 0 + {rng.choice(('2', '3', '5'))}\n\n\n" if sib else ""
    imp, helper, line = _partial_text(rng, shape, w, style, fn, "@Q@" if via == "literal" else const)
    if via == "literal":
        body = f"{imp}\n\n\n{sib_line}{helper}\n\n\n@P@\n\n\n{_note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    out = {fn}(x)\n    return out.to_frame('out')"
        return _two(_indent_decoy(body), line.replace("@Q@", lk), line.replace("@Q@", cl), {}, rng, _F_DECOYS, 0.3)
    body = f"{imp}\n\n\n{sib_line}@P@\n\n\n{helper}\n\n\n{line}\n\n\n{_note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    out = {fn}(x)\n    return out.to_frame('out')"
    spell = {"-1": "0 - 1", "1": "0 + 1", "True": "bool(1)", "False": "bool(0)"}            # (a constant written as a sum or a call: no line of a train setting is spelled like it)
    return _two(_indent_decoy(body), f"{const} = {spell[lk]}", f"{const} = {spell[cl]}", {}, rng, _F_DECOYS, 0.3)


# --- held-out UNCLEAR kinds of run 4: an argument the caller supplies, a partial's missing value, a horizon and a window that the snippet does not give ---------------------------------

def _u_default_arg(rng, k=0) -> UDraw:
    col = rng.choice(("close", "volume", "ret"))
    name = ("shift", "lag", "periods", "offset", "center")[k % 5]
    w = rng.choice(("3", "5", "8"))
    if name == "center":
        expr, comp = f"x.rolling({w}, center=center).mean()", [False, True]
    else:
        expr, comp = rng.choice((f"x.shift({name})", f"x.shift({name}).rolling({w}).mean()", f"x.diff({name})", f"x.shift({name}).fillna(0.0)")), [1, -1]
    code = _fill(_indent_decoy(f"{_note(rng)}\ndef feature(df, {name}):\n    x = df['{col}']\n@D@\n    out = {expr}\n    return out.to_frame('out')"), "", rng.choice(_F_DECOYS) if rng.random() < 0.3 else "")
    return UDraw(code, [{"args": [c]} for c in comp], f"the value of {name} the caller passes is not given")


def _u_partial(rng, k=0) -> UDraw:
    col = rng.choice(("close", "volume", "ret"))
    fn = _PARTIAL_NAMES[k % len(_PARTIAL_NAMES)]
    const = _PARTIAL_CONSTS[(k // len(_PARTIAL_NAMES)) % len(_PARTIAL_CONSTS)]
    style, shape = ("kw", "pos", "module")[(k // (len(_PARTIAL_NAMES) * len(_PARTIAL_CONSTS))) % 3], rng.choice(("shift", "center"))
    w = rng.choice(("3", "5", "8"))
    comp = [1, -1] if shape == "shift" else [False, True]
    imp, helper, line = _partial_text(rng, shape, w, style, fn, const)
    sib = rng.choice([n for n in _PARTIAL_CONSTS if n != const]) if rng.random() < 0.5 else ""
    sib_line = f"{sib} = 0 + {rng.choice(('2', '3', '5'))}\n\n\n" if sib else ""
    code = _fill(_indent_decoy(f"{imp}\n\n\n{sib_line}{helper}\n\n\n{line}\n\n\n{_note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    out = {fn}(x)\n    return out.to_frame('out')"),
                 "", rng.choice(_F_DECOYS) if rng.random() < 0.3 else "")
    return UDraw(code, [{"consts": {const: c}} for c in comp], f"what {const} holds is not given", (const,), avoid=(sib,) if sib else ())


def _u_horizon(rng, k=0) -> UDraw:
    col = rng.choice(("close", "volume", "ret"))
    nm = _HZ_NAMES[k % len(_HZ_NAMES)]
    shape = (k // len(_HZ_NAMES)) % 3
    if shape == 0:
        expr, comp = f"x.shift(-{nm})", [0, rng.randint(1, 5)]
    elif shape == 1:
        expr, comp = f"x.diff({nm})", [rng.randint(1, 5), -rng.randint(1, 5)]
    else:
        expr, comp = f"x.pct_change({nm})", [rng.randint(1, 5), -rng.randint(1, 5)]
    if shape and comp[1] != -comp[0]:
        comp[1] = -comp[0]
    sib = rng.choice([n for n in ("BARS_PER_DAY", "N_ASSETS", "WARMUP") if n != nm])
    code = _fill(_indent_decoy(f"{sib} = {rng.choice(('2', '3', '5'))}\n\n\n{_note(rng)}\ndef feature(df):\n    x = df['{col}']\n@D@\n    out = {expr}\n    return out.to_frame('out')"), "", rng.choice(_F_DECOYS) if rng.random() < 0.3 else "")
    return UDraw(code, [{"consts": {nm: c}} for c in comp], f"what {nm} holds is not given", (nm,))


def _u_window(rng, k=0) -> UDraw:
    col = rng.choice(("close", "volume", "ret"))
    nm = _WIN_NAMES[k % len(_WIN_NAMES)]
    back, ahead = rng.randint(2, 6), rng.randint(1, 3)
    stat = rng.choice(("mean", "max", "sum", "median"))
    sib = rng.choice([n for n in ("BARS_PER_DAY", "N_ASSETS", "WARMUP") if n != nm])
    code = _fill(_indent_decoy(f"{sib} = {rng.choice(('2', '3', '5'))}\n\n\n{_note(rng)}\ndef feature(df):\n    x = df['{col}']\n    back, ahead = {nm}\n@D@\n    out = x.rolling(back + 1).{stat}().shift(-ahead)\n    return out.to_frame('out')"),
                 "", rng.choice(_F_DECOYS) if rng.random() < 0.3 else "")
    return UDraw(code, [{"consts": {nm: [back, 0]}}, {"consts": {nm: [back, ahead]}}], f"what {nm} holds is not given", (nm,))


for _f in (_u_default_arg, _u_partial, _u_horizon, _u_window):
    _f.indexed = True


TEMPLATES: dict[str, list[Template]] = {
    "shift_align": [Template("shift_align/series", "shift_align", "strat", _sa_series),
                    Template("shift_align/inline", "shift_align", "strat", _sa_inline),
                    Template("shift_align/numpy", "shift_align", "strat", _sa_numpy)],
    "full_sample_scale": [Template("full_sample_scale/zscore", "full_sample_scale", "feature", _sc(_SC1)),
                          Template("full_sample_scale/minmax", "full_sample_scale", "feature", _sc(_SC2)),
                          Template("full_sample_scale/median", "full_sample_scale", "feature", _sc(_SC3, cols=("close",))),
                          Template("full_sample_scale/clip", "full_sample_scale", "feature", _sc(_SC4, cols=("close",)))],
    "bfill": [Template("bfill/roll", "bfill", "feature", _bf_roll), Template("bfill/assign", "bfill", "feature", _bf_assign),
              Template("bfill/loop", "bfill", "feature", _bf_loop)],
    "event_knowledge": [Template("event_knowledge/merge", "event_knowledge", "events", _ev_merge),
                        Template("event_knowledge/search", "event_knowledge", "events", _ev_search),
                        Template("event_knowledge/loop", "event_knowledge", "events", _ev_loop),
                        *[Template("event_knowledge/ts_defined", "event_knowledge", "events", _ev_ts_defined)] * 5,           # (the two kinds of UNCLEAR item that are written like these two are as many as a third of them: see FAMILY_WEIGHTS)
                        *[Template("event_knowledge/lagged", "event_knowledge", "events", _ev_lagged)] * 8],
    "fill_close_open": [Template("fill_close_open/series", "fill_close_open", "fill", _fc_series),
                        Template("fill_close_open/where", "fill_close_open", "fill", _fc_where),
                        Template("fill_close_open/numpy", "fill_close_open", "fill", _fc_np)],
    "overlap_no_purge": [Template("overlap_no_purge/block", "overlap_no_purge", "split", _ov_block),
                         Template("overlap_no_purge/fold", "overlap_no_purge", "split", _ov_fold),
                         Template("overlap_no_purge/cutoff", "overlap_no_purge", "split", _ov_cutoff)],
    "survivorship": [Template("survivorship/dropna", "survivorship", "universe", _sv_dropna),
                     Template("survivorship/alive", "survivorship", "universe", _sv_alive),
                     Template("survivorship/comprehension", "survivorship", "universe", _sv_comp)],
    "centered_window": [Template("centered_window/stat", "centered_window", "feature", _feat_named(_CW_STAT, cols=_F_COLS, hz=_TR_SHIFT_NAMES, win=_TR_WIN_NAMES)),
                        Template("centered_window/apply", "centered_window", "feature", _feat_named(_CW_APPLY, cols=_F_COLS, widths=("3", "5", "7"), hz=_TR_SHIFT_NAMES, win=_TR_WIN_NAMES)),
                        Template("centered_window/frame", "centered_window", "feature", _feat_df(_CW_FRAME))],
    "reversed_pass": [Template("reversed_pass/cumulative", "reversed_pass", "feature", _feat(_RV_CUM)),
                      Template("reversed_pass/ewm", "reversed_pass", "feature", _feat(_RV_EWM)),
                      Template("reversed_pass/numpy", "reversed_pass", "feature", _feat(_RV_NP))],
    "future_shift_feature": [Template("future_shift_feature/shift", "future_shift_feature", "feature", _feat_named(_FS_SHIFT, cols=_F_COLS, hz=_TR_SHIFT_NAMES, win=_TR_WIN_NAMES)),
                             Template("future_shift_feature/ratio", "future_shift_feature", "feature", _feat_named(_FS_RATIO, cols=_F_COLS, hz=_TR_SHIFT_NAMES, win=_TR_WIN_NAMES))],
    "group_aggregate": [Template("group_aggregate/transform", "group_aggregate", "feature", _feat_named(_GA_TRANSFORM, cols=_F_COLS, widths=("10", "20", "30"), hz=_TR_SHIFT_NAMES, win=_TR_WIN_NAMES)),
                        Template("group_aggregate/relative", "group_aggregate", "feature", _feat_named(_GA_RELATIVE, cols=_F_COLS, widths=("10", "20", "30"), hz=_TR_SHIFT_NAMES, win=_TR_WIN_NAMES))],
    "index_gather": [Template("index_gather/take", "index_gather", "feature", _feat(_IG_TAKE, shifts=("1", "2", "3", "5"))),
                     Template("index_gather/iloc", "index_gather", "feature", _feat(_IG_ILOC, shifts=("1", "2", "3", "5")))],
    "visible_helper": [Template("visible_helper/read", "visible_helper", "feature", _vis_helper)],
    "visible_setting": [Template("visible_setting/read", "visible_setting", "feature", _vis_setting)],
    "visible_config": [Template("visible_config/read", "visible_config", "feature", _vis_config)],
    "visible_callable": [Template("visible_callable/read", "visible_callable", "feature", _vis_callable)],
    "shift_chain_cancel": [Template("shift_chain_cancel/chain", "shift_chain_cancel", "feature", _scc)],
    "dataflow_shift": [Template("dataflow_shift/names", "dataflow_shift", "feature", _dfs)],
    "reverse_in_function": [Template("reverse_in_function/helper", "reverse_in_function", "feature", _rif)],
    "visible_dataclass": [Template("visible_dataclass/read", "visible_dataclass", "feature", _vis_dataclass)],
    "visible_classattr": [Template("visible_classattr/read", "visible_classattr", "feature", _vis_classattr)],
    "visible_dictentry": [Template("visible_dictentry/read", "visible_dictentry", "feature", _vis_dictentry)],
    "gradient_central": [Template("gradient_central/gradient", "gradient_central", "feature", _feat(_GC_PAIRS, cols=("close", "volume")))],
    "cumulative_share": [Template("cumulative_share/share", "cumulative_share", "feature", _feat(_CSH_PAIRS, cols=("close", "volume")))],
    "qcut_bucket": [Template("qcut_bucket/bucket", "qcut_bucket", "feature", _feat_x(_QB_PAIRS, {"Q": ("3", "4", "5")}, cols=("close", "volume")))],
    "zero_phase_filter": [Template("zero_phase_filter/filter", "zero_phase_filter", "feature", _zpf)],
    "roll_wrap": [Template("roll_wrap/roll", "roll_wrap", "feature", _rw)],
    "anchor_last": [Template("anchor_last/anchor", "anchor_last", "feature", _feat(_AL_PAIRS, cols=("close", "volume")))],
    "window_then_shift": [Template("window_then_shift/centered", "window_then_shift", "feature", _wts)],
    "lagged_helper_net": [Template("lagged_helper_net/helper", "lagged_helper_net", "feature", _lhn)],
    "mask_then_agg": [Template("mask_then_agg/mask", "mask_then_agg", "feature", _feat_named(_MA_PAIRS))],
    "visible_default_arg": [Template("visible_default_arg/read", "visible_default_arg", "feature", _vda)],
    "visible_partial": [Template("visible_partial/read", "visible_partial", "feature", _vpa)],
    "full_sample_rank": [Template("full_sample_rank/pandas", "full_sample_rank", "feature", _feat(_FR_PAIRS)),
                         Template("full_sample_rank/numpy", "full_sample_rank", "feature", _feat(_FR_NP))],
    "convolution_same": [Template("convolution_same/window", "convolution_same", "feature", _feat(_CS_NP, widths=("3", "5", "7"))),
                         Template("convolution_same/derived", "convolution_same", "feature", _feat(_CS_WIN, widths=("3", "5", "7")))],
    "sort_then_cumulate": [Template("sort_then_cumulate/series", "sort_then_cumulate", "feature", _feat(_ST_PAIRS)),
                           Template("sort_then_cumulate/frame", "sort_then_cumulate", "feature", _feat_df(_ST_FRAME))],
    "slice_peek": [Template("slice_peek/loop", "slice_peek", "feature", _sp_loop), Template("slice_peek/comprehension", "slice_peek", "feature", _sp_comp)],
    "label_rolling": [Template("label_rolling/series", "label_rolling", "feature", _lr_series), Template("label_rolling/named", "label_rolling", "feature", _lr_named)],
    "tape_lag": [Template("tape_lag/mask", "tape_lag", "events", _tp_mask),
                 Template("tape_lag/window", "tape_lag", "events", _tp_window),
                 Template("tape_lag/frame", "tape_lag", "events", _tp_frame)],
}
_u_timestamp.indexed = _u_series_lag.indexed = True


UNCLEAR_TEMPLATES: dict[str, Template] = {
    "unclear_helper_smooth": Template("unclear_helper_smooth/lib", "unclear_helper_smooth", "feature", _u_helper_smooth, True),
    "unclear_helper_scale": Template("unclear_helper_scale/lib", "unclear_helper_scale", "feature", _u_helper_scale, True),
    "unclear_setting": Template("unclear_setting/constant", "unclear_setting", "feature", _u_setting, True),
    "unclear_binding": Template("unclear_binding/binding", "unclear_binding", "feature", _u_binding, True),
    "unclear_default_arg": Template("unclear_default_arg/argument", "unclear_default_arg", "feature", _u_default_arg, True),
    "unclear_partial": Template("unclear_partial/partial", "unclear_partial", "feature", _u_partial, True),
    "unclear_horizon": Template("unclear_horizon/constant", "unclear_horizon", "feature", _u_horizon, True),
    "unclear_window": Template("unclear_window/tuple", "unclear_window", "feature", _u_window, True),
    "unclear_config_object": Template("unclear_config_object/cfg", "unclear_config_object", "feature", _u_config_object, True),
    "unclear_callable_argument": Template("unclear_callable_argument/function", "unclear_callable_argument", "feature", _u_callable_argument, True),
    "unclear_timestamp": Template("unclear_timestamp/ts", "unclear_timestamp", "events", _u_timestamp, True),
    "unclear_series_lag": Template("unclear_series_lag/macro", "unclear_series_lag", "events", _u_series_lag, True),
    "unclear_label_horizon": Template("unclear_label_horizon/split", "unclear_label_horizon", "split", _u_label_horizon, True),
    "unclear_fill_rule": Template("unclear_fill_rule/broker", "unclear_fill_rule", "fill", _u_fill_rule, True),
}


def check_split_families() -> None:
    """No leak family or UNCLEAR kind is in two splits (train, dev, held-out and the frozen run-2 set), every one has its templates, and the frozen run-2 names are the ones run 2 had: a ValueError that says which names share."""
    groups = {s: set(split_families(s)[0]) | set(split_families(s)[1]) for s in SPLITS + FROZEN_SPLITS}
    names = list(groups)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if groups[a] & groups[b]:
                raise ValueError(f"{a} and {b} share families or UNCLEAR kinds: {sorted(groups[a] & groups[b])}")
    for s in names:
        fams, unclears = split_families(s)
        missing = [f for f in fams if f not in TEMPLATES] + [u for u in unclears if u not in UNCLEAR_TEMPLATES]
        if missing:
            raise ValueError(f"{s} names families without templates: {missing}")


def template_ids(split: str) -> set[str]:
    fams, unclear = split_families(split)
    return ({t.id for f in fams for t in TEMPLATES[f]} | {UNCLEAR_TEMPLATES[u].id for u in unclear})


def _meta_for_truth(draw: Draw, which: str) -> dict:
    """The detector meta of the leaky or clean twin (the ts_defined template binds ts differently per twin)."""
    m = dict(draw.meta)
    if "ts_means" in m and which == "clean":
        m["ts_means"] = m.pop("ts_means_clean")
    m.pop("ts_means_clean", None)
    return m


# ------------------------------------------------------------------------------------------------------ the builder


_HEADERS = ("import numpy as np\nimport pandas as pd\n\n\n", "import pandas as pd\nimport numpy as np\n\n\n",
            "import numpy as np\nimport pandas as pd\nimport math\n\n\n", "import pandas as pd\nimport numpy as np\nfrom typing import Optional\n\n\n")
_DOCS = ("", '"""Look-ahead audit target."""', '"""Builds the decision-time input for the backtest."""',
         '"""Returns one value per bar."""', '"""Helper used by the research notebook."""')


def style_variants() -> int:
    return len(_HEADERS) * len(_DOCS)


def _style(code: str, s: int) -> str:
    """The same neutral surface change (import block, a docstring) applied to a snippet: used on both twins of a pair, so
    it never separates them. The pivot line is untouched."""
    body = code[len(HEADER):] if code.startswith(HEADER) else code
    head = _HEADERS[s % len(_HEADERS)]
    doc = _DOCS[(s // len(_HEADERS)) % len(_DOCS)]
    if doc:
        lines = body.splitlines()
        for i, line in enumerate(lines):
            if line.startswith("def ") and line.rstrip().endswith(":"):
                lines.insert(i + 1, "    " + doc)
                break
        body = "\n".join(lines) + "\n"
    return head + body


def question_text(code: str) -> str:
    return f"```python\n{code.rstrip()}\n```\n{QUESTION}"


def build_prompt(item: dict) -> str:
    """What the model reads: the code, the question and the answer guide."""
    return f"{item['question']}\n\n{PROMPT_GUIDE}"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _norm(code: str) -> str:
    return re.sub(r"\s+", " ", code).strip()


@functools.lru_cache(maxsize=None)
def _cnorm(code: str) -> str:
    """The code with its comments dropped and its whitespace collapsed: two snippets that differ only in a comment (a note line, a trailing remark) are the same code. A snippet that does not tokenise is compared whitespace-normalised, comments in."""
    try:
        drop = {(t.start[0], t.start[1]) for t in tokenize.generate_tokens(io.StringIO(code).readline) if t.type == tokenize.COMMENT}
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return _norm(code)
    lines = []
    for n, line in enumerate(code.splitlines(), 1):
        cut = next((c for (r, c) in sorted(drop) if r == n), None)
        lines.append(line if cut is None else line[:cut])
    return _norm("\n".join(lines))


_PIVOT_KEEP = {"True", "False", "None", "np", "pd", "lambda", "for", "in", "if", "else", "not", "and", "or", "return", "S"}


def _mask_pivot(line: str) -> str:
    """A pivot line with what does not make it a different expression masked: a trailing comment is dropped, a string is `S`, a number `#`, the name assigned to and every variable name (a name that is neither an attribute, a called function, a
    keyword argument, a constant nor `np`/`pd`) `V`, and a number inside brackets is `V` too, so a literal and a parameter in one argument position are the same. `x.rolling(5, min_periods=1).sum()` and `y.rolling(w).sum()  # running` are `V.rolling(V, min_periods=V).sum()` and
    `V.rolling(V).sum()`; the two spellings of one expression with other letters or other numbers are one."""
    line = re.sub(r"\s+#.*$", "", line)
    line = re.sub(r"\bwindow=", "", line)                  # (`rolling(window=5)` is `rolling(5)`)
    line = re.sub(r"(['\"]).*?\1", "S", line)
    line = re.sub(r"\d+(?:\.\d+)?", "#", line)
    line = re.sub(r"^\s*[A-Za-z_]\w*(\s*=)(?!=)", r"V\1", line)
    line = re.sub(r"(?<![\w.])[A-Za-z_]\w*\b(?!\s*(?:\(|=(?!=)))", lambda m: m.group(0) if m.group(0) in _PIVOT_KEEP else "V", line)
    depth, out = 0, []
    for ch in line:                                        # (inside a call's parentheses a number is a variable: `rolling(8)` and `rolling(w)` are one; on its own, as in `LAG = 1`, it stays `#`)
        depth += (ch in "([{") - (ch in ")]}")
        out.append("V" if ch == "#" and depth > 0 else ch)
    return "".join(out)


def pivot_expression(line: str) -> str:
    """The expression a pivot line draws: the line masked by `_mask_pivot` with the `return ` or `<name> = ` in front of it taken off (a leading `==` is a comparison and stays), so that `return v.rolling(3).min()` and `out = x.rolling(5).min()` are one expression (and a held-out set may not draw one a train set has). Whitespace at either end is dropped first."""
    return re.sub(r"^(?:return\s+|V\s*=(?!=)\s*)", "", _mask_pivot(line.strip()))


def pivot_lines(items: list[dict]) -> set:
    """The lines a pair's two twins do not share (the leaky pivot line and the clean one, whitespace-normalised): the expressions a split draws. Items without a twin in the list (the UNCLEAR ones) have none."""
    pairs: dict = {}
    for it in items:
        if it.get("pair") is not None:
            pairs.setdefault(it["pair"], []).append(it)
    out = set()
    for twins in pairs.values():
        if len(twins) == 2:
            a, b = ({_norm(l) for l in t["code"].splitlines() if l.strip() and not l.strip().startswith("#")} for t in twins)
            out |= a ^ b
    return out


@dataclass
class SplitBuild:
    items: list[dict]
    dropped: Counter = field(default_factory=Counter)        # reason -> pairs/items dropped
    dropped_by_template: Counter = field(default_factory=Counter)
    duplicates_skipped: int = 0
    stats: dict = field(default_factory=dict)                 # template/truth -> [min, max] of the detector statistic


def _note_stat(stats: dict, tid: str, truth: str, v: float) -> None:
    lo, hi = stats.get(f"{tid}|{truth}", [v, v])
    stats[f"{tid}|{truth}"] = [min(lo, v), max(hi, v)]


# Run 1's held-out set was seen (its rows were read to diagnose the run), so no split drawn with the exclusion (run 2's and every later run's) holds an item whose code is in it: `c2_run1_heldout_content.txt` holds the SHA-256 of the
# whitespace-normalised code of each of its 750 items (one per line, sorted); the file's own SHA-256 is pinned here. With `data.exclude_run1_heldout` true, `build_split` skips
# a pair (or an UNCLEAR item) when the code of either twin is in it, in every split.
RUN1_HELDOUT_CONTENT_FILE = HERE / "c2_run1_heldout_content.txt"
RUN1_HELDOUT_CONTENT_SHA256 = "d2647098d10bb1c0d63fbbd18dfa7162478592ed7db97ff5cc89949765b4bcfa"
RUN1_HELDOUT_ITEMS = 750


def run1_heldout_content() -> frozenset:
    """The content hashes of run 1's held-out items; a ValueError when the file is not the pinned one or is not 750 distinct 64-digit lowercase hex lines."""
    text = RUN1_HELDOUT_CONTENT_FILE.read_text(encoding="utf-8")
    if _sha(text) != RUN1_HELDOUT_CONTENT_SHA256:
        raise ValueError(f"{RUN1_HELDOUT_CONTENT_FILE.name} is not the pinned run-1 content list")
    lines = text.splitlines()
    if len(lines) != RUN1_HELDOUT_ITEMS or len(set(lines)) != RUN1_HELDOUT_ITEMS or not all(re.fullmatch(r"[0-9a-f]{64}", h) for h in lines):
        raise ValueError(f"{RUN1_HELDOUT_CONTENT_FILE.name} must hold {RUN1_HELDOUT_ITEMS} distinct sha-256 lines")
    return frozenset(lines)


_LEGACY_LAST = re.compile(r"\.iloc\[len\((\w+)\) - 1\]")


def _legacy_spelling(draw: Draw) -> Draw:
    """Run 2's spelling of the last row, `.iloc[-1]`: the templates write `.iloc[len(x) - 1]` now (a held-out family reads `.iloc[-1]`, and no train or dev code may hold its mechanism), and the frozen run-2 set is kept byte for byte, so its items are put back."""
    for f in ("leaky", "clean", "leaky_line", "clean_line"):
        setattr(draw, f, _LEGACY_LAST.sub(".iloc[-1]", getattr(draw, f)))
    return draw


def build_split(split: str, cfg: dict | None = None, seed: int | None = None, seen: set | None = None,
                truth_fn: Callable = executed_truth) -> SplitBuild:
    """The items of one split. `seen` (a set of normalised code texts) is shared across splits so no code is in two of
    them; `truth_fn` is the executed-truth function (tests swap it to prove disagreements are dropped)."""
    cfg = cfg or load_config()
    d = cfg["data"]
    frozen = split == "frozen_run2"
    label = "heldout" if frozen else split                                    # (the frozen set is run 2's held-out file as it was: its own seed, its draws and ids named as they were)
    id_label = "heldout3" if split == "heldout" else label                   # (the new held-out set's ids carry their own prefix: no id of the frozen run-2 set is one of them)
    norm = _norm if frozen else _cnorm                                        # (the frozen set is drawn as run 2 drew it: whitespace-normalised duplicates only)
    seed = (d["frozen_run2_seed"] if split == "frozen_run2" else d["seed"]) if seed is None else seed
    seen = set() if seen is None else seen
    barred = run1_heldout_content() if d.get("exclude_run1_heldout") else frozenset()
    fams, unclears = split_families(split)
    tcfg = {**cfg, "data": {**d, "seed": seed}} if split == "frozen_run2" else cfg           # (the detectors' frames are drawn from the data seed: the frozen set runs under run 2's, so its statistics are run 2's)
    out = SplitBuild(items=[])
    pair_no = 0
    raw: list[dict] = []
    per_fam = _quota(d["pairs"][split], len(fams), tuple(FAMILY_WEIGHTS.get(f, 1) for f in fams) if not frozen else None)
    for fam, quota in zip(fams, per_fam):
        rng = random.Random(f"c2/{label}/{seed}/{fam}")
        made, tries, templates = 0, 0, TEMPLATES[fam]
        while made < quota:
            tries += 1
            if tries > 60 * quota:
                raise RuntimeError(f"{split}/{fam}: could not draw {quota} distinct executed pairs")
            tpl = templates[tries % len(templates)]
            draw = tpl.make(rng, tries) if getattr(tpl.make, "indexed", False) else tpl.make(rng)
            if frozen:
                draw = _legacy_spelling(draw)
            sty = rng.randrange(style_variants())
            draw.leaky, draw.clean = _style(draw.leaky, sty), _style(draw.clean, sty)
            if not frozen:                                                         # (a note, a block of unrelated definitions, a second parameter, the item's own definition block: the same to both twins, and drawn as for an UNCLEAR item)
                spec = _decoration(rng, draw.leaky, set(draw.names))
                own_leaky, own_clean = draw.defs or ("", "")
                draw.leaky, draw.clean = _decorate(draw.leaky, spec, own_leaky), _decorate(draw.clean, spec, own_clean)
            kl, kc = norm(draw.leaky), norm(draw.clean)
            if kl in seen or kc in seen or _norm(draw.leaky) == _norm(draw.clean) or _sha(_norm(draw.leaky)) in barred or _sha(_norm(draw.clean)) in barred:
                out.duplicates_skipped += 1
                continue
            try:
                tl, sl = truth_fn(tpl.kind, draw.leaky, _meta_for_truth(draw, "leaky"), tcfg)
                tc, sc = truth_fn(tpl.kind, draw.clean, _meta_for_truth(draw, "clean"), tcfg)
            except ExecError:
                out.dropped["exec_error"] += 2
                out.dropped_by_template[tpl.id] += 2
                continue
            if tl != "LEAK" or tc != "CLEAN":
                reason = ("leaky_twin_executes_clean" if tl != "LEAK" else "clean_twin_executes_leaky")
                out.dropped[reason] += 2
                out.dropped_by_template[tpl.id] += 2
                continue
            seen.update((kl, kc))
            _note_stat(out.stats, tpl.id, "LEAK", sl)
            _note_stat(out.stats, tpl.id, "CLEAN", sc)
            common = {"split": label, "family": fam, "template": tpl.id, "pair": pair_no, "decoy": draw.decoy}
            raw.append({**common, "truth": "LEAK", "code": draw.leaky, "leaky_line": draw.leaky_line,
                        "twin_line": draw.clean_line, "stat": round(sl, 4), "detector": tpl.kind,
                        "meta": _meta_for_truth(draw, "leaky")})
            raw.append({**common, "truth": "CLEAN", "code": draw.clean, "leaky_line": None,
                        "twin_line": draw.leaky_line, "stat": round(sc, 4), "detector": tpl.kind,
                        "meta": _meta_for_truth(draw, "clean")})
            made += 1
            pair_no += 1
    per_u = _quota(d["unclear"][split], len(unclears), tuple(UNCLEAR_WEIGHTS.get(u, 1) for u in unclears) if not frozen else None)
    for uname, quota in zip(unclears, per_u):
        tpl = UNCLEAR_TEMPLATES[uname]
        rng = random.Random(f"c2/{label}/{seed}/{uname}")
        made, tries = 0, 0
        while made < quota:
            tries += 1
            if tries > 60 * quota:
                raise RuntimeError(f"{split}/{uname}: could not draw {quota} distinct executed unclear items")
            ud = tpl.make(rng, tries) if getattr(tpl.make, "indexed", False) else tpl.make(rng)
            ud.code = _style(ud.code, rng.randrange(style_variants()))
            if not frozen:
                ud.code = _decorate(ud.code, _decoration(rng, ud.code, set(ud.undefined) | set(ud.avoid), True), ud.defs or "")
            k = norm(ud.code)
            if k in seen or _sha(_norm(ud.code)) in barred:
                out.duplicates_skipped += 1
                continue
            try:
                verdict = _unclear_truth(truth_fn, tpl.kind, ud, tcfg)
            except ExecError:
                out.dropped["exec_error"] += 1
                out.dropped_by_template[tpl.id] += 1
                continue
            if verdict != "UNCLEAR":
                out.dropped["unclear_completions_agree"] += 1
                out.dropped_by_template[tpl.id] += 1
                continue
            seen.add(k)
            raw.append({"split": label, "family": uname, "template": tpl.id, "pair": None, "decoy": False,
                        "truth": "UNCLEAR", "code": ud.code, "leaky_line": None, "twin_line": None, "stat": 0.0,
                        "detector": tpl.kind, "unclear_reason": ud.reason,
                        "meta": {"completions": ud.completions, **({"undefined": list(ud.undefined)} if ud.undefined else {})}})
            made += 1
    order = list(range(len(raw)))
    random.Random(f"c2/{label}/{seed}/order").shuffle(order)
    ids = {}
    for n, i in enumerate(order):
        it = raw[i]
        it["id"] = f"c2-{id_label}-{n:05d}"
        ids[(it["pair"], it["truth"])] = it["id"]
    for it in raw:
        it["twin"] = None if it["pair"] is None else ids[(it["pair"], "CLEAN" if it["truth"] == "LEAK" else "LEAK")]
        it["question"] = question_text(it["code"])
    out.items = [raw[i] for i in order]
    return out


def split_overlap(a: list[dict], b: list[dict]) -> dict:
    """What two item lists share: template ids, leak families, code (comments dropped, whitespace-normalised) and the lines that tell a pair's twins apart (`pivot_lines`: the expressions a split draws, as `pivot_expression` writes them: masked, without the `return ` or `<name> = ` in front). All four must be empty between any two splits."""
    return {"templates": {i["template"] for i in a} & {i["template"] for i in b},
            "families": {i["family"] for i in a} & {i["family"] for i in b},
            "code": {_cnorm(i["code"]) for i in a} & {_cnorm(i["code"]) for i in b},
            "pivots": {pivot_expression(p) for p in pivot_lines(a)} & {pivot_expression(p) for p in pivot_lines(b)}}


def _unclear_truth(truth_fn, kind, ud: UDraw, cfg) -> str:
    verdicts = [truth_fn(kind, ud.code, c, cfg)[0] for c in ud.completions]
    return "UNCLEAR" if len(set(verdicts)) > 1 else verdicts[0]


def _quota(total: int, parts: int, weights: tuple | None = None) -> list[int]:
    """`total` split over `parts`: equal shares (the first `total % parts` get one more), or each part one and the rest in proportion to `weights` (each share the whole part of its proportion, what is left to the first ones). With equal weights the same
    split as the equal one; with fewer items than parts, the first parts have one each."""
    weights = weights or (1,) * parts
    if total < parts:
        return [1 if i < total else 0 for i in range(parts)]
    rest = total - parts
    shares = [1 + rest * w // sum(weights) for w in weights]
    return [n + (1 if i < total - sum(shares) else 0) for i, n in enumerate(shares)]


# ------------------------------------------------------------------------------------- template modules (sealed sets)
# A sealed set's families live in a template module OUTSIDE git, written by someone who never sees this repo's results. The module is loaded from its
# file path (never from sys.path, so `python -I` works, and with no .pyc written beside it), declares its families through three mappings, and its items
# are drawn by `build_template_split`, which runs the same steps as `build_split` (style, decoration, the same duplicate and run-1 guards, executed truth).

TEMPLATE_KINDS = ("feature", "strat", "fill", "events", "split", "universe")     # the detector kinds `run_detector` knows
AXIS_TAGS = ("compositional", "call_state", "group", "visible")                 # the axes a leak family of a sealed set is tagged with (run-5 ruling 9)
MODULE_EXPORTS = ("LEAK_FAMILIES", "UNCLEAR_FAMILIES", "AXES")
TEMPLATE_MODULE_NAME = "_c2_template_module"
_FAMILY_NAME = re.compile(r"[a-z][a-z0-9_]*")


def template_api() -> dict:
    """The names a template module finds already defined when `load_template_module` runs it (it needs no import of this file): the three classes, the
    snippet header and the three snippet helpers every family here is built with."""
    return {"Template": Template, "Draw": Draw, "UDraw": UDraw, "HEADER": HEADER, "fill": _fill, "two": _two, "line_of": _line_of}


def load_template_module(path: str | Path, source: bytes | None = None) -> types.ModuleType:
    """The template module at `path`, run from its source text (`source`, the bytes already read and hashed, else the file's): no import system, no sys.path
    entry, no bytecode file. While it runs it is listed in sys.modules under TEMPLATE_MODULE_NAME (a dataclass looks its module up by name) and taken out
    after. Any failure propagates as raised."""
    p = Path(path)
    src = p.read_bytes() if source is None else source
    mod = types.ModuleType(TEMPLATE_MODULE_NAME)
    mod.__file__ = str(p)
    mod.__dict__.update(template_api())
    prev = sys.modules.get(TEMPLATE_MODULE_NAME)
    sys.modules[TEMPLATE_MODULE_NAME] = mod
    try:
        exec(compile(src, str(p), "exec", dont_inherit=True), mod.__dict__)
    finally:
        if prev is None:
            sys.modules.pop(TEMPLATE_MODULE_NAME, None)
        else:
            sys.modules[TEMPLATE_MODULE_NAME] = prev
    return mod


def _family_errors(table, unclear: bool) -> list[str]:
    if type(table) is not dict or not table:
        return ["not_a_nonempty_dict"]
    errs = []
    for fam, tpls in table.items():
        if type(fam) is not str or not _FAMILY_NAME.fullmatch(fam):        # (exactly str: a subclass could hash or compare as another name)
            errs.append("bad_family_name")
            continue
        if not isinstance(tpls, (list, tuple)) or not tpls:
            errs.append("templates_not_a_nonempty_list")
            continue
        for t in tpls:
            if not isinstance(t, Template):
                errs.append("not_a_template")
            elif (type(t.family) is not str or type(t.id) is not str or type(t.kind) is not str or t.family != fam or t.unclear is not unclear
                  or t.kind not in TEMPLATE_KINDS or not callable(t.make) or not t.id.startswith(fam + "/") or len(t.id) == len(fam) + 1):
                errs.append("template_fields")
    return errs


def template_module_errors(mod) -> list[str]:
    """What is wrong with a template module's declared interface, as fixed codes (never a name the module defines): LEAK_FAMILIES and UNCLEAR_FAMILIES are
    non-empty dicts of family name -> non-empty list of Template (the family's own name, `unclear` False / True, a known kind, an id `<family>/<name>`),
    the two share no family, no template id is used twice (a template object may be listed more than once, as a weight), and AXES maps every leak family,
    and nothing else, to one of AXIS_TAGS. Every name, id, kind, AXES key and tag is exactly a `str` (never a subclass), and the tables are exactly dicts.
    An empty list: the interface holds."""
    missing = [n for n in MODULE_EXPORTS if not hasattr(mod, n)]
    if missing:
        return ["missing_export"] * len(missing)
    leak, unclear, axes = mod.LEAK_FAMILIES, mod.UNCLEAR_FAMILIES, mod.AXES
    errs = _family_errors(leak, False) + _family_errors(unclear, True)
    if errs:
        return errs
    if set(leak) & set(unclear):
        errs.append("family_in_both")
    ids: dict = {}
    for t in (t for tpls in list(leak.values()) + list(unclear.values()) for t in tpls):
        ids.setdefault(t.id, set()).add(id(t))
    errs += ["template_id_reused"] * sum(len(objs) > 1 for objs in ids.values())
    if (type(axes) is not dict or any(type(k) is not str or type(v) is not str for k, v in axes.items()) or set(axes) != set(leak)
            or any(v not in AXIS_TAGS for v in axes.values())):
        errs.append("axes")
    return errs


@dataclass
class TemplateBuild(SplitBuild):
    unfilled: list = field(default_factory=list)              # the families whose quota was not reached within 60 draws per item


def build_template_split(leak: dict, unclear: dict, pairs: dict, unclear_items: dict, cfg: dict, seed: int, *, split: str = "heldout",
                         rng_label: str = "sealed5", id_label: str = "heldout5", detector_cfg: dict | None = None, seen: set | None = None,
                         truth_fn: Callable = executed_truth) -> TemplateBuild:
    """The items of an explicit set of families: `leak` (family -> [Template]) with `pairs[family]` pairs each, `unclear` (family -> [Template]) with
    `unclear_items[family]` items each. Step for step the non-frozen path of `build_split`: the same per-family random stream (`c2/<rng_label>/<seed>/<family>`),
    template rotation, style, decoration, comment-blind duplicate guard over `seen`, run-1 exclusion, executed truth of both twins (a disagreement is dropped
    and counted, never relabelled), UNCLEAR only when the completions disagree, the same shuffle and ids `c2-<id_label>-NNNNN`. `detector_cfg` is the config the
    detectors run under (default `cfg`). Two differences, both only where `build_split` would raise: a template whose draw raises or is not a Draw / UDraw is
    counted under `make_error` (2 per pair, 1 per UNCLEAR item) and the loop goes on; a family that cannot reach its quota within 60 draws per item is listed
    in `unfilled` and the next family is drawn. With the families, quotas, labels and config of a split of this file, the items are that split's
    `build_split` items, byte for byte (tested)."""
    d = cfg["data"]
    tcfg = cfg if detector_cfg is None else detector_cfg
    seen = set() if seen is None else seen
    barred = run1_heldout_content() if d.get("exclude_run1_heldout") else frozenset()
    out = TemplateBuild(items=[])
    pair_no = 0
    raw: list[dict] = []
    for fam, templates in leak.items():
        quota = pairs[fam]
        rng = random.Random(f"c2/{rng_label}/{seed}/{fam}")
        made, tries = 0, 0
        while made < quota:
            tries += 1
            if tries > 60 * quota:
                out.unfilled.append(fam)
                break
            tpl = templates[tries % len(templates)]
            try:
                draw = tpl.make(rng, tries) if getattr(tpl.make, "indexed", False) else tpl.make(rng)
                if not isinstance(draw, Draw):
                    raise TypeError("a leak template must return a Draw")
                sty = rng.randrange(style_variants())
                draw.leaky, draw.clean = _style(draw.leaky, sty), _style(draw.clean, sty)
                spec = _decoration(rng, draw.leaky, set(draw.names))
                own_leaky, own_clean = draw.defs or ("", "")
                draw.leaky, draw.clean = _decorate(draw.leaky, spec, own_leaky), _decorate(draw.clean, spec, own_clean)
            except Exception:  # noqa: BLE001 - a template that cannot draw is counted, the set goes on
                out.dropped["make_error"] += 2
                out.dropped_by_template[tpl.id] += 2
                continue
            kl, kc = _cnorm(draw.leaky), _cnorm(draw.clean)
            if kl in seen or kc in seen or _norm(draw.leaky) == _norm(draw.clean) or _sha(_norm(draw.leaky)) in barred or _sha(_norm(draw.clean)) in barred:
                out.duplicates_skipped += 1
                continue
            try:
                tl, sl = truth_fn(tpl.kind, draw.leaky, _meta_for_truth(draw, "leaky"), tcfg)
                tc, sc = truth_fn(tpl.kind, draw.clean, _meta_for_truth(draw, "clean"), tcfg)
            except ExecError:
                out.dropped["exec_error"] += 2
                out.dropped_by_template[tpl.id] += 2
                continue
            if tl != "LEAK" or tc != "CLEAN":
                reason = ("leaky_twin_executes_clean" if tl != "LEAK" else "clean_twin_executes_leaky")
                out.dropped[reason] += 2
                out.dropped_by_template[tpl.id] += 2
                continue
            seen.update((kl, kc))
            _note_stat(out.stats, tpl.id, "LEAK", sl)
            _note_stat(out.stats, tpl.id, "CLEAN", sc)
            common = {"split": split, "family": fam, "template": tpl.id, "pair": pair_no, "decoy": draw.decoy}
            raw.append({**common, "truth": "LEAK", "code": draw.leaky, "leaky_line": draw.leaky_line,
                        "twin_line": draw.clean_line, "stat": round(sl, 4), "detector": tpl.kind,
                        "meta": _meta_for_truth(draw, "leaky")})
            raw.append({**common, "truth": "CLEAN", "code": draw.clean, "leaky_line": None,
                        "twin_line": draw.leaky_line, "stat": round(sc, 4), "detector": tpl.kind,
                        "meta": _meta_for_truth(draw, "clean")})
            made += 1
            pair_no += 1
    for uname, templates in unclear.items():
        quota = unclear_items[uname]
        rng = random.Random(f"c2/{rng_label}/{seed}/{uname}")
        made, tries = 0, 0
        while made < quota:
            tries += 1
            if tries > 60 * quota:
                out.unfilled.append(uname)
                break
            tpl = templates[tries % len(templates)]
            try:
                ud = tpl.make(rng, tries) if getattr(tpl.make, "indexed", False) else tpl.make(rng)
                if not isinstance(ud, UDraw):
                    raise TypeError("an UNCLEAR template must return a UDraw")
                ud.code = _style(ud.code, rng.randrange(style_variants()))
                ud.code = _decorate(ud.code, _decoration(rng, ud.code, set(ud.undefined) | set(ud.avoid), True), ud.defs or "")
            except Exception:  # noqa: BLE001
                out.dropped["make_error"] += 1
                out.dropped_by_template[tpl.id] += 1
                continue
            k = _cnorm(ud.code)
            if k in seen or _sha(_norm(ud.code)) in barred:
                out.duplicates_skipped += 1
                continue
            try:
                verdict = _unclear_truth(truth_fn, tpl.kind, ud, tcfg)
            except ExecError:
                out.dropped["exec_error"] += 1
                out.dropped_by_template[tpl.id] += 1
                continue
            if verdict != "UNCLEAR":
                out.dropped["unclear_completions_agree"] += 1
                out.dropped_by_template[tpl.id] += 1
                continue
            seen.add(k)
            raw.append({"split": split, "family": uname, "template": tpl.id, "pair": None, "decoy": False,
                        "truth": "UNCLEAR", "code": ud.code, "leaky_line": None, "twin_line": None, "stat": 0.0,
                        "detector": tpl.kind, "unclear_reason": ud.reason,
                        "meta": {"completions": ud.completions, **({"undefined": list(ud.undefined)} if ud.undefined else {})}})
            made += 1
    order = list(range(len(raw)))
    random.Random(f"c2/{rng_label}/{seed}/order").shuffle(order)
    ids = {}
    for n, i in enumerate(order):
        it = raw[i]
        it["id"] = f"c2-{id_label}-{n:05d}"
        ids[(it["pair"], it["truth"])] = it["id"]
    for it in raw:
        it["twin"] = None if it["pair"] is None else ids[(it["pair"], "CLEAN" if it["truth"] == "LEAK" else "LEAK")]
        it["question"] = question_text(it["code"])
    out.items = [raw[i] for i in order]
    return out


# ------------------------------------------------------------------------------------------------------ replay mix

def _load_decisions():
    spec = importlib.util.spec_from_file_location("_gym_c2_decisions", HERE / "decisions.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def replay_items(n: int, seed: int = 0, c1_seed: int = 0) -> list[dict]:
    """`n` items of C1's non-pit_audit TRAIN data (kalshi_traps call 1 and call 2), seeded. Only the train split is built;
    C1's eval split is never touched. Every item is checked to be a train item."""
    dec = _load_decisions()
    built = dec.build("kalshi_traps", "train", c1_seed)
    pool = built["call1"] + built["call2"]
    for it in pool:
        if it["split"] != "train" or it["family"] != "kalshi_traps" or it.get("holdout"):
            raise ValueError(f"{it['id']}: not a plain kalshi_traps train item")
    rng = random.Random(f"c2/replay/{seed}")
    picked = rng.sample(pool, min(n, len(pool)))
    return sorted(picked, key=lambda i: i["id"])


# ------------------------------------------------------------------------------------------------------------ files

def _jsonl(items: list[dict]) -> str:
    return "".join(json.dumps(i, sort_keys=True) + "\n" for i in items)


def counts_of(items: list[dict]) -> dict:
    return {"total": len(items), "by_truth": dict(Counter(i["truth"] for i in items)),
            "by_family": {f: dict(Counter(i["truth"] for i in items if i["family"] == f))
                          for f in sorted({i["family"] for i in items})}}


HELDOUT_NAME = "heldout.LOCKED.jsonl"
FROZEN_NAME = "frozen_run2.LOCKED.jsonl"          # run 2's held-out set, byte for byte (its pin is `frozen_run2.sha256` of the config): read-only, a comparison, never loaded by the trainer


def build_all(out_dir: str | Path, cfg: dict | None = None, seed: int | None = None, with_replay: bool = True,
              overwrite_heldout: bool = False) -> dict:
    """Writes train.jsonl, dev.jsonl, heldout.LOCKED.jsonl and frozen_run2.LOCKED.jsonl (both read-only), replay.jsonl and manifest.json into `out_dir`;
    returns the manifest (counts per class and split, drops by executed-truth disagreement, SHA-256 of every file)."""
    cfg = cfg or load_config()
    out = Path(out_dir)
    if (out / HELDOUT_NAME).exists() and not overwrite_heldout:       # the locked set is never replaced by accident
        raise FileExistsError(f"{out / HELDOUT_NAME} exists and is locked: pass overwrite_heldout=True "
                              f"(--overwrite-locked-heldout) to replace it, and re-pin its hash in c2_config.json")
    check_split_families()
    out.mkdir(parents=True, exist_ok=True)
    seen: set = set()
    builds = {s: build_split(s, cfg, seed, seen) for s in SPLITS}
    builds.update({s: build_split(s, cfg, None, set()) for s in FROZEN_SPLITS})                  # (the frozen set has its own seed and draws: run 2's, whatever the others use)
    names = list(builds)
    for i, a in enumerate(names):
        for b in names[i + 1:]:                                                                     # no template, family or code is in two splits
            ov = split_overlap(builds[a].items, builds[b].items)
            if any(ov.values()):
                raise ValueError(f"{a} and {b} share templates, families, code or pivot expressions: {({k: len(v) for k, v in ov.items()})}")
    manifest: dict = {"generator": GENERATOR_VERSION, "seed": cfg["data"]["seed"] if seed is None else seed,
                      "config_sha256": _sha((HERE / "c2_config.json").read_text(encoding="utf-8")),
                      "detect_lookahead_sha256": detect_lookahead.source_sha256, "files": {}, "splits": {},
                      "excluded_run1_heldout_content_sha256": RUN1_HELDOUT_CONTENT_SHA256 if cfg["data"].get("exclude_run1_heldout") else None,
                      "disjoint_templates": True, "heldout_families": list(HELDOUT_FAMILIES) + list(HELDOUT_UNCLEAR),
                      "dev_families": list(DEV_FAMILIES) + list(DEV_UNCLEAR), "frozen_run2_families": list(FROZEN_RUN2_FAMILIES) + list(FROZEN_RUN2_UNCLEAR),
                      "train_families": list(TRAIN_FAMILIES) + list(TRAIN_UNCLEAR)}
    for s, b in builds.items():
        name = HELDOUT_NAME if s == "heldout" else FROZEN_NAME if s == "frozen_run2" else f"{s}.jsonl"
        text = _jsonl(b.items)
        path = out / name
        if path.exists():
            os.chmod(path, 0o644)
        path.write_text(text, encoding="utf-8")
        if s in ("heldout", "frozen_run2"):
            os.chmod(path, 0o444)
        manifest["files"][name] = {"items": len(b.items), "sha256": _sha(text)}
        manifest["splits"][s] = {**counts_of(b.items), "dropped_by_executed_truth": dict(b.dropped),
                                 "dropped_items_total": sum(b.dropped.values()),
                                 "dropped_by_template": dict(b.dropped_by_template),
                                 "duplicates_skipped": b.duplicates_skipped, "detector_stat_ranges": b.stats,
                                 "templates": sorted({i["template"] for i in b.items})}
    if with_replay:
        rep = replay_items(cfg["data"]["replay_items"])
        text = _jsonl(rep)
        (out / "replay.jsonl").write_text(text, encoding="utf-8")
        manifest["files"]["replay.jsonl"] = {"items": len(rep), "sha256": _sha(text)}
        manifest["replay"] = {"source": "decisions.build('kalshi_traps', 'train', 0): call1 + call2",
                              "eval_split_used": False}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def loads_json(text: str):
    """json.loads, where a document nested too deeply for the parser (RecursionError) is a ValueError like any other unreadable file."""
    try:
        return json.loads(text)
    except RecursionError:
        raise ValueError("a JSON document nests too deeply to read") from None


def load_jsonl(path: str | Path) -> list[dict]:
    """The JSON objects of a .jsonl file; a line that is not an object is a ValueError (one refusal, never a TypeError later)."""
    out = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            rec = loads_json(line)
            if not isinstance(rec, dict):
                raise ValueError(f"{Path(path).name} line {n} is not a JSON object")
            out.append(rec)
    return out


def check_manifest(manifest, names: tuple[str, ...] = ()) -> None:
    """The manifest is an object with `files`, an object of {name: {"sha256": text}} holding every name asked for: else a ValueError."""
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        raise ValueError("manifest.json must be an object with a files object")
    for name in names or tuple(manifest["files"]):
        entry = manifest["files"].get(name)
        if not isinstance(entry, dict) or not isinstance(entry.get("sha256"), str):
            raise ValueError(f"manifest.json files has no sha256 for {name}")


def verify_heldout(out_dir: str | Path) -> None:
    """Raises ValueError unless the locked held-out file matches the manifest hash and is read-only."""
    out = Path(out_dir)
    manifest = loads_json((out / "manifest.json").read_text(encoding="utf-8"))
    check_manifest(manifest, (HELDOUT_NAME,))
    p = out / HELDOUT_NAME
    if _sha(p.read_text(encoding="utf-8")) != manifest["files"][HELDOUT_NAME]["sha256"]:
        raise ValueError("the held-out file does not match its recorded hash")
    if os.stat(p).st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
        raise ValueError("the held-out file is writable: it must stay locked (read-only)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--no-replay", action="store_true")
    ap.add_argument("--overwrite-locked-heldout", action="store_true",
                    help="replace an existing locked held-out file (then re-pin its hash in c2_config.json)")
    args = ap.parse_args(argv)
    m = build_all(args.out_dir, with_replay=not args.no_replay, overwrite_heldout=args.overwrite_locked_heldout)
    print(json.dumps({s: {k: v[k] for k in ("total", "by_truth", "dropped_items_total")} for s, v in m["splits"].items()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
