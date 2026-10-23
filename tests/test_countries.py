"""Country matching and flags: the alias tables, and the normalisation under them.

`events.country` is free text written by an agent, so the ban list and the
stored row agree about a country only by accident unless something reconciles
their spellings. These are that reconciliation's contract.
"""

from __future__ import annotations

import pytest

from wsnotifier import countries


@pytest.mark.parametrize(
    "name",
    ["Russia", "russia", "  RUSSIA  ", "Russian Federation", "russian  federation",
     "RU", " ru ", "RUS"],
)
def test_every_spelling_of_russia_is_one_key(name):
    """The whole point: a ban written as 'Russia' has to hold all of these."""
    assert countries.canonical(name) == countries.canonical("Russia")


def test_an_unknown_name_is_its_own_key():
    """Absence from the table means 'no variants recorded', not 'not a country'.

    This is what keeps `BANNED_COUNTRIES=Belarus` working with no table entry.
    """
    assert countries.canonical("Belarus") == "belarus"
    assert countries.canonical(" BELARUS ") == "belarus"


def test_normalize_leaves_an_unrecognised_name_intact():
    """A comparison key, not a spelling correction."""
    assert countries.normalize("Chinese Taipei") == "chinese taipei"
    assert countries.normalize("Côte d'Ivoire") == "côte d'ivoire"


def test_normalize_drops_a_leading_the():
    assert countries.normalize("The Netherlands") == countries.normalize("Netherlands")


def test_parse_banned_splits_the_env_value():
    """Comma-separated, trimmed, empties dropped - WSN_MCP_ALLOWED_HOSTS' shape."""
    assert countries.parse_banned("Russia, Belarus") == frozenset({"russia", "belarus"})
    assert countries.parse_banned(" Russia ,, ") == frozenset({"russia"})


def test_parse_banned_folds_variants_into_one_key():
    assert countries.parse_banned("Russia, Russian Federation, RU") == frozenset({"russia"})


@pytest.mark.parametrize("raw", ["", "   ", ",", None])
def test_parse_banned_is_empty_when_unset(raw):
    """An empty set is the ban switched off, on every machine that has not asked."""
    assert countries.parse_banned(raw) == frozenset()


def test_is_banned_matches_across_spellings():
    banned = countries.parse_banned("Russia")
    assert countries.is_banned("Russian Federation", banned)
    assert not countries.is_banned("Ukraine", banned)


@pytest.mark.parametrize("country", ["", "   ", None])
def test_a_blank_country_is_never_banned(country):
    assert not countries.is_banned(country, countries.parse_banned("Russia"))


def test_nothing_is_banned_when_the_set_is_empty():
    assert not countries.is_banned("Russia", frozenset())


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Italy", "\U0001f1ee\U0001f1f9"),
        (" united  states ", "\U0001f1fa\U0001f1f8"),
        ("South Korea", "\U0001f1f0\U0001f1f7"),
        ("Chinese Taipei", "\U0001f1f9\U0001f1fc"),
        ("Russia", "\U0001f1f7\U0001f1fa"),
        ("Russian Federation", "\U0001f1f7\U0001f1fa"),
        ("the Netherlands", "\U0001f1f3\U0001f1f1"),
        ("PL", "\U0001f1f5\U0001f1f1"),
    ],
)
def test_a_country_name_resolves_to_its_flag(name, expected):
    assert countries.flag(name) == expected


@pytest.mark.parametrize("name", ["Atlantis", "", "   ", None])
def test_an_unresolvable_country_has_no_flag(name):
    assert countries.flag(name) == ""


@pytest.mark.parametrize(
    "name, expected",
    [
        ("Italy", ("Italy", "IT")),
        (" italy ", ("Italy", "IT")),
        ("USA", ("United States", "US")),
        ("GER", ("Germany", "DE")),
        ("South Korea", ("South Korea", "KR")),
        ("Russian Federation", ("Russia", "RU")),
        ("Chinese Taipei", ("Chinese Taipei", "TW")),
        ("Great Britain", ("United Kingdom", "GB")),
        ("England", ("United Kingdom", "GB")),
        ("Republic of Korea", ("South Korea", "KR")),
        ("Holland", ("Netherlands", "NL")),
        ("Turkiye", ("Turkey", "TR")),
        ("Ivory Coast", ("Ivory Coast", "CI")),
        ("Hong Kong, China", ("China", "CN")),
        ("Hong Kong", ("China", "CN")),
        ("HKG", ("China", "CN")),
        ("Macau, China", ("China", "CN")),
    ],
)
def test_an_event_country_is_stored_under_one_name(name, expected):
    assert countries.event_country(name) == expected


@pytest.mark.parametrize("name", ["Atlantis", "Lombardy, Italy", "", None])
def test_an_event_country_that_is_not_one_resolves_to_nothing(name):
    assert countries.event_country(name) is None


def test_a_rider_from_hong_kong_keeps_the_hong_kong_flag():
    """Only where an event is filed moves to China."""
    assert countries.ioc_flag("HKG") == "\U0001f1ed\U0001f1f0"


@pytest.mark.parametrize(
    "code, expected",
    [
        # IOC codes that are not ISO alpha-3: pycountry alone finds nothing.
        ("SUI", "🇨🇭"),
        ("GER", "🇩🇪"),
        ("NED", "🇳🇱"),
        ("TPE", "🇹🇼"),
        ("KOS", "🇽🇰"),
        # Codes the two systems share fall through to pycountry.
        ("GBR", "🇬🇧"),
        ("ita", "🇮🇹"),
    ],
)
def test_an_ioc_code_resolves_to_its_flag(code, expected):
    assert countries.ioc_flag(code) == expected


@pytest.mark.parametrize("code", ["XYZ", "", None])
def test_an_unknown_ioc_code_has_no_flag(code):
    assert countries.ioc_flag(code) == ""
    assert countries.ioc_flag(code, countries.parse_banned("Russia")) == ""


@pytest.mark.parametrize(
    "banned, code",
    [
        ("Russia", "RUS"),
        ("Russian Federation", "rus"),
        # No alias entry: the code resolves to the country's own name.
        ("Belarus", "BLR"),
        ("Germany", "GER"),
        ("CH", "SUI"),
    ],
)
def test_a_banned_country_gets_the_neutral_flag(banned, code):
    assert countries.ioc_flag(code, countries.parse_banned(banned)) == countries.NEUTRAL_FLAG


def test_a_ban_leaves_every_other_flag_alone():
    banned = countries.parse_banned("Russia")
    assert countries.ioc_flag("GBR", banned) == "🇬🇧"
    assert countries.ioc_flag("RUS") == "🇷🇺"


@pytest.mark.parametrize(
    "alpha_2, expected",
    [
        # The table's inverse: IOC codes that are not ISO alpha-3.
        ("DE", "GER"),
        ("CH", "SUI"),
        ("TW", "TPE"),
        ("XK", "KOS"),
        # Everything else is the ISO alpha-3.
        ("RS", "SRB"),
        ("ru", "RUS"),
    ],
)
def test_an_alpha_2_code_resolves_to_its_ioc_code(alpha_2, expected):
    assert countries.ioc_code(alpha_2) == expected
    assert countries.ioc_iso2(expected) == alpha_2.upper()


@pytest.mark.parametrize("alpha_2", ["ZZ", "GER", "", None])
def test_an_unknown_alpha_2_code_has_no_ioc_code(alpha_2):
    assert countries.ioc_code(alpha_2) is None


@pytest.mark.parametrize("code", ["IWF", "AIN", " iwf ", "ain"])
def test_a_neutral_code_is_neutral(code):
    assert countries.is_neutral(code)


@pytest.mark.parametrize("code", ["RUS", "IWWF", "", None])
def test_a_country_or_nothing_is_not_neutral(code):
    assert not countries.is_neutral(code)
