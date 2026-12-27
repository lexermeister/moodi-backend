"""A read-only link to the report made at the end of Maya's simulated week.

Unlike the canned sample in `pre_session_shares`, this shares the report the workspace generated,
with whatever the presenter logged, wrote or changed. So its words and numbers are never judged.
What is checked is where they came from: Maya's own finished week, and no session but the fictional
ones this server wrote. The link holds what the report shows, and nothing else the model was given.
"""

import re
import sqlite3
from hashlib import sha256
from secrets import token_urlsafe
from time import time
from uuid import UUID, uuid4

from starlette.datastructures import State

from app.schemas.demo_cycle import ReportLinkRequest, ReportLinkState, ReportLinkStatus
from app.schemas.pre_session_insights import PreSessionRequest
from app.schemas.pre_session_sample import SharedPreSessionReport, SharedReportSection
from app.services.pre_session_shares import PreSessionShares, ReportChanged, ReportUnavailable
from app.services.therapist_reviews import LINK_SECONDS
from app.services.therapist_snapshot import FictionalSessionRequired, require_fictional_session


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

    def state(
        self, services: State, workspace_id: str, payload: ReportLinkRequest
    ) -> ReportLinkState:
        try:
            current = self._snapshot(services, payload).model_dump_json()
        except (ReportUnavailable, FictionalSessionRequired):
            current = None
        with self.shares._transaction() as connection:
            row = connection.execute(
                "SELECT link_id, expires_at, snapshot FROM demo_report_links "
                "WHERE workspace_id = ? AND expires_at > ?",
                (workspace_id, int(time())),
            ).fetchone()
        link = row and ReportLinkStatus(
            link_id=row["link_id"],
            expires_at=row["expires_at"],
            current=row["snapshot"] == current,
        )
        return ReportLinkState(shareable=current is not None, link=link)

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
        request = PreSessionRequest(
            **payload.model_dump(include=set(PreSessionRequest.model_fields))
        )
        brief = services.pre_session_insights_service.load(request)
        if brief is None or (brief.brief_id, brief.revision) != (
            payload.brief_id,
            payload.expected_revision,
        ):
            raise ReportChanged
        # A report counts records from every action in the workspace, whichever session it is from.
        actions = services.action_service.list_actions()
        for recording_id in {payload.recording_id, *(action.recording_id for action in actions)}:
            require_fictional_session(services, recording_id)
        return SharedPreSessionReport(
            period_start=brief.period_start,
            period_end=brief.period_end,
            # The report never shows its time zone, so the presenter's own stays out of the link.
            facts=brief.facts.model_copy(update={"time_zone": "UTC"}),
            sections=[
                SharedReportSection(
                    key=section.key,
                    points=brief.reviewed_sections.get(
                        section.key, section.bullets or [section.text]
                    ),
                    priority_points=section.retained_priority_points(
                        brief.reviewed_sections.get(section.key, section.bullets or [section.text])
                    ),
                )
                for section in brief.sections
            ],
            simulated=True,
        )
