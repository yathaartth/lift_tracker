# Lift Tracker

A lightweight, crowdsourced real-time lift tracker web app built for hostel blocks (`HB 1`–`HB 6`, defaulting to `HB 4`) with 4 lifts per block across **C Wing** and **D Wing** (**Nitte End Lift** & **Marina End Lift**) and **Ground (`G`) + Floors 1–12**.

## Features

- **Real-Time Live Updates (SSE)**: Instant updates across all connected browsers via Server-Sent Events (`/api/events`), backed by SQLite persistence (`lift_tracker.db`).
- **One-Tap Ground / Room Recommendation**:
  - Choose **Ground** (entering the hostel, going up) or **Room** (leaving your saved floor, going down) to see the best recommended lift across all 4 lifts in your chosen block.
  - Takes floor distance, lift direction (`Going Up`, `Going Down`, `Idle`, `Lift Unavailable`), `Near Entrance` preference at Ground, cross-wing walking penalty, room end proximity (`Nitte End` / `Marina End`), and report freshness into account.
  - Positions expire for recommendations after 2 minutes. Unreported lifts show **No reports yet**. Outage reports stay visible and ask for reconfirmation after 30 minutes.
- **Per-Hostel-Block State**: Each hostel block (`HB 1`–`HB 6`) tracks its own 4 lifts independently (`<Block> C Wing Nitte End Lift`, `<Block> C Wing Marina End Lift`, `<Block> D Wing Nitte End Lift`, `<Block> D Wing Marina End Lift`).
- **One-Time Browser Settings**: Save your **Hostel Block**, **Wing** (`C Wing` / `D Wing`), **Floor** (`G`–`12`), and **Near End** (`Nitte End` / `Marina End`) permanently in `localStorage`.
- **Two-Mode Theme**: Light mode and dark mode toggle persisted in `localStorage`.
- **Safety & Rate Limiting**:
  - Enforces **1 lift update per 10 seconds per user** (HTTP `429` with `Retry-After` on the server + live countdown in the UI).
  - Input sanitization, request size limits, SSE connection caps, and security response headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Content-Security-Policy`).

## Project Structure

- `server.py` — Zero-dependency Python 3.11 HTTP server, SQLite store, SSE broker, rate limiter, and recommendation scoring.
- `static/index.html`, `static/styles.css`, `static/app.js` — Responsive web dashboard UI.
- `test_server.py` — Unit and HTTP integration tests.

## Running Locally

Requires **Python 3.11+** (no external `pip` packages needed):

```bash
python server.py
```

Open in your browser:
- PC: `http://localhost:8000`
- Mobile (same Wi-Fi): `http://<your-local-ip>:8000`

## Running Tests

```bash
python -m unittest test_server.py -v
node --test test_client.cjs
```
