# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp[cli]>=1.10,<2", "httpx", "tzdata"]
# ///
"""
Intervals.icu MCP server for Claude.

Read tools return compact summaries, so Claude can analyse training history,
fitness/fatigue, power curves and wellness without flooding its context.
Write tools can create, edit and delete *planned workouts* only.

Env vars:
  INTERVALS_API_KEY     your API key (Intervals.icu > Settings > Developer Settings)
  INTERVALS_ATHLETE_ID  e.g. i12345 (visible in the URL when logged in)
  TIMEZONE              e.g. Europe/Brussels, used for "today" (default: system timezone)

Running on a server (HTTP instead of stdio):
  MCP_TRANSPORT=http    serve over Streamable HTTP at /mcp
  MCP_AUTH_TOKEN        required in HTTP mode; clients must send it as a bearer token
  HOST, PORT            default 0.0.0.0 and 8000
"""

from __future__ import annotations

import hmac
import os
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse

API_BASE = "https://intervals.icu/api/v1"
API_KEY = os.environ.get("INTERVALS_API_KEY", "")
ATHLETE_ID = os.environ.get("INTERVALS_ATHLETE_ID", "0")  # "0" = the key's own athlete
TIMEZONE = os.environ.get("TIMEZONE")

TRANSPORT = os.environ.get("MCP_TRANSPORT", "stdio").lower()
AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN", "")
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)

mcp = FastMCP(
    "Intervals.icu",
    instructions=(
        "Access to the user's Intervals.icu training data. "
        "Start broad (weekly_summary, fitness_trend, wellness, power_curve) before "
        "zooming in with list_activities and activity_detail. Dates are YYYY-MM-DD. "
        "CTL = fitness (42-day load), ATL = fatigue (7-day load), TSB/form = CTL - ATL. "
        "Load is Intervals.icu training load (TSS-like). "
        "Before calling create_workout, update_workout or delete_workout, show the "
        "user exactly what will change and get their OK in the chat. "
        "Use planned_workouts to find event ids."
    ),
    host=HOST,
    port=PORT,
    stateless_http=True,
    json_response=True,
)


# ---------------------------------------------------------------- helpers

async def _request(method: str, path: str, params: dict | None = None,
                   json: Any = None) -> Any:
    if not API_KEY:
        raise RuntimeError("INTERVALS_API_KEY is not set.")
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.request(
            method,
            f"{API_BASE}{path}",
            params=params,
            json=json,
            auth=("API_KEY", API_KEY),
        )
    if r.status_code >= 400:
        raise RuntimeError(f"Intervals.icu API {r.status_code}: {r.text[:300]}")
    return r.json() if r.content else None


async def _get(path: str, params: dict | None = None) -> Any:
    return await _request("GET", path, params)


def _today() -> date:
    return datetime.now(ZoneInfo(TIMEZONE)).date() if TIMEZONE else date.today()


def _range(start: str | None, end: str | None, default_days: int) -> tuple[str, str]:
    end_d = date.fromisoformat(end) if end else _today()
    start_d = date.fromisoformat(start) if start else end_d - timedelta(days=default_days)
    return start_d.isoformat(), end_d.isoformat()


def _pick(d: dict, fields: dict[str, str]) -> dict:
    """Keep only selected fields (renamed), drop empty values."""
    out = {}
    for src, dst in fields.items():
        v = d.get(src)
        if v not in (None, "", [], {}):
            out[dst] = round(v, 2) if isinstance(v, float) else v
    return out


def _hours(seconds: float | None) -> float | None:
    return round(seconds / 3600, 2) if seconds else None


def _km(meters: float | None) -> float | None:
    return round(meters / 1000, 1) if meters else None


def _zone_secs(raw: Any) -> list[float]:
    """Zone times come either as [secs, secs, ...] or as
    [{"id": "Z1", "secs": ...}, ...]. Normalise to a list of seconds per zone
    (power: Z1..Z7, sweet spot entry dropped)."""
    if not raw:
        return []
    if isinstance(raw[0], dict):
        return [z.get("secs") or 0 for z in raw
                if str(z.get("id", "")).upper().startswith("Z")]
    return [s or 0 for s in raw]


ACTIVITY_FIELDS = {
    "id": "id",
    "start_date_local": "start",
    "type": "type",
    "name": "name",
    "icu_training_load": "load",
    "icu_intensity": "intensity_pct",
    "icu_average_watts": "avg_power",
    "icu_weighted_avg_watts": "norm_power",
    "icu_ftp": "ftp_at_time",
    "average_heartrate": "avg_hr",
    "max_heartrate": "max_hr",
    "average_cadence": "avg_cadence",
    "total_elevation_gain": "elev_gain_m",
    "icu_efficiency_factor": "efficiency_factor",
    "decoupling": "hr_decoupling_pct",
    "calories": "kcal",
    "perceived_exertion": "rpe",
    "feel": "feel",
}


def _activity_summary(a: dict) -> dict:
    s = _pick(a, ACTIVITY_FIELDS)
    s["moving_h"] = _hours(a.get("moving_time"))
    s["distance_km"] = _km(a.get("distance"))
    return {k: v for k, v in s.items() if v is not None}


def _zone_block(totals: list[float]) -> dict | None:
    total = sum(totals)
    if not total:
        return None
    return {f"Z{i + 1}": {"h": round(s / 3600, 1), "pct": round(100 * s / total)}
            for i, s in enumerate(totals)}


# ------------------------------------------------------------- read tools

@mcp.tool(annotations=READ)
async def athlete_profile() -> dict:
    """Athlete settings per sport: FTP, LTHR, max HR, threshold pace and zones.
    Call this first when giving zone-based advice or planning workouts."""
    a = await _get(f"/athlete/{ATHLETE_ID}")
    sports = []
    for s in a.get("sportSettings", []) or []:
        sports.append(_pick(s, {
            "types": "types",
            "ftp": "ftp",
            "indoor_ftp": "indoor_ftp",
            "w_prime": "w_prime",
            "lthr": "lthr",
            "max_hr": "max_hr",
            "threshold_pace": "threshold_pace_m_per_s",
            "power_zones": "power_zones_pct_ftp",
            "hr_zones": "hr_zones_bpm",
        }))
    return {
        **_pick(a, {"name": "name", "sex": "sex", "icu_weight": "weight_kg",
                    "icu_resting_hr": "resting_hr", "timezone": "timezone"}),
        "sports": sports,
    }


@mcp.tool(annotations=READ)
async def weekly_summary(start: str | None = None, end: str | None = None) -> list[dict]:
    """Training per ISO week (default: last 12 weeks): hours, km, load, sessions,
    per-sport breakdown, and time in power zones and HR zones (hours and % of
    zoned time). Best starting point for consistency, progression, ramp rate
    and intensity distribution (polarised vs. threshold-heavy)."""
    start, end = _range(start, end, 84)
    acts = await _get(f"/athlete/{ATHLETE_ID}/activities", {"oldest": start, "newest": end})
    weeks: dict[str, dict] = defaultdict(lambda: {
        "sessions": 0, "hours": 0.0, "km": 0.0, "load": 0.0,
        "by_type": defaultdict(lambda: {"sessions": 0, "hours": 0.0, "load": 0.0}),
        "pz": [0.0] * 7, "hz": [0.0] * 7,
    })
    for a in acts:
        d = date.fromisoformat(a["start_date_local"][:10])
        y, w, _ = d.isocalendar()
        wk = weeks[f"{y}-W{w:02d}"]
        h = (a.get("moving_time") or 0) / 3600
        load = a.get("icu_training_load") or 0
        wk["sessions"] += 1
        wk["hours"] += h
        wk["km"] += (a.get("distance") or 0) / 1000
        wk["load"] += load
        t = wk["by_type"][a.get("type", "Other")]
        t["sessions"] += 1
        t["hours"] += h
        t["load"] += load
        for key, raw in (("pz", a.get("icu_zone_times")), ("hz", a.get("icu_hr_zone_times"))):
            for i, s in enumerate(_zone_secs(raw)[:7]):
                wk[key][i] += s
    out = []
    for key in sorted(weeks):
        wk = weeks[key]
        row = {
            "week": key,
            "sessions": wk["sessions"],
            "hours": round(wk["hours"], 1),
            "km": round(wk["km"], 1),
            "load": round(wk["load"]),
            "by_type": {k: {"sessions": v["sessions"], "hours": round(v["hours"], 1),
                            "load": round(v["load"])}
                        for k, v in wk["by_type"].items()},
        }
        if (pz := _zone_block(wk["pz"])):
            row["power_zones"] = pz
        if (hz := _zone_block(wk["hz"])):
            row["hr_zones"] = hz
        out.append(row)
    return out


@mcp.tool(annotations=READ)
async def list_activities(start: str | None = None, end: str | None = None,
                    sport_type: str | None = None, limit: int = 60) -> list[dict]:
    """Compact list of activities (default: last 28 days), newest first.
    Includes load, intensity, power, HR, efficiency factor and HR decoupling.
    sport_type filters e.g. 'Ride', 'VirtualRide', 'Run', 'Swim'."""
    start, end = _range(start, end, 28)
    acts = await _get(f"/athlete/{ATHLETE_ID}/activities", {"oldest": start, "newest": end})
    if sport_type:
        acts = [a for a in acts if (a.get("type") or "").lower() == sport_type.lower()]
    acts.sort(key=lambda a: a.get("start_date_local", ""), reverse=True)
    return [_activity_summary(a) for a in acts[:limit]]


@mcp.tool(annotations=READ)
async def activity_detail(activity_id: str) -> dict:
    """One activity in depth: summary metrics plus its intervals/laps
    (duration, power, HR, cadence per interval). Use to judge how a
    specific workout went."""
    a = await _get(f"/activity/{activity_id}")
    summary = _activity_summary(a)
    summary.update(_pick(a, {
        "icu_variability_index": "variability_index",
        "icu_joules_above_ftp": "kj_above_ftp",
        "description": "notes",
    }))
    if (pz := _zone_secs(a.get("icu_zone_times"))):
        summary["power_zone_min"] = [round(s / 60) for s in pz[:7]]
    if (hz := _zone_secs(a.get("icu_hr_zone_times"))):
        summary["hr_zone_min"] = [round(s / 60) for s in hz[:7]]
    intervals = []
    try:
        iv = await _get(f"/activity/{activity_id}/intervals")
        for i in (iv.get("icu_intervals") or [])[:60]:
            row = _pick(i, {
                "type": "type", "label": "label", "zone": "zone",
                "average_watts": "avg_power", "weighted_average_watts": "norm_power",
                "intensity": "intensity_pct", "average_heartrate": "avg_hr",
                "max_heartrate": "max_hr", "average_cadence": "avg_cadence",
                "decoupling": "decoupling_pct",
            })
            row["duration_min"] = round((i.get("moving_time") or i.get("elapsed_time") or 0) / 60, 1)
            row["distance_km"] = _km(i.get("distance"))
            intervals.append({k: v for k, v in row.items() if v is not None})
    except RuntimeError:
        pass
    summary["intervals"] = intervals
    return summary


POWER_DURATIONS = {5: "5s", 15: "15s", 30: "30s", 60: "1min", 180: "3min",
                   300: "5min", 480: "8min", 600: "10min", 1200: "20min",
                   1800: "30min", 3600: "60min"}


@mcp.tool(annotations=READ)
async def power_curve(start: str | None = None, end: str | None = None,
                compare_start: str | None = None, compare_end: str | None = None,
                sport_type: str = "Ride") -> dict:
    """Best power (watts) for 5s..60min in a period (default: last 42 days),
    compared with an earlier period (default: the 42 days before that).
    The clearest signal of whether the user is actually getting fitter, and
    which energy systems improved. sport_type: 'Ride' or 'Run'."""
    start, end = _range(start, end, 42)
    if not compare_start or not compare_end:
        span = date.fromisoformat(end) - date.fromisoformat(start)
        c_end = date.fromisoformat(start) - timedelta(days=1)
        compare_end = c_end.isoformat()
        compare_start = (c_end - span).isoformat()
    periods = {"current": (start, end), "previous": (compare_start, compare_end)}
    curves = ",".join(f"r.{a}.{b}" for a, b in periods.values())
    resp = await _get(f"/athlete/{ATHLETE_ID}/power-curves",
                {"type": sport_type, "curves": curves})
    items = resp.get("list", []) if isinstance(resp, dict) else (resp or [])

    out: dict[str, Any] = {"sport": sport_type}
    for (label, (a, b)), curve in zip(periods.items(), items):
        best = dict(zip(curve.get("secs") or [], curve.get("values") or []))
        out[label] = {"period": f"{a} to {b}",
                      **{name: round(best[s]) for s, name in POWER_DURATIONS.items()
                         if best.get(s)}}
    if "current" in out and "previous" in out:
        out["change_pct"] = {
            name: round(100 * (out["current"][name] / out["previous"][name] - 1), 1)
            for name in POWER_DURATIONS.values()
            if out["current"].get(name) and out["previous"].get(name)
        }
    return out


@mcp.tool(annotations=READ)
async def fitness_trend(start: str | None = None, end: str | None = None,
                  every_n_days: int = 1) -> list[dict]:
    """Daily fitness (CTL), fatigue (ATL), form (TSB = CTL - ATL) and ramp rate
    (default: last 90 days). Set every_n_days=7 for a weekly view over long
    periods."""
    start, end = _range(start, end, 90)
    rows = await _get(f"/athlete/{ATHLETE_ID}/wellness", {"oldest": start, "newest": end})
    out = []
    for r in rows[::max(1, every_n_days)]:
        ctl, atl = r.get("ctl"), r.get("atl")
        row = {"date": r.get("id"), "ctl": round(ctl, 1) if ctl is not None else None,
               "atl": round(atl, 1) if atl is not None else None}
        if ctl is not None and atl is not None:
            row["tsb"] = round(ctl - atl, 1)
        if r.get("rampRate") is not None:
            row["ramp_rate"] = round(r["rampRate"], 1)
        out.append({k: v for k, v in row.items() if v is not None})
    return out


@mcp.tool(annotations=READ)
async def wellness(start: str | None = None, end: str | None = None) -> list[dict]:
    """Daily wellness entries (default: last 28 days): resting HR, HRV, sleep,
    weight and subjective scores (fatigue, soreness, stress, mood, motivation,
    readiness). Only days with data are returned."""
    start, end = _range(start, end, 28)
    rows = await _get(f"/athlete/{ATHLETE_ID}/wellness", {"oldest": start, "newest": end})
    out = []
    for r in rows:
        row = _pick(r, {
            "restingHR": "resting_hr", "hrv": "hrv_rmssd", "hrvSDNN": "hrv_sdnn",
            "sleepScore": "sleep_score", "sleepQuality": "sleep_quality",
            "avgSleepingHR": "sleeping_hr", "weight": "weight_kg",
            "fatigue": "fatigue", "soreness": "soreness", "stress": "stress",
            "mood": "mood", "motivation": "motivation", "readiness": "readiness",
            "spO2": "spo2", "steps": "steps", "comments": "comments",
        })
        if r.get("sleepSecs"):
            row["sleep_h"] = _hours(r["sleepSecs"])
        if row:
            out.append({"date": r.get("id"), **row})
    return out


def _event_summary(e: dict) -> dict:
    row = _pick(e, {
        "id": "id", "start_date_local": "date", "category": "category",
        "type": "type", "name": "name", "icu_training_load": "planned_load",
        "description": "description",
    })
    if e.get("moving_time"):
        row["planned_h"] = _hours(e["moving_time"])
    return row


@mcp.tool(annotations=READ)
async def planned_workouts(start: str | None = None, end: str | None = None) -> list[dict]:
    """Events on the Intervals.icu calendar (default: today + 14 days):
    planned workouts, races, notes, each with its id (needed for
    update_workout / delete_workout)."""
    today = _today()
    start = start or today.isoformat()
    end = end or (today + timedelta(days=14)).isoformat()
    events = await _get(f"/athlete/{ATHLETE_ID}/events", {"oldest": start, "newest": end})
    return [_event_summary(e) for e in events]


# ------------------------------------------------------------ write tools

WORKOUT_SYNTAX = """
Workout description syntax (Intervals.icu parses it into a structured workout
that syncs to Garmin/Wahoo/Zwift). One step per line starting with '-':
  Warmup
  - 15m ramp 50-75%
  Main set 4x
  - 8m 95-100% 90rpm
  - 4m 55%
  Cooldown
  - 10m 55%
Durations: 30s, 10m, 1h, 1h30m. Targets: % of FTP (95%), range (88-94%),
watts (250w), zones (Z2), heart rate (75% HR, Z2 HR), pace for runs (Z2 Pace).
'Nx' on a header line repeats the steps below it. Text before a step is a cue.
"""


async def _require_workout(event_id: str) -> dict:
    e = await _get(f"/athlete/{ATHLETE_ID}/events/{event_id}")
    if (e or {}).get("category") != "WORKOUT":
        raise RuntimeError(
            f"Event {event_id} is a {e.get('category')!r}, not a planned workout. "
            "Only planned workouts can be changed with this connector.")
    return e


CREATE_WORKOUT_DOC = """Add a planned workout to the Intervals.icu calendar on `day` (YYYY-MM-DD).
    sport_type: Ride, VirtualRide, Run, Swim, WeightTraining, ...
    Returns the created event, including the training load and duration that
    Intervals.icu calculated, so you can check it parsed as intended.
    """ + WORKOUT_SYNTAX


@mcp.tool(description=CREATE_WORKOUT_DOC,
          annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                      openWorldHint=True))
async def create_workout(day: str, name: str, description: str,
                   sport_type: str = "Ride") -> dict:
    date.fromisoformat(day)  # validate
    e = await _request("POST", f"/athlete/{ATHLETE_ID}/events", json={
        "category": "WORKOUT",
        "start_date_local": f"{day}T00:00:00",
        "type": sport_type,
        "name": name,
        "description": description,
    })
    return _event_summary(e)


UPDATE_WORKOUT_DOC = """Change a planned workout: move it to another day, rename it, or replace
    its structure (description). Only the fields you pass are changed.
    Only works on planned workouts, not races or notes.
    """ + WORKOUT_SYNTAX


@mcp.tool(description=UPDATE_WORKOUT_DOC,
          annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                                      idempotentHint=True, openWorldHint=True))
async def update_workout(event_id: str, day: str | None = None, name: str | None = None,
                   description: str | None = None,
                   sport_type: str | None = None) -> dict:
    await _require_workout(event_id)
    body: dict[str, Any] = {}
    if day:
        date.fromisoformat(day)
        body["start_date_local"] = f"{day}T00:00:00"
    if name:
        body["name"] = name
    if description:
        body["description"] = description
    if sport_type:
        body["type"] = sport_type
    if not body:
        raise RuntimeError("Nothing to change.")
    e = await _request("PUT", f"/athlete/{ATHLETE_ID}/events/{event_id}", json=body)
    return _event_summary(e)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                                      idempotentHint=True, openWorldHint=True))
async def delete_workout(event_id: str) -> dict:
    """Remove a planned workout from the calendar. Only works on planned
    workouts (not races, notes or completed activities)."""
    e = await _require_workout(event_id)
    await _request("DELETE", f"/athlete/{ATHLETE_ID}/events/{event_id}")
    return {"deleted": _event_summary(e)}


# ------------------------------------------------------------ HTTP server

@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


class BearerTokenAuth:
    """Only lets requests through that carry the token, either as
    `Authorization: Bearer <token>` or as `?token=<token>` for clients that
    can only be given a URL. /health stays open for the hosting platform."""

    def __init__(self, app, token: str):
        self.app = app
        self.token = token.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] == "/health":
            return await self.app(scope, receive, send)
        headers = dict(scope["headers"])
        supplied = headers.get(b"authorization", b"").removeprefix(b"Bearer ").strip()
        if not supplied:
            query = parse_qs(scope.get("query_string", b"").decode())
            supplied = (query.get("token") or [""])[0].encode()
        if not hmac.compare_digest(supplied, self.token):
            response = JSONResponse({"error": "unauthorized"}, status_code=401,
                                    headers={"WWW-Authenticate": "Bearer"})
            return await response(scope, receive, send)
        return await self.app(scope, receive, send)


def http_app():
    if not AUTH_TOKEN:
        raise SystemExit("MCP_AUTH_TOKEN must be set when running over HTTP.")
    return BearerTokenAuth(mcp.streamable_http_app(), AUTH_TOKEN)


def main() -> None:
    if TRANSPORT == "stdio":
        mcp.run()
    elif TRANSPORT == "http":
        import uvicorn

        # No access log: it would print the URL, including a ?token= if one is used.
        uvicorn.run(http_app(), host=HOST, port=PORT, access_log=False,
                    proxy_headers=True, forwarded_allow_ips="*")
    else:
        raise SystemExit(f"Unknown MCP_TRANSPORT {TRANSPORT!r}, use 'stdio' or 'http'.")


if __name__ == "__main__":
    main()
