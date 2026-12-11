from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from telegram import Chat, Message, MessageEntity, Update, User
from telegram.ext import ContextTypes

from trade_manager.config import AppConfig
from trade_manager.main import build_application
from trade_manager.mt5_provider import WindowsMT5PositionProvider


class FakeStatusMT5Binding:
    __version__ = "5.0.6231"
    ACCOUNT_TRADE_MODE_DEMO = 0
    ACCOUNT_MARGIN_MODE_RETAIL_NETTING = 0
    ACCOUNT_MARGIN_MODE_EXCHANGE = 1
    ACCOUNT_MARGIN_MODE_RETAIL_HEDGING = 2
    POSITION_TYPE_BUY = 0
    POSITION_TYPE_SELL = 1
    POSITION_REASON_CLIENT = 0
    POSITION_REASON_MOBILE = 1
    POSITION_REASON_WEB = 2
    POSITION_REASON_EXPERT = 3

    def __init__(self, terminal_dir: Path, data_dir: Path, result: Any) -> None:
        self.terminal_dir = terminal_dir
        self.data_dir = data_dir
        self.result = result
        self.calls: list[str] = []
        self.position = SimpleNamespace(
            ticket=10101,
            identifier=20202,
            reason=self.POSITION_REASON_CLIENT,
            symbol="XAUUSD.demo",
            type=self.POSITION_TYPE_BUY,
            volume=0.10,
            price_open=2310.25,
            price_current=2312.50,
            sl=2300.0,
            tp=2320.0,
            profit=0.0,
            swap=0.0,
        )

    def initialize(self, _path: str, **_kwargs: Any) -> bool:
        self.calls.append("initialize")
        return True

    def shutdown(self) -> None:
        self.calls.append("shutdown")

    def terminal_info(self) -> Any:
        self.calls.append("terminal_info")
        return SimpleNamespace(connected=True, path=str(self.terminal_dir), data_path=str(self.data_dir))

    def account_info(self) -> Any:
        self.calls.append("account_info")
        return SimpleNamespace(
            login=123456,
            server="Fictional-Demo",
            trade_mode=self.ACCOUNT_TRADE_MODE_DEMO,
            margin_mode=self.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING,
        )

    def version(self) -> tuple[int, int, str]:
        self.calls.append("version")
        return (500, 5000, "fake")

    def symbol_info(self, symbol: str) -> Any:
        self.calls.append("symbol_info")
        return SimpleNamespace(name=symbol)

    def positions_get(self, *, symbol: str) -> Any:
        self.calls.append("positions_get")
        assert symbol == "XAUUSD.demo"
        return self.result


def _raw_position(binding: FakeStatusMT5Binding) -> Any:
    return binding.position


def _config(tmp_path: Path) -> AppConfig:
    terminal = tmp_path / "uat-terminal" / "terminal64.exe"
    return AppConfig(
        bot_token="123456:NOT_A_REAL_TOKEN",
        allowed_user_ids=frozenset({111}),
        symbol="XAUUSD.demo",
        environment="uat",
        update_cursor_path=tmp_path / "cursor.json",
        log_path=tmp_path / "uat.log",
        provider_mode="mt5-demo",
        mt5_terminal_exe=terminal,
        mt5_expected_data_path=tmp_path / "uat-data",
        mt5_expected_login=123456,
        mt5_expected_server="Fictional-Demo",
        mt5_expected_account_mode="retail_hedging",
        mt5_expected_terminal_build=5000,
        mt5_expected_package_version="5.0.6231",
        prod_writes_enabled=False,
    )


def _update(app, text: str = "/status") -> Update:
    message = Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=111, type="private"),
        from_user=User(id=111, first_name="Authorized", is_bot=False),
        text=text,
        entities=[MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len(text.split()[0]))],
    )
    update = Update(update_id=1, message=message)
    update.set_bot(app.bot)
    message.set_bot(app.bot)
    return update


async def _dispatch(app, update: Update) -> None:
    handler = next(handler for handler in app.handlers[0] if handler.check_update(update) is not None)
    check_result = handler.check_update(update)
    context = ContextTypes.DEFAULT_TYPE.from_update(update, app)
    handler.collect_additional_context(context, update, app, check_result)
    await handler.handle_update(update, app, check_result, context)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read_result", "expected_fragment"),
    [
        ("populated", "1 BUY position on XAUUSD.demo · 0.1 lots"),
        ("empty", "XAUUSD.demo · 0 positions"),
        ("failed", "Positions are unavailable"),
    ],
)
async def test_uat_status_uses_verified_mt5_read_without_executor_or_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read_result: str, expected_fragment: str,
) -> None:
    output: list[str] = []

    async def capture(_message: Message, text: str, **_kwargs: Any) -> None:
        output.append(text)

    monkeypatch.setattr(Message, "reply_text", capture)
    config = _config(tmp_path)
    terminal = config.mt5_terminal_exe.parent
    if read_result == "populated":
        raw: Any = (SimpleNamespace(
            ticket=10101, identifier=20202, reason=FakeStatusMT5Binding.POSITION_REASON_CLIENT,
            symbol=config.symbol, type=FakeStatusMT5Binding.POSITION_TYPE_BUY, volume=0.10,
            price_open=2310.25, price_current=2312.50, sl=2300.0, tp=2320.0, profit=0.0, swap=0.0,
        ),)
    elif read_result == "empty":
        raw = ()
    else:
        raw = None
    binding = FakeStatusMT5Binding(terminal, config.mt5_expected_data_path, raw)
    provider = WindowsMT5PositionProvider(config, binding)
    app = build_application(config, provider)
    app.bot._bot_user = User(id=999, first_name="SyntheticBot", is_bot=True, username="syntheticbot")

    await _dispatch(app, _update(app))

    assert len(output) == 1
    assert expected_fragment in output[0]
    assert "SIMULATED" not in output[0]
    assert binding.calls.count("positions_get") == 1
    assert app.bot_data["close_preview_handler"].executor is None
    assert "order_send" not in binding.calls
    assert "order_check" not in binding.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_sides", "expected_count"),
    [
        ("sell_only", ("SELL",), 1),
        ("mixed", ("BUY", "SELL"), 2),
        ("mobile_sell_and_desktop_buy", ("BUY", "SELL"), 2),
        ("missing_identifier", ("SELL",), 1),
        ("missing_origin_reason", ("SELL",), 1),
    ],
)
async def test_uat_status_displays_sell_positions_independent_of_write_eligibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_sides: tuple[str, ...],
    expected_count: int,
) -> None:
    output: list[str] = []

    async def capture(_message: Message, text: str, **_kwargs: Any) -> None:
        output.append(text)

    monkeypatch.setattr(Message, "reply_text", capture)
    config = _config(tmp_path)
    terminal = config.mt5_terminal_exe.parent
    sell = SimpleNamespace(
        ticket=30303, identifier=40404, reason=FakeStatusMT5Binding.POSITION_REASON_MOBILE,
        symbol=config.symbol, type=FakeStatusMT5Binding.POSITION_TYPE_SELL, volume=0.25,
        price_open=2315.0, price_current=2312.5, sl=2325.0, tp=2300.0, profit=0.0, swap=0.0,
    )
    desktop_buy = SimpleNamespace(
        ticket=50505, identifier=60606, reason=FakeStatusMT5Binding.POSITION_REASON_CLIENT,
        symbol=config.symbol, type=FakeStatusMT5Binding.POSITION_TYPE_BUY, volume=0.10,
        price_open=2310.0, price_current=2312.5, sl=2300.0, tp=2320.0, profit=1.0, swap=0.0,
    )
    ea_buy = SimpleNamespace(
        ticket=90909, identifier=10010, reason=FakeStatusMT5Binding.POSITION_REASON_EXPERT,
        symbol=config.symbol, type=FakeStatusMT5Binding.POSITION_TYPE_BUY, volume=0.10,
        price_open=2310.0, price_current=2312.5, sl=2300.0, tp=2320.0, profit=1.0, swap=0.0,
    )
    if case == "sell_only":
        raw: tuple[Any, ...] = (sell,)
    elif case == "mixed":
        raw = (ea_buy, sell)
    elif case == "mobile_sell_and_desktop_buy":
        raw = (desktop_buy, sell)
    elif case == "missing_identifier":
        # Stable identifier is write/reconciliation metadata, not a STATUS filter.
        raw = (SimpleNamespace(
            ticket=70707,
            reason=FakeStatusMT5Binding.POSITION_REASON_CLIENT,
            symbol=config.symbol, type=FakeStatusMT5Binding.POSITION_TYPE_SELL, volume=0.25,
            price_open=2315.0, price_current=2312.5, profit=0.0, swap=0.0,
        ),)
    else:
        # Unknown origin disables mutation eligibility but must remain visible in STATUS.
        raw = (SimpleNamespace(
            ticket=70707, identifier=80808,
            symbol=config.symbol, type=FakeStatusMT5Binding.POSITION_TYPE_SELL, volume=0.25,
            price_open=2315.0, price_current=2312.5, profit=0.0, swap=0.0,
        ),)
    binding = FakeStatusMT5Binding(terminal, config.mt5_expected_data_path, raw)
    provider = WindowsMT5PositionProvider(config, binding)
    app = build_application(config, provider)
    app.bot._bot_user = User(id=999, first_name="SyntheticBot", is_bot=True, username="syntheticbot")

    await _dispatch(app, _update(app))

    assert len(output) == 1
    if len(expected_sides) > 1:
        assert f"{expected_count} Mixed BUY/SELL positions on {config.symbol}" in output[0]
    else:
        side = expected_sides[0]
        count_label = "position" if expected_count == 1 else "positions"
        assert f"{expected_count} {side} {count_label} on {config.symbol}" in output[0]
    assert "SIMULATED" not in output[0]
    assert "No open positions." not in output[0]
    assert binding.calls.count("positions_get") == 1
    assert app.bot_data["close_preview_handler"].executor is None
    assert config.prod_writes_enabled is False

    positions = provider.read_positions(config.symbol)
    if case == "sell_only":
        assert positions[0].direction == "SELL"
        assert positions[0].origin == "manual"
    if case == "mobile_sell_and_desktop_buy":
        assert {(p.direction, p.origin) for p in positions} == {
            ("SELL", "manual"), ("BUY", "manual"),
        }
    if case == "missing_identifier":
        assert positions[0].position_id is None
        assert positions[0].origin == "manual"
    if case == "missing_origin_reason":
        assert positions[0].position_id == 80808
        assert positions[0].origin == "ambiguous"
