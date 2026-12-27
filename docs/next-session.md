# Next session

Requested by Mason on 2026-12-27.

## Why

The summary said “Meet Sunday, January 3, 2027, at 4 p.m.”, but the patient still had to type that
date into Journey.

## What happens now

1. **The AI proposes it.** Prompt `v0.15.0` returns an optional `next_session` with a day, a time, the
   exact words and the turns they came from.
2. **The server checks it.** `app/services/next_session.py` reads the days and times in those turns
   itself. The proposal is kept only when the therapist names their next meeting and that exact day,
   the client answers with a plain yes, and a point under “For next time” says the same.
3. **The patient decides.** The app shows it under the summary. They confirm, adjust or dismiss it.
4. **Journey keeps it.** Confirming uses `PUT /reminders/session/appointment`, which Journey already
   used. Nothing else stores an appointment, and nothing is saved before the tap.

The card also sends `expected`, the appointment the patient was shown or null. The server compares it and
saves under one lock, and returns 409 when another tab or device changed the appointment meanwhile. Nothing
is saved then, and the card shows the newer value. This covers Confirm, Replace, Adjust, and Change after
saving. Journey's own editor sends no `expected` and works as before.

| What was said | What is offered |
|---|---|
| “We'll meet Sunday, January 3, at four in the afternoon. Does that work?” “It does.” | The day and 4:00 PM |
| “We'll meet Sunday at four.” “Yes.” | The day. The patient chooses the time |
| “We'll meet Sunday around 4 pm.” “Sure.” | The day. The patient chooses the time |
| The time is missing from the summary point, or is different there | The day. The patient chooses the time |
| “Try the breathing Sunday at 4 pm.” “Okay.” | Nothing. It is a task |
| “Is your appointment with the dentist Sunday at 4 pm?” “Yes.” | Nothing. It is with someone else |
| “Could we meet Sunday at 4 pm?” “Yes, but pending my boss's approval.” | Nothing. It is not settled |
| “We'll meet next Thursday”, said on a Monday | Nothing, because it can mean two dates |
| “We'll meet Sunday, January 4” when that is a Monday | Nothing |
| Another day, another time, “if”, “actually” or “can't” after the yes | Nothing |

The check works from a short list of words, not from a list of mistakes. The turn that names the meeting
and the client's whole answer may use only plain words about meeting, days and times. Anything else means
no offer. So some real agreements are missed, for example “Yes, I'll bring my notes” or a goodbye with “if
you need to cancel, call me”. That is on purpose. A missed offer costs the patient one entry in Journey,
and a false one could put a wrong appointment there. After the yes nobody can list every way to change
one's mind, so the patient's own tap stays the last check.

A proposal that fails never costs the patient the summary. The reason is logged without any words from
the session.

## The offer

`GET /recordings/{id}/next-session` returns `{draft_id, date, time}` or null. A null `time` was not clear.
It follows the patient's edits: when they remove the point or change its day, there is no offer. When they
remove or change its time, they choose the time.

`PUT /recordings/{id}/next-session` with `{draft_id, answer}` remembers `confirmed` or `dismissed` for that
summary, and returns 409 when the summary has changed. It never saves an appointment. The answer is in
`{id}.next-session.json`.

## What stays the same

- Shared links and the PDF hold the approved summary text and nothing about the offer.
- Summaries made before `v0.15.0` have no offer. They open as before and are not generated again.
- The date has no timezone of its own. The app saves the appointment in the timezone it already uses.

## Checks

- `tests/test_spoken_schedule.py`: which days and times a sentence states.
- `tests/test_next_session.py`: plain agreements, and tasks, other people's appointments, conditions and
  changes of mind that offer nothing.
- `tests/test_next_session_offers.py`: Maya's session, answers, edits, old files, accounts and links.

The real model has not been run on the new prompt. That costs money, so it only runs on request.
