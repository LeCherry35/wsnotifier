"""Riders and podiums of finished WWA events, from the Rideline app.

The WWA scores its events in Rideline (app.thewwa.com), a FlutterFlow app on
the Firebase project `ridelinev301`. There is no public results page: the data
is in Firestore, readable by any registered account. So, like `cwsa`, this
needs no agent - finding the event is a name and a date, and reading it is
one query:

- **Login** is an ordinary Rideline account (`WWA_RIDELINE_LOGIN`,
  `WWA_RIDELINE_PASSWORD`), signed in through Firebase Auth with the web app's
  public client key. Without them every call answers None and the results
  agent stays the source.
- **`events`** is the catalogue: `name`, `dateStart` (local midnight, stored as
  UTC), `timezoneId`, `type` (`Wakesurf`, `Wakeboard`, or empty), `year`.
- **`results`** is one row per rider per division: `eventRef`,
  `divisionName`, `rank`, `athleteName`, `country` (free text: "United
  States", "korea", "Unknown"), `isFinal`. Until every row is final the
  scoring is still running, and that reads as None: ask again later.
- **Foil** divisions are dropped: this is a wakesurf channel.

Every public function answers None rather than raising. Docs: docs/results.md
§ *Rideline (WWA)*.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zoneinfo
from typing import Any, NamedTuple

from . import countries, iwwf, iwwf_owned
from .cwsa import Results
from .iwwfea import Entrant

#: The web app's Firebase client key, from app.thewwa.com/main.dart.js. It
#: identifies the app, not us: access is the signed-in account's.
API_KEY = "AIzaSyB2PsyeAMLwp-9af034RFj5DVyeZokyJcs"
PROJECT = "ridelinev301"
SIGN_IN_URL = f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={API_KEY}"
DOCUMENTS = f"projects/{PROJECT}/databases/(default)/documents"
QUERY_URL = f"https://firestore.googleapis.com/v1/{DOCUMENTS}:runQuery"
APP_URL = "https://app.thewwa.com"

DEFAULT_TIMEOUT = 20.0

#: How far a catalogue entry's start may be from ours and still be the same event.
DATE_SLACK = dt.timedelta(days=1)

#: The fewest name words two events must share to be one.
MIN_SHARED_WORDS = 2

#: A sponsor tail: everything from "presented by" / "powered by" on.
_SPONSOR = re.compile(r"\b(presented|powered|sponsored)\s+by\b.*$", re.I)
_STOP_WORDS = frozenset({"the", "and", "for", "wwa"})

_MEN = re.compile(r"\b(men|mens|men's|boys?|male)\b", re.I)
_WOMEN = re.compile(r"\b(women|womens|women's|girls?|female|ladies)\b", re.I)
_UNKNOWN_COUNTRY = frozenset({"", "unknown", "n/a", "na", "none", "-"})

#: A nickname in brackets, `Kendall (keke) Brabender`: not part of the name.
_NICKNAME = re.compile(r"\s*\([^)]*\)")


class Card(NamedTuple):
    """One entry of Rideline's event catalogue."""

    id: str
    name: str
    start: dt.date | None
    type: str


# --- Firestore values ------------------------------------------------------


def value(field: dict[str, Any] | None) -> Any:
    """A Firestore REST typed value, unwrapped: `{"integerValue": "3"}` is 3."""
    if not field:
        return None
    kind, raw = next(iter(field.items()))
    if kind == "integerValue":
        return int(raw)
    if kind == "nullValue":
        return None
    return raw


def _fields(document: dict[str, Any]) -> dict[str, Any]:
    return {k: value(v) for k, v in (document.get("fields") or {}).items()}


def _doc_id(document: dict[str, Any]) -> str:
    return str(document.get("name", "")).rsplit("/", 1)[-1]


def local_date(stamp: str | None, zone: str | None) -> dt.date | None:
    """`2026-10-01T04:00:00Z` in `America/New_York` is 2026-10-01."""
    if not stamp:
        return None
    try:
        moment = dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    try:
        return moment.astimezone(zoneinfo.ZoneInfo(zone)).date() if zone else moment.date()
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return moment.date()


# --- the client ------------------------------------------------------------


class LoginFailed(RuntimeError):
    """Credentials were set and Firebase refused them."""


class Client:
    """One signed-in account: a token for its hour, and the catalogue per year."""

    def __init__(self, login: str | None, password: str | None, *, timeout: float = DEFAULT_TIMEOUT):
        self.login = (login or "").strip()
        self.password = password or ""
        self.timeout = timeout
        self.login_error: str | None = None
        self._token: str | None = None
        self._expires = 0.0
        self._years: dict[int, list[Card] | None] = {}

    @property
    def configured(self) -> bool:
        return bool(self.login and self.password)

    @property
    def signed_in(self) -> bool:
        return self._token is not None

    # transport

    def _post(self, url: str, body: Any, token: str | None = None) -> Any:
        headers = {"User-Agent": iwwf.BROWSER_UA, "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(
            url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST"
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def token(self) -> str | None:
        """A valid ID token, signing in when the last one is (nearly) spent."""
        if not self.configured or self.login_error is not None:
            return None
        if self._token and time.monotonic() < self._expires:
            return self._token
        try:
            found = self._post(
                SIGN_IN_URL,
                {"email": self.login, "password": self.password, "returnSecureToken": True},
            )
        except urllib.error.HTTPError as exc:
            # 400 is Firebase saying no: a wrong password, a disabled account.
            self.login_error = _firebase_error(exc)
            return None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None
        self._token = found.get("idToken")
        self._expires = time.monotonic() + max(int(found.get("expiresIn", 3600)) - 300, 60)
        return self._token

    def query(self, structured: dict[str, Any]) -> list[dict[str, Any]] | None:
        """The documents a runQuery returns; None when it could not be asked."""
        token = self.token()
        if token is None:
            return None
        try:
            rows = self._post(QUERY_URL, {"structuredQuery": structured}, token)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None
        if not isinstance(rows, list):
            return None
        return [row["document"] for row in rows if isinstance(row, dict) and "document" in row]

    # the catalogue

    def events(self, year: int) -> list[Card] | None:
        if year not in self._years:
            docs = self.query(
                {
                    "from": [{"collectionId": "events"}],
                    "where": _equal("year", {"stringValue": str(year)}),
                    "limit": 1000,
                }
            )
            self._years[year] = None if docs is None else [_card(d) for d in docs]
        return self._years[year]

    def find_event(self, name: str, start_date: dt.date | None) -> str | None:
        """The one catalogue entry for this name and start; None for none, or a tie."""
        if start_date is None or not self.configured:
            return None
        cards: list[Card] = []
        read = False
        for year in (start_date.year, start_date.year + 1):
            found = self.events(year)
            if found is not None:
                read = True
                cards += found
        if not read:
            return None
        return match(name, start_date, cards)

    # an event's results

    def results(self, event_id: str) -> Results | None:
        docs = self.query(
            {
                "from": [{"collectionId": "results"}],
                "where": _equal("eventRef", {"referenceValue": f"{DOCUMENTS}/events/{event_id}"}),
                "limit": 5000,
            }
        )
        return None if docs is None else parse_results([_fields(d) for d in docs])


def _firebase_error(exc: urllib.error.HTTPError) -> str:
    try:
        return str(json.loads(exc.read().decode("utf-8"))["error"]["message"])
    except Exception:  # noqa: BLE001
        return f"HTTP {exc.code}"


def _equal(field: str, wrapped: dict[str, Any]) -> dict[str, Any]:
    return {"fieldFilter": {"field": {"fieldPath": field}, "op": "EQUAL", "value": wrapped}}


def _card(document: dict[str, Any]) -> Card:
    f = _fields(document)
    return Card(
        id=_doc_id(document),
        name=" ".join(str(f.get("name") or "").split()),
        start=local_date(f.get("dateStart"), f.get("timezoneId")),
        type=str(f.get("type") or "").strip(),
    )


_CLIENTS: dict[tuple[str, str], Client] = {}


def client(cfg: Any) -> Client:
    """This process's client for the configured account (one sign-in per run)."""
    key = (getattr(cfg, "wwa_rideline_login", None) or "", getattr(cfg, "wwa_rideline_password", None) or "")
    if key not in _CLIENTS:
        _CLIENTS[key] = Client(*key)
    return _CLIENTS[key]


# --- matching --------------------------------------------------------------


def name_words(name: str) -> set[str]:
    """The words two spellings of one event share: no sponsor tail, no year, no plural."""
    words = set()
    for word in iwwf_owned._fold(_SPONSOR.sub("", name or "")).split():
        if len(word) < 3 or word.isdigit() or word in _STOP_WORDS:
            continue
        words.add(word[:-1] if len(word) > 4 and word.endswith("s") else word)
    return words


def match(name: str, start_date: dt.date, cards: list[Card]) -> str | None:
    """The card sharing the most name words (at least `MIN_SHARED_WORDS`) within a
    day of `start_date`; None for no such card or a tie. Wakeboard events never
    match: the catalogue holds them beside the wakesurf ones, on the same days."""
    ours = name_words(name)
    scored: dict[str, int] = {}
    for card in cards:
        if card.start is None or abs(card.start - start_date) > DATE_SLACK:
            continue
        if card.type.lower() == "wakeboard":
            continue
        shared = len(ours & name_words(card.name))
        if shared >= MIN_SHARED_WORDS:
            scored[card.id] = max(shared, scored.get(card.id, 0))
    if not scored:
        return None
    best = max(scored.values())
    winners = [card_id for card_id, score in scored.items() if score == best]
    return winners[0] if len(winners) == 1 else None


# --- results ---------------------------------------------------------------


def parse_results(rows: list[dict[str, Any]]) -> Results | None:
    """Entrants and top-three podiums from `results` rows; None unless all are final."""
    if not rows or not all(row.get("isFinal") is True for row in rows):
        return None
    entrants: list[Entrant] = []
    podiums: dict[str, list[dict[str, Any]]] = {}
    placed: list[tuple[int, Entrant]] = []
    for row in rows:
        division = " ".join(str(row.get("divisionName") or "").split())
        name = _name(row.get("athleteName") or row.get("userName"))
        rank = row.get("rank")
        if not division or not name or "foil" in division.lower():
            continue
        entrant = Entrant(
            name=name,
            country=country_code(row.get("country")),
            division=division,
            gender=_gender(division),
        )
        entrants.append(entrant)
        if isinstance(rank, int):
            placed.append((rank, entrant))
    if not entrants:
        return None
    # Pro, then Open, then the rest, as the post lists them.
    for rank, entrant in sorted(placed, key=lambda p: (_tier(p[1].division), p[1].division, p[0])):
        if 1 <= rank <= 3:
            podiums.setdefault(entrant.division, []).append(
                {"name": entrant.name, "country": entrant.country, "rank": rank}
            )
    return Results(entrants, [{"division": d, "placings": p} for d, p in podiums.items()])


def _name(raw: Any) -> str:
    """As registered, less a bracketed nickname; `DONGJUN LEE` is `Dongjun Lee`.
    Mixed case (`JB O'Neill`) is the rider's own and kept."""
    name = " ".join(_NICKNAME.sub(" ", str(raw or "")).split())
    letters = [c for c in name if c.isalpha()]
    if len(letters) > 1 and all(c.isupper() for c in letters):
        name = name.title()
    return name


def _tier(division: str) -> int:
    first = division.split()[0].lower() if division.split() else ""
    return {"pro": 0, "open": 1}.get(first, 2)


def _gender(division: str) -> str | None:
    if _WOMEN.search(division):
        return "F"
    if _MEN.search(division):
        return "M"
    return None


def country_code(text: Any) -> str | None:
    """The IOC code for Rideline's free-text country; None when it says nothing."""
    plain = " ".join(str(text or "").split())
    if plain.lower() in _UNKNOWN_COUNTRY:
        return None
    for guess in (plain, plain.split(",")[0], plain.split()[-1]):
        alpha_2 = countries.iso2(guess.strip())
        if alpha_2:
            return countries.ioc_code(alpha_2)
    return None


# --- links -----------------------------------------------------------------


def page_url(event_id: str) -> str:
    """The event in the Rideline web app: the post's `Full results` link."""
    return f"{APP_URL}/eventDetails?eventRef={urllib.parse.quote(f'events/{event_id}', safe='')}"


def id_of(url: str | None) -> str | None:
    """The Rideline event id a `page_url` names, else None."""
    parts = urllib.parse.urlsplit(url or "")
    if (parts.hostname or "") != urllib.parse.urlsplit(APP_URL).hostname:
        return None
    ref = urllib.parse.parse_qs(parts.query).get("eventRef", [""])[0]
    found = ref.rsplit("/", 1)[-1]
    return found or None


def page_for(cfg: Any, event: Any, *, lookup: bool = True) -> str | None:
    """The Rideline event id for this event: stored, else the catalogue's match."""
    stored = id_of(getattr(event, "results_url", None))
    if stored or not lookup:
        return stored
    return client(cfg).find_event(event.name, event.start_date)
