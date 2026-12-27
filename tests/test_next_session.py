"""The next session is offered only when the therapist names it and the client plainly agrees."""

from datetime import date

import pytest

from app.schemas.session_insights import NextSession
from app.services.next_session import agreed_in_summary, verified_next_session

# A Sunday, the day of Maya's session in the user's own test.
SESSION = date(2026, 12, 27)
JAN_3 = date(2027, 1, 3)
POINT = "Meet Sunday, January 3, 2027, at 4 p.m."


def check(turns, day=JAN_3, at="16:00", *, cite=None, excerpt=None, session=SESSION, points=None):
    """`turns` are "T: …" and "C: …" lines, all cited unless `cite` picks some.

    The summary says exactly what was proposed unless `points` differ, so a refusal comes from the
    transcript alone.
    """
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
    said = (
        points if points is not None else [f"Meet {day:%A}, {day:%B} {day.day}, {day.year}, {at}"]
    )
    found = verified_next_session(proposal, segments, session, said)
    return (found.date.isoformat(), found.time) if found else None


MAYA = [
    "T: We'll meet again on Sunday, January 3, at four in the afternoon. Does that still work?",
    "C: It does. At least this time we won't be starting from nothing.",
    "T: Exactly. Take care, Maya.",
    "C: Thank you. I'm still tired, but I know what I'm doing this week.",
]


def test_maya_gets_the_exact_day_and_time():
    assert check(MAYA, cite=["S1", "S2"], points=[POINT]) == ("2027-01-03", "16:00")
    # The reply counts even when only the proposal was cited.
    assert check(MAYA, cite=["S1"], points=[POINT]) == ("2027-01-03", "16:00")


@pytest.mark.parametrize(
    ("turns", "day", "at"),
    [
        (["T: Could we meet Sunday at 4 pm?", "C: Yes."], JAN_3, "16:00"),
        (["T: See you Sunday at 4 pm.", "C: Sounds good. Thank you."], JAN_3, "16:00"),
        (["T: See you Sunday at 4 pm.", "C: See you then."], JAN_3, "16:00"),
        (["T: So we'll meet next Sunday. Is 4 pm okay?", "C: Yes, 4 pm is good."], JAN_3, "16:00"),
        (["T: Can we meet same time next week, 4 p.m.?", "C: Perfect, thanks."], JAN_3, "16:00"),
        (
            ["T: Our next session is Tuesday the 5th at 16:00.", "C: Okay, great."],
            date(2027, 1, 5),
            "16:00",
        ),
        (
            ["T: Shall we meet on the third of May at half past two in the afternoon?", "C: Sure."],
            date(2027, 5, 3),
            "14:30",
        ),
        # The client asked first. The therapist's own words and the last yes settle it.
        (
            [
                "C: Can we do Thursday at 5 pm?",
                "T: Good. See you Thursday at 5 pm.",
                "C: See you then.",
            ],
            date(2026, 12, 31),
            "17:00",
        ),
        # Said again before leaving.
        (
            ["T: See you Sunday at 4 pm.", "C: Great.", "T: Take care. See you Sunday."],
            JAN_3,
            "16:00",
        ),
    ],
)
def test_a_plain_agreement_to_meet_is_offered(turns, day, at):
    assert check(turns, day, at) == (day.isoformat(), at)


@pytest.mark.parametrize(
    "turns",
    [
        ["T: See you next Sunday at four?", "C: Yes, that works."],
        ["T: We'll meet Sunday around 4 pm.", "C: Sure."],
        ["T: Shall we meet Sunday?", "C: Sunday is good."],
        # The time heard is not the time returned.
        ["T: We'll meet Sunday at 5 pm.", "C: Yes, see you then."],
        ["T: We'll meet Sunday at 4 pm.", "C: Yes, 5 pm is good."],
    ],
)
def test_a_clear_day_without_a_clear_time_leaves_the_time_open(turns):
    assert check(turns) == ("2027-01-03", None)


NOT_THIS_MEETING = [
    # Found by review. The model could propose Sunday at 4 pm for each of these.
    ["T: Try the breathing exercise Sunday at 4 pm.", "C: Okay."],
    ["T: When will you send that email to your manager?", "C: Sunday at 4 pm works for me."],
    ["T: Is your next appointment with the dentist Sunday at 4 pm?", "C: Yes."],
    # The same mistakes in other words.
    ["T: Sunday at 4 pm?", "C: Yes."],
    ["T: Is your next appointment Sunday at 4 pm?", "C: Yes."],
    ["T: Is your next session with your trainer Sunday at 4 pm?", "C: Yes."],
    ["T: Will you meet your sister Sunday at 4 pm?", "C: Yes."],
    ["T: Can you meet Sunday at 4 pm?", "C: Yes."],
    ["T: We'll meet your manager Sunday at 4 pm.", "C: Okay."],
    ["T: Before we meet, try it Sunday at 4 pm.", "C: Okay."],
    ["T: Did she write “we'll meet Sunday at 4 pm”?", "C: Yes."],
    ["T: What did your sister say?", "C: We'll meet Sunday at 4 pm.", "T: Good."],
    ["T: How would you ask him?", "C: Could we meet Sunday at 4 pm?", "T: Great."],
    # The yes answers another question.
    ["T: We'll meet Sunday at 4 pm. Will you email your manager?", "C: Yes."],
    ["T: See you Sunday at 4 pm, and you'll email your manager.", "C: Okay."],
]
NOT_AGREED = [
    # Found by review.
    ["T: Could we meet Sunday at 4 pm?", "C: Yes, actually I don't think I can."],
    ["T: Could we meet Sunday at 4 pm?", "C: Yes, but pending my boss’s approval."],
    # A condition or a doubt, in the same sentence, the next one, or a second segment.
    ["T: Could we meet Sunday at 4 pm?", "C: Yes. My boss has to approve it."],
    ["T: Could we meet Sunday at 4 pm?", "C: Yes… I still need to ask at work."],
    ["T: Could we meet Sunday at 4 pm?", "C: Yes.", "C: Actually, I don't think I can."],
    ["T: Could we meet Sunday at 4 pm?", "C: Yes, if my boss lets me."],
    ["T: Could we meet Sunday at 4 pm?", "C: Yes, that could work."],
    ["T: Could we meet Sunday at 4 pm?", "C: Yes, that may work."],
    ["T: Could we meet Sunday at 4 pm?", "C: Yes, probably."],
    ["T: Could we meet Sunday at 4 pm?", "C: Yes, I think so."],
    ["T: Could we meet Sunday at 4 pm?", "C: Yes, does Monday work?"],
    ["T: Could we meet Sunday at 4 pm?", "C: Yes. We won't be starting from home though."],
    ["T: Could we meet Sunday at 4 pm?", "C: Good. If anything changes, I'll let you know."],
    ["T: Could we meet Sunday at 4 pm?", "C: Let me check my calendar and get back to you."],
    ["T: Could we meet Sunday at 4 pm?", "C: No, I can't."],
    ["T: Could we meet Sunday at 4 pm?", "C: That doesn't work for me."],
    ["T: Could we meet Sunday at 4 pm?", "C: My mother called about the flat."],
    ["T: Could we meet Sunday at 4 pm?", "C: Sunday."],
    ["T: Could we meet Sunday at 4 pm?"],
    ["T: Could we meet Sunday at 4 pm?", "T: Yes."],
    # The therapist leaves it open.
    ["T: We may meet Sunday at 4 pm.", "C: Okay."],
    ["T: We could meet Sunday at 4 pm.", "C: Okay."],
    ["T: Maybe we'll meet Sunday at 4 pm.", "C: Yes."],
    ["T: Let's pencil in that we meet Sunday at 4 pm.", "C: Okay."],
    ["T: We can't meet Sunday at 4 pm.", "C: Okay."],
    ["T: We'll meet Sunday at 4 pm.", "T: I still have to book the room.", "C: Okay."],
    ["T: I have to check the room.", "T: We'll meet Sunday at 4 pm.", "C: Okay."],
    ["T: We'll meet Sunday or Monday at 4 pm.", "C: Yes."],
    ["T: We'll meet Sunday at 4 pm London time.", "C: Yes."],
    ["T: We'll meet again soon.", "C: Yes."],
]
CHANGED = [
    ["T: We'll meet Sunday at 4 pm.", "C: Monday is good."],
    ["T: We'll meet Sunday at 4 pm.", "C: Yes.", "T: Actually, I'm away.", "C: Okay."],
    ["T: We'll meet Sunday at 4 pm.", "C: Yes.", "T: Monday is better for me.", "C: Okay."],
    ["T: We'll meet Sunday at 4 pm.", "C: Yes.", "T: Let's say 5 pm.", "C: Okay."],
    ["T: We'll meet Sunday at 4 pm.", "C: Yes.", "T: Great.", "C: Oh, I can't make it."],
    ["T: We'll meet Sunday at 4 pm.", "C: Yes.", "T: Great.", "C: If my boss agrees."],
    ["T: We'll meet Sunday at 4 pm.", "C: Yes.", "T: Great.", "C: Hm, no. I work that day."],
    ["T: We'll meet Sunday at 4 pm.", "C: Yes.", "T: We'll meet Monday at 4 pm.", "C: Yes."],
]


@pytest.mark.parametrize("turns", [*NOT_THIS_MEETING, *NOT_AGREED, *CHANGED])
def test_anything_less_than_a_plain_agreement_offers_nothing(turns):
    whole = [f"S{index}" for index in range(1, len(turns) + 1)]
    for cited in (whole, whole[:2], whole[:1], whole[-1:]):
        # The summary repeating the model's mistake proves nothing either.
        for points in ([POINT], ["How the breathing went."], []):
            assert check(turns, cite=cited, points=points) is None


def test_the_day_has_to_be_the_one_that_was_said():
    assert check(MAYA, date(2027, 1, 4), cite=["S1", "S2"]) is None
    slip = ["T: We'll meet Sunday, January 4, at 4 pm.", "C: Yes."]
    assert check(slip, date(2027, 1, 4)) is None and check(slip) is None
    # A Monday session: "next Thursday" is three days away for some people and ten for others.
    monday = date(2027, 1, 4)
    for day in (date(2027, 1, 7), date(2027, 1, 14)):
        said = ["T: We'll meet next Thursday at 4 pm.", "C: Yes."]
        assert check(said, day, session=monday) is None
    # "In two weeks" came earlier, so a bare Thursday is not this one.
    thursday = [
        *("T: I'm away, so we would meet in two weeks.", "C: Okay."),
        *("T: We'll meet Thursday at 4 pm.", "C: Yes."),
    ]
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


OFFER = NextSession(date=JAN_3, time="16:00", source_excerpt="x", source_ids=["S1"])


@pytest.mark.parametrize(
    ("points", "expected"),
    [
        ([POINT], "16:00"),
        (["How Tuesday's call with your manager went.", POINT], "16:00"),
        (["Meet Sunday, January 3, at 4 pm, online."], "16:00"),
        (["Meet with your therapist on Sunday, January 3, at 4 pm."], "16:00"),
        (["Your next session is on Sunday, January 3, at 4 pm."], "16:00"),
        # The summary gives the day and no matching time, so the patient chooses it.
        (["Meet Sunday, January 3."], None),
        (["Meet Sunday, January 3, at 5 p.m."], None),
        # The summary has to say it, and nothing in it may say something else.
        ([], "gone"),
        (["Your mood through the week."], "gone"),
        (["Meet again soon."], "gone"),
        (["Meet Monday, January 4, at 4 p.m."], "gone"),
        ([POINT, "Our session may move to Monday, January 4."], "gone"),
        (["Maybe meet Sunday, January 3, at 4 p.m."], "gone"),
        (["Meet your sister on Sunday, January 3, at 4 p.m."], "gone"),
        (["Meet one friend on Sunday, January 3, at 4 p.m."], "gone"),
        (["Meet Sunday, January 3, at 4 p.m. with your sister."], "gone"),
        (["Dentist appointment on Sunday, January 3, at 4 p.m."], "gone"),
        (["Email your manager on Sunday, January 3, at 4 p.m."], "gone"),
    ],
)
def test_the_summary_with_the_patients_edits_has_to_say_the_same(points, expected):
    found = agreed_in_summary(OFFER, points, SESSION)
    assert (found.time if found else "gone") == expected
