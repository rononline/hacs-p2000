"""The live alert stream of V-P2000 (Server-Sent Events).

p2000.v-service.nl stuurt elke melding door zodra een ontvanger hem opvangt,
seconden eerder dan het pollen ze ziet. Eén verbinding per Home Assistant,
gedeeld door alle coordinators. De meldingen komen in een buffer (twee uur,
hooguit 500) die bij elke ronde naast de gepollde bron ligt.

Valt de verbinding weg, dan blijft het pollen gewoon doorgaan; de stream
probeert het opnieuw met een oplopende wachttijd. Gebaseerd op stream.py van
V-P2000 door BigDaddy-NL (MIT).
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import aiohttp
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .api import HEADERS, alert_time, stream_alert

_LOGGER = logging.getLogger(__name__)

STREAM_URL = "https://p2000.v-service.nl/api/meldingen/stroom"
# De server stuurt elke 25 s een ping; zonder iets na een minuut is de
# verbinding dood, ook als TCP dat nog niet weet.
READ_TIMEOUT = 60
MAX_EVENT_BYTES = 256 * 1024
MAX_RECONNECT_DELAY = 60
BUFFER_AGE = timedelta(hours=2)
BUFFER_SIZE = 500
# De server stuurt elke melding eerst kaal (alleen de pagertekst) en een paar
# seconden later nog eens, aangevuld met leesbare tekst, regio en adres. De
# kale versie wachten we zo lang af, anders springt de sensor twee keer om.
ENRICH_WAIT = 15


class P2000Stream:
    """Keep one connection to the V-P2000 stream and a buffer of its alerts."""

    def __init__(self, hass: HomeAssistant, session: aiohttp.ClientSession) -> None:
        self.hass = hass
        self._session = session
        self._alerts: dict[str, dict] = {}  # id -> alert, oudste eerst
        self._snapshot: tuple[dict, ...] = ()
        self._waiting: dict[str, tuple[dict, CALLBACK_TYPE]] = {}
        self._listeners: list[Callable[[], None]] = []
        self._task: asyncio.Task | None = None
        self.connected = False
        self.failures = 0
        self.last_error: str | None = None
        self.last_message: datetime | None = None

    @callback
    def start(self) -> None:
        self._task = self.hass.async_create_background_task(
            self._run(), "P2000 live stream"
        )

    @callback
    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        for _alert, cancel in self._waiting.values():
            cancel()
        self._waiting.clear()
        self.connected = False

    @callback
    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def alerts(self) -> tuple[dict, ...]:
        """The buffered alerts, newest first."""
        return self._snapshot

    def status(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "failures": self.failures,
            "last_error": self.last_error,
            "last_message": self.last_message.isoformat() if self.last_message else None,
            "buffered": len(self._alerts),
        }

    async def _run(self) -> None:
        delay = 2.0
        while True:
            try:
                async with self._session.get(
                    STREAM_URL,
                    timeout=aiohttp.ClientTimeout(
                        total=None, connect=15, sock_read=READ_TIMEOUT
                    ),
                    headers={**HEADERS, "Accept": "text/event-stream"},
                    allow_redirects=False,
                ) as response:
                    if response.status != 200 or not response.headers.get(
                        "content-type", ""
                    ).startswith("text/event-stream"):
                        raise aiohttp.ClientError(f"HTTP-status {response.status}")
                    if self.failures:
                        _LOGGER.info("P2000 live stream hersteld")
                    self.failures = 0
                    self.last_error = None
                    delay = 2.0
                    self._set_connected(True)
                    await self._read(response)
                raise aiohttp.ClientError("verbinding gesloten")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - de lus mag nooit stoppen
                self.failures += 1
                self.last_error = str(exc) or type(exc).__name__
                if self.failures == 1:
                    _LOGGER.warning(
                        "P2000 live stream niet bereikbaar: %s; de andere bronnen "
                        "gaan gewoon door",
                        self.last_error,
                    )
            self._set_connected(False)
            await asyncio.sleep(delay)
            delay = min(delay * 2, MAX_RECONNECT_DELAY)

    async def _read(self, response: aiohttp.ClientResponse) -> None:
        event, data, size = "message", [], 0
        async for raw in response.content:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if not line:
                if data:
                    self.handle_event(event, "\n".join(data))
                event, data, size = "message", [], 0
            elif line.startswith(":"):
                continue  # ping
            elif line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                size += len(line)
                if size > MAX_EVENT_BYTES:
                    raise ValueError("bericht te groot")
                data.append(line[5:].strip())

    @callback
    def _set_connected(self, connected: bool) -> None:
        if connected != self.connected:
            self.connected = connected
            self._notify()

    @callback
    def handle_event(self, event: str, data: str) -> None:
        """Take one SSE event; only melding and melding_oud carry alerts."""
        if event not in ("melding", "melding_oud"):
            return
        try:
            message = json.loads(data)
        except ValueError:
            return
        if not isinstance(message, dict) or not message.get("id"):
            return
        try:
            alert = stream_alert(message, late=event == "melding_oud")
        except Exception:  # noqa: BLE001 - één raar bericht, niet de stream
            _LOGGER.debug("P2000 live stream: bericht overgeslagen: %s", data[:200])
            return

        self.last_message = dt_util.utcnow()
        waiting = self._waiting.pop(alert["id"], None)
        if waiting is not None:
            waiting[1]()  # de aanvulling is er: die gaat meteen door
        elif (
            event == "melding"
            and alert["id"] not in self._alerts
            and not message.get("leesbaar")
            and not message.get("regio")
        ):
            self._waiting[alert["id"]] = (
                alert,
                # Een @callback, geen lambda: anders draait HA hem in een
                # executor-thread en schrijven de entiteiten buiten de loop.
                async_call_later(
                    self.hass, ENRICH_WAIT, functools.partial(self._release, alert["id"])
                ),
            )
            return
        self._store(alert)

    @callback
    def _release(self, alert_id: str, _now: datetime | None = None) -> None:
        """No enriched version came: the bare alert goes through after all."""
        waiting = self._waiting.pop(alert_id, None)
        if waiting is not None:
            self._store(waiting[0])

    @callback
    def _store(self, alert: dict) -> None:
        previous = self._alerts.get(alert["id"])
        if previous is not None and not previous.get("laat"):
            # Een aangevulde melding (bijv. later een adres) is niet te laat.
            alert.pop("laat", None)
        self._alerts[alert["id"]] = alert
        self._prune()
        self._snapshot = tuple(reversed(self._alerts.values()))
        self._notify()

    def _prune(self) -> None:
        cutoff = dt_util.now() - BUFFER_AGE
        for alert_id in list(self._alerts):
            timestamp = alert_time(self._alerts[alert_id])
            if len(self._alerts) > BUFFER_SIZE or (
                timestamp is not None and timestamp < cutoff
            ):
                del self._alerts[alert_id]
            else:
                break

    @callback
    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()
