"""The patient is offered the agreed next session, and only their own tap can save it."""

import json
from datetime import date, datetime
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.demo_transcripts import save_demo_transcript
from tests.maya_demo_fixture import maya_provider
from tests.test_maya_demo import (
    ZONE,
    approve,
    freeze,
    load_maya,
    read,
    services_of,
    site,  # noqa: F401
    visitor,
)
from tests.test_private import A, auth_response, bearer, private_settings
from tests.test_workspaces import open_workspace

APPOINTMENT = "/api/reminders/session/appointment"
SETTINGS = "/api/reminders/session/settings"
# The user's own test ran on Sunday, December 27, 2026, in the middle of the day.
DECEMBER_27 = "2026-12-27T08:30:00+00:00"
MEET = "Meet Sunday, January 3, 2027, at 4 p.m."


@pytest.fixture
def maya(site):  # noqa: F811
    freeze(site.monkeypatch, datetime.fromisoformat(DECEMBER_27))
    open_workspace(site.first)
    loaded = load_maya(site.first)
    loaded.path = f"{loaded.base}/next-session"
    loaded.client = site.first
    loaded.site = site
    return loaded


def offer(maya):
    return read(maya.client.get(maya.path))


def saved_appointment(client):
    return read(client.get(SETTINGS))["appointment"]


def edit_summary(maya, text, *, disposition="edited", revision=1):
    items = [
        {"item_id": item["item_id"], "disposition": "retained", "displayed_text": item["text"]}
        for section in maya.draft["result"]["sections"]
        for item in section["bullets"]
    ]
    point = next(item for item in items if item["displayed_text"] == MEET)
    point |= {"disposition": disposition, "displayed_text": text}
    return read(
        maya.client.put(
            f"{maya.base}/insights/review",
            json=maya.keys | {"items": items, "operation": "edit", "expected_revision": revision},
        )
    )


def test_maya_is_offered_the_exact_day_and_time_and_nothing_is_saved_for_her(maya):
    assert maya.day == date(2026, 12, 27)
    assert maya.draft["prompt_version"] == "v0.15.0"
    result = maya.draft["result"]
    [point] = [
        item["text"]
        for section in result["sections"]
        for item in section["bullets"]
        if item["text"].startswith("Meet")
    ]
    assert point == MEET
    # The appointment is not a fourth action.
    assert len(result["action_candidates"]) == 3
    assert offer(maya) == {
        "draft_id": maya.draft["draft_id"],
        "date": "2027-01-03",
        "time": "16:00",
    }
    assert saved_appointment(maya.client) is None


def test_an_answer_is_remembered_and_never_saves_an_appointment(maya):
    draft = maya.draft["draft_id"]
    for body, code in (
        ({"draft_id": draft, "answer": "later"}, 422),
        ({"draft_id": "sha256:older", "answer": "confirmed"}, 409),
    ):
        assert maya.client.put(maya.path, json=body).status_code == code
    assert offer(maya)
    answer = {"draft_id": draft, "answer": "dismissed"}
    # A repeated tap is the same answer.
    assert [maya.client.put(maya.path, json=answer).status_code for _ in range(2)] == [204, 204]
    assert offer(maya) is None
    assert maya.client.put(maya.path, json=answer | {"answer": "confirmed"}).status_code == 409
    assert saved_appointment(maya.client) is None


def test_the_confirmed_value_is_the_one_journey_reads(maya):
    current = offer(maya)
    appointment = {"date": current["date"], "time": current["time"], "time_zone": ZONE}
    read(maya.client.put(APPOINTMENT, json=appointment))
    body = {"draft_id": current["draft_id"], "answer": "confirmed"}
    assert maya.client.put(maya.path, json=body).status_code == 204
    assert saved_appointment(maya.client) == appointment
    assert offer(maya) is None
    # The simulated week keeps the date the patient confirmed.
    approve(maya.client, maya)
    read(maya.client.post("/api/demo/cycle/simulate"))
    assert saved_appointment(maya.client) == appointment


def test_an_existing_appointment_is_not_touched_by_a_new_summary(maya):
    own = {"date": "2027-01-06", "time": "10:00", "time_zone": ZONE}
    read(maya.client.put(APPOINTMENT, json=own))
    assert offer(maya)["date"] == "2027-01-03"
    assert saved_appointment(maya.client) == own


@pytest.mark.parametrize(
    ("text", "disposition", "expected"),
    [
        ("Meet Sunday, January 3, at 4 p.m., online.", "edited", "16:00"),
        ("Meet Sunday, January 3, at 5 p.m.", "edited", None),
        ("Meet Monday, January 4, at 4 p.m.", "edited", "gone"),
        ("Decide when to meet.", "edited", "gone"),
        (None, "removed", "gone"),
    ],
)
def test_the_offer_follows_the_patients_own_edits(maya, text, disposition, expected):
    edit_summary(maya, text, disposition=disposition)
    current = offer(maya)
    assert (current["time"] if current else "gone") == expected


def test_shared_links_and_downloads_hold_the_summary_but_not_the_offer(maya):
    approve(maya.client, maya)
    endpoint = f"{maya.base}/therapist-review"

    def shared():
        state = read(maya.client.get(endpoint))
        made = read(
            maya.client.post(
                endpoint, json={"version": state["version"], "link_id": state["link_id"]}
            ),
            201,
        )
        token = made["url"].partition("#")[2]
        reader = visitor(maya.site.app)
        opened = reader.post("/therapist-review/snapshot", headers={"X-Moodi-Review": token})
        return state["version"], token, read(opened)

    version, token, before = shared()
    text = json.dumps(before)
    # The approved words stay. The offer, its evidence and its answer do not travel.
    assert MEET in text
    assert set(before["snapshot"]) == {"coverage_note", "summary", "actions"}
    for private in ("next_session", "next-session", "2027-01-03", "16:00", "source_excerpt"):
        assert private not in text
    reader = visitor(maya.site.app)
    for method in ("GET", "PUT"):
        refused = reader.request(
            method,
            maya.path,
            headers={"X-Moodi-Review": token},
            json={"draft_id": maya.draft["draft_id"], "answer": "confirmed"},
        )
        assert refused.status_code == 401

    # The private answer changes nothing the therapist was asked to approve.
    body = {"draft_id": maya.draft["draft_id"], "answer": "dismissed"}
    assert maya.client.put(maya.path, json=body).status_code == 204
    assert read(maya.client.get(endpoint))["version"] == version
    again = read(
        visitor(maya.site.app).post("/therapist-review/snapshot", headers={"X-Moodi-Review": token})
    )
    assert again["snapshot"] == before["snapshot"]


def test_another_visitor_never_sees_the_offer_and_a_restart_removes_it(maya):
    with visitor(maya.site.app) as other:
        open_workspace(other)
        assert other.get(maya.path).status_code == 404
    body = {"draft_id": maya.draft["draft_id"], "answer": "dismissed"}
    assert maya.client.put(maya.path, json=body).status_code == 204
    assert maya.client.delete("/api/demo/data").status_code == 204
    open_workspace(maya.client)
    fresh = load_maya(maya.client)
    assert read(maya.client.get(f"{fresh.base}/next-session"))["time"] == "16:00"


def saved_file(maya):
    services = services_of(maya.site, maya.client.headers["X-Moodi-Workspace"])
    return services, services.directory / f"{maya.id}.insights.json"


def test_a_summary_saved_before_this_version_still_opens_without_an_offer(maya):
    services, path = saved_file(maya)
    service = services.session_insights_service
    completed = service.load_completed(UUID(maya.id))
    old = completed.result.model_copy(update={"next_session": None})
    payload = json.loads(path.read_text())
    payload["prompt_version"] = "v0.14.0"
    payload["result"].pop("next_session")
    payload["draft_id"] = service._draft_id(payload["request_fingerprint"], old)
    path.write_text(json.dumps(payload))
    loaded = service.load_completed(UUID(maya.id))
    assert loaded.draft_id == payload["draft_id"] and loaded.result.next_session is None
    assert "next_session" not in loaded.response().model_dump(mode="json")["result"]
    assert offer(maya) is None


def test_a_damaged_answer_is_reported_and_hides_nothing_else(maya):
    services, _ = saved_file(maya)
    (services.directory / f"{maya.id}.next-session.json").write_text("{")
    assert maya.client.get(maya.path).status_code == 502
    assert read(maya.client.get(f"{maya.base}/insights/summary"))["sections"]


def test_an_unproven_proposal_never_costs_the_patient_the_summary(site):  # noqa: F811
    freeze(site.monkeypatch, datetime.fromisoformat(DECEMBER_27))
    parse = site.provider.responses.parse

    def wrong_day(**kwargs):
        response = parse(**kwargs)
        proposal = getattr(response.output_parsed, "next_session", None)
        if proposal:
            proposal.date = date(2027, 1, 4)
        return response

    site.provider.responses.parse = wrong_day
    open_workspace(site.first)
    loaded = load_maya(site.first)
    assert "next_session" not in loaded.draft["result"]
    assert MEET in json.dumps(loaded.draft["result"])
    assert read(site.first.get(f"{loaded.base}/next-session")) is None


def test_a_private_account_keeps_its_own_offer(tmp_path):
    app = create_app(
        private_settings(tmp_path),
        maya_provider(),
        auth_transport=httpx.MockTransport(auth_response),
    )
    day = date(2026, 12, 27)
    with TestClient(app, headers=bearer()) as client:
        services = app.state.accounts.for_owner(A)
        completed = save_demo_transcript(services.directory, "low-mood", session_day=day)
        recording = services.directory / f"{completed.recording_id}.demo-session"
        recording.rename(recording.with_suffix(".m4a"))
        base = f"/private-api/recordings/{completed.recording_id}"
        assert client.get(f"{base}/next-session").json() is None
        body = {"session_date": day.isoformat()}
        read(client.post(f"{base}/insights?include_todos=true", json=body))
        current = read(client.get(f"{base}/next-session"))
        assert (current["date"], current["time"]) == ("2027-01-03", "16:00")
        assert client.get(f"{base}/next-session", headers={"Authorization": ""}).status_code == 401
        assert client.get(f"{base}/next-session", headers=bearer("B")).status_code == 404
        answer = {"draft_id": current["draft_id"], "answer": "confirmed"}
        assert client.put(f"{base}/next-session", json=answer).status_code == 204
        assert read(client.get(f"{base}/next-session")) is None
