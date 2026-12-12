"""Mock-only close planning and one-time confirmation validation."""

from __future__ import annotations

import hashlib
import secrets
import time
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import TYPE_CHECKING, Literal

from telegram import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from .auth import authorized_private
from .breakeven import (
    BreakevenFixture, BreakevenPlan, ProfitCalculator, plan_basket_breakeven,
    plan_breakeven, plan_entry_breakeven, plan_explicit_stop,
)
from .close_recovery import CloseCommandReplay, CloseJournalError, CloseRecoveryJournal
from .config import AppConfig
from .models import PositionProvider, PositionProviderUnavailable, PositionSnapshot
from .mock_breakeven import MockBreakevenProvider
from .mock_execution import MockCloseSimulator, SimulatedReceipt

if TYPE_CHECKING:
    from .mt5_execution import MT5TradeExecutor

LOGGER = logging.getLogger(__name__)
CLOSE_HANDLER_KEY = "close_preview_handler"
CALLBACK_PREFIX = "close-preview:"
ACTION_BUTTON_CALLBACK_PREFIX = "status-action:"

CloseAction = Literal[
    "close_third", "close_half", "close_all", "be_now", "basket_be", "set_sl", "close_30_be", "close_half_be"
]
CloseFractionAction = Literal[
    "close_third", "close_half", "close_all", "close_30_be", "close_half_be"
]
ACTION_FRACTIONS: dict[CloseAction, Decimal | None] = {
    "close_third": Decimal(1) / Decimal(3),
    "close_half": Decimal("0.5"),
    "close_all": None,
    "be_now": None,
    "basket_be": None,
    "set_sl": None,
    "close_30_be": Decimal("0.30"),
    "close_half_be": Decimal("0.5"),
}
ACTION_LABELS: dict[CloseAction, str] = {
    "close_third": "CLOSE 1/3",
    "close_half": "CLOSE 1/2",
    "close_all": "CLOSE ALL",
    "be_now": "BE NOW",
    "basket_be": "BASKET BE",
    "set_sl": "SET SL",
    "close_30_be": "30% + BE",
    "close_half_be": "50% + BE",
}
ACTION_TEXT_COMMANDS: dict[str, CloseAction] = {
    label: action for action, label in ACTION_LABELS.items() if action != "set_sl"
}
COMMAND_ACTIONS: dict[str, CloseAction] = {
    "close_third": "close_third", "close_half": "close_half", "close_all": "close_all",
    "be_now": "be_now", "close_30_be": "close_30_be", "close_half_be": "close_half_be",
    "basket_be": "basket_be",
}


@dataclass(frozen=True, slots=True)
class VolumeRules:
    symbol: str
    minimum: Decimal
    maximum: Decimal
    step: Decimal
    grid_origin: Decimal = Decimal("0")


@dataclass(frozen=True, slots=True)
class TicketPlan:
    ticket: int
    position_id: int | None
    symbol: str
    direction: str
    volume: Decimal
    origin: str
    requested_volume: Decimal | None
    requested_percentage: Decimal
    planned_volume: Decimal | None
    planned_percentage: Decimal | None
    remaining_volume: Decimal | None
    skip_reason: str | None
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    entry_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ClosePreview:
    token: str
    user_id: int
    chat_id: int
    environment: str
    action: CloseAction
    symbol: str
    issued_at: float
    expires_at: float
    plans: tuple[TicketPlan, ...]
    be_plans: tuple[BreakevenPlan, ...] = ()
    be_fixtures: tuple[BreakevenFixture | None, ...] = ()
    requested_price: Decimal | None = None


class ClosePreviewStore:
    """Process-local, expiring, one-use approvals for fixed simulated previews."""

    def __init__(self, ttl_seconds: int = 60) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._ttl_seconds = ttl_seconds
        self._pending: dict[str, ClosePreview] = {}

    def issue(
        self, *, user_id: int, chat_id: int, environment: str,
        action: CloseAction, symbol: str, plans: tuple[TicketPlan, ...], now: float,
        be_plans: tuple[BreakevenPlan, ...] = (),
        be_fixtures: tuple[BreakevenFixture, ...] = (),
        requested_price: Decimal | None = None,
    ) -> ClosePreview:
        self._pending = {key: item for key, item in self._pending.items() if now < item.expires_at}
        preview = ClosePreview(
            token=secrets.token_urlsafe(24), user_id=user_id, chat_id=chat_id,
            environment=environment, action=action, symbol=symbol,
            issued_at=now, expires_at=now + self._ttl_seconds, plans=plans,
            be_plans=be_plans, be_fixtures=be_fixtures, requested_price=requested_price,
        )
        self._pending[preview.token] = preview
        return preview

    def consume(
        self, *, token: str, user_id: int, chat_id: int,
        environment: str, action: CloseAction, now: float,
    ) -> ClosePreview | None:
        preview = self._pending.get(token)
        if preview is None or preview.user_id != user_id or preview.chat_id != chat_id:
            return None
        if preview.environment != environment or preview.action != action or now >= preview.expires_at:
            self._pending.pop(token, None)
            return None
        return self._pending.pop(token)

    def cancel(self, *, token: str, user_id: int, chat_id: int,
               environment: str, now: float) -> bool:
        preview = self._pending.get(token)
        if preview is None or preview.user_id != user_id or preview.chat_id != chat_id:
            return False
        if preview.environment != environment or now >= preview.expires_at:
            self._pending.pop(token, None)
            return False
        self._pending.pop(token)
        return True


def plan_ticket_close(
    position: PositionSnapshot,
    action: CloseAction,
    rules: VolumeRules,
    *, allow_ea: bool = False,
) -> TicketPlan:
    """Plan a single synthetic ticket; no trade or external provider calls."""

    fraction = ACTION_FRACTIONS[action]
    requested_pct = Decimal("100") if fraction is None else fraction * Decimal("100")
    requested = position.volume if fraction is None else position.volume * fraction
    if position.ticket <= 0:
        return _skip(position, requested, requested_pct, "position ticket is invalid")
    if position.symbol != rules.symbol:
        return _skip(position, requested, requested_pct, "symbol does not match fixture volume rules")
    if position.direction not in {"BUY", "SELL"}:
        return _skip(position, requested, requested_pct, "position direction is invalid")
    if position.origin != "manual" and not (allow_ea and position.origin == "ea"):
        return _skip(position, requested, requested_pct,
                     "EA-origin position" if position.origin == "ea" else "position origin is ambiguous")
    try:
        _validate_rules(rules)
        volume = position.volume
        if not volume.is_finite() or volume <= 0:
            raise ValueError("position volume is invalid")
        if not _on_grid(volume, rules):
            raise ValueError("position volume is not broker-step valid")
        if volume < rules.minimum or volume > rules.maximum:
            raise ValueError("position volume is outside broker limits")
        if fraction is None:
            planned = volume
            remaining = Decimal("0")
        else:
            planned = _round_to_step(requested, rules)
            remaining = volume - planned
            if planned <= 0 or planned < rules.minimum:
                raise ValueError("rounded close is below minimum volume")
            if planned >= volume:
                raise ValueError("rounded partial close would close the full position")
            if planned > rules.maximum:
                raise ValueError("rounded close exceeds maximum volume")
            if remaining < rules.minimum:
                raise ValueError("remaining volume would be below minimum")
            if not _on_grid(remaining, rules):
                raise ValueError("remaining volume is not broker-step valid")
        if planned > rules.maximum:
            raise ValueError("planned close exceeds maximum volume")
        actual_pct = planned / volume * Decimal("100")
        return TicketPlan(
            ticket=position.ticket, position_id=position.position_id, symbol=position.symbol,
            direction=position.direction, volume=volume, origin=position.origin,
            requested_volume=requested, requested_percentage=requested_pct,
            planned_volume=planned, planned_percentage=actual_pct,
            remaining_volume=remaining, skip_reason=None,
            stop_loss=position.stop_loss, take_profit=position.take_profit,
            entry_price=position.entry_price,
        )
    except (ValueError, InvalidOperation, ArithmeticError) as error:
        return _skip(position, requested, requested_pct, str(error))


def _skip(position: PositionSnapshot, requested: Decimal, requested_pct: Decimal,
          reason: str) -> TicketPlan:
    return TicketPlan(
        ticket=position.ticket, position_id=position.position_id, symbol=position.symbol,
        direction=position.direction, volume=position.volume, origin=position.origin,
        requested_volume=requested, requested_percentage=requested_pct,
        planned_volume=None, planned_percentage=None, remaining_volume=None,
        skip_reason=reason,
        stop_loss=position.stop_loss, take_profit=position.take_profit,
        entry_price=position.entry_price,
    )


def _validate_rules(rules: VolumeRules) -> None:
    values = (rules.minimum, rules.maximum, rules.step, rules.grid_origin)
    if any(not value.is_finite() for value in values):
        raise ValueError("broker volume rules are invalid")
    if rules.minimum <= 0 or rules.maximum < rules.minimum or rules.step <= 0:
        raise ValueError("broker volume rules are invalid")


def _on_grid(volume: Decimal, rules: VolumeRules) -> bool:
    units = (volume - rules.grid_origin) / rules.step
    return units == units.to_integral_value()


def _round_to_step(volume: Decimal, rules: VolumeRules) -> Decimal:
    units = ((volume - rules.grid_origin) / rules.step).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return rules.grid_origin + units * rules.step


class ClosePreviewHandler:
    """Confirmed action handler for the local simulator or an injected MT5 executor."""

    def __init__(
        self, config: AppConfig, provider: PositionProvider, rules: VolumeRules,
        *, clock: Callable[[], float] = time.monotonic,
        confirmations: ClosePreviewStore | None = None,
        simulator: MockCloseSimulator | None = None,
        recovery_journal: CloseRecoveryJournal | None = None,
        breakeven_provider: MockBreakevenProvider | None = None,
        profit_calculator: ProfitCalculator | None = None,
        executor: MT5TradeExecutor | None = None,
    ) -> None:
        self.config, self.provider, self.rules, self.clock = config, provider, rules, clock
        self.confirmations = confirmations or ClosePreviewStore(config.confirmation_ttl_seconds)
        if simulator is not None and (
            not provider.is_simulated or config.provider_mode != "mock"
            or config.environment not in {"local", "local-mock"}
        ):
            raise ValueError("simulated execution requires explicit mock provider mode")
        if simulator is not None and recovery_journal is None:
            raise ValueError("simulated execution requires a durable close recovery journal")
        if (breakeven_provider is not None or profit_calculator is not None) and (
            not provider.is_simulated or config.provider_mode != "mock"
            or config.environment not in {"local", "local-mock"}
        ):
            raise ValueError("breakeven fixtures require explicit mock provider mode")
        if breakeven_provider is not None and not breakeven_provider.is_simulated:
            raise ValueError("breakeven provider must be simulated")
        self.simulator = simulator
        self.recovery_journal = recovery_journal
        self.breakeven_provider = breakeven_provider
        self.profit_calculator = profit_calculator
        self.executor = executor

    @property
    def action_flows_enabled(self) -> bool:
        """True when at least one supported confirmed action can be built."""

        return (
            self.config.provider_mode == "mock"
            and self.config.environment in {"local", "local-mock"}
            and self.provider.is_simulated
            and self.simulator is not None
            and self.recovery_journal is not None
            and self.breakeven_provider is not None
            and self.profit_calculator is not None
        ) or (
            self.executor is not None
            and self.recovery_journal is not None
            and self.executor.recovery_journal is self.recovery_journal
        )

    @property
    def available_action_names(self) -> frozenset[str]:
        if self.executor is not None and self.action_flows_enabled:
            return frozenset({"close_all", "close_third", "close_half", "be_now"})
        if self.action_flows_enabled:
            return frozenset({"close_all", "close_third", "close_half", "be_now", "basket_be", "close_30_be", "close_half_be"})
        return frozenset()

    def _plan_action(
        self,
        action: CloseAction,
        positions: Sequence[PositionSnapshot],
        *,
        requested_price: Decimal | None = None,
    ) -> tuple[tuple[TicketPlan, ...], tuple[BreakevenPlan, ...], tuple[BreakevenFixture | None, ...]]:
        if action == "basket_be":
            identity_plans = tuple(_identity_plan(position) for position in positions)
            if len({position.direction for position in positions}) > 1:
                failed = tuple(BreakevenPlan(
                    position.ticket, False, None, None,
                    "both BUY and SELL positions are open",
                ) for position in positions)
                return identity_plans, failed, tuple(None for _ in positions)
            fixtures = tuple(self.breakeven_provider.read(position.ticket) for position in positions) \
                if self.breakeven_provider is not None else tuple(None for _ in positions)
            if any(position.origin != "manual" for position in positions):
                failed = tuple(BreakevenPlan(
                    position.ticket, False, None, None,
                    "fixture origin is not approved for mock mutation",
                ) for position in positions)
            elif self.profit_calculator is None:
                failed = tuple(BreakevenPlan(position.ticket, False, None, None, "profit calculator unavailable")
                               for position in positions)
            else:
                failed = plan_basket_breakeven(tuple(positions), fixtures, self.profit_calculator, now=self.clock())
            return identity_plans, failed, fixtures
        if action == "set_sl":
            if requested_price is None or self.breakeven_provider is None:
                unavailable = tuple(BreakevenPlan(
                    position.ticket, False, None, None, "requested SL or quote fixture unavailable",
                ) for position in positions)
                return tuple(_identity_plan(position) for position in positions), unavailable, tuple(None for _ in positions)
            fixtures = tuple(self.breakeven_provider.read(position.ticket) for position in positions)
            plans = tuple(_identity_plan(position) for position in positions)
            be_plans: list[BreakevenPlan] = []
            for position, fixture in zip(positions, fixtures):
                if position.origin != "manual":
                    be_plans.append(BreakevenPlan(position.ticket, False, None, None,
                                                  "fixture origin is not approved for mock mutation"))
                elif fixture is None:
                    be_plans.append(BreakevenPlan(position.ticket, False, None, None,
                                                  "breakeven quote/spec fixture unavailable"))
                else:
                    be_plans.append(plan_explicit_stop(position, fixture, requested_price, now=self.clock()))
            return plans, tuple(be_plans), fixtures
        if action not in {"be_now", "close_30_be", "close_half_be"}:
            return tuple(plan_ticket_close(position, action, self.rules) for position in positions), (), ()
        if self.breakeven_provider is None or self.profit_calculator is None:
            raise RuntimeError("simulated breakeven fixtures are not configured")

        plans: list[TicketPlan] = []
        be_plans: list[BreakevenPlan] = []
        fixtures: list[BreakevenFixture | None] = []
        close_action: CloseFractionAction | None = {
            "close_30_be": "close_30_be",
            "close_half_be": "close_half",
        }.get(action)  # type: ignore[assignment]
        for position in positions:
            if action == "be_now":
                close_plan = _identity_plan(position)
                fixture = self.breakeven_provider.read(position.ticket)
                be_position = position
            else:
                assert close_action is not None
                close_plan = plan_ticket_close(position, close_action, self.rules)
                remainder = close_plan.remaining_volume
                fixture = (
                    self.breakeven_provider.read_projected(position.ticket, remainder)
                    if close_plan.skip_reason is None and remainder is not None
                    else None
                )
                be_position = replace(position, volume=remainder) if remainder is not None else position
            if position.origin != "manual":
                be_plan = BreakevenPlan(
                    position.ticket, False, None, None,
                    "fixture origin is not approved for mock mutation",
                )
            elif close_plan.skip_reason is not None:
                be_plan = BreakevenPlan(
                    position.ticket, False, None, None,
                    f"close preflight ineligible: {close_plan.skip_reason}",
                )
            elif fixture is None:
                be_plan = BreakevenPlan(
                    position.ticket, False, None, None,
                    "post-close breakeven fixture unavailable" if action != "be_now"
                    else "breakeven fixture unavailable",
                )
            else:
                be_plan = (
                    plan_entry_breakeven(be_position, fixture, now=self.clock())
                    if action == "be_now"
                    else plan_breakeven(be_position, fixture, self.profit_calculator, now=self.clock())
                )
            if action != "be_now" and close_plan.skip_reason is None and not be_plan.eligible:
                close_plan = replace(close_plan, skip_reason=f"BE preflight ineligible: {be_plan.reason}")
            plans.append(close_plan)
            be_plans.append(be_plan)
            fixtures.append(fixture)
        return tuple(plans), tuple(be_plans), tuple(fixtures)

    def _write_available(self) -> bool:
        if self.executor is not None:
            return (
                self.config.environment == "uat"
                or (self.config.environment == "prod" and self.config.prod_writes_enabled)
            )
        return (
            self.config.environment in {"local", "local-mock"}
            and self.config.provider_mode == "mock"
            and self.provider.is_simulated
        )

    def _unavailable_action_reason(self, action: CloseAction) -> str | None:
        if self.config.environment in {"local", "local-mock"} and not self.provider.is_simulated:
            return "Close previews are available only with the simulated provider."
        if self.config.environment in {"local", "local-mock"} and self.config.provider_mode != "mock":
            return "Simulated actions require TRADE_MANAGER_ENVIRONMENT=local and the mock provider."
        if self.config.environment == "prod" and not self.config.prod_writes_enabled:
            return "Production writes are disabled. No request was sent."
        if self.config.environment in {"uat", "prod"} and self.executor is None:
            return f"{ACTION_LABELS[action]} is unavailable: verified MT5 executor is not configured. No request was sent."
        if self.executor is not None:
            if self.recovery_journal is None or self.executor.recovery_journal is not self.recovery_journal:
                return f"{ACTION_LABELS[action]} is unavailable: command recovery journal is not configured consistently."
            if self.config.environment not in {"uat", "prod"}:
                return f"{ACTION_LABELS[action]} is unavailable: MT5 writes are not supported in this environment."
            if action in {"basket_be", "close_30_be", "close_half_be"}:
                return (
                    f"{ACTION_LABELS[action]} is blocked in {self.config.environment}: broker cost attribution "
                    "and remaining-volume cost inputs have not been validated."
                )
            if action not in {"close_all", "close_third", "close_half", "be_now", "set_sl"}:
                return f"{ACTION_LABELS[action]} is unavailable: this broker write is not enabled."
            return None
        if self.config.environment not in {"local", "local-mock"}:
            return f"{ACTION_LABELS[action]} is unavailable with the configured provider. No request was sent."
        if self.simulator is None or self.recovery_journal is None:
            return f"SIMULATED {ACTION_LABELS[action]} is disabled: simulator recovery is not configured."
        if action == "be_now" and self.breakeven_provider is None:
            return "SIMULATED BE NOW is disabled: no quote fixture is configured."
        if action in {"basket_be", "close_30_be", "close_half_be"} and (
            self.breakeven_provider is None or self.profit_calculator is None
        ):
            return "SIMULATED BE is disabled: no approved cost/quote fixture is configured."
        if action == "set_sl" and self.breakeven_provider is None:
            return "SIMULATED SL is disabled: no stop/quote fixture is configured."
        return None

    def _plan_mt5_action(
        self,
        action: CloseAction,
        positions: Sequence[PositionSnapshot],
        *,
        requested_price: Decimal | None,
    ) -> tuple[tuple[TicketPlan, ...], tuple[BreakevenPlan, ...], tuple[BreakevenFixture | None, ...]]:
        assert self.executor is not None
        if action not in {"close_third", "close_half", "close_all", "be_now", "set_sl"}:
            raise ValueError("this broker action is not enabled")
        if action in {"close_third", "close_half", "close_all"}:
            return tuple(plan_ticket_close(p, action, self.rules, allow_ea=True) for p in positions), (), ()

        plans = tuple(_identity_plan(p) for p in positions)
        be_plans: list[BreakevenPlan] = []
        for position in positions:
            target = requested_price if action == "set_sl" else position.entry_price
            reason: str | None = None
            already_protected = bool(
                position.stop_loss is not None
                and target is not None
                and _is_at_least_as_protective(position.direction, position.stop_loss, target)
            )
            if position.origin not in {"manual", "ea"}:
                reason = "position origin cannot be verified"
            elif action == "be_now" and position.stop_loss is None:
                reason = "BE NOW requires an existing SL under the approved stop policy"
            elif target is None or not target.is_finite() or target <= 0:
                reason = "requested stop target is invalid"
            elif action == "set_sl" and (
                not position.entry_price.is_finite() or position.entry_price <= 0
            ):
                reason = "position entry price is unavailable or invalid"
            elif action == "set_sl" and (
                (position.direction == "BUY" and target >= position.entry_price)
                or (position.direction == "SELL" and target <= position.entry_price)
            ):
                reason = f"requested SL must be strictly beyond entry price {_fmt(position.entry_price)}"
            elif action == "set_sl" and position.stop_loss is not None and (
                (position.direction == "BUY" and target < position.stop_loss)
                or (position.direction == "SELL" and target > position.stop_loss)
            ):
                reason = "requested SL would loosen the existing stop"
            elif already_protected:
                reason = None
            else:
                reason = self.executor.validate_stop_context(position.symbol, position.direction, target)
            if reason:
                be_plans.append(BreakevenPlan(position.ticket, False, target, None, reason))
            elif position.stop_loss is not None and _is_at_least_as_protective(
                position.direction, position.stop_loss, target,
            ):
                be_plans.append(BreakevenPlan(
                    position.ticket, True, target, None, None, already_protected=True,
                ))
            else:
                be_plans.append(BreakevenPlan(position.ticket, True, target, None, None))
        return plans, tuple(be_plans), ()

    async def command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message, user, chat = update.effective_message, update.effective_user, update.effective_chat
        if message is None or user is None or chat is None:
            return
        if not authorized_private(self.config, user.id, chat.type):
            await message.reply_text("This command is available only to the authorized user in a private chat.")
            return
        command_name = (message.text or "").split()[0].lstrip("/").split("@")[0]
        if command_name == "sl":
            if len(context.args) != 1:
                await message.reply_text("Usage: /sl <price>\nExample: /sl 2305.00")
                return
            try:
                requested_price = Decimal(context.args[0])
            except Exception:
                await message.reply_text("SL price must be a finite positive number. Example: /sl 2305.00")
                return
            if not requested_price.is_finite() or requested_price <= 0:
                await message.reply_text("SL price must be a finite positive number. Example: /sl 2305.00")
                return
            await self._build_preview(update, "set_sl", requested_price=requested_price)
            return
        action = COMMAND_ACTIONS.get(command_name)
        if action is None or (context.args or ()):
            await message.reply_text(
                "Usage: /be_now, /basket_be, /close_30_be, /close_half_be, /close_third, /close_half, or /close_all"
            )
            return
        unavailable = self._unavailable_action_reason(action)
        if unavailable is not None:
            await message.reply_text(unavailable)
            return
        if action == "basket_be":
            try:
                positions = self.provider.read_positions(self.config.symbol)
            except Exception:
                await message.reply_text("SIMULATED BASKET BE unavailable: fresh positions could not be read.")
                return
            exact = tuple(position for position in positions if position.symbol == self.config.symbol)
            await self._build_preview(update, action, positions=exact)
            return
        await self._build_preview(update, action)

    async def action_button_callback(self, update: Update) -> None:
        """Reauthorize a Position Actions tap and create a new preview."""

        query, user, chat = update.callback_query, update.effective_user, update.effective_chat
        if query is None or not query.data:
            return
        if user is None or chat is None or not authorized_private(self.config, user.id, chat.type):
            await query.answer("Not authorized for this private request.", show_alert=True)
            return
        action = _parse_action_button(query.data)
        if action is None or query.message is None:
            await query.answer("This action button is invalid or unavailable.", show_alert=True)
            return
        unavailable = self._unavailable_action_reason(action)
        if unavailable is not None:
            await query.answer("This action is unavailable in the current environment.", show_alert=True)
            await query.message.reply_text(unavailable)
            return
        await query.answer("Building a fresh preview.")
        try:
            positions = self.provider.read_positions(self.config.symbol)
        except Exception:
            await query.message.reply_text(
                "Preview unavailable: fresh positions could not be read. No request was sent."
            )
            return
        exact = tuple(position for position in positions if position.symbol == self.config.symbol)
        if not exact:
            await query.message.reply_text(f"No eligible positions for {ACTION_LABELS[action]}.")
            return
        await self._build_preview(update, action, positions=exact)

    async def action_text(self, update: Update) -> None:
        """Route an exact reply-keyboard label through the same fresh preview path."""

        message, user, chat = update.effective_message, update.effective_user, update.effective_chat
        if message is None or user is None or chat is None:
            return
        if not authorized_private(self.config, user.id, chat.type):
            await message.reply_text(
                "This action is available only to the authorized user in a private chat."
            )
            return
        action = ACTION_TEXT_COMMANDS.get(message.text or "")
        if action is None:
            return
        await self._build_preview(update, action)

    async def _build_preview(
        self,
        update: Update,
        action: CloseAction,
        *,
        positions: tuple[PositionSnapshot, ...] | None = None,
        requested_price: Decimal | None = None,
    ) -> None:
        message, user, chat = update.effective_message, update.effective_user, update.effective_chat
        if message is None or user is None or chat is None:
            return
        unavailable = self._unavailable_action_reason(action)
        if unavailable is not None:
            await message.reply_text(unavailable)
            return
        if positions is None:
            if self.simulator is not None and self.recovery_journal is not None:
                blocked = self.recovery_journal.block_message
                if blocked:
                    await message.reply_text(blocked)
                    return
            try:
                positions = self.provider.read_positions(self.config.symbol)
            except Exception:
                label = "simulated fixture" if self.executor is None else "verified broker"
                await message.reply_text(f"Preview unavailable: {label} positions could not be read. No request was sent.")
                return
        exact = tuple(position for position in positions if position.symbol == self.config.symbol)
        if len({position.ticket for position in exact}) != len(exact):
            await message.reply_text("Preview unavailable: duplicate ticket identity in fresh positions. No request was sent.")
            return
        if not exact:
            await message.reply_text(f"No eligible positions for {ACTION_LABELS[action]}.")
            return
        if action in {"basket_be", "set_sl"} and len({position.direction for position in exact}) > 1:
            await message.reply_text("Action could not be performed: both BUY and SELL positions are open.")
            return
        if self.simulator is not None and self.recovery_journal is not None:
            blocked = self.recovery_journal.block_message
            if blocked:
                await message.reply_text(blocked)
                return
        try:
            if self.executor is None:
                plans, be_plans, be_fixtures = self._plan_action(
                    action, exact, requested_price=requested_price,
                )
            else:
                # SL-only previews do not depend on volume constraints. Avoid
                # allowing an unrelated volume-info failure to silence /sl.
                if action != "set_sl":
                    self.rules = self.executor.volume_rules(self.config.symbol)
                plans, be_plans, be_fixtures = self._plan_mt5_action(
                    action, exact, requested_price=requested_price,
                )
        except Exception as error:
            if action == "basket_be":
                await message.reply_text("BASKET BE preview rejected: a required cost, quote, or symbol input is unavailable.")
                return
            if action == "set_sl":
                LOGGER.error(
                    "event=sl_preview_unavailable environment=%s error_type=%s",
                    self.config.environment, type(error).__name__,
                )
                await message.reply_text(
                    "SL preview unavailable: fresh broker quote or stop constraints could not be verified. "
                    "No request was sent."
                )
                return
            raise
        if action == "basket_be" and any(not plan.eligible for plan in be_plans):
            reason = next(plan.reason for plan in be_plans if not plan.eligible)
            await message.reply_text(f"BASKET BE preview rejected: {reason}.")
            return
        has_eligible = (
            any(plan.eligible for plan in be_plans)
            if action in {"be_now", "basket_be", "set_sl"}
            else any(plan.skip_reason is None for plan in plans)
        )
        if not has_eligible:
            reasons = []
            for plan, be_plan in zip(plans, be_plans):
                reason = plan.skip_reason or (be_plan.reason if be_plan and not be_plan.eligible else None)
                if reason:
                    entry = f", entry {_fmt(plan.entry_price)}" if action == "set_sl" else ""
                    reasons.append(f"Ticket {plan.ticket}{entry}: skipped — {reason}.")
            detail = "\n" + "\n".join(reasons) if reasons else ""
            await message.reply_text(f"No eligible positions for {ACTION_LABELS[action]}.{detail}")
            return
        preview = self.confirmations.issue(
            user_id=user.id, chat_id=chat.id, environment=self.config.environment,
            action=action, symbol=self.config.symbol, plans=plans, now=self.clock(),
            be_plans=be_plans, be_fixtures=be_fixtures, requested_price=requested_price,
        )
        LOGGER.info("event=close_preview_issued actor_id=%s environment=%s action=%s simulated=%s",
                    user.id, self.config.environment, action, self.executor is None)
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("Confirm", callback_data=f"{CALLBACK_PREFIX}confirm:{action}:{preview.token}"),
            InlineKeyboardButton("Cancel", callback_data=f"{CALLBACK_PREFIX}cancel:{action}:{preview.token}"),
        ]])
        await message.reply_text(
            _format_preview(preview)
            + ("\nConfirm this simulation? No real position will be changed."
               if self.executor is None else "\nConfirm this exact existing-ticket scope and proposed changes?"),
            reply_markup=keyboard,
        )

    async def callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query, user, chat = update.callback_query, update.effective_user, update.effective_chat
        if query is None or not query.data:
            return
        if user is None or chat is None or not authorized_private(self.config, user.id, chat.type):
            await query.answer("Not authorized for this private request.", show_alert=True)
            return
        parsed = _parse_callback(query.data)
        if parsed is None:
            await query.answer("This preview is invalid or expired.", show_alert=True)
            return
        verb, action, token = parsed
        if verb == "cancel":
            cancelled = self.confirmations.cancel(
                token=token, user_id=user.id, chat_id=chat.id,
                environment=self.config.environment, now=self.clock(),
            )
            if not cancelled:
                await query.answer("This preview is invalid or expired.", show_alert=True)
                return
            await query.answer("Cancelled.")
            if query.message is not None:
                await query.message.reply_text(
                    "SIMULATED preview cancelled. No position was changed."
                    if self.executor is None else "Preview cancelled. No MT5 request was sent."
                )
            return

        preview = self.confirmations.consume(
            token=token, user_id=user.id, chat_id=chat.id,
            environment=self.config.environment, action=action, now=self.clock(),
        )
        if preview is None:
            await query.answer("This preview is invalid, expired, or already used.", show_alert=True)
            return
        await query.answer("Simulation confirmed." if self.executor is None else "Confirmation consumed; revalidating.")
        if self.recovery_journal is not None:
            blocked = self.recovery_journal.block_message
            if blocked:
                await self._reply(query, blocked)
                return
        unavailable = self._unavailable_action_reason(preview.action)
        if unavailable is not None:
            await self._reply(query, unavailable)
            return
        try:
            current = self.provider.read_positions(preview.symbol)
        except Exception:
            await self._reply(query, "Action unavailable: fresh verified positions could not be read; no request was sent.")
            return
        exact_current = tuple(position for position in current if position.symbol == preview.symbol)
        if len({position.ticket for position in exact_current}) != len(exact_current):
            await self._reply(query, "Approval invalidated: fresh positions contain duplicate ticket identities. No request was sent.")
            return
        current_by_ticket = {
            position.ticket: position for position in current
            if position.symbol == preview.symbol and position.ticket in {plan.ticket for plan in preview.plans}
        }
        if preview.action in {"basket_be", "set_sl"} and {
            position.ticket for position in exact_current
        } != {plan.ticket for plan in preview.plans}:
            await self._reply(query, "Approval invalidated: basket membership changed. Request a fresh preview.")
            return
        if not _manifest_matches(preview.plans, current_by_ticket):
            await self._reply(
                query,
                "SIMULATION invalidated: a previewed position's identity, side, volume, or origin changed. No position was closed."
                if self.executor is None else
                "Approval invalidated: a previewed position's identity, side, volume, entry, origin, SL, or TP changed. No request was sent.",
            )
            return
        if self.executor is None and preview.action in {"be_now", "basket_be", "set_sl", "close_30_be", "close_half_be"}:
            try:
                current_plans, current_be_plans, current_be_fixtures = self._plan_action(
                    preview.action,
                    exact_current,
                    requested_price=preview.requested_price,
                )
            except Exception:
                await self._reply(query, "SIMULATION invalidated: fresh breakeven inputs could not be read. No change made.")
                return
            if (
                current_plans != preview.plans
                or current_be_plans != preview.be_plans
                or current_be_fixtures != preview.be_fixtures
            ):
                await self._reply(query, "SIMULATION invalidated: breakeven cost, quote, or symbol inputs changed. Request a fresh preview.")
                return
        if self.executor is None and self.simulator is None:
            await self._reply(
                query,
                "SIMULATION — confirmation validated, but no simulator is configured. No position was closed or simulated stop changed.",
            )
            return
        assert self.recovery_journal is not None
        action_id = hashlib.sha256(preview.token.encode("utf-8")).hexdigest()
        if self.executor is not None:
            try:
                if preview.action != "set_sl":
                    self.rules = self.executor.volume_rules(self.config.symbol)
                current_plans, current_be_plans, _ = self._plan_mt5_action(
                    preview.action, exact_current, requested_price=preview.requested_price,
                )
            except Exception:
                await self._reply(query, "Approval invalidated: fresh broker specifications or stop checks are unavailable. No request was sent.")
                return
            if current_plans != preview.plans or current_be_plans != preview.be_plans:
                await self._reply(query, "Approval invalidated: fresh volume or stop constraints changed. Request a new preview.")
                return
        try:
            self.recovery_journal.prepare(
                action_id=action_id,
                confirmation_digest=action_id,
                user_id=preview.user_id,
                chat_id=preview.chat_id,
                environment=preview.environment,
                action=preview.action,
                symbol=preview.symbol,
                tickets=preview.plans,
                be_targets={plan.ticket: plan.target_price for plan in preview.be_plans},
            )
        except CloseCommandReplay:
            await self._reply(query, "Action rejected: this approved command is already recorded. No retry sent.")
            return
        except CloseJournalError:
            await self._reply(
                query,
                "Action blocked: recovery intent could not be durably recorded; no request was dispatched. "
                "STATUS remains available.",
            )
            return
        if self.executor is not None:
            result_lines = self._execute_mt5_batch(preview, action_id, current_by_ticket)
        elif action == "be_now":
            result_lines = await self._execute_be_now_batch(preview, action_id)
        elif action in {"basket_be", "set_sl"}:
            result_lines = await self._execute_stop_batch(preview, action_id)
        else:
            result_lines = await self._execute_simulated_batch(
                preview.plans, preview.symbol, action_id,
                be_plans=preview.be_plans if action in {"close_30_be", "close_half_be"} else None,
            )
        LOGGER.info("event=close_preview_confirmed actor_id=%s environment=%s action=%s simulated=%s",
                    user.id, self.config.environment, action, self.executor is None)
        await self._reply(
            query,
            (f"SIMULATION — {ACTION_LABELS[action]} results for {preview.symbol}. No real trade was placed.\n"
             if self.executor is None else f"{self.config.environment.upper()} — {ACTION_LABELS[action]} results for {preview.symbol}.\n")
            + "\n".join(result_lines),
        )

    async def _execute_simulated_batch(
        self, plans: tuple[TicketPlan, ...], symbol: str, action_id: str,
        *, be_plans: tuple[BreakevenPlan, ...] | None = None,
    ) -> list[str]:
        assert self.simulator is not None
        assert self.recovery_journal is not None
        rows: list[str] = []
        unresolved = False
        persistence_failed = False
        for index, plan in enumerate(plans):
            if plan.skip_reason is not None or plan.planned_volume is None:
                rows.append(_skipped(plan))
                continue

            try:
                self.recovery_journal.begin_dispatch(action_id, plan.ticket)
            except CloseJournalError:
                rows.append(
                    f"Ticket {plan.ticket}: NOT DISPATCHED — recovery intent could not be durably advanced. "
                    "Further simulated closes are blocked."
                )
                if be_plans is not None:
                    rows.append(f"Ticket {plan.ticket}: BE not attempted — close was not dispatched.")
                rows.extend(
                    _not_processed(item, "recovery journal unavailable before dispatch")
                    for item in plans[index + 1 :]
                )
                persistence_failed = True
                break

            try:
                receipt = self.simulator.execute_close(plan)
            except Exception:
                state_available = True
                try:
                    after_error = self.provider.read_positions(symbol)
                    matches_after_error = tuple(
                        position for position in after_error
                        if position.symbol == symbol and position.ticket == plan.ticket
                    )
                    if len(matches_after_error) > 1:
                        state_available = False
                        current_after_error = None
                        observed = None
                    else:
                        current_after_error = matches_after_error[0] if matches_after_error else None
                        observed = plan.volume - current_after_error.volume if current_after_error else plan.volume
                except Exception:
                    state_available = False
                    current_after_error = None
                    observed = None
                row = _uncertain(
                    plan, "simulator failed before a receipt was available", observed,
                    current_after_error, state_available=state_available,
                )
                try:
                    self.recovery_journal.record_ticket(
                        action_id, plan.ticket, state="UNRESOLVED",
                        evidence="simulator exception; no action-correlated result receipt",
                    )
                except CloseJournalError:
                    persistence_failed = True
                    row += " Recovery outcome could not be persisted; journal remains blocked."
                rows.append(row)
                if be_plans is not None:
                    rows.append(
                        f"Ticket {plan.ticket}: BE not attempted — close outcome uncertain; reconciliation required."
                    )
                rows.extend(
                    _not_processed(item, "batch halted after uncertain outcome")
                    for item in plans[index + 1 :]
                )
                _record_not_processed(self.recovery_journal, action_id, plans[index + 1 :])
                if be_plans is not None:
                    _record_be_not_processed(self.recovery_journal, action_id, plans)
                unresolved = True
                break
            try:
                fresh = self.provider.read_positions(symbol)
            except Exception:
                row = _uncertain(
                    plan, "fresh fixture read unavailable", None, None, state_available=False
                )
                try:
                    self.recovery_journal.record_ticket(
                        action_id, plan.ticket, state="UNRESOLVED",
                        evidence="fresh fixture read unavailable after dispatch",
                    )
                except CloseJournalError:
                    persistence_failed = True
                    row += " Recovery outcome could not be persisted; journal remains blocked."
                rows.append(row)
                if be_plans is not None:
                    rows.append(
                        f"Ticket {plan.ticket}: BE not attempted — close outcome uncertain; reconciliation required."
                    )
                rows.extend(
                    _not_processed(item, "batch halted after uncertain outcome")
                    for item in plans[index + 1 :]
                )
                _record_not_processed(self.recovery_journal, action_id, plans[index + 1 :])
                if be_plans is not None:
                    _record_be_not_processed(self.recovery_journal, action_id, plans)
                unresolved = True
                break
            matches = tuple(
                position for position in fresh
                if position.symbol == symbol and position.ticket == plan.ticket
            )
            if len(matches) > 1:
                row = _uncertain(
                    plan, "duplicate ticket identity in fresh fixture", None, None,
                    state_available=False,
                )
                try:
                    self.recovery_journal.record_ticket(
                        action_id, plan.ticket, state="UNRESOLVED",
                        evidence="duplicate ticket identity in post-dispatch fixture",
                    )
                except CloseJournalError:
                    persistence_failed = True
                    row += " Recovery outcome could not be persisted; journal remains blocked."
                rows.append(row)
                if be_plans is not None:
                    rows.append(
                        f"Ticket {plan.ticket}: BE not attempted — close outcome uncertain; reconciliation required."
                    )
                rows.extend(
                    _not_processed(item, "batch halted after uncertain outcome")
                    for item in plans[index + 1 :]
                )
                _record_not_processed(self.recovery_journal, action_id, plans[index + 1 :])
                if be_plans is not None:
                    _record_be_not_processed(self.recovery_journal, action_id, plans)
                unresolved = True
                break
            current = matches[0] if matches else None
            row, ticket_state, uncertain, verified_closed = _verify_simulated_result(
                plan, receipt, current
            )
            try:
                self.recovery_journal.record_ticket(
                    action_id,
                    plan.ticket,
                    state=ticket_state,
                    evidence=_journal_evidence(ticket_state),
                    verified_closed_volume=verified_closed,
                )
            except CloseJournalError:
                persistence_failed = True
                row += (
                    " Outcome matched this process's fixture read but could not be durably recorded; "
                    "treat recovery as unresolved and do not retry."
                )
            rows.append(row)
            if uncertain:
                if be_plans is not None:
                    rows.append(
                        f"Ticket {plan.ticket}: BE not attempted — close outcome uncertain; reconciliation required."
                    )
                rows.extend(
                    _not_processed(item, "batch halted after uncertain outcome")
                    for item in plans[index + 1 :]
                )
                _record_not_processed(self.recovery_journal, action_id, plans[index + 1 :])
                if be_plans is not None:
                    _record_be_not_processed(self.recovery_journal, action_id, plans)
                unresolved = True
                break
            if persistence_failed:
                if be_plans is not None:
                    rows.append(
                        f"Ticket {plan.ticket}: BE not attempted — close verification could not be durably recorded."
                    )
                rows.extend(
                    _not_processed(item, "batch halted because recovery result could not be persisted")
                    for item in plans[index + 1 :]
                )
                break
            if be_plans is not None:
                be_plan = be_plans[index]
                if ticket_state != "VERIFIED":
                    _record_be_not_processed(
                        self.recovery_journal, action_id, (plan,),
                        evidence="BE not attempted because planned close was not fully verified",
                    )
                    if ticket_state == "PARTIAL":
                        rows.append(
                            f"Ticket {plan.ticket}: BE not attempted — verified short fill; "
                            "existing SL unchanged. Request fresh confirmation for any follow-up."
                        )
                    else:
                        rows.append(f"Ticket {plan.ticket}: BE not attempted — close was not verified as planned.")
                    continue
                be_row, be_unresolved, be_persistence_failed = await self._execute_be_leg(
                    action_id, plan.ticket, symbol
                )
                rows.append(be_row)
                if be_unresolved or be_persistence_failed:
                    rows.extend(
                        _not_processed(item, "batch halted after uncertain BE stop outcome")
                        for item in plans[index + 1 :]
                    )
                    _record_not_processed(self.recovery_journal, action_id, plans[index + 1 :])
                    _record_be_not_processed(self.recovery_journal, action_id, plans[index + 1 :])
                    unresolved = be_unresolved or be_persistence_failed
                    persistence_failed = be_persistence_failed
                    break
        if not rows:
            rows.append("No eligible fixture tickets; no simulated close was applied.")
        if not persistence_failed:
            try:
                self.recovery_journal.finish(
                    action_id, state="UNRESOLVED" if unresolved else "COMPLETED"
                )
            except CloseJournalError:
                rows.append(
                    "Command completion could not be durably recorded. Further simulated closes are blocked "
                    "until recovery; no previous approval will be replayed."
                )
        return rows

    def _execute_mt5_batch(
        self,
        preview: ClosePreview,
        action_id: str,
        approved_positions: dict[int, PositionSnapshot],
    ) -> list[str]:
        """Dispatch only the fixed confirmed tickets and halt on uncertainty."""
        assert self.executor is not None and self.recovery_journal is not None
        rows: list[str] = []
        unresolved = False
        plans_by_ticket = {item.ticket: item for item in preview.be_plans}
        for index, plan in enumerate(preview.plans):
            if plan.skip_reason is not None:
                rows.append(f"Ticket {plan.ticket}: SKIPPED — {plan.skip_reason}. No request sent.")
                continue
            if preview.action in {"close_third", "close_half", "close_all"}:
                try:
                    receipt = self.executor.close_position(
                        plan, approved_positions[plan.ticket], action_id=action_id,
                    )
                except Exception:
                    receipt = None
                    try:
                        self.recovery_journal.record_ticket(
                            action_id, plan.ticket, state="UNRESOLVED",
                            evidence="executor raised; dispatch boundary cannot be established",
                        )
                    except CloseJournalError:
                        pass
                    rows.append(f"Ticket {plan.ticket}: UNCERTAIN — executor outcome unavailable; reconciliation required.")
                    unresolved = True
                    receipt = None
                if receipt is None:
                    pass
                elif receipt.kind == "verified":
                    rows.append(
                        f"Ticket {plan.ticket}: VERIFIED close {receipt.closed_volume} lots; "
                        f"requested {plan.requested_volume} ({plan.requested_percentage}%), "
                        f"remaining {receipt.remaining_volume if receipt.remaining_volume is not None else 'unavailable'} lots."
                    )
                elif receipt.kind == "partial":
                    actual_pct = (receipt.closed_volume / plan.volume * Decimal("100")) if receipt.closed_volume else Decimal("0")
                    rows.append(
                        f"Ticket {plan.ticket}: PARTIAL verified close {receipt.closed_volume} lots "
                        f"({actual_pct.quantize(Decimal('0.01'))}%); planned {plan.planned_volume}; "
                        f"remaining {receipt.remaining_volume if receipt.remaining_volume is not None else 'unavailable'} lots; "
                        "no automatic retry."
                    )
                elif receipt.kind == "rejected":
                    rows.append(f"Ticket {plan.ticket}: REJECTED — {receipt.reason}; no retry sent.")
                else:
                    rows.append(f"Ticket {plan.ticket}: UNCERTAIN — {receipt.reason}; reconciliation required.")
                    unresolved = True
            else:
                be_plan = plans_by_ticket.get(plan.ticket)
                if be_plan is None or not be_plan.eligible or be_plan.target_price is None:
                    reason = be_plan.reason if be_plan is not None else "stop plan unavailable"
                    rows.append(f"Ticket {plan.ticket}: SKIPPED — {reason}. No request sent.")
                    continue
                current = approved_positions[plan.ticket]
                if be_plan.already_protected:
                    self.recovery_journal.record_be(
                        action_id, plan.ticket, state="VERIFIED",
                        evidence="fresh preflight confirms existing SL is equally or more protective",
                        verified_stop_loss=current.stop_loss,
                    )
                    rows.append(
                        f"Ticket {plan.ticket}: VERIFIED no-op; current SL {current.stop_loss} is already "
                        f"equally or more protective than {be_plan.target_price}. TP unchanged."
                    )
                    continue
                try:
                    receipt = self.executor.modify_sl(
                        current, be_plan.target_price, action_id=action_id,
                    )
                except Exception:
                    try:
                        self.recovery_journal.record_be(
                            action_id, plan.ticket, state="UNRESOLVED",
                            evidence="executor raised; SL dispatch outcome cannot be established",
                        )
                    except CloseJournalError:
                        pass
                    receipt = None
                if receipt is None:
                    rows.append(f"Ticket {plan.ticket}: UNCERTAIN SL outcome; no retry sent; reconciliation required.")
                    unresolved = True
                elif receipt.kind == "verified":
                    rows.append(
                        f"Ticket {plan.ticket}: VERIFIED SL {current.stop_loss} → {receipt.value}; TP unchanged."
                    )
                elif receipt.kind == "rejected":
                    rows.append(f"Ticket {plan.ticket}: REJECTED — {receipt.reason}; no retry sent.")
                else:
                    rows.append(f"Ticket {plan.ticket}: UNCERTAIN — {receipt.reason}; reconciliation required.")
                    unresolved = True
            if unresolved:
                for later in preview.plans[index + 1:]:
                    rows.append(f"Ticket {later.ticket}: NOT PROCESSED — batch halted for reconciliation.")
                    try:
                        if preview.action in {"close_third", "close_half", "close_all"} and later.skip_reason is None:
                            self.recovery_journal.record_ticket(
                                action_id, later.ticket, state="NOT_PROCESSED",
                                evidence="batch halted after uncertain broker outcome",
                            )
                        elif later.skip_reason is None:
                            self.recovery_journal.record_be(
                                action_id, later.ticket, state="NOT_PROCESSED",
                                evidence="batch halted after uncertain broker outcome",
                            )
                    except CloseJournalError:
                        pass
                break
        self.recovery_journal.finish(action_id, state="UNRESOLVED" if unresolved else "COMPLETED")
        return rows

    async def _execute_be_now_batch(self, preview: ClosePreview, action_id: str) -> list[str]:
        assert self.simulator is not None
        assert self.recovery_journal is not None
        rows: list[str] = []
        unresolved = False
        persistence_failed = False
        for index, (identity, plan) in enumerate(zip(preview.plans, preview.be_plans)):
            if not plan.eligible:
                rows.append(f"Ticket {plan.ticket}: BE unavailable — {plan.reason}. No simulated stop change.")
                _record_be_not_processed(
                    self.recovery_journal, action_id, (identity,),
                    evidence=f"BE ineligible at preview: {plan.reason}",
                )
                continue
            try:
                current_positions = self.provider.read_positions(preview.symbol)
            except Exception:
                current_positions = ()
            current_matches = [p for p in current_positions if p.symbol == preview.symbol and p.ticket == identity.ticket]
            if len(current_matches) != 1:
                rows.append(f"Ticket {plan.ticket}: BE uncertain — fresh position identity unavailable; batch halted.")
                try:
                    self.recovery_journal.record_be(
                        action_id, plan.ticket, state="UNRESOLVED",
                        evidence="fresh position missing/duplicate before simulated stop leg",
                    )
                except CloseJournalError:
                    persistence_failed = True
                unresolved = True
            else:
                row, unresolved, persistence_failed = await self._execute_be_leg(
                    action_id, plan.ticket, preview.symbol, existing=current_matches[0],
                    expected_plan=plan, expected_fixture=preview.be_fixtures[index],
                    calculation="entry",
                )
                rows.append(row)
            if unresolved or persistence_failed:
                for later_identity, later_plan in zip(preview.plans[index + 1 :], preview.be_plans[index + 1 :]):
                    rows.append(f"Ticket {later_plan.ticket}: BE not processed — earlier stop outcome requires reconciliation.")
                    _record_be_not_processed(self.recovery_journal, action_id, (later_identity,))
                break
        try:
            self.recovery_journal.finish(action_id, state="UNRESOLVED" if unresolved or persistence_failed else "COMPLETED")
        except CloseJournalError:
            rows.append("BE command completion could not be durably recorded; recovery is required. No retry sent.")
        return rows or ["No eligible positions; no simulated stop change was made."]

    async def _execute_stop_batch(self, preview: ClosePreview, action_id: str) -> list[str]:
        """Revalidate a full stop manifest, then apply only approved simulated SL changes."""

        assert self.simulator is not None and self.recovery_journal is not None
        label = "SL" if preview.action == "set_sl" else "BASKET BE"
        rows: list[str] = []
        try:
            fresh = self.provider.read_positions(preview.symbol)
            exact = tuple(position for position in fresh if position.symbol == preview.symbol)
        except Exception:
            exact = ()
        if (
            {position.ticket for position in exact} != {plan.ticket for plan in preview.plans}
            or not _manifest_matches(
                preview.plans,
                {position.ticket: position for position in exact},
            )
        ):
            for identity in preview.plans:
                _record_be_not_processed(
                    self.recovery_journal, action_id, (identity,),
                    evidence="basket membership or position manifest changed before simulated dispatch",
                )
            self.recovery_journal.finish(action_id)
            return [f"{label} invalidated: basket membership or position data changed. No stop was changed; request a fresh preview."]
        try:
            plans, current_be_plans, current_fixtures = self._plan_action(
                preview.action,
                exact,
                requested_price=preview.requested_price,
            )
        except Exception:
            plans, current_be_plans, current_fixtures = (), (), ()
        if (
            plans != preview.plans
            or current_be_plans != preview.be_plans
            or current_fixtures != preview.be_fixtures
            or (preview.action == "basket_be" and any(not plan.eligible for plan in current_be_plans))
        ):
            for identity in preview.plans:
                _record_be_not_processed(
                    self.recovery_journal, action_id, (identity,),
                    evidence="basket target, cost, quote, or stop preflight changed before dispatch",
                )
            self.recovery_journal.finish(action_id)
            return [f"{label} invalidated: target or stop preflight changed. No stop was changed; request a fresh preview."]

        current_by_ticket = {position.ticket: position for position in exact}
        applied_stop_targets: dict[int, Decimal] = {}
        unresolved = False
        persistence_failed = False
        for index, (identity, plan) in enumerate(zip(preview.plans, preview.be_plans)):
            if preview.action in {"basket_be", "set_sl"}:
                try:
                    latest = tuple(
                        item for item in self.provider.read_positions(preview.symbol)
                        if item.symbol == preview.symbol
                    )
                    latest_plans, latest_be_plans, latest_fixtures = self._plan_action(
                        preview.action, latest, requested_price=preview.requested_price,
                    )
                    same_membership = {item.ticket for item in latest} == {
                        item.ticket for item in preview.plans
                    }
                    same_targets = len(latest_be_plans) == len(preview.be_plans)
                    if same_targets:
                        for actual, approved in zip(latest_be_plans, preview.be_plans):
                            if approved.ticket in applied_stop_targets:
                                matches = (
                                    actual.eligible
                                    and actual.target_price == approved.target_price
                                    and actual.already_protected
                                )
                            else:
                                matches = actual == approved
                            if not matches:
                                same_targets = False
                                break
                    latest_by_ticket = {item.ticket: item for item in latest}
                    expected_plans = tuple(
                        replace(identity, stop_loss=applied_stop_targets.get(identity.ticket, identity.stop_loss))
                        for identity in preview.plans
                    )
                    same_identity = same_membership and _manifest_matches(
                        preview.plans, latest_by_ticket, expected_stops=applied_stop_targets,
                    )
                    same_inputs = len(latest_fixtures) == len(preview.be_fixtures)
                    if same_inputs:
                        for approved_fixture, current_fixture in zip(
                            preview.be_fixtures, latest_fixtures,
                        ):
                            if approved_fixture is None or current_fixture is None:
                                same_inputs = approved_fixture is current_fixture
                                if not same_inputs:
                                    break
                                continue
                            expected_fixture = replace(
                                approved_fixture,
                                stop_loss=applied_stop_targets.get(
                                    approved_fixture.ticket, approved_fixture.stop_loss,
                                ),
                            )
                            if current_fixture != expected_fixture:
                                same_inputs = False
                                break
                    if not (
                        same_identity and latest_plans == expected_plans
                        and same_targets and same_inputs
                    ):
                        raise ValueError("basket state changed")
                except Exception:
                    for later_identity, later_plan in zip(
                        preview.plans[index:], preview.be_plans[index:],
                    ):
                        self.recovery_journal.record_be(
                            action_id, later_plan.ticket, state="NOT_PROCESSED",
                            evidence="full basket changed before stop dispatch",
                        )
                        if later_plan.ticket == plan.ticket:
                            rows.append(
                                f"Ticket {plan.ticket}: not applied — basket membership or approved state changed; request a fresh preview."
                            )
                        else:
                            rows.append(
                                f"Ticket {later_plan.ticket}: not processed — basket state changed before dispatch."
                            )
                    break
                current_by_ticket = latest_by_ticket
            current = current_by_ticket[plan.ticket]
            if not plan.eligible:
                self.recovery_journal.record_be(
                    action_id, plan.ticket, state="NOT_PROCESSED",
                    evidence=f"stop preflight skipped ticket: {plan.reason}",
                )
                rows.append(f"Ticket {plan.ticket}: skipped — {plan.reason}.")
                continue
            if plan.already_protected:
                try:
                    self.recovery_journal.record_be(
                        action_id, plan.ticket, state="VERIFIED",
                        evidence="existing stop is already equally or more protective than shared target",
                        verified_stop_loss=current.stop_loss,
                    )
                except CloseJournalError:
                    unresolved = persistence_failed = True
                    rows.append(f"Ticket {plan.ticket}: unchanged stop observed, but journal verification failed; recovery required.")
                    break
                rows.append(
                    f"Ticket {plan.ticket}: unchanged — current SL {_fmt(current.stop_loss)} is already at the requested target {_fmt(plan.target_price)}."
                )
                continue
            row, unresolved, persistence_failed = await self._execute_be_leg(
                action_id, plan.ticket, preview.symbol, existing=current,
                expected_plan=plan, expected_fixture=preview.be_fixtures[index],
                calculation="explicit" if preview.action == "set_sl" else "approved",
                result_label="SL" if preview.action == "set_sl" else "BE",
            )
            rows.append(row)
            if "verified —" in row:
                applied_stop_targets[plan.ticket] = plan.target_price
            if unresolved or persistence_failed:
                for later_identity, later_plan in zip(preview.plans[index + 1 :], preview.be_plans[index + 1 :]):
                    rows.append(f"Ticket {later_plan.ticket}: not processed — an earlier stop outcome requires reconciliation.")
                    _record_be_not_processed(self.recovery_journal, action_id, (later_identity,))
                break
        try:
            self.recovery_journal.finish(
                action_id,
                state="UNRESOLVED" if unresolved or persistence_failed else "COMPLETED",
            )
        except CloseJournalError:
            rows.append("Basket completion could not be durably recorded; recovery is required. No retry sent.")
        return rows

    async def _execute_be_leg(
        self,
        action_id: str,
        ticket: int,
        symbol: str,
        *,
        existing: PositionSnapshot | None = None,
        expected_plan: BreakevenPlan | None = None,
        expected_fixture: BreakevenFixture | None = None,
        calculation: str = "cost",
        result_label: str = "BE",
    ) -> tuple[str, bool, bool]:
        """Recalculate against fresh remainder, journal intent, simulate, then verify fresh state."""

        assert self.simulator is not None
        assert self.recovery_journal is not None
        assert self.breakeven_provider is not None and self.profit_calculator is not None
        if existing is None:
            try:
                positions = self.provider.read_positions(symbol)
                matches = [p for p in positions if p.symbol == symbol and p.ticket == ticket]
            except Exception:
                matches = []
            if len(matches) != 1:
                try:
                    self.recovery_journal.record_be(
                        action_id, ticket, state="UNRESOLVED",
                        evidence="fresh position unavailable before simulated stop dispatch",
                    )
                except CloseJournalError:
                    return (f"Ticket {ticket}: {result_label} uncertain — fresh position unavailable; journal blocked; no stop retry.", True, True)
                return (f"Ticket {ticket}: {result_label} uncertain — fresh position unavailable; no stop retry.", True, False)
            existing = matches[0]
        if existing.origin != "manual":
            self.recovery_journal.record_be(
                action_id, ticket, state="NOT_PROCESSED",
                evidence="fresh position origin is not eligible for mock mutation",
            )
            return (
                f"Ticket {ticket}: {result_label} not applied — fresh position origin is not eligible for mock mutation. "
                "Request a new preview if this fixture is corrected.", False, False
            )
        try:
            fixture = self.breakeven_provider.read(ticket)
        except Exception:
            fixture = None
        if fixture is None:
            self.recovery_journal.record_be(
                action_id, ticket, state="NOT_PROCESSED",
                evidence="fresh remainder cost/quote fixture unavailable",
            )
            return (f"Ticket {ticket}: {result_label} unavailable — fresh cost/quote fixture missing.", False, False)
        if expected_fixture is not None and fixture != expected_fixture:
            self.recovery_journal.record_be(
                action_id, ticket, state="NOT_PROCESSED",
                evidence="fresh BE fixture changed after confirmation revalidation",
            )
            return (
                f"Ticket {ticket}: {result_label} not applied — fresh cost, quote, or stop inputs differ from the approved preview. "
                "Request a new confirmation.", False, False
            )
        if calculation == "entry":
            plan = plan_entry_breakeven(existing, fixture, now=self.clock())
        elif calculation == "explicit" and expected_plan is not None and expected_plan.target_price is not None:
            plan = plan_explicit_stop(
                existing, fixture, expected_plan.target_price, now=self.clock()
            )
        elif calculation == "approved" and expected_plan is not None:
            plan = expected_plan
        else:
            plan = plan_breakeven(existing, fixture, self.profit_calculator, now=self.clock())
        if expected_plan is not None and plan != expected_plan:
            self.recovery_journal.record_be(
                action_id, ticket, state="NOT_PROCESSED",
                evidence="fresh BE inputs changed after confirmation revalidation",
            )
            return (
                f"Ticket {ticket}: {result_label} not applied — fresh cost, quote, or stop inputs differ from the approved preview. "
                "Request a new confirmation.", False, False
            )
        if not plan.eligible or plan.target_price is None:
            self.recovery_journal.record_be(
                action_id, ticket, state="NOT_PROCESSED",
                evidence=f"fresh remainder BE preflight failed: {plan.reason}",
            )
            return (f"Ticket {ticket}: {result_label} unavailable — {plan.reason}. Existing SL unchanged.", False, False)
        if plan.already_protected:
            self.recovery_journal.record_be(
                action_id, ticket, state="VERIFIED",
                evidence="fresh read confirms existing SL is equally or more protective",
                verified_stop_loss=existing.stop_loss,
            )
            return (
                f"Ticket {ticket}: {result_label} no-op verified — existing SL {_fmt(existing.stop_loss)} is already protective; "
                f"estimated threshold {_fmt(plan.target_price)}. TP unchanged.", False, False
            )
        try:
            self.recovery_journal.begin_be_dispatch(action_id, ticket, plan.target_price)
        except CloseJournalError:
            return (f"Ticket {ticket}: {result_label} not dispatched — stop intent could not be durably recorded; batch halted.", False, True)
        try:
            receipt = self.simulator.execute_stop(ticket, plan.target_price, existing)
        except Exception:
            receipt = None
        try:
            fresh_positions = self.provider.read_positions(symbol)
            matches = [p for p in fresh_positions if p.symbol == symbol and p.ticket == ticket]
        except Exception:
            matches = []
        fresh = matches[0] if len(matches) == 1 else None
        valid_identity = fresh is not None and (
            fresh.position_id == existing.position_id and fresh.volume == existing.volume
            and fresh.direction == existing.direction and fresh.take_profit == existing.take_profit
        )
        target_present = bool(valid_identity and fresh is not None and _is_at_least_as_protective(
            fresh.direction, fresh.stop_loss, plan.target_price
        ))
        if target_present:
            try:
                self.recovery_journal.record_be(
                    action_id, ticket, state="VERIFIED",
                    evidence="fresh fixture confirms target or more-protective SL; TP and volume unchanged",
                    verified_stop_loss=fresh.stop_loss,
                )
            except CloseJournalError:
                return (f"Ticket {ticket}: {result_label} observed but outcome could not be journaled; treat as uncertain; no retry.", True, True)
            uncertainty_note = " response uncertain; " if receipt is None or receipt.kind.startswith("uncertain") else " "
            return (
                f"Ticket {ticket}: {result_label} verified —{uncertainty_note}estimated stop {_fmt(plan.target_price)}, "
                f"estimated net at stop {_fmt_currency(plan.estimated_net, fixture.account_currency)}; "
                f"observed SL {_fmt(fresh.stop_loss)}. TP unchanged.", False, False
            )
        definitely_rejected = receipt is not None and receipt.kind == "rejected" and valid_identity and fresh is not None and fresh.stop_loss == existing.stop_loss
        if definitely_rejected:
            self.recovery_journal.record_be(
                action_id, ticket, state="REJECTED",
                evidence="simulator rejection and fresh read confirm original SL, TP and volume unchanged",
            )
            return (f"Ticket {ticket}: {result_label} rejected — existing SL {_fmt(existing.stop_loss)} verified unchanged; no retry sent.", False, False)
        reason = receipt.detail if receipt is not None else "simulator response unavailable"
        try:
            self.recovery_journal.record_be(
                action_id, ticket, state="UNRESOLVED",
                evidence=f"stop result uncertain; fresh SL did not verify target ({reason})",
            )
        except CloseJournalError:
            pass
        return (f"Ticket {ticket}: {result_label} uncertain — fresh read did not verify the estimated stop. No retry sent; batch halted for reconciliation.", True, False)

    async def _reply(self, query: object, text: str) -> None:
        message = getattr(query, "message", None)
        if message is not None:
            await message.reply_text(text)


def _manifest_matches(
    plans: tuple[TicketPlan, ...],
    current: dict[int, PositionSnapshot],
    *, expected_stops: dict[int, Decimal | None] | None = None,
) -> bool:
    for plan in plans:
        position = current.get(plan.ticket)
        if position is None:
            return False
        if (position.position_id != plan.position_id or position.symbol != plan.symbol
                or position.direction != plan.direction or position.volume != plan.volume
                or position.origin != plan.origin
                or position.entry_price != plan.entry_price
                or position.stop_loss != (expected_stops or {}).get(plan.ticket, plan.stop_loss)
                or position.take_profit != plan.take_profit):
            return False
    return True


def _identity_plan(position: PositionSnapshot) -> TicketPlan:
    return TicketPlan(
        ticket=position.ticket,
        position_id=position.position_id,
        symbol=position.symbol,
        direction=position.direction,
        volume=position.volume,
        origin=position.origin,
        requested_volume=None,
        requested_percentage=Decimal("0"),
        planned_volume=None,
        planned_percentage=None,
        remaining_volume=position.volume,
        skip_reason=None,
        stop_loss=position.stop_loss,
        take_profit=position.take_profit,
        entry_price=position.entry_price,
    )


def _is_at_least_as_protective(direction: str, actual_stop: Decimal | None, target: Decimal) -> bool:
    if actual_stop is None:
        return False
    return actual_stop >= target if direction == "BUY" else actual_stop <= target


def _parse_callback(data: str) -> tuple[str, CloseAction, str] | None:
    parts = data.split(":", 3)
    if len(parts) != 4 or parts[0] != "close-preview" or parts[1] not in {"confirm", "cancel"}:
        return None
    if parts[2] not in ACTION_LABELS or not parts[3] or len(parts[3]) > 64:
        return None
    return parts[1], parts[2], parts[3]  # type: ignore[return-value]


def _parse_action_button(data: str) -> CloseAction | None:
    prefix, separator, action = data.partition(":")
    if prefix != ACTION_BUTTON_CALLBACK_PREFIX.rstrip(":") or not separator:
        return None
    return action if action in ACTION_LABELS else None  # type: ignore[return-value]


def _format_preview(preview: ClosePreview) -> str:
    simulated = preview.environment in {"local", "local-mock"}
    lines = [
        f"{('SIMULATED ' if simulated else '')}PREVIEW — "
        f"{ACTION_LABELS[preview.action]} {preview.symbol} in {preview.environment}.",
        "Confirmed ticket scope (manual or verified EA origin only): "
        + (", ".join(str(plan.ticket) for plan in preview.plans) or "none") + ".",
    ]
    if preview.action == "set_sl" and preview.be_plans:
        target = preview.requested_price
        lines.append(f"Shared requested SL: {_fmt(target)}. TP will remain unchanged.")
    elif preview.action == "basket_be" and preview.be_plans:
        total = sum((plan.volume for plan in preview.plans), Decimal("0"))
        first = preview.be_plans[0]
        lines.append(
            f"Basket side: {preview.plans[0].direction} · total lots: {_fmt(total)} · "
            f"shared estimated target: {_fmt(first.target_price)}."
        )
        lines.append("Target balances combined estimated open P/L and documented mock costs; it is not a guaranteed fill price.")
    elif preview.action == "be_now":
        lines.append("Standalone BE NOW targets each ticket's exact entry price without cost adjustment.")
    else:
        lines.append("The estimated stop is not a guaranteed fill price; actual fills and costs may differ.")
    if not preview.plans:
        lines.append("No exact-symbol positions in the simulated fixture.")
    be_by_ticket = {plan.ticket: plan for plan in preview.be_plans}
    for close_plan in preview.plans:
        be_plan = be_by_ticket.get(close_plan.ticket)
        fixture = _fixture_for_ticket(preview, close_plan.ticket)
        currency = fixture.account_currency if fixture is not None else None
        context = _format_be_fixture_context(fixture, preview.issued_at)
        if preview.action == "be_now":
            if be_plan is None or not be_plan.eligible:
                reason = be_plan.reason if be_plan is not None else "breakeven fixture unavailable"
                lines.append(f"Ticket {close_plan.ticket}: BE unavailable — {reason}.")
            else:
                current_sl = fixture.stop_loss if fixture is not None else close_plan.stop_loss
                proposed_sl = "unchanged" if be_plan.already_protected else _fmt(be_plan.target_price)
                state = "unchanged (already more protective)" if be_plan.already_protected else "eligible"
                lines.append(
                    f"Ticket {close_plan.ticket} ({close_plan.direction}): {state}; current SL "
                    f"{_fmt(current_sl)} → proposed SL {proposed_sl}."
                )
        elif preview.action == "basket_be":
            if be_plan is None or not be_plan.eligible:
                reason = be_plan.reason if be_plan is not None else "basket breakeven input unavailable"
                lines.append(f"Ticket {close_plan.ticket}: basket BE unavailable — {reason}.")
            else:
                current_sl = fixture.stop_loss if fixture is not None else None
                proposed_sl = "unchanged (already more protective)" if be_plan.already_protected else _fmt(be_plan.target_price)
                lines.append(
                    f"Ticket {close_plan.ticket} ({close_plan.direction}, {_fmt(close_plan.volume)} lots): "
                    f"current SL {_fmt(current_sl)} → proposed SL {proposed_sl}."
                )
        elif preview.action == "set_sl":
            current_sl = fixture.stop_loss if fixture is not None else close_plan.stop_loss
            if be_plan is None or not be_plan.eligible:
                reason = be_plan.reason if be_plan is not None else "quote/spec fixture unavailable"
                lines.append(
                    f"Ticket {close_plan.ticket} ({close_plan.direction}, entry {_fmt(close_plan.entry_price)}): "
                    f"skipped — {reason}."
                )
            else:
                proposed = "unchanged (already at requested SL)" if be_plan.already_protected else _fmt(be_plan.target_price)
                lines.append(
                    f"Ticket {close_plan.ticket} ({close_plan.direction}, entry {_fmt(close_plan.entry_price)}): "
                    f"current SL {_fmt(current_sl)} → proposed SL {proposed}."
                )
        elif close_plan.skip_reason:
            lines.append(f"Ticket {close_plan.ticket}: skipped — {close_plan.skip_reason}.")
        elif be_plan is not None:
            lines.append(
                f"Ticket {close_plan.ticket} ({close_plan.direction}): close requested "
                f"{_fmt(close_plan.requested_volume)} ({_fmt_percentage(close_plan.requested_percentage)}%), "
                f"planned {_fmt(close_plan.planned_volume)} ({_fmt_percentage(close_plan.planned_percentage)}%), "
                f"remainder {_fmt(close_plan.remaining_volume)}; BE estimated stop "
                f"{_fmt(be_plan.target_price)}, estimated net at stop "
                f"{_fmt_currency(be_plan.estimated_net, currency)}.{context}"
            )
        else:
            lines.append(
                f"Ticket {close_plan.ticket} ({close_plan.direction}, {close_plan.origin} candidate): "
                f"requested {_fmt(close_plan.requested_volume)} ({_fmt_percentage(close_plan.requested_percentage)}%); "
                f"planned {_fmt(close_plan.planned_volume)} ({_fmt_percentage(close_plan.planned_percentage)}%); "
                f"remaining {_fmt(close_plan.remaining_volume)}."
            )
    return "\n".join(lines)


def _fixture_for_ticket(preview: ClosePreview, ticket: int) -> BreakevenFixture | None:
    for fixture in preview.be_fixtures:
        if fixture is not None and fixture.ticket == ticket:
            return fixture
    return None


def _format_be_fixture_context(fixture: BreakevenFixture | None, issued_at: float) -> str:
    if fixture is None:
        return " Cost model: unavailable; quote age: unavailable; simulated fixture."
    age = "Unavailable"
    if fixture.quote_timestamp is not None:
        age = _fmt(Decimal(str(issued_at - fixture.quote_timestamp))) + "s"
    states = (
        fixture.entry_commission.state,
        fixture.fees_remaining.state,
        fixture.swap_remaining.state,
        fixture.exit_commission_per_lot.state,
        fixture.exit_fees_per_lot.state,
    )
    cost_state = "known" if all(state in {"known_zero", "known_nonzero"} for state in states) else "unavailable"
    return (
        f" Quote timestamp {fixture.quote_timestamp if fixture.quote_timestamp is not None else 'Unavailable'}; "
        f"age {age}; account currency {fixture.account_currency or 'Unavailable'}; "
        f"cost model {cost_state} ({', '.join(states)}); simulated fixture."
    )


def _fmt(value: Decimal | None) -> str:
    if value is None:
        return "Unavailable"
    return format(value.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP).normalize(), "f")


def _fmt_percentage(value: Decimal | None) -> str:
    if value is None:
        return "Unavailable"
    return format(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def _fmt_currency(value: Decimal | None, currency: str | None) -> str:
    return "Unavailable" if value is None or currency is None else f"{_fmt(value)} {currency}"


def _verify_simulated_result(
    plan: TicketPlan,
    receipt: SimulatedReceipt,
    current: PositionSnapshot | None,
) -> tuple[str, str, bool, Decimal | None]:
    before = plan.volume
    after = current.volume if current is not None else Decimal("0")
    if current is not None and (
        current.symbol != plan.symbol
        or current.direction != plan.direction
        or current.position_id != plan.position_id
        or current.origin != plan.origin
    ):
        return _uncertain(plan, "fresh fixture identity changed", None, current), "UNRESOLVED", True, None

    observed = before - after
    if receipt.kind == "rejected":
        if observed == 0:
            return (
                f"Ticket {plan.ticket}: REJECTED (simulation); requested {_fmt(plan.requested_volume)}, "
                f"({_fmt_percentage(plan.requested_percentage)}%), planned {_fmt(plan.planned_volume)} "
                f"({_fmt_percentage(plan.planned_percentage)}%), verified closed 0 (0.00%), remaining {_fmt(after)}.",
                "REJECTED",
                False,
                Decimal("0"),
            )
        return (
            _uncertain(plan, "rejection conflicts with changed fixture state", observed, current),
            "UNRESOLVED", True, None,
        )

    if receipt.kind in {"uncertain_before_change", "uncertain_after_change"}:
        return (
            _uncertain(plan, receipt.detail, observed if observed > 0 else None, current),
            "UNRESOLVED", True, None,
        )

    if receipt.applied_volume is None or observed != receipt.applied_volume or observed <= 0:
        return (
            _uncertain(plan, "fresh fixture state disagrees with simulated receipt", observed, current),
            "UNRESOLVED", True, None,
        )
    actual_percentage = observed / before * Decimal("100")
    label = (
        "SHORT FILL VERIFIED (simulation)"
        if observed < plan.planned_volume
        else "CLOSE VERIFIED (simulation)"
    )
    return (
        f"Ticket {plan.ticket}: {label} — requested {_fmt(plan.requested_volume)} "
        f"({_fmt_percentage(plan.requested_percentage)}%), planned {_fmt(plan.planned_volume)} "
        f"({_fmt_percentage(plan.planned_percentage)}%), verified closed {_fmt(observed)} "
        f"({_fmt_percentage(actual_percentage)}%), remaining {_fmt(after)}. No retry sent.",
        "PARTIAL" if observed < plan.planned_volume else "VERIFIED",
        False,
        observed,
    )


def _uncertain(
    plan: TicketPlan,
    reason: str,
    observed: Decimal | None,
    current: PositionSnapshot | None,
    *,
    state_available: bool = True,
) -> str:
    if observed is None:
        observed_text = "no closed volume is verified"
    else:
        percentage = observed / plan.volume * Decimal("100")
        observed_text = (
            f"fixture state shows a reduction of {_fmt(observed)} "
            f"({_fmt_percentage(percentage)}%)"
        )
    remaining = (
        _fmt(current.volume if current is not None else Decimal("0"))
        if state_available else "Unavailable"
    )
    return (
        f"Ticket {plan.ticket}: UNCERTAIN (simulation) — requested {_fmt(plan.requested_volume)} "
        f"({_fmt_percentage(plan.requested_percentage)}%), planned {_fmt(plan.planned_volume)} "
        f"({_fmt_percentage(plan.planned_percentage)}%); {observed_text}; remaining observed {remaining}. "
        f"Reason: {reason}. No retry sent."
    )


def _skipped(plan: TicketPlan) -> str:
    return (
        f"Ticket {plan.ticket}: SKIPPED — requested {_fmt(plan.requested_volume)} "
        f"({_fmt_percentage(plan.requested_percentage)}%), "
        f"planned unavailable; {plan.skip_reason}. No simulated close attempted."
    )


def _not_processed(plan: TicketPlan, reason: str) -> str:
    if plan.skip_reason:
        return (
            f"Ticket {plan.ticket}: NOT PROCESSED — {reason}; "
            f"would otherwise be skipped: {plan.skip_reason}."
        )
    return (
        f"Ticket {plan.ticket}: NOT PROCESSED — requested {_fmt(plan.requested_volume)}, "
        f"planned {_fmt(plan.planned_volume)}; {reason}. No simulated close attempted."
    )


def _journal_evidence(state: str) -> str:
    return {
        "VERIFIED": "fresh fixture volume matched planned fill",
        "PARTIAL": "fresh fixture volume matched reported short fill",
        "REJECTED": "fresh fixture volume unchanged after explicit rejection",
        "UNRESOLVED": "simulated dispatch outcome requires reconciliation",
    }.get(state, state.lower())


def _record_not_processed(
    journal: CloseRecoveryJournal,
    action_id: str,
    plans: tuple[TicketPlan, ...],
) -> None:
    for plan in plans:
        if plan.skip_reason is not None or plan.planned_volume is None:
            continue
        try:
            journal.record_ticket(
                action_id,
                plan.ticket,
                state="NOT_PROCESSED",
                evidence="batch halted before this ticket was dispatched",
            )
        except CloseJournalError:
            return


def _record_be_not_processed(
    journal: CloseRecoveryJournal,
    action_id: str,
    plans: tuple[TicketPlan, ...],
    *,
    evidence: str = "BE leg was not dispatched under this approval",
) -> None:
    for plan in plans:
        try:
            journal.record_be(action_id, plan.ticket, state="NOT_PROCESSED", evidence=evidence)
        except CloseJournalError:
            return


async def _legacy_close_third_be(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    del context
    message = update.effective_message
    if message is not None:
        await message.reply_text("This command was renamed. Use /close_30_be for 30% + BE.")


def register_close_preview_handlers(
    application: Application, handler: ClosePreviewHandler
) -> None:
    application.bot_data[CLOSE_HANDLER_KEY] = handler
    application.add_handler(CommandHandler("sl", _close_command))
    for command in COMMAND_ACTIONS:
        application.add_handler(CommandHandler(command, _close_command))
    application.add_handler(CommandHandler("close_third_be", _legacy_close_third_be))
    application.add_handler(
        CallbackQueryHandler(_close_callback, pattern=r"^close-preview:(?:confirm|cancel):")
    )
    application.add_handler(
        CallbackQueryHandler(
            _close_action_button_callback,
            pattern=r"^status-action:(?:be_now|basket_be|close_all|close_30_be|close_half_be|close_third|close_half)$",
        )
    )
    action_text_pattern = r"^(?:" + "|".join(
        label.replace("+", r"\+") for label in ACTION_TEXT_COMMANDS
    ) + r")$"
    application.add_handler(
        MessageHandler(filters.TEXT & filters.Regex(action_text_pattern), _close_action_text)
    )


async def _close_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    handler: ClosePreviewHandler = context.application.bot_data[CLOSE_HANDLER_KEY]
    await handler.command(update, context)


async def _close_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    handler: ClosePreviewHandler = context.application.bot_data[CLOSE_HANDLER_KEY]
    await handler.callback(update, context)


async def _close_action_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    handler: ClosePreviewHandler = context.application.bot_data[CLOSE_HANDLER_KEY]
    await handler.action_button_callback(update)


async def _close_action_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    handler: ClosePreviewHandler = context.application.bot_data[CLOSE_HANDLER_KEY]
    await handler.action_text(update)
