"""Venue fee, schedule and market-close registry (DuckDB).

Rules this module enforces:
* A fee that is unknown or unverified blocks the trade (`UnverifiedFeeError`); it never defaults to zero.
* General fee rows are append-only and point-in-time: a lookup sees rows effective and known by then.
* Kalshi fees use explicitly supplied series metadata and effective-dated history. Lookups do no I/O
  beyond the registry and never use a venue-wide Kalshi fee row. A series whose fee_multiplier is null
  (as KalshiData.series() reports an omitted multiplier) refuses; only a raw API record that omits the
  key means 1.
* Known limits, accepted: coefficients are floats (about 4e15 contracts before one could move a cent);
  the commission is returned as a float (exact cents only below about $9e13); register_kalshi_series
  trusts the caller's documented baseline time.
* Seeded numbers are transcribed from constants the owner already curated in the legacy modules;
  every row names its source. Venues without a sourced number are present but unverified.
"""
from __future__ import annotations

import math
import numbers
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_CEILING, Decimal, Inexact, localcontext
from functools import lru_cache

import duckdb
import exchange_calendars as xcals
import numpy as np
import pandas as pd

from valedia_trader.data_and_fees.kalshi_series_fees import (
    UnverifiedFeeError, decimal_context, kalshi_tick_price, resolve_series_fees, utc_instant,
    validate_series_record,
)

__all__ = ["VenueRegistry", "FeeBreakdown", "UnverifiedFeeError", "PreCloseAction", "REFRESH_PLAN",
           "SEED_FEES", "SEED_VENUES"]


@dataclass(frozen=True)
class FeeBreakdown:
    commission: float      # venue commission in currency
    extra: float           # spread mark-ups, gas and other fixed costs in currency
    total: float
    bps: float             # total as basis points of notional
    source: str
    as_of: date


@dataclass(frozen=True)
class PreCloseAction:
    must_flatten: bool
    reason: str
    minutes_to_close: float | None


# venue, asset class, calendar ("24x7" or an exchange_calendars code), timezone
SEED_VENUES = (
    ("alpaca", "equities_options", "XNYS", "America/New_York"),
    ("interactive_brokers", "equities_options_futures", "XNYS", "America/New_York"),
    ("tradier", "equities_options", "XNYS", "America/New_York"),
    ("binance", "crypto", "24x7", "UTC"),
    ("coinbase", "crypto", "24x7", "UTC"),
    ("bybit", "crypto", "24x7", "UTC"),
    ("hyperliquid", "crypto_perp_dex", "24x7", "UTC"),
    ("okx", "crypto", "24x7", "UTC"),
    ("kraken", "crypto", "24x7", "UTC"),
    ("defi_uniswap", "crypto_dex", "24x7", "UTC"),
    ("polymarket", "prediction", "24x7", "UTC"),
    ("kalshi", "prediction", "24x7", "UTC"),
    ("the_odds_api", "sportsbooks", "24x7", "UTC"),
)

# venue, product, model, maker, taker, extra_bps, fixed, source, as_of, url, verified
# model "bps": maker/taker in basis points of notional. "per_contract": currency per contract.
# model "kalshi_quadratic": fee = round_up_cent(multiplier * coef * contracts * P * (1 - P)). Kalshi itself
# computes this exactly in Decimal from the written price and coefficient and rounds up to the cent once.
SEED_FEES = (
    ("kraken", "spot", "bps", 16.0, 26.0, 0.0, 0.0, "src/fee_engine.py:STATIC_FEES['kraken']", "2026-03-13", None, True),
    ("coinbase", "spot", "bps", 40.0, 60.0, 50.0, 0.0, "src/fee_engine.py:STATIC_FEES['coinbase'] (spread 0.005)",
     "2026-03-13", None, True),
    ("alpaca", "equity", "bps", 0.0, 0.0, 0.0, 0.0, "src/fee_engine.py:STATIC_FEES['alpaca']", "2026-03-13", None, True),
    ("alpaca", "option", "per_contract", 0.65, 0.65, 0.0, 0.0,
     "src/fee_engine.py:STATIC_FEES['alpaca']['commission_options']", "2026-03-13", None, True),
    ("polymarket", "event_contract", "bps", 0.0, 0.0, 0.0, 0.01,
     "src/fee_engine.py:STATIC_FEES['polymarket'] (gas 0.01)", "2026-03-13", None, True),
    ("defi_uniswap", "swap", "bps", 30.0, 30.0, 0.0, 0.50,
     "src/fee_engine.py:STATIC_FEES['defi_uniswap'] (gas estimate 0.50)", "2026-03-13", None, True),
) + tuple(
    (venue, product, "bps", None, None, None, None, "unsourced: needs venue fee schedule", "1970-01-01", url, False)
    for venue, product, url in (
        ("interactive_brokers", "equity", "https://www.interactivebrokers.com/en/pricing/commissions-stocks.php"),
        ("interactive_brokers", "option", "https://www.interactivebrokers.com/en/pricing/commissions-options.php"),
        ("tradier", "equity", "https://tradier.com/individuals/pricing"),
        ("tradier", "option", "https://tradier.com/individuals/pricing"),
        ("alpaca", "equity_regulatory", "https://alpaca.markets/support/regulatory-fees"),
        ("binance", "spot", "https://www.binance.com/en/fee/schedule"),
        ("binance", "perp", "https://www.binance.com/en/fee/futureFee"),
        ("bybit", "spot", "https://www.bybit.com/en/help-center/article/Trading-Fee-Structure"),
        ("bybit", "perp", "https://www.bybit.com/en/help-center/article/Trading-Fee-Structure"),
        ("hyperliquid", "perp", "https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees"),
        ("okx", "spot", "https://www.okx.com/fees"),
        ("okx", "perp", "https://www.okx.com/fees"),
        ("kraken", "perp", "https://www.kraken.com/features/fee-schedule"),
        ("the_odds_api", "sportsbook_bet", "https://the-odds-api.com/liveapi/guides/v4/"),
    )
)

# Where each venue's authoritative fees come from, for a scheduled refresher. URLs only; nothing is fetched here.
REFRESH_PLAN = {
    "kalshi": {"kind": "api", "url": "https://api.elections.kalshi.com/trade-api/v2/series/fee_changes"},
    "kraken": {"kind": "api", "url": "https://api.kraken.com/0/private/TradeVolume"},
    "binance": {"kind": "api", "url": "https://api.binance.com/sapi/v1/asset/tradeFee"},
    "bybit": {"kind": "api", "url": "https://api.bybit.com/v5/account/fee-rate"},
    "okx": {"kind": "api", "url": "https://www.okx.com/api/v5/account/trade-fee"},
    "hyperliquid": {"kind": "api", "url": "https://api.hyperliquid.xyz/info (type=userFees)"},
    "coinbase": {"kind": "api", "url": "https://api.coinbase.com/api/v3/brokerage/transaction_summary"},
    "alpaca": {"kind": "page", "url": "https://alpaca.markets/support/regulatory-fees"},
    "interactive_brokers": {"kind": "page", "url": "https://www.interactivebrokers.com/en/pricing/commissions-home.php"},
    "tradier": {"kind": "page", "url": "https://tradier.com/individuals/pricing"},
    "polymarket": {"kind": "page", "url": "https://docs.polymarket.com/"},
    "the_odds_api": {"kind": "page", "url": "https://the-odds-api.com/liveapi/guides/v4/"},
}


def _utc(ts) -> pd.Timestamp:
    t = pd.Timestamp(ts)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _naive(ts) -> datetime:
    return _utc(ts).tz_localize(None).to_pydatetime()


_CENT = Decimal("0.01")


def _is_number(value) -> bool:
    """A real quantity: int or float (numpy numbers included), never a bool, a string or None."""
    return isinstance(value, numbers.Real) and not isinstance(value, (bool, np.bool_))


def _whole_contracts(quantity) -> bool:
    """Kalshi trades whole contracts: a finite count above zero with no fractional part."""
    try:
        return math.isfinite(quantity) and quantity > 0 and quantity == int(quantity)
    except (OverflowError, ValueError):
        return False


def _kalshi_price(price) -> Decimal:
    """A dollar price strictly between 0 and 1 as its exact 0.0001 tick (kalshi_tick_price).

    Only Python int, float and Decimal are accepted, as in fill_fee_mismatch; numpy scalars, strings and
    other Real subclasses refuse with ValueError. A float within 1e-12 of a tick snaps to it (1 - 0.7 is
    0.3000); any other price with more than 4 decimal places refuses."""
    return kalshi_tick_price(price)


def _kalshi_notional(count: Decimal, price: Decimal) -> float:
    """count x tick price in the module's own exact context, so a caller's decimal context never leaks in.

    Exact at prec 1024: a count has at most 309 digits and a tick price 4 places."""
    with localcontext(decimal_context(1024)):
        return float(count * price)


# Guard: a stored Kalshi record is plain JSON.
# State: the raw series and changes about to be copied. Values: dict, list, str, int, float, bool, None and
#   Decimal at any depth (the top-level series and each change may be any Mapping, the history a list or
#   tuple); anything else (a generator, a set, a tuple or a non-dict Mapping inside, a non-str key, a
#   cycle, more than _PLAIN_DEPTH container levels, shared sub-lists). Pre: every value is one of the plain
#   types, at most _PLAIN_DEPTH containers deep. Refusal: UnverifiedFeeError, so the copy never raises
#   TypeError and the old entry is dropped. Liveness: each container is walked once (memoised by id).
_PLAIN_SCALARS = (str, int, float, bool, type(None), Decimal)
_PLAIN_DEPTH = 63           # container levels in one record value: 63 are stored, 64 refuse


def _plain_height(value, level: int, path: str, heights: dict[int, int]) -> int:
    """Refuse a non-JSON value; return how many container levels it holds (0 for a scalar).

    `level` is the container level the value sits at (1 for a value of the record itself). `heights`
    memoises, by id, each container already walked, so a sub-list shared many times is walked once. It is
    written only after a full walk, so a cycle never hits it and refuses at the level limit."""
    if type(value) in _PLAIN_SCALARS:
        return 0
    if type(value) is dict:
        items = value.items()
    elif type(value) is list:
        items = enumerate(value)
    else:
        raise UnverifiedFeeError(
            f"Kalshi fee record holds a {type(value).__name__} at {path}; only plain JSON values are stored")
    if level > _PLAIN_DEPTH:
        raise UnverifiedFeeError(f"Kalshi fee record nested deeper than {_PLAIN_DEPTH} levels at {path}")
    height = heights.get(id(value))
    if height is None:
        height = 1
        for key, item in items:
            if type(value) is dict and type(key) is not str:
                raise UnverifiedFeeError(f"Kalshi fee record has a non-string key {key!r} at {path}")
            height = max(height, 1 + _plain_height(item, level + 1, f"{path}[{key!r}]", heights))
        heights[id(value)] = height
    if level - 1 + height > _PLAIN_DEPTH:      # a shared container reached again at a deeper level
        raise UnverifiedFeeError(f"Kalshi fee record nested deeper than {_PLAIN_DEPTH} levels at {path}")
    return height


def _require_plain_record(series: Mapping, fee_changes) -> None:
    """Every value in the series and each change is plain JSON (dict, list, str, int, float, bool, None,
    Decimal), at most _PLAIN_DEPTH container levels deep; the level limit also stops a cycle."""
    heights: dict[int, int] = {}
    for label, record in [("series", series)] + [(f"fee_changes[{i}]", c) for i, c in enumerate(fee_changes)]:
        for key, value in record.items():
            if type(key) is not str:
                raise UnverifiedFeeError(f"Kalshi fee record has a non-string key {key!r} in {label}")
            _plain_height(value, 1, f"{label}[{key!r}]", heights)


def _kalshi_fee(rate: float, count: Decimal, price: Decimal) -> float:
    """rate x count x P x (1 - P), computed exactly and rounded up to the cent once.

    Exact at prec 1024: the rate has at most 17 significant digits, the count at most 309, the price at
    most 18 decimal places (Decimal) or 17 significant digits down to 1e-340 (float), so the product
    needs under 700 digits and never rounds before the ceiling. Inexact is trapped anyway, so a count
    or price outside those bounds refuses instead of rounding.
    """
    try:
        with localcontext(decimal_context(1024, trap_inexact=True)):
            raw = Decimal(repr(float(rate))) * count * price * (1 - price)
    except Inexact:
        raise ValueError("the Kalshi fee cannot be computed exactly") from None
    with localcontext(decimal_context(1024)):
        fee = raw.quantize(_CENT, rounding=ROUND_CEILING)
    commission = float(fee)
    if not math.isfinite(commission):
        raise ValueError("the Kalshi fee needs a finite fee amount")
    return commission


@lru_cache(maxsize=8)
def _calendar(code: str):
    return xcals.get_calendar(code)


class VenueRegistry:
    def __init__(self, path: str = ":memory:", seed: bool = True) -> None:
        self._kalshi_schedules: dict[str, tuple[dict, list[dict], datetime, bool]] = {}
        self._db = duckdb.connect(path)
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS venues (venue TEXT PRIMARY KEY, asset_class TEXT, calendar TEXT, tz TEXT);
            CREATE TABLE IF NOT EXISTS fees (venue TEXT, product TEXT, model TEXT, maker DOUBLE, taker DOUBLE,
                extra_bps DOUBLE, fixed DOUBLE, multiplier DOUBLE, effective_from TIMESTAMP, known_at TIMESTAMP,
                source TEXT, source_url TEXT, as_of DATE, verified BOOLEAN);
            CREATE TABLE IF NOT EXISTS funding (venue TEXT, symbol TEXT, interval_hours DOUBLE, rate DOUBLE,
                observed_at TIMESTAMP, source TEXT);
            CREATE TABLE IF NOT EXISTS maintenance (venue TEXT, start_at TIMESTAMP, end_at TIMESTAMP, reason TEXT);
        """)
        if seed and self._db.execute("SELECT COUNT(*) FROM venues").fetchone()[0] == 0:
            self._db.executemany("INSERT INTO venues VALUES (?, ?, ?, ?)", SEED_VENUES)
            for venue, product, model, maker, taker, extra, fixed, source, as_of, url, verified in SEED_FEES:
                stamp = datetime.fromisoformat(as_of)
                self._db.execute("INSERT INTO fees VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                 (venue, product, model, maker, taker, extra, fixed, 1.0, stamp, stamp, source, url,
                                  date.fromisoformat(as_of), verified))

    def close(self) -> None:
        self._db.close()

    # ------------------------------------------------------------------ venues
    def venues(self) -> list[str]:
        return [r[0] for r in self._db.execute("SELECT venue FROM venues ORDER BY venue").fetchall()]

    def _venue(self, venue: str) -> tuple[str, str]:
        row = self._db.execute("SELECT calendar, tz FROM venues WHERE venue = ?", (venue,)).fetchone()
        if row is None:
            raise KeyError(f"unknown venue '{venue}'")
        return row

    # ------------------------------------------------------------------ fees
    def register_kalshi_series(self, series: dict, fee_changes: list[dict], *,
                               effective_from: datetime | str) -> None:
        """Register raw fields for a baseline with an independently documented effective time.

        effective_from is a timezone-aware datetime or an ISO string with an offset; a date alone
        refuses. A series whose fee_multiplier is null refuses (see load_kalshi_series). A record that
        fails validation raises and removes any earlier entry for the same ticker."""
        self._store_kalshi_series(series, fee_changes, effective_from, documented_baseline=True)

    def load_kalshi_series(self, series: dict, fee_changes: list[dict], *,
                           observed_at: datetime | str) -> None:
        """Load an already-read raw series snapshot and fee history for this registry instance.

        Use the snapshot's observation time as a timezone-aware datetime or an ISO string with an offset
        (a date alone refuses), and pass the raw API record. A series whose fee_multiplier is null
        refuses, which includes KalshiData.series() output for a series that omits the multiplier; only a
        raw record that omits the key means 1. A date-only lookup is at UTC midnight and cannot look
        ahead to a snapshot later that day. A fee change scheduled after observed_at needs a new observation.
        A record that fails validation raises and removes any earlier entry for the same ticker.
        """
        self._store_kalshi_series(series, fee_changes, observed_at, documented_baseline=False)

    def _store_kalshi_series(self, series: dict, fee_changes: list[dict], effective_from: datetime | str, *,
                             documented_baseline: bool) -> None:
        ticker = series.get("ticker") if isinstance(series, Mapping) else None
        if not isinstance(ticker, str) or not ticker.strip():
            raise UnverifiedFeeError("missing Kalshi series ticker")
        # A refresh that fails validation drops the old entry: a stale schedule must not keep pricing.
        try:
            validate_series_record(series, fee_changes, effective_from=effective_from,
                                   documented_baseline=documented_baseline)
            _require_plain_record(series, fee_changes)       # so the copy below can never fail
            # Plain dict copies, so any Mapping (a read-only view included) can be stored and resolved.
            stored = deepcopy((dict(series), [dict(change) for change in fee_changes],
                               utc_instant(effective_from, require_offset=True), documented_baseline))
        except Exception:
            self._kalshi_schedules.pop(ticker, None)
            raise
        self._kalshi_schedules[ticker] = stored

    def upsert_fee(self, venue: str, product: str, model: str, maker: float | None, taker: float | None, *,
                   effective_from, source: str, as_of, extra_bps: float | None = 0.0, fixed: float | None = 0.0,
                   multiplier: float = 1.0, source_url: str | None = None, verified: bool = False,
                   known_at=None) -> None:
        """Append a fee row. History is never rewritten; the newest applicable row wins a lookup."""
        self._venue(venue)
        if venue == "kalshi":
            raise ValueError("Kalshi fees require register_kalshi_series or load_kalshi_series")
        if model not in ("bps", "per_contract", "kalshi_quadratic"):
            raise ValueError("model must be 'bps', 'per_contract' or 'kalshi_quadratic'")
        if not source or not source.strip():
            raise ValueError("every fee row needs a source")
        if verified and any(v is None or not math.isfinite(v) for v in (maker, taker)):
            raise ValueError("a verified row needs finite maker and taker values")
        known = _naive(known_at) if known_at is not None else datetime.now(timezone.utc).replace(tzinfo=None)
        self._db.execute("INSERT INTO fees VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (venue, product, model, maker, taker, extra_bps, fixed, multiplier, _naive(effective_from),
                          known, source, source_url, pd.Timestamp(as_of).date(), verified))

    def _fee_row(self, venue: str, product: str, as_of) -> tuple:
        self._venue(venue)
        ts = datetime.now(timezone.utc).replace(tzinfo=None) if as_of is None else _naive(as_of)
        row = self._db.execute(
            "SELECT model, maker, taker, extra_bps, fixed, multiplier, source, as_of, verified FROM fees "
            "WHERE venue = ? AND product = ? AND effective_from <= ? AND known_at <= ? "
            "ORDER BY effective_from DESC, known_at DESC LIMIT 1", (venue, product, ts, ts)).fetchone()
        if row is None:
            raise UnverifiedFeeError(f"no fee row for {venue}/{product} as of {ts:%Y-%m-%d}")
        if not row[8] or any(v is None for v in row[1:5]):
            raise UnverifiedFeeError(f"fee for {venue}/{product} is unverified ({row[6]})")
        return row

    def fee_for(self, venue: str, product: str, liquidity: str, *, notional: float | None = None,
                quantity: float | None = None, price: float | None = None, as_of=None,
                series_ticker: str | None = None) -> FeeBreakdown:
        """Fee for one fill. `liquidity` is 'maker' or 'taker'. bps models need `notional`; per_contract
        needs `quantity`. Every venue but Kalshi runs exactly main's code. Kalshi event contracts need a
        registered `series_ticker`, a whole positive number of contracts (int or float, never a bool) and
        a dollar price in (0, 1) given as a Python int, float or Decimal (numpy scalars refuse: a float32
        0.1 is not 0.1) on a 0.0001 tick; a float within 1e-12 of a tick snaps to it (1 - 0.7 is 0.3000). A date-only `as_of` on a day a fee change takes effect refuses. For Kalshi, the
        breakdown date records the lookup date."""
        if liquidity not in ("maker", "taker"):
            raise ValueError("liquidity must be 'maker' or 'taker'")
        if venue == "kalshi":
            self._venue(venue)
            if (product != "event_contract" or not isinstance(series_ticker, str)
                    or series_ticker not in self._kalshi_schedules):
                raise UnverifiedFeeError(f"no Kalshi fee schedule for {product}/{series_ticker}")
            series, changes, baseline, documented_baseline = self._kalshi_schedules[series_ticker]
            when = datetime.now(timezone.utc) if as_of is None else utc_instant(as_of)
            # Pass as_of itself, so the resolver can tell a date-only lookup from a midnight timestamp.
            maker, taker = resolve_series_fees(series, changes, as_of=when if as_of is None else as_of,
                                              effective_from=baseline,
                                              documented_baseline=documented_baseline)
            model, extra_bps, fixed, mult = "kalshi_quadratic", 0.0, 0.0, 1.0
            source, row_as_of = f"Kalshi series {series_ticker} fee schedule", when.date()
        else:
            model, maker, taker, extra_bps, fixed, mult, source, row_as_of, _ = self._fee_row(venue, product, as_of)
        rate = maker if liquidity == "maker" else taker
        if model == "bps":
            if notional is None or not math.isfinite(notional) or notional < 0:
                raise ValueError("a bps fee needs a non-negative notional")
            commission, extra = notional * rate * 1e-4, notional * extra_bps * 1e-4 + fixed
        elif model == "per_contract":
            if quantity is None or quantity < 0:
                raise ValueError("a per-contract fee needs a non-negative quantity")
            commission, extra = quantity * rate, fixed
            notional = notional if notional is not None else float("nan")
        elif venue == "kalshi":
            if not _is_number(quantity) or not _whole_contracts(quantity):
                raise ValueError("the Kalshi fee needs a whole, positive number of contracts")
            exact_price = _kalshi_price(price)
            count = Decimal(int(quantity))
            commission = _kalshi_fee(rate, count, exact_price)
            extra = fixed
            notional = _kalshi_notional(count, exact_price)
        else:                                   # non-Kalshi venue on the quadratic model: main's code
            if quantity is None or quantity < 0 or price is None or not 0.0 < price < 1.0:
                raise ValueError("the Kalshi fee needs contracts and a price strictly between 0 and 1")
            raw = mult * rate * quantity * price * (1.0 - price)
            commission, extra = math.ceil(raw * 100.0 - 1e-9) / 100.0 if raw > 0 else 0.0, fixed
            notional = quantity * price
        total = commission + extra
        bps = total / notional * 1e4 if notional and math.isfinite(notional) and notional > 0 else float("nan")
        return FeeBreakdown(float(commission), float(extra), float(total), float(bps), source, row_as_of)

    def round_trip_cost_bps(self, venue: str, product: str, notional: float, *, liquidity_in: str = "taker",
                            liquidity_out: str = "taker", quantity: float | None = None,
                            price: float | None = None, as_of=None, series_ticker: str | None = None) -> float:
        """Entry plus exit fees as basis points of notional."""
        if venue == "kalshi" and as_of is None:
            as_of = datetime.now(timezone.utc)
        a = self.fee_for(venue, product, liquidity_in, notional=notional, quantity=quantity,
                         price=price, as_of=as_of, series_ticker=series_ticker)
        b = self.fee_for(venue, product, liquidity_out, notional=notional, quantity=quantity,
                         price=price, as_of=as_of, series_ticker=series_ticker)
        if venue != "kalshi":                   # every other venue keeps main's base unchanged
            base = notional if notional else (quantity or 0.0) * (price or 0.0)
        elif notional is not None and type(notional) not in (int, float, Decimal):
            raise ValueError("round trip needs a finite, positive notional given as a Python int, float or Decimal")
        elif notional:
            try:
                base = float(notional)
            except OverflowError:
                raise ValueError("round trip needs a finite, positive notional") from None
            if not math.isfinite(base):
                raise ValueError("round trip needs a finite, positive notional")
        elif quantity is None or price is None:
            base = 0.0
        else:                                   # both legs already validated quantity and price
            base = _kalshi_notional(Decimal(int(quantity)), kalshi_tick_price(price))   # the snapped tick
        if base <= 0:
            raise ValueError("round trip needs a positive notional")
        return (a.total + b.total) / base * 1e4

    def stale_fees(self, max_age_days: int, today=None) -> pd.DataFrame:
        """Verified fee rows whose source date is older than `max_age_days` (candidates for refresh)."""
        today = pd.Timestamp(today if today is not None else datetime.now(timezone.utc).date()).date()
        df = self._db.execute(
            "SELECT venue, product, source, as_of FROM fees f WHERE venue <> 'kalshi' AND verified "
            "AND known_at = (SELECT MAX(known_at) "
            "FROM fees g WHERE g.venue = f.venue AND g.product = f.product) ORDER BY venue, product").df()
        df["age_days"] = [(today - pd.Timestamp(d).date()).days for d in df["as_of"]]
        return df[df["age_days"] > max_age_days].reset_index(drop=True)

    def unverified(self) -> list[tuple[str, str]]:
        """(venue, product) pairs whose latest row is unverified: lookups for these fail closed."""
        rows = self._db.execute(
            "SELECT venue, product FROM fees f WHERE venue <> 'kalshi' AND known_at = (SELECT MAX(known_at) "
            "FROM fees g WHERE "
            "g.venue = f.venue AND g.product = f.product) AND NOT verified ORDER BY venue, product").fetchall()
        return [(v, p) for v, p in rows]

    # ------------------------------------------------------------------ funding
    def record_funding(self, venue: str, symbol: str, interval_hours: float, rate: float, observed_at,
                       source: str) -> None:
        self._venue(venue)
        if interval_hours <= 0 or not math.isfinite(rate) or not source:
            raise ValueError("funding needs a positive interval, a finite rate and a source")
        self._db.execute("INSERT INTO funding VALUES (?,?,?,?,?,?)",
                         (venue, symbol, interval_hours, rate, _naive(observed_at), source))

    def funding_cost(self, venue: str, symbol: str, notional: float, hours: float, as_of=None) -> float:
        """Funding paid by a long of `notional` held `hours`, using the last rate observed at or before
        `as_of` (negative = received). Raises if no rate is known: funding is never assumed to be zero."""
        ts = datetime.now(timezone.utc).replace(tzinfo=None) if as_of is None else _naive(as_of)
        row = self._db.execute("SELECT interval_hours, rate FROM funding WHERE venue = ? AND symbol = ? AND "
                               "observed_at <= ? ORDER BY observed_at DESC LIMIT 1", (venue, symbol, ts)).fetchone()
        if row is None:
            raise UnverifiedFeeError(f"no funding rate known for {venue}/{symbol} as of {ts:%Y-%m-%d %H:%M}")
        return notional * row[1] * hours / row[0]

    # ------------------------------------------------------------------ sessions
    def add_maintenance(self, venue: str, start_at, end_at, reason: str) -> None:
        self._venue(venue)
        if _utc(end_at) <= _utc(start_at):
            raise ValueError("maintenance window must end after it starts")
        self._db.execute("INSERT INTO maintenance VALUES (?,?,?,?)", (venue, _naive(start_at), _naive(end_at), reason))

    def _maintenance(self, venue: str, ts: pd.Timestamp, upcoming: bool) -> tuple | None:
        t = _naive(ts)
        if upcoming:
            return self._db.execute("SELECT start_at, end_at, reason FROM maintenance WHERE venue = ? AND "
                                    "end_at > ? ORDER BY start_at LIMIT 1", (venue, t)).fetchone()
        return self._db.execute("SELECT start_at, end_at, reason FROM maintenance WHERE venue = ? AND "
                                "start_at <= ? AND end_at > ? LIMIT 1", (venue, t, t)).fetchone()

    def is_open(self, venue: str, ts) -> bool:
        """True if the venue is in its regular session at `ts` (and not in a maintenance window)."""
        cal, _ = self._venue(venue)
        t = _utc(ts)
        if self._maintenance(venue, t, upcoming=False) is not None:
            return False
        return True if cal == "24x7" else bool(_calendar(cal).is_open_on_minute(t.floor("min")))

    def next_close(self, venue: str, ts) -> pd.Timestamp | None:
        """Next moment trading stops: the session close (holidays and early closes included) or the
        start of the next maintenance window. None for a 24x7 venue with nothing scheduled."""
        cal, _ = self._venue(venue)
        t = _utc(ts)
        nxt = self._maintenance(venue, t, upcoming=True)
        maint = pd.Timestamp(nxt[0], tz="UTC") if nxt is not None and pd.Timestamp(nxt[0], tz="UTC") > t else None
        if cal == "24x7":
            return maint
        close = _calendar(cal).next_close(t.floor("min"))
        return min(close, maint) if maint is not None else close

    def time_to_close(self, venue: str, ts) -> timedelta | None:
        nxt = self.next_close(venue, ts)
        return None if nxt is None else (nxt - _utc(ts)).to_pytimedelta()

    def pre_close_action(self, venue: str, ts, flatten_minutes_before_close: float = 15.0,
                         market_close=None) -> PreCloseAction:
        """Should positions be flattened or hedged now so nothing is trapped over a close, a settlement
        halt or maintenance? `market_close` supplies a per-market deadline (event contract, game start)."""
        if flatten_minutes_before_close < 0:
            raise ValueError("flatten window must be non-negative")
        t = _utc(ts)
        deadlines = [d for d in (self.next_close(venue, t), None if market_close is None else _utc(market_close))
                     if d is not None]
        if not self.is_open(venue, t):
            return PreCloseAction(False, "venue closed: nothing can be traded now", None)
        if not deadlines:
            return PreCloseAction(False, "no close scheduled", None)
        minutes = (min(deadlines) - t).total_seconds() / 60.0
        if minutes <= flatten_minutes_before_close:
            return PreCloseAction(True, f"{minutes:.1f} min to close (window {flatten_minutes_before_close:g})",
                                  minutes)
        return PreCloseAction(False, "outside the pre-close window", minutes)
