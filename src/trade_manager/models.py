"""Read-only position data contracts for the STATUS slice."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Protocol, Sequence

PositionOrigin = Literal["manual", "ea", "ambiguous"]


@dataclass(frozen=True, slots=True)
class PositionSnapshot:
    """Immutable broker-shaped position data used for display only."""

    ticket: int
    symbol: str
    direction: str
    volume: Decimal
    entry_price: Decimal
    current_price: Decimal
    stop_loss: Decimal | None
    take_profit: Decimal | None
    floating_pl: Decimal | None
    commission: Decimal | None
    swap: Decimal | None
    position_id: int | None = None
    origin: PositionOrigin = "ambiguous"


class PositionProviderUnavailable(Exception):
    """Raised when the configured read-only position source cannot be read."""


class PositionProvider(Protocol):
    """Minimum read-only interface required by STATUS."""

    @property
    def is_simulated(self) -> bool:
        """Whether returned data is synthetic and must be labeled as such."""

    def read_positions(self, symbol: str) -> Sequence[PositionSnapshot]:
        """Return a fresh snapshot; the caller performs exact symbol filtering."""

