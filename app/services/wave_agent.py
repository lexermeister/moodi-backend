"""Route Wave requests through the same workspace services as the guided screens."""

import re
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from time import monotonic
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from starlette.datastructures import State

from app.schemas.actions import (
    ActivityAction,
    MoodAction,
    MoodEntry,
    PracticeAction,
    SaveTodoOutcomeRequest,
    TodoAction,
)
from app.schemas.activity_attempts import ActivityAttempt
from app.schemas.agent import AgentSnapshot, DecisionBasis, Outcome, WaveTarget
from app.schemas.mood_preparation import MoodSummary
from app.schemas.practice_attempts import PracticeAttempt
from app.schemas.reminders import (
    RecurringReminderRule,
    RecurringReminderUpdate,
    TodoReminderRule,
    TodoReminderUpdate,
)
from app.schemas.wave import (
    PendingWaveMood,
    PendingWaveNote,
    PendingWaveReport,
    WaveDecision,
    WaveDraft,
    WaveMemorySearch,
    WaveOffer,
    WaveOperation,
    WaveRecall,
    WaveReminderRef,
    WaveReply,
    WaveReportDetails,
    WaveTranscriptMessage,
    WaveTurn,
)
from app.services.action_schedule import alert_occurrence, occurrence_schedule, repeat_label
from app.services.actions import ActionConflictError, ActionError, ActionNotFoundError
from app.services.agent_runner import StoredRun
from app.services.mood_preparation import SUPPORT_MESSAGES
from app.services.wave_crisis import (
    NEARBY_QUESTION,
    crisis_message,
    crisis_reply,
    direct_crisis_intent,
    human_help_answer,
)
from app.services.wave_draft import ADD, EDIT, LOOKS_RIGHT, NOTHING_MORE, own_words, read_answer
from app.services.wave_memory import (
    GONE,
    NO_MORE,
    NOT_FOUND,
    Fact,
    Found,
    WaveMemory,
    mentions,
    shows_records,
    stems,
)
from app.services.wave_mood import ASSENT, DECLINE, collect_mood, save_mood
from app.services.wave_note import (
    EDIT_NOTE,
    HEARD,
    INVITE,
    LEFT_NOTE_UNSAVED,
    LEFT_UNSAVED,
    NO_MATCH,
    NO_MATCH_DECLINED,
    collect_note,
    first_words,
    invite,
    note_day,
)
from app.services.wave_plan import (
    PlanItem,
    day_answer,
    day_text,
    finished_days,
    how_answer,
    next_day,
    open_offer,
    plan_items,
    plan_time,
    plan_zone,
    planned_dates,
    when_answer,
)
from app.services.wave_plan import names as action_names
from app.services.wave_ratings import only_ratings
from app.services.wave_recall import (
    FollowUp,
    follow_up,
    needs_record,
    read_question,
    statements,
    subject,
)
from app.services.wave_reminders import open_reminder
from app.services.wave_report import collect_report, collect_todo_report, save_report
from app.services.wave_response import (
    CANNOT_ANSWER,
    LEFT_OUT,
    LEFT_UNLOGGED,
    MEDICATION,
    NOTE_QUESTION,
    NOTHING_SAVED,
    OPEN_DRAFT,
    SAVED_IS_SHOWN,
    STILL_HERE,
    UNSURE,
    UNSURE_EMPTY,
    UNSURE_NAME,
    UNSURE_OPEN,
    UNSURE_PICK,
    UNSURE_REMINDER,
    YOUR_CALL,
    action_status,
    cannot_answer,
    clarification_message,
    fixed_reply,
    listed,
    mentions_self_harm,
    reminder_status,
    saved_message,
)
from app.services.wave_ui import (
    action_offer,
    choice_decision,
    find_choice,
    label,
    maybe_action_offer,
    mood_receipt,
    note_consent_offer,
    note_receipt,
    outcome_offer,
    place_offer,
    reminder_receipt,
    sentence,
    todo_receipt,
    with_practice_start,
)
from app.services.wave_words import (
    NEUTRAL,
    acknowledgment,
    asked_to_log,
    asks,
    asks_for_something,
    asks_if_saved,
    asks_to_log,
    claims_a_write,
    corrects_action,
    has_amount,
    is_question,
    just_sharing,
    names_a_day,
    only_asks_to_log,
    only_sharing,
    refuses,
    refuses_everything,
    says_again,
    will_not_rate,
)

KINDS = {
    "todo": "To-do",
    "do_enjoyable_or_meaningful_activity": "activity",
    "practise_relaxation_breathing": "practice",
    "record_mood": "mood check-in",
}
DESTINATION_BY_KIND = {
    "todo": "todo",
    "do_enjoyable_or_meaningful_activity": "activity",
    "practise_relaxation_breathing": "practice",
    "record_mood": "mood",
}
DESTINATIONS = {
    "open_wave_recording": ("recording", "Opening recording."),
    "open_wave_review": ("review", "Opening your latest session."),
    "open_wave_brief": ("brief", "Opening your next-session brief."),
    "open_wave_reminders": ("reminders", "Opening reminders."),
}
# The same places for someone who did not clearly ask to go there: what to say, and the button.
PLACES = {
    "open_wave_recording": (
        "I can start a recording whenever you’re ready.",
        "Record a session",
    ),
    "open_wave_review": ("I can open your latest session for you.", "Open my latest session"),
    "open_wave_brief": (
        "I can open your session prep, which brings together what you’ve logged since last time.",
        "Prepare for session",
    ),
    "open_wave_reminders": ("I can open your reminders for you.", "Open reminders"),
}
PLAN_READS = {"read_wave_actions", "read_wave_reminders"}
READS = {*PLAN_READS, "read_wave_memory"}
MEMORY = {"read_wave_memory", "show_wave_memory"}
BASE = {*READS, "clarify_wave", "reply_wave", *DESTINATIONS}
TARGET_OPERATIONS = {
    "complete_wave_action",
    "log_wave_mood",
    "open_wave_action",
    "update_wave_reminder",
}
# Kept in the stored chat in place of a reply that shows or draws on saved records.
RECALLED = "Moodi used saved records here."
PLANNED = "Did you already do that, or are you planning it for tomorrow?"
LOST = (
    "My last reply didn’t reach you, and I don’t keep replies that use your saved records. "
    "Please ask me again."
)
# What an open question is waiting for. Anything else is an ordinary clarification.
PENDING = {
    "wave_report_pending",
    "wave_mood_consent_pending",
    "wave_mood_rating_pending",
    "wave_confirmation_pending",
    "wave_note_pending",
}
CONSENT = {"mood_consent", "note_consent"}
# Replies about what someone reports, where the app writes the question and the planner may only
# answer what they said.
ACKNOWLEDGED = {
    "log_wave_mood",
    "continue_wave_mood",
    "complete_wave_action",
    "continue_wave_report",
    "continue_wave_note",
}
# What the planner may do with something they tell, which asks, drafts or offers.
OFFERING = {"clarify_wave", "complete_wave_action", "log_wave_mood", "offer_wave_note"}
SHOWING = {"show_wave_actions", "open_wave_action"}
# What the plan being in view makes possible. Each of these still asks before it saves.
WITH_PLAN = {
    "show_wave_actions",
    "complete_wave_action",
    "log_wave_mood",
    "open_wave_action",
    "offer_wave_note",
}
# Operations that say nothing about the plan, though the planner read a question about it.
NOT_THE_PLAN = {*DESTINATIONS, *MEMORY, "open_wave_action"}
# “Log the walk after all” names only the walk.
AFTER_ALL = {"after", "anyway", "instead", "report", "draft"}
WAVE_IDLE_TIMEOUT = timedelta(minutes=5)
type Pending = PendingWaveMood | PendingWaveReport | PendingWaveNote


class WaveChatArchivedError(Exception):
    """The conversation passed its inactivity cutoff and cannot accept more messages."""


def has_rating(decision: WaveDecision) -> bool:
    values = (
        decision.mood_value,
        decision.energy_value,
        decision.sleep_quality_value,
        decision.motivation_value,
    )
    return any(value is not None for value in values)


class WaveTurnHandledError(ValueError):
    """This turn already ran. Its reply can be sent again without repeating the work."""

    def __init__(self, reply: WaveReply):
        super().__init__("Wave turn already handled")
        self.reply = reply


# How the planner points at something from earlier in the chat. The app then quotes them.
YOU_SAID = re.compile(
    r"you (?:said|told me|mentioned|wrote)\b(?: that)?:?\s*(.+)", re.IGNORECASE | re.DOTALL
)
NEVER_MIND = re.compile(
    r"(?:(?:actually|no|oh|ok|okay)[\s,.]+)?(?:cancel|never ?mind|forget it)[\s.!]*", re.IGNORECASE
)
SKIP_DETAILS = re.compile(
    r"\b(?:just (?:log|save) it|skip(?: the)? details|no details|log it as is)[.!]?$",
    re.IGNORECASE,
)


class WaveAgent:
    def __init__(self, services: State, run_id: UUID, request: WaveTurn):
        self.services = services
        self.runner = services.agent_runner
        self.actions = services.action_service
        self.run_id = run_id
        self.request = request
        self.zone = ZoneInfo(request.time_zone)
        self.today = self.actions.now().astimezone(self.zone).date()
        self.inventory = []
        self.observations = {}
        self.memory = WaveMemory(services, self.zone, self.today)
        self.found: Found | None = None
        self.read_saved_text = False
        # What this turn looks for, in the person's words and as a search without any saved text.
        self.words = stems(subject(request.message, self.today))
        self.asked = WaveMemorySearch()
        # The answer just before this turn, and what this message asks about it.
        self.earlier: WaveRecall | None = None
        self.follows: FollowUp | None = None
        # The planner took this for a question about saved records without being told.
        self.chose_to_look = False
        # The actions they asked the reason for, while the planner looks for it in their summary.
        self.reasons_for: list[str] = []
        self.report_to_summarize: ActivityAttempt | PracticeAttempt | None = None
        self.mood_to_save: MoodAction | None = None
        self.mood_to_summarize: MoodEntry | None = None
        # The last reply. Any new turn closes its choices.
        self.offer: WaveOffer | None = None
        self.draft: WaveDraft | None = None
        self.picked_action: UUID | None = None
        # Only the person's own yes to the draft they just saw sets this. No planner field can.
        self.confirmed = False
        self.editing = False
        # What this turn adds to a draft. A draft that comes back by itself gets nothing added.
        self.message = request.message.strip()
        # Said before the app's own question: a short reply to them, and what was set aside.
        self.opening: list[str] = []
        self.set_aside: list[Pending] = []
        self.left: str | None = None
        # What they turned down before and now tell or ask for again.
        self.again: PendingWaveReport | None = None
        # Support was the last thing said, so nothing unsaved is brought up right after it.
        self.after_support = False
        self.previous_support = None

    @staticmethod
    def record_message(run: StoredRun, role: Literal["user", "assistant"], text: str) -> None:
        now = datetime.now(UTC)
        run.wave_archive_after = now + WAVE_IDLE_TIMEOUT
        if run.wave_transcript is None:
            run.wave_transcript = []
        run.wave_transcript.append(WaveTranscriptMessage(role=role, text=text, at=now))

    def finish_reply(self, run: StoredRun, reply: WaveReply) -> WaveReply:
        reply = self.with_support(reply)
        supported = reply.support is not None or any(
            message in reply.message for message in SUPPORT_MESSAGES.values()
        )
        if not (supported or reply.destination):
            self.resume(run, reply)
        # A yes answers the app's own question, whatever was said before it.
        question = reply.message
        aside = [item for item in self.set_aside if item in run.wave_waiting]
        if aside and not supported:
            names = listed([self.name_of(item) for item in aside])
            verb = "isn’t" if len(aside) == 1 else "aren’t"
            subject = "It" if len(aside) == 1 else "They"
            self.opening.append(f"I’ve set your {names} aside. {subject} {verb} saved yet.")
        if self.opening and not supported:
            reply.message = " ".join([*self.opening, question])
        kept = reply
        if reply.recalled:
            # A copy of a saved record would outlive its edits and its deletion, so none is stored.
            question = RECALLED
            kept = reply.model_copy(update={"message": RECALLED})
            run.wave_recalled = [*run.wave_recalled, self.request.message][-25:]
        run.wave_question = question
        self.record_message(run, "assistant", kept.message)
        reply.archive_after = kept.archive_after = run.wave_archive_after
        run.wave_reply = kept
        run.snapshot.status = "waiting_for_user" if reply.waiting else "completed"
        self.runner._publish(run)
        return reply

    def resume(self, run: StoredRun, reply: WaveReply) -> None:
        """Keep what is not saved yet on the screen, once nothing else is being asked."""
        if reply.waiting:
            return
        turn = run.snapshot.events[-1].turn if run.snapshot.events else 0
        if self.open_operation(run):
            if reply.changed:
                # Beside something that was just saved, the draft has to say that it was not.
                item = run.wave_mood or run.wave_report or run.wave_note
                reply.message += f"\n\nYour {self.name_of(item)} {STILL_HERE}"
            # They asked or said something beside it. The same draft and buttons stay as they were.
            reply.waiting = reply.can_skip = True
            if self.draft or (self.offer and self.offer.kind not in {"action", "reminder", "open"}):
                reply.offer, reply.draft = self.offer, self.draft
            elif not self.after_support:
                shown = self.redraw(run)
                if shown and shown.draft:
                    reply.offer, reply.draft = shown.offer, shown.draft
            run.event("verification", turn, outcome=self.waits_for(run, reply))
            return
        while run.wave_waiting and not self.after_support and not reply.waiting:
            item = run.wave_waiting.pop()
            name = self.name_of(item)
            self.put_back(run, item)
            shown = self.redraw(run)
            if shown is None or not self.open_operation(run):
                # It was checked against the plan as it is now.
                self.close(run)
                text = f"Something changed in the meantime, so I’ve left your {name} unsaved."
            else:
                # A statement, so that a bare yes to anything else can never save it.
                text = f"Your {name} {STILL_HERE}"
                if shown.draft is None:
                    text += f" {shown.message}"
                reply.waiting = reply.can_skip = True
                reply.offer, reply.draft = shown.offer, shown.draft
                run.event("verification", turn, outcome=self.waits_for(run, reply))
            reply.message = f"{reply.message}\n\n{text}"

    def redraw(self, run: StoredRun) -> WaveReply | None:
        """The open item as its own reply, checked against the plan again. Nothing is added."""
        operation = self.open_operation(run)
        before = deepcopy((run.wave_mood, run.wave_report, run.wave_note))
        state = (self.message, self.confirmed, self.editing)
        self.message, self.confirmed, self.editing = "", False, False
        try:
            return self.execute(WaveDecision(choice=operation, skip_details=True), None)[0]
        except Exception:
            # The turn itself went well, so a draft that cannot be shown must not undo it.
            run.wave_mood, run.wave_report, run.wave_note = before
            return None
        finally:
            self.message, self.confirmed, self.editing = state

    @staticmethod
    def waits_for(run: StoredRun, reply: WaveReply) -> Outcome:
        if reply.draft:
            return "wave_confirmation_pending"
        if run.wave_report:
            return "wave_report_pending"
        if run.wave_note:
            return "wave_note_pending"
        rating = run.wave_mood and run.wave_mood.consented
        return "wave_mood_rating_pending" if rating else "wave_mood_consent_pending"

    def name_of(self, item: Pending) -> str:
        if isinstance(item, PendingWaveMood):
            return "mood check-in"
        if isinstance(item, PendingWaveNote):
            return "note"
        title = self.title_of(item)
        return f"report for “{title}”" if title else "report"

    def title_of(self, report: PendingWaveReport) -> str | None:
        try:
            return sentence(report.activity or label(self.actions.load_action(report.action_id)))
        except ActionError:
            return None

    def with_support(self, reply: WaveReply) -> WaveReply:
        """Support remains available even when a classifier misses or cannot answer."""
        if reply.support:
            return reply
        # A completed check-in may itself surface support in its generated recap. Keep the
        # verified receipt if it really was saved, alongside the human-help handoff.
        for kind in ("urgent_self_harm", "self_harm"):
            if SUPPORT_MESSAGES[kind] in reply.message:
                supported = crisis_reply(kind)
                if reply.changed:
                    saved = reply.message.replace(SUPPORT_MESSAGES[kind], "", 1).strip()
                    if saved:
                        supported.message = f"{supported.message}\n\n{saved}"
                    supported.changed, supported.receipt = reply.changed, reply.receipt
                return supported
        if (
            self.request.choice
            or self.request.reminder
            or self.request.activity_action_id
            or not mentions_self_harm(self.request.message)
        ):
            return reply
        kind = "urgent_self_harm" if direct_crisis_intent(self.request.message) else "self_harm"
        return crisis_reply(kind, waiting=bool(self.open_operation(self.run)))

    def crisis(
        self, run: StoredRun, kind, acknowledgment=None, *, direct=False, nearby_person=None
    ) -> WaveReply:
        """A crisis response has no tool offers, new drafts or writes."""
        previous = self.previous_support
        if run.wave_said and run.wave_said[-1] == self.request.message:
            # Keep the short-lived chat transcript, but never reuse a crisis utterance as
            # volunteered evidence for a later note, check-in or action draft.
            run.wave_said.pop()
        if acknowledgment == "still_here" and previous is None:
            acknowledgment = "heard"
        reply = crisis_reply(
            kind,
            acknowledgment,
            repeated=direct and previous is not None and previous.kind == "urgent_self_harm",
            previous_acknowledgment=previous.acknowledgment if previous else None,
            nearby_person=nearby_person,
            waiting=bool(self.open_operation(run)),
        )
        turn = run.snapshot.events[-1].turn + 1
        run.event("decision", turn, choice="reply_wave", basis="new_request")
        return self.finish_reply(run, reply)

    def reserve(self):
        with self.runner.lock:
            sequence = self.request.sequence
            if self.runner._path(self.run_id).exists():
                run = self.runner._read(self.run_id)
                if not isinstance(run.target, WaveTarget) or run.snapshot.status == "running":
                    raise ValueError("Wave turn already handled")
                if run.wave_archive_after and run.wave_archive_after <= datetime.now(UTC):
                    raise WaveChatArchivedError
                if sequence is None:
                    if run.wave_sequence is not None or run.snapshot.status != "waiting_for_user":
                        raise ValueError("Wave turn already handled")
                elif run.wave_sequence is None or sequence <= run.wave_sequence:
                    if sequence == run.wave_sequence and run.wave_reply:
                        raise WaveTurnHandledError(self.replay(run))
                    raise ValueError("Wave turn already handled")
                waiting = run.snapshot.status == "waiting_for_user"
                self.trigger = run.snapshot.events[-1].id if waiting else None
            else:
                if self.request.previous:
                    raise ValueError("Wave turn no longer exists")
                run = StoredRun(
                    owner=self.runner.owner,
                    target=WaveTarget(),
                    snapshot=AgentSnapshot(run_id=self.run_id, goal="wave"),
                    wave_recalled=self.recalled_before() if self.request.history else [],
                )
                self.trigger = None
            if run.wave_reply:
                self.offer, self.draft = run.wave_reply.offer, run.wave_reply.draft
                self.previous_support = run.wave_reply.support
            self.earlier = run.wave_recall
            run.wave_reply = run.wave_recall = None
            run.owner = self.runner.owner
            run.wave_sequence = sequence
            run.snapshot.status = "running"
            turn = run.snapshot.events[-1].turn if run.snapshot.events else 0
            run.event(
                "input",
                turn,
                based_on=self.trigger,
                outcome=(
                    "wave_reminder_opened"
                    if self.request.reminder
                    else "wave_activity_selected"
                    if self.request.activity_action_id
                    else "reply_received"
                    if self.trigger
                    else "wave_message_received"
                ),
                count=len(self.request.history),
            )
            if self.request.activity_action_id or self.request.reminder:
                run.wave_archive_after = datetime.now(UTC) + WAVE_IDLE_TIMEOUT
            else:
                self.record_message(run, "user", self.request.message)
                if not self.request.choice and not self.request.cancel:
                    run.wave_said = [*run.wave_said, self.request.message][-25:]
            self.runner._publish(run)
            return run

    def recalled_before(self) -> list[str]:
        """An app can carry a chat into a new run, so look at the last few runs here as well."""
        paths = sorted(
            self.runner.directory.glob("*.json"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        recalled = []
        for path in paths[:10]:
            try:
                recalled += StoredRun.model_validate_json(path.read_bytes()).wave_recalled
            except (OSError, ValidationError):
                continue  # A run that cannot be read cannot hold up a new chat.
        return recalled[:25]

    def chat_so_far(self) -> list[dict]:
        """The app's copy of the chat, without what Moodi showed or said from saved records.

        They may have been edited or deleted since. The current app leaves them out by itself.
        """
        recalled = self.run.wave_recalled
        chat, asked = [], None
        for item in self.request.history:
            text = item.text
            if item.role == "user":
                asked = text
            else:
                # A long chat can start with a reply whose question was cut off.
                unknown = asked is None and self.may_be_recalled(text)
                if unknown or asked in recalled or shows_records(text):
                    text = RECALLED
                asked = None
            chat.append({"role": item.role, "text": text})
        return chat

    def previous_reply(self) -> str | None:
        text = self.request.previous_reply
        return RECALLED if text and self.may_be_recalled(text) else text

    def may_be_recalled(self, text: str) -> bool:
        """Whether a reply an app sent back is one this chat did not keep the text of."""
        kept = {item.text for item in self.run.wave_transcript or [] if item.role == "assistant"}
        return shows_records(text) or (bool(self.run.wave_recalled) and text not in kept)

    def replay(self, run: StoredRun) -> WaveReply:
        reply = run.wave_reply
        if not reply.recalled:
            return reply
        if not reply.sources:
            return reply.model_copy(update={"message": LOST})
        facts = self.memory.again(reply.sources).facts
        words = run.wave_recall.words if run.wave_recall else []
        missing = len(facts) < len(reply.sources)
        message = self.memory.tell(facts, words=words, missing=missing)[0] if facts else GONE
        return reply.model_copy(update={"message": message})

    @staticmethod
    def open_operation(run: StoredRun) -> WaveOperation | None:
        if run.wave_mood:
            return "continue_wave_mood"
        if run.wave_note:
            return "continue_wave_note"
        return "continue_wave_report" if run.wave_report else None

    def leave_unlogged(self, run: StoredRun, *, everything: bool = False) -> WaveReply:
        note, report = run.wave_note, run.wave_report
        if report is None:
            # A no to a note or a check-in means they would rather just talk.
            run.wave_note_declined = True
        run.wave_refused = report if report and self.has_content(report) else None
        if everything:
            run.wave_waiting = []
        self.close(run)
        turn = run.snapshot.events[-1].turn if run.snapshot.events else 0
        run.event("verification", turn, outcome="wave_left_unlogged")
        unsaved = LEFT_NOTE_UNSAVED if self.may_have_saved(run) else LEFT_UNSAVED
        return self.finish_reply(run, WaveReply(message=unsaved if note else LEFT_UNLOGGED))

    @staticmethod
    def close(run: StoredRun) -> None:
        run.wave_mood = run.wave_report = run.wave_note = None

    def open_only(self, run: StoredRun, item: Pending | None = None) -> None:
        """One thing is open at a time, so a yes can only ever mean that one.

        What they already told about something else is set aside, not dropped and not saved.
        """
        for other in (run.wave_mood, run.wave_report, run.wave_note):
            if other and other is not item and self.has_content(other):
                run.wave_waiting.append(other)
                self.set_aside.append(other)
        self.put_back(run, item)

    @staticmethod
    def put_back(run: StoredRun, item: Pending | None) -> None:
        run.wave_mood = item if isinstance(item, PendingWaveMood) else None
        run.wave_report = item if isinstance(item, PendingWaveReport) else None
        run.wave_note = item if isinstance(item, PendingWaveNote) else None

    @staticmethod
    def has_content(item: Pending) -> bool:
        """An offer they never took up, or a question they never answered, holds nothing to lose."""
        if isinstance(item, PendingWaveReport):
            return bool(item.outcome or item.details.model_dump(exclude_none=True))
        return item.consented and (isinstance(item, PendingWaveMood) or bool(item.text))

    def turn_to(self, run: StoredRun, action_id: UUID) -> None:
        """Pick up what they already told about this action instead of starting again."""
        now = run.wave_mood or run.wave_report
        if now and now.action_id == action_id:
            return
        held = next(
            (
                item
                for item in run.wave_waiting
                if not isinstance(item, PendingWaveNote) and item.action_id == action_id
            ),
            None,
        )
        if held:
            run.wave_waiting.remove(held)
            self.open_only(run, held)
        elif again := self.turned_down(run, action_id):
            self.open_only(run, again)
        elif run.wave_report and corrects_action(self.message):
            # They corrected which action they meant. The first one was never saved.
            self.left = self.title_of(run.wave_report)
            run.wave_report = None
        elif run.wave_report:
            self.open_only(run)

    def turned_down(self, run: StoredRun, action_id: UUID) -> PendingWaveReport | None:
        """The report they refused, if they want it after all and the plan is still the same."""
        refused = self.again
        if refused is None and not self.request.choice and asked_to_log(self.message) is not None:
            refused = run.wave_refused
        revision = next((item.revision for item in self.inventory if item.id == action_id), None)
        same = refused and (refused.action_id, refused.action_revision) == (action_id, revision)
        return refused if same else None

    def told_again(self, run: StoredRun, decision: WaveDecision) -> WaveDecision | None:
        """They ask for the report they refused, or tell it again, and the planner missed that.

        Their own words settle it. It opens as a new draft, with the checks of any other report.
        """
        refused, message = run.wave_refused, self.message
        if (
            refused is None
            or self.request.choice
            or self.editing
            or decision.choice in READS
            or decision.reply_kind in SUPPORT_MESSAGES
            or mentions_self_harm(message)
        ):
            return None
        wanted = asked_to_log(message)
        if wanted is not None:
            just_now = run.wave_question.startswith(LEFT_UNLOGGED) and not self.open_operation(run)
            if not (self.names(refused, wanted, only=True) if wanted else just_now):
                return None
            self.again = refused
        elif self.no_report(decision) and not (asks(message) or just_sharing(message)):
            self.again = self.same_report(run, refused)
        if self.again is None:
            return None
        if "actions" not in self.observations:
            self.read_plan(run)
        self.picked_action = refused.action_id
        if decision.choice == "complete_wave_action" and not only_asks_to_log(message):
            # What it read in this message, such as another duration, still counts.
            return decision
        return WaveDecision(choice="complete_wave_action")

    @staticmethod
    def no_report(decision: WaveDecision) -> bool:
        """The planner heard no report here, and no rating or request that would be lost."""
        return (
            decision.choice in {"reply_wave", "clarify_wave"}
            or (decision.choice == "offer_wave_note" and not decision.note_requested)
            or (decision.choice == "log_wave_mood" and not has_rating(decision))
        )

    def same_report(self, run: StoredRun, refused: PendingWaveReport) -> PendingWaveReport | None:
        """The refused report with what they say about it now, if this is the same one again."""
        message, said = self.message, run.wave_said[:-1]
        first = next((at for at, text in enumerate(said) if says_again(message, text)), None)
        if first is None or only_sharing(said[first + 1 :]):
            return None
        # What they leave out this time stays out.
        details = {
            field: value
            for field, value in refused.details.model_dump(exclude_none=True).items()
            if (own_words(value, [message]) if isinstance(value, str) else has_amount(message))
        }
        # “That was a mess” can be said twice too. It has to be about the report.
        quoted = any(isinstance(value, str) for value in details.values())
        if not (quoted or self.names(refused, message)):
            return None
        details = WaveReportDetails(**details)
        return refused.model_copy(update={"details": details, "asked_details": False})

    def names(self, report: PendingWaveReport, words: str, *, only: bool = False) -> bool:
        """Whether these words name what the report is about, and with `only` nothing else."""
        try:
            action = self.actions.load_action(report.action_id)
        except ActionError:
            return False
        known = set(stems([label(action), report.activity or "", KINDS[action.type]]))
        found = set(stems([words])) - AFTER_ALL
        return bool(found) and found <= known if only else bool(found & known)

    def read_plan(self, run: StoredRun) -> None:
        turn = run.snapshot.events[-1].turn + 1
        call = run.event(
            "tool_call",
            turn,
            choice="read_wave_actions",
            state="running",
            based_on=run.snapshot.events[-1].id,
        )
        started = monotonic()
        self.read()
        call.state = "succeeded"
        call.elapsed_ms = round((monotonic() - started) * 1000)
        run.event(
            "observation",
            turn,
            outcome="wave_actions_found",
            based_on=call.id,
            count=len(self.inventory),
        )

    def only_telling(self, run: StoredRun, decision: WaveDecision, repeated: bool) -> bool:
        """They only want to be heard, so nothing in the plan is asked about, drafted or offered."""
        message, choice = self.message, decision.choice
        if self.request.choice or asks_for_something(message):
            return False
        if just_sharing(message):
            offers = choice in OFFERING or (choice in SHOWING and not asks(message))
            return offers and not self.about_open_draft(run, decision)
        if asks(message) or self.open_operation(run):
            return False
        if only_sharing([item.text for item in run.wave_transcript or [] if item.role == "user"]):
            # A report the planner is sure of, or a rating, can still be drafted.
            return choice == "clarify_wave" or (
                choice == "log_wave_mood" and not has_rating(decision)
            )
        # After a no to an offer, a word from the plan can still mean a report.
        return repeated and run.wave_note_declined and not self.mentions_plan(message)

    def about_open_draft(self, run: StoredRun, decision: WaveDecision) -> bool:
        """Whether this could change what is open. Otherwise the draft stays as it is."""
        if self.open_operation(run) is None:
            return False
        if self.editing or run.wave_question == ADD or decision.clarify_about == "open_draft":
            return True
        if decision.choice == "complete_wave_action" and run.wave_report:
            reported = {item.id for item in self.matches(decision.matches, decision.choice)}
            return run.wave_report.action_id in reported
        return decision.choice in {"log_wave_mood", "offer_wave_note"}

    def mentions_plan(self, message: str) -> bool:
        names = [label(item) for item in self.inventory if not isinstance(item, MoodAction)]
        return bool(set(stems(names)) & set(stems([message])))

    def just_heard(self, run: StoredRun, decision: WaveDecision, repeated: bool) -> WaveDecision:
        """An answer to someone who only wants to tell something, in one of the app's sentences."""
        if decision.choice == "clarify_wave" and MEDICATION.search(self.message):
            # The planner did not say what this is, so the safe answer comes first.
            return WaveDecision(choice="reply_wave", reply_kind="medication_change")
        if asks(self.message):
            return WaveDecision(choice="reply_wave")
        text = None if repeated else decision.question
        if acknowledgment(text, run.wave_said) is None:
            last = run.wave_question
            text = next(sentence for sentence in NEUTRAL if not last.startswith(sentence))
        return WaveDecision(choice="reply_wave", question=text)

    def ask_for_words(self, run: StoredRun, question: str, compose: str | None = None) -> WaveReply:
        """Keep the draft open and wait for the person to say what should be different."""
        run.event("verification", run.snapshot.events[-1].turn, outcome="wave_confirmation_pending")
        return self.finish_reply(
            run, WaveReply(message=question, waiting=True, can_skip=True, compose=compose)
        )

    def decision_basis(self, choice, revise) -> DecisionBasis:
        if choice in {"continue_wave_report", "continue_wave_mood", "continue_wave_note"}:
            return "resume_report"
        if revise:
            return "user_clarified"
        if choice in READS:
            return "workspace_lookup"
        return "tool_results" if self.observations else "new_request"

    def start_activity_report(self, run: StoredRun, action_id: UUID) -> WaveReply:
        turn = run.snapshot.events[-1].turn + 1
        call = run.event(
            "tool_call",
            turn,
            choice="open_wave_action",
            state="running",
            based_on=run.snapshot.events[-1].id,
        )
        self.runner._publish(run)
        started = monotonic()
        action = self.actions.load_action(action_id)
        if not isinstance(action, ActivityAction) or action.state != "active":
            raise ValueError("Activity unavailable")
        attempts = self.services.activity_attempt_service.list_attempts(action.id)
        if any(
            item.status == "confirmed" and self.attempt_day(item) == self.today for item in attempts
        ):
            if run.wave_report and run.wave_report.action_id == action.id:
                run.wave_report = None
            call.state = "succeeded"
            call.elapsed_ms = round((monotonic() - started) * 1000)
            run.event("observation", turn, outcome="wave_already_saved", based_on=call.id)
            return self.finish_reply(
                run, WaveReply(message="You’ve already logged this activity today.")
            )
        report = PendingWaveReport(
            action_id=action.id,
            action_revision=action.revision,
            kind="activity",
            day=self.today,
            activity=action.settings.agreed_activity,
        )
        if told := self.told_about(run, report):
            call.state = "succeeded"
            call.elapsed_ms = round((monotonic() - started) * 1000)
            run.event("observation", turn, outcome="wave_report_pending", based_on=call.id)
            return self.finish_reply(run, told)
        self.open_only(run, report)
        message = (
            "How did your activity go? Pick an outcome or tell me in your own words."
            if action.settings.agreed_activity
            else "What did you do? You can tell me how it went, too."
        )
        call.state = "succeeded"
        call.elapsed_ms = round((monotonic() - started) * 1000)
        observation = run.event(
            "observation", turn, outcome="wave_report_pending", based_on=call.id
        )
        run.event("verification", turn, outcome="wave_report_pending", based_on=observation.id)
        offer = outcome_offer("activity") if action.settings.agreed_activity else None
        return self.finish_reply(
            run, WaveReply(message=message, waiting=True, can_skip=True, offer=offer)
        )

    def told_about(self, run: StoredRun, report: PendingWaveReport) -> WaveReply | None:
        """Opening the same thing again shows what they already told about it for that day."""
        same = (report.action_id, report.day)
        for held in filter(None, (run.wave_report, *run.wave_waiting)):
            if (
                isinstance(held, PendingWaveReport)
                and (held.action_id, held.day) == same
                and self.has_content(held)
            ):
                break
        else:
            return None
        if held in run.wave_waiting:
            run.wave_waiting.remove(held)
        self.open_only(run, held)
        shown = self.redraw(run)
        return shown if shown and run.wave_report else None

    def start_reminder(self, run: StoredRun, reminder: WaveReminderRef) -> WaveReply:
        turn = run.snapshot.events[-1].turn + 1
        call = run.event(
            "tool_call",
            turn,
            choice="read_wave_reminders",
            state="running",
            based_on=run.snapshot.events[-1].id,
        )
        self.runner._publish(run)
        started = monotonic()
        reply, report = open_reminder(self.services, reminder)
        if report and (told := self.told_about(run, report)):
            reply = told
        elif reply.offer:
            self.open_only(run, report)
        call.state = "succeeded"
        call.elapsed_ms = round((monotonic() - started) * 1000)
        found = "wave_reminders_found" if reply.offer else "wave_left_unlogged"
        observation = run.event("observation", turn, outcome=found, based_on=call.id)
        if report:
            run.event("verification", turn, outcome="wave_report_pending", based_on=observation.id)
        return self.finish_reply(run, reply)

    def run_turn(self, run: StoredRun):
        self.run = run
        message = self.message
        self.after_support = self.previous_support is not None or any(
            support in run.wave_question for support in SUPPORT_MESSAGES.values()
        )
        # A tap that opens something carries a label, not an answer to the open question.
        typed = not (self.request.reminder or self.request.activity_action_id)
        operation = self.open_operation(run)
        # Direct first-person imminent intent does not wait for a model classification.
        if (
            typed
            and not (self.request.choice or self.request.cancel)
            and direct_crisis_intent(message)
        ):
            return self.crisis(run, "urgent_self_harm", direct=True)
        if (
            typed
            and not (self.request.choice or self.request.cancel)
            and self.previous_support
            and self.previous_support.question == NEARBY_QUESTION
            and (nearby := human_help_answer(message)) is not None
        ):
            # "Yes" answers the human-help question, never a draft that was open earlier.
            return self.crisis(run, "urgent_self_harm", nearby_person=nearby)
        picked = None
        if self.request.choice and not self.request.cancel:
            picked = find_choice(self.offer, self.request.choice)
            if picked is None:
                return self.choice_closed(run)
            self.picked_action = picked.action_id
        # “Never mind” to “What would you like to change?” takes back the change, not the draft.
        no_change = (
            run.wave_question in {EDIT, ADD, EDIT_NOTE}
            and typed
            and not self.request.cancel
            and (NEVER_MIND.fullmatch(message) or NOTHING_MORE.fullmatch(message))
        )
        if (
            self.request.cancel
            or (picked and picked.role == "decline")
            or (
                picked is None
                and (
                    refuses(message)
                    or (operation and not no_change and NEVER_MIND.fullmatch(message))
                )
            )
        ):
            if self.offer and self.offer.kind == "action" and operation:
                # They declined the question that came in between, not the draft behind it.
                return self.finish_reply(run, WaveReply(message=LEFT_OUT))
            return self.leave_unlogged(run, everything=refuses_everything(message))
        deadline = monotonic() + 15
        allowed = set(BASE)
        if operation:
            allowed.add(operation)
        chosen = choice_decision(self.offer, picked) if picked and self.offer else None
        if self.offer and self.offer.kind == "confirm" and typed:
            kind = "mood" if run.wave_mood else "note" if run.wave_note else "report"
            answer = picked.id if picked else read_answer(message, run.wave_question, kind)
            if answer and operation is None:
                return self.choice_closed(run)
            question = run.wave_question
            if picked is None and question.endswith(STILL_HERE) and "?" not in question:
                # Nothing was asked about the draft that came back. A no leaves it, and a yes has to
                # be to the draft itself, so that question comes first.
                if DECLINE.fullmatch(message):
                    return self.leave_unlogged(run)
                if answer is None and read_answer(message, LOOKS_RIGHT, kind) == "save":
                    answer = "done"
            if answer == "edit" and run.wave_note:
                return self.ask_for_words(run, EDIT_NOTE, compose=run.wave_note.text)
            if answer in {"edit", "add"}:
                return self.ask_for_words(run, EDIT if answer == "edit" else ADD)
            if answer in {"save", "done"} and operation:
                self.confirmed = answer == "save"
                chosen = WaveDecision(choice=operation, skip_details=True)
        if self.offer and self.offer.kind in CONSENT and typed and picked is None and operation:
            if DECLINE.fullmatch(message):
                return self.leave_unlogged(run)
            if ASSENT.fullmatch(message):
                accept = next(item for item in self.offer.choices if item.role == "accept")
                chosen = choice_decision(self.offer, accept)
        rating = run.wave_mood and run.wave_mood.asking == "mood" and run.wave_mood.value is None
        unrated = typed and picked is None and rating and will_not_rate(message)
        if operation and (no_change or unrated):
            chosen = WaveDecision(choice=operation, skip_details=True)
        self.editing = run.wave_question in {EDIT, EDIT_NOTE} and not no_change
        if typed and not (picked or chosen or self.editing) and just_sharing(message):
            # They said so themselves, so nothing is offered. What they asked to log stays open.
            run.wave_note_declined = True
            offered = run.wave_mood or run.wave_note
            if offered and not offered.consented:
                self.close(run)
                allowed.discard(operation)
        if chosen and chosen.choice not in allowed:
            return self.choice_closed(run)
        editing_note = bool(run.wave_note) and self.editing
        # A failed turn puts these back, so the same tap still means the same thing.
        before = deepcopy((run.wave_mood, run.wave_report, run.wave_note, run.wave_waiting))
        refused = run.wave_refused
        try:
            if self.request.reminder:
                return self.start_reminder(run, self.request.reminder)
            if self.request.activity_action_id:
                return self.start_activity_report(run, self.request.activity_action_id)
            if not chosen and self.look_back(run, message, only_follow_up=bool(operation)):
                allowed.add("show_wave_memory")
                if not self.follows:
                    # What was found is context, not the answer. “What did I agree to do today?”
                    # looks back and is still about the plan, so the planner sees both.
                    self.read_plan(run)
                    allowed |= WITH_PLAN
                if self.follows:
                    # The planner may pick from what was read here, but not look for anything else.
                    allowed.discard("read_wave_memory")
                    if self.follows.fixed and (self.follows.same or not self.found.facts):
                        # Nothing is left to choose or to read, so no model is asked.
                        everything = list(range(len(self.found.facts)))
                        chosen = WaveDecision(choice="show_wave_memory", matches=everything)
            for left in (2, 1, 0):
                if not left:
                    # The last step has to answer.
                    allowed.discard("read_wave_memory")
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError
                skip_details = run.wave_report and SKIP_DETAILS.fullmatch(message)
                if chosen:
                    decision = chosen
                elif skip_details:
                    decision = WaveDecision(choice="continue_wave_report", skip_details=True)
                else:
                    decision = self.runner.planner.decide_wave(
                        {
                            "message": self.request.message,
                            "history": self.chat_so_far(),
                            "previous_messages": self.request.previous,
                            "previous_reply": self.previous_reply(),
                            "pending_mood": run.wave_mood.model_dump(
                                mode="json",
                                exclude={"action_id", "action_revision"},
                            )
                            if run.wave_mood
                            else None,
                            "pending_report": run.wave_report.model_dump(
                                mode="json",
                                exclude={
                                    "action_id",
                                    "action_revision",
                                    "expected_outcome_id",
                                },
                            )
                            if run.wave_report
                            else None,
                            "pending_note": run.wave_note.model_dump(
                                mode="json", exclude={"note_id"}
                            )
                            if run.wave_note
                            else None,
                            "today": self.today.isoformat(),
                            "allowed": sorted(allowed),
                            "observations": self.observations,
                        }
                        | (
                            {"set_aside": [self.name_of(item) for item in run.wave_waiting]}
                            if run.wave_waiting
                            else {}
                        ),
                        timeout=remaining,
                    )
                if monotonic() >= deadline:
                    raise TimeoutError
                if self.read_saved_text and not own_words(decision.activity, run.wave_said):
                    # A name that only a saved record uses is not what they said they did.
                    decision = decision.model_copy(update={"activity": None})
                if decision.reply_kind in ("self_harm", "urgent_self_harm"):
                    return self.crisis(run, decision.reply_kind, decision.crisis_acknowledgment)
                if decision.reply_kind in SUPPORT_MESSAGES:
                    # Medication support is unchanged.
                    decision = WaveDecision(choice="reply_wave", reply_kind=decision.reply_kind)
                    if editing_note and run.wave_note:
                        run.wave_note.text = message
                elif (
                    editing_note
                    and decision.choice != "continue_wave_note"
                    and not (decision.choice == "reply_wave" and is_question(message))
                ):
                    # They were asked for the text of their note, so that is what this is.
                    decision = WaveDecision(choice="continue_wave_note")
                elif decision.choice in MEMORY and mentions_self_harm(message):
                    decision = WaveDecision(choice="reply_wave", reply_kind="self_harm")
                elif self.follows and not self.found.facts:
                    # There is nothing to show, and nothing else may stand in for it.
                    decision = WaveDecision(choice="show_wave_memory")
                elif (
                    decision.choice == "read_wave_memory"
                    and self.found
                    and (self.follows or not left)
                ):
                    # It has looked as often as it may, and nothing fits.
                    decision = WaveDecision(choice="show_wave_memory")
                elif self.answered_without_record(decision, message):
                    decision = WaveDecision(choice="show_wave_memory", matches=self.best_matches())
                if not (chosen or skip_details):
                    decision = self.unless_they_asked(run, decision)
                    if decision.choice == "show_wave_actions" and "actions" in self.observations:
                        allowed.add("show_wave_actions")
                looked = "actions" in self.observations
                if not looked and (
                    decision.choice == "offer_wave_note"
                    or (decision.reply_kind == "out_of_scope" and operation is None)
                ):
                    # Nothing is a note, or out of scope, until it was checked against the plan.
                    decision = WaveDecision(choice="read_wave_actions")
                repeated = None
                if decision.choice in PLAN_READS and decision.choice not in allowed:
                    # This turn has just read that. Another read, or another request, adds nothing.
                    repeated = decision.choice
                    decision = self.without_rereading(run, message)
                if not (chosen or skip_details):
                    if again := self.told_again(run, decision):
                        decision, repeated = again, None
                        allowed.add(again.choice)
                    elif self.only_telling(run, decision, repeated is not None):
                        decision = self.just_heard(run, decision, repeated is not None)
                        repeated = None
                choice = decision.choice
                if not chosen and typed and choice not in READS and mentions_self_harm(message):
                    return self.crisis(run, "self_harm")
                if choice not in allowed:
                    raise ValueError("Unavailable Wave operation")
                turn = run.snapshot.events[-1].turn + 1 if run.snapshot.events else 1
                parent = run.snapshot.events[-1].id if run.snapshot.events else None
                if not (chosen or skip_details):
                    revise = self.trigger and choice not in READS
                    event = run.event(
                        "replan" if revise else "decision",
                        turn,
                        choice=choice,
                        based_on=self.trigger if revise else parent,
                        basis=self.decision_basis(choice, revise),
                    )
                    parent = event.id
                    if revise:
                        self.trigger = None
                target = None
                outcome = None
                needs_target = choice in TARGET_OPERATIONS
                if needs_target:
                    call = run.event(
                        "tool_call",
                        turn,
                        choice="resolve_wave_match",
                        state="running",
                        based_on=parent,
                    )
                    self.runner._publish(run)
                    started = monotonic()
                    matches = self.matches(decision.matches, choice)
                    count = len(matches)
                    outcome = (
                        "wave_multiple_matches"
                        if count > 1
                        else "wave_one_match"
                        if count == 1
                        else "wave_no_match"
                    )
                    call.state = "succeeded"
                    call.elapsed_ms = round((monotonic() - started) * 1000)
                    parent = run.event(
                        "observation",
                        turn,
                        outcome=outcome,
                        count=count,
                        based_on=call.id,
                    ).id
                    self.runner._publish(run)
                    if count == 1:
                        target = matches[0]
                        turn += 1
                if needs_target and target is None:
                    if self.picked_action:
                        reply = WaveReply(
                            message="That’s no longer in your plan, so I’ve left it unlogged."
                        )
                    elif choice == "log_wave_mood" and not matches:
                        reply = WaveReply(
                            message="There isn’t an active mood check-in in your plan right now."
                        )
                    elif choice == "complete_wave_action" and not matches:
                        reply = self.unmatched()
                        outcome = "wave_note_pending" if run.wave_note else None
                    else:
                        reply = self.ask_match(matches)
                elif repeated and choice == "clarify_wave":
                    reply = self.guide(run, repeated)
                elif choice not in {"clarify_wave", "reply_wave"}:
                    call = run.event(
                        "tool_call",
                        turn,
                        choice=choice,
                        state="running",
                        based_on=parent,
                        basis="target_verified" if target else None,
                    )
                    self.runner._publish(run)
                    started = monotonic()
                    reply, outcome = self.execute(decision, target)
                    call.state = "succeeded"
                    call.elapsed_ms = round((monotonic() - started) * 1000)
                    count = None
                    if choice == "read_wave_memory":
                        count = len(self.found.facts)
                    elif choice == "show_wave_memory":
                        count = len(reply.sources)
                    elif choice in READS:
                        count = len(self.inventory)
                    run.event("observation", turn, outcome=outcome, based_on=call.id, count=count)
                    self.runner._publish(run)
                    if choice == "complete_wave_action" and run.wave_report:
                        run.wave_refused = None
                    if reply is None and self.mood_to_save:
                        turn += 1
                        reply = self.finish_mood(run, turn, self.mood_to_save)
                    if choice == "read_wave_memory" and reply is None:
                        allowed.add("show_wave_memory")
                        if self.read_saved_text:
                            allowed.discard("update_wave_reminder")
                        continue
                    if reply is None and self.reasons_for:
                        # Only a line of the summary can answer now, or that there is none.
                        allowed = {"show_wave_memory", "reply_wave"}
                        continue
                    if reply is None:
                        allowed.discard(choice)
                        allowed |= WITH_PLAN
                        # A reminder changes without a yes, so never next to saved text that could
                        # pose as a request.
                        if choice == "read_wave_reminders" and not self.read_saved_text:
                            allowed.add("update_wave_reminder")
                        continue
                else:
                    if not (asks(message) and self.offer and self.offer.kind in CONSENT):
                        self.move_on(run)
                    offer = self.clarify_offer(decision)
                    waiting = self.open_operation(run) is not None
                    draft = None
                    if choice == "clarify_wave":
                        about = "action" if decision.matches else decision.clarify_about
                        text = clarification_message(about)
                        if offer and len(set(decision.matches)) == 1:
                            action = self.inventory[decision.matches[0]]
                            text = f"Is this about “{sentence(label(action))}”?"
                        elif about == "open_draft":
                            if waiting:
                                offer, draft = self.offer, self.draft
                            else:
                                text = clarification_message(None)
                    else:
                        text = self.converse(run, decision)
                        # A side question leaves whatever is open where it was.
                        waiting = waiting and decision.reply_kind in SUPPORT_MESSAGES
                        if decision.reply_kind == "no_opinion" and self.note_question(run, text):
                            text, offer, waiting = (
                                f"{text} {NOTE_QUESTION}",
                                note_consent_offer(),
                                True,
                            )
                            outcome = "wave_note_pending"
                    reply = WaveReply(
                        message=text,
                        waiting=choice == "clarify_wave" or waiting,
                        can_skip=waiting
                        or (choice == "clarify_wave" and len(decision.matches) > 1),
                        offer=offer,
                        draft=draft,
                    )
                    if self.found:
                        self.remember(run)
                if self.left and reply.waiting:
                    reply.message += f" I left “{self.left}” unsaved."
                if choice in ACKNOWLEDGED and not chosen and not reply.changed:
                    self.acknowledge(run, decision, reply)
                if reply.waiting:
                    wait = "wave_clarification_pending"
                    if outcome in PENDING:
                        wait = outcome
                    elif run.wave_report:
                        wait = "wave_report_pending"
                    elif run.wave_mood:
                        wait = "wave_mood_consent_pending"
                        if run.wave_mood.consented:
                            wait = "wave_mood_details_pending"
                    run.event("verification", turn, outcome=wait)
                elif reply.changed:
                    report = self.report_to_summarize
                    note = (
                        report.notes
                        if isinstance(report, PracticeAttempt)
                        else (report.how_it_went if isinstance(report, ActivityAttempt) else None)
                    )
                    if report and note and note.strip():
                        turn += 1
                        self.after_save(run, self.summarize_report, turn, report)
                    mood_summary = None
                    if self.mood_to_summarize and self.mood_to_summarize.values.summary_input():
                        turn += 1
                        mood_summary = self.after_save(
                            run, self.summarize_mood, turn, self.mood_to_summarize
                        )
                    if mood_summary and mood_summary.support:
                        reply.support = mood_summary.support
                        confirmation = saved_message(reply.receipt, reply.message)
                        reply.message = f"{crisis_message(reply.support)}\n\n{confirmation}"
                    else:
                        reply.message = saved_message(
                            reply.receipt,
                            reply.message,
                            mood_summary=mood_summary.text if mood_summary else None,
                        )
                    run.event("verification", turn, outcome="wave_saved")
                return self.finish_reply(run, reply)
        except TimeoutError:
            reason = "limit"
        except Exception:
            reason = "unavailable"
        else:
            reason = "limit"
        # Keep the open choices, so trying the same tap again still refers to this question.
        run.wave_mood, run.wave_report, run.wave_note, run.wave_waiting = before
        run.wave_refused = refused
        run.wave_recall = self.earlier
        if typed and not self.request.choice and mentions_self_harm(message):
            return self.crisis(run, "self_harm")
        reply = WaveReply(
            message="I couldn’t finish that. You can try again.",
            failed=True,
            offer=self.offer,
            draft=self.draft,
        )
        reply = self.with_support(reply)
        self.record_message(run, "assistant", reply.message)
        reply.archive_after = run.wave_archive_after
        run.wave_reply = reply
        self.runner._stop(run, reason)
        return reply

    def heard(self, run: StoredRun, decision: WaveDecision) -> str | None:
        """The app's sentence for what they just said, if the planner picked one."""
        return acknowledgment(decision.question, run.wave_said)

    def acknowledge(self, run: StoredRun, decision: WaveDecision, reply: WaveReply) -> None:
        """Answer the person before the app's own question, once and never beside a bare number."""
        if only_ratings(self.message):
            return
        text = self.heard(run, decision)
        if text is None and (decision.question or "").strip() and not reply.draft:
            text = HEARD
        last = next(
            (item.text for item in reversed(run.wave_transcript or []) if item.role == "assistant"),
            "",
        )
        if text and not last.startswith(text) and not reply.message.startswith(text):
            self.opening.insert(0, text)

    def converse(self, run: StoredRun, decision: WaveDecision) -> str:
        """The app's reply in plain conversation. The planner's own words are never shown.

        It picks what the message is about, or one of the app's sentences by writing it. An answer
        comes from what is stored or from what they said themselves.
        """
        text = (decision.question or "").strip()
        if fixed := fixed_reply(decision.reply_kind):
            return fixed
        if decision.reply_kind == "save_status" or self.is_about_saving(text):
            return self.saved_so_far(run)
        if decision.reply_kind == "rating_scale" and (scale := self.rating_scale(run)):
            return scale
        listed_here = range(len(self.inventory))
        about_plan = decision.matches and all(index in listed_here for index in decision.matches)
        if decision.reply_kind in {"rating_scale", "no_opinion"}:
            text = cannot_answer(self.message)
            if about_plan and text == CANNOT_ANSWER:
                # The limit holds, and what they agreed is still theirs to go by.
                agreed = [how_answer(item) for item in self.plan(decision.matches[:2])]
                return " ".join([YOUR_CALL, *agreed])
            return text
        asked = asks(self.message)
        if asked and about_plan:
            return self.describe(decision.matches)
        if asked and (said := self.said_before(run, text)):
            return said
        if picked := acknowledgment(text, run.wave_said, small_talk=True):
            return picked
        return cannot_answer(self.message) if asked else "I hear you."

    def rating_scale(self, run: StoredRun) -> str | None:
        """What the ends of their agreed mood scale mean, when there is one scale it can be."""
        moods = [
            action
            for action in self.actions.list_actions()
            if isinstance(action, MoodAction)
            and (
                action.id == run.wave_mood.action_id if run.wave_mood else action.state == "active"
            )
        ]
        scales = {
            (scale.minimum_label, scale.maximum_label)
            for action in moods
            if (scale := action.settings.configuration.scale)
        }
        if len(scales) != 1:
            return None
        low, high = scales.pop()
        return f"On your scale, 0 is {low.casefold()} and 10 is {high.casefold()}."

    def note_question(self, run: StoredRun, text: str) -> bool:
        """Open a note with their question, unless they said no or something else is still open."""
        if (
            text != CANNOT_ANSWER
            or run.wave_note_declined
            or run.wave_waiting
            or self.after_support
            or self.open_operation(run)
            or mentions_self_harm(self.message)
        ):
            return False
        self.open_only(run, PendingWaveNote(day=self.today, text=run.wave_said[-1].strip()))
        return True

    def said_before(self, run: StoredRun, text: str) -> str | None:
        """Their own sentence from this chat, whole. The planner only points at it."""
        pointed = YOU_SAID.match(text)
        words = set(stems([pointed[1]])) if pointed else set()
        said = [item.text for item in self.request.history if item.role == "user"]
        said += [self.request.previous or "", *run.wave_said[:-1]]
        for message in reversed(said):
            for part in re.split(r"(?<=[.!?;])\s+", message.strip()):
                if (
                    words
                    and words <= set(stems([part]))
                    and not (part.endswith("?") or mentions_self_harm(part))
                ):
                    return f"You said: “{part}”"
        return None

    def is_about_saving(self, text: str) -> bool:
        """They ask to keep something or whether it was kept, or the planner's answer says so."""
        if asks_to_log(self.message):
            return True
        # A question can also be about an older record. Then what was found answers it.
        return asks(self.message) and (
            claims_a_write(text) or (asks_if_saved(self.message) and not self.read_saved_text)
        )

    def saved_so_far(self, run: StoredRun) -> str:
        """What is saved and what is not, from what is stored and never from what was said."""
        waiting = run.wave_waiting[-1] if run.wave_waiting else None
        if item := run.wave_mood or run.wave_report or run.wave_note or waiting:
            return f"Your {self.name_of(item)} isn’t saved yet."
        return SAVED_IS_SHOWN if self.may_have_saved(run) else NOTHING_SAVED

    @staticmethod
    def may_have_saved(run: StoredRun) -> bool:
        """Something was saved in this chat, or it began in an earlier run that this cannot see."""
        events = run.snapshot.events
        return bool(events and events[0].count) or any(
            event.outcome == "wave_saved" for event in events
        )

    def without_rereading(self, run: StoredRun, message: str) -> WaveDecision:
        """What to do when the planner only asks again for the plan this turn already read.

        Nothing else in its decision counts. Only the person's own words can settle it, when they
        have one meaning, and then with the same checks and the same yes as any other choice.
        """
        if not self.request.choice:
            if mentions_self_harm(message):
                return WaveDecision(choice="reply_wave", reply_kind="self_harm")
            if self.found and (self.follows or (needs_record(message) and not self.told_here())):
                # They asked for a record, and what fits was already found.
                return WaveDecision(choice="show_wave_memory", matches=self.best_matches())
            operation = self.open_operation(run)
            asking = run.wave_mood.asking if run.wave_mood else None
            if operation in {None, "continue_wave_mood"} and only_ratings(message, asking):
                return WaveDecision(choice=operation or "log_wave_mood")
        return WaveDecision(choice="clarify_wave")

    def guide(self, run: StoredRun, repeated: WaveOperation) -> WaveReply:
        """Say that this is not clear yet, and what they can do next. Nothing they have changes."""
        if self.found:
            self.remember(run)
        waiting = self.open_operation(run) is not None
        picked = next((item for item in self.inventory if item.id == self.picked_action), None)
        offer = draft = None
        if picked:
            text = f"What would you like to tell me about “{sentence(label(picked))}”?"
        elif waiting and run.wave_question in {EDIT, ADD}:
            # The same question again, so that the next message still answers it.
            text = run.wave_question
        elif waiting:
            text, offer, draft = UNSURE_OPEN, self.offer, self.draft
        elif repeated == "read_wave_reminders":
            text = UNSURE_REMINDER
        elif not self.inventory:
            text = UNSURE_EMPTY
        elif len(self.inventory) == 1:
            (action,) = self.inventory
            text = f"{UNSURE} Is it about “{sentence(label(action))}”?"
            offer = maybe_action_offer(action.id, DESTINATION_BY_KIND[action.type])
        else:
            # All of the plan or none of it. Showing a part would be a guess.
            offer = self.offer_actions(self.inventory) if len(self.inventory) <= 4 else None
            text = UNSURE_PICK if offer else UNSURE_NAME
        return WaveReply(
            message=text, waiting=True, can_skip=waiting or bool(offer), offer=offer, draft=draft
        )

    @staticmethod
    def move_on(run: StoredRun) -> None:
        offered = run.wave_note or run.wave_mood
        if offered and not offered.consented:
            # They moved on without taking up the offer.
            run.wave_note = run.wave_mood = None
            run.wave_note_declined = True

    def look_back(self, run: StoredRun, message: str, only_follow_up: bool = False) -> bool:
        """Read the records a plain question asks for, so the first plan can already use them.

        With `only_follow_up`, only a question about the answer just given counts.
        """
        if mentions_self_harm(message):
            return False
        call = None
        started = monotonic()
        try:
            last_session = self.memory.last_session
            if self.earlier:
                asked = follow_up(message, self.earlier.search, self.today, last_session)
                if asked and (self.earlier.last or not asked.same):
                    self.follows = asked
            if only_follow_up and not self.follows:
                return False
            asked = self.follows and self.follows.search
            asked = asked or read_question(message, self.today, last_session)
            if asked is None:
                return False
            self.words = stems(asked.words)
            if self.follows and asked.words == self.earlier.search.words:
                self.words = self.earlier.words
            turn = run.snapshot.events[-1].turn + 1
            call = run.event(
                "tool_call",
                turn,
                choice="read_wave_memory",
                state="running",
                based_on=run.snapshot.events[-1].id,
            )
            outcome = self.read_memory(asked)
        except Exception:
            if call:
                call.state = "failed"
            if self.follows and self.follows.fixed:
                # Only those records can answer, so nothing else gets to try.
                raise
            # The planner can still answer, or look for itself.
            self.follows = None
            return False
        call.state = "succeeded"
        call.elapsed_ms = round((monotonic() - started) * 1000)
        run.event(
            "observation", turn, outcome=outcome, based_on=call.id, count=len(self.found.facts)
        )
        return True

    def read_memory(self, asked: WaveMemorySearch) -> Outcome:
        if not self.read_saved_text:
            # Words picked with a record in view may come from it, so they are not kept for later.
            self.asked = asked
        if self.follows and self.follows.same:
            self.found = self.memory.again(self.earlier.last)
        else:
            more = self.follows and self.follows.more
            self.found = self.memory.search(asked, skip=self.earlier.shown if more else ())
        self.read_saved_text |= bool(self.found.facts)
        self.observe_memory(asked)
        return "wave_memory_found" if self.found.facts else "wave_memory_empty"

    def observe_memory(self, asked: WaveMemorySearch) -> None:
        """Show the planner what was found, so it can pick what answers the question."""
        found = []
        for index, fact in enumerate(self.found.facts):
            item = {
                "index": index,
                "kind": fact.kind,
                "date": fact.day.isoformat() if fact.day else None,
                "text": fact.text,
            }
            if fact.status:
                item["status"] = fact.status
            found.append(item)
        self.observations["memory"] = {
            "searched": asked.model_dump(mode="json", exclude_defaults=True),
            "found": found,
            "more": self.found.more,
        }

    def best_matches(self) -> list[int]:
        """What the app itself may show: only a record that uses a word the person used."""
        return [
            self.found.facts.index(fact)
            for fact in self.found.best
            if not self.words or mentions(fact, self.words)
        ]

    def answered_without_record(self, decision: WaveDecision, message: str) -> bool:
        """Only a record can answer a question about records, unless they told Wave in this chat.

        A follow-up is about the records themselves, so what they told Wave does not count.
        """
        if self.found is None or decision.choice != "reply_wave":
            return False
        if self.follows is not None:
            return True
        if decision.reply_kind not in (None, "out_of_scope"):
            # The app's own reply says nothing about a record.
            return False
        about_records = self.chose_to_look or needs_record(message)
        told = self.told_here() and self.said_before(self.run, (decision.question or "").strip())
        return about_records and not told

    def told_here(self) -> bool:
        """Whether the person said something about this earlier in the chat, beyond asking."""
        said = [item.text for item in self.request.history if item.role == "user"]
        said = list(filter(None, map(statements, [*said, self.request.previous or ""])))
        words = set(stems(self.asked.words))
        return any(words & set(stems([text])) for text in said) if words else bool(said)

    def remember(self, run: StoredRun, sources: list[str] | None = None) -> None:
        """Keep what they asked for, so a short follow-up can look again."""
        before, last = [], sources or []
        if self.earlier and self.follows:
            before = self.earlier.shown
            if self.follows.same or (self.follows.more and not last):
                # Still about the same ones, also when some of them are gone by now.
                last = self.earlier.last
        run.wave_recall = WaveRecall(
            search=self.asked,
            words=self.words,
            shown=list(dict.fromkeys([*before, *last])),
            last=last,
        )

    def show_memory(self, decision: WaveDecision) -> tuple[WaveReply, Outcome]:
        """The planner picks which facts answer the question. The app writes them out."""
        if any(index < 0 or index >= len(self.found.facts) for index in decision.matches):
            raise ValueError("Invalid Wave memory")
        self.move_on(self.run)
        facts = [self.found.facts[index] for index in dict.fromkeys(decision.matches)]
        message, sources = NOT_FOUND, []
        if self.reasons_for:
            message, sources = self.tell_reason(facts)
        elif facts:
            same = self.follows is not None and self.follows.same
            message, sources = self.memory.tell(
                facts,
                self.found.more,
                # What they are asking about is theirs, whatever words an edit left in it.
                words=[] if same else self.words,
                missing=same and len(facts) < len(self.earlier.last),
            )
        elif self.follows and self.follows.same and not self.found.facts:
            message = GONE
        elif self.follows and self.follows.more and self.earlier.shown:
            message = NO_MORE
        self.remember(self.run, sources)
        waiting = self.open_operation(self.run) is not None
        return WaveReply(
            message=message,
            waiting=waiting,
            can_skip=waiting,
            # Looking something up leaves the unsaved draft where it was.
            offer=self.offer if waiting and self.draft else None,
            draft=self.draft if waiting else None,
            sources=sources,
            recalled=bool(sources),
        ), "wave_memory_found" if facts else "wave_memory_empty"

    def choice_closed(self, run: StoredRun) -> WaveReply:
        turn = run.snapshot.events[-1].turn if run.snapshot.events else 0
        run.event("verification", turn, outcome="wave_left_unlogged")
        return self.finish_reply(
            run, WaveReply(message="That question has closed, so I haven’t logged anything.")
        )

    def clarify_offer(self, decision: WaveDecision) -> WaveOffer | None:
        """Offer the planner's candidates only when every one is an action it was shown."""
        indices = list(dict.fromkeys(decision.matches))
        if decision.choice != "clarify_wave" or any(
            index < 0 or index >= len(self.inventory) for index in indices
        ):
            return None
        candidates = [self.inventory[index] for index in indices]
        if len(candidates) == 1:
            action = candidates[0]
            return maybe_action_offer(action.id, DESTINATION_BY_KIND[action.type])
        return self.offer_actions(candidates)

    def offer_actions(self, candidates) -> WaveOffer | None:
        return action_offer(
            [
                (action.id, DESTINATION_BY_KIND[action.type], label(action), KINDS[action.type])
                for action in candidates[:4]
            ]
        )

    def read(self, reminders=False):
        self.inventory = [
            action for action in self.actions.list_actions() if action.state == "active"
        ]
        items = []
        for index, action in enumerate(self.inventory):
            recent = []
            if isinstance(action, TodoAction):
                now = self.services.todo_reminder_service.now()
                zone = self.actions.todo_outcome_zone(action, self.zone.key)
                today = now.astimezone(zone).date()
                repeat = action.schedule.repeat if action.schedule else None
                current = (
                    occurrence_schedule(action.schedule, action.schedule.time or "00:00")
                    if repeat
                    else None
                )
                available_today = current.includes(today) if current else not repeat
                done_today = self.actions.todo_completed_at(action, today if repeat else None)
                todo = {
                    "today": today.isoformat(),
                    "repeat": action.schedule and repeat_label(action.schedule),
                    "available_today": available_today,
                    "completed": bool(done_today),
                    "completed_today": bool(
                        done_today and (repeat or done_today.astimezone(zone).date() == today)
                    ),
                }
                by_scope = {entry.occurrence_date: entry for entry in action.outcomes}
                recent = [
                    {
                        "status": "confirmed",
                        "outcome": entry.outcome,
                        "date": entry.relevant_date.isoformat(),
                    }
                    for entry in by_scope.values()
                ]
                recent.extend(
                    {
                        "status": "confirmed",
                        "outcome": "completed",
                        "date": entry.local_date.isoformat(),
                    }
                    for entry in action.occurrence_completions
                    if entry.local_date not in by_scope
                )
                if (
                    action.completed_at
                    and None not in by_scope
                    and not any(
                        entry.completed_at == action.completed_at
                        for entry in action.occurrence_completions
                    )
                ):
                    recent.append(
                        {
                            "status": "confirmed",
                            "outcome": "completed",
                            "date": action.completed_at.astimezone(zone).date().isoformat(),
                        }
                    )
                recent = sorted(recent, key=lambda entry: entry["date"], reverse=True)[:3]
            elif isinstance(action, MoodAction):
                today = self.mood_day(action)
                entries = self.actions.list_entries(action.id, today - timedelta(days=7), today)
                recent = [
                    {"status": entry.status, "date": entry.values.relevant_date.isoformat()}
                    for entry in entries[:3]
                ]
            else:
                attempts = self.attempt_service(action).list_attempts(action.id)
                recent = [
                    {
                        "status": item.status,
                        "outcome": item.outcome,
                        "date": self.attempt_day(item).isoformat(),
                    }
                    for item in attempts[:3]
                ]
            item = {
                "index": index,
                "label": label(action),
                # The agreed wording, so an everyday description can be matched by meaning.
                "task": action.settings.exact_task,
                "kind": KINDS[action.type],
                "recent": recent,
            }
            if time := plan_time(action):
                item["time"] = time
            if planned := planned_dates(action, plan_zone(action, self.zone)):
                following = next_day(planned, self.today, finished_days(action))
                item["next_date"] = following and following.isoformat()
            if isinstance(action, TodoAction):
                item.update(todo)
            if isinstance(action, MoodAction):
                item["input_kind"] = action.settings.configuration.input_kind
                item["measures"] = action.settings.what_to_record
            if isinstance(action, ActivityAction):
                item["general"] = action.settings.assignment_kind == "general"
                item["mentioned_activities"] = [
                    mention.label for mention in action.activity_mentions
                ][:8]
            if reminders:
                reminder = None
                if isinstance(action, TodoAction):
                    reminder = action.reminder
                elif isinstance(action, (ActivityAction, PracticeAction)):
                    record = self.actions.load_recurring_reminder(action.id)
                    reminder = record.rule if record else None
                item["reminder"] = reminder.model_dump(mode="json") if reminder else None
            items.append(item)
        self.observations["actions"] = items
        if reminders:
            self.observations["session_reminder"] = (
                self.services.session_reminder_service.load().enabled
            )

    def execute(self, decision: WaveDecision, target) -> tuple[WaveReply | None, Outcome]:
        choice = decision.choice
        if choice == "read_wave_memory":
            looked = self.found is not None
            self.chose_to_look |= not looked
            outcome = self.read_memory(decision.memory or WaveMemorySearch())
            if looked and not self.read_saved_text:
                # Two looks found nothing, so another request would only repeat them.
                return self.show_memory(WaveDecision(choice="show_wave_memory"))
            return None, outcome
        if choice == "show_wave_memory" and self.found:
            return self.show_memory(decision)
        if choice in READS:
            reminders = choice == "read_wave_reminders"
            self.read(reminders)
            return None, "wave_reminders_found" if reminders else "wave_actions_found"
        if choice in DESTINATIONS:
            destination, message = DESTINATIONS[choice]
            if decision.intent != "request":
                message, button = PLACES[choice]
                offer = place_offer(button, destination)
                return WaveReply(message=message, offer=offer), "wave_opened"
            return WaveReply(message=message, destination=destination), "wave_opened"
        if choice == "show_wave_actions":
            return self.show_plan(decision)
        if choice == "continue_wave_mood" and self.run.wave_mood:
            action = self.actions.load_mood_action(self.run.wave_mood.action_id)
            return self.log_mood(action, decision)
        if choice == "continue_wave_report" and self.run.wave_report:
            if self.run.wave_report.kind == "todo":
                return self.todo_report(self.run.wave_report.action_id, decision)
            action = self.actions.load_action(self.run.wave_report.action_id)
            return self.report(action, decision)

        if choice == "offer_wave_note":
            return self.offer_note(decision)
        if choice == "continue_wave_note" and self.run.wave_note:
            return self.note(self.run.wave_note, decision)

        if target is None:
            raise ValueError("Action required")
        if choice != "update_wave_reminder" and not (
            choice == "open_wave_action" and isinstance(target, TodoAction)
        ):
            self.turn_to(self.run, target.id)
        if choice == "complete_wave_action" and isinstance(target, TodoAction):
            return self.todo_report(target.id, decision, observed=target)
        action = self.actions.load_action(target.id)
        if action.state != "active":
            return WaveReply(message="That action is no longer active."), "wave_already_saved"
        if choice == "update_wave_reminder":
            return self.update_reminder(action, decision)
        if choice in {"log_wave_mood", "open_wave_action"} and isinstance(action, MoodAction):
            return self.log_mood(action, decision)
        if isinstance(action, (ActivityAction, PracticeAction)) and choice in {
            "complete_wave_action",
            "open_wave_action",
        }:
            return self.report(action, decision)
        return self.open_action(action)

    def ask_match(self, candidates):
        if not candidates:
            return WaveReply(
                message="I couldn’t find that in your plan. Which action did you mean?",
                waiting=True,
            )
        names = " or ".join(f"{label(action)} ({KINDS[action.type]})" for action in candidates[:4])
        if all(
            label(action).casefold() == label(candidates[0]).casefold() for action in candidates
        ):
            kinds = list(dict.fromkeys(KINDS[action.type] for action in candidates))
            if len(kinds) == len(candidates):
                names = " or ".join(f"your {kind}" for kind in kinds)
        return WaveReply(
            message=f"Did you mean {names}?",
            waiting=True,
            can_skip=True,
            offer=self.offer_actions(candidates),
        )

    def unmatched(self) -> WaveReply:
        """Something real happened, but it is not an agreed action. Never pick one for them."""
        if self.run.wave_note_declined or not self.run.wave_said:
            return WaveReply(message=NO_MATCH_DECLINED)
        pending = PendingWaveNote(day=self.today, text=self.run.wave_said[-1].strip())
        self.open_only(self.run, pending)
        return invite(NO_MATCH)

    def offer_note(self, decision: WaveDecision) -> tuple[WaveReply, Outcome]:
        said = self.run.wave_said
        if self.run.wave_note_declined and not decision.note_requested:
            heard = self.heard(self.run, decision) or HEARD
            return WaveReply(message=heard), "wave_left_unlogged"
        if decision.note_requested and own_words(decision.note_text, said) is None:
            waiting = [item for item in self.run.wave_waiting if isinstance(item, PendingWaveNote)]
            if waiting:
                # They ask for the note they had already started.
                self.run.wave_waiting.remove(waiting[-1])
                self.open_only(self.run, waiting[-1])
                return self.note(waiting[-1], decision)
        pending = PendingWaveNote(
            day=note_day(decision, self.today),
            text=first_words(decision, said),
            feeling=own_words(decision.note_feeling, said),
        )
        self.open_only(self.run, pending)
        if decision.note_requested:
            return self.note(pending, decision)
        # What happened to them comes before anything the app has to say about its drafts.
        self.opening.insert(0, self.heard(self.run, decision) or HEARD)
        return invite(INVITE), "wave_note_pending"

    def note(self, pending: PendingWaveNote, decision: WaveDecision) -> tuple[WaveReply, Outcome]:
        if self.confirmed and pending.consented and pending.text:
            saved = self.services.journey_note_service.create(
                pending.note_id, pending.day, pending.text, pending.feeling
            )
            self.run.wave_note = None
            return WaveReply(
                message="I saved your note.", changed=True, receipt=note_receipt(saved)
            ), "wave_saved"
        self.run.wave_note, reply = collect_note(
            pending, decision, self.run.wave_said, editing=self.editing
        )
        return reply, "wave_confirmation_pending" if reply.draft else "wave_note_pending"

    def matches(self, indices, choice):
        if any(index < 0 or index >= len(self.inventory) for index in indices):
            raise ValueError("Invalid Wave match")
        if self.picked_action:
            # The person already chose. The planner cannot widen or change that.
            return [
                action
                for action in self.inventory
                if action.id == self.picked_action
                and (choice != "log_wave_mood" or isinstance(action, MoodAction))
            ]
        matched = [self.inventory[index] for index in dict.fromkeys(indices)]
        if choice == "log_wave_mood":
            # A mood report identifies the action type even if the planner omitted its index.
            choices = matched or self.inventory
            return [action for action in choices if isinstance(action, MoodAction)]
        if len(matched) != 1:
            return matched
        chosen = matched[0]
        text = self.request.message.casefold()
        explicit = [
            kind
            for kind in KINDS.values()
            if re.search(r"\b" + re.escape(kind.casefold()) + r"\b", text)
        ]
        pool = self.inventory
        if explicit == [KINDS[chosen.type]]:
            pool = [action for action in pool if action.type == chosen.type]
        # Independently catch identical names across action families, even if the model omits one.
        name = re.sub(r"[^\w]+", " ", label(chosen).casefold()).strip()
        return [
            action
            for action in pool
            if re.sub(r"[^\w]+", " ", label(action).casefold()).strip() == name
        ]

    def unless_they_asked(self, run: StoredRun, decision: WaveDecision) -> WaveDecision:
        """Nothing opens, and no reminder changes, only because a message mentions it.

        The planner says what they want before it picks an operation. When that is not a request,
        it looks at the plan and decides again. A place it still picks is offered as a button.
        """
        if answered := self.from_the_plan(run, decision):
            return answered
        if decision.intent == "request":
            return decision
        about = {"intent": decision.intent, "matches": decision.matches}
        if decision.choice == "update_wave_reminder":
            if decision.intent == "question":
                return WaveDecision(choice="show_wave_actions", plan_question="when", **about)
            return WaveDecision(choice="clarify_wave", clarify_about="reminder_schedule")
        if decision.choice == "open_wave_action" and decision.intent == "question":
            how = decision.plan_question or "how"
            return WaveDecision(choice="show_wave_actions", plan_question=how, **about)
        if (
            decision.choice in DESTINATIONS
            and decision.intent in {"question", "report", "conversation"}
            and "actions" not in self.observations
        ):
            self.observations["not_opened"] = decision.choice
            return WaveDecision(choice="read_wave_actions", intent=decision.intent)
        return decision

    def from_the_plan(self, run: StoredRun, decision: WaveDecision) -> WaveDecision | None:
        """A question about the plan is answered by the plan, whatever operation came with it.

        Naming a part of the plan already says it is a question. “Can you remind me what’s on
        tonight?” may be called a request, and it still only wants an answer.
        """
        about, choice = decision.plan_question, decision.choice
        if choice == "open_wave_action" and decision.intent == "request":
            return None
        # The planner's other reading of the message, unless the app has its own answer for that.
        instead = choice in NOT_THE_PLAN or (
            choice == "reply_wave" and decision.reply_kind in {None, "no_opinion", "out_of_scope"}
        )
        past = (decision.day_offset or 0) < 0 or (
            decision.todo_date is not None and decision.todo_date < self.today
        )
        if self.reasons_for or self.follows or past:
            # What happened on an earlier day is in the records.
            return None
        if about == "day" and (instead or choice in PLAN_READS):
            # A day needs no choice between actions, so the plan can be read and told at once.
            if "actions" not in self.observations:
                self.read_plan(run)
            return decision.model_copy(update={"choice": "show_wave_actions", "matches": []})
        named = choice in MEMORY or decision.matches
        if about in {"when", "how", "why"} and instead and not named:
            read = "actions" in self.observations
            # The screen they were taken for says what the question is about.
            look = "read_wave_reminders" if choice == "open_wave_reminders" else "read_wave_actions"
            return decision.model_copy(update={"choice": "show_wave_actions" if read else look})
        return None

    def plan(self, indices: list[int]) -> list[PlanItem]:
        """These actions as they stand in the plan, or all of it."""
        if any(index < 0 or index >= len(self.inventory) for index in indices):
            raise ValueError("Invalid Wave match")
        indices = list(dict.fromkeys(indices)) or range(len(self.inventory))
        actions = [self.inventory[index] for index in indices]
        return plan_items(
            actions,
            [self.observations["actions"][index] for index in indices],
            self.actions.now(),
            self.zone,
            [self.memory.session_day(action.recording_id) for action in actions],
        )

    def show_plan(self, decision: WaveDecision) -> tuple[WaveReply | None, Outcome]:
        """Answer from the plan. The planner says which part of it they asked about."""
        about, chosen = decision.plan_question, decision.matches
        if about == "why":
            return self.look_for_reason(chosen)
        # Reminders were read only because they asked about one.
        reminders = "session_reminder" in self.observations and about == "when"
        if chosen and (about in {None, "status"} or reminders):
            return WaveReply(message=self.describe(chosen)), "wave_actions_found"
        items = self.plan(chosen)
        day = decision.todo_date
        if day is None and decision.day_offset:
            day = self.today + timedelta(days=decision.day_offset)
        if chosen and about in {"when", "how"}:
            tell = when_answer if about == "when" else how_answer
            text = " ".join(tell(item) for item in items[:4])
        else:
            day = None if day == self.today else day
            text = day_answer(items, day)
        # Another day's check-in cannot be filled in now.
        offer = None if day and day != self.today else open_offer(items)
        return WaveReply(message=text, offer=offer), "wave_actions_found"

    def look_for_reason(self, indices: list[int]) -> tuple[WaveReply | None, Outcome]:
        """Let the planner point at the reviewed line that says why. It never writes a reason."""
        items = self.plan(indices)
        about = listed(list(dict.fromkeys(item.name for item in items))[:3]) or "your plan"
        self.found = self.memory.reviewed_lines({item.action.recording_id for item in items})
        if not self.found.facts:
            self.found = None
            return WaveReply(
                message=f"I can’t see a reviewed session summary for {about}, "
                "so I can’t tell you why it was agreed."
            ), "wave_memory_empty"
        self.reasons_for = [about]
        self.chose_to_look = self.read_saved_text = True
        self.observe_memory(WaveMemorySearch(kinds=["session"]))
        return None, "wave_memory_found"

    def tell_reason(self, facts: list[Fact]) -> tuple[str, list[str]]:
        [about] = self.reasons_for
        if not facts:
            return (
                f"Your session summary doesn’t say why for {about}. "
                "You could ask about it in your next session."
            ), []
        day = facts[0].day
        near = day and day_text(day, self.today)
        above = "From your session summary:"
        if near:
            above = f"From your session summary of {near}:"
            if "," not in near:
                above = f"From {near}’s session summary:"
        lines = [fact for fact in facts if fact.day == day][:2]
        text = "\n".join([above, *(f"• {fact.text}" for fact in lines)])
        return text, [fact.source for fact in lines]

    def describe(self, indices: list[int]) -> str:
        """What the plan and the entries just read say about these actions, and nothing more."""
        if any(index < 0 or index >= len(self.inventory) for index in indices):
            raise ValueError("Invalid Wave match")
        told = []
        for index in list(dict.fromkeys(indices))[:4]:
            action, item = self.inventory[index], self.observations["actions"][index]
            # Reminders were read only because they asked about one. A done to-do has none to come.
            if "session_reminder" in self.observations and not item.get("completed"):
                told.append(self.describe_reminder(action))
            else:
                told.append(action_status(item, self.today))
        return " ".join(told)

    def describe_reminder(self, action) -> str:
        """The reminder the scheduler would use, so an older rule behind a schedule is ignored."""
        allowed, services, rule = self.actions.reminder_preferences(), self.services, None
        if isinstance(action, MoodAction):
            on = services.mood_reminder_service.enabled and allowed.check_ins
            on = on and action.reminders_enabled
        elif isinstance(action, TodoAction):
            on = services.todo_reminder_service.enabled and allowed.actions
            rule = action.reminder
        else:
            on = services.recurring_reminder_service.enabled and allowed.actions
            record = self.actions.load_recurring_reminder(action.id)
            rule = record.rule if record else None
        if action.schedule and action.schedule.alert != "legacy":
            rule = action.schedule
        on = on and self.actions.action_is_confirmed(action)
        return reminder_status(action_names([action])[0], rule, self.today, on=on)

    def open_action(self, action):
        return WaveReply(
            message=f"Opening {label(action)}.",
            destination=DESTINATION_BY_KIND[action.type],
            action_id=action.id,
        ), "wave_opened"

    def attempt_service(self, action):
        return (
            self.services.activity_attempt_service
            if isinstance(action, ActivityAction)
            else self.services.practice_attempt_service
        )

    def attempt_day(self, attempt):
        return attempt.relevant_date or attempt.created_at.astimezone(self.zone).date()

    def todo_report(
        self, action_id: UUID, decision: WaveDecision, *, observed: TodoAction | None = None
    ) -> tuple[WaveReply, Outcome]:
        pending = self.run.wave_report
        now = self.services.todo_reminder_service.now()
        try:
            action = self.actions.load_todo(action_id)
        except ActionNotFoundError:
            return self.todo_plan_changed()
        revision = pending.action_revision if pending else observed.revision if observed else None
        if action.revision != revision or (
            pending and (pending.kind != "todo" or pending.action_id != action.id)
        ):
            return self.todo_plan_changed()
        if not self.actions.action_is_confirmed(action):
            self.run.wave_report = None
            return WaveReply(
                message="Confirm this to-do in your session actions before logging an outcome."
            ), "wave_left_unlogged"

        zone = self.actions.todo_outcome_zone(action, self.zone.key)
        today = now.astimezone(zone).date()
        explicit_day = decision.todo_date
        if explicit_day is None and decision.day_offset is not None:
            explicit_day = today + timedelta(days=decision.day_offset)
        if pending:
            explicit_day = self.named_day(decision, today)
        day = explicit_day or (pending.day if pending else today)
        if day > today:
            # A report that is already open keeps its day until they name one that fits.
            return WaveReply(
                message="Which date did this actually happen? I can log today or an earlier date.",
                waiting=True,
                can_skip=True,
            ), "wave_clarification_pending"
        repeat = action.schedule and action.schedule.repeat
        occurrence = day if repeat else None
        if pending and day != pending.day:
            latest = self.actions.latest_todo_outcome(action, occurrence)
            pending = pending.model_copy(
                update={"day": day, "expected_outcome_id": latest.id if latest else None}
            )
        if repeat and not pending and explicit_day is None:
            alert = alert_occurrence(action.schedule, now)
            if (
                alert
                and alert[0] != today
                and action.schedule_publication
                and action.schedule_publication.local_date == alert[0]
            ):
                return WaveReply(
                    message="Which date are you reporting for this repeating to-do?",
                    waiting=True,
                    can_skip=True,
                ), "wave_clarification_pending"
        if self.actions.todo_completed_at(action, occurrence):
            self.run.wave_report = None
            message = f"{label(action)} is already complete."
            if repeat:
                message = f"{label(action)} is already complete for that date."
            return WaveReply(message=message), "wave_already_saved"
        if repeat:
            try:
                self.actions._todo_occurrence_is_open(action, day, now)
            except ActionConflictError:
                return WaveReply(
                    message="That date isn’t on the schedule. Which date did you mean?",
                    waiting=True,
                    can_skip=True,
                ), "wave_clarification_pending"

        if pending is None:
            latest = self.actions.latest_todo_outcome(observed, occurrence) if observed else None
            self.open_only(self.run)
            pending = PendingWaveReport(
                action_id=action.id,
                action_revision=action.revision,
                kind="todo",
                day=day,
                expected_outcome_id=latest.id if latest else None,
            )
        pending, question = collect_todo_report(
            pending,
            decision,
            self.run.wave_said,
            label(action),
            confirmed=self.confirmed,
            editing=self.editing,
        )
        self.run.wave_report = pending
        if question:
            return question, self.report_wait(question)

        self.run.wave_report = None
        try:
            updated, saved = self.actions.save_todo_outcome(
                action.id,
                SaveTodoOutcomeRequest(
                    outcome=pending.outcome,
                    relevant_date=day,
                    occurrence_date=occurrence,
                    note=pending.details.notes,
                    time_zone=zone.key,
                    expected_revision=pending.action_revision,
                    expected_outcome_id=pending.expected_outcome_id,
                ),
                now,
            )
        except (ActionConflictError, ActionNotFoundError):
            return self.todo_plan_changed()
        if not saved:
            return WaveReply(
                message=f"That outcome is already logged for {label(action)}."
            ), "wave_already_saved"
        message = (
            f"Marked {label(action)} complete."
            if pending.outcome == "completed"
            else f"Logged the outcome for {label(action)}."
        )
        entry = self.actions.latest_todo_outcome(updated, occurrence)
        return WaveReply(
            message=message,
            changed=True,
            receipt=todo_receipt(updated, entry, label(updated)) if entry else None,
        ), "wave_saved"

    @staticmethod
    def report_wait(question: WaveReply) -> Outcome:
        return "wave_confirmation_pending" if question.draft else "wave_report_pending"

    def named_day(self, decision: WaveDecision, today: date) -> date | None:
        """A correction of the day. The planner also fills one in when they named none."""
        if not names_a_day(self.message):
            return None
        if decision.todo_date or decision.day_offset is None:
            return decision.todo_date
        return today + timedelta(days=decision.day_offset)

    def todo_plan_changed(self):
        self.run.wave_report = None
        return WaveReply(
            message="That to-do or its latest outcome changed, so I’ll leave this report unlogged."
        ), "wave_left_unlogged"

    def report(self, action, decision):
        pending = self.run.wave_report
        if not isinstance(action, (ActivityAction, PracticeAction)) or action.state != "active":
            self.run.wave_report = None
            return WaveReply(
                message="That plan has changed, so I’ll leave it unlogged."
            ), "wave_left_unlogged"
        if pending and (
            pending.action_id != action.id or pending.action_revision != action.revision
        ):
            self.run.wave_report = None
            return WaveReply(
                message="That plan has changed, so I’ll leave it unlogged."
            ), "wave_left_unlogged"
        named = self.named_day(decision, self.today) if pending else None
        if named and named > self.today:
            return WaveReply(message=PLANNED, waiting=True, can_skip=True), "wave_report_pending"
        if pending and named:
            pending = pending.model_copy(update={"day": named})
        if pending is None:
            self.open_only(self.run)
            if decision.day_offset == 1:
                return WaveReply(
                    message=PLANNED,
                    waiting=True,
                ), "wave_clarification_pending"
            pending = PendingWaveReport(
                action_id=action.id,
                action_revision=action.revision,
                kind="activity" if isinstance(action, ActivityAction) else "practice",
                day=self.today + timedelta(days=decision.day_offset or 0),
                activity=action.settings.agreed_activity
                if isinstance(action, ActivityAction)
                else None,
            )
        pending, question = collect_report(
            action,
            pending,
            decision,
            self.run.wave_said,
            label(action),
            confirmed=self.confirmed,
            editing=self.editing,
        )
        self.run.wave_report = pending
        if question:
            if (
                isinstance(action, PracticeAction)
                and decision.choice == "open_wave_action"
                and question.offer
                and not pending.outcome
            ):
                question.offer = with_practice_start(question.offer, action.id)
            return question, self.report_wait(question)
        reply, outcome, self.report_to_summarize = save_report(
            action,
            self.attempt_service(action),
            pending,
            self.attempt_day,
            pending.activity or label(action),
        )
        self.run.wave_report = None
        return reply, outcome

    def summarize_report(
        self, run: StoredRun, turn: int, attempt: ActivityAttempt | PracticeAttempt
    ) -> None:
        practice = isinstance(attempt, PracticeAttempt)
        call = run.event(
            "tool_call",
            turn,
            choice="summarize_wave_practice" if practice else "summarize_wave_activity",
            state="running",
            based_on=run.snapshot.events[-1].id,
        )
        self.runner._publish(run)
        started = monotonic()
        if isinstance(attempt, PracticeAttempt):
            summary = self.services.practice_attempt_service.attach_note_summary(
                attempt
            ).notes_summary
            outcome = "wave_practice_summarized" if summary else "wave_practice_note_kept"
        else:
            summary = self.services.activity_attempt_service.attach_note_summary(
                attempt
            ).how_it_went_summary
            outcome = "wave_activity_summarized" if summary else "wave_activity_note_kept"
        call.state = "succeeded"
        call.elapsed_ms = round((monotonic() - started) * 1000)
        run.event("observation", turn, based_on=call.id, outcome=outcome)

    def mood_day(self, action):
        zone = ZoneInfo(
            action.schedule.time_zone
            if action.schedule
            else action.settings.preferred_time_zone or self.request.time_zone
        )
        return self.actions.now().astimezone(zone).date()

    def log_mood(self, action: MoodAction, decision: WaveDecision):
        pending = self.run.wave_mood
        day = self.mood_day(action)
        if pending and (
            pending.action_id != action.id
            or pending.action_revision != action.revision
            or pending.day != day
            or action.state != "active"
        ):
            self.run.wave_mood = None
            return WaveReply(
                message="That check-in has changed, so I’ve left it unsaved."
            ), "wave_left_unlogged"
        other_day = decision.day_offset not in (None, 0)
        if other_day and (pending is None or names_a_day(self.message)):
            return WaveReply(
                message="Are you talking about today’s mood?", waiting=True, can_skip=True
            ), "wave_clarification_pending"
        if pending is None:
            if (action.settings.start_date and day < action.settings.start_date) or (
                action.settings.end_date and day > action.settings.end_date
            ):
                return WaveReply(
                    message="Your mood check-in isn’t open today."
                ), "wave_left_unlogged"
            if any(
                entry.status == "confirmed"
                for entry in self.actions.list_entries(action.id, day, day)
            ):
                message = "You’ve already logged today’s mood."
                if decision.mood_value is not None or asks_to_log(self.message):
                    message += " You can change it from the saved check-in."
                return WaveReply(message=message), "wave_already_saved"
            self.open_only(self.run)
        draft = pending or PendingWaveMood(
            action_id=action.id,
            action_revision=action.revision,
            day=day,
        )
        self.run.wave_mood, reply, outcome = collect_mood(
            action,
            draft,
            decision,
            self.mood_words(),
            first=pending is None,
            said=self.run.wave_said[:-1],
            may_offer=not self.run.wave_note_declined,
            heard=self.heard(self.run, decision),
            confirmed=self.confirmed,
            editing=self.editing,
            guided=self.request.guided_mood and not mentions_self_harm(self.message),
        )
        if reply and reply.destination == "mood":
            # Explicit consent, but no whole-day number yet: use the exact same
            # adaptive entry as Home / Wave's to-dos. The guided flow owns confirmation.
            collected = self.run.wave_mood
            assert collected is not None
            context = collected.context
            if collected.feeling and collected.feeling not in (context or ""):
                context = "\n".join(filter(None, [context, collected.feeling]))[:2000]
            initial = {
                key: value
                for key, value in {
                    "context": context,
                    "energy_value": collected.energy_value,
                    "sleep_quality_value": collected.sleep_quality_value,
                    "motivation_value": collected.motivation_value,
                }.items()
                if value is not None
            }
            self.run.wave_mood = None
            try:
                entry = self.actions.open_daily(
                    action.id, self.request.time_zone, adaptive=True, initial_answers=initial
                )
            except ActionConflictError:
                return WaveReply(
                    message="Your mood check-in isn’t open today."
                ), "wave_left_unlogged"
            if entry.status == "confirmed":
                return WaveReply(
                    message="You’ve already logged today’s mood."
                ), "wave_already_saved"
            if context and entry.values.context == context:
                reply.message = "Let’s check in. You can review what you shared before saving."
            return reply, outcome
        if self.run.wave_mood is None:
            self.run.wave_note_declined = True
        if reply is None:
            self.mood_to_save = action
        return reply, outcome

    def mood_words(self) -> str:
        """This message, with the one before it when Wave only asked what that was about."""
        said = self.run.wave_said
        if self.message and self.run.wave_question == OPEN_DRAFT and len(said) > 1:
            return f"{said[-2]}\n{self.message}"
        return self.message

    def finish_mood(self, run: StoredRun, turn: int, action: MoodAction) -> WaveReply:
        pending = run.wave_mood
        if pending is None or not self.confirmed:
            raise ValueError("Wave saves a mood only after the person confirms its draft")
        call = run.event(
            "tool_call",
            turn,
            choice="save_wave_mood",
            state="running",
            based_on=run.snapshot.events[-1].id,
        )
        self.runner._publish(run)
        started = monotonic()
        saved, reason = save_mood(
            self.actions,
            action,
            pending,
            self.request.time_zone,
            f"{self.run_id}:{run.wave_sequence}",
        )
        run.wave_mood = None
        call.state = "succeeded"
        call.elapsed_ms = round((monotonic() - started) * 1000)
        run.event(
            "observation",
            turn,
            based_on=call.id,
            outcome="wave_saved" if saved else "wave_left_unlogged",
        )
        self.mood_to_summarize = saved
        return WaveReply(
            message=reason or "Logged today’s mood.",
            changed=saved is not None,
            receipt=mood_receipt(action, saved, label(action)) if saved else None,
        )

    @staticmethod
    def after_save[T, R](
        run: StoredRun, summarize: Callable[[StoredRun, int, T], R], turn: int, entry: T
    ) -> R | None:
        """The entry is already saved, so a failed summary must never read as a failed save."""
        try:
            return summarize(run, turn, entry)
        except Exception:
            call = run.snapshot.events[-1]
            if call.state == "running":
                call.state = "failed"
            return None

    def summarize_mood(self, run: StoredRun, turn: int, entry: MoodEntry) -> MoodSummary | None:
        call = run.event(
            "tool_call",
            turn,
            choice="summarize_entry",
            state="running",
            based_on=run.snapshot.events[-1].id,
        )
        self.runner._publish(run)
        started = monotonic()
        summary = None
        try:
            saved = self.services.mood_preparation_service.summarize(
                entry.action_id,
                entry.id,
                entry.revision,
                retry=False,
            )
            if saved.ai_summary and saved.ai_summary.status == "ready":
                summary = saved.ai_summary
        except ActionError:
            pass
        call.state = "succeeded"
        call.elapsed_ms = round((monotonic() - started) * 1000)
        run.event(
            "observation",
            turn,
            based_on=call.id,
            outcome="summary_ready" if summary else "entry_saved",
        )
        return summary

    def update_reminder(self, action, decision):
        if isinstance(action, TodoAction):
            current = action.reminder
            if not self.services.todo_reminder_service.enabled and not current:
                return WaveReply(message="Reminders aren’t available right now."), "unavailable"
            if action.completed_at:
                return WaveReply(
                    message=f"{label(action)} is already complete."
                ), "wave_already_saved"
            time = decision.time or (current.time if current else None)
            if not time or (decision.day_offset is None and not current):
                return WaveReply(
                    message="What day and time should I remind you?", waiting=True
                ), "wave_clarification_pending"
            zone = current.time_zone if current else self.request.time_zone
            day = (
                current.date
                if decision.day_offset is None
                else self.actions.now().astimezone(ZoneInfo(zone)).date()
                + timedelta(days=decision.day_offset)
            )
            settings = self.services.todo_reminder_service.update(
                action.id,
                TodoReminderUpdate(
                    rule=TodoReminderRule(date=day, time=time, time_zone=zone),
                    expected_revision=action.revision,
                ),
            )
        elif (
            isinstance(action, (ActivityAction, PracticeAction))
            and decision.time
            and decision.day_offset is None
        ):
            current = self.actions.load_recurring_reminder(action.id)
            if not current:
                return WaveReply(
                    message="Opening reminders.", destination="reminders"
                ), "wave_opened"
            settings = self.services.recurring_reminder_service.update(
                action.id,
                RecurringReminderUpdate(
                    rule=RecurringReminderRule.model_validate(
                        {**current.rule.model_dump(), "time": decision.time}
                    ),
                    expected_revision=current.revision,
                ),
            )
        else:
            return WaveReply(message="Opening reminders.", destination="reminders"), "wave_opened"
        rule = settings.reminder
        return WaveReply(
            message=f"Updated the reminder for {label(action)}.",
            changed=True,
            receipt=reminder_receipt(
                action.id, label(action), rule.time, getattr(rule, "date", None)
            )
            if rule
            else None,
        ), "wave_saved"
