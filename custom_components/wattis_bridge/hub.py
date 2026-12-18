"""WattIs hub schema: measurement catalog, unit conversion and entity suggestions.

No Home Assistant imports, so everything here is unit-testable.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import re

POWER = "power"
ENERGY = "energy"

# Seconds between two publishes of one measurement (hub "Takt")
POWER_INTERVAL = 10
ENERGY_INTERVAL = 300

# source unit -> factor to the target unit of its kind
POWER_UNITS = {"W": 1.0, "kW": 1000.0, "MW": 1_000_000.0}
ENERGY_UNITS = {"Wh": 0.001, "kWh": 1.0, "MWh": 1000.0}
TARGET_UNIT = {POWER: "W", ENERGY: "kWh"}


@dataclass(frozen=True)
class Measurement:
    """One value of the WattIs hub."""

    name: str
    kind: str
    required: bool = False

    @property
    def unit(self) -> str:
        return TARGET_UNIT[self.kind]

    @property
    def interval(self) -> int:
        return POWER_INTERVAL if self.kind == POWER else ENERGY_INTERVAL


# Order = order in the setup form
MEASUREMENTS: tuple[Measurement, ...] = (
    Measurement("zaehler_bezug_kwh", ENERGY, required=True),
    Measurement("zaehler_einspeisung_kwh", ENERGY),
    Measurement("netz_leistung_w", POWER),
    Measurement("hausverbrauch_w", POWER),
    Measurement("pv_leistung_w", POWER),
    Measurement("pv_ertrag_kwh", ENERGY),
    Measurement("wechselrichter_ertrag_kwh", ENERGY),
)
BY_NAME: dict[str, Measurement] = {m.name: m for m in MEASUREMENTS}


def unit_factor(kind: str, unit: str | None) -> float | None:
    """Factor from a source unit to the target unit of kind.

    A missing unit is taken as the target unit (e.g. Tasmota SML values).
    None means the unit does not fit at all (e.g. a temperature).
    """
    if not unit:
        return 1.0
    table = POWER_UNITS if kind == POWER else ENERGY_UNITS
    return table.get(unit)


def kind_of_unit(unit: str | None) -> str | None:
    if unit in POWER_UNITS:
        return POWER
    if unit in ENERGY_UNITS:
        return ENERGY
    return None


# --- suggestions ---------------------------------------------------------


@dataclass(frozen=True)
class EntityInfo:
    """What the suggestion logic needs to know about one sensor."""

    entity_id: str
    name: str = ""
    unit: str | None = None
    device_class: str | None = None
    state_class: str | None = None
    value: float | None = None
    platform: str = ""
    device: str = ""  # device name, manufacturer and model joined
    device_id: str | None = None
    tokens: frozenset[str] = field(default=frozenset(), compare=False)


_SPLIT = re.compile(r"[^a-z0-9äöüß]+")

INVERTER_WORDS = {
    "wechselrichter", "inverter", "hoymiles", "opendtu", "ahoy", "ahoydtu", "dtu",
    "hms", "hmt", "fronius", "sma", "kostal", "growatt", "solaredge", "enphase",
    "deye", "sungrow", "huawei", "goodwe", "solax", "victron", "anker", "solix",
    "ecoflow", "apsystems", "envertech", "zendure",
}
METER_WORDS = {
    "tasmota", "sml", "zaehler", "zähler", "stromzaehler", "stromzähler", "meter",
    "smartmeter", "netz", "grid", "obis", "tibber", "pulse", "powerfox", "hichi",
    "discovergy", "inexogy", "eon", "netzbezug", "hausanschluss", "iometer",
    "3em", "pro3em", "em3", "emeter", "volkszaehler", "vzlogger", "edl21",
}
# weak hints: only count together with a total counter or meter device
WEAK_METER_WORDS = {"strom", "netz", "eon", "grid"}
PLUG_WORDS = {
    "plug", "steckdose", "zwischenstecker", "socket", "switch", "dimmer", "mss315",
    "mss310", "washdata", "relay", "relais", "outlet",
}
DC_WORDS = {"dc", "port", "string", "mppt", "panel", "modul", "eingang", "input"}
DAILY_WORDS = {
    "tages", "tagesenergie", "today", "heute", "daily", "day", "1d", "7d", "30d",
    "365d", "monat", "month", "jahr", "year", "woche", "week", "zyklus", "cycle",
    "letzten", "last", "stunde", "hour", "yesterday", "gestern", "resttag",
}
NEVER_WORDS = {
    "forecast", "prognose", "geschätzte", "geschaetzte", "estimated", "estimate",
    "cost", "kosten", "price", "preis", "compensation", "ftp", "garmin",
    "blindleistung", "var", "limit", "begrenzung",
}
COPY_WORDS = {"anzeige", "display", "v2", "copy", "kopie"}
IMPORT_WORDS = {"bezug", "import", "consumption", "verbrauch", "in", "1_8_0", "180"}
EXPORT_WORDS = {
    "einspeisung", "einspeis", "export", "feed", "out", "lieferung", "2_8_0", "280",
    "energieeinspeisung", "returned",
}
POWER_WORDS = {"power", "leistung", "watt", "current", "16_7_0", "1670", "curr"}
ENERGY_WORDS = {"energy", "energie", "total", "gesamt", "kwh", "zählerstand"}


def tokens_of(info: EntityInfo) -> frozenset[str]:
    text = " ".join(
        [info.entity_id.replace(".", " "), info.name, info.platform, info.device]
    ).lower()
    words = {w for w in _SPLIT.split(text) if w}
    # keep obis codes like 1_8_0 as one token
    words |= set(re.findall(r"\d_\d_\d", info.entity_id.lower()))
    # split compound German words that matter here
    for word in list(words):
        for part in ("einspeis", "leistung", "energie", "zaehler", "zähler", "bezug"):
            if part in word and word != part:
                words.add(part)
    return frozenset(words)


def _kind(info: EntityInfo, tokens: frozenset[str]) -> str | None:
    """power / energy / None; unit-less meter values are guessed from words."""
    kind = kind_of_unit(info.unit)
    if kind:
        return kind
    if info.device_class in (POWER, ENERGY):
        return info.device_class
    if info.unit:  # some other unit
        return None
    if tokens & (METER_WORDS | WEAK_METER_WORDS):
        if tokens & {"current", "curr", "16_7_0", "power", "leistung", "watt"}:
            return POWER
        if tokens & {"total", "1_8_0", "2_8_0", "zählerstand", "bezug", "einspeisung"}:
            return ENERGY
    return None


def _is_total(info: EntityInfo, tokens: frozenset[str]) -> bool:
    if tokens & DAILY_WORDS:
        return False
    return info.state_class in (None, "total", "total_increasing")


@dataclass
class _Cand:
    info: EntityInfo
    tokens: frozenset[str]
    kind: str
    score: float


def _candidates(entities: Iterable[EntityInfo]) -> list[_Cand]:
    result = []
    for info in entities:
        if info.entity_id.split(".", 1)[0] not in ("sensor", "input_number", "number"):
            continue
        tokens = tokens_of(info)
        if tokens & NEVER_WORDS:
            continue
        kind = _kind(info, tokens)
        if kind is None or info.value is None:
            continue
        score = 0.0
        if tokens & COPY_WORDS:
            score -= 2
        if info.unit:
            score += 1
        result.append(_Cand(info, tokens, kind, score))
    return result


def _best(cands: list[_Cand]) -> _Cand | None:
    if not cands:
        return None
    return max(cands, key=lambda c: (c.score, abs(c.info.value or 0)))


def _ids(cands: Iterable[_Cand]) -> list[str]:
    return [c.info.entity_id for c in cands]


def _inverter(c: _Cand) -> bool:
    return bool(c.tokens & INVERTER_WORDS)


def _meter(c: _Cand) -> bool:
    if _inverter(c) or c.tokens & PLUG_WORDS:
        return False
    return bool(c.tokens & (METER_WORDS | WEAK_METER_WORDS))


def _strong_meter(c: _Cand) -> bool:
    return bool(c.tokens & METER_WORDS - WEAK_METER_WORDS)


def _per_input(cands: list[_Cand]) -> list[_Cand]:
    """DC inputs of the inverter (summed); copies and aggregates are dropped."""
    ports = [
        c for c in cands
        if c.tokens & {"port", "string", "mppt", "eingang", "input"}
        or re.search(r"(?:^|_)(?:pv|dc)\d(?:_|$)", c.info.entity_id)
    ]
    ports = [c for c in ports if not c.tokens & COPY_WORDS]
    # one sensor per input: prefer the one with a unit, then the higher score
    by_input: dict[str, _Cand] = {}
    for c in ports:
        match = re.search(r"(port|string|mppt|eingang|input|pv|dc)_?(\d+)", c.info.entity_id)
        key = f"{c.info.device_id}:{match.group(2) if match else c.info.entity_id}"
        if key not in by_input or c.score > by_input[key].score:
            by_input[key] = c
    return list(by_input.values())


def suggest(entities: Iterable[EntityInfo]) -> dict[str, list[str]]:
    """Proposed source entities per hub measurement (empty list = nothing found)."""
    cands = _candidates(entities)
    power = [c for c in cands if c.kind == POWER]
    energy = [c for c in cands if c.kind == ENERGY and _is_total(c.info, c.tokens)]
    out: dict[str, list[str]] = {m.name: [] for m in MEASUREMENTS}

    # grid meter
    meter_energy = [c for c in energy if _meter(c)]
    imports = [c for c in meter_energy if not c.tokens & EXPORT_WORDS]
    for c in imports:
        if c.tokens & IMPORT_WORDS:
            c.score += 2
        if c.info.state_class == "total_increasing":
            c.score += 1
    best = _best(imports)
    if best:
        out["zaehler_bezug_kwh"] = [best.info.entity_id]
    exports = [c for c in meter_energy if c.tokens & EXPORT_WORDS]
    best = _best(exports)
    if best:
        out["zaehler_einspeisung_kwh"] = [best.info.entity_id]

    grid = [c for c in power if _meter(c) and not c.tokens & DC_WORDS]
    for c in grid:
        if _strong_meter(c):
            c.score += 2
        if c.info.value is not None and c.info.value < 0:
            c.score += 1  # only a grid meter goes negative
    best_grid = _best(grid)
    if best_grid:
        out["netz_leistung_w"] = [best_grid.info.entity_id]

    # inverter
    inv_power = [c for c in power if _inverter(c)]
    inv_energy = [c for c in energy if _inverter(c)]
    dc_power = _per_input([c for c in inv_power if c.tokens & DC_WORDS])
    out["pv_leistung_w"] = sorted(_ids(dc_power))
    dc_energy = _per_input([c for c in inv_energy if c.tokens & DC_WORDS])
    out["pv_ertrag_kwh"] = sorted(_ids(dc_energy))

    ac_energy = [c for c in inv_energy if not c.tokens & DC_WORDS]
    for c in ac_energy:
        if c.tokens & {"ac", "wechselrichter", "inverter"}:
            c.score += 1
        if c.tokens & {"gesamtenergie", "total", "gesamt", "yield", "ertrag"}:
            c.score += 1
    best = _best(ac_energy)
    if best:
        out["wechselrichter_ertrag_kwh"] = [best.info.entity_id]

    # house consumption: grid power + inverter AC power (WattIs definition)
    ac_power = [c for c in inv_power if not c.tokens & DC_WORDS]
    for c in ac_power:
        if c.tokens & {"ac", "wirkleistung"}:
            c.score += 1
        if c.tokens & {"wechselrichter", "inverter"}:
            c.score += 0.5
    best_ac = _best(ac_power)
    if best_grid:
        out["hausverbrauch_w"] = [best_grid.info.entity_id] + (
            [best_ac.info.entity_id] if best_ac else []
        )
    return out


def unitless(entity_ids: Iterable[str], units: Mapping[str, str | None]) -> list[str]:
    """Sources without a unit (their value is taken as the target unit)."""
    return [eid for eid in entity_ids if not units.get(eid)]


# --- combining sources -----------------------------------------------------


def combine(kind: str, readings: Iterable[tuple[float | None, str | None]]) -> float | None:
    """Sum of all sources in the target unit of kind, or None if nothing to send.

    Power: an unusable source counts as 0 (an inverter is offline at night),
    unless all sources are unusable. Energy: one unusable source stops the
    sum, since a counter must never drop.
    """
    total = 0.0
    usable = 0
    for value, unit in readings:
        factor = unit_factor(kind, unit)
        if value is None or factor is None:
            if kind == ENERGY:
                return None
            continue
        total += value * factor
        usable += 1
    if not usable:
        return None
    return round(total, 6)


# --- migration of 0.3.x hub options ---------------------------------------

CONF_MAPPING = "mapping"


def migrate_options(options: Mapping[str, object]) -> dict[str, object]:
    """Move named sensors whose name is a hub measurement into the mapping.

    Sensors with other names stay as extra sensors (sent unchanged as before).
    """
    result = dict(options)
    sensors = list(result.get("sensors") or [])  # type: ignore[arg-type]
    names = dict(result.get("names") or {})  # type: ignore[arg-type]
    mapping: dict[str, list[str]] = {
        k: list(v) for k, v in dict(result.get(CONF_MAPPING) or {}).items()  # type: ignore[arg-type]
    }
    rest = []
    for eid in sensors:
        name = names.get(eid)
        if name in BY_NAME:
            mapping.setdefault(name, [])
            if eid not in mapping[name]:
                mapping[name].append(eid)
            names.pop(eid)
        else:
            rest.append(eid)
    result[CONF_MAPPING] = mapping
    result["sensors"] = rest
    result["names"] = names
    intervals = dict(result.get("intervals") or {})  # type: ignore[arg-type]
    result["intervals"] = {k: v for k, v in intervals.items() if k in rest}
    return result


# --- meter readings must not go backwards --------------------------------

COUNTER_TOLERANCE = 0.0001  # kWh: rounding noise, not a drop
COUNTER_ACCEPT_AFTER = 6 * 3600  # s: a drop that lasts this long is a new meter


class CounterGuard:
    """Holds back meter readings that are lower than the last one sent.

    A meter reader that restarts often reports 0 or nothing useful for a
    moment; a hub storing that sees the counter fall to 0 and jump back,
    which breaks every daily or monthly sum. Lower readings are dropped,
    readings of 0 or less are never sent. If lower readings persist for
    COUNTER_ACCEPT_AFTER (meter replaced, counter reset), they become the
    new baseline.
    """

    def __init__(self, accept_after: float = COUNTER_ACCEPT_AFTER) -> None:
        self.accept_after = accept_after
        self.last: dict[str, float] = {}
        self.drop_since: dict[str, float] = {}

    def check(self, name: str, value: float, now: float) -> str:
        """'ok' (send), 'zero', 'drop' (first lower reading), 'held' or 'reset'."""
        if value <= 0:
            return "zero"
        last = self.last.get(name)
        if last is not None and value < last - COUNTER_TOLERANCE:
            since = self.drop_since.setdefault(name, now)
            if now - since < self.accept_after:
                return "drop" if since == now else "held"
            self.last[name] = value
            self.drop_since.pop(name, None)
            return "reset"
        self.last[name] = max(value, last or value)
        self.drop_since.pop(name, None)
        return "ok"
