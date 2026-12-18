"""Hub schema: suggestions, unit conversion, sums, migration (no HA needed)."""

import pytest

from custom_components.wattis_bridge.hub import (
    BY_NAME,
    CounterGuard,
    ENERGY,
    MEASUREMENTS,
    POWER,
    EntityInfo,
    combine,
    migrate_options,
    suggest,
    unit_factor,
)

HOY = "Wechselrichter Hoymiles HMS-800W/1000W-2T"
TAS = "Tasmota Tasmota Sonoff Basic"


def e(entity_id, unit, dc=None, sc=None, value=1.0, device="", device_id=None, name=""):
    return EntityInfo(
        entity_id=entity_id, unit=unit, device_class=dc, state_class=sc,
        value=value, device=device, device_id=device_id or (device or None), name=name,
    )


# A typical installation: Tasmota optical reader, Hoymiles via OpenDTU, many
# smart plugs, forecasts and helper copies that must not be picked.
HOME = [
    e("sensor.strom_verbrauch_gesamt", "kWh", "energy", "total_increasing", 29473.8, name="Strom:EON"),
    e("sensor.smart_switch_23_power", "W", "power", "measurement", 1400.0, "Strom Werkstatt Meross mss315-eu"),
    e("sensor.smart_switch_23_energy", "Wh", "energy", "total_increasing", 9e7, "Strom Werkstatt Meross mss315-eu"),
    e("sensor.tasmota_strom_total", None, None, "measurement", 29473.8, TAS),
    e("sensor.tasmota_strom_total_1d", None, None, "measurement", 13.9, TAS),
    e("sensor.tasmota_strom_total_365d", None, None, "measurement", 3916.7, TAS),
    e("sensor.tasmota_strom_current", None, None, "measurement", -127.0, TAS),
    e("sensor.tasmota_wifi_connect_count", None, None, None, 1.0, TAS),
    e("sensor.wechselrichter_ac_leistung", "W", "power", "measurement", 333.4, HOY),
    e("sensor.wechselrichter_ac_leistung_anzeige", "W", "power", "measurement", 333.4),
    e("sensor.wechselrichter_port_1_dc_leistung", "W", "power", "measurement", 154.3, HOY),
    e("sensor.wechselrichter_port_2_dc_leistung", "W", "power", "measurement", 200.4, HOY),
    e("sensor.wechselrichter_port_1_dc_leistung_anzeige", "W", "power", "measurement", 154.3),
    e("sensor.wechselrichter_port_1_dc_gesamtenergie", "Wh", "energy", "total_increasing", 430901, HOY),
    e("sensor.wechselrichter_port_2_dc_gesamtenergie", "Wh", "energy", "total_increasing", 407823, HOY),
    e("sensor.wechselrichter_port_1_dc_tagesenergie", "Wh", "energy", "total_increasing", 187, HOY),
    e("sensor.wechselrichter_pv_gesamtenergie", "kWh", "energy", "total", 754.4, HOY),
    e("sensor.wechselrichter_port_1_fehlercode", None, None, None, 0.0, HOY),
    e("sensor.dtu_ac_tagesenergie", "Wh", "energy", "total_increasing", 444, "DTU Hoymiles DTUBI"),
    e("sensor.pv_energie_jahr", "kWh", "energy", "total_increasing", 753.1),
    e("sensor.power_production_now_4", "W", "power", "measurement", 34, "Solar production forecast Forecast.Solar"),
    e("sensor.energy_production_today_4", "kWh", "energy", None, 0.25, "Solar production forecast Forecast.Solar"),
    e("sensor.shellyplug_ofen_energie", "kWh", "energy", "total_increasing", 118.8, "Shelly Plug S Gen3"),
    e("sensor.shellyplug_ofen_energieeinspeisung", "kWh", "energy", "total_increasing", 0.0, "Shelly Plug S Gen3"),
    e("sensor.shellyplug_ofen_leistung", "W", "power", "measurement", 71.4, "Shelly Plug S Gen3"),
    e("sensor.strom_verbrauch_gesamt_cost", "EUR", None, "total", 9000.0),
    e("sensor.aussen_temperatur", "°C", "temperature", "measurement", 4.0),
]


def test_suggestions_for_typical_home() -> None:
    assert suggest(HOME) == {
        "zaehler_bezug_kwh": ["sensor.strom_verbrauch_gesamt"],
        "zaehler_einspeisung_kwh": [],
        "netz_leistung_w": ["sensor.tasmota_strom_current"],
        "hausverbrauch_w": [
            "sensor.tasmota_strom_current",
            "sensor.wechselrichter_ac_leistung",
        ],
        "pv_leistung_w": [
            "sensor.wechselrichter_port_1_dc_leistung",
            "sensor.wechselrichter_port_2_dc_leistung",
        ],
        "pv_ertrag_kwh": [
            "sensor.wechselrichter_port_1_dc_gesamtenergie",
            "sensor.wechselrichter_port_2_dc_gesamtenergie",
        ],
        "wechselrichter_ertrag_kwh": ["sensor.wechselrichter_pv_gesamtenergie"],
    }


def test_suggestions_with_meter_export_counter() -> None:
    meter = "Stromzaehler Tasmota"
    ents = [
        e("sensor.sml_1_8_0", "kWh", "energy", "total_increasing", 1000, meter),
        e("sensor.sml_2_8_0", "kWh", "energy", "total_increasing", 200, meter),
        e("sensor.sml_16_7_0", "W", "power", "measurement", -50, meter),
    ]
    got = suggest(ents)
    assert got["zaehler_bezug_kwh"] == ["sensor.sml_1_8_0"]
    assert got["zaehler_einspeisung_kwh"] == ["sensor.sml_2_8_0"]
    assert got["netz_leistung_w"] == ["sensor.sml_16_7_0"]
    # no inverter: house consumption is just the grid power
    assert got["hausverbrauch_w"] == ["sensor.sml_16_7_0"]
    assert got["pv_leistung_w"] == []


def test_nothing_suggested_without_energy_devices() -> None:
    got = suggest([e("sensor.aussen_temperatur", "°C", "temperature", "measurement", 4)])
    assert all(v == [] for v in got.values())
    assert list(got) == [m.name for m in MEASUREMENTS]


def test_catalog_matches_hub_definition() -> None:
    assert [m.name for m in MEASUREMENTS if m.required] == ["zaehler_bezug_kwh"]
    assert BY_NAME["netz_leistung_w"].unit == "W"
    assert BY_NAME["netz_leistung_w"].interval == 10
    assert BY_NAME["pv_ertrag_kwh"].unit == "kWh"
    assert BY_NAME["pv_ertrag_kwh"].interval == 300


@pytest.mark.parametrize(
    ("kind", "unit", "factor"),
    [
        (POWER, "W", 1.0), (POWER, "kW", 1000.0), (POWER, None, 1.0), (POWER, "", 1.0),
        (ENERGY, "Wh", 0.001), (ENERGY, "kWh", 1.0), (ENERGY, "MWh", 1000.0),
        (POWER, "kWh", None), (ENERGY, "W", None), (POWER, "°C", None),
    ],
)
def test_unit_factor(kind, unit, factor) -> None:
    assert unit_factor(kind, unit) == factor


def test_combine_energy_sums_and_converts() -> None:
    assert combine(ENERGY, [(430901, "Wh"), (407823, "Wh")]) == 838.724
    assert combine(ENERGY, [(1.5, "MWh"), (500, "kWh")]) == 2000.0


def test_combine_energy_stops_on_missing_source() -> None:
    assert combine(ENERGY, [(430901, "Wh"), (None, "Wh")]) is None


def test_combine_power_treats_missing_source_as_zero() -> None:
    # night: inverter offline, house consumption = grid power
    assert combine(POWER, [(-127.0, None), (None, "W")]) == -127.0
    assert combine(POWER, [(-127.0, None), (333.4, "W")]) == 206.4
    assert combine(POWER, [(None, "W"), (None, "W")]) is None
    assert combine(POWER, [(1.2, "kW")]) == 1200.0


def test_migrate_options_moves_hub_names_into_mapping() -> None:
    old = {
        "sensors": ["sensor.eon", "sensor.pv", "sensor.temp"],
        "names": {
            "sensor.eon": "zaehler_bezug_kwh",
            "sensor.pv": "pv_leistung_w",
            "sensor.temp": "temperatur_aussen",
        },
        "intervals": {"sensor.eon": 60, "sensor.temp": 30},
        "heartbeat": 300,
    }
    new = migrate_options(old)
    assert new["mapping"] == {
        "zaehler_bezug_kwh": ["sensor.eon"],
        "pv_leistung_w": ["sensor.pv"],
    }
    assert new["sensors"] == ["sensor.temp"]
    assert new["names"] == {"sensor.temp": "temperatur_aussen"}
    assert new["intervals"] == {"sensor.temp": 30}
    assert new["heartbeat"] == 300
    assert migrate_options(new) == new  # idempotent


def test_counter_guard_holds_back_zero_and_drops() -> None:
    guard = CounterGuard(accept_after=3600)
    assert guard.check("bezug", 0.0, 0) == "zero"  # never sent, even as first value
    assert guard.check("bezug", 29474.65, 10) == "ok"
    assert guard.check("bezug", 0.0, 20) == "zero"  # reader restarts
    assert guard.check("bezug", 12.0, 30) == "drop"
    assert guard.check("bezug", 12.0, 40) == "held"
    assert guard.check("bezug", 29474.64995, 50) == "ok"  # rounding noise is no drop
    assert guard.last["bezug"] == 29474.65
    assert guard.check("bezug", 29474.66, 60) == "ok"


def test_counter_guard_accepts_new_meter_after_a_while() -> None:
    guard = CounterGuard(accept_after=3600)
    assert guard.check("bezug", 29474.0, 0) == "ok"
    assert guard.check("bezug", 3.0, 100) == "drop"
    assert guard.check("bezug", 3.1, 3699) == "held"
    assert guard.check("bezug", 3.2, 3700) == "reset"
    assert guard.check("bezug", 3.3, 3710) == "ok"
    assert guard.check("other", 5.0, 3710) == "ok"  # per measurement
