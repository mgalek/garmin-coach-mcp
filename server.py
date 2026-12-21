"""Garmin coach: a private, read-only MCP server over Garmin's Personal API.

Runs on Google Cloud Run. Claude connects to /mcp and signs in with Google;
only OWNER_EMAIL is let through.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import logging
import os
from collections import defaultdict
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from garmin import GarminClient, GarminError
from sleep_android import SleepAsAndroid, SleepSourceError, merge_sessions

log = logging.getLogger("garmin-mcp")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))

CLAUDE_CALLBACKS = [
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
]

SAA_ENABLED = os.environ.get("SLEEP_AS_ANDROID", "on").strip().lower() not in ("off", "false", "0", "no")
MERGE_GAP_MIN = int(os.environ.get("SLEEP_MERGE_GAP_MIN", "60"))
WINDOW_WARN_MIN = int(os.environ.get("SLEEP_WINDOW_WARN_MIN", "60"))
PREFER_SAA = os.environ.get("PREFER_SLEEP_AS_ANDROID", "false").strip().lower() in ("true", "1", "yes", "on")

INSTRUCTIONS = """\
Read-only access to the owner's own Garmin Connect data, via Garmin's official Personal API.
- Dates are YYYY-MM-DD in the owner's Garmin time zone. "Today" means today there.
- Distances, paces and weights come back in the owner's Garmin units; each response says which.
- Garmin's Training Readiness, Training Status and Endurance Score are not available through this API.
  get_training_load and get_recovery_snapshot compute stand-ins from raw data; say so when you use them.
- Activity history can go back many years; prefer narrow date ranges and paginate rather than pulling everything.
"""
if SAA_ENABLED:
    INSTRUCTIONS += ("- Sleep as Android data (from a Drive backup the owner shares with this server) is available via "
                     "get_sleep_as_android; compare_sleep lines it up with Garmin night by night. get_combined_sleep merges "
                     "them: Sleep as Android's sleep window and stages, with Garmin's HRV and heart rate. Say which "
                     "source each sleep number comes from.\n")
if PREFER_SAA:
    INSTRUCTIONS += ("- The owner trusts Sleep as Android over Garmin for sleep timing and stages, and Garmin for overnight "
                     "HRV and heart rate. For sleep questions, use get_combined_sleep first; treat Garmin's own sleep "
                     "window and stages as indicative.\n")

# ---------------------------------------------------------------------------
# Sign-in: Google OAuth, owner only
# ---------------------------------------------------------------------------


def is_owner(claims: dict, owner: str) -> bool:
    """True only for a verified Google account whose email matches OWNER_EMAIL."""
    email = str(claims.get("email") or "").strip().lower()
    verified = claims.get("email_verified") in (True, "true", "True")
    return bool(owner) and verified and email == owner.strip().lower()


def _build_auth():
    if os.environ.get("DEV_NO_AUTH") == "1":
        if os.environ.get("K_SERVICE"):
            raise RuntimeError("DEV_NO_AUTH is for local testing only and is refused on Cloud Run.")
        log.warning("Running WITHOUT sign-in (DEV_NO_AUTH=1). Local testing only.")
        return None

    from cryptography.fernet import Fernet
    from fastmcp.server.auth.providers.google import GoogleProvider
    from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

    owner = os.environ["OWNER_EMAIL"].strip().lower()
    signing_key = os.environ["JWT_SIGNING_KEY"]
    storage_key = base64.urlsafe_b64encode(hashlib.sha256(b"oauth-storage:" + signing_key.encode()).digest())

    if os.environ.get("OAUTH_STORE", "firestore") == "memory":
        from key_value.aio.stores.memory import MemoryStore

        backing = MemoryStore()
    else:
        from key_value.aio.stores.firestore.store import (
            FirestoreStore,
            FirestoreV1CollectionSanitizationStrategy,
            FirestoreV1KeySanitizationStrategy,
        )

        # Claude's client ID is a URL; Firestore document IDs can't contain "/", so sanitize keys.
        backing = FirestoreStore(
            project=os.environ.get("GOOGLE_CLOUD_PROJECT"),
            default_collection="garmin-mcp-oauth",
            key_sanitization_strategy=FirestoreV1KeySanitizationStrategy(),
            collection_sanitization_strategy=FirestoreV1CollectionSanitizationStrategy(),
        )
    store = FernetEncryptionWrapper(key_value=backing, fernet=Fernet(storage_key), raise_on_decryption_error=False)

    provider = GoogleProvider(
        client_id=os.environ["GOOGLE_CLIENT_ID"],
        client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
        base_url=os.environ["BASE_URL"].rstrip("/"),
        required_scopes=["openid", "email"],
        jwt_signing_key=signing_key,
        client_storage=store,
        allowed_client_redirect_uris=CLAUDE_CALLBACKS,
        cache_ttl_seconds=300,
        extra_authorize_params={"access_type": "offline", "prompt": "consent select_account"},
    )

    # Every request is checked against Google; reject any account but the owner's.
    verifier = provider._token_validator
    google_verify = verifier.verify_token

    async def owner_only(token: str):
        result = await google_verify(token)
        if result is None:
            return None
        if is_owner(result.claims or {}, owner):
            return result
        log.warning("Rejected sign-in from a non-owner Google account")
        return None

    verifier.verify_token = owner_only
    return provider


mcp = FastMCP("Garmin coach", instructions=INSTRUCTIONS, auth=_build_auth())

# ---------------------------------------------------------------------------
# Garmin access and shared helpers
# ---------------------------------------------------------------------------

_client: GarminClient | None = None
_settings: dict[str, Any] | None = None


def garmin() -> GarminClient:
    global _client
    if _client is None:
        _client = GarminClient(os.environ.get("GARMIN_PERSONAL_API_KEY", ""))
    return _client


async def call(path: str, params: dict[str, Any] | None = None) -> Any:
    try:
        return await garmin().get(path, params)
    except GarminError as e:
        raise ToolError(str(e)) from e


async def settings() -> dict[str, Any]:
    global _settings
    if _settings is None:
        _settings = await call("/userprofile-service/userprofile/settings") or {}
    return _settings


async def tz() -> ZoneInfo:
    name = (await settings()).get("timeZone") or os.environ.get("DEFAULT_TZ", "UTC")
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("UTC")


async def imperial() -> bool:
    return "statute" in str((await settings()).get("measurementSystem", "")).lower()


async def today() -> dt.date:
    return dt.datetime.now(await tz()).date()


def parse_date(value: str | None, fallback: dt.date) -> dt.date:
    if not value:
        return fallback
    try:
        return dt.date.fromisoformat(value.strip())
    except ValueError as e:
        raise ToolError(f"Dates must look like 2026-12-01 (got {value!r})") from e


async def date_range(start: str | None, end: str | None, default_days: int, max_days: int) -> tuple[dt.date, dt.date]:
    e = parse_date(end, await today())
    s = parse_date(start, e - dt.timedelta(days=default_days - 1))
    if s > e:
        raise ToolError("start_date is after end_date")
    if (e - s).days + 1 > max_days:
        raise ToolError(f"That range is over {max_days} days. Split it into smaller calls.")
    return s, e


def rnd(v: Any, places: int = 2) -> Any:
    return round(v, places) if isinstance(v, float) else v


NOISE = ("GMT", "Gmt", "PK", "Pk", "UUID", "Uuid", "uuid", "userProfile", "Descriptor", "privacy", "version",
         "Version", "Timestamp", "TimeStamp", "createTime", "beginTimestamp")


def flat(d: Any, depth: int = 1, prefix: str = "") -> dict[str, Any]:
    """Keep scalar fields (and scalars one level down), drop lists, IDs and GMT timestamps."""
    out: dict[str, Any] = {}
    if not isinstance(d, dict):
        return out
    for k, v in d.items():
        if any(n in k for n in NOISE):
            continue
        key = f"{prefix}{k}"
        if isinstance(v, bool) or isinstance(v, (int, float, str)):
            if v != "":
                out[key] = rnd(v)
        elif isinstance(v, dict) and depth > 0:
            out.update(flat(v, depth - 1, key + "_"))
    return out


def hms(seconds: Any) -> str | None:
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return None
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def local_clock(ms: Any) -> str | None:
    """Garmin '...Local' timestamps are epoch ms already shifted to local time."""
    if not isinstance(ms, (int, float)) or ms <= 0:
        return None
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%d %H:%M")


def dist(meters: Any, imp: bool) -> tuple[str, float] | None:
    if not isinstance(meters, (int, float)) or meters <= 0:
        return None
    return ("distance_mi", round(meters / 1609.344, 2)) if imp else ("distance_km", round(meters / 1000, 2))


def pace_or_speed(speed_mps: Any, type_key: str, imp: bool) -> tuple[str, Any] | None:
    if not isinstance(speed_mps, (int, float)) or speed_mps <= 0:
        return None
    on_foot = any(t in (type_key or "") for t in ("run", "walk", "hik", "trail"))
    unit_m = 1609.344 if imp else 1000.0
    if on_foot:
        return ("pace_per_mi" if imp else "pace_per_km", hms(unit_m / speed_mps))
    return ("speed_mph" if imp else "speed_kmh", round(speed_mps * 3600 / unit_m, 1))


def elev(meters: Any, imp: bool) -> tuple[str, float] | None:
    if not isinstance(meters, (int, float)):
        return None
    return ("elevation_gain_ft", round(meters * 3.28084)) if imp else ("elevation_gain_m", round(meters))


def mass(grams: Any, imp: bool) -> Any:
    if not isinstance(grams, (int, float)):
        return grams
    kg = grams / 1000 if grams > 1000 else grams
    return round(kg * 2.20462, 1) if imp else round(kg, 1)


def put(out: dict, pair: tuple[str, Any] | None) -> None:
    if pair and pair[1] is not None:
        out[pair[0]] = pair[1]


def activity_row(a: dict, imp: bool) -> dict:
    type_key = ((a.get("activityType") or a.get("activityTypeDTO") or {}).get("typeKey")) or ""
    row: dict[str, Any] = {
        "id": a.get("activityId"),
        "start": str(a.get("startTimeLocal") or "")[:16],
        "name": a.get("activityName"),
        "type": type_key,
        "duration": hms(a.get("duration")),
        "moving_time": hms(a.get("movingDuration")),
    }
    put(row, dist(a.get("distance"), imp))
    put(row, pace_or_speed(a.get("averageSpeed"), type_key, imp))
    put(row, elev(a.get("elevationGain"), imp))
    for src, name in [
        ("averageHR", "avg_hr"), ("maxHR", "max_hr"), ("calories", "calories"),
        ("averageRunningCadenceInStepsPerMinute", "avg_cadence_spm"), ("avgPower", "avg_power_w"),
        ("normPower", "norm_power_w"), ("aerobicTrainingEffect", "aerobic_te"),
        ("anaerobicTrainingEffect", "anaerobic_te"), ("trainingEffectLabel", "te_label"),
        ("activityTrainingLoad", "training_load"), ("vO2MaxValue", "vo2max"),
        ("differenceBodyBattery", "body_battery_change"),
    ]:
        v = a.get(src)
        if v is not None:
            row[name] = rnd(v, 1)
    zones = [a.get(f"hrTimeInZone_{i}") for i in range(1, 6)]
    if any(isinstance(z, (int, float)) for z in zones):
        row["hr_zone_minutes"] = [round((z or 0) / 60, 1) for z in zones]
    return {k: v for k, v in row.items() if v not in (None, "")}


READ_ONLY = {"readOnlyHint": True, "openWorldHint": False}
DateArg = Annotated[str | None, Field(description="YYYY-MM-DD. Optional.")]

# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
async def get_profile() -> dict:
    """The owner's Garmin settings (units, time zone, training days) and heart-rate zones by sport,
    including lactate threshold, max and resting heart rate used for the zones."""
    s = await settings()
    keep = ("measurementSystem", "timeZone", "firstDayOfWeek", "availableTrainingDays",
            "preferredLongTrainingDays", "heartRateFormat", "powerFormat")
    profile = {k: s.get(k) for k in keep if s.get(k) not in (None, "", [])}
    zones_raw = await call("/biometric-service/heartRateZones/v2") or []
    zones = [flat(z, 0) for z in (zones_raw if isinstance(zones_raw, list) else [zones_raw])]
    return {"profile": profile, "heart_rate_zones": zones}


@mcp.tool(annotations=READ_ONLY)
async def list_activities(
    start_date: DateArg = None,
    end_date: DateArg = None,
    activity_type: Annotated[str | None, Field(description="Garmin type key, e.g. running, cycling, strength_training, trail_running.")] = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    offset: Annotated[int, Field(ge=0)] = 0,
) -> dict:
    """Workouts, newest first, condensed: distance, pace or speed, heart rate, cadence, power,
    Garmin training effect and training load, minutes in each HR zone, Body Battery impact.
    Without dates it returns the most recent ones. Use offset to page."""
    params: dict[str, Any] = {"start": offset, "limit": limit}
    if start_date:
        params["startDate"] = parse_date(start_date, await today()).isoformat()
    if end_date:
        params["endDate"] = parse_date(end_date, await today()).isoformat()
    if activity_type:
        params["activityType"] = activity_type
    items = await call("/activitylist-service/activities/search/activities", params) or []
    imp = await imperial()
    rows = [activity_row(a, imp) for a in items]
    return {
        "units": "imperial" if imp else "metric",
        "count": len(rows),
        "activities": rows,
        "next_offset": offset + len(rows) if len(rows) == limit else None,
    }


EDIT_TOLERANCE = 0.01  # summary vs watch-file distance difference that counts as an edited activity


def _read_fit(fit_bytes: bytes) -> tuple[list[dict], dict]:
    """Raw lap and session messages from the original watch (FIT) file."""
    from garmin_fit_sdk import Decoder, Stream

    messages, _errors = Decoder(Stream.from_byte_array(bytearray(fit_bytes))).read(
        convert_datetimes_to_dates=False
    )
    sessions = messages.get("session_mesgs") or [{}]
    return messages.get("lap_mesgs", [])[:60], sessions[0]


def _steps(lap: dict, on_foot: bool) -> int | None:
    """Steps in a lap: stride count x 2 when the watch logged it, otherwise cadence x time."""
    if not on_foot:
        return None
    strides = lap.get("total_strides") or lap.get("total_cycles")
    if isinstance(strides, (int, float)) and strides > 0:
        return round(strides * 2)
    cad, secs = lap.get("avg_cadence"), lap.get("total_timer_time")
    if isinstance(cad, (int, float)) and isinstance(secs, (int, float)) and cad > 0:
        return round((cad + (lap.get("avg_fractional_cadence") or 0)) * 2 * secs / 60)
    return None


def build_laps(raw_laps: list[dict], imp: bool, ratio: float | None = None) -> list[dict]:
    """Lap rows. With a correction ratio (edited distance / watch distance), distance, pace and stride are scaled
    and the watch's own values are kept beside them under watch_*."""
    laps = []
    for i, lap in enumerate(raw_laps, start=1):
        sport = str(lap.get("sport") or "")
        on_foot = "run" in sport or "walk" in sport
        kind = "run" if on_foot else sport
        secs = lap.get("total_timer_time")
        meters = lap.get("total_distance")
        speed = lap.get("enhanced_avg_speed") or lap.get("avg_speed")
        steps = _steps(lap, on_foot)
        row: dict[str, Any] = {"lap": i, "time": hms(secs)}
        if ratio and isinstance(meters, (int, float)) and meters > 0:
            fixed = meters * ratio
            put(row, dist(fixed, imp))
            # Scale the watch's moving speed rather than dividing by lap time, which includes paused time.
            if isinstance(speed, (int, float)) and speed > 0:
                put(row, pace_or_speed(speed * ratio, kind, imp))
            elif isinstance(secs, (int, float)) and secs > 0:
                put(row, pace_or_speed(fixed / secs, kind, imp))
            if steps:
                row["stride_cm"] = round(100 * fixed / steps, 1)
            watch: dict[str, Any] = {}
            put(watch, dist(meters, imp))
            put(watch, pace_or_speed(speed, kind, imp))
            if steps:
                watch["stride_cm"] = round(100 * meters / steps, 1)
            row.update({f"watch_{k}": v for k, v in watch.items()})
            row["estimated"] = True
        else:
            put(row, dist(meters, imp))
            put(row, pace_or_speed(speed, kind, imp))
            if steps and isinstance(meters, (int, float)) and meters > 0:
                row["stride_cm"] = round(100 * meters / steps, 1)
        if steps:
            row["steps"] = steps
        for src, name in [("avg_heart_rate", "avg_hr"), ("max_heart_rate", "max_hr"),
                          ("avg_power", "avg_power_w"), ("intensity", "intensity"), ("lap_trigger", "trigger")]:
            if lap.get(src) is not None:
                row[name] = rnd(lap.get(src), 1)
        cad = lap.get("avg_cadence")
        if isinstance(cad, (int, float)):
            frac = lap.get("avg_fractional_cadence") or 0
            row["avg_cadence"] = round((cad + frac) * 2) if on_foot else cad
        if isinstance(lap.get("total_ascent"), (int, float)):
            row["ascent_ft" if imp else "ascent_m"] = round(lap["total_ascent"] * (3.28084 if imp else 1))
        laps.append({k: v for k, v in row.items() if v is not None})
    return laps


def edit_correction(summary_m: Any, watch_m: Any, steps: Any, imp: bool) -> dict | None:
    """How an edited activity's distance differs from what the watch recorded, or None if it wasn't edited."""
    if not all(isinstance(v, (int, float)) and v > 0 for v in (summary_m, watch_m)):
        return None
    ratio = summary_m / watch_m
    if abs(ratio - 1) <= EDIT_TOLERANCE:
        return None
    unit = "mi" if imp else "km"
    out: dict[str, Any] = {
        f"watch_distance_{unit}": dist(watch_m, imp)[1],
        f"edited_distance_{unit}": dist(summary_m, imp)[1],
        "ratio": round(ratio, 3),
        "note": "This activity's distance was edited in Garmin Connect, but the watch file keeps the original. "
                "Lap distance, pace and stride are scaled by the ratio and are estimates: the watch's error is "
                "rarely even (on a treadmill it changes with speed). Time, heart rate, steps and cadence are "
                "unaffected. Running power is derived partly from speed, so treat it as approximate. The watch's "
                "own values are kept as watch_* fields.",
        "power_approximate": True,
    }
    if isinstance(steps, (int, float)) and steps > 0:
        out["stride_cm"] = round(100 * summary_m / steps, 1)
        out["watch_stride_cm"] = round(100 * watch_m / steps, 1)
    return out


@mcp.tool(annotations=READ_ONLY)
async def get_activity(
    activity_id: Annotated[int, Field(description="The id from list_activities.")],
    include_laps: bool = True,
) -> dict:
    """Full detail for one workout: the condensed summary, every other summary field Garmin records,
    and (by default) lap-by-lap splits read from the original FIT file, with stride length per lap. If the
    distance was edited in Garmin Connect, distance_edited is true and laps are scaled to the edited distance
    (marked as estimates, with the watch's original values beside them)."""
    detail = await call(f"/activity-service/activity/{activity_id}") or {}
    summary = detail.get("summaryDTO") or {}
    imp = await imperial()
    merged = {**summary, "activityId": activity_id, "activityName": detail.get("activityName"),
              "activityTypeDTO": detail.get("activityTypeDTO") or {}}
    out: dict[str, Any] = {"units": "imperial" if imp else "metric", "summary": activity_row(merged, imp)}
    already = {"distance", "duration", "movingDuration", "averageSpeed", "elevationGain", "averageHR", "maxHR",
               "calories", "activityTrainingLoad", "aerobicTrainingEffect", "anaerobicTrainingEffect",
               "trainingEffectLabel", "differenceBodyBattery", "averageRunningCadenceInStepsPerMinute", "avgPower",
               "normPower", "vO2MaxValue", "startTimeLocal", "activityId"} | {f"hrTimeInZone_{i}" for i in range(1, 6)}
    out["other_fields"] = {k: v for k, v in flat(summary, 0).items() if k not in already}
    if include_laps:
        try:
            fit = await garmin().download_fit(activity_id)
            raw_laps, session = await asyncio.to_thread(_read_fit, fit) if fit else ([], {})
            correction = edit_correction(summary.get("distance"), session.get("total_distance"),
                                         summary.get("steps"), imp)
            out["distance_edited"] = bool(correction)
            if correction:
                out["distance_correction"] = correction
                if isinstance(summary.get("strideLength"), (int, float)):
                    out["other_fields"]["strideLength_watch"] = out["other_fields"].pop("strideLength", None)
            out["laps"] = build_laps(raw_laps, imp, correction["ratio"] if correction else None)
        except Exception as e:  # FIT parsing is best-effort
            log.warning("Lap parsing failed for %s: %s", activity_id, e.__class__.__name__)
            out["laps_note"] = "Could not read laps from the FIT file for this activity."
    return out


@mcp.tool(annotations=READ_ONLY)
async def get_daily_summary(start_date: DateArg = None, end_date: DateArg = None) -> dict:
    """Day-by-day totals: steps, distance, calories, intensity minutes, resting/min/max heart rate,
    stress, Body Battery and more. Defaults to the last 7 days; up to 31 days per call."""
    s, e = await date_range(start_date, end_date, 7, 31)
    data = await call("/usersummary-service/v2/dailysummaries", {"startDate": s.isoformat(), "endDate": e.isoformat()})
    days = data.get("data") if isinstance(data, dict) else data
    return {"start": s.isoformat(), "end": e.isoformat(), "days": [flat(d, 1) for d in (days or [])]}


def _sleep_row(n: dict) -> dict:
    row: dict[str, Any] = {
        "date": n.get("calendarDate"),
        "bedtime": local_clock(n.get("sleepStartTimestampLocal")),
        "wake": local_clock(n.get("sleepEndTimestampLocal")),
    }
    secs = {"total_sleep": "sleepTimeSeconds", "deep": "deepSleepSeconds", "light": "lightSleepSeconds",
            "rem": "remSleepSeconds", "awake": "awakeSleepSeconds", "nap": "napTimeSeconds"}
    for name, src in secs.items():
        v = n.get(src)
        if isinstance(v, (int, float)):
            row[f"{name}_min"] = round(v / 60)
    for src, name in [("awakeCount", "awake_count"), ("avgHeartRate", "avg_hr"),
                      ("averageRespirationValue", "avg_respiration"), ("lowestRespirationValue", "low_respiration"),
                      ("highestRespirationValue", "high_respiration"), ("avgSleepStress", "avg_sleep_stress"),
                      ("sleepScoreFeedback", "feedback"), ("sleepScoreInsight", "insight")]:
        if n.get(src) is not None:
            row[name] = rnd(n.get(src), 1)
    for k, v in (n.get("sleepScores") or {}).items():
        if isinstance(v, dict):
            if v.get("value") is not None:
                row[f"score_{k}"] = v["value"]
            if v.get("qualifierKey"):
                row[f"score_{k}_rating"] = v["qualifierKey"]
    need = n.get("sleepNeed")
    if isinstance(need, dict):
        row.update(flat(need, 0, "sleep_need_"))
    elif isinstance(need, (int, float)):
        row["sleep_need_min"] = need
    return {k: v for k, v in row.items() if v is not None}


@mcp.tool(annotations=READ_ONLY)
async def get_sleep(start_date: DateArg = None, end_date: DateArg = None) -> dict:
    """Garmin-measured sleep per night (dated by wake-up day): bedtime, wake time, stages, sleep scores
    and Garmin's feedback, heart rate, respiration, sleep stress. Defaults to the last 7 nights; up to 31."""
    s, e = await date_range(start_date, end_date, 7, 31)
    data = await call("/sleep-service/sleep/dailySleepSummariesByDate",
                      {"startDate": s.isoformat(), "endDate": e.isoformat()}) or []
    nights = data if isinstance(data, list) else data.get("dailySleepDTOs") or data.get("data") or []
    return {"source": "Garmin watch", "nights": [_sleep_row(n) for n in nights if isinstance(n, dict)]}


@mcp.tool(annotations=READ_ONLY)
async def get_hrv(start_date: DateArg = None, end_date: DateArg = None) -> dict:
    """Overnight HRV per night with Garmin's weekly average, baseline range and status.
    Defaults to the last 28 nights; up to 90."""
    s, e = await date_range(start_date, end_date, 28, 90)
    data = await call(f"/hrv-service/hrv/daily/{s.isoformat()}/{e.isoformat()}") or {}
    rows = data.get("hrvSummaries") if isinstance(data, dict) else data
    if not rows:
        return {"nights": [], "note": "No HRV data for these dates (HRV needs the watch worn overnight)."}
    return {"nights": [flat(r, 1) for r in rows]}


@mcp.tool(annotations=READ_ONLY)
async def get_fitness(days: Annotated[int, Field(ge=7, le=730)] = 90) -> dict:
    """VO2 max history (general and cycling, only days where it changed) over the last N days,
    plus today's Garmin fitness age and what drives it."""
    t = await today()
    vo2_raw, age_raw = await asyncio.gather(
        call(f"/metrics-service/metrics/maxmet/daily/{(t - dt.timedelta(days=days)).isoformat()}/{t.isoformat()}"),
        call(f"/fitnessage-service/fitnessage/v2/{t.isoformat()}"),
        return_exceptions=True,
    )
    series: dict[str, list] = defaultdict(list)
    for entry in vo2_raw if isinstance(vo2_raw, list) else []:
        for sport in ("generic", "cycling"):
            f = flat(entry.get(sport), 0)
            if not f:
                continue
            value = f.get("vo2MaxPreciseValue", f.get("vo2MaxValue"))
            point = {"date": f.get("calendarDate"), "vo2max": value} if value is not None else f
            if not series[sport] or series[sport][-1].get("vo2max") != point.get("vo2max"):
                series[sport].append(point)
    out: dict[str, Any] = {"vo2max": dict(series) or "No VO2 max values in this window."}
    out["fitness_age"] = flat(age_raw, 2) if isinstance(age_raw, dict) else "Not available."
    return out


@mcp.tool(annotations=READ_ONLY)
async def get_weight(start_date: DateArg = None, end_date: DateArg = None) -> dict:
    """Weight and body composition per day from Garmin (whatever scale or app syncs into it).
    Defaults to the last 90 days; up to 2 years."""
    s, e = await date_range(start_date, end_date, 90, 731)
    data = await call(f"/weight-service/weight/range/{s.isoformat()}/{e.isoformat()}", {"includeAll": "true"}) or {}
    imp = await imperial()
    unit = "lb" if imp else "kg"
    rows = []
    for day in data.get("dailyWeightSummaries") or []:
        latest = flat(day.get("latestWeight") or {}, 0)
        for k in ("weight", "muscleMass", "boneMass"):
            if k in latest:
                latest[f"{k}_{unit}"] = mass(latest.pop(k), imp)
        for k in [k for k in latest if k in ("date", "calendarDate", "timestampLocal")]:
            latest.pop(k)
        rows.append({"date": day.get("summaryDate"), **latest})
    avg = flat(data.get("totalAverage") or {}, 0)
    for k in ("weight", "muscleMass", "boneMass"):
        if k in avg:
            avg[f"{k}_{unit}"] = mass(avg.pop(k), imp)
    return {"unit": unit, "days": rows, "period_average": avg}


@mcp.tool(annotations=READ_ONLY)
async def get_food_log(date: DateArg = None) -> dict:
    """Food logged for one day (synced into Garmin, e.g. from MyFitnessPal): items with nutrients,
    meal totals and the day's nutrition goals. Defaults to today."""
    d = parse_date(date, await today())
    data = await call(f"/nutrition-service/food/logs/{d.isoformat()}") or {}
    foods = data.get("loggedFoodsWithServingSizes") or []
    meals = data.get("mealDetails") or []
    return {
        "date": d.isoformat(),
        "goals": flat(data.get("dailyNutritionGoals") or {}, 1),
        "meals": [flat(m, 1) for m in (meals if isinstance(meals, list) else [meals])][:10],
        "foods": [dict(list(flat(f, 2).items())[:30]) for f in foods][:60],
    }


async def _activities_between(s: dt.date, e: dt.date) -> list[dict]:
    out: list[dict] = []
    for page in range(30):
        batch = await call("/activitylist-service/activities/search/activities",
                           {"start": page * 100, "limit": 100, "startDate": s.isoformat(), "endDate": e.isoformat()})
        if not batch:
            break
        out.extend(batch)
        if len(batch) < 100:
            break
    return out


def _day(a: dict) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(a.get("startTimeLocal"))[:10])
    except ValueError:
        return None


@mcp.tool(annotations=READ_ONLY)
async def get_training_load(weeks: Annotated[int, Field(ge=1, le=52)] = 12) -> dict:
    """Weekly training volume and Garmin training load for the last N weeks, plus acute (7-day) vs
    chronic (28-day) load. A computed stand-in for Garmin's Training Status, which the API doesn't offer."""
    end = await today()
    first_week = end - dt.timedelta(days=end.weekday()) - dt.timedelta(weeks=weeks - 1)
    start = min(first_week, end - dt.timedelta(days=27))
    acts = await _activities_between(start, end)
    imp = await imperial()

    daily = defaultdict(float)
    weeks_out: dict[dt.date, dict] = {}
    for a in acts:
        day = _day(a)
        if not day:
            continue
        load = a.get("activityTrainingLoad") or 0
        daily[day] += load
        if day < first_week:
            continue
        wk = day - dt.timedelta(days=day.weekday())
        w = weeks_out.setdefault(wk, {"week_of": wk.isoformat(), "workouts": 0, "hours": 0.0,
                                      "distance": 0.0, "training_load": 0.0, "by_type": defaultdict(int)})
        w["workouts"] += 1
        w["hours"] += (a.get("duration") or 0) / 3600
        w["distance"] += (a.get("distance") or 0) / (1609.344 if imp else 1000)
        w["training_load"] += load
        w["by_type"][((a.get("activityType") or {}).get("typeKey")) or "other"] += 1

    weekly = []
    for wk in sorted(weeks_out):
        w = weeks_out[wk]
        weekly.append({**w, "hours": round(w["hours"], 1), "distance": round(w["distance"], 1),
                       "training_load": round(w["training_load"]), "by_type": dict(w["by_type"])})

    acute = sum(daily[end - dt.timedelta(days=i)] for i in range(7))
    chronic_week = sum(daily[end - dt.timedelta(days=i)] for i in range(28)) / 4
    return {
        "distance_unit": "mi" if imp else "km",
        "weeks": weekly,
        "acute_load_7d": round(acute),
        "chronic_load_weekly_avg_28d": round(chronic_week),
        "acute_to_chronic_ratio": round(acute / chronic_week, 2) if chronic_week else None,
        "note": "Computed from Garmin's per-workout training load. A ratio around 0.8-1.3 is the commonly "
                "cited steady range; well above it suggests a sharp ramp in load.",
    }


def _battery_levels(report: Any) -> dict:
    rows = report if isinstance(report, list) else [report]
    out: dict[str, Any] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        out["charged"] = r.get("charged")
        out["drained"] = r.get("drained")
        levels = []
        for v in r.get("bodyBatteryValuesArray") or []:
            if isinstance(v, (list, tuple)):
                nums = [x for x in v[1:] if isinstance(x, (int, float)) and 0 <= x <= 100]
                if nums:
                    levels.append(nums[0])
        if levels:
            out.update(highest=max(levels), lowest=min(levels), latest=levels[-1])
    return {k: v for k, v in out.items() if v is not None}


@mcp.tool(annotations=READ_ONLY)
async def get_recovery_snapshot(date: DateArg = None) -> dict:
    """One-call morning check-in for a date (default today): last night's sleep, HRV vs the past week,
    resting heart rate vs its 7-day average, Body Battery, stress, and recent training load.
    A computed stand-in for Garmin's Training Readiness, which the API doesn't offer."""
    d = parse_date(date, await today())
    week_ago = d - dt.timedelta(days=6)
    sleep, hrv, summary, hr, battery, acts = await asyncio.gather(
        call("/sleep-service/sleep/dailySleepSummariesByDate", {"startDate": d.isoformat(), "endDate": d.isoformat()}),
        call(f"/hrv-service/hrv/daily/{week_ago.isoformat()}/{d.isoformat()}"),
        call("/usersummary-service/v2/dailysummaries",
             {"startDate": (d - dt.timedelta(days=1)).isoformat(), "endDate": d.isoformat()}),
        call("/wellness-service/wellness/dailyHeartRate", {"date": d.isoformat()}),
        call("/wellness-service/wellness/bodyBattery/reports/daily", {"startDate": d.isoformat(), "endDate": d.isoformat()}),
        _activities_between(d - dt.timedelta(days=27), d),
        return_exceptions=True,
    )
    out: dict[str, Any] = {"date": d.isoformat()}
    if isinstance(sleep, list) and sleep:
        out["sleep"] = _sleep_row(sleep[0])
    if isinstance(hrv, dict) and hrv.get("hrvSummaries"):
        out["hrv_last_7_nights"] = [flat(r, 1) for r in hrv["hrvSummaries"]]
    if isinstance(hr, dict):
        out["heart_rate"] = {k: hr.get(k) for k in ("restingHeartRate", "lastSevenDaysAvgRestingHeartRate",
                                                     "minHeartRate", "maxHeartRate") if hr.get(k) is not None}
    if not isinstance(battery, BaseException) and battery:
        out["body_battery"] = _battery_levels(battery)
    if isinstance(summary, dict):
        out["daily_summaries"] = [flat(x, 1) for x in summary.get("data") or []]
    if isinstance(acts, list):
        daily = defaultdict(float)
        for a in acts:
            if _day(a):
                daily[_day(a)] += a.get("activityTrainingLoad") or 0
        acute = sum(daily[d - dt.timedelta(days=i)] for i in range(7))
        chronic = sum(daily.values()) / 4
        out["training_load"] = {
            "yesterday": round(daily[d - dt.timedelta(days=1)]),
            "last_7_days": round(acute),
            "weekly_avg_28d": round(chronic),
            "acute_to_chronic_ratio": round(acute / chronic, 2) if chronic else None,
        }
    failed = [n for n, r in zip(("sleep", "hrv", "daily_summary", "heart_rate", "body_battery", "activities"),
                                (sleep, hrv, summary, hr, battery, acts)) if isinstance(r, BaseException)]
    if failed:
        out["unavailable"] = failed
    return out


# ---------------------------------------------------------------------------
# Sleep as Android (optional: read from a Google Drive backup the owner shares)
# ---------------------------------------------------------------------------

_saa: SleepAsAndroid | None = None


def saa() -> SleepAsAndroid:
    global _saa
    if _saa is None:
        _saa = SleepAsAndroid()
    return _saa


async def saa_records() -> tuple[list[dict], dict]:
    try:
        return await saa().records()
    except SleepSourceError as e:
        raise ToolError(str(e)) from e


def _in_range(rec: dict, s: dt.date, e: dt.date) -> bool:
    return s.isoformat() <= rec["date"] <= e.isoformat()


async def get_sleep_as_android(start_date: DateArg = None, end_date: DateArg = None) -> dict:
    """Sleep as Android records, read from the owner's Google Drive backup.
    One entry per tracked sleep, dated by wake-up day: bedtime, wake, time in bed, sleep minutes,
    deep-sleep %, light/deep/REM/awake minutes where the app logged phases, cycles, the owner's rating,
    snoring, noise, tags and notes. Defaults to the last 7 days; up to 62. Each session appears as the app saved it, so
    naps and nights tracked in pieces show as extra entries; get_combined_sleep and compare_sleep merge split nights."""
    s, e = await date_range(start_date, end_date, 7, 62)
    records, f = await saa_records()
    nights = [r for r in records if _in_range(r, s, e)]
    return {
        "source": "Sleep as Android",
        "backup_file": f.get("name"),
        "backup_updated": f.get("modifiedTime"),
        "nights": nights,
        "note": None if nights else "No Sleep as Android records for these dates. The Drive backup may not have synced yet.",
    }


def _minutes_between(a: str | None, b: str | None) -> int | None:
    try:
        return round((dt.datetime.fromisoformat(a) - dt.datetime.fromisoformat(b)).total_seconds() / 60)
    except (TypeError, ValueError):
        return None


async def compare_sleep(start_date: DateArg = None, end_date: DateArg = None) -> dict:
    """Night-by-night comparison of Sleep as Android against Garmin's
    sleep tracking: bedtime and wake differences, total sleep and stage minutes side by side, plus
    average differences. Sleep as Android sessions split by a short gap are merged into one night. Defaults to the last
    14 nights; up to 31."""
    s, e = await date_range(start_date, end_date, 14, 31)
    (records, f), garmin_raw = await asyncio.gather(
        saa_records(),
        call("/sleep-service/sleep/dailySleepSummariesByDate", {"startDate": s.isoformat(), "endDate": e.isoformat()}),
    )
    garmin_rows = garmin_raw if isinstance(garmin_raw, list) else (garmin_raw or {}).get("dailySleepDTOs") or []
    garmin_by_day = {g["date"]: g for g in (_sleep_row(x) for x in garmin_rows if isinstance(x, dict)) if g.get("date")}
    main = _main_records(records, s, e)

    nights, diffs = [], defaultdict(list)
    day = s
    while day <= e:
        d = day.isoformat()
        a, g = main.get(d), garmin_by_day.get(d)
        if a or g:
            row: dict[str, Any] = {"date": d}
            if a:
                row["sleep_as_android"] = {k: a.get(k) for k in ("bedtime", "wake", "sleep_min", "deep_pct", "light_min",
                                                                   "deep_min", "rem_min", "awake_min", "rating_out_of_5",
                                                                   "segments")
                                           if a.get(k) is not None}
            if g:
                row["garmin"] = {k: g.get(k) for k in ("bedtime", "wake", "total_sleep_min", "light_min", "deep_min",
                                                        "rem_min", "awake_min", "score_overall") if g.get(k) is not None}
                if g.get("total_sleep_min"):
                    row["garmin"]["deep_pct"] = round(100 * g.get("deep_min", 0) / g["total_sleep_min"])
            if a and g:
                delta = {
                    "bedtime_min": _minutes_between(a.get("bedtime"), g.get("bedtime")),
                    "wake_min": _minutes_between(a.get("wake"), g.get("wake")),
                    "total_sleep_min": (a["sleep_min"] - g["total_sleep_min"])
                    if a.get("sleep_min") is not None and g.get("total_sleep_min") is not None else None,
                    "deep_pct_points": (a["deep_pct"] - row["garmin"]["deep_pct"])
                    if a.get("deep_pct") is not None and "deep_pct" in row["garmin"] else None,
                }
                row["sleep_as_android_minus_garmin"] = {k: v for k, v in delta.items() if v is not None}
                for k, v in row["sleep_as_android_minus_garmin"].items():
                    diffs[k].append(v)
            nights.append(row)
        day += dt.timedelta(days=1)

    summary = {k: {"average": round(sum(v) / len(v), 1), "average_absolute": round(sum(abs(x) for x in v) / len(v), 1)}
               for k, v in diffs.items() if v}
    return {
        "nights_with_both": len(diffs.get("total_sleep_min", [])) or len(diffs.get("bedtime_min", [])),
        "differences_summary": summary,
        "nights": nights,
        "how_to_read": "Positive numbers mean Sleep as Android shows more (or later) than Garmin. "
                       "Bedtime/wake differences are in minutes; deep sleep is in percentage points of total sleep.",
    }


# ---------------------------------------------------------------------------
# Combined sleep: Sleep as Android's window, Garmin's physiology
# ---------------------------------------------------------------------------

def _main_records(records: list[dict], s: dt.date, e: dt.date) -> dict[str, dict]:
    """The main night per wake-up day: split sessions are merged first (see merge_sessions), then the longest
    remaining session wins, so naps are left out."""
    main: dict[str, dict] = {}
    for r in merge_sessions(records, MERGE_GAP_MIN):
        if _in_range(r, s, e) and r.get("sleep_min", 0) >= main.get(r["date"], {}).get("sleep_min", -1):
            main[r["date"]] = r
    return main


def _window_ms(rec: dict, fallback: ZoneInfo) -> tuple[int, int] | None:
    """Bedtime and wake of a Sleep as Android record as epoch milliseconds."""
    try:
        zone = ZoneInfo(rec["tz"]) if rec.get("tz") else fallback
    except Exception:  # unknown zone name in the export
        zone = fallback
    try:
        b = dt.datetime.fromisoformat(rec["bedtime"]).replace(tzinfo=zone)
        w = dt.datetime.fromisoformat(rec["wake"]).replace(tzinfo=zone)
    except (KeyError, TypeError, ValueError):
        return None
    return int(b.timestamp() * 1000), int(w.timestamp() * 1000)


def hr_in_window(samples: list, start_ms: int, end_ms: int) -> dict | None:
    """Average and lowest heart rate from Garmin's [epoch_ms, bpm] samples that fall inside a window."""
    bpm = [v[1] for v in samples
           if isinstance(v, (list, tuple)) and len(v) >= 2 and isinstance(v[0], (int, float))
           and isinstance(v[1], (int, float)) and v[1] > 0 and start_ms <= v[0] <= end_ms]
    if not bpm:
        return None
    return {"avg": round(sum(bpm) / len(bpm), 1), "low": min(bpm), "samples": len(bpm)}


def merge_night(d: str, a: dict | None, g: dict | None, hrv: dict | None, hr_window: dict | None,
                resting_hr: Any) -> dict:
    """One night: timing and stages from Sleep as Android when it has the night, physiology from Garmin."""
    row: dict[str, Any] = {"date": d}
    if a:
        row["window_source"] = "Sleep as Android"
        for k in ("bedtime", "wake", "time_in_bed_min", "sleep_min", "deep_pct", "light_min", "deep_min", "rem_min",
                  "awake_min", "cycles", "rating_out_of_5", "snoring_min", "tags", "note", "segments",
                  "gap_between_segments_min"):
            if a.get(k) is not None:
                row[k] = a[k]
        adjust = a.get("length_adjustment_min")
        if isinstance(adjust, (int, float)) and adjust < 0:
            row["awake_adjustment_min"] = -round(adjust)  # awake time the app subtracted from time in bed
    elif g:
        row["window_source"] = "Garmin (no Sleep as Android record this night)"
        for k in ("bedtime", "wake", "total_sleep_min", "light_min", "deep_min", "rem_min", "awake_min"):
            if g.get(k) is not None:
                row["sleep_min" if k == "total_sleep_min" else k] = g[k]

    garmin: dict[str, Any] = {}
    if hr_window:
        garmin["heart_rate_in_window"] = hr_window
    if hrv:
        for src, name in (("lastNightAvg", "hrv_avg_ms"), ("lastNight5MinHigh", "hrv_5min_high_ms"),
                          ("weeklyAvg", "hrv_7day_avg_ms"), ("status", "hrv_status")):
            if hrv.get(src) is not None:
                garmin[name] = hrv[src]
        base = hrv.get("baseline") or {}
        if base.get("balancedLow") is not None and base.get("balancedUpper") is not None:
            garmin["hrv_baseline_ms"] = [base["balancedLow"], base["balancedUpper"]]
    if resting_hr is not None:
        garmin["resting_hr"] = resting_hr
    if g:
        for k in ("avg_hr", "avg_respiration", "low_respiration", "avg_sleep_stress"):
            if g.get(k) is not None:
                garmin[f"{k}_garmin_window"] = g[k]
        if a:
            gap = {"bedtime_min": _minutes_between(a.get("bedtime"), g.get("bedtime")),
                   "wake_min": _minutes_between(a.get("wake"), g.get("wake"))}
            gap = {k: v for k, v in gap.items() if v}
            if gap:
                row["garmin_window"] = {"bedtime": g.get("bedtime"), "wake": g.get("wake")}
                row["sleep_as_android_minus_garmin"] = gap
                worst = max(abs(v) for v in gap.values())
                if worst > WINDOW_WARN_MIN:
                    where = " and ".join(k.replace("_min", "") for k, v in gap.items() if abs(v) > WINDOW_WARN_MIN)
                    row["window_warning"] = (
                        f"Garmin's sleep window differs from Sleep as Android's by up to {worst} min ({where}). "
                        "Garmin's HRV, respiration and sleep stress are calculated over Garmin's window, so they "
                        "may include time awake (or miss time asleep); heart_rate_in_window follows Sleep as "
                        "Android's window and is unaffected.")
    if garmin:
        row["garmin"] = garmin
    return row


async def get_combined_sleep(start_date: DateArg = None, end_date: DateArg = None) -> dict:
    """One merged view per night, the way the owner reads sleep: bedtime, wake, sleep minutes and stages from
    Sleep as Android (falls back to Garmin on nights the app missed), and Garmin's overnight HRV, resting heart
    rate and respiration. Heart rate is recalculated from Garmin's 2-minute samples over the Sleep as Android
    window (from first bedtime to last wake, gaps included, when a night was recorded in pieces; the pieces are listed
    under segments). When the two apps disagree on timing, the difference is shown. Defaults to the last 7 nights; up to 31."""
    s, e = await date_range(start_date, end_date, 7, 31)
    zone = await tz()
    (records, f), garmin_raw, hrv_raw = await asyncio.gather(
        saa_records(),
        call("/sleep-service/sleep/dailySleepSummariesByDate", {"startDate": s.isoformat(), "endDate": e.isoformat()}),
        call(f"/hrv-service/hrv/daily/{s.isoformat()}/{e.isoformat()}"),
    )
    main = _main_records(records, s, e)
    garmin_rows = garmin_raw if isinstance(garmin_raw, list) else (garmin_raw or {}).get("dailySleepDTOs") or []
    garmin_by_day = {g["date"]: g for g in (_sleep_row(x) for x in garmin_rows if isinstance(x, dict)) if g.get("date")}
    hrv_rows = hrv_raw.get("hrvSummaries") if isinstance(hrv_raw, dict) else hrv_raw
    hrv_by_day = {h.get("calendarDate"): h for h in (hrv_rows or []) if isinstance(h, dict)}

    # Heart-rate samples for every calendar day a night touches (the evening before plus each wake-up day).
    days = [s - dt.timedelta(days=1) + dt.timedelta(days=i) for i in range((e - s).days + 2)]
    gate = asyncio.Semaphore(4)

    async def day_hr(d: dt.date) -> tuple[str, Any]:
        async with gate:
            try:
                return d.isoformat(), await call("/wellness-service/wellness/dailyHeartRate", {"date": d.isoformat()})
            except ToolError:
                return d.isoformat(), None

    hr_by_day = dict(await asyncio.gather(*(day_hr(d) for d in days)))
    samples = [v for r in hr_by_day.values() if isinstance(r, dict) for v in (r.get("heartRateValues") or [])]

    nights = []
    day = s
    while day <= e:
        d = day.isoformat()
        a, g = main.get(d), garmin_by_day.get(d)
        if a or g:
            window = _window_ms(a, zone) if a else None
            hr = hr_in_window(samples, *window) if window else None
            resting = (hr_by_day.get(d) or {}).get("restingHeartRate") if isinstance(hr_by_day.get(d), dict) else None
            nights.append(merge_night(d, a, g, hrv_by_day.get(d), hr, resting))
        day += dt.timedelta(days=1)
    return {
        "nights": nights,
        "how_to_read": "Bedtime, wake, sleep minutes and stages come from window_source. Under garmin: "
                       "heart_rate_in_window is Garmin's heart rate over that window; HRV is Garmin's nightly value "
                       "(the API has no beat-level data to recalculate it); *_garmin_window values cover Garmin's own "
                       "sleep window. sleep_as_android_minus_garmin shows timing gaps in minutes (positive = later); "
                       "window_warning appears when they differ by more than an hour. sleep_min is time in bed minus "
                       "awake_adjustment_min (awake time Sleep as Android detected) and any gaps between segments.",
    }


async def get_sleep_source_status() -> dict:
    """Setup check for the Sleep as Android connection: which Drive files the server can see,
    which one it reads, how many sleep records it found and the date range they cover."""
    out: dict[str, Any] = {"server_service_account": await saa().service_account_email()}
    try:
        files = await saa().visible_files()
        out["files_shared_with_server"] = [{k: f.get(k) for k in ("name", "mimeType", "modifiedTime", "size")}
                                           for f in files[:25]]
        records, f = await saa().records()
        out["reading"] = f.get("name")
        out["backup_updated"] = f.get("modifiedTime")
        out["records"] = len(records)
        if records:
            out["first_night"] = records[0]["date"]
            out["latest_night"] = records[-1]["date"]
            out["latest_record"] = records[-1]
    except SleepSourceError as e:
        out["problem"] = str(e)
    return out


if SAA_ENABLED:
    for _fn in (get_sleep_as_android, compare_sleep, get_combined_sleep, get_sleep_source_status):
        mcp.tool(annotations=READ_ONLY)(_fn)


if __name__ == "__main__":
    mcp.run(
        transport="http",
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
        stateless_http=True,
        show_banner=False,
    )
