---
name: route-scout
description: >-
  Reusable road-trip traffic, road incident, severe weather, and stop-finder
  scout that watches miles ahead along a driving route using Google Maps Routes
  API, Google Places API (New) Search Along Route, TomTom Traffic Incidents API
  v5, and National Weather Service ETA-matched hourly forecasts and active
  alerts. Supports live GPS tracking via Telegram Live Location and sends
  concise, voice-assistant-friendly alerts only for impactful issues (15+ min
  delays, road closures, major crashes, faster alternate routes, or hazardous
  weather at your estimated arrival time). Use whenever the user asks to watch
  a drive/road trip, check traffic or weather ahead on a route, find hotels,
  food, gas, or stops along a route, check trip status, or stop road-trip
  monitoring.
---

# Route Scout — Road-Trip Traffic, Incident & Weather Monitor

Monitors upcoming traffic jams, faster alternate routes (Google Maps Routes API),
crashes/closures/construction (TomTom Traffic Incidents API v5), and severe
driving weather alerts (National Weather Service `api.weather.gov`) ahead of the
driver's position, with optional deduplicated Telegram notifications and live
GPS tracking.

## Locations & Setup

- CLI & engine: [route_scout.py](./scripts/route_scout.py) (zero external dependencies; Python 3.10+ stdlib only)
- Optional Telegram Live Location listener: [telegram_listener.py](./scripts/telegram_listener.py)
- API key setup instructions: [api-keys.md](./references/api-keys.md)
- Runtime config & keys: `~/.config/route-scout/.env` (`GOOGLE_MAPS_API_KEY`, `TOMTOM_API_KEY`, optional `TELEGRAM_BOT_TOKEN`, `ROUTE_SCOUT_CHAT_IDS`, `ROUTE_SCOUT_DEFAULT_ORIGIN`, `NWS_USER_AGENT`)
- Runtime state: `~/.config/route-scout/trip.json`, `state.json`, `live_location.json`
- Optional Linux background timer: `systemd --user` unit `route-scout.timer` → `route-scout.service` (installed via [install_systemd.sh](./scripts/install_systemd.sh))

If API keys are not configured yet, guide the user through [api-keys.md](./references/api-keys.md).

## Common Workflows

### 1. Start watching a road trip
If the user mentions a trip on their calendar (or does not specify the exact
address), check their calendar if a calendar tool is available to pull the
destination address and departure time.

```bash
python3 scripts/route_scout.py start \
  --name "<Trip Name>" \
  --origin "<Starting City or Address>" \
  --destination "<Exact Destination Address>" \
  --lookahead 200 \
  --delay-min 15 \
  --interval 10 \
  --notify
```

Optional flags:
- `--departure-time "<ISO-8601>"` — planned departure time (e.g. `2026-12-26T10:00:00-05:00`) so pre-departure weather forecasts match your estimated arrival time at each location (automatically switches to live ETA once driving or Live GPS starts)
- `--via "<City, ST>"` — force comparison/routing through a specific corridor (repeatable)
- `--hourly-interval 60` — send concise periodic check-ins every N minutes (`0` to disable)
- `--watch-zones path/to/watch_zones.json` — monitor high-priority corridors (such as mountain passes) from departure until cleared; see [watch_zones.example.json](./examples/watch_zones.example.json)
- `--avoid-tolls` / `--avoid-highways` — pass route modifiers to Google Routes API
- `--no-timer` — write trip config without enabling the `systemd --user` timer

If Telegram Live Location is configured, remind the user: when they start
driving, open their Telegram bot chat and tap **📎 → Location → Share My Live
Location (8 hours)**. Route Scout automatically reminds the driver if the share
expires mid-drive and auto-stops within 2 miles of arrival.

### 2. Run an instant pre-departure or mid-trip briefing
```bash
python3 scripts/route_scout.py check \
  --origin "<Starting City or Address>" \
  --destination "<Exact Destination Address>" \
  --lookahead 250 \
  --delay-min 15
```

Add `--departure-time "<ISO-8601>"` for pre-departure checks so every distant
waypoint's weather is forecasted for your estimated arrival time there,
`--use-live` to use the current Telegram Live Location, `--via "<City, ST>"`
to test a specific corridor, `--json` for structured output, and `--notify` to
also push the briefing to Telegram.

### 3. Find hotels, food, gas, or stops along the route
Uses **Google Places API (New) — Search Along Route** (`places:searchText` with `searchAlongRouteParameters` + `routingSummaries`) along the active trip's route (or `--origin`/`--destination`), returning Google ratings, review counts, miles ahead, estimated arrival time, distance off route, detour minutes, street address, and phone number.

```bash
python3 scripts/route_scout.py find "Marriott" \
  --hours 6-11 \
  --min-rating 4.0 \
  --max-off-route 5 \
  --limit 10 \
  --sort route
```

Optional flags:
- `--hours 6-11` (or `--hours 2` for next 2 hrs) / `--miles 300-600` (or `--miles 100` for next 100 mi) — restrict search to a specific stretch of the drive (when `--use-live` is active and no window is given, defaults to the upcoming lookahead stretch ahead of live GPS)
- `--min-rating <float>`, `--max-off-route <miles>` (default `5`; `0` = unlimited), `--open-now`, `--sort route|rating|detour`, `--limit <1-20>`, `--use-live`, `--notify`, `--json`
- Note: Places API returns ratings, detour times, addresses, and phone numbers (not live nightly hotel room rates or availability).

### 4. Check status or stop monitoring
```bash
python3 scripts/route_scout.py status
python3 scripts/route_scout.py stop --notify
```

When using the bundled Telegram listener (`scripts/telegram_listener.py`), users
can also run `/trip status`, `/trip check`, `/trip find <query> [6-11h|100mi|4+|open]`,
and `/trip stop` directly inside Telegram.

## Alert Thresholds & Guardrails
- **Defaults:** 200 miles ahead, 15+ min delay, any interstate road closure, major/moderate crashes, faster alternate routes saving 15+ min, and NWS winter/ice/fog/storm/flood/high-wind warnings (filtering out non-driving alerts like Freeze Watches/Frost Advisories and off-interstate local ramp closures).
- **Update cadence:**
  - **Trip start (`start`):** Sends a full-route departure briefing (best route, alternate options, and upcoming corridor issues).
  - **Hourly while driving (`--hourly-interval 60`):** Sends a concise 2–3 line check-in (ETA, miles left, and next 200 mi status) even when everything is clear.
  - **Urgent alerts (default every 10 min):** Fire immediately when a new or escalated issue appears within the lookahead window (resetting the hourly timer if both coincide so the driver is never double-texted).
- **Hands-free / voice-readout style:** Drivers often read alerts at a glance or have them read aloud by Siri / Google Assistant. Keep updates cleanly spaced, plain English, and free of raw URLs, raw GPS coordinates, tables, county lists, ISO timestamps, and emoji clutter.
- **ETA-matched weather forecasting (CRITICAL):** Whenever reporting weather for a location that is not where the driver currently is, Route Scout estimates the arrival time at that point (using live step-level route ETA while driving, or `--departure-time` / `trip.json` `departure_time` before departure) and pulls the NWS hourly forecast for that arrival window (`±1 hr`), explicitly stating the estimated arrival time (e.g. `Vail, CO (est. Sat 2 PM): 28F, Light Snow`). Active NWS alerts that expire before arrival or begin long after passing through are filtered out.
- **Special Watch Zones (`watch_zones`):** High-priority corridors (like mountain passes) are monitored continuously with ETA-matched NWS hourly forecast checks (snow/sleet/freezing rain/fog/icy rain/high winds around estimated pass-through time) and tighter TomTom incident thresholds.
- **Deduplication & API safety:** Deduplicates by issue ID and only re-alerts if severity increases or delay worsens by 10+ minutes. Fatal HTTP 400/403/429 responses are latched and alerted once rather than tight-loop retried.
