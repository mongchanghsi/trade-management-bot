from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import logging

import pytest
from telegram import CallbackQuery, Chat, Message, MessageEntity, Update, User
from telegram.ext import ContextTypes

from trade_manager.config import AppConfig
from trade_manager.main import build_application, create_mock_runtime
from trade_manager.mock_provider import MockPositionProvider
from trade_manager.models import PositionSnapshot, PositionProviderUnavailable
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
        if check_result is not None:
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
        "SIMULATED · MOCK_GOLD · 1 position\n\n"
        "BUY · 0.10 lots\n"
        "Entry: 2310.25\n"
        "SL: Unavailable · TP: 2320.00\n"
        "P/L: 0.00"
    )
    assert "Ticket:" not in text
    assert "Current" not in text
    assert "Commission:" not in text
    assert "Swap:" not in text
    assert telegram_capture.messages[-1][1] is None
    assert provider.calls == ["MOCK_GOLD"]

    # A second command performs another fresh read without confirmation.
    await dispatch(app, make_command_update(update_id=2))
    assert "BUY · 0.20 lots" in telegram_capture.messages[-1][0]
    assert "SIMULATED · MOCK_GOLD · 1 position" in telegram_capture.messages[-1][0]
    assert provider.calls == ["MOCK_GOLD", "MOCK_GOLD"]


@pytest.mark.asyncio
async def test_default_mock_runtime_status_shows_three_positions_immediately(telegram_capture):
    provider, _simulator, _be_provider, _calculator = create_mock_runtime(make_config())
    await dispatch(make_application(provider), make_command_update())
    text, markup = telegram_capture.messages[-1]
    assert markup is None
    assert text.startswith("SIMULATED · MOCK_GOLD · 3 positions\n\n")
    assert text.count("\n\n") == 3
    assert "BUY · 0.10 lots" in text
    assert "BUY · 0.25 lots" in text
    assert "SELL · 0.40 lots" in text
    assert provider.calls == ["MOCK_GOLD"]


@pytest.mark.asyncio
async def test_start_rejects_unauthorized_users_and_non_mock_mode(telegram_capture):
    provider = MockPositionProvider([sample_position()])
    app = make_application(provider)
    await dispatch(app, make_command_update(text="/start", user_id=222, chat_id=222))
    assert "authorized user" in telegram_capture.messages[-1][0]
    assert telegram_capture.messages[-1][1] is None
    assert provider.calls == []

    config = make_config()
    config = __import__("dataclasses").replace(config, provider_mode="mt5-demo", environment="uat")
    app = make_application(provider, config)
    await dispatch(app, make_command_update(text="/start", update_id=2))
    assert "unavailable in this environment" in telegram_capture.messages[-1][0]
    assert telegram_capture.messages[-1][1] is None
    assert provider.calls == []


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
    assert "SL: Unavailable · TP: 2320.00" in text
    assert "P/L: 0.00" in text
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
        "SIMULATED · MOCK_GOLD · 2 positions\n\n"
        "BUY · 0.10 lots\nEntry: 2310.25\nSL: Unavailable · TP: 2320.00\nP/L: 0.00\n\n"
        "BUY · 0.10 lots\nEntry: 2310.25\nSL: Unavailable · TP: 2320.00\nP/L: 0.00"
    )
    assert positions[0].commission is None
    assert positions[0].swap == Decimal("0.00")
    for excluded in ("Ticket:", "Current price:", "Commission:", "Swap:"):
        assert excluded not in text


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

