"""Integration-level tests with a mocked MQTT layer."""

from datetime import timedelta
import json
import re
import time
from unittest.mock import MagicMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.wattis_bridge import WattisBridge
from custom_components.wattis_bridge.const import DOMAIN
from custom_components.wattis_bridge.transport import RemoteTransport, Transport, _topic_matches

PKG = "custom_components.wattis_bridge"
BASE = "standort/test"


def make_entry(**options):
    opts = {
        "sensors": ["sensor.power_total"],
        "controls": ["light.buero_lampe", "switch.steckdose", "climate.buero"],
        "ttl": 60,
        "min_interval": 10,
        "climate_min": 15.0,
        "climate_max": 24.0,
    }
    opts.update(options)
    return MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": "test", "prefix": "standort"},
        options=opts,
    )


class FakeTransport(Transport):
    """Records everything the bridge sends; no network."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[str, str, int, bool]] = []
        self.subs: dict[str, object] = {}
        self.unsub = MagicMock()
        self.stopped = False
        self.will_set: tuple[str, str] | None = None

    async def async_start(self) -> None:
        return None

    async def async_publish(self, topic, payload, qos, retain) -> None:
        self.sent.append((topic, payload, qos, retain))

    async def async_subscribe(self, topic, handler, qos):
        self.subs[topic] = handler
        return self.unsub

    def async_stop(self) -> None:
        self.stopped = True

    def will(self, topic, payload) -> None:
        self.will_set = (topic, payload)


def published(transport):
    """Return [(topic, payload dict, retain)] of what was sent."""
    return [(t, json.loads(p), r) for t, p, _q, r in transport.sent]


async def start_bridge(hass: HomeAssistant, entry):
    entry.add_to_hass(hass)
    transport = FakeTransport()
    bridge = WattisBridge(hass, entry, transport)
    await bridge.async_start()
    return bridge, transport


def msg(alias, payload, retain=False):
    return (f"{BASE}/cmd/{alias}", payload, retain)


def cmd(name, **extra):
    return json.dumps({"cmd": name, "ts": int(time.time()), **extra})


async def test_initial_publish_and_subscription(hass: HomeAssistant) -> None:
    hass.states.async_set(
        "sensor.power_total",
        "123.4",
        {"unit_of_measurement": "W", "friendly_name": "Gesamt", "device_class": "power"},
    )
    hass.states.async_set("light.buero_lampe", "off")
    bridge, tr = await start_bridge(hass, make_entry())
    try:
        assert f"{BASE}/cmd/+" in tr.subs
        sent = {t: (p, r) for t, p, r in published(tr)}
        payload, retain = sent[f"{BASE}/energie/power_total"]
        assert payload["value"] == 123.4
        assert payload["unit"] == "W"
        assert retain is True
        assert sent[f"{BASE}/state/buero_lampe"][0]["state"] == "off"
        assert sent[f"{BASE}/status"][0]["online"] is True
        meta = sent[f"{BASE}/meta/power_total"][0]
        assert meta["kind"] == "sensor"
        assert meta["name"] == "Gesamt"
        assert meta["device_class"] == "power"
        assert sent[f"{BASE}/meta/buero_lampe"][0]["kind"] == "control"
        assert json.loads(tr.will_set[1])["online"] is False
        assert tr.will_set[0] == f"{BASE}/status"
    finally:
        await bridge.async_stop()


async def test_sensor_throttling_sends_latest_value_later(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.power_total", "1", {"unit_of_measurement": "W"})
    bridge, tr = await start_bridge(hass, make_entry())
    try:
        tr.sent.clear()
        hass.states.async_set("sensor.power_total", "2", {"unit_of_measurement": "W"})
        hass.states.async_set("sensor.power_total", "3", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        assert tr.sent == []  # inside min interval

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
        await hass.async_block_till_done()
        values = [p["value"] for _, p, _ in published(tr)]
        assert values == [3.0]  # only the latest, once
    finally:
        await bridge.async_stop()


async def test_per_sensor_interval_overrides_default(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.power_total", "1", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.strom_zaehler", "5", {"unit_of_measurement": "kWh"})
    entry = make_entry(
        sensors=["sensor.power_total", "sensor.strom_zaehler"],
        intervals={"sensor.power_total": 60},
    )
    bridge, tr = await start_bridge(hass, entry)
    try:
        assert bridge.interval_for("sensor.power_total") == 60
        assert bridge.interval_for("sensor.strom_zaehler") == 10  # default
        tr.sent.clear()
        hass.states.async_set("sensor.power_total", "2", {"unit_of_measurement": "W"})
        hass.states.async_set("sensor.strom_zaehler", "6", {"unit_of_measurement": "kWh"})
        await hass.async_block_till_done()

        # after 11 s only the sensor with the 10 s default is flushed
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
        await hass.async_block_till_done()
        assert [t for t, _, _ in published(tr)] == [f"{BASE}/energie/strom_zaehler"]

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
        await hass.async_block_till_done()
        assert f"{BASE}/energie/power_total" in [t for t, _, _ in published(tr)]
    finally:
        await bridge.async_stop()


async def test_zero_interval_publishes_every_change(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.power_total", "1")
    bridge, tr = await start_bridge(
        hass, make_entry(intervals={"sensor.power_total": 0})
    )
    try:
        tr.sent.clear()
        hass.states.async_set("sensor.power_total", "2")
        await hass.async_block_till_done()
        hass.states.async_set("sensor.power_total", "3")
        await hass.async_block_till_done()
        assert [p["value"] for _, p, _ in published(tr)] == [2.0, 3.0]
    finally:
        await bridge.async_stop()


async def test_unavailable_sensor_not_published(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.power_total", "unavailable")
    bridge, tr = await start_bridge(hass, make_entry())
    try:
        topics = [t for t, _, _ in published(tr)]
        assert f"{BASE}/energie/power_total" not in topics
    finally:
        await bridge.async_stop()


async def test_reconnect_republishes_everything(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.power_total", "7", {"unit_of_measurement": "W"})
    bridge, tr = await start_bridge(hass, make_entry())
    try:
        tr.sent.clear()
        await tr.on_connected()
        topics = [t for t, _, _ in published(tr)]
        assert f"{BASE}/status" in topics
        assert f"{BASE}/energie/power_total" in topics
        assert f"{BASE}/meta/power_total" in topics
    finally:
        await bridge.async_stop()


async def test_light_command_executed_and_acked(hass: HomeAssistant) -> None:
    hass.states.async_set("light.buero_lampe", "off")
    calls = async_mock_service(hass, "light", "turn_on")
    bridge, tr = await start_bridge(hass, make_entry())
    try:
        tr.sent.clear()
        await bridge._handle_command(*msg("buero_lampe", cmd("on")))
        assert len(calls) == 1
        assert calls[0].data == {"entity_id": "light.buero_lampe"}
        topic, payload, retain = published(tr)[-1]
        assert topic == f"{BASE}/ack/buero_lampe"
        assert payload["ok"] is True
        assert retain is False
    finally:
        await bridge.async_stop()


async def _assert_rejected(hass, message, reason, services=()):
    hass.states.async_set("light.buero_lampe", "off")
    hass.states.async_set("lock.haustuer", "locked")
    calls = [async_mock_service(hass, d, s) for d, s in services]
    bridge, tr = await start_bridge(hass, make_entry())
    try:
        tr.sent.clear()
        await bridge._handle_command(*message)
        assert all(len(c) == 0 for c in calls)
        _, payload, _ = published(tr)[-1]
        assert payload["ok"] is False
        assert payload["reason"] == reason
    finally:
        await bridge.async_stop()


async def test_expired_command_rejected(hass: HomeAssistant) -> None:
    old = json.dumps({"cmd": "on", "ts": int(time.time()) - 600})
    await _assert_rejected(
        hass, msg("buero_lampe", old), "ts_out_of_range", [("light", "turn_on")]
    )


async def test_retained_command_rejected(hass: HomeAssistant) -> None:
    await _assert_rejected(
        hass,
        msg("buero_lampe", cmd("on"), retain=True),
        "retained_ignored",
        [("light", "turn_on")],
    )


async def test_entity_not_on_whitelist_rejected(hass: HomeAssistant) -> None:
    # lock.haustuer exists in HA but is not selected: alias is unknown
    await _assert_rejected(
        hass, msg("haustuer", cmd("on")), "unknown_alias", [("lock", "unlock")]
    )


async def test_command_not_allowed_for_domain(hass: HomeAssistant) -> None:
    await _assert_rejected(
        hass,
        msg("buero_lampe", cmd("set_temperature", value=20)),
        "cmd_not_allowed",
        [("light", "turn_on")],
    )


async def test_invalid_json_rejected(hass: HomeAssistant) -> None:
    await _assert_rejected(
        hass, msg("buero_lampe", "on"), "invalid_json", [("light", "turn_on")]
    )


async def test_climate_within_and_outside_limits(hass: HomeAssistant) -> None:
    hass.states.async_set("climate.buero", "heat", {"temperature": 20})
    calls = async_mock_service(hass, "climate", "set_temperature")
    bridge, tr = await start_bridge(hass, make_entry())
    try:
        tr.sent.clear()
        await bridge._handle_command(*msg("buero", cmd("set_temperature", value=21.5)))
        assert len(calls) == 1
        assert calls[0].data == {"entity_id": "climate.buero", "temperature": 21.5}

        await bridge._handle_command(*msg("buero", cmd("set_temperature", value=30)))
        assert len(calls) == 1  # rejected, no second call
        _, payload, _ = published(tr)[-1]
        assert payload["ok"] is False
        assert payload["reason"] == "out_of_range"
    finally:
        await bridge.async_stop()


async def test_stop_unsubscribes_and_goes_offline(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.power_total", "1")
    bridge, tr = await start_bridge(hass, make_entry())
    tr.sent.clear()
    await bridge.async_stop()
    tr.unsub.assert_called()
    assert tr.stopped
    topic, payload, retain = published(tr)[-1]
    assert topic == f"{BASE}/status"
    assert payload["online"] is False
    assert retain is True


def test_topic_matching() -> None:
    assert _topic_matches("standort/jan/cmd/+", "standort/jan/cmd/lampe")
    assert not _topic_matches("standort/jan/cmd/+", "standort/jan/cmd/a/b")
    assert not _topic_matches("standort/jan/cmd/+", "standort/olli/cmd/lampe")
    assert _topic_matches("standort/#", "standort/jan/energie/x")
    assert not _topic_matches("standort/jan/cmd/+", "standort/jan/cmd")


# --- config flow ------------------------------------------------------

ENTITY_INPUT = {
    "sensors": ["sensor.power_total"],
    "controls": ["light.buero_lampe"],
    "ttl": 60,
    "min_interval": 10,
    "climate_min": 15,
    "climate_max": 24,
}


async def _start_flow(hass):
    with patch("homeassistant.config_entries.async_process_deps_reqs"):
        return await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )


async def test_config_flow_local(hass: HomeAssistant) -> None:
    result = await _start_flow(hass)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"site_id": "Jan", "prefix": "standort", "connection": "local", "topic_format": "full"},
    )
    assert result["step_id"] == "entities"
    with patch(f"{PKG}.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], ENTITY_INPUT
        )
        assert result["step_id"] == "names"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"sensor.power_total": "power_total"}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        "site_id": "jan",
        "prefix": "standort",
        "connection": "local",
        "topic_format": "full",
    }
    assert result["options"]["controls"] == ["light.buero_lampe"]
    assert result["options"]["ttl"] == 60


async def test_config_flow_remote_ok(hass: HomeAssistant) -> None:
    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"site_id": "jan", "prefix": "standort", "connection": "remote", "topic_format": "full"},
    )
    assert result["step_id"] == "remote"
    remote = {
        "host": "192.168.1.20",
        "port": 18830,
        "tls": False,
        "username": "jan",
        "password": "geheim",
    }
    with patch(f"{PKG}.config_flow.async_test_connection", return_value=None):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], remote
        )
    assert result["step_id"] == "entities"
    with patch(f"{PKG}.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], ENTITY_INPUT
        )
        assert result["step_id"] == "names"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"sensor.power_total": "power_total"}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["connection"] == "remote"
    assert result["data"]["host"] == "192.168.1.20"
    assert result["data"]["port"] == 18830
    assert result["data"]["password"] == "geheim"


async def test_config_flow_remote_errors_keep_form(hass: HomeAssistant) -> None:
    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"site_id": "jan", "prefix": "standort", "connection": "remote", "topic_format": "full"},
    )
    remote = {"host": "x", "port": 1883, "tls": False, "username": "", "password": ""}
    for error in (
        "cannot_connect", "invalid_auth", "bad_gateway", "access_denied", "handshake_failed",
        "client_failed",
    ):
        with patch(f"{PKG}.config_flow.async_test_connection", return_value=error):
            bad = await hass.config_entries.flow.async_configure(
                result["flow_id"], remote
            )
        assert bad["step_id"] == "remote"
        assert bad["errors"] == {"base": error}


async def test_config_flow_rejects_bad_site_id(hass: HomeAssistant) -> None:
    result = await _start_flow(hass)
    bad = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"site_id": "bad id!", "prefix": "standort", "connection": "local", "topic_format": "full"},
    )
    assert bad["errors"] == {"site_id": "invalid_site_id"}


async def test_config_flow_rejects_climate_range(hass: HomeAssistant) -> None:
    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"site_id": "ok", "prefix": "standort", "connection": "local", "topic_format": "full"},
    )
    bad = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**ENTITY_INPUT, "climate_min": 25}
    )
    assert bad["errors"] == {"base": "climate_range"}


async def test_options_flow_per_sensor_intervals(hass: HomeAssistant) -> None:
    entry = make_entry(sensors=["sensor.a", "sensor.b"])
    entry.add_to_hass(hass)
    with patch(f"{PKG}.async_setup_entry", return_value=True):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["step_id"] == "init"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "sensors": ["sensor.a", "sensor.b"],
                "controls": [],
                "ttl": 60,
                "min_interval": 10,
                "climate_min": 15,
                "climate_max": 24,
            },
        )
        assert result["step_id"] == "names"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"sensor.a": "haus_w", "sensor.b": "zaehler_kwh"}
        )
        assert result["step_id"] == "intervals"
        # only sensor.a gets its own interval, sensor.b stays on default
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"sensor.a": 30}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["intervals"] == {"sensor.a": 30}
    assert result["data"]["names"] == {"sensor.a": "haus_w", "sensor.b": "zaehler_kwh"}
    assert result["data"]["min_interval"] == 10


# --- websocket / cloudflare ---------------------------------------------


async def test_remote_transport_websocket_sets_headers(hass: HomeAssistant) -> None:
    headers = {"CF-Access-Client-Id": "id", "CF-Access-Client-Secret": "secret"}
    tr = RemoteTransport(
        hass,
        client_id="wattis-jan",
        host="wattis-mqtt.example.cc",
        port=443,
        tls=True,
        username="jan",
        password="pw",
        websockets=True,
        ws_path="/mqtt",
        headers=headers,
    )
    client = MagicMock()
    ctor = MagicMock(return_value=client)
    with patch(f"{PKG}.transport._client_class", return_value=ctor):
        await tr.async_start()
    assert ctor.call_args.kwargs["transport"] == "websockets"
    client.ws_set_options.assert_called_once_with(path="/mqtt", headers=headers)
    client.tls_set_context.assert_called_once()
    client.connect_async.assert_called_once_with("wattis-mqtt.example.cc", 443, keepalive=30)


async def test_remote_transport_tcp_has_no_ws_options(hass: HomeAssistant) -> None:
    tr = RemoteTransport(
        hass, client_id="x", host="h", port=1883, tls=False, username=None, password=None
    )
    client = MagicMock()
    ctor = MagicMock(return_value=client)
    with patch(f"{PKG}.transport._client_class", return_value=ctor):
        await tr.async_start()
    assert ctor.call_args.kwargs["transport"] == "tcp"
    client.ws_set_options.assert_not_called()


def test_cloudflare_headers() -> None:
    from custom_components.wattis_bridge.logic import cloudflare_headers

    assert cloudflare_headers("a", "b") == {
        "CF-Access-Client-Id": "a",
        "CF-Access-Client-Secret": "b",
    }
    assert cloudflare_headers(" a ", " b ")["CF-Access-Client-Id"] == "a"
    assert cloudflare_headers("a", "") is None
    assert cloudflare_headers(None, None) is None


async def test_config_flow_remote_websocket_stores_cloudflare(hass: HomeAssistant) -> None:
    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"site_id": "jan", "prefix": "standort", "connection": "remote", "topic_format": "full"},
    )
    remote = {
        "host": "wattis-mqtt.example.cc",
        "port": 443,
        "tls": True,
        "protocol": "websockets",
        "ws_path": "/",
        "cf_client_id": "abc.access",
        "cf_client_secret": "xyz",
        "username": "jan",
        "password": "pw",
    }
    with patch(
        f"{PKG}.config_flow.async_test_connection", return_value=None
    ) as test:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], remote
        )
    kwargs = test.call_args.kwargs
    assert kwargs["websockets"] is True
    assert kwargs["headers"] == {
        "CF-Access-Client-Id": "abc.access",
        "CF-Access-Client-Secret": "xyz",
    }
    with patch(f"{PKG}.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], ENTITY_INPUT
        )
        assert result["step_id"] == "names"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"sensor.power_total": "power_total"}
        )
        await hass.async_block_till_done()
    assert result["data"]["protocol"] == "websockets"
    assert result["data"]["cf_client_id"] == "abc.access"


# --- hub format ------------------------------------------------------------

HUB_BASE = "wattis/jan"


def make_hub_entry(**options):
    opts = {
        "sensors": ["sensor.power_total", "input_number.flaeche"],
        "names": {
            "sensor.power_total": "hausverbrauch_w",
            "input_number.flaeche": "info_flaeche_m2",
        },
        "min_interval": 10,
        "heartbeat": 300,
    }
    opts.update(options)
    return MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": "jan", "prefix": "wattis", "topic_format": "hub"},
        options=opts,
    )


async def test_hub_format_flat_topic_iso_ts_no_retain(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.power_total", "1234.5", {"unit_of_measurement": "W"})
    hass.states.async_set("input_number.flaeche", "420", {"unit_of_measurement": "m²"})
    bridge, tr = await start_bridge(hass, make_hub_entry())
    try:
        sent = {t: (p, r) for t, p, r in published(tr)}
        payload, retain = sent[f"{HUB_BASE}/hausverbrauch_w"]
        assert retain is False
        assert payload["value"] == 1234.5
        assert payload["unit"] == "W"
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", payload["ts"])
        assert sent[f"{HUB_BASE}/info_flaeche_m2"][0]["value"] == 420.0
        # nothing but measurements: no status, meta, state, energie topics
        assert set(sent) == {f"{HUB_BASE}/hausverbrauch_w", f"{HUB_BASE}/info_flaeche_m2"}
        assert all(q == 1 for _, _, q, _ in tr.sent)
        assert tr.subs == {}  # no command channel
        assert tr.will_set is None
    finally:
        await bridge.async_stop()


async def test_hub_format_ignores_controls_and_text_values(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.power_total", "unknown")
    hass.states.async_set("input_number.flaeche", "abc")
    hass.states.async_set("light.buero_lampe", "off")
    entry = make_hub_entry(controls=["light.buero_lampe"])
    bridge, tr = await start_bridge(hass, entry)
    try:
        assert tr.sent == []  # unusable and non numeric values are skipped
        assert bridge.controls == {}
    finally:
        await bridge.async_stop()


async def test_hub_format_stop_sends_nothing(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.power_total", "1")
    bridge, tr = await start_bridge(hass, make_hub_entry())
    tr.sent.clear()
    await bridge.async_stop()
    assert tr.sent == []
    assert tr.stopped


async def test_hub_heartbeat_resends_all_values(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.power_total", "5", {"unit_of_measurement": "W"})
    hass.states.async_set("input_number.flaeche", "420")
    bridge, tr = await start_bridge(hass, make_hub_entry(heartbeat=60))
    try:
        tr.sent.clear()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
        await hass.async_block_till_done()
        assert {t for t, _, _ in published(tr)} == {
            f"{HUB_BASE}/hausverbrauch_w",
            f"{HUB_BASE}/info_flaeche_m2",
        }
    finally:
        await bridge.async_stop()


async def test_hub_heartbeat_off(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.power_total", "5")
    bridge, tr = await start_bridge(hass, make_hub_entry(heartbeat=0))
    try:
        assert bridge._unsub_heartbeat is None
    finally:
        await bridge.async_stop()


async def test_names_apply_in_full_format(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.power_total", "7")
    bridge, tr = await start_bridge(
        hass, make_entry(names={"sensor.power_total": "hausverbrauch_w"})
    )
    try:
        assert f"{BASE}/energie/hausverbrauch_w" in [t for t, _, _ in published(tr)]
    finally:
        await bridge.async_stop()


def _set_home(hass: HomeAssistant) -> None:
    """Grid meter via optical reader (no units) and a two-input inverter."""
    hass.states.async_set(
        "sensor.strom_verbrauch_gesamt", "29473.8",
        {"unit_of_measurement": "kWh", "device_class": "energy",
         "state_class": "total_increasing", "friendly_name": "Strom:EON"},
    )
    hass.states.async_set(
        "sensor.tasmota_strom_current", "-127", {"state_class": "measurement"}
    )
    for name, value, unit, dc in (
        ("ac_leistung", "333.4", "W", "power"),
        ("port_1_dc_leistung", "154.3", "W", "power"),
        ("port_2_dc_leistung", "200.4", "W", "power"),
        ("port_1_dc_gesamtenergie", "430901", "Wh", "energy"),
        ("port_2_dc_gesamtenergie", "407823", "Wh", "energy"),
    ):
        hass.states.async_set(
            f"sensor.hoymiles_wechselrichter_{name}", value,
            {"unit_of_measurement": unit, "device_class": dc,
             "state_class": "measurement" if dc == "power" else "total_increasing"},
        )
    hass.states.async_set(
        "sensor.hoymiles_wechselrichter_pv_gesamtenergie", "754.4",
        {"unit_of_measurement": "kWh", "device_class": "energy", "state_class": "total"},
    )


def _suggested(result) -> dict:
    out = {}
    for key in result["data_schema"].schema:
        desc = key.description or {}
        if "suggested_value" in desc:
            out[str(key)] = desc["suggested_value"]
    return out


async def test_config_flow_hub_suggests_measurements(hass: HomeAssistant) -> None:
    _set_home(hass)
    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"site_id": "jan", "prefix": "wattis", "connection": "local"},  # hub is default
    )
    assert result["step_id"] == "measurements"
    inv = "sensor.hoymiles_wechselrichter_"
    assert _suggested(result) == {
        "zaehler_bezug_kwh": ["sensor.strom_verbrauch_gesamt"],
        "netz_leistung_w": ["sensor.tasmota_strom_current"],
        "hausverbrauch_w": ["sensor.tasmota_strom_current", f"{inv}ac_leistung"],
        "pv_leistung_w": [f"{inv}port_1_dc_leistung", f"{inv}port_2_dc_leistung"],
        "pv_ertrag_kwh": [f"{inv}port_1_dc_gesamtenergie", f"{inv}port_2_dc_gesamtenergie"],
        "wechselrichter_ertrag_kwh": [f"{inv}pv_gesamtenergie"],
    }
    fields = {str(k) for k in result["data_schema"].schema}
    assert "controls" not in fields and "min_interval" not in fields

    # accept everything but the PV yield
    accepted = {k: v for k, v in _suggested(result).items() if k != "pv_ertrag_kwh"}
    info = await hass.config_entries.flow.async_configure(result["flow_id"], accepted)
    assert info["step_id"] == "info"
    with patch(f"{PKG}.async_setup_entry", return_value=True):
        done = await hass.config_entries.flow.async_configure(
            info["flow_id"], {"flaeche_m2": 420, "personen": 4}
        )
        await hass.async_block_till_done()
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert done["data"]["topic_format"] == "hub"
    assert done["options"]["mapping"]["pv_ertrag_kwh"] == []  # declined, stays declined
    assert done["options"]["mapping"]["zaehler_einspeisung_kwh"] == []
    assert done["options"]["mapping"]["netz_leistung_w"] == ["sensor.tasmota_strom_current"]
    assert done["options"]["info"] == {"flaeche_m2": 420.0, "personen": 4.0}
    assert done["options"]["heartbeat"] == 300
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.version == 2


async def test_config_flow_hub_requires_meter_and_fitting_units(hass: HomeAssistant) -> None:
    _set_home(hass)
    hass.states.async_set("sensor.temp", "4", {"unit_of_measurement": "°C"})
    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"site_id": "jan", "prefix": "wattis", "connection": "local"}
    )
    bad = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"netz_leistung_w": ["sensor.tasmota_strom_current"]}
    )
    assert bad["errors"] == {"base": "measurement_required"}
    assert bad["description_placeholders"]["detail"] == "zaehler_bezug_kwh"
    bad = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"zaehler_bezug_kwh": ["sensor.strom_verbrauch_gesamt"], "netz_leistung_w": ["sensor.temp"]},
    )
    assert bad["errors"] == {"base": "wrong_unit"}
    assert "sensor.temp" in bad["description_placeholders"]["detail"]
    # a value that is not shown again after an error stays as the user left it
    assert _suggested(bad)["netz_leistung_w"] == ["sensor.temp"]
    assert "pv_ertrag_kwh" not in _suggested(bad)


async def test_hub_info_published_with_start_and_heartbeat(hass: HomeAssistant) -> None:
    entry = make_hub_entry(
        sensors=[], names={}, heartbeat=60,
        info={"flaeche_m2": 420.0, "personen": 4.0, "pv_kwp": 9.9},
    )
    bridge, tr = await start_bridge(hass, entry)
    try:
        sent = {t: p for t, p, _ in published(tr)}
        assert set(sent) == {
            f"{HUB_BASE}/info_flaeche_m2",
            f"{HUB_BASE}/info_personen",
            f"{HUB_BASE}/info_pv_kwp",
        }
        assert sent[f"{HUB_BASE}/info_flaeche_m2"]["unit"] == "m2"
        assert sent[f"{HUB_BASE}/info_personen"]["unit"] == "Personen"
        assert sent[f"{HUB_BASE}/info_pv_kwp"]["unit"] == "kWp"
        assert sent[f"{HUB_BASE}/info_personen"]["value"] == 4.0
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", sent[f"{HUB_BASE}/info_pv_kwp"]["ts"])
        assert all(not r for _, _, r in published(tr))
        tr.sent.clear()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
        await hass.async_block_till_done()
        assert len(published(tr)) == 3  # heartbeat works without sensors
    finally:
        await bridge.async_stop()


async def test_hub_info_skipped_when_sensor_has_same_name(hass: HomeAssistant) -> None:
    hass.states.async_set("input_number.flaeche", "500", {"unit_of_measurement": "m2"})
    entry = make_hub_entry(info={"flaeche_m2": 420.0, "personen": 3.0})
    bridge, tr = await start_bridge(hass, entry)
    try:
        sent = {t: p for t, p, _ in published(tr)}
        assert sent[f"{HUB_BASE}/info_flaeche_m2"]["value"] == 500.0  # sensor wins
        assert sent[f"{HUB_BASE}/info_personen"]["value"] == 3.0
    finally:
        await bridge.async_stop()


async def test_full_format_never_sends_info(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.power_total", "7")
    entry = make_entry(info={"flaeche_m2": 420.0})
    bridge, tr = await start_bridge(hass, entry)
    try:
        assert not any("info_" in t for t, _, _ in published(tr))
    finally:
        await bridge.async_stop()


async def test_options_flow_hub_suggests_only_new_measurements(hass: HomeAssistant) -> None:
    _set_home(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={"site_id": "jan", "prefix": "wattis", "topic_format": "hub"},
        options={
            "mapping": {"zaehler_bezug_kwh": ["sensor.strom_verbrauch_gesamt"], "pv_ertrag_kwh": []},
            "heartbeat": 300,
            "info": {"flaeche_m2": 100.0},
        },
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "measurements"
    got = _suggested(result)
    assert got["zaehler_bezug_kwh"] == ["sensor.strom_verbrauch_gesamt"]
    assert "pv_ertrag_kwh" not in got  # declined before: no suggestion again
    assert got["netz_leistung_w"] == ["sensor.tasmota_strom_current"]  # new
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**got, "sensors": ["sensor.temp_aussen"], "heartbeat": 120},
    )
    assert result["step_id"] == "names"
    clash = await hass.config_entries.options.async_configure(
        result["flow_id"], {"sensor.temp_aussen": "netz_leistung_w"}
    )
    assert clash["errors"] == {"base": "duplicate_name"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"sensor.temp_aussen": "temperatur_aussen"}
    )
    assert result["step_id"] == "info"
    with patch(f"{PKG}.async_setup_entry", return_value=True):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"flaeche_m2": 120, "personen": 5}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data["info"] == {"flaeche_m2": 120.0, "personen": 5.0}
    assert data["heartbeat"] == 120
    assert data["names"] == {"sensor.temp_aussen": "temperatur_aussen"}
    assert data["mapping"]["netz_leistung_w"] == ["sensor.tasmota_strom_current"]
    assert data["mapping"]["pv_ertrag_kwh"] == []


async def test_options_flow_migrates_old_hub_names(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.power_total", "7", {"unit_of_measurement": "W"})
    entry = make_hub_entry(info={"flaeche_m2": 100.0})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    got = _suggested(result)
    assert got["hausverbrauch_w"] == ["sensor.power_total"]


# --- hub format: mapped measurements ----------------------------------------


def make_mapped_entry(mapping, **options):
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={"site_id": "jan", "prefix": "wattis", "topic_format": "hub"},
        options={"mapping": mapping, "heartbeat": 0, **options},
    )


HOME_MAPPING = {
    "zaehler_bezug_kwh": ["sensor.strom_verbrauch_gesamt"],
    "netz_leistung_w": ["sensor.tasmota_strom_current"],
    "hausverbrauch_w": [
        "sensor.tasmota_strom_current", "sensor.hoymiles_wechselrichter_ac_leistung"
    ],
    "pv_ertrag_kwh": [
        "sensor.hoymiles_wechselrichter_port_1_dc_gesamtenergie",
        "sensor.hoymiles_wechselrichter_port_2_dc_gesamtenergie",
    ],
    "pv_leistung_w": [],
}


async def test_mapped_measurements_summed_and_converted(hass: HomeAssistant) -> None:
    _set_home(hass)
    bridge, tr = await start_bridge(hass, make_mapped_entry(HOME_MAPPING))
    try:
        sent = {t: p for t, p, _ in published(tr)}
        assert set(sent) == {
            f"{HUB_BASE}/zaehler_bezug_kwh",
            f"{HUB_BASE}/netz_leistung_w",
            f"{HUB_BASE}/hausverbrauch_w",
            f"{HUB_BASE}/pv_ertrag_kwh",
        }
        assert sent[f"{HUB_BASE}/netz_leistung_w"] == {
            "ts": sent[f"{HUB_BASE}/netz_leistung_w"]["ts"], "value": -127.0, "unit": "W"
        }
        assert sent[f"{HUB_BASE}/hausverbrauch_w"]["value"] == 206.4
        assert sent[f"{HUB_BASE}/pv_ertrag_kwh"] == {
            "ts": sent[f"{HUB_BASE}/pv_ertrag_kwh"]["ts"], "value": 838.724, "unit": "kWh"
        }
        assert sent[f"{HUB_BASE}/zaehler_bezug_kwh"]["unit"] == "kWh"
        assert all(not r for _, _, r in published(tr))
    finally:
        await bridge.async_stop()


async def test_inverter_offline_house_consumption_is_grid_power(hass: HomeAssistant) -> None:
    _set_home(hass)
    hass.states.async_set("sensor.hoymiles_wechselrichter_ac_leistung", "unavailable")
    hass.states.async_set("sensor.hoymiles_wechselrichter_port_2_dc_gesamtenergie", "unavailable")
    bridge, tr = await start_bridge(hass, make_mapped_entry(HOME_MAPPING))
    try:
        sent = {t: p for t, p, _ in published(tr)}
        assert sent[f"{HUB_BASE}/hausverbrauch_w"]["value"] == -127.0
        assert f"{HUB_BASE}/pv_ertrag_kwh" not in sent  # a counter is never sent half
    finally:
        await bridge.async_stop()


async def test_one_source_change_updates_every_measurement_using_it(hass: HomeAssistant) -> None:
    _set_home(hass)
    bridge, tr = await start_bridge(hass, make_mapped_entry(HOME_MAPPING))
    try:
        tr.sent.clear()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
        await hass.async_block_till_done()
        with patch(f"{PKG}.time.monotonic", return_value=time.monotonic() + 11):
            hass.states.async_set("sensor.tasmota_strom_current", "500")
            await hass.async_block_till_done()
        sent = {t: p["value"] for t, p, _ in published(tr)}
        assert sent == {f"{HUB_BASE}/netz_leistung_w": 500.0, f"{HUB_BASE}/hausverbrauch_w": 833.4}
    finally:
        await bridge.async_stop()


async def test_cadence_power_10s_energy_5min(hass: HomeAssistant) -> None:
    _set_home(hass)
    bridge, tr = await start_bridge(hass, make_mapped_entry(HOME_MAPPING))
    try:
        assert bridge.items["netz_leistung_w"].interval == 10
        assert bridge.items["zaehler_bezug_kwh"].interval == 300
        tr.sent.clear()
        hass.states.async_set("sensor.strom_verbrauch_gesamt", "29474.0", {"unit_of_measurement": "kWh"})
        await hass.async_block_till_done()
        assert tr.sent == []  # just sent at start
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=301))
        await hass.async_block_till_done()
        sent = {t: p["value"] for t, p, _ in published(tr)}
        assert sent == {f"{HUB_BASE}/zaehler_bezug_kwh": 29474.0}
    finally:
        await bridge.async_stop()


async def test_meter_reading_that_drops_is_not_sent(hass: HomeAssistant) -> None:
    _set_home(hass)
    bridge, tr = await start_bridge(hass, make_mapped_entry(HOME_MAPPING))
    bezug = f"{HUB_BASE}/zaehler_bezug_kwh"
    try:
        assert bezug in {t for t, _, _ in published(tr)}
        tr.sent.clear()
        hass.states.async_set("sensor.strom_verbrauch_gesamt", "0.0", {"unit_of_measurement": "kWh"})
        await hass.async_block_till_done()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=301))
        await hass.async_block_till_done()
        await bridge._publish_item("zaehler_bezug_kwh")  # heartbeat path too
        assert bezug not in {t for t, _, _ in published(tr)}
        hass.states.async_set("sensor.strom_verbrauch_gesamt", "29474.9", {"unit_of_measurement": "kWh"})
        await hass.async_block_till_done()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=602))
        await hass.async_block_till_done()
        assert {t: p["value"] for t, p, _ in published(tr)}[bezug] == 29474.9
    finally:
        await bridge.async_stop()


async def test_migrate_entry_v1_to_v2(hass: HomeAssistant) -> None:
    from custom_components.wattis_bridge import async_migrate_entry

    entry = make_hub_entry()
    entry.add_to_hass(hass)
    assert entry.version == 1
    assert await async_migrate_entry(hass, entry)
    assert entry.version == 2
    assert entry.options["mapping"] == {"hausverbrauch_w": ["sensor.power_total"]}
    assert entry.options["sensors"] == ["input_number.flaeche"]
    assert entry.options["names"] == {"input_number.flaeche": "info_flaeche_m2"}

    full = make_entry()
    full.add_to_hass(hass)
    assert await async_migrate_entry(hass, full)
    assert full.version == 2
    assert "mapping" not in full.options  # full format untouched


# --- secrets in the remote form ----------------------------------------------

REMOTE_WS = {
    "host": "wattis-ws.example.cc",
    "port": 443,
    "tls": True,
    "protocol": "websockets",
    "ws_path": "/",
    "cf_client_id": "abc.access",
    "cf_client_secret": "cf-secret",
    "username": "jan",
    "password": "mqtt-pw",
}


def _schema_defaults(result) -> dict:
    """Defaults the form would send to the browser."""
    out = {}
    for key in result["data_schema"].schema:
        default = key.default() if callable(key.default) else None
        if default is not None:
            out[str(key)] = default
    return out


async def test_remote_form_never_echoes_secrets(hass: HomeAssistant) -> None:
    result = await _start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"site_id": "jan", "prefix": "standort", "connection": "remote", "topic_format": "full"},
    )
    with patch(
        f"{PKG}.config_flow.async_test_connection", return_value="bad_gateway"
    ) as test:
        bad = await hass.config_entries.flow.async_configure(
            result["flow_id"], REMOTE_WS
        )
        assert bad["errors"] == {"base": "bad_gateway"}
        defaults = _schema_defaults(bad)
        assert defaults["host"] == "wattis-ws.example.cc"
        assert defaults["cf_client_id"] == "abc.access"
        assert "password" not in defaults
        assert "cf_client_secret" not in defaults

        # retry with the secret fields left empty: last values are reused
        retry = {**REMOTE_WS, "password": "", "cf_client_secret": ""}
        test.return_value = None
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], retry
        )
    assert result["step_id"] == "entities"
    args = test.call_args
    assert args.args[5] == "mqtt-pw"
    assert args.kwargs["headers"]["CF-Access-Client-Secret"] == "cf-secret"
    with patch(f"{PKG}.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], ENTITY_INPUT
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"sensor.power_total": "power_total"}
        )
        await hass.async_block_till_done()
    assert result["data"]["password"] == "mqtt-pw"
    assert result["data"]["cf_client_secret"] == "cf-secret"


async def test_reconfigure_keeps_stored_secrets_when_empty(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": "jan", "prefix": "standort", "connection": "remote",
              "topic_format": "full", **REMOTE_WS},
        options={"sensors": ["sensor.power_total"]},
    )
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    defaults = _schema_defaults(result)
    assert defaults["username"] == "jan"
    assert "password" not in defaults
    assert "cf_client_secret" not in defaults

    change = {**REMOTE_WS, "host": "neu.example.cc", "password": "", "cf_client_secret": ""}
    with patch(
        f"{PKG}.config_flow.async_test_connection", return_value=None
    ) as test, patch(f"{PKG}.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], change
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert test.call_args.args[5] == "mqtt-pw"
    assert entry.data["host"] == "neu.example.cc"
    assert entry.data["password"] == "mqtt-pw"
    assert entry.data["cf_client_secret"] == "cf-secret"


async def test_reconfigure_replaces_secret_when_given(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": "jan", "prefix": "standort", "connection": "remote",
              "topic_format": "full", **REMOTE_WS},
        options={"sensors": ["sensor.power_total"]},
    )
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    change = {**REMOTE_WS, "password": "neu-pw", "cf_client_secret": "neu-cf"}
    with patch(f"{PKG}.config_flow.async_test_connection", return_value=None), patch(
        f"{PKG}.async_setup_entry", return_value=True
    ):
        await hass.config_entries.flow.async_configure(result["flow_id"], change)
        await hass.async_block_till_done()
    assert entry.data["password"] == "neu-pw"
    assert entry.data["cf_client_secret"] == "neu-cf"
