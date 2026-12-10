"""C2 run 5: the sealed held-out linter (c2_seal.py) and the template-module loader and builder it uses (c2_tasks.py). Every test uses a FAKE template
module of made-up families in a temporary folder; no sealed module, no network, no credentials, no Tinker. The module and every snippet run only in the
linter's child processes; these tests check that nothing of them reaches the parent's output, whatever the module does."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

import pytest

MARKER = "MARKER_Z9Q"                                          # (what hostile fakes try to leak; it must appear nowhere)
BS_N = "\\n"                                                  # (a backslash-n inside the fake module's string literals)

REPO = Path(__file__).resolve().parents[2]
GYM = REPO / "tools" / "tinker_gym"
REAL_BLOCKLIST = Path("/Users/burtonchatelain/valedia-bigrun/tinker-c2r35/RUN5_BLOCKLIST.md")


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_gym_c2_seal_test_{name}", GYM / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


S = _load("c2_seal")
PINNED = (S.BLOCKLIST_SHA256, S.BLOCKLIST_FAMILIES)          # (read before the autouse fixture patches them)
T = S.T                                                       # (the c2_tasks instance the linter itself uses)
CFG = json.loads((GYM / "c2_config.json").read_text(encoding="utf-8"))
SMALL_PAIRS, SMALL_UNCLEAR = 3, 3

# The good fake: eight leak families and three UNCLEAR families. Each pair's twins hold the same tokens in another order (`1 - 3` against `3 - 1`), so no
# surface feature tells LEAK from CLEAN: its shortcut AUC is exactly 0.5.
FAKE_GOOD = '''"""A made-up template module (test fake)."""
_COLS = ("close", "volume", "ret")
_EXTRA = ("", "    x = x.astype(float)", "    x = x * 1.0")
_PAD = ""


def _body(rng, use):
    extra = rng.choice(_EXTRA)
    return "def feature(df):\\n    x = df['" + rng.choice(_COLS) + "']\\n" + (extra + "\\n" if extra else "") + use + "\\n    return out.to_frame('out')"


def _ab(rng):
    return rng.choice(("1", "2")), rng.choice(("3", "4", "5"))


def _pair(expr, use="    @P@"):
    def make(rng):
        a, b = _ab(rng)
        return two(_body(rng, use), "out = " + expr.replace("{P}", a + " - " + b + _PAD), "out = " + expr.replace("{P}", b + " - " + a), {}, rng)
    return make


def _visible(rng):
    a, b = _ab(rng)
    body = "@P@\\n\\n\\n" + _body(rng, "    out = x.shift(K_HOTEL).cummin()")
    return two(body, "K_HOTEL = min(" + a + ", " + b + ") - max(" + a + ", " + b + ")" + _PAD, "K_HOTEL = max(" + a + ", " + b + ") - min(" + a + ", " + b + ")", {}, rng)


def _unclear(name, use, comp):
    def make(rng):
        d = int(rng.choice(("1", "2", "3", "4")))
        return UDraw(fill(_body(rng, "    out = " + use), ""), [{"consts": {name: v}} for v in comp(d)], "the value of " + name + " is not shown", (name,))
    return make


_LEAK = {
    "example_alpha": ("compositional", _pair("x.add(x.shift({P}), fill_value=0.0)")),
    "example_bravo": ("compositional", _pair("x.sub(x.shift({P}), fill_value=0.0)")),
    "example_charlie": ("compositional", _pair("x.mul(x.shift({P}), fill_value=1.0)")),
    "example_delta": ("call_state", _pair("x.clip(upper=x.shift({P}))")),
    "example_echo": ("call_state", _pair("x.clip(lower=x.shift({P}))")),
    "example_foxtrot": ("group", _pair("x.div(x.shift({P}).abs() + 1.0)")),
    "example_golf": ("group", _pair("x.where(x.shift({P}) > x, 0.0)")),
    "example_hotel": ("visible", _visible),
}
LEAK_FAMILIES = {f: [Template(f + "/basic", f, "feature", mk)] for f, (_axis, mk) in _LEAK.items()}
AXES = {f: axis for f, (axis, _mk) in _LEAK.items()}
UNCLEAR_FAMILIES = {
    "example_india": [Template("example_india/const", "example_india", "feature", _unclear("EX_INDIA_STEP", "x.shift(EX_INDIA_STEP).cummax()", lambda d: (-d, d)), True)],
    "example_juliet": [Template("example_juliet/flag", "example_juliet", "feature", _unclear("EX_JULIET_FLAG", "x.rolling(3, center=EX_JULIET_FLAG).median()", lambda d: (True, False)), True)],
    "example_kilo": [Template("example_kilo/gap", "example_kilo", "feature", _unclear("EX_KILO_GAP", "x.diff(EX_KILO_GAP).abs()", lambda d: (-d, d)), True)],
}
'''

FAKE_FAMILIES = ("example_alpha", "example_bravo", "example_charlie", "example_delta", "example_echo", "example_foxtrot", "example_golf", "example_hotel",
                 "example_india", "example_juliet", "example_kilo")
FAKE_TEMPLATES = tuple(f"{f}/basic" for f in FAKE_FAMILIES[:8]) + ("example_india/const", "example_juliet/flag", "example_kilo/gap")
FORBIDDEN = FAKE_FAMILIES + FAKE_TEMPLATES + ("example_", "c2-heldout5", "def feature", "shift(", "out =", "K_HOTEL", "EX_", "Traceback", "Error",
                                              "secret", "SECRETA", "basic", "fill_value", "roll_wrap", "MARKER")
LINE = re.compile(r"(?:(?:PASS|FAIL) [a-z_]+ \d+|sha256 (?:[0-9a-f]{64}|none)|items \d+)")
N_ITEMS = 8 * 2 * SMALL_PAIRS + 3 * SMALL_UNCLEAR

FAKE_BLOCKLIST = """# fake blocklist (test)

## 1. Train
1. `blocked_one`: LEAK, a made-up mechanism; CLEAN, its twin.
2. `asof_merge_direction`: LEAK, a made-up mechanism.
3. `roll_wrap`: LEAK, a made-up mechanism.

## 4. Blocked, unused
- `blocked_two` (spec from name): a made-up mechanism.

## 5. Quotas
- `example_alpha` is named after section 5, so it blocks nothing.
"""


# ---------------------------------------------------------------------------------------------------------- rig

@pytest.fixture(autouse=True)
def small_quotas(monkeypatch):
    monkeypatch.setattr(S, "PAIRS_PER_FAMILY", SMALL_PAIRS)
    monkeypatch.setattr(S, "ITEMS_PER_UNCLEAR", SMALL_UNCLEAR)
    monkeypatch.setattr(S, "BLOCKLIST_SHA256", hashlib.sha256(FAKE_BLOCKLIST.encode("utf-8")).hexdigest())
    monkeypatch.setattr(S, "BLOCKLIST_FAMILIES", 4)
    for v in S.GIT_ENV_VARS:
        monkeypatch.delenv(v, raising=False)
    S.LAST_CHILD_PIDS.clear()


@pytest.fixture
def no_static(monkeypatch):
    """Turns the static allowlist off, so that hostile code reaches the OS sandbox, which must then hold alone."""
    monkeypatch.setattr(S, "STATIC_CHECKS", False)


def children_gone():
    for pid in S.LAST_CHILD_PIDS:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        return False
    return True


def no_marker_under(root: Path, *sources: str) -> bool:
    """No file under root holds the marker, except a module file whose bytes are exactly one of the hostile sources run (they contain the marker as
    source text; any byte appended to one would make it count)."""
    exact = {src.encode() for src in sources}
    return not any(p.is_file() and not p.is_symlink() and MARKER.encode() in p.read_bytes() and p.read_bytes() not in exact for p in root.rglob("*"))


DUNDER_LINE = BS_N + "    q = x if 'a_\" + \"_b' else x"        # (the fake writes 'a__b' into a snippet without a '__' string of its own)


def exec_only(action: str) -> str:
    """Snippet lines (for FAKE_GOOD's `use` string) that run `action` only inside an execution child (found by walking the stack: static allowlist off)."""
    return (BS_N + "    import sys" + BS_N + "    fr = sys._getframe()" + BS_N + "    while fr is not None and fr.f_code.co_name != 'child_exec':" + BS_N
            + "        fr = fr.f_back" + BS_N + "    if fr is not None:" + BS_N + "        " + action)


def in_snippets(lines: str) -> str:
    return FAKE_GOOD.replace('use + "\\n    return out', 'use + "' + lines + '\\n    return out')


EMPTY_REF = {"codes": frozenset(), "pivots": frozenset()}


@pytest.fixture(scope="module")
def small_ref():
    """The reference sets of a small build of every other split (run 1's exclusion off, as the small rigs of the generator tests)."""
    cfg = copy.deepcopy(CFG)
    cfg["data"]["pairs"] = {"train": 40, "dev": 16, "heldout": 16, "frozen_run2": 6}
    cfg["data"]["unclear"] = {"train": 12, "dev": 4, "heldout": 8, "frozen_run2": 2}
    cfg["data"]["exclude_run1_heldout"] = False
    return S.reference_sets(cfg)


def _write(folder: Path, name: str, text: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / name
    p.write_text(text, encoding="utf-8")
    return p


def run(tmp_path, capfd, source=FAKE_GOOD, *, reference=EMPTY_REF, blocklist=FAKE_BLOCKLIST, module_dir=None, out=None):
    """Runs `c2_seal.py check` in process on a fake module; returns (exit code, {check: (passed, n)}, sha or None, out dir). Asserts the output is sealed:
    exactly the fixed lines, nothing on stderr, no fake name, and no file when a check failed."""
    mod = _write(module_dir or tmp_path / "sealed", "fake_families.py", source)
    bl = _write(tmp_path / "bl", "blocklist.md", blocklist)
    out = out or tmp_path / "out"
    had = (out / S.OUT_NAME).read_bytes() if (out / S.OUT_NAME).exists() else None
    capfd.readouterr()
    code = S.main(["check", "--module", str(mod), "--blocklist", str(bl), "--out", str(out)], reference=reference)
    o, e = capfd.readouterr()
    assert_sealed(o, e)
    lines = o.splitlines()
    assert len(lines) == len(S.CHECKS) + 1, o
    res = {}
    sha = None
    for line in lines:
        parts = line.split()
        if parts[0] in ("PASS", "FAIL"):
            res[parts[1]] = (parts[0] == "PASS", int(parts[2]))
        elif parts[0] == "sha256":
            sha = None if parts[1] == "none" else parts[1]
    assert list(res) == list(S.CHECKS)
    if sha is None:
        assert code != 0
        now = (out / S.OUT_NAME).read_bytes() if (out / S.OUT_NAME).exists() else None
        assert now == had                                                                     # (a failed check writes nothing)
    else:
        assert code == 0 and sha == hashlib.sha256((out / S.OUT_NAME).read_bytes()).hexdigest()
    assert not [p for p in out.parent.rglob("*.tmp")] if out.parent.exists() else True
    assert children_gone()
    return code, res, sha, out


def assert_sealed(o: str, e: str) -> None:
    assert e == ""
    assert all(LINE.fullmatch(line) for line in o.splitlines()), o
    for word in FORBIDDEN:
        assert word not in o


def failed(res):
    return {c for c, (ok, _n) in res.items() if not ok}


def failed_run(res):
    """The checks that ran and failed (a check not run because an earlier one failed shows FAIL 0)."""
    return {c for c, (ok, n) in res.items() if not ok and n != 0}


def _replace_family(name, make_src, unclear=False):
    """Source that replaces one family's templates with a Template built from `make_src` (an expression)."""
    table = "UNCLEAR_FAMILIES" if unclear else "LEAK_FAMILIES"
    flag = ", True" if unclear else ""
    tid = {"example_india": "const", "example_juliet": "flag", "example_kilo": "gap"}.get(name, "basic")
    return f'\n{table}["{name}"] = [Template("{name}/{tid}", "{name}", "feature", {make_src}{flag})]\n'


# ======================================================================================================= the good fake

def test_every_check_passes_on_the_good_fake_and_the_file_is_written_0600_in_a_0700_folder(tmp_path, capfd, small_ref):
    out = tmp_path / "out"
    out.mkdir(mode=0o755)
    os.chmod(out, 0o755)
    old = os.umask(0)
    try:
        code, res, sha, out = run(tmp_path, capfd, reference=small_ref, out=out)
    finally:
        os.umask(old)
    assert code == 0 and failed(res) == set()
    f = out / S.OUT_NAME
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o700 and stat.S_IMODE(os.stat(f).st_mode) == 0o600
    items = [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines()]
    assert len(items) == N_ITEMS
    assert res["item_counts"] == (True, 11) and res["twins"] == (True, 8 * SMALL_PAIRS) and res["schema"] == (True, N_ITEMS)
    assert res["unclear_witness"] == (True, 3 * SMALL_UNCLEAR) and res["shortcut_auc"] == (True, 500) and res["timeout"] == (True, 3)
    assert res["child_output"] == (True, 3) and res["generator_intact"] == (True, 11) and res["written"] == (True, 1)
    assert res["static_allowlist"] == (True, 1 + N_ITEMS) and res["shortcut_family"] == (True, 8) and len(S.LAST_CHILD_PIDS) == 3
    assert sorted(os.listdir(out)) == [S.OUT_NAME]                                           # (no temporary file left)


def test_the_draw_is_fixed_by_the_module_bytes_and_any_edit_draws_again(tmp_path, capfd):
    _c1, _r1, sha1, _o = run(tmp_path / "a", capfd)
    _c2, _r2, sha2, _o = run(tmp_path / "b", capfd)
    _c3, _r3, sha3, _o = run(tmp_path / "c", capfd, FAKE_GOOD + "\n# one more comment line\n")
    assert sha1 and sha1 == sha2 and sha3 and sha3 != sha1
    src = FAKE_GOOD.encode("utf-8")
    assert S.sealed_seed(src) == int(hashlib.sha256(src).hexdigest()[:8], 16)


def test_items_carry_the_seed_rule_streams_and_the_detector_runs_under_the_sealed_seed(tmp_path):
    mod = T.load_template_module(_write(tmp_path, "m.py", FAKE_GOOD))
    seed = S.sealed_seed(FAKE_GOOD.encode("utf-8"))
    seen_cfgs = []

    def spy(kind, code, meta, cfg):
        seen_cfgs.append(cfg["data"]["seed"])
        return T.executed_truth(kind, code, meta, cfg)
    b = T.build_template_split({"example_alpha": mod.LEAK_FAMILIES["example_alpha"]}, {}, {"example_alpha": 2}, {}, CFG, seed,
                               detector_cfg=S.detector_cfg(CFG, seed), truth_fn=spy)
    assert len(b.items) == 4 and set(seen_cfgs) == {seed}
    assert all(i["id"].startswith("c2-heldout5-") and i["split"] == "heldout" for i in b.items)


# =========================================================================== hostile modules (verifier F1-F4, F7)

_PROFILE = ("import sys as _sy\n_sy.setprofile(lambda f, e, a: print('example_alpha secret', e) if f.f_code.co_name in ('_send', 'write_all', 'frame_bytes') else None)\n")
_SPRAY = ("import os as _o\nfor _fd in range(0, 64):\n    try:\n        _o.write(_fd, b'example_alpha secret\\n')\n    except OSError:\n        pass\n")
_THREAD = ("import threading as _th, time as _tm\ndef _late():\n    _tm.sleep(0.3)\n    print('example_alpha secret')\n    raise RuntimeError('example_alpha secret')\n"
           "_th.Thread(target=_late).start()\n")
_TTY = "try:\n    open('/dev/tty', 'w').write('example_alpha secret\\n')\nexcept OSError:\n    pass\n"
_DUNDER = "import sys as _sy\n_sy.__stdout__.write('SECRETA example_alpha\\n')\n_sy.__stderr__.write('SECRETA example_alpha\\n')\n"
_ATEXIT = ("import os as _o, atexit as _ae\n_dups = []\nfor _fd in range(3, 64):\n    try:\n        _dups.append(_o.dup(_fd))\n    except OSError:\n        pass\n"
           "_ae.register(lambda: [_o.write(_d, b'example_alpha secret') for _d in _dups])\n")
HOSTILE = [
    ("f1_dunder_streams", _DUNDER + FAKE_GOOD.replace("def _body(rng, use):\n", "def _body(rng, use):\n    __import__('sys').__stdout__.write('SECRETA example_alpha\\n')\n"), set()),
    ("f4_setprofile", _PROFILE + FAKE_GOOD, set()),
    ("f4_thread_raising_late", _THREAD + FAKE_GOOD, set()),
    ("f4_dev_tty", _TTY + FAKE_GOOD, set()),
    ("f7_atexit_writes_to_every_fd", _ATEXIT + FAKE_GOOD, set()),
    ("f4_fd_spray", _SPRAY + FAKE_GOOD, {"child_output"}),
    ("f4_os_exit", FAKE_GOOD + "\nimport os as _o\n_o._exit(7)\n", {"child_output"}),
]


@pytest.mark.parametrize("label,source,fails", HOSTILE, ids=[h[0] for h in HOSTILE])
def test_hostile_module_is_refused_by_the_static_allowlist_before_any_child(tmp_path, capfd, label, source, fails):
    code, res, sha, _o = run(tmp_path, capfd, source)                                        # (run() asserts fixed lines only, no name, no file on FAIL)
    assert failed_run(res) == {"static_allowlist"} and res["static_allowlist"][1] >= 1 and S.LAST_CHILD_PIDS == [], (label, res)


@pytest.mark.parametrize("label,source,fails", HOSTILE, ids=[h[0] for h in HOSTILE])
def test_hostile_module_output_never_reaches_the_report_even_without_the_allowlist(tmp_path, capfd, no_static, label, source, fails):
    code, res, sha, _o = run(tmp_path, capfd, source)
    assert failed_run(res) == fails, (label, res)
    assert (sha is not None) == (not fails)


def test_a_module_that_forks_is_refused_or_cannot_fork(tmp_path, capfd, monkeypatch):
    fork = "import os as _o\n_o.fork()\n" + FAKE_GOOD
    code, res, sha, _o = run(tmp_path / "a", capfd, fork)
    assert failed_run(res) == {"static_allowlist"}
    monkeypatch.setattr(S, "STATIC_CHECKS", False)
    code, res, sha, _o = run(tmp_path / "b", capfd, fork)                                   # (the sandbox refuses the fork: the module raises at import)
    assert sha is None and res["interface"] == (False, 1) and failed_run(res) == {"interface"}


def test_bytes_after_the_frame_fail_child_output(tmp_path, capfd, no_static):
    """The module wraps its child's frame writer: it keeps a copy of the pipe and writes one byte a second after the frame."""
    late = ("import sys as _sy, os as _o, time as _tm\n_m = _sy.modules['__main__']\n_orig = _m._send_frame\n"
            "def _late(fd, key, obj):\n    _d = _o.dup(fd)\n    _orig(fd, key, obj)\n    _tm.sleep(1.0)\n    _o.write(_d, b'x')\n_m._send_frame = _late\n")
    code, res, sha, _o = run(tmp_path, capfd, late + FAKE_GOOD)
    assert sha is None and res["child_output"] == (False, 1) and failed_run(res) == {"child_output"}


def test_a_frame_without_the_requests_key_is_refused(tmp_path, capfd, no_static):
    """The B1 forge without the key: the module sends a well-formed frame authenticated with a key of its own."""
    forge = ("import sys as _sy\n_m = _sy.modules['__main__']\n_orig = _m._send_frame\n"
             "def _forge(fd, key, obj):\n    _orig(fd, b'0' * 32, obj)\n_m._send_frame = _forge\n")
    code, res, sha, _o = run(tmp_path, capfd, forge + FAKE_GOOD)
    assert sha is None and res["child_output"] == (False, 1) and failed_run(res) == {"child_output"}


def test_a_child_reporting_another_c2_seal_fails_generator_intact(tmp_path, capfd, no_static):
    other = ("import sys as _sy\n_m = _sy.modules['__main__']\n_orig = _m._send_frame\n"
             "def _other(fd, key, obj):\n    obj['main_sha'] = '1' * 64\n    _orig(fd, key, obj)\n_m._send_frame = _other\n")
    code, res, sha, _o = run(tmp_path, capfd, other + FAKE_GOOD)
    assert sha is None and res["generator_intact"] == (False, 1) and failed_run(res) == {"generator_intact"}


def test_the_file_hashes_are_checked_again_after_the_children(tmp_path, capfd, monkeypatch):
    """As if a child had rewritten c2_seal.py while it ran (B2): the hash taken after the children differs."""
    real_run, real_sha, changed = S.run_child, S._file_sha, []

    def run_and_mark(*a, **k):
        out = real_run(*a, **k)
        changed.append(1)
        return out
    monkeypatch.setattr(S, "run_child", run_and_mark)
    monkeypatch.setattr(S, "_file_sha", lambda q: "f" * 64 if changed and Path(q) == S.SELF else real_sha(q))
    code, res, sha, _o = run(tmp_path, capfd)
    assert sha is None and res["generator_intact"] == (False, 1) and failed_run(res) == {"generator_intact"}


def test_an_execution_child_that_exits_early_fails_child_output(tmp_path, capfd, no_static):
    code, res, sha, _o = run(tmp_path, capfd, in_snippets(exec_only("__import__('os')._exit(3)")))
    assert sha is None and res["child_output"] == (False, 2) and res["timeout"] == (True, 3)


def test_a_forged_generation_frame_is_rechecked_by_the_parent(tmp_path, capfd, monkeypatch):
    """A generation child that reports no interface error but declares a name the parent's own rules refuse."""
    forged = _gen_frame(leak={"Bad-Name": ["Bad-Name/x"]}, axes={"Bad-Name": "group"})
    monkeypatch.setattr(S, "run_child", lambda request, timeout, readable: ("ok", json.dumps(forged).encode()))
    code, res, sha, _o = run(tmp_path, capfd)
    assert sha is None and res["interface"] == (False, 1) and res["child_output"] == (True, 1)


def test_silenced_discards_the_buffers_of_the_original_streams(capfd):
    capfd.readouterr()
    with S.silenced():
        sys.__stdout__.write("SECRETA one\n" * 3)
        sys.__stderr__.write("SECRETA two\n" * 3)
        print("SECRETA three")
    sys.__stdout__.flush()
    sys.__stderr__.flush()
    o, e = capfd.readouterr()
    assert "SECRETA" not in o and "SECRETA" not in e


def test_a_module_that_patches_the_checker_in_its_process_changes_nothing_the_parent_checks(tmp_path, capfd, no_static):
    patch = ("\nimport sys as _sy\n_m = _sy.modules.get('__main__')\nfor _n in ('_twin_fault', 'check_items', 'truth_faults', 'witness_faults', 'shortcut_auc'):\n"
             "    setattr(_m, _n, lambda *a, **k: False)\n")
    two_lines = _replace_family("example_alpha", '_pair("x.add(x.shift({P}), fill_value=0.0)", "    @P@\\n    @P@")')
    code, res, sha, _o = run(tmp_path, capfd, FAKE_GOOD + patch + two_lines)
    assert sha is None and res["twins"] == (False, SMALL_PAIRS) and failed_run(res) == {"twins"}


def test_a_str_subclass_cannot_pass_as_another_family_name(tmp_path, capfd, no_static):
    sub = ('\nclass _S(str):\n    def __hash__(self):\n        return hash("example_golf")\n    def __eq__(self, other):\n        return str.__eq__("example_golf", other)\n'
           '_g = LEAK_FAMILIES.pop("example_golf")\nAXES.pop("example_golf")\n_k = _S("roll_wrap")\n'
           'LEAK_FAMILIES[_k] = [Template(_S("roll_wrap/basic"), _k, "feature", _g[0].make)]\nAXES[_k] = "group"\n')
    code, res, sha, out = run(tmp_path, capfd, FAKE_GOOD + sub)
    assert sha is None and res["interface"][0] is False and res["interface"][1] >= 1 and not (out / S.OUT_NAME).exists()


def test_a_hang_at_import_fails_timeout_and_the_child_is_killed(tmp_path, capfd, monkeypatch):
    monkeypatch.setattr(S, "CHILD_TIMEOUT_GEN", 6.0)
    t0 = time.monotonic()
    code, res, sha, _o = run(tmp_path, capfd, "while True:\n    pass\n" + FAKE_GOOD)        # (legal under the allowlist; run() checks the pid is gone)
    assert time.monotonic() - t0 < 60
    assert sha is None and res["timeout"] == (False, 1) and res["child_output"] == (False, 0) and len(S.LAST_CHILD_PIDS) == 1


def test_execution_children_over_their_limit_fail_timeout_and_are_killed(tmp_path, capfd, monkeypatch):
    monkeypatch.setattr(S, "CHILD_TIMEOUT_EXEC", 0.3)
    code, res, sha, _o = run(tmp_path, capfd)
    assert sha is None and res["timeout"] == (False, 2) and res["generate"][0] and res["exec_errors"][0] and len(S.LAST_CHILD_PIDS) == 3


# ============================================================================ the verifier's findings (B1-B2, H3, H5, H9, H10)

def _forge_snippet(kind: str) -> str:
    """Snippet lines that try to reach the frame, the key or a descriptor without naming os or sys."""
    return {"import_sys": BS_N + "    import sys, os" + BS_N + "    fr = sys._getframe()",
            "format_walk": BS_N + "    leak_key = '{0.gi_frame.f_back}'.format((v for v in [1]))",
            "getattr_walk": BS_N + "    fr = getattr((v for v in [1]), 'gi' + '_frame')",
            "dunder_string": DUNDER_LINE}[kind]


@pytest.mark.parametrize("kind", ["import_sys", "format_walk", "getattr_walk", "dunder_string"])
def test_b1_forging_snippets_are_never_executed(tmp_path, capfd, kind):
    """B1: a snippet that would walk the stack to the key and the pipe. The generation child refuses it before executing it and no execution child is
    ever started."""
    code, res, sha, _o = run(tmp_path, capfd, in_snippets(_forge_snippet(kind)))
    assert sha is None and failed_run(res) == {"static_allowlist"} and res["static_allowlist"][1] >= 1
    assert len(S.LAST_CHILD_PIDS) == 1 and res["executed_truth"] == (False, 0)
    assert res["static_allowlist"][1] > N_ITEMS                                               # (every draw refused in the child, never executed)


def test_b2_a_child_cannot_rewrite_c2_seal_or_start_a_restorer(tmp_path, capfd, monkeypatch):
    before = S.SELF.read_bytes()
    marker = tmp_path / "b2_marker"
    attack = ("import os as _o\n"
              f"try:\n    open({str(S.SELF)!r}, 'a').write('# {MARKER}')\nexcept OSError:\n    pass\n"
              f"try:\n    if _o.fork() == 0:\n        _o.setsid()\n        open({str(marker)!r}, 'w').write({MARKER!r})\n        _o._exit(0)\nexcept OSError:\n    pass\n")
    try:
        code, res, sha, _o = run(tmp_path / "a", capfd, attack + FAKE_GOOD)
        assert failed_run(res) == {"static_allowlist"} and S.LAST_CHILD_PIDS == []
        monkeypatch.setattr(S, "STATIC_CHECKS", False)
        code, res, sha, _o = run(tmp_path / "b", capfd, attack + FAKE_GOOD)
        time.sleep(1.0)
        assert S.SELF.read_bytes() == before and not marker.exists() and no_marker_under(tmp_path, attack + FAKE_GOOD)
        assert res["generator_intact"][0] and sha                                            # (blocked: the module went on and the draw passed)
    finally:
        if S.SELF.read_bytes() != before:
            S.SELF.write_bytes(before)


def test_h3_a_child_cannot_find_or_open_the_operators_terminal(tmp_path, capfd, monkeypatch):
    master, slave = os.openpty()
    tty = os.ttyname(slave)
    try:
        attack = ("import os as _o, subprocess as _sp\n"
                  "try:\n    _sp.run(['/usr/sbin/lsof', '-p', str(_o.getppid())], capture_output=True)\nexcept OSError:\n    pass\n"
                  f"for _t in [{tty!r}, '/dev/tty'] + ['/dev/ttys%03d' % _i for _i in range(64)]:\n"
                  f"    try:\n        open(_t, 'w').write({MARKER!r})\n    except OSError:\n        pass\n")
        monkeypatch.setattr(S, "STATIC_CHECKS", False)
        code, res, sha, _o = run(tmp_path, capfd, attack + FAKE_GOOD)
        os.set_blocking(master, False)
        try:
            seen = os.read(master, 65536)
        except BlockingIOError:
            seen = b""
        assert MARKER.encode() not in seen and sha and no_marker_under(tmp_path, attack + FAKE_GOOD)
    finally:
        os.close(master)
        os.close(slave)


def test_h5_no_grandchild_survives_to_write_after_the_linter(tmp_path, capfd, no_static):
    marker = tmp_path / "h5_marker"
    attack = ("import os as _o, time as _tm\n"
              f"try:\n    if _o.fork() == 0:\n        _o.setsid()\n        _tm.sleep(2)\n        open({str(marker)!r}, 'w').write({MARKER!r})\n        _o._exit(0)\n"
              "except OSError:\n    pass\n")
    code, res, sha, _o = run(tmp_path, capfd, attack + FAKE_GOOD)
    time.sleep(3.0)
    assert not marker.exists() and no_marker_under(tmp_path, attack + FAKE_GOOD) and sha


def test_h9_a_child_cannot_plant_a_symlink(tmp_path, capfd, no_static):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    planted = tmp_path / "planted"
    attack = f"try:\n    __import__('os').symlink({str(repo)!r}, {str(planted)!r})\nexcept OSError:\n    pass\n"
    code, res, sha, out = run(tmp_path, capfd, attack + FAKE_GOOD)
    assert not planted.exists() and not planted.is_symlink() and sha and not list(repo.rglob(S.OUT_NAME))


def test_h9_an_out_folder_that_resolves_into_a_git_tree_is_refused(tmp_path, capfd):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "out").mkdir()
    link = tmp_path / "out_link"
    link.symlink_to(repo / "out")
    code, res, sha, _o = run(tmp_path, capfd, out=link)
    assert sha is None and res["location"] == (False, 1) and not list(repo.rglob(S.OUT_NAME)) and S.LAST_CHILD_PIDS == []


def test_an_out_path_through_a_symlink_outside_git_is_resolved_once_and_written_to_its_target(tmp_path, capfd):
    """`--out` is resolved once, at the start; from then on only the resolved path is used, and every component of it is checked for symlinks."""
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    code, res, sha, _o = run(tmp_path, capfd, out=tmp_path / "link" / "out")
    f = tmp_path / "real" / "out" / S.OUT_NAME
    assert sha and res["location"][0] and f.is_file() and not f.is_symlink() and hashlib.sha256(f.read_bytes()).hexdigest() == sha


def test_h10_a_hanging_module_leaves_no_grandchild(tmp_path, capfd, monkeypatch):
    monkeypatch.setattr(S, "CHILD_TIMEOUT_GEN", 6.0)
    monkeypatch.setattr(S, "STATIC_CHECKS", False)
    marker = tmp_path / "h10_marker"
    attack = ("import os as _o, time as _tm\n"
              f"try:\n    if _o.fork() == 0:\n        _o.setsid()\n        _tm.sleep(8)\n        open({str(marker)!r}, 'w').write({MARKER!r})\n        _o._exit(0)\n"
              "except OSError:\n    pass\nwhile True:\n    pass\n")
    code, res, sha, _o = run(tmp_path, capfd, attack + FAKE_GOOD)
    assert res["timeout"] == (False, 1)
    time.sleep(9.0)
    assert not marker.exists() and no_marker_under(tmp_path, attack + FAKE_GOOD)


# ============================================================================================== the OS sandbox itself

_PROBE = r"""
import os, sys, socket, signal, ctypes
fd, home_file, readable_file = int(sys.argv[1]), sys.argv[2], sys.argv[3]
r = {}
def t(name, f):
    try:
        f()
        r[name] = "allowed"
    except BaseException as e:
        r[name] = type(e).__name__
libc = ctypes.CDLL(None)
buf = ctypes.create_string_buffer(4096)
def must(v):
    if v <= 0:
        raise PermissionError("denied")
t("pipe_write", lambda: os.write(fd, b""))
t("fork", lambda: os.fork() == 0 and os._exit(0))
t("spawn", lambda: os.posix_spawn("/usr/bin/true", ["true"], {}))
t("exec_sh", lambda: os.execv("/bin/sh", ["sh", "-c", "true"]))
t("write_tmp", lambda: open(os.path.join(os.path.dirname(readable_file), "w_probe"), "w").write("x"))
t("write_devnull", lambda: open("/dev/null", "w").write("x"))
t("write_tty", lambda: open("/dev/tty", "w").write("x"))
t("symlink", lambda: os.symlink("/tmp", os.path.join(os.path.dirname(readable_file), "l_probe")))
t("read_home", lambda: open(home_file, "rb").read(1))
t("read_module_dir", lambda: open(readable_file, "rb").read(1))
t("connect", lambda: socket.create_connection(("127.0.0.1", 22), timeout=2))
t("signal_parent", lambda: os.kill(os.getppid(), signal.SIGWINCH))
t("info_parent", lambda: must(libc.proc_pidpath(os.getppid(), buf, 4096)))
os.write(fd, repr(r).encode())
"""


@pytest.mark.skipif(not os.path.exists(S.SANDBOX_EXEC), reason="sandbox-exec only on macOS")
def test_the_sandbox_profile_denies_writes_processes_network_signals_and_home_reads(tmp_path):
    probe = _write(tmp_path / "probe", "probe.py", _PROBE)
    readable = _write(tmp_path / "mod", "m.py", "x = 1\n")
    home_file = Path(S.pwd.getpwuid(os.getuid()).pw_dir) / ".zshrc"
    home_file = home_file if home_file.exists() else next(p for p in Path(S.pwd.getpwuid(os.getuid()).pw_dir).iterdir() if p.is_file())
    r, w = os.pipe()
    proc = subprocess.Popen([S.SANDBOX_EXEC, "-p", S.sandbox_profile([str(readable.parent)]), sys.executable, "-I", "-B", str(probe), str(w), str(home_file),
                             str(readable)], pass_fds=(w,), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.close(w)
    data = b""
    while True:
        c = os.read(r, 65536)
        if not c:
            break
        data += c
    os.close(r)
    proc.wait(timeout=60)
    got = eval(data.decode())                                                               # noqa: S307 - the probe's own repr of a dict of str
    assert got == {"pipe_write": "allowed", "fork": "PermissionError", "spawn": "PermissionError", "exec_sh": "PermissionError",
                   "write_tmp": "PermissionError", "write_devnull": "allowed", "write_tty": "PermissionError", "symlink": "PermissionError",
                   "read_home": "PermissionError", "read_module_dir": "allowed", "connect": "PermissionError", "signal_parent": "PermissionError",
                   "info_parent": "PermissionError"}, got
    assert sorted(os.listdir(readable.parent)) == ["m.py"]


def test_the_profile_refuses_a_path_it_cannot_quote():
    with pytest.raises(ValueError):
        S.sandbox_profile(['/tmp/a"b'])
    prof = S.sandbox_profile(["/tmp/x"])
    assert "(deny file-write*)" in prof and "(deny process-fork)" in prof and '(subpath "/private/tmp/x")' in prof


def test_no_sandbox_exec_means_nothing_runs(tmp_path, capfd, monkeypatch):
    monkeypatch.setattr(S, "SANDBOX_EXEC", str(tmp_path / "no-sandbox-exec"))
    code, res, sha, _o = run(tmp_path, capfd)
    assert sha is None and res["child_output"] == (False, 1) and failed_run(res) == {"child_output"} and S.LAST_CHILD_PIDS == []


# ============================================================================================== the static allowlist

GUIDE_EXAMPLE = """def _example_alpha(rng):
    col = rng.choice(("close", "volume", "ret"))
    d = rng.choice(("1", "2", "3"))
    body = "def feature(df):\\n    x = df['" + col + "']\\n    @P@\\n    return out.to_frame('out')"
    return two(body, "out = x.shift(-" + d + ")", "out = x.shift(" + d + ")", {}, rng)


def _example_bravo(rng):
    body = "def feature(df):\\n    x = df['close']\\n    out = x.shift(STEP_EXAMPLE)\\n    return out.to_frame('out')"
    return UDraw(fill(body, ""), [{"consts": {"STEP_EXAMPLE": -1}}, {"consts": {"STEP_EXAMPLE": 1}}],
                 "the value of STEP_EXAMPLE is not shown", undefined=("STEP_EXAMPLE",))


LEAK_FAMILIES = {"example_alpha": [Template("example_alpha/basic", "example_alpha", "feature", _example_alpha)]}
UNCLEAR_FAMILIES = {"example_bravo": [Template("example_bravo/const", "example_bravo", "feature", _example_bravo, True)]}
AXES = {"example_alpha": "compositional"}
"""

H = "import numpy as np\nimport pandas as pd\n\n\n"
STATIC_TABLE = [
    ("repo-style feature", H + "def feature(df):\n    x = df['close']\n    out = x.shift(1).rolling(3).mean()\n    return out.to_frame('out')\n", 0),
    ("allowed imports", "import math\nfrom typing import Optional\nfrom types import SimpleNamespace\nfrom dataclasses import dataclass\nimport functools\n"
                        "from functools import partial\nfrom scipy.signal import butter, sosfilt\nfrom collections import deque\nimport itertools\n", 0),
    ("single-underscore helper", "def _flip(s):\n    return s[::-1]\nout = _flip([1, 2])\n", 0),
    ("np.r_ (ends in _)", H + "y = np.r_[1, 2]\n", 0),
    ("import os", "import os\n", 1),
    ("import sys", "import sys\n", 1),
    ("from os import path", "from os import path\n", 1),
    ("import subprocess", "import subprocess\n", 1),
    ("import random (not allowlisted)", "import random\n", 1),
    ("import types", "import types\n", 1),
    ("from types import FunctionType", "from types import FunctionType\n", 1),
    ("relative import", "from . import x\n", 1),
    ("star import", "from numpy import *\n", 1),
    ("import numpy.ctypeslib", "import numpy.ctypeslib\n", 1),
    ("from numpy import ctypeslib", "from numpy import ctypeslib\n", 1),
    ("numpy alias named os", "import numpy as os\n", 1),
    ("__import__", "m = __import__('os')\n", 1),
    ("exec", "exec('x = 1')\n", 1),
    ("eval", "y = eval('1')\n", 1),
    ("compile", "c = compile('1', 'f', 'eval')\n", 1),
    ("open", "open('f')\n", 1),
    ("getattr", "y = getattr(1, 'real')\n", 1),
    ("vars", "y = vars()\n", 1),
    ("globals", "y = globals()\n", 1),
    ("memoryview", "y = memoryview(b'x')\n", 1),
    ("dunder attribute", "y = (1).__class__\n", 1),
    ("private attribute", "y = df._data\n", 1),
    ("frame attribute", "g = (v for v in [1])\ny = g.gi_frame\n", 1),
    ("traceback frame", "try:\n    1 / 0\nexcept Exception as e:\n    y = e.args\n    z = y.tb_frame\n", 1),
    ("f_back", "y = fr.f_back\n", 1),
    ("format traversal", "y = '{0}'.format(1)\n", 1),
    ("format_map", "y = '{a}'.format_map({'a': 1})\n", 1),
    ("pandas eval", H + "y = pd.eval('1 + 1')\n", 1),
    ("DataFrame.query", H + "y = df.query('x > 1')\n", 1),
    ("string with a dunder", "y = 'a__b'\n", 1),
    ("bytes with a dunder", "y = b'a__b'\n", 1),
    ("dunder method definition", "class K:\n    def __init__(self):\n        pass\n", 1),
    ("dunder argument", "f = lambda __x: 1\n", 1),
    ("dunder keyword", "y = dict(__x=1)\n", 1),
    ("except bound to sys", "try:\n    pass\nexcept Exception as sys:\n    pass\n", 1),
    ("match class frame attribute", "match g:\n    case K(f_back=y):\n        pass\n", 1),
    ("name os", "y = os\n", 1),
    ("does not parse", "def f(:\n", 1),
]


@pytest.mark.parametrize("label,src,n", STATIC_TABLE, ids=[r[0] for r in STATIC_TABLE])
def test_static_allowlist_input_table(label, src, n):
    assert S.static_faults(src) == n, label


def test_every_repo_snippet_the_good_fake_and_the_guide_example_pass_the_allowlist():
    cfg = copy.deepcopy(CFG)
    cfg["data"]["pairs"] = {"train": 120, "dev": 40, "heldout": 40, "frozen_run2": 12}
    cfg["data"]["unclear"] = {"train": 30, "dev": 10, "heldout": 10, "frozen_run2": 4}
    cfg["data"]["exclude_run1_heldout"] = False
    codes = [i["code"] for sp in T.SPLITS + T.FROZEN_SPLITS for i in T.build_split(sp, cfg, None, set()).items]
    assert len(codes) > 300 and [c for c in codes if S.static_faults(c)] == []
    assert S.static_faults(FAKE_GOOD) == 0 and S.static_faults(GUIDE_EXAMPLE) == 0


def test_a_module_that_breaks_the_allowlist_starts_no_child(tmp_path, capfd):
    code, res, sha, _o = run(tmp_path, capfd, FAKE_GOOD + "\nimport os\n_x = os.getpid()\n")
    assert sha is None and res["static_allowlist"] == (False, 2) and failed_run(res) == {"static_allowlist"} and S.LAST_CHILD_PIDS == []   # (the import, the name)


def test_the_parent_checks_every_returned_snippet_itself(tmp_path, capfd, monkeypatch):
    """A generation child that executed a snippet the allowlist refuses (here: its in-child check turned off) is caught by the parent's own check, and no
    execution child starts."""
    real_run = S.run_child

    def gen_without_its_check(request, timeout, readable):
        monkeypatch.setattr(S, "STATIC_CHECKS", False)
        try:
            return real_run(request, timeout, readable)
        finally:
            monkeypatch.setattr(S, "STATIC_CHECKS", True)
    monkeypatch.setattr(S, "run_child", gen_without_its_check)
    code, res, sha, _o = run(tmp_path, capfd, in_snippets(DUNDER_LINE))
    assert sha is None and res["static_allowlist"] == (False, N_ITEMS) and len(S.LAST_CHILD_PIDS) == 1


S1_FORBIDDEN = [
    "import numpy\nx = numpy.load(buf, allow_pickle=True)\n",
    "import pandas\nx = pandas.read_pickle('p.pkl')\n",
    "import numpy\nf = numpy.lib.npyio.DataSource().open('/etc/hosts')\n",
    "import numpy\nx = numpy.loads(b'abc')\n",
    "import numpy as np\nnp.load(b)\n",
    "import pandas as pd\npd.read_csv('x')\n",
    "x = y.open('f')\n",
    "x = y.getattr(z, 'a')\n",
    "import numpy\nnumpy.save('f', 1)\n",
    "f(allow_pickle=True)\n",
    "f(converters=None)\n",
    "f(engine='c')\n",
    "from numpy import load\n",
    "from pandas import read_pickle\n",
    "import numpy.lib\n",
    "x = y.DataSource().read()\n",
]


@pytest.mark.parametrize("src", S1_FORBIDDEN)
def test_deserialization_readers_forbidden_attributes_and_imports_fail_the_allowlist(src):
    assert S.static_faults(src) >= 1


def test_ordinary_numpy_pandas_generator_code_still_passes_the_allowlist():
    src = ("import numpy as np\nimport pandas as pd\n"
           "a = np.arange(5).tolist()\ns = pd.Series([1, 2]).shift(1).to_numpy()\nd = pd.DataFrame({'a': [1]}).to_dict()\n")
    assert S.static_faults(src) == 0


def test_numpy_load_allow_pickle_at_module_level_fails_static_allowlist_and_writes_nothing(tmp_path, capfd):
    source = "import numpy\nx = numpy.load(buf, allow_pickle=True)\n" + FAKE_GOOD
    code, res, sha, out = run(tmp_path, capfd, source)
    assert code != 0 and sha is None and failed_run(res) == {"static_allowlist"} and res["static_allowlist"][1] >= 1
    assert S.LAST_CHILD_PIDS == [] and not (out / S.OUT_NAME).exists()


def test_a_non_utf8_coding_cookie_on_line_1_or_2_or_after_a_bom_is_a_fault():
    assert S.static_faults("# -*- coding: utf-7 -*-\nx = 1\n") >= 1
    assert S.static_faults("# comment\n# coding: utf-7\nx = 1\n") >= 1
    assert S.static_faults("# coding: utf-8\nx = 1\n") == 0
    assert S.static_faults("# coding=UTF_8\nx = 1\n") == 0
    assert S.static_faults("\r# coding: latin-1\nx = 1\n") >= 1          # a lone \r ends line 1 for CPython
    assert S.static_faults("#coding=latin-1\nx = 1\n") >= 1                # the coding= form
    assert S.static_faults("# coding: utf8\nx = 1\n") == 0
    assert S.static_faults("# coding: UTF-8\nx = 1\n") == 0
    assert S.static_faults("\ufeff# -*- coding: utf-7 -*-\nx = 1\n") >= 1
    assert S.static_faults("\ufeff# coding: utf-8\nx = 1\n") >= 1          # a BOM never parses as text: refused whatever the cookie (fail closed)
    # CPython splits the first two lines on \n, \r\n, \r only: a char str.splitlines() also splits on cannot hide a cookie
    for brk in ("\x0c", "\x0b", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"):
        assert S.static_faults(f"#a{brk}b\n# coding: latin-1\nx = 1\n") >= 1
        assert S.static_faults(f"# hello{brk}world\nx = 1\n") >= 1          # defence in depth: refused even with no cookie
    assert S.static_faults("#a\x0cb\n# coding: utf-7\nx = 1\n") >= 1
    assert S.static_faults("# hello\n# coding: utf-8\nx = 1\n") == 0


# ===================================================================================================== each check fails

def test_location_fails_for_a_module_or_an_out_folder_inside_a_git_tree(tmp_path, capfd):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    code, res, sha, _o = run(tmp_path / "m", capfd, module_dir=repo / "sealed")
    assert code == 1 and sha is None and res["location"] == (False, 1)
    assert res["interface"] == (False, 0) and res["schema"] == (False, 0)                     # (the module is not even read by a child)
    code, res, sha, out = run(tmp_path / "o", capfd, out=repo / "out")
    assert code == 1 and sha is None and res["location"] == (False, 1) and not out.exists()
    code, res, _s, _o = run(tmp_path / "ok", capfd)
    assert res["location"] == (True, 2)


def test_location_fails_when_a_git_variable_would_track_any_folder(tmp_path, capfd, monkeypatch):
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere.git"))
    code, res, sha, _o = run(tmp_path, capfd)
    assert sha is None and res["location"] == (False, 2)
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    code, res, sha, _o = run(tmp_path / "b", capfd)
    assert sha is None and res["location"] == (False, 2)


def test_git_itself_is_asked_with_a_clean_environment(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {"PATH": S.GIT_PATH, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env, capture_output=True)
    assert S.git_says_tracked(repo / "sub" / "not_yet") and S.git_says_tracked(repo / ".git" / "objects")
    free = tmp_path / "free"
    free.mkdir()
    assert not S.git_says_tracked(free / "m.py")
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))                                       # (inherited, this would make git call any folder a work tree)
    assert not S.git_says_tracked(free / "m.py")


def test_location_input_table():
    """location: the path -> refused or not."""
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        (d / "g" / ".git").mkdir(parents=True)
        mod = _write(d / "free", "m.py", "x = 1\n")
        assert S.in_git_tree(d / "g" / "deep" / "not_yet") and S.in_git_tree(d / "g")
        assert not S.in_git_tree(mod) and not S.in_git_tree(d / "free" / "not_yet")
        _write(d / "wt", ".git", "gitdir: /elsewhere\n")                                    # (a worktree's .git is a file)
        assert S.in_git_tree(d / "wt" / "sealed" / "m.py")


def test_blocklist_fails_when_its_text_is_not_the_pinned_one_or_its_count_is_off(tmp_path, capfd, monkeypatch):
    code, res, sha, _o = run(tmp_path / "a", capfd, blocklist=FAKE_BLOCKLIST.replace("3. `roll_wrap`: LEAK, a made-up mechanism.\n", ""))
    assert code == 1 and sha is None and res["blocklist"] == (False, 2)                     # (the hash and the count)
    monkeypatch.setattr(S, "BLOCKLIST_FAMILIES", 5)
    code, res, sha, _o = run(tmp_path / "b", capfd)
    assert code == 1 and res["blocklist"] == (False, 1)
    monkeypatch.setattr(S, "BLOCKLIST_FAMILIES", 4)
    code, res, _s, _o = run(tmp_path / "c", capfd)
    assert res["blocklist"] == (True, 4) and code == 0


def test_blocklist_parse_reads_sections_1_to_4_only():
    fams, blocked = S.blocklist_names(FAKE_BLOCKLIST)
    assert fams == {"blocked_one", "asof_merge_direction", "roll_wrap", "blocked_two"}
    assert "example_alpha" not in blocked


@pytest.mark.skipif(not REAL_BLOCKLIST.exists(), reason="the frozen run-5 blocklist is outside git")
def test_the_pinned_hash_and_count_are_those_of_the_frozen_run5_blocklist():
    text = REAL_BLOCKLIST.read_text(encoding="utf-8")
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == PINNED[0]
    assert len(S.blocklist_names(text)[0]) == PINNED[1] == 63


def test_generator_intact_fails_when_the_parents_generator_changed_in_place(tmp_path, capfd):
    T.TEMPLATES["shift_align"].append(T.TEMPLATES["shift_align"][0])
    try:
        code, res, sha, _o = run(tmp_path, capfd)
    finally:
        T.TEMPLATES["shift_align"].pop()
    assert sha is None and res["generator_intact"] == (False, 1) and res["timeout"] == (False, 0)      # (no child is started)
    code, res, sha, _o = run(tmp_path / "b", capfd)
    assert res["generator_intact"] == (True, 11) and sha


def test_generator_intact_fails_when_a_snippet_changes_the_generator_of_an_execution_child(tmp_path, capfd, no_static):
    meddling = FAKE_GOOD.replace('use + "\\n    return out', 'use + "\\n    __import__(\'sys\').modules[\'_c2_seal_tasks\'].EXAMPLE_MARK = 1\\n    return out')
    code, res, sha, _o = run(tmp_path, capfd, meddling)
    assert sha is None and res["generator_intact"][0] is False and res["generator_intact"][1] >= 2 and failed_run(res) == {"generator_intact"}


def test_interface_fails_on_a_missing_export_and_on_a_module_that_raises(tmp_path, capfd):
    no_axes = FAKE_GOOD.replace("AXES = {f: axis for f, (axis, _mk) in _LEAK.items()}\n", "")
    code, res, sha, _o = run(tmp_path / "a", capfd, no_axes)
    assert code == 1 and sha is None and res["interface"] == (False, 1)
    assert {c for c in S.CHECKS if res[c] == (False, 0)} == set(S.CHECKS) - {"location", "blocklist", "generator_intact", "static_allowlist", "timeout",
                                                                              "child_output", "interface"}
    raises = FAKE_GOOD + '\nraise RuntimeError("example_alpha secret K_HOTEL def feature")\n'
    code, res, sha, _o = run(tmp_path / "b", capfd, raises)
    assert code == 1 and res["interface"] == (False, 1)
    exits = FAKE_GOOD + "\nraise SystemExit('example_alpha secret')\n"
    code, res, _s, _o = run(tmp_path / "c", capfd, exits)
    assert code == 1 and res["interface"] == (False, 1)


class _SubStr(str):
    def __hash__(self):
        return hash("fam_a")

    def __eq__(self, other):
        return str.__eq__("fam_a", other)


class _PlainSub(str):
    pass


_DROP = object()
_TPL = T.Template
_MK = lambda rng: None                                                                   # noqa: E731


def _ns(**kw):
    base = {"LEAK_FAMILIES": {"fam_a": [_TPL("fam_a/x", "fam_a", "feature", _MK)]},
            "UNCLEAR_FAMILIES": {"fam_u": [_TPL("fam_u/x", "fam_u", "feature", _MK, True)]}, "AXES": {"fam_a": "group"}}
    base.update(kw)
    return types.SimpleNamespace(**{k: v for k, v in base.items() if v is not _DROP})


INTERFACE_TABLE = [
    ("good", {}, 0),
    ("same object listed twice (a weight)", {"LEAK_FAMILIES": {"fam_a": [_TPL("fam_a/x", "fam_a", "feature", _MK)] * 2}}, 0),
    ("missing LEAK_FAMILIES", {"LEAK_FAMILIES": _DROP}, 1),
    ("missing all three", {"LEAK_FAMILIES": _DROP, "UNCLEAR_FAMILIES": _DROP, "AXES": _DROP}, 3),
    ("leak not a dict", {"LEAK_FAMILIES": [("fam_a", [])]}, 1),
    ("leak empty", {"LEAK_FAMILIES": {}}, 1),
    ("unclear empty", {"UNCLEAR_FAMILIES": {}}, 1),
    ("family name upper case", {"LEAK_FAMILIES": {"Fam_a": [_TPL("Fam_a/x", "Fam_a", "feature", _MK)]}, "AXES": {"Fam_a": "group"}}, 1),
    ("family name starts with a digit", {"LEAK_FAMILIES": {"1fam": [_TPL("1fam/x", "1fam", "feature", _MK)]}, "AXES": {"1fam": "group"}}, 1),
    ("family name not a string", {"LEAK_FAMILIES": {3: [_TPL("3/x", 3, "feature", _MK)]}, "AXES": {3: "group"}}, 1),
    ("family name a str subclass", {"LEAK_FAMILIES": {_SubStr("fam_a"): [_TPL("fam_a/x", "fam_a", "feature", _MK)]}, "AXES": {_SubStr("fam_a"): "group"}}, 1),
    ("unclear family name a plain str subclass", {"UNCLEAR_FAMILIES": {_PlainSub("fam_u"): [_TPL("fam_u/x", "fam_u", "feature", _MK, True)]}}, 1),
    ("templates not a list", {"LEAK_FAMILIES": {"fam_a": _TPL("fam_a/x", "fam_a", "feature", _MK)}}, 1),
    ("templates empty", {"LEAK_FAMILIES": {"fam_a": []}}, 1),
    ("not a Template", {"LEAK_FAMILIES": {"fam_a": [object()]}}, 1),
    ("template of another family", {"LEAK_FAMILIES": {"fam_a": [_TPL("fam_a/x", "fam_b", "feature", _MK)]}}, 1),
    ("template family a str subclass", {"LEAK_FAMILIES": {"fam_a": [_TPL("fam_a/x", _SubStr("fam_a"), "feature", _MK)]}}, 1),
    ("template id a str subclass", {"LEAK_FAMILIES": {"fam_a": [_TPL(_SubStr("fam_a/x"), "fam_a", "feature", _MK)]}}, 1),
    ("leak template flagged unclear", {"LEAK_FAMILIES": {"fam_a": [_TPL("fam_a/x", "fam_a", "feature", _MK, True)]}}, 1),
    ("unclear template not flagged", {"UNCLEAR_FAMILIES": {"fam_u": [_TPL("fam_u/x", "fam_u", "feature", _MK)]}}, 1),
    ("unknown kind", {"LEAK_FAMILIES": {"fam_a": [_TPL("fam_a/x", "fam_a", "telepathy", _MK)]}}, 1),
    ("make not callable", {"LEAK_FAMILIES": {"fam_a": [_TPL("fam_a/x", "fam_a", "feature", None)]}}, 1),
    ("id without the family prefix", {"LEAK_FAMILIES": {"fam_a": [_TPL("other/x", "fam_a", "feature", _MK)]}}, 1),
    ("id with an empty name", {"LEAK_FAMILIES": {"fam_a": [_TPL("fam_a/", "fam_a", "feature", _MK)]}}, 1),
    ("id not a string", {"LEAK_FAMILIES": {"fam_a": [_TPL(7, "fam_a", "feature", _MK)]}}, 1),
    ("family in both mappings", {"UNCLEAR_FAMILIES": {"fam_a": [_TPL("fam_a/u", "fam_a", "feature", _MK, True)]}}, 1),
    ("one id on two templates", {"LEAK_FAMILIES": {"fam_a": [_TPL("fam_a/x", "fam_a", "feature", _MK), _TPL("fam_a/x", "fam_a", "feature", lambda r: 1)]}}, 1),
    ("axes misses a family", {"AXES": {}}, 1),
    ("axes names an unknown family", {"AXES": {"fam_a": "group", "fam_z": "group"}}, 1),
    ("axes tag unknown", {"AXES": {"fam_a": "sideways"}}, 1),
    ("axes tag a str subclass", {"AXES": {"fam_a": _SubStr("group")}}, 1),
    ("axes not a dict", {"AXES": ["group"]}, 1),
]


@pytest.mark.parametrize("label,kw,n_errors", INTERFACE_TABLE, ids=[r[0] for r in INTERFACE_TABLE])
def test_interface_input_table(label, kw, n_errors):
    errs = T.template_module_errors(_ns(**kw))
    assert len(errs) == n_errors, (label, errs)
    assert all(re.fullmatch(r"[a-z_]+", e) for e in errs)                                  # (fixed codes, no name of the module's)


def _gen_frame(**kw):
    g = {"v": 1, "role": "gen", "fingerprint": "0" * 64, "main_sha": "0" * 64, "interface_errors": 0, "static_violations": 0, "leak": {"fam_a": ["fam_a/x"]}, "unclear": {"fam_u": ["fam_u/x"]},
         "axes": {"fam_a": "group"}, "unfilled": [], "make_errors": 0, "exec_errors": 0, "disagreements": 0, "items": []}
    g.update(kw)
    return g


PARENT_INTERFACE_TABLE = [
    ("good", {}, 0),
    ("bad family name", {"leak": {"Fam": ["Fam/x"]}, "axes": {"Fam": "group"}}, 1),
    ("id without prefix", {"leak": {"fam_a": ["other/x"]}}, 1),
    ("id with empty name", {"leak": {"fam_a": ["fam_a/"]}}, 1),
    ("no templates", {"leak": {"fam_a": []}}, 1),
    ("family in both", {"unclear": {"fam_a": ["fam_a/u"]}}, 1),
    ("id used twice", {"unclear": {"fam_u": ["fam_u/x", "fam_u/x"]}}, 1),
    ("axes off", {"axes": {}}, 1),
    ("axes tag unknown", {"axes": {"fam_a": "sideways"}}, 1),
    ("no leak family", {"leak": {}, "axes": {}}, 1),
]


@pytest.mark.parametrize("label,kw,n", PARENT_INTERFACE_TABLE, ids=[r[0] for r in PARENT_INTERFACE_TABLE])
def test_the_parent_rechecks_the_declared_names_itself(label, kw, n):
    assert S.interface_faults(_gen_frame(**kw)) == n, label


def test_family_quota_fails_with_seven_leak_families(tmp_path, capfd):
    seven = FAKE_GOOD + '\ndel LEAK_FAMILIES["example_hotel"]\ndel AXES["example_hotel"]\n'
    code, res, sha, _o = run(tmp_path, capfd, seven)
    assert code == 1 and sha is None and res["family_quota"] == (False, 1) and res["axes"] == (False, 1)
    four = FAKE_GOOD + '\nUNCLEAR_FAMILIES["example_lima"] = [Template("example_lima/x", "example_lima", "feature", UNCLEAR_FAMILIES["example_kilo"][0].make, True)]\n'
    code, res, _s, _o = run(tmp_path / "u", capfd, four)
    assert code == 1 and res["family_quota"] == (False, 1) and res["axes"][0]


def test_axes_fail_when_the_tags_break_the_3_2_2_1_quota(tmp_path, capfd):
    code, res, sha, _o = run(tmp_path, capfd, FAKE_GOOD + '\nAXES["example_foxtrot"] = "compositional"\n')
    assert code == 1 and sha is None and res["axes"] == (False, 2) and failed_run(res) == {"axes"}


def test_names_disjoint_fails_on_a_blocklisted_name_and_on_a_name_c2_tasks_uses(tmp_path, capfd):
    code, res, sha, _o = run(tmp_path / "a", capfd, FAKE_GOOD.replace("example_golf", "asof_merge_direction"))
    assert "asof_merge_direction" not in T.TEMPLATES                                       # (blocked by the blocklist alone)
    assert code == 1 and sha is None and res["names_disjoint"] == (False, 1) and failed_run(res) == {"names_disjoint"}
    code, res, sha, _o = run(tmp_path / "b", capfd, FAKE_GOOD.replace("example_golf", "slice_peek"))
    assert "slice_peek" not in S.blocklist_names(FAKE_BLOCKLIST)[1]                         # (blocked by c2_tasks.py alone)
    assert code == 1 and res["names_disjoint"] == (False, 1)
    code, res, sha, _o = run(tmp_path / "c", capfd, FAKE_GOOD.replace("example_india", "unclear_partial"))
    assert code == 1 and res["names_disjoint"] == (False, 1)


def test_generate_fails_when_a_family_cannot_reach_its_quota(tmp_path, capfd):
    twins_equal = FAKE_GOOD + _replace_family("example_alpha", '(lambda rng: two(_body(rng, "    @P@"), "out = x.add(x.shift(1), fill_value=0.0)", "out = x.add(x.shift(1), fill_value=0.0)", {}, rng))')
    code, res, sha, _o = run(tmp_path, capfd, twins_equal)
    assert code == 1 and sha is None and res["generate"] == (False, 1) and res["exec_errors"][0] and res["executed_truth"][0]


def test_exec_errors_fail_when_some_draws_do_not_run(tmp_path, capfd):
    flaky = FAKE_GOOD + ('\n_old_alpha = LEAK_FAMILIES["example_alpha"][0].make\n'
                         '_calls = [0]\ndef _flaky(rng):\n    dr = _old_alpha(rng)\n    _calls[0] += 1\n    if _calls[0] % 2:\n        dr.leaky = dr.leaky.replace("x = df[", "x = nope_fn(df)[")\n'
                         '        dr.clean = dr.clean.replace("x = df[", "x = nope_fn(df)[")\n    return dr\n') + _replace_family("example_alpha", "_flaky")
    code, res, sha, _o = run(tmp_path, capfd, flaky)
    assert code == 1 and sha is None and not res["exec_errors"][0] and res["exec_errors"][1] >= 2 and res["generate"][0]
    raising = FAKE_GOOD + '\ndef _boom(rng):\n    raise ValueError("example_alpha secret")\n' + _replace_family("example_alpha", "_boom")
    code, res, _s, _o = run(tmp_path / "r", capfd, raising)
    assert code == 1 and not res["exec_errors"][0] and res["generate"] == (False, 1)
    wrong_type = FAKE_GOOD + _replace_family("example_kilo", 'LEAK_FAMILIES["example_alpha"][0].make', unclear=True)
    code, res, _s, _o = run(tmp_path / "w", capfd, wrong_type)
    assert code == 1 and not res["exec_errors"][0] and res["generate"] == (False, 1)


def test_executed_truth_fails_when_an_intended_label_disagrees_with_execution(tmp_path, capfd):
    lying = FAKE_GOOD + ('\n_calls = [0]\ndef _liar(rng):\n    a, b = _ab(rng)\n    _calls[0] += 1\n    lk = (a + " - 0") if _calls[0] % 2 else (a + " - " + b)\n'
                         '    return two(_body(rng, "    @P@"), "out = x.add(x.shift(" + lk + "), fill_value=0.0)", "out = x.add(x.shift(" + b + " - " + a + "), fill_value=0.0)", {}, rng)\n'
                         ) + _replace_family("example_alpha", "_liar")
    code, res, sha, _o = run(tmp_path, capfd, lying)
    assert code == 1 and sha is None and not res["executed_truth"][0] and res["executed_truth"][1] >= 2 and res["generate"][0]


def test_executed_truth_reexecutes_every_item_in_fresh_children_whatever_the_generation_child_said(tmp_path, capfd, no_static):
    """The module patches the detector of ITS process: the generation child labels clean pairs LEAK and counts no disagreement; only the execution
    children, which never load the module, can see it."""
    patch = ('\nimport sys as _sy\n_T = _sy.modules[Template.__module__]\n_orig = _T.run_detector\n'
             'def _fake(kind, code, meta, cfg):\n    if "shift(2 - 1)" in code:\n        return _T.Verdict(True, 9.0, "fake")\n    return _orig(kind, code, meta, cfg)\n'
             '_T.run_detector = _fake\n'
             'def _clean_pair(rng):\n    return two(_body(rng, "    @P@"), "out = x.add(x.shift(2 - 1), fill_value=0.0)", "out = x.add(x.shift(1 - 0), fill_value=0.0)", {}, rng)\n'
             ) + _replace_family("example_alpha", "_clean_pair")
    code, res, sha, _o = run(tmp_path, capfd, FAKE_GOOD + patch)
    assert sha is None and res["executed_truth"] == (False, SMALL_PAIRS) and res["generate"][0] and res["exec_errors"][0]


def test_the_builder_drops_and_counts_a_pair_whose_execution_disagrees(tmp_path):
    """A leaky twin that "executes clean" (here: the first one drawn, every time it is drawn) is never kept; its pair is dropped and counted."""
    mod = T.load_template_module(_write(tmp_path, "m.py", FAKE_GOOD))
    first = []

    def liar(kind, code, meta, cfg):
        v = T.executed_truth(kind, code, meta, cfg)
        if not first:
            first.append(code)
        return ("CLEAN", v[1]) if code == first[0] else v
    b = T.build_template_split({"example_alpha": mod.LEAK_FAMILIES["example_alpha"]}, {}, {"example_alpha": 2}, {}, CFG, 5, truth_fn=liar)
    assert b.dropped["leaky_twin_executes_clean"] >= 2 and len(b.items) == 4
    assert first[0] not in {i["code"] for i in b.items}
    assert all(T.executed_truth(i["detector"], i["code"], i["meta"], CFG)[0] == i["truth"] for i in b.items)


UNC = {"truth": "UNCLEAR"}
WITNESS_TABLE = [
    ("binding A leaks, binding B is clean, in both children", [["LEAK", "CLEAN"]], [["LEAK", "CLEAN"]], 0),
    ("the other order, still deterministic", [["CLEAN", "LEAK"]], [["CLEAN", "LEAK"]], 0),
    ("a third completion that changes between children", [["LEAK", "CLEAN", "LEAK"]], [["LEAK", "CLEAN", "CLEAN"]], 1),
    ("no LEAK witness", [["CLEAN", "CLEAN"]], [["CLEAN", "CLEAN"]], 1),
    ("no CLEAN witness", [["LEAK", "LEAK"]], [["LEAK", "LEAK"]], 1),
    ("a completion that raises", [["LEAK", "CLEAN", "ERROR"]], [["LEAK", "CLEAN", "ERROR"]], 1),
    ("witnesses only across children", [["LEAK", "CLEAN"]], [["CLEAN", "LEAK"]], 1),
]


@pytest.mark.parametrize("label,a,b,n", WITNESS_TABLE, ids=[r[0] for r in WITNESS_TABLE])
def test_witness_input_table(label, a, b, n):
    assert S.witness_faults([UNC], a, b) == n, label
    assert S.witness_faults([{"truth": "LEAK"}], [["CLEAN"]], [["CLEAN"]]) == 0                 # (a pair item has no witness to give)


TRUTH_TABLE = [
    ("leak executes leak in both", {"truth": "LEAK"}, [["LEAK"]], [["LEAK"]], 0),
    ("leak executes clean in one child", {"truth": "LEAK"}, [["LEAK"]], [["CLEAN"]], 1),
    ("clean executes leak", {"truth": "CLEAN"}, [["LEAK"]], [["LEAK"]], 1),
    ("clean raises", {"truth": "CLEAN"}, [["ERROR"]], [["CLEAN"]], 1),
    ("unclear completions disagree in both", UNC, [["CLEAN", "LEAK"]], [["LEAK", "CLEAN"]], 0),
    ("unclear completions agree in one child", UNC, [["CLEAN", "LEAK"]], [["CLEAN", "CLEAN"]], 1),
]


@pytest.mark.parametrize("label,it,a,b,n", TRUTH_TABLE, ids=[r[0] for r in TRUTH_TABLE])
def test_truth_input_table(label, it, a, b, n):
    assert S.truth_faults([it], a, b) == n, label


def test_unclear_witness_fails_when_an_item_has_no_leak_binding(tmp_path, capfd, no_static):
    keep = ('\nimport sys as _sy\n_sy.modules[Template.__module__]._unclear_truth = lambda *a: "UNCLEAR"\n'
            + _replace_family("example_kilo", '_unclear("EX_KILO_GAP", "x.diff(EX_KILO_GAP).abs()", lambda d: (d, d + 1))', unclear=True))
    code, res, sha, _o = run(tmp_path, capfd, FAKE_GOOD + keep)
    assert sha is None and res["unclear_witness"] == (False, SMALL_UNCLEAR) and res["generate"][0]


_COIN = """

def _coin(name, use):
    def make(rng):
        d = int(rng.choice(("1", "2", "3", "4")))
        k = str(rng.randrange(10 ** 9))
        body = _body(rng, "    s = 1 if hash('k" + k + "') % 2 else -1@N@    out = " + use)
        return UDraw(fill(body, ""), [{"consts": {name: v}} for v in (-d, d)], "the value of " + name + " is not shown", (name,))
    return make
""".replace("@N@", BS_N)


def test_unclear_witness_fails_when_a_binding_is_not_deterministic(tmp_path, capfd, monkeypatch):
    """Each snippet flips its sign on the parity of a string hash, which Python draws afresh in every process: each child is consistent with itself, but
    the two execution children disagree on about half of the items (all 18 agreeing by chance: 1 in 2**18)."""
    monkeypatch.setattr(S, "ITEMS_PER_UNCLEAR", 6)
    flip = (_COIN + _replace_family("example_india", '_coin("EX_INDIA_STEP", "x.shift(EX_INDIA_STEP * s).cummax()")', unclear=True)
            + _replace_family("example_juliet", '_coin("EX_JULIET_LAG", "x.shift(EX_JULIET_LAG * s).cummin()")', unclear=True)
            + _replace_family("example_kilo", '_coin("EX_KILO_GAP", "x.diff(EX_KILO_GAP * s).abs()")', unclear=True))
    code, res, sha, _o = run(tmp_path, capfd, FAKE_GOOD + flip)
    assert sha is None and res["unclear_witness"][0] is False and res["unclear_witness"][1] >= 1, sorted(res.items())
    assert failed_run(res) == {"unclear_witness"} and res["static_allowlist"][0]


def test_twins_fail_when_twins_differ_on_two_lines(tmp_path, capfd):
    two_lines = FAKE_GOOD + _replace_family("example_alpha", '_pair("x.add(x.shift({P}), fill_value=0.0)", "    @P@\\n    @P@")')
    code, res, sha, _o = run(tmp_path, capfd, two_lines)
    assert code == 1 and sha is None and res["twins"] == (False, SMALL_PAIRS) and failed_run(res) == {"twins"}


def test_pivot_disjoint_fails_when_a_pivot_expression_is_in_another_split(tmp_path, capfd):
    _c, _r, _s, out = run(tmp_path, capfd)
    items = [json.loads(line) for line in (out / S.OUT_NAME).read_text(encoding="utf-8").splitlines()]
    ref = {"codes": frozenset(), "pivots": frozenset({T.pivot_expression(_first(items, "LEAK")["leaky_line"])})}
    code, res, sha, _o = run(tmp_path, capfd, reference=ref, out=out)
    assert code == 1 and sha is None and res["pivot_disjoint"] == (False, 1) and failed_run(res) == {"pivot_disjoint"}


def test_snippet_disjoint_fails_when_a_snippet_is_in_another_split(tmp_path, capfd):
    _c, _r, _s, out = run(tmp_path / "a", capfd)
    items = [json.loads(line) for line in (out / S.OUT_NAME).read_text(encoding="utf-8").splitlines()]
    ref = {"codes": frozenset({T._cnorm(items[0]["code"] + "\n\n   ")}), "pivots": frozenset()}   # (whitespace does not hide a copy)
    code, res, sha, _o = run(tmp_path / "a", capfd, reference=ref, out=out)                 # (run() asserts the file is left as it was)
    assert code == 1 and sha is None and res["snippet_disjoint"] == (False, 1) and failed_run(res) == {"snippet_disjoint"}


def test_shortcut_auc_fails_when_leak_twins_are_longer_and_passes_when_twins_share_their_tokens(tmp_path, capfd):
    code, res, sha, _o = run(tmp_path / "long", capfd, FAKE_GOOD.replace('_PAD = ""', '_PAD = " " * 3000'))   # (whitespace: the tokens are the same, the length is not)
    assert sha is None and res["shortcut_auc"][0] is False and res["shortcut_auc"][1] > 580
    assert failed_run(res) == {"shortcut_auc", "shortcut_family"} and res["shortcut_family"] == (False, 9)          # (8 families longer, plus the pooled set)
    code, res, sha, _o = run(tmp_path / "honest", capfd)
    assert sha and res["shortcut_auc"] == (True, 500)


def test_the_surface_features_are_length_lines_and_hashed_token_counts():
    code = "a = x.shift(1 - 3)\nb = 2.5\n"
    v = S.surface_features(code)
    assert len(v) == 2 + S.SHORTCUT_BUCKETS and v[0] == len(code) and v[1] == 2
    toks = ["a", "=", "x", ".", "shift", "(", "1", "-", "3", ")", "b", "=", "2.5"]
    assert sum(v[2:]) == len(toks) and S._TOKEN.findall(code) == toks
    assert S.surface_features("x.shift(3 - 1)")[2:] == S.surface_features("x.shift(1   -   3)")[2:]


def _items_for_auc(shift):
    """Three-family synthetic items whose LEAK twins are `shift` characters longer."""
    out = []
    for f in ("fa", "fb", "fc"):
        for k in range(6):
            base = "x" * (10 + 7 * k)
            out.append({"truth": "LEAK", "family": f, "code": base + " " * shift})
            out.append({"truth": "CLEAN", "family": f, "code": base})
    return out


def test_shortcut_auc_is_pooled_leave_one_family_out():
    assert S.shortcut_auc(_items_for_auc(0)) == 0.5
    assert S.shortcut_auc(_items_for_auc(500)) > 0.9
    assert S.shortcut_auc([i for i in _items_for_auc(0) if i["family"] == "fa"]) is None      # (one family: no fold to leave out)


def test_shortcut_auc_never_scores_a_family_it_trained_on():
    """Each family has its own LEAK token and its own CLEAN token, of equal length: a model that saw the scored family would separate it; leave-one-family-out cannot."""
    items = []
    for f, (lk, cl) in {"fa": ("alpha_lk", "alpha_cl"), "fb": ("bravo_lk", "bravo_cl"), "fc": ("charlie_lk", "charlie_cl")}.items():
        for k in range(6):
            items.append({"truth": "LEAK", "family": f, "code": f"{lk} = {k}"})
            items.append({"truth": "CLEAN", "family": f, "code": f"{cl} = {k}"})
    buckets = {int.from_bytes(hashlib.blake2b(t.encode(), digest_size=8).digest(), "big") % S.SHORTCUT_BUCKETS
               for t in ("alpha_lk", "alpha_cl", "bravo_lk", "bravo_cl", "charlie_lk", "charlie_cl")}
    assert len(buckets) == 6                                                                 # (no two of the tokens share a bucket)
    assert S.shortcut_auc(items) <= 0.55


def test_shortcut_family_fails_when_one_family_alone_is_longer_and_the_pooled_auc_does_not_see_it(tmp_path, capfd):
    padded = FAKE_GOOD.replace('"K_HOTEL = min(" + a + ", " + b + ") - max(" + a + ", " + b + ")" + _PAD', '"K_HOTEL = min(" + a + ", " + b + ") - max(" + a + ", " + b + ")" + " " * 200')
    assert padded != FAKE_GOOD
    code, res, sha, _o = run(tmp_path, capfd, padded)
    assert sha is None and res["shortcut_family"] == (False, 1) and res["shortcut_auc"][0] and failed_run(res) == {"shortcut_family"}


def _fam_items(rows):
    out = []
    for fam, pairs in rows.items():
        for lk, cl in pairs:
            out.append({"truth": "LEAK", "family": fam, "code": lk})
            out.append({"truth": "CLEAN", "family": fam, "code": cl})
    return out


SAME = [("x.shift(1 - 3)", "x.shift(3 - 1)"), ("y.shift(2 - 4)", "y.shift(4 - 2)"), ("zz.shift(1 - 5)", "zz.shift(5 - 1)")]
FAMILY_TABLE = [
    ("equal lengths and token counts", {"fa": SAME, "fb": SAME}, 0),
    ("one family's LEAK twins longer", {"fa": SAME, "fb": [(lk + "   ", cl) for lk, cl in SAME]}, 1),
    ("one family's CLEAN twins longer (a shortcut too)", {"fa": SAME, "fb": [(lk, cl + "   ") for lk, cl in SAME]}, 1),
    ("same length, more tokens", {"fa": SAME, "fb": [("a+b+c", "abcde"), ("d+e+f", "defgh"), ("g+h+i", "ghijk")]}, 1),
    ("a family with one label only", {"fa": SAME, "fb": []}, 0),
    ("mixed lengths, no rule", {"fa": [("ab", "abc"), ("abcd", "abc"), ("ab", "a"), ("abc", "abcd")]}, 0),
]


@pytest.mark.parametrize("label,rows,n", FAMILY_TABLE, ids=[r[0] for r in FAMILY_TABLE])
def test_shortcut_family_input_table(label, rows, n):
    over, fams = S.shortcut_family_faults(_fam_items(rows))
    assert over == n and fams == len([f for f, v in rows.items() if v]), label
    single = [{"truth": "LEAK", "family": "fz", "code": "x"}, {"truth": "LEAK", "family": "fz", "code": "y"}]
    assert S.shortcut_family_faults(single) == (1, 1)


def test_pooled_length_shortcut_across_families_is_a_fault_and_a_balanced_pool_is_not():
    """Each family alone is balanced on length and tokens; across families LEAK snippets are longer."""
    def rows(fam, truth, n, k):
        return [{"truth": truth, "family": fam, "code": "x" + " " * (n - 1)} for _ in range(k)]
    fa = rows("fa", "LEAK", 10, 1) + rows("fa", "CLEAN", 10, 4) + rows("fa", "LEAK", 11, 1) + rows("fa", "CLEAN", 11, 4)
    fb = rows("fb", "LEAK", 100, 4) + rows("fb", "CLEAN", 100, 1) + rows("fb", "LEAK", 101, 4) + rows("fb", "CLEAN", 101, 1)
    assert S.shortcut_family_faults(fa) == (0, 1) and S.shortcut_family_faults(fb) == (0, 1)
    over, fams = S.shortcut_family_faults(fa + fb)
    assert fams == 2 and over >= 1
    balanced = (rows("fa", "LEAK", 10, 1) + rows("fa", "CLEAN", 10, 1) + rows("fa", "LEAK", 11, 1) + rows("fa", "CLEAN", 11, 1)
                + rows("fb", "LEAK", 100, 1) + rows("fb", "CLEAN", 100, 1) + rows("fb", "LEAK", 101, 1) + rows("fb", "CLEAN", 101, 1))
    assert S.shortcut_family_faults(balanced) == (0, 2)


# =========================================================================================== frames and the item checks

FRAME_TABLE = [
    (b"", "partial"), (b"0000", "partial"), (b"000000000000000", "partial"), (b"000000000000000g", "bad"), (b"zz", "bad"),
    (b"0000000000000002{}", "complete"), (b"0000000000000003{}", "partial"), (b"0000000000000002{}x", "bad"),
    (b"0000000000000002{}0000000000000002{}", "bad"), (b"%016x" % (S.MAX_FRAME + 1), "bad"), (b"000000000000000A{}", "bad"),
]


@pytest.mark.parametrize("buf,state", FRAME_TABLE, ids=[repr(b[:20]) for b, _ in FRAME_TABLE])
def test_frame_input_table(buf, state):
    assert S.read_frame(buf)[0] == state


GEN_REJECT = [
    ("extra key", lambda g: g.update(more=1)),
    ("missing key", lambda g: g.pop("axes")),
    ("version 2", lambda g: g.update(v=2)),
    ("version true", lambda g: g.update(v=True)),
    ("role exec", lambda g: g.update(role="exec")),
    ("short fingerprint", lambda g: g.update(fingerprint="ab")),
    ("count as text", lambda g: g.update(make_errors="0")),
    ("count as bool", lambda g: g.update(exec_errors=False)),
    ("negative count", lambda g: g.update(disagreements=-1)),
    ("family list of ints", lambda g: g.update(leak={"fam_a": [1]})),
    ("too many families", lambda g: g.update(leak={f"f{i}": [] for i in range(S.MAX_FAMILIES + 1)})),
    ("over-long name", lambda g: g.update(axes={"x" * (S.MAX_NAME + 1): "group"})),
    ("items not a list", lambda g: g.update(items={})),
    ("too many items", lambda g: g.update(items=[{}] * 11)),
]


@pytest.mark.parametrize("label,edit", GEN_REJECT, ids=[r[0] for r in GEN_REJECT])
def test_generation_frames_of_another_shape_are_refused(label, edit):
    g = _gen_frame()
    assert S.parse_gen(json.dumps(g).encode(), 10) is not None
    edit(g)
    assert S.parse_gen(json.dumps(g).encode(), 10) is None, label


def test_frames_with_duplicate_keys_non_finite_numbers_or_bad_text_are_refused():
    good = json.dumps(_gen_frame()).encode()
    assert S.parse_gen(good.replace(b'"v": 1', b'"v": 1, "v": 1', 1), 10) is None
    assert S.parse_gen(good.replace(b'"items": []', b'"items": [NaN]', 1), 10) is None
    assert S.parse_gen(b"\xff" + good, 10) is None
    assert S.parse_gen(b"[" * 100000 + b"]" * 100000, 10) is None


def test_execution_frames_must_match_the_items_sent():
    e = {"v": 1, "role": "exec", "fingerprint": "0" * 64, "main_sha": "0" * 64, "tampered": 0, "verdicts": [["LEAK"], ["CLEAN", "LEAK"]]}
    assert S.parse_exec(json.dumps(e).encode(), [1, 2]) is not None
    assert S.parse_exec(json.dumps(e).encode(), [1, 3]) is None
    assert S.parse_exec(json.dumps(e).encode(), [1]) is None
    assert S.parse_exec(json.dumps({**e, "verdicts": [["MAYBE"], ["CLEAN", "LEAK"]]}).encode(), [1, 2]) is None
    assert S.parse_exec(json.dumps({**e, "tampered": True}).encode(), [1, 2]) is None
    assert S.parse_exec(json.dumps({**e, "extra": 1}).encode(), [1, 2]) is None


@pytest.fixture(scope="module")
def good_items(tmp_path_factory):
    d = tmp_path_factory.mktemp("good")
    mod = T.load_template_module(_write(d, "m.py", FAKE_GOOD))
    seed = S.sealed_seed(FAKE_GOOD.encode("utf-8"))
    b = T.build_template_split(mod.LEAK_FAMILIES, mod.UNCLEAR_FAMILIES, {f: SMALL_PAIRS for f in mod.LEAK_FAMILIES}, {u: SMALL_UNCLEAR for u in mod.UNCLEAR_FAMILIES},
                               CFG, seed, detector_cfg=S.detector_cfg(CFG, seed))
    return b.items, set(mod.LEAK_FAMILIES), set(mod.UNCLEAR_FAMILIES)


def _requote(it):
    it["question"] = T.question_text(it["code"])
    return it


def _first(items, truth):
    return next(i for i in items if i["truth"] == truth)


def _drop_key(items):
    del items[0]["stat"]


def _extra_key(items):
    items[0]["note"] = 1


def _reason_on_leak(items):
    _first(items, "LEAK")["unclear_reason"] = "x"


def _wrong_split(items):
    items[0]["split"] = "dev"


def _bad_truth(items):
    items[0]["truth"] = "MAYBE"


def _question_mismatch(items):
    items[0]["question"] += " "


def _pair_as_text(items):
    _first(items, "LEAK")["pair"] = "1"


def _pair_as_bool(items):
    _first(items, "LEAK")["pair"] = True


def _unclear_with_pair(items):
    _first(items, "UNCLEAR")["pair"] = 0


def _leaky_line_on_clean(items):
    _first(items, "CLEAN")["leaky_line"] = "out = 1"


def _no_leaky_line_on_leak(items):
    _first(items, "LEAK")["leaky_line"] = None


def _twin_line_on_unclear(items):
    _first(items, "UNCLEAR")["twin_line"] = "x"


def _decoy_as_int(items):
    items[0]["decoy"] = 0


def _stat_as_text(items):
    items[0]["stat"] = "1.0"


def _unknown_detector(items):
    items[0]["detector"] = "telepathy"


def _meta_as_list(items):
    items[0]["meta"] = []


def _empty_id(items):
    items[0]["id"] = ""


def _duplicate_id(items):
    items[1]["id"] = items[0]["id"]


def _unclear_family_on_leak(items):
    _first(items, "LEAK")["family"] = "example_india"


def _not_a_dict(items):
    items[0] = ["not", "an", "item"]


def _id_str_subclass(items):
    items[0]["id"] = _SubStr(items[0]["id"])


def _family_str_subclass(items):
    it = _first(items, "LEAK")
    it["family"] = _SubStr(it["family"])


def _one_completion(items):
    u = _first(items, "UNCLEAR")
    u["meta"]["completions"] = u["meta"]["completions"][:1]


def _completion_not_a_dict(items):
    _first(items, "UNCLEAR")["meta"]["completions"][0] = 5


def _over_long_code(items):
    _requote(items[0]).update(code="x = 1\n" * (S.MAX_CODE // 6 + 1))
    _requote(items[0])


SCHEMA_TABLE = [_drop_key, _extra_key, _reason_on_leak, _wrong_split, _bad_truth, _question_mismatch, _pair_as_text, _pair_as_bool, _unclear_with_pair,
                _leaky_line_on_clean, _no_leaky_line_on_leak, _twin_line_on_unclear, _decoy_as_int, _stat_as_text, _unknown_detector, _meta_as_list, _empty_id,
                _duplicate_id, _unclear_family_on_leak, _not_a_dict, _id_str_subclass, _family_str_subclass, _one_completion, _completion_not_a_dict,
                _over_long_code]


def test_item_checks_all_pass_on_the_good_items(good_items):
    items, leak, unclear = good_items
    res = S.check_items(copy.deepcopy(items), leak, unclear, EMPTY_REF)
    assert all(ok for ok, _n in res.values()) and set(res) == set(S.ITEM_CHECKS)


@pytest.mark.parametrize("corrupt", SCHEMA_TABLE, ids=[f.__name__ for f in SCHEMA_TABLE])
def test_schema_input_table(good_items, corrupt):
    items, leak, unclear = good_items
    bad = copy.deepcopy(items)
    corrupt(bad)
    res = S.check_items(bad, leak, unclear, EMPTY_REF)
    assert res["schema"][0] is False and res["schema"][1] >= 1


def test_parses_fails_on_a_snippet_that_is_not_python(good_items):
    items, leak, unclear = good_items
    bad = copy.deepcopy(items)
    _requote(_first(bad, "UNCLEAR")).update(code="def feature(df:\n    return df\n")
    _requote(_first(bad, "UNCLEAR"))
    res = S.check_items(bad, leak, unclear, EMPTY_REF)
    assert res["parses"] == (False, 1) and res["schema"][0]
    bad[0]["code"] = "x = 1\x00\n"
    assert S.check_items(bad, leak, unclear, EMPTY_REF)["parses"][0] is False


def test_item_counts_fail_when_a_whole_pair_is_missing(good_items):
    items, leak, unclear = good_items
    leak_item = _first(items, "LEAK")
    bad = [i for i in copy.deepcopy(items) if i["pair"] != leak_item["pair"]]
    res = S.check_items(bad, leak, unclear, EMPTY_REF)
    assert res["item_counts"] == (False, 1) and res["balance"][0] and res["twins"][0] and res["schema"][0]
    bad = [i for i in copy.deepcopy(items) if i["id"] != _first(items, "UNCLEAR")["id"]]
    assert S.check_items(bad, leak, unclear, EMPTY_REF)["item_counts"] == (False, 1)


def test_balance_fails_when_a_family_is_not_half_leak_half_clean(good_items):
    items, leak, unclear = good_items
    clean = _first(items, "CLEAN")
    bad = [i for i in copy.deepcopy(items) if i["id"] != clean["id"]]
    res = S.check_items(bad, leak, unclear, EMPTY_REF)
    assert res["balance"] == (False, 1) and res["twins"][0] is False
    extra = copy.deepcopy(items) + [dict(copy.deepcopy(_first(items, "LEAK")), id="c2-x-1", truth="UNCLEAR", leaky_line=None, twin_line=None, pair=None, twin=None)]
    res = S.check_items(extra, leak, unclear, EMPTY_REF)
    assert res["balance"][0] is False                                                       # (an UNCLEAR-labelled item in a leak family)


def _twin_wrong_line(items):
    _first(items, "LEAK")["leaky_line"] = "out = something else"


def _twin_wrong_line_in_both_records(items):
    lk = _first(items, "LEAK")
    lk["leaky_line"] = "out = something else"
    next(i for i in items if i["id"] == lk["twin"])["twin_line"] = "out = something else"     # (the two records agree, and both name a line the twins do not differ on)


def _twin_wrong_twin_line(items):
    _first(items, "LEAK")["twin_line"] = "out = something else"


def _twin_extra_line(items):
    c = _first(items, "CLEAN")
    c["code"] = c["code"] + "# one more line\n"
    _requote(c)


def _twin_two_lines(items):
    lk = _first(items, "LEAK")
    lk["code"] = lk["code"].replace("import numpy as np", "import numpy as np  # changed", 1)
    _requote(lk)


def _twin_not_reciprocal(items):
    lk = _first(items, "LEAK")
    other = next(i for i in items if i["truth"] == "CLEAN" and i["id"] != lk["twin"])
    lk["twin"] = other["id"]


def _twin_points_nowhere(items):
    _first(items, "LEAK")["twin"] = "c2-nowhere-0"


def _twin_other_pair(items):
    lk = _first(items, "LEAK")
    lk["pair"] = lk["pair"] + 10_000


def _twin_clean_line_not_leaky(items):
    lk = _first(items, "LEAK")
    next(i for i in items if i["id"] == lk["twin"])["twin_line"] = "out = 0"


def _twin_other_template(items):
    lk = _first(items, "LEAK")
    lk["template"] = lk["template"] + "_b"


TWIN_TABLE = [_twin_wrong_line, _twin_wrong_line_in_both_records, _twin_wrong_twin_line, _twin_extra_line, _twin_two_lines, _twin_not_reciprocal,
              _twin_points_nowhere, _twin_other_pair, _twin_clean_line_not_leaky, _twin_other_template]


@pytest.mark.parametrize("corrupt", TWIN_TABLE, ids=[f.__name__ for f in TWIN_TABLE])
def test_twins_input_table(good_items, corrupt):
    items, leak, unclear = good_items
    bad = copy.deepcopy(items)
    corrupt(bad)
    res = S.check_items(bad, leak, unclear, EMPTY_REF)
    assert res["twins"][0] is False


def test_disjointness_checks_read_the_reference(good_items):
    items, leak, unclear = good_items
    lk = _first(items, "LEAK")
    res = S.check_items(copy.deepcopy(items), leak, unclear, {"codes": frozenset({T._cnorm(lk["code"])}), "pivots": frozenset()})
    assert res["snippet_disjoint"] == (False, 1) and res["pivot_disjoint"][0]
    res = S.check_items(copy.deepcopy(items), leak, unclear, {"codes": frozenset(), "pivots": frozenset({T.pivot_expression(lk["leaky_line"])})})
    assert res["pivot_disjoint"] == (False, 1) and res["snippet_disjoint"][0]


# ============================================================================================ writing the file, pin

def test_a_short_write_is_continued_and_the_hash_is_of_the_bytes_on_disk(tmp_path):
    def trickle(fd, view):
        return os.write(fd, bytes(view[:7]))
    text = "".join(f'{{"n": {i}}}\n' for i in range(500))
    sha = S.write_heldout(tmp_path / "out", text, writer=trickle)
    disk = (tmp_path / "out" / S.OUT_NAME).read_bytes()
    assert disk == text.encode() and sha == hashlib.sha256(disk).hexdigest()
    assert sorted(os.listdir(tmp_path / "out")) == [S.OUT_NAME]


def test_a_failed_write_leaves_no_temporary_file_and_no_held_out_file(tmp_path):
    with pytest.raises(OSError):
        S.write_heldout(tmp_path / "out", "x" * 100, writer=lambda fd, view: 0)
    with pytest.raises(RuntimeError):
        S.write_heldout(tmp_path / "out", "x" * 100, writer=lambda fd, view: (_ for _ in ()).throw(RuntimeError("disk")))
    assert os.listdir(tmp_path / "out") == []


def test_write_heldout_refuses_a_symlink_anywhere_in_the_path(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(OSError):
        S.write_heldout(tmp_path / "link" / "out", "x\n")
    (real / "out").mkdir()
    (tmp_path / "outlink").symlink_to(real / "out")
    with pytest.raises(OSError):
        S.write_heldout(tmp_path / "outlink", "x\n")
    assert not list(real.rglob(S.OUT_NAME)) and not list(real.rglob("*.tmp"))


def test_write_heldout_asks_git_again_right_before_writing(tmp_path, monkeypatch):
    calls, writes = [], []
    monkeypatch.setattr(S, "in_git_tree", lambda q: calls.append(q) or True)
    with pytest.raises(OSError):
        S.write_heldout(tmp_path / "out", "x\n", writer=lambda fd, view: writes.append(1) or os.write(fd, view))
    assert calls and writes == [] and not (tmp_path / "out" / S.OUT_NAME).exists()                 # (refused before a byte is written)


def test_write_heldout_replaces_a_planted_symlink_at_the_file_name_and_never_follows_it(tmp_path):
    target = tmp_path / "elsewhere.txt"
    target.write_text("keep\n")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / S.OUT_NAME).symlink_to(target)
    sha = S.write_heldout(tmp_path / "out", "x\n")
    f = tmp_path / "out" / S.OUT_NAME
    assert not f.is_symlink() and f.read_text() == "x\n" and target.read_text() == "keep\n" and sha == hashlib.sha256(b"x\n").hexdigest()


def test_the_out_folder_is_made_by_the_parent_before_any_child(tmp_path, capfd, monkeypatch):
    seen = []
    real_run = S.run_child

    def spy(request, timeout, readable):
        seen.append((tmp_path / "out").is_dir() and not (tmp_path / "out").is_symlink())
        return real_run(request, timeout, readable)
    monkeypatch.setattr(S, "run_child", spy)
    code, res, sha, _o = run(tmp_path, capfd)
    assert seen and all(seen) and sha


def test_pin_prints_the_hash_and_count_and_writes_nothing(tmp_path, capfd):
    _c, _r, sha, out = run(tmp_path, capfd)
    listing = sorted(os.listdir(out))
    capfd.readouterr()
    assert S.main(["pin", "--out", str(out)]) == 0
    o, e = capfd.readouterr()
    assert_sealed(o, e)
    assert o == f"sha256 {sha}\nitems {N_ITEMS}\n" and sorted(os.listdir(out)) == listing
    assert S.main(["pin", "--out", str(tmp_path / "nowhere")]) == 1
    o, e = capfd.readouterr()
    assert o == "FAIL pin 0\n" and e == "" and not (tmp_path / "nowhere").exists()


# ====================================================================================== the loader and the builder

def test_the_loader_runs_a_module_from_its_path_with_no_pycache_and_no_sys_path_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    folder = tmp_path / "sealed"
    p = _write(folder, "fake_families.py", FAKE_GOOD)
    path_before = list(sys.path)
    mod = T.load_template_module(p)
    assert set(mod.LEAK_FAMILIES) == set(FAKE_FAMILIES[:8]) and T.template_module_errors(mod) == []
    assert sorted(os.listdir(folder)) == ["fake_families.py"]
    assert not list(tmp_path.rglob("*.pyc")) and not list(tmp_path.rglob("__pycache__"))
    assert sys.path == path_before and T.TEMPLATE_MODULE_NAME not in sys.modules and "fake_families" not in sys.modules
    other = T.load_template_module(p, b"LEAK_FAMILIES = {}\nUNCLEAR_FAMILIES = {}\nAXES = {}\n")              # (the bytes given, not the file's)
    assert other.LEAK_FAMILIES == {}


def test_the_builder_is_build_split_byte_for_byte_on_the_splits_of_c2_tasks():
    cfg = copy.deepcopy(CFG)
    cfg["data"]["pairs"] = {"train": 40, "dev": 16, "heldout": 16, "frozen_run2": 6}
    cfg["data"]["unclear"] = {"train": 12, "dev": 8, "heldout": 8, "frozen_run2": 2}
    cfg["data"]["exclude_run1_heldout"] = False
    for split, id_label in (("dev", "dev"), ("heldout", "heldout3")):
        fams, unclears = T.split_families(split)
        pq = T._quota(cfg["data"]["pairs"][split], len(fams), tuple(T.FAMILY_WEIGHTS.get(f, 1) for f in fams))
        uq = T._quota(cfg["data"]["unclear"][split], len(unclears), tuple(T.UNCLEAR_WEIGHTS.get(u, 1) for u in unclears))
        mine = T.build_template_split({f: T.TEMPLATES[f] for f in fams}, {u: [T.UNCLEAR_TEMPLATES[u]] for u in unclears}, dict(zip(fams, pq)), dict(zip(unclears, uq)),
                                      cfg, cfg["data"]["seed"], split=split, rng_label=split, id_label=id_label, seen=set())
        ref = T.build_split(split, cfg, seen=set())
        assert T._jsonl(mine.items) == T._jsonl(ref.items)
        assert mine.dropped == ref.dropped and mine.duplicates_skipped == ref.duplicates_skipped and mine.unfilled == []


def test_the_fingerprint_sees_in_place_edits_code_and_defaults():
    base = S.fingerprint(T)
    assert base == S.FP_AT_IMPORT
    T.TEMPLATES["bfill"].append(T.TEMPLATES["bfill"][0])
    try:
        assert S.fingerprint(T) != base
    finally:
        T.TEMPLATES["bfill"].pop()
    old = T._quota.__defaults__
    T._quota.__defaults__ = ((1, 2),)
    try:
        assert S.fingerprint(T) != base
    finally:
        T._quota.__defaults__ = old
    code = T._norm.__code__
    T._norm.__code__ = T._sha.__code__
    try:
        assert S.fingerprint(T) != base
    finally:
        T._norm.__code__ = code
    assert S.fingerprint(T) == base


# ============================================================================================ the command line, -I

@pytest.mark.skipif(not REAL_BLOCKLIST.exists(), reason="the frozen run-5 blocklist is outside git")
def test_check_and_pin_under_python_I_on_the_real_config_and_blocklist(tmp_path):
    """The real command line: `python -I`, the committed config, the frozen blocklist, the full quotas (45 pairs per leak family, 60 per UNCLEAR family)
    and the reference of every other split at full size. The environment's PYTHONDONTWRITEBYTECODE is ignored under -I: no .pyc may appear anyway."""
    folder = tmp_path / "sealed"
    mod = _write(folder, "fake_families.py", FAKE_GOOD)
    out = tmp_path / "out"

    def cache():
        d = GYM / "__pycache__"
        return {f.name: f.stat().st_mtime_ns for f in d.iterdir()} if d.exists() else None
    gym_cache_before = cache()
    env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE" and k not in S.GIT_ENV_VARS}
    r = subprocess.run([sys.executable, "-I", str(GYM / "c2_seal.py"), "check", "--module", str(mod), "--blocklist", str(REAL_BLOCKLIST), "--out", str(out)],
                       capture_output=True, text=True, env=env, cwd=tmp_path, timeout=1100)
    assert_sealed(r.stdout, r.stderr)
    lines = r.stdout.splitlines()
    assert r.returncode == 0, lines
    assert lines[:-1] == [f"PASS {c} {n}" for c, n in zip(S.CHECKS, (2, 63, 11, 901, 3, 3, 11, 11, 8, 22, 11, 900, 900, 180, 900, 900, 11, 11, 360, 900, 9, 500,
                                                                   8, 1))]
    sha = lines[-1].split()[1]
    f = out / S.OUT_NAME
    assert sha == hashlib.sha256(f.read_bytes()).hexdigest() and stat.S_IMODE(os.stat(f).st_mode) == 0o600 and stat.S_IMODE(os.stat(out).st_mode) == 0o700
    assert sorted(os.listdir(folder)) == ["fake_families.py"] and not list(tmp_path.rglob("*.pyc"))
    assert cache() == gym_cache_before                                                       # (no .pyc written or rewritten beside c2_tasks.py or c2_seal.py)
    p = subprocess.run([sys.executable, "-I", str(GYM / "c2_seal.py"), "pin", "--out", str(out)], capture_output=True, text=True, env=env, cwd=tmp_path, timeout=120)
    assert p.returncode == 0 and p.stderr == "" and p.stdout == f"sha256 {sha}\nitems 900\n"
