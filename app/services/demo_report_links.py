"""A read-only link to the report made at the end of Maya's simulated week.

Unlike the canned sample in `pre_session_shares`, this shares the report the workspace generated, so
it can reflect a check-in the guest logged themself. It is offered only for the fictional week, only
after the guest confirms it, and only with wording this server wrote or generated.
"""

import re
import sqlite3
from hashlib import sha256
from secrets import token_urlsafe
from time import time
from uuid import UUID, uuid4

from starlette.datastructures import State

from app.schemas.demo_cycle import ReportLinkRequest, ReportLinkStatus
from app.schemas.pre_session_insights import PreSessionBrief, PreSessionRequest
from app.schemas.pre_session_sample import SharedPreSessionReport, SharedReportSection
from app.services.demo_week import TODO_NOTE
from app.services.pre_session_shares import (
    PreSessionShares,
    ReportChanged,
    ReportUnavailable,
    UnverifiedSampleText,
)
from app.services.therapist_reviews import LINK_SECONDS
from app.services.therapist_snapshot import ShareBlocked, load_snapshot


class DemoReportLinks:
    def __init__(self, shares: PreSessionShares) -> None:
        self.shares = shares
        with shares._transaction() as connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS demo_report_links (
                    workspace_id TEXT PRIMARY KEY
                        REFERENCES sessions(workspace_id) ON DELETE CASCADE,
                    link_id TEXT NOT NULL,
                    token_hash TEXT UNIQUE NOT NULL,
                    expires_at INTEGER NOT NULL,
                    snapshot TEXT NOT NULL
                )"""
            )

    def status(self, workspace_id: str) -> ReportLinkStatus | None:
        with self.shares._transaction() as connection:
            row = connection.execute(
                "SELECT link_id, expires_at FROM demo_report_links "
                "WHERE workspace_id = ? AND expires_at > ?",
                (workspace_id, int(time())),
            ).fetchone()
        return ReportLinkStatus(**dict(row)) if row else None

    def create(
        self, services: State, workspace_id: str, payload: ReportLinkRequest
    ) -> tuple[ReportLinkStatus, str]:
        """Replace any earlier link, so only the latest report can be opened."""
        snapshot = self._snapshot(services, payload)
        token = token_urlsafe(32)
        with self.shares._transaction() as connection:
            workspace_expiry = self.shares._workspace_expiry(connection, workspace_id)
            link = ReportLinkStatus(
                link_id=uuid4(), expires_at=min(workspace_expiry, int(time()) + LINK_SECONDS)
            )
            connection.execute(
                "INSERT OR REPLACE INTO demo_report_links VALUES (?, ?, ?, ?, ?)",
                (
                    workspace_id,
                    str(link.link_id),
                    sha256(token.encode()).hexdigest(),
                    link.expires_at,
                    snapshot.model_dump_json(),
                ),
            )
        return link, token

    def revoke(self, workspace_id: str, link_id: UUID) -> None:
        with self.shares._transaction() as connection:
            connection.execute(
                "DELETE FROM demo_report_links WHERE workspace_id = ? AND link_id = ?",
                (workspace_id, str(link_id)),
            )

    def read_link(self, token: str) -> SharedPreSessionReport:
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            raise ReportUnavailable
        with self.shares._transaction() as connection:
            now = int(time())
            row: sqlite3.Row | None = connection.execute(
                """SELECT link.snapshot FROM demo_report_links AS link
                   JOIN sessions USING (workspace_id)
                   WHERE link.token_hash = ? AND link.expires_at > ? AND sessions.expires_at > ?""",
                (sha256(token.encode()).hexdigest(), now, now),
            ).fetchone()
        if row is None:
            raise ReportUnavailable
        return SharedPreSessionReport.model_validate_json(row["snapshot"])

    @staticmethod
    def _snapshot(services: State, payload: ReportLinkRequest) -> SharedPreSessionReport:
        cycle = services.demo_cycle.state()
        if cycle.stage != "week_done" or cycle.recording_id != payload.recording_id:
            raise ReportUnavailable
        try:
            # The same check as the summary link: the plan must not hold text the guest typed.
            load_snapshot(services, payload.recording_id)
        except ShareBlocked as error:
            raise UnverifiedSampleText from error
        request = PreSessionRequest(
            **payload.model_dump(include=set(PreSessionRequest.model_fields))
        )
        brief = services.pre_session_insights_service.load(request)
        if (
            brief is None
            or brief.brief_id != payload.brief_id
            or brief.revision != payload.expected_revision
        ):
            raise ReportChanged
        return SharedPreSessionReport(
            period_start=brief.period_start,
            period_end=brief.period_end,
            facts=_without_typed_notes(brief),
            sections=_generated_sections(brief),
            simulated=True,
        )


def _without_typed_notes(brief: PreSessionBrief):
    facts = brief.facts.model_copy(deep=True)
    for action in facts.actions:
        for record in action.records:
            if record.note != TODO_NOTE:
                record.note = None
    return facts


def _generated_sections(brief: PreSessionBrief) -> list[SharedReportSection]:
    """Points can be removed or shortened. A sentence the guest wrote stays in Moodi."""
    sections = []
    for section in brief.sections:
        generated = [section.text, *section.bullets]
        points = brief.reviewed_sections.get(section.key, section.bullets or [section.text])
        if not all(any(point in text for text in generated) for point in points):
            raise UnverifiedSampleText
        sections.append(SharedReportSection(key=section.key, points=points))
    return sections
