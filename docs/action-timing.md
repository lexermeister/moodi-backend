# Action timing

Approved by Mason on 2026-12-26.

## Why

The therapist review page asks "Does this match the session and agreed next steps?", but an action
could reach it with no date, or with no timing at all. The app matched a few fixed phrases, so
"second evening after the session" and "before lunch" were never turned into a schedule, and nothing
stopped someone from adding an action without the time it needs.

## What happens now

1. **The AI suggests the schedule.** For every action whose timing came up in the session, however
   vaguely, extraction returns a date, a time and a repeat. "Before lunch" becomes 12:00. When the
   session said nothing about when, there is no suggestion and the schedule stays optional.
2. **The person approves it.** Suggestions fill the Schedule card. They can change everything.
3. **A required time is required.** The AI marks `time_required` when the agreement ties the action to
   a time of day. Without a date and a time, that action cannot be added, and the time cannot be
   removed afterwards. The server enforces both, whoever asks: the app today, an agent later.
4. **The agreed wording is not shown** next to a suggested schedule, on the review card or on the
   therapist page. The schedule says it.

## Repeats

A schedule repeats on chosen weekdays or every few days, never both.

| Field | Meaning |
|---|---|
| `days` | Weekdays, `monday` to `sunday`. The first date falls on one of them. |
| `every_days` | Every 2 to 30 days, counted from the first date. |
| `repeat` | `daily`, `weekdays`, `weekly` or null. Kept for saved data and installed apps. |

`repeat` always follows the other two. A pattern it cannot express is reported as `weekly`, so an
older app may name the wrong days, but it still loads. Reminders always use the exact pattern. A request with only `repeat` still
works, and so does one from an older app that changes `repeat` and returns the other fields untouched.

On the Schedule card, Repeat is a switch. The day buttons and "Every few days" only appear while it is
on.

An action is tracked once per day, so "twice a day" is not a repeat. The AI suggests one time and
keeps "twice a day" in the task.

## Approaches considered

- **Show the agreed wording to the therapist.** Smallest change, but it leaves the reader to work out
  the date. Mason decided against it.
- **Weekdays only.** Simpler, but "every other day" and "every two weeks" have no exact form.
- **Weekdays or every few days.** Chosen.

## What stays the same

- Summaries made before prompt `v0.14.0` have no suggestion. They keep the phrase matching in the app
  and the agreed wording, so nothing disappears from them.
- Saved actions keep their schedule. The required-time rule covers actions added from new summaries.
- Reminders stay off until the person turns them on.
- A single action keeps its agreed day, even when it is approved later. A repeat approved later starts on its
  next day instead, and keeps its agreed length.

## Checks

- `tests/test_action_timing.py`: repeats, old data, older apps, suggestions, and the required time.
- `scripts/evaluate_action_prompt.py` runs the real prompt on fictional sessions. It costs money, so it
  only runs on request.
