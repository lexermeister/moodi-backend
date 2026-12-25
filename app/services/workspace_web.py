from pathlib import PurePath

from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles


class WorkspaceWeb(StaticFiles):
    async def get_response(self, path, scope):
        if path.split("/", 1)[0] in {
            "api",
            "private-api",
            "internal",
            "therapist-review",
            "pre-session-report",
        }:
            raise HTTPException(status_code=404)
        try:
            return await super().get_response(path, scope)
        except HTTPException as error:
            if error.status_code != 404 or PurePath(path).suffix:
                raise
            return await super().get_response("index.html", scope)
