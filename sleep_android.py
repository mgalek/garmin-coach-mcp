"""Sleep as Android data, read from the owner's Google Drive backup.

The owner shares the backup file (or its folder) with this server's service account.
The server reads it with its own Cloud Run identity, so no extra Google permissions
are needed on the owner's account.
"""

from __future__ import annotations

import asyncio
import csv
import datetime as dt
import io
import os
import re
from zoneinfo import ZoneInfo
import time
import zipfile
from typing import Any

import httpx

DRIVE = os.environ.get("DRIVE_BASE_URL", "https://www.googleapis.com/drive/v3").rstrip("/")
METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
RECHECK_SECONDS = 10 * 60
STAGES = ("LIGHT", "DEEP", "REM", "AWAKE")
HEADER_RE = re.compile(r'^"?Id"?,"?Tz"?,"?From"?,"?To"?', re.MULTILINE)


class SleepSourceError(Exception):
    pass


# ---------------------------------------------------------------------------
# Parsing sleep-export.csv
# ---------------------------------------------------------------------------


def _num(value: str) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _when(value: str) -> dt.datetime | None:
    for fmt in ("%d. %m. %Y %H:%M", "%d. %m. %Y %H:%M:%S"):
        try:
            return dt.datetime.strptime(value.strip(), fmt)
        except (ValueError, AttributeError):
            continue
    return None


def _elapsed_min(start: dt.datetime, end: dt.datetime, tz_name: str) -> int:
    """Real minutes between two local clock times, so daylight-saving nights aren't off by an hour."""
    try:
        zone = ZoneInfo(tz_name) if tz_name else None
    except Exception:  # unknown or malformed zone name
        zone = None
    if zone:
        # Same-zone subtraction in Python uses clock time, so compare in UTC.
        start = start.replace(tzinfo=zone).astimezone(dt.timezone.utc)
        end = end.replace(tzinfo=zone).astimezone(dt.timezone.utc)
    return round((end - start).total_seconds() / 60)


def _record(header: list[str], row: list[str]) -> dict[str, Any] | None:
    cols = {name: i for i, name in enumerate(header) if name and name != "Event" and ":" not in name}

    def get(name: str) -> str:
        i = cols.get(name)
        return row[i].strip() if i is not None and i < len(row) else ""

    start, end = _when(get("From")), _when(get("To"))
    if not start or not end:
        return None

    events: list[tuple[str, int, float | None]] = []
    for name, value in zip(header, row):
        if name == "Event" and value:
            parts = value.split("-", 2)  # NAME-timestamp[-value]; value may itself contain "E-35"
            if len(parts) >= 2 and parts[1].isdigit():
                events.append((parts[0], int(parts[1]), _num(parts[2]) if len(parts) > 2 else None))
    events.sort(key=lambda e: e[1])

    rec: dict[str, Any] = {
        "date": end.date().isoformat(),  # dated by wake-up day, like Garmin
        "bedtime": start.strftime("%Y-%m-%d %H:%M"),
        "wake": end.strftime("%Y-%m-%d %H:%M"),
        "time_in_bed_min": _elapsed_min(start, end, get("Tz")),
    }
    if get("Tz"):
        rec["tz"] = get("Tz")
    # "Hours" is the whole tracked span; the app subtracts the awake time it detected (time to fall asleep,
    # wake-ups) and stores it as a negative "LenAdjust" in minutes. Sleep = Hours + LenAdjust, as the app shows.
    hours = _num(get("Hours"))
    adjust = _num(get("LenAdjust"))
    if hours is not None and hours >= 0:
        sleep = round(hours * 60 + (adjust if adjust and adjust < 0 else 0))
        rec["sleep_min"] = max(0, min(sleep, rec["time_in_bed_min"]))  # rounding can add a stray minute
    deep = _num(get("DeepSleep"))
    if deep is not None and 0 <= deep <= 1:
        rec["deep_pct"] = round(deep * 100)
    cycles = _num(get("Cycles"))
    if cycles is not None and cycles >= 0:
        rec["cycles"] = int(cycles)
    rating = _num(get("Rating"))
    if rating is not None and rating > 0:
        rec["rating_out_of_5"] = rating
    snore = _num(get("Snore"))
    if snore is not None and snore >= 0:
        rec["snoring_min"] = round(snore / 60, 1)
    noise = _num(get("Noise"))
    if noise is not None and noise >= 0:
        rec["noise_level"] = round(noise, 3)
    if adjust:
        rec["length_adjustment_min"] = round(adjust)

    comment = get("Comment")
    words = comment.split()
    tags = [w[1:] for w in words if w.startswith("#") and len(w) > 1]
    note = " ".join(w for w in words if not w.startswith("#")).strip()
    if tags:
        rec["tags"] = tags
    if note:
        rec["note"] = note

    # Sleep as Android's phase intervals overlap (light spans can contain deep/REM), so walk the
    # timeline and give each slice to one stage, by priority: awake > REM > deep > light.
    intervals: list[tuple[str, int, int]] = []
    open_at: dict[str, int] = {}
    for name, ts, _ in events:
        for stage in STAGES:
            if name == f"{stage}_START":
                open_at[stage] = ts
            elif name == f"{stage}_END" and stage in open_at:
                intervals.append((stage, open_at.pop(stage), ts))
    seen_stage = bool(intervals)
    if seen_stage:
        priority = ("AWAKE", "REM", "DEEP", "LIGHT")
        cuts = sorted({t for _, a, b in intervals for t in (a, b)})
        totals = {s: 0.0 for s in STAGES}
        for a, b in zip(cuts, cuts[1:]):
            active = {s for s, x, y in intervals if x <= a and y >= b}
            for stage in priority:
                if stage in active:
                    totals[stage] += (b - a) / 60000
                    break
        for stage in STAGES:
            rec[f"{stage.lower()}_min"] = round(totals[stage])

    hr = [v for name, _, v in events if name == "HR" and v and 25 <= v <= 220]
    if hr:
        rec["avg_hr"] = round(sum(hr) / len(hr), 1)
        rec["min_hr"] = round(min(hr))
    rr = [v for name, _, v in events if name == "RR" and v and 4 <= v <= 40]
    if rr:
        rec["avg_respiration"] = round(sum(rr) / len(rr), 1)
    awakenings = sum(1 for name, _, _ in events if name == "AWAKE_START")
    if seen_stage:
        rec["awakenings"] = awakenings
    return rec


def parse_export(text: str) -> list[dict[str, Any]]:
    """Parse Sleep as Android's sleep-export.csv into one dict per tracked sleep."""
    records: list[dict[str, Any]] = []
    header: list[str] | None = None
    for row in csv.reader(io.StringIO(text)):
        if not row:
            continue
        if row[0] == "Id":
            header = row
            continue
        if header and row[0].strip().isdigit():
            rec = _record(header, row)
            if rec:
                records.append(rec)
    records.sort(key=lambda r: r["bedtime"])
    return records


NAP_START_HOURS = (12, 18)  # a session starting between noon and 6 p.m. is a nap, never part of a night


def _is_afternoon(rec: dict[str, Any]) -> bool:
    hour = dt.datetime.fromisoformat(rec["bedtime"]).hour
    return NAP_START_HOURS[0] <= hour < NAP_START_HOURS[1]


def _gap_min(prev: dict[str, Any], nxt: dict[str, Any]) -> int:
    return _elapsed_min(dt.datetime.fromisoformat(prev["wake"]), dt.datetime.fromisoformat(nxt["bedtime"]),
                        prev.get("tz", ""))


def _combine(group: list[dict[str, Any]]) -> dict[str, Any]:
    """One night from consecutive sessions: first bedtime, last wake, summed minutes, gaps counted as awake."""
    if len(group) == 1:
        return group[0]
    first, last = group[0], group[-1]
    gaps = sum(_gap_min(a, b) for a, b in zip(group, group[1:]))
    out: dict[str, Any] = {
        "date": last["date"],
        "bedtime": first["bedtime"],
        "wake": last["wake"],
        "time_in_bed_min": _elapsed_min(dt.datetime.fromisoformat(first["bedtime"]),
                                        dt.datetime.fromisoformat(last["wake"]), first.get("tz", "")),
    }
    if first.get("tz"):
        out["tz"] = first["tz"]
    for key in ("sleep_min", "light_min", "deep_min", "rem_min", "cycles", "awakenings", "length_adjustment_min",
                "snoring_min"):
        values = [r[key] for r in group if r.get(key) is not None]
        if values:
            out[key] = round(sum(values), 1) if key == "snoring_min" else sum(values)
    out["awake_min"] = sum(r.get("awake_min", 0) for r in group) + gaps
    asleep = [(r["deep_pct"], r["sleep_min"]) for r in group if r.get("deep_pct") is not None and r.get("sleep_min")]
    if asleep:
        out["deep_pct"] = round(sum(p * m for p, m in asleep) / sum(m for _, m in asleep))
    ratings = [r["rating_out_of_5"] for r in group if r.get("rating_out_of_5")]
    if ratings:
        out["rating_out_of_5"] = max(ratings)
    tags = [t for r in group for t in r.get("tags", [])]
    if tags:
        out["tags"] = list(dict.fromkeys(tags))
    notes = [r["note"] for r in group if r.get("note")]
    if notes:
        out["note"] = " / ".join(notes)
    out["segments"] = [{"bedtime": r["bedtime"], "wake": r["wake"], "sleep_min": r.get("sleep_min")} for r in group]
    out["gap_between_segments_min"] = gaps
    return out


def merge_sessions(records: list[dict[str, Any]], max_gap_min: int = 60) -> list[dict[str, Any]]:
    """Join sessions the app recorded as separate pieces of one night (for example, tracking stopped at an alarm
    and restarted). A session joins the one before it when it starts within max_gap_min of that one ending and
    doesn't start in the afternoon; naps and other sessions stay separate. Input and output are sorted by bedtime."""
    groups: list[list[dict[str, Any]]] = []
    for rec in sorted(records, key=lambda r: r["bedtime"]):
        if groups and not _is_afternoon(rec) and not _is_afternoon(groups[-1][-1]) \
                and 0 <= _gap_min(groups[-1][-1], rec) <= max_gap_min:
            groups[-1].append(rec)
        else:
            groups.append([rec])
    return [_combine(g) for g in groups]


def csv_text(data: bytes) -> str:
    if data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = sorted((n for n in zf.namelist() if n.lower().endswith(".csv")),
                           key=lambda n: ("sleep-export" not in n.lower(), n))
            if not names:
                raise SleepSourceError("The backup zip doesn't contain a CSV file.")
            data = zf.read(names[0])
    return data.decode("utf-8-sig", errors="replace")


# ---------------------------------------------------------------------------
# Reading the backup from Google Drive
# ---------------------------------------------------------------------------


class SleepAsAndroid:
    def __init__(self) -> None:
        self._http = httpx.AsyncClient(timeout=90, follow_redirects=True)
        self._token: str | None = None
        self._token_exp = 0.0
        self._file: dict[str, Any] | None = None
        self._records: list[dict[str, Any]] = []
        self._checked_at = 0.0
        self._lock = asyncio.Lock()

    async def _token_for_drive(self) -> str:
        static = os.environ.get("DRIVE_ACCESS_TOKEN")
        if static and not os.environ.get("K_SERVICE"):  # local testing only
            return static
        if self._token and self._token_exp - time.time() > 120:
            return self._token
        try:
            r = await self._http.get(f"{METADATA}/token", params={"scopes": DRIVE_SCOPE},
                                     headers={"Metadata-Flavor": "Google"})
        except httpx.HTTPError as e:
            raise SleepSourceError("Couldn't reach Google's metadata server for a Drive token.") from e
        if r.status_code != 200:
            raise SleepSourceError(f"Couldn't get a Drive token for the server (HTTP {r.status_code}).")
        body = r.json()
        self._token = body["access_token"]
        self._token_exp = time.time() + int(body.get("expires_in", 300))
        return self._token

    async def service_account_email(self) -> str | None:
        if os.environ.get("K_SERVICE") is None:
            return None
        try:
            r = await self._http.get(f"{METADATA}/email", headers={"Metadata-Flavor": "Google"})
            return r.text.strip() if r.status_code == 200 else None
        except httpx.HTTPError:
            return None

    async def _drive(self, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        token = await self._token_for_drive()
        r = await self._http.get(DRIVE + path, params=params, headers={"Authorization": f"Bearer {token}"})
        if r.status_code == 403 and ("SERVICE_DISABLED" in r.text or "accessNotConfigured" in r.text):
            raise SleepSourceError("The Google Drive API isn't turned on in the Garmin coach project. "
                                   "Run: gcloud services enable drive.googleapis.com")
        if not r.is_success:
            raise SleepSourceError(f"Google Drive returned HTTP {r.status_code}: {r.text[:200]}")
        return r

    async def visible_files(self) -> list[dict[str, Any]]:
        """Every non-folder file shared with the server (it can only see what the owner shared)."""
        r = await self._drive("/files", {
            "q": "trashed = false and mimeType != 'application/vnd.google-apps.folder'",
            "orderBy": "modifiedTime desc",
            "pageSize": 100,
            "fields": "files(id,name,mimeType,modifiedTime,size)",
        })
        return r.json().get("files", [])

    @staticmethod
    def pick(files: list[dict[str, Any]]) -> dict[str, Any] | None:
        def usable(f: dict[str, Any]) -> bool:
            # Sleep as Android names its Drive backup "Sleep as Android Data", with no extension.
            name = f.get("name", "").lower()
            if "sleep" not in name:
                return False
            return (name.endswith((".csv", ".zip")) or "." not in name
                    or f.get("mimeType") in ("application/zip", "application/x-zip-compressed", "text/csv",
                                             "application/octet-stream", "application/vnd.google-apps.spreadsheet"))
        def newest_first(f: dict[str, Any]) -> float:
            try:
                return -dt.datetime.fromisoformat(f["modifiedTime"].replace("Z", "+00:00")).timestamp()
            except (KeyError, ValueError, AttributeError):
                return 0.0

        candidates = [f for f in files if usable(f)]
        preferred = ("sleep-export", "sleep as android data")
        candidates.sort(key=lambda f: (not any(p in f.get("name", "").lower() for p in preferred), newest_first(f)))
        return candidates[0] if candidates else None

    async def _download(self, f: dict[str, Any]) -> bytes:
        if f.get("mimeType") == "application/vnd.google-apps.spreadsheet":
            r = await self._drive(f"/files/{f['id']}/export", {"mimeType": "text/csv"})
        else:
            r = await self._drive(f"/files/{f['id']}", {"alt": "media"})
        return r.content

    async def records(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        async with self._lock:
            if self._file and time.time() - self._checked_at < RECHECK_SECONDS:
                return self._records, self._file
            chosen = self.pick(await self.visible_files())
            if not chosen:
                raise SleepSourceError(
                    "The server can't see a Sleep as Android backup in Drive. Share the backup file "
                    "(or the folder it's in) with the server's service account as a Viewer.")
            if not (self._file and chosen["id"] == self._file["id"]
                    and chosen.get("modifiedTime") == self._file.get("modifiedTime")):
                data = await self._download(chosen)
                text = csv_text(data)
                if not HEADER_RE.search(text[:5000]):
                    raise SleepSourceError(f"'{chosen.get('name')}' doesn't look like a Sleep as Android export.")
                self._records = await asyncio.to_thread(parse_export, text)
                self._file = chosen
            self._checked_at = time.time()
            return self._records, self._file
