"""Loopback-only integration fixture for scripts/check_private_web.cjs in moodi-mobile."""

import asyncio
import os
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn
from starlette.applications import Starlette

from app.core.config import Settings
from app.main import create_app
from tests.test_private import app_for
from tests.test_session_insights import FakeOpenAIClient
from tests.therapist_review_fixture import fictional_review_provider


def make_review_site(root: Path, dist: Path, port: int, *, therapist_review: bool = False):
    demo = create_app(
        Settings(
            _env_file=None,
            workspace_origin=f"http://127.0.0.1:{port}",
            workspace_web_dir=dist,
            recordings_dir=root / "demo",
            therapist_review_demo_enabled=therapist_review,
            openai_api_key="fictional",
        ),
        fictional_review_provider() if therapist_review else FakeOpenAIClient(),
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
        target = private if scope["path"].startswith("/private-api/") else demo
        await target(scope, receive, send)

    return dispatch


async def exercise(dist: Path):
    with TemporaryDirectory(prefix="moodi-fictional-") as directory, socket.socket() as sock:
        sock.bind(("127.0.0.1", int(os.environ.get("MOODI_REVIEW_PORT", "0"))))
        port = sock.getsockname()[1]
        therapist_review = os.environ.get("MOODI_REVIEW_THERAPIST") == "1"
        site = make_review_site(Path(directory), dist, port, therapist_review=therapist_review)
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
            runner = dist.parent / "scripts" / script
            process = await asyncio.create_subprocess_exec("node", str(runner), str(port))
            return await process.wait()
        finally:
            server.should_exit = True
            await task


if __name__ == "__main__":
    sys.exit(asyncio.run(exercise(Path(sys.argv[1]).resolve())))
