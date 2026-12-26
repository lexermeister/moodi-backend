# Reminder to Wave handoff

Status: local prototype for Mason's review, 2026-12-26. Not pushed, merged or deployed.

Updated on `claude/wave-agent-continuity`: an outcome chosen here now shows a draft first, and is saved
only after **Save**. The base commits below are those of the original handoff.

| Repository | Base commit (`claude/wave-chat-redesign`) | `origin/main` contained in it |
| --- | --- | --- |
| moodi-backend | `37bac00d261d2a85d1c22600f875097603366727` | `9d294846291a8e9a72d8fd0752a2e7dd0fe92e57` |
| moodi-mobile | `95f06e523cc9d2a21d9777995899cfbdd476e5df` | `04830d0281f152cc507b172e6c87233fb4f11f31` |

## What changes for the person

Opening a reminder used to go straight to a guided form or the pre-session page. Now Moodi opens the
chat with the reminder's name, the reason that was already written for it, and the one or two things
that make sense next. The guided form is one tap away, and still opens by itself when the chat cannot.

| Reminder | Moodi says | Buttons |
| --- | --- | --- |
| Check-in | The prepared reminder text | **Check in** (guided) |
| Activity | Name, reason, “Let me know how it goes.” | Finished · Did part of it · Skipped it · Open activity (guided) |
| Practice | Name, reason, “Let me know how it goes.” | **Practice now** (guided) · Finished · Did part of it · Skipped it |
| To-do | Name, reason, “Let me know how it goes.” | Finished · Did part of it · Left it undone · Open to-do (guided) |
| Session | “Your next session is tomorrow.”, reason | **Prepare for session** (pre-session page) |

An activity with no agreed choice yet, or an alert sent before its day, has only the guided button.
Nobody can report how tomorrow went.

## Who owns what

- **Scheduler and reminder services** own schedule, occurrence, preferences, publication, delivery and
  the reason line. They are unchanged. Nothing here schedules, sends or repeats a reminder.
- **Client** names the reminder that was opened. It never sends the reminder's words.
- **Wave** reads the reminder again from the same services as the feed, says one deterministic opening
  and offers typed choices. Reports, receipts and consent are the existing Wave paths.

```
tap on notification or card
  └─ GET /reminders                      existing, authenticated, finds the exact id
       ├─ not there → nothing opens      existing behaviour
       └─ POST /wave/{run} {reminder}    new typed turn, no model call
            ├─ current   → opening + offer, nothing saved
            ├─ closed    → one line, no offer
            └─ error, offline, Wave off, Wave busy, no answer in 6 seconds
                         → existing POST …/open and guided form
tap on a choice
  ├─ outcome → existing choice turn → draft → Save → existing save → receipt
  └─ guided  → GET /reminders again → existing POST …/open → form
               └─ no longer there → “That reminder has passed or changed.”
```

## Contract

`WaveTurn.reminder`, optional:

```json
{"kind": "activity", "reminder_id": "…", "action_id": "…", "local_date": "2026-12-26", "time_zone": "Europe/Belgrade"}
```

- `kind` is `check_in`, `todo`, `activity`, `practice` or `session`. `action_id` is required except for
  `session`. The day and timezone are the ones on the feed's card, and are left out when it has none.
- Every value has to match the card the services would show now. That covers workspace, action,
  occurrence, schedule, preferences, confirmation, publication, expiry and completion.
- A reminder is a turn of its own. It cannot arrive with a choice, a cancel or an activity selection.
- The action's revision is read before the card and kept with the open question. A later answer is
  refused if the plan changed in between, by the existing check.
- `WaveOffer.kind` gains `reminder`, for an offer with only a guided button. `WaveChoice.destination`
  gains `mood`, `activity`, `todo` and `brief`. Destinations are never sent back, as before.
- The iPhone payload is unchanged: a reminder id and discreet words.

An older backend rejects the new field, and the client then opens the guided form. An older client
never sends it.

## Overlap with the response-language project

All new words live in `app/services/wave_reminders.py`. `wave_agent.py` gets one branch beside
`activity_action_id` and no change to a prompt, the planner, or an existing reply. To localize the
opening, change that one module.

## Acceptance

1. Opening makes no model call and writes no entry, attempt, outcome or draft. A prepared check-in stays
   untouched until **Check in**.
2. The words come from the server's current card. The request has no field for text.
3. Expired, completed, rescheduled, paused, unconfirmed and switched-off reminders get the closed line,
   “That reminder has passed or changed, so I haven’t logged anything.” So does another workspace's
   reminder. No choices are shown.
4. A wrong action, kind, day or timezone for a real id is closed too.
5. Repeating a turn returns the stored reply. Tapping the same reminder while its question is still open
   shows that question again without a new turn.
6. An outcome is saved once, for the reminder's own day, only after the person saves the draft. A plan
   that changed after the opening is left unlogged. “Don’t log it” still works. A step already logged in
   the guided form is not logged again from the chat.
7. Chat off, offline, failing or busy: the guided form opens for the same occurrence and the chat shows
   no failed message.
8. Cold and warm iPhone taps both reach the handoff. Guests get no push. Private and guest data stay
   apart.
9. A dismissed, unopened or expired reminder never reaches Wave.
10. A lock-screen notification is as discreet as before.
11. The opening fits 320, 390 and desktop widths.

## How it is checked

- `tests/test_wave_reminders.py` covers 1 to 6 and workspace isolation, with the real scheduler and stores.
- `waveConversation`, `reminderHandoff` and `iosPushReminders` in the mobile tests cover the reference, a
  repeated tap, the fallback, and warm and cold notification taps.
- `MOODI_REVIEW_WAVE=1` with `tests.web_review` runs the `reminder*` flows in Chrome, for 1, 5 to 7, 9 and
  11. The scheduler publishes the reminders, and the replies are scripted.
- Nothing here has been tried with a push to a real device or a live model.

## Decisions to review

- A check-in keeps the guided form as its action, because the prepared question and the mood scale live
  there. Typing “four out of ten” still goes through the chat's own consent question.
- The session reminder now takes one more tap to reach the pre-session page.
- The chat clears after five idle minutes, as before. An opening left longer than that is gone, and the
  step can still be logged from Today.
- As before, a notification tapped while Moodi's sheet is open waits until the sheet closes, so it never
  replaces a form or an unanswered question.
