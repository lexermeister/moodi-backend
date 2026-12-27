import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from time import time
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.schemas.actions import PracticeAction, PracticeActionSettings
from app.schemas.pre_session_insights import GeneratedPreSessionBrief
from app.services.pre_session_facts import metric_series
from app.services.pre_session_sample import SAMPLE_DISCUSSION, SAMPLE_NOTE
from tests.test_private import auth_response, bearer, private_settings
from tests.test_therapist_reviews import confirm_plan, create_sample, guest, guest_app, read
from tests.test_workspaces import open_workspace

# These checks use an agreed walk and an agreed note.
pytestmark = pytest.mark.usefixtures("walk_session")
PUBLIC = "/pre-session-report"


def start_sample(patient):
    base, _ = create_sample(patient)
    endpoint = "/api/pre-session-samples/" + base.rsplit("/", 1)[-1]
    assert read(patient.get(endpoint)) is None
    return endpoint, read(patient.post(endpoint))


def edit(patient, endpoint, sample, sections=None, note=""):
    return patient.put(
        endpoint,
        json={
            "expected_revision": sample["brief"]["revision"],
            "reviewed_sections": sections or {},
            "note": note,
        },
    )


def link(patient, endpoint, sample, include_note=False):
    return patient.post(
        endpoint + "/link",
        json={
            "expected_revision": sample["brief"]["revision"],
            "previous_link_id": sample["link"]["link_id"] if sample["link"] else None,
            "include_note": include_note,
        },
    )


def token(created):
    url = urlsplit(created["url"])
    assert url.path == PUBLIC and not url.query
    assert len(url.fragment) == 43
    return url.fragment


def snapshot(visitor, secret):
    return visitor.post(PUBLIC + "/snapshot", headers={"X-Moodi-Report": secret})


def test_share_exact_reviewed_view_and_explicit_note_selection(tmp_path, caplog):
    app = guest_app(tmp_path)
    with guest(app) as patient, guest(app) as visitor:
        open_workspace(patient)
        endpoint, sample = start_sample(patient)
        assert read(patient.post(endpoint)) == sample
        recap = sample["brief"]["sections"][0]["bullets"]
        revised = read(
            edit(
                patient,
                endpoint,
                sample,
                {
                    "last_session": recap[1:],
                    "carry_forward": [SAMPLE_DISCUSSION],
                },
                SAMPLE_NOTE,
            )
        )
        assert link(patient, endpoint, sample).status_code == 409
        created = read(link(patient, endpoint, revised), 201)
        secret = token(created)
        response = snapshot(visitor, secret)
        report = read(response)
        assert report["note"] is None and SAMPLE_NOTE not in response.text
        assert report["sections"][0]["points"] == recap[1:]
        assert recap[0] not in response.text
        assert report["sections"][3]["points"] == [SAMPLE_DISCUSSION]
        assert report["facts"] == sample["brief"]["facts"]
        assert report["facts"]["metrics"][0]["ratings"][1]["value"] == 0
        assert "brief_id" not in response.text and "reviewed_sections" not in response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["x-robots-tag"].startswith("noindex")
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]

        with_note = read(link(patient, endpoint, created["sample"], include_note=True), 201)
        assert snapshot(visitor, secret).status_code == 404
        new_token = token(with_note)
        assert read(snapshot(visitor, new_token))["note"] == SAMPLE_NOTE
        assert snapshot(visitor, "a" * 43).status_code == 404
        assert snapshot(patient, "").status_code == 404
        assert (
            visitor.post(
                PUBLIC + "/snapshot",
                headers={
                    "Origin": "https://elsewhere.example",
                    "X-Moodi-Report": new_token,
                },
            ).status_code
            == 403
        )
        assert (
            visitor.post(
                "/therapist-review/decision",
                headers={"X-Moodi-Review": new_token},
                json={"decision": "approved"},
            ).status_code
            == 404
        )
        assert visitor.post(PUBLIC + "/decision").status_code == 404
        assert visitor.get(PUBLIC).status_code == 200
        assert new_token not in caplog.text and secret not in caplog.text

        revision = read(edit(patient, endpoint, with_note["sample"], {"last_session": recap[:1]}))
        assert snapshot(visitor, new_token).status_code == 404
        assert not revision["link"]
        assert edit(patient, endpoint, sample, {"last_session": []}).status_code == 409
        exact = read(link(patient, endpoint, revision), 201)
        link_id = exact["sample"]["link"]["link_id"]
        revoked = read(patient.delete(endpoint + "/link/" + link_id))
        assert not revoked["link"]["active"]
        assert snapshot(visitor, token(exact)).status_code == 404


def test_public_access_gates_and_expiry(tmp_path):
    app = guest_app(tmp_path / "guest")
    with guest(app) as patient, guest(app) as other:
        open_workspace(patient)
        endpoint, sample = start_sample(patient)
        assert other.get(endpoint).status_code == 401
        open_workspace(other)
        assert other.get(endpoint).status_code == 404
        assert link(other, endpoint, sample).status_code == 404
        real = read(
            patient.post(
                "/api/recordings", files={"file": ("sample.m4a", b"fictional audio", "audio/mp4")}
            ),
            201,
        )
        assert patient.post("/api/pre-session-samples/" + real["id"]).status_code == 404

        private = read(
            edit(patient, endpoint, sample, {"mood": ["Arbitrary private edit."]}, "Private note")
        )
        assert link(patient, endpoint, private).status_code == 409
        restored = read(edit(patient, endpoint, private, note="Private note"))
        assert link(patient, endpoint, restored, include_note=True).status_code == 409
        created = read(link(patient, endpoint, restored), 201)
        secret = token(created)
        assert read(snapshot(other, secret))["note"] is None
        with (
            closing(sqlite3.connect(app.state.workspace_registry.database)) as connection,
            connection,
        ):
            connection.execute("UPDATE pre_session_samples SET expires_at = ?", (int(time()) - 1,))
        assert snapshot(other, secret).status_code == 404

        expired = read(patient.get(endpoint))
        fresh = read(link(patient, endpoint, expired), 201)
        assert patient.delete("/api/demo/data").status_code == 204
        assert snapshot(other, token(fresh)).status_code == 404

    disabled = guest_app(tmp_path / "disabled", therapist_review_demo_enabled=False)
    with guest(disabled) as visitor:
        assert visitor.get(PUBLIC).status_code == 404
    (tmp_path / "private").mkdir()
    private = create_app(
        private_settings(tmp_path / "private"), auth_transport=httpx.MockTransport(auth_response)
    )
    with TestClient(private) as browser:
        assert browser.get(PUBLIC).status_code == 401
        response = browser.get(
            "/private-api/pre-session-samples/" + str(uuid4()), headers=bearer("not-invited")
        )
        assert response.status_code == 403


def test_interval_action_states_and_counting(tmp_path):
    app = guest_app(tmp_path)
    with guest(app) as patient:
        workspace = open_workspace(patient)
        base, draft = create_sample(patient)
        active = confirm_plan(patient, base, draft)
        activity, todo = active
        today = datetime.now(UTC).date().isoformat()
        for outcome in ("completed", "partly_completed", "skipped"):
            read(
                patient.put(
                    f"/api/actions/{activity['id']}/activity-attempts/{uuid4()}",
                    json={
                        "status": "confirmed",
                        "action_revision": activity["revision"],
                        "expected_revision": 0,
                        "selection": {
                            "origin": "agreed",
                            "label": activity["settings"]["agreed_activity"],
                            "source_ids": activity["source_ids"],
                        },
                        "outcome": outcome,
                        "relevant_date": today,
                    },
                )
            )
        read(patient.put(f"/api/actions/{todo['id']}/completion"))
        provider_input = []

        def generate(_, prompt, data):
            provider_input.extend(data["evidence"])
            todo_item = next(item for item in data["evidence"] if item["kind"] == "todo_completion")
            return GeneratedPreSessionBrief.model_validate(
                {
                    "sections": [
                        {
                            "key": "since_last_session",
                            "text": "You marked the work task done.",
                            "evidence_ids": [todo_item["id"]],
                        }
                    ]
                }
            )

        recording_id = base.rsplit("/", 1)[-1]
        with app.state.workspace_registry.use_active(workspace) as services:
            service = services.pre_session_insights_service
            service.generator = SimpleNamespace(generate=generate, model="fictional")
            practice = PracticeAction(
                id=uuid4(),
                type="practise_relaxation_breathing",
                state="active",
                recording_id=UUID(recording_id),
                transcript_version=draft["source_version"],
                candidate_id="practice-fixture",
                source_ids=[],
                source_excerpt="Fictional source",
                settings=PracticeActionSettings(exact_task="Practise slow breathing"),
                created_at=datetime.now(UTC),
                revision=1,
            )
            actions = services.action_service
            actions._atomic_write(
                actions._action_path(practice.id), practice.model_dump(mode="json")
            )
        attempt_base = f"/api/actions/{practice.id}/practice-attempts/"
        read(
            patient.put(
                attempt_base + str(uuid4()),
                json={
                    "status": "confirmed",
                    "outcome": "stopped_early",
                    "tension_before": 9,
                    "tension_after": 0,
                    "before_rating_retrospective": True,
                    "relevant_date": today,
                    "action_revision": 1,
                    "expected_revision": 0,
                },
            )
        )
        read(
            patient.put(
                attempt_base + str(uuid4()),
                json={
                    "status": "draft",
                    "timer_elapsed_seconds": 15,
                    "relevant_date": today,
                    "action_revision": 1,
                    "expected_revision": 0,
                },
            )
        )
        response = patient.post(
            "/api/pre-session-insights",
            json={
                "recording_id": recording_id,
                "time_zone": "UTC",
            },
        )
        facts = read(response)["facts"]
        rows = {row["kind"]: row for row in facts["actions"]}
        assert [record["outcome"] for record in rows[activity["type"]]["records"]] == [
            "completed",
            "partly_completed",
            "skipped",
        ]
        assert rows["todo"]["records"] == [
            {"day": today, "outcome": "completed", "reported_date_only": False}
        ]
        assert rows[practice.type]["in_progress"] and rows[practice.type]["schedule"] == "unknown"
        assert rows[practice.type]["records"][0]["outcome"] == "stopped_early"
        assert not facts["metrics"]
        (logged,) = (item for item in provider_input if item["kind"] == "practice")
        assert logged["before_rating_retrospective"]
        assert (logged["tension_before"], logged["tension_after"]) == (9, 0)
        assert "tension_after" not in response.text and "due_count" not in response.text


def test_comparable_scales_and_optional_zeros():
    first = date(2026, 12, 19)
    third = date(2026, 12, 21)
    series = metric_series(
        [
            (first, {"scale_id": "a", "mood_value": 2, "energy_value": 0}),
            (first, {"scale_id": "b", "mood_value": 8, "sleep_quality_value": 0}),
            (first, {"scale_id": "a", "mood_value": 0}),
            (third, {"scale_id": "a", "mood_value": 4, "motivation_value": 7}),
            (third, {"mood_value": 10}),
        ]
    )
    assert [(item.metric, [rating.value for rating in item.ratings]) for item in series] == [
        ("mood", [0, 4]),
        ("mood", [8]),
        ("energy", [0]),
        ("sleep_quality", [0]),
        ("motivation", [7]),
    ]
    assert [rating.day for rating in series[0].ratings] == [first, third]
