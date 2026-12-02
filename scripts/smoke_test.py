"""Smoke test: spawn each MCP server over stdio and call its tools like a real host would.

Usage: uv run python scripts/smoke_test.py [deals|live|all]
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import date, timedelta
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
PY = str(ROOT / ".venv" / "bin" / "python")

D1 = (date.today() + timedelta(days=45)).isoformat()
D2 = (date.today() + timedelta(days=49)).isoformat()
M1 = (date.today() + timedelta(days=45)).strftime("%Y-%m")


def short(obj, n=700):
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[:n] + " …"


async def run(module: str, calls: list[tuple[str, dict]]):
    params = StdioServerParameters(command=PY, args=["-m", module], cwd=str(ROOT))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = await s.list_tools()
            print(f"\n=== {module}: {[t.name for t in tools.tools]}")
            for name, args in calls:
                res = await s.call_tool(name, args)
                payload = res.structured_content or [c.text for c in res.content if hasattr(c, "text")]
                if isinstance(payload, dict) and "result" in payload and len(payload) == 1:
                    payload = payload["result"]
                ok = payload.get("success") if isinstance(payload, dict) else None
                print(f"\n--- {name}({args}) success={ok}\n{short(payload)}")


DEALS = [
    ("find_place", {"query": "Barcelona"}),
    ("cheapest_fares", {"origin": "BUH", "destination": "BCN", "departure": M1}),
    ("cheapest_fares", {"origin": "BUH", "departure": M1, "limit": 5}),
    ("price_calendar", {"origin": "BUH", "destination": "LON", "month": M1}),
    ("cheapest_months", {"origin": "BUH", "destination": "ROM"}),
    ("special_offers", {"origin": "BUH"}),
]

LIVE = [
    ("find_airports", {"query": "Milano"}),
    ("search_flights", {"origin": "OTP", "destination": "BCN", "departure_date": D1, "limit": 3}),
    ("search_flights", {"origin": "OTP", "destination": "BCN", "departure_date": D1, "return_date": D2, "limit": 2, "source": "fli"}),
    ("cheapest_dates", {"origin": "OTP", "destination": "BGY,MXP", "start_date": D1, "end_date": D2, "limit": 3}),
    ("explore_destinations", {"origin": "OTP", "departure_date": D1, "limit": 5}),
    ("serpapi_quota", {}),
]


async def main():
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    if which in ("deals", "all"):
        await run("smart_flight.deals_server", DEALS)
    if which in ("live", "all"):
        await run("smart_flight.live_server", LIVE)


asyncio.run(main())
