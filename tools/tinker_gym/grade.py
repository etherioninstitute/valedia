"""The C0 gym's grader: one model answer in, one JSON line out, graded by the repo's own validators.

Two halves in one file:

* `run_grader(answer, ...)` (parent side, standard library only): verifies the snapshot manifest, then starts THIS file
  as a separate scrubbed process and returns its verdict. A failure of any kind, a timeout included, is reward 0.
      env: only HOME, PATH=/usr/bin:/bin, PYTHONNOUSERSITE=1 (no TINKER_* and nothing else)
      cwd: a fresh empty temporary folder
      argv: python -I -B grade.py --snapshot DIR [--market SYN_A] [--debug]
* `main()` (child side): reads the answer from stdin (byte cap), refuses an unscrubbed environment, verifies the
  snapshot again, puts the snapshot folder first on sys.path itself, and prints exactly one line:
      {"reward": 0..1, "checks": {...}, "error": null | "..."}      (plus "debug" with --debug)

The answer is ONE JSON object: {"idea": {...}, "strategy": {...}, "prediction": {...}} (gen_tasks.FORMAT_GUIDE).
Checks (weight): shape (10), spec (30), prediction (25), idea (20), consistent (15); `parsed` is a gate with no
weight of its own: an answer that is not one strict JSON object scores 0. All five pass: reward 1.0.
`shape` also fails when anything but whitespace (or one ```json fence) surrounds the object, as the prompt says.
`consistent` checks the answer's ticker and, when the task is given (`--task-json`), the task's rule, fixed
parameters, direction and stop loss.

NEVER here: `load_strategy` (strategy.py:424-445 executes .py files with exec_module), any file read besides the
snapshot's own modules, any network or any repository path.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
MAX_ANSWER_BYTES = 16 * 1024
TIMEOUT_S = 10.0                 # parent's hard limit per call
INNER_TIMEOUT_S = 8.0            # the child's own alarm, just under it
SCRUBBED_PATH = "/usr/bin:/bin"
WEIGHTS = {"shape": 10, "spec": 30, "prediction": 25, "idea": 20, "consistent": 15}   # sums to 100
CHECK_NAMES = ("parsed",) + tuple(WEIGHTS)
IDEA_KEYS = ("idea", "market", "rationale", "conditions", "falsifier")
TOP_KEYS = ("idea", "strategy", "prediction")
SOURCE_AGENT = "gym"             # the ledger's required source_agent; a fixed label, not an identity
MAX_FIELD_CHARS = 1000
TASK_KEYS = ("market", "rule", "params", "direction", "stop_loss_pct")     # what gen_tasks fixes in a prompt


# ------------------------------------------------------------------------------------------ parent side

def scrubbed_env() -> dict[str, str]:
    return {"HOME": os.environ.get("HOME", "/"), "PATH": SCRUBBED_PATH, "PYTHONNOUSERSITE": "1"}


def _zero(error: str) -> dict:
    return {"reward": 0.0, "checks": {n: False for n in CHECK_NAMES}, "error": error[:300]}


def _load_snapshot_module():
    spec = importlib.util.spec_from_file_location("_gym_snapshot", HERE / "snapshot.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _check_reply(line: str) -> dict:
    """The parent never trusts the child's line: it must be a strict JSON object of the promised shape."""
    def refuse(c):
        raise ValueError(c)
    try:
        out = json.loads(line, parse_constant=refuse)
        reward, checks, error = out["reward"], out["checks"], out["error"]
        ok = (isinstance(out, dict) and isinstance(reward, (int, float)) and not isinstance(reward, bool)
              and math.isfinite(reward) and 0.0 <= reward <= 1.0 and isinstance(checks, dict)
              and all(isinstance(v, bool) for v in checks.values()) and (error is None or isinstance(error, str)))
    except Exception:
        ok = False
    return out if ok else _zero("grader reply malformed")


def run_grader(answer: str, *, snapshot: str | Path, python: str | None = None, market: str | None = None,
               task: dict | None = None, timeout: float = TIMEOUT_S, debug: bool = False) -> dict:
    """Grade one answer in a separate scrubbed process. Never raises for a bad answer or a grader failure; it does
    raise `SnapshotError` if the snapshot folder differs from its manifest (the run must not go on)."""
    snap = _load_snapshot_module()
    snap.verify(snapshot)
    argv = [python or sys.executable, "-I", "-B", str(HERE / "grade.py"), "--snapshot", str(Path(snapshot).resolve())]
    if market:
        argv += ["--market", market]
    if task is not None:
        argv += ["--task-json", json.dumps({k: task[k] for k in TASK_KEYS}, sort_keys=True)]
    if debug:
        argv.append("--debug")
    data = str(answer).encode("utf-8", errors="replace")[:MAX_ANSWER_BYTES + 1]
    with tempfile.TemporaryDirectory(prefix="gym-grade-") as cwd:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=scrubbed_env(), cwd=cwd, start_new_session=True)
        try:
            out, _ = proc.communicate(data, timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            return _zero(f"grader timed out after {timeout} s")
        except BrokenPipeError:
            return _zero("grader closed its input early")
    lines = [ln for ln in out.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    if proc.returncode != 0 or not lines:
        return _zero(f"grader exited with code {proc.returncode}")
    return _check_reply(lines[-1][:65536])


# ------------------------------------------------------------------------------------------- child side

def _refuse_constant(name: str):
    raise ValueError(f"{name} is not allowed in the answer")


def _finite_float(text: str) -> float:
    x = float(text)
    if not math.isfinite(x):
        raise ValueError(f"number out of range: {text[:20]}")
    return x


def _no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


def extract_object(text: str) -> tuple[dict, bool]:
    """The one JSON object of the answer, and whether it stands alone: only whitespace around it, or one ```json
    (or bare ```) fence. Prose before or after it still parses, but is not "alone" (the `shape` check fails).
    A second object is refused. NaN, Infinity, -Infinity and numbers that overflow to infinity are refused; so are
    duplicate keys."""
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in the answer")
    dec = json.JSONDecoder(parse_constant=_refuse_constant, parse_float=_finite_float,
                           object_pairs_hook=_no_duplicates)
    obj, end = dec.raw_decode(text, start)
    if "{" in text[end:]:
        raise ValueError("more than one JSON object in the answer")
    before, after = text[:start].strip(), text[end:].strip()
    alone = (before == "" and after == "") or (before in ("```json", "```") and after == "```")
    return obj, alone


# -- Prediction: the pure field check of research_loop/gauntlet.py:82-103 (Prediction.__post_init__, with the helpers
#    _real and _judge_mark, gauntlet.py:317-339). Re-implemented, not imported: importing gauntlet pulls 17 repo
#    modules and the heavy numerical stack (see snapshot.py). tests/tools/test_tinker_gym.py compares this function
#    with the real Prediction on the same inputs.
_CLAIMS = ("edge", "exposure")
_PREDICTION_REQUIRED = ("annual_return", "win_rate", "sharpe", "fail_if_sharpe_below", "fail_if_drawdown_above")
_PREDICTION_OPTIONAL = ("notes", "claim")


def _real(x) -> bool:
    """A finite real number: never a flag (bool), a string or None (gauntlet.py:317-320, without numpy types)."""
    return not isinstance(x, bool) and isinstance(x, (int, float)) and math.isfinite(float(x))


def _in(x, lo: float, hi: float, lo_open: bool = False, hi_open: bool = False) -> bool:
    return _real(x) and (lo < x if lo_open else lo <= x) and (x < hi if hi_open else x <= hi)


def check_prediction(d) -> None:
    """Raise ValueError/TypeError exactly where `Prediction(**d)` would (the real one may also raise OverflowError
    for an integer too big for a float; any exception counts as a failed check)."""
    if not isinstance(d, dict):
        raise TypeError("a prediction is a JSON object")
    unknown = set(d) - set(_PREDICTION_REQUIRED) - set(_PREDICTION_OPTIONAL)
    missing = set(_PREDICTION_REQUIRED) - set(d)
    if unknown or missing:
        raise TypeError(f"prediction: unknown keys {sorted(unknown)}, missing keys {sorted(missing)}")
    claim = d.get("claim", "edge")
    if not isinstance(claim, str) or claim not in _CLAIMS:                                   # gauntlet.py:96-97
        raise ValueError(f"the claim is one of {_CLAIMS}, not {claim!r}")
    for name in ("annual_return", "sharpe", "fail_if_sharpe_below"):                         # gauntlet.py:98-100
        if not _in(d[name], -math.inf, math.inf, lo_open=True, hi_open=True):
            raise ValueError(f"Prediction.{name} must be a finite real number")
    if not _in(d["win_rate"], 0.0, 1.0):                                                     # gauntlet.py:101
        raise ValueError("Prediction.win_rate must be a finite real number in [0.0, 1.0]")
    if not _in(d["fail_if_drawdown_above"], 0.0, 1.0, lo_open=True):                         # gauntlet.py:102
        raise ValueError("Prediction.fail_if_drawdown_above must be a finite real number in (0.0, 1.0]")
    if "notes" in d and not isinstance(d["notes"], str):          # gym hygiene on top: notes is a string
        raise ValueError("prediction.notes must be a string")


def _is_text(x) -> bool:
    return isinstance(x, str) and bool(x.strip()) and len(x) <= MAX_FIELD_CHARS


def _grade(text: str, mods: dict, market: str | None, task: dict | None = None) -> tuple[dict, str | None]:
    """Run every check; return (checks, first error). A check that cannot run is False."""
    checks = {n: False for n in CHECK_NAMES}
    errors: list[str] = []
    obj, alone = extract_object(text)             # an exception here: unparseable, reward 0, error reported by the caller
    checks["parsed"] = True

    def attempt(name: str, fn) -> None:
        try:
            fn()
            checks[name] = True
        except Exception as exc:           # a validator's refusal is a failed check, not a crash
            errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:160]}")

    def shape():
        if not alone:
            raise ValueError("the answer must be the JSON object alone, with nothing but whitespace (or one ```json "
                             "fence) around it")
        if not isinstance(obj, dict) or sorted(obj) != sorted(TOP_KEYS) or not all(isinstance(obj[k], dict) for k in TOP_KEYS):
            raise ValueError(f"the answer is an object with exactly the keys {list(TOP_KEYS)}, each an object")

    def part(key):
        v = obj.get(key) if isinstance(obj, dict) else None
        if not isinstance(v, dict):
            raise ValueError(f"no object under {key!r}")
        return v

    def spec():
        s = part("strategy")
        for k in ("name", "version", "hypothesis"):       # gym hygiene: from_spec str()-coerces these
            if not isinstance(s.get(k), str):
                raise ValueError(f"strategy.{k} must be a string")
        mods["RuleStrategy"].from_spec(json.loads(json.dumps(s)))

    def prediction():
        check_prediction(part("prediction"))

    def idea():
        i = part("idea")
        if sorted(i) != sorted(IDEA_KEYS) or not all(_is_text(i[k]) for k in IDEA_KEYS):
            raise ValueError(f"idea needs exactly the keys {list(IDEA_KEYS)}, each a non-empty string of at most "
                             f"{MAX_FIELD_CHARS} characters")
        ledger = mods["HypothesisLedger"](":memory:")
        try:
            ledger.propose(i["idea"], SOURCE_AGENT, i["market"], rationale=i["rationale"], conditions=i["conditions"],
                           falsifier=i["falsifier"])
        finally:
            ledger._db.close()

    def consistent():
        m = part("idea").get("market")
        sm = part("strategy").get("market")
        if not (isinstance(m, str) and isinstance(sm, list) and sm == [m]):
            raise ValueError("idea.market must be the strategy's only market")
        if market is not None and m != market:
            raise ValueError(f"the answer must stay on the task's ticker {market}")
        if task is not None:
            if m != task["market"]:
                raise ValueError(f"the answer must stay on the task's ticker {task['market']}")
            raw = part("strategy")
            raw_entry, raw_risk = raw.get("entry"), raw.get("risk")
            # the prompt names the direction and the stop loss: they must be written, not left to the validator's defaults
            if not isinstance(raw_entry, dict) or "direction" not in raw_entry:
                raise ValueError("strategy.entry.direction must be written out")
            if not isinstance(raw_risk, dict) or "stop_loss_pct" not in raw_risk:
                raise ValueError("strategy.risk.stop_loss_pct must be written out")
            strat = mods["RuleStrategy"].from_spec(json.loads(json.dumps(raw)))   # validated form
            entry = strat.entry_rule
            if entry.get("rule") != task["rule"]:
                raise ValueError(f"the task fixes the rule {task['rule']!r}")
            extra = sorted(set(entry) - {"rule", "enter", "exit", "direction"} - set(task["params"]))
            if extra:                              # "exactly these parameters": no others
                raise ValueError(f"parameters the task did not ask for: {extra}")
            for k, v in task["params"].items():
                if not _same_number(entry.get(k), v):
                    raise ValueError(f"the task fixes {k} = {v}")
            if entry.get("direction", "long") != task["direction"]:
                raise ValueError(f"the task fixes the direction {task['direction']!r}")
            if not _same_number(strat.risk.stop_loss_pct, task["stop_loss_pct"]):
                raise ValueError(f"the task fixes stop_loss_pct = {task['stop_loss_pct']}")

    for name, fn in (("shape", shape), ("spec", spec), ("prediction", prediction), ("idea", idea),
                     ("consistent", consistent)):
        attempt(name, fn)
    return checks, (errors[0] if errors else None)


def _same_number(a, b) -> bool:
    return (not isinstance(a, bool) and isinstance(a, (int, float)) and not isinstance(b, bool)
            and math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12))


def reward_of(checks: dict) -> float:
    if not checks.get("parsed"):
        return 0.0
    return sum(w for n, w in WEIGHTS.items() if checks.get(n)) / 100.0


def _emit(reward: float, checks: dict, error: str | None, debug: dict | None) -> None:
    out = {"reward": reward, "checks": checks, "error": None if error is None else error[:300]}
    if debug is not None:
        out["debug"] = debug
    sys.stdout.write(json.dumps(out, allow_nan=False) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="grade one answer from stdin; prints one JSON line")
    ap.add_argument("--snapshot", required=True)
    ap.add_argument("--market")
    ap.add_argument("--task-json", help="the task's fixed fields: " + ", ".join(TASK_KEYS))
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args(argv)
    checks = {n: False for n in CHECK_NAMES}
    debug: dict | None = {} if args.debug else None
    try:
        if debug is not None:
            debug["env_keys"] = sorted(os.environ)
            debug["cwd_entries"] = len(os.listdir("."))
            debug["isolated"] = bool(sys.flags.isolated)
        bad = sorted(k for k in os.environ if k.upper().startswith("TINKER_"))
        if bad:
            raise RuntimeError(f"environment not scrubbed: {bad}")     # names only, never values
        if os.listdir("."):
            raise RuntimeError("working folder is not empty")
        task = None
        if args.task_json is not None:
            task = json.loads(args.task_json)
            if (not isinstance(task, dict) or sorted(task) != sorted(TASK_KEYS) or not isinstance(task["params"], dict)
                    or not isinstance(task["market"], str)):
                raise ValueError(f"--task-json needs exactly the keys {list(TASK_KEYS)}")
        snap = _load_snapshot_module()
        snap.verify(args.snapshot)
        root = str(Path(args.snapshot).resolve())
        raw = sys.stdin.buffer.read(MAX_ANSWER_BYTES + 1)
        if len(raw) > MAX_ANSWER_BYTES:
            raise ValueError(f"answer longer than {MAX_ANSWER_BYTES} bytes")
        text = raw.decode("utf-8")
        signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(TimeoutError("grading took too long")))
        signal.setitimer(signal.ITIMER_REAL, INNER_TIMEOUT_S)
        sys.path.insert(0, root)
        from valedia_trader.research_loop.ledger import HypothesisLedger
        from valedia_trader.research_loop.strategy import RuleStrategy
        import valedia_trader
        if not str(Path(valedia_trader.__file__).resolve()).startswith(root + os.sep):
            raise RuntimeError("valedia_trader did not load from the snapshot")
        if debug is not None:
            debug["valedia_modules"] = sorted(k for k in sys.modules if k.split(".")[0] == "valedia_trader")
        checks, error = _grade(text, {"RuleStrategy": RuleStrategy, "HypothesisLedger": HypothesisLedger}, args.market, task)
        _emit(reward_of(checks), checks, error, debug)
    except BaseException as exc:           # includes the alarm's TimeoutError and a refused snapshot
        _emit(0.0, {n: False for n in CHECK_NAMES}, f"{type(exc).__name__}: {str(exc)[:200]}", debug)
    return 0


if __name__ == "__main__":
    sys.exit(main())
