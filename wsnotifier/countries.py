"""Country names as a ban list has to compare them.

`events.country` is free text in English - the research schema asks for
"Country name in English" and `ingest` stores whatever the agent wrote, with no
normalisation anywhere along the way. The one Russian event in the catalogue
today reads "Russia", and nothing stops the next pass from writing "Russian
Federation" for the same place: both are the country's name in English and
neither is wrong.

That is the whole reason this module exists. A ban list that compared strings
would be a ban on one spelling, and its failure mode is silent - the event
slips into Monday's roundup and nobody finds out until a reader does.

Two further spellings arrive from elsewhere in the project and are worth
recognising for free: `resources.country` is ISO 3166-1 alpha-2 ('RU') and the
IWWF leads carry IOC three-letter codes ('RUS'). Neither of those reaches a post
today, but an operator writing BANNED_COUNTRIES has no reason to know which of
the three spellings the events table happens to use.

Nothing here decides anything. It answers "are these two names the same
country"; `wsnotifier/publish.py` is where that answer stops a post.
"""

from __future__ import annotations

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
