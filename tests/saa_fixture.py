"""Builds synthetic Sleep as Android exports in the app's real CSV layout."""
import csv
import datetime as dt
import io
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Denver")
FIXED = ["Id", "Tz", "From", "To", "Sched", "Hours", "Rating", "Comment", "Framerate", "Snore", "Noise",
         "Cycles", "DeepSleep", "LenAdjust", "Geo"]


def ms(t: dt.datetime) -> int:
    return int(t.timestamp() * 1000)


def fmt(t: dt.datetime) -> str:
    return f"{t.day:02d}. {t.month:02d}. {t.year} {t.hour}:{t.minute:02d}"


def record(bed: dt.datetime, wake: dt.datetime, *, events=(), comment="#home", hours=None, deep=0.3, rating=0.0):
    """One night: header row (fixed names unquoted, the rest quoted), values row, noise row."""
    times = []
    t = bed
    while t < wake:
        times.append(f"{t.hour}:{t.minute:02d}")
        t += dt.timedelta(minutes=5)
    events = [f"TRACKING_STARTED-{ms(bed)}", *events, f"TRACKING_STOPPED_BY_USER-{ms(wake)}"]
    hours = hours if hours is not None else (wake - bed).total_seconds() / 3600
    header = ",".join(FIXED) + "," + ",".join(f'"{h}"' for h in times + ["Event"] * len(events))
    values = [str(ms(bed)), "America/Denver", fmt(bed), fmt(wake), fmt(wake), f"{hours:.3f}", str(rating), comment,
              "10000", "-1", "-1.0", "5", str(deep), "-10", "s0000"] + ["0.5"] * len(times) + list(events)
    noise = [""] * len(FIXED) + ["0.01"] * len(times)
    buf = io.StringIO()
    buf.write(header + "\n")
    w = csv.writer(buf, quoting=csv.QUOTE_ALL, lineterminator="\n")
    w.writerow(values)
    w.writerow(noise)
    return buf.getvalue()


def night(wake_day: dt.date, **kw) -> str:
    bed = dt.datetime.combine(wake_day - dt.timedelta(days=1), dt.time(23, 0), TZ)
    wake = dt.datetime.combine(wake_day, dt.time(7, 0), TZ)
    return record(bed, wake, **kw)


def stage(name: str, start: dt.datetime, end: dt.datetime) -> list[str]:
    return [f"{name}_START-{ms(start)}", f"{name}_END-{ms(end)}"]
