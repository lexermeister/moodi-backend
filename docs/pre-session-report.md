# Pre-session report integration

## Patient brief

The existing GET/POST/PUT `/pre-session-insights` contract keeps the generated prose, per-section patient edits, brief ID and revision. It adds `facts`, with the report timezone, eligible calendar days, partial-first-day indicator, numeric series and action rows. A null GET still means there is no current generated brief. The backend upgrades a cached v1, v2 or v4 brief and preserves its reviewed edits and revision when its evidence is unchanged. The exception is a brief whose interval has activity or practice notes. Earlier prompts did not check those notes for safety concerns, so the brief is generated again.

- Format `period_start` and `period_end` as local calendar dates. Coverage counts calendar days in the inclusive interval. Today's partial day is eligible. With no known prior session the interval is the last 14 days. A date-only previous session day is excluded. An exact start time allows same-day timed entries with a verified local date and timestamp at or after that start. Unordered date-only outcomes on that day are excluded.
- A metric series contains sorted `ratings` of `day` and `value`, plus `rated_days`, `low` and `high`. Dates omitted from a series are gaps. Only join adjacent dates with actual ratings and use the real calendar distance between points. Zero is a valid rating. Display coverage per series against `eligible_days`. Whole-day mood uses the latest confirmed rating by recorded time for each day and comparable scale. `number` distinguishes different scales without exposing their IDs. Optional energy, sleep quality and motivation each use the latest recorded value for that day and are omitted entirely when absent. Check-in reflections and activity feelings can inform the narrative. Activity feelings, retrospective comparisons and practice tension stay out of the whole-day plot.
- An action row represents an activated action from the current draft or confirmation. It includes kind, title, schedule knowledge, recorded outcomes and an in-progress flag for an explicitly started draft. `reported_date_only` identifies an older activity logged without an occurrence date. Rows can include mixed outcomes and multiple attempts. An empty outcome list with no started draft means “Not recorded.” The schedule field is descriptive. There are no due-count or adherence metrics.
- Patient drilldown expands dates and outcomes or scores within the brief. Internal evidence IDs stay on the server. Preserve the interval narrative before the action list so important safety-related observations remain prominent. The original AI safeguards and the separation between generated prose and patient edits still apply.

## Names and days

Each action has the name the app gives it on Home, in the summary and in Journey. A breathing practice is “Practice breathing”, however long its agreed technique is. The saved report is still matched by the original title, so this changed no saved edits.

“7 of 8 days recorded” counts calendar days with a rating. It is not a measure of how well someone kept to a plan. The report is often made on the morning of a session, before that day's check-in, so a line under the chart names that day when it has no rating. The app and the shared page use the same words.

## What to discuss

The model returns up to three points, and each one names its own records before its words. The backend refuses a point with an unknown record, with digits, or with no record that an earlier point has not used. So a point is always about something in this person's evidence, and two points cannot rest on the same records.

When the patient told about more than one thing and there is at most one point, the model is asked once to look again. A week with little to tell keeps one point or none. If the second answer is invalid or does not come, the first report is used.

The points are saved as the `carry_forward` section with `bullets`, like the last-session recap. Editing, the shared snapshot and an older backend treat them as any other section. A saved v4 report keeps its single topic, its edits and its revision while its evidence is unchanged. These checks cannot tell whether a sentence draws a conclusion its record does not support. The prompt forbids that, and the patient reviews every point before sharing.

## Demo review and sharing

The existing `THERAPIST_REVIEW_DEMO_ENABLED` switch enables a separate patient-reviewed, shareable fictional sample in the guest workspace. Use the same report component for the patient preview. Its facts and prose come from a server-owned fictional scenario. Guests can put actual health information into a workspace that contains a sample transcript. Their actual logs, edits, schedule, notes and generated brief have no anonymous link.

There is one exception, in Maya's demo week only. After the demo controls have simulated the week, the guest can share that workspace's own generated report from `/api/demo/cycle/report-link`, with whatever they logged, wrote or changed. It needs the same explicit confirmation. The server does not judge the words. It makes the link only if Maya's session and the session of every saved action are fictional ones it wrote itself, the workspace holds no recording of the guest's own, and the request names the exact report on screen. The link holds only what that report shows, never the transcript, hidden answers or the personal note. The canned sample above is not offered in that week. See [Maya's demo](maya-demo.md#what-a-report-link-may-contain).

The workspace-authenticated routes use the usual guest headers/cookie and origin checks.

| Method and route | Contract |
| --- | --- |
| GET `/api/pre-session-samples/{recording_id}` | Load the saved fictional sample or null. The recording must be a built-in fictional session in the caller’s workspace. |
| POST same route | Load or initialize the sample and return `PatientSample`. |
| PUT same route | Save `expected_revision`, `reviewed_sections` and `note`. On a changed edit the new revision invalidates the current link atomically. |
| POST suffix `/link` | Explicit confirmation of `expected_revision`, `previous_link_id` (or null) and `include_note`. Returns sample status and URL once. Link replacement is compare-and-set. |
| DELETE suffix `/link/{link_id}` | Revoke the expected link. Returns updated status. |

The sample response includes the familiar `brief`, the separately saved sample `note`, two supplied fictional wording options and link metadata. Sample prose edits can remove or reorder supplied points, and the discussion prompt has an alternate supplied wording. Any other text stays private. The sample note is excluded by default. The user must save the supplied fictional note and explicitly include it to publish it. Edited or removed original text is omitted from the public snapshot. A snapshot contains only the rendered period, facts, visible points and optional selected note. Sample regeneration through repeated POST returns the current persisted revision. Edits and replacement allocate a new link only after explicit confirmation.

The read-only page uses `/pre-session-report#<token>`. The fragment is cleared from the address bar and passed only as `X-Moodi-Report` on same-origin POST `/pre-session-report/snapshot`. The link expires within 24 hours or when its workspace expires, whichever comes first. Database storage contains a token digest and immutable snapshot. Workspace reset, revocation, revision change, replacement invalidate access. The server rechecks the fictional source whenever a link is opened. This credential has no use on the session summary approval endpoint.

## Staging route configuration for Mason and Aleks

Keep the workspace and private API gates. With the existing feature flag on, serve only the exact report shell and assets for anonymous GET requests at `/pre-session-report`, `/pre-session-report/report.css` and `/pre-session-report/report.js`. Allow only same-origin POST to the exact `/pre-session-report/snapshot` path if a staging password wrapper otherwise intercepts it. Preserve application-side token and origin verification, `no-store`, CSP, `no-referrer` and `noindex` headers. Do not cache request or response bodies or log the `X-Moodi-Report` header. The fragment never travels as a URL to the server. Until that route is set up, a report link on staging opens the page but not its content: the page asks for the snapshot without cookies or credentials on purpose, so the password wrapper refuses it. This does not affect a deployment without the wrapper. Check a staging link from the browser that made it only after the exact POST path above is allowed. Do not turn the wrapper off, and do not send credentials with the request. Deploy matching backend/mobile revisions together and exercise an anonymous browser with no staging cookies before advertising a staging link.
