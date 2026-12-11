"""Deterministic synthetic position provider for local development and tests."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from decimal import Decimal

from .models import PositionProviderUnavailable, PositionSnapshot


class MockPositionProvider:
    """Returns synthetic positions and never accesses an external service."""

    is_simulated = True

    def __init__(
        self,
        positions: Sequence[PositionSnapshot]
        | Callable[[int, str], Sequence[PositionSnapshot]] = (),
        *,
        unavailable: bool = False,
    ) -> None:
        self._positions = positions
        self._unavailable = unavailable
        self.calls: list[str] = []

    def read_positions(self, symbol: str) -> Sequence[PositionSnapshot]:
        """Return a new tuple on every read so callers cannot reuse stale state."""

        self.calls.append(symbol)
        if self._unavailable:
            raise PositionProviderUnavailable("mock source unavailable")
        if callable(self._positions):
            return tuple(self._positions(len(self.calls), symbol))
        return tuple(self._positions)


def mock_fixture(
    symbol: str = "MOCK_GOLD", scenario: str = "multiple"
) -> tuple[PositionSnapshot, ...]:
    """Return the selected deterministic local fixture scenario."""

    if scenario == "multiple":
        return (
            PositionSnapshot(
                ticket=100101, symbol=symbol, direction="BUY",
                volume=Decimal("0.10"), entry_price=Decimal("2310.25"),
                current_price=Decimal("2312.50"), stop_loss=Decimal("2300.00"),
                take_profit=Decimal("2320.00"), floating_pl=Decimal("0.00"),
                commission=Decimal("-0.35"), swap=Decimal("0.00"), origin="manual",
            ),
            PositionSnapshot(
                ticket=100102, symbol=symbol, direction="BUY",
                volume=Decimal("0.25"), entry_price=Decimal("2305.00"),
                current_price=Decimal("2306.00"), stop_loss=Decimal("2295.00"),
                take_profit=Decimal("2325.00"), floating_pl=Decimal("0.00"),
                commission=Decimal("-0.88"), swap=Decimal("0.00"), origin="manual",
            ),
            PositionSnapshot(
                ticket=100103, symbol=symbol, direction="SELL",
                volume=Decimal("0.40"), entry_price=Decimal("2320.00"),
                current_price=Decimal("2318.50"), stop_loss=Decimal("2330.00"),
                take_profit=Decimal("2300.00"), floating_pl=Decimal("0.00"),
                commission=Decimal("-1.40"), swap=Decimal("0.00"), origin="manual",
            ),
        )
    if scenario != "single":
        raise ValueError("mock scenario must be 'single' or 'multiple'")

    return (
        PositionSnapshot(
            ticket=100001,
            symbol=symbol,
            direction="BUY",
            volume=Decimal("0.10"),
            entry_price=Decimal("2310.25"),
            current_price=Decimal("2312.50"),
            stop_loss=None,
            take_profit=Decimal("2320.00"),
            floating_pl=Decimal("0.00"),
            commission=Decimal("-0.35"),
            swap=None,
            origin="manual",
        ),
        PositionSnapshot(
            ticket=100002,
            symbol=f"{symbol}.SIM",
            direction="SELL",
            volume=Decimal("0.20"),
            entry_price=Decimal("2320.00"),
            current_price=Decimal("2319.00"),
            stop_loss=Decimal("2330.00"),
            take_profit=None,
            floating_pl=Decimal("0.00"),
            commission=Decimal("0.00"),
            swap=Decimal("0.00"),
            origin="ea",
        ),
    )

