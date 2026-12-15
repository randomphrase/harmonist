"""Read the startup settings before importing the application or Pydantic.

Docker needs the bind address early enough to queue connections during imports.
The listener and the application use the same copy of the file.
"""

import os
import tomllib
from pathlib import Path
from typing import Any

DEFAULT_PORT = 8000


def _config_dir() -> Path:
    if "HARMONIST_CONFIG_DIR" in os.environ:
        return Path(os.environ["HARMONIST_CONFIG_DIR"])
    if Path("/config").is_dir():
        return Path("/config")
    return Path.home() / ".config" / "harmonist"


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}  # The file is optional on first start.
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path}: {exc.msg} (line {exc.lineno}, column {exc.colno})") from None


def read() -> dict[str, Any]:
    directory = _config_dir()
    data = _load_toml(directory / "harmonist.toml")
    for section in ("paths", "server"):
        if not isinstance(data.setdefault(section, {}), dict):
            raise TypeError(f"{section} must be a TOML table")
    data["paths"]["config_dir"] = str(directory)
    server = data["server"]
    if "HARMONIST_HOST" in os.environ:
        server["host"] = os.environ["HARMONIST_HOST"]
    if "HARMONIST_PORT" in os.environ:
        server["port"] = os.environ["HARMONIST_PORT"]
    return data
