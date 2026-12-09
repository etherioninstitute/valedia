"""The locked "copying the leaders" test: buy one contract after a Polymarket leader's new position, at the first
price the market recorded for that outcome after the hour, hold it to the resolution, pay three cents, see what is
left.

The specification is docs/research/2026-11-17-copying-leaders-prediction.md (committed as 10ad062, its stated time
corrected in 12a4454, amended in dec8dd7 and again in a7b9379 before any data: the follower's price is the price of
the FIRST point of the outcome token's public price history whose timestamp is at or after T = t1 + 1 hour, asked
for over [T, T + 12 hours), at a grain of three hours or finer (resolution_seconds 0 to 10,800; a tie on time: the
finer grain), and never a point at or after the market's resolution time, which the program takes from the
`resolved_at` of /v2/resolutions).

    python -m valedia_trader.research_loop.copy_leaders pull --phase 1|2 [--store FILE] [--leave-out W ...]
        [--max-memory-mb MB] [--max-store-gb GB] [--min-free-gb GB]
    python -m valedia_trader.research_loop.copy_leaders develop [--store FILE] [--out-dir DIR] [--leave-out W ...]
    python -m valedia_trader.research_loop.copy_leaders sealed  --i-am-opening-the-sealed-period [--store FILE]
        [--out-dir DIR] [--develop-file FILE] [--leave-out W ...]
    python -m valedia_trader.research_loop.copy_leaders reread-resolutions [--store FILE]

Rules the code holds:

* The fifth amendment (f40bc41). The resolutions route answers in two shapes; the reader reads both (see
  pd.validate_resolution): a row of the oracle's shape (it carries a `price`) with status resolved and a price of
  exactly 10**18, 0 or 5 * 10**17 pays the first outcome, the second, or half each, at its `last_update_timestamp`;
  every other such row is no known resolution, with its own reason. `reread-resolutions` reads a store's stored rows
  again as they were received (the `raw` column), with no request, and sets for each row of the oracle's shape the
  status, payouts, resolved_at and resolved_ts the rule gives, in transactions of REREAD_CHUNK rows, a line every
  REREAD_EVERY rows, a final count by reading, and the marker `resolution_reading` in `meta` (it changes no `raw`, no
  other table, no row of the reported shape; stopped, it is run again; a second complete run changes nothing). A
  pull that stores rows of the oracle's shape in a store that held none keeps that marker's counts itself; in a
  store that holds such rows from before the rule, it makes no marker. Phase 2, `develop` and `sealed` refuse in
  words a store with rows of the oracle's shape not read under the rule (or a marker whose counts are not the
  store's rows); `develop` and `sealed` also refuse a store whose plan is older than its reading, and phase 2 makes
  the plan again from the stored trades and resolutions, keeps every price window already read that the new plan
  holds (never asked again), reads the new ones and says how many it kept and leaves unused. Every output's
  provenance carries the counts and whether the plan was made after the reading.

* The pull has two phases. Phase 1: the two profit boards ONCE (the candidate set, stored with its read time; a later
  pull never reads the boards into the same store), every candidate's full trade history, and the resolution of
  every traded condition (twenty ids a request, one answer word per id; a request the service refuses with HTTP 400
  is asked again in halves down to single ids, a single id whose 400 says that id is invalid (pd.refuses_id) is answered "refused", its walk finishes (a single
  id's 400 of any other shape is a failure: it stays unfinished), and
  the pull prints one line a refused request with the counts of ids asked, answered and refused, never an id: the
  fourth amendment, b55bc88). Phase 2 refuses while phase 1 is
  unfinished; it computes from phase 1 the leaders of every month (standing uses only what precedes the month) and
  their new positions that pass the entry tests, records that plan, and reads for exactly those positions the
  price windows [t1 + 1 h, +12 h), [t1 + 6 h, +12 h) and [t1 + 24 h, +12 h); then, only for positions whose first
  usable point after the hour has a grain of five minutes or finer, [t1 + 10 min, +12 h). Each step says first what
  it is about to do (the number of pages of a wallet is not known in advance; the phase-2 estimate uses the pace
  measured in phase 1, kept in the store as `pull_pace`); then in phase 1 one line per finished walk and a running
  line every 100 pages of a long walk with the process's memory; in phase 2 a counter only (price windows finished
  of windows planned, points stored, seconds, memory) every 500 windows and at the end, never a token, a window's
  time or a wallet (a failed window is named by its number); and the totals and what is unfinished; every line is
  flushed.
  Raw JSON is kept beside the parsed columns with the time of each read. A walk reaches the store page by page, in
  one transaction committed only when its last page is stored, so the process holds one page at a time (a walk's
  identities, for its repeats and conflicts, sit in a temporary table on disk, never in the store's file); a walk
  that does not finish (an error after the retries, a kill, the memory guard) leaves no row of its own and stays
  marked started, and a re-run starts it again from its first page (the service's specification does not say a
  cursor stays valid across a restart). A wallet whose trades reach the reader's limit of 5,000 pages ends with the
  status `page_limit`, keeps no row, is not read again, and the pull goes on; phase 2, `develop` and `sealed` refuse
  until it is named with --leave-out (the refusal prints the exact list), and it is then left out and named
  (third amendment, 27cde89). The page limit is for wallets' trade walks only: a price window or a resolutions batch
  past it stays unfinished like any failed walk, the pull ends incomplete (exit 3) and the 10-minute step waits.
  Above --max-memory-mb (1,500 by default) of resident memory, read after every page, the pull stops itself
  cleanly. A second pull asks only for what is missing.
* The reads of the store work wallet by wallet in memory that does not grow with the store (T47c): the planning
  step of phase 2, `develop` and `sealed` read a wallet's trades through a cursor, once in the order stored (the
  wallet's markets and their tokens) and once in time order, folding them into the small state the rule needs (the
  holdings and cost by token, realized profit, resolved positions, shares and sells by calendar month, the new
  positions found), and read a price window's points only when it is used. Each prints one flushed line a wallet
  (its number of the total, its first ten characters, rows read, seconds, memory); --max-memory-mb (1,500 by
  default) is checked at each wallet and stops the step with nothing written. `sealed` stops for memory only
  BEFORE its claim (while it recomputes the development result), with the period not spent; after the claim it
  never stops for memory (stopping there would spend the period without a result): it prints an alert in capitals
  at the wallet where the limit was passed and goes on to its result. Right before the claim it prints the peak
  memory the development recomputation needed, so the figure is seen before the period is spent.
* While a pull runs, nothing else reads the store. The pull holds an exclusive advisory lock (flock) on the file
  STORE.lock beside the store for its whole life (the kernel releases it if the process dies); a second pull,
  `develop` and `sealed` take it without waiting and refuse in words: "a pull is running on this store". The pull's
  first line says it too: never copy the store file while a pull runs (a copy made alone mid-walk, without its
  rollback journal, can show part of an unfinished walk); to copy it, stop the pull or use SQLite's own backup
  (`sqlite3 STORE ".backup COPY"`). `develop` and `sealed` refuse a store that fails SQLite's PRAGMA quick_check:
  every page, record and the free list, not whether each index matches its table. It reads the whole file once,
  about 1.1 s a GB measured on a 2 GB synthetic store in memory, so about 30 s on a 30 GB store (at least the time
  to read 30 GB from its disk); the full integrity_check took 4.5 s a GB (about 2.3 minutes on 30 GB), hence the
  quick form. SQLite's temporary files (a walk's identities, the end-of-walk numbering) go to the folder
  STORE.pull-tmp beside the store, made by the pull, removed at its end and, after a kill, at the next start; the
  end-of-walk numbering is done in chunks of RENUMBER_CHUNK rows, so its temporary space does not grow with the
  walk.
* Where the store lives and how big it may get. The default store is valedia-data/polymarket/copy_leaders.sqlite
  beside the repository, on the repository's own disk. From the command line a pull refuses, with nothing
  written, a store inside the repository (the nightly backup copies the repository) or on another disk (an
  unmounted drive's empty /Volumes folder sits on the internal disk). It refuses to start when the store, with its
  journal, is already above --max-store-gb (MAX_STORE_GB) or its disk has less free space than --min-free-gb
  (MIN_FREE_GB), and it stops itself as it does for memory when either is crossed (both read after every page):
  the walk in progress is left unfinished with no row kept. A store never shrinks by itself; a new pull asks only
  for what is missing.
* The period wall. Development is every month up to June 2026; sealed is July to October 2026. `develop` reads only
  trades before 2026-07-01 plus one day (the 24-hour purchase sums of 30 June's positions), the resolutions of the
  conditions so read, and the price windows of development positions only. A leader's standing for month M uses only
  trades and resolutions before M began. `sealed` needs the flag and the development file with its hash; before
  its marker it checks from bookkeeping tables alone that phase 1 finished and that every sealed window of the plan
  was pulled, then recomputes the development result from THIS store and goes on only when that recomputed result
  passed and the given file equals it byte for byte. The sealed period is spent once per store: the store carries
  its own id and its own sealed marker, written and committed in the store BEFORE any sealed row is read (the
  output folder's marker is a second sign). Output folders default to one named for the store's id. The claim is
  one atomic act: an immediate write lock and a plain insert of the marker that fails if the key exists, so of two
  runs started together exactly one goes on. The marker's key present, whatever its value, means spent. The id is
  written once, by the pull that makes the store; `develop` and `sealed` never write one and refuse a store without
  a well-formed id. On opening, both refuse, in words and with nothing written, a store that is not of the
  program's own shape: exactly the tables, indexes and key constraints the pull creates (no other table, no
  trigger), at most one `store_id` row and at most one marker row. The limit that remains: a byte copy of a store
  made before its sealed run can be run again whenever the original's sealed run used an output folder other than
  the default one, in the same repository too; the default folder's marker protects only against a run after one
  that used the default folder. So the lead keeps one store and records the sealed run in the project's ledger.
* What a development run reads (and the recomputation inside `sealed`, before its claim): the candidates' trades
  before 2026-07-01, plus the trades of 1 July only in tokens the wallet bought on 30 June (the 24-hour purchase sum
  of a 30 June position); the resolutions of every market a candidate traded before 2026-07-01 (and of the markets
  of those 1 July trades), selected in the query, those dated in the sealed period included; of these, only those a
  development position or a development standing needs are used (a development position's outcome and the 45-day
  test; a standing for month M uses only resolutions before M began); the price windows of development positions
  only. A resolution, price point or trade of a market that only sealed positions touch is never fetched before
  the claim; bookkeeping checks are counting queries. The development output prints the counts of set-aside rows
  of only those walks and windows (a trade row dated on or after 1 July left out, an undated one counted); the
  sealed output prints those of the whole store.
* Money is whole cents decided on integers: trade cash is exact micro-dollars, a standing and a 24-hour sum are
  rounded to cents half up, a follower's price is rounded to the cent half up; means are computed at the end.
* The event (Polymarket's event slug) is the unit of the resampling. Every left-out wallet, month, position, price
  point and row is counted by reason.
"""
from __future__ import annotations

import argparse
import calendar
import contextlib
import fcntl
import hashlib
import http.client
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import time
import uuid
from bisect import bisect_left
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from pathlib import Path
from typing import NamedTuple

import numpy as np

from valedia_trader.research_loop import REPO
from valedia_trader.venues import polymarket_data as pd

UTC = timezone.utc
PREDICTION_COMMIT = "10ad062"
TIME_CORRECTION_COMMIT = "12a4454"
AMENDMENT_COMMIT = "dec8dd7"
SECOND_AMENDMENT_COMMIT = "a7b9379"
PREDICTION_DOC = "docs/research/2026-11-17-copying-leaders-prediction.md"

SEED = 20261117
RESAMPLES = 2000
RESAMPLE_CHUNK = 100                      # resamples drawn per call: fixed, so the random stream does not depend on size
P_LIMIT = Fraction(5, 100)
COST_CENTS = 3                            # Webull's 0.02 on a purchase plus 0.01 for another venue at another moment
SEALED_MIN_TRADES, SEALED_MIN_EVENTS = 200, 100
NOTE = "information: decides nothing"

DAY, HOUR = 86400, 3600
LOOKBACK_MONTHS = 3
MIN_RESOLVED = 30
MAX_SHARES_PER_DOLLAR = 20                # fewer than this many shares traded per dollar of profit
TOP_N, MIN_LEADERS = 10, 3
NEW_WINDOW = 30 * DAY                     # no holding of the token or its opposite in the 30 days before
BUY_WINDOW = DAY                          # purchases of the token within 24 hours of the first, inclusive
MIN_BUY_MICRO = 1_000 * 1_000_000         # 1,000 dollars, compared exactly
FIRST_LO, FIRST_HI = Decimal("0.10"), Decimal("0.90")
RESOLVE_WITHIN = 45 * DAY
DELAY = HOUR
PRICE_SPAN = 12 * HOUR                    # a price window [T, T + 12 hours): start included, end not
MAX_GRAIN = 3 * HOUR                      # a point counts at resolution_seconds 0 to 10,800
FINE_GRAIN = 300                          # the 10-minute figure only where the point used is this fine
GUARD_LO, GUARD_HI = Decimal("0.05"), Decimal("0.95")
WIN_PAYOUT = 1_000_000                    # micro-USDC a share
HORIZONS = (("main", DELAY), ("delay_6_hours", 6 * HOUR), ("delay_24_hours", DAY))   # windows every position needs
TEN_MINUTES = ("delay_10_minutes", 600)   # a window read only where the main point's grain is FINE_GRAIN or finer
BIG_FIRST_MICRO = 10_000 * 1_000_000
# event slugs taken as sports (information only; neither the trade nor the position row carries a category)
SPORTS_PREFIXES = ("nfl-", "nba-", "wnba-", "mlb-", "nhl-", "cfb-", "cbb-", "ncaab-", "ncaaf-", "epl-", "ucl-", "uel-",
                   "lal-", "bun-", "sea-", "fl1-", "mls-", "ufc-", "atp-", "wta-", "f1-", "cs2-", "lol-", "dota2-",
                   "val-", "boxing-", "pga-", "ipl-", "crint-", "kbo-", "npb-", "afl-", "nrl-", "mma-", "tennis-",
                   "soccer-", "cricket-", "golf-")

# The store lives beside the repository, in valedia-data/polymarket on the repository's own disk: never inside the
# repository (the nightly backup copies the repository, and a store reached 70 GB), never on another disk.
STORE = REPO.parent / "valedia-data" / "polymarket" / "copy_leaders.sqlite"
GB = 10 ** 9
MAX_STORE_GB = 100                        # the pull stops itself when the store (with its journal) passes this size
MIN_FREE_GB = 200                         # ... or when its disk has less free space than this (--min-free-gb)
OUT_DIR = Path("artifacts") / "polymarket" / "copy_leaders"
_BEFORE_CLAIM = None                      # a hook run just before the sealed claim (tests line two processes up here)
ID_RE = r"[0-9a-f]{32}"


class Refused(Exception):
    """The program will not do this (it protects the lock). Nothing was read or written for the refused step."""


class PullIncomplete(Exception):
    """The pull ran to its end but some walks did not finish; they stay marked unfinished."""


# ---------------------------------------------------------------- calendar
def month_start(y: int, m: int) -> int:
    return calendar.timegm((y, m, 1, 0, 0, 0))


def add_months(ym: tuple[int, int], k: int) -> tuple[int, int]:
    n = ym[0] * 12 + (ym[1] - 1) + k
    return n // 12, n % 12 + 1


def month_of(ts: int) -> tuple[int, int]:
    d = datetime.fromtimestamp(ts, UTC)
    return d.year, d.month


def month_name(ym) -> str:
    return "%04d-%02d" % tuple(ym)


DEV_LAST = (2026, 6)
SEALED_MONTHS = ((2026, 7), (2026, 8), (2026, 9), (2026, 10))
SEALED_START = month_start(2026, 7)
SEALED_END = month_start(2026, 11)
SPILL = DAY                               # trades read past a period's end: the 24-hour sums of its last day only


# ---------------------------------------------------------------- money
def dec(v) -> Decimal:
    """The exact decimal a JSON number was written as (a float's shortest repr)."""
    return Decimal(v) if isinstance(v, int) else Decimal(repr(float(v)))


def half_up(x: Decimal) -> int:
    return int(x.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def idiv_half_up(a: int, b: int) -> int:
    """a / b rounded to an integer, halves upward (b > 0)."""
    q, r = divmod(a, b)
    return q + 1 if 2 * r >= b else q


def price_cents(p: Decimal) -> int:
    return half_up(p * 100)


def micro_to_cents(m: int) -> int:
    return idiv_half_up(m, 10_000)


def trade_result(price_c: int, win, cost: int) -> int:
    """One dollar if the outcome wins, else nothing, less the price and the cost, in whole cents."""
    return (100 if win else 0) - price_c - cost


def _seconds(n: int) -> str:
    return "%dh%02dm" % (n // 3600, n % 3600 // 60)


# ---------------------------------------------------------------- records
@dataclass(frozen=True)
class Trade:
    wallet: str
    seq: int
    side: str
    token: str
    condition: str
    size_micro: int
    price: Decimal
    ts: int
    event: str
    outcome_index: int
    cash_micro: int
    slug: str = ""


def trade_from_row(wallet: str, seq: int, row: dict) -> tuple[Trade | None, str | None]:
    """A stored trade row as a Trade (the reader's shape rules again: a wrong row is a counted reject)."""
    good, why = pd.validate_trade(row, wallet)
    if why:
        return None, why
    size, price = dec(good["size"]), dec(good["price"])
    size_micro = half_up(size * 1_000_000)
    if size_micro <= 0:
        return None, "bad_size"
    return Trade(wallet, seq, good["side"], good["token_id"], good["condition_id"], size_micro, price,
                 good["timestamp"], good["event_slug"], good["outcome_index"], half_up(price * size * 1_000_000),
                 good.get("slug") or ""), None


@dataclass(frozen=True)
class Resolution:
    condition: str
    state: str                   # "clean" (one of the two outcomes), "otherwise" (resolved some other way), "unresolved"
    payouts: tuple | None
    resolved_ts: int | None


def resolution_from_row(row: dict) -> Resolution:
    pay, ts = row.get("payouts"), row.get("resolved_ts")
    if row.get("status") == "resolved" and pay and ts is not None:
        state = "clean" if sorted(pay) == [0, WIN_PAYOUT] else "otherwise"
        return Resolution(row["condition_id"], state, tuple(pay), ts)
    return Resolution(row["condition_id"], "unresolved", None, None)


class Point(NamedTuple):
    """One point of a token's price history: its timestamp (the start of the span it was observed in), its grain in
    seconds (0 for a terminal point) and its price."""
    ts: int
    resolution_seconds: int
    price: Decimal


def follow_point(points, moment: int, resolved_ts: int):
    """The point of `points` (one price window) that prices a follower at `moment`: among the points with timestamp in
    [moment, moment + 12 hours), grain 0 to 10,800 seconds and timestamp before the market's resolution, the earliest;
    a tie on time, the finer grain. Returns (point, None, passed) or (None, 'no_price_point_after_the_hour', passed);
    `passed` counts every point of the window not usable, by reason."""
    passed, best = Counter(), None
    for p in points:
        if p.ts < moment:
            passed["point_before_the_moment"] += 1
        elif p.ts >= moment + PRICE_SPAN:
            passed["point_after_the_window"] += 1
        elif p.ts >= resolved_ts:
            passed["point_at_or_after_resolution"] += 1
        elif not 0 <= p.resolution_seconds <= MAX_GRAIN:
            passed["point_coarser_than_3_hours"] += 1
        elif best is None or (p.ts, p.resolution_seconds) < (best.ts, best.resolution_seconds):
            best = p
    if best is None:
        return None, "no_price_point_after_the_hour", passed
    return best, None, passed


# ---------------------------------------------------------------- new positions
@dataclass(frozen=True)
class NewPosition:
    wallet: str
    seq: int
    token: str
    condition: str
    event: str
    outcome_index: int
    t1: int
    price: Decimal
    first_cash_micro: int
    cash24_micro: int
    slug: str


def new_positions(trades) -> list[NewPosition]:
    """A wallet's NEW positions: purchases of a token while the wallet holds neither it nor the other outcome of its
    market, and has not traded either in the 30 days before (a trade exactly 30 days before counts as inside). The
    holding is what the wallet's own trades show. Each carries the cash of all its purchases of that token within 24
    hours of the first, the first included."""
    ordered = sorted(trades, key=lambda t: (t.ts, t.seq))
    held: dict[str, dict[str, int]] = defaultdict(dict)
    last_touch: dict[str, int] = {}
    buys: dict[str, list[Trade]] = defaultdict(list)
    firsts = []
    for t in ordered:
        if t.side == "BUY":
            holding = any(v > 0 for v in held[t.condition].values())
            recent = t.condition in last_touch and last_touch[t.condition] >= t.ts - NEW_WINDOW
            if not holding and not recent:
                firsts.append((t, len(buys[t.token])))
            buys[t.token].append(t)
            held[t.condition][t.token] = held[t.condition].get(t.token, 0) + t.size_micro
        else:
            held[t.condition][t.token] = max(0, held[t.condition].get(t.token, 0) - t.size_micro)
        last_touch[t.condition] = t.ts
    out = []
    for f, i in firsts:
        total = 0
        for b in buys[f.token][i:]:
            if b.ts > f.ts + BUY_WINDOW:
                break
            total += b.cash_micro
        out.append(NewPosition(f.wallet, f.seq, f.token, f.condition, f.event, f.outcome_index, f.ts, f.price,
                               f.cash_micro, total, f.slug))
    return out


def position_skip(pos: NewPosition, resolutions: dict) -> str | None:
    """Why a leader's new position is not copied (rules in this order), or None. The follower's price is judged later."""
    if not FIRST_LO <= pos.price <= FIRST_HI:
        return "first_price_outside_0.10_0.90"
    if pos.cash24_micro < MIN_BUY_MICRO:
        return "under_1000_in_24h"
    r = resolutions.get(pos.condition)
    if r is None or r.state == "unresolved":
        return "not_resolved"
    if r.state == "otherwise":
        return "resolved_otherwise"
    if r.resolved_ts - pos.t1 > RESOLVE_WITHIN:
        return "resolved_after_45_days"
    if not pos.event:
        return "no_event"
    return None


def is_sports(slug: str) -> bool:
    return isinstance(slug, str) and slug.lower().startswith(SPORTS_PREFIXES)


class CopiedTrade(NamedTuple):
    event: str
    price_cents: int
    win: bool
    leader: str
    t1: int
    token: str
    leader_price_micro: int
    first_cash_micro: int
    wait_seconds: int
    grain: int
    sports: bool


def price_key(token: str, start: int) -> str:
    """The name of the price window [start, start + 12 hours) of `token`."""
    return "%s@%d" % (token, start)


def copy_trades(positions, resolutions: dict, points: dict, delay: int = DELAY, passed: Counter | None = None):
    """The follower's trades for these leader positions: one contract at the first usable price point at or after
    `delay` seconds after the first purchase (see follow_point), if that price is from 0.05 to 0.95 and the market
    had not resolved by the moment. `points` maps a price window's key to its points. Returns (trades, skips);
    points passed over are added to `passed` when given."""
    out, skips = [], Counter()
    for pos in positions:
        why = position_skip(pos, resolutions)
        if why:
            skips[why] += 1
            continue
        r = resolutions[pos.condition]
        moment = pos.t1 + delay
        if r.resolved_ts <= moment:
            skips["resolved_before_follow"] += 1
            continue
        pts = points.get(price_key(pos.token, moment))
        if pts is None:
            skips["no_price_window"] += 1
            continue
        pt, why, over = follow_point(pts, moment, r.resolved_ts)
        if passed is not None:
            passed.update(over)
        if why:
            skips[why] += 1
            continue
        if not GUARD_LO <= pt.price <= GUARD_HI:
            skips["follow_price_outside_0.05_0.95"] += 1
            continue
        win = r.payouts[pos.outcome_index] == WIN_PAYOUT
        out.append(CopiedTrade(pos.event, price_cents(pt.price), win, pos.wallet, pos.t1, pos.token,
                               half_up(pos.price * 1_000_000), pos.first_cash_micro, pt.ts - moment,
                               pt.resolution_seconds, is_sports(pos.event) or is_sports(pos.slug)))
    return out, skips


# ---------------------------------------------------------------- standing
@dataclass
class Book:
    """A wallet's realized profit events, resolved positions, traded shares and sells, each with its time."""
    realized_ts: list = field(default_factory=list)
    realized_cum: list = field(default_factory=lambda: [0])
    resolved_ts: list = field(default_factory=list)
    shares_ts: list = field(default_factory=list)
    shares_cum: list = field(default_factory=lambda: [0])
    sell_ts: list = field(default_factory=list)
    beyond_ts: list = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)


def wallet_book(trades, resolutions: dict) -> Book:
    """One pass over a wallet's trades in time order with its markets' resolutions placed at their times. Average cost
    per token: a sale realizes its cash less the cost of the shares sold; a resolution realizes the payout of the
    shares held less their cost (a market resolved some other way pays its fractional payouts). Selling more than the
    trades show held: the excess earns nothing (counted). Trades at or after their market's resolution are ignored
    (counted). Every event depends only on what came before it."""
    events = []
    tokens_of: dict[str, dict[str, int]] = defaultdict(dict)
    for t in trades:
        events.append((t.ts, 1, t.seq, t))
        tokens_of[t.condition][t.token] = t.outcome_index
    for cond in tokens_of:
        r = resolutions.get(cond)
        if r is not None and r.state != "unresolved":
            events.append((r.resolved_ts, 0, -1, r))
    events.sort(key=lambda e: (e[0], e[1], e[2]))
    held: dict[str, int] = defaultdict(int)
    basis: dict[str, int] = defaultdict(int)
    done: set = set()
    b = Book()
    realized, shares = [], []
    for ts, kind, _, ev in events:
        if kind == 0:
            done.add(ev.condition)
            for tok, oi in tokens_of[ev.condition].items():
                if held[tok] > 0:
                    pay = idiv_half_up(held[tok] * ev.payouts[oi], WIN_PAYOUT)
                    realized.append((ts, pay - basis[tok]))
                    b.resolved_ts.append(ts)
                held[tok], basis[tok] = 0, 0
            continue
        t = ev
        if t.condition in done:
            b.counts["trade_after_resolution"] += 1
            continue
        shares.append((ts, t.size_micro))
        if t.side == "BUY":
            held[t.token] += t.size_micro
            basis[t.token] += t.cash_micro
            continue
        b.sell_ts.append(ts)
        if t.size_micro <= held[t.token]:
            removed = idiv_half_up(basis[t.token] * t.size_micro, held[t.token])
            realized.append((ts, t.cash_micro - removed))
            held[t.token] -= t.size_micro
            basis[t.token] -= removed
        else:
            b.counts["sell_beyond_holding"] += 1
            b.beyond_ts.append(ts)
            if held[t.token] > 0:
                realized.append((ts, idiv_half_up(t.cash_micro * held[t.token], t.size_micro) - basis[t.token]))
            held[t.token], basis[t.token] = 0, 0
    for ts, v in realized:
        b.realized_ts.append(ts)
        b.realized_cum.append(b.realized_cum[-1] + v)
    for ts, v in shares:
        b.shares_ts.append(ts)
        b.shares_cum.append(b.shares_cum[-1] + v)
    return b


class Standing(NamedTuple):
    profit_micro: int
    resolved_positions: int
    shares_micro: int


def _bounds(month) -> tuple[int, int]:
    return month_start(*add_months(month, -LOOKBACK_MONTHS)), month_start(*month)


def _window_sum(times, cum, lo, hi) -> int:
    return cum[bisect_left(times, hi)] - cum[bisect_left(times, lo)]


def _count_in(times, lo, hi) -> int:
    return bisect_left(times, hi) - bisect_left(times, lo)


def standing(book: Book, month) -> Standing:
    """Realized profit (exact micro-dollars), resolved positions and shares traded over the three calendar months
    before `month`, from events before the month began."""
    if isinstance(book, MonthBook):
        return Standing(book.window("realized", month), book.window("resolved", month), book.window("shares", month))
    lo, hi = _bounds(month)
    profit = _window_sum(book.realized_ts, book.realized_cum, lo, hi)
    return Standing(profit, _count_in(book.resolved_ts, lo, hi), _window_sum(book.shares_ts, book.shares_cum, lo, hi))


def qualifies(st: Standing) -> str | None:
    if st.resolved_positions < MIN_RESOLVED:
        return "fewer_than_30_resolved"
    if st.profit_micro <= 0:
        return "profit_not_above_zero"
    # shares / dollars < 20  <=>  shares_micro / 1e6 < 20 * profit_micro / 1e6, compared exactly
    if st.shares_micro >= MAX_SHARES_PER_DOLLAR * st.profit_micro:
        return "20_or_more_shares_per_dollar"
    return None


def pick_leaders(standings: dict) -> tuple[list, Counter]:
    """The ten qualifying wallets with the highest profit (ties: wallet name); fewer if fewer qualify; none when fewer
    than three qualify (the month is left out)."""
    skips, qual = Counter(), []
    for w, st in standings.items():
        why = qualifies(st)
        if why:
            skips[why] += 1
        else:
            qual.append((-st.profit_micro, w))
    qual.sort()
    top = [w for _, w in qual[:TOP_N]]
    if len(qual) > TOP_N:
        skips["not_in_top_10"] += len(qual) - TOP_N
    if len(top) < MIN_LEADERS:
        return [], skips
    return top, skips


def leaders_of(books: dict, month) -> tuple[list, Counter]:
    return pick_leaders({w: standing(b, month) for w, b in books.items()})


def sells_beyond_summary(books: dict, leader_months) -> dict:
    """How much the standing rule missed through shares sold beyond what the trades show held: the wallets with any
    such sell, and the share of the leaders' sells inside their standing windows that were such sells."""
    sells = beyond = 0
    for month, w in leader_months:
        b = books[w]
        if isinstance(b, MonthBook):
            sells += b.window("sells", month)
            beyond += b.window("beyond", month)
            continue
        lo, hi = _bounds(month)
        sells += _count_in(b.sell_ts, lo, hi)
        beyond += _count_in(b.beyond_ts, lo, hi)
    return {"wallets_with_sells_beyond_holding": sum(1 for b in books.values()
                                                     if (b.any_beyond if isinstance(b, MonthBook) else b.beyond_ts)),
            "candidates": len(books), "leader_window_sells": sells, "leader_window_sells_beyond_holding": beyond,
            "share_of_leader_sells": (beyond / sells) if sells else None}


# ---------------------------------------------------------------- the p-value
def event_totals(trades, cost: int) -> list[int]:
    by: dict = {}
    for t in trades:
        by[t.event] = by.get(t.event, 0) + trade_result(t.price_cents, t.win, cost)
    return [by[k] for k in sorted(by)]


def event_p(totals) -> tuple[int, float]:
    """(resamples not above zero, p): 2,000 resamples of whole events with seed 20261117. A resample's mean per
    contract is not above zero exactly when its total is not."""
    arr = np.asarray(list(totals), dtype=np.int64)
    n = len(arr)
    if n == 0:
        return RESAMPLES, 1.0
    rng = np.random.default_rng(SEED)
    not_above, done = 0, 0
    while done < RESAMPLES:
        c = min(RESAMPLE_CHUNK, RESAMPLES - done)
        idx = rng.integers(0, n, size=(c, n))
        not_above += int(np.count_nonzero(arr[idx].sum(axis=1) <= 0))
        done += c
    return not_above, not_above / RESAMPLES


def p_within_limit(not_above: int) -> bool:
    return Fraction(not_above, RESAMPLES) <= P_LIMIT


def stats(trades, cost: int) -> dict:
    n = len(trades)
    total = sum(trade_result(t.price_cents, t.win, cost) for t in trades)
    wins = sum(1 for t in trades if t.win)
    return {"trades": n, "events": len({t.event for t in trades}), "total_cents": int(total),
            "mean_cents": (total / n) if n else None, "share_won": (wins / n) if n else None,
            "mean_price_cents": (sum(t.price_cents for t in trades) / n) if n else None, "cost_cents": cost}


def evaluate(trades, cost: int) -> dict:
    out = stats(trades, cost)
    k, p = event_p(event_totals(trades, cost))
    out.update({"not_above_zero": k, "p_value": p, "resamples": RESAMPLES, "seed": SEED})
    return out


def _failures(ev: dict) -> list:
    failed = []
    if ev["trades"] == 0:
        failed.append("no_trades")
    if ev["total_cents"] <= 0:
        failed.append("mean_not_above_zero")
    if not p_within_limit(ev["not_above_zero"]):
        failed.append("p_above_0.05")
    return failed


# ---------------------------------------------------------------- months and the plan
def _months_for(period: str, trades: dict) -> list:
    """Development: from three months after the earliest trade read to June 2026; sealed: July to October 2026."""
    return _months_from(period, min((t.ts for ts in trades.values() for t in ts), default=None))


def _months_from(period: str, first) -> list:
    """_months_for from the earliest trade's time (None: no trade)."""
    if period == "sealed":
        return list(SEALED_MONTHS)
    if first is None:
        return []
    m, out = add_months(month_of(first), LOOKBACK_MONTHS), []
    while m <= DEV_LAST:
        out.append(m)
        m = add_months(m, 1)
    return out


def position_key(token: str, t1: int) -> str:
    return "%s@%d" % (token, t1)


class Target(NamedTuple):
    """A planned position: the leaders' new position(s) in `token` first bought at t1, in `month`."""
    condition: str
    token: str
    t1: int
    month: tuple
    wallets: tuple


class PriceWindow(NamedTuple):
    """A price window the plan reads: [start, start + 12 hours) of `token`, for horizon `horizon` of `target`."""
    token: str
    start: int
    horizon: str
    target: str


def plan_targets(books: dict, positions: dict, resolutions: dict, months) -> dict:
    """{position key: Target} for every new position of a month's leaders, first bought in that month, that passes
    the entry tests (which need no price)."""
    out: dict = {}
    for m in months:
        leaders, _ = leaders_of(books, m)
        m0, m1 = month_start(*m), month_start(*add_months(m, 1))
        for w in leaders:
            for p in positions.get(w, []):
                if m0 <= p.t1 < m1 and position_skip(p, resolutions) is None:
                    k = position_key(p.token, p.t1)
                    old = out.get(k)
                    out[k] = Target(p.condition, p.token, p.t1, tuple(m),
                                    tuple(sorted(set((old.wallets if old else ()) + (w,)))))
    return out


def base_windows(targets: dict) -> dict:
    """{window key: PriceWindow} of the horizons every planned position needs."""
    out = {}
    for k, tg in sorted(targets.items()):
        for h, d in HORIZONS:
            out.setdefault(price_key(tg.token, tg.t1 + d), PriceWindow(tg.token, tg.t1 + d, h, k))
    return out


def ten_minute_windows(targets: dict, points: dict, resolutions: dict) -> dict:
    """{window key: PriceWindow} of the 10-minute horizon: only for positions whose main window is in `points` and
    whose first usable point there has a grain of FINE_GRAIN seconds or finer (the grain decides; no price does)."""
    out = {}
    for k, tg in sorted(targets.items()):
        pts = points.get(price_key(tg.token, tg.t1 + DELAY))
        r = resolutions.get(tg.condition)
        if pts is None or r is None or r.resolved_ts is None:
            continue
        pt, _, _ = follow_point(pts, tg.t1 + DELAY, r.resolved_ts)
        if pt is not None and pt.resolution_seconds <= FINE_GRAIN:
            start = tg.t1 + TEN_MINUTES[1]
            out.setdefault(price_key(tg.token, start), PriceWindow(tg.token, start, TEN_MINUTES[0], k))
    return out


# ---------------------------------------------------------------- the store
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS candidates (wallet TEXT PRIMARY KEY, boards TEXT NOT NULL, read_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS boards (board TEXT, row_index INTEGER, rank INTEGER, user_id TEXT, pnl REAL, volume REAL,
    reject TEXT, raw TEXT NOT NULL, read_at TEXT NOT NULL, PRIMARY KEY (board, row_index));
CREATE TABLE IF NOT EXISTS board_reads (board TEXT PRIMARY KEY, read_at TEXT NOT NULL, rows INTEGER, rejects TEXT);
CREATE TABLE IF NOT EXISTS walks (kind TEXT, key TEXT, status TEXT NOT NULL, started_at TEXT, finished_at TEXT,
    pages INTEGER, rows INTEGER, rejects TEXT, PRIMARY KEY (kind, key));
CREATE TABLE IF NOT EXISTS trades (wallet TEXT, seq INTEGER, proxy_wallet TEXT, side TEXT, token_id TEXT,
    condition_id TEXT, size REAL, price REAL, timestamp INTEGER, event_slug TEXT, outcome_index INTEGER,
    transaction_hash TEXT, slug TEXT, title TEXT, raw TEXT NOT NULL, read_at TEXT NOT NULL, PRIMARY KEY (wallet, seq));
CREATE INDEX IF NOT EXISTS trades_ts ON trades (wallet, timestamp);
CREATE TABLE IF NOT EXISTS resolutions (condition_id TEXT PRIMARY KEY, status TEXT, payouts TEXT, resolved_at TEXT,
    resolved_ts INTEGER, raw TEXT NOT NULL, read_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS resolution_answers (condition_id TEXT PRIMARY KEY, answer TEXT NOT NULL, read_at TEXT);
CREATE TABLE IF NOT EXISTS plan (key TEXT PRIMARY KEY, condition_id TEXT, token_id TEXT, t1 INTEGER, month TEXT,
    wallets TEXT);
CREATE TABLE IF NOT EXISTS plan_windows (key TEXT PRIMARY KEY, token_id TEXT, start INTEGER, horizon TEXT,
    target TEXT);
CREATE TABLE IF NOT EXISTS price_points (walk_key TEXT, seq INTEGER, token_id TEXT, price REAL,
    resolution_seconds INTEGER, timestamp INTEGER, raw TEXT NOT NULL, read_at TEXT NOT NULL,
    PRIMARY KEY (walk_key, seq));
CREATE TABLE IF NOT EXISTS rejects (kind TEXT, key TEXT, reason TEXT, raw TEXT, read_at TEXT);
"""


FIFTH_AMENDMENT_COMMIT = "f40bc41"
READING_KEY = "resolution_reading"        # meta: the store's rows of the oracle's shape read under the fifth amendment
READING_RULE = "fifth amendment (%s)" % FIFTH_AMENDMENT_COMMIT
ORACLE_ROWS_SQL = ("SELECT COUNT(*) FROM resolutions WHERE (CASE WHEN json_valid(raw) THEN json_type(raw, '$.price') "
                   "END) IS NOT NULL")
REREAD_CHUNK = 10_000                     # rows a transaction of reread-resolutions
REREAD_EVERY = 100_000                    # a line every this many rows


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _j(v) -> str:
    return json.dumps(v, sort_keys=True, allow_nan=True)


_OWN_SHAPE: list | None = None


def _shape_of(db) -> list:
    """Every table, index and trigger with its stored definition: the tables, columns and key constraints."""
    return sorted(db.execute("SELECT type, name, tbl_name, COALESCE(sql, '') FROM sqlite_master"))


def own_shape() -> list:
    """The shape the pull creates (SCHEMA, made in memory)."""
    global _OWN_SHAPE
    if _OWN_SHAPE is None:
        db = sqlite3.connect(":memory:")
        db.executescript(SCHEMA)
        _OWN_SHAPE = _shape_of(db)
        db.close()
    return _OWN_SHAPE


def check_own_shape(path) -> None:
    """Refuses, in words and with nothing written (the file is opened read-only), a store that is not of the
    program's own shape: exactly the tables, indexes and key constraints the pull creates, nothing more (no other
    table, no trigger), at most one `store_id` row and at most one marker row."""
    path = Path(path)
    if not path.is_file():
        raise Refused("the store %s is missing (nothing written)" % path)
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
    except sqlite3.Error as e:
        raise Refused("the store %s cannot be opened (%s; nothing written)" % (path, e)) from None
    try:
        got = _shape_of(db)
        if got != own_shape():
            want = {r[:2] for r in own_shape()}
            have = {r[:2] for r in got}
            differs = sorted(have ^ want) or sorted({r[:2] for r in set(got) ^ set(own_shape())})
            raise Refused("the store %s is not of this program's own shape (tables, keys or triggers differ: %s; "
                          "nothing written)" % (path, ", ".join("%s %s" % d for d in differs[:6])))
        ids, markers = db.execute("SELECT SUM(key = 'store_id'), SUM(key = 'sealed_marker') FROM meta").fetchone()
        if (ids or 0) > 1 or (markers or 0) > 1:
            raise Refused("the store %s is not of this program's own shape (%d store_id rows, %d marker rows; "
                          "nothing written)" % (path, ids or 0, markers or 0))
    except sqlite3.DatabaseError as e:
        if getattr(e, "sqlite_errorcode", None) == 776 or Path(str(path) + "-journal").exists():
            raise Refused("the store %s holds a write left unfinished by a stopped pull (its rollback journal is "
                          "beside it): run the pull again, which undoes it and goes on (nothing written)"
                          % path) from None                # SQLITE_READONLY_ROLLBACK: a read-only open cannot undo it
        raise Refused("the store %s is not of this program's own shape (%s; nothing written)" % (path, e)) from None
    finally:
        db.close()


class Store:
    """The SQLite file of one pull."""

    def __init__(self, path, make_id: bool = False, own: bool = False):
        """Open (or make) a store. Only the pull passes `make_id`: the store's own identity, written once. `own`
        (develop and sealed): first refuse, having written nothing, a store not of the program's own shape."""
        self.path = Path(path)
        if own:
            check_own_shape(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), timeout=60)
        self.db.executescript(SCHEMA)
        if make_id and not self.meta_raw("store_id")[0]:
            self.db.execute("INSERT INTO meta VALUES ('store_id', ?)", (_j(uuid.uuid4().hex),))
            self.db.commit()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *a):
        if exc_type is None:
            self.db.commit()
        else:
            self.db.rollback()
        self.db.close()
        return False

    def commit(self):
        self.db.commit()

    def meta(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def meta_raw(self, key: str) -> tuple[bool, str | None]:
        """(the key is present, its stored text), never parsed."""
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return (row is not None, row[0] if row else None)

    def checked_id(self) -> str:
        """The store's id, or a refusal in words: a store without a well-formed id was not made by the pull."""
        present, raw = self.meta_raw("store_id")
        if not present:
            raise Refused("the store %s has no id: it was not made by pull (nothing written)" % self.path)
        try:
            sid = json.loads(raw)
        except (TypeError, ValueError):
            sid = None
        if not isinstance(sid, str) or not re.fullmatch(ID_RE, sid):
            raise Refused("the store %s has a malformed id %r (nothing written)" % (self.path, (raw or "")[:40]))
        return sid

    def set_meta(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, _j(value)))

    # ------------------------------------------------------------ the candidate set: read once
    def candidates(self) -> list:
        return [r[0] for r in self.db.execute("SELECT wallet FROM candidates ORDER BY wallet")]

    def board_read_at(self) -> dict:
        return dict(self.db.execute("SELECT board, read_at FROM board_reads"))

    def put_boards(self, walks: dict) -> None:
        if self.db.execute("SELECT COUNT(*) FROM board_reads").fetchone()[0]:
            raise Refused("this store already holds its candidate set; the boards are read once")
        sources: dict = defaultdict(list)
        first_read = None
        for board, w in sorted(walks.items()):
            read_at = w.read_at[0] if w.read_at else _now()
            first_read = first_read or read_at
            good = iter(w.rows)
            for i, ((raw, why), at) in enumerate(zip(w.raw, w.raw_read_at)):
                row = None if why else next(good)
                self.db.execute("INSERT INTO boards VALUES (?,?,?,?,?,?,?,?,?)", (
                    board, i, row and row["rank"], row and row["user_id"], row and row["pnl"], row and row["volume"],
                    why, _j(raw), at))
                if row:
                    sources[row["user_id"]].append(board)
            self.db.execute("INSERT INTO board_reads VALUES (?,?,?,?)", (board, read_at, len(w.raw), _j(dict(w.rejects))))
        for wallet, boards in sources.items():
            self.db.execute("INSERT INTO candidates VALUES (?,?,?)", (wallet, _j(sorted(set(boards))), first_read))

    # ------------------------------------------------------------ walks
    def start_walk(self, kind: str, key: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO walks VALUES (?,?,?,?,?,?,?,?)",
                        (kind, key, "started", _now(), None, None, None, None))

    def _finish(self, kind: str, key: str, w, rejects=True) -> None:
        self.db.execute("UPDATE walks SET status='finished', finished_at=?, pages=?, rows=?, rejects=? "
                        "WHERE kind=? AND key=?", (_now(), w.pages, len(w.rows), _j(dict(w.rejects)), kind, key))
        if rejects:
            for (raw, why), at in zip(w.raw, w.raw_read_at):
                if why:
                    self.db.execute("INSERT INTO rejects VALUES (?,?,?,?,?)", (kind, key, why, _j(raw), at))

    def finished_keys(self, kind: str) -> set:
        return {r[0] for r in self.db.execute("SELECT key FROM walks WHERE kind=? AND status='finished'", (kind,))}

    def started_keys(self, kind: str) -> set:
        return {r[0] for r in self.db.execute("SELECT key FROM walks WHERE kind=? AND status!='finished'", (kind,))}

    def unfinished(self, kind: str) -> list:
        if kind == "trades":
            done = self.finished_keys("trades")
            return [w for w in self.candidates() if w not in done]
        return sorted(self.started_keys(kind))

    def finish_trades(self, wallet: str, w) -> None:
        """A wallet's whole trade walk, newest first as served; stored with `seq` counting from the oldest."""
        self.db.execute("DELETE FROM trades WHERE wallet=?", (wallet,))
        self.db.execute("DELETE FROM rejects WHERE kind='trades' AND key=?", (wallet,))
        n = len(w.rows)
        good_raw = [raw for raw, why in w.raw if not why]
        for i, (row, at) in enumerate(zip(w.rows, w.row_read_at)):
            self.db.execute("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                wallet, n - 1 - i, row["proxy_wallet"], row["side"], row["token_id"], row["condition_id"], row["size"],
                row["price"], row["timestamp"], row["event_slug"], row["outcome_index"], row["transaction_hash"],
                row.get("slug"), row.get("title"), _j(good_raw[i]), at))
        self._finish("trades", wallet, w)

    def finish_resolutions(self, conditions, w, answers: dict) -> None:
        """One batch of up to twenty ids and the answer word per id (see PolymarketData.resolution_batches). Only an
        id answered "row" keeps a resolution; every other answer is unresolved or unknown to the analysis ("refused",
        an id the service refused alone, exactly as "no_row": no resolution row, its walk finished)."""
        good_raw = [raw for raw, why in w.raw if not why]
        read_at = w.read_at[0] if w.read_at else _now()
        pulled = Counter(row["reading"] for row in w.rows
                         if "reading" in row and answers.get(row["condition_id"]) == "row")
        if pulled:                                 # rows of the oracle's shape, read under the fifth amendment
            self._may_mark_readings()
        for row, raw, at in zip(w.rows, good_raw, w.row_read_at):
            cond = row["condition_id"]
            if answers.get(cond) == "row":
                self.db.execute("INSERT OR REPLACE INTO resolutions VALUES (?,?,?,?,?,?,?)", (
                    cond, row["status"], _j(row["payouts"]), row["resolved_at"], row["resolved_ts"], _j(raw), at))
            elif answers.get(cond) == "duplicate":     # two different rows for one id: each counted, none trusted
                self.db.execute("INSERT INTO rejects VALUES (?,?,?,?,?)", ("resolutions", cond, "conflicting_row",
                                                                           _j(raw), at))
            elif cond not in answers:
                self.db.execute("INSERT INTO rejects VALUES (?,?,?,?,?)", ("resolutions", cond, "condition_not_asked",
                                                                           _j(raw), at))
        for raw, why in w.raw:
            if why:
                key = raw.get("condition_id") if isinstance(raw, dict) and isinstance(raw.get("condition_id"), str) else ""
                self.db.execute("INSERT INTO rejects VALUES (?,?,?,?,?)", ("resolutions", key, why, _j(raw), read_at))
        for cond in conditions:
            self.db.execute("INSERT OR REPLACE INTO resolution_answers VALUES (?,?,?)", (cond, answers[cond], read_at))
            self._finish("resolutions", cond, w, rejects=False)
        if pulled:
            self._add_readings(pulled)

    # ------------------------------------------------------------ the fifth amendment's reading (bookkeeping only)
    def oracle_rows(self) -> int:
        """The resolution rows of the oracle's shape (their raw row carries a `price`), counted in the query."""
        return self.db.execute(ORACLE_ROWS_SQL).fetchone()[0]

    def reading_marker(self):
        """(present, the marker as a dict or None when it is malformed)."""
        present, raw = self.meta_raw(READING_KEY)
        if not present:
            return False, None
        try:
            m = json.loads(raw)
        except (TypeError, ValueError):
            return True, None
        return True, m if isinstance(m, dict) else None

    def _may_mark_readings(self) -> None:
        """Decided once a session, before the first row of the oracle's shape is stored: a pull may make the marker
        only in a store that holds no such row yet (an older one would be a row stored before the rule)."""
        if getattr(self, "_may_mark", None) is None:
            self._may_mark = self.reading_marker()[0] or self.oracle_rows() == 0

    def _add_readings(self, pulled: Counter) -> None:
        """A pull stored rows of the oracle's shape, read under the rule: the marker counts them and the plan, if
        any, is now older than the reading. No marker is made in a store that held such rows before (see above)."""
        present, m = self.reading_marker()
        if not present:
            if not self._may_mark:
                return
            m = {"rule": READING_RULE, "by": "pull", "complete": True, "counts": {k: 0 for k in pd.ORACLE_READINGS},
                 "plan_after_reading": False}
        elif m is None:
            return                                 # malformed: develop and sealed refuse it; reread rewrites it
        if isinstance(m.get("counts"), dict):
            m["counts"] = {k: (m["counts"].get(k) if isinstance(m["counts"].get(k), int) else 0) + pulled[k]
                           for k in pd.ORACLE_READINGS}
        m["plan_after_reading"] = False
        self.set_meta(READING_KEY, m)

    def plan_made_after_reading(self) -> None:
        """Phase 2 made the plan from the rows as now read (written with the plan, in its transaction)."""
        present, m = self.reading_marker()
        if present and m is not None:
            m["plan_after_reading"] = True
            self.set_meta(READING_KEY, m)

    def resolution_answers(self, conditions=None) -> dict:
        """Every answer, or (selected in the query) those of `conditions`."""
        if conditions is None:
            return dict(self.db.execute("SELECT condition_id, answer FROM resolution_answers"))
        out: dict = {}
        for part in _chunks(sorted(set(conditions))):
            out.update(self.db.execute("SELECT condition_id, answer FROM resolution_answers WHERE condition_id IN (%s)"
                                       % ",".join("?" * len(part)), part))
        return out

    def record_plan(self, targets: dict, leave_out, months) -> None:
        """The plan: the planned positions and their base windows; the 10-minute windows are added later."""
        self.db.execute("DELETE FROM plan")
        self.db.execute("DELETE FROM plan_windows")
        for k, tg in targets.items():
            self.db.execute("INSERT INTO plan VALUES (?,?,?,?,?,?)", (k, tg.condition, tg.token, tg.t1,
                                                                      month_name(tg.month), _j(list(tg.wallets))))
        windows = base_windows(targets)
        self.add_plan_windows(windows)
        self.set_meta("plan", {"made_at": _now(), "leave_out": sorted(leave_out),
                               "months": [month_name(m) for m in months], "positions": len(targets),
                               "windows": len(windows), "ten_minute_windows_added": False})

    def add_plan_windows(self, windows: dict) -> None:
        for k, wd in windows.items():
            self.db.execute("INSERT OR IGNORE INTO plan_windows VALUES (?,?,?,?,?)",
                            (k, wd.token, wd.start, wd.horizon, wd.target))

    def plan(self) -> dict:
        out = {}
        for k, cond, token, t1, month, wallets in self.db.execute(
                "SELECT key, condition_id, token_id, t1, month, wallets FROM plan"):
            y, m = month.split("-")
            out[k] = Target(cond, token, t1, (int(y), int(m)), tuple(json.loads(wallets)))
        return out

    def plan_windows(self) -> dict:
        return {k: PriceWindow(tok, start, h, tg) for k, tok, start, h, tg in self.db.execute(
            "SELECT key, token_id, start, horizon, target FROM plan_windows")}

    def finish_prices(self, key: str, w) -> None:
        """One price window, its points in the order served."""
        self.db.execute("DELETE FROM price_points WHERE walk_key=?", (key,))
        self.db.execute("DELETE FROM rejects WHERE kind='prices' AND key=?", (key,))
        token = key.rsplit("@", 1)[0]
        good_raw = [raw for raw, why in w.raw if not why]
        for i, (row, at) in enumerate(zip(w.rows, w.row_read_at)):
            self.db.execute("INSERT INTO price_points VALUES (?,?,?,?,?,?,?,?)", (
                key, i, token, row["price"], row["resolution_seconds"], row["timestamp"], _j(good_raw[i]), at))
        self._finish("prices", key, w)

    # ------------------------------------------------------------ a walk page by page (the pull)
    # A walk's rows go to their own tables as each page arrives, inside ONE transaction of this connection that is
    # committed only when the walk ends finished. Until then no other connection can see them (an analysis opens
    # its own), and a kill leaves them in SQLite's rollback journal, which undoes them when the store is next
    # opened; an error, the page limit or the memory guard rolls them back at once. Row numbers are provisional
    # (negative, in the order served) until the end, where they become the numbers a whole walk gets.
    def seen(self) -> "_Seen":
        """The identities of the walk about to start, emptied (a temporary table of this connection, on disk)."""
        if not getattr(self, "_seen_ready", False):
            self.db.execute("PRAGMA temp_store = FILE")
            self.db.execute("CREATE TEMP TABLE IF NOT EXISTS walk_seen (k BLOB PRIMARY KEY, sig BLOB NOT NULL) "
                            "WITHOUT ROWID")
            self._seen_ready = True
        self.db.execute("DELETE FROM temp.walk_seen")
        return _Seen(self.db)

    def page_limited(self, kind: str) -> dict:
        """{key: pages read} of the walks that ended at the page limit."""
        return dict(self.db.execute("SELECT key, pages FROM walks WHERE kind=? AND status=?", (kind, PAGE_LIMIT)))

    def begin_walk(self, kind: str, key: str) -> None:
        """Start a walk (again) from its first page: any row of an earlier start removed, marked started, committed."""
        self.db.commit()
        if kind == "trades":
            self.db.execute("DELETE FROM trades WHERE wallet=?", (key,))
        else:
            self.db.execute("DELETE FROM price_points WHERE walk_key=?", (key,))
        self.db.execute("DELETE FROM rejects WHERE kind=? AND key=?", (kind, key))
        self.start_walk(kind, key)
        self.db.commit()

    def put_page(self, kind: str, key: str, w, st) -> None:
        """One page's rows and set-aside rows, written now (not yet committed); `st` counts the walk so far."""
        good_raw = [raw for raw, why in w.raw if not why]
        if kind == "trades":
            self.db.executemany("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [(
                key, -(st.rows + i + 1), row["proxy_wallet"], row["side"], row["token_id"], row["condition_id"],
                row["size"], row["price"], row["timestamp"], row["event_slug"], row["outcome_index"],
                row["transaction_hash"], row.get("slug"), row.get("title"), _j(good_raw[i]), at)
                for i, (row, at) in enumerate(zip(w.rows, w.row_read_at))])
        else:
            token = key.rsplit("@", 1)[0]
            self.db.executemany("INSERT INTO price_points VALUES (?,?,?,?,?,?,?,?)", [(
                key, -(st.rows + i + 1), token, row["price"], row["resolution_seconds"], row["timestamp"],
                _j(good_raw[i]), at) for i, (row, at) in enumerate(zip(w.rows, w.row_read_at))])
        self.db.executemany("INSERT INTO rejects VALUES (?,?,?,?,?)", [
            (kind, key, why, _j(raw), at) for (raw, why), at in zip(w.raw, w.raw_read_at) if why])
        st.pages += 1
        st.rows += len(w.rows)
        st.rejects.update(w.rejects)

    def end_walk(self, kind: str, key: str, st, conflicted=None) -> None:
        """The walk's last page is stored: (prices) every point of an identity in conflict becomes a counted
        conflict, none kept; the rows take their final numbers (as a whole walk numbers them); finished; committed."""
        if kind == "trades":
            for lo in range(-st.rows, 0, RENUMBER_CHUNK):  # chunks: temporary space bounded, not the walk's size
                self.db.execute("UPDATE trades SET seq = seq + ? WHERE wallet=? AND seq >= ? AND seq < ?",
                                (st.rows, key, lo, min(lo + RENUMBER_CHUNK, 0)))
        else:
            for token, ts, grain in sorted(conflicted or ()):
                rows = self.db.execute("SELECT raw, read_at FROM price_points WHERE walk_key=? AND timestamp=? AND "
                                       "resolution_seconds=?", (key, ts, grain)).fetchall()
                self.db.executemany("INSERT INTO rejects VALUES (?,?,?,?,?)",
                                    [("prices", key, "conflicting_row", raw, at) for raw, at in rows])
                self.db.execute("DELETE FROM price_points WHERE walk_key=? AND timestamp=? AND resolution_seconds=?",
                                (key, ts, grain))
                st.rows -= len(rows)
                st.rejects["conflicting_row"] += len(rows)
            base = 0                                    # the next RENUMBER_CHUNK provisional rows, in served order
            while True:
                n = self.db.execute(
                    "UPDATE price_points SET seq = r.n + ? FROM (SELECT seq AS old, ROW_NUMBER() OVER (ORDER BY seq "
                    "DESC) - 1 AS n FROM (SELECT seq FROM price_points WHERE walk_key=? AND seq < 0 ORDER BY seq DESC "
                    "LIMIT ?)) AS r WHERE price_points.walk_key=? AND price_points.seq = r.old",
                    (base, key, RENUMBER_CHUNK, key)).rowcount
                base += n
                if n < RENUMBER_CHUNK:
                    break
        self.db.execute("UPDATE walks SET status='finished', finished_at=?, pages=?, rows=?, rejects=? WHERE kind=? "
                        "AND key=?", (_now(), st.pages, st.rows, _j(dict(st.rejects)), kind, key))
        self.db.commit()

    def abandon_walk(self, kind: str, key: str, status: str | None = None, pages: int | None = None) -> None:
        """Undo every row the walk wrote; it stays started, or (the page limit) takes `status` and its page count."""
        self.db.rollback()
        if status is not None:
            self.db.execute("UPDATE walks SET status=?, pages=?, rows=NULL, rejects=NULL WHERE kind=? AND key=?",
                            (status, pages, kind, key))
        self.db.commit()

    # ------------------------------------------------------------ reads for the analysis
    def trade_rows(self, wallet: str, end: int, spill: int = 0) -> list:
        """A wallet's trades before `end`, and those in [end, end + spill) only in tokens it bought in the day before
        `end` (the 24-hour purchase sums of the last day's positions), selected in the query."""
        return list(self.trade_stream(wallet, end, spill))

    def trade_stream(self, wallet: str, end: int, spill: int = 0, by_time: bool = False):
        """trade_rows' rows one at a time through a cursor: in the order stored (seq), or `by_time` in time order
        (ties: seq), the rows before `end` and then the next day's (all later than they), each through the index."""
        cols = ("SELECT seq, proxy_wallet, side, token_id, condition_id, size, price, timestamp, event_slug, "
                "outcome_index, transaction_hash, slug FROM trades WHERE wallet=? AND ")
        spill_tokens = "token_id IN (SELECT token_id FROM trades WHERE wallet=? AND side='BUY' AND timestamp >= ? AND " \
                       "timestamp < ?)"
        if by_time:
            reads = [(cols + "timestamp < ? ORDER BY timestamp, seq", (wallet, end))]
            if spill:
                reads.append((cols + "timestamp >= ? AND timestamp < ? AND " + spill_tokens + " ORDER BY timestamp, seq",
                              (wallet, end, end + spill, wallet, end - BUY_WINDOW, end)))
        else:
            reads = [(cols + "(timestamp < ? OR (timestamp < ? AND " + spill_tokens + ")) ORDER BY seq",
                      (wallet, end, end + spill, wallet, end - BUY_WINDOW, end))]
        for sql, args in reads:
            for r in self.db.execute(sql, args):
                yield dict(zip(TRADE_KEYS, r))

    def finished_among(self, kind: str, keys) -> set:
        """The keys among `keys` whose walk of `kind` finished, selected in the query."""
        out = set()
        for part in _chunks(sorted(set(keys))):
            out.update(k for (k,) in self.db.execute("SELECT key FROM walks WHERE kind=? AND status='finished' AND key "
                                                     "IN (%s)" % ",".join("?" * len(part)), (kind, *part)))
        return out

    def traded_conditions(self) -> set:
        return {r[0] for r in self.db.execute("SELECT DISTINCT condition_id FROM trades")}

    def resolution_rows(self, conditions) -> dict:
        """The resolution rows of `conditions` only, selected in the query."""
        out = {}
        for part in _chunks(sorted(set(conditions))):
            for cond, status, payouts, resolved_at, resolved_ts in self.db.execute(
                    "SELECT condition_id, status, payouts, resolved_at, resolved_ts FROM resolutions WHERE condition_id "
                    "IN (%s)" % ",".join("?" * len(part)), part):
                out[cond] = {"condition_id": cond, "status": status, "payouts": json.loads(payouts),
                             "resolved_at": resolved_at, "resolved_ts": resolved_ts}
        return out

    def counts_by_reason(self, read=None) -> dict:
        """{kind: {reason: rows}} of every row the store set aside (repeats, conflicts, out-of-span times, rejects).
        With `read` = (wallets, before, conditions, windows): only the rows of the walks and windows a development run
        reads (the trade walks of `wallets`, a row dated at or after `before` left out, an undated row counted; the
        resolutions of `conditions`; the price windows `windows`), counted in the query."""
        if read is None:
            out: dict = {}
            for kind, reason, n in self.db.execute("SELECT kind, reason, COUNT(*) FROM rejects GROUP BY kind, reason "
                                                   "ORDER BY kind, reason"):
                out.setdefault(kind, {})[reason] = n
            return out
        wallets, before, conditions, windows = read
        c: Counter = Counter()
        ts = "(CASE WHEN json_valid(raw) THEN json_extract(raw, '$.timestamp') END)"
        for kind, keys, extra, args in (
                ("trades", wallets, " AND NOT (typeof(%s) IN ('integer', 'real') AND %s >= ?)" % (ts, ts), (before,)),
                ("resolutions", conditions, "", ()), ("prices", windows, "", ())):
            for part in _chunks(sorted(set(keys))):
                for reason, n in self.db.execute(
                        "SELECT reason, COUNT(*) FROM rejects WHERE kind=? AND key IN (%s)%s GROUP BY reason"
                        % (",".join("?" * len(part)), extra), (kind, *part, *args)):
                    c[(kind, reason)] += n
        out = {}
        for (kind, reason), n in sorted(c.items()):
            out.setdefault(kind, {})[reason] = n
        return out

    def price_points(self, keys, counts: Counter | None = None) -> dict:
        """{window key: [Point]} of the named windows that finished (a window not finished is absent)."""
        out: dict = {}
        for k in sorted(set(keys)):
            if self.db.execute("SELECT 1 FROM walks WHERE kind='prices' AND key=? AND status='finished'",
                               (k,)).fetchone() is None:
                continue
            pts = []
            for ts, res, price in self.db.execute("SELECT timestamp, resolution_seconds, price FROM price_points "
                                                  "WHERE walk_key=? ORDER BY seq", (k,)):
                if not pd.is_number(price) or not isinstance(res, int) or not isinstance(ts, int):
                    if counts is not None:
                        counts["point_bad_row"] += 1
                    continue
                pts.append(Point(ts, res, dec(price)))
            out[k] = pts
        return out


TRADE_KEYS = ("seq", "proxy_wallet", "side", "token_id", "condition_id", "size", "price", "timestamp", "event_slug",
              "outcome_index", "transaction_hash", "slug")


def _window_points(db, key: str):
    """A price window's points one at a time in the order stored; None for a row of the wrong shape."""
    for ts, res, price in db.execute("SELECT timestamp, resolution_seconds, price FROM price_points WHERE walk_key=? "
                                     "ORDER BY seq", (key,)):
        if not pd.is_number(price) or not isinstance(res, int) or not isinstance(ts, int):
            yield None
            continue
        yield Point(ts, res, dec(price))


class _StoredPoints:
    """{window key: [Point]} of the named finished windows, each read from the store when it is asked for (one
    window in memory at a time); `db` a connection, or a store path opened read-only on first use."""

    def __init__(self, db, keys):
        self.keys, self._db = set(keys), db

    def __contains__(self, k) -> bool:
        return k in self.keys

    def get(self, k, default=None):
        if k not in self.keys:
            return default
        if not isinstance(self._db, sqlite3.Connection):
            self._db = sqlite3.connect(Path(self._db).resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
        return [p for p in _window_points(self._db, k) if p is not None]


def _count_bad_points(db, keys, counts: Counter) -> None:
    for k in sorted(keys):
        for p in _window_points(db, k):
            if p is None:
                counts["point_bad_row"] += 1


def _chunks(items, n: int = 500):
    for i in range(0, len(items), n):
        yield items[i:i + n]


def _resolutions(s: Store, conds) -> dict:
    return {c: resolution_from_row(r) for c, r in s.resolution_rows(conds).items()}


# ---------------------------------------------------------------- the reads, wallet by wallet (T47c)
def _bucket(ts):
    """The calendar month of a time (None for a time no month of the rule can hold)."""
    try:
        return month_of(ts)
    except (OverflowError, OSError, ValueError):
        return None


class MonthBook:
    """A wallet's book (see wallet_book) summed by calendar month: realized profit, resolved positions, shares
    traded, sells and sells beyond the holding. A standing window is whole months, so its sums are the Book's."""

    def __init__(self):
        self.realized: dict = defaultdict(int)
        self.resolved: dict = defaultdict(int)
        self.shares: dict = defaultdict(int)
        self.sells: dict = defaultdict(int)
        self.beyond: dict = defaultdict(int)
        self.any_beyond = False
        self.counts = Counter()

    def window(self, what: str, month) -> int:
        """The sum over the LOOKBACK_MONTHS calendar months before `month`."""
        d = getattr(self, what)
        return sum(d.get(add_months(month, -k), 0) for k in range(1, LOOKBACK_MONTHS + 1))


class _Opened:
    __slots__ = ("first", "total")

    def __init__(self, first, total):
        self.first, self.total = first, total


class _WalletFold:
    """One wallet's trades, given in time order (ties: seq), folded at once into its MonthBook (wallet_book's pass,
    its markets' resolutions placed at their times) and its new positions (new_positions' pass): the state held is
    by token and market, and a position waits only until its 24 hours have passed. `tokens_of` is wallet_book's
    (each market's tokens in the order first stored, each with its last stored outcome index), read beforehand.
    Positions: `keep` None keeps those that pass the entry tests; `keep` = (lo, hi) keeps, of those first bought in
    [lo, hi), the ones that pass and counts the others by (month, reason)."""

    def __init__(self, tokens_of: dict, resolutions: dict, keep):
        self.tokens_of, self.res, self.keep = tokens_of, resolutions, keep
        events = [(r.resolved_ts, c) for c, r in ((c, resolutions.get(c)) for c in tokens_of)
                  if r is not None and r.state != "unresolved"]
        events.sort(key=lambda e: e[0])            # stable: same-time resolutions in the order first stored
        self.events, self.next_event = events, 0
        self.book = MonthBook()
        self.held: dict = defaultdict(int)
        self.basis: dict = defaultdict(int)
        self.done: set = set()
        self.p_held: dict = defaultdict(dict)
        self.last_touch: dict = {}
        self.opened: dict = {}
        self.waiting: deque = deque()
        self.kept: list = []
        self.skipped = Counter()

    def add(self, t: Trade) -> None:
        while self.next_event < len(self.events) and self.events[self.next_event][0] <= t.ts:
            self._resolve(*self.events[self.next_event])
            self.next_event += 1
        while self.waiting and self.waiting[0].first.ts + BUY_WINDOW < t.ts:
            self._settle(self.waiting.popleft())
        self._position(t)
        self._trade(t)

    def finish(self) -> None:
        while self.next_event < len(self.events):
            self._resolve(*self.events[self.next_event])
            self.next_event += 1
        while self.waiting:
            self._settle(self.waiting.popleft())

    def _resolve(self, ts, cond) -> None:
        r, b = self.res[cond], self.book
        self.done.add(cond)
        for tok, oi in self.tokens_of[cond].items():
            if self.held[tok] > 0:
                m = _bucket(ts)
                b.realized[m] += idiv_half_up(self.held[tok] * r.payouts[oi], WIN_PAYOUT) - self.basis[tok]
                b.resolved[m] += 1
            self.held[tok], self.basis[tok] = 0, 0

    def _trade(self, t: Trade) -> None:
        b = self.book
        if t.condition in self.done:
            b.counts["trade_after_resolution"] += 1
            return
        m = _bucket(t.ts)
        b.shares[m] += t.size_micro
        if t.side == "BUY":
            self.held[t.token] += t.size_micro
            self.basis[t.token] += t.cash_micro
            return
        b.sells[m] += 1
        held = self.held[t.token]
        if t.size_micro <= held:
            removed = idiv_half_up(self.basis[t.token] * t.size_micro, held)
            b.realized[m] += t.cash_micro - removed
            self.held[t.token] -= t.size_micro
            self.basis[t.token] -= removed
        else:
            b.counts["sell_beyond_holding"] += 1
            b.beyond[m] += 1
            b.any_beyond = True
            if held > 0:
                b.realized[m] += idiv_half_up(t.cash_micro * held, t.size_micro) - self.basis[t.token]
            self.held[t.token], self.basis[t.token] = 0, 0

    def _position(self, t: Trade) -> None:
        ph = self.p_held[t.condition]
        if t.side == "BUY":
            holding = any(v > 0 for v in ph.values())
            recent = t.condition in self.last_touch and self.last_touch[t.condition] >= t.ts - NEW_WINDOW
            for o in self.opened.get(t.token, ()):  # every one still within its 24 hours (see add)
                o.total += t.cash_micro
            if not holding and not recent:
                o = _Opened(t, t.cash_micro)
                self.opened.setdefault(t.token, []).append(o)
                self.waiting.append(o)
            ph[t.token] = ph.get(t.token, 0) + t.size_micro
        else:
            ph[t.token] = max(0, ph.get(t.token, 0) - t.size_micro)
        self.last_touch[t.condition] = t.ts

    def _settle(self, o: _Opened) -> None:
        f = o.first
        same = self.opened[f.token]
        same.remove(o)
        if not same:
            del self.opened[f.token]
        pos = NewPosition(f.wallet, f.seq, f.token, f.condition, f.event, f.outcome_index, f.ts, f.price,
                          f.cash_micro, o.total, f.slug)
        o.first = None
        if self.keep is not None and not self.keep[0] <= pos.t1 < self.keep[1]:
            return
        why = position_skip(pos, self.res)
        if why is None:
            self.kept.append(pos)
        elif self.keep is not None:
            self.skipped[(month_of(pos.t1), why)] += 1


@dataclass
class _Folded:
    books: dict = field(default_factory=dict)
    positions: dict = field(default_factory=dict)
    skipped: dict = field(default_factory=dict)
    resolutions: dict = field(default_factory=dict)
    conditions: set = field(default_factory=set)
    unanswered: list = field(default_factory=list)
    first_ts: int | None = None
    refused: set = field(default_factory=set)        # `collect`: the markets read whose answer is "refused"
    refused_rows: int = 0                            # and the trade rows read that name them


def _fold(s: Store, wallets, end: int, spill: int, keep, counts: Counter | None = None, collect: bool = False,
          say=None, label: str = "", memory=None, guard=None) -> _Folded:
    """Every wallet of `wallets` read and folded in turn (see _WalletFold): the trades before `end` (and the next
    `spill` seconds' in tokens bought on the last day), each wallet's markets' resolutions fetched for it. One line a
    wallet; `guard(memory MB, i, n)` after each. `collect`: the conditions read and the wallets lacking an answer,
    and the markets read that the service refused (answer "refused") with the trade rows read that name them."""
    out = _Folded()
    t0, n = time.monotonic(), len(wallets)
    for i, w in enumerate(wallets, 1):
        rows, tokens_of, rows_of = 0, {}, Counter()
        for r in s.trade_stream(w, end, spill):
            rows += 1
            t, why = trade_from_row(w, r["seq"], r)
            if why:
                if counts is not None:
                    counts["trade_" + why] += 1
                continue
            tokens_of.setdefault(t.condition, {})[t.token] = t.outcome_index
            if collect:
                rows_of[t.condition] += 1
            if out.first_ts is None or t.ts < out.first_ts:
                out.first_ts = t.ts
        res = _resolutions(s, tokens_of)
        if collect:
            answered = s.resolution_answers(tokens_of)
            if any(c not in answered for c in tokens_of):
                out.unanswered.append(w)
            out.conditions.update(tokens_of)
            refused = [c for c in tokens_of if answered.get(c) == pd.REFUSED]
            out.refused.update(refused)
            out.refused_rows += sum(rows_of[c] for c in refused)
            del rows_of
        fold = _WalletFold(tokens_of, res, keep)
        for r in s.trade_stream(w, end, spill, by_time=True):
            t, why = trade_from_row(w, r["seq"], r)
            if not why:
                fold.add(t)
        fold.finish()
        out.books[w], out.positions[w], out.skipped[w] = fold.book, fold.kept, fold.skipped
        for p in fold.kept:
            out.resolutions[p.condition] = res[p.condition]
        del fold, res, tokens_of
        mb = (memory or rss_mb)()
        if say is not None:
            say("%s: wallet %d of %d (%s): %s rows read, %d s, memory %d MB" % (
                label, i, n, w[:10], format(rows, ","), time.monotonic() - t0, mb))
        if guard is not None:
            guard(mb, i, n)
    return out


_READING: dict = {"label": "load", "say": None, "limit": None, "claimed": False}


@contextlib.contextmanager
def _reading(label: str, say, limit, claimed: bool = False):
    """What `load` prints and checks while develop or sealed runs it (load's own arguments stay the period's)."""
    before = dict(_READING)
    _READING.update(label=label, say=say, limit=limit, claimed=claimed, peak=0)
    try:
        yield
    finally:
        _READING.clear()
        _READING.update(before)


def _reading_guard():
    label, say, limit, claimed = (_READING[k] for k in ("label", "say", "limit", "claimed"))
    said = []

    def guard(mb, i, n):
        _READING["peak"] = max(_READING.get("peak") or 0, mb)
        if limit is None or mb <= limit:
            return
        if claimed:                                # the period is spent: stopping now would lose it, so say it
            if not said and say is not None:
                said.append(True)
                say(("%s: resident memory %d MB is above the limit of %d MB (--max-memory-mb) at wallet %d of %d; not "
                     "stopped: the sealed period is claimed and a stop now would spend it without a result"
                     % (label, mb, limit, i, n)).upper())
            return
        raise MemoryStopped("stopped: resident memory %d MB is above the limit of %d MB (--max-memory-mb) at wallet "
                            "%d of %d of %s; nothing written%s" % (mb, limit, i, n, label, "; the sealed period is not "
                                                                   "claimed" if label.startswith("sealed") else ""))
    return guard


def _peak_mb() -> float:
    """This process's peak resident memory so far (ru_maxrss: bytes on macOS, kilobytes elsewhere)."""
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2 ** 20 if sys.platform == "darwin" else 2 ** 10)


def _say_err(msg: str) -> None:
    """develop's and sealed's own lines: to the error stream (the result table is the output), flushed at once."""
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- the pull (the lead runs it; never in tests)
def phase1_problems(s: Store, leave_out=()) -> list:
    """What phase 1 still lacks, from bookkeeping tables only: the candidate set, finished trade walks of every wallet
    not left out, an answer for every traded condition, no resolution walk left started."""
    leave = set(leave_out)
    if not s.board_read_at():
        return ["the boards were never read"]
    out = []
    open_wallets = [w for w in s.unfinished("trades") if w not in leave]
    if open_wallets:
        limited = s.page_limited("trades")
        out.append("trade walks of %d wallets not finished (%s); to leave them out: --leave-out %s" % (
            len(open_wallets), ", ".join("%s at the page limit (%d pages read)" % (w, limited[w]) if w in limited
                                         else w for w in open_wallets[:10]), " ".join(sorted(leave | set(open_wallets)))))
    missing = s.db.execute("SELECT COUNT(DISTINCT t.condition_id) FROM trades t LEFT JOIN resolution_answers a "
                           "ON a.condition_id = t.condition_id WHERE a.condition_id IS NULL").fetchone()[0]
    if missing:
        out.append("no resolution answer for %d traded conditions" % missing)
    started = s.db.execute("SELECT COUNT(*) FROM walks WHERE kind='resolutions' AND status!='finished'").fetchone()[0]
    if started:
        out.append("%d resolution walks started and not finished" % started)
    return out


def reading_problems(s: Store, plan: bool = True) -> list:
    """What the fifth amendment's reading still lacks, from bookkeeping alone (a counting query and the marker): rows
    of the oracle's shape stored and not read under the rule (no marker, or a re-reading that did not finish), a
    marker whose counts are not the store's rows, and (`plan`) a plan older than the reading."""
    n = s.oracle_rows()
    present, m = s.reading_marker()
    again = "run `copy_leaders reread-resolutions` on this store, then `pull --phase 2`"
    if present and m is None:
        return ["the store's resolution reading marker is malformed: %s" % again]
    out = []
    if n and (m is None or m.get("complete") is not True):
        out.append("%d resolution rows of the oracle's shape (rows that carry a price) are not yet read under the "
                   "fifth amendment (stored before it, or by a re-reading that did not finish): %s" % (n, again))
    elif m is not None:
        counts = m.get("counts")
        counted = sum(counts.values()) if isinstance(counts, dict) and all(
            isinstance(v, int) and not isinstance(v, bool) for v in counts.values()) else None
        if counted != n:
            out.append("the store holds %d resolution rows of the oracle's shape but its reading counted %s: %s"
                       % (n, counted, again))
    if plan and m is not None and m.get("plan_after_reading") is not True:
        out.append("the store's plan is older than its resolution reading (it was made before the resolution rows "
                   "were read under the fifth amendment, or no plan was made since): run pull --phase 2 to make it "
                   "again")
    return out


def reading_provenance(s: Store) -> dict:
    """The fifth amendment's counts as the store's marker holds them (zeros without one), whether the rows were read
    again by reread-resolutions, and whether the plan was made after the reading (None without a marker)."""
    present, m = s.reading_marker()
    counts = {k: 0 for k in pd.ORACLE_READINGS}
    if m is not None and isinstance(m.get("counts"), dict):
        for k in counts:
            v = m["counts"].get(k)
            counts[k] = v if isinstance(v, int) and not isinstance(v, bool) else 0
    return {"rule": READING_RULE, "rows_read_again": bool(m and m.get("by") == "reread" and m.get("complete") is True),
            "counts": counts, "plan_made_after_reading": None if not present else bool(m and m.get(
                "plan_after_reading") is True)}


def plan_store(s: Store, leave_out=(), say=None, memory=None, guard=None) -> dict:
    """Compute from phase 1 the leaders' qualifying positions (and their base price windows) of every development
    and sealed month, record them as the plan, and return them. Wallet by wallet (see _fold): one line a wallet
    through `say`, `guard` after each (it raises to stop; nothing is recorded then)."""
    leave = sorted(set(leave_out))
    done = s.finished_keys("trades")
    wallets = [w for w in s.candidates() if w not in leave and w in done]
    f = _fold(s, wallets, 2 ** 62, 0, None, say=say, label="phase 2: planning", memory=memory, guard=guard)
    books = {w: f.books[w] if w in f.books else MonthBook() for w in s.candidates() if w not in leave}
    months = _months_from("development", f.first_ts) + list(SEALED_MONTHS)
    targets = plan_targets(books, f.positions, f.resolutions, months)
    s.record_plan(targets, leave, months)
    return targets


PAGE_LIMIT = "page_limit"                 # a walk's status when it reached the reader's page cap with more promised
MAX_MEMORY_MB = 1500                      # the pull stops itself above this resident memory (--max-memory-mb)
RUNNING_EVERY = 100                       # a running line every this many pages inside one walk (phase 1)
PRICE_COUNTER_EVERY = 500                 # phase 2's counter line every this many finished price windows
RENUMBER_CHUNK = 50_000                   # rows renumbered by one statement at the end of a walk
COPY_WARNING = ("never copy the store file while a pull runs (a copy made alone mid-walk can show part of an "
                "unfinished walk); to copy it, stop the pull or use SQLite's own backup (sqlite3 STORE \".backup COPY\")")


class PullStopped(Exception):
    """The pull stopped itself: its resident memory went above the limit. The walk it was in is left unfinished
    (no row of it kept); a re-run starts that walk again from its first page."""


class MemoryStopped(PullStopped):
    """develop or sealed stopped by --max-memory-mb at a wallet, having written nothing."""


class _MemoryOver(Exception):
    def __init__(self, mb: float):
        super().__init__(mb)
        self.mb = mb


class _SpaceOver(Exception):
    """The store passed its size limit, or its disk's free space fell below the floor (the words say which)."""


def _existing_ancestor(path: Path) -> Path:
    a = Path(os.path.abspath(path)).parent
    while not a.exists():
        a = a.parent
    return a.resolve()


def check_store_home(path, repo=None) -> None:
    """Refuse, with nothing written, a pull store inside the repository (the nightly backup copies it) or on a
    disk other than the repository's (another disk, or the internal disk under an empty /Volumes folder when the
    repository's drive is not mounted)."""
    repo = Path(repo if repo is not None else REPO).resolve()
    a = _existing_ancestor(Path(path))
    if a == repo or repo in a.parents:
        raise Refused("the store %s is inside the repository, which the nightly backup copies; the default store "
                      "is %s (nothing written)" % (path, STORE))
    if os.stat(a).st_dev != os.stat(repo).st_dev:
        raise Refused("the store %s is not on the repository's disk (its nearest folder %s is on another disk; is "
                      "the drive mounted?); nothing written" % (path, a))


def store_bytes(path: Path) -> int:
    """The store's size with its rollback journal or write-ahead log, if any."""
    return sum(os.path.getsize(p) for p in (str(path), str(path) + "-journal", str(path) + "-wal")
               if os.path.exists(p))


def free_bytes(path: Path) -> int:
    st = os.statvfs(_existing_ancestor(Path(path)))
    return st.f_bavail * st.f_frsize


def space_problem(path: Path, max_store_gb, min_free_gb) -> str | None:
    """None, or in words why the store may not grow: past `max_store_gb`, or its disk under `min_free_gb` free."""
    if max_store_gb is not None:
        b = store_bytes(path)
        if b > max_store_gb * GB:
            return "the store is %.1f GB, above its limit of %s GB (--max-store-gb)" % (b / GB, max_store_gb)
    if min_free_gb is not None:
        f = free_bytes(path)
        if f < min_free_gb * GB:
            return "its disk has %.1f GB free, below the floor of %s GB (--min-free-gb)" % (f / GB, min_free_gb)
    return None


def _say(msg: str) -> None:
    """The pull's own line: printed and flushed at once, so a log file shows it while the pull runs."""
    print(msg, flush=True)


def _mach_resident_bytes() -> int:
    import ctypes

    class Info(ctypes.Structure):              # struct mach_task_basic_info
        _fields_ = [("virtual_size", ctypes.c_uint64), ("resident_size", ctypes.c_uint64),
                    ("resident_size_max", ctypes.c_uint64), ("user_time", ctypes.c_int32 * 2),
                    ("system_time", ctypes.c_int32 * 2), ("policy", ctypes.c_int32), ("suspend_count", ctypes.c_int32)]
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    task = ctypes.c_uint32.in_dll(libc, "mach_task_self_")
    info, count = Info(), ctypes.c_uint32(ctypes.sizeof(Info) // 4)
    if libc.task_info(task, 20, ctypes.byref(info), ctypes.byref(count)) != 0:     # MACH_TASK_BASIC_INFO
        raise OSError("task_info failed")
    return int(info.resident_size)


def rss_mb() -> float:
    """The process's own resident memory now, in MB: the task's resident size on macOS, /proc on Linux; where neither
    can be read, the peak so far (never below the present)."""
    if sys.platform == "darwin":
        try:
            return _mach_resident_bytes() / 2 ** 20
        except (OSError, AttributeError, ValueError):
            pass
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2 ** 20
    except (OSError, ValueError, IndexError):
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return peak / (2 ** 20 if sys.platform == "darwin" else 2 ** 10)


class _Sig:
    def __init__(self, d: bytes):
        self.d = d

    def __eq__(self, sig) -> bool:
        return self.d == _digest(sig)


def _digest(text: str) -> bytes:
    return hashlib.sha256(text.encode()).digest()[:16]


def _canonical(v) -> list:
    """One value of an identity as the old dict keys compared it (Python's ==, exactly): a bool is its int; a float
    with no fraction is that exact int (2**53 and 2.0**53 alike, 2**53 + 1 not; 0.0 and -0.0 are 0); any other float
    is its exact binary value; a string is never a number. A NaN is one value, as the parser's one NaN object was
    one key (none reaches here: a row's numbers are checked finite before its identity is taken)."""
    if isinstance(v, bool):
        v = int(v)
    if isinstance(v, int):
        return ["n", str(v)]
    if isinstance(v, float):
        if v != v:
            return ["nan"]
        if math.isfinite(v) and v.is_integer():
            return ["n", str(int(v))]
        return ["f", v.hex()]
    if isinstance(v, str):
        return ["s", v]
    if v is None:
        return ["none", ""]
    return ["r", type(v).__name__, repr(v)]


def _key_digest(k) -> bytes:
    """An identity as 16 bytes, its values compared exactly as dict keys compare them (see _canonical)."""
    return _digest(json.dumps([_canonical(v) for v in k]))


class _Seen:
    """The mapping a walk's identities span its pages with (see PolymarketData.walk_pages), on disk: a temporary table
    of the pull's connection (never in the store's file), keyed by a 16-byte digest of the identity and holding a
    16-byte digest of the first valid row's signature. Constant memory whatever the walk's size."""

    def __init__(self, db):
        self.db = db

    def __contains__(self, k) -> bool:
        return self.db.execute("SELECT 1 FROM temp.walk_seen WHERE k=?", (_key_digest(k),)).fetchone() is not None

    def __getitem__(self, k) -> _Sig:
        row = self.db.execute("SELECT sig FROM temp.walk_seen WHERE k=?", (_key_digest(k),)).fetchone()
        if row is None:
            raise KeyError(k)
        return _Sig(row[0])

    def __setitem__(self, k, sig: str) -> None:
        self.db.execute("INSERT INTO temp.walk_seen VALUES (?,?)", (_key_digest(k), _digest(sig)))


@dataclass
class _WalkState:
    pages: int = 0
    rows: int = 0
    rejects: Counter = field(default_factory=Counter)
    t0: float = 0.0


class _Run:
    """One pull's own bookkeeping: its lines, its clock, its memory guard (read after every page) and its totals."""

    def __init__(self, say, clock, memory, limit_mb: float, client):
        self.say, self.clock, self.memory, self.limit = say, clock, memory, limit_mb
        self.client, self.t0, self.req0 = client, clock(), client.requests
        self.walks, self.pages, self.rows, self.rejects = 0, 0, 0, Counter()
        self.walk_in_progress: str | None = None
        self.quiet = False                        # phase 2: no line per window, only the counter
        self.windows_planned, self.windows_done, self.points, self.counted = 0, 0, 0, 0
        self.space = None                         # a callable: None, or why the store may not grow (after every page)

    def counter(self) -> None:
        self.counted = self.windows_done
        self.say("phase 2: %d of %d price windows finished, %s points, %d s, memory %d MB" % (
            self.windows_done, self.windows_planned, format(self.points, ","), self.clock() - self.t0, self.memory()))

    def guard(self) -> float:
        mb = self.memory()
        if mb > self.limit:
            raise _MemoryOver(mb)
        return mb

    def after_page(self, label: str, st: _WalkState) -> None:
        self.pages += 1
        mb = self.memory()
        if st.pages % RUNNING_EVERY == 0 and not self.quiet:
            self.say("%s: %d pages, %s rows, %d s, memory %d MB" % (label, st.pages, format(st.rows, ","),
                                                                   self.clock() - st.t0, mb))
        if mb > self.limit:
            raise _MemoryOver(mb)
        why = self.space() if self.space is not None else None
        if why:
            raise _SpaceOver(why)

    def walk_done(self, label: str, st: _WalkState) -> None:
        self.walks += 1
        self.rows += st.rows
        self.rejects.update(st.rejects)
        if self.quiet:
            return
        self.say("%s finished: %d pages, %s rows, rejects %s, %d s" % (label, st.pages, format(st.rows, ","),
                                                                      dict(sorted(st.rejects.items())) or "none",
                                                                      self.clock() - st.t0))

    def seconds_a_request(self, s: Store):
        pace = s.meta("pull_pace")
        if isinstance(pace, dict) and pace.get("requests"):
            return pace["seconds"] / pace["requests"]
        return None

    def estimate(self, s: Store, n: int) -> str:
        spr = self.seconds_a_request(s)
        if spr is None:
            return "no pace was measured in phase 1, so no time is estimated"
        return "at the pace measured in phase 1 (%.2f seconds a request) that is at least %s" % (
            spr, _seconds(math.ceil(n * spr)))


def _stream(s: Store, run: _Run, kind: str, key: str, label: str, pages_of) -> None:
    """One walk, page by page into the store (see Store.put_page): it ends finished; or at the page limit with its
    own status and no row; or (an error, a kill, the memory guard) left started with no row."""
    st = _WalkState(t0=run.clock())
    s.begin_walk(kind, key)
    run.walk_in_progress = label
    conflicted: set = set()
    try:
        for w in pages_of(s.seen(), conflicted):
            s.put_page(kind, key, w, st)
            del w
            run.after_page(label, st)
        s.end_walk(kind, key, st, conflicted if kind == "prices" else None)
    except pd.PageCapHit as e:
        if kind != "trades":                       # a price window past its limit: unfinished, as any failed walk
            s.abandon_walk(kind, key)
            raise
        s.abandon_walk(kind, key, status=PAGE_LIMIT, pages=e.pages or st.pages)
        run.say("%s ended at the page limit: %d pages read and more promised; its rows removed; it stays out of the "
                "analysis until named with --leave-out" % (label, e.pages or st.pages))
        run.walk_in_progress = None
        return
    except BaseException:
        s.abandon_walk(kind, key)
        raise
    run.walk_in_progress = None
    run.walk_done(label, st)


def _label(kind: str, key: str) -> str:
    """A trade walk's name in phase 1's lines (a price window is named by its number only, see _read_windows)."""
    assert kind == "trades"
    return "trades %s" % key[:10]


@contextlib.contextmanager
def _store_lock(path: Path, exclusive: bool):
    """The advisory lock on STORE.lock: exclusive for the pull's whole life, shared while develop or sealed read;
    taken without waiting, refused in words; the kernel releases it when the process ends, however it ends."""
    lock = Path(str(path) + ".lock")
    try:
        fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as first:
        try:                                       # a reader may lock a lock file it can only read
            if exclusive:
                raise first
            fd = os.open(str(lock), os.O_RDONLY)
        except OSError as e:
            raise Refused("cannot create or open the lock file %s (%s): whether a pull is running on this store "
                          "cannot be known, so nothing is read (nothing written)" % (lock, e.strerror or e)) from None
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("a pull is running on this store (%s is locked%s): wait for it to end or stop it (nothing "
                          "done)" % (lock, ", or develop or sealed is reading the store" if exclusive else "")) from None
        yield
    finally:
        os.close(fd)


def _set_temp_folder(folder: str) -> None:
    """SQLite's folder for its temporary files (process-wide; '' is SQLite's own default)."""
    db = sqlite3.connect(":memory:")
    try:
        db.execute("PRAGMA temp_store_directory = '%s'" % folder.replace("'", "''"))
    finally:
        db.close()


def check_integrity(path) -> None:
    """Refuses, in words and with nothing written, a store that fails SQLite's PRAGMA quick_check (read-only): the
    pages, records and free list checked; not that each index matches its table (the cost: see the module's doc)."""
    check_own_shape(path)
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
    try:
        rows = [r[0] for r in db.execute("PRAGMA quick_check(10)")]
    except sqlite3.DatabaseError as e:
        rows = [str(e)]
    finally:
        db.close()
    if rows != ["ok"]:
        raise Refused("the store %s fails SQLite's integrity check (PRAGMA quick_check: %s; nothing written)"
                      % (path, "; ".join(rows[:5])))


def pull(store_path, client: pd.PolymarketData, phase: int = 1, leave_out=(), say=None, *,
         max_memory_mb: float = MAX_MEMORY_MB, memory=None, clock=None, page_cap: int = pd.DEFAULT_PAGE_CAP,
         max_store_gb: float | None = None, min_free_gb: float | None = None, home_check: bool = False) -> dict:
    """Fill the store, asking only for what is missing, one page at a time (see Store.put_page). Walks that fail
    stay unfinished (PullIncomplete names them); a wallet's trade walk at the page limit ends with its own status
    and the pull goes on; above `max_memory_mb` of resident memory (read after every page) the pull stops itself
    (PullStopped). With `max_store_gb` or `min_free_gb` (the command line always passes both) it refuses to start
    when the store is already past its size limit or its disk under the free-space floor, and stops itself the same
    way as for memory when either is crossed (both read after every page). `home_check` (the command line): first
    refuse a store inside the repository or on another disk (check_store_home). For its whole life it holds the
    store's lock (a second pull refuses) and keeps SQLite's temporary files in STORE.pull-tmp beside the store."""
    if phase not in (1, 2):
        raise ValueError("phase is 1 or 2")
    path = Path(store_path)
    if home_check:
        check_store_home(path)
    why = space_problem(path, max_store_gb, min_free_gb)
    if why:
        raise Refused("%s; no pull started, nothing written" % why)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = say or _say
    first = [True]

    def said(m: str) -> None:
        if first:
            first.clear()
            m = "%s; %s" % (m, COPY_WARNING)
        out(m)
    with _store_lock(path, exclusive=True):
        tmp = Path(str(path) + ".pull-tmp")
        shutil.rmtree(tmp, ignore_errors=True)     # a leftover of a killed pull
        tmp.mkdir()
        _set_temp_folder(str(tmp.resolve()))
        try:
            space = None
            if max_store_gb is not None or min_free_gb is not None:
                space = lambda: space_problem(path, max_store_gb, min_free_gb)   # noqa: E731
            return _pull(path, client, phase, leave_out, said, max_memory_mb, memory, clock, page_cap, space)
        finally:
            _set_temp_folder("")
            shutil.rmtree(tmp, ignore_errors=True)


def _pull(store_path, client, phase, leave_out, say, max_memory_mb, memory, clock, page_cap, space=None) -> dict:
    run = _Run(say, clock or time.monotonic, memory or rss_mb, max_memory_mb, client)
    run.space = space
    errors: list = []
    stopped = None
    with Store(store_path, make_id=True) as s:     # the pull makes the store and its id
        try:
            if phase == 1:
                _pull_phase1(s, client, run, errors, page_cap)
            else:
                _pull_phase2(s, client, run, leave_out, errors)
        except _MemoryOver as e:
            stopped = e
            say("stopped: resident memory %d MB is above the limit of %d MB (--max-memory-mb); the walk in progress "
                "(%s) is left unfinished with no row kept" % (e.mb, max_memory_mb, run.walk_in_progress or "none"))
        except _SpaceOver as e:
            stopped = e
            say("stopped: %s; the walk in progress (%s) is left unfinished with no row kept"
                % (e, run.walk_in_progress or "none"))
        if phase == 1:
            pace = s.meta("pull_pace") or {"requests": 0, "seconds": 0.0}
            pace = {"requests": pace["requests"] + client.requests - run.req0,
                    "seconds": pace["seconds"] + run.clock() - run.t0}
            s.set_meta("pull_pace", pace)
        s.set_meta("last_pull_phase_%d_ended_at" % phase, _now())
        s.commit()
        limited = s.page_limited("trades")
        _summary(s, run, phase, errors, limited)
    if isinstance(stopped, _SpaceOver):
        raise PullStopped("stopped: %s; free space or raise the limit, then re-run to go on" % stopped)
    if stopped is not None:
        raise PullStopped("stopped: resident memory %d MB above the limit of %d MB; re-run to go on"
                          % (stopped.mb, max_memory_mb))
    if errors:
        raise PullIncomplete("%d walks did not finish (they stay unfinished): %s" % (len(errors), "; ".join(errors[:20])))
    return {"requests": client.requests, "page_limit": sorted(limited)}


def _summary(s: Store, run: _Run, phase: int, errors: list, limited: dict) -> None:
    cands = s.candidates()
    done = s.finished_keys("trades")
    open_wallets = [w for w in cands if w not in done and w not in limited]
    open_res = s.db.execute("SELECT COUNT(*) FROM walks WHERE kind='resolutions' AND status!='finished'").fetchone()[0]
    open_prices = s.db.execute("SELECT COUNT(*) FROM walks WHERE kind='prices' AND status!='finished'").fetchone()[0]
    unfinished = (["wallets " + ", ".join(w[:10] for w in open_wallets)] if open_wallets else []) + \
        (["%d resolution walks" % open_res] if open_res else []) + (["%d price windows" % open_prices] if open_prices
                                                                     else [])
    at_limit = ("at the page limit (left out until named with --leave-out): %s; " % ", ".join(
        "%s (%d pages)" % (w, n) for w, n in sorted(limited.items()))) if limited else ""
    run.say("phase %d ended: %d of %d wallets finished; this run %d walks, %d pages, %s rows, rejects %s, %d requests, "
            "%d s; %sunfinished: %s" % (
                phase, len([w for w in cands if w in done]), len(cands), run.walks, run.pages, format(run.rows, ","),
                dict(sorted(run.rejects.items())) or "none", run.client.requests - run.req0, run.clock() - run.t0,
                at_limit, "; ".join(unfinished) or "none"))


def _guarded(errors, label, fn, plain: bool = False) -> None:
    """Run one walk; a failure of the service or of the connection (after the reader's bounded tries) leaves it
    unfinished and the pull goes on. `plain` (a price window): the failure's kind only, never its address."""
    try:
        fn()
    except (pd.HttpError, pd.PolymarketDataError, OSError, http.client.HTTPException) as e:
        why = e
        if plain:
            why = ("HTTP %s" % e.status if isinstance(e, pd.HttpError) else
                   "more pages promised past the reader's limit" if isinstance(e, pd.PageCapHit) else type(e).__name__)
        errors.append("%s: %s" % (label, why))


def _pull_phase1(s: Store, client, run: _Run, errors, page_cap: int) -> None:
    say = run.say
    if not s.board_read_at():
        say("phase 1: reading the two profit boards (2 requests): the candidate set, read once")
        s.put_boards({"all": client.leaderboard("all"), "month": client.leaderboard("month")})
        s.commit()
        run.guard()
    cands, done, limited = s.candidates(), s.finished_keys("trades"), s.page_limited("trades")
    todo = [w for w in cands if w not in done and w not in limited]
    spr = run.seconds_a_request(s)
    say("phase 1: %d candidate wallets: %d finished before, %d ended at the page limit before, %d to read now. The "
        "number of pages of each wallet's trades (1,000 trades a page, at most %d pages) is not known in advance, so "
        "no time is estimated; %s" % (len(cands), len([w for w in cands if w in done]), len(limited), len(todo),
                                      page_cap, "the service answered at %.2f seconds a request before" % spr
                                      if spr else "the pace is measured as the pull goes"))
    for w in todo:
        _guarded(errors, "trades %s" % w, lambda w=w: _stream(
            s, run, "trades", w, _label("trades", w),
            lambda ids, conflicted: client.trade_pages(w, page_cap=page_cap, ids=ids)))
    conds = sorted(s.traded_conditions() - set(s.resolution_answers()))
    n = -(-len(conds) // pd.MAX_CONDITIONS)
    elapsed, made = run.clock() - run.t0, client.requests - run.req0
    say("phase 1: about to make %d resolution requests for %d conditions; %s" % (
        n, len(conds), "at the pace measured so far (%.2f seconds a request) that is at least %s"
        % (elapsed / made, _seconds(math.ceil(n * elapsed / made))) if made else "no pace measured yet"))
    for c in conds:
        s.start_walk("resolutions", c)
    s.commit()
    for i in range(0, len(conds), pd.MAX_CONDITIONS):
        part = conds[i:i + pd.MAX_CONDITIONS]

        def told(c, i=i):                          # a refused request: its counts only, never an id
            say("resolutions %d of %d: the service refused a request of %d ids (HTTP 400); asked again in halves "
                "with %d more requests: %d ids answered, %d ids refused as invalid when asked alone%s" % (
                    i // pd.MAX_CONDITIONS + 1, n, c["asked"], c["requests"], c["answered"], c["refused"],
                    "" if c["finished"] else "; stopped by another failure: %d ids stay unfinished"
                    % (c["asked"] - c["answered"] - c["refused"])))

        def one(part=part, i=i):
            t = run.clock()
            for batch, w, answers in client.resolution_batches(part, narrowed=told):
                s.finish_resolutions(batch, w, answers)
                s.commit()
                run.pages += 1
                run.rows += len(w.rows)
                run.rejects.update(w.rejects)
                say("resolutions %d of %d finished: %d ids, %d rows, rejects %s, %d s" % (
                    i // pd.MAX_CONDITIONS + 1, n, len(batch), len(w.rows), dict(sorted(w.rejects.items())) or "none",
                    run.clock() - t))
                run.guard()
        _guarded(errors, "resolutions from %s" % part[0], one)
        s.commit()


def add_ten_minute_windows(s: Store) -> dict:
    """Add to the plan the 10-minute windows its finished main windows call for (by grain only); returns them."""
    plan = s.plan()
    res = _resolutions(s, {tg.condition for tg in plan.values()})
    main = [price_key(tg.token, tg.t1 + DELAY) for tg in plan.values()]
    windows = ten_minute_windows(plan, _StoredPoints(s.db, s.finished_among("prices", main)), res)
    s.add_plan_windows(windows)
    meta = s.meta("plan") or {}
    meta.update({"ten_minute_windows_added": True, "windows": len(s.plan_windows())})
    s.set_meta("plan", meta)
    return windows


def _read_windows(s: Store, client, run: _Run, windows: dict, errors) -> None:
    """The windows in key order, each named by its number only; a counter line every PRICE_COUNTER_EVERY finished
    windows and at the end."""
    keys = sorted(windows)
    first = run.windows_planned + 1
    run.windows_planned += len(keys)
    run.quiet = True
    try:
        for j, k in enumerate(keys, first):
            wd, label = windows[k], "price window %d of %d" % (j, run.windows_planned)
            n_errors, rows = len(errors), run.rows
            _guarded(errors, label, lambda k=k, wd=wd, label=label: _stream(
                s, run, "prices", k, label,
                lambda ids, conflicted: client.price_pages(wd.token, wd.start, wd.start + PRICE_SPAN, ids=ids,
                                                           conflicted=conflicted)), plain=True)
            if len(errors) == n_errors:
                run.windows_done += 1
                run.points += run.rows - rows
                if run.windows_done % PRICE_COUNTER_EVERY == 0:
                    run.counter()
    finally:
        run.quiet = False
    if keys and run.windows_done != run.counted:
        run.counter()


def _pull_phase2(s: Store, client, run: _Run, leave_out, errors) -> None:
    problems = phase1_problems(s, leave_out)
    if problems:
        raise Refused("phase 1 is unfinished: %s; finish it (or name the wallets with --leave-out)" % "; ".join(problems))
    unread = reading_problems(s, plan=False)
    if unread:
        raise Refused("phase 2 is not started (nothing asked): %s" % "; ".join(unread))
    marked = s.reading_marker()[0]
    before = s.finished_keys("prices")             # the windows read before this run
    _phase2_windows(s, client, run, leave_out, errors, marked)
    if marked:                                     # the plan made again after the reading: what it kept
        plan = set(s.plan_windows())
        run.say("phase 2: the plan made from the resolution rows as now read holds %d price windows: %d were read "
                "before this run (kept, not asked again) and %d are new to it; %d windows read before are left unused "
                "(no longer in the plan; their rows stay in the store)" % (
                    len(plan), len(plan & before), len(plan - before), len(before - plan)))


def _phase2_windows(s: Store, client, run: _Run, leave_out, errors, marked: bool) -> None:
    def guard(mb, i, n):
        if mb > run.limit:
            raise _MemoryOver(mb)
    plan = plan_store(s, leave_out, say=run.say, memory=run.memory, guard=guard)
    if marked:
        s.plan_made_after_reading()                # with the plan, in its transaction
    s.commit()
    done = s.finished_keys("prices")
    todo = {k: wd for k, wd in s.plan_windows().items() if k not in done}
    run.say("phase 2: %d positions planned; %d price windows to read (one hour, six hours and 24 hours after each "
            "first purchase), so at least that many requests (more if a window has more than one page); %s"
            % (len(plan), len(todo), run.estimate(s, len(todo))))
    _read_windows(s, client, run, todo, errors)
    if errors:
        return                                     # the 10-minute step waits for every main window
    done = s.finished_keys("prices")
    ten = {k: wd for k, wd in add_ten_minute_windows(s).items() if k not in done}
    s.commit()
    run.say("phase 2: %d price windows to read for the 10-minute figure of positions priced at a five-minute grain, "
            "so at least that many requests (more if a window has more than one page); %s"
            % (len(ten), run.estimate(s, len(ten))))
    _read_windows(s, client, run, ten, errors)


# ---------------------------------------------------------------- the stored resolution rows read again (no request)
def reread_resolutions(store_path, say=None, wall=None) -> dict:
    """reread-resolutions: every resolution row of the store read again AS IT WAS RECEIVED (its `raw` column) by the
    reader's own rule (pd.validate_resolution, the fifth amendment): for each row of the oracle's shape the stored
    status, payouts, resolved_at and resolved_ts become what the rule gives. No request is made (no client exists
    here); no `raw`, no row of another table and no row of the reported shape (or of neither) is changed. It holds the
    store's exclusive lock for its whole life (it refuses while a pull, develop or sealed holds it), refuses a store
    whose sealed period was spent, works in transactions of REREAD_CHUNK rows with a line every REREAD_EVERY rows,
    can be stopped at any point and run again (a second complete run changes nothing and says so), and leaves in
    `meta` the marker READING_KEY: the counts by reading, that it finished, and whether the plan was made after it.
    The time span is the reader's own: one day after this run started."""
    path = Path(store_path)
    out = say or _say
    if not path.is_file():
        raise Refused("the store %s is missing (nothing written)" % path)
    with _store_lock(path, exclusive=True):
        with Store(path, own=True) as s:
            sid = s.checked_id()
            if s.meta_raw("sealed_marker")[0]:
                raise Refused("the sealed period of store %s was already run: its resolution rows are not read again "
                              "(nothing written)" % sid)
            return _reread(s, out, int((wall or time.time)()) + pd.TS_AFTER_START)


def _reread(s: Store, say, ts_max: int) -> dict:
    total = s.db.execute("SELECT COUNT(*) FROM resolutions").fetchone()[0]
    present, prev = s.reading_marker()
    say("reread-resolutions: reading again the %s resolution rows of this store as they were received, under the "
        "fifth amendment (%s); no request is made; %s rows a transaction, a line every %s rows"
        % (format(total, ","), FIFTH_AMENDMENT_COMMIT, format(REREAD_CHUNK, ","), format(REREAD_EVERY, ",")))
    t0 = time.monotonic()
    counts, other, unreadable, changed, seen, last, lines, marked = Counter(), 0, 0, 0, 0, 0, 0, False
    while True:
        rows = s.db.execute("SELECT rowid, status, payouts, resolved_at, resolved_ts, raw FROM resolutions WHERE "
                            "rowid > ? ORDER BY rowid LIMIT ?", (last, REREAD_CHUNK)).fetchall()
        if not rows:
            break
        updates = []
        for rowid, status, payouts, resolved_at, resolved_ts, raw in rows:
            try:
                doc = json.loads(raw)
            except (TypeError, ValueError, RecursionError):
                unreadable += 1
                continue
            if not isinstance(doc, dict) or "price" not in doc:
                other += 1                         # the reported shape, or neither: left exactly as it is
                continue
            good, why = pd.validate_resolution(doc, ts_max)
            if why is not None:                    # kept when it was stored, not now: left as it is, and counted
                unreadable += 1
                continue
            counts[good["reading"]] += 1
            new = (good["status"], _j(good["payouts"]), good["resolved_at"], good["resolved_ts"])
            if new != (status, payouts, resolved_at, resolved_ts):
                updates.append(new + (rowid,))
        seen += len(rows)
        last = rows[-1][0]
        if updates:
            s.db.executemany("UPDATE resolutions SET status=?, payouts=?, resolved_at=?, resolved_ts=? WHERE rowid=?",
                             updates)
            changed += len(updates)
            if not marked:                         # with the first change: the reading is unfinished, the plan old
                s.set_meta(READING_KEY, {"rule": READING_RULE, "by": "reread", "complete": False, "counts": None,
                                         "plan_after_reading": False})
                marked = True
        s.commit()
        if seen // REREAD_EVERY > lines:
            lines = seen // REREAD_EVERY
            say("reread-resolutions: %s of %s rows read again, %s of the oracle's shape, %s changed, %d s" % (
                format(seen, ","), format(total, ","), format(sum(counts.values()), ","), format(changed, ","),
                time.monotonic() - t0))
    if changed:                                    # the plan was made from the rows as first read
        plan_after = False
    elif not present:                              # nothing changed: any plan was made from the rows as they are
        plan_after = True
    else:
        plan_after = prev is not None and prev.get("plan_after_reading") is True
    final = {"rule": READING_RULE, "by": "reread", "complete": True,
             "counts": {k: counts[k] for k in pd.ORACLE_READINGS}, "plan_after_reading": plan_after}
    if not (prev is not None and {k: v for k, v in prev.items() if k != "finished_at"} == final):
        s.set_meta(READING_KEY, dict(final, finished_at=_now()))
        s.commit()
    c = final["counts"]
    say("reread-resolutions ended: %s rows read again, no request made; of the oracle's shape %d: first %d, second "
        "%d, half %d, not resolved by status %d, not resolved by price %d, bad time %d, mixing the two shapes %d; "
        "reported or neither shape, left as they were: %d; %schanged this run: %d; %d s%s" % (
            format(seen, ","), sum(c.values()), c["first"], c["second"], c["half"], c["not_resolved_status"],
            c["not_resolved_price"], c["bad_time"], c["mixed_shape"], other,
            "rows that could not be read, left as they were (develop and sealed refuse until they are): %d; "
            % unreadable if unreadable else "", changed, time.monotonic() - t0,
            "; nothing changed: the rows were already read under the fifth amendment" if not changed else
            "; the plan is now older than the reading: run pull --phase 2 to make it again"))
    return {"rows": seen, "counts": c, "changed": changed, "other": other, "unreadable": unreadable}


# ---------------------------------------------------------------- loading, with the period wall
@dataclass
class Data:
    """One period's data as the analysis needs it, none of it growing with the trades: each wallet's MonthBook, its
    new positions that pass the entry tests (first bought in the period), the others counted by (month, reason),
    the resolutions of those positions' markets, and the price windows (read when used)."""
    period: str
    candidates: list
    books: dict
    positions: dict
    skipped: dict
    resolutions: dict
    points: "_StoredPoints"
    counts: Counter
    wallets_left_out: list
    unfinished_left_out: list
    months: list
    store_counts: dict = field(default_factory=dict)
    refused: dict = field(default_factory=dict)      # the two counts of the fourth amendment (see REFUSED_COUNTS)


REFUSED_COUNTS = ("refused_markets", "trade_rows_naming_refused_markets")


def _period_bounds(period: str) -> tuple[int, int]:
    """(first purchases on or after, first purchases before) of a period."""
    if period == "development":
        return 0, SEALED_START
    if period == "sealed":
        return SEALED_START, SEALED_END
    raise ValueError(period)


def load(store, period: str, leave_out=()) -> Data:
    """The data of one period, the wall applied in the reads (see the module's note on what a development run
    reads): trades before the period's end, and the next day's only in tokens bought on its last day; the resolutions
    of those trades' markets; the price windows of this period's positions only. Refuses an unfinished pull unless
    every wallet it touches is left out, and a store without a well-formed id."""
    lo, hi = _period_bounds(period)
    path = Path(store)
    if not path.is_file():
        raise Refused("the store %s is missing: run pull first" % path)
    counts = Counter()
    with Store(path, own=True) as s:
        s.checked_id()
        cands = s.candidates()
        if not cands:
            raise Refused("the store holds no candidate set: run pull first")
        leave = sorted(set(leave_out))
        unknown = [w for w in leave if w not in cands]
        if unknown:
            raise Refused("not in the candidate set: %s" % unknown)
        kept = [w for w in cands if w not in leave]
        limited = s.page_limited("trades")
        implicated = {w: ["trades walk ended at the page limit (%d pages read)" % limited[w] if w in limited
                          else "trades walk"] for w in s.unfinished("trades")}
        done = s.finished_keys("trades")
        f = _fold(s, [w for w in kept if w in done], hi, SPILL, (lo, hi), counts, collect=True,
                  say=_READING["say"], label=_READING["label"], guard=_reading_guard())
        for w in f.unanswered:
            implicated.setdefault(w, []).append("resolutions")
        resolutions = f.resolutions
        books = {w: f.books[w] if w in f.books else MonthBook() for w in kept}
        months = _months_from(period, f.first_ts)
        targets = {k: tg for k, tg in plan_targets(books, f.positions, resolutions, months).items() if lo <= tg.t1 < hi}
        windows = base_windows(targets)
        points = _StoredPoints(s.db, s.finished_among("prices", windows))
        _count_bad_points(s.db, points.keys, counts)
        windows.update(ten_minute_windows(targets, points, resolutions))
        points = _StoredPoints(path, s.finished_among("prices", windows))
        _count_bad_points(s.db, points.keys, counts)
        not_pulled = Counter()                     # counted by wallet: no token, market or time is printed
        for k, wd in windows.items():
            if k not in points:
                for w in targets[wd.target].wallets:
                    not_pulled[w] += 1
        for w, n in not_pulled.items():
            implicated.setdefault(w, []).append("%d price windows not pulled (pull them with: pull --phase 2)" % n)
        missing = sorted(w for w in implicated if w not in leave)
        if missing:
            raise Refused("the pull is unfinished for wallets %s (%s); to run without them use: --leave-out %s"
                          % (missing, "; ".join("%s: %s" % (w, implicated[w][0]) for w in missing[:10]),
                             " ".join(sorted(set(leave) | set(missing)))))
        if period == "development":                 # only what a development run reads; sealed: the whole store
            store_counts = s.counts_by_reason(read=(list(f.books), hi, f.conditions, list(windows)))
        else:
            store_counts = s.counts_by_reason()
    return Data(period, kept, books, f.positions, f.skipped, resolutions, points, counts, leave,
                sorted(w for w in implicated if w in leave), months, store_counts,
                dict(zip(REFUSED_COUNTS, (len(f.refused), f.refused_rows))))


# ---------------------------------------------------------------- the analysis
def books_of(data: Data) -> dict:
    return data.books


def _info_block(trades, cost: int, **extra) -> dict:
    d = stats(trades, cost)
    d.update(extra)
    d["note"] = NOTE
    return d


def _quantile(xs, q: Fraction):
    """The nearest-rank quantile of whole numbers: the smallest x with at least q of the values at or below it."""
    if not xs:
        return None
    xs = sorted(xs)
    k = -(-(q.numerator * len(xs)) // q.denominator)
    return xs[max(k, 1) - 1]


def _point_table(trades, passed: Counter) -> dict:
    grains = Counter(str(t.grain) for t in trades)
    waits = [t.wait_seconds for t in trades]
    return {"note": NOTE, "grain_seconds": dict(sorted(grains.items(), key=lambda kv: int(kv[0]))),
            "delay_seconds": {"median": _quantile(waits, Fraction(1, 2)), "p90": _quantile(waits, Fraction(9, 10))},
            "points_passed_over": dict(sorted(passed.items()))}


def analyze(data: Data) -> dict:
    lo, hi = _period_bounds(data.period)
    books = books_of(data)
    positions = data.positions
    book_counts = Counter()
    for b in books.values():
        book_counts.update(b.counts)
    info_delays = HORIZONS[1:] + (TEN_MINUTES,)
    main, info_trades, info_skips = [], {k: [] for k, _ in info_delays}, {k: Counter() for k, _ in info_delays}
    wallet_skips, position_skips, months_left_out, passed, table = Counter(), Counter(), Counter(), Counter(), []
    leader_months = []
    for m in data.months:
        leaders, wsk = leaders_of(books, m)
        wallet_skips.update(wsk)
        if not leaders:
            months_left_out["fewer_than_3_leaders"] += 1
            table.append({"month": month_name(m), "leaders": [], "left_out": "fewer_than_3_leaders", "copied": 0,
                          "positions": 0})
            continue
        leader_months += [(m, w) for w in leaders]
        m0, m1 = month_start(*m), month_start(*add_months(m, 1))
        pos = [p for w in leaders for p in positions.get(w, []) if m0 <= p.t1 < m1 and lo <= p.t1 < hi]
        pre = Counter()                            # the positions that failed an entry test, counted at the fold
        for w in leaders:
            for (mm, why), n in data.skipped.get(w, {}).items():
                if mm == m:
                    pre[why] += n
        got, sk = copy_trades(pos, data.resolutions, data.points, DELAY, passed)
        main += got
        position_skips.update(sk)
        position_skips.update(pre)
        for k, d in info_delays:
            g, s2 = copy_trades(pos, data.resolutions, data.points, d)
            s2.update(pre)
            if k == TEN_MINUTES[0]:
                # read only where the main point's grain is five minutes or finer; the figure only at that grain
                s2["main_point_coarser_than_5_minutes"] = s2.pop("no_price_window", 0)
                s2["point_coarser_than_5_minutes"] = sum(1 for t in g if t.grain > FINE_GRAIN)
                g = [t for t in g if t.grain <= FINE_GRAIN]
                s2 = +s2
            info_trades[k] += g
            info_skips[k].update(s2)
        table.append({"month": month_name(m), "leaders": leaders, "left_out": None, "copied": len(got),
                      "positions": len(pos) + sum(pre.values())})
    info = {k: _info_block(info_trades[k], COST_CENTS, delay_seconds=d, position_skips=dict(sorted(info_skips[k].items())))
            for k, d in info_delays}
    info["cost_4_cents"] = _info_block(main, 4)
    info["cost_2_cents"] = _info_block(main, 2)
    info["cost_0_cents"] = _info_block(main, 0)
    info["sports"] = _info_block([t for t in main if t.sports], COST_CENTS, rule="event slug starts with a league prefix")
    info["everything_else"] = _info_block([t for t in main if not t.sports], COST_CENTS)
    info["first_purchase_over_10000"] = _info_block([t for t in main if t.first_cash_micro > BIG_FIRST_MICRO], COST_CENTS)
    own = [(1_000_000 if t.win else 0) - t.leader_price_micro for t in main]
    info["leaders_own_prices"] = {"note": NOTE, "trades": len(main), "events": len({t.event for t in main}),
                                  "cost_cents": 0, "mean_cents": (sum(own) / len(own) / 10_000) if own else None}
    info["follow_point"] = _point_table(main, passed)
    return {"period": data.period, "months": [month_name(m) for m in data.months], "candidates": len(data.candidates),
            "wallets_left_out": data.wallets_left_out, "unfinished_left_out": data.unfinished_left_out,
            "load_rejects": dict(sorted(data.counts.items())), "book_counts": dict(sorted(book_counts.items())),
            "store_counts": data.store_counts,
            "sells_beyond_holding": sells_beyond_summary(books, leader_months),
            "month_table": table, "months_left_out": dict(months_left_out),
            "wallet_skips": dict(sorted(wallet_skips.items())), "position_skips": dict(sorted(position_skips.items())),
            "main": evaluate(main, COST_CENTS), "information": info}


def development_result(data: Data) -> dict:
    r = analyze(data)
    ev = r.pop("main")
    failed = _failures(ev)
    r["step_1"] = dict(ev, thresholds={"p_limit": float(P_LIMIT)}, failed=failed,
                       verdict="FAIL" if failed else "PROCEED")
    return r


def sealed_result(data: Data) -> dict:
    r = analyze(data)
    ev = r.pop("main")
    failed = _failures(ev)
    if ev["trades"] < SEALED_MIN_TRADES:
        failed.append("trades_below_%d" % SEALED_MIN_TRADES)
    if ev["events"] < SEALED_MIN_EVENTS:
        failed.append("events_below_%d" % SEALED_MIN_EVENTS)
    r["stats"] = ev
    r["verdict"] = {"thresholds": {"min_trades": SEALED_MIN_TRADES, "min_events": SEALED_MIN_EVENTS,
                                   "p_limit": float(P_LIMIT)}, "failed": failed, "verdict": "FAIL" if failed else "PASS"}
    return r


# ---------------------------------------------------------------- files
def code_sha256() -> str:
    h = hashlib.sha256(Path(__file__).read_bytes())
    h.update(Path(pd.__file__).read_bytes())
    return h.hexdigest()


def _dump(doc: dict) -> bytes:
    return (json.dumps(doc, sort_keys=True, indent=1) + "\n").encode()


def _write_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, path)


# The readings the program takes where the prediction document is silent (printed with every result).
READINGS = (
    "A wallet's cost of a token is its average cost; a sale removes cost in proportion to the shares sold.",
    "Profit counts when it is realised inside the three-month window: at a sale, or at the market's resolution.",
    "A resolved position is a token the wallet still held when its market resolved.",
    "A profit of zero or less does not qualify.",
    "Ties in profit are broken by wallet name.",
    "Shares sold beyond what the wallet's trades show it held earn nothing (counted); every trade, such a sale "
    "included, starts the 30-day count of the new-position test again.",
    "A wallet's trades at or after its market's resolution are ignored (counted).",
    "Development starts three months after the earliest trade read and ends with June 2026.",
    "A position whose event slug is empty is left out (counted).",
    "One copied trade per leader per new position: two leaders in the same position give two copied trades.",
    "The figure for first purchases over 10,000 dollars uses the first fill only.",
    "Sports are decided by the event or market slug's prefix (a fixed list of league prefixes).",
    "The 0.05 to 0.95 guard is applied to the recorded price before rounding to the cent.",
    "More than one resolution row for a condition, when they differ, is not trusted: the condition is taken as "
    "unresolved.",
    "A trade row's identity is wallet, transaction hash, token, condition, side, size, price, time and outcome "
    "index; a price point's is token, time and grain; a resolution row's is the whole row; a repeat is dropped and "
    "counted.",
    "Times are whole epoch seconds from 2020-01-01 to one day after the pull started; others are counted rejects.",
    "A price point at or after the market's resolution time (resolved_at) is never a price; a tie on time takes "
    "the finer grain.",
    "The 10-minute figure is read only where the main window's first usable point has a grain of five minutes or "
    "finer, and counts only trades priced at that grain.",
    "The delay table's median and 90th percentile are nearest-rank.",
    "Both thresholds are compared exactly in micro-dollars: fewer than 20 shares per dollar of profit, and at least "
    "1,000 dollars within 24 hours.",
)


def store_id(store):
    """The store's id as stored (None when it has none). Opening never writes one."""
    with Store(store, own=True) as s:
        present, raw = s.meta_raw("store_id")
    if not present:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def store_sealed_marker(store):
    """The sealed marker written in the store (its parsed value, or its text when malformed), or None."""
    with Store(store, own=True) as s:
        present, raw = s.meta_raw("sealed_marker")
    if not present:
        return None
    try:
        v = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    return v if v is not None else "null"


def _provenance(store: Path) -> dict:
    with Store(store, own=True) as s:
        boards, sid = s.board_read_at(), s.checked_id()
        reading = reading_provenance(s)
    return {"prediction_commit": PREDICTION_COMMIT, "time_correction_commit": TIME_CORRECTION_COMMIT,
            "amendment_commit": AMENDMENT_COMMIT, "second_amendment_commit": SECOND_AMENDMENT_COMMIT,
            "prediction_doc": PREDICTION_DOC, "code_sha256": code_sha256(),
            "store": str(Path(store).resolve()), "store_id": sid, "boards_read_at": boards,
            "readings": list(READINGS), "resolution_reading": reading}


def _store_path(store) -> Path:
    return Path(store) if store is not None else STORE


def _out_dir(out_dir, sid: str) -> Path:
    """The given folder, or one named for the store's id: two stores never share a default folder."""
    return Path(out_dir) if out_dir is not None else REPO / OUT_DIR / sid


def _development_doc(path: Path, leave_out) -> dict:
    """The development document of this store (development months only; deterministic for one store and code).
    Refused, with nothing written, while the store's rows of the oracle's shape are not read under the fifth
    amendment or its plan is older than that reading (reading_problems)."""
    with Store(path, own=True) as s:
        problems = reading_problems(s)
    if problems:
        raise Refused("%s (nothing written)" % "; ".join(problems))
    data = load(path, "development", leave_out)
    prov = _provenance(path)
    prov.update(data.refused)
    return {"provenance": prov, "result": development_result(data)}


@contextlib.contextmanager
def _readable(path: Path):
    """develop's and sealed's first steps: the store is there, no pull holds it (the shared lock, held until they
    end), and it passes PRAGMA quick_check."""
    if not path.is_file():
        raise Refused("the store %s is missing (nothing written)" % path)
    lock = Path(str(path) + ".lock")
    with _store_lock(path, exclusive=False):
        try:
            check_integrity(path)
            yield
        except Refused as e:
            raise Refused("%s; the lock file %s is the one thing a refused run may leave beside the store"
                          % (e, lock)) from None


def run_develop(*, store=None, out_dir=None, leave_out=(), max_memory_mb: float | None = MAX_MEMORY_MB,
                say=None) -> dict:
    path = _store_path(store)
    with _readable(path), _reading("develop", say or _say_err, max_memory_mb):
        return _run_develop(path, out_dir, leave_out)


def _run_develop(path: Path, out_dir, leave_out) -> dict:
    doc = _development_doc(path, leave_out)
    out = _out_dir(out_dir, doc["provenance"]["store_id"]) / "develop.json"
    raw = _dump(doc)
    _write_bytes(out, raw)
    _write_bytes(out.with_name(out.name + ".sha256"), (hashlib.sha256(raw).hexdigest() + "\n").encode())
    return doc


def _read_development_file(dev: Path) -> tuple[bytes, str]:
    side = dev.with_name(dev.name + ".sha256")
    if not dev.is_file():
        raise Refused("the development file %s is missing: run develop first" % dev)
    if not side.is_file():
        raise Refused("the development file's hash file %s is missing" % side)
    raw = dev.read_bytes()
    got = hashlib.sha256(raw).hexdigest()
    if side.read_text().strip() != got:
        raise Refused("the development file's hash differs from the one written with it")
    return raw, got


def _why_differs(raw: bytes, recomputed: dict, leave: list) -> str:
    """Why a development file is not the result recomputed from this store (the first reason found)."""
    try:
        doc = json.loads(raw)
        prov, res = doc["provenance"], doc["result"]
    except (ValueError, KeyError, TypeError):
        return "the development file is not a development file of this program"
    if prov.get("store_id") != recomputed["provenance"]["store_id"]:
        return "the development file belongs to another store (%s, not %s)" % (
            prov.get("store_id"), recomputed["provenance"]["store_id"])
    if res.get("wallets_left_out") != leave:
        return "the wallets left out %s differ from those development left out %s" % (leave, res.get("wallets_left_out"))
    if prov.get("code_sha256") != code_sha256():
        return "the development file was made by different code"
    return "the development file differs from the development result recomputed from this store"


def sealed_bookkeeping_problems(s: Store, leave: list) -> list:
    """From bookkeeping tables only (no trade, price or result of a sealed month): phase 1 finished, a plan made with
    these wallets left out that covers the sealed months and has its 10-minute windows, and every sealed window of
    that plan pulled and finished."""
    out = phase1_problems(s, leave)
    try:
        plan_meta = s.meta("plan")
    except ValueError:
        return out + ["the phase-2 plan's record is malformed: run pull --phase 2"]
    if not isinstance(plan_meta, dict):
        return out + ["no phase-2 plan: run pull --phase 2"]
    if plan_meta.get("leave_out") != leave:
        out.append("the plan left out %s, not %s: run pull --phase 2 with the same --leave-out"
                   % (plan_meta.get("leave_out"), leave))
    if not all(month_name(m) in plan_meta.get("months", []) for m in SEALED_MONTHS):
        out.append("the plan does not cover the sealed months")
    if not plan_meta.get("ten_minute_windows_added"):
        out.append("the 10-minute windows were not yet planned: price windows not pulled; run pull --phase 2")
    months = [month_name(m) for m in SEALED_MONTHS]
    total, missing = s.db.execute(            # one counting query: no row of a sealed window is fetched
        "SELECT COUNT(*), COUNT(*) - COUNT(k.key) FROM plan_windows w JOIN plan p ON p.key = w.target "
        "LEFT JOIN walks k ON k.kind = 'prices' AND k.key = w.key AND k.status = 'finished' "
        "WHERE p.month IN (%s)" % ",".join("?" * len(months)), months).fetchone()
    if missing:
        out.append("%d of %d sealed price windows not pulled (pull them with: pull --phase 2)" % (missing, total))
    return out


def _claim(path: Path, sid: str, note: dict) -> None:
    """The claim, one atomic act that succeeds once: an immediate write lock, then a plain INSERT of the marker,
    which fails when the key exists. The run that does not get it refuses, having written nothing."""
    db = sqlite3.connect(str(path), timeout=60, isolation_level=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute("INSERT INTO meta (key, value) VALUES ('sealed_marker', ?)", (_j(note),))
        except sqlite3.IntegrityError:
            db.execute("ROLLBACK")
            raise Refused("the sealed period of store %s was already claimed by another run (nothing written)"
                          % sid) from None
        db.execute("COMMIT")
    finally:
        db.close()


def run_sealed(*, store=None, out_dir=None, flag: bool = False, leave_out=(), develop_file=None,
               max_memory_mb: float | None = MAX_MEMORY_MB, say=None) -> dict:
    """The sealed run, once per store. In order: the flag; the store's own shape and id; the store's own marker; the folder's marker; the
    development file and its hash; the bookkeeping; the development result recomputed from this store (it must pass,
    and the file must equal it byte for byte); the store's marker (committed), the folder's marker; only then the
    sealed rows."""
    if not flag:
        raise Refused("the sealed period is opened only with --i-am-opening-the-sealed-period")
    path = _store_path(store)
    with _readable(path), _reading("sealed (development recomputed)", say or _say_err, max_memory_mb):
        return _run_sealed(path, out_dir, leave_out, develop_file)


def _run_sealed(path: Path, out_dir, leave_out, develop_file) -> dict:
    leave = sorted(set(leave_out))
    with Store(path, own=True) as s:
        sid = s.checked_id()
        spent, raw = s.meta_raw("sealed_marker")
        reading = reading_problems(s)
    if spent:                                      # the key present, whatever its value, means spent
        raise Refused("the sealed period of store %s was already run (its marker in the store reads %r): it is "
                      "spent. If its result is missing it must be recomputed by hand from the store by the lead, never "
                      "run again" % (sid, (raw or "")[:80]))
    if reading:                                    # bookkeeping only, before anything else is read
        raise Refused("the sealed run is not started (nothing written): %s" % "; ".join(reading))
    od = _out_dir(out_dir, sid)
    marker = od / "sealed.used"
    if marker.exists():
        raise Refused("the sealed period was already run (%s exists)" % marker)
    default_marker = _out_dir(None, sid) / "sealed.used"
    if out_dir is not None and default_marker.exists():
        raise Refused("the default folder for this store's id holds a sealed marker (%s): the sealed period was "
                      "already run for this store (nothing written)" % default_marker)
    dev = Path(develop_file) if develop_file is not None else od / "develop.json"
    dev_raw, dev_sha = _read_development_file(dev)
    with Store(path, own=True) as s:               # bookkeeping only: no sealed row is read before the marker
        problems = sealed_bookkeeping_problems(s, leave)
    if problems:
        raise Refused("the sealed run is not started (nothing written): %s" % "; ".join(problems))
    recomputed = _development_doc(path, leave)     # development months only
    step = recomputed["result"]["step_1"]
    if step["verdict"] != "PROCEED":
        raise Refused("development, recomputed from this store, failed step 1 (%s): the sealed period is not opened "
                      "(nothing written)" % step["failed"])
    if dev_raw != _dump(recomputed):
        raise Refused("%s (nothing written)" % _why_differs(dev_raw, recomputed, leave))
    note = {"time": datetime.now(UTC).isoformat(), "development_sha256": dev_sha, "development_file": str(dev),
            "wallets_left_out": leave, "store_id": sid, "store": str(path.resolve())}
    if _BEFORE_CLAIM is not None:
        _BEFORE_CLAIM()
    if _READING["say"] is not None:                # the figure, seen before the period is spent
        _READING["say"]("sealed: the development recomputation needed at most %d MB resident (read at each wallet; "
                        "this process's peak so far %d MB); the limit is %s; claiming the sealed period now: after the "
                        "claim it never stops for memory" % (_READING.get("peak") or 0, _peak_mb(),
                                                             "%d MB" % _READING["limit"] if _READING["limit"] else
                                                             "none"))
    _claim(path, sid, note)                        # the store's own marker, committed BEFORE any sealed row is read
    marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(marker, "x") as f:               # the folder's marker: a second sign
            f.write(json.dumps(note, sort_keys=True, indent=1) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except FileExistsError:
        raise Refused("the sealed period was already run") from None
    with _reading("sealed", _READING["say"], _READING["limit"], claimed=True):
        data = load(path, "sealed", leave)
    prov = _provenance(path)
    prov.update({"development_file": str(dev), "development_sha256": dev_sha})
    prov.update(data.refused)
    doc = {"provenance": prov, "result": sealed_result(data)}
    _write_bytes(od / "sealed.json", _dump(doc))
    return doc


# ---------------------------------------------------------------- the text table
def _fmt(v, nd=2) -> str:
    return "-" if v is None else ("%.*f" % (nd, v) if isinstance(v, float) else str(v))


def format_table(doc: dict) -> str:
    r = doc["result"]
    sb = r["sells_beyond_holding"]
    share = sb["share_of_leader_sells"]
    prov = doc.get("provenance", {})
    lines = ["copying the leaders, %s period (prediction %s, amended %s and %s), store %s" % (
                 r["period"], PREDICTION_COMMIT, AMENDMENT_COMMIT, SECOND_AMENDMENT_COMMIT, prov.get("store_id")),
             "candidates %d; wallets left out: %s%s" % (
                 r["candidates"], r["wallets_left_out"] or "none",
                 " (unfinished in the pull: %s)" % r["unfinished_left_out"] if r["unfinished_left_out"] else ""),
             "months %d (%s to %s); left out: %s" % (len(r["months"]), r["months"][0] if r["months"] else "-",
                                                     r["months"][-1] if r["months"] else "-",
                                                     r["months_left_out"] or "none"),
             "rows rejected on load: %s; trade book: %s" % (r["load_rejects"] or "none", r["book_counts"] or "none"),
             "rows the store set aside, by kind and reason (repeats, conflicts, out-of-span times, rejects): %s"
             % (r.get("store_counts") or "none"),
             "markets whose id the service refused as invalid (no known resolution, as no row): %s; trade rows read "
             "that name them: %s" % tuple(_fmt(prov.get(k)) for k in REFUSED_COUNTS)]
    rr = prov.get("resolution_reading")
    if isinstance(rr, dict):
        c = rr["counts"]
        lines.append("resolution rows of the oracle's shape (%s): first %d, second %d, half %d, not resolved by "
                     "status %d, not resolved by price %d, bad time %d, mixing the two shapes %d; rows read again: %s; "
                     "plan made after the reading: %s" % (
                         rr["rule"], c["first"], c["second"], c["half"], c["not_resolved_status"],
                         c["not_resolved_price"], c["bad_time"], c["mixed_shape"],
                         "yes" if rr["rows_read_again"] else "no",
                         "-" if rr["plan_made_after_reading"] is None else
                         "yes" if rr["plan_made_after_reading"] else "no"))
    lines += [
             "%d of %d wallets sold beyond what their trades show they held; in the leaders' standing windows %d of "
             "%d sells (%s) were such sells, and their excess earned nothing in the standing" % (
                 sb["wallets_with_sells_beyond_holding"], sb["candidates"], sb["leader_window_sells_beyond_holding"],
                 sb["leader_window_sells"], "-" if share is None else "%.1f%%" % (100 * share)),
             "wallet-months not leaders: %s" % (r["wallet_skips"] or "none"),
             "leader positions not copied: %s" % (r["position_skips"] or "none")]
    s = r.get("step_1") or r["stats"]
    head = "step 1 (development): %s" % s["verdict"] if "step_1" in r else "sealed verdict: %s" % r["verdict"]["verdict"]
    failed = s.get("failed") if "step_1" in r else r["verdict"]["failed"]
    lines.append(head)
    lines.append("  trades %d from %d events; mean %s cents a contract (cost %d); p %s (%d of %d resamples not above "
                 "zero, seed %d)%s" % (s["trades"], s["events"], _fmt(s["mean_cents"], 4), s["cost_cents"],
                                       _fmt(s["p_value"], 4), s["not_above_zero"], s["resamples"], s["seed"],
                                       "; failed: %s" % failed if failed else ""))
    lines.append("months:")
    for m in r["month_table"]:
        lines.append("  %s  leaders %2d  positions %4d  copied %4d%s" % (
            m["month"], len(m["leaders"]), m["positions"], m["copied"], "  left out: " + m["left_out"] if m["left_out"] else ""))
    for k, v in r["information"].items():
        if "mean_cents" in v:
            lines.append("%s: %s: trades %s, events %s, mean %s cents" % (NOTE, k, v["trades"], v["events"],
                                                                         _fmt(v["mean_cents"], 4)))
        else:
            lines.append("%s: %s: grain used (seconds: trades) %s; delay from the moment to the point, median %s s, "
                         "90th percentile %s s; points passed over %s" % (
                             NOTE, k, v["grain_seconds"], v["delay_seconds"]["median"], v["delay_seconds"]["p90"],
                             v["points_passed_over"]))
    lines.append("readings where the document is silent (%d, also in the provenance):" % len(prov.get("readings", [])))
    lines += ["  - " + x for x in prov.get("readings", [])]
    return "\n".join(lines)


# ---------------------------------------------------------------- command line
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="copy_leaders", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pull")
    p.add_argument("--phase", type=int, choices=(1, 2), required=True)
    p.add_argument("--store", default=None)
    p.add_argument("--leave-out", nargs="*", default=[])
    p.add_argument("--max-memory-mb", type=int, default=MAX_MEMORY_MB)
    p.add_argument("--max-store-gb", type=float, default=MAX_STORE_GB,
                   help="stop when the store passes this size (default %(default)s)")
    p.add_argument("--min-free-gb", type=float, default=MIN_FREE_GB,
                   help="stop when the store's disk has less free space than this (default %(default)s)")
    sealed_help = ("the sealed run, once per store. Before its claim it stops for memory (--max-memory-mb) with the "
                   "period not spent; after the claim it never stops for memory (stopping there would spend the "
                   "period without a result): it prints an alert in capitals at the wallet where the limit was passed "
                   "and goes on to its result. Right before the claim it prints the peak memory the development "
                   "recomputation needed.")
    for name in ("develop", "sealed"):
        p = sub.add_parser(name, help=sealed_help if name == "sealed" else "the development run",
                           description=sealed_help if name == "sealed" else None)
        p.add_argument("--store", default=None)
        p.add_argument("--out-dir", default=None)
        p.add_argument("--leave-out", nargs="*", default=[])
        p.add_argument("--max-memory-mb", type=int, default=MAX_MEMORY_MB)
        if name == "sealed":
            p.add_argument("--i-am-opening-the-sealed-period", dest="flag", action="store_true")
            p.add_argument("--develop-file", default=None)
    p = sub.add_parser("reread-resolutions", help="read the store's resolution rows again as they were received, "
                       "under the fifth amendment (no request is made)")
    p.add_argument("--store", default=None)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "reread-resolutions":
            try:
                sys.stdout.reconfigure(line_buffering=True)
            except (AttributeError, ValueError):
                pass
            try:
                reread_resolutions(_store_path(a.store))
            except KeyboardInterrupt:
                print("STOPPED: reread-resolutions was stopped; every committed transaction stands; run it again to "
                      "finish (develop and sealed refuse until it has)", file=sys.stderr)
                return 4
            return 0
        if a.cmd == "pull":
            try:
                sys.stdout.reconfigure(line_buffering=True)
            except (AttributeError, ValueError):
                pass
            print(json.dumps(pull(_store_path(a.store), pd.PolymarketData(), a.phase, a.leave_out,
                                  max_memory_mb=a.max_memory_mb, max_store_gb=a.max_store_gb,
                                  min_free_gb=a.min_free_gb, home_check=True)), flush=True)
            return 0
        if a.cmd == "develop":
            doc = run_develop(store=a.store, out_dir=a.out_dir, leave_out=a.leave_out, max_memory_mb=a.max_memory_mb)
        else:
            doc = run_sealed(store=a.store, out_dir=a.out_dir, flag=a.flag, leave_out=a.leave_out,
                             develop_file=a.develop_file, max_memory_mb=a.max_memory_mb)
    except Refused as e:
        print("REFUSED: %s" % e, file=sys.stderr)
        return 2
    except PullIncomplete as e:
        print("INCOMPLETE: %s" % e, file=sys.stderr)
        return 3
    except PullStopped as e:
        print("STOPPED: %s" % e, file=sys.stderr)
        return 4
    print(format_table(doc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
