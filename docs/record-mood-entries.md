# Combined Record mood entries

Stage 1 extends the existing action and entry API. No data rewrite is required.
Existing mood values, scale metadata, labels, dates, and revision history remain readable.

## Action settings

Supply `settings.what_to_record` when activating a reviewed candidate. It defaults to
`["mood", "energy"]`. Supported values are `mood`, `energy`, `sleep_quality`, and
`motivation`. Mood is required and duplicates are rejected. Existing stored actions
without this field receive the default when read. Linking to an ongoing action with
different measurements returns a conflict rather than silently losing the selection.
Session extraction and the setup interface now support this selection (Stage 2).

## Session extraction and setup (Stage 2)

Prompt v0.5.0 produces at most one combined candidate. Mood and Energy are defaults;
Sleep quality and Motivation require explicit tracking agreement in the cited session.
The user can review all four choices before activation, with Mood required. Candidate
`what_to_record` defaults preserve readability of older saved mood candidates.

The new mobile setup sends `duration_kind: "unscheduled"` with null dates, duration,
and preferred check-in time/timezone. There is no implicit 14-day expiry. Candidate
`duration_days` remains a legacy schema field and is not applied by this setup.
Existing fixed and ongoing actions remain supported. A compatible active ongoing or
unscheduled action is linked rather than duplicated; differing measurements return
a conflict. Users can select the existing measurements to link the session, without
changing the original action. Repeating activation with changed measurements also
returns a conflict.

Mobile parsers now use backend `record_mood`, `mood_value`, and `mood_label` fields.
Earlier on-device `record_rating` session summaries remain readable, with a notice
to regenerate the summary before using the new setup. The old scheduling setup card
has been replaced. Entry wizard and Today/Journey changes remain subsequent stages.

## Entry values

Keep sending the existing date/time fields and `mood_value` / `scale_id` pair.
Additional fields are:

- `energy_value`, `sleep_quality_value`, `motivation_value`: nullable integers 0–10;
  an answered measurement must be enabled on the action.
- `feelings`: a list drawn from `Calm`, `Tired`, `Relieved`, `Anxious`.
- `custom_feeling`: optional text up to 500 characters.
- `feeling_intensity`: optional integer 0–10, requiring at least one feeling.
- `context`: optional text up to 2,000 characters, now available for every action.
- `current_step`: `mood`, `additional_ratings`, `feelings`, `intensity`, `context`,
  or `review`. Defaults to `mood` for older records.

Unanswered ratings are null, never a default slider number; zero is a valid answer.
Optional answers can be omitted. Confirmation rejects entries with no answers.

## Save and resume

Use one client-generated entry UUID throughout the wizard:

1. `PUT /actions/{action_id}/entries/{entry_id}/draft` with `values` and, on
   subsequent saves, the returned `expected_revision`.
2. `GET /actions/{action_id}/entries` returns drafts and confirmed entries. Resume
   a draft using its values, current step, ID, and revision.
3. `POST /actions/{action_id}/entries/{entry_id}/confirm` with the full values,
   expected revision, and a stable `idempotency_key`. Retrying the same confirmation
   for the same entry returns the saved result.
4. `PATCH /actions/{action_id}/entries/{entry_id}` amends a confirmed entry with
   full values and a required expected revision. Previous answers remain in
   `revision_history`; the original `confirmed_at` is preserved.

Drafts must be filtered out of charts and completed check-ins. Export already includes
only confirmed entries. Saves use the existing atomic filesystem storage; mutations
are serialized within one service process. Multi-process storage coordination is not
provided by this filesystem backend.

Legacy scheduling and scale fields remain supported for current clients. The new
mobile entry wizard is a subsequent stage.

## Saved contextual AI openings

Record Mood keeps its existing entry, answer revisions, and draft/confirmation APIs.
The daily mobile flow first calls `POST /actions/{action_id}/entries/today` with
`{"time_zone": "Europe/Belgrade"}`. The action's configured timezone takes precedence;
the supplied IANA timezone is the fallback for unscheduled and legacy actions.
The backend atomically selects an existing entry for that relevant date, preferring
confirmed entries, or saves a new empty draft. It does not create drafts while listing
Today. Concurrent opens in this single-process backend resolve to the same entry.
Tomorrow resolves to a separate entry; older drafts remain explicitly resumable in history.
Legacy duplicates are preserved. Editing an entry's date moves it out of the original
day's lookup, and deleting it makes that day's slot available again.

The wizard calls `POST /actions/{action_id}/entries/{entry_id}/prepare` independently
of answer saving. The response is the entry with an optional `ai_preparation` field:
`pending`, `ready`, or `unavailable`, a generation ID, model, prompt version,
timestamps, a saved introduction, at most one optional reflection prompt, and the
IDs/versions/dates of cited sources. The entry also preserves `check_in_time_zone`.
Older entries default both fields to null.

Prompt v2 prepares the introduction and a `questions` list together in one request.
Each question has a `target`, `text`, and its own `source_ids`. Targets include exactly
the enabled mood/energy/sleep-quality/motivation measurements plus the existing
feelings, conditional intensity, context, thoughts, and actions-taken steps. The
backend rejects missing, duplicate, disabled, or additional targets, unknown evidence,
and invalid date references in every question. Questions keep the agreed rating
meaning and direction; sleep quality is not replaced with sleep duration or energy.
The mobile wizard uses the saved text at each step and above each additional rating.
Mood, energy, sleep quality, and motivation use scales without numeric text inputs.

Context includes the current reviewed action, the latest valid reviewed session,
and up to 20 recent confirmed mood/activity/practice records since that session, always including the last three days for the brief.
Without a reviewed session, recent activity is limited to 14 days. Removed review
items are excluded and edited displayed text retains its client-edited provenance.
Session dates are now persisted on insight artifacts when supplied; older sessions
without dates use transcript completion time for ordering without claiming it is
the actual session date. Draft answers are marked unfinished, and recent saved
openings are supplied only to avoid repetition. No full transcript is sent.

An actual structured OpenAI request uses `OPENAI_API_KEY` and the configurable
`OPENAI_MOOD_PREPARATION_MODEL`. Output is checked for valid references and date
tokens before atomic persistence. Schema/reference checks cannot prove the truth
of every generated claim. The versioned prompt forbids invented feelings, causal
claims, pressure, and treating drafts or partial/skipped activities as completion.
Automated provider tests use a mocked client.

Ready content is saved before being returned, restored on reopen/restart, and never
regenerated because answers, source reviews, or activity change. AI metadata writes
do not advance answer revisions or overwrite newer answers. Concurrent preparation
requests attach to the existing pending generation; a 90-second lease allows
abandoned work to recover, with stale results prevented from replacing the winner.
This guarantees one committed opening, not exactly one billable provider invocation
across every crash. Missing configuration, refusals, and provider failures persist as unavailable without
automatic provider retries. Invalid generated content gets one correction attempt
before persisting as unavailable. The user can explicitly
choose “Continue without AI” to use a simple check-in after a failure.

Failed preparations also expose a safe `failure_reason`: `not_configured`, `timeout`,
`provider_error`, `invalid_response`, or `context_error`. Provider messages and check-in
content are never returned as errors or written to logs. Stable log fields identify
the failed stage and validation category. Older failed entries may have no reason.
The failure screen offers “Try again”, which sends `{"retry": true}` to the same
prepare endpoint. Only a failed preparation is restarted; a ready opening remains
immutable, concurrent retries share pending work, and answers/revisions are preserved.
Reopening alone does not repeatedly issue provider requests.

An unfinished v1 check-in can receive its missing question set once when opened by
the updated app. This additive extension preserves its introduction, optional
reflection prompt, original generation timestamp, source references, answer values,
and answer revision. Abandoned extensions retain the old opening during recovery.
If extension fails, the old opening remains available with generic follow-up
questions; reopening does not repeatedly retry the extension. Confirmed historical
entries are not extended automatically.

The mobile UI shows a thought cloud saying “I’m getting your check-in ready.” and a
close control while preparation is pending. Scales, questions, date editing, and navigation are revealed together
once the saved opening is ready, or after the user explicitly chooses the fallback
following a failure. Prepared entries show their saved form immediately on reopen.
The optional prompt supports the existing optional context field. Saved date tokens
such as `{{date:2026-11-27}}` render as today, yesterday, or a calendar date at viewing
time without another LLM request. Action deletion and demo reset remove preparations
with their entries. Scheduling and push delivery remain separate future work.

Calendar words today/yesterday/tomorrow are normalized to exact date tokens anchored to the
generation's current local date, including sentence capitalization (`{{Date:YYYY-MM-DD}}`).
Remaining validation failures receive one bounded correction request with a safe reason code.
Each provider attempt retains its 25-second timeout; the mobile request allows 60 seconds for
the two-attempt validation path. Provider failures are not automatically retried.
`last_failure_reason`, `last_validation_reason`, and cumulative `provider_attempts` retain safe
diagnostics after recovery; generated text and provider errors are never logged.

## Adaptive reflection

Mobile sends `adaptive: true` when opening today's entry. New check-ins use prompt v6 for a brief before the first rating.
The brief leads with a confirmed activity or practice on the check-in day, followed by
the previous day’s mood, especially if it was very low. A recent activity can supply
context when neither is available. Undated older activity records carry their reporting
date. Existing entries keep the flow they started with.

With nothing recent to lead with, the opening starts from why the check-in matters to the person, if
they approved a reason:

- `reason_source_ids` lists the lines that may hold one: the agreement and the points of the summary they
  reviewed. Removed points, points for next time and sensitive ones are left out.
- The model names the line and copies the words before it writes. The backend checks that the words are in
  that line and that the opening cites it. The app shows only the opening, in fresh words. The copied words
  are neither stored nor returned.
- If the model names no reason, it is asked once more. If there is still none, or the second request
  fails, the first opening is used.
- A line of one or two words is never offered, because it is too short to check.
- A reason that is not in the summary is corrected once and then dropped. The check-in then opens with the app's
  own neutral words. A reminder still arrives, with neutral words of its own.

The mood reminder prepares its opening the same way with `mood_reminder_v2.txt`. The reason stays inside the
check-in. The reminder card does not use it, and a mood push has fixed words even with details turned on.
These checks prove where a reason came from. They cannot prove that the friendly wording means the same.

After saving ratings or a reflection reply, call
`POST /actions/{action_id}/entries/{entry_id}/reflect` with the saved
`expected_revision`. The endpoint reuses an existing ready or pending reply and
accepts `retry: true` for an unavailable reply. The server discards a pending
result if the ratings, relevant date, or submitted answers change, or if the
entry is confirmed. The opening and reflection use the configured Moodi model,
which defaults to GPT-6 Luna. Reflection questions use low reasoning with a 1,200-token
output ceiling and the existing 15-second timeout; opening, reminder and summary calls keep
none reasoning. The extra budget is for reasoning, not longer visible replies.

An entry can be confirmed with ratings alone. Submitted reflection answers keep
the question each answer addressed. The app displays the opening, rating question, ratings, and all
submitted questions and answers in order. The model receives the conversation after
each substantive reply. `mood_reflection_v5.txt` has it work out what the person has already said (what happened,
how it felt, what helped or got in the way, how it changed, what was different) and ask about the one missing point
that would add most, or stop. The prompt says not to ask about an effect they have already stated
or reword an earlier question that they chose not to answer. Clear stop requests, refusals and
common vague replies close without a model request. An exact repeat is still checked for safety, then closes. If the same
words already received a support message, Moodi shows that message again.

There is no target number of questions. Five is the ceiling, with the rating question outside that limit, and the
person can go to review, save or put the draft away at any time. A follow-up is dropped, and the conversation closes,
unless it quotes a phrase that is new in the latest reply and gives a reason for asking. If both
evidence fields are missing from a later-turn question, one format retry is allowed. A stable
current-entry alias is translated to the saved identifier; all returned evidence IDs still go
through validation. A generation failure offers
retry or review while retaining the conversation. In openings, reflections and recaps, the model only decides whether a
self-harm or medication message applies. The words come from `SUPPORT_MESSAGES` in `app/services/mood_preparation.py`.

Moodi no longer writes a session note. What someone confirms in a check-in reaches the pre-session report through their
answers. `session_note` holds a note they chose to mark themselves, and still holds suggestions that were kept in older
entries. Drafts from before can still contain a reply of kind `note`, which clients treat as the end of the questions.

The review shows the ratings and a short recap of the person's answers. After saving
the review draft, the app calls `POST /actions/{action_id}/entries/{entry_id}/summary`
with the saved `expected_revision`. The endpoint returns the draft and its
`ai_summary` status. Dates in the questions are sent as plain words, because a recap that repeats a date token is
discarded. It reuses a ready summary until the answers change and accepts
`retry: true` after a failure. The saved entry displays that same summary and can
request a missing summary without changing the entry revision or answers.
Ratings-only check-ins can be saved immediately.
When there is no recap, the app shows the person's own words in its place.
