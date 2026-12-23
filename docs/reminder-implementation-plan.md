# Moodi reminder implementation plan

## Goal and MVP scope

Deliver scheduled contextual Record mood reminders inside Moodi on desktop web,
mobile web, iOS and Android. When a reminder is due, the backend prepares a
personalized check-in using Luna. A shared in-app banner opens that check-in.
The existing Today card provides a place to return to the reminder.

The MVP supports one reminder per eligible local day, with daily, weekday or weekly schedules. Reminders for relaxation, activities and todos follow after the Record mood flow is verified.

## Current baseline

- `RecordMoodActionSettings` already stores `frequency` and `timing` from the session, structured `cadence`, `weekly_weekday`, `preferred_check_in_time`, `preferred_time_zone`, and the action's start/end dates and duration. `MoodAction.reminders_enabled` stores explicit opt-in.
- Action and entry data use atomic filesystem writes. Guest workspaces have isolated storage and expire. Invited users have their own directories in a separate private service.
- The existing `MoodReminderService` checks for due reminders approximately every 15 seconds and uses a 15-minute delivery window. It handles daylight saving transitions, prepares a saved check-in, and identifies each reminder by action and local date.
- Mobile and web already show the reminder on Today through `GET /reminders/mood`. The Today view refreshes while focused and active, and the open endpoint returns the saved entry.
- The single-user internal test endpoint can bypass the clock time. It is disabled in guest and private modes and a successful run consumes the current day's reminder. The standalone `/demo/reminders` walkthrough uses fictional content without backend delivery.
- The global reminder feature flag defaults to disabled. Standalone, guest and invited private workspaces support scheduled contextual reminders when enabled.
- Expo SDK 58 is installed. Web, iOS and Android use a banner in the shared tab layout and a common reminder provider.

Relevant backend code is in `app/schemas/actions.py`, `app/services/actions.py`, `app/services/mood_reminders.py`, `app/api/mood_reminders.py`, `app/services/workspaces.py` and `app/main.py`. The companion `moodi-mobile` repository contains `apps/mobile/src/features/actions/moodSetup.ts`, `RecordMoodSetupCard.tsx`, `TodayMoodActions.tsx`, `useMoodReminders.ts` and `apps/mobile/src/features/demo/ReminderReplay.tsx`.

## Phase 1 — Make schedules editable and reliable

The detailed API, user experience, compatibility rules and work breakdown are in [Phase 1 — Schedule management](reminder-phase-1.md).

**Backend**

- Keep the existing structured schedule fields and use them as the source of truth for scheduling. Preserve the original therapy agreement (`frequency`, `timing`) alongside them.
- Add an endpoint for updating an existing action's cadence, weekday, time and timezone, with an expected revision. Support editing the opt-in preference with the same concurrency protections.
- Validate schedule completeness, time format, IANA timezone, eligible weekday and duration using existing schema validation. Preserve legacy action readability. Ask users to complete a missing schedule before enabling reminders.
- Preserve the saved schedule when a later therapy session links to an active action. Prepopulate the review with the existing preferences and apply intentional schedule changes explicitly. Preserve the reviewed candidate retry semantics and entry history when an action changes.
- Calculate the next eligible scheduled instant on the backend. Continue to interpret the preference in the saved timezone, and make timezone changes explicit so travel does not silently change the schedule or historical entry dates.

**Mobile and web**

- Provide an Edit schedule control on active Record mood actions.
- Use a time picker, frequency selector, weekly day selector and timezone display. Make the suggested 20:00 default visible and record whether the user accepted a default or chose a different value.
- Show the reminder on/off state and the next scheduled reminder. Account for legacy actions without a complete schedule and changes saved from another device.
- Keep the action's reminder preference in the existing schedule editor.

**Acceptance**

- An existing daily 20:00 schedule can be changed to weekdays at 21:00 without recreating the action or losing entries.
- Linking another session with different suggested timing preserves the existing schedule unless the user explicitly updates it.
- Reloading the web app, restarting the backend and accessing the same account from another supported client return the saved preferences.

## Phase 2 — Harden the reminder engine

The detailed occurrence lifecycle, recovery rules, account scheduling and verification plan are in [Phase 2 — Reminder engine reliability](reminder-phase-2.md).

- Reuse `MoodReminderService` for schedule calculation, eligibility and Luna's contextual preparation.
- Persist a reminder occurrence once per action and eligible local date. Track its scheduled time, schedule revision, outcome and prepared entry ID. Distinguish generated reminders, intentional skips and generation failures while preserving readability of older occurrence files.
- Recheck current settings and entry completion before publishing a reminder and before making it available to the app. Turning reminders off, pausing/deleting the action, or completing the check-in suppresses the contextual reminder.
- Apply schedule edits to future eligible occurrences. If an occurrence was already published that day, schedule changes do not generate another daily occurrence. Revalidate existing cards under the current action settings.
- Preserve the current daylight saving behavior and delivery window for MVP. Expire reminders at the relevant local day's boundary. Avoid showing stale reminders after a missed window or backend restart.
- Keep the check-in usable if Luna skips a reminder or generation fails. Preserve the existing bounded retries and manual check-in flow.
- Enable background scheduling for invited users with explicit feature configuration. Enumerate only the permitted account directories within the private service. Retain existing storage isolation and the one-process scheduler assumption for the MVP.

**Acceptance**

- Automated clock-based tests cover scheduling, changed preferences, completion during generation, opt-out, daylight saving transitions, midnight, weekly/weekday cadence and restart recovery.
- A due reminder points to one saved contextual entry. Opening it manually or from a notification resolves to the same entry. Guest and private account scheduling run within their own storage boundaries.

## Phase 3 — Present in-app notifications (implemented)

- Reuse the existing ready-reminder feed and prepared-entry open API. Share a
  foreground/resume refresh across the app's tabs so the banner can appear on
  Today, Journey and Me. Use the existing authenticated workspace context.
- Present a compact white card below the Moodi header with the purple wave icon,
  **Time for your check-in**, short contextual reminder text, **Open check-in**,
  and a dismissal control. The design appears on desktop web, mobile web,
  iOS and Android.
- Show each eligible occurrence once on the current device. Dismissing the
  banner preserves the due card on Today; reopening the same tab or navigating
  between screens should respect dismissal. Scope dismissal to the current
  identity and occurrence ID.
- Tap to open the real prepared entry through the existing check-in wizard.
  Revalidate eligibility before opening. Completed, disabled or expired
  reminders disappear automatically. Defer banners during recording and an
  active check-in.
- Display eligible reminders when the app is foregrounded or reopened. The
  scheduler can prepare the check-in while the app is closed.

## Phase 4 — Test and verify the in-app experience (implemented)

For a quick judge preview, a small **Test reminder** button in Me triggers
the same banner after two seconds. This preview needs no permissions or
fictional therapy history. If an eligible real mood check-in exists, the banner
can open it. If no reminder is ready, the preview opens today’s eligible
Record mood check-in and prepares its context through the existing wizard.
With no check-in due, it opens Today. Normal scheduled reminders
continue using the contextual backend. Use the existing protected standalone
test endpoint and injected-clock tests to exercise context preparation.

Both clients share one reminder feed across their main tabs, refresh on
foreground/resume and poll every 15 seconds. Dismissal stores an expiring
hash of the identity and occurrence in the browser, or a scoped opaque
occurrence ID in app-private native storage. Confirm the experience on the
hosted guest demo before sharing the judge link.

## Phase 5 — Extend to other actions (after the MVP)

Extend the shared reminder presentation to scheduled relaxation/breathing,
enjoyable activities and todos once their eligibility and completion rules
are defined. Preserve the original therapy agreement and action history.
