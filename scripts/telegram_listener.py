#!/usr/bin/env python3
"""Optional standalone Telegram Live Location & /trip command listener for Route Scout.

Captures Telegram Live Location updates (`message.location` and `edited_message.location`)
into `~/.config/route-scout/live_location.json` and responds to `/trip status`,
`/trip check`, `/trip find`, and `/trip stop` from allowlisted chat IDs.

Uses only the Python 3 standard library.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import route_scout as rs  # noqa: E402

ROUTE_SCOUT_BIN = SCRIPT_DIR / "route_scout.py"
POLL_TIMEOUT_SECONDS = 30

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("route-scout-telegram")


def tg_call(token: str, method: str, payload: dict[str, Any], timeout: int = 40) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_reply(token: str, chat_id: int, text: str) -> None:
    try:
        tg_call(
            token,
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text[:4000],
                "disable_web_page_preview": True,
            },
            timeout=20,
        )
    except Exception as exc:
        log.warning("Failed to send Telegram reply to %s: %s", chat_id, exc)


def save_live_location(chat_id: int, msg: dict[str, Any], is_edit: bool) -> dict[str, Any]:
    loc = msg.get("location") or {}
    now = time.time()
    msg_id = msg.get("message_id")
    started_at = now
    live_period = loc.get("live_period")

    prev = rs.read_json(rs.LIVE_LOC_FILE)
    if prev and is_edit and prev.get("message_id") == msg_id:
        started_at = float(prev.get("started_at") or now)
        if not live_period:
            live_period = prev.get("live_period")

    record = {
        "chat_id": chat_id,
        "message_id": msg_id,
        "lat": float(loc["latitude"]),
        "lng": float(loc["longitude"]),
        "heading": loc.get("heading"),
        "horizontal_accuracy": loc.get("horizontal_accuracy"),
        "live_period": int(live_period) if live_period else 0,
        "started_at": started_at,
        "updated_at": now,
        "is_live": bool(live_period) or is_edit,
    }
    rs.atomic_write_json(rs.LIVE_LOC_FILE, record)
    return record


def run_cli(subargs: list[str]) -> str:
    proc = subprocess.run(
        [sys.executable, str(ROUTE_SCOUT_BIN), *subargs],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0 and err:
        return f"{out}\n{err}".strip()
    return out or err or "(no output)"


def handle_update(token: str, allowed_ids: set[int], update: dict[str, Any]) -> None:
    is_edit = False
    msg = update.get("message")
    if not isinstance(msg, dict):
        msg = update.get("edited_message")
        is_edit = True
    if not isinstance(msg, dict):
        return

    chat_id = (msg.get("chat") or {}).get("id")
    sender_id = (msg.get("from") or {}).get("id")
    if chat_id not in allowed_ids or sender_id not in allowed_ids:
        log.warning("Ignored unauthorized Telegram message from chat_id=%s sender_id=%s", chat_id, sender_id)
        return

    if isinstance(msg.get("location"), dict):
        record = save_live_location(int(chat_id), msg, is_edit=is_edit)
        log.info(
            "Saved %s location: %.5f, %.5f (live_period=%s)",
            "live-edit" if is_edit else "initial",
            record["lat"],
            record["lng"],
            record["live_period"],
        )
        if not is_edit:
            trip = rs.read_json(rs.TRIP_FILE) or {}
            active_name = trip.get("name") or trip.get("destination") if trip.get("active") else None
            if record["live_period"]:
                hrs = record["live_period"] / 3600.0
                dur = f"{hrs:.0f}h" if hrs >= 1 else f"{record['live_period'] // 60}m"
                note = f" Tracking ahead for {active_name}." if active_name else " Start a trip whenever you are ready."
                send_reply(token, int(chat_id), f"Live location connected ({dur}).{note}")
            else:
                send_reply(
                    token,
                    int(chat_id),
                    "Location pin saved. Tip: use Share My Live Location (8 hours) for continuous tracking while driving.",
                )
        return

    if is_edit:
        return

    text = (msg.get("text") or "").strip()
    if not text.lower().startswith("/trip"):
        return

    parts = text.split()
    sub = parts[1].lower() if len(parts) > 1 else "status"
    rest = parts[2:]
    if sub == "status":
        send_reply(token, int(chat_id), run_cli(["status"]))
    elif sub == "check":
        send_reply(token, int(chat_id), run_cli(["check", "--use-live"]))
    elif sub == "find":
        if not rest:
            send_reply(
                token,
                int(chat_id),
                "Usage: /trip find <query> [6-11h | 100mi | 4+ | open]\n"
                "Examples:\n"
                "- /trip find Marriott 6-11h 4+\n"
                "- /trip find coffee 50mi open",
            )
            return
        query_parts: list[str] = []
        extra_flags: list[str] = []
        for tok in rest:
            low = tok.lower()
            if low == "open":
                extra_flags.append("--open-now")
            elif re.fullmatch(r"\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?(?:h|hr|hrs)", low):
                extra_flags.extend(["--hours", re.sub(r"(hrs|hr|h)$", "", low)])
            elif re.fullmatch(r"\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?mi", low):
                extra_flags.extend(["--miles", low[:-2]])
            elif re.fullmatch(r"[1-5](?:\.\d+)?\+", low):
                extra_flags.extend(["--min-rating", low[:-1]])
            else:
                query_parts.append(tok)
        if not query_parts:
            send_reply(token, int(chat_id), "Please include what to search for, e.g. /trip find Marriott 6-11h")
            return
        send_reply(token, int(chat_id), run_cli(["find", *query_parts, "--use-live", *extra_flags]))
    elif sub == "stop":
        send_reply(token, int(chat_id), run_cli(["stop"]))
    else:
        send_reply(
            token,
            int(chat_id),
            "Route Scout commands:\n"
            "- /trip status\n"
            "- /trip check\n"
            "- /trip find <query> [6-11h|100mi|4+|open]\n"
            "- /trip stop\n\n"
            "Share Live Location (8 hours) to update your GPS automatically.",
        )


def main() -> int:
    env = rs.load_runtime_env()
    token = (env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    raw_ids = (env.get("ROUTE_SCOUT_CHAT_IDS") or env.get("ALLOWED_CHAT_IDS") or "").strip()
    if not token or not raw_ids:
        print(
            "Error: Set TELEGRAM_BOT_TOKEN and ROUTE_SCOUT_CHAT_IDS in ~/.config/route-scout/.env",
            file=sys.stderr,
        )
        return 1

    allowed_ids = {int(x.strip()) for x in raw_ids.split(",") if x.strip()}
    offset = 0
    log.info("Route Scout Telegram listener started (allowed chats: %d)", len(allowed_ids))

    while True:
        try:
            res = tg_call(
                token,
                "getUpdates",
                {
                    "offset": offset,
                    "timeout": POLL_TIMEOUT_SECONDS,
                    "allowed_updates": ["message", "edited_message"],
                },
                timeout=POLL_TIMEOUT_SECONDS + 10,
            )
            for upd in res.get("result") or []:
                offset = max(offset, int(upd["update_id"]) + 1)
                handle_update(token, allowed_ids, upd)
        except KeyboardInterrupt:
            log.info("Shutting down Route Scout Telegram listener.")
            return 0
        except urllib.error.URLError as exc:
            log.warning("Telegram poll network error: %s", exc)
            time.sleep(5)
        except Exception as exc:
            log.exception("Unexpected error while polling Telegram: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
