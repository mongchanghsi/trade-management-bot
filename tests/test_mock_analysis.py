from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from telegram import Chat, Message, MessageEntity, Update, User
from telegram.ext import ContextTypes

from trade_manager.breakeven import BreakevenFixture, CostInput, LinearFixtureProfitCalculator
from trade_manager.config import AppConfig
from trade_manager.main import build_application
from trade_manager.mock_analysis import DEFAULT_MOCK_ACCOUNT
from trade_manager.mock_breakeven import MockBreakevenProvider, MockBreakevenStore
from trade_manager.mock_provider import MockPositionProvider
from trade_manager.models import PositionSnapshot


class Capture:
    def __init__(self):
        self.messages = []


@pytest.fixture
def capture(monkeypatch):
    result = Capture()

    async def reply(message, text, **kwargs):
        result.messages.append(text)

    monkeypatch.setattr(Message, "reply_text", reply)
    return result


def position(ticket=7, side="BUY", entry="100", volume="1", price="101"):
    return PositionSnapshot(
        ticket=ticket, symbol="MOCK_GOLD", direction=side,
        volume=Decimal(volume), entry_price=Decimal(entry), current_price=Decimal(price),
        stop_loss=None, take_profit=None, floating_pl=Decimal("0"),
        commission=None, swap=None, position_id=ticket + 1000, origin="manual",
    )


def fixture_for(pos, *, now=None):
    current = time.monotonic() if now is None else now
    zero = CostInput("known_zero", Decimal("0"), "USD")
    if pos.direction == "BUY":
        bid, ask = Decimal(pos.current_price), Decimal(pos.current_price) + Decimal("0.01")
    else:
        bid, ask = Decimal(pos.current_price) - Decimal("0.01"), Decimal(pos.current_price)
    return BreakevenFixture(
        ticket=pos.ticket, position_id=pos.position_id, symbol=pos.symbol,
        direction=pos.direction, volume=pos.volume, entry_price=pos.entry_price,
        stop_loss=pos.stop_loss, take_profit=pos.take_profit, account_currency="USD",
        bid=bid, ask=ask, quote_timestamp=current, point=Decimal("0.01"),
        tick_size=Decimal("0.01"), price_grid_origin=Decimal("0"), digits=2,
        stops_level_points=0, freeze_level_points=0, freeze_basis="none",
        entry_commission=zero, fees_remaining=zero, swap_remaining=zero,
        exit_commission_per_lot=zero, exit_fees_per_lot=zero,
    )


def app_for(positions, *, unavailable=False):
    config = AppConfig(
        bot_token="123456:TEST_TOKEN_NOT_REAL", allowed_user_ids=frozenset({111}),
        symbol="MOCK_GOLD", environment="local-mock",
        update_cursor_path=Path("unused-cursor.json"), log_path=Path("unused.log"),
    )
    provider = MockPositionProvider(positions, unavailable=unavailable)
    store = MockBreakevenStore({pos.ticket: fixture_for(pos) for pos in positions})
    calculator = LinearFixtureProfitCalculator(Decimal("100"))
    app = build_application(config, provider, breakeven_provider=MockBreakevenProvider(store),
                            profit_calculator=calculator)
    app.bot._bot_user = User(id=999, first_name="SyntheticBot", is_bot=True, username="syntheticbot")
    return app, provider


def command(text, *, user_id=111, chat_id=111, chat_type="private", update_id=1):
    name = text.split()[0]
    message = Message(
        message_id=update_id, date=datetime.now(timezone.utc), chat=Chat(id=chat_id, type=chat_type),
        from_user=User(id=user_id, first_name="tester", is_bot=False), text=text,
        entities=[MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len(name))],
    )
    return Update(update_id=update_id, message=message)


async def dispatch(app, update):
    update.set_bot(app.bot)
    if update.effective_message is not None:
        update.effective_message.set_bot(app.bot)
    for handler in app.handlers[0]:
        check = handler.check_update(update)
        if check:
            context = ContextTypes.DEFAULT_TYPE.from_update(update, app)
            handler.collect_additional_context(context, update, app, check)
            await handler.handle_update(update, app, check, context)
            return
    raise AssertionError("no handler matched synthetic update")


@pytest.mark.asyncio
@pytest.mark.parametrize(("side", "target", "expected"), [("BUY", "200", "102.00"), ("SELL", "200", "98.00")])
async def test_calc_estimates_positive_target_for_inferred_side(capture, side, target, expected):
    pos = position(side=side, price="99" if side == "SELL" else "101")
    app, provider = app_for((pos,))
    await dispatch(app, command(f"/calc {target}"))
    text = capture.messages[-1]
    assert f"current P/L 100 USD; target P/L {target} USD; estimated price {expected}" in text
    assert "entry commission, fees, accrued swap, and fictional exit commission/fee tariffs" in text
    assert provider.calls == ["MOCK_GOLD"]


@pytest.mark.asyncio
async def test_calc_supports_negative_target_and_does_not_change_positions(capture):
    pos = position(price="99")
    app, provider = app_for((pos,))
    await dispatch(app, command("/calc -50"))
    assert "target P/L -50 USD; estimated price 99.50" in capture.messages[-1]
    assert provider._positions == (pos,)
    assert provider.calls == ["MOCK_GOLD"]


@pytest.mark.asyncio
async def test_calc_reports_target_already_met_and_missing_costs(capture):
    app, _provider = app_for((position(),))
    await dispatch(app, command("/calc -100"))
    assert "Target already met" in capture.messages[-1]
    handler = app.bot_data["mock_analysis_handler"]
    fixture = handler.breakeven_provider._store.read(7)
    handler.breakeven_provider._store._snapshots[7] = replace(
        fixture,
        entry_commission=CostInput("unavailable", None, None),
    )
    await dispatch(app, command("/calc 200", update_id=2))
    assert "Unavailable — ticket 7: required cost unavailable" in capture.messages[-1]


@pytest.mark.asyncio
async def test_calc_and_risk_reject_mixed_sides_without_picker(capture):
    app, provider = app_for((position(ticket=1), position(ticket=2, side="SELL")))
    await dispatch(app, command("/calc 20"))
    assert capture.messages[-1] == "Action could not be performed: both BUY and SELL positions are open."
    await dispatch(app, command("/risk", update_id=2))
    assert capture.messages[-1] == "Action could not be performed: both BUY and SELL positions are open."
    assert provider.calls == ["MOCK_GOLD", "MOCK_GOLD"]


@pytest.mark.asyncio
@pytest.mark.parametrize("command_text", ["/calc 10", "/risk"])
async def test_analysis_rejects_duplicate_tickets_without_estimating(capture, command_text):
    duplicated = position(ticket=7)
    app, provider = app_for((duplicated, duplicated))
    await dispatch(app, command(command_text))
    assert capture.messages[-1].startswith("Unavailable — duplicate position tickets")
    assert provider.calls == ["MOCK_GOLD"]


@pytest.mark.asyncio
async def test_calc_distinguishes_empty_and_unavailable_positions(capture):
    empty_app, empty_provider = app_for(())
    await dispatch(empty_app, command("/calc 10"))
    assert "No open positions" in capture.messages[-1]
    unavailable_app, unavailable_provider = app_for((), unavailable=True)
    await dispatch(unavailable_app, command("/risk"))
    assert capture.messages[-1] == "Positions are unavailable."
    assert empty_provider.calls == ["MOCK_GOLD"] and unavailable_provider.calls == ["MOCK_GOLD"]


@pytest.mark.asyncio
async def test_risk_reports_price_and_explicit_margin_call_assumptions(capture):
    app, _provider = app_for((position(),))
    await dispatch(app, command("/risk"))
    result = capture.messages[-1]
    assert "estimated margin-call price 96.00" in result
    assert "used margin 1000 USD, threshold 50% equity/used-margin" in result
    assert "other exposure is explicitly zero" in result
    assert "not a stop-out estimate" in result


@pytest.mark.asyncio
async def test_risk_missing_inputs_and_already_reached_threshold(capture):
    app, _provider = app_for((position(),))
    analysis = app.bot_data["mock_analysis_handler"]
    analysis.account = replace(DEFAULT_MOCK_ACCOUNT, used_margin=None)
    await dispatch(app, command("/risk"))
    assert "Unavailable — mock account snapshot has missing" in capture.messages[-1]
    analysis.account = replace(DEFAULT_MOCK_ACCOUNT, current_equity=Decimal("500"))
    await dispatch(app, command("/risk", update_id=2))
    assert "already at or beyond the margin-call threshold" in capture.messages[-1]
    assert "not a stop-out threshold" in capture.messages[-1]


@pytest.mark.asyncio
async def test_risk_declines_unmodeled_other_exposure(capture):
    app, _provider = app_for((position(),))
    handler = app.bot_data["mock_analysis_handler"]
    handler.account = replace(DEFAULT_MOCK_ACCOUNT, other_exposure_pnl=Decimal("1"))
    await dispatch(app, command("/risk"))
    assert "Unavailable — nonzero other exposure is outside the mock price model." == capture.messages[-1]


@pytest.mark.asyncio
async def test_analysis_commands_reject_unauthorized_and_group_without_reads(capture):
    app, provider = app_for((position(),))
    await dispatch(app, command("/calc 10", user_id=222, chat_id=222))
    await dispatch(app, command("/risk", chat_id=-100, chat_type="group", update_id=2))
    assert provider.calls == []
    assert len(capture.messages) == 2
