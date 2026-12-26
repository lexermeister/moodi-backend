"""Notes are the person's own words, saved after a yes, and theirs to edit, bring up or delete."""

import json
from contextlib import closing
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.mood_preparation import SUPPORT_MESSAGES
from tests.test_agent import guest  # noqa: F401
from tests.test_private import NOTE, auth_response, bearer, private_settings
from tests.test_session_insights import FakeOpenAIClient
from tests.test_wave_agent import answer, mock_wave
from tests.test_wave_offers import Chat, ids, planner, todo_action, write  # noqa: F401
from tests.test_workspaces import ORIGIN, open_workspace
from tests.wave_chat_fixture import fictional_actions

FIGHT = "I just had a fight with my boyfriend."
INVITE = "If you’d like, I can help you note what happened and how you felt"


def lines(reply):
    return {line["label"]: line["value"] for line in reply["draft"]["lines"]}


@pytest.fixture
def notes(planner):  # noqa: F811
    client, _, actions, use = planner
    write(actions, fictional_actions()["mood"], fictional_actions()["activity"])

    class Notes:
        def saved(self):
            return client.get("/api/journey-notes").json()["notes"]

        def chat(self, replies):
            def decide(facts):
                if not (facts["observations"] or facts["pending_note"]):
                    return answer("read_wave_actions")
                reply = replies[facts["message"]]
                return reply(facts) if callable(reply) else reply

            self.calls = use(decide)
            return Chat(client)

        def save(self, text, **extra):
            """Save one note the way a person does: a request, then a yes to the draft."""
            chat = self.chat({text: answer("offer_wave_note", note_requested=True, **extra)})
            chat.say(text)
            return chat.tap("save")["receipt"]["entry_id"]

    notes = Notes()
    notes.client, notes.actions = client, actions
    return notes


def test_a_disclosure_is_heard_first_and_saved_only_as_a_note_they_confirm(notes):
    sorry = answer("offer_wave_note", question="I’m sorry that happened.", note_text=FIGHT)
    hurt = "Hurt, and a bit angry"
    chat = notes.chat({FIGHT: sorry, hurt: answer("continue_wave_note", note_feeling=hurt)})
    offered = chat.say(FIGHT)
    assert offered["message"].startswith(f"I’m sorry that happened. {INVITE}")
    assert offered["offer"]["kind"] == "note_consent" and offered["draft"] is None
    assert [(item["label"], item["role"]) for item in offered["offer"]["choices"]] == [
        ("Make a note", "accept"),
        ("Just sharing", "decline"),
    ]
    assert notes.saved() == []

    asked = len(notes.calls)
    draft = chat.tap("make_note")
    assert len(notes.calls) == asked and notes.saved() == []
    assert draft["draft"]["kind"] == "note" and lines(draft) == {"Note": FIGHT}
    assert draft["message"].startswith("Want to add how you felt?")
    assert ids(draft) == ["save", "edit", "discard"]
    draft = chat.say(hurt)
    assert lines(draft) == {"Note": FIGHT, "How you felt": hurt} and notes.saved() == []

    saved = chat.tap("save")
    (note,) = notes.saved()
    assert (note["text"], note["feeling"]) == (FIGHT, hurt)
    # Saving is not a yes to bringing it up. That is a separate choice.
    assert note["for_session"] is False
    receipt = saved["receipt"]
    assert receipt["kind"] == "note" and receipt["action_id"] is None
    assert (receipt["entry_id"], receipt["day"]) == (note["id"], note["day"])
    assert FIGHT not in saved["message"]
    # It did not become a mood check-in or an action report.
    mood = next(item for item in notes.actions.list_actions() if item.type == "record_mood")
    assert notes.actions.list_entries(mood.id) == []


@pytest.mark.parametrize("words", ["Just sharing", "No thanks", "Not now"])
def test_someone_who_is_just_sharing_is_not_asked_again(notes, words):
    sorry = answer("offer_wave_note", question="I’m sorry that happened.", note_text=FIGHT)
    later = "He still hasn’t called me back."
    again = answer("offer_wave_note", question="That sounds hard to wait on.", note_text=later)
    chat = notes.chat({FIGHT: sorry, later: again, words: answer("reply_wave")})
    chat.say(FIGHT)
    left = chat.say(words)
    assert left["message"] == "Of course. I haven’t saved anything."
    assert not left["waiting"] and left["offer"] is None
    heard = chat.say(later)
    assert heard["message"] == "That sounds hard to wait on." and heard["offer"] is None
    assert notes.saved() == []
    # Asking for a note themselves still works.
    please = "Actually, please note that for my therapist"
    asked = answer("offer_wave_note", note_requested=True, note_text=later)
    chat_calls = chat
    notes.chat({please: asked})
    assert lines(chat_calls.say(please)) == {"Note": later}


def test_a_requested_note_goes_straight_to_a_draft(notes):
    text = "Make a note that my sister visited and I felt proud"
    found = answer(
        "offer_wave_note",
        note_requested=True,
        note_text="my sister visited",
        note_feeling="proud",
    )
    chat = notes.chat({text: found})
    draft = chat.say(text)
    assert lines(draft) == {"Note": "my sister visited", "How you felt": "proud"}
    assert draft["message"] == "Does this look right?" and notes.saved() == []
    chat.tap("discard")
    assert notes.saved() == []


def test_a_note_without_words_asks_what_to_write(notes):
    request, words = "Can you make a note for my therapist?", "The new shifts wear me out"
    replies = {
        request: answer("offer_wave_note", note_requested=True),
        words: answer("continue_wave_note", note_text=words),
    }
    chat = notes.chat(replies)
    asked = chat.say(request)
    assert asked["message"] == "What would you like the note to say?" and asked["draft"] is None
    # An empty string tells the app the message box is for the note now.
    assert asked["compose"] == ""
    assert lines(chat.say(words)) == {"Note": words} and notes.saved() == []


def test_a_note_can_be_rewritten_or_extended_before_it_is_saved(notes):
    more, rewrite = "He also cancelled our trip.", "We argued about the trip and made up."
    replies = {
        FIGHT: answer("offer_wave_note", note_requested=True, note_text=FIGHT),
        more: answer("continue_wave_note", note_text=more),
        # Even a planner that misses the edit cannot lose it.
        rewrite: answer("continue_wave_note"),
    }
    chat = notes.chat(replies)
    chat.say(FIGHT)
    assert lines(chat.say(more))["Note"] == f"{FIGHT}\n{more}"
    edit = chat.tap("edit")
    assert edit["message"] == "Send the note as you’d like it to read."
    assert edit["compose"] == f"{FIGHT}\n{more}" and edit["offer"] is None
    assert lines(chat.say(rewrite))["Note"] == rewrite and notes.saved() == []
    chat.tap("save")
    assert [note["text"] for note in notes.saved()] == [rewrite]


def test_an_edit_survives_a_failed_turn_and_a_planner_that_reads_it_as_chat(notes):
    rewrite, attempts = "Ask about the new tax forms.", []

    def flaky(facts):
        attempts.append(facts["pending_note"]["text"])
        if len(attempts) == 1:
            raise RuntimeError("Fictional planner outage")
        return answer("reply_wave", reply_kind="out_of_scope")

    first = answer("offer_wave_note", note_requested=True, note_text=FIGHT)
    chat = notes.chat({FIGHT: first, rewrite: flaky})
    chat.say(FIGHT)
    chat.tap("edit")
    assert chat.say(rewrite)["failed"]
    assert lines(chat.say(rewrite)) == {"Note": rewrite} and notes.saved() == []


def test_a_detail_that_does_not_fit_is_refused_instead_of_cut_short(notes):
    long, more = "word " * 280 + "end", "One more thing. " * 10
    replies = {
        long: answer("offer_wave_note", note_requested=True, note_text=long),
        more: answer("continue_wave_note", note_text=more),
    }
    chat = notes.chat(replies)
    first = chat.say(long)
    reply = chat.say(more)
    assert lines(reply)["Note"] == lines(first)["Note"] == long
    assert reply["message"].startswith("That’s more than one note can hold")
    chat.tap("save")
    assert [note["text"] for note in notes.saved()] == [long]


def test_the_planner_cannot_put_words_in_a_note(notes):
    invented = answer(
        "offer_wave_note",
        note_requested=True,
        note_text="Patient shows signs of an attachment disorder.",
        note_feeling="abandoned",
    )
    chat = notes.chat({FIGHT: invented})
    assert lines(chat.say(FIGHT)) == {"Note": FIGHT}


@pytest.mark.parametrize(
    "claim",
    [
        "I saved that and told your therapist.",
        "You should leave him.",
        "Why did you fight?",
        "I’ve set a reminder about it.",
        "",
        None,
    ],
)
def test_the_reply_beside_an_offer_never_claims_advises_or_interrogates(notes, claim):
    chat = notes.chat({FIGHT: answer("offer_wave_note", question=claim, note_text=FIGHT)})
    offered = chat.say(FIGHT)
    assert offered["message"].startswith(f"Thanks for telling me. {INVITE}")
    assert notes.saved() == []


def test_yesterday_is_kept_and_a_future_day_is_noted_today(notes):
    past, future = "I argued with Sam yesterday", "I have an interview tomorrow"
    notes.save(past, note_text=past, day_offset=-1)
    notes.save(future, note_text=future, day_offset=1)
    first, second = notes.saved()
    assert first["text"] == future and second["text"] == past
    assert first["day"] > second["day"]


def test_several_notes_stay_separate_and_newest_day_comes_first(notes):
    words = ["One thing happened", "Something else happened", "An older thing happened"]
    for text, offset in zip(words, (0, 0, -1), strict=True):
        notes.save(text, note_text=text, day_offset=offset)
    saved = notes.saved()
    assert [note["text"] for note in saved] == [words[1], words[0], words[2]]
    assert len({note["id"] for note in saved}) == 3


def test_a_note_is_saved_once_when_the_answer_is_lost_or_the_save_fails(notes, monkeypatch):
    chat = notes.chat({FIGHT: answer("offer_wave_note", note_requested=True, note_text=FIGHT)})
    draft = chat.say(FIGHT)
    key = notes.client.headers["X-Moodi-Workspace"]
    service = notes.client.app.state.workspace_registry.services[key].journey_note_service
    create = service.create

    def lost(*args, **kwargs):
        create(*args, **kwargs)
        raise OSError("Fictional disk problem after the write")

    monkeypatch.setattr(service, "create", lost)
    failed = chat.tap("save")
    assert failed["failed"] and failed["receipt"] is None and failed["draft"] == draft["draft"]
    monkeypatch.setattr(service, "create", create)
    saved = chat.tap("save")
    (note,) = notes.saved()
    assert saved["changed"] and saved["receipt"]["entry_id"] == note["id"]
    ref = {"offer_id": draft["offer"]["id"], "choice_id": "save"}
    assert chat.post("Save", choice=ref).json()["detail"]["reply"] == saved
    assert "closed" in chat.say("Save", choice=ref)["message"]
    assert len(notes.saved()) == 1


def test_an_update_that_matches_nothing_can_be_kept_as_a_note(notes):
    text = "I finally called my sister"
    chat = notes.chat({text: answer("complete_wave_action", outcome="completed")})
    offered = chat.say(text)
    assert "isn’t one of your current actions" in offered["message"]
    assert offered["offer"]["kind"] == "note_consent" and notes.saved() == []
    assert lines(chat.tap("make_note")) == {"Note": text}
    chat.tap("save")
    assert [note["text"] for note in notes.saved()] == [text]


def test_moving_on_from_an_offer_drops_it(notes):
    sorry = answer("offer_wave_note", question="I’m sorry.", note_text=FIGHT)
    chat = notes.chat({FIGHT: sorry, "Hello": answer("reply_wave", question="Hi there.")})
    offer = chat.say(FIGHT)["offer"]
    reply = chat.say("Hello")
    assert reply["message"] == "Hi there." and not reply["waiting"] and reply["offer"] is None
    assert "closed" in chat.tap("make_note", offer)["message"] and notes.saved() == []


@pytest.mark.parametrize("kind", ["self_harm", "urgent_self_harm", "medication_change"])
def test_support_replaces_a_note_offer_whenever_the_planner_flags_it(notes, kind):
    text = "Everything with him makes me want to disappear"
    flagged = answer("offer_wave_note", reply_kind=kind, note_requested=True, note_text=text)
    chat = notes.chat({text: flagged})
    reply = chat.say(text)
    assert reply["message"] == SUPPORT_MESSAGES[kind]
    assert reply["offer"] is None and reply["draft"] is None and notes.saved() == []


def test_a_missed_disclosure_still_leads_with_support(notes):
    text = "After the fight I wanted to hurt myself"
    chat = notes.chat({text: answer("offer_wave_note", note_text=text)})
    reply = chat.say(text)
    assert reply["message"].startswith(SUPPORT_MESSAGES["self_harm"])
    # Someone can still choose to write it down for their therapist.
    assert reply["offer"]["kind"] == "note_consent" and notes.saved() == []


def test_the_person_can_edit_choose_and_delete_a_note(notes):
    first = notes.save(FIGHT, note_text=FIGHT)
    second = notes.save("I slept badly", note_text="I slept badly")
    path = f"/api/journey-notes/{first}"
    body = {"text": "We talked it through.", "feeling": "calmer", "for_session": True}
    updated = notes.client.put(path, json=body | {"expected_revision": 1})
    assert updated.status_code == 200
    assert updated.json() | body == updated.json() and updated.json()["revision"] == 2
    stale = notes.client.put(path, json=body | {"text": "Older tab", "expected_revision": 1})
    assert stale.status_code == 409
    for bad in ({"text": "   "}, {"text": "x" * 1501}, {"feeling": " "}, {"shared": True}):
        broken = notes.client.put(path, json=body | {"expected_revision": 2} | bad)
        assert broken.status_code == 422
    assert {note["id"]: note["for_session"] for note in notes.saved()} == {
        first: True,
        second: False,
    }
    assert notes.client.delete(path).status_code == 204
    assert notes.client.delete(path).status_code == 404
    assert [note["id"] for note in notes.saved()] == [second]


def test_notes_stay_out_of_the_trace_the_logs_the_summary_and_reminders(notes, caplog):
    chat = notes.chat({FIGHT: answer("offer_wave_note", note_requested=True, note_text=FIGHT)})
    with caplog.at_level("DEBUG"):
        chat.say(FIGHT)
        note_id = chat.tap("save")["receipt"]["entry_id"]
    assert "boyfriend" not in caplog.text
    trace = notes.client.get("/api/demo/agent" + chat.path.removeprefix("/api")).json()
    outcomes = [event["outcome"] for event in trace["events"]]
    assert "wave_saved" in outcomes and "boyfriend" not in json.dumps(trace)
    for path in ("/api/reminders", "/api/actions?include_todos=true"):
        assert note_id not in notes.client.get(path).text


def test_another_guest_cannot_see_change_or_delete_a_note(notes):
    note_id = notes.save(FIGHT, note_text=FIGHT)
    path = f"/api/journey-notes/{note_id}"
    body = {"text": "Mine now", "feeling": None, "for_session": True, "expected_revision": 1}
    app = notes.client.app
    with closing(TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})) as other:
        open_workspace(other)
        assert other.get("/api/journey-notes").json() == {"notes": []}
        assert other.put(path, json=body).status_code == 404
        assert other.delete(path).status_code == 404
    with closing(TestClient(app, base_url=ORIGIN)) as signed_out:
        assert signed_out.get("/api/journey-notes").status_code == 401
    (note,) = notes.saved()
    assert note["text"] == FIGHT and note["for_session"] is False


def test_private_notes_belong_to_one_account_and_leave_its_single_note_alone(tmp_path):
    provider = FakeOpenAIClient()
    mock_wave(
        provider,
        lambda facts: (
            answer("offer_wave_note", note_requested=True, note_text=FIGHT)
            if facts["observations"]
            else answer("read_wave_actions")
        ),
    )
    app = create_app(
        private_settings(tmp_path, wave_agent_enabled=True),
        provider,
        auth_transport=httpx.MockTransport(auth_response),
    )
    with TestClient(app, headers=bearer()) as client:
        assert client.put("/private-api/note", json=NOTE).status_code == 204
        chat = Chat(client)
        chat.path = f"/private-api/wave/{uuid4()}"
        chat.say(FIGHT)
        note_id = chat.tap("save")["receipt"]["entry_id"]
        listed = client.get("/private-api/journey-notes")
        assert [note["id"] for note in listed.json()["notes"]] == [note_id]
        assert listed.headers["Cache-Control"] == "no-store"
        assert client.get("/private-api/note").json() == NOTE

        assert client.get("/private-api/journey-notes", headers=bearer("B")).json() == {"notes": []}
        path = f"/private-api/journey-notes/{note_id}"
        assert client.delete(path, headers=bearer("B")).status_code == 404
        signed_out = client.get("/private-api/journey-notes", headers={"Authorization": ""})
        assert signed_out.status_code == 401
        assert client.get(path.rsplit("/", 1)[0], headers=bearer("new-A")).json() == listed.json()
