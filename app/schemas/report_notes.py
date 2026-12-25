from pydantic import Field

from app.schemas.session_insights import StrictModel


class ReportNoteSummary(StrictModel):
    text: str = Field(min_length=1, max_length=360, pattern=r"\S")
