import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.schemas.pre_session_insights import GeneratedPreSessionBrief
from app.services import pre_session_insights
from app.services.transcription import OpenAIPreSessionGenerator
from tests.test_actions import activate_candidate, entry_values, generate_candidate
from tests.test_activity_attempts import action
from tests.test_session_insights import FakeOpenAIClient, configured_client, upload_recording
from tests.test_session_insights_review import review_payload


class BriefClient(FakeOpenAIClient):
    def __init__(self):
        super().__init__(record_mood_candidate=True)
        self.calls = []
        self.prompts = []
        self.invalid = False
        self.omit_recap = False
        self.on_generate = None
        original = self.responses.parse

        def parse(**kwargs):
            if kwargs["text_format"] is not GeneratedPreSessionBrief:
                return original(**kwargs)
            assert kwargs["store"] is False
            evidence = json.loads(kwargs["input"][1]["content"])["evidence"]
            self.calls.append(evidence)
            self.prompts.append(kwargs["input"][0]["content"])
            if self.on_generate:
                self.on_generate()
            sections = []
            recap = next((item for item in evidence if item["kind"] == "reviewed_recap"), None)
            if recap and not self.omit_recap:
                sections.append(
                    {
                        "key": "last_session",
                        "text": None,
                        "bullets": recap["text"].splitlines(),
                        "evidence_ids": [recap["id"]],
                    }
                )
            recent = next((item for item in evidence if item["kind"] == "check_in"), None)
            if recent:
                sections.append(
                    {
                        "key": "since_last_session",
                        "text": "Talking to someone felt easier.",
                        "evidence_ids": ["invented"] if self.invalid else [recent["id"]],
                    }
                )
            return SimpleNamespace(output_parsed=GeneratedPreSessionBrief(sections=sections))

        self.responses.parse = parse


def test_standalone_sample_can_be_used_as_previous_session(recordings_dir):
    from tests.test_workspaces import WorkspaceTestClient

    with configured_client(recordings_dir, WorkspaceTestClient()) as client:
        sample = client.post("/demo/transcripts", json={"case": "mood-check-in"})
        assert sample.status_code == 201, sample.text
        recording_id = sample.json()["recording_id"]
        assert (
            client.post(
                f"/recordings/{recording_id}/insights",
                json={"session_date": sample.json()["session_date"]},
            ).status_code
            == 200
        )

        request = {"recording_id": recording_id, "time_zone": "UTC"}
        loaded = client.get("/pre-session-insights", params=request)
        assert loaded.status_code == 200, loaded.text
        assert loaded.json() is None
        generated = client.post("/pre-session-insights", json=request)
        assert generated.status_code == 200, generated.text
        assert client.get("/pre-session-insights", params=request).json() == generated.json()
        missing = request | {"recording_id": str(uuid4())}
        assert client.get("/pre-session-insights", params=missing).status_code == 404


def test_uses_current_review_and_full_interval_and_reuses_saved_brief(recordings_dir, monkeypatch):
    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 29, 20, tzinfo=UTC).astimezone(tz or UTC)

    monkeypatch.setattr(pre_session_insights, "datetime", FrozenClock)
    fake = BriefClient()
    with configured_client(recordings_dir, fake) as client:
        recording = upload_recording(client)
        base = f"/recordings/{recording['id']}"
        assert client.post(base + "/transcription").status_code == 200
        response = client.post(base + "/insights", json={"session_date": "2026-11-11"})
        assert response.status_code == 200
        insights = response.json()
        mood_action = activate_candidate(client, recording, insights)["action"]
        review_url = f"/recordings/{recording['id']}/insights/review"
        recap_points = [
            "You discussed how hard it was to start a conversation after work.",
            "You agreed to try a short walk with someone you trust.",
        ]
        edited = "\n".join(recap_points)
        assert (
            client.put(
                review_url,
                json=review_payload(insights, disposition="edited", displayed_text=edited),
            ).status_code
            == 200
        )

        for day, hour, mood, note in [
            ("10", "21", 9, "Before the previous session."),
            ("11", "18", 8, "Before the previous session on that day."),
            ("11", "21", 0, "It felt easier to talk while walking."),
            ("12", "21", 5, None),
        ]:
            values = entry_values(
                relevant_date=f"2026-11-{day}",
                entry_time=f"2026-11-{day}T{hour}:00:00+01:00",
                mood_value=mood,
                context=note,
            )
            entry_url = f"/actions/{mood_action['id']}/entries/{uuid4()}"
            response = client.post(
                f"{entry_url}/confirm", json={"values": values, "idempotency_key": str(uuid4())}
            )
            assert response.status_code == 200, response.text
        draft_url = f"/actions/{mood_action['id']}/entries/{uuid4()}/draft"
        assert (
            client.put(
                draft_url,
                json={
                    "values": entry_values(
                        relevant_date="2026-11-13",
                        entry_time="2026-11-13T21:00:00+01:00",
                        context="Unconfirmed check-in",
                    )
                },
            ).status_code
            == 200
        )

        payload = {
            "recording_id": recording["id"],
            "session_started_at": "2026-11-11T19:00:00+01:00",
            "time_zone": "Europe/Belgrade",
        }
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(
                lambda _: client.post("/pre-session-insights", json=payload), range(2)
            )
        assert first.status_code == second.status_code == 200, first.text
        assert first.headers["cache-control"] == "no-store"
        assert first.json() == second.json()
        assert len(fake.calls) == 1
        assert "10 minus the stored tension score" in fake.prompts[0]
        assert first.json()["sections"][0] == {
            "key": "last_session",
            "text": edited,
            "bullets": recap_points,
        }
        evidence = fake.calls[0]
        assert "Unconfirmed check-in" not in str(evidence)
        assert "Before the previous session" not in str(evidence)
        assert "It felt easier to talk while walking." in str(evidence)
        aggregate = next(item for item in evidence if item["kind"] == "calculated_mood")
        assert [item["rating"] for item in aggregate["days"]] == [0, 5]
        assert first.json()["has_interval_records"]
        facts = first.json()["facts"]
        assert facts["eligible_days"] == 19 and facts["partial_first_day"]
        assert facts["metrics"] == [
            {
                "metric": "mood",
                "number": 1,
                "rated_days": 2,
                "low": 0,
                "high": 5,
                "ratings": [{"day": "2026-11-11", "value": 0}, {"day": "2026-11-12", "value": 5}],
            }
        ]
        assert facts["actions"][0]["kind"] == "record_mood"
        assert len(facts["actions"][0]["records"]) == 2
        assert mood_action["id"] not in first.text
        service = client.app.state.pre_session_insights_service
        date_only = service._evidence(
            pre_session_insights.PreSessionRequest.model_validate(
                payload | {"session_started_at": None}
            ),
            FrozenClock.now(UTC),
        )
        assert date_only.facts.eligible_days == 18
        assert [item.value for item in date_only.facts.metrics[0].ratings] == [5]
        review_request = {
            **payload,
            "brief_id": first.json()["brief_id"],
            "expected_revision": first.json()["revision"],
            "reviewed_sections": {"carry_forward": ["Bring up the walk."]},
        }
        assert client.put("/pre-session-insights", json=review_request).status_code == 200

        def remove_review():
            assert (
                client.put(
                    review_url,
                    json=review_payload(insights, disposition="removed", displayed_text=None),
                ).status_code
                == 200
            )

        fake.on_generate = remove_review
        fake.invalid = True
        amended_url = f"/actions/{mood_action['id']}/entries/{uuid4()}/confirm"
        assert (
            client.post(
                amended_url,
                json={
                    "values": entry_values(
                        relevant_date="2026-11-14",
                        entry_time="2026-11-14T21:00:00+01:00",
                    ),
                    "idempotency_key": str(uuid4()),
                },
            ).status_code
            == 200
        )
        assert client.get("/pre-session-insights", params=payload).json() is None
        assert client.put("/pre-session-insights", json=review_request).status_code == 409
        assert client.post("/pre-session-insights", json=payload).status_code == 409
        assert len(fake.calls) == 2
        fake.on_generate = None
        rejected = client.post("/pre-session-insights", json=payload)
        assert rejected.status_code == 502
        assert len(fake.calls) == 4
        assert edited not in rejected.text
        fake.invalid = False
        replacement = client.post("/pre-session-insights", json=payload)
        assert replacement.status_code == 200
        assert replacement.json()["reviewed_sections"] == {}
        assert edited not in str(fake.calls[-1])
        assert replacement.json()["sections"] == [
            {
                "key": "last_session",
                "text": "A reviewed recap of your last session isn’t available yet.",
                "bullets": [],
            },
            {
                "key": "since_last_session",
                "text": "Talking to someone felt easier.",
                "bullets": [],
            },
            {
                "key": "mood",
                "text": "There isn’t enough information to summarize mood for this period.",
                "bullets": [],
            },
            {
                "key": "carry_forward",
                "text": "There’s no specific follow-up to carry into this session.",
                "bullets": [],
            },
        ]


def test_retries_with_feedback_if_the_required_recap_is_missing(recordings_dir):
    fake = BriefClient()

    def omit_first_recap():
        fake.omit_recap = len(fake.calls) == 1

    fake.on_generate = omit_first_recap
    with configured_client(recordings_dir, fake) as client:
        recording, insights = generate_candidate(client)
        recap_text = "You discussed a way to make walks easier to start."
        review = client.put(
            f"/recordings/{recording['id']}/insights/review",
            json=review_payload(insights, disposition="edited", displayed_text=recap_text),
        )
        assert review.status_code == 200

        payload = {"recording_id": recording["id"], "time_zone": "UTC"}
        response = client.post("/pre-session-insights", json=payload)
        assert response.status_code == 200, response.text
        assert response.json()["sections"][0]["bullets"] == [recap_text]
        assert fake.calls[0] == fake.calls[1]
        assert "Include last_session when reviewed recap evidence is supplied." in fake.prompts[1]
        assert recap_text not in fake.prompts[1]
        assert client.post("/pre-session-insights", json=payload).json() == response.json()
        assert len(fake.calls) == 2


def test_activity_occurrence_date_and_legacy_reporting(recordings_dir):
    fake = BriefClient()
    with configured_client(recordings_dir, fake) as client:
        active = action()
        actions = client.app.state.action_service
        actions._atomic_write(actions._action_path(active.id), active.model_dump(mode="json"))
        selection = {"origin": "own_idea", "label": "Walk after work"}
        payload = {
            "selection": selection,
            "status": "confirmed",
            "outcome": "completed",
            "action_revision": 1,
            "expected_revision": 0,
        }
        activity_url = f"/actions/{active.id}/activity-attempts"
        legacy = client.put(f"{activity_url}/{uuid4()}", json=payload)
        outside = client.put(
            f"{activity_url}/{uuid4()}", json={**payload, "relevant_date": "2000-01-01"}
        )
        current_day = datetime.now(UTC).date().isoformat()
        dated_url = f"{activity_url}/{uuid4()}"
        dated = client.put(dated_url, json={**payload, "relevant_date": current_day})
        assert legacy.status_code == outside.status_code == dated.status_code == 200
        amended = client.put(
            dated_url,
            json={**payload, "expected_revision": 1, "how_it_went": "We talked more easily."},
        )
        assert amended.status_code == 200
        assert amended.json()["relevant_date"] == current_day
        result = client.post("/pre-session-insights", json={"time_zone": "UTC"})
        assert result.status_code == 200, result.text
        attempts = [item for item in fake.calls[0] if item["kind"] == "activity"]
        assert len(attempts) == 2
        assert {item["reported_only"] for item in attempts} == {True, False}
        assert all(item["id"].startswith("E") for item in attempts)
        assert (
            next(item for item in attempts if not item["reported_only"])["how_it_went"]
            == "We talked more easily."
        )


def test_empty_history_and_invalid_time_zone(client):
    response = client.post("/pre-session-insights", json={"time_zone": "UTC"})
    assert response.status_code == 200
    assert response.json()["sections"] == [
        {"key": "last_session", "text": "There’s no previous session to recap yet.", "bullets": []},
        {
            "key": "since_last_session",
            "text": "There are no recorded updates for this period yet.",
            "bullets": [],
        },
        {
            "key": "mood",
            "text": "There isn’t enough information to summarize mood for this period.",
            "bullets": [],
        },
        {
            "key": "carry_forward",
            "text": "There’s no specific follow-up to carry into this session.",
            "bullets": [],
        },
    ]
    assert response.json()["has_interval_records"] is False
    assert client.post("/pre-session-insights", json={"time_zone": "../bad"}).status_code == 422


def test_pre_session_review_persists_edits_and_rejects_stale_revisions(recordings_dir):
    fake = BriefClient()
    path = "/pre-session-insights"
    params = {"time_zone": "UTC"}
    with configured_client(recordings_dir, fake) as client:
        assert client.get(path, params=params).json() is None
        original = client.post(path, json=params).json()
        review = {
            **params,
            "brief_id": original["brief_id"],
            "expected_revision": original["revision"],
            "reviewed_sections": {"last_session": [], "carry_forward": ["  Discuss sleep.  "]},
        }
        saved = client.put(path, json=review)
        assert saved.status_code == 200, saved.text
        assert saved.headers["cache-control"] == "no-store"
        updated = saved.json()
        assert updated["sections"] == original["sections"]
        assert updated["reviewed_sections"] == {
            "last_session": [],
            "carry_forward": ["Discuss sleep."],
        }
        assert updated["revision"] == original["revision"] + 1
        assert client.put(path, json=review).json() == updated
        assert client.put(path, json=review | {"reviewed_sections": {}}).status_code == 409
        assert (
            client.put(path, json=review | {"reviewed_sections": {"mood": ["  "]}}).status_code
            == 422
        )

    with configured_client(recordings_dir, fake) as client:
        cached = client.get(path, params=params)
        assert cached.headers["cache-control"] == "no-store"
        assert cached.json() == updated
        assert client.post(path, json=params).json() == updated
    assert fake.calls == []


def test_existing_cache_retains_review_revision_on_report_upgrade(recordings_dir):
    fake = BriefClient()
    with configured_client(recordings_dir, fake) as client:
        service = client.app.state.pre_session_insights_service
        request = pre_session_insights.PreSessionRequest(time_zone="UTC")
        period = service._evidence(request, datetime.now(UTC)).period
        legacy_binding = [
            service.generator.model,
            service.legacy_prompt,
            None,
            period["period_start"],
            [],
        ]
        legacy_key = sha256(
            json.dumps(legacy_binding, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        _, cache = service._cache_target(None)
        service.actions._atomic_write(
            cache,
            {
                "fingerprint": legacy_key,
                "brief": {"sections": []},
                "revision": 4,
                "reviewed_sections": {"carry_forward": ["Discuss the fictional schedule."]},
            },
        )

        response = client.get("/pre-session-insights", params={"time_zone": "UTC"})
        assert response.status_code == 200
        brief = response.json()
        assert brief["brief_id"] != legacy_key
        assert brief["revision"] == 4
        assert brief["reviewed_sections"] == {"carry_forward": ["Discuss the fictional schedule."]}
        assert json.loads(cache.read_bytes())["fingerprint"] == brief["brief_id"]
        assert brief["facts"]["eligible_days"] == 14
        assert not fake.calls


def save_brief_from_previous_prompt(client):
    """Store a brief with patient edits, exactly as the version before v3 saved it."""
    service = client.app.state.pre_session_insights_service
    request = pre_session_insights.PreSessionRequest(time_zone="UTC")
    interval = service._evidence(request, datetime.now(UTC))
    facts = interval.facts.model_dump(mode="json", exclude={"eligible_days"})
    v2_prompt = (Path(pre_session_insights.__file__).parents[1] / "prompts").joinpath(
        "pre_session_insights_v2.txt"
    )
    binding = [
        service.generator.model,
        v2_prompt.read_text(encoding="utf-8"),
        interval.period["session_date"],
        interval.period["period_start"],
        interval.evidence,
        facts,
    ]
    _, cache = service._cache_target(None)
    service.actions._atomic_write(
        cache,
        {
            "fingerprint": sha256(
                json.dumps(binding, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest(),
            "brief": {"sections": []},
            "revision": 4,
            "reviewed_sections": {"carry_forward": ["Discuss the fictional schedule."]},
        },
    )


@pytest.mark.parametrize(
    "note",
    [{}, {"how_it_went": "I thought about hurting myself."}, {"feelings_after": "I felt unsafe."}],
    ids=["no-notes", "how-it-went", "feelings-after"],
)
def test_saved_brief_is_rewritten_only_if_it_has_notes_that_were_not_safety_checked(
    recordings_dir, note
):
    fake = BriefClient()
    with configured_client(recordings_dir, fake) as client:
        active = action()
        actions = client.app.state.action_service
        actions._atomic_write(actions._action_path(active.id), active.model_dump(mode="json"))
        saved = client.put(
            f"/actions/{active.id}/activity-attempts/{uuid4()}",
            json={
                "selection": {"origin": "own_idea", "label": "Walk after work"},
                "status": "confirmed",
                "outcome": "completed",
                "action_revision": 1,
                "expected_revision": 0,
                "relevant_date": datetime.now(UTC).date().isoformat(),
                **note,
            },
        )
        assert saved.status_code == 200, saved.text
        save_brief_from_previous_prompt(client)

        kept = client.get("/pre-session-insights", params={"time_zone": "UTC"}).json()
        if note:
            assert kept is None
        else:
            assert kept["revision"] == 4
            assert kept["reviewed_sections"] == {
                "carry_forward": ["Discuss the fictional schedule."]
            }


def test_provider_evidence_aliases_round_trip_and_unknown_stays_invalid():
    original = "mood:long-record-id"
    supplied = {
        "evidence": [
            {"id": original, "kind": "check_in", "context": original},
            {
                "id": "calculated:overall",
                "kind": "calculated_mood",
                "days": [{"evidence_id": original}],
            },
        ]
    }

    def parse(**kwargs):
        items = json.loads(kwargs["input"][1]["content"])["evidence"]
        assert items[0]["id"] == "E1"
        assert items[0]["context"] == original
        assert items[1]["days"][0]["evidence_id"] == "E1"
        return SimpleNamespace(
            output_parsed=GeneratedPreSessionBrief(
                sections=[
                    {"key": "mood", "text": "A reported change.", "evidence_ids": ["E1", "E999"]}
                ]
            )
        )

    client = SimpleNamespace(responses=SimpleNamespace(parse=parse))
    generator = OpenAIPreSessionGenerator("fictional", "test-model", "none", client)
    result = generator.generate(None, "Test", supplied)
    assert result.sections[0].evidence_ids == [original, "invalid-provider-label:E999"]
    assert supplied["evidence"][0]["id"] == original


def test_scale_prompt_refresh_preserves_patient_edits_in_previous_v5_brief(recordings_dir):
    fake = BriefClient()
    with configured_client(recordings_dir, fake) as client:
        service = client.app.state.pre_session_insights_service
        request = pre_session_insights.PreSessionRequest(time_zone="UTC")
        interval = service._evidence(request, datetime.now(UTC))
        _, cache = service._cache_target(None)
        previous = service._fingerprint(interval, service.previous_scale_prompt)
        service.actions._atomic_write(
            cache,
            {
                "fingerprint": previous,
                "brief": {"sections": []},
                "revision": 4,
                "reviewed_sections": {"carry_forward": ["Discuss the fictional schedule."]},
            },
        )
        kept = client.get("/pre-session-insights", params={"time_zone": "UTC"}).json()
        assert kept["brief_id"] != previous
        assert kept["revision"] == 4
        assert kept["reviewed_sections"] == {"carry_forward": ["Discuss the fictional schedule."]}
        assert not fake.calls
