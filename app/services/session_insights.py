import hashlib
import json
import os
import re
import unicodedata
from contextlib import AbstractContextManager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Protocol
from uuid import UUID

from app.core.logging import get_logger
from app.schemas.session_insights import (
    TODO_POINT_LENGTH,
    WEEKDAYS,
    ActionCandidate,
    ActivityMention,
    EnjoyableActivityCandidate,
    InsightDraftBullet,
    InsightDraftSection,
    InsightReviewFlag,
    InsightSectionKey,
    MoodScaleDefinition,
    PracticeCandidate,
    RecordMoodCandidate,
    RecordMoodConfiguration,
    SessionInsightsDraftResult,
    SessionInsightsResponse,
    SessionInsightsResult,
    TodoCandidate,
    TodoWording,
    TodoWordingResult,
)
from app.services.next_session import verified_next_session
from app.services.transcript_store import TranscriptStore

SESSION_INSIGHTS_PROMPT_VERSION = "v0.15.0"
CACHE_COMPATIBLE_PROMPT_VERSIONS = {
    SESSION_INSIGHTS_PROMPT_VERSION,
    "v0.14.0",
    "v0.13.0",
    "v0.12.0",
    "v0.11.0",
    "v0.10.3",
    "v0.10.2",
    "v0.10.1",
    "v0.10.0",
    "v0.9.2",
    "v0.9.1",
    "v0.9.0",
    "v0.8.0",
}
MAX_GENERATION_ATTEMPTS = 2
CALENDAR_DAYS = 22
# Every new summary uses these headings in this order. The app opens the first section, so the
# takeaways lead. Older summaries can also have a today_focus section.
SUMMARY_HEADINGS: dict[InsightSectionKey, str] = {
    "key_takeaways": "Key takeaways",
    "today_focus": "Today's focus",
    "explored_practised": "What you explored",
    "agreements": "What you agreed",
    "additional_topics": "Other points",
    "next_time": "For next time",
}
_MOTIVATION_ONLY_TODO_TITLE = re.compile(
    r"^(?:try\s+(?:to\s+)?)?(?:start(?:ing)?|get(?:ting)?\s+started)\s+(?:before|without|even\s+if)\b"
    r"|^(?:try\s+)?tak(?:e|ing)\s+(?:a|the)\s+first\s+step\b",
    re.IGNORECASE,
)
_CONDITIONAL_TODO = re.compile(r"\b(?:if|unless|provided that|only when)\b", re.IGNORECASE)
_NEXT_SESSION_BOUNDARY = re.compile(
    r"(?:if that happens )?before (?:we (?:next meet|meet next|meet again)"
    r"|(?:the|our|your) next (?:session|appointment|meeting))",
    re.IGNORECASE,
)
logger = get_logger("services.session_insights")


class SessionInsightsError(Exception):
    """Base error raised while generating or storing session insights."""


class TranscriptNotFoundForInsightsError(SessionInsightsError):
    """Raised when insights are requested before transcription is complete."""


class InsightsNotConfiguredError(SessionInsightsError):
    """Raised when no OpenAI API key is configured."""


class InsightsProviderError(SessionInsightsError):
    """Raised when the insights provider request fails."""

    def __init__(
        self,
        message: str,
        *,
        provider_error_type: str | None = None,
        status_code: int | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider_error_type = provider_error_type
        self.status_code = status_code
        self.request_id = request_id


class InsightsTimeoutError(InsightsProviderError):
    """The provider did not complete within the synchronous request budget."""


class InsightsInProgressError(SessionInsightsError):
    """A request is already generating insights for this recording."""


class InsightsValidationError(SessionInsightsError):
    """Raised when a structured result is not supported by its transcript evidence."""

    def __init__(self, message: str, *, reason: str, correction: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        # Sent back to the model on a retry. Name fields and checked IDs, never generated text.
        self.correction = correction or f"{message}."


class InsightsStorageError(SessionInsightsError):
    """Raised when completed insights cannot be loaded or saved."""


class InsightsGenerator(Protocol):
    model: str
    reasoning_effort: str

    def generate(
        self,
        recording_id: UUID,
        prompt: str,
        input_data: dict[str, object],
    ) -> SessionInsightsResult: ...


class TodoWordingGenerator(Protocol):
    def generate(
        self, recording_id: UUID, prompt: str, input_data: dict[str, object]
    ) -> TodoWordingResult: ...


def _to_draft_result(result: SessionInsightsResult) -> SessionInsightsDraftResult:
    item_number = 1
    sections: list[InsightDraftSection] = []
    for section in result.sections:
        bullets: list[InsightDraftBullet] = []
        for bullet in section.bullets:
            bullets.append(
                InsightDraftBullet(
                    **bullet.model_dump(),
                    item_id=f"B{item_number}",
                )
            )
            item_number += 1
        sections.append(
            InsightDraftSection(
                key=section.key,
                heading=section.heading,
                bullets=bullets,
            )
        )

    return SessionInsightsDraftResult(
        **result.model_dump(exclude={"sections"}),
        sections=sections,
    )


def _to_generated_result(result: SessionInsightsDraftResult) -> SessionInsightsResult:
    payload = result.model_dump()
    for section in payload["sections"]:
        for bullet in section["bullets"]:
            bullet.pop("item_id")
    return SessionInsightsResult.model_validate(payload)


def _with_summary_layout(result: SessionInsightsResult) -> SessionInsightsResult:
    order = list(SUMMARY_HEADINGS)
    sections = [
        section.model_copy(update={"heading": SUMMARY_HEADINGS[section.key]})
        for section in sorted(result.sections, key=lambda section: order.index(section.key))
    ]
    return result.model_copy(update={"sections": sections})


def _next_candidate_id(result: SessionInsightsResult) -> str:
    numbers = (
        int(candidate.id[1:])
        for candidate in result.action_candidates
        if re.fullmatch(r"C\d+", candidate.id)
    )
    return f"C{max(numbers, default=0) + 1}"


def _default_mood_configuration() -> RecordMoodConfiguration:
    return RecordMoodConfiguration(
        input_kind="numeric_0_10",
        context_enabled=True,
        scale_origin="moodi_default",
        scale=MoodScaleDefinition(
            id="overall-day-mood-0-10-v1",
            construct="overall_day_mood",
            minimum=0,
            maximum=10,
            minimum_label="worst",
            maximum_label="best",
            direction="low_to_high",
            version="1",
        ),
    )


def _with_mood_suggestion(result: SessionInsightsResult) -> SessionInsightsResult:
    if result.mood_tracking_declined or any(
        isinstance(candidate, RecordMoodCandidate) for candidate in result.action_candidates
    ):
        return result
    suggestion = RecordMoodCandidate(
        id=_next_candidate_id(result),
        type="record_mood",
        state="review_ready",
        actor="client",
        exact_task="Record mood",
        source_excerpt="",
        frequency="as needed",
        timing=None,
        reference_period="whole day",
        start_date=None,
        end_date=None,
        configuration=_default_mood_configuration(),
        unknowns=[],
        source_ids=[],
    )
    return result.model_copy(update={"action_candidates": [*result.action_candidates, suggestion]})


def schedule_calendar(session_date: date | None) -> dict[str, str]:
    if session_date is None:
        return {}
    days = (session_date + timedelta(days=offset) for offset in range(CALENDAR_DAYS))
    return {day.isoformat(): WEEKDAYS[day.weekday()] for day in days}


def _with_agreed_next_session(
    result: SessionInsightsResult, segments: list[dict[str, str]], session_date: date | None
) -> SessionInsightsResult:
    """Keep the proposed appointment only as far as the transcript and the summary prove it."""
    if result.next_session is None:
        return result
    points = [
        bullet.text
        for section in result.sections
        if section.key == "next_time"
        for bullet in section.bullets
    ]
    agreed = verified_next_session(result.next_session, segments, session_date, points)
    if result.status != "draft":
        agreed = None
    return result.model_copy(update={"next_session": agreed})


def _with_possible_dates(
    result: SessionInsightsResult, session_date: date | None
) -> SessionInsightsResult:
    """Drop a suggested date before the session. The client is then asked to choose one."""

    def checked(candidate: ActionCandidate) -> ActionCandidate:
        schedule = candidate.suggested_schedule
        if not (session_date and schedule and schedule.date and schedule.date < session_date):
            return candidate
        return candidate.model_copy(
            update={"suggested_schedule": schedule.model_copy(update={"date": None})}
        )

    return result.model_copy(
        update={"action_candidates": [checked(item) for item in result.action_candidates]}
    )


@dataclass(frozen=True)
class CompletedSessionInsights:
    recording_id: UUID
    draft_id: str
    source_version: str
    prompt_version: str
    model: str
    request_fingerprint: str
    generated_at: datetime
    result: SessionInsightsResult
    session_date: date | None = None

    def response(self, *, include_todos: bool = True) -> SessionInsightsResponse:
        result = self.result if include_todos else SessionInsightsService.without_todos(self.result)
        return SessionInsightsResponse(
            recording_id=self.recording_id,
            draft_id=self.draft_id,
            source_version=self.source_version,
            prompt_version=self.prompt_version,
            model=self.model,
            generated_at=self.generated_at,
            session_date=self.session_date,
            result=_to_draft_result(result),
        )


class SessionInsightsService:
    def __init__(
        self,
        directory: Path,
        transcript_store: TranscriptStore,
        generator: InsightsGenerator,
        prompt_path: Path,
        todo_wording_generator: TodoWordingGenerator,
        todo_wording_prompt_path: Path,
        content_lock: AbstractContextManager | None = None,
    ) -> None:
        self.directory = directory
        self.transcript_store = transcript_store
        self.generator = generator
        self.prompt = prompt_path.read_text(encoding="utf-8")
        self.todo_wording_generator = todo_wording_generator
        self.todo_wording_prompt = todo_wording_prompt_path.read_text(encoding="utf-8")
        self._in_progress: set[UUID] = set()
        self._in_progress_lock = Lock()
        self._content_lock = content_lock or nullcontext()

    def generate(
        self,
        recording_id: UUID,
        session_date: date | None,
    ) -> CompletedSessionInsights:
        with self._in_progress_lock:
            if recording_id in self._in_progress:
                raise InsightsInProgressError(
                    "Session insights are already being generated. Try again shortly."
                )
            self._in_progress.add(recording_id)
        try:
            return self._generate(recording_id, session_date)
        finally:
            with self._in_progress_lock:
                self._in_progress.discard(recording_id)

    def _generate(
        self,
        recording_id: UUID,
        session_date: date | None,
    ) -> CompletedSessionInsights:
        transcript = self.transcript_store.load(recording_id)
        if transcript is None:
            raise TranscriptNotFoundForInsightsError(
                "Generate a transcript before requesting session insights"
            )

        segments = [
            {
                "id": f"S{index}",
                "origin": "transcript",
                "role": turn.role,
                "text": turn.text,
            }
            for index, turn in enumerate(transcript.turns, start=1)
        ]
        source_version = self._source_version(segments)
        input_data: dict[str, object] = {
            "session_id": str(recording_id),
            "source_version": source_version,
            "session_date": session_date.isoformat() if session_date else None,
            "coverage": "complete_for_input",
            "preferred_variant": None,
            "output_language": "en",
            "role_attribution": "model_inferred",
            "segments": segments,
        }
        request_fingerprint = self._request_fingerprint(input_data)

        cached = self._load(recording_id)
        if (
            cached is not None
            and cached.prompt_version in CACHE_COMPATIBLE_PROMPT_VERSIONS
            and cached.request_fingerprint
            == self._request_fingerprint(input_data, prompt_version=cached.prompt_version)
        ):
            logger.info(
                "Reusing saved session insights because the input and generation settings match. | "
                "event=insights_cache_hit recording_id=%s source_version=%s prompt_version=%s "
                "model=%s",
                recording_id,
                source_version,
                cached.prompt_version,
                self.generator.model,
            )
            return cached

        started_at = monotonic()
        logger.info(
            "Generating new session insights; no matching saved result is available. | "
            "event=insights_started recording_id=%s source_version=%s prompt_version=%s model=%s",
            recording_id,
            source_version,
            SESSION_INSIGHTS_PROMPT_VERSION,
            self.generator.model,
        )

        result: SessionInsightsResult | None = None
        # Reading a weekday from a list is more reliable than working it out.
        model_input = input_data | {"calendar": schedule_calendar(session_date)}
        prompt = self.prompt
        for attempt in range(1, MAX_GENERATION_ATTEMPTS + 1):
            try:
                candidate = self.generator.generate(recording_id, prompt, model_input)
            except InsightsProviderError as error:
                if (
                    error.provider_error_type
                    not in {
                        "ValidationError",
                        "InvalidSessionInsightsResponse",
                    }
                    or attempt == MAX_GENERATION_ATTEMPTS
                ):
                    raise
                logger.warning(
                    "OpenAI returned an invalid session insights response; retrying generation. | "
                    "event=insights_provider_response_invalid recording_id=%s "
                    "provider_error_type=%s attempt=%s max_attempts=%s",
                    recording_id,
                    error.provider_error_type,
                    attempt,
                    MAX_GENERATION_ATTEMPTS,
                )
                prompt = self._retry_prompt("It did not match the response schema.")
                continue
            # Nothing is lost by dropping an empty section, so it is not worth another request.
            candidate = candidate.model_copy(
                update={"sections": [item for item in candidate.sections if item.bullets]}
            )
            candidate, omitted_mentions = self._omit_unlinked_activity_mentions(
                candidate, input_data
            )
            if omitted_mentions:
                logger.warning(
                    "Removed activity mentions without matching transcript evidence. | "
                    "event=insights_activity_mentions_omitted recording_id=%s count=%s attempt=%s",
                    recording_id,
                    omitted_mentions,
                    attempt,
                )
            candidate, omitted_actions = self._omit_unsupported_activity_candidates(
                candidate, input_data
            )
            if omitted_actions:
                logger.warning(
                    "Removed proposed activity actions without sufficient transcript support. | "
                    "event=insights_activity_candidates_omitted recording_id=%s "
                    "count=%s attempt=%s",
                    recording_id,
                    omitted_actions,
                    attempt,
                )
            candidate, recovered_mood = self._recover_explicit_mood_commitment(
                candidate, input_data
            )
            if recovered_mood:
                logger.info(
                    "Restored a proposed mood action from an explicit transcript commitment. | "
                    "event=insights_explicit_mood_candidate_recovered recording_id=%s attempt=%s",
                    recording_id,
                    attempt,
                )
            candidate = self._without_safety_flags(candidate)
            if attempt == MAX_GENERATION_ATTEMPTS:
                # One to-do the model cannot support should not cost the person the whole summary.
                candidate, omitted_todos = self._omit_unsupported_todos(candidate, input_data)
                if omitted_todos:
                    logger.warning(
                        "Removed proposed to-dos without sufficient transcript support. | "
                        "event=insights_todo_candidates_omitted recording_id=%s count=%s "
                        "attempt=%s",
                        recording_id,
                        omitted_todos,
                        attempt,
                    )
            try:
                self._validate(candidate, input_data)
            except InsightsValidationError as error:
                logger.warning(
                    "Session insights failed evidence validation; %s. | "
                    "event=insights_validation_failed recording_id=%s reason=%s "
                    "attempt=%s max_attempts=%s",
                    "retrying generation"
                    if attempt < MAX_GENERATION_ATTEMPTS
                    else "no attempts remain",
                    recording_id,
                    error.reason,
                    attempt,
                    MAX_GENERATION_ATTEMPTS,
                )
                if attempt == MAX_GENERATION_ATTEMPTS:
                    raise
                prompt = self._retry_prompt(error.correction)
            else:
                result = self._collapse_todos(candidate)
                break

        if result is None:
            raise InsightsValidationError(
                "Session insights failed evidence validation",
                reason="missing_valid_result",
            )
        result = self._refine_todo_wording(recording_id, result, segments)
        result = _with_possible_dates(result, session_date)
        result = _with_agreed_next_session(result, segments, session_date)
        result = _with_summary_layout(_with_mood_suggestion(result))

        completed = CompletedSessionInsights(
            session_date=session_date,
            recording_id=recording_id,
            draft_id=self._draft_id(request_fingerprint, result),
            source_version=source_version,
            prompt_version=SESSION_INSIGHTS_PROMPT_VERSION,
            model=self.generator.model,
            request_fingerprint=request_fingerprint,
            generated_at=datetime.now(UTC),
            result=result,
        )
        with self._content_lock:
            self._save(completed)
        logger.info(
            "Session insights passed validation and were saved to local storage. | "
            "event=insights_completed recording_id=%s source_version=%s model=%s fact_count=%s "
            "candidate_count=%s section_count=%s duration_ms=%s",
            recording_id,
            source_version,
            self.generator.model,
            len(result.facts),
            len(result.action_candidates),
            len(result.sections),
            round((monotonic() - started_at) * 1000),
        )
        return completed

    def _retry_prompt(self, correction: str) -> str:
        return (
            f"{self.prompt}\nThe previous response could not be used. {correction} "
            "Return the complete corrected result."
        )

    def _refine_todo_wording(
        self, recording_id: UUID, result: SessionInsightsResult, segments: list[dict[str, str]]
    ) -> SessionInsightsResult:
        fallbacks = [
            self._todo_before_wording(item) if isinstance(item, TodoCandidate) else item
            for item in result.action_candidates
        ]
        todos = [item for item in fallbacks if isinstance(item, TodoCandidate)]
        if not todos:
            return result

        evidence = {segment["id"]: segment for segment in segments}
        positions = {segment["id"]: index for index, segment in enumerate(segments)}
        # Nearby turns can identify the concrete step when a cited turn discusses its purpose.
        context = {
            item.id: [
                segments[index]
                for index in sorted(
                    {
                        nearby
                        for source_id in item.source_ids
                        for nearby in range(
                            max(0, positions[source_id] - 2),
                            min(len(segments), positions[source_id] + 3),
                        )
                    }
                )
            ]
            for item in todos
        }
        input_data = {
            "tasks": [
                {
                    "candidate_id": item.id,
                    "exact_task": item.exact_task,
                    "timing": item.timing,
                    "preserve_task_details": self._preserve_todo_details(item),
                    "evidence": [evidence[source_id] for source_id in item.source_ids],
                    "nearby_turns": context[item.id],
                }
                for item in todos
            ],
            "specialized_actions": [
                {
                    "type": item.type,
                    "exact_task": item.exact_task,
                    "agreed_activity": item.agreed_activity
                    if isinstance(item, EnjoyableActivityCandidate)
                    else None,
                }
                for item in result.action_candidates
                if not isinstance(item, TodoCandidate)
            ],
        }
        wording = None
        try:
            wording = self.todo_wording_generator.generate(
                recording_id, self.todo_wording_prompt, input_data
            )
        except InsightsProviderError as error:
            logger.warning(
                "Using extracted To-do wording after the second pass failed. | "
                "event=todo_wording_fallback recording_id=%s reason=%s "
                "status_code=%s request_id=%s",
                recording_id,
                error.provider_error_type or "provider_error",
                error.status_code,
                error.request_id,
            )
        by_id = {item.candidate_id: item for item in wording.tasks} if wording else {}
        if wording and (
            len(by_id) != len(wording.tasks) or set(by_id) != {item.id for item in todos}
        ):
            logger.warning(
                "Using extracted To-do wording because returned candidate IDs did not match. | "
                "event=todo_wording_fallback recording_id=%s reason=candidate_id_mismatch",
                recording_id,
            )
            by_id = {}

        kept: list[ActionCandidate] = []
        omitted: set[str] = set()
        for item in fallbacks:
            if isinstance(item, TodoCandidate):
                edit = by_id.get(item.id)
                if edit is not None and edit.decision == "omit":
                    omitted.add(item.id)
                    continue
                if (
                    edit is not None
                    and edit.decision == "keep"
                    and any(
                        segment["id"] == edit.behavior_source_id
                        and self._normalize_excerpt(edit.behavior_excerpt)
                        in self._normalize_excerpt(segment["text"])
                        for segment in context[item.id]
                    )
                ):
                    item = item.model_copy(
                        update={
                            "title": edit.title.strip(),
                            "exact_task": self._todo_text(edit),
                            "extracted_task": item.exact_task,
                            "source_ids": list(
                                dict.fromkeys([*item.source_ids, edit.behavior_source_id])
                            ),
                        }
                    )
                if _MOTIVATION_ONLY_TODO_TITLE.search((item.title or item.exact_task).strip()):
                    omitted.add(item.id)
                    continue
            kept.append(item)
        return self._rewrite_candidate_references(result, kept, omitted_ids=omitted)

    @staticmethod
    def _todo_before_wording(item: TodoCandidate) -> TodoCandidate:
        normalize = SessionInsightsService._normalize_excerpt
        if (
            item.timing
            and _CONDITIONAL_TODO.search(item.exact_task)
            and _NEXT_SESSION_BOUNDARY.fullmatch(item.timing.strip())
            and normalize(item.timing) in normalize(item.exact_task)
        ):
            # The task already carries the condition's window without a separate due date.
            item = item.model_copy(update={"timing": None, "suggested_schedule": None})
        return item.model_copy(update={"extracted_task": None})

    @staticmethod
    def _todo_text(wording: TodoWording) -> str:
        """Plain text that the person can edit. The app styles each "• Label: text" line."""
        text = " ".join(wording.brief.split())
        points = [
            f"• {point.label}: {detail}"
            for point in wording.points
            if (detail := SessionInsightsService._complete_point(point.text))
        ]
        return "\n".join([text, "", *points] if points else [text])

    @staticmethod
    def _complete_point(text: str) -> str:
        """Drop the unfinished end of a point that the provider stopped at the schema limit."""
        detail = " ".join(text.split())
        if len(text) < TODO_POINT_LENGTH or detail.endswith((".", "!", "?", "”", '"')):
            return detail
        end = max(detail.rfind("."), detail.rfind(";"))
        if end < 0:
            end = detail.rfind(",")
        return f"{detail[:end].rstrip()}." if end > 0 else ""

    @staticmethod
    def _preserve_todo_details(candidate: TodoCandidate) -> bool:
        return candidate.preserve_task_details or bool(
            _CONDITIONAL_TODO.search(candidate.exact_task)
        )

    @staticmethod
    def _source_version(segments: list[dict[str, str]]) -> str:
        canonical = json.dumps(segments, ensure_ascii=False, separators=(",", ":"))
        return f"sha256:{hashlib.sha256(canonical.encode()).hexdigest()}"

    def _request_fingerprint(
        self,
        input_data: dict[str, object],
        *,
        prompt_version: str = SESSION_INSIGHTS_PROMPT_VERSION,
    ) -> str:
        canonical = json.dumps(
            {
                "input": input_data,
                "model": self.generator.model,
                "reasoning_effort": self.generator.reasoning_effort,
                "prompt_version": prompt_version,
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        return hashlib.sha256(canonical.encode()).hexdigest()

    @staticmethod
    def _draft_id(request_fingerprint: str, result: SessionInsightsResult) -> str:
        canonical = json.dumps(
            {
                "request_fingerprint": request_fingerprint,
                "result": result.model_dump(mode="json"),
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        return f"sha256:{hashlib.sha256(canonical.encode()).hexdigest()}"

    def load_completed(self, recording_id: UUID) -> CompletedSessionInsights | None:
        return self._load(recording_id)

    @staticmethod
    def _omit_unlinked_activity_mentions(
        result: SessionInsightsResult, input_data: dict[str, object]
    ) -> tuple[SessionInsightsResult, int]:
        segments = input_data.get("segments")
        if not isinstance(segments, list):
            return result, 0
        source_ids = {segment["id"] for segment in segments}
        omitted = 0
        candidates = []
        for candidate in result.action_candidates:
            if not isinstance(candidate, EnjoyableActivityCandidate):
                candidates.append(candidate)
                continue
            valid_mentions = [
                mention
                for mention in candidate.activity_mentions
                if set(mention.source_ids) <= source_ids
            ]
            omitted += len(candidate.activity_mentions) - len(valid_mentions)
            candidates.append(candidate.model_copy(update={"activity_mentions": valid_mentions}))
        return result.model_copy(update={"action_candidates": candidates}), omitted

    @staticmethod
    def _normalize_excerpt(text: str) -> str:
        normalized = unicodedata.normalize("NFKC", text).translate(
            str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-"})
        )
        return " ".join(normalized.casefold().split())

    @staticmethod
    def _recover_explicit_mood_commitment(
        result: SessionInsightsResult, input_data: dict[str, object]
    ) -> tuple[SessionInsightsResult, bool]:
        if result.status != "draft" or any(
            candidate.type == "record_mood" for candidate in result.action_candidates
        ):
            return result, False
        segments = input_data.get("segments")
        if not isinstance(segments, list):
            return result, False

        commitment = re.compile(
            r"(?:^|(?<=[.!?])\s+)I(?:['’]ll| will|['’]m going to| plan to)\s+"
            r"(?:rate|record|log|track|write down)\s+"
            r"(?:my\s+|the\s+)?(?:overall\s+|daily\s+)?mood\b",
            re.IGNORECASE,
        )
        retraction = re.compile(
            r"\bI\s+(?:won['’]t|will not|decided not to|changed my mind about|"
            r"am not going to)\s+(?:\w+\s+){0,5}?(?:rate|record|log|track|"
            r"write down)?\s*(?:my\s+|the\s+)?mood\b",
            re.IGNORECASE,
        )
        for index, segment in enumerate(segments):
            if segment.get("role") != "client" or not isinstance(segment.get("text"), str):
                continue
            text = segment["text"]
            match = commitment.search(text)
            if match is None:
                continue
            sentence_end = re.search(r"[.!?]", text[match.end() :])
            end = match.end() + sentence_end.end() if sentence_end else len(text)
            task = text[match.start() : end].strip()
            if re.search(r"\b(?:if|maybe|might|probably)\b", task, re.IGNORECASE):
                continue
            later_client_text = [text[end:]] + [
                later["text"]
                for later in segments[index + 1 :]
                if later.get("role") == "client" and isinstance(later.get("text"), str)
            ]
            if any(retraction.search(later_text) for later_text in later_client_text):
                continue
            frequency_match = re.search(
                r"\b(?:each|every)\s+(?:morning|evening|day|night|week)\b"
                r"|\b(?:daily|weekly|once a day)\b",
                task,
                re.IGNORECASE,
            )
            timing_match = re.search(
                r"\b(?:around|at)\s+(?:\d{1,2}(?::\d{2})?\s*(?:am|pm)?|"
                r"one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b",
                task,
                re.IGNORECASE,
            )
            optional_energy = bool(
                re.search(r"\bI\s+can\s+add\s+an?\s+energy\s+rating\b", text, re.I)
            )
            candidate = RecordMoodCandidate(
                id=_next_candidate_id(result),
                type="record_mood",
                state="review_ready",
                actor="client",
                exact_task=task,
                source_excerpt=task,
                what_to_record=["mood", "energy"] if optional_energy else ["mood"],
                frequency=frequency_match.group() if frequency_match else "as needed",
                timing=timing_match.group() if timing_match else None,
                reference_period="whole day",
                start_date=None,
                end_date=None,
                duration_days=14,
                configuration=_default_mood_configuration(),
                unknowns=[],
                source_ids=[segment["id"]],
            )
            return result.model_copy(
                update={"action_candidates": [*result.action_candidates, candidate]}
            ), True
        return result, False

    @staticmethod
    def _omit_unsupported_activity_candidates(
        result: SessionInsightsResult, input_data: dict[str, object]
    ) -> tuple[SessionInsightsResult, int]:
        segments = input_data.get("segments")
        if not isinstance(segments, list):
            return result, 0
        segments_by_id = {segment["id"]: segment["text"] for segment in segments}
        kept = []
        omitted_ids = set()
        for candidate in result.action_candidates:
            if not isinstance(candidate, EnjoyableActivityCandidate):
                kept.append(candidate)
                continue
            excerpt = SessionInsightsService._normalize_excerpt(candidate.source_excerpt)
            if (
                not candidate.exact_task.strip()
                or not candidate.source_ids
                or not set(candidate.source_ids) <= segments_by_id.keys()
                or not excerpt
                or not any(
                    excerpt in SessionInsightsService._normalize_excerpt(segments_by_id[source_id])
                    for source_id in candidate.source_ids
                )
            ):
                omitted_ids.add(candidate.id)
            else:
                kept.append(candidate)
        if omitted_ids:
            result = SessionInsightsService._omit_with_flag(
                result,
                kept,
                omitted_ids,
                "An activity action was omitted because its transcript evidence "
                "could not be verified.",
            )
        collapsed, duplicate_count = SessionInsightsService._collapse_activity_candidates(result)
        return collapsed, len(omitted_ids) + duplicate_count

    @staticmethod
    def _omit_unsupported_todos(
        result: SessionInsightsResult, input_data: dict[str, object]
    ) -> tuple[SessionInsightsResult, int]:
        segments = input_data.get("segments")
        if not isinstance(segments, list):
            return result, 0
        omitted_ids = {
            item.id
            for item in result.action_candidates
            if isinstance(item, TodoCandidate)
            and SessionInsightsService._candidate_error(item, segments) is not None
        }
        if not omitted_ids:
            return result, 0
        return SessionInsightsService._omit_with_flag(
            result,
            [item for item in result.action_candidates if item.id not in omitted_ids],
            omitted_ids,
            "A to-do was left out because it could not be matched to the transcript.",
        ), len(omitted_ids)

    @staticmethod
    def _omit_with_flag(
        result: SessionInsightsResult,
        kept: list[ActionCandidate],
        omitted_ids: set[str],
        detail: str,
    ) -> SessionInsightsResult:
        result = SessionInsightsService._rewrite_candidate_references(
            result, kept, omitted_ids=omitted_ids
        )
        flag = InsightReviewFlag(
            code="missing_action_detail", detail=detail, source_ids=[], candidate_ids=[]
        )
        return result.model_copy(update={"review_flags": [*result.review_flags, flag]})

    @staticmethod
    def _candidate_error(
        candidate: ActionCandidate, segments: list[dict[str, str]]
    ) -> InsightsValidationError | None:
        normalize = SessionInsightsService._normalize_excerpt
        texts = {segment["id"]: normalize(segment["text"]) for segment in segments}
        if (
            not candidate.exact_task.strip()
            or not candidate.source_excerpt.strip()
            or not candidate.source_ids
            or not set(candidate.source_ids) <= texts.keys()
        ):
            return InsightsValidationError(
                "A candidate has invalid evidence",
                reason="invalid_candidate_evidence",
                correction=(
                    f"{candidate.id} needs an exact_task, a source_excerpt, and source_ids that "
                    "use only the supplied segment IDs."
                ),
            )
        cited = {source_id: texts[source_id] for source_id in candidate.source_ids}
        excerpt = normalize(candidate.source_excerpt)
        if not any(excerpt in text for text in cited.values()):
            return InsightsValidationError(
                "A candidate excerpt is not present in its cited evidence",
                reason="invalid_candidate_excerpt",
                correction=(
                    f"The source_excerpt of {candidate.id} must be copied word for word from one "
                    "of the segments in its source_ids."
                ),
            )
        if not isinstance(candidate, TodoCandidate):
            return None
        client_ids = {segment["id"] for segment in segments if segment.get("role") == "client"}
        if not any(excerpt in text for key, text in cited.items() if key in client_ids):
            return InsightsValidationError(
                "A to-do has no client evidence",
                reason="invalid_todo_evidence",
                correction=(
                    f"The source_excerpt of {candidate.id} must quote the client's own commitment "
                    "or assent, and source_ids must include that client segment."
                ),
            )
        if candidate.timing is not None and (
            not candidate.timing.strip()
            or not any(normalize(candidate.timing) in text for text in cited.values())
        ):
            return InsightsValidationError(
                "A to-do has invalid timing evidence",
                reason="invalid_todo_evidence",
                correction=(
                    f"The timing of {candidate.id} must be a phrase copied word for word from one "
                    "of the segments in its source_ids, or null."
                ),
            )
        return None

    @staticmethod
    def _rewrite_candidate_references(
        result: SessionInsightsResult,
        candidates: list[ActionCandidate],
        *,
        replacements: dict[str, str] | None = None,
        omitted_ids: set[str] | None = None,
    ) -> SessionInsightsResult:
        replacements = replacements or {}
        omitted_ids = omitted_ids or set()

        def rewrite(ids: list[str]) -> list[str]:
            return list(
                dict.fromkeys(
                    replacements.get(identifier, identifier)
                    for identifier in ids
                    if identifier not in omitted_ids
                )
            )

        sections = [
            section.model_copy(
                update={
                    "bullets": [
                        bullet.model_copy(update={"candidate_ids": rewrite(bullet.candidate_ids)})
                        for bullet in section.bullets
                    ]
                }
            )
            for section in result.sections
        ]
        flags = [
            flag.model_copy(update={"candidate_ids": rewrite(flag.candidate_ids)})
            for flag in result.review_flags
        ]
        return result.model_copy(
            update={
                "action_candidates": candidates,
                "sections": sections,
                "review_flags": flags,
            }
        )

    @staticmethod
    def _collapse_activity_candidates(
        result: SessionInsightsResult,
    ) -> tuple[SessionInsightsResult, int]:
        first: EnjoyableActivityCandidate | None = None
        kept: list[RecordMoodCandidate | EnjoyableActivityCandidate | PracticeCandidate] = []
        replacements: dict[str, str] = {}
        mentions: list[ActivityMention] = []
        seen_mentions: set[str] = set()

        def include(mention: ActivityMention) -> None:
            key = SessionInsightsService._normalize_excerpt(mention.label)
            if key and key not in seen_mentions:
                seen_mentions.add(key)
                mentions.append(mention)

        for candidate in result.action_candidates:
            if not isinstance(candidate, EnjoyableActivityCandidate):
                kept.append(candidate)
                continue
            if first is None:
                first = candidate
                kept.append(candidate)
            else:
                replacements[candidate.id] = first.id
                if candidate.agreed_activity:
                    include(
                        ActivityMention(
                            label=candidate.agreed_activity, source_ids=candidate.source_ids
                        )
                    )
            for mention in candidate.activity_mentions:
                include(mention)
        if not replacements or first is None:
            return result, 0
        merged = first.model_copy(update={"activity_mentions": mentions})
        kept = [merged if candidate is first else candidate for candidate in kept]
        return SessionInsightsService._rewrite_candidate_references(
            result, kept, replacements=replacements
        ), len(replacements)

    @staticmethod
    def without_todos(result: SessionInsightsResult) -> SessionInsightsResult:
        omitted = {item.id for item in result.action_candidates if isinstance(item, TodoCandidate)}
        if not omitted:
            return result
        return SessionInsightsService._rewrite_candidate_references(
            result,
            [item for item in result.action_candidates if item.id not in omitted],
            omitted_ids=omitted,
        )

    @staticmethod
    def _without_safety_flags(result: SessionInsightsResult) -> SessionInsightsResult:
        """Drop safety flags, and any action that rests only on the turns they cite.

        The conversation already happened with a therapist, so the summary records a sensitive topic
        like any other. Live check-ins make their own support decision.
        """
        flagged_ids: set[str] = set()
        flagged_sources: list[set[str]] = []
        for flag in result.review_flags:
            if flag.code == "safety_sensitive_content":
                flagged_ids.update(flag.candidate_ids)
                flagged_sources.append(set(flag.source_ids))

        omitted = {
            item.id
            for item in result.action_candidates
            if item.id in flagged_ids
            or (
                item.source_ids
                and any(set(item.source_ids) <= sources for sources in flagged_sources)
            )
        }
        flags = [item for item in result.review_flags if item.code != "safety_sensitive_content"]
        result = result.model_copy(update={"review_flags": flags})
        if not omitted:
            return result
        return SessionInsightsService._rewrite_candidate_references(
            result,
            [item for item in result.action_candidates if item.id not in omitted],
            omitted_ids=omitted,
        )

    @staticmethod
    def _collapse_todos(result: SessionInsightsResult) -> SessionInsightsResult:
        task_ids = {
            SessionInsightsService._normalize_excerpt(item.exact_task): item.id
            for item in result.action_candidates
            if not isinstance(item, TodoCandidate)
        }
        kept: list[ActionCandidate] = []
        replacements: dict[str, str] = {}
        for item in result.action_candidates:
            if isinstance(item, TodoCandidate):
                task = SessionInsightsService._normalize_excerpt(item.exact_task)
                if task in task_ids:
                    replacements[item.id] = task_ids[task]
                    continue
                task_ids[task] = item.id
            kept.append(item)
        if not replacements:
            return result
        return SessionInsightsService._rewrite_candidate_references(
            result, kept, replacements=replacements
        )

    @staticmethod
    def _validate(result: SessionInsightsResult, input_data: dict[str, object]) -> None:
        if result.session_id != input_data["session_id"]:
            raise InsightsValidationError("Session ID changed", reason="session_id_mismatch")
        if result.source_version != input_data["source_version"]:
            raise InsightsValidationError(
                "Source version changed", reason="source_version_mismatch"
            )

        segments = input_data["segments"]
        if not isinstance(segments, list):
            raise InsightsValidationError("Input segments are invalid", reason="invalid_input")
        source_ids = {segment["id"] for segment in segments}

        fact_ids = [fact.id for fact in result.facts]
        if sum(candidate.type == "record_mood" for candidate in result.action_candidates) > 1:
            raise InsightsValidationError(
                "Only one combined Record mood candidate is supported",
                reason="multiple_mood_candidates",
            )
        if (
            sum(
                isinstance(candidate, EnjoyableActivityCandidate)
                for candidate in result.action_candidates
            )
            > 1
        ):
            raise InsightsValidationError(
                "Only one enjoyable activity candidate is supported",
                reason="multiple_activity_candidates",
            )
        candidate_ids = [candidate.id for candidate in result.action_candidates]
        if len(fact_ids) != len(set(fact_ids)) or any(
            re.fullmatch(r"F\d+", identifier) is None for identifier in fact_ids
        ):
            raise InsightsValidationError("Fact IDs are invalid", reason="invalid_fact_ids")
        if len(candidate_ids) != len(set(candidate_ids)) or any(
            re.fullmatch(r"C\d+", identifier) is None for identifier in candidate_ids
        ):
            raise InsightsValidationError(
                "Candidate IDs are invalid", reason="invalid_candidate_ids"
            )

        for fact in result.facts:
            if (
                not fact.text.strip()
                or not fact.source_ids
                or not set(fact.source_ids) <= source_ids
            ):
                raise InsightsValidationError(
                    "A fact has invalid evidence",
                    reason="invalid_fact_evidence",
                    correction=(
                        f"{fact.id} needs text and source_ids that use only the supplied "
                        "segment IDs."
                    ),
                )

        for candidate in result.action_candidates:
            if error := SessionInsightsService._candidate_error(candidate, segments):
                raise error
            if isinstance(candidate, EnjoyableActivityCandidate):
                for mention in candidate.activity_mentions:
                    if not set(mention.source_ids) <= source_ids:
                        raise InsightsValidationError(
                            "An activity mention has invalid evidence",
                            reason="invalid_activity_mention_evidence",
                        )

        section_keys = [section.key for section in result.sections]
        if len(section_keys) != len(set(section_keys)):
            raise InsightsValidationError(
                "Section keys are duplicated", reason="duplicate_sections"
            )
        known_candidates = set(candidate_ids)
        for section in result.sections:
            if not section.heading.strip() or not section.bullets:
                raise InsightsValidationError("A section is empty", reason="empty_section")
            for bullet in section.bullets:
                if not bullet.text.strip():
                    raise InsightsValidationError(
                        "A section bullet is empty",
                        reason="empty_bullet",
                    )

        for flag in result.review_flags:
            if (
                not flag.detail.strip()
                or not set(flag.source_ids) <= source_ids
                or not set(flag.candidate_ids) <= known_candidates
            ):
                raise InsightsValidationError(
                    "A review flag has invalid references", reason="invalid_review_flag"
                )

        if result.status == "insufficient_source":
            if (
                result.primary_variant is not None
                or result.secondary_variant is not None
                or result.selection_note is not None
                or result.facts
                or result.action_candidates
                or result.sections
            ):
                raise InsightsValidationError(
                    "Insufficient source result contains draft content",
                    reason="invalid_insufficient_source",
                )
        else:
            if result.primary_variant is None or not result.facts or not result.sections:
                raise InsightsValidationError(
                    "Draft result is incomplete", reason="incomplete_draft"
                )
            if result.secondary_variant == result.primary_variant:
                raise InsightsValidationError("Variants must differ", reason="duplicate_variants")

    def _load(self, recording_id: UUID) -> CompletedSessionInsights | None:
        path = self.directory / f"{recording_id}.insights.json"
        if not path.is_file():
            return None

        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("prompt_version") not in {
                *CACHE_COMPATIBLE_PROMPT_VERSIONS,
                "v0.5.0",
                "v0.5.1",
                "v0.6.0",
                "v0.6.1",
                "v0.6.3",
                "v0.6.4",
                "v0.7.0",
                "v0.7.1",
            }:
                return None
            request_fingerprint = payload.pop("request_fingerprint")
            if "draft_id" not in payload:
                legacy_result = SessionInsightsResult.model_validate(payload["result"])
                payload["draft_id"] = self._draft_id(request_fingerprint, legacy_result)
                payload["result"] = _to_draft_result(legacy_result).model_dump(mode="json")
            response = SessionInsightsResponse.model_validate(payload)
            if response.recording_id != recording_id:
                raise ValueError("Insights recording ID does not match its filename")
            result = _to_generated_result(response.result)
            if response.draft_id != self._draft_id(request_fingerprint, result):
                raise ValueError("Insights draft ID does not match its contents")
            # Keep the saved draft ID so existing summary and action decisions stay valid.
            return CompletedSessionInsights(
                session_date=response.session_date,
                recording_id=response.recording_id,
                draft_id=response.draft_id,
                source_version=response.source_version,
                prompt_version=response.prompt_version,
                model=response.model,
                request_fingerprint=request_fingerprint,
                generated_at=response.generated_at,
                result=_with_mood_suggestion(self._without_safety_flags(result)),
            )
        except Exception as error:
            raise InsightsStorageError("Failed to load session insights") from error

    def _save(self, completed: CompletedSessionInsights) -> None:
        destination = self.directory / f"{completed.recording_id}.insights.json"
        temporary = self.directory / f".{completed.recording_id}.insights.tmp"
        payload = completed.response().model_dump(mode="json")
        payload["request_fingerprint"] = completed.request_fingerprint

        try:
            with temporary.open("x", encoding="utf-8") as output:
                json.dump(payload, output, ensure_ascii=False, indent=2)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(destination)
        except Exception as error:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise InsightsStorageError("Failed to save session insights") from error
