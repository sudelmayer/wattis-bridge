"""Config and options flow for WattIs Bridge."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_CLIMATE_MAX,
    CONF_CLIMATE_MIN,
    CONF_CF_ID,
    CONF_CF_SECRET,
    CONF_CONNECTION,
    CONF_CONTROLS,
    CONF_HOST,
    CONF_INTERVALS,
    CONF_MIN_INTERVAL,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_PREFIX,
    CONF_PROTOCOL,
    CONF_SENSORS,
    CONF_SITE_ID,
    CONF_TLS,
    CONF_TTL,
    CONF_USERNAME,
    CONF_WS_PATH,
    CONNECTION_LOCAL,
    CONNECTION_REMOTE,
    CONTROL_DOMAINS,
    DEFAULT_CLIMATE_MAX,
    DEFAULT_CLIMATE_MIN,
    DEFAULT_MIN_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_PREFIX,
    DEFAULT_TTL,
    DEFAULT_WS_PATH,
    DOMAIN,
    PROTOCOL_TCP,
    PROTOCOL_WS,
    SENSOR_DOMAINS,
)
from .logic import PREFIX_RE, SITE_ID_RE, cloudflare_headers
from .transport import async_test_connection


def _number(min_: float, max_: float, step: float, unit: str) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=min_,
            max=max_,
            step=step,
            mode=selector.NumberSelectorMode.BOX,
            unit_of_measurement=unit,
        )
    )


def _options_schema(defaults: Mapping[str, Any]) -> dict[Any, Any]:
    """Schema fields shared by setup and options flow."""
    return {
        vol.Optional(
            CONF_SENSORS, default=list(defaults.get(CONF_SENSORS, []))
        ): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=SENSOR_DOMAINS, multiple=True)
        ),
        vol.Optional(
            CONF_CONTROLS, default=list(defaults.get(CONF_CONTROLS, []))
        ): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=CONTROL_DOMAINS, multiple=True)
        ),
        vol.Required(
            CONF_TTL, default=defaults.get(CONF_TTL, DEFAULT_TTL)
        ): _number(5, 3600, 1, "s"),
        vol.Required(
            CONF_MIN_INTERVAL,
            default=defaults.get(CONF_MIN_INTERVAL, DEFAULT_MIN_INTERVAL),
        ): _number(0, 3600, 1, "s"),
        vol.Required(
            CONF_CLIMATE_MIN, default=defaults.get(CONF_CLIMATE_MIN, DEFAULT_CLIMATE_MIN)
        ): _number(5, 35, 0.5, "°C"),
        vol.Required(
            CONF_CLIMATE_MAX, default=defaults.get(CONF_CLIMATE_MAX, DEFAULT_CLIMATE_MAX)
        ): _number(5, 35, 0.5, "°C"),
    }


def _normalize(options: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(options)
    result[CONF_TTL] = int(result[CONF_TTL])
    result[CONF_MIN_INTERVAL] = int(result[CONF_MIN_INTERVAL])
    return result


def _remote_schema(defaults: Mapping[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
            vol.Required(CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)): (
                selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=selector.NumberSelectorMode.BOX
                    )
                )
            ),
            vol.Required(CONF_TLS, default=defaults.get(CONF_TLS, False)): bool,
            vol.Required(
                CONF_PROTOCOL, default=defaults.get(CONF_PROTOCOL, PROTOCOL_TCP)
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[PROTOCOL_TCP, PROTOCOL_WS],
                    translation_key="protocol",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_WS_PATH, default=defaults.get(CONF_WS_PATH, DEFAULT_WS_PATH)
            ): str,
            vol.Optional(CONF_CF_ID, default=defaults.get(CONF_CF_ID, "")): str,
            vol.Optional(
                CONF_CF_SECRET, default=defaults.get(CONF_CF_SECRET, "")
            ): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
            vol.Optional(
                CONF_USERNAME, default=defaults.get(CONF_USERNAME, "")
            ): str,
            vol.Optional(
                CONF_PASSWORD, default=defaults.get(CONF_PASSWORD, "")
            ): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
        }
    )


def _clean_remote(user_input: Mapping[str, Any]) -> dict[str, Any]:
    return {
        CONF_HOST: user_input[CONF_HOST].strip(),
        CONF_PORT: int(user_input[CONF_PORT]),
        CONF_TLS: bool(user_input[CONF_TLS]),
        CONF_USERNAME: user_input.get(CONF_USERNAME, "").strip(),
        CONF_PASSWORD: user_input.get(CONF_PASSWORD, ""),
        CONF_PROTOCOL: user_input.get(CONF_PROTOCOL, PROTOCOL_TCP),
        CONF_WS_PATH: (user_input.get(CONF_WS_PATH) or DEFAULT_WS_PATH).strip(),
        CONF_CF_ID: user_input.get(CONF_CF_ID, "").strip(),
        CONF_CF_SECRET: user_input.get(CONF_CF_SECRET, "").strip(),
    }


async def _test_remote(hass: Any, conf: Mapping[str, Any]) -> str | None:
    return await async_test_connection(
        hass,
        conf[CONF_HOST],
        conf[CONF_PORT],
        conf[CONF_TLS],
        conf[CONF_USERNAME] or None,
        conf[CONF_PASSWORD] or None,
        websockets=conf[CONF_PROTOCOL] == PROTOCOL_WS,
        ws_path=conf[CONF_WS_PATH],
        headers=cloudflare_headers(conf[CONF_CF_ID], conf[CONF_CF_SECRET]),
    )


class WattisBridgeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Setup: site, connection to the central broker, entity selection."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: Any) -> OptionsFlow:
        return WattisBridgeOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            site_id = user_input[CONF_SITE_ID].strip().lower()
            prefix = user_input[CONF_PREFIX].strip().strip("/")
            if not SITE_ID_RE.match(site_id):
                errors[CONF_SITE_ID] = "invalid_site_id"
            elif not PREFIX_RE.match(prefix):
                errors[CONF_PREFIX] = "invalid_prefix"
            else:
                await self.async_set_unique_id(site_id)
                self._abort_if_unique_id_configured()
                self._data = {
                    CONF_SITE_ID: site_id,
                    CONF_PREFIX: prefix,
                    CONF_CONNECTION: user_input[CONF_CONNECTION],
                }
                if user_input[CONF_CONNECTION] == CONNECTION_REMOTE:
                    return await self.async_step_remote()
                return await self.async_step_entities()

        defaults = user_input or {}
        schema = vol.Schema(
            {
                vol.Required(CONF_SITE_ID, default=defaults.get(CONF_SITE_ID, "")): str,
                vol.Required(
                    CONF_PREFIX, default=defaults.get(CONF_PREFIX, DEFAULT_PREFIX)
                ): str,
                vol.Required(
                    CONF_CONNECTION,
                    default=defaults.get(CONF_CONNECTION, CONNECTION_REMOTE),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[CONNECTION_REMOTE, CONNECTION_LOCAL],
                        translation_key="connection",
                        mode=selector.SelectSelectorMode.LIST,
                    )
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_remote(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            conf = _clean_remote(user_input)
            error = await _test_remote(self.hass, conf)
            if error is None:
                self._data.update(conf)
                return await self.async_step_entities()
            errors["base"] = error
        return self.async_show_form(
            step_id="remote",
            data_schema=_remote_schema(user_input or {}),
            errors=errors,
        )

    async def async_step_entities(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_CLIMATE_MIN] >= user_input[CONF_CLIMATE_MAX]:
                errors["base"] = "climate_range"
            else:
                return self.async_create_entry(
                    title=f"WattIs {self._data[CONF_SITE_ID]}",
                    data=self._data,
                    options=_normalize(user_input),
                )
        return self.async_show_form(
            step_id="entities",
            data_schema=vol.Schema(_options_schema(user_input or {})),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the central broker address or login later."""
        entry = self._get_reconfigure_entry()
        if entry.data.get(CONF_CONNECTION) != CONNECTION_REMOTE:
            return self.async_abort(reason="not_remote")
        errors: dict[str, str] = {}
        if user_input is not None:
            conf = _clean_remote(user_input)
            error = await _test_remote(self.hass, conf)
            if error is None:
                return self.async_update_reload_and_abort(
                    entry, data_updates=conf
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_remote_schema(user_input or entry.data),
            errors=errors,
        )


class WattisBridgeOptionsFlow(OptionsFlow):
    """Change entity selection, limits and per-sensor intervals later."""

    def __init__(self) -> None:
        self._options: dict[str, Any] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_CLIMATE_MIN] >= user_input[CONF_CLIMATE_MAX]:
                errors["base"] = "climate_range"
            else:
                self._options = _normalize(user_input)
                if self._options.get(CONF_SENSORS):
                    return await self.async_step_intervals()
                self._options[CONF_INTERVALS] = {}
                return self.async_create_entry(data=self._options)

        defaults = user_input or self.config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(_options_schema(defaults)),
            errors=errors,
        )

    async def async_step_intervals(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Optional own minimum interval per sensor; empty uses the default."""
        sensors: list[str] = self._options[CONF_SENSORS]
        if user_input is not None:
            self._options[CONF_INTERVALS] = {
                eid: int(user_input[eid]) for eid in sensors if eid in user_input
            }
            return self.async_create_entry(data=self._options)

        current = self.config_entry.options.get(CONF_INTERVALS, {})
        schema: dict[Any, Any] = {}
        for eid in sensors:
            suggested = current.get(eid)
            schema[
                vol.Optional(
                    eid,
                    description={"suggested_value": suggested}
                    if suggested is not None
                    else None,
                )
            ] = _number(0, 3600, 1, "s")
        return self.async_show_form(
            step_id="intervals",
            data_schema=vol.Schema(schema),
            description_placeholders={
                "default": str(int(self._options[CONF_MIN_INTERVAL]))
            },
        )
