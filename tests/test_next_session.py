"""The next session is offered only when the transcript shows both people settling it."""

from datetime import date

import pytest

from app.schemas.session_insights import NextSession
from app.services.next_session import agreed_in_summary, verified_next_session

# A Sunday, the day of Maya's session in the user's own test.
SESSION = date(2026, 12, 27)
JAN_3 = date(2027, 1, 3)


def check(turns, day=JAN_3, at="16:00", *, cite=None, excerpt=None, session=SESSION, points=()):
    """`turns` are "T: …" and "C: …" lines. Every turn is cited unless `cite` picks some."""
    segments = [
        {
            "id": f"S{index}",
            "role": "therapist" if line.startswith("T: ") else "client",
            "text": line[3:],
        }
        for index, line in enumerate(turns, start=1)
    ]
    cited = cite or [segment["id"] for segment in segments]
    proposal = NextSession(
        date=day,
        time=at,
        source_excerpt=excerpt or next(item["text"] for item in segments if item["id"] == cited[0]),
        source_ids=cited,
    )
    found = verified_next_session(proposal, segments, session, points)
    return (found.date.isoformat(), found.time) if found else None


MAYA = [
    "T: We'll meet again on Sunday, January 3, at four in the afternoon. Does that still work?",
    "C: It does. At least this time we won't be starting from nothing.",
]


def test_maya_gets_the_exact_day_and_time():
    assert check(MAYA) == ("2027-01-03", "16:00")
    assert check(MAYA, points=["Meet Sunday, January 3, 2027, at 4 p.m."]) == (
        "2027-01-03",
        "16:00",
    )
    # The reply counts even when only the proposal was cited.
    assert check(MAYA, cite=["S1"]) == ("2027-01-03", "16:00")


@pytest.mark.parametrize(
    ("turns", "day", "at"),
    [
        (
            ["C: Can we do Thursday at 5 pm?", "T: Thursday at 5 works."],
            date(2026, 12, 31),
            "17:00",
        ),
        (["T: Same time next week, 4 p.m.?", "C: Yes, see you then."], JAN_3, "16:00"),
        (
            ["T: I can't do Friday. Saturday at 11 am?", "C: Saturday is good."],
            date(2027, 1, 2),
            "11:00",
        ),
        (
            [
                "T: Sunday at 3 pm?",
                "C: Could we make it 4 pm instead?",
                "T: 4 pm it is. See you Sunday.",
            ],
            JAN_3,
            "16:00",
        ),
        (
            ["T: Sunday at 4 pm?", "C: Yes, great. Is it the same room?", "T: It is."],
            JAN_3,
            "16:00",
        ),
        (
            ["T: Sunday at 4 pm?", "C: Yes.", "T: If you need to cancel the session, call."],
            JAN_3,
            "16:00",
        ),
        (
            ["T: Sunday at 4 pm?", "C: Good. If anything changes, I'll let you know."],
            JAN_3,
            "16:00",
        ),
        (
            [
                "T: See you Sunday at 4 pm.",
                "C: Great.",
                "T: Before our next session, try the breathing on Tuesday at 9 pm.",
                "C: And I'll email my manager on Wednesday.",
            ],
            JAN_3,
            "16:00",
        ),
        (["T: Tuesday the 5th at 16:00 then?", "C: Perfect."], date(2027, 1, 5), "16:00"),
        (
            [
                "T: See you Sunday at 4 pm, and you'll email your manager by Wednesday at noon.",
                "C: Sounds good.",
            ],
            JAN_3,
            "16:00",
        ),
    ],
)
def test_a_settled_day_and_time_is_offered(turns, day, at):
    assert check(turns, day, at) == (day.isoformat(), at)


@pytest.mark.parametrize(
    "turns",
    [
        ["T: See you next Sunday at four?", "C: Yes, that works."],
        ["T: Sunday around 4 pm?", "C: Sure."],
        ["T: Sunday at three or four in the afternoon?", "C: Yes, see you then."],
        ["T: Sunday at 4 pm London time?", "C: Yes."],
        ["T: Sunday at 4 pm Eastern?", "C: Yes."],
        ["T: Shall we say Sunday?", "C: Sunday is good."],
        # The time heard is not the time returned.
        ["T: Sunday at 5 pm?", "C: Yes, see you then."],
        ["T: Sunday at 4 pm?", "C: Could we do 5 pm?", "T: 5 pm is fine."],
    ],
)
def test_a_clear_day_without_a_clear_time_leaves_the_time_open(turns):
    assert check(turns) == ("2027-01-03", None)


@pytest.mark.parametrize(
    "turns",
    [
        ["T: Maybe Sunday at 4 pm?", "C: Yes, maybe."],
        ["T: Sunday at 4 pm?", "C: Let me check my calendar and get back to you."],
        ["T: Sunday at 4 pm?", "C: I think so, I'll let you know."],
        ["T: Sunday at 4 pm?", "C: Probably. I'm not sure yet."],
        ["T: Let's pencil in Sunday at 4 pm.", "C: Okay."],
        ["T: Sunday at 4 pm?", "C: No, I can't."],
        ["T: Sunday at 4 pm?", "C: That doesn't work for me."],
        ["T: Sunday at 4 pm?", "C: My mother called about the flat."],
        ["T: Sunday or Monday at 4 pm?", "C: Yes, either."],
        # Only one of them ever spoke about it.
        ["C: I could come on Sunday at 4 pm.", "C: Yes."],
        ["T: Sunday at 4 pm?"],
        # The day was named and then changed.
        ["T: Sunday at 4 pm?", "C: Monday is better.", "T: Monday it is."],
        ["T: See you Sunday at 4 pm.", "C: Great.", "T: Sorry, I can't make the session then."],
        ["T: See you Sunday at 4 pm.", "C: Great.", "C: Can we meet on Tuesday instead?"],
        ["T: We should book another session soon.", "C: Yes, let's."],
        # A question is not an answer, and an answer with a condition is not a yes.
        ["C: Can we meet again next week?", "T: Good. Sunday at 4 pm works?", "C: Let me check."],
        ["C: Can we meet again next week?", "T: Good. Sunday at 4 pm works?"],
        ["T: Sunday at 4 pm?", "C: Yes, if my boss lets me."],
        ["T: Sunday at 4 pm?", "C: I'll confirm if it works."],
        ["T: Sunday at 4 pm?", "C: Yes.", "T: Actually, Monday is better.", "C: Okay."],
    ],
)
def test_nothing_is_offered_without_a_settled_day(turns):
    cited = [f"S{index}" for index in range(1, min(len(turns), 2) + 1)]
    assert check(turns) is None
    assert check(turns, cite=cited) is None


def test_the_day_has_to_be_the_one_that_was_said():
    assert check(MAYA, date(2027, 1, 4)) is None
    assert check(["T: Sunday, January 4, at 4 pm?", "C: Yes."], date(2027, 1, 4)) is None
    assert check(["T: Sunday, January 4, at 4 pm?", "C: Yes."]) is None
    # A Monday session: "next Thursday" is three days away for some people and ten for others.
    monday = date(2027, 1, 4)
    for day in (date(2027, 1, 7), date(2027, 1, 14)):
        assert check(["T: Next Thursday at 4 pm?", "C: Yes."], day, session=monday) is None
    # "In two weeks" came earlier, so a bare Thursday is not this one.
    earlier = ["T: I'm away, so we would meet in two weeks.", "C: Okay."]
    thursday = [*earlier, "T: Thursday at 4 pm?", "C: Yes."]
    assert check(thursday, date(2027, 1, 7), session=monday, cite=["S3", "S4"]) is None


@pytest.mark.parametrize("day", [SESSION, date(2026, 12, 20), date(2028, 1, 3)])
def test_a_day_that_is_not_ahead_is_never_offered(day):
    assert check([f"T: We'll meet {day.isoformat()} at 4 pm.", "C: Yes."], day) is None


def test_a_session_without_a_date_needs_the_full_date():
    full = ["T: We'll meet on January 3, 2027, at 4 pm.", "C: Yes."]
    assert check(full, session=None) == ("2027-01-03", "16:00")
    assert check(MAYA, session=None) is None


def test_the_evidence_has_to_exist():
    assert check(MAYA, cite=["S1", "S9"], excerpt="We'll meet again") is None
    assert check(MAYA, excerpt="We'll meet again on Monday") is None


def test_the_summary_has_to_say_the_same():
    assert check(MAYA, points=["Meet Monday, January 4, at 4 p.m."]) is None
    assert check(MAYA, points=["Meet Sunday, January 3, at 5 p.m."]) == ("2027-01-03", None)
    # A point about something else does not matter.
    assert check(MAYA, points=["How Tuesday's call with your manager went."]) == (
        "2027-01-03",
        "16:00",
    )


OFFER = NextSession(date=JAN_3, time="16:00", source_excerpt="x", source_ids=["S1"])
POINT = "Meet Sunday, January 3, 2027, at 4 p.m."


@pytest.mark.parametrize(
    ("items", "expected"),
    [
        ([(POINT, POINT)], "16:00"),
        ([("Your mood through the week.", "Your mood through the week.")], "16:00"),
        ([(POINT, "Meet Sunday, January 3, at 4 pm, online.")], "16:00"),
        ([(POINT, "Meet Sunday, January 3.")], "16:00"),
        ([(POINT, "Meet Sunday, January 3, at 5 p.m.")], None),
        ([(POINT, None)], "gone"),
        ([(POINT, "Meet Monday, January 4, at 4 p.m.")], "gone"),
        ([(POINT, "Meet again soon.")], "gone"),
        ([(None, "Meet Tuesday, January 5.")], "gone"),
    ],
)
def test_the_patients_own_edits_decide_what_is_offered(items, expected):
    found = agreed_in_summary(OFFER, items, SESSION)
    assert (found.time if found else "gone") == expected
