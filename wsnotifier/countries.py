"""Country names as a ban list has to compare them.

`events.country` is a country's English name. `ingest` stores the one name
`event_country` gives its ISO code and skips an event whose country resolves to
none, but rows written before that rule, a hand-added row and the plain dicts
the render layer accepts carry whatever was written: "Russia" and "Russian
Federation" are both the country's name in English and neither is wrong.

That is why the ban list compares keys. A ban list that compared strings
would be a ban on one spelling, and its failure mode is silent - the event
slips into Monday's roundup and nobody finds out until a reader does.

Two further spellings arrive from elsewhere in the project and are worth
recognising for free: `resources.country` is ISO 3166-1 alpha-2 ('RU') and the
IWWF leads carry IOC three-letter codes ('RUS'). Neither of those reaches a post
today, but an operator writing BANNED_COUNTRIES has no reason to know which of
the three spellings the events table happens to use.

Nothing here decides anything. It answers "are these two names the same
country"; `wsnotifier/publish.py` is where that answer stops a post.

`flag` answers "which flag" for the posts. That needs the whole world, so it
uses pycountry rather than a table of its own.
"""

from __future__ import annotations

import pycountry

#: Spellings that mean the same country, normalised, mapped to the key this
#: module compares on.
#:
#: Only a country somebody actually bans needs an entry. A name that is absent
#: canonicalises to itself, so `BANNED_COUNTRIES=Belarus` already matches an
#: event stored as "belarus" or " Belarus " with no table entry at all - what an
#: entry buys is the *variants*. Add a group when a ban needs one and not
#: before: a hand-maintained gazetteer of the world is a liability nobody will
#: keep current, and a half-current one reads as a guarantee it cannot give.
ALIASES: dict[str, str] = {
    "russia": "russia",
    "russian federation": "russia",
    "ru": "russia",
    "rus": "russia",
}


def normalize(name: object) -> str:
    """A country name reduced to what is worth comparing.

    Case, surrounding space, doubled internal space and a leading "the" - the
    four ways two people write the same country without disagreeing about it.
    Everything else is left alone: this is a comparison key, not a spelling
    correction, and a name it does not recognise must survive it intact.
    """
    text = " ".join(str(name or "").split()).casefold()
    if text.startswith("the "):
        text = text[4:]
    return text


def canonical(name: object) -> str:
    """The key this country is known by, whichever of its names was passed.

    An unknown name is its own key. That is what keeps the alias table small:
    absence means "no variants recorded", not "not a country".
    """
    key = normalize(name)
    return ALIASES.get(key, key)


def parse_banned(raw: str | None) -> frozenset[str]:
    """A BANNED_COUNTRIES value as the set of keys to compare against.

    Comma-separated, whitespace-trimmed, empty entries dropped - the same shape
    as WSN_MCP_ALLOWED_HOSTS (`wsnotifier/mcp_server.py`), which is the only
    other list-valued setting in the project. An empty or unset value is an
    empty set, which is how the ban stays off on every machine that has not
    asked for it.
    """
    return frozenset(
        canonical(entry) for entry in (raw or "").split(",") if entry.strip()
    )


def is_banned(country: object, banned: frozenset[str]) -> bool:
    """Whether this country is one the channel refuses to promote.

    A blank country is never banned. `events.country` is NOT NULL so a stored
    row always has one, but this also sees the plain dicts the render layer
    accepts, and "no country given" is not a match for anything.
    """
    if not banned:
        return False
    key = canonical(country)
    return bool(key) and key in banned


#: English names pycountry does not resolve, normalised, mapped to ISO 3166-1
#: alpha-2. A miss costs only the flag, so this need not be complete.
FLAG_ALIASES: dict[str, str] = {
    "russia": "RU",
    "chinese taipei": "TW",
    "turkey": "TR",
    "kosovo": "XK",
    "ivory coast": "CI",
    "uae": "AE",
    "macau": "MO",
    "uk": "GB",
    "great britain": "GB",
    "england": "GB",
    "scotland": "GB",
    "wales": "GB",
    "northern ireland": "GB",
    "republic of ireland": "IE",
    "korea": "KR",
    "republic of korea": "KR",
    "holland": "NL",
    "turkiye": "TR",
    "brunei": "BN",
    "curacao": "CW",
    "cape verde": "CV",
    "macedonia": "MK",
    "palestine": "PS",
    "bosnia": "BA",
    # The federations' own names, as IWWF EMS prints them under `Country`.
    "hong kong, china": "HK",
    "macau, china": "MO",
    "macao, china": "MO",
}

#: Where an event held in a territory is filed: the country it is part of. A
#: rider's flag is not touched by this - `HKG` on a start list stays Hong Kong.
EVENT_TERRITORIES: dict[str, str] = {"HK": "CN", "MO": "CN"}

#: The name `events.country` stores for a code, where pycountry's own
#: (`common_name`, else `name`) is not the one the channel prints.
DISPLAY_NAMES: dict[str, str] = {
    "RU": "Russia",
    "TW": "Chinese Taipei",
    "TR": "Turkey",
    "XK": "Kosovo",
    "CI": "Ivory Coast",
}


#: IOC codes that differ from ISO 3166-1 alpha-3, mapped to alpha-2. The scoring
#: software (`wsnotifier/iwwfea.py`) prints IOC codes, and pycountry reads `SUI`
#: or `GER` as ISO and finds nothing. Shared codes (`GBR`, `ITA`) need no entry.
IOC_TO_ISO2: dict[str, str] = {
    "ALG": "DZ", "ANG": "AO", "ANT": "AG", "ARU": "AW", "BAH": "BS",
    "BAN": "BD", "BAR": "BB", "BER": "BM", "BOT": "BW", "BRN": "BH",
    "BRU": "BN", "BUL": "BG", "CAM": "KH", "CAY": "KY", "CGO": "CG",
    "CHA": "TD", "CHI": "CL", "CRC": "CR", "CRO": "HR", "DEN": "DK",
    "ESA": "SV", "FIJ": "FJ", "GAM": "GM", "GER": "DE", "GRE": "GR",
    "GUA": "GT", "GUI": "GN", "HAI": "HT", "HON": "HN", "INA": "ID",
    "IRI": "IR", "ISV": "VI", "IVB": "VG", "KOS": "XK", "KSA": "SA",
    "KUW": "KW", "LAT": "LV", "LBA": "LY", "LIB": "LB", "MAD": "MG",
    "MAS": "MY", "MGL": "MN", "MON": "MC", "MRI": "MU", "MYA": "MM",
    "NCA": "NI", "NED": "NL", "NEP": "NP", "NGR": "NG", "NIG": "NE",
    "OMA": "OM", "PAR": "PY", "PHI": "PH", "PLE": "PS", "POR": "PT",
    "PUR": "PR", "RSA": "ZA", "SAM": "WS", "SEY": "SC", "SLO": "SI",
    "SOL": "SB", "SRI": "LK", "SUD": "SD", "SUI": "CH", "TAN": "TZ",
    "TGA": "TO", "TOG": "TG", "TPE": "TW", "TRI": "TT", "UAE": "AE",
    "URU": "UY", "VAN": "VU", "VIE": "VN", "ZAM": "ZM", "ZIM": "ZW",
}


def ioc_iso2(code: object) -> str | None:
    """The ISO 3166-1 alpha-2 code for an IOC country code, or None.

    The table first, so an IOC code that is another country's ISO code never
    resolves to that country.
    """
    key = str(code or "").strip().upper()
    if not key:
        return None
    return IOC_TO_ISO2.get(key) or iso2(key)


_ISO2_TO_IOC = {iso: ioc for ioc, iso in IOC_TO_ISO2.items()}


def ioc_code(alpha_2: object) -> str | None:
    """The IOC code for an ISO 3166-1 alpha-2 code, or None.

    The inverse of `ioc_iso2`: the table, else the ISO alpha-3, which is the IOC
    code wherever the table has no entry. So a rider read from a flag (CWSA)
    carries the same code as one read from IWWF's scoring software.
    """
    key = str(alpha_2 or "").strip().upper()
    if len(key) != 2:
        return None
    if key in _ISO2_TO_IOC:
        return _ISO2_TO_IOC[key]
    country = pycountry.countries.get(alpha_2=key)
    return country.alpha_3 if country else None


def iso2(name: object) -> str | None:
    """The ISO 3166-1 alpha-2 code for a country name, or None.

    Exact lookups only - alias table, then pycountry's own names and codes. A
    fuzzy match would put a confident wrong flag in the channel, and an unknown
    name resolving to nothing is the better failure.
    """
    key = normalize(name)
    if not key:
        return None
    code = FLAG_ALIASES.get(key)
    if code is None:
        try:
            code = pycountry.countries.lookup(key).alpha_2
        except LookupError:
            return None
    return code


def event_country(name: object) -> tuple[str, str] | None:
    """(name to store, ISO 3166-1 alpha-2) for an event's country, or None.

    Takes a name, an ISO code or an IOC code, so "USA", "United States" and
    "US" are stored as one country. A territory in `EVENT_TERRITORIES` is filed
    under its country. None means the text names no country this module knows,
    and `ingest` skips the event rather than store it.
    """
    code = ioc_iso2(name)
    if code is None:
        return None
    code = EVENT_TERRITORIES.get(code, code)
    country = pycountry.countries.get(alpha_2=code)
    display = DISPLAY_NAMES.get(code) or (
        getattr(country, "common_name", None) or country.name if country else None
    )
    return (display, code) if display else None


#: What a rider from a banned country gets in place of the flag.
NEUTRAL_FLAG = "\U0001f3f3️"

#: Codes printed for a neutral athlete instead of a country: IWWF entered the
#: Russian riders at the 2026 Worlds as `IWF`, and the IOC's code is `AIN`. True
#: of a medal (the flag the rider competed under), never a rider's nationality.
NEUTRAL_CODES = frozenset({"IWF", "AIN"})


def is_neutral(code: object) -> bool:
    """Whether this code marks a neutral athlete rather than a country."""
    return str(code or "").strip().upper() in NEUTRAL_CODES


def ioc_is_banned(code: object, banned: frozenset[str]) -> bool:
    """Whether an IOC country code names a banned country.

    The code itself first (`RUS` is an alias), then the country's English names
    and ISO code, so `BANNED_COUNTRIES=Belarus` holds `BLR` with no alias entry.
    """
    if not banned:
        return False
    if is_banned(code, banned):
        return True
    iso = ioc_iso2(code)
    country = pycountry.countries.get(alpha_2=iso) if iso else None
    if country is None:
        return False
    names = (iso, *(getattr(country, attr, None) for attr in _NAME_ATTRS))
    return any(is_banned(name, banned) for name in names)


_NAME_ATTRS = ("name", "common_name", "official_name", "alpha_3")


def ioc_flag(code: object, banned: frozenset[str] = frozenset()) -> str:
    """The flag emoji for an IOC country code, or "" if it cannot be resolved.

    `NEUTRAL_FLAG` for a country in `banned`.
    """
    if ioc_is_banned(code, banned):
        return NEUTRAL_FLAG
    iso = ioc_iso2(code)
    return _emoji(iso) if iso else ""


def flag(name: object) -> str:
    """The flag emoji for a country name, or "" if it cannot be resolved."""
    code = iso2(name)
    return _emoji(code) if code else ""


def _emoji(alpha_2: str) -> str:
    """A flag emoji: the alpha-2 code as two regional-indicator letters."""
    return "".join(chr(0x1F1E6 + ord(letter) - ord("A")) for letter in alpha_2.upper())
