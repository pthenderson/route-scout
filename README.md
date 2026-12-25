# Route Scout

A lightweight, reusable road-trip traffic, road incident, and severe weather monitor — packaged as both a standalone Python CLI and an Agent Skill (`SKILL.md`).

Zero third-party Python dependencies (Python 3.10+ standard library only).

## What It Monitors

1. **Google Maps Routes API (`computeRoutes`)**: Live traffic-aware ETA vs. static duration, `TRAFFIC_JAM` segments along your route polyline, and faster alternate routes saving 15+ minutes.
2. **Google Places API (New) (`places:searchText` Search Along Route)**: Find hotels, food, coffee, gas, rest stops, or EV chargers along any stretch of your drive with Google ratings, review counts, estimated arrival times, off-route distance, detour minutes, and phone numbers.
3. **TomTom Traffic Incidents API v5 (`incidentDetails`)**: Real-time crashes, road closures, lane closures, construction, ice/flooding hazards, and delay estimates — automatically tiled under TomTom's 10,000 km² bbox limit and filtered to incidents actually on your route.
4. **National Weather Service (`api.weather.gov`)**: Free severe driving weather alerts (winter storms, ice, dense fog, high winds, flash floods, severe thunderstorms) filtered to your estimated arrival window, plus **ETA-matched hourly forecasts** along the route ahead and in optional high-priority Watch Zones (like mountain passes) — always forecasting conditions for the time you are estimated to reach each location.
5. **Optional Telegram Alerts & Live GPS Tracking**: Concise, plain-English alerts formatted for quick reading or voice readout (Siri / Google Assistant), with automatic Live Location tracking, 8-hour expiry reminders, `/trip find` stop lookup, and auto-stop on arrival.

## Quick Start

### 1. Clone (Standalone or as an Agent Skill)

**As an Antigravity / Agent Skill (global):**
```bash
git clone https://github.com/pthenderson/route-scout.git ~/.gemini/config/skills/route-scout
cd ~/.gemini/config/skills/route-scout
```

**Or in a project workspace (`.agents/skills/`):**
```bash
git clone https://github.com/pthenderson/route-scout.git .agents/skills/route-scout
```

**Or anywhere as a standalone CLI:**
```bash
git clone https://github.com/pthenderson/route-scout.git
cd route-scout
```

### 2. Configure API Keys

See **[references/api-keys.md](references/api-keys.md)** for full step-by-step instructions on obtaining:
- **Google Maps Routes & Places API key** (`GOOGLE_MAPS_API_KEY`)
- **TomTom Traffic Incidents API key** (`TOMTOM_API_KEY` — free tier available)
- **National Weather Service** (`api.weather.gov` — free, no key needed)
- **Telegram Bot token & chat ID** *(optional, for push alerts & Live Location)*

```bash
mkdir -p ~/.config/route-scout
cp .env.example ~/.config/route-scout/.env
chmod 600 ~/.config/route-scout/.env
# Edit ~/.config/route-scout/.env and add your keys
```

Verify your setup:
```bash
python3 scripts/route_scout.py status
```

### 3. Run a Pre-Departure Briefing

```bash
python3 scripts/route_scout.py check \
  --origin "Denver, CO" \
  --destination "Salt Lake City, UT" \
  --departure-time "2026-12-26T10:00:00-07:00" \
  --lookahead 200 \
  --delay-min 15
```

Pass `--departure-time` (ISO-8601) when checking before you leave so Route Scout anchors every waypoint's weather forecast to your estimated arrival time there. While driving (or once live GPS sharing begins), it automatically anchors to your live ETA from now.

Compare a specific alternate corridor with `--via`:
```bash
python3 scripts/route_scout.py check \
  --origin "Denver, CO" \
  --destination "Salt Lake City, UT" \
  --via "Cheyenne, WY"
```

### 4. Find Hotels, Food, Coffee, or Stops Along Your Route

Uses **Google Places API (New) Search Along Route** on your active trip (or `--origin`/`--destination`) with ETA-matched arrival times and detour estimates:

```bash
python3 scripts/route_scout.py find "Marriott" \
  --origin "Denver, CO" \
  --destination "Salt Lake City, UT" \
  --hours 4-7 \
  --min-rating 4.0 \
  --max-off-route 5
```

Filter by `--hours` (`4-7` or `2`), `--miles` (`200-400` or `100`), `--min-rating`, `--max-off-route`, `--open-now`, and `--sort route|rating|detour`.

### 5. Start Continuous Background Monitoring

On Linux with `systemd --user`, install the background timer once (add `--with-telegram-listener` if you want Telegram Live Location + `/trip` commands):

```bash
./scripts/install_systemd.sh
# Or with Telegram Live Location listener:
./scripts/install_systemd.sh --with-telegram-listener
```

Start watching a trip:
```bash
python3 scripts/route_scout.py start \
  --name "Ski Weekend Drive" \
  --origin "Denver, CO" \
  --destination "Vail, CO" \
  --lookahead 200 \
  --delay-min 15 \
  --interval 10 \
  --hourly-interval 60 \
  --notify
```

Check status or stop anytime:
```bash
python3 scripts/route_scout.py status
python3 scripts/route_scout.py stop --notify
```

> **Non-systemd systems (macOS, containers, etc.):** Run `start --no-timer` and schedule `python3 /path/to/route-scout/scripts/route_scout.py tick` every 10 minutes via `cron` or `launchd`.

## Special Watch Zones (Mountain Passes & Critical Corridors)

If your trip crosses a weather-sensitive corridor (like a high-elevation mountain pass), pass a JSON file with `--watch-zones` so Route Scout monitors it from departure until you clear it — checking **ETA-matched** NWS hourly forecasts for when you will reach each pass (snow, freezing rain, fog, cold rain, high winds) and tighter TomTom incident thresholds:

```bash
python3 scripts/route_scout.py start \
  --name "Mountain Drive" \
  --origin "Denver, CO" \
  --destination "Grand Junction, CO" \
  --watch-zones examples/watch_zones.example.json \
  --notify
```

See [`examples/watch_zones.example.json`](examples/watch_zones.example.json) for the schema.

## Telegram Live Location & Commands

If you configure `TELEGRAM_BOT_TOKEN` and `ROUTE_SCOUT_CHAT_IDS` and run `scripts/telegram_listener.py`:
- Tap **📎 → Location → Share My Live Location (8 hours)** in Telegram when you start driving.
- Route Scout updates your origin automatically as you drive, reminds you if the 8-hour share expires mid-trip, and automatically stops monitoring within 2 miles of your destination.
- Send `/trip status`, `/trip check`, `/trip find <query> [6-11h|100mi|4+|open]`, or `/trip stop` in Telegram for instant replies.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
