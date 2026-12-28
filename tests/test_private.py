"""Private API contracts use fictional identities and an offline Auth transport."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.schemas.mood_reminders import mood_reminder_id
from app.services import actions as actions_module
from app.services import mood_reminders as reminders_module
from tests.elevenlabs_fixture import create_app_with_mocked_transcription
from tests.test_actions import reviewed_settings
from tests.test_mood_reminders import ReminderClient
from tests.test_mood_setup import setup_request
from tests.test_session_insights import FakeOpenAIClient
from tests.test_session_insights_review import review_payload
from tests.test_workspaces import ORIGIN, open_workspace

A, B = UUID(int=1), UUID(int=2)
AUTH_URL = "https://auth.example.invalid"
KEY = "sb_publishable_fictional"
API = "/private-api"
SCHEDULE = {"date": "2031-06-12", "time": "15:00"}
NOTE = {"key": "new", "note": "Prepare fictional questions."}


def private_settings(root: Path, **overrides) -> Settings:
    return Settings(
        _env_file=None,
        **(
            {
                "private_mode": True,
                "private_data_dir": root,
                "supabase_url": AUTH_URL,
                "supabase_publishable_key": KEY,
                "private_user_ids": [A, B],
                "openai_api_key": "fictional",
            }
            | overrides
        ),
    )


def auth_response(request: httpx.Request) -> httpx.Response:
    assert request.url == f"{AUTH_URL}/auth/v1/user"
    assert request.headers["apikey"] == KEY
    token = request.headers["Authorization"].removeprefix("Bearer ")
    if token == "offline":
        raise httpx.ConnectTimeout("fictional outage")
    if token == "malformed":
        return httpx.Response(200, json={"id": "invalid"})
    if token == "denied":
        return httpx.Response(403)
    if token == "guest":
        return httpx.Response(401)
    owner = {"A": A, "new-A": A, "B": B, "anonymous": A, "unconfirmed": A}.get(token, uuid4())
    return httpx.Response(
        200,
        json={
            "id": str(owner),
            "is_anonymous": token == "anonymous",
            "email_confirmed_at": None if token == "unconfirmed" else "2026-01-01T00:00:00Z",
            "user_metadata": {"user_id": str(A)},
        },
    )


def app_for(root: Path):
    root.mkdir(exist_ok=True)
    return create_app_with_mocked_transcription(
        private_settings(root),
        FakeOpenAIClient(record_mood_candidate=True),
        auth_transport=httpx.MockTransport(auth_response),
    )


def bearer(token="A"):
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(
    "override",
    [
        {"supabase_url": None},
        {"supabase_url": "http://example.com"},
        {"supabase_publishable_key": "sb_secret_example"},
        {"private_user_ids": []},
        {"private_data_dir": None},
        {"private_data_dir": Path("relative")},
        {"workspace_origin": ORIGIN},
        {"workspace_web_dir": Path("/web")},
        {"private_mode": False},
        {"transcription_fixture_path": "fictional"},
        {"mood_reminder_test_token": "private-test-token"},
    ],
)
def test_incomplete_or_mixed_settings_fail_closed(tmp_path, override):
    with pytest.raises(ValueError):
        private_settings(tmp_path, **override)


def test_cannot_reuse_existing_storage_in_either_direction(tmp_path):
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "old.txt").write_text("Unowned fictional history")
    with pytest.raises(ValueError), TestClient(app_for(legacy)):
        pass
    with TestClient(app_for(tmp_path / "private")):
        pass
    for root in [tmp_path / "private", tmp_path / "private" / str(A)]:
        with (
            pytest.raises(ValueError),
            TestClient(
                create_app(Settings(_env_file=None, recordings_dir=root, workspace_origin=ORIGIN))
            ),
        ):
            pass
    assert (legacy / "old.txt").read_text() == "Unowned fictional history"


def test_private_boundary_and_invites(tmp_path):
    with TestClient(app_for(tmp_path)) as client:
        assert client.get("/health").status_code == 200
        for method, path in [
            ("GET", "/actions"),
            ("POST", "/recordings"),
            ("PUT", "/schedule"),
            ("GET", "/library"),
            ("POST", "/pre-session-insights"),
            ("GET", "/reminders/mood"),
        ]:
            response = client.request(method, API + path)
            assert response.status_code == 401, path
            assert response.headers["cache-control"] == "no-store"
        for token, expected in [
            ("guest", 401),
            ("denied", 401),
            ("not-invited", 403),
            ("anonymous", 403),
            ("unconfirmed", 403),
            ("malformed", 503),
            ("offline", 503),
        ]:
            assert client.get(API + "/actions", headers=bearer(token)).status_code == expected
        assert client.get(API + "/session", headers=bearer()).json() == {"user_id": str(A)}
        for method, path in [
            ("POST", API + "/demo/session"),
            ("DELETE", API + "/demo/data"),
            ("POST", API + "/demo/transcripts"),
            ("GET", "/actions"),
            ("GET", "/api/actions"),
            ("DELETE", "/demo/data"),
        ]:
            assert client.request(method, path, headers=bearer()).status_code == 404
        assert (
            client.get(
                API + "/session", headers=bearer() | {"X-Moodi-Workspace": "guest"}
            ).status_code
            == 401
        )


def test_private_device_return_and_guest_reset(tmp_path):
    private_dir = tmp_path / "private"
    guest = Settings(_env_file=None, workspace_origin=ORIGIN, recordings_dir=tmp_path / "demo")
    with TestClient(app_for(private_dir), headers=bearer()) as client:
        for path, payload in [("/schedule", SCHEDULE), ("/note", NOTE)]:
            assert client.get(API + path).json() is None
            assert client.put(API + path, json=payload).status_code == 204
            assert client.get(API + path, headers=bearer("B")).json() is None
        assert (
            client.put(API + "/schedule", json={"date": "bad", "time": "32:84"}).status_code == 422
        )
        assert (
            client.put(API + "/note", headers=bearer("B"), json=NOTE | {"note": "B"}).status_code
            == 204
        )
    with TestClient(create_app(guest), base_url=ORIGIN, headers={"Origin": ORIGIN}) as demo:
        workspace_id = open_workspace(demo)
        with TestClient(app_for(private_dir), base_url=ORIGIN) as private:
            private.cookies.update(demo.cookies)
            assert (
                private.get(
                    API + "/actions", headers={"X-Moodi-Workspace": workspace_id}
                ).status_code
                == 401
            )
        assert demo.delete("/api/demo/data").status_code == 204
        assert open_workspace(demo) != workspace_id
        assert demo.get("/api/actions").json()["actions"] == []
    with TestClient(app_for(private_dir), headers=bearer("new-A")) as new_device:
        assert new_device.get(API + "/schedule").json() == SCHEDULE
        assert new_device.get(API + "/note").json() == NOTE
        assert new_device.get(API + "/note", headers=bearer("B")).json()["note"] == "B"


def test_recording_history_audio_actions_and_mutations_are_owner_scoped(tmp_path):
    with TestClient(app_for(tmp_path), headers=bearer()) as client:
        uploaded = client.post(
            API + "/recordings",
            data={"duration_ms": "1800", "session_date": "2026-12-11"},
            files={"file": ("sample.wav", b"fictional", "audio/wav")},
        )
        assert uploaded.status_code == 201, uploaded.text
        rid = uploaded.json()["id"]
        path = f"{API}/recordings/{rid}"
        assert client.post(path + "/transcription").status_code == 200
        response = client.post(path + "/insights", json={"session_date": "2026-12-11"})
        assert response.status_code == 200, response.text
        draft = response.json()
        candidate = draft["result"]["action_candidates"][0]
        review_path = path + f"/action-candidates/{candidate['id']}/review"
        review = {
            "draft_id": draft["draft_id"],
            "source_version": draft["source_version"],
            "disposition": "activate",
            "settings": reviewed_settings(candidate)
            | {"duration_kind": "ongoing", "duration_days": None, "end_date": None},
        }
        response = client.put(review_path, json=review)
        assert response.status_code == 200, response.text
        action_path = API + "/actions/" + response.json()["action"]["id"]
        own_schedule = client.get(action_path + "/schedule").json()
        schedule_update = {
            "cadence": "weekdays",
            "weekly_weekday": None,
            "preferred_check_in_time": "21:00",
            "preferred_time_zone": "Europe/Belgrade",
            "expected_revision": own_schedule["action"]["revision"],
        }
        assert not own_schedule["reminder_service_available"]
        assert client.put(action_path + "/schedule", json=schedule_update).status_code == 200
        assert client.get(action_path + "/schedule", headers=bearer("B")).status_code == 404
        assert (
            client.put(
                action_path + "/schedule", json=schedule_update, headers=bearer("B")
            ).status_code
            == 404
        )
        saved = review_payload(draft, disposition="edited", displayed_text="A fictional summary.")
        review_url = path + "/insights/review"
        reviewed = client.put(review_url, json=saved)
        assert reviewed.status_code == 200
        pdf_url = path + "/insights/summary.pdf"
        params = {"draft_id": draft["draft_id"], "revision": reviewed.json()["revision"]}
        assert client.get(pdf_url, params=params).content.startswith(b"%PDF")
        other = bearer("B")
        assert client.get(pdf_url, headers=other, params=params).status_code == 404
        assert client.get(review_url, headers=other).status_code == 404
        assert client.put(review_url, json=saved, headers=other).status_code == 404
        assert client.get(action_path + "/entries", headers=other).status_code == 404
        assert (
            client.post(
                API + "/pre-session-insights",
                json={"recording_id": rid, "time_zone": "UTC"},
                headers=other,
            ).status_code
            == 404
        )
        assert client.get(API + "/library", headers=other).json() == []
        assert client.get(API + "/actions", headers=other).json()["actions"] == []
        assert client.get(path + "/audio", headers=other).status_code == 404
        assert client.post(path + "/transcription", headers=other).status_code == 404
        assert client.post(path + "/insights", headers=other, json={}).status_code == 404
        assert client.put(review_path, headers=other, json=review).status_code == 404
        assert client.delete(action_path, headers=other).status_code == 404
        assert client.delete(API + "/library/" + rid, headers=other).status_code == 404
    with TestClient(app_for(tmp_path), headers=bearer("new-A")) as client:
        assert client.get(action_path).status_code == 200
        assert (
            client.get(action_path + "/schedule").json()["action"]["settings"][
                "preferred_check_in_time"
            ]
            == "21:00"
        )
        (item,) = client.get(API + "/library").json()
        assert item["backendRecordingId"] == rid == item["id"]
        assert item["sessionInsightsReview"] == reviewed.json()
        assert item["durationMs"] == 1800
        assert item["sessionDate"] == "2026-12-11"
        assert item["transcriptTurns"][0]["role"] == "therapist"
        assert item["sessionInsights"]["draft_id"] == draft["draft_id"]
        assert client.get(path + "/audio").content == b"fictional"
        assert client.delete(API + "/library/" + rid).status_code == 204
        assert client.get(API + "/library").json() == []


def test_refuse_missing_volume_and_rebinding_to_another_project(tmp_path):
    missing = tmp_path / "unmounted"
    with pytest.raises(ValueError), TestClient(create_app(private_settings(missing))):
        pass
    assert not missing.exists()
    with TestClient(app_for(tmp_path)):
        pass
    with (
        pytest.raises(ValueError),
        TestClient(
            create_app(private_settings(tmp_path, supabase_url="https://different.example.invalid"))
        ),
    ):
        pass


def test_private_volume_cannot_sit_inside_public_assets(tmp_path):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("Fictional site")
    with pytest.raises(ValueError), TestClient(app_for(web / "private")):
        pass


def test_expired_guest_replaced_without_access_to_previous_progress(tmp_path, monkeypatch):
    from time import time

    from app.services import workspaces

    settings = Settings(_env_file=None, workspace_origin=ORIGIN, recordings_dir=tmp_path)
    with TestClient(create_app(settings), base_url=ORIGIN, headers={"Origin": ORIGIN}) as guest:
        first = open_workspace(guest)
        upload = guest.post(
            "/api/recordings", files={"file": ("session.wav", b"fictional", "audio/wav")}
        )
        assert upload.status_code == 201
        now = time()
        monkeypatch.setattr(workspaces, "time", lambda: now + 7 * 86400 + 1)
        assert guest.get("/api/demo/session").status_code == 401
        assert open_workspace(guest) != first
        assert guest.post(f"/api/recordings/{upload.json()['id']}/transcription").status_code == 404


def test_private_factory_never_opens_default_application(monkeypatch):
    from app import main

    monkeypatch.setattr(main, "get_settings", lambda: Settings(_env_file=None))
    with pytest.raises(ValueError):
        main.create_private_app()


def test_access_is_rechecked_after_revocation(tmp_path):
    permitted = True

    def get_user(request):
        return auth_response(request) if permitted else httpx.Response(401)

    app = create_app(private_settings(tmp_path), auth_transport=httpx.MockTransport(get_user))
    with TestClient(app, headers=bearer()) as client:
        assert client.put(API + "/note", json=NOTE).status_code == 204
        permitted = False
        assert client.get(API + "/note").status_code == 401
        assert client.put(API + "/note", json=NOTE | {"note": "changed"}).status_code == 401
        permitted = True
        assert client.get(API + "/note").json() == NOTE


def test_private_reminders_run_after_restart_for_allowlisted_accounts_only(tmp_path, monkeypatch):
    class Clock(datetime):
        instant = datetime(2026, 11, 30, 18, 30, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz or UTC)

    monkeypatch.setattr(actions_module, "datetime", Clock)
    monkeypatch.setattr(reminders_module, "datetime", Clock)
    fake = ReminderClient()
    settings = private_settings(tmp_path, mood_reminders_enabled=True)
    action_ids = {}
    with TestClient(
        create_app_with_mocked_transcription(
            settings, fake, auth_transport=httpx.MockTransport(auth_response)
        )
    ) as client:
        for owner, token in ((A, "A"), (B, "B")):
            headers = bearer(token)
            uploaded = client.post(
                API + "/recordings",
                headers=headers,
                data={"duration_ms": "1800", "session_date": "2026-11-29"},
                files={"file": ("sample.wav", b"fictional", "audio/wav")},
            )
            assert uploaded.status_code == 201
            path = f"{API}/recordings/{uploaded.json()['id']}"
            assert client.post(path + "/transcription", headers=headers).status_code == 200
            insights = client.post(
                path + "/insights", json={"session_date": "2026-11-29"}, headers=headers
            ).json()
            review = review_payload(
                insights, disposition="edited", displayed_text="A fictional summary."
            )
            assert (
                client.put(path + "/insights/review", headers=headers, json=review).status_code
                == 200
            )
            payload = setup_request(insights, ["mood"])
            payload["settings"].update(
                duration_kind="ongoing",
                cadence="daily",
                preferred_check_in_time="20:00",
                preferred_time_zone="Europe/Belgrade",
            )
            response = client.put(
                path + "/action-candidates/C1/review", headers=headers, json=payload
            )
            assert response.status_code == 200, response.text
            action_id = UUID(response.json()["action"]["id"])
            action_ids[owner] = action_id
            assert (
                client.put(
                    f"{API}/actions/{action_id}/reminders", headers=headers, json={"enabled": True}
                ).status_code
                == 200
            )
        assert not fake.reminder_calls

    # B is revoked from the allowlist. Its data still exist, and an allowlisted
    # symlink must not cause them to be processed under a different identity.
    symlink_owner, unused_owner = UUID(int=3), UUID(int=4)
    (tmp_path / str(symlink_owner)).symlink_to(tmp_path / str(B), target_is_directory=True)
    Clock.instant += timedelta(minutes=30)
    settings = private_settings(
        tmp_path, mood_reminders_enabled=True, private_user_ids=[A, symlink_owner, unused_owner]
    )
    with TestClient(
        create_app(settings, fake, auth_transport=httpx.MockTransport(auth_response))
    ) as resumed:
        assert fake.reminder_started.wait(5), (
            "The scheduler did not run without an authenticated request"
        )
        assert (
            resumed.post(
                f"{API}/internal/reminders/mood/{action_ids[A]}/run", headers=bearer()
            ).status_code
            == 404
        )
    assert len(fake.reminder_calls) == 1
    actions = resumed.app.state.accounts.for_owner(A).action_service
    reminder_id = mood_reminder_id(action_ids[A], Clock.instant.date())
    assert actions.load_mood_reminder(action_ids[A], reminder_id).status == "ready"
    assert not list((tmp_path / str(B) / "actions" / "reminders").rglob("*.json"))
    assert not (tmp_path / str(unused_owner)).exists()


def test_failed_private_index_write_does_not_leave_new_audio(tmp_path, monkeypatch):
    from app.services.private_history import PrivateHistory

    def unavailable(self, item):
        raise OSError("fictional storage outage")

    with TestClient(app_for(tmp_path), headers=bearer(), raise_server_exceptions=False) as client:
        first = client.post(API + "/recordings", files={"file": ("a.wav", b"first", "audio/wav")})
        assert first.status_code == 201
        monkeypatch.setattr(PrivateHistory, "save", unavailable)
        failed = client.post(API + "/recordings", files={"file": ("b.wav", b"second", "audio/wav")})
        assert failed.status_code == 503
        assert [p.name for p in tmp_path.rglob("*.wav")] == [first.json()["filename"]]
