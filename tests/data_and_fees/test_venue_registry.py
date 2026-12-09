import math
from datetime import date, datetime, timedelta, timezone

from decimal import Decimal
from types import MappingProxyType

import numpy as np
import pandas as pd
import pytest

from valedia_trader.data_and_fees.venue_registry import (REFRESH_PLAN, SEED_FEES, UnverifiedFeeError,
                                                         VenueRegistry)
from valedia_trader.data_and_fees import venue_registry


@pytest.fixture()
def reg():
    r = VenueRegistry()
    yield r
    r.close()


def test_every_venue_class_is_registered(reg):
    for venue in ("alpaca", "interactive_brokers", "tradier", "binance", "coinbase", "bybit", "hyperliquid",
                  "okx", "kraken", "polymarket", "kalshi", "the_odds_api"):
        assert venue in reg.venues()
    assert set(REFRESH_PLAN) <= set(reg.venues())


def test_every_seed_row_names_its_source():
    for row in SEED_FEES:
        assert row[7] and (row[10] is False or row[7].startswith("src/"))


# Expected values below are computed by hand from the legacy constants named in each comment.
def test_seeded_fees_reproduce_the_legacy_numbers(reg):
    # src/fee_engine.py STATIC_FEES['kraken']: maker 0.0016, taker 0.0026
    assert reg.fee_for("kraken", "spot", "taker", notional=10_000).total == pytest.approx(26.0)
    assert reg.fee_for("kraken", "spot", "maker", notional=10_000).bps == pytest.approx(16.0)
    # STATIC_FEES['coinbase']: taker 0.006 plus spread 0.005 -> 110 bps all-in
    cb = reg.fee_for("coinbase", "spot", "taker", notional=1_000)
    assert (cb.commission, cb.extra, cb.total) == pytest.approx((6.0, 5.0, 11.0))
    # STATIC_FEES['alpaca']: stocks commission 0, options 0.65 per contract
    assert reg.fee_for("alpaca", "equity", "taker", notional=50_000).total == 0.0
    assert reg.fee_for("alpaca", "option", "taker", quantity=10).total == pytest.approx(6.5)
    # STATIC_FEES['polymarket']: zero trading fee, 0.01 gas
    assert reg.fee_for("polymarket", "event_contract", "taker", notional=500).total == pytest.approx(0.01)
    # STATIC_FEES['defi_uniswap']: swap 0.003 plus 0.50 gas
    assert reg.fee_for("defi_uniswap", "swap", "taker", notional=1_000).total == pytest.approx(3.5)


def test_kalshi_quadratic_fee_rounds_up_to_the_cent(reg):
    # src/kalshi_fee_map.py: taker round_up(0.07 * C * P * (1 - P)), maker coefficient 0.0175
    reg.register_kalshi_series({"ticker": "MAKER", "fee_type": "quadratic_with_maker_fees"}, [],
                               effective_from="2026-01-01")
    taker = reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.50, series_ticker="MAKER")
    assert taker.total == pytest.approx(1.75)                       # 0.07 * 100 * 0.25
    assert reg.fee_for("kalshi", "event_contract", "maker", quantity=100, price=0.50,
                       series_ticker="MAKER").total == pytest.approx(0.44)
    assert reg.fee_for("kalshi", "event_contract", "taker", quantity=3, price=0.10,
                       series_ticker="MAKER").total == pytest.approx(0.02)
    assert taker.bps == pytest.approx(1.75 / 50 * 1e4)
    with pytest.raises(ValueError):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=10, price=1.0, series_ticker="MAKER")
    reg.register_kalshi_series({"ticker": "HUGE", "fee_type": "quadratic", "fee_multiplier": 1e308}, [],
                               effective_from="2026-01-01")
    with pytest.raises(ValueError, match="finite fee"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=1e300, price=0.5, series_ticker="HUGE")


def test_kalshi_fee_at_three_times_the_maker_rate_has_no_float_noise(reg):
    reg.register_kalshi_series({"ticker": "M3", "fee_type": "quadratic_with_maker_fees", "fee_multiplier": 3}, [],
                               effective_from="2026-01-01")
    fee = reg.fee_for("kalshi", "event_contract", "maker", quantity=400, price=0.5, series_ticker="M3")
    assert fee.commission == 5.25                                   # 0.0525 x 400 x 0.25


# Guard: Kalshi contract counts.
# State: quantity passed to fee_for. Transitions: one lookup. Values: None, bool, str, Decimal, object, 0,
#   negative, fraction, nan, inf, huge int, whole int/float/numpy.
# Pre: quantity is an int or float (not bool); for Kalshi a whole number above zero. Refusal: ValueError.
# Post: an accepted count prices as the exact ceiling to the cent of rate x count x P(1-P).
# Invariant: no TypeError escapes.
@pytest.mark.parametrize("quantity", [None, True, False, "10", Decimal("10"), object(), 0, -1, 0.5, 10.25,
                                      math.nan, math.inf, 10**400, np.bool_(True)])
def test_kalshi_refuses_non_numeric_bool_and_non_whole_contract_counts(reg, quantity):
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [], effective_from="2026-01-01")
    with pytest.raises(ValueError):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=quantity, price=0.5, series_ticker="A")


@pytest.mark.parametrize("quantity", [100, 100.0, np.int64(100), np.float64(100.0)])
def test_kalshi_accepts_whole_contract_counts_of_any_real_type(reg, quantity):
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [], effective_from="2026-01-01")
    assert reg.fee_for("kalshi", "event_contract", "taker", quantity=quantity, price=0.5,
                       series_ticker="A").total == pytest.approx(1.75)


# Guard: the Kalshi fee amount is exact.
# State: rate (exact decimal coefficient), whole count, price. Transitions: one lookup. Values: 14 counts
#   from 1 to 123456789 (both sides of 5000) x every cent price 0.01-0.99, taker 0.07 and maker 0.0525.
# Pre: as the count and price guards. Post: commission == ceil_to_cent(Decimal(coef) x count x P x (1 - P)),
#   with P the decimal written. Invariant: no float rounding, and no allowance, sits between the inputs and
#   the one ceiling. Liveness: n/a (pure lookup).
GRID_COUNTS = (1, 2, 3, 7, 10, 99, 100, 1000, 4999, 5000, 10000, 123457, 10_000_000, 123_456_789)


def _exact_kalshi_fee(coef, count, price):
    p = Decimal(price)
    return float((Decimal(coef) * count * p * (1 - p)).quantize(Decimal("0.01"), rounding="ROUND_CEILING"))


@pytest.mark.parametrize("count", GRID_COUNTS)
def test_kalshi_fee_is_the_exact_cent_ceiling_over_the_whole_grid(reg, count):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01")
    reg.register_kalshi_series({"ticker": "M3", "fee_type": "quadratic_with_maker_fees", "fee_multiplier": 3}, [],
                               effective_from="2026-01-01")
    wrong = []
    for cents in range(1, 100):
        price = f"0.{cents:02d}"
        for ticker, liquidity, coef in (("Q", "taker", "0.07"), ("M3", "maker", "0.0525")):
            got = reg.fee_for("kalshi", "event_contract", liquidity, quantity=count, price=float(price),
                              series_ticker=ticker).commission
            if got != _exact_kalshi_fee(coef, count, price):
                wrong.append((ticker, price, got, _exact_kalshi_fee(coef, count, price)))
    assert wrong == []


@pytest.mark.parametrize("count,price,expected", [(10000, 0.10, 63.00), (5000, 0.10, 31.50), (5000, 0.33, 77.39)])
def test_kalshi_fee_at_large_sizes_is_not_a_cent_high(reg, count, price, expected):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01")
    fee = reg.fee_for("kalshi", "event_contract", "taker", quantity=count, price=price, series_ticker="Q")
    assert (fee.commission, fee.total) == (expected, expected)


# Guard: the Kalshi price.
# State: price passed to fee_for. Transitions: one lookup. Values: None, bool, numpy bool, str, list, object,
#   nan, inf, Decimal nan/inf, 0, 1, negative, above 1, and valid float/Decimal/numpy prices.
# Pre: a real (int, float, numpy) or Decimal price, finite, strictly between 0 and 1. Refusal: ValueError.
# Post: a Decimal price prices exactly like the same float price. Invariant: no TypeError escapes.
@pytest.mark.parametrize("price", [None, True, np.bool_(True), "0.5", [0.5], object(), math.nan, math.inf, -math.inf,
                                   Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), 0, 1, 0.0, 1.0, -0.5, 1.5,
                                   Decimal("0"), Decimal("1"), Decimal("-0.5")])
def test_kalshi_refuses_non_real_bool_non_finite_or_out_of_range_price(reg, price):
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [], effective_from="2026-01-01")
    with pytest.raises(ValueError, match="price"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=price, series_ticker="A")


@pytest.mark.parametrize("price", [0.5, Decimal("0.5"), Decimal("0.50"), np.float64(0.5)])
def test_kalshi_accepts_finite_in_range_price_of_any_real_or_decimal_type(reg, price):
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [], effective_from="2026-01-01")
    fee = reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=price, series_ticker="A")
    assert (fee.commission, fee.bps) == (1.75, pytest.approx(1.75 / 50 * 1e4))


def test_kalshi_decimal_price_uses_its_exact_value(reg):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01")
    fee = reg.fee_for("kalshi", "event_contract", "taker", quantity=10000, price=Decimal("0.1000000001"),
                      series_ticker="Q")
    assert fee.commission == 63.01                                  # 63.000000056 rounds up


@pytest.mark.parametrize("quantity", [None, True, "10", Decimal("10"), object()])
def test_per_contract_fee_refuses_bool_and_non_numeric_quantity_with_value_error(reg, quantity):
    with pytest.raises(ValueError, match="non-negative quantity"):
        reg.fee_for("alpaca", "option", "taker", quantity=quantity)


def test_kalshi_fees_use_series_and_trade_date_for_both_legs(reg):
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [
        {"series_ticker": "A", "scheduled_ts": "2026-06-01T12:00:00Z",
         "fee_type": "quadratic_with_combo_maker_fees", "fee_multiplier": 2},
    ], effective_from="2026-01-01")
    reg.register_kalshi_series({"ticker": "B", "fee_type": "quadratic"}, [], effective_from="2026-01-01")

    def trip(ticker, as_of):
        return reg.round_trip_cost_bps("kalshi", "event_contract", 50, quantity=100, price=0.5,
                                       liquidity_in="maker", as_of=as_of, series_ticker=ticker)

    assert trip("A", "2026-06-01") == pytest.approx(350)      # date-only means midnight UTC
    assert trip("A", "2026-06-01T12:00:00Z") == pytest.approx(1050)
    assert trip("B", "2026-06-01T12:00:00Z") == pytest.approx(350)
    with pytest.raises(UnverifiedFeeError, match="no historical"):
        trip("A", "2025-12-31")
    with pytest.raises(UnverifiedFeeError, match="no Kalshi fee schedule"):
        trip("UNKNOWN", "2026-06-01")
    with pytest.raises(UnverifiedFeeError, match="no Kalshi fee schedule"):
        reg.fee_for("kalshi", "wrong_product", "maker", quantity=100, price=0.5, series_ticker="A")


@pytest.mark.parametrize("ticker", [None, "KXCPI", [], ""])
def test_kalshi_cannot_use_old_persisted_venue_wide_row(reg, ticker):
    reg._db.execute("""
        INSERT INTO fees VALUES ('kalshi', 'event_contract', 'kalshi_quadratic',
            0.0175, 0.07, 0.0, 0.0, 1.0, '2026-01-01', '2026-01-01', 'old seed', NULL, '2026-01-01', true)
    """)
    with pytest.raises(UnverifiedFeeError, match="no Kalshi fee schedule"):
        reg.fee_for("kalshi", "event_contract", "maker", quantity=100, price=0.5, series_ticker=ticker)
    assert "kalshi" not in set(reg.stale_fees(10, today="2026-11-10")["venue"])


def test_kalshi_does_not_accept_generic_fee_writes(reg):
    with pytest.raises(ValueError, match="Kalshi fees require"):
        reg.upsert_fee("kalshi", "event_contract", "kalshi_quadratic", 0.0175, 0.07,
                       effective_from="2026-01-01", source="old seed", as_of="2026-01-01", verified=True)


def test_unverified_report_ignores_legacy_kalshi_rows(reg):
    reg._db.execute("""
        INSERT INTO fees VALUES ('kalshi', 'event_contract', 'kalshi_quadratic',
            NULL, NULL, 0.0, 0.0, 1.0, '2026-01-01', '2026-01-01', 'old seed', NULL, '2026-01-01', false)
    """)
    assert ("kalshi", "event_contract") not in reg.unverified()


def test_kalshi_load_keeps_history_and_checks_snapshot_from_observation(reg):
    history = [{"series_ticker": "A", "scheduled_ts": "2026-06-01T12:00:00Z",
                "fee_type": "quadratic", "fee_multiplier": 0.5}]
    series = {"ticker": "A", "fee_type": "quadratic"}
    reg.load_kalshi_series(series, history, observed_at="2026-06-03T15:00:00Z")
    # The x0.5 change in force at the observation contradicts the x1 snapshot: an unrecorded change lies
    # between them, so nothing from the change on can be priced, not even dates before the observation.
    for when in ("2026-06-01T12:00:00Z", "2026-06-02", "2026-06-03T15:00:00Z"):
        with pytest.raises(UnverifiedFeeError, match="disagreement"):
            reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5, as_of=when, series_ticker="A")
    with pytest.raises(UnverifiedFeeError, match="no historical"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5,
                    as_of="2026-05-31", series_ticker="A")
    reg.load_kalshi_series(series | {"fee_multiplier": 0.5}, history, observed_at="2026-06-03T15:00:00Z")
    for when in ("2026-06-02", "2026-06-04"):
        assert reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5,
                           as_of=when, series_ticker="A").total == pytest.approx(0.88)


def test_kalshi_history_contradicting_a_later_snapshot_refuses_earlier_dates(reg):
    history = [{"series_ticker": "A", "scheduled_ts": "2026-03-01T00:00:00Z", "fee_type": "quadratic",
                "fee_multiplier": 1}]
    reg.load_kalshi_series({"ticker": "A", "fee_type": "quadratic_with_combo_maker_fees", "fee_multiplier": 2},
                           history, observed_at="2026-06-01T15:00:00Z")
    with pytest.raises(UnverifiedFeeError, match="disagreement"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5, as_of="2026-05-01",
                    series_ticker="A")


def test_kalshi_documented_baseline_refuses_a_disagreeing_change_at_the_same_instant(reg):
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [
        {"series_ticker": "A", "scheduled_ts": "2026-06-01T00:00:00Z",
         "fee_type": "quadratic_with_combo_maker_fees", "fee_multiplier": 2},
    ], effective_from="2026-06-01")
    with pytest.raises(UnverifiedFeeError, match="disagreement") as exc:
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5, as_of="2026-07-01",
                    series_ticker="A")
    assert "fee_type='quadratic'" in str(exc.value)
    assert "fee_type='quadratic_with_combo_maker_fees'" in str(exc.value)


@pytest.mark.parametrize("as_of", [date(2026, 6, 1), "2026-06-01"])
def test_kalshi_same_day_date_only_cannot_see_snapshot_observed_after_midnight(reg, as_of):
    series = {"ticker": "A", "fee_type": "quadratic"}
    reg.load_kalshi_series(series, [], observed_at="2026-06-01T15:00:00Z")
    kwargs = dict(quantity=100, price=0.5, series_ticker="A")
    with pytest.raises(UnverifiedFeeError, match="no historical"):
        reg.fee_for("kalshi", "event_contract", "taker", as_of=as_of, **kwargs)
    fee = reg.fee_for("kalshi", "event_contract", "taker", as_of="2026-06-01T22:00:00-05:00", **kwargs)
    assert fee.total == pytest.approx(1.75)
    assert fee.as_of == date(2026, 6, 2)


@pytest.mark.parametrize("fields,total", [({}, 1.75), ({"fee_multiplier": None}, None),
                                          ({"fee_multiplier": "broken"}, None), ({"fee_multiplier": True}, None)])
def test_kalshi_load_distinguishes_omitted_multiplier_from_invalid_values(reg, fields, total):
    kwargs = dict(quantity=100, price=0.5, series_ticker="A")
    if total is None:
        with pytest.raises(UnverifiedFeeError, match="invalid Kalshi fee multiplier"):
            reg.load_kalshi_series({"ticker": "A", "fee_type": "quadratic"} | fields, [], observed_at="2026-01-01")
        with pytest.raises(UnverifiedFeeError, match="no Kalshi fee schedule"):
            reg.fee_for("kalshi", "event_contract", "taker", **kwargs)
    else:
        reg.load_kalshi_series({"ticker": "A", "fee_type": "quadratic"} | fields, [], observed_at="2026-01-01")
        assert reg.fee_for("kalshi", "event_contract", "taker", **kwargs).total == pytest.approx(total)


# Guard: storing a Kalshi record.
# State: ticker -> stored (series, changes, baseline, documented) copy.
# Transitions: register/load with a good or bad snapshot, history or baseline; values: each defect
#   validate_series_record refuses, for an already-stored ticker and for a new one.
# Pre: the record passes validate_series_record. Refusal: the error propagates and the ticker is removed.
# Post: success stores a deep copy; failure leaves no entry for that ticker; other tickers are unchanged.
# Invariants: every stored entry passed validation; a failed refresh never leaves the older schedule.
# Liveness: a later valid refresh stores the ticker again.
@pytest.mark.parametrize("load", [True, False], ids=["load", "register"])
@pytest.mark.parametrize("series,history,baseline,reason", [
    ({"ticker": "A", "fee_type": "quadratic"}, None, "2026-01-01", "history"),
    ({"ticker": "A", "fee_type": "quadratic"}, {}, "2026-01-01", "history"),
    ({"ticker": "A", "fee_type": "quadratic"}, [None], "2026-01-01", "fee change"),
    ({"ticker": "A", "fee_type": "quadratic"}, [{"series_ticker": "A", "scheduled_ts": "2026-03-01",
                                                 "fee_type": "quadratic", "fee_multiplier": 1}],
     "2026-01-01", "UTC offset"),
    ({"ticker": "A", "fee_type": "flat"}, [], "2026-01-01", "unrecognized"),
    ({"ticker": "A", "fee_type": "quadratic", "fee_multiplier": 0}, [], "2026-01-01", "multiplier"),
    ({"ticker": "A", "fee_type": "quadratic"}, [], "2026-01-01T00:00:00", "timestamp"),
    ({"ticker": "A", "fee_type": "quadratic"}, [], None, "timestamp"),
    (MappingProxyType({"ticker": "A", "fee_type": "flat"}), [], "2026-01-01", "unrecognized"),
])
def test_failed_kalshi_refresh_removes_the_earlier_schedule(reg, load, series, history, baseline, reason):
    good = {"ticker": "A", "fee_type": "quadratic"}
    reg.register_kalshi_series(good, [], effective_from="2026-01-01")
    reg.register_kalshi_series(good | {"ticker": "B"}, [], effective_from="2026-01-01")
    store = reg.load_kalshi_series if load else reg.register_kalshi_series
    with pytest.raises(UnverifiedFeeError, match=reason):
        if load:
            store(series, history, observed_at=baseline)
        else:
            store(series, history, effective_from=baseline)
    kwargs = dict(quantity=100, price=0.5, as_of="2026-02-01")
    with pytest.raises(UnverifiedFeeError, match="no Kalshi fee schedule"):
        reg.fee_for("kalshi", "event_contract", "taker", series_ticker="A", **kwargs)
    assert reg.fee_for("kalshi", "event_contract", "taker", series_ticker="B", **kwargs).total == pytest.approx(1.75)
    reg.load_kalshi_series(good, [], observed_at="2026-01-01")
    assert reg.fee_for("kalshi", "event_contract", "taker", series_ticker="A", **kwargs).total == pytest.approx(1.75)


# An unhashable ticker must be refused before any lookup by ticker: without the store's ticker check the
# cleanup would raise TypeError instead of UnverifiedFeeError.
@pytest.mark.parametrize("series", [None, 123, {}, {"ticker": None}, {"ticker": ""}, {"ticker": " "}, {"ticker": 123},
                                    {"ticker": ["A"]}, {"ticker": {"A": 1}}, MappingProxyType({"ticker": ["A"]}),
                                    MappingProxyType({})])
def test_kalshi_load_and_registration_require_a_series_mapping_and_string_ticker(reg, series):
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [], effective_from="2026-01-01")
    with pytest.raises(UnverifiedFeeError, match="missing Kalshi series ticker"):
        reg.load_kalshi_series(series, [], observed_at="2026-01-01")
    with pytest.raises(UnverifiedFeeError, match="missing Kalshi series ticker"):
        reg.register_kalshi_series(series, [], effective_from="2026-01-01")
    assert reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5,
                       series_ticker="A").total == pytest.approx(1.75)


def test_kalshi_load_accepts_read_only_mappings_and_stores_a_copy(reg):
    series = {"ticker": "R", "fee_type": "quadratic"}
    change = {"series_ticker": "R", "scheduled_ts": "2026-06-01T00:00:00Z", "fee_type": "quadratic",
              "fee_multiplier": 2}
    reg.register_kalshi_series(MappingProxyType(series), [MappingProxyType(change)], effective_from="2026-01-01")
    series["fee_type"], change["fee_multiplier"] = "flat", 0
    kwargs = dict(quantity=100, price=0.5, series_ticker="R")
    assert reg.fee_for("kalshi", "event_contract", "taker", as_of="2026-02-01", **kwargs).total == 1.75
    assert reg.fee_for("kalshi", "event_contract", "taker", as_of="2026-07-01", **kwargs).total == 3.50


def test_failed_read_only_mapping_refresh_drops_the_old_schedule(reg):
    reg.load_kalshi_series({"ticker": "R", "fee_type": "quadratic"}, [], observed_at="2026-01-01")
    with pytest.raises(UnverifiedFeeError, match="unrecognized"):
        reg.load_kalshi_series(MappingProxyType({"ticker": "R", "fee_type": "flat"}), [], observed_at="2026-01-01")
    with pytest.raises(UnverifiedFeeError, match="no Kalshi fee schedule"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5, series_ticker="R")


def test_registered_kalshi_series_cannot_bypass_unknown_venue():
    unseeded = VenueRegistry(seed=False)
    try:
        unseeded.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [], effective_from="2026-01-01")
        with pytest.raises(KeyError, match="unknown venue 'kalshi'"):
            unseeded.fee_for("kalshi", "event_contract", "taker", quantity=10, price=0.5, series_ticker="A")
    finally:
        unseeded.close()


def test_kalshi_round_trip_uses_one_lookup_instant(reg, monkeypatch):
    before = datetime(2026, 6, 1, 11, 59, 59, tzinfo=timezone.utc)
    after = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
    calls = iter((before, after))

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return next(calls)

    monkeypatch.setattr(venue_registry, "datetime", Clock)
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [
        {"series_ticker": "A", "scheduled_ts": "2026-06-01T12:00:00Z", "fee_type": "quadratic", "fee_multiplier": 2},
    ], effective_from="2026-01-01")
    assert reg.round_trip_cost_bps("kalshi", "event_contract", 50, quantity=100, price=0.5,
                                   series_ticker="A") == pytest.approx(700)


def test_kalshi_registration_copies_the_supplied_history(reg):
    series = {"ticker": "A", "fee_type": "quadratic"}
    changes = [{"series_ticker": "A", "scheduled_ts": "2026-06-01T12:00:00Z",
                "fee_type": "quadratic", "fee_multiplier": 1}]
    reg.register_kalshi_series(series, changes, effective_from="2026-01-01")
    series["fee_type"] = "flat"
    changes[0]["fee_type"] = "flat"
    for date in ("2026-03-01", "2026-07-01"):
        assert reg.fee_for("kalshi", "event_contract", "maker", quantity=100, price=0.5,
                           as_of=date, series_ticker="A").total == 0.0


def test_unknown_fees_fail_closed(reg):
    for venue, product in (("binance", "spot"), ("interactive_brokers", "equity"), ("hyperliquid", "perp"),
                           ("the_odds_api", "sportsbook_bet"), ("alpaca", "equity_regulatory")):
        with pytest.raises(UnverifiedFeeError):
            reg.fee_for(venue, product, "taker", notional=1_000)
    with pytest.raises(UnverifiedFeeError):
        reg.fee_for("kraken", "options", "taker", notional=1_000)   # product with no row at all
    with pytest.raises(KeyError):
        reg.fee_for("nowhere", "spot", "taker", notional=1_000)
    assert ("binance", "spot") in reg.unverified() and ("kraken", "spot") not in reg.unverified()
    with pytest.raises(ValueError):
        reg.upsert_fee("binance", "spot", "bps", None, None, effective_from="2026-01-01", source="x",
                       as_of="2026-01-01", verified=True)


def test_fee_lookups_are_point_in_time(reg):
    reg.upsert_fee("binance", "spot", "bps", 10.0, 10.0, effective_from="2026-06-01", known_at="2026-05-20",
                   source="test fixture", as_of="2026-05-20", verified=True)
    reg.upsert_fee("binance", "spot", "bps", 7.5, 7.5, effective_from="2026-09-01", known_at="2026-08-15",
                   source="test fixture", as_of="2026-08-15", verified=True)
    assert reg.fee_for("binance", "spot", "taker", notional=10_000, as_of="2026-07-01").total == pytest.approx(10.0)
    assert reg.fee_for("binance", "spot", "taker", notional=10_000, as_of="2026-09-02").total == pytest.approx(7.5)
    assert reg.fee_for("binance", "spot", "taker", notional=10_000, as_of="2026-08-31").total == pytest.approx(10.0)
    with pytest.raises(UnverifiedFeeError):                         # before the first verified row took effect
        reg.fee_for("binance", "spot", "taker", notional=10_000, as_of="2026-05-31")
    assert reg.round_trip_cost_bps("binance", "spot", 10_000, as_of="2026-10-01") == pytest.approx(15.0)
    # a correction to the 2026-03-13 schedule, learned on 2026-10-01, must not leak into earlier as-of queries
    reg.upsert_fee("kraken", "spot", "bps", 1.0, 1.0, effective_from="2026-03-13", known_at="2026-10-01",
                   source="test fixture", as_of="2026-10-01", verified=True)
    assert reg.fee_for("kraken", "spot", "taker", notional=10_000, as_of="2026-09-01").total == pytest.approx(26.0)
    assert reg.fee_for("kraken", "spot", "taker", notional=10_000, as_of="2026-10-02").total == pytest.approx(1.0)


def test_staleness_report(reg):
    stale = reg.stale_fees(90, today="2026-11-10")
    assert {"kraken", "coinbase", "alpaca"} <= set(stale["venue"])
    assert "kalshi" not in set(stale["venue"])
    assert reg.stale_fees(100_000, today="2026-11-10").empty


def test_funding_is_never_assumed(reg):
    with pytest.raises(UnverifiedFeeError):
        reg.funding_cost("hyperliquid", "BTC", 10_000, 8)
    reg.record_funding("hyperliquid", "BTC", 1.0, 0.0000125, "2026-11-01 00:00", "test fixture")
    reg.record_funding("hyperliquid", "BTC", 1.0, -0.00002, "2026-11-02 00:00", "test fixture")
    assert reg.funding_cost("hyperliquid", "BTC", 10_000, 8, as_of="2026-11-01 12:00") == pytest.approx(1.0)
    assert reg.funding_cost("hyperliquid", "BTC", 10_000, 8, as_of="2026-11-03") == pytest.approx(-1.6)
    with pytest.raises(UnverifiedFeeError):
        reg.funding_cost("hyperliquid", "BTC", 10_000, 8, as_of="2026-10-31")


def test_nyse_sessions_holidays_and_early_closes(reg):
    assert reg.is_open("alpaca", "2026-11-10 15:00")                 # Tuesday 10:00 New York
    assert not reg.is_open("alpaca", "2026-11-10 22:30")             # after the 16:00 close
    assert not reg.is_open("alpaca", "2026-11-26 16:00")             # Thanksgiving
    assert not reg.is_open("alpaca", "2026-11-14 16:00")             # Saturday
    assert reg.next_close("alpaca", "2026-11-10 15:00") == pd.Timestamp("2026-11-10 21:00", tz="UTC")
    # Day after Thanksgiving closes at 13:00 New York (18:00 UTC)
    assert reg.next_close("alpaca", "2026-11-27 15:00") == pd.Timestamp("2026-11-27 18:00", tz="UTC")
    assert reg.time_to_close("alpaca", "2026-11-10 20:45") == timedelta(minutes=15)
    assert reg.next_close("alpaca", "2026-11-14 16:00") == pd.Timestamp("2026-11-16 21:00", tz="UTC")


def test_pre_close_flatten_rule(reg):
    assert reg.pre_close_action("alpaca", "2026-11-10 20:50").must_flatten
    calm = reg.pre_close_action("alpaca", "2026-11-10 18:00")
    assert not calm.must_flatten and calm.minutes_to_close == pytest.approx(180)
    assert reg.pre_close_action("alpaca", "2026-11-27 17:50").must_flatten        # early close
    assert not reg.pre_close_action("alpaca", "2026-11-14 16:00").must_flatten    # closed: nothing to do
    assert not reg.pre_close_action("kraken", "2026-11-10 20:50").must_flatten    # 24x7, nothing scheduled
    game = reg.pre_close_action("kalshi", "2026-11-10 20:50", market_close="2026-11-10 21:00")
    assert game.must_flatten and game.minutes_to_close == pytest.approx(10)


def test_crypto_maintenance_windows(reg):
    assert reg.is_open("binance", "2026-11-12 02:30") and reg.next_close("binance", "2026-11-12 02:30") is None
    reg.add_maintenance("binance", "2026-11-12 03:00", "2026-11-12 05:00", "scheduled upgrade")
    assert reg.next_close("binance", "2026-11-12 02:30") == pd.Timestamp("2026-11-12 03:00", tz="UTC")
    assert reg.pre_close_action("binance", "2026-11-12 02:50").must_flatten
    assert not reg.is_open("binance", "2026-11-12 04:00")
    assert reg.is_open("binance", "2026-11-12 05:00")
    with pytest.raises(ValueError):
        reg.add_maintenance("binance", "2026-11-12 05:00", "2026-11-12 03:00", "backwards")


def test_registry_persists_to_disk(tmp_path):
    path = str(tmp_path / "venues.duckdb")
    first = VenueRegistry(path)
    first.upsert_fee("okx", "spot", "bps", 8.0, 10.0, effective_from="2026-01-01", known_at="2026-01-01",
                     source="test fixture", as_of="2026-01-01", verified=True)
    first.close()
    again = VenueRegistry(path)
    assert again.fee_for("okx", "spot", "maker", notional=10_000, as_of="2026-02-01").total == pytest.approx(8.0)
    assert math.isclose(again.fee_for("kraken", "spot", "taker", notional=10_000).total, 26.0)
    again.close()
