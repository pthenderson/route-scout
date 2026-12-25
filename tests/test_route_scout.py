#!/usr/bin/env python3
"""Unit tests for Route Scout."""

import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import route_scout as rs


class TestRouteScout(unittest.TestCase):
    def test_decode_polyline(self) -> None:
        # Standard Google encoded polyline test vector:
        # (38.5, -120.2), (40.7, -120.95), (43.252, -126.453)
        pts = rs.decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@")
        self.assertEqual(len(pts), 3)
        self.assertAlmostEqual(pts[0][0], 38.5, places=4)
        self.assertAlmostEqual(pts[0][1], -120.2, places=4)
        self.assertAlmostEqual(pts[2][0], 43.252, places=3)
        self.assertAlmostEqual(pts[2][1], -126.453, places=3)

    def test_bbox_chunking_under_tomtom_limit(self) -> None:
        # Generic long highway corridor (~600 miles: Denver, CO -> Kansas City, MO along I-70)
        corridor = [
            (39.7392, -104.9903),
            (39.3000, -102.2700),
            (39.0473, -99.3268),
            (38.8403, -97.6114),
            (39.0558, -95.6890),
            (39.0997, -94.5786),
        ]
        dense = []
        for a, b in zip(corridor, corridor[1:]):
            steps = 25
            for s in range(steps):
                t = s / steps
                dense.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
        dense.append(corridor[-1])

        cum = rs.cumulative_distances_miles(dense)
        lookahead = rs.slice_lookahead(dense, cum, 200.0)
        bboxes = rs.build_route_bboxes(lookahead)
        self.assertGreaterEqual(len(bboxes), 4)
        for min_lon, min_lat, max_lon, max_lat in bboxes:
            area = rs.bbox_area_km2(min_lon, min_lat, max_lon, max_lat)
            self.assertLess(area, 10000.0, f"BBox area {area} exceeded TomTom 10,000 km^2 limit")

    def test_tomtom_incident_classification(self) -> None:
        # Minor 3-min construction -> ignored
        minor = {
            "id": "inc-minor",
            "iconCategory": 9,
            "magnitudeOfDelay": 1,
            "delay": 180,
            "roadNumbers": ["I-70"],
            "events": [{"description": "Roadworks"}],
        }
        self.assertIsNone(rs.classify_tomtom_incident(minor, 42.0, (39.5, -105.8), 15.0))

        # Road closure -> critical alert even with delay=0
        closed = {
            "id": "inc-closed",
            "iconCategory": 8,
            "magnitudeOfDelay": 4,
            "delay": 0,
            "roadNumbers": ["I-70"],
            "from": "Exit 216",
            "to": "Exit 221",
            "events": [{"description": "Road closed due to overturned tractor-trailer"}],
        }
        issue = rs.classify_tomtom_incident(closed, 85.0, (39.68, -105.91), 15.0)
        self.assertIsNotNone(issue)
        assert issue is not None
        self.assertEqual(issue.severity, "critical")
        self.assertIn("I-70", issue.title)

        # Major crash -> alert
        crash = {
            "id": "inc-crash",
            "iconCategory": 1,
            "magnitudeOfDelay": 3,
            "delay": 1320,
            "roadNumbers": ["I-80"],
            "events": [{"description": "Multi-vehicle accident, 2 lanes blocked"}],
        }
        issue2 = rs.classify_tomtom_incident(crash, 110.0, (41.2, -96.0), 15.0)
        self.assertIsNotNone(issue2)
        assert issue2 is not None
        self.assertEqual(issue2.severity, "high")
        self.assertAlmostEqual(issue2.delay_minutes or 0, 22.0, places=1)

        # Tiny 1-min jam even with magnitudeOfDelay=3 -> ignored
        tiny_jam = {
            "id": "inc-tiny-jam",
            "iconCategory": 6,
            "magnitudeOfDelay": 3,
            "delay": 60,
            "roadNumbers": ["I-70"],
            "events": [{"description": "Stopped traffic"}],
        }
        self.assertIsNone(rs.classify_tomtom_incident(tiny_jam, 24.0, (39.7, -104.8), 15.0))

    def test_route_road_matching(self) -> None:
        roads = {"I-70", "I-25", "CO-9"}
        self.assertTrue(rs.incident_matches_route_roads({"roadNumbers": ["I-70 W"]}, roads, 0.05))
        self.assertFalse(rs.incident_matches_route_roads({"roadNumbers": ["County Hwy-35"]}, roads, 0.05))
        # Unnamed local street / ramp with no significant delay on an interstate route -> ignored
        self.assertFalse(rs.incident_matches_route_roads({"roadNumbers": []}, roads, 0.01))
        # Unnamed incident directly on the route with a real delay above threshold -> matched
        self.assertTrue(rs.incident_matches_route_roads({"roadNumbers": [], "delay": 1200}, roads, 0.01))

    def test_google_routes_jam_and_alt_route(self) -> None:
        pts = [(39.0 + i * 0.05, -104.0) for i in range(10)]
        cum = rs.cumulative_distances_miles(pts)
        primary = rs.RouteSummary(
            description="I-70 W",
            duration_sec=3600 + 25 * 60,
            static_duration_sec=3600,
            distance_meters=int(cum[-1] * 1609.344),
            encoded_polyline="",
            points=pts,
            cum_miles=cum,
            speed_intervals=[
                {"startPolylinePointIndex": 0, "endPolylinePointIndex": 3, "speed": "NORMAL"},
                {"startPolylinePointIndex": 3, "endPolylinePointIndex": 5, "speed": "TRAFFIC_JAM"},
                {"startPolylinePointIndex": 5, "endPolylinePointIndex": 9, "speed": "NORMAL"},
            ],
        )
        alt = rs.RouteSummary(
            description="US-6 W",
            duration_sec=3600 + 5 * 60,
            static_duration_sec=3600 + 5 * 60,
            distance_meters=int(cum[-1] * 1609.344),
            encoded_polyline="",
            points=pts,
            cum_miles=cum,
            speed_intervals=[],
        )
        issues = rs.analyze_google_routes([primary, alt], lookahead_miles=200.0, delay_threshold_min=15.0)
        cats = {i.category for i in issues}
        self.assertIn("Traffic Delay", cats)
        self.assertIn("Traffic Jam", cats)
        self.assertIn("Faster Alternate Route", cats)

    def test_dedup_and_escalation(self) -> None:
        issue = rs.AlertIssue(
            issue_id="tomtom:123",
            source="tomtom",
            category="Traffic Jam",
            severity="moderate",
            title="I-70 Traffic Jam, +16 min, 60 mi ahead",
            details="Backup near Exit 216.",
            miles_ahead=60.0,
            delay_minutes=16.0,
        )
        to_send, state = rs.filter_new_or_escalated([issue], {})
        self.assertEqual(len(to_send), 1)

        to_send2, state = rs.filter_new_or_escalated([issue], state)
        self.assertEqual(len(to_send2), 0)

        worse = rs.AlertIssue(**{**issue.__dict__, "delay_minutes": 28.0})
        to_send3, _ = rs.filter_new_or_escalated([worse], state)
        self.assertEqual(len(to_send3), 1)

    def test_live_location_resolution_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orig_live = rs.LIVE_LOC_FILE
            try:
                rs.LIVE_LOC_FILE = Path(td) / "live_location.json"
                now = time.time()
                trip = {"origin": "Denver, CO", "started_at": now - 1000}

                rs.atomic_write_json(rs.LIVE_LOC_FILE, {
                    "lat": 39.74, "lng": -105.51,
                    "started_at": now - 600, "updated_at": now - 30, "live_period": 28800,
                })
                origin, label, expired = rs.resolve_live_origin(trip)
                self.assertEqual(origin, (39.74, -105.51))
                self.assertIn("Live GPS", label)
                self.assertFalse(expired)

                rs.atomic_write_json(rs.LIVE_LOC_FILE, {
                    "lat": 39.68, "lng": -105.91,
                    "started_at": now - 900, "updated_at": now - 600, "live_period": 180,
                })
                origin2, label2, expired2 = rs.resolve_live_origin(trip)
                self.assertEqual(origin2, (39.68, -105.91))
                self.assertTrue(expired2)
            finally:
                rs.LIVE_LOC_FILE = orig_live

    def test_load_runtime_env_extra_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            extra = Path(td) / "extra.env"
            main_env = Path(td) / "main.env"
            extra.write_text("TELEGRAM_BOT_TOKEN=from_extra\nTOMTOM_API_KEY=old\n", encoding="utf-8")
            main_env.write_text("TOMTOM_API_KEY=override\n", encoding="utf-8")
            orig_env_file = rs.ENV_FILE
            try:
                rs.ENV_FILE = main_env
                with mock.patch.dict(os.environ, {"ROUTE_SCOUT_EXTRA_ENV": str(extra)}, clear=True):
                    loaded = rs.load_runtime_env()
                self.assertEqual(loaded["TELEGRAM_BOT_TOKEN"], "from_extra")
                self.assertEqual(loaded["TOMTOM_API_KEY"], "override")
            finally:
                rs.ENV_FILE = orig_env_file

    def test_resolve_anchor_time(self) -> None:
        tz = timezone(timedelta(hours=-5))
        now = datetime(2026, 12, 24, 12, 0, tzinfo=tz)
        future_iso = "2026-12-26T10:00:00-05:00"

        # Pre-departure with future time -> anchors to departure time
        anchor, is_future = rs.resolve_anchor_time(future_iso, using_live_gps=False, now=now)
        self.assertTrue(is_future)
        self.assertEqual(anchor, datetime(2026, 12, 26, 10, 0, tzinfo=tz))

        # Live GPS active -> always anchors to now even if departure_time is future
        anchor_live, is_future_live = rs.resolve_anchor_time(future_iso, using_live_gps=True, now=now)
        self.assertFalse(is_future_live)
        self.assertEqual(anchor_live, now)

        # Past departure time -> anchors to now
        anchor_past, is_future_past = rs.resolve_anchor_time("2026-12-24T09:00:00-05:00", using_live_gps=False, now=now)
        self.assertFalse(is_future_past)
        self.assertEqual(anchor_past, now)

    def test_eta_estimation_with_step_profile(self) -> None:
        route_obj = {
            "legs": [{
                "steps": [
                    {"distanceMeters": 16093.44, "staticDuration": "1200s"},   # 10 mi in 20 min (city)
                    {"distanceMeters": 160934.4, "staticDuration": "5400s"},   # 100 mi in 90 min (highway)
                ]
            }]
        }
        profile = rs.extract_step_profile(route_obj, total_duration_sec=6600, total_distance_meters=177028)
        primary = rs.RouteSummary(
            description="I-70 W",
            duration_sec=6600,
            static_duration_sec=6600,
            distance_meters=177028,
            encoded_polyline="",
            points=[],
            cum_miles=[],
            speed_intervals=[],
            step_profile=profile,
        )
        # At 10 miles -> ~20 min (1200s), at 60 miles -> 20 min + 45 min = 65 min (3900s)
        self.assertAlmostEqual(rs.estimate_eta_seconds(10.0, primary), 1200.0, delta=15.0)
        self.assertAlmostEqual(rs.estimate_eta_seconds(60.0, primary), 3900.0, delta=25.0)

    def test_select_periods_for_eta(self) -> None:
        tz = timezone(timedelta(hours=-5))
        base = datetime(2026, 12, 26, 10, 0, tzinfo=tz)
        periods = []
        for h in range(10):
            st = base + timedelta(hours=h)
            en = st + timedelta(hours=1)
            periods.append({
                "startTime": st.isoformat(),
                "endTime": en.isoformat(),
                "temperature": 40 - h,
                "shortForecast": "Light Snow" if h == 4 else "Partly Sunny",
                "windSpeed": "10 mph",
            })

        # ETA 4h15m after base (2:15 PM) -> should match hour index 4 (2-3 PM) with ±1h window [3, 4, 5]
        eta = base + timedelta(hours=4, minutes=15)
        arrival, window = rs.select_periods_for_eta(periods, eta, window_before_hours=1, window_after_hours=1)
        self.assertIsNotNone(arrival)
        assert arrival is not None
        self.assertEqual(arrival["temperature"], 36)
        self.assertEqual(arrival["shortForecast"], "Light Snow")
        self.assertEqual(len(window), 3)

        # ETA beyond forecast horizon -> returns (None, [])
        far_eta = base + timedelta(hours=24)
        arrival_far, window_far = rs.select_periods_for_eta(periods, far_eta)
        self.assertIsNone(arrival_far)
        self.assertEqual(window_far, [])

    def test_nws_alerts_filtered_by_arrival_eta(self) -> None:
        tz = timezone(timedelta(hours=-5))
        anchor = datetime(2026, 12, 26, 10, 0, tzinfo=tz)  # Arrive 180 mi away at ~1:00 PM (at 60 mph)
        fake_response = {
            "features": [
                {
                    "properties": {
                        "id": "expired-before-eta",
                        "event": "Dense Fog Advisory",
                        "severity": "Moderate",
                        "onset": "2026-12-26T06:00:00-05:00",
                        "ends": "2026-12-26T11:00:00-05:00",
                        "senderName": "NWS Denver CO",
                    }
                },
                {
                    "properties": {
                        "id": "active-at-eta",
                        "event": "Winter Weather Advisory",
                        "severity": "Severe",
                        "onset": "2026-12-26T12:00:00-05:00",
                        "ends": "2026-12-26T18:00:00-05:00",
                        "senderName": "NWS Grand Junction CO",
                    }
                },
                {
                    "properties": {
                        "id": "starts-way-after-eta",
                        "event": "Winter Storm Watch",
                        "severity": "Severe",
                        "onset": "2026-12-27T06:00:00-05:00",
                        "ends": "2026-12-27T18:00:00-05:00",
                        "senderName": "NWS Grand Junction CO",
                    }
                },
            ]
        }
        with mock.patch.object(rs, "http_json", return_value=fake_response):
            issues = rs.fetch_nws_alerts_for_points(
                [(37.78, -81.19, 180.0)],
                anchor_dt=anchor,
                primary=None,
                is_future_departure=True,
            )
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].issue_id, "nws:active-at-eta")
        self.assertIn("est. arrival", issues[0].details)

    def test_watch_zone_uses_arrival_eta_forecast(self) -> None:
        tz = timezone(timedelta(hours=-5))
        anchor = datetime(2026, 12, 26, 10, 0, tzinfo=tz)
        # 240 miles away at 60 mph -> arrival at 2:00 PM (hour index 4)
        pts = [(41.0 - i * 0.05, -81.0) for i in range(70)]
        cum = rs.cumulative_distances_miles(pts)
        target_pt = pts[-1]  # ~238 miles ahead

        periods = []
        for h in range(8):
            st = anchor + timedelta(hours=h)
            en = st + timedelta(hours=1)
            periods.append({
                "startTime": st.isoformat(),
                "endTime": en.isoformat(),
                "temperature": 31 if h == 4 else 52,
                "shortForecast": "Snow Showers" if h == 4 else "Sunny",
                "windSpeed": "12 mph",
            })

        zone = {
            "name": "Mountain Pass",
            "short_name": "Mountain Pass",
            "points": [{"label": "Summit", "lat": target_pt[0], "lon": target_pt[1], "forecast": True}],
            "road_numbers": ["I-70"],
        }
        with mock.patch.object(rs, "fetch_nws_alerts_for_points", return_value=[]), \
             mock.patch.object(rs, "fetch_nws_hourly_periods", return_value=(periods, "Summit, CO")):
            issues, summaries = rs.evaluate_watch_zones(
                watch_zones=[zone],
                env={},
                origin="Denver, CO",
                full_points=pts,
                full_cum_miles=cum,
                existing_ids=set(),
                anchor_dt=anchor,
                primary=None,
                is_future_departure=True,
            )

        self.assertEqual(len(issues), 1)
        self.assertIn("Snow Showers", issues[0].details)
        self.assertIn("31F", issues[0].details)
        self.assertIn("2 PM", issues[0].details)
        self.assertEqual(len(summaries), 1)
        self.assertIn("31F", summaries[0])
        self.assertIn("2 PM", summaries[0])

    def test_format_eta_clock_and_range(self) -> None:
        tz = timezone(timedelta(hours=-5))
        now = datetime(2026, 12, 24, 12, 0, tzinfo=tz)
        same_day = datetime(2026, 12, 24, 14, 10, tzinfo=tz)
        sat_2pm = datetime(2026, 12, 26, 14, 0, tzinfo=tz)
        sat_3pm = datetime(2026, 12, 26, 15, 0, tzinfo=tz)

        self.assertEqual(rs.format_eta_clock(same_day, now=now), "2 PM")
        self.assertEqual(rs.format_eta_clock(sat_2pm, now=now), "Sat 2 PM")
        self.assertEqual(rs.format_eta_range([sat_2pm, sat_3pm], now=now), "est. Sat 2-3 PM")
        self.assertEqual(rs.format_eta_range([sat_2pm], now=now), "est. Sat 2 PM")

    def test_nearest_route_match_off_corridor_point(self) -> None:
        # Straight north-south corridor along lon -81.0 from lat 41.0 down to 36.0 (~345 mi)
        pts = [(41.0 - i * 0.1, -81.0) for i in range(51)]
        cum = rs.cumulative_distances_miles(pts)
        # Reference city ~38 miles east of corridor near lat 37.2 (outside 0.30 deg fast bbox)
        dist_mi, ahead_mi = rs.nearest_route_match(37.2, -80.3, pts, cum)
        self.assertGreater(dist_mi, 30.0)
        self.assertAlmostEqual(ahead_mi, 262.0, delta=10.0)

    def test_encode_polyline_roundtrip_and_slice(self) -> None:
        pts = [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]
        enc = rs.encode_polyline(pts)
        decoded = rs.decode_polyline(enc)
        self.assertEqual(len(decoded), 3)
        for (la1, lo1), (la2, lo2) in zip(pts, decoded):
            self.assertAlmostEqual(la1, la2, places=4)
            self.assertAlmostEqual(lo1, lo2, places=4)

        corridor = [(39.0 + i * 0.05, -105.0) for i in range(100)]
        cum = rs.cumulative_distances_miles(corridor)
        seg, s_mi, e_mi = rs.slice_route_segment(corridor, cum, 50.0, 150.0, max_points=20)
        self.assertLessEqual(len(seg), 20)
        self.assertGreaterEqual(s_mi, 49.0)
        self.assertLessEqual(e_mi, 151.0)

    def test_parse_range_spec(self) -> None:
        self.assertEqual(rs.parse_range_spec("6-11"), (6.0, 11.0))
        self.assertEqual(rs.parse_range_spec("6-11h"), (6.0, 11.0))
        self.assertEqual(rs.parse_range_spec("300..600 mi"), (300.0, 600.0))
        self.assertEqual(rs.parse_range_spec("150"), (0.0, 150.0))
        self.assertIsNone(rs.parse_range_spec(""))
        with self.assertRaises(ValueError):
            rs.parse_range_spec("invalid")

    def test_fetch_places_along_route_and_format(self) -> None:
        tz = timezone(timedelta(hours=-7))
        anchor = datetime(2026, 12, 26, 10, 0, tzinfo=tz)
        pts = [(39.7 + i * 0.05, -105.0) for i in range(60)]
        cum = rs.cumulative_distances_miles(pts)
        primary = rs.RouteSummary(
            description="I-70 W",
            duration_sec=int(cum[-1] * 60),  # 60 mph
            static_duration_sec=int(cum[-1] * 60),
            distance_meters=int(cum[-1] * 1609.344),
            encoded_polyline="",
            points=pts,
            cum_miles=cum,
            speed_intervals=[],
        )
        fake_resp = {
            "places": [
                {
                    "id": "p-closed",
                    "displayName": {"text": "Closed Hotel"},
                    "businessStatus": "CLOSED_PERMANENTLY",
                    "location": {"latitude": pts[20][0], "longitude": pts[20][1]},
                    "rating": 4.9,
                },
                {
                    "id": "p-far",
                    "displayName": {"text": "Far Off-Route Hotel"},
                    "businessStatus": "OPERATIONAL",
                    "location": {"latitude": pts[25][0], "longitude": pts[25][1] + 0.3},
                    "rating": 4.7,
                },
                {
                    "id": "p-good",
                    "displayName": {"text": "Fairfield by Marriott Mountain Pass"},
                    "businessStatus": "OPERATIONAL",
                    "shortFormattedAddress": "100 Main St, Silverthorne, CO",
                    "nationalPhoneNumber": "(970) 555-0100",
                    "location": {"latitude": pts[30][0], "longitude": pts[30][1] + 0.005},
                    "rating": 4.5,
                    "userRatingCount": 420,
                    "currentOpeningHours": {"openNow": True},
                },
            ],
            "routingSummaries": [
                {"legs": []},
                {"legs": []},
                {
                    "legs": [
                        {"duration": f"{int(cum[30] * 60) + 180}s", "distanceMeters": int(cum[30] * 1609.344) + 500},
                        {"duration": f"{int((cum[-1] - cum[30]) * 60) + 120}s", "distanceMeters": int((cum[-1] - cum[30]) * 1609.344) + 500},
                    ]
                },
            ],
        }
        with mock.patch.object(rs, "http_json", return_value=fake_resp):
            stops = rs.fetch_places_along_route(
                api_key="test-key",
                query="Marriott",
                primary=primary,
                anchor_dt=anchor,
                min_rating=4.0,
                max_off_route_miles=5.0,
                limit=5,
            )
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0].name, "Fairfield by Marriott Mountain Pass")
        self.assertAlmostEqual(stops[0].detour_minutes or 0.0, 5.0, delta=1.0)

        msg = rs.format_find_message("Marriott", "Ski Weekend Drive", primary, stops, "Full route")
        self.assertIn("Route Scout Find: Marriott", msg)
        self.assertIn("Fairfield by Marriott Mountain Pass", msg)
        self.assertIn("4.5 stars (420)", msg)
        self.assertIn("+5 min detour", msg)
        self.assertIn("(970) 555-0100", msg)


if __name__ == "__main__":
    unittest.main()
