"""Durable command-only Telegram update cursor, separate from trade state."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


class UpdateCursorError(RuntimeError):
    """Cursor state cannot safely be read or persisted."""


class UpdateCursor:
    """Persists the highest accepted update ID before processing/acknowledgment."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.last_update_id = self._read()

    @property
    def next_offset(self) -> int | None:
        return None if self.last_update_id < 0 else self.last_update_id + 1

    def accept_before_processing(self, update_id: int) -> bool:
        """Persist new IDs; return False for duplicates/replays."""

        if update_id <= self.last_update_id:
            return False
        self._write(update_id)
        self.last_update_id = update_id
        return True

    def _read(self) -> int:
        try:
            raw_data = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return -1
        except OSError as error:
            raise UpdateCursorError("Telegram update cursor cannot be read safely") from error
        try:
            data = json.loads(raw_data)
            update_id = data["last_update_id"]
            if isinstance(update_id, bool) or not isinstance(update_id, int) or update_id < 0:
                raise ValueError("invalid cursor value")
            return update_id
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise UpdateCursorError("Telegram update cursor cannot be read safely") from error

    def _write(self, update_id: int) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary_path: str | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=self.path.parent,
                    prefix=f".{self.path.name}.",
                    delete=False,
                ) as temporary:
                    temporary_path = temporary.name
                    json.dump({"last_update_id": update_id}, temporary)
                    temporary.flush()
                    os.fsync(temporary.fileno())
                os.replace(temporary_path, self.path)
                # POSIX supports directory fsync for rename durability; Windows
                # does not expose directory handles through os.open in the same
                # way. The file itself is flushed before atomic replacement.
                if os.name == "posix":
                    directory_fd = os.open(self.path.parent, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
            finally:
                if temporary_path and os.path.exists(temporary_path):
                    os.unlink(temporary_path)
        except OSError as error:
            raise UpdateCursorError("Telegram update cursor cannot be persisted safely") from error

