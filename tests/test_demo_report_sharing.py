"""An anonymous report link holds only Maya's script, even when the model repeats everything."""

import json
import sqlite3
from contextlib import closing
from datetime import timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest

from app.schemas.pre_session_insights import PreSessionRequest
from app.services.demo_report_links import is_scripted
from tests.test_maya_demo import (
    CYCLE,
    START,
    ZONE,
    advance,
    approve,
    finished,
    link_request,
    load_maya,
    log_today,
    open_report,
    read,
    records,
    request_for,
    services_of,
    site,  # noqa: F401
    started,
    visitor,
)
from tests.test_workspaces import open_workspace

LINK = f"{CYCLE}/report-link"
# Fictional, and easy to find wherever it ends up.
PRIVATE = "Priya Raman at Northgate Clinic called about my diagnosis"


def strings(value):
    if isinstance(value, dict):
        return [text for item in value.values() for text in strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in strings(item)]
    return [value] if isinstance(value, str) else []


@pytest.fixture
def echo(site):  # noqa: F811
    """A model that copies what it was given into the report, the person's own words first."""
    respond = site.provider.responses.parse

    def repeat(**kwargs):
        reply = respond(**kwargs)
        if kwargs["text_format"].__name__ != "GeneratedPreSessionBrief":
            return reply
        evidence = json.loads(kwargs["input"][1]["content"])["evidence"]
        given = [
            text
            for item in evidence
            if item["kind"] != "reviewed_recap"
            for text in strings(item)
            if " " in text and not any(char.isdigit() for char in text)
        ]
        given.sort(key=lambda text: (PRIVATE not in text, "Lunch outside" not in text))
        for section in reply.output_parsed.sections:
            if section.key in ("mood", "carry_forward"):
                section.text = " ".join(dict.fromkeys(given))[:600]
        return reply

    site.provider.responses.parse = repeat
    return site


def write_report(client, maya):
    return read(client.post("/api/pre-session-insights", json=request_for(maya)))


def link_state(client, maya, report):
    return read(client.get(LINK, params=link_request(maya, report)))


def today(client):
    seconds = read(client.get(CYCLE))["offset_seconds"]
    return f"{START.astimezone(ZoneInfo(ZONE)) + timedelta(seconds=seconds):%Y-%m-%d}"


def check_in(client, actions, **changes):
    advance(client)
    log_today(client, actions, **changes)


def practise(client, actions, day="2027-01-06", **changes):
    action = actions["practise_relaxation_breathing"]
    while today(client) < day:
        advance(client)
    attempt = {
        "status": "confirmed",
        "relevant_date": day,
        "outcome": "completed",
        "actual_minutes": 5,
        "tension_before": 7,
        "tension_after": 4,
        "before_rating_retrospective": False,
        "notes": PRIVATE,
        "timer_elapsed_seconds": 300,
        "timer_used": True,
        "current_step": "review",
        "action_revision": action["revision"],
        "expected_revision": 0,
    }
    path = f"/api/actions/{action['id']}/practice-attempts/{uuid4()}"
    read(client.put(path, json=attempt | changes))


def finish_todo(client, actions, note=PRIVATE):
    action = actions["todo"]
    while read(client.get(CYCLE))["next_reminder"]["kind"] != "todo":
        advance(client)
    advance(client)
    outcome = {
        "outcome": "completed",
        "relevant_date": "2027-01-07",
        "note": note,
        "expected_revision": action["revision"],
        "time_zone": ZONE,
    }
    read(client.put(f"/api/actions/{action['id']}/outcome", json=outcome))


def amend(client, actions, **changes):
    """Change one of the simulated check-ins. It keeps its ID and its Simulated label."""
    read(client.post(f"{CYCLE}/simulate"))
    simulated = read(client.get(CYCLE))["simulated_ids"]
    entry = next(item for item in records(client, actions)["mood"] if item["id"] in simulated)
    path = f"/api/actions/{entry['action_id']}/entries/{entry['id']}"
    body = {"values": entry["values"] | changes, "expected_revision": entry["revision"]}
    read(client.patch(path, json=body))


OWN_WORDS = {
    "check-in note": lambda client, actions: check_in(client, actions, note=PRIVATE),
    "check-in note after the script": lambda client, actions: check_in(
        client, actions, note=f"Lunch outside helped. {PRIVATE}"
    ),
    "feeling": lambda client, actions: check_in(client, actions, custom_feeling=PRIVATE),
    "thoughts": lambda client, actions: check_in(client, actions, thoughts=PRIVATE),
    "what they did": lambda client, actions: check_in(client, actions, actions_taken=PRIVATE),
    "note for the session": lambda client, actions: check_in(client, actions, session_note=PRIVATE),
    "answer to a question": lambda client, actions: check_in(
        client, actions, reflection_answers=[{"answer": PRIVATE}]
    ),
    "breathing note": practise,
    "to-do note": finish_todo,
    "edited simulated entry": lambda client, actions: amend(client, actions, context=PRIVATE),
}


@pytest.mark.parametrize("log", OWN_WORDS.values(), ids=OWN_WORDS.keys())
def test_a_guests_own_words_stay_in_their_report_and_out_of_every_link(echo, tmp_path, log):
    client = echo.first
    maya, actions = started(client)
    log(client, actions)
    read(client.post(f"{CYCLE}/simulate"))
    report = write_report(client, maya)
    # Their own report is made from what they logged, as it is for everyone else.
    assert any(PRIVATE in section["text"] for section in report["sections"])

    assert link_state(client, maya, report) == {"shareable": False, "link": None}
    refused = client.post(LINK, json=link_request(maya, report))
    assert refused.status_code == 409
    assert "stays in Moodi" in refused.json()["detail"] and PRIVATE not in refused.text
    with closing(sqlite3.connect(tmp_path / "workspace-sessions.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM demo_report_links").fetchone() == (0,)

    # Removing the sentence by hand doesn't help. The rest was written from the same records.
    trimmed = read(
        client.put(
            "/api/pre-session-insights",
            json=link_request(maya, report)
            | {"reviewed_sections": {"mood": [], "carry_forward": []}},
        )
    )
    assert client.post(LINK, json=link_request(maya, trimmed)).status_code == 409

    # The labelled sample can still be shared, and has nothing of theirs in it.
    sample = f"/api/pre-session-samples/{maya.id}"
    revision = read(client.post(sample))["brief"]["revision"]
    body = {"expected_revision": revision, "previous_link_id": None, "include_note": False}
    shared = read(open_report(echo, read(client.post(f"{sample}/link", json=body), 201)["url"]))
    assert PRIVATE not in json.dumps(shared) and "simulated" not in shared


def test_breathing_on_the_day_of_the_session_reaches_neither_the_report_nor_a_link(echo):
    """The report starts after the session, and nobody knows whether this breathing did."""
    client = echo.first
    maya, actions = started(client)
    practise(client, actions, day="2027-01-04")
    read(client.post(f"{CYCLE}/simulate"))
    assert len(records(client, actions)["practice"]) == 4
    report = write_report(client, maya)
    assert PRIVATE not in json.dumps(report)
    made = read(client.post(LINK, json=link_request(maya, report)), 201)
    assert PRIVATE not in json.dumps(read(open_report(echo, made["url"])))


def test_numbers_that_are_not_in_the_script_are_not_shared_either(site):  # noqa: F811
    maya, actions = started(site.first)
    check_in(site.first, actions, score=2)
    read(site.first.post(f"{CYCLE}/simulate"))
    assert not link_state(site.first, maya, write_report(site.first, maya))["shareable"]

    with visitor(site.app) as second:
        maya, actions = started(second)
        amend(second, actions, mood_value=1)
        assert not link_state(second, maya, write_report(second, maya))["shareable"]
    with visitor(site.app) as third:
        maya, actions = started(third)
        practise(third, actions, notes=None, tension_before=9, tension_after=8)
        read(third.post(f"{CYCLE}/simulate"))
        assert not link_state(third, maya, write_report(third, maya))["shareable"]


def test_an_unfinished_check_in_of_their_own_is_not_shared(site):  # noqa: F811
    maya, actions = started(site.first)
    advance(site.first)
    base = f"/api/actions/{actions['record_mood']['id']}/entries"
    entry = read(site.first.post(f"{base}/today", json={"time_zone": ZONE, "adaptive": True}))
    scale = actions["record_mood"]["settings"]["configuration"]["scale"]["id"]
    values = entry["values"] | {"mood_value": 1, "scale_id": scale}
    body = {"values": values, "expected_revision": entry["revision"]}
    read(site.first.put(f"{base}/{entry['id']}/draft", json=body))
    read(site.first.post(f"{CYCLE}/simulate"))
    report = write_report(site.first, maya)
    assert any(action["in_progress"] for action in report["facts"]["actions"])
    assert not link_state(site.first, maya, report)["shareable"]


def test_another_sample_in_the_workspace_adds_nothing_to_the_link(site):  # noqa: F811
    """A to-do from any session counts in the report, so its typed task has to count here too."""
    client = site.first
    maya, _ = started(client)
    second = load_maya(client)
    second.actions[2] |= {"exact_task": PRIVATE, "title": "Call Priya Raman"}
    typed = approve(client, second)["todo"]
    # The newest sample is the one the controls follow, so go back to the reviewed one.
    services_of(site, client.headers["X-Moodi-Workspace"]).demo_cycle.start(maya.id, ZONE, maya.day)
    finish_todo(client, {"todo": typed}, note=None)
    read(client.post(f"{CYCLE}/simulate"))
    report = write_report(client, maya)
    assert "Call Priya Raman" in json.dumps(report["facts"])
    assert not link_state(client, maya, report)["shareable"]


def test_a_plan_the_guest_reworded_is_not_shared(site):  # noqa: F811
    client = site.first
    open_workspace(client)
    maya = load_maya(client)
    maya.actions[2] |= {"exact_task": PRIVATE, "title": "Call Priya Raman"}
    approve(client, maya)
    read(client.post(f"{CYCLE}/simulate"))
    report = write_report(client, maya)
    assert "Call Priya Raman" in json.dumps(report["facts"])
    assert not link_state(client, maya, report)["shareable"]
    assert client.post(LINK, json=link_request(maya, report)).status_code == 409


def test_a_summary_the_guest_reworded_is_not_shared(site):  # noqa: F811
    client = site.first
    open_workspace(client)
    maya = load_maya(client)
    approve(client, maya)
    first, *rest = [
        {"item_id": item["item_id"], "disposition": "retained", "displayed_text": item["text"]}
        for section in maya.draft["result"]["sections"]
        for item in section["bullets"]
    ]
    items = [first | {"disposition": "edited", "displayed_text": PRIVATE}, *rest]
    read(client.put(f"{maya.base}/insights/review", json=maya.keys | {"items": items}))
    read(client.post(f"{CYCLE}/simulate"))
    report = write_report(client, maya)
    assert not link_state(client, maya, report)["shareable"]
    assert client.post(LINK, json=link_request(maya, report)).status_code == 409


@pytest.mark.parametrize(
    "note",
    [
        "Lunch outside helped",
        "Lunch outside helped.",
        "lunch outside helped",
        "About a five. Lunch outside helped.",
    ],
)
def test_the_scripted_check_in_is_shared_with_the_same_report(echo, note):
    client = echo.first
    maya, actions = started(client)
    check_in(client, actions, note=note)
    read(client.post(f"{CYCLE}/simulate"))
    report = write_report(client, maya)
    assert link_state(client, maya, report) == {"shareable": True, "link": None}
    made = read(client.post(LINK, json=link_request(maya, report)), 201)
    shared = read(open_report(echo, made["url"]))
    assert shared["facts"] == report["facts"] and shared["simulated"] is True
    # This model repeats everything, so what it repeats is what it was given: the script.
    points = {section["key"]: section["points"] for section in shared["sections"]}
    assert note.casefold() in points["mood"][0].casefold()
    state = link_state(client, maya, report)
    assert state["shareable"] and state["link"]["link_id"] == made["link_id"]


def test_a_week_with_no_check_in_first_is_shared(site):  # noqa: F811
    maya, _ = started(site.first)
    read(site.first.post(f"{CYCLE}/simulate"))
    assert link_state(site.first, maya, write_report(site.first, maya))["shareable"]


def test_a_link_made_earlier_never_picks_up_what_was_logged_later(echo):
    maya, actions, report = finished(echo, echo.first)
    made = read(echo.first.post(LINK, json=link_request(maya, report)), 201)
    before = read(open_report(echo, made["url"]))
    amend(echo.first, actions, context=PRIVATE)
    later = write_report(echo.first, maya)
    state = link_state(echo.first, maya, later)
    assert not state["shareable"] and state["link"]["link_id"] == made["link_id"]
    assert read(open_report(echo, made["url"])) == before and PRIVATE not in json.dumps(before)


def test_evidence_the_script_does_not_know_is_refused(site):  # noqa: F811
    """A field added to the report later is private until it is added to the script as well."""
    maya, _, _ = finished(site, site.first)
    services = services_of(site, site.first.headers["X-Moodi-Workspace"])
    session = services.session_insights_service.load_completed(UUID(maya.id)).result
    request = PreSessionRequest.model_validate(request_for(maya))
    _, evidence = services.pre_session_insights_service.load_with_evidence(request)
    assert {item["kind"] for item in evidence} == {
        "reviewed_recap",
        "check_in",
        "calculated_mood",
        "practice",
        "todo_outcome",
    }
    for item in evidence:
        assert is_scripted(item, session)
        assert not is_scripted(item | {"new_field": PRIVATE}, session)
    assert not is_scripted({"id": "x", "kind": "something_new"}, session)
