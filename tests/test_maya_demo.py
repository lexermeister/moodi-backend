"""Maya's week from the sample transcript to the shared report, with a mocked model."""

import re
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from threading import Thread
from time import time
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.services import demo_clock
from app.services.demo_transcripts import demo_transcript_text, maya_todo_day
from app.services.demo_week import TODO_NOTE, mood_days
from tests.maya_demo_fixture import (
    BREATHING,
    EMAIL,
    MOOD_CARD,
    REMINDERS,
    TECHNIQUE,
    TODO_TITLE,
    WEEKDAYS,
    maya_provider,
)
from tests.test_private import app_for
from tests.test_workspaces import open_workspace

ORIGIN = "https://demo.example"
ZONE = "Asia/Dubai"
CYCLE = "/api/demo/cycle"
# Monday of the competition, mid-morning in Dubai.
START = datetime(2027, 1, 4, 6, 30, tzinfo=UTC)
# The app's own rule, `skipsHolds` in boxBreathing.ts. When it finds this in an agreed practice, the
# guide says Rest where box breathing says Hold.
RULES_OUT_HOLDS = re.compile(
    r"\b(?:no|not|never|without|avoid|skip|\w+n['’]t)\b[^.;!?\n]*\bhold", re.IGNORECASE
)


def read(response, code=200):
    assert response.status_code == code, response.text
    return response.json() if response.content else None


def freeze(monkeypatch, moment):
    """Real time for the demo clock only. Links and workspaces keep the computer's time."""

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz)

    monkeypatch.setattr(demo_clock, "datetime", Frozen)


@pytest.fixture
def site(tmp_path, monkeypatch):
    freeze(monkeypatch, START)
    provider = maya_provider()
    app = create_app(
        Settings(
            _env_file=None,
            recordings_dir=tmp_path,
            workspace_origin=ORIGIN,
            openai_api_key="fictional",
            therapist_review_demo_enabled=True,
            wave_agent_enabled=True,
            mood_reminders_enabled=True,
            contextual_reminders_enabled=True,
        ),
        provider,
    )
    with visitor(app) as first:
        # Reminders arrive only when a test asks for them.
        monkeypatch.setattr(app.state.workspace_registry, "tick_reminders", lambda: None, False)
        yield SimpleNamespace(app=app, provider=provider, first=first, monkeypatch=monkeypatch)


def visitor(app):
    return TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})


def services_of(site, workspace):
    return site.app.state.workspace_registry.services[workspace]


def maya_workspace(site):
    return site.first.headers["X-Moodi-Workspace"]


def load_maya(client, zone=ZONE):
    sample = read(
        client.post("/api/demo/transcripts", json={"case": "low-mood", "time_zone": zone}), 201
    )
    base = f"/api/recordings/{sample['recording_id']}"
    draft = read(
        client.post(
            f"{base}/insights?include_todos=true", json={"session_date": sample["session_date"]}
        )
    )
    return SimpleNamespace(
        id=sample["recording_id"],
        base=base,
        text=sample["text"],
        day=date.fromisoformat(sample["session_date"]),
        draft=draft,
        actions=draft["result"]["action_candidates"],
        keys={key: draft[key] for key in ("draft_id", "source_version")},
    )


SETTINGS = {
    "record_mood": "what_to_record exact_task frequency timing reference_period configuration",
    "practise_relaxation_breathing": "exact_task technique duration_minutes limits frequency "
    "timing",
    "todo": "exact_task title",
}


def review(client, maya, candidate, *, zone=ZONE, code=200, **changes):
    """Add one action the way the app does, with the shown date, time and reminder."""
    kind = candidate["type"]
    suggested = candidate["suggested_schedule"]
    settings = {name: candidate[name] for name in SETTINGS[kind].split() if candidate[name]}
    if kind == "record_mood":
        settings |= {"duration_kind": "ongoing", "duration_days": None}
    if kind == "todo":
        settings["due_date"] = suggested["date"]
    schedule = {
        "date": suggested["date"],
        "time": suggested["time"],
        "time_zone": zone,
        "days": suggested.get("days", []),
        "alert": "at" if suggested["time"] or changes.get("time") else "off",
    } | changes
    return read(
        client.put(
            f"{maya.base}/action-candidates/{candidate['id']}/review",
            json=maya.keys
            | {"disposition": "activate", "settings": settings, "schedule": schedule},
        ),
        code,
    )


def approve(client, maya, *, todo_time="14:30", zone=ZONE):
    saved = [
        review(
            client, maya, item, zone=zone, **({"time": todo_time} if item["type"] == "todo" else {})
        )
        for item in maya.actions
    ]
    read(client.put(f"{maya.base}/actions/confirmation?include_todos=true", json=maya.keys))
    items = [
        {"item_id": item["item_id"], "disposition": "retained", "displayed_text": item["text"]}
        for section in maya.draft["result"]["sections"]
        for item in section["bullets"]
    ]
    read(client.put(f"{maya.base}/insights/review", json=maya.keys | {"items": items}))
    return {item["action"]["type"]: item["action"] for item in saved}


def advance(client, state=None):
    state = state or read(client.get(CYCLE))
    return read(client.post(f"{CYCLE}/advance", json={"expected": state["next_reminder"]["at"]}))


def local(moment, zone=ZONE):
    return datetime.fromisoformat(moment).astimezone(ZoneInfo(zone))


def started(client, zone=ZONE):
    open_workspace(client)
    maya = load_maya(client, zone)
    return maya, approve(client, maya, zone=zone)


# The transcript


@pytest.mark.parametrize("offset", range(0, 60, 1))
def test_every_date_in_the_transcript_follows_the_day_it_is_loaded(offset):
    day = date(2026, 12, 20) + timedelta(days=offset)
    text = demo_transcript_text("low-mood", day)
    assert "{" not in text and "}" not in text
    named = {day + timedelta(days=days) for days in (0, 2, 4, 6, 7)} | {maya_todo_day(day)}
    for word in text.replace(",", " ").replace(".", " ").split():
        if word.lower() in WEEKDAYS:
            assert word in {f"{item:%A}" for item in named}
    todo = maya_todo_day(day)
    assert todo.weekday() < 5 and timedelta(days=3) <= todo - day <= timedelta(days=5)
    assert f"By {todo:%A}, {todo:%B} {todo.day}." in text
    today = f"{day:%A}, {day:%B} {day.day}"
    assert f"I'll start today, {today}." in text and f"starting today, {today}, every" in text
    days = [f"{day + timedelta(days=item):%A}" for item in (0, 2, 4, 6)]
    assert f"{days[0]}, {days[1]}, {days[2]} and {days[3]}. I'll start that today as well" in text
    assert "tomorrow" not in text.casefold()


def test_the_transcript_agrees_exactly_three_things_and_two_of_them_have_a_time():
    text = demo_transcript_text("low-mood", START.date())
    client = [line for line in text.splitlines() if line.startswith("Maya: ")]
    assert any("Every evening, weekends too" in line for line in client)
    assert any(BREATHING in line for line in client)
    assert any(EMAIL in line for line in client)
    assert any("I'll look at my calendar and pick a time later" in line for line in client)
    # No timezone, so the plan follows the visitor's device.
    assert not any(name in text for name in ("Dubai", "GMT", "UTC", "time zone", "timezone"))
    assert "It's three things and they're all short." in text


def test_maya_agrees_to_box_breathing_with_its_holds():
    turns = [
        line.split(": ", 1) for line in demo_transcript_text("low-mood", START.date()).splitlines()
    ]
    said = [turn for turn in turns if turn[0] in ("Therapist", "Maya")]
    explained = next(i for i, (_, text) in enumerate(said) if "box breathing" in text)
    speaker, words = said[explained]
    assert speaker == "Therapist"
    rhythm = "Breathe in for four seconds, hold for four, breathe out for four, hold for four."
    assert rhythm in words
    assert "go back to your normal breathing whenever you want" in words
    assert said[explained + 1][0] == "Maya" and said[explained + 1][1].startswith("Yes")

    # She commits to it for the week, then hears the whole agreement and says yes to that too.
    assert any(who == "Maya" and "I'd do the box breathing" in text for who, text in said)
    agreed = next(i for i, (_, text) in enumerate(said) if "five minutes of box breathing" in text)
    speaker, words = said[agreed]
    assert speaker == "Therapist"
    assert "in, hold, out, hold, four seconds each" in words
    assert "half past nine in the evening on Monday, Wednesday, Friday and Sunday" in words
    assert "starting today, Monday, January 4" in words
    assert "If it feels uncomfortable, stop and go back to your normal breathing" in words
    assert said[agreed + 1][0] == "Maya" and said[agreed + 1][1].startswith("Yes")

    # A summary may repeat any of these words, so nothing in the session may rule the holds out.
    assert not [text for _, text in said if RULES_OUT_HOLDS.search(text)]
    assert not any("longer breath out" in text or "normal pace" in text for _, text in said)


def test_the_session_is_today_where_the_visitor_is(site):
    late = datetime(2027, 1, 4, 21, 30, tzinfo=UTC)
    freeze(site.monkeypatch, late)
    open_workspace(site.first)
    assert load_maya(site.first, "Asia/Dubai").day == date(2027, 1, 5)
    assert load_maya(site.first, "America/New_York").day == date(2027, 1, 4)
    assert (
        site.first.post(
            "/api/demo/transcripts", json={"case": "low-mood", "time_zone": "Mars/Base"}
        ).status_code
        == 422
    )


def test_other_samples_keep_their_dates_and_have_no_controls(site):
    open_workspace(site.first)
    sample = read(site.first.post("/api/demo/transcripts", json={"case": "perfectionism"}), 201)
    assert sample["session_date"] == "2027-01-02"
    assert read(site.first.get(CYCLE))["stage"] == "no_session"


# The review


def test_the_summary_prefills_two_schedules_and_leaves_one_time_open(site):
    open_workspace(site.first)
    maya = load_maya(site.first)
    mood, breathing, todo = maya.actions
    assert [item["type"] for item in maya.actions] == list(SETTINGS)
    assert mood["suggested_schedule"] == {
        "date": "2027-01-04",
        "time_required": True,
        "time": "21:00",
        "time_zone": None,
        "days": list(WEEKDAYS),
        "duration_days": None,
    }
    assert breathing["technique"] == TECHNIQUE and breathing["duration_minutes"] == 5
    assert breathing["suggested_schedule"] == {
        "date": "2027-01-04",
        "time_required": True,
        "time": "21:30",
        "time_zone": None,
        "days": ["monday", "wednesday", "friday", "sunday"],
        "duration_days": None,
    }
    assert todo["title"] == TODO_TITLE
    assert todo["suggested_schedule"] == {
        "date": "2027-01-07",
        "time": None,
        "time_zone": None,
        "duration_days": None,
    }
    assert read(site.first.get(CYCLE))["stage"] == "review_plan"


def test_the_approved_breathing_is_box_breathing_and_keeps_its_holds(site):
    _, actions = started(site.first)
    settings = actions["practise_relaxation_breathing"]["settings"]
    assert settings["technique"] == "Box breathing" and settings["duration_minutes"] == 5
    steps = re.findall(r"breathe in|breathe out|hold", settings["exact_task"].casefold())
    assert steps == ["breathe in", "hold", "breathe out", "hold"]
    assert settings["limits"] == "Stop and breathe normally if it feels uncomfortable"
    agreed = [settings[name] for name in ("exact_task", "technique", "limits")]
    assert not [text for text in agreed if RULES_OUT_HOLDS.search(text)]


def test_nothing_moves_before_the_patient_confirms_the_plan(site):
    open_workspace(site.first)
    maya = load_maya(site.first)

    def blocked():
        state = read(site.first.get(CYCLE))
        assert state["stage"] == "review_plan" and state["next_reminder"] is None
        body = {"expected": START.isoformat()}
        for path, payload in (("advance", body), ("simulate", None)):
            refused = site.first.post(f"{CYCLE}/{path}", json=payload)
            assert refused.status_code == 409
            assert "Review and confirm" in refused.json()["detail"]
        assert read(site.first.get(CYCLE))["offset_seconds"] == 0

    blocked()
    # Adding the actions is not enough. The person also confirms the whole plan.
    for item in maya.actions:
        review(site.first, maya, item)
    blocked()
    assert site.first.get("/api/demo/cycle").json()["simulated_ids"] == []


# The next reminder


def test_the_next_reminder_is_the_real_one_and_opens_its_own_check_in(site):
    maya, actions = started(site.first)
    state = read(site.first.get(CYCLE))
    assert state["stage"] == "ready" and state["offset_seconds"] == 0
    upcoming = state["next_reminder"]
    assert upcoming["kind"] == "check_in" and upcoming["action_id"] == actions["record_mood"]["id"]
    assert f"{local(upcoming['at']):%Y-%m-%d %H:%M}" == "2027-01-04 21:00"
    assert read(site.first.get("/api/reminders"))["reminders"] == []

    moved = advance(site.first, state)
    assert moved["delivered"] is True
    hours = (datetime.fromisoformat(upcoming["at"]) - START).total_seconds()
    assert moved["state"]["offset_seconds"] == pytest.approx(hours + 1, abs=1)
    [item] = read(site.first.get("/api/reminders"))["reminders"]
    card = item["card"]
    assert item["kind"] == "check_in" and card["action_id"] == actions["record_mood"]["id"]
    assert card["local_date"] == "2027-01-04" and card["text"] == MOOD_CARD.replace(
        "today", "{{date:2027-01-04}}"
    )
    # The reminder came with the opening for the same day, which Wave continues.
    opened = read(site.first.post(f"/api/reminders/check_in/{card['action_id']}/{card['id']}/open"))
    assert opened["entry"]["id"] == card["entry_id"] and opened["entry"]["status"] == "draft"
    assert opened["entry"]["ai_preparation"]["status"] == "ready"
    assert maya.day == START.date()


def test_a_second_press_cannot_skip_a_reminder(site):
    started(site.first)
    state = read(site.first.get(CYCLE))
    moved = advance(site.first, state)
    again = site.first.post(f"{CYCLE}/advance", json={"expected": state["next_reminder"]["at"]})
    assert again.status_code == 409
    assert read(site.first.get(CYCLE)) == moved["state"]


def test_each_press_reaches_the_next_agreed_action_with_its_own_reason(site):
    _, actions = started(site.first)
    breathing, email = actions["practise_relaxation_breathing"], actions["todo"]
    seen = []
    for _ in range(6):
        state = read(site.first.get(CYCLE))["next_reminder"]
        assert advance(site.first)["delivered"] is True
        seen.append((state["kind"], f"{local(state['at']):%a %H:%M}"))
        if state["kind"] == "check_in":
            continue
        [card] = [
            item["card"]
            for item in read(site.first.get("/api/reminders"))["reminders"]
            if item["card"]["action_id"] == state["action_id"]
        ]
        expected = breathing["id"] if state["kind"] == "practice" else email["id"]
        assert state["action_id"] == expected
        assert card["context"] in REMINDERS.values()
    assert seen == [
        ("check_in", "Mon 21:00"),
        ("practice", "Mon 21:30"),
        ("check_in", "Tue 21:00"),
        ("check_in", "Wed 21:00"),
        ("practice", "Wed 21:30"),
        ("todo", "Thu 14:30"),
    ]


def test_a_guest_phone_gets_what_its_notification_and_settings_show(site):
    """The iPhone app sends Next reminder's notification itself, from this feed."""
    device = f"/api/reminders/push/devices/{uuid4()}"
    open_workspace(site.first)
    maya = load_maya(site.first)
    assert read(site.first.get("/api/reminders/action-targets")) == []
    approve(site.first, maya)
    targets = read(site.first.get("/api/reminders/action-targets"))
    assert {item["type"] for item in targets} == {"practise_relaxation_breathing", "todo"}
    actions = read(site.first.get("/api/actions?include_todos=true"))["actions"]
    [mood] = [item for item in actions if item["type"] == "record_mood"]
    assert mood["reminders_enabled"] and mood["schedule"]["time"] == "21:00"

    named = {}
    while len(named) < 2:
        kind = read(site.first.get(CYCLE))["next_reminder"]["kind"]
        assert advance(site.first)["delivered"] is True
        for item in read(site.first.get("/api/reminders"))["reminders"]:
            if item["kind"] == kind != "check_in":
                card = item["card"]
                named[kind] = (card["title"] or card["text"], card["context"])
    assert named == {
        "practice": (TECHNIQUE, "A little quiet before you turn in."),
        "todo": (TODO_TITLE, "One question could make the first step clearer."),
    }
    # The server never registers a guest's phone, so nothing arrives on a schedule.
    settings = {"available": False, "registered": False, "details": False}
    token = {"token": "ExponentPushToken[fictional]"}
    assert site.first.put(device, json=token).status_code == 409
    assert read(site.first.put(f"{device}/details", json={"enabled": True})) == settings


def test_a_reminder_the_service_skips_is_reported_honestly(site):
    started(site.first)
    parse = site.provider.responses.parse

    def refuse(**kwargs):
        if kwargs["text_format"].__name__ == "MoodReminderDecision":
            reply = {"decision": "skip", "card_text": None, "source_ids": [], "opening": None}
            return SimpleNamespace(
                output_parsed=kwargs["text_format"].model_validate(reply), _request_id="x"
            )
        return parse(**kwargs)

    site.provider.responses.parse = refuse
    moved = advance(site.first)
    assert moved["delivered"] is False
    assert read(site.first.get("/api/reminders"))["reminders"] == []
    assert moved["state"]["next_reminder"]["kind"] == "practice"


# The week


def log_today(client, actions, score=5, note="Lunch outside helped", zone=ZONE, **extra):
    """The one check-in that the presenter really makes."""
    base = f"/api/actions/{actions['record_mood']['id']}/entries"
    entry = read(client.post(f"{base}/today", json={"time_zone": zone, "adaptive": True}))
    scale = actions["record_mood"]["settings"]["configuration"]["scale"]["id"]
    values = entry["values"] | {
        "mood_value": score,
        "scale_id": scale,
        "context": note,
        "current_step": "review",
        **extra,
    }
    return read(
        client.post(
            f"{base}/{entry['id']}/confirm",
            json={
                "values": values,
                "expected_revision": entry["revision"],
                "idempotency_key": str(uuid4()),
            },
        )
    )


def records(client, actions):
    mood, practice = actions["record_mood"]["id"], actions["practise_relaxation_breathing"]["id"]
    return {
        "mood": read(client.get(f"/api/actions/{mood}/entries"))["entries"],
        "practice": read(client.get(f"/api/actions/{practice}/practice-attempts"))["attempts"],
        "todo": read(client.get(f"/api/actions/{actions['todo']['id']}")).get("outcomes", []),
    }


def test_the_week_fills_only_what_is_open_and_repeating_it_adds_nothing(site):
    _, actions = started(site.first)
    advance(site.first)
    own = log_today(site.first, actions)
    asked = list(site.provider.requests)

    done = read(site.first.post(f"{CYCLE}/simulate"))
    assert done["stage"] == "week_done"
    assert site.provider.requests == asked, "The simulation makes no AI request"
    saved = records(site.first, actions)

    mood = {entry["values"]["relevant_date"]: entry for entry in saved["mood"]}
    days = [f"2027-01-{day:02}" for day in range(4, 11)]
    assert sorted(mood) == days
    assert mood["2027-01-04"] == own
    assert mood["2027-01-04"]["values"]["mood_value"] == 5
    assert mood["2027-01-04"]["values"]["context"] == "Lunch outside helped"
    assert all(entry["status"] == "confirmed" for entry in mood.values())
    for day in days[1:]:
        # Each evening is saved at its own agreed time, not at the moment of the click.
        at = local(mood[day]["values"]["entry_time"])
        assert f"{at:%Y-%m-%d %H:%M}" == f"{day} 21:06"
        assert mood[day]["values"]["context"]
    assert len({entry["values"]["mood_value"] for entry in mood.values()}) > 3

    practice = sorted(saved["practice"], key=lambda item: item["relevant_date"])
    assert [item["relevant_date"] for item in practice] == [
        "2027-01-06",
        "2027-01-08",
        "2027-01-10",
    ]
    assert [(item["tension_before"], item["tension_after"]) for item in practice] == [
        (7, 4),
        (6, 6),
        (6, 3),
    ]
    assert [item["outcome"] for item in practice] == ["completed", "stopped_early", "completed"]
    assert [(item["relevant_date"], item["outcome"], item["note"]) for item in saved["todo"]] == [
        ("2027-01-07", "completed", TODO_NOTE)
    ]

    labelled = set(done["simulated_ids"])
    assert own["id"] not in labelled
    assert labelled == (
        {mood[day]["id"] for day in days[1:]}
        | {item["id"] for item in practice}
        | {item["id"] for item in saved["todo"]}
    )
    now = START + timedelta(seconds=done["offset_seconds"])
    assert f"{now.astimezone(ZoneInfo(ZONE)):%Y-%m-%d %H:%M}" == "2027-01-11 09:00"
    upcoming = read(site.first.get("/api/reminders/session/settings"))["appointment"]
    assert (upcoming["date"], upcoming["time"]) == ("2027-01-11", "16:00")

    assert read(site.first.post(f"{CYCLE}/simulate")) == done
    assert records(site.first, actions) == saved


def test_the_week_works_without_a_check_in_first_and_keeps_an_unfinished_one(site):
    _, actions = started(site.first)
    advance(site.first)
    base = f"/api/actions/{actions['record_mood']['id']}/entries"
    entry = read(site.first.post(f"{base}/today", json={"time_zone": ZONE, "adaptive": True}))
    values = entry["values"] | {"context": "I have not finished this"}
    draft = read(
        site.first.put(
            f"{base}/{entry['id']}/draft",
            json={"values": values, "expected_revision": entry["revision"]},
        )
    )
    read(site.first.post(f"{CYCLE}/simulate"))
    entries = read(site.first.get(base))["entries"]
    assert draft in entries and len(entries) == 7

    with visitor(site.app) as second:
        _, actions = started(second)
        read(second.post(f"{CYCLE}/simulate"))
        saved = records(second, actions)
        assert len(saved["mood"]) == 6 and len(saved["practice"]) == 3 and len(saved["todo"]) == 1


def test_only_approved_actions_are_simulated_and_no_note_mentions_the_others(site):
    open_workspace(site.first)
    maya = load_maya(site.first)
    mood, breathing, todo = maya.actions
    actions = {"record_mood": review(site.first, maya, mood)["action"]}
    for item in (breathing, todo):
        read(
            site.first.put(
                f"{maya.base}/action-candidates/{item['id']}/review",
                json=maya.keys | {"disposition": "reject", "settings": None},
            )
        )
    read(site.first.put(f"{maya.base}/actions/confirmation?include_todos=true", json=maya.keys))
    read(site.first.post(f"{CYCLE}/simulate"))
    [saved] = read(site.first.get("/api/actions?include_todos=true"))["actions"]
    assert saved["id"] == actions["record_mood"]["id"]
    entries = read(site.first.get(f"/api/actions/{saved['id']}/entries"))["entries"]
    notes = " ".join(entry["values"]["context"] for entry in entries).casefold()
    assert len(entries) == 6 and "breath" not in notes and "deadline" not in notes


def week_counts(client, actions):
    saved = records(client, actions)
    return len(saved["mood"]), len(saved["practice"]), len(saved["todo"])


@pytest.mark.parametrize("offset", range(7))
@pytest.mark.parametrize("zone", ["Asia/Dubai", "America/Los_Angeles", "Europe/Belgrade"])
def test_the_week_is_complete_whichever_day_it_starts(site, offset, zone):
    noon = datetime(2027, 1, 4, 12, tzinfo=ZoneInfo(zone)) + timedelta(days=offset)
    freeze(site.monkeypatch, noon)
    maya, actions = started(site.first, zone)
    state = read(site.first.get(CYCLE))
    assert state["next_reminder"]["kind"] == "check_in"
    assert f"{local(state['next_reminder']['at'], zone):%Y-%m-%d %H:%M}" == f"{maya.day} 21:00"
    assert advance(site.first, state)["delivered"] is True
    read(site.first.post(f"{CYCLE}/simulate"))
    assert week_counts(site.first, actions) == (6, 3, 1)
    [sent] = records(site.first, actions)["todo"]
    assert sent["relevant_date"] == maya_todo_day(maya.day).isoformat()


@pytest.mark.parametrize("zone", ["Asia/Dubai", "America/New_York", "Pacific/Auckland"])
@pytest.mark.parametrize(
    ("clock", "coming"),
    [
        ("00:05", [("check_in", 0, "21:00"), ("practice", 0, "21:30")]),
        ("07:30", [("check_in", 0, "21:00"), ("practice", 0, "21:30")]),
        ("20:59", [("check_in", 0, "21:00"), ("practice", 0, "21:30")]),
        # Nine has just passed, so its reminder is still being sent.
        ("21:05", [("check_in", 0, "21:00"), ("practice", 0, "21:30")]),
        # Too late for tonight's check-in reminder, and the breathing is still ahead.
        ("21:20", [("practice", 0, "21:30"), ("check_in", 1, "21:00")]),
        ("22:30", [("check_in", 1, "21:00"), ("check_in", 2, "21:00")]),
        ("23:58", [("check_in", 1, "21:00"), ("check_in", 2, "21:00")]),
    ],
)
def test_the_demo_works_at_any_hour(site, zone, clock, coming):
    hour, minute = map(int, clock.split(":"))
    begins = datetime(2027, 1, 4, hour, minute, tzinfo=ZoneInfo(zone))
    freeze(site.monkeypatch, begins)
    maya, actions = started(site.first, zone)
    assert maya.day == date(2027, 1, 4)
    last = begins
    for kind, days, at in coming:
        state = read(site.first.get(CYCLE))
        assert state["next_reminder"]["kind"] == kind
        expected = f"{maya.day + timedelta(days=days)} {at}"
        assert f"{local(state['next_reminder']['at'], zone):%Y-%m-%d %H:%M}" == expected
        moved = advance(site.first, state)
        assert moved["delivered"] is True, "It came from the real scheduler"
        now = services_of(site, maya_workspace(site)).demo_clock.now()
        assert now >= last, "Demo time never moves back"
        last = now

    done = read(site.first.post(f"{CYCLE}/simulate"))
    assert week_counts(site.first, actions) == (6, 3, 1)
    assert len(done["simulated_ids"]) == 10
    ends = begins + timedelta(seconds=done["offset_seconds"])
    assert f"{ends:%Y-%m-%d %H:%M}" == "2027-01-11 09:00"


@pytest.mark.parametrize("clock", ["07:30", "22:30", "23:50"])
def test_todays_check_in_can_be_logged_before_any_reminder(site, clock):
    hour, minute = map(int, clock.split(":"))
    begins = datetime(2027, 1, 4, hour, minute, tzinfo=ZoneInfo(ZONE))
    freeze(site.monkeypatch, begins)
    maya, actions = started(site.first)
    own = log_today(site.first, actions)
    assert own["values"]["relevant_date"] == "2027-01-04"
    done = read(site.first.post(f"{CYCLE}/simulate"))
    assert week_counts(site.first, actions) == (7, 3, 1)
    assert own["id"] not in done["simulated_ids"] and len(done["simulated_ids"]) == 10
    body = request_for(maya, session_started_at=begins.isoformat())
    report = read(site.first.post("/api/pre-session-insights", json=body))
    rows = {row["kind"]: len(row["records"]) for row in report["facts"]["actions"]}
    assert rows == {"record_mood": 7, "practise_relaxation_breathing": 3, "todo": 1}


def test_a_plan_confirmed_after_midnight_still_has_a_full_week(site):
    freeze(site.monkeypatch, datetime(2027, 1, 4, 23, 57, tzinfo=ZoneInfo(ZONE)))
    open_workspace(site.first)
    maya = load_maya(site.first)
    freeze(site.monkeypatch, datetime(2027, 1, 5, 0, 4, tzinfo=ZoneInfo(ZONE)))
    # The app starts a repeat on its next agreed day once the first one has passed.
    mood, breathing, _ = maya.actions
    mood["suggested_schedule"]["date"] = "2027-01-05"
    breathing["suggested_schedule"]["date"] = "2027-01-06"
    actions = approve(site.first, maya)
    upcoming = read(site.first.get(CYCLE))["next_reminder"]
    assert (upcoming["kind"], f"{local(upcoming['at']):%a %H:%M}") == ("check_in", "Tue 21:00")
    assert advance(site.first)["delivered"] is True
    own = log_today(site.first, actions)
    done = read(site.first.post(f"{CYCLE}/simulate"))
    assert week_counts(site.first, actions) == (6, 3, 1)
    assert own["id"] not in done["simulated_ids"] and len(done["simulated_ids"]) == 9


@pytest.mark.parametrize("offset", range(7))
def test_the_same_plan_gives_the_same_week(offset):
    session = date(2027, 1, 4) + timedelta(days=offset)
    days = [session + timedelta(days=item) for item in range(1, 7)]
    breathing = {days[1], days[3], days[5]}
    first = mood_days(days, breathing, maya_todo_day(session))
    assert first == mood_days(reversed(days), breathing, maya_todo_day(session))
    assert len({item.note for item in first.values()}) == 6
    # The breathing is after that evening's check-in, so only the next day can look back on it.
    named = {day for day, item in first.items() if "breathing" in item.note.casefold()}
    assert named and all(day - timedelta(days=1) in breathing for day in named)


# Who can use the controls


def test_two_visitors_never_share_time_records_or_links(site):
    _, actions = started(site.first)
    with visitor(site.app) as second:
        workspace = open_workspace(second)
        assert read(second.get(CYCLE))["stage"] == "no_session"
        advance(site.first)
        read(site.first.post(f"{CYCLE}/simulate"))
        other = read(second.get(CYCLE))
        assert other["offset_seconds"] == 0 and other["simulated_ids"] == []
        assert services_of(site, workspace).demo_clock.now() == START
        assert read(second.get("/api/actions?include_todos=true"))["actions"] == []
        assert second.get(f"/api/actions/{actions['todo']['id']}").status_code == 404
        maya, _ = started(second)
        assert maya.day == START.date()
        assert read(second.get(CYCLE))["next_reminder"]["kind"] == "check_in"


def test_the_controls_need_the_workspace_and_its_own_page(site):
    started(site.first)
    before = read(site.first.get(CYCLE))
    stranger = visitor(site.app)
    assert stranger.get(CYCLE).status_code == 401
    assert stranger.post(f"{CYCLE}/simulate").status_code == 401
    other_site = {"Origin": "https://another.example"}
    assert site.first.post(f"{CYCLE}/simulate", headers=other_site).status_code == 403
    assert read(site.first.get(CYCLE)) == before


def test_a_workspace_with_the_visitors_own_recording_has_no_controls(site):
    started(site.first)
    read(upload(site.first), 201)
    state = read(site.first.get(CYCLE))
    assert state["stage"] == "own_recording" and state["next_reminder"] is None
    refused = site.first.post(f"{CYCLE}/simulate")
    assert refused.status_code == 409 and "sample sessions" in refused.json()["detail"]
    assert read(site.first.get(CYCLE))["simulated_ids"] == []


def upload(client):
    return client.post("/api/recordings", files={"file": ("own.wav", b"fictional", "audio/wav")})


@pytest.mark.parametrize("move", ["advance", "simulate"])
def test_a_visitors_own_recording_never_meets_demo_time(site, move):
    maya, _ = started(site.first)
    if move == "advance":
        advance(site.first)
    else:
        read(site.first.post(f"{CYCLE}/simulate"))
    before = read(site.first.get(CYCLE))
    files = {path.name for path in services_of(site, maya_workspace(site)).directory.iterdir()}

    refused = upload(site.first)
    assert refused.status_code == 409 and "Start over" in refused.json()["detail"]
    assert read(site.first.get(CYCLE)) == before, "The demo itself carries on"
    after = {path.name for path in services_of(site, maya_workspace(site)).directory.iterdir()}
    assert after == files, "Nothing of the recording was kept"

    # Another sample is fictional, so demo time is right for it.
    read(site.first.post("/api/demo/transcripts", json={"case": "social-anxiety"}), 201)

    # A clean workspace is on real time and takes it. From then on, time stays real there.
    assert site.first.delete("/api/demo/data").status_code == 204
    site.first.headers.pop("X-Moodi-Workspace", None)
    started(site.first)
    read(upload(site.first), 201)
    for path in ("advance", "simulate"):
        body = {"expected": START.isoformat()} if path == "advance" else None
        assert site.first.post(f"{CYCLE}/{path}", json=body).status_code == 409
    assert read(site.first.get(CYCLE))["offset_seconds"] == 0


def test_a_recording_that_was_deleted_still_keeps_time_real(site):
    started(site.first)
    own = read(upload(site.first), 201)
    assert site.first.delete(f"/api/recordings/{own['id']}").status_code == 204
    assert read(site.first.get(CYCLE))["stage"] == "own_recording"


def test_time_cannot_move_while_a_visitors_recording_is_being_saved(site):
    started(site.first)
    cycle = services_of(site, maya_workspace(site)).demo_cycle
    moved = []
    with cycle.own_recording():
        thread = Thread(target=lambda: moved.append(site.first.post(f"{CYCLE}/simulate")))
        thread.start()
        thread.join(0.3)
        assert thread.is_alive() and cycle.clock.offset == timedelta()
        # The upload finishes here, before the control is let through.
        (cycle.directory / f"{uuid4()}.wav").write_bytes(b"fictional")
    thread.join(5)
    assert moved[0].status_code == 409 and cycle.clock.offset == timedelta()


def test_private_and_standalone_services_have_no_demo_controls(tmp_path):
    for prefix, app in (
        ("/private-api", app_for(tmp_path / "private")),
        ("", create_app(Settings(_env_file=None, recordings_dir=tmp_path / "standalone"))),
    ):
        with TestClient(app) as client:
            assert not any("demo/cycle" in getattr(route, "path", "") for route in app.routes)
            for method, path in (("GET", ""), ("POST", "/advance"), ("POST", "/simulate")):
                assert client.request(method, f"{prefix}/demo/cycle{path}").status_code in (
                    401,
                    404,
                )
        services = getattr(app.state, "demo_clock", None)
        assert services is None


def test_starting_over_gives_a_new_workspace_on_real_time(site):
    started(site.first)
    read(site.first.post(f"{CYCLE}/simulate"))
    assert site.first.delete("/api/demo/data").status_code == 204
    site.first.headers.pop("X-Moodi-Workspace", None)
    maya, actions = started(site.first)
    state = read(site.first.get(CYCLE))
    assert (state["stage"], state["offset_seconds"], state["simulated_ids"]) == ("ready", 0, [])
    assert maya.day == START.date()
    assert records(site.first, actions) == {"mood": [], "practice": [], "todo": []}


def test_demo_time_survives_a_restart(site, tmp_path):
    started(site.first)
    moved = advance(site.first)["state"]
    [clock] = tmp_path.rglob("clock.json")
    assert demo_clock.DemoClock(clock.parents[1]).offset.total_seconds() == moved["offset_seconds"]
    clock.write_text("not json")
    with pytest.raises(Exception, match="demo clock"):
        demo_clock.DemoClock(clock.parents[1])


# The report


def request_for(maya, **changes):
    return {
        "recording_id": maya.id,
        "session_started_at": START.isoformat(),
        "time_zone": ZONE,
    } | changes


def finished(site, client):
    maya, actions = started(client)
    advance(client)
    log_today(client, actions)
    read(client.post(f"{CYCLE}/simulate"))
    report = read(client.post("/api/pre-session-insights", json=request_for(maya)))
    return maya, actions, report


def test_the_report_counts_the_real_records(site):
    maya, _, report = finished(site, site.first)
    assert (report["period_start"], report["period_end"]) == ("2027-01-04", "2027-01-11")
    facts = report["facts"]
    rows = {row["kind"]: row for row in facts["actions"]}
    assert len(rows["record_mood"]["records"]) == 7
    assert [record["outcome"] for record in rows["practise_relaxation_breathing"]["records"]] == [
        "completed",
        "stopped_early",
        "completed",
    ]
    assert [(row["outcome"], row["note"]) for row in rows["todo"]["records"]] == [
        ("completed", TODO_NOTE)
    ]
    saved = read(site.first.get(f"{maya.base}/insights/review"))
    assert saved["sections"]
    assert [section["key"] for section in report["sections"]] == [
        "last_session",
        "since_last_session",
        "mood",
        "carry_forward",
    ]


def link_request(maya, report, **changes):
    return (
        request_for(maya)
        | {
            "brief_id": report["brief_id"],
            "expected_revision": report["revision"],
        }
        | changes
    )


def open_report(site, url):
    page, _, token = url.partition("#")
    assert page == f"{ORIGIN}/pre-session-report"
    return visitor(site.app).post("/pre-session-report/snapshot", headers={"X-Moodi-Report": token})


def test_the_therapist_opens_the_same_report_and_can_change_nothing(site):
    maya, _, report = finished(site, site.first)
    link = f"{CYCLE}/report-link"
    state = lambda: read(site.first.get(link, params=link_request(maya, report)))  # noqa: E731
    assert state() == {"shareable": True, "link": None}
    made = read(site.first.post(link, json=link_request(maya, report)), 201)
    assert 0 < made["expires_at"] - time() <= 86400
    shared = read(open_report(site, made["url"]))
    assert shared["simulated"] is True
    assert shared["facts"] == report["facts"] | {"time_zone": "UTC"}
    assert [section["points"] for section in shared["sections"]] == [
        section["bullets"] or [section["text"]] for section in report["sections"]
    ]
    reader = visitor(site.app)
    token = made["url"].partition("#")[2]
    for method in ("PUT", "PATCH", "DELETE"):
        refused = reader.request(
            method, "/pre-session-report/snapshot", headers={"X-Moodi-Report": token}
        )
        assert refused.status_code == 405
    assert reader.get("/api/actions", headers={"X-Moodi-Report": token}).status_code == 401

    again = read(site.first.post(link, json=link_request(maya, report)), 201)
    assert open_report(site, made["url"]).status_code == 404
    assert state()["link"]["link_id"] == again["link_id"]
    assert site.first.delete(f"{link}/{again['link_id']}").status_code == 204
    assert open_report(site, again["url"]).status_code == 404


def test_a_report_link_ends_with_time_or_the_workspace(site, tmp_path):
    maya, _, report = finished(site, site.first)
    link = f"{CYCLE}/report-link"
    made = read(site.first.post(link, json=link_request(maya, report)), 201)
    with closing(sqlite3.connect(tmp_path / "workspace-sessions.sqlite3")) as db, db:
        token = made["url"].partition("#")[2]
        assert token not in str(db.execute("SELECT * FROM demo_report_links").fetchall())
        db.execute("UPDATE demo_report_links SET expires_at = ?", (int(time()) - 1,))
    assert open_report(site, made["url"]).status_code == 404
    assert read(site.first.get(link, params=link_request(maya, report)))["link"] is None
    made = read(site.first.post(link, json=link_request(maya, report)), 201)
    assert site.first.delete("/api/demo/data").status_code == 204
    assert open_report(site, made["url"]).status_code == 404


def test_a_report_is_not_shared_before_the_week(site):
    maya, _ = started(site.first)
    link = f"{CYCLE}/report-link"
    report = read(site.first.post("/api/pre-session-insights", json=request_for(maya)))
    body = link_request(maya, report)
    assert read(site.first.get(link, params=body)) == {"shareable": False, "link": None}
    assert site.first.post(link, json=body).status_code == 404
