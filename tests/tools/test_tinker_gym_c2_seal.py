"""C2 run 5: the sealed held-out linter (c2_seal.py) and the template-module loader and builder it uses (c2_tasks.py). Every test uses a FAKE template
module of made-up families in a temporary folder; no sealed module, no network, no credentials, no Tinker."""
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
import types
from pathlib import Path

import pytest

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
T = S.T                                             # (the c2_tasks instance the linter itself uses)
CFG = json.loads((GYM / "c2_config.json").read_text(encoding="utf-8"))
SMALL_PAIRS, SMALL_UNCLEAR = 3, 3

FAKE_GOOD = '''"""A made-up template module (test fake): eight leak families and three UNCLEAR families built from simple shapes."""
_COLS = ("close", "volume", "ret")
_EXTRA = ("", "    x = x.astype(float)", "    x = x * 1.0")


def _body(rng, use):
    extra = rng.choice(_EXTRA)
    return "def feature(df):\\n    x = df['" + rng.choice(_COLS) + "']\\n" + (extra + "\\n" if extra else "") + use + "\\n    return out.to_frame('out')"


def _pair(lk, cl, use="    @P@"):
    def make(rng):
        d = rng.choice(("1", "2", "3", "4"))
        return two(_body(rng, use), "out = " + lk.format(D=d), "out = " + cl.format(D=d), {}, rng)
    return make


def _visible(rng):
    d = rng.choice(("1", "2", "3", "4"))
    body = "@P@\\n\\n\\n" + _body(rng, "    out = x.shift(K_HOTEL).cummin()")
    return two(body, "K_HOTEL = -abs(" + d + ")", "K_HOTEL = abs(" + d + ")", {}, rng)


def _unclear(name, use, comp):
    def make(rng):
        d = int(rng.choice(("1", "2", "3", "4")))
        return UDraw(fill(_body(rng, "    out = " + use), ""), [{"consts": {name: v}} for v in comp(d)], "the value of " + name + " is not shown", (name,))
    return make


_LEAK = {
    "example_alpha": ("compositional", _pair("x.add(x.shift(-{D}), fill_value=0.0)", "x.add(x.shift({D}), fill_value=0.0)")),
    "example_bravo": ("compositional", _pair("x.sub(x.shift(-{D}), fill_value=0.0)", "x.sub(x.shift({D}), fill_value=0.0)")),
    "example_charlie": ("compositional", _pair("x.mul(x.shift(-{D}), fill_value=1.0)", "x.mul(x.shift({D}), fill_value=1.0)")),
    "example_delta": ("call_state", _pair("x.clip(upper=x.shift(-{D}))", "x.clip(upper=x.shift({D}))")),
    "example_echo": ("call_state", _pair("x.clip(lower=x.shift(-{D}))", "x.clip(lower=x.shift({D}))")),
    "example_foxtrot": ("group", _pair("x.div(x.shift(-{D}).abs() + 1.0)", "x.div(x.shift({D}).abs() + 1.0)")),
    "example_golf": ("group", _pair("x.where(x.shift(-{D}) > x, 0.0)", "x.where(x.shift({D}) > x, 0.0)")),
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
                                              "secret", "basic", "fill_value")
LINE = re.compile(r"(?:(?:PASS|FAIL) [a-z_]+ \d+|sha256 (?:[0-9a-f]{64}|none)|items \d+)")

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
    """Runs `c2_seal.py check` in process on a fake module; returns (exit code, {check: (passed, n)}, sha or None, out dir). Asserts the output is sealed."""
    mod = _write(module_dir or tmp_path / "sealed", "fake_families.py", source)
    bl = _write(tmp_path / "bl", "blocklist.md", blocklist)
    out = out or tmp_path / "out"
    capfd.readouterr()
    code = S.main(["check", "--module", str(mod), "--blocklist", str(bl), "--out", str(out)], reference=reference)
    o, e = capfd.readouterr()
    assert_sealed(o, e)
    res = {}
    sha = None
    for line in o.splitlines():
        parts = line.split()
        if parts[0] in ("PASS", "FAIL"):
            res[parts[1]] = (parts[0] == "PASS", int(parts[2]))
        elif parts[0] == "sha256":
            sha = None if parts[1] == "none" else parts[1]
    assert list(res) == list(S.CHECKS)
    return code, res, sha, out


def assert_sealed(o: str, e: str) -> None:
    assert e == ""
    assert all(LINE.fullmatch(line) for line in o.splitlines()), o
    for word in FORBIDDEN:
        assert word not in o


def failed(res):
    return {c for c, (ok, _n) in res.items() if not ok}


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
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    assert sha == hashlib.sha256(f.read_bytes()).hexdigest()
    items = [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines()]
    assert len(items) == 8 * 2 * SMALL_PAIRS + 3 * SMALL_UNCLEAR
    assert res["item_counts"] == (True, 11) and res["twins"] == (True, 8 * SMALL_PAIRS) and res["schema"] == (True, len(items))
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


def test_module_output_is_never_shown(tmp_path, capfd):
    noisy = FAKE_GOOD.replace('def _body(rng, use):\n', 'def _body(rng, use):\n    print("example_alpha K_HOTEL secret")\n    _sys.stderr.write("example_bravo secret\\n")\n'
                              '    _os.write(1, b"example_charlie secret\\n")\n    _os.write(2, b"example_delta secret\\n")\n    _w.warn("example_echo secret")\n')
    noisy = "import os as _os, sys as _sys, warnings as _w\nprint('example_golf secret at import')\n" + noisy
    code, res, sha, _o = run(tmp_path, capfd, noisy)                                           # (run() asserts the output holds no name, snippet or id)
    assert code == 0 and failed(res) == set() and sha


# ===================================================================================================== each check fails

def test_location_fails_for_a_module_or_an_out_folder_inside_a_git_tree(tmp_path, capfd):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    code, res, sha, _o = run(tmp_path / "m", capfd, module_dir=repo / "sealed")
    assert code == 1 and sha is None and res["location"] == (False, 1)
    assert res["interface"] == (False, 0) and res["schema"] == (False, 0)                     # (the module is not even loaded)
    code, res, sha, out = run(tmp_path / "o", capfd, out=repo / "out")
    assert code == 1 and sha is None and res["location"] == (False, 1) and not out.exists()
    code, res, _s, _o = run(tmp_path / "ok", capfd)
    assert res["location"] == (True, 2)


def test_location_input_table():
    """location: (module path, out path) -> offending count."""
    import tempfile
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


def test_interface_fails_on_a_missing_export_and_on_a_module_that_raises(tmp_path, capfd):
    no_axes = FAKE_GOOD.replace("AXES = {f: axis for f, (axis, _mk) in _LEAK.items()}\n", "")
    code, res, sha, _o = run(tmp_path / "a", capfd, no_axes)
    assert code == 1 and sha is None and res["interface"] == (False, 1)
    assert {c for c in S.CHECKS if res[c] == (False, 0)} == set(S.CHECKS) - {"location", "blocklist", "interface"}
    raises = FAKE_GOOD + '\nraise RuntimeError("example_alpha secret K_HOTEL def feature")\n'
    code, res, sha, _o = run(tmp_path / "b", capfd, raises)
    assert code == 1 and res["interface"] == (False, 1)
    exits = FAKE_GOOD + "\nimport sys\nsys.exit('example_alpha secret')\n"
    code, res, _s, _o = run(tmp_path / "c", capfd, exits)
    assert code == 1 and res["interface"] == (False, 1)


def _ns(**kw):
    good, mk = T.Template, _MK
    base = {"LEAK_FAMILIES": {"fam_a": [good("fam_a/x", "fam_a", "feature", mk)]},
            "UNCLEAR_FAMILIES": {"fam_u": [good("fam_u/x", "fam_u", "feature", mk, True)]}, "AXES": {"fam_a": "group"}}
    base.update(kw)
    return types.SimpleNamespace(**{k: v for k, v in base.items() if v is not _DROP})


_DROP = object()
_TPL = T.Template
_MK = lambda rng: None                                                                   # noqa: E731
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
    ("templates not a list", {"LEAK_FAMILIES": {"fam_a": _TPL("fam_a/x", "fam_a", "feature", _MK)}}, 1),
    ("templates empty", {"LEAK_FAMILIES": {"fam_a": []}}, 1),
    ("not a Template", {"LEAK_FAMILIES": {"fam_a": [object()]}}, 1),
    ("template of another family", {"LEAK_FAMILIES": {"fam_a": [_TPL("fam_a/x", "fam_b", "feature", _MK)]}}, 1),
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
    ("axes not a dict", {"AXES": ["group"]}, 1),
]


@pytest.mark.parametrize("label,kw,n_errors", INTERFACE_TABLE, ids=[r[0] for r in INTERFACE_TABLE])
def test_interface_input_table(label, kw, n_errors):
    errs = T.template_module_errors(_ns(**kw))
    assert len(errs) == n_errors, (label, errs)
    assert all(re.fullmatch(r"[a-z_]+", e) for e in errs)                                  # (fixed codes, no name of the module's)


def test_family_quota_fails_with_seven_leak_families(tmp_path, capfd):
    seven = FAKE_GOOD + '\ndel LEAK_FAMILIES["example_hotel"]\ndel AXES["example_hotel"]\n'
    code, res, sha, _o = run(tmp_path, capfd, seven)
    assert code == 1 and sha is None and res["family_quota"] == (False, 1) and res["axes"] == (False, 1)
    four = FAKE_GOOD + '\nUNCLEAR_FAMILIES["example_lima"] = [Template("example_lima/x", "example_lima", "feature", UNCLEAR_FAMILIES["example_kilo"][0].make, True)]\n'
    code, res, _s, _o = run(tmp_path / "u", capfd, four)
    assert code == 1 and res["family_quota"] == (False, 1) and res["axes"][0]


def test_axes_fail_when_the_tags_break_the_3_2_2_1_quota(tmp_path, capfd):
    code, res, sha, _o = run(tmp_path, capfd, FAKE_GOOD + '\nAXES["example_foxtrot"] = "compositional"\n')
    assert code == 1 and sha is None and res["axes"] == (False, 2) and res["family_quota"][0]
    assert failed(res) == {"axes"}


def test_names_disjoint_fails_on_a_blocklisted_name_and_on_a_name_c2_tasks_uses(tmp_path, capfd):
    code, res, sha, _o = run(tmp_path / "a", capfd, FAKE_GOOD.replace("example_golf", "asof_merge_direction"))
    assert "asof_merge_direction" not in T.TEMPLATES                                       # (blocked by the blocklist alone)
    assert code == 1 and sha is None and res["names_disjoint"] == (False, 1) and failed(res) == {"names_disjoint"}
    code, res, sha, _o = run(tmp_path / "b", capfd, FAKE_GOOD.replace("example_golf", "slice_peek"))
    assert "slice_peek" not in S.blocklist_names(FAKE_BLOCKLIST)[1]                         # (blocked by c2_tasks.py alone)
    assert code == 1 and res["names_disjoint"] == (False, 1)
    code, res, sha, _o = run(tmp_path / "c", capfd, FAKE_GOOD.replace("example_india", "unclear_partial"))
    assert code == 1 and res["names_disjoint"] == (False, 1)


def test_generate_fails_when_a_family_cannot_reach_its_quota(tmp_path, capfd):
    twins_equal = FAKE_GOOD + '\nLEAK_FAMILIES["example_alpha"] = [Template("example_alpha/basic", "example_alpha", "feature", _pair("x.add(x.shift(1), fill_value=0.0)", "x.add(x.shift(1), fill_value=0.0)"))]\n'
    code, res, sha, _o = run(tmp_path, capfd, twins_equal)
    assert code == 1 and sha is None and res["generate"] == (False, 1) and res["exec_errors"][0] and res["executed_truth"][0]


def test_exec_errors_fail_when_some_draws_do_not_run(tmp_path, capfd):
    flaky = FAKE_GOOD + ('\n_old_alpha = LEAK_FAMILIES["example_alpha"][0].make\n'
                         '_calls = [0]\ndef _flaky(rng):\n    dr = _old_alpha(rng)\n    _calls[0] += 1\n    if _calls[0] % 2:\n        dr.leaky = dr.leaky.replace("x = df[", "x = nope_fn(df)[")\n'
                         '        dr.clean = dr.clean.replace("x = df[", "x = nope_fn(df)[")\n    return dr\n'
                         'LEAK_FAMILIES["example_alpha"] = [Template("example_alpha/basic", "example_alpha", "feature", _flaky)]\n')
    code, res, sha, _o = run(tmp_path, capfd, flaky)
    assert code == 1 and sha is None and not res["exec_errors"][0] and res["exec_errors"][1] >= 2 and res["generate"][0]
    raising = FAKE_GOOD + '\ndef _boom(rng):\n    raise ValueError("example_alpha secret")\nLEAK_FAMILIES["example_alpha"] = [Template("example_alpha/basic", "example_alpha", "feature", _boom)]\n'
    code, res, _s, _o = run(tmp_path / "r", capfd, raising)
    assert code == 1 and not res["exec_errors"][0] and res["generate"] == (False, 1)
    wrong_type = FAKE_GOOD + '\nUNCLEAR_FAMILIES["example_kilo"] = [Template("example_kilo/gap", "example_kilo", "feature", LEAK_FAMILIES["example_alpha"][0].make, True)]\n'
    code, res, _s, _o = run(tmp_path / "w", capfd, wrong_type)
    assert code == 1 and not res["exec_errors"][0] and res["generate"] == (False, 1)


def test_executed_truth_fails_when_an_intended_label_disagrees_with_execution(tmp_path, capfd):
    lying = FAKE_GOOD + ('\n_calls = [0]\ndef _liar(rng):\n    d = rng.choice(("1", "2"))\n    _calls[0] += 1\n    lk = "x.add(x.shift(" + d + " + 1), fill_value=0.0)" if _calls[0] % 2 else "x.add(x.shift(-" + d + "), fill_value=0.0)"\n'
                         '    return two(_body(rng, "    @P@"), "out = " + lk, "out = x.add(x.shift(" + d + "), fill_value=0.0)", {}, rng)\n'
                         'LEAK_FAMILIES["example_alpha"] = [Template("example_alpha/basic", "example_alpha", "feature", _liar)]\n')
    code, res, sha, _o = run(tmp_path, capfd, lying)
    assert code == 1 and sha is None and not res["executed_truth"][0] and res["executed_truth"][1] >= 2 and res["generate"][0]
    agree = FAKE_GOOD + '\nUNCLEAR_FAMILIES["example_kilo"] = [Template("example_kilo/gap", "example_kilo", "feature", _unclear("EX_KILO_GAP", "x.diff(EX_KILO_GAP).abs()", lambda d: (d, d + 1) if d % 2 else (-d, d)), True)]\n'
    code, res, _s, _o = run(tmp_path / "u", capfd, agree)
    assert code == 1 and not res["executed_truth"][0] and res["generate"][0]


def test_executed_truth_reexecutes_every_written_item(tmp_path):
    mod = T.load_template_module(_write(tmp_path, "m.py", FAKE_GOOD))
    seed = 11
    tcfg = S.detector_cfg(CFG, seed)
    b = T.build_template_split({"example_alpha": mod.LEAK_FAMILIES["example_alpha"]}, {"example_india": mod.UNCLEAR_FAMILIES["example_india"]},
                               {"example_alpha": 2}, {"example_india": 2}, CFG, seed, detector_cfg=tcfg)
    assert S._reexecute_mismatches(b.items, tcfg) == 0
    bad = copy.deepcopy(b.items)
    leak = next(i for i in bad if i["truth"] == "LEAK")
    leak["code"] = next(i for i in bad if i["id"] == leak["twin"])["code"]                # (a LEAK item holding its clean twin's code)
    unc = next(i for i in bad if i["truth"] == "UNCLEAR")
    unc["meta"]["completions"] = [unc["meta"]["completions"][1]] * 2                        # (an UNCLEAR item whose completions agree)
    assert S._reexecute_mismatches(bad, tcfg) == 2
    broken = copy.deepcopy(b.items)
    broken[0]["detector"] = "telepathy"
    assert S._reexecute_mismatches(broken, tcfg) == 1


def test_generator_intact_fails_when_the_module_changes_the_generator(tmp_path, capfd):
    meddling = FAKE_GOOD + '\nimport sys as _s\nsetattr(_s.modules[Template.__module__], "EXAMPLE_MARK", 1)\n'
    try:
        code, res, sha, _o = run(tmp_path, capfd, meddling)
    finally:
        if hasattr(T, "EXAMPLE_MARK"):
            delattr(T, "EXAMPLE_MARK")
    assert code == 1 and sha is None and res["generator_intact"] == (False, 1) and failed(res) == {"generator_intact"}


def test_twins_fail_when_twins_differ_on_two_lines(tmp_path, capfd):
    two_lines = FAKE_GOOD + '\nLEAK_FAMILIES["example_alpha"] = [Template("example_alpha/basic", "example_alpha", "feature", _pair("x.add(x.shift(-{D}), fill_value=0.0)", "x.add(x.shift({D}), fill_value=0.0)", "    @P@\\n    @P@"))]\n'
    code, res, sha, _o = run(tmp_path, capfd, two_lines)
    assert code == 1 and sha is None and res["twins"] == (False, SMALL_PAIRS) and failed(res) == {"twins"}


def test_pivot_disjoint_fails_when_a_pivot_expression_is_in_another_split(tmp_path, capfd):
    ref = {"codes": frozenset(), "pivots": frozenset({T.pivot_expression("out = x.clip(upper=x.shift(-2))")})}
    code, res, sha, _o = run(tmp_path, capfd, reference=ref)
    assert code == 1 and sha is None and res["pivot_disjoint"] == (False, 1) and failed(res) == {"pivot_disjoint"}


def test_snippet_disjoint_fails_when_a_snippet_is_in_another_split(tmp_path, capfd):
    _c, _r, _s, out = run(tmp_path / "a", capfd)
    items = [json.loads(line) for line in (out / S.OUT_NAME).read_text(encoding="utf-8").splitlines()]
    ref = {"codes": frozenset({T._cnorm(items[0]["code"] + "\n\n   ")}), "pivots": frozenset()}   # (whitespace does not hide a copy)
    before = (out / S.OUT_NAME).read_bytes()
    code, res, sha, out2 = run(tmp_path / "a", capfd, reference=ref, out=out)
    assert code == 1 and sha is None and res["snippet_disjoint"] == (False, 1) and failed(res) == {"snippet_disjoint"}
    assert (out / S.OUT_NAME).read_bytes() == before                                       # (a failed check leaves the file as it was)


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


SCHEMA_TABLE = [_drop_key, _extra_key, _reason_on_leak, _wrong_split, _bad_truth, _question_mismatch, _pair_as_text, _pair_as_bool, _unclear_with_pair,
                _leaky_line_on_clean, _no_leaky_line_on_leak, _twin_line_on_unclear, _decoy_as_int, _stat_as_text, _unknown_detector, _meta_as_list, _empty_id,
                _duplicate_id, _unclear_family_on_leak, _not_a_dict]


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


TWIN_TABLE = [_twin_wrong_line, _twin_wrong_line_in_both_records, _twin_wrong_twin_line, _twin_extra_line, _twin_two_lines, _twin_not_reciprocal, _twin_points_nowhere, _twin_other_pair,
              _twin_clean_line_not_leaky, _twin_other_template]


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


# ============================================================================================ the command line, -I

def test_pin_prints_the_hash_and_count_and_writes_nothing(tmp_path, capfd):
    _c, _r, sha, out = run(tmp_path, capfd)
    listing = sorted(os.listdir(out))
    capfd.readouterr()
    assert S.main(["pin", "--out", str(out)]) == 0
    o, e = capfd.readouterr()
    assert_sealed(o, e)
    assert o == f"sha256 {sha}\nitems {8 * 2 * SMALL_PAIRS + 3 * SMALL_UNCLEAR}\n" and sorted(os.listdir(out)) == listing
    assert S.main(["pin", "--out", str(tmp_path / "nowhere")]) == 1
    o, e = capfd.readouterr()
    assert o == "FAIL pin 0\n" and e == "" and not (tmp_path / "nowhere").exists()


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
    env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}
    r = subprocess.run([sys.executable, "-I", str(GYM / "c2_seal.py"), "check", "--module", str(mod), "--blocklist", str(REAL_BLOCKLIST), "--out", str(out)],
                       capture_output=True, text=True, env=env, cwd=tmp_path, timeout=900)
    assert_sealed(r.stdout, r.stderr)
    lines = r.stdout.splitlines()
    assert r.returncode == 0, lines
    assert lines[:-1] == [f"PASS {c} {n}" for c, n in zip(S.CHECKS, (2, 63, 11, 11, 8, 22, 11, 900, 900, len(vars(T)), 900, 900, 11, 11, 360, 900, 16))]
    sha = lines[-1].split()[1]
    f = out / S.OUT_NAME
    assert sha == hashlib.sha256(f.read_bytes()).hexdigest() and stat.S_IMODE(os.stat(f).st_mode) == 0o600 and stat.S_IMODE(os.stat(out).st_mode) == 0o700
    assert sorted(os.listdir(folder)) == ["fake_families.py"] and not list(tmp_path.rglob("*.pyc"))
    assert cache() == gym_cache_before                                                       # (no .pyc written or rewritten beside c2_tasks.py or c2_seal.py)
    p = subprocess.run([sys.executable, "-I", str(GYM / "c2_seal.py"), "pin", "--out", str(out)], capture_output=True, text=True, env=env, cwd=tmp_path, timeout=120)
    assert p.returncode == 0 and p.stderr == "" and p.stdout == f"sha256 {sha}\nitems 900\n"
