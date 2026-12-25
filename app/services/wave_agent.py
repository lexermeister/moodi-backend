"""Route Wave requests through the same workspace services as the guided screens."""

import re
from datetime import datetime, timedelta
from time import monotonic
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from starlette.datastructures import State

from app.schemas.actions import (
    ActivityAction,
    ConfirmMoodEntryRequest,
    MoodAction,
    PracticeAction,
    TodoAction,
)
from app.schemas.activity_attempts import (
    ActivityAttemptData,
    ActivitySelection,
    SaveActivityAttemptRequest,
)
from app.schemas.agent import AgentSnapshot, Outcome, WaveTarget
from app.schemas.practice_attempts import PracticeAttemptData, SavePracticeAttemptRequest
from app.schemas.reminders import (
    RecurringReminderRule,
    RecurringReminderUpdate,
    TodoReminderRule,
    TodoReminderUpdate,
)
from app.schemas.wave import WaveDecision, WaveReply, WaveTurn
from app.services.agent_runner import StoredRun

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
BASE = {"read_wave_actions", "read_wave_reminders", "clarify_wave", *DESTINATIONS}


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

    def reserve(self):
        with self.runner.lock:
            if self.runner._path(self.run_id).exists():
                run = self.runner._read(self.run_id)
                if (
                    not isinstance(run.target, WaveTarget)
                    or run.snapshot.status != "waiting_for_user"
                ):
                    raise ValueError("Wave turn already handled")
                run.snapshot.status = "running"
                self.trigger = run.snapshot.events[-1].id
                run.event("input", run.snapshot.events[-1].turn, outcome="reply_received")
            else:
                if self.request.previous:
                    raise ValueError("Wave turn no longer exists")
                run = StoredRun(
                    owner=self.runner.owner,
                    target=WaveTarget(),
                    snapshot=AgentSnapshot(run_id=self.run_id, goal="wave"),
                )
                self.trigger = None
            self.runner._publish(run)
            return run

    def run_turn(self, run: StoredRun):
        deadline = monotonic() + 15
        allowed = set(BASE)
        try:
            for _ in range(3):
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError
                decision = self.runner.planner.decide_wave(
                    {
                        "message": self.request.message,
                        "previous_messages": self.request.previous,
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
                revise = self.trigger and choice not in {"read_wave_actions", "read_wave_reminders"}
                event = run.event(
                    "replan" if revise else "decision",
                    turn,
                    choice=choice,
                    based_on=self.trigger
                    if revise
                    else (run.snapshot.events[-1].id if run.snapshot.events else None),
                )
                if revise:
                    self.trigger = None
                matches = (
                    self.matches(decision.matches, choice)
                    if choice
                    in {
                        "complete_wave_action",
                        "log_wave_mood",
                        "open_wave_action",
                        "update_wave_reminder",
                    }
                    else None
                )
                if matches is not None and len(matches) != 1:
                    reply = self.ask_match(matches)
                    run.event(
                        "observation",
                        turn,
                        outcome="wave_clarification_pending" if reply.waiting else "wave_no_match",
                        based_on=event.id,
                    )
                elif choice != "clarify_wave":
                    call = run.event(
                        "tool_call", turn, choice=choice, state="running", based_on=event.id
                    )
                    self.runner._publish(run)
                    started = monotonic()
                    reply, outcome = self.execute(decision, matches[0] if matches else None)
                    call.state = "succeeded"
                    call.elapsed_ms = round((monotonic() - started) * 1000)
                    run.event("observation", turn, outcome=outcome, based_on=call.id)
                    self.runner._publish(run)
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
                        message=decision.question or "What would you like me to update?",
                        waiting=True,
                    )
                run.snapshot.status = "waiting_for_user" if reply.waiting else "completed"
                if reply.waiting:
                    run.event("verification", turn, outcome="wave_clarification_pending")
                elif reply.changed:
                    run.event("verification", turn, outcome="wave_saved")
                self.runner._publish(run)
                return reply
        except TimeoutError:
            self.runner._stop(run, "limit")
        except Exception:
            self.runner._stop(run, "unavailable")
        return WaveReply(message="I couldn’t finish that. Try again.")

    def read(self, reminders=False):
        self.inventory = [
            action for action in self.actions.list_actions() if action.state == "active"
        ]
        items = []
        for index, action in enumerate(self.inventory):
            recent = []
            if isinstance(action, TodoAction):
                if action.completed_at:
                    recent = [
                        {
                            "status": "confirmed",
                            "date": action.completed_at.astimezone(self.zone).date().isoformat(),
                        }
                    ]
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

        if target is None:
            raise ValueError("Action required")
        action = self.actions.load_action(target.id)
        if action.state != "active":
            return WaveReply(message="That action is no longer active."), "wave_already_saved"
        if choice == "update_wave_reminder":
            return self.update_reminder(action, decision)
        if choice == "log_wave_mood" and isinstance(action, MoodAction):
            return self.log_mood(action, decision)
        if choice == "complete_wave_action":
            return self.complete(action, decision)
        return self.open_action(action)

    def ask_match(self, candidates):
        if not self.inventory:
            return WaveReply(message="I couldn’t find an existing action to update.")
        names = " or ".join(f"{label(action)} ({KINDS[action.type]})" for action in candidates[:4])
        question = (
            f"Which one did you mean: {names}?" if candidates else "Which action did you mean?"
        )
        return WaveReply(message=question, waiting=True)

    def matches(self, indices, choice):
        if any(index < 0 or index >= len(self.inventory) for index in indices):
            raise ValueError("Invalid Wave match")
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
        if explicit == [KINDS[chosen.type]]:
            return matched
        # Independently catch identical names across action families, even if the model omits one.
        name = re.sub(r"[^\w]+", " ", label(chosen).casefold()).strip()
        return [
            action
            for action in self.inventory
            if re.sub(r"[^\w]+", " ", label(action).casefold()).strip() == name
        ]

    def overview(self):
        items = self.observations["actions"]
        pending = [
            item["label"]
            for item in items
            if not any(
                attempt["status"] == "confirmed"
                and (item["kind"] == "To-do" or attempt["date"] == self.today.isoformat())
                for attempt in item["recent"]
            )
        ]
        done = [
            item["label"]
            for item in items
            if any(
                attempt["status"] == "confirmed" and attempt["date"] == self.today.isoformat()
                for attempt in item["recent"]
            )
        ]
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

    def complete(self, action, decision):
        if decision.outcome is None or decision.day_offset == 1:
            return self.open_action(action)
        if isinstance(action, TodoAction):
            if decision.outcome != "completed" or decision.day_offset == -1:
                return self.open_action(action)
            if action.completed_at:
                return WaveReply(
                    message=f"{label(action)} is already complete."
                ), "wave_already_saved"
            self.actions.complete_todo(action.id)
        elif isinstance(action, (ActivityAction, PracticeAction)):
            day = self.today + timedelta(days=decision.day_offset or 0)
            service = self.attempt_service(action)
            selection = None
            if isinstance(action, ActivityAction):
                name = action.settings.agreed_activity or decision.activity
                if not name:
                    return self.open_action(action)
                selection = ActivitySelection(
                    origin="agreed" if action.settings.agreed_activity else "own_idea",
                    label=name,
                    source_ids=action.source_ids if action.settings.agreed_activity else [],
                )
            with service._lock:
                attempts = [
                    item
                    for item in service.list_attempts(action.id)
                    if self.attempt_day(item) == day
                ]
                if selection:
                    attempts = [
                        item
                        for item in attempts
                        if item.selection.label.casefold() == selection.label.casefold()
                    ]
                if any(item.status == "confirmed" for item in attempts):
                    name = selection.label if selection else label(action)
                    return WaveReply(
                        message=f"{name} is already logged for that day."
                    ), "wave_already_saved"
                if len(attempts) > 1:
                    return self.open_action(action)
                draft = attempts[0] if attempts else None
                fields = ActivityAttemptData if selection else PracticeAttemptData
                values = draft.model_dump(include=set(fields.model_fields)) if draft else {}
                if selection and not draft:
                    values["selection"] = selection
                values.update(status="confirmed", outcome=decision.outcome, relevant_date=day)
                model = SaveActivityAttemptRequest if selection else SavePracticeAttemptRequest
                service.save_attempt(
                    action.id,
                    draft.id if draft else uuid4(),
                    model(
                        **values,
                        action_revision=action.revision,
                        expected_revision=draft.revision if draft else 0,
                    ),
                )
            if selection:
                return WaveReply(message=f"Logged {selection.label}.", changed=True), "wave_saved"
        else:
            return self.open_action(action)
        message = (
            f"Marked {label(action)} complete."
            if isinstance(action, TodoAction)
            else f"Logged {label(action)}."
        )
        return WaveReply(message=message, changed=True), "wave_saved"

    def mood_day(self, action):
        zone = ZoneInfo(action.settings.preferred_time_zone or self.request.time_zone)
        return datetime.now(zone).date()

    def log_mood(self, action, decision):
        config = action.settings.configuration
        if decision.day_offset not in (None, 0):
            return self.open_action(action)
        if config.scale and decision.mood_value is not None:
            changes = {"mood_value": decision.mood_value, "scale_id": config.scale.id}
        elif config.input_kind == "label" and decision.mood_label:
            changes = {"mood_label": decision.mood_label}
        else:
            return self.open_action(action)
        entry = self.actions.open_daily(action.id, self.request.time_zone)
        if entry.status == "confirmed":
            return WaveReply(message="You’ve already logged today’s mood."), "wave_already_saved"
        if (
            entry.values.mood_value is not None
            or entry.values.mood_label is not None
            or entry.values.current_step != "mood"
        ):
            return self.open_action(action)
        self.actions.confirm_entry(
            action.id,
            entry.id,
            ConfirmMoodEntryRequest(
                values=entry.values.model_copy(update=changes),
                expected_revision=entry.revision,
                idempotency_key=str(self.run_id),
            ),
        )
        return WaveReply(message="Logged today’s mood.", changed=True), "wave_saved"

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
            self.services.todo_reminder_service.update(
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
            self.services.recurring_reminder_service.update(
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
        return WaveReply(
            message=f"Updated the reminder for {label(action)}.", changed=True
        ), "wave_saved"
