"""WattIs Bridge: publish selected sensors and accept whitelisted commands via MQTT."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from functools import partial
import json
import logging
import math
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)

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
    CONNECTION_REMOTE,
    DEFAULT_CLIMATE_MAX,
    DEFAULT_CLIMATE_MIN,
    DEFAULT_HEARTBEAT,
    INFO_FIELDS,
    DEFAULT_MIN_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_PREFIX,
    DEFAULT_TTL,
    DEFAULT_WS_PATH,
    FORMAT_FULL,
    FORMAT_HUB,
    PROTOCOL_WS,
)
from .hub import BY_NAME, CONF_MAPPING, ENERGY, CounterGuard, combine, migrate_options
from .logic import (
    CommandError,
    build_alias_map,
    cloudflare_headers,
    iso_utc,
    parse_command,
    resolve_command,
)
from .transport import LocalTransport, RemoteTransport, Transport

_LOGGER = logging.getLogger(__name__)

type WattisConfigEntry = ConfigEntry[WattisBridge]

_UNUSABLE = (STATE_UNKNOWN, STATE_UNAVAILABLE)


@dataclass(frozen=True)
class HubItem:
    """One topic in hub format: a measurement from one or more sources."""

    sources: tuple[str, ...]
    kind: str | None  # power / energy: summed and converted; None: sent as is
    interval: float


def _build_transport(hass: HomeAssistant, entry: ConfigEntry) -> Transport:
    """Pick the transport configured for this entry."""
    data = entry.data
    if data.get(CONF_CONNECTION) == CONNECTION_REMOTE:
        return RemoteTransport(
            hass,
            client_id=f"wattis-{data[CONF_SITE_ID]}",
            host=data[CONF_HOST],
            port=int(data.get(CONF_PORT, DEFAULT_PORT)),
            tls=bool(data.get(CONF_TLS, False)),
            username=data.get(CONF_USERNAME),
            password=data.get(CONF_PASSWORD),
            websockets=data.get(CONF_PROTOCOL) == PROTOCOL_WS,
            ws_path=data.get(CONF_WS_PATH, DEFAULT_WS_PATH),
            headers=cloudflare_headers(data.get(CONF_CF_ID), data.get(CONF_CF_SECRET)),
        )
    return LocalTransport(hass)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """1 -> 2: hub sensors named like a hub measurement move into the mapping."""
    if entry.version == 1:
        options = dict(entry.options)
        if entry.data.get(CONF_FORMAT, FORMAT_FULL) == FORMAT_HUB:
            options = migrate_options(options)
        hass.config_entries.async_update_entry(entry, options=options, version=2)
        _LOGGER.info("Migrated WattIs Bridge entry %s to version 2", entry.title)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: WattisConfigEntry) -> bool:
    """Set up the bridge from a config entry."""
    bridge = WattisBridge(hass, entry, _build_transport(hass, entry))
    await bridge.async_start()
    entry.runtime_data = bridge
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: WattisConfigEntry) -> bool:
    """Unload the config entry."""
    await entry.runtime_data.async_stop()
    return True


async def _async_reload(hass: HomeAssistant, entry: WattisConfigEntry) -> None:
    """Reload after options changed."""
    await hass.config_entries.async_reload(entry.entry_id)


class WattisBridge:
    """Publishes sensor values and handles commands for whitelisted entities."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, transport: Transport
    ) -> None:
        conf: dict[str, Any] = {**entry.data, **entry.options}
        self.hass = hass
        self.transport = transport
        site_id: str = entry.data[CONF_SITE_ID]
        prefix: str = entry.data.get(CONF_PREFIX, DEFAULT_PREFIX)
        self.base = f"{prefix}/{site_id}"

        # Hub format: measurements only, flat topics, no control channel
        self.hub = conf.get(CONF_FORMAT, FORMAT_FULL) == FORMAT_HUB
        if self.hub:
            conf = migrate_options(conf)  # also reads entries not yet migrated
        self.sensors = build_alias_map(conf.get(CONF_SENSORS, []), conf.get(CONF_NAMES))
        self.controls = (
            {} if self.hub else build_alias_map(conf.get(CONF_CONTROLS, []))
        )
        self.heartbeat = float(conf.get(CONF_HEARTBEAT, DEFAULT_HEARTBEAT))
        self._sensor_alias = {eid: alias for alias, eid in self.sensors.items()}
        self._control_alias = {eid: alias for alias, eid in self.controls.items()}

        self.ttl = float(conf.get(CONF_TTL, DEFAULT_TTL))
        self.min_interval = float(conf.get(CONF_MIN_INTERVAL, DEFAULT_MIN_INTERVAL))
        self._intervals: dict[str, float] = {
            eid: float(value)
            for eid, value in (conf.get(CONF_INTERVALS) or {}).items()
            if eid in self._sensor_alias
        }

        # Hub format: topic name -> sources; mapped measurements are summed,
        # converted to the hub unit and sent at the hub's cadence
        self.items: dict[str, HubItem] = {}
        self.info: dict[str, tuple[float, str]] = {}
        if self.hub:
            for name, sources in (conf.get(CONF_MAPPING) or {}).items():
                if name in BY_NAME and sources:
                    measurement = BY_NAME[name]
                    self.items[name] = HubItem(
                        tuple(dict.fromkeys(sources)),
                        measurement.kind,
                        float(measurement.interval),
                    )
            for alias, eid in self.sensors.items():
                if alias not in self.items:
                    self.items[alias] = HubItem((eid,), None, self.interval_for(eid))
            # Static site data; a sensor with the same name wins
            for key, value in (conf.get(CONF_INFO) or {}).items():
                if key in INFO_FIELDS and value is not None:
                    name, unit = INFO_FIELDS[key]
                    if name not in self.items:
                        self.info[name] = (float(value), unit)
            self._sensor_alias = {}
        self._items_of: dict[str, list[str]] = {}
        for name, item in self.items.items():
            for eid in item.sources:
                self._items_of.setdefault(eid, []).append(name)
        self.climate_min = float(conf.get(CONF_CLIMATE_MIN, DEFAULT_CLIMATE_MIN))
        self.climate_max = float(conf.get(CONF_CLIMATE_MAX, DEFAULT_CLIMATE_MAX))

        self._last: dict[str, float] = {}
        self._guard = CounterGuard()
        self._pending: dict[str, CALLBACK_TYPE] = {}
        self._unsub_cmd: CALLBACK_TYPE | None = None
        self._unsub_state: CALLBACK_TYPE | None = None
        self._unsub_heartbeat: CALLBACK_TYPE | None = None

    def interval_for(self, entity_id: str) -> float:
        """Minimum seconds between two publishes of this sensor."""
        return self._intervals.get(entity_id, self.min_interval)

    async def async_start(self) -> None:
        """Connect, subscribe to commands and state changes, publish current values."""
        if not self.hub:
            self.transport.will(
                f"{self.base}/status",
                json.dumps({"online": False, "ts": int(time.time())}),
            )
        self.transport.on_connected = self._publish_all
        await self.transport.async_start()

        if not self.hub:
            self._unsub_cmd = await self.transport.async_subscribe(
                f"{self.base}/cmd/+", self._handle_command, 1
            )
        tracked = [*self._sensor_alias, *self._items_of, *self._control_alias]
        if tracked:
            self._unsub_state = async_track_state_change_event(
                self.hass, tracked, self._handle_state_event
            )
        if self.hub and self.heartbeat > 0 and (self.items or self.info):
            self._unsub_heartbeat = async_track_time_interval(
                self.hass, self._handle_heartbeat, timedelta(seconds=self.heartbeat)
            )
        # A remote transport announces itself once the connection is up
        if not isinstance(self.transport, RemoteTransport):
            await self._publish_all()

    async def async_stop(self) -> None:
        """Cancel subscriptions and pending timers, go offline cleanly."""
        for cancel in self._pending.values():
            cancel()
        self._pending.clear()
        for attr in ("_unsub_state", "_unsub_cmd", "_unsub_heartbeat"):
            unsub = getattr(self, attr)
            if unsub:
                unsub()
                setattr(self, attr, None)
        if not self.hub:
            await self._publish(
                f"{self.base}/status", {"online": False, "ts": int(time.time())}, True
            )
        self.transport.async_stop()

    @callback
    def _handle_heartbeat(self, _now: Any) -> None:
        """Resend all sensor values so quiet sensors stay visible at the hub."""
        for name in self.items:
            self.hass.async_create_task(self._publish_item(name))
        if self.info:
            self.hass.async_create_task(self._publish_info())

    async def _publish_all(self) -> None:
        """Status, descriptions and current values (start and every reconnect)."""
        if self.hub:
            for name in self.items:
                await self._publish_item(name)
            await self._publish_info()
            return
        await self._publish(
            f"{self.base}/status", {"online": True, "ts": int(time.time())}, True
        )
        for entity_id in self._sensor_alias:
            await self._publish_meta(entity_id, self._sensor_alias[entity_id])
            await self._publish_sensor(entity_id)
        for entity_id in self._control_alias:
            await self._publish_meta(entity_id, self._control_alias[entity_id])
            await self._publish_control_state(entity_id)

    # --- outgoing -----------------------------------------------------

    async def _publish(self, topic: str, payload: dict[str, Any], retain: bool) -> None:
        await self.transport.async_publish(topic, json.dumps(payload), 1, retain)

    @callback
    def _handle_state_event(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        if entity_id in self._items_of:
            for name in self._items_of[entity_id]:
                self._queue_item(name)
        elif entity_id in self._sensor_alias:
            self._queue_sensor(entity_id)
        elif entity_id in self._control_alias:
            self.hass.async_create_task(self._publish_control_state(entity_id))

    @callback
    def _queue_sensor(self, entity_id: str) -> None:
        """Publish now, or once the minimum interval has passed."""
        wait = self.interval_for(entity_id) - (
            time.monotonic() - self._last.get(entity_id, -math.inf)
        )
        if wait <= 0:
            self.hass.async_create_task(self._publish_sensor(entity_id))
        elif entity_id not in self._pending:
            self._pending[entity_id] = async_call_later(
                self.hass, wait, partial(self._flush_sensor, entity_id)
            )

    @callback
    def _flush_sensor(self, entity_id: str, _now: Any) -> None:
        self._pending.pop(entity_id, None)
        self.hass.async_create_task(self._publish_sensor(entity_id))

    @callback
    def _queue_item(self, name: str) -> None:
        """Hub format: publish now, or once the measurement's cadence allows."""
        key = f"item:{name}"
        wait = self.items[name].interval - (
            time.monotonic() - self._last.get(key, -math.inf)
        )
        if wait <= 0:
            self.hass.async_create_task(self._publish_item(name))
        elif key not in self._pending:
            self._pending[key] = async_call_later(
                self.hass, wait, partial(self._flush_item, name)
            )

    @callback
    def _flush_item(self, name: str, _now: Any) -> None:
        self._pending.pop(f"item:{name}", None)
        self.hass.async_create_task(self._publish_item(name))

    def item_value(self, name: str) -> tuple[float, str, float] | None:
        """(value, unit, timestamp) of a hub topic, or None if not sendable."""
        item = self.items[name]
        states = [self.hass.states.get(eid) for eid in item.sources]
        readings: list[tuple[float | None, str | None]] = []
        stamps: list[float] = []
        for state in states:
            value: float | None = None
            if state is not None and state.state not in _UNUSABLE:
                try:
                    value = float(state.state)
                except ValueError:
                    value = None
            if value is not None and not math.isfinite(value):
                value = None
            unit = state.attributes.get("unit_of_measurement") if state else None
            readings.append((value, unit))
            if value is not None and state is not None:
                stamps.append(state.last_updated.timestamp())
        if item.kind is None:
            value, unit = readings[0]
            if value is None:
                return None
            return value, unit or "", stamps[0]
        total = combine(item.kind, readings)
        if total is None:
            return None
        return total, BY_NAME[name].unit, max(stamps)

    async def _publish_item(self, name: str) -> None:
        result = self.item_value(name)
        if result is None:
            return
        value, unit, ts = result
        if self.items[name].kind == ENERGY and not self._counter_ok(name, value):
            return
        self._last[f"item:{name}"] = time.monotonic()
        await self._publish(
            f"{self.base}/{name}",
            {"ts": iso_utc(ts), "value": value, "unit": unit},
            retain=False,
        )

    def _counter_ok(self, name: str, value: float) -> bool:
        """Meter readings only go up; hold back zeros and drops (see CounterGuard)."""
        verdict = self._guard.check(name, value, time.time())
        last = self._guard.last.get(name)
        if verdict == "zero":
            _LOGGER.debug("%s: reading %s not sent (zero or less)", name, value)
        elif verdict == "drop":
            _LOGGER.warning(
                "%s: reading fell from %s to %s, not sent until it is back", name, last, value
            )
        elif verdict == "held":
            _LOGGER.debug("%s: reading %s still below %s, not sent", name, value, last)
        elif verdict == "reset":
            _LOGGER.warning(
                "%s: reading stayed below the last one for hours, %s is the new baseline",
                name,
                value,
            )
        return verdict in ("ok", "reset")

    async def _publish_meta(self, entity_id: str, alias: str) -> None:
        """Retained description so a central instance can build entities."""
        state = self.hass.states.get(entity_id)
        attrs = state.attributes if state else {}
        domain = entity_id.split(".", 1)[0]
        payload = {
            "domain": domain,
            "kind": "sensor" if entity_id in self._sensor_alias else "control",
            "name": attrs.get("friendly_name", alias),
            "unit": attrs.get("unit_of_measurement"),
            "device_class": attrs.get("device_class"),
            "state_class": attrs.get("state_class"),
        }
        await self._publish(f"{self.base}/meta/{alias}", payload, True)

    async def _publish_info(self) -> None:
        """Static site data from the setup, sent like a measurement."""
        ts = iso_utc(time.time())
        for name, (value, unit) in self.info.items():
            await self._publish(
                f"{self.base}/{name}",
                {"ts": ts, "value": value, "unit": unit},
                retain=False,
            )

    async def _publish_sensor(self, entity_id: str) -> None:
        state = self.hass.states.get(entity_id)
        if state is None or state.state in _UNUSABLE:
            return
        self._last[entity_id] = time.monotonic()
        value: Any = state.state
        try:
            value = float(state.state)
        except ValueError:
            pass
        alias = self._sensor_alias[entity_id]
        unit = state.attributes.get("unit_of_measurement")
        await self._publish(
            f"{self.base}/energie/{alias}",
            {"value": value, "unit": unit, "ts": int(time.time())},
            retain=True,
        )

    async def _publish_control_state(self, entity_id: str) -> None:
        state = self.hass.states.get(entity_id)
        if state is None:
            return
        payload: dict[str, Any] = {"state": state.state, "ts": int(time.time())}
        if entity_id.startswith("climate."):
            payload["temperature"] = state.attributes.get("temperature")
            payload["current_temperature"] = state.attributes.get("current_temperature")
        await self._publish(
            f"{self.base}/state/{self._control_alias[entity_id]}", payload, retain=True
        )

    async def _ack(self, alias: str, ok: bool, **extra: Any) -> None:
        await self._publish(
            f"{self.base}/ack/{alias}",
            {"ok": ok, "ts": int(time.time()), **extra},
            retain=False,
        )

    # --- incoming -----------------------------------------------------

    async def _handle_command(self, topic: str, payload: str, retain: bool) -> None:
        alias = topic.rsplit("/", 1)[-1]
        cmd_name: str | None = None
        try:
            if retain:
                raise CommandError("retained_ignored")
            entity_id = self.controls.get(alias)
            if entity_id is None:
                raise CommandError("unknown_alias")
            command = parse_command(payload, time.time(), self.ttl)
            cmd_name = command.cmd
            domain = entity_id.split(".", 1)[0]
            service, data = resolve_command(
                domain, command, self.climate_min, self.climate_max
            )
            if self.hass.states.get(entity_id) is None:
                raise CommandError("entity_missing")
            await self.hass.services.async_call(
                domain, service, {"entity_id": entity_id, **data}, blocking=True
            )
        except CommandError as err:
            _LOGGER.warning("Command for %s rejected: %s", alias, err.reason)
            await self._ack(alias, False, cmd=cmd_name, reason=err.reason)
            return
        except HomeAssistantError as err:
            _LOGGER.warning("Command for %s failed: %s", alias, err)
            await self._ack(alias, False, cmd=cmd_name, reason="service_error")
            return
        _LOGGER.debug("Command %s for %s executed", cmd_name, alias)
        await self._ack(alias, True, cmd=cmd_name)
