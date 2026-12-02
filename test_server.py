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

from server import (
    OUTAGE_RECHECK_SECONDS,
    POSITION_MAX_AGE_SECONDS,
    EventBroker,
    LiftStore,
    RateLimiter,
    make_handler,
    recommend_lift,
)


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
        # Test 1 (Worked example Room -> Ground): C Wing Floor 8, p=4 (x=26), a=0
        # CN=3▲, CF=12●, DN=10▼, DF=2▼ -> CN wins (≈ 87s) because DN passes floor 8 while walking
        state = self._set_all_four(("3", "up"), ("12", "idle"), ("10", "down"), ("2", "down"))
        rec1 = recommend_lift(state, wing="C Wing", location="room", saved_floor="8", room_pos=4, now_sec=state["server_time"])
        self.assertEqual(rec1["best"]["name"], "HB 4 C Wing Nitte End Lift")
        self.assertAlmostEqual(rec1["score"], 87.0, delta=1.0)
        self.assertFalse(rec1["from_other_wing"])

        # Test 2 (Worked example Ground -> Room): same lifts, f=8, p=4 -> CN wins (≈ 108.7s) over DN (≈ 117.8s)
        rec2 = recommend_lift(state, wing="C Wing", location="ground", saved_floor="8", room_pos=4, now_sec=state["server_time"])
        self.assertEqual(rec2["best"]["name"], "HB 4 C Wing Nitte End Lift")
        self.assertAlmostEqual(rec2["score"], 108.7, delta=1.5)

        # Test 3 (User's screenshot case): C Wing, Floor 4, Nitte End (p=5)
        # CN=12▼, CF=1▲, DN=11●, DF=11⚠ -> CN wins for both Room and Ground
        state = self._set_all_four(("12", "down"), ("1", "up"), ("11", "idle"), ("11", "unavailable"))
        rec3_room = recommend_lift(state, wing="C Wing", location="room", saved_floor="4", near_end="nitte", now_sec=state["server_time"])
        self.assertEqual(rec3_room["best"]["name"], "HB 4 C Wing Nitte End Lift")
        rec3_ground = recommend_lift(state, wing="C Wing", location="ground", saved_floor="4", near_end="nitte", now_sec=state["server_time"])
        self.assertEqual(rec3_ground["best"]["name"], "HB 4 C Wing Nitte End Lift")

        # Test 4a (10s walk tie-break): Ground, C Wing Floor 4, Nitte End, CN=10▼ (76.9s, walk=25s) vs DN=G● (73.4s, walk=50s)
        # Difference is 3.5s (<= 10s), so tie-break picks CN (less walking)!
        state = self._set_all_four(("10", "down"), ("12", "idle"), ("G", "idle"), ("9", "up"))
        rec4_tie = recommend_lift(state, wing="C Wing", location="ground", saved_floor="4", near_end="nitte", now_sec=state["server_time"])
        self.assertEqual(rec4_tie["best"]["name"], "HB 4 C Wing Nitte End Lift")

        # Test 4b (Ground vs Room switching): CN=12●, CF=12●, DN=G●, DF=9▲
        # Room (Floor 4 -> Down): CN (12●, walk=25s, wait=29s, Total=72.4s) beats DN (walk=50s, wait=17s, Total=85.4s)
        # Ground (G -> Floor 4): DN (G●, Total=73.4s) beats CN (12●, Total=84.4s) by > 10s
        state = self._set_all_four(("12", "idle"), ("12", "idle"), ("G", "idle"), ("9", "up"))
        rec4_room = recommend_lift(state, wing="C Wing", location="room", saved_floor="4", near_end="nitte", now_sec=state["server_time"])
        self.assertEqual(rec4_room["best"]["name"], "HB 4 C Wing Nitte End Lift")
        rec4_ground = recommend_lift(state, wing="C Wing", location="ground", saved_floor="4", near_end="nitte", now_sec=state["server_time"])
        self.assertEqual(rec4_ground["best"]["name"], "HB 4 D Wing Nitte End Lift")
        self.assertTrue(rec4_ground["from_other_wing"])

        # Test 5 (Marina End room): C Wing Floor 6, Marina End (p=25, x=5):
        # Fresh CF at Floor 6● is eligible, while CN's 200-second-old position is excluded.
        state = self._set_all_four(("12", "idle"), ("6", "idle"), ("5", "idle"), ("1", "up"))
        now_5 = state["server_time"] + 10.0
        state["lifts"][0]["updated_at"] = now_5 - 200.0
        state["lifts"][1]["updated_at"] = now_5
        state["lifts"][2]["updated_at"] = now_5
        state["lifts"][3]["updated_at"] = now_5
        rec5 = recommend_lift(state, wing="C Wing", location="room", saved_floor="6", near_end="marina", now_sec=now_5)
        self.assertEqual(rec5["best"]["name"], "HB 4 C Wing Marina End Lift")

        # Test 6 (D Wing Floor 7 -> Ground, Nitte End): DN=11▼ projects to L'=8.28▼ (right above Floor 7, Total≈63s) -> DN wins
        state = self._set_all_four(("1", "up"), ("2", "up"), ("11", "down"), ("7", "idle"))
        rec6 = recommend_lift(state, wing="D Wing", location="room", saved_floor="7", near_end="nitte", now_sec=state["server_time"])
        self.assertEqual(rec6["best"]["name"], "HB 4 D Wing Nitte End Lift")

        # Test 7 (Both C Wing lifts Unavailable): Floor 4 -> Ground, Nitte End -> DN=6▼ beats DF=2●
        state = self._set_all_four(("4", "unavailable"), ("7", "unavailable"), ("6", "down"), ("2", "idle"))
        rec7 = recommend_lift(state, wing="C Wing", location="room", saved_floor="4", near_end="nitte", now_sec=state["server_time"])
        self.assertEqual(rec7["best"]["name"], "HB 4 D Wing Nitte End Lift")
        self.assertTrue(rec7["from_other_wing"])

        # Test 8: Ten-minute-old positions are too old to recommend.
        state = self._set_all_four(("4", "down"), ("1", "up"), ("4", "idle"), ("12", "idle"))
        now_sec = state["server_time"] + 600.0
        rec8 = recommend_lift(state, wing="C Wing", location="room", saved_floor="4", near_end="nitte", now_sec=now_sec)
        self.assertIsNone(rec8["best"])
        self.assertFalse(rec8["advise_stairs"])

        # Test 9 (Stairs advisory for 21yo with 3kg backpack): down=8s/floor (16s on Floor 2), up=12s/floor (24s on Floor 2)
        state = self._set_all_four(("11", "up"), ("10", "up"), ("9", "idle"), ("12", "idle"))
        rec9_down = recommend_lift(state, wing="C Wing", location="room", saved_floor="2", near_end="nitte", now_sec=state["server_time"])
        self.assertTrue(rec9_down["advise_stairs"])
        self.assertEqual(rec9_down["stairs_time"], 16.0)
        rec9_up = recommend_lift(state, wing="C Wing", location="ground", saved_floor="2", near_end="nitte", now_sec=state["server_time"])
        self.assertTrue(rec9_up["advise_stairs"])
        self.assertEqual(rec9_up["stairs_time"], 24.0)

        # Test 10 (All 4 lifts Unavailable): best is None and advise_stairs is True
        state = self._set_all_four(("G", "unavailable"), ("5", "unavailable"), ("8", "unavailable"), ("12", "unavailable"))
        rec10 = recommend_lift(state, wing="C Wing", location="room", saved_floor="4", near_end="nitte", now_sec=state["server_time"])
        self.assertIsNone(rec10["best"])
        self.assertTrue(rec10["advise_stairs"])

    def test_unreported_lifts_have_no_observation_or_recommendation(self) -> None:
        status, state, _ = self._request("GET", "/api/state?block=HB%205")
        self.assertEqual(status, 200)
        for lift in state["lifts"]:
            self.assertEqual(lift["report_count"], 0)
            self.assertIsNone(lift["updated_at"])
        self.assertEqual(state["position_max_age_seconds"], POSITION_MAX_AGE_SECONDS)
        self.assertEqual(state["outage_recheck_seconds"], OUTAGE_RECHECK_SECONDS)
        rec = recommend_lift(state, "C Wing", "room", "8", now_sec=state["server_time"])
        self.assertIsNone(rec["best"])
        self.assertFalse(rec["advise_stairs"])

    def test_positions_expire_at_the_cutoff_and_new_reports_restore_eligibility(self) -> None:
        state = self.store.update_lift(1, "8", "down")
        observed = state["lifts"][0]["updated_at"]
        cutoff = observed + POSITION_MAX_AGE_SECONDS
        still_fresh = recommend_lift(state, "C Wing", "room", "8", now_sec=cutoff - 0.01)
        expired = recommend_lift(state, "C Wing", "room", "8", now_sec=cutoff)
        self.assertEqual(still_fresh["best"]["id"], 1)
        self.assertIsNone(expired["best"])

        updated_state = self.store.update_lift(1, "7", "idle")
        restored = recommend_lift(
            updated_state, "C Wing", "room", "8", now_sec=updated_state["server_time"]
        )
        self.assertEqual(restored["best"]["floor"], "7")

    def test_outage_stays_excluded_after_its_reconfirmation_deadline(self) -> None:
        state = self._set_all_four(*[("G", "unavailable")] * 4)
        now = state["server_time"] + POSITION_MAX_AGE_SECONDS
        still_recent = recommend_lift(state, "C Wing", "room", "8", now_sec=now)
        self.assertIsNone(still_recent["best"])
        self.assertTrue(still_recent["advise_stairs"])

        cutoff = min(lift["updated_at"] for lift in state["lifts"]) + OUTAGE_RECHECK_SECONDS
        needs_recheck = recommend_lift(state, "C Wing", "room", "8", now_sec=cutoff)
        self.assertIsNone(needs_recheck["best"])
        self.assertFalse(needs_recheck["advise_stairs"])

    def test_report_revision_matches_live_event_and_persists_across_reopen(self) -> None:
        hb4_events = self.broker.subscribe("HB 4")
        hb5_events = self.broker.subscribe("HB 5")
        _, initial, _ = self._request("GET", "/api/state?block=HB%205")
        status, report, _ = self._request(
            "POST", "/api/lifts/1/report", {"block": "HB 5", "floor": "7", "direction": "down"}
        )
        self.assertEqual(status, 200)
        event = hb5_events.get(timeout=1)
        event_type, event_data = event.splitlines()[:2]
        self.assertEqual(event_type, "event: state")
        snapshot = json.loads(event_data.removeprefix("data: "))
        self.assertEqual(snapshot["building_name"], "HB 5")
        self.assertGreater(snapshot["revision"], initial["revision"])
        self.assertEqual(snapshot["revision"], report["revision"])
        self.assertTrue(hb4_events.empty())

        reopened = LiftStore(self.db_path)
        self.assertEqual(reopened.get_state("HB 5")["revision"], report["revision"])
        config = reopened.update_config(lift_names={"1": "Updated lift"})
        self.assertGreater(config["revision"], report["revision"])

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
