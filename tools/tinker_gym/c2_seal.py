"""C2 run 5: the sealed held-out linter. It draws the held-out set from a template module that lives OUTSIDE git, checks it, writes it, and prints
nothing that could carry a held-out family name, template name, id, snippet or line.

    python -I c2_seal.py check --module <template module .py> --blocklist <RUN5_BLOCKLIST.md> --out <dir>
    python -I c2_seal.py pin --out <dir>

`check` prints one line per check, `PASS <check> <n>` (n: the units it examined) or `FAIL <check> <n>` (n: the units that failed it; 0: the check could
not run because an earlier one failed), then `sha256 <hex>` of <dir>/heldout_run5.jsonl, or `sha256 none` when any check failed (the file is then not
written, and a file already there is left as it was). `shortcut_auc` is the exception: its n is the AUC x 1000, rounded, on PASS and on FAIL. Exit 0 only
when every check passes. `pin` prints `sha256 <hex>` and `items <n>` of that file and writes nothing.

Processes. This process (the parent) never imports the module and never executes a snippet. It reads the module's bytes only to hash them and to parse
them (Python's `ast`, nothing run), checks the locations and the blocklist, fingerprints its own clean import of the generator (`generator_intact`),
checks the module against the static allowlist (`static_allowlist`, below) and builds the reference sets of every other split, all before any child
starts. Then:
  * a generation child loads the module, checks its interface, draws the split through `c2_tasks.build_template_split` (checking every snippet against
    the static allowlist before it executes it; a snippet that fails is never executed) and sends back one frame of fixed keys (counts, the declared
    names and the items);
  * the parent checks every returned snippet against the static allowlist again; then two execution children, never given the module, receive the items
    and execute every item (every completion of an UNCLEAR item) once each; their verdicts must agree with each other and with the item's truth.
Every child runs as `/usr/bin/sandbox-exec -p <profile> python -I -B c2_seal.py _child` (no sandbox-exec: `child_output` fails and nothing runs): its own
process group, cwd an empty temporary folder, stdin/stdout/stderr on /dev/null, no inherited descriptor but one pipe in and one pipe out (their numbers
are not on the command line; the child finds them itself), and the profile (`sandbox_profile`) denies every file write but /dev/null, every network
and socket use, mach lookups, POSIX IPC, fork, exec of anything but the venv python, signals and process information about any other process, and
reads of file contents under the user's home and /Volumes except the repo, the python install and (generation child only) the module's folder. Each
request carries a fresh random key; a frame counts only with its HMAC-SHA256 under that key. Each child has a wall-clock limit; on expiry its whole
process group is killed and `timeout` fails. The parent reads only the first complete frame; a frame that is malformed, over-long, unauthenticated or
followed by more bytes fails `child_output`. A child's exit code is ignored. Every value in a frame is validated (exact keys, exact types, sizes).
What the parent recomputes itself: the declared names (`interface_faults`), the static allowlist of every snippet, every item check (schema to
pivot_disjoint), the truth and witness checks from the execution children's verdicts, both shortcut checks, and the generator fingerprint and file
hashes after the children. What it takes from the generation child's report alone: the counts of draws dropped or unfilled (`generate`, `exec_errors`,
the drop part of `executed_truth`); the written items never depend on them.

Static allowlist (the module and every snippet, by `ast` only): imports only of numpy, pandas, math, statistics, itertools, functools, collections,
typing, dataclasses (and `from types import SimpleNamespace`, `from scipy.signal import ...`); no name, argument, definition or keyword starting with
`__`; no attribute starting with `_` or with a frame / code / generator prefix (`f_ tb_ gi_ cr_ ag_ co_`); no string constant containing `__`; no use of
exec, eval, compile, open, __import__, getattr, setattr, delattr, globals, locals, vars, breakpoint, input, memoryview, help, exit, quit; no name,
import or attribute naming sys, os, inspect, ctypes, gc, signal, threading, subprocess, socket, importlib, builtins, io, pathlib, shutil, pickle, marshal
(nor the attributes in FORBIDDEN_ATTRS, among them format, format_map, eval, query and ctypeslib). Every name in FORBIDDEN_NAMES is also forbidden as an
attribute, and so are the numpy/pandas deserializers, writers and readers (load, loads, save, DataSource, lib, anything starting with read_, ...); the same
names are faults in `from X import name` and `import X.name`. A keyword named allow_pickle, converters or engine is a fault. A PEP-263 cookie on line 1 or 2
that does not name utf-8 is a fault. Every snippet of the repo's own splits passes it.

Seed rule: S = int(sha256(module file bytes)[0:8], 16). S seeds every random stream of the draw (`c2/sealed5/<S>/<family>`, the shuffle) and the detectors'
synthetic frames (the `data.seed` of c2_config.json is replaced by S; every other `data` constant is c2_config.json's).

Shortcut AUC: leave-one-leak-family-out logistic regression (scikit-learn LogisticRegression, lbfgs, C = 1, random_state 0, features standardised on the
training folds) predicting LEAK vs CLEAN from surface features of the snippet alone: its character length, its line count and 256 hashed token-unigram
counts (tokens: `[A-Za-z_][A-Za-z0-9_]*`, `\\d+(?:\\.\\d+)?`, or any other single non-space character; bucket = first 8 bytes of BLAKE2b(token) mod 256).
The pooled out-of-fold AUC must be <= 0.58. Per family (`shortcut_family`): within each leak family, the AUC of LEAK vs CLEAN scored by character
length alone, and by token count alone, must each be within [0.25, 0.75] (a shortcut either way), and the same two scores on the pooled set of every leak
family (a pooled breach counts as one more); n = the families outside it.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import dataclasses
import functools
import fcntl
import hashlib
import hmac
import importlib.util
import io
import json
import os
import pwd
import re
import resource
import secrets
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import warnings
from collections import Counter
from pathlib import Path, PurePath

sys.dont_write_bytecode = True                         # (under `python -I` the environment's PYTHONDONTWRITEBYTECODE is ignored: no .pyc beside any file this loads)

HERE = Path(__file__).resolve().parent
SELF = Path(__file__).resolve()
OUT_NAME = "heldout_run5.jsonl"

# Quotas (run-5 rulings 3 and 9, RUN5_BLOCKLIST.md section 5).
LEAK_FAMILY_COUNT = 3 + 2 + 2 + 1
UNCLEAR_FAMILY_COUNT = 3
AXIS_QUOTA = {"compositional": 3, "call_state": 2, "group": 2, "visible": 1}
PAIRS_PER_FAMILY = 45
ITEMS_PER_UNCLEAR = 60

# The frozen blocklist (RUN5_BLOCKLIST.md, frozen 2026-12-09): its SHA-256 and the number of family names its sections 1-4 list.
BLOCKLIST_SHA256 = "84e327f378050139268abca8d04531250918d630a2cbd4100ff606fbd8e03bca"
BLOCKLIST_FAMILIES = 63

# Item schema (RUN5_BLOCKLIST.md section 6); an UNCLEAR item also carries `unclear_reason`, as every UNCLEAR item of the generator does.
ITEM_KEYS = frozenset({"id", "split", "family", "template", "truth", "code", "question", "pair", "twin", "leaky_line", "twin_line", "decoy", "detector", "meta", "stat"})
UNCLEAR_EXTRA_KEYS = frozenset({"unclear_reason"})

# Children: wall-clock limits (seconds), frame limits.
CHILD_TIMEOUT_GEN = 1200.0
CHILD_TIMEOUT_EXEC = 900.0
CHILD_GRACE = 5.0                                      # after a complete frame: how long the pipe may stay open before the group is killed
MAX_FRAME = 256 * 1024 * 1024
MAX_FAMILIES = 64
MAX_TEMPLATES = 64
MAX_NAME = 200
MAX_CODE = 200_000
VERDICTS = ("LEAK", "CLEAN", "ERROR")
GEN_KEYS = frozenset({"v", "role", "fingerprint", "main_sha", "interface_errors", "static_violations", "leak", "unclear", "axes", "unfilled", "make_errors",
                      "exec_errors", "disagreements", "items"})
EXEC_KEYS = frozenset({"v", "role", "fingerprint", "main_sha", "tampered", "verdicts"})
MAC_LEN = 64                                           # hex HMAC-SHA256 at the end of every frame

# The OS sandbox of every child (see `sandbox_profile`).
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
DENIED_READ_ROOTS = ("/Volumes",)                      # (with the user's home)
LAST_CHILD_PIDS: list = []                             # the pids of the children started (tests check they are gone)

# The static allowlist (module and snippets). STATIC_CHECKS exists for tests only: turned off, hostile code reaches the OS sandbox, which must hold alone.
STATIC_CHECKS = True
STATIC_IMPORTS = frozenset({"numpy", "pandas", "math", "statistics", "itertools", "functools", "collections", "typing", "dataclasses"})
STATIC_FROM_ONLY = {"types": frozenset({"SimpleNamespace"}), "scipy.signal": None}       # (None: any public name)
FORBIDDEN_NAMES = frozenset({"exec", "eval", "compile", "open", "__import__", "getattr", "setattr", "delattr", "globals", "locals", "vars", "breakpoint",
                             "input", "memoryview", "help", "exit", "quit"})
FORBIDDEN_MODULES = frozenset({"sys", "os", "inspect", "ctypes", "gc", "signal", "threading", "subprocess", "socket", "importlib", "builtins", "io",
                               "pathlib", "shutil", "pickle", "marshal"})
FORBIDDEN_ATTRS = FORBIDDEN_MODULES | frozenset({"ctypeslib", "f2py", "distutils", "testing", "format", "format_map", "eval", "query", "get_type_hints",
                                                 "ForwardRef", "attrgetter", "methodcaller", "operator", "multiprocessing", "posix", "resource", "mmap",
                                                 "fcntl", "select", "tempfile", "weakref", "runpy", "types", "asyncio", "concurrent", "pty", "termios",
                                                 "platform", "sysconfig", "site", "syslog"})
# numpy/pandas deserializers, writers and readers. to_numpy, to_list, to_dict and tolist stay allowed; read_* is every pandas reader.
_IO_ATTRS = frozenset({"load", "loads", "dump", "dumps", "fromfile", "tofile", "memmap", "DataSource", "lib", "save", "savez", "savez_compressed",
                       "savetxt", "loadtxt", "genfromtxt", "fromregex", "pickle", "HDFStore", "ExcelFile", "ExcelWriter", "to_pickle", "to_csv", "to_json",
                       "to_parquet", "to_hdf", "to_sql", "to_excel", "to_feather", "to_clipboard", "to_html", "to_latex", "to_markdown", "to_string",
                       "to_stata", "to_xml", "to_orc", "to_records"})
FORBIDDEN_ATTRS = FORBIDDEN_ATTRS | _IO_ATTRS
FORBIDDEN_KEYWORDS = frozenset({"allow_pickle", "converters", "engine"})
_CODING_COOKIE = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)")
FRAME_PREFIXES = ("f_", "tb_", "gi_", "cr_", "ag_", "co_")

# Locations: the git binary is looked up and run with a clean environment.
GIT_PATH = "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"
GIT_ENV_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")

# Shortcut AUC (Carbon's final run-5 ruling 1).
SHORTCUT_MAX_AUC = 0.58
SHORTCUT_BUCKETS = 256
SHORTCUT_C = 1.0
SHORTCUT_FAMILY_MAX = 0.75
_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+(?:\.\d+)?|[^\sA-Za-z0-9_]")

CHECKS = ("location", "blocklist", "generator_intact", "static_allowlist", "timeout", "child_output", "interface", "family_quota", "axes", "names_disjoint",
          "generate", "exec_errors", "executed_truth", "unclear_witness", "schema", "parses", "item_counts", "balance", "twins", "snippet_disjoint",
          "pivot_disjoint", "shortcut_auc", "shortcut_family", "written")
ITEM_CHECKS = ("schema", "parses", "item_counts", "balance", "twins", "snippet_disjoint", "pivot_disjoint")


def _load_tasks():
    spec = importlib.util.spec_from_file_location("_c2_seal_tasks", HERE / "c2_tasks.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


T = _load_tasks()


# --------------------------------------------------------------------------------------------- the fingerprint

def _code_fp(co) -> str:
    consts = tuple(("code", _code_fp(c)) if isinstance(c, types.CodeType) else ("fs", tuple(sorted(map(repr, c)))) if isinstance(c, frozenset) else repr(c)
                   for c in co.co_consts)
    return hashlib.sha256(repr((co.co_code, co.co_names, co.co_varnames, co.co_freevars, co.co_cellvars, co.co_argcount, co.co_kwonlyargcount,
                                co.co_posonlyargcount, consts)).encode("utf-8")).hexdigest()


def _fp(obj, home: str, depth: int = 0, path: tuple = ()) -> str:
    """A process-independent description of `obj` as far as it can change behaviour: code, defaults, closures, attributes, container contents (sets and
    dicts sorted). Objects of other modules are named, not walked."""
    if depth > 14:
        return "deep"
    t = type(obj)
    if obj is None or t in (bool, int, float, complex, str, bytes):
        return f"{t.__name__}:{obj!r}"
    if isinstance(obj, types.ModuleType):
        return "mod:" + obj.__name__
    if isinstance(obj, PurePath):
        return "path:" + str(obj)
    if isinstance(obj, re.Pattern):
        return f"re:{obj.pattern!r}:{obj.flags}"
    if isinstance(obj, types.CodeType):
        return "code:" + _code_fp(obj)
    if id(obj) in path:
        return "cycle"
    path = path + (id(obj),)

    def r(o):
        return _fp(o, home, depth + 1, path)
    if isinstance(obj, types.FunctionType):
        if obj.__module__ not in (home, None):
            return f"ext-fn:{obj.__module__}.{obj.__qualname__}"
        cells = tuple(c.cell_contents if c.cell_contents is not None else None for c in (obj.__closure__ or ()) if _cell_ok(c))
        return "fn:" + "|".join((_code_fp(obj.__code__), r(obj.__defaults__), r(obj.__kwdefaults__), r(cells), r(dict(vars(obj)))))
    if isinstance(obj, type):
        if obj.__module__ != home:
            return f"ext-type:{obj.__module__}.{obj.__qualname__}"
        return f"type:{obj.__qualname__}:" + r({k: v for k, v in vars(obj).items() if k not in ("__dict__", "__weakref__")})
    if isinstance(obj, (staticmethod, classmethod)):
        return "sm:" + r(obj.__func__)
    if isinstance(obj, property):
        return "prop:" + r((obj.fget, obj.fset, obj.fdel))
    if isinstance(obj, functools.partial):
        return "partial:" + r((obj.func, obj.args, obj.keywords))
    if callable(obj) and hasattr(obj, "__wrapped__") and not isinstance(obj, type):
        return "wrapped:" + r(obj.__wrapped__)
    if isinstance(obj, dict):
        return "dict{" + ",".join(sorted(r(k) + ":" + r(v) for k, v in obj.items())) + "}"
    if isinstance(obj, (list, tuple)):
        return t.__name__ + "[" + ",".join(r(x) for x in obj) + "]"
    if isinstance(obj, (set, frozenset)):
        return "set{" + ",".join(sorted(r(x) for x in obj)) + "}"
    if dataclasses.is_dataclass(obj):
        return f"dc:{t.__qualname__}:" + r({f.name: getattr(obj, f.name, None) for f in dataclasses.fields(obj)})
    return f"obj:{t.__module__}.{t.__qualname__}"


def _cell_ok(c) -> bool:
    try:
        c.cell_contents
        return True
    except ValueError:
        return False


def fingerprint(mod) -> str:
    """The SHA-256 of `_fp` over every public and private name of a module (dunder names aside)."""
    h = hashlib.sha256()
    for k in sorted(vars(mod)):
        if k.startswith("__") and k.endswith("__"):
            continue
        h.update(k.encode("utf-8") + b"=" + _fp(vars(mod)[k], mod.__name__).encode("utf-8") + b"\n")
    return h.hexdigest()


def _file_sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


FP_AT_IMPORT = fingerprint(T)
TASKS_SHA_AT_IMPORT = _file_sha(HERE / "c2_tasks.py")
SEAL_SHA_AT_IMPORT = _file_sha(SELF)


# ------------------------------------------------------------------------------------------------------- helpers

@contextlib.contextmanager
def silenced():
    """File descriptors 1 and 2 to /dev/null, sys.stdout / sys.stderr to a discarded buffer, warnings off; every Python-level buffer (sys.stdout,
    sys.stderr, sys.__stdout__, sys.__stderr__) is flushed while the descriptors still point at /dev/null, so nothing written meanwhile reaches the terminal."""
    streams = lambda: (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__)          # noqa: E731
    for s in streams():
        with contextlib.suppress(Exception):
            s.flush()
    saved = (os.dup(1), os.dup(2))
    null = os.open(os.devnull, os.O_WRONLY)
    py = (sys.stdout, sys.stderr)
    try:
        os.dup2(null, 1)
        os.dup2(null, 2)
        sys.stdout = sys.stderr = io.StringIO()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            yield
    finally:
        for s in streams():
            with contextlib.suppress(Exception):
                s.flush()
        sys.stdout, sys.stderr = py
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        for fd in (*saved, null):
            os.close(fd)


def sealed_seed(module_bytes: bytes) -> int:
    return int(hashlib.sha256(module_bytes).hexdigest()[:8], 16)


def git_says_tracked(path: str | Path) -> bool:
    """True when `git -C <nearest existing folder> rev-parse --is-inside-work-tree --is-inside-git-dir` says true for either (git run with a clean
    environment: no GIT_* variable, no system or global config); also True when git cannot be found or run (the location cannot be cleared)."""
    d = Path(path).expanduser().resolve()
    while not d.is_dir():
        d = d.parent
    git = shutil.which("git", path=GIT_PATH)
    if git is None:
        return True
    env = {"PATH": GIT_PATH, "HOME": str(d), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "LC_ALL": "C"}
    try:
        r = subprocess.run([git, "-C", str(d), "rev-parse", "--is-inside-work-tree", "--is-inside-git-dir"], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, env=env, timeout=60)
    except Exception:  # noqa: BLE001
        return True
    return "true" in r.stdout.split()


def in_git_tree(path: str | Path) -> bool:
    """True when the path could be tracked by git: a GIT_DIR / GIT_WORK_TREE / GIT_COMMON_DIR variable is set, the path or a folder above it holds a `.git`
    entry, or git itself says the nearest existing folder is inside a work tree or a git folder."""
    if any(os.environ.get(v) for v in GIT_ENV_VARS):
        return True
    p = Path(path).expanduser().resolve()
    return any((q / ".git").exists() for q in (p, *p.parents)) or git_says_tracked(p)


def blocklist_names(text: str) -> tuple[set, set]:
    """(the family names listed in sections 1-4: numbered or bulleted lines that start with a backticked name; every backticked identifier of sections 1-4)."""
    head = text.split("\n## 5.")[0]
    fams = set(re.findall(r"(?m)^(?:\d+\.|-) `([a-z][a-z0-9_]*)`", head))
    return fams, set(re.findall(r"`([A-Za-z_][A-Za-z0-9_]*)`", head))


def known_families() -> tuple[set, set]:
    """(every family and UNCLEAR kind c2_tasks.py names, every template id it has)."""
    fams = set(T.TEMPLATES) | set(T.UNCLEAR_TEMPLATES)
    for s in T.SPLITS + T.FROZEN_SPLITS:
        a, b = T.split_families(s)
        fams |= set(a) | set(b)
    ids = {t.id for tpls in T.TEMPLATES.values() for t in tpls} | {t.id for t in T.UNCLEAR_TEMPLATES.values()}
    return fams, ids


def reference_sets(cfg: dict) -> dict:
    """What every other split of the generator holds, built as `build_all` builds them (train, dev and the run-4 held-out families sharing one duplicate
    guard; the frozen run-2 set on its own): the comment-blind normalised code of every item and the pivot expressions of every pair."""
    seen: set = set()
    items = []
    for s in T.SPLITS:
        items += T.build_split(s, cfg, None, seen).items
    for s in T.FROZEN_SPLITS:
        items += T.build_split(s, cfg, None, set()).items
    return {"codes": {T._cnorm(i["code"]) for i in items}, "pivots": {T.pivot_expression(p) for p in T.pivot_lines(items)}}


def detector_cfg(cfg: dict, seed: int) -> dict:
    return {**cfg, "data": {**cfg["data"], "seed": seed}}


# ----------------------------------------------------------------------------------- static allowlist, OS sandbox

def _name_bad(n: str) -> bool:
    return n.startswith("__") or n in FORBIDDEN_NAMES or n in FORBIDDEN_MODULES


def _attr_bad(a: str) -> bool:
    """Attribute, `from X import` name, and `import X.name` segment."""
    bad = a.startswith("_") or a in FORBIDDEN_ATTRS or a.startswith(FRAME_PREFIXES)
    bad = bad or a in FORBIDDEN_NAMES
    bad = bad or a.startswith("read_")
    return bad


def _encoding_cookie_fault(src: str) -> int:
    """1 when line 1 or 2 (one leading UTF-8 BOM stripped; lines split on \\n, \\r\\n, \\r only, as CPython does) is a PEP-263 cookie naming an encoding other than utf-8, or holds a char that str.splitlines() splits on but CPython does not."""
    text = src[1:] if src.startswith("\ufeff") else src
    for line in re.split(r"\r\n|\r|\n", text)[:2]:
        if any(c in line for c in "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"):
            return 1
        m = _CODING_COOKIE.match(line)
        if m and m.group(1).lower().replace("-", "").replace("_", "") != "utf8":
            return 1
    return 0


@functools.lru_cache(maxsize=None)
def static_faults(src: str) -> int:
    """The number of nodes of `src` that break the static allowlist (module docstring); 1 when it does not parse. Pure `ast`: nothing is run.
    A PEP-263 cookie on line 1 or 2 that does not name utf-8 counts as one fault."""
    try:
        tree = ast.parse(src)
    except Exception:  # noqa: BLE001
        return 1
    bad = _encoding_cookie_fault(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                parts = a.name.split(".")
                bad += (parts[0] not in STATIC_IMPORTS or any(_attr_bad(q) for q in parts[1:]) or parts[0].startswith("_")
                        or (a.asname is not None and _name_bad(a.asname)))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level or not mod:
                bad += 1
                continue
            parts = mod.split(".")
            if mod in STATIC_FROM_ONLY:
                only, ok = STATIC_FROM_ONLY[mod], True
            else:
                only, ok = None, parts[0] in STATIC_IMPORTS and not any(_attr_bad(q) for q in parts[1:])
            for a in node.names:
                bad += (not ok or a.name == "*" or _attr_bad(a.name) or _name_bad(a.name) or (only is not None and a.name not in only)
                        or (a.asname is not None and _name_bad(a.asname)))
        elif isinstance(node, ast.Name):
            bad += _name_bad(node.id)
        elif isinstance(node, ast.Attribute):
            bad += _attr_bad(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bad += _name_bad(node.name)
        elif isinstance(node, ast.arg):
            bad += _name_bad(node.arg)
        elif isinstance(node, ast.keyword):
            bad += node.arg is not None and (node.arg.startswith("__") or node.arg in FORBIDDEN_KEYWORDS)
        elif isinstance(node, ast.Constant):
            v = node.value
            bad += (isinstance(v, str) and "__" in v) or (isinstance(v, bytes) and b"__" in v)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bad += any(_name_bad(n) for n in node.names)
        elif isinstance(node, ast.ExceptHandler):
            bad += node.name is not None and _name_bad(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)):
            bad += node.name is not None and _name_bad(node.name)
        elif isinstance(node, ast.MatchMapping):
            bad += node.rest is not None and _name_bad(node.rest)
        elif isinstance(node, ast.MatchClass):
            bad += any(_attr_bad(k) for k in node.kwd_attrs)
    return bad


def sandbox_available() -> bool:
    return os.path.isfile(SANDBOX_EXEC) and os.access(SANDBOX_EXEC, os.X_OK)


def sandbox_profile(readable: list) -> str:
    """The sandbox-exec profile of a child (SBPL; the last matching rule wins). `readable`: extra folders whose file contents the child may read (the
    module's folder, for the generation child). ValueError when a path cannot be written into the profile safely."""
    home = pwd.getpwuid(os.getuid()).pw_dir
    exe = sorted({sys.executable, os.path.realpath(sys.executable)})
    reads = sorted({os.path.realpath(str(q)) for q in (*readable, HERE, T.REPO, T.LEVEL10.parent, SELF.parent, sys.prefix, sys.base_prefix,
                                                       sys.exec_prefix, sys.base_exec_prefix)})
    denied = sorted({os.path.realpath(home), *DENIED_READ_ROOTS})
    for q in (*exe, *reads, *denied):
        if not q.startswith("/") or any(c in q for c in '"\\\n\r\t\0'):
            raise ValueError("a path the profile cannot hold")
    lit = lambda qs: " ".join(f'(literal "{q}")' for q in qs)                 # noqa: E731
    sub = lambda qs: " ".join(f'(subpath "{q}")' for q in qs)                 # noqa: E731
    return "\n".join((
        "(version 1)",
        "(allow default)",
        "(deny network*)",
        "(deny system-socket)",
        "(deny mach-lookup)",
        "(deny ipc-posix*)",
        "(deny process-fork)",
        "(deny process-exec*)",
        f"(allow process-exec* {lit(exe)})",
        "(deny process-info*)",
        "(allow process-info* (target self))",
        "(deny signal)",
        "(allow signal (target self))",
        "(deny file-write*)",
        '(allow file-write* (literal "/dev/null"))',
        f"(deny file-read-data {sub(denied)})",
        f"(allow file-read-data {sub(reads)})",
    )) + "\n"

# ------------------------------------------------------------------------------------------- frames and children

def strict_json(data: bytes):
    """json.loads that refuses duplicate keys, NaN / Infinity and anything that is not UTF-8 (ValueError)."""
    def pairs(kv):
        d = {}
        for k, v in kv:
            if k in d:
                raise ValueError("duplicate key")
            d[k] = v
        return d

    def no_constant(_x):
        raise ValueError("non-finite number")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=no_constant)
    except RecursionError:
        raise ValueError("too deep") from None


def frame_bytes(obj) -> bytes:
    data = json.dumps(obj, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return b"%016x" % len(data) + data


def read_frame(buf: bytes) -> tuple[str, bytes | None]:
    """("complete", payload) when `buf` is exactly one frame; ("partial", None) when it is a valid prefix of one; ("bad", None) otherwise."""
    if len(buf) < 16:
        return ("partial", None) if re.fullmatch(rb"[0-9a-f]*", buf) else ("bad", None)
    if not re.fullmatch(rb"[0-9a-f]{16}", buf[:16]):
        return "bad", None
    n = int(buf[:16], 16)
    if n > MAX_FRAME:
        return "bad", None
    if len(buf) < 16 + n:
        return "partial", None
    return ("complete", bytes(buf[16:])) if len(buf) == 16 + n else ("bad", None)


def run_child(request: dict, timeout: float, readable: list) -> tuple[str, bytes | None]:
    """Runs one sandboxed child (module docstring) on `request` (sent with a fresh key through the child's input pipe); returns ("ok", frame body) for an
    authenticated frame, ("timeout", None) or ("protocol", None). The child's exit code is never read."""
    key = secrets.token_bytes(32)
    try:
        profile = sandbox_profile(readable)
        payload = json.dumps({**request, "key": key.hex(), "static": bool(STATIC_CHECKS)}, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, TypeError):
        return "protocol", None
    r, w = os.pipe()
    in_r, in_w = os.pipe()
    cwd = tempfile.mkdtemp(prefix="c2seal-")
    argv = [SANDBOX_EXEC, "-p", profile, sys.executable, "-I", "-B", str(SELF), "_child"]       # (no descriptor number, role or path on the command line)
    proc, feeder = None, None
    try:
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(w, in_r), close_fds=True,
                                    cwd=cwd, env={"PATH": os.defpath}, start_new_session=True)
            LAST_CHILD_PIDS.append(proc.pid)
        finally:
            for fd in (w, in_r):
                os.close(fd)

        def feed(fd=in_w, data=payload):
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view):]
            except OSError:
                pass
            finally:
                with contextlib.suppress(OSError):
                    os.close(fd)
        feeder = threading.Thread(target=feed, daemon=True)
        feeder.start()
        buf, state, eof = bytearray(), "partial", False
        deadline = time.monotonic() + timeout
        sel = selectors.DefaultSelector()
        sel.register(r, selectors.EVENT_READ)
        while state == "partial" and not eof:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            if sel.select(min(left, 0.5)):
                chunk = os.read(r, 1 << 20)
                if not chunk:
                    eof = True
                else:
                    buf += chunk
                    state = read_frame(bytes(buf))[0]
        if state == "complete":                                    # (only the first complete frame counts; the pipe must then close, with nothing more)
            grace = time.monotonic() + CHILD_GRACE
            while not eof and time.monotonic() < grace:
                if sel.select(0.2):
                    chunk = os.read(r, 1 << 20)
                    if not chunk:
                        eof = True
                    else:
                        buf += chunk
            _kill_group(proc)
            os.set_blocking(r, False)
            with contextlib.suppress(BlockingIOError, OSError):
                while True:
                    chunk = os.read(r, 1 << 20)
                    if not chunk:
                        break
                    buf += chunk
        sel.close()
        _kill_group(proc)
        state, data = read_frame(bytes(buf))
        if state == "complete":
            body, mac = data[:-MAC_LEN], data[-MAC_LEN:]
            if len(data) > MAC_LEN and hmac.compare_digest(mac, hmac.new(key, body, hashlib.sha256).hexdigest().encode("ascii")):
                return "ok", body
            return "protocol", None
        if state == "partial" and not eof:
            return "timeout", None
        return "protocol", None
    finally:
        _kill_group(proc)
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.wait(timeout=30)
        with contextlib.suppress(OSError):
            os.close(r)
        if feeder is None:
            with contextlib.suppress(OSError):
                os.close(in_w)
        else:
            feeder.join(timeout=5)
        shutil.rmtree(cwd, ignore_errors=True)


def _kill_group(proc) -> None:
    if proc is not None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)


def _s(x, n: int = MAX_NAME) -> bool:
    return type(x) is str and len(x) <= n


def _i(x) -> bool:
    return type(x) is int and 0 <= x <= 10 ** 9


def parse_gen(data: bytes, max_items: int):
    """The generation frame as a dict, or None when any key, type or size is not the fixed shape."""
    try:
        g = strict_json(data)
    except Exception:  # noqa: BLE001
        return None
    if type(g) is not dict or set(g) != GEN_KEYS or g["v"] != 1 or type(g["v"]) is not int or g["role"] != "gen":
        return None
    if not all(_s(g[k], 64) and re.fullmatch(r"[0-9a-f]{64}", g[k]) for k in ("fingerprint", "main_sha")):
        return None
    if not all(_i(g[k]) for k in ("interface_errors", "static_violations", "make_errors", "exec_errors", "disagreements")):
        return None
    for k in ("leak", "unclear"):
        t = g[k]
        if type(t) is not dict or len(t) > MAX_FAMILIES or not all(_s(f) and type(v) is list and len(v) <= MAX_TEMPLATES and all(_s(i) for i in v)
                                                                    for f, v in t.items()):
            return None
    if type(g["axes"]) is not dict or len(g["axes"]) > MAX_FAMILIES or not all(_s(k) and _s(v) for k, v in g["axes"].items()):
        return None
    if type(g["unfilled"]) is not list or len(g["unfilled"]) > 2 * MAX_FAMILIES or not all(_s(f) for f in g["unfilled"]):
        return None
    if type(g["items"]) is not list or len(g["items"]) > max_items:
        return None
    return g


def parse_exec(data: bytes, expected: list[int]):
    """The verdicts of an execution frame (a list with one row per item, each row as long as `expected` says), or None."""
    try:
        e = strict_json(data)
    except Exception:  # noqa: BLE001
        return None
    if type(e) is not dict or set(e) != EXEC_KEYS or type(e["v"]) is not int or e["v"] != 1 or e["role"] != "exec" or not _i(e["tampered"]):
        return None
    if not all(_s(e[k], 64) and re.fullmatch(r"[0-9a-f]{64}", e[k]) for k in ("fingerprint", "main_sha")):
        return None
    v = e["verdicts"]
    if type(v) is not list or len(v) != len(expected) or not all(type(row) is list and len(row) == n and all(type(x) is str and x in VERDICTS for x in row)
                                                                 for row, n in zip(v, expected)):
        return None
    return e


def interface_faults(g: dict) -> int:
    """The parent's own check of the names the generation child declared (it never trusts the child's count alone)."""
    leak, unclear, axes = g["leak"], g["unclear"], g["axes"]
    bad = (not leak) + (not unclear) + len(set(leak) & set(unclear))
    ids = Counter()
    for table in (leak, unclear):
        for fam, tids in table.items():
            bad += (type(fam) is not str or not T._FAMILY_NAME.fullmatch(fam)) + (not tids)
            for i in tids:
                ids[i] += 1
                bad += type(i) is not str or not i.startswith(fam + "/") or len(i) == len(fam) + 1
    bad += sum(n > 1 for n in ids.values())
    bad += (set(axes) != set(leak)) + sum(type(v) is not str or v not in T.AXIS_TAGS for v in axes.values())
    return bad


# ------------------------------------------------------------------------------------------------- item checks

def _schema_ok(it, leak: set, unclear: set) -> bool:
    if type(it) is not dict:
        return False
    truth = it.get("truth")
    allowed = ITEM_KEYS | (UNCLEAR_EXTRA_KEYS if truth == "UNCLEAR" else frozenset())
    if not ITEM_KEYS <= set(it) or not set(it) <= allowed:
        return False
    paired = truth in ("LEAK", "CLEAN")
    meta = it["meta"]
    return (_s(it["id"]) and bool(it["id"]) and it["split"] == "heldout" and _s(it["template"]) and _s(truth) and truth in T.TRUTHS
            and _s(it["code"], MAX_CODE) and _s(it["question"], MAX_CODE + 100) and it["question"] == T.question_text(it["code"])
            and _s(it["family"]) and (it["family"] in leak if paired else it["family"] in unclear)
            and (type(it["pair"]) is int and _s(it["twin"]) if paired else it["pair"] is None and it["twin"] is None)
            and (_s(it["leaky_line"], MAX_CODE) if truth == "LEAK" else it["leaky_line"] is None)
            and (_s(it["twin_line"], MAX_CODE) if paired else it["twin_line"] is None)
            and type(it["decoy"]) is bool and _s(it["detector"]) and it["detector"] in T.TEMPLATE_KINDS and type(meta) is dict
            and type(it["stat"]) in (int, float)
            and (paired or (type(meta.get("completions")) is list and 2 <= len(meta["completions"]) <= 16 and all(type(c) is dict for c in meta["completions"])
                            and _s(it.get("unclear_reason"), 1000))))


def _parses(code) -> bool:
    try:
        ast.parse(code)
        return True
    except Exception:  # noqa: BLE001 - SyntaxError, ValueError (a NUL byte), TypeError (not text)
        return False


def _twin_fault(leak_item: dict, by_id: dict) -> bool:
    tw = by_id.get(leak_item.get("twin"))
    if (tw is None or tw.get("truth") != "CLEAN" or tw.get("twin") != leak_item["id"] or tw.get("pair") != leak_item.get("pair")
            or tw.get("family") != leak_item.get("family") or tw.get("template") != leak_item.get("template")):
        return True
    a, b = str(leak_item.get("code")).splitlines(), str(tw.get("code")).splitlines()
    if len(a) != len(b):
        return True
    diff = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
    return (len(diff) != 1 or a[diff[0]].strip() != leak_item.get("leaky_line") or b[diff[0]].strip() != leak_item.get("twin_line")
            or tw.get("twin_line") != leak_item.get("leaky_line") or tw.get("leaky_line") is not None)


def check_items(items: list, leak: set, unclear: set, reference: dict) -> dict:
    """{check: (passed, n)} for the checks that read only the written items: schema, parses, item_counts, balance, twins, snippet_disjoint, pivot_disjoint.
    `leak` / `unclear` are the declared family names; `reference` is `reference_sets(...)`."""
    res = {}
    good = [it for it in items if _schema_ok(it, leak, unclear)]
    ids = Counter(it.get("id") for it in items if type(it) is dict and type(it.get("id")) is str)
    bad_schema = len(items) - len(good) + sum(n - 1 for n in ids.values() if n > 1)
    res["schema"] = (bad_schema == 0, bad_schema or len(items))
    bad = sum(not (type(it) is dict and _parses(it.get("code"))) for it in items)
    res["parses"] = (bad == 0, bad or len(items))
    per = {f: Counter(it.get("truth") for it in items if type(it) is dict and it.get("family") == f) for f in leak | unclear}
    bad = (sum(per[f] != Counter({"LEAK": PAIRS_PER_FAMILY, "CLEAN": PAIRS_PER_FAMILY}) for f in leak)
           + sum(per[f] != Counter({"UNCLEAR": ITEMS_PER_UNCLEAR}) for f in unclear) + (len(items) - len(good)))
    res["item_counts"] = (bad == 0, bad or len(leak | unclear))
    bad = sum(per[f]["LEAK"] != per[f]["CLEAN"] or per[f]["LEAK"] == 0 or per[f]["UNCLEAR"] > 0 for f in leak) + sum(set(per[f]) - {"UNCLEAR"} != set() for f in unclear)
    res["balance"] = (bad == 0, bad or len(leak | unclear))
    by_id = {it["id"]: it for it in good}
    leaks = [it for it in good if it["truth"] == "LEAK"]
    bad = sum(_twin_fault(it, by_id) for it in leaks)
    claimed = Counter(it["twin"] for it in leaks)
    bad += sum(claimed[it["id"]] != 1 for it in good if it["truth"] == "CLEAN")
    res["twins"] = (bad == 0, bad or len(leaks))
    bad = sum(type(it) is dict and type(it.get("code")) is str and T._cnorm(it["code"]) in reference["codes"] for it in items)
    res["snippet_disjoint"] = (bad == 0, bad or len(items))
    pivots = {T.pivot_expression(p) for p in T.pivot_lines(good)}
    bad = len(pivots & reference["pivots"])
    res["pivot_disjoint"] = (bad == 0, bad or len(pivots))
    return res


def truth_faults(items: list, a: list, b: list) -> int:
    """Items whose executed verdicts disagree with their truth: a LEAK / CLEAN item whose verdict in either execution child is not its truth; an UNCLEAR
    item whose completions do not give both LEAK and CLEAN in either child (the generator's own rule, `executed_unclear`)."""
    bad = 0
    for it, ra, rb in zip(items, a, b):
        if it["truth"] == "UNCLEAR":
            bad += not ({"LEAK", "CLEAN"} <= set(ra) and {"LEAK", "CLEAN"} <= set(rb))
        else:
            bad += ra != [it["truth"]] or rb != [it["truth"]]
    return bad


def witness_faults(items: list, a: list, b: list) -> int:
    """UNCLEAR items without a deterministic dual witness: every completion must give the same verdict in both execution children (no ERROR), and at least
    one completion must give LEAK in both and at least one CLEAN in both (binding A -> LEAK, binding B -> CLEAN)."""
    bad = 0
    for it, ra, rb in zip(items, a, b):
        if it["truth"] != "UNCLEAR":
            continue
        same = ra == rb and "ERROR" not in ra
        bad += not (same and any(x == y == "LEAK" for x, y in zip(ra, rb)) and any(x == y == "CLEAN" for x, y in zip(ra, rb)))
    return bad


def surface_features(code: str) -> list:
    """[character length, line count, 256 hashed token-unigram counts] of a snippet."""
    v = [0.0] * (2 + SHORTCUT_BUCKETS)
    v[0], v[1] = float(len(code)), float(len(code.splitlines()))
    for tok in _TOKEN.findall(code):
        v[2 + int.from_bytes(hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest(), "big") % SHORTCUT_BUCKETS] += 1.0
    return v


def shortcut_auc(items: list) -> float | None:
    """The pooled out-of-fold AUC of a leave-one-leak-family-out logistic regression on `surface_features` (LEAK = 1), or None when it cannot be fitted
    (fewer than two families, or a training fold of one class)."""
    import numpy as np
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score
    pairs = [it for it in items if it["truth"] in ("LEAK", "CLEAN")]
    fams = sorted({it["family"] for it in pairs})
    if len(fams) < 2:
        return None
    X = np.array([surface_features(it["code"]) for it in pairs])
    y = np.array([it["truth"] == "LEAK" for it in pairs], dtype=int)
    fam = np.array([it["family"] for it in pairs])
    scores = np.zeros(len(pairs))
    for f in fams:
        te = fam == f
        tr = ~te
        if len(set(y[tr])) < 2:
            return None
        mu, sd = X[tr].mean(axis=0), X[tr].std(axis=0)
        sd[sd == 0] = 1.0
        clf = LogisticRegression(C=SHORTCUT_C, max_iter=5000, random_state=0).fit((X[tr] - mu) / sd, y[tr])
        scores[te] = clf.decision_function((X[te] - mu) / sd)
    if len(set(y)) < 2:
        return None
    return float(roc_auc_score(y, scores))


def shortcut_family_faults(items: list) -> tuple[int, int]:
    """(the leak families where LEAK vs CLEAN is told apart by character length alone or by token count alone: an in-family AUC outside [0.25, 0.75],
    plus one when the pooled set of every leak family is told apart the same way, the number of leak families). A family without both labels counts as over."""
    from sklearn.metrics import roc_auc_score
    pairs = [it for it in items if it["truth"] in ("LEAK", "CLEAN")]
    fams = sorted({it["family"] for it in pairs})
    over = 0
    for f in fams:
        sub = [it for it in pairs if it["family"] == f]
        y = [it["truth"] == "LEAK" for it in sub]
        if len(set(y)) < 2:
            over += 1
            continue
        for score in ([len(it["code"]) for it in sub], [len(_TOKEN.findall(it["code"])) for it in sub]):
            auc = float(roc_auc_score(y, score))
            if max(auc, 1.0 - auc) > SHORTCUT_FAMILY_MAX:
                over += 1
                break
    if len({it["truth"] for it in pairs}) >= 2:
        for score in ([len(it["code"]) for it in pairs], [len(_TOKEN.findall(it["code"])) for it in pairs]):
            auc = float(roc_auc_score([it["truth"] == "LEAK" for it in pairs], score))
            if max(auc, 1.0 - auc) > SHORTCUT_FAMILY_MAX:
                over += 1
                break
    return over, len(fams)


# -------------------------------------------------------------------------------------------------------- check

def location_faults(module: str, out: str) -> int:
    bad = 0
    for p in (module, out):
        try:
            bad += in_git_tree(p)
        except Exception:  # noqa: BLE001
            bad += 1
    return bad


def run_check(module: str, blocklist: str, out: str, cfg: dict | None = None, reference: dict | None = None) -> tuple[dict, str | None]:
    """({check: (passed, n)}, the sha256 of the written file or None). Nothing of the module runs in this process. `cfg` (default c2_config.json) and
    `reference` (default `reference_sets(cfg)`) are for tests only; the command line has neither."""
    res: dict = {}
    cfg = cfg or T.load_config()
    bad = location_faults(module, out)
    try:
        src = Path(module).read_bytes()
        module_real = os.path.realpath(module)
        out_real = os.path.realpath(os.path.expanduser(str(out)))          # (from here on the resolved path; `write_heldout` refuses any symlink in it)
    except Exception:  # noqa: BLE001
        src = None
        bad += 1
    res["location"] = (bad == 0, bad or 2)

    try:
        text = Path(blocklist).read_text(encoding="utf-8")
        fams, blocked = blocklist_names(text)
        bad = (hashlib.sha256(text.encode("utf-8")).hexdigest() != BLOCKLIST_SHA256) + (len(fams) != BLOCKLIST_FAMILIES)
        res["blocklist"] = (bad == 0, bad or len(fams))
        blocked |= fams
    except Exception:  # noqa: BLE001
        res["blocklist"] = (False, 1)
        blocked = set()
    if src is None or not res["location"][0]:
        return _not_run(res), None                     # (a module inside a git tree is never run)

    intact = (fingerprint(T) != FP_AT_IMPORT) + (_file_sha(HERE / "c2_tasks.py") != TASKS_SHA_AT_IMPORT) + (_file_sha(SELF) != SEAL_SHA_AT_IMPORT)
    res["generator_intact"] = (intact == 0, intact or 3)
    if intact:
        return _not_run(res), None
    try:
        module_text = src.decode("utf-8")
    except UnicodeDecodeError:
        module_text = None
    bad = 1 if module_text is None else static_faults(module_text) if STATIC_CHECKS else 0
    res["static_allowlist"] = (bad == 0, bad or 1)
    if bad:
        return _not_run(res), None                     # (a module that breaks the allowlist is never run)
    ref = reference if reference is not None else reference_sets(cfg)      # (before any child starts)
    if not sandbox_available():
        res["child_output"] = (False, 1)
        return _not_run(res), None
    try:
        ensure_out_dir(out_real)                       # (made here, by this process, before any child runs)
    except Exception:  # noqa: BLE001
        res["location"] = (False, 1)
        return _not_run(res), None

    sha = hashlib.sha256(src).hexdigest()
    seed = sealed_seed(src)
    max_items = MAX_FAMILIES * (2 * PAIRS_PER_FAMILY + ITEMS_PER_UNCLEAR)
    status, data = run_child({"role": "gen", "module": module_real, "sha": sha, "pairs": PAIRS_PER_FAMILY, "unclear": ITEMS_PER_UNCLEAR},
                             CHILD_TIMEOUT_GEN, [os.path.dirname(module_real)])
    if status == "timeout":
        res["timeout"] = (False, 1)
        return _not_run(res), None
    g = parse_gen(data, max_items) if status == "ok" else None
    if g is None:
        res["timeout"] = (True, 1)
        res["child_output"] = (False, 1)
        return _not_run(res), None
    res["timeout"], res["child_output"] = (True, 1), (True, 1)
    items = g["items"]
    bad = g["static_violations"] + (sum(not (type(it) is dict and type(it.get("code")) is str) or static_faults(it["code"]) > 0 for it in items)
                                    if STATIC_CHECKS else 0)
    res["static_allowlist"] = (bad == 0, bad or 1 + len(items))
    if bad:
        return _not_run(res), None                     # (no execution child is started)

    errs = g["interface_errors"] + (interface_faults(g) if not g["interface_errors"] else 0)
    if errs:
        res["interface"] = (False, errs)
        return _not_run(res), None
    leak, unclear, axes = g["leak"], g["unclear"], g["axes"]
    names = set(leak) | set(unclear)
    res["interface"] = (True, len(names))
    bad = abs(len(leak) - LEAK_FAMILY_COUNT) + abs(len(unclear) - UNCLEAR_FAMILY_COUNT)
    res["family_quota"] = (bad == 0, bad or len(names))
    have = Counter(axes.values())
    bad = sum(abs(have[a] - n) for a, n in AXIS_QUOTA.items())
    res["axes"] = (bad == 0, bad or len(axes))
    known, known_ids = known_families()
    tids = {i for table in (leak, unclear) for v in table.values() for i in v}
    bad = len(names & (blocked | known)) + len(tids & known_ids)
    res["names_disjoint"] = (bad == 0, bad or len(names) + len(tids))
    unfilled = set(g["unfilled"])
    res["generate"] = (not unfilled, len(unfilled) or len(names))
    bad = g["make_errors"] + g["exec_errors"]
    res["exec_errors"] = (bad == 0, bad or len(items))

    good = [it for it in items if _schema_ok(it, set(leak), set(unclear))]
    request = {"role": "exec", "seed": seed, "items": [{"detector": it["detector"], "code": it["code"], "meta": it["meta"], "truth": it["truth"]} for it in good]}
    expected = [len(it["meta"]["completions"]) if it["truth"] == "UNCLEAR" else 1 for it in good]
    outs: list = [None, None]

    def go(k):
        outs[k] = run_child(request, CHILD_TIMEOUT_EXEC, [])
    threads = [threading.Thread(target=go, args=(k,)) for k in (0, 1)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    timeouts = sum(o[0] == "timeout" for o in outs)
    res["timeout"] = (timeouts == 0, timeouts or 3)
    if timeouts:
        return _not_run(res), None
    ex = [parse_exec(o[1], expected) if o[0] == "ok" else None for o in outs]
    bad = sum(e is None for e in ex)
    res["child_output"] = (bad == 0, bad or 3)
    if bad:
        return _not_run(res), None
    frames = (g, ex[0], ex[1])
    intact = sum(f["fingerprint"] != FP_AT_IMPORT for f in frames) + ex[0]["tampered"] + ex[1]["tampered"]
    intact += sum(f["main_sha"] != SEAL_SHA_AT_IMPORT for f in frames)                # (each child's own c2_seal.py, hashed before anything ran in it)
    intact += (fingerprint(T) != FP_AT_IMPORT) + (_file_sha(HERE / "c2_tasks.py") != TASKS_SHA_AT_IMPORT) + (_file_sha(SELF) != SEAL_SHA_AT_IMPORT)
    res["generator_intact"] = (intact == 0, intact or 11)
    a, b = ex[0]["verdicts"], ex[1]["verdicts"]
    bad = g["disagreements"] + truth_faults(good, a, b)
    res["executed_truth"] = (bad == 0, bad or len(items))
    bad = witness_faults(good, a, b)
    n_unclear = sum(it["truth"] == "UNCLEAR" for it in good)
    res["unclear_witness"] = (bad == 0 and n_unclear > 0, bad or n_unclear)
    try:
        res.update(check_items(items, set(leak), set(unclear), ref))
    except Exception:  # noqa: BLE001
        return _not_run(res), None
    try:
        auc = shortcut_auc(good)
    except Exception:  # noqa: BLE001
        auc = None
    res["shortcut_auc"] = (False, 0) if auc is None else (auc <= SHORTCUT_MAX_AUC, int(round(auc * 1000)))
    try:
        over, n_fams = shortcut_family_faults(good)
        res["shortcut_family"] = (over == 0 and n_fams > 0, over or n_fams)
    except Exception:  # noqa: BLE001
        res["shortcut_family"] = (False, 1)
    if not all(ok for ok, _ in res.values()):
        return _not_run(res), None
    try:
        digest = write_heldout(out_real, T._jsonl(items))
    except Exception:  # noqa: BLE001
        res["written"] = (False, 1)
        return _not_run(res), None
    res["written"] = (True, 1)
    return _not_run(res), digest


def _not_run(res: dict) -> dict:
    return {c: res.get(c, (False, 0)) for c in CHECKS}


def write_all(fd: int, data: bytes, writer=os.write) -> None:
    """Writes every byte of `data` (a short write is continued; a write of 0 bytes is an OSError)."""
    view = memoryview(data)
    while view:
        n = writer(fd, view)
        if not n or n < 0:
            raise OSError("short write")
        view = view[n:]


def _components(path: str) -> list[str]:
    parts, q = [], os.path.abspath(path)
    while True:
        parts.append(q)
        up = os.path.dirname(q)
        if up == q:
            return parts[::-1]
        q = up


def ensure_out_dir(path: str) -> None:
    """Makes the folder `path` (absolute; mode 0700) and every missing folder above it, refusing any path component that is a symlink or not a folder
    (lstat, component by component, from /)."""
    for q in _components(path):
        try:
            st = os.lstat(q)
        except FileNotFoundError:
            os.mkdir(q, 0o700)
            st = os.lstat(q)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise OSError("a path component is a symlink or not a folder")
    os.chmod(path, 0o700, follow_symlinks=False)


def _read_at(dfd: int, name: str) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
    try:
        chunks = []
        while True:
            c = os.read(fd, 1 << 20)
            if not c:
                return b"".join(chunks)
            chunks.append(c)
    finally:
        os.close(fd)


def write_heldout(out: str | Path, text: str, writer=os.write) -> str:
    """Writes `text` to <out>/heldout_run5.jsonl and returns the sha256 of the bytes read back from it. `out` is used as given (absolute, no symlink
    resolved): every component is lstat-ed and a symlink refuses; git is asked again right before writing; the folder is opened O_NOFOLLOW and used
    through its descriptor; the temporary file is created O_CREAT|O_EXCL|O_NOFOLLOW (0600), written in full, synced, read back and compared, moved into
    place within the same folder descriptor, and the result is checked again (same inode, not a symlink, same bytes, the folder still the one opened).
    The temporary file is removed on any failure, and so is the final file when a check after the move fails. `writer` is for tests."""
    d = os.path.abspath(str(out))
    ensure_out_dir(d)
    if in_git_tree(d):
        raise OSError("the folder is trackable by git")
    data = text.encode("utf-8")
    dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    tmp, moved = None, False
    try:
        dst = os.fstat(dfd)
        if (os.lstat(d).st_ino, os.lstat(d).st_dev) != (dst.st_ino, dst.st_dev):
            raise OSError("the folder changed")
        tmp = f".{OUT_NAME}.{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
        try:
            os.fchmod(fd, 0o600)
            write_all(fd, data, writer)
            os.fsync(fd)
            ino = os.fstat(fd).st_ino
        finally:
            os.close(fd)
        if _read_at(dfd, tmp) != data:
            raise OSError("the file read back is not what was written")
        os.replace(tmp, OUT_NAME, src_dir_fd=dfd, dst_dir_fd=dfd)
        moved, tmp = True, None
        st = os.stat(OUT_NAME, dir_fd=dfd, follow_symlinks=False)
        disk = _read_at(dfd, OUT_NAME)
        if not stat.S_ISREG(st.st_mode) or st.st_ino != ino or disk != data:
            raise OSError("the file read back is not what was written")
        ensure_out_dir(d)
        if (os.lstat(d).st_ino, os.lstat(d).st_dev) != (dst.st_ino, dst.st_dev) or in_git_tree(d):
            raise OSError("the folder changed")
        os.fsync(dfd)
        return hashlib.sha256(disk).hexdigest()
    except BaseException:
        for name in (tmp, OUT_NAME if moved else None):
            if name is not None:
                with contextlib.suppress(OSError):
                    os.unlink(name, dir_fd=dfd)
        raise
    finally:
        os.close(dfd)


def pin(out: str | Path) -> tuple[str, int]:
    data = (Path(out) / OUT_NAME).read_bytes()
    return hashlib.sha256(data).hexdigest(), sum(1 for line in data.decode("utf-8").splitlines() if line.strip())


# ------------------------------------------------------------------------------------------------------ children
#
# A child runs only under the sandbox profile. It finds its two pipes itself (no number is on its command line), reads the whole request and closes the
# input pipe before anything of the module or of a snippet runs, hashes its own c2_seal.py, then works, then sends one frame authenticated with the
# request's key. What keeps a snippet from forging that frame is the static allowlist (no os, sys, io, open, frames, dunders, getattr...: no way to
# reach a descriptor or the key) and the profile (nothing else to write to, no process to start); the key makes a frame written by anything that did
# not get it worthless.

def _child_pipes() -> tuple[int, int]:
    """(the one inherited read-only pipe, the one inherited write-only pipe); exits when there is not exactly one of each."""
    soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    limit = 10240 if soft == resource.RLIM_INFINITY else min(soft, 10240)
    rd, wr = [], []
    for fd in range(3, limit):
        try:
            st = os.fstat(fd)
        except OSError:
            continue
        if stat.S_ISFIFO(st.st_mode):
            mode = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
            (rd if mode == os.O_RDONLY else wr if mode == os.O_WRONLY else []).append(fd)
    if len(rd) != 1 or len(wr) != 1:
        os._exit(3)
    return rd[0], wr[0]


def _send_frame(fd: int, key: bytes, obj) -> None:
    body = json.dumps(obj, separators=(",", ":"), allow_nan=False).encode("utf-8")
    mac = hmac.new(key, body, hashlib.sha256).hexdigest().encode("ascii")
    try:
        write_all(fd, b"%016x" % (len(body) + MAC_LEN) + body + mac)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _child_fp() -> str:
    main = sys.modules.get("__main__")
    return fingerprint(T) + (fingerprint(main) if isinstance(main, types.ModuleType) else "")


def child_gen(req: dict, static: bool) -> dict:
    """In the generation child: load the module (from the bytes whose sha256 the parent sent), check its interface, draw the split; a snippet that breaks
    the static allowlist is counted and never executed."""
    frame = {"v": 1, "role": "gen", "fingerprint": fingerprint(T), "main_sha": "0" * 64, "interface_errors": 0, "static_violations": 0, "leak": {},
             "unclear": {}, "axes": {}, "unfilled": [], "make_errors": 0, "exec_errors": 0, "disagreements": 0, "items": []}
    try:
        module, pairs, unclear_n = req["module"], int(req["pairs"]), int(req["unclear"])
        src = Path(module).read_bytes()
        if hashlib.sha256(src).hexdigest() != req["sha"] or (static and static_faults(src.decode("utf-8"))):
            frame["interface_errors"] = 1
            return frame
        mod = T.load_template_module(module, src)
        errs = T.template_module_errors(mod)
    except BaseException:  # noqa: BLE001
        frame["interface_errors"] = 1
        return frame
    if errs:
        frame["interface_errors"] = len(errs)
        return frame
    leak, unclear = dict(mod.LEAK_FAMILIES), dict(mod.UNCLEAR_FAMILIES)
    frame["leak"] = {f: [t.id for t in v] for f, v in leak.items()}
    frame["unclear"] = {f: [t.id for t in v] for f, v in unclear.items()}
    frame["axes"] = dict(mod.AXES)
    seed = sealed_seed(src)
    cfg = T.load_config()
    refused = [0]

    def guarded(kind, code, meta, tcfg):
        if static and static_faults(code):
            refused[0] += 1
            raise T.ExecError("static allowlist")
        return T.executed_truth(kind, code, meta, tcfg)
    try:
        b = T.build_template_split(leak, unclear, {f: pairs for f in leak}, {u: unclear_n for u in unclear}, cfg, seed, detector_cfg=detector_cfg(cfg, seed),
                                   truth_fn=guarded)
    except BaseException:  # noqa: BLE001
        frame["unfilled"] = list(leak) + list(unclear)
        frame["static_violations"] = refused[0]
        return frame
    frame["static_violations"] = refused[0]
    frame["unfilled"] = list(b.unfilled)
    frame["make_errors"] = b.dropped["make_error"]
    frame["exec_errors"] = b.dropped["exec_error"]
    frame["disagreements"] = sum(b.dropped[k] for k in ("leaky_twin_executes_clean", "clean_twin_executes_leaky", "unclear_completions_agree"))
    frame["items"] = b.items
    return frame


def child_exec(req: dict, static: bool) -> dict:
    """In an execution child: execute every item received (each completion of an UNCLEAR item), fingerprinting the generator after each item. A snippet
    that breaks the static allowlist is not executed (ERROR); the parent never sends one."""
    tcfg = detector_cfg(T.load_config(), int(req["seed"]))
    fp, start = fingerprint(T), _child_fp()
    tampered, verdicts = 0, []
    for it in req["items"]:
        metas = it["meta"]["completions"] if it["truth"] == "UNCLEAR" else [it["meta"]]
        row = []
        for m in metas:
            if static and static_faults(it["code"]):
                row.append("ERROR")
                continue
            try:
                row.append(T.executed_truth(it["detector"], it["code"], m, tcfg)[0])
            except BaseException:  # noqa: BLE001
                row.append("ERROR")
        verdicts.append(row)
        tampered += _child_fp() != start
    return {"v": 1, "role": "exec", "fingerprint": fp, "main_sha": "0" * 64, "tampered": tampered, "verdicts": verdicts}


def child_main() -> None:
    try:
        in_fd, out_fd = _child_pipes()
        chunks = []
        while True:
            c = os.read(in_fd, 1 << 20)
            if not c:
                break
            chunks.append(c)
        os.close(in_fd)
        req = json.loads(b"".join(chunks).decode("utf-8"))
        key = bytes.fromhex(req.pop("key"))
        static = req.pop("static") is not False
        main_sha = _file_sha(SELF)                     # (before anything of the module or a snippet runs here)
    except BaseException:  # noqa: BLE001
        os._exit(3)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        frame = child_gen(req, static) if req.get("role") == "gen" else child_exec(req, static)
    frame["main_sha"] = main_sha
    _send_frame(out_fd, key, frame)
    os._exit(0)                                        # (no exit hook or finaliser of the module runs after the frame)


# --------------------------------------------------------------------------------------------------------- main

def _emit(lines: list[str]) -> None:
    sys.stdout.write("".join(line + "\n" for line in lines))
    sys.stdout.flush()


def main(argv: list[str] | None = None, *, cfg: dict | None = None, reference: dict | None = None) -> int:
    """The command line. `cfg` and `reference` are for tests only (see `run_check`)."""
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["_child"]:
        child_main()
        return 0
    try:
        ap = argparse.ArgumentParser(description="C2 run 5 sealed held-out linter (prints only PASS/FAIL counts and a sha256)")
        sub = ap.add_subparsers(dest="cmd", required=True)
        c = sub.add_parser("check")
        c.add_argument("--module", required=True)
        c.add_argument("--blocklist", required=True)
        c.add_argument("--out", required=True)
        p = sub.add_parser("pin")
        p.add_argument("--out", required=True)
        args = ap.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        if args.cmd == "pin":
            try:
                sha, n = pin(args.out)
            except Exception:  # noqa: BLE001
                _emit(["FAIL pin 0"])
                return 1
            _emit([f"sha256 {sha}", f"items {n}"])
            return 0
        with silenced():
            try:
                res, sha = run_check(args.module, args.blocklist, args.out, cfg, reference)
            except BaseException:  # noqa: BLE001
                res, sha = {}, None
        res = _not_run(res)
        _emit([f"{'PASS' if ok else 'FAIL'} {name} {int(n)}" for name, (ok, n) in res.items()] + [f"sha256 {sha or 'none'}"])
        return 0 if sha and all(ok for ok, _ in res.values()) else 1
    except BaseException:  # noqa: BLE001 - nothing of an unexpected failure is printed but this line
        with contextlib.suppress(BaseException):
            _emit(["FAIL internal 1"])
        return 2


if __name__ == "__main__":
    sys.exit(main())
