# Garmin Coach MCP

A private, read-only [MCP](https://modelcontextprotocol.io) server that gives Claude direct access to your own Garmin Connect data (workouts, recovery, sleep, fitness) and, optionally, your Sleep as Android history, so you can ask for training feedback in plain language.

It runs serverless on Google Cloud Run, reads from **Garmin's official Personal API** (not an aggregator, not a scraper), and only lets one Google account in: yours.

> *"Pull my recovery snapshot for today."*
> *"How did my training load change over the last 8 weeks?"*
> *"Show me lap splits for Saturday's long run."*
> *"Compare Sleep as Android and Garmin for the last two weeks."*
> *"How did I sleep last night?"* (Sleep as Android's timing, Garmin's HRV)

---

## Architecture

```mermaid
flowchart LR
    C["Claude<br/>(web, desktop, mobile)"] <-- "MCP over HTTPS" --> R

    subgraph GCP["Your Google Cloud project"]
        R["Cloud Run<br/>garmin-mcp<br/>15 read-only tools"]
        S[("Secret Manager<br/>API key, OAuth secrets")]
        F[("Firestore<br/>encrypted sign-in sessions")]
        R --> S
        R <--> F
    end

    R -. "verifies every request" .-> G["Google sign-in<br/>(owner only)"]
    R --> P["Garmin Personal API"]
    W["Garmin watch"] --> GC["Garmin Connect"] --> P
    R --> D["Google Drive folder<br/>(shared read-only)"]
    A["Sleep as Android"] -- "nightly backup" --> D
```

**Request flow:** Claude calls a tool → the server checks the caller's Google identity is the owner → it exchanges the Garmin key for a short-lived token (cached, auto-renewed) → pulls the data, condenses it, and returns it to Claude. Nothing is stored except sign-in sessions.

---

## Tools

| Tool | Returns |
|---|---|
| `get_profile` | Units, time zone, training days, heart-rate zones (incl. lactate threshold) |
| `list_activities` | Workouts by date/type: distance, pace, HR, cadence, power, training effect, training load, HR-zone minutes |
| `get_activity` | One workout in full, with lap splits and stride length decoded from the original FIT file; if the distance was edited in Garmin Connect, laps are scaled to match (as labeled estimates, with the watch's values kept) |
| `get_daily_summary` | Steps, calories, intensity minutes, resting HR, stress, Body Battery per day |
| `get_sleep` | Garmin sleep per night: stages, scores, HR, respiration, sleep stress |
| `get_hrv` | Overnight HRV with weekly average, baseline and status |
| `get_fitness` | VO2 max history and fitness age |
| `get_weight` | Weight and body composition |
| `get_food_log` | Logged food, meals and nutrition goals |
| `get_training_load` | Weekly volume and load, plus acute:chronic ratio (stand-in for Garmin's Training Status) |
| `get_recovery_snapshot` | Sleep + HRV + resting HR + Body Battery + recent load in one call (stand-in for Training Readiness) |
| `get_sleep_as_android` | *Optional.* Every Sleep as Android session as the app saved it (a night tracked in two pieces shows as two entries): times, sleep, deep %, phases, rating, tags |
| `compare_sleep` | *Optional.* Sleep as Android vs Garmin night by night, with average differences |
| `get_combined_sleep` | *Optional.* One merged night: Sleep as Android's window and stages (nights the app recorded in pieces are joined), Garmin's HRV, resting HR and respiration, with heart rate recalculated over the Sleep as Android window |
| `get_sleep_source_status` | *Optional.* Setup check for the Drive connection |

---

## Design decisions

**Go to the source, not an aggregator.** Strava, Health Connect and third-party fitness hubs all carry copies of Garmin data, each with its own gaps and terms. Garmin's Personal API (launched late 2026) reads straight from the owner's Garmin Connect account, including Garmin-computed metrics like training effect, training load, HRV status and Body Battery.

**Official API over scraping.** Community Garmin servers log in with your password and break when Garmin changes its site. This one uses a revocable personal API key, which Garmin supports.

**Serverless, scale to zero.** Cloud Run sleeps when idle and wakes on request, so a personal server costs nothing to keep. Google Cloud was chosen over Cloudflare Workers to avoid adding another vendor to the trust chain.

**Read-only by design.** Every tool is annotated read-only, and the server has no write paths to Garmin or Drive.

**Condensed for the model.** Garmin's raw responses are huge (heart rate every two minutes, Body Battery arrays, device metadata). The server strips IDs and noise, converts to the owner's units, and keeps responses compact, so Claude reasons over signal instead of payload.

**Honest stand-ins.** Garmin doesn't expose Training Readiness, Training Status or Endurance Score through this API. Instead of pretending, the server computes clearly labeled stand-ins (acute vs chronic load, a recovery snapshot) and instructs Claude to say so.

**Best source for each signal.** A phone on the mattress and a watch on the wrist disagree about when you fell asleep and woke up. `get_combined_sleep` takes timing and stages from Sleep as Android and physiology from Garmin, then recomputes heart rate from Garmin's 2-minute samples over the Sleep as Android window so the two line up. HRV stays Garmin's nightly figure, because the API has no beat-level data to recompute it, and the response says so.

**A night is a night, however it was recorded.** Sleep as Android saves a new session whenever tracking stops and restarts, such as at an alarm or a snooze. The combined and comparison views join sessions that start within `SLEEP_MERGE_GAP_MIN` (default 60) minutes of the previous one, count the gap as awake time, and list the pieces under `segments`. Sessions starting between noon and 6 p.m. are naps and are never merged into a night.

**Say when the sources disagree.** If Garmin's sleep window differs from Sleep as Android's by more than `SLEEP_WINDOW_WARN_MIN` (default 60) minutes, the night gets a `window_warning` naming the Garmin numbers calculated over the longer window. On a month of real data that's about 2 nights in 30. The awake time Sleep as Android subtracts is shown as `awake_adjustment_min`, so time in bed and sleep minutes reconcile.

**Edited workouts stay honest.** Garmin updates an activity's summary when you correct its distance (common on a treadmill), but never rewrites the watch file the lap splits come from. `get_activity` compares the two; if they differ by more than 1%, it sets `distance_edited`, scales lap distance, pace and stride by the correction ratio, labels them as estimates (the watch's error is rarely even), keeps the watch's originals as `watch_*` fields, and flags running power as approximate. Time, heart rate, steps and cadence don't depend on distance and are left alone.

**Sleep data without extra OAuth scopes.** Sleep as Android backs up to Google Drive. Rather than asking for Drive access on your account, you share the backup folder with the server's own service account, which can read only what you've shared.

---

## Security model

- **Owner-only access.** Sign-in goes through Google OAuth (via FastMCP's OAuth proxy). On every request the server verifies the token with Google and rejects any account that isn't the verified `OWNER_EMAIL`.
- **Locked-down client registration.** Claude connects with its published client identity (CIMD) or dynamic registration, and only Claude's callback URLs are accepted.
- **Secrets stay in Secret Manager.** The Garmin key, OAuth secret and signing key are never in code, images or logs.
- **Least-privilege identity.** The server runs as a dedicated service account with access to four secrets, its Firestore database, and whatever Drive files the owner shares with it. Nothing else.
- **Encrypted session storage.** OAuth state lives in Firestore, encrypted with a key derived from the signing secret, so sign-ins survive scale-to-zero.
- **No dev shortcuts in production.** A local no-auth mode exists for testing and refuses to start on Cloud Run.

**Data flow:** Garmin → your Cloud Run service → Claude (Anthropic). Cloud Run sees data in transit; the server persists none of it.

---

## Lessons learned

A few problems that only showed up against real systems, and how they were fixed:

1. **URLs are not document IDs.** Claude identifies itself with a URL client ID (`https://claude.ai/oauth/...`). The OAuth proxy used it as a Firestore document key, and Firestore read every `/` as a path separator, so sign-in failed with a 500. Fix: enable the storage library's key sanitization. *Lesson: test the auth flow against the real storage backend, not just an in-memory one.*
2. **Real data beats synthetic data.** Tests on a synthetic export passed, but a decade of real Sleep as Android history (5,500+ nights) showed phase totals exceeding time in bed: the app nests deep and REM spans inside light spans. Fix: walk the timeline and assign each minute to one stage by priority (awake > REM > deep > light), so stage totals can never exceed time in bed.
3. **Filenames aren't contracts.** Sleep as Android's Drive backup is a zip named `Sleep as Android Data`, with no extension. Fix: match on name and MIME type, then validate the content itself.
4. **Check what a field really means.** The export's "Hours" column looked like sleep time, but across 5,590 nights it matched time in bed 97% of the time. The app stores detected awake time as a separate negative adjustment, so sleep minutes were overstated by anywhere from a few minutes to over two hours a night until the two were combined. The same check turned up daylight-saving nights an hour off, fixed by measuring time in bed in real elapsed time.
5. **One night, several recordings.** Sleep as Android stops tracking at the alarm, so a snooze or a lie-in becomes a second session. Using only the longest session per night reported a 172-minute disagreement with Garmin that was really a 2½-hour second segment. Sessions starting within an hour of the last one are now merged (477 nights across 12 years of history), with the pieces listed so the split stays visible; that night now lines up with Garmin within a minute.
6. **Lap time isn't moving time.** The first version of the edited-activity correction divided each lap's corrected distance by its lap time. A test against a real watch file with a pause in it produced a pace of 2:30:38/mi; lap time includes pauses, while the watch's pace uses moving speed. Scaling the watch's own speed fixed it, and a test now covers paused laps.
7. **IAM is eventually consistent.** Granting permissions immediately after creating a service account can fail for a few seconds. The setup guide waits before binding roles.

---

## Deploy your own

**You need:** a Garmin watch and Garmin Connect account, a Google account, a Claude paid plan (custom connectors), and about 30 minutes. Everything runs in Google Cloud Shell in your browser, with nothing to install.

### 1. Create your Garmin Personal API key
Garmin Connect on the web → **Settings → Personal API Key** → **Create Key** → choose **1 year**. Garmin shows the key once; save it in a password manager.

### 2. Open Cloud Shell and upload this project
Go to **https://shell.cloud.google.com**. Use the **⋮ → Upload** menu to upload the project zip, then:

```bash
cd ~ && unzip -o "garmin-coach-mcp.zip" && cd garmin-coach-mcp
```

(Keep the quotes: if your browser renamed the file to something like `garmin-coach-mcp (1).zip`, the space and parentheses need them.)

### 3. Settings and project
Edit `OWNER_EMAIL` to your Google address before running:

```bash
cat > ~/garmin-env.sh <<EOF
export PROJECT_ID=garmin-coach-$RANDOM
export REGION=us-east1
export SERVICE=garmin-mcp
export OWNER_EMAIL=you@gmail.com
EOF
source ~/garmin-env.sh
gcloud projects create $PROJECT_ID --name="Garmin coach"
gcloud config set project $PROJECT_ID
```

Whenever Cloud Shell restarts, run `source ~/garmin-env.sh && gcloud config set project $PROJECT_ID` first.

### 4. Billing and a budget alert
Link billing at `console.cloud.google.com/billing/linkedaccount?project=<your PROJECT_ID>` (new accounts can take the free trial; upgrade before it ends or Google stops the project). Then **Billing → Budgets & alerts → Create budget** → **$1**.

Check: `gcloud billing projects describe $PROJECT_ID --format='value(billingEnabled)'` prints `True`.

### 5. Services, database and your server's address

```bash
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  secretmanager.googleapis.com firestore.googleapis.com drive.googleapis.com
gcloud firestore databases create --location=$REGION

PROJECT_NUMBER=$(gcloud projects describe $PROJECT_ID --format='value(projectNumber)')
cat >> ~/garmin-env.sh <<EOF
export PROJECT_NUMBER=$PROJECT_NUMBER
export BASE_URL=https://$SERVICE-$PROJECT_NUMBER.$REGION.run.app
export RUNNER=garmin-mcp-runner@$PROJECT_ID.iam.gserviceaccount.com
EOF
source ~/garmin-env.sh
echo "Redirect URI: $BASE_URL/auth/callback"
```

### 6. Google sign-in client (web console)
Open `console.cloud.google.com/auth/overview?project=<your PROJECT_ID>`:
1. **Get started**: app name `Garmin coach`, your email as support and contact, audience **External**.
2. **Audience → Test users → Add users**: your email. (Testing mode is fine; this app only asks for basic identity.)
3. **Clients → Create client**: type **Web application**, add the redirect URI from step 5, **Create**. Leave *"Use this client for an AI-powered agent"* unchecked. Keep the Client ID and secret handy.

### 7. Secrets

```bash
read -s -p "Garmin Personal API key: " K; echo; printf %s "$K" | gcloud secrets create garmin-api-key --data-file=-; unset K
read -p "Google client ID: " K; printf %s "$K" | gcloud secrets create google-client-id --data-file=-; unset K
read -s -p "Google client secret: " K; echo; printf %s "$K" | gcloud secrets create google-client-secret --data-file=-; unset K
openssl rand -base64 48 | tr -d '\n' | gcloud secrets create jwt-signing-key --data-file=-
```

### 8. The server's identity

```bash
gcloud iam service-accounts create garmin-mcp-runner --display-name="Garmin MCP server"
sleep 20   # new service accounts take a moment to become usable
for s in garmin-api-key google-client-id google-client-secret jwt-signing-key; do
  gcloud secrets add-iam-policy-binding $s --member=serviceAccount:$RUNNER \
    --role=roles/secretmanager.secretAccessor --quiet > /dev/null
done
gcloud projects add-iam-policy-binding $PROJECT_ID --member=serviceAccount:$RUNNER \
  --role=roles/datastore.user --quiet > /dev/null
```

### 9. Deploy
From inside the project folder (answer **Y** if asked to create an Artifact Registry repository):

```bash
gcloud run deploy $SERVICE --source . --region $REGION \
  --service-account $RUNNER \
  --allow-unauthenticated \
  --min-instances 0 --max-instances 1 \
  --memory 512Mi --cpu 1 --timeout 120 \
  --set-env-vars OWNER_EMAIL=$OWNER_EMAIL,BASE_URL=$BASE_URL,GOOGLE_CLOUD_PROJECT=$PROJECT_ID \
  --set-secrets GARMIN_PERSONAL_API_KEY=garmin-api-key:latest,GOOGLE_CLIENT_ID=google-client-id:latest,GOOGLE_CLIENT_SECRET=google-client-secret:latest,JWT_SIGNING_KEY=jwt-signing-key:latest
```

`--allow-unauthenticated` only turns off Cloud Run's own gate, which Claude can't pass; the server's Google sign-in is the gate.

Check: `curl -s -o /dev/null -w "%{http_code}\n" -X POST $BASE_URL/mcp` prints **401** (locked, as intended).

### 10. Connect Claude
On claude.ai in a browser, add a custom connector with the URL `$BASE_URL/mcp`, sign-in method **OAuth**, OAuth client **Claude's OAuth client (CIMD)**. Click **Connect**, approve the consent page, and pick your Google account. It then works on Claude's web, desktop and mobile apps.

### 11. Optional: Sleep as Android
1. In Sleep as Android, turn on Google Drive backup.
2. In Drive, share the **folder** holding the backup with your server's service account (`echo $RUNNER`) as **Viewer**. Sharing the folder survives the app replacing the file.
3. Ask Claude to run `get_sleep_source_status`.

To hide the sleep tools, add `SLEEP_AS_ANDROID=off` to `--set-env-vars` and redeploy. If you trust Sleep as Android over Garmin for sleep timing, add `PREFER_SLEEP_AS_ANDROID=true` so Claude reaches for `get_combined_sleep` first.

---

## Configuration

| Variable | Required | Purpose |
|---|---|---|
| `OWNER_EMAIL` | yes | The only Google account allowed to connect |
| `BASE_URL` | yes | Public URL of the Cloud Run service |
| `GARMIN_PERSONAL_API_KEY` | yes | From Secret Manager |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | yes | Google OAuth client, from Secret Manager |
| `JWT_SIGNING_KEY` | yes | Signs Claude's tokens and encrypts stored sessions, from Secret Manager |
| `GOOGLE_CLOUD_PROJECT` | yes | Project holding the Firestore database |
| `SLEEP_AS_ANDROID` | no | `off` hides the Sleep as Android tools (default on) |
| `SLEEP_WINDOW_WARN_MIN` | no | Minutes of disagreement between the two apps' sleep windows that trigger a `window_warning` (default 60) |
| `SLEEP_MERGE_GAP_MIN` | no | Sleep as Android sessions this close together (minutes) count as one night (default 60; afternoon naps never merge) |
| `PREFER_SLEEP_AS_ANDROID` | no | `true` tells Claude to use the combined view (Sleep as Android timing, Garmin HRV/HR) first |
| `DEFAULT_TZ` | no | Fallback time zone if Garmin's profile has none (default UTC) |

## Maintenance

- **Garmin key renewal** (Garmin emails a week before expiry):
  ```bash
  read -s -p "New Garmin key: " K; echo; printf %s "$K" | gcloud secrets versions add garmin-api-key --data-file=-; unset K
  gcloud run services update $SERVICE --region $REGION --update-secrets GARMIN_PERSONAL_API_KEY=garmin-api-key:latest
  ```
- **Logs:** `gcloud run services logs read $SERVICE --region $REGION --limit 50`
- **Remove everything:** `gcloud projects delete $PROJECT_ID`

**Cost:** effectively $0 for one person. Cloud Run, Firestore and Secret Manager all have free tiers far above personal use; set the $1 budget alert anyway.

---

## Development

```bash
pip install -r requirements-dev.txt
pytest
```

The tests cover Sleep as Android parsing (including the real-world edge cases above), merging split nights while keeping naps separate, the combined sleep view and its warnings, edited-activity corrections (built from a real treadmill run), backup-file selection, unit conversions, response condensing, and the owner-only sign-in check. For local runs, `DEV_NO_AUTH=1 python server.py` starts the server without sign-in. It refuses to do so on Cloud Run.

Built with [FastMCP](https://gofastmcp.com), [httpx](https://www.python-httpx.org) and Garmin's [FIT Python SDK](https://github.com/garmin/fit-python-sdk).

## Roadmap

Detailed specs are in [BACKLOG.md](BACKLOG.md); release notes are in [CHANGELOG.md](CHANGELOG.md).

- Weekly training load against a target range, to keep load in the productive zone and rising over time
- Race results from Athlinks, matched to Garmin activities, to correlate taper, sleep and HRV with race-day performance
- Cleaner metrics for non-running activities (e.g., cadence on strength and Pilates sessions)
- A one-command setup script

## How this was built

Designed, deployed and tested against live data by Matt Galek, with the code written in collaboration with Claude (Anthropic).

## Disclaimer

Not affiliated with or endorsed by Garmin, Google, Anthropic or Urbandroid. Garmin's Personal API is intended for personal use: each person should deploy their own copy with their own key. This is a training-analysis tool, not medical advice.

## License

MIT. See [LICENSE](LICENSE).
