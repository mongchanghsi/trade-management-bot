"""Read-only mock P/L and margin-call price estimates for an exact-symbol basket."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from .auth import authorized_private
from .breakeven import (
    CostInput, ProfitCalculator, estimate_basket_pnl, solve_basket_price_for_net,
)
from .config import AppConfig
from .models import PositionProvider, PositionSnapshot
from .mock_breakeven import MockBreakevenProvider

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MockAccountSnapshot:
    """Fictional fixed account inputs; never sourced from MT5."""

    current_equity: Decimal | None
    used_margin: Decimal | None
    margin_call_threshold: Decimal | None
    threshold_type: Literal["equity_percent_used_margin", "unavailable"]
    account_currency: str | None
    other_exposure_pnl: Decimal | None


DEFAULT_MOCK_ACCOUNT = MockAccountSnapshot(
    current_equity=Decimal("1000"),
    used_margin=Decimal("1000"),
    margin_call_threshold=Decimal("50"),
    threshold_type="equity_percent_used_margin",
    account_currency="USD",
    other_exposure_pnl=Decimal("0"),
)


class MockAnalysisHandler:
    """Authorized, read-only /calc and /risk commands; no execution surface."""

    def __init__(
        self,
        config: AppConfig,
        provider: PositionProvider,
        breakeven_provider: MockBreakevenProvider | None,
        calculator: ProfitCalculator | None,
        account: MockAccountSnapshot = DEFAULT_MOCK_ACCOUNT,
        *,
        clock=time.monotonic,
    ) -> None:
        self.config = config
        self.provider = provider
        self.breakeven_provider = breakeven_provider
        self.calculator = calculator
        self.account = account
        self.clock = clock

    async def calc_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message, user, chat = update.effective_message, update.effective_user, update.effective_chat
        if message is None or user is None or chat is None:
            return
        if not authorized_private(self.config, user.id, chat.type):
            await message.reply_text("This command is available only to the authorized user in a private chat.")
            return
        if len(context.args) != 1:
            await message.reply_text("Usage: /calc <signed_amount>\nExample: /calc -25.00")
            return
        try:
            target = Decimal(context.args[0])
        except (InvalidOperation, ValueError):
            await message.reply_text("Target P/L must be a signed number. Example: /calc -25.00")
            return
        if not target.is_finite():
            await message.reply_text("Target P/L must be finite. Example: /calc -25.00")
            return
        positions, error = self._fresh_positions()
        if error:
            await message.reply_text(error)
            return
        estimate, reason, fixtures = self._estimate(positions)
        if estimate is None:
            await message.reply_text(f"Unavailable — {reason}.")
            return
        if estimate.current_net >= target:
            await message.reply_text(
                f"{self._label()} current basket P/L: {estimate.current_net} {estimate.currency}; "
                f"target: {target} {estimate.currency}. Target already met at {_price(estimate.current_price)}. "
                "Mock price P/L plus configured mock commission, fee, and swap inputs; no position changed."
            )
            return
        price, _current, reason = solve_basket_price_for_net(
            positions, fixtures, self.calculator, target, now=self.clock(),
        )
        if price is None:
            await message.reply_text(f"Unavailable — {reason or 'no valid mock price found'}. No position changed.")
            return
        await message.reply_text(
            f"SIMULATED /calc {self.config.symbol}: current P/L {estimate.current_net} {estimate.currency}; "
            f"target P/L {target} {estimate.currency}; estimated price {_price(price)}. "
            "Includes the fixture price-P/L model plus signed entry commission, fees, accrued swap, and "
            "fictional exit commission/fee tariffs. Estimate only; no position changed."
        )

    async def risk_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        message, user, chat = update.effective_message, update.effective_user, update.effective_chat
        if message is None or user is None or chat is None:
            return
        if not authorized_private(self.config, user.id, chat.type):
            await message.reply_text("This command is available only to the authorized user in a private chat.")
            return
        positions, error = self._fresh_positions()
        if error:
            await message.reply_text(error)
            return
        estimate, reason, fixtures = self._estimate(positions)
        if estimate is None:
            await message.reply_text(f"Unavailable — {reason}.")
            return
        account = self.account
        if (
            account.current_equity is None or account.used_margin is None
            or account.margin_call_threshold is None or account.account_currency is None
            or account.other_exposure_pnl is None
        ):
            await message.reply_text("Unavailable — mock account snapshot has missing equity, margin, threshold, currency, or exposure inputs.")
            return
        values = (account.current_equity, account.used_margin, account.margin_call_threshold, account.other_exposure_pnl)
        if any(not value.is_finite() for value in values):
            await message.reply_text("Unavailable — mock account snapshot contains a non-finite value.")
            return
        if account.threshold_type != "equity_percent_used_margin":
            await message.reply_text("Unavailable — threshold type is not the documented equity-to-used-margin percentage.")
            return
        if account.account_currency != estimate.currency:
            await message.reply_text("Unavailable — mock account and basket currencies differ.")
            return
        if account.used_margin <= 0 or account.margin_call_threshold <= 0:
            await message.reply_text("Unavailable — used margin and the margin-call threshold must be positive.")
            return
        if account.other_exposure_pnl != 0:
            await message.reply_text("Unavailable — nonzero other exposure is outside the mock price model.")
            return
        threshold_equity = account.used_margin * account.margin_call_threshold / Decimal("100")
        if account.current_equity <= threshold_equity:
            await message.reply_text(
                f"SIMULATED /risk: account is already at or beyond the margin-call threshold "
                f"({account.current_equity} {estimate.currency} equity; threshold {threshold_equity} {estimate.currency}). "
                "This is not a stop-out threshold."
            )
            return
        target_net = estimate.current_net + threshold_equity - account.current_equity
        price, _current, reason = solve_basket_price_for_net(
            positions, fixtures, self.calculator, target_net, now=self.clock(),
        )
        if price is None:
            await message.reply_text(f"Unavailable — {reason or 'no valid margin-call price found'}.")
            return
        await message.reply_text(
            f"SIMULATED /risk {self.config.symbol}: estimated margin-call price {_price(price)}. "
            f"Mock equity {account.current_equity} {estimate.currency}, used margin {account.used_margin} "
            f"{estimate.currency}, threshold {account.margin_call_threshold}% equity/used-margin. "
            "Assumptions: only this exact-symbol basket changes with price; used margin stays fixed; other exposure is explicitly zero; "
            "fixture P/L includes configured mock costs. This is not a stop-out estimate and changes no position."
        )

    def _fresh_positions(self) -> tuple[tuple[PositionSnapshot, ...], str | None]:
        if (
            self.config.environment not in {"local", "local-mock"}
            or self.config.provider_mode != "mock"
            or not self.provider.is_simulated
        ):
            return (), "Unavailable — price estimates are enabled only for local mock fixtures"
        try:
            positions = tuple(
                item for item in self.provider.read_positions(self.config.symbol)
                if item.symbol == self.config.symbol
            )
        except Exception:
            return (), "Positions are unavailable."
        if not positions:
            return (), f"No open positions for {self.config.symbol}."
        if len({position.ticket for position in positions}) != len(positions):
            return (), "Unavailable — duplicate position tickets were returned by the mock provider."
        if len({position.direction for position in positions}) > 1:
            return (), "Action could not be performed: both BUY and SELL positions are open."
        return positions, None

    def _fixtures(self, positions: tuple[PositionSnapshot, ...]):
        assert self.breakeven_provider is not None
        return tuple(self.breakeven_provider.read(position.ticket) for position in positions)

    def _estimate(self, positions: tuple[PositionSnapshot, ...]):
        if self.breakeven_provider is None or self.calculator is None:
            return None, "mock cost/quote calculator is not configured", ()
        try:
            fixtures = self._fixtures(positions)
            estimate, reason = estimate_basket_pnl(
                positions, fixtures, self.calculator, now=self.clock(),
            )
            return estimate, reason, fixtures
        except Exception:
            return None, "mock cost, quote, or profit inputs are unavailable", ()

    def _label(self) -> str:
        return f"SIMULATED {self.config.symbol}"


def register_analysis_handlers(application: Application, handler: MockAnalysisHandler) -> None:
    application.bot_data["mock_analysis_handler"] = handler
    application.add_handler(CommandHandler("calc", _calc_command))
    application.add_handler(CommandHandler("risk", _risk_command))


async def _calc_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.application.bot_data["mock_analysis_handler"].calc_command(update, context)


async def _risk_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.application.bot_data["mock_analysis_handler"].risk_command(update, context)


def _price(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.01")), "f")
