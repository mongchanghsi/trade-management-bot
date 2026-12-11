"""Opaque, one-time, process-local mutation confirmations."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True, slots=True)
class PendingStatusConfirmation:
    token: str
    user_id: int
    chat_id: int
    symbol: str
    environment: str
    expires_at: float


class ConfirmationStore:
    """In-memory confirmations intentionally disappear on process restart."""

    def __init__(self, *, ttl_seconds: int = 60) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._ttl_seconds = ttl_seconds
        self._pending: dict[str, PendingStatusConfirmation] = {}

    def issue(
        self,
        *,
        user_id: int,
        chat_id: int,
        symbol: str,
        environment: str,
        now: float,
    ) -> PendingStatusConfirmation:
        self._pending = {
            key: value for key, value in self._pending.items() if now < value.expires_at
        }
        token = secrets.token_urlsafe(24)
        pending = PendingStatusConfirmation(
            token=token,
            user_id=user_id,
            chat_id=chat_id,
            symbol=symbol,
            environment=environment,
            expires_at=now + self._ttl_seconds,
        )
        self._pending[token] = pending
        return pending

    def consume(
        self,
        *,
        token: str,
        user_id: int,
        chat_id: int,
        environment: str,
        now: float,
    ) -> PendingStatusConfirmation | None:
        pending = self._pending.get(token)
        if pending is None:
            return None
        # Do not let a foreign user/chat invalidate the legitimate user's request.
        if pending.user_id != user_id or pending.chat_id != chat_id:
            return None
        if pending.environment != environment or now >= pending.expires_at:
            self._pending.pop(token, None)
            return None
        return self._pending.pop(token)

    def cancel(
        self,
        *,
        token: str,
        user_id: int,
        chat_id: int,
        environment: str,
        now: float,
    ) -> bool:
        pending = self._pending.get(token)
        if (
            pending is None
            or pending.user_id != user_id
            or pending.chat_id != chat_id
            or pending.environment != environment
        ):
            return False
        if now >= pending.expires_at:
            self._pending.pop(token, None)
            return False
        self._pending.pop(token)
        return True


Clock = Callable[[], float]

