from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from telegram import CallbackQuery, Chat, Message, MessageEntity, Update, User
from telegram.ext import ContextTypes

from trade_manager.config import AppConfig
from trade_manager.close_recovery import CloseRecoveryJournal
from trade_manager.main import build_application, create_mock_runtime
from trade_manager.mock_provider import MockPositionProvider, mock_fixture
from trade_manager.mock_execution import StopFixtureOutcome
from trade_manager.models import PositionSnapshot
from trade_manager.tp_ladder import (
    DEFAULT_SPLIT,
    TPLadderHandler,
    assign_whole_tickets,
    plan_ladder,
)


class Capture:
    def __init__(self) -> None:
        self.messages: list[tuple[str, object | None]] = []
        self.answers: list[str] = []


@pytest.fixture
def capture(monkeypatch: pytest.MonkeyPatch) -> Capture:
    result = Capture()
    async def reply(message: Message, text: str, **kwargs: object) -> None:
        result.messages.append((text, kwargs.get("reply_markup")))
    async def answer(query: CallbackQuery, text: str = "", **kwargs: object) -> None:
        result.answers.append(text)
    monkeypatch.setattr(Message, "reply_text", reply)
    monkeypatch.setattr(CallbackQuery, "answer", answer)
    return result


def config(tmp_path: Path, *, allowed: frozenset[int] = frozenset({111})) -> AppConfig:
    return AppConfig(
        bot_token="123456:TEST_TOKEN_NOT_REAL", allowed_user_ids=allowed,
        symbol="MOCK_GOLD", environment="local-mock",
        update_cursor_path=tmp_path / "cursor.json", log_path=tmp_path / "test.log",
        mock_close_journal_path=tmp_path / "journal.json",
        user_settings_path=tmp_path / "user-settings.json",
    )


def command(text: str, *, user_id: int = 111, chat_id: int = 111,
            chat_type: str = "private", update_id: int = 1) -> Update:
    command_name = text.split()[0]
    message = Message(
        message_id=update_id, date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type=chat_type),
        from_user=User(id=user_id, first_name="tester", is_bot=False), text=text,
        entities=([MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len(command_name))]
                  if text.startswith("/") else None),
    )
    return Update(update_id=update_id, message=message)


def callback(data: str, *, user_id: int = 111, chat_id: int = 111,
             chat_type: str = "private", update_id: int = 20) -> Update:
    message = Message(
        message_id=update_id, date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type=chat_type),
        from_user=User(id=111, first_name="tester", is_bot=False), text="button",
    )
    query = CallbackQuery(
        id=f"q-{update_id}", from_user=User(id=user_id, first_name="tester", is_bot=False),
        chat_instance="instance", message=message, data=data,
    )
    return Update(update_id=update_id, callback_query=query)


async def dispatch(app, update: Update) -> None:
    app.bot._bot_user = User(id=999, first_name="SyntheticBot", is_bot=True, username="syntheticbot")
    update.set_bot(app.bot)
    if update.effective_message is not None:
        update.effective_message.set_bot(app.bot)
    if update.callback_query and update.callback_query.message:
        update.callback_query.message.set_bot(app.bot)
    for handler in app.handlers[0]:
        check = handler.check_update(update)
        if check:
            context = ContextTypes.DEFAULT_TYPE.from_update(update, app)
            handler.collect_additional_context(context, update, app, check)
            await handler.handle_update(update, app, check, context)
            return
    raise AssertionError("no handler matched synthetic update")


def app_with_mock(cfg: AppConfig):
    provider, simulator, be_provider, calculator = create_mock_runtime(cfg)
    app = build_application(
        cfg, provider, simulator, CloseRecoveryJournal(cfg.mock_close_journal_path),
        be_provider, calculator,
    )
    return app, provider, simulator


def keep_simulated_side(simulator: MockCloseSimulator, side: str) -> None:
    simulator._book._positions = {
        ticket: position for ticket, position in simulator._book._positions.items()
        if position.direction == side
    }


def test_default_split_and_ladder_rounding_are_exactly_50_30_20():
    assert DEFAULT_SPLIT == (50, 30, 20)
    parts = plan_ladder(
        Decimal("0.10"), DEFAULT_SPLIT,
        (Decimal("2320"), Decimal("2330"), Decimal("2340")),
    )
    assert [part.planned_volume for part in parts] == [Decimal("0.05"), Decimal("0.03"), Decimal("0.02")]
    assert [part.actual_percentage for part in parts] == [Decimal("50.0"), Decimal("30.0"), Decimal("20.0")]
    assert sum((part.planned_volume for part in parts), Decimal(0)) == Decimal("0.10")


def test_too_small_position_cannot_support_three_valid_portions():
    with pytest.raises(ValueError, match="interim remainder"):
        plan_ladder(Decimal("0.02"), DEFAULT_SPLIT,
                    (Decimal("2320"), Decimal("2330"), Decimal("2340")))


def test_batch_assignment_matches_exact_split_when_whole_tickets_allow_it():
    fixtures = mock_fixture()
    positions = (
        replace(fixtures[0], ticket=1, volume=Decimal("0.50")),
        replace(fixtures[1], ticket=2, volume=Decimal("0.30")),
        replace(fixtures[0], ticket=3, volume=Decimal("0.20")),
    )
    targets, volumes = assign_whole_tickets(positions, DEFAULT_SPLIT)
    assert targets == (0, 1, 2)
    assert volumes == (Decimal("0.50"), Decimal("0.30"), Decimal("0.20"))


def test_batch_assignment_minimizes_uneven_whole_ticket_deviation_deterministically():
    fixtures = mock_fixture()
    positions = (
        replace(fixtures[0], ticket=1, volume=Decimal("0.10")),
        replace(fixtures[1], ticket=2, volume=Decimal("0.25")),
    )
    two_target_weights = (Decimal("62.5"), Decimal("37.5"))
    first = assign_whole_tickets(positions, two_target_weights)
    second = assign_whole_tickets(tuple(reversed(positions)), two_target_weights)
    assert first == second
    assert first == ((1, 0), (Decimal("0.25"), Decimal("0.10")))


def test_batch_assignment_equal_cost_tie_prefers_lower_target_for_lower_ticket():
    fixture = mock_fixture()[0]
    positions = (
        replace(fixture, ticket=20, volume=Decimal("0.10")),
        replace(fixture, ticket=10, volume=Decimal("0.10")),
    )
    assignments, volumes = assign_whole_tickets(
        positions, (Decimal("50"), Decimal("50")),
    )
    assert assignments == (0, 1)
    assert volumes == (Decimal("0.10"), Decimal("0.10"))


def test_constrained_batch_assignment_tie_break_is_stable_for_reversed_input():
    fixture = mock_fixture()[0]
    positions = (
        replace(fixture, ticket=20, volume=Decimal("0.10")),
        replace(fixture, ticket=10, volume=Decimal("0.10")),
    )
    valid_pairs = {10: (0, 1), 20: (0, 1)}
    first = assign_whole_tickets(
        positions, (Decimal("50"), Decimal("50")), valid_targets=valid_pairs,
    )
    second = assign_whole_tickets(
        tuple(reversed(positions)), (Decimal("50"), Decimal("50")),
        valid_targets=valid_pairs,
    )
    assert first == second
    assert first == ((0, 1), (Decimal("0.10"), Decimal("0.10")))


@pytest.mark.asyncio
async def test_settings_default_save_reload_reset_and_invalid_input(tmp_path, capture):
    cfg = config(tmp_path)
    provider = MockPositionProvider(mock_fixture())
    app = build_application(cfg, provider)
    await dispatch(app, command("/settings"))
    assert capture.messages[-1][0] == "TP1: 50%\nTP2: 30%\nTP3: 20%"

    await dispatch(app, callback("settings:edit", update_id=2))
    await dispatch(app, command("50 20 30", update_id=3))
    assert "Saved TP split: TP1 50% · TP2 20% · TP3 30%" in capture.messages[-1][0]

    # A new application simulates process restart; settings persist by Telegram user ID.
    app2 = build_application(cfg, provider)
    await dispatch(app2, command("/settings", update_id=4))
    assert capture.messages[-1][0] == "TP1: 50%\nTP2: 20%\nTP3: 30%"
    await dispatch(app2, callback("settings:edit", update_id=5))
    await dispatch(app2, command("50 20 20", update_id=6))
    assert "saved split is unchanged" in capture.messages[-1][0]
    await dispatch(app2, command("/settings", update_id=7))
    assert capture.messages[-1][0] == "TP1: 50%\nTP2: 20%\nTP3: 30%"
    await dispatch(app2, callback("settings:reset", update_id=8))
    await dispatch(app2, command("/settings", update_id=9))
    assert capture.messages[-1][0] == "TP1: 50%\nTP2: 30%\nTP3: 20%"


@pytest.mark.asyncio
async def test_unauthorized_settings_and_tp_do_not_read_or_mutate(tmp_path, capture):
    cfg = config(tmp_path)
    provider = MockPositionProvider(mock_fixture())
    app = build_application(cfg, provider)
    await dispatch(app, command("/settings", user_id=222, chat_id=222, update_id=1))
    await dispatch(app, command("/tp", user_id=111, chat_id=-10, chat_type="group", update_id=2))
    assert provider.calls == []
    assert "authorized user" in capture.messages[0][0]
    assert "authorized user" in capture.messages[1][0]


@pytest.mark.asyncio
async def test_start_and_status_show_same_read_with_persistent_reply_keyboard(tmp_path, capture):
    app, provider, simulator = app_with_mock(config(tmp_path))
    await dispatch(app, command("/status"))
    status_text, status_markup = capture.messages[-1]
    assert "SIMULATED · ✅ 3 Mixed BUY/SELL positions on MOCK_GOLD · 0.75 lots" in status_text
    assert status_markup.resize_keyboard is True
    assert status_markup.is_persistent is True
    assert status_markup.one_time_keyboard is False
    assert [[button.text for button in row] for row in status_markup.keyboard] == [
        ["CLOSE ALL", "CLOSE 1/3", "CLOSE 1/2"],
        ["BE NOW", "BASKET BE"],
        ["30% + BE", "50% + BE"],
        ["RISK"],
    ]
    before = len(provider.calls)
    await dispatch(app, command("/start", update_id=2))
    start_text, start_markup = capture.messages[-1]
    assert start_text == status_text
    assert start_markup == status_markup
    assert len(provider.calls) == before + 1
    assert simulator.calls == []


@pytest.mark.asyncio
async def test_tp_rejects_mixed_side_basket_without_side_picker(tmp_path, capture):
    app, provider, _simulator = app_with_mock(config(tmp_path))
    await dispatch(app, command("/tp 2320 2330 2340"))
    assert capture.messages[-1][0] == "Action could not be performed: both BUY and SELL positions are open."
    assert capture.messages[-1][1] is None
    assert provider.calls == ["MOCK_GOLD"]


@pytest.mark.asyncio
async def test_position_action_button_posts_preview_and_keeps_panel_message(tmp_path, capture):
    app, provider, simulator = app_with_mock(config(tmp_path))
    await dispatch(app, command("/start"))
    panel_text, panel_markup = capture.messages[-1]
    before_reads = len(provider.calls)
    await dispatch(app, callback("status-action:close_all", update_id=2))
    preview_text, preview_markup = capture.messages[-1]
    assert preview_text.startswith("SIMULATED PREVIEW — CLOSE ALL")
    assert [button.text for row in preview_markup.inline_keyboard for button in row] == ["Confirm", "Cancel"]
    assert len(provider.calls) == before_reads + 1
    assert simulator.calls == []
    assert capture.messages[0] == (panel_text, panel_markup)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("callback_data", "label"),
    [
        ("status-action:close_30_be", "30% + BE"),
        ("status-action:close_half_be", "50% + BE"),
    ],
)
async def test_compound_panel_buttons_use_the_confirmed_preview_flow(
    tmp_path, capture, callback_data, label,
):
    app, provider, simulator = app_with_mock(config(tmp_path))
    await dispatch(app, command("/start"))
    before_reads = len(provider.calls)

    await dispatch(app, callback(callback_data, update_id=2))

    preview, markup = capture.messages[-1]
    assert preview.startswith(f"SIMULATED PREVIEW — {label}")
    assert [
        button.text for row in markup.inline_keyboard for button in row
    ] == ["Confirm", "Cancel"]
    assert len(provider.calls) == before_reads + 1
    assert simulator.calls == []


@pytest.mark.asyncio
async def test_risk_reply_button_uses_same_immediate_handler_as_risk_command(tmp_path, capture):
    app, provider, simulator = app_with_mock(config(tmp_path))

    await dispatch(app, command("/risk"))
    command_result = capture.messages[-1][0]
    reads_after_command = len(provider.calls)
    await dispatch(app, command("RISK", update_id=2))

    assert capture.messages[-1][0] == command_result
    assert len(provider.calls) == reads_after_command + 1
    assert simulator.calls == []


@pytest.mark.asyncio
async def test_reply_keyboard_exact_text_routes_to_confirmed_action_and_unauthorized_text_is_rejected(tmp_path, capture):
    app, provider, simulator = app_with_mock(config(tmp_path))
    await dispatch(app, command("/status"))
    assert [[button.text for button in row] for row in capture.messages[-1][1].keyboard] == [
        ["CLOSE ALL", "CLOSE 1/3", "CLOSE 1/2"],
        ["BE NOW", "BASKET BE"],
        ["30% + BE", "50% + BE"],
        ["RISK"],
    ]
    before_reads = len(provider.calls)
    await dispatch(app, command("CLOSE ALL", update_id=2))
    preview, markup = capture.messages[-1]
    assert preview.startswith("SIMULATED PREVIEW — CLOSE ALL")
    assert len(provider.calls) == before_reads + 1
    assert simulator.calls == []
    confirm = next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Confirm")
    await dispatch(app, callback(confirm, update_id=3))
    assert len(simulator.calls) == 3

    before_reads = len(provider.calls)
    await dispatch(app, command("CLOSE ALL", user_id=222, chat_id=222, update_id=4))
    assert "authorized user" in capture.messages[-1][0]
    assert len(provider.calls) == before_reads
    await dispatch(app, command("CLOSE ALL", user_id=111, chat_id=-10011,
                                chat_type="group", update_id=5))
    assert "private chat" in capture.messages[-1][0]
    assert len(provider.calls) == before_reads


@pytest.mark.asyncio
async def test_stale_reply_keyboard_action_rechecks_local_simulator_availability(tmp_path, capture):
    provider = MockPositionProvider(mock_fixture())
    app = build_application(config(tmp_path), provider)
    await dispatch(app, command("CLOSE ALL"))
    assert "simulator recovery is not configured" in capture.messages[-1][0]
    assert provider.calls == []


@pytest.mark.asyncio
async def test_tp_with_args_batches_whole_tickets_and_keeps_split_snapshot(tmp_path, capture):
    cfg = config(tmp_path)
    app, provider, simulator = app_with_mock(cfg)
    keep_simulated_side(simulator, "BUY")
    await dispatch(app, command("/tp 2320 2330"))
    preview, preview_markup = capture.messages[-1]
    assert "SIMULATED BATCH TP ASSIGNMENT PREVIEW" in preview
    assert "Saved split: TP1 50% · TP2 30% · TP3 20%" in preview
    assert "TP1 · 2320 · requested 62.5% (0.21875 lots) · assigned 0.25 lots" in preview
    assert "Ticket 100102 (entry 2305.00): TP 2325.00 → 2320 · 0.25 lots" in preview
    assert "TP2 · 2330 · requested 37.5% (0.13125 lots) · assigned 0.10 lots" in preview
    assert "Ticket 100101 (entry 2310.25): TP 2320.00 → 2330 · 0.10 lots" in preview
    assert "Requested split cannot be matched exactly" in preview
    assert "Ticket 100103" not in preview
    assert simulator.calls == []

    handler: TPLadderHandler = app.bot_data["tp_ladder_handler"]
    token = preview_markup.inline_keyboard[0][0].callback_data.rsplit(":", 1)[1]
    plan = handler._batch_pending[token]
    simulator._book.add_fixture_position(
        replace(mock_fixture()[0], ticket=100104, volume=Decimal("0.15"))
    )
    await dispatch(app, callback(f"tp-ladder:confirm-batch:{token}", user_id=222, chat_id=222, update_id=30))
    assert token in handler._batch_pending
    await dispatch(app, callback("settings:edit", update_id=3))
    await dispatch(app, command("50 20 30", update_id=4))
    await dispatch(app, callback(f"tp-ladder:confirm-batch:{token}", update_id=5))
    assert handler.confirmed_batch_plans[-1].split == (50, 30, 20)
    assert handler.confirmed_batch_plans[-1] == plan
    assert len(handler.confirmed_batch_plans[-1].assignments) == 2
    assert simulator.calls == []
    assert simulator.tp_calls == [(100101, Decimal("2330")), (100102, Decimal("2320"))]
    assert "Ticket 100101 (entry 2310.25): TP verified 2320.00 → 2330" in capture.messages[-1][0]
    assert "Ticket 100102 (entry 2305.00): TP verified 2325.00 → 2320" in capture.messages[-1][0]
    assert simulator._book.get_ticket(100102).take_profit == Decimal("2320")
    assert simulator._book.get_ticket(100101).take_profit == Decimal("2330")
    await dispatch(app, command("/status", update_id=7))
    assert "Levels: SL Mixed · TP1 2320 · TP2 2330 · TP3 —" in capture.messages[-1][0]
    await dispatch(app, callback(f"tp-ladder:confirm-batch:{token}", update_id=6))
    assert len(handler.confirmed_batch_plans) == 1
    assert "invalid, expired, or already used" in capture.answers[-1]
    assert provider.calls  # fresh reads occurred before preview and confirmation


@pytest.mark.asyncio
async def test_confirmed_tp_batch_applies_only_to_fixed_tickets_and_halts_on_uncertainty(tmp_path, capture):
    cfg = config(tmp_path)
    app, _, simulator = app_with_mock(cfg)
    keep_simulated_side(simulator, "BUY")
    simulator._stop_outcomes[100101] = StopFixtureOutcome("uncertain_after_change")
    await dispatch(app, command("/tp 2320 2330"))
    _, markup = capture.messages[-1]
    token = markup.inline_keyboard[0][0].callback_data.rsplit(":", 1)[1]
    await dispatch(app, callback(f"tp-ladder:confirm-batch:{token}", update_id=2))
    output = capture.messages[-1][0]
    assert "Ticket 100101 (entry 2310.25): TP uncertain" in output
    assert "Ticket 100102: not processed" in output
    assert simulator.tp_calls == [(100101, Decimal("2330"))]
    assert simulator._book.get_ticket(100101).take_profit == Decimal("2330")
    assert simulator._book.get_ticket(100102).take_profit == Decimal("2325.00")
    assert CloseRecoveryJournal(cfg.mock_close_journal_path).blocked


@pytest.mark.asyncio
async def test_invalid_tp_args_and_target_order_are_rejected(tmp_path, capture):
    cfg = config(tmp_path)
    app, _, simulator = app_with_mock(cfg)
    keep_simulated_side(simulator, "BUY")
    await dispatch(app, command("/tp 1 2"))
    assert "BUY targets must be above the fresh quote" in capture.messages[-1][0]
    app, _, simulator = app_with_mock(cfg)
    keep_simulated_side(simulator, "BUY")
    await dispatch(app, command("/tp 2340 2330", update_id=2))
    assert "BUY targets must be strictly increasing" in capture.messages[-1][0]


@pytest.mark.asyncio
async def test_tp_without_prices_shows_usage_without_reading_positions(tmp_path, capture):
    cfg = config(tmp_path)
    provider = MockPositionProvider(mock_fixture())
    app = build_application(cfg, provider)
    await dispatch(app, command("/tp"))
    assert "Usage: /tp <TP1> [TP2 ... TPN]" in capture.messages[-1][0]
    assert provider.calls == []


@pytest.mark.asyncio
async def test_guided_tp_without_arguments_and_stale_ticket_revalidation(tmp_path, capture):
    cfg = config(tmp_path)
    app, provider, simulator = app_with_mock(cfg)
    await dispatch(app, command("/tp_single"))
    assert "choose one simulated ticket" in capture.messages[-1][0]
    await dispatch(app, callback("tp-ladder:ticket:100101", update_id=2))
    assert "Enter TP1 TP2 TP3" in capture.messages[-1][0]
    await dispatch(app, command("2320 2330 2340", update_id=3))
    assert "SIMULATED TP LADDER preview" in capture.messages[-1][0]
    preview_markup = capture.messages[-1][1]
    token = preview_markup.inline_keyboard[0][0].callback_data.rsplit(":", 1)[1]

    # A fresh snapshot with a changed starting volume invalidates the exact approved ticket.
    original = list(mock_fixture())
    provider._positions = (replace(original[0], volume=Decimal("0.11")), *original[1:])
    await dispatch(app, callback(f"tp-ladder:confirm:{token}", update_id=4))
    assert "confirmation rejected" in capture.messages[-1][0]
    assert app.bot_data["tp_ladder_handler"].confirmed_plans == []
    assert simulator.calls == []


@pytest.mark.asyncio
async def test_sell_targets_and_fresh_quote_are_revalidated(tmp_path, capture):
    cfg = config(tmp_path)
    original = (replace(mock_fixture()[0], direction="SELL", current_price=Decimal("2325")),)
    provider = MockPositionProvider(original)
    app = build_application(cfg, provider)
    await dispatch(app, command("/tp 2300"))
    preview, markup = capture.messages[-1]
    assert "SIMULATED BATCH TP ASSIGNMENT PREVIEW" in preview
    assert "Ticket 100101 (entry 2310.25):" in preview
    token = markup.inline_keyboard[0][0].callback_data.rsplit(":", 1)[1]
    provider._positions = (replace(original[0], current_price=Decimal("2299")),)
    await dispatch(app, callback(f"tp-ladder:confirm-batch:{token}", update_id=3))
    assert "confirmation rejected" in capture.messages[-1][0]
    assert app.bot_data["tp_ladder_handler"].confirmed_plans == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh_quote", [Decimal("2325"), Decimal("-1"), Decimal("NaN")])
async def test_batch_confirmation_revalidates_all_targets_against_a_valid_fresh_quote(
    tmp_path, capture, fresh_quote
):
    app, _, simulator = app_with_mock(config(tmp_path))
    keep_simulated_side(simulator, "BUY")
    await dispatch(app, command("/tp 2320 2330"))
    _, markup = capture.messages[-1]
    token = markup.inline_keyboard[0][0].callback_data.rsplit(":", 1)[1]
    approved = simulator._book.get_ticket(100101)
    assert approved is not None
    simulator._book._positions[100101] = replace(approved, current_price=fresh_quote)
    await dispatch(app, callback(f"tp-ladder:confirm-batch:{token}", update_id=3))
    assert "confirmation rejected" in capture.messages[-1][0]
    assert app.bot_data["tp_ladder_handler"].confirmed_batch_plans == []


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["volume", "take_profit"])
async def test_batch_confirmation_rejects_changed_approved_ticket_state(tmp_path, capture, field):
    app, _, simulator = app_with_mock(config(tmp_path))
    keep_simulated_side(simulator, "BUY")
    await dispatch(app, command("/tp 2320 2330"))
    _, markup = capture.messages[-1]
    token = markup.inline_keyboard[0][0].callback_data.rsplit(":", 1)[1]
    position = simulator._book.get_ticket(100101)
    assert position is not None
    changed = (
        replace(position, volume=Decimal("0.11"))
        if field == "volume"
        else replace(position, take_profit=Decimal("2290.00"))
    )
    simulator._book._positions[100101] = changed
    await dispatch(app, callback(f"tp-ladder:confirm-batch:{token}", update_id=3))
    assert "confirmation rejected" in capture.messages[-1][0]
    assert app.bot_data["tp_ladder_handler"].confirmed_batch_plans == []
    assert simulator.calls == []


@pytest.mark.asyncio
async def test_expired_ticket_selection_prompt_is_rejected(tmp_path, capture):
    app, provider, _ = app_with_mock(config(tmp_path))
    await dispatch(app, command("/tp_single"))
    before = len(provider.calls)
    handler = app.bot_data["tp_ladder_handler"]
    handler._wizards[(111, 111)].expires_at = 0
    await dispatch(app, callback("tp-ladder:ticket:100101", update_id=2))
    assert len(provider.calls) == before
    assert "prompt expired" in capture.answers[-1]
