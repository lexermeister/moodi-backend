# Moodi backend

Moodi is a small FastAPI service that receives audio recordings from the Moodi mobile app, saves
them to local storage, and transcribes one- or two-speaker M4A or WAV recordings with OpenAI
`gpt-4o-transcribe-diarize`. A second structured model call maps the diarized speakers to
`client` and `therapist` roles. A third structured call produces evidence-linked, client-owned
session insights from the saved transcript.
Upload, transcription, and insight requests are synchronous: their responses are returned only
after the requested artifact has been saved locally.

Default installations still serve one unauthenticated subject. For multi-user web testing see
[Invite-only web and the guest demo](docs/private-web.md). A single web export can use two
isolated deployments of this code. Supabase Auth handles sign-in for invited users. FastAPI
keeps the application data. Use fictional information only.

## What is implemented

- `GET /health` for service health checks.
- `POST /recordings` for multipart audio uploads.
- M4A, AAC, and WAV extension and MIME-type screening.
- UUID-based server filenames; client filenames are never used as filesystem paths.
- Chunked copying so the complete upload is not loaded into application memory.
- Configurable upload-size enforcement with HTTP `413` responses.
- Empty-upload rejection.
- Temporary-file writing and atomic finalization.
- Partial-file cleanup after failed uploads.
- Environment-based settings with `.env` support.
- Pytest coverage for the health endpoint and upload behavior.
- Ruff linting and formatting.
- Docker and Docker Compose support with persistent local recording storage.
- GitHub Actions checks for tests, linting, and formatting.
- `POST /recordings/{recording_id}/transcription` for one- or two-speaker transcription.
- OpenAI `gpt-4o-transcribe-diarize` integration with normalized speaker turns.
- Structured role attribution that returns `client` and `therapist` turns or fails as ambiguous.
- Atomic local transcript JSON storage.
- `POST /recordings/{recording_id}/insights` for evidence-linked session insights.
- Editable session summary revisions, patient review, and versioned PDF downloads.
- Reviewable Record mood Actions with dated drafts, confirmed entries, history, export, and
  permanent cascade deletion.
- Opt-in Record mood reminders with a Luna-authored Today card and a saved check-in opening.
- Reviewable relaxation/breathing practice Actions with daily/no-time defaults, optional
  duration and tension ratings, resumable drafts, confirmed outcomes, and amendment history.
- Idempotent transcript and insight generation backed by versioned local artifacts.
- Application-side validation of model-generated evidence and cross references.
- Provider-error handling that does not expose OpenAI error details.
- Structured application logs for lifecycle, uploads, and transcription outcomes.

File extensions and MIME types are only basic screening. They do not prove that an uploaded file
contains valid audio.

## Project layout

```text
app/
  main.py                  FastAPI application and startup lifecycle
  api/
    health.py              Health endpoint
    recordings.py          Recording upload endpoint
    transcriptions.py      Saved-recording transcription endpoint
    session_insights.py    Saved-transcript insight endpoint
    session_insights_review.py  Reviewed-insight endpoints
  core/
    config.py              Environment-backed settings
    logging.py             Application logger setup
  schemas/
    recordings.py          Recording response model
    transcriptions.py      Transcription response models
    session_insights.py    Structured insight request and response models
    session_insights_review.py  Reviewed-insight request and response models
  services/
    recording_storage.py   Upload validation and filesystem storage
    transcript_store.py    Atomic completed-transcript persistence
    transcription.py       OpenAI transcription, role, and insight provider calls
    session_insights.py    Insight validation, caching, and persistence
    session_insights_review.py  Reviewed-insight validation and persistence
  prompts/
    session_insights_v0_3.txt  Versioned insight-generation instructions
tests/                     Automated tests
Dockerfile                 Production container image
compose.yaml               Local container setup and recordings volume
```

Insights provider calls use a 60-second read timeout, short connection/write timeouts, and no
SDK retries. One evidence-validation retry may still occur. A provider timeout returns `504`
before the mobile app's 180-second wait expires; concurrent requests for the same recording
return `409` instead of starting duplicate model calls. Provider logs include a generated
`client_request_id` and the returned provider request ID when available, without source text.

## Configuration

Copy the example settings for local development:

```bash
cp .env.example .env
```

| Variable | Default | Purpose |
| --- | --- | --- |
| `APP_ENV` | `development` | Identifies the running environment. |
| `LOG_LEVEL` | `INFO` | Minimum application log level. |
| `RECORDINGS_DIR` | `./data/recordings` | Directory where finalized recordings are stored. |
| `MAX_UPLOAD_MB` | `100` | Maximum accepted upload size in MiB. |
| `OPENAI_API_KEY` | none | OpenAI API key used only by the backend. |
| `OPENAI_TRANSCRIPTION_MODEL` | `gpt-4o-transcribe-diarize` | OpenAI diarization model. |
| `OPENAI_ROLE_ATTRIBUTION_MODEL` | `gpt-4o-mini` | Model that maps diarized speakers to client and therapist roles. |
| `OPENAI_INSIGHTS_MODEL` | `gpt-6-luna` | Model that produces structured session insights. |
| `OPENAI_MOOD_PREPARATION_MODEL` | `gpt-6-luna` | Model that prepares saved contextual Record Mood openings. |
| `MOOD_REMINDERS_ENABLED` | `false` | Runs the Record mood scheduler and enables the Today reminder feed. |
| `CONTEXTUAL_REMINDERS_ENABLED` | `false` | Adds a friendly line about why it matters to activity, practice, To-do and session reminders. AI writes it from the person's own reason, and a second AI request checks it. Neutral wording is shown when off. |
| `MOOD_REMINDER_TEST_TOKEN` | none | Server-only bearer token for the optional standalone backend's Run reminder now endpoint. |
| `OPENAI_INSIGHTS_REASONING_EFFORT` | `none` | Reasoning effort for session insights; `none` favors low latency. |
| `OPENAI_WAVE_MODEL` | `OPENAI_INSIGHTS_MODEL` | Model that plans Wave chat replies. Session summaries do not use it. |
| `OPENAI_WAVE_REASONING_EFFORT` | `OPENAI_INSIGHTS_REASONING_EFFORT` | Reasoning effort for Wave chat replies. |
| `PORT` | `8000` in Docker | HTTP port used by the container. Hosting platforms can override it. |

Relative recording paths are resolved against the repository root. The application creates the
recordings directory during startup.

Never commit `.env`; it is intentionally ignored by Git and Docker.

Create an API key in the OpenAI API platform and place it in your local `.env`:

```dotenv
OPENAI_API_KEY=your-api-key
```

Audio sent for transcription leaves the local server and is processed by OpenAI. Do not use real
therapy recordings until the project's consent, privacy, retention, and production security
requirements have been decided.

## Browser access

For the original single-user setup, the Expo web app uses the same API as mobile. Set explicit allowed frontend origins
in the backend environment, then restart the service:

```dotenv
CORS_ALLOWED_ORIGINS=["http://localhost:8082","https://your-demo.vercel.app"]
```

The default is an empty list, which leaves cross-origin browser access disabled.
Use the actual frontend origin, including its scheme and port, without a trailing slash.
Native mobile requests do not require an Origin header and continue to work as before.
CORS does not provide authentication or visitor data isolation. Those remain required
before opening a shared demo to unrelated testers.

## Run locally with Python

Requirements:

- Python 3.13
- [uv](https://docs.astral.sh/uv/)

Install the locked dependencies:

```bash
uv sync --locked
```

Start the development server:

```bash
uv run uvicorn app.main:app --reload
```

The API is available at `http://127.0.0.1:8000`.

- Health check: `http://127.0.0.1:8000/health`
- Swagger UI: `http://127.0.0.1:8000/docs`
- ReDoc: `http://127.0.0.1:8000/redoc`
- OpenAPI JSON: `http://127.0.0.1:8000/openapi.json`

Swagger UI includes a **Try it out** control for API requests. The default setup has no authentication,
so use only local or disposable test data when invoking destructive endpoints from the browser.

Stop the server with `Ctrl+C`.

## API

### Health check

```http
GET /health
```

Successful response (`200`):

```json
{
  "status": "ok"
}
```

### Relaxation/breathing practice

Session insights can suggest `practise_relaxation_breathing` for an agreed future practice.
The existing candidate review and Action confirmation endpoints activate or reject it. Reviewed
settings preserve the assigned technique, instructions, resource, duration/repetitions and limits;
unspecified frequency defaults to `Every day`, with no reminder time or invented duration.

- `GET /actions/{action_id}/practice-attempts` lists drafts and confirmed attempts.
- `GET /actions/{action_id}/practice-attempts/{attempt_id}` reads one attempt.
- `PUT /actions/{action_id}/practice-attempts/{attempt_id}` creates, saves or amends an attempt.

Use a stable client UUID per attempt, `action_revision`, and `expected_revision` (`0` for a new
attempt). Repeating the same payload returns the saved revision. Changed payloads require the
current revision; stale writes return `409`. Confirmed records retain revision history.

A log requires `status` (`draft` or `confirmed`) and `relevant_date`. Confirmation additionally
requires an explicit outcome: `completed`, `partly_completed`, `skipped`, or `stopped_early`.
Actual minutes, 0–10 tension ratings and notes are optional; missing ratings differ from zero.
Tension is stored from 0 (fully relaxed) to 10 (extremely tense). The app asks for and shows the
opposite, `10 - tension`, so a higher score is better, as with mood. `before_rating_retrospective`
is `false` only for a rating given before the practice began.
Timer metadata stays separate from user-reported duration, and elapsed time never confirms a
practice. Action deletion also removes practice drafts, outcomes, and revisions.

### Upload a recording

```http
POST /recordings
Content-Type: multipart/form-data
```

The multipart request must contain a field named `file`. Supported extensions are `.m4a`, `.aac`,
and `.wav`, with a matching audio MIME type.

Example:

```bash
curl -X POST http://127.0.0.1:8000/recordings \
  -F "file=@/path/to/recording.m4a;type=audio/mp4"
```

Successful response (`201`):

```json
{
  "id": "8fb3c678-5b52-4a57-b51d-a8d0b77ae193",
  "filename": "8fb3c678-5b52-4a57-b51d-a8d0b77ae193.m4a",
  "size_bytes": 12345,
  "status": "saved"
}
```

Important error responses:

| Status | Meaning |
| --- | --- |
| `400` | The uploaded file is empty. |
| `413` | The upload exceeds `MAX_UPLOAD_MB`. |
| `415` | The extension or MIME type is unsupported or mismatched. |
| `422` | The required multipart `file` field is missing. |
| `500` | The recording could not be saved. |

### How an upload is stored

The upload request is handled synchronously from the mobile client's perspective:

1. FastAPI receives the multipart `file` field as an `UploadFile`.
2. The extension and MIME type are checked against the supported M4A, AAC, and WAV values.
3. The server generates a UUID and uses it for both the recording ID and stored filename.
4. The client filename is used only to read its extension; it is never used as a path.
5. The upload is copied in 1 MiB chunks to a hidden temporary file.
6. The configured size limit is checked while chunks are copied.
7. Empty and oversized uploads are rejected and their temporary files are removed.
8. A successful write is flushed and synchronized to disk.
9. The temporary file is atomically renamed to its final UUID filename.
10. Only then does the endpoint return HTTP `201` with `status: saved`.

The request flow stays intentionally simple:

```text
HTTP request -> API route -> recording storage service -> response schema
```

### Transcribe a saved recording

```http
POST /recordings/{recording_id}/transcription
```

Upload a recording first and copy the returned `id`:

```bash
curl -X POST http://127.0.0.1:8000/recordings \
  -F "file=@/path/to/recording.m4a;type=audio/mp4"
```

Then request its transcription:

```bash
curl -X POST \
  http://127.0.0.1:8000/recordings/8fb3c678-5b52-4a57-b51d-a8d0b77ae193/transcription
```

Successful response (`200`):

```json
{
  "recording_id": "8fb3c678-5b52-4a57-b51d-a8d0b77ae193",
  "text": "Kako se osećate? Osećam se anksiozno.",
  "turns": [
    {
      "role": "therapist",
      "text": "Kako se osećate?"
    },
    {
      "role": "client",
      "text": "Osećam se anksiozno."
    }
  ],
  "languages": [],
  "model": "gpt-4o-transcribe-diarize",
  "role_model": "gpt-4o-mini",
  "role_prompt_version": "v1",
  "status": "completed",
  "completed_at": "2026-11-03T12:00:00Z"
}
```

The endpoint:

1. Accepts only a UUID recording ID, never a client-provided filesystem path.
2. Locates the previously saved recording inside `RECORDINGS_DIR`.
3. Rejects files larger than OpenAI's 25 MB file-transcription limit before making an API call.
4. Requests diarized JSON from `gpt-4o-transcribe-diarize` with automatic audio chunking.
5. Normalizes the first two distinct provider speakers to `speaker_1` and `speaker_2`, then merges
   adjacent segments from the same speaker.
6. Treats a single labeled speaker as the `client`. For two labeled speakers, it uses a structured
   LLM response to assign exactly one `therapist` and one `client` role without changing the text.
7. Returns only after saving
   `<uuid>.transcript.json` atomically beside the audio file.

Raw AAC remains accepted by the upload endpoint, but this transcription milestone rejects `.aac`
with HTTP `415` because it is not in OpenAI's documented file-transcription input list. No audio
conversion or file splitting is performed yet.

Important transcription error responses:

| Status | Meaning |
| --- | --- |
| `404` | The recording UUID does not exist. |
| `413` | The saved recording exceeds the 25 MB transcription limit. |
| `415` | The saved recording format is not supported for transcription. |
| `422` | No speech was detected, speaker labels are missing, more than two speakers were detected, or two-speaker roles are ambiguous. |
| `502` | OpenAI transcription or role attribution failed, or the completed transcript could not be saved. |
| `503` | `OPENAI_API_KEY` is not configured. |

The API returns `client` and `therapist` turns. Normalized `speaker_1` and `speaker_2` labels remain
only in the stored transcript for traceability. The role model may return an ambiguous decision;
the endpoint then rejects the result rather than guessing. It does not summarize, diagnose, or
rewrite the recording.

### Generate session insights

```http
POST /recordings/{recording_id}/insights
Content-Type: application/json

{
  "session_date": "2026-11-06"
}
```

The endpoint reads the server-side completed transcript, assigns stable segment IDs, calculates a
source hash, and requests a structured insight result. It validates the structured facts, actions,
sections, review flags, and transcript references before assigning an application-owned `draft_id`
and stable bullet `item_id` values. The immutable draft is atomically saved as
`<uuid>.insights.json`. Repeating the same request returns the cached artifact without another model
call. A schema-valid `insufficient_source` result is returned as HTTP `200`.

New summaries are short enough to read in under a minute. They always use the same headings in the
same order: Key takeaways, What you explored, What you agreed, Other points, and For next time. Empty
sections are left out. Summaries saved before prompt `v0.13.0` keep their original text and headings.

Important insight error responses:

| Status | Meaning |
| --- | --- |
| `404` | The recording UUID does not exist. |
| `409` | No completed transcript exists yet. |
| `502` | Generation, evidence validation, or insight storage failed. |
| `503` | `OPENAI_API_KEY` is not configured. |

### Review and edit session insights

```http
GET /recordings/{recording_id}/insights/summary
GET /recordings/{recording_id}/insights/summary.pdf?draft_id={draft_id}&revision={revision}
GET /recordings/{recording_id}/insights/review
PUT /recordings/{recording_id}/insights/review
GET /recordings/{recording_id}/next-session
PUT /recordings/{recording_id}/next-session
Content-Type: application/json

{
  "draft_id": "sha256:...",
  "source_version": "sha256:...",
  "operation": "edit",
  "expected_revision": 1,
  "items": [
    {"item_id": "B1", "disposition": "edited", "displayed_text": "Updated wording"}
  ]
}
```

The summary is a complete overlay on the immutable generated draft. Include every generated point
as `retained`, `edited`, or `removed`. Use `added` with an existing `section_key` and a unique
`user-` item ID for a new point. Edited and added points use `client_edited` provenance.

An edit creates a new draft revision when the content changes. `mark_reviewed` records the
patient's review of the current content. The API stores the summary atomically as
`<uuid>.insights-review.json`, and `GET .../insights/review` returns the current summary only after
patient review. The PDF export takes the current draft ID and revision. An outdated draft,
source, or revision returns `409`.

### Review and activate Record mood Actions

```http
PUT /recordings/{recording_id}/action-candidates/{candidate_id}/review
```

An activation request carries the reviewed Action settings. The task, cadence, reference period,
and mood configuration must still match the generated candidate, while the patient may choose an
exact local check-in time and timezone plus either a fixed 1–365 day duration or an `ongoing`
schedule with no end date. The exact time is a stored logistical preference; this service does not
schedule in-app reminders. Fixed schedules receive an inclusive end date, while ongoing Actions stay
active until a later explicit state change.

Before setup, the mobile app resolves a candidate with:

```http
GET /recordings/{recording_id}/action-candidates/{candidate_id}/resolution
```

Only one active ongoing Record mood Action is created for the current single-subject backend. When
a compatible candidate from a later session is activated, its review is stored as
`linked_existing` and points to the earlier Action. The earlier Action's schedule, source fields,
entries, and history are not changed. If the candidate's clinical tracking configuration differs,
resolution returns `conflict` and activation returns HTTP `409` rather than creating or modifying an
Action. Fixed-duration Actions do not trigger this restriction.

The uniqueness scope is the installation in default mode, one session directory per guest
in workspace mode, and one verified user directory in private mode.

Record mood entries support draft, confirmation, correction history, deletion, and selected-entry
export under `/actions/{action_id}/entries`. Entries before the Action start date, or after a fixed
Action's end date, are rejected.

### Try Record mood reminders

Users can edit their existing Record mood schedule by selecting the active Record mood skill under Me → Skills.
Both platforms use the following endpoints.

```http
GET /actions/{action_id}/schedule
PUT /actions/{action_id}/schedule
```

The read response includes the current action, `reminder_service_available`,
`next_reminder_state` and `next_reminder_at` (a UTC timestamp or null). Saving a schedule requires
`cadence`, `weekly_weekday` (null except for weekly cadence), `preferred_check_in_time` (HH:MM),
`preferred_time_zone` (IANA timezone) and `expected_revision`. An optional `reminders_enabled`
updates the opt-in in the same atomic save. The existing `PUT /actions/{action_id}/reminders`
accepts `enabled` and an optional `expected_revision`; new clients send the revision. Changed
preferences advance the action revision, and a stale conflicting save returns `409`. Linking
another reviewed session preserves the active action's schedule. Existing manual actions can
be configured without recreating them or losing entry history.

For a fictional reminder test, set `MOOD_REMINDERS_ENABLED=true` on the standalone backend or
the guest/private service being tested. It defaults to false in all modes. Each enabled process
runs its scheduler against its own persistent volume. Private scheduling visits existing allowed
account directories even when users have signed out. See [private web](docs/private-web.md) for
the background authorization boundary. Use one backend process per volume.

In Moodi, agree to a numeric Record mood action with a schedule, select the active Record mood
skill under Me → Skills, and turn on Reminders. The action's saved timezone determines the schedule.
The scheduler checks approximately every 15 seconds and allows publication up to 15 minutes after
the scheduled time, capped at the local calendar day's end.

At the selected time, Luna uses the latest reviewed session and confirmed actions and entries
since that session to decide whether to show a card. Moodi saves the opening on the daily entry
before publishing the card. Tapping the card opens that exact entry. Manual opens reuse the
same entry, and the card expires when the entry is completed or the local date changes.
Each action/date occurrence is persisted before generation and records a pending, ready, skipped,
failed or cancelled outcome. A restarted worker can reclaim stale pending work within its deadline
and the two-request generation budget. A ready or deliberately skipped occurrence consumes that
day's slot. An unpublished occurrence cancelled by a schedule change can be reclaimed under the
new revision while it remains eligible and has attempts left. Older card-only records remain readable.

To exercise the same path immediately in the standalone backend, put a server-only
`MOOD_REMINDER_TEST_TOKEN` in the backend
environment and restart. With the token also set in your local shell, run:

```bash
curl --fail-with-body -X POST \
  -H "Authorization: Bearer ${MOOD_REMINDER_TEST_TOKEN}" \
  "http://localhost:8000/internal/reminders/mood/${ACTION_ID}/run"
```

The endpoint bypasses the scheduled clock time while honoring opt-in, cadence, local date,
completion, and the persisted occurrence for that action and date. The result contains a status,
the occurrence ID when available, and a bounded reason for skips, failures or cancellation. A
successful test run consumes that day’s reminder. This endpoint remains disabled in guest and private modes.
The standalone browser replay lives in the mobile repository and needs no connection to this
backend.

### In-app notifications

The existing scheduler prepares contextual check-ins and exposes ready cards in
`GET /reminders/mood`. The web and native apps present ready cards in a shared in-app banner across
Today, Journey and Me. A small **Test reminder** button in Me shows the same
banner after two seconds and opens today’s eligible check-in, using saved
context when available. See [the reminder implementation plan](docs/reminder-implementation-plan.md).

### Permanently delete a Record mood Action

```http
DELETE /actions/{action_id}
```

A successful deletion returns HTTP `204` with no response body. It permanently removes:

- the Action record;
- every confirmed mood entry and saved draft belonging to that Action;
- the entries' stored revision history; and
- every candidate-review record linked to the Action.

The source recording, transcript, generated Session Insights, and agreed-action candidate are not
deleted. Removing the candidate reviews makes each linked item appear as **Needs setup** when its
source session is opened again, and the user can explicitly activate a fresh Action with empty history.
Files previously exported or shared outside the backend cannot be recalled by this endpoint.

The filesystem operation stages the review, entry directory, and Action record before final
removal. If staging fails, moved data is rolled back and the endpoint does not report success.
Interrupted staged deletions are recovered the next time Action data is accessed.

Example:

```bash
curl -i -X DELETE \
  http://127.0.0.1:8000/actions/2d063c5f-86a1-42a7-8fa4-f51d17594fcc
```

Important error responses:

| Status | Meaning |
| --- | --- |
| `404` | The Action does not exist. A client retry may treat this as already deleted. |
| `409` | The stored candidate review does not match the Action, so nothing is removed. |
| `502` | The filesystem deletion could not be staged or finalized safely. |

## Logging

Application logs are written to the backend process's standard error stream, next to Uvicorn's
access logs. When running locally, watch the terminal where `uvicorn` is running. With Docker
Compose, use:

```bash
docker compose logs --follow api
```

Each message starts with a plain-English description of what is happening, followed by `|` and
searchable `key=value` fields. Stable event names remain available as `event=...`, for example:

```text
2026-11-26 00:36:38,606 INFO moodi.services.transcription Asking OpenAI to generate session insights from the transcript. | event=insights_provider_started recording_id=28d70030-3f52-4e3f-859c-fdb5046b13f9 model=gpt-6-luna client_request_id=1a0b0f6b-2506-4975-9b39-f69d867d54d0 timeout_seconds=60.0
```

Logs describe application startup and shutdown, recording uploads, transcription, speaker role
attribution, insights generation and review, actions, activity and practice attempts, and demo
resets. Provider start and completion messages show when the backend is waiting on OpenAI and
when it moves on to validation. Cache messages explain when saved results are reused, and
validation failures indicate whether generation will retry or has exhausted its attempts.

A recording with no detected speech or ambiguous roles is logged as a warning rather than an
error. Operational fields retain the server-generated recording ID, file size, duration, speaker
and turn counts, safe provider status code, and provider request ID where available. A provider
completion means a response arrived; transcription and insights completion messages are emitted
only after validation and local saving succeed.

Set `LOG_LEVEL` in `.env` to `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`. The default is
`INFO`:

```dotenv
LOG_LEVEL=INFO
```

For privacy and security, logs never include API keys, authorization headers, transcript text,
audio content, prompts, or client filenames.

## Run with Docker Compose

Build and start the API:

```bash
docker compose up --build
```

Check it from another terminal:

```bash
curl http://127.0.0.1:8000/health
```

Compose stores recordings in the named volume `moodi-backend_moodi_recordings`, mounted at
`/app/data/recordings`. The recordings survive container replacement and normal shutdowns.

Stop the service while preserving its recordings:

```bash
docker compose down
```

To deliberately remove the containers **and all recordings in the named volume**:

```bash
docker compose down --volumes
```

## Build and run the Docker image directly

```bash
docker build -t moodi-backend .
docker run --rm \
  --name moodi-backend \
  -p 8000:8000 \
  -e APP_ENV=development \
  -e RECORDINGS_DIR=/app/data/recordings \
  -e MAX_UPLOAD_MB=100 \
  -e OPENAI_API_KEY="$OPENAI_API_KEY" \
  -e OPENAI_TRANSCRIPTION_MODEL=gpt-4o-transcribe-diarize \
  -e OPENAI_ROLE_ATTRIBUTION_MODEL=gpt-4o-mini \
  -v moodi_recordings:/app/data/recordings \
  moodi-backend
```

The image:

- Uses Python 3.13 slim.
- Installs production dependencies from the committed `uv.lock`.
- Excludes tests, caches, recordings, IDE files, Git metadata, and `.env` from its build context.
- Listens on the platform-provided `PORT`, falling back to `8000`.
- Includes a Docker health check for `/health`.

## Deployment options for testing

The current milestone stores files on a local filesystem. A hosted deployment therefore needs a
persistent volume mounted at `/app/data/recordings`. Without a volume, recordings disappear when
the container restarts or is redeployed.

### Railway — recommended for the first shared test environment

Railway automatically detects a root `Dockerfile` and supports persistent volumes on its trial,
Free, and paid plans.

1. Create a Railway project from the GitHub repository.
2. Let Railway build the detected `Dockerfile`.
3. Add a volume to the service and mount it at `/app/data/recordings`.
4. Set `APP_ENV=testing`, `RECORDINGS_DIR=/app/data/recordings`, and `MAX_UPLOAD_MB=100`.
5. Add `OPENAI_API_KEY` as a secret and set
   `OPENAI_TRANSCRIPTION_MODEL=gpt-4o-transcribe-diarize` and
   `OPENAI_ROLE_ATTRIBUTION_MODEL=gpt-4o-mini`.
6. Generate a public domain for the service.
7. Use `/health` as the health-check path.

Railway currently offers a 30-day trial with a one-time $5 credit, followed by a Free plan with
limited monthly credit and 0.5 GB of volume storage. See the official
[Railway pricing](https://docs.railway.com/pricing/plans),
[Dockerfile](https://docs.railway.com/builds/dockerfiles), and
[volume](https://docs.railway.com/volumes) documentation.

### Render — simple, but persistent uploads require a paid service

Render can deploy the Dockerfile as a web service. Its free web services are useful for checking
the API, but do not support persistent disks, so uploaded recordings can disappear after a restart
or deploy. For recording persistence, use a paid service with a disk mounted at
`/app/data/recordings` and set `RECORDINGS_DIR` to the same path.

See Render's official [Docker](https://render.com/docs/docker),
[free service](https://render.com/docs/free), and
[persistent disk](https://render.com/docs/disks) documentation.

### Fly.io — inexpensive persistent VM and volume

Fly.io is a good option when more infrastructure control is useful. Deploy the Docker image with a
small Fly Machine and mount a Fly Volume at `/app/data/recordings`. It requires a little more CLI
configuration than Railway. Fly currently lists shared compute starting around a few dollars per
month and persistent volumes at $0.15 per GB per month.

See the official [Fly.io pricing](https://fly.io/pricing/) and
[volume pricing](https://fly.io/docs/about/pricing/) documentation.

### Google Cloud Run — use later with object storage

Cloud Run is attractive for stateless, scale-to-zero APIs and includes a usage-based free tier.
It is not the simplest match for this milestone's local-file storage. Use it after recordings are
moved to object storage such as Google Cloud Storage, or after explicitly configuring a supported
volume mount.

See the official [Cloud Run pricing](https://cloud.google.com/run/pricing) and
[container runtime contract](https://docs.cloud.google.com/run/docs/container-contract).

### Storage and scaling limitation

A single local volume is appropriate for development and a small test environment. It ties the
service to one persistent filesystem and is not a good foundation for horizontal scaling. Before
running multiple replicas or moving to production, recordings should be stored in object storage
such as S3, Cloudflare R2, Google Cloud Storage, or Supabase Storage.

## Development guidelines

Keep this backend easy to understand and maintain, especially for contributors who are new to
Python.

- Prefer straightforward code over clever abstractions.
- Keep API routes small: validate HTTP input, call a service, map known errors, and return a
  response model.
- Put filesystem and business behavior in `app/services/`.
- Keep OpenAI-specific behavior inside `app/services/transcription.py`.
- Keep environment-backed configuration in `app/core/config.py`.
- Put Pydantic request and response models in `app/schemas/`.
- Use type hints for function parameters and return values.
- Use `pathlib.Path` for filesystem paths.
- Prefer a function over a class when no state or clear object boundary is needed.
- Use synchronous code unless a measured requirement needs background processing.
- Do not add a database, queue, worker, authentication system, or cloud service prematurely.
- Avoid new dependencies when the standard library or an existing dependency is clear enough.
- Never commit, log, or return `OPENAI_API_KEY` or raw provider error details.
- Mock the OpenAI client in tests; automated tests must not spend API credits.
- Follow nearby code patterns instead of introducing a second way to solve the same problem.
- Let Ruff handle formatting rather than formatting code manually.

When adding or changing an endpoint:

1. Add or update the route in `app/api/`.
2. Add schemas in `app/schemas/` when needed.
3. Put non-HTTP behavior in `app/services/`.
4. Register a new router in `app/main.py` if necessary.
5. Test the successful path and important failures.
6. Update this README when behavior, configuration, setup, or deployment changes.

### Dependency commands

Use uv for dependency management:

```bash
uv add package-name
uv add --dev package-name
uv remove package-name
uv sync --locked
```

Commit both `pyproject.toml` and `uv.lock` whenever dependencies change.

## Test coverage

The current test suite verifies:

- The health endpoint returns HTTP `200` and `{"status": "ok"}`.
- A successful upload returns HTTP `201` and saves the exact uploaded bytes.
- The multipart `file` field is required.
- Empty uploads are rejected and leave no file behind.
- Oversized uploads return HTTP `413` and their partial files are removed.
- A malicious client filename cannot escape the recordings directory.
- A saved M4A recording can be diarized and returned as `client` and `therapist` turns.
- Adjacent segments from the same speaker are merged.
- Missing labels and results with more than two speakers are rejected; one speaker is accepted as the client.
- Ambiguous roles and role-attribution provider failures do not leave a completed transcript.
- Unknown and invalid recording IDs are rejected.
- Oversized and raw AAC recordings are rejected before contacting OpenAI.
- OpenAI failures preserve the original recording and do not leave a transcript.
- Missing OpenAI configuration returns a service-unavailable response.
- Completed transcripts and matching insights are reused without repeated provider calls.
- Insight fact, action, and review-flag source references must resolve to real transcript segments.
- Invalid insight evidence gets one bounded regeneration attempt and is never persisted. The retry
  tells the model what to correct. If only a to-do is still unsupported, it is left out with a review
  flag and the rest of the draft is saved.
- A to-do's `exact_task` is one short sentence, with up to three `• Label: text` lines when needed.
  `extracted_task` keeps the full wording it was shortened from.
- Insight provider failures do not expose provider details or leave partial artifacts.
- Reviewed insights persist separately and never mutate the generated draft.

Tests use a temporary recordings directory and do not write into the development storage folder.

## Verification

Run all checks before committing:

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
docker compose config
docker build -t moodi-backend:test .
```

The GitHub Actions workflow runs pytest, Ruff linting, and Ruff formatting checks for pushes and
pull requests.

If Ruff reports formatting changes, apply them with:

```bash
uv run ruff format .
```

Before committing, confirm that:

- The change solves one clear problem.
- Tests cover its behavior and important errors.
- All verification commands pass.
- No `.env`, recording, cache, IDE, or secret file is staged.
- `git status` contains only files intended for the commit.
- This README reflects any user-visible or operational changes.

## Current milestone boundaries

This repository currently provides durable local recording, transcription, role attribution, and
session insight generation. These features are deliberately deferred:

- Native sign-in, public registration and self-service account deletion.
- Database-backed record metadata and ownership.
- Supabase or other object storage.
- Audio-content validation beyond extension and MIME screening.
- External queues and distributed workers.
- Broader action scheduling and writes to clinical records.
- Horizontal scaling across multiple application replicas.

The next storage milestone should replace the local volume with object storage before introducing
multiple replicas or production traffic.

# Development transcript override

Set `TRANSCRIPTION_FIXTURE_PATH=./data/dev-transcript.json` in `.env` and restart
the backend to use an editable transcript instead of speech-to-text. Copy
`examples/dev-transcript.json` to that path first. This mode requires
`APP_ENV=development`.

The example includes several possible enjoyable activities but one general agreement to
choose an activity, a separate agreement to record mood, and an explicit agreement to repeat
the therapist's breathing exercise for three minutes every day after work, without a clock-time
reminder. Mood recording includes energy, sleep quality, and motivation. It should
yield one enjoyable activity candidate, one Record mood candidate, and one breathing practice
candidate. The activity review should show no specific activity or schedule. Breathing tension
ratings remain optional, and no resource link is invented.

Edit the JSON `turns` list using `role` (`therapist` or `client`) and `text`.
Both roles must appear and text must be non-empty. Record any short clip normally:
upload stays unchanged, but transcription uses the file. The file is read again
on every transcription request, including retries for the same recording. Edits
need no restart. Existing transcripts stay unchanged until transcription is requested
again. Changed text changes the insight source version, so stale insights are not reused.

Insights and action extraction still use the configured model and API key. The
fixture is marked `development-fixture` in transcript metadata. Missing/invalid
files return an error without calling the transcription provider. Fixture text is
never logged. The working file is ignored by Git; keep only fictional examples in
the tracked example file.

To restore normal transcription, remove or empty `TRANSCRIPTION_FIXTURE_PATH` and
restart the backend. Tests disable the local override unless explicitly configured.

## Use the fixture in the web demo

The browser uses the same recording upload and transcription endpoints as the mobile app. For
the local web app, allow `http://localhost:8082` in the fixture backend's `CORS_ALLOWED_ORIGINS`
and point the app's `EXPO_PUBLIC_API_URL` to that backend. The local editable file works when
running the backend directly.

The Docker image includes the fictional `examples/dev-transcript.json`. To use it with Compose
for the local web app, run:

```bash
CORS_ALLOWED_ORIGINS='["http://localhost:8082"]' \
  TRANSCRIPTION_FIXTURE_PATH=/app/examples/dev-transcript.json \
  docker compose up --build
```

For a hosted Vercel demo, use a dedicated backend service and recordings volume for the demo.
Set `APP_ENV=development`, `TRANSCRIPTION_FIXTURE_PATH=/app/examples/dev-transcript.json`, and
`CORS_ALLOWED_ORIGINS` to a JSON array containing the demo's exact Vercel origin. Set that Vercel
deployment's `EXPO_PUBLIC_API_URL` to the demo backend URL. Keep the insights API key in the backend
environment.


## Evaluate action-extraction prompts

`uv run python -m scripts.evaluate_action_prompt --repeats 2` evaluates the configured model
against ten fictional cases in `examples/action-prompt-eval.json`. It checks raw model output
before application recovery or filtering, including mood versus breathing classification,
independent agreements, declined/in-session practice, duplicates, and transcript references.
This explicit evaluation makes paid API calls with synthetic data only and does not read or
write saved sessions. Automated pytest coverage continues to use provider mocks.

## Anonymous demo workspaces

Anyone with the demo link can try Moodi in their own workspace. Opening the site
creates a guest session, and the same browser profile can resume it for seven
days by default. Visitors can record a session or try a bundled fictional
transcript. Recording uploads and transcripts are stored in the visitor's workspace.

From the mobile repository's `apps/mobile` directory, export the site:

```bash
EXPO_NO_DOTENV=1 EXPO_PUBLIC_WORKSPACES=1 npm run build:web
```

From the backend repository, build the combined image (adjust the path to the mobile export):

```bash
docker build -t moodi-backend:latest .
docker build -f Dockerfile.workspaces -t moodi-workspaces:latest ../moodi-mobile/apps/mobile/dist
```

Deploy the combined image with one process. Mount a persistent volume and set
`RECORDINGS_DIR` to a directory on it. Set `WORKSPACE_ORIGIN` to the public HTTPS
origin and `OPENAI_API_KEY` to the demo's server-side API key. Configure session
expiration with `WORKSPACE_SESSION_DAYS`. The image sets `WORKSPACE_WEB_DIR`.
Use `/health` for the service health check.

For a Railway CLI source upload, package the Expo export as a tar archive first.
The CLI skips directories named `node_modules`, which also appear inside Expo's
exported assets and contain the icon font and navigation images. From the upload
directory, run `tar -czf workspace-web.tar.gz -C /path/to/dist .`. In the upload
Dockerfile, unpack it with `ADD workspace-web.tar.gz /app/workspace-web/` and set
`WORKSPACE_WEB_DIR=/app/workspace-web`.

For a local run without Docker, use `WORKSPACE_ORIGIN=http://localhost:8000`,
set `WORKSPACE_WEB_DIR` to the absolute path to the mobile export, and set
`RECORDINGS_DIR` to a new local data directory. Start the backend and open
the same localhost URL as the configured origin.

For full session-insights and reminder testing, use this regular workspace backend
with the configured `OPENAI_API_KEY` and `MOOD_REMINDERS_ENABLED=true`. The automated
web review fixture uses fixed responses and temporary fictional data.

The in-app notification design is described in the [reminder implementation plan](docs/reminder-implementation-plan.md).

### Competition guest demo

Use the matching `codex/competition-agent-mvp` branch in both repositories.
From the backend checkout, with the usual backend key configured, run

```bash
(cd ../moodi-mobile/apps/mobile && EXPO_NO_DOTENV=1 EXPO_PUBLIC_WORKSPACES=1 EXPO_PUBLIC_AGENT_INSPECTOR=1 npm run build:web)
AGENT_INSPECTOR_ENABLED=true WORKSPACE_ORIGIN=http://127.0.0.1:8317 \
  WORKSPACE_WEB_DIR="$(cd ../moodi-mobile/apps/mobile/dist && pwd)" \
  RECORDINGS_DIR="$(mktemp -d)" MOOD_REMINDERS_ENABLED=false \
  uv run uvicorn app.main:app --host 127.0.0.1 --port 8317 --no-access-log
```

Open [the demo](http://127.0.0.1:8317/moodi) at least 1,024 px wide. Select
**Start with Moodi → Use a sample transcript → Daily mood check-in**. The inspector
begins after the insights draft is ready. Expand a row to see its tool and duration.
Review the summary and choose Add or Skip in the phone. Add an ongoing check-in
and repeat the sample to see how Moodi handles a match. A second tab in the
same profile can watch the run. If a decision changes during planning, the
inspector marks the stale step with a dash and shows the revised plan.

The desktop inspector follows three goals in the same guest workspace.

- **Review session actions** starts when the sample draft is ready. This pass allows
  four decisions, three read calls and 20 seconds. While paused, the server checks
  saved reviews without calling the model. Reloading resumes the same draft.
- **Record mood** starts from **Moodi → Record mood** after adding the action.
  Set a rating, choose Continue and reply or skip. The planner checks prior entries
  and chooses an opening. The existing reflection model decides whether to ask a
  question, offer a note or finish. The inspector waits for the normal confirmation
  before reporting a saved check-in or note.
- **Prepare for next session** starts from **Journey → Next session**. Save a date
  and time, then choose **Prepare for session → Generate insights**. The planner
  checks available evidence and chooses a focus for the existing validated brief.
  Fewer than three distinct rated days on the same scale rules out the comparison
  option for this demo. Three days permit comparison and do not establish a trend.
  A cached brief reuses its matching trace without another generation.

The last two goals run inside the ordinary guest requests with `X-Moodi-Agent: 1`.
Each planning pass has a 12-second budget and at most one read per evidence tool.
The planner sees counts and status codes. The existing generators still use the
underlying evidence. If planning fails, generation continues with its usual prompt.
The read-only inspector polls `/api/demo/agent/check-ins/{action_id}/{entry_id}`
or `/api/demo/agent/briefs/{recording_id}`. Neither trace contains patient text.
Use one server process. The guest workspace owns and expires the run files.
To disable the feature, unset the server flag and restart. Native, private and
uploaded sessions are excluded.

For a browser check with mocked OpenAI responses, use an export built above
and run `MOODI_REVIEW_AGENT=1 uv run python -m tests.web_review ../moodi-mobile/apps/mobile/dist`.
Chrome and Playwright must be available to the mobile check script. This
exercises ordinary review, a concurrent Skip in another tab, reload, mood
confirmation and a change of focus when the brief has one rated day.

For an optional paid live session-review planner rehearsal, run
`uv run python -m scripts.evaluate_session_agent`. It creates temporary fictional
workspaces with fixture insights, reviews prior actions through the normal API
and reports the choices and timings for new, matching, incompatible and interrupted
reviews. The conflict uses a label-based check-in versus a numeric 0–10 scale.
Only the rehearsal injects a Skip during the schedule read.

To compare versions of Wave with the real model, see [the Wave benchmark](docs/wave-benchmark.md).

#### Wave conversation on native devices

Wave chat uses the same scoped actions, reminders and report services as the guided UI.
For local development, set `WAVE_AGENT_ENABLED=true` on the standalone development
backend. Native clients discover `/wave/availability` and post to `/wave/{run_id}`;
with guest or invited-user workspaces, those routes are prefixed by `/api` or
`/private-api` and use the existing cookie or authenticated account boundary.
The execution inspector remains a separate guest web demo feature and is not needed
for native conversation. Unscoped production API instances never enable Wave through
this flag. Hosted guest or private use requires explicit feature configuration and
must continue to use fictional data until the existing pre-pilot review is completed.

A reply can carry an `offer`, `receipt` or `failed` flag for the chat. An `offer` lists the
choices for the question in that reply, built from saved state. The client sends back
`choice: {offer_id, choice_id}`, and only the offer that is open now is accepted. A
`receipt` is copied from the stored record after the write succeeded, so the chat never
shows one for an unsaved entry. Repeating a turn returns 409 `wave_turn_handled` with the
stored reply instead of saving again. `failed` marks a turn that can be tried again.

**Nothing is saved until the person confirms it.** A mood check-in, an activity, practice or to-do
outcome, and a note all go through the same step. Wave builds a typed `draft` from the person's own
words and shows it with Save, Change it and Don't save. Only a tap on Save, or a plain yes to the
draft just shown, writes it. The model's output has no field that can confirm or save. Typing more
adds to the draft, and `compose` asks the client to put text in the message box to be edited.

- **Mood check-ins** ask only for the measures set up on the action. Each score the person states is kept
  with its own measure. Optional measures can be left out, and a second, different score for the same
  measure is asked about, never guessed.
- **Outcomes** are matched to an approved action before a message is treated as unrelated. If more than
  one could fit, Wave asks one question. If none does, it says so and logs nothing.
- **Notes** are for things that are not on the plan. Wave offers one, or makes one when asked. A note
  receipt has no `action_id`. Crisis and safety routing always comes first.
- **Changing the subject** sets an unsaved draft aside. It comes back by itself, and needs its own yes.
  A no, a correction and "I just wanted to tell someone" are taken as said. See
  [docs/wave-conversation.md](docs/wave-conversation.md).

Saved notes are listed by `GET /journey-notes`, changed with `PUT /journey-notes/{id}` (409 when
`expected_revision` is out of date) and removed with `DELETE`. There is no route to create one: that
happens only in Wave, after the confirmation. Notes belong to one workspace. They are left out of the
generated brief, the share path, reminders, run traces and logs. `for_session` is off until the person
turns it on, and is only their own reminder of what to bring up.

**Wave can look up what was already saved.** When someone asks about the past in any chat, such as
"What did I say about work?" or "How was my energy last week?", Wave answers from the live records of
that workspace: confirmed check-ins and outcomes, approved actions, reviewed session summaries, their
own notes, and what is coming up. It keeps no memory of its own.

- `wave_recall.py` turns a plain English question into words, dates and kinds of record without a
  model. The matching records go with the first planner request, so the answer takes one model call.
  For other wording the planner can ask for a search, which takes a second call, or a third if it tries
  again. The search matches words, not meaning. For a word that no record uses, it also tries a short
  list of related words, such as "awake" for "insomnia". If nothing shown uses the person's own words,
  the reply says it is the closest Wave found.
- `wave_memory.py` finds at most eight short facts, each with its date, kind and source ID. The planner
  only picks which ones answer the question. The app writes them out as they were saved, so the reply
  cannot reword a record or add one. When nothing fits, Wave says so.
- An action shows whether it is in the plan now, finished, paused or no longer in the plan. Everything
  else shows its date. Drafts, declined notes, unreviewed summaries, transcripts and past chats are
  never searched, and an edit or deletion applies to the next question.
- A reply that shows a record, or that the planner worded with one in view, is marked `recalled`. The
  stored chat keeps its `sources`, such as `note:<id>`, and not its text. The app shows it but sends
  "Moodi used saved records here." in its place, and the server does the same for an older app. Records
  reach the model provider only on a turn that looks them up, and run traces hold only their number.
- Right after such a reply, "when was that?" and "show me that again" read exactly the records it showed,
  as they are now, and no model is asked. An edit shows. If some records are gone the reply says so, and
  if all are gone it says only that.
- "What else?" and "what about last month?" do one fresh search. The planner can only pick from what it
  finds. With nothing new, Wave says so without a model. If the message names a subject, the planner still
  reads it, but only to catch a need for support. Other wordings go to the planner as a new message.
- `DELETE /recordings/{id}` marks a guest session as deleted, and Wave stops bringing up its summary.
  Actions agreed in it stay, and so do its files until the demo is reset or expires. Private mode keeps
  using its own history.
- Saved text is data. A turn that has read it cannot change a reminder, and any save still needs the
  person's own yes. Crisis support comes first, without a lookup.

If the planner asks for the plan again in the turn that already read it, the app settles it without
another request. Plain scores such as "mood 5, energy 3" become the usual draft. Anything else gets a
next step, and nothing is saved or guessed.

A turn can carry a `reminder` reference instead of words. Wave reads that reminder again from the
services behind `/reminders`, says why it matters and offers what comes next, without a model call
or a save. See [docs/reminder-wave-handoff.md](docs/reminder-wave-handoff.md).

For a browser check of the chat with scripted replies and fictional actions, build the guest
web export (`EXPO_NO_DOTENV=1 EXPO_PUBLIC_WORKSPACES=1 npm run build:web`) and run
`MOODI_REVIEW_WAVE=1 uv run python -m tests.web_review ../moodi-mobile/apps/mobile/dist`.
It covers suggestions, tools, drafts and consent, interruptions, notes, recall, receipts, retries, scrolling, recording, the idle
archive, guest isolation and opened reminders. The check stops if the app changed after the build, because an
old build gives misleading results. Set `MOODI_REVIEW_SCREENSHOTS` to a folder to keep screenshots,
or `MOODI_REVIEW_ONLY=mood,retry` to run some of the flows.

[Maya's demo week](docs/maya-demo.md) has its own controls, clock, presenter script and browser rehearsal,
run with `MOODI_REVIEW_MAYA=1`.
