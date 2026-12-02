"""Unit and HTTP integration tests for the Lift Tracker server."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from server import EventBroker, LiftStore, RateLimiter, make_handler, recommend_lift


class LiftTrackerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "test.db"
        self.store = LiftStore(db_path=self.db_path)
        self.broker = EventBroker()
        self.report_limiter = RateLimiter(window_seconds=10.0)
        self.config_limiter = RateLimiter(window_seconds=10.0)
        handler = make_handler(
            self.store,
            self.broker,
            report_limiter=self.report_limiter,
            config_limiter=self.config_limiter,
        )
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp_dir.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        client_ip: str | None = None,
    ) -> tuple[int, dict, dict]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers: dict[str, str] = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if client_ip is not None:
            headers["X-Forwarded-For"] = client_ip
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8")), dict(err.headers)

    def test_initial_state_has_hb4_four_lifts_and_13_floors(self) -> None:
        status, data, headers = self._request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(data["building_name"], "HB 4")
        self.assertEqual(len(data["lifts"]), 4)
        self.assertEqual(len(data["floors"]), 13)
        self.assertEqual(data["floors"][0], "G")
        self.assertEqual(data["floors"][-1], "12")
        self.assertEqual(data["lifts"][0]["name"], "HB 4 C Wing Nitte End Lift")
        self.assertEqual(data["lifts"][0]["wing"], "HB 4 C Wing")
        self.assertEqual(data["lifts"][0]["zone"], "Near Entrance")
        self.assertEqual(data["lifts"][1]["name"], "HB 4 C Wing Marina End Lift")
        self.assertEqual(data["lifts"][1]["zone"], "Far End")
        self.assertEqual(data["lifts"][2]["name"], "HB 4 D Wing Nitte End Lift")
        self.assertEqual(data["lifts"][2]["wing"], "HB 4 D Wing")
        self.assertEqual(data["lifts"][3]["name"], "HB 4 D Wing Marina End Lift")
        self.assertEqual(data["lifts"][3]["wing"], "HB 4 D Wing")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        self.assertIn("default-src 'self'", headers.get("Content-Security-Policy", ""))

    def test_report_lift_and_unavailable_status(self) -> None:
        status, data, _ = self._request(
            "POST",
            "/api/lifts/2/report",
            {"floor": "12", "direction": "up", "note": "Moving\x00 fast\n"},
            client_ip="10.0.0.1",
        )
        self.assertEqual(status, 200)
        lift2 = next(l for l in data["lifts"] if l["id"] == 2)
        self.assertEqual(lift2["floor"], "12")
        self.assertEqual(lift2["direction"], "up")
        self.assertEqual(lift2["note"], "Moving fast")
        self.assertEqual(lift2["report_count"], 1)

        status, data, _ = self._request(
            "POST",
            "/api/lifts/3/report",
            {"floor": "G", "direction": "unavailable", "note": "Under repair"},
            client_ip="10.0.0.2",
        )
        self.assertEqual(status, 200)
        lift3 = next(l for l in data["lifts"] if l["id"] == 3)
        self.assertEqual(lift3["direction"], "unavailable")
        self.assertEqual(len(data["history"]), 2)

    def test_rate_limit_blocks_second_report_within_10s(self) -> None:
        status1, _, _ = self._request(
            "POST",
            "/api/lifts/1/report",
            {"floor": "4", "direction": "up"},
            client_ip="10.0.0.99",
        )
        self.assertEqual(status1, 200)

        status2, err, headers2 = self._request(
            "POST",
            "/api/lifts/2/report",
            {"floor": "5", "direction": "down"},
            client_ip="10.0.0.99",
        )
        self.assertEqual(status2, 429)
        self.assertIn("retry_after", err)
        self.assertGreater(err["retry_after"], 0)
        self.assertIn("Retry-After", headers2)

        # Different user IP is still allowed immediately
        status3, _, _ = self._request(
            "POST",
            "/api/lifts/2/report",
            {"floor": "5", "direction": "down"},
            client_ip="10.0.0.100",
        )
        self.assertEqual(status3, 200)

    def test_rate_limiter_unit_window(self) -> None:
        rl = RateLimiter(window_seconds=10.0)
        self.assertEqual(rl.check_and_consume("u1", now=100.0), 0.0)
        self.assertGreater(rl.check_and_consume("u1", now=105.0), 0.0)
        self.assertEqual(rl.check_and_consume("u1", now=110.1), 0.0)

    def test_invalid_floor_or_direction_returns_400_without_consuming_limit(self) -> None:
        status, err, _ = self._request(
            "POST",
            "/api/lifts/1/report",
            {"floor": "99", "direction": "up"},
            client_ip="10.0.0.55",
        )
        self.assertEqual(status, 400)
        self.assertIn("Invalid floor", err["error"])

        # Valid submission immediately afterward should still succeed
        status_ok, _, _ = self._request(
            "POST",
            "/api/lifts/1/report",
            {"floor": "2", "direction": "up"},
            client_ip="10.0.0.55",
        )
        self.assertEqual(status_ok, 200)

    def test_config_update_persists_and_snaps_out_of_range_floors(self) -> None:
        self._request(
            "POST",
            "/api/lifts/1/report",
            {"floor": "12", "direction": "down"},
            client_ip="10.0.0.70",
        )
        status, data, _ = self._request(
            "POST",
            "/api/config",
            {
                "building_name": "HB 5",
                "floors": ["G", "1", "2", "3"],
                "lift_names": {"1": "HB 5 A Wing"},
                "lift_wings": {"1": "A Wing"},
            },
            client_ip="10.0.0.70",
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["building_name"], "HB 5")
        self.assertEqual(data["floors"], ["G", "1", "2", "3"])
        lift1 = next(l for l in data["lifts"] if l["id"] == 1)
        self.assertEqual(lift1["name"], "HB 5 A Wing")
        self.assertEqual(lift1["wing"], "A Wing")
        self.assertEqual(lift1["floor"], "G")

    def test_static_index_served(self) -> None:
        url = f"http://127.0.0.1:{self.port}/"
        with urllib.request.urlopen(url, timeout=5) as resp:
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("Lift Tracker", html)
            self.assertIn("Lift Unavailable", html)
            self.assertIn("themeToggleBtn", html)
            self.assertIn("chooseGroundBtn", html)
            self.assertIn("chooseRoomBtn", html)
            self.assertIn("profileBlockSelect", html)
            self.assertIn("profileWingSelect", html)
            self.assertIn("profileFloorSelect", html)
            self.assertIn("profileEndSelect", html)
            self.assertNotIn("profileRoomInput", html)
            self.assertNotIn("Building Setup", html)
            self.assertNotIn("Recent Reports", html)
            self.assertNotIn("buildingPill", html)
            self.assertNotIn("profileBadgeBtn", html)
            self.assertIn("recommendedCardContainer", html)
            self.assertIn("allLiftsGrid", html)

    def _set_all_four(
        self,
        c_nitte: tuple[str, str],
        c_marina: tuple[str, str],
        d_nitte: tuple[str, str],
        d_marina: tuple[str, str],
    ) -> dict:
        self.store.update_lift(1, floor=c_nitte[0], direction=c_nitte[1])
        self.store.update_lift(2, floor=c_marina[0], direction=c_marina[1])
        self.store.update_lift(3, floor=d_nitte[0], direction=d_nitte[1])
        return self.store.update_lift(4, floor=d_marina[0], direction=d_marina[1])

    def test_recommendation_scenarios(self) -> None:
        # Test 1 (User's example): C Wing Floor 4 -> Ground.
        # C Nitte 10▼ (55), C Marina 7▼ (25), D Nitte 3▲ (57), D Marina 8▲ (95) -> C Marina
        state = self._set_all_four(("10", "down"), ("7", "down"), ("3", "up"), ("8", "up"))
        rec1 = recommend_lift(state, wing="C Wing", location="room", saved_floor="4", now_sec=state["server_time"])
        self.assertEqual(rec1["best"]["name"], "HB 4 C Wing Marina End Lift")
        self.assertFalse(rec1["from_other_wing"])

        # Test 2: C Wing Floor 4 -> Ground, both C Wing lifts far above going Up (12▲, 11▲), D Nitte idle on Floor 4 -> D Nitte
        state = self._set_all_four(("12", "up"), ("11", "up"), ("4", "idle"), ("9", "up"))
        rec2 = recommend_lift(state, wing="C Wing", location="room", saved_floor="4", now_sec=state["server_time"])
        self.assertEqual(rec2["best"]["name"], "HB 4 D Wing Nitte End Lift")
        self.assertTrue(rec2["from_other_wing"])

        # Test 3: Ground (C Wing), all 4 lifts idle on Ground -> C Wing Nitte End (Near Entrance tie-breaker)
        state = self._set_all_four(("G", "idle"), ("G", "idle"), ("G", "idle"), ("G", "idle"))
        rec3 = recommend_lift(state, wing="C Wing", location="ground", saved_floor="4", now_sec=state["server_time"])
        self.assertEqual(rec3["best"]["name"], "HB 4 C Wing Nitte End Lift")
        self.assertFalse(rec3["from_other_wing"])

        # Test 4: Ground (C Wing), C lifts far up (11▲, 9▼), D Nitte idle on Ground -> D Nitte (Ground lobby crossover)
        state = self._set_all_four(("11", "up"), ("9", "down"), ("G", "idle"), ("6", "up"))
        rec4 = recommend_lift(state, wing="C Wing", location="ground", saved_floor="4", now_sec=state["server_time"])
        self.assertEqual(rec4["best"]["name"], "HB 4 D Wing Nitte End Lift")
        self.assertTrue(rec4["from_other_wing"])

        # Test 5: D Wing Floor 5 -> Ground: D Nitte 4▼ (already passed 5: score 35) vs D Marina 8▼ (heading to 5: score 25) -> D Marina
        state = self._set_all_four(("2", "up"), ("1", "up"), ("4", "down"), ("8", "down"))
        rec5 = recommend_lift(state, wing="D Wing", location="room", saved_floor="5", now_sec=state["server_time"])
        self.assertEqual(rec5["best"]["name"], "HB 4 D Wing Marina End Lift")
        self.assertFalse(rec5["from_other_wing"])

        # Test 6: D Wing Floor 7 -> Ground: D Marina idle right on Floor 7 (score 2) beats D Nitte 9▼ (score 15)
        state = self._set_all_four(("7", "idle"), ("10", "down"), ("9", "down"), ("7", "idle"))
        rec6 = recommend_lift(state, wing="D Wing", location="room", saved_floor="7", now_sec=state["server_time"])
        self.assertEqual(rec6["best"]["name"], "HB 4 D Wing Marina End Lift")

        # Test 7: C Wing Floor 12 -> Ground: C Nitte Unavailable, C Marina 11▲ coming up (score 22) vs D Nitte 12▼ (score 30) -> C Marina
        state = self._set_all_four(("4", "unavailable"), ("11", "up"), ("12", "down"), ("5", "idle"))
        rec7 = recommend_lift(state, wing="C Wing", location="room", saved_floor="12", now_sec=state["server_time"])
        self.assertEqual(rec7["best"]["name"], "HB 4 C Wing Marina End Lift")
        self.assertFalse(rec7["from_other_wing"])

        # Test 8: Both C Wing lifts Unavailable (Floor 4 -> Ground) -> D Nitte 6▼ beats D Marina 2●
        state = self._set_all_four(("4", "unavailable"), ("7", "unavailable"), ("6", "down"), ("2", "idle"))
        rec8 = recommend_lift(state, wing="C Wing", location="room", saved_floor="4", now_sec=state["server_time"])
        self.assertEqual(rec8["best"]["name"], "HB 4 D Wing Nitte End Lift")
        self.assertTrue(rec8["from_other_wing"])

        # Test 9: Stale report (15m old on Floor 1) vs Fresh report (10s old on Floor 2) at Ground (C Wing) -> Fresh C Marina
        state = self._set_all_four(("1", "idle"), ("2", "idle"), ("4", "down"), ("8", "up"))
        now_sec = state["server_time"] + 10.0
        state["lifts"][0]["updated_at"] = now_sec - 900.0
        state["lifts"][1]["updated_at"] = now_sec - 10.0
        state["lifts"][2]["updated_at"] = now_sec - 10.0
        state["lifts"][3]["updated_at"] = now_sec - 10.0
        rec9 = recommend_lift(state, wing="C Wing", location="ground", saved_floor="4", now_sec=now_sec)
        self.assertEqual(rec9["best"]["name"], "HB 4 C Wing Marina End Lift")

        # Test 10: All 4 lifts Unavailable -> best is None
        state = self._set_all_four(("G", "unavailable"), ("5", "unavailable"), ("8", "unavailable"), ("12", "unavailable"))
        rec10 = recommend_lift(state, wing="C Wing", location="ground", saved_floor="4", now_sec=state["server_time"])
        self.assertIsNone(rec10["best"])

        # Test 11: Room Floor 4 (C Wing): C Nitte 8▼ (35) vs C Marina 7▼ (25) — 1 floor difference
        # If near Nitte End, Nitte wins (35 vs 25+12=37); if near Marina End, Marina wins (25 vs 35+12=47)
        state = self._set_all_four(("8", "down"), ("7", "down"), ("2", "up"), ("1", "up"))
        rec11_nitte = recommend_lift(state, wing="C Wing", location="room", saved_floor="4", near_end="nitte", now_sec=state["server_time"])
        self.assertEqual(rec11_nitte["best"]["name"], "HB 4 C Wing Nitte End Lift")
        rec11_marina = recommend_lift(state, wing="C Wing", location="room", saved_floor="4", near_end="marina", now_sec=state["server_time"])
        self.assertEqual(rec11_marina["best"]["name"], "HB 4 C Wing Marina End Lift")

    def test_multi_block_lifts_isolated_and_named_per_block(self) -> None:
        status, hb2, _ = self._request("GET", "/api/state?block=HB%202")
        self.assertEqual(status, 200)
        self.assertEqual(hb2["building_name"], "HB 2")
        self.assertEqual(hb2["lifts"][0]["name"], "HB 2 C Wing Nitte End Lift")
        self.assertEqual(hb2["lifts"][1]["name"], "HB 2 C Wing Marina End Lift")
        self.assertEqual(hb2["lifts"][2]["name"], "HB 2 D Wing Nitte End Lift")
        self.assertEqual(hb2["lifts"][3]["name"], "HB 2 D Wing Marina End Lift")

        status_post, hb2_updated, _ = self._request(
            "POST",
            "/api/lifts/1/report",
            {"block": "HB 2", "floor": "9", "direction": "down"},
            client_ip="10.0.0.210",
        )
        self.assertEqual(status_post, 200)
        self.assertEqual(hb2_updated["lifts"][0]["floor"], "9")

        # HB 4 remains untouched at Ground
        _, hb4, _ = self._request("GET", "/api/state?block=HB%204")
        self.assertEqual(hb4["lifts"][0]["floor"], "G")


if __name__ == "__main__":
    unittest.main()
