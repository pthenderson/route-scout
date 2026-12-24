#!/usr/bin/env python3
"""Unit tests for Route Scout."""

import os
import sys
import tempfile
import time
import unittest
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


if __name__ == "__main__":
    unittest.main()
