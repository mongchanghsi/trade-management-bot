from __future__ import annotations

import pytest
from telegram.request import BaseRequest, HTTPXRequest


@pytest.fixture(autouse=True)
def block_telegram_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make accidental Telegram HTTP requests fail inside the offline suite."""

    async def deny_request(*args: object, **kwargs: object) -> object:
        raise AssertionError("offline tests must not make Telegram network requests")

    monkeypatch.setattr(BaseRequest, "do_request", deny_request)
    monkeypatch.setattr(HTTPXRequest, "do_request", deny_request)
