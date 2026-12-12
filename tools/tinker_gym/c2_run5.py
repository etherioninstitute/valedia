"""Run 5 of C2: the three-arm Stage-1 bake-off (Carbon tinker-run5-design-2, the FINAL design, items 8-16; Neon neon-run5-plan-1).

Three arms are trained from the same C1 state on the same frozen Train set with a WSD schedule (item 8): A, bare JSON at the Run-4 LoRA rank (item 9);
B, the compact trace JSON on the C2 prompts at the same rank (item 10); C, the trace JSON for 310 steps at the same rank (item 11 as the Lead amendment
of RUN5_DESIGN.md has it: a C1-state LoRA cannot be widened). Each arm is
scored at its cooled endpoint on Dev and the C1-dev slice only, calibrated by one leave-one-dev-family-out temperature (item 12), and judged by the Dev
Stop Gate (item 13). `run5-pick` reads the arm runs (read-only), takes the winner by score S (item 14) or plan B (item 15) or stops, and the winner is
read ONCE on heldout_run5 against the unchanged held-out gates (item 16), behind the one-shot record of c2_train.py.

c2_train.py owns the run: its start checks, the run folder, prereg.json, the meters, the free-tier close line and final.json. This module holds the
run-5 rules (pure functions, tested on their own) and the three run bodies, each of which takes the c2_train module as `TR` (no import cycle).

The data contract the run-5 data ticket fills (none of it exists in the Run-4 data, so every run-5 mode refuses on it until then):
  * --data-dir holds train.jsonl, dev.jsonl, replay.jsonl (the C1 replay, C1's train mix) and run5.c1_dev_file (the C1-dev slice: C1 Call-1 items of
    C1's eval split, none of them in C1's held-out Call-1 slice b), each with its sha256 in manifest.json.
  * every C2 item carries meta.scope, one of row, win, grp, glob (what the decisive read spans); meta.miss (true or false) is optional and defaults to
    truth == UNCLEAR; a LEAK or CLEAN item never has miss true. `off` is derived from the truth (LEAK >0, CLEAN <=0, UNCLEAR ?).
  * a LEAK/CLEAN twin names its twin by `twin` (the other item's id, in the same split file, the opposite truth, the same family and meta.scope);
    every other item has twin null.
  * run5.dev_hard6 names the six Dev-Hard6 families (item 7: label_rolling, visible_callable, qcut_bucket and the three fresh OOD leak families), each
    a family of dev.jsonl; run5.heldout names the sealed heldout_run5 file (absolute, or relative to --data-dir) and its sha256 (the seal ticket).
"""
from __future__ import annotations

import fcntl
import json
import math
import numbers
import os
import random
import tempfile
import time
import types
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

ARMS = ("A", "B", "C")
ARM_ORDER = {"A": 0, "B": 1, "C": 2}                       # the simpler arm first: item 14's last tie-break
VERDICTS3 = ("LEAK", "CLEAN", "UNCLEAR")                   # the order of every probability vector p
TIE_ORDER = ("UNCLEAR", "LEAK", "CLEAN")                   # argmax(p) on an exact tie: abstain first (nothing tells the verdicts apart)
TO_RUN4 = {"LEAK": "FAIL_LEAK", "CLEAN": "PASS", "UNCLEAR": "ABSTAIN"}      # what c2_train's metrics and grader read
SCOPES = ("row", "win", "grp", "glob")
OFFS = ("<=0", ">0", "?")
OFF_OF = {"LEAK": ">0", "CLEAN": "<=0", "UNCLEAR": "?"}
FORMATS = ("bare", "trace")
KEYS = {"bare": ("verdict", "probability"), "trace": ("miss", "scope", "off", "verdict", "probability")}
RUN5_MODES = ("run5-arm", "run5-pick", "run5-planb")
ARM_USED = "this arm was already used on this held-out pin (an earlier run of it showed its Dev results or finished): it does not run again; run5-pick counts a used arm that crashed as failed"
ARM_LOST_RACE = "another run of this arm showed its Dev results first: this run's Dev results were discarded unseen"
ALIVE_LOCK = "run5_alive.lock"
_ALIVE_HELD: dict = {}
VERDICT_PREFIX = '{"verdict": "'                           # how a bare answer begins: Arm A's verdict logits are read right after it
DATA_FILES = ("train.jsonl", "dev.jsonl", "replay.jsonl")
DEV_SLICE_NAME = "a_call1_indist"                          # the slice name C1's evaluate_slices scores with its Call-1 metrics (c1.SLICE_A)

_GUIDE_HEAD = ("You audit backtest code for look-ahead bias.\n"
               "A decision is made at the close of bar t and may use only information that was available then; fills and labels follow the same rule.\n")
_GUIDE_TAIL = ("verdict: LEAK, CLEAN or UNCLEAR, by net effect on the used output.\n"
               "A cancelled shift or unused line is CLEAN.\n"
               "UNCLEAR if a binding, horizon or window is not shown.\n"
               "probability: your probability, 0 to 1, that the verdict is right.")
GUIDES = {
    "bare": _GUIDE_HEAD + 'Reply in JSON: {"verdict", "probability"}.\n' + _GUIDE_TAIL,
    "trace": (_GUIDE_HEAD + 'Reply in JSON: {"miss", "scope", "off", "verdict", "probability"}.\n'
              "miss: true if the binding that decides it is not shown.\n"
              "scope: row, win, grp or glob, what the decisive read spans.\n"
              'off: "<=0", ">0" or "?", the decisive read\'s offset past bar t.\n' + _GUIDE_TAIL),
}


def _num(x) -> bool:
    return type(x) in (int, float) and math.isfinite(x)


def _ceil(frac: float, n: int) -> int:
    """ceil(frac * n) in exact decimal arithmetic (0.1 * 230 is 23 steps, not 24 from a float's 23.000000000000004)."""
    return int((Decimal(repr(float(frac))) * n).to_integral_value(rounding=ROUND_CEILING))


def _add(a: float, b: float) -> float:
    return float(Decimal(repr(float(a))) + Decimal(repr(float(b))))


# ------------------------------------------------------------------------------------------------ the arms, the schedule, the targets

def arm_spec(cfg: dict, arm: str) -> dict:
    """What an arm trains (items 9-11): its answer format, LoRA rank (the Run-4 rank: config_problem holds rank_mult at 1), steps, peak rate and the scoring method of
    item 12 (Arm A: the verdict logits, or the k-vote fallback when run5.calibration.arm_a_method is votes; B and C: k votes)."""
    if arm not in ARMS:
        raise ValueError("--arm is one of A, B, C")
    r5, a = cfg["run5"], cfg["run5"]["arms"][arm]
    if a["format"] not in FORMATS:
        raise ValueError("run5.arms format must be bare or trace")
    method = r5["calibration"]["arm_a_method"] if a["format"] == "bare" else "votes"
    if method not in ("logprobs", "votes"):
        raise ValueError("run5.calibration.arm_a_method must be logprobs or votes")
    return {"arm": arm, "format": a["format"], "lora_rank": r5["run4_lora_rank"], "rank_mult": a["rank_mult"],
            "all_linear": a["all_linear"], "steps": a["steps"], "peak_lr": a["peak_lr"], "method": method}


def wsd_lr(step: int, total: int, peak: float, warmup_frac: float, cooldown_frac: float, floor_mult: float) -> float:
    """The rate of step `step` (0 .. total-1) of a WSD schedule (item 8): a linear warmup over the first ceil(warmup_frac * total) steps up to `peak`,
    `peak` held, then a cosine over the last ceil(cooldown_frac * total) steps from `peak` down to floor_mult * peak, reached at the last step."""
    if not (isinstance(total, int) and total >= 1 and isinstance(step, int) and 0 <= step < total):
        raise ValueError("a WSD step lies in 0 .. total-1")
    w, c = _ceil(warmup_frac, total), _ceil(cooldown_frac, total)
    if w + c > total:
        raise ValueError("the WSD warmup and cooldown overlap")
    if step < w:
        return peak * (step + 1) / w
    if step >= total - c:
        u = (step - (total - c) + 1) / c
        return peak * (floor_mult + (1.0 - floor_mult) * 0.5 * (1.0 + math.cos(math.pi * u)))
    return peak


def schedule(cfg: dict, spec: dict) -> list[float]:
    w = cfg["run5"]["wsd"]
    return [wsd_lr(i, spec["steps"], spec["peak_lr"], w["warmup_frac"], w["cooldown_frac"], w["floor_mult"]) for i in range(spec["steps"])]


def trace_fields(item: dict) -> dict:
    """The trace of an item, derived from its metadata and truth (the data contract): scope = meta.scope; miss = meta.miss, else truth == UNCLEAR; off from
    the truth. A ValueError names what the item lacks."""
    meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
    truth, scope = item.get("truth"), meta.get("scope")
    if truth not in OFF_OF:
        raise ValueError("truth must be LEAK, CLEAN or UNCLEAR")
    if not (isinstance(scope, str) and scope in SCOPES):
        raise ValueError("meta.scope must be one of row, win, grp, glob")
    miss = meta.get("miss", truth == "UNCLEAR")
    if not isinstance(miss, bool):
        raise ValueError("meta.miss must be true or false")
    if miss and truth != "UNCLEAR":
        raise ValueError("a LEAK or CLEAN item cannot miss its deciding binding (meta.miss true)")
    return {"miss": miss, "scope": scope, "off": OFF_OF[truth]}


def prompt_text(item: dict, fmt: str) -> str:
    """The run-5 prompt of a C2 item: its question and the answer guide of the arm's format (the C1 replay prompts are C1's own, untouched)."""
    return item["question"] + "\n\n" + GUIDES[fmt]


def answer5(fmt: str, verdict: str, probability: float, fields: dict | None = None) -> str:
    p = round(float(probability), 2)
    if fmt == "bare":
        return json.dumps({"verdict": verdict, "probability": p})
    return json.dumps({"miss": fields["miss"], "scope": fields["scope"], "off": fields["off"], "verdict": verdict, "probability": p})


def sft_target5(item: dict, fmt: str, cfg: dict) -> str:
    """The Stage-1 target of an item in an arm's format: the truth as the verdict, run5.sft_probability[truth] as the stated probability (not scored:
    item 12 calibrates from logits or votes), and for the trace format the derived trace."""
    v = item["truth"]
    return answer5(fmt, v, cfg["run5"]["sft_probability"][v], trace_fields(item) if fmt == "trace" else None)


def _no_dup(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("a key appears twice")
    return dict(pairs)


def parse5(text, fmt: str) -> dict:
    """A run-5 answer, strictly: one JSON object with exactly the format's keys (no key twice), verdict LEAK/CLEAN/UNCLEAR, probability a number in [0, 1],
    and for the trace format miss true/false, scope and off from their lists. A ValueError otherwise (an invalid answer)."""
    if not isinstance(text, str):
        raise ValueError("no answer text")
    try:
        obj = json.loads(text.strip(), object_pairs_hook=_no_dup)
    except (ValueError, RecursionError):
        raise ValueError("not one JSON object") from None
    if not isinstance(obj, dict) or sorted(obj) != sorted(KEYS[fmt]):
        raise ValueError("the keys are not the format's")
    v, p = obj["verdict"], obj["probability"]
    if not (isinstance(v, str) and v in VERDICTS3):
        raise ValueError("verdict is not LEAK, CLEAN or UNCLEAR")
    if not (_num(p) and 0.0 <= p <= 1.0):
        raise ValueError("probability is not a number in [0, 1]")
    if fmt == "trace":
        if not isinstance(obj["miss"], bool):
            raise ValueError("miss is not true or false")
        if not (isinstance(obj["scope"], str) and obj["scope"] in SCOPES):
            raise ValueError("scope is not row, win, grp or glob")
        if not (isinstance(obj["off"], str) and obj["off"] in OFFS):
            raise ValueError("off is not <=0, >0 or ?")
    return obj


def matches_truth(text, item: dict, fmt: str) -> bool:
    """Plan B's filter (item 15): a sampled answer whose verdict is the item's truth and, in the trace format, whose trace is the derived one."""
    try:
        obj = parse5(text, fmt)
    except ValueError:
        return False
    if obj["verdict"] != item["truth"]:
        return False
    return fmt == "bare" or {k: obj[k] for k in ("miss", "scope", "off")} == trace_fields(item)


# ------------------------------------------------------------------------------------------------ the data contract

def item_contract_problem(items: list[dict], split: str) -> str | None:
    """Why the C2 items of one split break the run-5 data contract (meta.scope and the twin links), else None."""
    by_id = {it["id"]: it for it in items}
    for n, it in enumerate(items, 1):
        try:
            f = trace_fields(it)
        except ValueError as exc:
            return f"{split} item {n:d}: {exc}"
        tw = it.get("twin")
        if tw is None:
            continue
        other = by_id.get(tw) if isinstance(tw, str) else None
        if other is None:
            return f"{split} item {n:d}: its twin is not an item of the same split"
        if other.get("twin") != it["id"]:
            return f"{split} item {n:d}: its twin does not name it back"
        if {it["truth"], other["truth"]} != {"LEAK", "CLEAN"}:
            return f"{split} item {n:d}: a twin pair is one LEAK and one CLEAN item"
        if other.get("family") != it.get("family"):
            return f"{split} item {n:d}: a twin pair lies in one family"
        if trace_fields(other)["scope"] != f["scope"]:
            return f"{split} item {n:d}: a twin pair has one meta.scope"
    return None


def _sha(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sha_bytes(raw: bytes) -> str:
    import hashlib
    return hashlib.sha256(raw).hexdigest()


def _jsonl_bytes(raw: bytes) -> list:
    """Items parsed from these bytes, the same bytes that were hashed."""
    text = raw.decode("utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def heldout5_path(data_dir: Path, cfg: dict) -> Path:
    f = cfg["run5"]["heldout"]["file"]
    p = Path(f).expanduser()
    return p if p.is_absolute() else Path(data_dir) / p


def _heldout_pin(cfg: dict) -> str | None:
    """The held-out sha256 pin from the config, or None when it is not 64 hex."""
    r5 = cfg.get("run5") if isinstance(cfg, dict) else None
    h = r5.get("heldout") if isinstance(r5, dict) else None
    sha = h.get("sha256") if isinstance(h, dict) else None
    if isinstance(sha, str) and len(sha) == 64 and all(c in "0123456789abcdef" for c in sha):
        return sha
    return None


def heldout5_problem(data_dir: Path, cfg: dict) -> str | None:
    """Why the sealed heldout_run5 file is not usable (hashed only, never parsed): no pin in the config, a missing file, one that is not owner-only, another hash."""
    h = cfg["run5"]["heldout"]
    sha = h["sha256"]
    if not (h["file"] and isinstance(sha, str) and len(sha) == 64 and all(c in "0123456789abcdef" for c in sha)):
        return "run5.heldout names no sealed file and 64-hex sha256 yet (the seal ticket sets them): no run-5 run starts before the held-out set is locked"
    p = heldout5_path(data_dir, cfg)
    try:
        if p.is_symlink() or not p.is_file():
            return "the sealed heldout_run5 file is missing or is not a plain file"
        if p.stat().st_mode & 0o077:
            return "the sealed heldout_run5 file is not owner-only: a sealed file must have owner-only permissions (group or other access is refused, including readable or writable)"
        got = _sha(p)
    except OSError as exc:
        return f"the sealed heldout_run5 file cannot be hashed ({type(exc).__name__})"
    if got != sha:
        return "the sealed heldout_run5 file's hash is not the pin in run5.heldout.sha256"
    return None


def load_data5(TR, data_dir: Path, cfg: dict) -> dict:
    """The run-5 data (a ValueError is one refusal): the held-out file hashed against its pin and never parsed; train, dev, the C1 replay and the C1-dev
    slice each checked against manifest.json; every item audited as c2_train audits its own; splits, unique ids, disjoint train/dev families; the
    data contract (meta.scope, twins); Dev-Hard6 inside dev."""
    data_dir = Path(data_dir)
    if _no_manifest_sha(data_dir):
        raise ValueError("the data manifest sha cannot be computed (missing, symlink or unreadable): no run-5 run starts")
    why = heldout5_problem(data_dir, cfg)
    if why:
        raise ValueError(why)
    T = TR.tasks()
    manifest = T.loads_json(_manifest_text_once(data_dir))
    files = manifest.get("files") if isinstance(manifest, dict) else None
    names = (*DATA_FILES, cfg["run5"]["c1_dev_file"])
    raw_of = {}
    for name in names:
        rec = files.get(name) if isinstance(files, dict) else None
        if not (isinstance(rec, dict) and isinstance(rec.get("sha256"), str)):
            raise ValueError(f"manifest.json lists no sha256 for {TR._n(name)}")
        try:
            raw = (data_dir / name).read_bytes()
        except OSError as exc:
            raise ValueError(f"{TR._n(name)} cannot be read ({TR._exc_text(exc, 120)})") from None
        if _sha_bytes(raw) != rec["sha256"]:
            raise ValueError(f"{TR._n(name)} does not match the manifest")
        raw_of[name] = raw
    try:
        parsed = {name: _jsonl_bytes(raw_of[name]) for name in names}
    except (ValueError, UnicodeError) as exc:
        raise ValueError(f"a data file cannot be parsed ({TR._exc_text(exc, 120)})") from None
    out = {"manifest": manifest, "train": parsed["train.jsonl"], "dev": parsed["dev.jsonl"],
           "replay": parsed["replay.jsonl"], "c1_dev": parsed[cfg["run5"]["c1_dev_file"]], "heldout": []}
    for name in ("train", "dev", "replay", "c1_dev"):
        if not out[name]:
            raise ValueError(f"{TR._n(name)} has no items")
    for name in ("train", "dev"):
        for n, item in enumerate(out[name], 1):
            why = TR._audit_item_problem(item)
            if why:
                raise ValueError(f"{TR._n(name)} item {n:d}: {why}")
            if item["split"] != name:
                raise ValueError(f"{TR._n(name)} item {n:d} sits in the wrong split file")
    for name in ("replay", "c1_dev"):
        for n, item in enumerate(out[name], 1):
            why = TR._replay_item_problem(item)
            if why:
                raise ValueError(f"{TR._n(name)} item {n:d}: {why}")
    if any(i["split"] != "train" or i["family"] != "kalshi_traps" for i in out["replay"]):
        raise ValueError("the C1 replay holds a non-train or non-kalshi_traps item")
    if any(i.get("split") != "eval" or i.get("call") != 1 for i in out["c1_dev"]):
        raise ValueError("the C1-dev slice holds an item that is not a Call-1 item of C1's eval split")
    ids = [i["id"] for name in ("train", "dev", "replay", "c1_dev") for i in out[name]]
    if len(set(ids)) != len(ids):
        raise ValueError("an item id appears in more than one place")
    fams = {name: {i["family"] for i in out[name]} for name in ("train", "dev")}
    if fams["train"] & fams["dev"]:
        raise ValueError(f"a family is in both train and dev: {TR._n(sorted(fams['train'] & fams['dev'])[:3])}")
    for name in ("train", "dev"):
        why = item_contract_problem(out[name], name)
        if why:
            raise ValueError("run-5 data contract: " + why)
    hard = cfg["run5"]["dev_hard6"]
    if len(set(hard)) != cfg["run5"]["dev_hard6_size"] or len(hard) != len(set(hard)):
        raise ValueError(f"run5.dev_hard6 must name {cfg['run5']['dev_hard6_size']:d} distinct families (item 7; the data ticket adds the fresh OOD ones)")
    if set(hard) - fams["dev"]:
        raise ValueError(f"a Dev-Hard6 family is not a dev family: {TR._n(sorted(set(hard) - fams['dev'])[:3])}")
    return out


def load_heldout5(TR, data_dir: Path, cfg: dict, data: dict) -> list[dict]:
    """The heldout_run5 items, for the single read only (after its one-shot record is written): the hash again, then every item audited, split heldout,
    ids and families apart from train and dev."""
    why = heldout5_problem(Path(data_dir), cfg)
    if why:
        raise ValueError(why)
    items = TR.tasks().load_jsonl(heldout5_path(Path(data_dir), cfg))
    if not items:
        raise ValueError("heldout_run5 has no items")
    for n, item in enumerate(items, 1):
        why = TR._audit_item_problem(item)
        if why:
            raise ValueError(f"heldout_run5 item {n:d}: {why}")
        if item["split"] != "heldout":
            raise ValueError(f"heldout_run5 item {n:d} is not a held-out item")
    seen = {i["id"] for name in ("train", "dev") for i in data[name]}
    if len({i["id"] for i in items}) != len(items) or seen & {i["id"] for i in items}:
        raise ValueError("a heldout_run5 id is repeated or is a train/dev id")
    if {i["family"] for i in items} & {i["family"] for name in ("train", "dev") for i in data[name]}:
        raise ValueError("a heldout_run5 family is a train or dev family")
    return items


def read_heldout5(TR, args, cfg: dict, data: dict, state: dict, run_dir: Path, run_id: str) -> str | None:
    """Item 16's single held-out read, where c2_train's own free reader takes its record: heldout_run5's one-shot record (TR.heldout_read_path beside the
    runs folder, for run5.heldout.sha256), written at once and only once (a race loser gets FileExistsError and refuses), its path kept in
    state["run5"]["heldout_record"] (heldout5_record), then the items into data["heldout"]. A refusal line, or None. Any other run-5 run: None."""
    if state["mode"] != "run5-pick" or not state["run5"]["rec"]["pick"]["reads_heldout"]:
        return None
    sha = cfg["run5"]["heldout"]["sha256"]
    path = TR.heldout_read_path(run_dir.parent, sha)
    rec = {"run_id": run_id, "heldout_sha256": sha, "run5_winner": state["run5"]["rec"]["pick"]["winner_rec"],
           "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    try:
        TR.write_heldout_read(path, rec)
    except OSError as exc:                                          # (FileExistsError: another reader wrote it first; its record is not this run's to remove)
        return TR._safe_line(f"refused: the heldout_run5-read record cannot be written ({TR._exc_text(exc, 160)}): heldout_run5 is not read")
    state["run5"]["heldout_record"] = str(path)
    try:
        data["heldout"] = load_heldout5(TR, Path(args.data_dir), cfg, data)
    except (ValueError, OSError, KeyError) as exc:
        return TR._safe_line(f"refused: {TR._exc_text(exc)}")
    return None


def heldout5_record(state: dict) -> Path | None:
    """The heldout_run5-read record this run wrote (read_heldout5), else None: c2_train removes it again if the run ends before its session opens."""
    rec = (state.get("run5") or {}).get("heldout_record")
    return Path(rec) if rec else None


# ------------------------------------------------------------------------------------------------ twin co-packing


def units_of(items: list[dict]) -> list[tuple]:
    """The packing units of `items`: a twin pair whose two items are both in `items` is ONE unit, every other item a unit of its own (in the items' order)."""
    by_id = {it["id"]: it for it in items}
    seen, out = set(), []
    for it in items:
        if it["id"] in seen:
            continue
        tw = it.get("twin")
        if tw is not None and tw != it["id"] and tw in by_id and tw not in seen:
            out.append((it, by_id[tw]))
            seen.update((it["id"], tw))
        else:
            out.append((it,))
            seen.add(it["id"])
    return out


def twin_batches(items: list[dict], batch: int, steps: int, seed) -> list[list[dict]]:
    """`steps` micro-batches of at most `batch` items, the twins of a pair always in the SAME micro-batch (item 5): the units shuffled by (seed, epoch),
    each epoch every unit once; a pair that does not fit the last slot of a batch leaves it to the next single item in the queue, else to the next batch."""
    units = units_of(items)
    if batch < 2 or steps < 1 or len(items) < batch:
        raise ValueError("twin packing needs a batch of at least 2, at least one step and at least one batch of items")
    out, cur, queue, epoch = [], [], [], 0
    while len(out) < steps:
        if not queue:
            queue = list(units)
            random.Random(f"c2/run5/pack/{seed}/{epoch}").shuffle(queue)
            epoch += 1
        u = queue.pop(0)
        if len(cur) + len(u) > batch:
            j = next((i for i, x in enumerate(queue) if len(x) == 1), None)
            if j is not None and len(cur) + 1 == batch:
                cur.extend(queue.pop(j))
            out.append(cur)
            cur = []
            queue.insert(0, u)
            continue
        cur.extend(u)
        if len(cur) == batch:
            out.append(cur)
            cur = []
    return out


# ------------------------------------------------------------------------------------------------ item 12: the calibration

def softmax(scores: list[float], t: float) -> list[float]:
    m = max(s / t for s in scores)
    e = [math.exp(s / t - m) for s in scores]
    z = math.fsum(e)
    return [x / z for x in e]


def argmax3(p: list[float]) -> str:
    """The verdict of p (in VERDICTS3 order); an exact tie goes by TIE_ORDER (UNCLEAR first)."""
    best = max(p)
    for v in TIE_ORDER:
        if p[VERDICTS3.index(v)] == best:
            return v
    raise ValueError("no verdict")


def vote_scores(counts: list[int], k: int, alpha: float, eps: float) -> list[float]:
    """log(q + eps) of the smoothed vote shares q = (count + alpha) / (k + 3 alpha) (item 12; counts in VERDICTS3 order, invalid samples count for none)."""
    return [math.log((c + alpha) / (k + 3 * alpha) + eps) for c in counts]


def t_grid(cal: dict) -> list[float]:
    lo, hi, n = cal["t_min"], cal["t_max"], cal["t_points"]
    return [math.exp(math.log(lo) + i * (math.log(hi) - math.log(lo)) / (n - 1)) for i in range(n)]


def nll(rows: list[dict], t: float) -> float:
    return -math.fsum(math.log(max(softmax(r["scores"], t)[VERDICTS3.index(r["truth"])], 1e-300)) for r in rows) / len(rows)


def fit_t(rows: list[dict], grid: list[float]) -> float:
    """The T of the grid with the least NLL over `rows` (a tie: the T nearest 1)."""
    if not rows:
        raise ValueError("no rows to fit a temperature on")
    return min(grid, key=lambda t: (nll(rows, t), abs(math.log(t))))


def lofo(rows: list[dict], grid: list[float]) -> dict:
    """Leave-one-dev-family-out (item 12): for each dev family, T fitted on the OTHER families and applied to its own items (the out-of-fold p every Dev
    LOFO metric is measured on); T_LOFO, the frozen temperature, is the same fit on all dev families. At least two families."""
    fams = sorted({r["family"] for r in rows})
    if len(fams) < 2:
        raise ValueError("leave-one-family-out needs at least two dev families")
    folds, oof = {}, {}
    for f in fams:
        tf = fit_t([r for r in rows if r["family"] != f], grid)
        folds[f] = tf
        for r in rows:
            if r["family"] == f:
                oof[r["id"]] = softmax(r["scores"], tf)
    t_all = fit_t(rows, grid)
    edge = any(t in (grid[0], grid[-1]) for t in (t_all, *folds.values()))
    return {"t_lofo": t_all, "t_folds": folds, "oof": oof, "t_at_grid_edge": edge}


def calibrated_row(TR, raw: dict, p: list[float], item: dict, rcfg) -> dict:
    """A row c2_train's metrics read: argmax(p) as the verdict (mapped to PASS/FAIL_LEAK/ABSTAIN), p[LEAK] as p_leak, max(p) as the confidence, and the
    reward the run-4 grader gives that verdict and p_leak with no evidence (as the best-constant policies are graded)."""
    v3 = argmax3(p)
    v4 = TO_RUN4[v3]
    reward = TR.rw.grade_answer(TR.rw.answer_text(v4, p[0], ""), item, rcfg)["reward"]
    return {"id": raw["id"], "truth": raw["truth"], "family": raw["family"], "verdict": v4, "verdict3": v3, "p": p, "p_leak": p[0],
            "confidence": max(p), "reward": reward}


# ------------------------------------------------------------------------------------------------ items 13-15: the gate, the score, the pick

def dev_report(TR, raw_rows: list[dict], items: dict, cfg: dict, rcfg, valid_json, call1) -> dict:
    """The Dev numbers items 13-14 read, from the raw scores of every dev item: the LOFO fit, then the out-of-fold calibrated rows; BA, the recalls and
    abstention come from argmax(p) (a temperature does not move it); ECE and Brier are c2_train's own (p_leak over the LEAK/CLEAN items, as the held-out
    gates measure them) on the out-of-fold p. Families with no LEAK/CLEAN items (the UNCLEAR families) have no BA."""
    r5 = cfg["run5"]
    fit = lofo(raw_rows, t_grid(r5["calibration"]))
    rows = [calibrated_row(TR, r, fit["oof"][r["id"]], items[r["id"]], rcfg) for r in raw_rows]
    below = rcfg.confident_miss_p_below
    m = TR.eval_metrics(rows, below)
    hard = set(r5["dev_hard6"])
    mh = TR.eval_metrics([r for r in rows if r["family"] in hard], below)
    fam = {f: v["balanced_accuracy"] for f, v in m["by_family"].items() if v["balanced_accuracy"] is not None}
    k = r5["score"]["worst_k"]
    low = sorted(fam.values())[:k]
    clear = [r for r in rows if r["truth"] != "UNCLEAR"]
    return {"n": len(rows), "valid_json": valid_json, "call1_c1dev": call1, "dev_ba": m["balanced_accuracy"], "hard6_ba": mh["balanced_accuracy"],
            "worst3_ba": math.fsum(low) / k if len(low) == k else None, "min_family_ba": min(fam.values()) if fam else None,
            "recall_leak": m["recall_leak"], "recall_clean": m["recall_clean"], "dev_abstain": m["abstain_unclear"], "abstain_clear": m["abstain_clear"],
            "lofo_ece": m["ece"], "lofo_brier": m["brier"], "confident_miss": m["confident_miss_rate"],
            "top_label_ece": TR.ece([r["confidence"] for r in rows], [1.0 if r["verdict3"] == r["truth"] else 0.0 for r in rows]) if rows else None,
            "clear_n": len(clear), "family_ba": fam, "t_lofo": fit["t_lofo"], "t_folds": fit["t_folds"], "t_at_grid_edge": fit["t_at_grid_edge"]}


def call1_floor(cfg: dict) -> float:
    """Item 13's Call-1 floor: the Run-4 gate (gates.call1_heldout_ba_min) plus run5.gates.call1_margin, in exact decimals."""
    return _add(cfg["gates"]["call1_heldout_ba_min"], cfg["run5"]["gates"]["call1_margin"])


def dev_gate(rep: dict, cfg: dict) -> dict:
    """Item 13, every part required; a number that is missing or not finite fails its part."""
    g = cfg["run5"]["gates"]
    floor = call1_floor(cfg)

    def ge(x, lo):
        return _num(x) and x >= lo
    rl, rc = rep.get("recall_leak"), rep.get("recall_clean")
    gates = {
        "valid_json": {"pass": ge(rep.get("valid_json"), g["valid_json_min"]), "value": rep.get("valid_json"), "need": f">= {g['valid_json_min']}"},
        "call1": {"pass": ge(rep.get("call1_c1dev"), floor), "value": rep.get("call1_c1dev"), "need": f">= {floor} (Run-4 gate + {g['call1_margin']}) on C1-dev"},
        "dev_ba": {"pass": ge(rep.get("dev_ba"), g["dev_ba_min"]), "value": rep.get("dev_ba"), "need": f">= {g['dev_ba_min']}"},
        "hard6_ba": {"pass": ge(rep.get("hard6_ba"), g["hard6_ba_min"]), "value": rep.get("hard6_ba"), "need": f">= {g['hard6_ba_min']}"},
        "worst3_ba": {"pass": ge(rep.get("worst3_ba"), g["worst3_ba_min"]), "value": rep.get("worst3_ba"), "need": f">= {g['worst3_ba_min']}"},
        "min_family_ba": {"pass": ge(rep.get("min_family_ba"), g["min_family_ba_min"]), "value": rep.get("min_family_ba"), "need": f">= {g['min_family_ba_min']}"},
        "recall_balance": {"pass": _num(rl) and _num(rc) and abs(rl - rc) <= g["recall_gap_max"] and rl >= g["recall_each_min"] and rc >= g["recall_each_min"],
                           "recall_leak": rl, "recall_clean": rc, "need": f"|leak - clean| <= {g['recall_gap_max']}, each >= {g['recall_each_min']}"},
        "dev_abstain": {"pass": ge(rep.get("dev_abstain"), g["dev_abstain_min"]), "value": rep.get("dev_abstain"), "need": f">= {g['dev_abstain_min']}"},
        "lofo_ece": {"pass": _num(rep.get("lofo_ece")) and rep["lofo_ece"] <= g["lofo_ece_max"], "value": rep.get("lofo_ece"), "need": f"<= {g['lofo_ece_max']}"},
        "lofo_brier": {"pass": _num(rep.get("lofo_brier")) and rep["lofo_brier"] < g["lofo_brier_below"], "value": rep.get("lofo_brier"), "need": f"< {g['lofo_brier_below']}"},
    }
    ok = all(v["pass"] for v in gates.values())
    return {"gates": gates, "all_pass": ok}


def score_s(rep: dict, cfg: dict) -> float | None:
    """Item 14's S = 0.45 Dev-Hard6 BA + 0.35 worst-3 BA + 0.20 dev abstain - 0.50 Dev LOFO ECE (the weights from run5.score); None when a part is missing."""
    w = cfg["run5"]["score"]
    parts = (rep.get("hard6_ba"), rep.get("worst3_ba"), rep.get("dev_abstain"), rep.get("lofo_ece"))
    if not all(_num(x) for x in parts):
        return None
    h, w3, a, ece = parts
    return float(w["w_hard6"] * h + w["w_worst3"] * w3 + w["w_abstain"] * a - w["w_ece"] * ece)


def best_arm(reps: dict, cfg: dict) -> str | None:
    """The arm with the highest S; arms within run5.score.tie_within of the top go to the lower Dev LOFO Brier, then the simpler arm (A, B, C)."""
    scored = {a: score_s(r, cfg) for a, r in reps.items()}
    scored = {a: s for a, s in scored.items() if s is not None}
    if not scored:
        return None
    top = max(scored.values())
    near = [a for a, s in scored.items() if top - s <= cfg["run5"]["score"]["tie_within"] + 1e-12]
    return min(near, key=lambda a: (reps[a]["lofo_brier"] if _num(reps[a].get("lofo_brier")) else math.inf, ARM_ORDER[a]))


def planb_allowed(rep: dict, gate: dict, cfg: dict) -> bool:
    """Item 15's condition for the top arm when no arm clears item 13: valid_json, Call-1 and dev_abstain pass, Dev-Hard6 or worst-3 is missed, and each of
    those two that is missed falls short by at most run5.planb.margin."""
    G, g, m = gate["gates"], cfg["run5"]["gates"], cfg["run5"]["planb"]["margin"]
    if not (G["valid_json"]["pass"] and G["call1"]["pass"] and G["dev_abstain"]["pass"]):
        return False
    missed = []
    if not G["hard6_ba"]["pass"]:
        missed.append((rep.get("hard6_ba"), g["hard6_ba_min"]))
    if not G["worst3_ba"]["pass"]:
        missed.append((rep.get("worst3_ba"), g["worst3_ba_min"]))
    return bool(missed) and all(_num(v) and lo - v <= m + 1e-12 for v, lo in missed)


def decide(reps: dict, cfg: dict) -> dict:
    """Items 13-15 over the arms' Dev reports: WINNER (the best arm by S among those that pass item 13), else PLAN_B (the top arm by S meets item 15's
    condition), else STOP (heldout_run5 unspent)."""
    gates = {a: dev_gate(r, cfg) for a, r in reps.items()}
    s = {a: score_s(r, cfg) for a, r in reps.items()}
    passing = {a: r for a, r in reps.items() if gates[a]["all_pass"]}
    if passing:
        return {"outcome": "WINNER", "winner": best_arm(passing, cfg), "top": None, "gates": gates, "S": s}
    top = best_arm(reps, cfg)
    if top is not None and planb_allowed(reps[top], gates[top], cfg):
        return {"outcome": "PLAN_B", "winner": None, "top": top, "gates": gates, "S": s}
    return {"outcome": "STOP", "winner": None, "top": top, "gates": gates, "S": s}


def heldout_gates(TR, metrics: dict, call1, g6, valid_json, cfg: dict) -> dict:
    """Item 16: the unchanged held-out gates (c2_train's stage1_only_gates: BA, confident misses, ECE and Brier below C1's, Call-1 on C1's held-out slice b,
    abstention, beating the best constant; the Brier-below-the-Stage-1-reference part is n/a, the winner is a Stage-1 checkpoint) and valid JSON at
    pilot.valid_json_min, the run-4 rule."""
    out = TR.stage1_only_gates(metrics, call1, cfg["gates"], g6)
    vmin = cfg["pilot"]["valid_json_min"]
    out["gates"]["valid_json"] = {"pass": _num(valid_json) and valid_json >= vmin, "value": valid_json, "need": f">= {vmin}"}
    ok = all(v["pass"] for v in out["gates"].values())
    out.update(all_pass=ok, verdict="C2 GATES PASS" if ok else "C2 GATES FAIL", run5=True)
    return out


# ------------------------------------------------------------------------------------------------ the records the pick and plan B read

def _load_json_file(path: Path):
    try:
        path = Path(path)
        if path.is_symlink() or not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None


def _run_ids_of(obj) -> list[str]:
    """Run ids recorded at the top of a state or final file, and under run5. Not the typed text."""
    if not isinstance(obj, dict):
        return []
    out = []
    rid = obj.get("run_id")
    if isinstance(rid, str) and rid:
        out.append(rid)
    r5 = obj.get("run5")
    if isinstance(r5, dict) and isinstance(r5.get("run_id"), str) and r5["run_id"]:
        out.append(r5["run_id"])
    return out


def _direct_folder_problem(root: Path, typed: str) -> str | None:
    """Refusal when the named folder is a symlinked alias or does not resolve directly inside the runs folder. A missing folder is left to the reader."""
    if not isinstance(typed, str) or not typed or typed in (".", "..") or typed != Path(typed).name:
        return "the resolved folder is not directly inside the runs folder"
    candidate = Path(root) / typed
    try:
        if not os.path.lexists(candidate):
            return None
        if candidate.is_symlink() or os.path.dirname(os.path.realpath(candidate)) != os.path.realpath(root):
            return "the resolved folder is not directly inside the runs folder"
    except OSError:
        return "the resolved folder is not directly inside the runs folder"
    return None


def _canonical_entry_name(root: Path, typed: str) -> str | None:
    """The directory entry's own name (the case the folder was created with), never the typed text."""
    try:
        root_real = os.path.realpath(root)
        target = os.path.realpath(Path(root) / typed)
        if os.path.dirname(target) != root_real:
            return None
        for name in os.listdir(root_real):
            if os.path.realpath(os.path.join(root_real, name)) == target:
                return name
    except OSError:
        return None
    return None


def _recorded_run_id(root: Path, typed: str, final) -> str | None:
    """The run id recorded in the state and final files. The directory entry name only when those files record none.
    None when the recorded ids disagree with each other or with the folder name. Never the typed text."""
    canonical = _canonical_entry_name(root, typed)
    ids = _run_ids_of(final)
    try:
        state_path = Path(os.path.realpath(Path(root) / typed)) / "state.json"
    except OSError:
        state_path = None
    if state_path is not None:
        ids.extend(_run_ids_of(_load_json_file(state_path)))
    if isinstance(canonical, str):
        if ids and (len(set(ids)) != 1 or any(i != canonical for i in ids)):
            return None
        if ids:
            return ids[0]
        return canonical
    if ids and all(i == ids[0] for i in ids):
        return ids[0]
    return None


def _read_run(TR, root: Path, rid: str):
    d = TR.c1.c0().checked_subdir(root, rid)
    return (json.loads((d / "final.json").read_text(encoding="utf-8")), json.loads((d / "prereg.json").read_text(encoding="utf-8")))


def arm_run_problem(final, arm: str) -> str | None:
    """Why a final.json is not a finished run5-arm run of `arm`, else None."""
    if not isinstance(final, dict):
        return "its final.json is no object"
    if final.get("exit_code") != 0 or final.get("mode") != "run5-arm" or final.get("free_tier") is not True:
        return "it is not a --free-tier run5-arm run that ended with exit 0"
    r = final.get("run5")
    if not (isinstance(r, dict) and r.get("arm") == arm and isinstance(r.get("spec"), dict) and isinstance(r.get("report"), dict)):
        return "its final.json records no Dev report for its arm"
    if not (isinstance(r.get("sampler"), str) and r["sampler"] and isinstance(r.get("state"), str) and r["state"]):
        return "its final.json records no sampler and state"
    if not (_num(r.get("t_lofo")) and r["t_lofo"] > 0):
        return "its final.json records no T_LOFO above 0"
    return None


def _same_basis(pre: dict) -> dict:
    code = pre.get("code") if isinstance(pre.get("code"), dict) else {}
    r5 = pre.get("run5") if isinstance(pre.get("run5"), dict) else {}
    return {"config_sha256": pre.get("config_sha256"), "code": (code.get("git_head"), code.get("sha256")), "data": pre.get("data_manifest_files"),
            "c1_checkpoint": pre.get("c1_checkpoint"), "heldout": r5.get("heldout")}


def _final_completes_arm(final, pin, arm) -> bool:
    """True when final.json is an object with exit_code int 0 (not a bool), mode run5-arm, and the same recorded pin and arm.
    A pin or arm that final.json does not record does not contradict the dev-seen marker."""
    if not isinstance(final, dict):
        return False
    code = final.get("exit_code")
    if type(code) is not int or code != 0:
        return False
    if final.get("mode") != "run5-arm":
        return False
    if _record_arm(final) != arm:
        return False
    fpin = _record_pin(final)
    if fpin is not None and fpin != pin:
        return False
    return True


def _completed_arm_run(root, pin, arm):
    """(rid, None) when one folder has a valid dev-seen marker for this pin and arm and a final.json that completes that arm.
    (None, None) when no such run exists. (None, "the history cannot be read") when the scan cannot be read, or more than one is found
    (the one-look rule allows at most one). Same folder walk as _marker_scan_problem."""
    if not (_hex_pin(pin) and arm in ARMS):
        return None, None
    names, root_real, why = _history_names(root)
    if why:
        return None, "the history cannot be read"
    root = Path(root)
    found = None
    for name in names:
        entry = root / name
        why_link = _linked_run_folder_problem(entry)
        if why_link:
            return None, "the history cannot be read"
        try:
            if not entry.is_dir():
                continue
            if os.path.dirname(os.path.realpath(entry)) != root_real:
                continue
        except OSError:
            return None, "the history cannot be read"
        marker, why = _read_json_evidence(_dev_seen_marker_path(entry))
        if why:
            return None, "the history cannot be read"
        if marker is None:
            continue
        if marker.get("dev_seen") is not True or _record_arm(marker) is None or _record_pin(marker) is None:
            return None, "the history cannot be read"
        if _record_pin(marker) != pin or _record_arm(marker) != arm:
            continue
        final, why = _read_json_evidence(Path(entry) / "final.json")
        if why:
            return None, "the history cannot be read"
        if not _final_completes_arm(final, pin, arm):
            continue
        if found is not None:
            return None, "the history cannot be read"
        found = name
    if found is None:
        return None, None
    return found, None


def _arm_record_for(TR, root, pin, arm, rid):
    """(record, None) or (None, why). A completed run (Dev shown and exit 0) has precedence, so nobody can choose which run counts.
    The named rid must be that run, else it is not this arm's completed run, unless that named run's own final.json also completes
    the arm (exit 0): then its stand-in is returned. The beside record is used when it names that run; otherwise that run's own
    dev-seen marker (beside record missing or naming another run). Only when no completed run exists does the beside record, else
    the named run's own marker, stand in. The one-look rule is untouched: a pick only reads Dev numbers already persisted.
    Unreadable evidence is "the history cannot be read". Neither record is the no-completed-arm-record refusal. TR supplies _n."""
    missing = "the named arm run has no completed-arm record for this config and data manifest"
    if not (isinstance(pin, str) and pin and arm in ARMS and isinstance(rid, str)):
        return None, missing
    completed, cwhy = _completed_arm_run(root, pin, arm)
    if cwhy:
        return None, cwhy
    if isinstance(completed, str) and completed != rid:
        named_final, nwhy = (None, None)
        if rid and rid == Path(rid).name and rid not in (".", ".."):
            named_final, nwhy = _read_json_evidence(Path(root) / rid / "final.json")
        if nwhy:
            return None, "the history cannot be read"
        if not _final_completes_arm(named_final, pin, arm):
            return None, f"--arm-runs: run {TR._n(rid)} is not this arm's completed run on this held-out pin"
    path = arm_done_path(Path(root), pin, arm)
    try:
        present = os.path.lexists(path)
    except OSError:
        return None, "the history cannot be read"
    if present:
        try:
            if path.is_symlink() or not path.is_file():
                return None, "the history cannot be read"
            done = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            return None, "the history cannot be read"
        if not isinstance(done, dict):
            return None, "the history cannot be read"
        if not isinstance(completed, str) or done.get("run_id") == rid:
            return done, None
    if not rid or rid != Path(rid).name or rid in (".", ".."):
        return None, missing
    marker, why = _read_json_evidence(_dev_seen_marker_path(Path(root) / rid))
    if why:
        return None, "the history cannot be read"
    if (isinstance(marker, dict) and marker.get("dev_seen") is True and marker.get("arm") == arm
            and marker.get("heldout_sha256") == pin and marker.get("run_id") == rid):
        return marker, None
    return None, missing


def _arm_record_config_sha(TR, root: Path, cfg: dict, arm: str, rid=None) -> str | None:
    """Canonical config sha in this arm's beside record, or the named run's dev-seen marker when that record is absent."""
    pin = _heldout_pin(cfg)
    if not isinstance(pin, str) or arm not in ARMS:
        return None
    done, _why = _arm_record_for(TR, Path(root), pin, arm, rid if isinstance(rid, str) else "")
    sha = done.get("config_sha256") if isinstance(done, dict) else None
    if isinstance(sha, str) and len(sha) == 64 and all(c in "0123456789abcdef" for c in sha):
        return sha
    return None


def _arm_record_config_agreement(TR, root: Path, cfg: dict, arms, rids=None) -> str:
    """same if every arm record shares one canonical config sha; differ if they disagree; missing if any lacks one.
    A deleted beside record stands in via that named run's dev-seen marker only."""
    shas = []
    arm_list = list(arms)
    rid_list = list(rids) if rids is not None else [None] * len(arm_list)
    for arm, rid in zip(arm_list, rid_list):
        sha = _arm_record_config_sha(TR, root, cfg, str(arm), rid)
        if sha is None:
            return "missing"
        shas.append(sha)
    if shas and len(set(shas)) == 1:
        return "same"
    return "differ"


def failed_arm_run(TR, root, rid, arm, pin, cfg=None):
    """A used arm that ended without exit 0: (record, None) when it qualifies, else (None, a refusal). Read-only.
    cfg is optional and used only when prereg.json has no arm spec (read_arm_runs passes it)."""
    if not isinstance(pin, str) or arm not in ARMS:
        return None, f"--arm-runs: run {TR._n(rid)}: its prereg.json records no run5-arm of this arm and pin"
    if _direct_folder_problem(root, rid):
        return None, f"--arm-runs: run {TR._n(rid)}: the resolved folder is not directly inside the runs folder"
    folder = Path(root) / rid
    try:
        if folder.is_symlink() or not folder.is_dir():
            return None, f"--arm-runs: run {TR._n(rid)} cannot be read"
        final_exists = os.path.lexists(folder / "final.json")
    except OSError:
        return None, "the history cannot be read"
    pre, why = _read_json_evidence(folder / "prereg.json")
    if why:
        return None, "the history cannot be read"
    if not isinstance(pre, dict):
        return None, f"--arm-runs: run {TR._n(rid)}: its prereg.json is no object"
    if _record_mode(pre) != "run5-arm" or _record_arm(pre) != arm or _record_pin(pre) != pin:
        return None, f"--arm-runs: run {TR._n(rid)}: its prereg.json records no run5-arm of this arm and pin"
    final = None
    if final_exists:
        final, why = _read_json_evidence(folder / "final.json")
        if why or not isinstance(final, dict):
            return None, "the history cannot be read"
    recorded = _recorded_run_id(root, rid, final if isinstance(final, dict) else None)
    if not (isinstance(recorded, str) and recorded == rid):
        return None, f"--arm-runs: run {TR._n(rid)}: the typed id differs from the run's recorded id"
    completed, cwhy = _completed_arm_run(root, pin, arm)
    if cwhy:
        return None, cwhy
    if isinstance(completed, str) and completed != rid:
        return None, f"--arm-runs: run {TR._n(rid)} is not this arm's completed run on this held-out pin"
    done, why = _arm_record_for(TR, root, pin, arm, rid)
    if why == "the history cannot be read":
        return None, "the history cannot be read"
    if isinstance(why, str) and "is not this arm's completed run" in why:
        return None, why
    if not isinstance(done, dict):
        return None, "the named arm run has no completed-arm record for this config and data manifest"
    if not isinstance(done, dict) or done.get("run_id") != recorded:
        return None, f"--arm-runs: run {TR._n(rid)}: the typed id differs from the run's recorded id"
    if isinstance(final, dict):
        code = final.get("exit_code")
        if type(code) is not int or code == 0:
            return None, f"--arm-runs: run {TR._n(rid)}: it is not a --free-tier run5-arm run that ended with exit 0"
    elif not alive_lock_free(folder):
        return None, f"--arm-runs: run {TR._n(rid)} has not finished (it is still running, or its liveness cannot be told)"
    r5 = pre.get("run5") if isinstance(pre.get("run5"), dict) else {}
    spec = r5.get("spec") if isinstance(r5.get("spec"), dict) else pre.get("spec") if isinstance(pre.get("spec"), dict) else None
    if not isinstance(spec, dict):
        try:
            spec = arm_spec(cfg, arm) if isinstance(cfg, dict) else {"arm": arm}
        except (ValueError, KeyError, TypeError):
            spec = {"arm": arm}
    msha = done.get("data_manifest_sha256") if isinstance(done.get("data_manifest_sha256"), str) else None
    if not isinstance(msha, str):
        msha = r5.get("data_manifest_sha256") if isinstance(r5.get("data_manifest_sha256"), str) else pre.get("data_manifest_sha256")
    rec = {"run_id": recorded, "arm": arm, "spec": spec, "state": None, "sampler": None, "report": {}, "t_lofo": None, "failed": True}
    if isinstance(msha, str):
        rec["data_manifest_sha256"] = msha
    return rec, None


def _take_failed_arm(TR, root, rid, arm, pin, cfg):
    """(record, None) when the run is a failed arm, (None, not-finished line) when it is still running, else (None, None)."""
    frec, fwhy = failed_arm_run(TR, root, rid, arm, pin, cfg)
    if isinstance(fwhy, str) and "has not finished" in fwhy and "liveness cannot be told" in fwhy:
        return None, f"--arm-runs: run {TR._n(rid)} has not finished (it is still running, or its liveness cannot be told)"
    if frec is None:
        return None, None
    return frec, None


def read_arm_runs(TR, root: Path, spec: str, cfg: dict, config_sha: str, canon_sha: str | None = None) -> tuple[dict | None, str | None]:
    """The arm runs --arm-runs names (A=id,B=id,C=id; READ-ONLY): ({arm: record}, None) or (None, the one refusal). Every arm of run5.bakeoff_arms once,
    distinct runs, each a finished run5-arm run of its arm, all on one config (this run's), one code version, one data manifest, one C1 checkpoint and one
    held-out pin. The bake-off is keyed on each run's recorded id (state/final files, else the directory entry), never the typed text."""
    want = list(cfg["run5"]["bakeoff_arms"])
    pairs = [x.split("=", 1) for x in spec.split(",")] if spec else []
    if not pairs or any(len(p) != 2 or not p[1] for p in pairs):
        return None, "--arm-runs is a comma list of ARM=run-id"
    arms = [p[0] for p in pairs]
    if sorted(arms) != sorted(want) or len(set(arms)) != len(arms):
        return None, "--arm-runs names each arm of run5.bakeoff_arms exactly once (" + TR._n(",".join(want)) + ")"
    if len({p[1].casefold() for p in pairs}) != len(pairs):
        return None, "--arm-runs names a run twice"
    recs, basis = {}, []
    pin = _heldout_pin(cfg)
    for arm, rid in pairs:
        if _direct_folder_problem(root, rid):
            return None, f"--arm-runs: run {TR._n(rid)}: the resolved folder is not directly inside the runs folder"
        try:
            f, pre = _read_run(TR, root, rid)
        except (ValueError, RuntimeError, OSError) as exc:
            frec, refuse = _take_failed_arm(TR, root, rid, arm, pin, cfg)
            if refuse:
                return None, refuse
            if frec is None:
                return None, f"--arm-runs: run {TR._n(rid)} cannot be read ({TR._exc_text(exc, 120)})"
            try:
                pre = json.loads((Path(root) / rid / "prereg.json").read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeError):
                return None, f"--arm-runs: run {TR._n(rid)} cannot be read ({TR._exc_text(exc, 120)})"
            if not isinstance(pre, dict):
                return None, f"--arm-runs: run {TR._n(rid)} cannot be read ({TR._exc_text(exc, 120)})"
            basis.append(_same_basis(pre))
            recs[arm] = frec
            continue
        recorded = _recorded_run_id(root, rid, f)
        if not isinstance(recorded, str) or recorded != rid:
            return None, f"--arm-runs: run {TR._n(rid)}: the typed id differs from the run's recorded id"
        why = arm_run_problem(f, arm)
        if why is None and not isinstance(pre, dict):
            why = "its prereg.json is no object"
        if why:
            completed, cwhy = _completed_arm_run(root, pin, arm)
            if cwhy:
                return None, cwhy
            if isinstance(completed, str) and completed != rid:
                return None, f"--arm-runs: run {TR._n(rid)} is not this arm's completed run on this held-out pin"
            frec, refuse = _take_failed_arm(TR, root, rid, arm, pin, cfg)
            if refuse:
                return None, refuse
            if frec is None:
                return None, f"--arm-runs: run {TR._n(rid)}: {why}"
            basis.append(_same_basis(pre))
            recs[arm] = frec
            continue
        basis.append(_same_basis(pre))
        recs[arm] = {"run_id": recorded, **{k: f["run5"][k] for k in ("arm", "spec", "state", "sampler", "report", "t_lofo")}}
        got_sha = f["run5"].get("data_manifest_sha256")
        pre5 = pre.get("run5") if isinstance(pre.get("run5"), dict) else {}
        if not isinstance(got_sha, str):
            got_sha = pre5.get("data_manifest_sha256")
        if isinstance(got_sha, str):
            recs[arm]["data_manifest_sha256"] = got_sha
    agreement = _arm_record_config_agreement(TR, root, cfg, [p[0] for p in pairs], [p[1] for p in pairs])
    if agreement == "differ":
        return None, "--arm-runs: the arm runs do not share one config hash: they are not one bake-off"
    for key, what in (("config_sha256", "config hash"), ("code", "code version"), ("data", "data manifest"), ("c1_checkpoint", "C1 checkpoint"), ("heldout", "heldout_run5 pin")):
        if key == "config_sha256" and agreement == "same":
            continue
        if basis[0][key] in (None, (None, None)) or any(b[key] != basis[0][key] for b in basis):
            return None, f"--arm-runs: the arm runs do not share one {what}: they are not one bake-off"
    if agreement == "same" and isinstance(canon_sha, str):
        if _arm_record_config_sha(TR, root, cfg, pairs[0][0], pairs[0][1]) != canon_sha:
            return None, "--arm-runs: the arm runs were made with another config than this run's"
        config_sha = basis[0]["config_sha256"]
    if basis[0]["config_sha256"] != config_sha:
        return None, "--arm-runs: the arm runs were made with another config than this run's"
    return recs, None


def read_pick_run(TR, root: Path, rid: str) -> tuple[dict | None, str | None]:
    """The run5-pick run whose outcome was PLAN_B (READ-ONLY): its top arm's record, or the refusal."""
    try:
        f, pre = _read_run(TR, root, rid)
    except (ValueError, RuntimeError, OSError) as exc:
        return None, f"--pick-run: run {TR._n(rid)} cannot be read ({TR._exc_text(exc, 120)})"
    r = f.get("run5") if isinstance(f, dict) else None
    pk = r.get("pick") if isinstance(r, dict) else None
    if not (isinstance(f, dict) and f.get("exit_code") == 0 and f.get("mode") == "run5-pick" and f.get("free_tier") is True and isinstance(pk, dict)):
        return None, f"--pick-run: run {TR._n(rid)} is not a --free-tier run5-pick run that ended with exit 0"
    top = pk.get("top_rec")
    if pk.get("outcome") != "PLAN_B" or not (isinstance(top, dict) and isinstance(top.get("state"), str) and isinstance(top.get("spec"), dict)):
        return None, f"--pick-run: run {TR._n(rid)} did not end in PLAN_B (item 15): plan B runs only on that outcome"
    out = {"pick_run": rid, "top_rec": top, "decision": pk, "config_sha256": pre.get("config_sha256") if isinstance(pre, dict) else None,
           "data_manifest_sha256": pk.get("data_manifest_sha256"), "arm_runs": pk.get("arm_runs")}
    pre5 = pre.get("run5") if isinstance(pre, dict) and isinstance(pre.get("run5"), dict) else {}
    if not isinstance(out["data_manifest_sha256"], str):
        nested = pre5.get("pick") if isinstance(pre5.get("pick"), dict) else {}
        out["data_manifest_sha256"] = pre5.get("data_manifest_sha256") if isinstance(pre5.get("data_manifest_sha256"), str) else nested.get("data_manifest_sha256")
    if not isinstance(out.get("arm_runs"), dict) and isinstance(pre5.get("pick"), dict):
        out["arm_runs"] = pre5["pick"].get("arm_runs")
    if isinstance(out.get("arm_runs"), dict) and isinstance(out.get("data_manifest_sha256"), str) and isinstance(out.get("config_sha256"), str):
        out["bakeoff_key"] = bakeoff_key(out["arm_runs"], out["config_sha256"], out["data_manifest_sha256"])
    elif isinstance(pk.get("bakeoff_key"), str):
        out["bakeoff_key"] = pk["bakeoff_key"]
    elif isinstance(pre5.get("bakeoff_key"), str):
        out["bakeoff_key"] = pre5["bakeoff_key"]
    return out, None


def read_planb_run(TR, root: Path, rid: str) -> tuple[dict | None, str | None]:
    """The run5-planb run (READ-ONLY): its re-test of item 13, or the refusal."""
    try:
        f, pre = _read_run(TR, root, rid)
    except (ValueError, RuntimeError, OSError) as exc:
        return None, f"--planb-run: run {TR._n(rid)} cannot be read ({TR._exc_text(exc, 120)})"
    r = f.get("run5") if isinstance(f, dict) else None
    if not (isinstance(f, dict) and f.get("exit_code") == 0 and f.get("mode") == "run5-planb" and f.get("free_tier") is True and isinstance(r, dict)
            and isinstance(r.get("report"), dict) and isinstance(r.get("spec"), dict)):
        return None, f"--planb-run: run {TR._n(rid)} is not a --free-tier run5-planb run that ended with exit 0 with a Dev re-test"
    out = {"run_id": rid, **{k: r.get(k) for k in ("arm", "spec", "state", "sampler", "report", "t_lofo", "from_pick", "bakeoff_key", "data_manifest_sha256", "arm_runs")},
           "config_sha256": pre.get("config_sha256") if isinstance(pre, dict) else None}
    pre5 = pre.get("run5") if isinstance(pre, dict) and isinstance(pre.get("run5"), dict) else {}
    if not isinstance(out.get("bakeoff_key"), str) and isinstance(pre5.get("bakeoff_key"), str):
        out["bakeoff_key"] = pre5["bakeoff_key"]
    if not isinstance(out.get("data_manifest_sha256"), str) and isinstance(pre5.get("data_manifest_sha256"), str):
        out["data_manifest_sha256"] = pre5["data_manifest_sha256"]
    if not isinstance(out.get("arm_runs"), dict) and isinstance(pre5.get("arm_runs"), dict):
        out["arm_runs"] = pre5["arm_runs"]
    if not isinstance(out.get("arm_runs"), dict) and isinstance(pre5.get("pick"), dict) and isinstance(pre5["pick"].get("arm_runs"), dict):
        out["arm_runs"] = pre5["pick"]["arm_runs"]
    return out, None


_MANIFEST_ONCE: dict = {}


def _manifest_cache_begin() -> None:
    """Drop the invocation's manifest snapshot. The next read is the one read for that invocation."""
    _MANIFEST_ONCE.clear()


def _manifest_cache_key(data_dir):
    try:
        return os.path.realpath(Path(data_dir) / "manifest.json")
    except (OSError, TypeError, ValueError):
        return None


def _read_manifest_text(data_dir):
    try:
        p = Path(data_dir) / "manifest.json"
        if p.is_symlink() or not p.is_file():
            return None
        return p.read_text(encoding="utf-8")
    except (OSError, UnicodeError, TypeError, ValueError):
        return None


def _manifest_text_once(data_dir):
    """Manifest text for this invocation. The first read is reused, so a swap between check and load is not a second read."""
    key = _manifest_cache_key(data_dir)
    if key is None:
        return None
    if key in _MANIFEST_ONCE:
        return _MANIFEST_ONCE[key]
    text = _read_manifest_text(data_dir)
    _MANIFEST_ONCE[key] = text
    return text


def _content_sha_text(text) -> str | None:
    if not isinstance(text, str):
        return None
    try:
        obj = json.loads(text)
    except (ValueError, TypeError, UnicodeError):
        return None
    import hashlib
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _config_content_sha(path) -> str | None:
    """sha256 of the canonical JSON of a config file, or None when it cannot be read. Not the raw bytes."""
    try:
        p = Path(path)
        if p.is_symlink() or not p.is_file():
            return None
        return _content_sha_text(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, TypeError, ValueError):
        return None


def manifest_content_sha(data_dir) -> str | None:
    """sha256 of the canonical JSON of manifest.json, or None when it cannot be read. Not the raw bytes."""
    return _content_sha_text(_manifest_text_once(data_dir))


def _manifest_sha(data_dir) -> str | None:
    """Content sha of manifest.json, or None when it cannot be read. That sha is the arms' data manifest."""
    return manifest_content_sha(data_dir)


def _no_manifest_sha(data_dir) -> bool:
    """True when manifest.json's sha cannot be computed (missing, symlink or unreadable). The only such gate."""
    manifest_sha = _manifest_sha(data_dir)
    if manifest_sha is None:
        return True
    return False


def _manifest_mismatch(data_dir, recorded) -> str | None:
    """The refusal when the current data manifest sha is not the one the arm runs recorded, else None."""
    if not (isinstance(recorded, str) and len(recorded) == 64):
        return None
    if _manifest_sha(data_dir) != recorded:
        return "the data manifest is not the one the arm runs trained on"
    return None


def _different_manifest_shas(shas) -> str | None:
    """The refusal when arm runs recorded more than one manifest sha, else None."""
    if len(shas) > 1:
        return "the data manifest is not the one the arm runs trained on: the arm runs recorded different manifest shas"
    return None


def bakeoff_key(arm_runs: dict, config_sha: str, manifest_sha: str) -> str:
    """One bake-off: the set of arm runs, their config hash and the data manifest sha."""
    import hashlib
    arms = {str(a): arm_runs[a] for a in sorted(arm_runs, key=str)}
    payload = json.dumps({"arm_runs": arms, "config_sha256": config_sha, "data_manifest_sha256": manifest_sha}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def arm_done_path(root: Path, pin: str, arm: str) -> Path:
    """A completed arm's one-shot record, keyed on (held-out pin, arm) only. Config and manifest shas live in the record."""
    return Path(root).parent / f"c2_run5_arm_{arm}_{pin}.json"


def hold_alive_lock(run_dir) -> None:
    """Exclusive non-blocking liveness lock for this run folder. A hard kill never writes final.json; the lock tells that apart from a live run."""
    path = Path(run_dir) / ALIVE_LOCK
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise
    _ALIVE_HELD[os.path.realpath(run_dir)] = fd


def release_alive_lock(run_dir) -> None:
    """Drop the liveness lock. A no-op when run_dir is None or this process holds nothing for it."""
    if run_dir is None:
        return
    try:
        key = os.path.realpath(run_dir)
    except OSError:
        return
    fd = _ALIVE_HELD.pop(key, None)
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        pass


def alive_lock_free(run_dir) -> bool:
    """True only when the lock file is a regular file and a fresh fd can take LOCK_EX|LOCK_NB. Held, missing, symlink or any OSError is False."""
    try:
        key = os.path.realpath(run_dir)
    except OSError:
        return False
    if key in _ALIVE_HELD:
        return False
    path = Path(run_dir) / ALIVE_LOCK
    fd = None
    try:
        if path.is_symlink() or not path.is_file():
            return False
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    except OSError:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _ended_without_exit_0(folder: Path) -> bool:
    """True when the run ended without exit 0: final exit_code is an int other than 0, or final.json is absent and the liveness lock is free."""
    folder = Path(folder)
    final_path = folder / "final.json"
    try:
        if not os.path.lexists(folder) or Path(folder).is_symlink():
            return False
        exists = os.path.lexists(final_path)
    except OSError:
        return False
    if not exists:
        return alive_lock_free(folder)
    try:
        if final_path.is_symlink() or not final_path.is_file():
            return False
        final = json.loads(final_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return False
    if not isinstance(final, dict):
        return False
    code = final.get("exit_code")
    return type(code) is int and code != 0


def bakeoff_pick_path(root: Path, key: str) -> Path:
    """The first-round pick's one-shot record: one per bake-off, beside the runs folder."""
    return Path(root).parent / f"c2_run5_bakeoff_{key}.json"


def planb_bakeoff_path(root: Path, key: str) -> Path:
    """Plan B's one-shot record keyed on the bake-off (one pass, whatever pick run id it is given)."""
    return Path(root).parent / f"c2_run5_planb_bakeoff_{key}.json"


def bakeoff_retest_path(root: Path, key: str) -> Path:
    """The one re-test pick's record: one per bake-off."""
    return Path(root).parent / f"c2_run5_retest_{key}.json"


def _history_unreadable() -> str:
    return "the history cannot be read"


def pin_pick_path(root: Path, pin: str) -> Path:
    """First-round pick record: one per held-out pin, beside the runs folder."""
    return Path(root).parent / f"c2_run5_pin_pick_{pin}.json"


def pin_planb_path(root: Path, pin: str) -> Path:
    """Plan B record: one per held-out pin."""
    return Path(root).parent / f"c2_run5_pin_planb_{pin}.json"


def pin_retest_path(root: Path, pin: str) -> Path:
    """Re-test record: one per held-out pin."""
    return Path(root).parent / f"c2_run5_pin_retest_{pin}.json"


def pin_retired_path(root: Path, pin: str) -> Path:
    """Retirement record: one per held-out pin, beside the runs folder. Deleting other records does not reopen the pin."""
    return Path(root).parent / f"c2_run5_pin_{pin}_retired.json"


def _named_run_ended_without_exit_0(root: Path, rid) -> bool:
    if not isinstance(rid, str) or not rid or rid != Path(rid).name or rid in (".", ".."):
        return False
    return _ended_without_exit_0(Path(root) / rid)


def _retirement_from_markers(root: Path, pin: str) -> str | None:
    """Decision markers of this pin after the beside checks. Same folder walk as the history scan.
    WINNER or STOP retires the pin. A PLAN_B pick or plan-B pass that ended without exit 0 retires it. Exit 0 leaves the chain open."""
    names, root_real, why = _history_names(root)
    if why:
        return "the history cannot be read"
    root = Path(root)
    for name in names:
        entry = root / name
        why_link = _linked_run_folder_problem(entry)
        if why_link:
            return "the history cannot be read"
        try:
            if not entry.is_dir():
                continue
            if os.path.dirname(os.path.realpath(entry)) != root_real:
                continue
        except OSError:
            return "the history cannot be read"
        obj, why = _read_json_evidence(_decision_marker_path(entry))
        if why:
            return "the history cannot be read"
        if obj is None:
            continue
        if not _decision_marker_ok(obj):
            return "the history cannot be read"
        if obj.get("heldout_sha256") != pin:
            continue
        outcome, kind = obj.get("outcome"), obj.get("kind")
        if outcome in ("WINNER", "STOP"):
            return "its pick decided"
        if kind == "pick" and outcome == "PLAN_B" and _ended_without_exit_0(entry):
            return "its PLAN_B pick crashed"
        if kind == "planb" and _ended_without_exit_0(entry):
            return "its plan-B pass crashed"
    return None


def pin_retirement(TR, root, pin) -> str | None:
    """Why this held-out pin is retired, else None. Read-only. Fixed words only."""
    if not isinstance(pin, str) or not pin:
        return None
    root = Path(root)
    try:
        if os.path.lexists(pin_retired_path(root, pin)):
            return "its retirement record is beside the runs folder"
        if os.path.lexists(TR.heldout_read_path(root, pin)):
            return "heldout_run5 was read once"
    except OSError:
        return "the history cannot be read"
    pick, why = _load_decision(pin_pick_path(root, pin))
    if why:
        return "the history cannot be read"
    planb, why = _load_decision(pin_planb_path(root, pin))
    if why:
        return "the history cannot be read"
    retest, why = _load_decision(pin_retest_path(root, pin))
    if why:
        return "the history cannot be read"
    if isinstance(pick, dict) and pick.get("outcome") != "PLAN_B":
        return "its pick decided"
    if isinstance(retest, dict) and retest.get("outcome") != "PLAN_B":
        return "its pick decided"
    if isinstance(pick, dict) and pick.get("outcome") == "PLAN_B" and _named_run_ended_without_exit_0(root, pick.get("run_id")):
        return "its PLAN_B pick crashed"
    if isinstance(planb, dict) and _named_run_ended_without_exit_0(root, planb.get("planb_run")):
        return "its plan-B pass crashed"
    return _retirement_from_markers(root, pin)


def _pin_retired_refusal(TR, root, pin) -> str | None:
    """The start-check refusal for a retired pin, or None. One fixed literal per reason."""
    if not isinstance(pin, str) or not pin:
        return None
    why = pin_retirement(TR, root, pin)
    if why == "its retirement record is beside the runs folder":
        return "this held-out pin is retired (its retirement record is beside the runs folder): no run-5 run uses it again; the next run needs a fresh held-out pin"
    if why == "heldout_run5 was read once":
        return "this held-out pin is retired (heldout_run5 was read once): no run-5 run uses it again; the next run needs a fresh held-out pin"
    if why == "its pick decided":
        return "this held-out pin is retired (its pick decided): no run-5 run uses it again; the next run needs a fresh held-out pin"
    if why == "its PLAN_B pick crashed":
        return "this held-out pin is retired (its PLAN_B pick crashed): no run-5 run uses it again; the next run needs a fresh held-out pin"
    if why == "its plan-B pass crashed":
        return "this held-out pin is retired (its plan-B pass crashed): no run-5 run uses it again; the next run needs a fresh held-out pin"
    if why == "the history cannot be read":
        return "the history cannot be read"
    return None


def _beside_names_failed_run(root, pin, arm) -> bool:
    """True when the beside record names a run that ended without exit 0."""
    path = arm_done_path(root, pin, arm)
    try:
        if path.is_symlink() or not path.is_file():
            return False
        done = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return False
    rid = done.get("run_id") if isinstance(done, dict) else None
    return _named_run_ended_without_exit_0(root, rid)


def _load_decision(path: Path):
    """(record, None) if the decision file is absent or valid JSON; (None, refusal) if it cannot be read."""
    path = Path(path)
    try:
        if not os.path.lexists(path):
            return None, None
        if path.is_symlink() or not path.is_file():
            return None, _history_unreadable()
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None, _history_unreadable()
    if not isinstance(rec, dict):
        return None, _history_unreadable()
    return rec, None


def _pin_chain_problem(root: Path, pin: str, kind: str) -> str | None:
    """One decision chain per held-out pin. None when this step may run."""
    pick, why = _load_decision(pin_pick_path(root, pin))
    if why:
        return why
    planb, why = _load_decision(pin_planb_path(root, pin))
    if why:
        return why
    retest, why = _load_decision(pin_retest_path(root, pin))
    if why:
        return why
    if kind == "pick":
        if pick is not None or planb is not None or retest is not None:
            return "a first-round pick already ran for this held-out pin"
        return None
    if (isinstance(pick, dict) and pick.get("outcome") == "STOP") or (isinstance(retest, dict) and retest.get("outcome") == "STOP"):
        return "after a STOP nothing further runs on this held-out pin"
    if kind == "planb":
        if planb is not None:
            return "plan B already ran once for this held-out pin"
        if not (isinstance(pick, dict) and pick.get("outcome") == "PLAN_B"):
            return "plan B runs only after this held-out pin's first-round pick ended PLAN_B"
        return None
    if retest is not None:
        return "a re-test already ran for this held-out pin"
    if planb is None:
        return "the re-test runs only after this held-out pin's plan B"
    return None


def _named_first_pick_problem(root: Path, pin, named) -> str | None:
    """Plan B and the re-test must name the run recorded in this pin's first-pick record."""
    if not isinstance(pin, str) or not pin:
        return "plan B and the re-test name a run other than this held-out pin's first pick"
    rec, why = _load_decision(pin_pick_path(root, pin))
    if why:
        return why
    if not (isinstance(rec, dict) and rec.get("run_id") == named):
        return "plan B and the re-test name a run other than this held-out pin's first pick"
    return None


def _named_planb_run_problem(root: Path, pin, planb_run) -> str | None:
    """The re-test must be the planb_run named in this pin's plan-B record, not only its from_pick."""
    if not isinstance(pin, str) or not pin:
        return "the re-test names a plan-B run other than this held-out pin's plan B"
    rec, why = _load_decision(pin_planb_path(root, pin))
    if why:
        return why
    if not (isinstance(rec, dict) and isinstance(rec.get("planb_run"), str) and rec.get("planb_run") == planb_run):
        return "the re-test names a plan-B run other than this held-out pin's plan B"
    return None


def _planb_pick_record(root: Path, key) -> bool:
    """True when this bake-off's first-round pick record exists and its outcome is PLAN_B."""
    if not isinstance(key, str) or not key:
        return False
    path = bakeoff_pick_path(root, key)
    if not os.path.lexists(path):
        return False
    try:
        rec = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(rec, dict) and rec.get("outcome") == "PLAN_B"


def _dev_seen_marker_path(run_dir: Path) -> Path:
    return Path(run_dir) / "run5_dev_seen.json"


def _decision_marker_path(run_dir: Path) -> Path:
    return Path(run_dir) / "run5_decision.json"


def atomic_write_text(path, text) -> None:
    """Write text onto path atomically. A temp file in the same folder is written, flushed and fsynced, then os.replace'd onto path. The temp is removed if anything fails before the replace."""
    path = Path(path)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_once(path: Path, body: dict) -> None:
    """One shot: full bytes to a temp file in the same folder, fsynced, linked onto path (fails if it exists), then the temp is removed."""
    path = Path(path)
    text = json.dumps(body)
    tmp = path.with_name("." + path.name + "." + str(os.getpid()) + "." + str(time.time_ns()) + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    tmp.write_text(text, encoding="utf-8")
    fd = os.open(tmp, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.link(tmp, path)
    finally:
        os.unlink(tmp)


def _write_dev_seen_marker(run_dir: Path, body: dict) -> None:
    """Dev-was-shown, inside this run folder, before any Dev output. One shot: full bytes to a temp file in this folder, linked to the marker name (fails if it exists), then the temp is removed."""
    _write_once(_dev_seen_marker_path(run_dir), body)


def _decision_marker_ok(obj) -> bool:
    return (isinstance(obj, dict) and obj.get("kind") in ("pick", "planb", "retest")
            and _hex_pin(obj.get("heldout_sha256")) is not None and isinstance(obj.get("outcome"), str))


def _load_decision_marker(run_dir: Path):
    """The decision marker when it is present and well formed, else None. Unreadable or malformed is _run_history_problem's refusal."""
    obj, why = _read_json_evidence(_decision_marker_path(run_dir))
    if why or not _decision_marker_ok(obj):
        return None
    return obj


def _drop_refused_winner(ctx, pin, arm) -> None:
    """Undo this run's win after the marker re-scan refuses. Order: this run's run5_dev_seen.json, then the beside arm record.
    The beside record is unlinked only when it is a regular file whose run_id is this run's. A record naming another run is left in place.
    FileNotFoundError is ignored. Any other OSError leaves the beside record and the caller still raises the refusal.
    A crash in the middle of this cleanup leaves the run counted used and failed (conservative; rule 2 makes it harmless; K2 keeps it from displacing a real completed run)."""
    try:
        os.unlink(_dev_seen_marker_path(ctx.run_dir))
    except OSError:
        pass
    path = arm_done_path(ctx.run_dir.parent, pin, arm)
    try:
        if path.is_symlink() or not path.is_file():
            return
        done = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except OSError:
        return
    except (ValueError, UnicodeError):
        return
    rid = ctx.state.get("run_id") if isinstance(ctx.state, dict) else None
    if not (isinstance(done, dict) and isinstance(rid, str) and rid and done.get("run_id") == rid):
        return
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except OSError:
        return


def _record_dev_shown(TR, ctx, spec: dict) -> None:
    """The arm's one-shot beside record is the arbiter, before any Dev row, score or event is persisted.
    Exactly one racer wins the exclusive link. Then this run's dev-seen marker, then a re-scan of other folders' dev-seen markers only.
    A refusal discards this run's Dev results: the caller does not persist them. A re-scan refusal first unlinks this run's marker and, if it names this run, the beside record.
    A crash in the middle of this cleanup leaves the run counted used and failed (conservative; rule 2 makes it harmless; K2 keeps it from displacing a real completed run)."""
    rec = ctx.state["run5"]["rec"]
    sha, msha = rec.get("config_sha256"), rec.get("data_manifest_sha256")
    pin = _heldout_pin(ctx.cfg)
    if not (isinstance(pin, str) and pin and isinstance(sha, str) and sha and isinstance(msha, str) and msha):
        return
    body = {"arm": spec["arm"], "run_id": ctx.state.get("run_id"), "config_sha256": sha,
            "data_manifest_sha256": msha, "heldout_sha256": pin, "dev_seen": True}
    path = arm_done_path(ctx.run_dir.parent, pin, spec["arm"])
    try:
        TR.write_heldout_read(path, body)
    except FileExistsError:
        raise RuntimeError("another run of this arm showed its Dev results first: this run's Dev results were discarded unseen") from None
    _write_dev_seen_marker(ctx.run_dir, body)
    raced = _marker_scan_problem(ctx.run_dir.parent, pin, spec["arm"], ctx.run_dir)
    if raced:
        _drop_refused_winner(ctx, pin, spec["arm"])
        if raced == "the history cannot be read":
            raise RuntimeError("the history cannot be read")
        raise RuntimeError("this arm was already used on this held-out pin (an earlier run of it showed its Dev results or finished): it does not run again; run5-pick counts a used arm that crashed as failed")


def _write_pin_step_record(TR, ctx, pk: dict) -> None:
    """The exclusive beside pin record, the arbiter, written before the decision marker and every other record of this step.
    A loser hits FileExistsError here and has linked nothing. No pin: no pin record, as today.
    A crash between this record and the marker leaves the beside pin record as the evidence (pin_retirement's beside checks already cover it); only that crash plus deleting that record loses the evidence (accepted double fault)."""
    pin = _heldout_pin(ctx.cfg)
    if not pin:
        return
    key = pk.get("bakeoff_key")
    parent = ctx.run_dir.parent
    if "arm_runs" in pk:
        TR.write_heldout_read(pin_pick_path(parent, pin),
                              {"heldout_sha256": pin, "outcome": pk.get("outcome"), "run_id": ctx.state.get("run_id"),
                               "arm_runs": pk.get("arm_runs"), "bakeoff_key": key, "data_manifest_sha256": pk.get("data_manifest_sha256")})
        return
    if "planb_run" in pk:
        TR.write_heldout_read(pin_retest_path(parent, pin),
                              {"heldout_sha256": pin, "outcome": pk.get("outcome"), "run_id": ctx.state.get("run_id"),
                               "planb_run": pk.get("planb_run"), "bakeoff_key": key})


def _link_pick_marker(ctx, pk, pin) -> None:
    """Decision marker for a pick or re-test, linked after the pin record is won. No pin: return at once."""
    if not pin:
        return
    _write_once(_decision_marker_path(ctx.run_dir),
                {"kind": "retest" if "planb_run" in pk else "pick", "heldout_sha256": pin, "outcome": pk["outcome"],
                 "run_id": ctx.state.get("run_id"), "bakeoff_key": pk.get("bakeoff_key")})


def _commit_pick_records(TR, ctx, pk, pin) -> None:
    """Pin pick/retest record first, then the decision marker, then the bake-off record.
    A loser hits FileExistsError on the pin record and has linked nothing. No pin: no pin record and no marker.
    A crash between the pin record and the marker leaves the beside pin record as the evidence (pin_retirement's beside checks already cover it); only that crash plus deleting that record loses the evidence (accepted double fault)."""
    _write_pin_step_record(TR, ctx, pk)
    _link_pick_marker(ctx, pk, pin)
    _write_pick_record(TR, ctx, pk)


def _write_pick_record(TR, ctx, pk: dict) -> None:
    """The bake-off record, written after the pin record and the decision marker, before the outcome is printed.
    The pin record is the decision gate; the bake-off record is additional.
    A crash between the pin record and the marker leaves the beside pin record as the evidence (pin_retirement's beside checks already cover it); only that crash plus deleting that record loses the evidence (accepted double fault)."""
    key = pk.get("bakeoff_key")
    parent = ctx.run_dir.parent
    if "arm_runs" in pk:
        if isinstance(key, str) and key:
            TR.write_heldout_read(bakeoff_pick_path(parent, key),
                                  {"bakeoff_key": key, "outcome": pk.get("outcome"), "run_id": ctx.state.get("run_id"), "arm_runs": pk.get("arm_runs"),
                                   "data_manifest_sha256": pk.get("data_manifest_sha256")})
        return
    if "planb_run" in pk:
        if isinstance(key, str) and key:
            TR.write_heldout_read(bakeoff_retest_path(parent, key),
                                  {"bakeoff_key": key, "outcome": pk.get("outcome"), "run_id": ctx.state.get("run_id"), "planb_run": pk.get("planb_run")})


def planb_record_path(root: Path, pick_run: str) -> Path:
    """Plan B's one-shot record (item 15: ONE pass): beside the runs folder, one per PLAN_B pick."""
    return Path(root).parent / f"c2_run5_planb_{pick_run.casefold()}.json"


def winner_rec(rec: dict, source: str) -> dict:
    return {"source": source, "run_id": rec["run_id"], "arm": rec.get("arm"), "sampler": rec["sampler"], "state": rec.get("state"),
            "format": rec["spec"]["format"], "method": rec["spec"]["method"], "t_lofo": rec["t_lofo"]}


def pick_from_arms(recs: dict, cfg: dict) -> dict:
    """The pick of `run5-pick --arm-runs` (items 13-15 recomputed from the recorded Dev numbers with this config's thresholds, never the runs' own flags)."""
    failed = sorted(a for a, r in recs.items() if r.get("failed") is True)
    d = decide({a: r["report"] for a, r in recs.items()}, cfg)
    if d.get("winner") in failed or (d.get("outcome") == "PLAN_B" and d.get("top") in failed):
        d = {"outcome": "STOP", "winner": None, "top": None, "gates": d["gates"], "S": d["S"]}
    out = {"outcome": d["outcome"], "gates": d["gates"], "S": d["S"], "arm_runs": {a: r["run_id"] for a, r in recs.items()},
           "failed_arms": failed}
    if d["outcome"] == "WINNER":
        out.update(winner=d["winner"], winner_rec=winner_rec(recs[d["winner"]], "arm"), t_lofo=recs[d["winner"]]["t_lofo"])
    elif d["outcome"] == "PLAN_B":
        top = recs[d["top"]]
        out.update(top=d["top"], top_rec={"run_id": top["run_id"], "arm": d["top"], "state": top["state"], "sampler": top["sampler"], "spec": top["spec"]})
    else:
        out.update(top=d["top"])
    out["reads_heldout"] = out["outcome"] == "WINNER"
    return out


def pick_from_planb(rec: dict, cfg: dict) -> dict:
    """The pick of `run5-pick --planb-run` (item 15's single re-test): the plan-B checkpoint wins if it clears item 13, else STOP."""
    gate = dev_gate(rec["report"], cfg)
    out = {"outcome": "WINNER" if gate["all_pass"] else "STOP", "gates": {"planb": gate}, "planb_run": rec["run_id"]}
    if gate["all_pass"]:
        out.update(winner="planb", winner_rec=winner_rec(rec, "planb"), t_lofo=rec["t_lofo"])
    out["reads_heldout"] = out["outcome"] == "WINNER"
    return out


# ------------------------------------------------------------------------------------------------ the CLI pieces c2_train calls

def arg_problems(args) -> list[str]:
    """The run-5 flags: every run-5 mode is --free-tier only (never --paid, never a dry run); --arm with run5-arm alone; run5-pick takes --arm-runs or
    --planb-run; run5-planb takes --pick-run."""
    _manifest_cache_begin()
    out, mode = [], args.mode
    arm, arm_runs, pick, planb = (getattr(args, k, None) for k in ("arm", "arm_runs", "pick_run", "planb_run"))
    if mode not in RUN5_MODES:
        if arm is not None or arm_runs is not None or pick is not None or planb is not None:
            out.append("--arm, --arm-runs, --pick-run and --planb-run are for the run-5 modes")
        return out
    if args.paid:
        out.append("the run-5 modes are free-tier only: --paid is refused (a paid run needs the owner's yes and another ticket)")
    if not getattr(args, "free_tier", False):
        out.append("the run-5 modes are --free-tier runs (they book nothing): a dry run is refused")
    if (mode == "run5-arm") != (arm is not None):
        out.append("--arm A|B|C goes with --mode run5-arm, and only with it")
    if mode == "run5-pick" and (arm_runs is None) == (planb is None):
        out.append("--mode run5-pick takes --arm-runs A=id,B=id,C=id or --planb-run id: one of them")
    if mode != "run5-pick" and (arm_runs is not None or planb is not None):
        out.append("--arm-runs and --planb-run are for --mode run5-pick")
    if (mode == "run5-planb") != (pick is not None):
        out.append("--pick-run goes with --mode run5-planb, and only with it")
    for flag, v in (("--stage1-state", args.stage1_state), ("--stage1-sampler", args.stage1_sampler), ("--seed-runs", getattr(args, "seed_runs", None)),
                    ("--heldout-seed-run", getattr(args, "heldout_seed_run", None)), ("--pilot-winner", getattr(args, "pilot_winner", None)),
                    ("--lr-rl", getattr(args, "lr_rl", None)), ("--rl-steps", getattr(args, "rl_steps", None))):
        if v is not None:
            out.append(flag + " is not a run-5 flag")
    if getattr(args, "defer_heldout", False):
        out.append("--defer-heldout is not a run-5 flag")
    data_dir = getattr(args, "data_dir", None)
    if isinstance(data_dir, (str, Path)) and Path(data_dir).is_absolute() and Path(data_dir).is_dir() and _no_manifest_sha(data_dir):
        out.append("the data manifest sha cannot be computed (missing, symlink or unreadable): no run-5 run starts")
    return out


def _c1_adapter_rank() -> int:
    """C1_ADAPTER["rank"] from the already-loaded c1_train (the same module this file reaches as TR.c1), else the sibling file."""
    import sys
    want = Path(__file__).resolve().with_name("c1_train.py")
    for mod in list(sys.modules.values()):
        try:
            adapter = getattr(mod, "C1_ADAPTER", None)
            mf = getattr(mod, "__file__", None)
            same = bool(mf) and Path(mf).resolve() == want
        except (OSError, TypeError, ValueError):
            continue
        if isinstance(adapter, dict) and isinstance(adapter.get("rank"), int) and (same or hasattr(mod, "SLICE_B")):
            return adapter["rank"]
    import importlib.util
    spec = importlib.util.spec_from_file_location("_c2_run5_c1_adapter", want)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.C1_ADAPTER["rank"]


def config_problem(cfg: dict) -> str | None:
    """Why the config's run5 section breaks run 5's own rules (beside the types and ranges c2_train checks), else None."""
    r5 = cfg["run5"]
    if any(r5["arms"][a]["format"] not in FORMATS for a in ARMS):
        return "run5.arms format must be bare or trace"
    if r5["calibration"]["arm_a_method"] not in ("logprobs", "votes"):
        return "run5.calibration.arm_a_method must be logprobs or votes"
    if any(r5["arms"][a]["rank_mult"] != 1 for a in ARMS):          # (RUN5_DESIGN.md, Lead amendment 2026-12-09: every arm trains from the C1 state)
        return "run5.arms rank_mult must be 1: every arm trains from the C1 state, and a from-state client keeps the state's own LoRA rank (Lead amendment)"
    if any(r5["arms"][a]["all_linear"] is not False for a in ARMS):
        return "run5.arms all_linear must be false: a from-state client keeps the state's own LoRA modules (Lead amendment)"
    if r5["run4_lora_rank"] != _c1_adapter_rank():
        return "run5.run4_lora_rank must be the C1 adapter rank: a from-state client keeps the state's own LoRA rank"
    if not (r5["bakeoff_arms"] and len(set(r5["bakeoff_arms"])) == len(r5["bakeoff_arms"]) and set(r5["bakeoff_arms"]) <= set(ARMS)):
        return "run5.bakeoff_arms must be distinct arms of A, B, C"
    w = r5["wsd"]
    if not (w["warmup_frac"] + w["cooldown_frac"] < 1 and 0 < w["floor_mult"] <= 1):
        return "run5.wsd: warmup and cooldown together under 1, floor_mult in (0, 1]"
    if not (r5["calibration"]["t_min"] < 1 < r5["calibration"]["t_max"] and r5["calibration"]["vote_alpha"] > 0 and r5["calibration"]["vote_eps"] > 0):
        return "run5.calibration: t_min < 1 < t_max, vote_alpha and vote_eps above 0"
    if any(r5["arms"][a]["peak_lr"] <= 0 for a in ARMS) or not 0 < r5["planb"]["lr_mult"] <= 1:
        return "run5: every peak_lr above 0 and planb.lr_mult in (0, 1]"
    c = r5["caps_usd"]
    if Decimal(repr(float(c["arm"]))) + Decimal(repr(float(c["unmetered_reserve"]))) >= Decimal(repr(float(c["total"]))):
        return "run5.caps_usd: arm + unmetered_reserve must stay under total"
    return None


def run5_cfg(cfg: dict) -> dict:
    """The config a run-5 run uses: the committed one with its caps from run5.caps_usd (the whole run on the stage1 meter; the RL and control arms at 0)."""
    out = json.loads(json.dumps(cfg))
    c = cfg["run5"]["caps_usd"]
    out["caps_usd"].update(total=c["total"], stage1_sft=c["arm"], rl_arm=0.0, control_arm=0.0, unmetered_reserve=c["unmetered_reserve"])
    return out


def _recorded_bakeoff(run_dir: Path) -> tuple[str | None, str | None]:
    """(kind, bakeoff_key) from this folder's decision marker only, else (None, None). No marker, no decision."""
    marker = _load_decision_marker(run_dir)
    key = marker.get("bakeoff_key") if isinstance(marker, dict) else None
    if not isinstance(marker, dict) or not isinstance(key, str) or not key:
        return None, None
    return marker["kind"], key


def _run_history_problem(run_dir: Path) -> str | None:
    """Refusal when a run folder that could hold a pick, plan-B or re-test record cannot be read or parsed.
    A decision marker that is present but unreadable or malformed is the same refusal."""
    for name in ("final.json", "prereg.json"):
        path = Path(run_dir) / name
        try:
            if path.is_symlink():
                return _history_unreadable()
            if not os.path.lexists(path):
                continue
            if not path.is_file():
                return _history_unreadable()
            json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            return _history_unreadable()
    obj, why = _read_json_evidence(_decision_marker_path(run_dir))
    if why or (obj is not None and not _decision_marker_ok(obj)):
        return _history_unreadable()
    return None


def _linked_run_folder_problem(entry) -> str | None:
    """A symlinked run folder is refused, never skipped. None when the entry is not a symlink."""
    try:
        history_link = bool(Path(entry).is_symlink())
    except OSError:
        return _history_unreadable()
    if history_link:
        return _history_unreadable()
    return None


def _history_names(root: Path) -> tuple:
    """(names, root_real, None) or (None, None, a refusal).
    A runs folder that does not exist (not os.path.lexists) is an empty history: no earlier runs.
    A symlink, a non-folder, or a folder that exists but cannot be listed is refused."""
    root = Path(root)
    try:
        if not os.path.lexists(root):
            return [], None, None
        if root.is_symlink() or not root.is_dir():
            return None, None, _history_unreadable()
        return os.listdir(root), os.path.realpath(root), None
    except OSError:
        return None, None, _history_unreadable()


def _history_scan_problem(root: Path) -> str | None:
    """None when the runs folder and every direct run folder can be listed, read and parsed. Else a refusal.
    A runs folder that does not exist is an empty history."""
    names, root_real, why = _history_names(root)
    if why:
        return why
    root = Path(root)
    for name in names:
        entry = root / name
        why_link = _linked_run_folder_problem(entry)
        if why_link:
            return why_link
        try:
            if not entry.is_dir():
                continue
            if os.path.dirname(os.path.realpath(entry)) != root_real:
                continue
        except OSError:
            return _history_unreadable()
        why = _run_history_problem(entry)
        if why:
            return why
    return None


def _earlier_same_bakeoff(root: Path, key: str, kind: str):
    """A refusal when history cannot be read, or a run folder already recorded this bake-off key for this kind.
    False when history is readable and no such run exists."""
    if not isinstance(key, str) or not key:
        return False
    why = _history_scan_problem(root)
    if why:
        return why
    names, root_real, why = _history_names(root)
    if why:
        return why
    root = Path(root)
    for name in names:
        entry = root / name
        why_link = _linked_run_folder_problem(entry)
        if why_link:
            return why_link
        try:
            if not entry.is_dir():
                continue
            if os.path.dirname(os.path.realpath(entry)) != root_real:
                continue
        except OSError:
            return _history_unreadable()
        got_kind, got_key = _recorded_bakeoff(entry)
        if got_kind == kind and got_key == key:
            if kind == "planb":
                return "an earlier plan-B run for this bake-off already exists: deleting the one-shot record does not reopen it"
            if kind == "retest":
                return "an earlier re-test run for this bake-off already exists: deleting the one-shot record does not reopen it"
            return "an earlier pick for this bake-off already exists: deleting the one-shot record does not reopen it"
    return False


def _recorded_pin_decision(run_dir: Path):
    """(kind, pin) when this folder's decision marker records a pick, plan B or re-test, else (None, None). No marker, no decision."""
    marker = _load_decision_marker(run_dir)
    if marker is None:
        return None, None
    return marker["kind"], marker["heldout_sha256"]


def _recorded_outcome(run_dir: Path) -> str | None:
    marker = _load_decision_marker(run_dir)
    outcome = marker.get("outcome") if isinstance(marker, dict) else None
    if not isinstance(outcome, str):
        return None
    return outcome


def _history_pin_blocks(kind, got_kind, entry) -> bool:
    """True when a history decision of got_kind blocks this start kind on the same pin."""
    if got_kind not in ("pick", "planb", "retest"):
        return False
    if kind in ("arm", "pick"):
        return True
    if kind == "planb":
        return got_kind in ("planb", "retest") or _recorded_outcome(entry) == "STOP"
    if kind == "retest":
        return got_kind == "retest" or _recorded_outcome(entry) == "STOP"
    return False


def _history_pin_problem(root: Path, pin, kind) -> str | None:
    """Refusal when a run folder still records a decision for this pin. None when history has no such chain."""
    if not isinstance(pin, str) or not pin:
        return None
    why = _history_scan_problem(root)
    if why:
        return why
    names, root_real, why = _history_names(root)
    if why:
        return why
    root = Path(root)
    for name in names:
        entry = root / name
        why_link = _linked_run_folder_problem(entry)
        if why_link:
            return why_link
        try:
            if not entry.is_dir():
                continue
            if os.path.dirname(os.path.realpath(entry)) != root_real:
                continue
        except OSError:
            return _history_unreadable()
        got_kind, got_pin = _recorded_pin_decision(entry)
        if got_pin == pin and _history_pin_blocks(kind, got_kind, entry):
            return "an earlier decision for this held-out pin already exists: deleting the pin records does not reopen it"
    return None


def _hex_pin(value) -> str | None:
    if isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value):
        return value
    return None


def _record_pin(obj) -> str | None:
    if not isinstance(obj, dict):
        return None
    pin = _hex_pin(obj.get("heldout_sha256"))
    if pin:
        return pin
    r5 = obj.get("run5") if isinstance(obj.get("run5"), dict) else None
    if isinstance(r5, dict):
        pin = _hex_pin(r5.get("heldout_sha256"))
        if pin:
            return pin
        held = r5.get("heldout")
        if isinstance(held, dict):
            pin = _hex_pin(held.get("sha256"))
            if pin:
                return pin
    held = obj.get("heldout")
    if isinstance(held, dict):
        return _hex_pin(held.get("sha256"))
    return None


def _record_arm(obj) -> str | None:
    if not isinstance(obj, dict):
        return None
    if obj.get("arm") in ARMS:
        return obj["arm"]
    r5 = obj.get("run5") if isinstance(obj.get("run5"), dict) else None
    if isinstance(r5, dict) and r5.get("arm") in ARMS:
        return r5["arm"]
    return None


def _record_mode(obj) -> str | None:
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("mode"), str):
        return obj["mode"]
    r5 = obj.get("run5") if isinstance(obj.get("run5"), dict) else None
    if isinstance(r5, dict) and isinstance(r5.get("mode"), str):
        return r5["mode"]
    return None


def _read_json_evidence(path: Path):
    """(obj, None) when absent or a JSON object; (None, refusal) when unreadable or not an object."""
    path = Path(path)
    try:
        if not os.path.lexists(path):
            return None, None
        if os.path.islink(path) or not path.is_file():
            return None, _history_unreadable()
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None, _history_unreadable()
    if obj is None:
        return None, None
    if not isinstance(obj, dict):
        return None, _history_unreadable()
    return obj, None


def _arm_folder_blocks(entry: Path, pin: str, arm: str) -> str | None:
    """Refusal when this folder records a run5-arm of pin and arm that finished (exit 0) or reached Dev. Else None.
    Match the recorded pin and arm, never the folder name. A nonzero-exit final.json without the dev-seen marker does not block."""
    marker, why = _read_json_evidence(_dev_seen_marker_path(entry))
    if why:
        return why
    final_path = Path(entry) / "final.json"
    try:
        final_exists = os.path.lexists(final_path)
    except OSError:
        return _history_unreadable()
    final, why = _read_json_evidence(final_path) if final_exists else (None, None)
    if why:
        return why
    if final_exists and not isinstance(final, dict):
        return _history_unreadable()
    pre, why = _read_json_evidence(Path(entry) / "prereg.json")
    if why:
        return why
    if marker is not None and (marker.get("dev_seen") is not True or _record_arm(marker) is None or _record_pin(marker) is None):
        return _history_unreadable()
    pins = [p for p in (_record_pin(marker), _record_pin(final), _record_pin(pre)) if p]
    arms = [a for a in (_record_arm(marker), _record_arm(final), _record_arm(pre)) if a]
    modes = [m for m in (_record_mode(final), _record_mode(pre)) if m]
    if pins and any(p != pins[0] for p in pins):
        return _history_unreadable()
    if arms and any(a != arms[0] for a in arms):
        return _history_unreadable()
    recorded_pin = pins[0] if pins else None
    recorded_arm = arms[0] if arms else None
    mode = next((m for m in modes if m in RUN5_MODES), None)
    marker_hit = bool(marker is not None and marker.get("dev_seen") is True and _record_pin(marker) == pin and _record_arm(marker) == arm)
    completed = (isinstance(final, dict) and final.get("exit_code") == 0 and mode == "run5-arm"
                 and recorded_pin == pin and recorded_arm == arm)
    if marker_hit or completed:
        return "this arm was already used on this held-out pin (an earlier run of it showed its Dev results or finished): it does not run again; run5-pick counts a used arm that crashed as failed"
    return None


def _prior_arm_run_problem(root: Path, pin: str, arm: str) -> str | None:
    """Arm start: a same-pin same-arm folder blocks on the dev-seen marker or a final.json exit 0.
    A nonzero-exit final.json without that marker does not block. Unreadable or malformed evidence refuses.
    The dev-shown re-scan is _marker_scan_problem, which still excludes the racer by resolved path."""
    if not (_hex_pin(pin) and arm in ARMS):
        return None
    names, root_real, why = _history_names(root)
    if why:
        return why
    root = Path(root)
    for name in names:
        entry = root / name
        why_link = _linked_run_folder_problem(entry)
        if why_link:
            return why_link
        try:
            if not entry.is_dir():
                continue
            if os.path.dirname(os.path.realpath(entry)) != root_real:
                continue
        except OSError:
            return _history_unreadable()
        why = _arm_folder_blocks(entry, pin, arm)
        if why:
            return why
    return None


def _marker_scan_problem(root: Path, pin: str, arm: str, skip: Path | None = None) -> str | None:
    """Every run that showed Dev or finished exit 0 linked its marker atomically before any Dev output, so at the Dev-shown moment the marker is the whole evidence; sibling final/prereg files may be mid-write.
    Same folder walk as _prior_arm_run_problem. An absent marker does not block. Present but unreadable or malformed refuses. The same pin and arm is ARM_USED. skip is excluded by resolved path."""
    if not (_hex_pin(pin) and arm in ARMS):
        return None
    names, root_real, why = _history_names(root)
    if why:
        return why
    root = Path(root)
    for name in names:
        entry = root / name
        try:
            if skip is not None and os.path.realpath(entry) == os.path.realpath(skip):
                continue
        except OSError:
            return _history_unreadable()
        why_link = _linked_run_folder_problem(entry)
        if why_link:
            return why_link
        try:
            if not entry.is_dir():
                continue
            if os.path.dirname(os.path.realpath(entry)) != root_real:
                continue
        except OSError:
            return _history_unreadable()
        marker, why = _read_json_evidence(_dev_seen_marker_path(entry))
        if why:
            return why
        if marker is None:
            continue
        if marker.get("dev_seen") is not True or _record_arm(marker) is None or _record_pin(marker) is None:
            return _history_unreadable()
        if _record_pin(marker) == pin and _record_arm(marker) == arm:
            return ARM_USED
    return None


def _arm_after_decision_problem(root: Path, pin: str) -> str | None:
    """An arm does not run once this pin has any decision record, or history still shows one."""
    for path in (pin_pick_path(root, pin), pin_planb_path(root, pin), pin_retest_path(root, pin)):
        rec, why = _load_decision(path)
        if why:
            return why
        if isinstance(rec, dict):
            return "an arm does not run after a decision on this held-out pin"
    return _history_pin_problem(root, pin, "arm")


def _completed_arm_problem(TR, root: Path, pin, config_sha: str, manifest_sha, arm: str, run_id, *, match_canon: bool = True) -> str | None:
    """Refusal if this arm's (pin, arm) record is missing, names another run, or records another canonical config, else None.
    When the beside record is absent, the named run's dev-seen marker stands in (one-look: Dev numbers already persisted)."""
    if not (isinstance(pin, str) and pin and isinstance(config_sha, str) and config_sha and isinstance(manifest_sha, str) and isinstance(arm, str) and isinstance(run_id, str) and run_id):
        return "the named arm run has no completed-arm record for this config and data manifest"
    done, why = _arm_record_for(TR, root, pin, arm, run_id)
    if why == "the history cannot be read":
        return "the history cannot be read"
    if not isinstance(done, dict):
        return "the named arm run has no completed-arm record for this config and data manifest"
    got = done.get("config_sha256") if isinstance(done, dict) else None
    if match_canon:
        if not isinstance(done, dict) or got != config_sha:
            return "the arm runs did not record one canonical config"
    elif not (isinstance(got, str) and len(got) == 64 and all(c in "0123456789abcdef" for c in got)):
        return "the arm runs did not record one canonical config"
    if not isinstance(done, dict) or done.get("run_id") != run_id:
        return "the named arm run is not the one in that arm's completed-arm record"
    return None


def _arms_match_done(TR, root: Path, pin, config_sha: str, arm_runs, manifest_sha, per_arm: dict | None = None, *, match_canon: bool = True) -> str | None:
    if not isinstance(arm_runs, dict) or not arm_runs:
        return "the named arm run has no completed-arm record for this config and data manifest"
    for arm, rid in arm_runs.items():
        msha = per_arm.get(arm) if isinstance(per_arm, dict) and isinstance(per_arm.get(arm), str) else manifest_sha
        why = _completed_arm_problem(TR, root, pin, config_sha, msha, str(arm), rid, match_canon=match_canon)
        if why:
            return why
    return None


def _pick_arm_runs(rec) -> dict | None:
    if not isinstance(rec, dict):
        return None
    arms = rec.get("arm_runs")
    if isinstance(arms, dict) and arms:
        return arms
    top = rec.get("top_rec")
    if isinstance(top, dict) and isinstance(top.get("arm"), str) and isinstance(top.get("run_id"), str):
        return {top["arm"]: top["run_id"]}
    return None


def _planb_arm_runs(TR, root: Path, rec: dict) -> dict | None:
    arms = _pick_arm_runs(rec)
    if isinstance(arms, dict):
        return arms
    src = rec.get("from_pick") if isinstance(rec, dict) else None
    if not isinstance(src, str) or not src:
        return None
    picked, _why = read_pick_run(TR, root, src)
    return _pick_arm_runs(picked) if isinstance(picked, dict) else None


def start_refusal(TR, root: Path, args, cfg: dict) -> str | None:
    """start_check's refusal alone, or None (c2_train adds it to its start problems as it adds stage1_only_refusal's)."""
    return start_check(TR, root, args, cfg)[0]


def start_check(TR, root: Path, args, cfg: dict) -> tuple[str | None, dict | None]:
    """The start check of a run-5 run on the free id (read-only): (the one refusal, None) or (None, the run's record). run5-arm: its arm, and no completed
    run of that arm on this config and data manifest. run5-planb: the PLAN_B pick, no earlier plan-B pass for that pick or its bake-off, and the arms' data
    manifest. run5-pick: the pick (items 13-15); a first-round pick once per bake-off; a re-test once, only after that bake-off's first-round PLAN_B record;
    when it reads heldout_run5, no earlier read. A changed data manifest refuses before anything opens. A manifest sha that cannot be computed refuses before anything opens."""
    mode = args.mode
    if _no_manifest_sha(getattr(args, "data_dir", None)):
        return "the data manifest sha cannot be computed (missing, symlink or unreadable): no run-5 run starts", None
    manifest_sha = _manifest_sha(getattr(args, "data_dir", None))
    pin = _heldout_pin(cfg)
    if mode == "run5-arm":
        try:
            spec = arm_spec(cfg, args.arm)
        except (ValueError, KeyError) as exc:
            return TR._exc_text(exc, 160), None
        canon = _config_content_sha(getattr(args, "config", None))
        if not isinstance(canon, str):
            return "the config content sha cannot be computed", None
        if pin and os.path.lexists(arm_done_path(root, pin, args.arm)):
            if _beside_names_failed_run(root, pin, args.arm):
                return "this arm was already used on this held-out pin (an earlier run of it showed its Dev results or finished): it does not run again; run5-pick counts a used arm that crashed as failed", None
            return "this arm already completed once for this config and data manifest (its record is beside the runs folder)", None
        hist = _history_scan_problem(root)
        if hist:
            return hist, None
        if pin:
            armed = _arm_after_decision_problem(root, pin)
            if armed:
                return armed, None
            if not os.path.lexists(arm_done_path(root, pin, args.arm)):
                prior = _prior_arm_run_problem(root, pin, args.arm)
                if prior:
                    return prior, None
        retired = _pin_retired_refusal(TR, root, pin)
        if retired:
            return retired, None
        return None, {"arm": args.arm, "spec": spec, "config_sha256": canon, "data_manifest_sha256": manifest_sha}
    hist = _history_scan_problem(root)
    if hist:
        return hist, None
    sha = TR.rw.config_sha256(args.config)
    canon = _config_content_sha(getattr(args, "config", None))
    arm_sha = canon if isinstance(canon, str) else ""
    if mode == "run5-planb":
        rec, why = read_pick_run(TR, root, args.pick_run)
        if why:
            return why, None
        if rec["config_sha256"] != sha:
            return "--pick-run: the pick was made with another config than this run's", None
        if not (isinstance(rec.get("data_manifest_sha256"), str) and len(rec["data_manifest_sha256"]) == 64):
            return "an arm run recorded no data manifest sha", None
        if os.path.lexists(planb_record_path(root, args.pick_run)):
            return "plan B already ran once for this pick (its record is beside the runs folder): item 15 allows ONE pass", None
        why = _manifest_mismatch(getattr(args, "data_dir", None), rec.get("data_manifest_sha256"))
        if why:
            return why, None
        bkey = rec.get("bakeoff_key")
        if isinstance(bkey, str) and bkey and os.path.lexists(planb_bakeoff_path(root, bkey)):
            return "plan B already ran once for this bake-off (its record is beside the runs folder): a second pass is refused", None
        planb_hist = _earlier_same_bakeoff(root, bkey, "planb") if isinstance(bkey, str) and bkey else False
        if planb_hist:
            return planb_hist, None
        why = _arms_match_done(TR, root, pin, arm_sha, _pick_arm_runs(rec), rec.get("data_manifest_sha256"))
        if why:
            return why, None
        if pin:
            pin_planb = _pin_chain_problem(root, pin, "planb")
            if pin_planb:
                return pin_planb, None
            tied = _named_first_pick_problem(root, pin, args.pick_run)
            if tied:
                return tied, None
            pin_hist = _history_pin_problem(root, pin, "planb")
            if pin_hist:
                return pin_hist, None
        retired = _pin_retired_refusal(TR, root, pin)
        if retired:
            return retired, None
        return None, rec
    if args.planb_run is not None:
        rec, why = read_planb_run(TR, root, args.planb_run)
        if why:
            return why, None
        if rec["config_sha256"] != sha:
            return "--planb-run: the plan-B run was made with another config than this run's", None
        if not (isinstance(rec.get("data_manifest_sha256"), str) and len(rec["data_manifest_sha256"]) == 64):
            return "an arm run recorded no data manifest sha", None
        why = _manifest_mismatch(getattr(args, "data_dir", None), rec.get("data_manifest_sha256"))
        if why:
            return why, None
        bkey = rec.get("bakeoff_key")
        if not _planb_pick_record(root, bkey):
            return "the re-test pick needs the first-round PLAN_B record of this bake-off", None
        if os.path.lexists(bakeoff_retest_path(root, bkey)):
            return "this bake-off was already re-tested once (its record is beside the runs folder)", None
        retest_hist = _earlier_same_bakeoff(root, bkey, "retest") if isinstance(bkey, str) and bkey else False
        if retest_hist:
            return retest_hist, None
        why = _arms_match_done(TR, root, pin, arm_sha, _planb_arm_runs(TR, root, rec), rec.get("data_manifest_sha256"))
        if why:
            return why, None
        pick = pick_from_planb(rec, cfg)
        pick["bakeoff_key"] = bkey
        pick["data_manifest_sha256"] = rec.get("data_manifest_sha256")
    else:
        recs, why = read_arm_runs(TR, root, args.arm_runs, cfg, sha, canon if isinstance(canon, str) else None)
        if why:
            return why, None
        shas = {r.get("data_manifest_sha256") for r in recs.values() if isinstance(r.get("data_manifest_sha256"), str)}
        why = _different_manifest_shas(shas)
        if why:
            return why, None
        if not shas or any(not isinstance(r.get("data_manifest_sha256"), str) or len(r["data_manifest_sha256"]) != 64 for r in recs.values()):
            return "an arm run recorded no data manifest sha", None
        msha = next(iter(shas), None)
        why = _manifest_mismatch(getattr(args, "data_dir", None), msha)
        if why:
            return why, None
        pick = pick_from_arms(recs, cfg)
        pick["config_sha256"] = sha
        if isinstance(msha, str):
            pick["data_manifest_sha256"] = msha
            pick["bakeoff_key"] = bakeoff_key(pick["arm_runs"], sha, msha)
        why = _arms_match_done(TR, root, pin, arm_sha, pick.get("arm_runs"), msha, {a: r.get("data_manifest_sha256") for a, r in recs.items()}, match_canon=False)
        if why:
            return why, None
    if pick["reads_heldout"] and os.path.lexists(TR.heldout_read_path(root, cfg["run5"]["heldout"]["sha256"])):
        return "heldout_run5 was already read once (its record is beside the runs folder): a second read is refused", None
    if args.planb_run is None and isinstance(pick.get("bakeoff_key"), str) and os.path.lexists(bakeoff_pick_path(root, pick["bakeoff_key"])):
        return "this bake-off was already picked once (its record is beside the runs folder): a second first-round pick is refused", None
    pick_hist = _earlier_same_bakeoff(root, pick.get("bakeoff_key"), "pick") if args.planb_run is None and isinstance(pick.get("bakeoff_key"), str) else False
    if pick_hist:
        return pick_hist, None
    pin_gate = _pin_chain_problem(root, pin, "retest" if args.planb_run is not None else "pick") if pin else None
    if pin_gate:
        return pin_gate, None
    if pin and args.planb_run is not None:
        tied = _named_first_pick_problem(root, pin, rec.get("from_pick") if isinstance(rec, dict) else None)
        if tied:
            return tied, None
        named_pb = _named_planb_run_problem(root, pin, args.planb_run)
        if named_pb:
            return named_pb, None
    if pin:
        pin_hist = _history_pin_problem(root, pin, "retest" if args.planb_run is not None else "pick")
        if pin_hist:
            return pin_hist, None
    retired = _pin_retired_refusal(TR, root, pin)
    if retired:
        return retired, None
    return None, {"pick": pick}


def loads(state: dict, c1_state: str) -> list[tuple[str, str]]:
    """Every path a run-5 run loads from another run (c2_train's model binding checks each): the arm, the C1 state; plan B, the top arm's state and
    sampler; the pick, the winner's sampler when it reads heldout_run5, else nothing."""
    r = state["run5"]
    if state["mode"] == "run5-arm":
        return [("the C1 state", c1_state)]
    if state["mode"] == "run5-planb":
        top = r["rec"]["top_rec"]
        return [("plan B's top-arm state", top["state"]), ("plan B's top-arm sampler", top["sampler"])]
    pk = r["rec"]["pick"]
    return [("the winner's sampler", pk["winner_rec"]["sampler"])] if pk["reads_heldout"] else []


def prereg_block(cfg: dict, args) -> dict:
    """What prereg.json records of a run-5 run (item 6): the amendment notes, the arm, its schedule, rank and scoring method, the T_LOFO method, every
    threshold of items 13-16, plan B's shape and the held-out pin."""
    r5 = cfg["run5"]
    rec = getattr(args, "run5_rec", None) or {}
    spec = rec.get("spec")
    return {"amendment": r5["amendment"], "mode": args.mode, "arm": getattr(args, "arm", None), "spec": spec,
            "schedule": None if spec is None else {"kind": "WSD", **r5["wsd"], "steps": spec["steps"], "peak_lr": spec["peak_lr"],
                                                   "warmup_steps": _ceil(r5["wsd"]["warmup_frac"], spec["steps"]), "cooldown_steps": _ceil(r5["wsd"]["cooldown_frac"], spec["steps"])},
            "sft": {"batch": r5["sft_batch"], "replay_per_step": r5["replay_per_step"], "seed": r5["seed"], "twin_copacking": True, "sft_probability": r5["sft_probability"]},
            "t_lofo_method": {**r5["calibration"], "fit": "one T > 0 by least NLL over the log-spaced grid; Dev LOFO ECE/Brier on out-of-fold p (each family by the T of the others)"},
            "dev_gate": {**r5["gates"], "call1_floor": call1_floor(cfg)}, "score": r5["score"], "planb": r5["planb"], "dev_hard6": r5["dev_hard6"],
            "heldout_gates": {k: cfg["gates"][k] for k in ("heldout_ba_min", "confident_miss_max", "ece_max", "call1_heldout_ba_min", "abstain_unclear_min",
                                                          "abstain_clear_max", "c1_pit_audit_heldout_brier", "beats_best_constant_margin")},
            "heldout_valid_json_min": cfg["pilot"]["valid_json_min"], "heldout": r5["heldout"], "pick": rec.get("pick"),
            "pick_run": rec.get("pick_run"), "bakeoff_key": rec.get("bakeoff_key") or (rec.get("pick") or {}).get("bakeoff_key"),
            "data_manifest_sha256": rec.get("data_manifest_sha256") or (rec.get("pick") or {}).get("data_manifest_sha256"),
            "arm_runs": rec.get("arm_runs") or (rec.get("pick") or {}).get("arm_runs"),
            "lora_rank": r5["run4_lora_rank"], "run4_lora_rank": r5["run4_lora_rank"]}


def state_block(args) -> dict:
    rec = getattr(args, "run5_rec", None) or {}
    return {"arm": getattr(args, "arm", None), "rec": rec}


# ------------------------------------------------------------------------------------------------ preflight and cost (offline: before anything is opened)

def logit_plan(codec) -> dict:
    """Arm A's verdict-logit plan (item 12): the shared prefix tokens of the three bare answers up to the verdict, and each verdict's own tokens through its
    closing quote; z_v is the summed log-probability of those tokens after the prompt and the prefix. A ValueError when the codec's tokens do not split so."""
    parts = {}
    for v in VERDICTS3:
        toks = list(codec.encode_answer(answer5("bare", v, 0.5)))
        texts = [codec.token_text(x) for x in toks]
        head = "".join(texts).find(VERDICT_PREFIX)
        if head < 0:
            raise ValueError("a bare answer's tokens do not spell its verdict key")
        a = head + len(VERDICT_PREFIX)
        b = a + len(v) + 1
        pos, start, end = 0, None, None
        for i, s in enumerate(texts):
            nxt = pos + len(s)
            if start is None and nxt > a:
                start = i
            if nxt >= b:
                end = i + 1
                break
            pos = nxt
        if start is None or end is None:
            raise ValueError("a bare answer's tokens do not hold its verdict")
        parts[v] = (toks[:start], toks[start:end])
    if len({tuple(p) for p, _ in parts.values()}) != 1 or len({tuple(t) for _, t in parts.values()}) != 3:
        raise ValueError("the three bare answers do not share one prefix before distinct verdict tokens")
    return {"prefix": parts["LEAK"][0], "tokens": {v: parts[v][1] for v in VERDICTS3}}


def preflight_problem(TR, backend, codec, cfg: dict, state: dict, data: dict, c1s: dict) -> str | None:
    """The run-5 checks that need the codec, before the run folder exists: Arm A's logit plan, the C1-dev slice apart from
    C1's held-out slice b, every target inside the answer budget."""
    mode, r = state["mode"], state["run5"]
    spec = r["rec"].get("spec") or (r["rec"].get("top_rec") or {}).get("spec") or ((r["rec"].get("pick") or {}).get("winner_rec") or {})
    if mode in ("run5-arm", "run5-planb") or (mode == "run5-pick" and r["rec"]["pick"]["reads_heldout"]):
        if spec.get("method") == "logprobs":
            try:
                logit_plan(codec)
            except ValueError as exc:
                return "Arm A's verdict logits cannot be read with this codec (" + TR._exc_text(exc, 160) + "): set run5.calibration.arm_a_method to votes (item 12's fallback) by an amendment"
    b_ids = {i["id"] for i in c1s["slices"][TR.c1.SLICE_B]}
    if b_ids & {i["id"] for i in data["c1_dev"]}:
        return "the C1-dev slice shares items with C1's held-out Call-1 slice b (the held-out Call-1 gate): they must be apart"
    if mode in ("run5-arm", "run5-planb"):
        fmt, mt = spec["format"], cfg["train"]["max_tokens"]
        longest = max(len(codec.encode_answer(sft_target5(it, fmt, cfg))) for it in data["train"] + data["dev"])
        if longest > mt:
            return f"the longest run-5 target takes {longest:d} tokens, over train.max_tokens {mt:d}"
    return None


def estimate5(TR, cfg: dict, data: dict, codec, c1s: dict, state: dict) -> dict:
    """The shadow cost (paid rates; the free id books nothing) of a run-5 run, item by item at the worst case (every sample to max_tokens): the exact
    training tokens of the packed batches and replay, the two saves, the Dev scoring of the arm's method, the C1-dev slice; the per-arm totals beside it
    (item 7 of the ticket: the shadow estimate per arm); and what must fit the run5 caps."""
    r5, t, p = cfg["run5"], cfg["train"], cfg["price_usd_per_mtok"]
    ck, mt, cal = t["checkpoint_usd"], t["max_tokens"], r5["calibration"]
    caps = cfg["caps_usd"]

    def usd(prefill=0, sample=0, train=0):
        return (prefill * p["prefill"] + sample * p["sample"] + train * p["train"]) / 1e6
    plen = {}

    def prompt_len(it, fmt):
        key = (it["id"], fmt)
        if key not in plen:
            plen[key] = len(codec.encode_text(prompt_text(it, fmt)))
        return plen[key]
    rctx = types.SimpleNamespace(cfg=cfg, replay=data["replay"])

    def train_cost(spec, items, steps):
        toks = 0
        for i, batch in enumerate(twin_batches(items, r5["sft_batch"], steps, r5["seed"])):
            toks += sum(prompt_len(it, spec["format"]) + len(codec.encode_answer(sft_target5(it, spec["format"], cfg))) for it in batch)
            toks += sum(codec.replay_datum(it)[1] for it in TR.replay_batch(rctx, 1000 + i, r5["replay_per_step"]))
        return usd(train=toks)

    def scoring(items, spec):
        tot = 0.0
        try:
            lp = logit_plan(codec) if spec["method"] == "logprobs" else None
        except ValueError:                                          # (no logit plan: preflight_problem refuses the run; the estimate prices the k votes)
            lp = None
        if lp is not None:
            for it in items:
                n = prompt_len(it, spec["format"])
                tot += usd(prefill=n, sample=mt) + math.fsum(usd(prefill=n + len(lp["prefix"]) + len(lp["tokens"][v])) for v in VERDICTS3)
            return tot
        for it in items:
            tot += usd(prefill=prompt_len(it, spec["format"]) * cal["k"], sample=cal["k"] * mt)
        return tot
    renders = c1s["renders"]
    c1dev = usd(prefill=sum(len(renders.get(it).tokens) for it in data["c1_dev"]), sample=len(data["c1_dev"]))
    out = {"mean_prompt_tokens": 0.0}
    mode, r = state["mode"], state["run5"]
    if mode == "run5-arm":
        for a in ARMS:
            s = arm_spec(cfg, a)
            out[f"arm_{a}_usd"] = train_cost(s, data["train"], s["steps"]) + 2 * ck + scoring(data["dev"], s) + c1dev
        spec = r["rec"]["spec"]
        out["train"] = train_cost(spec, data["train"], spec["steps"])
        out["dev_scoring"], out["c1dev"], out["saves"] = scoring(data["dev"], spec), c1dev, 2 * ck
        total = out["train"] + out["dev_scoring"] + out["c1dev"] + out["saves"]
    elif mode == "run5-planb":
        spec, pb = r["rec"]["top_rec"]["spec"], r5["planb"]
        n_pairs = min(pb["pairs_sampled"], sum(1 for u in units_of(data["train"]) if len(u) == 2))
        mean_p = math.fsum(prompt_len(it, spec["format"]) for it in data["train"]) / len(data["train"])
        out["planb_sampling"] = 2 * n_pairs * usd(prefill=mean_p * pb["k"], sample=pb["k"] * mt)
        longest = max(len(codec.encode_answer(sft_target5(it, spec["format"], cfg))) for it in data["train"])
        rep = max((codec.replay_datum(it)[1] for it in data["replay"]), default=0)
        maxp = max(prompt_len(it, spec["format"]) for it in data["train"])
        out["train"] = pb["steps"] * usd(train=r5["sft_batch"] * (maxp + max(longest, mt)) + planb_anchor_n(cfg) * rep)
        out["dev_scoring"], out["c1dev"], out["saves"] = scoring(data["dev"], spec), c1dev, 2 * ck
        total = out["planb_sampling"] + out["train"] + out["dev_scoring"] + out["c1dev"] + out["saves"]
    else:
        pk = r["rec"]["pick"]
        if pk["reads_heldout"]:
            w = pk["winner_rec"]
            out["heldout_scoring"] = scoring(data["heldout"], {"format": w["format"], "method": w["method"]})
            out["call1_heldout"] = usd(prefill=c1s["tokens"], sample=c1s["n"])
            total = out["heldout_scoring"] + out["call1_heldout"]
        else:
            total = 0.0
    out["total"] = total
    dev_fmt = (r["rec"].get("spec") or {}).get("format", "bare")
    out["mean_prompt_tokens"] = math.fsum(prompt_len(it, dev_fmt) for it in data["dev"]) / len(data["dev"])
    out["fits"] = {"run5": total <= caps["stage1_sft"], "total": total + caps["unmetered_reserve"] <= caps["total"]}
    return out


def planb_anchor_n(cfg: dict) -> int:
    """C1 replay items per plan-B step: the least whole number that is at least run5.planb.anchor_share of the step's items beside run5.sft_batch twins."""
    s, b = Decimal(repr(cfg["run5"]["planb"]["anchor_share"])), cfg["run5"]["sft_batch"]
    return int((s * b / (1 - s)).to_integral_value(rounding=ROUND_CEILING))


# ------------------------------------------------------------------------------------------------ the run bodies

def open_trainer(backend, state_path: str, ttl: int, spec: dict):
    """The trainer from a state, at the state's own LoRA rank and modules (every arm and plan B: config_problem refuses anything else)."""
    return backend.trainer_from_state(state_path, ttl)


def step_loss(out) -> float | None:
    """The train loss a training step returned (run-4 diagnostics found none logged): the metric `loss`, else the first metric whose name starts with `loss`
    (Tinker names its sums and means `loss:sum`, `loss:mean`), as a finite float (any real number that is not a bool: a numpy float32 or int64 counts); None when the call returned no such number (a missing loss is never made up)."""
    try:                                                               # (it never raises: a dict subclass whose .get raises, a key whose startswith raises, ... give None)
        if not isinstance(out, dict):
            return None
        for key in ("loss", *sorted(k for k in out if isinstance(k, str) and k.startswith("loss") and k != "loss")):
            v = out.get(key)
            if isinstance(v, bool) or not isinstance(v, numbers.Real):
                continue
            try:                                                       # (a numpy float is a real number too; an int too large for a float, or any value that will not convert, is no loss)
                x = float(v)
            except Exception:                                          # noqa: BLE001  (OverflowError for 10**400; whatever else a foreign number type raises)
                continue
            if math.isfinite(x):
                return x
        return None
    except Exception:                                                  # noqa: BLE001
        return None


def train_sft(TR, ctx, trainer, batches: list[list[tuple]], lrs: list[float], fmt: str, meter, reserve: float, name: str, replay_per_step: int) -> dict:
    """SFT steps over `batches` of (item, answer text), each step's C1 replay beside them, at the rate `lrs[i]` of step i; each step charged before it is
    sent; then the state and the sampler saved. A throttle stop saves the state (c2_train's handling); a cap propagates."""
    t = ctx.cfg["train"]
    steps = 0
    try:
        for i, batch in enumerate(batches):
            datums, toks = [], 0
            for it, text in batch:
                pr = ctx.codec.encode_text(prompt_text(it, fmt))
                an = ctx.codec.encode_answer(text)
                datums.append(TR.sft_datum(pr, an))
                toks += len(pr) + len(an)
            rep = TR.replay_batch(ctx, 1000 + i, replay_per_step) if replay_per_step else []
            for it in rep:
                d, n = ctx.codec.replay_datum(it)
                datums.append(d)
                toks += n
            meter.charge(name + "_step", train=toks, reserve_usd=reserve)
            began = time.monotonic()
            out = trainer.step(datums, "cross_entropy", lrs[i], **TR._adam(t))
            TR.c1.check_step_metrics(out)
            loss = step_loss(out)
            steps += 1
            if getattr(ctx, "throttle", None) is not None:
                ctx.throttle.note_step(time.monotonic() - began)
            ctx.writer.write({"kind": "run5_step", "phase": name, "step": steps, "lr": lrs[i], "n": len(batch), "replay": len(rep), "tokens": toks, "spent_usd": meter.spent, "loss": loss})
        ck = ctx.run_meter.checkpoint_usd
        meter.charge_checkpoint("save_state", reserve_usd=max(0.0, reserve - 2 * ck))
        state = trainer.save_state(name)
        meter.charge_checkpoint("save_sampler", reserve_usd=max(0.0, reserve - 2 * ck))
        sampler = trainer.save_sampler(name + "-sampler")
    except Exception as exc:                                        # (a cap and every other error pass through unchanged)
        stop = exc if isinstance(exc, TR.ThrottleStop) else TR.as_throttle_stop(ctx, exc)
        if stop is None:
            raise
        stop.saved = TR.throttle_save(ctx, trainer, meter, f"{name}-throttle-step{steps:04d}")
        ctx.state["throttle"] = {"stage": name, "step": steps, "reason": stop.reason, "saved_state": stop.saved, **ctx.throttle.record()}
        if stop is exc:
            raise
        raise stop from exc
    ctx.writer.write({"kind": "run5_saved", "phase": name, "state": state, "sampler": sampler, "steps": steps})
    return {"state": state, "sampler": sampler, "steps": steps}


def score_items(TR, ctx, sampler_path: str, items: list[dict], spec: dict, meter, reserve: float, call: str, window: int = 16) -> tuple[list[dict], float]:
    """Item 12's raw scores of every item (VERDICTS3 order): Arm A by logits, z_v the log-probability of each verdict's tokens after the prompt and the
    shared prefix, with one greedy answer for valid JSON; votes (B, C, and A's fallback), k answers at the calibration temperature, log(q + eps) of the
    smoothed shares. Returns (rows, valid JSON share of every sampled answer). Every call is charged before it is made."""
    t, cal, fmt = ctx.cfg["train"], ctx.cfg["run5"]["calibration"], spec["format"]
    sampler = ctx.backend.sampler(sampler_path)
    kw = {"stop": ctx.codec.stop} if hasattr(ctx.codec, "stop") else {}
    plan = logit_plan(ctx.codec) if spec["method"] == "logprobs" else None
    rows, pending, tally = [], [], [0, 0]

    def drain():
        while pending:
            it, fut, lps = pending.pop(0)
            counts = [0, 0, 0]
            for s in fut.result():
                tally[1] += 1
                text, clean = ctx.codec.decode(s.tokens)
                try:
                    if not clean:
                        raise ValueError("unfinished")
                    v = parse5(text, fmt)["verdict"]
                except ValueError:
                    continue
                tally[0] += 1
                counts[VERDICTS3.index(v)] += 1
            if lps is not None:
                scores = [math.fsum(f.result()) for f in lps]
            else:
                scores = vote_scores(counts, cal["k"], cal["vote_alpha"], cal["vote_eps"])
            rows.append({"id": it["id"], "truth": it["truth"], "family": it["family"], "scores": scores, "votes": counts})
    began = time.monotonic()
    try:
        for it in items:
            pr = ctx.codec.encode_text(prompt_text(it, fmt))
            if plan is not None:
                meter.charge(call, prefill=len(pr), sample=t["max_tokens"], reserve_usd=reserve)
                fut = sampler.submit(pr, 1, t["max_tokens"], 0.0, item=it, **kw)
                lps = []
                for v in VERDICTS3:
                    seq = list(pr) + list(plan["prefix"]) + list(plan["tokens"][v])
                    meter.charge(call + "_logprobs", prefill=len(seq), reserve_usd=reserve)
                    lps.append(sampler.logprobs(seq, len(plan["tokens"][v])))
                pending.append((it, fut, lps))
            else:
                meter.charge(call, prefill=len(pr) * cal["k"], sample=cal["k"] * t["max_tokens"], reserve_usd=reserve)
                pending.append((it, sampler.submit(pr, cal["k"], t["max_tokens"], cal["temperature"], item=it, **kw), None))
            if len(pending) >= window:
                drain()
                TR.throttle_check(ctx, call, began)
                began = time.monotonic()
        drain()
    except Exception as exc:
        stop = TR.as_throttle_stop(ctx, exc, call)
        if stop is None:
            raise
        raise stop from exc
    TR.throttle_check(ctx, call, began)
    return rows, (tally[0] / tally[1] if tally[1] else None)


def c1dev_call1(TR, ctx, sampler_path: str, meter, reserve: float) -> float:
    """Call-1 BA on the C1-dev slice (item 13), through C1's evaluate_slices and scorer, as c2_train scores C1's held-out slice."""
    began = time.monotonic()
    try:
        scorer = ctx.backend.scorer(sampler_path)
        res = TR.c1.evaluate_slices({DEV_SLICE_NAME: ctx.run5["c1_dev"]}, scorer, ctx.c1_renders, meter, reserve_usd=reserve)
    except Exception as exc:
        stop = TR.as_throttle_stop(ctx, exc, "c1dev_eval")
        if stop is None:
            raise
        raise stop from exc
    TR.throttle_check(ctx, "c1dev_eval", began)
    return float(res["slices"][DEV_SLICE_NAME]["balanced_accuracy"])


def _dev_compute(TR, ctx, sampler: str, spec: dict, meter, reserve_dev: float, tag: str) -> dict:
    """Dev + C1-dev scores in memory only. Writes nothing: no file, no writer event, no Dev number into result."""
    raw, valid = score_items(TR, ctx, sampler, ctx.dev, spec, meter, reserve_dev, "run5_dev")
    call1 = c1dev_call1(TR, ctx, sampler, meter, 0.0)
    items = {it["id"]: it for it in ctx.dev}
    rep = dev_report(TR, raw, items, ctx.cfg, ctx.rcfg, valid, call1)
    gate, s = dev_gate(rep, ctx.cfg), score_s(rep, ctx.cfg)
    return {"report": rep, "dev_gate": gate, "S": s, "t_lofo": rep["t_lofo"], "raw": raw, "tag": tag}


def _dev_persist(TR, ctx, dev: dict) -> dict:
    """The Dev rows file and the run5_dev writer event. Returns the phase dict without the raw rows."""
    tag, raw = dev["tag"], dev["raw"]
    rep, gate, s = dev["report"], dev["dev_gate"], dev["S"]
    (ctx.run_dir / f"run5_dev_rows_{tag}.json").write_text(json.dumps(raw), encoding="utf-8")
    ctx.writer.write({"kind": "run5_dev", "tag": tag, "report": {k: v for k, v in rep.items() if k not in ("family_ba", "t_folds")}, "dev_gate_pass": gate["all_pass"], "S": s})
    return {"report": rep, "dev_gate": gate, "S": s, "t_lofo": rep["t_lofo"]}


def _dev_phase(TR, ctx, sampler: str, spec: dict, meter, reserve_dev: float, tag: str) -> dict:
    """Dev + C1-dev at the cooled endpoint (item 8): compute, then persist. run_planb uses this unchanged."""
    return _dev_persist(TR, ctx, _dev_compute(TR, ctx, sampler, spec, meter, reserve_dev, tag))


def _set_arm_refusal_verdict(result: dict, exc: BaseException) -> None:
    """The refusal's fixed words, before the in-memory Dev result is discarded.
    Only an exact match of ARM_USED, ARM_LOST_RACE, or unreadable history sets the verdict.
    Any other exception leaves the verdict untouched (c2_train's own stop and cost-cap handling reports it). The caller re-raises."""
    text = str(exc)
    run5 = result.get("run5")
    if not isinstance(run5, dict):
        return
    if text == ARM_LOST_RACE:
        run5["verdict"] = "another run of this arm showed its Dev results first: this run's Dev results were discarded unseen"
    elif text == "the history cannot be read":
        run5["verdict"] = "the history cannot be read"
    elif text == ARM_USED:
        run5["verdict"] = "this arm was already used on this held-out pin (an earlier run of it showed its Dev results or finished): it does not run again; run5-pick counts a used arm that crashed as failed"


def _pre_dev_check(TR, ctx, spec: dict) -> None:
    """Before any Dev call, so no Dev money is spent on a used arm. The beside record still blocks. The folder scan reads dev-seen markers only. History-unreadable text stays as it is."""
    pin = _heldout_pin(ctx.cfg)
    if not isinstance(pin, str) or not pin:
        return
    if os.path.lexists(arm_done_path(ctx.run_dir.parent, pin, spec["arm"])):
        raise RuntimeError("this arm was already used on this held-out pin (an earlier run of it showed its Dev results or finished): it does not run again; run5-pick counts a used arm that crashed as failed")
    prior = _marker_scan_problem(ctx.run_dir.parent, pin, spec["arm"], ctx.run_dir)
    if prior == "the history cannot be read":
        raise RuntimeError("the history cannot be read")
    if prior:
        raise RuntimeError("this arm was already used on this held-out pin (an earlier run of it showed its Dev results or finished): it does not run again; run5-pick counts a used arm that crashed as failed")


def verdict_text(result: dict) -> str:
    """final.json's verdict of a run-5 run: the verdict its run body recorded (fixed words, PASS/FAIL, a `:.4g` number, `_n` of an arm or a run source),
    else a fixed line."""
    v = (result.get("run5") or {}).get("verdict")
    return v if isinstance(v, str) else "RUN5: no verdict recorded"


def run(TR, ctx, c1_state: str, result: dict) -> dict:
    hold_alive_lock(ctx.run_dir)
    mode = ctx.state["mode"]
    if mode == "run5-arm":
        return run_arm(TR, ctx, c1_state, result)
    if mode == "run5-planb":
        return run_planb(TR, ctx, result)
    return run_pick(TR, ctx, result)


def run_arm(TR, ctx, c1_state: str, result: dict) -> dict:
    """`--mode run5-arm --arm X` (item 8): SFT from the C1 state on the frozen Train set (twins co-packed, WSD), saved at the cooled endpoint, scored on
    Dev and C1-dev only. heldout_run5 is hashed at the start and never read. A completed arm writes one record for this config, data manifest and arm."""
    cfg, r5 = ctx.cfg, ctx.cfg["run5"]
    spec = ctx.state["run5"]["rec"]["spec"]
    est = ctx.state["run5"]["est"]
    meter = ctx.meters["stage1"]
    ttl = int(cfg["train"]["state_ttl_hours"] * 3600)
    reserve = est["dev_scoring"] + est["c1dev"] + est["saves"]
    result["stopped_at"] = "run5_train"
    trainer = open_trainer(ctx.backend, c1_state, ttl, spec)
    batches = [[(it, sft_target5(it, spec["format"], cfg)) for it in b] for b in twin_batches(ctx.train, r5["sft_batch"], spec["steps"], r5["seed"])]
    saved = train_sft(TR, ctx, trainer, batches, schedule(cfg, spec), spec["format"], meter, reserve, f"c2-run5-arm{spec['arm']}", r5["replay_per_step"])
    result["run5"] = {"arm": spec["arm"], "spec": spec, "run_id": ctx.state.get("run_id"), **saved,
                      "data_manifest_sha256": ctx.state["run5"]["rec"].get("data_manifest_sha256")}
    result["stopped_at"] = "run5_dev"
    try:
        _pre_dev_check(TR, ctx, spec)
        dev = _dev_compute(TR, ctx, saved["sampler"], spec, meter, est["c1dev"], "arm" + spec["arm"])
        _record_dev_shown(TR, ctx, spec)
    except RuntimeError as exc:
        _set_arm_refusal_verdict(result, exc)
        raise
    dev = _dev_persist(TR, ctx, dev)
    result["stopped_at"] = None
    ok = dev["dev_gate"]["all_pass"]
    result["run5"].update(dev, verdict=f"RUN5 ARM {TR._n(spec['arm'])} done: Dev Stop Gate {'PASS' if ok else 'FAIL'} (scored on Dev and C1-dev only; heldout_run5 hashed, never read); run5-pick decides")
    return result


def _link_planb_marker(ctx, rec, pin) -> None:
    """Link the plan-B decision marker after the pin plan-B record is won. No pin: return at once."""
    if not pin:
        return
    _write_once(_decision_marker_path(ctx.run_dir),
                {"kind": "planb", "heldout_sha256": pin, "outcome": "PLAN_B", "run_id": ctx.state["run_id"],
                 "pick_run": rec["pick_run"], "bakeoff_key": rec.get("bakeoff_key")})


def _commit_planb_records(TR, ctx, rec, top, pin) -> None:
    """Pin plan-B record first, then the decision marker, then the other plan-B records.
    A loser hits FileExistsError on the pin record and has linked nothing. No pin: no pin record and no marker.
    A crash between the pin record and the marker leaves the beside pin record as the evidence (pin_retirement's beside checks already cover it); only that crash plus deleting that record loses the evidence (accepted double fault)."""
    if pin:
        TR.write_heldout_read(pin_planb_path(ctx.run_dir.parent, pin), {"heldout_sha256": pin, "pick_run": rec["pick_run"], "planb_run": ctx.state["run_id"], "outcome": "PLAN_B", "bakeoff_key": rec.get("bakeoff_key")})
    _link_planb_marker(ctx, rec, pin)
    TR.write_heldout_read(planb_record_path(ctx.run_dir.parent, rec["pick_run"]), {"pick_run": rec["pick_run"], "planb_run": ctx.state["run_id"], "top": top})
    bkey = rec.get("bakeoff_key")
    if isinstance(bkey, str) and bkey:
        TR.write_heldout_read(planb_bakeoff_path(ctx.run_dir.parent, bkey),
                              {"bakeoff_key": bkey, "pick_run": rec["pick_run"], "planb_run": ctx.state["run_id"],
                               "data_manifest_sha256": rec.get("data_manifest_sha256"), "arm_runs": rec.get("arm_runs")})


def run_planb(TR, ctx, result: dict) -> dict:
    """`--mode run5-planb --pick-run P` (item 15): ONE 60-step Stage-2 twin-consistent pass from the top arm's state: k answers per member of the sampled
    Train twins, a pair kept when each member has an answer matching its truth (and trace), SFT on those answers with the C1 replay as the anchor, then
    item 13 re-tested once on Dev and C1-dev. The exclusive pin plan-B record is written first; the decision marker is linked right after it is won, before every other plan-B record. A crash between the pin record and the marker leaves the beside pin record as the evidence (pin_retirement's beside checks already cover it); only that crash plus deleting that record loses the evidence (accepted double fault)."""
    cfg, r5, pb = ctx.cfg, ctx.cfg["run5"], ctx.cfg["run5"]["planb"]
    rec = ctx.state["run5"]["rec"]
    top = rec["top_rec"]
    spec = top["spec"]
    est = ctx.state["run5"]["est"]
    meter = ctx.meters["stage1"]
    pin = _heldout_pin(ctx.cfg)
    _commit_planb_records(TR, ctx, rec, top, pin)
    t = cfg["train"]
    kw = {"stop": ctx.codec.stop} if hasattr(ctx.codec, "stop") else {}
    pairs = [u for u in units_of(ctx.train) if len(u) == 2]
    random.Random(f"c2/run5/planb/{r5['seed']}").shuffle(pairs)
    pairs = pairs[: pb["pairs_sampled"]]
    sampler = ctx.backend.sampler(top["sampler"])
    reserve = est["train"] + est["dev_scoring"] + est["c1dev"] + est["saves"]
    result["stopped_at"] = "run5_planb_sampling"
    kept, pending = [], []

    def drain():
        while pending:
            pair, futs = pending.pop(0)
            got = []
            for it, fut in zip(pair, futs):
                texts = [ctx.codec.decode(s.tokens) for s in fut.result()]
                got.append(next((x for x, clean in texts if clean and matches_truth(x, it, spec["format"])), None))
            if all(g is not None for g in got):
                kept.extend([(pair[0], got[0]), (pair[1], got[1])])
    began = time.monotonic()
    try:
        for a, b in pairs:
            futs = []
            for it in (a, b):
                pr = ctx.codec.encode_text(prompt_text(it, spec["format"]))
                meter.charge("run5_planb_sample", prefill=len(pr) * pb["k"], sample=pb["k"] * t["max_tokens"], reserve_usd=reserve)
                futs.append(sampler.submit(pr, pb["k"], t["max_tokens"], pb["temperature"], item=it, **kw))
            pending.append(((a, b), futs))
            if len(pending) >= 8:
                drain()
                TR.throttle_check(ctx, "run5_planb_sample", began)
                began = time.monotonic()
        drain()
    except Exception as exc:                                        # (a cap and every other error pass through unchanged)
        stop = TR.as_throttle_stop(ctx, exc, "run5_planb_sample")
        if stop is None:
            raise
        raise stop from exc
    TR.throttle_check(ctx, "run5_planb_sample", began)
    result["run5"] = {"arm": top["arm"], "from_pick": rec["pick_run"], "pairs_sampled": len(pairs), "pairs_kept": len(kept) // 2,
                      "bakeoff_key": rec.get("bakeoff_key"), "data_manifest_sha256": rec.get("data_manifest_sha256"),
                      "arm_runs": rec.get("arm_runs")}
    if len(kept) < r5["sft_batch"]:
        result["stopped_at"] = None
        result["run5"].update(spec=spec, report={}, verdict="RUN5 PLAN B: too few Train twins matched both truths to fill one step; no training; item 15 says STOP (heldout_run5 unspent)")
        return result
    by_id = {it["id"]: text for it, text in kept}
    batches = [[(it, by_id[it["id"]]) for it in bt] for bt in twin_batches([it for it, _ in kept], r5["sft_batch"], pb["steps"], f"planb/{r5['seed']}")]
    lr = spec["peak_lr"] * pb["lr_mult"]
    result["stopped_at"] = "run5_planb_train"
    trainer = ctx.backend.trainer_from_state(top["state"], int(t["state_ttl_hours"] * 3600))
    saved = train_sft(TR, ctx, trainer, batches, [lr] * len(batches), spec["format"], meter, est["dev_scoring"] + est["c1dev"] + est["saves"],
                      "c2-run5-planb", planb_anchor_n(cfg))
    result["stopped_at"] = "run5_planb_dev"
    dev = _dev_phase(TR, ctx, saved["sampler"], spec, meter, est["c1dev"], "planb")
    result["stopped_at"] = None
    ok = dev["dev_gate"]["all_pass"]
    result["run5"].update(spec=spec, lr=lr, **saved, **dev, verdict=f"RUN5 PLAN B done: Dev Stop Gate re-test {'PASS' if ok else 'FAIL'}; run5-pick --planb-run reads it ({'the held-out read' if ok else 'STOP, heldout_run5 unspent'})")
    return result


def run_pick(TR, ctx, result: dict) -> dict:
    """`--mode run5-pick` (items 13-16): the pick the start check made from the arm runs (or the plan-B run) is recorded with the frozen T_LOFO; a WINNER
    is read ONCE on heldout_run5 (its one-shot record was written before the items were loaded) and judged by the unchanged held-out gates. Every pick that
    finishes writes its bake-off record here, before the outcome is printed. The exclusive pin record is written first; the decision marker is linked right after it is won, before the bake-off record. A crash between the pin record and the marker leaves the beside pin record as the evidence (pin_retirement's beside checks already cover it); only that crash plus deleting that record loses the evidence (accepted double fault)."""
    pk = ctx.state["run5"]["rec"]["pick"]
    result["run5"] = {"pick": pk, "lora_rank": ctx.cfg["run5"]["run4_lora_rank"], "run4_lora_rank": ctx.cfg["run5"]["run4_lora_rank"]}
    pin = _heldout_pin(ctx.cfg)
    _commit_pick_records(TR, ctx, pk, pin)
    if pk.get("outcome") != "PLAN_B":
        pin = _heldout_pin(ctx.cfg)
        if pin:
            try:
                TR.write_heldout_read(pin_retired_path(ctx.run_dir.parent, pin),
                                      {"heldout_sha256": pin, "outcome": pk.get("outcome"), "run_id": ctx.state.get("run_id"),
                                       "stage": "retest" if "planb_run" in pk else "pick"})
            except FileExistsError:
                pass
    if not pk["reads_heldout"]:
        why = "PLAN B (item 15): run5-planb --pick-run this run, once" if pk["outcome"] == "PLAN_B" else "STOP (no arm cleared the Dev Stop Gate)"
        result["run5"]["verdict"] = f"RUN5 PICK: {why}; heldout_run5 NOT read (unspent)"
        return result
    w = pk["winner_rec"]
    meter = ctx.meters["stage1"]
    result["stopped_at"] = "run5_heldout_eval"
    raw, valid = score_items(TR, ctx, w["sampler"], ctx.heldout, {"format": w["format"], "method": w["method"]}, meter, 0.0, "run5_heldout_eval")
    items = {it["id"]: it for it in ctx.heldout}
    rows = [calibrated_row(TR, r, softmax(r["scores"], w["t_lofo"]), items[r["id"]], ctx.rcfg) for r in raw]
    m = TR.eval_metrics(rows, ctx.rcfg.confident_miss_p_below)
    call1 = TR.call1_heldout_ba(ctx, w["sampler"], meter, 0.0)
    g6 = TR.g6_report(rows, ctx.heldout, ctx.rcfg, ctx.cfg["gates"])
    out = heldout_gates(TR, m, call1, g6, valid, ctx.cfg)
    result["stopped_at"] = None
    (ctx.run_dir / "heldout_rows_run5.json").write_text(json.dumps(rows), encoding="utf-8")
    ctx.writer.write({"kind": "final_eval", "name": "run5_" + str(w.get("arm") or w["source"]), "heldout": m, "call1_heldout_ba": call1, "valid_json": valid, **out})
    result["run5"].update(heldout={"metrics": m, "call1_heldout_ba": call1, "valid_json": valid, "beats_best_constant": g6, **out})
    result["run5"]["verdict"] = (f"RUN5 PICK: winner {TR._n(w.get('arm') or w['source'])} ({TR._n(w['source'])}) read ONCE on heldout_run5 with the frozen T_LOFO {w['t_lofo']:.4g}: gates "
                                 + ("PASS" if out["all_pass"] else "FAIL"))
    return result
