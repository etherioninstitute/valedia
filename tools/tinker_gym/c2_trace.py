"""C2's reference solver (P2) and the causal trace it writes: an abstract interpreter over the snippet's AST.

For a `feature(df, ...)` snippet it computes REACH: how many bars AFTER bar t the returned value at t depends on (0 or less: only the past and the
present; k > 0: it reads k bars ahead; ALL: a statistic or an ordering over the whole sample). A snippet leaks exactly when its reach is above zero.
The solver reads only the text: names, constants, namespaces, classes, dataclasses, dicts, default arguments, partials and functions in view are
followed; a name that is read and not defined raises `Undefined` (the item is UNCLEAR). Anything it does not know raises `Unsupported`.

The trace is the short text a policy writes before its verdict: `<bindings read>|<operations on the path to the result>|<net reach>`, e.g.
`offset=-1|sh-1|+1` or `|roll sh-1 sh+1|0`. Items of the other detector kinds (strat, fill, events, split, universe) have no solver: their trace is `n/a`.
No network, no tinker import.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass

ALL = 10 ** 6          # the whole sample
NEG = -10 ** 6         # no dependence on the series (a constant)
MAX_OPS, MAX_READS = 4, 2
NA_TRACE = "n/a"


class Undefined(Exception):
    """A name the snippet reads and does not define."""


class Unsupported(Exception):
    """A construct the solver does not interpret."""


@dataclass(frozen=True)
class S:
    """A series-like value (or a scalar statistic of one): `reach`, the operations on the path to it, the bindings read on that path."""
    reach: int
    ops: tuple = ()
    reads: tuple = ()
    rev: bool = False                 # in reversed order
    scalar: bool = False
    win: bool = False                 # a slice taken at a loop position: its statistics are local
    fw: bool = False                  # an aggregation was applied while reversed: turned back, each value reads the bars after it


@dataclass(frozen=True)
class Idx:
    """A position vector or a loop variable: its offset from the current bar."""
    off: int


@dataclass
class Roller:
    base: S
    half: int = 0                     # centred: the window's forward half
    kind: str = "roll"
    fwd: int = 0                      # a window that is entirely ahead (the loop-free `rolling` on a reversed series)


@dataclass
class Grouped:
    base: S


@dataclass
class Func:
    node: ast.FunctionDef
    env: dict


@dataclass
class Cls:
    name: str
    attrs: dict
    methods: dict
    fields: list


@dataclass
class Ns:
    attrs: dict
    name: str = ""


@dataclass
class Part:
    func: object
    kwargs: dict


class DF:
    pass


class Unbound:
    def __init__(self, name):
        self.name = name


def _merge(*vals, ops=(), extra_reach=None) -> S:
    reach = max([v.reach for v in vals if isinstance(v, S)] + [NEG])
    if extra_reach is not None:
        reach = max(reach, extra_reach)
    o = tuple(x for v in vals if isinstance(v, S) for x in v.ops) + tuple(ops)
    r = tuple(x for v in vals if isinstance(v, S) for x in v.reads)
    return S(reach, _squash(o), _uniq(r), any(v.rev for v in vals if isinstance(v, S)), all(v.scalar for v in vals if isinstance(v, S)) and any(isinstance(v, S) for v in vals), False, any(v.fw for v in vals if isinstance(v, S)))


def _squash(ops: tuple) -> tuple:
    out = []
    for o in ops:
        if not out or out[-1] != o:
            out.append(o)
    return tuple(out)


def _uniq(reads: tuple) -> tuple:
    seen, out = set(), []
    for r in reads:
        if r not in seen:
            seen.add(r)
            out.append(r)
    return tuple(out)


def _short(v) -> str:
    if isinstance(v, bool):
        return "T" if v else "F"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        return v
    return type(v).__name__


_AGG = {"mean", "std", "var", "skew", "kurt", "min", "max", "median", "sum", "count", "quantile", "rank", "apply", "corr", "cov", "sem", "prod"}
_ELEM = {"abs", "clip", "round", "astype", "to_numpy", "to_frame", "set_axis", "copy", "fillna", "replace", "where", "mask", "isna", "notna", "values", "reset_index",
         "pipe", "squeeze", "ravel", "flatten", "tolist", "rename", "sign", "diff_", "item", "iloc", "loc", "head_", "tail_"}
_CUM = {"cumsum", "cummax", "cummin", "cumprod"}
_NP_ELEM = {"sign", "abs", "log", "exp", "sqrt", "minimum", "maximum", "clip", "where", "round", "isnan", "nan_to_num", "square", "float64", "array", "asarray", "log1p"}
_NP_REDUCE = {"nanmax", "nanmin", "median", "mean", "std", "sum", "max", "min", "nanmean", "nanstd", "nansum", "var", "nanmedian"}


def _flip(b: S) -> S:
    """Reverse the order of a series: turning back a series that was aggregated while reversed makes every value read the bars after it."""
    if b.rev and b.fw:
        return S(ALL, b.ops + ("rev",), b.reads, False, False, False, False)
    return S(b.reach, b.ops + ("rev",), b.reads, not b.rev, b.scalar, False, b.fw)


class _Interp:
    def __init__(self, tree: ast.Module):
        self.tree = tree
        self.glob: dict = {}
        self.reads: list = []
        self.defaulted: set = set()

    # ---- module level -------------------------------------------------------------------------------------------------
    def load_module(self):
        for n in self.tree.body:
            if isinstance(n, (ast.Import, ast.ImportFrom, ast.Expr)):
                continue
            if isinstance(n, ast.FunctionDef):
                self.glob[n.name] = Func(n, self.glob)
            elif isinstance(n, ast.ClassDef):
                self.glob[n.name] = self.make_class(n)
            elif isinstance(n, ast.Assign):
                self.assign(n.targets[0], self.ev(n.value, self.glob), self.glob)
            else:
                raise Unsupported(type(n).__name__)

    def make_class(self, n: ast.ClassDef) -> Cls:
        attrs, methods, fields = {}, {}, []
        dc = any((isinstance(d, ast.Name) and d.id == "dataclass") or (isinstance(d, ast.Call) and isinstance(d.func, ast.Name) and d.func.id == "dataclass") for d in n.decorator_list)
        for b in n.body:
            if isinstance(b, ast.FunctionDef):
                methods[b.name] = Func(b, self.glob)
            elif isinstance(b, ast.AnnAssign) and isinstance(b.target, ast.Name):
                fields.append((b.target.id, self.ev(b.value, self.glob) if b.value is not None else Unbound(b.target.id)))
            elif isinstance(b, ast.Assign):
                attrs[b.targets[0].id] = self.ev(b.value, self.glob)
        return Cls(n.name, attrs, methods, fields if dc else [])

    # ---- statements ---------------------------------------------------------------------------------------------------
    def run_body(self, body: list, env: dict):
        """Returns the value of the first `return`, or None."""
        for st in body:
            if isinstance(st, ast.Return):
                return self.ev(st.value, env) if st.value is not None else None
            if isinstance(st, ast.Assign):
                v = self.ev(st.value, env)
                for t in st.targets:
                    self.assign(t, v, env)
            elif isinstance(st, ast.AugAssign):
                cur = self.ev(st.target, env)
                self.assign(st.target, self.binop(cur, self.ev(st.value, env)), env)
            elif isinstance(st, ast.AnnAssign):
                if st.value is not None:
                    self.assign(st.target, self.ev(st.value, env), env)
            elif isinstance(st, ast.For):
                self.run_for(st, env)
            elif isinstance(st, (ast.Expr, ast.Pass, ast.Import, ast.ImportFrom)):
                continue
            elif isinstance(st, ast.FunctionDef):
                env[st.name] = Func(st, env)
            elif isinstance(st, ast.If):
                c = self.ev(st.test, env)
                if isinstance(c, (bool, int)):
                    r = self.run_body(st.body if c else st.orelse, env)
                    if r is not None:
                        return r
                else:
                    for branch in (st.body, st.orelse):
                        e2 = dict(env)
                        self.run_body(branch, e2)
                        for k, v in e2.items():
                            if isinstance(v, S) and isinstance(env.get(k), S):
                                env[k] = _merge(env[k], v)
            else:
                raise Unsupported(type(st).__name__)
        return None

    def run_for(self, st: ast.For, env: dict):
        if not (isinstance(st.target, ast.Name) and isinstance(st.iter, ast.Call) and getattr(st.iter.func, "id", "") == "range"):
            raise Unsupported("for")
        env[st.target.id] = Idx(0)
        self.run_body(st.body, env)

    def assign(self, target, value, env: dict):
        if isinstance(target, ast.Name):
            env[target.id] = value
        elif isinstance(target, ast.Subscript):                 # out[i] = expr : the array takes the expression's reach
            base = self.ev(target.value, env)
            if isinstance(base, S) and isinstance(value, S):
                name = target.value.id if isinstance(target.value, ast.Name) else None
                if name:
                    env[name] = _merge(base, value)
        elif isinstance(target, ast.Tuple):
            raise Unsupported("tuple assignment")
        else:
            raise Unsupported("assign target")

    # ---- expressions --------------------------------------------------------------------------------------------------
    def read(self, label: str):
        self.reads.append(label)

    def ev(self, n, env: dict):
        m = getattr(self, "ev_" + type(n).__name__, None)
        if m is None:
            raise Unsupported(type(n).__name__)
        return m(n, env)

    def ev_Constant(self, n, env):
        return n.value

    def ev_Name(self, n, env):
        k = n.id
        if k in env:
            v = env[k]
        elif k in self.glob:
            v = self.glob[k]
        elif k in ("np", "pd", "math", "True", "False", "None", "len", "range", "max", "min", "int", "float", "abs", "lambda", "partial", "functools", "dict", "bool", "SimpleNamespace", "round", "sum", "list"):
            return ("builtin", k)
        else:
            raise Undefined(k)
        if isinstance(v, Unbound):
            raise Undefined(v.name)
        if isinstance(v, (bool, int, float, str)) and k not in ("True", "False") and (k not in env or k in self.defaulted):
            self.read(f"{k}={_short(v)}")
        return v

    def ev_UnaryOp(self, n, env):
        v = self.ev(n.operand, env)
        if isinstance(n.op, ast.USub) and isinstance(v, (int, float)):
            return -v
        if isinstance(n.op, ast.Not):
            return not v if isinstance(v, (bool, int)) else v
        if isinstance(n.op, ast.USub) and isinstance(v, Idx):
            raise Unsupported("neg idx")
        return v

    def ev_BinOp(self, n, env):
        return self.binop(self.ev(n.left, env), self.ev(n.right, env), n.op)

    def binop(self, a, b, op=None):
        if isinstance(a, Idx) or isinstance(b, Idx):
            if isinstance(op, (ast.Add, ast.Sub)) and isinstance(a, Idx) and isinstance(b, (int, float)):
                return Idx(a.off + int(b) * (1 if isinstance(op, ast.Add) else -1))
            if isinstance(op, ast.Add) and isinstance(b, Idx) and isinstance(a, (int, float)):
                return Idx(b.off + int(a))
            if isinstance(op, (ast.Mult, ast.FloorDiv, ast.Div, ast.Mod)):
                return a if isinstance(a, Idx) else b
            raise Unsupported("idx arithmetic")
        if isinstance(a, (int, float, bool)) and isinstance(b, (int, float, bool)):
            if isinstance(op, ast.Add):
                return a + b
            if isinstance(op, ast.Sub):
                return a - b
            if isinstance(op, ast.Mult):
                return a * b
            if isinstance(op, ast.FloorDiv):
                return a // b
            if isinstance(op, ast.Div):
                return a / b
            return a
        if isinstance(a, S) or isinstance(b, S):
            return _merge(a, b)
        if isinstance(a, str) or isinstance(b, str):
            return a
        return a

    def ev_BoolOp(self, n, env):
        vals = [self.ev(v, env) for v in n.values]
        return vals[0] if len(vals) == 1 else max((v for v in vals if isinstance(v, (int, bool))), default=False)

    def ev_Compare(self, n, env):
        a = self.ev(n.left, env)
        bs = [self.ev(c, env) for c in n.comparators]
        if isinstance(a, S) or any(isinstance(b, S) for b in bs):
            return _merge(a, *bs)
        if isinstance(a, (int, float, str, bool)) and all(isinstance(b, (int, float, str, bool)) for b in bs):
            op, b = n.ops[0], bs[0]
            return {ast.Eq: a == b, ast.NotEq: a != b, ast.Lt: a < b, ast.Gt: a > b, ast.LtE: a <= b, ast.GtE: a >= b}.get(type(op), False) if type(op) in (ast.Eq, ast.NotEq, ast.Lt, ast.Gt, ast.LtE, ast.GtE) else False
        return False

    def ev_IfExp(self, n, env):
        c = self.ev(n.test, env)
        if isinstance(c, (bool, int, float)):
            return self.ev(n.body if c else n.orelse, env)
        raise Unsupported("conditional on a series")

    def ev_Tuple(self, n, env):
        return tuple(self.ev(e, env) for e in n.elts)

    ev_List = ev_Tuple

    def ev_Dict(self, n, env):
        return {self.ev(k, env): self.ev(v, env) for k, v in zip(n.keys, n.values)}

    def ev_Lambda(self, n, env):
        return Func(ast.FunctionDef(name="<lambda>", args=n.args, body=[ast.Return(value=n.body)], decorator_list=[], returns=None, type_comment=None, lineno=1, col_offset=0), env)

    def ev_ListComp(self, n, env):
        g = n.generators[0]
        if not (isinstance(g.target, ast.Name) and isinstance(g.iter, ast.Call) and getattr(g.iter.func, "id", "") == "range"):
            raise Unsupported("comprehension")
        e = dict(env)
        e[g.target.id] = Idx(0)
        v = self.ev(n.elt, e)
        return v if isinstance(v, S) else S(NEG)

    def ev_Starred(self, n, env):
        raise Unsupported("starred")

    def ev_Slice(self, n, env):
        return ("slice", self.ev(n.lower, env) if n.lower else None, self.ev(n.upper, env) if n.upper else None, self.ev(n.step, env) if n.step else None)

    def ev_Subscript(self, n, env):
        base = self.ev(n.value, env)
        sl = self.ev(n.slice, env)
        return self.subscript(base, sl, n)

    def subscript(self, base, sl, n=None):
        if isinstance(base, dict):
            if isinstance(sl, (str, int)) and sl in base:
                v = base[sl]
                if isinstance(v, (bool, int, float, str)):
                    self.read(f"{sl}={_short(v)}")
                return v
            raise Undefined(str(sl))
        if isinstance(base, Ns):
            raise Unsupported("namespace subscript")
        if isinstance(base, S):
            if isinstance(sl, tuple) and sl and sl[0] == "slice":
                _, lo, hi, step = sl
                if step == -1 or (isinstance(step, (int, float)) and step < 0):
                    return _flip(base)
                if hi is None and isinstance(lo, Idx):
                    return S(ALL, base.ops + ("slice-all",), base.reads, base.rev, False, True)
                if isinstance(hi, Idx):
                    return S(max(base.reach, base.reach + hi.off - 1), base.ops + (f"slice{hi.off - 1:+d}".replace("+0", "0"),), base.reads, base.rev, False, True)
                if hi is None and lo is None:
                    return base
                return S(base.reach, base.ops, base.reads, base.rev)
            if isinstance(sl, Idx):
                return S(base.reach + sl.off, base.ops + (f"at{sl.off:+d}",), base.reads, base.rev)
            if isinstance(sl, (int, float)):
                return S(ALL if sl < 0 else base.reach, base.ops + ("anchor-last" if sl < 0 else "anchor-first",), base.reads, base.rev, True)
            if isinstance(sl, (str, list, tuple)):                 # a column or a list of columns
                return base
            if isinstance(sl, S):
                return _merge(base, sl)
        if isinstance(base, DF):
            return S(0, (), (), False)
        raise Unsupported("subscript")

    def ev_Attribute(self, n, env):
        base = self.ev(n.value, env)
        a = n.attr
        if isinstance(base, tuple) and base and base[0] == "builtin":
            return ("attr", base[1], a)
        if isinstance(base, tuple) and base and base[0] == "attr":
            return ("attr", base[1] + "." + base[2], a)
        if isinstance(base, Ns):
            if a in base.attrs:
                v = base.attrs[a]
                if isinstance(v, Unbound):
                    raise Undefined(v.name)
                if isinstance(v, (bool, int, float, str)):
                    self.read(f"{base.name + '.' if base.name else ''}{a}={_short(v)}")
                return v
            raise Undefined(a)
        if isinstance(base, Cls):
            if a in base.attrs:
                v = base.attrs[a]
                if isinstance(v, (bool, int, float, str)):
                    self.read(f"{base.name}.{a}={_short(v)}")
                return v
            if a in base.methods:
                return base.methods[a]
            raise Undefined(a)
        if isinstance(base, Idx):
            return ("idxmethod", base)
        if isinstance(base, S):
            if a in ("T", "values", "iloc", "loc", "index", "str", "dt"):
                return base if a != "index" else Idx(0)
            return ("method", base, a)
        if isinstance(base, Roller):
            return ("rmethod", base, a)
        if isinstance(base, Grouped):
            return ("gmethod", base, a)
        if isinstance(base, DF):
            if a == "index":
                return Idx(0)
            if a == "shape":
                return (0, 0)
            return ("dfmethod", a)
        if isinstance(base, Func) and a in ("__name__",):
            return base.node.name
        raise Unsupported("attribute " + a)

    # ---- calls --------------------------------------------------------------------------------------------------------
    def call_func(self, f: Func, args: list, kwargs: dict, label: str = ""):
        env = dict(f.env)
        a = f.node.args
        names = [x.arg for x in a.args]
        defaults = [None] * (len(names) - len(a.defaults)) + list(a.defaults)
        for i, nm in enumerate(names):
            if i < len(args):
                env[nm] = args[i]
            elif nm in kwargs:
                env[nm] = kwargs[nm]
            elif defaults[i] is not None:
                v = self.ev(defaults[i], f.env)
                env[nm] = v
                self.defaulted.add(nm)
            else:
                env[nm] = Unbound(nm)
        r = self.run_body(f.node.body, env)
        if r is None:
            raise Unsupported("no return")
        return r

    def ev_Call(self, n, env):
        fn = self.ev(n.func, env) if not isinstance(n.func, ast.Attribute) else self.ev_Attribute(n.func, env)
        args = [self.ev(a, env) for a in n.args if not isinstance(a, ast.Starred)]
        kwargs = {k.arg: self.ev(k.value, env) for k in n.keywords if k.arg}
        return self.apply(fn, args, kwargs, n, env)

    def apply(self, fn, args, kwargs, n, env):
        if isinstance(fn, Func):
            return self.call_func(fn, args, kwargs)
        if isinstance(fn, Part):
            return self.apply(fn.func, args, {**fn.kwargs, **kwargs}, n, env)
        if isinstance(fn, Cls):
            vals = {k: kwargs.get(k, v) for k, v in fn.fields}
            for (k, _), a in zip(fn.fields, args):
                vals[k] = a
            return Ns(vals, fn.name)
        if isinstance(fn, tuple):
            if fn[0] == "builtin":
                return self.builtin(fn[1], args, kwargs)
            if fn[0] == "attr":
                return self.npcall(fn[1] + "." + fn[2], args, kwargs)
            if fn[0] == "method":
                return self.smethod(fn[1], fn[2], args, kwargs, n)
            if fn[0] == "rmethod":
                return self.rmethod(fn[1], fn[2], args, kwargs)
            if fn[0] == "gmethod":
                return self.gmethod(fn[1], fn[2], args, kwargs)
            if fn[0] == "idxmethod":
                return fn[1]
            if fn[0] == "dfmethod":
                return self.dfmethod(fn[1], args, kwargs)
        raise Unsupported("call")

    def builtin(self, name, args, kwargs):
        if name == "len":
            return 0 if not isinstance(args[0], S) else 10 ** 3
        if name in ("max", "min"):
            if any(isinstance(a, Idx) for a in args):
                return next(a for a in args if isinstance(a, Idx))
            vs = [a for a in args if isinstance(a, (int, float))]
            return (max if name == "max" else min)(vs) if vs else args[0]
        if name == "range":
            return 0
        if name in ("int", "float", "abs", "round", "bool"):
            return args[0]
        if name == "SimpleNamespace":
            return Ns(dict(kwargs))
        if name == "dict":
            return dict(kwargs)
        if name == "partial":
            return Part(args[0], kwargs)
        raise Unsupported("builtin " + name)

    def npcall(self, name, args, kwargs):
        mod, fn = name.split(".", 1)[0], name.split(".", 1)[1]
        if fn == "Series" or fn == "DataFrame":
            if args and isinstance(args[0], dict):
                vs = [v for v in args[0].values() if isinstance(v, S)]
                return _merge(*vs) if vs else S(NEG)
            return args[0] if args and isinstance(args[0], S) else S(NEG)
        if fn == "arange":
            return Idx(0)
        if fn in ("full", "zeros", "ones", "empty", "full_like", "zeros_like"):
            return S(NEG, (), (), False, False) if fn != "ones" else ("ones", args[0])
        if fn == "array":
            if args and isinstance(args[0], S):
                return args[0]
            if args and isinstance(args[0], (list, tuple)):
                return ("kernel", len(args[0]))
            return S(NEG)
        if fn in ("flip", "flipud"):
            return _flip(args[0])
        if fn in ("cumsum", "cumprod", "cummax", "cummin", "maximum.accumulate", "minimum.accumulate"):
            b = args[0]
            return S(b.reach, b.ops + (fn.split(".")[0],), b.reads, b.rev, False, False, b.fw or b.rev)
        if fn in ("minimum", "maximum", "clip", "where", "sign", "abs", "log", "exp", "sqrt", "isnan", "nan_to_num", "round", "square", "log1p", "float64", "asarray"):
            ids = [a for a in args if isinstance(a, Idx)]
            if ids:
                return ids[0]
            ss = [a for a in args if isinstance(a, S)]
            return _merge(*ss) if ss else S(NEG)
        if fn in ("take", "take_along_axis"):
            if isinstance(args[1], Idx):
                b = args[0]
                return S(b.reach + args[1].off, b.ops + (f"gather{args[1].off:+d}",), b.reads, b.rev)
            raise Unsupported("take")
        if fn in ("argsort", "sort", "argmax", "argmin", "searchsorted", "digitize", "percentile", "quantile", "nanquantile", "nanpercentile", "gradient_", "unique"):
            b = [a for a in args if isinstance(a, S)]
            return S(ALL, b[0].ops + ("global",) if b else ("global",), b[0].reads if b else (), False, False)
        if fn == "gradient":
            b = args[0]
            return S(max(b.reach + 1, b.reach), b.ops + ("grad-central",), b.reads, b.rev)
        if fn == "diff":
            b = args[0]
            pre = kwargs.get("prepend") is not None
            return S(b.reach, b.ops + ("diff-back",), b.reads, b.rev)
        if fn == "convolve":
            a, k = args[0], args[1]
            size = k[1] if isinstance(k, tuple) and k and k[0] in ("ones", "kernel") else 0
            if isinstance(k, _Kernel):
                size = k.size
            mode = args[2] if len(args) > 2 else kwargs.get("mode", "full")
            return S(a.reach + (size // 2 if mode == "same" else 0), a.ops + (f"conv-{mode}",), a.reads, a.rev)
        if fn in _NP_REDUCE:
            a = args[0]
            return S(a.reach, a.ops, a.reads, a.rev, False) if isinstance(a, S) else S(NEG)
        if fn == "roll":
            a, k = args[0], args[1] if len(args) > 1 else kwargs.get("shift", 0)
            return S(a.reach - k, a.ops + (f"roll{-k:+d}" if k else "roll0",), a.reads, a.rev)
        if fn in ("filtfilt", "sosfiltfilt"):
            return S(ALL, args[-1].ops + ("filtfilt",), args[-1].reads, args[-1].rev)
        if fn in ("lfilter", "sosfilt"):
            return S(args[-1].reach, args[-1].ops + ("lfilter",), args[-1].reads, args[-1].rev)
        if fn in ("concat", "merge_asof"):
            raise Unsupported(fn)
        if fn in ("polyfit", "polyval", "qcut", "cut", "zscore"):
            ss = [a for a in args if isinstance(a, S)]
            return S(ALL, ss[0].ops + (fn,) if ss else (fn,), ss[0].reads if ss else (), False, False)
        raise Unsupported("np/pd " + name)

    def dfmethod(self, a, args, kwargs):
        if a == "sort_values":
            return S(ALL, ("sortall",), (), False)
        if a in ("copy", "to_frame"):
            return S(0, (), (), False)
        if a in ("rolling", "expanding", "ewm"):
            return self.rmethod_new(S(0), a, args, kwargs)
        raise Unsupported("df." + a)

    def smethod(self, b: S, a: str, args, kwargs, n=None):
        ops = b.ops
        if a == "shift":
            k = args[0] if args else kwargs.get("periods", 1)
            if isinstance(k, S):
                raise Unsupported("shift by series")
            return S(b.reach - k, ops + (f"sh{k:+d}",), b.reads, b.rev, b.scalar)
        if a in ("diff", "pct_change"):
            k = args[0] if args else kwargs.get("periods", 1)
            return S(max(b.reach, b.reach - k), ops + (f"{a[:4]}{k:+d}",), b.reads, b.rev)
        if a in ("rolling", "expanding", "ewm"):
            return self.rmethod_new(b, a, args, kwargs)
        if a == "groupby":
            return Grouped(b)
        if a in _CUM:
            return S(b.reach, ops + (a,), b.reads, b.rev, False, False, b.fw or b.rev)
        if a == "sort_values":
            return S(ALL, ops + ("sortall",), b.reads, False)
        if a == "sort_index":
            return b
        if a == "rank":
            return S(ALL, ops + ("rank-all",), b.reads, False)
        if a in ("bfill",):
            return S(ALL, ops + ("bfill",), b.reads, b.rev)
        if a in ("interpolate",):
            return S(ALL, ops + ("interp",), b.reads, b.rev)
        if a in ("ffill", "dropna"):
            return S(b.reach, ops + ("ffill",), b.reads, b.rev)
        if a in ("mean", "std", "var", "min", "max", "median", "sum", "skew", "quantile", "kurt", "prod", "mode", "nunique", "count", "idxmax", "idxmin"):
            if b.win:
                return S(b.reach, ops, b.reads, b.rev, False, True)
            return S(ALL if b.reach > NEG else NEG, ops + (a + "-all",), b.reads, b.rev, True)
        if a in ("head", "tail"):
            k = args[0] if args else 5
            return S(ALL if a == "tail" else b.reach, ops + (("anchor-last" if a == "tail" else "anchor-first"),), b.reads, b.rev, True)
        if a == "item":
            return b
        if a == "reindex":
            idx = args[0] if args else kwargs.get("index")
            if isinstance(idx, Idx):
                return S(b.reach + idx.off, ops + (f"gather{idx.off:+d}",), b.reads, b.rev)
            raise Unsupported("reindex")
        if a in ("fillna", "where", "mask", "clip", "abs", "round", "astype", "to_numpy", "to_frame", "set_axis", "copy", "replace", "squeeze", "div", "sub", "mul", "add", "isna", "notna", "rename", "reset_index", "pipe", "ravel", "flatten", "iloc", "loc", "agg", "values"):
            others = [x for x in list(args) + list(kwargs.values()) if isinstance(x, (S, Idx))]
            ids = [x for x in others if isinstance(x, Idx)]
            if a in ("iloc",):
                raise Unsupported("iloc call")
            ss = [x for x in others if isinstance(x, S)]
            if a == "fillna" and kwargs.get("method") in ("bfill", "backfill"):
                return S(ALL, ops + ("bfill",), b.reads, b.rev)
            return _merge(b, *ss)
        if a in ("corr", "cov"):
            return _merge(b, *[x for x in args if isinstance(x, S)])
        raise Unsupported("series." + a)

    def rmethod_new(self, b: S, a: str, args, kwargs):
        if a == "rolling":
            w = args[0] if args else kwargs.get("window", 1)
            c = kwargs.get("center", False)
            if isinstance(c, S):
                raise Unsupported("center series")
            half = (int(w) // 2) if (isinstance(w, (int, float)) and c) else 0
            if c and not isinstance(w, (int, float)):
                raise Unsupported("window")
            return Roller(b, half, "roll" + ("c" if c else ""))
        if a == "expanding":
            return Roller(b, 0, "exp")
        return Roller(b, 0, "ewm")

    def rmethod(self, r: Roller, a: str, args, kwargs):
        b = r.base
        if a in _AGG or a in ("agg", "aggregate"):
            if a == "apply":
                f = args[0] if args else kwargs.get("func")
                if not isinstance(f, (Func, tuple)):
                    raise Unsupported("apply")
            return S(b.reach + r.half, b.ops + (r.kind,), b.reads, b.rev, False, False, b.fw or b.rev)
        raise Unsupported("window." + a)

    def gmethod(self, g: Grouped, a: str, args, kwargs):
        b = g.base
        if a == "transform":
            f = args[0] if args else kwargs.get("func")
            if isinstance(f, str):
                return S(ALL if f not in ("cumsum",) else b.reach, b.ops + (f"group-{f}",), b.reads, b.rev)
            if isinstance(f, Func):
                out = self.call_func(f, [S(b.reach, (), (), b.rev)], {})
                return S(out.reach, b.ops + ("group",) + out.ops, b.reads, b.rev)
            raise Unsupported("transform")
        if a in _CUM:
            return S(b.reach, b.ops + ("group-" + a,), b.reads, b.rev, False, False, b.fw or b.rev)
        raise Unsupported("groupby." + a)

    # ---- the entry ------------------------------------------------------------------------------------------------------
    def solve(self):
        self.load_module()
        f = self.glob.get("feature")
        if not isinstance(f, Func):
            raise Unsupported("no feature")
        env = dict(f.env)
        a = f.node.args
        names = [x.arg for x in a.args]
        defaults = [None] * (len(names) - len(a.defaults)) + list(a.defaults)
        for i, nm in enumerate(names):
            if i == 0:
                env[nm] = DF()
            elif defaults[i] is not None:
                env[nm] = self.ev(defaults[i], f.env)
                self.defaulted.add(nm)
            else:
                env[nm] = Unbound(nm)
        self.reads = []
        r = self.run_body(f.node.body, env)
        if not isinstance(r, S):
            raise Unsupported("result")
        return r


class _Kernel:
    def __init__(self, size):
        self.size = size


def reach_of(code: str) -> S:
    """The reach of the snippet's `feature`. Raises Undefined (a name read and not defined) or Unsupported."""
    it = _Interp(ast.parse(code))
    r = it.solve()
    return S(r.reach, r.ops, tuple(it.reads) if not r.reads else r.reads + tuple(it.reads), r.rev, r.scalar)


def verdict_of(code: str) -> str:
    """LEAK, CLEAN or UNCLEAR by the solver (a ValueError carries Unsupported)."""
    try:
        r = reach_of(code)
    except Undefined:
        return "UNCLEAR"
    except Unsupported as exc:
        raise ValueError(f"unsupported: {exc}") from exc
    return "LEAK" if r.reach > 0 else "CLEAN"


def _net(reach: int) -> str:
    if reach >= ALL:
        return "all"
    if reach <= NEG // 2:
        return "0"
    return "0" if reach <= 0 else f"+{reach}"


def trace_text(code: str, detector: str = "feature") -> str:
    """The causal trace of a snippet: `<bindings read>|<operations>|<net reach>`, or `n/a` for a kind without a solver. An undefined name is `name=?|?|?`."""
    if detector != "feature":
        return NA_TRACE
    try:
        r = reach_of(code)
    except Undefined as exc:
        return f"{exc.args[0]}=?|?|?"
    except Unsupported:
        return NA_TRACE
    ops = [o for o in r.ops if o not in ("sortall",) or True]
    reads = list(r.reads)[:MAX_READS]
    return f"{';'.join(reads)}|{' '.join(ops[-MAX_OPS:])}|{_net(r.reach)}"
