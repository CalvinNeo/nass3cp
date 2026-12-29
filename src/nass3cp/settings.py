"""Client-side nathole tunnel settings applied to newly created holes."""

import json
import os
from pathlib import Path
from typing import Any, Dict

from .errors import ConfigError


STRATEGIES = ("predict", "fanout")
# name -> (default, low). There is no upper bound here: a value that a layer below
# cannot honour is clamped there and reported in the tunnel log. The defaults match
# the service defaults, except rate_kib, which this client has always sent as 0 (no
# pacing cap).
NUMBERS = {
    "fanout": (32, 1),
    "pps": (200, 1),
    "rate_kib": (0, 0),
    "port_min": (1024, 1),
    "port_max": (65535, 4),
    # Preferred transport values for what this client sends. Both peers exchange their
    # receive limits when a tunnel starts and the smaller value wins, so raising one
    # side alone never sends packets the other side would drop.
    "chunk": (1200, 500),
    "window": (1024, 16),
    "queue": (512, 64),
    "credit": (0, 0),
}
MIN_FIXED_CREDIT = 65536
PORT_LIMIT = 65535
SETTINGS_LIMIT = 64 * 1024


def settings_path() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        return base / "nass3cp" / "settings.json"
    base = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state")))
    return base / "nass3cp" / "settings.json"


def defaults() -> Dict[str, Any]:
    values: Dict[str, Any] = {"strategy": "predict", "probes": []}
    for name, (default, _low) in NUMBERS.items():
        values[name] = default
    return values


def describe() -> Dict[str, Any]:
    """Lower bounds and defaults for the settings dialog."""
    return {
        "strategies": list(STRATEGIES),
        "numbers": {name: {"default": default, "min": low} for name, (default, low) in NUMBERS.items()},
    }


def _endpoint(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 64:
        raise ConfigError("probes must be three IPv4:port endpoints")
    host, separator, port = value.rpartition(":")
    if not separator or not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ConfigError("probes must be three IPv4:port endpoints")
    parts = host.split(".")
    if len(parts) != 4 or not all(part.isdigit() and str(int(part)) == part and 0 <= int(part) <= 255
                                  for part in parts):
        raise ConfigError("probes must be three IPv4:port endpoints")
    return "%s:%d" % (host, int(port))


def validate(body: Any) -> Dict[str, Any]:
    """Return a complete, validated settings mapping."""
    if not isinstance(body, dict):
        raise ConfigError("settings must be a JSON object")
    values = defaults()
    strategy = body.get("strategy", values["strategy"])
    if strategy not in STRATEGIES:
        raise ConfigError("unknown nathole strategy")
    values["strategy"] = strategy
    for name, (_default, low) in NUMBERS.items():
        if name not in body:
            continue
        item = body[name]
        if isinstance(item, bool) or not isinstance(item, int) or item < low:
            raise ConfigError("%s must be a whole number of at least %d" % (name, low))
        if name == "credit" and 0 < item < MIN_FIXED_CREDIT:
            raise ConfigError("credit must be 0 (automatic) or at least %d" % MIN_FIXED_CREDIT)
        values[name] = item
    for name in ("port_min", "port_max"):
        if values[name] > PORT_LIMIT:
            raise ConfigError("%s must be at most %d" % (name, PORT_LIMIT))
    if values["port_max"] - values["port_min"] < 3:
        raise ConfigError("the port range is too small")
    probes = body.get("probes", values["probes"])
    if isinstance(probes, str):
        probes = [item.strip() for item in probes.split(",") if item.strip()]
    if probes is None or probes == [] or probes == "":
        values["probes"] = []
    else:
        if not isinstance(probes, list) or len(probes) != 3:
            raise ConfigError("probes need exactly three IPv4:port endpoints")
        parsed = [_endpoint(item) for item in probes]
        if len(set(parsed)) != 3:
            raise ConfigError("the three probes must be distinct")
        values["probes"] = parsed
    return values


def load() -> Dict[str, Any]:
    try:
        raw = settings_path().read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return defaults()
    if len(raw) > SETTINGS_LIMIT:
        return defaults()
    try:
        return validate(json.loads(raw))
    except (ValueError, ConfigError):
        return defaults()


def save(values: Dict[str, Any]) -> Dict[str, Any]:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(values, ensure_ascii=True, sort_keys=True), encoding="utf-8")
    os.replace(str(temporary), str(path))
    return values


def apply_to_peer(peer: Dict[str, Any]) -> Dict[str, Any]:
    """Add the stored tunnel options to one service peer entry."""
    values = load()
    peer["strategy"] = values["strategy"]
    for name in NUMBERS:
        if name == "credit" and not values[name]:
            peer.pop(name, None)
            continue
        peer[name] = values[name]
    if values["probes"]:
        peer["probes"] = list(values["probes"])
    return peer
