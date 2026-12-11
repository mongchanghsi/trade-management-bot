"""Shared Telegram authorization predicates."""

from __future__ import annotations

from .config import AppConfig


def authorized_private(config: AppConfig, user_id: int, chat_type: str) -> bool:
    """Allow only an explicitly allowlisted user in a one-to-one private chat."""

    return chat_type == "private" and user_id in config.allowed_user_ids
