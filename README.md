# P2000 — Home Assistant Integration

Monitor Dutch P2000 emergency pager messages (fire, police, ambulance, coastguard) directly in Home Assistant.

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/integration)

## Features

- Live P2000 alerts within seconds, from the V-P2000 stream, with polled
  sources alongside it
- An event entity that fires once for every new matching alert, also across
  a restart, and a button to fire a test alert
- Filter by distance from home, city/village, municipality, region, capcode and emergency service
- Priority 1 only and lifeliner options
- Optional: recent alerts on the Home Assistant map
- Three polled sources besides the stream, each a backup for the other
- Ready-made blueprint for a push notification on your phone
- Diagnostics download for bug reports, and a repair notice when no source
  has answered for an hour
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
| Name | Name of the entry and its entities (used for the entity IDs) |
| Icon | MDI icon, e.g. `mdi:fire-truck` |
| Cities / villages | One or more woonplaatsen, e.g. `Amstelveen`. Compared with the alert's town (ignoring case and punctuation, so `'s-Gravendeel` = `S Gravendeel`) and searched for in the alert text |
| Municipalities | One or more gemeenten. Alerts from the live stream carry their municipality; for the other sources the name is compared with the town and searched for in the alert text, so for a municipality with several towns, list those towns as well |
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
To change the name, rename the entry there (**⋮ → Rename**): the entities get
the new name, their entity IDs stay the same.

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
| `source` | Data source: `vp2000` (live stream), `primary`, `rss`, `alarmeringen`, or `test` for the test button |

Alerts from the live stream also have `gemeente`, `straat`, `postcode`,
`titel`, `spraak` (a text written for text-to-speech) and `geo`: whether the
coordinates are of the address (`adres`), the street (`straat`) or only the
town (`plaats`).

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

An alert counts as new when it has not been seen before, by its id and by
its text: the same alert from another source (the stream and the primary API
send the same text) fires once. The same text within ten minutes is the same
alert, such as a repeated page; later it is a new one.

What has fired is remembered across restarts. After a restart, a filter
change or a switch of source, alerts up to five minutes old still fire, so an
alert that came in while Home Assistant restarted is not lost, and older
ones do not.

To try your automations, press the **test alert** button (e.g.
`button.p2000_testmelding`): it fires an event with `source: test`.

## Notification blueprint

The quickest way to get an alert on your phone:

[![Open your Home Assistant instance and show the blueprint import dialog with a specific blueprint pre-filled.](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Frononline%2Fhacs-p2000%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fp2000%2Fp2000_notify.yaml)

Pick the event entity and your phone (with the Home Assistant app), and
optionally *priority 1 only* and extra actions. The title shows the service,
priority and town, e.g. `Brandweer P1 – Utrecht`; the message is the pager
text. Which alerts come through is set in the integration's own filters.

## Example automation

Or write your own:

```yaml
automation:
  - alias: "Notify on fire truck near me"
    triggers:
      - trigger: state
        entity_id: event.p2000_melding
        not_from: unavailable
    conditions:
      # At startup the entity gets its old state back; that is no new alert.
      - "{{ trigger.from_state is not none }}"
      - condition: state
        entity_id: event.p2000_melding
        attribute: dienst
        state: Brandweer
    actions:
      # Replace with your phone's action: notify.mobile_app_<device name>
      - action: notify.mobile_app_my_phone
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

## Dashboard

A card with the latest alert and a map of recent alerts (the map needs
**Show alerts on the map**):

```yaml
type: vertical-stack
cards:
  - type: markdown
    title: P2000
    content: >-
      {%- set s = 'sensor.p2000' -%}
      **{{ [state_attr(s, 'dienst'), state_attr(s, 'prio')] | select | join(' ') }}**
      · {{ state_attr(s, 'plaats') }}
      {%- if state_attr(s, 'afstand_km') is not none %}
      ({{ state_attr(s, 'afstand_km') }} km){% endif %}

      {{ states(s) }}

      <small>{{ as_timestamp(state_attr(s, 'tijd'), none)
        | timestamp_custom('%d-%m %H:%M', default='') }}</small>
  - type: map
    geo_location_sources:
      - p2000
    hours_to_show: 2
  - type: logbook
    entities:
      - event.p2000_melding
    hours_to_show: 24
```

## Data sources

- **Live stream**: [V-P2000](https://p2000.v-service.nl), which forwards
  every alert its receiver picks up within seconds (Server-Sent Events). One
  connection per Home Assistant
- **Primary**: [AlarmeringDroid API](https://beta.alarmeringdroid.nl)
- **Backup**: RSS feed via brandweer-berkel-enschot.nl
- **Second backup**: [alarmeringen.nl](https://alarmeringen.nl). Only urgent
  alerts (A1, P 1), without capcodes or coordinates; the service is inferred
  from the text and left empty when unclear

The stream and the polled sources run side by side: the stream is faster
and has more detail, the polled source fills in what it lacks (not every
stream alert has a region) or misses. The same alert from both comes once.
If the stream is down, polling simply goes on; if polling fails while the
stream is up, the integration carries on with the stream.

After a failure of the primary API, the backups are used for five minutes
before the primary API is tried again, so a slow outage does not delay every
update by 20 seconds.

All config entries share one fetch every 30 seconds; only entries with
capcodes get their own from the primary API, because it applies that filter
server-side. The backups have no such filter and are fetched once per round
for everyone.

If no source has answered for an hour, a notice appears under **Settings →
Repairs**; it disappears by itself when a source is back.

## Bugs and questions

Please [open an issue](https://github.com/rononline/hacs-p2000/issues/new/choose).
For a bug, attach the diagnostics: **Settings → Devices & Services → P2000 →
⋮ → Download diagnostics**. Your home location is left out of it.

## Development

```sh
uv venv -p 3.13 && uv pip install -r requirements_test.txt
.venv/bin/python -m pytest
```

## Credits

Original integration by [@leeuwte](https://github.com/leeuwte).
The live stream client and the rules for deduplicating and for alerts after
a restart are based on [V-P2000](https://github.com/BigDaddy-NL/V-P2000) by
BigDaddy-NL (MIT).

## License

[MIT](LICENSE). The license covers this code only; the P2000 data comes from the sources above, under their own terms.
