"""Fetch P2000 alerts and pick the ones that match a config entry.

Fetching and filtering are separate on purpose. Every config entry reads the
same feed, so the coordinator fetches it once (`P2000Api.fetch_feed`) and each
entry filters that shared result on its own (`find_alerts`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from zoneinfo import ZoneInfo

from aiohttp import ClientTimeout

_LOGGER = logging.getLogger(__name__)

_POSTCODE_PREFIX = re.compile(r"^\d{4}\s*[A-Z]{2}\s+")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# A1/A2/B1/B2 (ambulance), P 1..P 5 (brandweer) en "Prio 1" (politie), aan
# het begin van de ruwe pagertekst.
_PRIO_CODE = re.compile(
    r"^(?:(?P<letter>[AB])\s*(?P<ab>[0-2])"
    r"|P\s*(?P<p>[1-5])"
    r"|PRIO\s*(?P<prio>[1-5]))(?=[\s,:\[]|$)",
    re.IGNORECASE,
)
_PRIO1_CODES = frozenset({"A0", "A1", "P1"})

DIENSTID_POLITIE = "1"
DIENSTID_BRANDWEER = "2"
DIENSTID_AMBULANCE = "3"
DIENSTID_KUSTWACHT = "4"
DIENSTID_LIFELINER = "5"
_DIENST_LABELS = {
    DIENSTID_POLITIE: "Politie",
    DIENSTID_BRANDWEER: "Brandweer",
    DIENSTID_AMBULANCE: "Ambulance",
    DIENSTID_KUSTWACHT: "Kustwacht",
    DIENSTID_LIFELINER: "Lifeliner",
}
_LOCAL_TIMEZONE = ZoneInfo("Europe/Amsterdam")
_RESERVED = ("", "gereserveerd")

# De primaire feed begint soms met een aankondiging van de app zelf (id -1,
# dienst "AlarmeringDroid", capcodes als kale getallen). Dat is geen melding;
# zonder filter werd dat bericht vroeger de sensorwaarde, of liet het de
# verwerking vastlopen zodat de sensor op de RSS terugviel.
_ANNOUNCEMENT_SERVICE = "alarmeringdroid"

_SERVICE_MAPPING = {
    DIENSTID_POLITIE: "politie",
    DIENSTID_BRANDWEER: "brandweer",
    DIENSTID_AMBULANCE: "ambu",
    DIENSTID_KUSTWACHT: "kustwacht",
    DIENSTID_LIFELINER: "lifeliner",
}

# Veiligheidsregio's en politie-eenheden. Elke bron spelt ze anders
# ("Noord- en Oost Gelderland", "Noord en Oost Gelderland",
# "noord-en-oost-gelderland", "Brabant Zuid-Oost", "limburg-zuid"), dus er
# wordt vergeleken op letters en cijfers alleen, plus de aliassen hieronder
# voor namen die echt verschillen.
REGIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "groningen": ("Groningen", ()),
    "fryslan": ("Fryslân", ("friesland",)),
    "drenthe": ("Drenthe", ()),
    "ijsselland": ("IJsselland", ()),
    "twente": ("Twente", ()),
    "noord-en-oost-gelderland": ("Noord- en Oost-Gelderland", ()),
    "gelderland-midden": ("Gelderland-Midden", ()),
    "gelderland-zuid": ("Gelderland-Zuid", ()),
    "utrecht": ("Utrecht", ()),
    "noord-holland-noord": ("Noord-Holland Noord", ()),
    "zaanstreek-waterland": ("Zaanstreek-Waterland", ()),
    "kennemerland": ("Kennemerland", ()),
    "amsterdam-amstelland": ("Amsterdam-Amstelland", ()),
    "gooi-en-vechtstreek": ("Gooi en Vechtstreek", ()),
    "flevoland": ("Flevoland", ()),
    "haaglanden": ("Haaglanden", ()),
    "hollands-midden": ("Hollands Midden", ()),
    "rotterdam-rijnmond": ("Rotterdam-Rijnmond", ()),
    "zuid-holland-zuid": ("Zuid-Holland Zuid", ()),
    "zeeland": ("Zeeland", ()),
    "midden-en-west-brabant": ("Midden- en West-Brabant", ()),
    "brabant-noord": ("Brabant-Noord", ()),
    "brabant-zuidoost": ("Brabant-Zuidoost", ()),
    "limburg-noord": ("Limburg-Noord", ()),
    "zuid-limburg": ("Zuid-Limburg", ("limburg-zuid",)),
    "eenheid-noord-nederland": ("Politie Noord-Nederland", ("eenheid noord-nederland",)),
    "eenheid-oost-nederland": ("Politie Oost-Nederland", ("eenheid oost-nederland",)),
    "eenheid-midden-nederland": ("Politie Midden-Nederland", ("eenheid midden-nederland",)),
    "eenheid-noord-holland": ("Politie Noord-Holland", ("eenheid noord-holland",)),
    "eenheid-amsterdam": ("Politie Amsterdam", ("eenheid amsterdam",)),
    "eenheid-den-haag": ("Politie Den Haag", ("eenheid den haag",)),
    "eenheid-rotterdam": ("Politie Rotterdam", ("eenheid rotterdam",)),
    "eenheid-zeeland-west-brabant": (
        "Politie Zeeland-West-Brabant",
        ("eenheid zeeland-west-brabant",),
    ),
    "eenheid-oost-brabant": ("Politie Oost-Brabant", ("eenheid oost-brabant",)),
    "eenheid-limburg": ("Politie Limburg", ("eenheid limburg",)),
}

# De primaire API mag er lang over doen. Op 06-12-2026 gemeten schommelde de
# responstijd tussen 0,2 en 17 seconden, in slechte periodes structureel boven
# de tien; met de oude grens van 8 s liep een deel van de pollingen af terwijl
# de server nog aan het antwoorden was.
_PRIMARY_TIMEOUT = ClientTimeout(total=20)
_BACKUP_TIMEOUT = ClientTimeout(total=10)
# Na een storing van de primaire API eerst een tijd de backups gebruiken. Zo
# kost niet elke ronde opnieuw 20 s wachten voordat de backup aan bod komt.
PRIMARY_RETRY_DELAY = 300
# Vraagt een bron met 429 of 503 om langer te wachten (Retry-After), dan
# houden we ons daaraan, tot dit maximum.
MAX_RETRY_AFTER = 3600
# Herkenbaar voor de beheerders van de bronnen, zonder iets over de gebruiker.
HEADERS = {"User-Agent": "HomeAssistant-P2000 (+https://github.com/rononline/hacs-p2000)"}
# De backups kennen geen serverzijdig filter: voor elke coordinator is het
# dezelfde feed. Binnen een ronde haalt dus maar één coordinator hem op, de
# rest krijgt dat resultaat (ook een fout, anders wacht elke coordinator
# opnieuw 10 s op dezelfde time-out). Korter dan het pollinginterval, zodat
# elke ronde wel verse data ziet.
BACKUP_CACHE_TTL = 20


class P2000CommunicationError(Exception):
    """Raised when all P2000 data sources are unreachable."""


class P2000ResponseError(ValueError):
    """Raised when a P2000 data source returns an invalid response."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _retry_after(response) -> float | None:
    """Seconds a 429/503 response asks us to wait, if it says so."""
    if response.status not in (429, 503):
        return None
    value = str(response.headers.get("Retry-After", "")).strip()
    return min(float(value), MAX_RETRY_AFTER) if value.isdigit() else None


def _describe_exception(exc):
    """Name the exception, because some have nothing to say for themselves.

    `str(asyncio.TimeoutError())` is empty, so a timeout used to log as
    "Fout bij P2000 API: ." -- the one failure that matters here was also the
    one that left no trace of its cause.
    """
    text = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {text}" if text else name


def split_values(value) -> list[str]:
    """Accept both comma-separated text (older entries) and a list."""
    if not value:
        return []
    if isinstance(value, str):
        value = value.split(",")
    return [str(item).strip() for item in value if str(item).strip()]


def _key(text) -> str:
    """Compare names on their letters and digits only, without accents."""
    decomposed = unicodedata.normalize("NFKD", str(text))
    return "".join(
        char for char in decomposed.casefold() if char.isalnum()
    )


_REGION_KEYS = {
    region_id: frozenset(
        {_key(label), _key(region_id), *(_key(alias) for alias in aliases)}
    )
    for region_id, (label, aliases) in REGIONS.items()
}


def _capcode_key(capcode) -> str:
    """Compare capcodes without leading zeros.

    De primaire API schrijft `120115`, de RSS en de meeste overzichten
    `0120115`. Zonder deze gelijkschakeling matchte een ingevulde capcode
    maar op één van beide bronnen.
    """
    return str(capcode).strip().lstrip("0")


def _distance_km(origin, latitude, longitude) -> float:
    lat1, lon1 = map(math.radians, origin)
    lat2, lon2 = math.radians(latitude), math.radians(longitude)
    a = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def priority_code(*texts) -> str:
    """Read the priority (A1, B2, P1, ...) from the start of a pager text."""
    for text in texts:
        match = _PRIO_CODE.match(str(text or "").strip())
        if match is None:
            continue
        if match["letter"]:
            return f"{match['letter'].upper()}{match['ab']}"
        return f"P{match['p'] or match['prio']}"
    return ""


@dataclass(frozen=True)
class P2000Filter:
    """The filters of one config entry, parsed once."""

    places: tuple[str, ...] = ()
    regios: tuple[str, ...] = ()
    capcodes: tuple[str, ...] = ()
    services: frozenset[str] = frozenset()
    prio1: bool = False
    lifeliners: bool = False
    radius_km: float = 0.0
    center: tuple[float, float] | None = None

    @classmethod
    def from_config(
        cls,
        config: Mapping[str, Any],
        center: tuple[float, float] | None = None,
    ) -> P2000Filter:
        return cls(
            places=tuple(
                place.casefold()
                for place in split_values(config.get("woonplaatsen"))
                + split_values(config.get("gemeenten"))
            ),
            regios=tuple(
                regio.casefold() for regio in split_values(config.get("regios"))
            ),
            capcodes=tuple(sorted(set(split_values(config.get("capcodes"))))),
            services=frozenset(split_values(config.get("diensten"))),
            prio1=bool(config.get("prio1")),
            lifeliners=bool(config.get("lifeliners")),
            radius_km=float(config.get("radius") or 0),
            center=center,
        )

    @property
    def capcode_keys(self) -> frozenset[str]:
        return frozenset(_capcode_key(capcode) for capcode in self.capcodes)

    def matches_capcodes(self, capcodes) -> bool:
        if not self.capcodes:
            return True
        return bool(
            self.capcode_keys & {_capcode_key(code) for code in capcodes}
        )

    def matches_service(self, dienst_id: str) -> bool:
        if not self.services:
            return True
        if dienst_id in self.services:
            return True
        # Een lifeliner rijdt mee als ambulancedienst.
        return (
            dienst_id == DIENSTID_LIFELINER
            and DIENSTID_AMBULANCE in self.services
        )

    def matches_regio(self, regios) -> bool:
        """Match a region from the list, or free text as part of the name.

        Vrije tekst blijft een deel van de naam: "Amsterdam" vangt zowel
        "Amsterdam-Amstelland" (brandweer, ambulance) als "Eenheid
        Amsterdam" (politie).
        """
        if not self.regios:
            return True
        keys = {_key(regio) for regio in regios}
        for wanted in self.regios:
            if wanted in _REGION_KEYS:
                if keys & _REGION_KEYS[wanted]:
                    return True
            elif any(_key(wanted) in key for key in keys):
                return True
        return False

    def distance_km(self, latitude, longitude) -> float | None:
        if self.center is None or latitude is None or longitude is None:
            return None
        return _distance_km(self.center, latitude, longitude)

    def matches_position(self, latitude, longitude) -> bool:
        """Without coordinates an alert cannot be inside the radius."""
        if not self.radius_km:
            return True
        distance = self.distance_km(latitude, longitude)
        return distance is not None and distance <= self.radius_km


@dataclass(frozen=True)
class P2000Feed:
    """One fetched feed, ready to be filtered by any number of entries.

    `incidents` holds, per incident and in feed order, the alerts that belong
    to it: normalized alerts for the primary API and alarmeringen.nl, raw
    item variants for the RSS backup.
    """

    source: str
    incidents: tuple[tuple[dict, ...], ...]
    # Meldingen uit de live stream van V-P2000, nieuwste eerst, al
    # genormaliseerd. Ze komen naast de gepollde bron, niet ervoor in de
    # plaats: zie `find_alerts`.
    live: tuple[dict, ...] = ()


class P2000Api:
    URL_PRIMARY = "https://beta.alarmeringdroid.nl/api2/find/"
    URL_BACKUP = (
        "https://p2000.brandweer-berkel-enschot.nl/homeassistant/rss.asp"
    )
    URL_ALARMERINGEN = "https://alarmeringen.nl/feeds/all.rss"

    def __init__(self, session, clock=time.monotonic):
        self._session = session
        self._clock = clock
        self._primary_retry_at = 0.0
        self._failing: set[str] = set()
        self._broken_items_logged = False
        self._backup_cache: dict[str, tuple[float, P2000Feed | Exception]] = {}
        self._backup_locks: dict[str, asyncio.Lock] = {}
        self._backup_retry_at: dict[str, float] = {}

    def status(self) -> dict[str, Any]:
        """Describe the source state, for diagnostics."""
        return {
            "failing_sources": sorted(self._failing),
            "primary_retry_in": max(
                0, round(self._primary_retry_at - self._clock())
            ),
        }

    async def fetch_feed(self, capcodes=()) -> P2000Feed:
        """Fetch the primary feed, or a backup when it fails.

        `capcodes` is the only filter the primary API applies server-side:
        with it the feed covers a different window (up to a week back), so it
        is part of what is fetched. All other filters are applied afterwards.
        """
        errors: list[str] = []
        primary_skipped = self._clock() < self._primary_retry_at
        if not primary_skipped:
            feed = await self._try_primary(capcodes, errors)
            if feed is not None:
                return feed

        for name, fetch in (
            ("backup RSS", self._fetch_rss),
            ("alarmeringen.nl", self._fetch_alarmeringen),
        ):
            try:
                feed = await self._fetch_backup(name, fetch)
            except P2000CommunicationError as exc:
                errors.append(str(exc))
                if self._mark_failing(name):
                    _LOGGER.warning("P2000 %s niet bereikbaar: %s", name, exc)
                continue
            if self._mark_recovered(name):
                _LOGGER.info("P2000 %s hersteld", name)
            return feed

        # Alle backups vielen weg terwijl de primaire API in de wacht stond:
        # dan toch nog die proberen, liever laat dan niets.
        if primary_skipped:
            feed = await self._try_primary(capcodes, errors)
            if feed is not None:
                return feed

        raise P2000CommunicationError("; ".join(errors))

    async def _fetch_backup(self, name, fetch) -> P2000Feed:
        """Fetch a backup feed once per round, however many ask for it."""
        lock = self._backup_locks.setdefault(name, asyncio.Lock())
        async with lock:
            cached = self._backup_cache.get(name)
            if cached is None or self._clock() - cached[0] >= BACKUP_CACHE_TTL:
                try:
                    if self._clock() < self._backup_retry_at.get(name, 0.0):
                        raise P2000CommunicationError(
                            f"{name}: wacht op verzoek van de bron (Retry-After)"
                        )
                    result: P2000Feed | Exception = await fetch()
                except P2000CommunicationError as exc:
                    if getattr(exc, "retry_after", None):
                        self._backup_retry_at[name] = self._clock() + exc.retry_after
                    result = exc
                cached = self._backup_cache[name] = (self._clock(), result)
        if isinstance(cached[1], Exception):
            raise P2000CommunicationError(str(cached[1]))
        return cached[1]

    async def _try_primary(self, capcodes, errors) -> P2000Feed | None:
        try:
            data = await self._fetch_primary(capcodes)
            incidents = self._primary_incidents(data)
        except Exception as exc:  # noqa: BLE001 - elke fout: terugvallen
            self._primary_retry_at = self._clock() + max(
                PRIMARY_RETRY_DELAY, getattr(exc, "retry_after", None) or 0
            )
            errors.append(f"primaire API: {_describe_exception(exc)}")
            if self._mark_failing("primary"):
                _LOGGER.warning(
                    "Fout bij P2000 API: %s. Start backup procedure; de "
                    "primaire API wordt over %d minuten opnieuw geprobeerd",
                    _describe_exception(exc),
                    PRIMARY_RETRY_DELAY // 60,
                )
            return None

        self._primary_retry_at = 0.0
        if self._mark_recovered("primary"):
            _LOGGER.info("P2000 primaire API hersteld")
        return P2000Feed("primary", incidents)

    def _mark_failing(self, name) -> bool:
        """Return True on the first failure, so it is logged once."""
        if name in self._failing:
            return False
        self._failing.add(name)
        return True

    def _mark_recovered(self, name) -> bool:
        if name not in self._failing:
            return False
        self._failing.discard(name)
        return True

    async def _fetch_primary(self, capcodes):
        request_filter = {"capcodes": list(capcodes)} if capcodes else {}
        json_str = json.dumps(request_filter, separators=(",", ":"))
        url = self.URL_PRIMARY + urllib.parse.quote(json_str, safe="")

        async with self._session.get(
            url, allow_redirects=False, timeout=_PRIMARY_TIMEOUT, headers=HEADERS
        ) as response:
            if response.status != 200:
                raise P2000ResponseError(
                    f"HTTP-status {response.status}", _retry_after(response)
                )

            try:
                return await response.json(content_type=None)
            except (TypeError, ValueError):
                return json.loads(await response.text())

    def _primary_incidents(self, data):
        """Normalize every usable alert once, for all entries together."""
        _validate_json_envelope(data)

        incidents = []
        broken = []
        for melding in data["meldingen"]:
            if not isinstance(melding, Mapping) or _is_announcement(melding):
                continue
            items = [melding] + [
                item
                for item in (melding.get("subitems") or [])
                if isinstance(item, Mapping)
            ]
            alerts = []
            for item in items:
                try:
                    alerts.append(_normalize_primary_alert(item))
                except Exception as exc:  # noqa: BLE001
                    # Eén raar bericht mag de rest van de feed niet meenemen.
                    broken.append(exc)
            if alerts:
                incidents.append(tuple(alerts))

        if broken and not self._broken_items_logged:
            _LOGGER.warning(
                "%d P2000-melding(en) overgeslagen die niet te lezen waren: %s",
                len(broken),
                _describe_exception(broken[0]),
            )
        self._broken_items_logged = bool(broken)
        return tuple(incidents)

    async def _get_text(self, name, url) -> str:
        try:
            async with self._session.get(
                url, allow_redirects=True, timeout=_BACKUP_TIMEOUT, headers=HEADERS
            ) as response:
                if response.status != 200:
                    error = P2000CommunicationError(
                        f"{name}: HTTP-status {response.status}"
                    )
                    error.retry_after = _retry_after(response)
                    raise error
                return await response.text()
        except P2000CommunicationError:
            raise
        except Exception as exc:
            raise P2000CommunicationError(
                f"{name}: {_describe_exception(exc)}"
            ) from exc

    async def _fetch_rss(self) -> P2000Feed:
        content = await self._get_text("backup RSS", self.URL_BACKUP)
        return P2000Feed("rss", _rss_incidents(content))

    async def _fetch_alarmeringen(self) -> P2000Feed:
        content = await self._get_text("alarmeringen.nl", self.URL_ALARMERINGEN)
        return P2000Feed("alarmeringen", _alarmeringen_incidents(content))


# Dezelfde tekst binnen dit venster is dezelfde melding, via een andere bron.
# Daarbuiten is het een nieuwe melding die toevallig hetzelfde luidt (een
# automatische brandmelding op hetzelfde adres, een uur later).
SAME_ALERT_WINDOW = timedelta(minutes=10)
_NO_TIME = datetime.min.replace(tzinfo=_LOCAL_TIMEZONE)


def normalize_text(text) -> str:
    """Compare pager texts from different sources: case and spacing aside."""
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).casefold().split())


def alert_time(alert: Mapping[str, Any]) -> datetime | None:
    try:
        timestamp = datetime.fromisoformat(str(alert.get("tijd") or ""))
    except ValueError:
        return None
    return timestamp if timestamp.tzinfo is not None else None


def same_alert_time(earlier: datetime | None, later: datetime | None) -> bool:
    """Whether two alerts with the same text are one and the same.

    Zonder tijd valt dat niet te zeggen; dan liever één keer dan twee keer.
    """
    if earlier is None or later is None:
        return True
    return abs(earlier - later) <= SAME_ALERT_WINDOW


def find_alerts(feed: P2000Feed, p2000_filter: P2000Filter) -> Iterator[dict]:
    """Yield every alert in `feed` that passes `p2000_filter`, newest first.

    Eén melding per incident: van een incident met meerdere regels wordt de
    best passende gekozen. De live stream en de gepollde bron hebben vaak
    dezelfde melding; die komt één keer terug, de eerst ontvangen versie.
    Past die versie niet (de stream kent niet altijd een regio), dan telt de
    andere.
    """
    alerts = [
        _with_distance(dict(alert), p2000_filter)
        for alert in feed.live
        if _matches_alert_filter(alert, p2000_filter)
    ]
    alerts.extend(_polled_alerts(feed, p2000_filter))
    if feed.live:
        # Stabiel: bij gelijke tijd gaat de stream (die eerst staat) voor.
        alerts.sort(key=lambda alert: alert_time(alert) or _NO_TIME, reverse=True)

    yielded: dict[str, datetime | None] = {}
    for alert in alerts:
        key = normalize_text(alert.get("melding"))
        timestamp = alert_time(alert)
        if key in yielded and same_alert_time(yielded[key], timestamp):
            continue
        if key:
            yielded[key] = timestamp
        yield alert


def _polled_alerts(feed: P2000Feed, p2000_filter: P2000Filter) -> Iterator[dict]:
    if feed.source == "rss":
        for variants in feed.incidents:
            if not _matches_rss_filter(variants, p2000_filter):
                continue
            alert = _normalize_rss_alert(variants)
            if p2000_filter.matches_position(
                alert["latitude"], alert["longitude"]
            ):
                yield _with_distance(alert, p2000_filter)
        return

    # Per incident (in feedvolgorde) de beste regel kiezen: een concrete
    # dienst gaat voor een "Gereserveerd"-regel van hetzelfde incident.
    for alerts in feed.incidents:
        match = next(
            (
                alert
                for skip_reserved in (True, False)
                for alert in alerts
                if not (
                    skip_reserved and alert["dienst"].casefold() in _RESERVED
                )
                and _matches_alert_filter(alert, p2000_filter)
            ),
            None,
        )
        if match is not None:
            yield _with_distance(dict(match), p2000_filter)


def find_alert(feed: P2000Feed, p2000_filter: P2000Filter) -> dict | None:
    """Return the newest alert in `feed` that passes `p2000_filter`."""
    return next(find_alerts(feed, p2000_filter), None)


def alert_fingerprint(alert: Mapping[str, Any]) -> str:
    """Identify one alert, so a repeat of the same text still counts as new."""
    if alert.get("id"):
        return f"{alert.get('source', '')}:{alert['id']}"
    return "{}:{}|{}".format(
        alert.get("source", ""),
        alert.get("tekstmelding", ""),
        alert.get("tijd", ""),
    )


def _with_distance(alert, p2000_filter: P2000Filter):
    distance = p2000_filter.distance_km(alert["latitude"], alert["longitude"])
    if distance is not None:
        alert["afstand_km"] = round(distance, 1)
    return alert


def _local_iso(timestamp: datetime) -> tuple[str, str]:
    local = timestamp.astimezone(_LOCAL_TIMEZONE)
    return local.date().isoformat(), local.isoformat()


def _clean_plaats(plaats):
    return _POSTCODE_PREFIX.sub("", plaats).strip()


def _contains_term(text, term):
    """Match a configured term without matching inside another word."""
    return re.search(
        rf"(?<!\w){re.escape(term)}(?!\w)",
        text.casefold(),
    ) is not None


def _matches_place(plaats, tekst, wanted_places):
    """Match on the alert's place, or on a place named in its text.

    Alleen de live stream kent een gemeenteveld; bij de andere bronnen wordt
    een ingevulde gemeente vergeleken met de woonplaats en de meldingstekst.
    """
    place_key = _key(plaats or "")
    return any(
        (place_key and place_key == _key(wanted)) or _contains_term(tekst, wanted)
        for wanted in wanted_places
    )


def _matches_alert_filter(alert, p2000_filter: P2000Filter) -> bool:
    """Apply every selected filter to one normalized alert."""
    dienst_id = alert["dienstid"]

    if p2000_filter.prio1 and alert["prio1"] != "1":
        return False

    if p2000_filter.lifeliners and dienst_id != DIENSTID_LIFELINER:
        return False

    if p2000_filter.places and not (
        _matches_place(alert["plaats"], alert["tekstmelding"], p2000_filter.places)
        or _matches_place(alert.get("gemeente"), "", p2000_filter.places)
    ):
        return False

    if not p2000_filter.matches_regio([alert["regio"]]):
        return False

    if not p2000_filter.matches_service(dienst_id):
        return False

    if not p2000_filter.matches_position(alert["latitude"], alert["longitude"]):
        return False

    return p2000_filter.matches_capcodes(
        entry["capcode"] for entry in alert["capcodes"]
    )


def _coordinate(value):
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _position(latitude, longitude):
    """Return both coordinates, or neither: 0,0 means "unknown" here."""
    latitude, longitude = _coordinate(latitude), _coordinate(longitude)
    if latitude is None or longitude is None or (latitude == longitude == 0):
        return None, None
    return latitude, longitude


# --- primaire API ---------------------------------------------------------


def _validate_json_envelope(data):
    """Reject a response that is not a list of alerts."""
    if not isinstance(data, dict):
        raise P2000ResponseError("Primaire API-response is geen object")

    if "meldingen" not in data:
        raise P2000ResponseError(
            "Primaire API-response bevat geen 'meldingen'"
        )

    if not isinstance(data["meldingen"], list):
        raise P2000ResponseError("Primaire API-veld 'meldingen' is geen lijst")


def _is_announcement(melding) -> bool:
    if str(melding.get("dienst") or "").casefold() == _ANNOUNCEMENT_SERVICE:
        return True
    try:
        return int(melding.get("id")) <= 0
    except (TypeError, ValueError):
        return False


def _primary_date(date_value):
    """Read either `YYYY-MM-DD` or the year-less `DD-MM` of the feed."""
    if _ISO_DATE.match(date_value):
        return date.fromisoformat(date_value)

    day, month = (int(part) for part in date_value.split("-", 1))
    now = datetime.now(_LOCAL_TIMEZONE).date()
    candidates = []
    # Ruim genoeg om altijd een schrikkeljaar te bevatten (29-02).
    for year in range(now.year - 4, now.year + 5):
        try:
            candidates.append(date(year, month, day))
        except ValueError:
            continue
    if not candidates:
        raise ValueError("Ongeldige datum")
    return min(candidates, key=lambda candidate: abs(candidate - now))


def _primary_datetime(date_value, time_value):
    """Convert the primary API's date and time values to ISO 8601."""
    date_value = str(date_value or "").strip()
    time_value = str(time_value or "").strip()
    if not date_value:
        return "", ""

    try:
        alert_date = _primary_date(date_value)
    except (TypeError, ValueError):
        return date_value, time_value

    if not time_value:
        return alert_date.isoformat(), ""

    # Samengevoegde incidenten kunnen een bereik bevatten; gebruik het
    # meest recente tijdstip uit de API-waarde.
    latest_time = time_value.rsplit("-", 1)[-1].strip()
    try:
        hour, minute = (int(part) for part in latest_time.split(":", 1))
        timestamp = datetime(
            alert_date.year,
            alert_date.month,
            alert_date.day,
            hour,
            minute,
            tzinfo=_LOCAL_TIMEZONE,
        )
    except (TypeError, ValueError):
        return alert_date.isoformat(), time_value

    return alert_date.isoformat(), timestamp.isoformat()


def _capcode_entries(raw):
    """Normalize capcodes to `{"capcode", "omschrijving"}` entries.

    Meestal levert de API objecten, maar soms kale getallen (`[0]`).
    """
    if not isinstance(raw, (list, tuple)):
        return []
    entries = []
    for entry in raw:
        if isinstance(entry, Mapping):
            code, description = entry.get("capcode"), entry.get("omschrijving")
        else:
            code, description = entry, None
        code = str(code if code is not None else "").strip()
        if _capcode_key(code):
            entries.append({"capcode": code, "omschrijving": description})
    return entries


def _normalize_primary_alert(melding):
    alert = {
        key: value
        for key, value in melding.items()
        if key not in ("subitems", "lat", "lon")
    }
    text = str(melding.get("tekstmelding") or melding.get("melding") or "")
    capcodes = _capcode_entries(melding.get("capcodes"))
    latitude, longitude = _position(melding.get("lat"), melding.get("lon"))
    code = priority_code(melding.get("melding"), text)
    prio1 = str(melding.get("prio1") or "") == "1" or code in _PRIO1_CODES
    alert_date, alert_time = _primary_datetime(
        melding.get("datum"), melding.get("tijd")
    )

    alert.update(
        {
            "id": str(melding.get("id") or ""),
            "melding": str(melding.get("melding") or text),
            "tekstmelding": text,
            "dienstid": str(melding.get("dienstid") or ""),
            "dienst": str(melding.get("dienst") or ""),
            "regio": str(melding.get("regio") or ""),
            "plaats": _clean_plaats(str(melding.get("plaats") or "")),
            "capcode": capcodes[0]["capcode"] if capcodes else "",
            "capcodes": capcodes,
            "prio": code,
            "prio1": "1" if prio1 else "0",
            "datum": alert_date,
            "tijd": alert_time,
            "latitude": latitude,
            "longitude": longitude,
            "source": "primary",
        }
    )
    return alert


# --- backup RSS -----------------------------------------------------------


def _safe_text(item, tag_name):
    element = item.find(tag_name)
    if element is not None and element.text:
        return element.text.strip()
    return ""


def _parse_xml(content, name):
    try:
        return ET.fromstring(content)
    except ET.ParseError as exc:
        raise P2000CommunicationError(f"{name}: XML parse fout: {exc}") from exc


def _parse_rss_datetime(pub_date):
    try:
        return _local_iso(parsedate_to_datetime(pub_date))
    except (TypeError, ValueError, OverflowError):
        return "", pub_date or ""


def _rss_item(item):
    title = _safe_text(item, "title")
    message = _safe_text(item, "message")
    latitude, longitude = _position(
        _safe_text(item, "lat"), _safe_text(item, "lon")
    )
    return {
        "title": title,
        "message": message,
        "pub_date": _safe_text(item, "pubDate"),
        "dienst": _safe_text(item, "Dienst"),
        "code": _safe_text(item, "code"),
        "regio": _safe_text(item, "RegName"),
        "latitude": latitude,
        "longitude": longitude,
        "full_text": f"{title} {message}".casefold(),
    }


def _rss_incidents(content):
    """Group the RSS items per incident: one item per capcode in the feed."""
    root = _parse_xml(content, "backup RSS")

    incidents = {}
    for item in root.findall(".//item"):
        variant = _rss_item(item)
        text = variant["message"] or variant["title"]
        key = (text, variant["pub_date"])
        incidents.setdefault(key, []).append(variant)

    return tuple(tuple(variants) for variants in incidents.values())


def _rss_variant_score(variant):
    dienst = variant["dienst"].casefold()
    regio = variant["regio"].casefold()
    score = 0
    if dienst not in _RESERVED:
        score += 4
    if regio not in _RESERVED:
        score += 2
    if variant["latitude"] is not None:
        score += 1
    return score


def _rss_priority(variants):
    for variant in variants:
        code = priority_code(variant["message"], variant["title"])
        if code:
            return code
    return ""


def _matches_rss_filter(variants, p2000_filter: P2000Filter) -> bool:
    full_text = " ".join(variant["full_text"] for variant in variants)
    diensten = {variant["dienst"].casefold() for variant in variants}
    is_lifeliner = (
        any("lifeliner" in dienst for dienst in diensten)
        or "lifeliner" in full_text
    )

    if p2000_filter.prio1 and _rss_priority(variants) not in _PRIO1_CODES:
        return False

    if p2000_filter.lifeliners and not is_lifeliner:
        return False

    if p2000_filter.places and not any(
        _contains_term(full_text, place) for place in p2000_filter.places
    ):
        return False

    if not p2000_filter.matches_regio(variant["regio"] for variant in variants):
        return False

    if not p2000_filter.matches_capcodes(
        variant["code"] for variant in variants if variant["code"]
    ):
        return False

    if p2000_filter.services:
        mapped = {
            _SERVICE_MAPPING[service]
            for service in p2000_filter.services
            if service in _SERVICE_MAPPING
        }
        service_matches = any(
            name in dienst for name in mapped for dienst in diensten
        )
        if is_lifeliner and DIENSTID_AMBULANCE in p2000_filter.services:
            service_matches = True
        if not service_matches:
            return False

    return True


def _rss_service_id(variants) -> str:
    diensten = " ".join(variant["dienst"].casefold() for variant in variants)
    if "lifeliner" in diensten or any(
        "lifeliner" in variant["full_text"] for variant in variants
    ):
        return DIENSTID_LIFELINER
    for service_id, name in _SERVICE_MAPPING.items():
        if name in diensten:
            return service_id
    return ""


def _normalize_rss_alert(variants):
    best = max(variants, key=_rss_variant_score)
    capcodes = [
        {"capcode": code, "omschrijving": None}
        for code in dict.fromkeys(
            variant["code"] for variant in variants if variant["code"]
        )
    ]
    text = best["message"] or best["title"]
    alert_date, alert_time = _parse_rss_datetime(best["pub_date"])
    code = _rss_priority(variants)
    dienst = best["dienst"]
    dienst_id = _rss_service_id(variants)

    return {
        "id": "",
        "melding": text,
        "tekstmelding": text,
        "tijd": alert_time,
        "datum": alert_date,
        "capcode": capcodes[0]["capcode"] if capcodes else "",
        "capcodes": capcodes,
        "dienstid": dienst_id,
        "dienst": dienst or _DIENST_LABELS.get(dienst_id, "RSS"),
        "regio": best["regio"],
        "prio": code,
        "prio1": "1" if code in _PRIO1_CODES else "0",
        "latitude": best["latitude"],
        "longitude": best["longitude"],
        "source": "rss",
    }


# --- alarmeringen.nl ------------------------------------------------------
#
# Een derde bron, voor als de andere twee wegvallen. De feed `all.rss` bevat
# alleen spoedmeldingen (A1, P 1, Prio 1), zonder capcodes of coördinaten.
# Plaats en regio staan in de link:
#   /<provincie>/<regio>/<plaats>/<id>/<slug>
#   /<provincie>/<plaats>/<id>/<slug>      (regio = provincie, bijv. utrecht)


def _alarmeringen_location(link):
    path = urllib.parse.urlparse(link).path.strip("/").split("/")
    for index, segment in enumerate(path):
        if segment.isdigit():
            before = path[:index]
            break
    else:
        return "", ""
    if len(before) == 3:
        return before[1], before[2]
    if len(before) == 2:
        return before[0], before[1]
    return "", ""


def _alarmeringen_service(title, description) -> str:
    """Infer the service; leave it empty rather than guess wrong."""
    text = f"{title} {description}".casefold()
    lead = description.casefold()
    if "lifeliner" in text:
        return DIENSTID_LIFELINER
    if lead.startswith("ambulance") or re.match(r"[ab]\s*[0-2]\b", title, re.IGNORECASE):
        return DIENSTID_AMBULANCE
    if lead.startswith("politie"):
        return DIENSTID_POLITIE
    if "kustwacht" in text or "knrm" in text:
        return DIENSTID_KUSTWACHT
    # "P 1 BDH-05 ..." is de brandweer; "Prio 1" kan politie of brandweer
    # zijn en blijft dus onbekend.
    if re.match(r"p\s*[1-5]\b", title, re.IGNORECASE):
        return DIENSTID_BRANDWEER
    return ""


def _region_label(slug) -> str:
    if not slug:
        return ""
    slug_key = _key(slug)
    for region_id, keys in _REGION_KEYS.items():
        if slug_key in keys:
            return REGIONS[region_id][0]
    return slug.replace("-", " ").title()


def _place_label(slug, description) -> str:
    """Prefer the spelling in the description ("'S-Gravendeel")."""
    if not slug:
        return ""
    match = re.search(r"\bin (.+?)(?: voor |$)", description)
    if match and _key(match[1]) == _key(slug):
        return match[1].strip()
    return slug.replace("-", " ").title()


def _alarmeringen_alert(item):
    title = _safe_text(item, "title")
    description = _safe_text(item, "description")
    region_slug, place_slug = _alarmeringen_location(_safe_text(item, "link"))
    dienst_id = _alarmeringen_service(title, description)
    code = priority_code(title)
    alert_date, alert_time = _parse_rss_datetime(_safe_text(item, "pubDate"))
    return {
        "id": _safe_text(item, "guid"),
        "melding": title,
        "tekstmelding": description or title,
        "dienstid": dienst_id,
        "dienst": _DIENST_LABELS.get(dienst_id, ""),
        "regio": _region_label(region_slug),
        "plaats": _place_label(place_slug, description),
        "capcode": "",
        "capcodes": [],
        "prio": code,
        "prio1": "1" if code in _PRIO1_CODES else "0",
        "datum": alert_date,
        "tijd": alert_time,
        "latitude": None,
        "longitude": None,
        "source": "alarmeringen",
    }


def _alarmeringen_incidents(content):
    root = _parse_xml(content, "alarmeringen.nl")
    return tuple(
        (_alarmeringen_alert(item),) for item in root.findall(".//item")
    )


# --- live stream van V-P2000 ------------------------------------------------
#
# p2000.v-service.nl stuurt elke melding die zijn ontvanger(s) opvangen
# meteen door als Server-Sent Event (zie stream.py). Een bericht bevat al
# gemeente, straat, coördinaten met hun precisie (`geo`), de prio en de soort
# dienst. Idee en veldnamen uit V-P2000 van BigDaddy-NL (MIT).

_SOORT_SERVICE_IDS = {
    "politie": DIENSTID_POLITIE,
    "brandweer": DIENSTID_BRANDWEER,
    "ambulance": DIENSTID_AMBULANCE,
    "knrm": DIENSTID_KUSTWACHT,
    "kustwacht": DIENSTID_KUSTWACHT,
    "lifeliner": DIENSTID_LIFELINER,
}


def stream_alert(message: Mapping[str, Any], *, late: bool = False) -> dict:
    """Turn one V-P2000 stream message into a normalized alert.

    `late` marks a message the server forwards afterwards ("melding_oud"):
    history for the sensor and the map, but no new event.
    """
    text = str(message.get("tekst") or "")
    soort = str(message.get("soort") or "")
    service_id = _SOORT_SERVICE_IDS.get(soort.casefold(), "")
    code = priority_code(message.get("prio"), text)
    latitude, longitude = _position(message.get("lat"), message.get("lon"))
    capcodes = [
        {"capcode": str(entry.get("code") or ""), "omschrijving": entry.get("omschrijving") or None}
        for entry in message.get("capcodes") or []
        if isinstance(entry, Mapping) and _capcode_key(entry.get("code") or "")
    ]
    try:
        received = datetime.fromisoformat(
            str(message.get("ontvangen") or "")
        )
        alert_date, alert_time_ = _local_iso(received)
    except ValueError:
        alert_date, alert_time_ = "", ""

    alert = {
        "id": str(message.get("id") or ""),
        "melding": text,
        "tekstmelding": str(message.get("leesbaar") or "") or text,
        "titel": str(message.get("titel") or ""),
        "spraak": str(message.get("spraak") or ""),
        "dienstid": service_id,
        "dienst": _DIENST_LABELS.get(service_id) or soort or str(message.get("dienst") or ""),
        "regio": str(message.get("regio") or ""),
        "plaats": str(message.get("plaats") or ""),
        "gemeente": str(message.get("gemeente") or ""),
        "straat": str(message.get("straat") or ""),
        "postcode": str(message.get("postcode") or ""),
        "geo": str(message.get("geo") or ""),
        "capcode": capcodes[0]["capcode"] if capcodes else "",
        "capcodes": capcodes,
        "prio": code,
        "prio1": "1" if code in _PRIO1_CODES else "0",
        "datum": alert_date,
        "tijd": alert_time_,
        "latitude": latitude,
        "longitude": longitude,
        "source": "vp2000",
    }
    if message.get("verminkt"):
        alert["verminkt"] = True
    if late:
        alert["laat"] = True
    return alert
