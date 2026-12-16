"""Pure helper logic without Home Assistant imports (unit-testable)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import json
import math
import re
from typing import Any

SITE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
PREFIX_RE = re.compile(r"^[a-z0-9][a-z0-9_/-]{0,63}$")
NAME_RE = re.compile(r"^[a-z0-9_]{1,64}$")

_ON_OFF = {"on": "turn_on", "off": "turn_off", "toggle": "toggle"}

# Whitelist: domain -> {command name -> HA service}
ALLOWED_COMMANDS: dict[str, dict[str, str]] = {
    "light": _ON_OFF,
    "switch": _ON_OFF,
    "climate": {"set_temperature": "set_temperature"},
}


class CommandError(Exception):
    """Command rejected; reason is sent back in the ack message."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Command:
    """A validated command payload."""

    cmd: str
    value: float | None
    ts: float


def slugify(text: str) -> str:
    """Lowercase, keep a-z 0-9 and underscore."""
    slug = re.sub(r"[^a-z0-9_]+", "_", text.lower()).strip("_")
    return slug or "entity"


def build_alias_map(
    entity_ids: list[str], overrides: dict[str, str] | None = None
) -> dict[str, str]:
    """Return alias -> entity_id.

    Valid, unique overrides win. All others get their object id, suffixed on clashes.
    """
    overrides = overrides or {}
    ids = sorted(set(entity_ids))
    result: dict[str, str] = {}
    for entity_id in ids:
        name = overrides.get(entity_id)
        if name and NAME_RE.match(name) and name not in result:
            result[name] = entity_id
    named = set(result.values())
    for entity_id in ids:
        if entity_id in named:
            continue
        domain, _, object_id = entity_id.partition(".")
        alias = slugify(object_id)
        if alias in result:
            alias = f"{alias}_{slugify(domain)}"
        base, counter = alias, 2
        while alias in result:
            alias = f"{base}_{counter}"
            counter += 1
        result[alias] = entity_id
    return result


def iso_utc(ts: float) -> str:
    """Unix time as ISO 8601 UTC with Z, e.g. 2026-12-16T11:30:00Z."""
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
    )


def parse_command(payload: str | bytes, now: float, ttl: float) -> Command:
    """Parse and validate a command payload (JSON with cmd and ts)."""
    try:
        data = json.loads(payload)
    except (TypeError, ValueError) as err:
        raise CommandError("invalid_json") from err
    if not isinstance(data, dict):
        raise CommandError("invalid_json")

    cmd = data.get("cmd")
    if not isinstance(cmd, str):
        raise CommandError("missing_cmd")

    ts = data.get("ts")
    if not _is_number(ts):
        raise CommandError("missing_ts")
    if abs(now - ts) > ttl:
        raise CommandError("ts_out_of_range")

    value = data.get("value")
    if value is not None and not _is_number(value):
        raise CommandError("invalid_value")

    return Command(
        cmd=cmd.lower(),
        value=float(value) if value is not None else None,
        ts=float(ts),
    )


def resolve_command(
    domain: str, command: Command, climate_min: float, climate_max: float
) -> tuple[str, dict[str, Any]]:
    """Map a command to (service, extra service data) or raise CommandError."""
    allowed = ALLOWED_COMMANDS.get(domain)
    if allowed is None or command.cmd not in allowed:
        raise CommandError("cmd_not_allowed")
    service = allowed[command.cmd]

    if domain == "climate":
        if command.value is None:
            raise CommandError("missing_value")
        if not climate_min <= command.value <= climate_max:
            raise CommandError("out_of_range")
        return service, {"temperature": command.value}

    return service, {}


def cloudflare_headers(client_id: str | None, secret: str | None) -> dict[str, str] | None:
    """Cloudflare Access service token headers, or None if not both are set."""
    client_id = (client_id or "").strip()
    secret = (secret or "").strip()
    if not client_id or not secret:
        return None
    return {"CF-Access-Client-Id": client_id, "CF-Access-Client-Secret": secret}
