from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import httpx
from pydantic import SecretStr

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push"


@dataclass(frozen=True)
class PushResult:
    status: Literal["accepted", "retry", "invalid_token", "failed", "unknown"]
    ticket: str | None = None


class ExpoPush:
    def __init__(
        self, access_token: SecretStr | None, *, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.headers = (
            {"Authorization": f"Bearer {access_token.get_secret_value()}"} if access_token else {}
        )
        self.transport = transport

    def send(self, token: str, reminder_id: UUID, expires_at: int) -> PushResult:
        try:
            response = self._post(
                "send",
                {
                    "to": token,
                    # Lock screens are visible to other people. Never add action or session text.
                    "title": "Moodi",
                    "body": "You have a reminder in Moodi.",
                    "data": {"reminderId": str(reminder_id)},
                    "expiration": expires_at,
                },
            )
            if response.status_code == 429:
                return PushResult("retry")
            if response.status_code >= 500:
                return PushResult("unknown")
            if not response.is_success:
                return PushResult("failed")
            ticket = response.json()["data"]
            if isinstance(ticket, list):
                ticket = ticket[0]
            if ticket["status"] == "ok" and isinstance(ticket.get("id"), str):
                return PushResult("accepted", ticket["id"])
            error = ticket.get("details", {}).get("error")
            if error == "DeviceNotRegistered":
                return PushResult("invalid_token")
            if error == "MessageRateExceeded":
                return PushResult("retry")
            return PushResult("failed")
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            # A request with an ambiguous result may already have been accepted.
            return PushResult("unknown")

    def receipts(self, tickets: list[str]) -> dict[str, bool]:
        """Return received tickets and whether Expo says to deactivate the token."""
        try:
            response = self._post("getReceipts", {"ids": tickets})
            response.raise_for_status()
            data = response.json()["data"]
            return {
                ticket: item.get("details", {}).get("error") == "DeviceNotRegistered"
                for ticket, item in data.items()
                if ticket in tickets and item.get("status") in {"ok", "error"}
            }
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            return {}

    def _post(self, path: str, payload: dict) -> httpx.Response:
        with httpx.Client(timeout=8, transport=self.transport, headers=self.headers) as client:
            return client.post(f"{EXPO_PUSH_URL}/{path}", json=payload)
