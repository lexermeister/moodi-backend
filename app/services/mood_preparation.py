from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from app.core.logging import get_logger
from app.schemas.actions import MoodAction, MoodEntry
from app.schemas.crisis import LEGACY_CRISIS_MESSAGES, CrisisKind, legacy_crisis_kind
from app.schemas.mood_preparation import (
    MAX_QUESTION_LENGTH,
    MAX_REFLECTION_QUESTIONS,
    MAX_SUMMARY_LENGTH,
    GeneratedMoodReflection,
    GeneratedMoodSummary,
    MoodContextReference,
    MoodOpening,
    MoodPreparationFailure,
    MoodReason,
    MoodReflectionAnswer,
    MoodReflectionReply,
    MoodSummary,
    MoodValidationReason,
)
from app.schemas.session_insights_review import SessionInsightsReviewResponse
from app.services.actions import ActionConflictError, ActionService
from app.services.activity_attempts import ActivityAttemptService
from app.services.practice_attempts import PracticeAttemptService
from app.services.reminder_grounding import is_quote, is_sensitive
from app.services.session_insights import SessionInsightsService
from app.services.session_insights_review import InsightsReviewError, SessionInsightsReviewService
from app.services.transcription import MoodPreparationProviderError, OpenAIMoodPreparationGenerator
from app.services.wave_crisis import crisis_support, direct_crisis_intent

if TYPE_CHECKING:
    from app.services.agent_goals import GoalTrace

logger = get_logger("services.mood_preparation")
# Where a reviewed summary can say why someone keeps a check-in. The rest is about other things.
REASON_SECTIONS = {"today_focus", "key_takeaways", "explored_practised", "agreements"}
DATE_TOKEN = re.compile(r"\{\{[dD]ate:(\d{4}-\d{2}-\d{2})\}\}")

REASON_UNPROVEN = "The reason is not one they approved"
# What is stored for it, and for a source that does not exist. An older version can read this.
UNPROVEN: MoodValidationReason = "invalid_opening_evidence"
# What the model is told, without anything the person wrote.
LOOK_FOR_REASON = (
    "Read the reason_source_ids lines again. If one says why noticing or keeping track of how a "
    "day went helps this person, fill reason and open with it in fresh words. If none does, keep "
    "reason null."
)
REASON_FEEDBACK = {
    REASON_UNPROVEN: "Copy reason.quote word for word from a reason_source_ids line and cite that "
    "line in source_ids. If no line says why, set reason to null and leave a reason out.",
}

# The app's own words, for when the model twice gives a reason that nobody approved.
NEUTRAL_OPENING = "Let’s take a moment to check in."
NEUTRAL_CARD = "Take a moment to reflect on how your day has been."

# People see these words after a disclosure in an opening, a reflection or a recap. The model only
# decides which one applies, so it never writes crisis or medication guidance itself.
SUPPORT_MESSAGES = {
    **LEGACY_CRISIS_MESSAGES,
    "medication_change": (
        "Please speak with your prescriber or a pharmacist before making any changes to "
        "your medication."
    ),
}


def direct_mood_crisis(entry: MoodEntry) -> CrisisKind | None:
    """Check the current disclosure, using the same narrow shortcut as typed Wave."""
    values = entry.values
    if values.reflection_answers:
        words = (values.reflection_answers[-1].answer,)
    else:
        words = (
            values.mood_label,
            values.context,
            values.custom_feeling,
            values.thoughts,
            values.actions_taken,
            values.reflection_draft,
        )
    return (
        "urgent_self_harm" if any(text and direct_crisis_intent(text) for text in words) else None
    )


# Match whole replies so a brief opening like "Fine, but I barely slept" is still heard.
CLOSING_REPLIES = {
    "fine",
    "alright",
    "good",
    "okay",
    "ok",
    "yes",
    "yeah",
    "no",
    "nope",
    "it was fine",
    "it was alright",
    "nothing",
    "nothing really",
    "nothing new",
    "nothing more to add",
    "same",
    "same as usual",
    "not really",
    "not sure",
    "i dont know",
    "i do not know",
    "idk",
    "thats all",
    "thats all for today",
    "lets stop",
    "stop",
    "please stop",
    "no more questions",
    "no thanks",
    "no thank you",
    "not now",
    "skip",
    "id rather not",
    "id rather not say",
    "i dont want to say",
    "i dont want to talk about it",
}


def reflection_words(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", text.casefold().replace("’", "").replace("'", "")))


def latest_reviewed_session(
    reviews: SessionInsightsReviewService,
    insights: SessionInsightsService,
    until: date,
    zone: ZoneInfo,
) -> tuple[date, datetime, str, date | None, SessionInsightsReviewResponse] | None:
    # Reviews are single-subject in this demo. Sort by session occurrence, never review edits.
    sessions = []
    for path in reviews.directory.glob("*.insights-review.json"):
        recording_id = UUID(path.name.removesuffix(".insights-review.json"))
        try:
            review = reviews.load(recording_id)
        except InsightsReviewError:
            continue
        draft = insights.load_completed(recording_id)
        if draft is None:
            continue
        transcript = insights.transcript_store.load(recording_id)
        fallback = transcript.completed_at if transcript else draft.generated_at
        session_day = draft.session_date
        order_day = session_day or fallback.astimezone(zone).date()
        if order_day <= until:
            sessions.append((order_day, fallback, str(recording_id), session_day, review))
    return max(sessions, key=lambda item: item[:3]) if sessions else None


def spoken_date(token: re.Match[str]) -> str:
    day = date.fromisoformat(token[1])
    return f"{day:%B} {day.day}"


class ReflectionValidationError(ValueError):
    def __init__(self, reason: str, correction: str) -> None:
        super().__init__(correction)
        self.reason = reason
        self.correction = correction


class OverlookedReasonError(ValueError):
    """The opening is sound, but it passed over reasons they approved."""


class MoodPreparationService:
    def __init__(
        self,
        actions: ActionService,
        reviews: SessionInsightsReviewService,
        activities: ActivityAttemptService,
        practices: PracticeAttemptService,
        generator: OpenAIMoodPreparationGenerator,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.now = now or (lambda: datetime.now(UTC))
        self.actions = actions
        self.reviews = reviews
        self.activities = activities
        self.practices = practices
        self.generator = generator
        prompts = Path(__file__).resolve().parents[1] / "prompts"
        self.prompt = (prompts / "mood_preparation_v2.txt").read_text(encoding="utf-8")
        self.adaptive_prompt = (prompts / "mood_preparation_v6.txt").read_text(encoding="utf-8")
        self.reflection_prompt = (prompts / "mood_reflection_v5.txt").read_text(encoding="utf-8")
        self.summary_prompt = (prompts / "mood_summary_v1.txt").read_text(encoding="utf-8")

    def prepare(
        self,
        action_id: UUID,
        entry_id: UUID,
        *,
        retry: bool = False,
        trace: GoalTrace | None = None,
    ) -> MoodEntry:
        entry, claimed = self.actions.claim_preparation(
            action_id, entry_id, self.generator.model, retry=retry
        )
        if not claimed:
            return entry
        preparation = entry.ai_preparation
        assert preparation is not None
        if kind := direct_mood_crisis(entry):
            opening = MoodOpening(
                introduction=LEGACY_CRISIS_MESSAGES[kind], reflection_prompt=None, source_ids=[]
            )
            return self.actions.finish_preparation(
                action_id,
                entry_id,
                preparation.model_copy(
                    update={
                        "status": "ready",
                        "opening": opening,
                        "support": crisis_support(kind),
                        "sources": [],
                        "failure_reason": None,
                        "generated_at": self.now(),
                    }
                ),
            )
        action = self.actions.load_action(action_id)
        assert isinstance(action, MoodAction)
        stage = "context"
        try:
            focus = trace.opening(entry) if trace else ""
            context, references = self.context(action, entry)
            kept = None
            for attempt in range(2):
                stage = "provider"
                preparation = preparation.model_copy(
                    update={"provider_attempts": preparation.provider_attempts + 1}
                )
                prompt = self.adaptive_prompt if entry.adaptive else self.prompt
                try:
                    generated = self.generator.generate(
                        action.recording_id, prompt + focus, context
                    )
                except MoodPreparationProviderError:
                    if kept is None:
                        raise
                    generated, opening = kept
                    break
                stage = "validation"
                if generated.support is not None:
                    # The app has neutral wording for the rating and any question left out here.
                    opening = MoodOpening(
                        introduction=SUPPORT_MESSAGES[generated.support],
                        reflection_prompt=None,
                        source_ids=[],
                    )
                    break
                try:
                    if generated.introduction is None:
                        raise ValueError("Empty opening")
                    opening = MoodOpening.model_validate(
                        generated.model_dump(exclude={"support", "reason"})
                    )
                    opening = self.normalize_dates(opening, context["current_local_date"])
                    self.validate(
                        opening,
                        references,
                        context["allowed_dates"],
                        context["question_targets"],
                        context["required_brief_source_ids"],
                    )
                    if entry.adaptive:
                        self.validate_reason(generated.reason, opening, context, insist=not attempt)
                except OverlookedReasonError:
                    # Asked once more. This one still stands if the next is no better.
                    kept = generated, opening
                    context = {**context, "validation_feedback": LOOK_FOR_REASON}
                except ValueError as error:
                    validation_reason = self.validation_reason(error)
                    preparation = preparation.model_copy(
                        update={
                            "last_failure_reason": "invalid_response",
                            "last_validation_reason": validation_reason,
                        }
                    )
                    if kept:
                        generated, opening = kept
                        break
                    if attempt:
                        if validation_reason != UNPROVEN or generated.reason is None:
                            raise
                        opening = self.neutral_opening()
                        break
                    logger.warning(
                        "Correcting mood preparation formatting. | "
                        "event=mood_preparation_correction recording_id=%s validation_reason=%s",
                        action.recording_id,
                        validation_reason,
                    )
                    feedback = REASON_FEEDBACK.get(str(error), validation_reason)
                    context = {**context, "validation_feedback": feedback}
                else:
                    break
            cited = set(opening.source_ids)
            for question in opening.questions:
                cited.update(question.source_ids)
            used = [reference for reference in references if reference.id in cited]
            previous = preparation.opening
            if previous is not None and generated.support is None:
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
                    "generated_at": preparation.generated_at or self.now(),
                    "failure_reason": None,
                    "support": crisis_support(generated.support)
                    if generated.support in ("self_harm", "urgent_self_harm")
                    else preparation.support
                    if generated.support is None
                    else None,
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
        saved = self.actions.finish_preparation(action_id, entry_id, preparation)
        if trace:
            if saved.ai_preparation == preparation and preparation.status == "ready":
                trace.observe("opening_ready", wait="rating_pending")
            else:
                trace.stop()
        return saved

    def reflect(
        self,
        action_id: UUID,
        entry_id: UUID,
        expected_revision: int,
        *,
        retry: bool,
        trace: GoalTrace | None = None,
    ) -> MoodEntry:
        entry, claimed = self.actions.claim_reflection(
            action_id, entry_id, self.generator.model, expected_revision, retry=retry
        )
        if not claimed:
            return entry
        reflection = entry.ai_reflection
        assert reflection is not None
        answers = entry.values.reflection_answers
        if trace:
            trace.begin(received="reply_received" if answers else "rating_received")
        if kind := direct_mood_crisis(entry):
            immediate = MoodReflectionReply(
                kind="question", text=LEGACY_CRISIS_MESSAGES[kind], source_ids=[]
            )
            repeated = bool(answers and self.repeated_support(answers))
            supported = reflection.model_copy(
                update={
                    "status": "ready",
                    "reply": immediate,
                    "support": crisis_support(kind, repeated=repeated),
                }
            )
            return self._save_reply(action_id, entry_id, supported, trace, rule=True)
        if answers:
            immediate = None
            if support := self.repeated_support(answers):
                immediate = MoodReflectionReply(kind="question", text=support, source_ids=[])
            elif reflection_words(answers[-1].answer) in CLOSING_REPLIES:
                immediate = MoodReflectionReply(kind="finish", text=None, source_ids=[])
            if immediate is not None:
                kind = legacy_crisis_kind(immediate.text)
                closed = reflection.model_copy(
                    update={
                        "status": "ready",
                        "reply": immediate,
                        "support": crisis_support(kind, repeated=True) if kind else None,
                    }
                )
                return self._save_reply(action_id, entry_id, closed, trace, rule=True)
        action = self.actions.load_action(action_id)
        assert isinstance(action, MoodAction)
        reason = "context_error"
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
            context = {
                "current_entry": {
                    **current.model_dump(mode="json"),
                    "id": "current_entry",
                    "data": entry.values.reflection_input(),
                },
                "opening_already_shown": (
                    {
                        "brief": entry.ai_preparation.opening.introduction,
                        "rating_question": entry.ai_preparation.opening.reflection_prompt,
                    }
                    if entry.ai_preparation and entry.ai_preparation.opening
                    else None
                ),
                "reflection_turn": len(answers) + 1,
                "remaining_questions": MAX_REFLECTION_QUESTIONS - len(answers),
                **context,
            }
            references.append(current)
            reason = "unknown"
            for attempt in range(2):
                try:
                    generated = self.generator.generate_reflection(
                        action.recording_id, self.reflection_prompt, context
                    )
                    # The model uses a stable alias instead of copying a long random entry ID.
                    # Only this exact alias is translated; all other evidence IDs remain validated.
                    generated = generated.model_copy(
                        update={
                            "source_ids": [
                                current.id if source == "current_entry" else source
                                for source in generated.source_ids
                            ]
                        }
                    )
                    # A first-turn-shaped reply to a later answer can have a useful question but
                    # omit evidence. Give it one format retry without accepting unsupported text.
                    if (
                        attempt == 0
                        and answers
                        and generated.kind == "question"
                        and generated.support is None
                        and generated.answer_excerpt is None
                        and generated.follow_up_reason is None
                    ):
                        raise ReflectionValidationError(
                            "missing_follow_up_evidence",
                            "This is a follow-up. Use a verbatim excerpt from the latest answer "
                            "and explain the new point; or finish.",
                        )
                    reply = self.validate_reflection(
                        generated,
                        references,
                        current.id,
                        answers,
                        context["current_local_date"],
                        context["allowed_dates"],
                    )
                except (MoodPreparationProviderError, ReflectionValidationError) as error:
                    if isinstance(error, MoodPreparationProviderError):
                        reason = error.reason
                        correction = "Return one complete structured response, including support."
                        if reason != "invalid_response":
                            raise
                    else:
                        reason = error.reason
                        correction = error.correction
                    if attempt:
                        raise
                    logger.info(
                        "Retrying an invalid reflection. | event=mood_reflection_validation_retry "
                        "recording_id=%s entry_id=%s reason=%s",
                        action.recording_id,
                        entry.id,
                        reason,
                    )
                    context = {**context, "format_retry": True, "validation_feedback": correction}
                else:
                    break
            reflection = reflection.model_copy(
                update={
                    "status": "ready",
                    "reply": reply,
                    "support": crisis_support(generated.support)
                    if generated.support in ("self_harm", "urgent_self_harm")
                    else None,
                    "sources": [
                        reference for reference in references if reference.id in reply.source_ids
                    ],
                }
            )
        except Exception as error:
            logger.warning(
                "Mood reflection unavailable. | event=mood_reflection_unavailable "
                "recording_id=%s entry_id=%s reason=%s error_type=%s",
                action.recording_id,
                entry.id,
                reason,
                type(error).__name__,
            )
            reflection = reflection.model_copy(update={"status": "unavailable"})
        return self._save_reply(action_id, entry_id, reflection, trace)

    def _save_reply(self, action_id, entry_id, reflection, trace, *, rule=False):
        if reflection.support:
            if trace:
                trace.stop()
            return self.actions.finish_reflection(action_id, entry_id, reflection)
        # The existing reflection model chooses the next conversational turn. Only
        # publish the validated action and the result of its revision-checked save.
        if trace and reflection.reply:
            choice, result, pause = {
                "question": ("ask_question", "question_ready", "reply_pending"),
                "finish": ("end_reflection", "reflection_done", "check_in_pending"),
            }[reflection.reply.kind]
            trace.call(choice, system=rule)
        saved = self.actions.finish_reflection(action_id, entry_id, reflection)
        if trace:
            if not reflection.reply:
                trace.stop()
            elif saved.ai_reflection != reflection:
                trace.stop("superseded")
            else:
                trace.observe(result, wait=pause)
        return saved

    def summarize(
        self,
        action_id: UUID,
        entry_id: UUID,
        expected_revision: int,
        *,
        retry: bool,
        check_support_only: bool = False,
        trace: GoalTrace | None = None,
    ) -> MoodEntry:
        if check_support_only:
            entry = self.actions.load_entry(action_id, entry_id)
            if entry.revision != expected_revision:
                raise ActionConflictError("The check-in changed. Reopen it to continue.")
            if kind := direct_mood_crisis(entry):
                summary = MoodSummary(
                    status="ready",
                    generation_id=uuid4(),
                    started_at=self.now(),
                    text=LEGACY_CRISIS_MESSAGES[kind],
                    support=crisis_support(kind),
                )
                return entry.model_copy(update={"ai_summary": summary})
            return entry
        entry, claimed = self.actions.claim_summary(
            action_id, entry_id, expected_revision, retry=retry
        )
        if not claimed:
            return entry
        summary = entry.ai_summary
        assert summary is not None
        if kind := direct_mood_crisis(entry):
            summary = summary.model_copy(
                update={
                    "status": "ready",
                    "text": LEGACY_CRISIS_MESSAGES[kind],
                    "support": crisis_support(kind),
                }
            )
            return self.actions.finish_summary(action_id, entry_id, summary)
        if trace and trace.begin():
            trace.call("summarize_entry", system=True)
        recording_id = self.actions.load_action(action_id).recording_id
        content = entry.values.summary_input()
        for turn in content.get("reflection_answers", []):
            # A recap that repeats a date token is discarded, so questions go in with plain dates.
            turn["question"] = turn["question"] and DATE_TOKEN.sub(spoken_date, turn["question"])
        try:
            generated = self.generator.generate_mood_summary(
                recording_id, self.summary_prompt, content
            )
            summary = summary.model_copy(
                update={
                    "status": "ready",
                    "text": self.summary_text(generated),
                    "support": crisis_support(generated.support)
                    if generated.support in ("self_harm", "urgent_self_harm")
                    else None,
                }
            )
        except MoodPreparationProviderError as error:
            logger.warning(
                "Mood summary unavailable. | event=mood_summary_unavailable "
                "recording_id=%s entry_id=%s reason=%s",
                recording_id,
                entry.id,
                error.reason,
            )
            summary = summary.model_copy(update={"status": "unavailable"})
        saved = self.actions.finish_summary(action_id, entry_id, summary)
        if trace:
            if saved.ai_summary == summary and summary.status == "ready":
                trace.observe("summary_ready", wait="check_in_pending")
            else:
                trace.stop()
        return saved

    @staticmethod
    def summary_text(generated: GeneratedMoodSummary) -> str:
        recap = (generated.text or "").strip()
        usable = bool(recap) and "{{" not in recap and "}}" not in recap
        if generated.support is not None:
            message = SUPPORT_MESSAGES[generated.support]
            combined = f"{recap} {message}"
            if (
                generated.support == "medication_change"
                and usable
                and len(combined) <= MAX_SUMMARY_LENGTH
            ):
                return combined
            return message
        if not usable:
            raise MoodPreparationProviderError("Invalid summary text", reason="invalid_response")
        return recap

    @staticmethod
    def repeated_support(answers: list[MoodReflectionAnswer]) -> str | None:
        """Return the support already shown for these same words, so it never depends on a retry."""
        latest = reflection_words(answers[-1].answer)
        for earlier, following in pairwise(answers):
            if (
                reflection_words(earlier.answer) == latest
                and following.question in SUPPORT_MESSAGES.values()
            ):
                return following.question
        return None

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
        if reply.support is not None:
            # Use the existing visible reply on clients, including at the normal question limit.
            return MoodReflectionReply(
                kind="question", text=SUPPORT_MESSAGES[reply.support], source_ids=[current_id]
            )
        if answers:
            latest_answer = reflection_words(answers[-1].answer)
            if any(reflection_words(answer.answer) == latest_answer for answer in answers[:-1]):
                # A repeat adds nothing to ask about once the safety check has passed.
                return MoodReflectionReply(kind="finish", text=None, source_ids=[])
        ids = set(reply.source_ids)
        if len(ids) != len(reply.source_ids) or not ids <= {ref.id for ref in references}:
            raise ReflectionValidationError(
                "invalid_sources", "Use each supplied source ID at most once."
            )
        if not answers and reply.kind != "question":
            raise ReflectionValidationError(
                "first_question_required", "Return a question for the first turn."
            )
        if reply.kind == "finish" or (
            reply.kind == "question" and len(answers) >= MAX_REFLECTION_QUESTIONS
        ):
            if reply.kind == "finish" and (reply.text is not None or ids):
                raise ReflectionValidationError(
                    "invalid_finish", "For finish, return null text and no sources."
                )
            return MoodReflectionReply(kind="finish", text=None, source_ids=[])
        if not reply.text or not reply.text.strip():
            raise ReflectionValidationError("empty_reply", "Supply nonempty text for a question.")
        if re.search(r"\b\d{1,2}\s*(?:/\s*|out\s+of\s+)10\b", reply.text, re.I):
            raise ReflectionValidationError(
                "numeric_rating", "Leave numerical ratings out of the reply."
            )
        if (
            current_id not in ids
            or reply.text.count("?") != 1
            or not reply.text.strip().endswith("?")
        ):
            raise ReflectionValidationError(
                "invalid_question",
                "Return one question ending in a question mark and cite current_entry.id.",
            )
        if answers:
            excerpt = reflection_words(reply.answer_excerpt or "")
            latest = f" {reflection_words(answers[-1].answer)} "
            if (
                not reply.follow_up_reason
                or not reply.follow_up_reason.strip()
                or not excerpt
                or excerpt in CLOSING_REPLIES
                or f" {excerpt} " not in latest
                or any(
                    f" {excerpt} " in f" {reflection_words(answer.answer)} "
                    for answer in answers[:-1]
                )
            ):
                return MoodReflectionReply(kind="finish", text=None, source_ids=[])
        text = cls.normalize_date_text(reply.text.strip(), current_local_date)
        if len(text) > MAX_QUESTION_LENGTH:
            # A date is stored as a token, which is longer than the word it replaces.
            raise ReflectionValidationError(
                "reply_too_long", "Shorten the reply and keep one question."
            )
        try:
            cls.validate_dates(text, allowed_dates)
        except ValueError as error:
            raise ReflectionValidationError(
                cls.validation_reason(error), "Use an allowed date token or leave the date out."
            ) from None
        if any(
            answer.question and answer.question.casefold() == text.casefold() for answer in answers
        ):
            return MoodReflectionReply(kind="finish", text=None, source_ids=[])
        return MoodReflectionReply(kind="question", text=text, source_ids=reply.source_ids)

    @staticmethod
    def validation_reason(error: Exception) -> MoodValidationReason:
        return {
            "Invalid opening evidence": UNPROVEN,
            REASON_UNPROVEN: UNPROVEN,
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

    @staticmethod
    def neutral_opening() -> MoodOpening:
        # The app has its own question for the rating when none is given here.
        return MoodOpening(introduction=NEUTRAL_OPENING, reflection_prompt=None, source_ids=[])

    @classmethod
    def validate(
        cls,
        opening: MoodOpening,
        references: list[MoodContextReference],
        allowed_dates: list[str],
        question_targets: list[str],
        required_brief_source_ids: list[str],
    ) -> None:
        known = {reference.id for reference in references}
        if not set(opening.source_ids) <= known or len(set(opening.source_ids)) != len(
            opening.source_ids
        ):
            raise ValueError("Invalid opening evidence")
        if not set(required_brief_source_ids) <= set(opening.source_ids):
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
    def validate_reason(
        reason: MoodReason | None, opening: MoodOpening, context: dict, *, insist: bool
    ) -> None:
        """An opening may only use a reason they approved, and should not pass over one."""
        offered = context["reason_source_ids"]
        if reason is None:
            # Nothing newer leads this opening, and no line was named. That can be right, so it is
            # asked once and then accepted.
            if insist and offered and not context["brief_source_ids"]:
                raise OverlookedReasonError
            return
        data = {source["id"]: source["data"] for source in context["sources"]}
        if (
            reason.source_id not in offered
            or reason.source_id not in opening.source_ids
            or not any(
                is_quote(reason.quote, text)
                for text in data[reason.source_id].values()
                if isinstance(text, str)
            )
        ):
            raise ValueError(REASON_UNPROVEN)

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

        def says_why(line: str) -> bool:
            # A line that is too short to quote could never be proven.
            return is_quote(line, line) and not is_sensitive(line)

        reasons: list[str] = []
        agreed = action.source_excerpt
        said = {} if is_sensitive(agreed) else {"agreed_words": agreed[:1200]}
        if says_why(agreed):
            reasons.append(f"agreement:{action.id}")
        add(
            f"agreement:{action.id}",
            "agreement",
            str(action.revision),
            None,
            {
                "task": action.settings.exact_task,
                "reference_period": action.settings.reference_period,
                **said,
            },
        )
        cutoff = entry.values.relevant_date - timedelta(days=14)
        latest = latest_reviewed_session(
            self.reviews, self.actions.insights_service, entry.values.relevant_date, zone
        )
        if latest:
            cutoff, _, recording_id, session_day, review = latest
            for section in review.sections:
                for item in section.items:
                    if item.disposition != "removed" and item.displayed_text:
                        version = hashlib.sha256(
                            (review.source_version + item.displayed_text).encode()
                        ).hexdigest()
                        source_id = f"insight:{recording_id}:{item.item_id}"
                        if section.key in REASON_SECTIONS and says_why(item.displayed_text):
                            reasons.append(source_id)
                        add(
                            source_id,
                            "reviewed_insight",
                            version,
                            session_day,
                            {
                                "text": item.displayed_text[:1200],
                                "provenance": item.provenance,
                                "section": section.key,
                            },
                        )
        recent: list[tuple[date, datetime, str, str, str, dict]] = []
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
                                attempt.relevant_date or attempt.updated_at.astimezone(zone).date(),
                                attempt.updated_at,
                                f"activity:{attempt.id}",
                                "activity",
                                str(attempt.revision),
                                {
                                    "activity": attempt.selection.label,
                                    "outcome": attempt.outcome,
                                    "how_it_went": attempt.how_it_went,
                                    "feelings_after": attempt.feelings_after,
                                    "date_kind": "occurred_on"
                                    if attempt.relevant_date
                                    else "reported_on",
                                },
                            )
                        )
            elif other.type == "practise_relaxation_breathing":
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
        day = entry.values.relevant_date
        # A session boundary can fall between yesterday's check-in and today's activity.
        brief_start = day - timedelta(days=3)
        eligible = sorted(
            (item for item in recent if min(cutoff, brief_start) <= item[0] <= day),
            key=lambda item: item[:3],
            reverse=True,
        )
        previous_day = day - timedelta(days=1)
        same_day = previous_mood = recent_activity = recent_account = None
        for item in eligible:
            source_day, _, _, kind, _, data = item
            if kind == "mood_entry":
                if source_day == previous_day and (
                    data["mood_value"] is not None or data["mood_label"]
                ):
                    previous_mood = previous_mood or item
                elif source_day >= brief_start and any(
                    data[key] for key in ("context", "actions_taken", "reflection_answers")
                ):
                    recent_account = recent_account or item
            elif source_day >= brief_start and data["outcome"] != "skipped":
                if source_day == day and data.get("date_kind") != "reported_on":
                    same_day = same_day or item
                else:
                    recent_activity = recent_activity or item
        # Reserve room for the brief even on days with many other confirmed entries.
        priority = [
            item for item in (same_day, previous_mood, recent_activity or recent_account) if item
        ]
        required = [item[2] for item in priority[:1]]
        if same_day and previous_mood:
            previous_score = previous_mood[-1]["mood_value"]
            if previous_score is not None and previous_score <= 3:
                required.append(previous_mood[2])
        selected = {item[2]: item for item in [*priority, *eligible]}
        for source_day, _, source_id, kind, version, data in list(selected.values())[:20]:
            add(source_id, kind, version, source_day, data)
        local_today = (at or self.now()).astimezone(zone).date()
        return {
            "check_in_date": entry.values.relevant_date.isoformat(),
            "current_local_date": local_today.isoformat(),
            "time_zone": str(zone),
            "mood_input_kind": action.settings.configuration.input_kind,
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
            "brief_source_ids": [item[2] for item in priority],
            "required_brief_source_ids": required,
            "reason_source_ids": reasons,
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
