"""A fictional session with one approved activity, practice and to-do. No live provider is used."""

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.schemas.reminder_context import ReminderContextCheck, ReminderContextReply
from app.schemas.session_insights import (
    ActivityMention,
    EnjoyableActivityCandidate,
    InsightBullet,
    InsightFact,
    InsightSection,
    PracticeCandidate,
    SessionInsightsResult,
    TodoCandidate,
    TodoWordingResult,
)
from tests.test_session_insights import FakeOpenAIClient, upload_recording

WALK = "I'll take a 10-minute walk after work to make space for myself."
BREATHING = "I'll do box breathing before meetings so I can settle."
EMAIL = "I'll email my manager about my hours because I want calmer evenings."
PRIVATE = "My sister Ana said something that upset me."
WALK_AGREEMENT = "Take a 10-minute walk after work to give yourself a pause."
TOPIC = "How the evening walks went."
FOCUS = "Work has been taking over your evenings."

SENTENCES = {
    "10-minute walk": "You wanted a little space that's just for you. This walk could be it.",
    "Box breathing": "This is your moment to settle. Ready to breathe?",
    "Email manager": "Calmer evenings sounded good to you. This email could be a step toward them.",
    None: "The evening walks were on your mind. Worth talking through how they went.",
}
REASONS = {
    "10-minute walk": "to make space for myself",
    "Box breathing": "so I can settle",
    "Email manager": "because I want calmer evenings",
    None: "How the evening walks went",
}
REPLIES = {
    name: ReminderContextReply(reason=REASONS[name], text=text) for name, text in SENTENCES.items()
}
APPROVED = ReminderContextCheck(same_meaning=True, nothing_added=True, names_nobody=True, kind=True)


def step_name(payload: dict[str, Any]) -> str | None:
    return next((name for name in REPLIES if name and name in payload.get("step", "")), None)


class ReminderContextClient(FakeOpenAIClient):
    """`replies` and `verdicts` are consumed first, then every line is written and approved.

    An exception is raised and a callable runs mid-request.
    """

    def __init__(self, *, excerpts: dict[str, str] | None = None) -> None:
        super().__init__()
        self.excerpts = {"C1": WALK, "C2": BREATHING, "C3": EMAIL} | (excerpts or {})
        self.requests: list[dict[str, Any]] = []
        self.replies: list[Any] = []
        self.checks: list[dict[str, Any]] = []
        self.verdicts: list[Any] = []
        parse = self.responses.parse
        self.transcriptions.create = lambda **_: SimpleNamespace(
            text="A fictional session.",
            segments=[
                SimpleNamespace(speaker="a", text="What would be useful today?"),
                SimpleNamespace(speaker="b", text=PRIVATE),
                SimpleNamespace(speaker="a", text="Is there anything you want to try?"),
                SimpleNamespace(speaker="b", text=" ".join(self.excerpts.values())),
            ],
            languages=[SimpleNamespace(code="en")],
        )

        def parse_context(**kwargs):
            if kwargs["text_format"] is TodoWordingResult:
                return SimpleNamespace(output_parsed=None)
            if kwargs["text_format"] is SessionInsightsResult:
                source = json.loads(kwargs["input"][1]["content"].split("\n", 1)[1])
                return SimpleNamespace(
                    output_parsed=self.insights(source), _request_id="fictional-insights"
                )
            if kwargs["text_format"] not in (ReminderContextReply, ReminderContextCheck):
                return parse(**kwargs)
            payload = json.loads(kwargs["input"][1]["content"])
            writing = kwargs["text_format"] is ReminderContextReply
            seen, queued = (
                (self.requests, self.replies) if writing else (self.checks, self.verdicts)
            )
            seen.append({"model": kwargs["model"], "store": kwargs["store"], **payload})
            reply = queued.pop(0) if queued else None
            if callable(reply):
                reply = reply()
            if isinstance(reply, BaseException):
                raise reply
            usual = REPLIES[step_name(payload)] if writing else APPROVED
            return SimpleNamespace(output_parsed=reply or usual, _request_id="fictional-context")

        self.responses.parse = parse_context

    def insights(self, source: dict[str, Any]) -> SessionInsightsResult:
        common = {"state": "review_ready", "actor": "client", "source_ids": ["S4"]}
        return SessionInsightsResult(
            session_id=source["session_id"],
            source_version=source["source_version"],
            status="draft",
            coverage_note=None,
            primary_variant="P01",
            secondary_variant=None,
            selection_note="Planning small steps.",
            mood_tracking_declined=True,
            facts=[InsightFact(id="F1", kind="client_report", text=PRIVATE, source_ids=["S2"])],
            action_candidates=[
                EnjoyableActivityCandidate(
                    id="C1",
                    type="do_enjoyable_or_meaningful_activity",
                    exact_task="Take a 10-minute walk after work",
                    assignment_kind="specific",
                    agreed_activity="10-minute walk",
                    activity_mentions=[ActivityMention(label="10-minute walk", source_ids=["S4"])],
                    frequency=None,
                    timing="after work",
                    reference_period=None,
                    source_excerpt=self.excerpts["C1"],
                    **common,
                ),
                PracticeCandidate(
                    id="C2",
                    type="practise_relaxation_breathing",
                    exact_task="Do box breathing before meetings",
                    technique="Box breathing",
                    source_excerpt=self.excerpts["C2"],
                    **common,
                ),
                TodoCandidate(
                    id="C3",
                    type="todo",
                    title="Email manager",
                    exact_task="Email your manager about your hours",
                    timing=None,
                    source_excerpt=self.excerpts["C3"],
                    **common,
                ),
            ],
            sections=[
                InsightSection(key=key, heading=key, bullets=bullets)
                for key, bullets in {
                    "today_focus": [bullet(FOCUS)],
                    "agreements": [
                        bullet(WALK_AGREEMENT, "C1"),
                        bullet("Do box breathing before meetings.", "C2"),
                        bullet("Email your manager about your hours.", "C3"),
                    ],
                    "next_time": [bullet(TOPIC)],
                }.items()
            ],
            review_flags=[],
        )


def bullet(text: str, *candidates: str) -> InsightBullet:
    return InsightBullet(text=text, fact_ids=["F1"], candidate_ids=list(candidates), module=None)


SETTINGS = {
    "C1": {
        "exact_task": "Take a 10-minute walk after work",
        "assignment_kind": "specific",
        "agreed_activity": "10-minute walk",
    },
    "C2": {"exact_task": "Do box breathing before meetings", "technique": "Box breathing"},
    "C3": {
        "title": "Email manager",
        "exact_task": "Email your manager about your hours",
        "due_date": None,
    },
}
KINDS = {"activity": "C1", "practice": "C2", "todo": "C3"}


class ReminderWorld:
    """Drive the real HTTP API and scheduler with a clock the test controls."""

    def __init__(self, browser: TestClient, services: Any, now: datetime, api: str = "") -> None:
        self.http = browser
        self.services = services
        self.api = api
        self.now = now
        self.actions: dict[str, dict[str, Any]] = {}
        for name in ("todo", "recurring", "session"):
            getattr(services, f"{name}_reminder_service").now = lambda: self.now
        services.push_reminders.now = lambda: self.now

    def request(self, method: str, path: str, body: Any = None, status: int = 200) -> Any:
        response = self.http.request(method, self.api + path, json=body)
        assert response.status_code == status, response.text
        return response.json() if response.content else None

    def tick(self, **later: float) -> dict[str, Any]:
        self.now += timedelta(**later)
        self.services.reminder_scheduler.tick()
        return self.feed()

    def feed(self) -> dict[str, Any]:
        return self.request("GET", "/reminders")

    def card(self) -> dict[str, Any]:
        [item] = self.feed()["reminders"]
        return item["card"]

    def share_session(self, session_date: str = "2026-12-09", *, reviewed: bool = True) -> str:
        """Upload, transcribe, summarize and, unless told otherwise, review one session."""
        response = (
            self.http.post(
                self.api + "/recordings",
                files={"file": ("session.m4a", b"fictional audio", "audio/mp4")},
            )
            if self.api
            else None
        )
        recording = response.json() if response else upload_recording(self.http)
        self.recording = f"/recordings/{recording['id']}"
        self.request("POST", f"{self.recording}/transcription")
        self.draft = self.request(
            "POST",
            f"{self.recording}/insights?include_todos=true",
            {"session_date": session_date},
        )
        if reviewed:
            self.review_summary()
        return recording["id"]

    def review_summary(self, edits: dict[str, str | None] | None = None) -> None:
        """Mark the summary reviewed. An edit of None removes that point."""
        edits = edits or {}
        saved = self.http.get(f"{self.api}{self.recording}/insights/review")
        items = [
            {
                "item_id": item["item_id"],
                "disposition": "retained"
                if item["text"] not in edits
                else "edited"
                if edits[item["text"]]
                else "removed",
                "displayed_text": edits.get(item["text"], item["text"]),
            }
            for section in self.draft["result"]["sections"]
            for item in section["bullets"]
        ]
        self.request(
            "PUT",
            f"{self.recording}/insights/review",
            {
                **self.version,
                "items": items,
                **(
                    {"expected_revision": saved.json()["revision"]}
                    if saved.status_code == 200
                    else {}
                ),
            },
        )

    @property
    def version(self) -> dict[str, str]:
        return {key: self.draft[key] for key in ("draft_id", "source_version")}

    def approve(self, *kinds: str, settings: dict[str, Any] | None = None) -> None:
        for kind, candidate in KINDS.items():
            chosen = kind in kinds
            result = self.request(
                "PUT",
                f"{self.recording}/action-candidates/{candidate}/review",
                {
                    **self.version,
                    "disposition": "activate" if chosen else "reject",
                    "settings": SETTINGS[candidate] | (settings or {}) if chosen else None,
                },
            )
            if chosen:
                self.actions[kind] = result["action"]
        self.request(
            "PUT", f"{self.recording}/actions/confirmation?include_todos=true", self.version
        )

    def schedule(self, kind: str, at: datetime, *, repeat: str | None = None) -> None:
        path = f"/actions/{self.actions[kind]['id']}/action-schedule"
        saved = self.request(
            "PUT",
            path,
            {
                "expected_revision": self.request("GET", path)["revision"],
                "schedule": {
                    "date": at.date().isoformat(),
                    "time": at.strftime("%H:%M"),
                    "time_zone": "UTC",
                    "repeat": repeat,
                    "alert": "at",
                },
            },
        )
        self.actions[kind] = saved["action"]

    def book_session(self, at: datetime, *, lead_hours: int = 24, time_zone: str = "UTC") -> None:
        self.request(
            "PUT",
            "/reminders/session/appointment",
            {
                "date": at.date().isoformat(),
                "time": at.strftime("%H:%M"),
                "time_zone": time_zone,
            },
        )
        self.request(
            "PUT", "/reminders/session/settings", {"enabled": True, "lead_hours": lead_hours}
        )

    def action_id(self, kind: str) -> UUID:
        return UUID(self.actions[kind]["id"])


NOW = datetime(2026, 12, 10, 15, tzinfo=UTC)
TODAY = date(2026, 12, 10)


def reminder_settings(recordings_dir, **changes: Any) -> Settings:
    return Settings(
        **{
            "_env_file": None,
            "recordings_dir": recordings_dir,
            "openai_api_key": "mock",
            "mood_reminders_enabled": True,
            "contextual_reminders_enabled": True,
            "ios_push_enabled": True,
        }
        | changes
    )


def reminder_app(recordings_dir, fake: ReminderContextClient, **changes: Any) -> TestClient:
    return TestClient(create_app(reminder_settings(recordings_dir, **changes), fake))
