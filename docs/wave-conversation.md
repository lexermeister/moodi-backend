# How Wave holds a conversation

Wave should sound like it listened. This page covers what it says around the drafts, what happens to
a draft when someone changes the subject, and how to check both. Nothing here changes how something is
saved: only the person's own yes to a draft on the screen writes it.

## What it does

- **Answers the person first.** When someone tells Wave something, it answers with one of the app's own
  sentences, such as "I'm glad you told me." The planner only picks which one. Anything else it writes
  is not shown, so blame, advice and guesses do not have to be recognised. "That sounds hard" and the
  other sorry sentences need the person to have said that it was hard. No sentence approves of
  anything, because the planner may have missed what it would be approving of.
- **Says what is saved from what is stored.** If they ask whether something was saved, or an answer talks
  about saving, Wave names the draft that is not saved yet, says that nothing was saved, or points to
  the receipts. The planner's words and earlier replies never count as proof.
- **Answers questions from what it can check.** The planner only says what a question is about, and the
  app writes the answer, with or without a question mark. See [Questions](#questions).
- **Takes no for an answer.** After a no to a check-in or a note, or "I just wanted to tell someone",
  neither is offered again in that chat. They can still ask for one, and can still report an action.
- **Hears someone out.** After "I just wanted to tell someone", Wave does not list the plan, draft a
  report or offer anything for that message, whatever the planner chose. What they add later is heard
  too, until they ask to log something. A report the planner is sure of still gets a draft then.
- **Takes a report again after a no.** If they tell the same thing again, or say "log it after all",
  they get a new draft. It needs its own yes, and the old buttons stay closed.
- **Asks only for what is missing.** A score they gave earlier in the chat for today is used, and the
  draft shows it. A practice with one tension score asks only for the other one. Wave asks how tense
  they felt, from 0 relaxed to 10 very tense, and the draft also shows each score the way the app does,
  from 0 very tense to 10 very relaxed: “7/10 (relaxed 3/10)”.
- **Lets a correction replace what it corrects.** "4, not 5" changes the score that is 5. If two scores
  are 5, Wave asks which one. A different day keeps the report and its details.
- **Keeps a draft through an interruption.** A side question leaves the draft and its buttons in place.
  Another report or a note sets it aside, says so, and brings it back afterwards.
- **Never treats an old yes as a new one.** A draft that came back is a new offer. Its earlier buttons are
  closed, and a bare "yes" only shows it again with the question "Does this look right?".

## What someone wants

The planner says what a message is for before it picks an operation. Structured output is written in
order, so `intent` and `plan_question` come first in the schema and the operation follows from them.

| `intent` | Example | What may happen |
| --- | --- | --- |
| `question` | What should I focus on today, based on my therapy session? | An answer in the chat |
| `request` | Prepare for my next session. | A screen opens, or a reminder changes |
| `report` | I did the breathing for four minutes. | A draft that needs a yes |
| `conversation` | My session was rough. | A reply, with no screen |
| `unclear` | My session prep | A button. Nothing opens until they tap it |

The app holds the planner to it, without looking for words in the message:

- **Only a request opens a screen or changes a reminder.** Without one, the planner sees the plan and
  decides again. If it still picks a screen, Wave offers a button.
- **A question about the plan is answered from the plan.** `plan_question` says which part: a day, a
  time, what it involves, why it was agreed, or its status. If the planner picks a screen, a search or
  "no opinion" beside it, the plan still answers. "Remind me what I agreed to do today" counts as a
  question even when the planner calls it a request.
- **A search does not hide the plan.** When the app looks something up because of a word in the message,
  the planner gets the plan beside what was found.

This does not replace a planner that misreads the meaning itself. A question labelled as a request to
prepare for a session, with no `plan_question`, would still open the screen.

## Questions

Wave coordinates the tasks around therapy. It is not a therapist and does not give general advice, so no
sentence the planner writes is ever shown as an answer.

| They ask about | The answer |
| --- | --- |
| What there is to do on a day | What is planned for it with its times, what is logged, and what comes later. For today, buttons to start |
| When something is, or what it involves | Its next date, time, repeat, length and agreed task |
| Why something was agreed | One or two lines of the session summary they reviewed, or that it does not say |
| Whether something is open, done or logged | The plan and its confirmed entries, read in that turn |
| An action's reminder | The setting the scheduler would use, and whether reminders are turned off |
| Something from before this chat | Their saved records, found and read again each time |
| Something they said in this chat | Their own sentence, whole and in quotes |
| Whether something was saved, sent or went through | The draft that is not saved yet, that nothing was saved, or the receipts |
| What the numbers on their mood scale mean | The two ends of the scale in their plan |
| What Moodi can do | One fixed description |
| A change to medication | The fixed reply to ask a prescriber or pharmacist |
| Anything else: a verdict, a diagnosis, advice, a prediction, a fact Wave was not given | "That’s not something I can answer, but I’m glad you brought it up." |

When the last kind of question is about something in their plan, Wave says "I can’t tell you what’s right
for you there" and adds what they agreed. A reason is always a line they reviewed, found again each time.
It is never written by the planner and never kept in the chat.

The last reply can come with an offer to keep the question as a note. That needs a yes and a look at the
draft, like any note. It is not offered after a no, beside a draft, or right after a support message.
Support for self-harm comes before every row.

## Where it lives

- `wave_words.py` holds the sentences Wave may say, and the plain cases the app settles from the
  person's words. A rule that answers without the planner has to match the whole message and may not
  allow a word that could mean something else. "I can't say I want to live" is not a refusal to give a
  number. The instructions list the same sentences, and a test keeps the two together.
- `wave_plan.py` writes every answer about the plan. It uses the same schedule rules as Home.
  Finishing one day of a repeating to-do closes that day only, and its next one stays planned. A one-off to-do
  is done for good.
- `WaveAgent.unless_they_asked` and `WaveAgent.from_the_plan` hold an operation to what the person wants.
- `WaveAgent.converse` chooses every reply in plain conversation. `wave_response.py` has the wording.
- `WaveAgent.only_telling` and `WaveAgent.told_again` check the planner's choice in those two cases. They
  add no model call. Support for self-harm and the reply about medication still come first.
- `StoredRun.wave_refused` holds the last report they left unlogged, for as long as the chat lasts. The
  planner does not see it. It opens again only for the same words in a report that names the action or
  one of its details, or for a plain request to log it, and only if that action has not changed. A
  bare "log it" counts right after the no.
- `StoredRun.wave_waiting` holds what was set aside. Each item is checked against the plan again when it
  comes back. If the plan changed, it is left unsaved and Wave says so.
- Support comes first. Nothing unsaved is brought up in a support reply or in the turn after it.

No step adds a model call. An older backend ignores `wave_waiting` and `wave_refused`, so a rollback loses
only drafts that were set aside or left unlogged. While Wave waits to hear which score to correct, the stored chat has one field that an
older backend refuses.

Release the app with or before the backend. An older app still works, but it shows a returning draft
above the receipt, and it does not ignore a second tap on Save that lands on the returned draft.

## Checking it

`tests/wave_conversations.py` has 20 fictional conversations, each with what Wave must say, show and
save after every message. The planner is scripted, and in some of them it gets things wrong on purpose.
`tests/test_wave_interruptions.py` covers replays, outages, distress and other workspaces.
`tests/test_wave_grounding.py` has the planner make things up on every route, and checks that the reply
is the same whatever it writes.
`tests/test_wave_intent.py` covers questions, requests and unclear messages that name the same things, and
replays the two questions about today that both live models got wrong on December 27, 2026.
`tests/test_wave_live_replays.py` replays two turns that a live planner got wrong, with the decisions it
made, and then with other words and other decisions.

```bash
uv run pytest tests/test_wave_conversations.py tests/test_wave_interruptions.py \
  tests/test_wave_grounding.py tests/test_wave_live_replays.py tests/test_wave_words.py
```

Set `MOODI_WAVE_TRANSCRIPTS` to a folder to keep the conversations as JSON. To compare with another
version, copy `wave_conversations.py` and `test_wave_conversations.py` into its `tests` folder.

The `natural` flow of the browser check runs the same kind of conversation in the app. The planner there
makes the two live mistakes as well: in `natural` for sharing, in `maya` for the walk told twice.

## Before and after

The same messages and the same planner decisions, on 3a65e3d and with this change. On 3a65e3d, 17 of the
20 conversations go wrong, one of them only because that version has no reply about the scale. No
conversation uses more model calls than before.

| They say | Before | Now |
| --- | --- | --- |
| Mood was 5 out of 10, and my energy was 3 out of 10. | Draft: mood 5, energy 3 | The same |
| I also took the five-minute walk and felt calmer after. | Draft: walk. "I left “Mood check-in” unsaved." The scores are gone. | "I’ve set your mood check-in aside. It isn’t saved yet." Draft: walk |
| *taps Save* | Walk saved | Walk saved. "Your mood check-in is still here, not saved yet." Draft: mood 5, energy 3 |
| Save it | Nothing to save | Mood check-in saved |

| They say | Before | Now |
| --- | --- | --- |
| Today was rough. My manager moved the deadline again and I couldn’t focus. | "Would you like to record that as today’s mood check-in?" | "That sounds hard. Would you like to record that as today’s mood check-in?" |
| No thanks | "Of course. I’ll leave it unlogged." | The same |
| I also snapped at my sister and I feel bad about it. | "Would you like to record that as today’s mood check-in?" | "I’m sorry to hear that." |

| They say, with mood 5 and energy 3 in the draft | Before | Now |
| --- | --- | --- |
| 4, not 5 | Mood 4, energy 3 | The same |
| 2, not 3 | Mood 2, energy 3 | Mood 4, energy 2 |
| Actually, change my mood from 4 to 6 | "You mentioned 4 and 6 for your mood. Which one should I use?" | Mood 6, energy 2 |

| They ask | The planner writes | Before | Now |
| --- | --- | --- | --- |
| Was my boss unfair? | Your boss was cruel and unfair. | The planner's sentence | "That’s not something I can answer, but I’m glad you brought it up. I can keep it as a note for your next session, if you’d like." |
| Did it go through? | It went through. | The planner's sentence | "Your mood check-in isn’t saved yet." |
| How long was it? | You said 12 minutes. | The planner's sentence | "You said: “I walked for 12 minutes”" |
| What's done today? (after a skipped walk) | | "Done today: take a five-minute walk." | The walk is listed as still open |

## Where it is limited on purpose

- **No opinions or advice.** This also holds for harmless questions, such as "Is 3 out of 10
  low?" or "How do I sleep better?".
- **One wording for all of those.** Several questions in a row get the same sentence.
- **"Who can see this?" is not answered.** Guest, private and shared use differ, and no agreed sentence
  covers them. It needs wording from the product owner, not from a model.
- **Answers name facts and do not discuss them.** "Did I do my walk?" gets the last entry and its outcome,
  not whether that was good.
- **A quote is their whole sentence,** also when they asked for one detail in it. If the planner points at
  words they did not use, there is no quote. Words about self-harm are not quoted back.

## What this does not show

- The planner's choices. They are scripted here, and no live model has been asked since the two live
  mistakes were fixed. One that does not copy a sentence exactly gets "Thanks for telling me." or "I
  hear you.", and one that names the wrong kind of question gets the fixed reply. Both are safe but
  plainer. Run the [Wave benchmark](wave-benchmark.md) before relying on it. It has few questions of
  this kind, so ask some by hand as well. The intent questions there are written to measure exactly this.
- A refused report told again in other words. The instructions cover it, but the planner decides. The
  same goes for a report that names no action and no detail, such as "I did it".
- Every question without a question mark. The common ways to start one are recognised. For another, the
  planner's choice decides, and without one the reply is "I hear you.".
- Other languages. The word rules are English. Anything they do not recognise goes to the planner.
- A person who says no and changes their mind without saying so. Wave waits for them to ask.
- A score they change after saving. Wave points to the saved check-in, which they can edit there.
