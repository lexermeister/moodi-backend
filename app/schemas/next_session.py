from datetime import date
from typing import Literal

from app.schemas.session_insights import StrictModel


class NextSessionOffer(StrictModel):
    """A day the session settled, for the patient to confirm. A null time was not clear."""

    draft_id: str
    date: date
    time: str | None


class NextSessionAnswer(StrictModel):
    draft_id: str
    answer: Literal["confirmed", "dismissed"]
