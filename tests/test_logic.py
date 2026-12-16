"""Unit tests for the pure command logic (no Home Assistant needed)."""

import importlib.util
import json
from pathlib import Path
import sys

import pytest

_PATH = (
    Path(__file__).parent.parent / "custom_components" / "wattis_bridge" / "logic.py"
)
_spec = importlib.util.spec_from_file_location("wattis_logic", _PATH)
logic = importlib.util.module_from_spec(_spec)
sys.modules["wattis_logic"] = logic  # needed for dataclasses
_spec.loader.exec_module(logic)

NOW = 1_800_000_000.0


def payload(**kwargs):
    return json.dumps(kwargs)


def test_alias_map_uses_object_id_and_is_stable():
    result = logic.build_alias_map(["sensor.power_total", "light.buero_haengelampe"])
    assert result == {
        "power_total": "sensor.power_total",
        "buero_haengelampe": "light.buero_haengelampe",
    }


def test_alias_map_resolves_clashes_deterministically():
    first = logic.build_alias_map(["sensor.a", "binary_sensor.a"])
    second = logic.build_alias_map(["binary_sensor.a", "sensor.a"])
    assert first == second
    assert set(first.values()) == {"sensor.a", "binary_sensor.a"}
    assert len(first) == 2


def test_valid_on_command():
    cmd = logic.parse_command(payload(cmd="ON", ts=NOW - 5), NOW, 60)
    assert cmd.cmd == "on"
    assert logic.resolve_command("light", cmd, 15, 24) == ("turn_on", {})


@pytest.mark.parametrize("domain", ["light", "switch"])
@pytest.mark.parametrize(
    ("name", "service"),
    [("on", "turn_on"), ("off", "turn_off"), ("toggle", "toggle")],
)
def test_light_and_switch_commands(domain, name, service):
    cmd = logic.parse_command(payload(cmd=name, ts=NOW), NOW, 60)
    assert logic.resolve_command(domain, cmd, 15, 24) == (service, {})


def test_old_timestamp_rejected():
    with pytest.raises(logic.CommandError) as err:
        logic.parse_command(payload(cmd="on", ts=NOW - 61), NOW, 60)
    assert err.value.reason == "ts_out_of_range"


def test_future_timestamp_rejected():
    with pytest.raises(logic.CommandError) as err:
        logic.parse_command(payload(cmd="on", ts=NOW + 3600), NOW, 60)
    assert err.value.reason == "ts_out_of_range"


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("not json", "invalid_json"),
        ("[1, 2]", "invalid_json"),
        (None, "invalid_json"),
        (json.dumps({"ts": NOW}), "missing_cmd"),
        (json.dumps({"cmd": 1, "ts": NOW}), "missing_cmd"),
        (json.dumps({"cmd": "on"}), "missing_ts"),
        (json.dumps({"cmd": "on", "ts": True}), "missing_ts"),
        (json.dumps({"cmd": "on", "ts": "now"}), "missing_ts"),
        ('{"cmd": "on", "ts": NaN}', "missing_ts"),
        (json.dumps({"cmd": "on", "ts": NOW, "value": "x"}), "invalid_value"),
    ],
)
def test_malformed_payloads(raw, reason):
    with pytest.raises(logic.CommandError) as err:
        logic.parse_command(raw, NOW, 60)
    assert err.value.reason == reason


@pytest.mark.parametrize(
    ("domain", "name"),
    [
        ("light", "foo"),
        ("light", "set_temperature"),
        ("switch", "foo"),
        ("climate", "on"),
        ("lock", "on"),
        ("cover", "toggle"),
    ],
)
def test_commands_not_on_whitelist(domain, name):
    cmd = logic.parse_command(payload(cmd=name, ts=NOW), NOW, 60)
    with pytest.raises(logic.CommandError) as err:
        logic.resolve_command(domain, cmd, 15, 24)
    assert err.value.reason == "cmd_not_allowed"


def test_climate_set_temperature_in_range():
    cmd = logic.parse_command(payload(cmd="set_temperature", ts=NOW, value=21.5), NOW, 60)
    assert logic.resolve_command("climate", cmd, 15, 24) == (
        "set_temperature",
        {"temperature": 21.5},
    )


@pytest.mark.parametrize("value", [14.9, 24.1, 80])
def test_climate_out_of_range(value):
    cmd = logic.parse_command(payload(cmd="set_temperature", ts=NOW, value=value), NOW, 60)
    with pytest.raises(logic.CommandError) as err:
        logic.resolve_command("climate", cmd, 15, 24)
    assert err.value.reason == "out_of_range"


def test_climate_missing_value():
    cmd = logic.parse_command(payload(cmd="set_temperature", ts=NOW), NOW, 60)
    with pytest.raises(logic.CommandError) as err:
        logic.resolve_command("climate", cmd, 15, 24)
    assert err.value.reason == "missing_value"


def test_climate_limits_are_inclusive():
    for value in (15, 24):
        cmd = logic.parse_command(
            payload(cmd="set_temperature", ts=NOW, value=value), NOW, 60
        )
        assert logic.resolve_command("climate", cmd, 15, 24)[1] == {"temperature": value}


@pytest.mark.parametrize("site", ["jan", "rathaus", "schule-2", "a_b"])
def test_valid_site_ids(site):
    assert logic.SITE_ID_RE.match(site)


@pytest.mark.parametrize("site", ["", "Jan", "-x", "a b", "a/b", "x" * 33, "ä"])
def test_invalid_site_ids(site):
    assert not logic.SITE_ID_RE.match(site)


@pytest.mark.parametrize("prefix", ["standort", "wattis/standort", "a-b_c"])
def test_valid_prefixes(prefix):
    assert logic.PREFIX_RE.match(prefix)


@pytest.mark.parametrize("prefix", ["", "#", "a/+", "a b", "/x", "Standort"])
def test_invalid_prefixes(prefix):
    assert not logic.PREFIX_RE.match(prefix)


def test_alias_overrides_win_and_others_avoid_clashes():
    result = logic.build_alias_map(
        ["sensor.a", "sensor.b", "sensor.c"],
        {"sensor.a": "hausverbrauch_w", "sensor.b": "c"},
    )
    assert result["hausverbrauch_w"] == "sensor.a"
    assert result["c"] == "sensor.b"
    # sensor.c wants "c" but it is taken
    assert result["c_sensor"] == "sensor.c"


def test_alias_invalid_or_duplicate_overrides_are_ignored():
    result = logic.build_alias_map(
        ["sensor.a", "sensor.b"], {"sensor.a": "Bad Name!", "sensor.b": "x"}
    )
    assert result == {"a": "sensor.a", "x": "sensor.b"}
    dup = logic.build_alias_map(["sensor.a", "sensor.b"], {"sensor.a": "x", "sensor.b": "x"})
    assert sorted(dup.values()) == ["sensor.a", "sensor.b"]
    assert dup["x"] == "sensor.a"


def test_iso_utc():
    assert logic.iso_utc(0) == "1970-01-01T00:00:00Z"
    assert logic.iso_utc(1765800000.9) == "2025-12-15T12:00:00Z"
