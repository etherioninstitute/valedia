"""Mutation check for the C1 trainer: does each guard in tools/tinker_gym/c1_train.py have a test that fails without it?

    python3 tools/c1_mutants.py --check                       # every mutation applies exactly once and no two make the same source (no tests run)
    python3 tools/c1_mutants.py --list
    ~/valedia-data/bin/test-slot c1build python3 tools/c1_mutants.py [--only NAME ...] [--python PY]

For each mutant the runner copies the gym folder and the test files to a fresh folder under $TMPDIR (test-slot sets it),
applies the edit(s), and runs pytest on the copy. A mutant is KILLED when pytest exits 1 and at least one failing test is
a failing test (any: the message guard and the property test count too). Tests whose name starts with `test_source_` read the driver's own source text and are DESELECTED in
every run. The message guard (`test_every_message_interpolation_*`, built on tests/tools/_message_guard.py) is NOT
deselected: it reads the text of the mutated source, so a mutant that puts a raw name or exception back into a message IS
killed by the text alone (that is its job). The runner also deselects the one test that needs the real repository checkout
(`other_start_refusals_come_from_the_c0_preflight`). The baseline (no edit) must
pass first, or nothing is reported. A mutant marked `equiv` is semantically equivalent (another guard makes the same
refusal, or the line is a race-only hardening) and is reported but not counted in the total.

Exit code: 0 when every counted mutant is killed, 1 when one survives or errors, 2 when the baseline fails or an edit
does not apply. `--before-each CMD` runs a command before every mutant (for example a collector-health check) and stops
at once if it fails. No network and no Tinker call are involved: the tests use fake clients."""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GYM = REPO / "tools" / "tinker_gym"
TESTS = (REPO / "tests" / "tools" / "test_tinker_gym_c1_train.py", REPO / "tests" / "tools" / "test_tinker_gym.py",
         REPO / "tests" / "tools" / "_message_guard.py")
DESELECT_K = "not test_source_ and not other_start_refusals_come_from_the_c0_preflight"
DEFAULT_PYTHON = "/Volumes/NIMROD_SSD/Qwen-Weight-Space/valedia-trader/.venv/bin/python"

C = "c1_train.py"
T = "train.py"
EQ = "equiv"

# The first lines of clear_orphan_prereg and adopt_folder are alike; these blocks are unique to each.
_CO_HEAD = ("    problem = pin_problem(ledger)\n    if problem:\n        raise LedgerRefused(problem)\n"
            "    bak = Path(ledger).with_name(Path(ledger).name + \".bak\")\n"
            "    if _blank(ledger) and not _blank(bak):\n"
            "        raise LedgerRefused(f\"the ledger is missing or empty but {_n(bak.name)} holds records: restore from .bak\")\n"
            "    if not _blank(ledger) and _lines_missing(bak, ledger):\n"
            "        raise LedgerRefused(f\"the ledger lacks lines that {_n(bak.name)} holds: restore from .bak\")\n"
            "    if not _pinned_and_healthy(ledger):\n")
_AD_HEAD = ("    folder = _exact_run_folder(runs_root, run_id)\n    ident = _identity(folder)\n    problem = pin_problem(ledger)                  # read-only first: a refusal writes no lock and makes no runs/ folder\n"
            "    if problem:\n        raise LedgerRefused(problem)\n    _adopt_plan(runs_root, ledger, folder, run_id)\n"
            "    with ledger_lock(ledger):\n        _same_folder(runs_root, run_id, ident)\n        problem = pin_problem(ledger)\n"
            "        if problem:\n            raise LedgerRefused(problem)\n        return _adopt_booking(runs_root, ledger, folder, run_id)\n")


def _ad(old: str, new: str) -> list[tuple[str, str]]:
    assert old in _AD_HEAD
    return [(_AD_HEAD, _AD_HEAD.replace(old, new))]                  # (every occurrence: the pin check is made twice)


def _co(old: str, new: str) -> list[tuple[str, str]]:
    assert old in _CO_HEAD
    return [(_CO_HEAD, _CO_HEAD.replace(old, new, 1))]


# (name, file, [(old, new), ...], note)   `note` == "equiv: reason" marks an equivalent mutant.
MUTANTS: list[tuple[str, str, list[tuple[str, str]], str]] = [
    # ---- spend ledger: reservation, close, lock, total
    ("no_reservation", C, [("token = reserve_spend(ledger, run_dir.name, args.base_model, args.cost_cap_usd)",
                            'token = "t" * 32')], ""),
    ("reservation_not_full_cap", C, [("token = reserve_spend(ledger, run_dir.name, args.base_model, args.cost_cap_usd)",
                                      "token = reserve_spend(ledger, run_dir.name, args.base_model, 0.01)")], ""),
    ("reserve_no_lock", C, [("    with ledger_lock(ledger):\n        if (not _exists_strict(pin_path(ledger)) and ledger_healthy(ledger)",
                             "    if True:\n        if (not _exists_strict(pin_path(ledger)) and ledger_healthy(ledger)")], ""),
    ('reserve_cap_check_removed', C, [('    if prior + cap_usd > OWNER_C1_CAP_USD:', '    if False:')], ''),
    ('reserve_read_outside_lock', C, [('        _reserve_refusal(ledger, run_id, cap_usd)           # the same checks again under the lock: the state may have changed\n', '')], ''),
    ("reserve_runid_dup_check_removed", C, [("if _exists_strict(ledger) and run_id in ledger_run_ids(ledger):", "if False:")], ""),
    ('reserve_missing_reason_removed', C, [('    why = ledger_missing_reason(Path(ledger).parent, ledger, skip=run_id)\n    if why:', '    why = None\n    if why:')], ''),
    ('reserve_prepin_gone', C, [('        if (not _exists_strict(pin_path(ledger)) and ledger_healthy(ledger)\n                and folders_vs_ledger(Path(ledger).parent, ledger, run_id) is None):\n            write_pin(ledger)\n        _reserve_refusal(ledger, run_id, cap_usd)           # the same checks again under the lock: the state may have changed\n', '        _reserve_refusal(ledger, run_id, cap_usd)           # the same checks again under the lock: the state may have changed\n')], ''),
    ('reserve_prepin_unhealthy', C, [('        if (not _exists_strict(pin_path(ledger)) and ledger_healthy(ledger)\n                and folders_vs_ledger(Path(ledger).parent, ledger, run_id) is None):\n            write_pin(ledger)\n', '        if (not _exists_strict(pin_path(ledger))\n                and folders_vs_ledger(Path(ledger).parent, ledger, run_id) is None):\n            write_pin(ledger)\n')], ''),
    ("reserve_no_backup", C, [("            backup_ledger(ledger)\n            update_pin(ledger)                               #",
                               "            update_pin(ledger)                               #")], ""),
    ("reserve_pin_not_updated", C, [("            update_pin(ledger)                               # the pin is a high-water mark",
                                     "            pass                               # the pin is a high-water mark")], ""),
    ("close_not_under_lock", C, [("                        with ledger_lock(ledger):                          # closes are written under the same lock",
                                  "                        if True:                          # closes are written under the same lock")], ""),
    ('close_no_backup', C, [('                            close_landed = "line"                          # from here the close line IS in the ledger\n                            backup_ledger(ledger)\n', '                            close_landed = "line"                          # from here the close line IS in the ledger\n')], ''),
    ("close_pin_not_updated", C, [("                            update_pin(ledger)                             # the high-water mark moves after the write",
                                   "                            pass")], ""),
    ("close_token_dropped", C, [('"token": token,\n                           "mode": args.mode', '"token": "x" * 32,\n                           "mode": args.mode')], ""),
    ('close_failure_ignored', C, [('                        state["ledger_failed"], state["status"] = True, "INVALID_LEDGER"\n                        code = EXIT_ERROR', '                        pass')], ''),
    ("token_ignored_in_matching", C, [('        if rec["token"] is not None:\n            tokened', '        if False:\n            tokened')], ""),
    ("open_reservation_ignored", C, [('            if not closed_only:\n                total += sum(r["amount"] for r in runs["reserve"][len(runs["close"]):])',
                                      "            if True:\n                pass")], ""),
    ("unmetered_not_in_close", C, [('max(c["amount"] + c["unmetered"], c["recorded"] or 0.0)', 'c["amount"]')], ""),
    ("recorded_ignored", C, [('max(c["amount"] + c["unmetered"], c["recorded"] or 0.0)', 'c["amount"] + c["unmetered"]')], ""),
    ("unknown_model_skipped", C, [("if (m in PRICES and not is_paid(m)) or (model is not None and m != model) or rec[\"event\"] == \"orphan_cleared\":",
                                   "if (m not in PRICES or not is_paid(m)) or (model is not None and m != model) or rec[\"event\"] == \"orphan_cleared\":")], ""),
    ("legacy_pairing_by_runid_removed", C, [('key = rec["run_id"] if rec["run_id"] is not None else f"_anon{n}"',
                                             'key = f"_anon{n}"')], ""),
    ("amount_bool_allowed", C, [("    if isinstance(v, bool) or not isinstance(v, (int, float)):\n        raise ValueError(\"bad amount\")",
                                 "    if not isinstance(v, (int, float)):\n        raise ValueError(\"bad amount\")")], ""),
    ("amount_negative_allowed", C, [("    if not math.isfinite(x) or x < 0:\n        raise ValueError(\"bad amount\")",
                                     "    if not math.isfinite(x):\n        raise ValueError(\"bad amount\")")], ""),
    ("amount_overflow_uncaught", C, [("    except OverflowError:\n        raise ValueError(\"bad amount\")", "    except OverflowError:\n        raise")], ""),
    ("nonstring_model_allowed", C, [("            if not isinstance(model, str) or not model or not (run_id is None or isinstance(run_id, str)):",
                                     "            if False:")], ""),
    ("token_type_unchecked", C, [("            if token is not None and (not isinstance(token, str) or not token):", "            if False:")], ""),
    ("recursion_in_ledger_read", C, [("        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):\n            raise ValueError(f\"{_n(Path(path).name)} line",
                                      "        except (ValueError, KeyError, TypeError, AttributeError):\n            raise ValueError(f\"{_n(Path(path).name)} line")], ""),
    # ---- main-level gate
    ("paid_spend_ledger_allowed", C, [("        if args.spend_ledger:                                                # one ledger, always",
                                       "        if False:                                                # one ledger, always")], ""),
    ('ensure_pin_not_called', C, [('            ensure_pin(args.ledger_path)                           # pin a healthy unpinned ledger: after EVERY refusal above', '            pass')], ''),
    ("gate_missing_reason_removed", C, [("                why = ledger_missing_reason(root, args.ledger_path)\n                if why:",
                                         "                why = None\n                if why:")], ""),
    ("gate_prior_check_removed", C, [("                if prior + args.cost_cap_usd > OWNER_C1_CAP_USD:", "                if False:")], ""),
    ("unmetered_floor_removed", C, [("and args.unmetered_reserve_usd < MIN_PAID_UNMETERED_RESERVE_USD):", "and False):")], ""),
    ("checkpoint_floor_removed", C, [("args.checkpoint_usd < MIN_PAID_CHECKPOINT_USD", "False")], ""),
    ("free_default_ledger_allowed", C, [("            on_protected = any(same_path(args.spend_ledger, q) for q in protected)", "            on_protected = False")], ""),
    ("free_protected_only_default", C, [("        protected = [dl, dl.with_name(dl.name + \".bak\"), dl.with_name(dl.name + \".bak.tmp\"), dl.parent / LOCK_NAME,\n"
                                         "                     pin_path(dl), pin_path(dl).with_name(PIN_NAME + \".tmp\")]",
                                         "        protected = [dl]")], ""),
    ("make_run_id_ignores_taken", C, [(' and f"c1-{day}{letter}" not in (taken or ()):', ":")], ""),
    ("main_passes_no_taken", C, [("make_run_id(root, taken=ledger_run_ids(args.ledger_path))", "make_run_id(root)")], ""),
    ("fileexists_not_caught", C, [("    except FileExistsError:", "    except ZeroDivisionError:")], ""),
    ("runtime_error_not_caught", C, [("    except (ValueError, RuntimeError) as exc:                 # a bad id", "    except ValueError as exc:                 # a bad id")], ""),
    ("overflow_not_caught_in_main", C, [("except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:\n                problems",
                                         "except (OSError, ValueError, TypeError, RecursionError) as exc:\n                problems")], ""),
    # ---- free runs write nowhere near the paid ledger
    ("free_writes_the_paid_ledger", C, [('                        append_free_log(Path(ledger) if getattr(args, "ledger_explicit", False)   # its backup, pin or lock\n'
                                         '                                        else run_dir / "free_log.jsonl", rec)',
                                         "                        append_free_log(Path(ledger), rec)")], ""),
    ("free_run_takes_the_ledger_lock", C, [("                    else:                                                  # a free run never touches the paid ledger,",
                                            "                    elif ledger_lock(ledger).__enter__() is None:")], ""),
    # ---- files the guard writes: regular files only, exclusive opens
    ("files_regular_check_removed", C, [("        _only_regular(q, what)\n    return Path(os.path.realpath(p))", "        pass\n    return Path(os.path.realpath(p))")], ""),
    ("only_regular_catch_all", C, [("    except FileNotFoundError:\n        return\n    if not stat.S_ISREG(mode):", "    except OSError:\n        return\n    if not stat.S_ISREG(mode):")], ""),
    ("symlink_ledger_allowed", C, [("    if os.path.islink(p) or os.path.islink(p.parent):\n        raise LedgerRefused(f\"{_n(p.name)}: the ledger or its folder is a symbolic link\")",
                                    "    if False:\n        raise LedgerRefused(f\"{_n(p.name)}: the ledger or its folder is a symbolic link\")")], ""),
    ("hardlink_check_removed", C, [("st.st_nlink > 1", "p.stat().st_nlink > 99")], ""),
    ("write_new_guard_removed", C, [("        if not stat.S_ISREG(os.lstat(path).st_mode):\n            raise LedgerRefused(f\"{_n(Path(path).name)} is not a regular file: refused\")\n        os.unlink(path)",
                                     "        os.unlink(path)")], ""),
    ("write_new_no_excl", C, [("os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW", "os.O_WRONLY | os.O_CREAT | os.O_TRUNC")], ""),
    ("write_new_no_nofollow", C, [("os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW", "os.O_WRONLY | os.O_CREAT | os.O_EXCL")],
     "equiv: O_CREAT|O_EXCL already fails on any existing path, a symlink included; NOFOLLOW is belt and braces"),
    ('backup_plain_open', C, [('        _write_new_file(tmp, real.read_bytes())\n        os.replace(tmp, bak)', '        open(tmp, "wb").write(real.read_bytes())\n        os.replace(tmp, bak)')], ''),
    ("pin_plain_open", C, [("    _write_new_file(tmp, (json.dumps({\"version\": PIN_VERSION,", "    open(tmp, \"wb\").write((json.dumps({\"version\": PIN_VERSION,")], ""),
    ("backup_shrink_allowed", C, [("    if missing:\n        raise LedgerRefused(f\"{_n(real.name)} lacks", "    if False:\n        raise LedgerRefused(f\"{_n(real.name)} lacks")], ""),
    ("backup_not_atomic", C, [("    os.replace(tmp, bak)", "    bak.write_bytes(tmp.read_bytes())")], ""),
    ("lines_missing_as_set", C, [("return sum((want - have).values())", "return len(set(want) - set(have))")], ""),
    # ---- pin: place, high-water mark, health
    ('pin_mismatch_ignored', C, [('    if not same_path(pinned, ledger, unsure=False):', '    if False:')], ''),
    ("pin_old_format_accepted", C, [("    if rec.get(\"version\") != PIN_VERSION:", "    if False:")], ""),
    ("pin_line_count_ignored", C, [("    if len(lines) < n:", "    if False:")], ""),
    ("pin_hash_ignored", C, [("    if _lines_hash(lines[:n]) != sha:", "    if False:")], ""),
    ("pin_floor_ignored", C, [("    if prior_closed + 1e-9 < floor:", "    if False:")], ""),
    ("pin_fields_unchecked", C, [("        if (isinstance(n, bool) or not isinstance(n, int) or n < 0 or not isinstance(sha, str)\n"
                                  "                or isinstance(floor, bool) or not isinstance(floor, (int, float)) or not math.isfinite(floor)):\n"
                                  "            raise ValueError",
                                  "        if False:\n            raise ValueError")], ""),
    ("home_from_env", C, [("return Path(pwd.getpwuid(os.getuid()).pw_dir)", "return Path.home()")], ""),
    ("ensure_pin_ignores_health", C, [("        if (_exists_strict(pin_path(ledger)) or not ledger_healthy(ledger)\n", "        if (_exists_strict(pin_path(ledger))\n")], ""),
    ("ensure_pin_creates_folders", C, [("    if _exists_strict(pin_path(ledger)) or not _exists_strict(ledger):      # nothing to pin", "    if _exists_strict(pin_path(ledger)):      # nothing to pin")], ""),
    ("ensure_pin_no_inner_recheck", C, [("        if (_exists_strict(pin_path(ledger)) or not ledger_healthy(ledger)\n", "        if (not ledger_healthy(ledger)\n")], ""),
    ("healthy_ignores_bak", C, [("        return not _lines_missing(Path(ledger).with_name(Path(ledger).name + \".bak\"), ledger)", "        return True")], ""),
    ("healthy_ignores_unreadable", C, [("        _read_ledger(Path(ledger))\n        return not", "        return not")], ""),
    ("healthy_ignores_blank", C, [("        if _blank(ledger):\n            return False\n        _read_ledger", "        _read_ledger")], ""),
    ("gate_superset_removed", C, [("        if _lines_missing(bak, ledger):                 # a truncated", "        if False:                 # a truncated")], ""),
    ("gate_bak_blank_ledger_ignored", C, [("    if not _blank(bak):\n        return f\"the spend ledger is missing or empty but {_n(bak.name)} holds records: restore from .bak\"",
                                           "    if False:\n        return f\"the spend ledger is missing or empty but {_n(bak.name)} holds records: restore from .bak\"")], ""),
    # ---- the run folders vouch for the ledger on every paid gate (repair 10)
    ('folders_close_check_removed', C, [('        if (kind == "paid" and not cleared_ok and _exists_strict(d / "final.json") and d.name not in closed\n                and not _final_is_exempt(d)):', '        if False:')], ''),
    ('folders_invalid_ledger_exemption_removed', C, [('and not _final_is_exempt(d)):', 'and False):')], ''),
    ("folders_money_ignored", C, [("        shows = kind == \"paid\" or c0_paid or (kind in (\"none\", \"free\") and _shows_money(d, free=kind == \"free\"))", "        shows = kind == \"paid\" or c0_paid")], ""),
    ("folders_skip_ignored", C, [("                if d.name == skip and top and _fresh_own(d):\n                    continue", "                if False:\n                    continue")], ""),
    ("gate_folder_check_removed", C, [("        return folders_vs_ledger(runs_root, ledger, skip)         # the folders vouch", "        return None         # the folders vouch")], ""),
    ("ensure_pin_ignores_folders", C, [("                or folders_vs_ledger(Path(ledger).parent, ledger) is not None):", "                or False):")], ""),
    ("reserve_prepin_ignores_folders", C, [("                and folders_vs_ledger(Path(ledger).parent, ledger, run_id) is None):", "                and True):")], ""),
    ("lld_dangling_ignored", C, [("        if _link_state(d) is not None:              # a symlink whose target is gone (or a loop) cannot be judged: it counts as spend\n            return d.name", "        if False:\n            return d.name")], ""),
    ("free_log_follows_symlink", C, [("os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW", "os.O_WRONLY | os.O_APPEND | os.O_CREAT")], ""),
    # ---- C0 folders, adopt-folder, recursion, fresh own folder (repair 11)
    ("c0_folder_not_recognised", C, [('    return "free", ids[0]', '    return "none", None')], ""),
    ("c0_nonfree_model_is_free", C, [('        return "paid", paid', '        return "free", paid')], ""),
    ("adopt_amount_ignored", C, [('        amount = ev["recorded"]\n', '        amount = 0.0\n')], ""),
    ('adopt_twice_allowed', C, [('    if mine and not (reserves and len(reserves) == len(mine)', '    if False and mine and not (reserves and len(reserves) == len(mine)')], ''),
    ('adopt_unreadable_allowed', C, [('    if kind == "unreadable":\n        return mine, reserves, f"run folder {run_id} cannot be read or understood: repair it first", False', '    if False:\n        return mine, reserves, f"run folder {run_id} cannot be read or understood: repair it first", False')], ''),
    ('adopt_evidence_unreadable_allowed', C, [('    if close_evidence(folder, kind) is None:\n        return mine', '    if False:\n        return mine')], ''),
    ("adopt_token_dropped", C, [("            rec[\"token\"] = reserves[-1][\"token\"]", "            pass")], ""),
    ("adopt_lowers_a_reservation", C, [("            amount = max(amount, reserves[-1][\"amount\"])               # never lower than what was reserved", "            pass")], ""),
    ("adopt_unfinished_reservation_allowed", C, [("and kind == \"paid\" and _exists_strict(folder / \"final.json\")):", "and kind == \"paid\"):")], ""),
    ("adopt_blank_ledger_with_bak_ok", C, [("        if _blank(ledger) and not _blank(bak):\n            raise LedgerRefused(f\"the ledger is missing or empty but {_n(bak.name)} holds records: restore from .bak\")\n        if not _blank(ledger) and _lines_missing(bak, ledger):\n            raise LedgerRefused(f\"the ledger lacks lines that {_n(bak.name)} holds: restore from .bak\")\n        recs = _read_ledger(ledger) if _exists_strict(ledger) else []\n        kind, model",
                                            "        recs = _read_ledger(ledger) if _exists_strict(ledger) else []\n        kind, model")], ""),
    ("remedy_names_the_wrong_command", C, [("--mode adopt-folder --run-id {d.name} (its spend is taken", "--mode clear-orphan --run-id {d.name} (its spend is taken")], ""),
    ("folders_strays_ignored", C, [("            elif not (_ignorable_file(d) or (top and d.name in KNOWN_RUNS_FILES and d.is_file() and not os.path.islink(d))):", "            elif False:")], ""),
    ("folders_lock_not_known", C, [("KNOWN_RUNS_FILES = (LEDGER_NAME, LEDGER_NAME + \".bak\", LEDGER_NAME + \".bak.tmp\", LOCK_NAME)", "KNOWN_RUNS_FILES = (LEDGER_NAME, LEDGER_NAME + \".bak\", LEDGER_NAME + \".bak.tmp\")")], ""),
    ("folders_live_symlinks_skipped", C, [("            if is_folder:\n                if d.name == skip and top and _fresh_own(d):", "            if os.path.islink(d):\n                continue\n            if is_folder:\n                if d.name == skip and top and _fresh_own(d):")], ""),
    ("folders_free_money_ignored", C, [("        shows = kind == \"paid\" or c0_paid or (kind in (\"none\", \"free\") and _shows_money(d, free=kind == \"free\"))\n        if not shows:", "        shows = kind == \"paid\" or c0_paid or (kind in (\"none\",) and _shows_money(d, free=kind == \"free\"))\n        if not shows:")], ""),
    ('folders_none_checkpoint_ignored', C, [('        shows = kind == "paid" or c0_paid or (kind in ("none", "free") and _shows_money(d, free=kind == "free"))\n        if not shows:', '        shows = kind == "paid" or c0_paid or (kind in ("none", "free") and _shows_money(d, free=True))\n        if not shows:')], "equiv: the term only differs for kind 'none' with a post-open record, and then `_c0_evidence` (c1_train.py:2673: kind != 'free' and a post-open record exists -> 'post_open') has already made c0_paid true at c1_train.py:2365, so `shows` (c1_train.py:2366) is true before `_shows_money` is evaluated"),
    ('final_status_fails_open', C, [('    except (OSError, ValueError, AttributeError, RecursionError):\n        return None\n\n\ndef _final_is_exempt', '    except (OSError, ValueError, AttributeError, RecursionError):\n        return "INVALID_LEDGER"\n\n\ndef _final_is_exempt')], ''),
    ("skip_hides_any_folder", C, [("                if d.name == skip and top and _fresh_own(d):", "                if d.name == skip and top:")], ""),
    ("lld_skip_hides_any_folder", C, [("        if d.name == skip and _fresh_own(d):", "        if d.name == skip:")], ""),
    ("fresh_own_ignores_final", C, [("        return _never_spent(f) and not os.path.lexists(f / \"final.json\")\n    except (OSError, ValueError, TypeError, RecursionError):", "        return _never_spent(f)\n    except (OSError, ValueError, TypeError, RecursionError):")], "equiv: final.json is not in _FRESH_RUN_FILES (c1_train.py:1694), so the name check at c1_train.py:1708 has already returned False for an own folder that holds one; the final.json test at c1_train.py:1719 answers only a final.json written between that listing and the test (a race, still answered False)"),
    ("blank_gate_skips_folders", C, [("    return problem or folders_vs_ledger(runs_root, ledger, skip)", "    return problem")], ""),
    # ---- repair 12: adopt records what a real close would, messages, ordinary files
    ("ad_free_folder_booked_free", C, [('"model": model if kind == "paid" else PAID_MODEL', '"model": model if kind in ("paid", "free") else PAID_MODEL')], ""),
    ("ad_unknown_booked_free", C, [('"model": model if kind == "paid" else PAID_MODEL', '"model": model or FREE_MODEL')], ""),
    ('ce_no_final_max', C, [('        metered = max(cost, final_spent, seen)', '        metered = max(cost, seen)')], 'equiv: the loop at c1_train.py:2905 already puts every spent_usd of final.json, top level included, into `seen` (as an absolute value), so `max(cost, final_spent, seen)` at c1_train.py:2939 equals `max(cost, seen)`'),
    ("ce_nonfinite_ok", C, [("isinstance(v, (int, float)) and math.isfinite(v)) else None", "isinstance(v, (int, float))) else None")], ""),
    ("ce_unmetered_ignored", C, [("        recorded = close_recorded_usd(metered, unmetered)", "        recorded = metered")], ""),
    ("ce_incomplete_not_floored", C, [("        if counted and not complete:", "        if False:")], ""),
    ("ce_cap_cmp_dropped", C, [("            if limit > recorded:", "            if True:")], ""),
    ("ce_hard_cap_fallback_zero", C, [("            limit = cap if cap is not None else HARD_CAP_USD", "            limit = cap if cap is not None else 0.0")], ""),
    ("ce_log_cap_ignored", C, [("        if cap is None:\n            cap = log_cap", "        pass")], ""),
    ("ce_log_reserve_ignored", C, [("        if unmetered is None:\n            unmetered = log_reserve", "        pass")], ""),
    ("ce_counted_paid_only", C, [('        counted = kind == "paid" or _c0_evidence(f) is not None or (kind in ("none", "free") and _shows_money(f, free=kind == "free"))', '        counted = kind == "paid"')], ""),
    ("ce_complete_never", C, [("                complete = not paid_bench", "                pass")], ""),
    ("ce_zero_final_complete_only_if_spent", C, [("                complete = not paid_bench", "                complete = final_spent > 0 and not paid_bench")], ""),
    ("ce_num_no_abs", C, [("    return abs(float(v)) if (not isinstance(v, bool)", "    return float(v) if (not isinstance(v, bool)")], ""),
    ("ce_bad_cost_skipped", C, [("                        if usd is None:\n                            return None\n                        cost += usd", "                        if usd is None:\n                            continue\n                        cost += usd")], ""),
    ('ce_bad_final_spent_zero', C, [('                final_spent = _num(fin["spent_usd"])\n                if final_spent is None:', '                final_spent = _num(fin["spent_usd"]) or 0.0\n                if final_spent is None:')], "equiv: a non-numeric top-level spent_usd returns None in the loop at c1_train.py:2905, before `_num(fin['spent_usd'])` at c1_train.py:2911 is reached, so `or 0.0` can only turn an already-numeric 0.0 into 0.0"),
    ("ce_bad_final_reserve_ok", C, [('                unmetered = _num(fin["unmetered_reserve_usd"])\n                if unmetered is None:\n                    return None', '                unmetered = _num(fin["unmetered_reserve_usd"])\n                if unmetered is None:\n                    pass')], ""),
    ("ce_bad_prereg_cap_ok", C, [('                cap = _num(caps["cost_cap_usd"])\n                if cap is None:\n                    return None', '                cap = _num(caps["cost_cap_usd"])\n                if cap is None:\n                    pass')], ""),
    ("ce_bad_prereg_reserve_ok", C, [('                pre_reserve = _num(caps["unmetered_reserve_usd"])\n                if pre_reserve is None:\n                    return None', '                pre_reserve = _num(caps["unmetered_reserve_usd"])\n                if pre_reserve is None:\n                    pass')], ""),
    ("ce_default_spent_only", C, [('(kind == "paid" or metered > 0) else 0.0', '(metered > 0) else 0.0')], ""),
    ("ce_default_paid_only", C, [('(kind == "paid" or metered > 0) else 0.0', '(kind == "paid") else 0.0')], ""),
    ("ce_default_reserve_zero", C, [("            unmetered = MIN_PAID_UNMETERED_RESERVE_USD if (kind == \"paid\" or metered > 0) else 0.0", "            unmetered = 0.0")], ""),
    ("ce_final_reserve_ignored", C, [('            if "unmetered_reserve_usd" in fin:', "            if False:")], ""),
    ("ce_prereg_reserve_ignored", C, [("                if unmetered is None:\n                    unmetered = pre_reserve", "                pass")], ""),
    ("close_formula_not_the_shared_one", C, [('"recorded_usd": close_recorded_usd(meter.spent, unmetered), "checkpoints"', '"recorded_usd": meter.spent, "checkpoints"')], ""),
    ("c0_oserror_none", C, [('    except OSError:\n        return "unreadable", None\n    ids = _LOG_MODEL', '    except OSError:\n        return "none", None\n    ids = _LOG_MODEL')], ""),
    ("w_skip_any_depth", C, [("                if d.name == skip and top and _fresh_own(d):", "                if d.name == skip and _fresh_own(d):")], ""),
    ("ign_symlink_ok", C, [("    if os.path.islink(d) or not d.is_file():\n        return False\n    n = d.name", "    if not d.is_file():\n        return False\n    n = d.name")], ""),
    ("ign_logs_not_ignored", C, [('or n.startswith("._") or n.endswith(".log")', 'or n.startswith("._")')], ""),
    ("ign_appledouble_not_ignored", C, [('or n.startswith("._") or n.endswith(".log")', 'or n.endswith(".log")')], ""),
    ("known_names_follow_symlinks", C, [("(top and d.name in KNOWN_RUNS_FILES and d.is_file() and not os.path.islink(d))", "(top and d.name in KNOWN_RUNS_FILES and d.is_file())")], ""),
    ("known_names_ok_below_the_top", C, [("(top and d.name in KNOWN_RUNS_FILES and d.is_file() and not os.path.islink(d))", "(d.name in KNOWN_RUNS_FILES and d.is_file() and not os.path.islink(d))")], ""),
    ('remedy_unreadable_names_adopt_only', C, [('    if kind == "unreadable" or _unreadable_files(d) or close_evidence(d, kind) is None:\n        return (f"repair it first', '    if False:\n        return (f"repair it first')], ''),
    ("remedy_dangling_names_nothing_useful", C, [("    if link == \"gone\":\n        return \"restore its target", "    if False:\n        return \"restore its target")], ""),
    ("free_ledger_inside_runs_allowed", C, [("            in_runs = _sits_inside(args.spend_ledger, root) or same_path(args.spend_ledger, root)", "            in_runs = same_path(args.spend_ledger, root)")], ""),
    ("sits_inside_text_compare", C, [("        if _anchor(cur) == root:", "        if str(cur) == str(folder):")], ""),
    ("sits_inside_inode_only", C, [("            return (st.st_dev, st.st_ino), tuple(tail)", "            return (st.st_ino,), tuple(tail)")], ""),
    # ---- repair 13: archive magic, dot prefix, message cures
    ("ign_dot_prefix", C, [('or n.startswith("._") or n.endswith(".log")', 'or n.startswith(".") or n.endswith(".log")')], ""),
    ("ign_log_substring", C, [('n.startswith("._") or n.endswith(".log")', 'n.startswith("._") or ".log" in n')], ""),
    ("ign_magic_off", C, [("    return not _is_archive_bytes(head)", "    return True")], ""),
    ("ign_unreadable_ok", C, [("    except OSError:\n        return False\n    return not _is_archive_bytes(head)", "    except OSError:\n        return True\n    return not _is_archive_bytes(head)")], ""),
    ("ign_head_short", C, [("            head = fh.read(512)", "            head = fh.read(256)")], ""),
    ("magic_zip_local_dropped", C, [('b"PK\\x03\\x04", ', "")], ""),
    ("magic_zip_empty_dropped", C, [('b"PK\\x05\\x06", ', "")], ""),
    ("magic_zip_spanned_dropped", C, [('b"PK\\x07\\x08", ', "")], ""),
    ("magic_gzip_dropped", C, [('b"\\x1f\\x8b", ', "")], ""),
    ("magic_bz2_dropped", C, [('b"BZh", ', "")], ""),
    ("magic_xz_dropped", C, [('b"\\xfd7zXZ\\x00", ', "")], ""),
    ("magic_zstd_dropped", C, [('b"\\x28\\xb5\\x2f\\xfd",', "")], ""),
    ("magic_7z_dropped", C, [('b"7z\\xbc\\xaf\\x27\\x1c", ', "")], ""),
    ("magic_rar_dropped", C, [(', b"Rar!\\x1a\\x07")', ")")], ""),
    ("magic_tar_dropped", C, [(' or head[257:262] == b"ustar"', "")], ""),
    ("magic_tar_offset_wrong", C, [("head[257:262] == b\"ustar\"", "head[256:261] == b\"ustar\"")], ""),
    ("known_ds_store_back", C, [("KNOWN_RUNS_FILES = (LEDGER_NAME, LEDGER_NAME + \".bak\", LEDGER_NAME + \".bak.tmp\", LOCK_NAME)", "KNOWN_RUNS_FILES = (LEDGER_NAME, LEDGER_NAME + \".bak\", LEDGER_NAME + \".bak.tmp\", LOCK_NAME, \".DS_Store\")")], ""),
    # ---- repair 14 (re-expressed after the scan became a generator and adopt was split)
    ("pin_recursion_uncaught", C, [("    except (OSError, ValueError, KeyError, TypeError, RecursionError):\n        return f\"{_n(pin.name)} cannot be read: {_OWNER_CURE}\"\n    if not same_path",
                                    "    except (OSError, ValueError, KeyError, TypeError):\n        return f\"{_n(pin.name)} cannot be read: {_OWNER_CURE}\"\n    if not same_path")], ""),
    ('folders_not_in_ids_ignored', C, [('        if not covered:\n            if c0_paid:', '        if False:\n            if c0_paid:')], ''),
    ('folders_unreadable_ignored', C, [('        if kind == "unreadable" and _prereg_or_folder_unreadable(d):', '        if False:')], ''),
    ("folders_dangling_ignored", C, [("            if link == \"gone\":\n                yield (False, rel, d, f\"run folder {_n(rel)} is a symbolic link whose", "            if False:\n                yield (False, rel, d, f\"run folder {_n(rel)} is a symbolic link whose")], ""),
    ("folders_not_recursive", C, [("                    yield from walk(d, rel + \"/\", depth + 1)        # a container", "                    pass        # a container")], ""),
    ("adopt_no_backup", C, [("    try:\n        backup_ledger(ledger)\n        if move_pin and", "    try:\n        if move_pin and")], ""),
    ("adopt_pin_not_updated", C, [("        if move_pin and _exists_strict(pin_path(ledger)):\n            update_pin(ledger)\n    except (OSError, ValueError) as exc:", "        pass\n    except (OSError, ValueError) as exc:")], ""),
    ("adopt_not_under_lock", C, _ad("    with ledger_lock(ledger):", "    if True:"), ""),
    ("ad_no_pin_check", C, _ad("problem = pin_problem(ledger)", "problem = None"), ""),
    ("co_not_under_lock", C, [("    with ledger_lock(ledger):\n        _same_folder(runs_root, run_id, ident)\n        model = _clear_checks(", "    if True:\n        _same_folder(runs_root, run_id, ident)\n        model = _clear_checks(")], ""),
    ("co_pin_check_removed", C, _co("problem = pin_problem(ledger)", "problem = None"), "equiv: the later `_pinned_and_healthy` check holds the same pin test (pin_problem is None): the same refusal, only its text differs"),
    ("co_blank_with_bak_ok", C, _co("if _blank(ledger) and not _blank(bak):", "if False:"), "equiv: the later `_pinned_and_healthy` check requires ledger_healthy (non-blank, holds all of .bak): the same refusal, only its text differs"),
    ("co_superset_check_removed", C, _co("if not _blank(ledger) and _lines_missing(bak, ledger):", "if False:"), "equiv: the later `_pinned_and_healthy` check requires ledger_healthy (holds all of .bak): the same refusal, only its text differs"),
    ("co_pinned_healthy_check_removed", C, _co("    if not _pinned_and_healthy(ledger):\n", "    if False:\n"), ""),
    ("pinned_healthy_no_pin_needed", C, [("        return _exists_strict(pin_path(ledger)) and ledger_healthy(ledger) and pin_problem(ledger) is None", "        return ledger_healthy(ledger) and pin_problem(ledger) is None")], ""),
    ("pinned_healthy_no_health_needed", C, [("        return _exists_strict(pin_path(ledger)) and ledger_healthy(ledger) and pin_problem(ledger) is None", "        return _exists_strict(pin_path(ledger)) and pin_problem(ledger) is None")], ""),
    ("pinned_healthy_no_pin_match_needed", C, [("        return _exists_strict(pin_path(ledger)) and ledger_healthy(ledger) and pin_problem(ledger) is None", "        return _exists_strict(pin_path(ledger)) and ledger_healthy(ledger)")], ""),
    ('remedy_names_clear_orphan_on_a_damaged_ledger', C, [('        if _pinned_and_healthy(ledger):', '        if True:')], ''),
    ('remedy_unpinned_text_without_the_cap', C, [('which books what its own files show, or its run cap when they are incomplete (it can only add)")\n    return f"record it with', 'which adds (it can only add)")\n    return f"record it with')], ''),
    # ---- F1: restore-from-pin
    ("rf_no_topup", C, [("            if total < pinned_usd:\n                topped", "            if False:\n                topped")], ""),
    ("rf_topup_the_whole_pin", C, [("            topped = pinned_usd - total\n", "            topped = pinned_usd\n")], ""),
    ('rf_adoptions_skipped', C, [('    todo = [rel for adoptable, rel, _d, _m in _scan_folders(runs_root, ledger) if adoptable]', '    todo = []')], ''),
    ("rf_pin_not_moved", C, [("            write_pin(ledger, update=True)\n        except (OSError, ValueError) as exc:\n            if not written:", "            pass\n        except (OSError, ValueError) as exc:\n            if not written:")], ""),
    ("rf_pin_moved_early", C, [("                written.append(rel)\n                backup_ledger(ledger)", "                written.append(rel)\n                backup_ledger(ledger)\n                write_pin(ledger, update=True)")], ""),
    ("rf_no_backup_refresh", C, [("                written.append(\"top-up\")\n                backup_ledger(ledger)", "                written.append(\"top-up\")")], ""),
    ('rf_bak_check_removed', C, [('    if (_blank(ledger) and not _blank(bak)) or (not _blank(ledger) and _lines_missing(bak, ledger)):', '    if False:')], ''),
    ('rf_matching_pin_allowed', C, [('    if pin_problem(ledger) is None:\n        raise LedgerRefused("the ledger matches its pin', '    if False:\n        raise LedgerRefused("the ledger matches its pin')], ''),
    ('rf_no_pin_allowed', C, [('    if not has_pin:\n        raise LedgerRefused("there is no pin to restore from', '    if False:\n        raise LedgerRefused("there is no pin to restore from')], ''),
    ("rf_pin_nan_ok", C, [("or not isinstance(pinned_usd, (int, float)) or not math.isfinite(pinned_usd) or pinned_usd < 0):", "or not isinstance(pinned_usd, (int, float)) or pinned_usd < 0):")], ""),
    ("rf_pin_negative_ok", C, [("or not math.isfinite(pinned_usd) or pinned_usd < 0):", "or not math.isfinite(pinned_usd)):")], ""),
    ('rf_pin_bool_ok', C, [('or isinstance(pinned_usd, bool)\n                or not isinstance', 'or not isinstance')], ''),
    ('rf_other_ledger_pin_ok', C, [('    if not same_path(rec["ledger"], ledger, unsure=False):\n        raise LedgerRefused(f"the spend ledger is pinned to', '    if False:\n        raise LedgerRefused(f"the spend ledger is pinned to')], ''),
    ("rf_not_under_lock", C, [("    with ledger_lock(ledger):\n        pinned_usd, before, plans = _restore_checks(", "    if True:\n        pinned_usd, before, plans = _restore_checks(")], ""),
    ("rf_mode_unwired", C, [('choices=("dry", "bench", "train", "clear-orphan", "adopt-folder", "restore-from-pin")', 'choices=("dry", "bench", "train", "clear-orphan", "adopt-folder")')], ""),
    ("rf_left_not_reported", C, [("        if out[\"left\"]:\n            what = (", "        if False:\n            what = (")], ""),
    ("cure_pinned_no_restore_command", C, [("or run --mode restore-from-pin, \"\n                \"which only adds", "or run --mode restore-from-pin-not, \"\n                \"which only adds")], ""),
    ("cure_pinned_no_owner", C, [("If neither fits, ask the owner.\")", "If neither fits, try again.\")")], ""),
    ("pin_oldformat_no_owner", C, [("against it: {_OWNER_CURE}\")", "against it\")")], ""),
    ("pin_fewer_lines_old_cure", C, [("it was truncated, emptied or replaced. \"\n                + _CURE_PINNED)", "it was truncated, emptied or replaced. delete spend_ledger.pin\")")], ""),
    ("pin_hash_old_cure", C, [("no longer match the pin: it was edited or replaced. \"\n                + _CURE_PINNED)", "no longer match the pin: it was edited or replaced. remove the pin\")")], ""),
    # ---- F2: archives are never advised to be removed
    ("stray_message_says_move_out", C, [("this gate never \"\n                                      f\"advises moving it out or removing it", "move it out when \"\n                                      f\"you like")], ""),
    ("stray_message_no_owner", C, [("until the owner has checked it and decided", "until you have checked it")], ""),
    ("stray_message_no_extract", C, [("restore it: extract an \"\n                                      f\"archive back into runs/ as its run folder if that folder is not there.", "restore it: \"\n                                      f\"leave it.")], ""),
    # ---- F4: nested run folders
    ("nested_runs_not_walked", C, [("                    yield from nested_runs(d, rel)", "                    pass")], ""),
    ('nested_depth_cap_removed', C, [('    if _has_run_marker(names) or depth >= 6:', '    if _has_run_marker(names):')], ''),
    ("nested_notes_count", C, [("    return any(_holds_run(x / n, depth + 1, seen) for n in names if _isdir_or_unknown(x / n))", "    return bool(names)")], ""),
    ('nested_not_adoptable_flag', C, [('                yield (False, rel + "/" + x.name, x,\n                       f"run folder {_n(rel)} holds a nested folder', '                yield (True, rel + "/" + x.name, x,\n                       f"run folder {_n(rel)} holds a nested folder')], ''),
    # ---- F5: identity through symlinks
    ("sits_inside_no_realpath", C, [("    for fix in (os.path.abspath, os.path.realpath):", "    for fix in (os.path.abspath,):")], ""),
    ("sits_inside_no_walk", C, [("            parent = os.path.dirname(cur)\n            if parent == cur:\n                break\n            cur = parent\n", "            break\n")], ""),
    ('sits_inside_root_missing_ok', C, [('    root = _anchor(real_root)\n', '    root = _anchor(real_root)\n    if root[1]:\n        return True\n')], ''),
    # ---- F6/F7
    ("ce_counted_free_flag", C, [('(kind in ("none", "free") and _shows_money(f, free=kind == "free"))', '(kind in ("none", "free") and _shows_money(f))')], ""),
    ("owner_decides_not_in_main_message", C, [("is over the owner's \"\n                                    f\"${OWNER_C1_CAP_USD:g} for C1 and C2 together. \" + _OWNER_DECIDES)", "is over the owner's \"\n                                    f\"${OWNER_C1_CAP_USD:g} for C1 and C2 together.\")")], ""),
    ('owner_decides_not_in_reserve_message', C, [('for C1 and C2 together. "\n                            + _OWNER_DECIDES)', 'for C1 and C2 together.")')], ''),
    # ---- repair 15
    ("nest_skip_hidden", C, [("            subs = sorted(x for x in d.iterdir() if _isdir_or_unknown(x))", "            subs = sorted(x for x in d.iterdir() if _isdir_or_unknown(x) and not x.name.startswith('.'))")], ""),
    ("nest_holds_run_skips_hidden", C, [("    return any(_holds_run(x / n, depth + 1, seen) for n in names if _isdir_or_unknown(x / n))", "    return any(_holds_run(x / n, depth + 1, seen) for n in names if _isdir_or_unknown(x / n) and not n.startswith('.'))")], ""),
    ("nest_unreadable_ok", C, [("        names = os.listdir(x)\n    except OSError:\n        return True", "        names = os.listdir(x)\n    except OSError:\n        return False")], ""),
    ("dot_name_remedy_names_a_command", C, [("    if not _command_name(d.name):\n        return _OWNER_FOLDER", "    if False:\n        return _OWNER_FOLDER")], ""),
    ('dot_name_marked_adoptable', C, [('named = _command_name(d.name) and not os.path.islink(d)\n        eligible = not nested and named', 'named = _command_name(d.name) and not os.path.islink(d)\n        eligible = not nested and not os.path.islink(d)')], ''),
    ('dot_name_finished_message_names_a_command', C, [('if (os.path.islink(d) or not _command_name(d.name))', 'if (os.path.islink(d) or False)')], ''),
    ('dot_name_nested_message_names_a_command', C, [('                named = _command_name(x.name)\n                if named:  ', '                named = True\n                if named:  ')], ''),
    ("command_name_accepts_dots", C, [("    return bool(c0()._RUN_ID.fullmatch(name))", "    return bool(name)")], ""),
    ("walk_depth_unbounded", C, [("                elif depth >= MAX_WALK_DEPTH:", "                elif False:")], ""),
    ("walk_depth_off_by_one", C, [("                elif depth >= MAX_WALK_DEPTH:", "                elif depth > MAX_WALK_DEPTH:")], ""),
    ("walk_depth_message_names_a_move", C, [("(this gate never \"\n                                          f\"advises moving it out or removing it)\")", "(move it out)\")")], ""),
    ("gate_recursion_uncaught", C, [("            except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:\n                problems.append(f\"the spend ledger cannot be used", "            except (OSError, ValueError, TypeError, OverflowError) as exc:\n                problems.append(f\"the spend ledger cannot be used")], ""),
    ("reservation_recursion_uncaught", C, [("            except (LedgerRefused, OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:\n                state[\"status\"] = (f\"partly done", "            except (LedgerRefused, OSError, ValueError, TypeError, OverflowError) as exc:\n                state[\"status\"] = (f\"partly done")], ""),
    # ---- repair 16
    ("command_name_accepts_dash", C, [('    return bool(c0()._RUN_ID.fullmatch(name)) and not name.startswith("-")', "    return bool(c0()._RUN_ID.fullmatch(name))")], ""),
    ('nested_move_advice_for_non_command_names', C, [('(f"Move it back into runs/ first, then " if nested and _command_name(d.name) and not os.path.islink(d) else "")', '(f"Move it back into runs/ first, then " if nested and not os.path.islink(d) else "")')], ''),
    ("link_state_loop_called_gone", C, [('        return "loop" if exc.errno == errno.ELOOP else "gone"', '        return "gone"')], ""),
    ("link_state_not_a_link_is_gone", C, [("    if not os.path.islink(d):\n        return None\n    try:\n        os.stat(d)", "    if False:\n        return None\n    try:\n        os.stat(d)")], ""),
    ("walk_loop_message_removed", C, [('            if link == "loop":\n                yield (False, rel, d, f"run folder {_n(rel)} is a symbolic link loop', '            if False:\n                yield (False, rel, d, f"run folder {_n(rel)} is a symbolic link loop')], ""),
    ("remedy_loop_message_removed", C, [('    if link == "loop":\n        return ("it is a symbolic link loop', '    if False:\n        return ("it is a symbolic link loop')], ""),
    ("walk_visited_not_checked", C, [("                    if key in seen:\n                        yield (False, rel, d, f\"{_n(rel)} in runs/ is a folder already reached", "                    if False:\n                        yield (False, rel, d, f\"{_n(rel)} in runs/ is a folder already reached")], ""),
    ("walk_visited_not_recorded", C, [("                        continue\n                    seen.add(key)", "                        continue\n                    pass")], ""),
    ("walk_root_not_seen", C, [("    seen = {k for k in (_dir_key(root),) if k is not None}", "    seen = set()")], ""),
    ("holds_run_revisit_is_harmless", C, [("        if key in seen:\n            return True\n        seen.add(key)", "        if key in seen:\n            return False\n        seen.add(key)")], ""),
    ("holds_run_seen_not_recorded", C, [("        seen.add(key)\n    try:\n        names = os.listdir(x)", "        pass\n    try:\n        names = os.listdir(x)")], ""),
    ("holds_run_seen_not_shared", C, [("    return any(_holds_run(x / n, depth + 1, seen) for n in names if _isdir_or_unknown(x / n))", "    return any(_holds_run(x / n, depth + 1) for n in names if _isdir_or_unknown(x / n))")], ""),
    # ---- repair 17: a folder that cannot be listed, escaped names
    ("walk_listing_error_is_empty", C, [("                    yield (False, rel, d, f\"folder {_n(rel)} \" + _UNLISTABLE)      # never an empty listing: refused, at any depth\n                    continue", "                    names = []")], ""),
    ("walk_base_listing_error_is_empty", C, [("        except OSError:\n            yield (False, rel_base.rstrip(\"/\") or \"runs\", base, f\"folder {_n(rel_base) or 'runs/'} \" + _UNLISTABLE)\n            return", "        except OSError:\n            entries = []")], ""),
    ("nested_runs_listing_error_is_empty", C, [("            yield (False, rel, d, f\"folder {_n(rel)} \" + _UNLISTABLE)\n            return\n        for x in subs:", "            subs = []\n        for x in subs:")], ""),
    ("folder_status_missing_folder_is_unreadable", C, [("    except FileNotFoundError:\n        return True\n    except OSError:\n        return False\n    try:\n        os.lstat(", "    except FileNotFoundError:\n        return False\n    except OSError:\n        return False\n    try:\n        os.lstat(")], ""),
    ("name_escape_off", C, [("        if c.isascii() and (c.isalnum() or c in \"._-/\"):", "        if True:")], ""),
    ("name_escape_keeps_spaces", C, [("        if c.isascii() and (c.isalnum() or c in \"._-/\"):", "        if c.isascii() and (c.isalnum() or c in \"._-/ \"):")], ""),
    ("name_escape_keeps_newlines", C, [("        if c.isascii() and (c.isalnum() or c in \"._-/\"):", "        if c.isascii() and (c.isalnum() or c in \"._-/\\n\"):")], ""),
    ("name_escape_keeps_non_ascii", C, [("        if c.isascii() and (c.isalnum() or c in \"._-/\"):", "        if c.isalnum() or c in \"._-/\":")], ""),
    ("name_escape_unicode_dropped", C, [("        elif ord(c) < 0x10000:\n            out.append(f\"\\\\u{ord(c):04x}\")\n        else:\n            out.append(f\"\\\\U{ord(c):08x}\")", "        else:\n            out.append(\"?\")")], ""),
    ("message_name_not_escaped_in_scan", C, [("f\"run folder {_n(rel)} {what} but {has}", "f\"run folder {rel} {what} but {has}")], ""),
    ("message_name_not_escaped_in_stray", C, [("f\"{_n(rel)} in runs/ is not a run folder or a known ledger file", "f\"{rel} in runs/ is not a run folder or a known ledger file")], ""),
    ("message_name_not_escaped_for_dangling", C, [("f\"run folder {_n(rel)} is a symbolic link whose target is gone", "f\"run folder {rel} is a symbolic link whose target is gone")], ""),
    ("message_name_not_escaped_for_nested", C, [("f\"run folder {_n(rel)} holds a nested folder {_n(x.name)}/", "f\"run folder {rel} holds a nested folder {x.name}/")], ""),
    ("owner_folder_text_without_the_dash", C, [("no leading dot and no leading dash, ", "no leading dot, ")], ""),
    # ---- repair 18: every name that reaches a message is escaped
    ("co_other_unreadable_name_raw", C, [('run folder {_n(other.name)} cannot be read or listed', 'run folder {other.name} cannot be read or listed')], ""),
    ('co_other_spend_name_raw', C, [('run folder {_n(other.name)} " + (f"holds {bad_words}" if bad_words\n                                else "shows real spend")', 'run folder {other.name} " + (f"holds {bad_words}" if bad_words\n                                else "shows real spend")')], ''),
    ("co_other_paid_name_raw", C, [("run {_n(other.name)} used a paid model, shows spend", "run {other.name} used a paid model, shows spend")], ""),
    ('co_other_names_all_raw', C, [('run folder {_n(other.name)} cannot be read or listed', 'run folder {other.name} cannot be read or listed'), ('run folder {_n(other.name)} " + (f"holds {bad_words}" if bad_words\n                                else "shows real spend")', 'run folder {other.name} " + (f"holds {bad_words}" if bad_words\n                                else "shows real spend")'), ('run {_n(other.name)} used a paid model, shows spend', 'run {other.name} used a paid model, shows spend')], ''),
    ("safe_line_keeps_control_characters", C, [('    return "".join(c if c.isprintable() else (f"\\\\x{ord(c):02x}" if ord(c) < 0x100 else f"\\\\u{ord(c):04x}") for c in str(text))', '    return str(text)')], ""),
    ("safe_line_not_used_for_problems", C, [('print(f"refused: {_safe_line(p)}", file=sys.stderr)', 'print(f"refused: {p}", file=sys.stderr)')], ""),
    ("safe_line_not_used_for_left", C, [("{_safe_line(scrub(out['left']))}", "{scrub(out['left'])}")], ""),
    ("pin_path_text_raw", C, [("the spend ledger is pinned to {_n(pinned)}, not {_n(ledger)}:", "the spend ledger is pinned to {pinned}, not {ledger}:")], ""),
    ("restore_pin_path_text_raw", C, [("the spend ledger is pinned to {_n(rec['ledger'])}, not {_n(ledger)}: put it back", "the spend ledger is pinned to {rec['ledger']}, not {ledger}: put it back")], ""),
    ("why_counted_unlistable_says_paid", C, [("    except OSError:\n        return f\"run folder {name} cannot be listed, so it is treated as spend\"", "    except OSError:\n        pass")], ""),
    ("why_counted_dangling_says_paid", C, [("    if _link_state(Path(folder)) is not None:\n        return f\"run folder {name} is a symbolic link that cannot be followed, so it is treated as spend\"", "    if False:\n        return f\"run folder {name} is a symbolic link that cannot be followed, so it is treated as spend\"")], ""),
    ("why_counted_unreadable_says_paid", C, [('    if kind == "unreadable" and _prereg_or_folder_unreadable(folder):', '    if False:')], ""),
    ("why_counted_name_raw", C, [("    name = _n(Path(folder).name)\n    if _link_state", "    name = Path(folder).name\n    if _link_state")], ""),
    ("preflight_oserror_uncaught", C, [("    except OSError as exc:                 # e.g. a parent folder of the working folder cannot be searched", "    except ZeroDivisionError as exc:                 # e.g. a parent folder of the working folder cannot be searched")], ""),
    ("ledger_missing_reason_gone_name_raw", C, [("        what = _why_counted(Path(runs_root) / gone)", "        what = f\"run {gone} used a paid model\"")], ""),
    # ---- repair 19
    ("exact_folder_alias_target_repr", C, [("or an alias of {_n(folder.name)}", "or an alias of {folder.name!r}")], ""),
    ("exact_folder_alias_id_repr", C, [("run folder {_n(run_id)} is a symbolic link or an alias", "run folder {run_id!r} is a symbolic link or an alias")], ""),
    ("exact_folder_case_alias_repr", C, [("run folder {_n(run_id)} is not listed under exactly that name", "run folder {run_id!r} is not listed under exactly that name")], ""),
    ("exact_folder_unresolved_repr", C, [("run id {_n(run_id)} cannot be resolved", "run id {run_id!r} cannot be resolved")], ""),
    ('ledger_folder_called_hard_link', C, [('    if st is not None and not stat.S_ISREG(st.st_mode):\n        raise LedgerRefused(', '    if False:\n        raise LedgerRefused(')], ''),
    ("c0_model_id_unchecked", C, [("    paid = next((m for m in ids if _MODEL_ID.fullmatch(m) and m not in free), None)", "    paid = next((m for m in ids if m not in free), None)")], ""),
    ("c0_model_id_pattern_any", C, [('_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,127}")', '_MODEL_ID = re.compile(r".+")')], ""),
    ("c0_model_id_unbounded", C, [("[A-Za-z0-9._/:@+-]{0,127}", "[A-Za-z0-9._/:@+-]*")], ""),
    ("log_run_failed_file_not_escaped", C, [('_safe_line(f"{Path(last.filename).name}:{last.lineno}") if last else "?")', 'f"{Path(last.filename).name}:{last.lineno}" if last else "?")')], ""),
    ('clear_orphan_no_prereg_check', C, [('    if not prereg.is_file():\n        raise LedgerRefused(f"run {run_id} has no prereg.json to clear', '    if False:\n        raise LedgerRefused(f"run {run_id} has no prereg.json to clear')], ''),
    ('clear_orphan_cleared_exists_ok', C, [('    if os.path.lexists(cleared):', '    if False:')], ''),
    ('clear_orphan_unwritable_ok', C, [('    if not os.access(folder, os.W_OK | os.X_OK):', '    if False:')], ''),
    ("clear_orphan_rename_failure_swallowed", C, [("        if err is not None:\n            seen_now", "        if False:\n            seen_now")], ""),
    ("clear_orphan_no_backup_refresh", C, [("            backup_ledger(ledger)                                # the backup and the pin follow every append, like every writer\n", "            pass\n")], ""),
    ("clear_orphan_no_pin_refresh", C, [("            if _exists_strict(pin_path(ledger)):\n                update_pin(ledger)\n        except (OSError, ValueError) as exc2:", "            pass\n        except (OSError, ValueError) as exc2:")], ""),
    ("clear_orphan_partial_called_refused", C, [("            model = clear_orphan_prereg(root, args.ledger_path, args.run_id)\n        except LedgerPartial as exc:\n            print(f\"{_exc_text(exc)}\"", "            model = clear_orphan_prereg(root, args.ledger_path, args.run_id)\n        except LedgerPartial as exc:\n            print(f\"refused: {_exc_text(exc)}\"")], ""),
    ("remedy_advises_clear_for_c0_style", C, [('    if kind == "paid" and not _is_file_strict(d / "prereg.json"):\n        return (f"it is a C0-style folder', '    if False:\n        return (f"it is a C0-style folder')], ""),
    # ---- repair 20
    ("exc_text_oserror_filename_raw", C, [("            parts.append(_n(scrub(exc.filename)))", "            parts.append(str(exc.filename))")], ""),
    ("exc_text_oserror_filename2_raw", C, [('            parts.append("-> " + _n(scrub(exc.filename2)))', '            parts.append("-> " + str(exc.filename2))')], ""),
    ("exc_text_generic_raw", C, [('    return f"{name}: {_n(text[:limit] if limit else text)}"', '    return f"{name}: {text[:limit] if limit else text}"')], ""),
    ("exc_text_scrub_after_escape", C, [("    text = scrub(str(exc))\n    return", "    text = str(exc)\n    return")], ""),
    ("exc_text_ledger_text_unguarded", C, [("        return _safe_line(scrub(str(exc)))               # built from escaped parts", "        return str(exc)               # built from escaped parts")], ""),
    ("exc_text_oserror_branch_removed", C, [("    if isinstance(exc, OSError) and (exc.strerror or exc.filename is not None):", "    if False:")], ""),
    ("main_gate_exception_raw", C, [('problems.append(f"the spend ledger cannot be used: {_exc_text(exc)}")', 'problems.append(f"the spend ledger cannot be used: {exc}")')], ""),
    ("main_adapter_exception_raw", C, [("        problems.append(_exc_text(exc))", "        problems.append(str(exc))")], ""),
    ("walk_isdir_error_means_not_a_folder", C, [("        return True                                     # any other error means \"cannot tell\": treated as a folder", "        return False")], ""),
    ("holds_run_uses_plain_is_dir", C, [("for n in names if _isdir_or_unknown(x / n))", "for n in names if (x / n).is_dir())")], ""),
    ("walk_isdir_error_uncaught", C, [("            try:\n                is_folder = d.is_dir()\n            except OSError:", "            try:\n                is_folder = d.is_dir()\n            except ZeroDivisionError:")], "equiv: a folder that cannot be searched is reported by the `_examinable(base)` test at c1_train.py:2447 before any of its entries is looked at, so `d.is_dir()` at c1_train.py:2467 can only raise OSError when the folder changes between that test and the call (a race): the except is the fail-closed answer for a race, not for a mode"),
    ("nested_runs_uses_plain_is_dir", C, [("            subs = sorted(x for x in d.iterdir() if _isdir_or_unknown(x))", "            subs = sorted(x for x in d.iterdir() if x.is_dir())")], ""),
    ('clear_c0_paid_evidence_allowed', C, [('    if _c0_evidence(folder) is not None and not _only_a_never_spent_run(folder, model):   # evidence a clearing would hide', '    if False:   # evidence a clearing would hide')], ''),
    ('remedy_hybrid_advises_clear', C, [('    if kind in ("paid", "free", "none") and _c0_evidence(d) is not None and _is_file_strict(d / "prereg.json") \\\n            and not (kind == "paid" and _only_a_never_spent_run(d, _m)):', '    if False:')], ''),
    ("booked_counts_clearings", C, [('r["event"] != "orphan_cleared" and paid_line(r)}   #', 'paid_line(r)}   #')], ""),
    ("adopt_refuses_after_a_clearing", C, [('r["run_id"] and r["event"] != "orphan_cleared" and same_run(runs_root, r["run_id"], run_id)', 'r["run_id"] and same_run(runs_root, r["run_id"], run_id)')], ""),
    ("remedy_symlink_prereg_advises_clear", C, [('    if kind == "paid" and os.path.islink(d / "prereg.json"):', "    if False:")], ""),
    ('clear_symlink_prereg_allowed', C, [('    if os.path.islink(prereg):                                # every step that can fail', '    if False:                                # every step that can fail')], ''),
    ("clear_symlink_message_says_missing", C, [("has a prereg.json that is a symbolic link, so it cannot be renamed", "has no prereg.json to clear, so it cannot be renamed")], ""),
    ("dry_run_codec_exception_raw", C, [("            why = _exc_text(exc, 120)", 'why = f"{type(exc).__name__}: {str(exc)[:120]}"'.join(["            ", ""]))], ""),
    ("partial_state_prereg_not_observed", C, [("observed now: prereg.json {'present' if os.path.lexists(prereg) else 'absent'}", "observed now: prereg.json {'absent'}")], ""),
    ("partial_state_cleared_not_observed", C, [("f\"prereg.json.cleared {'present' if os.path.lexists(cleared) else 'absent'}\")\n            raise LedgerPartial(", "f\"prereg.json.cleared {'absent'}\")\n            raise LedgerPartial(")], ""),
    ("partial_rename_failure_says_still_holds", C, [("could not be done ({_exc_text(err)}); {seen_now}", "failed: the folder still holds prereg.json")], ""),
    ("partial_exit_is_refused", C, [("            model = clear_orphan_prereg(root, args.ledger_path, args.run_id)\n        except LedgerPartial as exc:\n            print(f\"{_exc_text(exc)}\", file=sys.stderr)\n            return EXIT_PARTIAL", "            model = clear_orphan_prereg(root, args.ledger_path, args.run_id)\n        except LedgerPartial as exc:\n            print(f\"{_exc_text(exc)}\", file=sys.stderr)\n            return EXIT_REFUSED")], ""),
    ("partial_exit_value", C, [("EXIT_OK, EXIT_ERROR, EXIT_REFUSED, EXIT_COST_CAP, EXIT_PARTIAL = 0, 1, 2, 3, 4", "EXIT_OK, EXIT_ERROR, EXIT_REFUSED, EXIT_COST_CAP, EXIT_PARTIAL = 0, 1, 2, 3, 2")], ""),
    ('partial_exit_not_in_help', C, [('"4 partly done (something was written but not everything: read the message)")', '"")')], ''),
    ('partial_exit_not_in_docstring', C, [('3 cost cap reached (final state written); 4 partly done (something', '3 cost cap reached (final state written); 4 xx (something')], ''),
    ("backup_failure_advises_restore", C, [("Nothing needs restoring (the ledger holds every line)", "Run --mode restore-from-pin (the ledger holds every line)")], ""),
    ("no_prereg_note_scrubbed", C, [("has no prereg.json to clear (perhaps a C0-style folder)", "has no prereg.json to clear (a C0-style folder?)")], ""),
    ("log_run_failed_exception_raw", C, [('log.error("run failed: %s at %s", _exc_text(exc, 300),', 'log.error("run failed: %s at %s", f"{type(exc).__name__}: {str(exc)[:300]}",')], ""),
    ("log_close_failure_exception_raw", C, [("                              _exc_text(exc, 120))", '                              f"{type(exc).__name__}: {str(exc)[:120]}")')], ""),
    ("log_cost_cap_exception_raw", C, [('\n        log.warning("cost cap reached: %s", _exc_text(exc))', '\n        log.warning("cost cap reached: %s", exc)')], ""),
    ("log_report_failure_exception_raw", C, [("            err = _exc_text(exc, 200)", '            err = f"{type(exc).__name__}: {str(exc)[:200]}"')], ""),
    # ---- repair 22
    ("judge_c0_evidence_ignored_when_prereg_says_free", C, [('shows = kind == "paid" or c0_paid or (kind in ("none", "free") and', 'shows = kind == "paid" or (kind in ("none", "free") and')], ""),
    ("close_evidence_c0_not_counted", C, [('counted = kind == "paid" or _c0_evidence(f) is not None or (kind in', 'counted = kind == "paid" or (kind in')], ""),
    ("ledger_looks_deleted_c0_ignored", C, [('if kind in ("paid", "unreadable") or _c0_evidence(d) is not None or _shows_money(d, free=kind == "free"):', 'if kind in ("paid", "unreadable") or _shows_money(d, free=kind == "free"):')], ""),
    ('clear_other_folder_c0_ignored', C, [('        if _c0_evidence(other) is not None and other.name not in booked_ids and not _adoptable_orphan(other):', '        if False:')], ''),
    ('clear_other_folder_c0_cleared_counts', C, [('other.name not in booked_ids and not _adoptable_orphan(other):', 'other.name not in ids and not _adoptable_orphan(other):')], 'equiv: c1_train.py:3196 is reached only when c1_train.py:3189 did not `continue`, i.e. other.name is not in `ids` (c1_train.py:3177); `booked_ids` (c1_train.py:3178) is a subset of `ids` built from the same records, so `not in booked_ids` and `not in ids` are the same test at that point'),
    ('c0_evidence_unreadable_dropped', C, [('    if kind == "unreadable":\n        if os.path.lexists', '    if kind == "unreadable" and False:\n        if os.path.lexists')], ''),
    ("judge_c0_paid_only", C, [("c0_paid = _c0_evidence(d) is not None        #", 'c0_paid = _c0_evidence(d) == "paid"        #')], ""),
    ('clear_c0_paid_only', C, [('    if _c0_evidence(folder) is not None and not _only_a_never_spent_run(folder, model):   # evidence a clearing would hide', '    if _c0_evidence(folder) == "paid" and not _only_a_never_spent_run(folder, model):   # evidence a clearing would hide')], ''),
    ('remedy_hybrid_paid_only', C, [('    if kind in ("paid", "free", "none") and _c0_evidence(d) is not None and _is_file_strict(d / "prereg.json") \\\n            and not (kind == "paid" and _only_a_never_spent_run(d, _m)):', '    if kind in ("paid", "free", "none") and _c0_evidence(d) == "paid" and _is_file_strict(d / "prereg.json") \\\n            and not (kind == "paid" and _only_a_never_spent_run(d, _m)):')], ''),
    ("remedy_hybrid_paid_prereg_only", C, [('    if kind in ("paid", "free", "none") and _c0_evidence(d) is not None and', '    if kind == "paid" and _c0_evidence(d) is not None and')], ""),
    ('c0_words_always_paid', C, [('    why = _c0_evidence(folder)\n    if why == "paid":', '    why = _c0_evidence(folder)\n    if True:')], ''),
    ('c0_words_never_paid', C, [('    why = _c0_evidence(folder)\n    if why == "paid":', '    why = _c0_evidence(folder)\n    if False:')], ''),
    ("dangling_prereg_link_is_none", C, [("        if os.path.islink(Path(folder) / \"prereg.json\"):      # a dangling prereg.json link", "        if False:      # a dangling prereg.json link")], ""),
    ("restore_gate_left_exit_refused", C, [("                  f\"folder gate is still closed: {_safe_line(scrub(out['left']))}\", file=sys.stderr)\n            return EXIT_PARTIAL", "                  f\"folder gate is still closed: {_safe_line(scrub(out['left']))}\", file=sys.stderr)\n            return EXIT_REFUSED")], ""),
    ("restore_partial_exit_refused", C, [("            out = restore_from_pin(root, args.ledger_path)\n        except LedgerPartial as exc:\n            print(f\"{_exc_text(exc)}\", file=sys.stderr)\n            return EXIT_PARTIAL", "            out = restore_from_pin(root, args.ledger_path)\n        except LedgerPartial as exc:\n            print(f\"{_exc_text(exc)}\", file=sys.stderr)\n            return EXIT_REFUSED")], ""),
    ("adopt_partial_exit_refused", C, [("            amount = adopt_folder(root, args.ledger_path, args.run_id)\n        except LedgerPartial as exc:\n            print(f\"{_exc_text(exc)}\", file=sys.stderr)\n            return EXIT_PARTIAL", "            amount = adopt_folder(root, args.ledger_path, args.run_id)\n        except LedgerPartial as exc:\n            print(f\"{_exc_text(exc)}\", file=sys.stderr)\n            return EXIT_REFUSED")], ""),
    ("run_partial_exit_refused", C, [("code = EXIT_PARTIAL if isinstance(exc, LedgerPartial) else EXIT_REFUSED", "code = EXIT_REFUSED")], ""),
    ("adopt_partial_wrapper_removed", C, [("    except (OSError, ValueError) as exc:\n        raise LedgerPartial(f\"PARTLY DONE (not a refusal of nothing): the close line for run", "    except ZeroDivisionError as exc:\n        raise LedgerPartial(f\"PARTLY DONE (not a refusal of nothing): the close line for run")], ""),
    ("reserve_partial_wrapper_removed", C, [("        except (OSError, ValueError) as exc:\n            raise LedgerPartial(f\"PARTLY DONE (not a refusal of nothing): the reservation for run", "        except ZeroDivisionError as exc:\n            raise LedgerPartial(f\"PARTLY DONE (not a refusal of nothing): the reservation for run")], ""),
    ("restore_partial_always_raw", C, [("            if not written:\n                raise\n", "            if True:\n                raise\n")], ""),
    ('restore_partial_pin_moved_anyway', C, [('    return "the pin was NOT moved, so --mode restore-from-pin can be run again,', '    return "the pin was moved, so --mode restore-from-pin can be run again,')], ''),
    ("clear_rename_and_backup_failure_hides_rename", C, [("            if err is not None:                                      # the rename failed as well: say so", "            if False:                                      # the rename failed as well: say so")], ""),
    ("training_diverged_key_repr", C, [('raise TrainingDiverged(f"training metric {_n(k)} is {x}")', 'raise TrainingDiverged(f"training metric {k!r} is {x}")')], ""),
    # ---- repair 24: the evidence classifier
    ("c0_status_first_model_only", C, [("    ids = _LOG_MODEL.findall(text)\n    if not ids:", "    ids = _LOG_MODEL.findall(text)[:1]\n    if not ids:")], ""),
    ('c0_status_first_five_lines_only', C, [('        text = _read_run_file(f / "train.log", LOG_MAX_BYTES, "replace")', '        text = "".join(_read_run_file(f / "train.log", LOG_MAX_BYTES, "replace").splitlines(True)[:5])')], ''),
    ("c0_status_paid_model_ignored", C, [("    if paid is not None:\n        return \"paid\", paid", "    if False:\n        return \"paid\", paid")], ""),
    ("c0_status_pair_incomplete_is_none", C, [("        if not has_log:\n            return \"unreadable\", None                     # C0's pair is incomplete", "        if not has_log:\n            return \"none\", None                     # C0's pair is incomplete")], ""),
    ("c0_status_log_link_followed", C, [("        if os.path.islink(f / \"train.log\"):\n            return \"unreadable\", None\n", "")], ""),
    ('c0_status_size_unbounded', C, [('        if not stat.S_ISREG(st.st_mode) or st.st_size > LOG_MAX_BYTES:', '        if not stat.S_ISREG(st.st_mode):')], "equiv: only the size half of the condition at c1_train.py:2644 is dropped; its S_ISREG half stays, so a non-regular file is never opened (no FIFO writer is released). A regular file over LOG_MAX_BYTES is opened, and `_read_run_file` (size check at c1_train.py:1535, reached from c1_train.py:2646) raises OSError for it, answered by the same `except OSError: return 'unreadable'`"),
    ('c0_status_not_a_file_ok', C, [('        if not stat.S_ISREG(st.st_mode) or st.st_size > LOG_MAX_BYTES:', '        if st.st_size > LOG_MAX_BYTES:')], ''),
    ("c0_status_names_nothing_is_free", C, [("    if not ids:\n        return \"unreadable\", None\n    free = _free_model_ids()", "    if not ids:\n        return \"free\", None\n    free = _free_model_ids()")], ""),
    ("c0_status_odd_id_is_free", C, [("    if any(not _MODEL_ID.fullmatch(m) for m in ids):     # a model id with a control character in it is never written down\n        return \"unreadable\", None", "    if False:     # a model id with a control character in it is never written down\n        return \"unreadable\", None")], ""),
    ('c0_evidence_checkpoint_ignored', C, [('    if kind != "free" and _post_open_records(folder):', '    if False:')], ''),
    ('c0_evidence_download_record_ignored', C, [('    for n in ("download.json", "samples.jsonl", "metrics.json"):', '    for n in ("samples.jsonl", "metrics.json"):')], ''),
    ('c0_evidence_free_log_not_required_for_a_checkpoint', C, [('    if kind != "free" and _post_open_records(folder):', '    if kind == "none" and _post_open_records(folder):')], "equiv: a checkpoint beside an unreadable or paid log is already caught by the log's own verdict"),
    ("free_ids_c0_only", C, [("    return set(c0().FREE_MODEL_IDS) | {m for m in PRICES if not is_paid(m)}", "    return set(c0().FREE_MODEL_IDS)")], ""),
    # ---- the append contract
    ("append_not_cut_back", C, [("                os.truncate(path, before)                      # take the half or whole line back", "                pass")], ""),
    ("append_changed_ignored", C, [("        if after == before:\n            raise\n        try:\n            with open(path, \"rb\") as fh:", "        if True:\n            raise\n        try:\n            with open(path, \"rb\") as fh:")], ""),
    ("append_half_line_never_named", C, [('                partial = fh.read(1) != b"\\n"', "                partial = False")], ""),
    ("append_hook_stages_removed", C, [("            hook(\"flush\")\n", "")], ""),
    ("append_checked_plain_reserve", C, [("_append_checked(ledger, {\"event\": \"reserve\"", "append_ledger(ledger, {\"event\": \"reserve\"")], ""),
    ("append_checked_plain_adopt", C, [("    _append_checked(ledger, rec, f\"recording run {run_id}\")", "    append_ledger(ledger, rec)")], ""),
    ("append_checked_plain_restore", C, [("                _append_checked(ledger, rec, f\"recording run {_n(rel)}\")", "                append_ledger(ledger, rec)")], ""),
    ("append_checked_plain_topup", C, [("                _append_checked(ledger, {\"event\": \"close\", \"run_id\": f\"pin-restore-", "                append_ledger(ledger, {\"event\": \"close\", \"run_id\": f\"pin-restore-")], ""),
    ("append_checked_plain_clear", C, [("        _append_checked(ledger, {\"event\": \"orphan_cleared\"", "        append_ledger(ledger, {\"event\": \"orphan_cleared\"")], ""),
    ("append_checked_says_whole_when_half", C, [("                               if exc.partial else", "                               if False else")], ""),
    # ---- wording and the rest
    ("restore_pin_only_says_ledger_changed", C, [('            what = ("the ledger was changed (as printed above) and the pin moved" if out["adopted"] or out["topped_up"] > 0', '            what = ("the ledger was changed (booked as printed above) and the pin moved" if True')], ""),
    ('gate_c0_words_not_used', C, [('            if c0_paid:\n                what = f"holds {_c0_words(d)}"', '            if False:\n                what = f"holds {_c0_words(d)}"')], ''),
    ("why_counted_c0_words_not_used", C, [("    if _c0_evidence(folder) is not None:\n        return f\"run folder {name} holds {_c0_words(folder)}, so it is treated as spend\"", "    if False:\n        return f\"run folder {name} holds {_c0_words(folder)}, so it is treated as spend\"")], ""),
    ('legacy_clearing_says_no_line', C, [('            has = (f"the spend ledger\'s only line for it is a clearing or a free-model line, which books no paid spend"\n                   if d.name in ids else\n                   "the spend ledger has no line for it under that exact name" if by_line else "the spend ledger has no line for it")', '            has = "the spend ledger has no line for it"')], ''),
    ("free_model_line_books_paid_evidence", C, [("    def paid_line(r):                                     # a free-model line books no paid spend (it could be a forged $0 line)\n        return not (r[\"model\"] in PRICES and not is_paid(r[\"model\"]))", "    def paid_line(r):                                     # a free-model line books no paid spend (it could be a forged $0 line)\n        return True")], ""),
    ('paid_prereg_covered_by_any_line', C, [('        covered = d.name in booked or cleared_ok               # only a PAID booking', '        covered = d.name in ids or cleared_ok               # only a PAID booking')], ''),
    ('c0_judged_by_ids', C, [('        covered = d.name in booked or cleared_ok               # only a PAID booking', '        covered = d.name in ids               # only a PAID booking')], ''),
    ('clear_other_entries_not_scanned', C, [('    for _adoptable, rel, _d, why_other in _scan_folders(runs_root, ledger):', '    for _adoptable, rel, _d, why_other in []:')], ''),
    ('clear_scan_skips_nested_below_target', C, [('if rel != run_id and ("/" in rel or not _adoptable_orphan(_d)):', 'if rel != run_id and not rel.startswith(run_id + "/") and ("/" in rel or not _adoptable_orphan(_d)):')], ''),
    ("partial_reservation_status_says_refused", C, [('                state["status"] = (f"partly done: spend ledger: {_exc_text(exc, 160)}" if isinstance(exc, LedgerPartial)', '                state["status"] = (f"refused: spend ledger: {_exc_text(exc, 160)}" if isinstance(exc, LedgerPartial)')], ""),
    ('pin_created_before_the_refusals', C, [('    try:\n        run_dir.parent.mkdir(parents=True, exist_ok=True)\n    except OSError as exc:', '    if args.mode in ("bench", "train") and is_paid(args.base_model):\n        ensure_pin(args.ledger_path)\n    try:\n        run_dir.parent.mkdir(parents=True, exist_ok=True)\n    except OSError as exc:')], ''),
    ("exc_text_filename_not_scrubbed", C, [("            parts.append(_n(scrub(exc.filename)))", "            parts.append(_n(exc.filename))")], ""),
    ("exc_text_filename2_not_scrubbed", C, [('            parts.append("-> " + _n(scrub(exc.filename2)))', '            parts.append("-> " + _n(exc.filename2))')], ""),
    ("cleared_covers_any_folder_state", C, [("        cleared_ok = d.name in cleared and d.name not in booked and _only_a_never_spent_run(d, cleared[d.name])", "        cleared_ok = d.name in cleared and d.name not in booked")], ""),
    ("clear_scan_nested_orphan_skipped", C, [('if rel != run_id and ("/" in rel or not _adoptable_orphan(_d)):', 'if rel != run_id and not _adoptable_orphan(_d):')], ""),
    ("judge_unreadable_log_refused_even_when_booked", C, [('        if kind == "unreadable" and _prereg_or_folder_unreadable(d):', '        if kind == "unreadable":')], ""),
    ("clear_scan_skips_the_targets_own_insides", C, [("_scan_folders(runs_root, ledger):    # whatever would close the GATE (the target's own insides too)", "_scan_folders(runs_root, ledger, skip=run_id):    # whatever would close the GATE (the target's own insides too)")], ""),
    ("clear_scan_first_level_only", C, [('if rel != run_id and ("/" in rel or not _adoptable_orphan(_d)):', 'if rel != run_id and rel.count("/") < 2 and ("/" in rel or not _adoptable_orphan(_d)):')], ""),
    ('table_step0_record_inert', C, [('    "bench_step0.json": ("spend", True),', '    "bench_step0.json": ("inert", False),')], ''),
    ('table_checkpoint_record_inert', C, [('    "checkpoint_path.txt": ("spend", True),', '    "checkpoint_path.txt": ("inert", False),')], ''),
    ('run_markers_case_sensitive', C, [('    return any(n.casefold() in _RUN_MARKERS_CF for n in names)', '    return any(n in _RUN_MARKERS_CF for n in names)')], ''),
    ('run_file_regular_check_removed', C, [('        if not stat.S_ISREG(st.st_mode):\n            raise OSError("not a regular file")', '        if False:\n            raise OSError("not a regular file")')], ''),
    ('log_model_padding_ignored', C, [('_LOG_MODEL = re.compile(r"\\bmodel=[ \\t]*([^;\\s]*)")', '_LOG_MODEL = re.compile(r"\\bmodel=([^;\\s]+)")')], ''),
    ('clean_orphan_any_paid_id', C, [('            if ids is None or not ids <= {model}:', '            if ids is None or not (ids & {model}):')], ''),
    ('metrics_money_fields_usd_only', C, [('RUN_FOLDER_MONEY_FIELDS = {"metrics.jsonl": ("usd", "spent_usd"),', 'RUN_FOLDER_MONEY_FIELDS = {"metrics.jsonl": ("usd",),')], ''),
    ('close_partial_ignored', C, [('                    if close_landed:                                       # the ledger CHANGED', '                    if False:                                       # the ledger CHANGED')], ''),
    ('close_partial_exit_error', C, [('                        verdict_code, code = code, EXIT_PARTIAL', '                        verdict_code, code = code, EXIT_ERROR')], ''),
    ('close_partial_wording_says_not_written', C, [('"the CLOSE line WAS written to the spend ledger (this run\'s spend is booked), but the backup or the pin "', '"the CLOSE line could not be written to the spend ledger, because the backup or the pin "')], ''),
    ('close_partial_verdict_follows_the_exit_code', C, [('    vc = code if verdict_code is None else verdict_code', '    vc = code')], ''),
    ('pin_tmp_left_behind_on_failure', C, [('        with contextlib.suppress(OSError):                         # a failed pin leaves no half-made temp file behind\n            if os.path.lexists(tmp) and stat.S_ISREG(os.lstat(tmp).st_mode):\n                os.unlink(tmp)', '        with contextlib.suppress(OSError):                         # a failed pin leaves no half-made temp file behind\n            if os.path.lexists(tmp) and stat.S_ISREG(os.lstat(tmp).st_mode):\n                pass')], ''),
    ('run_folder_left_after_pin_refusal', C, [('                run_dir.rmdir()                                    # the empty folder this call just made', '                pass                                    # the empty folder this call just made')], ''),
    ('post_open_flag_dropped_bench_step0_json', C, [('    "bench_step0.json": ("spend", True),', '    "bench_step0.json": ("spend", False),')], ''),
    ('post_open_flag_dropped_checkpoint_path_txt', C, [('    "checkpoint_path.txt": ("spend", True),', '    "checkpoint_path.txt": ("spend", False),')], ''),
    ('post_open_flag_dropped_free_log_jsonl', C, [('    "free_log.jsonl": ("spend", True),', '    "free_log.jsonl": ("spend", False),')], ''),
    ('post_open_flag_dropped_metrics_jsonl', C, [('    "metrics.jsonl": ("money", True),', '    "metrics.jsonl": ("money", False),')], ''),
    ('post_open_flag_dropped_final_json', C, [('    "final.json": ("money", True),', '    "final.json": ("money", False),')], ''),
    ('post_open_flag_set_on_a_pre_open_file', C, [('    "anti_gaming.json": ("inert", False),', '    "anti_gaming.json": ("inert", True),')], ''),
    ('verc_money_string_not_money', C, [('    return isinstance(v, bool) or not isinstance(v, (int, float)) or v != 0', '    return isinstance(v, bool) or (isinstance(v, (int, float)) and v != 0)')], ''),
    ('verc_metrics_nondict_not_money', C, [('    return not isinstance(rec, dict) or _money_at_any_depth(rec, fields)', '    return isinstance(rec, dict) and _money_at_any_depth(rec, fields)')], ''),
    ('bak_tmp_left_behind_on_failure', C, [('            if os.path.lexists(tmp) and stat.S_ISREG(os.lstat(tmp).st_mode):\n                os.unlink(tmp)\n        raise\n\n\ndef ledger_run_ids', '            if os.path.lexists(tmp) and stat.S_ISREG(os.lstat(tmp).st_mode):\n                pass\n        raise\n\n\ndef ledger_run_ids')], ''),
    ('close_partial_stderr_dropped', C, [('                        print(state["ledger_partial"], file=sys.stderr)\n', '')], ''),
    ('final_before_open_ignores_eval_points', C, [('for k in ("spent_usd", "eval_points", "steps"))', 'for k in ("spent_usd", "steps"))')], ''),
    ('metrics_eval_line_counts_as_pre_open', C, [('    return isinstance(rec, dict) and rec.get("kind") == "prereg"', '    return isinstance(rec, dict) and rec.get("kind") in ("prereg", "eval")')], ''),
    ('repair28_nested_money_ignored', C, [('            if k in fields:\n                out.append(v)\n            out += _amounts_at_any_depth(v, fields)\n    elif', '            if k in fields:\n                out.append(v)\n    elif')], ''),
    ('repair28_money_in_lists_ignored', C, [('        for v in obj:\n            out += _amounts_at_any_depth(v, fields)\n    return out', '        for v in obj:\n            pass\n    return out')], ''),
    ('repair28_duplicate_keys_allowed', C, [('    return json.loads(text, object_pairs_hook=_no_duplicate_keys)', '    return json.loads(text)')], ''),
    ('repair28_final_status_not_required', C, [('            and isinstance(rec.get("status"), str) and rec["status"].startswith(PRE_OPEN_STATUSES))', ')')], ''),
    ('repair28_final_missing_counter_ok', C, [('    return (isinstance(rec, dict) and all(k in rec and not _money_field(rec[k]) for k in ("spent_usd", "eval_points", "steps"))', '    return (isinstance(rec, dict) and all(not _money_field(rec.get(k, 0)) for k in ("spent_usd", "eval_points", "steps"))')], ''),
    ('repair28_bench_model_not_checked', C, [('    return _record_shows_money(rec, fields) or (name == "bench_step0.json" and rec.get("model") not in _free_model_ids())', '    return _record_shows_money(rec, fields)')], ''),
    ('repair28_bench_money_fields_dropped', C, [(', "bench_step0.json": ("spent_usd",)}\nPRE_OPEN_STATUSES', '}\nPRE_OPEN_STATUSES')], ''),
    ('repair28_line_without_kind_is_pre_open', C, [('    return isinstance(rec, dict) and rec.get("kind") == "prereg"', '    return isinstance(rec, dict) and rec.get("kind", "prereg") == "prereg"')], ''),
    ('repair28_dangling_post_open_symlink_not_counted', C, [('        if not post_open or not os.path.lexists(f / n):', '        if not post_open or not os.path.exists(f / n):')], ''),
    ('repair28_unreadable_counts_as_pre_open', C, [('            pass                                                                  # unreadable: it cannot be shown to be pre-open\n        found.append(n)', '            continue                                                              # unreadable: it cannot be shown to be pre-open\n        found.append(n)')], ''),
    ('repair28_pair_reason_dropped', C, [('        if os.path.lexists(Path(folder) / "tasks.jsonl") and not os.path.lexists(Path(folder) / "train.log"):\n            return "pair"\n', '')], ''),
    ('repair28_post_open_reason_called_unreadable', C, [('        return "post_open"                                 # a post-open record', '        return "unreadable"                                # a post-open record')], ''),
    ('repair28_post_open_words_say_cannot_be_read', C, [('    if why == "post_open":', '    if why == "post_open" and False:')], ''),
    ('repair28_pin_refusal_unlinks_the_lock', C, [('            # (an empty spend_ledger.lock the pin step may have created is left alone: another process may hold it open)\n', '            with contextlib.suppress(OSError):\n                os.unlink(Path(args.ledger_path).parent / LOCK_NAME)\n')], ''),
    ('repair29_samples_json_not_post_open', C, [('    for n in ("download.json", "samples.jsonl", "metrics.json"):', '    for n in ("download.json", "metrics.json"):')], ''),
    ('repair29_metrics_json_not_post_open', C, [('    for n in ("download.json", "samples.jsonl", "metrics.json"):', '    for n in ("download.json", "samples.jsonl"):')], ''),
    ('repair29_run_id_reuse_not_checked', C, [('is_paid(args.base_model) and run_id in ledger_run_ids(args.ledger_path):', 'is_paid(args.base_model) and False:')], ''),
    ('repair29_reservation_failure_silent', C, [('                print(state["status"], file=sys.stderr)\n', '')], ''),
    ('repair29_pre_open_final_not_exempt', C, [('    return st == "INVALID_LEDGER" or (st is not None and st.startswith(PRE_OPEN_STATUSES))', '    return st == "INVALID_LEDGER"')], ''),
    ('repair29_unreadable_files_called_paid', C, [('            elif _unreadable_files(d):\n                what = f"holds {_unreadable_words(d)}"', '            elif False:\n                what = f"holds {_unreadable_words(d)}"')], ''),
    ('repair29_pin_blamed_for_a_bad_ledger', C, [('        return f"the spend ledger {_n(Path(ledger).name)} cannot be read against the pin: restore it from its backup"', '        return f"{_n(pin.name)} cannot be read: {_OWNER_CURE}"')], ''),
    ('repair29_clear_loop_no_orphan_exemption', C, [('other.name not in booked_ids and not _adoptable_orphan(other):', 'other.name not in booked_ids:')], ''),
    ('repair29_close_evidence_bench_ignored', C, [('        bp = f / "bench_step0.json"\n        if os.path.lexists(bp):', '        bp = f / "bench_step0.json"\n        if False:')], ''),
    ('repair29_close_evidence_missing_spend_is_zero', C, [('            if "spent_usd" in fin:                      # a final.json without its spend is incomplete, never "spent 0"\n                final_spent = _num(fin["spent_usd"])', '            if True:\n                final_spent = _num(fin.get("spent_usd", 0))')], ''),
    ('repair29_close_evidence_eval_spend_ignored', C, [('                        seen = max(seen, abs(v))\n        bp = ', '                        seen = seen\n        bp = ')], ''),
    ('repair29_close_evidence_top_level_only', C, [('for amount in _amounts_at_any_depth(rec, RUN_FOLDER_MONEY_FIELDS["metrics.jsonl"]):', 'for amount in [rec.get("spent_usd", 0.0)]:')], ''),
    ('repair29_close_evidence_non_strict', C, [('                    rec = _loads_strict(line)\n                    if not isinstance(rec, dict):\n                        return None', '                    rec = json.loads(line)\n                    if not isinstance(rec, dict):\n                        return None')], ''),
    ('repair29_prereg_non_strict', C, [('        m = _loads_strict(text).get("base_model")', '        m = json.loads(text).get("base_model")')], ''),
    ('repair29_final_status_non_strict', C, [('        st = _loads_strict(_read_run_file(Path(folder) / "final.json")).get("status")', '        st = json.loads(_read_run_file(Path(folder) / "final.json")).get("status")')], ''),
    ('repair29_clearing_without_any_prereg', C, [('        elif not os.path.lexists(f / "prereg.json.cleared"):', '        elif False:')], ''),
    ('repair29_restore_half_line_says_run_again', C, [('    if half_line:', '    if False:')], ''),
    ('ver_pre_open_statuses_allows_error', C, [('PRE_OPEN_STATUSES = ("refused: ", "partly done: spend ledger: ")      # the only final.json statuses a run stopped before the open writes', 'PRE_OPEN_STATUSES = ("refused: ", "partly done: spend ledger: ", "error: ", "bench done")      # the only final.json statuses a run stopped before the open writes')], ''),
    ('ver_final_before_open_ignores_spent_usd', C, [('    return (isinstance(rec, dict) and all(k in rec and not _money_field(rec[k]) for k in ("spent_usd", "eval_points", "steps"))', '    return (isinstance(rec, dict) and all(k in rec and not _money_field(rec[k]) for k in ("eval_points", "steps"))')], ''),
    ('ver_post_open_metrics_uses_non_strict_json', C, [('                if all(_line_before_the_open(_loads_strict(line)) for line in _read_run_file(f / n).splitlines() if line.strip()):', '                if all(_line_before_the_open(json.loads(line)) for line in _read_run_file(f / n).splitlines() if line.strip()):')], ''),
    ('ver_bench_step0_allows_unknown_model', C, [('    return _record_shows_money(rec, fields) or (name == "bench_step0.json" and rec.get("model") not in _free_model_ids())', '    return _record_shows_money(rec, fields) or (name == "bench_step0.json" and rec.get("model") in (PAID_MODEL, None))')], ''),
    ('ver_why_counted_drops_prereg_discriminator', C, [('    if kind == "unreadable" and _prereg_or_folder_unreadable(folder):      # (a log or a pair problem is worded by _c0_words below)', '    if kind == "unreadable":      # (a log or a pair problem is worded by _c0_words below)')], ''),
    ('r30_close_evidence_metrics_usd_ignored', C, [('for amount in _amounts_at_any_depth(rec, RUN_FOLDER_MONEY_FIELDS["metrics.jsonl"]):', 'for amount in _amounts_at_any_depth(rec, ("spent_usd",)):')], ''),
    ('r30_close_evidence_final_top_level_only', C, [('for amount in _amounts_at_any_depth(fin, RUN_FOLDER_MONEY_FIELDS["final.json"]):', 'for amount in [fin.get("spent_usd", 0.0)]:')], ''),
    ('r30_close_evidence_bench_not_dict_ok', C, [('            if not isinstance(bench, dict):\n                return None', '            if not isinstance(bench, dict):\n                bench = {}')], ''),
    ('r30_close_evidence_paid_bench_is_complete', C, [('            paid_bench = bench.get("model") not in _free_model_ids()', '            paid_bench = False')], ''),
    ('r30_restore_half_line_flag_dropped', C, [('        err.partial = exc.partial', '        err.partial = False')], ''),
    ('r30_restore_no_read_only_precheck', C, [('    _restore_checks(runs_root, ledger)             # read-only first', '    pass             # read-only first')], ''),
    ('r30_clear_no_read_only_precheck', C, [('    _clear_checks(runs_root, ledger, run_id, folder)          # read-only first', '    pass          # read-only first')], ''),
    ('r30_adopt_no_read_only_precheck', C, [('    _adopt_plan(runs_root, ledger, folder, run_id)\n    with ledger_lock(ledger):', '    with ledger_lock(ledger):')], ''),
    ('r30_unreadable_report_that_is_no_object_ok', C, [('            elif not isinstance(_loads_strict(_read_run_file(f / n)), dict):', '            elif False:')], ''),
    ('r30_whole_cap_claim_back', C, [('which books what the folder\'s own files show, or its run cap when they are incomplete (it can only add)")', 'which books the run\'s whole cap (it can only add)")')], ''),
    ('ver29_close_evidence_final_non_strict', C, [('            fin = _loads_strict(_read_run_file(fp))', '            fin = json.loads(_read_run_file(fp))')], ''),
    ('ver29_close_evidence_bench_non_strict', C, [('            bench = _loads_strict(_read_run_file(bp))', '            bench = json.loads(_read_run_file(bp))')], ''),
    ('ver29_close_evidence_bench_top_level_only', C, [('for amount in _amounts_at_any_depth(bench, RUN_FOLDER_MONEY_FIELDS["bench_step0.json"]):', 'for amount in [bench.get("spent_usd", 0.0)]:')], ''),
    ('ver29_unreadable_files_metrics_non_strict', C, [('                    if line.strip() and not isinstance(_loads_strict(line), dict):', '                    if line.strip() and not isinstance(json.loads(line), dict):')], ''),
    ('ver29_final_is_exempt_allows_error', C, [('    return st == "INVALID_LEDGER" or (st is not None and st.startswith(PRE_OPEN_STATUSES))', '    return st == "INVALID_LEDGER" or (st is not None and st.startswith(PRE_OPEN_STATUSES + ("error: ",)))')], ''),
    ('r31_adopt_no_same_folder_check', C, [('        _same_folder(runs_root, run_id, ident)\n        problem = pin_problem(ledger)', '        problem = pin_problem(ledger)')], ''),
    ('r31_clear_no_same_folder_check', C, [('        _same_folder(runs_root, run_id, ident)\n        model = _clear_checks(', '        model = _clear_checks(')], ''),
    ('r31_same_folder_ignores_identity', C, [('        same = _identity(_exact_run_folder(runs_root, run_id)) == ident', '        same = True')], ''),
    ('r31_identity_accepts_a_link', C, [('    if not stat.S_ISDIR(st.st_mode):\n        raise LedgerRefused(f"run folder {_n(Path(folder).name)} is not a real folder")', '    if False:\n        raise LedgerRefused(f"run folder {_n(Path(folder).name)} is not a real folder")')], ''),
    ('r31_outside_link_called_plain_id', C, [('        if _command_name(run_id) and os.path.islink(Path(runs_root) / run_id):', '        if False:')], ''),
    ('r31_missing_folder_called_case_alias', C, [('        if not os.path.lexists(Path(runs_root) / run_id):\n            raise LedgerRefused(f"run folder {_n(run_id)} does not exist")', '        if False:\n            raise LedgerRefused(f"run folder {_n(run_id)} does not exist")')], ''),
    ('r31_link_is_adoptable', C, [('named = _command_name(d.name) and not os.path.islink(d)\n        eligible = not nested and named', 'named = _command_name(d.name) and not os.path.islink(d)\n        eligible = not nested and _command_name(d.name)')], ''),
    ('r31_link_remedy_advises_adopt', C, [('    if os.path.islink(d):\n        return "it is " + _link_words(', '    if False:\n        return "it is " + _link_words(')], ''),
    ('ver30_adopt_prelock_pin_check_removed', C, [('    problem = pin_problem(ledger)                  # read-only first: a refusal writes no lock and makes no runs/ folder\n    if problem:\n        raise LedgerRefused(problem)\n    _adopt_plan(runs_root, ledger, folder, run_id)', '    _adopt_plan(runs_root, ledger, folder, run_id)')], ''),
    ('ver30_restore_no_under_lock_recheck', C, [('    _restore_checks(runs_root, ledger)             # read-only first: a refusal writes no lock and makes no runs/ folder\n    with ledger_lock(ledger):\n        pinned_usd, before, plans = _restore_checks(runs_root, ledger)', '    pinned_usd, before, plans = _restore_checks(runs_root, ledger)\n    with ledger_lock(ledger):\n        pass')], ''),
    ('ver30_clear_no_under_lock_recheck', C, [('    _clear_checks(runs_root, ledger, run_id, folder)          # read-only first: a refusal writes no lock and makes no runs/ folder\n    with ledger_lock(ledger):\n        _same_folder(runs_root, run_id, ident)\n        model = _clear_checks(runs_root, ledger, run_id, folder)', '    model = _clear_checks(runs_root, ledger, run_id, folder)\n    with ledger_lock(ledger):\n        pass')], ''),
    ('ver30_close_evidence_bench_no_model_not_paid', C, [('            paid_bench = bench.get("model") not in _free_model_ids() and bench_seen == 0', '            paid_bench = bench.get("model") is not None and bench.get("model") not in _free_model_ids() and bench_seen == 0')], ''),
    ('ver30_unreadable_files_metrics_nondict_ok', C, [('                    if line.strip() and not isinstance(_loads_strict(line), dict):\n                        raise ValueError("a metrics line that is no object")', '                    if line.strip() and _loads_strict(line) is None:\n                        raise ValueError("a metrics line that is no object")')], ''),
    ('r32_finished_branch_advises_adopt_for_a_link', C, [('(("or: " + _remedy(d, ledger)) if (os.path.islink(d) or not _command_name(d.name))', '(("or: " + _remedy(d, ledger)) if (not _command_name(d.name))')], ''),
    ('r32_finished_nested_advice_without_move_back', C, [('("or move it back into runs/ first, then record its spend with --mode adopt-folder --run-id "\n                                           + _n(d.name)) if nested', '("or move it back into runs/ first, then record its spend with --mode adopt-folder --run-id "\n                                           + _n(d.name)) if False')], ''),
    ('r32_link_kind_always_outside', C, [('            return "inside"\n    except OSError:', '            return "outside"\n    except OSError:')], ''),
    ('r32_link_to_runs_itself_called_outside', C, [('        if os.path.samefile(link, runs_root) or _sits_inside(', '        if _sits_inside(')], ''),
    ('r32_dangling_link_not_gone', C, [('        if not os.path.exists(link):\n            return "gone"', '        if False:\n            return "gone"')],
     'equiv: for a link whose target is gone (or a loop, or one that cannot be examined) os.path.samefile(link, runs_root) at c1_train.py:2761 raises OSError, which c1_train.py:2763-2764 turns into "gone" as well, so the exists() test at c1_train.py:2759-2760 only returns the same answer sooner'),
    ('ver31_identity_follows_symlink', C, [('    st = os.lstat(folder)\n    if not stat.S_ISDIR(st.st_mode):', '    st = os.stat(folder)\n    if not stat.S_ISDIR(st.st_mode):')], ''),
    ('ver31_identity_inode_only', C, [('    if not stat.S_ISDIR(st.st_mode):\n        raise LedgerRefused(f"run folder {_n(Path(folder).name)} is not a real folder")\n    return (st.st_dev, st.st_ino)', '    if not stat.S_ISDIR(st.st_mode):\n        raise LedgerRefused(f"run folder {_n(Path(folder).name)} is not a real folder")\n    return (st.st_ino,)')], ''),
    ('ver31_finished_link_is_adoptable', C, [('            return can_adopt, (f"run folder {_n(rel)} shows a finished paid run but the spend ledger has no close line for it: the ledger "', '            return (not nested and _command_name(d.name)), (f"run folder {_n(rel)} shows a finished paid run but the spend ledger has no close line for it: the ledger "')], ''),
    ('ver31_same_folder_checks_only_existence', C, [('    try:\n        same = _identity(_exact_run_folder(runs_root, run_id)) == ident\n    except (LedgerRefused, OSError):', '    try:\n        _exact_run_folder(runs_root, run_id)\n        same = True\n    except (LedgerRefused, OSError):')], ''),
    ('ver31_outside_link_check_accepts_non_command_name', C, [('        if _command_name(run_id) and os.path.islink(Path(runs_root) / run_id):', '        if os.path.islink(Path(runs_root) / run_id):')], ''),
    ('r33_nested_link_gets_move_back_prefix', C, [('if nested and _command_name(d.name) and not os.path.islink(d) else "")', 'if nested and _command_name(d.name) else "")')], ''),
    ('r33_link_kind_by_path_string', C, [('        if os.path.samefile(link, runs_root) or _sits_inside(os.path.realpath(link), runs_root, scan_links=False):', '        if os.path.realpath(link).startswith(os.path.realpath(runs_root) + os.sep):')], ''),
    ('r33_nested_link_advises_adopt', C, [('            if os.path.islink(x) and _holds_run(x):', '            if False:')], ''),
    ('r33_unreadable_link_target_is_outside', C, [('    except OSError:\n        return "gone"\n    return "outside"', '    except OSError:\n        return "outside"\n    return "outside"')], ''),
    ('ver32_link_words_inside_drops_no_remove', C, [('    if kind == "inside":\n        return ("a symbolic link to another place inside runs/ (a sibling, a subfolder or runs/ itself): no command follows it, so "\n                "address the real folder by its own name and leave the link (this gate never advises removing it)")', '    if kind == "inside":\n        return ("a symbolic link to another place inside runs/ (a sibling, a subfolder or runs/ itself): no command follows it, so "\n                "address the real folder by its own name and remove the link")')], ''),
    ('ver32_link_words_gone_falls_through_to_outside', C, [('    if kind == "gone":\n        return "a symbolic link whose target is gone: restore its target (no command follows the link; removing it would hide what it led to)"', '    if kind == "gone":\n        return ("a symbolic link to a folder outside runs/: no command follows it, so move the real folder into runs/ under its own name "\n                "(this gate never advises removing the link)")')], ''),
    ('ver32_remedy_link_root_always_d_parent', C, [('_link_kind(d, Path(ledger).parent)', '_link_kind(d, d.parent)')], ''),
    ('ver32_exact_run_folder_link_always_outside', C, [('        if _command_name(run_id) and os.path.islink(Path(runs_root) / run_id):\n            raise LedgerRefused(f"run folder {_n(run_id)} is " + _link_words(_link_kind(Path(runs_root) / run_id, runs_root)))', '        if _command_name(run_id) and os.path.islink(Path(runs_root) / run_id):\n            raise LedgerRefused(f"run folder {_n(run_id)} is " + _link_words("outside"))')], ''),
    # ---- the verifier's seven
    ("verifier_oldest_open_reservation_dropped", C, [('                total += sum(r["amount"] for r in runs["reserve"][len(runs["close"]):])', '                total += sum(r["amount"] for r in runs["reserve"][len(runs["close"]) + 1:])')], ""),
    ("verifier_restore_tops_up_half", C, [("                topped = pinned_usd - total\n", "                topped = (pinned_usd - total) / 2\n")], ""),
    # ---- the deleted-ledger rule
    ("lld_unreadable_ignored", C, [('        if kind in ("paid", "unreadable") or _c0_evidence(d) is not None or _shows_money(d, free=kind == "free"):', '        if kind == "paid" or _c0_evidence(d) is not None or _shows_money(d, free=kind == "free"):')], ""),
    ("lld_money_ignored", C, [('        if kind in ("paid", "unreadable") or _c0_evidence(d) is not None or _shows_money(d, free=kind == "free"):', '        if kind in ("paid", "unreadable") or _c0_evidence(d) is not None:')], ""),
    ("lld_paid_ignored", C, [('        if kind in ("paid", "unreadable") or _c0_evidence(d) is not None or _shows_money(d, free=kind == "free"):', '        if kind == "unreadable" or _c0_evidence(d) is not None or _shows_money(d, free=kind == "free"):')], ""),
    ("lld_skips_symlinked_folders", C, [("        if not _isdir_or_unknown(d):                # a symlinked folder is followed",
                                         "        if os.path.islink(d) or not _isdir_or_unknown(d):                          # a symlinked folder is followed")], ""),
    ("lld_own_folder_not_skipped", C, [("        if d.name == skip and _fresh_own(d):\n            continue\n        if _link_state(d) is not None:              # a symlink", "        if _link_state(d) is not None:              # a symlink")], ""),
    ('money_cost_ignored', C, [('        return any(_record_shows_money(_loads_strict(line), fields) for line in _read_run_file(path).splitlines() if line.strip())', '        return False')], ''),
    ('money_cost_only_positive', C, [('    return isinstance(v, bool) or not isinstance(v, (int, float)) or v != 0', '    return isinstance(v, bool) or not isinstance(v, (int, float)) or v > 0')], ''),
    ('money_checkpoint_ignored', C, [('if not free and _post_open_records(folder):', 'if False:')], "equiv: no caller can reach the `_post_open_records` test of `_shows_money` (c1_train.py:1687) with a post-open record that decides anything: `ledger_looks_deleted` (c1_train.py:1767), `_scan_folders.judge` (c1_train.py:2365-2366) and `close_evidence` (c1_train.py:2943) evaluate `_c0_evidence` first (c1_train.py:2673: kind 'none' + a post-open record -> 'post_open'; kind 'free' passes free=True), `_only_a_never_spent_run` (c1_train.py:2707) is reached only after c1_train.py:2694 returned False for any spend record, and the clear loop of `_clear_checks` (c1_train.py:3199) is reached only after c1_train.py:3196 raised for such a folder"),
    ('money_final_ignored', C, [('    return _record_shows_money(rec, fields) or (name == "bench_step0.json"', '    return False or (name == "bench_step0.json"')], ''),
    ("money_unreadable_is_zero", C, [("    except (OSError, ValueError, AttributeError, TypeError, RecursionError):\n        return True\n\n\n_FRESH_RUN_FILES", "    except (OSError, ValueError, AttributeError, TypeError, RecursionError):\n        return False\n\n\n_FRESH_RUN_FILES")], ""),
    ("money_free_checkpoint_counts", C, [('_shows_money(d, free=kind == "free"):', "_shows_money(d):")], ""),
    ('folder_status_oserror_as_none', C, [('    except OSError:\n        return "unreadable", None\n    try:\n        m = _loads_strict(text)', '    except OSError:\n        return "none", None\n    try:\n        m = _loads_strict(text)')], ''),
    # ---- clear-orphan
    ('co_open_reservation_ok', C, [('        if same_run(runs_root, i, run_id):', '        if False:')], ''),
    ('co_ids_exact_only', C, [('        if same_run(runs_root, i, run_id):', '        if i == run_id:')], ''),
    ("co_not_logged", C, [('        _append_checked(ledger, {"event": "orphan_cleared"', '        (lambda *a: None)(ledger, {"event": "orphan_cleared"')], ""),
    ('co_spend_check_removed', C, [('    if not _never_spent(folder):', '    if False:')], ''),
    ('co_other_paid_folder_ignored', C, [('        if okind == "paid" and not _never_spent(other):', '        if False:')], ''),
    ('co_other_money_ignored', C, [('        if okind in ("none", "free") and _shows_money(other, free=okind == "free"):', '        if False:')], ''),
    ('co_unreadable_other_ignored', C, [('        if okind == "unreadable" and _prereg_or_folder_unreadable(other):', '        if False:')], ''),
    ("co_prereg_not_renamed", C, [('            os.replace(prereg, cleared)\n            err = None', "            err = None")], ""),
    ("co_name_clause_removed", C, [("    if folder.name != run_id:\n        raise LedgerRefused", "    if False:\n        raise LedgerRefused")], ""),
    ("co_listing_clause_removed", C, [("    if run_id not in os.listdir(runs_root):\n        if not os.path.lexists", "    if False:\n        if not os.path.lexists")], ""),
    ("co_loop_catch_removed", C, [("    except (RuntimeError, OSError) as exc:                    # e.g. a self-looping symlink", "    except ZeroDivisionError as exc:                    # e.g. a self-looping symlink")], ""),
    ('co_target_must_be_paid_removed', C, [('    if kind != "paid":\n        raise LedgerRefused(f"run {run_id} has no readable paid', '    if False:\n        raise LedgerRefused(f"run {run_id} has no readable paid')], ''),
    ("same_run_casefold_removed", C, [("    if a == b or a.casefold() == b.casefold():", "    if a == b:")], ""),
    ("same_run_inode_removed", C, [("        return pa.exists() and pb.exists() and os.path.samefile(pa, pb)", "        return False")], ""),
    ('same_path_samefile_removed', C, [('            if os.path.samefile(a, b):\n                return True', '            if False:\n                return True')], 'equiv: for two paths that exist, os.path.samefile at c1_train.py:1785 compares the (device, inode) that the anchor reading at c1_train.py:1789 compares (with no names below it), so the answer is the same; for one that does not exist samefile raised before. The one difference is a relative pair from a working folder under an unsearchable ancestor, where a host whose getcwd still works lets samefile answer and the anchors alone would not (on macOS getcwd raises first, and main refuses such a folder: test_same_path_from_a_working_folder_under_an_unsearchable_ancestor_is_true_or_an_oserror_never_a_wrong_false)'),
    # ---- results, selection, gates, caps (earlier rounds)
    ("hard_cap_removed", C, [("    if v > HARD_CAP_USD:", "    if False:")], ""),
    ("selection_uses_slice_b", C, [('p["slices"][SLICE_A]["nll"], p["step"]', 'p["slices"][SLICE_B]["nll"], p["step"]')], ""),
    ("meter_cap_check_removed", C, [("        if self.spent + cost + reserve_usd > self.cap:", "        if False:")], ""),
    ("pooled_b_gate_dropped", C, [('gates["heldout_call1_ba"] = {"pass": round(b1 - b0, 12) >= round(need, 12)', 'gates["heldout_call1_ba"] = {"pass": True')], ""),
    ("bclass_base_is_pooled", C, [('c0_ = step0["slices"][SLICE_BC]["balanced_accuracy"]', "c0_ = b0")], ""),
    ("eof_train_check_removed", C, [('if t.get("holdout") or t.get("eval_only_frame"):', 'if t.get("holdout"):')], ""),
    ("train_reserve_no_ckpt", C, [("ck * SAVES_PER_EVAL_POINT", "0.0")], ""),
    ("train_reserve_no_export", C, [("(ck if args.download else 0.0)", "0.0")], ""),
    ("ttl_ignored", C, [("self.tc.save_state(name, ttl_seconds=self.ttl)", "self.tc.save_state(name, ttl_seconds=604800)")], ""),
    ("anti_gaming_precheck_ignored", C, [("        if not anti[\"pass\"]:", "        if False:")], ""),
    ("prereg_after_step_zero", C, [("prereg_path, prereg_sha = write_prereg(run_dir, args, adapter, lr, git, counts, render_info)   # BEFORE step 0",
                                    "prereg_sha = \"x\"")], ""),
    # ---- ver35/ver36: the owner's total (OWNER_C1_CAP_USD) is not a run's cap (HARD_CAP_USD, 25); a direct caller of reserve_spend is held to the run ceiling
    ("ver35_paid_gate_skips_train_mode", C, [('    if args.mode in ("bench", "train") and is_paid(args.base_model):       # the owner\'s total across runs',
                                              '    if args.mode == "bench" and is_paid(args.base_model):       # the owner\'s total across runs')], ""),
    ("ver35_prereg_owner_cap_is_hard_cap", C, [('"owner_c1_cap_usd": OWNER_C1_CAP_USD', '"owner_c1_cap_usd": HARD_CAP_USD')], ""),
    ('ver35_reserve_prior_filters_by_model', C, [('    prior = prior_paid_spend(ledger)\n    if prior + cap_usd > OWNER_C1_CAP_USD:', '    prior = prior_paid_spend(ledger, PAID_MODEL)\n    if prior + cap_usd > OWNER_C1_CAP_USD:')], ''),
    ("ver35_gate_prior_filters_by_model", C, [("                prior = prior_paid_spend(args.ledger_path)", "                prior = prior_paid_spend(args.ledger_path, args.base_model)")], ""),
    ("ver35_single_run_hard_cap_raised_to_owner_cap", C, [("    if v > HARD_CAP_USD:", "    if v > OWNER_C1_CAP_USD:")], ""),
    ("ver36_reserve_cap_validation_removed", C, [('    if (isinstance(cap_usd, bool) or not isinstance(cap_usd, (int, float))\n            or cap_usd <= 0 or cap_usd > HARD_CAP_USD or not math.isfinite(cap_usd)):       # (the range first: an int of 10**400 has no float)\n        shown = (_n(cap_usd) if isinstance(cap_usd, (int, float)) and not isinstance(cap_usd, bool)\n                 else f"{_n(type(cap_usd).__name__)} \'{_n(cap_usd)}\'")\n        raise LedgerRefused(f"a run\'s cap must be a finite number above 0 and not above ${HARD_CAP_USD:g} "\n                            f"(this one is {shown}): nothing was reserved")\n', "")], ""),
    ("ver36_reserve_cap_ceiling_is_owner_total", C, [("or cap_usd <= 0 or cap_usd > HARD_CAP_USD or not math.isfinite(cap_usd)):", "or cap_usd <= 0 or cap_usd > OWNER_C1_CAP_USD or not math.isfinite(cap_usd)):")], ""),
    ("ver36_reserve_cap_nonfinite_allowed", C, [("or cap_usd > HARD_CAP_USD or not math.isfinite(cap_usd)):", "or cap_usd > HARD_CAP_USD):")], ""),
    ("ver36_reserve_cap_nonpositive_allowed", C, [("            or cap_usd <= 0 or cap_usd > HARD_CAP_USD or not math.isfinite", "            or cap_usd > HARD_CAP_USD or not math.isfinite")], ""),
    ("ver36_reserve_cap_zero_allowed", C, [("            or cap_usd <= 0 or cap_usd > HARD_CAP_USD or not math.isfinite", "            or cap_usd < 0 or cap_usd > HARD_CAP_USD or not math.isfinite")], ""),
    ("ver36_reserve_cap_type_not_checked", C, [("    if (isinstance(cap_usd, bool) or not isinstance(cap_usd, (int, float))\n            or cap_usd <= 0 or",
                                                "    if (cap_usd <= 0 or")], ""),
    ('ver36_reserve_cap_checked_inside_the_lock', C, [('    if (isinstance(cap_usd, bool) or not isinstance(cap_usd, (int, float))\n            or cap_usd <= 0 or cap_usd > HARD_CAP_USD or not math.isfinite(cap_usd)):       # (the range first: an int of 10**400 has no float)\n        shown = (_n(cap_usd) if isinstance(cap_usd, (int, float)) and not isinstance(cap_usd, bool)\n                 else f"{_n(type(cap_usd).__name__)} \'{_n(cap_usd)}\'")\n        raise LedgerRefused(f"a run\'s cap must be a finite number above 0 and not above ${HARD_CAP_USD:g} "\n                            f"(this one is {shown}): nothing was reserved")\n', ''), ('    with ledger_lock(ledger):\n        if (not _exists_strict(pin_path(ledger)) and ledger_healthy(ledger)\n                and folders_vs_ledger(Path(ledger).parent, ledger, run_id) is None):\n            write_pin(ledger)\n', '    with ledger_lock(ledger):\n        if (isinstance(cap_usd, bool) or not isinstance(cap_usd, (int, float))\n                or cap_usd <= 0 or cap_usd > HARD_CAP_USD or not math.isfinite(cap_usd)):       # (the range first: an int of 10**400 has no float)\n            shown = (_n(cap_usd) if isinstance(cap_usd, (int, float)) and not isinstance(cap_usd, bool)\n                     else f"{_n(type(cap_usd).__name__)} \'{_n(cap_usd)}\'")\n            raise LedgerRefused(f"a run\'s cap must be a finite number above 0 and not above ${HARD_CAP_USD:g} "\n                                f"(this one is {shown}): nothing was reserved")\n        if (not _exists_strict(pin_path(ledger)) and ledger_healthy(ledger)\n                and folders_vs_ledger(Path(ledger).parent, ledger, run_id) is None):\n            write_pin(ledger)\n')], ''),
    # ---- repair 37: Neon's five surviving mutants of repair 36 (paid --mode train, int caps, pin order), the direct caller, _sits_inside
    ("ver36_reserve_cap_int_rejected", C, [("or not isinstance(cap_usd, (int, float))\n            or cap_usd <= 0", "or not isinstance(cap_usd, float)\n            or cap_usd <= 0")], ""),
    ("ver36_reserve_cap_pins_unpinned_ledger_before_refusal", C, [("    if (isinstance(cap_usd, bool) or not isinstance(cap_usd, (int, float))\n            or cap_usd <= 0",
                                                                   "    ensure_pin(ledger)\n    if (isinstance(cap_usd, bool) or not isinstance(cap_usd, (int, float))\n            or cap_usd <= 0")], ""),
    ("ver36_paid_train_skips_main_ledger_and_cap_gate", C, [('            problems.append("a paid run always uses the default spend ledger: --spend-ledger is refused")\n        else:\n            try:\n                check_ledger_path(args.ledger_path)',
                                                              '            problems.append("a paid run always uses the default spend ledger: --spend-ledger is refused")\n        elif args.mode == "bench":\n            try:\n                check_ledger_path(args.ledger_path)')], ""),
    ("ver36_paid_train_skips_main_runid_reuse_gate", C, [('    if args.mode in ("bench", "train") and is_paid(args.base_model) and run_id in ledger_run_ids(args.ledger_path):',
                                                          '    if args.mode == "bench" and is_paid(args.base_model) and run_id in ledger_run_ids(args.ledger_path):')], ""),
    ("ver36_ensure_pin_skips_train_mode", C, [('    if args.mode in ("bench", "train") and is_paid(args.base_model):\n        try:\n            ensure_pin(args.ledger_path)',
                                               '    if args.mode == "bench" and is_paid(args.base_model):\n        try:\n            ensure_pin(args.ledger_path)')], ""),
    ("ver37_reserve_cap_huge_int_overflows", C, [("or cap_usd <= 0 or cap_usd > HARD_CAP_USD or not math.isfinite(cap_usd)):", "or not math.isfinite(cap_usd) or cap_usd <= 0 or cap_usd > HARD_CAP_USD):")], ""),
    ("ver37_n_huge_int_crashes", C, [("    except ValueError:                              # a value too long for Python to print", "    except KeyError:                              # a value too long for Python to print")], ""),
    ("ver37_reserve_cap_message_never_names_the_type", C, [("        shown = (_n(cap_usd) if isinstance(cap_usd, (int, float)) and not isinstance(cap_usd, bool)\n                 else f\"{_n(type(cap_usd).__name__)} '{_n(cap_usd)}'\")\n",
                                                            "        shown = _n(cap_usd)\n")], ""),
    ("ver37_reserve_cap_message_names_the_type_of_a_number", C, [("        shown = (_n(cap_usd) if isinstance(cap_usd, (int, float)) and not isinstance(cap_usd, bool)\n                 else f\"",
                                                                  "        shown = (_n(cap_usd) if False\n                 else f\"")], ""),
    ("ver37_reserve_run_id_not_checked", C, [("    if not isinstance(run_id, str) or not run_id:", "    if False:")], ""),
    ("ver37_reserve_run_id_type_not_checked", C, [("    if not isinstance(run_id, str) or not run_id:", "    if not run_id:")], ""),
    ("ver37_reserve_run_id_empty_allowed", C, [("    if not isinstance(run_id, str) or not run_id:", "    if not isinstance(run_id, str):")], ""),
    ("ver37_reserve_model_shape_not_checked", C, [("    if not isinstance(model, str) or not model:", "    if False:")], ""),
    ("ver37_reserve_unknown_model_allowed", C, [("    if model not in PRICES:\n        raise LedgerRefused(f\"model {_n(model)} is not a known", "    if False:\n        raise LedgerRefused(f\"model {_n(model)} is not a known")], ""),
    ("ver37_reserve_free_model_allowed", C, [("    if not is_paid(model):", "    if False:")], ""),
    ('ver37_sits_inside_lexical_parent', C, [('        cur = fix(dir_part)\n', '        cur = dir_part\n')], ''),
    ('ver37_sits_inside_missing_root_is_outside', C, [('    root = _anchor(real_root)\n', '    try:\n        os.stat(folder)\n    except OSError:\n        return False\n    root = _anchor(real_root)\n')], ''),
    ('ver37_sits_inside_root_not_resolved', C, [('    real_root = os.path.realpath(folder)\n', '    real_root = str(folder)\n')], ''),
    ('ver37_sits_inside_dotdot_name_taken_as_a_file', C, [('    names_folder = os.path.basename(p) in ("", ".", "..")', '    names_folder = os.path.basename(p) in ("", ".")')], ''),
    ('ver37_anchor_tail_case_sensitive', C, [('    return ident, tuple(_fold(n) for n in tail)', '    return ident, tuple(tail)')], ''),
    # ---- repair 38: a path is inside when its spelling OR its real place is; the runs folder itself is no free ledger; Neon's five of repair 37
    ("ver38_sits_inside_no_lexical_half", C, [("    for fix in (os.path.abspath, os.path.realpath):", "    for fix in (os.path.realpath,):")], ""),
    ("ver38_free_ledger_equal_to_runs_allowed", C, [("            in_runs = _sits_inside(args.spend_ledger, root) or same_path(args.spend_ledger, root)", "            in_runs = _sits_inside(args.spend_ledger, root)")], ""),
    ("ver38_n_unprintable_non_int_crashes", C, [(' if isinstance(name, int) else f"{type(name).__name__}-too-long-to-print"', "")], ""),
    ('ver37_sits_inside_dotdot_only_bare', C, [('    names_folder = os.path.basename(p) in ("", ".", "..")', '    names_folder = p in ("", ".", "..")')], ''),
    ('ver37_sits_inside_dir_branch_abspath', C, [('        cur = fix(dir_part)\n', '        cur = os.path.abspath(dir_part) if names_folder else fix(dir_part)\n')], ''),
    ("ver37_anchor_tail_ignores_order", C, [("            return (st.st_dev, st.st_ino), tuple(tail)", "            return (st.st_dev, st.st_ino), frozenset(tail)")], ""),
    ("ver37_reserve_run_id_message_omits_type", C, [("        raise LedgerRefused(f\"a run id must be a non-empty string (this one is {_n(type(run_id).__name__)} '{_n(run_id)}'): nothing was reserved\")",
                                                    "        raise LedgerRefused(f\"a run id must be a non-empty string (this one is {_n(run_id)}): nothing was reserved\")")], ""),
    ("ver37_reserve_cap_false_omits_type", C, [("        shown = (_n(cap_usd) if isinstance(cap_usd, (int, float)) and not isinstance(cap_usd, bool)", "        shown = (_n(cap_usd) if isinstance(cap_usd, (int, float)) and cap_usd is not True")], ""),
    # ---- repair 39: same_path reads a file that is not made yet by its anchor (firmlink spellings); Neon's five of repair 38
    ('ver39_same_path_without_anchor', C, [('        ia, ta, ea = _anchor_parts(ra)\n', '        return False\n        ia, ta, ea = _anchor_parts(ra)\n')], ''),
    ('ver39_same_path_anchor_ignores_names', C, [('        if ta == tb:\n            return True\n', '        return True\n')], ''),
    ('ver39_same_path_anchor_ignores_identity', C, [('        if ia is None or ia != ib:\n            return False\n', '        if ia is None:\n            return False\n')], ''),
    ('ver39_same_path_one_direction_only', C, [('        if ia is None or ia != ib:\n            return False\n', '        if ia is None or ia != ib or ra.startswith("/System"):\n            return False\n')], ''),
    ('ver39_same_path_samefile_error_uncaught', C, [('        except OSError:\n            pass\n        ia, ta, ea', '        except KeyError:\n            pass\n        ia, ta, ea')], ''),
    ('ver39_same_path_makes_the_folder', C, [('        ia, ta, ea = _anchor_parts(ra)\n', '        os.makedirs(os.path.dirname(rb), exist_ok=True)\n        ia, ta, ea = _anchor_parts(ra)\n')], ''),
    ("ver39_anchor_missing_part_raises", C, [("        except OSError:\n            pass\n        parent = os.path.dirname(cur)\n        if parent == cur:\n            return None", "        except KeyError:\n            pass\n        parent = os.path.dirname(cur)\n        if parent == cur:\n            return None")], ""),
    ('ver39_sits_inside_makes_the_root', C, [('    real_root = os.path.realpath(folder)\n', '    real_root = os.path.realpath(folder)\n    os.makedirs(real_root, exist_ok=True)\n')], ''),
    ('ver39_sits_inside_root_spelling_matters', C, [('    real_root = os.path.realpath(folder)\n', '    real_root = os.path.abspath(folder)\n')], ''),
    ('ver39_sits_inside_root_inside_itself', C, [('    dir_part = p if names_folder else (os.path.dirname(p) or ".")\n', '    dir_part = p\n')], ''),
    # ---- repair 40: the path guards read a file that is not made yet by its anchor, ask the volume about case, and judge what the runs scan reaches; Neon's five of repair 39
    ('ver39_on_protected_checks_basename_equality', C, [('            on_protected = any(same_path(args.spend_ledger, q) for q in protected)', '            on_protected = any(same_path(args.spend_ledger, q) and os.path.basename(args.spend_ledger) == q.name for q in protected)')], ''),
    ('ver39_free_ledger_equal_to_runs_abspath_anchor_only', C, [('            in_runs = _sits_inside(args.spend_ledger, root) or same_path(args.spend_ledger, root)', '            in_runs = _sits_inside(args.spend_ledger, root) or _anchor(os.path.abspath(args.spend_ledger)) == _anchor(os.path.realpath(root))')], ''),
    ('ver39_sits_inside_dir_slash_dot_uses_realpath_only', C, [('        cur = fix(dir_part)\n', '        cur = os.path.realpath(dir_part) if os.path.basename(p) in ("", ".") else fix(dir_part)\n')], ''),
    ('ver39_anchor_uncaught_eloop_oserror', C, [('        except OSError:\n            pass\n        parent = os.path.dirname(cur)\n        if parent == cur:\n            return None, tuple(tail), cur', '        except (FileNotFoundError, PermissionError, NotADirectoryError):\n            pass\n        parent = os.path.dirname(cur)\n        if parent == cur:\n            return None, tuple(tail), cur')], ''),
    ('ver39_main_unjudgeable_ledger_omits_reason_and_cure', C, [('            problems.append(f"the --spend-ledger path cannot be judged ({_exc_text(exc)}): use an absolute path with no link loop in it")', '            problems.append("the --spend-ledger path cannot be judged")')], ''),
    ('ver40_folds_case_always_true', C, [('                return os.path.samestat(os.stat(cur), os.stat(os.path.join(parent, variant)))', '                os.stat(os.path.join(parent, variant))\n                return True')], ''),
    ('ver40_folds_case_missing_variant_is_true', C, [('                return os.path.samestat(os.stat(cur), os.stat(os.path.join(parent, variant)))\n            except FileNotFoundError:\n                return False', '                return os.path.samestat(os.stat(cur), os.stat(os.path.join(parent, variant)))\n            except FileNotFoundError:\n                return True')], ''),
    ('ver40_folds_case_error_is_false', C, [('            except OSError:\n                return None', '            except OSError:\n                return False')], ''),
    ('ver40_same_path_always_folds', C, [('        fold = _folds_case(ea)\n', '        fold = True\n')], ''),
    ('ver40_same_path_never_folds', C, [('        fold = _folds_case(ea)\n', '        fold = False\n')], ''),
    ('ver40_same_path_unsure_always_true', C, [('        return (unsure if fold is None else fold) and', '        return (True if fold is None else fold) and')], ''),
    ('ver40_same_path_nul_not_unsure', C, [('    except ValueError:\n        return unsure\n', '    except ValueError:\n        return True\n')], ''),
    ('ver40_pin_problem_unsure_same', C, [('    if not same_path(pinned, ledger, unsure=False):', '    if not same_path(pinned, ledger, unsure=True):')], ''),
    ('ver40_restore_pin_unsure_same', C, [('    if not same_path(rec["ledger"], ledger, unsure=False):', '    if not same_path(rec["ledger"], ledger, unsure=True):')], ''),
    ('ver40_fold_without_normalization', C, [('unicodedata.normalize("NFD", name).casefold()', 'name.casefold()')], ''),
    ('ver40_fold_without_casefold', C, [('unicodedata.normalize("NFD", name).casefold()', 'unicodedata.normalize("NFD", name)')], ''),
    ('ver40_sits_inside_no_scan_reading', C, [('    if scan_links and os.path.isdir(real_root):', '    if False:')], ''),
    ('ver40_scan_follows_no_links', C, [('            if os.path.isdir(q):\n                stack.append', '            if os.path.isdir(q) and not os.path.islink(q):\n                stack.append')], ''),
    ('ver40_link_kind_scans_links', C, [('_sits_inside(os.path.realpath(link), runs_root, scan_links=False)', '_sits_inside(os.path.realpath(link), runs_root)')], ''),
    ('ver40_sits_inside_loop_not_refused', C, [('            if exc.errno == errno.ELOOP:\n                raise', '            if False:\n                raise')], ''),
    ('ver40_main_cwd_gone_not_refused', C, [('            cwd = Path.cwd()\n        except OSError as exc:', '            cwd = Path.cwd()\n        except KeyError as exc:')], ''),
    ('ver40_main_unjudgeable_valueerror_uncaught', C, [('        except (OSError, ValueError) as exc:                    # a link loop', '        except OSError as exc:                    # a link loop')], ''),
    ('ver40_main_nul_not_said_once', C, [('            if "\\x00" in args.spend_ledger:', '            if False:')], ''),
    ('ver40_reserve_first_look_removed', C, [('    _reserve_refusal(ledger, run_id, cap_usd)               # read-only: a refusal here writes nothing (no lock, no pin, no folder)\n', '')], ''),
    ('ver40_missing_reason_names_restore_unchecked', C, [('                _pin_for_restore(ledger)                  # name restore-from-pin only when the pin can be restored from\n', '                pass\n')], ''),
    ('ver40_pin_for_restore_accepts_old_format', C, [('        if (rec.get("version") != PIN_VERSION or not isinstance(rec["ledger"], str)', '        if (not isinstance(rec["ledger"], str)')], ''),
    ('ver40_remedy_has_no_name_check', C, [('    if not _command_name(d.name):\n        return _OWNER_FOLDER\n    if os.path.islink(d):\n        return "it is "', '    if os.path.islink(d):\n        return "it is "')], ''),
    ('ver40_owner_total_is_thirty', C, [('OWNER_C1_CAP_USD = 68.0 ', 'OWNER_C1_CAP_USD = 30.0 ')], ''),
    ('ver40_owner_total_is_sixty_nine', C, [('OWNER_C1_CAP_USD = 68.0 ', 'OWNER_C1_CAP_USD = 69.0 ')], ''),
    ('ver40_owner_total_compare_is_at_least_in_reserve', C, [('    if prior + cap_usd > OWNER_C1_CAP_USD:', '    if prior + cap_usd >= OWNER_C1_CAP_USD:')], ''),
    ('ver40_owner_total_compare_is_at_least_in_the_gate', C, [('                if prior + args.cost_cap_usd > OWNER_C1_CAP_USD:', '                if prior + args.cost_cap_usd >= OWNER_C1_CAP_USD:')], ''),
    # ---- repair 41: a run folder that can be listed but not searched is unreadable, wherever a run folder is judged
    ("ver41_examinable_does_not_examine_the_entries", C, [("            os.lstat(os.path.join(folder, n))", "            pass")], ""),
    ('ver41_examinable_ignores_a_folder_that_cannot_be_listed', C, [('    except OSError:\n        return False\n    try:\n        os.lstat(os.path.join(folder, "."))', '    except OSError:\n        return True\n    try:\n        os.lstat(os.path.join(folder, "."))')], ''),
    ('ver41_post_open_records_no_search_check', C, [('    if not _examinable(f):\n        return ["(the folder cannot be searched)"]                                 # nothing in it can be told from absent: it counts\n', '')], ''),
    ('ver41_unreadable_files_no_search_check', C, [('    if not _examinable(f):\n        return list(RUN_FOLDER_MONEY_FIELDS)                                        # none of them can be read: all count\n', '')], ''),
    ('ver41_shows_money_no_search_check', C, [('        if not _examinable(folder):\n            return True\n        if not free and', '        if not free and')], ''),
    ('ver41_c0_status_no_search_check', C, [('        if not _examinable(f):\n            return "unreadable", None                     # a folder that cannot be searched: its log cannot be told from absent\n', '')], ''),
    ('ver41_folder_status_no_search_check', C, [('    if not _examinable(folder):                         # cannot be listed, or listed but not searched (0o444: every name would read as absent)\n        return "unreadable", None                       # (a folder that does not exist is examinable: the names below say "none")\n', '')], ''),
    ('ver41_prereg_unreadable_by_lexists_only', C, [('    if not _examinable(folder):\n        return True                                     # listed but not searched: a prereg.json in it would read as absent\n', '')], ''),
    ('ver41_isdir_or_unknown_uses_is_dir', C, [('        return stat.S_ISDIR(os.stat(path).st_mode)\n    except (FileNotFoundError, NotADirectoryError):\n        return False                                    # not there (or a dangling link): it cannot be a folder\n    except OSError as exc:\n        if exc.errno == errno.ELOOP:\n            return False                                # a loop is no folder\n        return True                                     # any other error means "cannot tell": treated as a folder', '        return path.is_dir()\n    except OSError:\n        return True')], ''),
    ('ver41_nested_runs_no_search_check', C, [('        if not _examinable(d):\n            return                                                    # the folder itself is reported as unreadable by `judge`\n', '')], ''),
    ('ver41_scan_walk_no_search_check', C, [('        if not _examinable(base):                         # listed but not searched: every entry would read as absent (or as a file)', '        if False:                         # listed but not searched: every entry would read as absent (or as a file)')], ''),
    ('ver41_close_evidence_no_search_check', C, [('        if not _examinable(f):\n            return None                                       # listed but not searched: its files cannot be told from absent\n', '')], ''),
    # ---- repair 42: the asking run's own folder is skipped only when it is exactly a fresh run's; runs/ and its parent that cannot be searched; Neon's five of repair 41
    ('ver41_walk_unsearchable_falls_through', C, [('never advises moving it out or removing it)")\n            return\n        for d in entries:', 'never advises moving it out or removing it)")\n            pass\n        for d in entries:')], ''),
    ('ver41_walk_unsearchable_advises_move_out_or_remove', C, [('f"never advises moving it out or removing it)")\n            return\n        for d in entries:', 'f"advises moving it out or removing it)")\n            return\n        for d in entries:')], ''),
    ('ver41_fresh_own_accepts_missing_or_dangling', C, [('        if not stat.S_ISDIR(os.lstat(f).st_mode) or not _examinable(f):\n            return False\n        names = os.listdir(f)', '        names = os.listdir(f)')], ''),
    ('ver41_examinable_only_catches_permission_error_on_listdir', C, [('    except OSError:\n        return False\n    try:\n        os.lstat(os.path.join(folder, "."))', '    except PermissionError:\n        return False\n    try:\n        os.lstat(os.path.join(folder, "."))')], ''),
    ('ver41_isdir_or_unknown_drops_not_a_directory_error', C, [('    except (FileNotFoundError, NotADirectoryError):\n        return False                                    # not there (or a dangling link): it cannot be a folder', '    except FileNotFoundError:\n        return False                                    # not there (or a dangling link): it cannot be a folder')], ''),
    ('ver42_fresh_own_follows_links', C, [('        if not stat.S_ISDIR(os.lstat(f).st_mode) or not _examinable(f):', '        if not os.path.isdir(f) or not _examinable(f):')], ''),
    ('ver42_fresh_own_allows_any_names', C, [('        if "prereg.json" not in names or any(n not in _FRESH_RUN_FILES or not stat.S_ISREG(os.lstat(f / n).st_mode) for n in names):', '        if "prereg.json" not in names:')], ''),
    ('ver42_fresh_own_allows_a_non_regular_file', C, [('not stat.S_ISREG(os.lstat(f / n).st_mode) for n in names)', 'False for n in names)')], ''),
    ('ver42_fresh_own_needs_no_prereg', C, [('        if "prereg.json" not in names or any(n not in _FRESH_RUN_FILES', '        if any(n not in _FRESH_RUN_FILES')], ''),
    ('ver42_fresh_own_any_prereg_status', C, [('        kind, model = _folder_status(f)\n        if kind != "paid":\n            return False\n        if "anti_gaming.json" in names', '        kind, model = _folder_status(f)\n        if "anti_gaming.json" in names')], ''),
    ('ver42_fresh_own_ignores_the_log', C, [('        if "train.log" in names:\n            ids = _log_model_ids(f)', '        if False:\n            ids = _log_model_ids(f)')], ''),
    ('ver42_fresh_own_log_model_not_checked', C, [('            if _c0_status(f)[0] == "unreadable" or ids is None or not ids <= {model}:', '            if _c0_status(f)[0] == "unreadable" or ids is None:')], ''),
    ('ver42_fresh_own_log_readability_not_checked', C, [('            if _c0_status(f)[0] == "unreadable" or ids is None or not ids <= {model}:', '            if not ids <= {model}:')], ''),
    ('ver42_fresh_own_ignores_spend', C, [('        return _never_spent(f) and not os.path.lexists(f / "final.json")\n    except (OSError, ValueError, TypeError, RecursionError):', '        return not os.path.lexists(f / "final.json")\n    except (OSError, ValueError, TypeError, RecursionError):')], ''),
    ('ver42_fresh_own_swallows_oserror', C, [('        return _never_spent(f) and not os.path.lexists(f / "final.json")\n    except (OSError, ValueError, TypeError, RecursionError):\n        return False', '        return _never_spent(f) and not os.path.lexists(f / "final.json")\n    except (OSError, ValueError, TypeError, RecursionError):\n        return True')], ''),
    ('ver42_clear_orphan_c0_blame_before_unreadable', C, [('        if okind == "unreadable" and _prereg_or_folder_unreadable(other):      # (a log or pair problem is worded by _c0_words below)\n            raise LedgerRefused(f"run folder {_n(other.name)} cannot be read or listed (an unreadable prereg or folder): treated as spend; nothing is cleared")\n', '')], ''),
    ('ver42_examinable_empty_folder_is_examinable', C, [('        os.lstat(os.path.join(folder, "."))                    # searchable at all (an EMPTY 0o444 folder lists nothing to examine)\n', '')], ''),
    ('ver42_walk_empty_unsearchable_folder_not_named', C, [('            first = entries[0] if entries else base       # (an empty folder that cannot be searched has no entry to name: it names itself)', '            first = entries[0]')], ''),
    ('ver42_exists_strict_swallows_errors', C, [('    try:\n        return os.stat(path)\n    except (FileNotFoundError, NotADirectoryError):\n        return None', '    try:\n        return os.stat(path)\n    except OSError:\n        return None')], ''),
    ('ver42_pin_problem_unexaminable_pin_is_none', C, [('    except OSError as exc:                                  # a folder above the pin cannot be searched: it cannot be shown that there is none\n        return f"{_n(pin.name)} cannot be examined ({_exc_text(exc)}): {_OWNER_CURE}"', '    except OSError:\n        return None')], ''),
    ('ver42_pin_for_restore_unexaminable_pin_is_none', C, [('    except OSError as exc:\n        raise LedgerRefused(f"{_n(pin.name)} cannot be examined ({_exc_text(exc)}): {_OWNER_CURE}")\n    if not has_pin:', '    except OSError:\n        has_pin = False\n    if not has_pin:')], ''),
    ('ver42_missing_reason_unexaminable_pin_is_none', C, [('    except OSError as exc:\n        return f"the pin of the spend ledger cannot be examined ({_exc_text(exc)}): {_OWNER_CURE}"\n    problem = pin_problem(ledger)', '    except OSError:\n        pinned = False\n    problem = pin_problem(ledger)')], ''),
    ('ver42_scan_root_error_is_nothing_to_scan', C, [('    except OSError as exc:                               # runs/ or a folder above it cannot be searched (or loops): what it holds is unknown\n        yield', '    except OSError as exc:\n        return\n        yield')], ''),
    ('ver42_scan_root_not_examined', C, [('    if not _examinable(root):\n        yield (False, "runs", root,', '    if False:\n        yield (False, "runs", root,')], ''),
    ('ver42_looks_deleted_root_not_examined', C, [('    if _runs_root_unexaminable(runs_root) is not None:\n        return Path(runs_root).name                 # runs/ cannot be examined (it or a folder above it cannot be searched or listed): nothing in it can be shown not to be spend\n', '')], ''),
    ('ver42_looks_deleted_link_state_is_exists', C, [('        if _link_state(d) is not None:              # a symlink whose target is gone (or a loop) cannot be judged: it counts as spend\n            return d.name', '        if os.path.islink(d) and not d.exists():\n            return d.name')], ''),
    ("ver42_looks_deleted_raw_is_dir", C, [("        if not _isdir_or_unknown(d):                # a symlinked folder is followed (stat only): its target is judged", "        if not d.is_dir():                          # a symlinked folder is followed (stat only): its target is judged")], "equiv: by c1_train.py:1764 every entry of runs/ is either a link (answered by `_link_state` at c1_train.py:1762, which stats it) or a plain entry of a runs/ folder that `_runs_root_unexaminable` (which asks `_examinable`) at c1_train.py:1755 has just shown to be searchable, so its stat cannot fail and is_dir() and _isdir_or_unknown() give the same answer"),
    ("ver38_free_ledger_equal_to_runs_abspath_only", C, [("            in_runs = _sits_inside(args.spend_ledger, root) or same_path(args.spend_ledger, root)",
                                                           "            in_runs = _sits_inside(args.spend_ledger, root) or os.path.abspath(args.spend_ledger) == os.path.abspath(root)")], ""),
    ("ver38_free_ledger_missing_runs_allowed", C, [("            in_runs = _sits_inside(args.spend_ledger, root) or same_path(args.spend_ledger, root)",
                                                    "            in_runs = _sits_inside(args.spend_ledger, root) or (root.exists() and same_path(args.spend_ledger, root))")], ""),
    ("ver38_anchor_uses_lstat", C, [("            st = os.stat(cur)\n            return (st.st_dev, st.st_ino), tuple(tail)", "            st = os.lstat(cur)\n            return (st.st_dev, st.st_ino), tuple(tail)")], ""),
    ("ver38_n_non_int_always_called_list", C, [(' else f"{type(name).__name__}-too-long-to-print"', ' else "list-too-long-to-print"')], ""),
    ("ver38_reserve_model_message_omits_type", C, [("                            f\"{_n(type(model).__name__)} '{_n(model)}'): nothing was reserved\")", "                            f\"{_n(model)}): nothing was reserved\")")], ""),
    # ---- C0
    ("c0_allowlist_is_a_suffix_test", T, [("model not in FREE_MODEL_IDS", 'not model.endswith(":free")')], ""),
    # ---- repair 43: strict readers, runs/ itself, the scan words, adoptable folders, the volume probe (each one has a test that kills it)
    ('r42_fresh_own_ignores_unreadable_empty_log', C, [('            if _c0_status(f)[0] == "unreadable" or ids is None or not ids <= {model}:', '            if ids is None or not ids <= {model}:')], ''),
    ('r42_blank_reverts_to_path_exists', C, [('        return not _exists_strict(p) or not p.read_text(encoding="utf-8").strip()', '        return not p.exists() or not p.read_text(encoding="utf-8").strip()')], ''),
    ('r42_scan_root_unexaminable_advises_move_out_or_remove', C, [('        yield (False, "runs", root, f"folder runs/ cannot be examined (it can be read but not searched): it is treated as spend; the owner "\n                                    f"decides what it holds (this gate never advises moving it out or removing it)")', '        yield (False, "runs", root, f"folder runs/ cannot be examined (it can be read but not searched): it is treated as spend; the owner "\n                                    f"decides what it holds (this gate advises moving it out or removing it)")')], ''),
    ('r42_walk_empty_unsearchable_doubles_folder_name', C, [('            shown = rel_base + first.name if entries else (rel_base.rstrip("/") or "runs")', '            shown = rel_base + first.name')], ''),
    ('r42_exists_strict_drops_not_a_directory_error', C, [('    try:\n        return os.stat(path)\n    except (FileNotFoundError, NotADirectoryError):\n        return None', '    try:\n        return os.stat(path)\n    except FileNotFoundError:\n        return None')], ''),
    ('ver43_prior_paid_spend_plain_exists', C, [('    if not _exists_strict(path):\n        return 0.0', '    if not path.exists():\n        return 0.0')], ''),
    ('ver43_ledger_lines_plain_exists', C, [('if l.strip()] if _exists_strict(p) else []', 'if l.strip()] if p.exists() else []')], ''),
    ('ver43_write_pin_unguarded', C, [('    check_ledger_path(ledger)                  # the same guard as every other writer: never through a link, never over a folder\n', '')], ''),
    ('ver43_ensure_pin_plain_exists', C, [('    if _exists_strict(pin_path(ledger)) or not _exists_strict(ledger):      # nothing to pin', '    if pin_path(ledger).exists() or not Path(ledger).exists():      # nothing to pin')], ''),
    ('ver43_is_file_strict_is_exists', C, [('    return st is not None and stat.S_ISREG(st.st_mode)', '    return st is not None')], ''),
    ('ver43_blank_is_true_on_an_error', C, [('        return not _exists_strict(p) or not p.read_text(encoding="utf-8").strip()\n    except OSError:\n        return False', '        return not _exists_strict(p) or not p.read_text(encoding="utf-8").strip()\n    except OSError:\n        return True')], ''),
    ('ver43_looks_deleted_raw_is_dir', C, [('    if _runs_root_unexaminable(runs_root) is not None:\n        return Path(runs_root).name                 # runs/ cannot be examined (it or a folder above it cannot be searched or listed): nothing in it can be shown not to be spend\n    if not _isdir_or_unknown(Path(runs_root)):\n        return None', '    if not Path(runs_root).is_dir():\n        return None')], ''),
    ('ver43_runs_root_stat_error_is_none', C, [('    except OSError as exc:\n        return f"it, or a folder above it, cannot be searched ({_exc_text(exc)})"', '    except OSError as exc:\n        return None')], ''),
    ('ver43_runs_root_listdir_error_is_none', C, [('    except OSError as exc:\n        return f"it cannot be listed ({_exc_text(exc)})"', '    except OSError as exc:\n        return None')], ''),
    ('ver43_runs_root_listed_not_searched_is_none', C, [('    if not _examinable(runs_root):\n        return "it can be listed but not searched"', '    if False:\n        return "it can be listed but not searched"')], ''),
    ('ver43_runs_root_not_a_folder_is_unexaminable', C, [('    if not stat.S_ISDIR(st.st_mode):\n        return None\n    try:\n        os.listdir(runs_root)', '    if not stat.S_ISDIR(st.st_mode):\n        return "it is not a folder"\n    try:\n        os.listdir(runs_root)')], ''),
    ('ver43_missing_reason_blames_a_run_folder_for_runs', C, [('    if unexaminable:                                    # runs/ itself: no run folder to name, so no folder is blamed and no command is advised', '    if False:                                    # runs/ itself: no run folder to name, so no folder is blamed and no command is advised')], ''),
    ('ver43_why_counted_forgets_listed_not_searched', C, [('    if not _examinable(folder):\n        return f"run folder {name} can be listed but not searched, so it is treated as spend"\n', '')], ''),
    ('ver43_scan_root_error_says_read_not_searched', C, [('f"folder runs/ cannot be examined ({_exc_text(exc)}): it is treated as spend; the owner decides "', 'f"folder runs/ cannot be examined (it, or a folder above it, can be read but not searched): it is treated as spend; the owner decides "')], ''),
    ('ver43_scan_root_unlistable_skips_the_listing_test', C, [('    try:\n        os.listdir(root)\n    except FileNotFoundError:\n        return                                           # it vanished while it was read: nothing to scan\n    except OSError:\n        yield (False, "runs", root, "folder runs/ " + _UNLISTABLE)       # (it cannot be READ: not "read but not searched")\n        return\n', '')], ''),
    ('ver43_scan_empty_folder_blamed_on_the_folder_above', C, [('            who = "a folder above it" if entries else "it"', '            who = "a folder above it"')], ''),
    ('ver43_holds_run_forgets_listed_not_searched', C, [('    if not _examinable(x):\n        return True                                       # listed but not searched (even when empty): nothing in it can be told from absent\n', '')], ''),
    ('ver43_fresh_own_ignores_anti_gaming_content', C, [('        if "anti_gaming.json" in names and not isinstance(_loads_strict(_read_run_file(f / "anti_gaming.json")), dict):\n            return False', '        if False:\n            return False')], ''),
    ('ver43_fresh_own_anti_gaming_may_be_any_json', C, [('not isinstance(_loads_strict(_read_run_file(f / "anti_gaming.json")), dict):', 'False and not isinstance(_loads_strict(_read_run_file(f / "anti_gaming.json")), dict):')], ''),
    ('ver43_adoptable_ignores_the_evidence', C, [('        can_adopt = eligible and evidence_ok', '        can_adopt = eligible')], ''),
    ('ver43_adoptable_ignores_an_unreadable_kind', C, [('_adopt_blocker(root, recs, d, d.name, kind)\n', '_adopt_blocker(root, recs, d, d.name, "paid" if kind == "unreadable" else kind)\n')], ''),
    ('ver43_finished_run_with_cut_evidence_offers_adopt', C, [('                                     else ("or: " + ("move it back into runs/ first, then " if nested else "") + _remedy(d, ledger)) if not evidence_ok\n', '')], ''),
    ('ver43_remedy_ignores_cost_evidence_that_cannot_be_read', C, [('    if kind == "unreadable" or _unreadable_files(d) or close_evidence(d, kind) is None:', '    if kind == "unreadable" or _unreadable_files(d):')], ''),
    ('ver43_free_ledger_branch_enters_for_every_mode', C, [('    elif args.mode in ("bench", "train") and args.spend_ledger:', '    elif args.spend_ledger:')], ''),
    ('ver43_pin_problem_compares_counts_before_reading_the_ledger', C, [('        prior_closed = prior_paid_spend(ledger, closed_only=True)       # a ledger that cannot be read as a ledger is said so FIRST: a count or a hash\n', '        prior_closed = 0.0\n'), ('    if prior_closed + 1e-9 < floor:', '    try:\n        prior_closed = prior_paid_spend(ledger, closed_only=True)\n    except (OSError, ValueError, TypeError, RecursionError):\n        return "the spend ledger cannot be read against the pin: restore it"\n    if prior_closed + 1e-9 < floor:')], ''),
    ('ver43_folds_case_asks_the_mounts_own_name', C, [('            if os.stat(parent).st_dev != dev:               # cur is a mount point: its name is read by the volume above, not by its own', '            if False:               # cur is a mount point: its name is read by the volume above, not by its own')], ''),
    ('ver43_folds_case_inside_missing_variant_is_true', C, [('                return os.path.samestat(here, os.lstat(os.path.join(folder, variant)))\n            except FileNotFoundError:\n                return False', '                return os.path.samestat(here, os.lstat(os.path.join(folder, variant)))\n            except FileNotFoundError:\n                return True')], ''),
    ('ver43_swap_case_turns_a_dotless_i_into_an_i', C, [('    return name.translate(_ASCII_CASE_SWAP)', '    return name.swapcase()')], ''),
    ('ver44_scan_adoptable_ignores_the_ledger_lines', C, [('_adopt_blocker(root, recs, d, d.name, kind)\n', '_adopt_blocker(root, [], d, d.name, kind)\n')], ""),
    ('ver44_line_blocked_folder_still_advises_adopt_folder', C, [('        owner_only = _LINE_BLOCKS_ADOPT if (named and by_line) else None', '        owner_only = None')], ''),
    ('ver44_main_skips_the_runs_root_check', C, [('    if why_root:  ', '    if False:  ')], ""),
    ('ver44_make_run_id_reads_an_error_as_absent', C, [('            there = _exists_strict(Path(runs_dir) / f"c1-{day}{letter}")', '            there = Path(runs_dir, f"c1-{day}{letter}").exists()')], ""),
    ('ver44_adopt_blocker_ignores_a_free_model_line', C, [('    mine = [r for r in recs if r["run_id"] and r["event"] != "orphan_cleared" and same_run(', '    mine = [r for r in recs if r["run_id"] and r["event"] != "orphan_cleared" and not (r["model"] in PRICES and not is_paid(r["model"])) and same_run(')], ""),
    ('r43_holds_run_examinable_only_at_depth_zero', C, [('    if not _examinable(x):\n        return True', '    if depth == 0 and not _examinable(x):\n        return True')], ""),
    ('r43_folds_case_inside_accepts_uncased_name', C, [('        variant = _swap_ascii_case(n)\n        if variant == n:\n            continue', '        variant = _swap_ascii_case(n)\n        if False:\n            continue')], ""),
    ('r43_folds_case_inside_listdir_error_is_false', C, [('    try:\n        names = sorted(os.listdir(folder))[:64]\n    except OSError:\n        return None', '    try:\n        names = sorted(os.listdir(folder))[:64]\n    except OSError:\n        return False')], ""),
    ('r43_can_adopt_accepts_unreadable_c0_kind', C, [('        can_adopt = eligible and evidence_ok', '        can_adopt = eligible and (evidence_ok or kind == "unreadable")')], ""),
    ('r43_missing_reason_skips_unexaminable_runs_when_pinned', C, [('    if unexaminable:  ', '    if unexaminable and not pinned:  ')], ""),
    ('ver45_nested_advice_ignores_the_ledger_lines', C, [('_adopt_blocker(root, recs, x, x.name, nkind)', '_adopt_blocker(root, [], x, x.name, nkind)')], ""),
    ('ver45_nested_line_blocked_folder_says_owner_decides_only_at_top_level', C, [('        owner_only = _LINE_BLOCKS_ADOPT if (named and by_line) else None', '        owner_only = _LINE_BLOCKS_ADOPT if (eligible and by_line) else None')], ""),
    ('ver45_nested_unreadable_folder_advises_adopt_without_repair', C, [('                          f"move it out to its own folder directly in runs/ (it must stay inside runs/), repair it first (restore its "\n                          f"permissions or contents; do not remove it), then record it with --mode adopt-folder --run-id {_n(x.name)}" if why else', '                          f"move it out to its own folder directly in runs/ (it must stay inside runs/), repair it first (restore its "\n                          f"permissions or contents; do not remove it), then record it with --mode adopt-folder --run-id {_n(x.name)}" if False else')], ""),
    ('ver45_cure_pinned_says_restore_books_every_folder', C, [('"which only adds: it books each top-level run folder the gate counts that adopt-folder would accept, skips the others, tops the "', '"which only adds: it books every run folder the gate counts, skips the others, tops the "')], ''),
    ('ver45_free_run_on_a_runs_file_crashes', C, [('    try:\n        run_dir.parent.mkdir(parents=True, exist_ok=True)\n    except OSError as exc:                                     # runs/ is a file, or a folder above it cannot be written\n        print(f"refused: the runs folder cannot be made ({_exc_text(exc)}): nothing was written", file=sys.stderr)\n        return EXIT_REFUSED\n', '    run_dir.parent.mkdir(parents=True, exist_ok=True)\n')], ""),
    ('ver45_free_run_on_an_unwritable_runs_crashes', C, [('    except OSError as exc:                                     # runs/ cannot be written (mode 0o555)\n        print(f"refused: the run folder cannot be made ({_exc_text(exc)}): nothing was written", file=sys.stderr)\n        return EXIT_REFUSED', '    except ZeroDivisionError as exc:                                     # runs/ cannot be written (mode 0o555)\n        print(f"refused: the run folder cannot be made ({_exc_text(exc)}): nothing was written", file=sys.stderr)\n        return EXIT_REFUSED')], ""),
    ('r44_finished_line_blocked_folder_advises_adopt_folder', C, [('                                     else ("or: " + owner_only) if owner_only\n', '                                     else ("or: " + owner_only) if False\n')], ""),
    ('r44_restore_partial_says_nothing_topped_up', C, [('"the ledger was changed (as printed above) and the pin moved" if out["adopted"] or out["topped_up"] > 0', '"the ledger was changed (booked as printed above) and the pin moved" if out["adopted"]')], ""),
    ('r44_free_train_skips_the_runs_root_check', C, [('    if why_root:  ', '    if why_root and args.mode == "bench":  ')], ""),
    ('r44_adopt_blocker_reserve_exception_ignores_a_close', C, [('if mine and not (reserves and len(reserves) == len(mine) and kind == "paid"', 'if mine and not (reserves and kind == "paid"')], ""),
    ('r44_adopt_blocker_reserve_exception_any_kind', C, [('len(reserves) == len(mine) and kind == "paid" and _exists_strict(folder / "final.json")', 'len(reserves) == len(mine) and _exists_strict(folder / "final.json")')], ""),
    ('r45_case_variant_message_drops_exact_name', C, [('                   "the spend ledger has no line for it under that exact name" if by_line else "the spend ledger has no line for it")', '                   "the spend ledger has no line for it")')], ""),
    ('r45_nested_in_run_folder_kind_forced_paid', C, [('                    nkind, _nm = _folder_status(x)\n', '                    nkind, _nm = "paid", None\n')], ""),
    ('r45_restore_partial_message_ignores_bookings', C, [('"the ledger was changed (as printed above) and the pin moved" if out["adopted"] or out["topped_up"] > 0', '"the ledger was changed (as printed above) and the pin moved" if out["topped_up"] > 0')], ""),
    ('r45_runs_parent_mkdir_catches_only_a_file', C, [('    except OSError as exc:                                     # runs/ is a file, or a folder above it cannot be written', '    except FileExistsError as exc:                             # runs/ is a file, or a folder above it cannot be written')], ""),
    ('r45_restore_tops_up_one_cent_short', C, [('            if total < pinned_usd:\n', '            if total + 0.01 < pinned_usd:\n')], ""),
    ('ver46_restore_gate_scan_after_the_pin_moved_is_a_refusal', C, [('        except (OSError, ValueError, TypeError, RecursionError) as exc:\n            raise LedgerPartial(f"PARTLY DONE (not a refusal of nothing): the ledger was restored (appended "', '        except ZeroDivisionError as exc:\n            raise LedgerPartial(f"PARTLY DONE (not a refusal of nothing): the ledger was restored (appended "')], ""),
    ('ver47_cure_pinned_drops_the_gate_counts', C, [('it books each top-level run folder the gate counts that adopt-folder would accept', 'it books each top-level run folder that adopt-folder would accept')], ""),
    ('r46_restore_partial_after_scan_names_nothing', C, [('f"{\', \'.join(_n(w) for w in written) or \'nothing\'}) and the pin moved, but the run folders could not be "', 'f"{\'nothing\'}) and the pin moved, but the run folders could not be "')], ""),
    ('r46_restore_tops_up_when_already_equal', C, [('            if total < pinned_usd:\n', '            if total <= pinned_usd:\n')], ""),
    ('vr48_gate_total_by_fsum', C, [('                if prior + args.cost_cap_usd > OWNER_C1_CAP_USD:', '                if math.fsum((prior, args.cost_cap_usd, -OWNER_C1_CAP_USD)) > 0:')], ""),
    ('vr48_reserve_total_by_fsum', C, [('    if prior + cap_usd > OWNER_C1_CAP_USD:', '    if math.fsum((prior, cap_usd, -OWNER_C1_CAP_USD)) > 0:')], ""),
    ('vr48_scan_second_path_only_at_top', C, [('                    if key in seen:\n', '                    if key in seen and top:\n')], ""),
    ('vr48_gate_total_rounded_to_nine_places', C, [('                if prior + args.cost_cap_usd > OWNER_C1_CAP_USD:', '                if round(prior + args.cost_cap_usd, 9) > OWNER_C1_CAP_USD:')], ""),
]


def _apply(path: Path, edits: list[tuple[str, str]]) -> str | None:
    text = path.read_text()
    for old, new in edits:
        if text.count(old) != 1:
            return f"edit applies {text.count(old)} times, not once: {old[:70]!r}"
        text = text.replace(old, new)
    path.write_text(text)
    return None


def _prepare(work: Path) -> Path:
    repo = work / "repo"
    (repo / "tools").mkdir(parents=True)
    (repo / "tests" / "tools").mkdir(parents=True)
    shutil.copytree(GYM, repo / "tools" / "tinker_gym", ignore=shutil.ignore_patterns("__pycache__"))
    for t in TESTS:
        shutil.copy(t, repo / "tests" / "tools" / t.name)
    return repo


def _pytest(repo: Path, python: str, work: Path) -> tuple[int, list[str], str]:
    env = {**os.environ, "PYTHONPATH": str(repo)}
    p = subprocess.run([python, "-m", "pytest", "tests/tools/test_tinker_gym_c1_train.py", "tests/tools/test_tinker_gym.py", "-x", "-q",
                        "-p", "no:cacheprovider", "-k", DESELECT_K, f"--basetemp={work / 'bt'}"],
                       cwd=repo, env=env, capture_output=True, text=True, timeout=600)
    failed = re.findall(r"^FAILED (\S+)", p.stdout, flags=re.M)
    return p.returncode, failed, p.stdout[-400:]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--python", default=DEFAULT_PYTHON)
    ap.add_argument("--only", nargs="*", default=None)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--check", action="store_true", help="only check that every edit applies exactly once")
    ap.add_argument("--before-each", default=None, help="a shell command that must succeed before every mutant")
    args = ap.parse_args(argv)
    names = [m[0] for m in MUTANTS]
    if len(set(names)) != len(names):
        print("duplicate mutant names", file=sys.stderr)
        return 2
    chosen = [m for m in MUTANTS if args.only is None or m[0] in args.only]
    if args.list:
        for name, f, edits, note in chosen:
            print(f"{name}\t{f}\t{note}")
        return 0
    base = Path(tempfile.mkdtemp(prefix="c1mut-", dir=os.environ.get("TMPDIR")))
    bad = 0
    try:
        seen: dict[tuple[str, str], str] = {}      # (file, mutated text) -> the first mutant that makes it: two mutants must never make the same source
        for name, f, edits, note in chosen:        # every edit must apply exactly once, or the report would be a lie
            probe = Path(tempfile.mkdtemp(dir=base))
            repo = _prepare(probe)
            err = _apply(repo / "tools" / "tinker_gym" / f, edits)
            if err:
                print(f"APPLY-FAILED {name}: {err}")
                bad += 1
            else:
                key = (f, (repo / "tools" / "tinker_gym" / f).read_text())
                if key in seen:
                    print(f"DUPLICATE {name}: makes exactly the same source as {seen[key]} (one of them is not a mutant of its own)")
                    bad += 1
                seen.setdefault(key, name)
            shutil.rmtree(probe, ignore_errors=True)
        if bad:
            return 2
        if args.check:
            print(f"all {len(chosen)} mutations apply exactly once and make {len(seen)} distinct sources")
            return 0
        work = base / "baseline"
        repo = _prepare(work)
        code, failed, tail = _pytest(repo, args.python, work)
        print(f"baseline: exit {code}" + ("" if code == 0 else f"  FAILED {failed}\n{tail}"))
        if code != 0:
            return 2
        killed, survived, errors, equiv = [], [], [], []
        for name, f, edits, note in chosen:
            if args.before_each and subprocess.run(args.before_each, shell=True).returncode != 0:
                print(f"STOP: --before-each failed before {name}")
                return 1
            work = base / name
            repo = _prepare(work)
            _apply(repo / "tools" / "tinker_gym" / f, edits)
            code, failed, tail = _pytest(repo, args.python, work)
            if note.startswith(EQ):
                equiv.append(name)
                print(f"EQUIV    {name}: {'passes' if code == 0 else 'fails'}  ({note})")
            elif code == 1 and failed:
                killed.append(name)
                print(f"KILLED   {name}  <- {failed[0].split('::')[-1]}")
            elif code == 0:
                survived.append(name)
                print(f"SURVIVED {name}")
            else:
                errors.append(name)
                print(f"ERROR    {name}: exit {code}\n{tail}")
            shutil.rmtree(work, ignore_errors=True)
        total = len(killed) + len(survived) + len(errors)
        print(f"\nkilled {len(killed)} / {total} counted mutants; survived {survived or 'none'}; errors {errors or 'none'}; "
              f"equivalent (not counted) {equiv or 'none'}")
        return 0 if not survived and not errors else 1
    finally:
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
