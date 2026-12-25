# One Moodi link for guests and invited users

**Guest and invited-user preview for fictional data only.** Enable private access only after
validating the dedicated Auth project, private service, and storage volume.
The existing Vercel `/moodi` export inspected on 17 December 2026 had guest workspaces
compiled off and pointed at Railway. It does not give each visitor an isolated account.
This change makes no attempt to assign ownership of any previous data.

## What to review together

Use the same commit of this FastAPI repository for two processes. Use one Expo web export.
The existing hosted demo can stay on its tested release until a separate staging review passes.

| Public path on the same HTTPS origin | Destination | Identity and storage |
| --- | --- | --- |
| `/`, `/moodi`, SPA routes and assets | Expo export on the workspace service | Welcome page with **Try the demo** and **Sign in** |
| `/api/*` | Guest service with the original path | Existing secure HttpOnly cookie and workspace header, SQLite guest registry and expiring guest directories |
| `/private-api/*` | Private service with the original path | Bearer token verified with the configured Supabase Auth project, confirmed email, non-anonymous user and UUID on a server allowlist |
| `/health` on each service | Internal health probe | Process status only |

A guest can record or select the existing fictional transcripts. The guest service needs no
Supabase settings or network access to Supabase. The private client loads Auth only when
requesting an email code. There is no import or conversion of shared records, guest cookies,
localStorage or IndexedDB into private history. **Exit demo** keeps the guest workspace.
**Restart demo** replaces only the current guest workspace. **Sign out** leaves the private
account and drops page state. Reloading the private page also requires another code.

Private middleware authenticates before request body processing, including uploads. The
only exception is health. Each request asks the configured project's
`GET /auth/v1/user` for the signed-in user and selects server services under that UUID.
Tokens, email strings and editable profile metadata never become directory names.
The session endpoint confirms that the browser and backend agree on the UUID. A rejected
token, absent invitation or provider outage fails closed. There is no automatic fallback to a
guest. Private requests omit cookies and refuse redirects. No demo session, reset, transcript
fixture or sample routes are mounted in private mode. Reminder generation defaults to disabled.
The internal test trigger remains disabled there. Existing actions, reviews, entries, reminders, attempts,
pre-session insights, PDF exports and recording processing all use the same owner-bound services.

## Reproduce locally without real keys

Use clean sibling checkouts of the paired branches, Python 3.13+, uv, Node 22+ and installed
Chrome. Run from the backend root, with no application secrets or production environment
variables loaded. The tests create temporary data, intercept Auth in the browser and FastAPI,
use mocked AI responses and ask Chrome for simulated audio. The runner binds an ephemeral
loopback port, starts both ASGI apps and shuts them down after the checks.

```sh
uv sync --locked
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
WEB=../moodi-mobile/apps/mobile
(cd "$WEB" && npm ci && npm test && npm run typecheck && npm run lint)
(cd "$WEB" && npm run doctor)
TOOLS=$(mktemp -d)
npm install --prefix "$TOOLS" --ignore-scripts --no-audit --no-fund playwright@1.66.0
export NODE_PATH="$TOOLS/node_modules"

# Original workspace build, with all private and Supabase variables unset
(cd "$WEB" && EXPO_NO_DOTENV=1 EXPO_PUBLIC_WORKSPACES=1 npm run build:web)
MOODI_REVIEW_DEMO_ONLY=1 uv run --locked python -m tests.web_review "$WEB/dist"

# Combined entry with fictional values only
(cd "$WEB" && EXPO_NO_DOTENV=1 EXPO_PUBLIC_WORKSPACES=1 EXPO_PUBLIC_PRIVATE_ACCESS=1 \
  EXPO_PUBLIC_SUPABASE_URL=https://auth.example.invalid \
  EXPO_PUBLIC_SUPABASE_PUBLISHABLE_KEY=sb_publishable_fictional npm run build:web)
uv run --locked python -m tests.web_review "$WEB/dist"
```

The two browser runs exercise the actual web entry at `/moodi`. Keep this runner local.
It must never point to a deployed environment. Expo Doctor reported 19/20 checks and
22 package version mismatches on both the base and feature branches. npm audit reported the
same 14 findings on both lockfiles, including one high and one critical. Triage before staging.
Avoid a broad SDK or dependency upgrade in the demo release.

## Staging setup for an approved future test

1. **Auth project.** Create a dedicated staging project in an approved region. Enable email
   authentication. Disable [Allow new users to sign up](https://supabase.com/docs/guides/auth/general-configuration),
   anonymous sign-ins and unused providers. Use only the staging HTTPS site URL and allowlisted
   redirect URLs. Configure [custom SMTP](https://supabase.com/docs/guides/auth/auth-smtp)
   with an approved test sender. Use the Magic Link template with
   [`{{ .Token }}`](https://supabase.com/docs/guides/auth/auth-email-templates) and no login link.
   Set a six-digit code, a short expiry, resend limits and abuse controls. The web client calls
   [email OTP](https://supabase.com/docs/guides/auth/auth-email-passwordless) with
   `shouldCreateUser: false` and verifies with type `email`.
2. **Invitation.** An authorized project admin pre-creates each approved test user under
   Authentication → Users using an email address under tester control. Use a confirmed
   staging identity and complete a real OTP round trip before evaluating access. Record the
   resulting Auth UUID in `PRIVATE_USER_IDS`. Restart the private process to apply changes.
   Deny access by removing the UUID and restarting, then revoke the account's sessions.
   Do not repoint an existing UUID folder to a new account. Recreating the same email can
   yield a different UUID. Neither client nor API requires a service role or secret key.
3. **Storage.** Give the two services distinct writable persistent volumes with separate
   service identities. Neither should be able to mount or read the other's volume. Prepare
   a new empty directory on the private mount, e.g. `/mnt/private/moodi`, owned by the private
   service with mode `0700`. Verify the mount independently before starting and after redeploy.
   The server requires an existing absolute directory. It marks a new empty location with
   `.moodi-private-v1` bound to the Auth project URL. An unmarked nonempty directory or a
   changed project is rejected. Verify persistence separately from the marker check.
   Keep data outside the web root. Never copy any old installation's files into it.
4. **Guest process.** Use the existing [workspace instructions](../README.md#anonymous-demo-workspaces)
   and the combined Expo export below. Set `WORKSPACE_ORIGIN=https://staging.example.invalid`
   to the actual external origin, `WORKSPACE_WEB_DIR=/app/workspace-web`,
   `RECORDINGS_DIR=/mnt/guest/moodi`, and `WORKSPACE_SESSION_DAYS=7` or the existing
   expiration setting. Leave private variables unset. Keep the existing recording
   and AI settings on this target. Use a dedicated server-side AI key if approved.
5. **Private process.** Use the same backend image with the command below. Run one worker
   per volume. Replace every placeholder in the following example before staging. Leave
   `WORKSPACE_ORIGIN`, `WORKSPACE_WEB_DIR`, `TRANSCRIPTION_FIXTURE_PATH`,
   `MOOD_REMINDER_TEST_TOKEN` and `CORS_ALLOWED_ORIGINS` unset. Use a separate server-only
   `OPENAI_API_KEY` only after provider use has been approved. Recording summaries require it.

```dotenv
APP_ENV=staging
PRIVATE_MODE=true
PRIVATE_DATA_DIR=/mnt/private/moodi
PRIVATE_USER_IDS=["00000000-0000-0000-0000-000000000001"]
SUPABASE_URL=https://project-ref.supabase.co
SUPABASE_PUBLISHABLE_KEY=sb_publishable_replace_me
DEMO_TRANSCRIPTS_ENABLED=false
MOOD_REMINDERS_ENABLED=false
```

For a separate fictional reminder test, set `MOOD_REMINDERS_ENABLED=true` and restart the private
service. The background worker enumerates existing action storage for `PRIVATE_USER_IDS` and
uses each eligible user's explicitly enabled schedule. It requires no browser connection or saved
access token. Removing a UUID from the allowlist and applying the configuration also stops that
account's background processing. Supabase session revocation continues to block authenticated
requests. Remove the invitation from the server allowlist as well when background access must end.
Keep the internal test token unset and use a scheduled time shortly ahead for private-mode testing.

```sh
uvicorn app.main:create_private_app --factory --workers 1 --host 0.0.0.0 --port "${PORT:-8000}" --no-access-log
```

6. **Web export.** From the mobile repository's `apps/mobile` directory use the combined
   build command above with the actual staging project URL and publishable key. Expo public
   variables are visible to visitors. Never put a privileged key in the client. Leave
   `EXPO_PUBLIC_API_URL`, `EXPO_PUBLIC_REMINDER_DEMO` and `EXPO_PUBLIC_DEMO_TRANSCRIPTS` unset.
   Rebuild whenever project settings change.
7. **Routing.** Terminate TLS at a trusted same-origin proxy. Route `/private-api/` before
   the SPA fallback. Preserve paths, request methods, response headers and multipart bodies.
   Strip cookies and forward Authorization only to private. Keep Origin, cookies, Set-Cookie
   and the workspace header for guest requests. Disable API caching, request body logging
   and sensitive URL/header logging. Configure upload size, timeouts for synchronous processing,
   TLS to upstreams where applicable, rate limits, and a restrictive content security policy.
   Never fall back to a shared backend on error. Block direct external access to upstreams.

### Railway upload contexts

Deploy the private service first. Attach its dedicated volume at `/app/private-data`, set
`PRIVATE_DATA_DIR=/app/private-data/moodi`, and use `deploy/railway/Dockerfile.private` and
`deploy/railway/private.railway.toml` as the upload root's `Dockerfile` and `railway.toml`.
Include `start-private.sh` beside them so the container prepares the mounted account directory.
The private service needs no public domain.

The existing guest service uses `deploy/railway/Dockerfile.workspaces` and
`deploy/railway/workspaces.railway.toml` as its upload root's `Dockerfile` and `railway.toml`.
It also needs the adjacent `Caddyfile`, `start-workspaces.sh` and an archive of the combined
Expo export named `workspace-web.tar.gz`. Set `PRIVATE_API_UPSTREAM` to the private service's
internal HTTP address and port. Keep the existing guest volume and `WORKSPACE_ORIGIN`.

From the backend repository, package the two upload directories without local data or secrets:

```sh
RELEASE_DIR=$(mktemp -d)
WEB_DIST=/absolute/path/to/the/combined/expo/export
mkdir -p "$RELEASE_DIR/private" "$RELEASE_DIR/public"
for target in private public; do
  git archive HEAD app examples/dev-transcript.json pyproject.toml uv.lock Dockerfile \
    | tar -x -C "$RELEASE_DIR/$target"
done
cp deploy/railway/private.railway.toml "$RELEASE_DIR/private/railway.toml"
cp deploy/railway/Dockerfile.private "$RELEASE_DIR/private/Dockerfile"
cp deploy/railway/start-private.sh "$RELEASE_DIR/private/"
cp deploy/railway/workspaces.railway.toml "$RELEASE_DIR/public/railway.toml"
cp deploy/railway/Dockerfile.workspaces "$RELEASE_DIR/public/Dockerfile"
cp deploy/railway/Caddyfile deploy/railway/start-workspaces.sh "$RELEASE_DIR/public/"
tar -czf "$RELEASE_DIR/public/workspace-web.tar.gz" -C "$WEB_DIST" .
```

Upload each directory with `railway up <directory> --path-as-root`, targeting the corresponding
existing project, environment and service. Check the private deployment's health before deploying
the public service. Recheck the original public URL and an existing guest cookie after cutover.

## Data and the pre-pilot gate

- **Guest.** Default expiry is seven days. The server removes expired directories on a
  maintenance pass once requests finish. Browser-local copies can remain after cookie
  expiry or rotation. A shared browser profile shares a guest workspace. Use fictional samples.
- **Private.** Audio uploads, transcripts, generated summaries, revisions, actions,
  attempts, reminders, check-ins, the next appointment and a current note stay on the
  private filesystem. The library is reconstructed from server artifacts on sign-in.
  Audio is retrieved on demand. The server keeps private history indefinitely.
  Removing an item from history hides its library entry across devices. Source files,
  linked records, exports and backups can remain. Supabase account deletion does not
  delete application files. There is no comprehensive erase or recovery workflow.
- **Sessions.** Tokens are in memory in one tab. Other devices sign in separately.
  A local sign-out attempts to revoke that session. Existing access tokens can remain usable
  until expiry. Check [session revocation](https://supabase.com/docs/guides/auth/sessions)
  and verify the [Auth user lookup](https://supabase.com/docs/reference/javascript/auth-getuser)
  on the real project. Enforce short token lifetimes and an appropriate idle lock.
  A shared origin and a compromised web bundle are common risks for both paths.
- **Operations.** Files and JSON are readable to the service and privileged operators.
  There is no application-level encryption or multi-replica coordination. Simultaneous edits
  to the same schedule or note are last-write-wins. Upload and history writes are separate.
  Browser refresh during processing can require retry. Plan for interrupted writes,
  orphan cleanup, index recovery, capacity limits and backup restore drills.
- **Before real therapy information, including Mason's own**, require an approved security
  and privacy review covering jurisdiction and data residency, consent of all speakers,
  provider processing and retention, administrator access, encryption, redacted logs, incident
  response, device downloads, backups, and tested deletion and account recovery. Resolve
  dependency findings and validate deployment isolation with genuine staging OTP, two invited
  test identities and one uninvited identity. Recheck guest resume, expiration, reset,
  recordings, and private return after a service restart and volume remount. Verify revocation,
  offline behavior, and supported browsers. Until these gates pass, limit tests to fictional data.

## Review with Aleks

Start with the two independent deployments, then trace `app/main.py` through
`PrivateAccounts.verify` and `workspace_services`. Confirm the proxy and mount boundaries.
Walk through the guest sample, A's recording and note, B's empty library, and A returning after
guest reset. Review retention and sign-out with Mason before planning any release. To withdraw
the feature, serve the already tested workspace-only web export and remove the private route.
Keep the private volume isolated and intact pending the approved retention decision.

### Automatic Railway releases

The backend repository's `Deploy Moodi to Railway` workflow runs on pushes to
`main` and on manual dispatch. The mobile repository's `Request Moodi Railway
deployment` workflow dispatches that central workflow when its `main` changes.
Both current main branches are checked out together in the serialized workflow;
backend and mobile tests, lint, and the Expo web export must pass before uploads.
The private service is refreshed if its last successful CI release is not the same
backend commit. Workspaces is uploaded only after private is healthy. The pipeline
verifies the public health route, unauthorized private route, and exact web entry
checksum. The standalone `moodi-backend` service retains its existing Railway
GitHub `main` source; it is not uploaded a second time by this workflow.

Repository settings (do not commit the credentials):

- Backend Actions secret `RAILWAY_TOKEN`: a Railway project token scoped to the
  existing production environment. Rotate or revoke it in Railway project settings.
- Backend Actions variables `EXPO_PUBLIC_SUPABASE_URL` and
  `EXPO_PUBLIC_SUPABASE_PUBLISHABLE_KEY`: the existing public web client values,
  never a service-role or secret key.
- Mobile Actions secret `DEPLOY_DISPATCH_TOKEN`: a fine-grained token limited to
  the backend repository with Actions read/write permission, renewed before expiry.

Use only the production `main` branch for manual dispatch. CI never uploads
local `.env` files, credentials, or local recordings. It does not edit service
variables, mount paths, or existing data. Do not run a concurrent manual Railway
upload while an automated release is in progress. If a deployment fails, the
workflow stops and reports the exact Railway deployment status; inspect Railway
and Actions before retrying. Production continues to be for fictional data only.
