from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_ICON, CONF_NAME, UnitOfLength
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    IconSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)

from .api import REGIONS, split_values
from .const import (
    CONF_CAPCODES,
    CONF_DIENSTEN,
    CONF_GEMEENTEN,
    CONF_LIFE,
    CONF_MAP,
    CONF_PRIO1,
    CONF_RADIUS,
    CONF_REGIOS,
    CONF_WOONPLAATSEN,
    DEFAULT_ICON,
    DEFAULT_NAME,
    DOMAIN,
)

_DIENSTEN_OPTIONS = [
    {"value": "1", "label": "Politie"},
    {"value": "2", "label": "Brandweer"},
    {"value": "3", "label": "Ambulance"},
    {"value": "4", "label": "Kustwacht"},
]
_REGIO_OPTIONS = [
    {"value": region_id, "label": label}
    for region_id, (label, _aliases) in REGIONS.items()
]
# Velden met meerdere waarden. Oudere entries bewaarden ze als komma-
# gescheiden tekst; die worden bij het openen van het formulier omgezet.
_LIST_FIELDS = (CONF_GEMEENTEN, CONF_WOONPLAATSEN, CONF_CAPCODES, CONF_REGIOS)


def _schema(defaults: dict) -> vol.Schema:
    def default(key, fallback):
        value = defaults.get(key, fallback)
        return split_values(value) if key in _LIST_FIELDS else value

    multiple_text = TextSelector(TextSelectorConfig(multiple=True))
    return vol.Schema(
        {
            vol.Required(CONF_NAME, default=default(CONF_NAME, DEFAULT_NAME)): TextSelector(),
            vol.Optional(CONF_ICON, default=default(CONF_ICON, DEFAULT_ICON)): IconSelector(),
            vol.Optional(CONF_WOONPLAATSEN, default=default(CONF_WOONPLAATSEN, [])): multiple_text,
            vol.Optional(CONF_GEMEENTEN, default=default(CONF_GEMEENTEN, [])): multiple_text,
            vol.Optional(CONF_REGIOS, default=default(CONF_REGIOS, [])): SelectSelector(
                SelectSelectorConfig(
                    options=_REGIO_OPTIONS,
                    multiple=True,
                    custom_value=True,
                    mode=SelectSelectorMode.DROPDOWN,
                    sort=False,
                )
            ),
            vol.Optional(CONF_RADIUS, default=default(CONF_RADIUS, 0)): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=300,
                    step=0.5,
                    unit_of_measurement=UnitOfLength.KILOMETERS,
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(CONF_DIENSTEN, default=default(CONF_DIENSTEN, [])): SelectSelector(
                SelectSelectorConfig(
                    options=_DIENSTEN_OPTIONS,
                    multiple=True,
                    mode=SelectSelectorMode.LIST,
                )
            ),
            vol.Optional(CONF_CAPCODES, default=default(CONF_CAPCODES, [])): multiple_text,
            vol.Optional(CONF_PRIO1, default=default(CONF_PRIO1, False)): BooleanSelector(),
            vol.Optional(CONF_LIFE, default=default(CONF_LIFE, False)): BooleanSelector(),
            vol.Optional(CONF_MAP, default=default(CONF_MAP, False)): BooleanSelector(),
        }
    )


def _clean(user_input: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """Normalize the lists and check the capcodes."""
    data = dict(user_input)
    for key in _LIST_FIELDS:
        data[key] = split_values(data.get(key))
    errors = {}
    if any(not capcode.isdigit() for capcode in data[CONF_CAPCODES]):
        errors[CONF_CAPCODES] = "invalid_capcode"
    return data, errors


class P2000FlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            data, errors = _clean(user_input)
            if not errors:
                return self.async_create_entry(title=data[CONF_NAME], data=data)

        return self.async_show_form(
            step_id="user",
            data_schema=_schema(user_input or {}),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return P2000OptionsFlow()


class P2000OptionsFlow(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        errors = {}
        if user_input is not None:
            options, errors = _clean(user_input)
            if not errors:
                # Bewust niet `async_create_entry(data=options)`: dan kan de
                # titel niet mee veranderen, en een losse titelwijziging erna
                # zou de update-listener een tweede keer laten herladen. Eén
                # update met titel en opties samen geeft precies één reload.
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    title=options.get(CONF_NAME, self.config_entry.title),
                    options=options,
                )
                return self.async_abort(reason="changes_applied")

        current = user_input or {**self.config_entry.data, **self.config_entry.options}
        return self.async_show_form(
            step_id="init", data_schema=_schema(current), errors=errors
        )
