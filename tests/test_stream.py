"""The V-P2000 live stream: reading Server-Sent Events into a buffer."""
from __future__ import annotations

import json
import threading
from datetime import timedelta

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.p2000.stream import BUFFER_SIZE, ENRICH_WAIT, P2000Stream


class FakeContent:
    def __init__(self, lines):
        self._lines = [line.encode() + b"\n" for line in lines]

    def __aiter__(self):
        return self._iter()

    async def _iter(self):
        for line in self._lines:
            yield line


class FakeResponse:
    def __init__(self, lines):
        self.content = FakeContent(lines)


def message(alert_id, text="A1 Utrecht 211782", minutes_ago=0, **extra):
    received = dt_util.utcnow() - timedelta(minutes=minutes_ago)
    return json.dumps(
        {
            "id": alert_id,
            "ontvangen": received.isoformat().replace("+00:00", "Z"),
            "tekst": text,
            "soort": "Ambulance",
            "prio": "A1",
            "regio": "Utrecht",
            **extra,
        }
    )


async def test_reads_events_and_skips_pings(hass):
    stream = P2000Stream(hass, None)
    updates = []
    stream.add_listener(lambda: updates.append(len(stream.alerts())))

    await stream._read(
        FakeResponse(
            [
                "retry: 5000",
                "",
                ": ping",
                "",
                "event: melding",
                f"data: {message(1)}",
                "",
                "event: status",
                'data: {"ok": true}',
                "",
                "event: melding",
                f"data: {message(2, 'A2 Zeist 1')}",
                "",
            ]
        )
    )

    assert [alert["id"] for alert in stream.alerts()] == ["2", "1"]
    assert updates == [1, 2]


async def test_late_and_updated_messages(hass):
    stream = P2000Stream(hass, None)

    stream.handle_event("melding_oud", message(5))
    assert stream.alerts()[0]["laat"] is True

    stream.handle_event("melding", message(6, plaats=""))
    # Een aanvulling (nu met plaats) vervangt de melding op haar plek.
    stream.handle_event("melding", message(6, plaats="Utrecht"))
    stream.handle_event("melding", message(7))

    assert [alert["id"] for alert in stream.alerts()] == ["7", "6", "5"]
    assert stream.alerts()[1]["plaats"] == "Utrecht"


async def test_broken_messages_are_ignored(hass):
    stream = P2000Stream(hass, None)

    stream.handle_event("melding", "{niet: json")
    stream.handle_event("melding", "[1, 2]")
    stream.handle_event("melding", '{"tekst": "zonder id"}')

    assert stream.alerts() == ()


async def test_buffer_drops_old_and_excess_alerts(hass):
    stream = P2000Stream(hass, None)

    stream.handle_event("melding", message(1, minutes_ago=180))
    stream.handle_event("melding", message(2, minutes_ago=60))
    assert [alert["id"] for alert in stream.alerts()] == ["2"]

    for alert_id in range(3, BUFFER_SIZE + 10):
        stream.handle_event("melding", message(alert_id))
    assert len(stream.alerts()) == BUFFER_SIZE
    assert stream.alerts()[0]["id"] == str(BUFFER_SIZE + 9)


async def test_bare_alert_waits_for_its_enriched_version(hass, freezer):
    stream = P2000Stream(hass, None)
    updates = []
    threads = []
    stream.add_listener(lambda: updates.append(len(stream.alerts())))
    stream.add_listener(lambda: threads.append(threading.get_ident()))

    # Eerst kaal, een paar seconden later aangevuld: één melding, één update.
    stream.handle_event("melding", message(1, regio=""))
    assert stream.alerts() == ()
    stream.handle_event(
        "melding", message(1, leesbaar="Ambulance met spoed naar Utrecht")
    )
    assert updates == [1]
    assert stream.alerts()[0]["tekstmelding"] == "Ambulance met spoed naar Utrecht"

    # Komt er geen aanvulling, dan gaat de kale melding na het wachten door.
    stream.handle_event("melding", message(2, "A1 Zeist 1", regio=""))
    freezer.tick(timedelta(seconds=ENRICH_WAIT + 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert [alert["id"] for alert in stream.alerts()] == ["2", "1"]
    assert stream.alerts()[0]["tekstmelding"] == "A1 Zeist 1"
    # Ook na het wachten in de event loop: entiteiten schrijven daar hun state.
    assert set(threads) == {threading.get_ident()}

    # Een late melding wacht niet: die geeft toch geen event.
    stream.handle_event("melding_oud", message(3, regio=""))
    assert stream.alerts()[0]["id"] == "3"
