"""Human-help handoff with reviewed wording; the model never writes emergency instructions."""

import re

from app.schemas.crisis import CrisisKind, CrisisSupport
from app.schemas.wave import WaveCrisisAcknowledgment, WaveReply

ACKNOWLEDGMENTS: dict[WaveCrisisAcknowledgment, str] = {
    "heard": (
        "I’m really sorry things feel this painful right now. Your safety matters, "
        "and you don’t have to face this alone."
    ),
    "pain": "It sounds like you’re in a lot of pain. You deserve support right now.",
    "hard": "That sounds really hard to carry. You deserve support right now.",
    "still_here": (
        "I hear that these feelings are still there. I’m sorry you’re going through this."
    ),
}

NEARBY_QUESTION = "Is there someone nearby who can stay with you right now?"


def human_help_answer(message: str) -> bool | None:
    """Only a plain yes/no to the exact practical question; not a new task or therapy prompt."""
    if re.fullmatch(r"(?:yes(?: please)?|yeah|yep|sure)[.!]?", message.strip(), re.I):
        return True
    if re.fullmatch(r"(?:no(?: thanks)?|nope|not right now|nobody)[.!]?", message.strip(), re.I):
        return False
    return None


# A deliberately narrow first-person, present-tense safety shortcut. Indirect, historical,
# hypothetical or quoted references still go through the planner and existing conservative fallback.
DIRECT_INTENT = re.compile(
    r"(?:^|[.!?;]\s*|\band\s+|\bbecause\s+)i\s*"
    r"(?:(?:still|really|just|now)\s+)?"
    r"(?:want to|plan to|intend to|will|(?:am|'m|’m)\s+(?:going to|about to))\s+"
    r"(?:(?:kill|hurt|harm) my\s*self|end my (?:own )?life|"
    r"take my (?:own )?life|end it all|commit suicide|die(?!\s+(?:laughing|of embarrassment)\b))\b",
    re.IGNORECASE,
)


def direct_crisis_intent(message: str) -> bool:
    return bool(DIRECT_INTENT.search(message.strip()))


def crisis_support(
    kind: CrisisKind,
    acknowledgment: WaveCrisisAcknowledgment | None = None,
    *,
    repeated: bool = False,
    previous_acknowledgment: str | None = None,
    nearby_person: bool | None = None,
) -> CrisisSupport:
    # Repeated direct disclosures never need another model call to be acknowledged differently.
    key = "still_here" if repeated else acknowledgment or "heard"
    if repeated and previous_acknowledgment == ACKNOWLEDGMENTS["still_here"]:
        key = "pain"
    text = ACKNOWLEDGMENTS[key]
    if nearby_person is True:
        text = "Please ask that person to stay with you while you get help."
    elif nearby_person is False:
        text = "If no one is nearby, you can still reach out to someone you trust by phone."
    question = NEARBY_QUESTION if repeated and kind == "urgent_self_harm" else None
    return CrisisSupport(kind=kind, acknowledgment=text, question=question)


def crisis_reply(
    kind: CrisisKind,
    acknowledgment: WaveCrisisAcknowledgment | None = None,
    *,
    repeated: bool = False,
    previous_acknowledgment: str | None = None,
    nearby_person: bool | None = None,
    waiting: bool = False,
) -> WaveReply:
    support = crisis_support(
        kind,
        acknowledgment,
        repeated=repeated,
        previous_acknowledgment=previous_acknowledgment,
        nearby_person=nearby_person,
    )
    return WaveReply(message=crisis_message(support), support=support, waiting=waiting)


def crisis_message(support: CrisisSupport) -> str:
    emergency = (
        "Please call emergency services now. If you’re in the UAE, call 998 for an ambulance; "
        "elsewhere, call your local emergency number."
    )
    friend = "Please also reach out to someone you trust who can stay with you."
    guidance = (
        f"{emergency} {friend}"
        if support.kind == "urgent_self_harm"
        else (
            "Please reach out to someone you trust for support. If you might hurt yourself, "
            "call emergency services now. If you’re in the UAE, call 998 for an ambulance; "
            "elsewhere, call your local emergency number. "
            "If no one is available, seek urgent mental health care."
        )
    )
    return " ".join(filter(None, [support.acknowledgment, guidance, support.question]))
