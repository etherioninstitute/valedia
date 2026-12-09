from collections.abc import Mapping
from itertools import product

import pytest

from valedia_trader.research_loop.arbiter import compare_terms as arbiter_compare_terms
from valedia_trader.venues.kalshi_data import normalize_market


TERMS_URL = "https://kalshi.com/terms/KXHIGHNY.pdf"
NOAA = {"name": "NOAA", "url": "https://www.weather.gov/"}
STATION = {"name": "Central Park Station", "url": "https://www.ncei.noaa.gov/"}
SERIES = {"ticker": "KXHIGHNY", "title": "Highest temperature in Central Park tomorrow",
          "settlement_sources": [NOAA, STATION],
          "contract_terms_url": TERMS_URL}
LEAGUE = {"name": "League official results", "url": "https://www.nba.com/"}
DATE_SERIES = {"ticker": "KXDETWIN", "title": "Detroit home game win", "settlement_sources": [LEAGUE],
               "contract_terms_url": "https://kalshi.com/terms/KXDETWIN.pdf"}
STRIKE_TITLE = "Highest temperature in Central Park tomorrow?"
HASH = "a1" * 32
OTHER_HASH = "2b" * 32
REVIEW = "UNPARSED_NEEDS_REVIEW"
DIFFERENT = "DIFFERENT_TERMS"
SAME = "SAME_TERMS"
OPEN_TIME = "2026-11-01T14:00:00Z"


def strike(value=66, rule=None, *, strike_type="greater", **overrides):
    upper = strike_type in ("less", "less_or_equal")
    functional = overrides.get("functional_strike", value)
    return normalize_market({
        "ticker": f"KXHIGHNY-26NOV11-T{value}", "event_ticker": "KXHIGHNY-26NOV11", "series_ticker": "KXHIGHNY",
        "title": STRIKE_TITLE,
        "status": "finalized", "result": "yes", "volume_fp": "12.00",
        "floor_strike": None if upper else functional, "cap_strike": functional if upper else None,
        "functional_strike": str(value), "strike_type": strike_type,
        "market_type": "binary", "can_close_early": False, "early_close_condition": "",
        "open_time": OPEN_TIME, "close_time": "2026-11-12T06:00:00Z", "expected_expiration_time": "2026-11-12T15:00:00Z",
        "latest_expiration_time": "2026-11-12T16:00:00Z",
        "rules_primary": rule or f"If the Central Park high is above {value} degrees, the market resolves to Yes.",
        "rules_secondary": "Use the final daily report.",
        **overrides,
    }, "historical")


def deadline(day=12, wording="before", date_text=None, **overrides):
    date_text = date_text or f"2026-11-{day:02}"
    return normalize_market({
        "ticker": f"KXDETWIN-26NOV{day:02}-DET", "event_ticker": "KXDETWIN-26NOV", "series_ticker": "KXDETWIN",
        "title": f"Will Detroit win a home game {wording} {date_text}?",
        "market_type": "binary", "strike_type": "less", "rules_secondary": "",
        "rules_primary": f"If Detroit wins a home game {wording} {date_text}, the market resolves to Yes.",
        "expected_expiration_time": f"2026-11-{day:02}T23:00:00Z",
        "latest_expiration_time": f"2026-11-{day:02}T23:59:00Z",
        "can_close_early": False, "early_close_condition": "",
        "open_time": OPEN_TIME, "close_time": "2026-11-30T23:59:00Z",
        **overrides,
    }, "live")


def compare_terms(left_market, right_market, left_series, right_series, pair_kind, *,
                  left_pdf_sha256=None, right_pdf_sha256=None):
    """The arbiter, called in both orders: every test in this file also checks that the whole Verdict,
    reason included, does not depend on which market is passed first."""
    forward = arbiter_compare_terms(left_market, right_market, left_series, right_series, pair_kind,
                                    left_pdf_sha256=left_pdf_sha256, right_pdf_sha256=right_pdf_sha256)
    backward = arbiter_compare_terms(right_market, left_market, right_series, left_series, pair_kind,
                                     left_pdf_sha256=right_pdf_sha256, right_pdf_sha256=left_pdf_sha256)
    assert forward == backward, (forward, backward)
    return forward


def check(result, status, gate=None):
    assert (result.status, result.gate) == (status, gate), result
    assert bool(result.reason) == (status != SAME)


def pair(left, right, status=SAME, gate=None, kind="strike"):
    series = DATE_SERIES if kind == "date" else SERIES
    check(compare_terms(left, right, series, series, kind), status, gate)


@pytest.mark.parametrize(("left", "right", "hashes", "status"), [
    ({}, {"settlement_sources": [STATION, NOAA, STATION]}, (None, None), SAME),
    ({}, {"settlement_sources": [dict(NOAA, name="Other"), STATION]}, (None, None), DIFFERENT),
    ({}, {"settlement_sources": [dict(NOAA, url="https://data.other-source.org/"), STATION]}, (None, None), DIFFERENT),
    ({}, {"settlement_sources": [NOAA]}, (None, None), DIFFERENT),
    ({"settlement_sources": None}, {}, (None, None), REVIEW),
    ({"settlement_sources": []}, {"settlement_sources": []}, (None, None), REVIEW),
    ({"settlement_sources": [NOAA["url"]]}, {}, (None, None), REVIEW),
    ({"settlement_sources": [{"name": "NOAA"}]}, {}, (None, None), REVIEW),
    ({"settlement_sources": [NOAA | {"note": "preliminary"}, STATION]}, {}, (None, None), REVIEW),
    ({"settlement_sources": [dict(NOAA, name="   "), STATION]}, {}, (None, None), REVIEW),
    ({"settlement_sources": [dict(NOAA, url="")]}, {}, (None, None), REVIEW),
    ({}, {}, (HASH, OTHER_HASH), DIFFERENT),
    ({"settlement_sources": None}, {}, (HASH, OTHER_HASH), DIFFERENT),
    ({"settlement_sources": None}, {}, (HASH, HASH), REVIEW),
    ({}, {}, (HASH, HASH.upper()), SAME),
    ({}, {}, (HASH, None), SAME),
    ({}, {}, ("bad", "bad"), REVIEW),
    ({}, {}, (HASH + "0", HASH + "0"), REVIEW),
    ({}, {}, (HASH + "\n", HASH + "\n"), REVIEW),
    ({}, {}, (HASH, "bad"), REVIEW),
    ({}, {}, (123, HASH), REVIEW),
    ({"contract_terms_url": None}, {"contract_terms_url": None}, (HASH, HASH), SAME),
    ({"contract_terms_url": None}, {}, (HASH, HASH), SAME),
    ({"contract_terms_url": None}, {"contract_terms_url": None}, (HASH, None), REVIEW),
    ({"contract_terms_url": None}, {}, (None, None), REVIEW),
    ({"contract_terms_url": "HTTPS://kalshi.com/terms.pdf"},
     {"contract_terms_url": "HTTPS://kalshi.com/terms.pdf"}, (None, None), SAME),
    ({}, {"contract_terms_url": "https://kalshi.com/terms/other.pdf"}, (None, None), REVIEW),
    ({}, {"contract_terms_url": "https://kalshi.com/terms/other.pdf"}, (HASH, HASH), SAME),
    ({}, {"contract_terms_url": "https://kalshi.com/terms/other.pdf"}, (HASH, OTHER_HASH), DIFFERENT),
])
def test_g1_sources_and_terms_evidence(left, right, hashes, status):
    result = compare_terms(strike(), strike(68), SERIES | left, SERIES | right, "strike",
                           left_pdf_sha256=hashes[0], right_pdf_sha256=hashes[1])
    check(result, status, None if status == SAME else "G1")


@pytest.mark.parametrize("url", ["N/A", "TBD", "   ", "", 123, "http://kalshi.com/terms.pdf", "https://",
                                 "https://[invalid", "https://kalshi.com/bad url",
                                 "https://kalshi.com:bogus/terms.pdf", "https://kalshi.com:0/terms.pdf",
                                 "https://someone@kalshi.com/terms.pdf", "https://bad\\host/terms.pdf"])
def test_g1_placeholder_or_invalid_urls_cannot_supply_evidence(url):
    series = SERIES | {"contract_terms_url": url}
    check(compare_terms(strike(), strike(68), series, series, "strike"), REVIEW, "G1")


@pytest.mark.parametrize(("wording", "strike_type"), [
    ("above {n}", "greater"), ("strictly above {n}", "greater"), ("more than {n}", "greater"),
    ("greater than {n}", "greater"), ("over {n}", "greater"),
    ("at or above {n}", "greater_or_equal"), ("equal to or above {n}", "greater_or_equal"),
    ("equal to or greater than {n}", "greater_or_equal"), ("equal to or more than {n}", "greater_or_equal"),
    ("equal to or over {n}", "greater_or_equal"), ("greater than or equal to {n}", "greater_or_equal"),
    ("at least {n}", "greater_or_equal"), ("no less than {n}", "greater_or_equal"),
    ("below {n}", "less"), ("strictly below {n}", "less"), ("less than {n}", "less"),
    ("fewer than {n}", "less"), ("under {n}", "less"),
    ("at or below {n}", "less_or_equal"), ("equal to or below {n}", "less_or_equal"),
    ("equal to or less than {n}", "less_or_equal"), ("equal to or under {n}", "less_or_equal"),
    ("less than or equal to {n}", "less_or_equal"), ("at most {n}", "less_or_equal"),
    ("no more than {n}", "less_or_equal"),
    ("{n} or more", "greater_or_equal"), ("{n} or higher", "greater_or_equal"),
    ("{n} degrees or above", "greater_or_equal"), ("{n} bps or higher", "greater_or_equal"),
    ("{n} or less", "less_or_equal"), ("{n} or lower", "less_or_equal"), ("{n} or below", "less_or_equal"),
    ("exceeds {n}", "greater"), ("reaches or exceeds {n}", "greater_or_equal"),
])
def test_strike_templates_map_full_comparators_on_both_markets(wording, strike_type):
    def row(n, kind):
        predicate = wording.format(n=n)
        if not predicate.startswith(("exceeds", "reaches")):
            predicate = "is " + predicate
        subject = "the federal funds rate" if " bps " in wording else "the Central Park high"
        return strike(n, f"If {subject} {predicate}, then this market will resolve to Yes.",
                      strike_type=kind)

    opposite_inclusivity = (strike_type.removesuffix("_or_equal") if strike_type.endswith("_or_equal")
                            else strike_type + "_or_equal")
    pair(row(66, strike_type), row(68, strike_type))
    pair(row(66, strike_type), row(68, opposite_inclusivity), DIFFERENT, "G3")
    pair(row(66, opposite_inclusivity), row(68, strike_type), DIFFERENT, "G3")


@pytest.mark.parametrize("rule", [
    "If the Central Park high is above {n} degrees, the market resolves to No.",
    "If the Central Park high fails to stay above {n} degrees, the market resolves to Yes.",
    "If the Central Park high is other than {n} or more, the market resolves to Yes.",
    "If the Central Park high is not above {n}, the market resolves to Yes.",
    "If the Central Park high isn't above {n}, the market resolves to Yes.",
    "If no reading is above {n}, the market resolves to Yes.",
    "If the Central Park high is above {n} (inclusive), the market resolves to Yes.",
    "If the Central Park high is above {n} degrees or less, the market resolves to Yes.",
    "If the Central Park high is above {n}, the market resolves to Yes, unless data are revised.",
    "If the Central Park high is near {n}, the market resolves to Yes.",
    "If average GDP growth over {n} years is positive, the market resolves to Yes.",
    "If the Central Park high stays under {n} days, the market resolves to Yes.",
    "If the Bitcoin price is above -${n}, the market resolves to Yes.",
])
def test_g2_rejects_strike_polarity_qualifiers_and_non_thresholds(rule):
    def row(n):
        return strike(n, rule.format(n=n))

    pair(row(66), row(68), REVIEW, "G2")
    pair(strike(), row(68), REVIEW, "G2")


@pytest.mark.parametrize(("changes", "status", "gate"), [
    ({"rules_primary": "IF  THE CENTRAL PARK high IS ABOVE 68 degrees, the market resolves to YES.",
      "rules_secondary": "  Use the final\n daily report.  "}, SAME, None),
    ({"rules_primary": "If the high temperature in Central Park is above 68 degrees, the market resolves to Yes."},
     DIFFERENT, "G2"),
    ({"rules_secondary": ""}, DIFFERENT, "G2"),
    ({"rules_primary": None}, REVIEW, "G2"),
    ({"rules_primary": ""}, REVIEW, "G2"),
    ({"rules_secondary": None}, REVIEW, "G2"),
    ({"rules_primary": "If the Central Park high is above -68 degrees, the market resolves to Yes."}, REVIEW, "G2"),
    ({"rules_primary": "If the Central Park high is above 68.1 degrees, the market resolves to Yes."}, REVIEW, "G2"),
    ({"rules_primary": "If the Central Park high is above 168 degrees, the market resolves to Yes."}, REVIEW, "G2"),
    ({"rules_primary": "If the Central Park high is above 68, after 68 observations, the market resolves to Yes."},
     REVIEW, "G2"),
    ({"rules_secondary": "Record 68 observations."}, REVIEW, "G2"),
    ({"strike_type": "between"}, REVIEW, "G3"),
    ({"strike_type": "custom"}, REVIEW, "G3"),
    ({"strike_type": "other"}, REVIEW, "G3"),
    ({"strike_type": None}, REVIEW, "G3"),
])
def test_g2_and_g3_need_grounded_rules_and_directional_metadata(changes, status, gate):
    pair(strike(), strike(68) | changes, status, gate)


@pytest.mark.parametrize(("left_number", "right_number", "left_value", "right_value"), [
    ("3.0", "4", 3, 4.0), ("3", "4.00", "3.0", "4.0"),
    ("-3.50", "-2.5", -3.5, "-2.50"), ("1,000.00", "2,000", 1000, 2000),
    ("0", "1", 0, 1), (".5", ".75", 0.5, 0.75),
])
def test_g2_numeric_spellings_are_exact_decimal_slots(left_number, right_number, left_value, right_value):
    pair(strike(left_number, functional_strike=left_value), strike(right_number, functional_strike=right_value))


@pytest.mark.parametrize(("subject", "wording", "kind"), [
    ("the Bitcoin price", "above ${n}", "greater"),
    ("the CPI inflation rate", "{n}% or more", "greater_or_equal"),
])
def test_g2_currency_and_percent_units_stay_in_the_template(subject, wording, kind):
    def row(n, text=wording):
        return strike(n, f"If {subject} is {text.format(n=n)}, the market resolves to Yes.",
                      strike_type=kind)

    pair(row(66), row(68))
    pair(row(66), row(68, wording.replace("$", "").replace("%", "")), DIFFERENT, "G2")


def test_g2_strike_units_must_describe_the_allowlisted_metric():
    def row(n):
        return strike(n, f"If the Bitcoin price is over {n} degrees, the market resolves to Yes.")

    pair(row(66), row(68), REVIEW, "G2")


@pytest.mark.parametrize("custom", [{"High": None}, {"High": ""}, {"City": "NYC"}, {"": "68"},
                                    {"A": "68", "B": "68"}, "68", {"High": "69"}])
def test_g2_does_not_drop_bad_custom_strike_values(custom):
    pair(strike(), strike(68, custom_strike=custom), REVIEW, "G2")
    pair(strike(custom_strike=custom), strike(68, custom_strike=custom), REVIEW, "G2")


def test_g2_compares_full_custom_strike_mappings():
    pair(strike(custom_strike={}), strike(68, custom_strike={}))
    pair(strike(68, custom_strike={"High": "68.0"}), strike(68, custom_strike={"High": "68.0"}))
    pair(strike(68, custom_strike={"High": "68.0"}), strike(68, custom_strike={"Other": "68.0"}), DIFFERENT, "G2")
    pair(strike(68, custom_strike={"High": "68.0"}), strike(68, custom_strike={"High": "68"}), REVIEW, "G2")
    pair(strike(100000, custom_strike={"BTC": "100000"}), strike(3000, custom_strike={"ETH": "3000"}), DIFFERENT, "G2")
    pair(strike(), strike(68, custom_strike={"High": "68"}), REVIEW, "G2")
    pair(strike(), strike(68, functional_strike=None, floor_strike=68), REVIEW, "G2")


@pytest.mark.parametrize(("kind", "opposite"), [("greater", "cap_strike"), ("less", "floor_strike")])
def test_g4_matches_the_active_bound_and_rejects_the_other_bound(kind, opposite):
    wording = "above" if kind == "greater" else "below"
    active = "floor_strike" if kind == "greater" else "cap_strike"

    def row(n):
        return strike(n, f"If the Central Park high is {wording} {n}, the market resolves to Yes.", strike_type=kind)

    pair(row(66), row(68))
    pair(row(66), row(68) | {active: 69}, REVIEW, "G4")
    pair(row(66), row(68) | {active: None}, REVIEW, "G4")
    pair(row(66) | {opposite: 70}, row(68), REVIEW, "G4")


@pytest.mark.parametrize("changes", [
    {"title": "Highest temperature in Boston above 68 degrees?"},
    {"title": None}, {"title": "Highest temperature in New York above 68 or 68 degrees?"},
    {"title": "Highest temperature in New York above 69 degrees?"},
    {"subtitle": "Another location"}, {"subtitle": 123}, {"yes_sub_title": "Another subject"},
    # Round 11: two titles inside the closed vocabulary must still be the same text.
    {"title": "Highest temperature in Central Park?"}, {"title": "Highest temperature in Central Park on Thursday?"},
])
def test_g4_strike_titles_and_other_subject_labels_must_agree(changes):
    pair(strike(), strike(68, **changes), REVIEW, "G4")


@pytest.mark.parametrize(("changes", "status"), [
    ({"expected_expiration_time": "2026-11-12T15:01:00Z"}, DIFFERENT),
    ({"latest_expiration_time": "2026-11-12T17:00:00Z"}, DIFFERENT),
    ({"expected_expiration_time": "2026-11-12T10:00:00-05:00"}, SAME),
    ({"latest_expiration_time": None}, REVIEW),
    ({"expected_expiration_time": "2026-11-12T15:00:00"}, REVIEW),
    ({"expected_expiration_time": "not-a-timestamp"}, REVIEW),
    ({"latest_expiration_time": "2026-11-12T14:59:00Z"}, REVIEW),
])
def test_g4_strike_expirations(changes, status):
    pair(strike(), strike(68, **changes), status, None if status == SAME else "G4")


@pytest.mark.parametrize("kind", ["strike", "date"])
def test_g4_early_close_requires_matching_explicit_consistent_terms(kind):
    left, right = (strike(), strike(68)) if kind == "strike" else (deadline(), deadline(20))
    yes_close = {"can_close_early": True, "early_close_condition": "Closes when the final report is published."}
    pair(left, right, kind=kind)
    pair(left, right | yes_close, DIFFERENT, "G4", kind)
    pair(left | yes_close, right | yes_close, kind=kind)
    pair(left | yes_close, right | yes_close | {"early_close_condition": "Closes at noon."}, DIFFERENT, "G4", kind)
    for invalid in ({"can_close_early": 0}, {"can_close_early": None}, {"early_close_condition": None},
                    {"can_close_early": True}, {"early_close_condition": "Closes at noon."}):
        pair(left | invalid, right | invalid, REVIEW, "G4", kind)


@pytest.mark.parametrize(("wording", "strike_type", "right_date_text"), [
    ("before", "less", "November 20, 2026"),
    ("by", "less_or_equal", "20 Nov 2026"),
    ("on or before", "less_or_equal", "Nov 20, 2026"),
])
def test_date_template_accepts_only_supported_affirmative_cumulative_forms(wording, strike_type, right_date_text):
    left, right = (deadline(12, wording, strike_type=strike_type),
                   deadline(20, wording, right_date_text, strike_type=strike_type))
    pair(left, right, kind="date")
    strictness = "less" if strike_type == "less_or_equal" else "less_or_equal"
    pair(left, right | {"strike_type": strictness}, DIFFERENT, "G3", "date")


@pytest.mark.parametrize(("occurrence", "title"), [
    ("the Federal Reserve announces a rate cut", "Will the Federal Reserve announce a rate cut"),
    ("the SEC approves a spot Bitcoin ETF", "Will the SEC approve a spot Bitcoin ETF"),
])
def test_date_template_recognizes_named_policy_occurrences(occurrence, title):
    def row(day):
        date = f"2026-11-{day:02}"
        return deadline(day, title=f"{title} before {date}?",
                        rules_primary=f"If {occurrence} before {date}, the market resolves to Yes.")

    # Round 11: a title's words come from its series title (closed vocabulary).
    series = DATE_SERIES | {"title": title}
    check(compare_terms(row(12), row(20), series, series, "date"), SAME)


@pytest.mark.parametrize(("wording", "strike_type", "wrong"), [
    ("at or before", "less_or_equal", "less"),
    ("no later than", "less_or_equal", "less"),
    ("after", "greater", "greater_or_equal"),
    ("on or after", "greater_or_equal", "greater"),
    ("at or after", "greater_or_equal", "greater"),
])
def test_g3_maps_other_date_comparators_and_g4_sends_them_to_review(wording, strike_type, wrong):
    left, right = deadline(12, wording, strike_type=strike_type), deadline(20, wording, strike_type=strike_type)
    pair(left, right | {"strike_type": wrong}, DIFFERENT, "G3", "date")
    pair(left, right, REVIEW, "G4", "date")


@pytest.mark.parametrize("rule", [
    "If Detroit fails to win a home game before {date}, the market resolves to Yes.",
    "If Detroit never wins a home game before {date}, the market resolves to Yes.",
    "If none of the candidates drop out before {date}, the market resolves to Yes.",
    "If the Fed keeps rates unchanged before {date}, the market resolves to Yes.",
    "If BTC closes above $100,000 on the final trading day before {date}, the market resolves to Yes.",
    "If Detroit wins a home game on {date}, the market resolves to Yes.",
    "If Detroit wins a home game before {date}, the market resolves to No.",
    "If Detroit wins a home game before {date}, the market resolves to Yes, unless the league suspends play.",
    "If Detroit wins a home game before {date} and stays unbeaten, the market resolves to Yes.",
    "If the event happens before {date}, the market resolves to Yes.",
])
def test_g2_rejects_non_cumulative_or_qualified_date_rules(rule):
    def row(day):
        return deadline(day, rules_primary=rule.format(date=f"2026-11-{day:02}"))

    pair(row(12), row(20), REVIEW, "G2", "date")


def test_g2_date_secondary_requires_equal_source_only_wording():
    left, right = deadline(), deadline(20)
    source = "Use the league's official results."
    pair(left | {"rules_secondary": source}, right | {"rules_secondary": source.upper()}, kind="date")
    pair(left | {"rules_secondary": source}, right, DIFFERENT, "G2", "date")
    carveout = {"rules_secondary": "The market resolves No if the league suspends the season."}
    pair(left | carveout, right | carveout, REVIEW, "G2", "date")
    pair(left, right | {"rules_secondary": "Deadline: November 20, 2026."}, REVIEW, "G2", "date")


@pytest.mark.parametrize(("changes", "status", "gate"), [
    ({"date_text": "2026-11-21"}, REVIEW, "G2"),
    ({"date_text": "2026-11-20 (November 20, 2026)"}, REVIEW, "G2"),
    ({"date_text": "2026-02-30"}, REVIEW, "G2"),
    ({"date_text": "Feb 30, 2026"}, REVIEW, "G2"),
    ({"expected_expiration_time": None}, REVIEW, "G4"),
    ({"latest_expiration_time": None}, REVIEW, "G4"),
    ({"expected_expiration_time": "not a timestamp"}, REVIEW, "G4"),
    ({"expected_expiration_time": "2026-11-20T18:00:00-05:00"}, SAME, None),
    ({"expected_expiration_time": "2026-11-20T23:00:00-05:00",
      "latest_expiration_time": "2026-11-21T05:00:00Z"}, REVIEW, "G2"),
    ({"expected_expiration_time": "2026-11-20T22:00:00Z"}, REVIEW, "G4"),
    ({"title": "Will Boston win a home game before 2026-11-20?"}, REVIEW, "G4"),
    ({"title": None}, REVIEW, "G4"),
    ({"title": "Will Detroit win a home game before 2026-11-20 (Nov 20, 2026)?"}, REVIEW, "G4"),
    ({"title": "Will Detroit win a home game before December 20, 2026?"}, REVIEW, "G4"),
    ({"title": "Will Detroit win a home game before Nov. 20, 2026?"}, REVIEW, "G4"),
    ({"title": "Will Detroit win a home game before 11/20/2026?"}, REVIEW, "G4"),
    ({"title": "Will Detroit win a home game before Nov 20?"}, REVIEW, "G4"),
    ({"strike_type": "custom"}, REVIEW, "G3"),
    ({"strike_type": "structured"}, REVIEW, "G3"),
    ({"market_type": "scalar"}, REVIEW, "G5"),
])
def test_dates_use_expected_utc_day_and_keep_title_and_rule_grounded(changes, status, gate):
    pair(deadline(), deadline(20, **changes), status, gate, "date")


def test_date_latest_backstop_cannot_supply_the_rule_or_title_slot():
    # Both backstops sit 8 days and 59 minutes after the deadline, so only the slot is tested here.
    left = deadline(12, latest_expiration_time="2026-11-20T23:59:00Z")
    right = deadline(20, latest_expiration_time="2026-11-28T23:59:00Z")
    pair(left, right, kind="date")
    pair(left | {"rules_primary": right["rules_primary"]}, right, REVIEW, "G2", "date")
    pair(left | {"title": right["title"]}, right, REVIEW, "G4", "date")


def test_date_dateless_title_must_name_the_allowlisted_occurrence():
    title = "Will Detroit win a home game?"
    pair(deadline(title=title), deadline(20, title=title), kind="date")
    pair(deadline(title="Will it happen?"), deadline(20, title="Will it happen?"), REVIEW, "G4", "date")


def test_date_matching_titles_that_contradict_the_rule_are_reviewed():
    def row(day):
        return deadline(day, title=f"Will Boston win a home game before 2026-11-{day:02}?")

    pair(row(12), row(20), REVIEW, "G4", "date")


@pytest.mark.parametrize(("kind", "changes"), [("unknown", {}), ("strike", {"market_type": "scalar"}),
                                                ("strike", {"market_type": None})])
def test_g5_blocks_unsupported_pairs(kind, changes):
    pair(strike(), strike(68, **changes), REVIEW, "G5", kind)


def test_verdict_is_order_independent_over_market_and_series_variants():
    strike_variants = [strike(), strike(68), strike(68, strike_type="greater_or_equal"),
                       strike(70, strike_type=None), strike(72, rules_secondary="Different source."),
                       strike(74, can_close_early=True), strike(76, custom_strike={"High": "76"}),
                       strike(78, close_time="2026-11-12T07:00:00Z"), strike(80, open_time=None),
                       strike(82, subtitle="<strike>"), None]
    date_variants = [deadline(12), deadline(20), deadline(20, "after", strike_type="greater"),
                     deadline(22, title=None), deadline(24, latest_expiration_time=None),
                     deadline(26, open_time="2026-11-02T14:00:00Z"), deadline(28, rules_secondary="<date>"), []]
    strike_variants += [strike(84, title="Other title?"), strike(86, event_ticker="KXHIGHNY-26NOV12"),
                        strike(88, yes_sub_title="Above 88"), strike(90, no_sub_title="Below 90"),
                        strike(92, floor_strike=10 ** 5000)]
    date_variants += [deadline(30, custom_strike={"Team": "Lions"}), deadline(13, yes_sub_title="Before 2026-11-13"),
                      deadline(14, no_sub_title="After 2026-11-14"), deadline(15, series_ticker="KXOTHER")]

    def terms_variants(series):
        return [(series, None), (series, HASH), (series, OTHER_HASH),
                (series | {"settlement_sources": [NOAA]}, HASH),
                (series | {"contract_terms_url": None}, HASH),
                (series | {"contract_terms_url": None}, None),
                (series | {"contract_terms_url": "https://example.com/terms.pdf"}, None),
                (series | {"contract_terms_url": "https://kalshi.com/tbd"}, None),
                (series | {"settlement_sources": [dict(NOAA, name="TBD"), STATION]}, OTHER_HASH),
                (series | {"title": "Another series"}, None), (None, HASH)]

    for kind, markets, series in (("strike", strike_variants, SERIES), ("date", date_variants, DATE_SERIES)):
        inputs = list(product(markets, terms_variants(series)))
        for (left, (left_series, left_hash)), (right, (right_series, right_hash)) in product(inputs, repeat=2):
            # The wrapper calls both orders and asserts the whole Verdicts are equal.
            compare_terms(left, right, left_series, right_series, kind,
                          left_pdf_sha256=left_hash, right_pdf_sha256=right_hash)


# ---- Market schedule: open_time and close_time must be the same UTC instants on both markets.
# Each schedule input class, and whether it may still pair with the other market's timestamp.
TIME_VARIANTS = {
    "same": True, "same_instant_other_offset": True, "one_minute_later": False, "missing": False, "none": False,
    "unparseable": False, "naive": False, "date_only": False, "not_a_string": False,
}


def _time_variant(base, name):
    """Return (present, value) for one schedule input class built from the market's own timestamp."""
    from datetime import datetime, timedelta, timezone
    instant = datetime.fromisoformat(base)
    return {
        "same": (True, base),
        "same_instant_other_offset": (True, instant.astimezone(timezone(timedelta(hours=-5))).isoformat()),
        "one_minute_later": (True, (instant + timedelta(minutes=1)).isoformat()),
        "missing": (False, None),
        "none": (True, None),
        "unparseable": (True, "not-a-timestamp"),
        "naive": (True, instant.replace(tzinfo=None).isoformat()),
        "date_only": (True, instant.date().isoformat()),
        "not_a_string": (True, int(instant.timestamp())),
    }[name]


def _with_time(market, field, name):
    present, value = _time_variant(market[field], name)
    out = dict(market)
    if present:
        out[field] = value
    else:
        out.pop(field)
    return out


@pytest.mark.parametrize("kind", ["strike", "date"])
@pytest.mark.parametrize("open_variant", list(TIME_VARIANTS))
@pytest.mark.parametrize("close_variant", list(TIME_VARIANTS))
def test_g4_schedule_input_table(kind, open_variant, close_variant):
    left, right = (strike(), strike(68)) if kind == "strike" else (deadline(), deadline(20))
    right = _with_time(_with_time(right, "open_time", open_variant), "close_time", close_variant)
    if TIME_VARIANTS[open_variant] and TIME_VARIANTS[close_variant]:
        pair(left, right, kind=kind)
        return
    field, variant = (("open_time", open_variant) if not TIME_VARIANTS[open_variant]
                      else ("close_time", close_variant))
    reason = f"Market {field} instants differ" if variant == "one_minute_later" else f"Missing or invalid {field}"
    for result in (compare_terms(left, right, SERIES, SERIES, kind), compare_terms(right, left, SERIES, SERIES, kind)):
        check(result, REVIEW, "G4")
        assert result.reason == reason


def test_g4_date_pair_differing_only_in_open_time_is_reviewed():
    pair(deadline(), deadline(20), kind="date")
    pair(deadline(), deadline(20, open_time="2026-11-01T15:00:00Z"), REVIEW, "G4", "date")


def test_g4_strike_pair_differing_only_in_close_time_is_reviewed():
    pair(strike(), strike(68))
    pair(strike(), strike(68, close_time="2026-11-12T06:00:01Z"), REVIEW, "G4")


def test_g4_identical_schedules_leave_other_verdicts_unchanged():
    pair(strike(), strike(68, rules_secondary=""), DIFFERENT, "G2")
    pair(strike(), strike(68, expected_expiration_time="2026-11-12T15:01:00Z"), DIFFERENT, "G4")
    pair(deadline(), deadline(20, strike_type="less_or_equal"), DIFFERENT, "G3", "date")
    for field in ("open_time", "close_time"):
        both_missing = {field: None}
        pair(strike() | both_missing, strike(68) | both_missing, REVIEW, "G4")


# ---- G1: terms URLs and settlement sources must name a real public host and a real source.
@pytest.mark.parametrize("url", [
    "https://n/a", "https://n/a/terms.pdf", "https://tbd/terms.pdf", "https://none/", "https://TBD",
    "https://tbd.com/terms.pdf", "https://none.kalshi.com/terms.pdf",
    "https://example.com/terms.pdf", "https://www.example.org/terms.pdf", "https://example.net/",
    "https://kalshi.example/terms.pdf", "https://kalshi.test/terms.pdf", "https://kalshi.invalid/",
    "https://localhost/terms.pdf", "https://docs.localhost/terms.pdf", "https://kalshi.local/terms.pdf",
    "https://127.0.0.1/terms.pdf", "https://10.0.0.1/terms.pdf", "https://[::1]/terms.pdf",
    "https://[::ffff:127.0.0.1]/terms.pdf", "https://2130706433/terms.pdf", "https://0x7f.1/terms.pdf",
    "https://kalshi/terms.pdf", "https://kalshi.com./terms.pdf", "https://.kalshi.com/terms.pdf",
    "https://kalshi..com/terms.pdf", "https://-kalshi.com/terms.pdf", "https://kalshi-.com/terms.pdf",
    "https://kal%73hi.com/terms.pdf", "https://kalshi.c/terms.pdf", "https://kalshi.c0m/terms.pdf",
    "https://example.io/t", "https://example.co.uk/t", "https://docs.example.kalshi.com/t",
    "https://localhost.localdomain/t", "https://localhost.kalshi.com/t", "https://kalshi.localdomain/t",
    "https://kalshi.com/terms.pdf\u00a0", "https://kalshi.com/te\u200brms.pdf", "https://kalshi.com/terms.pdf\u2003",
    "https://kalshi.com/terms.pdf\ufeff", "https://kalshi.com/terms.pdf\x7f", "https://kalshi.com/terms.pdf\x85",
    "https://kälshi.com/terms.pdf", "https://" + "a" * 64 + ".com/terms.pdf",
])
def test_g1_terms_url_needs_a_real_dotted_host(url):
    series = SERIES | {"contract_terms_url": url}
    check(compare_terms(strike(), strike(68), series, series, "strike"), REVIEW, "G1")
    # Two matching PDF hashes are evidence on their own; the URL is not consulted then.
    check(compare_terms(strike(), strike(68), series, series, "strike",
                        left_pdf_sha256=HASH, right_pdf_sha256=HASH), SAME)


@pytest.mark.parametrize("url", [
    "https://kalshi.com/terms.pdf", "https://www.kalshi.com/terms.pdf", "https://KALSHI.COM/terms.pdf",
    "https://kalshi-public-docs.s3.amazonaws.com/terms.pdf", "https://xn--bcher-kva.de/terms.pdf",
    "https://kalshi.com:443/terms.pdf", "https://" + "a" * 63 + ".com/terms.pdf",
])
def test_g1_terms_url_accepts_real_hosts(url):
    series = SERIES | {"contract_terms_url": url}
    check(compare_terms(strike(), strike(68), series, series, "strike"), SAME)


@pytest.mark.parametrize("name", ["N/A", "n/a", "NA", "n.a.", "TBD", "tbd", "TBA", "none", "None", "NULL",
                                  "Unknown", "", "   ", "-", "?", "To be determined", "Not applicable"])
def test_g1_placeholder_source_names_are_reviewed(name):
    series = SERIES | {"settlement_sources": [dict(NOAA, name=name), STATION]}
    check(compare_terms(strike(), strike(68), series, series, "strike"), REVIEW, "G1")
    check(compare_terms(strike(), strike(68), SERIES, series, "strike"), REVIEW, "G1")


@pytest.mark.parametrize("url", ["N/A", "TBD", "none", "https://n/a", "https://tbd/", "http://www.weather.gov/",
                                 "https://example.com/", "https://weather.example/", "https://localhost/",
                                 "https://127.0.0.1/", "https://[::1]/", "https://someone@www.weather.gov/",
                                 None, 123])
def test_g1_settlement_source_urls_get_the_terms_url_check(url):
    series = SERIES | {"settlement_sources": [dict(NOAA, url=url), STATION]}
    check(compare_terms(strike(), strike(68), series, series, "strike"), REVIEW, "G1")
    check(compare_terms(strike(), strike(68), series, SERIES, "strike"), REVIEW, "G1")


# ---- G2: a custom strike that spells the ladder strike cannot prove two rungs differ.
@pytest.mark.parametrize(("left", "right", "status"), [
    (strike(66, custom_strike={"High": "66"}), strike(68, custom_strike={"High": "68"}), REVIEW),
    (strike(68, custom_strike={"High": "68.0"}), strike(68, custom_strike={"High": "68"}), REVIEW),
    (strike(68, custom_strike={"High": "68"}), strike(68, custom_strike={"Low": "68"}), DIFFERENT),
    (strike(100000, custom_strike={"BTC": "100000"}), strike(3000, custom_strike={"ETH": "3000"}), DIFFERENT),
    (strike(68, custom_strike={"High": "68"}), strike(68, custom_strike={"High": "68"}), SAME),
    (strike(68, custom_strike={}), strike(68, custom_strike={"High": "68"}), REVIEW),
    (strike(68), strike(68, custom_strike={"High": "68"}), REVIEW),
])
def test_g2_custom_strike_ladder_values_are_reviewed(left, right, status):
    pair(left, right, status, None if status == SAME else "G2")
    pair(right, left, status, None if status == SAME else "G2")


@pytest.mark.parametrize("custom", [{"High": "68", "Low": "68"}, {"High": "68", "Other": "68.0"},
                                    {"": "68"}, {"   ": "68"}, {None: "68"}, {68: "68"}])
def test_g2_identical_malformed_custom_strikes_are_still_reviewed(custom):
    pair(strike(68, custom_strike=custom), strike(68, custom_strike=dict(custom)), REVIEW, "G2")


# ---- G5: anything but a readable mapping in a market or series position is reviewed, never raised.
class RegisteredWithoutGet:
    """Passes isinstance(x, Mapping) through Mapping.register but has no get()."""


Mapping.register(RegisteredWithoutGet)


class GetRaisesDict(dict):
    """Holds the real row, but every get() fails."""

    def get(self, key, default=None):
        raise RuntimeError("unreadable row")


class IterRaisesList(list):
    def __iter__(self):
        raise RuntimeError("unreadable list")


class CasefoldRaisesStr(str):
    def casefold(self):
        raise RuntimeError("unreadable text")


@pytest.mark.parametrize("position", range(4))
@pytest.mark.parametrize("bad", [None, [], ["ticker"], "KXHIGHNY", 0, 1.5, True, ("ticker", "x"), set(), object(),
                                 RegisteredWithoutGet, GetRaisesDict])
@pytest.mark.parametrize("kind", ["strike", "date"])
def test_g5_non_mapping_rows_are_reviewed(position, bad, kind):
    rows = [strike(), strike(68), SERIES, SERIES] if kind == "strike" else [deadline(), deadline(20), SERIES, SERIES]
    # A class stands for a broken mapping built from the real row; anything else replaces the row.
    rows[position] = bad(rows[position]) if bad is GetRaisesDict else bad() if isinstance(bad, type) else bad
    for result in (compare_terms(*rows, kind),
                   compare_terms(*rows, kind, left_pdf_sha256=HASH, right_pdf_sha256=OTHER_HASH)):
        check(result, REVIEW, "G5")
        assert result.reason == ("A market or series row cannot be read" if isinstance(bad, type)
                                 else "A market or series row is missing or not a mapping")


@pytest.mark.parametrize("kind", ["strike", "date"])
def test_g5_unreadable_nested_values_are_reviewed(kind):
    left, right = (strike(), strike(68)) if kind == "strike" else (deadline(), deadline(20))
    pair(left, right, kind=kind)
    sources = SERIES | {"settlement_sources": IterRaisesList(SERIES["settlement_sources"])}
    check(compare_terms(left, right, sources, SERIES, kind), REVIEW, "G5")
    check(compare_terms(left, right | {"title": CasefoldRaisesStr(right["title"])}, SERIES, SERIES, kind),
          REVIEW, "G5")


# ---- G2: a supplied text that already holds a slot token is reviewed.
@pytest.mark.parametrize("field", ["title", "subtitle", "yes_sub_title", "no_sub_title", "rules_primary",
                                   "rules_secondary"])
@pytest.mark.parametrize("token", ["<strike>", "<date>", "<STRIKE>", "<Date>"])
@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("kind", ["strike", "date"])
def test_g2_mask_token_collision_is_reviewed(field, token, side, kind):
    left, right = (strike(), strike(68)) if kind == "strike" else (deadline(), deadline(20))
    target = left if side == "left" else right
    target[field] = f"{target[field] or ''} {token}".strip()
    result = compare_terms(left, right, SERIES, SERIES, kind)
    check(result, REVIEW, "G2")
    # The rule parser also rejects a stray token, so the reason pins which guard caught it.
    assert f"The {field} contains a reserved slot token" == result.reason


def test_g2_title_mask_collision_cannot_make_titles_agree():
    left = strike(title="Highest temperature in New York above <strike> or 66 degrees?")
    right = strike(68, title="Highest temperature in New York above 68 or <strike> degrees?")
    pair(left, right, REVIEW, "G2")


# ---- Mutant killers for slot grounding: exactly one copy of the strike in each text.
def test_g4_title_with_the_strike_twice_is_reviewed():
    left = strike(title="Highest temperature in New York above 66 or 66 degrees?")
    right = strike(68, title="Highest temperature in New York above 68 or 66 degrees?")
    pair(left, right, REVIEW, "G4")
    pair(right, left, REVIEW, "G4")


@pytest.mark.parametrize("field", ["subtitle", "yes_sub_title", "no_sub_title"])
def test_g4_label_with_the_strike_twice_is_reviewed(field):
    pair(strike(**{field: "Above 66 or 66"}), strike(68, **{field: "Above 68 or 66"}), REVIEW, "G4")
    pair(strike(68, **{field: "Above 68 or 66"}), strike(**{field: "Above 66 or 66"}), REVIEW, "G4")
    good = ("At most 66", "At most 68") if field == "no_sub_title" else ("Above 66", "Above 68")
    pair(strike(**{field: good[0]}), strike(68, **{field: good[1]}))


def test_g2_rule_with_the_strike_twice_is_reviewed():
    def row(n):
        return strike(n, f"If the S&P 500 index is above {n} points, the market resolves to Yes.")

    pair(row(600), row(700))
    pair(row(500), row(700), REVIEW, "G2")
    pair(row(700), row(500), REVIEW, "G2")


def test_number_tokens_after_a_hyphen_are_not_slots():
    def nasdaq(n):
        return strike(n, f"If the Nasdaq-100 index is above {n} points, the market resolves to Yes.",
                      yes_sub_title=f"Above {n}")

    # "100" inside "Nasdaq-100" is part of a name: the title does not name the strike of 100.
    pair(nasdaq(100), nasdaq(200))
    # A negative strike grounds once in the rule and once in its label.
    pair(strike("-3.5", functional_strike="-3.5", yes_sub_title="Above -3.5"),
         strike("-2.5", functional_strike="-2.5", yes_sub_title="Above -2.5"))


# ---- Round 4: counterexamples from the off-family review, verbatim, then with event identity added.
IDENTITY = {"event_ticker": "KXEVENT-26", "series_ticker": "KXEVENT"}
IDENTITY_SERIES = {"ticker": "KXEVENT",
                   "title": "Event series: what month CPI inflation rate; Federal Reserve announce rate cut"}

FED_SERIES = {
    "settlement_sources": [{"name": "Federal Reserve", "url": "https://www.federalreserve.gov/monetarypolicy"}],
    "contract_terms_url": "https://kalshi-public-docs.s3.amazonaws.com/contract_terms/FED.pdf",
}


def fed_cut(month, day, *, cut, floor, cap):
    """Review finding 1: a rate-cut date ladder whose rungs also carry different strike fields."""
    date_text = f"{month} {day}, 2026"
    number = {"May": 5, "June": 6}[month]
    return {
        "title": f"Will the Federal Reserve announce a rate cut before {date_text}?", "subtitle": None,
        "yes_sub_title": f"Before {date_text}",
        "rules_primary": f"If the Federal Reserve announces a rate cut before {date_text}, the market resolves to Yes.",
        "rules_secondary": "", "strike_type": "less", "market_type": "binary",
        "functional_strike": cut, "custom_strike": {"cut_bps": cut} if cut is not None else None,
        "floor_strike": floor, "cap_strike": cap,
        "open_time": "2026-01-01T00:00:00Z", "close_time": "2026-04-30T23:59:00Z",
        "expected_expiration_time": f"2026-{number:02}-0{day}T04:00:00Z",
        "latest_expiration_time": f"2026-{number:02}-15T04:00:00Z",
        "can_close_early": True, "early_close_condition": "This market closes early if the event occurs.",
    }


def test_review_finding_1_date_pairs_hold_every_strike_field_equal():
    left, right = fed_cut("May", 1, cut="25", floor=25, cap=50), fed_cut("June", 1, cut="50", floor=50, cap=100)
    check(compare_terms(left, right, FED_SERIES, FED_SERIES, "date"), REVIEW, "G1")
    series = FED_SERIES | IDENTITY_SERIES
    left, right = left | IDENTITY, right | IDENTITY
    result = compare_terms(left, right, series, series, "date")
    check(result, REVIEW, "G2")
    assert result.reason == "Date markets carry differing strike fields"
    # The same ladder with no strike fields, or identical ones, is a pair of rungs.
    clean = {"functional_strike": None, "custom_strike": None, "floor_strike": None, "cap_strike": None}
    check(compare_terms(left | clean, right | clean, series, series, "date"), SAME)
    for team in ({"Team": "Detroit Lions"}, {"Asset": "BTC"}):
        check(compare_terms(left | clean | {"custom_strike": team}, right | clean | {"custom_strike": team},
                            series, series, "date"), SAME)
    for field, other in (("functional_strike", "50"), ("custom_strike", {"Team": "Detroit Pistons"}),
                         ("floor_strike", 50), ("cap_strike", 100), ("custom_strike", {"Asset": "ETH"})):
        check(compare_terms(left | clean, right | clean | {field: other}, series, series, "date"), REVIEW, "G2")


CPI_SERIES = {
    "settlement_sources": [{"name": "Bureau of Labor Statistics", "url": "https://www.bls.gov/cpi"}],
    "contract_terms_url": "https://kalshi-public-docs.s3.amazonaws.com/contract_terms/CPI.pdf",
}


def cpi(n, **changes):
    """Review finding 2: a CPI threshold market; the horizon lives in the title or subtitle."""
    return {
        "title": f"What will the {n} month CPI inflation rate be?", "subtitle": None, "yes_sub_title": f"Above {n}%",
        "rules_primary": f"If the CPI inflation rate is above {n}%, the market resolves to Yes.",
        "rules_secondary": "", "strike_type": "greater", "market_type": "binary",
        "functional_strike": str(n), "custom_strike": None, "floor_strike": n, "cap_strike": None,
        "open_time": "2026-01-01T00:00:00Z", "close_time": "2026-04-10T12:29:00Z",
        "expected_expiration_time": "2026-04-10T12:30:00Z", "latest_expiration_time": "2026-04-17T12:30:00Z",
        "can_close_early": False, "early_close_condition": "", **changes,
    }


@pytest.mark.parametrize(("left_changes", "right_changes"), [
    ({}, {}),                                                                       # variant 2A: horizon in title
    # Round 12: titles inside the vocabulary and no subtitle, so only the strike-title rule can refuse them.
    ({"title": "Will the CPI inflation rate be 3?"}, {"title": "Will the CPI inflation rate be 6?"}),  # variant 2B
])
def test_review_finding_2_strike_titles_are_never_masked(left_changes, right_changes):
    left, right = cpi(3, **left_changes), cpi(6, **right_changes)
    check(compare_terms(left, right, CPI_SERIES, CPI_SERIES, "strike"), REVIEW, "G1")
    series = CPI_SERIES | IDENTITY_SERIES
    check(compare_terms(left | IDENTITY, right | IDENTITY, series, series, "strike"), REVIEW, "G4")


@pytest.mark.parametrize(("field", "left_label", "right_label"), [
    ("subtitle", "Over 3 years", "Over 6 years"),
    ("subtitle", "Excluding top 3 days", "Excluding top 6 days"),
    ("subtitle", "At 3:30 EST", "At 6:30 EST"),
    ("subtitle", "On 3/15/2026", "On 6/15/2026"),
    ("yes_sub_title", "Below 3%", "Below 6%"),                  # contradicts the "above" rule
    ("yes_sub_title", "Above 3 degrees", "Above 6 degrees"),    # a unit the CPI metric never uses
    ("yes_sub_title", "Above 3% over 12 months", "Above 6% over 12 months"),
    ("yes_sub_title", "Above 3%", "Above 3%"),                  # the right label names the wrong rung
    ("no_sub_title", "Above 3% in 3 months", "Above 6% in 6 months"),
    ("no_sub_title", "Lions", "Pistons"),
])
def test_strike_labels_hold_only_their_own_slot_in_an_allowlisted_template(field, left_label, right_label):
    series = CPI_SERIES | IDENTITY_SERIES
    title = {"title": "What will the CPI inflation rate be?"}
    left, right = cpi(3, **title) | IDENTITY, cpi(6, **title) | IDENTITY
    check(compare_terms(left, right, series, series, "strike"), SAME)
    check(compare_terms(left | {field: left_label}, right | {field: right_label}, series, series, "strike"),
          REVIEW, "G4")


@pytest.mark.parametrize(("field", "label"), [
    # Round 12: a % rule needs the % in its label, so "Above {n}" and "{n} or below" now review.
    *product(["subtitle", "yes_sub_title"], ["Above {n}%", "More than {n}%", "  MORE  THAN {n}% ",
                                             "\uff21\uff42\uff4f\uff56\uff45 {n}%"]),  # fullwidth: NFKC first
    # The No side states the opposite of the rule's "above".
    *product(["no_sub_title"], ["At most {n}%", "{n}% or below"]),
])
def test_strike_labels_in_an_allowlisted_template_still_pair(field, label):
    series = CPI_SERIES | IDENTITY_SERIES
    title = {"title": "What will the CPI inflation rate be?", "yes_sub_title": None}
    left = cpi(3, **title) | IDENTITY | {field: label.format(n=3)}
    right = cpi(6, **title) | IDENTITY | {field: label.format(n=6)}
    check(compare_terms(left, right, series, series, "strike"), SAME)


def test_strike_title_may_not_name_either_strike():
    series = CPI_SERIES | IDENTITY_SERIES
    # Round 12: in-vocabulary titles, so only the strike-title rule refuses them.
    for title in ("Will the CPI inflation rate be 3?", "Will the CPI inflation rate be 6?",
                  "CPI inflation rate 3 or 6?"):
        left, right = cpi(3, title=title) | IDENTITY, cpi(6, title=title) | IDENTITY
        check(compare_terms(left, right, series, series, "strike"), REVIEW, "G4")
    # Round 11: a title may name only its own date numbers, so "CPI over 12 months?" now reviews too.
    for title in ("CPI over 12 months?", "CPI inflation rate in 2025?"):
        left, right = cpi(3, title=title) | IDENTITY, cpi(6, title=title) | IDENTITY
        check(compare_terms(left, right, series, series, "strike"), REVIEW, "G4")
    title = "CPI inflation rate in April?"
    left, right = cpi(3, title=title) | IDENTITY, cpi(6, title=title) | IDENTITY
    check(compare_terms(left, right, series, series, "strike"), SAME)


@pytest.mark.parametrize(("field", "left_label", "right_label"), [
    ("subtitle", "After 2026-11-12", "After 2026-11-20"),         # contradicts the "before" rule
    ("yes_sub_title", "Before 2026-11-12 at 3pm", "Before 2026-11-20 at 3pm"),
    ("yes_sub_title", "Before 2026-11-13", "Before 2026-11-21"),  # not this market's own date
    ("no_sub_title", "Lions do not win a home game before 2026-11-12",
     "Pistons do not win a home game before 2026-11-20"),
    ("no_sub_title", "Lions", "Pistons"),
    ("yes_sub_title", "Before May", "Before June"),
])
def test_date_labels_hold_only_their_own_date_in_the_rule_phrase(field, left_label, right_label):
    good = "On or after" if field == "no_sub_title" else "Before"  # the No side negates "before"
    pair(deadline() | {field: f"{good} 2026-11-12"}, deadline(20) | {field: f"{good} 2026-11-20"}, kind="date")
    pair(deadline() | {field: left_label}, deadline(20) | {field: right_label}, REVIEW, "G4", "date")


def detroit(day_text, number, **changes):
    """Review finding 3: two series that share wording but not identity, with stub terms metadata."""
    return {
        "title": f"Will Detroit win a home game before {day_text}?", "subtitle": None,
        "yes_sub_title": f"Before {day_text}", "no_sub_title": f"Lions do not win a home game before {day_text}",
        "rules_primary": f"If Detroit wins a home game before {day_text}, the market resolves to Yes.",
        "rules_secondary": "Use the league's official results.", "strike_type": "less", "market_type": "binary",
        "functional_strike": None, "custom_strike": None, "floor_strike": None, "cap_strike": None,
        "open_time": "2026-01-01T00:00:00Z", "close_time": "2026-04-30T23:59:00Z",
        "expected_expiration_time": f"2026-{number:02}-01T04:00:00Z",
        "latest_expiration_time": f"2026-{number:02}-15T04:00:00Z",
        "can_close_early": True, "early_close_condition": "TBD", **changes,
    }


def test_review_finding_3_stub_metadata_is_reviewed():
    lions = {"ticker": "KXDETLIONS", "title": "Detroit Lions Home Game Win",
             "settlement_sources": [{"name": "ESPN", "url": "https://www.espn.com"}],
             "contract_terms_url": "https://kalshi.com/tbd"}
    pistons = lions | {"ticker": "KXDETPISTONS", "title": "Detroit Pistons Home Game Win"}
    left = detroit("May 1, 2026", 5, no_sub_title=None)
    right = detroit("June 1, 2026", 6, no_sub_title=None)
    check(compare_terms(left, right, lions, pistons, "date"), REVIEW, "G1")
    # Each stub alone is enough, once the rest of the pair is a clean ladder of one event.
    good = lions | {"contract_terms_url": "https://kalshi.com/terms/KXDETLIONS.pdf"}
    ids = {"event_ticker": "KXDETLIONS-26", "series_ticker": "KXDETLIONS"}
    clean_close = {"early_close_condition": "This market closes early if the event occurs."}
    left, right = left | ids | clean_close, right | ids | clean_close
    check(compare_terms(left, right, good, good, "date"), SAME)
    check(compare_terms(left, right, good, pistons | {"contract_terms_url": good["contract_terms_url"]}, "date"),
          REVIEW, "G1")
    check(compare_terms(left, right, good, good | {"title": "Detroit Pistons Home Win"}, "date"), REVIEW, "G1")
    for url in ("https://kalshi.com/tbd", "https://kalshi.com", "https://kalshi.com/"):
        stub = good | {"contract_terms_url": url}
        check(compare_terms(left, right, stub, stub, "date"), REVIEW, "G1")
    tbd = {"early_close_condition": "TBD"}
    check(compare_terms(left | tbd, right | tbd, good, good, "date"), REVIEW, "G4")
    check(compare_terms(left | {"no_sub_title": "Lions do not win a home game before May 1, 2026"},
                        right | {"no_sub_title": "Pistons do not win a home game before June 1, 2026"},
                        good, good, "date"), REVIEW, "G4")


@pytest.mark.parametrize(("changes", "both_sides"), [
    ({"event_ticker": None}, REVIEW), ({"event_ticker": ""}, REVIEW), ({"event_ticker": 7}, REVIEW),
    ({"event_ticker": "KXHIGHNY-26NOV12"}, SAME),       # one other event, shared by both rungs
    ({"series_ticker": None}, REVIEW), ({"series_ticker": "  "}, REVIEW),
    ({"series_ticker": "KXHIGHCHI"}, REVIEW),          # both markets disagree with the series rows
])
def test_g1_markets_must_share_one_event_and_series(changes, both_sides):
    pair(strike(), strike(68) | changes, REVIEW, "G1")
    pair(strike() | changes, strike(68) | changes, both_sides, None if both_sides == SAME else "G1")


@pytest.mark.parametrize(("changes", "both_sides"), [
    ({"ticker": None}, REVIEW), ({"ticker": ""}, REVIEW), ({"ticker": "KXHIGHCHI"}, REVIEW),
    ({"title": None}, REVIEW), ({"title": " "}, REVIEW), ({"title": 123}, REVIEW),
    ({"title": "Highest temperature in Chicago Central Park tomorrow"}, SAME),  # free text, held equal
])
def test_g1_series_rows_must_match_each_other_and_the_markets(changes, both_sides):
    check(compare_terms(strike(), strike(68), SERIES, SERIES | changes, "strike"), REVIEW, "G1")
    check(compare_terms(strike(), strike(68), SERIES | changes, SERIES | changes, "strike"),
          both_sides, None if both_sides == SAME else "G1")
    # Case and spacing in the series title are not a difference.
    loud = SERIES | {"title": "  HIGHEST temperature in   Central PARK tomorrow "}
    check(compare_terms(strike(), strike(68), SERIES, loud, "strike"), SAME)


@pytest.mark.parametrize("url", [
    "https://kalshi.com", "https://kalshi.com/", "https://kalshi.com//", "https://kalshi.com/tbd",
    "https://kalshi.com/TBD.pdf", "https://kalshi.com/terms/placeholder", "https://kalshi.com/terms/n/a",
    "https://kalshi.com/n/a.pdf", "https://kalshi.com/none", "https://kalshi.com/todo/terms.pdf",
    "https://kalshi.com/example.pdf", "https://kalshi.com/terms/%74bd.pdf", "https://kalshi.com/terms/-",
    "https://kalshi.com/terms/.pdf", "https://kalshi.com/N%2FA",
])
def test_g1_terms_url_needs_a_document_path(url):
    series = SERIES | {"contract_terms_url": url}
    check(compare_terms(strike(), strike(68), series, series, "strike"), REVIEW, "G1")


def test_g1_settlement_source_may_be_a_site_root():
    root = SERIES | {"settlement_sources": [dict(NOAA, url="https://www.weather.gov"), STATION]}
    check(compare_terms(strike(), strike(68), root, root, "strike"), SAME)


@pytest.mark.parametrize("condition", ["TBD", "N/A", "none", "-", "Unknown", "To be determined"])
@pytest.mark.parametrize("kind", ["strike", "date"])
def test_g4_placeholder_early_close_condition_is_reviewed(condition, kind):
    left, right = (strike(), strike(68)) if kind == "strike" else (deadline(), deadline(20))
    closes = {"can_close_early": True, "early_close_condition": condition}
    pair(left | closes, right | closes, REVIEW, "G4", kind)


def test_review_finding_4_mask_reason_does_not_depend_on_order():
    left, right = {"rules_primary": "<strike>"}, {"title": "<strike>"}
    result = compare_terms(left, right, {}, {}, "strike")
    assert result == ("UNPARSED_NEEDS_REVIEW", "G2", "The title contains a reserved slot token")


def test_review_finding_5_huge_integers_are_unreadable_numbers_not_crashes():
    left, right = strike(66, floor_strike=999), strike(68, floor_strike=10 ** 5000)
    result = compare_terms(left, right, SERIES, SERIES, "strike")
    assert result == ("UNPARSED_NEEDS_REVIEW", "G4", "Strike bounds disagree with the active threshold")
    pair(strike(66, functional_strike=10 ** 5000), strike(68), REVIEW, "G2")


class RaisingEq(str):
    def __eq__(self, other):
        raise RuntimeError("no comparison")

    __hash__ = str.__hash__


class RaisingClass(dict):
    @property
    def __class__(self):
        raise RuntimeError("no class")


@pytest.mark.parametrize("kind", [RaisingEq("strike"), type("Kind", (str,), {})("strike"), b"strike", None, 1])
def test_review_finding_6_pair_kind_must_be_exactly_a_str(kind):
    check(compare_terms(strike(), strike(68), SERIES, SERIES, kind), REVIEW, "G5")


def test_review_finding_6_a_row_whose_class_raises_is_reviewed():
    result = compare_terms(RaisingClass(strike()), strike(68), SERIES, SERIES, "strike")
    assert result == ("UNPARSED_NEEDS_REVIEW", "G5", "A market or series row cannot be read")


@pytest.mark.parametrize("value", [IterRaisesList(["x"]), CasefoldRaisesStr("x"), ("x",), {"a": object()},
                                   {("tuple", "key"): 1}, {1.5: [set()]}])
def test_g5_snapshots_accept_only_plain_values(value):
    for field in ("title", "custom_strike", "subtitle"):
        result = compare_terms(strike(), strike(68) | {field: value}, SERIES, SERIES, "strike")
        assert result == ("UNPARSED_NEEDS_REVIEW", "G5", "A market or series row cannot be read")
    cyclic = []
    cyclic.append(cyclic)
    result = compare_terms(strike(), strike(68) | {"custom_strike": cyclic}, SERIES, SERIES, "strike")
    assert result == ("UNPARSED_NEEDS_REVIEW", "G5", "A market or series row cannot be read")


# ---- Property: random pairs from field pools. The Verdict never depends on order (the wrapper checks
# every call), never raises, and SAME only when every non-ladder field the arbiter reads is the same.
FUZZ_MARKET_POOL = {
    "title": [STRIKE_TITLE, "Other title?", "Highest temperature in Central Park above 66?", None],
    "subtitle": [None, "", "Over 3 years", "Above 66", "Above 68"],
    "yes_sub_title": [None, "Above 66", "Above 68", "Below 66", "Above 66 degrees", "Lions"],
    "no_sub_title": [None, "Above 66", "Above 68", "Pistons"],
    "event_ticker": ["KXHIGHNY-26NOV11", "KXHIGHNY-26NOV12", None],
    "series_ticker": ["KXHIGHNY", "KXHIGHCHI", None],
    "custom_strike": [None, {"High": "66"}, {"High": "68"}, {"Team": "Lions"}],
    "floor_strike": [None, 66, 68, 10 ** 5000],
    "cap_strike": [None, 66, 68],
    "open_time": [OPEN_TIME, "2026-11-01T15:00:00Z", None],
    "close_time": ["2026-11-12T06:00:00Z", "2026-11-12T07:00:00Z"],
    "rules_secondary": ["Use the final daily report.", "", "Record <strike>."],
    "can_close_early": [False, True],
    "early_close_condition": ["", "TBD", "Closes when the final report is published."],
    "strike_type": ["greater", "greater_or_equal", "less"],
    "market_type": ["binary", "scalar"],
    "settlement_bounds_type": [None, "default", "", "inclusive"],
    "price_level_structure": [None, "linear_cent", "deci_cent"],
    "expiration_time": [None, "2026-11-12T16:00:00Z", "2026-11-12T11:00:00-05:00", "2026-11-12T17:00:00Z"],
    "occurrence_datetime": [None, "2026-11-12T15:00:00Z", "not-a-time"],
    "settlement_timer_seconds": [None, 60, 45, True],
}
FUZZ_SERIES_POOL = {
    "ticker": ["KXHIGHNY", "KXHIGHCHI"],
    "title": ["Highest temperature in NYC", "Highest temperature in Chicago"],
    "contract_terms_url": [TERMS_URL, "https://kalshi.com/tbd", "https://kalshi.com/terms/other.pdf"],
    "settlement_sources": [[NOAA, STATION], [NOAA], [dict(NOAA, name="TBD")]],
}
# What may differ between two rungs that settle on the same terms.
STRIKE_LADDER = {"functional_strike", "floor_strike", "cap_strike", "rules_primary", "subtitle", "yes_sub_title",
                 "no_sub_title"}
DATE_LADDER = {"rules_primary", "title", "subtitle", "yes_sub_title", "no_sub_title", "expected_expiration_time",
               "latest_expiration_time"}
READ_FIELDS = ("event_ticker", "series_ticker", "title", "subtitle", "yes_sub_title", "no_sub_title",
               "rules_primary", "rules_secondary", "strike_type", "market_type", "functional_strike",
               "custom_strike", "floor_strike", "cap_strike", "open_time", "close_time",
               "expected_expiration_time", "latest_expiration_time", "can_close_early", "early_close_condition",
               "settlement_bounds_type", "price_level_structure", "settlement_timer_seconds")


def _normal(value):
    return " ".join(value.casefold().split()) if isinstance(value, str) else value


def _mutate(rng, row, pool):
    """Change up to three fields, each to a pool value, the row's own value, or (labels) its own date label."""
    out = dict(row)
    for field in rng.sample(sorted(pool), rng.randint(0, 3)):
        choices = pool[field] + [row.get(field)]
        if field in ("subtitle", "yes_sub_title", "no_sub_title") and row.get("expected_expiration_time"):
            choices.append(f"Before {row['expected_expiration_time'][:10]}")
        out[field] = rng.choice(choices)
    return out


@pytest.mark.parametrize("kind", ["strike", "date"])
def test_fuzz_order_independence_and_same_terms_invariant(kind):
    import random
    rng = random.Random(20261208 + (kind == "date"))
    base = (strike(66), strike(68)) if kind == "strike" else (deadline(12), deadline(20))
    base_series = SERIES if kind == "strike" else DATE_SERIES
    ladder = STRIKE_LADDER if kind == "strike" else DATE_LADDER
    same = 0
    for _ in range(1500):
        left = _mutate(rng, base[0], FUZZ_MARKET_POOL)
        right = left if rng.random() < 0.15 else _mutate(rng, base[1], FUZZ_MARKET_POOL)
        left_series = _mutate(rng, base_series, FUZZ_SERIES_POOL)
        right_series = left_series if rng.random() < 0.6 else _mutate(rng, base_series, FUZZ_SERIES_POOL)
        result = compare_terms(left, right, left_series, right_series, kind)
        if result.status == SAME:
            same += 1
            for field in READ_FIELDS:
                if field not in ladder:
                    assert _normal(left.get(field)) == _normal(right.get(field)), (field, left, right)
            assert {k: _normal(v) for k, v in left_series.items()} == {k: _normal(v) for k, v in right_series.items()}
    assert same > 0


def test_g5_deeply_nested_values_are_reviewed():
    def nest(depth):
        value = "Lions"
        for _ in range(depth):
            value = {"Team": value}
        return value

    shallow, deep = {"custom_strike": nest(3)}, {"custom_strike": nest(20)}
    pair(deadline() | shallow, deadline(20) | shallow, kind="date")
    pair(deadline() | deep, deadline(20) | deep, REVIEW, "G5", "date")


# ---- Round 5.
def test_g4_early_close_flags_that_differ_under_one_condition_are_different_terms():
    condition = "Closes early on release."
    left = strike(3, can_close_early=True, early_close_condition=condition)
    right = strike(6, can_close_early=False, early_close_condition=condition)
    pair(left, right, DIFFERENT, "G4")
    pair(right, left, DIFFERENT, "G4")


def test_g4_identical_label_with_a_number_that_is_not_the_slot_is_reviewed():
    pair(strike(subtitle="Top 10"), strike(68, subtitle="Top 10"), REVIEW, "G4")
    # Round 10: a spelled-out number could stand for any strike, so it reviews too. Round 11: so does any
    # label outside the closed grammar, digit-free words included.
    pair(strike(subtitle="Top ten"), strike(68, subtitle="Top ten"), REVIEW, "G4")
    pair(strike(subtitle="Top seed"), strike(68, subtitle="Top seed"), REVIEW, "G4")
    pair(strike(subtitle="Above 66"), strike(68, subtitle="Above 68"))


VENUE = {"settlement_bounds_type": "default", "price_level_structure": "linear_cent",
         "expiration_time": "2026-11-12T16:00:00Z", "occurrence_datetime": "2026-11-12T15:00:00Z",
         "settlement_timer_seconds": 60}
VENUE_OTHER = {"settlement_bounds_type": "inclusive", "price_level_structure": "deci_cent",
               "expiration_time": "2026-11-12T16:00:01Z", "occurrence_datetime": "2026-11-12T14:00:00Z",
               "settlement_timer_seconds": 45}


@pytest.mark.parametrize("kind", ["strike", "date"])
def test_g4_venue_fields_absent_on_both_or_equal_on_both(kind):
    left, right = (strike(), strike(68)) if kind == "strike" else (deadline(), deadline(20))
    pair(left, right, kind=kind)
    pair(left | VENUE, right | VENUE, kind=kind)
    # The same instants written with another offset are the same times.
    offset = {"expiration_time": "2026-11-12T11:00:00-05:00", "occurrence_datetime": "2026-11-12T10:00:00-05:00"}
    pair(left | VENUE, right | VENUE | offset, kind=kind)


@pytest.mark.parametrize("field", list(VENUE))
@pytest.mark.parametrize("kind", ["strike", "date"])
def test_g4_each_venue_field_alone_decides_review(field, kind):
    left, right = (strike(), strike(68)) if kind == "strike" else (deadline(), deadline(20))
    left, right = left | VENUE, right | VENUE
    missing = [right | {field: None}, {k: v for k, v in right.items() if k != field}]
    for changed in missing:
        result = compare_terms(left, changed, *(2 * [SERIES if kind == "strike" else DATE_SERIES]), kind)
        assert result == (REVIEW, "G4", f"The {field} is missing on one market")
    cases = [right | {field: VENUE_OTHER[field]}]
    if field in ("expiration_time", "occurrence_datetime"):
        cases += [right | {field: VENUE[field].removesuffix("Z")}, right | {field: "soon"}]
    if field == "settlement_timer_seconds":
        cases += [right | {field: "60"}, right | {field: 60.5}]
    for changed in cases:
        result = compare_terms(left, changed, *(2 * [SERIES if kind == "strike" else DATE_SERIES]), kind)
        check(result, REVIEW, "G4")
        assert field in result.reason


@pytest.mark.parametrize("kind", ["strike", "date"])
def test_g4_venue_values_that_cannot_be_compared_are_reviewed(kind):
    left, right = (strike(), strike(68)) if kind == "strike" else (deadline(), deadline(20))
    for both in ({"settlement_bounds_type": ""}, {"settlement_bounds_type": "  "}, {"settlement_bounds_type": 1},
                 {"expiration_time": "soon"}, {"occurrence_datetime": "2026-11-12T15:00:00"},
                 {"settlement_timer_seconds": float("nan")}):
        pair(left | both, right | both, REVIEW, "G4", kind)
    # Identity of type, not just ==: True == 1 in Python, but a flag is not a timer.
    pair(left | {"settlement_timer_seconds": 1}, right | {"settlement_timer_seconds": True}, REVIEW, "G4", kind)


def test_real_markets_row_keeps_the_venue_fields():
    # The five values as the real /markets row in test_chatter_loop.KALSHI_FIXTURE carries them.
    real = {"ticker": "KXNFLGAME-26NOV23CINWAS-WAS", "settlement_bounds_type": "default",
            "price_level_structure": "linear_cent", "expiration_time": "2026-11-26T01:15:00Z",
            "occurrence_datetime": "2026-11-24T04:15:00Z", "settlement_timer_seconds": 60}
    kept = normalize_market(real, "live")
    assert {field: kept[field] for field in VENUE} == {field: real[field] for field in VENUE}


# Round 6: Neon's final review (N1-N4). The pairs below are the review's exact JSON.
def _neon_sec(title_date, expected, latest):
    return {
        "event_ticker": "KXSEC-26", "series_ticker": "KXSEC",
        "title": f"Will the SEC approve a spot bitcoin ETF by {title_date}?", "subtitle": None,
        "yes_sub_title": f"by {title_date}", "no_sub_title": None,
        "rules_primary": f"If the SEC approves a spot bitcoin ETF by {title_date}, the market resolves to yes.",
        "rules_secondary": "", "strike_type": "less_or_equal", "market_type": "binary",
        "functional_strike": None, "custom_strike": None, "floor_strike": None, "cap_strike": None,
        "open_time": "2026-01-01T00:00:00Z", "close_time": "2026-06-01T23:59:00Z",
        "expected_expiration_time": expected, "latest_expiration_time": latest,
        "can_close_early": True, "early_close_condition": "This market will close and expire early if the event occurs.",
    }


NEON_SEC_SERIES = {"ticker": "KXSEC", "title": "SEC to approve spot bitcoin ETF",
                   "settlement_sources": [{"name": "SEC", "url": "https://www.sec.gov/rules"}],
                   "contract_terms_url": "https://kalshi.com/terms/kxsec.pdf"}
NEON_SEC_LEFT = _neon_sec("2026-06-01", "2026-06-01T23:59:00Z", "2026-12-31T23:59:00Z")
NEON_SEC_RIGHT = _neon_sec("2026-06-15", "2026-06-15T23:59:00Z", "2026-06-15T23:59:00Z")
SAME_VERDICT = ("SAME_TERMS", None, None)
BACKSTOP_REASON = "Date backstops sit at different distances from the deadline"


def _sec(left, right):
    return compare_terms(left, right, NEON_SEC_SERIES, NEON_SEC_SERIES, "date")


def test_neon_n1_inverted_date_backstop_is_reviewed():
    assert _sec(NEON_SEC_LEFT, NEON_SEC_RIGHT) == ("UNPARSED_NEEDS_REVIEW", "G4", BACKSTOP_REASON)


def test_neon_n1_same_date_with_different_backstops_is_reviewed():
    left = _neon_sec("2026-06-01", "2026-06-01T23:59:00Z", "2026-06-01T23:59:00Z")
    right = _neon_sec("2026-06-01", "2026-06-01T23:59:00Z", "2026-12-31T23:59:00Z")
    assert _sec(left, right) == ("UNPARSED_NEEDS_REVIEW", "G4", BACKSTOP_REASON)


@pytest.mark.parametrize(("left_latest", "right_latest", "same"), [
    ("2026-06-01T23:59:00Z", "2026-06-15T23:59:00Z", True),     # both at the deadline
    ("2026-06-08T23:59:00Z", "2026-06-22T23:59:00Z", True),     # both a week after
    ("2026-06-08T15:59:00-08:00", "2026-06-22T23:59:00Z", True),  # the same instant written in another zone
    ("2026-06-08T23:59:00Z", "2026-06-22T23:59:01Z", False),    # one second apart
    ("2026-06-15T23:59:00Z", "2026-06-15T23:59:00Z", False),    # a shared backstop: the earlier rung waits longer
    ("2026-12-31T23:59:00Z", "2026-12-31T23:59:00Z", False),
])
def test_date_backstops_must_sit_at_the_same_distance_from_the_deadline(left_latest, right_latest, same):
    left = _neon_sec("2026-06-01", "2026-06-01T23:59:00Z", left_latest)
    right = _neon_sec("2026-06-15", "2026-06-15T23:59:00Z", right_latest)
    expected = ("SAME_TERMS", None, None) if same else ("UNPARSED_NEEDS_REVIEW", "G4", BACKSTOP_REASON)
    assert _sec(left, right) == expected


@pytest.mark.parametrize("latest", [None, "", "soon", "2026-06-15", "2026-06-15T23:59:00", 1781567940, True])
def test_date_backstop_missing_or_unreadable_on_either_side_is_reviewed(latest):
    bad = NEON_SEC_RIGHT | {"latest_expiration_time": latest}
    good = NEON_SEC_LEFT | {"latest_expiration_time": "2026-06-01T23:59:00Z"}
    assert _sec(good, bad)[0] == "UNPARSED_NEEDS_REVIEW"
    assert _sec(good | {"latest_expiration_time": latest}, bad)[0] == "UNPARSED_NEEDS_REVIEW"


def test_strike_pairs_compare_the_latest_expiry_itself():
    pair(strike(), strike(68))
    pair(strike(), strike(68, latest_expiration_time="2026-11-12T16:00:01Z"), DIFFERENT, "G4")
    pair(strike(latest_expiration_time="2026-11-12T17:00:00Z"),
         strike(68, latest_expiration_time="2026-11-12T17:00:00Z"))


NEON_N2_LEFT = NEON_SEC_LEFT | {"latest_expiration_time": "2026-06-01T23:59:00Z",
                                "floor_strike": 0, "custom_strike": {"min_wins": 1}}
NEON_N2_RIGHT = NEON_SEC_RIGHT | {"floor_strike": False, "custom_strike": {"min_wins": True}}


def test_neon_n2_bool_never_equals_int_in_date_strike_fields():
    assert _sec(NEON_N2_LEFT, NEON_N2_RIGHT) == ("UNPARSED_NEEDS_REVIEW", "G2",
                                                 "Date markets carry differing strike fields")
    for field in ("floor_strike", "custom_strike"):
        assert _sec(NEON_N2_LEFT, NEON_N2_LEFT | {k: v for k, v in NEON_N2_RIGHT.items() if k != field})[0] \
            == "UNPARSED_NEEDS_REVIEW"
    assert _sec(NEON_N2_LEFT, NEON_N2_RIGHT | {"floor_strike": 0, "custom_strike": {"min_wins": 1}}) == SAME_VERDICT
    # Neon's literal delta sits on the N1 pair with both latest expiries at 2026-06-15T23:59:00Z.
    literal = NEON_N2_LEFT | {"latest_expiration_time": "2026-06-15T23:59:00Z"}
    assert _sec(literal, NEON_N2_RIGHT) == ("UNPARSED_NEEDS_REVIEW", "G2", "Date markets carry differing strike fields")


@pytest.mark.parametrize(("left", "right", "same"), [
    (0, False, False), (1, True, False), (1, 1.0, False), (0, 0, True), (True, True, True),
    ({"a": 1}, {"a": True}, False), ([1, [0]], [1, [False]], False), ({"a": [{"b": 0}]}, {"a": [{"b": False}]}, False),
    ({"a": [{"b": 0}]}, {"a": [{"b": 0}]}, True), ({1: "x"}, {True: "x"}, False), ({1: "x"}, {1.0: "x"}, False),
    ({"a": 1, "b": 2}, {"b": 2, "a": 1}, True), ([1, 2], [2, 1], False), ([1], [1, 1], False),
    ({"a": 1}, {"a": 1, "b": 1}, False), ("1", 1, False), (None, None, True), (None, 0, False),
])
def test_same_plain_is_type_strict_at_every_depth(left, right, same):
    from valedia_trader.research_loop.arbiter import _same_plain
    assert _same_plain(left, right) is same
    assert _same_plain(right, left) is same


@pytest.mark.parametrize(("left", "right"), [({"step": 1}, {"step": True}), ([0], [False]), (1, 1.0)])
def test_venue_field_equality_is_type_strict_when_nested(left, right):
    one, other = strike(price_level_structure=left), strike(68, price_level_structure=right)
    pair(one, other, REVIEW, "G4")
    assert compare_terms(one, other, SERIES, SERIES, "strike").reason == "Market price_level_structure values differ"
    pair(one, strike(68, price_level_structure=left))


def test_custom_strike_equality_is_type_strict():
    # Same rung written twice: 66 and 66.0 spell one strike, but the stored values are not the same JSON.
    one = strike(custom_strike={"temp": 66})
    pair(one, strike(custom_strike={"temp": 66}))
    pair(one, strike(custom_strike={"temp": 66.0}), REVIEW, "G2")
    assert compare_terms(one, strike(custom_strike={"temp": 66.0}), SERIES, SERIES, "strike").reason \
        == "Custom strike values carry the ladder strike"


def _neon_fed(n, yes_sub_title, no_sub_title):
    return {
        "event_ticker": "KXFED-26JUN", "series_ticker": "KXFED", "title": "Federal funds rate decision",
        "subtitle": None, "yes_sub_title": yes_sub_title, "no_sub_title": no_sub_title,
        "rules_primary": f"If the federal funds rate is above {n}%, the market resolves to yes.",
        "rules_secondary": "", "strike_type": "greater", "market_type": "binary",
        "functional_strike": str(n), "custom_strike": None, "floor_strike": n, "cap_strike": None,
        "open_time": "2026-01-01T00:00:00Z", "close_time": "2026-06-17T18:00:00Z",
        "expected_expiration_time": "2026-06-17T18:00:00Z", "latest_expiration_time": "2026-06-24T18:00:00Z",
        "can_close_early": False, "early_close_condition": "",
    }


NEON_FED_SERIES = {"ticker": "KXFED", "title": "Federal Funds Rate decision",
                   "settlement_sources": [{"name": "Federal Reserve",
                                           "url": "https://www.federalreserve.gov/monetarypolicy"}],
                   "contract_terms_url": "https://kalshi.com/terms/kxfed.pdf"}


def _fed(left, right, left_series=NEON_FED_SERIES, right_series=NEON_FED_SERIES):
    return compare_terms(left, right, left_series, right_series, "strike")


def test_neon_n3_label_unit_and_no_side_contradictions_are_reviewed():
    neon = (_neon_fed(5, "above 5 bps", "above 5%"), _neon_fed(6, "above 6 bps", "above 6%"))
    assert _fed(*neon)[:2] == ("UNPARSED_NEEDS_REVIEW", "G4")
    # Each contradiction alone is enough.
    assert _fed(_neon_fed(5, "above 5 bps", None), _neon_fed(6, "above 6 bps", None))[:2] \
        == ("UNPARSED_NEEDS_REVIEW", "G4")
    assert _fed(_neon_fed(5, "above 5%", "above 5%"), _neon_fed(6, "above 6%", "above 6%"))[:2] \
        == ("UNPARSED_NEEDS_REVIEW", "G4")
    assert _fed(_neon_fed(5, "above 5%", "at most 5%"), _neon_fed(6, "above 6%", "at most 6%")) == SAME_VERDICT


@pytest.mark.parametrize(("label", "same"), [
    ("above {n}%", True), ("above {n}", False), ("above {n} percent", False), ("above {n} bps", False),
    ("above {n} points", False), ("above {n} percentage points", False), ("above ${n}", False),
    ("above {n} degrees", False), ("at least {n}%", False), ("{n}% or more", False), ("below {n}%", False),
])
def test_label_unit_and_comparator_match_the_rule(label, same):
    for field in ("subtitle", "yes_sub_title"):
        left = _neon_fed(5, None, None) | {field: label.format(n=5)}
        right = _neon_fed(6, None, None) | {field: label.format(n=6)}
        assert (_fed(left, right) == SAME_VERDICT) is same, (field, label)


@pytest.mark.parametrize(("label", "same"), [
    # Round 11: the closed grammar keeps "at most" and "or below"; other wordings, "No" and "" review.
    ("at most {n}%", True), ("{n}% or below", True), ("{n} or below", False), ("{n}% or less", False),
    ("no more than {n} percent", False), ("at or below {n}%", False), ("above {n}%", False), ("below {n}%", False),
    ("at least {n}%", False), ("at most {n} bps", False), ("No", False), ("", False),
])
def test_no_side_label_states_the_opposite_comparator_or_no_slot(label, same):
    left, right = _neon_fed(5, None, label.format(n=5)), _neon_fed(6, None, label.format(n=6))
    assert (_fed(left, right) == SAME_VERDICT) is same, label


@pytest.mark.parametrize(("label", "same"), [
    ("On or after {d}", True), ("At or after {d}", True), ("After {d}", False), ("Before {d}", False),
    ("By {d}", False), ("Not before {d}", False),
])
def test_date_no_side_label_states_the_opposite_comparator(label, same):
    left = deadline() | {"no_sub_title": label.format(d="2026-11-12")}
    right = deadline(20) | {"no_sub_title": label.format(d="2026-11-20")}
    if same:
        pair(left, right, kind="date")
    else:
        pair(left, right, REVIEW, "G4", "date")


def test_negation_table_is_an_involution_over_the_directional_comparators():
    from valedia_trader.research_loop.arbiter import _DIRECTIONAL, _NEGATION
    assert set(_NEGATION) == set(_DIRECTIONAL)
    assert all(_NEGATION[_NEGATION[c]] == c and _NEGATION[c] != c for c in _NEGATION)


NEON_N4_MARKET = {"settlement_bounds_type": "TBD", "can_close_early": True, "early_close_condition": "TODO"}
NEON_N4_SERIES = {"settlement_sources": [{"name": "TODO", "url": "https://www.federalreserve.gov/monetarypolicy"}],
                  "contract_terms_url": "https://kalshi.com/n.a"}
NEON_N4_GOOD = (_neon_fed(5, "above 5%", None), _neon_fed(6, "above 6%", None))


def test_neon_n4_placeholder_delta_is_reviewed():
    left, right = (market | NEON_N4_MARKET for market in NEON_N4_GOOD)
    series = NEON_FED_SERIES | NEON_N4_SERIES
    assert _fed(*NEON_N4_GOOD) == SAME_VERDICT
    assert _fed(left, right, series, series)[0] == "UNPARSED_NEEDS_REVIEW"
    # Each override alone is enough.
    for key, value in NEON_N4_MARKET.items():
        extra = {key: value} if key != "early_close_condition" else {"can_close_early": True, key: value}
        assert _fed(*(market | extra for market in NEON_N4_GOOD))[0] == "UNPARSED_NEEDS_REVIEW", key
    for key, value in NEON_N4_SERIES.items():
        series = NEON_FED_SERIES | {key: value}
        assert _fed(*NEON_N4_GOOD, series, series)[0] == "UNPARSED_NEEDS_REVIEW", key


PLACEHOLDER_SPELLINGS = ["TODO", "todo", "To-Do", "TBD", "t.b.d", "T.B.D.", "N/A", "n.a", "NA", "None", "none",
                         "PLACEHOLDER", "Example", "e.x.a.m.p.l.e", "  tbd  ", "n_a"]


@pytest.mark.parametrize("name", PLACEHOLDER_SPELLINGS)
def test_one_placeholder_test_covers_every_field(name):
    good = NEON_N4_GOOD
    early = [market | {"can_close_early": True, "early_close_condition": name} for market in good]
    assert _fed(*early) == ("UNPARSED_NEEDS_REVIEW", "G4", "Missing or placeholder early-close condition")
    bounds = [market | {"settlement_bounds_type": name} for market in good]
    assert _fed(*bounds) == ("UNPARSED_NEEDS_REVIEW", "G4", "Blank, placeholder or invalid settlement_bounds_type")
    series = NEON_FED_SERIES | {"settlement_sources": [{"name": name, "url": "https://www.federalreserve.gov/policy"}]}
    assert _fed(*good, series, series)[:2] == ("UNPARSED_NEEDS_REVIEW", "G1")


@pytest.mark.parametrize("path", ["/n.a", "/t.b.d", "/T.B.D.", "/terms/n.a", "/terms/t.b.d/x.pdf", "/TODO",
                                  "/terms/todo.pdf", "/n_a", "/terms/N.A.pdf", "/to-do", "/terms/tbd-26.pdf",
                                  "/terms/test.pdf",
                                  # "n.a" then a separator reads as a leading placeholder: a false review, accepted.
                                  "/terms/n.a.t.o"])
def test_terms_url_placeholder_segments_refuse_after_dropping_punctuation(path):
    series = NEON_FED_SERIES | {"contract_terms_url": f"https://kalshi.com{path}"}
    assert _fed(*NEON_N4_GOOD, series, series)[:2] == ("UNPARSED_NEEDS_REVIEW", "G1")


@pytest.mark.parametrize("path", ["/terms/kxfed.pdf", "/terms/nato.pdf", "/terms/nato-2026.pdf", "/terms/v1.2/kxfed",
                                  "/terms/testing.pdf"])
def test_terms_url_real_segments_still_pass(path):
    series = NEON_FED_SERIES | {"contract_terms_url": f"https://kalshi.com{path}"}
    assert _fed(*NEON_N4_GOOD, series, series) == SAME_VERDICT


@pytest.mark.parametrize("bounds", ["inclusive", "Exclusive", "upper_inclusive"])
def test_real_settlement_bounds_type_still_pairs(bounds):
    assert _fed(*(market | {"settlement_bounds_type": bounds} for market in NEON_N4_GOOD)) == SAME_VERDICT


@pytest.mark.parametrize(("rule_unit", "label", "same"), [
    (" percent", "above {n}%", True), (" percent", "above {n} percent", False), (" percent", "above {n}", False),
    (" percent", "above {n} bps", False), (" percent", "above {n} percentage points", False),
    (" bps", "above {n} bps", True), (" bps", "above {n}%", False),
    ("", "above {n}", True), ("", "above {n}%", False),  # a unitless rule leaves the label's unit unstated
])
def test_label_unit_matches_the_rule_unit_however_the_rule_spells_it(rule_unit, label, same):
    def market(n):
        rule = f"If the federal funds rate is above {n}{rule_unit}, the market resolves to yes."
        return _neon_fed(n, label.format(n=n), None) | {"rules_primary": rule}
    assert (_fed(market(5), market(6)) == SAME_VERDICT) is same


# Round 7: the verifier's three notes.
def test_date_pair_with_equal_backstop_distance_but_different_clock_is_reviewed():
    left = deadline(12)  # expected 2026-11-12T23:00Z, latest 23:59Z
    right = deadline(20, expected_expiration_time="2026-11-20T22:00:00Z",
                     latest_expiration_time="2026-11-20T22:59:00Z")
    assert compare_terms(left, right, DATE_SERIES, DATE_SERIES, "date") == (
        "UNPARSED_NEEDS_REVIEW", "G4", "Expected UTC deadline clock times differ")
    pair(left, deadline(20), kind="date")


IDENTITY_PLACEHOLDER = ("UNPARSED_NEEDS_REVIEW", "G1", "Missing or placeholder event, series or series title identity")


@pytest.mark.parametrize("value", ["N/A", "TBD", "t.b.d", "todo", "None", "PLACEHOLDER", "n_a", " na "])
@pytest.mark.parametrize("field", ["event_ticker", "series_ticker", "series ticker", "series title", "all four"])
def test_placeholder_identity_on_both_sides_is_reviewed(field, value):
    market_changes, series_changes = {}, {}
    if field in ("event_ticker", "all four"):
        market_changes["event_ticker"] = value
    if field in ("series_ticker", "all four"):
        market_changes["series_ticker"] = value
    if field in ("series ticker", "all four"):
        series_changes["ticker"] = value
    if field in ("series title", "all four"):
        series_changes["title"] = value
    left, right = strike(**market_changes), strike(68, **market_changes)
    series = SERIES | series_changes
    assert compare_terms(left, right, series, series, "strike") == IDENTITY_PLACEHOLDER
    # The market's series_ticker and the series ticker agree, so only the placeholder test can refuse them.
    if field in ("series_ticker", "series ticker"):
        left, right = strike(series_ticker=value), strike(68, series_ticker=value)
        series = SERIES | {"ticker": value}
        assert compare_terms(left, right, series, series, "strike") == IDENTITY_PLACEHOLDER


def test_real_identity_values_near_placeholders_still_pair():
    for event, ticker, title in (("KXNATO-26", "KXNATO", "NATO summit"), ("KXTODAY-26", "KXTODAY", "Today"),
                                 ("KXTEST2026-26", "KXTEST2026", "Testing Fed"), ("KXFED-26", "KXFED", "Test-26 Fed"),
                                 ("KXFED-26", "KXFED", "Fed rate, São Paulo edition")):
        left, right = strike(event_ticker=event, series_ticker=ticker), strike(68, event_ticker=event,
                                                                               series_ticker=ticker)
        # Round 11: the market title's words must come from the series title, so the series title carries them.
        series = SERIES | {"ticker": ticker, "title": f"{title}: highest temperature in Central Park tomorrow"}
        check(compare_terms(left, right, series, series, "strike"),
              REVIEW if not title.isascii() else SAME, "G1" if not title.isascii() else None)


class LowerFakesStr(str):
    """A str subclass whose lower() makes any two hashes look equal."""

    def lower(self):
        return "0" * 64


@pytest.mark.parametrize("hostile", ["left", "right", "both"])
def test_str_subclass_pdf_hash_is_reviewed(hostile):
    left_hash, right_hash = "a" * 64, "b" * 64
    if hostile in ("left", "both"):
        left_hash = LowerFakesStr(left_hash)
    if hostile in ("right", "both"):
        right_hash = LowerFakesStr(right_hash)
    result = compare_terms(strike(), strike(68), SERIES, SERIES, "strike",
                           left_pdf_sha256=left_hash, right_pdf_sha256=right_hash)
    assert result == ("UNPARSED_NEEDS_REVIEW", "G1", "Invalid supplied PDF SHA-256")
    plain = compare_terms(strike(), strike(68), SERIES, SERIES, "strike",
                          left_pdf_sha256="A" * 64, right_pdf_sha256="a" * 64)
    check(plain, SAME)


# Round 8: the clock check compares the whole time, and placeholder spellings the verifier found.
def test_date_pair_clock_differs_by_minutes_only_is_reviewed():
    left = deadline(12)  # expected 23:00Z, latest 23:59Z
    right = deadline(20, expected_expiration_time="2026-11-20T23:30:00Z", latest_expiration_time="2026-11-21T00:29:00Z")
    assert compare_terms(left, right, DATE_SERIES, DATE_SERIES, "date") == (
        "UNPARSED_NEEDS_REVIEW", "G4", "Expected UTC deadline clock times differ")
    assert compare_terms(right, left, DATE_SERIES, DATE_SERIES, "date") == (
        "UNPARSED_NEEDS_REVIEW", "G4", "Expected UTC deadline clock times differ")


VERIFIER_PLACEHOLDERS = ["Ｎ/Ａ", "Н/А", "N/A-26", "TBD-26", "0", "x", "xxx", "test", "sample", "dummy", "undefined",
                         "pending"]
NON_ASCII_TICKER = ("UNPARSED_NEEDS_REVIEW", "G1", "A ticker is not printable ASCII")


def identity_expectation(field, value):
    """Round 10: tickers face the ASCII allowlist before the placeholder test. Round 11: series titles too."""
    from valedia_trader.research_loop.arbiter import _ascii_name
    if _ascii_name(value) is None:
        return NON_ASCII_SERIES_TITLE if field == "series title" else NON_ASCII_TICKER
    return IDENTITY_PLACEHOLDER


@pytest.mark.parametrize("value", VERIFIER_PLACEHOLDERS)
@pytest.mark.parametrize("field", ["event_ticker", "series_ticker", "series ticker", "series title"])
def test_verifier_placeholder_spellings_are_reviewed_per_identity_field(field, value):
    if field == "event_ticker":
        left, right, series = strike(event_ticker=value), strike(68, event_ticker=value), SERIES
    elif field == "series title":
        left, right, series = strike(), strike(68), SERIES | {"title": value}
    else:  # the two series tickers agree, so only the placeholder or ASCII test can refuse them
        left, right = strike(series_ticker=value), strike(68, series_ticker=value)
        series = SERIES | {"ticker": value}
    # Round 10: the Cyrillic look-alike title now maps to N/A and reviews as a placeholder.
    assert compare_terms(left, right, series, series, "strike") == identity_expectation(field, value)


@pytest.mark.parametrize("value", VERIFIER_PLACEHOLDERS)
def test_verifier_placeholder_spellings_are_placeholders_in_every_other_field(value):
    from valedia_trader.research_loop.arbiter import _placeholder_name
    assert _placeholder_name(value)  # round 10: the Cyrillic look-alike maps to N/A
    # Round 9: the Cyrillic look-alike is not a listed placeholder, but its non-ASCII letters refuse it here too.
    assert_refused_in_every_name_field(value)


@pytest.mark.parametrize(("value", "placeholder"), [
    ("Ｎ/Ａ", True), ("ＴＢＤ", True), ("N/A-26", True), ("TBD-26", True), ("n.a.-26", True), ("TODO: fill in", True),
    ("None of these", True), ("Test", True), ("Test-26", False), ("Testing", False), ("Pending review", False),
    ("x-ray", False), ("0-0", False), ("KXNATO-26", False), ("NATO", False), ("Nantucket", False), ("TBDX", False),
    ("Kxtest2026", False), ("N", False), ("", True), ("   ", True),
])
def test_placeholder_name_whole_and_leading_word_rules(value, placeholder):
    from valedia_trader.research_loop.arbiter import _placeholder_name
    assert _placeholder_name(value) is placeholder


@pytest.mark.parametrize("ticker", ["KXFЕD", "KXFED-26Ä", "KXΦED"])
def test_ticker_with_a_non_ascii_letter_is_reviewed(ticker):
    left, right = strike(series_ticker=ticker), strike(68, series_ticker=ticker)
    series = SERIES | {"ticker": ticker}
    assert compare_terms(left, right, series, series, "strike") == NON_ASCII_TICKER
    event = strike(event_ticker=ticker), strike(68, event_ticker=ticker)
    assert compare_terms(*event, SERIES, SERIES, "strike") == NON_ASCII_TICKER


# Round 9: symbols around placeholders, look-alike letters outside tickers, two test gaps, documented false reviews.
def assert_refused_in_every_name_field(value):
    from valedia_trader.research_loop.arbiter import _ascii_name
    good = NEON_N4_GOOD
    ascii_text = _ascii_name(value) is not None
    bounds = [market | {"settlement_bounds_type": value} for market in good]
    assert _fed(*bounds) == (("UNPARSED_NEEDS_REVIEW", "G4", "Blank, placeholder or invalid settlement_bounds_type")
                             if ascii_text else
                             ("UNPARSED_NEEDS_REVIEW", "G1", "The settlement_bounds_type is not printable ASCII"))
    early = [market | {"can_close_early": True, "early_close_condition": value} for market in good]
    assert _fed(*early) == (("UNPARSED_NEEDS_REVIEW", "G4", "Missing or placeholder early-close condition")
                            if ascii_text else
                            ("UNPARSED_NEEDS_REVIEW", "G1", "The early-close condition is not printable ASCII"))
    series = NEON_FED_SERIES | {"settlement_sources": [{"name": value, "url": "https://www.federalreserve.gov/policy"}]}
    assert _fed(*good, series, series) == ("UNPARSED_NEEDS_REVIEW", "G1", "Missing or unrecognized settlement sources")
    for path in (f"/terms/{value}", f"/terms/{value}/kxfed.pdf", f"/{value}.pdf"):
        series = NEON_FED_SERIES | {"contract_terms_url": f"https://kalshi.com{path}"}
        assert _fed(*good, series, series)[:2] == ("UNPARSED_NEEDS_REVIEW", "G1"), path


SYMBOL_PLACEHOLDERS = ["N/A™", "N/A℡", "Ｎ/Ａ", "𝐍/𝐀", "TBD-26", "™N/A", "N/A®", "TBD℠-26"]


@pytest.mark.parametrize("value", SYMBOL_PLACEHOLDERS)
def test_symbols_around_a_placeholder_still_make_it_a_placeholder(value):
    from valedia_trader.research_loop.arbiter import _placeholder_name
    assert _placeholder_name(value)
    assert_refused_in_every_name_field(value)


@pytest.mark.parametrize("value", SYMBOL_PLACEHOLDERS)
@pytest.mark.parametrize("field", ["event_ticker", "series_ticker", "series ticker", "series title"])
def test_symbols_around_a_placeholder_in_identity_fields_are_reviewed(field, value):
    if field == "event_ticker":
        left, right, series = strike(event_ticker=value), strike(68, event_ticker=value), SERIES
    elif field == "series title":
        left, right, series = strike(), strike(68), SERIES | {"title": value}
    else:
        left, right = strike(series_ticker=value), strike(68, series_ticker=value)
        series = SERIES | {"ticker": value}
    assert compare_terms(left, right, series, series, "strike") == identity_expectation(field, value)


@pytest.mark.parametrize("value", ["Н/А", "Ν/Α", "н/а", "ν/α", "NОAA", "inclusivе", "kxfеd"])
def test_look_alike_letters_refuse_names_codes_and_terms_segments(value):
    from valedia_trader.research_loop.arbiter import _ascii_name
    assert _ascii_name(value) is None
    assert_refused_in_every_name_field(value)


def test_titles_and_labels_outside_the_grammar_review():
    """Round 11: titles and labels are printable ASCII, labels fully match the closed grammar and title words come
    from the closed vocabulary. These paired in round 10 and now review."""
    series = SERIES | {"title": "Highest temperature in Zürich"}
    check(compare_terms(strike(), strike(68), series, series, "strike"), REVIEW, "G1")
    for field, value in (("subtitle", "Zürich"), ("subtitle", "Seasonal mix"), ("title", "Fed decision, mid-year"),
                         ("title", "Fed decision in December"), ("title", "São Paulo high")):
        left = _neon_fed(5, "above 5%", None) | {field: value}
        right = _neon_fed(6, "above 6%", None) | {field: value}
        assert _fed(left, right) == SUBJECT_REVIEW, (field, value)


def test_one_side_cyrillic_event_ticker_gives_one_verdict_in_both_orders():
    left, right = strike(event_ticker="KXHIGHNY-26NOV11"), strike(68, event_ticker="KXHIGHNY-26N\u041eV11")
    forward = arbiter_compare_terms(left, right, SERIES, SERIES, "strike")
    backward = arbiter_compare_terms(right, left, SERIES, SERIES, "strike")
    assert forward == backward == NON_ASCII_TICKER


@pytest.mark.parametrize("ticker", ["н/а", "kxfеd", "kxfed-26nоv"])
def test_lowercase_non_ascii_tickers_are_reviewed(ticker):
    event = strike(event_ticker=ticker), strike(68, event_ticker=ticker)
    assert compare_terms(*event, SERIES, SERIES, "strike") == NON_ASCII_TICKER
    markets = strike(series_ticker=ticker), strike(68, series_ticker=ticker)
    series = SERIES | {"ticker": ticker}
    assert compare_terms(*markets, series, series, "strike") == NON_ASCII_TICKER


@pytest.mark.parametrize("path", ["/terms/N/A™", "/terms/n/a℡/kxfed.pdf", "/terms/t.b/d"])
def test_placeholder_spanning_two_terms_url_segments_refuses(path):
    series = NEON_FED_SERIES | {"contract_terms_url": f"https://kalshi.com{path}"}
    assert _fed(*NEON_N4_GOOD, series, series)[:2] == ("UNPARSED_NEEDS_REVIEW", "G1")


# Known false reviews: the placeholder rules trade these for safety until the real-wording templates.
@pytest.mark.parametrize("path", ["/docs/0.9/kxfed.pdf", "/terms/na-kxfed.pdf"])
def test_documented_false_review_terms_url_segments(path):
    series = NEON_FED_SERIES | {"contract_terms_url": f"https://kalshi.com{path}"}
    assert _fed(*NEON_N4_GOOD, series, series)[:2] == ("UNPARSED_NEEDS_REVIEW", "G1")


def test_documented_false_review_titles_and_sources():
    for title in ("None of the above", "Unknown Mortal"):
        series = NEON_FED_SERIES | {"title": title}
        assert _fed(*NEON_N4_GOOD, series, series) == IDENTITY_PLACEHOLDER
    series = NEON_FED_SERIES | {"settlement_sources": [{"name": "NA Weather", "url": "https://www.weather.gov/x"}]}
    assert _fed(*NEON_N4_GOOD, series, series)[:2] == ("UNPARSED_NEEDS_REVIEW", "G1")


@pytest.mark.parametrize("value", ["N​A", "T​B​D", "N⁠/A-26"])
def test_invisible_format_characters_do_not_hide_a_placeholder(value):
    from valedia_trader.research_loop.arbiter import _placeholder_name
    assert _placeholder_name(value)


# Round 10: an ASCII allowlist for names, contiguous URL runs, look-alike numbers, look-alike titles, length.
VERIFIER_R10_NAMES = ["N/Ⓐ", "NⒶ", "TⒷD", "№ne", "🄽/A", "Ⓝ/A", "‮A/N"]


@pytest.mark.parametrize("value", VERIFIER_R10_NAMES)
def test_letter_like_symbols_and_bidi_controls_refuse_every_name_field(value):
    assert_refused_in_every_name_field(value)


@pytest.mark.parametrize("value", VERIFIER_R10_NAMES)
@pytest.mark.parametrize("field", ["event_ticker", "series_ticker", "series ticker"])
def test_letter_like_symbols_and_bidi_controls_refuse_tickers(field, value):
    if field == "event_ticker":
        left, right, series = strike(event_ticker=value), strike(68, event_ticker=value), SERIES
    else:
        left, right = strike(series_ticker=value), strike(68, series_ticker=value)
        series = SERIES | {"ticker": value}
    assert compare_terms(left, right, series, series, "strike")[:2] == ("UNPARSED_NEEDS_REVIEW", "G1")
    assert compare_terms(left, right, series, series, "strike") == identity_expectation(field, value)


@pytest.mark.parametrize("value", ["KX​FED", "KX­FED", "KX⁦FED", "KXFED‍", "KX\u0007FED"])
def test_control_and_format_characters_refuse_names(value):
    from valedia_trader.research_loop.arbiter import _ascii_name
    assert _ascii_name(value) is None
    left, right = strike(series_ticker=value), strike(68, series_ticker=value)
    series = SERIES | {"ticker": value}
    assert compare_terms(left, right, series, series, "strike") == NON_ASCII_TICKER
    series = NEON_FED_SERIES | {"settlement_sources": [{"name": value, "url": "https://www.federalreserve.gov/policy"}]}
    assert _fed(*NEON_N4_GOOD, series, series)[:2] == ("UNPARSED_NEEDS_REVIEW", "G1")


@pytest.mark.parametrize("path", ["/terms/%E2%80%AEA%2FN.pdf", "/terms/%E2%80%8Bkxfed.pdf", "/terms/kx%C2%ADfed.pdf",
                                  "/terms/%D0%9D%2F%D0%90.pdf", "/terms/%E2%93%9D%2FA.pdf", "/terms/%FF.pdf"])
def test_percent_decoded_terms_url_segments_must_be_ascii_names(path):
    series = NEON_FED_SERIES | {"contract_terms_url": f"https://kalshi.com{path}"}
    assert _fed(*NEON_N4_GOOD, series, series)[:2] == ("UNPARSED_NEEDS_REVIEW", "G1")


def test_fullwidth_ticker_normalises_but_is_compared_as_written():
    from valedia_trader.research_loop.arbiter import _ascii_name
    assert _ascii_name("KXFED-26Ａ") == "KXFED-26A"
    left, right = strike(event_ticker="KXHIGHNY-26NOV11"), strike(68, event_ticker="KXHIGHNY-26NOV1１")
    assert compare_terms(left, right, SERIES, SERIES, "strike") == (
        "UNPARSED_NEEDS_REVIEW", "G1", "Markets are not from one event of the supplied series")


@pytest.mark.parametrize("path", ["/terms/t/b/d.pdf", "/terms/to/be/determined.pdf", "/terms/n/o/n/e.pdf",
                                  "/t/b/d", "/terms/n/a/kxfed.pdf", "/terms/p/l/a/c/e/h/o/l/d/e/r", "/x/kxfed.pdf",
                                  "/terms/T/B/D-26.pdf"])
def test_placeholder_spelled_across_contiguous_terms_url_segments_refuses(path):
    series = NEON_FED_SERIES | {"contract_terms_url": f"https://kalshi.com{path}"}
    assert _fed(*NEON_N4_GOOD, series, series)[:2] == ("UNPARSED_NEEDS_REVIEW", "G1")


@pytest.mark.parametrize("path", ["/terms/kxfed.pdf", "/contract_terms/FED.pdf", "/terms/a/b/kxfed.pdf",
                                  "/terms/2026/06/kxfed.pdf", "/n/terms/kxfed.pdf"])
def test_real_terms_url_paths_still_pass(path):
    series = NEON_FED_SERIES | {"contract_terms_url": f"https://kalshi.com{path}"}
    assert _fed(*NEON_N4_GOOD, series, series) == SAME_VERDICT


@pytest.mark.parametrize("label", ["above six percent", "above ⁶%", "above Ⅵ%", "above VI%", "above V%",
                                   "above ٦%", "above ½%", "above 5½%", "above 𝟲%", "above half a percent",
                                   "above Five%", "above ⑥%"])
def test_look_alike_numbers_in_labels_are_reviewed(label):
    for field in ("subtitle", "yes_sub_title", "no_sub_title"):
        left = _neon_fed(5, "above 5%", None) | {field: label}
        right = _neon_fed(6, "above 6%", None) | {field: label}
        assert _fed(left, right)[:2] == ("UNPARSED_NEEDS_REVIEW", "G4"), field


@pytest.mark.parametrize("title", ["Federal funds rate ６?", "Federal funds rate six?", "Super Bowl LX rate",
                                   "Federal funds rate in Ⅻ", "Federal funds rate at ²", "Federal funds rate vi"])
def test_look_alike_numbers_in_titles_are_reviewed(title):
    # Round 12: the series title lends every word, so only the number rules refuse these titles.
    series = NEON_FED_SERIES | {"title": "Federal Funds Rate decision six Super Bowl LX vi"}
    left, right = _neon_fed(5, "above 5%", None) | {"title": title}, _neon_fed(6, "above 6%", None) | {"title": title}
    assert _fed(left, right, series, series) == SUBJECT_REVIEW
    plain = (market | {"title": "Super Bowl rate decision"} for market in NEON_N4_GOOD)
    assert _fed(*plain, series, series) == SAME_VERDICT


@pytest.mark.parametrize("rule", ["If the federal funds rate is above {n}% in Ⅱ, the market resolves to yes.",
                                  "If the federal funds rate is above {n}%, the market resolves to yes, in two weeks."])
def test_look_alike_numbers_in_rules_are_reviewed(rule):
    left = _neon_fed(5, "above 5%", None) | {"rules_primary": rule.format(n=5)}
    right = _neon_fed(6, "above 6%", None) | {"rules_primary": rule.format(n=6)}
    assert _fed(left, right)[:2] == ("UNPARSED_NEEDS_REVIEW", "G2")


def test_superscript_strike_in_the_rule_is_reviewed():
    left = _neon_fed(5, "above 5%", None) | {"rules_primary": "If the federal funds rate is above ⁵%, the market resolves to yes."}
    assert _fed(left, _neon_fed(6, "above 6%", None))[:2] == ("UNPARSED_NEEDS_REVIEW", "G2")


@pytest.mark.parametrize(("field", "value"), [
    ("title", "Federal funds rate decision in December"), ("title", "Will the federal funds rate be"),
    ("title", "Federal funds rate, June decision"), ("title", "Ｆｅｄｅｒａｌ funds rate decision"),
    ("title", "Federal funds rate decision on Wednesday?"), ("subtitle", "Above {n}%"),
])
def test_ordinary_titles_and_labels_still_pair(field, value):
    # Round 11: "São Paulo high", "Zürich" (not ASCII), "Fed decision, mid-year" and "Seasonal mix" (words outside
    # the closed vocabulary or label grammar) now review; see test_titles_and_labels_outside_the_grammar_review.
    left = _neon_fed(5, "above 5%", None) | {field: value.format(n=5)}
    right = _neon_fed(6, "above 6%", None) | {field: value.format(n=6)}
    assert _fed(left, right) == SAME_VERDICT


def test_fullwidth_slot_token_still_collides_with_the_mask():
    left, right = strike(title="Highest ＜strike＞ in Central Park?"), strike(68, title="Highest ＜strike＞ in Central Park?")
    assert compare_terms(left, right, SERIES, SERIES, "strike") == (
        "UNPARSED_NEEDS_REVIEW", "G2", "The title contains a reserved slot token")


@pytest.mark.parametrize("title", ["Н/А", "N/Aᵀᴹ", "N/Aª", "Ν/Α", "н/а", "ТВD", "N/A™", "Ⓝ/A"])
def test_look_alike_placeholder_titles_are_reviewed(title):
    series = NEON_FED_SERIES | {"title": title}
    assert _fed(*NEON_N4_GOOD, series, series) == identity_expectation("series title", title)
    left, right = (market | {"title": title} for market in NEON_N4_GOOD)
    assert _fed(left, right) == ("UNPARSED_NEEDS_REVIEW", "G4",
                                 "Market titles or subject labels do not establish the same subject")


@pytest.mark.parametrize("title", ["Москва high", "São Paulo high", "Zürich", "Αθήνα rate", "Naïve forecast"])
def test_non_ascii_titles_now_review(title):
    """Round 11 liveness cost: these real, non-placeholder titles paired in round 10. Titles are now printable ASCII
    after NFKC only, so each refuses as a series title (G1) and as a market title (G4)."""
    series = NEON_FED_SERIES | {"title": title}
    assert _fed(*NEON_N4_GOOD, series, series) == NON_ASCII_SERIES_TITLE
    left, right = (market | {"title": title} for market in NEON_N4_GOOD)
    assert _fed(left, right) == SUBJECT_REVIEW


TOO_LONG = ("UNPARSED_NEEDS_REVIEW", "G5", "A text field is longer than 512 characters")
NON_ASCII_SERIES_TITLE = ("UNPARSED_NEEDS_REVIEW", "G1", "A series title is not printable ASCII")
SUBJECT_REVIEW = ("UNPARSED_NEEDS_REVIEW", "G4", "Market titles or subject labels do not establish the same subject")


def test_text_fields_longer_than_512_characters_are_reviewed():
    long_title = "Fed decision " + "rate " * 100  # 513 characters
    assert len(long_title) == 513
    left, right = (market | {"title": long_title} for market in NEON_N4_GOOD)
    assert _fed(left, right) == TOO_LONG
    ok_title = "Federal funds rate decision " + "rate " * 96 + "  "  # 510 characters, every word in the series title
    assert len(ok_title) <= 512
    left, right = (market | {"title": ok_title} for market in NEON_N4_GOOD)
    assert _fed(left, right) == SAME_VERDICT
    long_name = {"name": "Fed" * 200, "url": "https://www.federalreserve.gov/policy"}
    series = NEON_FED_SERIES | {"settlement_sources": [long_name]}
    assert _fed(*NEON_N4_GOOD, series, series) == TOO_LONG
    left = NEON_N4_GOOD[0] | {"custom_strike": {"k" * 513: 5}}
    assert _fed(left, NEON_N4_GOOD[1]) == TOO_LONG


@pytest.mark.parametrize("value", ["a" * 16000, "n/" * 8000, "x " * 8000, "Ⓐ" * 16000, "N/A" + "-" * 15997,
                                   "na" + "." * 15998, "т" * 16000])
def test_placeholder_name_is_linear(value):
    import time
    from valedia_trader.research_loop.arbiter import _placeholder_name
    assert len(value) == 16000
    started = time.perf_counter()
    _placeholder_name(value)
    assert time.perf_counter() - started < 0.1


@pytest.mark.parametrize("url", ["https://www.federalreserve.gov/policy​",
                                 "https://www.federalreserve.gov/policy‮",
                                 "https://www.federalreserve.gov/policy\x7f",
                                 "https://www.federalreserve.gov/policy\x85"])
def test_source_url_with_a_control_or_format_character_is_reviewed(url):
    # Source URLs get no segment allowlist, so the URL check itself must refuse Cc and Cf characters.
    series = NEON_FED_SERIES | {"settlement_sources": [{"name": "Federal Reserve", "url": url}]}
    assert _fed(*NEON_N4_GOOD, series, series) == (
        "UNPARSED_NEEDS_REVIEW", "G1", "Missing or unrecognized settlement sources")


# Round 11: symmetry by construction, a closed grammar for titles and labels, whole-path URL placeholders.
ORDER_REVIEW = ("UNPARSED_NEEDS_REVIEW", "G5", "Verdict depends on market order")


def _raw_both(left, right, left_series, right_series, kind="strike"):
    return (arbiter_compare_terms(left, right, left_series, right_series, kind),
            arbiter_compare_terms(right, left, right_series, left_series, kind))


def test_symmetry_wrapper_settles_the_verifiers_order_dependent_pairs():
    from decimal import Decimal
    long_title = "Federal funds rate decision " + "rate " * 120
    assert len(long_title) > 512
    left, right = NEON_N4_GOOD[0] | {"title": long_title}, NEON_N4_GOOD[1] | {"title": ("tuple",)}
    assert _raw_both(left, right, NEON_FED_SERIES, NEON_FED_SERIES) == (ORDER_REVIEW, ORDER_REVIEW)
    # The sNaN raises when reached first and is never reached when the other key order finds a difference first.
    left = NEON_N4_GOOD[0] | {"price_level_structure": {"a": Decimal("sNaN"), "b": 1}}
    right = NEON_N4_GOOD[1] | {"price_level_structure": {"b": 2, "a": Decimal("sNaN")}}
    assert _raw_both(left, right, NEON_FED_SERIES, NEON_FED_SERIES) == (ORDER_REVIEW, ORDER_REVIEW)
    # A SAME_TERMS result survives both orders.
    assert _raw_both(*NEON_N4_GOOD, NEON_FED_SERIES, NEON_FED_SERIES) == (SAME_VERDICT, SAME_VERDICT)


@pytest.mark.parametrize("kind", ["strike", "date"])
def test_raw_arbiter_is_symmetric_over_shuffled_fixtures(kind):
    import random
    rng = random.Random(20261209 + (kind == "date"))
    if kind == "strike":
        couples = [((strike(66), strike(68)), SERIES), (NEON_N4_GOOD, NEON_FED_SERIES),
                   ((cpi(3) | IDENTITY, cpi(6) | IDENTITY), CPI_SERIES | IDENTITY_SERIES)]
    else:
        couples = [((deadline(12), deadline(20)), DATE_SERIES), ((deadline(12, "by"), deadline(20, "by")), DATE_SERIES)]
    pool = [market for (markets, _) in couples for market in markets]
    series_pool = [series for (_, series) in couples]
    fields = sorted({field for market in pool for field in market})
    same = 0
    for _ in range(600):
        (left, right), series = rng.choice(couples)
        left, right = dict(left), dict(right)
        left_series = right_series = series
        if rng.random() < 0.7:
            other = rng.choice(pool)
            for field in rng.sample(fields, rng.randint(1, 3)):
                (left if rng.random() < 0.5 else right)[field] = other.get(field)
            if rng.random() < 0.3:
                right_series = rng.choice(series_pool)
        forward, backward = _raw_both(left, right, left_series, right_series, kind)
        assert forward == backward, (forward, backward)
        same += forward.status == SAME
    assert same > 0


VERIFIER_R11_TITLES = ["Fed above vi%?", "Fed above 5pct?", "Federal funds rate 525bps", "Federal funds rate 7%",
                       "Federal funds rate 5.0e0%", "‮A/N", "‮Federal funds rate decision",
                       "Federal funds rate hike", "Federal funds rate decision on June 18?", "S&P 500 index close?"]


@pytest.mark.parametrize("title", VERIFIER_R11_TITLES)
def test_titles_outside_the_closed_vocabulary_are_reviewed(title):
    left, right = (market | {"title": title} for market in NEON_N4_GOOD)
    assert _fed(left, right) == SUBJECT_REVIEW


def test_series_title_must_be_printable_ascii():
    series = NEON_FED_SERIES | {"title": "‮Federal Funds Rate decision"}
    assert _fed(*NEON_N4_GOOD, series, series) == NON_ASCII_SERIES_TITLE


def test_series_title_lends_words_but_not_numbers_or_symbols():
    # Round 13: "bps" is now a strike-title word, so the lent word is "policy".
    series = NEON_FED_SERIES | {"title": "Federal Funds Rate decision 525 policy & statement"}
    for title, same in (("Federal funds rate policy decision?", True), ("Federal funds rate 525 policy?", False),
                        ("Federal funds rate & decision", False)):
        left, right = (market | {"title": title} for market in NEON_N4_GOOD)
        assert (_fed(left, right, series, series) == SAME_VERDICT) is same, title


def test_strike_titles_hold_no_number_and_date_titles_only_their_own_date():
    """Round 12: a strike title carries no number at all, its own date included (round 11 allowed the date)."""
    for title in ("Federal funds rate decision on June 17, 2026?", "Federal funds rate decision 2026-06-17",
                  "Federal funds rate decision 2026"):
        left, right = (market | {"title": title} for market in NEON_N4_GOOD)
        assert _fed(left, right) == SUBJECT_REVIEW, title
    # A date title keeps its own date, in either fixed format, and nothing else.
    pair(deadline(12), deadline(20), kind="date")
    pair(deadline(12, date_text="November 12, 2026"), deadline(20, date_text="November 20, 2026"), kind="date")
    pair(deadline(12, title="Will Detroit win a home game before 2026-11-12 2026?"), deadline(20), REVIEW, "G4",
         "date")


# Each label is written with the market's own strike where it has {n}; the same text on both sides proves nothing.
VERIFIER_R11_LABELS = ["above vi%", "above 525bps", "above 7%", "above {n}.0e0%", "below", "above a dozen",
                       "above freezing", "before Christmas", "\u202eA/N", "\u202eabove {n}%", "Above {n}pct", "",
                       "No", "Lions", "between {n} and 9", "above {n}% or more", "above {n} %", "above {n}.%",
                       "above +{n}%", "above {n}%%", "over {n}%", "greater than {n}%", "above {n} percent",
                       "{n}% or more", "above {n}\u00b0F", "above {n} degrees", "above {n} points", "at or below {n}%",
                       "no more than {n}%", "above ${n}", "above {n}\u00a2", "above {n}% (yes)", "above {n}%."]


@pytest.mark.parametrize("field", ["subtitle", "yes_sub_title", "no_sub_title"])
@pytest.mark.parametrize("label", VERIFIER_R11_LABELS)
def test_labels_outside_the_closed_grammar_are_reviewed(field, label):
    left, right = (market | {field: label.format(n=n)} for market, n in zip(NEON_N4_GOOD, (5, 6)))
    assert _fed(left, right) == SUBJECT_REVIEW


@pytest.mark.parametrize(("phrase", "strike_type", "yes_labels", "no_labels"), [
    ("above", "greater", ["above {n}%", "more than {n}%", "Above {n}.0%"], ["at most {n}%", "{n}% or below"]),
    ("at least", "greater_or_equal", ["at least {n}%", "{n}% or above"], ["below {n}%", "less than {n}%"]),
])
def test_closed_label_grammar_states_the_rule_comparator(phrase, strike_type, yes_labels, no_labels):
    def market(n, field, label):
        rule = f"If the federal funds rate is {phrase} {n}%, the market resolves to yes."
        return _neon_fed(n, None, None) | {"rules_primary": rule, "strike_type": strike_type,
                                           field: label.format(n=n)}

    for field, labels, wrong in (("yes_sub_title", yes_labels, no_labels), ("no_sub_title", no_labels, yes_labels)):
        for label in labels:
            assert _fed(market(5, field, label), market(6, field, label)) == SAME_VERDICT, (field, label)
        for label in wrong:
            assert _fed(market(5, field, label), market(6, field, label)) == SUBJECT_REVIEW, (field, label)


@pytest.mark.parametrize(("field", "label", "same"), [
    ("yes_sub_title", "Before {iso}", True), ("yes_sub_title", "before {long}", True),
    ("no_sub_title", "On or after {long}", True), ("no_sub_title", "At or after {iso}", True),
    ("yes_sub_title", "Before {short}", False), ("yes_sub_title", "Before {us}", False),
    ("yes_sub_title", "Before {iso} at 3pm", False), ("yes_sub_title", "Before {iso}?", False),
    ("yes_sub_title", "Before Christmas", False), ("yes_sub_title", "", False), ("no_sub_title", "No", False),
])
def test_date_labels_follow_the_closed_grammar(field, label, same):
    def row(day):
        dates = {"iso": f"2026-11-{day}", "long": f"November {day}, 2026", "short": f"Nov {day}, 2026",
                 "us": f"11/{day}/2026"}
        return deadline(day) | {field: label.format(**dates)}

    pair(row(12), row(20), SAME if same else REVIEW, None if same else "G4", "date")


@pytest.mark.parametrize("url", [
    "https://kalshi.com/terms/kxfed.pdf?v=2", "https://kalshi.com/terms/kxfed.pdf#page=2",
    "https://kalshi.com/terms/kxfed.pdf?", "https://kalshi.com/terms/kxfed.pdf#",
])
def test_urls_with_a_query_string_or_fragment_are_reviewed(url):
    series = NEON_FED_SERIES | {"contract_terms_url": url}
    assert _fed(*NEON_N4_GOOD, series, series)[:2] == ("UNPARSED_NEEDS_REVIEW", "G1")
    series = NEON_FED_SERIES | {"settlement_sources": [{"name": "Federal Reserve", "url": url}]}
    assert _fed(*NEON_N4_GOOD, series, series) == (
        "UNPARSED_NEEDS_REVIEW", "G1", "Missing or unrecognized settlement sources")


@pytest.mark.parametrize("path", [
    "/t-----/b/d.pdf", "/to…/be/determined.pdf", "/n…/a.pdf", "/n…/o/n/e.pdf",
    "/terms/t" + "-" * 200 + "/b/d.pdf", "/terms/n" + "/." * 100 + "/a.pdf", "/terms/-/kxfed.pdf", "/terms/.pdf",
    "/terms/t.bd", "/terms/x.pdf", "/terms/test.pdf/kxfed",
])
def test_placeholder_across_the_whole_path_is_reviewed(path):
    series = NEON_FED_SERIES | {"contract_terms_url": f"https://kalshi.com{path}"}
    assert _fed(*NEON_N4_GOOD, series, series)[:2] == ("UNPARSED_NEEDS_REVIEW", "G1"), path


def test_terms_path_over_512_characters_is_reviewed():
    series = NEON_FED_SERIES | {"contract_terms_url": "https://kalshi.com/terms/" + "a" * 500 + ".pdf"}
    assert _fed(*NEON_N4_GOOD, series, series) == TOO_LONG
    series = NEON_FED_SERIES | {"contract_terms_url": "https://kalshi.com/terms/" + "a" * 400 + ".pdf"}
    assert _fed(*NEON_N4_GOOD, series, series) == SAME_VERDICT


def test_early_close_text_and_source_names_are_compared_after_nfkc():
    left = NEON_N4_GOOD[0] | {"can_close_early": True, "early_close_condition": "Ｃｌｏｓｅｓ early on release."}
    right = NEON_N4_GOOD[1] | {"can_close_early": True, "early_close_condition": "Closes early on release."}
    assert _fed(left, right) == SAME_VERDICT
    right = right | {"early_close_condition": "Closes early on revision."}
    assert _fed(left, right)[:2] == ("DIFFERENT_TERMS", "G4")
    sources = NEON_FED_SERIES["settlement_sources"]
    wide = NEON_FED_SERIES | {"settlement_sources": [dict(sources[0], name="Ｆｅｄｅｒａｌ Reserve")]}
    assert _fed(*NEON_N4_GOOD, NEON_FED_SERIES, wide) == SAME_VERDICT
    other = NEON_FED_SERIES | {"settlement_sources": [dict(sources[0], name="Federal Reserve Bank")]}
    assert _fed(*NEON_N4_GOOD, NEON_FED_SERIES, other)[:2] == ("DIFFERENT_TERMS", "G1")


def test_placeholder_prefix_scan_stops_after_the_longest_placeholder(monkeypatch):
    """M12: the leading-word scan reads at most a fixed number of separators, counted, not timed."""
    from valedia_trader.research_loop import arbiter
    real = arbiter._SEPARATORS
    steps = []

    class Counting:
        def sub(self, *args):
            return real.sub(*args)

        def split(self, *args):
            return real.split(*args)

        def finditer(self, text):
            for match in real.finditer(text):
                steps.append(match)
                yield match

    monkeypatch.setattr(arbiter, "_SEPARATORS", Counting())
    assert not arbiter._placeholder_text("ab " * 5000)
    assert len(steps) <= arbiter._LONGEST_PLACEHOLDER // 2 + 2
    steps.clear()
    assert arbiter._placeholder_text("n a " + "x " * 5000)
    assert len(steps) <= 3


def test_rules_refuse_format_characters_and_the_mask_reads_non_ascii_text():
    for secondary in ("Use the final\u202e daily report.", "Use the final\u200b daily report."):
        left, right = (market | {"rules_secondary": secondary} for market in NEON_N4_GOOD)
        assert _fed(left, right)[:2] == ("UNPARSED_NEEDS_REVIEW", "G2"), secondary
    # Line breaks in a rule are only spacing.
    left, right = (market | {"rules_secondary": "Use the final\ndaily report."} for market in NEON_N4_GOOD)
    plain = (market | {"rules_secondary": "Use the final daily report."} for market in NEON_N4_GOOD)
    assert _fed(left, right) == _fed(*plain) == SAME_VERDICT
    # A slot token in a title that is not ASCII is still a mask collision, not a subject review.
    left, right = (market | {"title": "Z\u00fcrich <strike>"} for market in NEON_N4_GOOD)
    assert _fed(left, right) == ("UNPARSED_NEEDS_REVIEW", "G2", "The title contains a reserved slot token")


def _fed_strike(n, title):
    return _neon_fed(n, f"above {n}%", None) | {"title": title}


def test_strike_titles_naming_their_strikes_are_reviewed_in_vocabulary():
    """Round 12 item 4: strikes 6 and 17, expiry June 17, titles inside the vocabulary. Unmasked, the two titles
    differ; masked (mutant T6) they agree, so only the no-number rule and unmasked comparison stop them."""
    pair_titles = (("Federal funds rate 6?", "Federal funds rate 17?"), ("Federal funds rate 17?",) * 2,
                   ("Federal funds rate 6?",) * 2, ("Federal funds rate decision 17",) * 2)
    for left_title, right_title in pair_titles:
        assert _fed(_fed_strike(6, left_title), _fed_strike(17, right_title)) == SUBJECT_REVIEW, left_title
    assert _fed(_fed_strike(6, "Federal funds rate decision"), _fed_strike(17, "Federal funds rate decision")) == (
        SAME_VERDICT)


def test_placeholder_market_title_is_reviewed_even_with_words_from_the_series_title():
    series = NEON_FED_SERIES | {"title": "Federal Funds Rate decision TBD or none TBDTM"}
    # TBD\u1d40\u1d39 reads as "tbdtm" after NFKC, a series-title word; only the as-written test sees TBD.
    for title, same in (("TBD", False), ("None", False), ("TBD - federal funds rate", False),
                        ("TBD\u1d40\u1d39", False),
                        ("Federal funds rate decision", True)):
        left, right = (market | {"title": title} for market in NEON_N4_GOOD)
        assert (_fed(left, right, series, series) == SAME_VERDICT) is same, title
        if not same:
            assert _fed(left, right, series, series) == SUBJECT_REVIEW, title


# Round 12: titles tokenised on spaces and punctuation only; strike titles name no number; exact label units;
# URL paths decoded and tokenised; source names compared after casefold.
def _may_fed(n, title):
    return _neon_fed(n, None, None) | {
        "title": title, "close_time": "2026-05-17T18:00:00Z", "expected_expiration_time": "2026-05-17T18:00:00Z",
        "latest_expiration_time": "2026-05-24T18:00:00Z"}


def test_titles_with_glued_digits_are_refused_by_the_number_rule_and_the_vocabulary():
    """Round 13 (F3): the mixed-token check inside _title_in_vocabulary is defence in depth only. Series titles lend
    letter-only words, so a glued token is never in the vocabulary, and a strike title refuses any digit."""
    series = NEON_FED_SERIES | {"title": "Fed rate pct decision"}
    assert _fed(_may_fed(5, "Fed above 5pct?"), _may_fed(6, "Fed above 5pct?"), series, series) == SUBJECT_REVIEW
    for title in ("Federal funds rate above 6a?", "Will the federal funds rate be 6or more?"):
        left, right = (market | {"title": title} for market in NEON_N4_GOOD)
        assert _fed(left, right) == SUBJECT_REVIEW, title


def test_a_digit_glued_to_any_vocabulary_word_is_reviewed():
    from valedia_trader.research_loop.arbiter import _TITLE_WORDS
    import random
    rng = random.Random(1212)
    words = sorted(word for word in _TITLE_WORDS if word.isalpha()) + ["federal", "funds", "rate", "decision"]
    series = NEON_FED_SERIES | {"title": "Federal Funds Rate decision " + " ".join(words)}
    for word in words:
        digit = str(rng.randrange(10))
        for glued in (f"{word}{digit}", f"{digit}{word}"):
            left, right = (market | {"title": f"Federal funds rate {glued}"} for market in NEON_N4_GOOD)
            assert _fed(left, right, series, series) == SUBJECT_REVIEW, glued
            date_title = f"Will Detroit win a home game before 2026-11-12 {glued}?"
            date_series = DATE_SERIES | {"title": f"Detroit home game win {' '.join(words)}"}
            left, right = deadline(12, title=date_title), deadline(20, title=date_title.replace("11-12", "11-20"))
            check(compare_terms(left, right, date_series, date_series, "date"), REVIEW, "G4")


STRIKE_TITLE_SERIES = NEON_FED_SERIES | {
    "title": "Fed Federal Funds Rate decision below above at most least more less over under cut hike not bps "
             "six dozen second vi lx mid"}


@pytest.mark.parametrize("title", [
    "Will the federal funds rate be below 17?", "Federal funds rate above 17?", "Federal funds rate at most 2026?",
    "Fed rate not above?", "Fed rate cut?", "Fed rate above 17 bps?", "Federal funds rate 17", "Fed rate hike",
    "Fed rate over", "Fed rate under", "Fed rate more", "Fed rate less", "Fed rate at least", "Fed rate below",
    "Fed rate six", "Fed rate dozen", "Fed rate second", "Fed rate vi", "Fed rate lx", "Fed rate mid",
])
def test_strike_titles_name_no_number_and_no_comparator(title):
    left, right = (market | {"title": title} for market in NEON_N4_GOOD)
    assert _fed(left, right, STRIKE_TITLE_SERIES, STRIKE_TITLE_SERIES) == SUBJECT_REVIEW
    plain = (market | {"title": "Fed rate decision"} for market in NEON_N4_GOOD)
    assert _fed(*plain, STRIKE_TITLE_SERIES, STRIKE_TITLE_SERIES) == SAME_VERDICT


@pytest.mark.parametrize(("field", "label", "same"), [
    ("yes_sub_title", "above ${n}", True), ("no_sub_title", "at most ${n}", True),
    ("no_sub_title", "${n} or below", True),
    # The verifier's labels, written with each market's own strike so only the unit rule can refuse them.
    ("yes_sub_title", "above ${n}%", False), ("yes_sub_title", "above ${n} bps", False),
    ("no_sub_title", "at most ${n}bps", False), ("no_sub_title", "${n}% or below", False),
    ("yes_sub_title", "above {n}", False), ("yes_sub_title", "above {n}%", False),
])
def test_label_unit_is_exactly_the_rule_unit(field, label, same):
    def row(n):
        rule = f"If the Bitcoin price is above ${n}, the market resolves to Yes."
        return strike(n, rule, **{field: label.format(n=n)})

    if same:
        pair(row(5), row(6))
    else:
        pair(row(5), row(6), REVIEW, "G4")


@pytest.mark.parametrize("path", [
    "/terms/kxfed-tbd.pdf", "/terms/kxfed_TBD.pdf", "/terms/kxfed-placeholder.pdf", "/terms/%3Fdoc%3DTBD",
    "/terms/kxfed.pdf%23N%2FA", "/terms/kxfed.pdf%3F", "/terms/kxfed%2Dn%2Fa.pdf", "/terms/kxfed-n-a.pdf",
])
def test_terms_url_tokens_and_encoded_queries_are_reviewed(path):
    series = NEON_FED_SERIES | {"contract_terms_url": f"https://kalshi.com{path}"}
    assert _fed(*NEON_N4_GOOD, series, series)[:2] == ("UNPARSED_NEEDS_REVIEW", "G1"), path


@pytest.mark.parametrize("url", [
    "https://www.federalreserve.gov/N/A", "https://www.federalreserve.gov/t-----/b/d.pdf",
    "https://www.federalreserve.gov/monetarypolicy-tbd", "https://www.federalreserve.gov/policy%3Fq%3D1",
    "https://www.federalreserve.gov/policy%23top", "https://www.federalreserve.gov/-/policy",
])
def test_source_url_paths_face_the_same_placeholder_test(url):
    series = NEON_FED_SERIES | {"settlement_sources": [{"name": "Federal Reserve", "url": url}]}
    assert _fed(*NEON_N4_GOOD, series, series) == (
        "UNPARSED_NEEDS_REVIEW", "G1", "Missing or unrecognized settlement sources"), url


def test_real_terms_and_source_urls_still_pass():
    for terms in ("https://kalshi.com/terms/kxfed.pdf",
                  "https://kalshi-public-docs.s3.amazonaws.com/contract_terms/FED.pdf"):
        series = NEON_FED_SERIES | {"contract_terms_url": terms}
        assert _fed(*NEON_N4_GOOD, series, series) == SAME_VERDICT, terms
    for source in (NOAA, STATION, LEAGUE, *FED_SERIES["settlement_sources"], *CPI_SERIES["settlement_sources"],
                   *NEON_SEC_SERIES["settlement_sources"], {"name": "ESPN", "url": "https://www.espn.com"}):
        series = NEON_FED_SERIES | {"settlement_sources": [source]}
        assert _fed(*NEON_N4_GOOD, series, series) == SAME_VERDICT, source


def test_source_names_differing_only_in_case_are_reviewed():
    sources = NEON_FED_SERIES["settlement_sources"]
    loud = NEON_FED_SERIES | {"settlement_sources": [dict(sources[0], name="FEDERAL RESERVE")]}
    assert _fed(*NEON_N4_GOOD, NEON_FED_SERIES, loud) == (
        "UNPARSED_NEEDS_REVIEW", "G1", "Settlement source names differ only in case")
    other = NEON_FED_SERIES | {"settlement_sources": [dict(sources[0], name="FEDERAL RESERVE BANK")]}
    assert _fed(*NEON_N4_GOOD, NEON_FED_SERIES, other) == (
        "DIFFERENT_TERMS", "G1", "Settlement source sets differ")


# Round 13: wider strike-title words with inflections, host-label placeholders, "%" equals "percent" in rules.
@pytest.mark.parametrize(("series_title", "title"), [
    *((STRIKE_TITLE_SERIES["title"] + f" {word}", f"Fed rate {word}?") for word in (
        "cuts", "lower", "no", "never", "exceeds", "hundreds", "double", "between", "cutting", "raised", "rising",
        "dropping", "tops", "falls", "without", "percent", "points", "basis", "than", "before", "after")),
    ("Fed rate lower than expected", "Fed rate lower than expected?"),
    ("Fed rate not decision", "Fed rate not decision?"),
])
def test_strike_titles_refuse_comparator_negation_and_number_words_in_any_inflection(series_title, title):
    series = NEON_FED_SERIES | {"title": series_title}
    left, right = (market | {"title": title} for market in NEON_N4_GOOD)
    assert _fed(left, right, series, series) == SUBJECT_REVIEW
    plain = (market | {"title": "Fed rate?"} for market in NEON_N4_GOOD)
    assert _fed(*plain, series, series) == SAME_VERDICT


def test_title_tokenizer_keeps_glued_digits_and_letters_together():
    from valedia_trader.research_loop.arbiter import _TITLE_TOKEN
    assert _TITLE_TOKEN.findall("fed above 5pct, 6or 6a?") == ["fed", "above", "5pct", ",", "6or", "6a", "?"]


@pytest.mark.parametrize("host", ["n-a.com", "todo.com", "notavailable.com", "pending.com", "sample.com",
                                  "dummy.com", "test.com", "xxx.com", "missing.com", "unavailable.com",
                                  "blank.com", "default.com", "unspecified.com", "kalshi-tbd.com", "docs.n.a.org"])
def test_terms_url_host_labels_face_the_placeholder_list(host):
    series = NEON_FED_SERIES | {"contract_terms_url": f"https://{host}/terms/kxfed.pdf"}
    assert _fed(*NEON_N4_GOOD, series, series)[:2] == ("UNPARSED_NEEDS_REVIEW", "G1"), host


@pytest.mark.parametrize("name", ["Missing", "Unavailable", "Blank", "Unspecified"])
def test_new_placeholder_names_are_reviewed(name):
    series = NEON_FED_SERIES | {"settlement_sources": [{"name": name, "url": "https://www.federalreserve.gov/policy"}]}
    assert _fed(*NEON_N4_GOOD, series, series) == (
        "UNPARSED_NEEDS_REVIEW", "G1", "Missing or unrecognized settlement sources")


def test_percent_and_the_percent_sign_are_one_rule_unit():
    def market(n, unit):
        return _neon_fed(n, f"above {n}%", None) | {
            "rules_primary": f"If the federal funds rate is above {n}{unit}, the market resolves to yes."}

    assert _fed(market(5, "%"), market(6, " percent")) == SAME_VERDICT
    assert _fed(market(5, " percent"), market(6, " percent")) == SAME_VERDICT
    assert _fed(market(5, "%"), market(6, " percentage points"))[:2] == ("DIFFERENT_TERMS", "G2")
