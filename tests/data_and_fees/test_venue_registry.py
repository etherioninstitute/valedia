import decimal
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
                               effective_from="2026-01-01T00:00:00Z")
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
                               effective_from="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="finite fee"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=1e300, price=0.5, series_ticker="HUGE")


def test_kalshi_fee_at_three_times_the_maker_rate_has_no_float_noise(reg):
    reg.register_kalshi_series({"ticker": "M3", "fee_type": "quadratic_with_maker_fees", "fee_multiplier": 3}, [],
                               effective_from="2026-01-01T00:00:00Z")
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
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=quantity, price=0.5, series_ticker="A")


@pytest.mark.parametrize("quantity", [100, 100.0, np.int64(100), np.float64(100.0)])
def test_kalshi_accepts_whole_contract_counts_of_any_real_type(reg, quantity):
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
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
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    reg.register_kalshi_series({"ticker": "M3", "fee_type": "quadratic_with_maker_fees", "fee_multiplier": 3}, [],
                               effective_from="2026-01-01T00:00:00Z")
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
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    fee = reg.fee_for("kalshi", "event_contract", "taker", quantity=count, price=price, series_ticker="Q")
    assert (fee.commission, fee.total) == (expected, expected)


# Guard: the Kalshi price.
# State: price passed to fee_for. Transitions: one lookup. Values: None, bool, numpy bool, str, list, object,
#   nan, inf, Decimal nan/inf, 0, 1, negative, above 1, and valid float/Decimal/numpy prices.
# Pre: a real (int, float, numpy) or Decimal price, finite, strictly between 0 and 1. Refusal: ValueError.
# Post: a Decimal price prices exactly like the same float price. Invariant: no TypeError escapes.
@pytest.mark.parametrize("price", [None, True, np.bool_(True), "0.5", [0.5], object(), math.nan, math.inf, -math.inf,
                                   Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), 0, 1, 0.0, 1.0, -0.5, 1.5,
                                   Decimal("0"), Decimal("1"), Decimal("-0.5"),
                                   Decimal("1E+2000"), 10**1300])   # too wide to put on a tick
def test_kalshi_refuses_non_real_bool_non_finite_or_out_of_range_price(reg, price):
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="price"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=price, series_ticker="A")


@pytest.mark.parametrize("price", [0.5, Decimal("0.5"), Decimal("0.50")])
def test_kalshi_accepts_a_python_float_or_decimal_price(reg, price):
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    fee = reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=price, series_ticker="A")
    assert (fee.commission, fee.bps) == (1.75, pytest.approx(1.75 / 50 * 1e4))


@pytest.mark.parametrize("price", [Decimal("0.1000000001"), Decimal("0.30005"), Decimal("0.200000000000000001")])
def test_kalshi_refuses_a_decimal_price_off_the_tick(reg, price):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="decimal places"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=10000, price=price, series_ticker="Q")


# Neon round 2, finding 5: Decimal prices beyond MAX_DECIMAL_PLACES refuse, so no precision limit can
# move the cent. 18 places price exactly; 19 refuse. Neon's two exact prices refuse.
@pytest.mark.parametrize("price", [Decimal("1e-1001023"), Decimal("0.2" + "0" * 1023 + "1"),
                                   Decimal("0.1234567890123456789"), Decimal("1E-19")])
def test_kalshi_refuses_a_decimal_price_with_too_many_places(reg, price):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="price"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=price, series_ticker="Q")


# Neon round 2, finding 6.2: a price too large for a float refuses with ValueError, not OverflowError.
@pytest.mark.parametrize("price", [10**400, -10**400])
def test_kalshi_refuses_a_price_beyond_float_range(reg, price):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="price"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=price, series_ticker="Q")


# Neon round 2, finding 6.1: the round trip with a Decimal price and no notional.
@pytest.mark.parametrize("notional", [0, 0.0, None])
@pytest.mark.parametrize("price", [Decimal("0.5"), 0.5])
def test_kalshi_round_trip_with_decimal_price_and_no_notional(reg, notional, price):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    assert reg.round_trip_cost_bps("kalshi", "event_contract", notional, quantity=100, price=price,
                                   as_of="2026-02-01T00:00:00Z", series_ticker="Q") == pytest.approx(700)


@pytest.mark.parametrize("notional", [math.nan, math.inf, -math.inf, 10**400])
def test_kalshi_round_trip_refuses_a_non_finite_notional(reg, notional):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="notional"):
        reg.round_trip_cost_bps("kalshi", "event_contract", notional, quantity=100, price=0.5,
                                as_of="2026-02-01T00:00:00Z", series_ticker="Q")


def test_kalshi_fee_refuses_rather_than_rounds_a_product_too_wide_to_hold():
    # fee_for cannot reach this (counts stop at the float range), so call the helper: a 1101-digit count
    # makes the product inexact at prec 1024, and the trap refuses it.
    with pytest.raises(ValueError, match="cannot be computed exactly"):
        venue_registry._kalshi_fee(0.07, Decimal(10**1100 + 1), Decimal("0.5"))
    assert venue_registry._kalshi_fee(0.07, Decimal(100), Decimal("0.5")) == 1.75


def test_registry_docs_and_annotations_match_the_offset_and_multiplier_rules():
    import inspect
    assert inspect.signature(VenueRegistry.load_kalshi_series).parameters["observed_at"].annotation == "datetime | str"
    assert (inspect.signature(VenueRegistry.register_kalshi_series).parameters["effective_from"].annotation
            == "datetime | str")
    for doc in (venue_registry.__doc__, VenueRegistry.load_kalshi_series.__doc__,
                VenueRegistry.register_kalshi_series.__doc__):
        assert "fee_multiplier is null" in doc


def test_kalshi_fees_use_series_and_trade_date_for_both_legs(reg):
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [
        {"series_ticker": "A", "scheduled_ts": "2026-06-01T12:00:00Z",
         "fee_type": "quadratic_with_combo_maker_fees", "fee_multiplier": 2},
    ], effective_from="2026-01-01T00:00:00Z")
    reg.register_kalshi_series({"ticker": "B", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")

    def trip(ticker, as_of):
        return reg.round_trip_cost_bps("kalshi", "event_contract", 50, quantity=100, price=0.5,
                                       liquidity_in="maker", as_of=as_of, series_ticker=ticker)

    assert trip("A", "2026-06-01T00:00:00Z") == pytest.approx(350)
    with pytest.raises(UnverifiedFeeError, match="date-only"):  # a change takes effect that day
        trip("A", "2026-06-01")
    assert trip("A", "2026-06-01T12:00:00Z") == pytest.approx(1050)
    assert trip("B", "2026-06-01T12:00:00Z") == pytest.approx(350)
    with pytest.raises(UnverifiedFeeError, match="no historical"):
        trip("A", "2025-12-30")
    with pytest.raises(UnverifiedFeeError, match="date-only"):  # New York's 12-31 holds the baseline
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
    # The x0.5 change in force at the observation contradicts the x1 snapshot: the whole record refuses.
    with pytest.raises(UnverifiedFeeError, match="disagreement"):
        reg.load_kalshi_series(series, history, observed_at="2026-06-03T15:00:00Z")
    for when in ("2026-05-31", "2026-06-02"):
        with pytest.raises(UnverifiedFeeError, match="no Kalshi fee schedule"):
            reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5, as_of=when, series_ticker="A")
    reg.load_kalshi_series(series | {"fee_multiplier": 0.5}, history, observed_at="2026-06-03T15:00:00Z")
    with pytest.raises(UnverifiedFeeError, match="no historical"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5, as_of="2026-05-31",
                    series_ticker="A")
    for when in ("2026-06-02", "2026-06-04"):
        assert reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5,
                           as_of=when, series_ticker="A").total == pytest.approx(0.88)


def test_kalshi_history_contradicting_a_later_snapshot_refuses_the_whole_record(reg):
    history = [{"series_ticker": "A", "scheduled_ts": "2026-03-01T00:00:00Z", "fee_type": "quadratic",
                "fee_multiplier": 1}]
    with pytest.raises(UnverifiedFeeError, match="disagreement"):
        reg.load_kalshi_series({"ticker": "A", "fee_type": "quadratic_with_combo_maker_fees", "fee_multiplier": 2},
                               history, observed_at="2026-06-01T15:00:00Z")
    with pytest.raises(UnverifiedFeeError, match="no Kalshi fee schedule"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5, as_of="2026-02-01",
                    series_ticker="A")


def test_kalshi_documented_baseline_refuses_a_disagreeing_change_at_the_same_instant(reg):
    with pytest.raises(UnverifiedFeeError, match="disagreement") as exc:
        reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [
            {"series_ticker": "A", "scheduled_ts": "2026-06-01T00:00:00Z",
             "fee_type": "quadratic_with_combo_maker_fees", "fee_multiplier": 2},
        ], effective_from="2026-06-01T00:00:00Z")
    assert "fee_type='quadratic'" in str(exc.value)
    assert "fee_type='quadratic_with_combo_maker_fees'" in str(exc.value)
    with pytest.raises(UnverifiedFeeError, match="no Kalshi fee schedule"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5, as_of="2026-05-01",
                    series_ticker="A")


def test_kalshi_documented_baseline_supersedes_an_older_different_change_at_registration(reg):
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [
        {"series_ticker": "A", "scheduled_ts": "2026-03-01T00:00:00Z",
         "fee_type": "quadratic_with_combo_maker_fees", "fee_multiplier": 2},
    ], effective_from="2026-06-01T00:00:00Z")
    kwargs = dict(quantity=100, price=0.5, series_ticker="A")
    assert reg.fee_for("kalshi", "event_contract", "taker", as_of="2026-04-01", **kwargs).total == 3.50
    assert reg.fee_for("kalshi", "event_contract", "taker", as_of="2026-07-01", **kwargs).total == 1.75


# Neon round 2, finding 1: the exact input, through the registry.
def test_neon_f1_contradicted_record_cannot_be_loaded(reg):
    series = {"ticker": "KXBTC", "fee_type": "quadratic", "fee_multiplier": 1}
    fee_changes = [
        {"series_ticker": "KXBTC", "scheduled_ts": "2026-01-01T00:00:00Z", "fee_type": "quadratic", "fee_multiplier": 1},
        {"series_ticker": "KXBTC", "scheduled_ts": "2026-03-01T00:00:00Z", "fee_type": "quadratic", "fee_multiplier": 2},
    ]
    with pytest.raises(UnverifiedFeeError, match="disagreement"):
        reg.load_kalshi_series(series, fee_changes, observed_at="2026-06-01T00:00:00Z")


# Neon round 2, finding 2: a date-only or naive observation time refuses at load and at registration.
@pytest.mark.parametrize("stamp", ["2026-06-01", date(2026, 6, 1), "2026-06-01T15:00:00", datetime(2026, 6, 1, 15)])
def test_neon_f2_observation_time_needs_a_utc_offset(reg, stamp):
    series = {"ticker": "KXBTC", "fee_type": "quadratic", "fee_multiplier": 2}
    fee_changes = [{"series_ticker": "KXBTC", "scheduled_ts": "2026-06-01T12:00:00Z", "fee_type": "quadratic",
                    "fee_multiplier": 2}]
    with pytest.raises(UnverifiedFeeError, match="timestamp"):
        reg.load_kalshi_series(series, fee_changes, observed_at=stamp)
    with pytest.raises(UnverifiedFeeError, match="timestamp"):
        reg.register_kalshi_series(series, fee_changes, effective_from=stamp)
    reg.load_kalshi_series(series, fee_changes, observed_at="2026-06-01T15:00:00Z")
    with pytest.raises(UnverifiedFeeError, match="no historical"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5, as_of="2026-06-01T06:00:00Z",
                    series_ticker="KXBTC")


# Neon round 2, finding 3: a change after the observation needs a new observation, even one that reverts.
def test_neon_f3_change_after_observation_refuses_through_the_registry(reg):
    series = {"ticker": "KXBTC", "fee_type": "quadratic", "fee_multiplier": 1}
    fee_changes = [
        {"series_ticker": "KXBTC", "scheduled_ts": "2026-06-05T00:00:00Z", "fee_type": "quadratic", "fee_multiplier": 2},
        {"series_ticker": "KXBTC", "scheduled_ts": "2026-06-10T00:00:00Z", "fee_type": "quadratic", "fee_multiplier": 1},
    ]
    reg.load_kalshi_series(series, fee_changes, observed_at="2026-06-01T00:00:00Z")
    kwargs = dict(quantity=100, price=0.5, series_ticker="KXBTC")
    assert reg.fee_for("kalshi", "event_contract", "taker", as_of="2026-06-04T23:59:59Z", **kwargs).total == 1.75
    for when in ("2026-06-05T00:00:00Z", "2026-06-07", "2026-06-15T00:00:00Z"):
        with pytest.raises(UnverifiedFeeError, match="observe the series again"):
            reg.fee_for("kalshi", "event_contract", "taker", as_of=when, **kwargs)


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
            reg.load_kalshi_series({"ticker": "A", "fee_type": "quadratic"} | fields, [], observed_at="2026-01-01T00:00:00Z")
        with pytest.raises(UnverifiedFeeError, match="no Kalshi fee schedule"):
            reg.fee_for("kalshi", "event_contract", "taker", **kwargs)
    else:
        reg.load_kalshi_series({"ticker": "A", "fee_type": "quadratic"} | fields, [], observed_at="2026-01-01T00:00:00Z")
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
    ({"ticker": "A", "fee_type": "quadratic"}, None, "2026-01-01T00:00:00Z", "history"),
    ({"ticker": "A", "fee_type": "quadratic"}, {}, "2026-01-01T00:00:00Z", "history"),
    ({"ticker": "A", "fee_type": "quadratic"}, [None], "2026-01-01T00:00:00Z", "fee change"),
    ({"ticker": "A", "fee_type": "quadratic"}, [{"series_ticker": "A", "scheduled_ts": "2026-03-01",
                                                 "fee_type": "quadratic", "fee_multiplier": 1}],
     "2026-01-01T00:00:00Z", "UTC offset"),
    ({"ticker": "A", "fee_type": "flat"}, [], "2026-01-01T00:00:00Z", "unrecognized"),
    ({"ticker": "A", "fee_type": "quadratic", "fee_multiplier": 0}, [], "2026-01-01T00:00:00Z", "multiplier"),
    ({"ticker": "A", "fee_type": "quadratic"}, [], "2026-01-01T00:00:00", "timestamp"),
    ({"ticker": "A", "fee_type": "quadratic"}, [], None, "timestamp"),
    ({"ticker": "A", "fee_type": "quadratic"}, [], "2026-01-01", "timestamp"),
    ({"ticker": "A", "fee_type": "quadratic"}, [], date(2026, 1, 1), "timestamp"),
    ({"ticker": "A", "fee_type": "quadratic"}, [], "2026-01-01T00:00:00.0000001Z", "six digits"),
    ({"ticker": "A", "fee_type": "quadratic"}, [{"series_ticker": "A", "scheduled_ts": "2026-01-01T00:00:00Z",
                                                 "fee_type": "quadratic", "fee_multiplier": 2}],
     "2026-01-01T00:00:00Z", "disagreement"),
    (MappingProxyType({"ticker": "A", "fee_type": "flat"}), [], "2026-01-01T00:00:00Z", "unrecognized"),
])
def test_failed_kalshi_refresh_removes_the_earlier_schedule(reg, load, series, history, baseline, reason):
    good = {"ticker": "A", "fee_type": "quadratic"}
    reg.register_kalshi_series(good, [], effective_from="2026-01-01T00:00:00Z")
    reg.register_kalshi_series(good | {"ticker": "B"}, [], effective_from="2026-01-01T00:00:00Z")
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
    reg.load_kalshi_series(good, [], observed_at="2026-01-01T00:00:00Z")
    assert reg.fee_for("kalshi", "event_contract", "taker", series_ticker="A", **kwargs).total == pytest.approx(1.75)


# An unhashable ticker must be refused before any lookup by ticker: without the store's ticker check the
# cleanup would raise TypeError instead of UnverifiedFeeError.
@pytest.mark.parametrize("series", [None, 123, {}, {"ticker": None}, {"ticker": ""}, {"ticker": " "}, {"ticker": 123},
                                    {"ticker": ["A"]}, {"ticker": {"A": 1}}, MappingProxyType({"ticker": ["A"]}),
                                    MappingProxyType({})])
def test_kalshi_load_and_registration_require_a_series_mapping_and_string_ticker(reg, series):
    reg.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    with pytest.raises(UnverifiedFeeError, match="missing Kalshi series ticker"):
        reg.load_kalshi_series(series, [], observed_at="2026-01-01T00:00:00Z")
    with pytest.raises(UnverifiedFeeError, match="missing Kalshi series ticker"):
        reg.register_kalshi_series(series, [], effective_from="2026-01-01T00:00:00Z")
    assert reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5,
                       series_ticker="A").total == pytest.approx(1.75)


def test_kalshi_load_accepts_read_only_mappings_and_stores_a_copy(reg):
    series = {"ticker": "R", "fee_type": "quadratic"}
    change = {"series_ticker": "R", "scheduled_ts": "2026-06-01T00:00:00Z", "fee_type": "quadratic",
              "fee_multiplier": 2}
    reg.register_kalshi_series(MappingProxyType(series), [MappingProxyType(change)], effective_from="2026-01-01T00:00:00Z")
    series["fee_type"], change["fee_multiplier"] = "flat", 0
    kwargs = dict(quantity=100, price=0.5, series_ticker="R")
    assert reg.fee_for("kalshi", "event_contract", "taker", as_of="2026-02-01", **kwargs).total == 1.75
    assert reg.fee_for("kalshi", "event_contract", "taker", as_of="2026-07-01", **kwargs).total == 3.50


def test_failed_read_only_mapping_refresh_drops_the_old_schedule(reg):
    reg.load_kalshi_series({"ticker": "R", "fee_type": "quadratic"}, [], observed_at="2026-01-01T00:00:00Z")
    with pytest.raises(UnverifiedFeeError, match="unrecognized"):
        reg.load_kalshi_series(MappingProxyType({"ticker": "R", "fee_type": "flat"}), [], observed_at="2026-01-01T00:00:00Z")
    with pytest.raises(UnverifiedFeeError, match="no Kalshi fee schedule"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5, series_ticker="R")


def test_registered_kalshi_series_cannot_bypass_unknown_venue():
    unseeded = VenueRegistry(seed=False)
    try:
        unseeded.register_kalshi_series({"ticker": "A", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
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
    ], effective_from="2026-01-01T00:00:00Z")
    assert reg.round_trip_cost_bps("kalshi", "event_contract", 50, quantity=100, price=0.5,
                                   series_ticker="A") == pytest.approx(700)


def test_kalshi_registration_copies_the_supplied_history(reg):
    series = {"ticker": "A", "fee_type": "quadratic"}
    changes = [{"series_ticker": "A", "scheduled_ts": "2026-06-01T12:00:00Z",
                "fee_type": "quadratic", "fee_multiplier": 1}]
    reg.register_kalshi_series(series, changes, effective_from="2026-01-01T00:00:00Z")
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


# Guard: a Kalshi price must be an exact Python int, float or Decimal. A numpy float32 0.1 is really
# 0.100000001490116..., which would price 100 contracts at 0.64 instead of 0.63.
@pytest.mark.parametrize("price", [np.float32(0.1), np.float64(0.1), np.int64(1), np.float32(0.5)])
def test_kalshi_refuses_numpy_scalar_prices(reg, price):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="Python int, float or Decimal"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=price, series_ticker="Q")


def test_kalshi_python_float_point_one_prices_at_the_exact_cent(reg):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    assert reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.1,
                       series_ticker="Q").commission == 0.63                # 0.07 x 100 x 0.09


# Guard: a date-only lookup through the registry keeps its date-only meaning (the verifier's case).
def test_kalshi_date_only_lookup_on_a_change_day_refuses_through_the_registry(reg):
    history = [{"series_ticker": "A", "scheduled_ts": "2026-01-01T00:00:00Z", "fee_type": "quadratic",
                "fee_multiplier": 1},
               {"series_ticker": "A", "scheduled_ts": "2026-03-01T05:00:00Z", "fee_type": "quadratic",
                "fee_multiplier": 2}]
    reg.load_kalshi_series({"ticker": "A", "fee_type": "quadratic", "fee_multiplier": 2}, history,
                           observed_at="2026-06-01T00:00:00Z")
    kwargs = dict(quantity=100, price=0.5, series_ticker="A")
    for as_of in ("2026-03-01", date(2026, 3, 1)):
        with pytest.raises(UnverifiedFeeError, match="date-only"):
            reg.fee_for("kalshi", "event_contract", "taker", as_of=as_of, **kwargs)
    assert reg.fee_for("kalshi", "event_contract", "taker", as_of="2026-02-28", **kwargs).total == 1.75
    assert reg.fee_for("kalshi", "event_contract", "taker", as_of="2026-03-02", **kwargs).total == 3.50
    assert reg.fee_for("kalshi", "event_contract", "taker", as_of="2026-03-01T04:59:59Z", **kwargs).total == 1.75


# ---- Differential: every non-Kalshi venue behaves exactly as on main 04b7217 ------------------------------
# Expected values below are main's outputs, recorded by running this same table against a copy of main.
# ("fee" | "trip", venue, product, liquidity-or-notional, kwargs, expected); expected is a number, "nan",
# or the name of the exception main raises.
DIFF_CASES = [
    ("fee", "alpaca", "option", "taker", dict(quantity=True), 0.65),
    ("fee", "alpaca", "option", "taker", dict(quantity=10), 6.5),
    ("fee", "alpaca", "option", "taker", dict(quantity=np.float32(2.5)), 1.625),
    ("fee", "alpaca", "option", "taker", dict(quantity=math.nan), "nan"),
    ("fee", "alpaca", "option", "taker", dict(quantity="10"), "TypeError"),
    ("fee", "alpaca", "option", "taker", dict(quantity=Decimal("10")), "TypeError"),
    ("fee", "alpaca", "option", "taker", dict(quantity=None), "ValueError"),
    ("fee", "alpaca", "option", "taker", dict(quantity=-1), "ValueError"),
    ("fee", "kraken", "spot", "taker", dict(notional=10_000), 26.0),
    ("fee", "kraken", "spot", "taker", dict(notional=True), 0.0026000000000000003),
    ("fee", "polymarket", "kq", "taker", dict(quantity=True, price=0.5, as_of="2026-06-01"), 0.02),
    ("fee", "polymarket", "kq", "taker", dict(quantity=100, price=0.5, as_of="2026-06-01"), 1.75),
    ("fee", "polymarket", "kq", "taker", dict(quantity=10, price=np.float32(0.1), as_of="2026-06-01"), 0.07),
    ("fee", "polymarket", "kq", "taker", dict(quantity="1", price=0.5, as_of="2026-06-01"), "TypeError"),
    ("trip", "kraken", "spot", 10_000, {}, 52.0),
    ("trip", "kraken", "spot", math.inf, {}, "ValueError"),
    ("trip", "kraken", "spot", math.nan, {}, "ValueError"),
    ("trip", "kraken", "spot", "1000", {}, "TypeError"),
    ("trip", "kraken", "spot", Decimal("1000"), {}, "TypeError"),
    ("trip", "kraken", "spot", np.float32(1000.5), {}, np.float32(52.0)),
    ("trip", "alpaca", "option", 0, dict(quantity=10, price=2.0), 6500.0),
    ("trip", "alpaca", "option", None, dict(quantity=True, price=2.0), 6500.0),
    ("trip", "alpaca", "option", 0, dict(quantity=10), "ValueError"),
    ("trip", "alpaca", "option", math.inf, dict(quantity=10), 0.0),
]


def _diff_outcome(reg, case):
    kind, venue, product, arg, kwargs, _ = case
    reg.upsert_fee("polymarket", "kq", "kalshi_quadratic", 0.0175, 0.07, effective_from="2026-01-01",
                   known_at="2026-01-01", source="test fixture", as_of="2026-01-01", verified=True)
    try:
        if kind == "fee":
            got = reg.fee_for(venue, product, arg, **kwargs).total
        else:
            got = reg.round_trip_cost_bps(venue, product, arg, **kwargs)
    except Exception as exc:                       # the exception type is part of main's behaviour
        return type(exc).__name__
    if isinstance(got, float) and math.isnan(got):
        return "nan"
    return got


@pytest.mark.parametrize("case", DIFF_CASES, ids=[f"{c[0]}-{c[1]}-{i}" for i, c in enumerate(DIFF_CASES)])
def test_non_kalshi_venues_match_main_exactly(reg, case):
    got = _diff_outcome(reg, case)
    print(f"DIFF {case[0]} {case[1]} {case[2]} {case[3]!r} {case[4]!r} -> {got!r}")
    assert got == case[5] and type(got) is type(case[5])


# ---- Guard: a Kalshi price is a 0.0001 tick (kalshi_tick_price) ------------------------------------------
# State: one price. Transitions: one lookup. Values: every cent c*0.01 and every NO price 1 - c*0.01 as
#   floats, the verifier's 1 - 0.7 and 1 - 0.32, floats just inside and outside FLOAT_TICK_TOLERANCE,
#   Decimals on and off the tick; counts 1, 100, 625, 10000; taker 0.07 and maker 0.0175.
# Pre: a float within 1e-12 of a tick snaps; anything else off the tick refuses (ValueError, no rounding).
# Post: the fee equals the fee at the Decimal tick price. Invariant: float arithmetic never moves a cent.
def _float_prices():
    rows = [(1 - 0.7, "0.30"), (1 - 0.32, "0.68")]
    for c in range(1, 100):
        rows.append((c * 0.01, f"0.{c:02d}"))
        rows.append((1 - c * 0.01, f"0.{100 - c:02d}"))
    return rows


@pytest.mark.parametrize("count", [1, 100, 625, 10000])
def test_kalshi_float_arithmetic_price_prices_like_its_decimal_tick(reg, count):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    reg.register_kalshi_series({"ticker": "MK", "fee_type": "quadratic_with_maker_fees"}, [],
                               effective_from="2026-01-01T00:00:00Z")
    wrong = []
    for price, written in _float_prices():
        for ticker, liquidity, coef in (("Q", "taker", "0.07"), ("MK", "maker", "0.0175")):
            got = reg.fee_for("kalshi", "event_contract", liquidity, quantity=count, price=price,
                              series_ticker=ticker).commission
            by_decimal = reg.fee_for("kalshi", "event_contract", liquidity, quantity=count,
                                     price=Decimal(written), series_ticker=ticker).commission
            if not got == by_decimal == _exact_kalshi_fee(coef, count, written):
                wrong.append((ticker, repr(price), got, by_decimal))
    assert wrong == []


def test_kalshi_verifiers_no_prices_are_not_a_cent_high(reg):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    reg.register_kalshi_series({"ticker": "MK", "fee_type": "quadratic_with_maker_fees"}, [],
                               effective_from="2026-01-01T00:00:00Z")
    assert reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=1 - 0.7,
                       series_ticker="Q").commission == 1.47
    assert reg.fee_for("kalshi", "event_contract", "maker", quantity=625, price=1 - 0.32,
                       series_ticker="MK").commission == 2.38


@pytest.mark.parametrize("price", [0.30000000001, 0.3 + 2e-12, 0.30005, 0.12345, 1e-5])
def test_kalshi_refuses_a_float_price_off_the_tick(reg, price):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="decimal places"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=price, series_ticker="Q")


def test_kalshi_float_price_within_the_tolerance_snaps(reg):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    for price in (0.3 + 5e-13, 0.3 - 5e-13):
        assert reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=price,
                           series_ticker="Q").commission == 1.47


@pytest.mark.parametrize("price", [1e-13, 1 - 1e-13])
def test_kalshi_float_price_that_snaps_to_zero_or_one_refuses(reg, price):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="strictly between 0 and 1"):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=price, series_ticker="Q")


# ---- Guard: a date-only lookup whose day window runs past datetime's range refuses ------------------------
@pytest.mark.parametrize("as_of", [date.max, "9999-12-31", date.min, "0001-01-01"])
def test_kalshi_date_only_lookup_at_the_ends_of_the_calendar_refuses(reg, as_of):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    with pytest.raises(UnverifiedFeeError):
        reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5, as_of=as_of, series_ticker="Q")


# ---- Guard: the Kalshi round trip takes only a Python int, float or Decimal notional ----------------------
@pytest.mark.parametrize("notional", [object(), complex(50, 0), [50], "50", True, np.float64(50.0), b"50"])
def test_kalshi_round_trip_refuses_a_notional_of_another_type(reg, notional):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="notional"):
        reg.round_trip_cost_bps("kalshi", "event_contract", notional, quantity=100, price=0.5,
                                as_of="2026-02-01T00:00:00Z", series_ticker="Q")


@pytest.mark.parametrize("notional", [50, 50.0, Decimal("50")])
def test_kalshi_round_trip_accepts_a_python_int_float_or_decimal_notional(reg, notional):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    assert reg.round_trip_cost_bps("kalshi", "event_contract", notional, quantity=100, price=0.5,
                                   as_of="2026-02-01T00:00:00Z", series_ticker="Q") == pytest.approx(700)


# ---- Guard: a caller's decimal context never reaches the Kalshi fee ---------------------------------------
# State: the thread's decimal context at the call. Values: a 3-digit context trapping Inexact (the
#   verifier's), and a 1-digit context trapping every signal. Pre: none on the caller. Post: fee_for,
#   round_trip_cost_bps and fill_fee_mismatch give the same answers as under the default context.
HOSTILE_CONTEXTS = [
    lambda: decimal.Context(prec=3, traps=[decimal.Inexact]),
    lambda: decimal.Context(prec=1, traps=[decimal.Inexact, decimal.Rounded, decimal.Clamped, decimal.Subnormal,
                                           decimal.Underflow, decimal.Overflow, decimal.InvalidOperation,
                                           decimal.DivisionByZero, decimal.FloatOperation]),
]


@pytest.mark.parametrize("make_context", HOSTILE_CONTEXTS, ids=["prec3-inexact", "prec1-all-traps"])
@pytest.mark.parametrize("price", [0.1234, Decimal("0.1234"), 1 - 0.7])
def test_kalshi_fee_ignores_the_callers_decimal_context(reg, make_context, price):
    from valedia_trader.data_and_fees.kalshi_series_fees import FeeCoefficients, fill_fee_mismatch
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    kwargs = dict(quantity=7, price=price, as_of="2026-02-01T00:00:00Z", series_ticker="Q")
    fee = reg.fee_for("kalshi", "event_contract", "taker", **kwargs)
    trip = reg.round_trip_cost_bps("kalshi", "event_contract", 0, **kwargs)
    check = fill_fee_mismatch(FeeCoefficients(0.0, 0.07), [(price, 7, True, Decimal("0.06"))])
    with decimal.localcontext(make_context()):
        assert reg.fee_for("kalshi", "event_contract", "taker", **kwargs) == fee
        assert reg.round_trip_cost_bps("kalshi", "event_contract", 0, **kwargs) == trip
        assert fill_fee_mismatch(FeeCoefficients(0.0, 0.07), [(price, 7, True, Decimal("0.06"))]) == check


def test_kalshi_notional_ignores_the_callers_decimal_context():
    # The verifier's case on the helper itself: 7 x 0.1234 = 0.8638 needs 4 digits.
    with decimal.localcontext(decimal.Context(prec=3, traps=[decimal.Inexact])):
        assert venue_registry._kalshi_notional(Decimal(7), Decimal("0.1234")) == 0.8638


# ---- Guard: a stored Kalshi record is plain JSON ----------------------------------------------------------
def _gen():
    yield 1


BAD_VALUES = [_gen(), {1, 2}, (1, 2), MappingProxyType({"a": 1}), {1: "x"}, np.float64(1.0), object(),
              b"x", datetime(2026, 1, 1, tzinfo=timezone.utc), [_gen()], {"deep": [{"x": {3}}]}]


@pytest.mark.parametrize("where", ["series", "change"])
@pytest.mark.parametrize("bad", BAD_VALUES, ids=lambda v: type(v).__name__)
def test_kalshi_record_with_a_non_json_value_refuses_and_drops_the_old_entry(reg, where, bad):
    good_series = {"ticker": "Q", "fee_type": "quadratic"}
    reg.register_kalshi_series(good_series, [], effective_from="2026-01-01T00:00:00Z")
    series, history = dict(good_series), []
    if where == "series":
        series["extra"] = bad
    else:
        history = [{"series_ticker": "Q", "scheduled_ts": "2025-06-01T00:00:00Z", "fee_type": "quadratic",
                    "fee_multiplier": 1, "extra": bad}]
    for store in (lambda: reg.register_kalshi_series(series, history, effective_from="2026-01-01T00:00:00Z"),
                  lambda: reg.load_kalshi_series(series, history, observed_at="2026-01-01T00:00:00Z")):
        with pytest.raises(UnverifiedFeeError, match="Kalshi fee record"):
            store()
        with pytest.raises(UnverifiedFeeError, match="no Kalshi fee schedule"):
            reg.fee_for("kalshi", "event_contract", "taker", quantity=1, price=0.5, series_ticker="Q")
        reg.register_kalshi_series(good_series, [], effective_from="2026-01-01T00:00:00Z")


def test_kalshi_record_cycle_or_deep_nesting_refuses(reg):
    cycle = {"ticker": "Q", "fee_type": "quadratic", "loop": []}
    cycle["loop"].append(cycle["loop"])
    deep = {"ticker": "Q", "fee_type": "quadratic", "nest": []}
    node = deep["nest"]
    for _ in range(100):
        node.append([])
        node = node[0]
    for series in (cycle, deep):
        with pytest.raises(UnverifiedFeeError, match="nested deeper"):
            reg.register_kalshi_series(series, [], effective_from="2026-01-01T00:00:00Z")


def test_kalshi_record_of_plain_json_values_is_stored(reg):
    series = {"ticker": "Q", "fee_type": "quadratic", "fee_multiplier": 1, "title": "x", "open": True,
              "note": None, "tags": ["a", {"b": [1, 2.5, Decimal("0.1")]}]}
    reg.register_kalshi_series(MappingProxyType(series), [], effective_from="2026-01-01T00:00:00Z")
    assert reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5,
                       series_ticker="Q").commission == 1.75


# ---- Guard: the Kalshi round-trip base is the snapped tick ------------------------------------------------
@pytest.mark.parametrize("notional", [0, None])
def test_kalshi_round_trip_base_uses_the_snapped_tick(reg, notional):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    wrong = []
    for c in range(1, 100):
        for price, written in ((1 - c * 0.01, f"0.{100 - c:02d}"), (c * 0.01, f"0.{c:02d}")):
            for count in (1, 100, 625):
                trip = [reg.round_trip_cost_bps("kalshi", "event_contract", notional, quantity=count, price=p,
                                                as_of="2026-02-01T00:00:00Z", series_ticker="Q")
                        for p in (price, Decimal(written))]
                if trip[0] != trip[1]:
                    wrong.append((repr(price), count, trip))
    assert wrong == []
    assert (reg.round_trip_cost_bps("kalshi", "event_contract", notional, quantity=100, price=1 - 0.7,
                                    as_of="2026-02-01T00:00:00Z", series_ticker="Q")
            == reg.round_trip_cost_bps("kalshi", "event_contract", notional, quantity=100, price=Decimal("0.3"),
                                       as_of="2026-02-01T00:00:00Z", series_ticker="Q"))


@pytest.mark.parametrize("where", ["series", "change"])
def test_kalshi_record_with_a_non_string_top_level_key_refuses(reg, where):
    series = {"ticker": "Q", "fee_type": "quadratic"}
    history = [{"series_ticker": "Q", "scheduled_ts": "2025-06-01T00:00:00Z", "fee_type": "quadratic",
                "fee_multiplier": 1}]
    (series if where == "series" else history[0])[1] = "x"
    with pytest.raises(UnverifiedFeeError, match="non-string key"):
        reg.register_kalshi_series(series, history, effective_from="2026-01-01T00:00:00Z")


# ---- Guard: every fresh decimal context is explicit (never copied from decimal.DefaultContext) ------------
# State: the process-wide DefaultContext. Values: traps on Inexact, Rounded and FloatOperation, ROUND_UP,
#   prec 3 and a tiny exponent range. Pre: none on the process. Post: fee_for, round_trip_cost_bps and
#   fill_fee_mismatch give exactly the answers they give under the stock DefaultContext.
def test_kalshi_answers_ignore_the_process_default_context(reg):
    from valedia_trader.data_and_fees.kalshi_series_fees import FeeCoefficients, decimal_context, fill_fee_mismatch
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    calls = []
    for price in (0.1234, Decimal("0.1234"), 1 - 0.7):
        kwargs = dict(quantity=7, price=price, as_of="2026-02-01T00:00:00Z", series_ticker="Q")
        calls += [lambda kw=kwargs: reg.fee_for("kalshi", "event_contract", "taker", **kw),
                  lambda kw=kwargs: reg.round_trip_cost_bps("kalshi", "event_contract", 0, **kw),
                  lambda p=price: fill_fee_mismatch(FeeCoefficients(0.0, 0.07), [(p, 7, True, Decimal("0.06"))]),
                  lambda p=price: fill_fee_mismatch(FeeCoefficients(0.0175, 0.07), [(p, 625, False, 0)])]
    before = [call() for call in calls]
    default = decimal.DefaultContext
    saved = (dict(default.traps), default.rounding, default.prec, default.Emax, default.Emin)
    try:
        for signal in (decimal.Inexact, decimal.Rounded, decimal.FloatOperation):
            default.traps[signal] = True
        default.rounding, default.prec, default.Emax, default.Emin = decimal.ROUND_UP, 3, 5, -5
        assert [call() for call in calls] == before
        made = decimal_context(9)
        assert (made.prec, made.rounding, made.Emax, made.Emin) == (9, decimal.ROUND_HALF_EVEN, 999999, -999999)
        assert {s for s, on in made.traps.items() if on} == {decimal.InvalidOperation, decimal.DivisionByZero,
                                                             decimal.Overflow}
    finally:
        for signal, on in saved[0].items():
            default.traps[signal] = on
        default.rounding, default.prec, default.Emax, default.Emin = saved[1:]


# ---- Guard: the plain-record walk visits each shared container once ---------------------------------------
def _shared_lists(depth):
    v = []
    for _ in range(depth):
        v = [v, v]
    return v


def test_kalshi_record_with_shared_sub_lists_is_walked_once(reg, monkeypatch):
    real, calls = venue_registry._plain_height, []

    def counting(*args):
        calls.append(1)
        if len(calls) > 10_000:
            raise RuntimeError("the walk revisits shared sub-lists")
        return real(*args)

    monkeypatch.setattr(venue_registry, "_plain_height", counting)
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic", "shared": _shared_lists(40)}, [],
                               effective_from="2026-01-01T00:00:00Z")
    assert len(calls) < 200                     # 2 per level plus the scalars, not 2**40


def test_kalshi_record_with_shared_sub_lists_finishes_within_a_second():
    import threading
    done = threading.Event()

    def walk():
        venue_registry._require_plain_record({"ticker": "Q", "shared": _shared_lists(40)}, [])
        done.set()

    threading.Thread(target=walk, daemon=True).start()
    assert done.wait(1.0)


# ---- Guard: the depth boundary - 63 container levels are stored, 64 refuse --------------------------------
def _chain(levels, kind):
    root = [] if kind == "list" else {}
    node = root
    for _ in range(levels - 1):
        child = [] if kind == "list" else {}
        node.append(child) if kind == "list" else node.__setitem__("k", child)
        node = child
    return root, node


@pytest.mark.parametrize("kind", ["list", "dict"])
def test_kalshi_record_depth_boundary_63_stored_64_refused(reg, kind):
    stored, innermost = _chain(63, kind)
    innermost.append(1) if kind == "list" else innermost.__setitem__("x", 1)   # a scalar adds no level
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic", "nest": stored}, [],
                               effective_from="2026-01-01T00:00:00Z")
    refused, _ = _chain(64, kind)
    with pytest.raises(UnverifiedFeeError, match="nested deeper than 63 levels"):
        reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic", "nest": refused}, [],
                                   effective_from="2026-01-01T00:00:00Z")


def test_kalshi_record_shared_container_reached_deeper_counts_its_new_level(reg):
    shared, _ = _chain(60, "list")
    ok = {"ticker": "Q", "fee_type": "quadratic", "a": shared, "b": [[[shared]]]}              # 3 + 60 = 63
    reg.register_kalshi_series(ok, [], effective_from="2026-01-01T00:00:00Z")
    deep = {"ticker": "Q", "fee_type": "quadratic", "a": shared, "b": [[[[shared]]]]}          # 4 + 60 = 64
    with pytest.raises(UnverifiedFeeError, match="nested deeper than 63 levels"):
        reg.register_kalshi_series(deep, [], effective_from="2026-01-01T00:00:00Z")


# ---- Pin (M11): the whole breakdown for a NO price equals the one for its decimal tick --------------------
@pytest.mark.parametrize("count", [1, 7, 13, 100])
def test_kalshi_breakdown_for_a_no_price_equals_its_decimal_tick(reg, count):
    reg.register_kalshi_series({"ticker": "Q", "fee_type": "quadratic"}, [], effective_from="2026-01-01T00:00:00Z")
    reg.register_kalshi_series({"ticker": "MK", "fee_type": "quadratic_with_maker_fees"}, [],
                               effective_from="2026-01-01T00:00:00Z")
    wrong = []
    for c in range(1, 100):
        for ticker, liquidity in (("Q", "taker"), ("MK", "maker")):
            pair = [reg.fee_for("kalshi", "event_contract", liquidity, quantity=count, price=p,
                                as_of="2026-02-01T00:00:00Z", series_ticker=ticker)
                    for p in (1 - c * 0.01, Decimal(f"0.{100 - c:02d}"))]
            if pair[0] != pair[1]:
                wrong.append((c, ticker, pair))
    assert wrong == []
