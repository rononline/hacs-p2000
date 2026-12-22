"""Fetch P2000 alerts and pick the one that matches a config entry.

Fetching and filtering are separate on purpose. Every config entry reads the
same feed, so the coordinator fetches it once (`P2000Api.fetch_feed`) and each
entry filters that shared result on its own (`find_alert`).
"""
from __future__ import annotations

import json
import logging
import re
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from zoneinfo import ZoneInfo

from aiohttp import ClientTimeout

_LOGGER = logging.getLogger(__name__)

_POSTCODE_PREFIX = re.compile(r"^\d{4}\s*[A-Z]{2}\s+")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PRIO1_RSS = re.compile(
    r"^(?:A\s*1|P\s*1|PRIO\s*1)(?=[\s,\[])",
    re.IGNORECASE,
)

DIENSTID_LIFELINER = "5"
DIENSTID_AMBULANCE = "3"
_LOCAL_TIMEZONE = ZoneInfo("Europe/Amsterdam")
_RESERVED = ("", "gereserveerd")

# De primaire feed begint soms met een aankondiging van de app zelf (id -1,
# dienst "AlarmeringDroid", capcodes als kale getallen). Dat is geen melding;
# zonder filter werd dat bericht vroeger de sensorwaarde, of liet het de
# verwerking vastlopen zodat de sensor op de RSS terugviel.
_ANNOUNCEMENT_SERVICE = "alarmeringdroid"

_SERVICE_MAPPING = {
    "1": "politie",
    "2": "brandweer",
    "3": "ambu",
    "4": "kustwacht",
    "5": "lifeliner",
}

# De primaire API mag er lang over doen. Op 06-12-2026 gemeten schommelde de
# responstijd tussen 0,2 en 17 seconden, in slechte periodes structureel boven
# de tien; met de oude grens van 8 s liep een deel van de pollingen af terwijl
# de server nog aan het antwoorden was.
_PRIMARY_TIMEOUT = ClientTimeout(total=20)
_BACKUP_TIMEOUT = ClientTimeout(total=10)


class P2000CommunicationError(Exception):
    """Raised when all P2000 data sources are unreachable."""


class P2000ResponseError(ValueError):
    """Raised when a P2000 data source returns an invalid response."""


def _describe_exception(exc):
    """Name the exception, because some have nothing to say for themselves.

    `str(asyncio.TimeoutError())` is empty, so a timeout used to log as
    "Fout bij P2000 API: ." -- the one failure that matters here was also the
    one that left no trace of its cause.
    """
    text = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {text}" if text else name


def _split(value) -> list[str]:
    """Accept both the comma-separated text of the form and a list."""
    if not value:
        return []
    if isinstance(value, str):
        value = value.split(",")
    return [str(item).strip() for item in value if str(item).strip()]


def _capcode_key(capcode) -> str:
    """Compare capcodes without leading zeros.

    De primaire API schrijft `120115`, de RSS en de meeste overzichten
    `0120115`. Zonder deze gelijkschakeling matchte een ingevulde capcode
    maar op één van beide bronnen.
    """
    return str(capcode).strip().lstrip("0")


@dataclass(frozen=True)
class P2000Filter:
    """The filters of one config entry, parsed once."""

    places: tuple[str, ...] = ()
    regios: tuple[str, ...] = ()
    capcodes: tuple[str, ...] = ()
    services: frozenset[str] = frozenset()
    prio1: bool = False
    lifeliners: bool = False

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> P2000Filter:
        return cls(
            places=tuple(
                place.casefold()
                for place in _split(config.get("woonplaatsen"))
                + _split(config.get("gemeenten"))
            ),
            regios=tuple(
                regio.casefold() for regio in _split(config.get("regios"))
            ),
            capcodes=tuple(sorted(set(_split(config.get("capcodes"))))),
            services=frozenset(_split(config.get("diensten"))),
            prio1=bool(config.get("prio1")),
            lifeliners=bool(config.get("lifeliners")),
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
        """Match a configured region as part of the region's name.

        Bewust een deel van de naam: "Amsterdam" vangt zowel
        "Amsterdam-Amstelland" (brandweer, ambulance) als
        "Eenheid Amsterdam" (politie).
        """
        if not self.regios:
            return True
        regios = [regio.casefold() for regio in regios]
        return any(wanted in regio for wanted in self.regios for regio in regios)


@dataclass(frozen=True)
class P2000Feed:
    """One fetched feed, ready to be filtered by any number of entries.

    `incidents` holds, per incident and in feed order, the alerts that belong
    to it: normalized alerts for the primary API, raw item variants for RSS.
    """

    source: str
    incidents: tuple[tuple[dict, ...], ...]


class P2000Api:
    URL_PRIMARY = "https://beta.alarmeringdroid.nl/api2/find/"
    URL_BACKUP = (
        "https://p2000.brandweer-berkel-enschot.nl/homeassistant/rss.asp"
    )

    def __init__(self, session):
        self._session = session
        self._primary_failing = False
        self._broken_items_logged = False

    async def fetch_feed(self, capcodes=()) -> P2000Feed:
        """Fetch the primary feed, or the RSS backup when it fails.

        `capcodes` is the only filter the primary API applies server-side:
        with it the feed covers a different window (up to a week back), so it
        is part of what is fetched. All other filters are applied afterwards.
        """
        try:
            data = await self._fetch_primary(capcodes)
            incidents = self._primary_incidents(data)
        except Exception as exc:  # noqa: BLE001 - elke fout: terugvallen op de RSS
            if not self._primary_failing:
                self._primary_failing = True
                _LOGGER.warning(
                    "Fout bij P2000 API: %s. Start backup procedure",
                    _describe_exception(exc),
                )
            try:
                return await self._fetch_rss()
            except P2000CommunicationError as rss_exc:
                raise P2000CommunicationError(
                    f"primaire API: {_describe_exception(exc)}; {rss_exc}"
                ) from rss_exc

        if self._primary_failing:
            self._primary_failing = False
            _LOGGER.info("P2000 primaire API hersteld")
        return P2000Feed("primary", incidents)

    async def _fetch_primary(self, capcodes):
        request_filter = {"capcodes": list(capcodes)} if capcodes else {}
        json_str = json.dumps(request_filter, separators=(",", ":"))
        url = self.URL_PRIMARY + urllib.parse.quote(json_str, safe="")

        async with self._session.get(
            url, allow_redirects=False, timeout=_PRIMARY_TIMEOUT
        ) as response:
            if response.status != 200:
                raise P2000ResponseError(f"HTTP-status {response.status}")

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

    async def _fetch_rss(self) -> P2000Feed:
        try:
            async with self._session.get(
                self.URL_BACKUP, allow_redirects=True, timeout=_BACKUP_TIMEOUT
            ) as response:
                if response.status != 200:
                    raise P2000CommunicationError(
                        f"backup RSS: HTTP-status {response.status}"
                    )
                content = await response.text()
        except P2000CommunicationError:
            raise
        except Exception as exc:
            raise P2000CommunicationError(
                f"backup RSS: {_describe_exception(exc)}"
            ) from exc

        return P2000Feed("rss", _rss_incidents(content))


def find_alert(feed: P2000Feed, p2000_filter: P2000Filter) -> dict | None:
    """Return the newest alert in `feed` that passes `p2000_filter`."""
    if feed.source == "rss":
        for variants in feed.incidents:
            if _matches_rss_filter(variants, p2000_filter):
                return _normalize_rss_alert(variants)
        return None

    # Per incident (in feedvolgorde) de beste subitem kiezen: een concrete
    # dienst gaat voor een "Gereserveerd"-regel van hetzelfde incident.
    for alerts in feed.incidents:
        for skip_reserved in (True, False):
            for alert in alerts:
                if skip_reserved and alert["dienst"].casefold() in _RESERVED:
                    continue
                if _matches_primary_filter(alert, p2000_filter):
                    return dict(alert)
    return None


def alert_fingerprint(alert: Mapping[str, Any]) -> str:
    """Identify one alert, so a repeat of the same text still counts as new."""
    if alert.get("source") == "primary" and alert.get("id"):
        return f"primary:{alert['id']}"
    return "{}:{}|{}".format(
        alert.get("source", ""),
        alert.get("tekstmelding", ""),
        alert.get("tijd", ""),
    )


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

    De API kent geen gemeenteveld; ook een ingevulde gemeente wordt dus
    vergeleken met de woonplaats en met de meldingstekst.
    """
    cleaned_place = plaats.casefold()
    return any(
        cleaned_place == wanted or _contains_term(tekst, wanted)
        for wanted in wanted_places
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
    prio1 = str(melding.get("prio1") or "") == "1"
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
            "prio": "1" if prio1 else "Unknown",
            "prio1": "1" if prio1 else "0",
            "datum": alert_date,
            "tijd": alert_time,
            "latitude": latitude,
            "longitude": longitude,
            "source": "primary",
        }
    )
    return alert


def _matches_primary_filter(alert, p2000_filter: P2000Filter) -> bool:
    """Apply every selected filter to the same individual alert."""
    dienst_id = alert["dienstid"]

    if p2000_filter.prio1 and alert["prio1"] != "1":
        return False

    if p2000_filter.lifeliners and dienst_id != DIENSTID_LIFELINER:
        return False

    if p2000_filter.places and not _matches_place(
        alert["plaats"], alert["tekstmelding"], p2000_filter.places
    ):
        return False

    if not p2000_filter.matches_regio([alert["regio"]]):
        return False

    if not p2000_filter.matches_service(dienst_id):
        return False

    return p2000_filter.matches_capcodes(
        entry["capcode"] for entry in alert["capcodes"]
    )


# --- backup RSS -----------------------------------------------------------


def _safe_text(item, tag_name):
    element = item.find(tag_name)
    if element is not None and element.text:
        return element.text.strip()
    return ""


def _parse_rss_datetime(pub_date):
    try:
        timestamp = parsedate_to_datetime(pub_date)
        return timestamp.date().isoformat(), timestamp.isoformat()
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
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise P2000CommunicationError(
            f"backup RSS: XML parse fout: {exc}"
        ) from exc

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


def _rss_is_prio1(variants):
    return any(
        _PRIO1_RSS.match(variant["message"])
        or _PRIO1_RSS.match(variant["title"])
        for variant in variants
    )


def _matches_rss_filter(variants, p2000_filter: P2000Filter) -> bool:
    full_text = " ".join(variant["full_text"] for variant in variants)
    diensten = {variant["dienst"].casefold() for variant in variants}
    is_lifeliner = (
        any("lifeliner" in dienst for dienst in diensten)
        or "lifeliner" in full_text
    )

    if p2000_filter.prio1 and not _rss_is_prio1(variants):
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
    prio1 = _rss_is_prio1(variants)

    return {
        "melding": text,
        "tekstmelding": text,
        "tijd": alert_time,
        "datum": alert_date,
        "capcode": capcodes[0]["capcode"] if capcodes else "",
        "capcodes": capcodes,
        "dienst": best["dienst"] or "RSS",
        "regio": best["regio"],
        "prio": "1" if prio1 else "Unknown",
        "prio1": "1" if prio1 else "0",
        "latitude": best["latitude"],
        "longitude": best["longitude"],
        "source": "rss",
    }
