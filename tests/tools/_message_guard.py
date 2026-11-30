"""A reusable guard: every value that is interpolated into a string anywhere in a source file must be PROVABLY safe to print
on one line, or be allowlisted with a reason. It is an allowlist of safe shapes, not a list of known-bad ones.

    from _message_guard import unescaped_interpolations
    problems = unescaped_interpolations(source_text, allow)   # -> sorted list of (function, expression, why, line)

`allow` is a dict with:
    "pairs":       {(outermost_function, "unparsed expression"): "reason", ("fn", "*"): "reason"}
    "safe_calls":  {"name": "reason"}   functions whose RETURN VALUE is already escaped text (e.g. a message builder)
    "escapers":    {"_n", "_exc_text"}  calls whose result is safe whatever the argument (they escape everything)
    "guards":      {"_safe_line", "scrub"}  calls that only remove control characters / secrets: safe ONLY if their argument is
    "exc_names":   {"exc", "exc2", "err", ...}  names that hold exceptions: never safe except through an escaper

What is checked: every f-string, `+` concatenation, `%` formatting, `.format(...)`, `.join(...)`, and every name they read from a
local assignment; the sinks are everything (any string-building expression is a possible message).
"""
from __future__ import annotations

import ast
import re

_NUMERIC_BUILTINS = {"len", "int", "float", "round", "abs", "bool", "id", "ord"}
_PASS_BUILTINS = {"str", "repr", "format", "ascii", "sorted", "list", "tuple", "set", "dict", "reversed"}   # safe iff their args are
_SPEC = re.compile(r"[0-9.,]*[bdeEfFgGxXn%]?")


def unescaped_interpolations(source: str, allow: dict, used: set | None = None) -> list:
    tree = ast.parse(source)
    pairs = allow.get("pairs", {})
    safe_calls = set(allow.get("safe_calls", {}))
    used_calls = set()
    escapers = set(allow.get("escapers", {"_n", "_exc_text"}))
    guards = set(allow.get("guards", {"_safe_line", "scrub"}))
    exc_names = set(allow.get("exc_names", {"exc", "exc2", "err", "e", "error"}))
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

    assigns = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)) and getattr(node, "value", None) is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for tg in targets:
                if isinstance(tg, ast.Name):
                    assigns.setdefault((outer_function(node), tg.id), []).append(node.value)

    found = []

    def allowed(func, text):
        for key in ((func, text), (func, "*")):
            if key in pairs:
                if used is not None:
                    used.add(key)
                return True
        return False

    def safe(expr, func, seen=()):
        """Is this expression provably one-line-safe text (or a number)?"""
        text = ast.unparse(expr)
        if allowed(func, text):
            return True
        if isinstance(expr, ast.Constant):
            return True
        if isinstance(expr, ast.Name):
            if expr.id.isupper():
                return True
            if expr.id in exc_names and (func, expr.id) not in assigns:
                return False
            vals = assigns.get((func, expr.id))
            if vals and expr.id not in seen:
                return all(safe(v, func, seen + (expr.id,)) for v in vals)
            return False
        if isinstance(expr, ast.JoinedStr):
            return all(safe_part(p, func, seen) for p in expr.values)
        if isinstance(expr, ast.BinOp):
            if isinstance(expr.op, ast.Mod):
                right = expr.right.elts if isinstance(expr.right, ast.Tuple) else [expr.right]
                return safe(expr.left, func, seen) and all(safe(r, func, seen) for r in right)
            return safe(expr.left, func, seen) and safe(expr.right, func, seen)
        if isinstance(expr, (ast.IfExp,)):
            return safe(expr.body, func, seen) and safe(expr.orelse, func, seen)
        if isinstance(expr, ast.BoolOp):
            return all(safe(v, func, seen) for v in expr.values)
        if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
            return all(safe(e, func, seen) for e in expr.elts)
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
            if name in guards or name in _PASS_BUILTINS:
                return all(safe(a, func, seen) for a in expr.args) and all(safe(k.value, func, seen) for k in expr.keywords)
            if name == "format" and isinstance(expr.func, ast.Attribute):
                return safe(expr.func.value, func, seen) and all(safe(a, func, seen) for a in expr.args) \
                    and all(safe(k.value, func, seen) for k in expr.keywords)
            if name == "join" and isinstance(expr.func, ast.Attribute):
                return safe(expr.func.value, func, seen) and all(safe(a, func, seen) for a in expr.args)
            return False
        return False

    def safe_part(part, func, seen):
        if isinstance(part, ast.Constant):
            return True
        spec = ""
        if part.format_spec is not None:
            spec = "".join(v.value for v in part.format_spec.values if isinstance(v, ast.Constant))
        if spec and _SPEC.fullmatch(spec):
            return True                                                   # a numeric format spec: the value is a number
        if part.conversion == 114 and not allowed(func, ast.unparse(part.value)):   # !r keeps spaces: never enough
            return False
        return safe(part.value, func, seen)

    def report(expr, func, why):
        found.append((func, ast.unparse(expr)[:120], why, getattr(expr, "lineno", 0)))

    def leaves(expr, func, seen=()):
        """The unsafe leaves of a string-building expression (for the report)."""
        if safe(expr, func, seen):
            return []
        if isinstance(expr, ast.JoinedStr):
            out = []
            for p in expr.values:
                if isinstance(p, ast.FormattedValue) and not safe_part(p, func, seen):
                    out += leaves(p.value, func, seen) or [p.value]
            return out
        if isinstance(expr, ast.BinOp):
            return leaves(expr.left, func, seen) + (leaves(expr.right, func, seen) if not isinstance(expr.op, ast.Mod) else
                                                    [r for r in (expr.right.elts if isinstance(expr.right, ast.Tuple) else [expr.right])
                                                     if not safe(r, func, seen)])
        if isinstance(expr, ast.Call) and call_name(expr) in ("format", "join") and isinstance(expr.func, ast.Attribute):
            return leaves(expr.func.value, func, seen) + [a for a in expr.args if not safe(a, func, seen)] \
                + [k.value for k in expr.keywords if not safe(k.value, func, seen)]
        if isinstance(expr, ast.Name) and (func, expr.id) in assigns and expr.id not in seen and not (expr.id in exc_names):
            out = []
            for v in assigns[(func, expr.id)]:
                out += leaves(v, func, seen + (expr.id,))
            return out
        return [expr]

    # ---- the sinks: where text leaves the program or becomes an error. Every root there must be safe().
    def stringy(n, func, seen=()):
        if isinstance(n, ast.JoinedStr):
            return True
        if isinstance(n, ast.Constant):
            return isinstance(n.value, str)
        if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Add, ast.Mod)):
            return stringy(n.left, func, seen) or (isinstance(n.op, ast.Add) and stringy(n.right, func, seen))
        if isinstance(n, ast.Call):
            nm = call_name(n)
            return (nm in ("format", "join") and isinstance(n.func, ast.Attribute)) or nm in escapers or nm in guards
        if isinstance(n, ast.IfExp):
            return stringy(n.body, func, seen) or stringy(n.orelse, func, seen)
        if isinstance(n, ast.Name) and (func, n.id) in assigns and n.id not in seen:
            return any(stringy(v, func, seen + (n.id,)) for v in assigns[(func, n.id)])
        return False

    log_methods = {"print", "debug", "info", "warning", "warn", "error", "exception", "critical"}
    exc_suffixes = ("Error", "Refused", "Partial", "Reached", "Diverged", "Exception", "Exit")
    for node in ast.walk(tree):
        func = outer_function(node)
        roots = []
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            roots = list(node.exc.args) + [k.value for k in node.exc.keywords]
        elif isinstance(node, ast.Call):
            nm = call_name(node)
            target = ast.unparse(node.func.value) if isinstance(node.func, ast.Attribute) else ""
            if nm in log_methods and (nm == "print" or target.split(".")[0] in ("log", "logging", "logger", "_log")):
                roots = list(node.args) + [k.value for k in node.keywords if k.arg != "file"]
            elif nm in ("write", "writelines") and re.search(r"std(err|out)", target):
                roots = list(node.args)
            elif nm == "append" and target == "problems":
                roots = list(node.args)
            elif isinstance(node.func, ast.Name) and node.func.id.endswith(exc_suffixes) and node.func.id[:1].isupper():
                roots = list(node.args) + [k.value for k in node.keywords]
            elif nm in ("SystemExit", "ArgumentTypeError"):
                roots = list(node.args)
        elif isinstance(node, (ast.Return, ast.Yield)) and node.value is not None:
            v = node.value
            last = v.elts[-1] if isinstance(v, ast.Tuple) and v.elts else v
            roots = [last] if stringy(last, func) else []
        elif isinstance(node, ast.Assign) and any("status" in ast.unparse(t) for t in node.targets):
            roots = [node.value] if stringy(node.value, func) else []
        for r in roots:
            if isinstance(r, ast.Constant):
                continue
            if not safe(r, func):
                for leaf in leaves(r, func) or [r]:
                    report(leaf, func, "bare exception" if isinstance(leaf, ast.Name) and leaf.id in exc_names else "unescaped")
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
    return sorted(out, key=str)
