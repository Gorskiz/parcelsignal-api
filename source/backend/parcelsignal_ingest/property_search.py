"""Address/PID matching shared by property research and public map lookup."""

from __future__ import annotations

import re


# Keep this order/expression identical to idx_pi_location_search. A single
# trigram index serves address, community, municipality and identifier lookup.
SEARCH_COLUMNS = ("civic_address", "community", "municipal_unit", "county", "pid", "aan")
SEARCH_TEXT_SQL = " || ' ' || ".join(f"COALESCE({name}, '')" for name in SEARCH_COLUMNS)
SEARCH_NUMBERS_SQL = f"regexp_split_to_array(({SEARCH_TEXT_SQL}), '[^0-9]+')"

_STREET_TYPES = (
    ("st", "street"), ("rd", "road"), ("av", "ave", "avenue"),
    ("dr", "drive"), ("ct", "crt", "court"), ("cr", "cres", "crescent"),
    ("blvd", "boulevard"), ("ln", "lane"), ("pl", "place"),
    ("ter", "terr", "terrace"), ("hwy", "highway"), ("cir", "circle"),
    ("tra", "trl", "trail"), ("pky", "pkwy", "parkway"), ("sq", "square"),
    ("ext", "exten", "extension"), ("hts", "heights"), ("pk", "park"),
    ("clo", "close"), ("rg", "ridge"), ("landng", "landing"), ("ac", "acres"),
)
_ALIASES = {word: group for group in _STREET_TYPES for word in group}
# St can mean Saint or Street; the expanded words are not interchangeable.
_ALIASES.update({"saint": ("saint", "st"), "st": ("st", "street", "saint")})


def parse_identifier(query: str) -> tuple[str | None, list[str]] | None:
    """Recognize identifiers only; never extract a civic number from an address."""
    text = query.strip()
    match = re.fullmatch(r"(?i)(PID|AAN)\s*[:#-]?\s*([0-9]{1,8})", text)
    if match:
        kind, digits = match[1].lower(), match[2]
    elif re.fullmatch(r"[0-9]{1,8}", text):
        kind, digits = None, text
    elif re.match(r"(?i)^(PID|AAN)\b", text):
        return (None, [])
    else:
        return None
    return kind, list(dict.fromkeys((digits.zfill(8), digits)))


def property_search_clause(query: str, columns: set[str] | None = None) -> tuple[str, list[str]]:
    """Build an indexed predicate, treating punctuation as word separators.

    Word boundaries prevent civic 2368 from matching 12368. The final word
    can be unfinished for autocomplete; street types match both full and
    abbreviated source spellings. User input is always a bound parameter.
    """
    available = set(SEARCH_COLUMNS) if columns is None else columns
    identifier = parse_identifier(query)
    if identifier is not None:
        kind, candidates = identifier
        identifiers = [name for name in ("pid", "aan") if name in available and (kind is None or name == kind)]
        if not candidates or not identifiers:
            return "FALSE", []
        placeholders = ",".join("%s" for _ in candidates)
        return "(" + " OR ".join(f"{name} IN ({placeholders})" for name in identifiers) + ")", candidates * len(identifiers)
    tokens = re.findall(r"[^\W_]+", query.casefold())
    if not tokens:
        return "FALSE", []
    words = []
    for i, token in enumerate(tokens):
        aliases = _ALIASES.get(token) if i > 0 or token in ("saint", "st") else None
        word = "(" + "|".join(aliases) + ")" if aliases else re.escape(token)
        # Digits and recognized street types must be complete words.
        end = r"\M" if token.isdigit() or aliases or i < len(tokens) - 1 else ""
        words.append(r"\m" + word + end)
    pattern = ".*".join(words)
    expression = " || ' ' || ".join(f"COALESCE({name}, '')" for name in SEARCH_COLUMNS if name in available)
    if not expression:
        return "FALSE", []
    clause, params = f"({expression}) ~* %s", [pattern]
    # A query such as "90 Q-7 RD" has no selective three-character words.
    # Trigrams alone can scan most of the index/table. Numeric tokens provide
    # an indexed candidate intersection; the regex still checks word boundaries,
    # order and spelling. Search every field here to preserve numeric communities.
    numbers = list(dict.fromkeys(token for token in tokens if re.fullmatch(r"[0-9]{1,2}", token)))
    if numbers:
        placeholders = ", ".join("%s" for _ in numbers)
        clause += f" AND regexp_split_to_array(({expression}), '[^0-9]+') @> ARRAY[{placeholders}]"
        params.extend(numbers)
    return clause, params
