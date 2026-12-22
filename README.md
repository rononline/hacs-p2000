# P2000 — Home Assistant Integration

Monitor Dutch P2000 emergency pager messages (fire, police, ambulance, coastguard) directly in Home Assistant.

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/integration)

## Features

- Real-time P2000 alerts as a sensor entity
- An event entity that fires once for every new matching alert
- Filter by distance from home, city/village, municipality, region, capcode and emergency service
- Priority 1 only and lifeliner options
- Optional: recent alerts on the Home Assistant map
- Two backup sources if the primary API is unavailable
- Diagnostics download for bug reports
- Configurable via the Home Assistant UI — no YAML required

## Installation

### Via HACS (recommended)

1. Open HACS in Home Assistant
2. Go to **Integrations** → click the three dots → **Custom repositories**
3. Add `https://github.com/rononline/hacs-p2000` as an **Integration**
4. Search for **P2000** and install it
5. Restart Home Assistant

### Manual

1. Copy the `custom_components/p2000` folder to your HA `custom_components` directory
2. Restart Home Assistant

## Configuration

Go to **Settings → Devices & Services → Add Integration** and search for **P2000**.

| Field | Description |
|---|---|
| Name | Sensor name (used as entity ID) |
| Icon | MDI icon, e.g. `mdi:fire-truck` |
| Cities / villages | One or more woonplaatsen, e.g. `Amstelveen`. Compared with the alert's town (ignoring case and punctuation, so `'s-Gravendeel` = `S Gravendeel`) and searched for in the alert text |
| Municipalities | One or more gemeenten. The sources have no municipality field: the name is compared with the town and searched for in the alert text, so for a municipality with several towns, list those towns as well |
| Regions | Pick safety regions or police units from the list, or type part of a region name: `Amsterdam` matches both `Amsterdam-Amstelland` (fire, ambulance) and the Amsterdam police unit |
| Radius around home | Only alerts within this many km of your home location; `0` = off. Alerts without coordinates are left out, and the backup sources often have none |
| Emergency services | Select one or more: Politie, Brandweer, Ambulance, Kustwacht |
| Capcodes | One or more capcodes (digits only); leading zeros do not matter (`0120115` = `120115`) |
| Priority 1 only | Only A1 / P 1 alerts |
| Lifeliners | Show lifeliners only (excludes all other services) |
| Show alerts on the map | Recent alerts with coordinates as map entities, see below |

All filter fields are optional, and all filters you fill in must match.
Leaving them empty returns all alerts.

You can update the filters at any time via **Settings → Devices & Services → P2000 → Configure**.

## Sensor attributes

The sensor state holds the latest known alert message and keeps that last
known state during temporary source outages. The following attributes are available:

| Attribute | Description |
|---|---|
| `melding` | Full alert text |
| `tijd` | Alert timestamp in ISO 8601 format |
| `datum` | Alert date in `YYYY-MM-DD` format |
| `capcode` | First capcode associated with the alert |
| `capcodes` | All capcodes associated with the alert |
| `dienst` | Emergency service (Brandweer, Ambulance, etc.) |
| `regio` | Emergency service region |
| `prio` | Priority code from the pager text: `A1`, `A2`, `B1`, `B2`, `P1` … `P5`, or empty when unknown |
| `prio1` | `1` for priority 1 (A1, P 1), otherwise `0` |
| `afstand_km` | Distance from your home location in km (if the alert has coordinates) |
| `latitude` | Numeric latitude (if available) |
| `longitude` | Numeric longitude (if available) |
| `source` | Data source: `primary`, `rss` or `alarmeringen` |

The attributes above use the same format for every data source. The primary
API may provide additional source-specific attributes.

> **Changed in 1.4.0:** `prio` used to be `1` or `Unknown`. Use `prio1` for
> a priority 1 check, or `prio` for the exact code.

## Event entity

Every config entry also gets an event entity, e.g. `event.p2000_melding`. It
fires an event of type `melding` for every new matching alert, with the same
attributes as the sensor. Use it to trigger automations: the sensor's state
does not change when a new alert has exactly the same text as the previous
one, but the event still fires.

The event does not fire for:

- the first alert seen after a restart or after changing the filters (that is
  usually an old alert);
- the first alert after switching between the primary API and the RSS backup
  (both describe the same alert differently, so it would fire twice);
- an alert it has already fired for.

Alerts that arrive while Home Assistant is restarting are therefore not
reported afterwards.

## Example automation

```yaml
automation:
  - alias: "Notify on fire truck near me"
    triggers:
      - trigger: state
        entity_id: event.p2000_melding
        not_from: unavailable
    conditions:
      - condition: template
        value_template: "{{ 'Brandweer' in trigger.to_state.attributes.dienst }}"
    actions:
      - action: notify.mobile_app
        data:
          title: "P2000 Brandweer"
          message: "{{ trigger.to_state.attributes.tekstmelding }}"
```

The `capcodes`, `capstring` and `details` attributes are not stored in the
recorder database, to keep it small; they are available in automations.

## Map

With **Show alerts on the map** on, every recent matching alert (at most 20,
from the last two hours) that has coordinates becomes a `geo_location`
entity. They appear on the default map and disappear when the alert leaves
the feed. For a map card with only these alerts:

```yaml
type: map
geo_location_sources:
  - p2000
```

## Data sources

- **Primary**: [AlarmeringDroid API](https://beta.alarmeringdroid.nl)
- **Backup**: RSS feed via brandweer-berkel-enschot.nl
- **Second backup**: [alarmeringen.nl](https://alarmeringen.nl). Only urgent
  alerts (A1, P 1), without capcodes or coordinates; the service is inferred
  from the text and left empty when unclear

After a failure of the primary API, the backups are used for five minutes
before the primary API is tried again, so a slow outage does not delay every
update by 20 seconds.

All config entries share one fetch every 30 seconds; only entries with
capcodes get their own, because the primary API applies that filter
server-side.

## Development

```sh
uv venv -p 3.13 && uv pip install -r requirements_test.txt
.venv/bin/python -m pytest
```

## Credits

Original integration by [@leeuwte](https://github.com/leeuwte).
