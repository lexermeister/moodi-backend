# Maya flagship demo

Status: local work for Mason's review, 2026-12-27, on `claude/flagship-maya-demo` in both repositories.
Not pushed, merged or deployed.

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
day, so a demo on Monday 4 January says “tomorrow, Tuesday January fifth”. The first reminder is always
tomorrow evening, which is still ahead at any hour the demo starts. No timezone is named, so the app
uses the device's. The to-do lands on the third day, or the Monday after it when that is a weekend,
because it is an email to a manager.

### Demo controls

The routes exist only in the guest workspace service, behind its cookie, workspace header and origin
checks. They also need Maya's session, and stop working if the workspace holds a recording of the
visitor's own. Nothing moves until the patient has approved the actions.

| Route | Does |
| --- | --- |
| `GET /api/demo/cycle` | Demo time, stage, next reminder, IDs of simulated records |
| `POST /api/demo/cycle/advance` | Moves the clock to the next approved reminder and runs the real scheduler |
| `POST /api/demo/cycle/simulate` | Lives the rest of the week through the normal services |
| `GET`, `POST`, `DELETE /api/demo/cycle/report-link` | Read-only link to the patient's own generated report |

Starting over is the existing `DELETE /api/demo/data`, which gives this browser a new workspace.

### Simulated week

The simulation walks the approved schedule in time order. At each step it moves the clock there and
saves through the same service a person's tap would use. A day that already has a confirmed record is
left alone, so the judge's own first check-in stays as they wrote it and pressing the button twice adds
nothing. A check-in they started and did not finish is left alone too. It makes no AI call. The ID of
every record it makes is kept, and the app shows **Simulated** beside those records.

The report's numbers, chart and outcomes are calculated from those records. Its words come from the
normal report prompt when someone opens it.
