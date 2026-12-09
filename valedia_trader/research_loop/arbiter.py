"""Compare settlement terms for the Stage 0 subset of Kalshi binary contracts."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timezone
from decimal import Decimal
import re
import unicodedata
from typing import Literal, NamedTuple
from urllib.parse import urlsplit

__all__ = ["Verdict", "compare_terms"]

_Row = Mapping[str, object]


class Verdict(NamedTuple):
    status: Literal["SAME_TERMS", "DIFFERENT_TERMS", "UNPARSED_NEEDS_REVIEW"]
    gate: str | None = None
    reason: str | None = None


class _Template(NamedTuple):
    kind: str
    rule: re.Pattern[str]
    comparators: Mapping[str, str]


_NUMBER = r"[+-]?(?:(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|\.[0-9]+)"
_NUMBER_TOKEN = re.compile(rf"(?<![\w.,+-]){_NUMBER}(?![\w+-]|[.,][0-9])")
_MONTH_NAMES = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_MONTHS = {name: month for month, full in enumerate(_MONTH_NAMES, 1) for name in (full, full[:3])}
_MONTH = "|".join(_MONTHS)
_DATE_TOKEN = re.compile(
    rf"(?<![\w-])(?:[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}|(?:{_MONTH}) [0-9]{{1,2}},? [0-9]{{4}}"
    rf"|[0-9]{{1,2}} (?:{_MONTH}) [0-9]{{4}})(?![\w-])"
)

# Each rule is consumed in full. In particular the subject, units, and affirmative
# resolution are finite choices. A free-text subject could hide another predicate.
_METRIC_UNITS = {
    "the central park high": ("", "degrees"),
    "the high temperature in central park": ("", "degrees"),
    "the cpi inflation rate": ("", "%", "percent", "percentage points"),
    "the federal funds rate": ("", "%", "percent", "percentage points", "bps"),
    "the bitcoin price": ("", "$"),
    "the ethereum price": ("", "$"),
    "the s&p 500 index": ("", "points"),
    "the nasdaq-100 index": ("", "points"),
}
_METRIC = rf"(?P<metric>{'|'.join(map(re.escape, _METRIC_UNITS))})"
_DATELESS_TITLE = {
    "detroit wins a home game": "will detroit win a home game?",
    "the federal reserve announces a rate cut": "will the federal reserve announce a rate cut?",
    "the sec approves a spot bitcoin etf": "will the sec approve a spot bitcoin etf?",
}
_OCCURRENCE = rf"(?P<occurrence>{'|'.join(map(re.escape, _DATELESS_TITLE))})"
_THRESHOLD = r"(?:(?P<currency>\$)<strike>|<strike>(?P<unit>%| degrees| bps| percent| percentage points| points)?)"
_YES = r", (?:then )?(?:the|this) market (?:resolves|will resolve) to yes\.?"
_TEMPLATES = (
    _Template("strike", re.compile(rf"if {_METRIC} is (?P<phrase>[a-z ]+) {_THRESHOLD}{_YES}"), {
        "above": "greater", "strictly above": "greater", "more than": "greater",
        "greater than": "greater", "over": "greater",
        "at or above": "greater_or_equal", "equal to or above": "greater_or_equal",
        "equal to or greater than": "greater_or_equal", "equal to or more than": "greater_or_equal",
        "equal to or over": "greater_or_equal", "greater than or equal to": "greater_or_equal",
        "at least": "greater_or_equal", "no less than": "greater_or_equal",
        "below": "less", "strictly below": "less", "less than": "less",
        "fewer than": "less", "under": "less",
        "at or below": "less_or_equal", "equal to or below": "less_or_equal",
        "equal to or less than": "less_or_equal", "equal to or under": "less_or_equal",
        "less than or equal to": "less_or_equal", "at most": "less_or_equal", "no more than": "less_or_equal",
    }),
    _Template("strike", re.compile(rf"if {_METRIC} is {_THRESHOLD} (?P<phrase>[a-z ]+){_YES}"), {
        "or more": "greater_or_equal", "or higher": "greater_or_equal", "or above": "greater_or_equal",
        "or less": "less_or_equal", "or lower": "less_or_equal", "or below": "less_or_equal",
    }),
    _Template("strike", re.compile(rf"if {_METRIC} (?P<phrase>[a-z ]+) {_THRESHOLD}{_YES}"), {
        "exceeds": "greater", "reaches or exceeds": "greater_or_equal",
    }),
    _Template("date", re.compile(rf"if {_OCCURRENCE} (?P<phrase>[a-z ]+) <date>{_YES}"), {
        "before": "less", "by": "less_or_equal", "on or before": "less_or_equal",
        # These forms have a known comparator but cannot pass the cumulative deadline gate.
        "at or before": "less_or_equal", "no later than": "less_or_equal",
        "after": "greater", "on or after": "greater_or_equal", "at or after": "greater_or_equal",
    }),
)
_CUMULATIVE = frozenset(("before", "by", "on or before"))
_DIRECTIONAL = frozenset(("greater", "greater_or_equal", "less", "less_or_equal"))
_SOURCE_ONLY_SECONDARY = frozenset(("", "use the final daily report.", "use the league's official results."))


def _text(value: object) -> str | None:
    return " ".join(value.casefold().split()) if isinstance(value, str) else None


def _nonblank(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


# A placeholder written where a name belongs, compared after dropping case, spaces and punctuation.
_PLACEHOLDER_NAMES = frozenset((
    "", "na", "nan", "none", "null", "nil", "tbd", "tba", "tbc", "unknown", "placeholder",
    "notapplicable", "notavailable", "tobedetermined", "tobeannounced", "tobeconfirmed",
))
# Names reserved for documentation, testing or private networks never host real contract terms.
_RESERVED_TLDS = frozenset(("test", "invalid", "local", "localdomain", "internal", "lan", "home", "arpa", "onion"))
# Any label, not only the top one: example.io, example.co.uk and localhost.localdomain are not real hosts.
_RESERVED_LABELS = frozenset(("example", "localhost"))
_PLACEHOLDER_LABELS = frozenset(("tbd", "tba", "tbc", "none", "null", "nil", "unknown", "placeholder"))
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_HOST_TLD = re.compile(r"[a-z]{2,63}|xn--[a-z0-9-]{1,59}")


def _placeholder_name(value: str) -> bool:
    return re.sub(r"[\W_]+", "", value.casefold()) in _PLACEHOLDER_NAMES


def _real_host(host: str) -> bool:
    """A dotted DNS name with an alphabetic public-looking top label; IP literals and reserved names fail."""
    labels = host.split(".")
    if len(labels) < 2 or not all(_HOST_LABEL.fullmatch(label) for label in labels):
        return False
    if not _HOST_TLD.fullmatch(labels[-1]) or labels[-1] in _RESERVED_TLDS:
        return False
    if any(label in _RESERVED_LABELS for label in labels):
        return False
    return not any(label in _PLACEHOLDER_LABELS for label in labels)


def _sources(series: _Row) -> set[tuple[str, str]] | None:
    sources = series.get("settlement_sources")
    if not isinstance(sources, list) or not sources:
        return None
    out = set()
    for source in sources:
        if not isinstance(source, Mapping) or source.keys() != {"name", "url"}:
            return None
        name, url = _nonblank(source["name"]), _terms_url(source["url"])
        if name is None or _placeholder_name(name) or url is None:
            return None
        out.add((name, url))
    return out


def _terms_url(value: object) -> str | None:
    url = _nonblank(value)
    # Whitespace, control and invisible format characters (e.g. U+200B) can make two URLs look identical.
    if not url or any(ord(char) < 33 or char.isspace() or unicodedata.category(char) in ("Cc", "Cf")
                      for char in url):
        return None
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
        if (parts.scheme == "https" and host and _real_host(host)
                and parts.username is None and parts.password is None and port != 0):
            return url
    except ValueError:
        pass
    return None


def _terms_gate(left: _Row, right: _Row, hashes: tuple[str | None, str | None]) -> Verdict | None:
    left_sources, right_sources = _sources(left), _sources(right)
    sources_known = left_sources is not None and right_sources is not None
    if sources_known and left_sources != right_sources:
        return Verdict("DIFFERENT_TERMS", "G1", "Settlement source sets differ")
    if any(h is not None and (not isinstance(h, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", h)) for h in hashes):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G1", "Invalid supplied PDF SHA-256")
    left_hash, right_hash = hashes
    hashes_known = left_hash is not None and right_hash is not None
    if hashes_known and left_hash.lower() != right_hash.lower():
        return Verdict("DIFFERENT_TERMS", "G1", "Terms PDF hashes differ")
    if not sources_known:
        return Verdict("UNPARSED_NEEDS_REVIEW", "G1", "Missing or unrecognized settlement sources")
    if hashes_known:
        return None
    left_url, right_url = _terms_url(left.get("contract_terms_url")), _terms_url(right.get("contract_terms_url"))
    if left_url is not None and left_url == right_url:
        return None
    return Verdict("UNPARSED_NEEDS_REVIEW", "G1", "Need an identical HTTPS terms URL or two matching PDF hashes")


def _decimal(value: object) -> Decimal | None:
    if type(value) not in (str, int, float, Decimal):
        return None
    spelling = str(value).strip()
    return Decimal(spelling.replace(",", "")) if re.fullmatch(_NUMBER, spelling) else None


def _strike_value(market: _Row) -> Decimal | None:
    functional, custom = market.get("functional_strike"), market.get("custom_strike")
    values = []
    if functional is not None and functional != "":
        values.append(_decimal(functional))
    if custom is not None:
        if not isinstance(custom, dict) or len(custom) > 1:
            return None
        for key, value in custom.items():
            if _nonblank(key) is None:
                return None
            values.append(_decimal(value))
    if values and None not in values and len(set(values)) == 1:
        return values[0]
    return None


def _bounds_agree(market: _Row, comparator: str, value: Decimal) -> bool:
    floor, cap = market.get("floor_strike"), market.get("cap_strike")
    if comparator in ("greater", "greater_or_equal"):
        return _decimal(floor) == value and cap is None
    return floor is None and _decimal(cap) == value


def _expiration(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value)
            if timestamp.tzinfo is not None:
                return timestamp.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    return None


def _expirations(market: _Row) -> tuple[datetime, datetime] | None:
    expected = _expiration(market.get("expected_expiration_time"))
    latest = _expiration(market.get("latest_expiration_time"))
    if expected is not None and latest is not None and expected <= latest:
        return expected, latest
    return None


def _calendar_day(token: str) -> date | None:
    try:
        if "-" in token:
            return date.fromisoformat(token)
        first, second, year = token.replace(",", "").split()
        day, month = (first, second) if first.isdigit() else (second, first)
        return date(int(year), _MONTHS[month], int(day))
    except ValueError:
        return None


def _spans(text: str, value: Decimal | date) -> list[tuple[int, int]]:
    token, parse = (_NUMBER_TOKEN, _decimal) if isinstance(value, Decimal) else (_DATE_TOKEN, _calendar_day)
    return [match.span() for match in token.finditer(text) if parse(match[0]) == value]


def _mask(text: str, span: tuple[int, int], value: Decimal | date) -> str:
    start, end = span
    slot = "<strike>" if isinstance(value, Decimal) else "<date>"
    return text[:start] + slot + text[end:]


class _Rule(NamedTuple):
    primary: str
    secondary: str
    comparator: str
    phrase: str
    occurrence: str | None


def _parse_rule(market: _Row, value: Decimal | date, kind: str) -> _Rule | None:
    primary, secondary = _text(market.get("rules_primary")), _text(market.get("rules_secondary"))
    if not primary or secondary is None:
        return None
    slots = _spans(primary, value)
    if len(slots) != 1 or _spans(secondary, value):
        return None
    masked = _mask(primary, slots[0], value)
    for template in _TEMPLATES:
        if template.kind == kind and (match := template.rule.fullmatch(masked)):
            fields = match.groupdict()
            phrase = fields["phrase"]
            if kind == "strike":
                unit = (fields["currency"] or fields["unit"] or "").strip()
                if unit not in _METRIC_UNITS[fields["metric"]]:
                    continue
            if phrase in template.comparators:
                return _Rule(masked, secondary, template.comparators[phrase], phrase, fields.get("occurrence"))
    return None


def _subject_label(title: str, value: Decimal | date, dateless: str | None, phrase: str) -> str | None:
    slots = _spans(title, value)
    if dateless is not None:
        if title == dateless:
            return title
        if len(slots) != 1:
            return None
        masked = _mask(title, slots[0], value)
        dated_title = f"{dateless.removesuffix('?')} {phrase} <date>?"
        return masked if masked == dated_title else None
    if len(slots) != 1:
        return None
    return _mask(title, slots[0], value)


def _same_subject(left: _Row, right: _Row, left_value: Decimal | date, right_value: Decimal | date,
                  rule: _Rule) -> bool:
    left_title, right_title = _text(left.get("title")), _text(right.get("title"))
    if not left_title or not right_title:
        return False
    dateless = _DATELESS_TITLE[rule.occurrence] if rule.occurrence is not None else None
    left_label = _subject_label(left_title, left_value, dateless, rule.phrase)
    right_label = _subject_label(right_title, right_value, dateless, rule.phrase)
    if left_label is None or left_label != right_label:
        return False
    # Other supplied labels must agree too, after masking at most one copy of the slot.
    for field in ("subtitle", "yes_sub_title"):
        labels = []
        for market, value in ((left, left_value), (right, right_value)):
            supplied = market.get(field)
            label = _text(supplied)
            if supplied is not None and label is None:
                return False
            if label is not None:
                slots = _spans(label, value)
                if len(slots) > 1:
                    return False
                if slots:
                    label = _mask(label, slots[0], value)
            labels.append(label)
        if labels[0] != labels[1]:
            return False
    return True


_MASK_TOKENS = ("<strike>", "<date>")
_MASKED_FIELDS = ("title", "subtitle", "yes_sub_title", "rules_primary", "rules_secondary")


def _mask_collision_gate(left: _Row, right: _Row) -> Verdict | None:
    # Supplied text that already holds a slot token would compare equal to a masked value.
    for market in (left, right):
        for field in _MASKED_FIELDS:
            text = _text(market.get(field))
            if text is not None and any(token in text for token in _MASK_TOKENS):
                return Verdict("UNPARSED_NEEDS_REVIEW", "G2", f"The {field} contains a reserved slot token")
    return None


def _schedule_gate(left: _Row, right: _Row) -> Verdict | None:
    for field in ("open_time", "close_time"):
        left_time, right_time = _expiration(left.get(field)), _expiration(right.get(field))
        if left_time is None or right_time is None:
            return Verdict("UNPARSED_NEEDS_REVIEW", "G4", f"Missing or invalid {field}")
        if left_time != right_time:
            return Verdict("UNPARSED_NEEDS_REVIEW", "G4", f"Market {field} instants differ")
    return None


def _early_close_gate(left: _Row, right: _Row) -> Verdict | None:
    flags = left.get("can_close_early"), right.get("can_close_early")
    conditions = _text(left.get("early_close_condition")), _text(right.get("early_close_condition"))
    if any(type(flag) is not bool for flag in flags):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Missing or invalid early-close flag")
    if None in conditions or any(flag and not condition for flag, condition in zip(flags, conditions)):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Missing early-close condition")
    if flags[0] != flags[1] or conditions[0] != conditions[1]:
        return Verdict("DIFFERENT_TERMS", "G4", "Early-close flags or conditions differ")
    if not flags[0] and conditions[0]:
        return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Early-close text contradicts the disabled flag")
    return None


def compare_terms(
    left_market: _Row,
    right_market: _Row,
    left_series: _Row,
    right_series: _Row,
    pair_kind: str,
    *,
    left_pdf_sha256: str | None = None,
    right_pdf_sha256: str | None = None,
) -> Verdict:
    """Compare supplied evidence only, returning the first failing gate."""
    if pair_kind not in ("strike", "date"):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G5", "Unsupported pair kind")
    rows = (left_market, right_market, left_series, right_series)
    if any(not isinstance(row, Mapping) for row in rows):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G5", "A market or series row is missing or not a mapping")
    try:
        # Read every field once through the row's own get(); the gates then see only plain dicts.
        left_market, right_market = (_snapshot(row, _MARKET_FIELDS) for row in rows[:2])
        left_series, right_series = (_snapshot(row, _SERIES_FIELDS) for row in rows[2:])
    except Exception:
        return Verdict("UNPARSED_NEEDS_REVIEW", "G5", "A market or series row cannot be read")
    try:
        return _compare(left_market, right_market, left_series, right_series, pair_kind,
                        (left_pdf_sha256, right_pdf_sha256))
    except Exception:
        # A nested value that misbehaves (a broken list, mapping or str subclass) is doubt, not a crash.
        return Verdict("UNPARSED_NEEDS_REVIEW", "G5", "A supplied value cannot be read")


_MARKET_FIELDS = (
    "title", "subtitle", "yes_sub_title", "rules_primary", "rules_secondary", "strike_type", "market_type",
    "functional_strike", "custom_strike", "floor_strike", "cap_strike", "open_time", "close_time",
    "expected_expiration_time", "latest_expiration_time", "can_close_early", "early_close_condition",
)
_SERIES_FIELDS = ("settlement_sources", "contract_terms_url")


def _snapshot(row: _Row, fields: tuple[str, ...]) -> dict[str, object]:
    return {field: row.get(field) for field in fields}


def _compare(left_market: _Row, right_market: _Row, left_series: _Row, right_series: _Row, pair_kind: str,
             hashes: tuple[str | None, str | None]) -> Verdict:
    for gate in (_mask_collision_gate, _schedule_gate):
        if (verdict := gate(left_market, right_market)) is not None:
            return verdict
    terms = _terms_gate(left_series, right_series, hashes)
    if terms is not None:
        return terms

    left_times, right_times = _expirations(left_market), _expirations(right_market)
    if pair_kind == "date":
        if left_times is None or right_times is None:
            return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Missing or invalid expiry metadata")
        # The expected expiry anchors the normal deadline. Latest is a backstop, not
        # alternative evidence for the date. Both the rule and title use this UTC day.
        left_value, right_value = left_times[0].date(), right_times[0].date()
    else:
        left_value, right_value = _strike_value(left_market), _strike_value(right_market)
        if left_value is None or right_value is None:
            return Verdict("UNPARSED_NEEDS_REVIEW", "G2", "Missing or inconsistent strike metadata")
        left_custom, right_custom = left_market.get("custom_strike"), right_market.get("custom_strike")
        if left_custom != right_custom:
            # _strike_value admits only None or a one-key mapping whose value spells the strike itself.
            if not left_custom or not right_custom:
                return Verdict("UNPARSED_NEEDS_REVIEW", "G2", "Custom strike metadata is incomplete across the pair")
            if left_custom.keys() != right_custom.keys():
                return Verdict("DIFFERENT_TERMS", "G2", "Custom strike keys differ")
            return Verdict("UNPARSED_NEEDS_REVIEW", "G2", "Custom strike values carry the ladder strike")

    left_rule = _parse_rule(left_market, left_value, pair_kind)
    right_rule = _parse_rule(right_market, right_value, pair_kind)
    if left_rule is None or right_rule is None:
        return Verdict("UNPARSED_NEEDS_REVIEW", "G2", "No complete affirmative rule template with one grounded slot")
    if left_rule != right_rule:
        return Verdict("DIFFERENT_TERMS", "G2", "Rules differ outside the paired slot")
    if left_rule.secondary not in _SOURCE_ONLY_SECONDARY:
        return Verdict("UNPARSED_NEEDS_REVIEW", "G2", "Secondary rules are outside the source-only wording")
    strike_types = left_market.get("strike_type"), right_market.get("strike_type")
    if any(not isinstance(kind, str) or kind not in _DIRECTIONAL for kind in strike_types):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G3", "Unsupported strike type")
    if any(kind != left_rule.comparator for kind in strike_types):
        return Verdict("DIFFERENT_TERMS", "G3", "Comparator wording disagrees with strike type")

    if left_times is None or right_times is None:
        return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Missing or invalid expiry metadata")
    if pair_kind == "strike":
        if not (_bounds_agree(left_market, left_rule.comparator, left_value)
                and _bounds_agree(right_market, right_rule.comparator, right_value)):
            return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Strike bounds disagree with the active threshold")
        if left_times != right_times:
            return Verdict("DIFFERENT_TERMS", "G4", "Strike expiration times differ")
    else:
        if left_rule.phrase not in _CUMULATIVE:
            return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Date template is outside supported cumulative deadlines")
        if left_times[0].time() != right_times[0].time():
            return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Expected UTC deadline clock times differ")

    if not _same_subject(left_market, right_market, left_value, right_value, left_rule):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Market titles or subject labels do not establish the same subject")
    early_close = _early_close_gate(left_market, right_market)
    if early_close is not None:
        return early_close
    if any(market.get("market_type") != "binary" for market in (left_market, right_market)):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G5", "Unsupported or missing market type")
    return Verdict("SAME_TERMS")
