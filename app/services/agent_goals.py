"""Inline competition runs. Generation and confirmation stay in their owning services."""

from collections.abc import Callable
from datetime import timedelta
from time import monotonic
from uuid import NAMESPACE_URL, UUID, uuid5

from app.schemas.actions import MoodEntry
from app.schemas.agent import AgentSnapshot, BriefTarget, CheckInTarget, Choice, Outcome
from app.services.agent_runner import AgentRunner, StoredRun

type Target = CheckInTarget | BriefTarget
type Read = Callable[[], tuple[Outcome, int]]

FOCUS = {
    "open_today": "Focus the rating question on the whole day without assuming a change.",
    "open_with_history": "Use a recent confirmed observation if it helps frame today's check-in. "
    "Respect all source, date and required-brief rules above.",
    "brief_experiences": "Focus on individual experiences. Do not infer a mood trend.",
    "brief_topics": "Give confirmed patient-selected session notes priority in carry_forward. "
    "Do not infer a trend from sparse data.",
    "brief_patterns": "Compare only supported observations on the same scale. "
    "Do not infer a cause or assume a trend.",
}


def check_in_target(runner: AgentRunner, action_id: UUID, entry_id: UUID) -> CheckInTarget:
    action = runner.tools.actions.load_mood_action(action_id)
    runner.tools.require_sample(action.recording_id)
    runner.tools.actions.load_entry(action_id, entry_id)
    return CheckInTarget(recording_id=action.recording_id, action_id=action_id, entry_id=entry_id)


class GoalTrace:
    """One request owns one pass. A newer pass supersedes unfinished work on the same entry."""

    def __init__(self, runner: AgentRunner, target: Target):
        runner.tools.require_sample(target.recording_id)
        self.runner = runner
        self.target = target
        self.id = uuid5(NAMESPACE_URL, f"moodi:{target.model_dump_json()}")
        self.run: StoredRun | None = None
        self.started = 0.0

    def snapshot(self, brief_id: str | None = None) -> AgentSnapshot | None:
        try:
            with self.runner.lock:
                run = self.runner._read(self.id)
                if brief_id is not None and run.brief_id != brief_id:
                    return None
                return run.snapshot
        except FileNotFoundError:
            return None

    def begin(self, *, received: Outcome | None = None) -> bool:
        try:
            with self.runner.lock:
                old = self.snapshot()
                if old and old.status == "completed" and self.target.goal == "record_mood":
                    return False
                snap = AgentSnapshot(run_id=self.id, goal=self.target.goal)
                if old:
                    snap.revision = old.revision
                    if self.target.goal == "record_mood":
                        snap.events = old.events
                        for event in snap.events:
                            if event.state == "running":
                                event.state = "abandoned"
                self.run = StoredRun(owner=self.runner.owner, target=self.target, snapshot=snap)
                if received:
                    self.run.event(
                        "input",
                        self.turn,
                        outcome=received,
                        based_on=snap.events[-1].id if snap.events else None,
                    )
                self.runner._publish(self.run)
            return True
        except Exception:
            self.run = None
            return False

    def publish(self):
        if not self.run:
            return
        try:
            with self.runner.lock:
                current = self.snapshot()
                if current and current.revision == self.run.snapshot.revision:
                    self.runner._publish(self.run)
                    return
        except Exception:
            pass
        # The inspector must never change an app response or overwrite a newer request.
        self.run = None

    def stop(self, reason: Outcome = "unavailable"):
        if self.run:
            for event in self.run.snapshot.events:
                if event.state == "running":
                    event.state = "failed"
            self.run.snapshot.status = "stopped"
            self.run.event("stop", self.turn, outcome=reason, state="failed")
            self.publish()
            self.run = None

    @property
    def turn(self):
        events = self.run.snapshot.events if self.run else []
        return events[-1].turn if events else 0

    def call(self, choice: Choice, *, replan_from=None, system=False):
        if not self.run:
            return
        turn = self.turn + 1
        events = self.run.snapshot.events
        parent = events[-1].id if events else None
        if replan_from:
            parent = next(
                e.id for e in reversed(events) if e.kind == "tool_call" and e.choice == replan_from
            )
            parent = next(e.id for e in events if e.kind == "observation" and e.based_on == parent)
        if not system:
            parent = self.run.event(
                "replan" if replan_from else "decision",
                turn,
                choice=choice,
                based_on=parent,
                previous=replan_from,
            ).id
        tool = None
        if choice in {"ask_question", "suggest_note", "end_reflection"}:
            tool = "finish_reflection"
        elif choice in {"open_today", "open_with_history"}:
            tool = "prepare_check_in"
        elif choice.startswith("brief_"):
            tool = "generate_brief"
        self.run.event(
            "tool_call", turn, choice=choice, tool=tool, state="running", based_on=parent
        )
        self.publish()
        self.started = monotonic()

    def observe(self, result: Outcome, count: int | None = None, *, wait: Outcome | None = None):
        if not self.run:
            return
        call = self.run.snapshot.events[-1]
        call.elapsed_ms = round((monotonic() - self.started) * 1000)
        call.state = "succeeded"
        event = self.run.event(
            "observation", self.turn, outcome=result, based_on=call.id, count=count
        )
        if wait:
            self.run.event("verification", self.turn, outcome=wait, based_on=event.id)
            self.run.snapshot.status = "waiting_for_user"
        elif result == "brief_ready":
            self.run.snapshot.status = "completed"
        self.publish()

    def confirmed(self, entry: MoodEntry):
        if entry.status == "confirmed" and self.begin():
            self.run.snapshot.status = "completed"
            self.run.event(
                "verification",
                self.turn,
                based_on=self.run.snapshot.events[-1].id if self.turn else None,
                outcome="note_saved" if entry.values.session_note else "entry_saved",
            )
            self.publish()

    def plan(self, reads: dict[Choice, Read], options: Callable, hints: dict) -> str:
        """Choose evidence, feed its result back, then execute the selected generation strategy."""
        if not self.begin():
            return ""
        results = {}
        deadline = monotonic() + 12
        try:
            for _ in range(len(reads) + 1):
                allowed = options(results)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError
                decision = self.runner.planner.decide(
                    {
                        "goal": self.target.goal,
                        "observations": results,
                        "allowed": sorted(allowed),
                        **hints,
                    },
                    timeout=remaining,
                )
                if monotonic() >= deadline:
                    raise TimeoutError
                choice = decision.choice
                if choice not in allowed or choice in results:
                    raise ValueError("Invalid choice")
                if choice in reads:
                    self.call(choice)
                    result, count = reads[choice]()
                    self.observe(result, count)
                    results[choice] = {"result": result, "count": count}
                else:
                    sparse = results.get("assess_patterns", {}).get("result") in {
                        "no_ratings",
                        "limited_ratings",
                    }
                    self.call(choice, replan_from="assess_patterns" if sparse else None)
                    return "\n" + FOCUS[choice]
        except TimeoutError:
            self.stop("limit")
        except Exception:
            self.stop()
        return ""

    def opening(self, entry: MoodEntry) -> str:
        actions = self.runner.tools.actions
        day = entry.values.relevant_date

        def history():
            entries = actions.list_entries(entry.action_id, day - timedelta(days=14), day)
            count = sum(
                e.status == "confirmed"
                and e.id != entry.id
                and e.values.entry_time <= entry.values.entry_time
                for e in entries
            )
            return ("history_found" if count else "no_history", count)

        def agreement():
            action = actions.load_mood_action(entry.action_id)
            return "agreement_found", len(action.settings.what_to_record)

        def allowed(results):
            choices = {"read_check_ins", "read_agreement"} - results.keys()
            if "read_check_ins" in results:
                choices.add("open_today")
                if results["read_check_ins"]["count"]:
                    choices.add("open_with_history")
            return choices

        return self.plan({"read_check_ins": history, "read_agreement": agreement}, allowed, {})

    def brief(self, evidence: list[dict], brief_id: str) -> str:
        def coverage():
            # Demo policy for offering a comparison, never proof of a clinical trend.
            # Each aggregate uses distinct days on a single rating scale.
            days = max(
                (i["days_with_ratings"] for i in evidence if i["kind"] == "calculated_mood"),
                default=0,
            )
            return (
                "comparable_ratings" if days >= 3 else "limited_ratings" if days else "no_ratings",
                days,
            )

        def progress():
            count = sum(i["kind"] in {"activity", "practice"} for i in evidence)
            return ("progress_found" if count else "no_progress", count)

        def topics():
            count = sum(bool(i.get("session_note")) for i in evidence if i["kind"] == "check_in")
            return ("topics_found" if count else "no_topics", count)

        def allowed(results):
            choices = {"assess_patterns", "read_progress", "find_topics"} - results.keys()
            if "assess_patterns" in results:
                choices.add("brief_experiences")
                if results["assess_patterns"]["result"] == "comparable_ratings":
                    choices.add("brief_patterns")
                if results.get("find_topics", {}).get("count"):
                    choices.add("brief_topics")
            return choices

        focus = self.plan(
            {"assess_patterns": coverage, "read_progress": progress, "find_topics": topics},
            allowed,
            {
                "has_activities": any(i["kind"] in {"activity", "practice"} for i in evidence),
                "has_saved_notes": any(i.get("session_note") for i in evidence),
            },
        )
        if self.run:
            self.run.brief_id = brief_id
        return focus
