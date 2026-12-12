"""Deterministic, mock-only cost-adjusted breakeven planning."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Literal, Protocol

from .models import PositionSnapshot

CostState = Literal["known_zero", "known_nonzero", "unavailable"]
Direction = Literal["BUY", "SELL"]
CostName = Literal[
    "entry_commission", "fees_remaining", "swap_remaining",
    "exit_commission_per_lot", "exit_fees_per_lot",
]


@dataclass(frozen=True, slots=True)
class CostInput:
    """Signed amount in a stated currency; expenses are negative, credits positive."""

    state: CostState
    amount: Decimal | None
    currency: str | None


@dataclass(frozen=True, slots=True)
class BreakevenFixture:
    """One authoritative cost/quote/spec snapshot for the current remainder."""

    ticket: int
    position_id: int | None
    symbol: str
    direction: Direction
    volume: Decimal
    entry_price: Decimal
    stop_loss: Decimal | None
    take_profit: Decimal | None
    account_currency: str
    bid: Decimal | None
    ask: Decimal | None
    quote_timestamp: float | None
    point: Decimal
    tick_size: Decimal
    price_grid_origin: Decimal
    digits: int
    stops_level_points: int
    freeze_level_points: int
    freeze_basis: Literal["none", "current_sl", "candidate_sl", "both"] = "both"
    entry_commission: CostInput = CostInput("unavailable", None, None)
    fees_remaining: CostInput = CostInput("unavailable", None, None)
    swap_remaining: CostInput = CostInput("unavailable", None, None)
    exit_commission_per_lot: CostInput = CostInput("unavailable", None, None)
    exit_fees_per_lot: CostInput = CostInput("unavailable", None, None)
    maximum_quote_age_seconds: Decimal = Decimal("5")
    maximum_search_ticks: int = 100_000


class ProfitCalculator(Protocol):
    """Injected price-P/L calculator; this phase uses only deterministic fixtures."""

    def profit(
        self, *, action: Direction, symbol: str, volume: Decimal,
        price_open: Decimal, price_close: Decimal,
    ) -> Decimal | None:
        """Return account-currency price P/L, or None when unavailable."""


@dataclass(frozen=True, slots=True)
class LinearFixtureProfitCalculator:
    """Fictional linear P/L function for hand-checkable offline cases."""

    money_per_price_unit_per_lot: Decimal

    def profit(
        self, *, action: Direction, symbol: str, volume: Decimal,
        price_open: Decimal, price_close: Decimal,
    ) -> Decimal | None:
        del symbol
        if not all(value.is_finite() for value in (volume, price_open, price_close)):
            return None
        sign = Decimal("1") if action == "BUY" else Decimal("-1")
        return (price_close - price_open) * volume * self.money_per_price_unit_per_lot * sign


@dataclass(frozen=True, slots=True)
class BreakevenPlan:
    ticket: int
    eligible: bool
    target_price: Decimal | None
    estimated_net: Decimal | None
    reason: str | None
    already_protected: bool = False


@dataclass(frozen=True, slots=True)
class BasketPnlEstimate:
    side: Direction
    symbol: str
    currency: str
    current_price: Decimal
    current_net: Decimal
    total_volume: Decimal


def plan_breakeven(
    position: PositionSnapshot,
    fixture: BreakevenFixture,
    calculator: ProfitCalculator,
    *,
    now: float,
) -> BreakevenPlan:
    """Solve the first favorable nonnegative price tick and validate SL constraints."""

    reason = _validate_snapshot(position, fixture, now)
    if reason:
        return _ineligible(fixture.ticket, reason)
    costs = _cost_total(fixture)
    if isinstance(costs, str):
        return _ineligible(fixture.ticket, costs)

    tick = fixture.tick_size
    origin = fixture.price_grid_origin
    entry = fixture.entry_price
    units = (entry - origin) / tick
    initial_index = (
        units.to_integral_value(rounding=ROUND_CEILING)
        if fixture.direction == "BUY"
        else units.to_integral_value(rounding=ROUND_FLOOR)
    )
    initial = origin + initial_index * tick
    favorable_step = tick if fixture.direction == "BUY" else -tick
    prior_net: Decimal | None = None
    target: Decimal | None = None
    target_net: Decimal | None = None
    for index in range(fixture.maximum_search_ticks + 1):
        price = initial + favorable_step * index
        gross = calculator.profit(
            action=fixture.direction,
            symbol=fixture.symbol,
            volume=fixture.volume,
            price_open=fixture.entry_price,
            price_close=price,
        )
        if gross is None or not gross.is_finite():
            return _ineligible(fixture.ticket, "profit estimate unavailable")
        net = gross + costs
        if prior_net is not None and net < prior_net:
            return _ineligible(fixture.ticket, "profit estimate is non-monotonic")
        if net >= 0:
            target, target_net = price, net
            break
        prior_net = net
    if target is None or target_net is None:
        return _ineligible(fixture.ticket, "no nonnegative target within bounded search")

    # Existing equal/more-protective SL is a safe no-op, after validating current identity/costs.
    existing = fixture.stop_loss
    if existing is None:
        return _ineligible(fixture.ticket, "no existing SL; first-stop behavior is disabled")
    if fixture.direction == "BUY" and existing >= target:
        return BreakevenPlan(fixture.ticket, True, target, target_net, None, True)
    if fixture.direction == "SELL" and existing <= target:
        return BreakevenPlan(fixture.ticket, True, target, target_net, None, True)

    quote = fixture.bid if fixture.direction == "BUY" else fixture.ask
    assert quote is not None
    minimum_distance = Decimal(fixture.stops_level_points) * fixture.point
    if fixture.direction == "BUY":
        if target >= quote or quote - target < minimum_distance:
            return _ineligible(fixture.ticket, "target violates long Bid stop distance")
    elif target <= quote or target - quote < minimum_distance:
        return _ineligible(fixture.ticket, "target violates short Ask stop distance")

    freeze_distance = Decimal(fixture.freeze_level_points) * fixture.point
    if freeze_distance > 0 and fixture.freeze_basis != "none":
        reference = quote
        checked_prices: list[Decimal] = []
        if fixture.freeze_basis in {"current_sl", "both"}:
            checked_prices.append(existing)
        if fixture.freeze_basis in {"candidate_sl", "both"}:
            checked_prices.append(target)
        if any(abs(reference - price) <= freeze_distance for price in checked_prices):
            return _ineligible(fixture.ticket, "target is inside fixture freeze boundary")

    return BreakevenPlan(fixture.ticket, True, target, target_net, None)


def plan_entry_breakeven(
    position: PositionSnapshot,
    fixture: BreakevenFixture,
    *,
    now: float,
) -> BreakevenPlan:
    """Plan standalone BE NOW at the exact entry price, without cost adjustment."""

    reason = _validate_snapshot(position, fixture, now)
    if reason:
        return _ineligible(fixture.ticket, reason)
    units = (fixture.entry_price - fixture.price_grid_origin) / fixture.tick_size
    if units != units.to_integral_value():
        return _ineligible(fixture.ticket, "entry price is not on the configured tick grid")
    if fixture.stop_loss is None:
        return _ineligible(fixture.ticket, "no existing SL; first-stop behavior is disabled")
    target = fixture.entry_price
    already_protected = (
        fixture.stop_loss >= target if fixture.direction == "BUY" else fixture.stop_loss <= target
    )
    if already_protected:
        return BreakevenPlan(fixture.ticket, True, target, Decimal("0"), None, True)
    reason = _validate_stop_target(fixture, target)
    if reason:
        return _ineligible(fixture.ticket, reason)
    return BreakevenPlan(fixture.ticket, True, target, Decimal("0"), None)


def plan_explicit_stop(
    position: PositionSnapshot,
    fixture: BreakevenFixture,
    target: Decimal,
    *,
    now: float,
) -> BreakevenPlan:
    """Validate one explicit mock SL target without changing TP or weakening an SL."""

    reason = _validate_snapshot(position, fixture, now)
    if reason:
        return _ineligible(fixture.ticket, reason)
    if not target.is_finite() or target <= 0:
        return _ineligible(fixture.ticket, "requested SL price is invalid")
    if not position.entry_price.is_finite() or position.entry_price <= 0:
        return _ineligible(fixture.ticket, "position entry price is unavailable or invalid")
    if (position.direction == "BUY" and target >= position.entry_price) or (
        position.direction == "SELL" and target <= position.entry_price
    ):
        return _ineligible(
            fixture.ticket,
            f"requested SL must be strictly beyond entry price {position.entry_price}",
        )
    units = (target - fixture.price_grid_origin) / fixture.tick_size
    if units != units.to_integral_value():
        return _ineligible(fixture.ticket, "requested SL is not on the configured tick grid")
    existing = fixture.stop_loss
    if existing is not None:
        if existing == target:
            return BreakevenPlan(fixture.ticket, True, target, None, None, True)
        if (fixture.direction == "BUY" and target < existing) or (
            fixture.direction == "SELL" and target > existing
        ):
            return _ineligible(fixture.ticket, "requested SL would loosen existing stop")
    reason = _validate_stop_target(fixture, target)
    if reason:
        return _ineligible(fixture.ticket, reason)
    return BreakevenPlan(fixture.ticket, True, target, None, None)


def plan_basket_breakeven(
    positions: tuple[PositionSnapshot, ...],
    fixtures: tuple[BreakevenFixture | None, ...],
    calculator: ProfitCalculator,
    *,
    now: float,
) -> tuple[BreakevenPlan, ...]:
    """Solve one shared same-side target using aggregate fixture costs and P/L."""

    if not positions or len(positions) != len(fixtures):
        return tuple(_ineligible(position.ticket, "basket inputs are incomplete") for position in positions)
    if len({position.direction for position in positions}) != 1:
        return tuple(_ineligible(position.ticket, "both BUY and SELL positions are open") for position in positions)
    if any(fixture is None for fixture in fixtures):
        return tuple(_ineligible(position.ticket, "required basket cost or quote input is unavailable") for position in positions)
    typed_fixtures = tuple(fixture for fixture in fixtures if fixture is not None)
    direction = positions[0].direction
    currency = typed_fixtures[0].account_currency
    base_mark = typed_fixtures[0].bid if direction == "BUY" else typed_fixtures[0].ask
    if any(
        (fixture.bid if direction == "BUY" else fixture.ask) != base_mark
        for fixture in typed_fixtures
    ):
        return tuple(_ineligible(item.ticket, "mock liquidation quote differs across basket fixtures") for item in positions)
    total_costs = Decimal("0")
    for position, fixture in zip(positions, typed_fixtures):
        reason = _validate_snapshot(position, fixture, now)
        if reason:
            return tuple(_ineligible(item.ticket, f"ticket {position.ticket}: {reason}") for item in positions)
        if fixture.account_currency != currency:
            return tuple(_ineligible(item.ticket, "basket account currencies differ") for item in positions)
        costs = _cost_total(fixture)
        if isinstance(costs, str):
            return tuple(_ineligible(item.ticket, f"ticket {position.ticket}: {costs}") for item in positions)
        total_costs += costs
        if not total_costs.is_finite():
            return tuple(_ineligible(item.ticket, "aggregate basket costs are not finite") for item in positions)

    base = typed_fixtures[0]
    if any(
        fixture.tick_size != base.tick_size or fixture.price_grid_origin != base.price_grid_origin
        for fixture in typed_fixtures
    ):
        return tuple(_ineligible(item.ticket, "basket tick grids differ") for item in positions)
    current_price = base.bid if direction == "BUY" else base.ask
    assert current_price is not None
    units = (current_price - base.price_grid_origin) / base.tick_size
    if units != units.to_integral_value():
        return tuple(_ineligible(item.ticket, "current liquidation quote is not on the configured tick grid") for item in positions)

    # Search from the same fresh basket mark for every ticket ordering. When
    # current net is negative, move in the profitable direction until zero is
    # crossed. When it is positive, move against the position until below zero,
    # then select the adjacent tick on the nonnegative side of that crossing.
    current_gross = Decimal("0")
    for position in positions:
        value = calculator.profit(
            action=direction, symbol=position.symbol, volume=position.volume,
            price_open=position.entry_price, price_close=current_price,
        )
        if value is None or not value.is_finite():
            return tuple(_ineligible(item.ticket, "basket profit estimate unavailable") for item in positions)
        current_gross += value
    current_net = current_gross + total_costs
    if not current_gross.is_finite() or not current_net.is_finite():
        return tuple(_ineligible(item.ticket, "aggregate basket P/L is not finite") for item in positions)
    improves_net = (direction == "BUY" and current_net < 0) or (direction == "SELL" and current_net < 0)
    step = base.tick_size if (direction == "BUY") == improves_net else -base.tick_size
    previous_nonnegative: tuple[Decimal, Decimal] | None = None
    target: Decimal | None = None
    target_net: Decimal | None = None
    search_bound = min(fixture.maximum_search_ticks for fixture in typed_fixtures)
    for index in range(search_bound + 1):
        price = current_price + index * step
        if price <= 0:
            break
        gross = Decimal("0")
        for position, fixture in zip(positions, typed_fixtures):
            value = calculator.profit(
                action=direction, symbol=position.symbol, volume=position.volume,
                price_open=position.entry_price, price_close=price,
            )
            if value is None or not value.is_finite():
                return tuple(_ineligible(item.ticket, "basket profit estimate unavailable") for item in positions)
            gross += value
        net = gross + total_costs
        if not gross.is_finite() or not net.is_finite():
            return tuple(_ineligible(item.ticket, "aggregate basket P/L is not finite") for item in positions)
        if current_net < 0:
            if net < current_net:
                return tuple(_ineligible(item.ticket, "basket profit estimate is non-monotonic") for item in positions)
            if net >= 0:
                target, target_net = price, net
                break
        else:
            if net > current_net:
                return tuple(_ineligible(item.ticket, "basket profit estimate is non-monotonic") for item in positions)
            if net >= 0:
                previous_nonnegative = (price, net)
            else:
                if previous_nonnegative is not None:
                    target, target_net = previous_nonnegative
                break
        current_net = net
    if target is None or target_net is None:
        return tuple(_ineligible(item.ticket, "no shared nonnegative target within bounded search") for item in positions)

    plans: list[BreakevenPlan] = []
    for position, fixture in zip(positions, typed_fixtures):
        if fixture.stop_loss is None:
            return tuple(_ineligible(item.ticket, f"ticket {position.ticket}: no existing SL") for item in positions)
        already_protected = (
            fixture.stop_loss >= target if direction == "BUY" else fixture.stop_loss <= target
        )
        if not already_protected:
            reason = _validate_stop_target(fixture, target)
            if reason:
                return tuple(_ineligible(item.ticket, f"ticket {position.ticket}: {reason}") for item in positions)
        plans.append(BreakevenPlan(
            position.ticket, True, target, target_net, None, already_protected,
        ))
    return tuple(plans)


def _validate_stop_target(fixture: BreakevenFixture, target: Decimal) -> str | None:
    quote = fixture.bid if fixture.direction == "BUY" else fixture.ask
    assert quote is not None
    minimum_distance = Decimal(fixture.stops_level_points) * fixture.point
    if fixture.direction == "BUY":
        if target >= quote or quote - target < minimum_distance:
            return "target violates long Bid stop distance"
    elif target <= quote or target - quote < minimum_distance:
        return "target violates short Ask stop distance"
    freeze_distance = Decimal(fixture.freeze_level_points) * fixture.point
    if freeze_distance > 0 and fixture.freeze_basis != "none":
        checked_prices = []
        if fixture.freeze_basis in {"current_sl", "both"} and fixture.stop_loss is not None:
            checked_prices.append(fixture.stop_loss)
        if fixture.freeze_basis in {"candidate_sl", "both"}:
            checked_prices.append(target)
        if any(abs(quote - price) <= freeze_distance for price in checked_prices):
            return "target is inside fixture freeze boundary"
    return None


def _validate_snapshot(
    position: PositionSnapshot,
    fixture: BreakevenFixture,
    now: float,
) -> str | None:
    if (
        position.ticket != fixture.ticket
        or position.position_id != fixture.position_id
        or position.symbol != fixture.symbol
        or position.direction != fixture.direction
        or position.volume != fixture.volume
        or position.entry_price != fixture.entry_price
        or position.stop_loss != fixture.stop_loss
        or position.take_profit != fixture.take_profit
    ):
        return "position and breakeven fixture identity/state mismatch"
    if fixture.direction not in {"BUY", "SELL"} or not fixture.symbol:
        return "invalid symbol or position side"
    if not fixture.account_currency:
        return "account currency unavailable"
    if fixture.quote_timestamp is None or not math.isfinite(fixture.quote_timestamp):
        return "quote timestamp unavailable"
    if not math.isfinite(now):
        return "current clock value is invalid"
    if (
        not fixture.maximum_quote_age_seconds.is_finite()
        or fixture.maximum_quote_age_seconds <= 0
    ):
        return "maximum quote age is invalid"
    age = now - fixture.quote_timestamp
    if age < 0:
        return "quote timestamp is in the future"
    if age > float(fixture.maximum_quote_age_seconds):
        return "quote is stale"
    if fixture.bid is None or fixture.ask is None:
        return "quote unavailable"
    if (
        not fixture.bid.is_finite() or not fixture.ask.is_finite()
        or fixture.bid <= 0 or fixture.ask <= 0 or fixture.bid > fixture.ask
    ):
        return "quote is invalid or crossed"
    if (
        fixture.volume <= 0 or not fixture.volume.is_finite()
        or fixture.entry_price <= 0 or not fixture.entry_price.is_finite()
        or fixture.point <= 0 or not fixture.point.is_finite()
        or fixture.tick_size <= 0 or not fixture.tick_size.is_finite()
        or not fixture.price_grid_origin.is_finite()
        or fixture.digits < 0 or fixture.stops_level_points < 0
        or fixture.freeze_level_points < 0 or fixture.maximum_search_ticks <= 0
    ):
        return "symbol or position specifications are invalid"
    if fixture.freeze_basis not in {"none", "current_sl", "candidate_sl", "both"}:
        return "fixture freeze predicate is unavailable"
    return None


def _cost_total(fixture: BreakevenFixture) -> Decimal | str:
    total = Decimal("0")
    account_currency = fixture.account_currency
    inputs: tuple[tuple[CostName, CostInput], ...] = (
        ("entry_commission", fixture.entry_commission),
        ("fees_remaining", fixture.fees_remaining),
        ("swap_remaining", fixture.swap_remaining),
        ("exit_commission_per_lot", fixture.exit_commission_per_lot),
        ("exit_fees_per_lot", fixture.exit_fees_per_lot),
    )
    for name, item in inputs:
        if item.state == "unavailable":
            return f"required cost unavailable: {name}"
        if item.currency != account_currency:
            return f"cost currency mismatch: {name}"
        if item.amount is None or not item.amount.is_finite():
            return f"invalid cost amount: {name}"
        if item.state == "known_zero" and item.amount != 0:
            return f"known-zero cost is nonzero: {name}"
        if item.state == "known_nonzero" and item.amount == 0:
            return f"known-nonzero cost is zero: {name}"
        if item.state not in {"known_zero", "known_nonzero"}:
            return f"invalid cost state: {name}"
        amount = item.amount
        if name in {"exit_commission_per_lot", "exit_fees_per_lot"}:
            amount *= fixture.volume
        total += amount
        if not total.is_finite():
            return "aggregate estimated costs are outside supported finite range"
    return total


def estimate_basket_pnl(
    positions: tuple[PositionSnapshot, ...],
    fixtures: tuple[BreakevenFixture | None, ...],
    calculator: ProfitCalculator,
    *,
    now: float,
) -> tuple[BasketPnlEstimate | None, str | None]:
    """Estimate same-side basket P/L at its fresh liquidation quote, including mock costs."""

    if not positions:
        return None, "no exact-symbol positions are open"
    if len({position.direction for position in positions}) > 1:
        return None, "both BUY and SELL positions are open"
    if len(positions) != len(fixtures) or any(fixture is None for fixture in fixtures):
        return None, "breakeven cost or quote fixture unavailable"
    typed = tuple(fixture for fixture in fixtures if fixture is not None)
    side = positions[0].direction
    currency = typed[0].account_currency
    price = typed[0].bid if side == "BUY" else typed[0].ask
    total_costs = Decimal("0")
    total_volume = Decimal("0")
    gross = Decimal("0")
    for position, fixture in zip(positions, typed):
        reason = _validate_snapshot(position, fixture, now)
        if reason:
            return None, f"ticket {position.ticket}: {reason}"
        if fixture.account_currency != currency:
            return None, "basket account currencies differ"
        mark = fixture.bid if side == "BUY" else fixture.ask
        if mark != price:
            return None, "mock quote differs across basket fixtures"
        costs = _cost_total(fixture)
        if isinstance(costs, str):
            return None, f"ticket {position.ticket}: {costs}"
        estimate = calculator.profit(
            action=side, symbol=position.symbol, volume=position.volume,
            price_open=position.entry_price, price_close=price,
        )
        if estimate is None or not estimate.is_finite():
            return None, f"ticket {position.ticket}: price P/L estimate unavailable"
        total_costs += costs
        gross += estimate
        total_volume += position.volume
    total = gross + total_costs
    if not total.is_finite() or not total_costs.is_finite():
        return None, "aggregate basket estimate is not finite"
    return BasketPnlEstimate(side, positions[0].symbol, currency, price, total, total_volume), None


def estimate_stop_fill_pnl(
    positions: tuple[PositionSnapshot, ...],
    fixtures: tuple[BreakevenFixture | None, ...],
    calculator: ProfitCalculator,
    *,
    now: float,
) -> tuple[Decimal | None, str | None]:
    """Estimate P/L at each protected ticket's SL, including known fixture costs.

    Tickets without an SL are excluded by design; callers must report that scope.
    This is an estimate at stated stop prices and does not model gaps or fills.
    """

    if len(positions) != len(fixtures):
        return None, "stop-loss fixture inputs are incomplete"
    protected = tuple(
        (position, fixture) for position, fixture in zip(positions, fixtures)
        if position.stop_loss is not None
    )
    if not protected:
        return None, "no positions have a stop loss"
    currencies: set[str] = set()
    total = Decimal("0")
    for position, fixture in protected:
        if fixture is None:
            return None, f"ticket {position.ticket}: cost or quote inputs are unavailable"
        reason = _validate_snapshot(position, fixture, now)
        if reason:
            return None, f"ticket {position.ticket}: {reason}"
        costs = _cost_total(fixture)
        if isinstance(costs, str):
            return None, f"ticket {position.ticket}: {costs}"
        currencies.add(fixture.account_currency)
        assert position.stop_loss is not None
        gross = calculator.profit(
            action=position.direction, symbol=position.symbol, volume=position.volume,
            price_open=position.entry_price, price_close=position.stop_loss,
        )
        if gross is None or not gross.is_finite():
            return None, f"ticket {position.ticket}: stop-price profit estimate is unavailable"
        total += gross + costs
        if not total.is_finite():
            return None, "aggregate stop-fill estimate is not finite"
    if len(currencies) != 1:
        return None, "protected tickets use different account currencies"
    return total, None


def solve_basket_price_for_net(
    positions: tuple[PositionSnapshot, ...],
    fixtures: tuple[BreakevenFixture | None, ...],
    calculator: ProfitCalculator,
    target_net: Decimal,
    *,
    now: float,
) -> tuple[Decimal | None, BasketPnlEstimate | None, str | None]:
    """Find the first mock tick whose total net P/L reaches a requested amount."""

    estimate, reason = estimate_basket_pnl(positions, fixtures, calculator, now=now)
    if estimate is None:
        return None, None, reason
    if not target_net.is_finite():
        return None, estimate, "target P/L is not finite"
    typed = tuple(fixture for fixture in fixtures if fixture is not None)
    first = typed[0]
    current_units = (estimate.current_price - first.price_grid_origin) / first.tick_size
    if current_units != current_units.to_integral_value():
        return None, estimate, "current quote is not on the mock tick grid"
    price_increases = (
        (target_net > estimate.current_net and estimate.side == "BUY")
        or (target_net < estimate.current_net and estimate.side == "SELL")
    )
    price_step = first.tick_size if price_increases else -first.tick_size
    net_increases = (price_step > 0 and estimate.side == "BUY") or (price_step < 0 and estimate.side == "SELL")
    prior_net: Decimal | None = None
    increasing_along_path = (estimate.side == "BUY") == (price_step > 0)
    for index in range(min(fixture.maximum_search_ticks for fixture in typed) + 1):
        price = estimate.current_price + price_step * index
        if price <= 0:
            return None, estimate, "no positive valid price reaches the requested P/L"
        gross = Decimal("0")
        for position in positions:
            value = calculator.profit(
                action=estimate.side, symbol=position.symbol, volume=position.volume,
                price_open=position.entry_price, price_close=price,
            )
            if value is None or not value.is_finite():
                return None, estimate, f"ticket {position.ticket}: price P/L estimate unavailable"
            gross += value
        costs = sum((_cost_total(fixture) for fixture in typed), Decimal("0"))
        if not gross.is_finite() or not costs.is_finite():
            return None, estimate, "aggregate mock costs are not finite"
        net = gross + costs
        if not net.is_finite():
            return None, estimate, "aggregate mock P/L is not finite"
        if prior_net is not None and (
            (increasing_along_path and net < prior_net)
            or (not increasing_along_path and net > prior_net)
        ):
            return None, estimate, "basket profit estimate is non-monotonic"
        reached = net >= target_net if net_increases else net <= target_net
        if reached:
            return price, estimate, None
        prior_net = net
    return None, estimate, "no valid mock price reaches the requested P/L within the search bound"


def _ineligible(ticket: int, reason: str) -> BreakevenPlan:
    return BreakevenPlan(ticket, False, None, None, reason)
