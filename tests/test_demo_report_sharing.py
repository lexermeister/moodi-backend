"""A report link opens exactly the report the presenter sees, whatever they logged in Maya's week.

The words and numbers are theirs to choose. Where the records come from is not: every session behind
the report has to be one this server wrote.
"""

import json
from datetime import timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.services.recording_storage import DEMO_SESSION_SUFFIX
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
    maya_workspace,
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
OWN = "Rode my bike along the canal and called Aunt Iris"
PARAPHRASED = "You went cycling along the canal and called a relative."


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
        given.sort(key=lambda text: OWN not in text)
        for section in reply.output_parsed.sections:
            if section.key == "mood":
                section.text = " ".join(dict.fromkeys(given))[:600]
        for point, text in zip(reply.output_parsed.discussion, given, strict=False):
            point.text = text[:200]
        return reply

    site.provider.responses.parse = repeat
    return site


def write_report(client, maya):
    return read(client.post("/api/pre-session-insights", json=request_for(maya)))


def edit_report(client, maya, report, **sections):
    edits = link_request(maya, report) | {"reviewed_sections": sections}
    return read(client.put("/api/pre-session-insights", json=edits))


def link_state(client, maya, report):
    return read(client.get(LINK, params=link_request(maya, report)))


def displayed(report):
    """Everything the app shows of a report. A link may hold this and nothing more."""
    return {
        "period_start": report["period_start"],
        "period_end": report["period_end"],
        "facts": report["facts"] | {"time_zone": "UTC"},
        "sections": [
            {
                "key": section["key"],
                "points": report["reviewed_sections"].get(
                    section["key"], section["bullets"] or [section["text"]]
                ),
            }
            for section in report["sections"]
        ],
        "note": None,
        "simulated": True,
    }


def share(site, client, maya, report):  # noqa: F811
    """Confirm the link, then open it as someone with no workspace at all."""
    assert link_state(client, maya, report)["shareable"]
    made = read(client.post(LINK, json=link_request(maya, report)), 201)
    assert link_state(client, maya, report)["link"] == {
        "link_id": made["link_id"],
        "expires_at": made["expires_at"],
        "current": True,
    }
    shared = read(open_report(site, made["url"]))
    assert shared == displayed(report)
    return shared, made


def refuse(client, maya, report):
    assert link_state(client, maya, report) == {"shareable": False, "link": None}
    refused = client.post(LINK, json=link_request(maya, report))
    assert refused.status_code == 404 and OWN not in refused.text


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
        "notes": OWN,
        "timer_elapsed_seconds": 300,
        "timer_used": True,
        "current_step": "review",
        "action_revision": action["revision"],
        "expected_revision": 0,
    }
    path = f"/api/actions/{action['id']}/practice-attempts/{uuid4()}"
    read(client.put(path, json=attempt | changes))


def finish_todo(client, actions, note=OWN):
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
    "check-in note": lambda client, actions: check_in(client, actions, note=OWN),
    "feeling": lambda client, actions: check_in(client, actions, custom_feeling=OWN),
    "thoughts": lambda client, actions: check_in(client, actions, thoughts=OWN),
    "what they did": lambda client, actions: check_in(client, actions, actions_taken=OWN),
    "note for the session": lambda client, actions: check_in(client, actions, session_note=OWN),
    "answer to a question": lambda client, actions: check_in(
        client, actions, reflection_answers=[{"answer": OWN}]
    ),
    "breathing note": practise,
    "to-do note": finish_todo,
    "edited simulated entry": lambda client, actions: amend(client, actions, context=OWN),
}
own_words = pytest.mark.parametrize("name", OWN_WORDS)


@own_words
def test_a_report_that_repeats_the_presenters_words_is_shared_as_it_is(echo, name):
    maya, actions = started(echo.first)
    OWN_WORDS[name](echo.first, actions)
    read(echo.first.post(f"{CYCLE}/simulate"))
    report = write_report(echo.first, maya)
    assert any(OWN in section["text"] for section in report["sections"])
    shared, _ = share(echo, echo.first, maya, report)
    assert OWN in json.dumps(shared["sections"])


@own_words
def test_words_the_report_does_not_show_stay_out_of_the_link(site, name):  # noqa: F811
    """This model paraphrases selected check-ins. The app shows the exact finished to-do note."""
    maya, actions = started(site.first)
    OWN_WORDS[name](site.first, actions)
    read(site.first.post(f"{CYCLE}/simulate"))
    report = write_report(site.first, maya)
    for container in (report, share(site, site.first, maya, report)[0]):
        body = json.dumps(container)
        assert (OWN in body) == (name == "to-do note")
        assert (PARAPHRASED in body) == (name in ("check-in note", "edited simulated entry"))


@pytest.mark.parametrize("score", [0, 7, 10])
def test_the_presenters_own_score_reaches_the_therapist(site, score):  # noqa: F811
    maya, actions = started(site.first)
    check_in(site.first, actions, score=score, note=OWN)
    read(site.first.post(f"{CYCLE}/simulate"))
    shared, _ = share(site, site.first, maya, write_report(site.first, maya))
    [mood] = shared["facts"]["metrics"]
    assert mood["ratings"][0] == {"day": "2027-01-04", "value": score}
    assert PARAPHRASED in json.dumps(shared["sections"])
    assert OWN not in json.dumps(shared["sections"])
    # Their own time zone is real, and the report never shows it.
    assert ZONE not in json.dumps(shared)


def test_breathing_on_the_day_of_the_session_reaches_neither_the_report_nor_a_link(echo):
    """The report starts after the session, and nobody knows whether this breathing did."""
    maya, actions = started(echo.first)
    practise(echo.first, actions, day="2027-01-04")
    read(echo.first.post(f"{CYCLE}/simulate"))
    assert len(records(echo.first, actions)["practice"]) == 4
    report = write_report(echo.first, maya)
    assert OWN not in json.dumps(report)
    share(echo, echo.first, maya, report)


def test_a_check_in_left_open_is_shared_as_in_progress(site):  # noqa: F811
    maya, actions = started(site.first)
    advance(site.first)
    base = f"/api/actions/{actions['record_mood']['id']}/entries"
    entry = read(site.first.post(f"{base}/today", json={"time_zone": ZONE, "adaptive": True}))
    scale = actions["record_mood"]["settings"]["configuration"]["scale"]["id"]
    values = entry["values"] | {"mood_value": 1, "scale_id": scale, "context": OWN}
    body = {"values": values, "expected_revision": entry["revision"]}
    read(site.first.put(f"{base}/{entry['id']}/draft", json=body))
    read(site.first.post(f"{CYCLE}/simulate"))
    shared, _ = share(site, site.first, maya, write_report(site.first, maya))
    assert [row["in_progress"] for row in shared["facts"]["actions"]].count(True) == 1
    assert OWN not in json.dumps(shared), "What they have not saved is only said to be in progress"


def test_an_edited_plan_and_summary_are_shared_in_the_report_and_still_not_as_a_plan(
    site,  # noqa: F811
):
    client = site.first
    open_workspace(client)
    maya = load_maya(client)
    maya.actions[2] |= {"exact_task": OWN, "title": "Call Aunt Iris"}
    actions = approve(client, maya)
    first, *rest = [
        {"item_id": item["item_id"], "disposition": "retained", "displayed_text": item["text"]}
        for section in maya.draft["result"]["sections"]
        for item in section["bullets"]
    ]
    items = [first | {"disposition": "edited", "displayed_text": OWN}, *rest]
    read(client.put(f"{maya.base}/insights/review", json=maya.keys | {"items": items}))
    mood = actions["record_mood"]
    moved = {
        "schedule": mood["schedule"] | {"time": "20:30"},
        "expected_revision": mood["revision"],
    }
    read(client.put(f"/api/actions/{mood['id']}/action-schedule", json=moved))
    read(client.post(f"{CYCLE}/simulate"))
    shared, _ = share(site, client, maya, write_report(client, maya))
    assert "Call Aunt Iris" in [row["title"] for row in shared["facts"]["actions"]]

    # The plan has a link of its own, for a therapist's approval. Its rules are as strict as before.
    review = read(client.get(f"{maya.base}/therapist-review"))
    assert review["blocker"] == "private_text"
    plan_link = {"version": "0" * 64, "link_id": None}
    assert client.post(f"{maya.base}/therapist-review", json=plan_link).status_code == 409


def test_a_report_the_presenter_edited_is_shared_with_their_edits(site):  # noqa: F811
    maya, _, report = finished(site, site.first)
    edited = edit_report(site.first, maya, report, mood=[OWN, "Better than I thought."])
    edited = edit_report(
        site.first, maya, edited, mood=edited["reviewed_sections"]["mood"], carry_forward=[]
    )
    shared, _ = share(site, site.first, maya, edited)
    points = {section["key"]: section["points"] for section in shared["sections"]}
    assert points["mood"] == [OWN, "Better than I thought."] and points["carry_forward"] == []
    # What they replaced or removed is gone from the link too.
    assert "Your days varied" not in json.dumps(shared)
    assert "easier days" not in json.dumps(shared)


def test_a_week_with_no_check_in_first_is_shared(site):  # noqa: F811
    maya, _ = started(site.first)
    read(site.first.post(f"{CYCLE}/simulate"))
    share(site, site.first, maya, write_report(site.first, maya))


def test_only_the_exact_report_on_screen_is_shared(echo):
    maya, actions, report = finished(echo, echo.first)
    before, made = share(echo, echo.first, maya, report)
    edited = edit_report(echo.first, maya, report, mood=[OWN])
    for stale in (link_request(maya, report), link_request(maya, edited, brief_id="0" * 64)):
        assert echo.first.post(LINK, json=stale).status_code == 409
        assert echo.first.get(LINK, params=stale).status_code == 409

    # The link already sent out keeps showing what it was made from, and the app can say so.
    state = link_state(echo.first, maya, edited)
    assert state["shareable"] and state["link"]["link_id"] == made["link_id"]
    assert state["link"]["current"] is False
    assert read(open_report(echo, made["url"])) == before

    # A record that changed makes a new report necessary.
    amend(echo.first, actions, context=OWN)
    assert echo.first.post(LINK, json=link_request(maya, edited)).status_code == 409
    share(echo, echo.first, maya, write_report(echo.first, maya))
    assert open_report(echo, made["url"]).status_code == 404


def test_a_report_with_another_fictional_session_in_it_is_shared(site):  # noqa: F811
    """A to-do from any session counts in the report, and this one is the server's own as well."""
    client = site.first
    maya, second = with_second_session(site)
    report = write_report(client, maya)
    assert "Call Aunt Iris" in json.dumps(report["facts"]) and second.id != maya.id
    share(site, client, maya, report)


def with_second_session(site):  # noqa: F811
    """Maya's finished week, with a to-do in its report that was agreed in another session."""
    client = site.first
    maya, _ = started(client)
    second = load_maya(client)
    second.actions[2] |= {"exact_task": OWN, "title": "Call Aunt Iris"}
    typed = approve(client, second)["todo"]
    # The newest sample is the one the controls follow, so go back to the reviewed one.
    services_of(site, maya_workspace(site)).demo_cycle.start(maya.id, ZONE, maya.day)
    finish_todo(client, {"todo": typed}, note=None)
    read(client.post(f"{CYCLE}/simulate"))
    return maya, second


@pytest.mark.parametrize("which", ["the report's own session", "another session in the report"])
@pytest.mark.parametrize("change", ["transcribed", "no transcript", "uploaded", "deleted"])
def test_a_session_this_server_did_not_write_keeps_the_report_private(
    site,  # noqa: F811
    which,
    change,
):
    client = site.first
    maya, second = with_second_session(site)
    report = write_report(client, maya)
    link = read(client.post(LINK, json=link_request(maya, report)), 201)
    read(client.delete(f"{LINK}/{link['link_id']}"), 204)

    directory = services_of(site, maya_workspace(site)).directory
    session = maya if which.startswith("the report") else second
    transcript = directory / f"{session.id}.transcript.json"
    marker = directory / f"{session.id}{DEMO_SESSION_SUFFIX}"
    if change == "transcribed":
        stored = json.loads(transcript.read_text())
        transcript.write_text(json.dumps(stored | {"model": "gpt-4o-transcribe-diarize"}))
    elif change == "no transcript":
        transcript.unlink()
    elif change == "uploaded":
        marker.rename(directory / f"{session.id}.wav")
    else:
        marker.unlink()
    refuse(client, maya, report)


def test_another_workspace_can_neither_share_nor_revoke_the_report(site):  # noqa: F811
    maya, _, report = finished(site, site.first)
    _, made = share(site, site.first, maya, report)
    with visitor(site.app) as other:
        finished(site, other)
        refuse(other, maya, report)
        read(other.delete(f"{LINK}/{made['link_id']}"), 204)
        # Naming the first workspace doesn't help without its cookie.
        named = {"X-Moodi-Workspace": maya_workspace(site)}
        for answer in (
            other.post(LINK, json=link_request(maya, report), headers=named),
            other.delete(f"{LINK}/{made['link_id']}", headers=named),
        ):
            assert answer.status_code == 409 and "workspace" in answer.json()["detail"]
    assert visitor(site.app).post(LINK, json=link_request(maya, report)).status_code == 401
    read(open_report(site, made["url"]))
