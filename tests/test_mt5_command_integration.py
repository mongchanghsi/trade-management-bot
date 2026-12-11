from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from telegram import CallbackQuery, Chat, Message, MessageEntity, Update, User
from telegram.ext import ContextTypes

from trade_manager.close_recovery import CloseRecoveryJournal
from trade_manager.main import build_application
from trade_manager.mt5_execution import MT5TradeExecutor
from trade_manager.mt5_provider import WindowsMT5PositionProvider

from test_mt5_execution import FakeWriteBinding, _setup


class Capture:
    def __init__(self) -> None:
        self.messages: list[tuple[str, Any]] = []
        self.answers: list[str] = []


def _make_updates(app, monkeypatch):
    capture = Capture()

    async def reply(_message: Message, text: str, **kwargs: Any) -> None:
        capture.messages.append((text, kwargs.get("reply_markup")))

    async def answer(_query: CallbackQuery, text: str = "", **_kwargs: Any) -> None:
        capture.answers.append(text)

    monkeypatch.setattr(Message, "reply_text", reply)
    monkeypatch.setattr(CallbackQuery, "answer", answer)
    app.bot._bot_user = User(id=999, first_name="SyntheticBot", is_bot=True, username="syntheticbot")

    def command(text: str, update_id: int) -> Update:
        name = text.split()[0]
        message = Message(
            message_id=update_id, date=datetime.now(timezone.utc),
            chat=Chat(id=1, type="private"),
            from_user=User(id=1, first_name="Owner", is_bot=False), text=text,
            entities=[MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len(name))],
        )
        update = Update(update_id=update_id, message=message)
        update.set_bot(app.bot)
        message.set_bot(app.bot)
        return update

    def callback(data: str, update_id: int, *, user_id: int = 1, chat_id: int = 1) -> Update:
        message = Message(
            message_id=update_id, date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="private"),
            from_user=User(id=user_id, first_name="Owner", is_bot=False), text="preview",
        )
        query = CallbackQuery(
            id=f"q-{update_id}", from_user=User(id=user_id, first_name="Owner", is_bot=False),
            chat_instance="offline", message=message, data=data,
        )
        update = Update(update_id=update_id, callback_query=query)
        update.set_bot(app.bot)
        message.set_bot(app.bot)
        return update

    async def dispatch(update: Update) -> None:
        selected = next(
            (handler, result) for handler in app.handlers[0]
            if (result := handler.check_update(update)) is not None and result is not False
        )
        handler, result = selected
        context = ContextTypes.DEFAULT_TYPE.from_update(update, app)
        handler.collect_additional_context(context, update, app, result)
        await handler.handle_update(update, app, result, context)

    return capture, command, callback, dispatch


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command_text", "expected_action"),
    [
        ("/close_all", 1),
        ("/close_third", 1),
        ("/close_half", 1),
        ("/be_now", 6),
        ("/sl 2305", 6),
    ],
)
async def test_confirmed_uat_actions_use_normal_factory_and_dispatch_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command_text: str, expected_action: int,
) -> None:
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    calls = 0
    original = binding.positions_get

    def count_positions(*, symbol: str):
        nonlocal calls
        calls += 1
        return original(symbol=symbol)

    binding.positions_get = count_positions
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command(command_text, 1))
    assert capture.messages
    assert not binding.sent
    assert calls >= 1
    preview, markup = capture.messages[-1]
    assert "uat" in preview.lower()
    assert "98765" in preview
    approve = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(approve, 2))

    assert len(binding.sent) == 1
    assert binding.sent[0]["action"] == expected_action
    assert binding.sent[0]["position"] == 98765
    assert "VERIFIED" in capture.messages[-1][0]
    assert calls > 1
    assert not ({"TRADE_ACTION_PENDING", "position_by"} & binding.sent[0].keys())

    await dispatch(callback(approve, 3))
    assert len(binding.sent) == 1


@pytest.mark.asyncio
async def test_confirmed_uat_tp_batch_changes_only_previewed_ticket_and_preserves_sl(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command("/tp 2320 2330 2340", 1))
    preview, markup = capture.messages[-1]
    assert "SIMULATED" not in preview
    assert "98765" in preview and "SL 2300.0 unchanged" in preview
    assert binding.sent == []
    approve = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(approve, 2))

    assert len(binding.sent) == 1
    assert binding.sent[0]["action"] == binding.TRADE_ACTION_SLTP
    assert binding.sent[0]["position"] == 98765
    assert binding.sent[0]["sl"] == 2300.0
    assert binding.position.tp == 2320.0
    assert "TP VERIFIED" in capture.messages[-1][0]


@pytest.mark.asyncio
async def test_uat_preview_includes_manual_and_verified_ea_tickets_but_skips_ambiguous(
    tmp_path, monkeypatch,
):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    ea = replace_raw_position(binding.position, ticket=98766, identifier=45679,
                              reason=binding.POSITION_REASON_EXPERT, volume=0.50)
    ambiguous = replace_raw_position(binding.position, ticket=98767, identifier=45680,
                                      reason=99, volume=0.25)
    binding.extra_positions = [ea, ambiguous]
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command("/close_all", 1))
    preview, markup = capture.messages[-1]
    assert "Ticket 98765" in preview and "Ticket 98766" in preview
    assert "manual" in preview and "ea" in preview
    assert "Ticket 98767: skipped" in preview and "origin is ambiguous" in preview
    assert binding.sent == []
    approve = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(approve, 2))

    assert {item["position"] for item in binding.sent} == {98765, 98766}
    assert len(binding.sent) == 2
    assert "Ticket 98767" in capture.messages[-1][0]
    assert "VERIFIED" in capture.messages[-1][0]


@pytest.mark.asyncio
async def test_uat_stale_approval_wrong_account_and_production_default_send_nothing(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("/close_half", 1))
    _preview, markup = capture.messages[-1]
    approve = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    binding.position.volume = 0.75
    await dispatch(callback(approve, 2))
    assert binding.sent == []
    assert "invalidated" in capture.messages[-1][0].lower()

    # A separate one-use approval is consumed, but wrong identity prevents dispatch.
    binding.position.volume = 1.0
    journal2 = CloseRecoveryJournal(tmp_path / "journal2.json")
    provider2 = WindowsMT5PositionProvider(config, binding)
    executor2 = MT5TradeExecutor(config, provider2, binding, journal2, clock=lambda: 1000)
    app2 = build_application(config, provider2, recovery_journal=journal2, executor=executor2)
    capture2, command2, callback2, dispatch2 = _make_updates(app2, monkeypatch)
    await dispatch2(command2("/close_half", 3))
    approve2 = next(button.callback_data for row in capture2.messages[-1][1].inline_keyboard for button in row if button.text == "Confirm")
    binding.login = 654321
    await dispatch2(callback2(approve2, 4))
    assert binding.sent == []

    prod = replace(config, environment="prod", prod_writes_enabled=False)
    binding.login = prod.mt5_expected_login
    binding.trade_mode = binding.ACCOUNT_TRADE_MODE_REAL
    prod_provider = WindowsMT5PositionProvider(prod, binding)
    prod_journal = CloseRecoveryJournal(tmp_path / "prod-journal.json")
    app3 = build_application(prod, prod_provider, recovery_journal=prod_journal)
    capture3, command3, _callback3, dispatch3 = _make_updates(app3, monkeypatch)
    before = len(binding.sent)
    await dispatch3(command3("/close_half", 5))
    assert len(binding.sent) == before
    assert "writes are disabled" in capture3.messages[-1][0].lower()


@pytest.mark.asyncio
async def test_registered_uat_action_button_rechecks_authorization_then_requires_confirmation(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, _command, callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(callback("status-action:close_all", 1, user_id=2))
    assert binding.sent == []
    assert not capture.messages

    await dispatch(callback("status-action:close_all", 2))
    preview, markup = capture.messages[-1]
    assert "uat" in preview.lower() and "98765" in preview
    assert binding.sent == []
    approve = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(approve, 3))
    assert len(binding.sent) == 1
    assert "remaining 0 lots" in capture.messages[-1][0]


@pytest.mark.asyncio
async def test_uncertain_uat_close_halts_batch_and_journal_blocks_replay(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    extra = replace_raw_position(
        binding.position, ticket=98766, identifier=45679,
        reason=binding.POSITION_REASON_EXPERT, volume=0.5,
    )
    binding.extra_positions = [extra]
    original_send = binding.order_send

    def apply_then_lose_response(request):
        response = original_send(request)
        response.retcode = 999999  # A response that cannot establish the outcome.
        return response

    binding.order_send = apply_then_lose_response
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("/close_all", 1))
    _preview, markup = capture.messages[-1]
    approve = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(approve, 2))

    assert len(binding.sent) == 1
    assert binding.sent[0]["position"] == 98765
    result = capture.messages[-1][0]
    assert "UNCERTAIN" in result and "Ticket 98766: NOT PROCESSED" in result
    assert journal.block_message
    await dispatch(callback(approve, 3))
    await dispatch(command("/close_all", 4))
    assert len(binding.sent) == 1


def test_application_factory_rejects_executor_environment_mismatch_and_prod_off(tmp_path):
    config, provider, binding, _executor, journal = _setup(tmp_path)
    prod_on = replace(config, environment="prod", prod_writes_enabled=True)
    prod_on_provider = WindowsMT5PositionProvider(prod_on, binding)
    prod_executor = MT5TradeExecutor(prod_on, prod_on_provider, binding, journal)
    with pytest.raises(ValueError, match="executor must use|identity does not match"):
        build_application(config, provider, recovery_journal=journal, executor=prod_executor)

    prod_off = replace(config, environment="prod", prod_writes_enabled=False)
    prod_provider = WindowsMT5PositionProvider(prod_off, binding)
    prod_enabled_provider = WindowsMT5PositionProvider(prod_on, binding)
    prod_enabled_executor = MT5TradeExecutor(prod_on, prod_enabled_provider, binding, journal)
    prod_enabled_executor.provider = prod_provider
    prod_enabled_executor.config = prod_off
    with pytest.raises(ValueError, match="identity does not match|production writes are disabled"):
        build_application(prod_off, prod_provider, recovery_journal=journal, executor=prod_enabled_executor)


def test_application_factory_rejects_live_bound_provider_under_uat_identity(tmp_path):
    config, provider, binding, _executor, journal = _setup(tmp_path)
    live_config = replace(config, environment="prod", prod_writes_enabled=True)
    provider.config = live_config
    with pytest.raises(ValueError, match="provider identity"):
        MT5TradeExecutor(config, provider, binding, journal)
    assert binding.sent == []


def replace_raw_position(raw, **changes):
    from copy import copy

    result = copy(raw)
    for name, value in changes.items():
        setattr(result, name, value)
    return result

