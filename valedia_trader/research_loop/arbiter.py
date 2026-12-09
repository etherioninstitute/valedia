"""Compare settlement terms for the Stage 0 subset of Kalshi binary contracts.

Callers must supply `series_ticker` on each market row. Real /markets rows do not carry it, so derive it from the
market's event (the event's series) before calling. Without it every pair is UNPARSED_NEEDS_REVIEW at G1.
The rule, title and label templates cover synthetic Stage 0 wording only; templates for real Kalshi wording are a
later task, and until then real rows also end in review.

The placeholder and text rules trade some false reviews for safety, and will be revisited with the real-wording
templates:
- Placeholders: a leading listed word, or a whole-value word such as "0" or "test", sends the pair to review, so
  real values such as the title "None of the above" or the source "NA Weather" refuse too. In a URL path every
  letter-and-digit token, and every run of adjacent tokens, is tested, so real paths such as /docs/0.9/,
  na-kxfed.pdf, /v1.0/terms.pdf, /rules/example/kxfed.pdf or /no/ne.pdf refuse. Host labels face the same token
  test, so hosts such as x.com, test.com or default-docs.com refuse. "Missing", "unavailable", "blank" and
  "unspecified" are placeholders everywhere (a source named "Missing Persons Bureau" refuses); "default" only in
  URLs, because "default" is a real settlement_bounds_type.
- Names and codes (tickers, source names, settlement_bounds_type, early_close_condition, URL path segments) must be
  printable ASCII after NFKC, so an accented source name or a curly apostrophe in an early-close condition refuses.
  Source names that differ only in case refuse rather than count as different sources.
- Titles and labels must be printable ASCII after NFKC, so "São Paulo high" or "Zürich" refuses.
- Labels follow a closed grammar: one comparator (above, below, at least, at most, more than, less than; or the
  suffixes or above, or below), the market's own strike as a plain decimal in exactly the rule's unit (a leading
  $, or a % or bps suffix; no unit for a rule in degrees, points or no unit), or for date contracts one rule
  deadline phrase and the market's own date as 2026-11-12 or November 12, 2026. Everything else refuses: "No",
  "", "Over 5%", "Above 5" under a % rule, "5 percent or less", "No more than 5", "Above 66 degrees",
  "Before 11/12/2026", "between 5 and 6" (the rules are single-threshold), and units such as °F, °C or ¢, which
  are not ASCII.
- Market titles use a closed vocabulary: the series title's own words, month and weekday names, a few function
  words, "?" and the date separators "-" and ","; tokens split on spaces and punctuation only, and one that mixes
  digits and letters ("5pct") refuses. A strike title holds no digit; no comparator, move, negation, unit or
  number word, nor an inflection of one (above, than, between, cut, cuts, cutting, raise, lower, top, rise, fall,
  not, no, never, percent, bps, point, six, dozen, hundreds, second; also "notes", "tops", "falls"); and no word
  made only of Roman-numeral letters ("vi", "lx", but also "mid", "mix", "civil", "i"). A date title's numbers
  must be its own date in its template. So "Highest temperature in Central Park tomorrow?" refuses unless the series title
  holds every one of those words, and "S&P 500 index close?", "CPI over 12 months?", "Fed decision, mid-year" or
  "Fed rate cut?" refuse outright.
- URLs with a query string or fragment, plain or percent-encoded, refuse (a path over 512 characters refuses with
  its URL, below).
- In a rule, "5 percent" and "5%" read as the same unit; "percentage points" stays a different one.
- Any text field longer than 512 characters refuses.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timezone
from decimal import Decimal
import re
import unicodedata
from typing import Literal, NamedTuple
from urllib.parse import unquote, urlsplit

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


def _compared_text(value: object, *, rule: bool = False) -> str | None:
    """A title or label as compared: printable ASCII after NFKC (no control or format character, so no bidi or
    zero-width trick), case folded, spaces collapsed; None (review) otherwise. Titles and labels then face a closed
    grammar. A rule (rule=True) is only NFKC-normalised: rules are fixed templates whose text, apart from the one
    masked slot, must be identical across the pair, so line breaks and non-ASCII letters are allowed there.
    Either way numbers must be ASCII digits, since NFKC would turn a superscript or fullwidth 5 into a plain 5."""
    if not isinstance(value, str):
        return None
    if any(unicodedata.category(char)[0] == "N" and not "0" <= char <= "9" for char in value):
        return None
    # A rule's format characters need no check here: no template, metric or allowlisted secondary holds one.
    text = unicodedata.normalize("NFKC", value) if rule else _ascii_name(value)
    return None if text is None else " ".join(text.casefold().split())


_MONTH_NAMES = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
                "november", "december")
_TITLE_WORDS = frozenset((
    # function words
    "the", "in", "on", "by", "of", "at", "for", "will", "be", "is", "a", "an", "and", "or", "to", "than", "?",
    # date-title words, and the date separators inside 2026-11-12 and May 1, 2026
    "between", "before", "after", "-", ",",
    # month and weekday names
    *_MONTH_NAMES, *(month[:3] for month in _MONTH_NAMES), "sept",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "mon", "tue", "tues", "wed", "thu", "thur", "thurs", "fri", "sat", "sun",
))
# Titles split on whitespace and punctuation only, so "5pct", "6a" and "6or" stay one token each.
_TITLE_TOKEN = re.compile(r"[a-z0-9]+|[^a-z0-9\s]")
# A strike title names no threshold: no digit, no comparator, negation or number word (in any listed inflection),
# no Roman numeral.
_STRIKE_TITLE_WORDS = frozenset((
    # comparators and moves, and the relational words a date title may use
    "above", "below", "beneath", "least", "most", "more", "less", "fewer", "greater", "over", "under", "between",
    "than", "before", "after", "cut", "hike", "raise", "lower", "higher", "increase", "decrease", "exceed",
    "surpass", "top", "drop", "rise", "fall", "reach", "beat",
    # negations
    "not", "no", "never", "none", "neither", "nor", "without",
    # number-like words and units
    "double", "triple", "percent", "pct", "bps", "basis", "point",
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
    "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty", "thirty", "forty",
    "fifty", "sixty", "seventy", "eighty", "ninety", "hundred", "thousand", "million", "billion", "trillion",
    "dozen", "half", "quarter", "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth",
    "ninth", "tenth",
))
_ROMAN = re.compile(r"[ivxlcdm]+")


_INFLECTIONS = ("s", "es", "d", "ed", "ing", "er", "ers")


def _strike_word(token: str) -> bool:
    """A listed strike-title word or an inflection of one: cuts, cutting, hikes, raised, rising, lowers, hundreds.
    Over-broad on purpose (notes reads as not+es, nos as no+s)."""
    bases = {token}
    for suffix in _INFLECTIONS:
        if token.endswith(suffix) and len(token) > len(suffix):
            base = token[:-len(suffix)]
            bases.update((base, base + "e"))
            if len(base) > 1 and base[-1] == base[-2]:
                bases.add(base[:-1])  # cutting, dropping
    return not bases.isdisjoint(_STRIKE_TITLE_WORDS)


def _strike_title_names_a_number(title: str) -> bool:
    """A digit, a strike-title word, or a Roman-numeral-only word (vi, lx; also mid, mix) in a title."""
    return bool(re.search(r"[0-9]", title)) or any(
        _strike_word(token) or _ROMAN.fullmatch(token) for token in _TITLE_TOKEN.findall(title))


def _title_in_vocabulary(title: str, series_title: str) -> bool:
    """Every token of the (ASCII, case-folded) title is a word of the series title, a closed-list word, or a
    number. A token that mixes digits and letters refuses. The series title lends words only: its numbers and
    symbols (the 500 and & of "S&P 500") are not in the vocabulary. Numbers are then checked by kind: a strike
    title holds none, and a date title must match its template with the market's own date."""
    series_tokens = {token for token in _TITLE_TOKEN.findall(series_title) if token.isalpha()}
    for token in _TITLE_TOKEN.findall(title):
        if token.isdigit():
            continue
        if any(char.isdigit() for char in token):
            return False
        if token not in series_tokens and token not in _TITLE_WORDS:
            return False
    return True


def _nonblank(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


# A placeholder written where a name belongs, compared after dropping case, spaces and punctuation.
_PLACEHOLDER_NAMES = frozenset((
    "", "na", "nan", "none", "null", "nil", "tbd", "tba", "tbc", "unknown", "placeholder",
    "notapplicable", "notavailable", "tobedetermined", "tobeannounced", "tobeconfirmed", "todo", "example",
    "missing", "unavailable", "blank", "unspecified",
))
# Words that are placeholders only as the whole value: "Test" is one, "Testing Fed" and KXTEST2026 are not.
_PLACEHOLDER_WHOLE = _PLACEHOLDER_NAMES | {"test", "sample", "dummy", "undefined", "pending", "xxx", "x", "0"}
_SEPARATORS = re.compile(r"[\W_]+")
# URL hosts and paths also refuse "default"; name fields cannot, since "default" is a real settlement_bounds_type.
_URL_PLACEHOLDERS = _PLACEHOLDER_WHOLE | {"default"}
_LONGEST_PLACEHOLDER = max(map(len, _URL_PLACEHOLDERS))
# Cyrillic and Greek letters that read as Latin ones; Cyrillic Н maps to N so the Russian Н/А reads as N/A.
_CONFUSABLES = str.maketrans(
    "АВСЕНКМОРТХУавсенкмортхуΑΒΕΗΚΜΝΟΡΤΧΥαβεηκμνορτχυ",
    "ABCENKMOPTXYabcenkmoptxyABEHKMNOPTXYabehkmnoptxy",
)
# Names reserved for documentation, testing or private networks never host real contract terms.
_RESERVED_TLDS = frozenset(("test", "invalid", "local", "localdomain", "internal", "lan", "home", "arpa", "onion"))
# Any label, not only the top one: example.io, example.co.uk and localhost.localdomain are not real hosts.
_RESERVED_LABELS = frozenset(("example", "localhost"))
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_HOST_TLD = re.compile(r"[a-z]{2,63}|xn--[a-z0-9-]{1,59}")


def _placeholder_text(text: str) -> bool:
    """Placeholder test on normalised, case-folded text, in linear time: a listed name as the whole value once
    separators are dropped, or a listed name followed by a separator and more."""
    if _SEPARATORS.sub("", text) in _PLACEHOLDER_WHOLE:
        return True
    prefix, start = "", 0
    for separator in _SEPARATORS.finditer(text):
        prefix += text[start:separator.start()]
        start = separator.end()
        if len(prefix) > _LONGEST_PLACEHOLDER:
            return False
        if prefix and start < len(text) and prefix in _PLACEHOLDER_NAMES:
            return True
    return False


def _placeholder_name(value: str) -> bool:
    """The one placeholder test (N/A, n.a, t.b.d, TODO, test; N/A-26, TBD-26). It reads the value after NFKC
    (fullwidth, circled or bold letters, № become plain ones) and after mapping Cyrillic and Greek look-alikes, and
    also with every compatibility character dropped (so N/A™, N/Aᵀᴹ and N/Aª still read as N/A)."""
    plain = "".join(char for char in value if unicodedata.normalize("NFKC", char) == char)
    return any(_placeholder_text(unicodedata.normalize("NFKC", variant).translate(_CONFUSABLES).casefold())
               for variant in (value, plain))


def _ascii_name(value: str) -> str | None:
    """A name or code (ticker, source name, bounds type, early-close condition, terms-URL segment) as NFKC
    printable ASCII. None when it holds a control or format character (bidi, zero-width) or when NFKC leaves
    anything outside 0x20-0x7E: an allowlist, so look-alike letters and new symbols cannot slip through."""
    if any(unicodedata.category(char) in ("Cc", "Cf") for char in value):
        return None
    text = unicodedata.normalize("NFKC", value)
    return text if all(" " <= char <= "~" for char in text) else None


def _real_host(host: str) -> bool:
    """A dotted DNS name with an alphabetic public-looking top label; IP literals and reserved names fail."""
    labels = host.split(".")
    if len(labels) < 2 or not all(_HOST_LABEL.fullmatch(label) for label in labels):
        return False
    if not _HOST_TLD.fullmatch(labels[-1]) or labels[-1] in _RESERVED_TLDS:
        return False
    if any(label in _RESERVED_LABELS for label in labels):
        return False
    # Every label token and run of tokens faces the full placeholder list, as a path does: n-a.com, todo.com.
    return not _placeholder_tokens(_PATH_TOKEN.findall(host.casefold()))


def _sources(series: _Row) -> set[tuple[str, str]] | None:
    sources = series.get("settlement_sources")
    if not isinstance(sources, list) or not sources:
        return None
    out = set()
    for source in sources:
        if not isinstance(source, Mapping) or source.keys() != {"name", "url"}:
            return None
        name, url = _nonblank(source["name"]), _https_url(source["url"])
        if name is None or _ascii_name(name) is None or _placeholder_name(name) or url is None:
            return None
        if not _clean_path(url, document=False):
            return None
        out.add((_ascii_name(name), url))  # compared after NFKC
    return out


def _https_url(value: object) -> str | None:
    url = _nonblank(value)
    # Whitespace, control and invisible format characters (e.g. U+200B) can make two URLs look identical.
    if not url or any(ord(char) < 33 or char.isspace() or unicodedata.category(char) in ("Cc", "Cf")
                      for char in url):
        return None
    # A query string or fragment can select other content behind the same address.
    if "?" in url or "#" in url:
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


def _terms_url(value: object) -> str | None:
    """An HTTPS URL on a real host whose path names a document: not the site root, no placeholder token."""
    url = _https_url(value)
    return url if url is not None and _clean_path(url, document=True) else None


def _clean_path(url: str, *, document: bool) -> bool:
    """The URL path, percent-decoded first: no "?" or "#" (an encoded query or fragment), printable ASCII
    segments after NFKC, and no placeholder token or run of tokens. A terms document needs a path; a source URL
    may be a site root."""
    path = unquote(urlsplit(url).path)
    if "?" in path or "#" in path:
        return False
    segments = [segment for segment in path.split("/") if segment]
    if (document and not segments) or any(_ascii_name(segment) is None for segment in segments):
        return False
    return not _placeholder_path(path)


_PATH_TOKEN = re.compile(r"[0-9a-z]+")


def _placeholder_path(path: str) -> bool:
    """The placeholder test over a whole decoded path, in linear time. The path is split into letter-and-digit
    tokens on every other character (after NFKC, and again with compatibility characters dropped, as in
    _placeholder_name); every token and every contiguous run of tokens is tested against the placeholder list:
    kxfed-tbd.pdf, t-----/b/d.pdf, to.../be/determined.pdf, n.../o/n/e.pdf. A segment with no name ("-", ".pdf")
    refuses too."""
    # Segments are already printable ASCII after NFKC, so no look-alike letter can remain to be mapped.
    plain = "".join(char for char in path if unicodedata.normalize("NFKC", char) == char)
    for variant in (path, plain):
        text = unicodedata.normalize("NFKC", variant).casefold()
        if any(not _PATH_TOKEN.search(segment.rsplit(".", 1)[0]) for segment in filter(None, text.split("/"))):
            return True
        if _placeholder_tokens(_PATH_TOKEN.findall(text)):
            return True
    return False


def _placeholder_tokens(tokens: list[str]) -> bool:
    """Any token, or run of adjacent tokens joined, that is on the placeholder list."""
    for start in range(len(tokens)):
        run = ""
        # A run longer than the longest placeholder cannot be one, so the scan stays linear.
        for token in tokens[start:]:
            run += token
            if len(run) > _LONGEST_PLACEHOLDER:
                break
            if run in _URL_PLACEHOLDERS:
                return True
    return False


def _terms_gate(left: _Row, right: _Row, hashes: tuple[str | None, str | None]) -> Verdict | None:
    left_sources, right_sources = _sources(left), _sources(right)
    sources_known = left_sources is not None and right_sources is not None
    if sources_known and left_sources != right_sources:
        # Names that differ only in case are not evidence of a different source, nor of the same one.
        folded = [{(name.casefold(), url) for name, url in sources} for sources in (left_sources, right_sources)]
        if folded[0] == folded[1]:
            return Verdict("UNPARSED_NEEDS_REVIEW", "G1", "Settlement source names differ only in case")
        return Verdict("DIFFERENT_TERMS", "G1", "Settlement source sets differ")
    # Exact str only: a str subclass could override lower() and fake equal hashes.
    if any(h is not None and (type(h) is not str or not re.fullmatch(r"[0-9a-fA-F]{64}", h)) for h in hashes):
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
    try:
        spelling = str(value).strip()
    except ValueError:
        return None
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
    metric: str | None
    unit: str


def _parse_rule(market: _Row, value: Decimal | date, kind: str) -> _Rule | None:
    primary = _compared_text(market.get("rules_primary"), rule=True)
    secondary = _compared_text(market.get("rules_secondary"), rule=True)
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
            unit = ""
            if kind == "strike":
                unit = (fields["currency"] or fields["unit"] or "").strip()
                if unit not in _METRIC_UNITS[fields["metric"]]:
                    continue
            if phrase in template.comparators:
                # "5 percent" and "5%" are one unit; "percentage points" is another and is left as written.
                masked = re.sub(r"<strike> percent\b", "<strike>%", masked)
                return _Rule(masked, secondary, template.comparators[phrase], phrase, fields.get("occurrence"),
                             fields.get("metric"), _UNIT_ALIASES.get(unit, unit))
    return None


def _subject_label(title: str, value: date, dateless: str, phrase: str) -> str | None:
    """A date title: the allowlisted occurrence alone, or followed by the rule's phrase and this market's date."""
    if title == dateless:
        return title
    slots = _spans(title, value)
    if len(slots) != 1:
        return None
    masked = _mask(title, slots[0], value)
    return masked if masked == f"{dateless.removesuffix('?')} {phrase} <date>?" else None


_LABEL_FIELDS = ("subtitle", "yes_sub_title", "no_sub_title")
# The closed label grammar: one comparator and the market's own strike, or one deadline phrase and its own date.
_LABEL_PREFIXES = {"above": "greater", "more than": "greater", "below": "less", "less than": "less",
                   "at least": "greater_or_equal", "at most": "less_or_equal"}
_LABEL_SUFFIXES = {"or above": "greater_or_equal", "or below": "less_or_equal"}
_LABEL_NUMBER = r"(?P<currency>\$)?(?P<number>-?[0-9]+(?:\.[0-9]+)?)(?P<unit>%| ?bps)?"
_STRIKE_LABELS = (
    (re.compile(rf"(?P<phrase>{'|'.join(_LABEL_PREFIXES)}) {_LABEL_NUMBER}"), _LABEL_PREFIXES),
    (re.compile(rf"{_LABEL_NUMBER} (?P<phrase>{'|'.join(_LABEL_SUFFIXES)})"), _LABEL_SUFFIXES),
)
_DATE_LABEL = re.compile(
    rf"(?P<phrase>{'|'.join(sorted(_TEMPLATES[3].comparators, key=len, reverse=True))})"
    r" (?P<iso>[0-9]{4}-[0-9]{2}-[0-9]{2}"
    rf"|(?P<month>{'|'.join(_MONTH_NAMES)}) (?P<day>[0-9]{{1,2}}), (?P<year>[0-9]{{4}}))")


def _label_date(match: re.Match[str]) -> date | None:
    try:
        if match["month"]:
            return date(int(match["year"]), _MONTH_NAMES.index(match["month"]) + 1, int(match["day"]))
        return date.fromisoformat(match["iso"])
    except ValueError:
        return None


_UNIT_ALIASES = {"percent": "%"}
# The No side of a contract states the opposite comparator.
_NEGATION = {"greater": "less_or_equal", "less_or_equal": "greater", "greater_or_equal": "less",
             "less": "greater_or_equal"}


def _label(text: str, value: Decimal | date, rule: _Rule, negated: bool = False) -> str | None:
    """A label (ASCII, case folded) as compared across the pair, with its number or date masked; None unless it
    fully matches the closed grammar with this market's own strike or date. It states the rule's comparator in the
    rule's unit or no unit; a negated (No-side) label states the opposite comparator."""
    wanted = _NEGATION[rule.comparator] if negated else rule.comparator
    if isinstance(value, date):
        match = _DATE_LABEL.fullmatch(text)
        if match is None or _label_date(match) != value:
            return None
        phrase = match["phrase"]
        agrees = _TEMPLATES[3].comparators[phrase] == wanted if negated else phrase == rule.phrase
        return f"{phrase} <date>" if agrees else None
    for pattern, comparators in _STRIKE_LABELS:
        match = pattern.fullmatch(text)
        if match is None:
            continue
        # The unit is exactly the rule's: "$" with no suffix, "%" or "bps" with no "$". A rule unit the grammar
        # cannot write (degrees, points) takes a label with no unit.
        if match["currency"] and match["unit"]:
            return None
        unit = "$" if match["currency"] else (match["unit"] or "").strip()
        expected = rule.unit if rule.unit in ("$", "%", "bps") else ""
        if comparators[match["phrase"]] != wanted or Decimal(match["number"]) != value or unit != expected:
            return None
        return f"{text[:match.start('number')]}<strike>{text[match.end('number'):]}"
    return None


def _same_subject(left: _Row, right: _Row, left_value: Decimal | date, right_value: Decimal | date,
                  rule: _Rule, series_title: str | None) -> bool:
    left_title, right_title = _compared_text(left.get("title")), _compared_text(right.get("title"))
    if not left_title or not right_title or not series_title:
        return False
    # The placeholder test reads the title as written: NFKC alone would turn N/Aᵀᴹ into n/atm.
    if _placeholder_name(left.get("title")) or _placeholder_name(right.get("title")):
        return False
    if not (_title_in_vocabulary(left_title, series_title) and _title_in_vocabulary(right_title, series_title)):
        return False
    if rule.occurrence is not None:
        dateless = _DATELESS_TITLE[rule.occurrence]
        left_label = _subject_label(left_title, left_value, dateless, rule.phrase)
        right_label = _subject_label(right_title, right_value, dateless, rule.phrase)
        if left_label is None or left_label != right_label:
            return False
    # A strike title is never masked: it must be the same text and name no number, so it names no strike.
    elif left_title != right_title or _strike_title_names_a_number(left_title):
        return False
    for field in _LABEL_FIELDS:
        labels = []
        for market, value in ((left, left_value), (right, right_value)):
            supplied = market.get(field)
            label = None if supplied is None else _compared_text(supplied)
            negated = field == "no_sub_title"
            if supplied is not None and (label is None or (label := _label(label, value, rule, negated)) is None):
                return False
            labels.append(label)
        if labels[0] != labels[1]:
            return False
    return True


_MASK_TOKENS = ("<strike>", "<date>")
_MASKED_FIELDS = ("title", "subtitle", "yes_sub_title", "no_sub_title", "rules_primary", "rules_secondary")


def _mask_collision_gate(left: _Row, right: _Row) -> Verdict | None:
    # Supplied text that already holds a slot token would compare equal to a masked value.
    for field in _MASKED_FIELDS:
        for market in (left, right):
            text = _compared_text(market.get(field), rule=True)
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


def _identity_gate(left: _Row, right: _Row, left_series: _Row, right_series: _Row) -> Verdict | None:
    event = left.get("event_ticker"), right.get("event_ticker")
    market_series = left.get("series_ticker"), right.get("series_ticker")
    series = left_series.get("ticker"), right_series.get("ticker")
    titles = _text(left_series.get("title")), _text(right_series.get("title"))
    identity = (*event, *market_series, *series, *titles)
    if any(_nonblank(value) is None for value in identity):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G1", "Missing or placeholder event, series or series title identity")
    if any(_ascii_name(value) is None for value in (*event, *market_series, *series)):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G1", "A ticker is not printable ASCII")
    if any(_ascii_name(series_row.get("title")) is None for series_row in (left_series, right_series)):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G1", "A series title is not printable ASCII")
    if any(_placeholder_name(value) for value in identity):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G1", "Missing or placeholder event, series or series title identity")
    if (event[0] != event[1] or market_series[0] != market_series[1] or series[0] != series[1]
            or titles[0] != titles[1] or market_series[0] != series[0]):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G1", "Markets are not from one event of the supplied series")
    return None


_VENUE_VALUES = ("settlement_bounds_type", "price_level_structure", "settlement_timer_seconds")
_VENUE_TIMES = ("expiration_time", "occurrence_datetime")


def _venue_fields_gate(left: _Row, right: _Row) -> Verdict | None:
    """Fields real /markets rows carry beyond the rules: absent on both markets, or present and equal on both."""
    for field in _VENUE_VALUES + _VENUE_TIMES:
        values = left.get(field), right.get(field)
        if values == (None, None):
            continue
        if None in values:
            return Verdict("UNPARSED_NEEDS_REVIEW", "G4", f"The {field} is missing on one market")
        if field in _VENUE_TIMES:
            values = tuple(_expiration(value) for value in values)
            if None in values:
                return Verdict("UNPARSED_NEEDS_REVIEW", "G4", f"Invalid {field}")
        # The bounds type may decide inclusivity, so a blank one is no evidence.
        elif field == "settlement_bounds_type":
            if any(_nonblank(value) is None for value in values):
                return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Blank, placeholder or invalid settlement_bounds_type")
            if any(_ascii_name(value) is None for value in values):
                return Verdict("UNPARSED_NEEDS_REVIEW", "G1", "The settlement_bounds_type is not printable ASCII")
            if any(_placeholder_name(value) for value in values):
                return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Blank, placeholder or invalid settlement_bounds_type")
        if not _same_plain(*values):
            return Verdict("UNPARSED_NEEDS_REVIEW", "G4", f"Market {field} values differ")
    return None


def _early_close_gate(left: _Row, right: _Row) -> Verdict | None:
    flags = left.get("can_close_early"), right.get("can_close_early")
    conditions = _text(left.get("early_close_condition")), _text(right.get("early_close_condition"))
    if any(type(flag) is not bool for flag in flags):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Missing or invalid early-close flag")
    if None in conditions:
        return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Missing or placeholder early-close condition")
    if any(_ascii_name(market.get("early_close_condition")) is None for market in (left, right)):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G1", "The early-close condition is not printable ASCII")
    # Compared after NFKC, so the same text in fullwidth letters is the same condition.
    conditions = tuple(_text(_ascii_name(market.get("early_close_condition"))) for market in (left, right))
    # The placeholder test reads the condition as written (N/A™ is N/A; NFKC alone would make it n/atm).
    if any(flag and _placeholder_name(market.get("early_close_condition"))
           for flag, market in zip(flags, (left, right))):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Missing or placeholder early-close condition")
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
    """Compare supplied evidence only, returning the first failing gate. Symmetric by construction: the pair is
    compared in both orders, and when the two verdicts differ the result is a review with an order-free reason."""
    forward = _compare_once(left_market, right_market, left_series, right_series, pair_kind,
                            left_pdf_sha256, right_pdf_sha256)
    backward = _compare_once(right_market, left_market, right_series, left_series, pair_kind,
                             right_pdf_sha256, left_pdf_sha256)
    if forward == backward:
        return forward
    return Verdict("UNPARSED_NEEDS_REVIEW", "G5", "Verdict depends on market order")


def _compare_once(left_market: _Row, right_market: _Row, left_series: _Row, right_series: _Row, pair_kind: str,
                  left_pdf_sha256: str | None, right_pdf_sha256: str | None) -> Verdict:
    """One ordered comparison; compare_terms runs it both ways."""
    try:
        if type(pair_kind) is not str or pair_kind not in ("strike", "date"):
            return Verdict("UNPARSED_NEEDS_REVIEW", "G5", "Unsupported pair kind")
        rows = (left_market, right_market, left_series, right_series)
        if any(not isinstance(row, Mapping) for row in rows):
            return Verdict("UNPARSED_NEEDS_REVIEW", "G5", "A market or series row is missing or not a mapping")
        # Read every field once through the row's own get(), as plain JSON values; the gates see only those.
        left_market, right_market = (_snapshot(row, _MARKET_FIELDS) for row in rows[:2])
        left_series, right_series = (_snapshot(row, _SERIES_FIELDS) for row in rows[2:])
    except _TooLong:
        return Verdict("UNPARSED_NEEDS_REVIEW", "G5", f"A text field is longer than {_MAX_TEXT} characters")
    except Exception:
        return Verdict("UNPARSED_NEEDS_REVIEW", "G5", "A market or series row cannot be read")
    try:
        return _compare(left_market, right_market, left_series, right_series, pair_kind,
                        (left_pdf_sha256, right_pdf_sha256))
    except Exception:
        # Defence in depth: snapshots hold only plain values, so no gate is expected to raise.
        return Verdict("UNPARSED_NEEDS_REVIEW", "G5", "A supplied value cannot be read")


_MARKET_FIELDS = (
    "event_ticker", "series_ticker", "title", "subtitle", "yes_sub_title", "no_sub_title", "rules_primary",
    "rules_secondary", "strike_type", "market_type", "functional_strike", "custom_strike", "floor_strike",
    "cap_strike", "open_time", "close_time", "expected_expiration_time", "latest_expiration_time",
    "can_close_early", "early_close_condition", *_VENUE_VALUES, *_VENUE_TIMES,
)
_SERIES_FIELDS = ("ticker", "title", "settlement_sources", "contract_terms_url")
_STRIKE_FIELDS = ("functional_strike", "custom_strike", "floor_strike", "cap_strike")
_PLAIN_SCALARS = (str, int, float, bool, type(None), Decimal)
_MAX_TEXT = 512


class _TooLong(ValueError):
    """A text value longer than _MAX_TEXT: refused, which also keeps every text check cheap."""


def _plain(value: object, depth: int = 0) -> object:
    """A copy built only from exact JSON-like builtins; anything else (a subclass, a cycle) raises."""
    if depth > 16:
        raise ValueError("value nests too deeply")
    if type(value) is str and len(value) > _MAX_TEXT:
        raise _TooLong
    if type(value) in _PLAIN_SCALARS:
        return value
    if type(value) is list:
        return [_plain(item, depth + 1) for item in value]
    if type(value) is dict:
        if any(type(key) not in _PLAIN_SCALARS for key in value):
            raise TypeError("mapping key is not a plain scalar")
        if any(type(key) is str and len(key) > _MAX_TEXT for key in value):
            raise _TooLong
        return {key: _plain(item, depth + 1) for key, item in value.items()}
    raise TypeError("value is not plain JSON")


def _same_plain(left: object, right: object) -> bool:
    """Sameness of plain values with type identity at every depth: False is not 0, 1.0 is not 1."""
    if type(left) is not type(right):
        return False
    if type(left) is list:
        return len(left) == len(right) and all(_same_plain(a, b) for a, b in zip(left, right))
    if type(left) is dict:
        return ({(type(key), key) for key in left} == {(type(key), key) for key in right}
                and all(_same_plain(left[key], right[key]) for key in left))
    return left == right


def _snapshot(row: _Row, fields: tuple[str, ...]) -> dict[str, object]:
    return {field: _plain(row.get(field)) for field in fields}


def _compare(left_market: _Row, right_market: _Row, left_series: _Row, right_series: _Row, pair_kind: str,
             hashes: tuple[str | None, str | None]) -> Verdict:
    for gate in (_mask_collision_gate, _schedule_gate, _venue_fields_gate):
        if (verdict := gate(left_market, right_market)) is not None:
            return verdict
    identity = _identity_gate(left_market, right_market, left_series, right_series)
    if identity is not None:
        return identity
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
        # The date is the only ladder slot: any strike field could name another team, asset or size.
        if not all(_same_plain(left_market.get(field), right_market.get(field)) for field in _STRIKE_FIELDS):
            return Verdict("UNPARSED_NEEDS_REVIEW", "G2", "Date markets carry differing strike fields")
    else:
        left_value, right_value = _strike_value(left_market), _strike_value(right_market)
        if left_value is None or right_value is None:
            return Verdict("UNPARSED_NEEDS_REVIEW", "G2", "Missing or inconsistent strike metadata")
        left_custom, right_custom = left_market.get("custom_strike"), right_market.get("custom_strike")
        if not _same_plain(left_custom, right_custom):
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
        bounds = (_bounds_agree(left_market, left_rule.comparator, left_value),
                  _bounds_agree(right_market, right_rule.comparator, right_value))
        if not all(bounds):
            return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Strike bounds disagree with the active threshold")
        if left_times != right_times:
            return Verdict("DIFFERENT_TERMS", "G4", "Strike expiration times differ")
    else:
        if left_rule.phrase not in _CUMULATIVE:
            return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Date template is outside supported cumulative deadlines")
        # The latest expiry is the settlement backstop; its distance from the deadline must match too.
        if left_times[1] - left_times[0] != right_times[1] - right_times[0]:
            return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Date backstops sit at different distances from the deadline")
        if left_times[0].time() != right_times[0].time():
            return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Expected UTC deadline clock times differ")

    if not _same_subject(left_market, right_market, left_value, right_value, left_rule,
                         _compared_text(left_series.get("title"))):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G4", "Market titles or subject labels do not establish the same subject")
    early_close = _early_close_gate(left_market, right_market)
    if early_close is not None:
        return early_close
    if any(market.get("market_type") != "binary" for market in (left_market, right_market)):
        return Verdict("UNPARSED_NEEDS_REVIEW", "G5", "Unsupported or missing market type")
    return Verdict("SAME_TERMS")
