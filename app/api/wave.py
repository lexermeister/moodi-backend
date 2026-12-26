"""Wave conversation transport, separate from the demo execution inspector."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from app.api.workspace_sessions import workspace_services
from app.schemas.wave import WaveReply, WaveTurn
from app.services.wave_agent import WaveAgent, WaveChatArchivedError, WaveTurnHandledError

router = APIRouter(prefix="/wave", tags=["wave"])


@router.get("/availability")
def availability(request: Request, response: Response) -> dict[str, bool]:
    response.headers["Cache-Control"] = "no-store"
    return {"available": bool(getattr(workspace_services(request), "agent_runner", None))}


def run_wave_turn(
    run_id: UUID, payload: WaveTurn, request: Request, response: Response
) -> WaveReply:
    services = workspace_services(request)
    if not getattr(services, "agent_runner", None):
        raise HTTPException(404, "Wave unavailable")
    agent = WaveAgent(services, run_id, payload)
    try:
        run = agent.reserve()
    except WaveChatArchivedError as error:
        raise HTTPException(409, {"code": "wave_chat_archived"}) from error
    except WaveTurnHandledError as error:
        detail = {"code": "wave_turn_handled", "reply": error.reply.model_dump(mode="json")}
        raise HTTPException(409, detail) from error
    except ValueError as error:
        raise HTTPException(409, "Wave already handled that message") from error
    response.headers["Cache-Control"] = "no-store"
    return agent.run_turn(run)


@router.post("/{run_id}")
def wave_turn(run_id: UUID, payload: WaveTurn, request: Request, response: Response) -> WaveReply:
    return run_wave_turn(run_id, payload, request, response)
