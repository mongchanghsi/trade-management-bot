"""Sequential polling that persists update IDs before acknowledging them."""

from __future__ import annotations

from collections.abc import Sequence

from telegram import Update
from telegram.ext import Application

from .update_cursor import UpdateCursor


async def process_updates(
    updates: Sequence[Update],
    application: Application,
    cursor: UpdateCursor,
) -> int:
    """Persist each ID before dispatch; safe crash window may drop an update."""

    processed = 0
    previous_id = cursor.last_update_id
    for update in updates:
        if update.update_id <= previous_id:
            continue
        if not cursor.accept_before_processing(update.update_id):
            continue
        previous_id = update.update_id
        await application.process_update(update)
        processed += 1
    return processed

