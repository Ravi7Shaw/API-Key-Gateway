"""The customer's saved settings: base address and current key, in a file only its owner can read."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DEFAULT_DIR = Path.home() / ".quotes-client"


def load(config_dir: Path = DEFAULT_DIR) -> dict[str, str] | None:
    path = config_dir / "config.json"
    if not path.exists():
        return None
    data: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("api_key"), str):
        return None
    return {"base_url": str(data.get("base_url", "")), "api_key": str(data["api_key"])}


def save(base_url: str, api_key: str, config_dir: Path = DEFAULT_DIR) -> Path:
    """Write the settings with owner-only permissions. The key is never printed by this function."""
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = config_dir / "config.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"base_url": base_url, "api_key": api_key}, handle, indent=2)
    os.chmod(path, 0o600)
    return path
