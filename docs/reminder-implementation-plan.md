# Moodi shared reminder implementation plan

## Product scope

One workspace scheduler serves three categories. Check-ins open a scheduled mood entry. Actions open the agreed activity, practice or generic To-do. Sessions open preparation for a particular upcoming appointment, where the user can review and share their brief. The person confirms the schedule and controls sharing.

## Existing foundation

Record mood has an editor, explicit opt-in, a next-reminder preview, a contextual Today card and a foreground banner on web and mobile. Numeric check-ins support daily, weekday and weekly schedules. The backend saves one occurrence per action and eligible local date. Its durable claims, bounded AI attempts and prepared entry survive restart. The deployment flag defaults off. Standalone, guest and invited private modes each scope scheduling and storage to their owners. The current filesystem guarantees assume one writer process per volume.

The original [schedule-management design](reminder-phase-1.md) and [occurrence and recovery design](reminder-phase-2.md) document the mood MVP. The rescheduling rule below supersedes their treatment of published cards as consuming the whole day.

## 1. Shared scheduler and stale mood cards

Implemented for numeric mood check-ins.

- Register mood as the first reminder source. The shared scheduler enumerates and dispatches each source's targets and isolates failures. Reuse the same recurrence, timezone and delivery-window calculations for previews and dispatch. Mood owns its agreement, eligibility, completion, durable claim, AI context, saved entry and opening flow.
- Preserve existing action IDs, daily occurrence IDs, entries, opt-ins, JSON records and HTTP contracts. Keep protected force-run behavior and the existing owner lifecycle and feature gates.
- An edit immediately withdraws an outdated ready card from the feed and open endpoint. If the prepared entry is untouched and the same local day is still eligible, publish the same occurrence and entry during the revised window using the saved content. If the user has started or completed it, preserve their work and suppress another prompt for that day. If the window has passed, advance the preview. Retain the current DST gap/overlap rules.
- Verify changes before, during and after preparation, legacy records, opt-out, repeated ticks, concurrent opens/edits, restarts and completion. Verify each owner mode runs one scheduler.

## 2. Shared review, preferences and first generic action

Implemented for one-off To-dos and workspace category switches. A To-do becomes eligible after the session's action review is confirmed. Set the reminder independently under Me → Settings → Reminders. The To-do detail focuses on completing the action. One-off reminders use the saved timezone, a 15-minute publication window and local-midnight expiry. The in-app To-do banner shows the To-do name and opens the existing completion flow. Session preferences are stored ahead of session delivery. The existing reminder deployment flag enables the shared worker.


- Start with a confirmed, one-off To-do. Reuse its existing detail and completion flow. Only confirmed actions with an explicitly enabled, complete reminder rule can produce notifications.
- Reuse the mood schedule fields in review and editing. Keep the original agreement and rationale. Store reviewed action date, frequency and optional execution time separately from the reminder time and IANA timezone. Permit a reminder on a preceding day. Show the proposed local date/time and require explicit acceptance of suggested times. Schedule edits use revision checks and preserve history.
- Introduce a workspace-scoped feed and open operation with typed destinations. Resolve the opaque occurrence ID, recheck eligibility and resume the right interaction. Keep the existing mood endpoints as compatibility views. Treat opening, dismissing and confirming progress as distinct events.
- Add **Me → Settings → Reminders** with independent Sessions, Check-ins and Actions switches. Keep item-level enable, edit, pause/resume and disable controls. A category switch gates delivery while preserving item preferences. Check-ins belong to exactly one category. Preserve existing mood opt-ins during rollout.
- Acceptance includes a Friday To-do with no execution time and a Thursday evening reminder. Turning Actions off hides it, and completing it from another device prevents a stale tap from reopening the task.

## 3. Recurring actions and session preparation

- Activity and practice reminders are implemented for confirmed, active actions. Configure daily, weekday or weekly delivery from **Me → Settings → Reminders**. The saved IANA timezone determines the reminder date. Opening a banner starts or resumes that date in the existing flow. A confirmed outcome clears that date's reminder and leaves future occurrences scheduled. Schedule settings have their own revision and preserve the action agreement and attempt history.
- Add occurrence-level progress to repeating generic To-dos.
- Give upcoming appointments a stable ID, timezone, revision and cancellation state in workspace storage. Reconcile existing private schedules and client-local schedules when the owner confirms them. Expand owner discovery to include appointments for people with no action records.
- Let users confirm a lead time for appointment and preparation reminders. Include the reminder purpose in occurrence identity so both can coexist. Resolve each tap to the specific appointment and reviewed brief, with user-initiated sharing. Define expiry against the appointment so preparation can span midnight. Moving or cancelling a session invalidates old notifications.
- Verify all specialized and generic destinations, early completion, repeat occurrences, same-day appointments, date changes across timezones and preparation across midnight.

## 4. Context and device delivery

- Every category now explains why a reminder matters. Record mood keeps its own prepared card, opening and safety skip. Activity, practice, To-do and session cards carry `text`, which is the saved action name or the day of the session, and `context`, which is one short reason or a neutral line.
- `ReminderContextService` writes the reason. Each reminder service still decides which reminder is due, asks for a sentence just before publishing, then checks eligibility again. A change made while the sentence is written always wins. The service cannot create, move, publish or suppress a reminder.
- The provider sees the current step, the person's own approved words and the reviewed summary point for that action. For a session it sees only the “For next time” points of the latest reviewed summary. Transcripts, facts, schedules, other actions and earlier reminder sentences are never sent.
- The line should feel like a friend reminding the person. The model first copies the words that state the reason, then says what they mean in fresh, warm words. Only the friendly line is saved and shown. The card never shows the copied words or where they came from.
- `reminder_grounding.py` checks the copied words before anything else. An action reason starts at “to”, “so” or “because” and runs to the end of its sentence. A session line starts from one whole topic. A source with negation, contrast, doubt, aversion, a question, or both “I” and “you” is not sent. It then refuses a friendly line with negation, a name from the plan, a new amount, a date or frequency, pressure, a promise, or medical or crisis wording.
- A second, separate request checks what patterns cannot: that the line means the same as the reason, adds nothing, names nobody and is kind. It returns only yes or no. Anything short of four clear answers shows the neutral line.
- These checks lower the risk and do not prove meaning. The second opinion comes from the same model, so review real output with fictional sessions before turning this on. The patterns are English, so agreements in other languages show the neutral line.
- Each occurrence allows two provider requests: one to write and one to check. The occurrence is claimed before the first request and is never retried. A disabled feature, missing key, timeout, provider error or refused line shows neutral wording on time. The saved line is hidden when its action, own words or reviewed summary point changes, and it is deleted with the action.
- Set `CONTEXTUAL_REMINDERS_ENABLED=true` with `MOOD_REMINDERS_ENABLED=true` to turn it on. It uses `OPENAI_MOOD_PREPARATION_MODEL`.
- iOS remote delivery uses Expo Push Service alongside the existing foreground feed. On iPhone the notification is the reminder, and the in-app card is not shown. It says only “You have a reminder in Moodi.” by default, because other people may see a locked screen. The name and reason then never leave the backend.
- A person can turn on **Show reminder details** under the iPhone switch. The title is then the To-do, activity or practice name, or the day of the session, and the body is the same line the web card shows. This text passes through Expo and Apple. Mood check-ins use fixed wording, because their prepared text can mention how someone has been. An older To-do without a saved title, and an activity or practice that names a medical or crisis detail, stay discreet. The choice belongs to one iPhone and one account. It ends when notifications are turned off or the person signs out, and existing registrations start discreet.
- The routing data carries only the reminder ID. The shared scheduler rechecks the existing ready occurrence before dispatch. A separate delivery record deduplicates each device and occurrence across worker restarts. Explicit throttling can retry within the publication window. An ambiguous send is recorded without replay. Expo receipts remove stale registrations.
- The iPhone switch is available in **Me → Reminders** for private accounts and opted-in standalone development backends. The temporary native guest workspace cannot receive push, so it shows no pop-up reminders on iPhone. Due actions still appear on Today. Native private sign-in stays in memory. After a cold launch, the user may need to sign in before opening a tapped reminder. Sign-out attempts to unregister the device before clearing the session.
- Push stays off until the backend has both `MOOD_REMINDERS_ENABLED=true` and `IOS_PUSH_ENABLED=true`. Set `EXPO_PUSH_ACCESS_TOKEN` on the backend if access-token protection is enabled for the EAS project. Keep the APNs key in EAS. Use the development profile in `moodi-mobile/apps/mobile/eas.json` with the EAS project linked to `com.moodi.app.dev`. The iOS build reads the linked project ID or `EXPO_PUBLIC_EAS_PROJECT_ID`.
- Verify app-closed delivery on supported devices, permission denial, offline/retry, duplicate callbacks, account switching and a notification tapped after cancellation. Verify that the push payload is discreet by default, carries only the reminder's name and its one line when details are on, and that push logs omit both. Stage rollout per category with the existing mood flow available throughout.

Session preparation reminders use the shared worker and the next saved appointment. Enable them in **Me → Reminders** and choose a lead time of one hour, one day or two days. The banner opens the existing pre-session summary and expires when the appointment starts. Rescheduling invalidates the previous reminder.
