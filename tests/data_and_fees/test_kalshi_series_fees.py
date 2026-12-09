from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from valedia_trader.data_and_fees.kalshi_series_fees import (
    FeeCoefficients, UnverifiedFeeError, fill_fee_mismatch, resolve_series_fees, utc_instant,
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


def test_snapshot_cannot_price_earlier_dates_but_history_can():
    with pytest.raises(UnverifiedFeeError, match="no historical"):
        resolve(changes=[change()], as_of="2026-02-01", effective_from=LATER)
    assert resolve(changes=[change()], as_of=CHANGE, effective_from=LATER) == pytest.approx((0.035, 0.14))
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
    assert "active change (fee_type='quadratic_with_maker_fees', fee_multiplier=2)" in message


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


@pytest.mark.parametrize("key", ["fee_type", "fee_multiplier"])
def test_incomplete_change_does_not_inherit_a_fee_field(key):
    row = change()
    del row[key]
    with pytest.raises(UnverifiedFeeError):
        resolve(changes=[row], as_of=CHANGE)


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
    fills = [(0.5, Decimal("400000.000000000004"), True, Decimal("100000.0201"))]
    assert not fill_fee_mismatch(FeeCoefficients(0, 1), fills)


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
