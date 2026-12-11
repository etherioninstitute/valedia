"""The C2 trainer: RL for the look-ahead auditor, from the C1 LoRA checkpoint. The cost tables are in c2_plan.md (rendered from this code);
the rules of the trainer are tests in tests/tools/test_tinker_gym_c2.py; the numbers a run is tuned by are in c2_config.json.

    Stage 1   a short SFT warm-up from the C1 state checkpoint (sft_examples train items, the JSON schema as the target: `sft_target`),
              mixed with C1 replay items. Saves the Stage-1 state and sampler: the KL reference and the control's start.
    Stage 2   GRPO. Per step: sample G answers for each of P prompts, grade them with c2_reward, advantage = reward minus
              the group mean, a per-token KL leash to the Stage-1 reference (the cookbook's `incorporate_kl_penalty`
              formula), `forward_backward(loss_fn=train.loss_fn)` (run 4: "cispo") + `optim_step`, plus a small replay
              cross-entropy step. Dev-set early stopping; the best dev point is the arm's result.
    Control   the same start (Stage 1), the same train items, weighted cross-entropy on the same Stage-1 targets (`sft_target`: the right verdict and evidence, a p_leak from the
              verdict's grid by a hash of the item id; NOT the oracle answer's 0.97 / 0.03 / 0.5) (no RL).
    Final     ONE evaluation per arm on the locked held-out set (and the Stage-1 reference once, for the Brier gate),
              plus C1's own held-out Call-1 slice (no-forgetting gate). Gates come from c2_config.json "gates".

Money. A paid run (`--paid`) goes through C1's spend guard: this file imports c1_train.py and calls its own
`reserve_spend` before it opens the session, makes a training call or creates a run folder (one read-only REST call, the C1 checkpoint's
expiry listing, comes first), `CostMeter` for every call (each charged before it is made, the whole step
projected first, so a step that would cross a cap never starts), and writes the same CLOSE line under `ledger_lock`.
A per-arm cap sits inside the run's cap; the sum of the arm caps plus the unmetered reserve must fit the run cap.
Default is a dry run with a fake client and the network blocked. TINKER_TELEMETRY must be "0" (train.preflight).

    env -i HOME="$HOME" PATH="$HOME/.local/bin:/usr/bin:/bin" TINKER_TELEMETRY=0 \\
        <gym venv python> <worktree>/tools/tinker_gym/c2_train.py --data-dir <dir> [--paid --run-id c2-... --c1-checkpoint tinker://...]

Exit codes, those of C1 and one of this file's own: 0 done; 1 error; 2 refused (before any booking: nothing changed); 3 cost cap reached (final state written); 4 partly done (a spend-ledger
write landed or half-landed: the run says whether the ledger is complete, only its backup or pin to refresh, or different, to be restored from its backup first); 5 (this file only) stopped by
the Stage-1 quality gate: Stage 1 was paid, its answer format was not learned, nothing more was spent, and the reserve and close lines (with what Stage 1 spent) were written. When the close line's write landed but its backup or pin
could not be refreshed, or its write failed, the ending is 4 or 1 as for any run, not 5 (final.json says the gate's verdict beside it).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import logging
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
log = logging.getLogger("tinker_gym.c2")


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_gym_c2tr_{name}", HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


c1 = _load("c1_train")
rw = _load("c2_reward")
r5 = _load("c2_run5")                    # run 5 (Carbon tinker-run5-design-2): its rules and run bodies; it takes this module as `TR` (no import cycle)
_n, _safe_line, _exc_text = c1._n, c1._safe_line, c1._exc_text               # C1's escapers: a name goes through `_n`, a whole message through `_safe_line` at the sink


def _ascii(text: str) -> str:
    """`text` with every character a strict-ASCII stream cannot hold written as a backslash escape: the line still lands whatever the stream's encoding."""
    return text.encode("ascii", "backslashreplace").decode("ascii")


def _say(message: str) -> None:
    """One line on stderr, through `_safe_line`, as ASCII. Nothing is written when there is no stderr; a write that raises OSError or ValueError is ignored."""
    if sys.stderr is None:
        return
    try:
        print(_ascii(_safe_line(message)), file=sys.stderr)
    except (OSError, ValueError):
        pass


def _out(line: str) -> None:
    """One line on stdout, as ASCII. Nothing is written when there is no stdout; a write that raises OSError or ValueError is ignored."""
    if sys.stdout is None:
        return
    try:
        print(_ascii(line))
    except (OSError, ValueError):
        pass


def _settle_std_streams() -> None:
    """Flush stdout and stderr; for one whose flush fails, point its descriptor (1 or 2) at the null device. Only `sys.__stdout__` / `sys.__stderr__` are touched, and only when `fileno()` is that
    descriptor; if the null device was opened on the descriptor's own number it is left there."""
    for stream, original, fd in ((sys.stdout, sys.__stdout__, 1), (sys.stderr, sys.__stderr__, 2)):
        if stream is None or stream is not original:
            continue
        try:
            stream.flush()
        except (OSError, ValueError):
            try:
                if stream.fileno() != fd:
                    continue
                null = os.open(os.devnull, os.O_WRONLY)
                if null != fd:
                    try:
                        os.dup2(null, fd)
                    finally:
                        os.close(null)
            except (OSError, ValueError):
                pass


_TASKS = None


def tasks():
    """c2_tasks.py (it imports pandas), loaded when the data is read."""
    global _TASKS
    if _TASKS is None:
        _TASKS = _load("c2_tasks")
    return _TASKS


# The answer guide every C2 prompt of run 4 ends with (Carbon tinker-run4-neon-fixes ruling Q1; made terse by Carbon tinker-run4-doc-review-1, D10: at most RUN4_GUIDE_MAX_TOKENS tokens of the run's own tokenizer, 5 to 7
# flat lines). It replaces c2_tasks.PROMPT_GUIDE at prompt-build time, here, so that c2_tasks.py (whose last commit seeds the generator) and the held-out pin (the sha256 of the locked file's bytes: item content, never a
# rendered prompt) do not move. It keeps that guide's first two sentences word for word, names the four keys in the order the Stage-1 targets write them (`c2_reward.ANSWER_ORDER`), the evidence rule, the three verdicts,
# the net causal effect rule, the ABSTAIN rule and the p_leak floor of a PASS. The 130-token cap leaves no room for the trace's literal form `<target>|<op>|<net_lag_or_?>` and its 64-character cap, nor "p_leak: 0 to 1"
# (the shortest guide holding them as well measured 142 tokens): those three are taught by every Stage-1 target and enforced by the grader. Measured with the Inkling-2-Mini tokenizer (tinker_cookbook get_tokenizer,
# what `_TinkerCodec` uses): RUN4_GUIDE_TOKENS. Call-1 replay items (kalshi_traps) are rendered by C1's own codec and never read it.
RUN4_GUIDE_MAX_TOKENS = 130
RUN4_GUIDE_TOKENS = 128                  # (measured offline with the real tokenizer on this exact text; a test holds the text to its sha256 so an edit cannot keep this figure)
RUN4_PROMPT_GUIDE = (
    "You audit backtest code for look-ahead bias.\n"
    "A decision is made at the close of bar t and may use only information that was available then; fills and labels follow the same rule.\n"
    'Reply in JSON: trace, evidence (leaky line or ""), p_leak, verdict.\n'
    "verdict: PASS, FAIL_LEAK or ABSTAIN, by net effect on the used output.\n"
    "A cancelled shift or unused line is PASS.\n"
    "ABSTAIN if a binding, horizon or window is not shown.\n"
    "p_leak below 0.20 only if surely causal.")


def build_prompt(item: dict) -> str:
    """What the model reads for a C2 item: its question (the code and the question, c2_tasks.question_text) and `RUN4_PROMPT_GUIDE`. Every C2 prompt of the trainer is built here (both codecs: Stage 1, RL, the dev, held-out and frozen
    evaluations, the token estimates and the size checks)."""
    return item["question"] + "\n\n" + RUN4_PROMPT_GUIDE                       # (the same text as c2_tasks.build_prompt's own form, the guide being run 4's; not an f-string: an f-string site here would be a message site for the escape guard)


EXIT_OK, EXIT_ERROR, EXIT_REFUSED, EXIT_COST_CAP, EXIT_PARTIAL = c1.EXIT_OK, c1.EXIT_ERROR, c1.EXIT_REFUSED, c1.EXIT_COST_CAP, c1.EXIT_PARTIAL
EXIT_GATE_STOP = 5                       # C2 only (C1 has no such code): the run was stopped by a quality gate after money moved; the close line books the spend (exit 4 or 1 wins when that line's backup, pin or write fails)


def session_status(code: int, interrupted: bool = False) -> str:
    """What `ServiceClient.close(status)` accepts, for a run's ending: C1's mapping, and a stop by the Stage-1 gate is `interrupted` like a cost cap (the run was cut short on purpose, nothing failed)."""
    return c1.session_status(EXIT_COST_CAP if code == EXIT_GATE_STOP else code, interrupted)
CONFIG_PATH = HERE / "c2_config.json"
_SCHEMA_PATH = HERE / "c2_config.json"                 # the committed file the types are read from (never swapped, unlike CONFIG_PATH in tests)
PLAN_PATH = HERE / "c2_plan.md"
MICRO_DOLLAR = Decimal("0.000001")                       # the arm caps and the reserve must leave this much of the total over: float rounding (about 1e-12) can never matter
PAID_TOTAL_CAP = 19.0                                   # a paid run books exactly this (run 4's booking: 23 in run 3, 17 after Carbon's ruling 2, 19 after Carbon tinker-run4-neon-fixes ruling Q8; inside the room the owner's total leaves, and inside one run's ceiling), never another
CONFIG_IN_REPO = "tools/tinker_gym/c2_config.json"

# The free tier (Carbon tinker-run4-dr2-1, ruling R1): `--free-tier` runs C2 on this one id, an exact string (never a suffix match), and only when the committed config says train.allow_free_tier true; `c1.is_paid` is not changed. The free id
# books nothing in the spend ledger (C1's own rule: `c1.reserve_spend` refuses a free model; a free run writes its zero close line to free_log.jsonl in its run folder, as C1's free runs do). Every token is still priced at the paid rates of
# SHADOW_PRICE_MODEL, and the run's caps hold those shadow dollars exactly as a paid run's caps hold real ones; the run folder writes them as shadow_usd / shadow_spent_usd, with usd and spent_usd at 0.0 (C1's folder gate reads those two names).
FREE_TIER_MODEL = "thinkingmachines/Inkling-2-Mini:peft:65536:free"
SHADOW_PRICE_MODEL = c1.PAID_MODEL
EXIT_THROTTLE = 6                        # C2 only: a free-tier stage was throttled (the step-time or backoff limit of `free_tier`) and stopped cleanly, its state saved; nothing relaunches on the paid id (the lead decides)


def free_tier(cfg: dict) -> bool:
    """Whether `cfg` runs on the free id: train.allow_free_tier is exactly true and the base model is exactly FREE_TIER_MODEL."""
    t = cfg["train"]
    return t.get("allow_free_tier") is True and t["base_model"] == FREE_TIER_MODEL


def use_free_tier(cfg: dict) -> dict:
    """`cfg` with FREE_TIER_MODEL as its base model (a copy; the committed config is never edited). A ValueError unless train.allow_free_tier is exactly true."""
    if cfg["train"].get("allow_free_tier") is not True:
        raise ValueError("--free-tier needs train.allow_free_tier true in the committed config")
    out = json.loads(json.dumps(cfg))
    out["train"]["base_model"] = FREE_TIER_MODEL
    return out


def meter_price(cfg: dict):
    """The price row the meters charge: the base model's own, or on the free id the paid rates of SHADOW_PRICE_MODEL (the shadow dollars the caps hold)."""
    return c1.price_for(SHADOW_PRICE_MODEL if free_tier(cfg) else cfg["train"]["base_model"])


SHADOW_FIELDS = ("usd", "spent_usd")            # the money fields C1's folder gate reads in metrics.jsonl and final.json (c1.RUN_FOLDER_MONEY_FIELDS), at any depth


def shadow_record(obj):
    """A free run's record: every SHADOW_FIELDS value, at any depth, set to 0.0 and kept beside it as shadow_<name> (a free run moved no money; the shadow figure is what the paid id would have cost)."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in SHADOW_FIELDS:
                out["shadow_" + k] = v
                out[k] = 0.0
            else:
                out[k] = shadow_record(v)
        return out
    if isinstance(obj, list):
        return [shadow_record(v) for v in obj]
    return obj


class ShadowWriter:
    """The metrics writer of a free run: each line through `shadow_record`."""

    def __init__(self, inner):
        self.inner = inner

    def write(self, rec: dict) -> None:
        self.inner.write(shadow_record(rec))

    def close(self) -> None:
        self.inner.close()


def free_close_record(run_id: str, run_meter, caps: dict, started: str, code: int) -> dict:
    """A free run's close line (free_log.jsonl in its run folder, never the spend ledger): zero metered and recorded dollars, and the shadow dollars beside them."""
    return {"event": "close", "run_id": run_id, "model": FREE_TIER_MODEL, "token": None, "mode": "c2", "metered_spent_usd": 0.0, "unmetered_reserve_usd": 0.0,
            "recorded_usd": 0.0, "shadow_metered_usd": run_meter.spent, "shadow_price_model": SHADOW_PRICE_MODEL, "checkpoints": run_meter.checkpoints, "checkpoint_usd": 0.0,
            "cap_usd": caps["total"], "started_at": started, "ended_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "exit_code": code, "status": "closed"}


# The model binding (the verifier's blocker on 98afa3f): a state or sampler path carries the base model it was trained on, and the SDK takes that model from the checkpoint (`create_training_client_from_state`'s base_model is only an
# override). So before the session opens, every path the run will load is traced to the run that wrote it, in the runs folder (that run's prereg.json base_model, and its train.log `model=` names, which must agree), and the run is refused
# unless that model is the run's own: FREE_TIER_MODEL, the exact string, for --free-tier; the paid id for --paid. A path no run's records name with one model is refused too (fail closed).
RECORD_FILE_MAX_BYTES = 64 * 1024 * 1024                 # (C1's RUN_FILE_MAX_BYTES: a larger run file is not read, so it vouches for nothing)


def _run_file_text(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > RECORD_FILE_MAX_BYTES:
        raise OSError(f"not a regular run file within {RECORD_FILE_MAX_BYTES:d} bytes")
    return path.read_text(encoding="utf-8")


def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)


def _folder_names_path(folder: Path, path: str) -> bool:
    """Whether a run folder's records name `path`: a string value anywhere in its final.json (C1's selected point, C2's Stage 1, picks and samplers), or a line of its checkpoint_path.txt (C1's chosen state). A file that cannot be read names nothing."""
    try:
        if path in _strings(json.loads(_run_file_text(folder / "final.json"))):
            return True
    except (OSError, ValueError):
        pass
    try:
        return path in [x.strip() for x in _run_file_text(folder / "checkpoint_path.txt").splitlines()]
    except (OSError, ValueError):
        return False


def folder_model(folder: Path) -> str | None:
    """The base model a run folder's own records name: its prereg.json base_model, which every `model=` its train.log names must equal (a train.log alone, naming one model, when there is no prereg); None when they disagree, are missing or cannot be read."""
    try:
        logged = set(c1._LOG_MODEL.findall(_run_file_text(folder / "train.log"))) if os.path.lexists(folder / "train.log") else set()
        pre = json.loads(_run_file_text(folder / "prereg.json")).get("base_model") if os.path.lexists(folder / "prereg.json") else None
    except (OSError, ValueError, AttributeError):
        return None
    if pre is None:
        return next(iter(logged)) if len(logged) == 1 else None
    return pre if isinstance(pre, str) and pre and logged <= {pre} else None


def records_model(root: Path, path: str) -> str | None:
    """The base model `path` was trained on, from the records of the runs in `root` that name it (`_folder_names_path`), read-only: the one model all of them name (`folder_model`), else None (no run names it, or the runs disagree)."""
    models = set()
    try:
        folders = sorted(root.iterdir())
    except OSError:
        return None
    for d in folders:
        try:
            if d.is_symlink() or not d.is_dir() or not _folder_names_path(d, path):
                continue
        except OSError:
            continue
        models.add(folder_model(d))
    return models.pop() if len(models) == 1 else None


def loaded_paths(state: dict, c1_state: str) -> list[tuple[str, str]]:
    """(what, path) for every state and sampler path the run will load from another run: --seed-runs the two picks and their Stage-1 sampler; a pilot or a --defer-heldout seed its Stage 1; any other run the C1 state."""
    if state.get("mode") in RUN5_MODES:
        return r5.loads(state, c1_state)
    if state.get("mode") in PROBE_MODES:
        return [("the probed seed's Stage-1 sampler", state["probe_of"]["sampler"])]
    if state.get("stage1_only"):
        return [("the seed's Stage-1 sampler", state["stage1_only"]["sampler"])]
    if state.get("seed_runs"):
        out = []
        for r in state["seed_runs"]:
            out += [("seed run " + r["run_id"] + "'s pick", r["sampler"]), ("seed run " + r["run_id"] + "'s Stage-1 sampler", r["stage1"]["sampler"])]
        return out
    if state.get("mode") == "pilot" or state.get("defer_heldout"):
        return [("the Stage-1 state", state["stage1_from"]["state"]), ("the Stage-1 sampler", state["stage1_from"]["sampler"])]
    return [("the C1 state", c1_state)]


def model_binding_problem(backend, root: Path, state: dict, c1_state: str, model: str) -> str | None:
    """Why the run may not load its paths (`loaded_paths`): one was trained on another model than the run's `model`, or its model cannot be told (`backend.path_model`, the runs folder's records); else None."""
    if getattr(backend, "model", None) != model:
        return f"the client would serve {_n(getattr(backend, 'model', None))}, not this run's model {_n(model)}"
    for what, path in loaded_paths(state, c1_state):
        got = backend.path_model(root, path)
        if got is None:
            return f"{_n(what)} ({_n(path)}): no run in the runs folder records it with one base model (prereg.json, train.log, final.json or checkpoint_path.txt): its model cannot be told, so it is not loaded"
        if got != model:
            return f"{_n(what)} ({_n(path)}) was trained on {_n(got)}, not this run's model {_n(model)}: a --free-tier run loads only free-id checkpoints and a --paid run only paid ones"
    return None


class ThrottleStop(Exception):
    """A free-tier stage stopped by the throttle limits; `saved` is the state saved at the stop (None when none could be saved)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason, self.saved, self.where = reason, None, None


class ThrottleWatch:
    """The free tier's throttle limits (Carbon tinker-run4-dr2-1 R1, the lead's change): a stage stops when its steps average more than `max_mean_step_s` over the last `step_window` steps, or when the SDK's logged retry backoff totals more
    than `max_backoff_s`. Checked after each step (`note_step` raises ThrottleStop); the backoff is added by `BackoffLog` from the SDK's own retry log lines and only read here."""

    def __init__(self, ft: dict):
        self.max_mean, self.window, self.max_backoff = float(ft["max_mean_step_s"]), int(ft["step_window"]), float(ft["max_backoff_s"])
        self.steps: list[float] = []
        self.backoff_s = 0.0

    def note_step(self, seconds: float) -> None:
        self.steps.append(float(seconds))
        last = self.steps[-self.window:]
        if len(last) == self.window and sum(last) / self.window > self.max_mean:
            raise ThrottleStop(f"the free id averaged {sum(last) / self.window:.1f} s a step over the last {self.window:d} steps (limit {self.max_mean:g} s)")
        if self.backoff_s > self.max_backoff:
            raise ThrottleStop(f"the SDK's retry backoff totals {self.backoff_s:.0f} s (limit {self.max_backoff:g} s)")

    def check(self, what: str, seconds: float) -> None:
        """Between the steps, during a dev or final evaluation (each window of answers in flight) and after each save: the backoff limit, and one such piece that took longer than a whole window of steps may (step_window x max_mean_step_s)."""
        stop = None
        if self.backoff_s > self.max_backoff:
            stop = ThrottleStop(f"the SDK's retry backoff totals {self.backoff_s:.0f} s (limit {self.max_backoff:g} s), in {what}")
        elif seconds > self.max_mean * self.window:
            stop = ThrottleStop(f"the free id took {seconds:.0f} s in {what} (limit {self.max_mean * self.window:g} s)")
        if stop is not None:
            stop.where = what
            raise stop

    def record(self) -> dict:
        return {"steps": len(self.steps), "last_window_mean_s": (sum(self.steps[-self.window:]) / len(self.steps[-self.window:])) if self.steps else None, "backoff_s": self.backoff_s}


_BACKOFF = re.compile(r"Retrying (?:request to \S+ )?in ([0-9]+(?:\.[0-9]+)?) ?s")
BACKOFF_LOGGERS = ("tinker._base_client", "tinker.lib.retry_handler")       # the SDK loggers that log each retry's sleep at DEBUG ("Retrying request to %s in %f seconds", "Retrying in %.2fs"); the 429 sleeps of tinker.lib.api_future_impl log nothing, the step-time limit sees them


class BackoffLog(logging.Handler):
    """Adds each retry sleep the SDK logs to a ThrottleWatch. A record at WARNING or above still reaches the last-resort handler when nothing else would show it."""

    def __init__(self, watch: ThrottleWatch):
        super().__init__(logging.DEBUG)
        self.watch = watch

    def emit(self, record) -> None:
        try:
            m = _BACKOFF.search(record.getMessage())
            if m:
                self.watch.backoff_s += float(m.group(1))
            if record.levelno >= logging.WARNING and not logging.getLogger().handlers and logging.lastResort is not None:
                logging.lastResort.handle(record)
        except Exception:  # noqa: BLE001 - a log line never ends the run
            pass


def attach_backoff_log(watch: ThrottleWatch) -> list:
    """Hooks BackoffLog onto BACKOFF_LOGGERS (at DEBUG); returns what `detach_backoff_log` undoes."""
    h, held = BackoffLog(watch), []
    for name in BACKOFF_LOGGERS:
        lg = logging.getLogger(name)
        held.append((lg, lg.level, h))
        lg.addHandler(h)
        lg.setLevel(logging.DEBUG)
    return held


def detach_backoff_log(held: list) -> None:
    for lg, level, h in held:
        lg.removeHandler(h)
        lg.setLevel(level)


def throttle_check(ctx, what: str, began: float) -> None:
    """`ThrottleWatch.check` on a free run (`ctx.throttle`), for the piece of work that began at `began` (time.monotonic); nothing on a paid or dry run."""
    if getattr(ctx, "throttle", None) is not None:
        ctx.throttle.check(what, time.monotonic() - began)


def is_throttle_error(exc: BaseException) -> bool:
    """A call the free id gave up on: a timeout (a wait on an SDK future past c1.RESULT_TIMEOUT_S; concurrent.futures' TimeoutError is the built-in one), or HTTP 429 after the SDK's own retries (tinker.RateLimitError, status_code 429)."""
    if isinstance(exc, TimeoutError) or getattr(exc, "status_code", None) == 429 or getattr(getattr(exc, "response", None), "status_code", None) == 429:
        return True
    return False


def as_throttle_stop(ctx, exc: BaseException, where: str | None = None) -> "ThrottleStop | None":
    """On a free run (`ctx.throttle`): a new ThrottleStop for a call the free id gave up on (`is_throttle_error`), `where` naming the piece of work it stopped in; else None (the exception stays what it is; a ThrottleStop the caller
    caught is kept by the caller)."""
    if getattr(ctx, "throttle", None) is None:
        return None
    if is_throttle_error(exc):
        stop = ThrottleStop(f"a call of the free id gave up ({type(exc).__name__})")
        stop.where = where
        return stop
    return None


def throttle_save(ctx, trainer, meter, name: str) -> str | None:
    """The state saved when a throttle stop ends a stage (charged as every checkpoint is); None when the save cannot be paid for or fails."""
    try:
        meter.charge_checkpoint("save_state")
        return trainer.save_state(name)
    except Exception as exc:  # noqa: BLE001 - the stop itself is the result
        log.warning("throttle stop: the state could not be saved: %s", type(exc).__name__)
        return None


def org_checkpoint_problem(count, limit: int, total: int = 100) -> str | None:
    """The preflight of the checkpoint count (Carbon tinker-run4-dr2-1 R1/R7, the lead's change): refused above `limit` of the organisation's `total` checkpoints, or when the count is unknown."""
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return "the organisation's checkpoint count could not be read: refused until it can"
    if count > limit:
        return f"the organisation holds {count:d}/{total:d} checkpoints, above {limit:d}/{total:d}: free some (never another run's final) before a C2 run"
    return None


class SamplerRetention:
    """The run's own intermediate samplers (Carbon tinker-run4-dr2-1 R1/R7, the lead's change): after each dev evaluation it keeps the `keep_top` best fully feasible ones (all three conditions, DevSelector's order), the latest one and every
    sampler the run still points at (`pinned`: the pick, the sampler in use), and deletes the rest. It only ever deletes a path this run's own `save_sampler` returned (`saved`): never a C1 state, a Stage-1 sampler, another run's checkpoint
    or a final."""

    def __init__(self, delete, keep_top: int, g: dict, min_delta: float):
        self.delete, self.keep_top = delete, int(keep_top)
        self.sel = DevSelector(1, min_delta, 0, g)
        self.own: list[str] = []
        self.keys: dict[str, dict] = {}
        self.deleted: list[str] = []
        self.failed: list[str] = []

    def saved(self, path: str) -> None:
        if path not in self.own:
            self.own.append(path)

    def scored(self, path: str, key: dict) -> None:
        self.keys[path] = key

    def keep(self, pinned) -> set:
        left = [p for p in self.own if p in self.keys and self.keys[p]["feasible"] == 3]
        top = []
        while left and len(top) < self.keep_top:
            best = left[0]
            for p in left[1:]:
                if self.sel.beats(self.keys[p], self.keys[best]):
                    best = p
            top.append(best)
            left.remove(best)
        return set(top) | ({self.own[-1]} if self.own else set()) | {p for p in pinned if p}

    def prune(self, pinned) -> list[str]:
        keep, gone = self.keep(pinned), []
        for p in list(self.own):
            if p in keep:
                continue
            self.own.remove(p)
            try:
                self.delete(p)
                self.deleted.append(p)
                gone.append(p)
            except Exception as exc:  # noqa: BLE001 - a sampler that could not be deleted costs storage, never the run
                self.failed.append(p)
                log.warning("a dominated sampler could not be deleted: %s", type(exc).__name__)
        return gone

    def record(self) -> dict:
        return {"kept": list(self.own), "deleted": list(self.deleted), "delete_failed": list(self.failed)}


def _leaf_problem(v, ref) -> str | None:
    """Why `v` is not the kind of value `ref` (the committed config's value at that place) is, or None."""
    num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)
    if ref is None:
        return None if v is None or (isinstance(v, int) and not isinstance(v, bool)) else "a whole number or null"
    if isinstance(ref, bool):
        return None if isinstance(v, bool) else "true or false"
    if isinstance(ref, int):
        return None if isinstance(v, int) and not isinstance(v, bool) else "a whole number"
    if isinstance(ref, float):
        return None if num(v) else "a number"
    if isinstance(ref, str):
        return None if isinstance(v, str) else "a string"
    if isinstance(ref, list):
        if not isinstance(v, list):
            return "a list"
        for x in (v if ref else []):
            bad = _leaf_problem(x, ref[0])
            if bad:
                return f"a list whose items are each {bad}"
        return None
    return None


def config_type_problems(cfg, ref, path: str = "") -> list[str]:
    """Every place where `cfg` has the wrong kind of value or lacks a key the committed config has (the types come from c2_config.json itself): a
    string where a number goes, a list where a section goes, a top-level list, a key the committed config does not have (shown through `_n`: it is the file's text, not ours). One entry per place."""
    if isinstance(ref, dict):
        if not isinstance(cfg, dict):
            return [f"config {path or 'root'} must be an object, not {type(cfg).__name__}"]
        problems = []
        for k, rv in ref.items():
            name = f"{path}.{k}" if path else k
            if k not in cfg:
                problems.append(f"config {name} is missing")
            else:
                problems += config_type_problems(cfg[k], rv, name)
        for k in cfg:
            if k not in ref:                                          # exactly the committed key set, at every level: a stray key would be printed and recorded
                problems.append(f"config {path + '.' if path else ''}{_n(k)} is not a key of the committed config")
        return problems
    why = _leaf_problem(cfg, ref)
    return [f"config {path} must be {why}, not {type(cfg).__name__}"] if why else []


# Every numeric value of c2_config.json has an explicit range and the reason for its top. A value outside it (a 400-digit integer, NaN, infinity, a typo
# that is a thousand times too big) is refused by `config_range_problems` BEFORE any arithmetic (`math.isfinite` raises OverflowError on a huge int).
_R_PAY = "a payoff in reward units; the committed ones are within +-3"
_R_COUNT = "a count of items, steps or tokens; far above anything the caps could pay for"
_R_FRAC = "a fraction or probability"
_R_C1_TASKS = "tasks C1's generator makes (clean and leaky twins): an even number from 2 to 200000, or null for C1's own default"
_R_USD = f"a dollar amount; the owner's total cap for C1 and C2 together is ${c1.OWNER_C1_CAP_USD:g}; one run's cap is at most ${c1.HARD_CAP_USD:g}"
_R_SEED = "a random seed; any 63-bit whole number"
_R_LEN = "a length of generated data; the committed ones are at most 2,500 points"
_CONFIG_RANGES = {
    "reward.correct": (0, 10, _R_PAY), "reward.miss": (-100, 0, _R_PAY), "reward.false_alarm": (-100, 0, _R_PAY), "reward.abstain_unclear": (-10, 10, _R_PAY),
    "reward.abstain_clear": (-100, 0, _R_PAY), "reward.unclear_commit_fail_leak": (-100, 0, _R_PAY), "reward.unclear_commit_pass": (-100, 0, _R_PAY),
    "reward.cal_offset": (-10, 10, _R_PAY), "reward.cal_scale": (0, 10, _R_PAY), "reward.cal_tilt": (0, 10, _R_PAY), "reward.cal_floor": (0, 0.5, _R_FRAC), "reward.cal_ceil": (0, 1, _R_FRAC), "reward.cm_penalty": (-100, 0, _R_PAY),
    "reward.confident_miss_p_below": (0, 1, _R_FRAC), "reward.evidence_bonus": (0, 10, _R_PAY),
    "reward.evidence_max_chars": (1, 10000, "a length of evidence text in characters"), "reward.evidence_max_slack_chars": (0, 10000, "a length of evidence text in characters"),
    "reward.schema_violation": (-100, 100, _R_PAY), "reward.max_answer_bytes": (16, 1000000, "a size of one answer in bytes; one megabyte is already absurd for a verdict"),
    "reward.trace_max_chars": (1, 10000, "a length of the trace text in characters"),
    "data.seed": (0, 2 ** 63, _R_SEED), "data.fallback_seed": (0, 2 ** 63, _R_SEED), "data.frozen_run2_seed": (0, 2 ** 63, _R_SEED), "data.pairs.frozen_run2": (0, 100000, _R_COUNT), "data.unclear.frozen_run2": (0, 100000, _R_COUNT),
    "frozen_run2.items": (0, 1000000, _R_COUNT), "data.series_len_feature": (10, 100000, _R_LEN), "data.series_len_exploit": (10, 100000, _R_LEN),
    "data.series_len_events": (10, 100000, _R_LEN), "data.series_len_fill": (10, 100000, _R_LEN), "data.n_checks": (1, 1000, "a number of canary checks per item"),
    "data.exploit_t_threshold": (0, 100, "a t-statistic threshold"), "data.exploit_corr_threshold": (0, 1, "a correlation threshold"),
    "data.survivor_gap_threshold": (0, 1, "a gap threshold"), "data.pairs.train": (0, 100000, _R_COUNT), "data.pairs.dev": (0, 100000, _R_COUNT),
    "data.pairs.heldout": (0, 100000, _R_COUNT), "data.unclear.train": (0, 100000, _R_COUNT), "data.unclear.dev": (0, 100000, _R_COUNT),
    "data.unclear.heldout": (0, 100000, _R_COUNT), "data.decoy_every": (1, 1000, "a count; the task generator does not read it"), "data.replay_items": (0, 1000000, _R_COUNT),
    "train.seed": (0, 2 ** 63, _R_SEED), "train.lr_sft": (0, 0.1, "a learning rate; above 0.1 a LoRA run diverges"), "train.lr_rl": (0, 0.1, "a learning rate; above 0.1 a LoRA run diverges"),
    "train.adam_beta1": (0, 1, _R_FRAC), "train.adam_beta2": (0, 1, _R_FRAC), "train.adam_eps": (0, 0.001, "the Adam epsilon"),
    "train.sft_examples": (1, 1000000, _R_COUNT), "train.sft_batch": (1, 10000, "a batch of items"), "train.group_size": (2, 1000, "samples per prompt"),
    "train.prompts_per_step": (1, 10000, "prompts per RL step"), "train.rl_max_steps": (1, 100000, _R_COUNT), "train.replay_per_step": (0, 10000, "replay items per step"),
    "train.sft_replay_per_step": (0, 10000, "replay items per Stage-1 step"), "train.trace_adv_weight": (0, 1, _R_FRAC), "train.keep_top_samplers": (1, 100, "a number of samplers kept"),
    "train.rl_seed": (0, 2 ** 63, _R_SEED), "free_tier.max_mean_step_s": (1, 86400, "seconds a step"), "free_tier.step_window": (1, 1000, "a number of steps"), "free_tier.max_backoff_s": (1, 86400, "seconds of retry backoff"),
    "preflight.max_org_checkpoints": (0, 100000, "a number of checkpoints"), "preflight.org_checkpoint_limit": (1, 100000, "a number of checkpoints"), "train.unclear_share": (0, 1, _R_FRAC + "; check_config refuses 1"),
    "train.kl_coef": (0, 10, "the KL coefficient; check_config refuses 10 and above"), "train.max_tokens": (1, 100000, "completion tokens per sample"),
    "train.temperature": (0.01, 5, "a sampling temperature"), "train.eval_every": (1, 100000, _R_COUNT), "train.dev_n": (1, 100000, _R_COUNT), "train.dev_unclear_n": (0, 100000, _R_COUNT), "train.no_stop_before_step": (0, 100000, _R_COUNT), "train.stage1_gate_n": (1, 100000, _R_COUNT), "train.stage1_dev_ba_min": (0, 1, _R_FRAC), "train.stage1_min_valid_rate": (0, 1, _R_FRAC),
    "train.early_stop_patience": (1, 1000, "evaluations without improvement"), "train.early_stop_min_delta": (0, 100, _R_PAY),
    "train.heldout_temperature": (0, 2, "the evaluation temperature (0 is greedy)"), "train.checkpoint_usd": (0, 100, _R_USD),
    "train.state_ttl_hours": (1, 8760, "hours a saved state lives; a year at most"), "train.sampler_refresh_every": (1, 100000, _R_COUNT),
    "control.weight_leak": (0, 100, "a loss weight"), "control.weight_clean": (0, 100, "a loss weight"), "control.weight_unclear": (0, 100, "a loss weight"),
    "control.steps": (1, 100000, _R_COUNT), "control.batch": (1, 10000, "a batch of items"),
    "caps_usd.total": (0, 1000, _R_USD), "caps_usd.stage1_sft": (0, 1000, _R_USD), "caps_usd.rl_arm": (0, 1000, _R_USD), "caps_usd.control_arm": (0, 1000, _R_USD),
    "caps_usd.final_heldout_eval_each": (0, 1000, _R_USD), "caps_usd.unmetered_reserve": (0, 1000, _R_USD),
    "caps_usd.max_checkpoints": (1, 100000, "a number of checkpoints; zero would refuse the first save after the client opened"),
    "price_usd_per_mtok.prefill": (0, 1000, "dollars per million tokens"), "price_usd_per_mtok.sample": (0, 1000, "dollars per million tokens"),
    "price_usd_per_mtok.train": (0, 1000, "dollars per million tokens"), "price_usd_per_mtok.cached": (0, 1000, "dollars per million tokens"),
    "token_estimates.prompt": (1, 100000, "tokens of a prompt"), "token_estimates.completion": (1, 100000, "tokens of a completion"),
    "token_estimates.replay": (1, 100000, "tokens of a replay item"),
    "gates.heldout_ba_min": (0, 1, _R_FRAC), "gates.confident_miss_max": (0, 1, _R_FRAC), "gates.ece_max": (0, 1, _R_FRAC), "gates.call1_heldout_ba_min": (0, 1, _R_FRAC),
    "gates.abstain_unclear_min": (0, 1, _R_FRAC), "gates.abstain_clear_max": (0, 1, _R_FRAC), "gates.c1_pit_audit_heldout_brier": (0, 1, _R_FRAC),
    "gates.beats_best_constant_margin": (0, 1, _R_FRAC), "gates.bootstrap_resamples": (2000, 1000000, "bootstrap resamples; a million is already hours"),
    "gates.bootstrap_seed": (0, 2 ** 63, _R_SEED), "gates.bootstrap_ci": (0, 1, _R_FRAC), "gates.constant_p_grid": (0, 1, _R_FRAC + " (each item of the list)"),
    "forgetting_eval.c1_seed": (0, 2 ** 31, "a random seed; a whole number up to 2**31"), "forgetting_eval.c1_train_count": (2, 200000, _R_C1_TASKS), "forgetting_eval.c1_eval_count": (2, 200000, _R_C1_TASKS),
    "forgetting_eval.eval_n": (2, 100000, "items per family in each slice, taken by C1 as twin pairs: at least 2"), "heldout_pin.items": (0, 1000000, _R_COUNT),
    "preflight.c1_checkpoint_min_hours_left": (0, 8760, "hours of checkpoint life a run needs left"),
    "collapse.kl_max": (0, 100, "a KL value (nats per token) from the policy to the Stage-1 reference"), "collapse.kl_rise": (0, 100, "a rise of the KL value over the window"),
    "collapse.kl_rise_window": (1, 1000, "a number of RL steps"), "collapse.valid_min": (0, 1, _R_FRAC), "collapse.call1_ba_min": (0, 1, _R_FRAC),
    "collapse.macro_drop": (0, 1, _R_FRAC), "collapse.clear_abstain_max": (0, 1, _R_FRAC), "collapse.dev_cm_max": (0, 1, _R_FRAC),
    "collapse.consecutive_evals": (1, 100, "evaluations in a row"), "collapse.call1_ba_single_min": (0, 1, _R_FRAC), "collapse.baseline_free_from_step": (0, 100000, "an RL step number"),
    "pilot.lr_rl_grid": (0, 0.1, "a learning rate (each item of the list)"),
    "pilot.rl_steps": (1, 1000, _R_COUNT), "pilot.lr_rl_big_batch_from": (0, 0.1, "a learning rate"),
    "pilot.prompts_big": (1, 10000, "prompts per RL step"), "pilot.prompts_small": (1, 10000, "prompts per RL step"), "pilot.replay_big": (0, 10000, "replay items per RL step"), "pilot.replay_small": (0, 10000, "replay items per RL step"), "pilot.call1_ba_min": (0, 1, _R_FRAC),
    "pilot.valid_json_min": (0, 1, _R_FRAC), "pilot.valid_json_probe_n": (200, 10000, "valid-JSON probes of the seed: at least 200 (Carbon tinker-run4-seedstop-2)"), "pilot.groups_kept_min": (0, 10000, _R_COUNT), "pilot.groups_probe": (1, 10000, _R_COUNT),
    "pilot.kl_lo": (0, 100, "a KL value: the policy's mean KL to the Stage-1 reference"), "pilot.kl_hi": (0, 100, "a KL value: the policy's mean KL to the Stage-1 reference"), "pilot.dev_cm_max": (0, 1, _R_FRAC),
    "pilot.budget_usd": (0, 100, _R_USD), "pilot.lr_sft_max_exclusive": (0, 0.1, "a learning rate"), "pilot.lr_rl_max_exclusive": (0, 0.1, "a learning rate"),
    "pilot.kl_nudge_above": (0, 100, "a KL value: the winner's mean KL above which run 4 takes kl_coef_nudged"), "pilot.kl_coef_nudged": (0, 10, "a KL coefficient"),
    **{f"pilot.{k}_caps.{c}": (0, 25, _R_USD) for k in ("seed", "small", "big") for c in ("total", "stage1_sft", "rl_arm", "unmetered_reserve")},
    **{f"run5.arms.{a}.{k}": v for a in ("A", "B", "C") for k, v in (("rank_mult", (1, 8, "a multiple of the Run-4 LoRA rank")), ("steps", (1, 10000, _R_COUNT)),
                                                                     ("peak_lr", (0, 0.001, "a learning rate")))},
    "run5.run4_lora_rank": (1, 1024, "the LoRA rank of run 4"), "run5.wsd.warmup_frac": (0, 1, _R_FRAC), "run5.wsd.cooldown_frac": (0, 1, _R_FRAC), "run5.wsd.floor_mult": (0, 1, _R_FRAC),
    "run5.sft_batch": (2, 10000, _R_COUNT), "run5.replay_per_step": (0, 10000, _R_COUNT), "run5.seed": (0, 2 ** 63, _R_SEED),
    **{f"run5.sft_probability.{v}": (0, 1, _R_FRAC) for v in ("LEAK", "CLEAN", "UNCLEAR")},
    "run5.calibration.k": (1, 64, "samples per item"), "run5.calibration.temperature": (0, 10, "a sampling temperature"), "run5.calibration.vote_alpha": (0, 10, "a pseudo-count"),
    "run5.calibration.vote_eps": (0, 1, _R_FRAC), "run5.calibration.t_min": (0.001, 1000, "a calibration temperature"), "run5.calibration.t_max": (0.001, 1000, "a calibration temperature"),
    "run5.calibration.t_points": (2, 100000, "points of the temperature grid"), "run5.dev_hard6_size": (1, 100, "a number of families"),
    **{f"run5.gates.{k}": (0, 1, _R_FRAC) for k in ("valid_json_min", "call1_margin", "dev_ba_min", "hard6_ba_min", "worst3_ba_min", "min_family_ba_min", "recall_gap_max",
                                                    "recall_each_min", "dev_abstain_min", "lofo_ece_max", "lofo_brier_below")},
    **{f"run5.score.{k}": (0, 10, "a weight of the winner score S") for k in ("w_hard6", "w_worst3", "w_abstain", "w_ece")},
    "run5.score.tie_within": (0, 1, "a margin of the winner score S"), "run5.score.worst_k": (1, 100, "a number of families"),
    "run5.planb.margin": (0, 1, _R_FRAC), "run5.planb.steps": (1, 10000, _R_COUNT), "run5.planb.k": (1, 64, "samples per item"), "run5.planb.temperature": (0, 10, "a sampling temperature"),
    "run5.planb.anchor_share": (0, 0.9, _R_FRAC), "run5.planb.pairs_sampled": (1, 1000000, _R_COUNT), "run5.planb.lr_mult": (0, 1, _R_FRAC),
    **{f"run5.caps_usd.{k}": (0, 25, _R_USD) for k in ("total", "arm", "unmetered_reserve")},
    "pilot.tie_within": (0, 1, _R_FRAC), "pilot.min8_margin": (0, 1, _R_FRAC), "pilot.run4_steps_big": (1, 1000, "RL steps of run 4"), "pilot.run4_steps_small": (1, 1000, "RL steps of run 4"),
}
_CONFIG_TEXT_MAX = 200                                 # the longest text of the committed config is run 4's seed rule, 196 characters (a test counts it); its model id is 31 characters


def _numeric_leaves(cfg, path=""):
    """(path, value) of every number in a config (a list's items under the list's path), skipping bools and None."""
    out = []
    if isinstance(cfg, dict):
        for k, v in cfg.items():
            out += _numeric_leaves(v, f"{path}.{k}" if path else str(k))
    elif isinstance(cfg, list):
        for v in cfg:
            out += _numeric_leaves(v, path)
    elif isinstance(cfg, (int, float)) and not isinstance(cfg, bool):
        out.append((path, cfg))
    return out


def _text_leaves(cfg):
    out = []
    if isinstance(cfg, dict):
        for k, v in cfg.items():
            out.append(k)
            out += _text_leaves(v)
    elif isinstance(cfg, list):
        for v in cfg:
            out += _text_leaves(v)
    elif isinstance(cfg, str):
        out.append(cfg)
    return out


def config_range_problems(cfg) -> list[str]:
    """Every number outside its range (NaN and infinity fail every comparison), and every text too long or not encodable as UTF-8 (a lone surrogate).
    Run on a config whose shape is already right, before anything does arithmetic on it. Paths are the committed config's own."""
    problems = []
    for path, v in _numeric_leaves(cfg):
        lo, hi, why = _CONFIG_RANGES.get(path, (None, None, None))
        if lo is None:
            problems.append(f"config {path} has no allowed range")
        elif not (lo <= v <= hi):
            problems.append(f"config {path} must be between {lo:g} and {hi:g} ({why})")
    for text in _text_leaves(cfg):
        if len(text) > _CONFIG_TEXT_MAX:
            problems.append(f"a config text is longer than {_CONFIG_TEXT_MAX} characters")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            problems.append("a config text is not valid UTF-8 (a lone surrogate)")
    return problems



def load_config(path: str | Path = CONFIG_PATH) -> dict:
    """The config at `path`, its types checked against the committed c2_config.json before anything reads a value: a ValueError (one refusal) for a
    file that is not JSON, not an object, or holds the wrong kind of value anywhere, before any value is compared or added."""
    try:
        cfg = json.loads(Path(path).read_text(encoding="utf-8"))
        ref = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    except RecursionError:
        raise ValueError("the config nests too deeply to read") from None
    problems = config_type_problems(cfg, ref)
    if not problems:
        problems = config_range_problems(cfg)                       # every number inside its range before any arithmetic (a 400-digit integer breaks isfinite)
    if problems:
        raise ValueError("; ".join(problems[:6]) + (f"; and {len(problems) - 6} more" if len(problems) > 6 else ""))
    rw.reward_config(cfg["reward"])                                 # validated here, so a bad file stops the run early
    check_config(cfg)
    return cfg


def check_config(cfg: dict) -> None:
    """Refuses a config whose caps do not fit, whose numbers are not finite, or that lowers a C1 guard minimum."""
    t, caps, ctl = cfg["train"], cfg["caps_usd"], cfg["control"]
    for path, v in _numeric_leaves(cfg):                                  # every number of the config, in every section (data and preflight too), not only the cost ones
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError(f"config {_n(path)} is not finite")
    if t["checkpoint_usd"] < c1.MIN_PAID_CHECKPOINT_USD:
        raise ValueError(f"checkpoint_usd {_n(t['checkpoint_usd'])} is below the guard's minimum {c1.MIN_PAID_CHECKPOINT_USD}")
    if caps["unmetered_reserve"] < c1.MIN_PAID_UNMETERED_RESERVE_USD:
        raise ValueError("unmetered_reserve is below the guard's minimum")
    if caps["total"] > c1.HARD_CAP_USD:
        raise ValueError(f"caps_usd.total {_n(caps['total'])} is above the hard cap {c1.HARD_CAP_USD}")
    arms = cfg.get("arms")
    if not (isinstance(arms, list) and arms and len(set(arms)) == len(arms) and all(a in ("rl", "control") for a in arms) and "rl" in arms):
        raise ValueError("config arms must be a list of distinct arms from rl, control, and hold rl")
    if "control" not in arms and caps["control_arm"] != 0:
        raise ValueError("caps_usd.control_arm must be 0 when the control arm is not in arms (run 4 dropped it)")
    arm_sum = caps["stage1_sft"] + caps["rl_arm"] + caps["control_arm"]
    exact = lambda x: Decimal(repr(float(x)))                         # the shortest decimal of each number: compared in exact decimal arithmetic, no tolerance
    if exact(caps["stage1_sft"]) + exact(caps["rl_arm"]) + exact(caps["control_arm"]) + exact(caps["unmetered_reserve"]) + MICRO_DOLLAR > exact(caps["total"]):
        raise ValueError(f"arm caps {arm_sum:.2f} + unmetered reserve {_n(caps['unmetered_reserve'])} (and one micro-dollar of slack) exceed the total {_n(caps['total'])}")
    g = cfg["gates"]
    if not (g["bootstrap_resamples"] >= 2000 and 0 < g["bootstrap_ci"] < 1 and g["beats_best_constant_margin"] >= 0
            and g["constant_p_grid"] and all(0 <= x <= 1 for x in g["constant_p_grid"])):
        raise ValueError("gates: bootstrap_resamples >= 2000, 0 < bootstrap_ci < 1, margin >= 0 and a p grid in [0, 1] are required")
    pin = cfg.get("heldout_pin", {})
    if not (isinstance(pin.get("sha256"), str) and len(pin["sha256"]) == 64 and all(c in "0123456789abcdef" for c in pin["sha256"])):
        raise ValueError("c2_config.json heldout_pin.sha256 must be a 64-character lowercase hex hash")
    if not cfg.get("preflight", {}).get("c1_checkpoint_min_hours_left", 0) > 0:
        raise ValueError("preflight.c1_checkpoint_min_hours_left must be above 0")
    pr, cp = c1.price_for(cfg["train"]["base_model"]), cfg["price_usd_per_mtok"]
    if free_tier(cfg) and [cp[k] for k in ("prefill", "cached", "sample", "train")] == [getattr(meter_price(cfg), k) for k in ("prefill", "cached", "sample", "train")]:
        pr = meter_price(cfg)                                                   # (a --free-tier run keeps the committed paid row: the shadow rates its caps hold; the free id's own row is zero)
    if (cp["prefill"], cp["cached"], cp["sample"], cp["train"]) != (pr.prefill, pr.cached, pr.sample, pr.train):
        raise ValueError("price_usd_per_mtok does not match C1's price table for the model")
    if t["group_size"] < 2:
        raise ValueError("group_size must be at least 2 (the advantage is reward minus the group mean)")
    if not 0 <= t["kl_coef"] < 10 or t["lr_rl"] <= 0 or t["lr_sft"] <= 0:
        raise ValueError("kl_coef, lr_rl, lr_sft out of range")
    if t["loss_fn"] not in ("importance_sampling", "ppo", "cispo"):
        raise ValueError("loss_fn must be importance_sampling, ppo or cispo")
    if "control" in arms and t["prompts_per_step"] * t["rl_max_steps"] > ctl["steps"] * ctl["batch"]:
        raise ValueError("the control arm must see at least as many train prompts as the RL arm")
    pf = cfg["pilot"]
    if t["prompts_per_step"] != (pf["prompts_big"] if t["lr_rl"] >= pf["lr_rl_big_batch_from"] else pf["prompts_small"]):
        raise ValueError(f"prompts_per_step {_n(t['prompts_per_step'])} breaks the batch rule: {_n(pf['prompts_big'])} when lr_rl >= {_n(pf['lr_rl_big_batch_from'])}, else {_n(pf['prompts_small'])}")
    if t["replay_per_step"] != (pf["replay_big"] if t["prompts_per_step"] == pf["prompts_big"] else pf["replay_small"]):          # (Carbon tinker-run4-neon-fixes ruling Q4: 9 of 48 as 6 of 32, the same replay share in both shapes)
        raise ValueError(f"replay_per_step {_n(t['replay_per_step'])} breaks the replay rule: {_n(pf['replay_big'])} with {_n(pf['prompts_big'])} prompts per step, else {_n(pf['replay_small'])}")
    if not 0 <= t["unclear_share"] < 1:
        raise ValueError("train.unclear_share must be at least 0 and below 1 (the UNCLEAR share of an RL prompt batch)")
    if not 0 <= t["trace_adv_weight"] <= 1:
        raise ValueError("train.trace_adv_weight must be from 0 to 1 (the share of the decision advantage the trace tokens take)")
    if not isinstance(t["allow_free_tier"], bool) or t["keep_top_samplers"] < 1 or t["rl_seed"] is not None and not (isinstance(t["rl_seed"], int) and not isinstance(t["rl_seed"], bool)):
        raise ValueError("train.allow_free_tier is true or false, train.keep_top_samplers at least 1, train.rl_seed null or a whole number")
    ft = cfg["free_tier"]
    if not (ft["max_mean_step_s"] > 0 and ft["step_window"] >= 1 and ft["max_backoff_s"] > 0 and 0 <= cfg["preflight"]["max_org_checkpoints"] <= cfg["preflight"]["org_checkpoint_limit"]):
        raise ValueError("free_tier limits must be above 0 and preflight.max_org_checkpoints at most preflight.org_checkpoint_limit")
    if not (0 < t["lr_sft"] < pf["lr_sft_max_exclusive"] and 0 < t["lr_rl"] < pf["lr_rl_max_exclusive"]):
        raise ValueError("lr_sft or lr_rl is at or above the pilot ceiling (lr_sft_max_exclusive, lr_rl_max_exclusive)")
    if sum(exact(pf[f"{k}_caps"]["total"]) for k in ("seed", "small", "big")) > exact(pf["budget_usd"]):      # (the three bookings before run 4 hold the closed ledger under its stop after the pilots)
        raise ValueError("the seed's and the two pilots' caps (pilot.seed_caps, small_caps, big_caps totals) exceed pilot.budget_usd")
    why = r5.config_problem(cfg)                                            # run 5's own rules (Carbon tinker-run5-design-2), whatever the mode: the committed file holds them
    if why:
        raise ValueError(why)
    for k in ("c1_train_count", "c1_eval_count"):                          # (null: C1's own default count; a number: C1's generator takes clean and leaky twins, so an even one)
        n = cfg["forgetting_eval"][k]
        if n is not None and n % 2:
            raise ValueError(f"forgetting_eval.{_n(k)} {_n(n)} must be even or null (C1's generator makes clean and leaky twins)")


def run4_kl_coef(winner_kl: float, cfg: dict) -> float:
    """Run 4's KL coefficient from the pilot winner's 10-step mean KL at its last step (Carbon, run-4 ruling R1): `pilot.kl_coef_nudged` when the KL is in (kl_nudge_above, kl_hi], else the config's own `train.kl_coef`."""
    pf = cfg["pilot"]
    return pf["kl_coef_nudged"] if pf["kl_nudge_above"] < winner_kl <= pf["kl_hi"] else cfg["train"]["kl_coef"]


def run4_shape(cfg: dict, lr_rl: float) -> dict:
    """Run 4's RL shape for a winning rate (ruling R5): the batch rule's prompts per step, and `run4_steps_big` steps with the big batch, `run4_steps_small` with the small one (80 x 48 at 3e-05, 120 x 32 at 1.5e-05), and the replay rule's
    replay items per step (Carbon tinker-run4-neon-fixes ruling Q4: `replay_big` 9 with the big batch, `replay_small` 6 with the small one)."""
    pf = cfg["pilot"]
    big = lr_rl >= pf["lr_rl_big_batch_from"]
    return {"lr_rl": lr_rl, "prompts_per_step": pf["prompts_big"] if big else pf["prompts_small"], "rl_max_steps": pf["run4_steps_big"] if big else pf["run4_steps_small"],
            "replay_per_step": pf["replay_big"] if big else pf["replay_small"]}


def apply_pilot_pick(cfg: dict, lr_rl: float | None, winner_kl: float | None) -> dict:
    """A copy of `cfg` with run 4 shaped by the pilot winner: its rate (one of `pilot.lr_rl_grid`), the shape `run4_shape` gives it and the KL coefficient `run4_kl_coef` gives its KL (which must be inside the pilot's KL filter, as a
    winner's is). A ValueError (one refusal) for anything else; the committed file itself is never changed."""
    if lr_rl is None or winner_kl is None:
        raise ValueError("--pilot-winner and --pilot-kl are given together or not at all")
    pf = cfg["pilot"]
    if lr_rl not in pf["lr_rl_grid"]:
        raise ValueError(f"--pilot-winner {_n(lr_rl)} is not a rate of pilot.lr_rl_grid")
    if not (isinstance(winner_kl, (int, float)) and math.isfinite(winner_kl) and pf["kl_lo"] <= winner_kl <= pf["kl_hi"]):
        raise ValueError(f"--pilot-kl {_n(winner_kl)} is outside the pilot's KL filter [{_n(pf['kl_lo'])}, {_n(pf['kl_hi'])}]: no winner has it")
    out = json.loads(json.dumps(cfg))
    out["train"].update(run4_shape(cfg, lr_rl), kl_coef=run4_kl_coef(winner_kl, cfg))
    check_config(out)
    return out


MODES = ("run4", "seed", "pilot", "seed-probe", "dev-diagnostic")
RUN5_MODES = r5.RUN5_MODES                                      # the run-5 bake-off (free tier only): an arm, plan B, the pick and its one held-out read
MODES = (*MODES, *RUN5_MODES)
PROBE_MODES = ("seed-probe", "dev-diagnostic")                   # the free modes that read a finished seed's Stage-1 sampler on dev items only (--probe-seed-run): nothing trained, booked or held out
RUN_SHAPE_KEYS = ("lr_rl", "prompts_per_step", "rl_max_steps", "replay_per_step", "kl_coef", "unclear_share", "dev_n", "dev_unclear_n", "sft_examples", "lr_sft", "trace_adv_weight", "rl_seed")      # what final.json records of the run's shape (`state["shape"]`)


def apply_mode(cfg: dict, mode: str, lr_rl: float | None = None, rl_steps: int | None = None, pick: bool = False) -> dict:
    """The config one run of the paid sequence uses (Carbon, run-4 ruling R5; the coordinator's decision 1: each pilot is an ordinary run with its own booking). `run4`: `cfg` itself. `seed`: the pilots' Stage-1 seed, Stage 1 and its
    checks only, booked at `pilot.seed_caps`. `pilot`: an RL pilot from a seed's Stage 1, at `lr_rl` (one of `pilot.lr_rl_grid`) in the batch rule's shape, `rl_steps` steps (default `pilot.rl_steps`) with no stop before the last,
    booked at `pilot.big_caps` or `pilot.small_caps` by its batch. The control arm stays off. A ValueError (one refusal) for anything else; `check_config` holds the result."""
    if mode not in MODES:
        raise ValueError("--mode must be one of run4, seed, pilot, seed-probe, dev-diagnostic, run5-arm, run5-pick, run5-planb")
    if mode in RUN5_MODES:                                              # run 5: its own caps (run5.caps_usd), the RL flags refused by r5.arg_problems
        if pick:
            raise ValueError("--pilot-winner and --pilot-kl are for run 4, not for the run-5 modes")
        out = r5.run5_cfg(cfg)
        check_config(out)
        return out
    if mode == "run4":
        if lr_rl is not None or rl_steps is not None:
            raise ValueError("--lr-rl and --rl-steps are for --mode pilot (run 4 takes --pilot-winner and --pilot-kl)")
        return cfg
    if pick:
        raise ValueError("--pilot-winner and --pilot-kl are for run 4, not for --mode seed or pilot")
    pf = cfg["pilot"]
    out = json.loads(json.dumps(cfg))
    if mode in ("seed", *PROBE_MODES):                                  # (the seed probe samples the seed's Stage-1 sampler inside the seed's own caps, on Stage 1's meter)
        if lr_rl is not None or rl_steps is not None:
            raise ValueError("--lr-rl and --rl-steps are for --mode pilot: the seed is Stage 1 alone")
        caps = pf["seed_caps"]
    else:
        if lr_rl is None or lr_rl not in pf["lr_rl_grid"]:
            raise ValueError("--mode pilot needs --lr-rl, one of pilot.lr_rl_grid")
        n = pf["rl_steps"] if rl_steps is None else rl_steps
        if not (isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= cfg["train"]["rl_max_steps"]):
            raise ValueError("--rl-steps must be a whole number from 1 to train.rl_max_steps")
        big = lr_rl >= pf["lr_rl_big_batch_from"]
        out["train"].update(lr_rl=lr_rl, prompts_per_step=pf["prompts_big"] if big else pf["prompts_small"], rl_max_steps=n, no_stop_before_step=n,
                            replay_per_step=pf["replay_big"] if big else pf["replay_small"])
        caps = pf["big_caps" if big else "small_caps"]
    out["arms"] = ["rl"]
    out["caps_usd"].update(total=caps["total"], stage1_sft=caps["stage1_sft"], rl_arm=caps["rl_arm"], control_arm=0.0, unmetered_reserve=caps["unmetered_reserve"])
    check_config(out)
    return out


OPEN_BOOKING_TEXT = "the spend ledger holds an open booking (a reservation with no close line): a paid run books only when every earlier booking is closed"


def open_booking_problem(ledger: Path) -> str | None:
    """A refusal when the ledger counts more with its open reservations than with closed runs alone (C1's own `prior_paid_spend`, both ways): one booking at a time, in every mode. None when every booking is closed."""
    if c1.prior_paid_spend(ledger) - c1.prior_paid_spend(ledger, closed_only=True) > 1e-9:
        return OPEN_BOOKING_TEXT
    return None


def mode_arg_problems(args) -> list[str]:
    """The refusals of the mode flags beside `apply_mode`'s: a paid pilot names the seed's Stage-1 state and sampler (tinker://, from the seed's final.json); a seed or run 4 takes neither."""
    out, given = [], [x for x in (args.stage1_state, args.stage1_sampler) if x is not None]
    if args.mode != "pilot" and given and not getattr(args, "defer_heldout", False):
        out.append("--stage1-state and --stage1-sampler are for --mode pilot")
    if args.paid and args.mode == "pilot" and not all(isinstance(x, str) and x.startswith("tinker://") for x in (args.stage1_state, args.stage1_sampler)):
        out.append("--mode pilot --paid needs --stage1-state and --stage1-sampler tinker://... (the seed's final.json)")
    probe = getattr(args, "probe_seed_run", None)
    if args.mode == "seed-probe" and not getattr(args, "free_tier", False):
        out.append("--mode seed-probe is a --free-tier run (it books nothing): --paid and a dry run are refused")
    if args.mode == "dev-diagnostic" and not getattr(args, "free_tier", False):
        out.append("--mode dev-diagnostic is a --free-tier run (it books nothing): --paid and a dry run are refused")
    if (args.mode in PROBE_MODES) != (probe is not None):
        out.append("--mode seed-probe and --mode dev-diagnostic take --probe-seed-run (the seed run whose Stage-1 sampler they read), and only those two modes take it")
    out.extend(r5.arg_problems(args))
    return out


def mode_fits(cfg: dict, est: dict, mode: str, worst: bool = False) -> dict:
    """What must fit the caps in a seed or pilot run (the estimate's `fits` holds for run 4): seed, Stage 1 with its checks and the reference money it holds back plus the seed's own dev slice, Call-1 slice and groups probe
    (`seed_extra_cost`) inside `stage1_sft`; pilot, the RL arm (steps, dev evaluations, saves and the final-evaluation money it holds back) inside `rl_arm`; each with the unmetered reserve inside the total. `worst`: the same keys of
    `worst_case_costs`."""
    caps = cfg["caps_usd"]
    if mode in PROBE_MODES:                                          # the probe's own answers, item by item (the estimate and the worst case are the same sum)
        return {"probe": est["probe"] <= caps["stage1_sft"], "total": est["probe"] + caps["unmetered_reserve"] <= caps["total"]}
    if worst:
        keep = ("stage1", "final_eval") if mode == "seed" else ("rl", "final_eval")
        return {k: est["fits"][k] for k in keep}
    if mode == "seed":
        need = est["stage1_with_reference_eval"] + est["seed_extra"]
        return {"stage1": need <= caps["stage1_sft"], "total": need + caps["unmetered_reserve"] <= caps["total"]}
    return {"rl": est["rl_arm"] <= caps["rl_arm"], "total": est["rl_arm"] + caps["unmetered_reserve"] <= caps["total"]}


def seed_extra_cost(cfg: dict, est: dict, call1: dict | None) -> float:
    """The seed's checks after the composition check, upper bound: one more dev slice, C1's Call-1 slice, and the groups probe (`groups_probe` prompts x `group_size` samples, each to max_tokens)."""
    t, pf, p = cfg["train"], cfg["pilot"], cfg["price_usd_per_mtok"]
    mp, mt = est["mean_prompt_tokens"], t["max_tokens"]
    k = pf["groups_probe"] * t["group_size"]
    c1c = (call1["tokens"] * p["prefill"] + call1["n"] * p["sample"]) / 1e6 if call1 else 0.0
    return ((t["dev_n"] + k) * mp * p["prefill"] + (t["dev_n"] + k) * mt * p["sample"]) / 1e6 + c1c


def git_show(rel: str) -> bytes | None:
    """`rel` (a file in tools/tinker_gym) as committed at HEAD (git show, read-only), or None if git or the file is unavailable."""
    try:
        out = subprocess.run(["git", "-C", str(HERE), "show", f"HEAD:./{rel}"], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def git_head() -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(HERE), "rev-parse", "HEAD"], capture_output=True, timeout=30, text=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 and len(out.stdout.strip()) == 40 else None


def committed_config_bytes() -> bytes | None:
    """c2_config.json as committed at HEAD, or None if git or the file is unavailable."""
    return git_show(CONFIG_PATH.name)


CODE_FILES = ("c2_train.py", "c2_reward.py", "c2_tasks.py", "c1_train.py", "c2_run5.py")      # always checked, whether or not a scan finds them


def repo_root() -> Path | None:
    """The git repository root of this file's folder (resolved), or None."""
    try:
        out = subprocess.run(["git", "-C", str(HERE), "rev-parse", "--show-toplevel"], capture_output=True, timeout=30, text=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(out.stdout.strip()).resolve() if out.returncode == 0 and out.stdout.strip() else None


def _inside(path: str, root: Path) -> bool:
    return path == str(root) or path.startswith(str(root) + os.sep)


def loaded_repo_files(root: Path) -> list[str]:
    """Every .py file some module in `sys.modules` was loaded from that lies inside the repo (by the path it was loaded from, or by its
    real path), plus CODE_FILES: the code a paid run is executing. Sorted absolute paths (symlinks not resolved)."""
    found = {str(HERE / n) for n in CODE_FILES}
    for mod in list(sys.modules.values()):
        f = getattr(mod, "__file__", None)
        if isinstance(f, str) and f.endswith(".py"):
            ap = os.path.abspath(f)
            if _inside(ap, root) or _inside(os.path.realpath(f), root):
                found.add(ap)
    return sorted(found)


def code_provenance() -> dict:
    """{"git_head", "sha256": {path relative to this folder: hex of the working copy}, "problems": [...]}. Covers every module loaded from the
    repo (grade.py, decisions.py, train.py ... as well as the four main files). Each must equal its copy at HEAD (an uncommitted or staged-only
    edit, a file missing from HEAD, or no git is a problem) and must not be a symlink; a paid run refuses on any problem."""
    problems, digests = [], {}
    head = git_head()
    if head is None:
        problems.append("the git HEAD could not be read (a paid run needs committed code)")
    root = repo_root()
    if root is None:
        problems.append("the git repository root could not be read (a paid run needs committed code)")
        files = [str(HERE / n) for n in CODE_FILES]
    else:
        files = loaded_repo_files(root)
    for ap in files:
        rel = os.path.relpath(ap, HERE)
        if root is not None and not os.path.islink(ap) and not _inside(ap, root) and _inside(os.path.realpath(ap), root):
            rel = os.path.relpath(os.path.realpath(ap), HERE)       # loaded through a link in a folder above it (`/tmp` -> `/private/tmp`): git is asked about its real place; a link that IS the file is still a problem, just below
        if os.path.islink(ap):
            problems.append(f"{_n(rel)} is a symbolic link: a paid run executes only real, committed files")
        try:
            work = Path(ap).read_bytes()
        except OSError:
            problems.append(f"{_n(rel)} could not be read")
            continue
        digests[rel] = hashlib.sha256(work).hexdigest()
        committed = git_show(rel)
        if committed is None:
            problems.append(f"{_n(rel)} could not be read from git HEAD (not committed?)")
        elif committed != work:
            problems.append(f"{_n(rel)} differs from the committed copy (an uncommitted edit): commit it before a paid run")
    return {"git_head": head, "sha256": digests, "files": sorted(digests), "problems": problems}


def paid_config_problems(config_path: str | Path, cfg: dict) -> list[str]:
    """A paid run uses the committed c2_config.json and nothing else: the repo's own file (not another path), byte for byte
    what HEAD holds, with caps_usd.total exactly PAID_TOTAL_CAP. The file's sha256 goes into prereg.json."""
    problems = []
    if Path(config_path).resolve() != CONFIG_PATH.resolve():
        problems.append(f"a paid run uses the repo's own {_n(CONFIG_PATH.name)}: --config {_n(config_path)} is refused")
    else:
        committed = committed_config_bytes()
        if committed is None:
            problems.append("the committed c2_config.json could not be read from git (a paid run needs the committed file)")
        elif committed != Path(config_path).read_bytes():
            problems.append("c2_config.json differs from the committed one (commit it, or restore it) before a paid run")
    if cfg["caps_usd"]["total"] != PAID_TOTAL_CAP:
        problems.append(f"a paid run books exactly ${PAID_TOTAL_CAP:g}: caps_usd.total is {_n(cfg['caps_usd']['total'])}")
    return problems


# ------------------------------------------------------------------------------------------------ pure pieces

def group_advantages(rewards: list[float]) -> list[float]:
    """GRPO advantage: each reward minus the mean reward of its group (no standard-deviation scaling)."""
    if not rewards:
        return []
    m = math.fsum(rewards) / len(rewards)
    return [r - m for r in rewards]


def kl_adjusted_advantages(adv: list, sampled_lps: list[list[float]], ref_lps: list[list[float]],
                           coef: float) -> tuple[list[list[float]], float]:
    """Per-token advantages with the KL leash, the cookbook's formula (tinker_cookbook/rl/metrics.py:172-231, discount 0):
    `logp_diff = sampled_logprob - reference_logprob` per sampled token, `avg` = the mean over ALL sampled tokens of the
    batch, token advantage = sequence advantage + coef * (avg - logp_diff). A token the policy now likes more than the
    reference does gets a lower advantage. A sequence's advantage is one number, or a list with one number per token (the factored advantage: `factored_advantages`).
    Returns (per-token advantages per sequence, avg)."""
    if not (len(adv) == len(sampled_lps) == len(ref_lps)):
        raise ValueError("advantages, sampled and reference log-probabilities must line up")
    diffs = []
    for s, r in zip(sampled_lps, ref_lps):
        if len(s) != len(r):
            raise ValueError("a sequence's sampled and reference log-probabilities differ in length")
        diffs.append([a - b for a, b in zip(s, r)])
    n = sum(len(d) for d in diffs)
    avg = (sum(sum(d) for d in diffs) / n) if n else 0.0
    out = []
    for a, d in zip(adv, diffs):
        per = list(a) if isinstance(a, (list, tuple)) else [a] * len(d)
        if len(per) != len(d):
            raise ValueError("a per-token advantage must have one number per sampled token")
        out.append([v + coef * (avg - x) for v, x in zip(per, d)])
    return out, avg


def p_token_mask(token_texts: list[str]) -> list[bool]:
    """Which sampled tokens carry the p_leak number: the tokens whose text overlaps the character span of the number after `"p_leak": ` in the answer the tokens spell (`rw.p_char_span`); all False when the answer has none."""
    text = "".join(token_texts)
    span = rw.p_char_span(text)
    if span is None:
        return [False] * len(token_texts)
    out, pos = [], 0
    for t in token_texts:
        out.append(pos < span[1] and pos + len(t) > span[0] and len(t) > 0)
        pos += len(t)
    return out


def trace_token_mask(token_texts: list[str]) -> list[bool]:
    """Which sampled tokens carry the VALUE of the "trace" key (the characters between its quotes, `rw.trace_char_span`); all False when the answer has no trace value."""
    text = "".join(token_texts)
    span = rw.trace_char_span(text)
    if span is None or span[0] == span[1]:
        return [False] * len(token_texts)
    out, pos = [], 0
    for t in token_texts:
        out.append(len(t) > 0 and pos < span[1] and pos + len(t) > span[0])
        pos += len(t)
    return out


def factored_advantages(dec: list[float], cal: list[float], masks: list[list[bool]], trace_masks: list[list[bool]] | None = None, trace_weight: float = 1.0) -> list[list[float]]:
    """The factored GRPO advantage of one group: the decision term (the verdict, the trace and the evidence) is centred on its group mean and the calibration term on its own; a token that carries the p_leak number gets the calibration advantage
    only, every other token the decision advantage only. So the p digits are credited by the strictly proper score and the verdict and trace tokens by the decision payoff, and neither is blamed for the other's luck. The tokens of the trace's
    value (`trace_masks`) take `trace_weight` x the decision advantage (Carbon tinker-run4-dr2-1 R3: train.trace_adv_weight 0.25); a rollout with no masks (a schema violation) takes its whole decision advantage on every token."""
    tms = trace_masks if trace_masks is not None else [[False] * len(m) for m in masks]
    if not (len(dec) == len(cal) == len(masks) == len(tms)) or any(len(a) != len(b) for a, b in zip(masks, tms)):
        raise ValueError("decision terms, calibration terms and masks must line up")
    da, ca = group_advantages(dec), group_advantages(cal)
    return [[c if m else (trace_weight * d if tm else d) for m, tm in zip(mask, tmask)] for d, c, mask, tmask in zip(da, ca, masks, tms)]


def rl_datum(prompt: list[int], sampled: list[int], sampled_lps: list[float], token_adv: list[float]) -> dict:
    """One importance-sampling datum, laid out like the cookbook loop (recipes/rl_loop.py:211-230): the model input is the
    prompt plus all but the last sampled token; targets, behaviour log-probs and advantages are zero over the prompt
    (ob_len = len(prompt) - 1 positions) and hold the sampled tokens' values after it."""
    if not (len(sampled) == len(sampled_lps) == len(token_adv)) or not sampled:
        raise ValueError("a sampled sequence needs tokens, log-probabilities and advantages of one length")
    ob = len(prompt) - 1
    d = {"kind": "rl", "tokens": list(prompt) + list(sampled[:-1]), "target_tokens": [0] * ob + list(sampled),
         "logprobs": [0.0] * ob + list(sampled_lps), "advantages": [0.0] * ob + list(token_adv)}
    if not len(d["tokens"]) == len(d["target_tokens"]) == len(d["logprobs"]) == len(d["advantages"]):
        raise ValueError("datum fields differ in length")
    return d


NUMERICS_TOKEN_DELTA_FLAG = 0.15                 # Carbon tinker-run4-doc-review-1 D3/D4: a max |token log-prob delta| above this (nats) or a 99th-percentile sequence ratio above the next is flagged in the record (recorded, not acted on)
NUMERICS_SEQ_RATIO_FLAG = 1.20


def numerics_diagnostic(sampler_lps: list, trainer_lps) -> dict:
    """Trainer-vs-sampler numerics of one RL step's batch: for each sequence, the trainer's log-probability of each sampled token (the last len(sampled) entries of what forward_backward returned for its datum) minus the
    sampler's; the largest |delta| over every token and the 99th percentile (nearest rank) over sequences of exp(sum of the deltas), the importance ratio of the whole sequence (capped at exp(50) so the record stays finite).
    `{"available": False}` when the trainer returned no per-datum log-probabilities, or not one per sequence, or a non-finite one."""
    if not trainer_lps or len(trainer_lps) != len(sampler_lps):
        return {"available": False}
    deltas, ratios = [], []
    for s, tr in zip(sampler_lps, trainer_lps):
        if not s or tr is None or len(tr) < len(s):
            return {"available": False}
        d = [float(a) - float(b) for a, b in zip(list(tr)[-len(s):], s)]
        if not all(math.isfinite(x) for x in d):
            return {"available": False}
        deltas.extend(abs(x) for x in d)
        ratios.append(math.exp(min(sum(d), 50.0)))
    ratios.sort()
    p99 = ratios[max(0, math.ceil(0.99 * len(ratios)) - 1)]
    top = max(deltas)
    return {"available": True, "sequences": len(ratios), "tokens": len(deltas), "max_abs_token_logprob_delta": top, "p99_seq_ratio": p99,
            "flagged": top > NUMERICS_TOKEN_DELTA_FLAG or p99 > NUMERICS_SEQ_RATIO_FLAG}


def _per_datum_logprobs(out) -> list | None:
    """The per-datum `logprobs` of a forward_backward result (`loss_fn_outputs`), as lists of floats; None when the result has none."""
    try:
        return [[float(x) for x in o["logprobs"].to_torch().flatten().tolist()] for o in out.loss_fn_outputs]
    except Exception:                                              # (a diagnostic: a result without them leaves the record unavailable and the run as it was)
        return None


def sft_datum(prompt: list[int], answer: list[int], weight: float = 1.0) -> dict:
    """A cross-entropy datum: the model reads prompt + answer, and weight `weight` sits on each answer token only."""
    toks = list(prompt) + list(answer)
    w = [0.0] * len(prompt) + [float(weight)] * len(answer)
    return {"kind": "sft", "tokens": toks[:-1], "target_tokens": toks[1:], "weights": w[1:]}


class EarlyStopper:
    """Dev-set early stopping: `update(score)` returns True when the score is a new best (by MORE than `min_delta`: a gain of exactly `min_delta` is not one);
    `should_stop` after `patience` evaluations in a row with no new best."""

    def __init__(self, patience: int, min_delta: float):
        self.patience, self.min_delta = int(patience), float(min_delta)
        self.best, self.best_step, self.bad = -math.inf, None, 0

    def update(self, score: float, step: int) -> bool:
        if not math.isfinite(score):
            self.bad += 1
            return False
        if score > self.best + self.min_delta:
            self.best, self.best_step, self.bad = score, step, 0
            return True
        self.bad += 1
        return False

    @property
    def should_stop(self) -> bool:
        return self.bad >= self.patience


UNTARGETED_DEV = ("gradient_central", "cumulative_share", "qcut_bucket")      # the dev families that no held-out family is near: weighted up in the checkpoint pick
DEV_UNTARGETED_WEIGHT = 0.60             # the checkpoint pick's dev score: this weight on the macro balanced accuracy of the untargeted dev families, the rest on the other dev families (Carbon tinker-run4-neon-fixes ruling Q3)


def dev_slice(dev: list[dict], n: int, n_unclear: int) -> list[dict]:
    """The dev items every periodic evaluation scores: `n_unclear` UNCLEAR items and `n - n_unclear` clear ones, each taken round-robin over the families of its kind (in the dev file's own order), so every dev family is in it and the same items are
    scored at every step."""
    def spread(items: list[dict], k: int) -> list[dict]:
        groups: dict = {}
        for it in items:
            groups.setdefault(it["family"], []).append(it)
        order, out, i = [groups[f] for f in sorted(groups)], [], 0
        while len(out) < k and any(i < len(g) for g in order):
            out += [g[i] for g in order if i < len(g)][: k - len(out)]
            i += 1
        return out
    unclear = [i for i in dev if i["truth"] == "UNCLEAR"]
    clear = [i for i in dev if i["truth"] != "UNCLEAR"]
    return spread(clear, max(0, n - n_unclear)) + spread(unclear, n_unclear)


def _mean(xs: list) -> float | None:
    xs = [x for x in xs if x is not None]
    return math.fsum(xs) / len(xs) if xs else None


def dev_pick_key(m: dict, g: dict) -> dict:
    """What the checkpoint pick compares in a dev evaluation's metrics (Carbon tinker-run4-neon-fixes ruling Q3): how many of the three feasibility conditions hold (the confident-miss rate, the ECE, the abstention pair: the gates' own
    thresholds), the dev score `dev_ba_score` = DEV_UNTARGETED_WEIGHT x the macro balanced accuracy of the UNTARGETED_DEV families + (1 - DEV_UNTARGETED_WEIGHT) x that of the other dev families with clear items (-1 when either group has
    none), the lowest balanced accuracy of a dev family (`min_ba`), and the Brier score. `macro_ba` (the plain mean over the families, what the collapse watch's macro drop reads) and `untargeted_ba` are recorded beside them."""
    def num(x):
        return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
    cm, e = m.get("confident_miss_rate"), m.get("ece")
    au, ac = m.get("abstain_unclear"), m.get("abstain_clear")
    ok = [num(cm) and cm < g["confident_miss_max"], num(e) and e <= g["ece_max"],
          num(au) and au >= g["abstain_unclear_min"] and num(ac) and ac <= g["abstain_clear_max"]]
    fams = m.get("by_family", {})
    bas = [f["balanced_accuracy"] for f in fams.values()]
    macro = _mean(bas)
    untargeted = _mean([fams[f]["balanced_accuracy"] for f in UNTARGETED_DEV if f in fams])
    targeted = _mean([v["balanced_accuracy"] for f, v in fams.items() if f not in UNTARGETED_DEV])
    score = DEV_UNTARGETED_WEIGHT * untargeted + (1.0 - DEV_UNTARGETED_WEIGHT) * targeted if untargeted is not None and targeted is not None else None
    low = [b for b in bas if num(b)]
    brier = m.get("brier")
    return {"feasible": sum(ok), "dev_ba_score": -1.0 if score is None else score, "min_ba": min(low) if low and len(low) == len(bas) else -1.0,
            "macro_ba": -1.0 if macro is None else macro, "untargeted_ba": -1.0 if untargeted is None else untargeted, "brier": math.inf if not num(brier) else brier}


class DevSelector:
    """The checkpoint pick of the RL arm, lexicographic (Carbon tinker-run4-neon-fixes ruling Q3): (1) more of the three feasibility conditions (confident misses, ECE, abstention) hold; (2) a higher dev score (`dev_ba_score`: 0.60 on the untargeted
    families, 0.40 on the others), by more than `min_delta`; (3) within `min_delta` of it, a higher lowest family balanced accuracy (`min_ba`); (4) a lower Brier score. `update` returns True for a new best. The run stops when `patience` evaluations in a row were not a new best AND the step is at least `floor`: no stop before it."""

    def __init__(self, patience: int, min_delta: float, floor: int, g: dict):
        self.patience, self.min_delta, self.floor, self.g = int(patience), float(min_delta), int(floor), g
        self.best: dict | None = None
        self.best_step, self.bad = None, 0

    def beats(self, a: dict, b: dict) -> bool:
        if a["feasible"] != b["feasible"]:
            return a["feasible"] > b["feasible"]
        if abs(a["dev_ba_score"] - b["dev_ba_score"]) > self.min_delta:
            return a["dev_ba_score"] > b["dev_ba_score"]
        if a["min_ba"] != b["min_ba"]:
            return a["min_ba"] > b["min_ba"]
        return a["brier"] < b["brier"]

    def update(self, m: dict, step: int) -> bool:
        """True when this evaluation is the new pick. The patience counter restarts only for a real gain (more conditions feasible, or a dev score higher by more than `min_delta`): a pick won on the lowest family or on the Brier score alone
        moves the pick and does not keep the run going."""
        key = dev_pick_key(m, self.g)
        if self.best is None:
            self.best, self.best_step, self.bad = key, step, 0
            return True
        if not self.beats(key, self.best):
            self.bad += 1
            return False
        real = key["feasible"] > self.best["feasible"] or (key["feasible"] == self.best["feasible"] and key["dev_ba_score"] > self.best["dev_ba_score"] + self.min_delta)
        self.best, self.best_step = key, step
        self.bad = 0 if real else self.bad + 1
        return True

    def should_stop(self, step: int) -> bool:
        return self.bad >= self.patience and step >= self.floor

    def skip(self) -> None:
        """An evaluation that is never a pick (the collapse watch flagged it): it counts toward the patience and changes nothing else."""
        self.bad += 1


COLLAPSE_SINGLE_EVAL = ("kl", "valid", "call1_hard")        # the flags that stop the arm on ONE evaluation (Carbon, run-4 ruling R3); every other flag needs `consecutive_evals` in a row


class CollapseWatch:
    """The automatic collapse stop of the RL arm. Each dev evaluation (from step 1; step 0 is the Stage-1 baseline and sets the references) is flagged for every one of these that holds:
    `kl`: the mean KL to the Stage-1 reference over the last `kl_rise_window` steps is above `kl_max`, or above the mean of the window before it by more than `kl_rise`;
    `valid`: the valid-answer rate is below `valid_min` AND below the baseline's; `call1_hard`: C1's Call-1 slice balanced accuracy is below `call1_ba_single_min` AND below the baseline's;
    `call1`: it is below `call1_ba_min` AND below the baseline's; `macro`: the dev macro balanced accuracy is more than `macro_drop` below its best so far;
    `clear_abstain`: the abstention share on clear items is above `clear_abstain_max`; `confident_miss`: the confident-miss rate is above `dev_cm_max` (before step `baseline_free_from_step` each of these two
    also has to be above the baseline's: an absolute limit is not held against a Stage-1 start that already breaks it; from that step on it is held).
    A flag of COLLAPSE_SINGLE_EVAL trips the watch at once; otherwise `consecutive_evals` evaluations in a row with a flag trip it, and a clean one resets the count."""

    def __init__(self, c: dict):
        self.c = c
        self.kls: list[float] = []
        self.base: dict | None = None
        self.peak_macro: float | None = None
        self.run = 0
        self.tripped = False
        self.log: list[dict] = []

    def note_step(self, kl: float | None) -> None:
        if isinstance(kl, (int, float)) and not isinstance(kl, bool) and math.isfinite(kl):
            self.kls.append(float(kl))

    def kl_reason(self) -> bool:
        w = int(self.c["kl_rise_window"])
        if not self.kls:
            return False
        now = _mean(self.kls[-w:])
        if now > self.c["kl_max"]:
            return True
        prev = self.kls[-2 * w:-w]
        return bool(prev) and now - _mean(prev) > self.c["kl_rise"]

    def note_eval(self, step: int, m: dict, call1_ba: float | None) -> list[str]:
        """The reasons this evaluation is flagged (empty: clean). The first call (step 0) only records the baseline."""
        c = self.c
        macro = dev_pick_key(m, {"confident_miss_max": 0, "ece_max": 0, "abstain_unclear_min": 0, "abstain_clear_max": 0})["macro_ba"]
        cur = {"valid": m.get("valid_rate"), "call1": call1_ba, "clear_abstain": m.get("abstain_clear"), "confident_miss": m.get("confident_miss_rate")}
        if self.base is None:
            self.base, self.peak_macro = cur, macro
            return []
        why = []
        if self.kl_reason():
            why.append("kl")
        b = self.base
        num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
        if num(cur["valid"]) and cur["valid"] < c["valid_min"] and (not num(b["valid"]) or cur["valid"] < b["valid"]):
            why.append("valid")
        if num(cur["call1"]) and cur["call1"] < c["call1_ba_single_min"] and (not num(b["call1"]) or cur["call1"] < b["call1"]):
            why.append("call1_hard")
        if num(cur["call1"]) and cur["call1"] < c["call1_ba_min"] and (not num(b["call1"]) or cur["call1"] < b["call1"]):
            why.append("call1")
        if self.peak_macro is not None and macro >= 0 and self.peak_macro - macro > c["macro_drop"]:
            why.append("macro")
        free = step >= c["baseline_free_from_step"]                  # from this step on the abstention and miss limits are absolute
        if num(cur["clear_abstain"]) and cur["clear_abstain"] > c["clear_abstain_max"] and (free or not num(b["clear_abstain"]) or cur["clear_abstain"] > b["clear_abstain"]):
            why.append("clear_abstain")
        if num(cur["confident_miss"]) and cur["confident_miss"] > c["dev_cm_max"] and (free or not num(b["confident_miss"]) or cur["confident_miss"] > b["confident_miss"]):
            why.append("confident_miss")
        if macro > (self.peak_macro if self.peak_macro is not None else -1.0):
            self.peak_macro = macro
        self.run = self.run + 1 if why else 0
        if self.run >= c["consecutive_evals"] or any(r in COLLAPSE_SINGLE_EVAL for r in why):
            self.tripped = True
        self.log.append({"step": step, "reasons": why})
        return why


def pick_record(key: dict | None) -> dict | None:
    """The pick's key as the report writes it: a number that is not finite (the Brier score of an evaluation that has none is infinite, so that it loses every tie) is written as null; the file takes no infinity."""
    return None if key is None else {k: (None if isinstance(v, float) and not math.isfinite(v) else v) for k, v in key.items()}


def rollback_target(best: dict, best_feasible: int | None, stage1_start: dict) -> tuple[dict, str]:
    """Where a collapse rolls back to: the pick (a flagged evaluation is never a pick) when it is fully feasible (all three conditions), else the Stage-1 start (step 0)."""
    if best.get("step", 0) > 0 and best_feasible == 3:
        return best, "best_feasible"
    return stage1_start, "stage1"


# ------------------------------------------------------------------------------------------------ metrics, gates

def ece(ps: list[float], ys: list[float], bins: int = 10) -> float | None:
    """Expected calibration error: equal-width bins on p, weighted mean |mean(y) - mean(p)|."""
    n = len(ps)
    if not n:
        return None
    tot = 0.0
    for b in range(bins):
        lo, hi = b / bins, (b + 1) / bins
        idx = [i for i, p in enumerate(ps) if (lo <= p < hi) or (b == bins - 1 and p == 1.0)]
        if idx:
            tot += len(idx) / n * abs(sum(ys[i] for i in idx) / len(idx) - sum(ps[i] for i in idx) / len(idx))
    return tot


def within_pass_auc(rows: list[dict]) -> float | None:
    """Among the answers whose verdict is PASS, the chance that a LEAK item's p_leak is above a CLEAN item's (ties half): how well the p_leak separates the leaks that slipped through from the clean items. None with fewer than one of each."""
    pos = [r["p_leak"] for r in rows if r["verdict"] == "PASS" and r["truth"] == "LEAK" and r["p_leak"] is not None]
    neg = [r["p_leak"] for r in rows if r["verdict"] == "PASS" and r["truth"] == "CLEAN" and r["p_leak"] is not None]
    if not pos or not neg:
        return None
    wins = sum((1.0 if a > b else 0.5 if a == b else 0.0) for a in pos for b in neg)
    return wins / (len(pos) * len(neg))


def eval_metrics(rows: list[dict], miss_p_below: float) -> dict:
    """rows: {"truth", "family", "verdict" (None when invalid), "p_leak" (None when invalid), "reward"}.
    BA = mean of recall(FAIL_LEAK | LEAK) and recall(PASS | CLEAN); ABSTAIN and an invalid answer count as wrong there.
    confident_miss_rate = share of LEAK items answered PASS with p_leak below `miss_p_below`. ECE and Brier are over the
    LEAK/CLEAN items (an invalid answer counts as p = 0.5). abstain_* are the ABSTAIN shares on UNCLEAR and on clear items.
    A quantity with no items behind it is None (never NaN: the metrics go into JSON)."""
    def sub(t):
        return [r for r in rows if r["truth"] == t]
    leak, clean, unclear = sub("LEAK"), sub("CLEAN"), sub("UNCLEAR")
    clear = leak + clean

    def share(rs, f):
        return (sum(1 for r in rs if f(r)) / len(rs)) if rs else None

    def mean2(a, b):
        return (a + b) / 2 if a is not None and b is not None else None
    rl = share(leak, lambda r: r["verdict"] == "FAIL_LEAK")
    rc = share(clean, lambda r: r["verdict"] == "PASS")
    ps = [r["p_leak"] if r["p_leak"] is not None else 0.5 for r in clear]
    ys = [1.0 if r["truth"] == "LEAK" else 0.0 for r in clear]
    out = {"n": len(rows), "n_leak": len(leak), "n_clean": len(clean), "n_unclear": len(unclear),
           "balanced_accuracy": mean2(rl, rc), "recall_leak": rl, "recall_clean": rc,
           "confident_miss_rate": share(leak, lambda r: r["verdict"] == "PASS" and r["p_leak"] is not None
                                        and r["p_leak"] < miss_p_below),
           "ece": ece(ps, ys) if ps else None,
           "brier": (sum((p - y) ** 2 for p, y in zip(ps, ys)) / len(ps)) if ps else None,
           "abstain_unclear": share(unclear, lambda r: r["verdict"] == "ABSTAIN"),
           "abstain_clear": share(clear, lambda r: r["verdict"] == "ABSTAIN"),
           "valid_rate": share(rows, lambda r: r["verdict"] is not None),
           "mean_reward": (sum(r["reward"] for r in rows) / len(rows)) if rows else None}
    fams = {}
    for f in sorted({r["family"] for r in clear}):
        fl = [r for r in leak if r["family"] == f]
        fc = [r for r in clean if r["family"] == f]
        fams[f] = {"balanced_accuracy": mean2(share(fl, lambda r: r["verdict"] == "FAIL_LEAK"),
                                              share(fc, lambda r: r["verdict"] == "PASS")), "n": len(fl) + len(fc)}
    out["by_family"] = fams
    return out


TEMPERATURE_GRID = tuple(math.exp(math.log(0.25) + i * (math.log(16.0) / 240)) for i in range(241))      # 0.25 .. 4, log-spaced: where the dev diagnostic's NLL fit looks for T


def _scaled_p(p: float, temp: float) -> float:
    q = min(max(p, 1e-6), 1.0 - 1e-6)
    return 1.0 / (1.0 + math.exp(-math.log(q / (1.0 - q)) / temp))


def temperature_diagnostic(rows: list[dict], miss_p_below: float) -> dict:
    """Carbon tinker-run4-dr2-1 R5, a DIAGNOSTIC only: the temperature T that minimises the log loss of sigma(logit(p_leak) / T) on the untargeted dev families' clear items with a p_leak (grid TEMPERATURE_GRID), and the dev ECE, Brier score and
    confident-miss rate (`eval_metrics`) with every p_leak scaled at T clamped to at least 1 (T >= 1 only moves p toward 0.5, so it never adds a confident miss). Nothing here changes an answer, the pick or a held-out score."""
    fit = [(r["p_leak"], 1.0 if r["truth"] == "LEAK" else 0.0) for r in rows
           if r["truth"] in ("LEAK", "CLEAN") and r["family"] in UNTARGETED_DEV and r["p_leak"] is not None]
    if not fit:
        return {"n_fit": 0, "T": None, "T_clamped": None, "ece": None, "brier": None, "confident_miss_rate": None}

    def nll(temp):
        return -math.fsum(math.log(q) if y else math.log(1.0 - q) for q, y in ((min(max(_scaled_p(p, temp), 1e-12), 1 - 1e-12), y) for p, y in fit)) / len(fit)
    best = min(TEMPERATURE_GRID, key=nll)
    tc = max(1.0, best)
    m = eval_metrics([{**r, "p_leak": None if r["p_leak"] is None else _scaled_p(r["p_leak"], tc)} for r in rows], miss_p_below)
    return {"n_fit": len(fit), "T": best, "T_clamped": tc, "ece": m["ece"], "brier": m["brier"], "confident_miss_rate": m["confident_miss_rate"]}


NUMERICS_SAMPLER_BAR, NUMERICS_PARITY_BAR = 0.15, 0.05          # Carbon tinker-run4-dr2-1 R7: nats per token, sampler vs compute_logprobs on the free id; free id vs paid id


def numerics_check_items(train: list[dict], seed: int, n: int = 10) -> list[dict]:
    """The first `n` Stage-1 items (Stage 1's own order, `_batch_order(train, seed, -1)`): what `inline_numerics_check` samples."""
    return _batch_order(train, seed, -1)[:n]


def inline_numerics_check(free_sampler, paid_sampler, prompts: list, max_tokens: int, temperature: float = 1.0) -> dict:
    """Carbon tinker-run4-dr2-1 R7, built for the lead to run (its paid half is about $0.005 under a $0.10 cap; nothing in this file calls it): one sample per prompt from the free id with its log-probabilities, then compute_logprobs of the same
    tokens on the free id (a) and on the paid id (b). Passes when max |sampler - free compute| <= NUMERICS_SAMPLER_BAR and max |free - paid compute| <= NUMERICS_PARITY_BAR."""
    a = b = 0.0
    n = 0
    for p in prompts:
        s = free_sampler.submit(p, 1, max_tokens, temperature).result()[0]
        if not s.tokens or len(s.logprobs) != len(s.tokens):
            continue
        free_lp = free_sampler.logprobs(p + s.tokens, len(s.tokens)).result()
        paid_lp = paid_sampler.logprobs(p + s.tokens, len(s.tokens)).result()
        a = max([a] + [abs(x - y) for x, y in zip(s.logprobs, free_lp)])
        b = max([b] + [abs(x - y) for x, y in zip(free_lp, paid_lp)])
        n += 1
    ok_a, ok_b = n > 0 and a <= NUMERICS_SAMPLER_BAR, n > 0 and b <= NUMERICS_PARITY_BAR
    return {"items": n, "sampler_vs_compute_max_abs": a, "free_vs_paid_max_abs": b, "sampler_ok": ok_a, "parity_ok": ok_b, "passed": ok_a and ok_b}


def best_constant_rewards(items: list[dict], rcfg, p_grid) -> dict:
    """The strongest constant policy on `items`: every (verdict, p_leak) of {PASS, FAIL_LEAK, ABSTAIN} x `p_grid` answered to every
    item without evidence, graded by the real grader. Returns {"name", "mean", "rewards": {id: reward}, "means": {name: mean}}."""
    means, per = {}, {}
    for verdict in rw.VERDICTS:
        for p in p_grid:
            text = rw.answer_text(verdict, p, "")
            r = {i["id"]: rw.grade_answer(text, i, rcfg)["reward"] for i in items}
            name = f"always_{verdict}_p{p:g}"
            means[name], per[name] = math.fsum(r.values()) / len(r), r
    best = max(means, key=lambda k: (means[k], k))
    return {"name": best, "mean": means[best], "rewards": per[best], "means": means}


def paired_bootstrap(diffs: list[float], resamples: int, seed: int, ci: float) -> tuple[float, float, float]:
    """(mean, lower, upper) of the mean of `diffs`: `resamples` resamples of the items with replacement, a fixed seed, the percentile
    interval of level `ci` (the lower bound is the (1-ci)/2 quantile)."""
    n = len(diffs)
    rng = random.Random(seed)
    means = sorted(math.fsum(diffs[j] for j in rng.choices(range(n), k=n)) / n for _ in range(resamples))
    lo = means[int(((1 - ci) / 2) * resamples)]
    hi = means[min(resamples - 1, int((1 - (1 - ci) / 2) * resamples))]
    return math.fsum(diffs) / n, lo, hi


def g6_report(rows: list[dict], items: list[dict], rcfg, g: dict) -> dict:
    """G6: the policy's mean held-out reward must beat the best constant policy (max over always-PASS, always-FAIL_LEAK and
    always-ABSTAIN, each at its best p_leak on the grid) by more than `beats_best_constant_margin`, with the lower bound of the
    paired bootstrap interval of the per-item reward difference above that margin."""
    const = best_constant_rewards(items, rcfg, g["constant_p_grid"])
    diffs = [r["reward"] - const["rewards"][r["id"]] for r in rows]
    mean, lo, hi = paired_bootstrap(diffs, g["bootstrap_resamples"], g["bootstrap_seed"], g["bootstrap_ci"])
    margin = g["beats_best_constant_margin"]
    return {"pass": bool(lo > margin), "policy_mean_reward": math.fsum(r["reward"] for r in rows) / len(rows),
            "best_constant": const["name"], "best_constant_mean_reward": const["mean"], "diff_mean": mean, "diff_ci_low": lo,
            "diff_ci_high": hi, "margin": margin, "resamples": g["bootstrap_resamples"], "seed": g["bootstrap_seed"], "ci": g["bootstrap_ci"],
            "constant_means": const["means"]}


def compute_gates(heldout: dict, reference: dict, call1_ba: float | None, g: dict, g6: dict | None = None) -> dict:
    """The pre-registered gates (the `gates` section of c2_config.json). `reference` = the Stage-1 reference's held-out metrics."""
    def num(x):
        return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
    gates = {
        "heldout_ba": {"pass": num(heldout["balanced_accuracy"]) and heldout["balanced_accuracy"] >= g["heldout_ba_min"],
                       "value": heldout["balanced_accuracy"], "need": f">= {g['heldout_ba_min']}"},
        "confident_miss": {"pass": num(heldout["confident_miss_rate"]) and heldout["confident_miss_rate"] < g["confident_miss_max"],
                           "value": heldout["confident_miss_rate"], "need": f"< {g['confident_miss_max']}"},
        "calibration": {"pass": (num(heldout["ece"]) and heldout["ece"] <= g["ece_max"] and num(heldout["brier"])
                                 and num(reference.get("brier")) and heldout["brier"] < reference["brier"]
                                 and heldout["brier"] < g["c1_pit_audit_heldout_brier"]),
                        "ece": heldout["ece"], "brier": heldout["brier"], "reference_brier": reference.get("brier"),
                        "need": f"ECE <= {g['ece_max']}, Brier below the Stage-1 reference's and below C1's "
                                f"{g['c1_pit_audit_heldout_brier']}"},
        "call1_no_forgetting": {"pass": call1_ba is not None and num(call1_ba) and call1_ba >= g["call1_heldout_ba_min"],
                                "value": call1_ba, "need": f">= {g['call1_heldout_ba_min']}"},
        "abstention": {"pass": (num(heldout["abstain_unclear"]) and heldout["abstain_unclear"] >= g["abstain_unclear_min"]
                                and num(heldout["abstain_clear"]) and heldout["abstain_clear"] <= g["abstain_clear_max"]),
                       "abstain_unclear": heldout["abstain_unclear"], "abstain_clear": heldout["abstain_clear"],
                       "need": f"UNCLEAR >= {g['abstain_unclear_min']}, clear <= {g['abstain_clear_max']}"},
        "beats_best_constant": ({"pass": bool(g6["pass"]), "diff_mean": g6["diff_mean"], "diff_ci_low": g6["diff_ci_low"],
                                 "best_constant": g6["best_constant"], "need": f"paired-bootstrap {g['bootstrap_ci']:g} lower bound of the "
                                 f"reward gain over the best constant policy above {g['beats_best_constant_margin']}"}
                                if g6 is not None else {"pass": False, "why": "G6 not computed (fail closed)"}),
    }
    ok = all(v["pass"] for v in gates.values())
    return {"gates": gates, "all_pass": ok, "verdict": "C2 GATES PASS" if ok else "C2 GATES FAIL"}


# ------------------------------------------------------------------------------------------------ cost

class GuardedMeter:
    """Charges an arm's CostMeter and the run's CostMeter together, or neither: every charge is checked against both
    caps first (CostCapReached before anything is added), and a checkpoint against the run's checkpoint count budget too (CheckpointBudgetExceeded before anything is added). `require` checks a cost without charging it (a step projects
    its whole cost first, so a step that would cross a cap never starts)."""

    def __init__(self, run_meter, arm_meter):
        self.run, self.arm = run_meter, arm_meter

    @property
    def spent(self) -> float:
        return self.arm.spent

    def project(self, prefill: int = 0, sample: int = 0, train: int = 0) -> float:
        return self.run.project(prefill, sample, train)

    def require(self, usd: float, reserve_usd: float = 0.0) -> None:
        for m, name in ((self.arm, "arm"), (self.run, "run")):
            if m.spent + usd + reserve_usd > m.cap:
                raise c1.CostCapReached(f"{name}: spent {m.spent:.6f} + {usd:.6f} (+ reserve {reserve_usd:.6f}) "
                                        f"would pass the {name} cap {m.cap:.2f}")

    def charge(self, call: str, *, prefill: int = 0, sample: int = 0, train: int = 0, reserve_usd: float = 0.0) -> float:
        self.require(self.project(prefill, sample, train), reserve_usd)
        self.arm.charge(call, prefill=prefill, sample=sample, train=train, reserve_usd=reserve_usd)
        return self.run.charge(call, prefill=prefill, sample=sample, train=train, reserve_usd=reserve_usd)

    def charge_checkpoint(self, call: str, reserve_usd: float = 0.0) -> float:
        self.require(self.run.checkpoint_usd, reserve_usd)
        if self.run.max_checkpoints is not None and self.run.checkpoints >= self.run.max_checkpoints:
            self.run.charge_checkpoint(call, reserve_usd=reserve_usd)           # (refuses, before it adds anything: the run's own count budget, checked before the arm is charged)
        self.arm.charge_checkpoint(call, reserve_usd=reserve_usd)
        return self.run.charge_checkpoint(call, reserve_usd=reserve_usd)


def _adam(t: dict) -> dict:
    """The Adam settings of `cfg["train"]`, as the keywords every `trainer.step` takes (every optimizer step of the run gets them)."""
    return {"beta1": t["adam_beta1"], "beta2": t["adam_beta2"], "eps": t["adam_eps"]}


def step_projection(meter, prompt_lens: list[int], group: int, max_tokens: int, replay_tokens: int, checkpoint: bool) -> dict:
    """The upper-bound token counts and dollars of one RL step: every sample is assumed to run to `max_tokens`. Sampling
    prefill once per prompt (plus the group - 1 cache-hit prefills at the cached rate), the sample tokens, the reference scoring of every sequence (prefill price), training on every
    sequence, the replay cross-entropy, and (if refreshing) one sampler checkpoint."""
    seqs = sum(prompt_lens) * group + len(prompt_lens) * group * max_tokens
    # prefill of the sampling calls: the prompt once at the full rate; the other group - 1 samples of it are billed as prefix-cache hits
    # (tinker/types/sample_response.py:46-50), at the cached rate: expressed here in full-rate tokens
    price = meter.run.price
    cached_equiv = (group - 1) * sum(prompt_lens) * price.cached / price.prefill
    prefill = sum(prompt_lens) + cached_equiv + seqs
    sample = len(prompt_lens) * group * max_tokens
    train = seqs + replay_tokens
    usd = meter.project(prefill=prefill, sample=sample, train=train) + (meter.run.checkpoint_usd if checkpoint else 0.0)
    return {"prefill": prefill, "sample": sample, "train": train, "usd": usd}


# ------------------------------------------------------------------------------------------------ backends

@dataclass
class Seq:
    tokens: list
    logprobs: list
    clean: bool = True


class _Done:
    def __init__(self, v):
        self._v = v

    def result(self, timeout=None):
        return self._v


class FakeCodec:
    """Pseudo-tokens: one prompt token per 3.5 characters (C1's dry-mode estimate), so lengths and costs are plausible. An answer is carried as the bytes of its text, TWO bytes to a token (a token above
    `PAIR` holds a pair of bytes, a lone last byte is a token of its own), and ends with the end-of-answer token `END` (as the real renderer's supervised example ends with the end of the turn): a sample
    decodes back to its text exactly, and one that was cut before its end token decodes as unfinished. So a target of `b` bytes takes `ceil(b / 2) + 1` tokens: the answer budget the dry run checks."""

    PAIR, END = 1 << 16, 1 << 21

    effort = 0.0
    renderer_name = "fake"

    def __init__(self, render_len: int = 12, inflate: int = 1):
        self.render_len, self.inflate = render_len, inflate        # test knobs: C1-form prompt length; prompt length multiplier
        self.burst = None                                           # a one-off multiplier for the NEXT prompt encoded, then back to `inflate`

    def encode_prompt(self, item: dict) -> list:
        text = build_prompt(item) if "question" in item and item.get("family") != "kalshi_traps" else str(item.get("question"))
        return self.encode_text(text)

    def encode_text(self, text: str) -> list:
        """The pseudo-tokens of one user message `text` (run 5's prompts come in as text: c2_run5.prompt_text)."""
        factor, self.burst = (self.burst or self.inflate), None
        return [256 + (i % 7) for i in range(max(2, int(len(text) / c1.CHARS_PER_TOKEN_ESTIMATE)) * factor)]

    def encode_answer(self, text: str) -> list:
        raw = text.encode("utf-8")
        return [self.PAIR + (raw[i] << 8 | raw[i + 1]) if i + 1 < len(raw) else raw[i] for i in range(0, len(raw), 2)] + [self.END]

    unfinished = False                                          # test knob: every sample decodes as one the renderer did not parse as a complete response

    def decode(self, tokens: list) -> tuple[str | None, bool]:
        raw, ended = bytearray(), False
        for t in tokens:
            if t == self.END:
                ended = True
            elif t >= self.PAIR:
                raw += bytes(((t - self.PAIR) >> 8, (t - self.PAIR) & 255))
            elif t < 256:
                raw.append(t)
        try:
            return bytes(raw).decode("utf-8"), ended and not self.unfinished
        except UnicodeDecodeError:
            return None, False

    def token_text(self, token: int) -> str:
        """The text one token stands for on its own (the end token and a token this codec does not know are empty): what the p_leak mask reads."""
        if token >= self.PAIR and token != self.END:
            return bytes(((token - self.PAIR) >> 8, (token - self.PAIR) & 255)).decode("utf-8", errors="replace")
        return chr(token) if 0 < token < 128 else ""

    def render(self, item: dict):
        labels = [c[0] for c in item["choices"]]
        spread = int(hashlib.sha256(str(item["id"]).encode()).hexdigest()[:4], 16) % 90        # a different length for every item
        return c1.Rendered(tokens=list(range(self.render_len + spread)), choice_pos=8, label_tokens={l: i for i, l in enumerate(labels)},
                           labels=labels)

    def replay_datum(self, item: dict) -> tuple[dict, int]:
        r = self.render(item)
        return {"kind": "replay", "item": item["id"], "tokens": list(r.tokens), "answer": item["answer"]}, len(r.tokens)


class FakeSampler:
    """A scripted sampler: answers each item with the oracle answer with probability `skill`, else a wrong one."""

    def __init__(self, backend, skill: float, name: str):
        self.backend, self.skill, self.name = backend, skill, name

    def submit(self, prompt: list, n: int, max_tokens: int, temperature: float, item: dict | None = None):
        self.backend.sample_attempts += 1
        self.backend.call_log.append(("submit", self.name))
        b = self.backend.burst_when
        if b and b[0] in self.name:
            self.backend._burst_calls += 1
            if self.backend._burst_calls == b[1]:
                self.backend._codec.burst = b[2]                        # ONE long prompt, the next one encoded; every later prompt is normal
        w = self.backend.inflate_when
        if w and w[0] in self.name:
            self.backend._when_calls += 1
            if self.backend._when_calls >= w[1]:
                self.backend._codec.inflate = w[2]                      # from the next item on, every prompt is longer than the plan assumed
        if self.backend.fail_sample_at == self.backend.sample_attempts:
            raise RuntimeError("the fake client failed partway")
        self.backend.sample_calls.append((self.name, n, max_tokens, temperature))
        rng = random.Random(f"{self.name}/{len(self.backend.sample_calls)}/{len(prompt)}")
        out = []
        u = int(hashlib.sha256(str(item.get("id") if item else len(prompt)).encode()).hexdigest()[:8], 16) / 2 ** 32
        for _ in range(n):
            good = (u < self.skill) if temperature == 0 else (rng.random() < self.skill * 0.9)   # greedy: monotone in skill
            ans = rw.oracle_answer(item) if good and item is not None else rw.answer_text("PASS", 0.1, "")
            if item is not None and item["truth"] == "LEAK" and not good:
                ans = rw.answer_text("PASS", 0.05, "")
            if self.backend.valid_only_for is not None and not self.name.startswith(tuple(self.backend.valid_only_for)):
                ans = "oops"
            toks = self.backend._codec.encode_answer(ans)[:max_tokens]                 # an answer longer than max_tokens is cut, end token and all: it decodes as unfinished
            out.append(Seq(toks, [-0.5 - 0.01 * (i % 5) for i in range(len(toks))], True))
        return _Done(out)

    def logprobs(self, tokens: list, last_n: int):
        self.backend.call_log.append(("logprobs", self.name))
        self.backend.logprob_calls.append((self.name, len(tokens), last_n))
        return _Done([-0.5 - 0.02 * self.backend.ref_shift - 0.004 * (j % 5) for j in range(last_n)])      # (the reference's log-probability varies from token to token, so a leash that ignored it would show)


class FakeTrainer:
    def __init__(self, backend):
        self.b = backend
        self.state_saves, self.sampler_saves = [], []
        self.last_logprobs = None

    def step(self, datums: list, loss_fn: str, lr: float, *, beta1: float, beta2: float, eps: float) -> dict:
        self.b.call_log.append(("step", loss_fn))
        if self.b.fail_step_at == len(self.b.steps) + 1:
            raise RuntimeError("the fake client failed partway")
        if self.b.interrupt_step_at == len(self.b.steps) + 1:
            raise KeyboardInterrupt()
        self.b.steps.append({"loss_fn": loss_fn, "lr": lr, "adam": {"beta1": beta1, "beta2": beta2, "eps": eps}, "n": len(datums), "datums": datums})
        self.last_logprobs = [[x + self.b.trainer_lp_shift for x in d["logprobs"]] for d in datums] if loss_fn != "cross_entropy" else None      # (the trainer's log-probability of each target, as forward_backward returns it per datum)
        if self.b.burst_on_step and len(self.b.steps) == self.b.burst_on_step[0]:
            self.b._codec.burst = self.b.burst_on_step[1]
        if loss_fn != "cross_entropy" and datums:
            self.b.skill = min(1.0, self.b.skill + self.b.skill_gain)
        elif loss_fn == "cross_entropy":
            self.b.skill = min(1.0, self.b.skill + self.b.sft_gain)
        if self.b.skill_script:
            self.b.skill = self.b.skill_script.pop(0) if len(self.b.skill_script) else self.b.skill
        return {"loss": 0.1}

    def save_state(self, name: str) -> str:
        self.b.call_log.append(("save_state", name))
        self.state_saves.append(name)
        return f"fake://state/{name}"

    def save_sampler(self, name: str) -> str:
        self.b.call_log.append(("save_sampler", name))
        self.sampler_saves.append(name)
        self.b.sampler_skill[f"fake://sampler/{name}"] = self.b.skill
        return f"fake://sampler/{name}"


class FakeBackend:
    """No network, no tinker import: the dry run's client and the tests'. `skill` is how often a sampled answer is right;
    `skill_gain` / `sft_gain` raise it per optimizer step; `skill_script` overrides it step by step (early-stop tests)."""

    def __init__(self, skill: float = 0.5, skill_gain: float = 0.01, sft_gain: float = 0.02, skill_script=None, render_len: int = 12,
                 inflate_after_open: int = 1, inflate_when: tuple | None = None, burst_when: tuple | None = None, burst_on_step: tuple | None = None, fail_sample_at: int | None = None, fail_step_at: int | None = None,
                 interrupt_step_at: int | None = None, valid_only_for: tuple | None = None):
        self.skill, self.skill_gain, self.sft_gain = skill, skill_gain, sft_gain
        self._codec = FakeCodec(render_len)
        self.inflate_after_open, self.fail_sample_at, self.fail_step_at = inflate_after_open, fail_sample_at, fail_step_at
        self.interrupt_step_at, self.sample_attempts = interrupt_step_at, 0
        self.skill_script = list(skill_script) if skill_script else None
        self.steps, self.sample_calls, self.logprob_calls, self.opened = [], [], [], False
        self.sampler_skill: dict = {}
        self.trainer = None
        self.network_calls = 0
        self.ref_shift = 0.0
        self.trainer_lp_shift = 0.0                                    # what the fake trainer's log-probability of each sampled token is above the sampler's (the first-step numerics diagnostic reads it)
        self.closed = None
        self.started_from: list = []
        self.checkpoint_calls: list = []
        self.ttl_seconds: list = []
        self.codec_calls = 0
        self.call_log: list = []
        self.burst_when, self._burst_calls = burst_when, 0
        self.burst_on_step = burst_on_step                             # (n, factor): after the n-th trainer step, ONE long prompt
        self.inflate_when = inflate_when                               # (sampler-name part, calls, factor): prompts grow mid-evaluation
        self._when_calls = 0
        self.valid_only_for = valid_only_for                           # sampler-path prefixes: a sampler whose path starts with none of them answers in no format at all (a check that asks the wrong sampler shows)
        self.checkpoint = {"found": True, "expires_at": datetime.now(timezone.utc) + timedelta(hours=40)}
        self.org_checkpoints = 10                                       # what the organisation's checkpoint count reads (the free-tier preflight)
        self.deleted: list = []                                         # the checkpoints the run deleted (its own dominated samplers)
        self.model = None                                               # the model the fake service serves (`_run` sets the run's own on a fake made without one)
        self.trained_on = None                                          # the fake service's record of each loaded path's model: None, every path holds `model`; a dict, path -> model (a path not in it: unknown); "records", the runs folder's records (`records_model`)
        self.loaded: list = []                                          # (call, path, the model that path holds) for every from-state, sampler and scorer call

    def path_model(self, root: Path, path: str) -> str | None:
        if self.trained_on == "records":
            return records_model(root, path)
        if isinstance(self.trained_on, dict):
            return self.trained_on.get(path)
        return self.model

    def _holds(self, path: str):
        """The model a loaded path holds on the fake service: its `trained_on` entry, else the served model (the run's own saves)."""
        return self.trained_on[path] if isinstance(self.trained_on, dict) and path in self.trained_on else self.model

    def codec(self, model: str) -> FakeCodec:
        self.codec_calls += 1                                       # the real one loads a tokenizer: a paid run refused at a start check, by a provenance scan or at the checkpoint preflight must not get here (an estimate refusal does: it needs the prompt lengths)
        return self._codec

    def checkpoint_status(self, path: str) -> dict:
        self.call_log.append(("checkpoint_status", path))
        self.checkpoint_calls.append(path)
        return dict(self.checkpoint)

    def open(self) -> None:
        self.call_log.append(("open", ""))
        self.opened = True
        self._codec.inflate = self.inflate_after_open               # prompts longer than the plan assumed (a cap test)

    def trainer_from_state(self, state_path: str, ttl_seconds: int) -> FakeTrainer:
        self.ttl_seconds.append(ttl_seconds)                       # (what the run asked the service to keep each state for: storage is billed per GB-hour outside the meter)
        self.call_log.append(("trainer_from_state", state_path))
        self.started_from.append(state_path)
        self.loaded.append(("trainer_from_state", state_path, self._holds(state_path)))
        self.trainer = FakeTrainer(self)
        return self.trainer

    def sampler(self, path: str) -> FakeSampler:
        self.call_log.append(("sampler", path))
        self.loaded.append(("sampler", path, self._holds(path)))
        return FakeSampler(self, self.sampler_skill.get(path, self.skill), path)

    def scorer(self, path: str):
        self.call_log.append(("scorer", path))
        self.loaded.append(("scorer", path, self._holds(path)))
        skill = self.sampler_skill.get(path, self.skill)
        return c1.PolicyScorer(lambda it: ({it["choices"][[c[0] for c in it["choices"]].index(it["answer"])][0]: skill,
                                            **{c[0]: (1 - skill) / max(1, len(it["choices"]) - 1) for c in it["choices"]
                                               if c[0] != it["answer"]}}))

    def close(self, status: str) -> None:
        self.call_log.append(("close", status))
        self.closed = status

    def org_checkpoint_count(self):
        return self.org_checkpoints                                     # (not in call_log: the refusal tests read that log for the paid start checks)

    def delete_checkpoint(self, path: str) -> None:
        self.deleted.append(path)


class TinkerC2Backend:
    """The only place a real Tinker object is made. `checkpoint_status` makes one read-only REST call before `open`; `codec` imports the cookbook (no network); `open` and everything after it use the network."""

    def __init__(self, model: str):
        self.model = model
        self._service = None

    def codec(self, model: str):
        return _TinkerCodec(model)

    def checkpoint_status(self, path: str) -> dict:
        """One read-only call before anything is reserved: `RestClient.list_checkpoints(training_run_id)`
        (tinker/lib/public_interfaces/rest_client.py:412; each `Checkpoint` has `expires_at`, tinker/types/checkpoint.py:33)."""
        import tinker
        run_id = tinker.types.ParsedCheckpointTinkerPath.from_tinker_path(path).training_run_id
        resp = tinker.RestClient().list_checkpoints(run_id).result(timeout=c1.RESULT_TIMEOUT_S)
        for ck in resp.checkpoints:
            if ck.tinker_path == path:
                return {"found": True, "expires_at": ck.expires_at}
        return {"found": False, "expires_at": None, "more_pages": getattr(resp, "cursor", None) is not None}

    def open(self) -> None:
        import tinker
        self._service = tinker.ServiceClient(display_name="c2-gym")      # a generic session name; no user_metadata

    def org_checkpoint_count(self):
        """READ-ONLY: the organisation's checkpoint count, `RestClient.list_user_checkpoints` (tinker/lib/public_interfaces/rest_client.py:1021; its cursor's total_count, else the pages counted). None when it cannot be read."""
        import tinker
        try:
            rest = tinker.RestClient()
            resp = rest.list_user_checkpoints(limit=100, offset=0).result(timeout=c1.RESULT_TIMEOUT_S)
            total = getattr(getattr(resp, "cursor", None), "total_count", None)
            if isinstance(total, int) and not isinstance(total, bool):
                return total
            n, page = 0, resp
            while page.checkpoints:
                n += len(page.checkpoints)
                if len(page.checkpoints) < 100:
                    break
                page = rest.list_user_checkpoints(limit=100, offset=n).result(timeout=c1.RESULT_TIMEOUT_S)
            return n
        except Exception as exc:  # noqa: BLE001 - an unknown count is a refusal (org_checkpoint_problem)
            log.warning("the checkpoint count could not be read: %s", type(exc).__name__)
            return None

    def delete_checkpoint(self, path: str) -> None:
        """Deletes ONE of this run's own samplers (SamplerRetention only passes paths this run's save_sampler returned): `RestClient.delete_checkpoint_from_tinker_path` (rest_client.py:650)."""
        import tinker
        tinker.RestClient().delete_checkpoint_from_tinker_path(path).result(timeout=c1.RESULT_TIMEOUT_S)

    def path_model(self, root: Path, path: str) -> str | None:
        """The base model `path` was trained on, from the runs folder's records (`records_model`; read-only, no network): asked before the session opens."""
        return records_model(root, path)

    def trainer_from_state(self, state_path: str, ttl_seconds: int):
        """The trainer from a state, the run's model named explicitly (base_model=, service_client.py:479), and refused unless the service's own record of the new client (`get_info`, fetched at its creation) names that model."""
        tc = self._service.create_training_client_from_state(state_path, base_model=self.model).result(timeout=c1.RESULT_TIMEOUT_S)
        got = tc.get_info().model_data.model_name
        if got != self.model:
            raise RuntimeError(f"the trainer from {_n(state_path)} runs {_n(got)}, not this run's model {_n(self.model)}")
        return _TinkerTrainer(self._service, tc, ttl_seconds)

    def sampler(self, path: str):
        return _TinkerSampler(self._service.create_sampling_client(model_path=path, base_model=self.model).result(timeout=c1.RESULT_TIMEOUT_S))

    def scorer(self, path: str):
        return c1.TinkerScorer(self._service.create_sampling_client(model_path=path, base_model=self.model).result(timeout=c1.RESULT_TIMEOUT_S))

    def close(self, status: str) -> None:
        if self._service is not None:
            try:
                self._service.close(status).result(timeout=60)
            except Exception as exc:  # noqa: BLE001
                log.warning("closing the session failed: %s", type(exc).__name__)


class _TinkerCodec:
    """The model's renderer (tml_v0 for Inkling) at thinking effort 0, as C1 trained it. Prompts via
    `build_generation_prompt(messages, effort=0.0)`, SFT answers via the tokens after it, samples via `parse_response`."""

    def __init__(self, model: str):
        from tinker_cookbook import model_info, renderers
        from tinker_cookbook.tokenizer_utils import get_tokenizer
        self.model = model
        self.renderer_name = model_info.get_recommended_renderer_name(model)
        self.tokenizer = get_tokenizer(model)
        self.renderer = renderers.get_renderer(self.renderer_name, self.tokenizer)
        self.effort = c1.REASONING_EFFORT
        self.stop = self.renderer.get_stop_sequences()
        self._c1 = c1.CookbookCodec(model)

    def encode_prompt(self, item: dict) -> list:
        return self.encode_text(build_prompt(item))

    def encode_text(self, text: str) -> list:
        """The generation prompt of one user message `text` (run 5's prompts come in as text: c2_run5.prompt_text)."""
        mi = self.renderer.build_generation_prompt([{"role": "user", "content": text}], effort=self.effort)
        return [t for ch in mi.chunks for t in ch.tokens]

    def encode_answer(self, text: str) -> list:
        """The assistant message's tokens as the renderer's supervised example lays them out (answer + end of turn)."""
        from tinker_cookbook.renderers import TrainOnWhat
        msgs = [{"role": "user", "content": "x"}, {"role": "assistant", "content": text}]
        mi, w = self.renderer.build_supervised_example(msgs, TrainOnWhat.LAST_ASSISTANT_MESSAGE, effort=self.effort)
        toks = [t for ch in mi.chunks for t in ch.tokens]
        return toks[[i for i, x in enumerate(w.tolist()) if x > 0][0]:]

    def decode(self, tokens: list) -> tuple[str | None, bool]:
        from tinker_cookbook import renderers
        if not tokens:
            return None, False
        try:
            msg, term = self.renderer.parse_response(tokens)
            text = renderers.get_text_content(msg)
        except Exception:  # noqa: BLE001
            return None, False
        clean = bool(getattr(term, "is_clean", term))
        return (text if isinstance(text, str) else None), clean

    def token_text(self, token: int) -> str:
        """The text one token stands for on its own (what the p_leak mask reads)."""
        return self.tokenizer.decode([int(token)])

    def render(self, item: dict):
        return self._c1.render(item)

    def replay_datum(self, item: dict) -> tuple[Any, int]:
        return self._c1.train_example(item)


class _TinkerTrainer:
    def __init__(self, service, tc, ttl: int):
        self.service, self.tc, self.ttl = service, tc, int(ttl)

    @staticmethod
    def _datum(d):
        import tinker
        import torch
        T = tinker.TensorData
        if not isinstance(d, dict):
            return d                                                    # a cookbook datum (C1 replay) goes as it is
        inp = tinker.ModelInput.from_ints(d["tokens"])
        if d["kind"] == "sft":
            li = {"target_tokens": T.from_torch(torch.tensor(d["target_tokens"], dtype=torch.int64)),
                  "weights": T.from_torch(torch.tensor(d["weights"], dtype=torch.float32))}
        else:
            li = {"target_tokens": T.from_torch(torch.tensor(d["target_tokens"], dtype=torch.int64)),
                  "logprobs": T.from_torch(torch.tensor(d["logprobs"], dtype=torch.float32)),
                  "advantages": T.from_torch(torch.tensor(d["advantages"], dtype=torch.float32))}
        return tinker.Datum(model_input=inp, loss_fn_inputs=li)

    def step(self, datums: list, loss_fn: str, lr: float, *, beta1: float, beta2: float, eps: float) -> dict:
        import tinker
        fb = self.tc.forward_backward([self._datum(d) for d in datums], loss_fn=loss_fn)
        opt = self.tc.optim_step(tinker.AdamParams(learning_rate=lr, beta1=beta1, beta2=beta2, eps=eps))
        out = fb.result(timeout=c1.RESULT_TIMEOUT_S)
        opt.result(timeout=c1.RESULT_TIMEOUT_S)
        self.last_logprobs = _per_datum_logprobs(out) if loss_fn != "cross_entropy" else None      # (the same call's per-datum log-probabilities: no extra paid call)
        return dict(getattr(out, "metrics", None) or {})

    def save_state(self, name: str) -> str:
        return self.tc.save_state(name, ttl_seconds=self.ttl).result(timeout=c1.RESULT_TIMEOUT_S).path

    def save_sampler(self, name: str) -> str:
        return self.tc.save_weights_for_sampler(name, ttl_seconds=self.ttl).result(timeout=c1.RESULT_TIMEOUT_S).path


class _TinkerSampler:
    def __init__(self, client):
        self.client = client

    def submit(self, prompt: list, n: int, max_tokens: int, temperature: float, item: dict | None = None, stop=None):
        import tinker
        fut = self.client.sample(prompt=tinker.ModelInput.from_ints(prompt), num_samples=n,
                                 sampling_params=tinker.SamplingParams(max_tokens=max_tokens, temperature=temperature, stop=stop))
        return _SeqFuture(fut)

    def logprobs(self, tokens: list, last_n: int):
        import tinker
        return _LpFuture(self.client.compute_logprobs(tinker.ModelInput.from_ints(tokens), prompt_logprobs_last_n=last_n), last_n)


class _SeqFuture:
    def __init__(self, fut):
        self.fut = fut

    def result(self, timeout=c1.RESULT_TIMEOUT_S):
        return [Seq(list(s.tokens), [float(x) for x in (s.logprobs or [])]) for s in self.fut.result(timeout=timeout).sequences]


class _LpFuture:
    def __init__(self, fut, last_n):
        self.fut, self.n = fut, last_n

    def result(self, timeout=c1.RESULT_TIMEOUT_S):
        lps = self.fut.result(timeout=timeout)[-self.n:]
        if any(x is None for x in lps):
            raise RuntimeError("the reference scoring did not return every requested log-probability")
        return [float(x) for x in lps]


# ------------------------------------------------------------------------------------------------ the run

@dataclass
class Ctx:
    cfg: dict
    backend: Any
    codec: Any
    run_meter: Any
    meters: dict
    writer: Any
    run_dir: Path
    train: list
    dev: list
    heldout: list
    replay: list
    rcfg: Any
    state: dict = field(default_factory=dict)
    c1_slices: dict | None = None
    c1_renders: Any = None
    throttle: Any = None                 # a ThrottleWatch on the free id (None on the paid id and in a dry run without --free-tier)
    retention: Any = None                # the run's SamplerRetention
    run5: Any = None                     # a run-5 run's own data beside the items: {"c1_dev": the C1-dev slice}

    def prompt(self, item: dict) -> list:
        return self.codec.encode_prompt(item)


FAMILY_PAIR = ("window_then_shift", "slice_peek")      # the pair the gate report compares: a held-out family and the dev family whose mechanism (a window that looks forward) is nearest


def family_items(ctx: Ctx) -> list[dict]:
    """The dev items of the dev family that `slice_peek` (held out) resembles: scored once at the final point so the report can
    set held-out slice_peek BA beside the BA on a leave-family-out dev family. Dev is never used for the gates."""
    return [i for i in ctx.dev if i["family"] == FAMILY_PAIR[1]]


def final_eval_cost(ctx: Ctx, meter) -> float:
    """The money one final evaluation needs (held-out, the family items, C1's Call-1 slice, two saves): held back from every step."""
    return (_eval_cost(ctx, meter, ctx.heldout) + _eval_cost(ctx, meter, family_items(ctx)) + ctx.state["call1_cost"]
            + 2 * ctx.run_meter.checkpoint_usd + 0.01)


def _eval_cost(ctx: Ctx, meter, items: list[dict]) -> float:
    t = ctx.cfg["train"]
    return sum(meter.project(prefill=len(ctx.prompt(i)), sample=t["max_tokens"]) for i in items)


def grade_text(ctx: Ctx, text: str | None, item: dict, clean: bool = True) -> dict:
    """Grades a sample: a sample the renderer did not parse as a complete response is a schema violation."""
    g = rw.grade_answer(text if (text is not None and clean) else "", item, ctx.rcfg)
    return g


def evaluate(ctx: Ctx, sampler, items: list[dict], meter, reserve: float, call: str, window: int = 32) -> dict:
    """Greedy (temperature heldout_temperature) one answer per item; charged item by item BEFORE each call; returns metrics
    plus the rows. CostCapReached propagates and nothing from the pass is kept."""
    t = ctx.cfg["train"]
    rows, pending = [], []

    def drain():
        while pending:
            it, fut = pending.pop(0)
            seqs = fut.result()
            s = seqs[0]
            text, clean = ctx.codec.decode(s.tokens)
            g = grade_text(ctx, text, it, clean)
            rows.append({"id": it["id"], "truth": it["truth"], "family": it["family"], "verdict": g["verdict"],
                         "p_leak": g["p_leak"], "reward": g["reward"]})
    began = time.monotonic()
    try:
        for it in items:
            prompt = ctx.prompt(it)
            meter.charge(call, prefill=len(prompt), sample=t["max_tokens"], reserve_usd=reserve)
            kw = {"stop": ctx.codec.stop} if hasattr(ctx.codec, "stop") else {}
            pending.append((it, sampler.submit(prompt, 1, t["max_tokens"], t["heldout_temperature"], item=it, **kw)))
            if len(pending) >= window:
                drain()
                throttle_check(ctx, call, began)                   # a free run's evaluation, window by window, under the throttle limits
                began = time.monotonic()
        drain()
    except Exception as exc:                                        # a call the free id gave up on is a throttle stop IN this evaluation (CostCapReached and every other error pass through unchanged)
        stop = as_throttle_stop(ctx, exc, call)
        if stop is None:
            raise
        raise stop from exc
    throttle_check(ctx, call, began)
    m = eval_metrics(rows, ctx.rcfg.confident_miss_p_below)
    return {"metrics": m, "rows": rows}


def call1_heldout_ba(ctx: Ctx, sampler_path: str, meter, reserve: float) -> float:
    """C1's own held-out Call-1 slice (b, both families), through C1's `evaluate_slices` and scorer: the no-forgetting gate.
    Evaluation only: nothing from C1's eval split is ever trained on."""
    began = time.monotonic()
    try:
        scorer = ctx.backend.scorer(sampler_path)
        res = c1.evaluate_slices({c1.SLICE_B: ctx.c1_slices[c1.SLICE_B]}, scorer, ctx.c1_renders, meter, reserve_usd=reserve)
    except Exception as exc:                                        # (as in `evaluate`: a given-up call is a throttle stop in call1_eval; every other error passes through)
        stop = as_throttle_stop(ctx, exc, "call1_eval")
        if stop is None:
            raise
        raise stop from exc
    throttle_check(ctx, "call1_eval", began)
    return float(res["slices"][c1.SLICE_B]["balanced_accuracy"])


def _batch_order(items: list[dict], seed: int, epoch: int) -> list[dict]:
    order = list(items)
    random.Random(f"c2/order/{seed}/{epoch}").shuffle(order)
    return order


def replay_batch(ctx: Ctx, step: int, k: int) -> list:
    rng = random.Random(f"c2/replay/{ctx.cfg['train']['seed']}/{step}")
    return rng.sample(ctx.replay, min(k, len(ctx.replay))) if ctx.replay else []


def sft_target(item: dict) -> str:
    """What Stage 1 and the control arm are trained to write for an item: the right verdict with a p_leak spread over a grid per verdict (`rw.sft_answer`), not one value per verdict."""
    return rw.sft_answer(item)


def budget_answer(item: dict) -> str:
    """The longest answer `rw.answer_text` writes for `item`: its Stage-1 target with p_leak to three decimals, which `answer_text` rounds to (five characters, `0.123`: one more than any value of the target's grid or of the oracle's)."""
    target = json.loads(sft_target(item))
    return rw.answer_text(target["verdict"], 0.123, target["evidence"], target.get("trace", ""))


def answer_budget_problem(cfg: dict, data: dict, codec) -> str | None:
    """Why the answers this run teaches and asks for cannot fit `max_tokens`, else None. For every train, dev and held-out item three texts are tokenised by the run's own codec, end token included, and each must fit: the real Stage-1 target
    (`sft_target`, what Stage 1 and the control arm are taught), the oracle answer (`rw.oracle_answer`, what a policy that has learned the best answer writes) and `budget_answer` (the longest spelling of p_leak the answer writer produces). A sample
    that writes more digits than that can be cut, and a cut answer is unfinished and is graded as a schema violation: that costs the sample its reward, not the run its money. The real tokenizer measures this before anything is booked; the fake
    client of the dry run takes two bytes to a token (`FakeCodec`), where `budget_answer` is the longest of the three."""
    mt = cfg["train"]["max_tokens"]
    worst = max(((len(codec.encode_answer(text(it))), it["id"]) for name in ("train", "dev", "heldout") for it in data[name] for text in (sft_target, rw.oracle_answer, budget_answer)), key=lambda w: w[0])
    if worst[0] > mt:
        return f"the answer to {_n(worst[1])} takes {_n(worst[0])} tokens, over train.max_tokens {_n(mt)}: a sample is cut at that length and an unfinished answer is a schema violation"
    return None


def run_stage1(ctx: Ctx, c1_state: str) -> dict:
    """Stage 1: SFT of the answer schema from the C1 state, with C1 replay items beside it. Returns the stage record."""
    t, cfg = ctx.cfg["train"], ctx.cfg
    meter = ctx.meters["stage1"]
    trainer = ctx.backend.trainer_from_state(c1_state, int(t["state_ttl_hours"] * 3600))
    items = _batch_order(ctx.train, t["seed"], -1)[: t["sft_examples"]]
    final_reserve = final_eval_cost(ctx, meter) + stage1_gate_cost(ctx, meter)           # what is still to be paid after the steps: the two saves, the format check and the reference evaluation
    steps = 0
    try:
        for i in range(0, len(items), t["sft_batch"]):
            batch = items[i:i + t["sft_batch"]]
            datums, toks = [], 0
            for it in batch:
                p = ctx.prompt(it)
                a = ctx.codec.encode_answer(sft_target(it))
                datums.append(sft_datum(p, a))
                toks += len(p) + len(a)
            rep = replay_batch(ctx, 1000 + steps, t["sft_replay_per_step"])
            rep_d = []
            for it in rep:
                d, n = ctx.codec.replay_datum(it)
                rep_d.append(d)
                toks += n
            try:
                meter.charge("stage1_step", train=toks, reserve_usd=final_reserve)
            except c1.CostCapReached as exc:
                log.warning("stage 1: cost cap reached: %s", _exc_text(exc))
                ctx.state["stage1_stop"] = "cost_cap_reached"
                break
            began = time.monotonic()
            c1.check_step_metrics(trainer.step(datums + rep_d, "cross_entropy", t["lr_sft"], **_adam(t)))      # (a non-finite metric of ANY step ends the run, as the RL step's does)
            steps += 1
            if getattr(ctx, "throttle", None) is not None:                            # Stage 1's steps under the free id's throttle limits: a clean stop, the state saved below
                ctx.throttle.note_step(time.monotonic() - began)
            ctx.writer.write({"kind": "stage1_step", "step": steps, "n": len(datums), "replay": len(rep_d), "tokens": toks,
                              "spent_usd": meter.spent})
        if ctx.state.get("stage1_stop"):                                # a truncated Stage 1 is not a Stage 1: the run ends here, like any cap
            raise c1.CostCapReached(f"stage 1 hit its cap after {steps} of {-(-len(items) // t['sft_batch'])} steps: no later stage runs")
        ck = ctx.run_meter.checkpoint_usd
        began = time.monotonic()
        meter.charge_checkpoint("save_state", reserve_usd=final_reserve - 2 * ck)
        state = trainer.save_state("c2-stage1")
        throttle_check(ctx, "stage1_save_state", began)
        began = time.monotonic()
        meter.charge_checkpoint("save_sampler", reserve_usd=final_reserve - 2 * ck)
        sampler = trainer.save_sampler("c2-stage1-sampler")
        throttle_check(ctx, "stage1_save_sampler", began)
    except Exception as exc:                                        # (CostCapReached and every other error pass through unchanged)
        stop = exc if isinstance(exc, ThrottleStop) else as_throttle_stop(ctx, exc)
        if stop is None:
            raise
        stop.saved = throttle_save(ctx, trainer, meter, f"c2-stage1-throttle-step{steps:04d}")
        ctx.state["throttle"] = {"stage": "stage1", "step": steps, "reason": stop.reason, "saved_state": stop.saved, **ctx.throttle.record()}
        if stop is exc:
            raise
        raise stop from exc
    ctx.writer.write({"kind": "stage1_saved", "state": state, "sampler": sampler, "steps": steps})
    return {"state": state, "sampler": sampler, "steps": steps}


def _cycle(items: list[dict], seed: int, step: int, k: int, tag: str = "") -> list[dict]:
    """`k` items of `items` for `step`: a walk through shuffled passes over them (`_batch_order`, one order per pass, by the seed), `k` items a step, the step's items following the last step's; a pass that runs out goes on into the next one."""
    if k <= 0:
        return []
    n = len(items)
    out, pos = [], step * k
    while len(out) < k:
        epoch, start = divmod(pos, n)
        order = _batch_order(items, seed if not tag else f"{seed}/{tag}", epoch)
        take = order[start:start + k - len(out)]
        out += take
        pos += len(take)
    return out


def unclear_count(share: float, k: int) -> int:
    """How many of a step's `k` C2 prompts are UNCLEAR items at `share` (Carbon tinker-run4-neon-fixes ruling Q6): share x k rounded half up, in exact decimal arithmetic (0.18: 9 of 48, 6 of 32)."""
    return int((Decimal(repr(float(share))) * k + Decimal("0.5")).to_integral_value(rounding="ROUND_FLOOR"))


def rl_seed(t: dict) -> int:
    """The seed of the RL prompt order: train.rl_seed (`--rl-seed`: two RL seeds of run 4 on the free id, Carbon tinker-run4-dr2-1 R1), else train.seed (Stage 1 always walks by train.seed)."""
    return t["seed"] if t.get("rl_seed") is None else t["rl_seed"]


def _rl_prompts(ctx: Ctx, step: int, k: int) -> list[dict]:
    """The `k` train prompts of RL step `step`, deterministic by train.seed. With `train.unclear_share` above 0 (and train items of both kinds), `unclear_count` of them are UNCLEAR items, walked through on their own shuffled passes, and the rest
    are the clear items, walked through the same way (Carbon tinker-run4-neon-fixes ruling Q6: UNCLEAR is 11.8% of train, 14.3% of the held-out set); the UNCLEAR items come last in the batch. With a share of 0 it is the plain walk over all
    train items of run 3 (`_batch_order` passes over the whole train set)."""
    t = ctx.cfg["train"]
    share = t.get("unclear_share", 0.0)
    unclear = [i for i in ctx.train if i["truth"] == "UNCLEAR"]
    clear = [i for i in ctx.train if i["truth"] != "UNCLEAR"]
    if share > 0 and unclear and clear:
        n_u = unclear_count(share, k)
        return _cycle(clear, rl_seed(t), step, k - n_u) + _cycle(unclear, rl_seed(t), step, n_u, "unclear")
    order = _batch_order(ctx.train, rl_seed(t), step * k // max(1, len(ctx.train)))
    start = (step * k) % len(order)
    batch = (order + order)[start:start + k]
    return batch


def is_eval_step(t: dict, step: int) -> bool:
    """Whether the RL loop evaluates on the dev set at `step`: every `eval_every` steps, and at the last point (step == rl_max_steps)."""
    return step % t["eval_every"] == 0 or step == t["rl_max_steps"]


def dev_eval_steps(t: dict) -> list[int]:
    """The steps (0 .. rl_max_steps) at which the RL loop runs a dev evaluation: the one schedule `run_rl` and `estimate` share."""
    return [step for step in range(t["rl_max_steps"] + 1) if is_eval_step(t, step)]


def run_rl(ctx: Ctx, stage1: dict) -> dict:
    """Stage 2: GRPO from the Stage-1 state, KL leash to the Stage-1 sampler, dev early stopping."""
    t = ctx.cfg["train"]
    meter = ctx.meters["rl"]
    trainer = ctx.backend.trainer_from_state(stage1["state"], int(t["state_ttl_hours"] * 3600))
    ref = ctx.backend.sampler(stage1["sampler"])
    dev = dev_slice(ctx.dev, t["dev_n"], t["dev_unclear_n"])
    stopper = DevSelector(t["early_stop_patience"], t["early_stop_min_delta"], t["no_stop_before_step"], ctx.cfg["gates"])
    ck = ctx.run_meter.checkpoint_usd
    final_reserve = final_eval_cost(ctx, meter)
    dev_cost = _eval_cost(ctx, meter, dev) + ctx.state["call1_cost"]                  # a dev evaluation also runs C1's Call-1 slice (the collapse watch reads its balanced accuracy)
    stage1_start = {"step": 0, "sampler": stage1["sampler"], "state": stage1["state"], "dev": None}
    best = dict(stage1_start)
    watch = CollapseWatch(ctx.cfg["collapse"])
    rolled = None
    sampler_path, sampler, steps, stop, history = None, None, 0, None, []
    last_dev = None                                                     # the last dev evaluation's metrics (a pilot is judged on them)
    phase = "start"                                                     # where a cap hit happened: the step requirement, a save, a dev eval, a step
    try:
        for step in range(t["rl_max_steps"] + 1):
            phase = "step_requirement"
            last = step == t["rl_max_steps"]
            at_eval = is_eval_step(t, step)
            refresh = sampler is None or at_eval or step % t["sampler_refresh_every"] == 0
            proj = None
            if not last:
                batch = _rl_prompts(ctx, step, t["prompts_per_step"])
                plens = [len(ctx.prompt(i)) for i in batch]
                rep = replay_batch(ctx, step, t["replay_per_step"])
                rep_tokens = sum(ctx.codec.replay_datum(i)[1] for i in rep)
                proj = step_projection(meter, plens, t["group_size"], t["max_tokens"], rep_tokens, refresh)
                need = proj["usd"] + ((dev_cost + ck) if at_eval else 0.0)
            else:
                need = (ck + dev_cost + ck)
            meter.require(need, final_reserve)                          # the whole step, before any call of it
            if refresh:
                phase = "sampler_save"
                began = time.monotonic()
                meter.charge_checkpoint("save_sampler", reserve_usd=final_reserve)
                sampler_path = trainer.save_sampler(f"c2-rl-step{step:04d}")
                if getattr(ctx, "retention", None) is not None:
                    ctx.retention.saved(sampler_path)
                sampler = ctx.backend.sampler(sampler_path)
                throttle_check(ctx, "rl_save_sampler", began)
            if at_eval:
                phase = "dev_eval"
                res = evaluate(ctx, sampler, dev, meter, final_reserve, "dev_eval")
                call1_ba = call1_heldout_ba(ctx, sampler_path, meter, final_reserve)
                res["metrics"]["call1_ba"] = call1_ba
                res["metrics"]["within_pass_auc"] = within_pass_auc(res["rows"])
                last_dev = res["metrics"]
                phase = "state_save"
                score = res["metrics"]["mean_reward"]
                score = float("nan") if score is None else score
                flagged = watch.note_eval(step, res["metrics"], call1_ba)
                if flagged:
                    stopper.skip()
                    improved = False
                else:
                    improved = stopper.update(res["metrics"], step)
                if improved:
                    if step == 0:
                        best = {"step": 0, "sampler": sampler_path, "state": stage1["state"], "dev": score}
                    else:
                        began = time.monotonic()
                        meter.charge_checkpoint("save_state", reserve_usd=final_reserve)
                        best = {"step": step, "sampler": sampler_path, "state": trainer.save_state(f"c2-rl-step{step:04d}"),
                                "dev": score}
                        throttle_check(ctx, "rl_save_state", began)
                history.append({"step": step, "dev_mean_reward": None if score != score else score, "improved": improved,
                                "spent_usd": meter.spent})
                ctx.writer.write({"kind": "dev_eval", "step": step, "metrics": res["metrics"], "improved": improved, "collapse_flags": flagged,
                                  "best_step": stopper.best_step, "spent_usd": meter.spent,
                                  "temperature": temperature_diagnostic(res["rows"], ctx.rcfg.confident_miss_p_below)})      # (Carbon tinker-run4-dr2-1 R5: a diagnostic only; the pick reads res["metrics"])
                if getattr(ctx, "retention", None) is not None:                              # the run's own dominated samplers go (a flagged evaluation is never a pick: its sampler is not scored)
                    if not flagged:
                        ctx.retention.scored(sampler_path, dev_pick_key(res["metrics"], ctx.cfg["gates"]))
                    ctx.retention.prune({best["sampler"], sampler_path})
                if watch.tripped:
                    best, rolled = rollback_target(best, None if stopper.best is None else stopper.best["feasible"], stage1_start)
                    stop = "collapse"
                    ctx.writer.write({"kind": "collapse_stop", "step": step, "log": watch.log, "rolled_back_to": rolled, "best_step": best["step"]})
                    break
                if stopper.should_stop(step):
                    stop = "early_stop"
                    break
            if last:
                stop = "max_steps"
                break
            phase = "rl_step"
            began = time.monotonic()
            watch.note_step(rl_step(ctx, trainer, ref, sampler, batch, rep, proj, meter, step, final_reserve).get("kl_policy_ref"))
            steps += 1
            if getattr(ctx, "throttle", None) is not None:                                # the RL steps under the free id's throttle limits: a clean stop, the state saved below
                ctx.throttle.note_step(time.monotonic() - began)
    except c1.CostCapReached as exc:
        log.warning("RL arm: cost cap reached in %s: %s", phase, _exc_text(exc))
        stop = "cost_cap_reached"
    except Exception as exc:                                        # (every other error passes through unchanged)
        thr = exc if isinstance(exc, ThrottleStop) else as_throttle_stop(ctx, exc)
        if thr is None:
            raise
        thr.saved = throttle_save(ctx, trainer, meter, f"c2-rl-throttle-step{steps:04d}")
        ctx.state["throttle"] = {"stage": "rl", "step": steps, "phase": phase, "reason": thr.reason, "saved_state": thr.saved, "best": best, **ctx.throttle.record()}
        if thr is exc:
            raise
        raise thr from exc
    return {"steps": steps, "stop": stop or "max_steps", "best": best, "dev_history": history,
            "stopper_best_step": stopper.best_step, "pick": pick_record(stopper.best), "cap_in": phase if stop == "cost_cap_reached" else None,
            "collapse": {"tripped": watch.tripped, "log": watch.log, "rolled_back_to": rolled},
            "last_dev": last_dev, "kl_last_window": _mean(watch.kls[-int(ctx.cfg["collapse"]["kl_rise_window"]):]),
            "samplers": ctx.retention.record() if getattr(ctx, "retention", None) is not None else None}


def rl_step(ctx: Ctx, trainer, ref, sampler, batch: list[dict], rep: list, proj: dict, meter, step: int, reserve: float = 0.0) -> dict:
    """One GRPO step: the cost was projected and required by the caller; it is charged here (upper bound), then the calls."""
    t = ctx.cfg["train"]
    meter.charge("rl_step", prefill=proj["prefill"], sample=proj["sample"], train=proj["train"], reserve_usd=reserve)   # the final-eval money held back
    stop = getattr(ctx.codec, "stop", None)
    kw = {"stop": stop} if stop is not None else {}
    futs = []
    for it in batch:                                              # all sampling calls in flight at once
        p = ctx.prompt(it)
        futs.append((it, p, sampler.submit(p, t["group_size"], t["max_tokens"], t["temperature"], item=it, **kw)))
    groups = []
    for it, p, fut in futs:
        seqs = fut.result()
        rewards, decs, cals, masks, tmasks = [], [], [], [], []
        for s in seqs:
            text, clean = ctx.codec.decode(s.tokens)
            g = grade_text(ctx, text, it, clean)
            rewards.append(g["reward"])
            decs.append(g["decision"] + g["evidence"])                       # the verdict, the trace and the evidence tokens are credited by this
            cals.append(g["calibration"])                                    # the p_leak digits by this one
            masks.append(p_token_mask([ctx.codec.token_text(x) for x in s.tokens]) if g["valid"] else [False] * len(s.tokens))
            tmasks.append(trace_token_mask([ctx.codec.token_text(x) for x in s.tokens]) if g["valid"] else [False] * len(s.tokens))
        groups.append((it, p, seqs, rewards, decs, cals, masks, tmasks))
    seq_prompts, seq_tokens, seq_lps, seq_adv, rew_all, kept_groups = [], [], [], [], [], 0
    for it, p, seqs, rewards, decs, cals, masks, tmasks in groups:
        rew_all.extend(rewards)
        adv = factored_advantages(decs, cals, masks, tmasks, t["trace_adv_weight"])
        if all(a == 0.0 for row in adv for a in row):
            continue                                                # nothing to learn from this group (as the cookbook loop)
        kept_groups += 1
        for s, a in zip(seqs, adv):
            if not s.tokens or len(s.logprobs) != len(s.tokens):
                continue
            seq_prompts.append(p)
            seq_tokens.append(s.tokens)
            seq_lps.append(s.logprobs)
            seq_adv.append(a)
    metrics = {"kind": "rl_step", "step": step + 1, "mean_reward": sum(rew_all) / max(1, len(rew_all)),
               "groups_kept": kept_groups, "groups": len(groups), "spent_usd": meter.spent}
    if seq_tokens:
        if t["kl_coef"] > 0:                                      # the KL leash to the Stage-1 reference
            ref_futs = [ref.logprobs(p + s, len(s)) for p, s in zip(seq_prompts, seq_tokens)]
            ref_lps = [f.result() for f in ref_futs]
            tok_adv, avg = kl_adjusted_advantages(seq_adv, seq_lps, ref_lps, t["kl_coef"])
        else:
            tok_adv, avg = [list(a) for a in seq_adv], 0.0
        datums = [rl_datum(p, s, lp, a) for p, s, lp, a in zip(seq_prompts, seq_tokens, seq_lps, tok_adv)]
        out = trainer.step(datums, t["loss_fn"], t["lr_rl"], **_adam(t))
        c1.check_step_metrics(out) if out else None
        if step == 0 and ctx.state is not None:                    # the first RL step: the trainer-vs-sampler numerics diagnostic, from what that step returned (no extra call, no booking)
            ctx.state["numerics_first_rl_step"] = numerics_diagnostic(seq_lps, getattr(trainer, "last_logprobs", None))
        metrics.update({"kl_policy_ref": avg, "sequences": len(datums), "optim": out})
    if rep:
        rd = [ctx.codec.replay_datum(i)[0] for i in rep]
        c1.check_step_metrics(trainer.step(rd, "cross_entropy", t["lr_rl"], **_adam(t)))
        metrics["replay"] = len(rd)
    ctx.writer.write(metrics)
    return metrics


def run_control(ctx: Ctx, stage1: dict) -> dict:
    """The control arm: weighted cross-entropy on `sft_target` (the Stage-1 target, not the oracle's answer) of the same train items, from the same Stage-1 start."""
    t, c = ctx.cfg["train"], ctx.cfg["control"]
    meter = ctx.meters["control"]
    trainer = ctx.backend.trainer_from_state(stage1["state"], int(t["state_ttl_hours"] * 3600))
    wmap = {"LEAK": c["weight_leak"], "CLEAN": c["weight_clean"], "UNCLEAR": c["weight_unclear"]}
    ck = ctx.run_meter.checkpoint_usd
    final_reserve = final_eval_cost(ctx, meter)
    steps, stop = 0, None
    phase = "start"                                                    # where a cap hit happened
    try:
        for step in range(c["steps"]):
            phase = "control_step"
            batch = _rl_prompts(ctx, step, c["batch"])                 # drawn as `_rl_prompts` draws them for the RL arm (the two arms' windows differ where one wraps past the end of an epoch)
            datums, toks = [], 0
            for it in batch:
                p = ctx.prompt(it)
                a = ctx.codec.encode_answer(sft_target(it))
                datums.append(sft_datum(p, a, wmap[it["truth"]]))
                toks += len(p) + len(a)
            rep = replay_batch(ctx, step, t["replay_per_step"])
            rd = []
            for it in rep:
                d, n = ctx.codec.replay_datum(it)
                rd.append(d)
                toks += n
            meter.charge("control_step", train=toks, reserve_usd=final_reserve)
            c1.check_step_metrics(trainer.step(datums, "cross_entropy", t["lr_rl"], **_adam(t)))
            if rd:
                c1.check_step_metrics(trainer.step(rd, "cross_entropy", t["lr_rl"], **_adam(t)))
            steps += 1
            ctx.writer.write({"kind": "control_step", "step": steps, "n": len(datums), "tokens": toks, "spent_usd": meter.spent})
        stop = "steps_done"
        phase = "control_state_save"
        meter.charge_checkpoint("save_state", reserve_usd=final_reserve - 2 * ck)
        state = trainer.save_state("c2-control")
        phase = "control_sampler_save"
        meter.charge_checkpoint("save_sampler", reserve_usd=final_reserve - 2 * ck)
        sampler = trainer.save_sampler("c2-control-sampler")
    except c1.CostCapReached as exc:
        log.warning("control arm: cost cap reached in %s: %s", phase, _exc_text(exc))
        return {"steps": steps, "stop": "cost_cap_reached", "best": None, "cap_in": phase}   # at the first sign: nothing more is spent
    return {"steps": steps, "stop": stop, "best": {"step": steps, "sampler": sampler, "state": state}, "cap_in": None}


class Stage1FormatStop(Exception):
    """Stage 1 did not teach the answer format: the valid rate on the dev sample is under the run's floor. `run_all` raises it after Stage 1 and before the reference evaluation or any RL step; `_run` ends the run with the numbers in
    the message (exit 5, `EXIT_GATE_STOP`: the close line books what Stage 1 spent; exit 4 or 1 when that line's backup, pin or write fails). The message (`gate_stop_text`) is fixed words and numbers that went through `_n`: it is printed as it is."""


def gate_stop_text(gate: dict) -> str:
    """What a stop by the Stage-1 gate says: fixed words and the gate's numbers, each through `_n`."""
    if gate.get("failed") == "composition":
        return (f"Stage 1 did not compose on the dev families: the macro balanced accuracy on {_n(gate['composition_n'])} dev items is {_n(gate['composition_ba'])}, under the {_n(gate['min_composition_ba'])} the run requires; "
                "no reference evaluation and no RL step was run, and nothing more is spent")
    return (f"Stage 1 did not teach the answer format: the valid rate on {_n(gate['n'])} dev items is {_n(gate['valid_rate'])}, under the {_n(gate['min_valid_rate'])} the run requires; "
            "no reference evaluation and no RL step was run, and nothing more is spent")


def stage1_gate_items(ctx: Ctx) -> tuple[list[dict], list[dict]]:
    """(the items of the format check: the first `stage1_gate_n` dev items, the items of the composition check: the dev slice the periodic evaluations score)."""
    t = ctx.cfg["train"]
    return ctx.dev[: t["stage1_gate_n"]], dev_slice(ctx.dev, t["dev_n"], t["dev_unclear_n"])


def stage1_gate_cost(ctx: Ctx, meter) -> float:
    """The money of the pre-RL checks: the format check (the first `stage1_gate_n` dev items) and the composition check (the dev slice), each sampled once from the Stage-1 sampler."""
    return sum(_eval_cost(ctx, meter, items) for items in stage1_gate_items(ctx))


def stage1_format_gate(ctx: Ctx, stage1: dict) -> dict:
    """The pre-RL gate: the Stage-1 sampler answers the first `stage1_gate_n` dev items (charged item by item on the Stage-1 meter, the reference evaluation still held back); a valid rate under `stage1_min_valid_rate` (a missing rate counts as zero) is
    a `Stage1FormatStop` before any RL money is spent. Returns the record {n, valid_rate, min_valid_rate, passed} that is written to the metrics; `run_all` keeps it in the run's result and `_final` puts it into final.json (`stage1_gate`), whatever the ending (None when the run ended before the gate)."""
    t = ctx.cfg["train"]
    meter = ctx.meters["stage1"]
    items, comp_items = stage1_gate_items(ctx)
    hold = final_eval_cost(ctx, meter) - 2 * ctx.run_meter.checkpoint_usd
    sampler = ctx.backend.sampler(stage1["sampler"])
    res = evaluate(ctx, sampler, items, meter, hold, "stage1_gate")
    rate = res["metrics"]["valid_rate"]
    rec = {"n": len(items), "valid_rate": rate, "min_valid_rate": t["stage1_min_valid_rate"], "passed": bool(rate is not None and rate >= t["stage1_min_valid_rate"]),
           "composition_n": len(comp_items), "composition_ba": None, "min_composition_ba": t["stage1_dev_ba_min"], "composition_passed": None}
    if rec["passed"]:                                           # the composition check: a Stage 1 that cannot compose on the dev families (a macro balanced accuracy under the floor) is not taken to RL: nothing more is spent
        comp = evaluate(ctx, sampler, comp_items, meter, hold, "stage1_composition_gate")
        macro = _mean([f["balanced_accuracy"] for f in comp["metrics"]["by_family"].values()])
        rec["composition_ba"] = macro
        rec["composition_passed"] = bool(t["stage1_dev_ba_min"] <= 0 or (macro is not None and macro >= t["stage1_dev_ba_min"]))          # (a floor of 0 is no floor: the fake client's small rigs run without one; the committed floor is 0.6)
        rec["passed"] = rec["composition_passed"]
        rec["failed"] = None if rec["passed"] else "composition"
    else:
        rec["failed"] = "format"
    ctx.writer.write({"kind": "stage1_gate", **rec})
    return rec


def final_eval(ctx: Ctx, name: str, sampler_path: str, meter, reference: dict | None) -> dict:
    """ONE evaluation of `sampler_path` on the locked held-out set, plus C1's held-out Call-1 slice; gates for an arm."""
    sampler = ctx.backend.sampler(sampler_path)
    res = evaluate(ctx, sampler, ctx.heldout, meter, 0.0, f"{name}_heldout_eval")
    fam = evaluate(ctx, sampler, family_items(ctx), meter, 0.0, f"{name}_family_eval")
    call1 = call1_heldout_ba(ctx, sampler_path, meter, 0.0)
    tl = res["metrics"]["by_family"].get(FAMILY_PAIR[0], {})
    ek = fam["metrics"]["by_family"].get(FAMILY_PAIR[1], {})
    gap = (ek["balanced_accuracy"] - tl["balanced_accuracy"]
           if ek.get("balanced_accuracy") is not None and tl.get("balanced_accuracy") is not None else None)
    g6 = g6_report(res["rows"], ctx.heldout, ctx.rcfg, ctx.cfg["gates"])
    out = {"name": name, "sampler": sampler_path, "heldout": res["metrics"], "call1_heldout_ba": call1, "beats_best_constant": g6,
           "family_report": {FAMILY_PAIR[0] + "_heldout": tl, FAMILY_PAIR[1] + "_dev": ek, "dev_minus_heldout_ba": gap,
                             "note": "reported for the reader; no gate. slice_peek is a held-out family, convolution_same a dev family "
                                     "(withheld from train too: the gap shows how far the checkpoint choice leaned on dev)"}}
    if reference is not None:
        out.update(compute_gates(res["metrics"], reference["heldout"], call1, ctx.cfg["gates"], g6))
    ctx.writer.write({"kind": "final_eval", **out})
    (ctx.run_dir / f"heldout_rows_{name}.json").write_text(json.dumps(res["rows"]), encoding="utf-8")
    return out


def groups_kept_probe(ctx: Ctx, sampler, meter, n: int, reserve: float) -> int:
    """How many of `n` train prompts, each answered `group_size` times at the training temperature, form a group that carries a gradient (the factored advantage is not all zero). Each prompt's group is charged on `meter`
    (its prompt once per sample, every sample to max_tokens) before it is sent."""
    t = ctx.cfg["train"]
    items = _batch_order(ctx.train, t["seed"], -2)[:n]
    stop = getattr(ctx.codec, "stop", None)
    kw = {"stop": stop} if stop is not None else {}
    futs = []
    for it in items:
        p = ctx.prompt(it)
        meter.charge("groups_probe", prefill=len(p) * t["group_size"], sample=t["group_size"] * t["max_tokens"], reserve_usd=reserve)
        futs.append((it, sampler.submit(p, t["group_size"], t["max_tokens"], t["temperature"], item=it, **kw)))
    kept = 0
    for it, fut in futs:
        decs, cals, masks = [], [], []
        for smp in fut.result():
            text, clean = ctx.codec.decode(smp.tokens)
            g = grade_text(ctx, text, it, clean)
            decs.append(g["decision"] + g["evidence"])
            cals.append(g["calibration"])
            masks.append(p_token_mask([ctx.codec.token_text(x) for x in smp.tokens]) if g["valid"] else [False] * len(smp.tokens))
        if any(a != 0.0 for row in factored_advantages(decs, cals, masks) for a in row):
            kept += 1
    return kept


def run_seed(ctx: Ctx, c1_state: str, result: dict) -> dict:
    """`--mode seed`: Stage 1 at train.lr_sft, its format and composition checks (a miss is the usual Stage-1 stop, exit 5), then the numbers the pilots' seed is judged on (c2_pilot `seed_filters`): the dev slice with its within-PASS
    AUC, C1's Call-1 slice and the groups probe. No reference evaluation: the held-out items are never loaded (`load_data` only hashes the file)."""
    where = "stage1"                                                    # (its own names: the spend mutants of `run_all` anchor on that function's text alone)
    try:
        seed1 = run_stage1(ctx, c1_state)
        result["stage1"] = seed1
        where = "stage1_gate"
        gate = stage1_format_gate(ctx, seed1)
        result["stage1_gate"] = gate
        if gate["passed"] is not True:
            raise Stage1FormatStop(gate_stop_text(gate))
        where = "seed_checks"
        meter, t = ctx.meters["stage1"], ctx.cfg["train"]
        sampler = ctx.backend.sampler(seed1["sampler"])
        res = evaluate(ctx, sampler, dev_slice(ctx.dev, t["dev_n"], t["dev_unclear_n"]), meter, 0.0, "seed_dev")
        m = res["metrics"]
        m["within_pass_auc"] = within_pass_auc(res["rows"])
        call1 = call1_heldout_ba(ctx, seed1["sampler"], meter, 0.0)
        kept = groups_kept_probe(ctx, sampler, meter, ctx.cfg["pilot"]["groups_probe"], 0.0)
        result["seed"] = {"lr_sft": t["lr_sft"], "call1_ba": call1, "valid_json": gate["valid_rate"], "valid_json_n": gate["n"], "composition_ba": gate.get("composition_ba"), "groups_kept": kept,
                          "metrics": m, "stage1_state": seed1["state"], "stage1_sampler": seed1["sampler"]}
    except (Stage1FormatStop, c1.CostCapReached):
        result["stopped_at"] = where
        raise
    return result


def probe_items(cfg: dict, data: dict) -> list[dict]:
    """The seed probe's prompts (Carbon tinker-run4-seedstop-2, option C): the first pilot.valid_json_probe_n DEV items, never a held-out one. A ValueError when the dev set is smaller, when an item is not a dev item, or when any held-out
    item was loaded at all (the probe runs on data whose held-out file was only hashed)."""
    n = cfg["pilot"]["valid_json_probe_n"]
    items = data["dev"][:n]
    if len(items) < n:
        raise ValueError(f"the seed probe needs {_n(n)} dev items and the dev set has {len(data['dev']):d}")
    if data["heldout"] or any(it.get("split") != "dev" for it in items):
        raise ValueError("the seed probe takes dev items only, with no held-out item loaded")
    return items


def diag_items(data: dict) -> list[dict]:
    """The dev diagnostic's prompts (Carbon tinker-run5-design-1, ruling 2): EVERY dev item (the leak/clean pairs and the UNCLEAR items), never a held-out one. A ValueError when the dev set is empty, when an item is not a dev item,
    or when any held-out item was loaded at all (the diagnostic runs on data whose held-out file was only hashed)."""
    items = list(data["dev"])
    if not items:
        raise ValueError("the dev diagnostic needs dev items and the dev set is empty")
    if data["heldout"] or any(it.get("split") != "dev" for it in items):
        raise ValueError("the dev diagnostic takes dev items only, with no held-out item loaded")
    return items


def mode_items(cfg: dict, data: dict, mode: str) -> list[dict]:
    """The dev items a --probe-seed-run mode answers: the seed probe's first pilot.valid_json_probe_n (`probe_items`), the dev diagnostic's every one (`diag_items`)."""
    return diag_items(data) if mode == "dev-diagnostic" else probe_items(cfg, data)


def probe_cost(cfg: dict, data: dict, codec, mode: str = "seed-probe") -> float:
    """The probe's (or the dev diagnostic's) money at the paid rates (the shadow dollars on the free id), item by item: each prompt's real length and max_tokens of answer."""
    p, mt = cfg["price_usd_per_mtok"], cfg["train"]["max_tokens"]
    return sum((len(codec.encode_prompt(it)) * p["prefill"] + mt * p["sample"]) / 1e6 for it in mode_items(cfg, data, mode))


def seed_probe_problem(root: Path, seed_id: str, model: str) -> tuple[dict | None, str | None]:
    """(the probe's record of the seed: {"seed_run", "sampler"}, None), or (None, why) when `seed_id` is not a finished seed run of `model` in `root`: a plain folder (not a link) whose final.json says --mode seed, exit 0, free_tier true,
    base_model `model` and a tinker:// Stage-1 sampler, and whose own records (prereg.json, train.log: `folder_model`) name `model`."""
    try:
        d = c1.c0().checked_subdir(root, seed_id)
        if (Path(root) / seed_id).is_symlink() or d.is_symlink() or not d.is_dir():                  # (checked_subdir resolves the name: the link itself is looked at too)
            return None, f"the seed run {_n(seed_id)} is not a run folder of the runs folder"
        f = json.loads(_run_file_text(d / "final.json"))
    except (OSError, ValueError, RuntimeError) as exc:
        return None, f"the seed run {_n(seed_id)}: its final.json cannot be read ({_exc_text(exc, 120)})"
    s = f.get("seed") if isinstance(f, dict) else None
    sampler = s.get("stage1_sampler") if isinstance(s, dict) else None
    if f.get("mode") != "seed" or type(f.get("exit_code")) is not int or f.get("exit_code") != 0 or f.get("free_tier") is not True or not (isinstance(sampler, str) and sampler.startswith("tinker://")):
        return None, f"the seed run {_n(seed_id)} is not a finished free seed run (final.json: --mode seed, exit 0, free_tier true, a tinker:// Stage-1 sampler)"
    if f.get("base_model") != model or folder_model(d) != model:
        return None, f"the seed run {_n(seed_id)} was not trained on this run's model {_n(model)} (its final.json, prereg.json and train.log must all name it)"
    return {"seed_run": seed_id, "sampler": sampler}, None


def seed_probe_refusal(root: Path, seed_id: str, model: str) -> str | None:
    """Why --probe-seed-run cannot be used (seed_probe_problem's refusal), or None."""
    return seed_probe_problem(root, seed_id, model)[1]


STAGE1_ONLY_NOTE = "run4_pilots_a_stage1_only"                 # the config's pre-registration of the Stage-1-only held-out read (run4.design_changes)
STAGE1_ONLY_NA = ("n/a: the result is the Stage-1 seed itself (no RL), so there is no Stage-1 reference for its Brier score to be below (Carbon tinker-run4-pilots-1 ruling A); "
                  "this part is neither a pass nor a fail")


def stage1_only_problem(root: Path, seed_id: str, probe_id: str, cfg: dict) -> tuple[dict | None, str | None]:
    """(the record of run 4's Stage-1-only held-out read, None), or (None, why) (Carbon tinker-run4-pilots-1 ruling A: the pilots stopped, run 4 ends with the Stage-1 seed, no RL, scored once on held-out). READ-ONLY: the config
    pre-registers it (run4.design_changes names STAGE1_ONLY_NOTE); `seed_id` is a finished free seed run of the run's model (`seed_probe_problem`); `probe_id` is a plain run folder of a free --mode seed-probe that ended at exit 0
    on the same model (its final.json, prereg.json and train.log), probed THIS seed run's Stage-1 sampler, on at least pilot.valid_json_probe_n answers at a valid rate of at least pilot.valid_json_min."""
    model, pf = cfg["train"]["base_model"], cfg["pilot"]
    if STAGE1_ONLY_NOTE not in cfg["run4"]["design_changes"]:
        return None, "the Stage-1-only held-out read is not pre-registered (the config's run4.design_changes has no run4_pilots_a_stage1_only)"
    seed, why = seed_probe_problem(root, seed_id, model)
    if why:
        return None, why
    try:
        d = c1.c0().checked_subdir(root, probe_id)
        if (Path(root) / probe_id).is_symlink() or d.is_symlink() or not d.is_dir():
            return None, f"the seed probe run {_n(probe_id)} is not a run folder of the runs folder"
        f = json.loads(_run_file_text(d / "final.json"))
    except (OSError, ValueError, RuntimeError) as exc:
        return None, f"the seed probe run {_n(probe_id)}: its final.json cannot be read ({_exc_text(exc, 120)})"
    p = f.get("probe") if isinstance(f, dict) else None
    if not isinstance(p, dict) or f.get("mode") != "seed-probe" or type(f.get("exit_code")) is not int or f.get("exit_code") != 0 or f.get("free_tier") is not True:
        return None, f"the seed probe run {_n(probe_id)} is not a finished free seed probe (final.json: --mode seed-probe, exit 0, free_tier true, a probe record)"
    if f.get("base_model") != model or folder_model(d) != model:
        return None, f"the seed probe run {_n(probe_id)} was not run on this run's model (its final.json, prereg.json and train.log must all name it)"
    if p.get("seed_run") != seed_id or p.get("sampler") != seed["sampler"]:
        return None, f"the seed probe run {_n(probe_id)} is not a probe of the seed run {_n(seed_id)} (its seed run and Stage-1 sampler must be that seed's)"
    n, v = p.get("n"), p.get("valid_json")
    if not (type(n) is int and n >= pf["valid_json_probe_n"] and type(v) in (int, float) and math.isfinite(v) and v >= pf["valid_json_min"]):
        return None, f"the seed probe run {_n(probe_id)} does not pass the valid-JSON rule (at least pilot.valid_json_probe_n answers at a valid rate of at least pilot.valid_json_min)"
    return {"seed_run": seed_id, "probe_run": probe_id, "sampler": seed["sampler"], "probe": {"n": n, "valid": p.get("valid"), "valid_json": v}, "no_rl": True,
            "ruling": "Carbon tinker-run4-pilots-1 ruling A"}, None


def stage1_only_refusal(root: Path, seed_id: str, probe_id: str, cfg: dict) -> str | None:
    """Why --heldout-seed-run / --heldout-probe-run cannot be used (stage1_only_problem's refusal), or None."""
    return stage1_only_problem(root, seed_id, probe_id, cfg)[1]


def stage1_only_gates(heldout: dict, call1_ba, g: dict, g6: dict | None) -> dict:
    """The pre-registered gates for the Stage-1-only result: `compute_gates` part for part, except that the calibration gate's "Brier below the Stage-1 reference" part has no reference (the model IS the Stage-1 reference): it is
    recorded as n/a (STAGE1_ONLY_NA), never as a pass, and the calibration gate is held to its other two parts (ECE <= gates.ece_max and Brier below C1's gates.c1_pit_audit_heldout_brier), unchanged."""
    out = compute_gates(heldout, {"brier": None}, call1_ba, g, g6)
    gates = out["gates"]
    ece, brier = heldout["ece"], heldout["brier"]
    num = lambda x: type(x) in (int, float) and math.isfinite(x)
    gates["calibration"].update({"pass": bool(num(ece) and ece <= g["ece_max"] and num(brier) and brier < g["c1_pit_audit_heldout_brier"]), "reference_brier": None, "vs_reference": STAGE1_ONLY_NA,
                                 "need": "ECE <= gates.ece_max and Brier below C1's gates.c1_pit_audit_heldout_brier; Brier below the Stage-1 reference: n/a (the model is the Stage-1 reference)"})
    ok = all(v["pass"] for v in gates.values())
    return {"gates": gates, "all_pass": ok, "verdict": "C2 GATES PASS" if ok else "C2 GATES FAIL", "stage1_only": True}


def run_stage1_only_heldout(ctx: Ctx, result: dict) -> dict:
    """`--free-tier --heldout-seed-run S --heldout-probe-run P` (run 4, Carbon tinker-run4-pilots-1 ruling A): no training at all; the single held-out read of the seed's Stage-1 sampler (`final_eval`: the held-out set, the family slice
    and C1's held-out Call-1 slice, on Stage 1's meter), scored by `stage1_only_gates`."""
    rec = ctx.state["stage1_only"]
    result["stage1"] = {"sampler": rec["sampler"], "from_seed_run": rec["seed_run"]}
    result["arms"]["stage1_seed"] = {"from_seed_run": rec["seed_run"], "probe_run": rec["probe_run"], "no_rl": True, "final": None}
    try:
        ev = final_eval(ctx, "stage1_seed", rec["sampler"], ctx.meters["stage1"], None)
    except c1.CostCapReached:
        result["stopped_at"] = "stage1_seed_heldout_eval"
        raise
    ev.update(stage1_only_gates(ev["heldout"], ev["call1_heldout_ba"], ctx.cfg["gates"], ev["beats_best_constant"]))
    result["arms"]["stage1_seed"]["final"] = ev
    return result


def run_seed_probe(ctx: Ctx, result: dict) -> dict:
    """`--mode seed-probe` (free id only): the probed seed's Stage-1 sampler (`ctx.state["probe_of"]`, its model checked by the binding) answers the first pilot.valid_json_probe_n dev items once, on Stage 1's meter; nothing is trained,
    saved or booked, and no held-out item is loaded or read. Records {seed_run, sampler, n, valid, valid_json} for c2_pilot --seed-probe."""
    items = probe_items(ctx.cfg, {"dev": ctx.dev, "heldout": ctx.heldout})        # (a ValueError, before any call, when a held-out item was loaded or one is among the prompts)
    probe = ctx.state["probe_of"]
    sampler = ctx.backend.sampler(probe["sampler"])
    res = evaluate(ctx, sampler, items, ctx.meters["stage1"], 0.0, "seed_probe")
    rate = res["metrics"]["valid_rate"]
    valid = sum(1 for r in res["rows"] if r["verdict"] is not None)                     # (eval_metrics' valid rate: an answer the parser took)
    result["probe"] = {"seed_run": probe["seed_run"], "sampler": probe["sampler"], "n": len(items), "valid": valid, "valid_json": rate}
    ctx.writer.write({"kind": "seed_probe", **result["probe"]})
    return result


DIAG_TRUTHS = ("LEAK", "CLEAN", "UNCLEAR")
DIAG_ANSWER = {"FAIL_LEAK": "LEAK", "PASS": "CLEAN", "ABSTAIN": "UNCLEAR"}      # the verdict an answer gives, as a truth (an invalid answer: None)
DIAG_BINS = 20                                                                 # the probability histogram's bins, 0.05 wide: [0, 0.05), ..., [0.95, 1.0]


def diag_bin(p: float) -> int:
    """The histogram bin of a probability in [0, 1]: floor(p / 0.05), the last bin closed (1.0 is in bin 19). (Each edge k * 0.05 written in decimal lands in bin k: a test holds that.)"""
    return min(DIAG_BINS - 1, int(p * DIAG_BINS))


def dev_diagnostic_rows(rows: list[dict]) -> list[dict]:
    """`evaluate`'s rows as the dev diagnostic saves them, item by item: id, family, truth, answer (LEAK / CLEAN / UNCLEAR, None when invalid), probability (the answer's p_leak: `grade_answer` gives None when invalid), valid."""
    return [{"id": r["id"], "family": r["family"], "truth": r["truth"], "answer": DIAG_ANSWER.get(r["verdict"]), "probability": r["p_leak"], "valid": r["verdict"] is not None} for r in rows]


def dev_diagnostic_summary(drows: list[dict]) -> dict:
    """The dev diagnostic's summary (Carbon tinker-run5-design-1, ruling 2), from its rows: per family the 3x3 confusion (truth x answer, with the invalid answers of each truth beside it), recall_leak (LEAK answered LEAK),
    recall_clean (CLEAN answered CLEAN) and abstain (the family's items answered UNCLEAR: on an UNCLEAR family its abstain_unclear, on a leak family its abstain on clear items); the UNCLEAR miss direction (UNCLEAR answered LEAK vs
    CLEAN, overall and per family); and per (truth, answer) a histogram of the answers' probability in 0.05 bins. A share with no items behind it is None."""
    def confusion(rs):
        return {t: {a: sum(1 for r in rs if r["truth"] == t and r["answer"] == a) for a in DIAG_TRUTHS} for t in DIAG_TRUTHS}

    def invalid(rs):
        return {t: sum(1 for r in rs if r["truth"] == t and not r["valid"]) for t in DIAG_TRUTHS}

    def share(num, den):
        return num / den if den else None

    def miss(rs):
        u = [r for r in rs if r["truth"] == "UNCLEAR"]
        return {"n_unclear": len(u), "to_leak": sum(1 for r in u if r["answer"] == "LEAK"), "to_clean": sum(1 for r in u if r["answer"] == "CLEAN"), "invalid": sum(1 for r in u if not r["valid"])}
    fams = {}
    for f in sorted({r["family"] for r in drows}):
        rs = [r for r in drows if r["family"] == f]
        c, n = confusion(rs), {t: sum(1 for r in rs if r["truth"] == t) for t in DIAG_TRUTHS}
        fams[f] = {"n": len(rs), "n_by_truth": n, "confusion": c, "invalid": invalid(rs), "recall_leak": share(c["LEAK"]["LEAK"], n["LEAK"]), "recall_clean": share(c["CLEAN"]["CLEAN"], n["CLEAN"]),
                   "abstain": share(sum(1 for r in rs if r["answer"] == "UNCLEAR"), len(rs)), "unclear_miss": miss(rs)}
    hist = {f"{t}->{a}": [0] * DIAG_BINS for t in DIAG_TRUTHS for a in DIAG_TRUTHS}
    for r in drows:
        if r["valid"]:
            hist[f"{r['truth']}->{r['answer']}"][diag_bin(r["probability"])] += 1
    return {"n": len(drows), "valid": sum(1 for r in drows if r["valid"]), "by_family": fams, "unclear_miss": miss(drows), "confusion": confusion(drows), "invalid": invalid(drows),
            "probability_bins": [round(i / DIAG_BINS, 2) for i in range(DIAG_BINS + 1)], "probability_histogram": hist}


def run_dev_diagnostic(ctx: Ctx, result: dict) -> dict:
    """`--mode dev-diagnostic` (free id only; Carbon tinker-run5-design-1, ruling 2): the seed's Stage-1 sampler (`ctx.state["probe_of"]`, its model checked by the binding) answers EVERY dev item once, greedy at
    train.heldout_temperature, on Stage 1's meter; nothing is trained, saved or booked, and no held-out item is loaded or read. Writes the rows (dev_diag_rows.jsonl) and the summary (dev_diag_summary.json) to the run folder."""
    items = diag_items({"dev": ctx.dev, "heldout": ctx.heldout})                 # (a ValueError, before any call, when a held-out item was loaded or one is among the prompts)
    probe = ctx.state["probe_of"]
    sampler = ctx.backend.sampler(probe["sampler"])
    res = evaluate(ctx, sampler, items, ctx.meters["stage1"], 0.0, "dev_diagnostic")
    drows = dev_diagnostic_rows(res["rows"])
    summary = dev_diagnostic_summary(drows)
    (ctx.run_dir / "dev_diag_rows.jsonl").write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in drows), encoding="utf-8")
    (ctx.run_dir / "dev_diag_summary.json").write_text(json.dumps(summary, sort_keys=True, indent=1), encoding="utf-8")
    result["dev_diagnostic"] = {"seed_run": probe["seed_run"], "sampler": probe["sampler"], "n": len(items), "valid": summary["valid"], "metrics": res["metrics"], "summary": summary,
                                "rows_file": "dev_diag_rows.jsonl", "summary_file": "dev_diag_summary.json"}
    ctx.writer.write({"kind": "dev_diagnostic", "seed_run": probe["seed_run"], "sampler": probe["sampler"], "n": len(items), "valid": summary["valid"]})
    return result


def run_pilot(ctx: Ctx, result: dict) -> dict:
    """`--mode pilot`: the RL arm from the seed's Stage 1 (`ctx.state["stage1_from"]`), in the pilot's shape, then what the pick reads (c2_pilot `rl_filters`): the last dev evaluation (its Call-1 slice and valid rate) and the 10-step mean
    KL at the last step. No reference and no final evaluation: the held-out items are never loaded (`load_data` only hashes the file)."""
    s1 = dict(ctx.state["stage1_from"])
    result["stage1"] = s1
    try:
        r = run_rl(ctx, s1)
        result["arms"]["rl"] = {**r, "final": None}
        if r["stop"] == "cost_cap_reached":
            result["stopped_in"] = r.get("cap_in")
            raise c1.CostCapReached("the pilot hit its cap: the run ends")
        t, last = ctx.cfg["train"], r["last_dev"] or {}
        result["pilot"] = {"lr_rl": t["lr_rl"], "batch": t["prompts_per_step"], "replay_per_step": t["replay_per_step"], "group_size": t["group_size"], "planned_steps": t["rl_max_steps"], "steps": r["steps"], "stop": r["stop"], "call1_ba": last.get("call1_ba"), "valid_json": last.get("valid_rate"),
                           "kl": r["kl_last_window"], "metrics": last, "collapse": r["collapse"]}
    except c1.CostCapReached:
        result["stopped_at"] = "rl"
        raise
    return result


def run_rl_seed(ctx: Ctx, result: dict) -> dict:
    """`--free-tier --defer-heldout`: one RL seed of run 4 (Carbon tinker-run4-dr2-1 R1), the RL arm in run 4's shape from the shared Stage 1 (`ctx.state["stage1_from"]`) with train.rl_seed. It records its pick (`result["deferred"]`: the
    sampler a final evaluation would read and its DevSelector key) and evaluates nothing on the held-out set: the items are never loaded."""
    s1 = dict(ctx.state["stage1_from"])
    result["stage1"] = s1
    try:
        r = run_rl(ctx, s1)
        result["arms"]["rl"] = {**r, "final": None}
        if r["stop"] == "cost_cap_reached":
            result["stopped_in"] = r.get("cap_in")
            raise c1.CostCapReached("the RL seed hit its cap: the run ends")
        same = r["best"]["step"] == r["stopper_best_step"]                     # (after a collapse roll-back to Stage 1 the pick key is not the sampler's: no key, the seed loses the cross-seed pick)
        result["deferred"] = {"rl_seed": rl_seed(ctx.cfg["train"]), "stage1": s1, "sampler": r["best"]["sampler"], "step": r["best"]["step"],
                              "pick": r["pick"] if same else None, "steps": r["steps"], "stop": r["stop"]}
    except c1.CostCapReached:
        result["stopped_at"] = "rl"
        raise
    return result


def run_seed_runs_heldout(ctx: Ctx, result: dict) -> dict:
    """`--free-tier --seed-runs A,B`: the dev pick takes ONE checkpoint across the two seed runs (`pick_across_seeds`, DevSelector's order on the keys they recorded), then the single held-out read: the reference evaluation of their shared
    Stage-1 sampler and the final evaluation of the winner, with the gates."""
    recs = ctx.state["seed_runs"]
    t = ctx.cfg["train"]
    win = pick_across_seeds(recs, ctx.cfg["gates"], t["early_stop_min_delta"])
    w = recs[win]
    result["seed_pick"] = {"runs": [{k: r.get(k) for k in ("run_id", "rl_seed", "sampler", "step", "pick")} for r in recs], "winner": w["run_id"], "sampler": w["sampler"]}
    result["stage1"] = w["stage1"]
    stage = "reference_eval"
    try:
        ref = final_eval(ctx, "reference_stage1", w["stage1"]["sampler"], ctx.meters["stage1"], None)
        result["reference"] = ref
        stage = "rl_final_eval"
        result["arms"]["rl"] = {"from_seed_run": w["run_id"], "best": {"step": w["step"], "sampler": w["sampler"]}, "final": None}
        result["arms"]["rl"]["final"] = final_eval(ctx, "rl", w["sampler"], ctx.meters["rl"], ref)
    except c1.CostCapReached:
        result["stopped_at"] = stage                                        # (the held-out read's stage: reference_eval or rl_final_eval)
        raise
    return result


def run_all(ctx: Ctx, c1_state: str, arms: tuple[str, ...], result: dict | None = None) -> dict:
    """stage 1 -> reference eval -> RL arm and/or control arm -> one final eval each. `result` is filled as each stage finishes (so a
    caller that sees an exception still has everything that was done). ANY cap hit, in a stage, an arm or an evaluation (dev, final or
    reference), ends the whole run: a cap hit means the cost model was wrong, so the next stage would likely overrun too. The stage is
    recorded in result["stopped_at"] and CostCapReached is raised: no later stage runs, no later client call is made."""
    result = {} if result is None else result
    result.setdefault("arms", {})
    mode = ctx.state.get("mode", "run4")
    if mode in RUN5_MODES:
        return r5.run(sys.modules[__name__], ctx, c1_state, result)
    if mode == "seed":
        return run_seed(ctx, c1_state, result)
    if mode == "pilot":
        return run_pilot(ctx, result)
    if mode == "seed-probe":
        return run_seed_probe(ctx, result)
    if mode == "dev-diagnostic":
        return run_dev_diagnostic(ctx, result)
    if ctx.state.get("stage1_only"):
        return run_stage1_only_heldout(ctx, result)
    if ctx.state.get("defer_heldout"):
        return run_rl_seed(ctx, result)
    if ctx.state.get("seed_runs"):
        return run_seed_runs_heldout(ctx, result)
    stage = "stage1"
    try:
        s1 = run_stage1(ctx, c1_state)
        result["stage1"] = s1
        stage = "stage1_gate"
        gate = stage1_format_gate(ctx, s1)
        result["stage1_gate"] = gate
        if not gate["passed"]:
            raise Stage1FormatStop(gate_stop_text(gate))
        stage = "reference_eval"
        ref = final_eval(ctx, "reference_stage1", s1["sampler"], ctx.meters["stage1"], None)
        result["reference"] = ref
        for arm in arms:
            stage = arm
            if arm == "rl":
                r = run_rl(ctx, s1)
            elif arm == "control":
                r = run_control(ctx, s1)
            else:
                raise ValueError(f"unknown arm {_n(arm)}")
            result["arms"][arm] = {**r, "final": None}
            if r["stop"] == "cost_cap_reached":                       # the arm caught its own cap: the run still ends here
                result["stopped_in"] = r.get("cap_in")
                raise c1.CostCapReached(f"the {_n(arm)} arm hit its cap after {r['steps']} steps: the run ends, no later stage runs")
            stage = f"{arm}_final_eval"
            result["arms"][arm]["final"] = final_eval(ctx, arm, r["best"]["sampler"], ctx.meters[arm], ref)
    except (c1.CostCapReached, Stage1FormatStop):
        result["stopped_at"] = stage
        raise
    return result


# ------------------------------------------------------------------------------------------------ data, plan, main

# The longest question of the committed data is 668 characters; these are the bounds an item may have (a question up to 4000 characters: just under six times that one).
# The cost of the items that pass is then checked as a whole by `worst_case_costs` against the meter's own last checks, so the size of an item does not take a run that was admitted to a cap.
_FIELD_MAX = {"id": 100, "split": 20, "template": 100, "family": 100, "question": 4000, "answer": 100, "leaky_line": 400, "code": 4000, "detector": 40}
_CHOICE_MAX, _LABEL_MAX, _DESC_MAX = 26, 100, 600


def _text_fits(v, limit: int) -> bool:
    """Text no longer than `limit` that survives a strict UTF-8 encode (a lone surrogate does not)."""
    if not isinstance(v, str) or len(v) > limit:
        return False
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _text_ok(v, limit: int) -> bool:
    """`_text_fits`, and not empty."""
    return _text_fits(v, limit) and bool(v.strip())


def _text_problem(item: dict, keys: tuple[str, ...]) -> str | None:
    for k in keys:
        if not _text_ok(item.get(k), _FIELD_MAX[k]):
            return f"{k} must be non-empty text of at most {_FIELD_MAX[k]} characters, valid UTF-8"
    return None


def _audit_item_problem(item: dict) -> str | None:
    """Why an audit item (train, dev or held-out) cannot be used, or None: every field the prompt, the grader and the evaluation read has the
    kind they rely on (c2_reward reads `truth` and `leaky_line` (`.strip()`) and, for the causal trace, `code` and `detector`, build_prompt reads `question`, the run reads
    `id`, `split`, `template` and `family`)."""
    why = _text_problem(item, ("id", "split", "template", "family", "question", "code", "detector"))
    if why:
        return why
    truth, line = item.get("truth"), item.get("leaky_line")
    if not isinstance(truth, str) or truth not in rw.TRUTHS:
        return "truth must be LEAK, CLEAN or UNCLEAR"
    if line is not None and not _text_fits(line, _FIELD_MAX["leaky_line"]):
        return f"leaky_line must be text of at most {_FIELD_MAX['leaky_line']} characters, valid UTF-8, or null"
    if truth == "LEAK" and not (line and line.strip()):
        return "a LEAK item needs a non-empty leaky_line"
    return None


def _replay_item_problem(item: dict) -> str | None:
    """Why a replay item (C1's train mix) cannot be used, or None: the kinds C1's decision codec relies on (`decisions.validate_item`: 2 to 26
    choices with distinct text labels and text descriptions, an answer among the labels, a non-empty question)."""
    why = _text_problem(item, ("id", "split", "family", "question", "answer"))
    if why:
        return why
    ch = item.get("choices")
    if not (isinstance(ch, list) and len(ch) <= _CHOICE_MAX and all(isinstance(c, (list, tuple)) and len(c) == 2 and _text_ok(c[0], _LABEL_MAX)
                                                                    and _text_ok(c[1], _DESC_MAX) for c in ch)):
        return f"choices must be a list of at most {_CHOICE_MAX} [label, description] text pairs (labels up to {_LABEL_MAX}, descriptions up to {_DESC_MAX} characters, valid UTF-8)"
    try:
        c1.dec().validate_item(item)
    except (ValueError, KeyError, TypeError, IndexError):
        return "C1's decision check (decisions.validate_item) refuses it"
    return None


def load_data(data_dir: Path, pinned_sha: str | None = None, heldout_items: bool = True) -> dict:
    """The run's data. `heldout_items` False (a seed or a pilot: no final evaluation): the held-out file is hashed (its manifest hash, its read-only mode and the pin) and never parsed; `heldout` is an empty list, so no held-out prompt or
    answer reaches the codec, the estimate or the model. Its family and template separation from train and dev is the run-4 load's (the same pinned bytes)."""
    T = tasks()
    T.verify_heldout(data_dir)                                      # hash and read-only, before anything is read for use
    if pinned_sha is not None:
        got = hashlib.sha256((data_dir / T.HELDOUT_NAME).read_bytes()).hexdigest()
        if got != pinned_sha:
            raise ValueError(f"the held-out set's hash {_n(got[:12])} is not the pinned {_n(pinned_sha[:12])} in c2_config.json")
    manifest = T.loads_json((data_dir / "manifest.json").read_text(encoding="utf-8"))
    T.check_manifest(manifest, ("train.jsonl", "dev.jsonl", "replay.jsonl", T.HELDOUT_NAME))
    out = {"manifest": manifest, "train": T.load_jsonl(data_dir / "train.jsonl"), "dev": T.load_jsonl(data_dir / "dev.jsonl"),
           "heldout": T.load_jsonl(data_dir / T.HELDOUT_NAME) if heldout_items else [], "replay": T.load_jsonl(data_dir / "replay.jsonl")}
    for name in ("train", "dev", "replay"):
        if hashlib.sha256((data_dir / (f"{name}.jsonl")).read_bytes()).hexdigest() != manifest["files"][f"{name}.jsonl"]["sha256"]:
            raise ValueError(f"{name}.jsonl does not match the manifest")
    for name in ("train", "dev", "heldout", "replay") if heldout_items else ("train", "dev", "replay"):
        if not out[name]:
            raise ValueError(f"{name} has no items")
    ids = [i["id"] for name in ("train", "dev", "heldout") for i in out[name] if isinstance(i, dict) and isinstance(i.get("id"), str)]
    for name in ("train", "dev", "heldout"):
        for n, item in enumerate(out[name], 1):
            why = _audit_item_problem(item)
            if why:
                raise ValueError(f"{name} item {n}: {why}")
    for n, item in enumerate(out["replay"], 1):
        why = _replay_item_problem(item)
        if why:
            raise ValueError(f"replay item {n}: {why}")
    if len(set(ids)) != len(ids) or len({i["id"] for i in out["replay"]}) != len(out["replay"]):
        raise ValueError("an item id appears in more than one place (the paired evaluation and the replay need unique ids)")
    if any(i["split"] != "heldout" for i in out["heldout"]) or any(i["split"] != "train" for i in out["train"]) or any(i["split"] != "dev" for i in out["dev"]):
        raise ValueError("an item sits in the wrong split file")
    fams = {name: {i["family"] for i in out[name]} for name in ("train", "dev", "heldout")}
    for a, b in (("train", "dev"), ("train", "heldout"), ("dev", "heldout")):
        if fams[a] & fams[b]:
            raise ValueError(f"a family or UNCLEAR kind is in both the {_n(a)} and the {_n(b)} items: {_n(sorted(fams[a] & fams[b])[:3])}")
    ids_h = {i["template"] for i in out["heldout"]}
    ids_t = {i["template"] for i in out["train"]} | {i["template"] for i in out["dev"]}
    if ids_h & ids_t:
        raise ValueError(f"train/dev and held-out templates overlap: {_n(sorted(ids_h & ids_t)[:3])}")
    if any(i["split"] != "train" or i["family"] != "kalshi_traps" for i in out["replay"]):
        raise ValueError("the replay mix holds a non-train or non-kalshi_traps item (C1's eval split must never be used)")
    return out


class _Replay:
    """The float operations an arm's meter makes, replayed with no cap. `charge(cost, reserve)` records the value of the check the meter makes before it adds `cost`, `(spent + cost) + reserve` in
    that order (`GuardedMeter.require` and `CostMeter._spend` both compute `spent + cost + reserve`), and then adds the cost to `spent` exactly as the meter does: `peak` is the largest check of the
    whole sequence, the number a cap must not be below for the meter never to stop the run."""

    def __init__(self):
        self.spent, self.peak = 0.0, 0.0

    def check(self, cost: float, reserve: float) -> None:
        self.peak = max(self.peak, (self.spent + cost) + reserve)

    def charge(self, cost: float, reserve: float) -> None:
        self.check(cost, reserve)
        self.spent += cost


def worst_case_costs(cfg: dict, data: dict, codec, c1s: dict) -> dict:
    """The money the run can spend, from the REAL length of every prompt it will send, step by step in the order the run will send them (`_rl_prompts`,
    `_batch_order` and `replay_batch` are deterministic), assuming every sample runs to `max_tokens`, every dev evaluation improves (a state save each) and
    nothing stops early: the same upper bound the run charges. Each arm's total includes the final-evaluation money the run holds back (`final_eval_cost`).
    `fits` is whether each arm stays inside its cap, the final evaluation inside `final_heldout_eval_each` and the whole inside the total.
    The bound of each arm is the LARGEST CHECK its meter makes in the whole run, taken by replaying the arm's charges in the run's own order with the meter's own float operations (`_Replay`): every
    step's `(spent + cost) + reserve`, every dev-evaluation item, and each save. So it is never below a check the meter makes (a plain `spent + reserve` after the last step is one of them, and the second
    save's `((spent + ck) + ck) + (reserve - 2 ck)` another: each can be one step of the next number above the other), and a cap at the bound is one the meter never stops at. The run-level cap cannot trip first: `check_config` keeps the arm caps and
    the unmetered reserve inside the total with a margin far above rounding. Data that passes this is not taken to a cap by its own size (the `estimate` below uses a mean over 200 train items, which one long
    item can break); the table of caps around each bound in `size_check_agrees_with_the_meters` is what holds the two together."""
    t, c, caps = cfg["train"], cfg["control"], cfg["caps_usd"]
    run_meter, meters = build_meters(cfg)
    ctx = make_ctx(cfg, data, None, codec, run_meter, meters, None, None, {}, c1s)
    ck, mt, meter = t["checkpoint_usd"], t["max_tokens"], meters["rl"]
    reserve = final_eval_cost(ctx, meter)
    gate_costs = [meter.project(prefill=len(ctx.prompt(it)), sample=mt) for items_ in stage1_gate_items(ctx) for it in items_]
    reserve1 = reserve + stage1_gate_cost(ctx, meter)                                    # Stage 1 also holds back its format check
    items = _batch_order(ctx.train, t["seed"], -1)[: t["sft_examples"]]
    s1, n = _Replay(), 0                                        # (the arm's own two saves are inside the hold-back `reserve`, as the run charges them)
    for i in range(0, len(items), t["sft_batch"]):
        toks = sum(len(ctx.prompt(it)) + len(codec.encode_answer(sft_target(it))) for it in items[i:i + t["sft_batch"]])
        toks += sum(codec.replay_datum(it)[1] for it in replay_batch(ctx, 1000 + n, t["sft_replay_per_step"]))
        s1.charge(meter.project(train=toks), reserve1)
        n += 1
    stage1 = s1.spent
    s1.charge(ck, reserve1 - 2 * ck)                            # the save of the state and the save of the sampler
    s1.charge(ck, reserve1 - 2 * ck)
    for cost in gate_costs:                                     # the format check, the reference evaluation still held back
        s1.charge(cost, reserve - 2 * ck)
    call1_cost = ctx.state["call1_cost"]                                     # every dev evaluation also runs C1's Call-1 slice (the collapse watch)
    dev_cost = _eval_cost(ctx, meter, dev_slice(ctx.dev, t["dev_n"], t["dev_unclear_n"])) + call1_cost
    dev_costs = [meter.project(prefill=len(ctx.prompt(it)), sample=mt) for it in dev_slice(ctx.dev, t["dev_n"], t["dev_unclear_n"])] + [call1_cost]
    rp = _Replay()
    for step in range(t["rl_max_steps"] + 1):
        at_eval = is_eval_step(t, step)
        last = step == t["rl_max_steps"]
        refresh = at_eval or step % t["sampler_refresh_every"] == 0
        proj = None
        if not last:
            plens = [len(ctx.prompt(it)) for it in _rl_prompts(ctx, step, t["prompts_per_step"])]
            rep_tokens = sum(codec.replay_datum(it)[1] for it in replay_batch(ctx, step, t["replay_per_step"]))
            proj = step_projection(meter, plens, t["group_size"], mt, rep_tokens, refresh)
            need = proj["usd"] + ((dev_cost + ck) if at_eval else 0.0)
        else:
            need = ck + dev_cost + ck
        rp.check(need, reserve)                                 # the whole step, required before any call of it
        if refresh:
            rp.charge(ck, reserve)
        if at_eval:
            for cost in dev_costs:
                rp.charge(cost, reserve)
            rp.charge(ck, reserve)                              # (every dev evaluation improves: a state save each, the first one too, which the run never makes at step 0: the RL bound stays one checkpoint above every check the meter makes, so no one-ulp boundary exists for it)
        if not last:
            rp.charge(meter.project(prefill=proj["prefill"], sample=proj["sample"], train=proj["train"]), reserve)
    rl = rp.spent
    cr = _Replay()
    has_control = "control" in cfg["arms"]
    for step in range(c["steps"] if has_control else 0):               # (run 4 dropped the control arm: it is not planned, held back for, or paid)
        toks = sum(len(ctx.prompt(it)) + len(codec.encode_answer(sft_target(it))) for it in _rl_prompts(ctx, step, c["batch"]))
        toks += sum(codec.replay_datum(it)[1] for it in replay_batch(ctx, step, t["replay_per_step"]))
        cr.charge(meter.project(train=toks), reserve)
    control = cr.spent
    if has_control:
        cr.charge(ck, reserve - 2 * ck)
        cr.charge(ck, reserve - 2 * ck)
    final_spend = reserve - 2 * ck - 0.01                      # the evaluations themselves (the reserve also holds the two saves and 0.01)
    out = {"stage1": s1.peak, "rl": rp.peak, "control": cr.peak, "final_eval": final_spend, "reserve": reserve}
    out["total_with_unmetered_reserve"] = stage1 + rl + control + (1 + len(cfg["arms"])) * reserve + sum(gate_costs) + caps["unmetered_reserve"]
    out["fits"] = {"stage1": out["stage1"] <= caps["stage1_sft"], "rl": out["rl"] <= caps["rl_arm"], "control": out["control"] <= caps["control_arm"],
                   "final_eval": final_spend <= caps["final_heldout_eval_each"], "total": out["total_with_unmetered_reserve"] <= caps["total"]}
    return out


def estimate(cfg: dict, data: dict, codec, call1: dict | None = None, mean_prompt_tokens: float | None = None) -> dict:
    """The planned cost of each phase from the real item lengths (the codec's), upper bound (every sample runs to
    max_tokens). Mirrors what the run charges; printed by the dry run and rendered into c2_plan.md."""
    t, c, caps = cfg["train"], cfg["control"], cfg["caps_usd"]
    p = cfg["price_usd_per_mtok"]
    price = lambda prefill=0, sample=0, train=0: (prefill * p["prefill"] + sample * p["sample"] + train * p["train"]) / 1e6
    if mean_prompt_tokens is not None:                              # a measured mean (the plan's inputs): no item is encoded
        mean_prompt = mean_prompt_tokens
    else:
        mean_prompt = sum(len(codec.encode_prompt(i)) for i in data["train"][:200]) / min(200, len(data["train"]))
        if getattr(codec, "renderer_name", "") == "fake":          # pseudo-tokens: never plan below the config's estimate
            mean_prompt = max(mean_prompt, cfg["token_estimates"]["prompt"])
    rep_len = cfg["token_estimates"]["replay"]
    ck = t["checkpoint_usd"]
    mt = t["max_tokens"]
    ans = cfg["token_estimates"]["completion"]
    out = {"mean_prompt_tokens": mean_prompt}
    out["stage1"] = (price(train=t["sft_examples"] * (mean_prompt + ans) + (t["sft_examples"] // t["sft_batch"] + 1) * t["sft_replay_per_step"] * rep_len)
                     + 2 * ck)
    seqs = t["prompts_per_step"] * t["group_size"]
    cached = (t["group_size"] - 1) * t["prompts_per_step"] * mean_prompt * p["cached"] / 1e6       # the other samples' prompts: cache hits
    per_step = (cached + price(prefill=t["prompts_per_step"] * mean_prompt + seqs * (mean_prompt + mt), sample=seqs * mt,
                      train=seqs * (mean_prompt + mt) + t["replay_per_step"] * rep_len) + ck)
    out["rl_per_step"] = per_step
    out["rl_step_parts"] = {"sampling_prefill": price(prefill=t["prompts_per_step"] * mean_prompt), "sampling_cached_prefill": cached, "sample": price(sample=seqs * mt),
                            "reference_scoring": price(prefill=seqs * (mean_prompt + mt)),
                            "training": price(train=seqs * (mean_prompt + mt) + t["replay_per_step"] * rep_len), "checkpoint": ck}
    dev_n = min(t["dev_n"], len(data["dev"]))
    call1_cost = price(prefill=call1["tokens"], sample=call1["n"]) if call1 else price(prefill=400 * rep_len, sample=400)
    dev_eval = price(prefill=dev_n * mean_prompt, sample=dev_n * mt) + call1_cost           # (each dev evaluation also runs C1's Call-1 slice: the collapse watch)
    n_dev = len(dev_eval_steps(t))
    out["n_dev_evals"] = n_dev
    out["rl_dev_evals"] = n_dev * (dev_eval + ck)
    held = price(prefill=len(data["heldout"]) * mean_prompt, sample=len(data["heldout"]) * mt)
    fam_n = sum(1 for i in data["dev"] if i["family"] == FAMILY_PAIR[1])
    fam = price(prefill=fam_n * mean_prompt, sample=fam_n * mt)
    out["final_eval_each"] = held + fam + call1_cost + 0.01
    out["rl_steps_total"] = t["rl_max_steps"] * per_step
    out["rl_dev_and_saves"] = out["rl_dev_evals"] + n_dev * ck       # each dev evaluation: its sampler save (in rl_dev_evals) and, at most, one state save
    out["rl_arm"] = out["rl_steps_total"] + out["rl_dev_and_saves"] + out["final_eval_each"]
    has_control = "control" in cfg["arms"]
    out["control_steps_total"] = c["steps"] * price(train=c["batch"] * (mean_prompt + ans) + t["replay_per_step"] * rep_len) if has_control else 0.0
    out["control_saves"] = 2 * ck if has_control else 0.0
    out["control_arm"] = (out["control_steps_total"] + out["control_saves"] + out["final_eval_each"]) if has_control else 0.0
    gate_n = min(t["stage1_gate_n"], len(data["dev"])) + min(t["dev_n"], len(data["dev"]))      # (the format check answers the first gate_n dev items, or all of a smaller dev set; the composition check the dev slice)
    out["stage1_gate"] = price(prefill=gate_n * mean_prompt, sample=gate_n * mt)
    out["stage1_with_reference_eval"] = out["stage1"] + out["stage1_gate"] + out["final_eval_each"]
    out["total_upper_bound"] = out["stage1_with_reference_eval"] + out["rl_arm"] + out["control_arm"]
    out["total_with_unmetered_reserve"] = out["total_upper_bound"] + caps["unmetered_reserve"]
    out["caps"] = caps
    out["fits"] = {"stage1": out["stage1_with_reference_eval"] <= caps["stage1_sft"], "rl": out["rl_arm"] <= caps["rl_arm"],
                   "control": out["control_arm"] <= caps["control_arm"], "total": out["total_with_unmetered_reserve"] <= caps["total"]}
    return out


class _GuardedParser(argparse.ArgumentParser):
    """argparse whose messages are written as ASCII to the stream argparse names (usage and errors: stderr; `--help`: stdout), ignoring a write that fails and writing nothing when that stream does not exist."""

    def _print_message(self, message, file=None):
        if message and file is not None:
            try:
                file.write(_ascii(message))
            except (OSError, ValueError, AttributeError):
                pass

    def error(self, message):
        self._print_message(self.format_usage(), sys.stderr)              # (argparse's own `error` sends the usage to STDOUT when stderr does not exist)
        self.exit(2, f"{self.prog}: error: {message}\n")

    def exit(self, status=0, message=None):
        if message:
            self._print_message(message, sys.stderr)
        sys.exit(status)


def build_parser() -> argparse.ArgumentParser:
    ap = _GuardedParser(description="C2: RL for the look-ahead auditor (dry run by default)", formatter_class=argparse.RawDescriptionHelpFormatter,
                        epilog="exit codes: 0 done; 1 error; 2 refused (before any booking: nothing changed); 3 cost cap reached; 4 partly done (a spend-ledger write landed or half-landed); "
                               "5 stopped by the Stage-1 quality gate (Stage 1 was paid, its answer format was not learned, nothing more was spent, the reserve and close lines were written; 4 or 1 instead when the close line's backup, pin or write failed)")
    ap.add_argument("--data-dir", required=True, help="the folder c2_tasks.py wrote (train, dev, locked held-out, replay)")
    ap.add_argument("--paid", action="store_true", help="a paid run: through C1's spend guard, real Tinker calls")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--c1-checkpoint", default=None, help="the C1 state path (tinker://...); needed for --paid")
    ap.add_argument("--arms", default=None, help="comma list of rl, control; default: the config's own arms (run 4: rl only, the control arm was dropped); must equal the config's arms")
    ap.add_argument("--config", default=str(CONFIG_PATH))
    ap.add_argument("--out-dir", default=None, help="dry run: where the run folder goes (default a temporary folder)")
    ap.add_argument("--skill", type=float, default=0.55, help="dry run only: the fake model's starting skill")
    ap.add_argument("--spend-ledger", default=None, help="refused: a paid run always uses the default ledger")
    ap.add_argument("--plan-ledger", default=None, help="dry run only: a spend ledger to READ for the owner-cap line of the plan (nothing is written to it)")
    ap.add_argument("--other-bookings-usd", type=float, default=0.0, help="dry run only: other bookings the owner has planned (a C1 rerun), added to the cap the plan says the run would need")
    ap.add_argument("--pilot-winner", type=float, default=None, help="the RL pilots' winning rate (one of pilot.lr_rl_grid): sets run 4's rate, batch and steps; with --pilot-kl")
    ap.add_argument("--pilot-kl", type=float, default=None, help="the winner's 10-step mean KL at its last pilot step: sets run 4's kl_coef; with --pilot-winner")
    ap.add_argument("--mode", default="run4", choices=MODES, help="run4 (default); seed: the pilots' Stage-1 seed alone (pilot.seed_caps); pilot: an RL pilot from a seed's Stage 1 (pilot.small_caps / big_caps). Neither loads the held-out items: the file is only hashed")
    ap.add_argument("--probe-seed-run", default=None, help="--mode seed-probe (--free-tier): the seed run (its id in the runs folder) whose Stage-1 sampler answers pilot.valid_json_probe_n dev prompts for the valid-JSON rule")
    ap.add_argument("--lr-rl", type=float, default=None, help="--mode pilot: the pilot's rate, one of pilot.lr_rl_grid (the batch rule gives its batch)")
    ap.add_argument("--rl-steps", type=int, default=None, help="--mode pilot: its RL steps (default pilot.rl_steps), no stop before the last")
    ap.add_argument("--stage1-state", default=None, help="--mode pilot: the seed's Stage-1 state (tinker://...; the seed's final.json seed.stage1_state); needed with --paid")
    ap.add_argument("--stage1-sampler", default=None, help="--mode pilot: the seed's Stage-1 sampler (tinker://...; final.json seed.stage1_sampler); needed with --paid")
    ap.add_argument("--free-tier", action="store_true", help="a real run on the free id (FREE_TIER_MODEL; needs train.allow_free_tier true): real Tinker calls, nothing booked, the caps held in shadow dollars at the paid rates; exit 6 on a throttle stop")
    ap.add_argument("--rl-seed", type=int, default=None, help="--free-tier run 4 with --defer-heldout: the seed of the RL prompt order (two RL seeds of run 4)")
    ap.add_argument("--defer-heldout", action="store_true", help="--free-tier run 4: the RL arm from --stage1-state / --stage1-sampler with --rl-seed, the pick recorded, no held-out item loaded; --seed-runs reads the held-out set once")
    ap.add_argument("--heldout-seed-run", default=None, help="--free-tier run 4 (Carbon tinker-run4-pilots-1 ruling A): the Stage-1 seed run whose Stage-1 sampler is the run-4 result, no RL; read once on held-out; with --heldout-probe-run")
    ap.add_argument("--heldout-probe-run", default=None, help="with --heldout-seed-run: the seed probe run (--mode seed-probe) of that seed; it must pass the valid-JSON rule")
    ap.add_argument("--arm", default=None, choices=r5.ARMS, help="--mode run5-arm (--free-tier): the bake-off arm A, B or C (Carbon tinker-run5-design-2 items 9-11)")
    ap.add_argument("--arm-runs", default=None, help="--mode run5-pick: the three arm runs as A=id,B=id,C=id (read-only); the pick applies items 13-15 and reads heldout_run5 once for a winner")
    ap.add_argument("--pick-run", default=None, help="--mode run5-planb: the run5-pick run that ended in PLAN_B (item 15)")
    ap.add_argument("--planb-run", default=None, help="--mode run5-pick: the run5-planb run whose single Dev re-test decides the held-out read or STOP")
    ap.add_argument("--seed-runs", default=None, help="--free-tier run 4: two --defer-heldout run ids (A,B); the dev pick takes ONE checkpoint across them, then the single held-out read (reference and final evaluation)")
    return ap


def _prereg(args, cfg: dict, data: dict, est: dict, c1_state: str, run_id: str, prov: dict | None = None) -> dict:
    return {"run_id": run_id, "paid": bool(args.paid), "base_model": cfg["train"]["base_model"],   # base_model: what C1's folder gate reads
            "c1_checkpoint": c1_state, "config_sha256": rw.config_sha256(args.config), "heldout_pin": cfg["heldout_pin"],
            "code": {"git_head": (prov or {}).get("git_head"), "files": (prov or {}).get("files"), "sha256": (prov or {}).get("sha256")},
            "arms": list(cfg["arms"]),
            "mode": getattr(args, "mode", "run4"), "stage1_from": None if getattr(args, "mode", "run4") != "pilot" else {"state": getattr(args, "stage1_state", None), "sampler": getattr(args, "stage1_sampler", None)},
            "probe_of": getattr(args, "probe_rec", None) if getattr(args, "mode", "run4") in PROBE_MODES else None,
            "stage1_only": getattr(args, "stage1_only_rec", None),
            "pilot_pick": None if getattr(args, "pilot_winner", None) is None else {"winner_lr_rl": args.pilot_winner, "winner_kl": args.pilot_kl, **{k: cfg["train"][k] for k in ("lr_rl", "prompts_per_step", "rl_max_steps", "replay_per_step", "kl_coef")}},
            "plan_sha256": hashlib.sha256(PLAN_PATH.read_bytes()).hexdigest() if PLAN_PATH.exists() else None,
            "data_manifest_files": data["manifest"]["files"], "gates": cfg["gates"], "run2": cfg["run2"], "run3": cfg["run3"], "run4": cfg["run4"], "collapse": cfg["collapse"], "caps_usd": cfg["caps_usd"],
            "caps": {"cost_cap_usd": cfg["caps_usd"]["total"], "unmetered_reserve_usd": cfg["caps_usd"]["unmetered_reserve"]},      # C1's shape (close_evidence reads it), beside C2's own caps_usd
            "estimate": est, "reward": cfg["reward"], "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **({"run5": r5.prereg_block(cfg, args)} if getattr(args, "mode", "run4") in RUN5_MODES else {})}


def build_meters(cfg: dict):
    """The run's CostMeter (cap = total minus the unmetered reserve) and one GuardedMeter per phase (stage1, rl, control)."""
    caps, t = cfg["caps_usd"], cfg["train"]
    price = meter_price(cfg)                                                 # (on the free id: the paid rates, so the caps hold shadow dollars)
    run_meter = c1.CostMeter(price, caps["total"] - caps["unmetered_reserve"], sink=None, checkpoint_usd=t["checkpoint_usd"],
                             max_checkpoints=caps["max_checkpoints"])
    meters = {name: GuardedMeter(run_meter, c1.CostMeter(price, cap, checkpoint_usd=t["checkpoint_usd"]))
              for name, cap in (("stage1", caps["stage1_sft"]), ("rl", caps["rl_arm"]), ("control", caps["control_arm"]))}
    return run_meter, meters


def make_ctx(cfg, data, backend, codec, run_meter, meters, writer, run_dir, state, c1s=None) -> "Ctx":
    ctx = Ctx(cfg=cfg, backend=backend, codec=codec, run_meter=run_meter, meters=meters, writer=writer, run_dir=run_dir,
              train=data["train"], dev=data["dev"], heldout=data["heldout"], replay=data["replay"],
              rcfg=rw.reward_config(cfg["reward"]), state=state)
    if free_tier(cfg):
        ctx.throttle = ThrottleWatch(cfg["free_tier"])
    delete = getattr(backend, "delete_checkpoint", None)
    if delete is not None:
        ctx.retention = SamplerRetention(delete, cfg["train"]["keep_top_samplers"], cfg["gates"], cfg["train"]["early_stop_min_delta"])
    _setup_c1_slices(ctx, cfg, backend, cfg["train"]["base_model"], c1s)
    return ctx


def build_c1_slices(cfg: dict) -> dict:
    """C1's four held-out evaluation slices for the forgetting gate, built offline (no client, no tokenizer): C1's data for the config's seed and counts,
    its leakage check, then its slices. A ValueError (`c1.LeakageError` is one) says the split leaks or the counts cannot make the slices."""
    f = cfg["forgetting_eval"]
    data = c1.build_data(f["c1_seed"], f["c1_train_count"], f["c1_eval_count"])
    c1.check_leakage(data)
    return c1.build_eval_slices(data, f["eval_n"], f["c1_seed"])


def build_c1_call1(cfg: dict, codec, slices: dict | None = None) -> dict:
    """C1's held-out Call-1 slice (b) with the token counts C1 itself charges by (`len(Rendered.tokens)` per item, c1_train.py
    `evaluate_slices`): {"slices", "renders", "tokens", "n"}. Evaluation data only; built offline (from `slices`, or from `build_c1_slices`)."""
    slices = build_c1_slices(cfg) if slices is None else slices
    renders = c1.RenderCache(codec._c1 if hasattr(codec, "_c1") else codec)
    items = slices[c1.SLICE_B]
    return {"slices": slices, "renders": renders, "tokens": sum(len(renders.get(it).tokens) for it in items), "n": len(items)}


def _setup_c1_slices(ctx: Ctx, cfg: dict, backend, model: str, c1s: dict | None = None) -> None:
    c1s = c1s or build_c1_call1(cfg, ctx.codec)
    ctx.c1_slices, ctx.c1_renders = c1s["slices"], c1s["renders"]
    ctx.state["call1_cost"] = ctx.run_meter.project(prefill=c1s["tokens"], sample=c1s["n"])   # the slack is final_eval_cost's


def _tinker_paths(*xs) -> bool:
    return all(isinstance(x, str) and x[:9] == "tinker://" for x in xs)


def free_tier_arg_problems(args) -> list[str]:
    """The refusals of --free-tier and of the two-seed flags (Carbon tinker-run4-dr2-1 R1): the free id is a real run (a C1 state, a run id, the committed config); --rl-seed, --defer-heldout and --seed-runs are --free-tier run 4 only."""
    out, free = [], getattr(args, "free_tier", False)
    defer, seeds, rl = getattr(args, "defer_heldout", False), getattr(args, "seed_runs", None), getattr(args, "rl_seed", None)
    hs, hp = getattr(args, "heldout_seed_run", None), getattr(args, "heldout_probe_run", None)
    if (hs is None) != (hp is None):
        out.append("--heldout-seed-run and --heldout-probe-run go together: the Stage-1 seed and the seed probe that names it")
    if not free:
        if defer or seeds is not None or rl is not None:
            out.append("--rl-seed, --defer-heldout and --seed-runs are for --free-tier run 4 (two RL seeds on the free id)")
        if hs is not None or hp is not None:
            out.append("--heldout-seed-run and --heldout-probe-run are a --free-tier run 4 (the Stage-1-only held-out read): --paid and a dry run are refused")
        return out
    if hs is not None or hp is not None:                         # run 4's Stage-1-only held-out read (Carbon tinker-run4-pilots-1 ruling A): nothing else of run 4 rides along
        if bool(args.paid):
            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --paid")
        if seeds is not None:
            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --seed-runs")
        if bool(defer):
            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --defer-heldout")
        if rl is not None:
            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --rl-seed")
        if getattr(args, "pilot_winner", None) is not None:
            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --pilot-winner")
        if getattr(args, "pilot_kl", None) is not None:
            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --pilot-kl")
        if args.stage1_state is not None:
            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --stage1-state")
        if args.stage1_sampler is not None:
            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take --stage1-sampler")
        if args.mode != "run4":
            out.append("the Stage-1-only held-out read (--heldout-seed-run) does not take a --mode other than run4")
    if args.paid:
        out.append("--free-tier and --paid are two different runs: give one (a paid relaunch is the lead's decision)")
    if args.spend_ledger:
        out.append("a free-tier run books nothing: --spend-ledger is refused")
    if args.out_dir:
        out.append("--out-dir is for a dry run: a free-tier run's folder is in the runs folder")
    if not _tinker_paths(args.c1_checkpoint):
        out.append("--free-tier needs --c1-checkpoint tinker://... (the C1 state path)")
    if not args.run_id:
        out.append("--free-tier needs an explicit --run-id")
    if args.mode == "pilot" and not _tinker_paths(args.stage1_state, args.stage1_sampler):
        out.append("--mode pilot --free-tier needs --stage1-state and --stage1-sampler tinker://... (the seed's final.json)")
    if (defer or seeds is not None) and args.mode != "run4":
        out.append("--defer-heldout and --seed-runs are for run 4")
    if defer and seeds is not None:
        out.append("--defer-heldout runs one RL seed; --seed-runs reads two finished ones: give one")
    if defer and (rl is None or not _tinker_paths(args.stage1_state, args.stage1_sampler)):
        out.append("--defer-heldout needs --rl-seed and --stage1-state / --stage1-sampler tinker://... (the Stage 1 both seeds start from)")
    if rl is not None and not defer:
        out.append("--rl-seed is for --defer-heldout")
    if rl is not None and not 0 <= rl < 2 ** 63:
        out.append("--rl-seed is a whole number from 0 to 2**63 - 1")
    if seeds is not None and (args.stage1_state is not None or args.stage1_sampler is not None):
        out.append("--seed-runs takes the Stage 1 the two seed runs recorded: --stage1-state and --stage1-sampler are refused")
    return out


def heldout_read_path(root: Path, sha256: str) -> Path:
    """The one-shot record of a free run's held-out read (the verifier's finding 4): beside the runs folder, outside every run folder, one per held-out pin."""
    return Path(root).parent / f"c2_heldout_read_{sha256[:16]}.json"


def write_heldout_read(path: Path, rec: dict) -> None:
    """Writes the held-out-read record at once and only once: a temporary file in the same folder, synced, then hard-linked to `path` (FileExistsError when a record is already there; nothing half-written is ever at `path`)."""
    fd, tmp = tempfile.mkstemp(prefix=".c2_heldout_read.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, path)
    finally:
        os.unlink(tmp)


def seed_run_problem(f) -> str | None:
    """Why a final.json is not a finished seed of the two-seed run 4 (exit 0, --free-tier, --defer-heldout, a recorded pick), or None."""
    if not isinstance(f, dict):
        return "its final.json is no object"
    if f.get("exit_code") != 0 or f.get("mode") != "run4" or f.get("defer_heldout") is not True or f.get("free_tier") is not True:
        return "it is not a --free-tier --defer-heldout run 4 that ended with exit 0"
    d = f.get("deferred")
    if not (isinstance(d, dict) and isinstance(d.get("sampler"), str) and d["sampler"] and isinstance(d.get("stage1"), dict)
            and isinstance(d["stage1"].get("sampler"), str) and isinstance(d.get("rl_seed"), int) and not isinstance(d.get("rl_seed"), bool)):
        return "its final.json records no pick (deferred.sampler, .stage1, .rl_seed)"
    return None


def read_seed_runs(root: Path, spec: str) -> tuple[list | None, str | None]:
    """The two seed runs --seed-runs names (READ-ONLY: their final.json): ([record, record], None), or (None, the one refusal)."""
    ids = spec.split(",")
    if len(ids) != 2 or len({i.casefold() for i in ids}) != 2:
        return None, "--seed-runs names exactly two different run ids (A,B)"
    recs, same = [], []
    for rid in ids:
        try:
            d = c1.c0().checked_subdir(root, rid)
            f = json.loads((d / "final.json").read_text(encoding="utf-8"))
            pre = json.loads((d / "prereg.json").read_text(encoding="utf-8"))
        except (ValueError, RuntimeError, OSError) as exc:
            return None, f"--seed-runs: run {_n(rid)} cannot be read ({_exc_text(exc, 120)})"
        why = seed_run_problem(f)
        if why:
            return None, f"--seed-runs: run {_n(rid)}: {why}"
        code = pre.get("code") if isinstance(pre, dict) and isinstance(pre.get("code"), dict) else {}
        shape = {k: v for k, v in f["shape"].items() if k != "rl_seed"} if isinstance(f.get("shape"), dict) else None
        same.append({"shape": shape, "config_sha256": pre.get("config_sha256") if isinstance(pre, dict) else None, "code": (code.get("git_head"), code.get("sha256"))})
        recs.append({"run_id": rid, **f["deferred"]})
    if recs[0]["stage1"] != recs[1]["stage1"]:
        return None, "--seed-runs: the two runs did not start from the same Stage 1"
    if recs[0]["rl_seed"] == recs[1]["rl_seed"]:
        return None, "--seed-runs: the two runs have the same RL seed"
    for key, what in (("shape", "run shape (final.json shape, the RL seed aside)"), ("config_sha256", "config hash (prereg.json config_sha256)"), ("code", "code version (prereg.json code.git_head and code.sha256)")):
        if same[0][key] is None or same[0][key] in ((None, None),) or same[0][key] != same[1][key]:
            return None, f"--seed-runs: the two runs do not share one {what}: they are not two seeds of one run"
    return recs, None


def seed_runs_problem(root: Path, spec: str) -> str | None:
    """Why --seed-runs cannot be used (read_seed_runs' refusal), or None."""
    return read_seed_runs(root, spec)[1]


def pick_across_seeds(recs: list[dict], g: dict, min_delta: float) -> int:
    """The index of the seed run whose pick wins DevSelector's own order (feasibility, the dev score by more than `min_delta`, the lowest family, the Brier score; a run with no pick key loses; a full tie goes to the first)."""
    sel = DevSelector(1, min_delta, 0, g)

    def key(r):
        k = r.get("pick")
        return None if not isinstance(k, dict) else {**k, "brier": math.inf if k.get("brier") is None else k["brier"]}
    win = 0
    for i in range(1, len(recs)):
        a, b = key(recs[i]), key(recs[win])
        if a is not None and (b is None or sel.beats(a, b)):
            win = i
    return win


def main(argv: list[str] | None = None, *, backend=None, environ=None, cwd: Path | None = None,
         runs_dir: Path | None = None) -> int:
    args = build_parser().parse_args(argv)
    environ = os.environ if environ is None else environ
    cwd_unusable = False
    try:
        problems = [_n(p) for p in c1.c0().preflight(environ, Path.cwd() if cwd is None else cwd)]       # C0's texts carry the working folder's name, raw: escaped as they come in
    except OSError as exc:                 # the working folder was removed, or a parent of it cannot be searched (C0's inside_git_repo): the reason is the system's own, not a guess
        cwd_unusable = True
        problems = [f"the working folder cannot be checked for a git repository ({_exc_text(exc)}): run from a folder that exists and that, with all its parents, can be searched"]
    try:
        cfg = load_config(args.config)
        if args.pilot_winner is not None or args.pilot_kl is not None:
            cfg = apply_pilot_pick(cfg, args.pilot_winner, args.pilot_kl)
    except (ValueError, KeyError, OSError) as exc:
        _say(f"refused: {_exc_text(exc)}")
        return EXIT_REFUSED
    arms = tuple(a for a in (",".join(cfg["arms"]) if args.arms is None else args.arms).split(",") if a)
    if not arms or set(arms) - {"rl", "control"} or len(set(arms)) != len(arms):
        problems.append("--arms is a comma list of rl, control, each at most once")
    elif set(arms) != set(cfg["arms"]):
        problems.append(f"--arms {','.join(arms)} differs from the config's arms {','.join(cfg['arms'])}: the caps, the plan and the hold-backs are built for the config's arms (change the committed config instead)")
    prov = None
    if args.paid and args.spend_ledger:
        problems.append("a paid run always uses the default spend ledger: --spend-ledger is refused")
    if args.paid and not (args.c1_checkpoint and args.c1_checkpoint.startswith("tinker://")):
        problems.append("--paid needs --c1-checkpoint tinker://... (the C1 state path)")
    if args.paid and not args.run_id:
        problems.append("--paid needs an explicit --run-id")
    if args.paid:
        problems += paid_config_problems(args.config, cfg)
        prov = code_provenance()
        problems += prov["problems"]
    problems += free_tier_arg_problems(args)
    if getattr(args, "free_tier", False):                        # the free id: the committed config, byte for byte, and the code provenance, as a paid run
        problems.extend(paid_config_problems(args.config, cfg))
        prov = code_provenance()
        problems.extend(prov["problems"])
    try:                                                         # a seed or a pilot: its own shape and booking, from the committed config's own numbers (after the committed file itself was checked)
        cfg = apply_mode(cfg, args.mode, args.lr_rl, args.rl_steps, pick=args.pilot_winner is not None or args.pilot_kl is not None)
    except (ValueError, KeyError) as exc:
        problems.append(_exc_text(exc, 240))
    else:
        if args.mode != "run4":                                  # (a seed or a pilot runs the RL arm alone, whatever arms the committed config names)
            if args.arms is not None and set(arms) != set(cfg["arms"]):
                problems.append("--arms: a seed or a pilot runs the rl arm alone")
            arms = tuple(cfg["arms"])
    problems += mode_arg_problems(args)
    if not c1.is_paid(cfg["train"]["base_model"]):
        problems.append("the base model is not a paid model id the guard knows")
    if getattr(args, "free_tier", False):                        # (after the paid id's own check: the committed config names the paid id)
        try:
            cfg = use_free_tier(cfg)
            if args.rl_seed is not None:
                cfg["train"]["rl_seed"] = args.rl_seed
            check_config(cfg)
        except (ValueError, KeyError) as exc:
            problems.append(_exc_text(exc, 240))
    free_read = getattr(args, "free_tier", False) and args.mode == "run4" and not getattr(args, "defer_heldout", False)       # a free run that reads the held-out set (--seed-runs, or a one-seed run 4): once, behind its one-shot record (`_run`)
    try:
        if args.mode in RUN5_MODES:                              # run 5: its own data folder contract; heldout_run5 hashed against run5.heldout, never parsed here
            data = r5.load_data5(sys.modules[__name__], Path(args.data_dir), cfg)
        elif getattr(args, "defer_heldout", False) or free_read:   # one RL seed of the two-seed run 4: the held-out file is hashed, never loaded (the --seed-runs step reads it once); a free reader loads the items only after its record is written
            data = load_data(Path(args.data_dir), cfg["heldout_pin"]["sha256"], heldout_items=False)
        else:
            data = load_data(Path(args.data_dir), cfg["heldout_pin"]["sha256"], heldout_items=args.mode == "run4")
    except (ValueError, OSError, KeyError) as exc:
        _say(f"refused: {_exc_text(exc)}")
        return EXIT_REFUSED
    root = ledger = run_dir = None
    prov = prov if args.paid else code_provenance()
    if args.paid:
        root = Path(runs_dir) if runs_dir is not None else c1.RUNS_DIR
        ledger = c1.default_ledger(root)
        ledger_ok = False                                        # the run-id checks below touch the runs folder and read the ledger: only a ledger that passed its own checks
        try:                                                     # C1's start checks, the same functions in the same order
            c1.check_ledger_path(ledger)                         # (no `ensure_pin` here: C1 repair 26 pins only after every refusal; `reserve_spend` pins a healthy unpinned ledger itself)
            why = c1.ledger_missing_reason(root, ledger)
            if why:                                              # an unhealthy ledger: ONE refusal line, and the ledger is not read again
                problems.append(why)
            else:
                prior = c1.prior_paid_spend(ledger)
                ledger_ok = True
                if prior + cfg["caps_usd"]["total"] > c1.OWNER_C1_CAP_USD:
                    problems.append(f"prior spend ${prior:.4f} + this cap ${cfg['caps_usd']['total']:.2f} is over the owner's "
                                    f"${c1.OWNER_C1_CAP_USD:g} for C1 and C2 together. " + c1._OWNER_DECIDES)
                else:                                            # (one refusal line: an open booking that fills the owner's room is already refused above)
                    why = open_booking_problem(ledger)
                    if why:
                        problems.append(why)
        except (OSError, ValueError, TypeError, OverflowError, c1.LedgerRefused) as exc:
            problems.append(f"the spend ledger cannot be used: {_exc_text(exc)}")
        if args.run_id and ledger_ok:                            # (a ledger problem is already one refusal line: the folder is not touched and the ledger not read again)
            try:                                                 # a name check only: nothing is created before the reservation
                run_dir = c1.c0().checked_subdir(root, args.run_id)
                if args.run_id.casefold() in {name.casefold() for name in c1.KNOWN_RUNS_FILES}:        # (a case-insensitive disk: SPEND_LEDGER.JSONL.BAK.TMP is the same file) the ledger's own files (spend_ledger.jsonl.bak.tmp ...) are no run id: the CLOSE line could never be written
                    problems.append(f"run id {args.run_id} is a file name of the runs folder")
                if run_dir.exists():
                    problems.append(f"run folder {args.run_id} already exists")      # args.run_id passed c0().checked_subdir (the run-id pattern) just above
                if args.run_id.casefold() in {i.casefold() for i in c1.ledger_run_ids(ledger)}:         # an id is never reused, in any case (C1's recovery commands compare ids case-insensitively; its reservation compares exactly): refused here, before any client call, not at the reservation (which would lock and pin first)
                    problems.append(f"run id {args.run_id} is already in the spend ledger: an id is never reused")      # (args.run_id: validated by checked_subdir just above)
            except (ValueError, RuntimeError, OSError) as exc:         # OSError: e.g. an unsearchable runs folder (C1 exits 2 there too)
                problems.append(_exc_text(exc))
    if getattr(args, "free_tier", False) and args.run_id:          # a free run's folder: in the runs folder, a new name (nothing is booked: the ledger is not read)
        root = c1.RUNS_DIR if runs_dir is None else Path(runs_dir)
        try:
            run_dir = c1.c0().checked_subdir(root, args.run_id)
            if args.run_id.casefold() in {f.casefold() for f in c1.KNOWN_RUNS_FILES}:
                problems.append(f"run id {args.run_id} is a file name of the runs folder")       # (args.run_id: validated by checked_subdir just above)
            if run_dir.exists():
                problems.append(f"run folder {args.run_id} already exists")      # (the free run's folder name: validated by checked_subdir just above)
        except (ValueError, RuntimeError, OSError) as exc:
            problems.append(_exc_text(exc))
        if args.mode in PROBE_MODES and getattr(args, "probe_seed_run", None) is not None:     # the probed seed: a finished free seed run of this model (its records, read-only)
            why = seed_probe_refusal(root, args.probe_seed_run, cfg["train"]["base_model"])
            if why:
                problems.append(why)
            args.probe_rec = None if why else seed_probe_problem(root, args.probe_seed_run, cfg["train"]["base_model"])[0]
            try:
                mode_items(cfg, data, args.mode)
            except ValueError as exc:
                problems.append("the seed probe cannot run: " + _exc_text(exc))
        if getattr(args, "heldout_seed_run", None) is not None and getattr(args, "heldout_probe_run", None) is not None:     # run 4's Stage-1-only read: the seed and its probe (their records, read-only)
            why = stage1_only_refusal(root, args.heldout_seed_run, args.heldout_probe_run, cfg)
            if why:
                problems.append(why)
            args.stage1_only_rec = None if why else stage1_only_problem(root, args.heldout_seed_run, args.heldout_probe_run, cfg)[0]
        if args.mode in RUN5_MODES:                              # the arm, the PLAN_B pick plan B reads, or the arm runs the pick reads (read-only), and the one-shot records
            why = r5.start_refusal(sys.modules[__name__], root, args, cfg)
            if why:
                problems.append(why)
            args.run5_rec = None if why else r5.start_check(sys.modules[__name__], root, args, cfg)[1]
        if args.seed_runs is not None:
            why = seed_runs_problem(root, args.seed_runs)
            if why:
                problems.append(why)
            args.seed_run_recs = None if why else read_seed_runs(root, args.seed_runs)[0]
        if free_read and os.path.lexists(heldout_read_path(root, cfg["heldout_pin"]["sha256"])):
            problems.append(f"the held-out set was already read once by a free run (its record {_n(heldout_read_path(root, cfg['heldout_pin']['sha256']).name)} is beside the runs folder): a second read is refused while that record exists")
    if not args.paid and args.out_dir:
        runs_root = Path(runs_dir) if runs_dir is not None else c1.RUNS_DIR
        # (scan_links=False, the two-reading answer: C1's default also lists the runs folder to follow the links in it, and a dry run never opens that folder)
        try:
            if c1._sits_inside(Path(args.out_dir) / "prereg.json", runs_root, scan_links=False):
                problems.append("a dry run's --out-dir may not be the runs folder or sit inside it (its prereg.json and final.json would look like a paid run's to C1's gate and block every paid run): use a folder outside runs/")
        except OSError as exc:                 # e.g. a relative --out-dir and a working folder that was removed or cannot be searched: where it points cannot be told, so nothing is written
            if not cwd_unusable:               # (when the working folder is already the refusal above, that one line says it: a second line would say the same)
                problems.append(f"a dry run's --out-dir cannot be checked against the runs folder ({_exc_text(exc)}): run from a folder that exists and can be searched")
    if problems:
        for p in problems:
            _say(f"refused: {p}")
        return EXIT_REFUSED
    if args.paid:
        backend = backend or TinkerC2Backend(cfg["train"]["base_model"])
        return _run_guarded(args, cfg, data, backend, args.run_id, run_dir, args.c1_checkpoint, arms, ledger, prov)
    if getattr(args, "free_tier", False):                        # the free id: real calls, no ledger (nothing is booked), the run folder in the runs folder
        backend = backend or TinkerC2Backend(cfg["train"]["base_model"])         # (a free reader's one-shot record is written in `_run`, after every refusal of the start checks)
        return _run_guarded(args, cfg, data, backend, args.run_id, run_dir, args.c1_checkpoint, arms, None, prov)
    # a dry run: a fake client, a temporary folder, no ledger, no runs folder, and the network blocked
    backend = backend or FakeBackend(skill=args.skill)
    own = not args.out_dir
    if args.out_dir:
        out = Path(args.out_dir)
    else:
        try:
            out = Path(tempfile.mkdtemp(prefix="c2-dry-"))
        except OSError as exc:                                    # a full disk, a read-only or a missing temporary folder: nothing was opened
            _say("the dry run's temporary folder cannot be made: " + _exc_text(exc, 160))
            return EXIT_ERROR
    try:
        with c1.network_blocked():
            return _run_guarded(args, cfg, data, backend, args.run_id or "c2-dry", out, "fake://c1-state", arms, None, prov)
    finally:
        if own:                                                   # a dry run leaves nothing behind unless --out-dir asked for it
            shutil.rmtree(out, ignore_errors=True)


def owner_cap_report(prior: float | None, total: float, extra: float = 0.0) -> dict:
    """What the owner's cap says about this run: the cap (`c1.OWNER_C1_CAP_USD`), the prior spend the ledger counts (None when it was not read), the cap this run books, whether the paid start would refuse it, and the owner cap it would need
    (prior spend + the run's cap + `extra`, other bookings the owner has planned): the owner sets it, nothing here changes it."""
    cap = c1.OWNER_C1_CAP_USD
    need = None if prior is None else round(prior + total + extra, 4)
    return {"owner_cap_usd": cap, "prior_spend_usd": None if prior is None else round(prior, 4), "run_cap_booked_usd": total, "other_bookings_usd": extra,
            "would_refuse": None if prior is None else bool(prior + total > cap), "owner_cap_needed_usd": need}


def owner_cap_text(rep: dict) -> str:
    if rep["prior_spend_usd"] is None:
        return f"owner cap: the ledger was not read; the owner's cap for C1 and C2 together is ${rep['owner_cap_usd']:g} and this run books ${rep['run_cap_booked_usd']:.2f}"
    verb = "would be refused" if rep["would_refuse"] else "fits"
    return (f"owner cap: prior spend ${rep['prior_spend_usd']:.4f} + this cap ${rep['run_cap_booked_usd']:.2f} {verb} under the owner's ${rep['owner_cap_usd']:g} for C1 and C2 together; "
            f"the run needs an owner cap of ${rep['owner_cap_needed_usd']:.4f} (the owner sets it: the code's cap stays ${rep['owner_cap_usd']:g})")


def checkpoint_problem(status: dict, min_hours_left: float, now: datetime | None = None) -> str | None:
    """Why the C1 checkpoint cannot be used (not found, expired, or too close to its expiry for the run), else None."""
    if not status.get("found"):
        more = " (the listing had more pages)" if status.get("more_pages") else ""
        return f"the C1 checkpoint was not found on the service{more}: it may have expired (48 h TTL)"
    exp = status.get("expires_at")
    if exp is None:                                         # an unknown expiry is not "never": refused
        return "the C1 checkpoint reports no expiry time (unknown, not 'never'): refused until the service says when it expires"
    if not isinstance(exp, datetime):                       # whatever the service sent, it is data: shown escaped, never as lines of its own
        return f"the C1 checkpoint's expiry is not a timestamp ({_n(exp)}): refused"
    now = now or datetime.now(timezone.utc)
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    left = (exp - now).total_seconds() / 3600.0
    if left < min_hours_left:
        return (f"the C1 checkpoint expires in {left:.1f} h, under the {min_hours_left:g} h this run needs "
                f"(expires_at {_n(exp.isoformat(timespec='minutes'))})")
    return None


def _run(args, cfg, data, backend, run_id, run_dir: Path, c1_state: str, arms, ledger, prov=None) -> int:
    """Paid: preflight, the reservation, and only then the run folder. Dry: no ledger at all. A refusal before the reservation creates nothing; one inside it can leave C1's lock and pin files, and on a fresh runs folder an empty ledger."""
    caps, t = cfg["caps_usd"], cfg["train"]
    model = t["base_model"]
    run_meter, meters = build_meters(cfg)
    writer = None
    state: dict[str, Any] = {"run_id": run_id, "paid": bool(args.paid), "status": "started", "arms": list(arms), "mode": getattr(args, "mode", "run4"),
                             "shape": {k: t[k] for k in RUN_SHAPE_KEYS}}           # (the RL shape the run used, replay included: final.json carries it whatever the ending)
    if state["mode"] == "pilot":
        state["stage1_from"] = {"state": getattr(args, "stage1_state", None) or "fake://stage1-state", "sampler": getattr(args, "stage1_sampler", None) or "fake://stage1-sampler"}
    free = getattr(args, "free_tier", False)
    if free:                                                        # the free id (Carbon tinker-run4-dr2-1 R1): nothing booked, the caps in shadow dollars
        state.update({"paid": False, "free_tier": True, "base_model": model, "shadow_price_model": SHADOW_PRICE_MODEL})
        if getattr(args, "defer_heldout", False):
            state["defer_heldout"] = True
            state["stage1_from"] = {"state": args.stage1_state, "sampler": args.stage1_sampler}
        if getattr(args, "seed_runs", None) is not None:
            state["seed_runs"] = getattr(args, "seed_run_recs", None)
        if state["mode"] in PROBE_MODES:
            state["probe_of"] = getattr(args, "probe_rec", None)
        if getattr(args, "heldout_seed_run", None) is not None:
            state["stage1_only"] = getattr(args, "stage1_only_rec", None)
        if state["mode"] in RUN5_MODES:
            state["run5"] = r5.state_block(args)
    args.c2_state = state                                           # (`_run_guarded` reads `ledger_partial` from it)
    code, token, reserved, started = EXIT_ERROR, None, False, datetime.now(timezone.utc).isoformat(timespec="seconds")
    result: dict = {}
    interrupted = False
    backoff_held = None
    heldout_rec, opened = None, False                               # a free reader's one-shot held-out-read record, once this run wrote it; whether the session was opened
    try:
        if args.paid:                                               # the cheap checks first: nothing below touches a tokenizer or the cache
            prov = code_provenance()
            if prov["problems"]:
                state["status"] = "refused: " + "; ".join(prov["problems"])
                _say(state["status"])
                code = EXIT_REFUSED
                raise _Stop()
        try:                                                        # C1's forgetting-evaluation data, offline, before any client call (the checkpoint's REST call, the tokenizer): a split that leaks, or counts C1's builder cannot use, is a refusal
            slices = build_c1_slices(cfg)
        except ValueError as exc:                                   # (`c1.LeakageError` is a ValueError)
            state["status"] = f"refused: C1's forgetting-evaluation data cannot be built: {_exc_text(exc, 300)}"
            _say(state["status"])
            code = EXIT_REFUSED
            raise _Stop()
        if getattr(backend, "model", None) is None:                 # a test's fake client made without a model serves the run's (TinkerC2Backend is made with it)
            backend.model = model
        if args.paid or free:                                       # the model binding: every path the run loads holds the run's own model (the runs folder's records, read-only), before any client call
            why = model_binding_problem(backend, run_dir.parent, state, c1_state, model)
            if why:
                state["status"] = _safe_line(f"refused: {why}")
                _say(state["status"])
                code = EXIT_REFUSED
                raise _Stop()
        if args.paid:
            prov = code_provenance()                                # again, now that C1's modules (decisions, pit_audit, kalshi_traps ...) are loaded by `build_c1_slices`: BEFORE the checkpoint listing, the tokenizer and the plan line
            if prov["problems"]:
                state["status"] = "refused: " + "; ".join(prov["problems"])
                _say(state["status"])
                code = EXIT_REFUSED
                raise _Stop()
            why = checkpoint_problem(backend.checkpoint_status(c1_state), cfg["preflight"]["c1_checkpoint_min_hours_left"])
            if why:                                                 # before the reservation: nothing booked, nothing created
                state["status"] = _safe_line(f"refused: {why}")
                _say(state["status"])
                code = EXIT_REFUSED
                raise _Stop()
        if free:                                                    # the free id: the paid start checks that need no ledger (provenance, the C1 checkpoint's life; a --seed-runs pick never loads the C1 state, so its life is not asked)
            prov = code_provenance()
            why = "; ".join(prov["problems"]) or (None if state.get("stage1_only") or getattr(args, "seed_runs", None) is not None or state["mode"] in PROBE_MODES else checkpoint_problem(backend.checkpoint_status(c1_state), cfg["preflight"]["c1_checkpoint_min_hours_left"]) if state["mode"] not in ("run5-pick", "run5-planb") else None)
            if why:
                state["status"] = _safe_line(f"refused: {why}")
                _say(state["status"])
                code = EXIT_REFUSED
                raise _Stop()
        if args.paid or free:                                       # the organisation's checkpoint count, read-only (Carbon tinker-run4-dr2-1 R1/R7, the lead's change): refused above preflight.max_org_checkpoints
            why = org_checkpoint_problem(backend.org_checkpoint_count(), cfg["preflight"]["max_org_checkpoints"], cfg["preflight"]["org_checkpoint_limit"])
            if why:
                state["status"] = _safe_line(f"refused: {why}")
                _say(state["status"])
                code = EXIT_REFUSED
                raise _Stop()
        if free and state["mode"] == "run4" and not state.get("defer_heldout"):         # a free reader of the held-out set: its one-shot record, written at once just before the items are loaded; the size checks below need the items,
            path = heldout_read_path(run_dir.parent, cfg["heldout_pin"]["sha256"])      # so a refusal of theirs (or any ending before the session opens) removes the record again: no held-out item has reached the model then
            try:
                write_heldout_read(path, {"run_id": run_id, "heldout_sha256": cfg["heldout_pin"]["sha256"], "seed_runs": getattr(args, "seed_runs", None), "stage1_only_seed": getattr(args, "heldout_seed_run", None), "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            except OSError as exc:                                  # (FileExistsError: another reader wrote it first)
                state["status"] = _safe_line(f"refused: the held-out-read record cannot be written ({_exc_text(exc, 160)}): the held-out set is not read")
                _say(state["status"])
                code = EXIT_REFUSED
                raise _Stop()
            heldout_rec = path
            try:
                data = load_data(Path(args.data_dir), cfg["heldout_pin"]["sha256"], heldout_items=True)
            except (ValueError, OSError, KeyError) as exc:
                state["status"] = _safe_line(f"refused: {_exc_text(exc)}")
                _say(state["status"])
                code = EXIT_REFUSED
                raise _Stop()
        if free and state["mode"] in RUN5_MODES:                   # run 5's single held-out read (item 16, r5.read_heldout5): a pick with a winner writes heldout_run5's one-shot record, then loads its items
            why = r5.read_heldout5(sys.modules[__name__], args, cfg, data, state, run_dir, run_id)
            heldout_rec = r5.heldout5_record(state)                 # (written: removed again if the run ends before its session opens, as the run-4 reader's)
            if why:
                state["status"] = why                               # (a `_safe_line` line, built by r5.read_heldout5 with `_exc_text`)
                _say(state["status"])
                code = EXIT_REFUSED
                raise _Stop()
        codec = backend.codec(model)                                # the tokenizer (bundled with the cookbook: offline)
        c1s = build_c1_call1(cfg, codec, slices)                    # real prompt lengths of C1's Call-1 slice (offline)
        if state["mode"] in RUN5_MODES:                              # run 5: its own estimate (item by item, the worst case); its codec checks sit at the answer-budget check below
            est = r5.estimate5(sys.modules[__name__], cfg, data, codec, c1s, state)
            state["run5"]["est"] = {k: v for k, v in est.items() if isinstance(v, float)}
        else:
            est = estimate(cfg, data, codec, c1s)
        if state["mode"] != "run4" and state["mode"] not in RUN5_MODES:     # a seed or a pilot: what its own caps must hold (`mode_fits`)
            if state["mode"] in PROBE_MODES:
                est["probe"] = probe_cost(cfg, data, codec, state["mode"])
            est["seed_extra"] = seed_extra_cost(cfg, est, c1s)
            est["fits"] = mode_fits(cfg, est, state["mode"])
        prior = None
        if not args.paid and getattr(args, "plan_ledger", None):        # (a dry run reads a ledger only when it is named, and only to read)
            try:
                prior = c1.prior_paid_spend(Path(args.plan_ledger))
            except (OSError, ValueError, TypeError, OverflowError, c1.LedgerRefused):
                prior = None
        elif args.paid:
            try:
                prior = c1.prior_paid_spend(ledger)
            except (OSError, ValueError, TypeError, OverflowError, c1.LedgerRefused):
                prior = None
        owner_cap = owner_cap_report(prior, caps["total"], float(getattr(args, "other_bookings_usd", 0.0) or 0.0))
        _out(json.dumps({"plan": {"paid": bool(args.paid), "arms": list(arms), "model": model, "mean_prompt_tokens":
                                  round(est["mean_prompt_tokens"], 1),
                                  "estimate_usd": {k: round(v, 4) for k, v in est.items() if isinstance(v, float) and k != "mean_prompt_tokens"},
                                  "caps_usd": caps, "fits": est["fits"], "run_cap_booked_usd": caps["total"], "owner_cap": owner_cap}}, sort_keys=True))
        _out(owner_cap_text(owner_cap))
        if not all(est["fits"].values()):
            state["status"] = f"refused: the estimate does not fit the caps: {est['fits']}"
            _say(state["status"])
            code = EXIT_REFUSED
            raise _Stop()
        worst = {"fits": est["fits"]} if state["mode"] in PROBE_MODES else worst_case_costs(cfg, data, codec, c1s) if state["mode"] not in RUN5_MODES else {"fits": est["fits"]}      # the data's own size, item by item (the probe's estimate is already item by item): refused before anything is booked
        if state["mode"] not in ("run4", *PROBE_MODES, *RUN5_MODES):
            worst["fits"] = mode_fits(cfg, worst, state["mode"], worst=True)
        if not all(worst["fits"].values()):
            state["status"] = f"refused: the data's own size would pass a cap: {worst['fits']}"
            _say(state["status"])
            code = EXIT_REFUSED
            raise _Stop()
        why = answer_budget_problem(cfg, data, codec) if state["mode"] not in RUN5_MODES else r5.preflight_problem(sys.modules[__name__], backend, codec, cfg, state, data, c1s)      # (run 5: Arm A's logit plan, C1-dev apart from slice b, its own targets) the longest answer the run teaches, in the run's own tokens: refused before anything is booked
        if why:
            state["status"] = _safe_line(f"refused: {why}")
            _say(state["status"])
            code = EXIT_REFUSED
            raise _Stop()
        if args.paid:
            prov = code_provenance()                                # once more, for code the tokenizer, the estimate or the size check loaded since
            if prov["problems"]:
                state["status"] = "refused: " + "; ".join(prov["problems"])
                _say(state["status"])
                code = EXIT_REFUSED
                raise _Stop()
            why = open_booking_problem(ledger)                       # once more, just before the reservation: another run may have booked since the start checks (a ledger that cannot be read here is the run's error: nothing is booked)
            if why:
                state["status"] = _safe_line(f"refused: {why}")
                _say(state["status"])
                code = EXIT_REFUSED
                raise _Stop()
            try:                                                    # the reservation: before the session opens, before any training call and before the run folder (the checkpoint's expiry listing came first)
                token = c1.reserve_spend(ledger, run_id, model, caps["total"])
                reserved = True
            except (c1.LedgerRefused, OSError, ValueError, TypeError, OverflowError) as exc:
                partial = isinstance(exc, c1.LedgerPartial)             # C1 raises it once the ledger is DIFFERENT: the reservation was appended and only its backup or pin failed, or a half line landed and the rollback failed: not a refusal, exit 4 either way
                if partial:
                    state["ledger_partial"] = True                      # set before any message that can fail: the run's ending is exit 4 whatever the message does
                code = EXIT_PARTIAL if partial else EXIT_REFUSED
                state["status"] = _exc_text(exc) if partial else f"refused: spend ledger: {_exc_text(exc, 160)}"
                _say(state["status"])
                raise _Stop()
            run_dir.parent.mkdir(parents=True, exist_ok=True)       # the run folder exists only once the money is booked
            run_dir.mkdir(exist_ok=False)
        elif free:                                                  # a free run's folder is new, as a paid run's is (main checked the name; another run may have made it since)
            run_dir.parent.mkdir(parents=True, exist_ok=True)
            run_dir.mkdir(exist_ok=False)
        else:
            run_dir.mkdir(parents=True, exist_ok=True)
        writer = c1.MetricsWriter(run_dir / "metrics.jsonl")
        if free:                                                    # every money field of the folder at 0.0, the shadow dollars beside it (C1's folder gate reads usd and spent_usd)
            writer = ShadowWriter(writer)
        run_meter.sink = writer.write
        # (the arm meters have no sink: every charge goes through GuardedMeter to the run meter too, so each cost is ONE line, which C1's close_evidence sums)
        prereg = _prereg(args, cfg, data, est, c1_state, run_id, prov)
        if state["mode"] in RUN5_MODES:
            r5.atomic_write_text(run_dir / "prereg.json", json.dumps(prereg, indent=1, sort_keys=True, default=str) + "\n")
        else:
            (run_dir / "prereg.json").write_text(json.dumps(prereg, indent=1, sort_keys=True, default=str) + "\n", encoding="utf-8")
        state["prereg_sha256"] = c1.sha256_file(run_dir / "prereg.json")
        if free:                                                    # the run's own record of its model, which C1's folder gate reads (`_c0_status`): a train.log naming only the free id vouches for the files written after the open
            (run_dir / "train.log").write_text("run " + run_id + " mode=c2-free model=" + model + "\n", encoding="utf-8")
        opened = True                                               # (from here a free reader's held-out-read record stays, whatever the ending)
        backend.open()
        ctx = make_ctx(cfg, data, backend, codec, run_meter, meters, writer, run_dir, state, c1s)
        if state["mode"] in RUN5_MODES:
            ctx.run5 = {"c1_dev": data["c1_dev"]}
        if getattr(ctx, "throttle", None) is not None:                                # the SDK's retry sleeps, counted toward the throttle limit
            backoff_held = attach_backoff_log(ctx.throttle)
        try:
            run_all(ctx, c1_state, tuple(arms), result)              # any cap hit raises through to the handler below
        except Exception as exc:                                    # a free run: a call the free id gave up on outside a stage's own handler (an evaluation, a client's creation) is a throttle stop too
            stop = as_throttle_stop(ctx, exc)
            if stop is None:
                raise
            raise stop from exc
        code = EXIT_OK
        state["status"] = "done"
    except _Stop:
        pass
    except Stage1FormatStop:
        state["status"], code = _safe_line("stopped by the Stage-1 format gate: " + gate_stop_text(result["stage1_gate"])), EXIT_GATE_STOP        # (set first: the message cannot change the ending; the close line below books what Stage 1 spent; the words are fixed, the numbers went through `_n`)
        _say(state["status"])
    except c1.CostCapReached as exc:
        state["status"], code = "cost cap reached", EXIT_COST_CAP         # (set first: nothing the messages below do changes the ending)
        _out("cost cap reached")
        log.warning("cost cap reached: %s", _exc_text(exc))
    except ThrottleStop as exc:                                      # the free id was throttled: a clean stop, the state saved, one line; NO paid relaunch (the lead decides)
        state.setdefault("throttle", {"stage": exc.where, "reason": exc.reason, "saved_state": exc.saved})
        saved = state["throttle"].get("saved_state") is not None
        kept = "its state is saved (final.json names it)" if saved else "NO state was saved at the stop (final.json names the states saved before it)"
        state["status"], code = _safe_line(f"stopped: the free tier was throttled ({_exc_text(exc, 180)}); {kept}; nothing relaunches on the paid id (the lead decides)"), EXIT_THROTTLE
        _say(state["status"])
    except BaseException as exc:  # noqa: BLE001
        state["status"] = f"error: {_exc_text(exc, 200)}"
        log.error("run failed: %s", _exc_text(exc, 300))
        if not args.paid:                                       # a dry run's traceback: the frames (escaped names and line numbers), then the exception through `_exc_text`
            for frame in traceback.extract_tb(exc.__traceback__):
                _say(f"  at {_n(frame.filename)}:{frame.lineno} in {_n(frame.name)}")
            _say(_exc_text(exc, 300))
        if isinstance(exc, KeyboardInterrupt):
            interrupted = True
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        code = EXIT_ERROR
    finally:
        if heldout_rec is not None and not opened:                  # the run ended before its session opened: no held-out item reached the model, so the one read is not used up
            try:
                heldout_rec.unlink()
            except OSError as exc:                                  # (the record stays: every later free reader is refused until the lead removes it)
                _say(f"the held-out-read record could not be removed ({_exc_text(exc, 120)}): a later free reader is refused while it exists")
        try:
            if reserved:                                             # the CLOSE line: actual spend + the unmetered reserve
                appended = False
                try:
                    unmetered = caps["unmetered_reserve"]
                    rec = {"event": "close", "run_id": run_id, "model": model, "token": token, "mode": "c2",
                           "metered_spent_usd": run_meter.spent, "unmetered_reserve_usd": unmetered,
                           "recorded_usd": c1.close_recorded_usd(run_meter.spent, unmetered),
                           "checkpoints": run_meter.checkpoints, "checkpoint_usd": run_meter.checkpoints * run_meter.checkpoint_usd,
                           "cap_usd": caps["total"], "started_at": started,
                           "ended_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "exit_code": code,
                           "status": "closed"}
                    with c1.ledger_lock(ledger):
                        c1.append_ledger(ledger, rec)
                        appended = True
                        c1.backup_ledger(ledger)
                        c1.update_pin(ledger)
                except Exception as exc:  # noqa: BLE001
                    if appended:                                    # the ledger is complete; only its backup or pin was not refreshed: PARTLY DONE, exit 4, the run's own result stands
                        state["ledger_partial"] = True
                        _say("PARTLY DONE (not a refusal of nothing): the close line WAS appended to the ledger, which is complete, but refreshing "
                             "the backup or the pin failed (" + _exc_text(exc, 120) + "); nothing needs restoring: the next paid run refreshes them")
                    elif isinstance(exc, c1.LedgerAppendFailed):    # C1's append rolls back what it can; this one could NOT: the ledger is DIFFERENT now (exit 4)
                        state["ledger_partial"] = True
                        if exc.partial:                              # it ends in a half line: every command refuses until the backup is restored
                            state["ledger_failed"] = True
                        _say("PARTLY DONE (not a refusal of nothing): the write of the close line to the ledger failed (" + _exc_text(exc.cause, 120)
                             + ") and the ledger is now DIFFERENT: "
                             + ("it ends in a half line that is not a record, so every command refuses until spend_ledger.jsonl is restored from its backup "
                                "(spend_ledger.jsonl.bak) or the owner repairs it" if exc.partial else
                                "it holds the close line, whole, but the backup and the pin were not refreshed (nothing needs restoring: the next paid run "
                                "refreshes them)"))
                    else:                                            # the ledger is as it was: the close line is not in it
                        state["ledger_failed"], state["status"], code = True, "INVALID_LEDGER", EXIT_ERROR
                        _say("the spend ledger CLOSE line could not be written: " + _exc_text(exc, 120))
            if free and writer is not None:                         # a free run's zero close line, in its own folder (C1's free runs do the same); never the spend ledger
                try:
                    c1.append_free_log(run_dir / "free_log.jsonl", free_close_record(run_id, run_meter, caps, started, code))
                except Exception as exc:  # noqa: BLE001
                    _say("the free run's close line was not written: " + _exc_text(exc, 120))
            if writer is not None:                                   # a refusal before the reservation wrote no folder at all
                final = _final(run_dir, args, state, result, run_meter, meters, code, caps["unmetered_reserve"])
                _out(json.dumps({k: final.get(k) for k in ("status", "paid", "spent_usd", "verdict", "exit_code")}))
        except Exception as exc:  # noqa: BLE001
            code = EXIT_ERROR
            _say("writing the final report failed: " + _exc_text(exc, 200))
        r5.release_alive_lock(run_dir)
        if backoff_held is not None:
            detach_backoff_log(backoff_held)
        try:
            if writer is not None:                                   # `backend.open()` is called only after `writer` is made, which on a paid run is past the reservation
                try:
                    backend.close(session_status(code, interrupted))
                except Exception as exc:  # noqa: BLE001           # a close that fails is recorded; it never replaces the run's own ending
                    _say("closing the client failed: " + _exc_text(exc, 200))
        finally:
            if writer is not None:
                try:
                    writer.close()
                except (OSError, ValueError) as exc:                  # a full disk or a file-size limit: the metrics line still buffered is not written; the ending (exit 4 if the ledger is partial) stays
                    _say("the last metrics line was not written: " + _exc_text(exc, 120))
    return EXIT_PARTIAL if state.get("ledger_partial") else code


def _run_guarded(args, *rest) -> int:
    """`_run`, and no `Exception` it raises leaves `main`: an unexpected error is one escaped line and exit 1, or exit 4 when the ledger is partly done (the run's own state says so). A `KeyboardInterrupt` or a `SystemExit`
    is not an `Exception`: it passes through (after the close line, `_run`'s own handler) to `_entry`, which settles the std streams."""
    try:
        return _run(args, *rest)
    except Exception as exc:  # noqa: BLE001
        _say("the run ended with an unexpected error: " + _exc_text(exc, 200))
        return EXIT_PARTIAL if getattr(args, "c2_state", {}).get("ledger_partial") else EXIT_ERROR


class _Stop(Exception):
    """An early, orderly end of `_run`: a refusal before any money moved (exit 2), or the exit 4 of a reservation whose ledger write half-landed (`LedgerPartial`: the ledger is different now, and `state["ledger_partial"]` says so)."""


def _final(run_dir: Path, args, state: dict, result: dict, run_meter, meters, code: int, unmetered_reserve: float) -> dict:
    final = {**state, "exit_code": code, "spent_usd": run_meter.spent, "unmetered_reserve_usd": unmetered_reserve,       # (C1's close_evidence reads both)
             "spent_by_phase": {k: m.spent for k, m in meters.items()},
             "checkpoints": run_meter.checkpoints,
             "stage1_gate": result.get("stage1_gate")}               # {n, valid_rate, min_valid_rate, passed}: the format check after Stage 1, whatever the ending (None when the run ended before it)
    if state.get("ledger_partial"):                           # PARTLY DONE wins: the process exits 4 and final.json says 4, with the run's own ending beside it
        final.update({"exit_code": EXIT_PARTIAL, "run_exit_code": code, "cap_hit": code == EXIT_COST_CAP})
    prereg_path = run_dir / "prereg.json"
    if state.get("ledger_failed"):
        final["verdict"] = "INVALID: ledger write failed"
    elif code == EXIT_THROTTLE:                               # a clean stop of the free id: the state it saved, no gate verdict
        final["stage1"], final["throttle"] = result.get("stage1"), state.get("throttle")
        final["reference"], final["arms_before_stop"] = result.get("reference"), {k: {"best": v.get("best"), "steps": v.get("steps")} for k, v in (result.get("arms") or {}).items()}      # (the states saved before the stop: a stop in an evaluation saves none of its own)
        final["verdict"] = "STOPPED: the free tier was throttled; no gate verdict counts; nothing relaunches on the paid id (the lead decides) [stopped by the throttle limit]"
    elif code not in (EXIT_OK, EXIT_COST_CAP, EXIT_GATE_STOP):
        final["verdict"] = "INVALID: run errored or refused"
        final["stage1"], final["reference"] = result.get("stage1"), result.get("reference")
    elif not prereg_path.exists():                            # (a run that got here wrote it before the first call: a missing one, or a dangling link, was removed during the run)
        final["verdict"] = "INVALID: prereg.json is missing (it was registered before the run)"
    elif c1.sha256_file(prereg_path) != state.get("prereg_sha256"):
        final["verdict"] = "INVALID: prereg.json changed after it was registered"
    else:
        arms = result.get("arms", {})
        done = {k: v for k, v in arms.items() if v.get("final")}
        final["stage1"] = result.get("stage1")                        # every stage and arm that finished, with its numbers
        final["reference"] = result.get("reference")
        final["result"] = {k: {kk: vv for kk, vv in v.items() if kk != "final"} for k, v in arms.items()}
        final["final_evals"] = {k: v["final"] for k, v in done.items()}
        final["stopped_at"], final["stopped_in"] = result.get("stopped_at"), result.get("stopped_in")
        final["seed"], final["pilot"] = result.get("seed"), result.get("pilot")              # (--mode seed / pilot: what c2_pilot.py reads; None in run 4)
        final["probe"] = result.get("probe")
        final["dev_diagnostic"] = result.get("dev_diagnostic")                                  # (--mode dev-diagnostic: its summary; the rows are in dev_diag_rows.jsonl)                                                    # (--mode seed-probe: the valid-JSON probe c2_pilot --seed-probe reads)
        final["deferred"], final["seed_pick"] = result.get("deferred"), result.get("seed_pick")        # (the two RL seeds of run 4 on the free id: each seed's pick, then the pick across them)
        prefix = "DRY RUN (fake client): no gate means anything. " if not (args.paid or state.get("free_tier")) else ""
        if code == EXIT_GATE_STOP:
            final["verdict"] = (f"{prefix}STOPPED by the Stage-1 format gate: its answer format was not learned (valid rate "
                                f"{_n((result.get('stage1_gate') or {}).get('valid_rate'))}); no reference evaluation, no RL step and no final evaluation was run; no gate verdict counts [stopped by a quality gate]")
        elif code == EXIT_COST_CAP:
            finished = (["stage1"] if result.get("stage1") else []) + (["reference_eval"] if result.get("reference") else []) + sorted(done)
            stage = _n(result["stopped_at"]) if result.get("stopped_at") else "an unknown stage"          # (stage and arm names are the run's own words; escaped anyway: this line is printed)
            final["verdict"] = (f"{prefix}COST CAP in {stage}: finished {', '.join(_n(f) for f in finished) or 'nothing'}; "
                                f"no gate verdict counts [stopped at a cost cap]")
        elif state.get("defer_heldout"):
            final["verdict"] = prefix + "RL SEED done (held-out deferred): --seed-runs picks ONE checkpoint across the two seeds and reads the held-out set once"
        elif state.get("stage1_only"):
            ev = (done.get("stage1_seed") or {}).get("final") or {}
            ok = ev.get("all_pass")
            final["gate_table"] = ev.get("gates")
            final["verdict"] = prefix + ("STAGE-1 SEED, NO RL (Carbon tinker-run4-pilots-1 ruling A: the pilots stopped; run 4 is the Stage-1 seed, read once on held-out): gates "
                                         + ("PASS" if ok else "FAIL" if ok is not None else "not read") + "; the calibration gate's Brier-below-the-Stage-1-reference part is n/a, the model is that reference")
        elif state.get("mode") in RUN5_MODES:
            final["run5"] = result.get("run5")
            final["verdict"] = prefix + r5.verdict_text(result)
        elif state.get("mode") == "dev-diagnostic":
            final["verdict"] = prefix + "DEV DIAGNOSTIC done: the seed's Stage-1 sampler answered every dev item once (no gate verdict: the held-out items were not loaded, only the file's hash was checked)"
        elif state.get("mode") in ("seed", "pilot", "seed-probe"):
            final["verdict"] = prefix + ("SEED done" if state["mode"] == "seed" else "PILOT done" if state["mode"] == "pilot" else "SEED PROBE done") + ": c2_pilot.py judges it (no gate verdict: the held-out items were not loaded, only the file's hash was checked)"
        else:
            passed = {k: v["final"].get("all_pass") for k, v in done.items()}
            rl, ctl = passed.get("rl"), passed.get("control")
            final["verdict"] = prefix + ("RL " + ("PASS" if rl else "FAIL" if rl is not None else "not run") + "; control " +
                                         ("PASS" if ctl else "FAIL" if ctl is not None else "not run"))
    if state.get("free_tier"):                                # the free id moved no money: the folder's money fields at 0.0, the shadow dollars beside them
        final = shadow_record(final)
    if state.get("mode") in RUN5_MODES:
        r5.atomic_write_text(run_dir / "final.json", json.dumps(final, indent=1, sort_keys=True, default=str, allow_nan=False) + "\n")
    else:
        c1.write_json(run_dir / "final.json", final)
    return final


def _entry() -> None:
    """The command: `main`'s exit code, with the std streams settled whatever way `main` ends (a return, `SystemExit` from argparse, an interrupt)."""
    try:
        code = main()
    finally:
        _settle_std_streams()
    sys.exit(code)


if __name__ == "__main__":
    _entry()
