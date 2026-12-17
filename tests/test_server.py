import asyncio

import pytest
from fastmcp.exceptions import ToolError

import server


def test_owner_check():
    owner = "Runner@Example.com"
    assert server.is_owner({"email": "runner@example.com", "email_verified": "true"}, owner)
    assert server.is_owner({"email": "RUNNER@example.com", "email_verified": True}, owner)
    assert not server.is_owner({"email": "someone.else@example.com", "email_verified": "true"}, owner)
    assert not server.is_owner({"email": "runner@example.com", "email_verified": "false"}, owner)
    assert not server.is_owner({}, owner)
    assert not server.is_owner({"email": "", "email_verified": True}, "")


def test_no_auth_mode_is_refused_on_cloud_run(monkeypatch):
    monkeypatch.setenv("DEV_NO_AUTH", "1")
    monkeypatch.setenv("K_SERVICE", "garmin-mcp")
    with pytest.raises(RuntimeError):
        server._build_auth()


def test_owner_only_wrapper_rejects_other_accounts(monkeypatch):
    for k, v in {"OWNER_EMAIL": "runner@example.com", "JWT_SIGNING_KEY": "x" * 48, "OAUTH_STORE": "memory",
                 "GOOGLE_CLIENT_ID": "id.apps.googleusercontent.com", "GOOGLE_CLIENT_SECRET": "s",
                 "BASE_URL": "https://example.run.app"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("DEV_NO_AUTH")
    monkeypatch.delenv("K_SERVICE", raising=False)
    provider = server._build_auth()
    wrapper = provider._token_validator.verify_token
    google_cell = next(c for c in wrapper.__closure__ if getattr(c.cell_contents, "__name__", "") == "verify_token")

    from fastmcp.server.auth.auth import AccessToken

    def google_says(email):
        async def verify(token):
            return AccessToken(token=token, client_id="c", scopes=["openid"], expires_at=None,
                               claims={"email": email, "email_verified": "true"})
        return verify

    google_cell.cell_contents = google_says("runner@example.com")
    assert asyncio.run(wrapper("t")) is not None
    google_cell.cell_contents = google_says("intruder@example.com")
    assert asyncio.run(wrapper("t")) is None


def test_units_and_formatting():
    assert server.hms(3725) == "1:02:05" and server.hms(65) == "1:05" and server.hms(0) is None
    assert server.dist(16093.44, True) == ("distance_mi", 10.0)
    assert server.dist(10000, False) == ("distance_km", 10.0)
    assert server.pace_or_speed(1609.344 / 600, "running", True) == ("pace_per_mi", "10:00")
    assert server.pace_or_speed(10.0, "cycling", False) == ("speed_kmh", 36.0)
    assert server.mass(81200.0, True) == 179.0 and server.mass(81.2, False) == 81.2


def test_activity_row_condenses_garmin_fields():
    row = server.activity_row({
        "activityId": 1, "activityName": "Long run", "startTimeLocal": "2026-12-13 08:13:00",
        "activityType": {"typeKey": "running"}, "distance": 14323.0, "duration": 5453.0, "averageSpeed": 2.63,
        "averageHR": 136.0, "activityTrainingLoad": 157.3, "hrTimeInZone_1": 150.0, "hrTimeInZone_2": 1764.0,
        "userProfileId": 99, "activityUUID": "x",
    }, imp=True)
    assert row["distance_mi"] == 8.9 and row["pace_per_mi"] == "10:12" and row["hr_zone_minutes"][:2] == [2.5, 29.4]
    assert "userProfileId" not in row and "activityUUID" not in row


def test_flat_drops_ids_and_gmt_timestamps():
    out = server.flat({"calendarDate": "2026-12-13", "userProfilePK": 1, "startTimestampGMT": 2,
                       "restingHeartRate": 50, "nested": {"value": 1.234}, "series": [1, 2, 3]})
    assert out == {"calendarDate": "2026-12-13", "restingHeartRate": 50, "nested_value": 1.23}


def test_bad_dates_give_a_clear_error():
    with pytest.raises(ToolError):
        server.parse_date("12/01/2026", None)


def test_all_tools_registered_and_read_only():
    tools = asyncio.run(server.mcp.list_tools())
    assert len(tools) == 15
    assert all(t.annotations and getattr(t.annotations, "read_only_hint", None) for t in tools)


def test_heart_rate_is_cut_to_the_window():
    samples = [[1000, 70], [2000, 50], [3000, 54], [4000, None], [5000, 90]]
    assert server.hr_in_window(samples, 2000, 4000) == {"avg": 52.0, "low": 50, "samples": 2}
    assert server.hr_in_window(samples, 9000, 9999) is None


def test_combined_night_trusts_sleep_as_android_window_and_garmin_physiology():
    saa = {"bedtime": "2026-12-12 22:40", "wake": "2026-12-13 06:50", "sleep_min": 470, "deep_pct": 31, "tags": ["home"]}
    garmin = {"bedtime": "2026-12-12 23:05", "wake": "2026-12-13 06:45", "total_sleep_min": 430, "deep_min": 80,
              "avg_hr": 51.0, "avg_respiration": 14.2}
    hrv = {"lastNightAvg": 41, "weeklyAvg": 44, "status": "UNBALANCED", "baseline": {"balancedLow": 42, "balancedUpper": 55}}
    row = server.merge_night("2026-12-13", saa, garmin, hrv, {"avg": 50.2, "low": 45, "samples": 240}, 47)
    assert row["window_source"] == "Sleep as Android"
    assert (row["bedtime"], row["wake"], row["sleep_min"]) == ("2026-12-12 22:40", "2026-12-13 06:50", 470)
    assert "deep_min" not in row  # Garmin's stages never leak into the Sleep as Android night
    assert row["sleep_as_android_minus_garmin"] == {"bedtime_min": -25, "wake_min": 5}
    g = row["garmin"]
    assert g["hrv_avg_ms"] == 41 and g["hrv_baseline_ms"] == [42, 55] and g["resting_hr"] == 47
    assert g["heart_rate_in_window"]["avg"] == 50.2 and g["avg_hr_garmin_window"] == 51.0


def test_combined_night_falls_back_to_garmin():
    row = server.merge_night("2026-12-13", None, {"bedtime": "2026-12-12 23:00", "wake": "2026-12-13 07:00",
                                                  "total_sleep_min": 450}, None, None, None)
    assert row["window_source"].startswith("Garmin") and row["sleep_min"] == 450
    assert "sleep_as_android_minus_garmin" not in row
