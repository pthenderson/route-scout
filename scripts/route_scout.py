#!/usr/bin/env python3
"""Route Scout — Reusable road-trip traffic, incident, and weather watcher.

Monitors upcoming traffic jams, faster alternate routes (Google Maps Routes API),
road incidents like crashes and closures (TomTom Traffic Incidents API v5),
and severe driving weather alerts (National Weather Service api.weather.gov)
far ahead along your active route, sending concise Telegram alerts (optional).

Uses only the Python 3 standard library.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CONFIG_DIR = Path(os.environ.get("ROUTE_SCOUT_CONFIG_DIR", str(Path.home() / ".config" / "route-scout")))
ENV_FILE = CONFIG_DIR / ".env"
TRIP_FILE = CONFIG_DIR / "trip.json"
STATE_FILE = CONFIG_DIR / "state.json"
LIVE_LOC_FILE = CONFIG_DIR / "live_location.json"
NWS_CACHE_FILE = CONFIG_DIR / "nws_grid_cache.json"
DEFAULT_NWS_USER_AGENT = "RouteScout/1.0 (personal-roadtrip-monitor; contact=local)"

ROUTES_API_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
PLACES_TEXT_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
TOMTOM_INCIDENTS_URL = "https://api.tomtom.com/traffic/services/5/incidentDetails"
NWS_ALERTS_URL = "https://api.weather.gov/alerts/active"
GMP_SOLUTION_ID = "gmp_git_agentskills_v1"

EARTH_RADIUS_KM = 6371.0088
KM_PER_MILE = 1.609344
MAX_TOMTOM_BBOX_KM2 = 8500.0  # Safety margin under TomTom's 10,000 km^2 limit

TOMTOM_ICON_CATEGORIES: dict[int | str, str] = {
    0: "Unknown",
    1: "Accident",
    2: "Fog",
    3: "Dangerous Conditions",
    4: "Rain",
    5: "Ice",
    6: "Traffic Jam",
    7: "Lane Closed",
    8: "Road Closed",
    9: "Road Works",
    10: "Wind",
    11: "Flooding",
    14: "Broken Down Vehicle",
    "unknown": "Unknown",
    "accident": "Accident",
    "fog": "Fog",
    "dangerousConditions": "Dangerous Conditions",
    "rain": "Rain",
    "ice": "Ice",
    "jam": "Traffic Jam",
    "laneClosed": "Lane Closed",
    "roadClosed": "Road Closed",
    "roadWorks": "Road Works",
    "wind": "Wind",
    "flooding": "Flooding",
    "brokenDownVehicle": "Broken Down Vehicle",
}

TOMTOM_MAGNITUDES: dict[int | str, str] = {
    0: "unknown",
    1: "minor",
    2: "moderate",
    3: "major",
    4: "undefined",  # Typically closures / indefinite delays
    "unknown": "unknown",
    "minor": "minor",
    "moderate": "moderate",
    "major": "major",
    "undefined": "undefined",
}

IMPACTFUL_NWS_KEYWORDS = (
    "winter storm",
    "ice storm",
    "freezing rain",
    "winter weather",
    "blizzard",
    "snow squall",
    "lake effect snow",
    "dense fog",
    "tornado",
    "severe thunderstorm",
    "flash flood",
    "flood warning",
    "high wind",
    "wind advisory",
    "extreme cold",
    "black ice",
    "freezing fog",
)

IGNORED_NWS_KEYWORDS = (
    "lake wind",
    "small craft",
    "marine",
    "rip current",
    "beach hazards",
    "coastal flood statement",
    "surf",
    "freeze warning",
    "freeze watch",
    "frost advisory",
    "hard freeze",
    "red flag",
    "fire weather",
    "air quality",
)


def load_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def load_runtime_env() -> dict[str, str]:
    merged: dict[str, str] = {}
    main_env = load_dotenv(ENV_FILE)
    extra_env_raw = (os.environ.get("ROUTE_SCOUT_EXTRA_ENV") or main_env.get("ROUTE_SCOUT_EXTRA_ENV") or "").strip()
    if extra_env_raw:
        merged.update(load_dotenv(Path(extra_env_raw).expanduser()))
    merged.update(main_env)
    for k, v in os.environ.items():
        if v:
            merged[k] = v
    return merged


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Geometry & Polyline Helpers
# ---------------------------------------------------------------------------

def decode_polyline(encoded: str) -> list[tuple[float, float]]:
    """Decode a Google encoded polyline string into [(lat, lng), ...]."""
    points: list[tuple[float, float]] = []
    index = 0
    lat = 0
    lng = 0
    length = len(encoded)
    while index < length:
        for is_lng in (False, True):
            shift = 0
            result = 0
            while index < length:
                b = ord(encoded[index]) - 63
                index += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(result >> 1) if (result & 1) else (result >> 1)
            if is_lng:
                lng += delta
            else:
                lat += delta
        points.append((lat / 1e5, lng / 1e5))
    return points


def encode_polyline(points: list[tuple[float, float]]) -> str:
    """Encode [(lat, lng), ...] into a Google encoded polyline string."""
    def _encode_val(v: int) -> str:
        v = ~(v << 1) if v < 0 else (v << 1)
        chunks: list[str] = []
        while v >= 0x20:
            chunks.append(chr((0x20 | (v & 0x1F)) + 63))
            v >>= 5
        chunks.append(chr(v + 63))
        return "".join(chunks)

    out: list[str] = []
    prev_lat = 0
    prev_lng = 0
    for lat, lng in points:
        ilat = int(round(lat * 1e5))
        ilng = int(round(lng * 1e5))
        out.append(_encode_val(ilat - prev_lat))
        out.append(_encode_val(ilng - prev_lng))
        prev_lat, prev_lng = ilat, ilng
    return "".join(out)


def slice_route_segment(
    points: list[tuple[float, float]],
    cum_miles: list[float],
    start_miles: float,
    end_miles: float,
    max_points: int = 180,
) -> tuple[list[tuple[float, float]], float, float]:
    """Slice a polyline to [start_miles, end_miles] and downsample to <= max_points.

    Returns (downsampled_points, actual_start_miles, actual_end_miles).
    """
    if not points or not cum_miles:
        return [], 0.0, 0.0
    total_mi = cum_miles[-1]
    lo = max(0.0, min(start_miles, total_mi))
    hi = total_mi if end_miles <= 0 else max(lo, min(end_miles, total_mi))

    seg_pts: list[tuple[float, float]] = []
    seg_mi: list[float] = []
    for pt, d in zip(points, cum_miles):
        if lo <= d <= hi:
            seg_pts.append(pt)
            seg_mi.append(d)

    if len(seg_pts) < 2:
        # Pick nearest points around lo..hi
        start_idx = min(range(len(cum_miles)), key=lambda i: abs(cum_miles[i] - lo))
        end_idx = min(range(len(cum_miles)), key=lambda i: abs(cum_miles[i] - hi))
        if end_idx <= start_idx:
            end_idx = min(len(points) - 1, start_idx + 1)
            start_idx = max(0, end_idx - 1)
        seg_pts = points[start_idx : end_idx + 1]
        seg_mi = cum_miles[start_idx : end_idx + 1]

    actual_start = seg_mi[0]
    actual_end = seg_mi[-1]
    if len(seg_pts) > max_points and max_points >= 2:
        n = len(seg_pts)
        idxs = [int(round(i * (n - 1) / (max_points - 1))) for i in range(max_points)]
        sparse = [seg_pts[i] for i in dict.fromkeys(idxs)]
        return sparse, actual_start, actual_end
    return seg_pts, actual_start, actual_end


def parse_range_spec(spec: str | None) -> tuple[float, float] | None:
    """Parse '6-11', '6..11', or '150' into (min_val, max_val). Returns None if empty."""
    raw = (spec or "").strip()
    if not raw:
        return None
    # Strip trailing units like 'h', 'hr', 'hrs', 'mi', 'miles'
    cleaned = re.sub(r"\s*(hours?|hrs?|h|miles?|mi)\b", "", raw, flags=re.IGNORECASE).strip()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(?:-|to|\.\.)\s*(\d+(?:\.\d+)?)$", cleaned, flags=re.IGNORECASE)
    if m:
        lo, hi = float(m.group(1)), float(m.group(2))
        if hi < lo:
            lo, hi = hi, lo
        return lo, hi
    m_single = re.match(r"^(\d+(?:\.\d+)?)$", cleaned)
    if m_single:
        return 0.0, float(m_single.group(1))
    raise ValueError(f"Invalid range '{spec}'. Use e.g. '6-11' or '150'.")


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    rlat1, rlon1 = math.radians(lat1), math.radians(lon1)
    rlat2, rlon2 = math.radians(lat2), math.radians(lon2)
    dlat = rlat2 - rlat1
    dlon = rlon2 - rlon1
    a = math.sin(dlat / 2) ** 2 + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return haversine_km(lat1, lon1, lat2, lon2) / KM_PER_MILE


def cumulative_distances_miles(points: list[tuple[float, float]]) -> list[float]:
    if not points:
        return []
    dists = [0.0]
    total = 0.0
    for i in range(1, len(points)):
        total += haversine_miles(points[i - 1][0], points[i - 1][1], points[i][0], points[i][1])
        dists.append(total)
    return dists


def slice_lookahead(
    points: list[tuple[float, float]],
    cum_miles: list[float],
    lookahead_miles: float,
) -> list[tuple[float, float]]:
    """Return polyline points from start up to lookahead_miles (always >= 2 pts if available)."""
    if len(points) <= 2 or lookahead_miles <= 0:
        return list(points)
    out = [points[0]]
    for pt, d in zip(points[1:], cum_miles[1:]):
        out.append(pt)
        if d >= lookahead_miles:
            break
    return out


def sample_points_every_miles(
    points: list[tuple[float, float]],
    interval_miles: float = 45.0,
) -> list[tuple[float, float, float]]:
    """Sample (lat, lng, miles_ahead) along a polyline roughly every interval_miles."""
    if not points:
        return []
    cum = cumulative_distances_miles(points)
    samples: list[tuple[float, float, float]] = [(points[0][0], points[0][1], 0.0)]
    last_d = 0.0
    for pt, d in zip(points[1:], cum[1:]):
        if d - last_d >= interval_miles:
            samples.append((pt[0], pt[1], d))
            last_d = d
    if cum[-1] - last_d >= interval_miles * 0.35 and len(points) > 1:
        samples.append((points[-1][0], points[-1][1], cum[-1]))
    return samples


def point_to_segment_km(
    plat: float, plon: float,
    alat: float, alon: float,
    blat: float, blon: float,
) -> float:
    """Fast local equirectangular approximation of point-to-segment distance in km."""
    ref_lat = math.radians((alat + blat) * 0.5)
    cos_lat = math.cos(ref_lat)
    kx = 111.320 * cos_lat
    ky = 110.574
    px, py = (plon - alon) * kx, (plat - alat) * ky
    bx, by = (blon - alon) * kx, (blat - alat) * ky
    denom = bx * bx + by * by
    if denom <= 1e-12:
        return math.hypot(px, py)
    t = max(0.0, min(1.0, (px * bx + py * by) / denom))
    dx = px - t * bx
    dy = py - t * by
    return math.hypot(dx, dy)


def nearest_route_match(
    lat: float,
    lon: float,
    points: list[tuple[float, float]],
    cum_miles: list[float],
) -> tuple[float, float]:
    """Return (min_distance_miles_from_route, miles_ahead_along_route)."""
    if not points:
        return float("inf"), 0.0
    if len(points) == 1:
        return haversine_miles(lat, lon, points[0][0], points[0][1]), 0.0

    best_km = float("inf")
    best_ahead = 0.0
    for i in range(len(points) - 1):
        a, b = points[i], points[i + 1]
        # Quick bounding check (~15 km) before math
        if abs(lat - a[0]) > 0.25 and abs(lat - b[0]) > 0.25:
            continue
        if abs(lon - a[1]) > 0.30 and abs(lon - b[1]) > 0.30:
            continue
        d_km = point_to_segment_km(lat, lon, a[0], a[1], b[0], b[1])
        if d_km < best_km:
            best_km = d_km
            best_ahead = cum_miles[i]
    if best_km == float("inf"):
        # Point is > ~15 mi off the polyline (e.g. an off-corridor watch-zone reference city):
        # fall back to strided haversine scan so miles_ahead still maps accurately along the route.
        step = max(1, len(points) // 1000)
        for i in range(0, len(points), step):
            d_km = haversine_km(lat, lon, points[i][0], points[i][1])
            if d_km < best_km:
                best_km = d_km
                best_ahead = cum_miles[i]
        d_last = haversine_km(lat, lon, points[-1][0], points[-1][1])
        if d_last < best_km:
            best_km = d_last
            best_ahead = cum_miles[-1]
    return best_km / KM_PER_MILE, best_ahead


def bbox_area_km2(min_lon: float, min_lat: float, max_lon: float, max_lat: float) -> float:
    mid_lat = (min_lat + max_lat) * 0.5
    height_km = abs(max_lat - min_lat) * 110.574
    width_km = abs(max_lon - min_lon) * 111.320 * max(0.1, math.cos(math.radians(mid_lat)))
    return height_km * width_km


def build_route_bboxes(
    points: list[tuple[float, float]],
    pad_deg: float = 0.03,
    max_area_km2: float = MAX_TOMTOM_BBOX_KM2,
    max_chunk_miles: float = 45.0,
) -> list[tuple[float, float, float, float]]:
    """Tile a route polyline into compact (minLon, minLat, maxLon, maxLat) bboxes
    each guaranteed under TomTom's 10,000 km^2 limit."""
    if not points:
        return []
    # Simplify dense polylines slightly for faster bbox packing (every ~1 mile)
    sparse = [points[0]]
    acc = 0.0
    for pt in points[1:]:
        acc += haversine_miles(sparse[-1][0], sparse[-1][1], pt[0], pt[1])
        if acc >= 1.0:
            sparse.append(pt)
            acc = 0.0
    if sparse[-1] != points[-1]:
        sparse.append(points[-1])

    bboxes: list[tuple[float, float, float, float]] = []
    cur_min_lat = cur_max_lat = sparse[0][0]
    cur_min_lon = cur_max_lon = sparse[0][1]
    chunk_miles = 0.0
    prev = sparse[0]

    for pt in sparse[1:]:
        seg_mi = haversine_miles(prev[0], prev[1], pt[0], pt[1])
        cand_min_lat = min(cur_min_lat, pt[0])
        cand_max_lat = max(cur_max_lat, pt[0])
        cand_min_lon = min(cur_min_lon, pt[1])
        cand_max_lon = max(cur_max_lon, pt[1])
        area = bbox_area_km2(
            cand_min_lon - pad_deg,
            cand_min_lat - pad_deg,
            cand_max_lon + pad_deg,
            cand_max_lat + pad_deg,
        )
        if (area > max_area_km2 or chunk_miles + seg_mi > max_chunk_miles) and chunk_miles > 0:
            bboxes.append((
                round(cur_min_lon - pad_deg, 5),
                round(cur_min_lat - pad_deg, 5),
                round(cur_max_lon + pad_deg, 5),
                round(cur_max_lat + pad_deg, 5),
            ))
            cur_min_lat = min(prev[0], pt[0])
            cur_max_lat = max(prev[0], pt[0])
            cur_min_lon = min(prev[1], pt[1])
            cur_max_lon = max(prev[1], pt[1])
            chunk_miles = seg_mi
        else:
            cur_min_lat, cur_max_lat = cand_min_lat, cand_max_lat
            cur_min_lon, cur_max_lon = cand_min_lon, cand_max_lon
            chunk_miles += seg_mi
        prev = pt

    bboxes.append((
        round(cur_min_lon - pad_deg, 5),
        round(cur_min_lat - pad_deg, 5),
        round(cur_max_lon + pad_deg, 5),
        round(cur_max_lat + pad_deg, 5),
    ))
    return bboxes


# ---------------------------------------------------------------------------
# HTTP Helpers
# ---------------------------------------------------------------------------

def http_json(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: int = 20,
) -> dict[str, Any]:
    req_headers = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {exc.code} from {url.split('?')[0]}: {err_body}") from exc


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------

@dataclass
class RouteSummary:
    description: str
    duration_sec: int
    static_duration_sec: int
    distance_meters: int
    encoded_polyline: str
    points: list[tuple[float, float]]
    cum_miles: list[float]
    speed_intervals: list[dict[str, Any]]
    warnings: list[str] = field(default_factory=list)
    route_labels: list[str] = field(default_factory=list)
    route_roads: set[str] = field(default_factory=set)
    step_profile: list[tuple[float, float]] = field(default_factory=list)

    @property
    def delay_minutes(self) -> float:
        return max(0.0, (self.duration_sec - self.static_duration_sec) / 60.0)

    @property
    def duration_minutes(self) -> float:
        return self.duration_sec / 60.0

    @property
    def distance_miles(self) -> float:
        return self.distance_meters / 1609.344


@dataclass
class AlertIssue:
    issue_id: str
    source: str  # "routes" | "tomtom" | "nws"
    category: str
    severity: str  # "critical" | "high" | "moderate"
    title: str
    details: str
    miles_ahead: float | None = None
    delay_minutes: float | None = None
    lat: float | None = None
    lon: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_id": self.issue_id,
            "source": self.source,
            "category": self.category,
            "severity": self.severity,
            "title": self.title,
            "details": self.details,
            "miles_ahead": round(self.miles_ahead, 1) if self.miles_ahead is not None else None,
            "delay_minutes": round(self.delay_minutes, 1) if self.delay_minutes is not None else None,
            "lat": round(self.lat, 5) if self.lat is not None else None,
            "lon": round(self.lon, 5) if self.lon is not None else None,
        }


@dataclass
class PlaceStop:
    place_id: str
    name: str
    address: str
    phone: str
    rating: float | None
    review_count: int | None
    open_now: bool | None
    miles_ahead: float
    eta_seconds: float
    eta_iso: str
    off_route_miles: float
    detour_minutes: float | None
    detour_miles: float | None
    lat: float
    lon: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "place_id": self.place_id,
            "name": self.name,
            "address": self.address,
            "phone": self.phone,
            "rating": self.rating,
            "review_count": self.review_count,
            "open_now": self.open_now,
            "miles_ahead": round(self.miles_ahead, 1),
            "eta_seconds": int(round(self.eta_seconds)),
            "eta_iso": self.eta_iso,
            "off_route_miles": round(self.off_route_miles, 2),
            "detour_minutes": round(self.detour_minutes, 1) if self.detour_minutes is not None else None,
            "detour_miles": round(self.detour_miles, 1) if self.detour_miles is not None else None,
            "lat": round(self.lat, 5),
            "lon": round(self.lon, 5),
        }


# ---------------------------------------------------------------------------
# Provider 1: Google Maps Routes API (computeRoutes)
# ---------------------------------------------------------------------------

def parse_duration_seconds(val: Any) -> int:
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, str) and val.endswith("s"):
        try:
            return int(float(val[:-1]))
        except ValueError:
            return 0
    return 0


def build_waypoint(spec: str | tuple[float, float]) -> dict[str, Any]:
    if isinstance(spec, tuple):
        return {"location": {"latLng": {"latitude": spec[0], "longitude": spec[1]}}}
    s = spec.strip()
    if "," in s:
        parts = s.split(",")
        if len(parts) == 2:
            try:
                lat, lon = float(parts[0].strip()), float(parts[1].strip())
                if -90 <= lat <= 90 and -180 <= lon <= 180:
                    return {"location": {"latLng": {"latitude": lat, "longitude": lon}}}
            except ValueError:
                pass
    return {"address": s}


def normalize_road_token(token: str) -> str:
    """Normalize highway identifiers like 'I-70 W', 'I 70', 'Interstate 70' -> 'I-70'."""
    t = token.upper().strip()
    t = re.sub(r"\b(NORTH|SOUTH|EAST|WEST|N|S|E|W|NB|SB|EB|WB)\b$", "", t).strip()
    m = re.match(r"^(?:INTERSTATE|I)[\s\-]*(\d+[A-Z]?)$", t)
    if m:
        return f"I-{m.group(1)}"
    m = re.match(r"^(?:US|U\.S\.|US\s+HIGHWAY|US\s+HWY|US\s+RTE)[\s\-]*(\d+[A-Z]?)$", t)
    if m:
        return f"US-{m.group(1)}"
    m = re.match(r"^([A-Z]{2})[\s\-]+(\d+[A-Z]?)$", t)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return re.sub(r"\s+", " ", t)


def extract_route_roads(route_obj: dict[str, Any]) -> set[str]:
    """Extract normalized highway/road numbers from route description and step instructions."""
    texts: list[str] = [str(route_obj.get("description") or "")]
    for leg in route_obj.get("legs") or []:
        for step in leg.get("steps") or []:
            nav = step.get("navigationInstruction") or {}
            if nav.get("instructions"):
                texts.append(str(nav["instructions"]))
    combined = "\n".join(texts)
    roads: set[str] = set()
    for pat in (
        r"\b(?:I|Interstate)[\s\-]+\d+[A-Z]?\b",
        r"\b(?:US|U\.S\.|US\s+Highway)[\s\-]+\d+[A-Z]?\b",
        r"\b[A-Z]{2}-\d+[A-Z]?\b",
        r"\b(?:SR|State\s+Route|Rte|Route|Hwy|Highway)[\s\-]+\d+[A-Z]?\b",
    ):
        for match in re.findall(pat, combined, flags=re.IGNORECASE):
            roads.add(normalize_road_token(match))
    return roads


def extract_step_profile(
    route_obj: dict[str, Any],
    total_duration_sec: int,
    total_distance_meters: int,
) -> list[tuple[float, float]]:
    """Build cumulative (miles, elapsed_seconds) waypoints from route steps, scaled to live ETA."""
    raw: list[tuple[float, float]] = [(0.0, 0.0)]
    acc_m = 0.0
    acc_s = 0.0
    for leg in route_obj.get("legs") or []:
        for step in leg.get("steps") or []:
            dm = float(step.get("distanceMeters") or 0.0)
            ds = float(parse_duration_seconds(step.get("staticDuration")))
            if dm <= 0.0 and ds <= 0.0:
                continue
            acc_m += dm
            acc_s += ds
            raw.append((acc_m / 1609.344, acc_s))
    if len(raw) <= 1 or acc_m <= 0.0 or acc_s <= 0.0:
        return []
    target_mi = (total_distance_meters / 1609.344) if total_distance_meters > 0 else raw[-1][0]
    target_s = float(total_duration_sec) if total_duration_sec > 0 else acc_s
    mi_scale = target_mi / raw[-1][0] if raw[-1][0] > 0 else 1.0
    sec_scale = target_s / raw[-1][1] if raw[-1][1] > 0 else 1.0
    return [(m * mi_scale, s * sec_scale) for m, s in raw]


def parse_departure_time(value: str | None) -> datetime | None:
    """Parse an ISO-8601 / RFC3339 timestamp string into a timezone-aware datetime."""
    raw = (value or "").strip()
    if not raw:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return dt


def resolve_anchor_time(
    departure_time: str | None,
    using_live_gps: bool = False,
    now: datetime | None = None,
) -> tuple[datetime, bool]:
    """Return (anchor_dt, is_future_departure) for ETA-matched weather forecasts."""
    cur = now if now is not None else datetime.now().astimezone()
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=datetime.now().astimezone().tzinfo)
    if using_live_gps or not departure_time:
        return cur, False
    dep = parse_departure_time(departure_time)
    if dep is not None and dep > cur + timedelta(minutes=5):
        return dep, True
    return cur, False


def estimate_eta_seconds(
    miles_ahead: float,
    primary: RouteSummary | None,
    fallback_mph: float = 60.0,
) -> float:
    """Estimate travel time in seconds to a point miles_ahead along the route."""
    if miles_ahead <= 0.0:
        return 0.0
    if primary and primary.step_profile and len(primary.step_profile) >= 2:
        profile = primary.step_profile
        if miles_ahead >= profile[-1][0]:
            extra_mi = miles_ahead - profile[-1][0]
            avg_mph = (profile[-1][0] / (profile[-1][1] / 3600.0)) if profile[-1][1] > 0 else fallback_mph
            avg_mph = max(20.0, min(80.0, avg_mph))
            return profile[-1][1] + (extra_mi / avg_mph) * 3600.0
        for (m0, s0), (m1, s1) in zip(profile, profile[1:]):
            if m0 <= miles_ahead <= m1:
                if m1 <= m0:
                    return s1
                frac = (miles_ahead - m0) / (m1 - m0)
                return s0 + frac * (s1 - s0)
    if primary and primary.distance_miles > 0 and primary.duration_sec > 0:
        return (miles_ahead / primary.distance_miles) * primary.duration_sec
    return (miles_ahead / max(fallback_mph, 1.0)) * 3600.0


def estimate_arrival_time(
    anchor_dt: datetime,
    miles_ahead: float,
    primary: RouteSummary | None,
    fallback_mph: float = 60.0,
) -> datetime:
    """Estimate arrival datetime at a point miles_ahead from anchor_dt."""
    return anchor_dt + timedelta(seconds=estimate_eta_seconds(miles_ahead, primary, fallback_mph=fallback_mph))


def estimate_miles_at_seconds(
    target_seconds: float,
    primary: RouteSummary | None,
    fallback_mph: float = 60.0,
) -> float:
    """Inverse of estimate_eta_seconds: map elapsed drive seconds to miles along primary."""
    if target_seconds <= 0.0:
        return 0.0
    if primary and primary.step_profile and len(primary.step_profile) >= 2:
        profile = primary.step_profile
        if target_seconds >= profile[-1][1]:
            return profile[-1][0]
        for (m0, s0), (m1, s1) in zip(profile, profile[1:]):
            if s0 <= target_seconds <= s1:
                if s1 <= s0:
                    return m1
                frac = (target_seconds - s0) / (s1 - s0)
                return m0 + frac * (m1 - m0)
    if primary and primary.distance_miles > 0 and primary.duration_sec > 0:
        return min(primary.distance_miles, (target_seconds / primary.duration_sec) * primary.distance_miles)
    return (target_seconds / 3600.0) * max(fallback_mph, 1.0)


def fetch_places_along_route(
    api_key: str,
    query: str,
    primary: RouteSummary,
    anchor_dt: datetime,
    start_miles: float = 0.0,
    end_miles: float = 0.0,
    min_rating: float | None = None,
    max_off_route_miles: float = 5.0,
    open_now: bool = False,
    limit: int = 8,
    sort_by: str = "route",
) -> list[PlaceStop]:
    """Search Google Places API (New) along a sliced corridor of primary route."""
    if not primary.points or not primary.cum_miles:
        return []

    total_mi = primary.cum_miles[-1]
    win_start = max(0.0, min(start_miles, total_mi))
    win_end = total_mi if end_miles <= 0 else max(win_start, min(end_miles, total_mi))
    if win_end - win_start < 1.0:
        win_end = min(total_mi, win_start + 25.0)

    seg_pts, actual_start_mi, actual_end_mi = slice_route_segment(
        primary.points, primary.cum_miles, win_start, win_end, max_points=180
    )
    if len(seg_pts) < 2:
        return []

    enc = encode_polyline(seg_pts)
    request_count = min(20, max(limit * 2, 15))
    body: dict[str, Any] = {
        "textQuery": query,
        "maxResultCount": request_count,
        "searchAlongRouteParameters": {
            "polyline": {"encodedPolyline": enc},
        },
        "routingParameters": {
            "origin": {"latitude": seg_pts[0][0], "longitude": seg_pts[0][1]},
            "travelMode": "DRIVE",
        },
    }
    if min_rating is not None and min_rating > 0:
        # Google Places API accepts minRating in 0.5 increments between 0.0 and 5.0
        snapped = max(0.0, min(5.0, math.floor(min_rating * 2.0) / 2.0))
        if snapped > 0:
            body["minRating"] = snapped
    if open_now:
        body["openNow"] = True

    field_mask = ",".join([
        "places.id",
        "places.displayName",
        "places.shortFormattedAddress",
        "places.formattedAddress",
        "places.location",
        "places.rating",
        "places.userRatingCount",
        "places.nationalPhoneNumber",
        "places.currentOpeningHours.openNow",
        "places.businessStatus",
        "routingSummaries",
    ])
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": field_mask,
        "X-Goog-Maps-Solution-ID": GMP_SOLUTION_ID,
    }
    resp = http_json(PLACES_TEXT_SEARCH_URL, method="POST", headers=headers, body=body, timeout=20)
    places = resp.get("places") or []
    summaries = resp.get("routingSummaries") or []

    # Compute baseline static duration & distance for the sliced segment to estimate detour
    seg_live_sec = max(
        0.0,
        estimate_eta_seconds(actual_end_mi, primary) - estimate_eta_seconds(actual_start_mi, primary),
    )
    static_ratio = (
        (primary.static_duration_sec / primary.duration_sec)
        if primary.duration_sec > 0 and primary.static_duration_sec > 0
        else 1.0
    )
    seg_baseline_sec = seg_live_sec * static_ratio
    seg_baseline_mi = max(0.0, actual_end_mi - actual_start_mi)

    stops: list[PlaceStop] = []
    seen_ids: set[str] = set()
    for idx, pl in enumerate(places):
        pid = str(pl.get("id") or "")
        if pid and pid in seen_ids:
            continue
        status = str(pl.get("businessStatus") or "")
        if status in ("CLOSED_PERMANENTLY", "CLOSED_TEMPORARILY"):
            continue

        loc = pl.get("location") or {}
        if "latitude" not in loc or "longitude" not in loc:
            continue
        lat = float(loc["latitude"])
        lon = float(loc["longitude"])

        rating_val = pl.get("rating")
        rating = float(rating_val) if isinstance(rating_val, (int, float)) else None
        if min_rating is not None and (rating is None or rating < min_rating):
            continue

        off_mi, ahead_mi = nearest_route_match(lat, lon, primary.points, primary.cum_miles)
        if max_off_route_miles > 0 and off_mi > max_off_route_miles:
            continue
        # Keep within requested corridor bounds (with 5-mi tolerance for boundary exits)
        if ahead_mi < max(0.0, win_start - 5.0) or ahead_mi > win_end + 5.0:
            continue

        detour_min: float | None = None
        detour_mi: float | None = None
        if idx < len(summaries):
            legs = summaries[idx].get("legs") or []
            if len(legs) >= 2:
                tot_sec = sum(parse_duration_seconds(l.get("duration")) for l in legs)
                tot_mi = sum(float(l.get("distanceMeters") or 0.0) for l in legs) / 1609.344
                if seg_baseline_sec > 0 and tot_sec > 0:
                    detour_min = max(0.0, (tot_sec - seg_baseline_sec) / 60.0)
                if seg_baseline_mi > 0 and tot_mi > 0:
                    detour_mi = max(0.0, tot_mi - seg_baseline_mi)

        eta_sec = estimate_eta_seconds(ahead_mi, primary)
        eta_dt = anchor_dt + timedelta(seconds=eta_sec)
        name = str((pl.get("displayName") or {}).get("text") or "Unnamed place").strip()
        addr = str(pl.get("shortFormattedAddress") or pl.get("formattedAddress") or "").strip()
        addr = re.sub(r",?\s*USA$", "", addr)
        phone = str(pl.get("nationalPhoneNumber") or "").strip()
        reviews = pl.get("userRatingCount")
        review_count = int(reviews) if isinstance(reviews, (int, float)) else None
        open_state = (pl.get("currentOpeningHours") or {}).get("openNow")
        open_flag = bool(open_state) if isinstance(open_state, bool) else None

        if pid:
            seen_ids.add(pid)
        stops.append(
            PlaceStop(
                place_id=pid,
                name=name,
                address=addr,
                phone=phone,
                rating=rating,
                review_count=review_count,
                open_now=open_flag,
                miles_ahead=ahead_mi,
                eta_seconds=eta_sec,
                eta_iso=eta_dt.isoformat(),
                off_route_miles=off_mi,
                detour_minutes=detour_min,
                detour_miles=detour_mi,
                lat=lat,
                lon=lon,
            )
        )

    if sort_by == "rating":
        stops.sort(key=lambda s: (-(s.rating or 0.0), -(s.review_count or 0), s.off_route_miles))
        return stops[:limit]
    if sort_by == "detour":
        stops.sort(
            key=lambda s: (
                s.detour_minutes if s.detour_minutes is not None else s.off_route_miles * 3.0,
                s.off_route_miles,
                s.miles_ahead,
            )
        )
        return stops[:limit]

    # Default 'route' order: keep Google's top corridor-spread matches up to limit, then sort by milepost
    selected = stops[:limit]
    selected.sort(key=lambda s: s.miles_ahead)
    return selected


def fetch_google_routes(
    api_key: str,
    origin: str | tuple[float, float],
    destination: str | tuple[float, float],
    intermediates: list[str] | None = None,
    avoid_tolls: bool = False,
    avoid_highways: bool = False,
) -> list[RouteSummary]:
    """Call Google Routes API v2 computeRoutes with TRAFFIC_AWARE_OPTIMAL + TRAFFIC_ON_POLYLINE."""
    body: dict[str, Any] = {
        "origin": build_waypoint(origin),
        "destination": build_waypoint(destination),
        "travelMode": "DRIVE",
        "routingPreference": "TRAFFIC_AWARE_OPTIMAL",
        "computeAlternativeRoutes": True,
        "extraComputations": ["TRAFFIC_ON_POLYLINE"],
        "polylineQuality": "HIGH_QUALITY",
        "polylineEncoding": "ENCODED_POLYLINE",
        "languageCode": "en-US",
        "units": "IMPERIAL",
    }
    if intermediates:
        body["intermediates"] = [build_waypoint(w) for w in intermediates]
    if avoid_tolls or avoid_highways:
        body["routeModifiers"] = {
            "avoidTolls": avoid_tolls,
            "avoidHighways": avoid_highways,
        }

    field_mask = ",".join([
        "routes.description",
        "routes.duration",
        "routes.staticDuration",
        "routes.distanceMeters",
        "routes.warnings",
        "routes.routeLabels",
        "routes.polyline.encodedPolyline",
        "routes.travelAdvisory.speedReadingIntervals",
        "routes.legs.steps.navigationInstruction.instructions",
        "routes.legs.steps.distanceMeters",
        "routes.legs.steps.staticDuration",
    ])
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": field_mask,
        "X-Goog-Maps-Solution-ID": GMP_SOLUTION_ID,
    }
    data = http_json(ROUTES_API_URL, method="POST", headers=headers, body=body, timeout=25)
    routes: list[RouteSummary] = []
    for r in data.get("routes") or []:
        enc = (r.get("polyline") or {}).get("encodedPolyline") or ""
        pts = decode_polyline(enc) if enc else []
        cum = cumulative_distances_miles(pts)
        advisory = r.get("travelAdvisory") or {}
        dur_sec = parse_duration_seconds(r.get("duration"))
        dist_m = int(r.get("distanceMeters") or 0)
        routes.append(
            RouteSummary(
                description=r.get("description") or "Primary route",
                duration_sec=dur_sec,
                static_duration_sec=parse_duration_seconds(r.get("staticDuration")),
                distance_meters=dist_m,
                encoded_polyline=enc,
                points=pts,
                cum_miles=cum,
                speed_intervals=list(advisory.get("speedReadingIntervals") or []),
                warnings=list(r.get("warnings") or []),
                route_labels=list(r.get("routeLabels") or []),
                route_roads=extract_route_roads(r),
                step_profile=extract_step_profile(r, dur_sec, dist_m),
            )
        )
    return routes


def analyze_google_routes(
    routes: list[RouteSummary],
    lookahead_miles: float,
    delay_threshold_min: float,
) -> list[AlertIssue]:
    """Identify significant traffic jams, overall delays, and faster alternate routes."""
    if not routes:
        return []
    issues: list[AlertIssue] = []
    primary = routes[0]

    # 1. Overall route traffic delay above threshold
    if primary.delay_minutes >= delay_threshold_min:
        issues.append(
            AlertIssue(
                issue_id=f"routes:delay:{primary.description}",
                source="routes",
                category="Traffic Delay",
                severity="high" if primary.delay_minutes >= delay_threshold_min * 1.5 else "moderate",
                title=f"{int(round(primary.delay_minutes))} min traffic delay on {primary.description}",
                details=(
                    f"ETA {format_duration(primary.duration_sec)}, normally "
                    f"{format_duration(primary.static_duration_sec)}."
                ),
                miles_ahead=0.0,
                delay_minutes=primary.delay_minutes,
            )
        )

    # 2. Distinct TRAFFIC_JAM segments on the polyline within lookahead window
    pts = primary.points
    cum = primary.cum_miles
    if pts and primary.speed_intervals:
        jams: list[tuple[float, float, tuple[float, float]]] = []
        for iv in primary.speed_intervals:
            speed = iv.get("speed")
            if speed != "TRAFFIC_JAM":
                continue
            start_i = int(iv.get("startPolylinePointIndex") or 0)
            end_i = min(int(iv.get("endPolylinePointIndex") or start_i), len(pts) - 1)
            if start_i >= len(pts):
                continue
            ahead_mi = cum[start_i]
            if lookahead_miles > 0 and ahead_mi > lookahead_miles:
                continue
            seg_len_mi = max(0.1, cum[end_i] - cum[start_i])
            mid_pt = pts[(start_i + end_i) // 2]
            # Merge jams within 3 miles of each other
            if jams and ahead_mi - (jams[-1][0] + jams[-1][1]) <= 3.0:
                prev_ahead, prev_len, prev_pt = jams[-1]
                new_end = max(prev_ahead + prev_len, ahead_mi + seg_len_mi)
                jams[-1] = (prev_ahead, new_end - prev_ahead, prev_pt)
            else:
                jams.append((ahead_mi, seg_len_mi, mid_pt))

        for ahead_mi, jam_len_mi, (jlat, jlon) in jams:
            # Filter out tiny 0.2 mi stoplight blips unless overall delay is high
            if jam_len_mi < 0.8 and primary.delay_minutes < delay_threshold_min:
                continue
            bucket = int(round(jlat * 20)), int(round(jlon * 20))
            issues.append(
                AlertIssue(
                    issue_id=f"routes:jam:{bucket[0]}:{bucket[1]}",
                    source="routes",
                    category="Traffic Jam",
                    severity="high" if jam_len_mi >= 2.0 else "moderate",
                    title=f"Heavy traffic ({jam_len_mi:.1f} mi long), {ahead_mi:.0f} mi ahead",
                    details=f"Stopped or crawling traffic on {primary.description}.",
                    miles_ahead=ahead_mi,
                    delay_minutes=primary.delay_minutes if primary.delay_minutes >= 5 else None,
                    lat=jlat,
                    lon=jlon,
                )
            )

    # 3. Alternative routes — surface if any alternate is noticeably faster or close when primary is delayed
    for alt in routes[1:]:
        savings_min = (primary.duration_sec - alt.duration_sec) / 60.0
        if savings_min >= delay_threshold_min:
            issues.append(
                AlertIssue(
                    issue_id=f"routes:alt:{alt.description}",
                    source="routes",
                    category="Faster Alternate Route",
                    severity="high",
                    title=f"Faster route via {alt.description} saves {int(round(savings_min))} min",
                    details=(
                        f"{format_duration(alt.duration_sec)} vs "
                        f"{format_duration(primary.duration_sec)}."
                    ),
                    miles_ahead=0.0,
                    delay_minutes=savings_min,
                )
            )

    return issues


# ---------------------------------------------------------------------------
# Provider 2: TomTom Traffic Incidents API v5
# ---------------------------------------------------------------------------

def extract_incident_points(geometry: dict[str, Any]) -> list[tuple[float, float]]:
    gtype = geometry.get("type")
    coords = geometry.get("coordinates")
    if not coords:
        return []
    if gtype == "Point" and len(coords) >= 2:
        return [(float(coords[1]), float(coords[0]))]
    if gtype == "LineString":
        return [(float(c[1]), float(c[0])) for c in coords if isinstance(c, list) and len(c) >= 2]
    if gtype == "MultiLineString":
        pts: list[tuple[float, float]] = []
        for line in coords:
            for c in line:
                if isinstance(c, list) and len(c) >= 2:
                    pts.append((float(c[1]), float(c[0])))
        return pts
    return []


def incident_matches_route_roads(
    props: dict[str, Any],
    route_roads: set[str] | None,
    dist_miles: float,
    delay_threshold_min: float = 15.0,
) -> bool:
    """Filter out adjacent local/county roads and exit ramps near an interstate."""
    if not route_roads:
        return True
    raw_roads = [str(r).strip() for r in (props.get("roadNumbers") or []) if str(r).strip()]
    if raw_roads:
        inc_roads = {normalize_road_token(r) for r in raw_roads}
        return bool(inc_roads & route_roads)
    # Unnamed local street / overpass / exit ramp:
    # On interstate routes, skip unless it causes a real measured delay above threshold.
    delay_sec = props.get("delay")
    delay_min = (float(delay_sec) / 60.0) if isinstance(delay_sec, (int, float)) and delay_sec > 0 else 0.0
    if any(r.startswith("I-") for r in route_roads):
        return delay_min >= delay_threshold_min and dist_miles <= 0.022
    return dist_miles <= 0.022


def fetch_tomtom_incidents(
    api_key: str,
    lookahead_points: list[tuple[float, float]],
    full_points: list[tuple[float, float]],
    full_cum_miles: list[float],
    delay_threshold_min: float,
    route_corridor_miles: float = 0.08,
    route_roads: set[str] | None = None,
    strict_watch_zone: bool = False,
) -> list[AlertIssue]:
    """Query TomTom Traffic Incidents v5 along compact route bounding boxes and
    filter to impactful incidents actually intersecting the route corridor."""
    if not lookahead_points:
        return []
    bboxes = build_route_bboxes(lookahead_points)
    fields = (
        "{incidents{type,geometry{type,coordinates},"
        "properties{id,iconCategory,magnitudeOfDelay,"
        "events{description,code,iconCategory},"
        "startTime,endTime,from,to,length,delay,roadNumbers,timeValidity}}}"
    )

    seen_ids: set[str] = set()
    issues: list[AlertIssue] = []

    for min_lon, min_lat, max_lon, max_lat in bboxes:
        bbox_str = f"{min_lon},{min_lat},{max_lon},{max_lat}"
        params = urllib.parse.urlencode({
            "key": api_key,
            "bbox": bbox_str,
            "fields": fields,
            "language": "en-US",
            "timeValidityFilter": "present",
        })
        url = f"{TOMTOM_INCIDENTS_URL}?{params}"
        data = http_json(url, method="GET", timeout=20)
        for inc in data.get("incidents") or []:
            props = inc.get("properties") or {}
            inc_id = str(props.get("id") or "")
            if not inc_id or inc_id in seen_ids:
                continue
            seen_ids.add(inc_id)

            inc_pts = extract_incident_points(inc.get("geometry") or {})
            if not inc_pts:
                continue

            # Check whether this incident actually sits on our route (check start, mid, end)
            sample_pts = [inc_pts[0], inc_pts[len(inc_pts) // 2], inc_pts[-1]]
            dists_ahead = [
                (nearest_route_match(lat, lon, full_points, full_cum_miles), (lat, lon))
                for lat, lon in sample_pts
            ]
            # For multi-point line incidents, ensure at least start or midpoint is tightly on route
            (best_dist, best_ahead), best_pt = min(dists_ahead, key=lambda x: x[0][0])
            if best_dist > route_corridor_miles:
                continue

            if not incident_matches_route_roads(props, route_roads, best_dist, delay_threshold_min):
                continue

            issue = classify_tomtom_incident(
                props,
                best_ahead,
                best_pt,
                delay_threshold_min,
                strict_watch_zone=strict_watch_zone,
            )
            if issue:
                issues.append(issue)

    return issues


def classify_tomtom_incident(
    props: dict[str, Any],
    miles_ahead: float,
    point: tuple[float, float],
    delay_threshold_min: float,
    strict_watch_zone: bool = False,
) -> AlertIssue | None:
    raw_cat = props.get("iconCategory", 0)
    category = TOMTOM_ICON_CATEGORIES.get(raw_cat, str(raw_cat))
    raw_mag = props.get("magnitudeOfDelay", 0)
    magnitude = TOMTOM_MAGNITUDES.get(raw_mag, str(raw_mag)).lower()

    delay_sec = props.get("delay")
    has_delay = isinstance(delay_sec, (int, float)) and delay_sec > 0
    delay_min = (float(delay_sec) / 60.0) if has_delay else 0.0

    is_road_closed = category == "Road Closed"
    is_major_accident = category == "Accident" and (
        strict_watch_zone
        or delay_min >= max(10.0, delay_threshold_min * 0.67)
        or (not has_delay and magnitude in ("major", "undefined"))
        or (magnitude == "major" and delay_min >= 5.0)
    )
    is_lane_closed_watch = strict_watch_zone and category == "Lane Closed" and (delay_min >= 5.0 or magnitude in ("moderate", "major"))
    is_severe_hazard = category in ("Ice", "Flooding", "Fog", "Dangerous Conditions", "Wind") and (
        strict_watch_zone or magnitude in ("moderate", "major", "undefined")
    )
    # Only trust "major" magnitude as a big delay when delay is unknown or actually >= threshold
    is_big_delay = delay_min >= delay_threshold_min or (not has_delay and magnitude == "major")

    if not (is_road_closed or is_major_accident or is_lane_closed_watch or is_severe_hazard or is_big_delay):
        return None

    roads = ", ".join(props.get("roadNumbers") or [])
    events = [
        e.get("description", "").strip()
        for e in (props.get("events") or [])
        if isinstance(e, dict) and e.get("description")
    ]
    event_desc = "; ".join(dict.fromkeys(events)) or category
    loc_from = (props.get("from") or "").strip()
    loc_to = (props.get("to") or "").strip()
    loc_span = f"{loc_from} to {loc_to}" if loc_from and loc_to else (loc_from or loc_to)

    road_prefix = f"{roads} " if roads else ""
    delay_suffix = f", +{int(round(delay_min))} min" if delay_min >= 1 else ""
    title = f"{road_prefix}{category}{delay_suffix}, {miles_ahead:.0f} mi ahead"

    detail_parts: list[str] = []
    if event_desc.lower() != category.lower():
        detail_parts.append(event_desc)
    if loc_span:
        detail_parts.append(f"near {loc_span}")
    details = ", ".join(detail_parts).strip()
    if details:
        details = details[0].upper() + details[1:] + "."

    severity = "critical" if is_road_closed else ("high" if (is_major_accident or magnitude == "major" or delay_min >= delay_threshold_min * 1.5) else "moderate")
    inc_id = str(props.get("id") or hashlib.sha1(title.encode()).hexdigest()[:12])

    return AlertIssue(
        issue_id=f"tomtom:{inc_id}",
        source="tomtom",
        category=category,
        severity=severity,
        title=title,
        details=details,
        miles_ahead=miles_ahead,
        delay_minutes=delay_min if delay_min >= 1 else None,
        lat=point[0],
        lon=point[1],
    )


# ---------------------------------------------------------------------------
# Provider 3: National Weather Service Active Alerts & ETA Forecasts (api.weather.gov)
# ---------------------------------------------------------------------------

_NWS_MEM_GRID_CACHE: dict[str, dict[str, str]] = {}
_NWS_MEM_HOURLY_CACHE: dict[str, list[dict[str, Any]]] = {}


def fetch_nws_alerts_for_points(
    sample_points: list[tuple[float, float, float]],
    user_agent: str = DEFAULT_NWS_USER_AGENT,
    anchor_dt: datetime | None = None,
    primary: RouteSummary | None = None,
    is_future_departure: bool = False,
) -> list[AlertIssue]:
    """Query free NWS Active Alerts along sampled (lat, lon, miles_ahead) points.

    When anchor_dt is provided, filters out alerts that expire before the user's
    estimated arrival time at that point and annotates arrival time for distant points.
    """
    seen_ids: set[str] = set()
    issues: list[AlertIssue] = []
    headers = {
        "User-Agent": user_agent or DEFAULT_NWS_USER_AGENT,
        "Accept": "application/geo+json",
    }

    for lat, lon, miles_ahead in sample_points:
        url = f"{NWS_ALERTS_URL}?point={lat:.4f},{lon:.4f}"
        try:
            data = http_json(url, method="GET", headers=headers, timeout=15)
        except Exception:
            continue

        eta_dt = (
            estimate_arrival_time(anchor_dt, miles_ahead, primary)
            if anchor_dt is not None
            else None
        )

        for feat in data.get("features") or []:
            props = feat.get("properties") or {}
            alert_id = str(props.get("id") or feat.get("id") or "")
            if not alert_id or alert_id in seen_ids:
                continue

            event = (props.get("event") or "").strip()
            severity_raw = (props.get("severity") or "").strip().lower()
            event_lc = event.lower()
            if any(ig in event_lc for ig in IGNORED_NWS_KEYWORDS):
                continue
            is_driving_hazard = any(kw in event_lc for kw in IMPACTFUL_NWS_KEYWORDS)
            if not (is_driving_hazard or severity_raw in ("extreme", "severe")):
                continue

            onset = (props.get("onset") or props.get("effective") or "").strip()
            ends = (props.get("ends") or props.get("expires") or "").strip()
            onset_dt = parse_departure_time(onset)
            ends_dt = parse_departure_time(ends)
            if eta_dt is not None and ends_dt is not None and ends_dt < eta_dt - timedelta(minutes=30):
                # Alert will already have expired before the driver reaches this area.
                continue
            if eta_dt is not None and onset_dt is not None and onset_dt > eta_dt + timedelta(hours=3):
                # Alert does not start until well after the driver clears this area.
                continue

            seen_ids.add(alert_id)
            sender = (props.get("senderName") or "").replace("NWS ", "").strip()

            sev = "critical" if severity_raw == "extreme" else ("high" if severity_raw == "severe" or "warning" in event_lc else "moderate")
            short_end = format_short_time(ends)
            detail_bits: list[str] = []
            if sender:
                detail_bits.append(f"near {sender}")
            if short_end:
                detail_bits.append(f"until {short_end}")
            if eta_dt is not None and (miles_ahead >= 15.0 or is_future_departure):
                detail_bits.append(f"(est. arrival {format_eta_clock(eta_dt)})")
            details = ("Active " + " ".join(detail_bits) + ".") if detail_bits else ""

            issues.append(
                AlertIssue(
                    issue_id=f"nws:{alert_id}",
                    source="nws",
                    category="Weather Alert",
                    severity=sev,
                    title=f"{event}, {miles_ahead:.0f} mi ahead",
                    details=details,
                    miles_ahead=miles_ahead,
                    lat=lat,
                    lon=lon,
                )
            )
    return issues


# ---------------------------------------------------------------------------
# ETA-Matched Hourly Weather Forecasts & Special Watch Zones
# ---------------------------------------------------------------------------

MOUNTAIN_HAZARD_TERMS = (
    "snow",
    "sleet",
    "freezing",
    "ice",
    "wintry",
    "flurr",
    "squall",
    "fog",
    "thunder",
    "hail",
    "blizzard",
)


def parse_wind_mph(wind_str: str) -> int:
    nums = [int(n) for n in re.findall(r"\d+", wind_str or "")]
    return max(nums) if nums else 0


def classify_hourly_period_hazard(period: dict[str, Any]) -> str | None:
    """Return a concise hazard description if an NWS hourly period poses a driving hazard."""
    per_sf = str(period.get("shortForecast") or "").strip()
    per_lc = per_sf.lower()
    per_temp = period.get("temperature")
    wind_mph = parse_wind_mph(str(period.get("windSpeed") or ""))
    has_precip_hazard = any(term in per_lc for term in MOUNTAIN_HAZARD_TERMS)
    has_cold_rain = (
        ("rain" in per_lc or "shower" in per_lc)
        and isinstance(per_temp, (int, float))
        and per_temp <= 36
    )
    has_high_wind = wind_mph >= 25
    if has_precip_hazard or has_cold_rain:
        return per_sf
    if has_high_wind:
        return f"gusty winds ({period.get('windSpeed')})"
    return None


def fetch_nws_point_meta(
    lat: float,
    lon: float,
    user_agent: str = DEFAULT_NWS_USER_AGENT,
) -> dict[str, str]:
    """Resolve and cache NWS grid metadata (forecastHourly URL and City, ST label)."""
    key = f"{lat:.2f},{lon:.2f}"
    if key in _NWS_MEM_GRID_CACHE:
        return _NWS_MEM_GRID_CACHE[key]

    disk_cache = read_json(NWS_CACHE_FILE) or {}
    cached = disk_cache.get(key)
    if isinstance(cached, dict) and cached.get("forecastHourly"):
        meta = {
            "forecastHourly": str(cached.get("forecastHourly") or ""),
            "label": str(cached.get("label") or ""),
        }
        _NWS_MEM_GRID_CACHE[key] = meta
        return meta

    headers = {
        "User-Agent": user_agent or DEFAULT_NWS_USER_AGENT,
        "Accept": "application/geo+json",
    }
    pts = http_json(f"https://api.weather.gov/points/{lat:.4f},{lon:.4f}", method="GET", headers=headers, timeout=15)
    props = pts.get("properties") or {}
    hourly_url = str(props.get("forecastHourly") or "").strip()
    rel = (props.get("relativeLocation") or {}).get("properties") or {}
    city = str(rel.get("city") or "").strip()
    state = str(rel.get("state") or "").strip()
    label = f"{city}, {state}" if (city and state) else (city or "")

    meta = {"forecastHourly": hourly_url, "label": label}
    if hourly_url:
        _NWS_MEM_GRID_CACHE[key] = meta
        try:
            disk_cache[key] = meta
            # Keep cache compact
            if len(disk_cache) > 500:
                for old_k in list(disk_cache.keys())[:-400]:
                    disk_cache.pop(old_k, None)
            atomic_write_json(NWS_CACHE_FILE, disk_cache)
        except Exception:
            pass
    return meta


def fetch_nws_hourly_periods(
    lat: float,
    lon: float,
    user_agent: str = DEFAULT_NWS_USER_AGENT,
) -> tuple[list[dict[str, Any]], str]:
    """Fetch full NWS hourly forecast periods (~156h) and City, ST label for a point."""
    meta = fetch_nws_point_meta(lat, lon, user_agent=user_agent)
    hourly_url = meta.get("forecastHourly") or ""
    label = meta.get("label") or ""
    if not hourly_url:
        return [], label
    if hourly_url in _NWS_MEM_HOURLY_CACHE:
        return _NWS_MEM_HOURLY_CACHE[hourly_url], label
    headers = {
        "User-Agent": user_agent or DEFAULT_NWS_USER_AGENT,
        "Accept": "application/geo+json",
    }
    fc = http_json(hourly_url, method="GET", headers=headers, timeout=15)
    periods = list(((fc.get("properties") or {}).get("periods") or []))
    _NWS_MEM_HOURLY_CACHE[hourly_url] = periods
    return periods, label


def select_periods_for_eta(
    periods: list[dict[str, Any]],
    eta_dt: datetime,
    window_before_hours: int = 1,
    window_after_hours: int = 1,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Select the NWS hourly period matching eta_dt and a surrounding window.

    Returns (arrival_period, window_periods). Returns (None, []) if eta_dt is
    beyond the available NWS hourly forecast range.
    """
    if not periods:
        return None, []

    parsed: list[tuple[int, datetime, datetime, dict[str, Any]]] = []
    for idx, per in enumerate(periods):
        st = parse_departure_time(str(per.get("startTime") or ""))
        en = parse_departure_time(str(per.get("endTime") or ""))
        if st is None:
            continue
        if en is None:
            en = st + timedelta(hours=1)
        parsed.append((idx, st, en, per))

    if not parsed:
        return None, []

    first_start = parsed[0][1]
    last_end = parsed[-1][2]
    if eta_dt > last_end + timedelta(minutes=30):
        return None, []
    if eta_dt < first_start - timedelta(hours=2):
        return None, []

    match_pos = 0
    best_diff = float("inf")
    for pos, (_idx, st, _en, _per) in enumerate(parsed):
        diff = abs((eta_dt - st).total_seconds())
        if diff < best_diff:
            best_diff = diff
            match_pos = pos

    lo = max(0, match_pos - max(0, window_before_hours))
    hi = min(len(parsed), match_pos + max(0, window_after_hours) + 1)
    arrival_period = parsed[match_pos][3]
    window_periods = [p[3] for p in parsed[lo:hi]]
    return arrival_period, window_periods


def fetch_nws_point_window(
    lat: float,
    lon: float,
    hours: int = 6,
    user_agent: str = DEFAULT_NWS_USER_AGENT,
    target_dt: datetime | None = None,
) -> list[dict[str, Any]]:
    """Fetch NWS hourly forecast periods for a point (matched to target_dt if given)."""
    periods, _ = fetch_nws_hourly_periods(lat, lon, user_agent=user_agent)
    if target_dt is not None:
        _, window = select_periods_for_eta(periods, target_dt, window_before_hours=1, window_after_hours=max(1, hours - 2))
        return window
    return periods[:hours]


def sample_weather_checkpoints(
    points: list[tuple[float, float]],
    cum_miles: list[float],
    lookahead_miles: float,
    is_future_departure: bool = False,
) -> list[tuple[float, float, float]]:
    """Select representative (lat, lon, miles_ahead) waypoints for ETA-matched weather checks."""
    if not points or not cum_miles:
        return []
    total_mi = cum_miles[-1]
    if total_mi < 10.0 and not is_future_departure:
        return []

    max_mi = min(total_mi, lookahead_miles) if lookahead_miles > 0 else total_mi
    if lookahead_miles > 0:
        # Driving lookahead (e.g. next 200 mi): sample 2-3 ahead checkpoints (~75 mi, ~150 mi, end)
        targets = [d for d in (75.0, 150.0, max_mi) if d <= max_mi + 1.0 and d >= 20.0]
        if not targets and max_mi >= 15.0:
            targets = [max_mi]
        # Deduplicate close targets (within 30 mi)
        deduped: list[float] = []
        for t in targets:
            if not deduped or t - deduped[-1] >= 30.0:
                deduped.append(t)
        targets = deduped
    else:
        # Full-route briefing: pick up to 4 evenly spaced checkpoints ahead + destination
        if max_mi <= 80.0:
            targets = [max_mi]
        else:
            count = 4 if max_mi >= 350.0 else (3 if max_mi >= 180.0 else 2)
            step = max_mi / count
            targets = [step * i for i in range(1, count + 1)]

    samples: list[tuple[float, float, float]] = []
    for target_mi in targets:
        best_i = min(range(len(cum_miles)), key=lambda i: abs(cum_miles[i] - target_mi))
        lat, lon = points[best_i]
        samples.append((lat, lon, cum_miles[best_i]))
    return samples


def fetch_route_arrival_forecasts(
    points: list[tuple[float, float]],
    cum_miles: list[float],
    anchor_dt: datetime,
    primary: RouteSummary | None,
    lookahead_miles: float,
    is_future_departure: bool = False,
    user_agent: str = DEFAULT_NWS_USER_AGENT,
    existing_ids: set[str] | None = None,
    watch_zone_coords: list[tuple[float, float]] | None = None,
) -> tuple[list[AlertIssue], list[str]]:
    """Check NWS hourly weather at estimated arrival time along the route ahead.

    Returns (weather_hazard_issues, concise_eta_weather_summaries).
    """
    issues: list[AlertIssue] = []
    summaries: list[str] = []
    seen = existing_ids if existing_ids is not None else set()
    wz_coords = watch_zone_coords or []

    checkpoints = sample_weather_checkpoints(
        points,
        cum_miles,
        lookahead_miles=lookahead_miles,
        is_future_departure=is_future_departure,
    )
    if not checkpoints:
        return issues, summaries

    for lat, lon, miles_ahead in checkpoints:
        eta_dt = estimate_arrival_time(anchor_dt, miles_ahead, primary)
        try:
            periods, place_label = fetch_nws_hourly_periods(lat, lon, user_agent=user_agent)
        except Exception:
            continue
        arrival_p, window_p = select_periods_for_eta(periods, eta_dt, window_before_hours=1, window_after_hours=1)
        if not arrival_p:
            continue

        slot_dt = parse_departure_time(str(arrival_p.get("startTime") or "")) or eta_dt
        eta_str = format_eta_clock(slot_dt)
        loc_name = place_label or f"{miles_ahead:.0f} mi ahead"
        temp = arrival_p.get("temperature")
        sf = str(arrival_p.get("shortForecast") or "").strip()
        temp_txt = f"{int(temp)}F" if isinstance(temp, (int, float)) else ""
        bits = [b for b in (temp_txt, sf) if b]
        if bits:
            summaries.append(f"{loc_name} (est. {eta_str}): {', '.join(bits)}")

        # Skip duplicate hazard alert if this checkpoint sits right inside a watch zone
        near_watch_zone = any(haversine_miles(lat, lon, wz_lat, wz_lon) <= 35.0 for wz_lat, wz_lon in wz_coords)
        if near_watch_zone:
            continue

        for per in window_p:
            hazard = classify_hourly_period_hazard(per)
            if not hazard:
                continue
            per_dt = parse_departure_time(str(per.get("startTime") or "")) or slot_dt
            per_temp = per.get("temperature")
            per_temp_txt = f", {int(per_temp)}F" if isinstance(per_temp, (int, float)) else ""
            bucket_day = per_dt.strftime("%Y%m%d")
            hid = f"nws_fc:{round(lat, 1)}:{round(lon, 1)}:{bucket_day}:{hashlib.sha1(hazard.lower().encode()).hexdigest()[:8]}"
            if hid in seen:
                break
            seen.add(hid)
            sev = "high" if any(k in hazard.lower() for k in ("freezing", "ice", "blizzard", "squall", "thunder", "sleet")) else "moderate"
            issues.append(
                AlertIssue(
                    issue_id=hid,
                    source="nws_forecast",
                    category="Weather Forecast",
                    severity=sev,
                    title=f"Forecast near {loc_name} (est. {format_eta_clock(per_dt)}), {miles_ahead:.0f} mi ahead",
                    details=f"{hazard}{per_temp_txt} expected around your arrival.",
                    miles_ahead=miles_ahead,
                    lat=lat,
                    lon=lon,
                )
            )
            break

    return issues, summaries


def evaluate_watch_zones(
    watch_zones: list[dict[str, Any]],
    env: dict[str, str],
    origin: str | tuple[float, float],
    full_points: list[tuple[float, float]],
    full_cum_miles: list[float],
    existing_ids: set[str],
    anchor_dt: datetime | None = None,
    primary: RouteSummary | None = None,
    is_future_departure: bool = False,
) -> tuple[list[AlertIssue], list[str]]:
    """Monitor high-priority corridors (like mountain passes) with tighter thresholds
    and ETA-matched NWS hourly forecast checks until the driver clears them."""
    issues: list[AlertIssue] = []
    summaries: list[str] = []
    tomtom_key = (env.get("TOMTOM_API_KEY") or "").strip()
    nws_ua = (env.get("NWS_USER_AGENT") or DEFAULT_NWS_USER_AGENT).strip()
    effective_anchor = anchor_dt if anchor_dt is not None else datetime.now().astimezone()

    for zone in watch_zones:
        name = str(zone.get("name") or "Watch Zone")
        short_name = str(zone.get("short_name") or name)
        clear_below_lat = zone.get("clear_below_lat")
        if (
            isinstance(origin, tuple)
            and isinstance(clear_below_lat, (int, float))
            and origin[0] < float(clear_below_lat)
        ):
            continue

        raw_pts = zone.get("points") or []
        if not raw_pts:
            continue

        zone_issues: list[AlertIssue] = []
        zone_coords: list[tuple[float, float]] = [
            (float(p["lat"]), float(p["lon"])) for p in raw_pts if "lat" in p and "lon" in p
        ]
        zone_delay_min = float(zone.get("delay_threshold_min", 8.0))
        zone_roads = {normalize_road_token(r) for r in (zone.get("road_numbers") or [])}

        # 1. NWS active alerts across all watch-zone points (filtered by arrival ETA)
        nws_samples: list[tuple[float, float, float]] = []
        for lat, lon in zone_coords:
            if full_points:
                _, ahead = nearest_route_match(lat, lon, full_points, full_cum_miles)
            else:
                ahead = 0.0
            nws_samples.append((lat, lon, ahead))
        for alert in fetch_nws_alerts_for_points(
            nws_samples,
            user_agent=nws_ua,
            anchor_dt=effective_anchor,
            primary=primary,
            is_future_departure=is_future_departure,
        ):
            if alert.issue_id not in existing_ids:
                existing_ids.add(alert.issue_id)
                alert.title = f"{short_name}: {alert.title}"
                zone_issues.append(alert)

        # 2. ETA-matched NWS hourly forecast check on up to 3 representative corridor points
        forecast_pts = [p for p in raw_pts if p.get("forecast", True)][:3]
        temps: list[int] = []
        conds: list[str] = []
        eta_dts: list[datetime] = []
        hazard_notes: list[str] = []
        out_of_range = False
        for p in forecast_pts:
            label = str(p.get("label") or short_name)
            plat, plon = float(p["lat"]), float(p["lon"])
            if full_points:
                _, pt_ahead = nearest_route_match(plat, plon, full_points, full_cum_miles)
            else:
                pt_ahead = 0.0
            eta_dt = estimate_arrival_time(effective_anchor, pt_ahead, primary)
            try:
                periods, _ = fetch_nws_hourly_periods(plat, plon, user_agent=nws_ua)
            except Exception:
                continue
            arrival_p, window_p = select_periods_for_eta(periods, eta_dt, window_before_hours=1, window_after_hours=1)
            if not arrival_p:
                if periods:
                    out_of_range = True
                continue

            slot_dt = parse_departure_time(str(arrival_p.get("startTime") or "")) or eta_dt
            eta_dts.append(slot_dt)
            if isinstance(arrival_p.get("temperature"), (int, float)):
                temps.append(int(arrival_p["temperature"]))
            sf = str(arrival_p.get("shortForecast") or "").strip()
            if sf and sf not in conds:
                conds.append(sf)

            for per in window_p:
                reason = classify_hourly_period_hazard(per)
                if reason:
                    per_dt = parse_departure_time(str(per.get("startTime") or "")) or slot_dt
                    per_temp = per.get("temperature")
                    temp_txt = f"{int(per_temp)}F" if isinstance(per_temp, (int, float)) else ""
                    hazard_notes.append(f"{label} (est. {format_eta_clock(per_dt)}): {reason} {temp_txt}".strip())
                    break

        if hazard_notes:
            hid = f"watch_zone:wx:{hashlib.sha1((short_name + '|'.join(hazard_notes)).encode()).hexdigest()[:10]}"
            if hid not in existing_ids:
                existing_ids.add(hid)
                zone_issues.append(
                    AlertIssue(
                        issue_id=hid,
                        source="watch_zone",
                        category="Mountain Weather",
                        severity="high",
                        title=f"{short_name}: Mountain weather watch",
                        details="; ".join(hazard_notes[:2]) + ".",
                        miles_ahead=min((x[2] for x in nws_samples), default=0.0),
                    )
                )

        # 3. Tighter TomTom scan on the mountain corridor (even if > 200 mi away)
        if tomtom_key and zone_coords:
            try:
                zt_issues = fetch_tomtom_incidents(
                    api_key=tomtom_key,
                    lookahead_points=zone_coords,
                    full_points=full_points or zone_coords,
                    full_cum_miles=full_cum_miles or cumulative_distances_miles(zone_coords),
                    delay_threshold_min=zone_delay_min,
                    route_corridor_miles=0.12,
                    route_roads=zone_roads or None,
                    strict_watch_zone=True,
                )
                for zi in zt_issues:
                    if zi.issue_id not in existing_ids:
                        existing_ids.add(zi.issue_id)
                        zi.title = f"{short_name}: {zi.title}"
                        zone_issues.append(zi)
            except Exception:
                pass

        issues.extend(zone_issues)

        # Build concise 1-line summary anchored to estimated arrival time
        eta_label = format_eta_range(eta_dts)
        zone_header = f"{short_name} ({eta_label})" if eta_label else short_name
        if out_of_range and not temps and not conds:
            summaries.append(f"{zone_header}: beyond NWS hourly forecast range.")
        else:
            temp_str = ""
            if temps:
                lo, hi = min(temps), max(temps)
                temp_str = f"{lo}F" if lo == hi else f"{lo}-{hi}F"
            cond_str = conds[0] if conds else "conditions unavailable"
            status_str = "clear" if not zone_issues else f"{len(zone_issues)} alert(s)"
            bits = [b for b in (temp_str, cond_str, status_str) if b]
            summaries.append(f"{zone_header}: {', '.join(bits)}.")

    return issues, summaries


# ---------------------------------------------------------------------------
# Telegram Delivery
# ---------------------------------------------------------------------------

def send_telegram_message(text: str, env: dict[str, str]) -> bool:
    token = (env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_ids_raw = (env.get("ROUTE_SCOUT_CHAT_IDS") or env.get("ALLOWED_CHAT_IDS") or "").strip()
    if not token or not chat_ids_raw:
        print("Telegram credentials not configured (TELEGRAM_BOT_TOKEN / ALLOWED_CHAT_IDS).", file=sys.stderr)
        return False

    chat_ids = [int(x.strip()) for x in chat_ids_raw.split(",") if x.strip()]
    ok_all = True
    for cid in chat_ids:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": cid,
            "text": text[:4000],
            "disable_web_page_preview": True,
        }
        try:
            res = http_json(url, method="POST", body=payload, timeout=20)
            if not res.get("ok"):
                ok_all = False
        except Exception as exc:
            print(f"Telegram send failed for chat {cid}: {exc}", file=sys.stderr)
            ok_all = False
    return ok_all


# ---------------------------------------------------------------------------
# Formatting & Deduplication
# ---------------------------------------------------------------------------

def format_duration(seconds: int) -> str:
    mins = int(round(seconds / 60.0))
    hrs, rem = divmod(mins, 60)
    if hrs and rem:
        return f"{hrs} hrs {rem} min" if hrs != 1 else f"1 hr {rem} min"
    if hrs:
        return f"{hrs} hrs" if hrs != 1 else "1 hr"
    return f"{rem} min"


def format_short_time(iso_str: str) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str)
        now = datetime.now(dt.tzinfo)
        hour = dt.strftime("%I").lstrip("0") or "12"
        ampm = dt.strftime("%p")
        t_str = f"{hour}:{dt.strftime('%M')} {ampm}" if dt.minute else f"{hour} {ampm}"
        if dt.date() == now.date():
            return f"{t_str} today"
        return f"{dt.strftime('%a %b')} {dt.day} at {t_str}"
    except Exception:
        return ""


def format_eta_clock(dt: datetime, now: datetime | None = None) -> str:
    """Format an estimated arrival time concisely for quick reading or voice readout."""
    ref = (now if now is not None else datetime.now().astimezone())
    if dt.tzinfo is not None:
        ref = ref.astimezone(dt.tzinfo)
    # Round to nearest hour for clean hourly forecast wording
    rounded = (dt + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
    hour = rounded.strftime("%I").lstrip("0") or "12"
    ampm = rounded.strftime("%p")
    clock = f"{hour} {ampm}"
    day_diff = (rounded.date() - ref.date()).days
    if day_diff == 0:
        return clock
    if 0 < day_diff <= 6:
        return f"{rounded.strftime('%a')} {clock}"
    return f"{rounded.strftime('%b')} {rounded.day} {clock}"


def format_eta_range(dts: list[datetime], now: datetime | None = None) -> str:
    """Format a range of estimated arrival times across a corridor (e.g. 'est. Sat 2-3 PM')."""
    if not dts:
        return ""
    ordered = sorted(dts)
    lo = (ordered[0] + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
    hi = (ordered[-1] + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
    if lo == hi:
        return f"est. {format_eta_clock(lo, now=now)}"

    ref = (now if now is not None else datetime.now().astimezone())
    if lo.tzinfo is not None:
        ref = ref.astimezone(lo.tzinfo)
        hi = hi.astimezone(lo.tzinfo)

    lo_h = lo.strftime("%I").lstrip("0") or "12"
    hi_h = hi.strftime("%I").lstrip("0") or "12"
    lo_ap, hi_ap = lo.strftime("%p"), hi.strftime("%p")
    if lo.date() == hi.date():
        day_diff = (lo.date() - ref.date()).days
        prefix = "" if day_diff == 0 else (f"{lo.strftime('%a')} " if 0 < day_diff <= 6 else f"{lo.strftime('%b')} {lo.day} ")
        if lo_ap == hi_ap:
            return f"est. {prefix}{lo_h}-{hi_h} {hi_ap}"
        return f"est. {prefix}{lo_h} {lo_ap}-{hi_h} {hi_ap}"
    return f"est. {format_eta_clock(lo, now=now)}-{format_eta_clock(hi, now=now)}"


def severity_badge(severity: str) -> str:
    return {"critical": "ALERT:", "high": "Heads up:", "moderate": "Note:"}.get(severity, "")


def filter_new_or_escalated(
    issues: list[AlertIssue],
    notified: dict[str, dict[str, Any]],
    escalation_delta_min: float = 10.0,
) -> tuple[list[AlertIssue], dict[str, dict[str, Any]]]:
    """Return issues that haven't been alerted yet or worsened significantly."""
    to_send: list[AlertIssue] = []
    now_ts = time.time()
    next_notified = dict(notified)
    sev_rank = {"moderate": 1, "high": 2, "critical": 3}

    for issue in issues:
        prev = notified.get(issue.issue_id)
        should_notify = False
        if prev is None:
            should_notify = True
        else:
            prev_delay = float(prev.get("delay_minutes") or 0.0)
            cur_delay = float(issue.delay_minutes or 0.0)
            prev_rank = sev_rank.get(str(prev.get("severity")), 0)
            cur_rank = sev_rank.get(issue.severity, 0)
            if cur_rank > prev_rank:
                should_notify = True
            elif cur_delay - prev_delay >= escalation_delta_min:
                should_notify = True

        if should_notify:
            to_send.append(issue)
            next_notified[issue.issue_id] = {
                "title": issue.title,
                "severity": issue.severity,
                "delay_minutes": issue.delay_minutes or 0.0,
                "notified_at": now_ts,
            }
        else:
            next_notified[issue.issue_id]["last_seen_at"] = now_ts

    # Prune stale entries not seen in 4 hours
    next_notified = {
        k: v
        for k, v in next_notified.items()
        if now_ts - float(v.get("last_seen_at", v.get("notified_at", 0))) < 4 * 3600
    }
    return to_send, next_notified


def format_alert_message(
    trip_name: str,
    primary: RouteSummary | None,
    issues: list[AlertIssue],
    loc_label: str,
) -> str:
    """Concise, easy-to-read and Siri-friendly urgent alert."""
    del loc_label
    lines = [f"Route Scout Alert: {trip_name}"]
    if primary:
        delay_str = f", {int(round(primary.delay_minutes))} min delay" if primary.delay_minutes >= 3 else ", traffic clear"
        lines.append("")
        lines.append(
            f"{format_duration(primary.duration_sec)} left via {primary.description} "
            f"({primary.distance_miles:,.0f} mi{delay_str})."
        )

    ordered = sorted(
        issues,
        key=lambda x: (
            {"critical": 0, "high": 1, "moderate": 2}.get(x.severity, 3),
            x.miles_ahead if x.miles_ahead is not None else 9999.0,
        ),
    )
    if ordered:
        lines.append("")
        for issue in ordered[:3]:
            badge = severity_badge(issue.severity)
            prefix = f"{badge} " if badge else ""
            if issue.details:
                lines.append(f"- {prefix}{issue.title}. {issue.details}")
            else:
                lines.append(f"- {prefix}{issue.title}.")
        if len(ordered) > 3:
            lines.append(f"Plus {len(ordered) - 3} more alerts.")
    return "\n".join(lines)


def format_hourly_message(
    trip_name: str,
    primary: RouteSummary | None,
    issues: list[AlertIssue],
    lookahead_miles: float,
    watch_summaries: list[str] | None = None,
    weather_summaries: list[str] | None = None,
) -> str:
    """Very concise hourly driving check-in designed for quick reading or Siri readout."""
    lines = [f"Hourly Update: {trip_name}", ""]
    if primary:
        delay_str = f", {int(round(primary.delay_minutes))} min delay" if primary.delay_minutes >= 3 else ", clear"
        lines.append(
            f"{format_duration(primary.duration_sec)} left via {primary.description} "
            f"({primary.distance_miles:,.0f} mi{delay_str})."
        )
    else:
        lines.append("Route check completed.")

    if issues:
        ordered = sorted(
            issues,
            key=lambda x: (
                {"critical": 0, "high": 1, "moderate": 2}.get(x.severity, 3),
                x.miles_ahead if x.miles_ahead is not None else 9999.0,
            ),
        )
        summary_bits = [i.title for i in ordered[:2]]
        extra = f" (+{len(ordered) - 2} more)" if len(ordered) > 2 else ""
        lines.append(f"Next {lookahead_miles:.0f} mi: {'; '.join(summary_bits)}{extra}.")
    else:
        lines.append(f"Next {lookahead_miles:.0f} mi: All clear.")

    if watch_summaries:
        for ws in watch_summaries[:2]:
            lines.append(ws)
    elif weather_summaries:
        lines.append(f"Weather ahead: {weather_summaries[0]}.")
    return "\n".join(lines)


def format_briefing_message(
    trip_name: str,
    routes: list[RouteSummary],
    issues: list[AlertIssue],
    loc_label: str,
    warnings: list[str],
    detailed: bool = True,
    watch_footer: str | None = None,
    watch_summaries: list[str] | None = None,
    weather_summaries: list[str] | None = None,
    departure_label: str | None = None,
) -> str:
    """Easy-to-read departure or on-demand briefing (more detail at trip start)."""
    del loc_label
    lines = [f"Route Scout: {trip_name}"]
    if departure_label:
        lines.append(f"Planned Departure: {departure_label}")
    if routes:
        best = routes[0]
        delay_str = f", {int(round(best.delay_minutes))} min traffic delay" if best.delay_minutes >= 3 else ", normal traffic"
        lines.append("")
        lines.append(f"Best Route: {best.description}")
        lines.append(f"{format_duration(best.duration_sec)} ({best.distance_miles:,.0f} mi{delay_str})")

        alts = routes[1:3] if detailed else routes[1:2]
        if alts:
            lines.append("")
            lines.append("Other Options:")
            for alt in alts:
                diff_sec = alt.duration_sec - best.duration_sec
                if diff_sec >= 60:
                    diff_str = f", {format_duration(diff_sec)} slower"
                elif diff_sec <= -60:
                    diff_str = f", {format_duration(-diff_sec)} faster"
                else:
                    diff_str = ", same time"
                lines.append(f"- {alt.description}: {format_duration(alt.duration_sec)} ({alt.distance_miles:,.0f} mi{diff_str})")

    if watch_summaries:
        lines.append("")
        lines.append("Special Watch:")
        for ws in watch_summaries:
            lines.append(f"- {ws}")

    if weather_summaries:
        lines.append("")
        lines.append("Weather at ETA:")
        for wx in weather_summaries[:5]:
            lines.append(f"- {wx}")

    lines.append("")
    if issues:
        limit = 6 if detailed else 4
        lines.append("Ahead on Route:")
        for issue in sorted(issues, key=lambda x: x.miles_ahead if x.miles_ahead is not None else 9999.0)[:limit]:
            if issue.details:
                lines.append(f"- {issue.title}. {issue.details}")
            else:
                lines.append(f"- {issue.title}.")
        if len(issues) > limit:
            lines.append(f"- Plus {len(issues) - limit} more alerts further down the route.")
    else:
        lines.append("Ahead on Route: All clear. No major traffic, closures, or weather alerts.")

    if watch_footer:
        lines.append("")
        lines.append(watch_footer)
    if warnings:
        lines.append("")
        lines.extend(f"Note: {w}" for w in warnings)
    return "\n".join(lines)


def format_exact_eta(iso_str: str, now: datetime | None = None) -> str:
    """Format an arrival timestamp to the nearest 5 minutes (e.g. 'Sat 5:45 PM' or '3:15 PM')."""
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str)
    except ValueError:
        return ""
    ref = now if now is not None else datetime.now().astimezone()
    if dt.tzinfo is not None:
        ref = ref.astimezone(dt.tzinfo)
    # Round to nearest 5 minutes
    mins_total = dt.hour * 60 + dt.minute + (1 if dt.second >= 30 else 0)
    rounded_mins = int(round(mins_total / 5.0) * 5)
    day_carry, rem_mins = divmod(rounded_mins, 24 * 60)
    base = dt.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=day_carry, minutes=rem_mins)
    hour = base.strftime("%I").lstrip("0") or "12"
    ampm = base.strftime("%p")
    clock = f"{hour}:{base.strftime('%M')} {ampm}" if base.minute else f"{hour} {ampm}"
    day_diff = (base.date() - ref.date()).days
    if day_diff == 0:
        return clock
    if 0 < day_diff <= 6:
        return f"{base.strftime('%a')} {clock}"
    return f"{base.strftime('%b')} {base.day} {clock}"


def format_find_message(
    query: str,
    trip_name: str,
    primary: RouteSummary | None,
    stops: list[PlaceStop],
    window_label: str,
    departure_label: str | None = None,
) -> str:
    """Easy-to-read, Siri-friendly list of stops along the active route."""
    lines = [f"Route Scout Find: {query}"]
    meta: list[str] = [trip_name]
    if primary:
        meta.append(f"via {primary.description}")
    if window_label:
        meta.append(window_label)
    lines.append(" — ".join(meta))
    if departure_label:
        lines.append(f"Planned Departure: {departure_label}")

    if not stops:
        lines.append("")
        lines.append("No matching places found in that stretch of the route.")
        return "\n".join(lines)

    lines.append("")
    for idx, st in enumerate(stops, start=1):
        rating_str = ""
        if st.rating is not None:
            rev = f" ({st.review_count:,})" if st.review_count else ""
            rating_str = f" — {st.rating:.1f} stars{rev}"
        open_str = ""
        if st.open_now is True:
            open_str = " [Open]"
        elif st.open_now is False:
            open_str = " [Closed]"
        lines.append(f"{idx}. {st.name}{rating_str}{open_str}")

        eta_str = format_exact_eta(st.eta_iso)
        drive_str = format_duration(int(round(st.eta_seconds)))
        detour_bits: list[str] = [f"{st.off_route_miles:.1f} mi off route"]
        if st.detour_minutes is not None and st.detour_minutes >= 1.0:
            detour_bits.append(f"+{int(round(st.detour_minutes))} min detour")
        eta_part = f" ({drive_str}, est. {eta_str})" if eta_str else f" ({drive_str})"
        lines.append(f"   {st.miles_ahead:,.0f} mi ahead{eta_part} | {', '.join(detour_bits)}")

        detail_bits = [b for b in (st.address, st.phone) if b]
        if detail_bits:
            lines.append(f"   {' | '.join(detail_bits)}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Core Evaluation Pipeline
# ---------------------------------------------------------------------------

def resolve_live_origin(
    trip: dict[str, Any],
    stale_after_sec: int = 3600,
) -> tuple[str | tuple[float, float], str, bool]:
    """Return (origin_spec, human_label, live_expired_notice_needed)."""
    live = read_json(LIVE_LOC_FILE)
    now = time.time()
    if live and isinstance(live.get("lat"), (int, float)) and isinstance(live.get("lng"), (int, float)):
        updated_at = float(live.get("updated_at") or 0)
        age = now - updated_at
        live_period = int(live.get("live_period") or 0)
        expires_at = float(live.get("started_at") or updated_at) + live_period if live_period else 0
        is_expired = (expires_at > 0 and now > expires_at + 120) or age > stale_after_sec

        if not is_expired:
            age_min = max(0, int(age // 60))
            return (
                (float(live["lat"]), float(live["lng"])),
                f"Live GPS ({live['lat']:.4f}, {live['lng']:.4f}, {age_min}m ago)",
                False,
            )
        # Live location existed during this trip and expired
        trip_started = float(trip.get("started_at") or 0)
        if updated_at >= trip_started - 300:
            return (
                (float(live["lat"]), float(live["lng"])),
                f"Last GPS ({live['lat']:.4f}, {live['lng']:.4f}, expired {int(age // 60)}m ago)",
                True,
            )

    origin = str(trip.get("origin") or "")
    return origin, origin, False


def run_check(
    origin: str | tuple[float, float],
    destination: str | tuple[float, float],
    env: dict[str, str],
    lookahead_miles: float = 200.0,
    delay_threshold_min: float = 15.0,
    intermediates: list[str] | None = None,
    avoid_tolls: bool = False,
    avoid_highways: bool = False,
    fallback_points: list[tuple[float, float]] | None = None,
    watch_zones: list[dict[str, Any]] | None = None,
    departure_time: str | None = None,
    using_live_gps: bool = False,
) -> tuple[list[RouteSummary], list[AlertIssue], list[str], list[str], list[str]]:
    google_key = (env.get("GOOGLE_MAPS_API_KEY") or "").strip()
    tomtom_key = (env.get("TOMTOM_API_KEY") or "").strip()
    nws_ua = (env.get("NWS_USER_AGENT") or DEFAULT_NWS_USER_AGENT).strip()
    anchor_dt, is_future_departure = resolve_anchor_time(departure_time, using_live_gps=using_live_gps)

    routes: list[RouteSummary] = []
    issues: list[AlertIssue] = []
    warnings: list[str] = []
    watch_summaries: list[str] = []
    weather_summaries: list[str] = []

    if google_key:
        try:
            routes = fetch_google_routes(
                api_key=google_key,
                origin=origin,
                destination=destination,
                intermediates=intermediates,
                avoid_tolls=avoid_tolls,
                avoid_highways=avoid_highways,
            )
            issues.extend(analyze_google_routes(routes, lookahead_miles, delay_threshold_min))
        except Exception as exc:
            warnings.append(f"Google Routes API error: {exc}")
    else:
        warnings.append("GOOGLE_MAPS_API_KEY not set in ~/.config/route-scout/.env (skipping Google Routes).")

    primary = routes[0] if routes else None

    # Determine corridor geometry for TomTom & NWS
    if primary and primary.points:
        full_pts = primary.points
        full_cum = primary.cum_miles
    elif fallback_points:
        full_pts = fallback_points
        full_cum = cumulative_distances_miles(full_pts)
    else:
        full_pts = []
        full_cum = []

    wz_coords: list[tuple[float, float]] = []
    for wz in (watch_zones or []):
        for p in (wz.get("points") or []):
            if "lat" in p and "lon" in p:
                wz_coords.append((float(p["lat"]), float(p["lon"])))

    if full_pts:
        lookahead_pts = slice_lookahead(full_pts, full_cum, lookahead_miles)

        if tomtom_key:
            try:
                issues.extend(
                    fetch_tomtom_incidents(
                        api_key=tomtom_key,
                        lookahead_points=lookahead_pts,
                        full_points=full_pts,
                        full_cum_miles=full_cum,
                        delay_threshold_min=delay_threshold_min,
                        route_roads=primary.route_roads if primary else None,
                    )
                )
            except Exception as exc:
                warnings.append(f"TomTom Incidents API error: {exc}")
        else:
            warnings.append("TOMTOM_API_KEY not set in ~/.config/route-scout/.env (skipping TomTom incidents).")

        sample_pts = sample_points_every_miles(lookahead_pts, interval_miles=45.0)
        issues.extend(
            fetch_nws_alerts_for_points(
                sample_pts,
                user_agent=nws_ua,
                anchor_dt=anchor_dt,
                primary=primary,
                is_future_departure=is_future_departure,
            )
        )

        existing_ids = {i.issue_id for i in issues}
        fc_issues, weather_summaries = fetch_route_arrival_forecasts(
            points=full_pts,
            cum_miles=full_cum,
            anchor_dt=anchor_dt,
            primary=primary,
            lookahead_miles=lookahead_miles,
            is_future_departure=is_future_departure,
            user_agent=nws_ua,
            existing_ids=existing_ids,
            watch_zone_coords=wz_coords,
        )
        issues.extend(fc_issues)

    if watch_zones:
        existing_ids = {i.issue_id for i in issues}
        wz_issues, watch_summaries = evaluate_watch_zones(
            watch_zones=watch_zones,
            env=env,
            origin=origin,
            full_points=full_pts,
            full_cum_miles=full_cum,
            existing_ids=existing_ids,
            anchor_dt=anchor_dt,
            primary=primary,
            is_future_departure=is_future_departure,
        )
        issues.extend(wz_issues)

    return routes, issues, warnings, watch_summaries, weather_summaries


# ---------------------------------------------------------------------------
# Systemd Timer Control
# ---------------------------------------------------------------------------

def set_timer_active(active: bool, interval_minutes: int | None = None) -> None:
    if not shutil.which("systemctl"):
        if active:
            print(
                "Note: systemctl not found. Schedule 'route_scout.py tick' with cron or launchd for recurring checks.",
                file=sys.stderr,
            )
        return
    timer_unit = Path.home() / ".config" / "systemd" / "user" / "route-scout.timer"
    if not timer_unit.exists():
        if active:
            print(
                "Note: route-scout.timer is not installed yet. Run scripts/install_systemd.sh to enable background polling.",
                file=sys.stderr,
            )
        return
    if interval_minutes:
        content = timer_unit.read_text(encoding="utf-8")
        lines = []
        for line in content.splitlines():
            if line.startswith("OnUnitActiveSec="):
                lines.append(f"OnUnitActiveSec={interval_minutes}min")
            else:
                lines.append(line)
        timer_unit.write_text("\n".join(lines) + "\n", encoding="utf-8")
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)

    action = "enable" if active else "disable"
    subprocess.run(["systemctl", "--user", action, "--now", "route-scout.timer"], check=False)


def load_watch_zones_file(path_str: str | None) -> list[dict[str, Any]]:
    if not path_str:
        return []
    raw = json.loads(Path(path_str).expanduser().read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return [z for z in raw if isinstance(z, dict)]
    if isinstance(raw, dict) and isinstance(raw.get("watch_zones"), list):
        return [z for z in raw["watch_zones"] if isinstance(z, dict)]
    raise ValueError("Watch zones JSON must be a list of zone objects or {'watch_zones': [...]}.")


# ---------------------------------------------------------------------------
# CLI Commands
# ---------------------------------------------------------------------------

def cmd_check(args: argparse.Namespace) -> int:
    env = load_runtime_env()
    trip = read_json(TRIP_FILE) or {}
    origin_arg = args.origin or trip.get("origin") or env.get("ROUTE_SCOUT_DEFAULT_ORIGIN") or ""
    dest_arg = args.destination or trip.get("destination")
    if not dest_arg:
        print("Error: --destination is required when no active trip is configured.", file=sys.stderr)
        return 2

    if args.use_live and trip:
        origin, loc_label, _ = resolve_live_origin(trip)
    else:
        origin, loc_label = origin_arg, origin_arg

    if not origin:
        print(
            "Error: --origin is required (or set ROUTE_SCOUT_DEFAULT_ORIGIN in ~/.config/route-scout/.env).",
            file=sys.stderr,
        )
        return 2

    watch_zones = (
        load_watch_zones_file(args.watch_zones)
        if args.watch_zones
        else (trip.get("watch_zones") if not args.destination else None)
    )
    if args.departure_time is not None and args.departure_time.strip():
        if parse_departure_time(args.departure_time) is None:
            print(f"Error: invalid --departure-time '{args.departure_time}'. Use ISO-8601, e.g. 2026-12-26T10:00:00-05:00.", file=sys.stderr)
            return 2
    departure_time = (
        args.departure_time
        if args.departure_time is not None
        else (trip.get("departure_time") if not args.destination else None)
    )
    using_live = loc_label.startswith("Live GPS")
    anchor_dt, is_future_dep = resolve_anchor_time(departure_time, using_live_gps=using_live)

    routes, issues, warnings, watch_summaries, weather_summaries = run_check(
        origin=origin,
        destination=dest_arg,
        env=env,
        lookahead_miles=args.lookahead,
        delay_threshold_min=args.delay_min,
        intermediates=args.via,
        avoid_tolls=args.avoid_tolls,
        avoid_highways=args.avoid_highways,
        watch_zones=watch_zones,
        departure_time=departure_time,
        using_live_gps=using_live,
    )

    name = args.name or trip.get("name") or dest_arg
    dep_label = format_short_time(anchor_dt.isoformat()) if is_future_dep else None
    msg = format_briefing_message(
        name,
        routes,
        issues,
        loc_label,
        warnings,
        watch_summaries=watch_summaries,
        weather_summaries=weather_summaries,
        departure_label=dep_label,
    )
    print(msg)

    if args.json:
        print("\n---JSON---")
        print(json.dumps({
            "issues": [i.to_dict() for i in issues],
            "watch_summaries": watch_summaries,
            "weather_summaries": weather_summaries,
            "warnings": warnings,
        }, indent=2))

    if args.notify:
        send_telegram_message(msg, env)
    return 0


def cmd_find(args: argparse.Namespace) -> int:
    env = load_runtime_env()
    google_key = (env.get("GOOGLE_MAPS_API_KEY") or "").strip()
    if not google_key:
        print("Error: GOOGLE_MAPS_API_KEY is required in ~/.config/route-scout/.env for 'find'.", file=sys.stderr)
        return 2

    trip = read_json(TRIP_FILE) or {}
    origin_arg = args.origin or trip.get("origin") or env.get("ROUTE_SCOUT_DEFAULT_ORIGIN") or ""
    dest_arg = args.destination or trip.get("destination")
    if not dest_arg:
        print("Error: --destination is required when no active trip is configured.", file=sys.stderr)
        return 2

    if args.use_live and trip:
        origin, loc_label, _ = resolve_live_origin(trip)
    else:
        origin, loc_label = origin_arg, origin_arg

    if not origin:
        print(
            "Error: --origin is required (or set ROUTE_SCOUT_DEFAULT_ORIGIN in ~/.config/route-scout/.env).",
            file=sys.stderr,
        )
        return 2

    if args.departure_time is not None and args.departure_time.strip():
        if parse_departure_time(args.departure_time) is None:
            print(
                f"Error: invalid --departure-time '{args.departure_time}'. Use ISO-8601, e.g. 2026-12-26T10:00:00-05:00.",
                file=sys.stderr,
            )
            return 2

    departure_time = (
        args.departure_time
        if args.departure_time is not None
        else (trip.get("departure_time") if not args.destination else None)
    )
    using_live = loc_label.startswith("Live GPS")
    anchor_dt, is_future_dep = resolve_anchor_time(departure_time, using_live_gps=using_live)

    try:
        miles_range = parse_range_spec(args.miles)
        hours_range = parse_range_spec(args.hours)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    query = " ".join(args.query).strip()
    if not query:
        print("Error: search query cannot be empty.", file=sys.stderr)
        return 2

    routes = fetch_google_routes(
        api_key=google_key,
        origin=origin,
        destination=dest_arg,
        intermediates=args.via or (trip.get("intermediates") if not args.destination else None),
        avoid_tolls=args.avoid_tolls or bool(trip.get("avoid_tolls", False) if not args.destination else False),
        avoid_highways=args.avoid_highways or bool(trip.get("avoid_highways", False) if not args.destination else False),
    )
    if not routes:
        print("Error: could not compute route.", file=sys.stderr)
        return 1

    primary = routes[0]
    total_mi = primary.distance_miles
    start_mi = 0.0
    end_mi = total_mi
    window_label = f"Full route ({total_mi:,.0f} mi)"

    if hours_range is not None:
        h_lo, h_hi = hours_range
        start_mi = estimate_miles_at_seconds(h_lo * 3600.0, primary)
        end_mi = estimate_miles_at_seconds(h_hi * 3600.0, primary)
        if h_lo > 0:
            window_label = f"{h_lo:g}-{h_hi:g} hrs ahead"
        else:
            window_label = f"Next {h_hi:g} hrs"
    elif miles_range is not None:
        m_lo, m_hi = miles_range
        start_mi = m_lo
        end_mi = m_hi
        if m_lo > 0:
            window_label = f"Miles {m_lo:g}-{m_hi:g}"
        else:
            window_label = f"Next {m_hi:g} mi"
    elif using_live:
        # While actively driving, default to upcoming lookahead corridor
        default_la = min(200.0, float(trip.get("lookahead_miles", 150.0) or 150.0))
        start_mi = 0.0
        end_mi = min(total_mi, default_la)
        window_label = f"Next {end_mi:.0f} mi ahead"

    stops = fetch_places_along_route(
        api_key=google_key,
        query=query,
        primary=primary,
        anchor_dt=anchor_dt,
        start_miles=start_mi,
        end_miles=end_mi,
        min_rating=args.min_rating,
        max_off_route_miles=args.max_off_route,
        open_now=args.open_now,
        limit=max(1, min(20, args.limit)),
        sort_by=args.sort,
    )

    name = args.name or trip.get("name") or dest_arg
    dep_label = format_short_time(anchor_dt.isoformat()) if is_future_dep else None
    msg = format_find_message(
        query=query,
        trip_name=name,
        primary=primary,
        stops=stops,
        window_label=window_label,
        departure_label=dep_label,
    )
    print(msg)

    if args.json:
        print("\n---JSON---")
        print(json.dumps({
            "query": query,
            "route": primary.description,
            "window": window_label,
            "count": len(stops),
            "places": [s.to_dict() for s in stops],
        }, indent=2))

    if args.notify:
        send_telegram_message(msg, env)
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    env = load_runtime_env()
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    origin_val = (args.origin or env.get("ROUTE_SCOUT_DEFAULT_ORIGIN") or "").strip()
    if not origin_val:
        print(
            "Error: --origin is required (or set ROUTE_SCOUT_DEFAULT_ORIGIN in ~/.config/route-scout/.env).",
            file=sys.stderr,
        )
        return 2
    now_ts = time.time()
    prev_trip = read_json(TRIP_FILE) or {}
    if args.watch_zones:
        zones = load_watch_zones_file(args.watch_zones)
    else:
        # Preserve existing watch_zones if restarting the same destination unless cleared
        zones = (
            prev_trip.get("watch_zones")
            if prev_trip.get("destination") == args.destination and isinstance(prev_trip.get("watch_zones"), list)
            else []
        )
    if args.departure_time is not None:
        dep_val = args.departure_time.strip() or None
        if dep_val and parse_departure_time(dep_val) is None:
            print(f"Error: invalid --departure-time '{dep_val}'. Use ISO-8601, e.g. 2026-12-26T10:00:00-05:00.", file=sys.stderr)
            return 2
    else:
        dep_val = (
            prev_trip.get("departure_time")
            if prev_trip.get("destination") == args.destination
            else None
        )
    trip = {
        "name": args.name or args.destination,
        "origin": origin_val,
        "destination": args.destination,
        "departure_time": dep_val,
        "intermediates": args.via or [],
        "lookahead_miles": args.lookahead,
        "delay_threshold_min": args.delay_min,
        "interval_minutes": args.interval,
        "hourly_interval_minutes": args.hourly_interval,
        "avoid_tolls": args.avoid_tolls,
        "avoid_highways": args.avoid_highways,
        "watch_zones": zones,
        "started_at": now_ts,
        "started_iso": datetime.now(timezone.utc).isoformat(),
        "active": True,
    }
    atomic_write_json(TRIP_FILE, trip)

    notified_seed: dict[str, dict[str, Any]] = {}
    hourly_note = f", with concise updates every {args.hourly_interval} min" if args.hourly_interval > 0 else ""

    if args.skip_briefing:
        msg = (
            f"Route Scout started: {trip['name']}\n\n"
            f"Watching {trip['lookahead_miles']:.0f} mi ahead every {trip['interval_minutes']} min{hourly_note}.\n"
            f"Share 8-hour Live Location in Telegram when you hit the road."
        )
    else:
        origin, loc_label, _ = resolve_live_origin(trip)
        using_live = loc_label.startswith("Live GPS")
        anchor_dt, is_future_dep = resolve_anchor_time(trip.get("departure_time"), using_live_gps=using_live)
        routes, issues, warnings, watch_summaries, weather_summaries = run_check(
            origin=origin,
            destination=trip["destination"],
            env=env,
            lookahead_miles=0.0,  # Full-route scan for detailed start-of-trip briefing
            delay_threshold_min=trip["delay_threshold_min"],
            intermediates=trip["intermediates"] or None,
            avoid_tolls=trip["avoid_tolls"],
            avoid_highways=trip["avoid_highways"],
            watch_zones=trip.get("watch_zones") or None,
            departure_time=trip.get("departure_time"),
            using_live_gps=using_live,
        )
        # Seed only issues already inside the live lookahead window so the next tick doesn't repeat them
        for issue in issues:
            if issue.source == "watch_zone" or issue.miles_ahead is None or issue.miles_ahead <= trip["lookahead_miles"]:
                notified_seed[issue.issue_id] = {
                    "title": issue.title,
                    "severity": issue.severity,
                    "delay_minutes": issue.delay_minutes or 0.0,
                    "notified_at": now_ts,
                }
        live_hint = "" if using_live else "\nShare 8-hour Live Location in Telegram when you hit the road."
        footer = (
            f"Live Watch: Checking {trip['lookahead_miles']:.0f} mi ahead every {trip['interval_minutes']} min"
            f"{hourly_note}.{live_hint}"
        )
        dep_label = format_short_time(anchor_dt.isoformat()) if is_future_dep else None
        msg = format_briefing_message(
            trip["name"],
            routes,
            issues,
            loc_label,
            warnings,
            detailed=True,
            watch_footer=footer,
            watch_summaries=watch_summaries,
            weather_summaries=weather_summaries,
            departure_label=dep_label,
        )

    atomic_write_json(STATE_FILE, {
        "notified": notified_seed,
        "expiry_reminded": False,
        "last_check_at": now_ts if not args.skip_briefing else None,
        "last_hourly_at": now_ts,
        "latched_error": None,
    })

    if not args.no_timer:
        set_timer_active(True, interval_minutes=args.interval)

    print(msg)
    if args.notify:
        send_telegram_message(msg, env)
    return 0


def cmd_tick(args: argparse.Namespace) -> int:
    trip = read_json(TRIP_FILE)
    if not trip or not trip.get("active"):
        return 0

    env = load_runtime_env()
    state = read_json(STATE_FILE) or {"notified": {}, "expiry_reminded": False}

    origin, loc_label, expired_live = resolve_live_origin(trip)

    if expired_live and not state.get("expiry_reminded"):
        send_telegram_message(
            f"Route Scout: Your Telegram Live Location expired. Re-share it for 8 hours when you get a chance.",
            env,
        )
        state["expiry_reminded"] = True
    elif not expired_live and loc_label.startswith("Live GPS"):
        state["expiry_reminded"] = False

    using_live = loc_label.startswith("Live GPS")
    routes, issues, warnings, watch_summaries, weather_summaries = run_check(
        origin=origin,
        destination=trip["destination"],
        env=env,
        lookahead_miles=float(trip.get("lookahead_miles", 200)),
        delay_threshold_min=float(trip.get("delay_threshold_min", 15)),
        intermediates=trip.get("intermediates") or None,
        avoid_tolls=bool(trip.get("avoid_tolls", False)),
        avoid_highways=bool(trip.get("avoid_highways", False)),
        watch_zones=trip.get("watch_zones") or None,
        departure_time=trip.get("departure_time"),
        using_live_gps=using_live,
    )

    primary = routes[0] if routes else None

    # Auto-stop on arrival (within 2 miles of destination when using Live GPS)
    if primary and loc_label.startswith("Live GPS") and primary.distance_miles <= 2.0:
        trip["active"] = False
        atomic_write_json(TRIP_FILE, trip)
        set_timer_active(False)
        send_telegram_message(
            f"Route Scout stopped. You have arrived at {trip['name']}.",
            env,
        )
        return 0

    # Surface fatal API errors once (latched — no alert spam)
    fatal_err = next((w for w in warnings if "HTTP 403" in w or "HTTP 429" in w or "HTTP 400" in w), None)
    if fatal_err and state.get("latched_error") != fatal_err:
        state["latched_error"] = fatal_err
        send_telegram_message(f"⚠️ Route Scout API issue: {fatal_err}", env)
    elif not fatal_err:
        state["latched_error"] = None

    new_issues, next_notified = filter_new_or_escalated(issues, state.get("notified") or {})

    now_ts = time.time()
    hourly_min = int(trip.get("hourly_interval_minutes", 60))
    last_hourly_at = float(state.get("last_hourly_at") or trip.get("started_at") or 0.0)
    hourly_due = bool(getattr(args, "force_hourly", False)) or (
        hourly_min > 0 and (now_ts - last_hourly_at) >= (hourly_min * 60.0 - 30.0)
    )

    state["notified"] = next_notified
    state["last_check_at"] = now_ts
    state["last_loc_label"] = loc_label
    state["last_eta_sec"] = primary.duration_sec if primary else None
    state["last_delay_min"] = round(primary.delay_minutes, 1) if primary else None
    state["last_distance_mi"] = round(primary.distance_miles, 1) if primary else None
    state["last_route_desc"] = primary.description if primary else None
    state["active_issue_count"] = len(issues)
    state["warnings"] = warnings

    if new_issues:
        alert_msg = format_alert_message(trip["name"], primary, new_issues, loc_label)
        if hourly_due:
            state["last_hourly_at"] = now_ts
        if not args.dry_run:
            atomic_write_json(STATE_FILE, state)
            send_telegram_message(alert_msg, env)
        print(alert_msg)
    elif hourly_due:
        hourly_msg = format_hourly_message(
            trip["name"],
            primary,
            issues,
            float(trip.get("lookahead_miles", 200)),
            watch_summaries=watch_summaries,
            weather_summaries=weather_summaries,
        )
        state["last_hourly_at"] = now_ts
        if not args.dry_run:
            atomic_write_json(STATE_FILE, state)
            send_telegram_message(hourly_msg, env)
        print(hourly_msg)
    else:
        if not args.dry_run:
            atomic_write_json(STATE_FILE, state)
        print(f"Tick OK ({loc_label}) — {len(issues)} issue(s), 0 new alerts.")

    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    env = load_runtime_env()
    trip = read_json(TRIP_FILE)
    state = read_json(STATE_FILE) or {}
    live = read_json(LIVE_LOC_FILE)

    print("Route Scout Status")
    print(f"  Google Routes/Places:  {'configured' if env.get('GOOGLE_MAPS_API_KEY') else 'MISSING'}")
    print(f"  TomTom Incidents key:  {'configured' if env.get('TOMTOM_API_KEY') else 'MISSING'}")
    print(f"  NWS Weather Alerts:    ready (no key needed)")
    print(f"  Telegram alerts:       {'configured' if env.get('TELEGRAM_BOT_TOKEN') else 'not configured (optional)'}")

    if live and live.get("updated_at"):
        age_m = int((time.time() - float(live["updated_at"])) // 60)
        print(f"  Live Location:         {live.get('lat'):.4f}, {live.get('lng'):.4f} ({age_m}m ago)")
    else:
        print("  Live Location:         none received yet")

    if trip and trip.get("active"):
        hourly_m = int(trip.get("hourly_interval_minutes", 60))
        hourly_str = f"every {hourly_m}m" if hourly_m > 0 else "off"
        print(f"  Active Trip:           {trip.get('name')} → {trip.get('destination')}")
        if trip.get("departure_time"):
            dep_dt = parse_departure_time(trip.get("departure_time"))
            if dep_dt:
                print(f"  Planned Departure:     {format_short_time(dep_dt.isoformat())}")
        print(f"  Settings:              alerts every {trip.get('interval_minutes')}m | hourly check-in: {hourly_str} | {trip.get('lookahead_miles')} mi ahead | {trip.get('delay_threshold_min')}+ min delay")
        for wz in trip.get("watch_zones") or []:
            print(f"  Watch Zone:            {wz.get('name')}")
        if state.get("last_check_at"):
            ago = int((time.time() - float(state["last_check_at"])) // 60)
            eta = format_duration(int(state["last_eta_sec"])) if state.get("last_eta_sec") else "n/a"
            print(f"  Last Check:            {ago}m ago | ETA {eta} | {state.get('active_issue_count', 0)} active issue(s)")
    else:
        print("  Active Trip:           none (idle)")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    env = load_runtime_env()
    trip = read_json(TRIP_FILE)
    name = (trip or {}).get("name") or "current trip"
    if trip:
        trip["active"] = False
        atomic_write_json(TRIP_FILE, trip)
    set_timer_active(False)
    if STATE_FILE.exists():
        STATE_FILE.unlink()
    msg = f"Route Scout stopped for {name}."
    print(msg)
    if args.notify:
        send_telegram_message(msg, env)
    return 0


def cmd_test_telegram(args: argparse.Namespace) -> int:
    env = load_runtime_env()
    text = args.message or "Route Scout test alert — Telegram notifications are working!"
    ok = send_telegram_message(text, env)
    print("Sent." if ok else "Failed.")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="route-scout", description="Road trip traffic, incident & weather watcher.")
    sub = p.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Run a one-shot route briefing now.")
    p_check.add_argument("--origin", help="Origin address or 'lat,lng'")
    p_check.add_argument("--destination", help="Destination address or 'lat,lng'")
    p_check.add_argument("--name", help="Friendly trip name")
    p_check.add_argument("--via", action="append", help="Optional intermediate waypoint(s)")
    p_check.add_argument("--lookahead", type=float, default=200.0, help="Lookahead miles (default: 200; 0 = full route)")
    p_check.add_argument("--delay-min", type=float, default=15.0, help="Delay threshold in minutes (default: 15)")
    p_check.add_argument("--avoid-tolls", action="store_true")
    p_check.add_argument("--avoid-highways", action="store_true")
    p_check.add_argument("--use-live", action="store_true", help="Use active Telegram Live Location if available")
    p_check.add_argument("--departure-time", default=None, help="Planned departure time in ISO-8601 (e.g. '2026-12-26T10:00:00-05:00') for ETA-matched weather")
    p_check.add_argument("--watch-zones", help="Optional path to watch zones JSON file")
    p_check.add_argument("--notify", action="store_true", help="Also send briefing to Telegram")
    p_check.add_argument("--json", action="store_true", help="Append JSON issues output")
    p_check.set_defaults(func=cmd_check)

    p_find = sub.add_parser("find", help="Find hotels, food, gas, or stops along your route using Google Places API.")
    p_find.add_argument("query", nargs="+", help="What to search for (e.g. 'Marriott', 'coffee', 'Chick-fil-A', 'EV charger')")
    p_find.add_argument("--origin", help="Origin address or 'lat,lng' (defaults to active trip)")
    p_find.add_argument("--destination", help="Destination address or 'lat,lng' (defaults to active trip)")
    p_find.add_argument("--name", help="Friendly trip name")
    p_find.add_argument("--via", action="append", help="Optional intermediate waypoint(s)")
    p_find.add_argument("--miles", help="Mile window along route, e.g. '450-750' or '150'")
    p_find.add_argument("--hours", help="Drive-time window along route, e.g. '6-11' or '2'")
    p_find.add_argument("--min-rating", type=float, default=None, help="Minimum Google rating (e.g. 4.0)")
    p_find.add_argument("--max-off-route", type=float, default=5.0, help="Max miles off route (default: 5; 0 = unlimited)")
    p_find.add_argument("--open-now", action="store_true", help="Only show places open right now")
    p_find.add_argument("--limit", type=int, default=8, help="Max results to return (default: 8, max: 20)")
    p_find.add_argument("--sort", choices=("route", "rating", "detour"), default="route", help="Sort order (default: route)")
    p_find.add_argument("--avoid-tolls", action="store_true")
    p_find.add_argument("--avoid-highways", action="store_true")
    p_find.add_argument("--use-live", action="store_true", help="Use active Telegram Live Location if available")
    p_find.add_argument("--departure-time", default=None, help="Planned departure time in ISO-8601 for arrival ETAs")
    p_find.add_argument("--notify", action="store_true", help="Also send results to Telegram")
    p_find.add_argument("--json", action="store_true", help="Append JSON results output")
    p_find.set_defaults(func=cmd_find)

    p_start = sub.add_parser("start", help="Start recurring monitoring for a trip.")
    p_start.add_argument("--origin", default="", help="Fallback origin before Live Location starts (or set ROUTE_SCOUT_DEFAULT_ORIGIN)")
    p_start.add_argument("--destination", required=True, help="Destination address")
    p_start.add_argument("--name", help="Friendly trip name")
    p_start.add_argument("--departure-time", default=None, help="Planned departure time in ISO-8601 (e.g. '2026-12-26T10:00:00-05:00') for ETA-matched pre-departure weather")
    p_start.add_argument("--via", action="append", help="Optional intermediate waypoint(s)")
    p_start.add_argument("--watch-zones", help="Optional path to watch zones JSON file (see examples/watch_zones.example.json)")
    p_start.add_argument("--lookahead", type=float, default=200.0, help="Miles ahead to scan (default: 200)")
    p_start.add_argument("--delay-min", type=float, default=15.0, help="Alert threshold in minutes (default: 15)")
    p_start.add_argument("--interval", type=int, default=10, help="Background check interval in minutes (default: 10)")
    p_start.add_argument("--hourly-interval", type=int, default=60, help="Concise periodic update interval in minutes (default: 60; 0 to disable)")
    p_start.add_argument("--skip-briefing", action="store_true", help="Skip the initial full-route departure briefing")
    p_start.add_argument("--avoid-tolls", action="store_true")
    p_start.add_argument("--avoid-highways", action="store_true")
    p_start.add_argument("--no-timer", action="store_true", help="Write trip config without enabling systemd timer yet")
    p_start.add_argument("--notify", action="store_true", help="Send start briefing to Telegram")
    p_start.set_defaults(func=cmd_start)

    p_tick = sub.add_parser("tick", help="Run one scheduled monitor tick for the active trip.")
    p_tick.add_argument("--dry-run", action="store_true", help="Evaluate without sending Telegram alerts")
    p_tick.add_argument("--force-hourly", action="store_true", help="Force an hourly check-in message on this tick")
    p_tick.set_defaults(func=cmd_tick)

    p_status = sub.add_parser("status", help="Show active trip, API key status, and live GPS.")
    p_status.set_defaults(func=cmd_status)

    p_stop = sub.add_parser("stop", help="Stop active trip monitoring.")
    p_stop.add_argument("--notify", action="store_true", help="Send stop notice to Telegram")
    p_stop.set_defaults(func=cmd_stop)

    p_test = sub.add_parser("test-telegram", help="Send a test alert to Telegram.")
    p_test.add_argument("--message", help="Custom test message")
    p_test.set_defaults(func=cmd_test_telegram)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
