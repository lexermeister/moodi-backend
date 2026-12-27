"""A read-only link to the report made at the end of Maya's simulated week.

Unlike the canned sample in `pre_session_shares`, this shares the report the workspace generated.
A model wrote it from the workspace's records, and a guest can type anything into those. Removing
their notes afterwards is not enough, because the model may have repeated them. So a link is made
only when every record the model was given is the demo's own script, word for word and number for
number. Anything else keeps the report in Moodi, and the canned sample can still be shared.
"""

import re
import sqlite3
from hashlib import sha256
from secrets import token_urlsafe
from time import time
from uuid import UUID, uuid4

from starlette.datastructures import State

from app.schemas.demo_cycle import ReportLinkRequest, ReportLinkStatus
from app.schemas.pre_session_facts import IntervalFacts
from app.schemas.pre_session_insights import PreSessionBrief, PreSessionRequest
from app.schemas.pre_session_sample import SharedPreSessionReport, SharedReportSection
from app.schemas.session_insights import (
    PracticeCandidate,
    RecordMoodCandidate,
    SessionInsightsResult,
    TodoCandidate,
)
from app.services.demo_week import PRACTICE_DAYS, TODO_NOTE, is_scripted_mood
from app.services.pre_session_shares import (
    PreSessionShares,
    ReportChanged,
    ReportUnavailable,
    UnverifiedSampleText,
)
from app.services.therapist_reviews import LINK_SECONDS
from app.services.therapist_snapshot import ShareBlocked, load_snapshot

# Made by this server for each record. They hold no words or ratings.
RECORD_KEYS = {
    "id",
    "kind",
    "date",
    "agreement_ids",
    "action_ref",
    "occurrence_date",
    "recorded_at",
}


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

    def shareable(self, services: State, payload: ReportLinkRequest) -> bool:
        try:
            self._snapshot(services, payload)
        except (ReportUnavailable, UnverifiedSampleText):
            return False
        return True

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
        found = services.pre_session_insights_service.load_with_evidence(request)
        draft = services.session_insights_service.load_completed(payload.recording_id)
        if found is None or draft is None:
            raise ReportChanged
        brief, evidence = found
        if brief.brief_id != payload.brief_id or brief.revision != payload.expected_revision:
            raise ReportChanged
        if not all(is_scripted(record, draft.result) for record in evidence) or not (
            _shows_only_the_plan(brief.facts, draft.result)
        ):
            raise UnverifiedSampleText
        return SharedPreSessionReport(
            period_start=brief.period_start,
            period_end=brief.period_end,
            facts=brief.facts,
            sections=_generated_sections(brief),
            simulated=True,
        )


def is_scripted(record: dict[str, object], session: SessionInsightsResult) -> bool:
    """Whether a record the model was given holds only the demo's script.

    `session` is this server's own reading of the fictional transcript, before any edit. The whole
    record is compared, so a field added to the evidence later is refused until it is listed here.
    """
    content = {key: value for key, value in record.items() if key not in RECORD_KEYS}
    actions = session.action_candidates
    match record["kind"]:
        case "reviewed_recap":
            points = {bullet.text for section in session.sections for bullet in section.bullets}
            return content.keys() == {"section", "text", "provenance"} and content["text"] in points
        case "check_in":
            score, note, scale = (content.get(key) for key in ("mood_value", "context", "scale_id"))
            scales = {
                action.configuration.scale.id
                for action in actions
                if isinstance(action, RecordMoodCandidate) and action.configuration.scale
            }
            return (
                is_scripted_mood(score, note)
                and scale in scales
                and content
                == {
                    "mood_value": score,
                    "scale_id": scale,
                    "context": note,
                    "feelings": [],
                    "reflections": [],
                }
            )
        case "calculated_mood":
            # Counted from the check-ins, which are each compared above.
            return content.keys() == {"days_with_ratings", "days"}
        case "practice":
            return any(
                content
                == {
                    "technique": action.technique,
                    "outcome": day.outcome,
                    "notes": day.note,
                    "tension_before": day.before,
                    "tension_after": day.after,
                    "before_rating_retrospective": False,
                }
                for action in actions
                if isinstance(action, PracticeCandidate)
                for day in PRACTICE_DAYS
            )
        case "todo_outcome":
            return any(
                content == {"task": action.exact_task, "outcome": "completed", "notes": TODO_NOTE}
                for action in actions
                if isinstance(action, TodoCandidate)
            )
    return False


def _shows_only_the_plan(facts: IntervalFacts, session: SessionInsightsResult) -> bool:
    """The report's rows use the plan's names and the script's notes, and none is still open."""
    # Moodi's own names for a row whose plan doesn't give one.
    titles = {"Record mood", "Practice breathing or relaxation"}
    for action in session.action_candidates:
        if isinstance(action, PracticeCandidate) and action.technique:
            titles.add(action.technique)
        elif isinstance(action, TodoCandidate):
            titles.add(action.title or action.exact_task)
    notes = {None, TODO_NOTE, *(day.note for day in PRACTICE_DAYS)}
    return all(
        row.title in titles
        and not row.in_progress
        and all(record.note in notes for record in row.records)
        for row in facts.actions
    )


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
