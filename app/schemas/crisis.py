from typing import Literal

from pydantic import Field

from app.schemas.session_insights import StrictModel

type CrisisKind = Literal["self_harm", "urgent_self_harm"]


class CrisisSupport(StrictModel):
    kind: CrisisKind
    acknowledgment: str
    question: str | None = Field(default=None, exclude_if=lambda value: value is None)


# Compatibility with previously saved mood check-ins and clients displaying plain text.
LEGACY_CRISIS_MESSAGES: dict[CrisisKind, str] = {
    "self_harm": (
        "I'm glad you told me. Please contact a trusted friend or family member. "
        "If nobody is available, seek urgent mental health care. If you might hurt yourself, "
        "call emergency services now (UAE ambulance: 998)."
    ),
    "urgent_self_harm": (
        "I'm glad you told me. Call emergency services now (UAE ambulance: 998). "
        "Please also ask a trusted friend or family member to stay with you."
    ),
}


def legacy_crisis_kind(text: str | None) -> CrisisKind | None:
    return next((kind for kind, message in LEGACY_CRISIS_MESSAGES.items() if message == text), None)
