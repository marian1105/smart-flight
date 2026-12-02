"""flight-deals MCP server — cheap-fare discovery via the Travelpayouts (Aviasales) Data API.

Prices come from Aviasales users' searches over the last ~48h (cached data), so
they are excellent for *finding* cheap dates/destinations but should be confirmed
with the flight-live server before buying.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

import httpx
from pydantic import Field

from mcp.server import MCPServer

from .common import (
    DEFAULT_CURRENCY,
    DEFAULT_ORIGIN,
    TTLCache,
    cache_key,
    env,
    minutes_to_hm,
)

API_BASE = "https://api.travelpayouts.com"
AUTOCOMPLETE_URL = "https://autocomplete.travelpayouts.com/places2"
AVIASALES_BASE = "https://www.aviasales.com"

_cache = TTLCache(ttl_seconds=1800)

mcp = MCPServer(
    name="flight-deals",
    title="Flight Deals (Travelpayouts / Aviasales)",
    instructions=(
        "Discover the cheapest periods and destinations. Use IATA codes (city or airport, "
        "e.g. BUH/OTP, LON, BCN). Use find_place to resolve names to codes. Prices are cached "
        "from recent searches (~48h) — always confirm with the flight-live server before buying."
    ),
)


class TravelpayoutsError(RuntimeError):
    pass


def _token() -> str:
    token = env("TRAVELPAYOUTS_TOKEN")
    if not token:
        raise TravelpayoutsError(
            "TRAVELPAYOUTS_TOKEN is not set. Add it to the project's .env file."
        )
    return token


def _link(path: str | None) -> str | None:
    if not path:
        return None
    url = path if path.startswith("http") else f"{AVIASALES_BASE}{path}"
    marker = env("TRAVELPAYOUTS_MARKER")
    if marker and "marker=" not in url:
        url += ("&" if "?" in url else "?") + f"marker={marker}"
    return url


def _get(path: str, params: dict[str, Any]) -> dict[str, Any]:
    clean = {k: v for k, v in params.items() if v is not None and v != ""}
    key = cache_key(path, sorted(clean.items()))
    cached = _cache.get(key)
    if cached is not None:
        return cached
    try:
        resp = httpx.get(
            f"{API_BASE}{path}",
            params=clean,
            headers={"X-Access-Token": _token(), "Accept-Encoding": "gzip"},
            timeout=30,
        )
    except httpx.HTTPError as exc:
        raise TravelpayoutsError(f"Network error calling Travelpayouts: {exc}") from exc
    if resp.status_code == 401:
        raise TravelpayoutsError("Travelpayouts rejected the token (401). Check TRAVELPAYOUTS_TOKEN.")
    if resp.status_code == 429:
        raise TravelpayoutsError("Travelpayouts rate limit hit (429). Wait a minute and retry.")
    if resp.status_code >= 400:
        raise TravelpayoutsError(f"Travelpayouts HTTP {resp.status_code}: {resp.text[:300]}")
    data = resp.json()
    if isinstance(data, dict) and data.get("success") is False:
        raise TravelpayoutsError(f"Travelpayouts error: {data.get('error') or data}")
    _cache.set(key, data)
    return data


def _fare(item: dict[str, Any], currency: str) -> dict[str, Any]:
    return {
        "origin": item.get("origin_airport") or item.get("origin"),
        "destination": item.get("destination_airport") or item.get("destination"),
        "destination_city": item.get("destination"),
        "price": item.get("price") if item.get("price") is not None else item.get("value"),
        "currency": currency,
        "airline": item.get("airline"),
        "flight_number": item.get("flight_number"),
        "departure_at": item.get("departure_at") or item.get("depart_date"),
        "return_at": item.get("return_at") or item.get("return_date"),
        "stops_outbound": item.get("transfers", item.get("number_of_changes")),
        "stops_return": item.get("return_transfers"),
        "duration_outbound": minutes_to_hm(item.get("duration_to") or item.get("duration")),
        "duration_return": minutes_to_hm(item.get("duration_back") or None),
        "link": _link(item.get("link")),
    }


def _error(exc: Exception) -> dict[str, Any]:
    return {"success": False, "error": str(exc)}


# --------------------------------------------------------------------------- tools


@mcp.tool()
def find_place(
    query: Annotated[str, Field(description="City or airport name, e.g. 'Bucuresti', 'Londra', 'Bergamo'")],
    locale: Annotated[str, Field(description="Language for names: 'ro' or 'en'")] = "ro",
) -> dict[str, Any]:
    """Resolve a city/airport name to IATA codes (no token needed)."""
    try:
        resp = httpx.get(
            AUTOCOMPLETE_URL,
            params=[("term", query), ("locale", locale), ("types[]", "city"), ("types[]", "airport")],
            timeout=15,
        )
        resp.raise_for_status()
        places = [
            {
                "code": p.get("code"),
                "type": p.get("type"),
                "name": p.get("name"),
                "city": p.get("city_name") or p.get("name"),
                "country": p.get("country_name"),
            }
            for p in resp.json()[:10]
        ]
        return {"success": True, "places": places}
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@mcp.tool()
def cheapest_fares(
    origin: Annotated[str, Field(description="Origin IATA code (city or airport)")] = DEFAULT_ORIGIN,
    destination: Annotated[
        str | None, Field(description="Destination IATA code. Leave empty to search ALL destinations")
    ] = None,
    departure: Annotated[
        str | None, Field(description="Departure month 'YYYY-MM' or exact date 'YYYY-MM-DD'")
    ] = None,
    return_date: Annotated[
        str | None, Field(description="Return month 'YYYY-MM' or date 'YYYY-MM-DD' (round trip only)")
    ] = None,
    one_way: Annotated[bool, Field(description="True for one-way, False for round trip")] = True,
    direct_only: bool = False,
    currency: str = DEFAULT_CURRENCY,
    limit: Annotated[int, Field(ge=1, le=100)] = 15,
) -> dict[str, Any]:
    """Cheapest recently-seen fares for a route (or from an origin to anywhere), sorted by price."""
    try:
        data = _get(
            "/aviasales/v3/prices_for_dates",
            {
                "origin": origin.upper(),
                "destination": destination.upper() if destination else None,
                "departure_at": departure,
                "return_at": None if one_way else return_date,
                "one_way": str(one_way).lower(),
                "direct": str(direct_only).lower(),
                "currency": currency.lower(),
                "sorting": "price",
                "unique": "true" if not destination else "false",
                "limit": limit,
            },
        )
        cur = (data.get("currency") or currency).upper()
        fares = [_fare(i, cur) for i in data.get("data", [])]
        return {"success": True, "count": len(fares), "fares": fares, "source": "travelpayouts (cached ~48h)"}
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@mcp.tool()
def price_calendar(
    origin: Annotated[str, Field(description="Origin IATA code")] = DEFAULT_ORIGIN,
    destination: Annotated[str, Field(description="Destination IATA code")] = "",
    month: Annotated[str, Field(description="Month to scan, 'YYYY-MM'")] = "",
    return_month: Annotated[
        str | None, Field(description="Return month 'YYYY-MM' for round trips; empty = one-way")
    ] = None,
    direct_only: bool = False,
    currency: str = DEFAULT_CURRENCY,
) -> dict[str, Any]:
    """Cheapest price for EACH departure day of a month on a route — find the cheapest day."""
    if not destination or not month:
        return _error(ValueError("destination and month (YYYY-MM) are required"))
    try:
        data = _get(
            "/aviasales/v3/grouped_prices",
            {
                "origin": origin.upper(),
                "destination": destination.upper(),
                "departure_at": month,
                "return_at": return_month,
                "group_by": "departure_at",
                "direct": str(direct_only).lower(),
                "currency": currency.lower(),
            },
        )
        cur = (data.get("currency") or currency).upper()
        days = sorted(
            (_fare(v, cur) | {"day": k} for k, v in (data.get("data") or {}).items()),
            key=lambda f: f["day"],
        )
        cheapest = min(days, key=lambda f: f["price"] or 1e12) if days else None
        return {
            "success": True,
            "days_with_prices": len(days),
            "cheapest_day": cheapest,
            "calendar": days,
            "note": "Days missing from the calendar had no recent searches, not necessarily no flights.",
        }
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@mcp.tool()
def cheapest_months(
    origin: Annotated[str, Field(description="Origin IATA code")] = DEFAULT_ORIGIN,
    destination: Annotated[str, Field(description="Destination IATA code")] = "",
    direct_only: bool = False,
    currency: str = DEFAULT_CURRENCY,
) -> dict[str, Any]:
    """Cheapest fare per month for a route over the coming year — find the cheapest month."""
    if not destination:
        return _error(ValueError("destination is required"))
    try:
        data = _get(
            "/aviasales/v3/grouped_prices",
            {
                "origin": origin.upper(),
                "destination": destination.upper(),
                "group_by": "month",
                "direct": str(direct_only).lower(),
                "currency": currency.lower(),
            },
        )
        cur = (data.get("currency") or currency).upper()
        months = sorted(
            (_fare(v, cur) | {"month": k} for k, v in (data.get("data") or {}).items()),
            key=lambda f: f["month"],
        )
        cheapest = min(months, key=lambda f: f["price"] or 1e12) if months else None
        return {"success": True, "cheapest_month": cheapest, "months": months}
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@mcp.tool()
def special_offers(
    origin: Annotated[str, Field(description="Origin IATA code")] = DEFAULT_ORIGIN,
    destination: Annotated[str | None, Field(description="Optional destination IATA code")] = None,
    currency: str = DEFAULT_CURRENCY,
) -> dict[str, Any]:
    """Current special offers / unusually low fares departing from an origin."""
    try:
        data = _get(
            "/aviasales/v3/get_special_offers",
            {
                "origin": origin.upper(),
                "destination": destination.upper() if destination else None,
                "currency": currency.lower(),
            },
        )
        cur = (data.get("currency") or currency).upper()
        offers = sorted(
            (_fare(i, cur) for i in data.get("data", [])), key=lambda f: f["price"] or 1e12
        )
        return {"success": True, "count": len(offers), "offers": offers}
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
