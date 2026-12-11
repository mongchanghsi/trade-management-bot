"""Read-only mock P/L and margin-call price estimates for an exact-symbol basket."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Literal

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from .auth import authorized_private
from .breakeven import (
    CostInput, ProfitCalculator, estimate_basket_pnl, estimate_stop_fill_pnl,
    solve_basket_price_for_net,
)
from .config import AppConfig
from .models import PositionProvider, PositionSnapshot
from .mt5_analysis import MT5AnalysisUnavailable, MT5BrokerAnalysis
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
    margin_stopout_threshold: Decimal | None = None


DEFAULT_MOCK_ACCOUNT = MockAccountSnapshot(
    current_equity=Decimal("1000"),
    used_margin=Decimal("1000"),
    margin_call_threshold=Decimal("50"),
    margin_stopout_threshold=None,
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
            if "both BUY and SELL" in error:
                await message.reply_text("Unavailable — a one-sided price estimate requires a single direction; both BUY and SELL positions are open.")
            else:
                await message.reply_text(error)
            return
        estimate, reason, fixtures = self._estimate(positions)
        if estimate is None:
            await message.reply_text(f"Unavailable — {reason}.")
            return
        if estimate.current_net == target:
            await message.reply_text(
                f"SIMULATED · ✅ You’re at {_money(estimate.current_net, estimate.currency)} now. The requested "
                f"{_money(target, estimate.currency, signed=False)} target is already met at {_price(estimate.current_price)}."
            )
            return
        price, _current, reason = solve_basket_price_for_net(
            positions, fixtures, self.calculator, target, now=self.clock(),
        )
        if price is None:
            await message.reply_text(f"Unavailable — {reason or 'no valid mock price found'}. No position changed.")
            return
        await message.reply_text(
            f"SIMULATED · ✅ You’re at {_money(estimate.current_net, estimate.currency)} now. For "
            f"{_money(target, estimate.currency, signed=False)}, {self.config.symbol} needs to be around "
            f"{_price(price, tick_size=fixtures[0].tick_size)} ({_distance(price, estimate.current_price)} from "
            f"{'Bid' if estimate.side == 'BUY' else 'Ask'}; includes signed remaining costs and configured mock exit tariffs)."
        )

    async def risk_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        message, user, chat = update.effective_message, update.effective_user, update.effective_chat
        if message is None or user is None or chat is None:
            return
        if not authorized_private(self.config, user.id, chat.type):
            await message.reply_text("This command is available only to the authorized user in a private chat.")
            return
        positions, error = self._fresh_positions(allow_mixed=True)
        if error:
            await message.reply_text(error)
            return
        account = self.account
        risk_reason = self._risk_input_reason(account)
        sides = {item.direction for item in positions}
        estimate, estimate_reason, fixtures = self._estimate(positions) if len(sides) == 1 else (None, "both BUY and SELL positions are open", ())
        protected = tuple(item for item in positions if item.stop_loss is not None)
        no_stop_count = len(positions) - len(protected)
        if not protected:
            stop_fill = "Unavailable (no positions have a stop loss)"
        else:
            try:
                protected_fixtures = tuple(self.breakeven_provider.read(item.ticket) for item in protected) if self.breakeven_provider else ()
                if any(item is None or item.account_currency != account.account_currency for item in protected_fixtures):
                    raise ValueError("stop-fill fixture currency is unavailable or mismatched")
                value, stop_reason = estimate_stop_fill_pnl(
                    protected,
                    protected_fixtures,
                    self.calculator,
                    now=self.clock(),
                ) if self.calculator is not None else (None, "mock profit calculator is unavailable")
                scope = "protected positions only; " if no_stop_count else ""
                stop_fill = f"{_money(value, account.account_currency)} ({scope}estimate at stated SL prices)" if value is not None else f"Unavailable ({scope}{stop_reason})"
            except Exception:
                scope = "protected positions only; " if no_stop_count else ""
                stop_fill = f"Unavailable ({scope}required cost or quote inputs are missing)"

        current_floating = _sum_floating(positions)
        side_label = next(iter(sides)) if len(sides) == 1 else "Mixed BUY/SELL"
        margin_level = (
            account.current_equity / account.used_margin * Decimal("100")
            if account.current_equity is not None and account.current_equity.is_finite()
            and account.used_margin is not None and account.used_margin.is_finite() and account.used_margin > 0
            else None
        )
        free_margin = (
            account.current_equity - account.used_margin
            if account.current_equity is not None and account.current_equity.is_finite()
            and account.used_margin is not None and account.used_margin.is_finite()
            else None
        )
        stopout_line = self._mock_threshold_line(
            positions, estimate, account.margin_stopout_threshold, account,
            "stop-out", risk_reason or estimate_reason,
        )
        call_line = self._mock_threshold_line(
            positions, estimate, account.margin_call_threshold, account,
            "margin call", risk_reason or self._call_threshold_reason(account) or estimate_reason,
        )
        lines = [
            f"SIMULATED · ACCOUNT RISK · {self.config.symbol}",
            f"{len(positions)} {side_label} {plural(len(positions), 'position')} · {_number(sum((p.volume for p in positions), Decimal('0')))} lots total",
            f"Floating: {_money(current_floating, account.account_currency)} · Equity: {_money(account.current_equity, account.account_currency, signed=False)}",
            f"Estimated P/L if stops fill: {stop_fill}",
        ]
        if no_stop_count:
            verb = "has" if no_stop_count == 1 else "have"
            lines.append(f"{no_stop_count} {plural(no_stop_count, 'position')} {verb} no stop loss")
        lines.extend((
            f"Margin level: {_number(margin_level) + '%' if margin_level is not None else 'Unavailable'} · "
            f"Free margin: {_money(free_margin, account.account_currency, signed=False)}",
            stopout_line,
            call_line,
            "Assumptions: fictional account snapshot; used margin is fixed and other exposure is zero. Stop fills may differ from stated SL prices.",
        ))
        await message.reply_text("\n".join(lines))

    def _mock_threshold_line(self, positions, estimate, threshold, account, label, unavailable_reason):
        currency = account.account_currency
        if len({item.direction for item in positions}) != 1:
            return f"Estimated {label}: Unavailable (both BUY and SELL positions are open)"
        if unavailable_reason and unavailable_reason.startswith("risk input:"):
            return f"Estimated {label}: Unavailable ({unavailable_reason.removeprefix('risk input: ')})"
        if threshold is None:
            missing = "mock margin-call threshold is unavailable" if label == "margin call" else "no verified mock stop-out threshold is configured"
            return f"Estimated {label}: Unavailable ({missing})"
        if not threshold.is_finite() or threshold < 0:
            return f"Estimated {label}: Unavailable (configured threshold is invalid)"
        if account.used_margin is None or account.current_equity is None:
            return f"Estimated {label}: Unavailable (equity or used margin is missing)"
        if estimate is None or self.calculator is None:
            return f"Estimated {label}: Unavailable ({unavailable_reason or 'required inputs are missing'})"
        threshold_equity = account.used_margin * threshold / Decimal("100")
        if account.current_equity <= threshold_equity:
            return f"Estimated {label}: Account already at or beyond threshold ({_money(threshold_equity, currency, signed=False)} equity)"
        target_net = estimate.current_net + threshold_equity - account.current_equity
        price, _, reason = solve_basket_price_for_net(
            positions, self._fixtures(positions), self.calculator, target_net, now=self.clock(),
        )
        if price is None:
            return f"Estimated {label}: Unavailable ({reason or 'no valid price solution'})"
        distance = _distance(price, estimate.current_price)
        quote_side = "Bid" if estimate.side == "BUY" else "Ask"
        fixture = self.breakeven_provider.read(positions[0].ticket) if self.breakeven_provider else None
        return f"Estimated {label}: {_price(price, tick_size=fixture.tick_size if fixture else None)} ({distance} from {quote_side})"

    @staticmethod
    def _risk_input_reason(account: MockAccountSnapshot) -> str | None:
        required = (
            account.current_equity, account.used_margin, account.account_currency,
            account.other_exposure_pnl,
        )
        if any(value is None for value in required):
            return "risk input: mock account snapshot has missing required equity, margin, currency, or exposure inputs"
        numbers = (
            account.current_equity, account.used_margin, account.other_exposure_pnl,
        )
        if any(not value.is_finite() for value in numbers if value is not None):
            return "risk input: mock account snapshot contains a non-finite value"
        if account.threshold_type != "equity_percent_used_margin":
            return "risk input: threshold type is unsupported"
        if account.used_margin is None or account.used_margin <= 0:
            return "risk input: used margin must be positive"
        if account.other_exposure_pnl != 0:
            return "risk input: nonzero other exposure is outside the mock price model"
        return None

    @staticmethod
    def _call_threshold_reason(account: MockAccountSnapshot) -> str | None:
        threshold = account.margin_call_threshold
        if threshold is None:
            return "risk input: mock margin-call threshold is unavailable"
        if not threshold.is_finite() or threshold <= 0:
            return "risk input: mock margin-call threshold is invalid"
        return None

    def _fresh_positions(self, *, allow_mixed: bool = False) -> tuple[tuple[PositionSnapshot, ...], str | None]:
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
        if not allow_mixed and len({position.direction for position in positions}) > 1:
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


class BrokerAnalysisHandler:
    """Read-only UAT/prod /calc and /risk; never substitutes mock inputs."""

    def __init__(self, config: AppConfig, analyzer: MT5BrokerAnalysis) -> None:
        self.config = config
        self.analyzer = analyzer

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
            if not target.is_finite():
                raise InvalidOperation
            snapshot = self.analyzer.read_snapshot()
            positions = snapshot.positions
            if not positions:
                await message.reply_text(f"No open positions for {self.config.symbol}.")
                return
            if len({item.direction for item in positions}) != 1:
                await message.reply_text("Unavailable — a one-sided price estimate requires a single direction; both BUY and SELL positions are open.")
                return
            side = positions[0].direction
            current_quote = snapshot.bid if side == "BUY" else snapshot.ask
            current_total = _broker_total(self.analyzer, positions, current_quote)
            if current_total is None:
                await message.reply_text("Unavailable — a required swap or broker profit input is unavailable.")
                return
            if current_total == target:
                await message.reply_text(
                    f"✅ You’re at {_money(current_total, snapshot.account_currency)} now. The requested "
                    f"{_money(target, snapshot.account_currency, signed=False)} target is already met at {current_quote}; "
                    "known swap included, commission and fees excluded."
                )
                return
            price = _solve_broker_price(self.analyzer, positions, target, side, snapshot.tick_size, current_quote)
            quote_side = "Bid" if side == "BUY" else "Ask"
            current_delta = price - current_quote
            direction = "up" if current_delta > 0 else "down" if current_delta < 0 else "at current price"
            distance = "at current price" if current_delta == 0 else f"{_number(abs(current_delta))} price units {direction}"
            await message.reply_text(
                f"✅ You’re at {_money(current_total, snapshot.account_currency)} now. For "
                f"{_money(target, snapshot.account_currency, signed=False)}, {self.config.symbol} needs to be around "
                f"{_price(price, tick_size=snapshot.tick_size)} ({distance}, {quote_side}); known swap included, commission and fees excluded."
            )
        except MT5AnalysisUnavailable as error:
            await message.reply_text(f"Unavailable — {error}.")
        except (InvalidOperation, ValueError):
            await message.reply_text("Target P/L must be a finite signed number. Example: /calc -25.00")
        except Exception:
            await message.reply_text("Unavailable — a verified broker P/L estimate could not be calculated.")

    async def risk_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        message, user, chat = update.effective_message, update.effective_user, update.effective_chat
        if message is None or user is None or chat is None:
            return
        if not authorized_private(self.config, user.id, chat.type):
            await message.reply_text("This command is available only to the authorized user in a private chat.")
            return
        try:
            snapshot = self.analyzer.read_snapshot()
        except MT5AnalysisUnavailable as error:
            await message.reply_text(f"Unavailable — {error}.")
            return
        positions = snapshot.positions
        if not positions:
            await message.reply_text(f"No open positions for {self.config.symbol}.")
            return
        sides = {position.direction for position in positions}
        side = next(iter(sides)) if len(sides) == 1 else "Mixed BUY/SELL"
        floating = _sum_floating(positions)
        total_lots = sum((position.volume for position in positions), Decimal("0"))
        no_stop = sum(position.stop_loss is None for position in positions)
        if no_stop == len(positions):
            stop_fill = "Unavailable (no positions have a stop loss)"
        elif no_stop:
            stop_fill = "Unavailable (protected positions only; broker commission/fee inputs are not attributable to the protected remainder)"
        else:
            stop_fill = "Unavailable (broker commission/fee inputs are not attributable to the protected remainder)"
        if snapshot.margin_level is None:
            margin_level = "Unavailable"
        else:
            margin_level = f"{_number(snapshot.margin_level)}%"
        if snapshot.free_margin is None:
            free_margin = "Unavailable"
        else:
            free_margin = _money(snapshot.free_margin, snapshot.account_currency, signed=False)

        if snapshot.margin_stopout_level is None or snapshot.margin_call_mode not in {"percent", "money"}:
            stopout_threshold = "Unavailable (broker stop-out threshold is missing)"
        elif snapshot.margin_call_mode == "percent":
            stopout_threshold = f"{_number(snapshot.margin_stopout_level)}% of used margin"
        else:
            stopout_threshold = f"{_money(snapshot.margin_stopout_level, snapshot.account_currency, signed=False)} equity"
        if snapshot.margin_call_mode not in {"percent", "money"}:
            call_threshold = "Unavailable (broker margin-call threshold is missing)"
        elif snapshot.margin_call_mode == "percent":
            call_threshold = f"{_number(snapshot.margin_call_level)}% of used margin"
        else:
            call_threshold = f"{_money(snapshot.margin_call_level, snapshot.account_currency, signed=False)} equity"
        if len(sides) > 1:
            stopout = "Unavailable (both BUY and SELL positions are open)"
            call = "Unavailable (both BUY and SELL positions are open)"
        else:
            reason = snapshot.risk_unavailable_reason or "future margin behavior is not validated"
            stopout = f"Unavailable ({reason})"
            call = f"Unavailable ({reason})"

        lines = [
            f"{self.config.environment.upper()} · ACCOUNT RISK · {self.config.symbol}",
            f"{len(positions)} {side} {plural(len(positions), 'position')} · {_number(total_lots)} lots total",
            f"Floating: {_money(floating, snapshot.account_currency)} · Equity: {_money(snapshot.equity, snapshot.account_currency, signed=False)}",
            f"Estimated P/L if stops fill: {stop_fill} (actual fills may differ from stated SL prices)",
        ]
        if no_stop:
            lines.append(f"{no_stop} {plural(no_stop, 'position')} have no stop loss")
        lines.extend((
            f"Margin level: {margin_level} · Free margin: {free_margin}",
            f"Estimated stop-out: {stopout} · Broker threshold: {stopout_threshold}",
            f"Estimated margin call: {call} · Broker threshold: {call_threshold}",
        ))
        await message.reply_text("\n".join(lines))


def _broker_total(analyzer: MT5BrokerAnalysis, positions: tuple[PositionSnapshot, ...], price: Decimal) -> Decimal | None:
    total = Decimal("0")
    for position in positions:
        result = analyzer.estimate_position_pnl(position, price)
        if result.total_with_known_costs is None:
            return None
        total += result.total_with_known_costs
    return total


def _solve_broker_price(
    analyzer: MT5BrokerAnalysis,
    positions: tuple[PositionSnapshot, ...],
    target: Decimal,
    side: str,
    tick_size: Decimal,
    current_quote: Decimal,
) -> Decimal:
    low = max(tick_size, current_quote / Decimal("2"))
    high = current_quote * Decimal("2")
    low_value = _broker_total(analyzer, positions, low)
    high_value = _broker_total(analyzer, positions, high)
    for _ in range(64):
        if low_value is not None and high_value is not None and min(low_value, high_value) <= target <= max(low_value, high_value):
            break
        low = max(tick_size, low / Decimal("2"))
        high *= 2
        low_value = _broker_total(analyzer, positions, low)
        high_value = _broker_total(analyzer, positions, high)
    if low_value is None or high_value is None or not min(low_value, high_value) <= target <= max(low_value, high_value):
        raise MT5AnalysisUnavailable("no valid positive price solution is available")
    for _ in range(72):
        middle = (low + high) / 2
        value = _broker_total(analyzer, positions, middle)
        if value is None:
            raise MT5AnalysisUnavailable("broker profit calculation or swap became unavailable")
        if (side == "BUY" and value < target) or (side == "SELL" and value > target):
            low = middle
        else:
            high = middle
    units = ((low + high) / 2 / tick_size).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return units * tick_size


def register_analysis_handlers(application: Application, handler: MockAnalysisHandler) -> None:
    application.bot_data["mock_analysis_handler"] = handler
    application.add_handler(CommandHandler("calc", _calc_command))
    application.add_handler(CommandHandler("risk", _risk_command))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND & filters.Regex(r"^RISK$"), _risk_text_button)
    )


async def _calc_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.application.bot_data["mock_analysis_handler"].calc_command(update, context)


async def _risk_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.application.bot_data["mock_analysis_handler"].risk_command(update, context)


async def _risk_text_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route the exact RISK reply-keyboard label through /risk's handler."""

    await context.application.bot_data["mock_analysis_handler"].risk_command(update, context)


def _price(value: Decimal, *, tick_size: Decimal | None = None) -> str:
    places = 2
    if tick_size is not None and tick_size.is_finite() and tick_size > 0:
        places = max(0, -tick_size.normalize().as_tuple().exponent)
    quantum = Decimal("1").scaleb(-places)
    return format(value.quantize(quantum), f".{places}f")


def _number(value: Decimal) -> str:
    if not value.is_finite():
        return "Unavailable"
    return format(value.normalize(), "f") if value else "0"


def _money(value: Decimal | None, currency: str | None, *, signed: bool = True) -> str:
    if value is None or not value.is_finite():
        return "Unavailable"
    amount = abs(value).quantize(Decimal("0.01"))
    sign = ("−" if value < 0 else "+") if signed else ("−" if value < 0 else "")
    symbol = "$" if currency == "USD" else f"{currency} " if currency else ""
    suffix = "" if currency else " (currency unavailable)"
    return f"{sign}{symbol}{amount}{suffix}"


def _distance(target: Decimal, current: Decimal) -> str:
    difference = target - current
    direction = "up" if difference > 0 else "down" if difference < 0 else "at current price"
    if difference == 0:
        return direction
    return f"{_number(abs(difference))} price units {direction}"


def _sum_floating(positions: tuple[PositionSnapshot, ...]) -> Decimal | None:
    if any(item.floating_pl is None or not item.floating_pl.is_finite() for item in positions):
        return None
    return sum((item.floating_pl for item in positions), Decimal("0"))


def plural(count: int, singular: str) -> str:
    return singular if count == 1 else f"{singular}s"
