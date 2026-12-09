"""Resolve recorded Kalshi series fee schedules and check fills for one order."""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, time, timezone
from decimal import ROUND_CEILING, Context, Decimal, localcontext
from sys import float_info
from typing import NamedTuple

from valedia_trader.core import legacy


class UnverifiedFeeError(LookupError):
    """No verified fee applies. Callers must treat this as 'do not trade'."""


class FeeCoefficients(NamedTuple):
    maker_coef: float
    taker_coef: float


_FEE_TYPES = ("quadratic", "quadratic_with_maker_fees", "quadratic_with_combo_maker_fees")
_MAX_FILL_NUMBER = Decimal(str(float_info.max))
_CENT = Decimal("0.01")
_COEF_CONTEXT = Context(prec=60)


class _Schedule(NamedTuple):
    fee_type: str
    multiplier: int | float
    coefficients: FeeCoefficients


def utc_instant(value: date | str, *, require_offset: bool = False) -> datetime:
    """Normalize offset-aware timestamps to UTC. Dates alone mean midnight UTC."""
    try:
        if isinstance(value, (date, str)):
            if not require_offset and not isinstance(value, datetime):
                try:
                    day = date.fromisoformat(value) if isinstance(value, str) else value
                except ValueError:
                    pass
                else:
                    return datetime.combine(day, time.min, tzinfo=timezone.utc)
            stamp = datetime.fromisoformat(str(value))
            if stamp.tzinfo is not None:
                return stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise UnverifiedFeeError("invalid Kalshi fee timestamp or missing UTC offset")


def validate_series_record(series: Mapping, fee_changes: Sequence[Mapping], *, effective_from: date | str) -> str:
    """Check everything about a series record that does not depend on the lookup time; return its ticker.

    Refuses a missing ticker, a malformed snapshot schedule, an invalid baseline time and a malformed,
    foreign, offset-free or duplicated fee-change time. A change's own fee fields are checked when a
    lookup needs that change.
    """
    return _parse_record(series, fee_changes, effective_from)[0]


def _parse_record(series: Mapping, fee_changes: Sequence[Mapping], effective_from: date | str,
                  ) -> tuple[str, _Schedule, datetime, dict[datetime, Mapping]]:
    ticker = series.get("ticker") if isinstance(series, Mapping) else None
    if not isinstance(ticker, str) or not ticker.strip():
        raise UnverifiedFeeError("missing Kalshi series ticker")
    snapshot = _validate_schedule(series, ticker, default_multiplier=1)
    baseline = utc_instant(effective_from)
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
    return ticker, snapshot, baseline, by_time


def resolve_series_fees(series: Mapping, fee_changes: Sequence[Mapping], *, as_of: date | str,
                        effective_from: date | str, documented_baseline: bool = False) -> FeeCoefficients:
    """Resolve the fee fields in a series record and its historical changes.

    By default effective_from is the time the snapshot was observed. The change in force at that
    instant must agree with the snapshot; if it does not, an unrecorded change lies between them, so
    every lookup from that change on refuses. From the observation on, the active change must also
    agree with the snapshot. Set documented_baseline for a record whose start time is independently
    known: it supersedes older history from that time, and a change at exactly that time must agree
    with it. Changes apply inclusively from scheduled_ts, which needs a UTC offset. Date-only lookup and
    baseline inputs mean midnight UTC, which can precede a snapshot observed later that same day.
    A missing fee_multiplier key in the raw series record means 1. Null or a missing multiplier on a
    change leaves the applicable schedule unverified.
    """
    ticker, snapshot, baseline, by_time = _parse_record(series, fee_changes, effective_from)
    when = utc_instant(as_of)

    in_force = max((effective for effective in by_time if effective <= baseline), default=None)
    if (in_force is not None and in_force <= when
            and (not documented_baseline or in_force == baseline)):
        _require_agreement(ticker, snapshot, in_force, by_time[in_force])

    active = max((effective for effective in by_time if effective <= when), default=None)
    if active is None:
        if when < baseline:
            raise UnverifiedFeeError(f"no historical Kalshi fee schedule for {ticker} at {when.isoformat()}")
        return snapshot.coefficients
    if documented_baseline and active < baseline <= when:
        return snapshot.coefficients
    if not documented_baseline and when >= baseline:
        return _require_agreement(ticker, snapshot, active, by_time[active]).coefficients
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


def _fill_decimal(value: int | float | Decimal) -> Decimal:
    if type(value) not in (int, float, Decimal):
        raise ValueError("invalid Kalshi fill or coefficient: expected a number")
    amount = value if isinstance(value, Decimal) else Decimal(str(value))
    if not amount.is_finite() or amount.copy_abs() > _MAX_FILL_NUMBER:
        raise ValueError("invalid Kalshi fill or coefficient: expected a finite, representable number")
    return amount


def _fills(fills: Iterable[tuple[float, float, bool, float]]):
    if fills is None or isinstance(fills, (str, bytes, Mapping)):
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
    contracts. Round up to the cent once per order, after summing unrounded fill fees. Confirm this
    partial-fill rounding against a real multi-fill order before live use.
    """
    if not isinstance(coefficients, (tuple, list)) or len(coefficients) != 2:
        raise ValueError("invalid Kalshi fee coefficients: expected (maker_coef, taker_coef)")
    maker, taker = map(_fill_decimal, coefficients)
    if maker < 0 or taker <= 0:
        raise ValueError("invalid Kalshi fee coefficients: maker must be nonnegative and taker positive")
    # A finite coefficient times a finite count can have over 600 integer digits.
    with localcontext(Context(prec=1024)):
        paid = raw = Decimal(0)
        zero_rate_maker_paid = False
        for price, count, is_taker, fee_cost in _fills(fills):
            p, n, fee = map(_fill_decimal, (price, count, fee_cost))
            if not 0 < p < 1 or n <= 0 or n != n.to_integral_value() or not isinstance(is_taker, bool):
                raise ValueError("invalid Kalshi fill for fee check")
            zero_rate_maker_paid |= not is_taker and maker == 0 and fee != 0
            paid += fee
            raw += (taker if is_taker else maker) * n * p * (1 - p)
        theoretical = raw.quantize(_CENT, rounding=ROUND_CEILING)
        return zero_rate_maker_paid or abs(paid - theoretical) > Decimal("0.0101")
