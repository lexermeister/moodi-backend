"""Route Wave requests through the same workspace services as the guided screens."""

import re
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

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
from app.schemas.practice_attempts import PracticeAttempt
from app.schemas.reminders import (
    RecurringReminderRule,
    RecurringReminderUpdate,
    TodoReminderRule,
    TodoReminderUpdate,
)
from app.schemas.wave import (
    PendingWaveMood,
    PendingWaveReport,
    WaveDecision,
    WaveOffer,
    WaveReminderRef,
    WaveReply,
    WaveTranscriptMessage,
    WaveTurn,
)
from app.services.action_schedule import alert_occurrence, occurrence_schedule
from app.services.actions import ActionConflictError, ActionError, ActionNotFoundError
from app.services.agent_runner import StoredRun
from app.services.wave_mood import SKIP_MOOD_DETAILS, THANKS, collect_mood, save_mood
from app.services.wave_reminders import open_reminder
from app.services.wave_report import collect_report, collect_todo_report, save_report
from app.services.wave_ui import (
    action_offer,
    choice_decision,
    find_choice,
    mood_receipt,
    outcome_offer,
    reminder_receipt,
    todo_receipt,
    with_practice_start,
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
BASE = {"read_wave_actions", "read_wave_reminders", "clarify_wave", "reply_wave", *DESTINATIONS}
TARGET_OPERATIONS = {
    "complete_wave_action",
    "log_wave_mood",
    "open_wave_action",
    "update_wave_reminder",
}
WAVE_IDLE_TIMEOUT = timedelta(minutes=5)


class WaveChatArchivedError(Exception):
    """The conversation passed its inactivity cutoff and cannot accept more messages."""


class WaveTurnHandledError(ValueError):
    """This turn already ran. Its reply can be sent again without repeating the work."""

    def __init__(self, reply: WaveReply):
        super().__init__("Wave turn already handled")
        self.reply = reply


CANCEL = re.compile(
    r"^(?:please )?(?:don.t log(?: (?:it|that|anything))?|leave it unlogged|"
    r"skip logging|no need to log(?: it)?|(?:no[, ]+)?(?:i was )?just sharing)(?: please)?[.!]?$",
    re.IGNORECASE,
)
SKIP_DETAILS = re.compile(
    r"\b(?:just (?:log|save) it|skip(?: the)? details|no details|log it as is)[.!]?$",
    re.IGNORECASE,
)


def label(action):
    if isinstance(action, TodoAction):
        return action.title or action.settings.title or action.settings.exact_task
    if isinstance(action, ActivityAction):
        return action.settings.agreed_activity or action.settings.exact_task
    if isinstance(action, PracticeAction):
        return action.settings.technique or action.settings.exact_task
    return "Record mood"


class WaveAgent:
    def __init__(self, services: State, run_id: UUID, request: WaveTurn):
        self.services = services
        self.runner = services.agent_runner
        self.actions = services.action_service
        self.run_id = run_id
        self.request = request
        self.zone = ZoneInfo(request.time_zone)
        self.today = datetime.now(self.zone).date()
        self.inventory = []
        self.observations = {}
        self.report_to_summarize: ActivityAttempt | PracticeAttempt | None = None
        self.mood_to_save: MoodAction | None = None
        self.mood_to_summarize: MoodEntry | None = None
        # The choices shown with the last reply. Any new turn closes them.
        self.offer: WaveOffer | None = None
        self.picked_action: UUID | None = None

    @staticmethod
    def record_message(run: StoredRun, role: Literal["user", "assistant"], text: str) -> None:
        now = datetime.now(UTC)
        run.wave_archive_after = now + WAVE_IDLE_TIMEOUT
        if run.wave_transcript is None:
            run.wave_transcript = []
        run.wave_transcript.append(WaveTranscriptMessage(role=role, text=text, at=now))

    def finish_reply(self, run: StoredRun, reply: WaveReply) -> WaveReply:
        self.record_message(run, "assistant", reply.message)
        reply.archive_after = run.wave_archive_after
        run.wave_reply = reply
        run.snapshot.status = "waiting_for_user" if reply.waiting else "completed"
        self.runner._publish(run)
        return reply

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
                        raise WaveTurnHandledError(run.wave_reply)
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
                )
                self.trigger = None
            self.offer = run.wave_reply.offer if run.wave_reply else None
            run.wave_reply = None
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
            self.runner._publish(run)
            return run

    def decision_basis(self, choice, revise) -> DecisionBasis:
        if choice in {"continue_wave_report", "continue_wave_mood"}:
            return "resume_report"
        if revise:
            return "user_clarified"
        if choice in {"read_wave_actions", "read_wave_reminders"}:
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
            run.wave_report = None
            call.state = "succeeded"
            call.elapsed_ms = round((monotonic() - started) * 1000)
            run.event("observation", turn, outcome="wave_already_saved", based_on=call.id)
            return self.finish_reply(
                run, WaveReply(message="You’ve already logged this activity today.")
            )
        run.wave_mood = None
        run.wave_report = PendingWaveReport(
            action_id=action.id,
            action_revision=action.revision,
            kind="activity",
            day=self.today,
            activity=action.settings.agreed_activity,
        )
        message = (
            "How did your activity go? Tell me what you did and how it felt."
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
        run.wave_mood = None
        run.wave_report = report
        call.state = "succeeded"
        call.elapsed_ms = round((monotonic() - started) * 1000)
        found = "wave_reminders_found" if reply.offer else "wave_left_unlogged"
        observation = run.event("observation", turn, outcome=found, based_on=call.id)
        if report:
            run.event("verification", turn, outcome="wave_report_pending", based_on=observation.id)
        return self.finish_reply(run, reply)

    def run_turn(self, run: StoredRun):
        self.run = run
        message = self.request.message.strip()
        picked = None
        if self.request.choice and not self.request.cancel:
            picked = find_choice(self.offer, self.request.choice)
            if picked is None:
                return self.choice_closed(run)
            self.picked_action = picked.action_id
        if self.request.cancel or (
            picked is None
            and (
                CANCEL.fullmatch(message)
                or (
                    run.wave_report
                    and run.wave_report.kind == "todo"
                    and message.casefold() == "cancel"
                )
            )
        ):
            was_mood = run.wave_mood is not None
            run.wave_mood = None
            run.wave_report = None
            turn = run.snapshot.events[-1].turn if run.snapshot.events else 0
            run.event("verification", turn, outcome="wave_left_unlogged")
            reply = "Of course. I’ll leave it unlogged."
            return self.finish_reply(
                run, WaveReply(message=f"{reply} {THANKS}" if was_mood else reply)
            )
        deadline = monotonic() + 15
        allowed = set(BASE)
        if run.wave_report:
            allowed.add("continue_wave_report")
        if run.wave_mood:
            allowed.add("continue_wave_mood")
        chosen = choice_decision(self.offer, picked) if picked and self.offer else None
        if chosen and chosen.choice not in allowed:
            return self.choice_closed(run)
        try:
            if self.request.reminder:
                return self.start_reminder(run, self.request.reminder)
            if self.request.activity_action_id:
                return self.start_activity_report(run, self.request.activity_action_id)
            for _ in range(3):
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError
                skip_details = run.wave_report and SKIP_DETAILS.fullmatch(message)
                skip_mood_details = (
                    run.wave_mood
                    and run.wave_mood.asked_details
                    and SKIP_MOOD_DETAILS.fullmatch(message)
                )
                if chosen:
                    decision = chosen
                elif skip_mood_details:
                    decision = WaveDecision(choice="continue_wave_mood", skip_details=True)
                elif skip_details:
                    decision = WaveDecision(choice="continue_wave_report", skip_details=True)
                else:
                    decision = self.runner.planner.decide_wave(
                        {
                            "message": self.request.message,
                            "history": [item.model_dump() for item in self.request.history],
                            "previous_messages": self.request.previous,
                            "previous_reply": self.request.previous_reply,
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
                            "today": self.today.isoformat(),
                            "allowed": sorted(allowed),
                            "observations": self.observations,
                        },
                        timeout=remaining,
                    )
                if monotonic() >= deadline:
                    raise TimeoutError
                choice = decision.choice
                if choice not in allowed:
                    raise ValueError("Unavailable Wave operation")
                turn = run.snapshot.events[-1].turn + 1 if run.snapshot.events else 1
                parent = run.snapshot.events[-1].id if run.snapshot.events else None
                if not (chosen or skip_details or skip_mood_details):
                    revise = self.trigger and choice not in {
                        "read_wave_actions",
                        "read_wave_reminders",
                    }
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
                            message=(
                                "Thanks for telling me. There’s no active mood check-in right now. "
                                "Is there anything else you’d like to share?"
                            )
                        )
                    else:
                        reply = self.ask_match(matches)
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
                    count = (
                        len(self.inventory)
                        if choice in {"read_wave_actions", "read_wave_reminders"}
                        else None
                    )
                    run.event("observation", turn, outcome=outcome, based_on=call.id, count=count)
                    self.runner._publish(run)
                    if reply is None and self.mood_to_save:
                        turn += 1
                        reply = self.finish_mood(run, turn, self.mood_to_save)
                    if reply is None:
                        allowed.discard(choice)
                        allowed.update(
                            {
                                "show_wave_actions",
                                "complete_wave_action",
                                "log_wave_mood",
                                "open_wave_action",
                            }
                        )
                        if choice == "read_wave_reminders":
                            allowed.add("update_wave_reminder")
                        continue
                else:
                    reply = WaveReply(
                        message=decision.question
                        or (
                            "Tell me a little more?"
                            if choice == "clarify_wave"
                            else "Thanks for telling me."
                        ),
                        waiting=choice == "clarify_wave" or bool(run.wave_report or run.wave_mood),
                        can_skip=bool(run.wave_report or run.wave_mood)
                        or (choice == "clarify_wave" and len(decision.matches) > 1),
                        offer=self.clarify_offer(decision),
                    )
                if reply.waiting:
                    wait = (
                        "wave_report_pending" if run.wave_report else "wave_clarification_pending"
                    )
                    if run.wave_mood:
                        wait = (
                            outcome
                            if choice in {"log_wave_mood", "continue_wave_mood", "open_wave_action"}
                            and outcome
                            in {
                                "wave_mood_consent_pending",
                                "wave_mood_rating_pending",
                                "wave_mood_details_pending",
                            }
                            else "wave_mood_details_pending"
                            if run.wave_mood.consented
                            else "wave_mood_consent_pending"
                        )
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
                        summary = self.after_save(run, self.summarize_report, turn, report)
                        if summary:
                            reply.message += "\n\n" + summary
                    if self.mood_to_summarize and self.mood_to_summarize.values.summary_input():
                        turn += 1
                        summary = self.after_save(
                            run, self.summarize_mood, turn, self.mood_to_summarize
                        )
                        if summary:
                            reply.message += "\n\n" + summary
                    reply.message += "\n\n" + THANKS
                    run.event("verification", turn, outcome="wave_saved")
                return self.finish_reply(run, reply)
        except TimeoutError:
            reason = "limit"
        except Exception:
            reason = "unavailable"
        else:
            reason = "limit"
        # Keep the open choices, so trying the same tap again still refers to this question.
        reply = WaveReply(
            message="I couldn’t finish that. Try again.", failed=True, offer=self.offer
        )
        self.record_message(run, "assistant", reply.message)
        reply.archive_after = run.wave_archive_after
        run.wave_reply = reply
        self.runner._stop(run, reason)
        return reply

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
        return self.offer_actions([self.inventory[index] for index in indices])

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
                    "repeat": repeat,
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
                    {"status": item.status, "date": self.attempt_day(item).isoformat()}
                    for item in attempts[:3]
                ]
            item = {
                "index": index,
                "label": label(action),
                "kind": KINDS[action.type],
                "recent": recent,
            }
            if isinstance(action, TodoAction):
                item.update(todo)
            if isinstance(action, MoodAction):
                item["input_kind"] = action.settings.configuration.input_kind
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
        if choice in {"read_wave_actions", "read_wave_reminders"}:
            reminders = choice == "read_wave_reminders"
            self.read(reminders)
            return None, "wave_reminders_found" if reminders else "wave_actions_found"
        if choice in DESTINATIONS:
            destination, message = DESTINATIONS[choice]
            return WaveReply(message=message, destination=destination), "wave_opened"
        if choice == "show_wave_actions":
            return self.overview(), "wave_actions_found"
        if choice == "continue_wave_mood" and self.run.wave_mood:
            action = self.actions.load_mood_action(self.run.wave_mood.action_id)
            return self.log_mood(action, decision)
        if choice == "continue_wave_report" and self.run.wave_report:
            if self.run.wave_report.kind == "todo":
                return self.todo_report(self.run.wave_report.action_id, decision)
            action = self.actions.load_action(self.run.wave_report.action_id)
            return self.report(action, decision)

        if target is None:
            raise ValueError("Action required")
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
                message=(
                    "Thanks for telling me. Is that in your plan, or did you just want to share?"
                ),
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

    def overview(self):
        items = self.observations["actions"]

        def done_today(item):
            if item["kind"] == "To-do":
                return item["completed_today"]
            return any(
                entry["status"] == "confirmed" and entry["date"] == self.today.isoformat()
                for entry in item["recent"]
            )

        pending = [
            item["label"]
            for item in items
            if item["kind"] == "To-do" and item["available_today"] and not item["completed"]
        ]
        pending.extend(
            item["label"] for item in items if item["kind"] != "To-do" and not done_today(item)
        )
        done = [item["label"] for item in items if done_today(item)]
        text = "Still open: " + ", ".join(pending[:5]) + "." if pending else "Nothing pending."
        if done:
            text += " Done today: " + ", ".join(done[:5]) + "."
        return WaveReply(message=text)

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
        day = pending.day if pending else explicit_day or today
        if day > today or (pending and explicit_day is not None and explicit_day != pending.day):
            self.run.wave_report = None
            return WaveReply(
                message="Which date did this actually happen? I can log today or an earlier date.",
                waiting=True,
                can_skip=True,
            ), "wave_clarification_pending"
        repeat = action.schedule and action.schedule.repeat
        occurrence = day if repeat else None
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
                self.run.wave_report = None
                return WaveReply(
                    message="That date isn’t on the schedule. Which date did you mean?",
                    waiting=True,
                    can_skip=True,
                ), "wave_clarification_pending"

        if pending is None:
            latest = self.actions.latest_todo_outcome(observed, occurrence) if observed else None
            self.run.wave_mood = None
            pending = PendingWaveReport(
                action_id=action.id,
                action_revision=action.revision,
                kind="todo",
                day=day,
                expected_outcome_id=latest.id if latest else None,
            )
        if decision.skip_details and not (
            pending.asked_details or SKIP_DETAILS.fullmatch(self.request.message.strip())
        ):
            decision = decision.model_copy(update={"skip_details": False})
        pending, question = collect_todo_report(pending, decision, self.request.message)
        self.run.wave_report = pending
        if question:
            return question, "wave_report_pending"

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
        if pending is None:
            self.run.wave_mood = None
            if decision.skip_details and not SKIP_DETAILS.search(self.request.message.strip()):
                decision = decision.model_copy(update={"skip_details": False})
            if decision.day_offset == 1:
                return WaveReply(
                    message="Did you already do that, or are you planning it for tomorrow?",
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
        pending, question = collect_report(action, pending, decision)
        self.run.wave_report = pending
        if question:
            if (
                isinstance(action, PracticeAction)
                and decision.choice == "open_wave_action"
                and question.offer
                and not pending.outcome
            ):
                question.offer = with_practice_start(question.offer, action.id)
            return question, "wave_report_pending"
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
    ) -> str | None:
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
        return summary

    def mood_day(self, action):
        zone = ZoneInfo(action.settings.preferred_time_zone or self.request.time_zone)
        return datetime.now(zone).date()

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
        if pending is None:
            if decision.day_offset not in (None, 0):
                return WaveReply(
                    message="Are you talking about today’s mood?", waiting=True, can_skip=True
                ), "wave_clarification_pending"
            if (action.settings.start_date and day < action.settings.start_date) or (
                action.settings.end_date and day > action.settings.end_date
            ):
                return WaveReply(
                    message=("That mood plan isn’t open today. Anything else you’d like to share?")
                ), "wave_left_unlogged"
            if any(
                entry.status == "confirmed"
                for entry in self.actions.list_entries(action.id, day, day)
            ):
                return WaveReply(
                    message="Today’s mood is already logged. Anything else you’d like to share?"
                ), "wave_already_saved"
            self.run.wave_report = None
        draft = pending or PendingWaveMood(
            action_id=action.id,
            action_revision=action.revision,
            day=day,
        )
        self.run.wave_mood, reply, outcome = collect_mood(
            action,
            draft,
            decision,
            self.request.message.strip(),
            first=pending is None,
        )
        if reply is None:
            self.mood_to_save = action
            outcome = "wave_mood_ready"
        return reply, outcome

    def finish_mood(self, run: StoredRun, turn: int, action: MoodAction) -> WaveReply:
        pending = run.wave_mood
        assert pending is not None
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
    def after_save(run: StoredRun, summarize, turn: int, entry) -> str | None:
        """The entry is already saved, so a failed summary must never read as a failed save."""
        try:
            return summarize(run, turn, entry)
        except Exception:
            call = run.snapshot.events[-1]
            if call.state == "running":
                call.state = "failed"
            return None

    def summarize_mood(self, run: StoredRun, turn: int, entry: MoodEntry) -> str | None:
        call = run.event(
            "tool_call",
            turn,
            choice="summarize_entry",
            state="running",
            based_on=run.snapshot.events[-1].id,
        )
        self.runner._publish(run)
        started = monotonic()
        text = None
        try:
            saved = self.services.mood_preparation_service.summarize(
                entry.action_id,
                entry.id,
                entry.revision,
                retry=False,
            )
            if saved.ai_summary and saved.ai_summary.status == "ready":
                text = saved.ai_summary.text
        except ActionError:
            pass
        call.state = "succeeded"
        call.elapsed_ms = round((monotonic() - started) * 1000)
        run.event(
            "observation",
            turn,
            based_on=call.id,
            outcome="summary_ready" if text else "entry_saved",
        )
        return text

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
                else datetime.now(ZoneInfo(zone)).date() + timedelta(days=decision.day_offset)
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
