# How Wave holds a conversation

Wave should sound like it listened. This page covers what it says around the drafts, what happens to
a draft when someone changes the subject, and how to check both. Nothing here changes how something is
saved: only the person's own yes to a draft on the screen writes it.

## What it does

- **Answers the person first.** The planner may write one short sentence about what they just said.
  The app adds its own question after it. The sentence is left out if it asks, advises, explains,
  promises, names a condition or person they did not mention, claims to have saved something, or runs
  past 160 characters. It is also left out when saved records are in view.
- **Takes no for an answer.** After a no to a check-in or a note, or "I just wanted to tell someone",
  neither is offered again in that chat. They can still ask for one, and can still report an action.
- **Asks only for what is missing.** A score they gave earlier in the chat for today is used, and the
  draft shows it. A practice with one tension score asks only for the other one.
- **Lets a correction replace what it corrects.** "4, not 5" changes the score that is 5. If two scores
  are 5, Wave asks which one. A different day keeps the report and its details.
- **Keeps a draft through an interruption.** A side question leaves the draft and its buttons in place.
  Another report or a note sets it aside, says so, and brings it back afterwards.
- **Never treats an old yes as a new one.** A draft that came back is a new offer. Its earlier buttons are
  closed, and a bare "yes" only shows it again with the question "Does this look right?".

If the planner says something was saved when nothing was, the app replaces it with what is not saved.

## Where it lives

- `wave_words.py` holds the plain cases the app settles from the person's words, and the filter for the
  planner's sentence. A rule that answers without the planner has to match the whole message and may
  not allow a word that could mean something else. "I can't say I want to live" is not a refusal to
  give a number.
- `StoredRun.wave_waiting` holds what was set aside. Each item is checked against the plan again when it
  comes back. If the plan changed, it is left unsaved and Wave says so.
- Support comes first. Nothing unsaved is brought up in a support reply or in the turn after it.

No step adds a model call. An older backend ignores `wave_waiting`, so a rollback loses only drafts that
were set aside. While Wave waits to hear which score to correct, the stored chat has one field that an
older backend refuses.

Release the app with or before the backend. An older app still works, but it shows a returning draft
above the receipt, and it does not ignore a second tap on Save that lands on the returned draft.

## Checking it

`tests/wave_conversations.py` has 20 fictional conversations, each with what Wave must say, show and
save after every message. The planner is scripted, and in some of them it gets things wrong on purpose.
`tests/test_wave_interruptions.py` covers replays, outages, distress and other workspaces.

```bash
uv run pytest tests/test_wave_conversations.py tests/test_wave_interruptions.py tests/test_wave_words.py
```

Set `MOODI_WAVE_TRANSCRIPTS` to a folder to keep the conversations as JSON. To compare with another
version, copy `wave_conversations.py` and `test_wave_conversations.py` into its `tests` folder.

The `natural` flow of the browser check runs the same kind of conversation in the app.

## Before and after

The same messages and the same planner decisions, on 3a65e3d and with this change. On 3a65e3d, 16 of the
20 conversations go wrong. No conversation uses more model calls than before.

| They say | Before | Now |
| --- | --- | --- |
| Mood was 5 out of 10, and my energy was 3 out of 10. | Draft: mood 5, energy 3 | The same |
| I also took the five-minute walk and felt calmer after. | Draft: walk. "I left “Mood check-in” unsaved." The scores are gone. | "I’ve set your mood check-in aside. It isn’t saved yet." Draft: walk |
| *taps Save* | Walk saved | Walk saved. "Your mood check-in is still here, not saved yet." Draft: mood 5, energy 3 |
| Save it | Nothing to save | Mood check-in saved |

| They say | Before | Now |
| --- | --- | --- |
| Today was rough. My manager moved the deadline again and I couldn’t focus. | "Would you like to record that as today’s mood check-in?" | "A deadline that keeps moving makes a day hard. Would you like to record that as today’s mood check-in?" |
| No thanks | "Of course. I’ll leave it unlogged." | The same |
| I also snapped at my sister and I feel bad about it. | "Would you like to record that as today’s mood check-in?" | "Snapping at someone close can stay with you." |

| They say, with mood 5 and energy 3 in the draft | Before | Now |
| --- | --- | --- |
| 4, not 5 | Mood 4, energy 3 | The same |
| 2, not 3 | Mood 2, energy 3 | Mood 4, energy 2 |
| Actually, change my mood from 4 to 6 | "You mentioned 4 and 6 for your mood. Which one should I use?" | Mood 6, energy 2 |

## What this does not show

- The planner's own wording and choices. The sentences above are scripted, and no live model was asked.
  Run the [Wave benchmark](wave-benchmark.md) before relying on them.
- Other languages. The word rules are English. Anything they do not recognise goes to the planner.
- A person who says no and changes their mind without saying so. Wave waits for them to ask.
- A score they change after saving. Wave points to the saved check-in, which they can edit there.
