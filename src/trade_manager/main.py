"""STATUS bot entry point with environment-derived mock or Windows MT5 provider."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import replace
from decimal import Decimal
from logging.handlers import RotatingFileHandler

from dotenv import load_dotenv
from telegram.ext import Application

from .breakeven import BreakevenFixture, CostInput, LinearFixtureProfitCalculator
from .close_preview import ClosePreviewHandler, VolumeRules, register_close_preview_handlers
from .config import AppConfig
from .close_recovery import CloseRecoveryJournal
from .mock_execution import MockCloseSimulator, SimulatedPositionBook
from .mock_breakeven import MockBreakevenProvider, MockBreakevenStore
from .mock_analysis import MockAnalysisHandler, register_analysis_handlers
from .mock_provider import MockPositionProvider, mock_fixture
from .models import PositionProvider, PositionProviderUnavailable
from .mt5_provider import WindowsMT5PositionProvider
from .polling import process_updates
from .status import StatusHandler, register_status_handlers
from .tp_ladder import TPLadderHandler, register_tp_ladder_handlers
from .update_cursor import UpdateCursor


def build_application(
    config: AppConfig,
    provider: PositionProvider,
    simulator: MockCloseSimulator | None = None,
    recovery_journal: CloseRecoveryJournal | None = None,
    breakeven_provider: MockBreakevenProvider | None = None,
    profit_calculator: LinearFixtureProfitCalculator | None = None,
) -> Application:
    application = Application.builder().token(config.bot_token).updater(None).build()
    close_handler = ClosePreviewHandler(
        config,
        provider,
        VolumeRules(
            symbol=config.symbol,
            minimum=Decimal("0.01"),
            maximum=Decimal("100.00"),
            step=Decimal("0.01"),
        ),
        simulator=simulator,
        recovery_journal=recovery_journal,
        breakeven_provider=breakeven_provider,
        profit_calculator=profit_calculator,
    )
    register_status_handlers(
        application,
        StatusHandler(
            config,
            provider,
            action_buttons_enabled=close_handler.action_flows_enabled,
        ),
    )
    register_close_preview_handlers(application, close_handler)
    register_tp_ladder_handlers(
        application,
        TPLadderHandler(
            config, provider, rules=close_handler.rules,
            simulator=simulator, recovery_journal=recovery_journal,
        ),
    )
    register_analysis_handlers(
        application,
        MockAnalysisHandler(config, provider, breakeven_provider, profit_calculator),
    )
    return application


def create_position_provider(config: AppConfig) -> PositionProvider:
    """Select exactly one configured provider; never silently fall back to mock."""

    if config.provider_mode == "mock":
        return MockPositionProvider(mock_fixture(config.symbol, config.mock_scenario))
    if config.provider_mode == "mt5-demo":
        if os.name != "nt":
            raise RuntimeError(f"The {config.environment} MT5 provider can run only on Windows")
        return WindowsMT5PositionProvider(config)
    raise ValueError("Unsupported environment-derived position provider")


def create_mock_runtime(
    config: AppConfig,
) -> tuple[MockPositionProvider, MockCloseSimulator, MockBreakevenProvider, LinearFixtureProfitCalculator]:
    """Create separate read-only and simulation ports over in-memory fixtures."""

    if config.environment not in {"local", "local-mock"} or config.provider_mode != "mock":
        raise ValueError("Simulated trade actions are available only in TRADE_MANAGER_ENVIRONMENT=local")

    positions = list(mock_fixture(config.symbol, config.mock_scenario))
    positions[0] = replace(positions[0], stop_loss=Decimal("2300.00"))
    book = SimulatedPositionBook(tuple(positions))
    currency = "USD"
    zero = CostInput("known_zero", Decimal("0"), currency)
    current_snapshots: dict[int, BreakevenFixture] = {}
    for position in positions:
        buy = position.direction == "BUY"
        current_snapshots[position.ticket] = BreakevenFixture(
            ticket=position.ticket,
            position_id=position.position_id,
            symbol=config.symbol,
            direction=position.direction,  # type: ignore[arg-type]
            volume=position.volume,
            entry_price=position.entry_price,
            stop_loss=position.stop_loss,
            take_profit=position.take_profit,
            account_currency=currency,
            bid=position.current_price if buy else position.current_price - Decimal("0.10"),
            ask=position.current_price + Decimal("0.10") if buy else position.current_price,
            quote_timestamp=time.monotonic(),
            point=Decimal("0.01"),
            tick_size=Decimal("0.01"),
            price_grid_origin=Decimal("0"),
            digits=2,
            stops_level_points=0,
            freeze_level_points=0,
            entry_commission=zero,
            fees_remaining=zero,
            swap_remaining=zero,
            exit_commission_per_lot=zero,
            exit_fees_per_lot=zero,
        )
    current = current_snapshots[positions[0].ticket]
    post_close = {
        (positions[0].ticket, Decimal("0.07")): replace(current, volume=Decimal("0.07")),
        (positions[0].ticket, Decimal("0.05")): replace(current, volume=Decimal("0.05")),
    }
    be_store = MockBreakevenStore(current_snapshots, post_close)
    be_provider = MockBreakevenProvider(be_store)
    provider = MockPositionProvider(lambda _read_number, symbol: book.read_positions(symbol))
    simulator = MockCloseSimulator(book, breakeven_store=be_store)
    profit_calculator = LinearFixtureProfitCalculator(Decimal("100"))
    return provider, simulator, be_provider, profit_calculator


async def run_bot(config: AppConfig) -> None:
    """Run polling only when explicitly invoked by the user."""

    cursor = UpdateCursor(config.update_cursor_path)
    if config.provider_mode == "mock":
        provider, simulator, breakeven_provider, profit_calculator = create_mock_runtime(config)
        recovery_journal = CloseRecoveryJournal(config.mock_close_journal_path)
    else:
        provider = create_position_provider(config)
        simulator = None
        breakeven_provider = None
        profit_calculator = None
        recovery_journal = None
    if isinstance(provider, WindowsMT5PositionProvider):
        try:
            provider.connect()
        except PositionProviderUnavailable:
            # Keep STATUS available so an immediate read can report unavailable;
            # every read retries and revalidates identity before returning data.
            logging.getLogger(__name__).warning("MT5 demo provider unavailable at startup")
    application = build_application(
        config, provider, simulator, recovery_journal, breakeven_provider, profit_calculator
    )
    await application.initialize()
    await application.start()
    try:
        while True:
            updates = await application.bot.get_updates(
                offset=cursor.next_offset,
                timeout=30,
                allowed_updates=["message", "callback_query"],
            )
            await process_updates(updates, application, cursor)
    finally:
        await application.stop()
        await application.shutdown()
        if isinstance(provider, WindowsMT5PositionProvider):
            provider.disconnect()


def main() -> None:
    load_dotenv()
    config = AppConfig.from_environment()
    config.log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            RotatingFileHandler(config.log_path, maxBytes=1_000_000, backupCount=5, encoding="utf-8"),
        ],
    )
    asyncio.run(run_bot(config))


if __name__ == "__main__":
    main()
