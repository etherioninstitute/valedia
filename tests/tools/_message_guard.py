"""A reusable guard: every value that reaches a message must be PROVABLY safe to print on one line, or be allowlisted with a
reason. It is an allowlist of safe shapes, not a list of known-bad ones.

    from _message_guard import unescaped_interpolations, stale_entries
    used = set()
    found = unescaped_interpolations(source_text, allow, used)   # -> sorted list of (function, expression, why, line)
    stale = stale_entries(allow, used)                           # allowlist entries that no live site consulted

`allow` is a dict with:
    "pairs":       {(outermost_function, "unparsed expression"): "reason", ("fn", "*"): "reason"}
    "safe_calls":  {"name": "reason"}   functions whose RETURN VALUE is already escaped text (a message builder)
    "escapers":    {"_n", "_exc_text"}  calls whose result is safe whatever the argument (they escape everything)
    "guards":      {"_safe_line", "scrub"}  calls that only remove control characters / secrets: safe ONLY if their argument is
    "exc_names":   {"exc", "exc2", "err", ...}  names that hold exceptions: never safe except through an escaper
    "sink_calls":  {"name": "reason"}   our own helpers whose LAST argument becomes part of a message: it is checked

What is a sink: every `raise X(...)` (any class), every call of an exception class, `print`, every log method on a logger
(`log`, `logging`, `self.log`, ...), `warnings.warn`, `os.write`, `sys.stderr.write` / `stdout.write`, `problems.append / extend / +=`,
`status` assignments (also in a tuple assignment) and every string-building or exception-derived value that is returned or
yielded (also inside a returned dict, list or tuple). What is checked: f-strings (a precision/width spec on a string is NOT a
numeric spec), `+` and `%` and `.format` and `.join`, local variables (followed through assignments, `+=`, `.append` and
`.extend`; a name that is also a parameter, a loop or comprehension target, a `with` or `except` name or a walrus target is
unknown, never safe), UPPERCASE locals (only module constants are constants), and `str(...)`/`repr(...)` of anything unsafe.
"""
from __future__ import annotations

import ast
import re

_NUMERIC_BUILTINS = {"len", "int", "float", "round", "abs", "bool", "id", "ord"}
_PASS_BUILTINS = {"str", "repr", "format", "ascii", "sorted", "list", "tuple", "set", "dict", "reversed"}   # safe iff their args are
_SPEC = re.compile(r"[0-9.,_]*[bdeEfFgGxXn%]")                                 # a NUMERIC type letter is required


def unescaped_interpolations(source: str, allow: dict, used: set | None = None) -> list:
    tree = ast.parse(source)
    pairs = allow.get("pairs", {})
    safe_calls = set(allow.get("safe_calls", {}))
    escapers = set(allow.get("escapers", {"_n", "_exc_text"}))
    guards = set(allow.get("guards", {"_safe_line", "scrub"}))
    exc_names = set(allow.get("exc_names", {"exc", "exc2", "err", "e", "error"}))
    sink_calls = set(allow.get("sink_calls", {}))
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node

    def outer_function(node):
        name = "<module>"
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = node.name
        return name

    def call_name(call):
        f = call.func
        return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None

    # ---- what each local name holds, per outermost function
    assigns, unknown = {}, set()                                   # unknown: bound by a loop, parameter, with, except, walrus

    def bind(func, target):
        for n in ast.walk(target):
            if isinstance(n, ast.Name):
                unknown.add((func, n.id))

    for node in ast.walk(tree):
        func = outer_function(node)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            a = node.args
            for arg in a.posonlyargs + a.args + a.kwonlyargs + ([a.vararg] if a.vararg else []) + ([a.kwarg] if a.kwarg else []):
                unknown.add((node.name if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else func, arg.arg))
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    unknown.add((func, arg.arg))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            bind(func, node.target)
        elif isinstance(node, ast.comprehension):
            bind(func, node.target)
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            bind(func, node.optional_vars)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            unknown.add((func, node.name))
        elif isinstance(node, ast.NamedExpr):
            bind(func, node.target)
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)) and getattr(node, "value", None) is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for tg in targets:
                if isinstance(tg, ast.Name):
                    assigns.setdefault((func, tg.id), []).append(node.value)
                elif isinstance(tg, (ast.Tuple, ast.List)) and isinstance(node.value, (ast.Tuple, ast.List)) \
                        and len(tg.elts) == len(node.value.elts):
                    for t, v in zip(tg.elts, node.value.elts):
                        if isinstance(t, ast.Name):
                            assigns.setdefault((func, t.id), []).append(v)
                elif isinstance(tg, (ast.Tuple, ast.List)):
                    bind(func, tg)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            if node.func.attr in ("append", "extend", "insert", "add") and node.args:
                assigns.setdefault((func, node.func.value.id), []).append(node.args[-1])

    found = []

    def allowed(func, text):
        for key in ((func, text), (func, "*")):
            if key in pairs:
                if used is not None:
                    used.add(key)
                return True
        return False

    def mentions_exc(expr):
        return any(isinstance(n, ast.Name) and n.id in exc_names for n in ast.walk(expr))

    def exc_derived(expr, func, seen=()):
        """Does this expression hold text taken from an exception (directly, or through a local it was assigned to)? The
        CLASS name (`type(exc)`) is not exception text."""
        stack = [expr]
        while stack:
            n = stack.pop()
            if isinstance(n, ast.Call) and (call_name(n) in ("type", "isinstance", "issubclass") or call_name(n) in escapers
                                            or call_name(n) in _NUMERIC_BUILTINS):
                continue                                          # a class name or class test, a number, or text already escaped
            if n is not expr and not isinstance(n, ast.Name) and allowed(func, ast.unparse(n)):
                continue                                          # a sub-expression the allowlist vouches for (with its reason)
            if isinstance(n, ast.Name):
                if n.id in exc_names and (func, n.id) not in assigns:
                    return True
                if (func, n.id) in assigns and n.id not in seen and any(exc_derived(v, func, seen + (n.id,)) for v in assigns[(func, n.id)]):
                    return True
            stack.extend(ast.iter_child_nodes(n))
        return False

    def safe(expr, func, seen=()):
        """Is this expression provably one-line-safe text (or a number)?"""
        text = ast.unparse(expr)
        if isinstance(expr, ast.Name) and (func, expr.id) in assigns and exc_derived(expr, func):
            return False                                          # an allowlist entry never vouches for a name assigned exception text
        if allowed(func, text):
            return True
        if isinstance(expr, ast.Constant):
            return True
        if isinstance(expr, ast.Name):
            if (func, expr.id) in unknown:
                return False
            vals = assigns.get((func, expr.id))
            if vals:
                if expr.id in seen:
                    return True                                   # a name that feeds itself (`msg += ...`): judged by its other values
                return all(safe(v, func, seen + (expr.id,)) for v in vals)
            if expr.id in exc_names:
                return False
            return expr.id.isupper()                              # an UPPERCASE name nobody assigns here is a module constant
        if isinstance(expr, ast.JoinedStr):
            return all(safe_part(p, func, seen) for p in expr.values)
        if isinstance(expr, ast.BinOp):
            if isinstance(expr.op, ast.Mod):
                right = expr.right.elts if isinstance(expr.right, ast.Tuple) else [expr.right]
                return safe(expr.left, func, seen) and all(safe(r, func, seen) for r in right)
            return safe(expr.left, func, seen) and safe(expr.right, func, seen)
        if isinstance(expr, ast.IfExp):
            return safe(expr.body, func, seen) and safe(expr.orelse, func, seen)
        if isinstance(expr, ast.BoolOp):
            return all(safe(v, func, seen) for v in expr.values)
        if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
            return all(safe(e, func, seen) for e in expr.elts)
        if isinstance(expr, ast.Dict):
            return all(k is None or safe(k, func, seen) for k in expr.keys) and all(safe(v, func, seen) for v in expr.values)
        if isinstance(expr, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
            return safe(expr.elt, func, seen)
        if isinstance(expr, ast.Starred):
            return safe(expr.value, func, seen)
        if isinstance(expr, ast.Call):
            name = call_name(expr)
            if name in escapers:
                return True
            if name in safe_calls:
                if used is not None:
                    used.add(("call", name))
                return True
            if name in _NUMERIC_BUILTINS:
                return True
            args_safe = all(safe(a, func, seen) for a in expr.args) and all(safe(k.value, func, seen) for k in expr.keywords)
            if name in guards or name in _PASS_BUILTINS:
                return args_safe
            if name == "format" and isinstance(expr.func, ast.Attribute):
                return safe(expr.func.value, func, seen) and args_safe
            if name == "join" and isinstance(expr.func, ast.Attribute):
                return safe(expr.func.value, func, seen) and args_safe
            return False
        return False

    def safe_part(part, func, seen):
        if isinstance(part, ast.Constant):
            return True
        spec = ""
        if part.format_spec is not None:
            spec = "".join(v.value for v in part.format_spec.values if isinstance(v, ast.Constant))
        if spec and _SPEC.fullmatch(spec):
            return True                                           # a numeric format spec: the value is a number
        if part.conversion == 114 and not allowed(func, ast.unparse(part.value)):   # !r keeps spaces: never enough
            return False
        return safe(part.value, func, seen)

    def report(expr, func, why):
        found.append((func, ast.unparse(expr)[:120], why, getattr(expr, "lineno", 0)))

    def leaves(expr, func, seen=()):
        """The unsafe leaves of an expression (for the report)."""
        if safe(expr, func, seen):
            return []
        if isinstance(expr, ast.JoinedStr):
            out = []
            for p in expr.values:
                if isinstance(p, ast.FormattedValue) and not safe_part(p, func, seen):
                    out += leaves(p.value, func, seen) or [p.value]
            return out
        if isinstance(expr, ast.BinOp):
            right = ([r for r in (expr.right.elts if isinstance(expr.right, ast.Tuple) else [expr.right]) if not safe(r, func, seen)]
                     if isinstance(expr.op, ast.Mod) else leaves(expr.right, func, seen))
            return leaves(expr.left, func, seen) + right
        if isinstance(expr, ast.Call) and call_name(expr) in ("format", "join") and isinstance(expr.func, ast.Attribute):
            return leaves(expr.func.value, func, seen) + [a for a in expr.args if not safe(a, func, seen)] \
                + [k.value for k in expr.keywords if not safe(k.value, func, seen)]
        if isinstance(expr, ast.Name) and (func, expr.id) in assigns and (func, expr.id) not in unknown and expr.id not in seen \
                and not exc_derived(expr, func):
            out = []
            for v in assigns[(func, expr.id)]:
                out += leaves(v, func, seen + (expr.id,))
            return out or [expr]
        return [expr]

    def stringy(n, func, seen=()):
        if isinstance(n, ast.JoinedStr):
            return True
        if isinstance(n, ast.Constant):
            return isinstance(n.value, str)
        if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Add, ast.Mod)):
            return stringy(n.left, func, seen) or (isinstance(n.op, ast.Add) and stringy(n.right, func, seen))
        if isinstance(n, ast.Call):
            nm = call_name(n)
            return (nm in ("format", "join") and isinstance(n.func, ast.Attribute)) or nm in escapers or nm in guards \
                or nm in ("str", "repr", "ascii", "format")
        if isinstance(n, ast.IfExp):
            return stringy(n.body, func, seen) or stringy(n.orelse, func, seen)
        if isinstance(n, ast.Name) and (func, n.id) in assigns and n.id not in seen:
            return any(stringy(v, func, seen + (n.id,)) for v in assigns[(func, n.id)])
        return False

    def returned_roots(value, func):
        """The parts of a returned or yielded value that are text (or hold exception text), looking inside containers."""
        if isinstance(value, ast.Tuple):
            # (adoptable, path, folder, MESSAGE): the last field is the message; a path field built with `+` is not text to print
            head = [r for e in value.elts[:-1] for r in returned_roots(e, func) if isinstance(r, ast.JoinedStr) or exc_derived(r, func)]
            return head + (returned_roots(value.elts[-1], func) if value.elts else [])
        if isinstance(value, (ast.List, ast.Set)):
            return [r for e in value.elts for r in returned_roots(e, func)]
        if isinstance(value, ast.Dict):
            return [r for v in value.values for r in returned_roots(v, func)]
        if isinstance(value, ast.IfExp) and any(isinstance(b, (ast.List, ast.Set, ast.Tuple, ast.Dict)) for b in (value.body, value.orelse)):
            # `[f"..."] if why else []`: a conditional that returns a container: both branches are returned values (a conditional between two plain texts is one value, judged whole)
            return returned_roots(value.body, func) + returned_roots(value.orelse, func)
        return [value] if (stringy(value, func) or exc_derived(value, func)) else []

    log_methods = {"print", "debug", "info", "warning", "warn", "error", "exception", "critical", "fatal"}
    log_targets = {"log", "logging", "logger", "_log", "warnings"}
    exc_suffixes = ("Error", "Refused", "Partial", "Reached", "Diverged", "Exception", "Exit", "Warning")
    for node in ast.walk(tree):
        func = outer_function(node)
        roots = []
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            roots = list(node.exc.args) + [k.value for k in node.exc.keywords]
        elif isinstance(node, ast.Call):
            nm = call_name(node)
            target = ast.unparse(node.func.value) if isinstance(node.func, ast.Attribute) else ""
            last = target.split(".")[-1]
            if nm in log_methods and (nm == "print" or last in log_targets or last.endswith(("log", "logger"))):
                roots = list(node.args) + [k.value for k in node.keywords if k.arg != "file"]
            elif nm in ("write", "writelines") and re.search(r"std(err|out)", target):
                roots = list(node.args)
            elif nm == "write" and target == "os":
                roots = list(node.args[1:])
            elif nm in ("append", "extend", "insert") and last == "problems":
                roots = list(node.args)
            elif isinstance(node.func, ast.Name) and node.func.id.endswith(exc_suffixes) and node.func.id[:1].isupper():
                roots = list(node.args) + [k.value for k in node.keywords]
            elif nm in ("SystemExit", "ArgumentTypeError"):
                roots = list(node.args)
            elif nm in sink_calls and isinstance(node.func, ast.Name):
                roots = ([node.args[-1]] if node.args else []) + [k.value for k in node.keywords]      # the LAST argument is the text
                if used is not None:
                    used.add(("sink", nm))
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and node.target.id == "problems":
            roots = [node.value]
        elif isinstance(node, (ast.Return, ast.Yield)) and node.value is not None:
            roots = returned_roots(node.value, func)
        elif isinstance(node, ast.Assign):
            for tg in node.targets:
                if "status" in ast.unparse(tg):
                    if isinstance(tg, (ast.Tuple, ast.List)) and isinstance(node.value, (ast.Tuple, ast.List)) and len(tg.elts) == len(node.value.elts):
                        roots += [v for t, v in zip(tg.elts, node.value.elts) if "status" in ast.unparse(t)]
                    else:
                        roots.append(node.value)                  # anything stored as a status is a message
        for r in roots:
            if isinstance(r, ast.Constant):
                continue
            if not safe(r, func):
                for leaf in leaves(r, func) or [r]:
                    report(leaf, func, "bare exception" if exc_derived(leaf, func) else "unescaped")
    # a bare exception is also rejected inside any f-string or format (even inside a guard such as _safe_line)
    for node in ast.walk(tree):
        if isinstance(node, ast.FormattedValue):
            e = node.value
            txt = ast.unparse(e)
            if re.fullmatch(r"(?:(?:str|repr)\()?(?:%s)\)?(?:\[[^\]]*\])?" % "|".join(sorted(exc_names)), txt) \
                    and not allowed(outer_function(node), txt):
                found.append((outer_function(node), txt, "bare exception", getattr(e, "lineno", 0)))
    return sorted(set(found))


def stale_entries(allow: dict, used: set) -> list:
    """Allowlist entries that no live site consulted: they hide nothing today but would hide a future regression."""
    out = [k for k in allow.get("pairs", {}) if k not in used]
    out += [("call", n) for n in allow.get("safe_calls", {}) if ("call", n) not in used]
    out += [("sink", n) for n in allow.get("sink_calls", {}) if ("sink", n) not in used]
    return sorted(out, key=str)
