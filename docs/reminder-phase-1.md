# Reminder Phase 1 — Schedule management

This phase makes Record mood schedules reliable and editable on the shared mobile and web application. It prepares the data and settings experience for contextual in-app reminders. See the [overall reminder implementation plan](reminder-implementation-plan.md) for delivery and judge testing milestones.

## 1. User experience

The primary place to manage active actions is **Me → Skills → Record mood**. Keep the Active badge and make the entire skill row open its schedule editor. Today retains its reminder opt-in controls.

The same schedule editor will be used on mobile and web. An existing action is always selected by ID, including when there are multiple active fixed-duration mood actions.

An ongoing daily check-in could have these settings.

| Record mood settings | Current value |
| --- | --- |
| Frequency | Every day |
| Check-in time | 8:00 PM |
| Timezone | Europe/Belgrade |
| Reminders | On |
| Next reminder | Today, 8:00 PM |

Selecting **Edit schedule** opens a form containing the following controls.

- Frequency choices for Every day, Weekdays and Weekly. For Weekly, require a specific day of the week.
- A time picker that saves an exact local `HH:MM` value. Reuse the installed native date/time picker and existing web time-input implementation through a small reusable time-only field where appropriate.
- The saved timezone, with an explicit option to use the device's current timezone when it differs. Changing the device timezone alone keeps the saved preference.
- A Reminders toggle. Turning off reminders keeps the saved schedule and the expected check-in cadence.
- Save and Cancel. Save commits the validated settings to the backend and refreshes the displayed next reminder. Cancel discards unsaved edits.

Users can manage a schedule even when their check-in is complete for today or is scheduled for a future weekday. A schedule remains editable if the backend reminder feature is currently unavailable. In that case the UI indicates the availability and disables enabling reminders until the feature is available, while still allowing an existing opt-in to be turned off.

The form starts with the current persisted values. For an incomplete legacy schedule, offer a suggested frequency, an exact time from the session if available or 20:00, and the device timezone. Require confirmation before saving the suggestion. For new action setup, preserve the current guided activation flow and clearly identify suggestions. The default reminder preference stays off until explicit opt-in.

## 2. Persisted data and scheduling rules

Reuse the existing `RecordMoodActionSettings` and `MoodAction` fields.

| Field | Rule |
| --- | --- |
| `frequency`, `timing` | Preserve the session agreement on schedule edits. |
| `cadence` | `daily`, `weekdays`, or `weekly`. Drives expected check-in days. |
| `weekly_weekday` | Integer 0–6, Monday first. Required for weekly cadence and null for other cadences. |
| `preferred_check_in_time` | Exact local `HH:MM`, from `00:00` to `23:59`. |
| `preferred_time_zone` | Valid IANA timezone, such as `Europe/Belgrade`. |
| `schedule_origin` | `moodi_default` for an accepted initial suggestion, `user_selected` once the user makes an explicit schedule change. |
| `reminders_enabled` | Explicit per-action opt-in. Numeric Record mood actions currently support contextual reminders. |
| `revision` | Reuse the action's existing revision for concurrent edits. Increment on any real schedule or opt-in change. |

Apply these rules when saving an action's schedule.

- An ongoing action keeps its existing identity, creation date and start date. Schedule changes preserve measurements, clinical configuration, historical entries and existing entry dates and offsets.
- A fixed-duration action keeps its start, end and duration. An expired or inactive action cannot be reactivated through schedule editing. Opt-out remains possible. The scheduler and schedule preview must use the same inclusive date boundaries, including a consistent legacy fallback if a fixed action is missing a saved date.
- When a user explicitly configures an old `unscheduled` action, convert that same action to `ongoing`. Preserve its existing lack of a historical start-date restriction and leave prior entries readable. Future scheduled occurrences are calculated from the current clock. A legacy action without a complete schedule can remain manual until configured.
- Editing cadence changes the days shown as due on Today. Editing the clock time changes when the reminder is due. Completing a check-in early suppresses that day's reminder. Users can still record mood manually using the existing check-in flow.
- Non-numeric mood tracking remains editable, but its reminder opt-in stays unavailable until the reminder engine supports it.

No bulk migration is required. Existing stored records continue to load with their current schema defaults. Only an explicit schedule or reminder preference save changes the action file.

## 3. Backend API

Introduce a dedicated schedule resource on the existing scoped Actions API. The guest and private paths receive their prefixes through the existing application routing. Reuse workspace/account resolution and the action's UUID.

### Read current schedule

`GET /actions/{action_id}/schedule`

Return the current `MoodAction` and computed reminder information, including a service availability flag, status and next reminder instant. The instant is a UTC ISO timestamp, displayed by the client in the action's saved timezone. Calculate from the server clock each time instead of persisting a next-reminder date.

The API returns the full action within a response of this shape.

```json
{
  "action": { "id": "<action UUID>", "revision": 3, "settings": {}, "reminders_enabled": true },
  "reminder_service_available": true,
  "next_reminder_state": "scheduled",
  "next_reminder_at": "2026-12-18T19:00:00Z"
}
```

The schedule state distinguishes `scheduled`, `due`, `off`, `needs_schedule`, `unavailable`, `unsupported` and `no_future_occurrence`. The `due` state covers an eligible reminder currently within the 15-minute scheduling window. The UI can say “Due now” even if the scheduled instant is already a few minutes in the past. An in-app card that was already prepared is displayed from the existing reminder feed, and the schedule preview points to the next eligible occurrence.

### Update schedule

`PUT /actions/{action_id}/schedule`

```json
{
  "cadence": "weekdays",
  "weekly_weekday": null,
  "preferred_check_in_time": "21:00",
  "preferred_time_zone": "Europe/Belgrade",
  "reminders_enabled": true,
  "expected_revision": 3
}
```

The cadence, weekday, clock time, timezone and expected revision are required in a schedule save. The optional `reminders_enabled` field preserves the current value when omitted. If supplied, the schedule and opt-in are validated and committed together in one atomic write. The response has the same shape as the read response with the saved action and updated computed reminder information.

- Reuse the model's existing time, weekday and timezone validation. Validate the merged settings model, including its duration and date rules, before persistence. A changed schedule sets `schedule_origin` to `user_selected`.
- Apply updates under the existing `ActionService` mutation lock and write the action with `_atomic_write`. Preserve other action settings. Reuse the revision handling pattern in `update_todo_due_date`. A retry whose requested values already match the current state returns that state without a revision bump. A stale revision that would change values returns `409` and the user must reload.
- Return `422` for invalid inputs, `404` for absent, inaccessible or wrong-type actions, `409` for stale revisions or unavailable action/reminder states, and existing safe errors for storage failures. The previous state is retained if a save fails.
- Preserve the existing `PUT /actions/{action_id}/reminders` endpoint for the Today toggle. Add an optional `expected_revision` to its request for compatibility with installed clients, while new clients always supply the revision. Actual preference changes increment the action revision. Keep the current global feature flag guard for transitions from off to on and always allow opt-out.

## 4. Preserve schedules across therapy sessions

Currently a compatible action candidate from a later session can replace the entire existing settings object. The mobile form initializes its timing from that session's candidate, so even a previously customized weekly or evening schedule can be overwritten.

Use this review flow.

1. First activation continues to save the reviewed initial schedule.
2. When candidate resolution returns `already_active`, show the existing action's schedule alongside the reviewed measurements. Prepopulate the displayed schedule from the stored action, including unscheduled legacy states. Keep clinical review behavior and measurement choices intact.
3. Linking an existing action preserves its current schedule fields and duration/date scope, even if a client sends different schedule suggestions. It can still apply a valid clinical/measurement update through the reviewed candidate.
4. A user who intentionally wants to change an existing schedule selects **Edit schedule** and saves through the dedicated revision-checked schedule endpoint. This is also available after linking. Use the saved action response to refresh the review display.

This gives existing schedules one explicit mutation path and prevents a stale session review from restoring old preferences. Older clients can continue to activate or link actions, but changing a linked action's schedule requires the new editor. Update the existing test that expects implicit schedule changes during linking to verify schedule preservation and the independent edit flow.

The persisted candidate review currently retains its original action snapshot while subsequent API reads can return the current action. Ensure review retries compare the originally reviewed decision and submitted measurement selection. When the link ignored candidate schedule suggestions, those ignored values must not trigger a conflict on retry. Initial activation retries still verify the original activated schedule from the stored snapshot. A retry after editing an action must return the current action without replaying the initial settings. Preserve existing rejection/conflict handling and cover both old persisted review files and new reviews.

## 5. Calculate the next reminder on the backend

Extract or reuse the relevant pure schedule calculation from `MoodReminderService.scheduled_day` and `scheduled_instant` so the preview and existing scheduler apply identical rules. Keep the current scheduler running behavior while introducing the preview.

Evaluate enabled, supported and complete schedules as follows.

1. Resolve the candidate date in its saved IANA timezone, respecting the action's start and inclusive end date.
2. Skip weekdays/weekends that do not match the configured cadence. For weekly schedules, use the saved Monday-first index.
3. Compute the UTC instant from its local date and clock time. Preserve the existing daylight saving policy (spring gap advances to the first valid minute, autumn overlap uses the first occurrence).
4. Skip a date with an existing reminder occurrence or a confirmed mood entry. Use the current 15-minute due window for today's candidate. If the window has passed, calculate the next eligible date. Respect the fixed action's expiry.
5. Return the next instant or the appropriate status. The read path performs no AI calls and creates no drafts or reminder records.

When a schedule changes, subsequent scheduler reads use the new settings. The existing publication guard compares the action snapshot with the persisted action. Revision increments ensure an in-flight generation cannot publish against stale preferences, even if a preference was toggled off and back on. A ready card remains usable only while its existing local date and timezone are eligible under the current schedule. An already consumed local date still does not generate a second reminder in Phase 1. Detailed occurrence outcomes belong to Phase 2.

## 6. Implementation sequence

| Step | Repository and likely files | Deliverable |
| --- | --- | --- |
| 1A | Backend `app/schemas/actions.py`, `app/schemas/mood_reminders.py`, `app/services/actions.py`, `app/api/actions.py`, `app/api/mood_reminders.py` | Revision-checked schedule and opt-in API with atomic persistence and legacy compatibility. |
| 1B | Backend `app/services/actions.py`, session review tests | Preserve existing schedule when linking and keep candidate review retries safe. |
| 1C | Backend `app/services/mood_reminders.py`, relevant schemas and API | Shared next-reminder calculation with read-only preview. |
| 1D | Mobile `actionTypes.ts`, `actionsApi.ts`, `moodSetup.ts`, `scheduleFormatting.ts`, new shared editor | Types, API integration, validation, date/time formatting and reusable schedule form. |
| 1E | Mobile `RecordMoodSetupCard.tsx`, `TodayMoodActions.tsx`, `features/me/SkillRows.tsx` and `PlanSections.tsx` | Initial suggestion flow, visible edit entry points and consistent persisted schedule presentation. |
| 1F | Both repositories and existing browser integration runner | Automated regressions, manual cross-platform verification and updated API documentation. |

After successful saves, use the existing action-cache invalidation and screen refresh patterns. Reload the current action when opening the editor or retrying a conflicting edit, and guard against applying an in-flight response after changing guest/private identity. Keep the form's unsaved input visible on failure, with a retry or reload path. Use existing design components and platform-specific picker adapters.

## 7. Verification and definition of done

| Test | Expected result |
| --- | --- |
| Change daily 20:00 to weekdays 21:00 | Same action, changed schedule, revision increased once, history retained. |
| Select weekly on Monday | `weekly_weekday` is 0. Switching to daily clears it. |
| Invalid time, zone, cadence or weekday | Validation rejects the save without altering storage. |
| Edit a legacy unscheduled or incomplete action | Existing entries remain readable. The configured schedule becomes eligible when explicitly enabled. |
| Disable and re-enable reminders | Schedule persists and actual preference changes increment revision. |
| Backend feature unavailable | Schedule editing works and the client explains reminder availability. Opt-out still works. |
| Concurrent edits from two clients | Stale changes return `409`. Identical retries return current state. |
| Later session suggests another time | Linked action retains its saved schedule. An explicit edit still works. |
| Retry session review after an explicit schedule edit | Original review is recognized and returns current action, without restoring old timing. |
| Early completion, weekend, weekly cadence and fixed expiry | Preview and scheduler agree on reminder eligibility. |
| Spring forward, fall back and changed device timezone | Local scheduled time is interpreted using the saved timezone and the existing DST policy. |
| Open settings after completion or on an off-day | Active schedule remains reachable through Me → Skills. |
| Guest/private account, reload and server restart | Correct persisted schedule and scoped access. Cross-account mutation is rejected. |

Run the backend regression checks from the repository root.

```sh
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

Run the mobile regression checks from `apps/mobile`.

```sh
npm test
npm run typecheck
npm run lint
npm run doctor
```

Manually test the same schedule editor on the hosted-style web build and native development builds. Check the visible entry points on narrow mobile and desktop web layouts. Verify that the existing Today reminder feed, manual check-in, session review and Journey still work with the edited action.

Phase 1 is complete when a user can configure, inspect and change a real persistent Record mood schedule from either platform, a later session cannot silently overwrite the preferences, existing reminder generation respects the saved schedule, and the client shows the next eligible reminder computed by the backend. A shared in-app banner follows in the later phases.
