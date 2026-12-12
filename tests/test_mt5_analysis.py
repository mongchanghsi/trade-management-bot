from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from datetime import datetime, timezone
import os
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any

import pytest
from telegram import Chat, Message, MessageEntity, Update, User
from telegram.ext import ContextTypes

from trade_manager.config import AppConfig
from trade_manager.main import build_application
from trade_manager.mt5_analysis import MT5AnalysisUnavailable, MT5BrokerAnalysis
from trade_manager.mt5_provider import WindowsMT5PositionProvider
from trade_manager.mt5_quote import MT5QuoteTimeError, validate_mt5_quote_time


class FakeAnalysisBinding:
    __version__ = "5.0.6231"
    ACCOUNT_TRADE_MODE_DEMO = 0
    ACCOUNT_TRADE_MODE_REAL = 2
    ACCOUNT_MARGIN_MODE_RETAIL_NETTING = 0
    ACCOUNT_MARGIN_MODE_EXCHANGE = 1
    ACCOUNT_MARGIN_MODE_RETAIL_HEDGING = 2
    ACCOUNT_STOPOUT_MODE_PERCENT = 0
    ACCOUNT_STOPOUT_MODE_MONEY = 1
    POSITION_TYPE_BUY = 0
    POSITION_TYPE_SELL = 1
    POSITION_REASON_CLIENT = 0
    POSITION_REASON_MOBILE = 1
    POSITION_REASON_WEB = 2
    POSITION_REASON_EXPERT = 3
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1

    def __init__(self, terminal: Path, data: Path) -> None:
        self.terminal = terminal
        self.data = data
        self.login = 123456
        self.server = "Fictional-Demo"
        self.trade_mode = self.ACCOUNT_TRADE_MODE_DEMO
        self.margin_mode = self.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING
        self.positions: Any = (self.position(),)
        self.orders: Any = ()
        self.symbol: Any = SimpleNamespace(name="XAUUSD.demo", trade_tick_size=0.01, point=0.01)
        self.tick: Any = SimpleNamespace(bid=2312.40, ask=2312.50, time=1000, time_msc=1_000_000)
        self.profit_result: Any = 21.5
        self.profit_calls: list[tuple[Any, ...]] = []
        self.calls: list[str] = []
        self.on_profit = None
        self.account = SimpleNamespace(
            login=self.login,
            server=self.server,
            trade_mode=self.trade_mode,
            margin_mode=self.margin_mode,
            currency="USD",
            equity=10020.0,
            margin=1000.0,
            margin_free=9020.0,
            margin_level=1002.0,
            margin_so_mode=self.ACCOUNT_STOPOUT_MODE_PERCENT,
            margin_so_call=50.0,
            margin_so_so=30.0,
        )

    @staticmethod
    def position(*, symbol: str = "XAUUSD.demo", ticket: int = 71001, side: int = 0):
        return SimpleNamespace(
            ticket=ticket,
            identifier=ticket + 1000,
            symbol=symbol,
            type=side,
            reason=FakeAnalysisBinding.POSITION_REASON_CLIENT,
            volume=0.10,
            price_open=2310.0,
            price_current=2312.4,
            sl=2300.0,
            tp=2325.0,
            profit=24.0,
            swap=-2.5,
        )

    def initialize(self, *_args: Any, **_kwargs: Any) -> bool:
        return True

    def shutdown(self) -> None:
        self.calls.append("shutdown")

    def terminal_info(self) -> Any:
        return SimpleNamespace(connected=True, path=str(self.terminal), data_path=str(self.data))

    def account_info(self) -> Any:
        self.calls.append("account_info")
        self.account.login = self.login
        self.account.server = self.server
        self.account.trade_mode = self.trade_mode
        self.account.margin_mode = self.margin_mode
        return self.account

    def version(self) -> tuple[int, int, str]:
        return 500, 5000, "fixture"

    def symbol_info(self, symbol: str) -> Any:
        self.calls.append("symbol_info")
        return self.symbol if self.symbol is not None and self.symbol.name == symbol else None

    def symbol_info_tick(self, symbol: str) -> Any:
        self.calls.append("symbol_info_tick")
        return self.tick if symbol == "XAUUSD.demo" else None

    def positions_get(self, *, symbol: str | None = None) -> Any:
        self.calls.append("positions_get_all" if symbol is None else "positions_get_symbol")
        if symbol is None:
            return self.positions
        if self.positions is None:
            return None
        return tuple(position for position in self.positions if position.symbol == symbol)

    def orders_get(self) -> Any:
        self.calls.append("orders_get")
        return self.orders

    def order_calc_profit(self, *args: Any) -> Any:
        self.calls.append("order_calc_profit")
        self.profit_calls.append(args)
        if self.on_profit is not None:
            self.on_profit(self)
        return self.profit_result(*args) if callable(self.profit_result) else self.profit_result

    def order_check(self, *_args: Any, **_kwargs: Any) -> Any:
        self.calls.append("order_check")
        raise AssertionError("read-only analysis must never call order_check")

    def order_send(self, *_args: Any, **_kwargs: Any) -> Any:
        self.calls.append("order_send")
        raise AssertionError("read-only analysis must never call order_send")


def _make_analysis(tmp_path: Path, *, environment: str = "uat"):
    terminal = tmp_path / "terminal"
    data = tmp_path / "data"
    config = AppConfig(
        bot_token="unused",
        allowed_user_ids=frozenset({1}),
        symbol="XAUUSD.demo",
        environment=environment,
        update_cursor_path=tmp_path / "cursor.json",
        log_path=tmp_path / "log",
        provider_mode="mt5-demo",
        mt5_terminal_exe=terminal / "terminal64.exe",
        mt5_expected_data_path=data,
        mt5_expected_login=123456,
        mt5_expected_server="Fictional-Demo",
        mt5_expected_account_mode="retail_hedging",
        mt5_expected_terminal_build=5000,
        mt5_expected_package_version="5.0.6231",
    )
    binding = FakeAnalysisBinding(terminal, data)
    provider = WindowsMT5PositionProvider(config, binding)
    analysis = MT5BrokerAnalysis(provider, clock=lambda: 1000.0)
    return analysis, provider, binding


def test_snapshot_maps_configured_symbol_and_reports_account_wide_exposure(tmp_path):
    analysis, _provider, binding = _make_analysis(tmp_path)
    binding.positions = (
        binding.position(),
        binding.position(symbol="EURUSD", ticket=71002),
    )
    binding.orders = (SimpleNamespace(ticket=91),)

    snapshot = analysis.read_snapshot()

    assert [position.ticket for position in snapshot.positions] == [71001]
    assert snapshot.bid == Decimal("2312.4")
    assert snapshot.ask == Decimal("2312.5")
    assert snapshot.tick_size == Decimal("0.01")
    assert snapshot.account_currency == "USD"
    assert snapshot.equity == Decimal("10020.0")
    assert snapshot.used_margin == Decimal("1000.0")
    assert snapshot.free_margin == Decimal("9020.0")
    assert snapshot.margin_level == Decimal("1002.0")
    assert snapshot.margin_call_mode == "percent"
    assert snapshot.margin_call_level == Decimal("50.0")
    assert snapshot.margin_stopout_level == Decimal("30.0")
    assert snapshot.other_position_count == 1
    assert snapshot.active_order_count == 1
    assert snapshot.risk_unavailable_reason == "the account has open positions outside the configured symbol"
    assert "order_send" not in binding.calls
    assert "order_check" not in binding.calls


def test_snapshot_distinguishes_genuine_empty_positions_from_unavailable(tmp_path):
    analysis, _provider, binding = _make_analysis(tmp_path)
    binding.positions = ()
    snapshot = analysis.read_snapshot()
    assert snapshot.positions == ()
    assert snapshot.other_position_count == 0

    binding.positions = None
    with pytest.raises(MT5AnalysisUnavailable, match="account-wide MT5 position read failed"):
        analysis.read_snapshot()


@pytest.mark.parametrize(
    ("tick", "expected"),
    [
        (SimpleNamespace(bid=2312.4, ask=2312.5, time=999, time_msc=999_750), Decimal("999.75")),
        (SimpleNamespace(bid=2312.4, ask=2312.5, time=1000, time_msc=0), Decimal("1000")),
    ],
)
def test_snapshot_normalizes_valid_milliseconds_and_seconds_fallback(tmp_path, tick, expected):
    analysis, _provider, binding = _make_analysis(tmp_path)
    binding.tick = tick
    snapshot = analysis.read_snapshot()
    assert snapshot.quote_time == expected
    assert snapshot.quote_age_seconds == Decimal("1000") - expected


def test_supplied_uat_timestamp_pair_uses_utc_by_default_and_scoped_120_minute_correction():
    tick = SimpleNamespace(
        time=1797016385,
        time_msc=1797016385175,
    )
    now = Decimal("1797009185.234787")

    with pytest.raises(MT5QuoteTimeError, match="future-dated"):
        validate_mt5_quote_time(
            tick, now_seconds=now, maximum_age_seconds=Decimal("5"),
        )

    corrected = validate_mt5_quote_time(
        tick, now_seconds=now, maximum_age_seconds=Decimal("5"),
        server_offset_minutes=120,
    )
    assert corrected.timestamp_seconds == Decimal("1797009185.175")
    assert corrected.age_seconds == Decimal("0.059787")
    assert corrected.raw_time_seconds == Decimal("1797016385")
    assert corrected.raw_time_milliseconds == Decimal("1797016385175")
    assert corrected.applied_server_offset_minutes == 120
    with pytest.raises(MT5QuoteTimeError, match="supported UAT correction"):
        validate_mt5_quote_time(
            tick, now_seconds=now, maximum_age_seconds=Decimal("5"),
            server_offset_minutes=60,
        )


def test_uat_offset_seconds_fallback_and_post_normalization_freshness_boundaries():
    now = Decimal("1797009185.234787")
    raw_seconds = Decimal("1797016385")
    accepted_seconds = SimpleNamespace(time=int(raw_seconds), time_msc=0)
    result = validate_mt5_quote_time(
        accepted_seconds, now_seconds=now, maximum_age_seconds=Decimal("5"),
        server_offset_minutes=120,
    )
    assert result.age_seconds == Decimal("0.234787")

    exact_boundary = SimpleNamespace(time=1797016374, time_msc=1797016374000)
    boundary_result = validate_mt5_quote_time(
        exact_boundary,
        now_seconds=Decimal("1797009179"),
        maximum_age_seconds=Decimal("5"),
        server_offset_minutes=120,
    )
    assert boundary_result.age_seconds == Decimal("5")

    for age, expected_reason in ((Decimal("6"), "stale"), (Decimal("-1"), "future-dated")):
        corrected_tick_seconds = Decimal("1797009185.234787") - age
        raw_tick_milliseconds = int((corrected_tick_seconds + Decimal("7200")) * 1000)
        tick = SimpleNamespace(
            time=raw_tick_milliseconds // 1000,
            time_msc=raw_tick_milliseconds,
        )
        with pytest.raises(MT5QuoteTimeError, match=expected_reason):
            validate_mt5_quote_time(
                tick,
                now_seconds=Decimal("1797009185.234787"),
                maximum_age_seconds=Decimal("5"),
                server_offset_minutes=120,
            )


def test_broker_analysis_uses_verified_uat_server_offset_for_shared_quote_snapshot(tmp_path):
    analysis, provider, binding = _make_analysis(tmp_path)
    provider.config = replace(
        provider.config,
        mt5_uat_tick_timestamp_offset_minutes=120,
        mt5_uat_tick_timestamp_offset_server="Fictional-Demo",
    )
    analysis.provider = provider
    analysis._clock = lambda: 1797009185.234787
    binding.tick = SimpleNamespace(
        bid=2312.4,
        ask=2312.5,
        time=1797016385,
        time_msc=1797016385175,
    )

    snapshot = analysis.read_snapshot()

    assert snapshot.quote_time == Decimal("1797009185.175")
    assert snapshot.quote_age_seconds == Decimal("0.059787")


def test_snapshot_timestamp_validation_is_independent_of_non_utc_host_timezone(tmp_path, monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("this host runtime does not expose tzset")
    previous = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "Pacific/Honolulu")
    time.tzset()
    try:
        analysis, _provider, binding = _make_analysis(tmp_path)
        binding.tick = SimpleNamespace(
            bid=2312.4, ask=2312.5, time=999, time_msc=999_750,
        )
        snapshot = analysis.read_snapshot()
        assert snapshot.quote_time == Decimal("999.75")
        assert snapshot.quote_age_seconds == Decimal("0.25")
    finally:
        if previous is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", previous)
        time.tzset()


@pytest.mark.parametrize(
    ("attribute", "value", "reason"),
    [
        ("orders", None, "account-wide MT5 active-order read failed"),
        ("tick", None, "current configured-symbol quote is unavailable"),
        ("symbol", None, "exact configured symbol specification is unavailable"),
    ],
)
def test_snapshot_requires_all_risk_and_quote_inputs(tmp_path, attribute, value, reason):
    analysis, _provider, binding = _make_analysis(tmp_path)
    setattr(binding, attribute, value)
    with pytest.raises(MT5AnalysisUnavailable, match=reason):
        analysis.read_snapshot()


def test_snapshot_rejects_wrong_account_before_exposure_reads(tmp_path):
    analysis, _provider, binding = _make_analysis(tmp_path)
    binding.login = 654321
    with pytest.raises(MT5AnalysisUnavailable, match="login mismatch"):
        analysis.read_snapshot()
    assert "positions_get_all" not in binding.calls
    assert "orders_get" not in binding.calls


def test_uat_timestamp_offset_rejects_wrong_verified_server_before_tick_read(tmp_path):
    analysis, provider, binding = _make_analysis(tmp_path)
    provider.config = replace(
        provider.config,
        mt5_uat_tick_timestamp_offset_minutes=120,
        mt5_uat_tick_timestamp_offset_server="Fictional-Demo",
    )
    analysis.provider = provider
    binding.server = "Other-Demo-Server"

    with pytest.raises(MT5AnalysisUnavailable, match="server mismatch"):
        analysis.read_snapshot()
    assert "symbol_info_tick" not in binding.calls


def test_calc_rechecks_identity_after_currency_read(tmp_path):
    analysis, _provider, binding = _make_analysis(tmp_path)
    position = analysis.read_snapshot().positions[0]
    original = binding.account_info
    calls = 0

    def change_account_after_currency_read():
        nonlocal calls
        calls += 1
        account = original()
        if calls == 3:
            binding.login += 1
        return account

    binding.account_info = change_account_after_currency_read
    with pytest.raises(MT5AnalysisUnavailable, match="changed during profit calculation|login mismatch"):
        analysis.estimate_position_pnl(position, Decimal("2315.25"))


def test_application_factory_rejects_broker_analysis_from_other_environment(tmp_path):
    uat_analysis, uat_provider, _ = _make_analysis(tmp_path / "uat", environment="uat")
    prod_analysis, _prod_provider, _ = _make_analysis(tmp_path / "prod", environment="prod")
    with pytest.raises(ValueError, match="broker analysis provider identity"):
        build_application(uat_provider.config, uat_provider, broker_analysis=prod_analysis)


@pytest.mark.parametrize(
    ("tick", "reason"),
    [
        (SimpleNamespace(bid=2312.4, ask=2312.5, time=994, time_msc=994_000), "stale"),
        (SimpleNamespace(bid=2312.4, ask=2312.5, time=1001, time_msc=1_001_000), "future-dated"),
    ],
)
def test_snapshot_rejects_stale_or_future_quotes(tmp_path, tick, reason):
    analysis, _provider, binding = _make_analysis(tmp_path)
    binding.tick = tick
    with pytest.raises(MT5AnalysisUnavailable, match=reason):
        analysis.read_snapshot()


def test_profit_estimate_uses_side_order_type_and_explicit_swap_only(tmp_path):
    analysis, _provider, binding = _make_analysis(tmp_path)
    position = analysis.read_snapshot().positions[0]
    estimate = analysis.estimate_position_pnl(position, Decimal("2320.00"))

    assert binding.profit_calls == [(
        binding.ORDER_TYPE_BUY,
        "XAUUSD.demo",
        0.1,
        2310.0,
        2320.0,
    )]
    assert estimate.price_pnl == Decimal("21.5")
    assert estimate.swap == Decimal("-2.5")
    assert estimate.total_with_known_costs == Decimal("19.0")
    assert estimate.commission is None
    assert "commission and fees are not included" in estimate.costs_note
    assert not {"order_send", "order_check"} & set(binding.calls)


def test_profit_estimate_rejects_unavailable_or_wrong_symbol_result(tmp_path):
    analysis, _provider, binding = _make_analysis(tmp_path)
    position = analysis.read_snapshot().positions[0]
    binding.profit_result = None
    with pytest.raises(MT5AnalysisUnavailable, match="returned no result"):
        analysis.estimate_position_pnl(position, Decimal("2320"))
    with pytest.raises(MT5AnalysisUnavailable, match="configured symbol"):
        analysis.estimate_position_pnl(replace(position, symbol="EURUSD"), Decimal("2320"))


@pytest.mark.asyncio
@pytest.mark.parametrize(("target", "expected"), [("50", "2315.25"), ("-20", "2308.25")])
@pytest.mark.parametrize("environment", ["uat", "prod"])
async def test_normal_application_factory_routes_uat_calc_to_broker_calculation(
    tmp_path, monkeypatch, target, expected, environment,
):
    analysis, provider, binding = _make_analysis(tmp_path, environment=environment)
    if environment == "prod":
        binding.trade_mode = binding.ACCOUNT_TRADE_MODE_REAL
    binding.profit_result = lambda action, _symbol, volume, opened, closed: (
        (closed - opened) * volume * 100 * (1 if action == binding.ORDER_TYPE_BUY else -1)
    )
    app = build_application(provider.config, provider, broker_analysis=analysis)
    app.bot._bot_user = User(id=999, first_name="Synthetic", is_bot=True, username="synthetic")
    messages: list[str] = []

    async def capture(_message: Message, text: str, **_kwargs: Any) -> None:
        messages.append(text)

    monkeypatch.setattr(Message, "reply_text", capture)
    text = f"/calc {target}"
    message = Message(
        message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=1, type="private"),
        from_user=User(id=1, first_name="Owner", is_bot=False), text=text,
        entities=[MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=5)],
    )
    update = Update(update_id=1, message=message)
    update.set_bot(app.bot)
    message.set_bot(app.bot)
    handler = next(
        item for item in app.handlers[0]
        if (check := item.check_update(update)) is not None and check is not False
    )
    check = handler.check_update(update)
    context = ContextTypes.DEFAULT_TYPE.from_update(update, app)
    handler.collect_additional_context(context, update, app, check)
    await handler.handle_update(update, app, check, context)

    assert expected in messages[0]
    assert "order_calc_profit" in binding.calls
    assert "price units" in messages[0]
    assert "known swap included, commission and fees excluded" in messages[0]
    assert not {"order_send", "order_check"} & set(binding.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command_text", "tick_time", "expected"),
    [
        ("/risk", 994, "quote is stale"),
        ("/calc 25", 994, "quote is stale"),
        ("/risk", 1001, "quote timestamp is future-dated"),
        ("/calc -25", 1001, "quote timestamp is future-dated"),
    ],
)
async def test_risk_and_calc_handlers_report_freshness_failures_distinctly(
    tmp_path, monkeypatch, command_text, tick_time, expected,
):
    analysis, provider, binding = _make_analysis(tmp_path)
    binding.tick = SimpleNamespace(
        bid=2312.4, ask=2312.5, time=tick_time, time_msc=tick_time * 1000,
    )
    app = build_application(provider.config, provider, broker_analysis=analysis)
    app.bot._bot_user = User(id=999, first_name="Synthetic", is_bot=True, username="synthetic")
    messages: list[str] = []

    async def capture(_message: Message, text: str, **_kwargs: Any) -> None:
        messages.append(text)

    monkeypatch.setattr(Message, "reply_text", capture)
    command_name = command_text.split()[0]
    message = Message(
        message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=1, type="private"),
        from_user=User(id=1, first_name="Owner", is_bot=False), text=command_text,
        entities=[MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len(command_name))],
    )
    update = Update(update_id=1, message=message)
    update.set_bot(app.bot)
    message.set_bot(app.bot)
    handler = next(
        item for item in app.handlers[0]
        if (check := item.check_update(update)) is not None and check is not False
    )
    check = handler.check_update(update)
    context = ContextTypes.DEFAULT_TYPE.from_update(update, app)
    handler.collect_additional_context(context, update, app, check)
    await handler.handle_update(update, app, check, context)

    assert messages[0].startswith("Unavailable —")
    assert expected in messages[0]
    assert "commission" not in messages[0]
    assert not {"order_send", "order_check"} & set(binding.calls)


@pytest.mark.asyncio
async def test_broker_calc_preserves_three_decimal_tick_precision(tmp_path, monkeypatch):
    analysis, provider, binding = _make_analysis(tmp_path)
    binding.symbol.trade_tick_size = 0.001
    binding.symbol.point = 0.001
    binding.profit_result = lambda action, _symbol, volume, opened, closed: (
        (closed - opened) * volume * 100 * (1 if action == binding.ORDER_TYPE_BUY else -1)
    )
    app = build_application(provider.config, provider, broker_analysis=analysis)
    app.bot._bot_user = User(id=999, first_name="Synthetic", is_bot=True, username="synthetic")
    messages: list[str] = []

    async def capture(_message: Message, text: str, **_kwargs: Any) -> None:
        messages.append(text)

    monkeypatch.setattr(Message, "reply_text", capture)
    message = Message(
        message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=1, type="private"),
        from_user=User(id=1, first_name="Owner", is_bot=False), text="/calc 50.01",
        entities=[MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=5)],
    )
    update = Update(update_id=1, message=message)
    update.set_bot(app.bot)
    message.set_bot(app.bot)
    handler = next(
        item for item in app.handlers[0]
        if (check := item.check_update(update)) is not None and check is not False
    )
    check = handler.check_update(update)
    context = ContextTypes.DEFAULT_TYPE.from_update(update, app)
    handler.collect_additional_context(context, update, app, check)
    await handler.handle_update(update, app, check, context)

    assert "2315.251" in messages[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("environment", ["uat", "prod"])
async def test_normal_application_factory_routes_risk_and_never_uses_mock(tmp_path, monkeypatch, environment):
    analysis, provider, binding = _make_analysis(tmp_path, environment=environment)
    if environment == "prod":
        binding.trade_mode = binding.ACCOUNT_TRADE_MODE_REAL
    app = build_application(provider.config, provider, broker_analysis=analysis)
    app.bot._bot_user = User(id=999, first_name="Synthetic", is_bot=True, username="synthetic")
    messages: list[str] = []

    async def capture(_message: Message, text: str, **_kwargs: Any) -> None:
        messages.append(text)

    monkeypatch.setattr(Message, "reply_text", capture)
    message = Message(
        message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=1, type="private"),
        from_user=User(id=1, first_name="Owner", is_bot=False), text="/risk",
        entities=[MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=5)],
    )
    update = Update(update_id=1, message=message)
    update.set_bot(app.bot)
    message.set_bot(app.bot)
    handler = next(
        item for item in app.handlers[0]
        if (check := item.check_update(update)) is not None and check is not False
    )
    check = handler.check_update(update)
    context = ContextTypes.DEFAULT_TYPE.from_update(update, app)
    handler.collect_additional_context(context, update, app, check)
    await handler.handle_update(update, app, check, context)
    assert "Margin level: 1002%" in messages[0]
    assert "Free margin: $9020.00" in messages[0]
    assert "Broker threshold: 30% of used margin" in messages[0]
    assert "Estimated stop-out: Unavailable" in messages[0]
    assert "Estimated margin call: Unavailable" in messages[0]
    assert "future used margin" in messages[0]
    assert "SIMULATED" not in messages[0]
    assert "orders_get" in binding.calls
    assert not {"order_send", "order_check"} & set(binding.calls)

    binding.positions = None
    messages.clear()
    await handler.handle_update(update, app, check, context)
    assert messages and messages[0].startswith("Unavailable —")


@pytest.mark.asyncio
async def test_status_keeps_positions_visible_when_only_broker_be_quote_is_stale(tmp_path, monkeypatch):
    analysis, provider, binding = _make_analysis(tmp_path)
    binding.tick = SimpleNamespace(
        bid=2312.4, ask=2312.5, time=994, time_msc=994_000,
    )
    app = build_application(provider.config, provider, broker_analysis=analysis)
    app.bot._bot_user = User(id=999, first_name="Synthetic", is_bot=True, username="synthetic")
    messages: list[str] = []

    async def capture(_message: Message, text: str, **_kwargs: Any) -> None:
        messages.append(text)

    monkeypatch.setattr(Message, "reply_text", capture)
    message = Message(
        message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=1, type="private"),
        from_user=User(id=1, first_name="Owner", is_bot=False), text="/status",
        entities=[MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=7)],
    )
    update = Update(update_id=1, message=message)
    update.set_bot(app.bot)
    message.set_bot(app.bot)
    handler = next(
        item for item in app.handlers[0]
        if (check := item.check_update(update)) is not None and check is not False
    )
    check = handler.check_update(update)
    context = ContextTypes.DEFAULT_TYPE.from_update(update, app)
    handler.collect_additional_context(context, update, app, check)
    await handler.handle_update(update, app, check, context)

    assert "1 BUY position on XAUUSD.demo" in messages[0]
    assert "Basket breakeven: unavailable (quote is stale)" in messages[0]
    assert "No open positions." not in messages[0]

    analysis._clock = lambda: float("nan")
    messages.clear()
    await handler.handle_update(update, app, check, context)
    assert "1 BUY position on XAUUSD.demo" in messages[0]
    assert "Basket breakeven: unavailable (quote freshness clock is unavailable)" in messages[0]


@pytest.mark.asyncio
async def test_broker_risk_mixed_sides_reports_account_facts_but_no_projection(tmp_path, monkeypatch):
    analysis, provider, binding = _make_analysis(tmp_path, environment="uat")
    sell = binding.position(ticket=71002, side=binding.POSITION_TYPE_SELL)
    binding.positions = (binding.position(), sell)
    app = build_application(provider.config, provider, broker_analysis=analysis)
    app.bot._bot_user = User(id=999, first_name="Synthetic", is_bot=True, username="synthetic")
    messages: list[str] = []

    async def capture(_message: Message, text: str, **_kwargs: Any) -> None:
        messages.append(text)

    monkeypatch.setattr(Message, "reply_text", capture)
    message = Message(
        message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=1, type="private"),
        from_user=User(id=1, first_name="Owner", is_bot=False), text="/risk",
        entities=[MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=5)],
    )
    update = Update(update_id=1, message=message)
    update.set_bot(app.bot)
    message.set_bot(app.bot)
    handler = next(item for item in app.handlers[0] if item.check_update(update))
    check = handler.check_update(update)
    context = ContextTypes.DEFAULT_TYPE.from_update(update, app)
    handler.collect_additional_context(context, update, app, check)
    await handler.handle_update(update, app, check, context)

    assert "2 Mixed BUY/SELL positions" in messages[0]
    assert "Margin level: 1002%" in messages[0]
    assert "Estimated stop-out: Unavailable (both BUY and SELL positions are open)" in messages[0]
    assert "Estimated margin call: Unavailable (both BUY and SELL positions are open)" in messages[0]
    assert not {"order_send", "order_check"} & set(binding.calls)


@pytest.mark.asyncio
async def test_broker_risk_does_not_substitute_margin_call_when_stopout_level_missing(tmp_path, monkeypatch):
    analysis, provider, binding = _make_analysis(tmp_path, environment="uat")
    del binding.account.margin_so_so
    app = build_application(provider.config, provider, broker_analysis=analysis)
    app.bot._bot_user = User(id=999, first_name="Synthetic", is_bot=True, username="synthetic")
    messages: list[str] = []

    async def capture(_message: Message, text: str, **_kwargs: Any) -> None:
        messages.append(text)

    monkeypatch.setattr(Message, "reply_text", capture)
    message = Message(
        message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=1, type="private"),
        from_user=User(id=1, first_name="Owner", is_bot=False), text="/risk",
        entities=[MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=5)],
    )
    update = Update(update_id=1, message=message)
    update.set_bot(app.bot)
    message.set_bot(app.bot)
    handler = next(item for item in app.handlers[0] if item.check_update(update))
    check = handler.check_update(update)
    context = ContextTypes.DEFAULT_TYPE.from_update(update, app)
    handler.collect_additional_context(context, update, app, check)
    await handler.handle_update(update, app, check, context)

    assert "Broker threshold: Unavailable (broker stop-out threshold is missing)" in messages[0]
    assert "Estimated margin call: Unavailable" in messages[0]
