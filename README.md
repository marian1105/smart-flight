# smart-flight ✈️

MCP servers pentru găsirea celor mai ieftine bilete de avion.

| Server | Sursă | Tool-uri | Cost |
|---|---|---|---|
| `flight-deals` | Travelpayouts / Aviasales (cache ~48h) | `find_place`, `cheapest_fares` (inclusiv „oriunde”), `price_calendar`, `cheapest_months`, `special_offers` | Gratuit (token) |
| `flight-live` | Google Flights live: SerpApi + `fli` (fallback gratuit) | `search_flights`, `cheapest_dates`, `explore_destinations`, `find_airports`, `serpapi_quota` | SerpApi = credite; `fli` = gratuit |
| `kiwi` | Server MCP oficial Kiwi.com (`https://mcp.kiwi.com`) | `search-flight` (combinații low-cost / self-transfer) | Gratuit |

## Flux recomandat
1. **Descoperă** cu `flight-deals`: cea mai ieftină lună sau zi, destinații ieftine din BUH.
2. **Confirmă** cu `flight-live` → `search_flights`: preț live și `price_insights` (low/typical/high).
3. **Compară** cu `kiwi`: rute virtual-interlining pe care Google nu le combină.

## Setup
```bash
curl -LsSf https://astral.sh/uv/install.sh | sh   # o singură dată
uv sync
cp .env.example .env   # completează TRAVELPAYOUTS_TOKEN și SERPAPI_API_KEY
```

Cheile se citesc doar din `.env` (exclus din git), nu din configurarea MCP.

## Înregistrare în Antigravity (`~/.gemini/config/mcp_config.json`)
```json
{
  "mcpServers": {
    "flight-deals": { "command": "/Users/marianmilea/my-projects/smart-flight/.venv/bin/python", "args": ["-m", "smart_flight.deals_server"] },
    "flight-live":  { "command": "/Users/marianmilea/my-projects/smart-flight/.venv/bin/python", "args": ["-m", "smart_flight.live_server"] },
    "kiwi":         { "url": "https://mcp.kiwi.com" }
  }
}
```

## Test
```bash
uv run python scripts/smoke_test.py all    # sau: deals | live
```

## Note
- `search_flights` cu `source="auto"` folosește SerpApi dacă există cheie, altfel `fli`. Dacă SerpApi dă eroare, trece automat pe `fli`. Rezultatele sunt ținute în cache 30 de minute ca să nu consume credite.
- `cheapest_dates` și `explore_destinations` folosesc mereu `fli`: ar costa zeci de credite SerpApi.
- `fli` folosește un API Google neoficial și se poate strica la schimbări din partea Google; SerpApi rămâne sursa stabilă.
- Prețurile Travelpayouts provin din căutări recente. Confirmă-le întotdeauna live înainte de cumpărare.
