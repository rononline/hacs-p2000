"""Tests for the integration inside Home Assistant: setup, sharing, entities."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_NAME, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
)

from custom_components.p2000.api import (
    P2000Api,
    P2000CommunicationError,
    P2000Feed,
    _rss_incidents,
)
from custom_components.p2000.const import DOMAIN
from custom_components.p2000.diagnostics import (
    async_get_config_entry_diagnostics,
)

SENSOR = "sensor.p2000"
EVENT = "event.p2000_melding"


def alert(alert_id, text, **extra):
    """A primary alert as `P2000Api` hands it over after normalizing."""
    return {
        "id": alert_id,
        "melding": text,
        "tekstmelding": text,
        "dienstid": "2",
        "dienst": "Brandweer",
        "regio": "Utrecht",
        "plaats": "Utrecht",
        "prio1": "1",
        "prio": "1",
        "capcode": "",
        "capcodes": [],
        "datum": "",
        "tijd": "",
        "latitude": None,
        "longitude": None,
        "source": "primary",
        **extra,
    }


def primary_feed(*alerts):
    return P2000Feed("primary", tuple((item,) for item in alerts))


def rss_feed(message, pub_date="Tue, 22 Dec 2026 15:13:19 +0100"):
    return P2000Feed(
        "rss",
        _rss_incidents(
            f"<rss><channel><item><title>1 - {message}</title><code>1</code>"
            f"<message>{message}</message><Dienst>Brandweerdiensten</Dienst>"
            f"<pubDate>{pub_date}</pubDate></item></channel></rss>"
        ),
    )


@pytest.fixture
def source():
    """Stand in for the P2000 sources; set `.result` to what they return."""
    state = SimpleNamespace(result=primary_feed(), calls=[])

    async def fake_fetch(self, capcodes=()):
        state.calls.append(tuple(capcodes))
        result = state.result
        if callable(result):
            result = await result()
        if isinstance(result, Exception):
            raise result
        return result

    with patch.object(P2000Api, "fetch_feed", fake_fetch):
        yield state


def entry(name="P2000", **options):
    return MockConfigEntry(
        domain=DOMAIN, title=name, data={CONF_NAME: name, **options}
    )


async def setup(hass: HomeAssistant, *entries: MockConfigEntry) -> None:
    for config_entry in entries:
        config_entry.add_to_hass(hass)
    for config_entry in entries:
        # De eerste setup laadt het domein, en daarmee alle entries al.
        if config_entry.state is ConfigEntryState.NOT_LOADED:
            assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def tick(hass, freezer):
    freezer.tick(timedelta(seconds=31))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_sensor_shows_latest_matching_alert(hass, source):
    source.result = primary_feed(
        alert("2", "Brand Amersfoort", plaats="Amersfoort"),
        alert("1", "Brand Utrecht"),
    )

    await setup(hass, entry(woonplaatsen="Utrecht"))

    state = hass.states.get(SENSOR)
    assert state.state == "Brand Utrecht"
    assert state.attributes["source"] == "primary"
    # Eerste blik: geen melding als event, dat zou een oude melding zijn.
    assert hass.states.get(EVENT).state == STATE_UNKNOWN


async def test_entries_share_one_fetch_except_capcodes(hass, source, freezer):
    entries = [
        entry("Brand", diensten=["2"]),
        entry("Utrecht", woonplaatsen="Utrecht"),
        entry("Pieper", capcodes="0912345"),
    ]

    await setup(hass, *entries)

    assert sorted(source.calls) == [(), ("0912345",)]

    await tick(hass, freezer)
    assert len(source.calls) == 4

    for config_entry in entries:
        assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert hass.data[DOMAIN] == {}


async def test_setup_does_not_wait_for_a_slow_source(hass, source):
    release = asyncio.Event()

    async def slow():
        await release.wait()
        return primary_feed(alert("1", "Eindelijk"))

    source.result = slow
    config_entry = entry()
    config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == STATE_UNKNOWN

    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SENSOR).state == "Eindelijk"


async def test_outage_keeps_restored_alert(hass, source):
    mock_restore_cache(
        hass,
        [
            State(
                SENSOR,
                "Oude melding",
                {"capcode": "BRAND", "friendly_name": "P2000", "icon": "mdi:x"},
            )
        ],
    )
    source.result = P2000CommunicationError("down")

    await setup(hass, entry())

    state = hass.states.get(SENSOR)
    assert state.state == "Oude melding"
    assert state.attributes["capcode"] == "BRAND"
    assert state.attributes["icon"] == "mdi:fire-truck"


async def test_outage_without_alert_is_unavailable(hass, source):
    source.result = P2000CommunicationError("down")

    await setup(hass, entry())

    assert hass.states.get(SENSOR).state == STATE_UNAVAILABLE
    # De event-entiteit blijft beschikbaar: terugkeren uit unavailable zou
    # anders als nieuwe toestand een automatisering laten afgaan.
    assert hass.states.get(EVENT).state == STATE_UNKNOWN


async def test_event_fires_for_a_new_alert_with_the_same_text(
    hass, source, freezer
):
    source.result = primary_feed(alert("1", "A2 Weesp"))
    await setup(hass, entry())

    source.result = primary_feed(alert("2", "A2 Weesp"), alert("1", "A2 Weesp"))
    await tick(hass, freezer)

    event = hass.states.get(EVENT)
    assert event.state != STATE_UNKNOWN
    assert event.attributes["event_type"] == "melding"
    assert event.attributes["id"] == "2"
    # De sensor ziet hier geen verandering: precies het gat dat het event dicht.
    assert hass.states.get(SENSOR).state == "A2 Weesp"

    # Valt de nieuwste weg en komt een eerder gezien bericht bovenaan, dan
    # is dat geen nieuwe melding.
    fired_at = event.state
    source.result = primary_feed(alert("1", "A2 Weesp"))
    await tick(hass, freezer)
    assert hass.states.get(EVENT).state == fired_at


async def test_event_does_not_repeat_an_alert_when_the_source_switches(
    hass, source, freezer
):
    source.result = primary_feed(alert("1", "Brand Utrecht"))
    await setup(hass, entry())

    source.result = rss_feed("P 1 Brand Utrecht")
    await tick(hass, freezer)
    assert hass.states.get(EVENT).state == STATE_UNKNOWN

    source.result = rss_feed("P 1 Brand Zeist", "Tue, 22 Dec 2026 15:20:00 +0100")
    await tick(hass, freezer)
    assert hass.states.get(EVENT).attributes["source"] == "rss"


async def test_options_change_reloads_with_new_filter(hass, source):
    source.result = primary_feed(
        alert("2", "Brand Zeist", plaats="Zeist"),
        alert("1", "Brand Utrecht"),
    )
    config_entry = entry(woonplaatsen="Utrecht")
    await setup(hass, config_entry)
    assert hass.states.get(SENSOR).state == "Brand Utrecht"

    flow = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert CONF_NAME not in {str(key) for key in flow["data_schema"].schema}
    result = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"woonplaatsen": ["Zeist"]}
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options["woonplaatsen"] == ["Zeist"]
    assert hass.states.get(SENSOR).state == "Brand Zeist"
    # Herladen met een ander filter: de nieuwe match is geen nieuwe melding.
    assert hass.states.get(EVENT).state == STATE_UNKNOWN


async def test_renaming_the_entry_renames_the_entities(hass, source):
    config_entry = entry("P2000")
    await setup(hass, config_entry)

    hass.config_entries.async_update_entry(config_entry, title="Thuis")
    await hass.async_block_till_done(wait_background_tasks=True)

    # Zelfde entity_id (unique_id), nieuwe naam.
    assert hass.states.get(SENSOR).name == "Thuis"
    assert hass.states.get(EVENT).name == "Thuis melding"


async def test_repair_issue_after_an_hour_without_sources(hass, source, freezer):
    issues = ir.async_get(hass)
    source.result = P2000CommunicationError("alles plat")
    await setup(hass, entry())

    freezer.tick(timedelta(minutes=30))
    await tick(hass, freezer)
    assert issues.async_get_issue(DOMAIN, "sources_unavailable") is None

    freezer.tick(timedelta(minutes=30))
    await tick(hass, freezer)
    issue = issues.async_get_issue(DOMAIN, "sources_unavailable")
    assert issue is not None
    assert issue.translation_placeholders["error"] == "alles plat"

    source.result = primary_feed(alert("1", "Brand Utrecht"))
    await tick(hass, freezer)
    assert issues.async_get_issue(DOMAIN, "sources_unavailable") is None


async def test_user_flow_creates_entry(hass, source):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "Thuis", "woonplaatsen": ["Utrecht"]}
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Thuis"
    assert hass.states.get("sensor.thuis") is not None


async def test_capcodes_must_be_digits(hass, source):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "Pieper", "capcodes": ["01201l5"]}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"capcodes": "invalid_capcode"}


async def test_older_comma_separated_options_open_as_lists(hass, source):
    config_entry = entry(woonplaatsen="Utrecht, Zeist", regios="Amsterdam")
    await setup(hass, config_entry)

    flow = await hass.config_entries.options.async_init(config_entry.entry_id)
    defaults = {
        str(key): key.default() for key in flow["data_schema"].schema
    }
    assert defaults["woonplaatsen"] == ["Utrecht", "Zeist"]
    assert defaults["regios"] == ["Amsterdam"]

    await hass.config_entries.options.async_configure(
        flow["flow_id"], {"woonplaatsen": ["Utrecht"]}
    )
    assert config_entry.options["woonplaatsen"] == ["Utrecht"]
    assert config_entry.options["capcodes"] == []


async def test_radius_uses_the_home_location(hass, source):
    hass.config.latitude, hass.config.longitude = 52.0907, 5.1214
    source.result = primary_feed(
        alert("2", "Ver weg", latitude=53.2, longitude=6.56),
        alert("1", "Dichtbij", latitude=52.1, longitude=5.13),
    )

    await setup(hass, entry(radius=10))

    state = hass.states.get(SENSOR)
    assert state.state == "Dichtbij"
    assert state.attributes["afstand_km"] == 1.2


def recent(minutes=0):
    return (dt_util.now() - timedelta(minutes=minutes)).isoformat()


async def test_map_shows_recent_alerts_with_coordinates(hass, source, freezer):
    hass.config.latitude, hass.config.longitude = 52.0907, 5.1214
    source.result = primary_feed(
        alert("3", "Zonder plek", tijd=recent()),
        alert("2", "Brand Zeist", latitude=52.09, longitude=5.23, tijd=recent()),
        alert("1", "Oud", latitude=52.1, longitude=5.13, tijd=recent(180)),
    )

    await setup(hass, entry(kaart=True))

    states = hass.states.async_all("geo_location")
    assert [state.name for state in states] == ["Brand Zeist"]
    assert states[0].attributes["source"] == "p2000"
    assert 7 < float(states[0].state) < 8

    source.result = primary_feed(
        alert("4", "Brand Bunnik", latitude=52.06, longitude=5.2, tijd=recent())
    )
    await tick(hass, freezer)

    assert [state.name for state in hass.states.async_all("geo_location")] == [
        "Brand Bunnik"
    ]


async def test_map_is_off_by_default(hass, source):
    source.result = primary_feed(
        alert("2", "Brand Zeist", latitude=52.09, longitude=5.23, tijd=recent())
    )

    await setup(hass, entry())

    assert hass.states.async_all("geo_location") == []


async def test_diagnostics_leave_out_the_home_location(hass, source):
    hass.config.latitude, hass.config.longitude = 52.0907, 5.1214
    source.result = primary_feed(
        alert("1", "Brand Zeist", latitude=52.09, longitude=5.23)
    )
    config_entry = entry(woonplaatsen=["Zeist"])
    await setup(hass, config_entry)

    result = await async_get_config_entry_diagnostics(hass, config_entry)

    assert result["filter"]["center"] == "**REDACTED**"
    assert result["feed"]["match"]["afstand_km"] == "**REDACTED**"
    assert result["feed"]["source"] == "primary"
    assert result["coordinator"]["last_update_success"] is True
    assert "52.09" not in str(result["filter"])
