from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict

DEFAULTS: Dict[str, Any] = {
    "name": "Bedroom Light",
    "address": None,
    "color_temperature": True,
    "color": False,
    "strips": [],  # ELK-BLEDOM LED strips: [{"name": "LED Strip", "address": "BE:27:..."}]
    "ble": {"connect_timeout": 20, "poll_interval": 30, "command_ttl": 10, "max_backoff": 60},
    "homekit": {"enabled": True, "port": 51826, "state_file": "hueconnector.state", "pincode": None, "homes": []},
    "http": {"enabled": False, "host": "0.0.0.0", "port": 8080, "token": None},
    "alexa": {"enabled": False, "host": "0.0.0.0", "port": 80, "advertise_ip": None, "advertise_port": 80},
}


def _merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: str) -> Dict[str, Any]:
    cfg_path = Path(path).expanduser().resolve()
    cfg = _merge(DEFAULTS, json.loads(cfg_path.read_text()))
    if not cfg["address"]:
        raise SystemExit(f"{cfg_path}: set \"address\" to the bulb's Bluetooth MAC (see `hueconnector scan`)")
    for i, strip in enumerate(cfg["strips"]):
        if not strip.get("address"):
            raise SystemExit(f"{cfg_path}: strips[{i}] needs an \"address\"")
        strip.setdefault("name", "LED Strip" if i == 0 else f"LED Strip {i + 1}")
    hk = cfg["homekit"]
    # One entry per Apple Home that pairs separately. Without "homes", the
    # top-level port/state_file/pincode describe the single pairing.
    homes = hk["homes"] or [{}]
    resolved = []
    for i, home in enumerate(homes):
        h = {"port": hk["port"] + i, "state_file": None, "pincode": hk["pincode"] if i == 0 else None, "name": cfg["name"]}
        h.update(home)
        if not h["state_file"]:
            stem = Path(hk["state_file"])
            h["state_file"] = str(stem) if i == 0 else f"{stem.stem}-{i + 1}{stem.suffix}"
        state_file = Path(h["state_file"]).expanduser()
        if not state_file.is_absolute():
            state_file = cfg_path.parent / state_file
        h["state_file"] = str(state_file)
        resolved.append(h)
    ports = [h["port"] for h in resolved]
    files = [h["state_file"] for h in resolved]
    if len(set(ports)) != len(ports) or len(set(files)) != len(files):
        raise SystemExit(f"{cfg_path}: each entry in homekit.homes needs its own port and state_file")
    hk["homes"] = resolved
    hk["state_file"] = resolved[0]["state_file"]
    return cfg
