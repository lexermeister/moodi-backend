import hashlib
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

from app.core.logging import get_logger
from app.schemas.actions import MoodAction, MoodEntry
from app.schemas.mood_preparation import (
    GeneratedMoodReflection,
    MoodContextReference,
    MoodOpening,
    MoodPreparationFailure,
    MoodReflectionAnswer,
    MoodReflectionReply,
    MoodValidationReason,
)
from app.services.actions import ActionService
from app.services.activity_attempts import ActivityAttemptService
from app.services.practice_attempts import PracticeAttemptService
from app.services.session_insights_review import InsightsReviewError, SessionInsightsReviewService
from app.services.transcription import MoodPreparationProviderError, OpenAIMoodPreparationGenerator

logger = get_logger("services.mood_preparation")
DATE_TOKEN = re.compile(r"\{\{[dD]ate:(\d{4}-\d{2}-\d{2})\}\}")


class MoodPreparationService:
    def __init__(
        self,
        actions: ActionService,
        reviews: SessionInsightsReviewService,
        activities: ActivityAttemptService,
        practices: PracticeAttemptService,
        generator: OpenAIMoodPreparationGenerator,
    ) -> None:
        self.actions = actions
        self.reviews = reviews
        self.activities = activities
        self.practices = practices
        self.generator = generator
        prompts = Path(__file__).resolve().parents[1] / "prompts"
        self.prompt = (prompts / "mood_preparation_v2.txt").read_text(encoding="utf-8")
        self.adaptive_prompt = (prompts / "mood_preparation_v3.txt").read_text(encoding="utf-8")
        self.reflection_prompt = (prompts / "mood_reflection_v1.txt").read_text(encoding="utf-8")

    def prepare(self, action_id: UUID, entry_id: UUID, *, retry: bool = False) -> MoodEntry:
        entry, claimed = self.actions.claim_preparation(
            action_id, entry_id, self.generator.model, retry=retry
        )
        if not claimed:
            return entry
        preparation = entry.ai_preparation
        assert preparation is not None
        action = self.actions.load_action(action_id)
        assert isinstance(action, MoodAction)
        stage = "context"
        try:
            context, references = self.context(action, entry)
            for attempt in range(2):
                stage = "provider"
                preparation = preparation.model_copy(
                    update={"provider_attempts": preparation.provider_attempts + 1}
                )
                prompt = self.adaptive_prompt if entry.adaptive else self.prompt
                opening = self.generator.generate(action.recording_id, prompt, context)
                stage = "validation"
                try:
                    opening = self.normalize_dates(opening, context["current_local_date"])
                    self.validate(
                        opening, references, context["allowed_dates"], context["question_targets"]
                    )
                except ValueError as error:
                    validation_reason = self.validation_reason(error)
                    preparation = preparation.model_copy(
                        update={
                            "last_failure_reason": "invalid_response",
                            "last_validation_reason": validation_reason,
                        }
                    )
                    if attempt:
                        raise
                    logger.warning(
                        "Correcting mood preparation formatting. | "
                        "event=mood_preparation_correction recording_id=%s validation_reason=%s",
                        action.recording_id,
                        validation_reason,
                    )
                    context = {**context, "validation_feedback": validation_reason}
                else:
                    break
            cited = set(opening.source_ids)
            for question in opening.questions:
                cited.update(question.source_ids)
            used = [reference for reference in references if reference.id in cited]
            previous = preparation.opening
            if previous is not None:
                # Add the newly requested questions without rewriting existing visible content.
                opening = previous.model_copy(update={"questions": opening.questions})
                used = list(
                    {
                        (source.id, source.version): source
                        for source in [*preparation.sources, *used]
                    }.values()
                )
            preparation = preparation.model_copy(
                update={
                    "status": "ready",
                    "opening": opening,
                    "sources": used,
                    "generated_at": preparation.generated_at or datetime.now(UTC),
                    "failure_reason": None,
                }
            )
        except Exception as error:
            reason: MoodPreparationFailure = (
                error.reason
                if isinstance(error, MoodPreparationProviderError)
                else "invalid_response"
                if stage == "validation"
                else "provider_error"
                if stage == "provider"
                else "context_error"
            )
            validation_reason = self.validation_reason(error) if stage == "validation" else None
            # No context, prompts, entry content, or provider exception text enter logs/responses.
            logger.warning(
                "Could not prepare the mood opening. | "
                "event=mood_preparation_unavailable recording_id=%s stage=%s reason=%s "
                "validation_reason=%s",
                action.recording_id,
                stage,
                reason,
                validation_reason,
            )
            preparation = preparation.model_copy(
                update={
                    "status": "ready" if preparation.opening is not None else "unavailable",
                    "failure_reason": reason,
                    "last_failure_reason": reason,
                    "last_validation_reason": validation_reason
                    or preparation.last_validation_reason,
                }
            )
        return self.actions.finish_preparation(action_id, entry_id, preparation)

    def reflect(
        self, action_id: UUID, entry_id: UUID, expected_revision: int, *, retry: bool
    ) -> MoodEntry:
        entry, claimed = self.actions.claim_reflection(
            action_id, entry_id, self.generator.model, expected_revision, retry=retry
        )
        if not claimed:
            return entry
        reflection = entry.ai_reflection
        assert reflection is not None
        action = self.actions.load_action(action_id)
        assert isinstance(action, MoodAction)
        try:
            context, references = self.context(action, entry)
            for key in ("question_targets", "unfinished_answers", "recent_openings"):
                context.pop(key)
            current = MoodContextReference(
                id=f"entry:{entry.id}",
                kind="mood_entry",
                version=str(entry.revision),
                date=entry.values.relevant_date,
            )
            answers = entry.values.reflection_answers
            context = {
                "current_entry": {
                    **current.model_dump(mode="json"),
                    "data": entry.values.reflection_input(),
                },
                "remaining_questions": 2 - len(answers),
                **context,
            }
            references.append(current)
            for attempt in range(2):
                try:
                    generated = self.generator.generate_reflection(
                        action.recording_id, self.reflection_prompt, context
                    )
                    reply = self.validate_reflection(
                        generated,
                        references,
                        current.id,
                        answers,
                        context["current_local_date"],
                        context["allowed_dates"],
                    )
                except (MoodPreparationProviderError, ValueError) as error:
                    invalid = not isinstance(error, MoodPreparationProviderError) or (
                        error.reason == "invalid_response"
                    )
                    if attempt or not invalid:
                        raise
                    logger.info(
                        "Retrying an invalid reflection. | event=mood_reflection_validation_retry "
                        "recording_id=%s",
                        action.recording_id,
                    )
                    context = {**context, "format_retry": True}
                else:
                    break
            reflection = reflection.model_copy(
                update={
                    "status": "ready",
                    "reply": reply,
                    "sources": [
                        reference for reference in references if reference.id in reply.source_ids
                    ],
                }
            )
        except Exception as error:
            logger.warning(
                "Mood reflection unavailable. | event=mood_reflection_unavailable "
                "recording_id=%s error_type=%s",
                action.recording_id,
                type(error).__name__,
            )
            reflection = reflection.model_copy(update={"status": "unavailable"})
        return self.actions.finish_reflection(action_id, entry_id, reflection)

    @classmethod
    def validate_reflection(
        cls,
        reply: GeneratedMoodReflection,
        references: list[MoodContextReference],
        current_id: str,
        answers: list[MoodReflectionAnswer],
        current_local_date: str,
        allowed_dates: list[str],
    ) -> MoodReflectionReply:
        ids = set(reply.source_ids)
        if len(ids) != len(reply.source_ids) or not ids <= {ref.id for ref in references}:
            raise ValueError("Unknown or duplicate reflection evidence")
        if not answers and reply.kind != "question":
            raise ValueError("The first reflection must ask about the mood rating")
        if reply.kind == "finish":
            if reply.text is not None or ids:
                raise ValueError("Finish cannot contain generated prose")
            return MoodReflectionReply(kind="finish", text=None, source_ids=[])
        if not reply.text or not reply.text.strip():
            raise ValueError("Reflection text is empty")
        if re.search(r"\b\d{1,2}\s*(?:/\s*|out\s+of\s+)10\b", reply.text, re.I):
            raise ValueError("Reflection must leave out numeric ratings")
        if reply.kind == "question":
            if (
                len(answers) >= 2
                or current_id not in ids
                or reply.text.count("?") != 1
                or not reply.text.strip().endswith("?")
            ):
                raise ValueError("Expected one optional reflection question")
            if not answers and not re.search(r"\bmood\b", reply.text, re.I):
                raise ValueError("The first question must ask about mood")
            if answers:
                excerpt = " ".join((reply.answer_excerpt or "").casefold().split())
                latest_answer = " ".join(answers[-1].answer.casefold().split())
                if not excerpt or excerpt not in latest_answer:
                    raise ValueError("The follow-up must cite a detail from the latest answer")
        elif not answers or ids != {current_id}:
            raise ValueError("A proposed note must reflect a current answer only")
        text = (
            cls.normalize_date_text(reply.text.strip(), current_local_date)
            if reply.kind == "question"
            else reply.text.strip()
        )
        if reply.kind == "question":
            cls.validate_dates(text, allowed_dates)
        elif "{{" in text or "}}" in text:
            raise ValueError("A session note must use plain text")
        return MoodReflectionReply(kind=reply.kind, text=text, source_ids=reply.source_ids)

    @staticmethod
    def validation_reason(error: Exception) -> MoodValidationReason:
        return {
            "Invalid opening evidence": "invalid_opening_evidence",
            "Opening questions do not match the check-in": "invalid_question_targets",
            "Invalid question evidence": "invalid_question_evidence",
            "Empty opening": "empty_opening",
            "Invalid opening dates": "invalid_dates",
            "Opening contains unstable date references": "unstable_dates",
        }.get(str(error), "unknown")

    @staticmethod
    def normalize_date_text(text: str, current_local_date: str) -> str:
        # These calendar words have an exact anchor in the generation context. Save that
        # date so reopening tomorrow cannot change what the original question referred to.
        anchor = date.fromisoformat(current_local_date)

        def replace(match: re.Match[str]) -> str:
            word = match.group()
            day = anchor + timedelta(
                days={"today": 0, "yesterday": -1, "tomorrow": 1}[word.lower()]
            )
            token = "Date" if word[0].isupper() else "date"
            return "{{" + token + ":" + day.isoformat() + "}}"

        return re.sub(r"\b(today|yesterday|tomorrow)\b", replace, text, flags=re.I)

    @classmethod
    def normalize_dates(cls, opening: MoodOpening, current_local_date: str) -> MoodOpening:
        def normalize(text: str) -> str:
            return cls.normalize_date_text(text, current_local_date)

        normalized = opening.model_copy(
            update={
                "introduction": normalize(opening.introduction),
                "reflection_prompt": normalize(opening.reflection_prompt)
                if opening.reflection_prompt
                else None,
                "questions": [
                    question.model_copy(update={"text": normalize(question.text)})
                    for question in opening.questions
                ],
            }
        )
        # Date tokens can be longer than the calendar words they replace.
        return MoodOpening.model_validate(normalized.model_dump())

    @classmethod
    def validate(
        cls,
        opening: MoodOpening,
        references: list[MoodContextReference],
        allowed_dates: list[str],
        question_targets: list[str],
    ) -> None:
        known = {reference.id for reference in references}
        if not set(opening.source_ids) <= known or len(set(opening.source_ids)) != len(
            opening.source_ids
        ):
            raise ValueError("Invalid opening evidence")
        targets = [question.target for question in opening.questions]
        if len(targets) != len(set(targets)) or set(targets) != set(question_targets):
            raise ValueError("Opening questions do not match the check-in")
        for question in opening.questions:
            if (
                not question.text.strip()
                or not set(question.source_ids) <= known
                or len(set(question.source_ids)) != len(question.source_ids)
            ):
                raise ValueError("Invalid question evidence")
        text = " ".join(
            [
                opening.introduction,
                opening.reflection_prompt or "",
                *[question.text for question in opening.questions],
            ]
        )
        if not opening.introduction.strip() or (
            opening.reflection_prompt is not None and not opening.reflection_prompt.strip()
        ):
            raise ValueError("Empty opening")
        cls.validate_dates(text, allowed_dates)

    @staticmethod
    def validate_dates(text: str, allowed_dates: list[str]) -> None:
        if any(value not in allowed_dates for value in DATE_TOKEN.findall(text)):
            raise ValueError("Invalid opening dates")
        plain = DATE_TOKEN.sub("", text)
        if (
            "{{" in plain
            or "}}" in plain
            or re.search(
                r"\b(today|yesterday|tomorrow|last night|last week|this morning)\b", plain, re.I
            )
        ):
            raise ValueError("Opening contains unstable date references")

    def context(
        self, action: MoodAction, entry: MoodEntry, *, at: datetime | None = None
    ) -> tuple[dict[str, object], list[MoodContextReference]]:
        zone = ZoneInfo(entry.check_in_time_zone or action.settings.preferred_time_zone or "UTC")
        sources: list[dict[str, object]] = []
        references: list[MoodContextReference] = []

        def add(
            source_id: str, kind: str, version: str, source_date: date | None, data: object
        ) -> None:
            reference = MoodContextReference(
                id=source_id, kind=kind, version=version, date=source_date
            )
            references.append(reference)
            sources.append({**reference.model_dump(mode="json"), "data": data})

        add(
            f"agreement:{action.id}",
            "agreement",
            str(action.revision),
            None,
            {
                "task": action.settings.exact_task,
                "reference_period": action.settings.reference_period,
            },
        )
        # Reviews are single-subject in this demo. Sort by session occurrence, never review edits.
        sessions = []
        for path in self.reviews.directory.glob("*.insights-review.json"):
            recording_id = UUID(path.name.removesuffix(".insights-review.json"))
            try:
                review = self.reviews.load(recording_id)
            except InsightsReviewError:
                continue
            draft = self.actions.insights_service.load_completed(recording_id)
            if draft is None:
                continue
            transcript = self.actions.insights_service.transcript_store.load(recording_id)
            fallback = transcript.completed_at if transcript else draft.generated_at
            session_day = draft.session_date
            order_day = session_day or fallback.astimezone(zone).date()
            if order_day <= entry.values.relevant_date:
                sessions.append((order_day, fallback, str(recording_id), session_day, review))
        cutoff = entry.values.relevant_date - timedelta(days=14)
        latest = max(sessions, key=lambda item: item[:3]) if sessions else None
        if latest:
            cutoff, _, recording_id, session_day, review = latest
            for section in review.sections:
                for item in section.items:
                    if item.disposition != "removed" and item.displayed_text:
                        version = hashlib.sha256(
                            (review.source_version + item.displayed_text).encode()
                        ).hexdigest()
                        add(
                            f"insight:{recording_id}:{item.item_id}",
                            "reviewed_insight",
                            version,
                            session_day,
                            {
                                "text": item.displayed_text[:1200],
                                "provenance": item.provenance,
                                "section": section.key,
                            },
                        )
        recent: list[tuple[date, datetime, str, str, str, object]] = []
        recent_openings = []
        for other in self.actions.list_actions():
            if other.type == "record_mood":
                for saved in self.actions.list_entries(other.id):
                    if saved.id == entry.id:
                        continue
                    if saved.ai_preparation and saved.ai_preparation.opening:
                        recent_openings.append(
                            (saved.created_at, saved.ai_preparation.opening.introduction)
                        )
                    if saved.status == "confirmed":
                        recent.append(
                            (
                                saved.values.relevant_date,
                                saved.updated_at,
                                f"entry:{saved.id}",
                                "mood_entry",
                                str(saved.revision),
                                {
                                    **saved.values.model_dump(
                                        mode="json",
                                        exclude={
                                            "reflection_answers",
                                            "reflection_draft",
                                            "session_note_draft",
                                        },
                                    ),
                                    "reflection_answers": [
                                        answer.answer for answer in saved.values.reflection_answers
                                    ],
                                },
                            )
                        )
            elif other.type == "do_enjoyable_or_meaningful_activity":
                for attempt in self.activities.list_attempts(other.id):
                    if attempt.status == "confirmed":
                        recent.append(
                            (
                                attempt.updated_at.astimezone(zone).date(),
                                attempt.updated_at,
                                f"activity:{attempt.id}",
                                "activity",
                                str(attempt.revision),
                                {
                                    "activity": attempt.selection.label,
                                    "outcome": attempt.outcome,
                                    "how_it_went": attempt.how_it_went,
                                    "feelings_after": attempt.feelings_after,
                                    "date_kind": "reported_on",
                                },
                            )
                        )
            else:
                for attempt in self.practices.list_attempts(other.id):
                    if attempt.status == "confirmed":
                        recent.append(
                            (
                                attempt.relevant_date,
                                attempt.updated_at,
                                f"practice:{attempt.id}",
                                "practice",
                                str(attempt.revision),
                                {
                                    "technique": other.settings.technique,
                                    "outcome": attempt.outcome,
                                    "notes": attempt.notes,
                                    "tension_before": attempt.tension_before,
                                    "tension_after": attempt.tension_after,
                                },
                            )
                        )
        eligible = [item for item in recent if cutoff <= item[0] <= entry.values.relevant_date]
        for source_day, _, source_id, kind, version, data in sorted(
            eligible, key=lambda item: item[:3], reverse=True
        )[:20]:
            add(source_id, kind, version, source_day, data)
        local_today = (at or datetime.now(UTC)).astimezone(zone).date()
        return {
            "check_in_date": entry.values.relevant_date.isoformat(),
            "current_local_date": local_today.isoformat(),
            "time_zone": str(zone),
            "measurements": action.settings.what_to_record,
            "question_targets": []
            if entry.adaptive
            else [
                *action.settings.what_to_record,
                "feelings",
                "intensity",
                "context",
                "thoughts",
                "actions_taken",
            ],
            "sources": sources,
            "allowed_dates": sorted(
                {
                    entry.values.relevant_date.isoformat(),
                    *[(local_today + timedelta(days=offset)).isoformat() for offset in (-1, 0, 1)],
                    *[reference.date.isoformat() for reference in references if reference.date],
                }
            ),
            "unfinished_answers": entry.values.model_dump(mode="json"),
            "recent_openings": [text for _, text in sorted(recent_openings, reverse=True)[:3]],
        }, references
