from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import logging
from types import SimpleNamespace

import pytest
from telegram import CallbackQuery, Chat, Message, MessageEntity, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update, User
from telegram.ext import ContextTypes

from trade_manager.breakeven import BreakevenFixture, CostInput, LinearFixtureProfitCalculator
from trade_manager.config import AppConfig
from trade_manager.main import build_application, create_mock_runtime
from trade_manager.close_recovery import CloseRecoveryJournal
from trade_manager.mock_provider import MockPositionProvider
from trade_manager.models import PositionSnapshot, PositionProviderUnavailable
from trade_manager.mock_breakeven import MockBreakevenProvider, MockBreakevenStore
from trade_manager.polling import process_updates
from trade_manager.status import StatusHandler
from trade_manager.update_cursor import UpdateCursor, UpdateCursorError


class TelegramCapture:
    def __init__(self) -> None:
        self.messages: list[tuple[str, object | None]] = []
        self.answers: list[tuple[str, bool]] = []

    async def reply_text(self, message: Message, text: str, **kwargs: object) -> None:
        self.messages.append((text, kwargs.get("reply_markup")))

    async def answer(self, query: CallbackQuery, text: str = "", **kwargs: object) -> None:
        self.answers.append((text, bool(kwargs.get("show_alert", False))))


@pytest.fixture
def telegram_capture(monkeypatch: pytest.MonkeyPatch) -> TelegramCapture:
    capture = TelegramCapture()
    async def reply_text(message: Message, text: str, **kwargs: object) -> None:
        await capture.reply_text(message, text, **kwargs)

    async def answer(query: CallbackQuery, text: str = "", **kwargs: object) -> None:
        await capture.answer(query, text, **kwargs)

    monkeypatch.setattr(Message, "reply_text", reply_text)
    monkeypatch.setattr(CallbackQuery, "answer", answer)
    return capture


def make_config(
    *,
    allowed: frozenset[int] = frozenset({111}),
    symbol: str = "MOCK_GOLD",
    environment: str = "local-mock",
) -> AppConfig:
    return AppConfig(
        bot_token="123456:TEST_TOKEN_NOT_REAL",
        allowed_user_ids=allowed,
        symbol=symbol,
        environment=environment,
        update_cursor_path=__import__("pathlib").Path("unused-cursor.json"),
        log_path=__import__("pathlib").Path("unused-log.log"),
    )


def make_user(user_id: int) -> User:
    return User(id=user_id, first_name=f"User{user_id}", is_bot=False)


def make_message(*, user_id: int, chat_id: int, chat_type: str, text: str, message_id: int = 1) -> Message:
    entities = None
    if text.startswith("/"):
        command_length = len(text.split()[0])
        entities = [MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=command_length)]
    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type=chat_type),
        from_user=make_user(user_id),
        text=text,
        entities=entities,
    )


def make_command_update(*, update_id: int = 1, user_id: int = 111, chat_id: int = 111,
                        chat_type: str = "private", text: str = "/status") -> Update:
    return Update(
        update_id=update_id,
        message=make_message(
            user_id=user_id, chat_id=chat_id, chat_type=chat_type, text=text
        ),
    )


def make_callback_update(
    *,
    update_id: int,
    callback_data: str,
    user_id: int = 111,
    chat_id: int = 111,
    chat_type: str = "private",
) -> Update:
    query = CallbackQuery(
        id=f"callback-{update_id}",
        from_user=make_user(user_id),
        chat_instance=f"chat-instance-{chat_id}",
        message=make_message(
            user_id=111, chat_id=chat_id, chat_type=chat_type,
            text="confirmation prompt", message_id=update_id,
        ),
        data=callback_data,
    )
    return Update(update_id=update_id, callback_query=query)


def registered_handler(application, update: Update):
    for handler in application.handlers[0]:
        check_result = handler.check_update(update)
        if check_result is not None and check_result is not False:
            return handler, check_result
    raise AssertionError("No registered handler matched the synthetic update")


async def dispatch(application, update: Update) -> None:
    # PTB's command filters call Telegram-object shortcuts that require an
    # attached Bot, even though the synthetic updates never perform a request.
    update.set_bot(application.bot)
    if update.effective_message is not None:
        update.effective_message.set_bot(application.bot)
    if update.callback_query is not None and update.callback_query.message is not None:
        update.callback_query.message.set_bot(application.bot)
    handler, check_result = registered_handler(application, update)
    context = ContextTypes.DEFAULT_TYPE.from_update(update, application)
    handler.collect_additional_context(context, update, application, check_result)
    await handler.handle_update(update, application, check_result, context)


def sample_position(*, symbol: str = "MOCK_GOLD", ticket: int = 7,
                    commission: Decimal | None = Decimal("0.00"),
                    swap: Decimal | None = None) -> PositionSnapshot:
    return PositionSnapshot(
        ticket=ticket,
        symbol=symbol,
        direction="BUY",
        volume=Decimal("0.10"),
        entry_price=Decimal("2310.25"),
        current_price=Decimal("2312.50"),
        stop_loss=None,
        take_profit=Decimal("2320.00"),
        floating_pl=Decimal("0.00"),
        commission=commission,
        swap=swap,
    )


def summary_handler(
    positions: tuple[PositionSnapshot, ...], *, unavailable_cost: bool = False,
    missing_fixture_ticket: int | None = None,
    account_currency: str = "USD",
) -> StatusHandler:
    provider = MockPositionProvider(positions)
    zero = CostInput("known_zero", Decimal("0"), "USD")
    unavailable = CostInput("unavailable", None, None)
    fixtures = {}
    for position in positions:
        if position.ticket == missing_fixture_ticket:
            continue
        buy = position.direction == "BUY"
        fixtures[position.ticket] = BreakevenFixture(
            ticket=position.ticket,
            position_id=position.position_id,
            symbol=position.symbol,
            direction=position.direction,
            volume=position.volume,
            entry_price=position.entry_price,
            stop_loss=position.stop_loss,
            take_profit=position.take_profit,
            account_currency=account_currency,
            bid=position.current_price if buy else position.current_price - Decimal("0.01"),
            ask=position.current_price + Decimal("0.01") if buy else position.current_price,
            quote_timestamp=__import__("time").monotonic(),
            point=Decimal("0.01"),
            tick_size=Decimal("0.01"),
            price_grid_origin=Decimal("0"),
            digits=2,
            stops_level_points=0,
            freeze_level_points=0,
            entry_commission=unavailable if unavailable_cost else zero,
            fees_remaining=zero,
            swap_remaining=zero,
            exit_commission_per_lot=zero,
            exit_fees_per_lot=zero,
        )
    return StatusHandler(
        make_config(), provider,
        breakeven_provider=MockBreakevenProvider(MockBreakevenStore(fixtures)),
        profit_calculator=LinearFixtureProfitCalculator(Decimal("100")),
    )


def make_application(provider: MockPositionProvider, config: AppConfig | None = None):
    config = config or make_config()
    app = build_application(config, provider)
    # Avoid getMe/network initialization while allowing PTB's normal
    # CommandHandler check_update implementation to inspect /status commands.
    app.bot._bot_user = User(id=999, first_name="SyntheticBot", is_bot=True, username="syntheticbot")
    return app


@pytest.mark.asyncio
async def test_status_reads_immediately_once_and_filters_exact_symbol(telegram_capture):
    snapshots = [
        sample_position(ticket=7),
        sample_position(symbol="MOCK_GOLD.SIM", ticket=8),
    ]
    provider = MockPositionProvider(
        lambda call, _symbol: snapshots if call == 1 else [
            replace(sample_position(ticket=9), volume=Decimal("0.20"))
        ]
    )
    app = make_application(provider)
    await dispatch(app, make_command_update())
    text = telegram_capture.messages[-1][0]
    assert text == (
        "SIMULATED · ✅ 1 BUY position on MOCK_GOLD · 0.1 lots · Floating +$0.00\n"
        "Levels: SL — · TP1 2320 · TP2 — · TP3 —\n"
        "Basket breakeven: unavailable (cost or quote inputs are unavailable)"
    )
    assert "Ticket:" not in text
    assert "Current" not in text
    assert "Commission:" not in text
    assert "Swap:" not in text
    assert isinstance(telegram_capture.messages[-1][1], ReplyKeyboardRemove)
    assert provider.calls == ["MOCK_GOLD"]

    # A second command performs another fresh read without confirmation.
    await dispatch(app, make_command_update(update_id=2))
    assert "1 BUY position on MOCK_GOLD · 0.2 lots" in telegram_capture.messages[-1][0]
    assert "SIMULATED ·" in telegram_capture.messages[-1][0]
    assert provider.calls == ["MOCK_GOLD", "MOCK_GOLD"]


@pytest.mark.asyncio
async def test_default_mock_runtime_status_shows_three_positions_immediately(telegram_capture, tmp_path):
    cfg = replace(make_config(), mock_close_journal_path=tmp_path / "journal.json")
    provider, simulator, be_provider, calculator = create_mock_runtime(cfg)
    app = build_application(
        cfg, provider, simulator, CloseRecoveryJournal(cfg.mock_close_journal_path),
        be_provider, calculator,
    )
    app.bot._bot_user = User(id=999, first_name="SyntheticBot", is_bot=True, username="syntheticbot")
    await dispatch(app, make_command_update())
    text, markup = telegram_capture.messages[-1]
    assert isinstance(markup, ReplyKeyboardMarkup)
    assert markup.is_persistent is True and markup.resize_keyboard is True and markup.one_time_keyboard is False
    assert text.startswith("SIMULATED · ✅ 3 Mixed BUY/SELL positions on MOCK_GOLD · 0.75 lots ·")
    assert text.count("\n\n") == 0
    assert "Basket breakeven: unavailable (both BUY and SELL positions are open)" in text
    assert provider.calls == ["MOCK_GOLD"]
    first_markup = markup
    simulator_calls = simulator.calls.copy()
    await dispatch(app, make_command_update(update_id=2, text="/start"))
    assert telegram_capture.messages[-1][0] == text
    assert telegram_capture.messages[-1][1] == first_markup
    assert provider.calls == ["MOCK_GOLD", "MOCK_GOLD"]
    assert simulator.calls == simulator_calls == []


@pytest.mark.asyncio
async def test_help_lists_syntax_and_marks_unavailable_environment_features(telegram_capture, tmp_path):
    provider = MockPositionProvider([sample_position()])
    cfg = replace(make_config(), environment="uat", provider_mode="mt5-demo")
    app = make_application(provider, cfg)
    await dispatch(app, make_command_update(text="/help"))
    help_text = telegram_capture.messages[-1][0]
    for syntax in (
        "/start", "/status", "/help", "/settings", "/tp <price> [price ...]",
        "/sl <price>", "/risk", "/calc <signed_amount>", "/close_all",
        "/close_third", "/close_half", "/be_now", "/basket_be",
        "/close_30_be", "/close_half_be",
    ):
        assert syntax in help_text
    assert "/tp <price> [price ...] — Preview whole-ticket TP assignment; confirmation required. — Unavailable" in help_text
    assert "/start — Fresh position summary; action keyboard appears when enabled." in help_text

    prod = replace(cfg, environment="prod", prod_writes_enabled=False)
    prod_app = make_application(provider, prod)
    await dispatch(prod_app, make_command_update(text="/help", update_id=2))
    prod_help = telegram_capture.messages[-1][0]
    assert "/sl <price> — Preview a shared stop loss; confirmation required. — Unavailable" in prod_help
    assert "/close_all — Preview full close; confirmation required. — Unavailable" in prod_help


@pytest.mark.asyncio
async def test_start_rejects_unauthorized_users_and_non_mock_mode(telegram_capture):
    provider = MockPositionProvider([sample_position()])
    app = make_application(provider)
    await dispatch(app, make_command_update(text="/start", user_id=222, chat_id=222))
    assert "authorized user" in telegram_capture.messages[-1][0]
    assert isinstance(telegram_capture.messages[-1][1], ReplyKeyboardRemove)
    assert provider.calls == []

    config = make_config()
    config = __import__("dataclasses").replace(config, provider_mode="mt5-demo", environment="uat")
    app = make_application(provider, config)
    await dispatch(app, make_command_update(text="/start", update_id=2))
    assert "SIMULATED ·" in telegram_capture.messages[-1][0]
    assert isinstance(telegram_capture.messages[-1][1], ReplyKeyboardRemove)
    assert provider.calls == ["MOCK_GOLD"]


@pytest.mark.asyncio
async def test_empty_result_is_not_provider_unavailability(telegram_capture):
    provider = MockPositionProvider(())
    app = make_application(provider)
    await dispatch(app, make_command_update())
    assert telegram_capture.messages[-1][0] == (
        "SIMULATED · MOCK_GOLD · 0 positions\nNo open positions."
    )
    assert provider.calls == ["MOCK_GOLD"]


@pytest.mark.asyncio
async def test_provider_unavailability_is_distinct_from_empty(telegram_capture):
    provider = MockPositionProvider(unavailable=True)
    app = make_application(provider)
    await dispatch(app, make_command_update())
    text = telegram_capture.messages[-1][0]
    assert "unavailable" in text.lower()
    assert "No open positions" not in text
    assert provider.calls == ["MOCK_GOLD"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_id", "chat_id", "chat_type", "text"),
    [
        (222, 222, "private", "/status"),
        (111, -100123, "group", "/status"),
        (111, 111, "private", "/status extra"),
    ],
)
async def test_unauthorized_group_and_invalid_command_do_not_read(
    telegram_capture, user_id, chat_id, chat_type, text
):
    provider = MockPositionProvider([sample_position()])
    app = make_application(provider)
    await dispatch(app, make_command_update(
        user_id=user_id, chat_id=chat_id, chat_type=chat_type, text=text
    ))
    assert provider.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("callback_data", [
    "status:confirm:old-process-token",
    "status:cancel:old-process-token",
])
async def test_legacy_status_callbacks_are_expired_and_never_read(telegram_capture, callback_data):
    provider = MockPositionProvider([sample_position()])
    app = make_application(provider)
    await dispatch(app, make_callback_update(update_id=2, callback_data=callback_data))
    assert provider.calls == []
    assert "expired" in telegram_capture.answers[-1][0].lower()
    assert telegram_capture.messages == []


@pytest.mark.asyncio
async def test_status_audit_logs_exclude_position_details(telegram_capture, caplog):
    provider = MockPositionProvider([sample_position(ticket=987654)])
    app = make_application(provider)
    with caplog.at_level(logging.INFO, logger="trade_manager.status"):
        await dispatch(app, make_command_update())

    assert "event=status_requested" in caplog.text
    assert "event=status_result outcome=positions" in caplog.text
    assert "status_confirmed" not in caplog.text
    assert "987654" not in caplog.text
    assert "2310.25" not in caplog.text


class FakeApplication:
    def __init__(self) -> None:
        self.updates: list[int] = []

    async def process_update(self, update: Update) -> None:
        self.updates.append(update.update_id)


@pytest.mark.asyncio
async def test_update_cursor_rejects_replay_across_restart(tmp_path):
    path = tmp_path / "cursor.json"
    first_cursor = UpdateCursor(path)
    first_app = FakeApplication()
    await process_updates([Update(update_id=12)], first_app, first_cursor)
    restarted_cursor = UpdateCursor(path)
    restarted_app = FakeApplication()
    count = await process_updates([Update(update_id=12)], restarted_app, restarted_cursor)
    assert count == 0
    assert restarted_app.updates == []


@pytest.mark.asyncio
async def test_cursor_write_failure_prevents_handler_dispatch(tmp_path, monkeypatch):
    cursor = UpdateCursor(tmp_path / "cursor.json")
    app = FakeApplication()

    def fail_write(update_id: int) -> None:
        raise UpdateCursorError("cannot persist")

    monkeypatch.setattr(cursor, "_write", fail_write)
    with pytest.raises(UpdateCursorError):
        await process_updates([Update(update_id=1)], app, cursor)
    assert app.updates == []


def test_unavailable_optional_values_are_not_zero():
    provider = MockPositionProvider([sample_position(commission=None, swap=Decimal("0.00"))])
    app = make_application(provider)
    handler: StatusHandler = app.bot_data["status_handler"]
    text = handler._format_positions("MOCK_GOLD", provider.read_positions("MOCK_GOLD"))
    assert "Levels: SL — · TP1 2320 · TP2 — · TP3 —" in text
    assert "Floating +$0.00" in text
    assert "Commission:" not in text
    assert "Swap:" not in text


def test_compact_status_preserves_unavailable_and_zero_without_internal_fields():
    provider = MockPositionProvider([
        sample_position(ticket=11, commission=None, swap=Decimal("0.00")),
        sample_position(ticket=12),
    ])
    handler = make_application(provider).bot_data["status_handler"]
    positions = provider.read_positions("MOCK_GOLD")
    text = handler._format_positions("MOCK_GOLD", positions)
    assert text == (
        "SIMULATED · ✅ 2 BUY positions on MOCK_GOLD · 0.2 lots · Floating +$0.00\n"
        "Levels: SL — · TP1 2320 · TP2 — · TP3 —\n"
        "Basket breakeven: unavailable (cost or quote inputs are unavailable)"
    )
    assert positions[0].commission is None
    assert positions[0].swap == Decimal("0.00")
    for excluded in ("Ticket:", "Current price:", "Commission:", "Swap:"):
        assert excluded not in text


def test_basket_status_formats_buy_levels_cost_adjusted_be_and_signed_floating():
    positions = tuple(
        replace(
            sample_position(ticket=30 + index),
            volume=Decimal("0.10"),
            stop_loss=Decimal("2300.00"),
            take_profit=Decimal(level),
            floating_pl=Decimal("-38.97") if index == 0 else Decimal("0"),
        )
        for index, level in enumerate(("2320.00", "2330.00", "2340.00"))
    )
    text = summary_handler(positions)._format_positions("MOCK_GOLD", positions)
    assert "✅ 3 BUY positions on MOCK_GOLD · 0.3 lots · Floating −$38.97" in text
    assert "Levels: SL 2300 · TP1 2320 · TP2 2330 · TP3 2340" in text
    assert "Basket breakeven: 2310.25 (2.25 price units from Bid)" in text


def test_basket_status_sell_levels_are_sorted_from_nearest_to_farthest():
    positions = tuple(
        replace(
            sample_position(ticket=40 + index), direction="SELL",
            take_profit=Decimal(level), stop_loss=Decimal("2350"),
        )
        for index, level in enumerate(("2280", "2300", "2290"))
    )
    text = summary_handler(positions)._format_positions("MOCK_GOLD", positions)
    assert "✅ 3 SELL positions on MOCK_GOLD" in text
    assert "SL 2350 · TP1 2300 · TP2 2290 · TP3 2280" in text


def test_basket_status_mixed_sides_remains_visible_and_be_is_unavailable():
    positions = (
        replace(sample_position(ticket=51), stop_loss=Decimal("2300.00")),
        replace(sample_position(ticket=52), direction="SELL", take_profit=Decimal("2280")),
    )
    text = summary_handler(positions)._format_positions("MOCK_GOLD", positions)
    assert "2 Mixed BUY/SELL positions" in text
    assert "SL Mixed" in text
    assert "TP1 Mixed (2 active levels)" in text
    assert "Basket breakeven: unavailable (both BUY and SELL positions are open)" in text


def test_basket_status_empty_missing_stops_extra_targets_and_unavailable_costs():
    empty = summary_handler(())._format_positions("MOCK_GOLD", ())
    assert empty == "SIMULATED · MOCK_GOLD · 0 positions\nNo open positions."
    positions = tuple(
        replace(sample_position(ticket=60 + index), stop_loss=None, take_profit=Decimal(str(2320 + index)))
        for index in range(4)
    )
    text = summary_handler(positions)._format_positions("MOCK_GOLD", positions)
    assert "SL —" in text
    assert "TP1 Mixed (4 distinct levels)" in text
    unavailable = summary_handler((positions[0],), unavailable_cost=True)._format_positions("MOCK_GOLD", positions[:1])
    assert "Basket breakeven: unavailable" in unavailable


def test_status_currency_display_uses_usd_fallback_and_preserves_supplied_currency():
    usd_position = replace(sample_position(ticket=90), floating_pl=Decimal("-38.97"))
    usd_text = summary_handler((usd_position,))._format_positions("MOCK_GOLD", (usd_position,))
    assert "Floating −$38.97" in usd_text

    missing_position = replace(sample_position(ticket=91), floating_pl=Decimal("0.00"))
    missing_text = summary_handler(
        (missing_position,), missing_fixture_ticket=91,
    )._format_positions("MOCK_GOLD", (missing_position,))
    assert "Floating +$0.00" in missing_text
    assert "currency unavailable" not in missing_text

    eur_position = replace(sample_position(ticket=92), floating_pl=Decimal("1.25"))
    eur_text = summary_handler(
        (eur_position,), account_currency="EUR",
    )._format_positions("MOCK_GOLD", (eur_position,))
    assert "Floating +1.25 EUR" in eur_text


def test_broker_status_currency_is_account_scoped_when_market_values_change_between_reads():
    position = sample_position()
    changed_position = replace(position, current_price=Decimal("2312.51"), floating_pl=Decimal("0.01"))

    class AnalysisSnapshot:
        def read_snapshot(self):
            return SimpleNamespace(positions=(changed_position,), account_currency="USD")

    handler = StatusHandler(make_config(), MockPositionProvider((position,)), broker_analysis=AnalysisSnapshot())
    text = handler._format_positions(
        "MOCK_GOLD", (position,), broker_snapshot=AnalysisSnapshot().read_snapshot(),
    )
    assert "Floating +$0.00" in text
    assert "Basket breakeven: unavailable (broker commission/fee inputs are unavailable)" in text


def test_status_does_not_assign_fixture_currency_when_a_position_fixture_is_missing():
    positions = (sample_position(ticket=81), sample_position(ticket=82))
    text = summary_handler(positions, missing_fixture_ticket=82)._format_positions("MOCK_GOLD", positions)
    assert "Floating +$0.00" in text
    assert "Basket breakeven: unavailable" in text


def test_long_status_output_is_split_below_telegram_limit():
    from trade_manager.status import TELEGRAM_TEXT_LIMIT, _split_message

    chunks = _split_message("ticket\n" + ("x" * (TELEGRAM_TEXT_LIMIT + 100)))
    assert len(chunks) == 3
    assert all(len(chunk) <= TELEGRAM_TEXT_LIMIT for chunk in chunks)
    assert "".join(chunks) == "ticket\n" + ("x" * (TELEGRAM_TEXT_LIMIT + 100))


def test_environment_selects_multiple_fixture_only_for_local(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN_NOT_REAL")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "111")
    monkeypatch.setenv("TRADE_MANAGER_PROVIDER", "mock")
    monkeypatch.setenv("TRADE_MANAGER_ENVIRONMENT", "local")
    monkeypatch.delenv("TRADE_MANAGER_MOCK_SCENARIO", raising=False)
    config = AppConfig.from_environment()
    assert config.environment == "local"
    assert config.provider_mode == "mock"
    assert config.mock_scenario == "multiple"
    monkeypatch.setenv("TRADE_MANAGER_MOCK_SCENARIO", "single")
    assert AppConfig.from_environment().mock_scenario == "single"
    monkeypatch.setenv("TRADE_MANAGER_MOCK_SCENARIO", "multiple")
    assert AppConfig.from_environment().mock_scenario == "multiple"

    monkeypatch.setenv("TRADE_MANAGER_ENVIRONMENT", "uat")
    with pytest.raises(ValueError, match="conflicts with TRADE_MANAGER_ENVIRONMENT=uat"):
        AppConfig.from_environment()

