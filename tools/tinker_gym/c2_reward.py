"""C2's deterministic grader: one strict-JSON audit answer in, one reward out. No network, no tinker import.

The answer is exactly one JSON object (grade.extract_object's strictness: nothing around it but whitespace or one fence):

    {"trace": str, "evidence": str, "p_leak": float in [0, 1], "verdict": "PASS" | "FAIL_LEAK" | "ABSTAIN"}

`trace` is the short causal trace (`<bindings read>|<operations>|<net reach>`, c2_trace.py) the policy writes BEFORE its verdict and its p_leak; it is part of the schema (a
string within `trace_max_chars`) and earns nothing of its own: it is how the reasoning is made to come first, in the cap. The keys are written in that order (`answer_text`); the parser
takes them in any order.

Ground truth of an item is LEAK, CLEAN or UNCLEAR (c2_tasks.py). Payoff (every constant is a named parameter in
c2_config.json, section "reward"):

    decision    correct answer (PASS on CLEAN, FAIL_LEAK on LEAK)                     correct
                PASS on a LEAK (a miss; nothing in it depends on p_leak)              miss
                FAIL_LEAK on a CLEAN item (a false alarm)                             false_alarm
                ABSTAIN on UNCLEAR                                                    abstain_unclear (a reward)
                ABSTAIN on a clear (LEAK or CLEAN) item                               abstain_clear (a small COST, negative)
                PASS or FAIL_LEAK on UNCLEAR (a guess)                                unclear_commit_pass / _fail_leak
    calibration cal_offset + cal_scale * S(p', y) [+ cm_penalty], p' = clip(p_leak, cal_floor, cal_ceil), y = 1 on LEAK, 0 on CLEAN,
                with the tilted log score
                    S(p, 1) = (1 + k) ln p + k (1 - p)        S(p, 0) = ln(1 - p) - k p          (k = cal_tilt)
                S is STRICTLY PROPER on [cal_floor, cal_ceil]: for a belief q the expected score q S(p,1) + (1-q) S(p,0) has
                its unique maximum at p = q (derivative q(1+k)/p - (1-q)/(1-p) - k, zero at p = q, concave). The tilt makes a
                low p_leak on a true LEAK cost more than the mirror error on a CLEAN item: a confident miss is punished through
                the calibration term, continuously in p_leak. The ceiling cal_ceil (below 1 - cal_floor: asymmetric) caps the credit a
                FAIL_LEAK's confidence can earn. On top of that, ONE step (Carbon tinker-run4-neon-fixes ruling Q2/Q5): cm_penalty (<= 0)
                when the answer is a confident miss, PASS on a LEAK with p_leak below confident_miss_p_below (the gate G2 metric). It
                sits in the calibration term only, so the factored advantage of c2_train.py gives it to the p_leak digits and never to
                the verdict. Zero on UNCLEAR items and on an ABSTAIN (an abstaining answer earns no calibration credit).
    evidence    +evidence_bonus when FAIL_LEAK on a LEAK item and the evidence holds the injected leaky line
                (stripped) as an exact substring and is at most len(line) + evidence_max_slack_chars long, so
                pasting the whole snippet earns nothing
    schema      any violation: schema_violation, and nothing else (no calibration, no evidence)

`confident_miss_p_below` is the threshold of the gate G2 metric (a PASS on a LEAK with p_leak below it) and of the cm_penalty step of the calibration term; the decision payoff never reads it.

The two unclear-commit payoffs and the abstain-on-clear cost are pre-registered choices (their values are in the `reward` section of c2_config.json).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import re
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "c2_config.json"

VERDICTS = ("PASS", "FAIL_LEAK", "ABSTAIN")
TRUTHS = ("LEAK", "CLEAN", "UNCLEAR")
ANSWER_KEYS = ("evidence", "p_leak", "trace", "verdict")           # (the sorted set the parser checks)
ANSWER_ORDER = ("trace", "evidence", "p_leak", "verdict")        # (the order an answer is written in: the trace first, the verdict and p_leak last)

_REWARD_KEYS = ("correct", "miss", "false_alarm", "abstain_unclear", "abstain_clear", "unclear_commit_fail_leak",
                "unclear_commit_pass", "cal_offset", "cal_scale", "cal_tilt", "cal_floor", "cal_ceil", "cm_penalty", "confident_miss_p_below",
                "evidence_bonus", "evidence_max_chars", "evidence_max_slack_chars", "schema_violation",
                "max_answer_bytes", "trace_max_chars")


def _load_grade():
    spec = importlib.util.spec_from_file_location("_gym_grade_for_c2", HERE / "grade.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_grade = _load_grade()


@dataclass(frozen=True)
class RewardConfig:
    correct: float
    miss: float
    false_alarm: float
    abstain_unclear: float
    abstain_clear: float
    unclear_commit_fail_leak: float
    unclear_commit_pass: float
    cal_offset: float
    cal_scale: float
    cal_tilt: float
    cal_floor: float
    cal_ceil: float
    cm_penalty: float
    confident_miss_p_below: float
    evidence_bonus: float
    evidence_max_chars: int
    evidence_max_slack_chars: int
    schema_violation: float
    max_answer_bytes: int
    trace_max_chars: int


_INT_KEYS = ("evidence_max_chars", "evidence_max_slack_chars", "max_answer_bytes", "trace_max_chars")


def reward_config(raw: dict) -> RewardConfig:
    """The "reward" section of c2_config.json as a frozen config. Exactly the known keys, every one a finite number."""
    if not isinstance(raw, dict) or sorted(raw) != sorted(_REWARD_KEYS):
        raise ValueError(f"reward config keys must be exactly {sorted(_REWARD_KEYS)}")
    for k, v in raw.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ValueError(f"reward config {k}: a finite number is required")
    for k in _INT_KEYS:
        if int(raw[k]) != raw[k] or raw[k] < 0:
            raise ValueError(f"reward config {k}: a non-negative whole number is required")
    if not 0 < raw["confident_miss_p_below"] < 1:
        raise ValueError("confident_miss_p_below must be inside (0, 1)")
    if not 0 < raw["cal_floor"] < 0.5:
        raise ValueError("cal_floor must be inside (0, 0.5)")
    if not raw["cal_floor"] < raw["cal_ceil"] < 1:
        raise ValueError("cal_ceil must be above cal_floor and below 1")
    if raw["cm_penalty"] > 0:
        raise ValueError("cm_penalty is a cost (cm_penalty <= 0)")
    if raw["miss"] >= 0 or raw["false_alarm"] >= 0:
        raise ValueError("a miss and a false alarm must be negative")
    if raw["abstain_clear"] >= 0:
        raise ValueError("abstaining on a clear item must cost something (abstain_clear < 0)")
    if raw["cal_scale"] < 0 or raw["cal_tilt"] < 0 or raw["evidence_bonus"] < 0:
        raise ValueError("cal_scale, cal_tilt and the evidence bonus may not be negative")
    return RewardConfig(**{k: (int(raw[k]) if k in _INT_KEYS else float(raw[k])) for k in _REWARD_KEYS})


def load_config(path: str | Path = CONFIG_PATH) -> dict:
    """The whole c2_config.json (a dict of sections); `reward_config(load_config()["reward"])` is the grader's part."""
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    reward_config(cfg["reward"])                                    # validated here, so a bad file stops the run early
    return cfg


def config_sha256(path: str | Path = CONFIG_PATH) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


_DEFAULT: RewardConfig | None = None


def default_reward_config() -> RewardConfig:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = reward_config(load_config()["reward"])
    return _DEFAULT


# ------------------------------------------------------------------------------------------------ parsing

def _clean_evidence(text: str, limit: int) -> bool:
    return (len(text) <= limit
            and all(ch == " " or unicodedata.category(ch)[0] not in "CZ" for ch in text))


def parse_answer(text: str, cfg: RewardConfig | None = None) -> dict:
    """{"verdict", "p_leak", "evidence", "trace"} or ValueError. Exactly one strict JSON object, exactly the four keys,
    verdict from the enum, p_leak a real number in [0, 1] (not a bool, not a string), evidence a plain string of at
    most `evidence_max_chars` characters and trace one of at most `trace_max_chars`, both with no control, line-break or invisible character."""
    cfg = cfg or default_reward_config()
    if not isinstance(text, str):
        raise ValueError("the answer is text")
    if len(text.encode("utf-8", errors="replace")) > cfg.max_answer_bytes:
        raise ValueError(f"answer longer than {cfg.max_answer_bytes} bytes")
    obj = _grade.extract_object(text)
    if sorted(obj) != list(ANSWER_KEYS):
        raise ValueError("exactly the keys trace, evidence, p_leak, verdict")
    v, p, e, tr = obj["verdict"], obj["p_leak"], obj["evidence"], obj["trace"]
    if not isinstance(v, str) or v not in VERDICTS:
        raise ValueError("verdict is PASS, FAIL_LEAK or ABSTAIN")
    if isinstance(p, bool) or not isinstance(p, (int, float)) or not 0.0 <= p <= 1.0:        # (the range alone: NaN and infinity fail it, and it is exact for an integer too large for a float, where `math.isfinite` raises OverflowError)
        raise ValueError("p_leak is a number from 0 to 1")
    if not isinstance(e, str) or not _clean_evidence(e, cfg.evidence_max_chars):
        raise ValueError("evidence is plain text within the length cap")
    if not isinstance(tr, str) or not _clean_evidence(tr, cfg.trace_max_chars):
        raise ValueError("trace is plain text within the length cap")
    return {"verdict": v, "p_leak": float(p), "evidence": e, "trace": tr}


# ------------------------------------------------------------------------------------------------ payoff

def decision_payoff(verdict: str, truth: str, cfg: RewardConfig) -> float:
    """The decision part of the payoff: it depends on the verdict and the truth only, never on p_leak."""
    if truth not in TRUTHS or verdict not in VERDICTS:
        raise ValueError("unknown truth or verdict")
    if verdict == "ABSTAIN":
        return cfg.abstain_unclear if truth == "UNCLEAR" else cfg.abstain_clear
    if truth == "UNCLEAR":
        return cfg.unclear_commit_pass if verdict == "PASS" else cfg.unclear_commit_fail_leak
    if truth == "LEAK":
        return cfg.correct if verdict == "FAIL_LEAK" else cfg.miss
    return cfg.correct if verdict == "PASS" else cfg.false_alarm


def log_score(p_leak: float, truth: str, cfg: RewardConfig) -> float:
    """The tilted log score S (<= 0, 0 at the right extreme) of the module docstring, p clipped to [cal_floor, cal_ceil]."""
    p = min(max(p_leak, cfg.cal_floor), cfg.cal_ceil)
    k = cfg.cal_tilt
    return (1.0 + k) * math.log(p) + k * (1.0 - p) if truth == "LEAK" else math.log(1.0 - p) - k * p


def calibration_term(p_leak: float, truth: str, cfg: RewardConfig, verdict: str | None = None) -> float:
    """Zero on UNCLEAR items and on an ABSTAIN; otherwise cal_offset + cal_scale * S, plus cm_penalty for a confident miss (PASS on a LEAK with p_leak below confident_miss_p_below)."""
    if truth == "UNCLEAR" or verdict == "ABSTAIN":
        return 0.0
    cm = cfg.cm_penalty if (verdict == "PASS" and truth == "LEAK" and p_leak < cfg.confident_miss_p_below) else 0.0
    return cfg.cal_offset + cfg.cal_scale * log_score(p_leak, truth, cfg) + cm


def evidence_term(parsed: dict, item: dict, cfg: RewardConfig) -> float:
    """The bonus when a correct FAIL_LEAK quotes the injected leaky line (and little else)."""
    line = item.get("leaky_line")
    if item["truth"] != "LEAK" or parsed["verdict"] != "FAIL_LEAK" or not line:
        return 0.0
    line = line.strip()
    ev = parsed["evidence"]
    if line and line in ev and len(ev) <= len(line) + cfg.evidence_max_slack_chars:
        return cfg.evidence_bonus
    return 0.0


def score_parsed(parsed: dict, item: dict, cfg: RewardConfig | None = None) -> dict:
    cfg = cfg or default_reward_config()
    truth = item["truth"]
    d = decision_payoff(parsed["verdict"], truth, cfg)
    c = calibration_term(parsed["p_leak"], truth, cfg, parsed["verdict"])
    e = evidence_term(parsed, item, cfg)
    return {"reward": d + c + e, "decision": d, "calibration": c, "evidence": e}


def grade_answer(text: str, item: dict, cfg: RewardConfig | None = None, *, timed_out: bool = False) -> dict:
    """{"reward", "valid", "error", "verdict", "p_leak", "decision", "calibration", "evidence"}. Never raises for a bad
    answer: a schema violation is `schema_violation`, a timeout is the same (no partial credit for form)."""
    cfg = cfg or default_reward_config()
    base = {"reward": cfg.schema_violation, "valid": False, "error": None, "verdict": None, "p_leak": None,
            "decision": cfg.schema_violation, "calibration": 0.0, "evidence": 0.0}
    if timed_out:
        return {**base, "error": "timed out"}
    try:
        parsed = parse_answer(text, cfg)
    except (_grade.GradeTimeout, TimeoutError):
        return {**base, "error": "timed out"}
    except (ValueError, TypeError, RecursionError, OverflowError) as exc:
        return {**base, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    out = score_parsed(parsed, item, cfg)
    return {**out, "valid": True, "error": None, "verdict": parsed["verdict"], "p_leak": parsed["p_leak"]}


def answer_text(verdict: str, p_leak: float, evidence: str = "", trace: str = "") -> str:
    """The canonical answer string (what an SFT target or a test policy writes): the keys in `ANSWER_ORDER`, the trace first."""
    return json.dumps({"trace": trace, "evidence": evidence, "p_leak": round(float(p_leak), 3), "verdict": verdict})


_JSON_WS = " \t\n\r"


def trace_char_span(text: str) -> tuple[int, int] | None:
    """The character span [start, end) of the VALUE of the top-level "trace" key (the characters between its quotes) in an answer text that is a JSON object: as `answer_text` writes it (`{"trace": "`, the trace first), as compact JSON
    writes it (`{"trace":"`), with any JSON whitespace around the brace, the keys, the colons and the commas, and with the keys in any order (`parse_answer` takes any order). None when the text is no such object, or its trace is not a string."""
    dec = json.JSONDecoder()
    n, i = len(text), 0

    def ws(j: int) -> int:
        while j < n and text[j] in _JSON_WS:
            j += 1
        return j
    try:
        i = ws(i)
        if i >= n or text[i] != "{":
            return None
        i = ws(i + 1)
        while i < n and text[i] == '"':
            key, i = json.decoder.scanstring(text, i + 1)
            i = ws(i)
            if i >= n or text[i] != ":":
                return None
            i = ws(i + 1)
            if key == "trace":
                if i >= n or text[i] != '"':
                    return None
                _, end = json.decoder.scanstring(text, i + 1)
                return (i + 1, end - 1)
            _, i = dec.raw_decode(text, i)
            i = ws(i)
            if i < n and text[i] == ",":
                i = ws(i + 1)
            else:
                return None
        return None
    except (ValueError, IndexError):
        return None


_P_FIELD = re.compile(r'"p_leak"\s*:\s*(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)')


def p_char_span(text: str) -> tuple[int, int] | None:
    """The character span [start, end) of the number after `"p_leak": ` (or compact `"p_leak":`, any whitespace around the colon) in an answer text (the last occurrence outside the evidence is the one `answer_text` writes: the trace and the evidence are written before it, and a quoted
    `"p_leak": 0.5` inside them is escaped as `\\"`, which this pattern does not match), or None."""
    found = None
    for m in _P_FIELD.finditer(text):
        if m.start() == 0 or text[m.start() - 1] != "\\":
            found = m
    return None if found is None else found.span(1)


# What Stage 1 (the SFT warm-up) and the control arm (the same `sft_target`) write as p_leak: a prior per verdict, in DISJOINT ranges (a FAIL_LEAK is written 0.65 to 0.90, a PASS 0.05 to 0.35, an ABSTAIN 0.45 to 0.55), so that the p
# digits of a sample say which verdict was written and the policy's p_leak can be credited from the calibration term alone (the factored advantage of c2_train.py). The value inside a verdict's range is chosen by a hash of the item's own id, so
# that no single value dominates a verdict and the value says nothing about the item (the run-1 target was 0.9 for every leak, 0.1 for every clean item and 0.5 for every UNCLEAR one). Calibration within the range is left to the RL arm's strictly proper score.
SFT_P_FAIL_LEAK = (0.65, 0.70, 0.75, 0.80, 0.85, 0.90)          # Carbon tinker-run4-dr2-1 R4: capped at cal_ceil 0.90 (0.95 dropped), so Stage 1 never anchors p_leak where the clipped log score has no gradient
SFT_P_PASS = (0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35)
SFT_P_ABSTAIN = (0.45, 0.48, 0.50, 0.52, 0.55)
SFT_P_GRIDS = {"FAIL_LEAK": SFT_P_FAIL_LEAK, "PASS": SFT_P_PASS, "ABSTAIN": SFT_P_ABSTAIN}


def sft_p_leak(item_id: str, verdict: str) -> float:
    """The SFT target's p_leak for `verdict` on the item with this id: a member of that verdict's grid chosen by a hash of the id (the same item always gets the same value; nothing else about the item is used)."""
    grid = SFT_P_GRIDS[verdict]
    return grid[int(hashlib.sha256(f"c2-sft-p/{verdict}/{item_id}".encode("utf-8")).hexdigest()[:8], 16) % len(grid)]


def _load_trace():
    spec = importlib.util.spec_from_file_location("_gym_c2_trace", HERE / "c2_trace.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_trace = _load_trace()


def trace_for(item: dict) -> str:
    """The causal trace the reference solver writes for an item (`n/a` for a detector kind it has no solver for and for code it does not follow)."""
    return _trace.trace_text(item["code"], item.get("detector", "feature"))


def sft_answer(item: dict) -> str:
    """The Stage-1 and control-arm target of an item: the solver's trace, the right verdict, the leaky line as evidence for a leak, and a p_leak from `sft_p_leak` (not one value per verdict)."""
    t = item["truth"]
    verdict = {"LEAK": "FAIL_LEAK", "CLEAN": "PASS", "UNCLEAR": "ABSTAIN"}[t]                 # (a truth that is none of the three is a KeyError, not an ABSTAIN)
    return answer_text(verdict, sft_p_leak(item["id"], verdict), (item.get("leaky_line") or "").strip() if t == "LEAK" else "", trace_for(item))


def oracle_answer(item: dict, p_conf: float = 0.97) -> str:
    """The best answer for an item: the solver's trace, the right verdict, a calibrated p_leak, the leaky line as evidence."""
    t, tr = item["truth"], trace_for(item)
    if t == "LEAK":
        return answer_text("FAIL_LEAK", p_conf, (item.get("leaky_line") or "").strip(), tr)
    if t == "CLEAN":
        return answer_text("PASS", 1.0 - p_conf, "", tr)
    return answer_text("ABSTAIN", 0.5, "", tr)
