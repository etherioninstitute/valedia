from collections.abc import Mapping
from itertools import product

import pytest

from valedia_trader.research_loop.arbiter import compare_terms
from valedia_trader.venues.kalshi_data import normalize_market


TERMS_URL = "https://kalshi.com/terms/KXHIGHNY.pdf"
NOAA = {"name": "NOAA", "url": "https://www.weather.gov/"}
STATION = {"name": "Central Park Station", "url": "https://www.ncei.noaa.gov/"}
SERIES = {"ticker": "KXHIGHNY", "settlement_sources": [NOAA, STATION], "contract_terms_url": TERMS_URL}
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
        "ticker": f"KXHIGHNY-26NOV11-T{value}", "event_ticker": "KXHIGHNY-26NOV11",
        "title": f"Highest temperature in New York above {value} degrees?",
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
        "ticker": f"KXDETWIN-26NOV{day:02}-DET", "event_ticker": f"KXDETWIN-26NOV{day:02}",
        "title": f"Will Detroit win a home game {wording} {date_text}?",
        "market_type": "binary", "strike_type": "less", "rules_secondary": "",
        "rules_primary": f"If Detroit wins a home game {wording} {date_text}, the market resolves to Yes.",
        "expected_expiration_time": f"2026-11-{day:02}T23:00:00Z",
        "latest_expiration_time": f"2026-11-{day:02}T23:59:00Z",
        "can_close_early": False, "early_close_condition": "",
        "open_time": OPEN_TIME, "close_time": "2026-11-30T23:59:00Z",
        **overrides,
    }, "live")


def check(result, status, gate=None):
    assert (result.status, result.gate) == (status, gate), result
    assert bool(result.reason) == (status != SAME)


def pair(left, right, status=SAME, gate=None, kind="strike"):
    check(compare_terms(left, right, SERIES, SERIES, kind), status, gate)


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
                      strike_type=kind, title=f"Threshold for {subject}: {n}?")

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
                      strike_type=kind, title=f"Threshold for {subject}: {n}?")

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

    pair(row(12), row(20), kind="date")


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
    left = deadline(12, latest_expiration_time="2026-11-20T23:59:00Z")
    right = deadline(20)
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
    terms_variants = [(SERIES, None), (SERIES, HASH), (SERIES, OTHER_HASH),
                      (SERIES | {"settlement_sources": [NOAA]}, HASH),
                      (SERIES | {"contract_terms_url": None}, HASH),
                      (SERIES | {"contract_terms_url": None}, None),
                      (SERIES | {"contract_terms_url": "https://example.com/terms.pdf"}, None),
                      (SERIES | {"settlement_sources": [dict(NOAA, name="TBD"), STATION]}, OTHER_HASH),
                      (None, HASH)]
    for kind, markets in (("strike", strike_variants), ("date", date_variants)):
        inputs = list(product(markets, terms_variants))
        for (left, (left_series, left_hash)), (right, (right_series, right_hash)) in product(inputs, repeat=2):
            assert compare_terms(
                left, right, left_series, right_series, kind, left_pdf_sha256=left_hash, right_pdf_sha256=right_hash,
            ) == compare_terms(
                right, left, right_series, left_series, kind, left_pdf_sha256=right_hash, right_pdf_sha256=left_hash,
            )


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
@pytest.mark.parametrize("field", ["title", "subtitle", "yes_sub_title", "rules_primary", "rules_secondary"])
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


@pytest.mark.parametrize("field", ["subtitle", "yes_sub_title"])
def test_g4_label_with_the_strike_twice_is_reviewed(field):
    pair(strike(**{field: "Above 66 or 66"}), strike(68, **{field: "Above 68 or 66"}), REVIEW, "G4")
    pair(strike(68, **{field: "Above 68 or 66"}), strike(**{field: "Above 66 or 66"}), REVIEW, "G4")
    pair(strike(**{field: "Above 66"}), strike(68, **{field: "Above 68"}))


def test_g2_rule_with_the_strike_twice_is_reviewed():
    def row(n):
        return strike(n, f"If the S&P 500 index is above {n} points, the market resolves to Yes.",
                      title=f"S&P 500 index above {n}?")

    pair(row(600), row(700))
    pair(row(500), row(700), REVIEW, "G2")
    pair(row(700), row(500), REVIEW, "G2")


def test_number_tokens_after_a_hyphen_are_not_slots():
    def nasdaq(n):
        return strike(n, f"If the Nasdaq-100 index is above {n} points, the market resolves to Yes.",
                      title=f"Nasdaq-100 index above {n}?")

    def doubled_minus(n):
        return strike(n, title=f"Highest temperature in New York above -{n} degrees?", functional_strike=n)

    # "100" inside "Nasdaq-100" is part of a name, so a strike of 100 still has exactly one slot.
    pair(nasdaq(100), nasdaq(200))
    # A negative strike grounds once; a doubled minus ("--3.5") grounds neither 3.5 nor -3.5.
    pair(strike("-3.5", functional_strike="-3.5"), strike("-2.5", functional_strike="-2.5"))
    pair(doubled_minus("-3.5"), doubled_minus("-2.5"), REVIEW, "G4")
