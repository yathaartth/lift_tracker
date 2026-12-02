"""Crowdsourced Lift Tracker web server using Python stdlib + SQLite + SSE."""

from __future__ import annotations

import json
import mimetypes
import os
import queue
import re
import sqlite3
import threading
import time
from contextlib import closing
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DEFAULT_DB_PATH = BASE_DIR / "lift_tracker.db"

VALID_DIRECTIONS = {"up", "down", "idle", "unavailable", "maintenance"}
VALID_CROWD_LEVELS = {"", "empty", "moderate", "crowded"}
DEFAULT_FLOORS = ["G", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12"]
DEFAULT_BUILDING_NAME = "HB 4"
def make_default_lifts(block: str = DEFAULT_BUILDING_NAME) -> list[dict[str, Any]]:
    """Build the 4 standard lifts for a hostel block."""
    return [
        {"id": 1, "name": f"{block} C Wing Nitte End Lift", "wing": f"{block} C Wing", "zone": "Near Entrance"},
        {"id": 2, "name": f"{block} C Wing Marina End Lift", "wing": f"{block} C Wing", "zone": "Far End"},
        {"id": 3, "name": f"{block} D Wing Nitte End Lift", "wing": f"{block} D Wing", "zone": "Near Entrance"},
        {"id": 4, "name": f"{block} D Wing Marina End Lift", "wing": f"{block} D Wing", "zone": "Far End"},
    ]


DEFAULT_LIFTS = make_default_lifts(DEFAULT_BUILDING_NAME)

RATE_LIMIT_SECONDS = 10.0
POSITION_MAX_AGE_SECONDS = 120
OUTAGE_RECHECK_SECONDS = 30 * 60
MAX_SSE_CLIENTS = 200
MAX_BODY_BYTES = 16384
CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def sanitize_text(value: Any, max_len: int) -> str:
    """Strip control characters, collapse whitespace edges, and enforce length."""
    cleaned = CONTROL_CHARS_RE.sub("", str(value or "")).strip()
    return cleaned[:max_len]


class RateLimiter:
    """Thread-safe per-user cooldown limiter (1 response per window_seconds)."""

    def __init__(self, window_seconds: float = RATE_LIMIT_SECONDS) -> None:
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._last_action: dict[str, float] = {}

    def check_and_consume(self, key: str, now: float | None = None) -> float:
        """Return 0.0 if allowed (and record timestamp), else remaining wait seconds."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            # Periodic cleanup of stale entries to keep memory bounded
            if len(self._last_action) > 2048:
                cutoff = ts - self.window_seconds * 2
                self._last_action = {
                    k: v for k, v in self._last_action.items() if v > cutoff
                }
            last = self._last_action.get(key)
            if last is not None:
                elapsed = ts - last
                if elapsed < self.window_seconds:
                    return round(self.window_seconds - elapsed, 1)
            self._last_action[key] = ts
            return 0.0

    def remaining(self, key: str, now: float | None = None) -> float:
        """Peek remaining cooldown without consuming it."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            last = self._last_action.get(key)
            if last is None:
                return 0.0
            elapsed = ts - last
            return round(max(0.0, self.window_seconds - elapsed), 1)


class EventBroker:
    """Thread-safe pub/sub broker for Server-Sent Events."""

    def __init__(self, max_clients: int = MAX_SSE_CLIENTS) -> None:
        self.max_clients = max_clients
        self._lock = threading.Lock()
        self._subscribers: dict[queue.Queue[str], str] = {}

    def subscribe(self, block: str = DEFAULT_BUILDING_NAME) -> queue.Queue[str] | None:
        q: queue.Queue[str] = queue.Queue(maxsize=64)
        with self._lock:
            if len(self._subscribers) >= self.max_clients:
                return None
            self._subscribers[q] = block
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._subscribers.pop(q, None)

    def publish(self, event: str, payload: Any, block: str | None = None) -> None:
        message = f"event: {event}\ndata: {json.dumps(payload)}\n\n"
        with self._lock:
            dead: list[queue.Queue[str]] = []
            for q, sub_block in self._subscribers.items():
                if block is not None and sub_block != block:
                    continue
                try:
                    q.put_nowait(message)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._subscribers.pop(q, None)


class LiftStore:
    """SQLite-backed state and history store for the building's lifts."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> closing[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return closing(conn)

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS block_lifts (
                    block TEXT NOT NULL,
                    id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    wing TEXT NOT NULL DEFAULT '',
                    zone TEXT NOT NULL DEFAULT '',
                    floor TEXT NOT NULL DEFAULT 'G',
                    direction TEXT NOT NULL DEFAULT 'idle',
                    crowd TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL,
                    report_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (block, id)
                );

                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    block TEXT NOT NULL DEFAULT 'HB 4',
                    lift_id INTEGER NOT NULL,
                    lift_name TEXT NOT NULL,
                    wing TEXT NOT NULL DEFAULT '',
                    floor TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    crowd TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    reported_at REAL NOT NULL
                );
                """
            )

            history_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(history)").fetchall()
            }
            if "wing" not in history_cols:
                conn.execute("ALTER TABLE history ADD COLUMN wing TEXT NOT NULL DEFAULT ''")
            if "block" not in history_cols:
                conn.execute("ALTER TABLE history ADD COLUMN block TEXT NOT NULL DEFAULT 'HB 4'")

            floors_row = conn.execute(
                "SELECT value FROM settings WHERE key = 'floors'"
            ).fetchone()
            if floors_row is None:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('floors', ?)",
                    (json.dumps(DEFAULT_FLOORS),),
                )

            building_row = conn.execute(
                "SELECT value FROM settings WHERE key = 'building_name'"
            ).fetchone()
            default_block = json.loads(building_row["value"]) if building_row else DEFAULT_BUILDING_NAME
            if building_row is None:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('building_name', ?)",
                    (json.dumps(default_block),),
                )

            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('state_revision', '0')")
            self._ensure_block_lifts(conn, default_block)
            conn.commit()

    def _normalize_block(self, block: str | None) -> str:
        clean = sanitize_text(block, 24) if block else ""
        return clean or self.get_default_block()

    def get_default_block(self) -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'building_name'"
            ).fetchone()
            return json.loads(row["value"]) if row else DEFAULT_BUILDING_NAME

    def _ensure_block_lifts(self, conn: sqlite3.Connection, block: str) -> None:
        existing = conn.execute(
            "SELECT COUNT(*) FROM block_lifts WHERE block = ?", (block,)
        ).fetchone()[0]
        if existing == 0:
            now = time.time()
            for lift in make_default_lifts(block):
                conn.execute(
                    """
                    INSERT INTO block_lifts (block, id, name, wing, zone, floor, direction, crowd, note, updated_at, report_count)
                    VALUES (?, ?, ?, ?, ?, 'G', 'idle', '', '', ?, 0)
                    """,
                    (block, lift["id"], lift["name"], lift["wing"], lift["zone"], now),
                )

    def get_floors(self) -> list[str]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'floors'"
            ).fetchone()
            return json.loads(row["value"]) if row else list(DEFAULT_FLOORS)

    def get_state(self, block: str | None = None) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            floors_row = conn.execute(
                "SELECT value FROM settings WHERE key = 'floors'"
            ).fetchone()
            building_row = conn.execute(
                "SELECT value FROM settings WHERE key = 'building_name'"
            ).fetchone()
            default_block = json.loads(building_row["value"]) if building_row else DEFAULT_BUILDING_NAME
            active_block = sanitize_text(block, 24) if block else ""
            if not active_block:
                active_block = default_block
            self._ensure_block_lifts(conn, active_block)
            conn.commit()

            lifts = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT id, name, wing, zone, floor, direction, crowd, note,
                           CASE WHEN report_count > 0 THEN updated_at END AS updated_at, report_count
                    FROM block_lifts
                    WHERE block = ?
                    ORDER BY id ASC
                    """,
                    (active_block,),
                ).fetchall()
            ]
            history = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT id, lift_id, lift_name, wing, floor, direction, crowd, note, reported_at
                    FROM history
                    WHERE block = ?
                    ORDER BY id DESC
                    LIMIT 15
                    """,
                    (active_block,),
                ).fetchall()
            ]
            revision = conn.execute("SELECT value FROM settings WHERE key = 'state_revision'").fetchone()
            return {
                "building_name": active_block,
                "floors": json.loads(floors_row["value"]) if floors_row else list(DEFAULT_FLOORS),
                "lifts": lifts,
                "history": history,
                "revision": int(revision["value"]),
                "server_time": time.time(),
                "cooldown_seconds": int(RATE_LIMIT_SECONDS),
                "position_max_age_seconds": POSITION_MAX_AGE_SECONDS,
                "outage_recheck_seconds": OUTAGE_RECHECK_SECONDS,
            }

    def _advance_revision(self, conn: sqlite3.Connection) -> None:
        conn.execute("UPDATE settings SET value = CAST(value AS INTEGER) + 1 WHERE key = 'state_revision'")

    def update_lift(
        self,
        lift_id: int,
        floor: str,
        direction: str,
        crowd: str = "",
        note: str = "",
        block: str | None = None,
    ) -> dict[str, Any]:
        floors = self.get_floors()
        if floor not in floors:
            raise ValueError(f"Invalid floor '{floor}'. Expected one of {floors}.")
        if direction not in VALID_DIRECTIONS:
            raise ValueError(
                f"Invalid direction '{direction}'. Expected one of {sorted(VALID_DIRECTIONS)}."
            )
        normalized_dir = "unavailable" if direction == "maintenance" else direction
        if crowd not in VALID_CROWD_LEVELS:
            raise ValueError(
                f"Invalid crowd level '{crowd}'. Expected one of {sorted(VALID_CROWD_LEVELS)}."
            )
        clean_note = sanitize_text(note, 80)
        with self._lock, self._connect() as conn:
            building_row = conn.execute(
                "SELECT value FROM settings WHERE key = 'building_name'"
            ).fetchone()
            default_block = json.loads(building_row["value"]) if building_row else DEFAULT_BUILDING_NAME
            active_block = sanitize_text(block, 24) if block else ""
            if not active_block:
                active_block = default_block
            self._ensure_block_lifts(conn, active_block)

            lift_row = conn.execute(
                "SELECT id, name, wing FROM block_lifts WHERE block = ? AND id = ?",
                (active_block, lift_id),
            ).fetchone()
            if lift_row is None:
                raise KeyError(f"Lift {lift_id} not found.")

            now = time.time()
            conn.execute(
                """
                UPDATE block_lifts
                SET floor = ?, direction = ?, crowd = ?, note = ?, updated_at = ?, report_count = report_count + 1
                WHERE block = ? AND id = ?
                """,
                (floor, normalized_dir, crowd, clean_note, now, active_block, lift_id),
            )
            conn.execute(
                """
                INSERT INTO history (block, lift_id, lift_name, wing, floor, direction, crowd, note, reported_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    active_block,
                    lift_id,
                    lift_row["name"],
                    lift_row["wing"],
                    floor,
                    normalized_dir,
                    crowd,
                    clean_note,
                    now,
                ),
            )
            self._advance_revision(conn)
            conn.commit()
        return self.get_state(block=active_block)

    def update_config(
        self,
        building_name: str | None = None,
        floors: list[str] | None = None,
        lift_names: dict[str, str] | None = None,
        lift_wings: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            building_row = conn.execute(
                "SELECT value FROM settings WHERE key = 'building_name'"
            ).fetchone()
            active_block = json.loads(building_row["value"]) if building_row else DEFAULT_BUILDING_NAME

            if building_name is not None:
                clean_name = sanitize_text(building_name, 60)
                if not clean_name:
                    raise ValueError("Building name cannot be empty.")
                active_block = clean_name
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES ('building_name', ?)",
                    (json.dumps(clean_name),),
                )

            self._ensure_block_lifts(conn, active_block)

            if floors is not None:
                cleaned_floors = [sanitize_text(f, 8) for f in floors]
                cleaned_floors = [f for f in cleaned_floors if f]
                if len(cleaned_floors) < 2 or len(cleaned_floors) > 40:
                    raise ValueError("Building must have between 2 and 40 floors.")
                seen: set[str] = set()
                unique_floors: list[str] = []
                for f in cleaned_floors:
                    if f not in seen:
                        seen.add(f)
                        unique_floors.append(f)
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES ('floors', ?)",
                    (json.dumps(unique_floors),),
                )
                fallback = unique_floors[0]
                placeholders = ",".join("?" for _ in unique_floors)
                conn.execute(
                    f"UPDATE block_lifts SET floor = ? WHERE floor NOT IN ({placeholders})",
                    [fallback, *unique_floors],
                )

            if lift_names is not None:
                for raw_id, raw_name in lift_names.items():
                    lift_id = int(raw_id)
                    clean_lift_name = sanitize_text(raw_name, 36)
                    if not clean_lift_name:
                        raise ValueError(f"Lift {lift_id} name cannot be empty.")
                    conn.execute(
                        "UPDATE block_lifts SET name = ? WHERE block = ? AND id = ?",
                        (clean_lift_name, active_block, lift_id),
                    )

            if lift_wings is not None:
                for raw_id, raw_wing in lift_wings.items():
                    lift_id = int(raw_id)
                    clean_wing = sanitize_text(raw_wing, 36)
                    conn.execute(
                        "UPDATE block_lifts SET wing = ? WHERE block = ? AND id = ?",
                        (clean_wing, active_block, lift_id),
                    )
            self._advance_revision(conn)
            conn.commit()
        return self.get_state(block=active_block)


CORRIDOR_ROOMS_PER_WING = 30.0
CORRIDOR_CURVE = 10.0
ENTRANCE_X = CORRIDOR_ROOMS_PER_WING + CORRIDOR_CURVE / 2.0  # 35.0
T_FLIGHT = 3.0
T_STOP = 8.0
P_STOP = 0.2
T_EFF = T_FLIGHT + P_STOP * T_STOP  # 4.6 s per floor
T_WAKE = 5.0
T_WALK = 2.5
ALPHA_OVERSHOOT = 0.4
STALE_GRACE_SEC = 60.0
STALE_LAMBDA = 0.3
TIE_BREAK_SEC = 10.0
T_STAIRS_UP = 12.0    # Moderate 21yo student with 3 kg backpack climbing up (s/floor)
T_STAIRS_DOWN = 8.0   # Moderate 21yo student with 3 kg backpack climbing down (s/floor)


def _lift_corridor_x(lift: dict[str, Any]) -> float:
    """Return 1D corridor coordinate for a lift (CF=0, CN=30, DN=40, DF=70)."""
    wing_lower = lift.get("wing", "").lower()
    name_lower = lift.get("name", "").lower()
    is_d_wing = "d wing" in wing_lower or "d wing" in name_lower or lift.get("id") in (3, 4)
    is_marina = "marina" in name_lower or lift.get("zone") == "Far End" or lift.get("id") in (2, 4)
    if is_d_wing:
        return (CORRIDOR_ROOMS_PER_WING * 2 + CORRIDOR_CURVE) if is_marina else (CORRIDOR_ROOMS_PER_WING + CORRIDOR_CURVE)
    return 0.0 if is_marina else CORRIDOR_ROOMS_PER_WING


def _room_corridor_x(wing: str, near_end: str = "", room_pos: float | None = None) -> float:
    """Return 1D corridor coordinate for the student's room."""
    if room_pos is not None:
        p = max(0.0, min(CORRIDOR_ROOMS_PER_WING, float(room_pos)))
    elif near_end == "nitte":
        p = 5.0
    elif near_end == "marina":
        p = 25.0
    else:
        p = 15.0

    wing_lower = wing.strip().lower()
    if "d wing" in wing_lower:
        return CORRIDOR_ROOMS_PER_WING + CORRIDOR_CURVE + p
    return CORRIDOR_ROOMS_PER_WING - p


def _project_lift(direction: str, floor_idx: float, walk_in: float, top_idx: float) -> tuple[str, float]:
    """Project lift position forward by walk_in; clamp at 0 or N as IDLE."""
    if direction == "idle":
        return "idle", floor_idx
    moves = walk_in / T_EFF
    if direction == "up":
        projected = floor_idx + moves
        if projected >= top_idx:
            return "idle", top_idx
        return "up", projected
    projected = floor_idx - moves
    if projected <= 0.0:
        return "idle", 0.0
    return "down", projected


def _floors_to_reach(proj_state: str, l_prime: float, call_f: float, want_dir: str, top_idx: float) -> float:
    """Calculate expected floors D the lift must travel to reach call_f heading want_dir."""
    if proj_state == "idle":
        return abs(l_prime - call_f)
    if want_dir == "up" and proj_state == "up" and l_prime <= call_f:
        return call_f - l_prime
    if want_dir == "down" and proj_state == "down" and l_prime >= call_f:
        return l_prime - call_f

    m = max(l_prime, call_f)
    t_up = m + ALPHA_OVERSHOOT * (top_idx - m)

    if proj_state == "up" and want_dir == "down":
        return (t_up - l_prime) + (t_up - call_f)
    if proj_state == "down" and want_dir == "up":
        return l_prime + call_f
    if proj_state == "up" and want_dir == "up":
        return (t_up - l_prime) + t_up + call_f
    # proj_state == "down" and want_dir == "down" and l_prime < call_f
    return l_prime + t_up + (t_up - call_f)


def score_lifts(
    lifts: list[dict[str, Any]],
    floors: list[str],
    my_floor: str,
    want_dir: str,
    user_wing: str = "",
    location: str = "ground",
    near_end: str = "",
    room_pos: float | None = None,
    now_sec: float | None = None,
) -> list[dict[str, Any]]:
    """Score all available lifts by total door-to-door time (walk + wait + ride + staleness)."""
    if my_floor not in floors:
        return []
    room_floor_idx = float(floors.index(my_floor))
    top_idx = float(max(1, len(floors) - 1))
    call_f = 0.0 if location == "ground" else room_floor_idx
    ts = time.time() if now_sec is None else now_sec

    room_x = _room_corridor_x(user_wing, near_end=near_end, room_pos=room_pos)
    start_x = ENTRANCE_X if location == "ground" else room_x
    end_x = room_x if location == "ground" else ENTRANCE_X
    wing_lower = user_wing.strip().lower()

    working = [
        lift for lift in lifts
        if lift["direction"] not in ("unavailable", "maintenance")
        and lift["floor"] in floors
        and lift["report_count"] > 0
        and lift["updated_at"] is not None
        and ts - lift["updated_at"] < POSITION_MAX_AGE_SECONDS
    ]
    if not working:
        return []

    ages = [max(0.0, ts - float(l["updated_at"])) for l in working]

    ranked: list[dict[str, Any]] = []
    for lift, age_sec in zip(working, ages):
        lift_x = _lift_corridor_x(lift)
        walk_in = T_WALK * abs(start_x - lift_x)
        walk_out = T_WALK * abs(lift_x - end_x)
        walk_total = walk_in + walk_out
        ride_time = room_floor_idx * T_EFF

        lift_idx = float(floors.index(lift["floor"]))
        proj_state, l_prime = _project_lift(lift["direction"], lift_idx, walk_in, top_idx)
        d_floors = _floors_to_reach(proj_state, l_prime, call_f, want_dir, top_idx)
        if proj_state == "idle":
            wait = d_floors * T_FLIGHT + T_WAKE
        else:
            wait = d_floors * T_EFF
        stale_pen = STALE_LAMBDA * max(0.0, age_sec - STALE_GRACE_SEC)
        total = walk_total + wait + ride_time + stale_pen

        lift_wing_lower = lift.get("wing", "").lower()
        same_wing = True
        if wing_lower:
            same_wing = (
                lift_wing_lower == wing_lower
                or lift_wing_lower.endswith(f" {wing_lower}")
            )

        ranked.append(
            {
                "lift": lift,
                "score": round(total, 2),
                "walk": round(walk_total, 2),
                "wait": round(wait, 2),
                "same_wing": same_wing,
            }
        )

    ranked.sort(key=lambda item: (item["score"], item["walk"]))
    return ranked


def recommend_lift(
    state: dict[str, Any],
    wing: str,
    location: str,
    saved_floor: str,
    near_end: str = "",
    room_pos: float | None = None,
    now_sec: float | None = None,
) -> dict[str, Any]:
    """Choose the best lift across all 4 lifts using total door-to-door time + 10s walk tie-break."""
    floors = state["floors"]
    room_floor = saved_floor if saved_floor in floors else floors[0]
    want_dir = "up" if location == "ground" else "down"

    ranked = score_lifts(
        state["lifts"],
        floors,
        room_floor,
        want_dir,
        user_wing=wing,
        location=location,
        near_end=near_end,
        room_pos=room_pos,
        now_sec=now_sec,
    )
    stairs_rate = T_STAIRS_UP if location == "ground" else T_STAIRS_DOWN
    if not ranked:
        ts = time.time() if now_sec is None else now_sec
        lifts = state["lifts"]
        all_reported_unavailable = bool(lifts) and all(
            lift["direction"] in ("unavailable", "maintenance")
            and lift["report_count"] > 0
            and lift["updated_at"] is not None
            and ts - lift["updated_at"] < OUTAGE_RECHECK_SECONDS
            for lift in lifts
        )
        return {
            "best": None,
            "score": None,
            "from_other_wing": False,
            "advise_stairs": floors.index(room_floor) > 0 and all_reported_unavailable,
            "stairs_time": floors.index(room_floor) * stairs_rate,
            "ranked": [],
        }

    # 10s tie-break: among candidates within TIE_BREAK_SEC of the lowest Total, pick least walking
    min_total = ranked[0]["score"]
    near_best = [r for r in ranked if r["score"] - min_total <= TIE_BREAK_SEC]
    top = min(near_best, key=lambda r: (r["walk"], r["score"]))
    if top is not ranked[0]:
        ranked = [top] + [r for r in ranked if r is not top]

    room_idx = floors.index(room_floor)
    stairs_time = round(room_idx * stairs_rate, 2)
    advise_stairs = room_idx > 0 and stairs_time < top["score"]

    return {
        "best": top["lift"],
        "score": top["score"],
        "from_other_wing": not top["same_wing"],
        "advise_stairs": advise_stairs,
        "stairs_time": stairs_time,
        "ranked": ranked,
    }


def make_handler(
    store: LiftStore,
    broker: EventBroker,
    report_limiter: RateLimiter | None = None,
    config_limiter: RateLimiter | None = None,
) -> type[BaseHTTPRequestHandler]:
    """Create a request handler bound to the given store, broker, and rate limiters."""
    limiter = report_limiter or RateLimiter(RATE_LIMIT_SECONDS)
    cfg_limiter = config_limiter or RateLimiter(RATE_LIMIT_SECONDS)

    class LiftTrackerHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; "
                "style-src 'self' https://fonts.googleapis.com; "
                "font-src 'self' https://fonts.gstatic.com; "
                "script-src 'self'; "
                "connect-src 'self'; "
                "frame-ancestors 'none';",
            )

        def _client_key(self) -> str:
            forwarded = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            ip = forwarded or self.client_address[0]
            return f"ip:{ip}"

        def _send_json(
            self,
            status: int,
            data: Any,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length_str = self.headers.get("Content-Length", "0")
            try:
                length = int(length_str)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header.") from exc
            if length <= 0 or length > MAX_BODY_BYTES:
                raise ValueError("Request body is empty or too large.")
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("Invalid JSON payload.") from exc
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object.")
            return parsed

        def _serve_static(self, rel_path: str) -> None:
            safe_rel = rel_path.lstrip("/") or "index.html"
            target = (STATIC_DIR / safe_rel).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            mime, _ = mimetypes.guess_type(str(target))
            content = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(content)

        def _handle_sse(self, block: str) -> None:
            sub = broker.subscribe(block)
            if sub is None:
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "Too many live listeners connected right now."},
                )
                return

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self._send_security_headers()
            self.end_headers()

            try:
                initial = f"event: state\ndata: {json.dumps(store.get_state(block=block))}\n\n"
                self.wfile.write(initial.encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        msg = sub.get(timeout=15)
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                broker.unsubscribe(sub)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            raw_block = qs.get("block", [""])[0]
            block = sanitize_text(raw_block, 24) if raw_block else store.get_default_block()

            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {"status": "ok", "time": time.time()})
                return
            if path == "/api/state":
                state = store.get_state(block=block)
                state["my_cooldown_remaining"] = limiter.remaining(self._client_key())
                self._send_json(HTTPStatus.OK, state)
                return
            if path == "/api/events":
                self._handle_sse(block)
                return
            if path == "/":
                self._serve_static("index.html")
                return
            if path.startswith("/static/"):
                self._serve_static(path[len("/static/"):])
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            query_block = qs.get("block", [""])[0]

            if path.startswith("/api/lifts/") and path.endswith("/report"):
                parts = path.strip("/").split("/")
                if len(parts) != 4:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                    return

                try:
                    lift_id = int(parts[2])
                    payload = self._read_json_body()
                    floor = sanitize_text(payload.get("floor", ""), 8)
                    direction = sanitize_text(payload.get("direction", ""), 20).lower()
                    crowd = sanitize_text(payload.get("crowd", ""), 20).lower()
                    note = str(payload.get("note", ""))
                    req_block = sanitize_text(payload.get("block") or query_block, 24) or None

                    # Validate inputs before consuming rate-limit slot
                    floors = store.get_floors()
                    if floor not in floors:
                        raise ValueError(f"Invalid floor '{floor}'. Expected one of {floors}.")
                    if direction not in VALID_DIRECTIONS:
                        raise ValueError(
                            f"Invalid direction '{direction}'. Expected one of {sorted(VALID_DIRECTIONS)}."
                        )
                    if crowd not in VALID_CROWD_LEVELS:
                        raise ValueError(
                            f"Invalid crowd level '{crowd}'. Expected one of {sorted(VALID_CROWD_LEVELS)}."
                        )

                    wait_sec = limiter.check_and_consume(self._client_key())
                    if wait_sec > 0:
                        self._send_json(
                            HTTPStatus.TOO_MANY_REQUESTS,
                            {
                                "error": f"Please wait {int(wait_sec + 0.99)}s before sending another update.",
                                "retry_after": wait_sec,
                            },
                            extra_headers={"Retry-After": str(int(wait_sec + 0.99))},
                        )
                        return

                    state = store.update_lift(
                        lift_id=lift_id,
                        floor=floor,
                        direction=direction,
                        crowd=crowd,
                        note=note,
                        block=req_block,
                    )
                except KeyError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return

                broker.publish("state", state, block=state["building_name"])
                state["my_cooldown_remaining"] = RATE_LIMIT_SECONDS
                self._send_json(HTTPStatus.OK, state)
                return

            if path == "/api/config":
                wait_sec = cfg_limiter.check_and_consume(self._client_key())
                if wait_sec > 0:
                    self._send_json(
                        HTTPStatus.TOO_MANY_REQUESTS,
                        {
                            "error": f"Please wait {int(wait_sec + 0.99)}s before updating settings again.",
                            "retry_after": wait_sec,
                        },
                        extra_headers={"Retry-After": str(int(wait_sec + 0.99))},
                    )
                    return

                try:
                    payload = self._read_json_body()
                    state = store.update_config(
                        building_name=payload.get("building_name"),
                        floors=payload.get("floors"),
                        lift_names=payload.get("lift_names"),
                        lift_wings=payload.get("lift_wings"),
                    )
                except (ValueError, TypeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                broker.publish("state", state, block=state["building_name"])
                self._send_json(HTTPStatus.OK, state)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    return LiftTrackerHandler


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that suppresses benign client-disconnect tracebacks."""

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = __import__("sys").exc_info()
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def run_server(host: str = "0.0.0.0", port: int = 8000, db_path: Path | str = DEFAULT_DB_PATH) -> None:
    store = LiftStore(db_path=db_path)
    broker = EventBroker()
    handler = make_handler(store, broker)
    server = QuietThreadingHTTPServer((host, port), handler)
    print(f"Lift Tracker running at http://localhost:{port} (listening on {host}:{port})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Lift Tracker...")
    finally:
        server.server_close()


if __name__ == "__main__":
    env_port = int(os.environ.get("PORT", "8000"))
    env_host = os.environ.get("HOST", "0.0.0.0")
    run_server(host=env_host, port=env_port)
