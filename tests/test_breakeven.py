from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from trade_manager.breakeven import (
    BreakevenFixture,
    CostInput,
    LinearFixtureProfitCalculator,
    plan_breakeven,
)
from trade_manager.models import PositionSnapshot


def cost(amount: str | None, *, state: str | None = None, currency: str = "USD") -> CostInput:
    if amount is None:
        return CostInput("unavailable", None, None)  # type: ignore[arg-type]
    value = Decimal(amount)
    return CostInput(state or ("known_zero" if value == 0 else "known_nonzero"), value, currency)  # type: ignore[arg-type]


def position(
    *, direction: str = "BUY", volume: str = "0.20", entry: str = "2300.00",
    stop: str | None = "2290.00", ticket: int = 41,
) -> PositionSnapshot:
    return PositionSnapshot(
        ticket=ticket,
        symbol="MOCK_GOLD",
        direction=direction,
        volume=Decimal(volume),
        entry_price=Decimal(entry),
        current_price=Decimal("2310.00"),
        stop_loss=Decimal(stop) if stop is not None else None,
        take_profit=Decimal("2350.00"),
        floating_pl=Decimal("0"),
        commission=None,
        swap=None,
        position_id=ticket + 1000,
        origin="manual",
    )


def fixture(pos: PositionSnapshot, **overrides: object) -> BreakevenFixture:
    args: dict[str, object] = {
        "ticket": pos.ticket,
        "position_id": pos.position_id,
        "symbol": pos.symbol,
        "direction": pos.direction,
        "volume": pos.volume,
        "entry_price": pos.entry_price,
        "stop_loss": pos.stop_loss,
        "take_profit": pos.take_profit,
        "account_currency": "USD",
        "bid": Decimal("2301.00") if pos.direction == "BUY" else Decimal("2299.50"),
        "ask": Decimal("2301.10") if pos.direction == "BUY" else Decimal("2299.50"),
        "quote_timestamp": 100.0,
        "point": Decimal("0.01"),
        "tick_size": Decimal("0.10"),
        "price_grid_origin": Decimal("0"),
        "digits": 2,
        "stops_level_points": 0,
        "freeze_level_points": 0,
        "entry_commission": cost("0"),
        "fees_remaining": cost("0"),
        "swap_remaining": cost("0"),
        "exit_commission_per_lot": cost("0"),
        "exit_fees_per_lot": cost("0"),
    }
    args.update(overrides)
    return BreakevenFixture(**args)  # type: ignore[arg-type]


def test_hand_calculated_long_example_rounds_up_and_rechecks_net():
    pos = position()
    inputs = fixture(
        pos,
        entry_commission=cost("-4"),
        fees_remaining=cost("-1"),
        swap_remaining=cost("0.5"),
        exit_commission_per_lot=cost("-20"),
        exit_fees_per_lot=cost("0"),
    )
    result = plan_breakeven(
        pos, inputs, LinearFixtureProfitCalculator(Decimal("100")), now=100
    )
    assert result.eligible
    assert result.target_price == Decimal("2300.50")
    assert result.estimated_net == Decimal("1.50")


def test_hand_calculated_short_example_rounds_down_and_rechecks_net():
    pos = position(direction="SELL", volume="0.10", stop="2310")
    inputs = fixture(
        pos,
        entry_commission=cost("-1"),
        fees_remaining=cost("-0.5"),
        swap_remaining=cost("-0.3"),
        exit_commission_per_lot=cost("-5"),
        exit_fees_per_lot=cost("0"),
    )
    result = plan_breakeven(
        pos, inputs, LinearFixtureProfitCalculator(Decimal("100")), now=100
    )
    assert result.eligible
    assert result.target_price == Decimal("2299.70")
    assert result.estimated_net == Decimal("0.70")


@pytest.mark.parametrize(
    "field",
    [
        "entry_commission", "fees_remaining", "swap_remaining",
        "exit_commission_per_lot", "exit_fees_per_lot",
    ],
)
def test_unavailable_cost_blocks_breakeven(field: str):
    pos = position()
    inputs = fixture(pos, **{field: cost(None)})
    result = plan_breakeven(pos, inputs, LinearFixtureProfitCalculator(Decimal("100")), now=100)
    assert not result.eligible
    assert field in (result.reason or "")


def test_known_zero_is_distinct_from_unavailable_and_different_currency_is_rejected():
    pos = position()
    calc = LinearFixtureProfitCalculator(Decimal("100"))
    known_zero = plan_breakeven(pos, fixture(pos), calc, now=100)
    missing = plan_breakeven(pos, fixture(pos, swap_remaining=cost(None)), calc, now=100)
    wrong_currency = plan_breakeven(
        pos, fixture(pos, swap_remaining=cost("-1", currency="EUR")), calc, now=100
    )
    assert known_zero.eligible and known_zero.target_price == pos.entry_price
    assert not missing.eligible and "unavailable" in (missing.reason or "")
    assert not wrong_currency.eligible and "currency mismatch" in (wrong_currency.reason or "")


@pytest.mark.parametrize(
    ("timestamp", "now", "expected_reason"),
    [(100.0, 105.0, None), (99.999, 105.0, "stale"), (105.1, 105.0, "future"), (None, 100.0, "timestamp")],
)
def test_quote_age_boundary_future_and_missing(timestamp, now, expected_reason):
    pos = position()
    result = plan_breakeven(
        pos,
        fixture(pos, quote_timestamp=timestamp),
        LinearFixtureProfitCalculator(Decimal("100")),
        now=now,
    )
    if expected_reason is None:
        assert result.eligible
    else:
        assert not result.eligible and expected_reason in (result.reason or "")


def test_no_sl_is_ineligible_and_more_protective_sl_is_a_noop():
    calc = LinearFixtureProfitCalculator(Decimal("100"))
    no_sl = position(stop=None)
    assert "no existing SL" in (plan_breakeven(no_sl, fixture(no_sl), calc, now=100).reason or "")
    long = position(stop="2301.00")
    long_plan = plan_breakeven(long, fixture(long), calc, now=100)
    assert long_plan.eligible and long_plan.already_protected
    short = position(direction="SELL", volume="0.10", stop="2299.00")
    short_plan = plan_breakeven(short, fixture(short), calc, now=100)
    assert short_plan.eligible and short_plan.already_protected


def test_stop_distance_and_fixture_freeze_constraints_block_candidate():
    pos = position()
    calc = LinearFixtureProfitCalculator(Decimal("100"))
    stop_distance = plan_breakeven(
        pos, fixture(pos, stops_level_points=101, point=Decimal("0.01")), calc, now=100
    )
    freeze = plan_breakeven(
        pos,
        fixture(pos, freeze_level_points=200, freeze_basis="candidate_sl"),
        calc,
        now=100,
    )
    assert not stop_distance.eligible and "stop distance" in (stop_distance.reason or "")
    assert not freeze.eligible and "freeze" in (freeze.reason or "")


def test_mock_stop_distance_boundary_accepts_equality_and_freeze_boundary_rejects_equality():
    pos = position()
    calc = LinearFixtureProfitCalculator(Decimal("100"))
    # Fixture convention: stop-level equality is accepted; one point less fails.
    at_stop_boundary = plan_breakeven(pos, fixture(pos, stops_level_points=100), calc, now=100)
    inside_stop_boundary = plan_breakeven(pos, fixture(pos, stops_level_points=101), calc, now=100)
    assert at_stop_boundary.eligible
    assert not inside_stop_boundary.eligible

    # Fixture convention: freeze equality is rejected; one point outside passes.
    at_freeze_boundary = plan_breakeven(
        pos, fixture(pos, freeze_level_points=100, freeze_basis="candidate_sl"), calc, now=100
    )
    outside_freeze_boundary = plan_breakeven(
        pos, fixture(pos, freeze_level_points=99, freeze_basis="candidate_sl"), calc, now=100
    )
    assert not at_freeze_boundary.eligible
    assert "freeze" in (at_freeze_boundary.reason or "")
    assert outside_freeze_boundary.eligible


def test_short_stop_distance_uses_ask_and_accepts_only_at_or_beyond_fixture_boundary():
    pos = position(direction="SELL", volume="0.10", stop="2310.00")
    calc = LinearFixtureProfitCalculator(Decimal("100"))
    at_boundary = plan_breakeven(
        pos, fixture(pos, stops_level_points=50), calc, now=100
    )
    inside_boundary = plan_breakeven(
        pos, fixture(pos, stops_level_points=51), calc, now=100
    )
    assert at_boundary.eligible
    assert not inside_boundary.eligible
    assert "short Ask" in (inside_boundary.reason or "")


@pytest.mark.parametrize(
    ("now", "max_age", "freeze_basis", "reason"),
    [
        (float("nan"), Decimal("5"), "none", "clock"),
        (100.0, Decimal("NaN"), "none", "maximum quote age"),
        (100.0, Decimal("0"), "none", "maximum quote age"),
        (100.0, Decimal("5"), "unknown", "freeze predicate"),
    ],
)
def test_invalid_runtime_clock_or_fixture_policy_fails_closed(now, max_age, freeze_basis, reason):
    pos = position()
    result = plan_breakeven(
        pos,
        fixture(pos, maximum_quote_age_seconds=max_age, freeze_basis=freeze_basis),
        LinearFixtureProfitCalculator(Decimal("100")),
        now=now,
    )
    assert not result.eligible
    assert reason in (result.reason or "")


def test_price_grid_origin_is_explicit_for_entry_between_ticks():
    pos = position(entry="2300.03")
    inputs = fixture(pos, tick_size=Decimal("0.10"), price_grid_origin=Decimal("0.05"))
    result = plan_breakeven(pos, inputs, LinearFixtureProfitCalculator(Decimal("100")), now=100)
    assert result.eligible
    assert result.target_price == Decimal("2300.05")


class NonMonotonicCalculator:
    def profit(self, *, action, symbol, volume, price_open, price_close):
        del action, symbol, volume, price_open
        return Decimal("0") if price_close == Decimal("2300.00") else Decimal("-1")


def test_non_monotonic_profit_calculator_fails_closed():
    pos = position()
    result = plan_breakeven(
        pos,
        fixture(pos, fees_remaining=cost("-1")),
        NonMonotonicCalculator(),
        now=100,
    )
    assert not result.eligible and "non-monotonic" in (result.reason or "")
