# Next session

Requested by Mason on 2026-12-27.

## Why

The summary said “Meet Sunday, January 3, 2027, at 4 p.m.”, but the patient still had to type that
date into Journey.

## What happens now

1. **The AI proposes it.** Prompt `v0.15.0` returns an optional `next_session` with a day, a time, the
   exact words and the turns they came from.
2. **The server checks it.** `app/services/next_session.py` reads the days and times in those turns
   itself. The proposal is kept only when both people settled that exact day.
3. **The patient decides.** The app shows it under the summary. They confirm, adjust or dismiss it.
4. **Journey keeps it.** Confirming uses `PUT /reminders/session/appointment`, which Journey already
   used. Nothing else stores an appointment, and nothing is saved before the tap.

| What was said | What is offered |
|---|---|
| “Sunday, January 3, at four in the afternoon?” “It does.” | The day and 4:00 PM |
| “Sunday at four?” “Yes.” | The day. The patient chooses the time |
| “Around four”, “three or four”, “4 pm London time” | The day. The patient chooses the time |
| “Maybe Sunday”, “let me check”, “Sunday or Monday” | Nothing |
| “Next Thursday”, said on a Monday | Nothing, because it can mean two dates |
| “Sunday, January 4” when that is a Monday | Nothing |
| A day that was changed later in the session | Nothing, unless the final day is the one proposed |

A proposal that fails never costs the patient the summary. The reason is logged without any words from
the session.

## The offer

`GET /recordings/{id}/next-session` returns `{draft_id, date, time}` or null. A null `time` was not clear.
It follows the patient's edits: when they remove the point or change its day, there is no offer.

`PUT /recordings/{id}/next-session` with `{draft_id, answer}` remembers `confirmed` or `dismissed` for that
summary, and returns 409 when the summary has changed. It never saves an appointment. The answer is in
`{id}.next-session.json`.

## What stays the same

- Shared links and the PDF hold the approved summary text and nothing about the offer.
- Summaries made before `v0.15.0` have no offer. They open as before and are not generated again.
- The date has no timezone of its own. The app saves the appointment in the timezone it already uses.

## Checks

- `tests/test_spoken_schedule.py`: which days and times a sentence states.
- `tests/test_next_session.py`: settled, partial, tentative, changed and unproven agreements.
- `tests/test_next_session_offers.py`: Maya's session, answers, edits, old files, accounts and links.

The real model has not been run on the new prompt. That costs money, so it only runs on request.
