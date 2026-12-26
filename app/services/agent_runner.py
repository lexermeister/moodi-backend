from datetime import datetime
from pathlib import Path
from threading import RLock
from time import monotonic
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pydantic import BaseModel

from app.core.logging import get_logger
from app.schemas.agent import (
    AgentEvent,
    AgentSnapshot,
    BriefTarget,
    CheckInTarget,
    Choice,
    Outcome,
    ReviewTarget,
    WaveTarget,
)
from app.schemas.wave import (
    PendingWaveMood,
    PendingWaveNote,
    PendingWaveReport,
    WaveRecall,
    WaveReply,
    WaveTranscriptMessage,
)
from app.services.actions import ActionService
from app.services.agent_tools import ReviewState, ReviewTools, Schedule, StaleDraft
from app.services.transcription import OpenAIReviewPlanner

logger = get_logger("services.agent")
TOOLS = {"resolve_actions", "read_schedule", "read_review_state"}
HANDOFF = {
    "needs_setup": "review_setup",
    "already_active": "review_reuse",
    "conflict": "review_conflict",
    "mixed": "review_remaining",
}


class StoredRun(BaseModel):
    owner: UUID
    target: ReviewTarget | CheckInTarget | BriefTarget | WaveTarget
    snapshot: AgentSnapshot
    expected_schedule: Schedule | None = None
    brief_id: str | None = None
    wave_report: PendingWaveReport | None = None
    wave_mood: PendingWaveMood | None = None
    wave_sequence: int | None = None
    # Private conversation state. Inspector responses return only the snapshot.
    wave_transcript: list[WaveTranscriptMessage] | None = None
    # What the person typed, without button labels. A draft may only quote these.
    wave_said: list[str] = []
    wave_note: PendingWaveNote | None = None
    # The open question. A failed turn keeps it, because it was never answered.
    wave_question: str = ""
    # What was not saved yet when something else came up, oldest first. It comes back by itself, and
    # it needs its own yes like any other draft.
    wave_waiting: list[PendingWaveMood | PendingWaveReport | PendingWaveNote] = []
    # They would rather just talk, so no note or check-in is offered again unless they ask.
    wave_note_declined: bool = False
    # The report they last chose not to log. Only telling it again or asking for it brings it back,
    # as a draft that needs its own yes.
    wave_refused: PendingWaveReport | None = None
    # What a short follow-up such as “what else?” refers to. The next turn uses it or drops it.
    wave_recall: WaveRecall | None = None
    # Messages answered from saved records. An app may still send its copy of those answers.
    wave_recalled: list[str] = []
    wave_archive_after: datetime | None = None
    # The reply to wave_sequence, so a turn whose response was lost can be answered again.
    wave_reply: WaveReply | None = None

    def event(self, kind, turn: int, **kwargs) -> AgentEvent:
        events = self.snapshot.events
        event = AgentEvent(id=len(events) + 1, turn=turn, kind=kind, **kwargs)
        events.append(event)
        return event


class AgentRunner:
    """One runner per guest workspace. Never hold the store lock during a provider call."""

    def __init__(self, directory: Path, tools: ReviewTools, planner: OpenAIReviewPlanner):
        self.directory = directory / "agent-runs"
        self.tools = tools
        self.planner = planner
        self.owner = uuid4()
        self.lock = RLock()

    def _path(self, run_id: UUID):
        return self.directory / f"{run_id}.json"

    def _publish(self, run: StoredRun) -> None:
        with self.lock:
            run.snapshot.revision += 1
            ActionService._atomic_write(
                self._path(run.snapshot.run_id), run.model_dump(mode="json")
            )

    def _stop(self, run: StoredRun, outcome: Outcome):
        for event in run.snapshot.events:
            if event.state == "running":
                event.state = "failed"
        run.snapshot.status = "stopped"
        run.event(
            "stop",
            run.snapshot.events[-1].turn if run.snapshot.events else 0,
            outcome=outcome,
            state="failed",
        )
        self._publish(run)

    def _read(self, run_id: UUID) -> StoredRun:
        run = StoredRun.model_validate_json(self._path(run_id).read_bytes())
        if not isinstance(run.target, WaveTarget):
            self.tools.require_sample(run.target.recording_id)
        if run.snapshot.status == "running" and run.owner != self.owner:
            self._stop(run, "interrupted")
        return run

    def start(self, target: ReviewTarget) -> tuple[AgentSnapshot, bool]:
        self.tools.candidates(target)
        run_id = uuid5(NAMESPACE_URL, f"moodi:review:{target.model_dump_json()}")
        with self.lock:
            revision = 0
            if self._path(run_id).exists():
                snap = self._read(run_id).snapshot
                if snap.status != "stopped" or snap.events[-1].outcome != "interrupted":
                    return snap, False
                revision = snap.revision
            run = StoredRun(
                owner=self.owner,
                target=target,
                snapshot=AgentSnapshot(run_id=run_id, revision=revision),
            )
            self._publish(run)
            return run.snapshot, True

    def get(self, run_id: UUID, *, recheck: bool = False) -> AgentSnapshot:
        with self.lock:
            run = self._read(run_id)
            snap = run.snapshot
            if (
                recheck
                and isinstance(run.target, ReviewTarget)
                and snap.status == "waiting_for_user"
            ):
                try:
                    state = self.tools.state(run.target)
                except StaleDraft:
                    self._stop(run, "superseded")
                    return snap
                if state.complete or snap.events[-1].outcome != state.outcome():
                    self._verify(run, state, snap.events[-1].turn)
            return snap

    def _verify(self, run: StoredRun, state: ReviewState, turn: int):
        if (
            state.complete
            and run.expected_schedule
            and "linked_existing" in state.dispositions
            and run.expected_schedule not in state.linked
        ):
            self._stop(run, "superseded")
            return
        run.snapshot.status = "completed" if state.complete else "waiting_for_user"
        run.event("verification", turn, outcome=state.outcome())
        self._publish(run)

    def execute(self, run_id: UUID):
        with self.lock:
            run = self._read(run_id)
        if not isinstance(run.target, ReviewTarget) or run.snapshot.status != "running":
            return
        try:
            self._plan(run)
        except StaleDraft:
            self._stop(run, "superseded")
        except TimeoutError:
            self._stop(run, "limit")
        except Exception:
            # Never expose prompts, review data or provider errors to logs or the inspector.
            logger.warning("event=agent_run_failed recording_id=%s", run.target.recording_id)
            self._stop(run, "unavailable")

    def _plan(self, run: StoredRun):
        target = run.target
        deadline = monotonic() + 20
        state = self.tools.state(target)
        observations: dict[Choice, Outcome] = {}
        match = None
        last = None
        previous = None
        changed = False
        calls = 0
        for turn in range(1, 5):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            allowed = _choices(state, observations, changed)
            if calls >= 3:
                allowed -= TOOLS
                if changed:
                    # The final read raced with a save. Give the planner the verified
                    # disposition and reserve the last decision for a safe handoff.
                    allowed = {"finish"} if state.complete else {"review_remaining"}
            if not allowed:
                break
            decision = self.planner.decide(
                {
                    "goal": "review_session",
                    "previous_choice": previous,
                    "summary_reviewed": state.reviewed,
                    "review_status": state.outcome(),
                    "pending_actions": state.dispositions.count(None),
                    "review_changed": changed,
                    "observations": observations,
                    "allowed": sorted(allowed),
                },
                timeout=remaining,
            )
            if monotonic() >= deadline:
                raise TimeoutError
            choice = decision.choice
            if choice not in allowed:
                raise ValueError("Invalid planner choice")
            replanned = changed and previous != choice
            event = run.event(
                "replan" if replanned else "decision",
                turn,
                choice=choice,
                previous=previous if replanned else None,
                based_on=last,
            )
            previous = choice
            current = self.tools.state(target)
            if current.dispositions != state.dispositions and choice != "read_review_state":
                # The patient acted during inference. Don't dispatch a stale call.
                result = "review_changed"
                parent = event.id
            elif choice not in TOOLS:
                if (
                    match
                    and choice == "review_reuse"
                    and (self.tools.schedule(match) == "review_changed")
                ):
                    result = "review_changed"
                    parent = event.id
                else:
                    if match and choice == "review_reuse":
                        run.expected_schedule = Schedule.of(match)
                    self._verify(run, current, turn)
                    return
            else:
                calls += 1
                call = run.event(
                    "tool_call", turn, choice=choice, based_on=event.id, state="running"
                )
                self._publish(run)
                started = monotonic()
                if choice == "resolve_actions":
                    result, match = self.tools.resolve(target)
                elif choice == "read_schedule" and match:
                    result = self.tools.schedule(match)
                elif choice == "read_review_state":
                    result = current.outcome()
                else:
                    raise ValueError("Missing match")
                latest = self.tools.state(target)
                if latest.dispositions != current.dispositions:
                    result = "review_changed"
                elif choice == "read_review_state":
                    result = latest.outcome()
                current = latest
                call.elapsed_ms = round((monotonic() - started) * 1000)
                call.state = "succeeded"
                parent = call.id
            last = run.event("observation", turn, based_on=parent, outcome=result).id
            self._publish(run)
            state = current
            changed = result == "review_changed"
            if changed:
                observations.clear()
                match = None
            else:
                observations[choice] = result
            if monotonic() >= deadline:
                raise TimeoutError
            if turn == 4:
                # No more tools can be called. Re-read the saved review before closing the pass.
                self._verify(run, self.tools.state(target), turn)
                return
        self._stop(run, "limit")


def _choices(state: ReviewState, observations: dict, changed: bool) -> set[str]:
    if changed:
        return {"read_review_state"}
    choices = set() if "read_review_state" in observations else {"read_review_state"}
    if state.complete:
        return choices or {"finish"}
    if None not in state.dispositions:
        return choices | {"review_remaining"}
    resolution = observations.get("resolve_actions")
    if not resolution:
        return choices | {"resolve_actions"}
    if resolution == "already_active" and "read_schedule" not in observations:
        return choices | {"read_schedule"}
    return choices | {HANDOFF[resolution]}
