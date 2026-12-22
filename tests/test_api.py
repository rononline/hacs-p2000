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
)


class FakeResponse:
    def __init__(self, status, data=None, text=None):
        self.status = status
        self._data = data
        self._text = text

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

    def get(self, url=None, *args, timeout=None, **kwargs):
        self.urls.append(url)
        self.timeouts.append(timeout)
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


async def test_both_sources_failing_names_both_causes(caplog):
    session = FakeSession([TimeoutError(), TimeoutError()])

    with pytest.raises(P2000CommunicationError) as err:
        await P2000Api(session).fetch_feed()

    # Een timeout heeft een lege str(); zonder het type stond er niets.
    assert "primaire API: TimeoutError" in str(err.value)
    assert "backup RSS: TimeoutError" in str(err.value)
    assert "TimeoutError" in caplog.text


async def test_primary_failure_is_logged_once_and_recovery_once(caplog):
    session = FakeSession(
        [
            TimeoutError(),
            FakeResponse(200, text=RSS_ONE),
            TimeoutError(),
            FakeResponse(200, text=RSS_ONE),
            FakeResponse(200, data={"meldingen": []}),
        ]
    )
    api = P2000Api(session)

    with caplog.at_level(logging.INFO):
        for _ in range(3):
            await api.fetch_feed()

    assert caplog.text.count("Fout bij P2000 API") == 1
    assert caplog.text.count("primaire API hersteld") == 1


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
    assert result["prio"] == "1"
    assert result["datum"] == "2026-06-24"
    assert result["latitude"] == 52.3
    assert result["tijd"] == "2026-06-24T13:38:16+01:00"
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
    assert result["prio"] == "1"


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
