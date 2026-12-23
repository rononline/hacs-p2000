"""The notification blueprint, run as a real automation."""
from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_integration,
    mock_platform,
)

BLUEPRINT = (
    Path(__file__).parent.parent
    / "blueprints/automation/p2000/p2000_notify.yaml"
)
EVENT = "event.p2000_melding"


@pytest.fixture
def sent(hass: HomeAssistant) -> list[dict]:
    """A stand-in for the mobile app's notify action; records what it sends."""
    messages: list[dict] = []

    async def async_call_action_from_config(hass, config, variables, context):
        messages.append(
            {
                key: config[key].async_render(variables)
                for key in ("title", "message")
            }
        )

    mock_integration(hass, MockModule("mobile_app"))
    mock_platform(
        hass,
        "mobile_app.device_action",
        SimpleNamespace(
            ACTION_SCHEMA=cv.DEVICE_ACTION_BASE_SCHEMA.extend(
                {
                    vol.Required("type"): "notify",
                    vol.Required("message"): cv.template,
                    vol.Optional("title"): cv.template,
                }
            ),
            async_call_action_from_config=async_call_action_from_config,
        ),
    )
    return messages


@pytest.fixture
async def phone(hass: HomeAssistant, sent) -> str:
    config_entry = MockConfigEntry(domain="mobile_app", data={"webhook_id": "x"})
    config_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("mobile_app", "telefoon")},
        name="Telefoon",
    )
    return device.id


def fire(hass, timestamp, **attributes):
    hass.states.async_set(
        EVENT,
        timestamp,
        {
            "event_type": "melding",
            "tekstmelding": "P 1 BDH-01 Brand woning Utrecht",
            "dienst": "Brandweer",
            "plaats": "Utrecht",
            "prio": "P1",
            "prio1": "1",
            **attributes,
        },
    )


async def test_new_alert_is_sent_to_the_phone(hass, phone, sent):
    await _setup(hass, phone)

    fire(hass, "2026-12-23T10:00:00+00:00")
    await hass.async_block_till_done()

    assert sent == [
        {
            "title": "Brandweer P1 – Utrecht",
            "message": "P 1 BDH-01 Brand woning Utrecht",
        }
    ]


async def test_prio1_only_skips_other_alerts(hass, phone, sent):
    await _setup(hass, phone, alleen_prio1=True)

    fire(hass, "2026-12-23T10:00:00+00:00", prio="P2", prio1="0")
    await hass.async_block_till_done()
    assert sent == []

    fire(hass, "2026-12-23T10:01:00+00:00")
    await hass.async_block_till_done()
    assert len(sent) == 1


async def test_restored_state_at_startup_is_not_sent(hass, phone, sent):
    await _setup(hass, phone, create_state=False)

    # Bij het opstarten verschijnt de entiteit met haar oude toestand.
    fire(hass, "2026-12-22T10:00:00+00:00")
    await hass.async_block_till_done()

    assert sent == []


async def test_extra_actions_get_the_alert(hass, phone, sent):
    events = []
    hass.bus.async_listen("p2000_test", events.append)
    await _setup(
        hass,
        phone,
        extra_acties=[
            {"event": "p2000_test", "event_data": {"plaats": "{{ plaats }}"}}
        ],
    )

    fire(hass, "2026-12-23T10:00:00+00:00", plaats="Zeist")
    await hass.async_block_till_done()

    assert [event.data for event in events] == [{"plaats": "Zeist"}]


async def _setup(hass, phone, create_state=True, **inputs):
    target = Path(hass.config.path("blueprints/automation/p2000"))
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy(BLUEPRINT, target / BLUEPRINT.name)
    if create_state:
        hass.states.async_set(EVENT, "unknown", {"event_type": None})
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "use_blueprint": {
                    "path": f"p2000/{BLUEPRINT.name}",
                    "input": {"melding": EVENT, "telefoon": phone, **inputs},
                }
            }
        },
    )
    await hass.async_block_till_done()
