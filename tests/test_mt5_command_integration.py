from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from telegram import CallbackQuery, Chat, Message, MessageEntity, Update, User
from telegram.ext import ContextTypes

from trade_manager.close_recovery import CloseRecoveryJournal
from trade_manager.main import build_application
from trade_manager.mt5_execution import MT5TradeExecutor
from trade_manager.mt5_analysis import MT5BrokerAnalysis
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
async def test_uat_panel_shows_blocked_compound_actions_and_rejects_taps_without_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    analysis = MT5BrokerAnalysis(provider, clock=lambda: 1000)
    app = build_application(
        config, provider, recovery_journal=journal, executor=executor,
        broker_analysis=analysis,
    )
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command("/status", 1))
    _status_text, keyboard = capture.messages[-1]
    assert [[button.text for button in row] for row in keyboard.keyboard] == [
        ["CLOSE ALL", "CLOSE 1/3", "CLOSE 1/2"],
        ["BE NOW", "BASKET BE"],
        ["30% + BE", "50% + BE"],
        ["RISK"],
    ]

    for update_id, action in enumerate(("close_30_be", "close_half_be"), start=2):
        await dispatch(callback(f"status-action:{action}", update_id))
        assert "broker cost attribution" in capture.messages[-1][0]
        assert capture.messages[-1][1] is None
        assert not binding.sent


@pytest.mark.asyncio
async def test_confirmed_uat_tp_batch_changes_only_previewed_ticket_and_preserves_sl(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command("/tp 2320", 1))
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
@pytest.mark.parametrize(
    ("tick_time", "expected_fragment", "expected_age"),
    [
        (1000, "BATCH TP ASSIGNMENT PREVIEW", None),
        (994, "TP preview unavailable: the latest MT5 quote is stale or future-dated. No changes were sent.", "6"),
        (1001, "TP preview unavailable: the latest MT5 quote is stale or future-dated. No changes were sent.", "-1"),
    ],
)
async def test_uat_tp_handler_quote_freshness_gates_preview_and_logs_sanitized_timestamps(
    tmp_path, monkeypatch, caplog, tick_time, expected_fragment, expected_age,
):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    binding.symbol_info_tick = lambda _symbol: SimpleNamespace(
        bid=2312.5, ask=2312.6, time=tick_time, time_msc=tick_time * 1000,
    )
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, _callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command("/tp 2320", 1))
    response, markup = capture.messages[-1]
    assert expected_fragment in response
    assert binding.sent == []
    if expected_age is None:
        assert markup is not None
        assert "quote_age_seconds=" not in caplog.text
    else:
        assert markup is None
        assert f"quote_age_seconds={expected_age}" in caplog.text
        assert "tick_utc=" in caplog.text
        assert "current_utc=" in caplog.text
        assert "freshness_limit_seconds=5" in caplog.text
        assert "98765" not in caplog.text
        assert journal._data["commands"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command_text", "post_offset_age"),
    [
        ("/tp 2320", Decimal("6")),
        ("/tp 2320", Decimal("-1")),
        ("/sl 2305", Decimal("6")),
        ("/sl 2305", Decimal("-1")),
    ],
)
async def test_uat_tp_and_sl_keep_rejecting_quotes_stale_or_future_after_offset(
    tmp_path, monkeypatch, caplog, command_text, post_offset_age,
):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(
        config,
        user_settings_path=tmp_path / "settings.json",
        mt5_uat_tick_timestamp_offset_minutes=120,
        mt5_uat_tick_timestamp_offset_server=config.mt5_expected_server,
    )
    provider.config = config
    executor.config = config
    executor.provider = provider
    now = Decimal("1797009185.234787")
    raw_milliseconds = int((now - post_offset_age + Decimal("7200")) * 1000)
    binding.symbol_info_tick = lambda _symbol: SimpleNamespace(
        bid=2312.5,
        ask=2312.6,
        time=raw_milliseconds // 1000,
        time_msc=raw_milliseconds,
    )
    executor._clock = lambda: float(now)
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, _callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command(command_text, 1))

    response, markup = capture.messages[-1]
    if command_text.startswith("/tp"):
        assert response == "TP preview unavailable: the latest MT5 quote is stale or future-dated. No changes were sent."
    else:
        assert response.startswith("SL preview unavailable: fresh broker quote or stop constraints could not be verified.")
    assert markup is None
    assert binding.sent == []
    assert journal._data["commands"] == {}
    assert "tick_time_seconds=" in caplog.text
    assert "tick_time_msc=" in caplog.text
    assert "applied_server_offset_minutes=120" in caplog.text
    assert "normalized_tick_utc=" in caplog.text
    assert "signed_quote_age_seconds=" in caplog.text
    assert "98765" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("command_text", ["/tp 2320", "/sl 2305"])
async def test_uat_tp_and_sl_confirmed_writes_accept_the_supplied_fresh_timestamp_pair_after_offset(
    tmp_path, monkeypatch, command_text,
):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(
        config,
        user_settings_path=tmp_path / "settings.json",
        mt5_uat_tick_timestamp_offset_minutes=120,
        mt5_uat_tick_timestamp_offset_server=config.mt5_expected_server,
    )
    provider.config = config
    executor.config = config
    executor.provider = provider
    now = Decimal("1797009185.234787")
    binding.symbol_info_tick = lambda _symbol: SimpleNamespace(
        bid=2312.5,
        ask=2312.6,
        time=1797016385,
        time_msc=1797016385175,
    )
    executor._clock = lambda: float(now)
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command(command_text, 1))

    response, markup = capture.messages[-1]
    assert "preview" in response.lower()
    assert markup is not None
    assert binding.sent == []
    assert journal._data["commands"] == {}

    approve = next(
        button.callback_data for row in markup.inline_keyboard for button in row
        if button.text == "Confirm"
    )
    await dispatch(callback(approve, 2))

    assert len(binding.sent) == 1
    assert binding.sent[0]["action"] == binding.TRADE_ACTION_SLTP
    assert binding.sent[0]["position"] == 98765
    if command_text.startswith("/tp"):
        assert binding.sent[0]["tp"] == 2320.0
        assert binding.position.sl == 2300.0
    else:
        assert binding.sent[0]["sl"] == 2305.0
        assert binding.position.tp == 2320.0


@pytest.mark.asyncio
async def test_uat_tp_confirmation_rejects_quote_that_becomes_stale_after_offset(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(
        config,
        user_settings_path=tmp_path / "settings.json",
        mt5_uat_tick_timestamp_offset_minutes=120,
        mt5_uat_tick_timestamp_offset_server=config.mt5_expected_server,
    )
    provider.config = config
    executor.config = config
    executor.provider = provider
    now = Decimal("1797009185.234787")
    executor._clock = lambda: float(now)
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)

    binding.symbol_info_tick = lambda _symbol: SimpleNamespace(
        bid=2312.5, ask=2312.6, time=1797016385, time_msc=1797016385175,
    )
    await dispatch(command("/tp 2320", 1))
    _preview, markup = capture.messages[-1]
    assert markup is not None
    assert binding.sent == []

    # Corrected quote time is now six seconds old; the original approval cannot
    # dispatch through the unchanged five-second revalidation gate.
    binding.symbol_info_tick = lambda _symbol: SimpleNamespace(
        bid=2312.5, ask=2312.6, time=1797016379, time_msc=1797016379000,
    )
    approve = next(
        button.callback_data for row in markup.inline_keyboard for button in row
        if button.text == "Confirm"
    )
    await dispatch(callback(approve, 2))

    assert "TP confirmation unavailable: the latest MT5 quote is stale or future-dated. Nothing was sent." in capture.messages[-1][0]
    assert binding.sent == []
    assert journal._data["commands"] == {}


@pytest.mark.asyncio
async def test_uat_tp_confirmation_stale_quote_reports_nothing_sent_before_dispatch(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command("/tp 2320", 1))
    _preview, markup = capture.messages[-1]
    assert markup is not None
    binding.symbol_info_tick = lambda _symbol: SimpleNamespace(
        bid=2312.5, ask=2312.6, time=994, time_msc=994000,
    )
    approve = next(
        button.callback_data for row in markup.inline_keyboard for button in row
        if button.text == "Confirm"
    )
    await dispatch(callback(approve, 2))

    assert "TP confirmation unavailable: the latest MT5 quote is stale or future-dated. Nothing was sent." in capture.messages[-1][0]
    assert binding.sent == []
    assert journal._data["commands"] == {}


@pytest.mark.asyncio
async def test_uat_sl_stale_quote_returns_preview_failure_without_dispatch(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    binding.symbol_info_tick = lambda _symbol: SimpleNamespace(
        bid=2312.5, ask=2312.6, time=994, time_msc=994_000,
    )
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, _callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command("/sl 2305", 1))

    assert "SL preview unavailable: fresh broker quote or stop constraints could not be verified." in capture.messages[-1][0]
    assert capture.messages[-1][1] is None
    assert binding.sent == []
    assert journal._data["commands"] == {}


@pytest.mark.asyncio
async def test_uat_tp_rejects_non_finite_clock_without_preview_or_dispatch(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    executor._clock = lambda: float("nan")
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, _callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command("/tp 2320", 1))

    assert "TP preview unavailable" in capture.messages[-1][0]
    assert capture.messages[-1][1] is None
    assert binding.sent == []
    assert journal._data["commands"] == {}


def test_tick_milliseconds_prevent_false_stale_rejection_near_freshness_boundary(tmp_path):
    _config, _provider, binding, executor, _journal = _setup(tmp_path)
    executor._clock = lambda: 1000.2
    binding.symbol_info_tick = lambda _symbol: SimpleNamespace(
        bid=2312.5, ask=2312.6, time=995, time_msc=995900,
    )

    assert executor.validate_take_profit_context(
        "XAUUSD.demo", "BUY", Decimal("2320"),
    ) is None


@pytest.mark.asyncio
async def test_uat_sl_3730_one_buy_previews_then_updates_only_after_confirmation(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    binding.position.price_open = 3734.88
    binding.position.price_current = 3734.90
    binding.position.sl = 0.0
    binding.position.tp = 3740.00
    binding.symbol_info_tick = lambda _symbol: SimpleNamespace(bid=3734.90, ask=3735.00, time=1000)
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command("/sl 3730", 1))
    preview, markup = capture.messages[-1]
    assert "SL" in preview and "3730" in preview and "98765" in preview
    assert binding.sent == []

    def fail_unused_volume_metadata(*_args, **_kwargs):
        raise RuntimeError("volume metadata is irrelevant to SL")

    executor.volume_rules = fail_unused_volume_metadata
    approve = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(approve, 2))

    assert len(binding.sent) == 1
    assert binding.sent[0]["action"] == binding.TRADE_ACTION_SLTP
    assert binding.sent[0]["position"] == 98765
    assert binding.sent[0]["sl"] == 3730.0
    assert binding.sent[0]["tp"] == 3740.0
    assert "VERIFIED SL" in capture.messages[-1][0]


@pytest.mark.asyncio
async def test_uat_sl_confirmation_preflight_failure_does_not_leave_journal_blocked(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command("/sl 2305", 1))
    _preview, markup = capture.messages[-1]
    assert binding.sent == []
    original_validate = executor.validate_stop_context
    executor.validate_stop_context = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        RuntimeError("confirmation-time quote preflight failure")
    )
    approve = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(approve, 2))
    assert "fresh broker specifications or stop checks are unavailable" in capture.messages[-1][0]
    assert binding.sent == []
    assert journal.block_message is None
    assert journal._data["commands"] == {}

    executor.validate_stop_context = original_validate
    await dispatch(command("/sl 2305", 3))
    assert "current SL" in capture.messages[-1][0]
    assert capture.messages[-1][1] is not None
    assert binding.sent == []


@pytest.mark.asyncio
async def test_uat_sl_preflight_exception_returns_reply_and_never_dispatches(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider

    def fail_preflight(*_args, **_kwargs):
        raise RuntimeError("synthetic broker preflight fault")

    executor.validate_stop_context = fail_preflight
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, _callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("/sl 2305", 1))
    assert "SL preview unavailable" in capture.messages[-1][0]
    assert "No request was sent" in capture.messages[-1][0]
    assert binding.sent == []


@pytest.mark.asyncio
async def test_uat_sl_invalid_stop_and_disabled_writes_are_explicit(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, _callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("/sl 2400", 1))
    assert "No eligible positions" in capture.messages[-1][0]
    assert "entry price" in capture.messages[-1][0].lower()
    assert binding.sent == []

    prod = replace(config, environment="prod", prod_writes_enabled=False)
    provider.config = prod
    prod_provider = WindowsMT5PositionProvider(prod, binding)
    prod_app = build_application(prod, prod_provider, recovery_journal=journal)
    capture2, command2, _callback2, dispatch2 = _make_updates(prod_app, monkeypatch)
    await dispatch2(command2("/sl 2305", 2))
    assert "writes are disabled" in capture2.messages[-1][0].lower()
    assert binding.sent == []


@pytest.mark.asyncio
async def test_uat_sl_previews_and_confirms_all_eligible_tickets_preserving_each_tp(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    _add_uat_positions(binding, (0.30,))
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("/sl 2305", 1))
    preview, markup = capture.messages[-1]
    assert "Ticket 98765" in preview and "Ticket 98766" in preview
    assert binding.sent == []
    approve = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(approve, 2))
    assert {request["position"] for request in binding.sent} == {98765, 98766}
    assert len(binding.sent) == 2
    assert all(request["action"] == binding.TRADE_ACTION_SLTP for request in binding.sent)
    assert all(request["sl"] == 2305.0 for request in binding.sent)
    take_profit_by_ticket = {request["position"]: request["tp"] for request in binding.sent}
    assert take_profit_by_ticket == {98765: 2320.0, 98766: 2325.0}
    assert "VERIFIED SL" in capture.messages[-1][0]


def _add_uat_positions(binding, volumes):
    binding.extra_positions = [
        replace_raw_position(
            binding.position,
            ticket=98765 + index,
            identifier=45678 + index,
            volume=float(volume),
            price_open=2310.0 + index,
            price_current=2312.5,
            sl=2300.0,
            tp=2325.0,
        )
        for index, volume in enumerate(volumes, start=1)
    ]


def _set_entry_matrix(binding, side, entries, *, quote, initial_sl, initial_tp):
    kind = binding.POSITION_TYPE_BUY if side == "BUY" else binding.POSITION_TYPE_SELL
    rows = [
        replace_raw_position(
            binding.position,
            ticket=98765 + index,
            identifier=45678 + index,
            type=kind,
            volume=0.10,
            price_open=float(entry),
            price_current=float(quote),
            sl=float(initial_sl),
            tp=float(initial_tp),
        )
        for index, entry in enumerate(entries)
    ]
    binding.position, binding.extra_positions = rows[0], rows[1:]
    binding.symbol_info_tick = lambda _symbol: SimpleNamespace(
        bid=float(quote), ask=float(quote) + 0.1, time=1000, time_msc=1000000,
    )


async def _confirm_latest_batch(capture, callback, dispatch):
    preview, markup = capture.messages[-1]
    assert "BATCH TP ASSIGNMENT PREVIEW" in preview
    assert markup is not None
    confirm = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(confirm, 90))


@pytest.mark.asyncio
async def test_uat_tp_supports_one_target_for_one_position_and_two_positions(tmp_path, monkeypatch):
    for index, volumes in enumerate(((1.0,), (0.50, 0.30))):
        case_dir = tmp_path / str(index)
        case_dir.mkdir()
        config, provider, binding, executor, journal = _setup(case_dir)
        config = replace(config, user_settings_path=case_dir / "settings.json")
        provider.config = config
        executor.config = config
        executor.provider = provider
        if len(volumes) > 1:
            _add_uat_positions(binding, volumes[1:])
            binding.position.volume = volumes[0]
        app = build_application(config, provider, recovery_journal=journal, executor=executor)
        capture, command, callback, dispatch = _make_updates(app, monkeypatch)
        await dispatch(command("/tp 2320", 1))
        preview, _markup = capture.messages[-1]
        assert "TP1" in preview and "requested 100%" in preview
        assert binding.sent == []
        await _confirm_latest_batch(capture, callback, dispatch)
        expected_tickets = {98765} if len(volumes) == 1 else {98765, 98766}
        sent_tickets = {request["position"] for request in binding.sent}
        assert sent_tickets == expected_tickets
        assert len(binding.sent) == len(expected_tickets)
        assert all(request["sl"] == 2300.0 for request in binding.sent)
        assert all(request["tp"] == 2320.0 for request in binding.sent)


@pytest.mark.asyncio
async def test_uat_tp_two_targets_normalizes_saved_weights_and_stale_approval_is_rejected(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    binding.position.volume = 0.50
    _add_uat_positions(binding, (0.30,))
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("/tp 2320 2330", 1))
    preview, markup = capture.messages[-1]
    assert "TP1 62.5% · TP2 37.5%" in preview
    assert "requested 62.5%" in preview and "requested 37.5%" in preview
    token = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm").rsplit(":", 1)[1]
    plan = app.bot_data["tp_ladder_handler"]._batch_pending[token]
    assert plan.requested_volumes == (Decimal("0.500"), Decimal("0.300"))
    binding.position.volume = 0.40
    approve = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(approve, 2))
    assert binding.sent == []
    assert "confirmation rejected" in capture.messages[-1][0].lower()


@pytest.mark.asyncio
async def test_uat_tp_two_target_assignment_dispatches_only_after_confirmation(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    binding.position.volume = 0.50
    _add_uat_positions(binding, (0.30,))
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("/tp 2320 2330", 1))
    preview, markup = capture.messages[-1]
    assert "TP1 62.5% · TP2 37.5%" in preview
    assert binding.sent == []
    confirm = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(confirm, 2))
    assert len(binding.sent) == 2
    assert {request["position"] for request in binding.sent} == {98765, 98766}
    assert all(request["action"] == binding.TRADE_ACTION_SLTP for request in binding.sent)
    assert all(request["sl"] == 2300.0 for request in binding.sent)


@pytest.mark.asyncio
async def test_uat_tp_three_targets_use_saved_split_and_four_targets_use_equal_weights(tmp_path, monkeypatch):
    for index, (volumes, targets, expected_weights) in enumerate((
        ((0.50, 0.20, 0.30), ("2320", "2330", "2340"), ("50%", "20%", "30%")),
        ((0.10, 0.10, 0.10, 0.10), ("2320", "2330", "2340", "2350"), ("25%", "25%", "25%", "25%")),
    )):
        case_dir = tmp_path / str(index)
        case_dir.mkdir()
        config, provider, binding, executor, journal = _setup(case_dir)
        config = replace(config, user_settings_path=case_dir / "settings.json")
        provider.config = config
        executor.config = config
        executor.provider = provider
        binding.position.volume = volumes[0]
        _add_uat_positions(binding, volumes[1:])
        app = build_application(config, provider, recovery_journal=journal, executor=executor)
        handler = app.bot_data["tp_ladder_handler"]
        if len(targets) == 3:
            handler.settings.set(1, (50, 20, 30))
        capture, command, callback, dispatch = _make_updates(app, monkeypatch)
        await dispatch(command("/tp " + " ".join(targets), 1))
        preview, _markup = capture.messages[-1]
        for weight in expected_weights:
            assert weight in preview
        assert binding.sent == []
        await _confirm_latest_batch(capture, callback, dispatch)
        assert len(binding.sent) == len(targets)
        assert {request["position"] for request in binding.sent} == {
            98765 + offset for offset in range(len(targets))
        }


@pytest.mark.asyncio
async def test_uat_tp_rejects_too_many_targets_with_eligible_count(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    _add_uat_positions(binding, (0.30,))
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, _callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("/tp 2320 2330 2340", 1))
    assert "There are 2 eligible open positions" in capture.messages[-1][0]
    assert "valid open positions target prices" not in capture.messages[-1][0]
    assert capture.messages[-1][1] is None
    assert binding.sent == []


@pytest.mark.asyncio
async def test_uat_tp_ticket_opened_after_preview_stays_outside_approved_batch(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = config
    executor.config = config
    executor.provider = provider
    binding.position.volume = 0.50
    _add_uat_positions(binding, (0.30,))
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("/tp 2320", 1))
    _preview, markup = capture.messages[-1]
    assert binding.sent == []
    new_position = replace_raw_position(
        binding.position, ticket=98999, identifier=45999, volume=0.20,
        price_open=2311.0, price_current=2312.5, sl=2300.0, tp=2325.0,
    )
    binding.extra_positions.append(new_position)
    confirm = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(confirm, 2))
    assert {request["position"] for request in binding.sent} == {98765, 98766}
    assert all(request["tp"] == 2320.0 for request in binding.sent)
    assert new_position.tp == 2325.0


@pytest.mark.asyncio
async def test_uat_sl_3780_buy_entry_filter_and_skipped_tickets_receive_no_write(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = executor.config = config
    executor.provider = provider
    _set_entry_matrix(binding, "BUY", ("3785", "3790", "3795", "3800", "3780", "3775"),
                      quote="3790", initial_sl="3700", initial_tp="4000")
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("/sl 3780", 1))
    preview, markup = capture.messages[-1]
    assert "Ticket 98765 (BUY, entry 3785): current SL 3700 → proposed SL 3780" in preview
    assert "Ticket 98769 (BUY, entry 3780): skipped" in preview
    assert "Ticket 98770 (BUY, entry 3775): skipped" in preview
    assert binding.sent == []
    confirm = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(confirm, 2))
    assert {item["position"] for item in binding.sent} == {98765, 98766, 98767, 98768}
    assert all(item["sl"] == 3780.0 and item["tp"] == 4000.0 for item in binding.sent)


@pytest.mark.asyncio
async def test_uat_sl_3780_sell_mirrors_entry_filter(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = executor.config = config
    executor.provider = provider
    _set_entry_matrix(binding, "SELL", ("3775", "3770", "3765", "3760", "3780", "3785"),
                      quote="3769.9", initial_sl="3900", initial_tp="3500")
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("/sl 3780", 1))
    preview, markup = capture.messages[-1]
    assert "entry 3780): skipped" in preview and "entry 3785): skipped" in preview
    assert binding.sent == []
    confirm = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(confirm, 2))
    assert {item["position"] for item in binding.sent} == {98765, 98766, 98767, 98768}
    assert all(item["sl"] == 3780.0 and item["tp"] == 3500.0 for item in binding.sent)


@pytest.mark.asyncio
async def test_uat_tp_assignment_uses_valid_ticket_target_pairs_and_preserves_sl(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = executor.config = config
    executor.provider = provider
    _set_entry_matrix(binding, "BUY", ("3770", "3785", "3790", "3795"),
                      quote="3770", initial_sl="3600", initial_tp="4000")
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("/tp 3780 3790", 1))
    preview, markup = capture.messages[-1]
    assert "Ticket 98767 (entry 3790.0): TP1: BUY TP targets must be strictly above entry price" in preview
    assert "Ticket 98768 (entry 3795.0)" in preview
    assert binding.sent == []
    confirm = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(confirm, 2))
    assert {item["position"] for item in binding.sent} == {98765, 98766}
    assert {item["position"]: item["tp"] for item in binding.sent} == {98765: 3780.0, 98766: 3790.0}
    assert all(item["sl"] == 3600.0 for item in binding.sent)


@pytest.mark.asyncio
async def test_uat_tp_sell_entry_direction_equality_and_no_valid_coverage(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = executor.config = config
    executor.provider = provider
    _set_entry_matrix(binding, "SELL", ("3790", "3780", "3775"),
                      quote="3790", initial_sl="4000", initial_tp="3500")
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("/tp 3780", 1))
    preview, markup = capture.messages[-1]
    assert "Ticket 98766 (entry 3780.0): TP1: SELL TP targets must be strictly below entry price" in preview
    assert "Ticket 98767 (entry 3775.0): TP1: SELL TP targets must be strictly below entry price" in preview
    assert binding.sent == []
    confirm = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(callback(confirm, 2))
    assert [item["position"] for item in binding.sent] == [98765]

    case_dir = tmp_path / "no-cover"
    case_dir.mkdir()
    config, provider, binding, executor, journal = _setup(case_dir)
    config = replace(config, user_settings_path=case_dir / "settings.json")
    provider.config = executor.config = config
    executor.provider = provider
    _set_entry_matrix(binding, "BUY", ("3785", "3790", "3795"),
                      quote="3770", initial_sl="3600", initial_tp="4000")
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, _callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("/tp 3780 3790", 3))
    assert "cannot cover every requested target" in capture.messages[-1][0]
    assert "Use fewer targets or different prices" in capture.messages[-1][0]
    assert binding.sent == []


@pytest.mark.asyncio
async def test_uat_sl_entry_change_after_preview_invalidates_confirmation(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = executor.config = config
    executor.provider = provider
    binding.position.price_open = 2320.0
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command("/sl 2305", 1))
    confirmation = next(
        button.callback_data for row in capture.messages[-1][1].inline_keyboard
        for button in row if button.text == "Confirm"
    )
    assert binding.sent == []
    binding.position.price_open = 2300.0
    await dispatch(callback(confirmation, 2))

    assert binding.sent == []
    assert "entry" in capture.messages[-1][0].lower()
    assert "invalidated" in capture.messages[-1][0].lower()
    assert "no request was sent" in capture.messages[-1][0].lower()


@pytest.mark.asyncio
async def test_uat_tp_entry_change_after_preview_invalidates_confirmation(tmp_path, monkeypatch):
    config, provider, binding, executor, journal = _setup(tmp_path)
    config = replace(config, user_settings_path=tmp_path / "settings.json")
    provider.config = executor.config = config
    executor.provider = provider
    app = build_application(config, provider, recovery_journal=journal, executor=executor)
    capture, command, callback, dispatch = _make_updates(app, monkeypatch)

    await dispatch(command("/tp 2325", 1))
    confirmation = next(
        button.callback_data for row in capture.messages[-1][1].inline_keyboard
        for button in row if button.text == "Confirm"
    )
    assert binding.sent == []
    binding.position.price_open = 2330.0
    await dispatch(callback(confirmation, 2))

    assert binding.sent == []
    assert "entry" in capture.messages[-1][0].lower()
    assert "rejected" in capture.messages[-1][0].lower()
    assert "nothing was sent" in capture.messages[-1][0].lower()


@pytest.mark.asyncio
async def test_uat_reply_action_when_executor_unavailable_replies_without_read_or_write(tmp_path, monkeypatch):
    config, provider, binding, _executor, journal = _setup(tmp_path)
    reads = 0
    original_positions_get = binding.positions_get

    def count_positions_get(*, symbol: str):
        nonlocal reads
        reads += 1
        return original_positions_get(symbol=symbol)

    binding.positions_get = count_positions_get
    app = build_application(config, provider, recovery_journal=journal)
    capture, command, _callback, dispatch = _make_updates(app, monkeypatch)
    await dispatch(command("CLOSE ALL", 1))
    assert "unavailable" in capture.messages[-1][0].lower()
    assert binding.sent == []
    assert reads == 0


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


def test_application_factory_rejects_missing_or_mismatched_executor_journal(tmp_path):
    config, provider, binding, executor, journal = _setup(tmp_path)
    with pytest.raises(ValueError, match="share a configured recovery journal"):
        build_application(config, provider, executor=executor)
    other_journal = CloseRecoveryJournal(tmp_path / "other-journal.json")
    with pytest.raises(ValueError, match="share a configured recovery journal"):
        build_application(config, provider, recovery_journal=other_journal, executor=executor)
    assert binding.sent == []


def replace_raw_position(raw, **changes):
    from copy import copy

    result = copy(raw)
    for name, value in changes.items():
        setattr(result, name, value)
    return result

