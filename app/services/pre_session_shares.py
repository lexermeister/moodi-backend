import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from secrets import token_urlsafe
from time import time
from uuid import UUID, uuid4

from starlette.datastructures import State

from app.schemas.pre_session_sample import (
    PatientSample,
    SampleEdits,
    SampleLinkRequest,
    SampleLinkStatus,
    SharedPreSessionReport,
    SharedReportSection,
)
from app.services.pre_session_sample import (
    SAMPLE_DISCUSSION,
    SAMPLE_NOTE,
    build_sample,
    shared_points_are_fictional,
)
from app.services.therapist_reviews import LINK_SECONDS
from app.services.therapist_snapshot import require_fictional_session
from app.services.workspaces import WorkspaceRegistry


class ReportUnavailable(Exception):
    pass


class ReportChanged(Exception):
    pass


class UnverifiedSampleText(Exception):
    pass


class PreSessionShares:
    def __init__(self, registry: WorkspaceRegistry) -> None:
        self.registry = registry
        with self._transaction() as connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS pre_session_samples (
                    workspace_id TEXT NOT NULL REFERENCES sessions(workspace_id) ON DELETE CASCADE,
                    recording_id TEXT NOT NULL,
                    sample TEXT NOT NULL,
                    link_id TEXT,
                    token_hash TEXT UNIQUE,
                    expires_at INTEGER,
                    includes_note INTEGER,
                    snapshot TEXT,
                    PRIMARY KEY (workspace_id, recording_id)
                )"""
            )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self.registry.lock, closing(sqlite3.connect(self.registry.database)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE")
            with connection:
                yield connection

    @staticmethod
    def _workspace_expiry(connection: sqlite3.Connection, workspace_id: str) -> int:
        row = connection.execute(
            "SELECT expires_at FROM sessions WHERE workspace_id = ? AND expires_at > ?",
            (workspace_id, int(time())),
        ).fetchone()
        if row is None:
            raise ReportUnavailable
        return row["expires_at"]

    @staticmethod
    def _row(connection: sqlite3.Connection, workspace_id: str, recording_id: UUID):
        return connection.execute(
            "SELECT * FROM pre_session_samples WHERE workspace_id = ? AND recording_id = ?",
            (workspace_id, str(recording_id)),
        ).fetchone()

    @staticmethod
    def _patient(row: sqlite3.Row) -> PatientSample:
        sample = PatientSample.model_validate_json(row["sample"])
        if row["link_id"]:
            sample.link = SampleLinkStatus(
                link_id=row["link_id"],
                expires_at=row["expires_at"],
                active=bool(row["token_hash"] and row["expires_at"] > int(time())),
                includes_note=bool(row["includes_note"]),
            )
        return sample

    @contextmanager
    def _owner(self, services: State, workspace_id: str, recording_id: UUID):
        with self._transaction() as connection, services.therapist_review_content_lock:
            require_fictional_session(services, recording_id)
            expiry = self._workspace_expiry(connection, workspace_id)
            yield connection, expiry, self._row(connection, workspace_id, recording_id)
            connection.commit()

    def sample(
        self, services: State, workspace_id: str, recording_id: UUID, *, create: bool = False
    ) -> PatientSample | None:
        with self._owner(services, workspace_id, recording_id) as (connection, _, row):
            if row is not None:
                return self._patient(row)
            if not create:
                return None
            sample = PatientSample(
                brief=build_sample(recording_id, datetime.now(UTC).date()),
                suggested_note=SAMPLE_NOTE,
                suggested_discussion=SAMPLE_DISCUSSION,
            )
            connection.execute(
                "INSERT INTO pre_session_samples (workspace_id, recording_id, sample) "
                "VALUES (?, ?, ?)",
                (workspace_id, str(recording_id), sample.model_dump_json()),
            )
            return sample

    def edit(
        self, services: State, workspace_id: str, recording_id: UUID, payload: SampleEdits
    ) -> PatientSample:
        with self._owner(services, workspace_id, recording_id) as (connection, _, row):
            if row is None:
                raise ReportChanged
            sample = self._patient(row)
            if (
                sample.note == payload.note
                and sample.brief.reviewed_sections == payload.reviewed_sections
            ):
                return sample
            if sample.brief.revision != payload.expected_revision:
                raise ReportChanged
            sample.brief.revision += 1
            sample.brief.reviewed_sections = payload.reviewed_sections
            sample.note = payload.note
            sample.link = None
            connection.execute(
                """UPDATE pre_session_samples SET sample = ?, token_hash = NULL, snapshot = NULL,
                        link_id = NULL, expires_at = NULL, includes_note = NULL
                   WHERE workspace_id = ? AND recording_id = ?""",
                (sample.model_dump_json(), workspace_id, str(recording_id)),
            )
            return sample

    def create_link(
        self, services: State, workspace_id: str, recording_id: UUID, payload: SampleLinkRequest
    ) -> tuple[PatientSample, str]:
        with self._owner(services, workspace_id, recording_id) as (connection, expiry, row):
            if row is None:
                raise ReportChanged
            sample = self._patient(row)
            if (
                sample.brief.revision != payload.expected_revision
                or row["link_id"] != payload.previous_link_id
            ):
                raise ReportChanged
            snapshot = self._snapshot(sample, payload.include_note)
            now = int(time())
            expires_at = min(expiry, now + LINK_SECONDS)
            if expires_at <= now:
                raise ReportUnavailable
            token = token_urlsafe(32)
            sample.link = SampleLinkStatus(
                link_id=str(uuid4()),
                expires_at=expires_at,
                active=True,
                includes_note=payload.include_note,
            )
            connection.execute(
                """UPDATE pre_session_samples SET link_id = ?, token_hash = ?, expires_at = ?,
                        includes_note = ?, snapshot = ?
                   WHERE workspace_id = ? AND recording_id = ?""",
                (
                    sample.link.link_id,
                    sha256(token.encode()).hexdigest(),
                    expires_at,
                    payload.include_note,
                    snapshot.model_dump_json(),
                    workspace_id,
                    str(recording_id),
                ),
            )
            return sample, token

    def revoke(
        self, services: State, workspace_id: str, recording_id: UUID, link_id: str
    ) -> PatientSample:
        with self._owner(services, workspace_id, recording_id) as (connection, _, row):
            if row is None or row["link_id"] != link_id:
                raise ReportChanged
            connection.execute(
                """UPDATE pre_session_samples SET token_hash = NULL, snapshot = NULL
                   WHERE workspace_id = ? AND recording_id = ?""",
                (workspace_id, str(recording_id)),
            )
            return self._patient(self._row(connection, workspace_id, recording_id))

    def read_link(self, token: str) -> SharedPreSessionReport:
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            raise ReportUnavailable
        with self._transaction() as connection:
            now = int(time())
            row = connection.execute(
                """SELECT sample.* FROM pre_session_samples AS sample
                   JOIN sessions USING (workspace_id)
                   WHERE sample.token_hash = ? AND sample.expires_at > ?
                   AND sessions.expires_at > ?""",
                (sha256(token.encode()).hexdigest(), now, now),
            ).fetchone()
            if row is None:
                raise ReportUnavailable
            with self.registry.use_active(row["workspace_id"]) as services:
                if services is None:
                    raise ReportUnavailable
                with services.therapist_review_content_lock:
                    require_fictional_session(services, UUID(row["recording_id"]))
                    if row["expires_at"] <= int(time()):
                        raise ReportUnavailable
                    return SharedPreSessionReport.model_validate_json(row["snapshot"])

    @staticmethod
    def _snapshot(sample: PatientSample, include_note: bool) -> SharedPreSessionReport:
        if include_note and sample.note != SAMPLE_NOTE:
            raise UnverifiedSampleText
        brief = sample.brief
        sections = []
        for section in brief.sections:
            points = brief.reviewed_sections.get(section.key, section.bullets or [section.text])
            if not shared_points_are_fictional(section.key, points):
                raise UnverifiedSampleText
            sections.append(
                SharedReportSection(
                    key=section.key,
                    points=points,
                    priority_points=section.retained_priority_points(points),
                )
            )
        return SharedPreSessionReport(
            period_start=brief.period_start,
            period_end=brief.period_end,
            facts=brief.facts,
            sections=sections,
            note=sample.note if include_note else None,
        )
