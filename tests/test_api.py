"""Regression tests for fetching and filtering P2000 alerts."""
import json
import logging
import urllib.parse

import pytest

from custom_components.p2000 import api as API
from custom_components.p2000.api import (
    P2000Api,
    P2000CommunicationError,
    P2000Feed,
    P2000Filter,
    P2000ResponseError,
    alert_fingerprint,
    find_alert,
    find_alerts,
    stream_alert,
)


class FakeResponse:
    def __init__(self, status, data=None, text=None, headers=None):
        self.status = status
        self._data = data
        self._text = text
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def json(self, content_type=None):
        return self._data

    async def text(self):
        if self._text is not None:
            return self._text
        return json.dumps(self._data)


class FakeSession:
    def __init__(self, responses):
        self._responses = iter(responses)
        self.urls = []
        self.timeouts = []
        self.headers = []

    def get(self, url=None, *args, timeout=None, headers=None, **kwargs):
        self.urls.append(url)
        self.timeouts.append(timeout)
        self.headers.append(headers or {})
        response = next(self._responses)
        if isinstance(response, BaseException):
            raise response
        return response


def primary(data, config):
    feed = P2000Feed("primary", P2000Api(None)._primary_incidents(data))
    return find_alert(feed, P2000Filter.from_config(config))


def rss(content, config):
    feed = P2000Feed("rss", API._rss_incidents(content))
    return find_alert(feed, P2000Filter.from_config(config))


RSS_ONE = """\
<rss><channel><item>
  <title>0102998 - A1 Teststraat Amsterdam</title>
  <code>0102998</code>
  <message>A1 Teststraat Amsterdam</message>
  <RegName>Amsterdam Amstelland</RegName>
  <Dienst>Brandweerdiensten</Dienst>
  <pubDate>Wed, 24 Jun 2026 13:38:16 +0100</pubDate>
</item></channel></rss>
"""


# --- ophalen ----------------------------------------------------------------


async def test_invalid_primary_schema_uses_rss_backup(caplog):
    session = FakeSession(
        [FakeResponse(200, data=[]), FakeResponse(200, text=RSS_ONE)]
    )

    with caplog.at_level(logging.WARNING):
        feed = await P2000Api(session).fetch_feed()

    assert feed.source == "rss"
    assert "Start backup procedure" in caplog.text


async def test_capcodes_are_sent_to_the_primary_api():
    session = FakeSession([FakeResponse(200, data={"meldingen": []})])

    await P2000Api(session).fetch_feed(("0912345",))

    # Het capcodefilter werkt serverzijdig en levert een ander venster.
    assert "0912345" in urllib.parse.unquote(session.urls[0])


async def test_requests_use_a_client_timeout():
    session = FakeSession([FakeResponse(200, data={"meldingen": []})])

    await P2000Api(session).fetch_feed()

    assert session.timeouts[0].total == 20


async def test_all_sources_failing_names_every_cause(caplog):
    session = FakeSession([TimeoutError(), TimeoutError(), TimeoutError()])

    with pytest.raises(P2000CommunicationError) as err:
        await P2000Api(session).fetch_feed()

    # Een timeout heeft een lege str(); zonder het type stond er niets.
    assert "primaire API: TimeoutError" in str(err.value)
    assert "backup RSS: TimeoutError" in str(err.value)
    assert "alarmeringen.nl: TimeoutError" in str(err.value)
    assert "TimeoutError" in caplog.text


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


async def test_primary_waits_after_a_failure_and_logs_once(caplog):
    clock = Clock()
    session = FakeSession(
        [
            TimeoutError(),
            FakeResponse(200, text=RSS_ONE),
            # Binnen de wachttijd: meteen de RSS, geen 20 s op de primaire.
            FakeResponse(200, text=RSS_ONE),
            FakeResponse(200, data={"meldingen": []}),
        ]
    )
    api = P2000Api(session, clock=clock)

    with caplog.at_level(logging.INFO):
        assert (await api.fetch_feed()).source == "rss"
        clock.now += 60
        assert (await api.fetch_feed()).source == "rss"
        assert api.status()["primary_retry_in"] == API.PRIMARY_RETRY_DELAY - 60
        clock.now += API.PRIMARY_RETRY_DELAY
        assert (await api.fetch_feed()).source == "primary"

    assert session.urls[2] == P2000Api.URL_BACKUP
    assert caplog.text.count("Fout bij P2000 API") == 1
    assert caplog.text.count("primaire API hersteld") == 1


async def test_waiting_primary_is_still_tried_when_every_backup_fails():
    clock = Clock()
    session = FakeSession(
        [
            TimeoutError(),
            FakeResponse(200, text=RSS_ONE),
            TimeoutError(),
            TimeoutError(),
            FakeResponse(200, data={"meldingen": []}),
        ]
    )
    api = P2000Api(session, clock=clock)

    await api.fetch_feed()
    clock.now += 30
    feed = await api.fetch_feed()

    assert feed.source == "primary"


async def test_backups_are_fetched_once_per_round_for_every_capcode_set():
    clock = Clock()
    session = FakeSession(
        [
            TimeoutError(),
            FakeResponse(200, text=RSS_ONE),
            # Tweede set capcodes, zelfde ronde: primair in de wacht, RSS
            # uit de cache, dus geen verzoek.
            FakeResponse(200, text=RSS_ONE),
        ]
    )
    api = P2000Api(session, clock=clock)

    assert (await api.fetch_feed(("120115",))).source == "rss"
    assert (await api.fetch_feed(("1234567",))).source == "rss"
    assert len(session.urls) == 2

    clock.now += API.BACKUP_CACHE_TTL
    assert (await api.fetch_feed(("120115",))).source == "rss"
    assert len(session.urls) == 3


async def test_a_failing_backup_is_not_retried_within_the_round():
    clock = Clock()
    session = FakeSession(
        [
            TimeoutError(),
            TimeoutError(),
            FakeResponse(200, text=ALARMERINGEN),
            # Tweede set capcodes: de RSS-time-out van zojuist geldt nog.
            FakeResponse(200, text=ALARMERINGEN),
        ]
    )
    api = P2000Api(session, clock=clock)

    await api.fetch_feed(("120115",))
    feed = await api.fetch_feed(("1234567",))

    assert feed.source == "alarmeringen"
    assert session.urls.count(P2000Api.URL_BACKUP) == 1
    assert len(session.urls) == 3


async def test_alarmeringen_is_the_last_backup(caplog):
    session = FakeSession(
        [TimeoutError(), FakeResponse(500), FakeResponse(200, text=ALARMERINGEN)]
    )

    with caplog.at_level(logging.WARNING):
        feed = await P2000Api(session).fetch_feed()

    assert feed.source == "alarmeringen"
    assert session.urls[2] == P2000Api.URL_ALARMERINGEN
    assert "backup RSS niet bereikbaar" in caplog.text


# --- primaire API -----------------------------------------------------------


@pytest.fixture
def nested():
    return {
        "meldingen": [
            {
                "id": "100",
                "melding": "Gezamenlijk incident",
                "tekstmelding": "Gezamenlijk incident",
                "dienstid": "1",
                "dienst": "Politie",
                "regio": "Eenheid Midden-Nederland",
                "plaats": "3421BV  Oudewater",
                "prio1": "0",
                "capcodes": [{"capcode": "POLITIE"}],
                "subitems": [
                    {
                        "id": "101",
                        "melding": "Brandweer naar Oudewater",
                        "tekstmelding": "Brandweer naar Oudewater",
                        "dienstid": "2",
                        "dienst": "Brandweer",
                        "regio": "Utrecht",
                        "plaats": "3421BV  Oudewater",
                        "prio1": "1",
                        "capcodes": [{"capcode": "BRAND"}],
                        "lat": "52.0",
                        "lon": "4.0",
                    },
                    {
                        "id": "102",
                        "melding": "Lifeliner naar Oudewater",
                        "tekstmelding": "Lifeliner naar Oudewater",
                        "dienstid": "5",
                        "dienst": "Lifeliner",
                        "regio": "Rotterdam-Rijnmond",
                        "plaats": "3421BV  Oudewater",
                        "prio1": "1",
                        "capcodes": [{"capcode": "HELI"}],
                    },
                ],
            }
        ]
    }


def test_returns_the_matching_subitem(nested):
    result = primary(
        nested,
        {
            "diensten": ["2"],
            "capcodes": ["BRAND"],
            "regios": ["Utrecht"],
            "prio1": 1,
        },
    )

    assert result["dienst"] == "Brandweer"
    assert result["melding"] == "Brandweer naar Oudewater"
    assert result["plaats"] == "Oudewater"
    assert result["capcode"] == "BRAND"
    assert result["latitude"] == 52.0
    assert result["source"] == "primary"
    assert "subitems" not in result


def test_does_not_mix_filters_between_subitems(nested):
    assert primary(nested, {"diensten": ["2"], "capcodes": ["HELI"]}) is None


def test_lifeliner_filter_uses_service_id(nested):
    result = primary(nested, {"lifeliners": 1})

    assert result["dienst"] == "Lifeliner"
    assert result["capcode"] == "HELI"


def test_lifeliner_is_part_of_ambulance_service(nested):
    result = primary(nested, {"lifeliners": 1, "diensten": ["3"]})

    assert result["dienst"] == "Lifeliner"


def test_config_entry_text_is_parsed_like_lists(nested):
    result = primary(
        nested, {"woonplaatsen": " Gouda , oudewater,", "diensten": ["2"]}
    )

    assert result["dienst"] == "Brandweer"


def test_invalid_primary_payload_is_rejected():
    api = P2000Api(None)
    with pytest.raises(P2000ResponseError):
        api._primary_incidents([])
    with pytest.raises(P2000ResponseError):
        api._primary_incidents({"meldingen": "invalid"})


def test_empty_primary_feed_is_a_valid_response():
    assert primary({"meldingen": []}, {}) is None


def test_place_filter_does_not_match_inside_another_word():
    data = {
        "meldingen": [
            {
                "melding": "Melding aan de Edeseweg",
                "dienstid": "2",
                "dienst": "Brandweer",
                "regio": "Gelderland",
                "plaats": "Wageningen",
                "prio1": "1",
                "capcodes": [],
            }
        ]
    }

    assert primary(data, {"woonplaatsen": ["Ede"]}) is None


def test_exact_primary_place_still_matches(nested):
    assert primary(nested, {"woonplaatsen": ["Oudewater"]}) is not None


def test_region_matches_part_of_the_name():
    data = {
        "meldingen": [
            {
                "id": "1",
                "melding": "Politie",
                "dienstid": "1",
                "dienst": "Politie",
                "regio": "Eenheid Amsterdam",
                "plaats": "Amsterdam",
                "prio1": "1",
                "capcodes": [],
            }
        ]
    }

    assert primary(data, {"regios": "amsterdam"}) is not None
    assert primary(data, {"regios": "Rotterdam"}) is None


def test_primary_date_time_and_coordinates_are_normalized():
    result = API._normalize_primary_alert(
        {
            "melding": "Testmelding",
            "tekstmelding": "Testmelding",
            "dienstid": "2",
            "dienst": "Brandweer",
            "datum": "24-06",
            "tijd": "13:20 - 13:22",
            "lat": "52.123",
            "lon": "4.456",
            "prio1": "1",
            "capcodes": [],
        }
    )

    assert result["datum"].endswith("-06-24")
    assert "-06-24T13:22:00" in result["tijd"]
    assert result["latitude"] == 52.123
    assert result["longitude"] == 4.456


def test_leap_day_is_normalized():
    alert_date, timestamp = API._primary_datetime("29-02", "12:34")

    assert alert_date.endswith("-02-29")
    assert "T12:34:00" in timestamp


def test_newest_incident_wins_over_older_concrete_service():
    data = {
        "meldingen": [
            {
                "melding": "Nieuwste generieke melding",
                "dienstid": "2",
                "dienst": "Gereserveerd",
                "regio": "Utrecht",
                "plaats": "Utrecht",
                "prio1": "1",
                "capcodes": [],
            },
            {
                "melding": "Oudere concrete melding",
                "dienstid": "2",
                "dienst": "Brandweer",
                "regio": "Utrecht",
                "plaats": "Utrecht",
                "prio1": "1",
                "capcodes": [],
            },
        ]
    }

    result = primary(data, {"diensten": ["2"]})

    assert result["melding"] == "Nieuwste generieke melding"


# --- zoals de live feed het werkelijk levert (22-12-2026) --------------------

LIVE_FEED = {
    "high_id": 26539747,
    "meldingen": [
        {
            "id": -1,
            "melding": "App Update",
            "tekstmelding": "AlarmeringDroid 2.5 nu in play store verkrijgbaar!",
            "dienstid": 1,
            "regioid": 0,
            "dienst": "AlarmeringDroid",
            "regio": "Nederland",
            "plaats": "",
            "datum": "2026-12-15",
            "tijd": "09:00",
            "lat": None,
            "lon": None,
            "prio1": 1,
            "capcodes": [0],
            "capstring": " 20261215: AlarmeringDroid",
            "details": "Type: Nieuwe Versie!",
        },
        {
            "id": "26539747",
            "melding": "A1 13115 Koningin Wilhelminaplein 1062 Amsterdam 125618",
            "tekstmelding": "Ambulance met spoed naar Koningin Wilhelminaplein, Amsterdam",
            "dienstid": "3",
            "regioid": "1",
            "dienst": "Ambulance",
            "regio": "Amsterdam-Amstelland",
            "plaats": "1062HG  Amsterdam",
            "datum": "22-12",
            "tijd": "15:10",
            "lat": "52.35498",
            "lon": "4.84102",
            "prio1": "1",
            "capcodes": [
                {"capcode": "120115", "omschrijving": "Ambulance-13-115 GGD Amsterdam"},
                {"capcode": "120999", "omschrijving": "Lichtkrant / Amsterdam"},
            ],
        },
        {
            "id": "26539331",
            "melding": "B2 AMBU 17203 Dr. Molewaterplein 3015GD Rotterdam",
            "tekstmelding": "Ambulance met gepaste spoed naar Dr. Molewaterplein, Rotterdam",
            "dienstid": "3",
            "dienst": "Ambulance",
            "regio": "Rotterdam-Rijnmond",
            "plaats": "3015GD  Rotterdam",
            "datum": "22-12",
            "tijd": "13:45 - 13:59",
            "lat": "0.00000",
            "lon": "0.00000",
            "prio1": "0",
            "capcodes": [{"capcode": "1420102", "omschrijving": "Ambulance 17-411"}],
        },
    ],
}


def test_app_announcement_is_not_an_alert():
    # Vroeger liet dit bericht de verwerking crashen, zodat de sensor zonder
    # filter (of met politie) altijd op de RSS terugviel.
    result = primary(LIVE_FEED, {})

    assert result["id"] == "26539747"
    assert result["source"] == "primary"


def test_police_filter_skips_announcement():
    assert primary(LIVE_FEED, {"diensten": ["1"]}) is None


def test_iso_date_from_the_feed_is_accepted():
    alert_date, timestamp = API._primary_datetime("2026-12-15", "09:00")

    assert alert_date == "2026-12-15"
    assert timestamp.startswith("2026-12-15T09:00:00")


def test_zero_coordinates_mean_unknown():
    result = primary(LIVE_FEED, {"woonplaatsen": ["Rotterdam"]})

    assert result["latitude"] is None
    assert result["longitude"] is None


def test_capcodes_match_with_or_without_leading_zero():
    result = primary(LIVE_FEED, {"capcodes": "0120115"})

    assert result["id"] == "26539747"


def test_bare_capcode_numbers_are_normalized():
    assert API._capcode_entries([0, 1234, {"capcode": "0102998"}]) == [
        {"capcode": "1234", "omschrijving": None},
        {"capcode": "0102998", "omschrijving": None},
    ]


def test_one_unreadable_item_does_not_drop_the_feed(caplog, monkeypatch):
    data = {"meldingen": [{"id": "9", "melding": "Kapot"}] + LIVE_FEED["meldingen"]}
    original = API._normalize_primary_alert

    def flaky(melding):
        if melding.get("id") == "9":
            raise TypeError("onverwacht")
        return original(melding)

    monkeypatch.setattr(API, "_normalize_primary_alert", flaky)
    api = P2000Api(None)

    with caplog.at_level(logging.WARNING):
        first = api._primary_incidents(data)
        api._primary_incidents(data)

    assert len(first) == 2
    # Eén keer per reeks, niet bij elke polling.
    assert caplog.text.count("overgeslagen") == 1


def test_priority_is_read_from_the_pager_text():
    result = primary(LIVE_FEED, {})

    assert result["prio"] == "A1"
    assert primary(LIVE_FEED, {"woonplaatsen": "Rotterdam"})["prio"] == "B2"
    assert API.priority_code("P 1 BDH-05 Reanimatie") == "P1"
    assert API.priority_code("Prio 2 Hoefkade") == "P2"
    assert API.priority_code("a2 nieuwegein") == "A2"
    assert API.priority_code("Ambulance naar Gouda") == ""


def test_regions_match_across_spellings():
    def regio_alert(regio):
        return {
            "meldingen": [
                {
                    "id": "1",
                    "melding": "Test",
                    "dienstid": "3",
                    "dienst": "Ambulance",
                    "regio": regio,
                    "plaats": "",
                    "capcodes": [],
                }
            ]
        }

    assert primary(regio_alert("Brabant Zuid-Oost"), {"regios": ["brabant-zuidoost"]})
    assert primary(
        regio_alert("Noord- en Oost Gelderland"),
        {"regios": ["noord-en-oost-gelderland"]},
    )
    assert primary(regio_alert("Eenheid Amsterdam"), {"regios": ["eenheid-amsterdam"]})
    assert primary(regio_alert("Amsterdam-Amstelland"), {"regios": ["eenheid-amsterdam"]}) is None
    assert rss(
        RSS.replace("Amsterdam Amstelland", "Noord en Oost Gelderland"),
        {"regios": ["noord-en-oost-gelderland"]},
    )


def test_place_names_match_regardless_of_punctuation():
    data = {
        "meldingen": [
            {
                "id": "1",
                "melding": "A1 Spuihof",
                "dienstid": "3",
                "dienst": "Ambulance",
                "plaats": "3295HA  S Gravendeel",
                "capcodes": [],
            }
        ]
    }

    assert primary(data, {"woonplaatsen": ["'s-Gravendeel"]})


def test_radius_filter_and_distance():
    utrecht = (52.0907, 5.1214)
    amsterdam = P2000Filter.from_config({"radius": 50}, center=utrecht)
    near = P2000Filter.from_config({"radius": 10}, center=utrecht)

    result = find_alert(
        P2000Feed("primary", P2000Api(None)._primary_incidents(LIVE_FEED)),
        amsterdam,
    )

    assert result["id"] == "26539747"
    assert 30 < result["afstand_km"] < 40
    assert primary(LIVE_FEED, {}) is not None
    assert (
        find_alert(
            P2000Feed("primary", P2000Api(None)._primary_incidents(LIVE_FEED)),
            near,
        )
        is None
    )


def test_find_alerts_yields_every_match_newest_first():
    feed = P2000Feed("primary", P2000Api(None)._primary_incidents(LIVE_FEED))

    ids = [alert["id"] for alert in API.find_alerts(feed, P2000Filter())]

    assert ids == ["26539747", "26539331"]


def test_fingerprint_tells_repeats_with_the_same_text_apart():
    one = {"source": "primary", "id": "1", "tekstmelding": "A2 Weesp"}
    two = {"source": "primary", "id": "2", "tekstmelding": "A2 Weesp"}

    assert alert_fingerprint(one) != alert_fingerprint(two)


# --- backup RSS -------------------------------------------------------------

RSS = """\
<rss>
  <channel>
    <item>
      <title>2029577 - Prio 1 Incidentstraat Amsterdam</title>
      <code>2029577</code>
      <message>Prio 1 Incidentstraat Amsterdam</message>
      <lon></lon>
      <lat></lat>
      <RegName>Gereserveerd</RegName>
      <Dienst>Gereserveerd</Dienst>
      <pubDate>Wed, 24 Jun 2026 13:38:16 +0100</pubDate>
    </item>
    <item>
      <title>0102998 - Prio 1 Incidentstraat Amsterdam</title>
      <code>0102998</code>
      <message>Prio 1 Incidentstraat Amsterdam</message>
      <lon>4.8</lon>
      <lat>52.3</lat>
      <RegName>Amsterdam Amstelland</RegName>
      <Dienst>Brandweerdiensten</Dienst>
      <pubDate>Wed, 24 Jun 2026 13:38:16 +0100</pubDate>
    </item>
    <item>
      <title>1420059 - A1 Lifeliner naar Gouda</title>
      <code>1420059</code>
      <message>A1 Lifeliner naar Gouda</message>
      <RegName>Rotterdam Rijnmond</RegName>
      <Dienst>Lifeliner</Dienst>
      <pubDate>Wed, 24 Jun 2026 13:37:00 +0100</pubDate>
    </item>
  </channel>
</rss>
"""


def test_recognizes_prio_word_and_groups_duplicate_items():
    result = rss(RSS, {"prio1": 1, "diensten": ["2"]})

    assert result["dienst"] == "Brandweerdiensten"
    assert result["prio"] == "P1"
    assert result["prio1"] == "1"
    assert result["dienstid"] == "2"
    assert result["datum"] == "2026-06-24"
    assert result["latitude"] == 52.3
    # Omgerekend naar Nederlandse tijd, zoals de andere bronnen.
    assert result["tijd"] == "2026-06-24T14:38:16+02:00"
    assert {entry["capcode"] for entry in result["capcodes"]} == {
        "2029577",
        "0102998",
    }
    assert result["source"] == "rss"


def test_capcode_filter_matches_grouped_incident():
    result = rss(RSS, {"capcodes": ["2029577"]})

    assert result["dienst"] == "Brandweerdiensten"
    assert result["latitude"] == 52.3


def test_rss_capcode_without_leading_zero_matches():
    assert rss(RSS, {"capcodes": "102998"})["dienst"] == "Brandweerdiensten"


def test_lifeliner_filter():
    result = rss(RSS, {"lifeliners": 1, "diensten": ["3"]})

    assert result["melding"] == "A1 Lifeliner naar Gouda"
    assert result["prio"] == "A1"
    assert result["dienstid"] == "5"


def test_invalid_xml_raises_communication_error():
    with pytest.raises(P2000CommunicationError):
        API._rss_incidents("<rss>")


def test_prio_filter_rejects_unknown_letter_one_codes():
    changed = RSS.replace(
        "Prio 1 Incidentstraat Amsterdam", "B1 Incidentstraat Amsterdam"
    )

    result = rss(changed, {"prio1": 1})

    assert result["melding"] == "A1 Lifeliner naar Gouda"


def test_rss_place_filter_does_not_match_inside_another_word():
    assert rss(RSS, {"woonplaatsen": ["Dam"]}) is None


# --- alarmeringen.nl --------------------------------------------------------

ALARMERINGEN = """\
<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><title>Alarmeringen.nl feed</title>
<item>
  <title>a1 ambu 18193 spuihof 3295ha 's-gravendeel sg</title>
  <link>https://alarmeringen.nl/zuid-holland/zuid-holland-zuid/s-gravendeel/56274296/p2000-ambulance.html?utm_source=rss</link>
  <description>Ambulance met spoed naar Spuihof in 'S-Gravendeel</description>
  <pubDate>Tue, 22 Dec 2026 18:58:39 +0000</pubDate>
  <guid>898583d417df0acf9228801791813e11</guid>
</item>
<item>
  <title>p 1 brt-01 br wegvervoer auto vredehofplein s</title>
  <link>https://alarmeringen.nl/limburg/limburg-zuid/sittard/56274344/p2000-voertuigbrand.html</link>
  <description>Voertuigbrand op Vredehofplein in Sittard</description>
  <pubDate>Tue, 22 Dec 2026 18:57:00 +0000</pubDate>
  <guid>aaaa</guid>
</item>
<item>
  <title>1 voertuig te water moezelweg europoort rotte</title>
  <link>https://alarmeringen.nl/utrecht/nieuwegein/56274318/p2000-politie.html</link>
  <description>Politie naar Moezelweg in Nieuwegein voor Voertuig te water</description>
  <pubDate>Tue, 22 Dec 2026 18:56:00 +0000</pubDate>
  <guid>bbbb</guid>
</item>
<item>
  <title>prio 1 hoefkade sgravh ongeval wegvervoer</title>
  <link>https://alarmeringen.nl/messages/</link>
  <description>Ongeval met letsel op Hoefkade</description>
  <pubDate>Tue, 22 Dec 2026 18:55:00 +0000</pubDate>
  <guid>cccc</guid>
</item>
</channel></rss>
"""


def alarmeringen(config):
    feed = P2000Feed("alarmeringen", API._alarmeringen_incidents(ALARMERINGEN))
    return list(API.find_alerts(feed, P2000Filter.from_config(config)))


def test_alarmeringen_alerts_are_normalized():
    first, fire, police, unknown = alarmeringen({})

    assert first["id"] == "898583d417df0acf9228801791813e11"
    assert first["tekstmelding"] == "Ambulance met spoed naar Spuihof in 'S-Gravendeel"
    assert first["plaats"] == "'S-Gravendeel"
    assert first["regio"] == "Zuid-Holland Zuid"
    assert first["dienst"] == "Ambulance"
    assert first["prio"] == "A1"
    assert first["tijd"] == "2026-12-22T19:58:39+01:00"
    assert first["latitude"] is None
    assert first["source"] == "alarmeringen"

    assert (fire["dienstid"], fire["regio"], fire["plaats"]) == (
        "2",
        "Zuid-Limburg",
        "Sittard",
    )
    # Zonder regio in de link is de regio de provincie.
    assert (police["dienstid"], police["regio"]) == ("1", "Utrecht")
    # "Prio 1" kan politie of brandweer zijn: liever onbekend dan fout.
    assert (unknown["dienstid"], unknown["prio"], unknown["plaats"]) == ("", "P1", "")


def test_alarmeringen_filters():
    assert [a["plaats"] for a in alarmeringen({"woonplaatsen": "'s-Gravendeel"})] == [
        "'S-Gravendeel"
    ]
    assert [a["plaats"] for a in alarmeringen({"regios": ["zuid-limburg"]})] == [
        "Sittard"
    ]
    assert [a["dienst"] for a in alarmeringen({"diensten": ["1"]})] == ["Politie"]
    # Geen capcodes in deze bron: een capcodefilter vindt er niets.
    assert alarmeringen({"capcodes": "120115"}) == []


# --- Retry-After en User-Agent ------------------------------------------------


async def test_requests_identify_the_integration():
    session = FakeSession([FakeResponse(200, data={"meldingen": []})])

    await P2000Api(session).fetch_feed()

    assert "HomeAssistant-P2000" in session.headers[0]["User-Agent"]


async def test_primary_honours_a_long_retry_after():
    clock = Clock()
    session = FakeSession(
        [
            FakeResponse(429, headers={"Retry-After": "900"}),
            FakeResponse(200, text=RSS_ONE),
        ]
    )
    api = P2000Api(session, clock=clock)

    await api.fetch_feed()

    assert api.status()["primary_retry_in"] == 900


async def test_a_backup_asking_to_wait_is_left_alone_until_then():
    clock = Clock()
    session = FakeSession(
        [
            TimeoutError(),
            FakeResponse(503, headers={"Retry-After": "120"}),
            FakeResponse(200, text=ALARMERINGEN),
            # Volgende ronde: de RSS wordt overgeslagen zonder verzoek.
            FakeResponse(200, text=ALARMERINGEN),
        ]
    )
    api = P2000Api(session, clock=clock)

    await api.fetch_feed()
    clock.now += 30
    feed = await api.fetch_feed()

    assert feed.source == "alarmeringen"
    assert session.urls.count(P2000Api.URL_BACKUP) == 1


# --- live stream ------------------------------------------------------------

# Twee echte berichten uit de stream (24-12-2026), ingekort.
STREAM_NIJMEGEN = {
    "id": 114749,
    "ontvangen": "2026-12-24T14:11:23.000Z",
    "tekst": "A2 Ambu 08123 - Nijmegen Rit 397461",
    "leesbaar": "",
    "titel": "Ambu 08123 - Nijmegen",
    "spraak": "A2, gepaste spoed. Ambu 08123 - Nijmegen.",
    "prio": "A2",
    "dienst": "",
    "soort": "Ambulance",
    "regio": "",
    "straat": "",
    "plaats": "Nijmegen",
    "gemeente": "Nijmegen",
    "postcode": "",
    "lat": 51.83482,
    "lon": 5.83321,
    "geo": "plaats",
    "verminkt": False,
    "capcodes": [
        {"code": "0923100", "omschrijving": "Monitorcode Ambulancepost"},
        {"code": "0923123", "omschrijving": "Ambulance Nijmegen"},
    ],
}
STREAM_DEN_HAAG = {
    "id": 114748,
    "ontvangen": "2026-12-24T14:11:19.000Z",
    "tekst": "A2 Vaillantlaan SGRAVH : 15113",
    "prio": "A2",
    "soort": "Ambulance",
    "plaats": "",
    "gemeente": "",
    "lat": None,
    "lon": None,
    "capcodes": [{"code": "1520013", "omschrijving": "Ambulance 15-113"}],
}


def test_stream_message_becomes_an_alert():
    alert = stream_alert(STREAM_NIJMEGEN)

    assert alert["id"] == "114749"
    assert alert["source"] == "vp2000"
    assert alert["melding"] == alert["tekstmelding"] == STREAM_NIJMEGEN["tekst"]
    assert alert["dienstid"] == "3"
    assert alert["dienst"] == "Ambulance"
    assert alert["prio"] == "A2"
    assert alert["prio1"] == "0"
    assert alert["gemeente"] == "Nijmegen"
    assert alert["geo"] == "plaats"
    assert (alert["latitude"], alert["longitude"]) == (51.83482, 5.83321)
    assert alert["capcode"] == "0923100"
    # In de Nederlandse tijd, net als de andere bronnen.
    assert alert["tijd"] == "2026-12-24T15:11:23+01:00"
    assert alert["datum"] == "2026-12-24"
    assert "laat" not in alert
    assert stream_alert(STREAM_NIJMEGEN, late=True)["laat"] is True


def test_stream_alerts_without_position_or_place():
    alert = stream_alert(STREAM_DEN_HAAG)

    assert alert["latitude"] is None
    assert alert["plaats"] == ""


def test_municipality_filter_uses_the_stream_field():
    feed = P2000Feed(
        "primary",
        (),
        live=(stream_alert({**STREAM_NIJMEGEN, "plaats": "Lent"}),),
    )

    assert find_alert(feed, P2000Filter.from_config({"gemeenten": "Nijmegen"}))


def polled(*alerts):
    return tuple((alert,) for alert in alerts)


def primary_alert(alert_id, text, tijd, **extra):
    return {
        **stream_alert({"id": alert_id, "tekst": text, "soort": "Ambulance"}),
        "id": alert_id,
        "tijd": tijd,
        "source": "primary",
        **extra,
    }


def test_the_same_alert_from_stream_and_poll_comes_once():
    live = stream_alert(STREAM_NIJMEGEN)
    feed = P2000Feed(
        "primary",
        polled(
            primary_alert("9", STREAM_NIJMEGEN["tekst"], "2026-12-24T15:11:00+01:00"),
            primary_alert("8", "A1 Utrecht 211782", "2026-12-24T15:05:00+01:00"),
        ),
        live=(live,),
    )

    alerts = list(find_alerts(feed, P2000Filter()))

    assert [alert["source"] for alert in alerts] == ["vp2000", "primary"]
    assert alerts[1]["melding"] == "A1 Utrecht 211782"


def test_poll_counts_when_the_stream_version_does_not_match():
    # De stream kent hier geen regio; de gepollde versie wel.
    feed = P2000Feed(
        "primary",
        polled(
            primary_alert(
                "9",
                STREAM_NIJMEGEN["tekst"],
                "2026-12-24T15:11:00+01:00",
                regio="Gelderland-Zuid",
            )
        ),
        live=(stream_alert(STREAM_NIJMEGEN),),
    )

    alert = find_alert(feed, P2000Filter.from_config({"regios": ["gelderland-zuid"]}))

    assert alert["source"] == "primary"


def test_same_text_an_hour_apart_is_two_alerts():
    feed = P2000Feed(
        "primary",
        polled(
            primary_alert("2", "P 2 Brandmelding OMS", "2026-12-24T16:00:00+01:00"),
            primary_alert("1", "P 2 Brandmelding OMS", "2026-12-24T15:00:00+01:00"),
        ),
        live=(),
    )

    assert len(list(find_alerts(feed, P2000Filter()))) == 2
