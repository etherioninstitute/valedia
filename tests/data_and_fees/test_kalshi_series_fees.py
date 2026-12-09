import array
from datetime import date, datetime, timezone
from decimal import Decimal

import pandas as pd
import pytest

from valedia_trader.data_and_fees import kalshi_series_fees
from valedia_trader.data_and_fees.kalshi_series_fees import (
    FeeCoefficients, UnverifiedFeeError, fill_fee_mismatch, resolve_series_fees, utc_instant, validate_series_record,
)


BASELINE = "2026-01-01T00:00:00Z"
CHANGE = "2026-03-01T12:00:00Z"
LATER = "2026-06-01T12:00:00Z"
BASE_RATES = (
    ("quadratic", 0.0, 0.07),
    ("quadratic_with_maker_fees", 0.0175, 0.07),
    ("quadratic_with_combo_maker_fees", 0.035, 0.07),
)
OMITTED = object()


def resolve(fee_type="quadratic", multiplier=OMITTED, *, changes=(), as_of=BASELINE, effective_from=BASELINE,
            documented_baseline=False):
    series = {"ticker": "KXTEST", "fee_type": fee_type}
    if multiplier is not OMITTED:
        series["fee_multiplier"] = multiplier
    return resolve_series_fees(series, changes, as_of=as_of, effective_from=effective_from,
                               documented_baseline=documented_baseline)


def change(**fields):
    return {"series_ticker": "KXTEST", "scheduled_ts": CHANGE,
            "fee_type": "quadratic_with_maker_fees", "fee_multiplier": 2} | fields


@pytest.mark.parametrize("fee_type,maker,taker", BASE_RATES)
@pytest.mark.parametrize("multiplier", [OMITTED, 1, 0.5, 2])
def test_recognized_rates(fee_type, maker, taker, multiplier):
    scale = 1 if multiplier is OMITTED else multiplier
    assert resolve(fee_type, multiplier) == pytest.approx((maker * scale, taker * scale))


@pytest.mark.parametrize("fee_type", ["flat", "tiered", None, "", "Quadratic", "quadratic ", 1, []])
@pytest.mark.parametrize("multiplier", [OMITTED, 1, 0.5, 2])
def test_unknown_types_refuse_even_with_valid_multipliers(fee_type, multiplier):
    with pytest.raises(UnverifiedFeeError, match="unrecognized Kalshi fee type"):
        resolve(fee_type, multiplier)


@pytest.mark.parametrize("fee_type", [row[0] for row in BASE_RATES])
@pytest.mark.parametrize("multiplier", [None, 0, -1, float("nan"), float("inf"), -float("inf"), True,
                                        "0.5", "", {}, pytest.param(10**400, id="float-overflow"), 5e-324])
def test_invalid_multipliers_refuse(fee_type, multiplier):
    with pytest.raises(UnverifiedFeeError, match="Kalshi fee (multiplier|coefficients)"):
        resolve(fee_type, multiplier)


def test_positive_maker_rate_cannot_underflow_to_zero():
    with pytest.raises(UnverifiedFeeError, match="unrepresentable"):
        resolve("quadratic_with_maker_fees", 1e-322)


def test_combo_coefficient_can_use_large_finite_multiplier():
    assert resolve("quadratic_with_combo_maker_fees", 1e308) == pytest.approx((3.5e306, 7e306))


@pytest.mark.parametrize("when,expected", [
    ("2026-03-01T11:59:59.999999Z", (0.0, 0.07)),
    ("2026-03-01T07:00:00-05:00", (0.035, 0.14)),
    ("2026-03-01T12:00:00.000001Z", (0.035, 0.14)),
    ("2026-05-31", (0.035, 0.14)),
    ("2026-06-01T12:00:00Z", (0.0175, 0.035)),
])
def test_active_change_is_latest_by_effective_time(when, expected):
    later = change(scheduled_ts=LATER, fee_type="quadratic_with_combo_maker_fees", fee_multiplier=0.5)
    assert resolve(changes=[later, change()], as_of=when, documented_baseline=True) == pytest.approx(expected)


def test_snapshot_cannot_price_earlier_dates_but_agreeing_history_can():
    agreeing = dict(fee_type="quadratic_with_maker_fees", multiplier=2)
    with pytest.raises(UnverifiedFeeError, match="no historical"):
        resolve(changes=[change()], as_of="2026-02-01", effective_from=LATER, **agreeing)
    assert resolve(changes=[change()], as_of=CHANGE, effective_from=LATER, **agreeing) == pytest.approx((0.035, 0.14))
    with pytest.raises(UnverifiedFeeError, match="no historical"):
        resolve(as_of="2026-02-01", effective_from=LATER)


@pytest.mark.parametrize("fields,reason", [
    ({"fee_type": "flat"}, "unrecognized Kalshi fee type"),
    ({"fee_type": None}, "unrecognized Kalshi fee type"),
    ({"multiplier": None}, "invalid Kalshi fee multiplier"),
    ({"multiplier": 0}, "invalid Kalshi fee multiplier"),
    ({"multiplier": 5e-324}, "unrepresentable Kalshi fee coefficients"),
])
@pytest.mark.parametrize("when", [CHANGE, LATER])
def test_malformed_snapshot_refuses_even_with_valid_active_history(fields, reason, when):
    with pytest.raises(UnverifiedFeeError, match=reason):
        resolve(changes=[change()], as_of=when, effective_from=LATER, **fields)


def test_snapshot_without_a_fee_type_refuses_even_with_valid_active_history():
    with pytest.raises(UnverifiedFeeError, match="unrecognized Kalshi fee type"):
        resolve_series_fees({"ticker": "KXTEST"}, [change()], as_of=CHANGE, effective_from=LATER)


@pytest.mark.parametrize("fee_type,multiplier", [
    ("quadratic", 2),
    ("quadratic_with_maker_fees", 1),
])
@pytest.mark.parametrize("when", [LATER, "2026-06-02"])
def test_snapshot_disagreement_names_both_schedules(fee_type, multiplier, when):
    with pytest.raises(UnverifiedFeeError, match="disagreement") as exc:
        resolve(fee_type, multiplier, changes=[change()], as_of=when, effective_from=LATER)
    message = str(exc.value)
    assert f"snapshot (fee_type={fee_type!r}, fee_multiplier={multiplier})" in message
    assert "change at 2026-03-01T12:00:00+00:00 (fee_type='quadratic_with_maker_fees', fee_multiplier=2)" in message


def test_snapshot_and_change_multipliers_must_agree_before_float_conversion():
    history = [change(fee_type="quadratic", fee_multiplier=2**53)]
    with pytest.raises(UnverifiedFeeError, match=r"9007199254740993.*9007199254740992"):
        resolve(multiplier=2**53 + 1, changes=history, as_of=LATER, effective_from=LATER)


def test_matching_snapshot_accepts_history_at_observation():
    history = [change(fee_type="quadratic", fee_multiplier=1)]
    assert resolve(changes=history, as_of=LATER, effective_from=LATER) == pytest.approx((0, 0.07))


def test_a_change_after_the_observation_needs_a_new_observation():
    history = [change(fee_type="quadratic", fee_multiplier=1), change(scheduled_ts=LATER)]
    observed = "2026-05-01T12:00:00Z"
    assert resolve(changes=history, as_of=observed, effective_from=observed) == pytest.approx((0, 0.07))
    with pytest.raises(UnverifiedFeeError, match="observe the series again"):
        resolve(changes=history, as_of=LATER, effective_from=observed)


def test_documented_baseline_supersedes_older_history_from_its_effective_time():
    changes = [change()]
    for when, expected in ((CHANGE, (0.035, 0.14)), (LATER, (0, 0.07)), ("2026-06-02", (0, 0.07))):
        assert resolve(changes=changes, as_of=when, effective_from=LATER,
                       documented_baseline=True) == pytest.approx(expected)


def test_resolver_accepts_a_python_date_lookup_but_not_a_date_baseline():
    assert resolve(as_of=date(2026, 6, 1)) == pytest.approx((0.0, 0.07))
    with pytest.raises(UnverifiedFeeError, match="timestamp"):
        resolve(as_of=date(2026, 6, 1), effective_from=date(2026, 1, 1))


def test_utc_instant_normalizes_the_offset_and_crosses_the_date_boundary():
    stamp = utc_instant("2026-06-01T22:00:00-05:00")
    assert stamp == datetime(2026, 6, 2, 3, tzinfo=timezone.utc)
    assert stamp.tzinfo is timezone.utc
    assert stamp.date() == date(2026, 6, 2)


@pytest.mark.parametrize("changed_fields", [{"fee_type": "flat"}, {"fee_type": None},
                                            {"fee_multiplier": None}, {"fee_multiplier": 0}])
def test_unknown_change_refuses_only_when_active_and_does_not_fall_back(changed_fields):
    changes = [change(**changed_fields), change(scheduled_ts=LATER)]
    assert resolve(changes=changes, as_of="2026-02-01") == pytest.approx((0.0, 0.07))
    with pytest.raises(UnverifiedFeeError):
        resolve(changes=changes, as_of=CHANGE)
    assert resolve(changes=changes, as_of=LATER, documented_baseline=True) == pytest.approx((0.035, 0.14))


# A change without fee_multiplier must refuse on the multiplier itself. The snapshot matches the change
# (or the baseline is documented), so a change read with multiplier 1 would price instead of refusing.
@pytest.mark.parametrize("key,reason", [("fee_type", "unrecognized Kalshi fee type"),
                                        ("fee_multiplier", "invalid Kalshi fee multiplier")])
@pytest.mark.parametrize("documented", [False, True])
def test_incomplete_change_does_not_inherit_a_fee_field(key, reason, documented):
    row = change(fee_multiplier=1)
    del row[key]
    snapshot = dict(fee_type="quadratic_with_maker_fees", multiplier=1)
    # Observed: the change is in force at the observation (after it, it would need a new observation).
    # Documented: the change comes after the baseline and applies.
    timing = dict(as_of=CHANGE, documented_baseline=documented, effective_from=BASELINE if documented else LATER)
    assert resolve(changes=[change(fee_multiplier=1)], **timing, **snapshot) == pytest.approx((0.0175, 0.07))
    with pytest.raises(UnverifiedFeeError, match=reason):
        resolve(changes=[row], **timing, **snapshot)


@pytest.mark.parametrize("series", [None, {}, {"ticker": 1}, {"ticker": " "}])
def test_series_identity_is_required(series):
    with pytest.raises(UnverifiedFeeError, match="ticker"):
        resolve_series_fees(series, [], as_of=BASELINE, effective_from=BASELINE)


@pytest.mark.parametrize("changes,reason", [
    (None, "invalid Kalshi fee history"),
    ({}, "invalid Kalshi fee history"),
    ([None], "unexpected Kalshi fee change"),
    ([change(series_ticker="OTHER")], "unexpected Kalshi fee change"),
    ([change(scheduled_ts=None)], "invalid Kalshi fee timestamp"),
    ([change(scheduled_ts="invalid")], "invalid Kalshi fee timestamp"),
    ([change(scheduled_ts="2026-03-01T12:00:00")], "missing UTC offset"),
    ([change(scheduled_ts="2026-03-01")], "missing UTC offset"),
    ([change(scheduled_ts=date(2026, 3, 1))], "missing UTC offset"),
    ([change(scheduled_ts=datetime(2026, 3, 1, 12))], "missing UTC offset"),
    ([change(), change(scheduled_ts="2026-03-01T07:00:00-05:00")], "duplicate"),
])
def test_invalid_history_refuses_even_before_a_change(changes, reason):
    with pytest.raises(UnverifiedFeeError, match=reason):
        resolve(changes=changes)


@pytest.mark.parametrize("fields", [
    {"as_of": None}, {"as_of": "NaT"}, {"as_of": 20260301},
    {"as_of": "2026-03-01T12:00:00"}, {"effective_from": "2026-01-01 12:00:00"},
    {"as_of": datetime(2026, 3, 1, 12)}, {"effective_from": datetime(2026, 1, 1, 12)},
    {"effective_from": "2026-01-01T00:00:00+25:00"},
    {"as_of": "9999-12-31T23:00:00-05:00"}, {"effective_from": "0001-01-01T02:00:00+05:00"},
    {"effective_from": "2026-01-01"}, {"effective_from": date(2026, 1, 1)},
    {"as_of": "2026-03-01T12:00:00.0000001Z"}, {"effective_from": "2026-01-01T00:00:00.000000500Z"},
    {"as_of": pd.Timestamp("2026-03-01T12:00:00.000000500Z")},
])
def test_invalid_lookup_and_baseline_times_refuse(fields):
    with pytest.raises(UnverifiedFeeError, match="invalid Kalshi fee timestamp"):
        resolve(**fields)


@pytest.mark.parametrize("paid,mismatch", [
    (0.0098, True), (0.0099, False), (0.0100, False),
    (0.0200, False),
    (0.0300, False), (0.0301, False), (0.0302, True),
])
def test_fill_check_within_at_and_outside_tolerance_in_both_directions(paid, mismatch):
    assert fill_fee_mismatch(FeeCoefficients(0, 0.07), [(0.5, 1, True, paid)]) is mismatch


def test_fill_check_rounds_the_order_total_once_and_uses_liquidity_price_and_count():
    coefficients = FeeCoefficients(0.0175, 0.07)
    fills = [(0.2, 2, False, 0.004)] * 5 + [(0.8, 1, True, 0.02)]
    # Raw total is $0.0392, rounded to $0.04. Rounding each fill gives $0.07.
    assert not fill_fee_mismatch(coefficients, fills)
    # At the tolerance above $0.04, but outside the tolerance above the unrounded total.
    assert not fill_fee_mismatch(coefficients, fills[:-1] + [(0.8, 1, True, 0.0301)])
    assert fill_fee_mismatch(coefficients, fills[:-1] + [(0.8, 1, True, 0.0302)])


def test_fill_check_does_not_downcast_decimal_before_rounding():
    # Raw fee 100000.0000000000004 rounds up to 100000.01; a float downcast would give 100000.00.
    fills = [(0.5, 400000, True, Decimal("100000.0201"))]
    assert not fill_fee_mismatch(FeeCoefficients(0, Decimal("1.000000000000000001")), fills)
    assert fill_fee_mismatch(FeeCoefficients(0, Decimal("1.000000000000000001")),
                             [(0.5, 400000, True, Decimal("100000.0202"))])


def test_valid_empty_fills_have_no_mismatch():
    assert not fill_fee_mismatch(FeeCoefficients(0, 0.07), [])


@pytest.mark.parametrize("coefficients", [
    FeeCoefficients(-0.01, 0.07), FeeCoefficients(0, -0.01), FeeCoefficients(0, 0),
    FeeCoefficients(float("nan"), 0.07), FeeCoefficients(0, float("inf")),
    FeeCoefficients(True, 0.07), FeeCoefficients(0, "0.07"),
])
def test_invalid_coefficients_refuse_even_with_empty_fills(coefficients):
    with pytest.raises(ValueError, match="coefficient"):
        fill_fee_mismatch(coefficients, [])


# A negative fee refuses outright (test_neon_f4_negative_fee_cost_refuses), so only positive fees here.
@pytest.mark.parametrize("paid", [0.0001, 0.01])
def test_any_paid_maker_fill_on_zero_rate_is_a_mismatch_even_when_the_total_matches(paid):
    assert fill_fee_mismatch(FeeCoefficients(0, 0.07), [(0.5, 1, False, paid), (0.5, 1, True, 0.02 - paid)])
    assert not fill_fee_mismatch(FeeCoefficients(0, 0.07), [(0.5, 1, False, 0), (0.5, 1, True, 0.02)])


@pytest.mark.parametrize("fill", [
    (float("nan"), 1, True, 0), (0.5, float("inf"), True, 0), (0.5, 1, True, float("nan")),
    (-0.1, 1, True, 0), (1.1, 1, True, 0), (0, 1, True, 0), (1, 1, True, 0),
    (0.5, 0, True, 0), (0.5, -1, True, 0), (0.5, 1, "false", 0),
])
def test_malformed_fills_cannot_pass_fee_check(fill):
    with pytest.raises(ValueError, match="invalid Kalshi fill"):
        fill_fee_mismatch(FeeCoefficients(0, 0.07), [fill])


@pytest.mark.parametrize("index", [0, 1, 3], ids=["price", "count", "fee"])
@pytest.mark.parametrize("value", [None, True, "bad", "0.5", object(), 10**400, Decimal("1e400")],
                         ids=["null", "bool", "non-number-string", "numeric-string", "object", "big-int", "big-decimal"])
def test_each_numeric_fill_field_rejects_invalid_values(index, value):
    fill = [0.5, 1, True, 0.02]
    fill[index] = value
    with pytest.raises(ValueError, match="invalid Kalshi fill"):
        fill_fee_mismatch(FeeCoefficients(0, 0.07), [fill])


def test_fill_check_validates_later_fills_after_a_maker_fee_mismatch():
    with pytest.raises(ValueError, match="invalid Kalshi fill"):
        fill_fee_mismatch(FeeCoefficients(0, 0.07), [(0.5, 1, False, 0.01), (0, 1, True, 0)])


def test_finite_inputs_can_produce_theoretical_fees_beyond_float_range():
    assert fill_fee_mismatch(FeeCoefficients(0, 1e308), [(0.5, 1e308, True, 0)])


# ---- Guard: the snapshot must agree with the change in force at its baseline -----------------------------
# State: snapshot schedule S, baseline B, documented flag D, changes {t: schedule}, lookup W.
# Transitions: one lookup W per call; nothing is stored. Values tried: W before, at and after every change
#   and B; the in-force change before B, at B or absent; agreeing and disagreeing schedules; D on and off.
# Pre: let P be the latest change with t <= B. If S != P's schedule (or P cannot be checked) and
#   (not D or t_P == B), the record is contradicted: every lookup, and the registry store, refuses,
#   naming both schedules. Without D, a lookup on or after any change later than B refuses (observe again).
# Post: when it prices, W < B gives the active change (or refuses with none); W >= B gives S when no
#   change is active or the active change is not later than B (D: older than B), else (D only) the
#   active change.
# Invariants: no lookup returns a schedule from a contradicted record, or (without D) from a change the
#   snapshot never saw; a returned schedule is always the snapshot or a recorded change.
# Liveness: an uncontradicted record prices every W >= B up to the first change after B, and every
#   W < B from the first change on.
S_BASE = "2026-06-01T00:00:00Z"
SNAP = (0.0, 0.07)                                   # quadratic x1
SCHEDULES = {"agree": ("quadratic", 1, SNAP), "maker": ("quadratic_with_maker_fees", 1, (0.0175, 0.07)),
             "combo2": ("quadratic_with_combo_maker_fees", 2, (0.07, 0.14)), "x3": ("quadratic", 3, (0.0, 0.21))}
EARLY, MID = "2026-02-01T00:00:00Z", "2026-03-01T00:00:00Z"
POST = "2026-08-01T00:00:00Z"
LOOKUPS = ("2026-01-15T00:00:00Z", "2026-02-15T00:00:00Z", MID, "2026-04-01T00:00:00Z", S_BASE,
           "2026-07-01T00:00:00Z", "2026-08-15T00:00:00Z")
REFUSE = "refuse"


def _instant(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _spec(changes, when, documented):
    """The rule written out, independent of the resolver's code path."""
    w, b = _instant(when), _instant(S_BASE)
    times = sorted(_instant(t) for t in changes)
    sched = {_instant(t): SCHEDULES[name][2] for t, name in changes.items()}
    in_force = max((t for t in times if t <= b), default=None)
    if in_force is not None and sched[in_force] != SNAP and (not documented or in_force == b):
        return REFUSE                                   # contradicted record: every lookup refuses
    active = max((t for t in times if t <= w), default=None)
    if active is None:
        return REFUSE if w < b else SNAP
    if not documented and active > b:
        return REFUSE                                   # the snapshot never saw this change
    if w >= b and (not documented or active < b):
        return SNAP
    return sched[active]


def _layouts():
    for anchor in (None, MID, S_BASE):
        for verdict in (("agree", "combo2") if anchor else (None,)):
            for post in (None, "agree", "x3"):
                changes = {EARLY: "maker"}
                if anchor:
                    changes[anchor] = verdict
                if post:
                    changes[POST] = post
                yield pytest.param(changes, id=f"anchor={anchor and anchor[5:10]}-{verdict}-post={post}")


@pytest.mark.parametrize("documented", [False, True], ids=["observed", "documented"])
@pytest.mark.parametrize("when", LOOKUPS)
@pytest.mark.parametrize("changes", list(_layouts()))
def test_baseline_agreement_whole_input_table(changes, when, documented):
    rows = [{"series_ticker": "KXTEST", "scheduled_ts": t, "fee_type": SCHEDULES[name][0],
             "fee_multiplier": SCHEDULES[name][1]} for t, name in changes.items()]
    expected = _spec(changes, when, documented)
    if expected == REFUSE:
        with pytest.raises(UnverifiedFeeError, match="no historical|disagreement|observe the series again"):
            resolve(changes=rows, as_of=when, effective_from=S_BASE, documented_baseline=documented)
    else:
        assert resolve(changes=rows, as_of=when, effective_from=S_BASE,
                       documented_baseline=documented) == pytest.approx(expected)


def test_history_contradicting_an_observed_snapshot_refuses_every_date():
    history = [change(scheduled_ts="2026-03-01T00:00:00Z", fee_type="quadratic", fee_multiplier=1)]
    snapshot = dict(fee_type="quadratic_with_combo_maker_fees", multiplier=2)
    for when in ("2026-01-01", "2026-02-28T23:59:59Z", "2026-03-01T00:00:00Z", "2026-05-01",
                 "2026-06-01T15:00:00Z", "2026-09-01"):
        with pytest.raises(UnverifiedFeeError, match="disagreement") as exc:
            resolve(changes=history, as_of=when, effective_from="2026-06-01T15:00:00Z", **snapshot)
        assert "snapshot (fee_type='quadratic_with_combo_maker_fees', fee_multiplier=2)" in str(exc.value)
        assert "change at 2026-03-01T00:00:00+00:00 (fee_type='quadratic', fee_multiplier=1)" in str(exc.value)


def test_only_the_change_in_force_at_the_observation_is_compared_with_the_snapshot():
    history = [change(scheduled_ts=EARLY, fee_type="quadratic_with_maker_fees", fee_multiplier=1),
               change(scheduled_ts=MID, fee_type="quadratic", fee_multiplier=1)]
    assert resolve(changes=history, as_of="2026-02-15", effective_from=S_BASE) == pytest.approx((0.0175, 0.07))
    assert resolve(changes=history, as_of="2026-04-01", effective_from=S_BASE) == pytest.approx(SNAP)


@pytest.mark.parametrize("documented", [False, True])
def test_disagreeing_change_at_the_exact_baseline_refuses_every_date(documented):
    history = [change(scheduled_ts=EARLY, fee_type="quadratic", fee_multiplier=1),
               change(scheduled_ts=S_BASE, fee_type="quadratic_with_combo_maker_fees", fee_multiplier=2)]
    for when in (S_BASE, "2026-07-01"):
        with pytest.raises(UnverifiedFeeError, match="disagreement") as exc:
            resolve(changes=history, as_of=when, effective_from="2026-06-01T00:00:00Z", documented_baseline=documented)
        assert "snapshot (fee_type='quadratic', fee_multiplier=1)" in str(exc.value)
        assert "(fee_type='quadratic_with_combo_maker_fees', fee_multiplier=2)" in str(exc.value)
    with pytest.raises(UnverifiedFeeError, match="disagreement"):
        resolve(changes=history, as_of="2026-05-31T23:59:59Z", effective_from="2026-06-01T00:00:00Z",
                documented_baseline=documented)


def test_documented_baseline_accepts_an_agreeing_change_at_the_exact_baseline():
    history = [change(scheduled_ts=S_BASE, fee_type="quadratic", fee_multiplier=1)]
    assert resolve(changes=history, as_of="2026-07-01", effective_from="2026-06-01T00:00:00Z",
                   documented_baseline=True) == pytest.approx(SNAP)


def test_unverifiable_change_in_force_at_the_observation_refuses_every_date():
    history = [change(scheduled_ts=EARLY, fee_type="quadratic", fee_multiplier=1),
               change(scheduled_ts=MID, fee_type="quadratic", fee_multiplier=None)]
    for when in ("2026-02-15", "2026-04-01", "2026-07-01"):
        with pytest.raises(UnverifiedFeeError, match="invalid Kalshi fee multiplier"):
            resolve(changes=history, as_of=when, effective_from=S_BASE)


# ---- Guard: coefficients are built from the written decimals --------------------------------------------
# State: (fee_type, multiplier) -> (maker, taker) floats.
# Transitions: one build per schedule. Values: every fee type x multipliers 1, 0.5, 2, 3, 0.1, 7, 2**53 + 1.
# Pre: as before (known type, finite positive int/float multiplier, nonzero representable result).
# Post: each coefficient is the float nearest to base_decimal x multiplier_decimal, rounded once.
# Invariants: a theoretical fee from these coefficients carries no binary noise into the cent rounding.
# Liveness: n/a (pure function).
@pytest.mark.parametrize("fee_type,maker,taker", [("quadratic", "0", "0.07"),
                                                  ("quadratic_with_maker_fees", "0.0175", "0.07"),
                                                  ("quadratic_with_combo_maker_fees", "0.035", "0.07")])
@pytest.mark.parametrize("multiplier", [1, 0.5, 2, 3, 0.1, 7, 2**53 + 1])
def test_coefficients_are_exact_decimal_products_rounded_once(fee_type, maker, taker, multiplier):
    scale = Decimal(multiplier) if isinstance(multiplier, int) else Decimal(repr(multiplier))
    assert tuple(resolve(fee_type, multiplier)) == (float(Decimal(maker) * scale), float(Decimal(taker) * scale))


def test_maker_coefficient_times_three_has_no_float_noise_in_the_fill_check():
    coefficients = resolve("quadratic_with_maker_fees", 3)
    assert coefficients.maker_coef == 0.0525 and repr(coefficients.maker_coef) == "0.0525"
    # 0.0525 x 400 x 0.25 = 5.25 exactly. Paid 5.2399 is 0.0101 away (no mismatch); 5.2398 is 0.0102 away.
    assert not fill_fee_mismatch(coefficients, [(0.5, 400, False, 5.2399)])
    assert fill_fee_mismatch(coefficients, [(0.5, 400, False, 5.2398)])


# ---- Guard: fill check input shapes and whole contract counts -------------------------------------------
# State: coefficients pair and a sequence of (price, count, is_taker, fee_cost) fills.
# Transitions: one check per call. Values: None, wrong lengths, strings, mappings, scalars, fractional and
#   whole counts as int, float and Decimal.
# Pre: coefficients is a 2-item tuple or list; fills is a non-string, non-mapping iterable of 4-item tuples
#   or lists; each count is a whole number above zero. Refusal is ValueError, never TypeError.
# Post: a valid input returns a bool, as before.
# Invariants: no malformed input reaches the arithmetic.
# Liveness: n/a (pure function).
@pytest.mark.parametrize("coefficients", [None, 0.07, (0.07,), (0, 0.07, 1), "ab", {"maker": 0, "taker": 0.07},
                                          {0, 0.07}])
def test_coefficients_of_wrong_shape_refuse_with_value_error(coefficients):
    with pytest.raises(ValueError, match="coefficient"):
        fill_fee_mismatch(coefficients, [])


@pytest.mark.parametrize("fills", [None, 5, "abcd", b"abcd", {(0.5, 1, True, 0.02): 1}])
def test_fills_of_wrong_shape_refuse_with_value_error(fills):
    with pytest.raises(ValueError, match="invalid Kalshi fill"):
        fill_fee_mismatch(FeeCoefficients(0, 0.07), fills)


@pytest.mark.parametrize("fill", [None, 5, "abcd", (0.5, 1, True), (0.5, 1, True, 0.02, 0), {0.5, 1, True, 0.02}])
def test_one_fill_of_wrong_shape_refuses_with_value_error(fill):
    with pytest.raises(ValueError, match="invalid Kalshi fill"):
        fill_fee_mismatch(FeeCoefficients(0, 0.07), [fill])


@pytest.mark.parametrize("count", [0.5, 1.5, 1.0000001, Decimal("1.5"), Decimal("2.000000000000000001")])
def test_fractional_contract_counts_refuse(count):
    with pytest.raises(ValueError, match="invalid Kalshi fill"):
        fill_fee_mismatch(FeeCoefficients(0, 0.07), [(0.5, count, True, 0.02)])


@pytest.mark.parametrize("count", [1, 1.0, Decimal("1"), Decimal("1.000")])
def test_whole_contract_counts_in_any_number_type_are_accepted(count):
    assert not fill_fee_mismatch(FeeCoefficients(0, 0.07), [(0.5, count, True, 0.02)])
    assert not fill_fee_mismatch([0, 0.07], iter([[0.5, count, True, 0.02]]))


# ---- Store-time validation (used by the registry before it keeps a record) ------------------------------
def test_validate_series_record_returns_the_ticker_and_leaves_change_fee_fields_to_lookup():
    rows = [change(fee_type="flat", fee_multiplier=None)]
    assert validate_series_record({"ticker": "KXTEST", "fee_type": "quadratic"}, rows, effective_from=BASELINE) == "KXTEST"


@pytest.mark.parametrize("series,changes,effective_from,reason", [
    ({"ticker": " "}, [], BASELINE, "ticker"),
    ({"ticker": "KXTEST", "fee_type": "flat"}, [], BASELINE, "unrecognized"),
    ({"ticker": "KXTEST", "fee_type": "quadratic", "fee_multiplier": None}, [], BASELINE, "multiplier"),
    ({"ticker": "KXTEST", "fee_type": "quadratic"}, [], "2026-01-01T00:00:00", "timestamp"),
    ({"ticker": "KXTEST", "fee_type": "quadratic"}, None, BASELINE, "history"),
    ({"ticker": "KXTEST", "fee_type": "quadratic"}, [change(scheduled_ts="2026-03-01")], BASELINE, "UTC offset"),
    ({"ticker": "KXTEST", "fee_type": "quadratic"}, [change(), change()], BASELINE, "duplicate"),
    ({"ticker": "KXTEST", "fee_type": "quadratic"}, [], "2026-01-01", "timestamp"),
    ({"ticker": "KXTEST", "fee_type": "quadratic"}, [change()], LATER, "disagreement"),
    ({"ticker": "KXTEST", "fee_type": "quadratic"}, [change(fee_type="quadratic", fee_multiplier=None)], LATER,
     "multiplier"),
])
def test_validate_series_record_refuses_each_time_independent_defect(series, changes, effective_from, reason):
    with pytest.raises(UnverifiedFeeError, match=reason):
        validate_series_record(series, changes, effective_from=effective_from)


def test_validate_series_record_applies_the_documented_rule_for_the_baseline_check():
    series = {"ticker": "KXTEST", "fee_type": "quadratic"}
    assert validate_series_record(series, [change()], effective_from=LATER, documented_baseline=True) == "KXTEST"
    with pytest.raises(UnverifiedFeeError, match="disagreement"):
        validate_series_record(series, [change(scheduled_ts=LATER)], effective_from=LATER, documented_baseline=True)


# ---- Neon round 2: each exact input ---------------------------------------------------------------------
def test_neon_f1_explicit_contradiction_refuses_the_whole_record():
    series = {"ticker": "KXBTC", "fee_type": "quadratic", "fee_multiplier": 1}
    fee_changes = [
        {"series_ticker": "KXBTC", "scheduled_ts": "2026-01-01T00:00:00Z", "fee_type": "quadratic", "fee_multiplier": 1},
        {"series_ticker": "KXBTC", "scheduled_ts": "2026-03-01T00:00:00Z", "fee_type": "quadratic", "fee_multiplier": 2},
    ]
    with pytest.raises(UnverifiedFeeError, match="disagreement"):
        resolve_series_fees(series, fee_changes, as_of="2026-02-01T00:00:00Z",
                            effective_from="2026-06-01T00:00:00Z", documented_baseline=False)
    with pytest.raises(UnverifiedFeeError, match="disagreement"):
        validate_series_record(series, fee_changes, effective_from="2026-06-01T00:00:00Z")


def test_neon_f2_date_only_observation_refuses():
    series = {"ticker": "KXBTC", "fee_type": "quadratic", "fee_multiplier": 2}
    fee_changes = [
        {"series_ticker": "KXBTC", "scheduled_ts": "2026-06-01T12:00:00Z", "fee_type": "quadratic", "fee_multiplier": 2},
    ]
    with pytest.raises(UnverifiedFeeError, match="timestamp"):
        resolve_series_fees(series, fee_changes, as_of="2026-06-01T06:00:00Z",
                            effective_from="2026-06-01", documented_baseline=False)


@pytest.mark.parametrize("jun5", [{"fee_type": "quadratic", "fee_multiplier": 2},
                                  {"fee_type": "unknown", "fee_multiplier": None}])
def test_neon_f3_reverting_change_after_observation_still_refuses(jun5):
    series = {"ticker": "KXBTC", "fee_type": "quadratic", "fee_multiplier": 1}
    fee_changes = [
        {"series_ticker": "KXBTC", "scheduled_ts": "2026-06-05T00:00:00Z"} | jun5,
        {"series_ticker": "KXBTC", "scheduled_ts": "2026-06-10T00:00:00Z", "fee_type": "quadratic", "fee_multiplier": 1},
    ]
    for when in ("2026-06-05T00:00:00Z", "2026-06-07T00:00:00Z", "2026-06-15T00:00:00Z"):
        with pytest.raises(UnverifiedFeeError, match="observe the series again"):
            resolve_series_fees(series, fee_changes, as_of=when, effective_from="2026-06-01T00:00:00Z",
                                documented_baseline=False)
    assert resolve_series_fees(series, fee_changes, as_of="2026-06-04T23:59:59Z",
                               effective_from="2026-06-01T00:00:00Z") == pytest.approx((0.0, 0.07))


def test_neon_f3_documented_baseline_still_applies_later_changes():
    series = {"ticker": "KXBTC", "fee_type": "quadratic", "fee_multiplier": 1}
    fee_changes = [
        {"series_ticker": "KXBTC", "scheduled_ts": "2026-06-05T00:00:00Z", "fee_type": "quadratic", "fee_multiplier": 2},
    ]
    assert resolve_series_fees(series, fee_changes, as_of="2026-06-07T00:00:00Z", effective_from="2026-06-01T00:00:00Z",
                               documented_baseline=True) == pytest.approx((0.0, 0.14))


@pytest.mark.parametrize("fills", [
    [(0.01, 1, True, -0.0001)],
    [(0.5, 10, True, -0.10), (0.5, 10, True, 0.45)],
    [(0.5, 1, False, Decimal("-0.01"))],
    [(0.5, 1, True, -1e-300)],
])
def test_neon_f4_negative_fee_cost_refuses(fills):
    with pytest.raises(ValueError, match="invalid Kalshi fill"):
        fill_fee_mismatch(FeeCoefficients(0.0, 0.07), fills)


def test_negative_zero_fee_cost_is_zero_not_negative():
    assert not fill_fee_mismatch(FeeCoefficients(0.0, 0.07), [(0.5, 1, False, -0.0), (0.5, 1, True, 0.02)])


@pytest.mark.parametrize("fill", [
    (Decimal("1e-1001023"), 1, True, Decimal("0.015")),
    (Decimal("0.2" + "0" * 1023 + "1"), 100, True, 1.11),
    (Decimal("0.1234567890123456789"), 1, True, 0.01),               # 19 places: refused on scale alone
    (0.5, Decimal("1.0000000000000000000"), True, 0.02),             # a whole count written with 19 places
    (0.5, 1, True, Decimal("0.0200000000000000000")),                # a fee written with 19 places
])
def test_neon_f5_decimal_inputs_beyond_the_place_limit_refuse(fill):
    with pytest.raises(ValueError, match="decimal places"):
        fill_fee_mismatch(FeeCoefficients(0.0, 0.07), [fill])


def test_decimal_coefficient_beyond_the_place_limit_refuses():
    with pytest.raises(ValueError, match="decimal places"):
        fill_fee_mismatch(FeeCoefficients(0, Decimal("0.0700000000000000000")), [])


def test_decimal_inputs_at_the_place_limit_are_exact():
    # A fee at the 18-place limit is exact: 0.07 x 100 x 0.2 x 0.8 = 1.12, so 1.12 - 0.0101 sits on the line.
    fills = [(Decimal("0.2"), 100, True, Decimal("1.109900000000000000"))]
    assert not fill_fee_mismatch(FeeCoefficients(0, 0.07), fills)
    assert fill_fee_mismatch(FeeCoefficients(0, 0.07), [fills[0][:3] + (Decimal("1.109899999999999999"),)])


def test_fee_sum_that_cannot_be_held_exactly_refuses_instead_of_rounding(monkeypatch):
    # Float inputs only: 2.5e615 from the taker leg plus about 2.5e-647 from the maker leg needs over 1024
    # digits, so an exact sum is impossible and the check refuses rather than drop the small term.
    # Prices are now 4-place ticks, which keeps every valid sum under 1024 digits; the trap stays as a
    # second guard, so reach it by letting the price through unsnapped.
    coefficients = FeeCoefficients(5e-324, 1e308)
    monkeypatch.setattr(kalshi_series_fees, "kalshi_tick_price", Decimal)
    with pytest.raises(ValueError, match="cannot be computed exactly"):
        fill_fee_mismatch(coefficients, [(0.5, 1e308, True, 0), (5e-324, 1, False, 0)])
    monkeypatch.undo()
    # With the guard in place, the tiny price snaps to 0 and refuses as a price.
    with pytest.raises(ValueError, match="strictly between 0 and 1"):
        fill_fee_mismatch(coefficients, [(0.5, 1e308, True, 0), (5e-324, 1, False, 0)])
    # The widest valid sum (about 948 digits) is exact.
    assert fill_fee_mismatch(coefficients, [(0.5, 1e308, True, 0), (0.0001, 1, False, 0)])


@pytest.mark.parametrize("fills", [bytearray(b""), memoryview(b""), bytearray(b"abcd")])
def test_neon_f6_buffer_objects_are_not_fills(fills):
    with pytest.raises(ValueError, match="invalid Kalshi fill"):
        fill_fee_mismatch(FeeCoefficients(0.0, 0.07), fills)


@pytest.mark.parametrize("field", ["scheduled_ts", "effective_from", "as_of"])
def test_neon_f6_nanosecond_timestamps_refuse_instead_of_truncating(field):
    stamp = "2026-06-01T12:00:00.000000500Z"
    row = change(scheduled_ts=stamp if field == "scheduled_ts" else CHANGE)
    kwargs = {"effective_from": stamp if field == "effective_from" else BASELINE,
              "as_of": stamp if field == "as_of" else LATER}
    with pytest.raises(UnverifiedFeeError, match="longer than six digits"):
        resolve(changes=[row], documented_baseline=True, **kwargs)


def test_microsecond_timestamps_still_work():
    assert utc_instant("2026-06-01T12:00:00.000001Z") == datetime(2026, 6, 1, 12, 0, 0, 1, tzinfo=timezone.utc)
    assert utc_instant("2026-06-01T12:00:00.000000Z", require_offset=True) == datetime(2026, 6, 1, 12,
                                                                                       tzinfo=timezone.utc)


# ---- Neon final review notes --------------------------------------------------------------------------
def test_a_callers_fill_generator_runs_in_its_own_decimal_context():
    # The generator rounds with quantize and divides inexactly. That is the caller's business: the
    # Inexact trap covers only the fee arithmetic, so this must not be refused.
    def fills():
        fee = (Decimal("0.53") / 3).quantize(Decimal("0.01"))             # 0.1766... -> 0.18
        yield (Decimal("0.5"), 10, True, fee)
        yield (Decimal("0.5"), 10, True, Decimal("0.125").quantize(Decimal("0.01")))   # -> 0.12
    # Raw fee 0.35 rounds to 0.35; paid 0.30 is 0.05 away, so a mismatch, and no error.
    assert fill_fee_mismatch(FeeCoefficients(0, 0.07), fills())
    # Each fill: raw 0.175, paid 0.53 / 3 rounded to 0.18. Order: 0.35 against 0.36 is within tolerance.
    rounded = ((Decimal("0.5"), 10, True, (Decimal("0.53") / 3).quantize(Decimal("0.01"))) for _ in range(2))
    assert not fill_fee_mismatch(FeeCoefficients(0, 0.07), rounded)


@pytest.mark.parametrize("stamp", ["20260301T123456.123456789Z", "2026-03-01T123456.123456789Z",
                                   "20260301T123456.1234567+00:00", "2026-03-01T12:34:56,123456789Z",
                                   "2026-03-01T12:34:56.000000000Z", "2026-03-01T12:34:56.123456000Z"])
def test_fractions_longer_than_six_digits_refuse_in_basic_and_extended_form(stamp):
    with pytest.raises(UnverifiedFeeError, match="longer than six digits"):
        utc_instant(stamp)
    with pytest.raises(UnverifiedFeeError, match="longer than six digits"):
        utc_instant(stamp, require_offset=True)


def test_basic_form_with_six_digit_fraction_still_parses():
    assert utc_instant("20260301T123456.123456Z") == datetime(2026, 3, 1, 12, 34, 56, 123456, tzinfo=timezone.utc)


@pytest.mark.parametrize("fills", [array.array("B"), array.array("d", [0.5, 1, 1, 0.02]), bytes(4)])
def test_any_buffer_object_is_not_fills(fills):
    with pytest.raises(ValueError, match="invalid Kalshi fills"):
        fill_fee_mismatch(FeeCoefficients(0.0, 0.07), fills)


def test_baseline_annotations_and_docs_say_an_offset_is_required():
    import inspect
    for fn in (resolve_series_fees, validate_series_record):
        assert inspect.signature(fn).parameters["effective_from"].annotation == "datetime | str"
    assert "a date alone refuses" in resolve_series_fees.__doc__


def test_docs_say_a_series_with_a_null_multiplier_refuses_and_it_does():
    assert "fee_multiplier is null" in resolve_series_fees.__doc__
    assert "fee_multiplier" in validate_series_record.__doc__
    with pytest.raises(UnverifiedFeeError, match="invalid Kalshi fee multiplier"):
        resolve(multiplier=None)


# ---- Guard: a date-only lookup on a day a change takes effect refuses ------------------------------------
# State: the change instants (plus a documented baseline) and a lookup given as a date alone.
# Transitions: one lookup. Values: change instants at and either side of 00:00 and 23:59:59 of the day, in
#   UTC and in New York (EST and the 23-hour DST day), the previous day, and a day with no change.
# Pre: a date-only lookup is allowed only if no instant falls inside that calendar date in UTC or in
#   America/New_York. Refusal: UnverifiedFeeError naming the date and the instant.
# Post: an allowed date-only lookup returns what a 00:00 UTC lookup returns. A lookup with a time is
#   never affected. Invariant: a date-only lookup never silently straddles a change.
DAY_EDGES = [
    # (change instant, lookup date, refuses?)
    ("2026-02-28T23:59:59Z", "2026-03-01", False),     # before both days
    ("2026-03-01T00:00:00Z", "2026-03-01", True),      # UTC 00:00
    ("2026-03-01T04:59:59Z", "2026-03-01", True),      # UTC day, before the New York day
    ("2026-03-01T05:00:00Z", "2026-03-01", True),      # New York 00:00 EST
    ("2026-03-01T23:59:59Z", "2026-03-01", True),      # UTC 23:59:59
    ("2026-03-02T00:00:00Z", "2026-03-01", True),      # past the UTC day, New York 19:00
    ("2026-03-02T04:59:59Z", "2026-03-01", True),      # New York 23:59:59 EST
    ("2026-03-02T05:00:00Z", "2026-03-01", False),     # New York 00:00 the next day
    ("2026-03-01T04:59:59Z", "2026-02-28", True),      # New York 23:59:59 of the day before
    ("2026-03-01T05:00:00Z", "2026-02-28", False),
    ("2026-03-09T03:59:59Z", "2026-03-08", True),      # New York 23:59:59 EDT on the 23-hour DST day
    ("2026-03-09T04:00:00Z", "2026-03-08", False),     # New York 00:00 EDT 03-09
    ("2026-03-08T04:59:59Z", "2026-03-08", True),      # UTC day, New York 23:59:59 EST 03-07
    ("2026-03-20T12:00:00Z", "2026-03-01", False),     # a day with no change
]


@pytest.mark.parametrize("instant,day,refuses", DAY_EDGES)
@pytest.mark.parametrize("as_date", [False, True], ids=["string", "date"])
def test_date_only_lookup_refuses_on_any_change_day_in_utc_or_new_york(instant, day, refuses, as_date):
    history = [change(scheduled_ts="2026-01-01T00:00:00Z", fee_type="quadratic", fee_multiplier=1),
               change(scheduled_ts=instant, fee_type="quadratic", fee_multiplier=1)]
    lookup = date.fromisoformat(day) if as_date else day
    kwargs = dict(changes=history, effective_from="2026-12-01T00:00:00Z")
    if refuses:
        with pytest.raises(UnverifiedFeeError, match="date-only") as exc:
            resolve(as_of=lookup, **kwargs)
        assert day in str(exc.value)
    else:
        assert resolve(as_of=lookup, **kwargs) == pytest.approx((0.0, 0.07))
    # The same instant given with a time is never refused for this reason.
    assert resolve(as_of=f"{day}T00:00:00Z", **kwargs) == pytest.approx((0.0, 0.07))


def test_date_only_lookup_on_the_verifiers_change_day_refuses():
    series = {"ticker": "KXTEST", "fee_type": "quadratic", "fee_multiplier": 2}
    history = [change(scheduled_ts="2026-01-01T00:00:00Z", fee_type="quadratic", fee_multiplier=1),
               change(scheduled_ts="2026-03-01T05:00:00Z", fee_type="quadratic", fee_multiplier=2)]
    with pytest.raises(UnverifiedFeeError, match="date-only"):
        resolve_series_fees(series, history, as_of="2026-03-01", effective_from="2026-06-01T00:00:00Z")
    assert resolve_series_fees(series, history, as_of="2026-03-02",
                               effective_from="2026-06-01T00:00:00Z") == pytest.approx((0.0, 0.14))


def test_date_only_lookup_on_a_documented_baseline_day_refuses():
    kwargs = dict(effective_from="2026-03-01T15:00:00Z", documented_baseline=True)
    with pytest.raises(UnverifiedFeeError, match="date-only"):
        resolve(as_of="2026-03-01", **kwargs)
    assert resolve(as_of="2026-03-02", **kwargs) == pytest.approx((0.0, 0.07))
    # An observed baseline is not a change: its day is decided by the existing before/after rule.
    with pytest.raises(UnverifiedFeeError, match="no historical"):
        resolve(as_of="2026-03-01", effective_from="2026-03-01T15:00:00Z")


def test_known_limits_are_documented():
    import valedia_trader.data_and_fees.kalshi_series_fees as module
    for phrase in ("4e15 contracts", "9e13", "documented baseline"):
        assert phrase in module.__doc__


# ---- Guard: fill prices are 0.0001 ticks (the same table as the registry) ---------------------------------
def _float_prices():
    rows = [(1 - 0.7, "0.30"), (1 - 0.32, "0.68")]
    for c in range(1, 100):
        rows.append((c * 0.01, f"0.{c:02d}"))
        rows.append((1 - c * 0.01, f"0.{100 - c:02d}"))
    return rows


@pytest.mark.parametrize("count", [1, 100, 625, 10000])
def test_fill_check_prices_float_arithmetic_like_its_decimal_tick(count):
    # The check allows 0.0101, so pin the theoretical fee T from both sides: T +- 0.0101 passes and
    # T +- 0.0102 is a mismatch. That holds only if the check's own cent is exactly T.
    wrong = []
    for price, written in _float_prices():
        for is_taker, coef, coefficients in ((True, "0.07", FeeCoefficients(0.0, 0.07)),
                                             (False, "0.0175", FeeCoefficients(0.0175, 0.07))):
            p = Decimal(written)
            fee = (Decimal(coef) * count * p * (1 - p)).quantize(Decimal("0.01"), rounding="ROUND_CEILING")
            for paid, mismatch in ((fee + Decimal("0.0101"), False), (fee - Decimal("0.0101"), False),
                                   (fee + Decimal("0.0102"), True), (fee - Decimal("0.0102"), True)):
                if paid < 0:
                    continue
                for given in (price, p):
                    if fill_fee_mismatch(coefficients, [(given, count, is_taker, paid)]) != mismatch:
                        wrong.append((repr(given), count, is_taker, paid))
    assert wrong == []


def test_fill_check_verifiers_no_prices():
    assert not fill_fee_mismatch(FeeCoefficients(0.0, 0.07), [(1 - 0.7, 100, True, Decimal("1.4599"))])
    assert fill_fee_mismatch(FeeCoefficients(0.0, 0.07), [(1 - 0.7, 100, True, Decimal("1.4598"))])
    assert not fill_fee_mismatch(FeeCoefficients(0.0175, 0.07), [(1 - 0.32, 625, False, Decimal("2.3699"))])
    assert fill_fee_mismatch(FeeCoefficients(0.0175, 0.07), [(1 - 0.32, 625, False, Decimal("2.3698"))])


@pytest.mark.parametrize("price", [0.30000000001, Decimal("0.30005"), 0.3 + 2e-12, Decimal("0.1000000001")])
def test_fill_check_refuses_a_price_off_the_tick(price):
    with pytest.raises(ValueError, match="decimal places"):
        fill_fee_mismatch(FeeCoefficients(0.0, 0.07), [(price, 100, True, Decimal("1.47"))])


# ---- Guard: a date-only lookup at the ends of the calendar refuses, never crashes -------------------------
@pytest.mark.parametrize("as_of", [date.max, "9999-12-31", date.min, "0001-01-01"])
@pytest.mark.parametrize("history", [[], [change(scheduled_ts="2026-01-01T00:00:00Z", fee_type="quadratic",
                                                 fee_multiplier=1)]], ids=["no-change", "one-change"])
def test_date_only_lookup_at_the_ends_of_the_calendar_refuses(as_of, history):
    with pytest.raises(UnverifiedFeeError):
        resolve(as_of=as_of, changes=history, effective_from="2026-01-01T00:00:00Z")
