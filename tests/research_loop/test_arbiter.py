from itertools import product

import pytest

from valedia_trader.research_loop.arbiter import compare_terms
from valedia_trader.venues.kalshi_data import normalize_market


TERMS_URL = "https://kalshi.example/terms/KXHIGHNY.pdf"
NOAA = {"name": "NOAA", "url": "https://weather.example/"}
STATION = {"name": "Central Park Station", "url": "https://station.example/"}
SERIES = {"ticker": "KXHIGHNY", "settlement_sources": [NOAA, STATION], "contract_terms_url": TERMS_URL}
HASH = "a1" * 32
OTHER_HASH = "2b" * 32
REVIEW = "UNPARSED_NEEDS_REVIEW"
DIFFERENT = "DIFFERENT_TERMS"
SAME = "SAME_TERMS"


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
        "close_time": "2026-11-12T06:00:00Z", "expected_expiration_time": "2026-11-12T15:00:00Z",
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
    ({}, {"settlement_sources": [dict(NOAA, url="https://other.example/"), STATION]}, (None, None), DIFFERENT),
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
    ({"contract_terms_url": "HTTPS://kalshi.example/terms.pdf"},
     {"contract_terms_url": "HTTPS://kalshi.example/terms.pdf"}, (None, None), SAME),
    ({}, {"contract_terms_url": "https://kalshi.example/terms/other.pdf"}, (None, None), REVIEW),
    ({}, {"contract_terms_url": "https://kalshi.example/terms/other.pdf"}, (HASH, HASH), SAME),
    ({}, {"contract_terms_url": "https://kalshi.example/terms/other.pdf"}, (HASH, OTHER_HASH), DIFFERENT),
])
def test_g1_sources_and_terms_evidence(left, right, hashes, status):
    result = compare_terms(strike(), strike(68), SERIES | left, SERIES | right, "strike",
                           left_pdf_sha256=hashes[0], right_pdf_sha256=hashes[1])
    check(result, status, None if status == SAME else "G1")


@pytest.mark.parametrize("url", ["N/A", "TBD", "   ", "", 123, "http://kalshi.example/terms.pdf", "https://",
                                 "https://[invalid", "https://kalshi.example/bad url",
                                 "https://kalshi.example:bogus/terms.pdf", "https://kalshi.example:0/terms.pdf",
                                 "https://someone@kalshi.example/terms.pdf", "https://bad\\host/terms.pdf"])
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
    pair(strike(68, custom_strike={"High": "68.0"}), strike(68, custom_strike={"High": "68"}), DIFFERENT, "G2")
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
                       strike(74, can_close_early=True), strike(76, custom_strike={"High": "76"})]
    date_variants = [deadline(12), deadline(20), deadline(20, "after", strike_type="greater"),
                     deadline(22, title=None), deadline(24, latest_expiration_time=None)]
    terms_variants = [(SERIES, None), (SERIES, HASH), (SERIES, OTHER_HASH),
                      (SERIES | {"settlement_sources": [NOAA]}, HASH),
                      (SERIES | {"contract_terms_url": None}, HASH),
                      (SERIES | {"contract_terms_url": None}, None)]
    for kind, markets in (("strike", strike_variants), ("date", date_variants)):
        inputs = list(product(markets, terms_variants))
        for (left, (left_series, left_hash)), (right, (right_series, right_hash)) in product(inputs, repeat=2):
            assert compare_terms(
                left, right, left_series, right_series, kind, left_pdf_sha256=left_hash, right_pdf_sha256=right_hash,
            ) == compare_terms(
                right, left, right_series, left_series, kind, left_pdf_sha256=right_hash, right_pdf_sha256=left_hash,
            )
