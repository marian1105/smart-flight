"""Shared helpers: config loading and a tiny TTL cache."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Load the project's .env regardless of the working directory the MCP host uses.
load_dotenv(PROJECT_ROOT / ".env", override=False)

# httpx logs full request URLs at INFO level — SerpApi puts the API key in the query
# string, so keep these logs quiet to avoid leaking secrets into MCP host logs.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)


def env(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


DEFAULT_CURRENCY = (env("DEFAULT_CURRENCY", "EUR") or "EUR").upper()
DEFAULT_ORIGIN = (env("DEFAULT_ORIGIN", "OTP") or "OTP").upper()
DEFAULT_LANGUAGE = env("DEFAULT_LANGUAGE", "ro") or "ro"
DEFAULT_COUNTRY = env("DEFAULT_COUNTRY", "ro") or "ro"


class TTLCache:
    """Minimal in-memory cache so repeated questions don't burn API credits."""

    def __init__(self, ttl_seconds: int = 1800, max_items: int = 256) -> None:
        self.ttl = ttl_seconds
        self.max_items = max_items
        self._data: dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> Any | None:
        item = self._data.get(key)
        if not item:
            return None
        expires, value = item
        if expires < time.time():
            self._data.pop(key, None)
            return None
        return value

    def set(self, key: str, value: Any) -> None:
        if len(self._data) >= self.max_items:
            oldest = min(self._data, key=lambda k: self._data[k][0])
            self._data.pop(oldest, None)
        self._data[key] = (time.time() + self.ttl, value)


def cache_key(*parts: Any) -> str:
    return "|".join("" if p is None else str(p) for p in parts)


def minutes_to_hm(minutes: int | float | None) -> str | None:
    if minutes is None:
        return None
    m = int(minutes)
    return f"{m // 60}h{m % 60:02d}m"
