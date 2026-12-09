"""Resolve recorded Kalshi series fee schedules and check fills for one order.

Known limits, accepted: coefficients are floats built once from exact decimals (about 4e15 contracts
before their rounding could move a cent); fee_for in the registry returns its commission as a float, so
cents are exact only below about $9e13; a documented baseline (register_kalshi_series) is trusted as the
caller states it.
"""
from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, time, timedelta, timezone
from decimal import (
    ROUND_CEILING, ROUND_HALF_EVEN, Context, Decimal, DivisionByZero, Inexact, InvalidOperation, Overflow,
    localcontext,
)
from sys import float_info
from typing import NamedTuple
from zoneinfo import ZoneInfo

from valedia_trader.core import legacy


class UnverifiedFeeError(LookupError):
    """No verified fee applies. Callers must treat this as 'do not trade'."""


class FeeCoefficients(NamedTuple):
    maker_coef: float
    taker_coef: float


_FEE_TYPES = ("quadratic", "quadratic_with_maker_fees", "quadratic_with_combo_maker_fees")
_MAX_FILL_NUMBER = Decimal(str(float_info.max))
_CENT = Decimal("0.01")
_NEW_YORK = ZoneInfo("America/New_York")
MAX_DECIMAL_PLACES = 18      # a Decimal count, fee or coefficient may carry at most this many places
PRICE_TICK = Decimal("0.0001")   # Kalshi prices sit on a tick of at most 4 decimal places
# A float price snaps to its tick only within this distance. Float arithmetic such as 1 - 0.7 is off by
# about 1e-16; a price written with more places (0.30000000001) is not a rounding error and refuses.
FLOAT_TICK_TOLERANCE = Decimal("1e-12")
_PRICE_REFUSAL = "the Kalshi fee needs a Python int, float or Decimal price, finite and strictly between 0 and 1"


# Guard: every decimal context here is built from explicit settings.
# State: the process-wide decimal.DefaultContext, which a bare Context(prec=...) copies its traps, flags,
#   rounding and exponent limits from. Values: a DefaultContext trapping Inexact, Rounded or
#   FloatOperation, or rounding another way. Pre: none on the process. Post: each context below has
#   exactly the settings written here, so the answers never change with DefaultContext.
def decimal_context(prec: int, *, trap_inexact: bool = False) -> Context:
    """A fresh decimal context that takes nothing from decimal.DefaultContext."""
    traps = [InvalidOperation, DivisionByZero, Overflow] + ([Inexact] if trap_inexact else [])
    return Context(prec=prec, rounding=ROUND_HALF_EVEN, Emin=-999999, Emax=999999, capitals=1, clamp=0,
                   flags=[], traps=traps)


_COEF_CONTEXT = decimal_context(60)
_SUB_MICROSECOND = re.compile(r"[.,]\d{7}")   # any fraction past 6 digits, basic or extended ISO


class _Schedule(NamedTuple):
    fee_type: str
    multiplier: int | float
    coefficients: FeeCoefficients


def utc_instant(value: date | str, *, require_offset: bool = False) -> datetime:
    """Normalize offset-aware timestamps to UTC. Dates alone mean midnight UTC unless require_offset.

    A fraction of a second longer than six digits refuses, in basic (HHMMSS.fffffffff) or extended
    (HH:MM:SS.fffffffff) form, even when the extra digits are zeros: Python would silently truncate it.
    """
    try:
        if isinstance(value, (date, str)):
            if not require_offset and not isinstance(value, datetime):
                try:
                    day = date.fromisoformat(value) if isinstance(value, str) else value
                except ValueError:
                    pass
                else:
                    return datetime.combine(day, time.min, tzinfo=timezone.utc)
            text = str(value)
            if _SUB_MICROSECOND.search(text):
                raise UnverifiedFeeError("invalid Kalshi fee timestamp: fraction of a second longer than six digits")
            stamp = datetime.fromisoformat(text)
            if stamp.tzinfo is not None:
                return stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise UnverifiedFeeError("invalid Kalshi fee timestamp or missing UTC offset")


def _date_only(value) -> date | None:
    """The calendar date of a date-only lookup (a date, or an ISO date string), else None."""
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def validate_series_record(series: Mapping, fee_changes: Sequence[Mapping], *, effective_from: datetime | str,
                           documented_baseline: bool = False) -> str:
    """Check everything about a series record that does not depend on the lookup time; return its ticker.

    Refuses a missing ticker, a malformed snapshot schedule (a null fee_multiplier included; see
    resolve_series_fees), a baseline time without a UTC offset (a date alone refuses), a
    malformed, foreign, offset-free or duplicated fee-change time, and a record whose history
    contradicts its snapshot at the baseline (see resolve_series_fees). Other changes' fee fields are
    checked when a lookup needs that change.
    """
    return _parse_record(series, fee_changes, effective_from, documented_baseline)[0]


def _parse_record(series: Mapping, fee_changes: Sequence[Mapping], effective_from: datetime | str,
                  documented_baseline: bool) -> tuple[str, _Schedule, datetime, dict[datetime, Mapping]]:
    ticker = series.get("ticker") if isinstance(series, Mapping) else None
    if not isinstance(ticker, str) or not ticker.strip():
        raise UnverifiedFeeError("missing Kalshi series ticker")
    snapshot = _validate_schedule(series, ticker, default_multiplier=1)
    baseline = utc_instant(effective_from, require_offset=True)
    if not isinstance(fee_changes, (list, tuple)):
        raise UnverifiedFeeError(f"missing or invalid Kalshi fee history for {ticker}")
    by_time: dict[datetime, Mapping] = {}
    for change in fee_changes:
        if not isinstance(change, Mapping) or change.get("series_ticker") != ticker:
            raise UnverifiedFeeError(f"unexpected Kalshi fee change for {ticker}")
        effective = utc_instant(change.get("scheduled_ts"), require_offset=True)
        if effective in by_time:
            raise UnverifiedFeeError(f"duplicate Kalshi fee change time for {ticker}")
        by_time[effective] = change
    # The change in force at the baseline must agree with the snapshot. A disagreement, or a change that
    # cannot be checked, means the history or the snapshot is wrong, so the whole record refuses.
    in_force = max((effective for effective in by_time if effective <= baseline), default=None)
    if in_force is not None and (not documented_baseline or in_force == baseline):
        _require_agreement(ticker, snapshot, in_force, by_time[in_force])
    return ticker, snapshot, baseline, by_time


def resolve_series_fees(series: Mapping, fee_changes: Sequence[Mapping], *, as_of: date | str,
                        effective_from: datetime | str, documented_baseline: bool = False) -> FeeCoefficients:
    """Resolve the fee fields in a series record and its historical changes.

    By default effective_from is the time the snapshot was observed. The change in force at that
    instant must agree with the snapshot, or the whole record refuses for every lookup. A change
    scheduled after the observation refuses every lookup from that change on, even one that reverts to
    the snapshot's schedule: the snapshot never saw it, so the series must be observed again. Set
    documented_baseline for a record whose start time is independently known: it supersedes older
    history from that time, a change at exactly that time must agree with it (or the whole record
    refuses), and later changes apply. Changes apply inclusively from scheduled_ts. scheduled_ts and
    effective_from need a UTC offset; a date-only lookup means midnight UTC, which can precede a
    snapshot observed later that same day, and it refuses outright when any change (or a documented
    baseline) takes effect at any instant of that calendar date in UTC or in America/New_York. effective_from is a timezone-aware datetime or an ISO string
    with an offset; a date alone refuses.

    fee_multiplier: a series whose fee_multiplier is null or not a positive finite number refuses. This
    includes KalshiData.series() output for a series that omits the multiplier, which reports it as
    None. Only a raw API record that omits the key entirely means 1. On a change, a null or missing
    multiplier leaves that change's schedule unverified.
    """
    ticker, snapshot, baseline, by_time = _parse_record(series, fee_changes, effective_from, documented_baseline)
    when = utc_instant(as_of)
    day = _date_only(as_of)
    if day is not None:
        # A date alone means 00:00 UTC, which would pick the old schedule on a day a change takes effect.
        # Refuse when any change (or a documented baseline) takes effect on that calendar date in UTC or
        # in New York.
        instants = list(by_time) + ([baseline] if documented_baseline else [])
        for zone in (timezone.utc, _NEW_YORK):
            try:
                start = datetime.combine(day, time.min, tzinfo=zone)
                end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
                hit = next((t for t in sorted(instants) if start <= t < end), None)
            except (OverflowError, ValueError):     # the window runs past datetime's range (year 1 or 9999)
                raise UnverifiedFeeError(
                    f"date-only Kalshi fee lookup for {ticker} on {day.isoformat()} is outside the supported "
                    "date range; give a time with a UTC offset"
                ) from None
            if hit is not None:
                raise UnverifiedFeeError(
                    f"date-only Kalshi fee lookup for {ticker} on {day.isoformat()} is ambiguous: a fee "
                    f"change takes effect at {hit.isoformat()}; give a time with a UTC offset"
                )
    active = max((effective for effective in by_time if effective <= when), default=None)
    if active is None:
        if when < baseline:
            raise UnverifiedFeeError(f"no historical Kalshi fee schedule for {ticker} at {when.isoformat()}")
        return snapshot.coefficients
    if not documented_baseline and active > baseline:
        raise UnverifiedFeeError(
            f"Kalshi fee change for {ticker} at {active.isoformat()} is after the snapshot observed at "
            f"{baseline.isoformat()}; observe the series again"
        )
    if when >= baseline and (not documented_baseline or active < baseline):
        return snapshot.coefficients
    return _validate_schedule(by_time[active], ticker, default_multiplier=None).coefficients


def _require_agreement(ticker: str, snapshot: _Schedule, effective: datetime, change: Mapping) -> _Schedule:
    applied = _validate_schedule(change, ticker, default_multiplier=None)
    if applied != snapshot:
        raise UnverifiedFeeError(
            f"Kalshi fee schedule disagreement for {ticker}: snapshot "
            f"(fee_type={snapshot.fee_type!r}, fee_multiplier={snapshot.multiplier}) vs change at "
            f"{effective.isoformat()} (fee_type={applied.fee_type!r}, fee_multiplier={applied.multiplier})"
        )
    return applied


def _exact(value: int | float) -> Decimal:
    """The decimal a person wrote: ints exactly, floats by their shortest repr (0.0175, not its binary value)."""
    return Decimal(value) if type(value) is int else Decimal(repr(float(value)))


def _validate_schedule(row: Mapping, ticker: str, *, default_multiplier: int | None) -> _Schedule:
    fee_type = row.get("fee_type")
    if fee_type not in _FEE_TYPES:
        raise UnverifiedFeeError(f"unrecognized Kalshi fee type for {ticker}: {fee_type!r}")
    raw_multiplier = row.get("fee_multiplier", default_multiplier)
    if type(raw_multiplier) not in (int, float):
        raise UnverifiedFeeError(f"invalid Kalshi fee multiplier for {ticker}")
    try:
        multiplier = float(raw_multiplier)
    except OverflowError:
        raise UnverifiedFeeError(f"invalid Kalshi fee multiplier for {ticker}") from None
    if not math.isfinite(multiplier) or multiplier <= 0:
        raise UnverifiedFeeError(f"invalid Kalshi fee multiplier for {ticker}")

    legacy_fees = legacy.load("kalshi_fee_map")
    maker_factor, taker_factor = legacy_fees.multipliers_from_fee_type(fee_type, 1.0)
    # Multiply the written decimals, then round once to float: 0.0175 x 3 is 0.0525, not 0.052500000000000005.
    scale = _exact(raw_multiplier)
    maker_exact = _COEF_CONTEXT.multiply(_COEF_CONTEXT.multiply(_exact(maker_factor), _exact(legacy_fees.MAKER_COEF)),
                                         scale)
    taker_exact = _COEF_CONTEXT.multiply(_COEF_CONTEXT.multiply(_exact(taker_factor), _exact(legacy_fees.TAKER_COEF)),
                                         scale)
    coefficients = FeeCoefficients(float(maker_exact), float(taker_exact))
    if (not math.isfinite(coefficients.maker_coef) or not math.isfinite(coefficients.taker_coef)
            or coefficients.taker_coef == 0 or (maker_factor != 0 and coefficients.maker_coef == 0)):
        raise UnverifiedFeeError(f"unrepresentable Kalshi fee coefficients for {ticker}")
    return _Schedule(fee_type, raw_multiplier, coefficients)


def round_up_cent(amount: float) -> float:
    return legacy.load("kalshi_fee_map").round_up_cent(amount)


# Guard: a Kalshi price is a tick price.
# State: one price. Transitions: none (pure). Values: Python int, float and Decimal; numpy and other types;
#   non-finite; outside (0, 1); floats within and beyond FLOAT_TICK_TOLERANCE of a tick; Decimals on and
#   off the tick. Pre: exact Python int, float or Decimal, finite, in (0, 1). A float within
#   FLOAT_TICK_TOLERANCE of a 0.0001 tick snaps to it; an int or Decimal must already be on the tick.
#   Refusal: ValueError, never rounding. Post: a Decimal with exactly 4 places in (0, 1).
#   Invariant: a NO price computed as 1 - YES prices exactly like the decimal NO price.
def kalshi_tick_price(price) -> Decimal:
    """The Kalshi price as its exact 0.0001 tick (a float from 1 - 0.7 becomes 0.3000).

    Only Python int, float and Decimal are accepted. A float more than FLOAT_TICK_TOLERANCE from a tick,
    and an int or Decimal with more than 4 decimal places, refuse with ValueError.
    """
    if type(price) not in (int, float, Decimal):
        raise ValueError(_PRICE_REFUSAL)
    # Own context: exact for any float in (0, 1), and free of a caller's Inexact trap.
    with localcontext(decimal_context(1200)):
        exact = Decimal(price)                  # exact for int, float and Decimal alike
        if not exact.is_finite() or not 0 < exact < 1:
            raise ValueError(_PRICE_REFUSAL)
        tick = exact.quantize(PRICE_TICK, rounding=ROUND_HALF_EVEN)
        if type(price) is float:
            if abs(exact - tick) > FLOAT_TICK_TOLERANCE:
                raise ValueError(f"Kalshi price {price!r} is not a 0.0001 tick: at most 4 decimal places")
        elif exact != tick:
            raise ValueError(f"Kalshi price {price} has more than 4 decimal places (0.0001 tick)")
        if not 0 < tick < 1:
            raise ValueError(_PRICE_REFUSAL)
    return tick


def _fill_decimal(value: int | float | Decimal) -> Decimal:
    if type(value) not in (int, float, Decimal):
        raise ValueError("invalid Kalshi fill or coefficient: expected a number")
    amount = value if isinstance(value, Decimal) else Decimal(str(value))
    if not amount.is_finite() or amount.copy_abs() > _MAX_FILL_NUMBER:
        raise ValueError("invalid Kalshi fill or coefficient: expected a finite, representable number")
    if amount.as_tuple().exponent < -MAX_DECIMAL_PLACES and isinstance(value, Decimal):
        raise ValueError(f"invalid Kalshi fill or coefficient: more than {MAX_DECIMAL_PLACES} decimal places")
    return amount


def _is_buffer(value) -> bool:
    """True for any object exposing the buffer protocol (bytes, bytearray, memoryview, array.array...)."""
    try:
        memoryview(value)
    except TypeError:
        return False
    return True


def _fills(fills: Iterable[tuple[float, float, bool, float]]):
    if fills is None or isinstance(fills, (str, Mapping)) or _is_buffer(fills):
        raise ValueError("invalid Kalshi fills: expected an iterable of (price, count, is_taker, fee_cost)")
    try:
        rows = iter(fills)
    except TypeError:
        raise ValueError("invalid Kalshi fills: expected an iterable of (price, count, is_taker, fee_cost)") from None
    for fill in rows:
        if not isinstance(fill, (tuple, list)) or len(fill) != 4:
            raise ValueError("invalid Kalshi fill for fee check: expected (price, count, is_taker, fee_cost)")
        yield fill


def fill_fee_mismatch(coefficients: FeeCoefficients, fills: Iterable[tuple[float, float, bool, float]]) -> bool:
    """Check (price, count, is_taker, fee_cost) fills belonging to one order.

    Report a difference above $0.0101, or any fee on a zero-rate maker fill. Counts are whole
    contracts and fees are never negative. A price is a 0.0001 tick (kalshi_tick_price: a float within
    FLOAT_TICK_TOLERANCE snaps, more places refuse). Another Decimal input may carry at most
    MAX_DECIMAL_PLACES decimal places, and a sum that cannot be held exactly refuses (ValueError) rather than round. Round up to the
    cent once per order, after summing unrounded fill fees. Confirm this partial-fill rounding against a
    real multi-fill order before live use.
    """
    if not isinstance(coefficients, (tuple, list)) or len(coefficients) != 2:
        raise ValueError("invalid Kalshi fee coefficients: expected (maker_coef, taker_coef)")
    maker, taker = map(_fill_decimal, coefficients)
    if maker < 0 or taker <= 0:
        raise ValueError("invalid Kalshi fee coefficients: maker must be nonnegative and taker positive")
    # A finite coefficient times a finite count can have over 600 integer digits. Every step before the
    # one cent ceiling must be exact: Inexact is trapped, so no precision limit can move a cent.
    exact = decimal_context(1024, trap_inexact=True)
    paid = raw = Decimal(0)
    zero_rate_maker_paid = False
    # Read every fill first: a caller's generator must run in the caller's own decimal context, never
    # under the Inexact trap below.
    rows = list(_fills(fills))
    try:
        with localcontext(exact):
            for price, count, is_taker, fee_cost in rows:
                try:
                    p = kalshi_tick_price(price)
                except ValueError as exc:
                    raise ValueError(f"invalid Kalshi fill for fee check: {exc}") from None
                n, fee = _fill_decimal(count), _fill_decimal(fee_cost)
                if (not 0 < p < 1 or n <= 0 or n != n.to_integral_value() or fee < 0
                        or not isinstance(is_taker, bool)):
                    raise ValueError("invalid Kalshi fill for fee check")
                zero_rate_maker_paid |= not is_taker and maker == 0 and fee != 0
                paid += fee
                raw += (taker if is_taker else maker) * n * p * (1 - p)
    except Inexact:
        raise ValueError("invalid Kalshi fills: the fee sum cannot be computed exactly") from None
    with localcontext(decimal_context(1024)):
        theoretical = raw.quantize(_CENT, rounding=ROUND_CEILING)
        return zero_rate_maker_paid or abs(paid - theoretical) > Decimal("0.0101")
