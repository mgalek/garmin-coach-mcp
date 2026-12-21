# Backlog

Planned work, in priority order. Shipped items move to [CHANGELOG.md](CHANGELOG.md).

## Next

- **Make the sleep numbers add up exactly.** In `get_combined_sleep`, time in bed minus `awake_adjustment_min` and any gap between segments can differ from `sleep_min` by 1 minute, because each value is rounded on its own (4 of 18 nights in testing). Derive the displayed adjustment from the rounded values so they always reconcile.
- **Weekly training load against a target range.** Keep load in the productive zone and rising over time: a week-by-week view of load against a target band, with the acute:chronic ratio.
- **Race results from Athlinks**, matched to Garmin activities, to correlate taper, sleep and HRV with race-day performance and compare a new build against a past one (e.g., the 2026 Brooklyn Half build).
- **Cleaner metrics for non-running activities**, such as the stray cadence on Pilates and strength sessions.
- **A weekly training review** run as a scheduled task.
- **A one-command setup script** for new deployments.

## Ideas

- Speed-aware correction for edited treadmill runs: scale each lap by how far the watch's error drifts with speed, rather than one ratio for the whole run.
