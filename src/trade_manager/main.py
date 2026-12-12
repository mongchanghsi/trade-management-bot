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
from .mock_analysis import BrokerAnalysisHandler
from .mock_provider import MockPositionProvider, mock_fixture
from .models import PositionProvider, PositionProviderUnavailable
from .mt5_provider import WindowsMT5PositionProvider
from .mt5_analysis import MT5BrokerAnalysis
from .mt5_execution import MT5TradeExecutor
from .polling import process_updates
from .status import StatusHandler, register_help_handler, register_status_handlers
from .tp_ladder import TPLadderHandler, register_tp_ladder_handlers
from .update_cursor import UpdateCursor


def build_application(
    config: AppConfig,
    provider: PositionProvider,
    simulator: MockCloseSimulator | None = None,
    recovery_journal: CloseRecoveryJournal | None = None,
    breakeven_provider: MockBreakevenProvider | None = None,
    profit_calculator: LinearFixtureProfitCalculator | None = None,
    executor: MT5TradeExecutor | None = None,
    broker_analysis: MT5BrokerAnalysis | None = None,
) -> Application:
    provider_config = getattr(provider, "config", None)
    if executor is not None and (
        not isinstance(provider_config, AppConfig)
        or _write_identity(config) != _write_identity(provider_config)
    ):
        raise ValueError("MT5 provider identity does not match the application environment")
    if executor is not None:
        if recovery_journal is None or executor.recovery_journal is not recovery_journal:
            raise ValueError("MT5 executor and command handlers must share a configured recovery journal")
        if executor.provider is not provider:
            raise ValueError("MT5 executor must use the application's verified position provider")
        if _write_identity(config) != _write_identity(executor.config):
            raise ValueError("MT5 executor identity does not match the application environment")
        if config.environment == "prod" and not config.prod_writes_enabled:
            raise ValueError("production writes are disabled for this application")
    if broker_analysis is not None and (
        broker_analysis.provider is not provider
        or not isinstance(provider_config, AppConfig)
        or _write_identity(config) != _write_identity(provider_config)
    ):
        raise ValueError("broker analysis provider identity does not match the application environment")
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
        executor=executor,
    )
    register_status_handlers(
        application,
        StatusHandler(
            config,
            provider,
            action_buttons_enabled=(
                close_handler.action_flows_enabled
                or (
                    config.environment in {"uat", "prod"}
                    and config.provider_mode == "mt5-demo"
                    and not provider.is_simulated
                )
            ),
            available_actions=(
                frozenset({
                    "close_all", "close_third", "close_half", "be_now",
                    "basket_be", "close_30_be", "close_half_be", "risk",
                })
                if close_handler.action_flows_enabled
                or (
                    config.environment in {"uat", "prod"}
                    and config.provider_mode == "mt5-demo"
                    and not provider.is_simulated
                )
                else frozenset()
            ),
            breakeven_provider=breakeven_provider,
            profit_calculator=profit_calculator,
            broker_analysis=broker_analysis,
        ),
    )
    register_close_preview_handlers(application, close_handler)
    tp_handler = TPLadderHandler(
        config, provider, rules=close_handler.rules,
        simulator=simulator, recovery_journal=recovery_journal,
        executor=executor,
    )
    register_tp_ladder_handlers(application, tp_handler)
    mock_analysis_available = (
        config.environment in {"local", "local-mock"}
        and config.provider_mode == "mock"
        and provider.is_simulated
    )
    register_help_handler(
        application,
        config,
        {
            "tp": tp_handler._planning_enabled(),
            "sl": close_handler._write_available() and (
                close_handler.executor is not None or close_handler.action_flows_enabled
            ),
            "risk": broker_analysis is not None or mock_analysis_available,
            "calc": broker_analysis is not None or mock_analysis_available,
            "close_all": "close_all" in close_handler.available_action_names,
            "close_third": "close_third" in close_handler.available_action_names,
            "close_half": "close_half" in close_handler.available_action_names,
            "be_now": "be_now" in close_handler.available_action_names,
            "basket_be": close_handler.action_flows_enabled,
            "close_30_be": close_handler.action_flows_enabled,
            "close_half_be": close_handler.action_flows_enabled,
        },
    )
    if broker_analysis is not None:
        register_analysis_handlers(application, BrokerAnalysisHandler(config, broker_analysis))
    else:
        register_analysis_handlers(
            application,
            MockAnalysisHandler(config, provider, breakeven_provider, profit_calculator),
        )
    return application


def _write_identity(config: AppConfig) -> tuple[object, ...]:
    """Fields that must agree before a Telegram handler can dispatch an MT5 write."""

    return (
        config.environment,
        config.provider_mode,
        config.symbol,
        config.mt5_terminal_exe,
        config.mt5_expected_data_path,
        config.mt5_expected_login,
        config.mt5_expected_server,
        config.mt5_expected_account_mode,
        config.mt5_expected_terminal_build,
        config.mt5_expected_package_version,
        config.mt5_uat_tick_timestamp_offset_minutes,
        config.mt5_uat_tick_timestamp_offset_server,
        config.mt5_portable,
        config.prod_writes_enabled,
    )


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
        recovery_journal = CloseRecoveryJournal(config.mock_close_journal_path)
    executor = None
    broker_analysis = None
    if isinstance(provider, WindowsMT5PositionProvider):
        try:
            provider.connect()
        except PositionProviderUnavailable:
            # Keep STATUS available so an immediate read can report unavailable;
            # every read retries and revalidates identity before returning data.
            logging.getLogger(__name__).warning("MT5 demo provider unavailable at startup")
        broker_analysis = MT5BrokerAnalysis(provider)
        if config.environment == "uat" or (config.environment == "prod" and config.prod_writes_enabled):
            try:
                executor = MT5TradeExecutor(
                    config, provider, recovery_journal=recovery_journal,
                )
            except Exception as error:
                logging.getLogger(__name__).error(
                    "event=mt5_executor_unavailable environment=%s reason=%s",
                    config.environment, type(error).__name__,
                )
    application = build_application(
        config, provider, simulator, recovery_journal, breakeven_provider, profit_calculator,
        executor, broker_analysis,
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
