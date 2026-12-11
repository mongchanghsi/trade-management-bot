"""In-memory-only close simulator for deterministic offline development."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import replace
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from .models import PositionSnapshot
from .mock_breakeven import MockBreakevenStore

if TYPE_CHECKING:
    from .close_preview import TicketPlan

OutcomeKind = Literal[
    "full_fill", "short_fill", "rejected", "uncertain_before_change", "uncertain_after_change"
]
StopOutcomeKind = Literal["success", "rejected", "uncertain_before_change", "uncertain_after_change"]


@dataclass(frozen=True, slots=True)
class FixtureOutcome:
    """One deterministic synthetic result, optionally selected per ticket."""

    kind: OutcomeKind = "full_fill"
    actual_volume: Decimal | None = None


@dataclass(frozen=True, slots=True)
class SimulatedReceipt:
    """Simulator-side receipt; it is not a broker execution result."""

    kind: OutcomeKind
    applied_volume: Decimal | None
    detail: str


@dataclass(frozen=True, slots=True)
class StopFixtureOutcome:
    """Deterministic synthetic stop-modification result."""

    kind: StopOutcomeKind = "success"


@dataclass(frozen=True, slots=True)
class SimulatedStopReceipt:
    kind: StopOutcomeKind
    applied_stop: Decimal | None
    detail: str


@dataclass(frozen=True, slots=True)
class SimulatedTPReceipt:
    kind: StopOutcomeKind
    applied_target: Decimal | None
    detail: str


class SimulatedPositionBook:
    """Process-local fixture state shared by separate read and simulation ports."""

    def __init__(self, positions: tuple[PositionSnapshot, ...]) -> None:
        if len({position.ticket for position in positions}) != len(positions):
            raise ValueError("simulated fixture contains duplicate ticket identities")
        self._positions = {position.ticket: position for position in positions}

    def read_positions(self, symbol: str) -> tuple[PositionSnapshot, ...]:
        """Return fresh immutable snapshots for the requested exact symbol."""

        return tuple(position for position in self._positions.values() if position.symbol == symbol)

    def get_ticket(self, ticket: int) -> PositionSnapshot | None:
        return self._positions.get(ticket)

    def add_fixture_position(self, position: PositionSnapshot) -> None:
        """Add a deterministic fixture position, for post-preview scope tests."""

        if position.ticket in self._positions:
            raise ValueError("simulated fixture ticket already exists")
        self._positions[position.ticket] = position

    def apply_reduction(self, ticket: int, closed_volume: Decimal) -> None:
        """Apply a validated synthetic reduction; never contacts an external system."""

        position = self._positions[ticket]
        remainder = position.volume - closed_volume
        if remainder < 0:
            raise ValueError("simulated close exceeds current fixture volume")
        if remainder == 0:
            del self._positions[ticket]
        else:
            self._positions[ticket] = PositionSnapshot(
                ticket=position.ticket,
                symbol=position.symbol,
                direction=position.direction,
                volume=remainder,
                entry_price=position.entry_price,
                current_price=position.current_price,
                stop_loss=position.stop_loss,
                take_profit=position.take_profit,
                # The fixture simulator does not model realized P/L or cost allocation.
                floating_pl=None,
                commission=None,
                swap=None,
                position_id=position.position_id,
                origin=position.origin,
            )

    def apply_stop(self, ticket: int, stop_loss: Decimal) -> None:
        """Apply an SL-only fixture update; TP and all other fields remain intact."""

        position = self._positions[ticket]
        self._positions[ticket] = PositionSnapshot(
            ticket=position.ticket,
            symbol=position.symbol,
            direction=position.direction,
            volume=position.volume,
            entry_price=position.entry_price,
            current_price=position.current_price,
            stop_loss=stop_loss,
            take_profit=position.take_profit,
            floating_pl=position.floating_pl,
            commission=position.commission,
            swap=position.swap,
            position_id=position.position_id,
            origin=position.origin,
        )

    def apply_take_profit(self, ticket: int, take_profit: Decimal) -> None:
        """Apply a synthetic TP-only update while preserving the SL."""
        position = self._positions[ticket]
        self._positions[ticket] = replace(position, take_profit=take_profit)


class MockCloseSimulator:
    """Narrow synthetic close surface; has no MT5 or Telegram dependency."""

    is_simulated = True

    def __init__(
        self,
        book: SimulatedPositionBook,
        outcomes: dict[int, FixtureOutcome] | None = None,
        *,
        stop_outcomes: dict[int, StopFixtureOutcome] | None = None,
        breakeven_store: MockBreakevenStore | None = None,
        volume_min: Decimal = Decimal("0.01"),
        volume_max: Decimal = Decimal("100.00"),
        volume_step: Decimal = Decimal("0.01"),
        grid_origin: Decimal = Decimal("0"),
    ) -> None:
        self._book = book
        self._outcomes = dict(outcomes or {})
        self._stop_outcomes = dict(stop_outcomes or {})
        self._breakeven_store = breakeven_store
        self._volume_min = volume_min
        self._volume_max = volume_max
        self._volume_step = volume_step
        self._grid_origin = grid_origin
        self.calls: list[int] = []
        self.stop_calls: list[tuple[int, Decimal]] = []
        self.tp_calls: list[tuple[int, Decimal]] = []

    def execute_close(self, plan: TicketPlan) -> SimulatedReceipt:
        """Apply a fixed approved plan to one manual-origin fixture ticket."""

        self.calls.append(plan.ticket)
        position = self._book.get_ticket(plan.ticket)
        if (
            position is None
            or plan.skip_reason is not None
            or plan.planned_volume is None
            or position.position_id != plan.position_id
            or position.symbol != plan.symbol
            or position.direction != plan.direction
            or position.volume != plan.volume
            or position.origin != "manual"
        ):
            return SimulatedReceipt("rejected", None, "fixture no longer matches approved plan")

        outcome = self._outcomes.get(plan.ticket, FixtureOutcome())
        if outcome.kind == "rejected":
            return SimulatedReceipt(outcome.kind, None, "fixture rejection")
        if outcome.kind == "uncertain_before_change":
            return SimulatedReceipt(outcome.kind, None, "synthetic response lost before state change")

        applied = plan.planned_volume
        if outcome.kind == "short_fill":
            applied = outcome.actual_volume or Decimal("0")
            remainder = position.volume - applied
            if (
                not applied.is_finite()
                or applied < self._volume_min
                or applied >= plan.planned_volume
                or applied > self._volume_max
                or remainder < self._volume_min
                or remainder > self._volume_max
                or not self._on_volume_grid(applied)
                or not self._on_volume_grid(remainder)
            ):
                return SimulatedReceipt("rejected", None, "invalid short-fill fixture")
        if applied > position.volume:
            return SimulatedReceipt("rejected", None, "fixture fill exceeds current volume")

        self._book.apply_reduction(plan.ticket, applied)
        remainder_volume = position.volume - applied
        if self._breakeven_store is not None:
            self._breakeven_store.apply_simulated_close(plan.ticket, remainder_volume)
        if outcome.kind == "uncertain_after_change":
            return SimulatedReceipt(outcome.kind, None, "synthetic response lost after state change")
        return SimulatedReceipt(outcome.kind, applied, "synthetic fill response")

    def execute_stop(
        self, ticket: int, target: Decimal, expected_position: PositionSnapshot,
    ) -> SimulatedStopReceipt:
        """Apply an approved synthetic SL-only change to an existing position."""

        self.stop_calls.append((ticket, target))
        position = self._book.get_ticket(ticket)
        if (
            position is None or position.origin != "manual"
            or not target.is_finite() or target <= 0
        ):
            return SimulatedStopReceipt("rejected", None, "fixture position or target is invalid")
        if (
            position.ticket != expected_position.ticket
            or position.position_id != expected_position.position_id
            or position.symbol != expected_position.symbol
            or position.direction != expected_position.direction
            or position.volume != expected_position.volume
            or position.entry_price != expected_position.entry_price
            or position.stop_loss != expected_position.stop_loss
            or position.take_profit != expected_position.take_profit
            or position.origin != expected_position.origin
        ):
            return SimulatedStopReceipt("rejected", None, "fixture changed after BE validation")
        if position.stop_loss is not None and position.direction == "BUY" and target <= position.stop_loss:
            return SimulatedStopReceipt("rejected", None, "fixture SL change would not protect more")
        if position.stop_loss is not None and position.direction == "SELL" and target >= position.stop_loss:
            return SimulatedStopReceipt("rejected", None, "fixture SL change would not protect more")
        outcome = self._stop_outcomes.get(ticket, StopFixtureOutcome())
        if outcome.kind == "rejected":
            return SimulatedStopReceipt("rejected", None, "fixture stop rejection")
        if outcome.kind == "uncertain_before_change":
            return SimulatedStopReceipt(outcome.kind, None, "synthetic response lost before stop change")
        self._book.apply_stop(ticket, target)
        if self._breakeven_store is not None:
            self._breakeven_store.apply_simulated_stop(ticket, target)
        if outcome.kind == "uncertain_after_change":
            return SimulatedStopReceipt(outcome.kind, None, "synthetic response lost after stop change")
        return SimulatedStopReceipt("success", target, "synthetic stop applied")

    def execute_take_profit(
        self, ticket: int, target: Decimal, expected_position: PositionSnapshot,
    ) -> SimulatedTPReceipt:
        """Apply one approved TP to one existing manual-origin fixture ticket."""
        self.tp_calls.append((ticket, target))
        position = self._book.get_ticket(ticket)
        if position is None or position.origin != "manual" or not target.is_finite() or target <= 0:
            return SimulatedTPReceipt("rejected", None, "fixture position or target is invalid")
        if (
            position.ticket != expected_position.ticket
            or position.position_id != expected_position.position_id
            or position.symbol != expected_position.symbol
            or position.direction != expected_position.direction
            or position.volume != expected_position.volume
            or position.entry_price != expected_position.entry_price
            or position.stop_loss != expected_position.stop_loss
            or position.take_profit != expected_position.take_profit
            or position.origin != expected_position.origin
        ):
            return SimulatedTPReceipt("rejected", None, "fixture changed after TP validation")
        if (position.direction == "BUY" and target <= position.current_price) or (
            position.direction == "SELL" and target >= position.current_price
        ):
            return SimulatedTPReceipt("rejected", None, "TP is not favorable to the fixture quote")
        outcome = self._stop_outcomes.get(ticket, StopFixtureOutcome())
        if outcome.kind == "rejected":
            return SimulatedTPReceipt("rejected", None, "fixture TP rejection")
        if outcome.kind == "uncertain_before_change":
            return SimulatedTPReceipt(outcome.kind, None, "synthetic TP response lost before state change")
        self._book.apply_take_profit(ticket, target)
        if outcome.kind == "uncertain_after_change":
            return SimulatedTPReceipt(outcome.kind, None, "synthetic TP response lost after state change")
        return SimulatedTPReceipt("success", target, "synthetic TP applied")

    def _on_volume_grid(self, volume: Decimal) -> bool:
        if not volume.is_finite() or self._volume_step <= 0:
            return False
        units = (volume - self._grid_origin) / self._volume_step
        return units == units.to_integral_value()
