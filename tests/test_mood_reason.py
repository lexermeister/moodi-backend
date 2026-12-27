"""A check-in opens with a reason the person approved, or with neutral words. Never with a guess.

The model says which approved words it started from before it writes. The app checks those words
against the reviewed summary, so these tests use reasons that have nothing to do with the demo.
"""

import json
from datetime import timedelta

import pytest

from app.schemas.mood_preparation import MoodOpening, MoodReason
from app.schemas.mood_reminders import MoodReminderDecision
from app.services.mood_preparation import NEUTRAL_CARD, NEUTRAL_OPENING
from app.services.push_reminders import PushReminders
from tests.test_mood_preparation import Clock, MoodClient, configured_client, fixed_clock, setup
from tests.test_mood_reminders import ReminderClient, demo, setup_action
from tests.test_session_insights_review import review_payload

__all__ = ["demo", "fixed_clock"]

WHY = "Seeing a week of evenings side by side shows you which plans leave you rested."
FRIENDLY = "Another evening to set beside the others, so you can see what leaves you rested."
GENERIC = "Take a moment to notice how the day felt."


def opening(introduction, *sources):
    return MoodOpening(
        introduction=introduction,
        reflection_prompt="How do you feel today?",
        source_ids=list(sources),
    )


class Replies:
    """Give each generation the next reply, made from what the model was shown."""

    def __init__(self, fake, *replies):
        self.contexts = []
        replies = iter(replies)
        original = fake.responses.parse

        def parse(**kwargs):
            result = original(**kwargs)
            if hasattr(result.output_parsed, "reason"):
                context = json.loads(kwargs["input"][1]["content"])
                self.contexts.append(context)
                result.output_parsed = next(replies)(result.output_parsed, context)
            return result

        fake.responses.parse = parse


def no_answer(generated, context):
    raise TimeoutError("PRIVATE PROVIDER ERROR")


def said(introduction, quote=None, *, source=None, cite=True):
    """A reply that names `quote` as its reason, from `source` or from the reviewed line."""

    def reply(generated, context):
        line = source or next(
            item["id"] for item in context["sources"] if item["kind"] == "reviewed_insight"
        )
        reason = MoodReason(source_id=line, quote=quote) if quote else None
        words = opening(introduction, *([line] if quote and cite else []))
        if isinstance(generated, MoodReminderDecision):
            # A reminder's opening always cites something, at least the agreement.
            words.source_ids = words.source_ids or [context["sources"][0]["id"]]
            return generated.model_copy(update={"opening": words, "reason": reason})
        return generated.model_copy(
            update=words.model_dump(exclude={"questions"}) | {"reason": reason}
        )

    return reply


def check_in(client, text=WHY):
    """An adaptive check-in for someone whose reviewed summary says `text`."""
    action, recording, insights = setup(client)
    review = review_payload(insights, disposition="edited", displayed_text=text)
    saved = client.put(f"/recordings/{recording['id']}/insights/review", json=review)
    assert saved.status_code == 200
    return action


def prepare(client, action):
    base = f"/actions/{action['id']}/entries"
    entry = client.post(
        f"{base}/today", json={"time_zone": "Europe/Belgrade", "adaptive": True}
    ).json()
    return entry, client.post(f"{base}/{entry['id']}/prepare").json()["ai_preparation"]


def test_the_approved_reason_opens_the_first_check_in(recordings_dir):
    fake = MoodClient()
    replies = Replies(fake, said(FRIENDLY, WHY.rstrip(".")))
    with configured_client(recordings_dir, fake) as client:
        _, prepared = prepare(client, check_in(client))
    [context] = replies.contexts
    [line] = [item for item in context["sources"] if item["kind"] == "reviewed_insight"]
    assert line["id"] in context["reason_source_ids"] and context["brief_source_ids"] == []
    assert prepared["status"] == "ready"
    assert prepared["opening"]["introduction"] == FRIENDLY
    assert [source["id"] for source in prepared["sources"]] == [line["id"]]
    # Which words it came from is for the check only. It is neither stored nor sent to the app.
    assert "reason" not in json.dumps(prepared["opening"]) and WHY not in json.dumps(prepared)


def test_a_generic_opening_is_asked_once_to_look_for_the_reason(recordings_dir):
    fake = MoodClient()
    replies = Replies(fake, said(GENERIC), said(FRIENDLY, WHY))
    with configured_client(recordings_dir, fake) as client:
        _, prepared = prepare(client, check_in(client))
    assert prepared["opening"]["introduction"] == FRIENDLY
    assert "reason_source_ids" in replies.contexts[1]["validation_feedback"]


def test_when_nothing_says_why_a_plain_opening_is_fine(recordings_dir):
    fake = MoodClient()
    replies = Replies(fake, said(GENERIC), said(GENERIC))
    with configured_client(recordings_dir, fake) as client:
        _, prepared = prepare(client, check_in(client, "You talked about the garden."))
    assert prepared["status"] == "ready" and len(replies.contexts) == 2
    assert prepared["opening"]["introduction"] == GENERIC


@pytest.mark.parametrize(
    "second", [no_answer, said(FRIENDLY, "Your therapist wants proof.")], ids=["none", "made up"]
)
def test_looking_again_never_costs_a_sound_opening(recordings_dir, second):
    fake = MoodClient()
    replies = Replies(fake, said(GENERIC), second)
    with configured_client(recordings_dir, fake) as client:
        _, prepared = prepare(client, check_in(client))
    assert len(replies.contexts) == 2
    assert (prepared["status"], prepared["failure_reason"]) == ("ready", None)
    assert prepared["opening"]["introduction"] == GENERIC


@pytest.mark.parametrize(
    "wrong",
    [
        said(FRIENDLY, "Your therapist wants proof that you are improving."),
        said(FRIENDLY, WHY, source="insight:somebody-else"),
        said(FRIENDLY, WHY, cite=False),
        said(FRIENDLY, "you"),
    ],
    ids=["made up", "unknown source", "not cited", "a single word"],
)
def test_a_reason_they_never_approved_is_not_shown(recordings_dir, wrong):
    """After one correction the check-in opens with the app's own neutral words, not a guess."""
    fake = MoodClient()
    Replies(fake, wrong, wrong)
    with configured_client(recordings_dir, fake) as client:
        _, prepared = prepare(client, check_in(client))
    assert (prepared["status"], prepared["failure_reason"]) == ("ready", None)
    assert prepared["opening"]["introduction"] == NEUTRAL_OPENING
    assert prepared["opening"]["reflection_prompt"] is None and prepared["sources"] == []
    # An older version of the app has to be able to read what was saved.
    assert prepared["last_validation_reason"] == "invalid_opening_evidence"


def test_a_line_too_short_to_quote_is_never_offered_as_a_reason(recordings_dir):
    """The app would turn it down whatever the model did, so nobody is asked to look for it."""
    fake = MoodClient()
    replies = Replies(fake, said(GENERIC), said(GENERIC))
    with configured_client(recordings_dir, fake) as client:
        prepare(client, check_in(client, "Evening walks."))
    [line] = [x for x in replies.contexts[0]["sources"] if x["kind"] == "reviewed_insight"]
    assert line["id"] not in replies.contexts[0]["reason_source_ids"]


@pytest.mark.parametrize(
    "text",
    [
        "Writing it down shows whether the new medication helps.",
        "Noticing hopeless evenings early helps you ask for support.",
    ],
)
def test_sensitive_lines_are_never_offered_as_a_reason(recordings_dir, text):
    fake = MoodClient()
    replies = Replies(fake, said(GENERIC), said(GENERIC))
    with configured_client(recordings_dir, fake) as client:
        prepare(client, check_in(client, text))
    context = replies.contexts[0]
    offered = [item for item in context["sources"] if item["id"] in context["reason_source_ids"]]
    assert text not in json.dumps(offered)


def test_what_happened_lately_comes_before_the_reason(recordings_dir):
    """The reason is for when there is nothing newer. It is not repeated every evening."""
    fake = MoodClient()
    yesterday = "You had an easier day yesterday."

    def after_a_check_in(generated, context):
        sources = context["required_brief_source_ids"]
        words = opening(yesterday, *sources)
        return generated.model_copy(update=words.model_dump(exclude={"questions"}))

    replies = Replies(fake, said(FRIENDLY, WHY), after_a_check_in)
    with configured_client(recordings_dir, fake) as client:
        action = check_in(client)
        entry, _ = prepare(client, action)
        values = entry["values"] | {
            "mood_value": 7,
            "scale_id": action["settings"]["configuration"]["scale"]["id"],
        }
        saved = client.post(
            f"/actions/{action['id']}/entries/{entry['id']}/confirm",
            json={"values": values, "expected_revision": 1, "idempotency_key": "first"},
        )
        assert saved.status_code == 200, saved.text
        Clock.instant += timedelta(days=1)
        _, prepared = prepare(client, action)
    assert replies.contexts[1]["brief_source_ids"] == [f"entry:{entry['id']}"]
    assert len(replies.contexts) == 2 and prepared["status"] == "ready"


# --- When a reminder prepares the opening --------------------------------------------------------


def run_reminder(demo, *replies):
    client, service, fake, clock = demo
    assert isinstance(fake, ReminderClient)
    given = Replies(fake, *replies)
    action = setup_action(client)
    clock.instant += timedelta(minutes=31)
    client.app.state.reminder_scheduler.tick()
    [entry] = service.actions.list_entries(action["id"])
    return client, given, action, entry


def test_a_reminder_prepares_the_same_grounded_opening(demo, tmp_path):
    why = "You tried a walk after work."
    client, given, _, entry = run_reminder(demo, said(GENERIC), said(FRIENDLY, why))
    service = client.app.state.mood_reminder_service
    assert entry.ai_preparation.opening.introduction == FRIENDLY
    assert "reason_source_ids" in given.contexts[1]["validation_feedback"]
    [card] = client.get("/reminders/mood").json()["reminders"]
    assert why not in card["text"] and FRIENDLY not in card["text"]
    # A notification never carries it, even for someone who asked to see details there.
    push = PushReminders(tmp_path / "push.db", "owner", None, service, *[None] * 3, enabled=True)
    ready = next(push._ready())
    assert (ready.title, ready.body) == (
        "Time for your check-in",
        "Take a moment to reflect on how your day has been.",
    )


@pytest.mark.parametrize("source", [None, "insight:somebody-else"])
def test_a_made_up_reason_leaves_a_neutral_reminder_not_a_missing_one(demo, source):
    wrong = said(FRIENDLY, "Your therapist asked for proof.", source=source)
    client, given, _, entry = run_reminder(demo, wrong, wrong)
    assert len(given.contexts) == 2
    assert entry.ai_preparation.opening.introduction == NEUTRAL_OPENING
    # The card came with the same reply, so its words are the app's own too.
    [card] = client.get("/reminders/mood").json()["reminders"]
    assert card["text"] == NEUTRAL_CARD


@pytest.mark.parametrize("second", [no_answer, said(FRIENDLY, "Your therapist wants proof.")])
def test_looking_again_never_costs_the_reminder(demo, second):
    client, given, _, entry = run_reminder(demo, said(GENERIC), second)
    assert len(given.contexts) == 2
    assert len(client.get("/reminders/mood").json()["reminders"]) == 1
    assert entry.ai_preparation.opening.introduction == GENERIC
