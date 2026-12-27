import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest

from app.schemas.mood_preparation import (
    GeneratedMoodOpening,
    MoodOpening,
    MoodQuestion,
    MoodReason,
)
from app.services import actions as actions_module
from app.services.mood_preparation import SUPPORT_MESSAGES
from tests.test_actions import generate_candidate
from tests.test_mood_setup import setup_request
from tests.test_session_insights import FakeOpenAIClient, configured_client
from tests.test_session_insights_review import review_payload


class Clock(datetime):
    instant = datetime(2026, 11, 29, 22, 30, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz or UTC)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    Clock.instant = datetime(2026, 11, 29, 22, 30, tzinfo=UTC)
    monkeypatch.setattr(actions_module, "datetime", Clock)


def named_reason(context, source_id=None):
    """The first approved line that could say why, the way a model names it. Or none."""
    if context["brief_source_ids"]:
        return None
    for source in context["sources"]:
        text = source["data"].get("text") or source["data"].get("agreed_words")
        if (
            text
            and source["id"] in context["reason_source_ids"]
            and source_id in (None, source["id"])
        ):
            return MoodReason(source_id=source["id"], quote=text)
    return None


class MoodClient(FakeOpenAIClient):
    def __init__(self):
        super().__init__(record_mood_candidate=True)
        self.opening_calls = []
        self.contexts = []
        self.opening = None
        self.support = None
        self.failure = False
        self.started = Event()
        self.release = None
        original = self.responses.parse

        def parse(**kwargs):
            if kwargs["text_format"] is not GeneratedMoodOpening:
                return original(**kwargs)
            self.opening_calls.append(kwargs)
            context = json.loads(kwargs["input"][1]["content"])
            self.contexts.append(context)
            self.started.set()
            if self.release:
                assert self.release.wait(5)
            if self.failure:
                raise RuntimeError("SECRET_PROVIDER_ERROR_AND_KEY")
            opening = self.opening or MoodOpening(
                introduction="Take a moment to reflect on {{date:"
                + context["check_in_date"]
                + "}}.",
                reflection_prompt=None,
                source_ids=context["required_brief_source_ids"],
                questions=[
                    MoodQuestion(target=target, text="How did this feel?", source_ids=[])
                    for target in context["question_targets"]
                ],
            )
            generated = GeneratedMoodOpening(**opening.model_dump(), support=self.support)
            if not context["question_targets"] and (reason := named_reason(context)):
                # An adaptive opening starts from a reason when nothing newer leads it.
                generated.reason = reason
                generated.source_ids = list(
                    {**dict.fromkeys(generated.source_ids), reason.source_id: None}
                )
            return SimpleNamespace(output_parsed=generated, _request_id="mood-request-id")

        self.responses.parse = parse


def setup(client, zone=None):
    recording, _ = generate_candidate(client)
    insights = client.post(
        f"/recordings/{recording['id']}/insights", json={"session_date": "2026-11-28"}
    ).json()
    payload = setup_request(insights, ["mood", "energy"])
    if zone:
        payload["settings"].update(
            duration_kind="ongoing",
            cadence="daily",
            preferred_check_in_time="20:00",
            preferred_time_zone=zone,
        )
    result = client.put(f"/recordings/{recording['id']}/action-candidates/C1/review", json=payload)
    assert result.status_code == 200
    action = result.json()["action"]
    return action, recording, insights


def open_today(client, action_id, zone="Europe/Belgrade"):
    response = client.post(f"/actions/{action_id}/entries/today", json={"time_zone": zone})
    assert response.status_code == 200, response.text
    return response.json()


def test_daily_entry_is_reserved_reused_and_restored_after_restart(recordings_dir):
    fake = MoodClient()
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        with ThreadPoolExecutor(max_workers=4) as pool:
            entries = list(pool.map(lambda _: open_today(client, action["id"]), range(4)))
        assert len({entry["id"] for entry in entries}) == 1
        entry = entries[0]
        assert entry["values"]["mood_value"] is None
        assert entry["values"]["relevant_date"] == "2026-11-29"
        assert not fake.opening_calls
        prepared = client.post(f"/actions/{action['id']}/entries/{entry['id']}/prepare").json()
        assert prepared["ai_preparation"]["status"] == "ready"
    with configured_client(recordings_dir, fake) as client:
        assert open_today(client, action["id"]) == prepared
        assert (
            client.post(f"/actions/{action['id']}/entries/{entry['id']}/prepare").json() == prepared
        )
    assert len(fake.opening_calls) == 1
    assert "10 minus the stored tension score" in fake.opening_calls[0]["input"][0]["content"]
    assert fake.opening_calls[0]["store"] is False
    assert fake.opening_calls[0]["timeout"] == 25.0


def test_day_rollover_and_action_timezone_take_precedence(recordings_dir):
    with configured_client(recordings_dir, MoodClient()) as client:
        action, _, _ = setup(client, "Asia/Tokyo")
        entry = open_today(client, action["id"], "America/Los_Angeles")
        assert entry["values"]["relevant_date"] == "2026-11-30"
        assert entry["check_in_time_zone"] == "Asia/Tokyo"
        Clock.instant += timedelta(days=1)
        following = open_today(client, action["id"])
        assert following["id"] != entry["id"]
        assert len(client.get(f"/actions/{action['id']}/entries").json()["entries"]) == 2
        assert (
            client.post(
                f"/actions/{action['id']}/entries/today", json={"time_zone": "invalid/zone"}
            ).status_code
            == 422
        )


def test_generation_preserves_answers_and_confirmation_without_revision_conflict(recordings_dir):
    fake = MoodClient()
    fake.release = Event()
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        entry = open_today(client, action["id"])
        path = f"/actions/{action['id']}/entries/{entry['id']}"
        with ThreadPoolExecutor() as pool:
            future = pool.submit(client.post, f"{path}/prepare")
            assert fake.started.wait(5)
            duplicate = client.post(f"{path}/prepare").json()
            assert duplicate["ai_preparation"]["status"] == "pending"
            values = entry["values"] | {
                "mood_value": 0,
                "scale_id": action["settings"]["configuration"]["scale"]["id"],
            }
            confirmed = client.post(
                f"{path}/confirm",
                json={"values": values, "expected_revision": 1, "idempotency_key": "confirmed"},
            )
            assert confirmed.status_code == 200
            fake.release.set()
            prepared = future.result().json()
        assert len(fake.opening_calls) == 1
        assert prepared["values"]["mood_value"] == 0
        assert prepared["status"] == "confirmed"
        assert prepared["revision"] == confirmed.json()["revision"]
        assert open_today(client, action["id"])["id"] == entry["id"]
        changed = values | {"context": "A new note"}
        amended = client.patch(
            path, json={"values": changed, "expected_revision": prepared["revision"]}
        ).json()
        assert amended["ai_preparation"] == prepared["ai_preparation"]


@pytest.mark.parametrize("invalid", ["references", "date", "relative", "provider"])
def test_failure_is_safe_persisted_and_does_not_retry_on_reopen(recordings_dir, caplog, invalid):
    fake = MoodClient()
    fake.failure = invalid == "provider"
    fake.opening = MoodOpening(
        introduction={
            "date": "Reflect on {{date:1900-01-01}}.",
            "relative": "You went walking last week.",
        }.get(invalid, "A brief invitation."),
        reflection_prompt=None,
        source_ids=["nonexistent"] if invalid == "references" else [],
    )
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        entry = open_today(client, action["id"])
        path = f"/actions/{action['id']}/entries/{entry['id']}"
        prepared = client.post(f"{path}/prepare")
        assert prepared.status_code == 200
        assert prepared.json()["ai_preparation"]["status"] == "unavailable"
        assert client.post(f"{path}/prepare").json() == prepared.json()
        assert "SECRET_PROVIDER" not in prepared.text + caplog.text
        saved = client.put(
            f"{path}/draft",
            json={"values": entry["values"] | {"context": "still usable"}, "expected_revision": 1},
        )
        assert saved.status_code == 200
        assert saved.json()["ai_preparation"]["status"] == "unavailable"
    assert len(fake.opening_calls) == (1 if invalid == "provider" else 2)


def test_context_respects_review_edits_and_removed_items(recordings_dir):
    fake = MoodClient()
    with configured_client(recordings_dir, fake) as client:
        action, recording, insights = setup(client)
        review_path = f"/recordings/{recording['id']}/insights/review"
        assert (
            client.put(
                review_path,
                json=review_payload(
                    insights, disposition="edited", displayed_text="A CLIENT EDITED PURPOSE"
                ),
            ).status_code
            == 200
        )
        entry = open_today(client, action["id"])
        path = f"/actions/{action['id']}/entries/{entry['id']}/prepare"
        prepared = client.post(path).json()
        sources = fake.contexts[0]["sources"]
        reviewed = [source for source in sources if source["kind"] == "reviewed_insight"]
        assert reviewed[0]["data"]["text"] == "A CLIENT EDITED PURPOSE"
        assert reviewed[0]["data"]["provenance"] == "client_edited"
        assert reviewed[0]["date"] == "2026-11-28"
        client.put(
            review_path, json=review_payload(insights, disposition="removed", displayed_text=None)
        )
        assert client.post(path).json() == prepared
        Clock.instant += timedelta(days=1)
        next_entry = open_today(client, action["id"])
        client.post(f"/actions/{action['id']}/entries/{next_entry['id']}/prepare")
        assert not any(
            source["kind"] == "reviewed_insight" for source in fake.contexts[-1]["sources"]
        )
        assert "A CLIENT EDITED PURPOSE" not in json.dumps(fake.contexts[-1]["sources"])


def test_late_generation_cannot_resurrect_deleted_entry(recordings_dir):
    fake = MoodClient()
    fake.release = Event()
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        entry = open_today(client, action["id"])
        path = f"/actions/{action['id']}/entries/{entry['id']}"
        with ThreadPoolExecutor() as pool:
            future = pool.submit(client.post, f"{path}/prepare")
            assert fake.started.wait(5)
            assert client.delete(path).status_code == 204
            fake.release.set()
            assert future.result().status_code == 404
        assert client.get(f"/actions/{action['id']}/entries").json()["entries"] == []


def test_abandoned_generation_recovers_and_old_result_cannot_overwrite_winner(recordings_dir):
    with configured_client(recordings_dir, MoodClient()) as client:
        action, _, _ = setup(client)
        entry = open_today(client, action["id"])
        service = client.app.state.action_service
        action_id, entry_id = UUID(action["id"]), UUID(entry["id"])
        first, claimed = service.claim_preparation(action_id, entry_id, "fake-model")
        assert claimed
        Clock.instant += timedelta(seconds=91)
        second, claimed = service.claim_preparation(action_id, entry_id, "fake-model")
        assert claimed
        assert first.ai_preparation.generation_id != second.ai_preparation.generation_id
        assert service.finish_preparation(action_id, entry_id, first.ai_preparation) == second


def test_existing_today_draft_is_adopted_and_backdating_does_not_complete_today(recordings_dir):
    with configured_client(recordings_dir, MoodClient()) as client:
        action, _, _ = setup(client)
        entry = open_today(client, action["id"])
        path = f"/actions/{action['id']}/entries/{entry['id']}"
        yesterday = entry["values"] | {
            "relevant_date": "2026-11-28",
            "day_key": "2026-11-28",
            "entry_time": "2026-11-28T20:00:00+01:00",
        }
        assert (
            client.put(
                f"{path}/draft", json={"values": yesterday, "expected_revision": 1}
            ).status_code
            == 200
        )
        today = open_today(client, action["id"])
        assert today["id"] != entry["id"]
        assert open_today(client, action["id"])["id"] == today["id"]
        assert client.delete(f"/actions/{action['id']}").status_code == 204
        assert client.post(f"{path}/prepare").status_code == 404
        assert not (recordings_dir / "actions" / "entries" / action["id"]).exists()


def test_latest_reviewed_session_wins_even_when_action_keeps_original_recording(recordings_dir):
    fake = MoodClient()
    with configured_client(recordings_dir, fake) as client:
        action, original, insights = setup(client)
        old_path = f"/recordings/{original['id']}/insights/review"
        client.put(
            old_path,
            json=review_payload(
                insights, disposition="edited", displayed_text="OLD SESSION PURPOSE"
            ),
        )
        later, _ = generate_candidate(client)
        newer = client.post(
            f"/recordings/{later['id']}/insights", json={"session_date": "2026-11-29"}
        ).json()
        client.put(
            f"/recordings/{later['id']}/insights/review",
            json=review_payload(newer, disposition="edited", displayed_text="NEW SESSION PURPOSE"),
        )
        linked = client.put(
            f"/recordings/{later['id']}/action-candidates/C1/review",
            json=setup_request(newer, ["mood", "energy"]),
        )
        assert linked.json()["disposition"] == "linked_existing"
        assert linked.json()["action"]["recording_id"] == original["id"]
        # Editing the old review later must not make it the latest session.
        client.put(
            old_path,
            json=review_payload(
                insights, disposition="edited", displayed_text="EDITED OLD PURPOSE"
            ),
        )
        entry = open_today(client, action["id"])
        client.post(f"/actions/{action['id']}/entries/{entry['id']}/prepare")
        sources = json.dumps(fake.contexts[-1]["sources"])
        assert "NEW SESSION PURPOSE" in sources
        assert "EDITED OLD PURPOSE" not in sources


def test_context_uses_confirmed_outcomes_and_excludes_drafts_and_older_entries(recordings_dir):
    from datetime import date

    from app.schemas.activity_attempts import ActivitySelection, SaveActivityAttemptRequest
    from tests.test_activity_attempts import action as activity_action

    fake = MoodClient()
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        actions = client.app.state.action_service
        active = activity_action()
        actions._atomic_write(actions._action_path(active.id), active.model_dump(mode="json"))
        activities = client.app.state.activity_attempt_service
        for status, outcome, label in [
            ("draft", None, "DRAFT ACTIVITY"),
            ("confirmed", "skipped", "SKIPPED ACTIVITY"),
            ("confirmed", "partly_completed", "PARTIAL ACTIVITY"),
        ]:
            activities.save_attempt(
                active.id,
                uuid4(),
                SaveActivityAttemptRequest(
                    action_revision=1,
                    expected_revision=0,
                    status=status,
                    selection=ActivitySelection(origin="own_idea", label=label),
                    outcome=outcome,
                ),
            )
        # Inspect sources with a wide enough day window for the actual attempt timestamps.
        entry = open_today(client, action["id"])
        current = actions.load_entry(UUID(action["id"]), UUID(entry["id"]))
        service = client.app.state.mood_preparation_service
        # Same-day boundaries are tested separately; this makes the test independent of host date.
        zone = ZoneInfo(current.check_in_time_zone or "UTC")
        attempt_date = datetime.now(zone).date()
        current = current.model_copy(
            update={
                "values": current.values.model_copy(
                    update={"relevant_date": max(date(2026, 11, 29), attempt_date)}
                )
            }
        )
        context, _ = service.context(actions.load_action(UUID(action["id"])), current)
        sources = json.dumps(context["sources"])
        assert "DRAFT ACTIVITY" not in sources
        assert "SKIPPED ACTIVITY" in sources and '"outcome": "skipped"' in sources
        assert "PARTIAL ACTIVITY" in sources and '"outcome": "partly_completed"' in sources


def questions_for(targets, *, source_ids=None):
    return [
        MoodQuestion(target=target, text=f"A question about {target}?", source_ids=source_ids or [])
        for target in targets
    ]


def test_contextual_questions_match_enabled_measurements_and_survive_answer_changes(recordings_dir):
    fake = MoodClient()
    with configured_client(recordings_dir, fake) as client:
        recording, _ = generate_candidate(client)
        insights = client.post(
            f"/recordings/{recording['id']}/insights", json={"session_date": "2026-11-28"}
        ).json()
        payload = setup_request(insights, ["mood", "energy", "sleep_quality", "motivation"])
        action = client.put(
            f"/recordings/{recording['id']}/action-candidates/C1/review", json=payload
        ).json()["action"]
        review = client.put(
            f"/recordings/{recording['id']}/insights/review",
            json=review_payload(
                insights, disposition="edited", displayed_text="Energy and sleep were discussed."
            ),
        ).json()
        source_id = f"insight:{recording['id']}:{review['sections'][0]['items'][0]['item_id']}"
        targets = [
            "mood",
            "energy",
            "sleep_quality",
            "motivation",
            "feelings",
            "intensity",
            "context",
            "thoughts",
            "actions_taken",
        ]
        fake.opening = MoodOpening(
            introduction="A short welcome.",
            reflection_prompt=None,
            source_ids=[],
            questions=questions_for(targets, source_ids=[source_id]),
        )
        entry = open_today(client, action["id"])
        path = f"/actions/{action['id']}/entries/{entry['id']}"
        prepared = client.post(f"{path}/prepare").json()
        assert prepared["ai_preparation"]["status"] == "ready"
        assert prepared["ai_preparation"]["prompt_version"] == "v2"
        opening = prepared["ai_preparation"]["opening"]
        assert {question["target"] for question in opening["questions"]} == set(targets)
        assert source_id in {source["id"] for source in prepared["ai_preparation"]["sources"]}
        assert fake.contexts[0]["question_targets"] == targets
        assert "10 minus the stored tension score" in fake.opening_calls[0]["input"][0]["content"]
        assert fake.opening_calls[0]["max_output_tokens"] == 2200
        saved = client.put(
            f"{path}/draft",
            json={
                "values": entry["values"] | {"energy_value": 0},
                "expected_revision": entry["revision"],
            },
        ).json()
        assert saved["ai_preparation"]["opening"] == opening
        assert open_today(client, action["id"])["ai_preparation"]["opening"] == opening
        assert client.post(f"{path}/prepare").json()["ai_preparation"]["opening"] == opening
        assert len(fake.opening_calls) == 1


@pytest.mark.parametrize(
    "invalid", ["disabled_measurement", "missing", "duplicate", "evidence", "date"]
)
def test_invalid_followup_questions_are_never_saved_as_ready(recordings_dir, invalid):
    fake = MoodClient()
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        targets = [
            "mood",
            "energy",
            "feelings",
            "intensity",
            "context",
            "thoughts",
            "actions_taken",
        ]
        questions = questions_for(targets)
        if invalid == "disabled_measurement":
            questions.append(
                MoodQuestion(target="sleep_quality", text="How was your sleep?", source_ids=[])
            )
        elif invalid == "missing":
            questions.pop()
        elif invalid == "duplicate":
            questions.append(questions[0])
        elif invalid == "evidence":
            questions[1] = MoodQuestion(
                target="energy", text="How was your energy?", source_ids=["missing"]
            )
        else:
            questions[1] = MoodQuestion(
                target="energy", text="How was your energy last week?", source_ids=[]
            )
        fake.opening = MoodOpening(
            introduction="Welcome.", reflection_prompt=None, source_ids=[], questions=questions
        )
        entry = open_today(client, action["id"])
        result = client.post(f"/actions/{action['id']}/entries/{entry['id']}/prepare").json()
        assert result["ai_preparation"]["status"] == "unavailable"
        assert result["ai_preparation"]["opening"] is None


@pytest.mark.parametrize("fails", [False, True])
def test_legacy_preparation_gains_questions_without_rewriting_saved_opening(recordings_dir, fails):
    fake = MoodClient()
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        entry = open_today(client, action["id"])
        path = f"/actions/{action['id']}/entries/{entry['id']}"
        ready = client.post(f"{path}/prepare").json()
        file = recordings_dir / "actions" / "entries" / action["id"] / f"{entry['id']}.json"
        legacy = json.loads(file.read_text())
        legacy["ai_preparation"]["prompt_version"] = "v1"
        del legacy["ai_preparation"]["opening"]["questions"]
        file.write_text(json.dumps(legacy))
        before = dict(legacy["ai_preparation"]["opening"])
        fake.failure = fails
        extended = client.post(f"{path}/prepare").json()
        assert extended["ai_preparation"]["status"] == "ready"
        assert extended["ai_preparation"]["prompt_version"] == "v2"
        after = dict(extended["ai_preparation"]["opening"])
        questions = after.pop("questions")
        assert after == before
        assert bool(questions) is not fails
        assert extended["ai_preparation"]["generated_at"] == ready["ai_preparation"]["generated_at"]
        assert extended["values"] == ready["values"]
        assert extended["revision"] == ready["revision"]
        assert client.post(f"{path}/prepare").json() == extended
        assert len(fake.opening_calls) == 2


def test_abandoned_legacy_question_extension_preserves_original_opening(recordings_dir):
    fake = MoodClient()
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        entry = open_today(client, action["id"])
        path = f"/actions/{action['id']}/entries/{entry['id']}"
        ready = client.post(f"{path}/prepare").json()
        file = recordings_dir / "actions" / "entries" / action["id"] / f"{entry['id']}.json"
        legacy = json.loads(file.read_text())
        legacy["ai_preparation"]["prompt_version"] = "v1"
        del legacy["ai_preparation"]["opening"]["questions"]
        file.write_text(json.dumps(legacy))
        actions = client.app.state.action_service
        action_id, entry_id = UUID(action["id"]), UUID(entry["id"])
        pending, claimed = actions.claim_preparation(action_id, entry_id, "fake-model")
        assert (
            claimed
            and pending.ai_preparation.opening.introduction
            == ready["ai_preparation"]["opening"]["introduction"]
        )
        Clock.instant += timedelta(seconds=91)
        restored = client.post(f"{path}/prepare").json()
        assert (
            restored["ai_preparation"]["opening"]["introduction"]
            == ready["ai_preparation"]["opening"]["introduction"]
        )
        assert restored["ai_preparation"]["opening"]["questions"]
        assert restored["revision"] == ready["revision"]


def test_explicit_retry_recovers_failed_preparation_and_never_rewrites_ready_content(
    recordings_dir,
):
    fake = MoodClient()
    fake.failure = True
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        entry = open_today(client, action["id"])
        path = f"/actions/{action['id']}/entries/{entry['id']}/prepare"
        failed = client.post(path).json()
        assert failed["ai_preparation"]["status"] == "unavailable"
        assert failed["ai_preparation"]["failure_reason"] == "provider_error"
        assert client.post(path).json() == failed
        assert len(fake.opening_calls) == 1
        fake.failure = False
        recovered = client.post(path, json={"retry": True}).json()
        assert recovered["ai_preparation"]["status"] == "ready"
        assert recovered["ai_preparation"]["failure_reason"] is None
        assert recovered["ai_preparation"]["opening"]["questions"]
        assert recovered["values"] == entry["values"]
        assert recovered["revision"] == entry["revision"]
        assert len(fake.opening_calls) == 2
        assert client.post(path, json={"retry": True}).json() == recovered
        assert len(fake.opening_calls) == 2


def test_concurrent_failure_retries_share_one_generation(recordings_dir):
    fake = MoodClient()
    fake.failure = True
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        entry = open_today(client, action["id"])
        path = f"/actions/{action['id']}/entries/{entry['id']}/prepare"
        assert client.post(path).json()["ai_preparation"]["status"] == "unavailable"
        fake.failure = False
        fake.release = Event()
        fake.started.clear()
        with ThreadPoolExecutor() as pool:
            first = pool.submit(client.post, path, json={"retry": True})
            assert fake.started.wait(5)
            second = client.post(path, json={"retry": True}).json()
            assert second["ai_preparation"]["status"] == "pending"
            fake.release.set()
            assert first.result().json()["ai_preparation"]["status"] == "ready"
        assert len(fake.opening_calls) == 2


@pytest.mark.parametrize("reason", ["timeout", "not_configured"])
def test_safe_failure_reasons_distinguish_timeout_and_missing_configuration(recordings_dir, reason):
    fake = MoodClient()
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        entry = open_today(client, action["id"])
        generator = client.app.state.mood_preparation_service.generator
        if reason == "not_configured":
            generator.client = None
            generator.api_key = None
        else:

            def timeout(**kwargs):
                raise TimeoutError("SECRET_PROVIDER_ERROR_AND_KEY")

            generator.client.responses.parse = timeout
        response = client.post(f"/actions/{action['id']}/entries/{entry['id']}/prepare")
        assert response.json()["ai_preparation"]["failure_reason"] == reason
        assert "SECRET_PROVIDER" not in response.text


def test_relative_calendar_words_are_saved_as_stable_dates_without_a_second_call(recordings_dir):
    fake = MoodClient()
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        entry = open_today(client, action["id"])
        fake.opening = MoodOpening(
            introduction="Today is a chance to reflect on yesterday.",
            reflection_prompt="What might help tomorrow?",
            source_ids=[],
            questions=questions_for(
                ["mood", "energy", "feelings", "intensity", "context", "thoughts", "actions_taken"]
            ),
        )
        fake.opening.questions[1].text = "How was your energy today?"
        path = f"/actions/{action['id']}/entries/{entry['id']}"
        prepared = client.post(f"{path}/prepare").json()
        preparation = prepared["ai_preparation"]
        anchor = datetime.fromisoformat(fake.contexts[0]["current_local_date"])
        today = anchor.date().isoformat()
        yesterday = (anchor - timedelta(days=1)).date().isoformat()
        tomorrow = (anchor + timedelta(days=1)).date().isoformat()
        assert preparation["status"] == "ready"
        assert (
            preparation["opening"]["introduction"]
            == "{{Date:" + today + "}} is a chance to reflect on {{date:" + yesterday + "}}."
        )
        assert (
            preparation["opening"]["reflection_prompt"]
            == "What might help {{date:" + tomorrow + "}}?"
        )
        assert (
            preparation["opening"]["questions"][1]["text"]
            == "How was your energy {{date:" + today + "}}?"
        )
        assert client.post(f"{path}/prepare").json() == prepared
        assert prepared["values"] == entry["values"]
        assert prepared["revision"] == entry["revision"]
        assert len(fake.opening_calls) == 1


def test_validation_failure_is_corrected_once_and_diagnostics_survive_success(recordings_dir):
    fake = MoodClient()
    original = fake.responses.parse

    def parse(**kwargs):
        result = original(**kwargs)
        if kwargs["text_format"] is GeneratedMoodOpening and len(fake.opening_calls) == 1:
            result.output_parsed.questions[1].source_ids = ["unknown"]
        return result

    fake.responses.parse = parse
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        entry = open_today(client, action["id"])
        path = f"/actions/{action['id']}/entries/{entry['id']}"
        prepared = client.post(f"{path}/prepare").json()
        preparation = prepared["ai_preparation"]
        assert preparation["status"] == "ready"
        assert preparation["failure_reason"] is None
        assert preparation["last_failure_reason"] == "invalid_response"
        assert preparation["last_validation_reason"] == "invalid_question_evidence"
        assert preparation["provider_attempts"] == 2
        assert fake.contexts[1]["validation_feedback"] == "invalid_question_evidence"
        assert prepared["values"] == entry["values"]
        assert prepared["revision"] == entry["revision"]
        assert client.post(f"{path}/prepare", json={"retry": True}).json() == prepared
        assert len(fake.opening_calls) == 2


@pytest.mark.parametrize("support", ["self_harm", "urgent_self_harm", "medication_change"])
@pytest.mark.parametrize("adaptive", [True, False])
def test_opening_after_a_disclosure_uses_the_fixed_support_message(
    recordings_dir, support, adaptive
):
    fake = MoodClient()
    fake.support = support
    # The model's own wording, citations and questions are not used, even if they are invalid.
    fake.opening = MoodOpening(
        introduction="You will be fine. Try calling 12345.",
        reflection_prompt="Why did you do that?",
        source_ids=["unknown"],
    )
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        base = f"/actions/{action['id']}/entries"
        entry = client.post(
            f"{base}/today", json={"time_zone": "Europe/Belgrade", "adaptive": adaptive}
        ).json()
        preparation = client.post(f"{base}/{entry['id']}/prepare").json()["ai_preparation"]

    assert preparation["status"] == "ready"
    assert preparation["opening"] == {
        "introduction": SUPPORT_MESSAGES[support],
        "reflection_prompt": None,
        "source_ids": [],
        "questions": [],
    }
    assert preparation["sources"] == []
    assert len(fake.opening_calls) == 1


def test_brief_prioritizes_activity_occurrence_then_previous_mood_then_recent_activity(
    recordings_dir,
):
    from app.schemas.activity_attempts import ActivitySelection, SaveActivityAttemptRequest
    from tests.test_activity_attempts import action as activity_action

    fake = MoodClient()
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        prior = open_today(client, action["id"])
        base = f"/actions/{action['id']}/entries"
        confirmed = client.post(
            f"{base}/{prior['id']}/confirm",
            json={
                "values": prior["values"]
                | {
                    "mood_value": 0,
                    "scale_id": action["settings"]["configuration"]["scale"]["id"],
                },
                "expected_revision": prior["revision"],
                "idempotency_key": "low-day",
            },
        )
        assert confirmed.status_code == 200
        Clock.instant += timedelta(days=1)
        entry = client.post(
            f"{base}/today", json={"time_zone": "Europe/Belgrade", "adaptive": True}
        ).json()
        actions = client.app.state.action_service
        active = activity_action()
        actions._atomic_write(actions._action_path(active.id), active.model_dump(mode="json"))
        ids = {}
        for label, day, outcome in [
            ("library", "2026-11-30", "partly_completed"),
            ("walk", "2026-11-28", "completed"),
            ("skipped", "2026-11-30", "skipped"),
            ("future", "2026-12-01", "completed"),
        ]:
            attempt_id = uuid4()
            ids[label] = f"activity:{attempt_id}"
            client.app.state.activity_attempt_service.save_attempt(
                active.id,
                attempt_id,
                SaveActivityAttemptRequest(
                    action_revision=1,
                    expected_revision=0,
                    status="confirmed",
                    relevant_date=day,
                    selection=ActivitySelection(origin="own_idea", label=label),
                    outcome=outcome,
                ),
            )
        prepared = client.post(f"{base}/{entry['id']}/prepare").json()["ai_preparation"]
        assert prepared["status"] == "ready"
        context = fake.contexts[-1]
        assert context["brief_source_ids"] == [ids["library"], f"entry:{prior['id']}", ids["walk"]]
        sources = {source["id"]: source for source in context["sources"]}
        assert prepared["opening"]["source_ids"] == [ids["library"], f"entry:{prior['id']}"]
        assert sources[ids["library"]]["data"]["date_kind"] == "occurred_on"
        assert sources[f"entry:{prior['id']}"]["data"]["mood_value"] == 0
        assert ids["future"] not in sources


def test_changing_adaptive_draft_date_replaces_the_brief_for_that_day(recordings_dir):
    fake = MoodClient()
    with configured_client(recordings_dir, fake) as client:
        action, _, _ = setup(client)
        base = f"/actions/{action['id']}/entries"
        entry = client.post(f"{base}/today", json={"time_zone": "UTC", "adaptive": True}).json()
        path = f"{base}/{entry['id']}"
        assert client.post(f"{path}/prepare").json()["ai_preparation"]["status"] == "ready"
        moved = client.put(
            f"{path}/draft",
            json={
                "expected_revision": entry["revision"],
                "values": entry["values"]
                | {
                    "entry_time": "2026-11-27T12:00:00Z",
                    "day_key": "2026-11-27",
                    "relevant_date": "2026-11-27",
                },
            },
        )
        assert moved.json()["ai_preparation"] is None
        prepared = client.post(f"{path}/prepare").json()
        assert prepared["ai_preparation"]["status"] == "ready"
        assert fake.contexts[-1]["check_in_date"] == "2026-11-27"
