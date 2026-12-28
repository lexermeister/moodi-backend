"""Loopback-only integration fixture for scripts/check_private_web.cjs in moodi-mobile."""

import asyncio
import os
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

import uvicorn
from starlette.applications import Starlette

from app.core.config import Settings
from tests.elevenlabs_fixture import create_app_with_mocked_transcription
from tests.maya_demo_fixture import maya_provider
from tests.test_private import app_for
from tests.test_session_insights import FakeOpenAIClient
from tests.therapist_review_fixture import fictional_review_provider, load_walk_session
from tests.wave_chat_fixture import DINNER_SUMMARY, SEED_PATH, seed_workspace, wave_provider


def source_newer_than(dist: Path):
    """The latest app file changed since this web build, or None. The app is the folder above."""
    built = (dist / "index.html").stat().st_mtime
    app = dist.parent
    files = [app / "package.json", app / "app.json"]
    for folder in ("src", "assets"):
        files += (app / folder).rglob("*")
    newer = [path for path in files if path.is_file() and path.stat().st_mtime > built]
    return max(newer, key=lambda path: path.stat().st_mtime, default=None)


def make_review_site(
    root: Path,
    dist: Path,
    port: int,
    *,
    therapist_review: bool = False,
    agent: bool = False,
    wave_chat: bool = False,
    maya: bool = False,
    mood_wizard: bool = False,
):
    if maya:
        provider = maya_provider()
    elif wave_chat:
        provider = wave_provider()
    elif mood_wizard:
        from app.schemas.mood_preparation import MoodOpening
        from tests.test_agent import mock_check_in_models

        provider = FakeOpenAIClient()
        mood = mock_check_in_models(provider)
        mood.rehearse("positive", DINNER_SUMMARY)
        mood.opening = MoodOpening(
            introduction="Take a moment to think back over your day.",
            reflection_prompt="How do you feel today?",
            source_ids=[],
        )
        mood.first_question = (
            "Your ratings sound mixed. Is there anything about that you’d like to share?"
        )
    elif agent:
        from tests.test_agent import PlannerFixture, mock_check_in_models
        from tests.test_wave_agent import answer, mock_wave

        provider = PlannerFixture()
        provider.choices = ["resolve_actions", "review_setup"] * 2 + ["read_review_state", "finish"]
        provider.choices += [
            "resolve_actions",
            "review_setup",
            "read_check_ins",
            "open_today",
            "assess_patterns",
            "brief_experiences",
        ]
        provider.choices += [
            "resolve_actions",
            "review_setup",
            "assess_patterns",
            "brief_experiences",
        ]
        mock_check_in_models(provider)

        def wave_choice(facts):
            text = facts["message"]
            if text.startswith("History check "):
                return answer("reply_wave", question="I hear you.")
            if text == "What did I rate it?":
                assert any(item["text"] == "Four out of ten" for item in facts["history"])
                return answer("reply_wave", question="You said four out of ten.")
            if facts["message"] == "Prepare my next session":
                return answer("open_wave_brief", intent="request")
            if facts["pending_mood"]:
                if text == "Yes please":
                    return answer("continue_wave_mood", mood_consent="yes")
                if text == "Four out of ten":
                    return answer("continue_wave_mood", mood_value=4)
            if not facts["observations"]:
                return answer("read_wave_actions")
            if facts["message"] == "I finished it":
                return answer("clarify_wave", clarify_about="completed_action")
            if facts["message"] == "I called my sister":
                return answer("complete_wave_action", outcome="completed")
            if facts["message"] == "I just wanted to tell you":
                return answer("reply_wave", question="Thanks for telling me.")
            return answer("log_wave_mood", matches=[0], mood_feeling="relieved", day_offset=0)

        mock_wave(provider, wave_choice)
        # Pause only the second guest's proposal while the other tab saves Skip.
        confirmed = Event()
        parse = provider.responses.parse

        def respond(**kwargs):
            result = parse(**kwargs)
            if len(provider.facts) == 4:
                assert confirmed.wait(12)
            return result

        provider.responses.parse = respond
    else:
        provider = fictional_review_provider() if therapist_review else FakeOpenAIClient()
    demo = create_app_with_mocked_transcription(
        Settings(
            _env_file=None,
            workspace_origin=f"http://127.0.0.1:{port}",
            workspace_web_dir=dist,
            recordings_dir=root / "demo",
            therapist_review_demo_enabled=therapist_review or maya,
            agent_inspector_enabled=agent,
            wave_agent_enabled=wave_chat or maya,
            mood_reminders_enabled=wave_chat or maya,
            contextual_reminders_enabled=wave_chat or maya,
            openai_api_key="fictional",
        ),
        provider,
    )
    private = app_for(root / "private")

    @asynccontextmanager
    async def lifespan(app):
        async with demo.router.lifespan_context(demo), private.router.lifespan_context(private):
            yield

    # Keep the same two ASGI targets and URL prefixes as the staging proxy.
    server = Starlette(lifespan=lifespan)

    async def dispatch(scope, receive, send):
        if scope["type"] == "lifespan":
            return await server(scope, receive, send)
        if (wave_chat or mood_wizard) and scope["path"] == SEED_PATH:
            return await seed_workspace(demo, scope, receive, send)
        target = private if scope["path"].startswith("/private-api/") else demo
        await target(scope, receive, send)
        if (
            agent
            and len(provider.facts) == 4
            and scope["method"] == "PUT"
            and scope["path"].endswith("/actions/confirmation")
        ):
            confirmed.set()

    return dispatch


async def exercise(dist: Path):
    if changed := source_newer_than(dist):
        # An old build fails checks for things the app already does, and passes others by luck.
        print(
            f"This web build is older than {changed.relative_to(dist.parent)}."
            " Build it again, then repeat the check.",
            file=sys.stderr,
        )
        return 1
    with TemporaryDirectory(prefix="moodi-fictional-") as directory, socket.socket() as sock:
        sock.bind(("127.0.0.1", int(os.environ.get("MOODI_REVIEW_PORT", "0"))))
        port = sock.getsockname()[1]
        therapist_review = os.environ.get("MOODI_REVIEW_THERAPIST") == "1"
        agent = os.environ.get("MOODI_REVIEW_AGENT") == "1"
        inline = os.environ.get("MOODI_REVIEW_INLINE") == "1"
        wave_chat = inline or os.environ.get("MOODI_REVIEW_WAVE") == "1"
        maya = os.environ.get("MOODI_REVIEW_MAYA") == "1"
        mood_wizard = os.environ.get("MOODI_REVIEW_MOOD_WIZARD") == "1"
        if not maya:
            # The other checks use the older sample, with its walk and its note.
            load_walk_session()
        site = make_review_site(
            Path(directory),
            dist,
            port,
            therapist_review=therapist_review,
            agent=agent,
            wave_chat=wave_chat,
            maya=maya,
            mood_wizard=mood_wizard,
        )
        server = uvicorn.Server(uvicorn.Config(site, access_log=False))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    raise RuntimeError("Temporary fixture did not start")
                await asyncio.sleep(0.05)
            print(f"Moodi fixture: http://127.0.0.1:{port}/moodi", flush=True)
            if os.environ.get("MOODI_REVIEW_SERVE") == "1":
                await task
                return 0
            script = "check_therapist_review.cjs" if therapist_review else "check_private_web.cjs"
            if agent:
                script = "check_agent.cjs"
            if wave_chat:
                script = "check_wave_inline.cjs" if inline else "check_wave_chat.cjs"
            if maya:
                script = "check_maya_demo.cjs"
            if mood_wizard:
                script = "check_mood_wizard.cjs"
            runner = dist.parent / "scripts" / script
            process = await asyncio.create_subprocess_exec("node", str(runner), str(port))
            return await process.wait()
        finally:
            server.should_exit = True
            await task


if __name__ == "__main__":
    sys.exit(asyncio.run(exercise(Path(sys.argv[1]).resolve())))
