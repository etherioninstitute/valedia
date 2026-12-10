"""C2 run 5: the sealed held-out linter. It draws the held-out set from a template module that lives OUTSIDE git, checks it, writes it, and prints
nothing that could carry a held-out family name, template name, id, snippet or line.

    python -I c2_seal.py check --module <template module .py> --blocklist <RUN5_BLOCKLIST.md> --out <dir>
    python -I c2_seal.py pin --out <dir>

`check` prints one line per check, `PASS <check> <n>` (n: the units it examined) or `FAIL <check> <n>` (n: the units that failed it; 0: the check could
not run because an earlier one failed), then `sha256 <hex>` of <dir>/heldout_run5.jsonl, or `sha256 none` when any check failed (the file is then not
written, and a file already there is left as it was). Exit 0 only when every check passes. `pin` prints `sha256 <hex>` and `items <n>` of that file and
writes nothing.

Seed rule: S = int(sha256(module file bytes)[0:8], 16). S seeds every random stream of the draw (`c2/sealed5/<S>/<family>`, the shuffle) and the detectors'
synthetic frames (the `data.seed` of c2_config.json is replaced by S; every other `data` constant is c2_config.json's). The same module bytes and the same
generator therefore give the same file; any edit of the module draws again.

Nothing the module or a snippet writes reaches the terminal: file descriptors 1 and 2 point at /dev/null and warnings are off while the module is loaded,
the set is drawn and the checks run, and every exception is mapped to a FAIL count.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import importlib.util
import io
import os
import re
import sys
import warnings
from collections import Counter
from pathlib import Path

sys.dont_write_bytecode = True                         # (under `python -I` the environment's PYTHONDONTWRITEBYTECODE is ignored: no .pyc beside any file this loads)

HERE = Path(__file__).resolve().parent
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

CHECKS = ("location", "blocklist", "interface", "family_quota", "axes", "names_disjoint", "generate", "exec_errors", "executed_truth", "generator_intact",
          "schema", "parses", "item_counts", "balance", "twins", "snippet_disjoint", "pivot_disjoint")
ITEM_CHECKS = ("schema", "parses", "item_counts", "balance", "twins", "snippet_disjoint", "pivot_disjoint")


def _load_tasks():
    spec = importlib.util.spec_from_file_location("_c2_seal_tasks", HERE / "c2_tasks.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


T = _load_tasks()


# ------------------------------------------------------------------------------------------------------- helpers

@contextlib.contextmanager
def silenced():
    """File descriptors 1 and 2 to /dev/null, sys.stdout / sys.stderr to a discarded buffer, warnings off; all restored after."""
    for s in (sys.stdout, sys.stderr):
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
        sys.stdout, sys.stderr = py
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        for fd in (*saved, null):
            os.close(fd)


def sealed_seed(module_bytes: bytes) -> int:
    return int(hashlib.sha256(module_bytes).hexdigest()[:8], 16)


def in_git_tree(path: str | Path) -> bool:
    """True when the path or a folder above it holds a `.git` entry (a sealed module or held-out file there could be committed)."""
    p = Path(path).expanduser().resolve()
    return any((q / ".git").exists() for q in (p, *p.parents))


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


def _module_state() -> dict:
    return {k: id(v) for k, v in vars(T).items()}


# ------------------------------------------------------------------------------------------------- item checks

def _schema_ok(it, leak: set, unclear: set) -> bool:
    if not isinstance(it, dict):
        return False
    truth = it.get("truth")
    allowed = ITEM_KEYS | (UNCLEAR_EXTRA_KEYS if truth == "UNCLEAR" else frozenset())
    if not ITEM_KEYS <= set(it) or not set(it) <= allowed:
        return False
    paired = truth in ("LEAK", "CLEAN")
    return (isinstance(it["id"], str) and bool(it["id"]) and it["split"] == "heldout" and isinstance(it["template"], str)
            and truth in T.TRUTHS and isinstance(it["code"], str) and it["question"] == T.question_text(it["code"])
            and (it["family"] in leak if paired else it["family"] in unclear)
            and (type(it["pair"]) is int and isinstance(it["twin"], str) if paired else it["pair"] is None and it["twin"] is None)
            and (isinstance(it["leaky_line"], str) if truth == "LEAK" else it["leaky_line"] is None)
            and (isinstance(it["twin_line"], str) if paired else it["twin_line"] is None)
            and type(it["decoy"]) is bool and it["detector"] in T.TEMPLATE_KINDS and isinstance(it["meta"], dict)
            and type(it["stat"]) in (int, float))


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
    ids = Counter(it.get("id") for it in items if isinstance(it, dict))
    bad_schema = len(items) - len(good) + sum(n - 1 for n in ids.values() if n > 1)
    res["schema"] = (bad_schema == 0, bad_schema or len(items))
    bad = sum(not (isinstance(it, dict) and _parses(it.get("code"))) for it in items)
    res["parses"] = (bad == 0, bad or len(items))
    per = {f: Counter(it.get("truth") for it in items if isinstance(it, dict) and it.get("family") == f) for f in leak | unclear}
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
    bad = sum(isinstance(it, dict) and isinstance(it.get("code"), str) and T._cnorm(it["code"]) in reference["codes"] for it in items)
    res["snippet_disjoint"] = (bad == 0, bad or len(items))
    pivots = {T.pivot_expression(p) for p in T.pivot_lines(good)}
    bad = len(pivots & reference["pivots"])
    res["pivot_disjoint"] = (bad == 0, bad or len(pivots))
    return res


def _reexecute_mismatches(items: list, tcfg: dict) -> int:
    bad = 0
    for it in items:
        try:
            if it["truth"] == "UNCLEAR":
                got = T.executed_unclear(it["detector"], it["code"], it["meta"]["completions"], tcfg)[0]
            else:
                got = T.executed_truth(it["detector"], it["code"], it["meta"], tcfg)[0]
        except Exception:  # noqa: BLE001
            got = None
        bad += got != it["truth"]
    return bad


# -------------------------------------------------------------------------------------------------------- check

def run_check(module: str, blocklist: str, out: str, cfg: dict | None = None, reference: dict | None = None) -> tuple[dict, str | None]:
    """({check: (passed, n)} for every name of CHECKS, the sha256 of the written file or None). Call it inside `silenced()`: the module and the snippets run
    here. `cfg` (default c2_config.json) and `reference` (default `reference_sets(cfg)`) are for tests only; the command line has neither."""
    res: dict = {}
    cfg = cfg or T.load_config()
    bad = 0
    for p in (module, out):
        try:
            bad += in_git_tree(p)
        except Exception:  # noqa: BLE001
            bad += 1
    try:
        src = Path(module).read_bytes()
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
    before = _module_state()
    try:
        mod = T.load_template_module(module)
        errs = T.template_module_errors(mod)
    except BaseException:  # noqa: BLE001 - a module that raises (or exits) at import is a failed interface; nothing of it is printed
        mod, errs = None, ["raised"]
    if errs:
        res["interface"] = (False, len(errs))
        return _not_run(res), None
    leak, unclear, axes = dict(mod.LEAK_FAMILIES), dict(mod.UNCLEAR_FAMILIES), dict(mod.AXES)
    res["interface"] = (True, len(leak) + len(unclear))

    bad = abs(len(leak) - LEAK_FAMILY_COUNT) + abs(len(unclear) - UNCLEAR_FAMILY_COUNT)
    res["family_quota"] = (bad == 0, bad or len(leak) + len(unclear))
    have = Counter(axes.values())
    bad = sum(abs(have[a] - n) for a, n in AXIS_QUOTA.items())
    res["axes"] = (bad == 0, bad or len(axes))
    known, known_ids = known_families()
    names = set(leak) | set(unclear)
    tids = {t.id for tpls in list(leak.values()) + list(unclear.values()) for t in tpls}
    bad = len(names & (blocked | known)) + len(tids & known_ids)
    res["names_disjoint"] = (bad == 0, bad or len(names) + len(tids))

    seed = sealed_seed(src)
    tcfg = detector_cfg(cfg, seed)
    try:
        b = T.build_template_split(leak, unclear, {f: PAIRS_PER_FAMILY for f in leak}, {u: ITEMS_PER_UNCLEAR for u in unclear}, cfg, seed, detector_cfg=tcfg)
    except BaseException:  # noqa: BLE001
        res["generate"] = (False, len(names))
        return _not_run(res), None
    items = b.items
    res["generate"] = (not b.unfilled, len(b.unfilled) or len(names))
    bad = b.dropped["exec_error"] + b.dropped["make_error"]
    res["exec_errors"] = (bad == 0, bad or len(items))
    bad = sum(b.dropped[k] for k in ("leaky_twin_executes_clean", "clean_twin_executes_leaky", "unclear_completions_agree")) + _reexecute_mismatches(items, tcfg)
    res["executed_truth"] = (bad == 0, bad or len(items))
    after = _module_state()
    bad = len(set(before) ^ set(after)) + sum(before[k] != after[k] for k in set(before) & set(after))
    res["generator_intact"] = (bad == 0, bad or len(before))

    try:
        ref = reference if reference is not None else reference_sets(cfg)
        res.update(check_items(items, set(leak), set(unclear), ref))
    except BaseException:  # noqa: BLE001
        return _not_run(res), None
    if not all(ok for ok, _ in res.values()):
        return res, None
    return res, write_heldout(out, T._jsonl(items))


def _not_run(res: dict) -> dict:
    return {c: res.get(c, (False, 0)) for c in CHECKS}


def write_heldout(out: str | Path, text: str) -> str:
    """Writes `text` to <out>/heldout_run5.jsonl (folder 0700, file 0600, replaced atomically); returns its sha256."""
    d = Path(out)
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    tmp = d / f".{OUT_NAME}.{os.getpid()}.tmp"
    data = text.encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, d / OUT_NAME)
    return hashlib.sha256(data).hexdigest()


def pin(out: str | Path) -> tuple[str, int]:
    data = (Path(out) / OUT_NAME).read_bytes()
    return hashlib.sha256(data).hexdigest(), sum(1 for line in data.decode("utf-8").splitlines() if line.strip())


# --------------------------------------------------------------------------------------------------------- main

def _emit(lines: list[str]) -> None:
    sys.stdout.write("".join(line + "\n" for line in lines))
    sys.stdout.flush()


def main(argv: list[str] | None = None, *, cfg: dict | None = None, reference: dict | None = None) -> int:
    """The command line. `cfg` and `reference` are for tests only (see `run_check`)."""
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
    _code = main()
    with contextlib.suppress(BaseException):
        sys.stdout.flush()
    os._exit(_code)                                    # (no atexit hook or finaliser of the module runs after the report: it could print)
