"""Authorized immediate read-only STATUS handler and presentation."""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from decimal import Decimal

from telegram import ReplyKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

from .auth import authorized_private
from .breakeven import ProfitCalculator, estimate_basket_pnl, solve_basket_price_for_net
from .config import AppConfig
from .models import PositionProvider, PositionProviderUnavailable, PositionSnapshot
from .mock_breakeven import MockBreakevenProvider
from .mt5_analysis import MT5AnalysisUnavailable, MT5BrokerAnalysis

STATUS_HANDLER_KEY = "status_handler"
CALLBACK_PREFIX = "status:"
LOGGER = logging.getLogger(__name__)
TELEGRAM_TEXT_LIMIT = 3900
ACTION_BUTTON_ROWS = (
    (("CLOSE ALL", "close_all"), ("CLOSE 1/3", "close_third"), ("CLOSE 1/2", "close_half")),
    (("BE NOW", "be_now"), ("BASKET BE", "basket_be")),
    (("30% + BE", "close_30_be"), ("50% + BE", "close_half_be")),
    (("RISK", "risk"),),
)


class StatusHandler:
    """Immediate read-only STATUS and harmless rejection of legacy callbacks."""

    def __init__(
        self,
        config: AppConfig,
        provider: PositionProvider,
        *,
        action_buttons_enabled: bool = False,
        available_actions: frozenset[str] | None = None,
        breakeven_provider: MockBreakevenProvider | None = None,
        profit_calculator: ProfitCalculator | None = None,
        broker_analysis: MT5BrokerAnalysis | None = None,
        clock=time.monotonic,
    ) -> None:
        self.config = config
        self.provider = provider
        self.action_buttons_enabled = action_buttons_enabled
        self.available_actions = available_actions or frozenset()
        self.breakeven_provider = breakeven_provider
        self.profit_calculator = profit_calculator
        self.broker_analysis = broker_analysis
        self.clock = clock

    async def command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        user = update.effective_user
        chat = update.effective_chat
        if message is None or user is None or chat is None:
            return
        if not self._authorized_private(user.id, chat.type):
            LOGGER.warning("event=status_rejected reason=unauthorized")
            await message.reply_text(
                "This command is available only to the authorized user in a private chat.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        if context.args:
            LOGGER.info("event=status_rejected reason=invalid_command actor_id=%s environment=%s", user.id, self.config.environment)
            await message.reply_text("Usage: /start or /status", reply_markup=self._action_keyboard())
            return

        LOGGER.info("event=status_requested actor_id=%s environment=%s", user.id, self.config.environment)
        await self._read_and_reply(message, self.config.symbol)

    async def start_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.command(update, context)

    async def callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None or not query.data:
            return
        user = update.effective_user
        chat = update.effective_chat
        if user is None or chat is None or not self._authorized_private(user.id, chat.type):
            LOGGER.warning("event=status_callback_rejected reason=unauthorized")
            await query.answer("Not authorized for this private request.", show_alert=True)
            return

        # Compatibility for confirmation buttons issued by older bot versions.
        # STATUS no longer has a confirmation token or callback read path.
        LOGGER.info("event=status_legacy_callback_rejected actor_id=%s environment=%s", user.id, self.config.environment)
        await query.answer("This STATUS button has expired. Send /status for a fresh read.", show_alert=True)

    async def _read_and_reply(self, target: object, symbol: str) -> None:
        """Read a fresh snapshot once and reply directly to a message or legacy query."""
        try:
            positions = self.provider.read_positions(symbol)
        except PositionProviderUnavailable:
            LOGGER.info("event=status_result outcome=unavailable environment=%s", self.config.environment)
            await self._reply(target, self._unavailable_text(symbol), reply_markup=self._action_keyboard())
            return
        except Exception:
            # Do not leak provider exception details or position data to logs/chat.
            LOGGER.error("event=status_result outcome=unavailable environment=%s", self.config.environment)
            await self._reply(target, self._unavailable_text(symbol), reply_markup=self._action_keyboard())
            return

        matching = tuple(position for position in positions if position.symbol == symbol)
        LOGGER.info(
            "event=status_result outcome=%s environment=%s",
            "positions" if matching else "empty",
            self.config.environment,
        )
        broker_snapshot = None
        broker_analysis_error = None
        if matching and self.broker_analysis is not None:
            try:
                broker_snapshot = self.broker_analysis.read_snapshot()
            except MT5AnalysisUnavailable as error:
                broker_analysis_error = str(error)
            except Exception:
                broker_analysis_error = "verified broker analysis inputs are unavailable"
        await self._reply(
            target,
            self._format_positions(
                symbol, matching, broker_snapshot=broker_snapshot,
                broker_analysis_error=broker_analysis_error,
            ),
            reply_markup=self._action_keyboard(),
        )

    def _action_keyboard(self) -> ReplyKeyboardMarkup | ReplyKeyboardRemove:
        if not self.action_buttons_enabled or not self.available_actions:
            return ReplyKeyboardRemove()
        rows = [
            [label for label, action in row if action in self.available_actions]
            for row in ACTION_BUTTON_ROWS
        ]
        return ReplyKeyboardMarkup(
            [row for row in rows if row],
            resize_keyboard=True,
            is_persistent=True,
            one_time_keyboard=False,
        )

    def _authorized_private(self, user_id: int, chat_type: str) -> bool:
        return authorized_private(self.config, user_id, chat_type)

    async def _reply(
        self,
        target: object,
        text: str,
        *,
        reply_markup: ReplyKeyboardMarkup | ReplyKeyboardRemove | None = None,
    ) -> None:
        message = getattr(target, "message", target)
        if message is not None:
            chunks = _split_message(text)
            for index, chunk in enumerate(chunks):
                kwargs = {"reply_markup": reply_markup} if index == len(chunks) - 1 and reply_markup is not None else {}
                await message.reply_text(chunk, **kwargs)

    def _unavailable_text(self, symbol: str) -> str:
        prefix = "SIMULATED · " if self.provider.is_simulated else ""
        return f"{prefix}{symbol}\nPositions are unavailable because the provider could not be reached."

    def _format_positions(
        self,
        symbol: str,
        positions: Sequence[PositionSnapshot],
        *,
        broker_snapshot=None,
        broker_analysis_error: str | None = None,
    ) -> str:
        prefix = "SIMULATED · " if self.provider.is_simulated else ""
        if not positions:
            return f"{prefix}{symbol} · 0 positions\nNo open positions."

        sides = {position.direction for position in positions}
        side = next(iter(sides)) if len(sides) == 1 else "Mixed BUY/SELL"
        total_lots = sum((position.volume for position in positions), Decimal("0"))
        floating = _sum_known(position.floating_pl for position in positions)
        currency = self._account_currency(positions, broker_snapshot)
        stop = _shared_level(position.stop_loss for position in positions)
        tp_lines = _tp_levels(positions, mixed_sides=len(sides) > 1)
        breakeven = self._basket_breakeven(
            positions, mixed_sides=len(sides) > 1, broker_snapshot=broker_snapshot,
            broker_analysis_error=broker_analysis_error,
        )
        count_label = "position" if len(positions) == 1 else "positions"
        return "\n".join((
            f"{prefix}✅ {len(positions)} {side} {count_label} on {symbol} · {_number(total_lots)} lots · "
            f"Floating {_money(floating, currency)}",
            f"Levels: SL {stop} · " + " · ".join(tp_lines),
            f"Basket breakeven: {breakeven}",
        ))

    def _account_currency(self, positions: Sequence[PositionSnapshot], broker_snapshot) -> str | None:
        if self.broker_analysis is not None:
            if broker_snapshot is not None:
                return broker_snapshot.account_currency
            return None
        if self.breakeven_provider is not None:
            try:
                fixtures = tuple(self.breakeven_provider.read(item.ticket) for item in positions)
                currencies = {item.account_currency for item in fixtures if item is not None}
                if (
                    len(fixtures) == len(positions)
                    and all(item is not None and item.account_currency.strip() for item in fixtures)
                    and len(currencies) == 1
                ):
                    return next(iter(currencies))
            except Exception:
                return None
        return None

    def _basket_breakeven(
        self, positions: Sequence[PositionSnapshot], *, mixed_sides: bool, broker_snapshot,
        broker_analysis_error: str | None = None,
    ) -> str:
        if mixed_sides:
            return "unavailable (both BUY and SELL positions are open)"
        if self.broker_analysis is not None:
            if broker_snapshot is None:
                if broker_analysis_error and "quote" in broker_analysis_error.lower():
                    return f"unavailable ({_safe_quote_failure_reason(broker_analysis_error)})"
                return "unavailable (verified quote or broker inputs are unavailable)"
            # The broker adapter cannot attribute commission and fees to the
            # remaining volume, so a cost-adjusted target is not established.
            return "unavailable (broker commission/fee inputs are unavailable)"
        if self.breakeven_provider is None or self.profit_calculator is None:
            return "unavailable (cost or quote inputs are unavailable)"
        try:
            typed = tuple(positions)
            fixtures = tuple(self.breakeven_provider.read(item.ticket) for item in typed)
            estimate, reason = estimate_basket_pnl(
                typed, fixtures, self.profit_calculator, now=self.clock(),
            )
            if estimate is None:
                return "unavailable" if not reason else f"unavailable ({reason})"
            target, _, reason = solve_basket_price_for_net(
                typed, fixtures, self.profit_calculator, Decimal("0"), now=self.clock(),
            )
            if target is None:
                return "unavailable" if not reason else f"unavailable ({reason})"
            distance = abs(target - estimate.current_price)
            quote_side = "Bid" if estimate.side == "BUY" else "Ask"
            return f"{_number(target)} ({_number(distance)} price units from {quote_side})"
        except Exception:
            return "unavailable (cost or quote inputs are unavailable)"


def _display(value: Decimal | None) -> str:
    return "Unavailable" if value is None else format(value, "f")


def _number(value: Decimal) -> str:
    if not value.is_finite():
        return "Unavailable"
    return format(value.normalize(), "f") if value else "0"


def _sum_known(values) -> Decimal | None:
    items = tuple(values)
    if any(value is None or not value.is_finite() for value in items):
        return None
    return sum(items, Decimal("0"))


def _money(value: Decimal | None, currency: str | None) -> str:
    if value is None or not value.is_finite():
        return "Unavailable"
    amount = abs(value).quantize(Decimal("0.01"))
    sign = "−" if value < 0 else "+"
    # STATUS-only display fallback. This does not supply currency to any
    # calculator, cost model, conversion, or broker analysis path.
    display_currency = currency or "USD"
    if display_currency == "USD":
        return f"{sign}${amount}"
    return f"{sign}{amount} {display_currency}"


def _safe_quote_failure_reason(reason: str) -> str:
    lowered = reason.lower()
    if "clock" in lowered:
        return "quote freshness clock is unavailable"
    if "future" in lowered:
        return "quote timestamp is future-dated"
    if "stale" in lowered:
        return "quote is stale"
    if "timestamp" in lowered:
        return "quote timestamp is unavailable or invalid"
    return "quote is unavailable or invalid"


def _shared_level(values) -> str:
    levels = tuple(values)
    if any(value is not None and not value.is_finite() for value in levels):
        return "Unavailable"
    if all(value is None for value in levels):
        return "—"
    if len(set(levels)) != 1:
        return "Mixed"
    return _number(levels[0]) if levels[0] is not None else "—"


def _tp_levels(positions: Sequence[PositionSnapshot], *, mixed_sides: bool) -> tuple[str, ...]:
    if any(
        position.take_profit is not None and not position.take_profit.is_finite()
        for position in positions
    ):
        return ("TP1 Mixed (invalid level data)", "TP2 —", "TP3 —")
    active = {position.take_profit for position in positions if position.take_profit is not None}
    if not active:
        return ("TP1 —", "TP2 —", "TP3 —")
    if mixed_sides or any(position.take_profit is None for position in positions):
        count = len(active)
        return (f"TP1 Mixed ({count} active levels)", "TP2 —", "TP3 —")
    if len(active) > 3:
        return (f"TP1 Mixed ({len(active)} distinct levels)", "TP2 —", "TP3 —")
    side = positions[0].direction
    ordered = sorted(active, reverse=side == "SELL")
    rendered = [_number(value) for value in ordered]
    rendered.extend("—" for _ in range(3 - len(rendered)))
    return tuple(f"TP{index + 1} {value}" for index, value in enumerate(rendered))


def _split_message(text: str, limit: int = TELEGRAM_TEXT_LIMIT) -> tuple[str, ...]:
    """Split full STATUS output into Telegram-safe plain-text messages."""

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit + 1)
        if split_at <= 0:
            split_at = limit
        if remaining[split_at : split_at + 1] == "\n":
            split_at += 1
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:]
    if remaining:
        chunks.append(remaining)
    return tuple(chunks)


def register_status_handlers(application: Application, handler: StatusHandler) -> None:
    application.bot_data[STATUS_HANDLER_KEY] = handler
    application.add_handler(CommandHandler("start", _start_command))
    application.add_handler(CommandHandler("status", _status_command))
    application.add_handler(
        CallbackQueryHandler(_status_callback, pattern=r"^status:(?:confirm|cancel):")
    )


class HelpHandler:
    """Environment-aware command guide; it never reads trading state."""

    def __init__(self, config: AppConfig, availability: dict[str, bool]) -> None:
        self.config = config
        self.availability = availability

    async def command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        message, user, chat = update.effective_message, update.effective_user, update.effective_chat
        if message is None or user is None or chat is None:
            return
        if not authorized_private(self.config, user.id, chat.type):
            await message.reply_text("This command is available only to the authorized user in a private chat.")
            return
        rows = (
            ("/start", "Fresh position summary; action keyboard appears when enabled.", True),
            ("/status", "Fresh position summary; action keyboard appears when enabled.", True),
            ("/help", "Show this command guide.", True),
            ("/settings", "View or edit the saved TP allocation split.", True),
            ("/tp <price> [price ...]", "Preview whole-ticket TP assignment; confirmation required.", self.availability.get("tp", False)),
            ("/sl <price>", "Preview a shared stop loss; confirmation required.", self.availability.get("sl", False)),
            ("/risk", "Estimate margin-call price from available account data.", self.availability.get("risk", False)),
            ("/calc <signed_amount>", "Estimate basket price for a target floating P/L.", self.availability.get("calc", False)),
            ("/close_all", "Preview full close; confirmation required.", self.availability.get("close_all", False)),
            ("/close_third", "Preview close of about one-third; confirmation required.", self.availability.get("close_third", False)),
            ("/close_half", "Preview close of about one-half; confirmation required.", self.availability.get("close_half", False)),
            ("/be_now", "Preview entry-price stop updates; confirmation required.", self.availability.get("be_now", False)),
            ("/basket_be", "Preview shared basket breakeven; confirmation required.", self.availability.get("basket_be", False)),
            ("/close_30_be", "Preview 30% close plus BE; confirmation required.", self.availability.get("close_30_be", False)),
            ("/close_half_be", "Preview 50% close plus BE; confirmation required.", self.availability.get("close_half_be", False)),
        )
        lines = [f"XAUUSD Trade Manager · {self.config.environment}", ""]
        for syntax, description, enabled in rows:
            state = "" if enabled else " — Unavailable in this environment"
            lines.append(f"{syntax} — {description}{state}")
        await message.reply_text("\n".join(lines))


async def _status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    handler: StatusHandler = context.application.bot_data[STATUS_HANDLER_KEY]
    await handler.command(update, context)


async def _start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    handler: StatusHandler = context.application.bot_data[STATUS_HANDLER_KEY]
    await handler.start_command(update, context)


async def _status_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    handler: StatusHandler = context.application.bot_data[STATUS_HANDLER_KEY]
    await handler.callback(update, context)


async def _help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    handler: HelpHandler = context.application.bot_data["help_handler"]
    await handler.command(update, context)


def register_help_handler(
    application: Application, config: AppConfig, availability: dict[str, bool],
) -> None:
    application.bot_data["help_handler"] = HelpHandler(config, availability)
    application.add_handler(CommandHandler("help", _help_command))

