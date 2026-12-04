"""CF-G: the order step's checks at the time of sending.

  - the clock: a reading more than CLOCK_BACK_TOLERANCE_SECONDS below the run's highest stops the run (stage
    "clock") and nothing more is sent; a reading within it is used as is;
  - the quote's age once more after the ledger's write lock, just before the venue is called: stale, the order is
    not transmitted;
  - a run that is not shared spends at most the cash less the book's sale proceeds not settled today;
  - a sale's cap is read again at its last look: a sale above it then is refused;
  - in live mode a venue whose submit cannot re-check the quote after its pacer (no before_send) is not called;
  - a quote stamped more than QUOTE_MAX_AHEAD_SECONDS (5 s) after now is not believed, where it is read and where its
    freshness is judged again;
  - only the value True itself of the test-only keyword lets a live run that is not shared by;
  - CF-H: a run that is not shared buys nothing while a sale not settled today has units without a price;
  - CF-H: the halt file and, for an order that adds risk, the drawdown latch hold an order at transmission too.
Offline: stand-in venues, fake clocks and quotes, temporary folders."""
import pytest

from valedia_trader.execution_and_risk import order_step as osx
from test_order_step import World, _live_repo_restored, _t51_no_real_second_source, ny, paper  # noqa: F401  (autouse)
from test_sale_cap import SYM, bought, sell_all
from test_shared_run import no_network  # noqa: F401  (autouse: no socket)


def spy_world(tmp, age=60.0):
    w = World(tmp)
    w.paper = paper({"a": {"SPY": 10.0}})
    w.quote_age["SPY"] = age
    return w


def after_intend(w, step):
    """A ledger patch: the clock moves by `step` seconds right after the order is intended."""
    def patch(led):
        real = led.intend

        def intend(*a, **k):
            rec = real(*a, **k)
            w.clock.t += step
            return rec
        led.intend = intend
    return patch


# ---- 1. the clock never steps back more than the tolerance

def test_the_tolerance_is_one_second():
    assert osx.CLOCK_BACK_TOLERANCE_SECONDS == 1.0


def bare_run(clock):
    return osx._Run(None, None, None, None, None, None, None, clock, None, None, None, None, False)


def test_a_reading_within_the_tolerance_is_used_as_is_and_one_beyond_it_stops_every_later_reading():
    readings = iter([100.0, 99.5, 101.0, 100.1, 99.9, 500.0])
    run = bare_run(lambda: next(readings))
    assert run._now() == 100.0
    assert run._now() == 99.5                                          # 0.5 s back: used, never clamped to 100
    assert run._now() == 101.0
    assert run._now() == 100.1                                         # 0.9 s below the highest (101)
    with pytest.raises(osx._Stop) as stop:
        run._now()                                                     # 1.1 s below the highest
    assert stop.value.stage == "clock" and "went back 1.100 seconds" in stop.value.reason, stop.value.reason
    with pytest.raises(osx._Stop) as again:
        run._now()                                                     # a later reading, ahead again, stops it too
    assert again.value.stage == "clock"


def test_a_clock_reading_one_and_a_half_seconds_below_the_highest_stops_the_run_and_nothing_is_sent(tmp_path):
    w = spy_world(tmp_path / "w")
    out = w.run(patch=after_intend(w, -1.5))
    assert out["status"] == "stopped" and out["stage"] == "clock", out
    assert "went back 1.500 seconds" in out["reason"], out
    assert out["orders_sent"] == 0 and w.venue.submits() == [], out
    assert [o["state"] for o in w.orders()] == ["intended"]           # never sent
    assert w.entries("stopped")[-1]["stage"] == "clock"


def test_a_clock_reading_half_a_second_below_the_highest_is_used(tmp_path):
    w = spy_world(tmp_path / "w")
    real = w.quotes

    def quotes(symbols):                                               # a second passes after the reconcile, so the
        w.clock.t += 1.0                                               # ledger's own check (not behind its latest
        return real(symbols)                                           # reconcile) is not what is tested here
    w.quotes = quotes
    out = w.run(patch=after_intend(w, -0.5))
    assert out["status"] == "done" and out["orders_sent"] == 1 and len(w.venue.submits()) == 1, out


# ---- 2. the quote's age at transmission, after the ledger's write lock

def waits_for_the_ledger(w, seconds):
    """A ledger patch: `seconds` pass inside submit_once, as when it waits for another's write lock."""
    def patch(led):
        real = led.submit_once

        def submit_once(venue, tag, *a, **k):
            w.clock.t += seconds
            return real(venue, tag, *a, **k)
        led.submit_once = submit_once
    return patch


@pytest.mark.parametrize("wait, sent", [(239.0, True), (241.0, False)])
def test_a_quote_fresh_at_the_last_look_but_past_300_seconds_when_the_guard_runs_is_not_transmitted(tmp_path, wait,
                                                                                                     sent):
    w = spy_world(tmp_path / "w", age=60.0)                           # 60 s at the last look; 60 + wait at the guard
    out = w.run(patch=waits_for_the_ledger(w, wait))
    assert out["status"] == "done", out
    if sent:
        assert out["orders_sent"] == 1 and len(w.venue.submits()) == 1, out
        return
    assert out["orders_sent"] == 0 and w.venue.submits() == [], out   # the venue was never called
    assert [o["state"] for o in w.orders()] == ["refused"]            # the ledger: not sent (NotTransmitted)
    (left,) = [e for e in out["left_over"] if e["symbol"] == "SPY"]
    assert left["reason"] == osx.QUOTE_STALE_AT_TRANSMISSION
    assert [e["reason"] for e in w.entries("left_over")] == [left["reason"]]


# ---- 3. a run that is not shared: the book's usable cash bounds its purchases

def friday_sale_world(tmp, sale_priced=True):
    """Bought 10 SPY on Thursday 2026-10-08, sold them on Friday 2026-10-09 (the proceeds settle on Tuesday 10-13:
    Columbus Day, Monday 10-12, is an exchange session but not a settlement day). CF-H: `sale_priced` False, the
    venue reports the sale's fills with no average price, so its units have no price in the ledger."""
    w = World(tmp)
    w.venue.cash_value = 6000.0
    w.venue.fill_at_once = 1.0
    w.clock.t = ny("2026-10-08 10:00")
    w.paper = paper({"a": {"SPY": 10.0}})
    assert w.run()["orders_sent"] == 1
    w.next_day()
    if not sale_priced:
        real = w.venue.order_status

        def order_status(tag):
            st = real(tag)
            if st is not None and w.venue.book[tag]["units"] < 0:
                st = {**st, "avg_price": None}
            return st
        w.venue.order_status = order_status
    w.paper = paper({"a": {"SPY": 0.0}})
    out = w.run()
    assert [s["units"] for s in out["sent"]] == [-10.0], out
    w.next_day()
    assert w.clock.t == ny("2026-10-12 10:00")
    w.paper = paper({"a": {"QQQ": 10.0}})                             # 10 x 404 at the limit: the venue's cash fits it
    return w


def test_a_not_shared_buy_on_columbus_day_after_a_friday_sale_is_bounded_by_the_books_usable_cash(tmp_path):
    w = friday_sale_world(tmp_path / "w")
    cash = w.venue.cash_value
    assert 4040.0 < cash * (1 - osx.CASH_KEPT)                         # the venue's cash alone would let it go
    out = w.run()
    assert out["status"] == "done" and out["orders_sent"] == 0, out
    (left,) = [e for e in out["left_over"] if e["symbol"] == "QQQ"]
    assert left["reason"].startswith("the purchases would exceed the book's usable cash"), left
    usable = cash - 10.0 * 500.0 * (1 - float(osx.SELL_BELOW_REDUCING))       # less Friday's proceeds, unsettled today
    assert f"({usable * (1 - osx.CASH_KEPT):.2f})" in left["reason"], left
    w.next_day()                                                       # Tuesday: the proceeds have settled
    out = w.run()
    assert out["status"] == "done" and [s["symbol"] for s in out["sent"]] == ["QQQ"], out


# ---- 4. the sale cap again at the last look

def test_a_sale_whose_cap_drops_between_the_differences_and_the_last_look_is_refused(tmp_path):
    w = bought(tmp_path / "w")                                         # 10 SPY bought 2026-11-24, settled 11-25
    real, answers = w.venue.sellable, []

    def sellable(symbol):
        answers.append(symbol)
        return real(symbol) if len(answers) == 1 else 4.0              # the owner sold 6 by hand meanwhile
    w.venue.sellable = sellable
    w.venue.calls.clear()
    out = sell_all(w, "2026-11-25 10:00")
    assert out["status"] == "done" and out["orders_sent"] == 0 and w.venue.submits() == [], out
    assert answers == [SYM, SYM]                                       # cut at the differences, read again at the look
    (refused,) = out["refused"]
    assert refused["symbol"] == SYM and refused["units"] == -10.0 and refused["by"] == "sale cap", refused
    assert refused["reason"].startswith("at the last look the sale of 10 units is above its cap of 4 "), refused
    assert [e["by"] for e in w.entries("refused")] == ["sale cap"]
    assert [o["state"] for o in w.orders() if o["units"] < 0] == ["intended"]   # never sent


def test_a_sale_within_its_cap_at_the_last_look_is_sent(tmp_path):
    w = bought(tmp_path / "w")
    out = sell_all(w, "2026-11-25 10:00")
    assert out["status"] == "done" and [s["units"] for s in out["sent"]] == [-10.0], out


# ---- 2b. the quote's age again after Webull's pacer, just before the order request

def _webull_tests():
    """tests/venues/test_webull.py, for its fake Webull client (no network)."""
    import sys
    from pathlib import Path
    here = str(Path(__file__).resolve().parents[1] / "venues")
    if here not in sys.path:
        sys.path.insert(0, here)
    import test_webull
    return test_webull


def test_a_quote_past_300_seconds_after_webulls_pacer_wait_is_never_requested(tmp_path):
    from test_order_step import Clock
    from valedia_trader.execution_and_risk.orders import OrderLedger
    v, client = _webull_tests().venue(tmp_path)
    clock = Clock(1_000_000.0)
    run = bare_run(clock)
    run.quote_times["SPY"] = clock.t - 60.0                           # 60 s old at the ledger's guard
    run.window_end = clock.t + 3_600.0                                 # CF-I: inside the session window
    real_wait = v._pacer.wait

    def wait(kind):                                                    # the place slot's wait takes 241 s
        t = real_wait(kind)
        if kind == "place":
            clock.t += 241.0
        return t
    v._pacer.wait = wait
    led = OrderLedger(tmp_path / "orders.sqlite", not_sent=osx.NOT_SENT, clock=clock)
    try:
        assert led.reconcile(v, {})["clean"]
        led.intend("os-1-SPY", "SPY", 2.0, 100.0, limit_price=101.0, batch="os-1")
        watch = osx._SubmitWatch(v, guard=lambda: run._at_transmission("SPY"))
        rec = led.submit_once(watch, "os-1-SPY")
    finally:
        led.close()
    assert client.placed() == [], client.placed()                     # no order request was made
    assert rec["state"] == "refused" and watch.called, rec            # the ledger: not sent (NotTransmitted)
    assert watch.held == osx.QUOTE_STALE_AT_TRANSMISSION


def paced_world(tmp, wait):
    """A world whose venue's submit takes `before_send` and, as Webull's pacer may, waits `wait` seconds first."""
    from test_order_step import StandIn
    from valedia_trader.venues.webull import NotTransmitted
    w = spy_world(tmp)

    class Paced(StandIn):
        def submit(self, symbol, units, tag, price=None, limit_price=None, session="CORE", before_send=None):
            w.clock.t += wait
            why = before_send() if before_send is not None else None
            if why is not None:
                raise NotTransmitted(f"not sent: {why}")
            return super().submit(symbol, units, tag, price=price, limit_price=limit_price, session=session)
    w.venue = Paced()
    return w


@pytest.mark.parametrize("wait, sent", [(239.0, True), (241.0, False)])
def test_a_quote_past_300_seconds_after_the_venues_pacer_is_not_transmitted_and_the_reason_is_journaled(tmp_path, wait,
                                                                                                        sent):
    w = paced_world(tmp_path / "w", wait)
    out = w.run()
    assert out["status"] == "done", out
    if sent:
        assert out["orders_sent"] == 1 and [o["state"] for o in w.orders()] == ["accepted"], out
        return
    assert out["orders_sent"] == 0 and w.venue.book == {}, out         # the venue took nothing
    assert [o["state"] for o in w.orders()] == ["refused"]
    assert [e["reason"] for e in w.entries("left_over")] == [osx.QUOTE_STALE_AT_TRANSMISSION]


# ---- 2c. live mode fails closed on a venue that cannot re-check the quote after its pacer

@pytest.mark.parametrize("hook", [False, True])
def test_a_live_venue_whose_submit_takes_no_before_send_is_never_called(tmp_path, hook):
    from test_order_step import LiveVenue, lapprove, live_world, _live_proposed

    class NoHook(LiveVenue):                                           # no before_send in its submit's signature
        def submit(self, symbol, units, tag, price=None, limit_price=None, session="CORE"):
            return super().submit(symbol, units, tag, price=price, limit_price=limit_price, session=session)
    w = live_world(tmp_path / "w", venue=LiveVenue() if hook else NoHook())
    _, number = _live_proposed(w, {"a": {"IWM": 3.0, "TLT": 4.0}})
    w.later(1)
    out = lapprove(w, number)
    assert out["status"] == "done", out
    if hook:                                                           # the control: the same run with the hook sends
        assert out["orders_sent"] == 2 and len(w.venue.submits()) == 2, out
        return
    assert out["orders_sent"] == 0 and w.venue.submits() == [] and w.venue.book == {}, out
    assert [o["state"] for o in w.orders()] == ["refused", "refused"]
    assert [e["reason"] for e in w.entries("left_over")] == [osx.VENUE_CANNOT_RECHECK] * 2


def _no_hook_live_venue():
    from test_order_step import LiveVenue

    class NoHook(LiveVenue):
        def submit(self, symbol, units, tag, price=None, limit_price=None, session="CORE"):
            return super().submit(symbol, units, tag, price=price, limit_price=limit_price, session=session)
    return NoHook()


@pytest.mark.parametrize("wrapper, inner, sent", [("declared", "hook", True), ("bare", "hook", False),
                                                  ("declared", "no hook", False), ("bare", "no hook", False)])
def test_a_wrapper_over_the_venue_sends_only_when_it_declares_a_venue_that_takes_before_send(tmp_path, wrapper, inner,
                                                                                            sent):
    """A submit of only *a/**kw says nothing of where the keyword goes, so in live mode it is held; one that declares
    what it wraps (functools.wraps) is judged by the wrapped venue's own signature, and passes before_send on."""
    import functools
    from test_order_step import LiveVenue, lapprove, live_world, _live_proposed
    w = live_world(tmp_path / "w", venue=LiveVenue() if inner == "hook" else _no_hook_live_venue())
    _, number = _live_proposed(w, {"a": {"IWM": 3.0, "TLT": 4.0}})
    real, asked = w.venue.submit, []

    def submit(*a, **k):
        asked.append("before_send" in k)
        return real(*a, **k)
    w.venue.submit = functools.wraps(real)(submit) if wrapper == "declared" else submit
    w.later(1)
    out = lapprove(w, number)
    assert out["status"] == "done", out
    if sent:
        assert out["orders_sent"] == 2 and len(w.venue.submits()) == 2 and asked == [True, True], out
        return
    assert out["orders_sent"] == 0 and w.venue.submits() == [] and asked == [], out
    assert [e["reason"] for e in w.entries("left_over")] == [osx.VENUE_CANNOT_RECHECK] * 2


def test_the_before_send_hook_s_words_keep_a_live_order_from_the_venue(tmp_path):
    from test_order_step import LiveVenue, lapprove, live_world, _live_proposed
    w = live_world(tmp_path / "w", venue=LiveVenue())
    _, number = _live_proposed(w, {"a": {"IWM": 3.0}})
    real = w.venue.submit

    def submit(*a, before_send=None, **k):                             # the pacer's wait: the quote goes stale in it
        w.clock.t += osx.PRIMARY_QUOTE_MAX_AGE_SECONDS
        return real(*a, before_send=before_send, **k)
    w.venue.submit = submit
    w.later(1)
    out = lapprove(w, number)
    assert out["status"] == "done" and out["orders_sent"] == 0 and w.venue.submits() == [], out
    assert [e["reason"] for e in w.entries("left_over")] == [osx.QUOTE_STALE_AT_TRANSMISSION]


def test_paper_mode_still_calls_a_venue_whose_submit_takes_no_before_send(tmp_path):
    from test_order_step import StandIn

    class NoHook(StandIn):
        def submit(self, symbol, units, tag, price=None, limit_price=None, session="CORE"):
            return super().submit(symbol, units, tag, price, limit_price, session)
    w = spy_world(tmp_path / "w")
    w.venue = NoHook()
    out = w.run()
    assert out["status"] == "done" and out["orders_sent"] == 1 and len(w.venue.submits()) == 1, out


# ---- 2d. a quote stamped ahead of now: at most QUOTE_MAX_AHEAD_SECONDS (5 s), at both places it is judged

def test_the_allowance_for_a_quote_stamped_ahead_is_five_seconds():
    assert osx.QUOTE_MAX_AHEAD_SECONDS == 5.0


@pytest.mark.parametrize("ahead, priced", [(4.9, True), (5.1, False)])
def test_a_quote_read_is_priced_up_to_five_seconds_ahead_of_now(ahead, priced):
    price, t, why = osx._read_quote({"price": 10.0, "time": 1_000.0 + ahead}, 1_000.0)
    if priced:
        assert (price, t, why) == (10.0, 1_000.0 + ahead, None)
    else:
        assert price is None and t is None and "after now" in why, why


@pytest.mark.parametrize("ahead, fresh", [(4.9, True), (5.1, False)])
def test_a_quote_in_hand_is_fresh_up_to_five_seconds_ahead_of_now(ahead, fresh):
    run = bare_run(lambda: 1_000.0)
    run.quote_times["SPY"] = 1_000.0 + ahead
    assert run._quote_fresh("SPY", now=1_000.0) is fresh
    assert run._quote_fresh("SPY") is fresh                            # on the run's own clock as well


@pytest.mark.parametrize("ahead, sent", [(4.9, True), (5.1, False)])
def test_a_run_prices_an_order_on_a_quote_up_to_five_seconds_ahead_and_not_beyond(tmp_path, ahead, sent):
    w = spy_world(tmp_path / "w", age=-ahead)                         # stamped `ahead` seconds after the clock
    out = w.run()
    assert out["status"] == "done", out
    if sent:
        assert out["orders_sent"] == 1 and len(w.venue.submits()) == 1, out
        return
    assert out["orders_sent"] == 0 and w.venue.submits() == [], out


@pytest.mark.parametrize("ahead, sent", [(4.4, True), (4.7, False)])
def test_a_quote_ahead_by_more_than_five_seconds_at_transmission_is_not_transmitted(tmp_path, ahead, sent):
    """Read `ahead` s after the clock (usable, and at the last look), then the clock reads 0.5 s lower (within its
    tolerance) inside the ledger's submit_once: at the guard the quote is `ahead` + 0.5 s ahead (_quote_fresh)."""
    w = spy_world(tmp_path / "w", age=-ahead)
    real = w.quotes

    def quotes(symbols):                                               # as in the clock test above: a second passes
        w.clock.t += 1.0                                               # after the reconcile
        return real(symbols)
    w.quotes = quotes
    out = w.run(patch=waits_for_the_ledger(w, -0.5))
    assert out["status"] == "done", out
    if sent:
        assert out["orders_sent"] == 1 and len(w.venue.submits()) == 1, out
        return
    assert out["orders_sent"] == 0 and w.venue.submits() == [], out
    assert [o["state"] for o in w.orders()] == ["refused"]
    assert [e["reason"] for e in w.entries("left_over")] == [osx.QUOTE_STALE_AT_TRANSMISSION]


# ---- 2e. a MARKET leg at transmission: its own age bound and window, as at the last look

def _market_world(tmp, age):
    from test_fractional_collar import collar_world                   # LIMIT 2 SPY and a MARKET remainder of 0.5
    w = collar_world(tmp)
    w.quote_age["SPY"] = age
    return w


def _remainder_waits_for_the_ledger(w, seconds):
    """A ledger patch: `seconds` pass inside submit_once for the MARKET remainder only (its write lock waited for)."""
    def patch(led):
        real = led.submit_once

        def submit_once(venue, tag, *a, **k):
            if tag.endswith(".r"):
                w.clock.t += seconds
            return real(venue, tag, *a, **k)
        led.submit_once = submit_once
    return patch


def _remainder_waits_for_the_pacer(w, seconds):
    """The venue's submit: `seconds` pass in its pacer for the MARKET remainder, before it asks before_send."""
    real = w.venue.submit

    def submit(symbol, units, tag, *a, before_send=None, **k):
        if tag.endswith(".r"):
            w.clock.t += seconds
        return real(symbol, units, tag, *a, before_send=before_send, **k)
    w.venue.submit = submit


@pytest.mark.parametrize("where", ["ledger lock", "pacer"])
@pytest.mark.parametrize("wait, sent", [(0.0, True), (2.0, False)])
def test_a_market_leg_119_seconds_old_at_the_last_look_and_121_at_transmission_is_held_its_limit_leg_goes(
        tmp_path, where, wait, sent):
    w = _market_world(tmp_path / "w", 119.0)
    patch = None
    if where == "ledger lock":
        patch = _remainder_waits_for_the_ledger(w, wait)
    else:
        _remainder_waits_for_the_pacer(w, wait)
    out = w.run(patch=patch, fractional=True)
    b = out["batch"]
    assert out["status"] == "done" and "faults" not in out, out
    states = {o["tag"]: o["state"] for o in w.orders()}
    assert states[f"{b}-SPY"] == "accepted"                           # the LIMIT leg goes (300 s bound)
    if sent:
        assert states[f"{b}-SPY.r"] == "accepted" and [a["tag"] for a in w.venue.args] == [f"{b}-SPY", f"{b}-SPY.r"]
        return
    assert states[f"{b}-SPY.r"] == "refused" and f"{b}-SPY.r" not in w.venue.book, (states, w.venue.book)
    (left,) = [e for e in out["left_over"] if e.get("leg") == "remainder"]
    assert left["collar"] == "quote_age" and f"{osx.MARKET_QUOTE_MAX_AGE_SECONDS} seconds" in left["reason"], left


@pytest.mark.parametrize("where", ["ledger lock", "pacer"])
def test_a_limit_leg_121_seconds_old_at_transmission_still_goes(tmp_path, where):
    w = spy_world(tmp_path / "w", age=119.0)
    if where == "ledger lock":
        out = w.run(patch=waits_for_the_ledger(w, 2.0))
    else:
        real = w.venue.submit

        def submit(*a, before_send=None, **k):
            w.clock.t += 2.0
            return real(*a, before_send=before_send, **k)
        w.venue.submit = submit
        out = w.run()
    assert out["status"] == "done" and out["orders_sent"] == 1 and len(w.venue.submits()) == 1, out


@pytest.mark.parametrize("where", ["ledger lock", "pacer"])
def test_a_market_leg_whose_window_closes_between_the_last_look_and_transmission_is_held(tmp_path, where):
    import pandas as pd
    w = _market_world(tmp_path / "w", 60.0)
    w.clock.t = pd.Timestamp("2026-11-13 15:29:59", tz="America/New_York").timestamp()
    patch = None
    if where == "ledger lock":
        patch = _remainder_waits_for_the_ledger(w, 2.0)
    else:
        _remainder_waits_for_the_pacer(w, 2.0)
    out = w.run(patch=patch, fractional=True)
    b = out["batch"]
    assert out["status"] == "done" and "faults" not in out, out
    assert {o["tag"]: o["state"] for o in w.orders()} == {f"{b}-SPY": "accepted", f"{b}-SPY.r": "refused"}
    (left,) = [e for e in out["left_over"] if e.get("leg") == "remainder"]
    assert left["collar"] == "clock" and "30 minutes" in left["reason"], left


def test_the_last_look_and_the_transmission_check_ask_the_same_market_function(monkeypatch):
    run = bare_run(lambda: 1_000.0)
    run.quote_times["SPY"] = 1_000.0
    run.window_end = 2_000.0                                           # CF-I: inside the session window
    asked = []
    monkeypatch.setattr(osx._Run, "_market_send_check", lambda self, sym, now: asked.append((sym, now)) or ("x", "w"))
    c = {}
    assert run._at_transmission("SPY", True, c) == "w" and c == {"held_collar": "x"} and asked == [("SPY", 1_000.0)]
    assert run._at_transmission("SPY", False, {}) is None and len(asked) == 1     # a LIMIT leg: not asked


# ---- 2f. CF-I: the session window and the ticket's life at transmission, as at the last look

def _waits(w, where, seconds):
    """`seconds` pass while the order waits for the ledger's write lock (a ledger patch, returned) or in the venue's
    pacer, before it asks before_send (the venue's submit wrapped; None returned)."""
    if where == "ledger lock":
        return waits_for_the_ledger(w, seconds)
    real = w.venue.submit

    def submit(*a, before_send=None, **k):
        w.clock.t += seconds
        return real(*a, before_send=before_send, **k)
    w.venue.submit = submit
    return None


def _held_at_transmission(w, out, reason):
    assert out["status"] == "done" and out["orders_sent"] == 0, out
    assert w.venue.submits() == [] and w.venue.book == {}, out         # the venue was never called
    assert [o["state"] for o in w.orders()] == ["refused"]            # the ledger: not sent (NotTransmitted)
    (left,) = [e for e in out["left_over"] if e["symbol"] == "SPY"]
    assert left["reason"] == reason, left
    assert [e["reason"] for e in w.entries("left_over")] == [reason]


@pytest.mark.parametrize("where", ["ledger lock", "pacer"])
@pytest.mark.parametrize("wait, sent", [(2.0, True), (10.0, False)])
def test_a_limit_leg_whose_session_window_closes_while_it_waits_is_not_transmitted(tmp_path, where, wait, sent):
    w = spy_world(tmp_path / "w")
    w.clock.t = ny("2026-11-13 15:44:55")                             # the window ends at 15:45:00
    out = w.run(patch=_waits(w, where, wait))
    if sent:                                                           # 15:44:57: still inside it, it goes
        assert out["status"] == "done" and out["orders_sent"] == 1 and len(w.venue.submits()) == 1, out
        assert [o["state"] for o in w.orders()] == ["accepted"]
        return
    _held_at_transmission(w, out, osx.WINDOW_CLOSED_AT_TRANSMISSION)  # 15:45:05: held, the run goes on


@pytest.mark.parametrize("where", ["ledger lock", "pacer"])
@pytest.mark.parametrize("wait, sent", [(5.0, True), (20.0, False)])
def test_an_approved_ticket_that_expires_while_its_order_waits_is_not_transmitted(tmp_path, where, wait, sent):
    from test_order_step import _proposed, approve, ticket_world
    w = ticket_world(tmp_path / "w")
    _, number = _proposed(w, {"a": {"SPY": 10.0}})
    w.clock.t += osx.TICKET_LIFE_SECONDS - 10.0                        # approved 10 s before the ticket expires
    out = approve(w, number, patch=_waits(w, where, wait))
    if sent:                                                           # 5 s later: still live, it goes
        assert out["status"] == "done" and out["orders_sent"] == 1 and len(w.venue.submits()) == 1, out
        assert [o["state"] for o in w.orders()] == ["accepted"]
        return
    _held_at_transmission(w, out, osx.TICKET_EXPIRED_AT_TRANSMISSION)  # 20 s later: expired, held


def test_the_words_at_transmission_say_where_the_order_waited():
    for words in (osx.WINDOW_CLOSED_AT_TRANSMISSION, osx.TICKET_EXPIRED_AT_TRANSMISSION):
        assert "ledger's write lock" in words and "venue's pacer" in words, words
    assert osx.WINDOW_CLOSED_AT_TRANSMISSION.startswith("the session window closed")
    assert osx.TICKET_EXPIRED_AT_TRANSMISSION.startswith("the ticket expired")


@pytest.mark.parametrize("end", [None, float("nan"), float("inf"), "2000", True])
def test_a_window_end_that_is_not_a_finite_number_at_transmission_holds_the_order(end):
    run = bare_run(lambda: 1_000.0)
    run.quote_times["SPY"] = 1_000.0
    run.window_end = end
    assert run._at_transmission("SPY", False, {}) == osx.WINDOW_UNKNOWN_AT_TRANSMISSION


def test_the_window_and_the_ticket_are_judged_on_the_one_reading_after_the_halt_and_before_the_quote(monkeypatch):
    readings = []

    def clock():
        readings.append(1_000.0)
        return 1_000.0
    run = bare_run(clock)
    run.quote_times["SPY"] = 1_000.0 - osx.PRIMARY_QUOTE_MAX_AGE_SECONDS - 1    # stale too: the window is named first
    run.window_end = 999.0
    assert run._at_transmission("SPY", False, {}) == osx.WINDOW_CLOSED_AT_TRANSMISSION and len(readings) == 1
    run.window_end, run.mode = 2_000.0, "approve"
    run.ticket = {"created": 0.0, "expires": 999.0}
    readings.clear()
    assert run._at_transmission("SPY", False, {}) == osx.TICKET_EXPIRED_AT_TRANSMISSION and len(readings) == 1
    run.ticket = {"created": 900.0, "expires": 1_500.0}
    run._ticket_expired_seen = False
    readings.clear()
    assert run._at_transmission("SPY", False, {}) == osx.QUOTE_STALE_AT_TRANSMISSION and len(readings) == 1
    run.mode = None
    run.ticket = {"created": 0.0, "expires": 999.0}                    # not an approve run: its ticket is not asked
    run.quote_times["SPY"] = 1_000.0
    assert run._at_transmission("SPY", False, {}) is None
    run.halt_file = __file__                                           # the halt file first, before the window
    run.window_end = None
    assert "operator halt file" in run._at_transmission("SPY", False, {})


# ---- 5. the library refuses a live run that is not shared

_KEYWORD = "_unshared_live_test_only"
_SETTINGS_SUFFIXES = (".sh", ".zsh", ".toml", ".yaml", ".yml", ".json", ".plist", ".cfg", ".ini")
_NOT_SCANNED = {"tests", "node_modules"}


def _tracked_files(repo):
    """The repository's git-tracked files (`git ls-files -z`, fixed argv, a timeout), as paths relative to `repo`;
    the test fails in words when git cannot list them (it never passes on an empty list it could not read)."""
    import shutil
    import subprocess
    git = shutil.which("git")
    if git is None:
        pytest.fail("the keyword scan needs git to list the tracked files, and git is not on PATH")
    try:
        done = subprocess.run([git, "-C", str(repo), "ls-files", "-z"], capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.fail(f"the keyword scan could not run git ls-files in {repo}: {exc!r}")
    if done.returncode != 0:
        pytest.fail(f"git ls-files failed in {repo} ({done.returncode}): {done.stderr.decode(errors='replace')}")
    return [x for x in done.stdout.decode("utf-8", errors="surrogateescape").split("\0") if x]


def _keyword_in_settings_and_scripts(repo):
    """{path: count} of every git-tracked file of `repo`, outside tests/, ending in one of _SETTINGS_SUFFIXES, that
    names the test-only keyword: a committed script, launchd job or config could pass it on. An untracked file (a
    scratch file) is never read."""
    from pathlib import Path
    found = {}
    for rel in sorted(_tracked_files(repo)):
        f = Path(repo) / rel
        if _NOT_SCANNED & set(Path(rel).parts) or not rel.endswith(_SETTINGS_SUFFIXES) or not f.is_file():
            continue
        n = f.read_text(encoding="utf-8", errors="replace").count(_KEYWORD)
        if n:
            found[Path(rel).as_posix()] = n
    return found


def test_the_test_only_keyword_is_named_nowhere_in_the_program_but_its_definition_and_its_check():
    from pathlib import Path
    root = Path(osx.__file__).resolve().parents[1]                     # valedia_trader/
    found = {}
    for f in sorted(root.rglob("*.py")):
        n = f.read_text(encoding="utf-8", errors="replace").count(_KEYWORD)
        if n:
            found[f.relative_to(root).as_posix()] = n
    assert found == {"execution_and_risk/order_step.py": 2}, found
    lines = [x.strip() for x in Path(osx.__file__).read_text().splitlines() if _KEYWORD in x]
    assert lines == ["practice_ledger=None, _unshared_live_test_only: bool = False) -> dict:",
                     "if live is not None and not shared and _unshared_live_test_only is not True:"], lines
    assert _keyword_in_settings_and_scripts(root.parent) == {}         # nor any script or settings file outside tests/


def test_the_settings_scan_finds_the_keyword_in_each_kind_of_tracked_file_outside_tests_and_no_untracked_one(tmp_path):
    import shutil
    import subprocess
    git = shutil.which("git")
    assert git is not None, "the keyword scan needs git"
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "tests").mkdir()
    subprocess.run([git, "init", "-q", str(repo)], check=True, timeout=60, capture_output=True)
    for i, suffix in enumerate(_SETTINGS_SUFFIXES):
        (repo / "scripts" / f"f{i}{suffix}").write_text(f"x {_KEYWORD} y")
    (repo / "tests" / "conf.toml").write_text(_KEYWORD)                # tests/ may name it
    (repo / "scripts" / "note.txt").write_text(_KEYWORD)               # not a settings or script file
    subprocess.run([git, "-C", str(repo), "add", "-A"], check=True, timeout=60, capture_output=True)
    (repo / "scripts" / "scratch.sh").write_text(_KEYWORD)             # untracked: never read
    (repo / "notes.json").write_text(_KEYWORD)
    found = _keyword_in_settings_and_scripts(repo)
    assert found == {f"scripts/f{i}{suffix}": 1 for i, suffix in enumerate(_SETTINGS_SUFFIXES)}, found


def test_the_settings_scan_fails_in_words_where_git_cannot_list_the_files(tmp_path):
    with pytest.raises(pytest.fail.Exception) as failed:
        _keyword_in_settings_and_scripts(tmp_path / "not-a-repo")
    assert "git ls-files failed" in str(failed.value), failed.value


@pytest.mark.parametrize("value", [1, "x", {"a": 1}, [True], 1.0])
def test_a_truthy_value_other_than_true_never_lets_a_live_run_that_is_not_shared_by(tmp_path, value):
    from test_order_step import live_world
    w = live_world(tmp_path / "w")
    w.paper = paper({"a": {"SPY": 10.0}})
    w.venue.calls.clear()
    with pytest.raises(ValueError) as refused:
        w.run(live=w.live, shared=False, propose=True, capital=5000.0, second_opinion=w.second,
              _unshared_live_test_only=value)
    assert str(refused.value) == osx.LIVE_NEEDS_SHARED
    assert w.venue.calls == [] and w.venue.sellable_calls == []


def test_the_value_true_itself_lets_the_tests_own_unshared_live_world_by(tmp_path):
    from test_order_step import live_world, lpropose
    w = live_world(tmp_path / "w")
    w.paper = paper({"a": {"SPY": 10.0}})
    out = lpropose(w, shared=False, _unshared_live_test_only=True)
    assert out["status"] == "done", out


def test_a_live_run_that_is_not_shared_raises_before_any_venue_call(tmp_path):
    from test_order_step import live_world
    w = live_world(tmp_path / "w")
    w.paper = paper({"a": {"SPY": 10.0}})
    w.venue.calls.clear()
    with pytest.raises(ValueError) as refused:
        w.run(live=w.live, shared=False, propose=True, capital=5000.0, second_opinion=w.second)
    assert str(refused.value) == osx.LIVE_NEEDS_SHARED
    assert w.venue.calls == [] and w.venue.sellable_calls == []


def test_the_command_line_and_the_library_refuse_in_the_same_words():
    import argparse
    from valedia_trader.execution_and_risk import order_step_cli as cli
    asked = argparse.Namespace(live=True, check=False, shared=False, fractional=False, capital=None, propose=True,
                               approve=None)
    assert cli._live_args_refusal(asked) == osx.LIVE_NEEDS_SHARED


# ---- CF-H 1. a run that is not shared: a sale not settled today with units without a price buys nothing

def test_a_not_shared_run_buys_up_to_its_cash_less_a_fully_priced_unsettled_sales_proceeds(tmp_path):
    w = friday_sale_world(tmp_path / "w")
    w.venue.cash_value += 5000.0                                       # cash less Friday's 4900: room for 10 QQQ
    out = w.run()
    assert out["status"] == "done" and [s["symbol"] for s in out["sent"]] == ["QQQ"], out


def test_a_not_shared_run_buys_nothing_while_an_unsettled_sale_has_units_without_a_price(tmp_path):
    w = friday_sale_world(tmp_path / "w", sale_priced=False)
    assert any(f["units"] < 0 and f["price"] is None for f in w.fills())          # the sale's units: no price
    w.venue.cash_value += 5000.0                                       # the same cash as the priced case above
    out = w.run()
    assert out["status"] == "done" and out["orders_sent"] == 0, out
    assert not [t for t in w.venue.submits() if t.endswith("-QQQ")], w.venue.submits()
    (left,) = [e for e in out["left_over"] if e["symbol"] == "QQQ"]
    assert left["reason"].startswith("the purchases would exceed the book's usable cash") and "(0.00)" in left["reason"]


class _Rows:
    def __init__(self, fills, orders):
        self._fills, self._orders = fills, orders

    def fills(self):
        return [dict(f) for f in self._fills]

    def orders(self):
        return [dict(o) for o in self._orders]


def _usable(day, limit, priced, cash=6000.0, calendar="cal"):
    """_unshared_usable on one sale of 10 SPY sent Friday 2026-10-09 (proceeds settle Tuesday 10-13), its fill row
    priced at 495 or not, its limit `limit` (None: no limit), asked on `day` at 10:00."""
    from test_order_step import CAL, Clock
    sent = ny("2026-10-09 10:00")
    orders = [{"tag": "b1-SPY", "symbol": "SPY", "units": -10.0, "order_type": "LIMIT", "limit_price": limit,
               "collar_price": None, "fee": 0.0, "sent_at": sent, "state": "filled", "batch": "b1"}]
    fills = [{"id": 1, "tag": "b1-SPY", "symbol": "SPY", "units": -10.0, "price": 495.0 if priced else None,
              "price_covers_units": 10.0 if priced else None, "fee": 0.0, "time": sent + 60.0}]
    clock = Clock(ny(f"{day} 10:00"))
    run = osx._Run(_Rows(fills, orders), None, None, None, None, None, None, clock, CAL if calendar else None, None,
                   None, None, False)
    run.day, run.entries = day, []
    return run._unshared_usable(cash)


@pytest.mark.parametrize("limit", [None, 490.0])
def test_an_unsettled_sale_with_units_without_a_price_leaves_no_usable_cash_with_or_without_a_limit(limit):
    assert _usable("2026-10-12", limit, priced=False) is None


@pytest.mark.parametrize("limit", [None, 490.0])
def test_a_fully_priced_unsettled_sale_leaves_the_cash_less_its_proceeds(limit):
    assert _usable("2026-10-12", limit, priced=True) == pytest.approx(6000.0 - 4950.0)


@pytest.mark.parametrize("limit", [None, 490.0])
def test_a_settled_sale_with_units_without_a_price_leaves_the_cash_whole(limit):
    assert _usable("2026-10-13", limit, priced=False) == pytest.approx(6000.0)    # its proceeds are in the cash


def test_with_no_calendar_a_sale_with_units_without_a_price_leaves_no_usable_cash():
    assert _usable("2026-10-13", 490.0, priced=False, calendar=None) is None


# ---- CF-H 2. the halt file and the drawdown latch at transmission

def _writes_in(w, where, path, only=None):
    """Writes `path` inside the ledger's write-lock wait (submit_once) or the venue's pacer (before before_send),
    for the orders `only` picks (by units; all when None); returns the ledger patch (or None)."""
    def due(units):
        return only is None or only(units)
    if where == "ledger lock":
        def patch(led):
            real = led.submit_once

            def submit_once(venue, tag, *a, **k):
                if due(led.order(tag)["units"]):
                    path.write_text("{}")
                return real(venue, tag, *a, **k)
            led.submit_once = submit_once
        return patch
    real = w.venue.submit

    def submit(symbol, units, tag, *a, before_send=None, **k):
        if due(units):
            path.write_text("{}")
        return real(symbol, units, tag, *a, before_send=before_send, **k)
    w.venue.submit = submit
    return None


@pytest.mark.parametrize("where", ["ledger lock", "pacer"])
def test_a_halt_file_that_appears_after_the_last_look_holds_the_order_at_transmission(tmp_path, where):
    w = spy_world(tmp_path / "w")
    w.halt = w.tmp / "HALT"
    out = w.run(patch=_writes_in(w, where, w.halt))
    assert out["status"] == "done" and out["orders_sent"] == 0, out
    assert w.venue.submits() == [] and w.venue.book == {}, out          # the venue was never called
    assert [o["state"] for o in w.orders()] == ["refused"]            # the ledger: not sent (NotTransmitted)
    (left,) = [e for e in out["left_over"] if e["symbol"] == "SPY"]
    assert left["reason"].startswith("the operator halt file is there at transmission"), left
    assert [e["reason"] for e in w.entries("left_over")] == [left["reason"]]


@pytest.mark.parametrize("where", ["ledger lock", "pacer"])
def test_a_latch_that_appears_after_the_last_look_holds_a_purchase_at_transmission(tmp_path, where):
    w = spy_world(tmp_path / "w")
    out = w.run(patch=_writes_in(w, where, w.latch))
    assert out["status"] == "done" and out["orders_sent"] == 0 and w.venue.submits() == [], out
    assert [o["state"] for o in w.orders()] == ["refused"]
    (left,) = out["left_over"]
    assert left["reason"].startswith("the drawdown latch is there at transmission"), left


@pytest.mark.parametrize("where", ["ledger lock", "pacer"])
def test_a_latch_that_appears_after_the_last_look_does_not_hold_a_reducing_sale(tmp_path, where):
    w = spy_world(tmp_path / "w")
    w.venue.fill_at_once = 1.0
    assert w.run()["orders_sent"] == 1
    w.next_day()
    w.paper = paper({"a": {"SPY": 0.0}})
    out = w.run(patch=_writes_in(w, where, w.latch))
    assert w.latch.exists()
    assert out["status"] == "done" and [s["units"] for s in out["sent"]] == [-10.0], out


def test_the_last_look_and_the_transmission_check_ask_the_same_halt_and_latch_function(monkeypatch):
    run = bare_run(lambda: 1_000.0)
    run.quote_times["SPY"] = 1_000.0
    run.window_end = 2_000.0                                           # CF-I: inside the session window
    asked = []
    monkeypatch.setattr(osx._Run, "_halt_or_latch", lambda self, reduces, at: asked.append(reduces) or "held")
    assert run._at_transmission("SPY", False, {}, True) == "held"
    assert run._last_look("SPY", True) == (None, "held")
    assert run._at_transmission("SPY", False, {}, False) == "held"
    assert asked == [True, True, False]
    monkeypatch.undo()
    assert run._at_transmission("SPY", False, {}) is None             # no halt file watched, no latch: passes
