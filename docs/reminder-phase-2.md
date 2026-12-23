# Reminder Phase 2 — Engine reliability

## Goal

Make scheduled Record mood reminders reliable enough to become the source of in-app reminders in Phase 3. Every eligible occurrence should have an observable outcome, survive service restarts, respect the latest action settings and resolve to the correct prepared check-in. Enable the existing contextual reminder workflow for invited private accounts using explicit configuration.

The user experience remains the existing schedule editor under Me → Skills and the contextual reminder card on Today. A shared mobile and web in-app banner will consume the resulting ready occurrence in the subsequent phases. See the [overall reminder implementation plan](reminder-implementation-plan.md).

## 1. What Phase 1 already gives us

- A validated local time, IANA timezone, daily/weekday/weekly cadence, date range and explicit reminder opt-in.
- An action revision that advances whenever schedule settings or reminder preferences change. A later session review preserves the existing schedule.
- A server-computed next-reminder preview and a 15-minute scheduling window. Existing timezone handling resolves daylight saving gaps and duplicated times.
- A deterministic occurrence ID from the action UUID and its eligible local date, a shared daily-entry reservation, and an existing opening-generation lease.
- Guest workspace isolation and a worker that can scan active workspaces. The standalone service also has a scheduler and a server-only immediate test endpoint.

The following gaps remain in the current code.

| Area | Current behavior | Phase 2 improvement |
| --- | --- | --- |
| Occurrences | Stored after generation as a card or null. | Record a durable claim before generation and retain its outcome. |
| Generation failure | Null card also represents a deliberate Luna skip. | Distinguish skips, failure reasons and invalidation. |
| Restart | A crash before publication can lose the attempted work. | Recover an unfinished occurrence within its deadline and bounded attempt budget. |
| Schedule edits | Revision checks already reject a stale publication. | Integrate claims, cancellation and rescheduling with the same checks. |
| Preview | Any occurrence file is treated as consumed. | Interpret pending, cancelled and terminal outcomes correctly. |
| Private accounts | Configuration prohibits reminders, and the lifecycle starts no private worker. | Add a worker restricted to opt-in actions in allowlisted account directories. |
| Multi-user processing | Workspaces and their actions are visited sequentially. | Isolate failures and limit concurrent generation across owners. |

## 2A — Persist a reminder occurrence lifecycle

Extend `MoodReminderOccurrence` in `app/schemas/mood_reminders.py`. Continue using `mood_reminder_id(action_id, local_date)` and the existing `actions/reminders/<action_id>/<reminder_id>.json` files. No new database is needed for the single-process MVP.

Persist the following fields on new occurrences.

| Field | Meaning |
| --- | --- |
| `id`, `action_id`, `local_date`, `time_zone` | Stable occurrence identity and the relevant local day. |
| `action_revision` | Action snapshot used to claim the occurrence. Reuse the Phase 1 action revision. |
| `scheduled_at` | UTC instant resolved from the saved schedule. |
| `generation_deadline` | Latest time at which the scheduler may publish the occurrence. |
| `expires_at` | First instant after the occurrence's local calendar day. |
| `status` | `pending`, `ready`, `skipped`, `failed` or `cancelled`. |
| `claim_id`, `claimed_at` | Identity and start of the current generation claim. |
| `entry_id` | The same daily mood entry used by the manual check-in, once resolved. |
| `preparation_generation_id` | Optional lease ID for the entry preparation owned by this reminder claim. |
| `provider_attempts` | Persisted count of reminder-generation requests for this action and local date. |
| `reason` | Optional bounded outcome code, with no provider exception text or user content. |
| `finished_at`, `card` | Completion time and saved card after successful publication. |

Use timezone-aware timestamps and validate the allowed combinations of fields for each status. A ready occurrence requires a valid card and a prepared entry reference. A pending occurrence may initially have no entry ID. Failed, skipped and cancelled occurrences do not expose a card.

```mermaid
stateDiagram-v2
    [*] --> pending: Claim eligible occurrence
    pending --> pending: Recover or retry within deadline
    pending --> ready: Entry and card saved
    pending --> skipped: Luna explicitly skips
    pending --> failed: Attempt budget exhausted or generation unavailable
    pending --> cancelled: Schedule invalidated or window ended
    cancelled --> pending: New revision is eligible and budget remains
    ready --> [*]
    skipped --> [*]
    failed --> [*]
```

`ready` records the historical fact that the contextual reminder was prepared. Card availability is evaluated against the action, entry and clock whenever a client requests it. A previously ready occurrence is still consumed after it expires or the user completes the entry.

### Compatibility with existing data

- Legacy occurrences containing a card are treated as ready and consume that local date. Use available card fields and the file's action/occurrence path to resolve identity.
- A legacy occurrence with a null card is treated as consumed with an unknown legacy outcome. Its original reason cannot be reconstructed reliably, so preserve it without guessing or retrying it.
- Add defaults or a read-time normalization path for older JSON records. Avoid rewriting all existing records. The current public reminder feed and open-check-in response remain compatible with installed mobile and web clients.
- Retain existing action deletion, guest reset and expiry behavior. Their scoped directory cleanup also removes associated occurrences.

## 2B — Claim, prepare and publish safely

Reuse the existing action mutation lock, atomic file storage, `open_daily`, preparation claim, context builder and Luna provider. The main service should orchestrate the workflow, with storage transitions in `ActionService`.

1. Recheck that the action is active, enabled, scheduled for the current local date and still inside the scheduling window. Determine whether a confirmed entry or consumed occurrence already exists.
2. Atomically claim the pending occurrence with a unique `claim_id`, action revision, scheduled instant and deadline. Concurrent calls for the same occurrence reuse the stored record.
3. Reserve or find the daily entry with the existing `open_daily(..., prepare_only=True)` method. Persist its ID against the occurrence. If a manual check-in is already generating an opening, wait for its existing preparation lease instead of making a competing provider request. If a saved opening is available, reuse it.
4. Generate and validate the reminder using the existing Luna prompt and source/date validation. Increment the durable provider-attempt counter immediately before each external generation request. Preserve the current maximum of two requests per action and local date, including attempts made before a restart or schedule edit. The provider call remains bounded by the existing 15-second timeout.
5. Before publication, recheck the claim ID, action revision, opt-in, local date, generation deadline and entry. Ensure the entry still belongs to the occurrence's date and has no confirmed check-in for that day.
6. Save a validated opening on the intended entry before finalizing the occurrence as ready. Reuse the preparation generation ID and do not overwrite newer answers or an already saved manual opening. Publish the card only after the saved opening is verified.
7. Record the final outcome and release any preparation lease that the reminder owns. A stale worker must not overwrite a newer claim, a terminal occurrence, or recreate a deleted action directory.

The claim lock protects local storage transitions. Provider calls run outside it, allowing users to confirm an entry, change a schedule or disable reminders while Luna is generating. Keep preparation data on the entry and card text on the occurrence, with bounded attempt recovery.

### Retry and restart rules

| Condition | Action |
| --- | --- |
| Technical or validation failure on first provider attempt | Retry within the remaining attempt budget and window. |
| Provider is unconfigured or second attempt fails | Save a failed outcome and preserve manual check-in. |
| Luna intentionally decides to skip | Save skipped and consume that date. |
| Process stops before an entry is attached | Reuse or reserve the same day's entry when reclaiming the occurrence. |
| Process stops during generation | Reclaim a stale claim after the lease expires, provided its action and date remain eligible and budget remains. |
| Opening saved before a crash | Reuse the saved opening. Regenerate only the card if another request is needed and budget remains. |
| A pending claim outlives its deadline | Cancel it with a window-ended reason. Do not publish late. |
| Storage write fails or the response is lost | Use durable state and compare-and-set transitions on the next run. Handle orphaned temporary files during safe retry. |

Use a bounded claim lease aligned with the existing 90-second preparation lease. A manual preparation that is still running can be retried on a later tick without spending a reminder provider attempt. A process dying during an external request creates uncertainty about whether the provider received it, so count that request in the durable attempt budget.

## 2C — Eligibility, scheduling and invalidation

Keep the shared scheduling rules in `app/services/mood_schedule.py` and `MoodReminderService`. Use the same decision logic when selecting a due candidate, calculating the next-reminder preview, publishing a card and validating the open endpoint.

- Continue checking approximately every 15 seconds. Generate only within the current 15-minute scheduling window, capped at the action's local midnight. Calculate the expiry from the timezone's calendar boundary and preserve the existing daylight saving policy.
- Skip dates outside daily/weekday/weekly cadence and fixed duration, actions that are inactive, unsupported scales, and all days with confirmed mood entries.
- When the user changes the schedule or opt-in, compare the action revision with the pending claim. Cancel outdated work and allow a new eligible revision to reclaim the same date if it has never been published or intentionally skipped, the generation window is current, and the attempt budget remains. This preserves Phase 1's ability to change a reminder before publication. Ready, deliberately skipped and exhausted-failure dates remain consumed.
- If a check-in is confirmed, its date changes, its action is deleted, or the underlying entry disappears while generation is in flight, do not publish a stale card. Keep existing entry and preparation ownership rules.
- A prepared card can remain available throughout its valid local day when its action and entry are still eligible. A changed timezone, incompatible cadence, opt-out, completed check-in or expired day suppresses the card. No second reminder is generated for a previously ready local date.
- Keep the preview non-mutating. It should report a pending eligible occurrence as due, skip terminal consumed dates, and account for cancelled claims that can be reclaimed under a new revision. Future reminder calculations must agree with the scheduler.

Retain the existing `/reminders/mood` feed and open endpoint. A valid card continues to open the specific saved entry. An expired, inaccessible or completed card returns the existing safe expired response. The app must use the current eligible feed and revalidate the saved entry when opening it.

## 2D — Enable scheduling for private accounts

The standalone scheduler is already created during application startup. Guest scheduling currently visits active workspaces through `WorkspaceRegistry.watch`. Private mode needs its own worker because the current lifespan only configures `PrivateAccounts` and serves authenticated requests.

### Configuration and ownership

- Allow `MOOD_REMINDERS_ENABLED=true` in private mode, keeping the default disabled. Continue rejecting `MOOD_REMINDER_TEST_TOKEN`, guest workspace configuration and fixture settings in private mode.
- Add private reminder maintenance to `app/services/private_accounts.py` and start/stop it from the private branch in `app/main.py`. Reuse the owner-bound services created by `for_owner` so HTTP and background scheduling share the same mutation locks.
- Iterate the server-side `PRIVATE_USER_IDS` allowlist and only existing, valid, non-symlink owner directories containing action storage. Never initialize unused accounts just because they appear on the allowlist. Each service loads only its own actions, session context and entries from the private volume.
- The background authorization boundary for the MVP is the server allowlist and the account's saved opt-in. It must work when the user is signed out or the client is closed. Keep request authentication through Supabase unchanged and do not store or reuse the user's access token for background work. Removing a private user from background processing requires removing their UUID from the server allowlist and applying the updated configuration. Revoking a Supabase session alone blocks authenticated access but does not communicate a background opt-out under the existing credentials.
- Continue using one application process per persistence volume. The Railway private service already uses one Uvicorn worker. Background scheduling across multiple independent writer processes requires storage coordination beyond this phase.

### Worker reliability

Use the existing service and storage boundaries. Keep one in-flight reminder run per owner while allowing a small, bounded number of independent owners to be processed concurrently (start with up to four). This avoids a slow provider request in one workspace delaying other active accounts. Preserve `WorkspaceRegistry` acquisition/release accounting for guest resets and expiry. Never hold an owner registry lock during provider calls. Avoid duplicate work in overlapping scheduler ticks, honor shutdown, and isolate failures by owner and action so another eligible reminder can still run.

No public Run reminder now endpoint is added in this phase. The judge preview is part of the later in-app experience. Private accounts can be tested using the real scheduled clock in fictional staging data and injected-clock automation.

## 2E — Observability and local testing

Use the existing `moodi` logger. Log stable event names, server-generated recording/action/occurrence IDs as appropriate, generation status, attempt count, durations and bounded failure codes. Provider errors remain internal and existing safe request IDs/status codes can be retained. Never log reminder text, openings, transcript content, prompts, client filenames, credentials or raw provider exceptions.

- Update the standalone, token-protected `POST /internal/reminders/mood/{action_id}/run` result to distinguish ready, pending, ineligible, intentionally skipped and failed outcomes. Keep the existing endpoint's one-per-local-date and opt-in behavior. Its force path bypasses the scheduled clock time but respects the local date, expiration, eligibility and persistence rules.
- Add fixture-driven checks for occurrence transitions and provider attempts. Automated tests use the injected clock and fake OpenAI client with a predictable `send`, `skip`, timeout or invalid-output result.
- Document the local testing flow and Phase 2 configuration in the backend README and private-web deployment guide. Keep the existing environment flags off by default. Test with fictional data and a separate local/staging storage target.

Run the following manual verification on a local fictional Record mood action.

1. Start the backend with `MOOD_REMINDERS_ENABLED=true` and a server-only test token.
2. Enable reminders through Me → Skills → Record mood and save the schedule.
3. Use the existing protected internal endpoint to prepare the reminder immediately, or choose a time a minute ahead and let the normal scheduler fire.
4. Check that Today shows the contextual reminder, tap it, and verify the expected prepared entry opens. Complete the entry and verify the reminder disappears.
5. Repeat with a fictional action/day for opt-out, changed schedule, restart and failure cases. Successful immediate runs consume that action's daily occurrence, so replay testing uses a separate fixture or advances the test clock.

## 2F — Implementation and acceptance

| Step | Main files | Deliverable |
| --- | --- | --- |
| 2A | `app/schemas/mood_reminders.py`, `app/services/actions.py` | Compatible occurrence records and atomic transition methods. |
| 2B | `app/services/mood_reminders.py`, `app/services/actions.py` | Durable claim, bounded attempts, generation, finalization and restart recovery. |
| 2C | `app/services/mood_schedule.py`, `app/services/mood_reminders.py` | Shared eligibility, invalidation, deadlines, preview and safe opening. |
| 2D | `app/core/config.py`, `app/services/private_accounts.py`, `app/services/workspaces.py`, `app/main.py` | Scoped background workers for standalone, guest and private users. |
| 2E | `app/api/mood_reminders.py`, README and deployment guide | Safe outcome visibility and local test instructions. |
| 2F | Existing backend and browser integration tests | Regression coverage and fictional end-to-end checks. |

### Required tests

| Scenario | Expected result |
| --- | --- |
| Eligible scheduled occurrence | One persisted ready occurrence and one prepared entry. |
| Duplicate scheduler ticks and simultaneous force requests | One claim, no duplicate publication or daily entries. |
| Luna skip and provider timeout/invalid response | Distinct stored outcomes, at most two provider requests, manual entry remains available. |
| Restart during a claim or after an opening is saved | Recover within deadline and budget. A ready occurrence is never regenerated. |
| Restart beyond the delivery window | Pending work is cancelled. No late card or catch-up generation. |
| Change schedule, opt out, delete action or complete entry during generation | Stale result cannot publish or overwrite newer state. |
| Change the time before publication to a later eligible time | New revision can reclaim the date within its new window and remaining budget. |
| Daily, weekdays, weekly, fixed expiry, local midnight and DST | Preview, scheduler and card expiry agree. |
| Old occurrence JSON with card or null | Reads and existing daily deduplication still work. |
| Guest expiry/reset during work and simultaneous guest accounts | Work is scoped, expired data is not recreated, and another workspace still progresses. |
| Private mode disabled by default, enabled on a fictional service | Existing configuration works, and the enabled worker processes only eligible opted-in actions in allowlisted directories, including after restart. |
| Private user not allowlisted or symlink directory | No background access or generation for that directory. |
| Protected force endpoint under guest/private routing | Existing denial behavior remains in effect. |

Run `uv run pytest`, `uv run ruff check .` and `uv run ruff format --check .`. If frontend behavior changes, run the mobile tests, typecheck, lint, Expo diagnostics and the existing fictional web integration runner. Verify the normal reminder flow, including completion and expired-card behavior, with the saved entry API.

Phase 2 is complete when a due reminder reliably transitions from a durable claim to a distinct terminal outcome, recovery is bounded, eligibility and preview agree, and each supported backend mode can run the scheduler within its authorized storage. Phase 3 can then show existing ready occurrences in an in-app banner without generating a second contextual check-in.
