import datetime as dt
import io
import zipfile

from saa_fixture import TZ, ms, night, record, stage
from sleep_android import SleepAsAndroid, csv_text, parse_export

DAY = dt.date(2026, 12, 13)


def test_nights_are_dated_by_wake_day():
    text = night(DAY) + night(DAY - dt.timedelta(days=1))
    recs = parse_export(text)
    assert [r["date"] for r in recs] == ["2026-12-12", "2026-12-13"]  # sorted oldest first
    assert recs[1]["bedtime"] == "2026-12-12 23:00" and recs[1]["wake"] == "2026-12-13 07:00"
    assert recs[1]["time_in_bed_min"] == 480


def test_sleep_minutes_subtract_the_apps_awake_adjustment():
    # Real exports: Hours equals the whole tracked span, and LenAdjust (negative minutes) holds detected awake time.
    rec = parse_export(night(DAY))[0]  # fixture: 8 h tracked, LenAdjust -10
    assert rec["time_in_bed_min"] == 480 and rec["length_adjustment_min"] == -10
    assert rec["sleep_min"] == 470


def test_overlapping_phases_count_each_minute_once():
    # Real exports nest deep and REM spans inside light spans; naive summing double-counts.
    bed = dt.datetime(2026, 12, 12, 23, 0, tzinfo=TZ)
    events = (stage("LIGHT", bed, bed + dt.timedelta(minutes=120))
              + stage("DEEP", bed + dt.timedelta(minutes=30), bed + dt.timedelta(minutes=90))
              + stage("REM", bed + dt.timedelta(minutes=120), bed + dt.timedelta(minutes=150))
              + stage("AWAKE", bed + dt.timedelta(minutes=140), bed + dt.timedelta(minutes=145)))
    rec = parse_export(night(DAY, events=events))[0]
    assert (rec["light_min"], rec["deep_min"], rec["rem_min"], rec["awake_min"]) == (60, 60, 25, 5)
    assert rec["light_min"] + rec["deep_min"] + rec["rem_min"] + rec["awake_min"] <= rec["time_in_bed_min"]


def test_event_values_including_scientific_notation():
    bed = dt.datetime(2026, 12, 12, 23, 0, tzinfo=TZ)
    events = [f"RR-{ms(bed)}-12.0", f"RR-{ms(bed) + 60000}-14.0", f"DEVICE-{ms(bed)}-1.9554054E-35",
              f"HR-{ms(bed)}-55.0", "DHA-1765000000000"]
    rec = parse_export(night(DAY, events=events))[0]
    assert rec["avg_respiration"] == 13.0
    assert rec["avg_hr"] == 55.0


def test_tags_notes_and_quoted_commas():
    rec = parse_export(night(DAY, comment="#travel #run Hotel, noisy street"))[0]
    assert rec["tags"] == ["travel", "run"]
    assert rec["note"] == "Hotel, noisy street"


def test_unknown_values_are_left_out():
    rec = parse_export(night(DAY, deep=-2, rating=0.0))[0]
    assert "deep_pct" not in rec and "rating_out_of_5" not in rec and "snoring_min" not in rec


def test_crlf_and_byte_order_mark():
    text = night(DAY).replace("\n", "\r\n")
    assert parse_export(csv_text(("﻿" + text).encode()))[0]["date"] == "2026-12-13"


def test_reads_csv_out_of_the_backup_zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("prefs.xml", "<prefs/>")
        z.writestr("alarms.json", "[]")
        z.writestr("sleep-export.csv", night(DAY))
    assert parse_export(csv_text(buf.getvalue()))[0]["date"] == "2026-12-13"


def test_picks_backup_without_extension_and_ignores_other_files():
    files = [
        {"name": "Shopping list.txt", "mimeType": "text/plain", "modifiedTime": "2026-12-14T15:00:00Z"},
        {"name": "Sleep photo.jpg", "mimeType": "image/jpeg", "modifiedTime": "2026-12-14T14:00:00Z"},
        {"name": "Sleep as Android Data", "mimeType": "application/zip", "modifiedTime": "2026-12-14T12:50:00Z"},
    ]
    assert SleepAsAndroid.pick(files)["name"] == "Sleep as Android Data"
    assert SleepAsAndroid.pick(files[:2]) is None


def test_prefers_newest_export():
    files = [{"name": "sleep-export.csv", "modifiedTime": "2026-01-01T00:00:00Z"},
             {"name": "sleep-export.zip", "modifiedTime": "2026-12-01T00:00:00Z"}]
    assert SleepAsAndroid.pick(files)["name"] == "sleep-export.zip"


def test_naps_are_separate_records():
    nap_start = dt.datetime(2026, 12, 13, 14, 0, tzinfo=TZ)
    text = night(DAY) + record(nap_start, nap_start + dt.timedelta(minutes=30), comment="#nap")
    recs = parse_export(text)
    assert len(recs) == 2 and recs[1]["tags"] == ["nap"] and recs[1]["date"] == "2026-12-13"


def test_time_in_bed_is_right_on_daylight_saving_nights():
    # Clocks fell back at 2:00 on Nov 1, 2026 in Denver: 23:00 to 07:00 on the clock is 9 real hours.
    from saa_fixture import TZ, record
    bed = dt.datetime(2026, 10, 31, 23, 0, tzinfo=TZ)
    wake = dt.datetime(2026, 11, 1, 7, 0, tzinfo=TZ)
    rec = parse_export(record(bed, wake, hours=9.0))[0]
    assert rec["time_in_bed_min"] == 540 and rec["sleep_min"] == 530


def _dec18_sessions():
    from saa_fixture import TZ, record
    d = dt.datetime
    night = record(d(2026, 12, 17, 20, 58, tzinfo=TZ), d(2026, 12, 18, 6, 35, tzinfo=TZ),
                   events=stage("DEEP", d(2026, 12, 17, 22, 0, tzinfo=TZ), d(2026, 12, 17, 23, 0, tzinfo=TZ)))
    morning = record(d(2026, 12, 18, 6, 55, tzinfo=TZ), d(2026, 12, 18, 9, 26, tzinfo=TZ),
                     events=stage("REM", d(2026, 12, 18, 7, 0, tzinfo=TZ), d(2026, 12, 18, 7, 30, tzinfo=TZ)))
    nap = record(d(2026, 12, 16, 15, 15, tzinfo=TZ), d(2026, 12, 16, 16, 40, tzinfo=TZ), comment="#nap")
    return parse_export(nap + night + morning)


def test_split_night_is_merged_and_naps_stay_separate():
    from sleep_android import merge_sessions
    merged = merge_sessions(_dec18_sessions())
    assert len(merged) == 2
    nap, night = merged
    assert nap["tags"] == ["nap"] and "segments" not in nap
    assert (night["date"], night["bedtime"], night["wake"]) == ("2026-12-18", "2026-12-17 20:58", "2026-12-18 09:26")
    assert night["time_in_bed_min"] == 748
    assert night["sleep_min"] == (577 - 10) + (151 - 10)  # each session's sleep (fixture LenAdjust -10), summed
    assert night["gap_between_segments_min"] == 20 and night["awake_min"] == 20
    assert night["deep_min"] == 60 and night["rem_min"] == 30
    assert [seg["bedtime"] for seg in night["segments"]] == ["2026-12-17 20:58", "2026-12-18 06:55"]


def test_merge_gap_is_a_setting_and_afternoon_sessions_never_join():
    from saa_fixture import TZ, record
    from sleep_android import merge_sessions
    assert len(merge_sessions(_dec18_sessions(), max_gap_min=15)) == 3  # 20-minute gap now too long
    d = dt.datetime
    lunch = record(d(2026, 12, 18, 11, 0, tzinfo=TZ), d(2026, 12, 18, 11, 50, tzinfo=TZ))
    nap = record(d(2026, 12, 18, 12, 10, tzinfo=TZ), d(2026, 12, 18, 13, 0, tzinfo=TZ))
    assert len(merge_sessions(parse_export(lunch + nap))) == 2
