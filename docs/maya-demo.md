# Maya flagship demo

Status: merged on 2026-12-27. Both routines start on the day of the session since
`claude/maya-home-plan-today`, which has been checked offline only.

One fictional therapy week, told as **Remember → Do → Reflect**, that can be repeated at any time of
day with the real services behind every step.

## Design

### Approaches considered

| Approach | Why it was or wasn't chosen |
| --- | --- |
| **A clock for each demo workspace** (chosen) | “Tonight at nine” can arrive on stage. The real reminder engine, Wave, Journey and the report run unchanged, because they only ask what time it is. Costs one injected `now` in the backend and one `appNow()` in the app. |
| Backdate the session by a week | No clock needed, but the first check-in the judge logs would sit after the week it starts, and every date in the transcript would already be over. |
| Reschedule the action to “now” | Fewest changes, but it edits the plan the patient just approved. |

### The demo clock

`DemoClock` belongs to one guest workspace and holds only the distance from real time, in that
workspace's folder. It moves forward and never back. Private and standalone services are built without
one and read real time as before. Workspace expiry, share links and every other security limit stay on
real time everywhere.

### Dates

The transcript is a template. When it is loaded, its dates are written from the visitor's own calendar
day, so a demo on Monday, January 4 says “today, Monday, January 4”. Both routines start that day, so
Home and Moodi have something to do as soon as the plan is approved. No timezone is named, so the app
uses the device's. The to-do lands on the third day, or the Monday after it when that is a weekend,
because it is an email to a manager.

| | Counted from the session | On Monday, January 4, 2027 |
| --- | --- | --- |
| Session | Day 0 | Mon, Jan 4 |
| Mood check-in | From day 0, every day, 9:00 PM | From Mon, Jan 4 |
| Box breathing, 5 minutes | Days 0, 2, 4 and 6, 9:30 PM | Mon, Wed, Fri and Sun, from Jan 4 |
| Email to the manager | Day 3, no time agreed | Thu, Jan 7 |
| End of the simulated week | Day 7, 9:00 AM | Mon, Jan 11 |
| Next session | Day 7, 4:00 PM | Mon, Jan 11 |

The times are fixed, not worked out from the clock, so the session always reads the same. **Next
reminder** is whatever the real scheduler has next:

| The plan is confirmed | First press | Second press |
| --- | --- | --- |
| Before 9:00 PM | Tonight's mood check-in, 9:00 PM | Tonight's breathing, 9:30 PM |
| 9:00 to 9:15 PM | The same. Tonight's reminder can also arrive by itself | The same |
| 9:15 to 9:30 PM | **Tonight's breathing.** The check-in reminder has passed | Tomorrow's mood check-in |
| After 9:30 PM | Tomorrow's mood check-in | The mood check-in on day 2 |
| After midnight, for a session loaded before it | That evening's mood check-in | The next evening's |

Tonight's check-in and breathing stay open on Home until midnight, so they can be logged at any hour
without a reminder. Time never moves back to reach one.

### Home after the plan is approved

The one To do list shows at most five rows, counting a session that still needs a review. What is open
now comes first. With fewer than three rows it is topped up with the nearest planned actions, and a row
for another day says **Tomorrow** or **Later**. Right after the approval it reads Record mood, Practice
breathing, and Ask which deadline comes first (Later). After tonight's check-in, Record mood comes back
as Tomorrow. That row opens the plan with its next date and saves nothing. Moodi's suggestions and
**Waiting today** never include it.

### Demo controls

The routes exist only in the guest workspace service, behind its cookie, workspace header and origin
checks. They also need Maya's session, and stop working if the workspace holds a recording of the
visitor's own. Nothing moves until the patient has approved the actions.

| Route | Does |
| --- | --- |
| `GET /api/demo/cycle` | Demo time, stage, next reminder, IDs of simulated records |
| `POST /api/demo/cycle/advance` | Moves the clock to the next approved reminder and runs the real scheduler |
| `POST /api/demo/cycle/simulate` | Lives the rest of the week through the normal services |
| `GET /api/demo/cycle/report-link` | Whether this exact report may be shared, any link already made, and whether that link still shows this report |
| `POST`, `DELETE` same route | Make or revoke the read-only link. Making one runs the same check again |

Starting over is the existing `DELETE /api/demo/data`, which gives this browser a new workspace.

### Demo time and real recordings

A visitor's own session never meets demo time, in either order:

- **After time has moved**, `POST /api/recordings` answers 409 and keeps nothing. The app stops earlier:
  in place of the consent form it says to start over, which opens a new workspace on today's date.
- **After a recording of their own**, the controls stop for good in that workspace, even if the
  recording is deleted. One that is still only on the device stops them too.

The check and the save hold the demo's lock, so time can't move while a recording is being saved.
Private and standalone uploads don't pass through any of this.

### What a report link may contain

A presenter can choose any score, write their own reflections, change the plan and edit the report, and
then share the report they see. Their words and numbers are not judged. The server checks where the
report comes from, and makes a link only when all of this holds:

1. The week was simulated in this workspace, for this session, and there is no recording of the
   visitor's own.
2. **Every session behind the report is one the server wrote.** That is Maya's session and the session
   of every saved action, because a report counts them all. A real, removed or unknown one refuses it.
3. The request names the exact report on screen, by its ID and revision. After any later change the
   app has to show the new report first.
4. The person pressed **Confirm and create link**.

The link holds what the report shows: its period, ratings, action rows, the notes those rows display,
and each section with the person's edits. It leaves out the transcript, the records behind the report,
answers the report doesn't show, the personal note and the visitor's time zone. It is a copy, so later
changes don't reach it. The app then says that the link shows an earlier version, and offers to replace it.

The server can't tell whether typed words are true. Whatever a presenter types and the report shows can
be read by anyone with the link, so **type only fictional details**.

None of this applies to the plan's own link, which goes to a therapist for approval. That one still
accepts only text from the server's own reading of the transcript.

### Simulated week

The simulation walks the approved schedule in time order. At each step it moves the clock there and
saves through the same service a person's tap would use. A day that already has a confirmed record is
left alone, so pressing the button twice adds nothing. It starts the day after the session. The day of
the session belongs to the presenter: their check-in stays as they wrote it, and nothing is filled in
for them if they skip it. A check-in they started and did not finish is left alone too. It makes no AI call. The ID of
every record it makes is kept. The demo controls say once that the week is simulated. The rows in Journey
look the same as any other, and screen readers hear “simulated” on them.

The report's numbers, chart and outcomes are calculated from those records. Its words come from the
normal report prompt when someone opens it.

## What the session should produce

The summary, the actions and their wording come from the normal summary pipeline. The table is what a
correct extraction of this transcript looks like, and what the offline tests return. A live model will
word things differently.

| | Mood check-in | Breathing | To-do |
| --- | --- | --- | --- |
| Maya says | “Every evening, weekends too”, at nine | “Five minutes at half past nine in the evening, so I can settle before I go to bed” | “I'll email my manager and ask which deadline comes first”, with no time yet |
| What it is | One number for the whole day, and a note if she wants one | Box breathing for 5 minutes: in, hold, out, hold, four seconds each | One email with one question |
| Date | The day of the session | The day of the session | Day 3 |
| Time | 9:00 PM | 9:30 PM | **Empty** |
| Repeats | All seven days | Four days | Once |
| Reminder on the card | At scheduled time | At scheduled time | Off |
| Left to the patient | Nothing | Nothing | Choose a time and a reminder |

There is no fourth action. Maya mentions the gym and drops it, the lunch outside is a memory, and the
two-minute exercise happens in the room. The next session is not an action either. The summary offers
its day and time for Maya to confirm, and Journey then shows it. See [next session](next-session.md).

**The breathing guide says Hold because Maya agreed to box breathing.** It shows Breathe in, Hold, Breathe
out, Hold. For any practice whose approved step, technique or limits rule holds out, such as “no
breath-holding”, it shows Rest on those two sides. So the comfort wording in Maya's session is to stop
and go back to normal breathing. Keep phrases like “no holding” or “skip the holds” out of her transcript.

**The two reminders are preset by the demo, not by the AI.** Maya asks for both of them in the session,
but the summary has no field for a requested reminder. For her session only, the card starts at “At
scheduled time” when an action has an agreed day and time. The card says “The demo turned this reminder
on. You can change it.”, and the patient still has to add the action. Everywhere else, reminders start
off, as before.

The summary should say that low moments come back first and easier ones get missed, that asking a
question isn't failing, what was agreed, and what to look at next time.

### The manual step

Open the to-do. The day is filled in and Time says Optional. Choose 10:30 AM, set the reminder to “At
scheduled time”, and add it. Without a time it is saved for the day and has no timed reminder.

### The week that follows, for a session on January 4

| Day | Mood | Also recorded |
| --- | --- | --- |
| Mon, Jan 4 | The presenter's own, 5 | |
| Tue, Jan 5 | 4 | |
| Wed, Jan 6 | 3 | Breathing, felt 3 → 6 |
| Thu, Jan 7 | 7 | Email sent |
| Fri, Jan 8 | 5 | Breathing stopped early, felt 4 → 4 |
| Sat, Jan 9 | 6 | |
| Sun, Jan 10 | 6 | Breathing, felt 4 → 7 |

The breathing scores are as the app shows them, from 0 very tense to 10 very relaxed. The records store the
tension behind them: 7 → 4, 6 → 6 and 6 → 3.

That is ten simulated records and the presenter's own. The report then shows 7 of 8 days recorded,
breathing “Completed · 2” and “Stopped early · 1”, and the email as completed. Under the chart it says
that first-day ratings were entered after the previous session began, which is true of the presenter's.
The eighth day is the day of the next session. The report is made that morning, before the evening
check-in, and it says so under the chart. The count is days with a rating, not a score for keeping to the plan.
Without a check-in on the day of the session it shows 6 of 8 days. When the first reminder is
tomorrow's, the presenter's check-in takes the place of that simulated day, so nine are simulated.
The breathing comes after that evening's check-in, so a mood note only looks back on last night's.
Weekends and weekdays have different notes, so another start day gives other scores.
The week is deliberately mixed. It has a difficult late-week evening and a practice that did nothing.

## Presenter script

About two minutes. Use a window at least 1,180 pixels wide so the controls sit beside the phone, and
have one more tab ready for the therapist.

| | Do | Say | Check that |
| --- | --- | --- | --- |
| **Remember** 0:00 | **Load Maya's session** | “Maya just left therapy. Most of what was said will be gone by tomorrow.” | The controls say the summary is being written |
| 0:15 | **Review summary draft**, then **Mark summary reviewed** | “Moodi writes it down in plain words. Maya decides if it's right.” | Three actions under Action plan |
| 0:25 | Open **Record mood**, add it. Open **Practice breathing**, add it | “Two of these had a day and time in the conversation, so they're filled in.” | Today for both. 9:00 PM every day. Box breathing, 9:30 PM on four days, 5 min |
| 0:40 | Open **Ask which deadline comes first**, choose 10:30 AM, add it | “She never said a time for this one. Moodi doesn't guess. She picks it.” | Time was empty |
| 0:50 | **Share with therapist → Create review link → Copy**, open it in the other tab, **Approve → Confirm approve** | “Her therapist sees the same plan and approves it.” | “Approved · Decision saved” |
| **Do** 1:05 | Back in the app, **Done** | “The plan is already waiting for her.” | Record mood, Practice breathing, and the email marked Later |
| 1:08 | **Next reminder** | “It's nine this evening.” | The amber “Demo notification” and the date in the header |
| 1:10 | **Open check-in**, type `Please log my mood: five out of ten. Lunch outside helped.`, **Save** | “She answers in her own words, and nothing is saved until she says so.” | “Mood logged 5/10” |
| **Reflect** 1:25 | **Simulate the week** | “This fills in the rest of a fictional week. Her own check-in stays as she wrote it.” | Journey, with the presenter's 5/10. The controls say the rest is simulated |
| 1:40 | **Prepare for the session** | “Memory said the whole week was bad. The record says something more useful.” | 7 of 8 days, the mood line, three outcomes |
| 1:55 | **Share with therapist → Confirm and create link** | “She walks in with this, and her therapist can read it first.” | The report opens in the other tab with no edit controls |

**Any check-in works.** The line above is the one that was rehearsed with a live model. Another score or
sentence, a changed plan or an edited report is shared in the same way. Skipping the check-in works too.
The link needs **Simulate the week**: without it the demo week isn't over and there is nothing to share.

**Presenting in the evening:** before 9:00 PM nothing changes. After 9:30 PM say “It's tomorrow evening”
at 1:08, and expect 6 of 8 days. Avoid confirming the plan between 9:15 and 9:30 PM, when the breathing
reminder comes first. If that happens, close its card and press **Next reminder** again.

**Before going on stage**

1. Press **Start over** in the controls and confirm. That opens a new fictional workspace on real time.
2. Load Maya's session once and time the live summary. If it takes longer than the talking covers, load
   it before you start and begin from “Your session summary is ready”.
3. The report is also written live. Press **Prepare for the session** and keep talking while it loads.
4. In Chrome on a Mac, creating the *plan* link also opens the computer's own share window. Close it,
   then press Copy.

**If something goes wrong**

| | Then |
| --- | --- |
| The live summary fails | Press **Retry processing**. The transcript is already saved. |
| Wave doesn't understand the reply | Press **Check in** and answer the guided check-in. The rest is unchanged. |
| “Your active link shows an earlier version” | The report changed after the link was made. Press **Confirm and replace link**, then copy the new one. |
| “Moodi couldn’t check whether this report can be shared” | Press **Try again**. |
| “Moodi had no reminder to send for this one” | The reminder's own rules skipped it, for instance because that day is already logged. Press **Next reminder** again. |
| The report's words fail | Press **Try again**. The controls and the records are unaffected. |
| Anything else | **Start over**, or skip to **Simulate the week**. It works right after the plan is confirmed, with no check-in first. |

**Shorter version, about 75 seconds:** skip the therapist's approval of the plan and end on the report
link, so the therapist appears once.

## Known limitations

- **No scheduled push for guests.** On the web the reminder is Moodi's own in-app card, labelled “Demo
  notification”. The iPhone app sends itself one notification for each **Next reminder**. It is discreet
  until **Show reminder details** is on in Reminders, for that workspace only.
- **Demo time only moves forward.** To go back, start over.
- **The controls work with Maya's session only.** The other samples and any real recording never show
  a working clock, and a workspace with a real recording can't be simulated.
- **A report link is public until it ends.** Anyone who has it can read what the report shows, including
  words a judge typed. The server checks the sessions behind the report, not whether the words are true.
- **A report link shows the report as it was.** It expires after 24 hours of real time or when the
  workspace ends, and can be revoked. A new link replaces the one before it.
- **To record a real session after moving time, start over.** That clears the fictional week.
- **On a phone, close Moodi's sheet before opening the controls** from the header.
- **Breathing on the day of the session isn't in the report.** The report counts only what came after the
  session, and a practice is saved with a day and no time of day that would show it. This is the same for
  every workspace. It stays in Journey.
- **Home lists five rows at most.** With more than that open today, the rest are in **All my actions**.
- **AI latency and wording vary.** Rehearse once before recording the presentation.

## What is tested, and what isn't

The offline tests and the browser rehearsal use a scripted stand-in for the AI, in
`tests/maya_demo_fixture.py`. Everything else in them is real: the validators, reminder engine, Wave's
tools and confirmation, storage, report calculation, links and pages. They prove the flow, dates,
numbers, permissions and labels. They don't prove that a live model extracts exactly these three
actions, or how good its wording is.

The current transcript, with both routines starting on the day of the session and box breathing as the
practice, **has not been read by a live model yet**. The rehearsal below used an earlier one, which started
tomorrow and had no holds. Before presenting, check once that a live summary gives today's date, 9:00 PM,
9:30 PM and box breathing, and that the guide says Hold. The same goes for sharing a report with
other scores and words. Offline, this version passes 2,455 backend tests, 347 mobile tests and all twelve
browser flows, with four of them repeated after 9:31 PM.

Independent live rehearsal on December 27 used the real GPT-6 Luna model in a clean, local guest
workspace with fictional inputs only. All ten session generations produced exactly three actions;
the two final end-to-end browser rehearsals after targeted reliability fixes passed, including
schedule prefills, manually selecting the third time, therapist approval, reminder handoff, Wave
confirmation and verified 5/10 save, nine simulated entries, actual report generation, external
read-only link, and revocation. Full backend suite: 2,252 passed; mobile suite: 310 passed;
offline Maya browser suite: seven flows, with story and own-data isolation rerun after the fixes.
The live calls cost approximately USD 0.032 (approved cap USD 0.10).

The rehearsal found occasional misrouting of a terse mood reply and a report failure caused by
mistyped long evidence IDs. The prompt now explicitly routes clear ratings to the mood tool; the
report provider receives compact evidence labels that map back to the original IDs, with all
existing evidence checks retained. The final two rehearsals had no report retry. Actual summary
generation took approximately 10–17 seconds across runs, so allow for that in the narration.

## Deploying it

1. Backend first, then mobile. The new app sends the visitor's time zone when it loads a sample and asks
   whether a report can be shared, which an older backend doesn't know.
2. Needs `DEMO_TRANSCRIPTS_ENABLED`, `MOOD_REMINDERS_ENABLED`, `CONTEXTUAL_REMINDERS_ENABLED`,
   `WAVE_AGENT_ENABLED` and `THERAPIST_REVIEW_DEMO_ENABLED`, on a server that hosts guest workspaces.
   Without reminders the controls say so, and the week can still be simulated.
3. There are no new settings, keys or packages.

## Running the rehearsal

Build the export and run it from the backend, with Playwright 1.66.0 on `NODE_PATH` as described in
[private web](private-web.md):

```sh
WEB=../moodi-mobile/apps/mobile
(cd "$WEB" && EXPO_NO_DOTENV=1 EXPO_PUBLIC_WORKSPACES=1 EXPO_PUBLIC_AGENT_INSPECTOR=1 npm run build:web)
MOODI_REVIEW_MAYA=1 MOODI_REVIEW_SCREENSHOTS=/tmp/maya uv run --locked python -m tests.web_review "$WEB/dist"
```

| Flow | Proves |
| --- | --- |
| `story` | The script above from start to finish at 1,280 pixels, with Home and Moodi right after the approval, and the report's numbers compared to the saved records |
| `today` | Two questions about today’s plan are answered in the chat with the agreed times, asking for the report opens it, and the check-in starts from the reason Maya approved |
| `review` | The summary review on a phone: one way to the transcript, an approved check-in that can still be edited, and Back that returns to the review |
| `late` | An action whose save finishes after the person is back on Home appears there by itself |
| `samples` | Only Maya's sample is labelled “Full demo flow”, and it loads the same session as the top button |
| `appointment` | The next session at the end of the summary, at 320 and 390 pixels: confirm, replace, change, dismiss, a missing time, a changed summary, an appointment changed in another tab at each step, and an older server. Journey shows the saved value, and nothing is saved without a tap |
| `reminders` | Each reminder opens its own kind of action, and time can't move under an open one |
| `phone`, `small` | The same at 390 and 320 pixels |
| `hiding` | Hidden controls stay hidden after a reload, and starting over asks first |
| `own` | A 7/10 with the visitor's own words, a moved check-in and an edited report reach another browser exactly as shown. Hidden notes don't, the sample is never offered instead, and recording needs a new workspace once time has moved |
| `isolation` | Two guests stay apart, a second simulation adds nothing, and starting over gives the same week again |

`MOODI_REVIEW_ONLY=story,phone` picks flows and `MOODI_REVIEW_ZONE=Asia/Tokyo` sets the visitor's time
zone. A run needs a zone where it isn't between 8:55 and 9:31 PM, because tonight's reminders arrive by
themselves then. `tests/test_maya_demo.py` covers those minutes. To click through the offline demo yourself, add `MOODI_REVIEW_SERVE=1 MOODI_REVIEW_PORT=4191`.
