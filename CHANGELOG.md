# Changelog

## 1.3 (December 21, 2026)

- **Edited activities.** `get_activity` detects when an activity's distance was edited in Garmin Connect (summary vs watch file, over 1% apart), scales lap distance, pace and stride to the edited distance as labeled estimates, keeps the watch's values as `watch_*`, and flags running power as approximate. The summary's stale stride length is replaced by a corrected one.
- **Stride length and steps per lap** for runs and walks, edited or not.
- **Sleep window warning.** `get_combined_sleep` adds `window_warning` when Garmin's and Sleep as Android's windows differ by more than `SLEEP_WINDOW_WARN_MIN` (default 60) minutes.
- **Awake adjustment shown.** `get_combined_sleep` shows `awake_adjustment_min`, the awake time Sleep as Android subtracted from time in bed.
- Fixed during testing: corrected pace now scales the watch's moving speed, so paused time in a lap can't distort it.

Needs a connector reconnect after deploying (the `get_activity` description changed).

## 1.2 (December 18, 2026)

- **Split nights merged.** Sleep as Android sessions starting within `SLEEP_MERGE_GAP_MIN` (default 60) minutes of the previous one count as one night in `get_combined_sleep` and `compare_sleep`, with the pieces listed under `segments`. Afternoon naps never merge.
- **Sleep minutes corrected.** Sleep as Android's awake-time adjustment is subtracted from sleep minutes, which previously equaled time in bed.
- **Daylight-saving nights** are measured in real elapsed time.

## 1.1 (December 16, 2026)

- **`get_combined_sleep`.** Sleep as Android's window and stages with Garmin's HRV and heart rate, heart rate recalculated over the Sleep as Android window.
- `PREFER_SLEEP_AS_ANDROID` and `SLEEP_AS_ANDROID` settings.

## 1.0 (December 14, 2026)

- First release: 14 read-only tools over Garmin's Personal API and Sleep as Android, owner-only Google sign-in, Cloud Run deployment.
