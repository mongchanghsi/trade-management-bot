"""Synthetic cost/quote fixtures, separate from the position read provider."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from .breakeven import BreakevenFixture


class MockBreakevenStore:
    """Mutable fixture book; post-close snapshots must be supplied explicitly."""

    def __init__(
        self,
        snapshots: dict[int, BreakevenFixture],
        post_close: dict[tuple[int, Decimal], BreakevenFixture] | None = None,
    ) -> None:
        self._snapshots: dict[int, BreakevenFixture | None] = dict(snapshots)
        self._post_close = dict(post_close or {})

    def read(self, ticket: int) -> BreakevenFixture | None:
        return self._snapshots.get(ticket)

    def projected(self, ticket: int, remaining_volume: Decimal) -> BreakevenFixture | None:
        return self._post_close.get((ticket, remaining_volume))

    def apply_simulated_close(self, ticket: int, remaining_volume: Decimal) -> None:
        if remaining_volume <= 0:
            self._snapshots.pop(ticket, None)
            return
        self._snapshots[ticket] = self.projected(ticket, remaining_volume)

    def apply_simulated_stop(self, ticket: int, stop_loss: Decimal) -> None:
        snapshot = self._snapshots.get(ticket)
        if snapshot is not None:
            self._snapshots[ticket] = replace(snapshot, stop_loss=stop_loss)


class MockBreakevenProvider:
    """Read-only interface consumed by the command handler."""

    is_simulated = True

    def __init__(self, store: MockBreakevenStore) -> None:
        self._store = store
        self.calls: list[int] = []

    def read(self, ticket: int) -> BreakevenFixture | None:
        self.calls.append(ticket)
        return self._store.read(ticket)

    def read_projected(self, ticket: int, remaining_volume: Decimal) -> BreakevenFixture | None:
        self.calls.append(ticket)
        return self._store.projected(ticket, remaining_volume)
