# API Keys & Credentials Setup

Route Scout combines up to four services. **Only Google Maps Routes API and TomTom Traffic Incidents API require API keys** (and NWS weather alerts work with no key at all). Telegram is optional if you only want terminal/agent briefings, or required if you want push alerts and Live Location tracking on your phone.

Copy `.env.example` to `~/.config/route-scout/.env` and lock down permissions:

```bash
mkdir -p ~/.config/route-scout
cp .env.example ~/.config/route-scout/.env
chmod 600 ~/.config/route-scout/.env
```

Then fill in the keys below.

---

## 1. Google Maps Routes API & Places API (New) (`GOOGLE_MAPS_API_KEY`)

Used for live traffic-aware ETA vs. normal travel time, `TRAFFIC_JAM` segments along your route polyline, faster alternate routes (**Routes API**), and searching for hotels, food, gas, or stops along your route with detour times (**Places API (New)**, used by `route_scout.py find`).

1. Sign in to the [Google Cloud Console](https://console.cloud.google.com/).
2. Create a new project (e.g., `route-scout`) or select an existing one.
3. Enable a billing account on the project.
   - Google Maps Platform provides a monthly free usage threshold per SKU. Polling once every 10 minutes during a 10-hour drive is ~60 requests total, which easily fits within low/personal usage.
   - Tip: Set a low billing budget alert (e.g., $5/month) under **Billing → Budgets & alerts** for peace of mind.
4. Go to **APIs & Services → Library**, search for **Routes API**, and click **Enable**.
   - Make sure you enable **Routes API** (v2), *not* the legacy "Directions API".
   - To use `route_scout.py find` (Search Along Route), also search for **Places API (New)** and click **Enable**.
5. Go to **APIs & Services → Credentials → Create Credentials → API key**.
6. Click **Edit API key** on your new key:
   - Under **API restrictions**, choose **Restrict key** and select **Routes API** (and **Places API (New)** if using `find`).
   - Click **Save**.
7. Add the key to `~/.config/route-scout/.env`:
   ```bash
   GOOGLE_MAPS_API_KEY=AIza...
   ```

---

## 2. TomTom Traffic Incidents API v5 (`TOMTOM_API_KEY`)

Used for structured real-time crashes, road closures, lane closures, roadworks, ice/flooding hazards, and incident delay estimates along your route corridor.

1. Create a free developer account at the [TomTom Developer Portal](https://developer.tomtom.com/).
2. Open your **Dashboard**. TomTom creates a default app and API key automatically (or you can click **Add a new App** and make sure **Traffic API** is checked).
   - The free tier includes **2,500 non-tile API requests per day** with no credit card required.
   - Route Scout automatically tiles your lookahead window into compact bounding boxes under TomTom's 10,000 km² limit (~4–6 requests per 10-minute check, or ~36 requests/hour).
3. Copy your API key and add it to `~/.config/route-scout/.env`:
   ```bash
   TOMTOM_API_KEY=your_tomtom_key_here
   ```

---

## 3. National Weather Service Alerts (`api.weather.gov`)

Used for active severe driving weather alerts (winter storms, ice storms, dense fog, flash floods, tornadoes, high winds) and hourly mountain-pass forecasts in Watch Zones.

- **No API key required** (free US government API, covers US routes).
- NWS requests a descriptive `User-Agent` header with contact info. Optionally set this in `~/.config/route-scout/.env`:
  ```bash
  NWS_USER_AGENT="RouteScout/1.0 (you@example.com)"
  ```

---

## 4. Telegram Push Alerts & Live Location *(Optional)*

Used to receive hands-free driving alerts on your phone, automatically track your live GPS position while driving, and run `/trip status`, `/trip check`, `/trip find`, and `/trip stop` from Telegram.

### Step A: Create a bot token (`TELEGRAM_BOT_TOKEN`)
1. Open Telegram and start a chat with **[@BotFather](https://t.me/BotFather)**.
2. Send `/newbot` and follow the prompts to choose a display name and username (must end in `bot`).
3. BotFather will reply with your HTTP API token (looks like `123456789:AAH...`).
4. Add it to `~/.config/route-scout/.env`:
   ```bash
   TELEGRAM_BOT_TOKEN=123456789:AAH...
   ```

### Step B: Find your numeric chat ID (`ROUTE_SCOUT_CHAT_IDS`)
1. Open a chat with your newly created bot in Telegram and tap **Start** (or send `hello`).
2. Fetch recent updates to see your numeric chat ID (replace `<YOUR_BOT_TOKEN>`):
   ```bash
   curl -s "https://api.telegram.org/bot<YOUR_BOT_TOKEN>/getUpdates"
   ```
3. Look for `"chat":{"id": 123456789, ...}` in the JSON response and add that number to `~/.config/route-scout/.env`:
   ```bash
   ROUTE_SCOUT_CHAT_IDS=123456789
   ```
   *(Multiple chat IDs can be comma-separated if you want alerts sent to a passenger too.)*

### Step C: Verify everything
```bash
python3 scripts/route_scout.py status
python3 scripts/route_scout.py test-telegram
```

### Step D: Enable Live Location tracking (optional)
To capture Telegram Live Location updates and `/trip` commands while driving, run the included lightweight listener (or install it via `scripts/install_systemd.sh --with-telegram-listener`):

```bash
python3 scripts/telegram_listener.py
```

When you hit the road, open your bot chat in Telegram and tap **📎 → Location → Share My Live Location → 8 hours**.
