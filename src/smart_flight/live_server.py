"""flight-live MCP server — real-time Google Flights prices.

Sources:
  * SerpApi Google Flights engine (paid credits, official & stable, adds price insights)
  * fli (free, reverse-engineered Google Flights client) — used as fallback and for
    date-grid / explore searches, which would cost many SerpApi credits.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

import httpx
from pydantic import Field

from mcp.server import MCPServer

from fli.mcp.server import (  # reuse fli's well-tested search pipeline
    DateSearchParams,
    ExploreSearchParams,
    FlightSearchParams,
    _execute_date_search,
    _execute_explore_search,
    _execute_flight_search,
    _find_airports_impl,
)

from .common import (
    DEFAULT_COUNTRY,
    DEFAULT_CURRENCY,
    DEFAULT_LANGUAGE,
    DEFAULT_ORIGIN,
    TTLCache,
    cache_key,
    env,
    minutes_to_hm,
)

SERPAPI_URL = "https://serpapi.com/search.json"
SERPAPI_ACCOUNT_URL = "https://serpapi.com/account.json"

_serp_cache = TTLCache(ttl_seconds=1800)  # SerpApi credits are precious
_fli_cache = TTLCache(ttl_seconds=900)

Stops = Literal["ANY", "NON_STOP", "ONE_STOP", "TWO_PLUS_STOPS"]
Cabin = Literal["ECONOMY", "PREMIUM_ECONOMY", "BUSINESS", "FIRST"]
Source = Literal["auto", "serpapi", "fli"]

_SERP_STOPS = {"ANY": 0, "NON_STOP": 1, "ONE_STOP": 2, "TWO_PLUS_STOPS": 3}
_SERP_CABIN = {"ECONOMY": 1, "PREMIUM_ECONOMY": 2, "BUSINESS": 3, "FIRST": 4}

mcp = MCPServer(
    name="flight-live",
    title="Flight Live Prices (Google Flights)",
    instructions=(
        "Real-time Google Flights prices. Use search_flights to confirm exact prices for a route "
        "and date; cheapest_dates to scan a date range for the cheapest day; explore_destinations "
        "to find the cheapest places to fly from an origin. Use IATA airport codes; "
        "comma-separate several airports (e.g. 'OTP,CLJ'). Prices are live but not guaranteed "
        "until booked."
    ),
)


def _jsonable(obj: Any) -> Any:
    return json.loads(json.dumps(obj, default=str))


# --------------------------------------------------------------------------- SerpApi


class SerpApiError(RuntimeError):
    pass


def _serp_key() -> str | None:
    return env("SERPAPI_API_KEY")


def _serp_segment(seg: dict[str, Any]) -> dict[str, Any]:
    dep, arr = seg.get("departure_airport", {}), seg.get("arrival_airport", {})
    return {
        "from": dep.get("id"),
        "from_name": dep.get("name"),
        "to": arr.get("id"),
        "to_name": arr.get("name"),
        "departs": dep.get("time"),
        "arrives": arr.get("time"),
        "airline": seg.get("airline"),
        "flight_number": seg.get("flight_number"),
        "duration": minutes_to_hm(seg.get("duration")),
        "aircraft": seg.get("airplane"),
        "overnight": seg.get("overnight"),
    }


def _serp_option(opt: dict[str, Any], currency: str, search_url: str | None) -> dict[str, Any]:
    segs = opt.get("flights", [])
    return {
        "source": "serpapi",
        "price": opt.get("price"),
        "currency": currency,
        "airlines": sorted({s.get("airline") for s in segs if s.get("airline")}),
        "stops": max(len(segs) - 1, 0),
        "total_duration": minutes_to_hm(opt.get("total_duration")),
        "segments": [_serp_segment(s) for s in segs],
        "layovers": [
            {"airport": lo.get("id"), "duration": minutes_to_hm(lo.get("duration")), "overnight": lo.get("overnight")}
            for lo in opt.get("layovers", [])
        ],
        "booking_url": search_url,
    }


def _serpapi_search(
    origin: str,
    destination: str,
    departure_date: str,
    return_date: str | None,
    adults: int,
    max_stops: Stops,
    cabin: Cabin,
    currency: str,
    max_price: int | None,
) -> dict[str, Any]:
    key = _serp_key()
    if not key:
        raise SerpApiError("SERPAPI_API_KEY is not set")
    params: dict[str, Any] = {
        "engine": "google_flights",
        "departure_id": origin.upper().replace(" ", ""),
        "arrival_id": destination.upper().replace(" ", ""),
        "outbound_date": departure_date,
        "type": 1 if return_date else 2,
        "currency": currency.upper(),
        "hl": "en",
        "gl": DEFAULT_COUNTRY,
        "adults": adults,
        "travel_class": _SERP_CABIN[cabin],
        "stops": _SERP_STOPS[max_stops],
        "sort_by": 2,  # price
    }
    if return_date:
        params["return_date"] = return_date
    if max_price:
        params["max_price"] = max_price

    ck = cache_key(sorted(params.items()))
    cached = _serp_cache.get(ck)
    if cached is not None:
        return cached | {"cached": True}

    try:
        resp = httpx.get(SERPAPI_URL, params=params | {"api_key": key}, timeout=60)
    except httpx.HTTPError as exc:
        raise SerpApiError(f"Network error calling SerpApi: {exc}") from exc
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    if resp.status_code >= 400 or data.get("error"):
        raise SerpApiError(data.get("error") or f"SerpApi HTTP {resp.status_code}")

    cur = currency.upper()
    url = (data.get("search_metadata") or {}).get("google_flights_url")
    options = [_serp_option(o, cur, url) for o in data.get("best_flights", []) + data.get("other_flights", [])]
    options.sort(key=lambda o: o["price"] if o["price"] is not None else 1e12)

    pi = data.get("price_insights") or {}
    insights = None
    if pi:
        history = pi.get("price_history") or []
        insights = {
            "lowest_price": pi.get("lowest_price"),
            "price_level": pi.get("price_level"),  # low / typical / high
            "typical_price_range": pi.get("typical_price_range"),
            "history_min": min((p[1] for p in history), default=None),
            "history_max": max((p[1] for p in history), default=None),
        }
    result = {
        "success": True,
        "source": "serpapi",
        "count": len(options),
        "flights": options,
        "price_insights": insights,
        "google_flights_url": url,
    }
    if return_date:
        result["note"] = "Prices are for the full round trip; segments shown are the outbound flight."
    _serp_cache.set(ck, result)
    return result


# --------------------------------------------------------------------------- fli


def _fli_flight(f: dict[str, Any]) -> dict[str, Any]:
    legs = f.get("legs", [])
    return {
        "source": "fli",
        "price": f.get("price"),
        "currency": f.get("currency"),
        "airlines": sorted({l.get("airline") for l in legs if l.get("airline")}),
        "segments": [
            {
                "from_name": l.get("departure_airport_name") or l.get("departure_airport"),
                "to_name": l.get("arrival_airport_name") or l.get("arrival_airport"),
                "departs": l.get("departure_time"),
                "arrives": l.get("arrival_time"),
                "airline": l.get("airline"),
                "flight_number": f"{l.get('airline_code', '')} {l.get('flight_number', '')}".strip(),
                "duration": minutes_to_hm(l.get("duration")),
                "aircraft": l.get("aircraft"),
            }
            for l in legs
        ],
        "layovers": f.get("layovers"),
        "self_transfer": f.get("self_transfer"),
        "booking_url": f.get("booking_url"),
    }


def _fli_search(
    origin: str,
    destination: str,
    departure_date: str,
    return_date: str | None,
    adults: int,
    max_stops: Stops,
    cabin: Cabin,
    currency: str,
    max_price: int | None,
    limit: int,
) -> dict[str, Any]:
    params = FlightSearchParams(
        origin=origin,
        destination=destination,
        departure_date=departure_date,
        return_date=return_date,
        passengers=adults,
        max_stops=max_stops,
        cabin_class=cabin,
        sort_by="CHEAPEST",
        currency=currency.upper(),
        top_n=max(limit, 5),
    )
    ck = cache_key(params.model_dump_json())
    cached = _fli_cache.get(ck)
    if cached is not None:
        return cached | {"cached": True}
    raw = _jsonable(_execute_flight_search(params))
    if not raw.get("success"):
        raise RuntimeError(raw.get("error") or "fli search failed")
    flights = [_fli_flight(f) for f in raw.get("flights", [])]
    if max_price:
        flights = [f for f in flights if f["price"] is not None and f["price"] <= max_price]
    flights.sort(key=lambda f: f["price"] if f["price"] is not None else 1e12)
    result = {
        "success": True,
        "source": "fli",
        "count": len(flights),
        "flights": flights,
        "price_insights": None,
        "google_flights_url": raw.get("booking_url"),
    }
    if return_date:
        result["note"] = "Prices are for the full round trip; segments include outbound and return."
    _fli_cache.set(ck, result)
    return result


# --------------------------------------------------------------------------- tools


@mcp.tool()
def search_flights(
    origin: Annotated[str, Field(description="Origin IATA airport code(s), comma-separated, e.g. 'OTP' or 'OTP,CLJ'")] = DEFAULT_ORIGIN,
    destination: Annotated[str, Field(description="Destination IATA airport code(s), e.g. 'BCN' or 'BGY,MXP,LIN'")] = "",
    departure_date: Annotated[str, Field(description="Outbound date YYYY-MM-DD")] = "",
    return_date: Annotated[str | None, Field(description="Return date YYYY-MM-DD; empty = one-way")] = None,
    adults: Annotated[int, Field(ge=1, le=9)] = 1,
    max_stops: Stops = "ANY",
    cabin: Cabin = "ECONOMY",
    currency: str = DEFAULT_CURRENCY,
    max_price: Annotated[int | None, Field(description="Drop results above this price")] = None,
    limit: Annotated[int, Field(ge=1, le=30, description="Max flights returned")] = 10,
    source: Annotated[
        Source,
        Field(description="'auto' = SerpApi if key configured else fli (falls back on error); 'serpapi' or 'fli' to force"),
    ] = "auto",
) -> dict[str, Any]:
    """Live Google Flights prices for a specific route and date, cheapest first."""
    if not destination or not departure_date:
        return {"success": False, "error": "destination and departure_date are required"}

    args = (origin, destination, departure_date, return_date, adults, max_stops, cabin, currency, max_price)
    errors: list[str] = []

    order: list[str]
    if source == "serpapi":
        order = ["serpapi"]
    elif source == "fli":
        order = ["fli"]
    else:
        order = ["serpapi", "fli"] if _serp_key() else ["fli"]

    for src in order:
        try:
            result = _serpapi_search(*args) if src == "serpapi" else _fli_search(*args, limit)
            result = dict(result)
            result["flights"] = result["flights"][:limit]
            if errors:
                result["fallback_reason"] = errors
            return result
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{src}: {exc}")
    return {"success": False, "error": "; ".join(errors)}


@mcp.tool()
def cheapest_dates(
    origin: Annotated[str, Field(description="Origin IATA airport code(s)")] = DEFAULT_ORIGIN,
    destination: Annotated[str, Field(description="Destination IATA airport code(s)")] = "",
    start_date: Annotated[str, Field(description="Start of range YYYY-MM-DD")] = "",
    end_date: Annotated[str, Field(description="End of range YYYY-MM-DD (max ~60 days per call)")] = "",
    round_trip: bool = False,
    trip_nights: Annotated[int, Field(ge=1, le=30, description="Trip length in nights (round trip only)")] = 3,
    max_stops: Stops = "ANY",
    currency: str = DEFAULT_CURRENCY,
    limit: Annotated[int, Field(ge=1, le=60)] = 15,
) -> dict[str, Any]:
    """Cheapest live price for each departure day in a range (Google Flights date grid, free)."""
    if not destination or not start_date or not end_date:
        return {"success": False, "error": "destination, start_date and end_date are required"}
    params = DateSearchParams(
        origin=origin,
        destination=destination,
        start_date=start_date,
        end_date=end_date,
        is_round_trip=round_trip,
        trip_duration=trip_nights,
        max_stops=max_stops,
        currency=currency.upper(),
        sort_by_price=True,
    )
    ck = cache_key(params.model_dump_json())
    cached = _fli_cache.get(ck)
    if cached is None:
        cached = _jsonable(_execute_date_search(params))
        if cached.get("success"):
            _fli_cache.set(ck, cached)
    if not cached.get("success"):
        return {"success": False, "error": cached.get("error")}
    dates = cached.get("dates", [])
    return {
        "success": True,
        "source": "fli",
        "date_range": cached.get("date_range"),
        "round_trip": round_trip,
        "trip_nights": trip_nights if round_trip else None,
        "cheapest": dates[:limit],
        "days_scanned": len(dates),
    }


@mcp.tool()
def explore_destinations(
    origin: Annotated[str, Field(description="Origin IATA airport code")] = DEFAULT_ORIGIN,
    departure_date: Annotated[str, Field(description="Departure date YYYY-MM-DD")] = "",
    region: Annotated[
        str,
        Field(description="ANYWHERE, EUROPE, SOUTHERN_EUROPE, ASIA, AFRICA, NORTH_AMERICA, SOUTH_AMERICA, OCEANIA"),
    ] = "EUROPE",
    round_trip: bool = False,
    trip_nights: Annotated[int | None, Field(ge=1, le=23, description="Required for round trip")] = None,
    max_price: int | None = None,
    max_stops: Stops = "ANY",
    currency: str = DEFAULT_CURRENCY,
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
) -> dict[str, Any]:
    """'Fly anywhere': cheapest destinations from an origin on a date (Google Flights Explore, free)."""
    if not departure_date:
        return {"success": False, "error": "departure_date is required"}
    if round_trip and not trip_nights:
        return {"success": False, "error": "trip_nights is required for round trips"}
    params = ExploreSearchParams(
        origin=origin.upper(),
        destination=region.upper(),
        departure_date=departure_date,
        round_trip=round_trip,
        trip_min_nights=trip_nights,
        trip_max_nights=trip_nights,
        max_price=max_price,
        max_stops=max_stops,
        currency=currency.upper(),
        sort_by_price=True,
        limit=limit,
    )
    raw = _jsonable(_execute_explore_search(params))
    if not raw.get("success"):
        return {"success": False, "error": raw.get("error")}
    raw["source"] = "fli"
    # Drop bulky fields that only waste context tokens.
    for d in raw.get("destinations", []):
        for k in ("image_url", "latitude", "longitude", "mid"):
            d.pop(k, None)
    return raw


@mcp.tool()
def find_airports(
    query: Annotated[str, Field(description="City or airport name, e.g. 'Milano', 'Cluj'")],
) -> dict[str, Any]:
    """Look up IATA airport codes by city or airport name (Romanian names work too)."""
    result = _jsonable(_find_airports_impl(query, 10))
    if result.get("count"):
        return result
    # fli only knows English names; fall back to the free Travelpayouts autocomplete.
    try:
        resp = httpx.get(
            "https://autocomplete.travelpayouts.com/places2",
            params=[("term", query), ("locale", DEFAULT_LANGUAGE), ("types[]", "airport"), ("types[]", "city")],
            timeout=15,
        )
        resp.raise_for_status()
        airports = [
            {
                "code": p.get("code"),
                "type": p.get("type"),
                "name": p.get("name"),
                "city": p.get("city_name") or p.get("name"),
                "country": p.get("country_name"),
            }
            for p in resp.json()[:10]
        ]
        return {"success": True, "query": query, "count": len(airports), "airports": airports,
                "note": "type=city codes (e.g. MIL) group several airports; search_flights needs airport codes."}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": str(exc)}


@mcp.tool()
def serpapi_quota() -> dict[str, Any]:
    """How many SerpApi searches are left this month (checking is free)."""
    key = _serp_key()
    if not key:
        return {"success": False, "error": "SERPAPI_API_KEY is not set; fli (free) is used instead."}
    try:
        resp = httpx.get(SERPAPI_ACCOUNT_URL, params={"api_key": key}, timeout=20)
        data = resp.json()
        if data.get("error"):
            return {"success": False, "error": data["error"]}
        return {
            "success": True,
            "plan": data.get("plan_name"),
            "searches_per_month": data.get("searches_per_month"),
            "searches_left": data.get("plan_searches_left", data.get("total_searches_left")),
            "this_month_usage": data.get("this_month_usage"),
        }
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": str(exc)}


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
