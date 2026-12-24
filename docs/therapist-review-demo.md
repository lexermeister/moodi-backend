# Moodi fictional therapist review

A guest can share a reviewed fictional summary and confirmed actions through a temporary
link. Someone in a separate browser opens the link, reads the version the guest shared,
and confirms **Approve** or **Reject**. The result appears in the patient's session
review. After a rejection, the guest can revise their summary or action schedule, review
the current version, and share a new link.

- Links are valid for up to 24 hours and end with the guest workspace. Replacing or
  revoking a link ends access immediately. A saved decision stays visible for its
  current version after link expiry or revocation.
- The server checks the active workspace, bundled transcript and both patient reviews.
  Guest recordings and private accounts are ineligible. Guest-entered wording stays in
  the workspace. The demo supports revisions such as removing a summary point and
  updating an action schedule or due date. To share a summary with custom wording,
  first restore sample wording or remove that point.
- A reviewer sees the reviewed points and the actions the patient added, with their
  instructions and schedules. The backend stores the unguessable link token's hash
  and its snapshot and decision in the guest registry. The URL fragment keeps the raw
  token out of request URLs. Keep review headers and response bodies out of proxy and
  telemetry logs. Browser history and the clipboard can retain the link.
- Patient action activation and reminders stay independent of the fictional decision.
  The existing PDF endpoint and download implementation remain available outside
  the enabled fictional sharing flow. The reviewer has no verified identity.

## Design roles

The patient panel uses Moodi's shared typography, card and button components.
**Share with therapist** and **Share review link** use the primary treatment. **Copy review link**
is primary when the device has no share sheet. **Replace review link** is secondary,
**Revoke link** is destructive, and
**Refresh review status** is tertiary. Decisions use a text label as well as a status color.

The backend-served page uses the same reading palette and scale as
`moodi-mobile/apps/mobile/src/ui/theme.ts` and `apps/mobile/DESIGN.md`.
Keep the grouped patient snapshot and the separate therapist decision area. Apply the page
role to the title, section roles to panel headings, the card role to topics and action
titles, body to shared text, secondary to the prompts, caption to schedule metadata,
and label to controls. Approve and the dialog confirmation use lavender with dark text.
Reject is secondary and Cancel is tertiary. The snapshot entrance follows the browser's
reduced-motion setting.

When a Moodi role changes, update the corresponding CSS in
`app/assets/therapist_review/review.css`. The paired Chrome runner imports the mobile
theme and checks the served CSS values and rendered text and controls. It also exercises
both panels at 320, 400 and 1120 CSS pixels, larger text, 200% CSS zoom, keyboard focus,
both confirmation decisions, and recovery from a failed status request. The check uses
desktop Chrome with a resized viewport. Hardware keyboards and native device text
scaling require device verification.

## Checkouts

Both local branches are named `codex/therapist-approval-demo` and are in sibling
worktrees under `Moodi-Ai Agent/therapist-approval-demo`.

| Checkout | Fetched base SHA |
| --- | --- |
| `moodi-backend` | `50374d33d58d92ac1d0af0d7a71c02274a82a088` |
| `moodi-mobile` | `1be6d031d9db80a235a09fbbf9120f9b82de11e7` |

## Run and test locally

Use Python 3.13+, uv, Node 24 and Chrome. From the feature backend checkout:

```sh
uv sync --locked
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .

WEB=../moodi-mobile/apps/mobile
(cd "$WEB" && npm ci && npm test && npm run typecheck && npm run lint)
(cd "$WEB" && npm run doctor)
(cd "$WEB" && EXPO_NO_DOTENV=1 EXPO_PUBLIC_WORKSPACES=1 EXPO_PUBLIC_PRIVATE_ACCESS=1 \
  EXPO_PUBLIC_SUPABASE_URL=https://auth.example.invalid \
  EXPO_PUBLIC_SUPABASE_PUBLISHABLE_KEY=sb_publishable_fictional npm run build:web)

BROWSER_TOOLS=$(mktemp -d)
npm install --prefix "$BROWSER_TOOLS" --ignore-scripts --no-audit --no-fund playwright@1.66.0
NODE_PATH="$BROWSER_TOOLS/node_modules" MOODI_REVIEW_THERAPIST=1 MOODI_REVIEW_PORT=4188 \
  uv run --locked python -m tests.web_review "$WEB/dist"
```

The runner uses port 4188 alongside the port 4187 preview, a temporary data directory,
and the bundled **Low mood** transcript.
It substitutes a deterministic response for the AI provider. The Expo export, workspace
authentication, reviewed artifacts, link routes and SQLite decisions run normally.
The browser check covers both decisions, two confirmed actions, patient reload,
a stale summary, link replacement and revocation. API tests also cover expiry,
workspace expiry and reset, wrong-workspace management, incomplete reviews,
real recordings, private and standalone mode, concurrent decisions, and schedule changes.

To walk through it yourself, run this from the backend checkout and leave it running:

```sh
MOODI_REVIEW_THERAPIST=1 MOODI_REVIEW_SERVE=1 MOODI_REVIEW_PORT=4187 \
  uv run --locked python -m tests.web_review ../moodi-mobile/apps/mobile/dist
```

1. Open [the patient web entry](http://127.0.0.1:4187/moodi) and choose **Try the demo**.
2. Select **Start with Moodi**, **Use a sample transcript**, and **Low mood**.
3. Open **Review summary draft**, mark the summary reviewed, and add the two proposed actions.
4. Click **Share with therapist** to create the link and open the device share sheet where
   supported. **Share review link** can reopen it if the browser needs a fresh tap. Use
   **Copy review link** to paste into a private window or separate browser profile. The
   review page is [on the same local backend](http://127.0.0.1:4187/therapist-review).
5. Confirm a decision and return to the session or select **Refresh review status**.
   To try a new decision, remove a summary point, save and mark it reviewed, then share again.

The share sheet offers the apps installed on the device. The patient chooses the app
and recipient and sends the message there. The review page serves a generic Moodi title,
description, and 1200 × 630 PNG as Open Graph metadata. The image is the same for all
reviews. The metadata uses the configured guest origin, and the public image URL ends in
`/therapist-review/preview.png`. The preview includes no snapshot text or token. Remote
recipients and preview fetchers need a reachable HTTPS demo origin. The local fixture
verifies the share API call, retry, cancellation, metadata, and image response. It uses
a simulated share sheet and does not send a WhatsApp message or email.

Stop the fixture with Ctrl+C. The local port is reachable only on the test machine.
For a normal development server with configured AI, export with
`EXPO_PUBLIC_WORKSPACES=1`, set `WORKSPACE_WEB_DIR` to the export's absolute path,
`WORKSPACE_ORIGIN` to the browser origin, set `THERAPIST_REVIEW_DEMO_ENABLED=true`,
and use disposable guest storage. The flag defaults to off. The feature uses the
existing single-process filesystem storage model and has no multi-worker validation.
Run one Uvicorn worker with `--no-access-log`.

Live provider output, native clients and remote hosting were outside the browser test.
Expo Doctor reports the SDK dependency alignment check on these base lockfiles
(19/20 checks, 22 packages flagged). The demo does not require opening any production service.
