import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from time import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.core.config import Settings
from app.main import create_app
from app.schemas.action_schedule import ActionSchedule
from app.schemas.actions import PracticeAction, PracticeActionSettings
from app.services.therapist_snapshot import _shared_action
from tests.test_practice_actions import candidate as practice_candidate
from tests.test_private import auth_response, bearer, private_settings
from tests.test_todo_actions import review_context
from tests.test_workspaces import WorkspaceTestClient, open_workspace
from tests.therapist_review_fixture import (
    ACTIVITY,
    SECOND_POINT,
    SUMMARY,
    TODO,
    fictional_review_provider,
)

# These checks use an agreed walk and an agreed note.
pytestmark = pytest.mark.usefixtures("walk_session")
ORIGIN = "https://demo.example"
PUBLIC = "/therapist-review"


def guest_app(tmp_path, **overrides):
    settings = Settings(
        _env_file=None,
        **(
            {
                "recordings_dir": tmp_path,
                "workspace_origin": ORIGIN,
                "therapist_review_demo_enabled": True,
                "openai_api_key": "fictional",
            }
            | overrides
        ),
    )
    return create_app(settings, fictional_review_provider())


def guest(app):
    return TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})


def read(response, code=200):
    assert response.status_code == code, response.text
    return response.json()


def create_sample(patient):
    sample = read(patient.post("/api/demo/transcripts", json={"case": "low-mood"}), 201)
    base = "/api/recordings/" + sample["recording_id"]
    draft = read(
        patient.post(
            base + "/insights?include_todos=true", json={"session_date": sample["session_date"]}
        )
    )
    return base, draft


def summary_payload(draft, **updates):
    items = [
        {"item_id": item["item_id"], "disposition": "retained", "displayed_text": item["text"]}
        for section in draft["result"]["sections"]
        for item in section["bullets"]
    ]
    return {
        **review_context(draft),
        "items": items,
        "operation": "mark_reviewed",
        "expected_revision": 1,
    } | updates


def confirm_plan(patient, base, draft, *, todo_details=None, skip_todo=False):
    actions = []
    for candidate in draft["result"]["action_candidates"]:
        if candidate["type"] == "todo":
            settings = {"exact_task": candidate["exact_task"], "due_date": "2027-05-12"}
            settings.update(todo_details or {})
            skip = skip_todo
        elif candidate["type"] == "record_mood" and not candidate["source_ids"]:
            settings = None
            skip = True
        else:
            settings = {
                key: candidate[key]
                for key in (
                    "exact_task",
                    "assignment_kind",
                    "agreed_activity",
                    "frequency",
                    "timing",
                    "reference_period",
                )
            }
            skip = False
        schedule = None
        if candidate["type"] == "do_enjoyable_or_meaningful_activity":
            suggestion = candidate["suggested_schedule"]
            schedule = {key: suggestion[key] for key in ("date", "time", "time_zone")}
        action_review = read(
            patient.put(
                base + f"/action-candidates/{candidate['id']}/review",
                json=review_context(draft)
                | {
                    "disposition": "reject" if skip else "activate",
                    "settings": None if skip else settings,
                    "schedule": schedule,
                },
            )
        )
        if action_review["action"]:
            actions.append(action_review["action"])
    confirmation = base + "/actions/confirmation?include_todos=true"
    read(
        patient.put(
            confirmation,
            json=review_context(draft)
            | {
                "confirm_empty": not draft["result"]["action_candidates"],
            },
        )
    )
    return actions


def share(patient, endpoint):
    current = read(patient.get(endpoint))
    result = read(
        patient.post(
            endpoint,
            json={
                "version": current["version"],
                "link_id": current["link_id"],
            },
        ),
        201,
    )
    parsed = urlsplit(result["url"])
    assert parsed.path == PUBLIC
    assert parsed.netloc == urlsplit(ORIGIN).netloc
    assert not parsed.query and len(parsed.fragment) == 43
    return result["review"], parsed.fragment


def reviewer_post(browser, path, token, **options):
    return browser.post(
        PUBLIC + "/" + path,
        headers={"X-Moodi-Review": token} | options.pop("headers", {}),
        **options,
    )


def test_an_agreed_relative_evening_reaches_the_therapist_as_a_date_and_time(tmp_path):
    app = guest_app(tmp_path)
    with guest(app) as patient:
        open_workspace(patient)
        base, draft = create_sample(patient)
        read(patient.put(base + "/insights/review", json=summary_payload(draft)))
        confirm_plan(patient, base, draft)
        _, token = share(patient, base + PUBLIC)
        snapshot = read(reviewer_post(guest(app), "snapshot", token))["snapshot"]

    second_evening = date.fromisoformat(draft["session_date"]) + timedelta(days=2)
    assert snapshot["actions"][0] == {
        "title": "Take a five-minute walk",
        "instructions": ACTIVITY,
        "details": {"Date": second_evening.isoformat(), "Time": "19:15 (Asia/Dubai)"},
    }


def revise_summary(patient, base, draft, revised_item):
    payload = summary_payload(draft, operation="edit")
    payload["items"][0].update(revised_item)
    editable = read(patient.put(base + "/insights/review", json=payload))
    updated = payload | {"operation": "mark_reviewed", "expected_revision": editable["revision"]}
    read(patient.put(base + "/insights/review", json=updated))


def test_requires_both_reviews_and_shares_only_exact_allowed_snapshot(tmp_path, caplog):
    app = guest_app(tmp_path)
    with guest(app) as patient:
        workspace_id = open_workspace(patient)
        base, draft = create_sample(patient)
        endpoint = base + PUBLIC
        assert read(patient.get(endpoint))["blocker"] == "summary"
        assert (
            patient.post(endpoint, json={"version": "0" * 64, "link_id": None}).status_code == 409
        )
        review = read(patient.put(base + "/insights/review", json=summary_payload(draft)))
        assert read(patient.get(endpoint))["blocker"] == "actions"
        actions = confirm_plan(patient, base, draft)
        status, token = share(patient, endpoint)
        assert status["status"] == "pending"
        assert 0 < status["expires_at"] - int(time()) <= 86400
        with closing(sqlite3.connect(tmp_path / "workspace-sessions.sqlite3")) as db:
            assert (
                db.execute("SELECT token_hash FROM therapist_reviews").fetchone()[0]
                == sha256(token.encode()).hexdigest()
            )
        reviewer = guest(app)
        page = reviewer.get(PUBLIC)
        assert page.status_code == 200
        assert page.headers["referrer-policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert token not in page.text and not reviewer.cookies
        assert 'property="og:title" content="Moodi · Therapist review"' in page.text
        assert (
            'property="og:description" content="Review the fictional session summary' in page.text
        )
        assert all(text not in page.text for text in (SUMMARY, SECOND_POINT, ACTIVITY, TODO))
        assert f'property="og:url" content="{ORIGIN}{PUBLIC}"' in page.text
        assert f'property="og:image" content="{ORIGIN}{PUBLIC}/preview.png"' in page.text
        assert reviewer.head(PUBLIC).status_code == 200
        preview = reviewer.get(PUBLIC + "/preview.png")
        assert preview.status_code == 200
        assert preview.headers["content-type"] == "image/png"
        assert preview.headers["cache-control"] == "no-store"
        assert reviewer.head(PUBLIC + "/preview.png").headers["content-length"] == str(
            len(preview.content)
        )
        with Image.open(BytesIO(preview.content)) as image:
            assert image.size == (1200, 630)
            assert image.format == "PNG"
        result = reviewer_post(reviewer, "snapshot", token)
        assert result.headers["cache-control"] == "no-store"
        snapshot = read(result)["snapshot"]
        assert snapshot["summary"] == [
            {
                "heading": section["heading"],
                "points": [item["displayed_text"] for item in section["items"]],
            }
            for section in review["sections"]
        ]
        assert [action["instructions"] for action in snapshot["actions"]] == [ACTIVITY, TODO]
        assert snapshot["actions"][0]["details"]["Time"] == "19:15 (Asia/Dubai)"
        assert snapshot["actions"][1]["details"]["Due date"] == "2027-05-12"
        assert workspace_id not in result.text and draft["recording_id"] not in result.text
        assert not any(
            term in result.text for term in ("source_excerpt", "I had already put", "transcript")
        )
        assert reviewer.get(endpoint, headers={"X-Moodi-Review": token}).status_code == 401
        assert (
            reviewer.get(base + "/insights/summary", headers={"X-Moodi-Review": token}).status_code
            == 401
        )
        assert (
            reviewer_post(
                reviewer, "decision", token, json={"decision": "approved", "summary": "injected"}
            ).status_code
            == 422
        )
        assert (
            reviewer_post(
                reviewer,
                "decision",
                token,
                json={"decision": "approved"},
                headers={"Origin": "https://another.example"},
            ).status_code
            == 403
        )
        assert (
            read(reviewer_post(reviewer, "decision", token, json={"decision": "approved"}))[
                "status"
            ]
            == "approved"
        )
        assert read(patient.get(endpoint))["status"] == "approved"
        assert read(patient.get(base + "/insights/review")) == review
        assert [read(patient.get(f"/api/actions/{action['id']}")) for action in actions] == actions
        assert token not in caplog.text and workspace_id not in caplog.text
        cookie = patient.cookies.get("__Host-moodi-workspace")
    with guest(guest_app(tmp_path)) as reopened:
        reopened.cookies.set("__Host-moodi-workspace", cookie)
        assert open_workspace(reopened) == workspace_id
        assert read(reopened.get(endpoint))["status"] == "approved"
        assert read(reviewer_post(guest(reopened.app), "snapshot", token))["status"] == "approved"


def test_reject_and_reapprove_revised_summary_and_action_plan(tmp_path):
    app = guest_app(tmp_path)
    with guest(app) as patient:
        open_workspace(patient)
        base, draft = create_sample(patient)
        endpoint = base + PUBLIC
        read(patient.put(base + "/insights/review", json=summary_payload(draft)))
        _, todo = confirm_plan(patient, base, draft)
        first, original = share(patient, endpoint)
        spectator = guest(app)
        read(reviewer_post(spectator, "decision", original, json={"decision": "rejected"}))
        assert read(patient.get(endpoint))["status"] == "rejected"
        assert (
            reviewer_post(
                spectator, "decision", original, json={"decision": "approved"}
            ).status_code
            == 409
        )

        revise_summary(patient, base, draft, {"disposition": "removed", "displayed_text": None})
        assert read(patient.get(endpoint))["status"] == "changed"
        assert reviewer_post(spectator, "snapshot", original).status_code == 404
        assert (
            reviewer_post(
                spectator, "decision", original, json={"decision": "approved"}
            ).status_code
            == 404
        )
        assert (
            patient.post(
                endpoint, json={"version": first["version"], "link_id": first["link_id"]}
            ).status_code
            == 409
        )
        _, revised = share(patient, endpoint)
        new_summary = read(reviewer_post(spectator, "snapshot", revised))["snapshot"]["summary"]
        assert new_summary[0]["points"] == [SECOND_POINT]
        read(reviewer_post(spectator, "decision", revised, json={"decision": "approved"}))
        assert read(patient.get(endpoint))["status"] == "approved"

        path = f"/api/actions/{todo['id']}"
        read(patient.put(path + "/completion"))
        assert read(patient.get(endpoint))["status"] == "approved"
        read(
            patient.put(
                path + "/due-date",
                json={"due_date": "2027-05-13", "expected_revision": todo["revision"] + 1},
            )
        )
        assert read(patient.get(endpoint))["status"] == "changed"
        assert (
            reviewer_post(spectator, "decision", revised, json={"decision": "approved"}).status_code
            == 404
        )
        latest, new_token = share(patient, endpoint)
        assert latest["status"] == "pending"
        snapshot = read(reviewer_post(spectator, "snapshot", new_token))["snapshot"]
        assert snapshot["actions"][1]["details"]["Due date"] == "2027-05-13"


def test_replacement_revocation_expiration_reset_and_other_workspace(tmp_path):
    app = guest_app(tmp_path)
    with guest(app) as patient:
        workspace_id = open_workspace(patient)
        base, draft = create_sample(patient)
        endpoint = base + PUBLIC
        read(patient.put(base + "/insights/review", json=summary_payload(draft)))
        confirm_plan(patient, base, draft, skip_todo=True)
        other = guest(app)
        open_workspace(other)
        first, original = share(patient, endpoint)
        next_status, replacement = share(patient, endpoint)
        assert reviewer_post(other, "snapshot", original).status_code == 404
        assert other.get(endpoint).status_code == 404
        assert (
            other.post(
                endpoint,
                json={"version": next_status["version"], "link_id": next_status["link_id"]},
            ).status_code
            == 404
        )
        assert (
            other.request("DELETE", endpoint, json={"link_id": next_status["link_id"]}).status_code
            == 404
        )
        assert (
            patient.request("DELETE", endpoint, json={"link_id": first["link_id"]}).status_code
            == 409
        )
        assert len(read(reviewer_post(other, "snapshot", replacement))["snapshot"]["actions"]) == 1
        assert (
            read(patient.request("DELETE", endpoint, json={"link_id": next_status["link_id"]}))[
                "status"
            ]
            == "revoked"
        )
        assert (
            reviewer_post(other, "decision", replacement, json={"decision": "approved"}).status_code
            == 404
        )

        _, expired = share(patient, endpoint)
        with closing(sqlite3.connect(tmp_path / "workspace-sessions.sqlite3")) as db, db:
            db.execute("UPDATE therapist_reviews SET expires_at = ?", (int(time()) - 1,))
        assert read(patient.get(endpoint))["status"] == "expired"
        assert reviewer_post(other, "snapshot", expired).status_code == 404
        assert (
            reviewer_post(other, "decision", expired, json={"decision": "rejected"}).status_code
            == 404
        )
        assert reviewer_post(other, "snapshot", "x" * 43).status_code == 404
        assert reviewer_post(other, "snapshot", "invalid").status_code == 404

        with closing(sqlite3.connect(tmp_path / "workspace-sessions.sqlite3")) as db, db:
            expires_at = int(time()) + 90
            db.execute(
                "UPDATE sessions SET expires_at = ? WHERE workspace_id = ?",
                (expires_at, workspace_id),
            )
        status, before_reset = share(patient, endpoint)
        assert status["expires_at"] == expires_at
        assert patient.delete("/api/demo/data").status_code == 204
        assert reviewer_post(other, "snapshot", before_reset).status_code == 404
        assert (
            reviewer_post(
                other, "decision", before_reset, json={"decision": "approved"}
            ).status_code
            == 404
        )
        app.state.workspace_registry._maintain(False)
        with closing(sqlite3.connect(tmp_path / "workspace-sessions.sqlite3")) as db:
            assert not db.execute("SELECT 1 FROM therapist_reviews").fetchone()


def test_simultaneous_decisions_are_final_and_retry_safe(tmp_path):
    app = guest_app(tmp_path)
    with guest(app) as patient:
        open_workspace(patient)
        base, draft = create_sample(patient)
        endpoint = base + PUBLIC
        read(patient.put(base + "/insights/review", json=summary_payload(draft)))
        confirm_plan(patient, base, draft)
        _, token = share(patient, endpoint)

        def decide(decision):
            return reviewer_post(guest(app), "decision", token, json={"decision": decision})

        with ThreadPoolExecutor(max_workers=2) as workers:
            responses = list(workers.map(decide, ["approved", "rejected"]))
        assert sorted(response.status_code for response in responses) == [200, 409]
        saved = read(patient.get(endpoint))["status"]
        assert read(decide(saved))["status"] == saved


@pytest.mark.parametrize("custom_summary", [True, False], ids=["summary", "todo"])
def test_custom_guest_text_cannot_be_shared(tmp_path, custom_summary):
    with guest(guest_app(tmp_path)) as patient:
        open_workspace(patient)
        base, draft = create_sample(patient)
        endpoint = base + PUBLIC
        read(patient.put(base + "/insights/review", json=summary_payload(draft)))
        text = "Custom personal information to keep within my workspace."
        if custom_summary:
            revise_summary(patient, base, draft, {"disposition": "edited", "displayed_text": text})
        plan = confirm_plan(
            patient, base, draft, todo_details=None if custom_summary else {"exact_task": text}
        )
        if not custom_summary:
            assert plan[-1]["settings"]["exact_task"] == text
        assert read(patient.get(endpoint))["blocker"] == "private_text"
        attempted = patient.post(endpoint, json={"version": "0" * 64, "link_id": None})
        assert attempted.status_code == 409 and text not in attempted.text


def test_disabled_for_upload_standalone_private_and_disabled_guest(tmp_path):
    with guest(guest_app(tmp_path / "guest")) as patient:
        open_workspace(patient)
        upload = read(
            patient.post(
                "/api/recordings", files={"file": ("test.wav", b"fictional", "audio/wav")}
            ),
            201,
        )
        endpoint = f"/api/recordings/{upload['id']}" + PUBLIC
        assert patient.get(endpoint).status_code == 404
        assert (
            patient.post(endpoint, json={"version": "0" * 64, "link_id": None}).status_code == 404
        )
    for options in ({"therapist_review_demo_enabled": False}, {"workspace_origin": None}):
        with guest(guest_app(tmp_path / "disabled", **options)) as browser:
            assert browser.get(PUBLIC).status_code == 404
            assert browser.get(PUBLIC + "/preview.png").status_code == 404
            assert reviewer_post(browser, "snapshot", "x" * 43).status_code == 404

    root = tmp_path / "private"
    root.mkdir()
    private = create_app(
        private_settings(root, therapist_review_demo_enabled=True),
        auth_transport=httpx.MockTransport(auth_response),
    )
    with TestClient(private, base_url=ORIGIN, headers=bearer()) as account:
        assert account.get(PUBLIC).status_code == 404
        assert account.get(PUBLIC + "/preview.png").status_code == 404
        assert account.get(endpoint.replace("/api/", "/private-api/")).status_code == 404
        assert (
            account.post(
                endpoint.replace("/api/", "/private-api/"),
                json={"version": "0" * 64, "link_id": None},
            ).status_code
            == 404
        )


def test_explicit_empty_plan_confirmation_can_be_shared(tmp_path):
    settings = Settings(
        _env_file=None,
        recordings_dir=tmp_path,
        workspace_origin=ORIGIN,
        therapist_review_demo_enabled=True,
        openai_api_key="fictional",
    )
    app = create_app(settings, fictional_review_provider(with_actions=False))
    with guest(app) as patient:
        open_workspace(patient)
        base, draft = create_sample(patient)
        read(patient.put(base + "/insights/review", json=summary_payload(draft)))
        assert read(patient.get(base + PUBLIC))["blocker"] == "actions"
        assert confirm_plan(patient, base, draft) == []
        _, token = share(patient, base + PUBLIC)
        assert read(reviewer_post(guest(app), "snapshot", token))["snapshot"]["actions"] == []


def test_mood_plan_and_reminder_keep_using_saved_schedule(tmp_path):
    settings = Settings(
        _env_file=None,
        recordings_dir=tmp_path,
        workspace_origin=ORIGIN,
        therapist_review_demo_enabled=True,
        openai_api_key="fictional",
        mood_reminders_enabled=True,
    )
    app = create_app(settings, WorkspaceTestClient())
    with guest(app) as patient:
        open_workspace(patient)
        sample = read(patient.post("/api/demo/transcripts", json={"case": "mood-check-in"}), 201)
        base = f"/api/recordings/{sample['recording_id']}"
        draft = read(
            patient.post(base + "/insights", json={"session_date": sample["session_date"]})
        )
        read(patient.put(base + "/insights/review", json=summary_payload(draft)))
        candidate = draft["result"]["action_candidates"][0]
        settings = {
            key: candidate[key]
            for key in (
                "exact_task",
                "frequency",
                "timing",
                "reference_period",
                "configuration",
            )
        } | {
            "what_to_record": ["mood", "energy"],
            "duration_kind": "ongoing",
            "duration_days": None,
            "cadence": "daily",
            "preferred_check_in_time": "20:00",
            "preferred_time_zone": "Europe/Belgrade",
        }
        action = read(
            patient.put(
                base + f"/action-candidates/{candidate['id']}/review",
                json={
                    **review_context(draft),
                    "disposition": "activate",
                    "settings": settings,
                },
            )
        )["action"]
        read(
            patient.put(
                base + "/actions/confirmation?include_todos=true", json=review_context(draft)
            )
        )
        _, token = share(patient, base + PUBLIC)
        reviewer = guest(app)
        details = read(reviewer_post(reviewer, "snapshot", token))["snapshot"]["actions"][0][
            "details"
        ]
        assert details["Record"] == "Mood, Energy"
        assert details["Schedule"] == "Daily at 20:00 (Europe/Belgrade)"
        updated = read(
            patient.put(
                f"/api/actions/{action['id']}/schedule",
                json={
                    "expected_revision": action["revision"],
                    "preferred_check_in_time": "21:30",
                    "preferred_time_zone": "Europe/Belgrade",
                    "cadence": "daily",
                    "weekly_weekday": None,
                    "reminders_enabled": True,
                },
            )
        )["action"]
        assert updated["settings"]["preferred_check_in_time"] == "21:30"
        assert updated["reminders_enabled"]
        assert (
            reviewer_post(reviewer, "decision", token, json={"decision": "approved"}).status_code
            == 404
        )


@pytest.mark.parametrize(
    ("frequency", "timing", "suggested_date", "schedule", "expected_schedule"),
    [
        (
            "Every other day",
            "Before lunch",
            None,
            None,
            {"Frequency": "Every other day", "When": "Before lunch"},
        ),
        (
            "Every other day",
            "Before lunch",
            "2027-05-12",
            {"date": "2027-05-12", "time": "12:00", "every_days": 2},
            {
                "Starts": "2027-05-12",
                "Time": "12:00 (Asia/Dubai)",
                "Frequency": "Every 2 days",
            },
        ),
        (
            "Three times a week",
            "After work",
            "2027-05-12",
            {"date": "2027-05-12", "time": "18:00", "days": ["monday", "wednesday", "friday"]},
            {
                "Starts": "2027-05-12",
                "Time": "18:00 (Asia/Dubai)",
                "Frequency": "Mon, Wed, Fri",
            },
        ),
        (
            "Every other day",
            "Before lunch",
            None,
            {"time": "11:30"},
            {
                "Time": "11:30 (Asia/Dubai)",
                "Agreed timing": "Before lunch",
                "Agreed frequency": "Every other day",
            },
        ),
        (
            "Every day",
            "2027-05-12",
            None,
            {"date": "2027-05-12", "repeat": "daily"},
            {"Starts": "2027-05-12", "Frequency": "Daily"},
        ),
        (
            "One-off",
            "at 11:30 a.m.",
            None,
            {"time": "11:30"},
            {"Time": "11:30 (Asia/Dubai)"},
        ),
    ],
)
def test_practice_snapshot_has_instruction_details_without_patient_history(
    frequency, timing, suggested_date, schedule, expected_schedule
):
    candidate = practice_candidate(
        technique="Slow exhale",
        duration_minutes=4,
        repetitions="Two rounds",
        limits="Pause if uncomfortable",
        frequency=frequency,
        timing=timing,
        resource_url="https://example.invalid/practice",
        suggested_schedule={
            "date": suggested_date,
            "time": "12:00",
            "time_zone": None,
            "duration_days": None,
        },
    )
    action = PracticeAction(
        id=uuid4(),
        type=candidate.type,
        state="active",
        recording_id=uuid4(),
        transcript_version="fixture",
        candidate_id=candidate.id,
        source_ids=candidate.source_ids,
        source_excerpt=candidate.source_excerpt,
        schedule=ActionSchedule.model_validate({"time_zone": "Asia/Dubai"} | schedule)
        if schedule
        else None,
        settings=PracticeActionSettings(
            **candidate.model_dump(
                include={
                    "exact_task",
                    "technique",
                    "duration_minutes",
                    "repetitions",
                    "limits",
                    "frequency",
                    "timing",
                    "resource_url",
                }
            )
        ),
        created_at=datetime.now(UTC),
        revision=1,
    )
    shared = _shared_action(candidate, action)
    assert shared.instructions == candidate.exact_task
    assert shared.details == {
        "Technique": "Slow exhale",
        "Duration": "4 min",
        "Repetitions": "Two rounds",
        "Limits": "Pause if uncomfortable",
        **expected_schedule,
        "Resource": "https://example.invalid/practice",
    }
