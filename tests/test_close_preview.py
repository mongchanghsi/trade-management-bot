from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from dataclasses import replace
from telegram import CallbackQuery, Chat, Message, MessageEntity, Update, User
from telegram.ext import ContextTypes
from telegram.request import HTTPXRequest

from trade_manager.close_preview import (
    ClosePreviewHandler,
    VolumeRules,
    plan_ticket_close,
)
from trade_manager.config import AppConfig
from trade_manager.close_recovery import CloseCommandReplay, CloseJournalError, CloseRecoveryJournal
from trade_manager.breakeven import (
    BreakevenFixture, CostInput, LinearFixtureProfitCalculator, plan_basket_breakeven,
)
from trade_manager.main import build_application
from trade_manager.mock_breakeven import MockBreakevenProvider, MockBreakevenStore
from trade_manager.mock_provider import MockPositionProvider, mock_fixture
from trade_manager.mock_execution import (
    FixtureOutcome, MockCloseSimulator, SimulatedPositionBook, StopFixtureOutcome,
)
from trade_manager.models import PositionSnapshot
from trade_manager.status import StatusHandler


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class TelegramCapture:
    def __init__(self) -> None:
        self.messages: list[tuple[str, object | None]] = []
        self.answers: list[tuple[str, bool]] = []


@pytest.fixture
def capture(monkeypatch: pytest.MonkeyPatch) -> TelegramCapture:
    result = TelegramCapture()

    async def reply(message: Message, text: str, **kwargs: object) -> None:
        result.messages.append((text, kwargs.get("reply_markup")))

    async def answer(query: CallbackQuery, text: str = "", **kwargs: object) -> None:
        result.answers.append((text, bool(kwargs.get("show_alert", False))))

    monkeypatch.setattr(Message, "reply_text", reply)
    monkeypatch.setattr(CallbackQuery, "answer", answer)
    return result


def make_config() -> AppConfig:
    return AppConfig(
        bot_token="123456:TEST_TOKEN_NOT_REAL",
        allowed_user_ids=frozenset({111}),
        symbol="MOCK_GOLD",
        environment="local-mock",
        update_cursor_path=Path("unused-cursor.json"),
        log_path=Path("unused-log.log"),
    )


def position(
    *, ticket: int = 7, volume: str = "0.10", direction: str = "BUY",
    origin: str = "manual", symbol: str = "MOCK_GOLD", position_id: int | None = None,
    entry: str = "2310.25", stop: str | None = None,
) -> PositionSnapshot:
    return PositionSnapshot(
        ticket=ticket,
        symbol=symbol,
        direction=direction,
        volume=Decimal(volume),
        entry_price=Decimal(entry),
        current_price=Decimal("2312.50"),
        stop_loss=Decimal(stop) if stop is not None else None,
        take_profit=None,
        floating_pl=Decimal("0"),
        commission=None,
        swap=Decimal("0"),
        position_id=position_id,
        origin=origin,  # type: ignore[arg-type]
    )


RULES = VolumeRules(
    symbol="MOCK_GOLD",
    minimum=Decimal("0.01"),
    maximum=Decimal("100"),
    step=Decimal("0.01"),
)


@pytest.mark.asyncio
async def test_offline_suite_blocks_the_httpx_transport(capture):
    with pytest.raises(AssertionError, match="must not make Telegram network requests"):
        await HTTPXRequest.do_request(None, "https://example.invalid", "GET")  # type: ignore[arg-type]


def test_rounds_half_step_tie_half_up_and_reports_actual_percentage():
    planned = plan_ticket_close(position(volume="0.05"), "close_half", RULES)
    assert planned.requested_volume == Decimal("0.025")
    assert planned.planned_volume == Decimal("0.03")
    assert planned.planned_percentage == Decimal("60.0")
    assert planned.remaining_volume == Decimal("0.02")


def test_close_all_plans_exact_current_volume():
    planned = plan_ticket_close(position(volume="0.11"), "close_all", RULES)
    assert planned.requested_volume == Decimal("0.11")
    assert planned.planned_volume == Decimal("0.11")
    assert planned.planned_percentage == Decimal("100")
    assert planned.remaining_volume == Decimal("0")


def test_rejects_partial_close_when_remaining_would_be_below_minimum():
    rules = VolumeRules("MOCK_GOLD", Decimal("0.02"), Decimal("100"), Decimal("0.01"))
    planned = plan_ticket_close(position(volume="0.03"), "close_half", rules)
    assert planned.planned_volume is None
    assert planned.skip_reason == "remaining volume would be below minimum"


@pytest.mark.parametrize("volume", ["0", "-0.01", "0.105", "NaN", "Infinity"])
def test_rejects_invalid_position_volume(volume: str):
    planned = plan_ticket_close(position(volume=volume), "close_half", RULES)
    assert planned.planned_volume is None
    assert planned.skip_reason


def test_skips_ea_ambiguous_and_invalid_tickets_independently():
    cases = [
        position(ticket=1, origin="manual"),
        position(ticket=2, origin="ea"),
        position(ticket=3, origin="ambiguous"),
        position(ticket=4, origin="manual", volume="0.105"),
    ]
    plans = [plan_ticket_close(item, "close_third", RULES) for item in cases]
    assert plans[0].planned_volume is not None
    assert plans[1].skip_reason == "EA-origin position"
    assert plans[2].skip_reason == "position origin is ambiguous"
    assert plans[3].planned_volume is None
    assert all(plan.ticket == case.ticket for plan, case in zip(plans, cases))


def make_user(user_id: int) -> User:
    return User(id=user_id, first_name=f"User{user_id}", is_bot=False)


def command_update(text: str, *, update_id: int = 1, user_id: int = 111,
                   chat_id: int = 111, chat_type: str = "private") -> Update:
    command = text.split()[0]
    message = Message(
        message_id=update_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type=chat_type),
        from_user=make_user(user_id),
        text=text,
        entities=[MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len(command))],
    )
    return Update(update_id=update_id, message=message)


def callback_update(callback_data: str, *, update_id: int = 2,
                    user_id: int = 111, chat_id: int = 111,
                    chat_type: str = "private") -> Update:
    message = Message(
        message_id=update_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type=chat_type),
        from_user=make_user(111),
        text="simulated preview",
    )
    query = CallbackQuery(
        id=f"callback-{update_id}",
        from_user=make_user(user_id),
        chat_instance=f"chat-instance-{chat_id}",
        message=message,
        data=callback_data,
    )
    return Update(update_id=update_id, callback_query=query)


def make_app(provider: MockPositionProvider, clock: FakeClock | None = None,
             simulator: MockCloseSimulator | None = None,
             recovery_journal: CloseRecoveryJournal | None = None,
             breakeven_provider: MockBreakevenProvider | None = None,
             profit_calculator: LinearFixtureProfitCalculator | None = None):
    temporary = None
    if simulator is not None and recovery_journal is None:
        temporary = TemporaryDirectory()
        recovery_journal = CloseRecoveryJournal(Path(temporary.name) / "close-recovery.json")
    app = build_application(
        make_config(), provider, simulator, recovery_journal,
        breakeven_provider, profit_calculator,
    )
    if temporary is not None:
        app.bot_data["test_journal_tempdir"] = temporary
    app.bot._bot_user = User(id=999, first_name="SyntheticBot", is_bot=True, username="syntheticbot")
    if clock:
        app.bot_data["close_preview_handler"].clock = clock
        app.bot_data["mock_analysis_handler"].clock = clock
        status_handler: StatusHandler = app.bot_data["status_handler"]
        status_handler.clock = clock
    return app


def make_simulated_provider(positions: list[PositionSnapshot], outcomes=None):
    book = SimulatedPositionBook(tuple(positions))
    provider = MockPositionProvider(lambda _read_number, symbol: book.read_positions(symbol))
    simulator = MockCloseSimulator(book, outcomes)
    return provider, simulator, book


def make_breakeven_runtime(
    *, volume: str = "0.10", direction: str = "BUY", outcome: str = "success",
    close_outcome: FixtureOutcome | None = None, ticket: int = 7,
):
    pos = replace(
        position(ticket=ticket, volume=volume, direction=direction),
        stop_loss=Decimal("2300.00") if direction == "BUY" else Decimal("2320.00"),
        take_profit=Decimal("2350.00") if direction == "BUY" else Decimal("2270.00"),
    )
    book = SimulatedPositionBook((pos,))
    provider = MockPositionProvider(lambda _read_number, symbol: book.read_positions(symbol))
    currency = "USD"
    zero = CostInput("known_zero", Decimal("0"), currency)

    def snapshot(volume_value: Decimal) -> BreakevenFixture:
        return BreakevenFixture(
            ticket=ticket, position_id=pos.position_id, symbol=pos.symbol,
            direction=direction, volume=volume_value, entry_price=pos.entry_price,
            stop_loss=pos.stop_loss, take_profit=pos.take_profit,
            account_currency=currency,
            bid=Decimal("2312.50") if direction == "BUY" else Decimal("2309.90"),
            ask=Decimal("2312.60") if direction == "BUY" else Decimal("2310.00"),
            quote_timestamp=1000.0, point=Decimal("0.01"), tick_size=Decimal("0.01"),
            price_grid_origin=Decimal("0"), digits=2, stops_level_points=0,
            freeze_level_points=0, freeze_basis="none",
            entry_commission=zero, fees_remaining=zero, swap_remaining=zero,
            exit_commission_per_lot=zero, exit_fees_per_lot=zero,
        )

    current = snapshot(pos.volume)
    projected_volumes = {
        pos.volume - pos.volume * Decimal("0.30"),
        pos.volume - pos.volume * Decimal("0.50"),
    }
    projected = {
        (ticket, remaining): replace(snapshot(remaining), stop_loss=current.stop_loss)
        for remaining in projected_volumes
    }
    store = MockBreakevenStore({ticket: current}, projected)
    be_provider = MockBreakevenProvider(store)
    stop_outcomes = {} if outcome == "success" else {ticket: StopFixtureOutcome(outcome)}
    simulator = MockCloseSimulator(
        book,
        {} if close_outcome is None else {ticket: close_outcome},
        stop_outcomes=stop_outcomes,
        breakeven_store=store,
    )
    return provider, simulator, book, be_provider, LinearFixtureProfitCalculator(Decimal("100")), store


def make_basket_runtime(positions: tuple[PositionSnapshot, ...], *, unavailable_cost_ticket: int | None = None):
    book = SimulatedPositionBook(positions)
    provider = MockPositionProvider(lambda _read_number, symbol: book.read_positions(symbol))
    zero = CostInput("known_zero", Decimal("0"), "USD")
    unavailable = CostInput("unavailable", None, None)
    snapshots = {}
    for pos in positions:
        costs = unavailable if pos.ticket == unavailable_cost_ticket else zero
        is_buy = pos.direction == "BUY"
        snapshots[pos.ticket] = BreakevenFixture(
            ticket=pos.ticket, position_id=pos.position_id, symbol=pos.symbol,
            direction=pos.direction, volume=pos.volume, entry_price=pos.entry_price,
            stop_loss=pos.stop_loss, take_profit=pos.take_profit, account_currency="USD",
            bid=Decimal("2320.00") if is_buy else Decimal("2300.00"),
            ask=Decimal("2320.10") if is_buy else Decimal("2300.10"),
            quote_timestamp=1000.0, point=Decimal("0.01"), tick_size=Decimal("0.01"),
            price_grid_origin=Decimal("0"), digits=2, stops_level_points=0,
            freeze_level_points=0, freeze_basis="none",
            entry_commission=costs, fees_remaining=zero, swap_remaining=zero,
            exit_commission_per_lot=zero, exit_fees_per_lot=zero,
        )
    store = MockBreakevenStore(snapshots)
    be_provider = MockBreakevenProvider(store)
    calculator = LinearFixtureProfitCalculator(Decimal("100"))
    simulator = MockCloseSimulator(book, breakeven_store=store)
    return provider, simulator, book, be_provider, calculator, store


async def dispatch(app, update: Update) -> None:
    update.set_bot(app.bot)
    if update.effective_message:
        update.effective_message.set_bot(app.bot)
    if update.callback_query and update.callback_query.message:
        update.callback_query.message.set_bot(app.bot)
    handler = next(
        (candidate, check_result)
        for candidate in app.handlers[0]
        if (check_result := candidate.check_update(update)) is not None
        and check_result is not False
    )
    selected, check_result = handler
    context = ContextTypes.DEFAULT_TYPE.from_update(update, app)
    selected.collect_additional_context(context, update, app, check_result)
    await selected.handle_update(update, app, check_result, context)


def confirm_data(capture: TelegramCapture) -> str:
    prompt, markup = capture.messages[-1]
    assert "SIMULATED PREVIEW" in prompt
    return next(button.callback_data for row in markup.inline_keyboard
                for button in row if button.text == "Confirm")


@pytest.mark.asyncio
async def test_confirmed_preview_rereads_and_new_positions_remain_outside_scope(capture):
    provider, simulator, book = make_simulated_provider([position(ticket=7)])
    original_read = provider._positions

    def include_new_position(read_number, symbol):
        if read_number == 2:
            book.add_fixture_position(position(ticket=8))
        return original_read(read_number, symbol)

    provider._positions = include_new_position
    clock = FakeClock()
    app = make_app(provider, clock, simulator)

    await dispatch(app, command_update("/close_half"))
    callback_data = confirm_data(capture)
    assert "Ticket 7" in capture.messages[-1][0]
    assert "requested 0.05" in capture.messages[-1][0]
    assert "planned 0.05" in capture.messages[-1][0]
    assert provider.calls == ["MOCK_GOLD"]

    await dispatch(app, callback_update(callback_data))
    response = capture.messages[-1][0]
    assert "SIMULATION" in response and "No real trade was placed" in response
    assert "Ticket 7" in response
    assert "Ticket 8" not in response
    assert "verified closed 0.05" in response
    assert provider.calls == ["MOCK_GOLD", "MOCK_GOLD", "MOCK_GOLD"]
    assert simulator.calls == [7]
    assert book.get_ticket(7).volume == Decimal("0.05")
    assert book.get_ticket(8).volume == Decimal("0.10")

    await dispatch(app, command_update("/status", update_id=3))
    status = capture.messages[-1][0]
    assert "2 BUY positions on MOCK_GOLD · 0.15 lots" in status
    assert "Floating Unavailable" in status
    assert "Commission:" not in status and "Swap:" not in status


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    lambda original: position(ticket=7, volume="0.09"),
    lambda original: position(ticket=7, direction="SELL"),
    lambda original: position(ticket=8, volume="0.10"),
    lambda original: position(ticket=7, position_id=700),
    lambda original: position(ticket=7, origin="ambiguous"),
])
async def test_changed_previewed_identity_side_volume_or_origin_invalidates(capture, change):
    provider = MockPositionProvider(lambda call, symbol: [position()] if call == 1 else [change(position())])
    simulator = MockCloseSimulator(SimulatedPositionBook((position(),)))
    app = make_app(provider, simulator=simulator)
    await dispatch(app, command_update("/close_third"))
    await dispatch(app, callback_update(confirm_data(capture)))
    assert "invalidated" in capture.messages[-1][0].lower()
    assert "No position was closed" in capture.messages[-1][0]
    assert provider.calls == ["MOCK_GOLD", "MOCK_GOLD"]
    assert simulator.calls == []


@pytest.mark.asyncio
async def test_duplicate_confirmation_reads_once_and_never_executes(capture):
    provider, simulator, book = make_simulated_provider([position()])
    app = make_app(provider, simulator=simulator)
    await dispatch(app, command_update("/close_all"))
    callback_data = confirm_data(capture)
    await dispatch(app, callback_update(callback_data, update_id=2))
    first_response_count = len(capture.messages)
    await dispatch(app, callback_update(callback_data, update_id=3))
    assert len(capture.messages) == first_response_count
    assert provider.calls == ["MOCK_GOLD", "MOCK_GOLD", "MOCK_GOLD"]
    assert simulator.calls == [7]
    assert book.get_ticket(7) is None


@pytest.mark.asyncio
async def test_unauthorized_preview_never_reads(capture):
    provider = MockPositionProvider([position()])
    app = make_app(provider)
    await dispatch(app, command_update("/close_half", user_id=222))
    assert provider.calls == []


@pytest.mark.asyncio
async def test_group_chat_preview_is_rejected_before_provider_read(capture):
    provider = MockPositionProvider([position()])
    app = make_app(provider)
    await dispatch(app, command_update("/close_half", chat_id=-100, chat_type="group"))
    assert provider.calls == []


@pytest.mark.asyncio
async def test_action_button_reauthorizes_and_reports_no_eligible_without_confirmation(capture):
    provider, simulator, _book = make_simulated_provider([])
    app = make_app(provider, simulator=simulator)
    await dispatch(
        app,
        callback_update("status-action:close_all", user_id=222, chat_id=222, update_id=2),
    )
    assert provider.calls == []

    await dispatch(app, callback_update("status-action:close_all", update_id=3))
    assert provider.calls == ["MOCK_GOLD"]
    assert capture.messages[-1][0] == "No eligible positions for CLOSE ALL."
    assert capture.messages[-1][1] is None
    assert not app.bot_data["close_preview_handler"].confirmations._pending


@pytest.mark.asyncio
async def test_basket_be_button_reads_fresh_positions_and_previews_shared_target(capture):
    positions = (
        position(ticket=11, volume="0.10", entry="2300.00", stop="2290.00"),
        position(ticket=12, volume="0.10", entry="2310.00", stop="2300.00"),
    )
    provider, simulator, _book, be_provider, calculator, _store = make_basket_runtime(positions)
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, callback_update("status-action:basket_be"))
    assert provider.calls == ["MOCK_GOLD"]
    preview = capture.messages[-1][0]
    assert "Basket side: BUY · total lots: 0.2 · shared estimated target: 2305" in preview
    assert "Ticket 11 (BUY, 0.1 lots): current SL 2290 → proposed SL 2305" in preview
    assert "Ticket 12 (BUY, 0.1 lots): current SL 2300 → proposed SL 2305" in preview
    assert simulator.stop_calls == []


@pytest.mark.asyncio
async def test_basket_be_without_positions_returns_short_eligibility_message(capture):
    provider, simulator, _book, be_provider, calculator, _store = make_basket_runtime(())
    app = make_app(
        provider, simulator=simulator, breakeven_provider=be_provider,
        profit_calculator=calculator,
    )
    await dispatch(app, callback_update("status-action:basket_be"))
    assert provider.calls == ["MOCK_GOLD"]
    assert capture.messages[-1][0] == "No eligible positions for BASKET BE."


@pytest.mark.asyncio
async def test_wrong_user_callback_does_not_consume_preview(capture):
    provider, simulator, _book = make_simulated_provider([position()])
    app = make_app(provider, simulator=simulator)
    await dispatch(app, command_update("/close_half"))
    callback_data = confirm_data(capture)
    await dispatch(app, callback_update(callback_data, user_id=222, chat_id=222, update_id=2))
    assert provider.calls == ["MOCK_GOLD"]
    await dispatch(app, callback_update(callback_data, update_id=3))
    assert provider.calls == ["MOCK_GOLD", "MOCK_GOLD", "MOCK_GOLD"]
    assert "CLOSE VERIFIED" in capture.messages[-1][0]


@pytest.mark.asyncio
async def test_wrong_chat_callback_does_not_consume_preview(capture):
    provider, simulator, _book = make_simulated_provider([position()])
    app = make_app(provider, simulator=simulator)
    await dispatch(app, command_update("/close_half"))
    callback_data = confirm_data(capture)
    await dispatch(app, callback_update(callback_data, chat_id=222, update_id=2))
    assert provider.calls == ["MOCK_GOLD"]
    await dispatch(app, callback_update(callback_data, update_id=3))
    assert provider.calls == ["MOCK_GOLD", "MOCK_GOLD", "MOCK_GOLD"]
    assert "CLOSE VERIFIED" in capture.messages[-1][0]


@pytest.mark.asyncio
async def test_duplicate_ticket_snapshot_cannot_issue_preview(capture):
    provider = MockPositionProvider([position(ticket=7), position(ticket=7, volume="0.20")])
    _book_provider, simulator, _book = make_simulated_provider([position(ticket=7)])
    app = make_app(provider, simulator=simulator)
    await dispatch(app, command_update("/close_half"))
    assert "duplicate ticket" in capture.messages[-1][0].lower()
    assert provider.calls == ["MOCK_GOLD"]
    assert not app.bot_data["close_preview_handler"].confirmations._pending


@pytest.mark.asyncio
async def test_expired_preview_is_rejected_at_boundary_without_fresh_read(capture):
    provider, simulator, _book = make_simulated_provider([position()])
    clock = FakeClock()
    app = make_app(provider, clock, simulator)
    await dispatch(app, command_update("/close_half"))
    callback_data = confirm_data(capture)
    clock.now += 60
    await dispatch(app, callback_update(callback_data))
    assert "expired" in capture.answers[-1][0]
    assert provider.calls == ["MOCK_GOLD"]


@pytest.mark.asyncio
async def test_non_simulated_provider_cannot_be_read_by_preview_handler(capture):
    class NonSimulatedProvider(MockPositionProvider):
        is_simulated = False

    provider = NonSimulatedProvider([position()])
    app = make_app(provider)
    await dispatch(app, command_update("/close_half"))
    assert "only with the simulated provider" in capture.messages[-1][0]
    assert provider.calls == []


@pytest.mark.asyncio
async def test_duplicate_confirmation_does_not_reuse_consumed_preview(capture):
    provider, simulator, _book = make_simulated_provider([position()])
    app = make_app(provider, simulator=simulator)
    await dispatch(app, command_update("/close_half"))
    callback_data = confirm_data(capture)
    await dispatch(app, callback_update(callback_data, update_id=2))
    await dispatch(app, callback_update(callback_data, update_id=3))
    assert "already used" in capture.answers[-1][0]
    assert provider.calls == ["MOCK_GOLD", "MOCK_GOLD", "MOCK_GOLD"]


@pytest.mark.asyncio
async def test_confirmed_full_close_is_verified_and_status_reads_updated_state(capture):
    provider, simulator, book = make_simulated_provider([position(volume="0.10")])
    app = make_app(provider, simulator=simulator)
    await dispatch(app, command_update("/close_all"))
    callback_data = confirm_data(capture)
    await dispatch(app, callback_update(callback_data))
    result = capture.messages[-1][0]
    assert "CLOSE VERIFIED (simulation)" in result
    assert "requested 0.1 (100.00%), planned 0.1 (100.00%), verified closed 0.1 (100.00%), remaining 0" in result
    assert "No real trade was placed" in result
    assert book.get_ticket(7) is None

    await dispatch(app, command_update("/status", update_id=3))
    assert "SIMULATED · MOCK_GOLD · 0 positions\nNo open positions." == capture.messages[-1][0]


@pytest.mark.asyncio
async def test_multiple_mock_scenario_status_close_half_and_fresh_status(capture):
    fixtures = mock_fixture("MOCK_GOLD", scenario="multiple")
    book = SimulatedPositionBook(fixtures)
    provider = MockPositionProvider(lambda _read_number, symbol: book.read_positions(symbol))
    simulator = MockCloseSimulator(book)
    app = make_app(provider, simulator=simulator)

    await dispatch(app, command_update("/status"))
    initial_status = capture.messages[-1][0]
    assert provider.calls == ["MOCK_GOLD"]
    assert initial_status == (
        "SIMULATED · ✅ 3 Mixed BUY/SELL positions on MOCK_GOLD · 0.75 lots · Floating +$0.00\n"
        "Levels: SL Mixed · TP1 Mixed (3 active levels) · TP2 — · TP3 —\n"
        "Basket breakeven: unavailable (both BUY and SELL positions are open)"
    )

    await dispatch(app, command_update("/close_half", update_id=3))
    preview = capture.messages[-1][0]
    close_confirmation = confirm_data(capture)
    assert "Ticket 100101" in preview and "planned 0.05" in preview
    assert "Ticket 100102" in preview and "planned 0.13" in preview
    assert "Ticket 100103" in preview and "planned 0.2" in preview
    assert simulator.calls == []
    await dispatch(app, callback_update(close_confirmation, update_id=4))
    result = capture.messages[-1][0]
    for ticket, quantity in ((100101, "0.05"), (100102, "0.13"), (100103, "0.2")):
        assert f"Ticket {ticket}" in result
        assert f"verified closed {quantity}" in result
    assert simulator.calls == [100101, 100102, 100103]

    await dispatch(app, command_update("/status", update_id=5))
    refreshed = capture.messages[-1][0]
    assert "3 Mixed BUY/SELL positions on MOCK_GOLD · 0.37 lots" in refreshed


@pytest.mark.asyncio
async def test_verified_short_fill_reports_actual_amount_and_never_retries(capture):
    provider, simulator, book = make_simulated_provider(
        [position(ticket=7), position(ticket=8)],
        {7: FixtureOutcome("short_fill", Decimal("0.02"))},
    )
    app = make_app(provider, simulator=simulator)
    await dispatch(app, command_update("/close_half"))
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "SHORT FILL VERIFIED (simulation)" in result
    assert "planned 0.05 (50.00%), verified closed 0.02 (20.00%), remaining 0.08" in result
    assert "No retry sent" in result
    assert simulator.calls == [7, 8]
    assert book.get_ticket(7).volume == Decimal("0.08")
    assert book.get_ticket(8).volume == Decimal("0.05")


@pytest.mark.asyncio
async def test_invalid_short_fill_fixture_is_rejected_without_changing_state(capture):
    provider, simulator, book = make_simulated_provider(
        [position()], {7: FixtureOutcome("short_fill", Decimal("0.025"))}
    )
    app = make_app(provider, simulator=simulator)
    await dispatch(app, command_update("/close_half"))
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "REJECTED (simulation)" in result
    assert "verified closed 0 (0.00%)" in result
    assert "remaining 0.1" in result
    assert book.get_ticket(7).volume == Decimal("0.10")


@pytest.mark.asyncio
async def test_explicit_rejection_is_verified_and_batch_continues(capture):
    provider, simulator, book = make_simulated_provider(
        [position(ticket=7), position(ticket=8)],
        {7: FixtureOutcome("rejected")},
    )
    app = make_app(provider, simulator=simulator)
    await dispatch(app, command_update("/close_half"))
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "Ticket 7: REJECTED (simulation)" in result
    assert "verified closed 0 (0.00%), remaining 0.1" in result
    assert "Ticket 8: CLOSE VERIFIED" in result
    assert simulator.calls == [7, 8]
    assert book.get_ticket(7).volume == Decimal("0.10")
    assert book.get_ticket(8).volume == Decimal("0.05")


@pytest.mark.parametrize(
    ("kind", "expected_remaining", "observed_reduction"),
    [
        ("uncertain_before_change", Decimal("0.10"), "no closed volume is verified"),
        ("uncertain_after_change", Decimal("0.05"), "fixture state shows a reduction of 0.05"),
    ],
)
@pytest.mark.asyncio
async def test_uncertain_outcome_halts_batch_without_retry(
    capture, kind, expected_remaining, observed_reduction
):
    provider, simulator, book = make_simulated_provider(
        [position(ticket=7), position(ticket=8)],
        {7: FixtureOutcome(kind)},
    )
    app = make_app(provider, simulator=simulator)
    await dispatch(app, command_update("/close_half"))
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "Ticket 7: UNCERTAIN (simulation)" in result
    assert observed_reduction in result
    assert "Ticket 8: NOT PROCESSED" in result
    assert "No retry sent" in result
    assert simulator.calls == [7]
    assert book.get_ticket(7).volume == expected_remaining
    assert book.get_ticket(8).volume == Decimal("0.10")


@pytest.mark.asyncio
async def test_post_execution_read_failure_reports_remaining_unavailable_and_halts(capture):
    book = SimulatedPositionBook((position(ticket=7), position(ticket=8)))

    def fail_after_simulated_fill(read_number, symbol):
        if read_number == 3:
            raise RuntimeError("synthetic read failure")
        return book.read_positions(symbol)

    provider = MockPositionProvider(fail_after_simulated_fill)
    simulator = MockCloseSimulator(book)
    app = make_app(provider, simulator=simulator)
    await dispatch(app, command_update("/close_half"))
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "Ticket 7: UNCERTAIN (simulation)" in result
    assert "remaining observed Unavailable" in result
    assert "Ticket 8: NOT PROCESSED" in result
    assert simulator.calls == [7]
    assert book.get_ticket(7).volume == Decimal("0.05")
    assert book.get_ticket(8).volume == Decimal("0.10")


def test_demo_provider_mode_cannot_be_given_simulator():
    provider, simulator, _book = make_simulated_provider([position()])
    config = replace(make_config(), provider_mode="mt5-demo")
    with pytest.raises(ValueError, match="explicit mock provider mode"):
        build_application(config, provider, simulator)
    assert simulator.calls == []


def _prepare_test_journal(journal: CloseRecoveryJournal, plan, action_id: str = "a" * 64) -> str:
    journal.prepare(
        action_id=action_id,
        confirmation_digest="b" * 64,
        user_id=111,
        chat_id=111,
        environment="local-mock",
        action="close_half",
        symbol="MOCK_GOLD",
        tickets=(plan,),
    )
    return action_id


def test_restart_before_dispatch_abandons_prepared_intent_without_resending(tmp_path):
    path = tmp_path / "close-recovery.json"
    journal = CloseRecoveryJournal(path)
    plan = plan_ticket_close(position(), "close_half", RULES)
    action_id = _prepare_test_journal(journal, plan)

    restarted = CloseRecoveryJournal(path)
    record = restarted.command_record(action_id)
    assert record["state"] == "ABANDONED"
    assert record["tickets"]["7"]["state"] == "NOT_PROCESSED"
    with pytest.raises(CloseCommandReplay):
        restarted.prepare(
            action_id=action_id,
            confirmation_digest="b" * 64,
            user_id=111,
            chat_id=111,
            environment="local-mock",
            action="close_half",
            symbol="MOCK_GOLD",
            tickets=(plan,),
        )


def test_command_level_unresolved_journal_state_blocks_even_if_ticket_looks_terminal(tmp_path):
    path = tmp_path / "close-recovery.json"
    journal = CloseRecoveryJournal(path)
    plan = plan_ticket_close(position(), "close_half", RULES)
    action_id = _prepare_test_journal(journal, plan)
    journal._data["commands"][action_id]["state"] = "UNRESOLVED"
    journal._data["commands"][action_id]["tickets"]["7"]["state"] = "VERIFIED"
    journal._persist()

    restarted = CloseRecoveryJournal(path)
    assert restarted.blocked
    assert "close_half command" in (restarted.block_message or "")


def test_semantically_corrupt_journal_fails_closed(tmp_path):
    path = tmp_path / "close-recovery.json"
    journal = CloseRecoveryJournal(path)
    plan = plan_ticket_close(position(), "close_half", RULES)
    action_id = _prepare_test_journal(journal, plan)
    journal._data["commands"][action_id]["tickets"]["7"]["planned_volume"] = "NaN"
    journal._persist()

    restarted = CloseRecoveryJournal(path)
    assert restarted.blocked
    assert "corrupt" in (restarted.block_message or "")


def test_non_hex_action_identifier_fails_closed(tmp_path):
    path = tmp_path / "close-recovery.json"
    journal = CloseRecoveryJournal(path)
    plan = plan_ticket_close(position(), "close_half", RULES)
    action_id = _prepare_test_journal(journal, plan)
    record = journal._data["commands"].pop(action_id)
    journal._data["commands"]["g" * 64] = record
    journal._persist()

    assert CloseRecoveryJournal(path).blocked


@pytest.mark.asyncio
async def test_restart_after_dispatch_before_result_blocks_without_repeating(capture, tmp_path, monkeypatch):
    path = tmp_path / "close-recovery.json"
    journal = CloseRecoveryJournal(path)
    provider, simulator, book = make_simulated_provider([position()])
    app = make_app(provider, simulator=simulator, recovery_journal=journal)
    await dispatch(app, command_update("/close_half"))
    confirm = confirm_data(capture)

    def lose_result_record(*args, **kwargs):
        raise CloseJournalError("injected interruption before result recording")

    monkeypatch.setattr(journal, "record_ticket", lose_result_record)
    await dispatch(app, callback_update(confirm))
    assert "could not be durably recorded" in capture.messages[-1][0]
    assert simulator.calls == [7]
    assert book.get_ticket(7).volume == Decimal("0.05")

    restarted_journal = CloseRecoveryJournal(path)
    restarted_app = make_app(provider, simulator=simulator, recovery_journal=restarted_journal)
    assert restarted_journal.blocked
    await dispatch(restarted_app, command_update("/close_half", update_id=3))
    assert "pending recovery" in capture.messages[-1][0]
    assert simulator.calls == [7]

    await dispatch(restarted_app, command_update("/status", update_id=4))
    assert "1 BUY position on MOCK_GOLD · 0.05 lots" in capture.messages[-1][0]


@pytest.mark.asyncio
async def test_replayed_completed_confirmation_and_action_id_cannot_close_again(capture, tmp_path):
    path = tmp_path / "close-recovery.json"
    journal = CloseRecoveryJournal(path)
    provider, simulator, book = make_simulated_provider([position()])
    app = make_app(provider, simulator=simulator, recovery_journal=journal)
    await dispatch(app, command_update("/close_all"))
    confirm = confirm_data(capture)
    await dispatch(app, callback_update(confirm))
    action_id = next(iter(journal._data["commands"]))
    record = journal.command_record(action_id)
    assert record["state"] == "COMPLETED"
    assert record["tickets"]["7"]["state"] == "VERIFIED"
    with pytest.raises(CloseCommandReplay):
        journal.prepare(
            action_id=action_id,
            confirmation_digest="b" * 64,
            user_id=111,
            chat_id=111,
            environment="local-mock",
            action="close_all",
            symbol="MOCK_GOLD",
            tickets=(),
        )

    restarted_app = make_app(
        provider, simulator=simulator, recovery_journal=CloseRecoveryJournal(path)
    )
    await dispatch(restarted_app, callback_update(confirm, update_id=3))
    assert simulator.calls == [7]
    assert book.get_ticket(7) is None


@pytest.mark.asyncio
async def test_journal_write_failure_before_dispatch_never_calls_simulator(capture, tmp_path, monkeypatch):
    path = tmp_path / "close-recovery.json"
    journal = CloseRecoveryJournal(path)
    provider, simulator, _book = make_simulated_provider([position()])
    app = make_app(provider, simulator=simulator, recovery_journal=journal)
    await dispatch(app, command_update("/close_half"))
    confirm = confirm_data(capture)

    import trade_manager.close_recovery as journal_module

    def fail_replace(source, destination):
        raise OSError("injected durable write failure")

    monkeypatch.setattr(journal_module.os, "replace", fail_replace)
    await dispatch(app, callback_update(confirm))
    assert "intent could not be durably recorded" in capture.messages[-1][0]
    assert simulator.calls == []
    assert provider.calls == ["MOCK_GOLD", "MOCK_GOLD"]


@pytest.mark.asyncio
async def test_corrupt_journal_blocks_simulated_closes_but_status_remains_available(capture, tmp_path):
    path = tmp_path / "close-recovery.json"
    path.write_text("{not valid json", encoding="utf-8")
    journal = CloseRecoveryJournal(path)
    provider, simulator, _book = make_simulated_provider([position()])
    app = make_app(provider, simulator=simulator, recovery_journal=journal)
    await dispatch(app, command_update("/close_half"))
    assert "corrupt" in capture.messages[-1][0]
    assert provider.calls == []
    assert simulator.calls == []

    await dispatch(app, command_update("/status", update_id=2))
    assert "1 BUY position on MOCK_GOLD · 0.1 lots" in capture.messages[-1][0]
    assert provider.calls == ["MOCK_GOLD"]


@pytest.mark.asyncio
async def test_verified_ticket_is_saved_when_later_dispatch_intent_cannot_be_written(
    capture, tmp_path, monkeypatch
):
    path = tmp_path / "close-recovery.json"
    journal = CloseRecoveryJournal(path)
    provider, simulator, book = make_simulated_provider(
        [position(ticket=7), position(ticket=8)]
    )
    app = make_app(provider, simulator=simulator, recovery_journal=journal)
    await dispatch(app, command_update("/close_half"))
    confirm = confirm_data(capture)

    import trade_manager.close_recovery as journal_module

    original_replace = journal_module.os.replace
    replace_count = 0

    def fail_fourth_replace(source, destination):
        nonlocal replace_count
        replace_count += 1
        if replace_count == 4:
            raise OSError("injected failure before second ticket dispatch")
        original_replace(source, destination)

    monkeypatch.setattr(journal_module.os, "replace", fail_fourth_replace)
    await dispatch(app, callback_update(confirm))
    result = capture.messages[-1][0]
    assert "Ticket 7: CLOSE VERIFIED" in result
    assert "verified closed 0.05" in result
    assert "Ticket 8: NOT DISPATCHED" in result
    assert simulator.calls == [7]
    assert book.get_ticket(7).volume == Decimal("0.05")
    assert book.get_ticket(8).volume == Decimal("0.10")

    restarted = CloseRecoveryJournal(path)
    action_id = next(iter(restarted._data["commands"]))
    record = restarted.command_record(action_id)
    assert record["tickets"]["7"]["state"] == "VERIFIED"
    assert record["tickets"]["7"]["verified_closed_volume"] == "0.05"
    assert record["tickets"]["8"]["state"] == "NOT_PROCESSED"


@pytest.mark.asyncio
async def test_be_now_changes_only_sl_and_status_reads_verified_stop(capture):
    provider, simulator, _book, be_provider, calculator, _store = make_breakeven_runtime()
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/be_now"))
    preview = capture.messages[-1][0]
    assert "current SL 2300 → proposed SL 2310.25" in preview
    assert "without cost adjustment" in preview
    assert "SIMULATED PREVIEW" in preview
    assert simulator.stop_calls == []
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "BE verified" in result and "No real trade was placed" in result
    assert simulator.calls == []
    assert simulator.stop_calls == [(7, Decimal("2310.25"))]

    await dispatch(app, command_update("/status", update_id=3))
    assert "Levels: SL 2310.25" in capture.messages[-1][0]


@pytest.mark.asyncio
async def test_be_now_uses_distinct_exact_entries_and_does_not_require_costs(capture):
    positions = (
        position(ticket=11, volume="0.10", entry="2300.00", stop="2290.00"),
        position(ticket=12, volume="0.10", entry="2310.00", stop="2300.00"),
    )
    provider, simulator, book, be_provider, calculator, _store = make_basket_runtime(
        positions, unavailable_cost_ticket=11,
    )
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/be_now"))
    preview = capture.messages[-1][0]
    assert "Ticket 11 (BUY): eligible; current SL 2290 → proposed SL 2300" in preview
    assert "Ticket 12 (BUY): eligible; current SL 2300 → proposed SL 2310" in preview
    await dispatch(app, callback_update(confirm_data(capture)))
    assert simulator.stop_calls == [(11, Decimal("2300.00")), (12, Decimal("2310.00"))]
    assert book.get_ticket(11).stop_loss == Decimal("2300.00")
    assert book.get_ticket(12).stop_loss == Decimal("2310.00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("direction", "entries", "stops", "expected_target"),
    [
        ("BUY", ("2300.00", "2310.00"), ("2290.00", "2300.00"), "2305"),
        ("BUY", ("2310.00", "2300.00"), ("2300.00", "2290.00"), "2305"),
        ("SELL", ("2320.00", "2310.00"), ("2330.00", "2320.00"), "2315"),
        ("SELL", ("2310.00", "2320.00"), ("2320.00", "2330.00"), "2315"),
    ],
)
async def test_basket_be_buy_or_sell_only_uses_one_shared_target(
    capture, direction, entries, stops, expected_target,
):
    positions = tuple(
        position(ticket=11 + index, volume="0.10", direction=direction,
                 entry=entry, stop=stops[index])
        for index, entry in enumerate(entries)
    )
    provider, simulator, book, be_provider, calculator, _store = make_basket_runtime(positions)
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/basket_be"))
    preview = capture.messages[-1][0]
    assert f"Basket side: {direction} · total lots: 0.2 · shared estimated target: {expected_target}" in preview
    assert preview.count(f"proposed SL {expected_target}") == 2
    assert simulator.stop_calls == []
    await dispatch(app, callback_update(confirm_data(capture)))
    assert [target for _ticket, target in simulator.stop_calls] == [Decimal(expected_target)] * 2
    assert all(book.get_ticket(ticket).stop_loss == Decimal(expected_target) for ticket in (11, 12))


@pytest.mark.asyncio
async def test_basket_be_mixed_sides_rejects_before_origin_eligibility(capture):
    positions = (
        position(ticket=11, direction="BUY", entry="2300.00", stop="2290.00"),
        position(ticket=12, direction="SELL", origin="ea", entry="2310.00", stop="2320.00"),
    )
    provider, simulator, _book, be_provider, calculator, _store = make_basket_runtime(positions)
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/basket_be"))
    assert provider.calls == ["MOCK_GOLD"]
    assert capture.messages[-1][0] == "Action could not be performed: both BUY and SELL positions are open."
    assert capture.messages[-1][1] is None
    assert simulator.stop_calls == []
    assert not app.bot_data["close_preview_handler"].confirmations._pending


@pytest.mark.asyncio
async def test_basket_be_unavailable_cost_rejects_entire_preview(capture):
    positions = (
        position(ticket=11, entry="2300.00", stop="2290.00"),
        position(ticket=12, entry="2310.00", stop="2300.00"),
    )
    provider, simulator, _book, be_provider, calculator, _store = make_basket_runtime(
        positions, unavailable_cost_ticket=12,
    )
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/basket_be"))
    assert "ticket 12: required cost unavailable" in capture.messages[-1][0]
    assert not app.bot_data["close_preview_handler"].confirmations._pending
    assert simulator.stop_calls == []


@pytest.mark.asyncio
async def test_basket_be_rejects_inconsistent_fixture_quotes(capture):
    positions = (
        position(ticket=11, entry="2300.00", stop="2290.00"),
        position(ticket=12, entry="2310.00", stop="2300.00"),
    )
    provider, simulator, _book, be_provider, calculator, store = make_basket_runtime(positions)
    store._snapshots[12] = replace(store.read(12), bid=Decimal("2319.99"))
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/basket_be"))
    assert "mock liquidation quote differs across basket fixtures" in capture.messages[-1][0]
    assert not app.bot_data["close_preview_handler"].confirmations._pending
    assert simulator.stop_calls == []


@pytest.mark.asyncio
async def test_basket_be_preserves_tighter_stop_and_rejects_changed_membership(capture):
    positions = (
        position(ticket=11, entry="2300.00", stop="2290.00"),
        position(ticket=12, entry="2310.00", stop="2306.00"),
    )
    provider, simulator, book, be_provider, calculator, _store = make_basket_runtime(positions)
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/basket_be"))
    preview = capture.messages[-1][0]
    assert "Ticket 12 (BUY, 0.1 lots): current SL 2306 → proposed SL unchanged (already more protective)" in preview
    await dispatch(app, callback_update(confirm_data(capture)))
    assert simulator.stop_calls == [(11, Decimal("2305.00"))]
    assert book.get_ticket(12).stop_loss == Decimal("2306.00")

    provider, simulator, book, be_provider, calculator, _store = make_basket_runtime(positions)
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/basket_be"))
    new_opposite = position(ticket=99, direction="SELL", entry="2310.00", stop="2320.00")
    book._positions[99] = new_opposite
    await dispatch(app, callback_update(confirm_data(capture)))
    assert "basket membership changed" in capture.messages[-1][0]
    assert simulator.stop_calls == []


@pytest.mark.asyncio
async def test_basket_be_duplicate_confirmation_changes_stops_once(capture):
    positions = (
        position(ticket=11, entry="2300.00", stop="2290.00"),
        position(ticket=12, entry="2310.00", stop="2300.00"),
    )
    provider, simulator, _book, be_provider, calculator, _store = make_basket_runtime(positions)
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/basket_be"))
    data = confirm_data(capture)
    await dispatch(app, callback_update(data, update_id=2))
    assert len(simulator.stop_calls) == 2
    await dispatch(app, callback_update(data, update_id=3))
    assert len(simulator.stop_calls) == 2
    assert "already used" in capture.answers[-1][0]


@pytest.mark.asyncio
async def test_basket_be_rechecks_membership_before_each_stop_dispatch(capture):
    positions = (
        position(ticket=11, entry="2300.00", stop="2290.00"),
        position(ticket=12, entry="2310.00", stop="2300.00"),
    )
    provider, simulator, book, be_provider, calculator, _store = make_basket_runtime(positions)
    added = position(ticket=99, entry="2305.00", stop="2295.00")

    def changing_positions(read_number, symbol):
        if read_number == 5:
            book.add_fixture_position(added)
        return book.read_positions(symbol)

    provider._positions = changing_positions
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/basket_be"))
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "Ticket 11: BE verified" in result
    assert "Ticket 12: not applied — basket membership or approved state changed" in result
    assert simulator.stop_calls == [(11, Decimal("2305.00"))]
    assert book.get_ticket(12).stop_loss == Decimal("2300.00")
    assert book.get_ticket(99).stop_loss == Decimal("2295.00")


@pytest.mark.asyncio
async def test_sl_rechecks_membership_before_each_stop_dispatch(capture):
    positions = (
        position(ticket=11, entry="2320.00", stop="2290.00"),
        position(ticket=12, entry="2330.00", stop="2300.00"),
    )
    provider, simulator, book, be_provider, calculator, _store = make_basket_runtime(positions)
    added = position(ticket=99, entry="2305.00", stop="2295.00")

    def changing_positions(read_number, symbol):
        if read_number == 5:
            book.add_fixture_position(added)
        return book.read_positions(symbol)

    provider._positions = changing_positions
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/sl 2315.00"))
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "Ticket 11: SL verified" in result
    assert "Ticket 12: not applied — basket membership or approved state changed" in result
    assert simulator.stop_calls == [(11, Decimal("2315.00"))]
    assert book.get_ticket(12).stop_loss == Decimal("2300.00")


@pytest.mark.asyncio
async def test_basket_be_uses_order_independent_minimum_search_bound(capture):
    positions = (
        position(ticket=11, entry="2300.00", stop="2290.00"),
        position(ticket=12, entry="2310.00", stop="2300.00"),
    )
    provider, _simulator, _book, be_provider, calculator, store = make_basket_runtime(positions)
    store._snapshots[11] = replace(store.read(11), maximum_search_ticks=2000)
    store._snapshots[12] = replace(store.read(12), maximum_search_ticks=1400)
    first = plan_basket_breakeven(
        positions, tuple(be_provider.read(pos.ticket) for pos in positions), calculator, now=1000,
    )
    reversed_positions = tuple(reversed(positions))
    second = plan_basket_breakeven(
        reversed_positions,
        tuple(be_provider.read(pos.ticket) for pos in reversed_positions),
        calculator, now=1000,
    )
    assert all(not plan.eligible for plan in first + second)
    assert all("no shared nonnegative target within bounded search" in plan.reason for plan in first + second)


@pytest.mark.asyncio
async def test_sl_shared_price_previews_confirms_and_leaves_tp_unchanged(capture):
    positions = (
        position(ticket=11, entry="2320.00", stop="2290.00"),
        position(ticket=12, entry="2330.00", stop="2300.00"),
    )
    provider, simulator, book, be_provider, calculator, _store = make_basket_runtime(positions)
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/sl 2315.00"))
    preview = capture.messages[-1][0]
    assert "Shared requested SL: 2315" in preview
    assert "Ticket 11 (BUY, entry 2320): current SL 2290 → proposed SL 2315" in preview
    assert "Ticket 12 (BUY, entry 2330): current SL 2300 → proposed SL 2315" in preview
    assert simulator.stop_calls == []
    await dispatch(app, callback_update(confirm_data(capture)))
    assert simulator.stop_calls == [(11, Decimal("2315.00")), (12, Decimal("2315.00"))]
    assert book.get_ticket(11).take_profit is None
    assert book.get_ticket(12).take_profit is None


@pytest.mark.asyncio
async def test_sl_skips_ticket_when_requested_price_would_loosen_existing_stop(capture):
    positions = (
        position(ticket=11, entry="2320.00", stop="2318.00"),
        position(ticket=12, entry="2330.00", stop="2300.00"),
    )
    provider, simulator, book, be_provider, calculator, _store = make_basket_runtime(positions)
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/sl 2315.00"))
    preview = capture.messages[-1][0]
    assert "Ticket 11 (BUY, entry 2320): skipped — requested SL would loosen existing stop" in preview
    await dispatch(app, callback_update(confirm_data(capture)))
    assert simulator.stop_calls == [(12, Decimal("2315.00"))]
    assert book.get_ticket(11).stop_loss == Decimal("2318.00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "stale", "reason"),
    [("2400.00", False, "stop distance"), ("2315.00", True, "stale")],
)
async def test_sl_invalid_or_stale_preview_has_ticket_reason_and_no_confirmation(
    capture, target, stale, reason,
):
    positions = (position(ticket=11, entry="2420.00", stop="2290.00"),)
    provider, simulator, _book, be_provider, calculator, store = make_basket_runtime(positions)
    if stale:
        fixture = store.read(11)
        store._snapshots[11] = replace(fixture, quote_timestamp=994.0)
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update(f"/sl {target}"))
    assert reason in capture.messages[-1][0]
    assert "Ticket 11" in capture.messages[-1][0]
    assert capture.messages[-1][1] is None
    assert not app.bot_data["close_preview_handler"].confirmations._pending
    assert simulator.stop_calls == []


@pytest.mark.asyncio
async def test_sl_confirmation_rejects_changed_basket_membership(capture):
    positions = (position(ticket=11, entry="2320.00", stop="2290.00"),)
    provider, simulator, book, be_provider, calculator, _store = make_basket_runtime(positions)
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/sl 2315.00"))
    book._positions[99] = position(ticket=99, direction="SELL", entry="2320.00", stop="2330.00")
    await dispatch(app, callback_update(confirm_data(capture)))
    assert "basket membership changed" in capture.messages[-1][0]
    assert simulator.stop_calls == []


@pytest.mark.asyncio
async def test_sl_rejects_mixed_side_basket_before_preview(capture):
    positions = (
        position(ticket=11, direction="BUY", entry="2300.00", stop="2290.00"),
        position(ticket=12, direction="SELL", entry="2320.00", stop="2330.00"),
    )
    provider, simulator, _book, be_provider, calculator, _store = make_basket_runtime(positions)
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/sl 2315.00"))
    assert capture.messages[-1][0] == "Action could not be performed: both BUY and SELL positions are open."
    assert capture.messages[-1][1] is None
    assert simulator.stop_calls == []


@pytest.mark.asyncio
async def test_sl_confirmation_rejects_changed_stop_state(capture):
    positions = (position(ticket=11, entry="2320.00", stop="2290.00"),)
    provider, simulator, book, be_provider, calculator, _store = make_basket_runtime(positions)
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/sl 2315.00"))
    book._positions[11] = replace(book.get_ticket(11), stop_loss=Decimal("2295.00"))
    be_provider._store._snapshots[11] = replace(be_provider._store.read(11), stop_loss=Decimal("2295.00"))
    await dispatch(app, callback_update(confirm_data(capture)))
    assert "inputs changed" in capture.messages[-1][0] or "invalidated" in capture.messages[-1][0]
    assert simulator.stop_calls == []


@pytest.mark.asyncio
async def test_be_now_fresh_fixture_drift_after_callback_revalidation_is_not_dispatched(capture):
    provider, simulator, _book, be_provider, calculator, store = make_breakeven_runtime()
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/be_now"))
    confirm = confirm_data(capture)
    handler = app.bot_data["close_preview_handler"]
    execute_batch = handler._execute_be_now_batch

    async def drift_after_callback_revalidation(preview, action_id):
        fixture_value = store.read(7)
        assert fixture_value is not None
        store._snapshots[7] = replace(fixture_value, bid=fixture_value.bid - Decimal("0.01"))
        return await execute_batch(preview, action_id)

    handler._execute_be_now_batch = drift_after_callback_revalidation
    before = len(simulator.stop_calls)
    await dispatch(app, callback_update(confirm))
    assert len(simulator.stop_calls) == before
    assert "inputs differ from the approved preview" in capture.messages[-1][0]


@pytest.mark.asyncio
async def test_be_now_position_read_failure_records_unresolved_before_any_stop(capture, tmp_path):
    path = tmp_path / "recovery.json"
    journal = CloseRecoveryJournal(path)
    provider, simulator, _book, be_provider, calculator, _store = make_breakeven_runtime()
    original_read = provider._positions

    def fail_executor_read(read_number, symbol):
        if read_number == 3:
            raise RuntimeError("injected fixture read failure")
        return original_read(read_number, symbol)

    provider._positions = fail_executor_read
    app = make_app(provider, FakeClock(), simulator, journal, be_provider, calculator)
    await dispatch(app, command_update("/be_now"))
    await dispatch(app, callback_update(confirm_data(capture)))
    assert "BE uncertain" in capture.messages[-1][0]
    assert simulator.stop_calls == []
    assert journal.blocked
    command_id = next(iter(journal._data["commands"]))
    assert journal.command_record(command_id)["tickets"]["7"]["be_state"] == "UNRESOLVED"


@pytest.mark.asyncio
async def test_be_now_origin_drift_after_confirmation_prevents_stop_change(capture):
    provider, simulator, book, be_provider, calculator, _store = make_breakeven_runtime()
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/be_now"))
    handler = app.bot_data["close_preview_handler"]
    execute_batch = handler._execute_be_now_batch

    async def change_origin_after_callback(preview, action_id):
        current = book.get_ticket(7)
        assert current is not None
        book._positions[7] = replace(current, origin="ea")
        return await execute_batch(preview, action_id)

    handler._execute_be_now_batch = change_origin_after_callback
    await dispatch(app, callback_update(confirm_data(capture)))
    assert "origin is not eligible" in capture.messages[-1][0]
    assert simulator.stop_calls == []
    assert book.get_ticket(7).stop_loss == Decimal("2300.00")


def test_be_dispatching_journal_entry_becomes_unresolved_on_restart(tmp_path):
    path = tmp_path / "be-recovery.json"
    journal = CloseRecoveryJournal(path)
    plan = plan_ticket_close(position(), "close_all", RULES)
    action_id = "c" * 64
    journal.prepare(
        action_id=action_id, confirmation_digest=action_id,
        user_id=111, chat_id=111, environment="local-mock", action="be_now",
        symbol="MOCK_GOLD", tickets=(plan,), be_targets={7: Decimal("2310.25")},
    )
    journal.begin_be_dispatch(action_id, 7, Decimal("2310.25"))

    restarted = CloseRecoveryJournal(path)
    assert restarted.blocked
    record = restarted.command_record(action_id)
    assert record["tickets"]["7"]["be_state"] == "UNRESOLVED"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/close_30_be", "/close_half_be"])
async def test_compound_commands_close_then_verify_be(capture, command):
    provider, simulator, book, be_provider, calculator, store = make_breakeven_runtime()
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update(command))
    assert simulator.calls == [] and simulator.stop_calls == []
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "CLOSE VERIFIED (simulation)" in result
    assert "BE verified" in result
    assert simulator.calls == [7] and len(simulator.stop_calls) == 1
    expected_remaining = Decimal("0.07") if command == "/close_30_be" else Decimal("0.05")
    assert book.get_ticket(7).volume == expected_remaining
    assert store.read(7).stop_loss == Decimal("2310.25")


@pytest.mark.asyncio
async def test_thirty_percent_compound_is_distinct_from_standalone_one_third(capture):
    provider, simulator, book, be_provider, calculator, _store = make_breakeven_runtime(volume="1.00")
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/close_30_be"))
    preview = capture.messages[-1][0]
    assert "close requested 0.3 (30.00%), planned 0.3 (30.00%), remainder 0.7" in preview
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "requested 0.3 (30.00%), planned 0.3 (30.00%), verified closed 0.3 (30.00%), remaining 0.7" in result
    assert simulator.calls == [7]
    assert simulator.stop_calls == [(7, Decimal("2310.25"))]
    assert book.get_ticket(7).volume == Decimal("0.70")

    third_provider, third_simulator, third_book = make_simulated_provider(
        [position(volume="1.00")]
    )
    third_app = make_app(third_provider, FakeClock(), third_simulator)
    await dispatch(third_app, command_update("/close_third"))
    third_preview = capture.messages[-1][0]
    assert "requested 0.33333333 (33.33%); planned 0.33 (33.00%)" in third_preview
    await dispatch(third_app, callback_update(confirm_data(capture)))
    third_result = capture.messages[-1][0]
    assert "requested 0.33333333 (33.33%), planned 0.33 (33.00%), verified closed 0.33 (33.00%)" in third_result
    assert third_simulator.calls == [7]
    assert third_book.get_ticket(7).volume == Decimal("0.67")


@pytest.mark.asyncio
async def test_thirty_percent_compound_short_fill_reports_requested_and_actual_percent(capture):
    provider, simulator, book, be_provider, calculator, _store = make_breakeven_runtime(
        volume="1.00", close_outcome=FixtureOutcome("short_fill", Decimal("0.20"))
    )
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/close_30_be"))
    assert "close requested 0.3 (30.00%), planned 0.3 (30.00%), remainder 0.7" in capture.messages[-1][0]
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "requested 0.3 (30.00%), planned 0.3 (30.00%), verified closed 0.2 (20.00%), remaining 0.8" in result
    assert "BE not attempted — verified short fill" in result
    assert simulator.calls == [7] and simulator.stop_calls == []
    assert book.get_ticket(7).volume == Decimal("0.80")


@pytest.mark.asyncio
async def test_legacy_close_third_be_only_redirects_without_preview_or_read(capture):
    provider, simulator, _book, be_provider, calculator, _store = make_breakeven_runtime()
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/close_third_be"))
    assert capture.messages[-1][0] == "This command was renamed. Use /close_30_be for 30% + BE."
    assert provider.calls == []
    assert be_provider.calls == []
    assert simulator.calls == [] and simulator.stop_calls == []


@pytest.mark.asyncio
async def test_compound_short_fill_keeps_existing_stop_and_skips_be(capture):
    provider, simulator, book, be_provider, calculator, _store = make_breakeven_runtime(
        close_outcome=FixtureOutcome("short_fill", Decimal("0.02"))
    )
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/close_half_be"))
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "SHORT FILL VERIFIED" in result
    assert "BE not attempted — verified short fill" in result
    assert simulator.stop_calls == []
    assert book.get_ticket(7).stop_loss == Decimal("2300.00")


@pytest.mark.asyncio
async def test_compound_preflight_ineligible_cost_skips_close(capture):
    provider, simulator, book, be_provider, calculator, store = make_breakeven_runtime()
    current = store.read(7)
    assert current is not None
    store._post_close[(7, Decimal("0.07"))] = replace(
        store.projected(7, Decimal("0.07")),
        swap_remaining=CostInput("unavailable", None, None),
    )
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/close_30_be"))
    assert capture.messages[-1][0].startswith("No eligible positions for 30% + BE.")
    assert "swap_remaining" in capture.messages[-1][0]
    assert capture.messages[-1][1] is None
    assert simulator.calls == [] and simulator.stop_calls == []
    assert book.get_ticket(7).volume == Decimal("0.10")


@pytest.mark.asyncio
async def test_compound_verified_close_then_be_rejection_reports_both_legs(capture):
    provider, simulator, book, be_provider, calculator, _store = make_breakeven_runtime(outcome="rejected")
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/close_half_be"))
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "CLOSE VERIFIED (simulation)" in result
    assert "BE rejected" in result and "existing SL 2300 verified unchanged" in result
    assert simulator.calls == [7] and simulator.stop_calls == [(7, Decimal("2310.25"))]
    assert book.get_ticket(7).volume == Decimal("0.05")


@pytest.mark.asyncio
async def test_compound_uncertain_be_halts_batch_and_blocks_replay(capture, tmp_path):
    path = tmp_path / "recovery.json"
    journal = CloseRecoveryJournal(path)
    provider, simulator, book, be_provider, calculator, _store = make_breakeven_runtime(outcome="uncertain_before_change")
    app = make_app(provider, FakeClock(), simulator, journal, be_provider, calculator)
    await dispatch(app, command_update("/close_half_be"))
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "CLOSE VERIFIED (simulation)" in result
    assert "BE uncertain" in result and "No retry sent" in result
    assert journal.blocked
    assert simulator.calls == [7] and len(simulator.stop_calls) == 1
    assert book.get_ticket(7).volume == Decimal("0.05")


@pytest.mark.asyncio
async def test_compound_uncertain_close_never_attempts_be(capture):
    provider, simulator, book, be_provider, calculator, _store = make_breakeven_runtime(
        close_outcome=FixtureOutcome("uncertain_before_change")
    )
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/close_half_be"))
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "UNCERTAIN (simulation)" in result
    assert "BE not attempted" in result
    assert simulator.calls == [7] and simulator.stop_calls == []
    assert book.get_ticket(7).volume == Decimal("0.10")
    assert app.bot_data["close_preview_handler"].recovery_journal.blocked


@pytest.mark.asyncio
async def test_compound_close_result_journal_failure_reports_be_not_attempted(capture, tmp_path, monkeypatch):
    journal = CloseRecoveryJournal(tmp_path / "compound-recovery.json")
    provider, simulator, book, be_provider, calculator, _store = make_breakeven_runtime()
    app = make_app(provider, FakeClock(), simulator, journal, be_provider, calculator)
    await dispatch(app, command_update("/close_half_be"))

    def fail_record(*args, **kwargs):
        raise CloseJournalError("injected result persistence failure")

    monkeypatch.setattr(journal, "record_ticket", fail_record)
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "close verification could not be durably recorded" in result
    assert "BE not attempted" in result
    assert simulator.calls == [7] and simulator.stop_calls == []
    assert book.get_ticket(7).volume == Decimal("0.05")


@pytest.mark.asyncio
async def test_compound_uncertain_be_halts_later_ticket_closes(capture):
    provider, simulator, book, be_provider, calculator, store = make_breakeven_runtime(
        outcome="uncertain_before_change"
    )
    second = replace(
        position(ticket=8), stop_loss=Decimal("2300.00"), take_profit=Decimal("2350.00")
    )
    book.add_fixture_position(second)
    first_fixture = store.read(7)
    assert first_fixture is not None
    second_fixture = replace(first_fixture, ticket=8, volume=second.volume)
    store._snapshots[8] = second_fixture
    for remainder in (Decimal("0.07"), Decimal("0.05")):
        store._post_close[(8, remainder)] = replace(second_fixture, volume=remainder)

    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/close_half_be"))
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "Ticket 7: BE uncertain" in result
    assert "Ticket 8: NOT PROCESSED" in result
    assert simulator.calls == [7]
    assert simulator.stop_calls == [(7, Decimal("2310.25"))]
    assert book.get_ticket(7).volume == Decimal("0.05")
    assert book.get_ticket(8).volume == Decimal("0.10")


@pytest.mark.asyncio
async def test_uncertain_be_after_state_change_is_verified_from_fresh_state(capture):
    provider, simulator, book, be_provider, calculator, store = make_breakeven_runtime(outcome="uncertain_after_change")
    app = make_app(provider, FakeClock(), simulator, breakeven_provider=be_provider, profit_calculator=calculator)
    await dispatch(app, command_update("/be_now"))
    await dispatch(app, callback_update(confirm_data(capture)))
    result = capture.messages[-1][0]
    assert "BE verified" in result and "response uncertain" in result
    assert book.get_ticket(7).stop_loss == Decimal("2310.25")
    assert not app.bot_data["close_preview_handler"].recovery_journal.blocked


@pytest.mark.asyncio
async def test_be_provider_mode_rejects_mt5_demo_before_any_simulated_stop():
    provider, simulator, _book, be_provider, calculator, _store = make_breakeven_runtime()
    config = replace(make_config(), provider_mode="mt5-demo")
    with pytest.raises(ValueError, match="explicit mock provider mode"):
        build_application(config, provider, simulator, CloseRecoveryJournal(Path("unused")), be_provider, calculator)
    assert simulator.stop_calls == []
