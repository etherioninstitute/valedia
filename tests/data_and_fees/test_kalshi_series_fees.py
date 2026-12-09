from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from valedia_trader.data_and_fees.kalshi_series_fees import (
    FeeCoefficients, UnverifiedFeeError, fill_fee_mismatch, resolve_series_fees, utc_instant, validate_series_record,
)


BASELINE = "2026-01-01"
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


def test_snapshot_agreement_is_checked_against_the_change_active_at_lookup():
    history = [change(fee_type="quadratic", fee_multiplier=1), change(scheduled_ts=LATER)]
    observed = "2026-05-01T12:00:00Z"
    assert resolve(changes=history, as_of=observed, effective_from=observed) == pytest.approx((0, 0.07))
    with pytest.raises(UnverifiedFeeError, match="disagreement"):
        resolve(changes=history, as_of=LATER, effective_from=observed)


def test_documented_baseline_supersedes_older_history_from_its_effective_time():
    changes = [change()]
    for when, expected in ((CHANGE, (0.035, 0.14)), (LATER, (0, 0.07)), ("2026-06-02", (0, 0.07))):
        assert resolve(changes=changes, as_of=when, effective_from=LATER,
                       documented_baseline=True) == pytest.approx(expected)


def test_resolver_accepts_python_dates():
    assert resolve(as_of=date(2026, 6, 1), effective_from=date(2026, 1, 1)) == pytest.approx((0.0, 0.07))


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
    assert resolve(changes=[change(fee_multiplier=1)], as_of=CHANGE, documented_baseline=documented,
                   **snapshot) == pytest.approx((0.0175, 0.07))
    with pytest.raises(UnverifiedFeeError, match=reason):
        resolve(changes=[row], as_of=CHANGE, documented_baseline=documented, **snapshot)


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


@pytest.mark.parametrize("paid", [0.0001, 0.01, -0.0001])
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
# Pre: let P be the latest change with t <= B. A lookup may price only if not (S != P's schedule and
#   W >= t_P and (not D or t_P == B)). Refusal is UnverifiedFeeError naming both schedules.
# Post: when it prices, W < B gives the active change (or refuses with none); W >= B gives S when no
#   change is active or (D) the active change is older than B, else the active change, which must equal S
#   unless D.
# Invariants: no lookup returns a schedule history and snapshot contradict on; a returned schedule is
#   always the snapshot or a recorded change.
# Liveness: dates before P keep pricing from earlier history; refusals never spread before t_P.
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
    if in_force is not None and sched[in_force] != SNAP and w >= in_force and (not documented or in_force == b):
        return REFUSE
    active = max((t for t in times if t <= w), default=None)
    if w < b:
        return sched[active] if active is not None else REFUSE
    if active is None or (documented and active < b):
        return SNAP
    if documented:
        return sched[active]
    return SNAP if sched[active] == SNAP else REFUSE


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
        with pytest.raises(UnverifiedFeeError, match="no historical|disagreement"):
            resolve(changes=rows, as_of=when, effective_from=S_BASE, documented_baseline=documented)
    else:
        assert resolve(changes=rows, as_of=when, effective_from=S_BASE,
                       documented_baseline=documented) == pytest.approx(expected)


def test_history_contradicting_an_observed_snapshot_refuses_dates_before_the_observation():
    history = [change(scheduled_ts="2026-03-01T00:00:00Z", fee_type="quadratic", fee_multiplier=1)]
    snapshot = dict(fee_type="quadratic_with_combo_maker_fees", multiplier=2)
    for when in ("2026-03-01T00:00:00Z", "2026-05-01", "2026-06-01T14:59:59Z", "2026-06-01T15:00:00Z"):
        with pytest.raises(UnverifiedFeeError, match="disagreement") as exc:
            resolve(changes=history, as_of=when, effective_from="2026-06-01T15:00:00Z", **snapshot)
        assert "snapshot (fee_type='quadratic_with_combo_maker_fees', fee_multiplier=2)" in str(exc.value)
        assert "change at 2026-03-01T00:00:00+00:00 (fee_type='quadratic', fee_multiplier=1)" in str(exc.value)
    with pytest.raises(UnverifiedFeeError, match="no historical"):
        resolve(changes=history, as_of="2026-02-28T23:59:59Z", effective_from="2026-06-01T15:00:00Z", **snapshot)


def test_only_the_change_in_force_at_the_observation_is_compared_with_the_snapshot():
    history = [change(scheduled_ts=EARLY, fee_type="quadratic_with_maker_fees", fee_multiplier=1),
               change(scheduled_ts=MID, fee_type="quadratic", fee_multiplier=1)]
    assert resolve(changes=history, as_of="2026-02-15", effective_from=S_BASE) == pytest.approx((0.0175, 0.07))
    assert resolve(changes=history, as_of="2026-04-01", effective_from=S_BASE) == pytest.approx(SNAP)


@pytest.mark.parametrize("documented", [False, True])
def test_disagreeing_change_at_the_exact_baseline_refuses_from_the_baseline_on(documented):
    history = [change(scheduled_ts=EARLY, fee_type="quadratic", fee_multiplier=1),
               change(scheduled_ts=S_BASE, fee_type="quadratic_with_combo_maker_fees", fee_multiplier=2)]
    for when in (S_BASE, "2026-07-01"):
        with pytest.raises(UnverifiedFeeError, match="disagreement") as exc:
            resolve(changes=history, as_of=when, effective_from="2026-06-01", documented_baseline=documented)
        assert "snapshot (fee_type='quadratic', fee_multiplier=1)" in str(exc.value)
        assert "(fee_type='quadratic_with_combo_maker_fees', fee_multiplier=2)" in str(exc.value)
    assert resolve(changes=history, as_of="2026-05-31T23:59:59Z", effective_from="2026-06-01",
                   documented_baseline=documented) == pytest.approx(SNAP)


def test_documented_baseline_accepts_an_agreeing_change_at_the_exact_baseline():
    history = [change(scheduled_ts=S_BASE, fee_type="quadratic", fee_multiplier=1)]
    assert resolve(changes=history, as_of="2026-07-01", effective_from="2026-06-01",
                   documented_baseline=True) == pytest.approx(SNAP)


def test_unverifiable_change_in_force_at_the_observation_refuses_only_from_that_change():
    history = [change(scheduled_ts=EARLY, fee_type="quadratic", fee_multiplier=1),
               change(scheduled_ts=MID, fee_type="quadratic", fee_multiplier=None)]
    assert resolve(changes=history, as_of="2026-02-15", effective_from=S_BASE) == pytest.approx(SNAP)
    with pytest.raises(UnverifiedFeeError, match="invalid Kalshi fee multiplier"):
        resolve(changes=history, as_of="2026-04-01", effective_from=S_BASE)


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
])
def test_validate_series_record_refuses_each_time_independent_defect(series, changes, effective_from, reason):
    with pytest.raises(UnverifiedFeeError, match=reason):
        validate_series_record(series, changes, effective_from=effective_from)
