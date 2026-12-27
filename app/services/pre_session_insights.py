from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from app.core.logging import get_logger
from app.schemas.actions import MoodEntry
from app.schemas.pre_session_facts import IntervalFacts, RecordedOutcome
from app.schemas.pre_session_insights import (
    BriefSection,
    BriefSectionKey,
    CachedPreSessionBrief,
    GeneratedPreSessionBrief,
    PreSessionBrief,
    PreSessionRequest,
    PreSessionReviewRequest,
    SavedPreSessionBrief,
)
from app.services.actions import ActionConflictError, ActionNotFoundError, ActionService
from app.services.activity_attempts import ActivityAttemptService
from app.services.practice_attempts import PracticeAttemptService
from app.services.pre_session_facts import action_outcome, metric_series, shown_title
from app.services.recording_storage import RecordingStorage
from app.services.session_insights import InsightsProviderError
from app.services.session_insights_review import (
    InsightsReviewConflictError,
    InsightsReviewDraftNotFoundError,
    InsightsReviewNotFoundError,
    SessionInsightsReviewService,
)

if TYPE_CHECKING:
    from app.services.agent_goals import GoalTrace

logger = get_logger("services.pre_session_insights")

LOOK_FOR_TOPICS = (
    "The patient told you about more than one thing. Look again for separate discussion points, "
    "each from its own records. Keep fewer if there is nothing else to ask."
)
# Where a record holds something the person wrote about how it went.
PATIENT_WORDS = (
    "context",
    "actions_taken",
    "session_note",
    "reflections",
    "how_it_went",
    "feelings_after",
    "notes",
)
MOOD_FIELDS = {
    "mood_value",
    "mood_label",
    "scale_id",
    "feelings",
    "custom_feeling",
    "feeling_intensity",
    "energy_value",
    "sleep_quality_value",
    "motivation_value",
    "context",
    "thoughts",
    "actions_taken",
    "session_note",
}


@dataclass(frozen=True)
class IntervalEvidence:
    period: dict[str, str | None]
    evidence: list[dict[str, object]]
    facts: IntervalFacts
    # What each action in the facts is called on screen, in the same order.
    titles: list[str]

    @property
    def shown_facts(self) -> IntervalFacts:
        actions = [
            action.model_copy(update={"title": title})
            for action, title in zip(self.facts.actions, self.titles, strict=True)
        ]
        return self.facts.model_copy(update={"actions": actions})


class BriefChangedError(Exception):
    """The brief or its source records changed."""


class BriefValidationError(Exception):
    """The generated brief did not match its evidence contract."""

    def __init__(self, reason: str, correction: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.correction = correction


class BriefGenerator(Protocol):
    model: str

    def generate(
        self, recording_id: UUID | None, prompt: str, data: dict[str, object]
    ) -> GeneratedPreSessionBrief: ...


class PreSessionInsightsService:
    def __init__(
        self,
        storage: RecordingStorage,
        reviews: SessionInsightsReviewService,
        actions: ActionService,
        activities: ActivityAttemptService,
        practices: PracticeAttemptService,
        generator: BriefGenerator,
        *,
        include_demo: bool = False,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.now = now or (lambda: datetime.now(UTC))
        self.storage = storage
        self.reviews = reviews
        self.actions = actions
        self.activities = activities
        self.practices = practices
        self.generator = generator
        self.include_demo = include_demo
        # A fixed number of locks also bounds memory for requests with different recordings.
        self.locks = [Lock() for _ in range(16)]
        prompts = Path(__file__).resolve().parents[1] / "prompts"
        self.prompt = (prompts / "pre_session_insights_v7.txt").read_text(encoding="utf-8")
        self.previous_scale_prompt = (prompts / "pre_session_insights_v5.txt").read_text(
            encoding="utf-8"
        )
        self.continuity_prior_prompts = [
            (prompts / "pre_session_insights_v6.txt").read_text(encoding="utf-8"),
            self.previous_scale_prompt,
        ]
        # The only difference in v4 is that it wrote one topic to discuss.
        self.one_topic_prompt = (prompts / "pre_session_insights_v4.txt").read_text(
            encoding="utf-8"
        )
        self.prior_prompt = (prompts / "pre_session_insights_v3.txt").read_text(encoding="utf-8")
        # Earlier prompts identify the saved briefs that can be carried forward.
        self.previous_prompt = (prompts / "pre_session_insights_v2.txt").read_text(encoding="utf-8")
        self.legacy_prompt = (prompts / "pre_session_insights_v1.txt").read_text(encoding="utf-8")

    def generate(
        self,
        request: PreSessionRequest,
        now: datetime | None = None,
        *,
        trace: GoalTrace | None = None,
    ) -> PreSessionBrief:
        recording_id = request.recording_id
        lock, path = self._cache_target(recording_id)
        at = now or self.now()
        with lock:
            interval = self._evidence(request, at)
            key = self._fingerprint(interval)
            cached = self._read_cache(path, interval, key)
            if cached is not None:
                return self._public(interval, cached)

            focus = trace.brief(interval.evidence, key) if trace and interval.evidence else ""
            generated = self._generate_brief(recording_id, interval, request, at, focus)
            if self._evidence(request, at) != interval:
                raise BriefChangedError
            cached = CachedPreSessionBrief(fingerprint=key, brief=generated)
            ActionService._atomic_write(path, cached.model_dump(mode="json"))
            result = self._public(interval, cached)
            if trace:
                trace.observe("brief_ready")
            return result

    def load(self, request: PreSessionRequest) -> PreSessionBrief | None:
        lock, path = self._cache_target(request.recording_id)
        with lock:
            interval = self._evidence(request, self.now())
            cached = self._read_cache(path, interval, self._fingerprint(interval))
            return self._public(interval, cached) if cached else None

    def save_review(self, request: PreSessionReviewRequest) -> PreSessionBrief:
        lock, path = self._cache_target(request.recording_id)
        with lock:
            interval = self._evidence(request, self.now())
            cached = self._read_cache(path, interval, self._fingerprint(interval))
            if cached is None or cached.fingerprint != request.brief_id:
                raise BriefChangedError
            if cached.reviewed_sections != request.reviewed_sections:
                if cached.revision != request.expected_revision:
                    raise BriefChangedError
                cached = cached.model_copy(
                    update={
                        "revision": cached.revision + 1,
                        "reviewed_sections": request.reviewed_sections,
                    }
                )
                ActionService._atomic_write(path, cached.model_dump(mode="json"))
            return self._public(interval, cached)

    def _cache_target(self, recording_id: UUID | None) -> tuple[Lock, Path]:
        bucket = recording_id.int % len(self.locks) if recording_id else 0
        path = self.storage.directory / "actions" / "pre-session-insights"
        return self.locks[bucket], path / f"{recording_id or 'without-recording'}.json"

    def _read_cache(
        self, path: Path, interval: IntervalEvidence, fingerprint: str
    ) -> CachedPreSessionBrief | None:
        try:
            cached = CachedPreSessionBrief.model_validate_json(path.read_bytes())
        except (FileNotFoundError, ValidationError):
            return None
        if cached.fingerprint == fingerprint:
            return cached
        if any(
            cached.fingerprint == self._fingerprint(interval, prior)
            for prior in self.continuity_prior_prompts
        ):
            # Keep confirmed patient edits intact. An untouched older narrative can be
            # regenerated in the new continuity format when the patient prepares again.
            return (
                self._migrate_cache(path, cached, fingerprint) if cached.reviewed_sections else None
            )

        if cached.fingerprint == self._fingerprint(interval, self.one_topic_prompt):
            return self._migrate_cache(path, cached, fingerprint)
        if not any(item["kind"] == "todo_outcome" for item in interval.evidence) and (
            cached.fingerprint == self._fingerprint(interval, self.prior_prompt)
        ):
            return self._migrate_cache(path, cached, fingerprint)
        # Earlier prompts did not check these notes for safety concerns.
        if any(
            item.get(field)
            for item in interval.evidence
            for field in ("how_it_went", "feelings_after", "notes")
        ):
            return None
        # Preserve saved edits when the old brief covered exactly the same source evidence.
        if cached.fingerprint == self._fingerprint(interval, self.previous_prompt):
            return self._migrate_cache(path, cached, fingerprint)
        # To-do completion is new evidence and requires a fresh narrative.
        if any(item["kind"] in {"todo_completion", "todo_outcome"} for item in interval.evidence):
            return None
        period = interval.period
        legacy_start = period["period_start"]
        if period["session_date"] is not None:
            legacy_start = min(period["session_date"], period["period_end"])
        legacy_key = self._digest(
            [
                self.generator.model,
                self.legacy_prompt,
                period["session_date"],
                legacy_start,
                interval.evidence,
            ]
        )
        if cached.fingerprint != legacy_key:
            return None
        return self._migrate_cache(path, cached, fingerprint)

    @staticmethod
    def _migrate_cache(
        path: Path, cached: CachedPreSessionBrief, fingerprint: str
    ) -> CachedPreSessionBrief:
        migrated = cached.model_copy(update={"fingerprint": fingerprint})
        ActionService._atomic_write(path, migrated.model_dump(mode="json"))
        return migrated

    def _generate_brief(
        self,
        recording_id: UUID | None,
        interval: IntervalEvidence,
        request: PreSessionRequest,
        at: datetime,
        focus: str = "",
    ) -> SavedPreSessionBrief:
        evidence = interval.evidence
        if not evidence:
            return SavedPreSessionBrief(sections=[])
        input_data = {"period": interval.period, "evidence": evidence}
        prompt, correction, sound = self.prompt + focus, None, None
        for attempt in range(2):
            retry = f"\nRegenerate the full brief. {correction}" if correction else ""
            try:
                generated = self.generator.generate(recording_id, prompt + retry, input_data)
                self._validate(generated, evidence)
            except (BriefValidationError, InsightsProviderError) as error:
                if sound:
                    generated = sound
                    break
                if attempt or not isinstance(error, BriefValidationError):
                    raise
                if self._evidence(request, at) != interval:
                    raise BriefChangedError from error
                logger.info(
                    "event=pre_session_validation_retry recording_id=%s reason=%s",
                    recording_id,
                    error.reason,
                )
                correction = error.correction
                continue
            if attempt or not self._hides_topics(generated, evidence):
                break
            # One broad topic can hide several. Ask once, and keep this brief if that fails.
            sound, correction = generated, LOOK_FOR_TOPICS
        return self._saved(generated)

    @staticmethod
    def _saved(generated: GeneratedPreSessionBrief) -> SavedPreSessionBrief:
        """The points become a section like the others, for edits and links alike."""
        sections = [section.model_dump() for section in generated.sections]
        if insights := generated.key_insights:
            sections = [item for item in sections if item["key"] != "since_last_session"]
            cited = dict.fromkeys(
                identifier for insight in insights for identifier in insight.evidence_ids
            )
            sections.append(
                {
                    "key": "since_last_session",
                    "text": None,
                    "bullets": [insight.text for insight in insights],
                    "priority_count": sum(insight.kind == "safety" for insight in insights),
                    "evidence_ids": list(cited),
                }
            )
        if points := generated.discussion:
            cited = dict.fromkeys(item for point in points for item in point.evidence_ids)
            sections.append(
                {
                    "key": "carry_forward",
                    "text": None,
                    "bullets": [point.text for point in points],
                    "evidence_ids": list(cited),
                }
            )
        return SavedPreSessionBrief.model_validate({"sections": sections})

    @staticmethod
    def _hides_topics(result: GeneratedPreSessionBrief, evidence: list[dict]) -> bool:
        """The patient told about several things, and there is at most one point to discuss."""
        told = {
            (item["kind"], *item.get("agreement_ids", []))
            for item in evidence
            if any(item.get(field) for field in PATIENT_WORDS)
            or item.get("outcome") not in (None, "completed")
        }
        return len(told) > 1 and len(result.discussion) + len(result.key_insights) < 2

    def _fingerprint(self, interval: IntervalEvidence, prompt: str | None = None) -> str:
        return self._digest(
            [
                self.generator.model,
                prompt or self.prompt,
                interval.period["session_date"],
                interval.period["period_start"],
                interval.evidence,
                interval.facts.model_dump(mode="json", exclude={"eligible_days"}),
            ]
        )

    @staticmethod
    def _digest(contents: list) -> str:
        content = json.dumps(contents, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(content.encode()).hexdigest()

    def _evidence(self, request: PreSessionRequest, at: datetime) -> IntervalEvidence:
        zone = ZoneInfo(request.time_zone)
        end = at.astimezone(zone).date()
        started_at = request.session_started_at
        session_day = started_at.astimezone(zone).date() if started_at else None
        evidence: list[dict[str, object]] = []
        confirmed_candidates = {}
        draft = None
        agreement_ids: dict[str, list[str]] = defaultdict(list)
        if request.recording_id:
            self.storage.find(request.recording_id, include_demo=self.include_demo)
            draft = self.reviews.insights_service.load_completed(request.recording_id)
            try:
                _, plan = self.actions.load_confirmed_plan(request.recording_id)
                confirmed_candidates = {action.id: candidate.id for candidate, action in plan}
            except (ActionNotFoundError, ActionConflictError):
                pass
            if draft and draft.session_date:
                if draft.session_date != session_day:
                    started_at = None
                session_day = draft.session_date
            try:
                review = self.reviews.load(request.recording_id)
            except (
                InsightsReviewDraftNotFoundError,
                InsightsReviewConflictError,
                InsightsReviewNotFoundError,
            ):
                review = None
            if review and draft:
                bullets = {
                    item.item_id: item
                    for section in draft.response().result.sections
                    for item in section.bullets
                }
                for section in review.sections:
                    for item in section.items:
                        if item.disposition == "removed" or not item.displayed_text:
                            continue
                        source_id = f"recap:{item.item_id}"
                        evidence.append(
                            {
                                "id": source_id,
                                "kind": "reviewed_recap",
                                "section": section.key,
                                "text": item.displayed_text,
                                "provenance": item.provenance,
                            }
                        )
                        if section.key == "agreements" and item.disposition == "retained":
                            for candidate_id in bullets[item.item_id].candidate_ids:
                                agreement_ids[candidate_id].append(source_id)

        # Date-only events on the previous session day cannot be ordered.
        partial_first_day = session_day is not None and session_day <= end and bool(started_at)
        if session_day is None:
            first_day = end - timedelta(days=13)
        elif partial_first_day:
            first_day = session_day
        else:
            first_day = session_day + timedelta(days=1) if session_day < end else end
        eligible_days = (end - first_day).days + 1
        if session_day is not None and (
            session_day > end or (session_day == end and not started_at)
        ):
            eligible_days = 0
        if started_at and started_at > at:
            eligible_days = 0
            partial_first_day = False

        def in_interval(day: date, timestamp: datetime | None = None) -> bool:
            if not eligible_days or not first_day <= day <= end:
                return False
            if timestamp is not None and timestamp > at:
                return False
            if day != session_day:
                return True
            return bool(
                started_at
                and timestamp
                and timestamp >= started_at
                and timestamp.astimezone(zone).date() == day
            )

        mood_entries: list[MoodEntry] = []
        outcomes, titles = [], []
        for action in reversed(self.actions.list_actions()):
            current_candidate = (
                draft
                and action.recording_id == request.recording_id
                and action.transcript_version == draft.source_version
                and action.state != "superseded"
            )
            outcome = (
                action_outcome(action)
                if current_candidate or action.id in confirmed_candidates
                else None
            )
            if outcome is not None:
                outcomes.append(outcome)
                titles.append(shown_title(action))
            candidate_id = confirmed_candidates.get(action.id)
            if candidate_id is None and current_candidate:
                candidate_id = action.candidate_id
            links = agreement_ids.get(candidate_id, []) if candidate_id else []
            if action.type == "record_mood":
                for entry in self.actions.list_entries(action.id, first_day, end):
                    values = entry.values
                    if not in_interval(values.relevant_date, values.entry_time):
                        continue
                    if entry.status != "confirmed":
                        if (
                            outcome
                            and not entry.prepared_only
                            and (values.mood_value is not None or values.mood_label is not None)
                        ):
                            outcome.in_progress = True
                        continue
                    mood_entries.append(entry)
                    if outcome:
                        outcome.records.append(
                            RecordedOutcome(day=values.relevant_date, outcome="completed")
                        )
                    evidence.append(
                        {
                            "id": f"mood:{entry.id}",
                            "kind": "check_in",
                            "date": values.relevant_date.isoformat(),
                            "agreement_ids": links,
                            **values.model_dump(
                                mode="json", include=MOOD_FIELDS, exclude_none=True
                            ),
                            "reflections": [answer.answer for answer in values.reflection_answers],
                        }
                    )
            elif action.type == "practise_relaxation_breathing":
                for attempt in self.practices.list_attempts(action.id):
                    if not in_interval(attempt.relevant_date) or attempt.updated_at > at:
                        continue
                    if attempt.status != "confirmed":
                        if outcome and (
                            attempt.timer_elapsed_seconds or attempt.outcome is not None
                        ):
                            outcome.in_progress = True
                        continue
                    if outcome:
                        outcome.records.append(
                            RecordedOutcome(day=attempt.relevant_date, outcome=attempt.outcome)
                        )
                    evidence.append(
                        {
                            "id": f"practice:{attempt.id}",
                            "kind": "practice",
                            "date": attempt.relevant_date.isoformat(),
                            "agreement_ids": links,
                            "technique": action.settings.technique,
                            **attempt.model_dump(
                                include={
                                    "outcome",
                                    "notes",
                                    "tension_before",
                                    "tension_after",
                                    "before_rating_retrospective",
                                }
                            ),
                        }
                    )
            elif action.type == "do_enjoyable_or_meaningful_activity":
                for attempt in self.activities.list_attempts(action.id):
                    first_report = next(
                        (
                            version.saved_at
                            for version in attempt.history
                            if version.status == "confirmed"
                        ),
                        attempt.updated_at,
                    )
                    day = attempt.relevant_date or first_report.astimezone(zone).date()
                    if not in_interval(day) or attempt.updated_at > at:
                        continue
                    if attempt.status != "confirmed":
                        if outcome and (attempt.planned_minutes or attempt.outcome is not None):
                            outcome.in_progress = True
                        continue
                    if outcome:
                        outcome.records.append(
                            RecordedOutcome(
                                day=day,
                                outcome=attempt.outcome,
                                reported_date_only=attempt.relevant_date is None,
                            )
                        )
                    evidence.append(
                        {
                            "id": f"activity:{attempt.id}",
                            "kind": "activity",
                            "date": day.isoformat(),
                            "reported_only": attempt.relevant_date is None,
                            "agreement_ids": links,
                            "activity": attempt.selection.label,
                            "outcome": attempt.outcome,
                            "how_it_went": attempt.how_it_went,
                            "feelings_after": attempt.feelings_after,
                        }
                    )
            else:
                latest_outcomes = {}
                for entry in action.outcomes:
                    if not in_interval(entry.relevant_date, entry.recorded_at):
                        continue
                    latest_outcomes[entry.occurrence_date] = entry
                    evidence.append(
                        {
                            "id": f"todo-outcome:{entry.id}",
                            "kind": "todo_outcome",
                            "date": entry.relevant_date.isoformat(),
                            "agreement_ids": links,
                            "task": action.settings.exact_task,
                            "action_ref": f"todo:{action.id}",
                            "occurrence_date": entry.occurrence_date.isoformat()
                            if entry.occurrence_date
                            else None,
                            "recorded_at": entry.recorded_at.isoformat(),
                            "outcome": entry.outcome,
                            "notes": entry.note,
                        }
                    )
                for entry in latest_outcomes.values():
                    if outcome is None:
                        outcome = action_outcome(action)
                        outcomes.append(outcome)
                        titles.append(shown_title(action))
                    outcome.records.append(
                        RecordedOutcome(
                            day=entry.relevant_date, outcome=entry.outcome, note=entry.note
                        )
                    )
                completions = [
                    (entry.local_date, entry.local_date, entry.completed_at)
                    for entry in action.occurrence_completions
                ]
                if action.completed_at and not any(
                    entry.completed_at == action.completed_at
                    and entry.local_date == action.settings.due_date
                    for entry in action.occurrence_completions
                ):
                    completions.append(
                        (
                            None,
                            action.completed_at.astimezone(zone).date(),
                            action.completed_at,
                        )
                    )
                recorded_completions = {
                    (entry.occurrence_date, entry.recorded_at)
                    for entry in action.outcomes
                    if entry.outcome == "completed"
                }
                for occurrence, day, completed_at in completions:
                    if (occurrence, completed_at) not in recorded_completions and in_interval(
                        day, completed_at
                    ):
                        completion_id = (
                            f"todo:{action.id}:{occurrence}" if occurrence else f"todo:{action.id}"
                        )
                        if outcome:
                            outcome.records.append(RecordedOutcome(day=day, outcome="completed"))
                        evidence.append(
                            {
                                "id": completion_id,
                                "kind": "todo_completion",
                                "date": day.isoformat(),
                                "agreement_ids": links,
                                "task": action.settings.exact_task,
                            }
                        )
        for outcome in outcomes:
            outcome.records.sort(key=lambda item: (item.day, item.outcome, item.reported_date_only))
        mood_entries.sort(key=lambda item: (item.values.entry_time, item.updated_at, str(item.id)))
        evidence.extend(self._mood_aggregates(mood_entries))
        return IntervalEvidence(
            period={
                "session_date": session_day.isoformat() if session_day else None,
                "period_start": first_day.isoformat(),
                "period_end": end.isoformat(),
            },
            evidence=sorted(evidence, key=lambda item: str(item["id"])),
            facts=IntervalFacts(
                time_zone=request.time_zone,
                eligible_days=eligible_days,
                partial_first_day=partial_first_day,
                metrics=metric_series(
                    (entry.values.relevant_date, entry.values.model_dump(include=MOOD_FIELDS))
                    for entry in mood_entries
                ),
                actions=outcomes,
            ),
            titles=titles,
        )

    @staticmethod
    def _mood_aggregates(entries: list[MoodEntry]) -> list[dict[str, object]]:
        by_scale: dict[str, dict[date, MoodEntry]] = defaultdict(dict)
        for entry in entries:
            if entry.values.scale_id and entry.values.mood_value is not None:
                by_scale[entry.values.scale_id][entry.values.relevant_date] = entry
        return [
            {
                "id": f"mood_summary:{scale}",
                "kind": "calculated_mood",
                "days_with_ratings": len(days),
                "days": [
                    {
                        "date": day.isoformat(),
                        "rating": item.values.mood_value,
                        "evidence_id": f"mood:{item.id}",
                    }
                    for day, item in sorted(days.items())
                ],
            }
            for scale, days in by_scale.items()
        ]

    @staticmethod
    def _check_prose(parts: list[str], evidence_ids: Iterable[str]) -> None:
        if len({part.strip().casefold() for part in parts}) != len(parts) or any(
            not part.strip()
            or any(char.isdigit() for char in part)
            or any(identifier in part for identifier in evidence_ids)
            for part in parts
        ):
            raise BriefValidationError(
                "invalid_prose",
                "Write non-empty prose, distinct recap bullets and distinct discussion points. "
                "Omit digits and evidence IDs from all visible prose.",
            )

    @staticmethod
    def _validate(result: GeneratedPreSessionBrief, evidence: list[dict[str, object]]) -> None:
        kinds = {item["id"]: item["kind"] for item in evidence}
        seen = set()
        for section in result.sections:
            cited = {kinds.get(identifier) for identifier in section.evidence_ids}
            if None in cited or len(section.evidence_ids) != len(set(section.evidence_ids)):
                raise BriefValidationError(
                    "invalid_evidence_ids", "Use only supplied evidence IDs, once each per section."
                )
            if section.key in seen:
                raise BriefValidationError(
                    "duplicate_section", "Use each section key at most once."
                )
            if section.key == "last_session":
                if (
                    section.text is not None
                    or not section.bullets
                    or len(section.bullets) > 3
                    or cited != {"reviewed_recap"}
                ):
                    raise BriefValidationError(
                        "invalid_recap",
                        "For last_session, set text to null, write distinct bullets, "
                        "and cite only reviewed recap evidence.",
                    )
                if (
                    "key_insights" in result.model_fields_set
                    and any(
                        item["kind"] == "reviewed_recap" and item.get("section") == "agreements"
                        for item in evidence
                    )
                    and not any(
                        item["id"] in section.evidence_ids
                        and item["kind"] == "reviewed_recap"
                        and item.get("section") == "agreements"
                        for item in evidence
                    )
                ):
                    raise BriefValidationError(
                        "missing_recap_commitment",
                        "The reviewed recap has agreements. Include a brief bullet naming the "
                        "actual commitments and cite their reviewed recap evidence IDs.",
                    )
                parts = section.bullets
            else:
                if section.text is None or section.bullets:
                    raise BriefValidationError(
                        "invalid_section_format",
                        "Outside last_session, use text and empty bullets.",
                    )
                parts = [section.text]
            PreSessionInsightsService._check_prose(parts, section.evidence_ids)
            if section.key == "since_last_session" and not cited & {
                "check_in",
                "activity",
                "practice",
                "todo_completion",
                "todo_outcome",
            }:
                raise BriefValidationError(
                    "missing_interval_evidence",
                    "Cite a check-in, activity, practice, or to-do outcome "
                    "in since_last_session, "
                    "or omit that section.",
                )
            if section.key == "mood" and not cited & {
                "check_in",
                "activity",
                "practice",
                "calculated_mood",
            }:
                raise BriefValidationError(
                    "missing_mood_evidence",
                    "Cite a check-in, activity, practice, or calculated mood in mood, "
                    "or omit that section.",
                )
            seen.add(section.key)
        by_id = {item["id"]: item for item in evidence}
        interval_kinds = {"check_in", "activity", "practice", "todo_completion", "todo_outcome"}
        agreement_used: set[str] = set()
        insight_texts: list[str] = []
        homework_started = False
        for insight in result.key_insights:
            cited = set(insight.evidence_ids)
            if not cited <= kinds.keys() or len(cited) != len(insight.evidence_ids):
                raise BriefValidationError(
                    "invalid_evidence_ids", "Key insights need supplied evidence IDs, once each."
                )
            interval_records = [by_id[item] for item in cited if kinds[item] in interval_kinds]
            if not interval_records:
                raise BriefValidationError(
                    "missing_insight_record", "Use an actual interval report for every key insight."
                )
            if insight.kind == "homework":
                homework_started = True
                agreement = insight.agreement_id
                if (
                    agreement not in cited
                    or kinds.get(agreement) != "reviewed_recap"
                    or agreement in agreement_used
                    or not any(
                        agreement in item.get("agreement_ids", []) for item in interval_records
                    )
                ):
                    raise BriefValidationError(
                        "unlinked_homework",
                        "Name one reviewed agreement and cite an actual report linked to it; "
                        "one point per agreement.",
                    )
                agreement_used.add(agreement)
            elif insight.agreement_id is not None or homework_started:
                raise BriefValidationError(
                    "safety_priority",
                    "Safety insights have no agreement ID and come before homework.",
                )
            PreSessionInsightsService._check_prose([insight.text], insight.evidence_ids)
            # A model can stop at the schema length limit in the middle of a sentence.
            # Retry generation rather than showing a clipped thought or trimming safety words.
            if (
                len(insight.text) >= 175
                and insight.text.rstrip().rstrip("”’\"')").rstrip()[-1:] not in ".!?。！？؟…"
            ):
                raise BriefValidationError(
                    "unfinished_insight",
                    "Use complete sentences ending in punctuation. Make each insight shorter "
                    "than 150 characters, without losing its actual meaning or safety qualifiers.",
                )
            insight_texts.append(insight.text)
        if "key_insights" in result.model_fields_set and seen & {"since_last_session", "mood"}:
            raise BriefValidationError(
                "duplicate_insights",
                "Use key_insights instead of separate interval or mood narratives.",
            )
        # New structured outputs must not suppress all linked homework, provided safety has not
        # used all four places. Older stored/fixture outputs remain readable.
        if (
            "key_insights" in result.model_fields_set
            and not result.key_insights
            and any(
                item.get("agreement_ids") for item in evidence if item["kind"] in interval_kinds
            )
        ):
            raise BriefValidationError(
                "missing_homework",
                "Include a key insight on a reviewed agreement with a linked report.",
            )
        used: set[str] = set()
        for point in result.discussion:
            cited = set(point.evidence_ids)
            if not cited <= kinds.keys() or len(cited) != len(point.evidence_ids):
                raise BriefValidationError(
                    "invalid_evidence_ids",
                    "Use only supplied evidence IDs, once each per discussion point.",
                )
            if cited <= used:
                raise BriefValidationError(
                    "repeated_discussion",
                    "Base every discussion point on a record that no earlier point cites. "
                    "Merge or drop points about the same thing.",
                )
            used |= cited
        PreSessionInsightsService._check_prose(
            insight_texts + [point.text for point in result.discussion], used
        )
        if "reviewed_recap" in kinds.values() and "last_session" not in seen:
            raise BriefValidationError(
                "missing_recap", "Include last_session when reviewed recap evidence is supplied."
            )

    @staticmethod
    def _public(
        interval: IntervalEvidence,
        cached: CachedPreSessionBrief,
    ) -> PreSessionBrief:
        period, evidence = interval.period, interval.evidence
        has_interval_records = any(item["kind"] != "reviewed_recap" for item in evidence)
        generated = {}
        for section in cached.brief.sections:
            bullets = [bullet.strip() for bullet in section.bullets]
            text = section.text.strip() if section.text is not None else "\n".join(bullets)
            generated[section.key] = BriefSection(
                key=section.key, text=text, bullets=bullets, priority_count=section.priority_count
            )
        fallback: dict[BriefSectionKey, str] = {
            "last_session": (
                "A reviewed recap of your last session isn’t available yet."
                if period["session_date"]
                else "There’s no previous session to recap yet."
            ),
            "since_last_session": (
                "There’s no clear update to summarize from the entries for this period."
                if has_interval_records
                else "There are no recorded updates for this period yet."
            ),
            "mood": "There isn’t enough information to summarize mood for this period.",
            "carry_forward": "There’s no specific follow-up to carry into this session.",
        }
        sections = [
            generated[key] if key in generated else BriefSection(key=key, text=message)
            for key, message in fallback.items()
        ]
        return PreSessionBrief.model_validate(
            {
                **period,
                "sections": sections,
                "has_interval_records": has_interval_records,
                "facts": interval.shown_facts,
                "brief_id": cached.fingerprint,
                "revision": cached.revision,
                "reviewed_sections": cached.reviewed_sections,
            }
        )
