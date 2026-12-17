"""Loopback-only integration fixture for scripts/check_private_web.cjs in moodi-mobile."""

import asyncio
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


def make_review_site(root: Path, dist: Path, port: int):
    demo = create_app(
        Settings(
            _env_file=None,
            workspace_origin=f"http://127.0.0.1:{port}",
            workspace_web_dir=dist,
            recordings_dir=root / "demo",
            openai_api_key="fictional",
        ),
        FakeOpenAIClient(),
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
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        site = make_review_site(Path(directory), dist, port)
        server = uvicorn.Server(uvicorn.Config(site, access_log=False))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    raise RuntimeError("Temporary fixture did not start")
                await asyncio.sleep(0.05)
            runner = dist.parent / "scripts" / "check_private_web.cjs"
            process = await asyncio.create_subprocess_exec("node", str(runner), str(port))
            return await process.wait()
        finally:
            server.should_exit = True
            await task


if __name__ == "__main__":
    sys.exit(asyncio.run(exercise(Path(sys.argv[1]).resolve())))
