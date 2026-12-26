from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from tests.reminder_context_fixture import (
    NOW,
    TODAY,
    ReminderContextClient,
    ReminderWorld,
    reminder_app,
)
from tests.test_wave_reminders import (
    CLOSED,
    DUE,
    WALK_OPENING,
    ReminderChat,
    ids,
    patient_files,
    ref,
)
from tests.test_workspaces import ORIGIN, open_workspace

PRIVATE_NOTE = "Fictional detail for the activity journal only"
FOLLOW_UP = "Last time, you logged doing part of it. Want to log how it went today?"


@contextmanager
def recurring_walk(root):
    fake = ReminderContextClient()
    with reminder_app(root, fake, wave_agent_enabled=True) as client:
        moodi = ReminderWorld(client, client.app.state, NOW)
        moodi.share_session()
        moodi.approve("activity")
        moodi.schedule("activity", DUE - timedelta(days=10), repeat="daily")
        moodi.chat = ReminderChat(client, fake)
        yield moodi


def save_attempt(moodi, day, *, status="confirmed", outcome="partly_completed", previous=None):
    action = moodi.services.action_service.load_recurring_action(moodi.action_id("activity"))
    attempt_id = previous["id"] if previous else uuid4()
    return moodi.request(
        "PUT",
        f"/actions/{action.id}/activity-attempts/{attempt_id}",
        {
            "action_revision": action.revision,
            "expected_revision": previous["revision"] if previous else 0,
            "status": status,
            "relevant_date": day.isoformat(),
            "outcome": outcome,
            "selection": {
                "origin": "agreed",
                "label": action.settings.agreed_activity,
                "source_ids": action.source_ids,
            },
        },
    )


def test_a_recent_verified_result_leads_to_an_explicit_offer_and_no_implicit_save(recordings_dir):
    with recurring_walk(recordings_dir) as moodi:
        previous = save_attempt(moodi, TODAY - timedelta(days=1))
        # Set a journal note directly to keep the setup free of optional note summarization.
        service = moodi.services.activity_attempt_service
        [entry] = service.list_attempts(moodi.action_id("activity"))
        service._write(
            service._path(entry.action_id, entry.id),
            entry.model_copy(update={"how_it_went": PRIVATE_NOTE}),
        )
        assert previous["id"] == str(entry.id)
        moodi.tick(minutes=1)
        reminder = ref("activity", moodi.card())
        before = patient_files(recordings_dir)
        opening = moodi.chat.open(reminder)
        assert (
            opening["message"]
            == f"{WALK_OPENING.removesuffix(' Let me know how it goes.')}\n{FOLLOW_UP}"
        )
        assert PRIVATE_NOTE not in str(opening)
        assert ids(opening) == ["completed", "partly_completed", "skipped", "open_reminder"]
        replay = moodi.chat.post("Open reminder", reminder=reminder)
        assert replay.status_code == 409 and replay.json()["detail"]["reply"] == opening
        draft = moodi.chat.tap("completed")
        assert draft["draft"]["day"] == TODAY.isoformat() and draft["receipt"] is None
        moodi.chat.say("Don’t log it", cancel=True)
        assert patient_files(recordings_dir) == before and moodi.chat.calls == []


@pytest.mark.parametrize(
    "condition",
    ["old", "ambiguous", "prior_draft", "changed_plan", "different_activity", "skipped"],
)
def test_unverified_or_unhelpful_history_keeps_the_neutral_opening(recordings_dir, condition):
    with recurring_walk(recordings_dir) as moodi:
        yesterday = TODAY - timedelta(days=1)
        if condition == "old":
            save_attempt(moodi, TODAY - timedelta(days=8))
        elif condition == "prior_draft":
            save_attempt(moodi, yesterday, status="draft", outcome=None)
        else:
            save_attempt(
                moodi,
                yesterday,
                outcome="skipped" if condition == "skipped" else "partly_completed",
            )
        if condition == "ambiguous":
            save_attempt(moodi, yesterday, outcome="completed")
        if condition == "changed_plan":
            moodi.schedule("activity", DUE - timedelta(days=9), repeat="daily")
        if condition == "different_activity":
            service = moodi.services.activity_attempt_service
            [entry] = service.list_attempts(moodi.action_id("activity"))
            selection = entry.selection.model_copy(update={"label": "A different activity"})
            service._write(
                service._path(entry.action_id, entry.id),
                entry.model_copy(update={"selection": selection}),
            )
        moodi.tick(minutes=1)
        assert moodi.chat.open(ref("activity", moodi.card()))["message"] == WALK_OPENING
        assert moodi.chat.calls == []


def test_new_reminder_opening_reads_an_edited_result_and_ignores_a_deleted_result(recordings_dir):
    with recurring_walk(recordings_dir) as moodi:
        yesterday = TODAY - timedelta(days=1)
        previous = save_attempt(moodi, yesterday)
        moodi.tick(minutes=1)
        reminder = ref("activity", moodi.card())
        assert FOLLOW_UP in moodi.chat.open(reminder)["message"]
        save_attempt(moodi, yesterday, outcome="completed", previous=previous)
        assert "you logged finishing it" in moodi.chat.open(reminder)["message"]
        service = moodi.services.activity_attempt_service
        [entry] = service.list_attempts(moodi.action_id("activity"))
        service._path(entry.action_id, entry.id).unlink()
        assert moodi.chat.open(reminder)["message"] == WALK_OPENING
        assert moodi.chat.calls == []


def test_todays_draft_opens_the_existing_guided_check_in_without_a_new_report(recordings_dir):
    with recurring_walk(recordings_dir) as moodi:
        save_attempt(moodi, TODAY - timedelta(days=1))
        draft = save_attempt(moodi, TODAY, status="draft", outcome=None)
        moodi.tick(minutes=1)
        before = patient_files(recordings_dir)
        reply = moodi.chat.open(ref("activity", moodi.card()))
        assert ids(reply) == ["open_reminder"] and not reply["waiting"] and reply["draft"] is None
        [choice] = reply["offer"]["choices"]
        assert (choice["label"], choice["destination"]) == ("Resume activity", "activity")
        assert FOLLOW_UP not in reply["message"]
        assert patient_files(recordings_dir) == before and moodi.chat.calls == []
        assert any(
            item["id"] == draft["id"]
            for item in moodi.request("GET", f"/actions/{draft['action_id']}/activity-attempts")[
                "attempts"
            ]
        )


def test_early_reminder_before_the_scheduled_time_only_offers_the_guided_screen(recordings_dir):
    with recurring_walk(recordings_dir) as moodi:
        action_id = moodi.action_id("activity")
        path = f"/actions/{action_id}/action-schedule"
        current = moodi.request("GET", path)
        start = DUE + timedelta(hours=1)
        schedule = current["action"]["schedule"] | {
            "time": start.strftime("%H:%M"),
            "alert": "before_60",
        }
        moodi.request("PUT", path, {"expected_revision": current["revision"], "schedule": schedule})
        save_attempt(moodi, TODAY - timedelta(days=1))
        moodi.tick(minutes=1)
        reminder = ref("activity", moodi.card())
        early = moodi.chat.open(reminder)
        assert ids(early) == ["open_reminder"] and FOLLOW_UP not in early["message"]
        moodi.tick(hours=1)
        assert FOLLOW_UP in moodi.chat.open(reminder)["message"]
        assert moodi.chat.calls == []


def test_removing_approval_or_deleting_the_action_clears_both_entry_points(recordings_dir):
    with recurring_walk(recordings_dir) as moodi:
        save_attempt(moodi, TODAY - timedelta(days=1))
        moodi.tick(minutes=1)
        reminder = ref("activity", moodi.card())
        [action] = moodi.request("GET", "/actions/confirmed")["actions"]
        assert action["id"] == reminder["action_id"]
        approvals = moodi.services.action_service.confirmations_directory
        (approvals / f"{action['recording_id']}.json").unlink()
        assert moodi.request("GET", "/actions/confirmed")["actions"] == []
        assert moodi.chat.open(reminder)["message"] == CLOSED
        # Restore approval to isolate the deletion check.
        moodi.request(
            "PUT", f"{moodi.recording}/actions/confirmation?include_todos=true", moodi.version
        )
        assert FOLLOW_UP in moodi.chat.open(reminder)["message"]
        moodi.request("DELETE", f"/actions/{action['id']}", status=204)
        assert moodi.request("GET", "/actions/confirmed")["actions"] == []
        assert moodi.chat.open(reminder)["message"] == CLOSED


def test_approved_suggestions_and_continuity_stay_in_the_originating_workspace(tmp_path):
    fake = ReminderContextClient()
    app = reminder_app(tmp_path, fake, workspace_origin=ORIGIN, wave_agent_enabled=True).app
    with (
        TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as first,
        TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as second,
    ):
        registry = app.state.workspace_registry
        mine = open_workspace(first)
        open_workspace(second)
        with registry.background_services(mine) as services:
            moodi = ReminderWorld(first, services or registry.services[mine], NOW, "/api")
            moodi.share_session()
            moodi.approve("activity")
            moodi.schedule("activity", DUE - timedelta(days=1), repeat="daily")
            save_attempt(moodi, TODAY - timedelta(days=1))
            moodi.tick(minutes=1)
            reminder = ref("activity", moodi.card())
            owner = ReminderChat(first, fake, "/api")
            stranger = ReminderChat(second, fake, "/api")
            assert FOLLOW_UP in owner.open(reminder)["message"]
            assert stranger.open(reminder)["message"] == CLOSED
            assert second.get("/api/actions/confirmed").json() == {"actions": []}
            assert stranger.calls == owner.calls == []
