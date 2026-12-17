"""Config and options flow for WattIs Bridge."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers import device_registry as dr, entity_registry as er, selector

from .const import (
    CONF_CLIMATE_MAX,
    CONF_CLIMATE_MIN,
    CONF_CF_ID,
    CONF_CF_SECRET,
    CONF_CONNECTION,
    CONF_CONTROLS,
    CONF_FORMAT,
    CONF_HEARTBEAT,
    CONF_INFO,
    CONF_HOST,
    CONF_INTERVALS,
    CONF_MIN_INTERVAL,
    CONF_NAMES,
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
    DEFAULT_HEARTBEAT,
    DEFAULT_MIN_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_PREFIX,
    DEFAULT_TTL,
    DEFAULT_WS_PATH,
    DOMAIN,
    FORMAT_FULL,
    FORMAT_HUB,
    PROTOCOL_TCP,
    PROTOCOL_WS,
    SENSOR_DOMAINS,
)
from .const import INFO_FIELDS
from .hub import (
    CONF_MAPPING,
    MEASUREMENTS,
    EntityInfo,
    migrate_options,
    suggest,
    unit_factor,
)
from .logic import NAME_RE, PREFIX_RE, SITE_ID_RE, cloudflare_headers, slugify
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


def _options_schema(defaults: Mapping[str, Any], hub: bool) -> dict[Any, Any]:
    """Schema fields shared by setup and options flow."""
    schema: dict[Any, Any] = {
        vol.Optional(
            CONF_SENSORS, default=list(defaults.get(CONF_SENSORS, []))
        ): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=SENSOR_DOMAINS, multiple=True)
        ),
    }
    if not hub:
        schema[
            vol.Optional(CONF_CONTROLS, default=list(defaults.get(CONF_CONTROLS, [])))
        ] = selector.EntitySelector(
            selector.EntitySelectorConfig(domain=CONTROL_DOMAINS, multiple=True)
        )
        schema[
            vol.Required(CONF_TTL, default=defaults.get(CONF_TTL, DEFAULT_TTL))
        ] = _number(5, 3600, 1, "s")
    schema[
        vol.Required(
            CONF_MIN_INTERVAL,
            default=defaults.get(CONF_MIN_INTERVAL, DEFAULT_MIN_INTERVAL),
        )
    ] = _number(0, 3600, 1, "s")
    if hub:
        schema[
            vol.Required(
                CONF_HEARTBEAT, default=defaults.get(CONF_HEARTBEAT, DEFAULT_HEARTBEAT)
            )
        ] = _number(0, 86400, 1, "s")
    else:
        schema[
            vol.Required(
                CONF_CLIMATE_MIN,
                default=defaults.get(CONF_CLIMATE_MIN, DEFAULT_CLIMATE_MIN),
            )
        ] = _number(5, 35, 0.5, "°C")
        schema[
            vol.Required(
                CONF_CLIMATE_MAX,
                default=defaults.get(CONF_CLIMATE_MAX, DEFAULT_CLIMATE_MAX),
            )
        ] = _number(5, 35, 0.5, "°C")
    return schema


def _info_schema(current: Mapping[str, Any]) -> vol.Schema:
    """Optional static site data; empty fields are not sent."""
    schema: dict[Any, Any] = {}
    for key, (_name, unit) in INFO_FIELDS.items():
        value = current.get(key)
        schema[
            vol.Optional(
                key,
                description={"suggested_value": value} if value is not None else None,
            )
        ] = _number(0, 1000000, 0.1, unit)
    return vol.Schema(schema)


def _clean_info(user_input: Mapping[str, Any]) -> dict[str, float]:
    return {k: float(v) for k, v in user_input.items() if k in INFO_FIELDS and v is not None}


def _climate_error(options: Mapping[str, Any]) -> bool:
    return (
        CONF_CLIMATE_MIN in options
        and CONF_CLIMATE_MAX in options
        and options[CONF_CLIMATE_MIN] >= options[CONF_CLIMATE_MAX]
    )


def _names_schema(sensors: list[str], current: Mapping[str, str]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                eid, default=current.get(eid) or slugify(eid.split(".", 1)[1])
            ): str
            for eid in sensors
        }
    )


def _names_error(names: Mapping[str, str]) -> str | None:
    values = [v.strip() for v in names.values()]
    if not all(NAME_RE.match(v) for v in values):
        return "invalid_name"
    if len(set(values)) != len(values):
        return "duplicate_name"
    return None


MAPPING_DOMAINS = ["sensor", "input_number", "number"]


def collect_entities(hass: Any) -> list[EntityInfo]:
    """Numeric sensors with what the suggestion logic looks at."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    result = []
    for state in hass.states.async_all(MAPPING_DOMAINS):
        try:
            value: float | None = float(state.state)
        except ValueError:
            value = None
        if state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            value = 0.0  # e.g. an inverter at night: still a candidate
        entry = ent_reg.async_get(state.entity_id)
        device = dev_reg.async_get(entry.device_id) if entry and entry.device_id else None
        device_text = " ".join(
            str(part)
            for part in (
                device and (device.name_by_user or device.name),
                device and device.manufacturer,
                device and device.model,
            )
            if part
        )
        result.append(
            EntityInfo(
                entity_id=state.entity_id,
                name=str(state.attributes.get("friendly_name") or ""),
                unit=state.attributes.get("unit_of_measurement"),
                device_class=state.attributes.get("device_class"),
                state_class=state.attributes.get("state_class"),
                value=value,
                platform=entry.platform if entry else "",
                device=device_text,
                device_id=entry.device_id if entry else None,
            )
        )
    return result


def _mapping_schema(current: Mapping[str, list[str]]) -> dict[Any, Any]:
    """One entity field per hub measurement, prefilled with current or suggested."""
    schema: dict[Any, Any] = {}
    for m in MEASUREMENTS:
        value = list(current.get(m.name) or [])
        schema[
            vol.Optional(
                m.name, description={"suggested_value": value} if value else None
            )
        ] = selector.EntitySelector(
            selector.EntitySelectorConfig(domain=MAPPING_DOMAINS, multiple=True)
        )
    return schema


def _clean_mapping(user_input: Mapping[str, Any]) -> dict[str, list[str]]:
    """All measurements, an empty list where nothing was chosen (no new suggestion)."""
    return {m.name: list(user_input.get(m.name) or []) for m in MEASUREMENTS}


def _mapping_error(hass: Any, mapping: Mapping[str, list[str]]) -> tuple[str | None, str]:
    """(error key, entity) for a missing required value or a unit that does not fit."""
    for m in MEASUREMENTS:
        if m.required and not mapping.get(m.name):
            return "measurement_required", m.name
        for eid in mapping.get(m.name, []):
            state = hass.states.get(eid)
            unit = state.attributes.get("unit_of_measurement") if state else None
            if unit_factor(m.kind, unit) is None:
                return "wrong_unit", f"{eid} ({unit}) -> {m.name} ({m.unit})"
    return None, ""


def _with_suggestions(hass: Any, current: Mapping[str, list[str]]) -> dict[str, list[str]]:
    """Fill measurements never decided on (key missing) with suggestions."""
    result = {k: list(v) for k, v in current.items()}
    missing = [m.name for m in MEASUREMENTS if m.name not in result]
    if missing:
        proposals = suggest(collect_entities(hass))
        for name in missing:
            result[name] = proposals.get(name, [])
    return result


def _normalize(options: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(options)
    for key in (CONF_TTL, CONF_MIN_INTERVAL, CONF_HEARTBEAT):
        if key in result:
            result[key] = int(result[key])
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
            # Secrets never get a default: the form would send them to the browser
            vol.Optional(CONF_CF_SECRET): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
            vol.Optional(
                CONF_USERNAME, default=defaults.get(CONF_USERNAME, "")
            ): str,
            vol.Optional(CONF_PASSWORD): selector.TextSelector(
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


SECRET_KEYS = (CONF_PASSWORD, CONF_CF_SECRET)


def _keep_secrets(conf: dict[str, Any], known: dict[str, str]) -> None:
    """Fill empty secret fields from known values, then remember the result.

    The form shows secrets empty, so an empty field means "unchanged":
    the last attempt in this flow, or the stored entry on reconfigure.
    """
    for key in SECRET_KEYS:
        if not conf.get(key) and known.get(key):
            conf[key] = known[key]
        known[key] = conf.get(key, "")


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

    VERSION = 2

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._secrets: dict[str, str] = {}
        self._options: dict[str, Any] = {}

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
                    CONF_FORMAT: user_input[CONF_FORMAT],
                }
                if user_input[CONF_CONNECTION] == CONNECTION_REMOTE:
                    return await self.async_step_remote()
                return await self._after_connection()

        defaults = user_input or {}
        schema = vol.Schema(
            {
                vol.Required(CONF_SITE_ID, default=defaults.get(CONF_SITE_ID, "")): str,
                vol.Required(
                    CONF_PREFIX, default=defaults.get(CONF_PREFIX, DEFAULT_PREFIX)
                ): str,
                vol.Required(
                    CONF_FORMAT, default=defaults.get(CONF_FORMAT, FORMAT_HUB)
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[FORMAT_HUB, FORMAT_FULL],
                        translation_key="topic_format",
                        mode=selector.SelectSelectorMode.LIST,
                    )
                ),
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
            _keep_secrets(conf, self._secrets)
            error = await _test_remote(self.hass, conf)
            if error is None:
                self._data.update(conf)
                return await self._after_connection()
            errors["base"] = error
        return self.async_show_form(
            step_id="remote",
            data_schema=_remote_schema(user_input or {}),
            errors=errors,
        )

    async def _after_connection(self) -> ConfigFlowResult:
        if self._data[CONF_FORMAT] == FORMAT_HUB:
            return await self.async_step_measurements()
        return await self.async_step_entities()

    async def async_step_measurements(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Hub format: one field per measurement, prefilled with suggestions."""
        errors: dict[str, str] = {}
        placeholders = {"detail": ""}
        if user_input is not None:
            mapping = _clean_mapping(user_input)
            error, detail = _mapping_error(self.hass, mapping)
            if error is None:
                self._options = {
                    CONF_MAPPING: mapping,
                    CONF_SENSORS: [],
                    CONF_NAMES: {},
                    CONF_HEARTBEAT: DEFAULT_HEARTBEAT,
                }
                return await self.async_step_info()
            errors["base"] = error
            placeholders["detail"] = detail
            current = mapping
        else:
            current = _with_suggestions(self.hass, {})
        return self.async_show_form(
            step_id="measurements",
            data_schema=vol.Schema(_mapping_schema(current)),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_entities(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        hub = self._data[CONF_FORMAT] == FORMAT_HUB
        if user_input is not None:
            if _climate_error(user_input):
                errors["base"] = "climate_range"
            else:
                self._options = _normalize(user_input)
                if self._options.get(CONF_SENSORS):
                    return await self.async_step_names()
                return await self._after_names()
        return self.async_show_form(
            step_id="entities",
            data_schema=vol.Schema(_options_schema(user_input or {}, hub)),
            errors=errors,
        )

    async def async_step_names(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Name of each sensor as it appears in the topic."""
        sensors: list[str] = self._options[CONF_SENSORS]
        errors: dict[str, str] = {}
        if user_input is not None:
            error = _names_error(user_input)
            if error is None:
                self._options[CONF_NAMES] = {
                    eid: user_input[eid].strip() for eid in sensors
                }
                return await self._after_names()
            errors["base"] = error
        return self.async_show_form(
            step_id="names",
            data_schema=_names_schema(sensors, user_input or {}),
            errors=errors,
        )

    async def _after_names(self) -> ConfigFlowResult:
        if self._data[CONF_FORMAT] == FORMAT_HUB:
            return await self.async_step_info()
        return self._create()

    async def async_step_info(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Static site data (area, persons, PV size, storage) for the hub."""
        if user_input is not None:
            self._options[CONF_INFO] = _clean_info(user_input)
            return self._create()
        return self.async_show_form(step_id="info", data_schema=_info_schema({}))

    @callback
    def _create(self) -> ConfigFlowResult:
        return self.async_create_entry(
            title=f"WattIs {self._data[CONF_SITE_ID]}",
            data=self._data,
            options=self._options,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the central broker address or login later."""
        entry = self._get_reconfigure_entry()
        if entry.data.get(CONF_CONNECTION) != CONNECTION_REMOTE:
            return self.async_abort(reason="not_remote")
        errors: dict[str, str] = {}
        if not self._secrets:
            self._secrets = {key: entry.data.get(key, "") for key in SECRET_KEYS}
        if user_input is not None:
            conf = _clean_remote(user_input)
            _keep_secrets(conf, self._secrets)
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
    """Change entity selection, names, limits and per-sensor intervals later."""

    def __init__(self) -> None:
        self._options: dict[str, Any] = {}

    @property
    def _hub(self) -> bool:
        return self.config_entry.data.get(CONF_FORMAT, FORMAT_FULL) == FORMAT_HUB

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._hub:
            return await self.async_step_measurements()
        errors: dict[str, str] = {}
        if user_input is not None:
            if _climate_error(user_input):
                errors["base"] = "climate_range"
            else:
                self._options = _normalize(user_input)
                if self._options.get(CONF_SENSORS):
                    return await self.async_step_names()
                self._options[CONF_NAMES] = {}
                self._options[CONF_INTERVALS] = {}
                if self._hub:
                    return await self.async_step_info()
                return self.async_create_entry(data=self._options)

        defaults = user_input or self.config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(_options_schema(defaults, self._hub)),
            errors=errors,
        )

    async def async_step_measurements(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Hub format: measurements, extra sensors and heartbeat."""
        stored = migrate_options(self.config_entry.options)
        errors: dict[str, str] = {}
        placeholders = {"detail": ""}
        if user_input is not None:
            mapping = _clean_mapping(user_input)
            error, detail = _mapping_error(self.hass, mapping)
            if error is None:
                self._options = {
                    **stored,
                    CONF_MAPPING: mapping,
                    CONF_SENSORS: list(user_input.get(CONF_SENSORS) or []),
                    CONF_HEARTBEAT: int(user_input[CONF_HEARTBEAT]),
                }
                if self._options[CONF_SENSORS]:
                    return await self.async_step_names()
                self._options[CONF_NAMES] = {}
                self._options[CONF_INTERVALS] = {}
                return await self.async_step_info()
            errors["base"] = error
            placeholders["detail"] = detail
            current = mapping
            defaults: Mapping[str, Any] = user_input
        else:
            current = _with_suggestions(self.hass, stored.get(CONF_MAPPING) or {})
            defaults = stored
        schema = _mapping_schema(current)
        schema[
            vol.Optional(CONF_SENSORS, default=list(defaults.get(CONF_SENSORS) or []))
        ] = selector.EntitySelector(
            selector.EntitySelectorConfig(domain=SENSOR_DOMAINS, multiple=True)
        )
        schema[
            vol.Required(
                CONF_HEARTBEAT, default=defaults.get(CONF_HEARTBEAT, DEFAULT_HEARTBEAT)
            )
        ] = _number(0, 86400, 1, "s")
        return self.async_show_form(
            step_id="measurements",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_names(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        sensors: list[str] = self._options[CONF_SENSORS]
        errors: dict[str, str] = {}
        if user_input is not None:
            error = _names_error(user_input)
            taken = {k for k, v in (self._options.get(CONF_MAPPING) or {}).items() if v}
            if error is None and taken & {v.strip() for v in user_input.values()}:
                error = "duplicate_name"
            if error is None:
                self._options[CONF_NAMES] = {
                    eid: user_input[eid].strip() for eid in sensors
                }
                if self._hub:
                    return await self.async_step_info()
                return await self.async_step_intervals()
            errors["base"] = error
        current = user_input or self.config_entry.options.get(CONF_NAMES, {})
        return self.async_show_form(
            step_id="names",
            data_schema=_names_schema(sensors, current),
            errors=errors,
        )

    async def async_step_info(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Static site data for the hub."""
        if user_input is not None:
            self._options[CONF_INFO] = _clean_info(user_input)
            return self.async_create_entry(data=self._options)
        return self.async_show_form(
            step_id="info",
            data_schema=_info_schema(self.config_entry.options.get(CONF_INFO, {})),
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
