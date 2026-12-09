import inspect
import json
import urllib.parse

import pytest

from valedia_trader.venues import kalshi_data as kd


class FakeClock:
    """A clock that only moves when the code under test sleeps."""
    def __init__(self):
        self.t = 1000.0
        self.sleeps: list[float] = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


class FakeTransport:
    """Answers by path and query; records every URL asked. A value can be an exception to raise."""
    def __init__(self, routes):
        self.routes = routes
        self.urls: list[str] = []

    def __call__(self, url):
        self.urls.append(url)
        parts = urllib.parse.urlsplit(url)
        path = parts.path.split("/trade-api/v2", 1)[1]
        query = dict(urllib.parse.parse_qsl(parts.query))
        for (p, match), answer in self.routes.items():
            if p == path and all(query.get(k) == v for k, v in match):
                if callable(answer):
                    answer = answer()
                if isinstance(answer, Exception):
                    raise answer
                return json.dumps(answer).encode()
        raise kd.HttpError(404, url)


def client(routes, clock=None):
    clock = clock or FakeClock()
    return kd.KalshiData(fetch=FakeTransport(routes), sleep=clock.sleep, clock=clock), clock


def market(ticker, close, **extra):
    row = {"ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0], "title": "t", "yes_sub_title": "s",
           "strike_type": "greater", "floor_strike": 66, "cap_strike": None, "open_time": "2025-11-04T15:00:00Z",
           "close_time": close, "settlement_ts": "2025-11-06T15:00:00Z", "result": "yes", "expiration_value": "68",
           "volume_fp": "12.00", "status": "finalized"}
    row.update(extra)
    return row


def test_settled_markets_merges_both_tiers_pages_by_cursor_and_drops_duplicates():
    hist1 = {"markets": [market("KXHIGHNY-26SEP11-T86", "2026-09-12T05:00:00Z"),
                         market("KXHIGHNY-26SEP10-T80", "2026-09-11T05:00:00Z")], "cursor": "c1"}
    hist2 = {"markets": [market("KXHIGHNY-26SEP12-T70", "2026-09-13T05:00:00Z")], "cursor": ""}
    live = {"markets": [market("KXHIGHNY-26SEP12-T70", "2026-09-13T05:00:00Z", volume_fp="99.00"),
                        market("KXHIGHNY-26NOV11-T66", "2026-11-12T06:00:00Z", custom_strike={"City": "NYC"})],
            "cursor": None}
    c, _ = client({("/historical/markets", (("series_ticker", "KXHIGHNY"), ("cursor", "c1"))): hist2,
                   ("/historical/markets", (("series_ticker", "KXHIGHNY"),)): hist1,
                   ("/markets", (("series_ticker", "KXHIGHNY"), ("status", "settled"))): live})
    got = c.settled_markets("KXHIGHNY")
    tickers = [m["ticker"] for m in got]
    assert tickers == ["KXHIGHNY-26SEP10-T80", "KXHIGHNY-26SEP11-T86", "KXHIGHNY-26SEP12-T70", "KXHIGHNY-26NOV11-T66"]
    assert len(set(tickers)) == 4                                      # the 7-12 Sep overlap appears once
    by = {m["ticker"]: m for m in got}
    assert by["KXHIGHNY-26SEP12-T70"]["tier"] == "historical" and by["KXHIGHNY-26SEP12-T70"]["volume"] == 12.0
    assert by["KXHIGHNY-26NOV11-T66"]["tier"] == "live"
    assert by["KXHIGHNY-26NOV11-T66"]["custom_strike"] == {"City": "NYC"}
    assert by["KXHIGHNY-26SEP12-T70"]["custom_strike"] is None
    assert {frozenset(m) for m in got} == {frozenset(got[0])}          # one key shape whatever the tier
    assert all(isinstance(m["volume"], float) for m in got)
    urls = c.fetch.urls
    assert sum("/historical/markets" in u for u in urls) == 2 and all("limit=1000" in u for u in urls)


HIST_CANDLE = {"end_period_ts": 1762318800, "open_interest": "2239.00", "volume": "101.00",
               "price": {"close": "0.5000", "high": "0.5300", "low": "0.5000", "mean": "0.5144", "open": "0.5200",
                         "previous": "0.5100"},
               "yes_ask": {"close": "0.5300", "high": "0.5500", "low": "0.5100", "open": "0.5200"},
               "yes_bid": {"close": "0.5100", "high": "0.5200", "low": "0.5000", "open": "0.5100"}}
LIVE_CANDLE = {"end_period_ts": 1794376800, "open_interest_fp": "5467.84", "volume_fp": "539.59",
               "price": {"close_dollars": None, "high_dollars": None, "low_dollars": None, "mean_dollars": None,
                         "open_dollars": None, "previous_dollars": "0.1800"},
               "yes_ask": {"close_dollars": "0.1200", "high_dollars": "0.1700", "low_dollars": "0.1100", "open_dollars": "0.1600"},
               "yes_bid": {"close_dollars": "0.1000", "high_dollars": "0.1400", "low_dollars": "0.0900", "open_dollars": "0.1400"}}


def test_candles_from_either_tier_come_back_in_one_shape():
    a = kd.normalize_candle(HIST_CANDLE)
    b = kd.normalize_candle(LIVE_CANDLE)
    assert a == {"end_ts": 1762318800, "volume": 101.0, "open_interest": 2239.0,
                 "price": {"open": 0.52, "high": 0.53, "low": 0.5, "close": 0.5, "mean": 0.5144, "previous": 0.51},
                 "yes_bid": {"open": 0.51, "high": 0.52, "low": 0.5, "close": 0.51},
                 "yes_ask": {"open": 0.52, "high": 0.55, "low": 0.51, "close": 0.53}}
    assert set(a) == set(b) and all(set(a[k]) == set(b[k]) for k in ("price", "yes_bid", "yes_ask"))
    assert b["yes_bid"]["close"] == 0.10 and b["yes_ask"]["close"] == 0.12 and b["price"]["close"] is None
    assert b["volume"] == 539.59 and b["open_interest"] == 5467.84


def test_candles_try_the_hinted_tier_then_fall_back_on_404_or_empty():
    t = "KXHIGHNY-26SEP12-T70"
    hist = ("/historical/markets/%s/candlesticks" % t, (("period_interval", "60"),))
    live = ("/series/KXHIGHNY/markets/%s/candlesticks" % t, (("period_interval", "60"),))
    c, _ = client({live: {"candlesticks": [LIVE_CANDLE]}})              # historical answers 404 (no route)
    got = c.candles(t, 1794300000, 1794463200, tier_hint="historical")
    assert [x["end_ts"] for x in got] == [1794376800]
    assert "/historical/" in c.fetch.urls[0] and "/series/KXHIGHNY/" in c.fetch.urls[1]
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(c.fetch.urls[0]).query))
    assert q == {"start_ts": "1794300000", "end_ts": "1794463200", "period_interval": "60"}

    c, _ = client({live: {"candlesticks": []}, hist: {"candlesticks": [HIST_CANDLE]}})
    got = c.candles(t, 1, 2, tier_hint="live")                          # live empty -> historical
    assert [x["end_ts"] for x in got] == [1762318800] and len(c.fetch.urls) == 2

    c, _ = client({hist: {"candlesticks": [HIST_CANDLE]}})
    assert len(c.candles(t, 1, 2, tier_hint="historical")) == 1 and len(c.fetch.urls) == 1   # right tier: one call


def test_a_429_is_retried_with_back_off_and_succeeds():
    answers = iter([kd.HttpError(429, "u"), kd.HttpError(503, "u"), {"markets": [], "cursor": ""}])
    c, clock = client({("/markets", ()): lambda: next(answers)})
    assert c.get_json("/markets", {"series_ticker": "X"}) == {"markets": [], "cursor": ""}
    assert len(c.fetch.urls) == 3
    assert 1.0 in clock.sleeps and 2.0 in clock.sleeps                    # back-off 1 s then 2 s


def test_after_five_refusals_it_gives_up_with_a_clear_error():
    c, _ = client({("/markets", ()): kd.HttpError(429, "u")})
    with pytest.raises(kd.KalshiDataError, match="5 tries.*429"):
        c.get_json("/markets")
    assert len(c.fetch.urls) == 5


def test_a_404_is_not_retried():
    c, _ = client({})
    with pytest.raises(kd.HttpError) as e:
        c.get_json("/markets/NOPE")
    assert e.value.status == 404 and len(c.fetch.urls) == 1


def test_never_more_than_three_requests_a_second():
    c, clock = client({("/markets", ()): {"markets": [], "cursor": ""}})
    stamps = []
    real = c.fetch
    c.fetch = lambda url: (stamps.append(clock.t), real(url))[1]
    for _ in range(7):
        c.get_json("/markets")
    assert len(stamps) == 7
    for i in range(len(stamps) - 3):
        assert stamps[i + 3] - stamps[i] >= 1.0                           # any 4 consecutive requests span a second


def test_the_only_way_out_is_a_get(monkeypatch):
    seen = []

    class Resp:
        status = 200
        def read(self): return b"{}"
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=None):
        seen.append(req)
        return Resp()

    monkeypatch.setattr(kd.urllib.request, "urlopen", fake_urlopen)
    assert kd.urllib_get("https://api.elections.kalshi.com/trade-api/v2/markets") == b"{}"
    assert seen[0].get_method() == "GET" and seen[0].data is None
    src = inspect.getsource(kd)
    for verb in ("POST", "PUT", "DELETE", "PATCH"):
        assert '"%s"' % verb not in src and "'%s'" % verb not in src
    assert "data=" not in src


# ---- open markets, order book, trades and series (additions for the order-book loop) ----

def test_open_markets_pages_open_non_combo_markets_with_the_close_window():
    p1 = {"markets": [{"ticker": "A-1"}, {"ticker": "B-1"}], "cursor": "c1"}
    p2 = {"markets": [{"ticker": "C-1"}], "cursor": ""}
    c, _ = client({("/markets", (("status", "open"), ("mve_filter", "exclude"), ("cursor", "c1"))): p2,
                   ("/markets", (("status", "open"), ("mve_filter", "exclude"))): p1})
    got = c.open_markets(min_close_ts=1000, max_close_ts=2000)
    assert [m["ticker"] for m in got] == ["A-1", "B-1", "C-1"]
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(c.fetch.urls[0]).query))
    assert q == {"status": "open", "mve_filter": "exclude", "limit": "1000", "min_close_ts": "1000",
                 "max_close_ts": "2000"}
    c, _ = client({("/markets", (("status", "open"),)): {"markets": [], "cursor": None}})
    assert c.open_markets() == []
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(c.fetch.urls[0]).query))
    assert "min_close_ts" not in q and "max_close_ts" not in q


def test_orderbook_turns_ascending_bids_into_best_first_levels():
    body = {"orderbook_fp": {"yes_dollars": [["0.4000", "3089.00"], ["0.4600", "31298.15"], ["0.4700", "1126.49"]],
                             "no_dollars": [["0.4500", "15251.97"], ["0.5100", "36618.31"], ["0.5200", "113806.80"]]}}
    c, _ = client({("/markets/T-1/orderbook", (("depth", "10"),)): body})
    book = c.orderbook("T-1")
    assert book == {"yes": [(0.47, 1126.49), (0.46, 31298.15), (0.40, 3089.0)],
                    "no": [(0.52, 113806.8), (0.51, 36618.31), (0.45, 15251.97)]}
    assert kd.best_quote(book) == {"bid": 0.47, "bid_size": 1126.49, "ask": 0.48, "ask_size": 113806.8}


def test_an_empty_or_one_sided_book_comes_back_as_such():
    c, _ = client({("/markets/E-1/orderbook", ()): {"orderbook_fp": {"yes_dollars": None, "no_dollars": []}},
                   ("/markets/O-1/orderbook", ()): {"orderbook_fp": {"no_dollars": [["0.3000", "5.00"]]}}})
    assert c.orderbook("E-1", depth=3) == {"yes": [], "no": []}
    one = c.orderbook("O-1")
    assert one == {"yes": [], "no": [(0.30, 5.0)]}
    assert kd.best_quote(one) == {"bid": None, "bid_size": None, "ask": 0.70, "ask_size": 5.0}
    assert "depth=3" in c.fetch.urls[0]
    c, _ = client({("/markets/X-1/orderbook", ()): {"something": 1}})
    with pytest.raises(kd.KalshiDataError):
        c.orderbook("X-1")


def test_orderbook_raw_gives_the_book_exactly_as_sent():
    raw = {"yes_dollars": [["0.5000", "-3.00"], ["abc", "1.00"]], "no_dollars": [["0.5500", "2.00"]]}
    c, _ = client({("/markets/R-1/orderbook", (("depth", "10"),)): {"orderbook_fp": raw}})
    assert c.orderbook_raw("R-1") == raw                      # nothing parsed, so a bad level can be kept as sent
    assert "depth=10" in c.fetch.urls[0]
    c, _ = client({("/markets/X-1/orderbook", ()): {"something": 1}})
    with pytest.raises(kd.KalshiDataError):
        c.orderbook_raw("X-1")


def _trade(i, ts, side="yes", count="2.00"):
    return {"trade_id": "id-%d" % i, "ticker": "T-1", "created_time": ts, "yes_price_dollars": "0.4800",
            "no_price_dollars": "0.5200", "count_fp": count, "taker_side": side, "is_block_trade": False}


def test_trades_follow_the_cursor_and_ask_in_seconds():
    p1 = {"trades": [_trade(3, "2026-11-13T05:56:04.912752Z"), _trade(2, "2026-11-13T05:55:57.79377Z", "no")],
          "cursor": "k1"}
    p2 = {"trades": [_trade(1, "2026-11-13T05:55:00Z", count="10.50")], "cursor": ""}
    c, _ = client({("/markets/trades", (("ticker", "T-1"), ("cursor", "k1"))): p2,
                   ("/markets/trades", (("ticker", "T-1"),)): p1})
    got = c.trades("T-1", min_ts=1794549300.7, max_ts=1794549400)
    assert [t["trade_id"] for t in got] == ["id-3", "id-2", "id-1"]
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(c.fetch.urls[0]).query))
    assert q == {"ticker": "T-1", "min_ts": "1794549300", "max_ts": "1794549400", "limit": "1000"}
    assert got[1] == {"trade_id": "id-2", "ticker": "T-1", "created_time": "2026-11-13T05:55:57.79377Z",
                      "created_ts": 1794549357.79377, "yes_price": 0.48, "no_price": 0.52, "count": 2.0,
                      "taker_side": "no", "is_block_trade": False}
    assert got[2]["count"] == 10.5 and got[2]["created_ts"] == 1794549300.0
    c, _ = client({("/markets/trades", ()): {"trades": [], "cursor": None}})
    c.trades("T-1", min_ts=5)
    assert "max_ts" not in c.fetch.urls[0]


def test_series_gives_its_fee_fields():
    c, _ = client({("/series/KXNFLGAME", ()): {"series": {"ticker": "KXNFLGAME", "title": "NFL",
                                                          "fee_type": "quadratic_with_maker_fees",
                                                          "fee_multiplier": 1, "frequency": "custom"}}})
    assert c.series("KXNFLGAME") == {"ticker": "KXNFLGAME", "title": "NFL", "fee_type": "quadratic_with_maker_fees",
                                     "fee_multiplier": 1.0, "settlement_sources": None, "contract_terms_url": None}
    c, _ = client({("/series/S", ()): {"series": {"ticker": "S"}}})
    assert c.series("S") == {"ticker": "S", "title": None, "fee_type": None, "fee_multiplier": None,
                             "settlement_sources": None, "contract_terms_url": None}


def test_series_keeps_settlement_sources_and_terms_url_as_sent():
    terms = {"settlement_sources": [{"name": "NOAA", "url": "https://weather.example/"}],
             "contract_terms_url": "https://kalshi.example/terms/KXHIGHNY.pdf"}
    c, _ = client({("/series/KXHIGHNY", ()): {"series": terms}})
    assert c.series("KXHIGHNY") == {"ticker": "KXHIGHNY", "title": None, "fee_type": None, "fee_multiplier": None,
                                   **terms}


@pytest.mark.parametrize("tier", ["live", "historical"])
def test_normalized_market_keeps_rule_fields_as_sent_or_none(tier):
    fields = {"event_ticker": "KXHIGHNY-26NOV11", "series_ticker": "KXHIGHNY", "title": "Highest temperature in NYC?",
              "subtitle": "", "yes_sub_title": "Above 66", "no_sub_title": "Above 66", "open_time": "2026-11-11T14:00:00Z",
              "rules_primary": "If the high is above 66, the market resolves to Yes.",
              "rules_secondary": "", "can_close_early": False, "early_close_condition": "",
              "expected_expiration_time": "2026-11-12T15:00:00Z", "latest_expiration_time": "2026-11-12T16:00:00Z",
              "functional_strike": "66.0", "custom_strike": {"High": "66"}, "strike_type": "greater",
              "market_type": "binary", "settlement_bounds_type": "default", "price_level_structure": "linear_cent",
              "expiration_time": "2026-11-12T16:00:00Z", "occurrence_datetime": "2026-11-12T15:00:00Z",
              "settlement_timer_seconds": 60}
    row = market("KXHIGHNY-26NOV11-T66", "2026-11-12T06:00:00Z", **fields)
    normalized = kd.normalize_market(row, tier)
    assert {key: normalized[key] for key in fields} == fields
    assert normalized["ticker"] == row["ticker"]
    assert normalized["volume"] == 12.0 and normalized["tier"] == tier
    without_rules = kd.normalize_market({"ticker": row["ticker"], "close_time": row["close_time"]}, tier)
    assert {key: without_rules[key] for key in fields} == dict.fromkeys(fields)


# Neon round 2, finding 6.5, documented: series() reports an omitted multiplier as None, so feeding its
# output to the fee registry refuses (fail closed). A raw record that omits the key means 1; callers who
# want that must pass the raw API record, not series() output.
def test_series_output_with_omitted_multiplier_is_refused_by_the_fee_registry():
    from valedia_trader.data_and_fees.venue_registry import UnverifiedFeeError, VenueRegistry
    c, _ = client({("/series/S", ()): {"series": {"ticker": "S", "fee_type": "quadratic"}}})
    record = c.series("S")
    assert record["fee_multiplier"] is None
    reg = VenueRegistry()
    try:
        with pytest.raises(UnverifiedFeeError, match="invalid Kalshi fee multiplier"):
            reg.load_kalshi_series(record, [], observed_at="2026-06-01T00:00:00Z")
        reg.load_kalshi_series({"ticker": "S", "fee_type": "quadratic"}, [], observed_at="2026-06-01T00:00:00Z")
        assert reg.fee_for("kalshi", "event_contract", "taker", quantity=100, price=0.5,
                           as_of="2026-06-02T00:00:00Z", series_ticker="S").total == 1.75
    finally:
        reg.close()


@pytest.mark.parametrize("ticker", ["", "  ", None, 123])
def test_fee_changes_refuses_blank_or_invalid_ticker_before_transport(ticker):
    c, _ = client({})
    with pytest.raises(kd.KalshiDataError, match="nonblank ticker"):
        c.fee_changes(ticker)
    assert c.fetch.urls == []


@pytest.mark.parametrize("array_key", ["series_fee_change_arr", "fee_changes"])
@pytest.mark.parametrize("cursor_fields", [{}, {"cursor": ""}, {"cursor": None}])
def test_fee_changes_requests_history_for_one_series_and_preserves_raw_fields(array_key, cursor_fields):
    rows = [{"series_ticker": "S+X", "scheduled_ts": "2026-12-06T05:00:00Z",
             "fee_type": "quadratic", "fee_multiplier": None}]
    query = (("series_ticker", "S+X"), ("show_historical", "true"))
    c, _ = client({("/series/fee_changes", query): {array_key: rows} | cursor_fields})
    assert c.fee_changes("S+X") == rows
    assert len(c.fetch.urls) == 1
    assert "series_ticker=S%2BX" in c.fetch.urls[0]


@pytest.mark.parametrize("payload", [None, [], {}, {"series_fee_change_arr": None},
                                     {"series_fee_change_arr": {}, "fee_changes": []},
                                     {"series_fee_change_arr": [], "cursor": "more"},
                                     {"series_fee_change_arr": [None]}])
def test_fee_changes_refuses_missing_malformed_or_incomplete_history(payload):
    query = (("series_ticker", "S"), ("show_historical", "true"))
    c, _ = client({("/series/fee_changes", query): payload})
    with pytest.raises(kd.KalshiDataError, match="fee-change"):
        c.fee_changes("S")


# ---- rev 6 of the order-book loop: the Date header handed back, nothing else changed ----

def test_the_date_header_is_handed_back_and_existing_callers_see_no_difference(monkeypatch):
    class Resp:
        status = 200
        headers = {"Date": "Fri, 13 Nov 2026 06:00:00 GMT"}
        def read(self): return b'{"x": 1}'
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(kd.urllib.request, "urlopen", lambda req, timeout=None: Resp())
    url = "https://api.elections.kalshi.com/trade-api/v2/markets"
    assert kd.urllib_get_dated(url) == (b'{"x": 1}', "Fri, 13 Nov 2026 06:00:00 GMT")
    assert kd.urllib_get(url) == b'{"x": 1}'                             # as before: the body only
    # a transport may hand back (body, date): the client reads the body as before and keeps the date
    routes = {("/series/KXA", ()): {"series": {"ticker": "KXA", "fee_type": "quadratic", "fee_multiplier": 1}}}
    plain, _ = client(routes)
    dated = kd.KalshiData(fetch=lambda u: (FakeTransport(routes)(u), "Fri, 13 Nov 2026 06:00:01 GMT"),
                          sleep=FakeClock().sleep, clock=FakeClock())
    assert plain.series("KXA") == dated.series("KXA")
    assert plain.last_date is None and dated.last_date == "Fri, 13 Nov 2026 06:00:01 GMT"


#
# ---- T45-1: one market's record, for settlement (live tier, then the historical tier on a 404 only) ----

NBA = "KXNBAGAME-26NOV13ATLCHI-ATL"
# Kalshi's public record of NBA as the lead read it on 2026-11-17 (key `market`; every field a str).
NBA_RECORD = {"ticker": NBA, "event_ticker": "KXNBAGAME-26NOV13ATLCHI", "market_type": "binary", "status": "finalized",
              "result": "no", "settlement_value_dollars": "0.0000", "settlement_ts": "2026-11-14T03:49:44.800032Z",
              "close_time": "2026-11-14T03:47:58Z", "expiration_value": "125-117", "settlement_bounds_type": "default",
              "strike_type": "structured", "volume_fp": "1000.00"}
SIX = {"ticker": NBA, "market_type": "binary", "status": "finalized", "result": "no", "settlement_value_dollars": "0.0000",
       "settlement_ts": "2026-11-14T03:49:44.800032Z"}


def test_market_reads_the_six_settlement_fields_exactly_as_sent_from_the_live_tier():
    c, clock = client({("/markets/%s" % NBA, ()): {"market": NBA_RECORD}})
    assert c.market(NBA) == {**SIX, "tier": "live"}
    assert [urllib.parse.urlsplit(u).path for u in c.fetch.urls] == ["/trade-api/v2/markets/%s" % NBA]
    assert urllib.parse.urlsplit(c.fetch.urls[0]).query == ""
    odd = {**NBA_RECORD, "settlement_value_dollars": 1.0, "status": None}
    del odd["result"]
    c, _ = client({("/markets/%s" % NBA, ()): {"market": odd}})
    got = c.market(NBA)                                       # never converted or filled in: judged by the caller
    assert got["settlement_value_dollars"] == 1.0 and got["status"] is None and got["result"] is None


def test_market_goes_to_the_historical_tier_on_a_404_only():
    c, _ = client({("/historical/markets/%s" % NBA, ()): {"market": NBA_RECORD}})       # live: 404 (no route)
    assert c.market(NBA) == {**SIX, "tier": "historical"}
    assert [urllib.parse.urlsplit(u).path for u in c.fetch.urls] == ["/trade-api/v2/markets/%s" % NBA,
                                                                       "/trade-api/v2/historical/markets/%s" % NBA]
    c, _ = client({})                                                                    # both 404
    with pytest.raises(kd.HttpError) as e:
        c.market(NBA)
    assert e.value.status == 404 and len(c.fetch.urls) == 2
    for status in (500, 503, 429):                                                       # retried, never the other tier
        c, _ = client({("/markets/%s" % NBA, ()): kd.HttpError(status, "u"),
                       ("/historical/markets/%s" % NBA, ()): {"market": NBA_RECORD}})
        with pytest.raises(kd.KalshiDataError):
            c.market(NBA)
        assert all("/historical/" not in u for u in c.fetch.urls) and len(c.fetch.urls) == 5
    for status in (400, 401, 403):                                                       # not a 404: no fallback
        c, _ = client({("/markets/%s" % NBA, ()): kd.HttpError(status, "u"),
                       ("/historical/markets/%s" % NBA, ()): {"market": NBA_RECORD}})
        with pytest.raises(kd.HttpError):
            c.market(NBA)
        assert len(c.fetch.urls) == 1


@pytest.mark.parametrize("body", [[], None, "x", {"markets": [NBA_RECORD]}, {"market": None}, {"market": [NBA_RECORD]}])
def test_market_refuses_an_answer_of_another_shape(body):
    c, _ = client({("/markets/%s" % NBA, ()): body})
    with pytest.raises(kd.KalshiDataError):
        c.market(NBA)


@pytest.mark.parametrize("ticker", ["kxnbagame-1", "", " KX-1", "KX-1 ", "KX/../markets", "KX-1:yes", "KX-1?x=1", "A" * 81,
                                    "KX%2F1", None, 5, ["KX-1"], True])
def test_market_puts_only_a_ticker_of_kalshis_shape_into_a_path(ticker):
    c, _ = client({})
    with pytest.raises(ValueError):
        c.market(ticker)
    assert c.fetch.urls == []


def test_market_is_paced_like_every_other_request():
    c, clock = client({("/markets/%s" % NBA, ()): {"market": NBA_RECORD}})
    for _ in range(4):
        c.market(NBA)
    assert sum(clock.sleeps) >= 1.0                                    # four requests span at least a second


def test_the_request_name_is_generic_and_names_no_project_owner_or_business():
    assert kd.USER_AGENT == "market-data-reader/1.0"
    assert not any(word in kd.USER_AGENT.lower() for word in ("valedia", "trader", "burton", "chatelain", "etherion", "@", "python", "urllib"))
